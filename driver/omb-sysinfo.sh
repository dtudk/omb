#!/bin/bash
#
# Name-agnostic, 1-indexed query utility for omb benchmarks.
# Extracts cache sizes, CPU domain separations (including hybrid core types
# and sub-domains), and CPU frequency bounds — system-wide, per domain
# (--domain), or per CPU/cpuset (--cpus).
#
# Indexing (1-based, closest to CPU -> farthest):
#   Caches:       1 .. ncaches   (1 = closest Data/Unified cache; L<n>[d|i] also allowed)
#   Domains:      1 .. ndomains  (1 = physical cores -> N = all active CPUs)
#   Domain parts: 1 .. count     (part 1 always encompasses the lowest CPU ID)
#
# On heterogeneous CPUs, 'one' cache size returns the max instance size.
# Executable directly ('omb-sysinfo ...') or sourced in Bash >= 4.0.

_OMB_PREFIX="omb-sysinfo:"

if [ -z "${BASH_VERSION:-}" ]; then
  echo >&2 "$_OMB_PREFIX requires Bash when sourced (invoke 'omb-sysinfo ...' directly instead)"
  return 1 2>/dev/null || exit 1
fi
if [ "${BASH_VERSINFO[0]:-0}" -lt 4 ]; then
  echo >&2 "$_OMB_PREFIX requires Bash >= 4.0 (found ${BASH_VERSION})"
  return 1 2>/dev/null || exit 1
fi

# State populated by omb_sysinfo_init
_OMB_INIT=0 _OMB_ALL_CPUS=0 _OMB_ALLOWED_CPUS=0 _OMB_BYTES=0
_OMB_HAS_SYSFS_CACHES=0 _OMB_NDOMAINS=0
declare -a _OMB_CPUS=() _OMB_DOM_RANGES=() _OMB_FB_CACHE_KEYS=()
declare -A _OMB_ACTIVE=() _OMB_SOCK=() _OMB_NODE=() _OMB_CORE=()
declare -A _OMB_MAX_MHZ=() _OMB_MIN_MHZ=() _OMB_CPU_CACHES=()
declare -A _OMB_FB_CACHE_ONE=() _OMB_FB_CACHE_ALL=()

function _omb_debug() {
  if [[ -n "${DEBUG:-}" && "${DEBUG}" != "0" ]]; then
    echo >&2 "omb-sysinfo-debug: $*"
  fi
}

# Expand "0-3,8", "{0,1},{4-5}", or space-separated IDs to sorted unique CPU IDs.
function _omb_expand_cpus() {
  LC_ALL=C awk -v s="$1" 'BEGIN {
    gsub(/[{}[:space:]]+/, ",", s)
    n = split(s, p, ",")
    for (i = 1; i <= n; i++) {
      if (p[i] == "") continue
      if (index(p[i], "-") > 0) {
        split(p[i], r, "-")
        if (r[1] ~ /^[0-9]+$/ && r[2] ~ /^[0-9]+$/)
          for (c = r[1] + 0; c <= r[2] + 0; c++) seen[c] = 1
      } else if (p[i] ~ /^[0-9]+$/) {
        seen[p[i] + 0] = 1
      }
    }
    k = 0; for (c in seen) a[++k] = c + 0
    for (i = 2; i <= k; i++) {
      v = a[i]; j = i - 1
      while (j >= 1 && a[j] > v) { a[j + 1] = a[j]; j-- }
      a[j + 1] = v
    }
    for (i = 1; i <= k; i++) print a[i]
  }'
}

# Group "<key> <cpu>" stdin lines into compact CPU ranges sorted by lowest CPU ID.
function _omb_pairs_to_ranges() {
  LC_ALL=C awk '
    NF >= 2 && $2 ~ /^[0-9]+$/ {
      k = $1; c = $2 + 0
      if (!((k SUBSEP c) in seen)) {
        seen[k, c] = 1; cnt[k]++; cpus[k, cnt[k]] = c; keys[k] = 1
      }
    }
    END {
      nk = 0
      for (k in keys) {
        n = cnt[k]
        for (i = 2; i <= n; i++) {
          v = cpus[k, i]; j = i - 1
          while (j >= 1 && cpus[k, j] > v) { cpus[k, j + 1] = cpus[k, j]; j-- }
          cpus[k, j + 1] = v
        }
        out = ""; s = cpus[k, 1]; prev = s
        for (i = 2; i <= n; i++) {
          if (cpus[k, i] == prev + 1) { prev = cpus[k, i]; continue }
          seg = (s == prev ? s : s "-" prev)
          out = (out == "" ? seg : out "," seg)
          s = cpus[k, i]; prev = s
        }
        seg = (s == prev ? s : s "-" prev)
        out = (out == "" ? seg : out "," seg)
        nk++; first[nk] = cpus[k, 1]; range[nk] = out
      }
      if (nk == 0) exit 1
      for (i = 2; i <= nk; i++) {
        fv = first[i]; rv = range[i]; j = i - 1
        while (j >= 1 && first[j] > fv) { first[j + 1] = first[j]; range[j + 1] = range[j]; j-- }
        first[j + 1] = fv; range[j + 1] = rv
      }
      for (i = 1; i <= nk; i++) printf "%s%s", (i > 1 ? " " : ""), range[i]
      printf "\n"
    }
  '
}

# Compact space-separated CPU IDs into a range string (e.g. "0-3,8").
function _omb_compact_cpus() {
  local c pairs=""
  for c in $1; do pairs+="a ${c}"$'\n'; done
  if [[ -n "$pairs" ]]; then
    _omb_pairs_to_ranges <<< "$pairs"
  fi
}

function _omb_range_to_omp() {
  local out
  out=$(_omb_expand_cpus "$1" | tr '\n' ',')
  out="${out%,}"
  if [[ -n "$out" ]]; then
    printf "{%s}" "$out"
  fi
}

function _omb_format_size() {
  local b="$1"
  [[ $_OMB_BYTES -eq 1 ]] && { printf "%s" "$b"; return 0; }
  LC_ALL=C awk -v b="$b" 'BEGIN {
    if (b == "" || b < 0) { print ""; exit }
    if (b >= 1073741824)      { u = 1073741824; s = "G" }
    else if (b >= 1048576)    { u = 1048576;    s = "M" }
    else if (b >= 1024)       { u = 1024;       s = "K" }
    else                      { printf "%dB\n", b; exit }
    if (b % u == 0) printf "%d%s\n", b / u, s
    else            printf "%.1f%s\n", int((b / u) * 10 + 0.5) / 10, s
  }'
}

function _omb_norm_type() {
  case "${1,,}" in
    ""|data+unified) echo "Data+Unified" ;;
    data)            echo "Data" ;;
    unified)         echo "Unified" ;;
    instruction)     echo "Instruction" ;;
    all)             echo "all" ;;
    *)
      echo >&2 "$_OMB_PREFIX unknown cache type: '$1' (expected: Data+Unified, Data, Unified, Instruction, or all)"
      return 1
      ;;
  esac
}

function _omb_type_matches() {
  local filter="$1" typ="$2"
  case "$filter" in
    Data+Unified) [[ "$typ" == "Data" || "$typ" == "Unified" ]] ;;
    all)          return 0 ;;
    *)            [[ "$typ" == "$filter" ]] ;;
  esac
}

