"""``python -m dkms.worker [--once]`` entry point."""

import sys

from dkms.worker.main import main

if __name__ == "__main__":
    sys.exit(main())
