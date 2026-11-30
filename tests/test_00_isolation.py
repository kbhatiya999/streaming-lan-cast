"""Test suite bootstrap: isolate SLC_HOME and TMPDIR for all test discovery.

Discovered alphabetically first so that all subsequent test modules run in
an isolated sandbox and never modify ~/.streaming-lan-cast or the system temp.
"""

import atexit
import os
import shutil
import sys
import tempfile
import unittest
import uuid

if not hasattr(sys, "_slc_isolation_data"):
    # 1. Capture real host locations BEFORE modifying environment
    # Use realpath so symlinked /var vs /private/var are unified
    real_tmp = os.path.realpath(os.environ.get("TMPDIR") or "/tmp").rstrip("/")
    real_home = os.path.realpath(os.path.join(os.path.expanduser("~"), ".streaming-lan-cast"))

    # 2. Snapshot real daemon state before test suite execution begins
    snapshot = {"home": {}, "tmp": {}}
    if os.path.isdir(real_home):
        for root, _dirs, files in os.walk(real_home):
            for f in files:
                fp = os.path.join(root, f)
                try:
                    snapshot["home"][fp] = (os.path.getmtime(fp), os.path.getsize(fp))
                except OSError:
                    pass
    if os.path.isdir(real_tmp):
        for f in os.listdir(real_tmp):
            if "streaming-lan-cast" in f:
                fp = os.path.join(real_tmp, f)
                try:
                    snapshot["tmp"][fp] = (os.path.getmtime(fp), os.path.getsize(fp))
                except OSError:
                    pass

    # 3. Create sandbox root WITHOUT calling tempfile.mkdtemp() beforehand
    suite_root = os.path.join(real_tmp, f"slc-test-suite-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    sandbox_home = os.path.join(suite_root, "home")
    sandbox_tmp = os.path.join(suite_root, "tmp")

    os.makedirs(sandbox_home, mode=0o700, exist_ok=True)
    os.makedirs(sandbox_tmp, mode=0o700, exist_ok=True)

    # 4. Export sandbox environment and override cached tempfile.tempdir
    os.environ["SLC_HOME"] = sandbox_home
    os.environ["TMPDIR"] = sandbox_tmp
    # the VPN-only guard asks the OS for routes; tests run hermetic, and tests/test_vpn_only.py turns it on
    os.environ["SLC_VPN_ONLY"] = "0"
    tempfile.tempdir = sandbox_tmp

    def _cleanup():
        shutil.rmtree(suite_root, ignore_errors=True)

    atexit.register(_cleanup)

    sys._slc_isolation_data = {
        "suite_root": suite_root,
        "sandbox_home": sandbox_home,
        "sandbox_tmp": sandbox_tmp,
        "real_home": real_home,
        "real_tmp": real_tmp,
        "snapshot": snapshot,
    }

_DATA = sys._slc_isolation_data
_SUITE_ROOT = _DATA["suite_root"]
_SANDBOX_HOME = _DATA["sandbox_home"]
_SANDBOX_TMP = _DATA["sandbox_tmp"]
_REAL_SLC_HOME = _DATA["real_home"]
_REAL_TMPDIR = _DATA["real_tmp"]
REAL_SNAPSHOT = _DATA["snapshot"]


class TestSuiteIsolation(unittest.TestCase):
    def test_isolation_active(self):
        self.assertEqual(tempfile.gettempdir(), _SANDBOX_TMP)
        from helper.streaming_lan_cast.config.paths import slc_home
        self.assertEqual(slc_home(), _SANDBOX_HOME)

        from helper.streaming_lan_cast import config
        self.assertTrue(
            config.STATEFILE.startswith(_SANDBOX_TMP),
            f"STATEFILE {config.STATEFILE} is not inside sandbox {_SANDBOX_TMP}",
        )
        self.assertTrue(
            config.SESSION_FILE.startswith(_SANDBOX_TMP),
            f"SESSION_FILE {config.SESSION_FILE} is not inside sandbox {_SANDBOX_TMP}",
        )
        self.assertTrue(
            config.SOURCE_FILE.startswith(_SANDBOX_TMP),
            f"SOURCE_FILE {config.SOURCE_FILE} is not inside sandbox {_SANDBOX_TMP}",
        )
        self.assertTrue(
            config.TOKEN_DIR.startswith(_SANDBOX_HOME),
            f"TOKEN_DIR {config.TOKEN_DIR} is not inside sandbox {_SANDBOX_HOME}",
        )
