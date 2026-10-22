import sys

from .cli import main

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:  # e.g. `python -m nova ir file.nv | head`
        sys.exit(0)
