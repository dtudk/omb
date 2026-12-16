#!/usr/bin/env python3

"""CLI utility for analyzing and plotting output data from omb benchmarks."""

from __future__ import annotations

import logging
import re
import sys
import typing as T
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import singledispatch
from itertools import permutations
from pathlib import Path
from textwrap import dedent
from typing import Any, Literal

import click
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pyparsing as pp
import xarray as xr

# Check that xarray is recent enough for multi-coordinate groupby / Dataset APIs
try:
    assert tuple(map(int, xr.__version__.split(".")[:3])) >= (
        2024,
        9,
        0,
    ), "xarray too old! Require >= 2024.9.0"
except ValueError:
    pass

_log = logging.getLogger(__name__)

XRData: T.TypeAlias = xr.DataArray | xr.Dataset
XRGroup: T.TypeAlias = xr.core.groupby.DataArrayGroupBy | xr.core.groupby.DatasetGroupBy
XRDataT = T.TypeVar("XRDataT", xr.DataArray, xr.Dataset)

_VALID_SAVE_SUFFIXES: T.Final = {".png", ".svg", ".pdf"}
_INT_RE: T.Final = re.compile(r"\d+")


def _extract_ints(value: str) -> list[int]:
    """Extract all non-negative integer tokens from a place/domain string."""
    return [int(tok) for tok in _INT_RE.findall(str(value))]


def _sample_dataset(ds: XRData | XRGroup) -> XRData:
    """Return a representative DataArray/Dataset from either `XRData` or `XRGroup`."""
    if isinstance(ds, XRGroup):
        first_key = next(iter(ds.groups))
        return ds[first_key]
    return ds


def add_missing_attrs(ds: xr.Dataset) -> xr.Dataset:
    """Return a shallow copy of `ds` with required metadata attributes populated.

    Ensures ``threads`` and ``places`` are present in ``ds.attrs``.
    """
    attrs = dict(ds.attrs)
    attrs["threads"] = len(ds.omb.position_names())
    if "places" not in attrs:
        attrs["places"] = get_places(ds)
    return ds.assign_attrs(attrs)


@xr.register_dataset_accessor("omb")
@xr.register_dataarray_accessor("omb")
class OMBAccessor:
    """Accessor for extracting benchmark-specific data from omb output files.

    Defines coordinate metadata (dtype, description, unit, preferred plotting
    scale, and default reduction).
    """

    @dataclass
    class Coord:
        name: str
        dtype: Any
        description: str
        unit: Any = None
        scale: str | None = None
        reduction: str = "max"

        def __eq__(self, value: object, /) -> bool:
            if isinstance(value, OMBAccessor.Coord):
                return self.name == value.name
            if isinstance(value, str):
                return self.name == value
            return NotImplemented

    DATA: T.Final = [
        Coord("method", "category", "Method"),
        Coord("kernel", "category", "Kernel"),
        Coord("first_touch", np.uint8, "Parallel first touch", "Y/N"),
        Coord("elem_bytes", np.uint8, "Bytes per element", "B"),
        Coord("size", np.float64, "Memory", "MB", "log"),
        Coord("nthreads", np.uint16, "Threads", None, "linear"),
        Coord("cache_tier", "category", "Cache tier"),
        Coord("topology_class", "category", "Topology"),
        Coord("time_min", np.float64, "Minimum time", "s", "log", "min"),
        Coord("time_max", np.float64, "Maximum time", "s", "log", "max"),
        Coord("time_avg", np.float64, "Average time", "s", "log", "mean"),
        Coord("time_std", np.float64, "Std. time", "s", "log", "max"),
        Coord("bandwidth_gbs", np.float64, "Bandwidth", "GB/s", "linear", "max"),
        Coord("gflops", np.float64, "Eff. FLOPS", "G/s", "log", "max"),
    ]

    DIMS: T.Final = ["method", "kernel", "first_touch", "elem_bytes", "size"]
    DIM_DTYPES: T.Final = ["category", "category", np.uint8, np.uint8, np.float64]
    DIM_UNITS: T.Final = [None, None, "Y/N", "B", "MB"]
    DATA_COLUMNS: T.Final = DIMS + [
        "time_min",
        "time_avg",
        "time_std",
        "time_max",
        "bandwidth_gbs",
        "gflops",
    ]
    DATA_UNITS: T.Final = DIM_UNITS + ["s", "s", "s", "s", "GB/s", "G/s"]
    DATA_DTYPES: T.Final = DIM_DTYPES + [np.float64] * 6
    _obj: XRData

    def __init__(self, xarray_obj: XRData):
        self._obj = xarray_obj

    @classmethod
    def get_coord(cls, coord: str) -> Coord:
        """Return the Coord metadata matching `coord`."""
        for position_coord in ("position", "place", "domain"):
            if coord.startswith(position_coord):
                return cls.Coord(coord, "category", "Position")
        return cls.DATA[cls.DATA.index(coord)]

    @property
    def nthreads(self) -> int:
        """Return number of threads in this run."""
        return len(self.position_names())

    @property
    def nbenchmarks(self) -> int:
        """Return number of benchmark entries."""
        return self._obj.sizes["benchmark"]

    @property
    def npositions(self) -> int:
        """Return total number of integer position IDs (max position ID + 1)."""
        ds = self._obj
        max_pos = -1
        for pos in self.position_names():
            for val in np.unique(ds.coords[pos].values.astype(str)):
                nums = _extract_ints(val)
                if nums:
                    max_pos = max(max_pos, max(nums))
        return max_pos + 1

    def coords_alone(self) -> list[str]:
        """Return coordinate names that have only a single unique value."""
        ds = self._obj
        return [
            coord for coord in ds.coords if np.unique(ds.coords[coord].data).size == 1
        ]

    def reduce_count(self, groupby: list[str]) -> xr.DataArray:
        """Reduce duplicate entries along `groupby` using the variable's default reduction.

        When cycling placement permutations (``OMP_PLACES``), multiple rows can map
        to the same ``<position>_count``; this reduces them by max/min/mean according
        to the DataArray's metric metadata.
        """
        da: xr.DataArray = self._obj
        reduction_name = self.get_coord(str(da.name)).reduction
        return getattr(da.groupby(groupby), reduction_name)(keep_attrs=True)

    def fill_symmetric(self) -> xr.Dataset:
        """Fill in missing placement permutations from a symmetric run."""
        _log.info("filling symmetric data")
        ds: xr.Dataset = self._obj.copy()
        places = self.position_names()
        if len(places) < 2:
            return ds

        place_arrays = [ds.coords[p].values.astype(str) for p in places]
        row_tuples = list(zip(*place_arrays))

        tuple_to_indices: dict[tuple[str, ...], list[int]] = {}
        canonical_to_existing: dict[tuple[str, ...], set[tuple[str, ...]]] = {}
        for idx, tup in enumerate(row_tuples):
            tuple_to_indices.setdefault(tup, []).append(idx)
            canonical_to_existing.setdefault(tuple(sorted(tup)), set()).add(tup)

        # Convert place coords to object dtype so variable string lengths don't truncate
        for place in places:
            ds.coords[place] = ds.coords[place].astype(object)

        concat_ds = [ds.reset_coords(places)]
        for canonical, existing in canonical_to_existing.items():
            template_tup = min(existing)
            template_ds = ds.isel(benchmark=tuple_to_indices[template_tup])
            n_rows = template_ds.sizes["benchmark"]
            for perm in sorted(set(permutations(canonical))):
                if perm in existing:
                    continue
                new_coords = {
                    p: ("benchmark", np.full(n_rows, val, dtype=object))
                    for p, val in zip(places, perm)
                }
                concat_ds.append(
                    template_ds.assign_coords(new_coords).reset_coords(places)
                )

        if len(concat_ds) == 1:
            ret_ds = ds
        else:
            ret_ds = xr.concat(
                concat_ds, dim="benchmark", data_vars="all", coords="all"
            ).set_coords(places)
            ret_ds = ret_ds.assign_coords(
                benchmark=np.arange(ret_ds.sizes["benchmark"])
            )

        for place in places:
            ret_ds.coords[place] = ret_ds.coords[place].astype(np.str_)

        return ret_ds

    def _selection_mask(self, coord: str, value: Any) -> np.ndarray:
        """Compute boolean mask along `benchmark` for a scalar or slice selection."""
        values = self._obj.coords[coord].values
        if isinstance(value, slice):
            if value.step is not None:
                raise NotImplementedError("a defined slice step is not supported")
            start, stop = value.start, value.stop
            if start is None and stop is None:
                return np.ones(values.shape, dtype=bool)
            if start is None:
                return values < stop
            if stop is None:
                return start <= values
            return np.logical_and(start <= values, values < stop)
        return values == value

    def drop_sel(self, coord: str, value: Any) -> XRData:
        """Return a subset with entries matching `coord == value` (or in slice) removed."""
        ds = self._obj
        _log.info(f"dropping {value!s} from {coord=}")
        if coord not in ds.coords:
            _log.info(f"{coord=} not existing in the coordinates, silently continuing")
            return ds
        idx = np.logical_not(self._selection_mask(coord, value)).nonzero()[0]
        return ds.isel(benchmark=idx)

    def sel(self, coord: str, value: Any) -> XRData:
        """Return a subset with entries matching `coord == value` (or in slice)."""
        _log.info(f"selecting {value!s} from {coord=}")
        ds = self._obj
        if coord not in ds.coords:
            raise click.BadParameter(
                f"Coordinate '{coord}' not found. Available: {list(ds.coords)}"
            )
        idx = self._selection_mask(coord, value).nonzero()[0]
        if len(idx) == 0:
            _log.warning(f"selection {coord}={value!s} matched 0 benchmark rows")
        return ds.isel(benchmark=idx)

    @property
    def position_name(self) -> str:
        """Return the active position coordinate prefix ('place' or 'domain')."""
        container = (
            self._obj.variables
            if isinstance(self._obj, xr.Dataset)
            else self._obj.coords
        )
        if "place_0" in container:
            return "place"
        return "domain"

    def position_names(self, **kwargs) -> list[str]:
        """Return the list of active position coordinate names (`place_*` or `domain_*`)."""
        if self.position_name == "place":
            return self.place_names(**kwargs)
        return self.domain_names(**kwargs)

    def place_names(self, force: bool = False) -> list[str]:
        """Return the ``place_*`` coordinate names of this object."""
        return get_place_names(self._obj, prefix="place", force=force)

    def domain_names(self, force: bool = False) -> list[str]:
        """Return the ``domain_*`` coordinate names of this object."""
        return get_place_names(self._obj, prefix="domain", force=force)

    def create_position_count_coord(self) -> xr.Dataset:
        """Create a `<position>_count` coordinate counting threads per position."""
        ds: xr.Dataset = self._obj
        position_name = self.position_name
        position_names = self.position_names()
        max_positions = self.npositions
        _log.info(
            f"create_position_count_coord: with {position_name} and {max_positions}"
        )
        count_places = np.zeros((self.nbenchmarks, max_positions), dtype=np.int32)

        for position in position_names:
            vals = ds.coords[position].values.astype(str)
            for uniq_val in np.unique(vals):
                nums = _extract_ints(uniq_val)
                if not nums:
                    continue
                mask = vals == uniq_val
                for ipos in nums:
                    count_places[mask, ipos] += 1

        # Every benchmark row should assign each thread to at least one position
        assert np.all(
            np.sum(count_places, axis=1) >= len(position_names)
        ), "Found benchmark rows with unassigned thread positions"
        count_str = np.array(
            [",".join(row) for row in count_places.astype(np.str_)],
            dtype=np.str_,
        )
        new_count = xr.DataArray(
            data=count_str,
            dims=["benchmark"],
            coords={"benchmark": ds.coords["benchmark"]},
        )
        return ds.assign_coords({f"{position_name}_count": new_count})

    def create_bandwidth_errors(self, coord: str = "bandwidth_gbs") -> xr.Dataset:
        """Return a copy with a `<coord>_err` variable propagated from timing std."""
        ds = self._obj.copy()
        ds[f"{coord}_err"] = ds[coord] * ds["time_std"] / ds["time_min"]
        return ds

    @staticmethod
    def read(file: str | Path) -> xr.Dataset:
        """Read a benchmark file and promote dimension/place columns to coordinates."""
        _log.info(f"reading benchmark: {file!s}")
        ds = read_benchmark(file)
        places = ds.omb.place_names()
        ds = ds.set_coords(ds.omb.DIMS + places)
        ds = ds.assign_coords(
            nthreads=(
                "benchmark",
                np.full(ds.sizes["benchmark"], len(places), dtype=np.uint16),
            )
        )
        return add_missing_attrs(ds)

    def info(self) -> dict[str, dict[str, Any]]:
        """Summarize coordinates and data variables in a compact dictionary."""
        ds: xr.Dataset = self._obj
        max_list = 9

        def extract_numeric(values):
            uniq = np.unique(values.data)
            if len(uniq) < max_list:
                return uniq.tolist()
            return {
                "average": float(values.data.mean()),
                "min": float(values.data.min()),
                "max": float(values.data.max()),
                "unique": len(uniq),
            }

        def extract_str(values):
            uniq = np.unique(values.data.astype(str))
            if len(uniq) < max_list:
                return uniq.tolist()
            return {"unique": len(uniq)}

        def extract(values):
            try:
                if np.issubdtype(values.dtype, np.number):
                    return extract_numeric(values)
            except TypeError:
                pass
            return extract_str(values)

        info_dict: dict[str, dict[str, Any]] = {
            "coords": {coord: extract(ds.coords[coord]) for coord in ds.coords},
        }
        if isinstance(ds, xr.Dataset):
            info_dict["variables"] = {
                var: extract(var_data) for var, var_data in ds.data_vars.items()
            }
        return info_dict


