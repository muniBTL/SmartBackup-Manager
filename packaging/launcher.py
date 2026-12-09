"""Entry point bundled by PyInstaller on both Mac and Windows."""
import sys

from smartbackup.main import main

if __name__ == "__main__":
    sys.exit(main())
