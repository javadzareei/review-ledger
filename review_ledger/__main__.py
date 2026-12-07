"""Module entry point for ``python -m review_ledger``."""

from __future__ import annotations

import sys

from review_ledger.cli import main

if __name__ == "__main__":
    sys.exit(main())