def read_benchmark(file: str | Path) -> xr.Dataset:
    """Read a whitespace-delimited omb benchmark output file into an xarray Dataset."""
    with open(file, encoding="utf-8") as fh:
        first_line = fh.readline().split()

    if not first_line:
        raise click.BadParameter(f"Benchmark file '{file}' is empty.")

    nplaces = len(first_line) - len(OMBAccessor.DATA_COLUMNS)
    if nplaces < 0:
        raise click.BadParameter(
            f"Benchmark file '{file}' has {len(first_line)} columns, "
            f"expected at least {len(OMBAccessor.DATA_COLUMNS)}."
        )

    places = [f"place_{i}" for i in range(nplaces)]
    dtypes = {place: str for place in places}

    df = pd.read_csv(
        file,
        sep=r"\s+",
        names=places + OMBAccessor.DATA_COLUMNS,
        dtype=dtypes,
        index_col=None,
    )
    df = df.rename_axis("benchmark")

    # Round size to a consistent precision so groupby matches near-identical sizes
    size = df["size"]
    min_size = size.min()
    if min_size > 0:
        precision = min_size / 1000
        decimals = max(0, int(np.ceil(np.log10(1.0 / precision))))
        df["size"] = size.round(decimals)

    conv: dict[str, Any] = dict(zip(OMBAccessor.DATA_COLUMNS, OMBAccessor.DATA_DTYPES))
    conv.update({place: "category" for place in places})
    df = df.astype(conv)

    return df.to_xarray()


def _concat_experiments(dss: Sequence[xr.Dataset]) -> xr.Dataset:
    """Concatenate datasets along `benchmark`, handling differing thread counts cleanly."""
    if len(dss) == 1:
        return dss[0]

    pos_sets = [tuple(ds.omb.position_names()) for ds in dss]
    if len(set(pos_sets)) > 1:
        # Different thread counts: drop per-thread place/domain coords and keep `nthreads`
        cleaned = [ds.drop_vars(ds.omb.position_names(), errors="ignore") for ds in dss]
        ds = xr.concat(cleaned, dim="benchmark", data_vars="all", coords="all")
        ds = ds.assign_coords(benchmark=np.arange(ds.sizes["benchmark"]))
        return ds

    ds = xr.concat(dss, dim="benchmark", data_vars="all", coords="all")
    ds = ds.assign_coords(benchmark=np.arange(ds.sizes["benchmark"]))
    return add_missing_attrs(ds)


def merge_files(
    files: Sequence[str | Path],
    reader: Callable[[str | Path], xr.Dataset] = OMBAccessor.read,
) -> xr.Dataset:
    """Read and concatenate one or more benchmark files along `benchmark`."""
    dss = [reader(file) for file in files]
    return _concat_experiments(dss)


def argsort_places(places: Sequence[Any]) -> np.ndarray:
    """Return sort indices for a sequence of place/domain specifications.

    Entries are sorted numerically by their constituent integer IDs; shorter
    specifications sort before longer ones with the same prefix.

    Examples
    --------
    >>> places = ["12", "0,4", "2,3", "2,1", "2"]
    >>> [places[i] for i in argsort_places(places)]
    ['0,4', '2', '2,1', '2,3', '12']
    """
    if len(places) == 0:
        return np.array([], dtype=np.intp)

    split_places = [_extract_ints(place) for place in places]
    n_places = max((len(p) for p in split_places), default=0)
    if n_places == 0:
        return np.argsort(np.asarray(places, dtype=str))

    padded = np.array(
        [lst + [-1] * (n_places - len(lst)) for lst in split_places],
        dtype=np.int64,
    ).T
    return np.lexsort(padded[::-1])


def seq_remove(seq: list | tuple | set | dict, items: Sequence[Any]) -> Any:
    """Return a copy of `seq` with any elements in `items` removed."""
    obj_type = type(seq)
    item_set = set(items)
    if isinstance(seq, (list, tuple, set)):
        return obj_type(x for x in seq if x not in item_set)
    return obj_type((k, v) for k, v in seq.items() if k not in item_set)


def _get_grouper_coords(groupers) -> list[OMBAccessor.Coord]:
    """Return `Coord` metadata objects for each xarray grouper."""
    coords = []
    for grouper in groupers:
        name = grouper.name
        try:
            coords.append(OMBAccessor.get_coord(name))
        except ValueError:
            coords.append(OMBAccessor.Coord(name, name, name))
    return coords


def _coords_to_description(coords: Sequence[OMBAccessor.Coord]) -> str:
    return ", ".join(coord.description for coord in coords)


def _coord_index(coords: Sequence[OMBAccessor.Coord], name: str | None) -> int:
    if name is None:
        return -1
    for i, coord in enumerate(coords):
        if coord.name == name:
            return i
    return -1


def _coord_indices(
    coords: Sequence[OMBAccessor.Coord], names: Sequence[str | None]
) -> list[int]:
    idxs = []
    for name in names:
        idx = _coord_index(coords, name)
        if idx >= 0:
            idxs.append(idx)
    return idxs


def _remove_indices(values: Any, idxs: Sequence[int]) -> list[Any]:
    if not idxs:
        return values
    if not isinstance(values, tuple):
        values = (values,)
    idx_set = set(idxs)
    return [v for i, v in enumerate(values) if i not in idx_set]


def _values_to_title(value: Any, delim: str = ", ") -> str:
    if isinstance(value, (list, tuple)):
        return delim.join(map(str, value))
    return str(value)


@singledispatch
def sorted_places(places: Sequence[Any]) -> list[Any]:
    """Return a place list sorted numerically by constituent placement IDs."""
    idx = argsort_places(places)
    return [places[i] for i in idx]


@sorted_places.register(xr.DataArray)
@sorted_places.register(xr.Dataset)
def _(da: XRDataT) -> XRDataT:
    """Sort any active place/domain dimensions on an xarray object."""
    isel = {
        place: argsort_places(da.coords[place].values)
        for place in da.omb.position_names()
        if place in da.dims
    }
    return da.isel(isel) if isel else da


def squeeze_coords(dx: XRDataT, coords: Sequence[str]) -> XRDataT:
    """Move length-1 coordinates in `coords` into `dx.attrs` and drop them."""
    new_attrs = dict(dx.attrs)
    to_drop = []
    for coord in coords:
        uniq_coord = np.unique(dx[coord].data)
        if len(uniq_coord) == 1:
            new_attrs[coord] = uniq_coord[0]
            to_drop.append(coord)
    if not to_drop:
        return dx
    return dx.reset_coords(to_drop, drop=True).assign_attrs(new_attrs)


def get_place_names(
    dx: XRData, prefix: str = "place", force: bool = False
) -> list[str]:
    """Retrieve placement coordinate names ``[f"{prefix}_0", ..., f"{prefix}_{n-1}"]``."""
    if not force and "thread" in dx.sizes:
        threads = dx.sizes["thread"]
        return [f"{prefix}_{i}" for i in range(threads)]

    container = dx.variables if isinstance(dx, xr.Dataset) else dx.coords
    threads = 0
    while f"{prefix}_{threads}" in container:
        threads += 1
    return [f"{prefix}_{i}" for i in range(threads)]


def get_places(dx: XRData) -> list[str]:
    """Collect and numerically sort all unique place/domain values in `dx`."""
    place_names = dx.omb.position_names(force=True)
    places: set[str] = set()
    for place in place_names:
        places.update(map(str, dx.coords[place].values))
    return sorted_places(list(places))


def parse_size(
    size: str, default: Literal["B", "KB", "MB", "GB", "TB"] | None = None
) -> float:
    """Parse a byte-size string (e.g. '48KB', '1.3MB', '2G') into kilobytes."""
    p_int = pp.Word(pp.nums)
    p_float = pp.Combine(p_int + "." + pp.Optional(p_int))
    number = pp.Or([p_int, p_float]).add_parse_action(lambda toks: float(toks[0]))

    default_upper = default.upper() if default is not None else None

    def suppress_suffixes(*suffixes: str):
        is_default = default_upper in (s.upper() for s in suffixes)
        match = pp.MatchFirst(
            [pp.Suppress(pp.CaselessLiteral(suffix)) for suffix in suffixes]
        )
        return pp.Optional(match) if is_default else match

    b = number.copy().add_parse_action(lambda toks: toks[0] / 1024) + suppress_suffixes(
        "B"
    )
    kb = number.copy().add_parse_action(lambda toks: toks[0]) + suppress_suffixes(
        "KB", "K"
    )
    mb = number.copy().add_parse_action(
        lambda toks: toks[0] * 1024
    ) + suppress_suffixes("MB", "M")
    gb = number.copy().add_parse_action(
        lambda toks: toks[0] * 1024**2
    ) + suppress_suffixes("GB", "G")
    tb = number.copy().add_parse_action(
        lambda toks: toks[0] * 1024**3
    ) + suppress_suffixes("TB", "T")

    # Place any optional-suffix default rule last so explicit suffixes match first
    rules = [("MB", mb), ("GB", gb), ("TB", tb), ("KB", kb), ("B", b)]
    ordered = [r for name, r in rules if name != default_upper] + [
        r for name, r in rules if name == default_upper
    ]
    return pp.MatchFirst(ordered).parse_string(size.strip(), parse_all=True)[0]


def _parse_domain_spec(domains_spec: str, max_res: int) -> list[np.ndarray]:
    """Parse an OMP_PLACES-style domain specification into lists of place IDs.

    Supports OpenMP ``start:length[:stride]`` intervals, braced groups
    ``{...}[:num-places[:stride]]``, and implicit continuation ranges
    ``:length[:stride]`` / ``::stride``.
    """
    pint = pp.Word(pp.nums).add_parse_action(lambda toks: int(toks[0]))
    COLON = pp.Suppress(":")
    LBRACE, RBRACE = pp.Literal.using_each("{}")
    NOT_BRACES = pp.NotAny(pp.Or([LBRACE, RBRACE]))

    def OrGroups(*exprs):
        return pp.Or([pp.Group(expr) for expr in exprs])

    cur_res = -1

    def make_range(start: int, length: int, stride: int) -> list[int]:
        nonlocal cur_res
        if length <= 0 or stride <= 0:
            raise click.BadParameter(
                f"Invalid domain interval (start={start}, length={length}, stride={stride}); "
                "length and stride must be positive."
            )
        res = [start + i * stride for i in range(length)]
        cur_res = max(max(res), cur_res)
        return res

    def res_start_len_stride(toks):
        start, length, stride = toks
        return make_range(start, length, stride)

    def res_start_len(toks):
        start, length = toks
        return make_range(start, length, 1)

    def res_len_stride(toks):
        length, stride = toks
        return make_range(cur_res + 1, length, stride)

    def res_len(toks):
        return make_range(cur_res + 1, toks[0], 1)

    def res_stride_to_end(toks):
        nonlocal cur_res
        stride = toks[0]
        if stride <= 0:
            raise click.BadParameter("Domain stride must be positive.")
        res = list(range(cur_res + 1, max_res, stride))
        if not res:
            raise click.BadParameter(
                "Unspecified domain stride resulting in a domain of 0 places."
            )
        cur_res = max(max(res), cur_res)
        return res

    res = pint("res")
    res_interval = OrGroups(
        (res + COLON + pint("length") + COLON + pint("stride")).add_parse_action(
            res_start_len_stride
        )
        | (res + COLON + pint("length")).add_parse_action(res_start_len)
        | res,
        (COLON + pint("length") + COLON + pint("stride")).add_parse_action(
            res_len_stride
        )
        | (COLON + pint("length")).add_parse_action(res_len),
        (COLON + COLON + pint("stride")).add_parse_action(res_stride_to_end),
    )("res-interval")
    res_list = pp.DelimitedList(res_interval, delim="," + NOT_BRACES)

    place = pp.nested_expr(LBRACE, RBRACE, content=res_list)("place")
    p_interval = (
        OrGroups(
            place + pp.Group(COLON + COLON + pint("stride")),
            place + pp.Group(COLON + pint("num-places") + COLON + pint("stride"))
            | place + pp.Group(COLON + pint("num-places")),
        )
        | place
    )("p-interval")

    grammar = pp.DelimitedList(p_interval | res_interval, delim=",")

    def extract_domain(result) -> np.ndarray:
        flat: list[int] = []
        for item in result:
            if isinstance(item, (list, pp.ParseResults)):
                flat.extend(int(x) for x in item)
            else:
                flat.append(int(item))
        return np.array(flat, dtype=np.int32)

    place_domains: list[np.ndarray] = []
    _log.info(f"domains_grammar: {domains_spec}")
    for i, result in enumerate(grammar.parse_string(domains_spec, parse_all=True), 1):
        _log.info(f"domains_grammar[{i}]: {result}")
        if isinstance(result[0], pp.ParseResults):
            if not isinstance(result[0][0], pp.ParseResults):
                place_domains.append(extract_domain(result))
            else:
                assert len(result) == 2
                domain = extract_domain(result[0])
                cur_res = max(cur_res, int(domain.max()))
                stride = len(domain)
                strides = result[1]
                if "stride" in strides:
                    stride = strides["stride"]
                if "num-places" in strides:
                    num_places = strides["num-places"]
                else:
                    num_places = max(
                        1, (max_res - int(domain.min()) + stride - 1) // stride
                    )

                for dist in range(num_places):
                    place_domains.append(domain + dist * stride)
                    max_res = max(max_res, int(place_domains[-1].max()) + 1)
            max_res = max(max_res, int(place_domains[-1].max()) + 1)
        else:
            place_domains.append(np.array(list(result), dtype=np.int32))

    return place_domains


@dataclass
class ExperimentStack:
    experiments: list[XRData | XRGroup] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.experiments)

    def __iter__(self):
        yield from self.experiments

    def push(self, experiment: XRData | XRGroup) -> None:
        """Push an experiment or GroupBy onto the stack."""
        self.experiments.append(experiment)
        dims = getattr(experiment, "dims", type(experiment).__name__)
        _log.info(f"experiment_stack: pushed[{len(self.experiments)}] dims={dims}")

    def pop(self) -> XRData | XRGroup:
        """Pop the latest experiment off the stack."""
        if not self.experiments:
            raise click.UsageError("Cannot pop from an empty experiment stack.")
        _log.info(f"experiment_stack: popping experiment {len(self.experiments) - 1}")
        return self.experiments.pop()

    @property
    def experiment(self) -> XRData | XRGroup:
        """Return the latest experiment on the stack."""
        if not self.experiments:
            raise click.UsageError("No experiment on stack.")
        return self.experiments[-1]


