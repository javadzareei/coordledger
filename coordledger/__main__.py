"""Support ``python -m coordledger`` invocation."""

from __future__ import annotations

import sys

from coordledger.cli import main

if __name__ == "__main__":
    sys.exit(main())
