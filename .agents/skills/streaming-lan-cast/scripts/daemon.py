#!/usr/bin/env python3
"""
Developer CLI to control and inspect the streaming-lan-cast helper daemon.
Saves tokens by filtering out high-frequency polling noise from logs.
"""
import sys, os, time, subprocess, json, urllib.request, urllib.error, argparse

TOKEN_FILE = os.path.expanduser("~/.streaming-lan-cast/token")
LOG_DIR = os.path.expanduser("~/.streaming-lan-cast/logs")
DAEMON_LOG = os.path.join(LOG_DIR, "daemon.log")
CAST_LOG = os.path.join(LOG_DIR, "cast.log")
RUNTIME_HELPER = os.path.expanduser("~/.local/share/streaming-lan-cast/streaming-lan-cast-helper.py")
VENV_PYTHON = os.path.expanduser("~/.local/share/streaming-lan-cast/venv/bin/python")

def get_token():
    if not os.path.exists(TOKEN_FILE):
        return ""
    with open(TOKEN_FILE, "r", encoding="utf-8") as f:
        return f.read().strip()

def api_call(path, method="GET", data=None):
    token = get_token()
    headers = {"X-LanCast-Token": token} if token else {}
    req_data = urllib.parse.urlencode(data).encode("utf-8") if data else None
    url = f"http://127.0.0.1:9988{path}"
    req = urllib.request.Request(url, data=req_data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": str(e)}

def cmd_status(args):
    token = get_token()
    print(f"Auth Token: {token[:4]}...{token[-4:] if len(token) > 8 else ''} ({'found' if token else 'missing'})")
    
    # Ping daemon
    ping = api_call("/ping")
    if not ping.get("ok"):
        print(f"Daemon Status: OFFLINE ({ping.get('error')})")
        return 1
    
    print(f"Daemon Status: ONLINE (v{ping.get('version')})")
    
    # Check cast status
    status = api_call("/status")
    if status.get("ok"):
        active = status.get("device") or status.get("url")
        if active:
            print(f"Active Cast: {status.get('url')} -> {status.get('device')} ({status.get('kind', 'dlna')})")
        else:
            print("Active Cast: None (idle)")
    
    # Discovered devices
    devs = api_call("/devices")
    if devs.get("ok"):
        devices = devs.get("devices", [])
        print(f"\nDiscovered Devices ({len(devices)}):")
        for d in devices:
            pref = "*" if d.get("preferred") else " "
            print(f" {pref} [{d.get('kind')}] {d.get('name')} ({d.get('host')}) - model: {d.get('model')}")

    # Check last failed cast
    failed_path = os.path.expanduser("~/.streaming-lan-cast/failed_cast.json")
    if os.path.exists(failed_path):
        try:
            with open(failed_path, "r", encoding="utf-8") as f:
                failed_info = json.load(f)
            print(f"\nLast Failed Cast:")
            print(f"  Time  : {failed_info.get('failed_at_iso') or 'unknown'}")
            print(f"  Target: {failed_info.get('name') or failed_info.get('device')} ({failed_info.get('url') or failed_info.get('media')})")
            print(f"  Error : {failed_info.get('error') or failed_info.get('reason')}")
            print(f"  --> Run 'daemon.py retry' or 'test-cast.py --retry' to retry directly.")
        except Exception:
            pass

    return 0

def find_repo_helper():
    curr = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        cand = os.path.join(curr, "helper", "streaming-lan-cast-helper.py")
        if os.path.exists(cand):
            return cand
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent
    return None

def cmd_restart(args):
    # Locate project helper script
    repo_helper = find_repo_helper()
    if repo_helper and os.path.exists(repo_helper):
        print(f"Updating runtime helper from: {repo_helper}")
        subprocess.run(["cp", repo_helper, RUNTIME_HELPER], check=True)
        repo_pkg = os.path.join(os.path.dirname(repo_helper), "streaming_lan_cast")
        runtime_pkg = os.path.join(os.path.dirname(RUNTIME_HELPER), "streaming_lan_cast")
        if os.path.exists(repo_pkg) and not os.path.islink(runtime_pkg):
            subprocess.run(["cp", "-r", repo_pkg, os.path.dirname(RUNTIME_HELPER)], check=True)
    
    print("Restarting daemon...")
    # Find and kill existing daemon (both helper script and -m streaming_lan_cast.cli)
    pids = set()
    for pat in ("streaming-lan-cast-helper.py --serve", "streaming_lan_cast.cli --serve"):
        p = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True)
        for pid in p.stdout.strip().split():
            if pid.isdigit():
                pids.add(int(pid))
    for pid in pids:
        try:
            os.kill(pid, 9)
        except Exception:
            pass
    
    time.sleep(1.2)
    # Check if launchd respawned it, or launch manually
    ping = api_call("/ping")
    if not ping.get("ok"):
        print("Starting helper daemon in background...")
        py = VENV_PYTHON if os.path.exists(VENV_PYTHON) else sys.executable
        subprocess.Popen([py, RUNTIME_HELPER, "--serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.2)
        ping = api_call("/ping")
    
    if ping.get("ok"):
        print(f"Daemon successfully restarted and healthy (v{ping.get('version')}).")
        return 0
    else:
        print(f"Failed to restart daemon: {ping.get('error')}")
        return 1

def cmd_log(args):
    target_log = CAST_LOG if getattr(args, "cast", False) else DAEMON_LOG
    if not os.path.exists(target_log):
        print(f"Log file {target_log} does not exist.")
        return 1
    
    def is_spam(line):
        # Filter high-frequency polling log messages that burn context tokens
        return "page reports live/behind/window" in line or "telemetry rx=" in line

    if args.follow:
        proc = subprocess.Popen(["tail", "-f", target_log], stdout=subprocess.PIPE, text=True)
        try:
            for line in proc.stdout:
                if not is_spam(line):
                    sys.stdout.write(line)
                    sys.stdout.flush()
        except KeyboardInterrupt:
            proc.terminate()
        return 0
    
    # Read last N lines filtering spam
    with open(target_log, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    
    filtered = [l for l in lines if not is_spam(l)]
    count = args.lines or 30
    for l in filtered[-count:]:
        sys.stdout.write(l)
    return 0

def cmd_retry(args):
    test_cast = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test-cast.py")
    if not os.path.exists(test_cast):
        print(f"Error: test-cast.py not found at {test_cast}", file=sys.stderr)
        return 1
    cmd = [sys.executable, test_cast, "--retry"]
    if getattr(args, "device", None):
        cmd.extend(["--device", args.device])
    if getattr(args, "timeout", None):
        cmd.extend(["--timeout", str(args.timeout)])
    return subprocess.call(cmd)

def cmd_stop(args):
    res = api_call("/stop")
    if res.get("ok"):
        print("Cast stopped successfully.")
        return 0
    print(f"Stop failed: {res.get('error')}")
    return 1

def main():
    p = argparse.ArgumentParser(description="streaming-lan-cast daemon controller")
    sub = p.add_subparsers(dest="cmd", required=True)
    
    sub.add_parser("status", help="Show daemon status, active cast, and discovered devices")
    sub.add_parser("restart", help="Update runtime helper from repo and restart daemon")
    sub.add_parser("stop", help="Stop current cast session")
    
    rp = sub.add_parser("retry", help="Retry the last failed cast directly and monitor playback")
    rp.add_argument("--device", "-d", help="Override target device IP")
    rp.add_argument("--timeout", "-t", type=int, default=25, help="Playback startup timeout")

    lp = sub.add_parser("log", help="Display cleaned daemon logs without polling noise")
    lp.add_argument("-f", "--follow", action="store_true", help="Follow log output")
    lp.add_argument("-n", "--lines", type=int, default=30, help="Number of filtered lines to show")
    lp.add_argument("-c", "--cast", action="store_true", help="Inspect cast.log instead of daemon.log")
    
    args = p.parse_args()
    if args.cmd == "status":
        sys.exit(cmd_status(args))
    elif args.cmd == "restart":
        sys.exit(cmd_restart(args))
    elif args.cmd == "log":
        sys.exit(cmd_log(args))
    elif args.cmd == "retry":
        sys.exit(cmd_retry(args))
    elif args.cmd == "stop":
        sys.exit(cmd_stop(args))

if __name__ == "__main__":
    main()
