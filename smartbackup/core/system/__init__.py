"""The operating-system layer. Everything that differs between Mac and Windows lives in
macos.py or windows.py; the rest of the app imports from here only.

  computer_name()        default name of this computer
  app_data_dir()         where settings.json lives
  list_drives()          drives the user can pick as a destination
  filesystem_type(path)  "exfat", "apfs", "ntfs"...
  reveal(path)           show an item in Finder / File Explorer
  eject(path)            safely eject a drive
  is_cloud_placeholder_name(name), is_cloud_placeholder_stat(st)
                         iCloud / OneDrive files whose contents are not on this computer
  change_time_ns(path, st)
                         when the file last changed in any way (catches edits that keep the modified date)
"""
from __future__ import annotations

import sys

from .common import CROSS_PLATFORM_FORMATS, DriveInfo

if sys.platform == "win32":
    from .windows import (FILE_MANAGER, NAME, PRIVACY_HINT, app_data_dir, change_time_ns, computer_name, eject,
                          filesystem_type, is_cloud_placeholder_name, is_cloud_placeholder_stat,
                          list_drives, reveal)
else:  # macOS (and Linux for development: same mount-table approach)
    from .macos import (FILE_MANAGER, NAME, PRIVACY_HINT, app_data_dir, change_time_ns, computer_name, eject,
                        filesystem_type, is_cloud_placeholder_name, is_cloud_placeholder_stat,
                        list_drives, reveal)

__all__ = ["CROSS_PLATFORM_FORMATS", "DriveInfo", "FILE_MANAGER", "NAME", "PRIVACY_HINT", "app_data_dir", "change_time_ns",
           "computer_name", "eject", "filesystem_type", "is_cloud_placeholder_name",
           "is_cloud_placeholder_stat", "list_drives", "reveal"]