@dataclass(frozen=True)
class CacheSpec:
    """Single CPU cache level parsed from CLI input (stored in MB to match `size`)."""

    level: int
    raw: str
    size_mb: float

    @property
    def label(self) -> str:
        return f"L{self.level}"

    @property
    def annotation(self) -> str:
        return f"{self.label}\n{self.raw}"


def _parse_caches_option(
    ctx: click.Context | None, param: click.Parameter | None, values: tuple[str, ...]
) -> list[CacheSpec]:
    """Parse one or more cache size lists into ordered `CacheSpec` entries (L1, L2, ...)."""
    tokens: list[str] = []
    for item in values:
        tokens.extend(tok for tok in re.split(r"[,;\s]+", item.strip()) if tok)

    caches: list[CacheSpec] = []
    for level, tok in enumerate(tokens, start=1):
        try:
            size_mb = parse_size(tok, default="MB") / 1024.0
        except pp.ParseException as exc:
            raise click.BadParameter(
                f"Invalid cache size '{tok}'. Expected e.g. '48KB', '1.3MB', '12MB'."
            ) from exc
        if size_mb <= 0:
            raise click.BadParameter(f"Cache size '{tok}' must be positive.")
        if caches and size_mb < caches[-1].size_mb:
            _log.warning(
                f"cache sizes are not in ascending order: "
                f"{caches[-1].label}={caches[-1].raw} > L{level}={tok}"
            )
        caches.append(CacheSpec(level=level, raw=tok, size_mb=size_mb))
    return caches


def _cache_level_tag(size_mb: float, caches: Sequence[CacheSpec]) -> str:
    """Return the first cache level that fits `size_mb`, or `>L<n>` if larger than all."""
    for cache in caches:
        if size_mb <= cache.size_mb:
            return cache.label
    return f">{caches[-1].label}"


def _cache_tier_order(caches: Sequence[CacheSpec]) -> list[str]:
    """Return ordered human-readable cache tier labels (L1, L2, ..., >Ln)."""
    labels = [f"{c.label} (≤{c.raw})" for c in caches]
    labels.append(f">{caches[-1].label} (>{caches[-1].raw})")
    return labels


def _cache_tier_label(size_mb: float, caches: Sequence[CacheSpec]) -> str:
    """Return the human-readable cache tier label for `size_mb`."""
    for cache in caches:
        if size_mb <= cache.size_mb:
            return f"{cache.label} (≤{cache.raw})"
    return f">{caches[-1].label} (>{caches[-1].raw})"


def _assign_cache_tier(ds: XRDataT, caches: Sequence[CacheSpec]) -> XRDataT:
    """Attach a `cache_tier` coordinate classifying each benchmark row's `size`."""
    sizes = ds.coords["size"].values
    tiers = np.array(
        [_cache_tier_label(float(s), caches) for s in sizes], dtype=np.str_
    )
    return ds.assign_coords(cache_tier=("benchmark", tiers))


@dataclass
class _FacetPlot:
    """Lightweight matplotlib FacetGrid container compatible with `_iter_and_plot`."""

    fig: Any
    axs: np.ndarray
    name_dicts: np.ndarray


def _make_facet_plot(
    col_vals: list[Any] | None,
    row_vals: list[Any] | None,
    col_name: str | None = None,
    row_name: str | None = None,
    *,
    sharex: bool = True,
    sharey: bool = True,
    panel_width: float = 4.2,
    panel_height: float = 3.4,
) -> _FacetPlot:
    """Create a matplotlib figure + 2D axes/name_dicts grid for faceted custom plots."""
    if col_vals is None and row_vals is None:
        fig, ax = plt.subplots(figsize=(panel_width * 1.45, panel_height * 1.3))
        axs = np.array([[ax]], dtype=object)
        name_dicts = np.array([[{}]], dtype=object)
        return _FacetPlot(fig=fig, axs=axs, name_dicts=name_dicts)

    if row_vals is None and col_vals is not None:
        n = len(col_vals)
        ncols = max(1, int(n**0.5 + 0.51))
        nrows = int(np.ceil(n / ncols))
        fig, raw_axs = plt.subplots(
            nrows,
            ncols,
            figsize=(panel_width * ncols, panel_height * nrows),
            sharex=sharex,
            sharey=sharey,
            squeeze=False,
        )
        name_dicts = np.full((nrows, ncols), None, dtype=object)
        for idx, ax in enumerate(raw_axs.flat):
            if idx < n:
                r, c = divmod(idx, ncols)
                name_dicts[r, c] = {col_name: col_vals[idx]}
                ax.set_title(f"{col_name} = {col_vals[idx]}")
            else:
                ax.set_visible(False)
        return _FacetPlot(fig=fig, axs=raw_axs, name_dicts=name_dicts)

    if col_vals is None and row_vals is not None:
        nrows = len(row_vals)
        fig, raw_axs = plt.subplots(
            nrows,
            1,
            figsize=(panel_width * 1.45, panel_height * nrows),
            sharex=sharex,
            sharey=sharey,
            squeeze=False,
        )
        name_dicts = np.full((nrows, 1), None, dtype=object)
        for r, rv in enumerate(row_vals):
            name_dicts[r, 0] = {row_name: rv}
            raw_axs[r, 0].set_title(f"{row_name} = {rv}")
        return _FacetPlot(fig=fig, axs=raw_axs, name_dicts=name_dicts)

    assert col_vals is not None and row_vals is not None
    nrows, ncols = len(row_vals), len(col_vals)
    fig, raw_axs = plt.subplots(
        nrows,
        ncols,
        figsize=(panel_width * ncols, panel_height * nrows),
        sharex=sharex,
        sharey=sharey,
        squeeze=False,
    )
    name_dicts = np.full((nrows, ncols), None, dtype=object)
    for r, rv in enumerate(row_vals):
        for c, cv in enumerate(col_vals):
            name_dicts[r, c] = {row_name: rv, col_name: cv}
            raw_axs[r, c].set_title(f"{row_name} = {rv}, {col_name} = {cv}")
    return _FacetPlot(fig=fig, axs=raw_axs, name_dicts=name_dicts)


_DATA_METRIC_NAMES: T.Final = {
    "time_min",
    "time_max",
    "time_avg",
    "time_std",
    "bandwidth_gbs",
    "gflops",
}


def _baseline_meta(obj: XRData) -> dict[str, Any] | None:
    """Return baseline normalization metadata if present on `obj.attrs`."""
    meta = obj.attrs.get("baseline")
    return meta if isinstance(meta, dict) else None


def _metric_display(da: XRData, coord: str) -> tuple[str, str | None]:
    """Return `(description, unit)` for `coord`, accounting for active baseline normalization."""
    try:
        info = da.omb.get_coord(coord)
        desc, unit = info.description, info.unit
    except ValueError:
        desc, unit = coord, None

    base = _baseline_meta(da)
    if base is not None and coord in _DATA_METRIC_NAMES:
        mode = base["mode"]
        bdesc = base["desc"]
        if mode == "ratio":
            return f"{desc} / baseline ({bdesc})", "×"
        if mode == "pct":
            return f"{desc} Δ vs {bdesc}", "%"
        return f"{desc} − baseline ({bdesc})", unit
    return desc, unit


def _format_coord_label(da: XRData, coord: str) -> str:
    """Format an axis label like `'Bandwidth [GB/s]'` from `OMBAccessor` metadata."""
    desc, unit = _metric_display(da, coord)
    return f"{desc} [{unit}]" if unit else desc


def _annotate_baseline(plot_obj: Any, base: dict[str, Any] | None) -> None:
    """Draw a subtle horizontal reference line at `1.0` (ratio) or `0.0` (pct/diff)."""
    if base is None:
        return
    ref = float(base["ref"])
    for ax in _get_plot_axes(plot_obj):
        ax.axhline(ref, color="0.25", linestyle=":", linewidth=1.1, zorder=2)


def _ordered_unique(
    values: Sequence[Any], coord: str, caches: Sequence[CacheSpec] = ()
) -> list[Any]:
    """Return unique coordinate values in a natural display order."""
    if coord == "cache_tier" and caches:
        present = set(map(str, values))
        return [lbl for lbl in _cache_tier_order(caches) if lbl in present]
    arr = np.asarray(values)
    uniq = list(np.unique(arr))
    if coord.startswith(("place", "domain")):
        return sorted_places([str(u) for u in uniq])
    return uniq


@dataclass
class ExperimentContext:
    stack: ExperimentStack = field(default_factory=ExperimentStack)
    caches: list[CacheSpec] = field(default_factory=list)


CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}

pass_exps = click.make_pass_decorator(ExperimentContext, ensure=True)
arg_experiment = click.argument(
    "experiment",
    type=click.Path(exists=True),
    nargs=1,
    callback=lambda ctx, param, value: merge_files([value]),
)


@dataclass
class PlotSave:
    file: str | None

    def __post_init__(self):
        if not self:
            return
        if Path(self.file).suffix.lower() not in _VALID_SAVE_SUFFIXES:
            self.file += ".png"

    def save(self, fig, **kwargs) -> None:
        if not self:
            return
        try:
            out_path = Path(self.file.format(**kwargs))
        except KeyError as exc:
            raise click.UsageError(
                f"Save path '{self.file}' references missing placeholder {exc}. "
                "Use '{group}' only after a 'groupby' command."
            ) from exc
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path)

    def __bool__(self) -> bool:
        return self.file is not None


plot_save = click.option(
    "--save",
    type=str,
    default=None,
    help=dedent(
        """\
        Store the images in an output file using `fig.savefig`.

        Use {group} to substitute the current group value(s) in the filename."""
    ),
    callback=lambda ctx, param, value: PlotSave(value),
)

plot_caches = click.option(
    "--caches",
    type=str,
    multiple=True,
    callback=_parse_caches_option,
    help=dedent(
        """\
        Highlight cache sizes in plots, ordered by access level (L1, L2, L3, ...).

        Accepts comma-, semicolon-, or space-separated sizes (e.g. '48KB,1.3MB,12MB')
        or repeated flags. Bare numbers default to MB."""
    ),
)


def add_options(options):
    def _add_options(func):
        for option in reversed(options):
            func = option(func)
        return func

    return _add_options


def _echo(obj: Any) -> None:
    click.echo(obj)


def _pprint(obj: Any) -> None:
    try:
        from rich.pretty import pprint
    except ImportError:
        from pprint import pprint
    pprint(obj)


@click.group(chain=True, invoke_without_command=True, context_settings=CONTEXT_SETTINGS)
@arg_experiment
@pass_exps
@click.option("--log", is_flag=True, help="Write INFO logs to stdout and analyze.log.")
@plot_caches
def cli(
    exps: ExperimentContext,
    experiment: xr.Dataset,
    log: bool,
    caches: list[CacheSpec],
):
    """CLI for analyzing and plotting omb benchmark results."""
    if log:
        handlers = [
            logging.StreamHandler(stream=sys.stdout),
            logging.FileHandler("analyze.log"),
        ]
        logging.basicConfig(handlers=handlers, level=logging.INFO, force=True)

    exps.caches = caches
    exps.stack.push(experiment)


@cli.command("push")
@arg_experiment
@pass_exps
def push_experiment(exps: ExperimentContext, experiment: xr.Dataset):
    """Add a new experiment to the stack to analyze."""
    exps.stack.push(experiment)


@cli.command("pop")
@pass_exps
def pop_experiment(exps: ExperimentContext):
    """Remove the latest experiment from the stack."""
    exps.stack.pop()


@cli.command("merge")
@arg_experiment
@pass_exps
def merge_experiment(exps: ExperimentContext, experiment: xr.Dataset):
    """Merge another benchmark experiment into the current one."""
    old_experiment = exps.stack.pop()
    if isinstance(old_experiment, XRGroup):
        raise click.UsageError("Cannot merge into a grouped experiment; pop first.")
    exps.stack.push(_concat_experiments([old_experiment, experiment]))


def _parse_selections(ds: XRData, selections: str) -> list[tuple[str, Any]]:
    """Parse comma-separated `coord=value`, `coord=min:max`, or bare `name` selections."""

    def conv(
        name_coord: str, coord: xr.DataArray, raw: str, allow_empty: bool = False
    ) -> Any:
        raw_stripped = raw.strip()
        if allow_empty and raw_stripped == "":
            return None
        val: Any = raw_stripped
        if name_coord == "size":
            try:
                # parse_size returns KB; `size` coordinate is stored in MB
                val = parse_size(raw_stripped) / 1024.0
            except pp.ParseException:
                pass
        try:
            return coord.dtype.type(val)
        except TypeError:
            # Non-numpy dtype (e.g. pandas Categorical / string)
            return val
        except ValueError as exc:
            raise click.BadParameter(
                f"Cannot parse '{raw}' for coordinate '{name_coord}' (dtype={coord.dtype})."
            ) from exc

    selects: list[tuple[str, Any]] = []
    for item in selections.split(","):
        if "=" not in item:
            selects.append((item.strip(), None))
            continue

        name_coord, value = item.split("=", maxsplit=1)
        name_coord = name_coord.strip()
        if name_coord not in ds.coords:
            selects.append((name_coord, value))
            continue

        coord = ds.coords[name_coord]
        if ":" in value:
            parts = value.split(":")
            if len(parts) > 2:
                raise click.BadParameter(
                    f"Slice step is not supported in selection '{item}'."
                )
            r_min = conv(name_coord, coord, parts[0], allow_empty=True)
            r_max = conv(name_coord, coord, parts[1], allow_empty=True)
            selects.append((name_coord, slice(r_min, r_max)))
        else:
            selects.append((name_coord, conv(name_coord, coord, value)))

    return selects


