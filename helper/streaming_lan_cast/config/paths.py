"""Centralised home-directory resolution for streaming-lan-cast.

Every path that touches ``~/.streaming-lan-cast`` MUST go through
:func:`slc_home` so that the playground and the test suite can redirect
state to an isolated directory via the ``SLC_HOME`` environment variable.

The value is read once at import time.  The playground worker sets
``SLC_HOME`` *before* importing any ``helper.streaming_lan_cast`` module.
"""

import os


def slc_home() -> str:
    """Return the resolved SLC home directory path.

    Reads ``SLC_HOME`` from the environment, falling back
    to ``~/.streaming-lan-cast``.
    """
    return os.environ.get(
        "SLC_HOME",
        os.path.join(os.path.expanduser("~"), ".streaming-lan-cast"),
    )
