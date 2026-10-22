#!/usr/bin/env python3
"""Entry point for the Nova compiler.

    python novac.py run examples/hello.nv
    python novac.py build examples/hello.nv -o hello.exe
"""
import sys

from nova.cli import main

if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:  # e.g. `novac.py ir file.nv | head`
        sys.exit(0)