# Resolve optional cpulist into space-separated active CPU IDs (fast-paths plain lists).
function _omb_resolve_cpus() {
  local spec="${1:-}"
  [[ -z "$spec" ]] && { printf "%s" "${_OMB_CPUS[*]}"; return 0; }

  local c out=()
  if [[ "$spec" =~ ^[0-9[:space:]]+$ ]]; then
    local -A seen=()
    for c in $spec; do
      if [[ -z "${_OMB_ACTIVE[$c]+x}" ]]; then
        echo >&2 "$_OMB_PREFIX CPU '$c' is not in active CPU set"
        return 1
      fi
      [[ -z "${seen[$c]+x}" ]] && { seen["$c"]=1; out+=("$c"); }
    done
    printf "%s" "${out[*]}"
    return 0
  fi

  while IFS= read -r c; do
    [[ -z "$c" ]] && continue
    if [[ -n "${_OMB_ACTIVE[$c]+x}" ]]; then
      out+=("$c")
    else
      echo >&2 "$_OMB_PREFIX CPU '$c' is not in active CPU set"
      return 1
    fi
  done < <(_omb_expand_cpus "$spec")

  if [[ ${#out[@]} -eq 0 ]]; then
    echo >&2 "$_OMB_PREFIX invalid or empty CPU list: '$spec'"
    return 1
  fi
  printf "%s" "${out[*]}"
}

# ---------------------------------------------------------------------------
# Hardware detection (lscpu + Linux sysfs fallbacks, LC_ALL=C)
# ---------------------------------------------------------------------------
function _omb_detect_topology() {
  local -A allowed=()
  local use_allowed=0
  if [[ $_OMB_ALLOWED_CPUS -eq 1 && -r /proc/self/status ]]; then
    local line c
    line=$(LC_ALL=C awk '/^Cpus_allowed_list:/ { print $2; exit }' /proc/self/status)
    while IFS= read -r c; do
      [[ "$c" =~ ^[0-9]+$ ]] && allowed["$c"]=1
    done < <(_omb_expand_cpus "$line")
    [[ ${#allowed[@]} -gt 0 ]] && use_allowed=1
  fi

  local scope_flag="-b"
  [[ $_OMB_ALL_CPUS -eq 1 ]] && scope_flag="-a"
  local detected=0 cpu s c nval maxm minm table

  # Primary: lscpu -e
  if command -v lscpu >/dev/null 2>&1 && \
     { table=$(LC_ALL=C lscpu "$scope_flag" -e=SOCKET,CORE,CPU 2>/dev/null) || \
       table=$(LC_ALL=C lscpu -e=SOCKET,CORE,CPU 2>/dev/null); }; then
    while read -r s c cpu; do
      [[ "$cpu" =~ ^[0-9]+$ ]] || continue
      [[ $use_allowed -eq 1 && -z "${allowed[$cpu]+x}" ]] && continue
      [[ "$s" =~ ^[0-9]+$ ]] || s="0"
      [[ "$c" =~ ^[0-9]+$ ]] || c="$cpu"
      _OMB_CPUS+=("$cpu")
      _OMB_ACTIVE["$cpu"]=1
      _OMB_SOCK["$cpu"]="$s"
      _OMB_CORE["$cpu"]="$c"
      _OMB_NODE["$cpu"]="0"
    done <<< "$table"

    if [[ ${#_OMB_CPUS[@]} -gt 0 ]]; then
      detected=1
      if table=$(LC_ALL=C lscpu "$scope_flag" -e=CPU,NODE 2>/dev/null) || \
         table=$(LC_ALL=C lscpu -e=CPU,NODE 2>/dev/null); then
        while read -r cpu nval; do
          [[ "$cpu" =~ ^[0-9]+$ && -n "${_OMB_ACTIVE[$cpu]+x}" && "$nval" =~ ^[0-9]+$ ]] && _OMB_NODE["$cpu"]="$nval"
        done <<< "$table"
      fi
      if table=$(LC_ALL=C lscpu "$scope_flag" -e=CPU,MAXMHZ,MINMHZ 2>/dev/null) || \
         table=$(LC_ALL=C lscpu -e=CPU,MAXMHZ,MINMHZ 2>/dev/null); then
        while read -r cpu maxm minm; do
          [[ "$cpu" =~ ^[0-9]+$ && -n "${_OMB_ACTIVE[$cpu]+x}" ]] || continue
          [[ "$maxm" =~ ^[0-9]+(\.[0-9]+)?$ ]] && _OMB_MAX_MHZ["$cpu"]="${maxm%%.*}"
          [[ "$minm" =~ ^[0-9]+(\.[0-9]+)?$ ]] && _OMB_MIN_MHZ["$cpu"]="${minm%%.*}"
        done <<< "$table"
      fi
      _omb_debug "topology via lscpu"
    fi
  fi

  # Fallback: Linux sysfs topology
  if [[ $detected -eq 0 ]]; then
    local d online_val npath nnum ncpulist
    for npath in /sys/devices/system/node/node[0-9]*; do
      [[ -r "$npath/cpulist" ]] || continue
      nnum="${npath##*/node}"
      read -r ncpulist < "$npath/cpulist"
      while IFS= read -r c; do
        [[ "$c" =~ ^[0-9]+$ ]] && _OMB_NODE["$c"]="$nnum"
      done < <(_omb_expand_cpus "$ncpulist")
    done
    for d in /sys/devices/system/cpu/cpu[0-9]*; do
      [[ -d "$d" ]] || continue
      if [[ $_OMB_ALL_CPUS -eq 0 && -r "$d/online" ]]; then
        read -r online_val < "$d/online"
        [[ "$online_val" == "1" ]] || continue
      fi
      cpu="${d##*/cpu}"
      [[ $use_allowed -eq 1 && -z "${allowed[$cpu]+x}" ]] && continue
      s="0"; c="$cpu"
      [[ -r "$d/topology/physical_package_id" ]] && read -r s < "$d/topology/physical_package_id"
      [[ -r "$d/topology/core_id" ]] && read -r c < "$d/topology/core_id"
      [[ "$s" =~ ^[0-9]+$ ]] || s="0"
      [[ "$c" =~ ^[0-9]+$ ]] || c="$cpu"
      _OMB_CPUS+=("$cpu")
      _OMB_ACTIVE["$cpu"]=1
      _OMB_SOCK["$cpu"]="$s"
      _OMB_CORE["$cpu"]="$c"
      [[ -z "${_OMB_NODE[$cpu]+x}" ]] && _OMB_NODE["$cpu"]="0"
    done
    [[ ${#_OMB_CPUS[@]} -gt 0 ]] || return 1
    _omb_debug "topology via sysfs"
  fi

  # Sort CPU IDs numerically
  local sorted=()
  while IFS= read -r cpu; do [[ -n "$cpu" ]] && sorted+=("$cpu"); done < <(_omb_expand_cpus "${_OMB_CPUS[*]}")
  _OMB_CPUS=("${sorted[@]}")

  # Fill missing per-CPU frequencies from sysfs cpufreq (handles older lscpu without MINMHZ/MAXMHZ)
  if [[ ${#_OMB_MAX_MHZ[@]} -eq 0 || ${#_OMB_MIN_MHZ[@]} -eq 0 ]]; then
    local freq d
    for cpu in "${_OMB_CPUS[@]}"; do
      d="/sys/devices/system/cpu/cpu${cpu}/cpufreq"
      if [[ -z "${_OMB_MAX_MHZ[$cpu]+x}" && -r "$d/cpuinfo_max_freq" ]]; then
        read -r freq < "$d/cpuinfo_max_freq"
        [[ "$freq" =~ ^[0-9]+$ ]] && _OMB_MAX_MHZ["$cpu"]=$(( (freq + 500) / 1000 ))
      fi
      if [[ -z "${_OMB_MIN_MHZ[$cpu]+x}" && -r "$d/cpuinfo_min_freq" ]]; then
        read -r freq < "$d/cpuinfo_min_freq"
        [[ "$freq" =~ ^[0-9]+$ ]] && _OMB_MIN_MHZ["$cpu"]=$(( (freq + 500) / 1000 ))
      fi
    done
  fi
  return 0
}

function _omb_detect_caches() {
  # Primary: single awk scan over per-CPU sysfs cache hierarchy
  local files=() cpu d f
  for cpu in "${_OMB_CPUS[@]}"; do
    for d in "/sys/devices/system/cpu/cpu${cpu}/cache"/index*; do
      [[ -d "$d" ]] || continue
      for f in level type size shared_cpu_list; do
        [[ -r "$d/$f" ]] && files+=("$d/$f")
      done
    done
  done

  if [[ ${#files[@]} -gt 0 ]]; then
    local parsed
    parsed=$(LC_ALL=C awk '
      FNR == 1 {
        split(FILENAME, p, "/")
        k = p[6] "/" p[8]; data[k, p[9]] = $0; keys[k] = 1
      }
      END {
        for (k in keys) {
          lvl = data[k, "level"]; typ = data[k, "type"]; sz = data[k, "size"]; scl = data[k, "shared_cpu_list"]
          if (lvl == "" || typ == "" || sz == "") continue
          split(k, kp, "/"); c = kp[1]; sub(/^cpu/, "", c)
          b = sz + 0
          if (sz ~ /[Kk]$/) b *= 1024
          else if (sz ~ /[Mm]$/) b *= 1048576
          else if (sz ~ /[Gg]$/) b *= 1073741824
          if (scl == "") scl = k
          tord = (typ == "Data" ? 1 : (typ == "Unified" ? 2 : 3))
          printf "%06d %02d_%d %s %s %s %.0f %s\n", c + 0, lvl + 0, tord, c, lvl, typ, b, scl
        }
      }
    ' "${files[@]}" | LC_ALL=C sort)

    local _c _ord lvl typ bytes scl
    while read -r _c _ord cpu lvl typ bytes scl; do
      [[ -z "$cpu" ]] && continue
      _OMB_CPU_CACHES["$cpu"]+="${_OMB_CPU_CACHES[$cpu]:+ }${lvl}:${typ}:${bytes}:${scl}"
      _OMB_HAS_SYSFS_CACHES=1
    done <<< "$parsed"
    if [[ $_OMB_HAS_SYSFS_CACHES -eq 1 ]]; then
      _omb_debug "per-CPU caches via sysfs"
      return 0
    fi
  fi

  # Fallback: lscpu -C (system-wide)
  local table sorted _ord lvl typ one all key
  if command -v lscpu >/dev/null 2>&1 && \
     table=$(LC_ALL=C lscpu -B -C=LEVEL,TYPE,ONE-SIZE,ALL-SIZE 2>/dev/null); then
    sorted=$(LC_ALL=C awk '$1 ~ /^[0-9]+$/ {
      tord = ($2 == "Data" ? 1 : ($2 == "Unified" ? 2 : 3))
      printf "%02d_%d %s %s %s %s\n", $1 + 0, tord, $1, $2, $3, $4
    }' <<< "$table" | LC_ALL=C sort)
    while read -r _ord lvl typ one all; do
      [[ -z "$lvl" ]] && continue
      key="${lvl}:${typ}"
      if [[ -z "${_OMB_FB_CACHE_ONE[$key]+x}" ]]; then
        _OMB_FB_CACHE_KEYS+=("$key")
        _OMB_FB_CACHE_ONE["$key"]="$one"
        _OMB_FB_CACHE_ALL["$key"]="$all"
      fi
    done <<< "$sorted"
    _omb_debug "system-wide caches via lscpu -C"
  fi
}

function _omb_detect_domains() {
  local -a cands=()
  local -A seen_part=()
  local pairs cpu r val rec lvl typ bytes scl
  local scope_flag="-b"
  [[ $_OMB_ALL_CPUS -eq 1 ]] && scope_flag="-a"

  # Add candidate only if it is a complete, distinct partition covering all active CPUs
  _omb_add_domain_cand() {
    local r="$1"
    [[ -n "$r" && -z "${seen_part[$r]+x}" ]] || return 0
    local n_cov
    n_cov=$(_omb_expand_cpus "$r" | wc -l)
    [[ "$n_cov" -eq ${#_OMB_CPUS[@]} ]] || return 0
    seen_part["$r"]=1
    cands+=("$r")
  }

  # 1. Physical cores
  pairs=""
  for cpu in "${_OMB_CPUS[@]}"; do pairs+="${_OMB_SOCK[$cpu]}:${_OMB_CORE[$cpu]} ${cpu}"$'\n'; done
  _omb_add_domain_cand "$(_omb_pairs_to_ranges <<< "$pairs")"

  # 2. Data/Unified cache-sharing domains (L1..L4)
  local lscpu_cache_tbl=""
  if [[ $_OMB_HAS_SYSFS_CACHES -eq 0 ]] && command -v lscpu >/dev/null 2>&1; then
    lscpu_cache_tbl=$(LC_ALL=C lscpu "$scope_flag" -e=CPU,SOCKET,CACHE 2>/dev/null) || \
      lscpu_cache_tbl=$(LC_ALL=C lscpu -e=CPU,SOCKET,CACHE 2>/dev/null) || lscpu_cache_tbl=""
  fi
  local tlvl
  for tlvl in 1 2 3 4; do
    pairs=""
    if [[ $_OMB_HAS_SYSFS_CACHES -eq 1 ]]; then
      for cpu in "${_OMB_CPUS[@]}"; do
        for rec in ${_OMB_CPU_CACHES[$cpu]:-}; do
          IFS=':' read -r lvl typ bytes scl <<< "$rec"
          if [[ "$lvl" == "$tlvl" && ( "$typ" == "Data" || "$typ" == "Unified" ) ]]; then
            pairs+="${scl} ${cpu}"$'\n'
            break
          fi
        done
      done
    elif [[ -n "$lscpu_cache_tbl" ]]; then
      local key
      while read -r key cpu; do
        [[ -n "${_OMB_ACTIVE[$cpu]+x}" ]] && pairs+="${key} ${cpu}"$'\n'
      done < <(LC_ALL=C awk -v t="$tlvl" '
        NR == 1 {
          n = split($3, h, ":"); idx = 0
          for (i = 1; i <= n; i++) { lh = tolower(h[i]); if (lh == "l" t "d" || lh == "l" t) { idx = i; break } }
          next
        }
        idx > 0 && $1 ~ /^[0-9]+$/ {
          split($3, v, ":")
          if (v[idx] ~ /^[0-9]+$/) printf "%s:%s %s\n", ($2 ~ /^[0-9]+$/ ? $2 : "0"), v[idx], $1
        }
      ' <<< "$lscpu_cache_tbl")
    fi
    [[ -n "$pairs" ]] && _omb_add_domain_cand "$(_omb_pairs_to_ranges <<< "$pairs")"
  done

  # 3. Cluster & die domains (sysfs topology or lscpu CLUSTER)
  local topo_file
  for topo_file in cluster_cpus_list die_cpus_list; do
    pairs=""
    for cpu in "${_OMB_CPUS[@]}"; do
      if [[ -r "/sys/devices/system/cpu/cpu${cpu}/topology/${topo_file}" ]]; then
        read -r val < "/sys/devices/system/cpu/cpu${cpu}/topology/${topo_file}"
        [[ -n "$val" ]] && pairs+="${val} ${cpu}"$'\n'
      fi
    done
    [[ -n "$pairs" ]] && _omb_add_domain_cand "$(_omb_pairs_to_ranges <<< "$pairs")"
  done
  if command -v lscpu >/dev/null 2>&1; then
    local ctbl
    if ctbl=$(LC_ALL=C lscpu "$scope_flag" -e=CPU,CLUSTER 2>/dev/null) || \
       ctbl=$(LC_ALL=C lscpu -e=CPU,CLUSTER 2>/dev/null); then
      pairs=""
      while read -r cpu val; do
        [[ "$cpu" =~ ^[0-9]+$ && -n "${_OMB_ACTIVE[$cpu]+x}" && "$val" =~ ^[0-9]+$ ]] && pairs+="${val} ${cpu}"$'\n'
      done <<< "$ctbl"
      [[ -n "$pairs" ]] && _omb_add_domain_cand "$(_omb_pairs_to_ranges <<< "$pairs")"
    fi
  fi

  # 4. Heterogeneous core-type partition (Intel PMU -> ARM cpu_capacity -> cache/SMT profile)
  local -A seen_k=()
  local pmu_idx=0 pmu_path pmu_val
  pairs=""
  for pmu_path in /sys/devices/cpu_core/cpus /sys/devices/cpu_atom/cpus /sys/devices/cpu_lowpower/cpus; do
    if [[ -r "$pmu_path" ]]; then
      pmu_idx=$((pmu_idx + 1))
      read -r pmu_val < "$pmu_path"
      while IFS= read -r cpu; do
        if [[ -n "${_OMB_ACTIVE[$cpu]+x}" ]]; then
          pairs+="p${pmu_idx} ${cpu}"$'\n'
          seen_k["p${pmu_idx}"]=1
        fi
      done < <(_omb_expand_cpus "$pmu_val")
    fi
  done
  if [[ ${#seen_k[@]} -gt 1 ]]; then
    _omb_add_domain_cand "$(_omb_pairs_to_ranges <<< "$pairs")"
  else
    seen_k=(); pairs=""
    for cpu in "${_OMB_CPUS[@]}"; do
      if [[ -r "/sys/devices/system/cpu/cpu${cpu}/cpu_capacity" ]]; then
        read -r val < "/sys/devices/system/cpu/cpu${cpu}/cpu_capacity"
        if [[ "$val" =~ ^[0-9]+$ ]]; then
          pairs+="${val} ${cpu}"$'\n'; seen_k["$val"]=1
        fi
      fi
    done
    if [[ ${#seen_k[@]} -gt 1 ]]; then
      _omb_add_domain_cand "$(_omb_pairs_to_ranges <<< "$pairs")"
    else
      local -A smt=()
      local pair sig
      for cpu in "${_OMB_CPUS[@]}"; do
        pair="${_OMB_SOCK[$cpu]}:${_OMB_CORE[$cpu]}"
        smt["$pair"]=$(( ${smt[$pair]:-0} + 1 ))
      done
      seen_k=(); pairs=""
      for cpu in "${_OMB_CPUS[@]}"; do
        sig="${smt["${_OMB_SOCK[$cpu]}:${_OMB_CORE[$cpu]}"]}"
        for rec in ${_OMB_CPU_CACHES[$cpu]:-}; do
          IFS=':' read -r lvl typ bytes scl <<< "$rec"
          sig+=",${lvl}:${typ}=${bytes}"
        done
        pairs+="${sig} ${cpu}"$'\n'; seen_k["$sig"]=1
      done
      [[ ${#seen_k[@]} -gt 1 ]] && _omb_add_domain_cand "$(_omb_pairs_to_ranges <<< "$pairs")"
    fi
  fi

  # 5. NUMA nodes, sockets, and full active CPU set
  pairs=""
  for cpu in "${_OMB_CPUS[@]}"; do pairs+="${_OMB_NODE[$cpu]} ${cpu}"$'\n'; done
  _omb_add_domain_cand "$(_omb_pairs_to_ranges <<< "$pairs")"

  pairs=""
  for cpu in "${_OMB_CPUS[@]}"; do pairs+="${_OMB_SOCK[$cpu]} ${cpu}"$'\n'; done
  _omb_add_domain_cand "$(_omb_pairs_to_ranges <<< "$pairs")"

  _omb_add_domain_cand "$(_omb_compact_cpus "${_OMB_CPUS[*]}")"
  unset -f _omb_add_domain_cand

  # Order 1 = finest (most partitions) -> N = coarsest (count=1, all CPUs)
  local idx=0 arr=() lines=""
  for r in "${cands[@]}"; do
    arr=(); read -ra arr <<< "$r"
    lines+=$(printf "%06d %02d %s\n" "$((999999 - ${#arr[@]}))" "$idx" "$r")$'\n'
    idx=$((idx + 1))
  done

  _OMB_NDOMAINS=0
  local _sk _oi rest
  while read -r _sk _oi rest; do
    [[ -z "$rest" ]] && continue
    _OMB_NDOMAINS=$((_OMB_NDOMAINS + 1))
    _OMB_DOM_RANGES[$_OMB_NDOMAINS]="$rest"
  done < <(printf "%s" "$lines" | LC_ALL=C sort)
  _omb_debug "detected $_OMB_NDOMAINS distinct domain level(s)"
}

# Compute ordered cache rows "<lvl> <typ> <min_b> <max_b> <all_b>" for <cpus>.
function _omb_caches_for_cpus() {
  local ctype="$1" cpus="$2"
  local key lvl typ

  if [[ $_OMB_HAS_SYSFS_CACHES -eq 1 ]]; then
    local -A seen_inst=() c_min=() c_max=() c_all=() c_keys=()
    local cpu rec bytes scl inst
    for cpu in $cpus; do
      for rec in ${_OMB_CPU_CACHES[$cpu]:-}; do
        IFS=':' read -r lvl typ bytes scl <<< "$rec"
        _omb_type_matches "$ctype" "$typ" || continue
        key="${lvl}:${typ}"; inst="${key}|${scl}"
        if [[ -z "${seen_inst[$inst]+x}" ]]; then
          seen_inst["$inst"]=1; c_keys["$key"]=1
          c_all["$key"]=$(( ${c_all[$key]:-0} + bytes ))
          [[ -z "${c_min[$key]+x}" || $bytes -lt ${c_min[$key]} ]] && c_min["$key"]=$bytes
          [[ -z "${c_max[$key]+x}" || $bytes -gt ${c_max[$key]} ]] && c_max["$key"]=$bytes
        fi
      done
    done
    [[ ${#c_keys[@]} -gt 0 ]] || return 0
    local tord
    for key in "${!c_keys[@]}"; do
      lvl="${key%%:*}"; typ="${key#*:}"
      tord=3; [[ "$typ" == "Data" ]] && tord=1; [[ "$typ" == "Unified" ]] && tord=2
      printf "%02d_%d %s %s %s %s %s\n" "$lvl" "$tord" "$lvl" "$typ" "${c_min[$key]}" "${c_max[$key]}" "${c_all[$key]}"
    done | LC_ALL=C sort | LC_ALL=C awk '{print $2, $3, $4, $5, $6}'
    return 0
  fi

  local one all
  for key in "${_OMB_FB_CACHE_KEYS[@]}"; do
    lvl="${key%%:*}"; typ="${key#*:}"
    _omb_type_matches "$ctype" "$typ" || continue
    one="${_OMB_FB_CACHE_ONE[$key]}"; all="${_OMB_FB_CACHE_ALL[$key]}"
    printf "%s %s %s %s %s\n" "$lvl" "$typ" "$one" "$one" "$all"
  done
}

function _omb_scoped_domains() {
  local cpus="$1" d
  if [[ "$cpus" == "${_OMB_CPUS[*]}" ]]; then
    for ((d = 1; d <= _OMB_NDOMAINS; d++)); do printf "%s\n" "${_OMB_DOM_RANGES[$d]}"; done
    return 0
  fi

  local -A cset=() seen_r=()
  local c r filtered out ranges
  for c in $cpus; do cset["$c"]=1; done
  for ((d = 1; d <= _OMB_NDOMAINS; d++)); do
    out=()
    for r in ${_OMB_DOM_RANGES[$d]}; do
      filtered=()
      while IFS= read -r c; do [[ -n "${cset[$c]+x}" ]] && filtered+=("$c"); done < <(_omb_expand_cpus "$r")
      [[ ${#filtered[@]} -gt 0 ]] && out+=("$(_omb_compact_cpus "${filtered[*]}")")
    done
    ranges="${out[*]}"
    if [[ -n "$ranges" && -z "${seen_r[$ranges]+x}" ]]; then
      seen_r["$ranges"]=1
      printf "%s\n" "$ranges"
    fi
  done
}

# ---------------------------------------------------------------------------
# Public Bash API (1-indexed, unified optional [cpulist] scope)
# ---------------------------------------------------------------------------
function omb_sysinfo_init() {
  _OMB_ALL_CPUS=0 _OMB_ALLOWED_CPUS=0 _OMB_BYTES=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --all-cpus)     _OMB_ALL_CPUS=1 ;;
      --allowed-cpus) _OMB_ALLOWED_CPUS=1 ;;
      --bytes)        _OMB_BYTES=1 ;;
      *) echo >&2 "$_OMB_PREFIX omb_sysinfo_init: unknown option '$1'"; return 1 ;;
    esac
    shift
  done

  _OMB_INIT=0 _OMB_HAS_SYSFS_CACHES=0 _OMB_NDOMAINS=0
  _OMB_CPUS=() _OMB_DOM_RANGES=() _OMB_FB_CACHE_KEYS=()
  _OMB_ACTIVE=() _OMB_SOCK=() _OMB_NODE=() _OMB_CORE=()
  _OMB_MAX_MHZ=() _OMB_MIN_MHZ=() _OMB_CPU_CACHES=()
  _OMB_FB_CACHE_ONE=() _OMB_FB_CACHE_ALL=()

  _omb_detect_topology || { echo >&2 "$_OMB_PREFIX failed to detect CPU topology"; return 1; }
  _omb_detect_caches
  _omb_detect_domains
  _OMB_INIT=1
}

function _omb_ensure_init() {
  [[ $_OMB_INIT -eq 0 ]] && { omb_sysinfo_init || return 1; }
  return 0
}

function omb_sysinfo_sockets() {
  _omb_ensure_init || return 1
  local cpus c; cpus=$(_omb_resolve_cpus "${1:-}") || return 1
  local -A seen=(); for c in $cpus; do seen["${_OMB_SOCK[$c]}"]=1; done
  printf "%d\n" "${#seen[@]}"
}

function omb_sysinfo_cores() {
  _omb_ensure_init || return 1
  local cpus c; cpus=$(_omb_resolve_cpus "${1:-}") || return 1
  local -A seen=(); for c in $cpus; do seen["${_OMB_SOCK[$c]}:${_OMB_CORE[$c]}"]=1; done
  printf "%d\n" "${#seen[@]}"
}

function omb_sysinfo_threads() {
  _omb_ensure_init || return 1
  local cpus arr=(); cpus=$(_omb_resolve_cpus "${1:-}") || return 1
  read -ra arr <<< "$cpus"
  printf "%d\n" "${#arr[@]}"
}

function omb_sysinfo_cpus() {
  _omb_ensure_init || return 1
  local cpus; cpus=$(_omb_resolve_cpus "${1:-}") || return 1
  _omb_compact_cpus "$cpus"
}

function omb_sysinfo_cores_per_socket() {
  _omb_ensure_init || return 1
  local ns nc
  ns=$(omb_sysinfo_sockets "${1:-}") || return 1
  nc=$(omb_sysinfo_cores "${1:-}") || return 1
  printf "%d\n" "$((nc / ns))"
}

function omb_sysinfo_threads_per_core() {
  _omb_ensure_init || return 1
  local cpus c pair max=0; cpus=$(_omb_resolve_cpus "${1:-}") || return 1
  local -A tpc=()
  for c in $cpus; do
    pair="${_OMB_SOCK[$c]}:${_OMB_CORE[$c]}"
    tpc["$pair"]=$(( ${tpc[$pair]:-0} + 1 ))
    [[ ${tpc[$pair]} -gt $max ]] && max=${tpc[$pair]}
  done
  printf "%d\n" "$max"
}

function omb_sysinfo_max_mhz() {
  _omb_ensure_init || return 1
  local cpus c m max=0; cpus=$(_omb_resolve_cpus "${1:-}") || return 1
  for c in $cpus; do m="${_OMB_MAX_MHZ[$c]:-0}"; [[ "$m" =~ ^[0-9]+$ && $m -gt $max ]] && max=$m; done
  [[ $max -gt 0 ]] && printf "%d\n" "$max" || printf "\n"
}

function omb_sysinfo_min_mhz() {
  _omb_ensure_init || return 1
  local cpus c m min=0; cpus=$(_omb_resolve_cpus "${1:-}") || return 1
  for c in $cpus; do
    m="${_OMB_MIN_MHZ[$c]:-0}"
    [[ "$m" =~ ^[0-9]+$ && $m -gt 0 && ( $min -eq 0 || $m -lt $min ) ]] && min=$m
  done
  [[ $min -gt 0 ]] && printf "%d\n" "$min" || printf "\n"
}

function omb_sysinfo_ncaches() {
  _omb_ensure_init || return 1
  local ctype cpus n=0 line
  ctype=$(_omb_norm_type "${1:-Data+Unified}") || return 1
  cpus=$(_omb_resolve_cpus "${2:-}") || return 1
  while IFS= read -r line; do [[ -n "$line" ]] && n=$((n + 1)); done < <(_omb_caches_for_cpus "$ctype" "$cpus")
  printf "%d\n" "$n"
}

# Usage: omb_sysinfo_cache <idx|L<n>[d|i]> [one|min|all] [type=Data+Unified] [cpulist]
function omb_sysinfo_cache() {
  _omb_ensure_init || return 1
  [[ $# -lt 1 ]] && { echo >&2 "$_OMB_PREFIX omb_sysinfo_cache requires <idx|L<n>[d|i]>"; return 1; }
  local sel="$1" scope="${2:-one}" ctype cpus
  scope="${scope,,}"
  if [[ "$scope" != "one" && "$scope" != "min" && "$scope" != "all" ]]; then
    echo >&2 "$_OMB_PREFIX invalid cache scope '$scope' (expected: one, min, or all)"
    return 1
  fi
  ctype=$(_omb_norm_type "${3:-Data+Unified}") || return 1
  cpus=$(_omb_resolve_cpus "${4:-}") || return 1

  local eff_type="$ctype" match_lvl=""
  if ! [[ "$sel" =~ ^[0-9]+$ ]]; then
    local lower="${sel,,}"
    if [[ "$lower" =~ ^l([0-9]+)([di])?$ ]]; then
      match_lvl="${BASH_REMATCH[1]}"
      [[ "${BASH_REMATCH[2]}" == "d" ]] && eff_type="Data"
      [[ "${BASH_REMATCH[2]}" == "i" ]] && eff_type="Instruction"
    else
      echo >&2 "$_OMB_PREFIX invalid cache selector '$sel' (expected integer 1..N or L<n>[d|i])"
      return 1
    fi
  fi

  local rows=() line chosen=""
  while IFS= read -r line; do [[ -n "$line" ]] && rows+=("$line"); done < <(_omb_caches_for_cpus "$eff_type" "$cpus")

  if [[ -z "$match_lvl" ]]; then
    if [[ "$sel" -lt 1 || "$sel" -gt ${#rows[@]} ]]; then
      echo >&2 "$_OMB_PREFIX cache index out of range: '$sel' (valid: 1..${#rows[@]})"
      return 1
    fi
    chosen="${rows[$((sel - 1))]}"
  else
    for line in "${rows[@]}"; do [[ "${line%% *}" == "$match_lvl" ]] && { chosen="$line"; break; }; done
    [[ -z "$chosen" ]] && { printf "\n"; return 0; }
  fi

  local lvl typ min_b max_b all_b val_b
  read -r lvl typ min_b max_b all_b <<< "$chosen"
  case "$scope" in
    one) val_b="$max_b" ;;
    min) val_b="$min_b" ;;
    all) val_b="$all_b" ;;
  esac
  printf "%s\n" "$(_omb_format_size "$val_b")"
}

function omb_sysinfo_ndomains() {
  _omb_ensure_init || return 1
  local cpus n=0 r; cpus=$(_omb_resolve_cpus "${1:-}") || return 1
  while IFS= read -r r; do [[ -n "$r" ]] && n=$((n + 1)); done < <(_omb_scoped_domains "$cpus")
  printf "%d\n" "$n"
}

# Usage: omb_sysinfo_domain <d> [list|omp|lines] [cpulist]
function omb_sysinfo_domain() {
  _omb_ensure_init || return 1
  [[ $# -lt 1 ]] && { echo >&2 "$_OMB_PREFIX omb_sysinfo_domain requires <idx>"; return 1; }
  local idx="$1" fmt="${2:-list}" cpus dlist=() r
  fmt="${fmt,,}"
  cpus=$(_omb_resolve_cpus "${3:-}") || return 1
  while IFS= read -r r; do [[ -n "$r" ]] && dlist+=("$r"); done < <(_omb_scoped_domains "$cpus")
  if ! [[ "$idx" =~ ^[0-9]+$ ]] || [[ "$idx" -lt 1 || "$idx" -gt ${#dlist[@]} ]]; then
    echo >&2 "$_OMB_PREFIX invalid domain index '$idx' (expected integer 1..${#dlist[@]})"
    return 1
  fi
  local ranges="${dlist[$((idx - 1))]}"
  case "$fmt" in
    list)  printf "%s\n" "$ranges" ;;
    lines) for r in $ranges; do printf "%s\n" "$r"; done ;;
    omp)
      local out=""
      for r in $ranges; do out+="${out:+,}$(_omb_range_to_omp "$r")"; done
      printf "%s\n" "$out"
      ;;
    *) echo >&2 "$_OMB_PREFIX invalid domain format '$fmt' (expected: list, omp, or lines)"; return 1 ;;
  esac
}

function omb_sysinfo_domain_count() {
  _omb_ensure_init || return 1
  local ranges arr=(); ranges=$(omb_sysinfo_domain "${1:-}" "list" "${2:-}") || return 1
  read -ra arr <<< "$ranges"
  printf "%d\n" "${#arr[@]}"
}

# Usage: omb_sysinfo_domain_part <d> <p> [list|omp] [cpulist]
function omb_sysinfo_domain_part() {
  _omb_ensure_init || return 1
  [[ $# -lt 2 ]] && { echo >&2 "$_OMB_PREFIX omb_sysinfo_domain_part requires <d> <p>"; return 1; }
  local d="$1" p="$2" fmt="${3:-list}" ranges arr=()
  fmt="${fmt,,}"
  ranges=$(omb_sysinfo_domain "$d" "list" "${4:-}") || return 1
  read -ra arr <<< "$ranges"
  if ! [[ "$p" =~ ^[0-9]+$ ]] || [[ "$p" -lt 1 || "$p" -gt ${#arr[@]} ]]; then
    echo >&2 "$_OMB_PREFIX invalid domain partition '$p' (expected integer 1..${#arr[@]})"
    return 1
  fi
  local r="${arr[$((p - 1))]}"
  case "$fmt" in
    list) printf "%s\n" "$r" ;;
    omp)  printf "%s\n" "$(_omb_range_to_omp "$r")" ;;
    *)    echo >&2 "$_OMB_PREFIX invalid format '$fmt' (expected: list or omp)"; return 1 ;;
  esac
}

# Usage: omb_sysinfo_domain_sample <d> [k=1] [omp|list|lines] [core|first] [cpulist]
function omb_sysinfo_domain_sample() {
  _omb_ensure_init || return 1
  [[ $# -lt 1 ]] && { echo >&2 "$_OMB_PREFIX omb_sysinfo_domain_sample requires <d>"; return 1; }
  local idx="$1" k="${2:-1}" fmt="${3:-omp}" mode="${4:-core}" ranges
  fmt="${fmt,,}"; mode="${mode,,}"
  if ! [[ "$k" =~ ^[0-9]+$ ]] || [[ "$k" -lt 1 ]]; then
    echo >&2 "$_OMB_PREFIX cores_per_domain must be a positive integer (got '$k')"; return 1
  fi
  if [[ "$mode" != "core" && "$mode" != "first" ]]; then
    echo >&2 "$_OMB_PREFIX invalid thread_mode '$mode' (expected: core or first)"; return 1
  fi
  ranges=$(omb_sysinfo_domain "$idx" "list" "${5:-}") || return 1

  local sampled=() r cpu pair
  for r in $ranges; do
    local -a order=()
    local -A ccpus=()
    while IFS= read -r cpu; do
      [[ "$cpu" =~ ^[0-9]+$ ]] || continue
      pair="${_OMB_SOCK[$cpu]}:${_OMB_CORE[$cpu]}"
      [[ -z "${ccpus[$pair]+x}" ]] && order+=("$pair")
      ccpus["$pair"]+="${ccpus[$pair]:+ }${cpu}"
    done < <(_omb_expand_cpus "$r")
    local cnt=0 fc
    for pair in "${order[@]}"; do
      if [[ "$mode" == "first" ]]; then
        read -r fc _ <<< "${ccpus[$pair]}"
        sampled+=("$fc")
      else
        sampled+=("$(_omb_compact_cpus "${ccpus[$pair]}")")
      fi
      cnt=$((cnt + 1))
      [[ $cnt -ge $k ]] && break
    done
  done

  case "$fmt" in
    list)  printf "%s\n" "${sampled[*]}" ;;
    lines) local s; for s in "${sampled[@]}"; do printf "%s\n" "$s"; done ;;
    omp)
      local s out=""
      for s in "${sampled[@]}"; do out+="${out:+,}$(_omb_range_to_omp "$s")"; done
      printf "%s\n" "$out"
      ;;
    *) echo >&2 "$_OMB_PREFIX invalid format '$fmt' (expected: omp, list, or lines)"; return 1 ;;
  esac
}

# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------
function _omb_print_help() {
  cat <<EOF
Usage: $(basename "$0") [OPTIONS] [QUERIES...]

1-indexed, name-agnostic hardware query utility for omb benchmarks.
  Caches:       1 .. --ncaches   (1 = closest Data/Unified cache; L<n>[d|i] allowed)
  Domains:      1 .. --ndomains  (1 = physical cores -> N = all active CPUs)
  Domain parts: 1 .. --domain-count <D> (part 1 includes lowest CPU ID)

Options:
  --cpus <LIST>             Scope queries to CPU(s) (e.g. 0, 4-7, 0,2,4)
  --domain <D[:P]>          List partitions of level D, or scope queries to D (per part) or D:P
  --cores-per-domain <N>    With --domain <D>, sample up to N physical cores per partition
  --first-thread            With --cores-per-domain, emit only first logical CPU per core
  --omp-places              Format domain output as OMP_PLACES
  --type <TYPE>             Cache type: Data+Unified (default), Data, Unified, Instruction, all
  --all / --min             Combined or minimum single-instance size for --cache (default: max)
  --bytes                   Output cache sizes in bytes
  --all-cpus                Include offline CPUs (default: online only)
  --allowed-cpus            Restrict to process cgroup/cpuset CPUs
  --shell                   Emit shell VAR=val assignments
  --help                    Show this help message and exit

Queries:
  --ncaches, --cache <IDX|L<n>[d|i]>, --caches
  --ndomains, --domain-count <D>, --domains
  --sockets, --cores, --threads, --cpu-list, --cores-per-socket, --threads-per-core
  --min-mhz, --max-mhz
EOF
}

function _omb_emit_shell() {
  if [[ "$2" =~ [^A-Za-z0-9_./-] ]]; then
    printf "%s='%s'\n" "$1" "${2//\'/\'\\\'\'}"
  else
    printf "%s=%s\n" "$1" "$2"
  fi
}

function _omb_print_summary() {
  local cpus="$1" ctype="$2" shell_mode="$3"
  local rows=() line nc nd minm maxm i lvl typ min_b max_b all_b one all min_v
  while IFS= read -r line; do [[ -n "$line" ]] && rows+=("$line"); done < <(_omb_caches_for_cpus "$ctype" "$cpus")
  nc=${#rows[@]}
  nd=$(omb_sysinfo_ndomains "$cpus")
  minm=$(omb_sysinfo_min_mhz "$cpus")
  maxm=$(omb_sysinfo_max_mhz "$cpus")

  if [[ $shell_mode -eq 1 ]]; then
    _omb_emit_shell "SOCKETS" "$(omb_sysinfo_sockets "$cpus")"
    _omb_emit_shell "CORES" "$(omb_sysinfo_cores "$cpus")"
    _omb_emit_shell "THREADS" "$(omb_sysinfo_threads "$cpus")"
    _omb_emit_shell "CPUS" "$(omb_sysinfo_cpus "$cpus")"
    _omb_emit_shell "CORES_PER_SOCKET" "$(omb_sysinfo_cores_per_socket "$cpus")"
    _omb_emit_shell "THREADS_PER_CORE" "$(omb_sysinfo_threads_per_core "$cpus")"
    [[ -n "$minm" ]] && _omb_emit_shell "MIN_MHZ" "$minm"
    [[ -n "$maxm" ]] && _omb_emit_shell "MAX_MHZ" "$maxm"
    _omb_emit_shell "NDOMAINS" "$nd"
    _omb_emit_shell "NCACHES" "$nc"
    for ((i = 1; i <= nc; i++)); do
      read -r lvl typ min_b max_b all_b <<< "${rows[$((i - 1))]}"
      one=$(_omb_format_size "$max_b"); all=$(_omb_format_size "$all_b")
      _omb_emit_shell "CACHE_${i}" "$one"; _omb_emit_shell "CACHE_${i}_ALL" "$all"
      _omb_emit_shell "L${lvl}" "$one";    _omb_emit_shell "L${lvl}_ALL" "$all"
    done
  else
    printf "%-20s : %s\n" \
      "sockets" "$(omb_sysinfo_sockets "$cpus")" \
      "cores" "$(omb_sysinfo_cores "$cpus")" \
      "threads" "$(omb_sysinfo_threads "$cpus")" \
      "cpus" "$(omb_sysinfo_cpus "$cpus")" \
      "cores_per_socket" "$(omb_sysinfo_cores_per_socket "$cpus")" \
      "threads_per_core" "$(omb_sysinfo_threads_per_core "$cpus")"
    [[ -n "$minm" ]] && printf "%-20s : %s\n" "min_mhz" "$minm"
    [[ -n "$maxm" ]] && printf "%-20s : %s\n" "max_mhz" "$maxm"
    printf "%-20s : %d\n" "ndomains" "$nd" "ncaches" "$nc"
    for ((i = 1; i <= nc; i++)); do
      read -r lvl typ min_b max_b all_b <<< "${rows[$((i - 1))]}"
      one=$(_omb_format_size "$max_b"); all=$(_omb_format_size "$all_b")
      if [[ "$min_b" != "$max_b" ]]; then
        min_v=$(_omb_format_size "$min_b")
        printf "%-20s : %s (min: %s, all: %s, %s)\n" "cache_${i}" "$one" "$min_v" "$all" "$typ"
      else
        printf "%-20s : %s (all: %s, %s)\n" "cache_${i}" "$one" "$all" "$typ"
      fi
    done
  fi
}

function _omb_run_queries() {
  local cpus="$1" ctype="$2" cscope="$3" shell_mode="$4" omp_places="$5"
  shift 5
  local tok dfmt
  for tok in "$@"; do
    case "$tok" in
      sockets)          omb_sysinfo_sockets "$cpus" ;;
      cores)            omb_sysinfo_cores "$cpus" ;;
      threads)          omb_sysinfo_threads "$cpus" ;;
      cpu_list)         omb_sysinfo_cpus "$cpus" ;;
      cores_per_socket) omb_sysinfo_cores_per_socket "$cpus" ;;
      threads_per_core) omb_sysinfo_threads_per_core "$cpus" ;;
      max_mhz)          omb_sysinfo_max_mhz "$cpus" ;;
      min_mhz)          omb_sysinfo_min_mhz "$cpus" ;;
      ndomains)         omb_sysinfo_ndomains "$cpus" ;;
      ncaches)          omb_sysinfo_ncaches "$ctype" "$cpus" ;;
      domain_count:*)   omb_sysinfo_domain_count "${tok#domain_count:}" "$cpus" || return 1 ;;
      cache:*)          omb_sysinfo_cache "${tok#cache:}" "$cscope" "$ctype" "$cpus" || return 1 ;;
      caches)
        local rows=() line nc i lvl typ min_b max_b all_b
        while IFS= read -r line; do [[ -n "$line" ]] && rows+=("$line"); done < <(_omb_caches_for_cpus "$ctype" "$cpus")
        nc=${#rows[@]}
        if [[ $shell_mode -eq 1 ]]; then
          _omb_emit_shell "NCACHES" "$nc"
          for ((i = 1; i <= nc; i++)); do
            read -r lvl typ min_b max_b all_b <<< "${rows[$((i - 1))]}"
            _omb_emit_shell "CACHE_${i}" "$(_omb_format_size "$max_b")"
            _omb_emit_shell "CACHE_${i}_ALL" "$(_omb_format_size "$all_b")"
          done
        else
          printf "%3s  %-11s %10s %10s %10s\n" "IDX" "TYPE" "MIN" "ONE(MAX)" "ALL"
          for ((i = 1; i <= nc; i++)); do
            read -r lvl typ min_b max_b all_b <<< "${rows[$((i - 1))]}"
            printf "%3d  %-11s %10s %10s %10s\n" "$i" "$typ" \
              "$(_omb_format_size "$min_b")" "$(_omb_format_size "$max_b")" "$(_omb_format_size "$all_b")"
          done
        fi
        ;;
      domains)
        local nd d
        nd=$(omb_sysinfo_ndomains "$cpus")
        dfmt=$([[ $omp_places -eq 1 ]] && echo "omp" || echo "list")
        if [[ $shell_mode -eq 1 ]]; then
          _omb_emit_shell "NDOMAINS" "$nd"
          for ((d = 1; d <= nd; d++)); do
            _omb_emit_shell "DOMAIN_${d}_COUNT" "$(omb_sysinfo_domain_count "$d" "$cpus")"
            _omb_emit_shell "DOMAIN_${d}" "$(omb_sysinfo_domain "$d" "$dfmt" "$cpus")"
          done
        else
          printf "%3s  %5s  %s\n" "IDX" "COUNT" "DOMAINS"
          for ((d = 1; d <= nd; d++)); do
            printf "%3d  %5d  %s\n" "$d" "$(omb_sysinfo_domain_count "$d" "$cpus")" "$(omb_sysinfo_domain "$d" "$dfmt" "$cpus")"
          done
        fi
        ;;
    esac
  done
}

function omb_sysinfo_main() {
  local shell_mode=0 bytes=0 all_cpus=0 allowed_cpus=0 omp_places=0
  local cscope="one" ctype="Data+Unified" mode="core"
  local req_cpus="" req_dom="" req_part="" k_dom=""
  local -a queries=()

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --shell)        shell_mode=1 ;;
      --bytes)        bytes=1 ;;
      --all-cpus)     all_cpus=1 ;;
      --allowed-cpus) allowed_cpus=1 ;;
      --all)          cscope="all" ;;
      --min)          cscope="min" ;;
      --omp-places)   omp_places=1 ;;
      --first-thread) mode="first" ;;
      --type)
        shift; [[ $# -lt 1 ]] && { echo >&2 "$_OMB_PREFIX missing argument to --type"; return 1; }
        ctype=$(_omb_norm_type "$1") || return 1 ;;
      --cpus)
        shift; [[ $# -lt 1 ]] && { echo >&2 "$_OMB_PREFIX missing argument to --cpus"; return 1; }
        req_cpus="$1" ;;
      --domain)
        shift; [[ $# -lt 1 ]] && { echo >&2 "$_OMB_PREFIX missing argument to --domain"; return 1; }
        if [[ "$1" == *:* ]]; then req_dom="${1%%:*}"; req_part="${1#*:}"; else req_dom="$1"; req_part=""; fi ;;
      --cores-per-domain)
        shift
        if [[ $# -lt 1 ]] || ! [[ "$1" =~ ^[0-9]+$ ]] || [[ "$1" -lt 1 ]]; then
          echo >&2 "$_OMB_PREFIX --cores-per-domain requires a positive integer"; return 1
        fi
        k_dom="$1" ;;
      --sockets)          queries+=("sockets") ;;
      --cores)            queries+=("cores") ;;
      --threads)          queries+=("threads") ;;
      --cpu-list)         queries+=("cpu_list") ;;
      --cores-per-socket) queries+=("cores_per_socket") ;;
      --threads-per-core) queries+=("threads_per_core") ;;
      --max-mhz)          queries+=("max_mhz") ;;
      --min-mhz)          queries+=("min_mhz") ;;
      --ndomains)         queries+=("ndomains") ;;
      --domains)          queries+=("domains") ;;
      --domain-count)
        shift; [[ $# -lt 1 ]] && { echo >&2 "$_OMB_PREFIX missing argument to --domain-count"; return 1; }
        queries+=("domain_count:${1}") ;;
      --ncaches)          queries+=("ncaches") ;;
      --caches)           queries+=("caches") ;;
      --cache)
        shift; [[ $# -lt 1 ]] && { echo >&2 "$_OMB_PREFIX missing argument to --cache"; return 1; }
        queries+=("cache:${1}") ;;
      --help) _omb_print_help; return 0 ;;
      *) echo >&2 "$_OMB_PREFIX unknown option: '$1' (run '$(basename "$0") --help' for usage)"; return 1 ;;
    esac
    shift
  done

  local -a init_args=()
  [[ $all_cpus -eq 1 ]] && init_args+=("--all-cpus")
  [[ $allowed_cpus -eq 1 ]] && init_args+=("--allowed-cpus")
  [[ $bytes -eq 1 ]] && init_args+=("--bytes")
  omb_sysinfo_init "${init_args[@]}" || return 1

  local base_cpus
  base_cpus=$(_omb_resolve_cpus "$req_cpus") || return 1

  # 1. --domain <D> alone: list partitions or sample cores
  if [[ -n "$req_dom" && -z "$req_part" && ${#queries[@]} -eq 0 ]]; then
    local dfmt; dfmt=$([[ $omp_places -eq 1 ]] && echo "omp" || echo "list")
    if [[ -n "$k_dom" ]]; then
      omb_sysinfo_domain_sample "$req_dom" "$k_dom" "$dfmt" "$mode" "$base_cpus"
    else
      omb_sysinfo_domain "$req_dom" "$dfmt" "$base_cpus"
    fi
    return $?
  fi

  # 2. --domain <D:P>: scope to single partition
  if [[ -n "$req_dom" && -n "$req_part" ]]; then
    local pr sc
    pr=$(omb_sysinfo_domain_part "$req_dom" "$req_part" "list" "$base_cpus") || return 1
    sc=$(_omb_resolve_cpus "$pr") || return 1
    if [[ ${#queries[@]} -eq 0 ]]; then
      _omb_print_summary "$sc" "$ctype" "$shell_mode"
    else
      _omb_run_queries "$sc" "$ctype" "$cscope" "$shell_mode" "$omp_places" "${queries[@]}"
    fi
    return $?
  fi

  # 3. --domain <D> with queries: evaluate per partition 1..count
  if [[ -n "$req_dom" && ${#queries[@]} -gt 0 ]]; then
    local ranges r sc
    ranges=$(omb_sysinfo_domain "$req_dom" "list" "$base_cpus") || return 1
    for r in $ranges; do
      sc=$(_omb_resolve_cpus "$r") || return 1
      _omb_run_queries "$sc" "$ctype" "$cscope" "$shell_mode" "$omp_places" "${queries[@]}" || return 1
    done
    return 0
  fi

  # 4. System-wide or --cpus scoped
  if [[ ${#queries[@]} -eq 0 ]]; then
    _omb_print_summary "$base_cpus" "$ctype" "$shell_mode"
  else
    _omb_run_queries "$base_cpus" "$ctype" "$cscope" "$shell_mode" "$omp_places" "${queries[@]}"
  fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  omb_sysinfo_main "$@"
  exit $?
elif [[ -z "${OMB_SYSINFO_LAZY:-}" ]]; then
  omb_sysinfo_init
fi