@cli.command("select")
@click.argument("selections", type=str)
@pass_exps
def select_experiment(exps: ExperimentContext, selections: str):
    """Reduce the dataset by selecting values/ranges from coordinates or a variable."""
    ds = exps.stack.experiment
    if isinstance(ds, XRGroup):
        raise click.UsageError(
            "Cannot run 'select' on a grouped experiment; pop first."
        )

    for coord, value in _parse_selections(ds, selections):
        if value is None:
            if coord not in ds:
                raise click.BadParameter(f"Variable '{coord}' not found in dataset.")
            ds = ds[coord]
        else:
            ds = ds.omb.sel(coord, value)

    exps.stack.push(ds)


@cli.command("drop")
@click.argument("selections", type=str)
@pass_exps
def drop_experiment(exps: ExperimentContext, selections: str):
    """Reduce the dataset by dropping coordinate values/ranges or whole coordinates."""
    ds = exps.stack.experiment
    if isinstance(ds, XRGroup):
        raise click.UsageError("Cannot run 'drop' on a grouped experiment; pop first.")

    for coord, value in _parse_selections(ds, selections):
        if value is None:
            if coord in ds.coords or (
                isinstance(ds, xr.Dataset) and coord in ds.data_vars
            ):
                ds = ds.drop_vars(coord)
            else:
                _log.info(f"coordinate {coord!r} does not exist, silently continuing.")
        else:
            ds = ds.omb.drop_sel(coord, value)

    exps.stack.push(ds)


@cli.command("baseline")
@click.option(
    "--file",
    "baseline_file",
    type=click.Path(exists=True),
    default=None,
    help=(
        "Use an external benchmark file as the baseline (allowing TARGET to also "
        "filter it, e.g. 'baseline --file ref.benchmark kernel=do')."
    ),
)
@click.option(
    "--mode",
    type=click.Choice(["ratio", "pct", "diff"]),
    default="ratio",
    show_choices=True,
    help=(
        "Normalization mode: 'ratio' (val / base), "
        "'pct' (100 * (val - base) / base), or 'diff' (val - base)."
    ),
)
@click.option(
    "--reduce",
    "reduce_func",
    type=click.Choice(["auto", "max", "min", "mean", "median"]),
    default="auto",
    show_choices=True,
    help="Reduction used when multiple baseline rows share the same alignment keys.",
)
@click.option(
    "--drop-baseline/--keep-baseline",
    "drop_baseline",
    default=False,
    help="Exclude the baseline rows themselves from the output (in-dataset baseline only).",
)
@click.argument("target", type=str)
@pass_exps
def baseline_command(
    exps: ExperimentContext,
    target: str,
    baseline_file: str | None,
    mode: str,
    reduce_func: str,
    drop_baseline: bool,
):
    """Normalize metrics against a baseline slice or external benchmark file.

    TARGET is either a selection (`coord=value`, e.g. `kernel=do`) or a path to
    an external benchmark file. Put options before TARGET in chained commands.

    \b
    Examples:
    - baseline kernel=do
    - baseline --mode pct --drop-baseline first_touch=0
    - baseline reference.benchmark
    - baseline --file reference.benchmark --mode ratio kernel=do
    """
    ds = exps.stack.experiment
    if isinstance(ds, XRGroup):
        raise click.UsageError(
            "Cannot run 'baseline' on a grouped experiment; pop first."
        )

    selections: str | None = target
    if baseline_file is None and "=" not in target and Path(target).is_file():
        baseline_file = target
        selections = None

    base_ds: XRData = OMBAccessor.read(baseline_file) if baseline_file else ds
    pinned_coords: set[str] = set()
    parsed_sels: list[tuple[str, Any]] = []

    if selections is not None:
        parsed_sels = _parse_selections(base_ds, selections)
        for coord, value in parsed_sels:
            if value is None:
                raise click.BadParameter(
                    f"Baseline selection '{coord}' must have the form 'coord=value'."
                )
            base_ds = base_ds.omb.sel(coord, value)
            pinned_coords.add(coord)

    if base_ds.sizes["benchmark"] == 0:
        raise click.UsageError("Baseline selection matched 0 benchmark rows.")

    work_ds = ds
    if drop_baseline and baseline_file is None and parsed_sels:
        match_all = np.ones(work_ds.sizes["benchmark"], dtype=bool)
        for coord, value in parsed_sels:
            if coord in work_ds.coords:
                match_all &= work_ds.omb._selection_mask(coord, value)
        keep_idx = np.logical_not(match_all).nonzero()[0]
        work_ds = work_ds.isel(benchmark=keep_idx)

    # Determine shared alignment coordinates (excluding pinned baseline coords)
    pos_mismatch = bool(baseline_file) and (
        set(work_ds.omb.position_names()) != set(base_ds.omb.position_names())
    )
    exclude = {"benchmark"} | pinned_coords
    if pos_mismatch:
        exclude |= (
            set(work_ds.omb.position_names())
            | set(base_ds.omb.position_names())
            | {"nthreads"}
        )

    join_cols = [c for c in work_ds.coords if c in base_ds.coords and c not in exclude]
    if not join_cols:
        raise click.UsageError(
            "No shared coordinates found to align dataset with baseline."
        )

    is_dataset = isinstance(work_ds, xr.Dataset)
    data_vars = list(work_ds.data_vars) if is_dataset else [str(work_ds.name)]
    base_vars = (
        list(base_ds.data_vars)
        if isinstance(base_ds, xr.Dataset)
        else [str(base_ds.name)]
    )
    data_vars = [v for v in data_vars if v in base_vars]
    if not data_vars:
        raise click.UsageError("Dataset and baseline share no data variables.")

    if reduce_func == "auto":
        agg_map = {v: OMBAccessor.get_coord(v).reduction for v in data_vars}
    else:
        agg_map = {v: reduce_func for v in data_vars}

    work_coords = [c for c in work_ds.coords if c != "benchmark"]
    work_df = _dataset_to_frame_multi(work_ds, data_vars, work_coords)
    base_df = _dataset_to_frame_multi(base_ds, data_vars, join_cols)

    base_agg = (
        base_df.groupby(join_cols, observed=True, sort=False)[data_vars]
        .agg(agg_map)
        .reset_index()
    )

    merged = work_df.merge(base_agg, on=join_cols, how="left", suffixes=("", "__base"))
    unmatched = merged[f"{data_vars[0]}__base"].isna()
    if unmatched.any():
        _log.warning(
            f"baseline: dropping {int(unmatched.sum())} rows with no matching baseline entry"
        )
        merged = merged.loc[~unmatched].copy()

    if merged.empty:
        raise click.UsageError(
            "No rows matched between the dataset and baseline on alignment coordinates "
            f"{join_cols}."
        )

    for v in data_vars:
        num = merged[v].to_numpy(dtype=np.float64)
        den = merged[f"{v}__base"].to_numpy(dtype=np.float64)
        if mode == "ratio":
            merged[v] = np.where(den != 0, num / den, np.nan)
        elif mode == "pct":
            merged[v] = np.where(den != 0, 100.0 * (num - den) / den, np.nan)
        else:
            merged[v] = num - den

    merged = (
        merged.drop(columns=[f"{v}__base" for v in data_vars])
        .reset_index(drop=True)
        .rename_axis("benchmark")
    )

    ds_out: XRData = merged.to_xarray().set_coords(work_coords)
    # Restore string dtype on place/domain coords
    for p in work_ds.omb.position_names():
        if p in ds_out.coords:
            ds_out = ds_out.assign_coords({p: ds_out.coords[p].astype(np.str_)})

    desc_parts = []
    if baseline_file:
        desc_parts.append(Path(baseline_file).name)
    if selections:
        desc_parts.append(selections)
    baseline_meta = {
        "desc": " ".join(desc_parts),
        "mode": mode,
        "ref": 1.0 if mode == "ratio" else 0.0,
    }

    attrs = dict(work_ds.attrs)
    attrs["baseline"] = baseline_meta
    if not is_dataset:
        ds_out = ds_out[data_vars[0]].assign_attrs(attrs)
    else:
        ds_out = ds_out.assign_attrs(attrs)
        for v in data_vars:
            ds_out[v].attrs["baseline"] = baseline_meta

    _log.info(f"baseline: normalized ({mode}) against {baseline_meta['desc']}")
    exps.stack.push(ds_out)


@cli.command("domains")
@click.argument("domains_spec", metavar="DOMAINS", type=str)
@click.option(
    "--reduce",
    "reduce_func",
    type=click.Choice(["auto", "max", "min", "avg", "mean", "average", "median"]),
    default="auto",
    show_choices=True,
    help=(
        "Reduction applied when multiple places map into the same domain "
        "('auto' uses each metric's natural reduction: min for time_min, "
        "mean for time_avg, max for bandwidth/gflops/time_max/time_std)."
    ),
)
@pass_exps
def domains_experiment(exps: ExperimentContext, domains_spec: str, reduce_func: str):
    """Combine places into coarser domains using OMP_PLACES-style syntax.

    \b
    Examples:
    - {0,1},{2,3},{4,5,6,7},{8,9,10,11}
    - {0:2}:2:2,{4:4}:2:4   (start:length repeated num-places with stride)
    - {0:4}:16:4            (16 domains of 4 places each)
    """
    ds = exps.stack.experiment
    if isinstance(ds, XRGroup):
        raise click.UsageError(
            "Cannot run 'domains' on a grouped experiment; pop first."
        )

    reduce_func = {"avg": "mean", "average": "mean"}.get(reduce_func, reduce_func)

    max_res = ds.omb.npositions
    place_domains = _parse_domain_spec(domains_spec, max_res=max_res)
    _log.info(f"creating domains: {place_domains!s}")

    # Map each place_<i> coordinate to domain_<i> without fixed-width string truncation
    domain_sets = [set(map(int, d)) for d in place_domains]
    places = ds.omb.place_names(force=True)
    if not places:
        raise click.UsageError("Current dataset has no 'place_*' coordinates to map.")

    add_coords: dict[str, xr.DataArray] = {}
    for place in places:
        _log.info(f"creating domains: processing {place=}")
        place_id = place.split("_")[1]
        vals = ds.coords[place].values.astype(str)
        mapping: dict[str, str] = {}
        for uniq_val in np.unique(vals):
            place_ints = set(_extract_ints(uniq_val))
            matched = [
                str(i) for i, dset in enumerate(domain_sets) if place_ints & dset
            ]
            mapping[uniq_val] = " ".join(matched)
        mapped = np.array([mapping[v] for v in vals], dtype=np.str_)
        if np.any(mapped == ""):
            _log.warning(f"some entries in {place} did not match any specified domain")
        add_coords[f"domain_{place_id}"] = xr.DataArray(
            data=mapped,
            dims=ds.coords[place].dims,
            coords=ds.coords[place].coords,
        )

    ds = ds.assign_coords(**add_coords)
    domain_cols = ds.omb.domain_names(force=True)
    non_domain_coords = [
        c
        for c in ds.coords
        if c not in places and c not in domain_cols and c != "benchmark"
    ]
    group_cols = non_domain_coords + domain_cols

    # Drop old places and reduce via sparse pandas groupby (avoids xarray Cartesian blowup)
    attrs = dict(ds.attrs)
    ds_dropped = ds.drop_vars(places)
    data_vars = (
        list(ds_dropped.data_vars)
        if isinstance(ds_dropped, xr.Dataset)
        else [ds_dropped.name]
    )

    if reduce_func == "auto":
        agg_map = {var: OMBAccessor.get_coord(str(var)).reduction for var in data_vars}
    else:
        agg_map = {var: reduce_func for var in data_vars}

    df = ds_dropped.to_dataframe().reset_index(drop=True)
    # Filter out rows whose places didn't match any domain
    unmapped = (df[domain_cols] == "").any(axis=1)
    if unmapped.any():
        _log.warning(f"dropping {int(unmapped.sum())} rows not belonging to any domain")
        df = df.loc[~unmapped]

    df_reduced = (
        df.groupby(group_cols, observed=True, sort=False)
        .agg(agg_map)
        .reset_index()
        .rename_axis("benchmark")
    )

    for dcol in domain_cols:
        df_reduced[dcol] = df_reduced[dcol].astype(str)

    ds_out = df_reduced.to_xarray().set_coords(group_cols)
    if not isinstance(ds_dropped, xr.Dataset):
        ds_out = ds_out[data_vars[0]]

    # Convert string/object domain coords back to uniform numpy unicode arrays
    for dcol in domain_cols:
        ds_out = ds_out.assign_coords({dcol: ds_out.coords[dcol].astype(np.str_)})

    attrs["places"] = get_places(ds_out)
    attrs["threads"] = len(domain_cols)
    ds_out = ds_out.assign_attrs(attrs)

    _log.info("done creating domains")
    exps.stack.push(ds_out)


@cli.command("groupby")
@click.argument("groupby", type=str)
@pass_exps
def groupby_experiment(exps: ExperimentContext, groupby: str):
    """Group the current experiment by one or more comma-separated coordinates."""
    cols = [c.strip() for c in groupby.split(",") if c.strip()]
    ds = exps.stack.experiment
    if isinstance(ds, XRGroup):
        raise click.UsageError(
            "Cannot nest 'groupby' calls; pop the previous group first."
        )
    exps.stack.push(ds.groupby(cols))


@cli.command()
@pass_exps
def symmetrize(exps: ExperimentContext):
    """Fill missing placement permutations assuming symmetry."""
    ds = exps.stack.experiment
    if isinstance(ds, XRGroup):
        raise click.UsageError(
            "Cannot run 'symmetrize' on a grouped experiment; pop first."
        )
    exps.stack.push(ds.omb.fill_symmetric())


def _get_figure(plot_obj: Any):
    """Extract the matplotlib Figure from a FacetGrid, Axes, Artist, or Line2D list."""
    if plot_obj is None or isinstance(plot_obj, str):
        return None
    if hasattr(plot_obj, "fig"):
        return plot_obj.fig
    if hasattr(plot_obj, "figure") and plot_obj.figure is not None:
        return plot_obj.figure
    if hasattr(plot_obj, "axes") and hasattr(plot_obj.axes, "figure"):
        return plot_obj.axes.figure
    if isinstance(plot_obj, (list, tuple)) and plot_obj:
        return _get_figure(plot_obj[0])
    return None


