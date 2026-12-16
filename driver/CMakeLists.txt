
if( OMB_INSTALL )
  # Install the script programs
  install(
    PROGRAMS omb-driver.sh
    TYPE "BIN"
    # Omit the .sh suffix
    RENAME omb-driver
    PERMISSIONS
      OWNER_READ OWNER_WRITE OWNER_EXECUTE
      GROUP_READ GROUP_EXECUTE
      WORLD_READ WORLD_EXECUTE
  )

  install(
    PROGRAMS omb-sysinfo.sh
    TYPE "BIN"
    # Omit the .sh suffix
    RENAME omb-sysinfo
    PERMISSIONS
      OWNER_READ OWNER_WRITE OWNER_EXECUTE
      GROUP_READ GROUP_EXECUTE
      WORLD_READ WORLD_EXECUTE
  )

  install(
    PROGRAMS omb-analyzer.py
    TYPE "BIN"
    # Omit the .py suffix
    RENAME omb-analyzer
    PERMISSIONS
      OWNER_READ OWNER_WRITE OWNER_EXECUTE
      GROUP_READ GROUP_EXECUTE
      WORLD_READ WORLD_EXECUTE
  )
endif()
