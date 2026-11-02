#!/usr/bin/env python3
"""streaming-lan-cast helper: Universal LAN media streaming engine for Google Cast and DLNA."""

import os
import sys

# Ensure helper directory is in sys.path so streaming_lan_cast package can be imported
_DIR = os.path.dirname(os.path.abspath(__file__))
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

from streaming_lan_cast.cli import main

if __name__ == "__main__":
    main()