@cli.result_callback()
def finalize_plots(results, *args, **kwargs):
    """Show or close any figures collected across chained subcommands."""
    flat: list[Any] = []
    for item in results:
        if item is None:
            continue
        if isinstance(item, list):
            flat.extend(item)
        else:
            flat.append(item)

    figs = [fig for item in flat if (fig := _get_figure(item)) is not None]
    explicit_show = "plt.show()" in flat
    explicit_noshow = "plt.noshow()" in flat

    should_show = (bool(figs) and not explicit_noshow) or (explicit_show and bool(figs))
    if should_show:
        plt.show()
    else:
        for fig in figs:
            plt.close(fig)
    return flat


@cli.command()
def show():
    """Show plots collected so far (called automatically unless `--save` is used)."""
    return "plt.show()"


def _show_info(
    exps: ExperimentContext, coord: Sequence[str], variable: Sequence[str]
) -> None:
    ds = exps.stack.experiment

    if isinstance(ds, XRGroup):
        grouper_names = [g.group.name for g in ds.groupers]
        for value, grp in ds:
            _pprint(f"groupers = {grouper_names}, value = {value}")
            exps.stack.push(grp)
            _show_info(exps, coord, variable)
            exps.stack.pop()
            _echo("")
        return

    if not coord and not variable:
        _pprint(ds)
        _pprint(ds.omb.info())
        return

    for c in coord:
        c_arr = ds.coords[c]
        _echo(f"Coord: {c} shape={c_arr.shape}")
        _pprint(c_arr)

    for v in variable:
        v_arr = ds.variables[v]
        _echo(f"Variable: {v} shape={v_arr.shape}")
        _echo(v_arr)


@cli.command("info")
@click.option("-c", "--coord", type=str, multiple=True)
@click.option("-v", "--variable", type=str, multiple=True)
@pass_exps
def info_command(
    exps: ExperimentContext, coord: tuple[str, ...], variable: tuple[str, ...]
):
    """Display summary information for the current experiment (respecting groupby)."""
    _show_info(exps, coord, variable)


def _resolve_coord_option(
    value: str | None, candidates: Sequence[str], ds: XRData | XRGroup, opt_name: str
) -> str:
    """Resolve an explicit coordinate name or fall back to the first matching candidate."""
    sample = _sample_dataset(ds)
    if value is not None:
        if value not in sample.coords:
            raise click.BadParameter(
                f"Coordinate '{value}' for {opt_name} not found. "
                f"Available: {list(sample.coords)}"
            )
        return value
    for candidate in candidates:
        if candidate in sample.coords:
            return candidate
    raise click.UsageError(
        f"Could not find a suitable coordinate for {opt_name} among {list(candidates)}."
    )


def common_plot_options(*options: str, **arguments: Any):
    opts = []

    def parse_name(arg: str) -> list[str]:
        if arg.startswith("__"):
            arg = arg.replace("_", "-")
            if len(arg) == 3:  # single-letter option, e.g. __x -> -x, --x
                return [arg[1:], arg]
        return [arg]

    for argument, default in arguments.items():
        if argument.startswith("__"):
            opts.append(click.option(*parse_name(argument), type=str, default=default))
        else:
            opts.append(click.argument(argument, type=str, default=default))

    for option in options:
        opts.append(click.option(option, type=str, default=None))

    return add_options(opts)


def _get_coord_scale(da: XRData, coord: str, scale: str | None) -> str | None:
    """Retrieve the preferred axis scale for `coord` unless explicitly overridden."""
    if scale is not None:
        return scale
    if _baseline_meta(da) is not None and coord in _DATA_METRIC_NAMES:
        return "linear"
    try:
        return da.omb.get_coord(coord).scale
    except ValueError:
        return None


def _get_coord_wrap(da: XRData, coord: str) -> int | None:
    """Calculate the number of facet columns for wrapping a 1D facet grid."""
    n = len(da.coords[coord])
    if n == 0:
        return None
    return max(1, int(n**0.5 + 0.51))


def _resolve_position_count(
    ds: XRData | XRGroup, *vars_: str | None
) -> tuple[bool, list[str | None]]:
    """Map any option containing 'count' to `<position_name>_count`."""
    position_count = f"{_sample_dataset(ds).omb.position_name}_count"
    has_count = False
    resolved: list[str | None] = []
    for var in vars_:
        if var is not None and "count" in var:
            has_count = True
            resolved.append(position_count)
        else:
            resolved.append(var)
    return has_count, resolved


def _prepare_data(ds: XRData, data: str, all_axis_coords: list[str]) -> xr.DataArray:
    """Extract `data`, squeeze constant coords, reduce along axis coords, and sort places."""
    da = ds[data] if isinstance(ds, xr.Dataset) else ds
    if "baseline" in ds.attrs and "baseline" not in da.attrs:
        da = da.assign_attrs(baseline=ds.attrs["baseline"])

    # Move constant coordinates to attrs so plotting doesn't treat them as extra dims
    lone_coords = seq_remove(da.omb.coords_alone(), all_axis_coords)
    da = squeeze_coords(da, lone_coords)

    # Warn if non-position coordinates with >1 unique values will be implicitly reduced
    position_set = set(da.omb.position_names())
    extra_varying = [
        c
        for c in da.coords
        if c != "benchmark"
        and c not in all_axis_coords
        and c not in position_set
        and np.unique(da.coords[c].data).size > 1
    ]
    if extra_varying:
        _log.warning(f"reducing over ungrouped varying coordinates: {extra_varying}")

    da = da.omb.reduce_count(all_axis_coords)
    da = sorted_places(da)

    # xarray/matplotlib cannot plot pandas Categorical coords directly
    conv = {
        place: da.coords[place].astype(np.str_)
        for place in da.omb.position_names()
        if place in da.coords
    }
    if conv:
        da = da.assign_coords(conv)
    return da


def _get_plot_axes(plot_obj: Any) -> list[Any]:
    """Return visible data Axes from a FacetGrid, Axes, Artist, or Line2D list."""
    if plot_obj is None or isinstance(plot_obj, str):
        return []
    if hasattr(plot_obj, "axs"):
        return [
            ax
            for ax in np.asarray(plot_obj.axs).flat
            if ax is not None and ax.get_visible()
        ]
    if hasattr(plot_obj, "axes") and isinstance(plot_obj.axes, np.ndarray):
        return [ax for ax in plot_obj.axes.flat if ax is not None and ax.get_visible()]
    if hasattr(plot_obj, "get_xlim"):
        return [plot_obj] if plot_obj.get_visible() else []
    if hasattr(plot_obj, "axes") and hasattr(plot_obj.axes, "get_xlim"):
        return [plot_obj.axes] if plot_obj.axes.get_visible() else []
    if isinstance(plot_obj, (list, tuple)) and plot_obj:
        return _get_plot_axes(plot_obj[0])
    return []


def _annotate_caches(
    plot_obj: Any,
    caches: Sequence[CacheSpec],
    *,
    x: str | None = None,
    y: str | None = None,
    col: str | None = None,
    row: str | None = None,
) -> None:
    """Add visual cache-size indicators to a plot where `size` is plotted or faceted."""
    if not caches:
        return

    line_style = {
        "color": "0.35",
        "linestyle": "--",
        "linewidth": 0.9,
        "alpha": 0.75,
        "zorder": 1,
    }
    label_bbox = {
        "boxstyle": "round,pad=0.15",
        "facecolor": "white",
        "edgecolor": "none",
        "alpha": 0.7,
    }

    if x == "size" or y == "size":
        for ax in _get_plot_axes(plot_obj):
            # Use higher-contrast white dashed lines over dark pcolormesh/QuadMesh surfaces
            has_mesh = any(type(c).__name__ == "QuadMesh" for c in ax.collections)
            ax_line_style = (
                {**line_style, "color": "white", "alpha": 0.85, "zorder": 3}
                if has_mesh
                else line_style
            )
            if x == "size":
                lo, hi = ax.get_xlim()
                xmin, xmax = min(lo, hi), max(lo, hi)
                # Place labels at bottom when an in-axes legend may occupy the top corner
                at_bottom = ax.get_legend() is not None
                y_frac = 0.0 if at_bottom else 1.0
                y_offset = 3 if at_bottom else -3
                va = "bottom" if at_bottom else "top"
                for cache in caches:
                    if xmin <= cache.size_mb <= xmax:
                        ax.axvline(cache.size_mb, **ax_line_style)
                        ax.annotate(
                            cache.annotation,
                            xy=(cache.size_mb, y_frac),
                            xycoords=("data", "axes fraction"),
                            xytext=(-3, y_offset),
                            textcoords="offset points",
                            ha="right",
                            va=va,
                            fontsize="x-small",
                            color="0.25",
                            clip_on=True,
                            zorder=4,
                            bbox=label_bbox,
                        )
                ax.set_xlim(lo, hi)

            if y == "size":
                lo, hi = ax.get_ylim()
                ymin, ymax = min(lo, hi), max(lo, hi)
                for cache in caches:
                    if ymin <= cache.size_mb <= ymax:
                        ax.axhline(cache.size_mb, **ax_line_style)
                        ax.annotate(
                            f"{cache.label} ({cache.raw})",
                            xy=(1.0, cache.size_mb),
                            xycoords=("axes fraction", "data"),
                            xytext=(-3, -3),
                            textcoords="offset points",
                            ha="right",
                            va="top",
                            fontsize="x-small",
                            color="0.25",
                            clip_on=True,
                            bbox=label_bbox,
                        )
                ax.set_ylim(lo, hi)

    if col == "size" or row == "size":
        if hasattr(plot_obj, "name_dicts") and hasattr(plot_obj, "axs"):
            for ax, nd in zip(
                np.asarray(plot_obj.axs).flat,
                np.asarray(plot_obj.name_dicts).flat,
            ):
                if nd is None or "size" not in nd or not ax.get_visible():
                    continue
                tag = _cache_level_tag(float(nd["size"]), caches)
                title = ax.get_title()
                ax.set_title(f"{title} [{tag}]" if title else f"[{tag}]")
        elif hasattr(plot_obj, "axes_dict"):
            for key, ax in plot_obj.axes_dict.items():
                if not ax.get_visible():
                    continue
                if isinstance(key, tuple):
                    size_val = key[0] if row == "size" else key[1]
                else:
                    size_val = key
                tag = _cache_level_tag(float(size_val), caches)
                title = ax.get_title()
                ax.set_title(f"{title} [{tag}]" if title else f"[{tag}]")


def _iter_and_plot(
    ds: XRData | XRGroup,
    plot_fn: Callable[[XRData], Any],
    save: PlotSave,
    col: str | None = None,
    row: str | None = None,
    caches: Sequence[CacheSpec] = (),
) -> list[Any]:
    """Run `plot_fn` over `ds` (or each group of `XRGroup`), setting titles and saving."""
    plots: list[Any] = []

    if isinstance(ds, XRGroup):
        if save and "{group}" not in (save.file or ""):
            _log.warning(
                f"saving grouped plots to '{save.file}' without '{{group}}' "
                "placeholder; later groups will overwrite earlier files"
            )

        coords = _get_grouper_coords(ds.groupers)
        remove_idxs = sorted(_coord_indices(coords, [col, row]))
        for rem_idx in reversed(remove_idxs):
            del coords[rem_idx]
        description_str = _coords_to_description(coords)
        size_idx = _coord_index(coords, "size")
        add_suptitle = len(description_str) > 0

        for value, grp in ds:
            p = plot_fn(grp)
            fig = _get_figure(p)
            if add_suptitle and fig is not None:
                title_vals = _remove_indices(value, remove_idxs)
                if caches and size_idx >= 0:
                    vals_list = (
                        list(title_vals)
                        if isinstance(title_vals, (list, tuple))
                        else [title_vals]
                    )
                    tag = _cache_level_tag(float(vals_list[size_idx]), caches)
                    vals_list[size_idx] = f"{vals_list[size_idx]} [{tag}]"
                    title_vals = vals_list
                title_val = _values_to_title(title_vals)
                fig.suptitle(f"{description_str} = {title_val}")
            if save:
                if fig is not None:
                    save.save(fig, group=_values_to_title(value, delim="_"))
                    plt.close(fig)
            else:
                plots.append(p)
    else:
        p = plot_fn(ds)
        fig = _get_figure(p)
        if save:
            if fig is not None:
                save.save(fig)
                plt.close(fig)
        else:
            plots.append(p)

    if save:
        plots.append("plt.noshow()")
    return plots


def _imshow_plot(
    da: xr.DataArray,
    x: str,
    y: str,
    data: str,
    col: str | None,
    row: str | None,
    xscale: str | None,
    yscale: str | None,
):
    """Render an xarray imshow plot (faceted or single axes)."""
    base = _baseline_meta(da)
    defaults: dict[str, Any] = {
        "x": x,
        "y": y,
        "cmap": "RdBu_r" if base is not None else "tab20b",
        "xscale": _get_coord_scale(da, x, xscale),
        "yscale": _get_coord_scale(da, y, yscale),
    }
    if base is not None:
        defaults["center"] = float(base["ref"])
    if col is not None:
        defaults["col"] = col
    if row is not None:
        defaults["row"] = row
    elif col is not None:
        defaults["col_wrap"] = _get_coord_wrap(da, col)

    desc, unit = _metric_display(da, data)
    da = da.assign_attrs(standard_name=desc, units=unit)
    return da.plot.imshow(**defaults)


