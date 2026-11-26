"""`python -m tia ...` works before the `tia` command is installed (first-run setup)."""
import sys

from .cli import main

sys.exit(main())
