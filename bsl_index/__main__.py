"""Allow running as `python -m bsl_index`."""

from bsl_index.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