@cli.command("imshow")
@common_plot_options(
    "--row",
    "--col",
    "--xscale",
    "--yscale",
    __x=None,
    __y=None,
    __data="bandwidth_gbs",
)
@click.option(
    "--per-size",
    "--individual",
    "per_size",
    is_flag=True,
    default=False,
    help=(
        "Plot an individual heatmap for each sampled memory size instead of "
        "aggregating into cache tiers when --caches is provided."
    ),
)
@click.option(
    "--tier-reduce",
    type=click.Choice(["median", "mean", "max", "min"]),
    default="median",
    show_choices=True,
    help="Reduction used across sizes within each cache tier (default: median).",
)
@plot_save
@plot_caches
@pass_exps
def imshow_command(
    exps, x, y, data, xscale, yscale, row, col, per_size, tier_reduce, save, caches
):
    """Create a (faceted) imshow heatmap, respecting `groupby`.

    When `--caches` is set, sizes are aggregated into cache-tier panels
    (`L1`, `L2`, ..., `>Ln`) by default. Pass `--per-size` to plot an
    individual heatmap for every sampled size.
    """
    ds = exps.stack.experiment
    sample = _sample_dataset(ds)
    active_caches = caches or exps.caches

    x = _resolve_coord_option(x, ["place_0", "domain_0"], ds, "--x")
    y = _resolve_coord_option(y, ["place_1", "domain_1"], ds, "--y")

    n_sizes = (
        np.unique(sample.coords["size"].values).size if "size" in sample.coords else 0
    )
    use_cache_tiers = (
        bool(active_caches)
        and not per_size
        and (
            col == "size"
            or row == "size"
            or (col is None and row is None and n_sizes > 1)
        )
    )

    eff_col, eff_row = col, row
    if use_cache_tiers:
        if row == "size":
            eff_row = "cache_tier"
        else:
            eff_col = "cache_tier"

    all_axis_coords = [c for c in (x, y, eff_row, eff_col) if c]

    def _plot(sub_ds: XRData):
        if use_cache_tiers:
            sub_ds = _assign_cache_tier(sub_ds, active_caches)
            da = sub_ds[data] if isinstance(sub_ds, xr.Dataset) else sub_ds
            if "baseline" in sub_ds.attrs and "baseline" not in da.attrs:
                da = da.assign_attrs(baseline=sub_ds.attrs["baseline"])
            lone_coords = seq_remove(da.omb.coords_alone(), all_axis_coords)
            da = squeeze_coords(da, lone_coords)
            da = getattr(da.groupby(all_axis_coords), tier_reduce)(keep_attrs=True)
            tier_order = _ordered_unique(
                da.coords["cache_tier"].values, "cache_tier", active_caches
            )
            da = da.reindex(cache_tier=tier_order)
            da = sorted_places(da)
            conv = {
                place: da.coords[place].astype(np.str_)
                for place in da.omb.position_names()
                if place in da.coords
            }
            if conv:
                da = da.assign_coords(conv)
            return _imshow_plot(da, x, y, data, eff_col, eff_row, xscale, yscale)

        da = _prepare_data(sub_ds, data, all_axis_coords)
        p = _imshow_plot(da, x, y, data, eff_col, eff_row, xscale, yscale)
        _annotate_caches(p, active_caches, x=x, y=y, col=eff_col, row=eff_row)
        return p

    return _iter_and_plot(
        ds, _plot, save, col=eff_col, row=eff_row, caches=active_caches
    )


def _line_plot(
    da: xr.DataArray,
    x: str,
    y: str,
    col: str | None,
    row: str | None,
    xscale: str | None,
    yscale: str | None,
    hue: str | None,
):
    """Render an xarray line plot (faceted or single axes)."""
    defaults: dict[str, Any] = {
        "x": x,
        "xscale": _get_coord_scale(da, x, xscale),
        "yscale": _get_coord_scale(da, y, yscale),
    }
    if col is not None:
        defaults["col"] = col
    if row is not None:
        defaults["row"] = row
    elif col is not None:
        defaults["col_wrap"] = _get_coord_wrap(da, col)
    if hue is not None:
        defaults["hue"] = hue

    try:
        x_info = da.omb.get_coord(x)
        da = da.assign_coords(
            {
                x: da.coords[x].assign_attrs(
                    standard_name=x_info.description, units=x_info.unit
                )
            }
        )
    except ValueError:
        pass

    desc, unit = _metric_display(da, y)
    da = da.assign_attrs(standard_name=desc, units=unit)
    p = da.plot.line(**defaults)
    _annotate_baseline(p, _baseline_meta(da))
    return p


@cli.command("line")
@plot_save
@plot_caches
@common_plot_options(
    "--row", "--col", "--xscale", "--yscale", "--hue", __x="size", __y="bandwidth_gbs"
)
@pass_exps
def line_command(exps, x, y, xscale, yscale, row, col, hue, save, caches):
    """Create a (faceted) line plot, respecting `groupby`."""
    ds = exps.stack.experiment
    active_caches = caches or exps.caches

    has_count, (row, col, hue) = _resolve_position_count(ds, row, col, hue)
    all_axis_coords = [c for c in (x, row, col, hue) if c]

    def _plot(sub_ds: XRData):
        if has_count:
            sub_ds = sub_ds.omb.create_position_count_coord().drop_vars(
                sub_ds.omb.position_names()
            )
        da = _prepare_data(sub_ds, y, all_axis_coords)
        p = _line_plot(da, x, y, col, row, xscale, yscale, hue)
        _annotate_caches(p, active_caches, x=x, y=y, col=col, row=row)
        return p

    return _iter_and_plot(ds, _plot, save, col=col, row=row, caches=active_caches)


@cli.command("sns")
@plot_save
@plot_caches
@common_plot_options(
    "--row",
    "--col",
    "--xscale",
    "--yscale",
    "--hue",
    "--style",
    __x="size",
    __y="bandwidth_gbs",
    __backend="line",
)
@pass_exps
def backend_command(
    exps, backend, x, y, xscale, yscale, row, col, hue, style, save, caches
):
    """Create a seaborn plot, respecting `groupby`."""
    try:
        import seaborn as sns
    except ImportError as exc:
        raise click.ClickException(
            "The 'sns' command requires the 'seaborn' package to be installed."
        ) from exc

    if hasattr(sns, backend):
        sns_plot = getattr(sns, backend)
    elif hasattr(sns, f"{backend}plot"):
        sns_plot = getattr(sns, f"{backend}plot")
    else:
        raise click.BadParameter(f"Unknown seaborn plot backend '{backend}'.")

    ds = exps.stack.experiment
    sample = _sample_dataset(ds)
    active_caches = caches or exps.caches

    has_count, (row, col, hue, style) = _resolve_position_count(
        ds, row, col, hue, style
    )
    resolved_xscale = _get_coord_scale(sample, x, xscale)
    resolved_yscale = _get_coord_scale(sample, y, yscale)
    all_axis_coords = [c for c in (x, row, col, hue, style) if c]

    def _plot(sub_ds: XRData):
        if has_count:
            sub_ds = sub_ds.omb.create_position_count_coord().drop_vars(
                sub_ds.omb.position_names()
            )
        da = _prepare_data(sub_ds, y, all_axis_coords)
        df = da.to_dataset().to_dataframe().reset_index()

        scale_kwargs = {
            k: v
            for k, v in (("xscale", resolved_xscale), ("yscale", resolved_yscale))
            if v is not None
        }
        if col is not None or row is not None:
            g = sns.FacetGrid(
                df, row=row, col=col, sharex=True, sharey=True, despine=True
            )
            g.map_dataframe(sns_plot, x=x, y=y, hue=hue, style=style)
            if scale_kwargs:
                g.set(**scale_kwargs)
            if hue is not None or style is not None:
                g.add_legend()
            _annotate_caches(g, active_caches, x=x, y=y, col=col, row=row)
            _annotate_baseline(g, _baseline_meta(sub_ds))
            return g

        ax = sns_plot(data=df, x=x, y=y, hue=hue, style=style)
        if scale_kwargs and hasattr(ax, "set"):
            ax.set(**scale_kwargs)
        _annotate_caches(ax, active_caches, x=x, y=y, col=col, row=row)
        _annotate_baseline(ax, _baseline_meta(sub_ds))
        return ax

    return _iter_and_plot(ds, _plot, save, col=col, row=row, caches=active_caches)


def _placement_labels(ds: XRData, over: str | None = None) -> np.ndarray:
    """Build per-row placement identifier strings for envelope extrema labeling."""
    if over is not None:
        if over not in ds.coords:
            raise click.BadParameter(
                f"Coordinate '{over}' for --over not found. Available: {list(ds.coords)}"
            )
        return ds.coords[over].values.astype(str)

    pos_names = ds.omb.position_names()
    if pos_names:
        cols = [ds.coords[p].values.astype(str) for p in pos_names]
        if len(cols) <= 4:
            return np.array(["; ".join(row) for row in zip(*cols)], dtype=str)
        return np.array(
            [f"{row[0]}; {row[1]}; ...; {row[-1]}" for row in zip(*cols)], dtype=str
        )
    return np.arange(ds.sizes["benchmark"]).astype(str)


def _dataset_to_frame(
    ds: XRData, data_col: str, coord_cols: Sequence[str]
) -> pd.DataFrame:
    """Extract only `data_col` and `coord_cols` from `ds` into a flat DataFrame."""
    da = ds[data_col] if isinstance(ds, xr.Dataset) else ds
    cols: dict[str, Any] = {data_col: da.values}
    for c in coord_cols:
        if c in ds.coords and c not in cols:
            cols[c] = ds.coords[c].values
    return pd.DataFrame(cols)


def _dataset_to_frame_multi(
    ds: XRData, data_cols: Sequence[str], coord_cols: Sequence[str]
) -> pd.DataFrame:
    """Extract multiple `data_cols` and `coord_cols` from `ds` into a flat DataFrame."""
    cols: dict[str, Any] = {}
    for c in coord_cols:
        if c in ds.coords and c not in cols:
            cols[c] = ds.coords[c].values
    if isinstance(ds, xr.Dataset):
        for v in data_cols:
            cols[v] = ds[v].values
    else:
        cols[data_cols[0]] = ds.values
    return pd.DataFrame(cols)


