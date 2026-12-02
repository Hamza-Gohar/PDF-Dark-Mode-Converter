"""Allow `python -m darkpdf_core` invocation."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
