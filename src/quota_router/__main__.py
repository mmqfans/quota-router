"""Module entrypoint for `python -m quota_router`."""

import sys

from quota_router.cli import main

if __name__ == "__main__":
    sys.exit(main())