@cli.command("envelope")
@plot_save
@plot_caches
@common_plot_options(
    "--row", "--col", "--hue", "--xscale", "--yscale", __x="size", __y="bandwidth_gbs"
)
@click.option(
    "--mode",
    type=click.Choice(["envelope", "sensitivity", "both"]),
    default="envelope",
    show_choices=True,
    help=(
        "Plot placement min/IQR/median/max bands ('envelope'), "
        "max/min sensitivity ratio ('sensitivity'), or both stacked ('both')."
    ),
)
@click.option(
    "--extrema/--no-extrema",
    default=None,
    help=(
        "Overlay the best and worst individual placement curves on the envelope plot "
        "(defaults to enabled when --hue is not set)."
    ),
)
@click.option(
    "--over",
    type=str,
    default=None,
    help="Coordinate name defining individual runs/placements for extrema labeling.",
)
@pass_exps
def envelope_command(
    exps, x, y, xscale, yscale, row, col, hue, mode, extrema, over, save, caches
):
    """Plot placement distribution envelopes (min–IQR–median–max) and/or sensitivity."""
    ds = exps.stack.experiment
    sample = _sample_dataset(ds)
    active_caches = caches or exps.caches

    show_extrema = (hue is None) if extrema is None else extrema
    base_meta = _baseline_meta(sample)
    resolved_xscale = _get_coord_scale(sample, x, xscale)
    resolved_yscale = _get_coord_scale(sample, y, yscale)
    x_label = _format_coord_label(sample, x)
    y_label = _format_coord_label(sample, y)

    def _draw_envelope_panel(ax, sub_df: pd.DataFrame, add_legend: bool) -> None:
        hue_vals = (
            _ordered_unique(sub_df[hue].values, hue, active_caches)
            if hue is not None
            else [None]
        )
        prop_cycle = plt.rcParams["axes.prop_cycle"].by_key().get("color", ["C0"])

        for h_idx, h_val in enumerate(hue_vals):
            color = prop_cycle[h_idx % len(prop_cycle)]
            hdf = sub_df if h_val is None else sub_df[sub_df[hue] == h_val]
            if hdf.empty:
                continue

            grouped = hdf.groupby(x, observed=True)[y]
            stats = pd.DataFrame(
                {
                    "min": grouped.min(),
                    "q25": grouped.quantile(0.25),
                    "median": grouped.median(),
                    "q75": grouped.quantile(0.75),
                    "max": grouped.max(),
                }
            ).sort_index()
            xs = stats.index.to_numpy()

            ax.fill_between(
                xs,
                stats["min"].to_numpy(),
                stats["max"].to_numpy(),
                color=color,
                alpha=0.14,
                label="min–max" if h_val is None else None,
            )
            ax.fill_between(
                xs,
                stats["q25"].to_numpy(),
                stats["q75"].to_numpy(),
                color=color,
                alpha=0.32,
                label="IQR (25–75%)" if h_val is None else None,
            )
            ax.plot(
                xs,
                stats["median"].to_numpy(),
                color=color,
                linewidth=1.8,
                label="median" if h_val is None else str(h_val),
            )

            if show_extrema and "_placement" in hdf.columns:
                p_counts = hdf.groupby("_placement")[x].nunique()
                min_coverage = max(1, int(0.5 * len(xs)))
                eligible = p_counts[p_counts >= min_coverage].index
                cand_df = (
                    hdf[hdf["_placement"].isin(eligible)] if len(eligible) > 0 else hdf
                )
                p_scores = cand_df.groupby("_placement")[y].median()
                if len(p_scores) >= 2:
                    best_p = p_scores.idxmax()
                    worst_p = p_scores.idxmin()
                    best_s = (
                        cand_df[cand_df["_placement"] == best_p]
                        .groupby(x, observed=True)[y]
                        .median()
                        .sort_index()
                    )
                    worst_s = (
                        cand_df[cand_df["_placement"] == worst_p]
                        .groupby(x, observed=True)[y]
                        .median()
                        .sort_index()
                    )
                    prefix = f"{h_val} " if h_val is not None else ""
                    ax.plot(
                        best_s.index.to_numpy(),
                        best_s.to_numpy(),
                        linestyle="--",
                        linewidth=1.2,
                        color="tab:green" if h_val is None else color,
                        alpha=0.9,
                        label=f"{prefix}best ({best_p})",
                    )
                    ax.plot(
                        worst_s.index.to_numpy(),
                        worst_s.to_numpy(),
                        linestyle=":",
                        linewidth=1.3,
                        color="tab:red" if h_val is None else color,
                        alpha=0.9,
                        label=f"{prefix}worst ({worst_p})",
                    )

        if resolved_xscale:
            ax.set_xscale(resolved_xscale)
        if resolved_yscale:
            ax.set_yscale(resolved_yscale)
        if base_meta is not None:
            ax.axhline(
                float(base_meta["ref"]),
                color="0.25",
                linestyle=":",
                linewidth=1.1,
                zorder=2,
            )
        ax.grid(True, which="major", alpha=0.25)
        if add_legend:
            ax.legend(fontsize="x-small", framealpha=0.85)

    def _draw_sensitivity_panel(ax, sub_df: pd.DataFrame, add_legend: bool) -> None:
        hue_vals = (
            _ordered_unique(sub_df[hue].values, hue, active_caches)
            if hue is not None
            else [None]
        )
        prop_cycle = plt.rcParams["axes.prop_cycle"].by_key().get("color", ["C0"])
        for h_idx, h_val in enumerate(hue_vals):
            color = prop_cycle[h_idx % len(prop_cycle)]
            hdf = sub_df if h_val is None else sub_df[sub_df[hue] == h_val]
            if hdf.empty:
                continue
            grouped = hdf.groupby(x, observed=True)[y]
            vmin = grouped.min().sort_index()
            vmax = grouped.max().sort_index()
            ratio = np.where(
                vmin.to_numpy() > 0, vmax.to_numpy() / vmin.to_numpy(), np.nan
            )
            ax.plot(
                vmin.index.to_numpy(),
                ratio,
                color=color,
                linewidth=1.6,
                marker="o",
                markersize=2.5,
                label=str(h_val) if h_val is not None else "max / min",
            )
        ax.axhline(1.0, color="0.5", linestyle=":", linewidth=0.9)
        if resolved_xscale:
            ax.set_xscale(resolved_xscale)
        ax.grid(True, which="major", alpha=0.25)
        if add_legend and hue is not None:
            ax.legend(fontsize="x-small", framealpha=0.85)

    def _plot(sub_ds: XRData):
        need_coords = [c for c in (x, col, row, hue) if c]
        df = _dataset_to_frame(sub_ds, y, need_coords)
        if show_extrema:
            df["_placement"] = _placement_labels(sub_ds, over=over)

        col_vals = (
            _ordered_unique(df[col].values, col, active_caches)
            if col is not None
            else None
        )
        row_vals = (
            _ordered_unique(df[row].values, row, active_caches)
            if row is not None
            else None
        )

        if mode == "both":
            ncols = len(col_vals) if col_vals is not None else 1
            base_rows = len(row_vals) if row_vals is not None else 1
            fig, raw_axs = plt.subplots(
                base_rows * 2,
                ncols,
                figsize=(4.6 * ncols, 4.8 * base_rows),
                sharex=True,
                squeeze=False,
                gridspec_kw={"height_ratios": [2.2, 1.0] * base_rows},
            )
            name_dicts = np.full(raw_axs.shape, None, dtype=object)
            r_iter = row_vals if row_vals is not None else [None]
            c_iter = col_vals if col_vals is not None else [None]
            for r_i, rv in enumerate(r_iter):
                for c_i, cv in enumerate(c_iter):
                    mask = np.ones(len(df), dtype=bool)
                    nd: dict[str, Any] = {}
                    title_parts = []
                    if rv is not None:
                        mask &= df[row].values == rv
                        nd[row] = rv
                        title_parts.append(f"{row} = {rv}")
                    if cv is not None:
                        mask &= df[col].values == cv
                        nd[col] = cv
                        title_parts.append(f"{col} = {cv}")
                    panel_df = df.loc[mask]
                    ax_env = raw_axs[2 * r_i, c_i]
                    ax_sens = raw_axs[2 * r_i + 1, c_i]
                    name_dicts[2 * r_i, c_i] = nd
                    name_dicts[2 * r_i + 1, c_i] = nd
                    if title_parts:
                        ax_env.set_title(", ".join(title_parts))
                    _draw_envelope_panel(
                        ax_env, panel_df, add_legend=(r_i == 0 and c_i == 0)
                    )
                    _draw_sensitivity_panel(ax_sens, panel_df, add_legend=False)
                    if c_i == 0:
                        ax_env.set_ylabel(y_label)
                        ax_sens.set_ylabel("max / min")
                    if r_i == base_rows - 1:
                        ax_sens.set_xlabel(x_label)
            fp = _FacetPlot(fig=fig, axs=raw_axs, name_dicts=name_dicts)
        else:
            fp = _make_facet_plot(
                col_vals, row_vals, col, row, sharex=True, sharey=True
            )
            nrows, ncols = fp.axs.shape
            for r_i in range(nrows):
                for c_i in range(ncols):
                    ax = fp.axs[r_i, c_i]
                    nd = fp.name_dicts[r_i, c_i]
                    if nd is None or not ax.get_visible():
                        continue
                    mask = np.ones(len(df), dtype=bool)
                    for k, v in nd.items():
                        mask &= df[k].values == v
                    panel_df = df.loc[mask]
                    is_first = r_i == 0 and c_i == 0
                    if mode == "envelope":
                        _draw_envelope_panel(ax, panel_df, add_legend=is_first)
                        if c_i == 0:
                            ax.set_ylabel(y_label)
                    else:
                        _draw_sensitivity_panel(ax, panel_df, add_legend=is_first)
                        if c_i == 0:
                            ax.set_ylabel("Sensitivity (max / min)")
                    if r_i == nrows - 1 or (
                        r_i + 1 < nrows and not fp.axs[r_i + 1, c_i].get_visible()
                    ):
                        ax.set_xlabel(x_label)

        _annotate_caches(
            fp,
            active_caches,
            x=x,
            y=y if mode == "envelope" else None,
            col=col,
            row=row,
        )
        fp.fig.tight_layout(rect=[0, 0, 1, 0.94] if isinstance(ds, XRGroup) else None)
        return fp

    return _iter_and_plot(ds, _plot, save, col=col, row=row, caches=active_caches)


def _log_cell_edges(values: np.ndarray) -> np.ndarray:
    """Compute log-space cell edges around sorted positive 1D coordinate values."""
    vals = np.asarray(values, dtype=np.float64)
    if len(vals) == 1:
        return np.array([vals[0] / np.sqrt(2.0), vals[0] * np.sqrt(2.0)])
    log_v = np.log10(vals)
    mids = 0.5 * (log_v[:-1] + log_v[1:])
    first = log_v[0] - 0.5 * (log_v[1] - log_v[0])
    last = log_v[-1] + 0.5 * (log_v[-1] - log_v[-2])
    return 10.0 ** np.concatenate(([first], mids, [last]))


@cli.command("scaling")
@plot_save
@plot_caches
@common_plot_options("--row", "--col", __data="bandwidth_gbs")
@click.option(
    "--add",
    "extra_files",
    type=click.Path(exists=True),
    multiple=True,
    help="Additional benchmark file(s) with other thread counts to include in scaling.",
)
@click.option(
    "--mode",
    type=click.Choice(["surface", "curves"]),
    default="surface",
    show_choices=True,
    help=(
        "2D heatmap of size × nthreads ('surface') or 1D scaling curves vs nthreads "
        "per cache tier/size ('curves')."
    ),
)
@click.option(
    "--metric",
    type=click.Choice(["raw", "speedup", "efficiency"]),
    default="raw",
    show_choices=True,
    help=(
        "Metric to display: raw values ('raw'), speedup vs lowest thread count "
        "('speedup'), or parallel scaling efficiency ('efficiency')."
    ),
)
@click.option(
    "--reduce",
    "reduce_func",
    type=click.Choice(["max", "median", "mean", "min"]),
    default="max",
    show_choices=True,
    help="Reduction across placements at each (nthreads, size) point.",
)
@pass_exps
def scaling_command(
    exps, data, row, col, extra_files, mode, metric, reduce_func, save, caches
):
    """Create multi-thread scaling surface or curve plots across thread counts."""
    ds = exps.stack.experiment
    active_caches = caches or exps.caches

    if extra_files:
        if isinstance(ds, XRGroup):
            raise click.UsageError(
                "Cannot use --add on a grouped experiment; merge or pass --add before groupby."
            )
        # Align added files to any coordinate filters already applied to `ds`
        filter_coords = [
            c
            for c in ("method", "kernel", "first_touch", "elem_bytes")
            if c in ds.coords
        ]
        allowed = {c: set(np.unique(ds.coords[c].values)) for c in filter_coords}
        extra_dss = []
        for f in extra_files:
            eds = OMBAccessor.read(f)
            mask = np.ones(eds.sizes["benchmark"], dtype=bool)
            for c, vals in allowed.items():
                if c in eds.coords:
                    mask &= np.isin(eds.coords[c].values, list(vals))
            extra_dss.append(eds.isel(benchmark=mask.nonzero()[0]))
        ds = _concat_experiments([ds, *extra_dss])

    sample = _sample_dataset(ds)
    if "nthreads" not in sample.coords:
        raise click.UsageError(
            "Dataset is missing the 'nthreads' coordinate needed for scaling plots."
        )
    if np.unique(sample.coords["nthreads"].values).size < 2:
        _log.warning(
            "scaling plot has fewer than 2 distinct thread counts; "
            "use 'merge' or '--add' to combine multiple ompN benchmark files"
        )

    raw_label = _format_coord_label(sample, data)

    def _transform_metric(
        pivot: pd.DataFrame,
    ) -> tuple[pd.DataFrame, str]:
        nts = pivot.index.to_numpy(dtype=np.float64)
        n_ref = nts[0]
        if metric == "raw":
            return pivot, raw_label
        ref_row = pivot.iloc[0].replace(0, np.nan)
        speedup = pivot.divide(ref_row, axis=1)
        if metric == "speedup":
            return speedup, f"Speedup vs {int(n_ref)}T"
        eff = speedup.divide(nts / n_ref, axis=0)
        return eff, f"Scaling efficiency vs {int(n_ref)}T"

    def _plot(sub_ds: XRData):
        need_coords = [c for c in ("nthreads", "size", col, row) if c]
        df = _dataset_to_frame(sub_ds, data, need_coords)
        col_vals = (
            _ordered_unique(df[col].values, col, active_caches)
            if col is not None
            else None
        )
        row_vals = (
            _ordered_unique(df[row].values, row, active_caches)
            if row is not None
            else None
        )

        if mode == "surface":
            fp = _make_facet_plot(
                col_vals,
                row_vals,
                col,
                row,
                sharex=True,
                sharey=True,
                panel_width=4.6,
                panel_height=3.4,
            )
            nrows, ncols = fp.axs.shape

            # Precompute all panel pivots to share color limits across facets
            panel_grids: dict[tuple[int, int], pd.DataFrame] = {}
            cbar_label = raw_label
            vmin, vmax = np.inf, -np.inf
            for r_i in range(nrows):
                for c_i in range(ncols):
                    nd = fp.name_dicts[r_i, c_i]
                    if nd is None or not fp.axs[r_i, c_i].get_visible():
                        continue
                    mask = np.ones(len(df), dtype=bool)
                    for k, v in nd.items():
                        mask &= df[k].values == v
                    pdf = df.loc[mask]
                    if pdf.empty:
                        continue
                    piv = (
                        pdf.pivot_table(
                            index="nthreads",
                            columns="size",
                            values=data,
                            aggfunc=reduce_func,
                            observed=True,
                        )
                        .sort_index(axis=0)
                        .sort_index(axis=1)
                    )
                    piv, cbar_label = _transform_metric(piv)
                    panel_grids[(r_i, c_i)] = piv
                    vals = piv.to_numpy(dtype=np.float64)
                    if np.isfinite(vals).any():
                        vmin = min(vmin, float(np.nanmin(vals)))
                        vmax = max(vmax, float(np.nanmax(vals)))

            if not np.isfinite(vmin):
                vmin, vmax = 0.0, 1.0

            mesh = None
            for (r_i, c_i), piv in panel_grids.items():
                ax = fp.axs[r_i, c_i]
                xs = piv.columns.to_numpy(dtype=np.float64)
                nts = piv.index.to_numpy(dtype=np.int64)
                x_edges = _log_cell_edges(xs)
                y_edges = np.arange(len(nts) + 1, dtype=np.float64) - 0.5
                mesh = ax.pcolormesh(
                    x_edges,
                    y_edges,
                    piv.to_numpy(dtype=np.float64),
                    cmap="viridis",
                    shading="flat",
                    vmin=vmin,
                    vmax=vmax,
                )
                ax.set_xscale("log")
                ax.set_yticks(np.arange(len(nts)))
                ax.set_yticklabels([str(n) for n in nts])
                if c_i == 0:
                    ax.set_ylabel("Threads")
                if r_i == nrows - 1 or (
                    r_i + 1 < nrows and not fp.axs[r_i + 1, c_i].get_visible()
                ):
                    ax.set_xlabel("Memory [MB]")

            _annotate_caches(fp, active_caches, x="size", col=col, row=row)
            top = 0.92 if isinstance(ds, XRGroup) else 0.98
            fp.fig.tight_layout(rect=[0, 0, 0.83, top])
            if mesh is not None:
                cax = fp.fig.add_axes([0.85, 0.14, 0.025, top - 0.22])
                fp.fig.colorbar(mesh, cax=cax, label=cbar_label)
            return fp

        # mode == "curves": bandwidth / speedup / efficiency vs nthreads per cache tier or size
        if active_caches:
            df["_series"] = [
                _cache_tier_label(float(s), active_caches) for s in df["size"].values
            ]
            series_order = _ordered_unique(
                df["_series"].values, "cache_tier", active_caches
            )
            legend_title = "Cache tier"
        else:
            uniq_sizes = np.sort(np.unique(df["size"].values))
            if len(uniq_sizes) > 8:
                pick = np.unique(np.linspace(0, len(uniq_sizes) - 1, 8, dtype=int))
                uniq_sizes = uniq_sizes[pick]
                df = df[df["size"].isin(uniq_sizes)].copy()
            df["_series"] = [f"{s:g} MB" for s in df["size"].values]
            series_order = [f"{s:g} MB" for s in uniq_sizes]
            legend_title = "Memory"

        fp = _make_facet_plot(col_vals, row_vals, col, row, sharex=True, sharey=True)
        prop_cycle = plt.rcParams["axes.prop_cycle"].by_key().get("color", ["C0"])
        series_colors = {
            s: prop_cycle[i % len(prop_cycle)] for i, s in enumerate(series_order)
        }
        nrows, ncols = fp.axs.shape
        for r_i in range(nrows):
            for c_i in range(ncols):
                ax = fp.axs[r_i, c_i]
                nd = fp.name_dicts[r_i, c_i]
                if nd is None or not ax.get_visible():
                    continue
                mask = np.ones(len(df), dtype=bool)
                for k, v in nd.items():
                    mask &= df[k].values == v
                pdf = df.loc[mask]
                if pdf.empty:
                    continue
                piv = pdf.pivot_table(
                    index="nthreads",
                    columns="_series",
                    values=data,
                    aggfunc=reduce_func,
                    observed=True,
                ).sort_index(axis=0)
                cols_present = [s for s in series_order if s in piv.columns]
                piv = piv[cols_present]
                piv, y_label_metric = _transform_metric(piv)

                nts = piv.index.to_numpy(dtype=np.float64)
                for s_name in cols_present:
                    ax.plot(
                        nts,
                        piv[s_name].to_numpy(dtype=np.float64),
                        marker="o",
                        linewidth=1.6,
                        color=series_colors[s_name],
                        label=s_name,
                    )
                if metric == "efficiency":
                    ax.axhline(1.0, color="0.5", linestyle="--", linewidth=0.9)
                elif metric == "speedup":
                    ax.plot(
                        nts,
                        nts / nts[0],
                        color="0.5",
                        linestyle="--",
                        linewidth=0.9,
                    )
                ax.set_xticks(nts)
                ax.set_xticklabels([str(int(n)) for n in nts])
                ax.grid(True, alpha=0.25)
                if r_i == 0 and c_i == 0:
                    handles = [
                        plt.Line2D(
                            [0],
                            [0],
                            marker="o",
                            linewidth=1.6,
                            color=series_colors[s],
                            label=s,
                        )
                        for s in series_order
                    ]
                    if metric in ("efficiency", "speedup"):
                        handles.append(
                            plt.Line2D(
                                [0],
                                [0],
                                linestyle="--",
                                linewidth=0.9,
                                color="0.5",
                                label="ideal",
                            )
                        )
                    ax.legend(
                        handles=handles,
                        title=legend_title,
                        fontsize="x-small",
                        framealpha=0.85,
                    )
                if c_i == 0:
                    ax.set_ylabel(y_label_metric)
                if r_i == nrows - 1 or (
                    r_i + 1 < nrows and not fp.axs[r_i + 1, c_i].get_visible()
                ):
                    ax.set_xlabel("Threads")

        fp.fig.tight_layout(rect=[0, 0, 1, 0.94] if isinstance(ds, XRGroup) else None)
        return fp

    return _iter_and_plot(ds, _plot, save, col=col, row=row, caches=active_caches)


