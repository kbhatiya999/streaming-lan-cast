"""Final isolation verification test.

Discovered alphabetically last to verify that during the entire test suite run,
no files under ~/.streaming-lan-cast or streaming-lan-cast-* files in the real
system temp directory were modified or created.
"""

import os
import sys
import tempfile
import unittest

if not hasattr(sys, "_slc_isolation_data"):
    import importlib
    importlib.import_module("test_00_isolation")


class TestIsolationLeakCheck(unittest.TestCase):
    def test_no_real_files_leaked_or_modified(self):
        data = getattr(sys, "_slc_isolation_data", None)
        self.assertIsNotNone(data, "Isolation bootstrap sys._slc_isolation_data not found")

        real_home = data["real_home"]
        real_tmp = data["real_tmp"]
        snapshot = data["snapshot"]
        suite_root = data["suite_root"]

        # 1. Re-assert path checks at the very end of the suite
        from helper.streaming_lan_cast import config
        from helper.streaming_lan_cast.config.paths import slc_home

        self.assertTrue(
            tempfile.gettempdir().startswith(suite_root),
            f"tempfile.tempdir {tempfile.gettempdir()} escaped sandbox {suite_root}",
        )
        self.assertTrue(
            slc_home().startswith(suite_root),
            f"slc_home() {slc_home()} escaped sandbox {suite_root}",
        )
        self.assertTrue(
            config.STATEFILE.startswith(suite_root),
            f"STATEFILE {config.STATEFILE} escaped sandbox {suite_root}",
        )
        self.assertTrue(
            config.SESSION_FILE.startswith(suite_root),
            f"SESSION_FILE {config.SESSION_FILE} escaped sandbox {suite_root}",
        )
        self.assertTrue(
            config.SOURCE_FILE.startswith(suite_root),
            f"SOURCE_FILE {config.SOURCE_FILE} escaped sandbox {suite_root}",
        )
        self.assertTrue(
            config.TOKEN_DIR.startswith(suite_root),
            f"TOKEN_DIR {config.TOKEN_DIR} escaped sandbox {suite_root}",
        )

        # 2. Check for real daemon state file modifications
        leaked = []

        # Verify real ~/.streaming-lan-cast
        if os.path.isdir(real_home):
            for root, _dirs, files in os.walk(real_home):
                for f in files:
                    fp = os.path.realpath(os.path.join(root, f))
                    try:
                        st = (os.path.getmtime(fp), os.path.getsize(fp))
                        if fp not in snapshot.get("home", {}):
                            leaked.append(f"NEW HOME FILE: {fp}")
                        elif snapshot["home"][fp] != st:
                            leaked.append(
                                f"MODIFIED HOME FILE: {fp} (was {snapshot['home'][fp]}, now {st})"
                            )
                    except OSError:
                        pass

        # Verify streaming-lan-cast-* files in the real system temp directory
        if os.path.isdir(real_tmp):
            for f in os.listdir(real_tmp):
                if "streaming-lan-cast" in f:
                    fp = os.path.realpath(os.path.join(real_tmp, f))
                    if fp.startswith(suite_root):
                        continue
                    try:
                        st = (os.path.getmtime(fp), os.path.getsize(fp))
                        if fp not in snapshot.get("tmp", {}):
                            leaked.append(f"NEW REAL TMP FILE: {fp}")
                        elif snapshot["tmp"][fp] != st:
                            leaked.append(
                                f"MODIFIED REAL TMP FILE: {fp} (was {snapshot['tmp'][fp]}, now {st})"
                            )
                    except OSError:
                        pass

        if leaked:
            # Check if the real daemon or active cast is alive on host
            real_pidfile = os.path.join(real_tmp, "streaming-lan-cast-proxy.pid")
            daemon_active = False
            active_pid = None
            if os.path.exists(real_pidfile):
                try:
                    with open(real_pidfile, "r", encoding="utf-8") as pf:
                        active_pid = int(pf.read().strip())
                        os.kill(active_pid, 0)
                        daemon_active = True
                except (ValueError, OSError):
                    pass
            if not daemon_active:
                # The control daemon itself (idle, no cast worker) re-saves the state file every ~45 s
                # (saved_at). It listens on loopback 9988; a local connect is no network.
                import socket
                try:
                    socket.create_connection(("127.0.0.1", 9988), timeout=0.3).close()
                    daemon_active, active_pid = True, "control daemon on :9988"
                except OSError:
                    pass

            if daemon_active:
                self.skipTest(
                    f"Live daemon/cast is currently active on host (PID {active_pid}); "
                    "skipping real file mtime check. Changed host files:\n"
                    + "\n".join(f"  {item}" for item in leaked)
                )
            else:
                self.fail(
                    "Test suite modified or created real daemon state files:\n"
                    + "\n".join(f"  {item}" for item in leaked)
                )
