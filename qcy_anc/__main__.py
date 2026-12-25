"""Allow running the package as `python3 -m qcy_anc`."""

import sys

from .cli import main

raise SystemExit(main(sys.argv[1:]))