def _classify_topology(ds: XRData, classify: str) -> tuple[np.ndarray, list[str]]:
    """Classify each benchmark row's thread placement into a topology class label."""
    pos_name = ds.omb.position_name
    pos_names = ds.omb.position_names()
    if not pos_names:
        raise click.UsageError(
            "Current dataset has no place_* or domain_* coordinates to classify."
        )

    if classify == "count":
        ds_cnt = ds.omb.create_position_count_coord()
        labels = ds_cnt.coords[f"{pos_name}_count"].values.astype(str)
        return labels, sorted_places(list(np.unique(labels)))

    cols = [ds.coords[p].values.astype(str) for p in pos_names]
    n_threads = len(pos_names)
    distinct_counts = [len(set(row)) for row in zip(*cols)]

    if classify == "distinct":
        labels = np.array(
            [f"{k} {pos_name}{'s' if k != 1 else ''}" for k in distinct_counts],
            dtype=str,
        )
        order = [
            f"{k} {pos_name}{'s' if k != 1 else ''}"
            for k in sorted(set(distinct_counts))
        ]
        return labels, order

    # classify == "locality"
    labels_list: list[str] = []
    for k in distinct_counts:
        if k == 1:
            labels_list.append(f"intra-{pos_name}")
        elif k == n_threads:
            labels_list.append(f"inter-{pos_name}")
        else:
            labels_list.append(f"{k}-{pos_name}s")
    labels = np.array(labels_list, dtype=str)

    order: list[str] = []
    for k in sorted(set(distinct_counts)):
        if k == 1:
            order.append(f"intra-{pos_name}")
        elif k == n_threads:
            order.append(f"inter-{pos_name}")
        else:
            order.append(f"{k}-{pos_name}s")
    return labels, order


def _draw_distribution_groups(
    ax,
    positions: Sequence[float],
    groups: Sequence[np.ndarray],
    colors: Sequence[str],
    style: str,
    width: float,
    rng: np.random.Generator,
) -> None:
    """Draw violin/box/individual-point distributions on `ax` at `positions`."""
    show_violin = style in ("violin", "violin+points")
    show_box = style == "box+points"
    show_points = style in ("violin+points", "box+points", "points")

    for pos, vals, color in zip(positions, groups, colors):
        vals = vals[np.isfinite(vals)]
        if len(vals) == 0:
            continue

        if show_violin:
            if len(vals) >= 2 and np.ptp(vals) > 0:
                vp = ax.violinplot(
                    [vals],
                    positions=[pos],
                    widths=width,
                    showmeans=False,
                    showmedians=True,
                    showextrema=False,
                )
                for body in vp["bodies"]:
                    body.set_facecolor(color)
                    body.set_edgecolor(color)
                    body.set_alpha(0.32)
                if "cmedians" in vp:
                    vp["cmedians"].set_color(color)
                    vp["cmedians"].set_linewidth(1.8)
            else:
                ax.hlines(
                    float(np.median(vals)),
                    pos - width * 0.35,
                    pos + width * 0.35,
                    colors=color,
                    linewidth=2.0,
                )

        if show_box:
            bp = ax.boxplot(
                [vals],
                positions=[pos],
                widths=width * 0.65,
                patch_artist=True,
                showfliers=False,
                medianprops={"color": "black", "linewidth": 1.6},
                whiskerprops={"color": color, "linewidth": 1.1},
                capprops={"color": color, "linewidth": 1.1},
                boxprops={"facecolor": color, "edgecolor": color, "alpha": 0.32},
            )
            _ = bp

        if show_points:
            jitter_scale = width * (0.28 if style == "points" else 0.16)
            jitter = rng.uniform(-jitter_scale, jitter_scale, size=len(vals))
            ax.scatter(
                pos + jitter,
                vals,
                s=11 if len(vals) < 120 else 7,
                color=color,
                alpha=0.55 if len(vals) < 120 else 0.35,
                edgecolors="none",
                zorder=3,
            )
            if style == "points":
                med = float(np.median(vals))
                ax.hlines(
                    med,
                    pos - width * 0.35,
                    pos + width * 0.35,
                    colors="black",
                    linewidth=1.8,
                    zorder=4,
                )


@cli.command("topology")
@plot_save
@plot_caches
@common_plot_options("--row", "--col", "--yscale", __y="bandwidth_gbs")
@click.option(
    "--classify",
    type=click.Choice(["locality", "count", "distinct"]),
    default="locality",
    show_choices=True,
    help=(
        "How to group placements: 'locality' (intra- vs inter-domain), "
        "'count' (exact <pos>_count tuple), or 'distinct' (number of unique domains/places)."
    ),
)
@click.option(
    "--style",
    type=click.Choice(["violin+points", "violin", "box+points", "points"]),
    default="violin+points",
    show_choices=True,
    help=(
        "Distribution style: overlay individual points on violins ('violin+points'), "
        "raw individual strip points only ('points'), 'box+points', or 'violin'."
    ),
)
@click.option(
    "--by-tier/--no-by-tier",
    default=True,
    help="Split distributions by cache tier when --caches is provided (default: enabled).",
)
@pass_exps
def topology_command(exps, y, yscale, row, col, classify, style, by_tier, save, caches):
    """Plot bandwidth distributions by thread-placement topology class.

    Defaults to `violin+points` so individual observations are overlaid on the
    density estimate; use `--style points` to inspect individual observations alone.
    """
    ds = exps.stack.experiment
    sample = _sample_dataset(ds)
    active_caches = caches or exps.caches

    resolved_yscale = _get_coord_scale(sample, y, yscale)
    base_meta = _baseline_meta(sample)
    y_label = _format_coord_label(sample, y)
    use_tiers = bool(active_caches) and by_tier and "size" in sample.coords
    facet_by_tier = use_tiers and col is None and row is None
    eff_col = "cache_tier" if facet_by_tier else col
    eff_row = row

    def _plot(sub_ds: XRData):
        topo_labels, topo_order = _classify_topology(sub_ds, classify)
        need_coords = [c for c in ("size", col, row) if c]
        df = _dataset_to_frame(sub_ds, y, need_coords)
        df["topology_class"] = topo_labels

        if use_tiers:
            df["cache_tier"] = [
                _cache_tier_label(float(s), active_caches) for s in df["size"].values
            ]

        col_vals = (
            _ordered_unique(df[eff_col].values, eff_col, active_caches)
            if eff_col is not None
            else None
        )
        row_vals = (
            _ordered_unique(df[eff_row].values, eff_row, active_caches)
            if eff_row is not None
            else None
        )

        # Group side-by-side by topology_class on a cache_tier x-axis when faceted elsewhere
        grouped_x_by_tier = use_tiers and not facet_by_tier
        panel_w = max(4.2, 0.85 * len(topo_order) + 2.0)
        fp = _make_facet_plot(
            col_vals,
            row_vals,
            eff_col,
            eff_row,
            sharex=True,
            sharey=True,
            panel_width=min(panel_w, 7.5),
            panel_height=3.6,
        )
        prop_cycle = plt.rcParams["axes.prop_cycle"].by_key().get("color", ["C0"])
        topo_colors = {
            t: prop_cycle[i % len(prop_cycle)] for i, t in enumerate(topo_order)
        }
        rng = np.random.default_rng(42)

        nrows, ncols = fp.axs.shape
        for r_i in range(nrows):
            for c_i in range(ncols):
                ax = fp.axs[r_i, c_i]
                nd = fp.name_dicts[r_i, c_i]
                if nd is None or not ax.get_visible():
                    continue
                mask = np.ones(len(df), dtype=bool)
                for k, v in nd.items():
                    mask &= df[k].values == v
                pdf = df.loc[mask]

                if grouped_x_by_tier:
                    tier_order = _ordered_unique(
                        df["cache_tier"].values, "cache_tier", active_caches
                    )
                    n_topo = max(1, len(topo_order))
                    group_w = 0.78 / n_topo
                    for t_i, t_name in enumerate(topo_order):
                        offsets = (
                            np.arange(len(tier_order), dtype=np.float64)
                            + (t_i - 0.5 * (n_topo - 1)) * group_w
                        )
                        groups = [
                            pdf.loc[
                                (pdf["cache_tier"] == tier)
                                & (pdf["topology_class"] == t_name),
                                y,
                            ].to_numpy(dtype=np.float64)
                            for tier in tier_order
                        ]
                        _draw_distribution_groups(
                            ax,
                            offsets,
                            groups,
                            [topo_colors[t_name]] * len(tier_order),
                            style,
                            group_w * 0.9,
                            rng,
                        )
                    ax.set_xticks(np.arange(len(tier_order)))
                    ax.set_xticklabels(
                        tier_order, rotation=20, ha="right", fontsize="small"
                    )
                    if r_i == 0 and c_i == 0:
                        handles = [
                            plt.Line2D(
                                [0],
                                [0],
                                marker="o",
                                linestyle="",
                                color=topo_colors[t],
                                label=t,
                            )
                            for t in topo_order
                        ]
                        ax.legend(handles=handles, title="Topology", fontsize="x-small")
                else:
                    positions = np.arange(len(topo_order), dtype=np.float64)
                    groups = [
                        pdf.loc[pdf["topology_class"] == t_name, y].to_numpy(
                            dtype=np.float64
                        )
                        for t_name in topo_order
                    ]
                    colors = [topo_colors[t_name] for t_name in topo_order]
                    _draw_distribution_groups(
                        ax, positions, groups, colors, style, 0.72, rng
                    )
                    ax.set_xticks(positions)
                    rotate = (
                        30
                        if len(topo_order) > 3 or max(map(len, topo_order)) > 10
                        else 0
                    )
                    ax.set_xticklabels(
                        topo_order,
                        rotation=rotate,
                        ha="right" if rotate else "center",
                        fontsize="small",
                    )

                if resolved_yscale:
                    ax.set_yscale(resolved_yscale)
                if base_meta is not None:
                    ax.axhline(
                        float(base_meta["ref"]),
                        color="0.25",
                        linestyle=":",
                        linewidth=1.1,
                        zorder=2,
                    )
                ax.grid(True, axis="y", alpha=0.25)
                if c_i == 0:
                    ax.set_ylabel(y_label)

        fp.fig.tight_layout(rect=[0, 0, 1, 0.94] if isinstance(ds, XRGroup) else None)
        return fp

    return _iter_and_plot(
        ds, _plot, save, col=eff_col, row=eff_row, caches=active_caches
    )


if __name__ == "__main__":
    cli()
