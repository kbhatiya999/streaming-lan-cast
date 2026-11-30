#!/usr/bin/env python3
"""
Developer CLI to trigger a test cast and monitor initial playback latency,
or retry a failed cast directly using stored failure state.
Verifies full end-to-end casting pipeline in 1 line without opening a browser.
"""
import sys, os, time, json, urllib.request, urllib.error, argparse, re

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
import daemon, dlna_cmd

def get_storage_dir():
    return os.environ.get("SLC_HOME") or os.path.expanduser("~/.streaming-lan-cast")

def load_stored_cast(prefer_failed=True):
    home = get_storage_dir()
    failed_path = os.path.join(home, "failed_cast.json")
    last_path = os.path.join(home, "last_cast.json")
    
    if prefer_failed and os.path.exists(failed_path):
        try:
            with open(failed_path, "r", encoding="utf-8") as f:
                return json.load(f), "failed"
        except Exception:
            pass
    if os.path.exists(last_path):
        try:
            with open(last_path, "r", encoding="utf-8") as f:
                return json.load(f), "last"
        except Exception:
            pass
    if os.path.exists(failed_path):
        try:
            with open(failed_path, "r", encoding="utf-8") as f:
                return json.load(f), "failed"
        except Exception:
            pass
    return None, ""

def print_cast_summary(title, data):
    if not data:
        print(f"=== {title}: None recorded ===")
        return
    print(f"=== {title} ===")
    ts = data.get("failed_at_iso") or data.get("time_iso") or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(data.get("time", 0)))
    print(f"  Timestamp : {ts}")
    dev = data.get("name") or data.get("device") or "unknown"
    print(f"  Device    : {dev} ({data.get('device', '')}) [{data.get('kind', 'dlna')}]")
    print(f"  Page URL  : {data.get('url', 'none')}")
    if data.get("media"):
        print(f"  Media URL : {data.get('media')}")
    if data.get("items"):
        items = data["items"]
        print(f"  Queue     : {len(items)} items")
        for i, it in enumerate(items[:3]):
            print(f"               #{i+1}: {it.get('title', 'Video')} ({it.get('duration', 0)}s)")
        if len(items) > 3:
            print(f"               ... +{len(items)-3} more")
    print(f"  Strategy  : {data.get('strategy') or 'auto'} | Quality: {data.get('quality', 'best')}")
    if data.get("reason") or data.get("error"):
        print(f"  Failure   : {data.get('reason', '')} - {data.get('error', '')}")
    print("=" * 50)

def main():
    p = argparse.ArgumentParser(description="Trigger and verify a cast session, or retry a failed cast")
    p.add_argument("url", nargs="?", default="", help="Media or stream page URL to cast (optional if using --retry or --last)")
    p.add_argument("--retry", "--last-failed", action="store_true", dest="retry_failed", help="Retry the last failed cast directly from stored failure state")
    p.add_argument("--last", action="store_true", help="Replay the last cast session")
    p.add_argument("--info", action="store_true", help="Inspect stored last cast and last failed cast without executing")
    p.add_argument("--device", "-d", help="Target device IP (auto-detects or uses stored device if omitted)")
    p.add_argument("--kind", "-k", default="", choices=["", "dlna", "cast"], help="Cast protocol (dlna or cast)")
    p.add_argument("--quality", "-q", default="", help="Quality (default: best or stored quality)")
    p.add_argument("--strategy", "-s", default="", help="Force specific delivery strategy (e.g. seekable-file, proxied-hls)")
    p.add_argument("--media", "-m", default="", help="Direct media URL")
    p.add_argument("--headers", "-H", default="", help="Headers as JSON string or file path")
    p.add_argument("--items", "-i", default="", help="Queue items list as JSON string or file path")
    p.add_argument("--mode", default="", choices=["", "append", "playlist"], help="Queue playback mode: append (combined) or playlist (discrete)")
    p.add_argument("--timeout", "-t", type=int, default=25, help="Max wait seconds for playback (default: 25)")
    p.add_argument("--stop-after", type=int, default=0, help="Stop after N seconds of playing (default: 0 = keep playing)")
    args = p.parse_args()

    home = get_storage_dir()

    if args.info:
        failed, _ = load_stored_cast(prefer_failed=True)
        last, _ = load_stored_cast(prefer_failed=False)
        print_cast_summary("LAST FAILED CAST", failed)
        print()
        print_cast_summary("LAST CAST ATTEMPT", last)
        sys.exit(0)

    # Determine cast payload
    stored_cast = None
    if args.retry_failed or args.last:
        stored_cast, st_type = load_stored_cast(prefer_failed=args.retry_failed)
        if not stored_cast:
            print(f"Error: No stored {st_type or 'cast'} found in {home}", file=sys.stderr)
            sys.exit(1)
        print_cast_summary(f"RETRYING {st_type.upper()} CAST", stored_cast)

    target_url = args.url or (stored_cast.get("url") if stored_cast else "")
    media_url = args.media or (stored_cast.get("media") if stored_cast else "")
    if not target_url and media_url:
        target_url = media_url

    if not target_url and not media_url and not (stored_cast and stored_cast.get("items")):
        print("Error: No URL provided. Specify a URL or use --retry / --last-failed to retry the previous cast.", file=sys.stderr)
        p.print_help(file=sys.stderr)
        sys.exit(1)

    # Verify daemon is running
    ping = daemon.api_call("/ping")
    if not ping.get("ok"):
        print("Error: Helper daemon is not running on 127.0.0.1:9988. Run 'scripts/daemon.py restart'", file=sys.stderr)
        sys.exit(1)

    # Resolve device IP
    device_ip = args.device or (stored_cast.get("device") if stored_cast else "")
    dev_name = (stored_cast.get("name") if stored_cast else "") or device_ip
    if not device_ip:
        dev = dlna_cmd.resolve_device()
        if not dev:
            print("Error: No casting device found. Specify with --device <IP>", file=sys.stderr)
            sys.exit(1)
        device_ip = dev.get("host")
        dev_name = dev.get("name") or device_ip

    cast_kind = args.kind or (stored_cast.get("kind") if stored_cast else "") or "dlna"
    cast_quality = args.quality or (stored_cast.get("quality") if stored_cast else "") or "best"
    cast_strategy = args.strategy or (stored_cast.get("strategy") if stored_cast else "")
    cast_title = (stored_cast.get("title") if stored_cast else "") or ""

    # Parse headers
    raw_headers = args.headers or (stored_cast.get("headers") if stored_cast else None)
    headers_val = ""
    if raw_headers:
        if isinstance(raw_headers, (dict, list)):
            headers_val = json.dumps(raw_headers)
        elif isinstance(raw_headers, str):
            if os.path.exists(raw_headers):
                with open(raw_headers, "r", encoding="utf-8") as f:
                    headers_val = f.read().strip()
            else:
                headers_val = raw_headers

    # Parse queue items
    raw_items = args.items or (stored_cast.get("items") if stored_cast else None)
    items_val = ""
    if raw_items:
        if isinstance(raw_items, list):
            items_val = json.dumps(raw_items)
        elif isinstance(raw_items, str):
            if os.path.exists(raw_items):
                with open(raw_items, "r", encoding="utf-8") as f:
                    items_val = f.read().strip()
            else:
                items_val = raw_items

    print(f"Casting to: {dev_name} ({device_ip}) [{cast_kind}]")
    print(f"Target URL: {target_url or media_url} (quality: {cast_quality})")
    if cast_strategy:
        print(f"Strategy  : {cast_strategy}")
    if items_val:
        try:
            parsed_items = json.loads(items_val)
            print(f"Queue     : {len(parsed_items)} items")
        except Exception:
            pass
    print("-" * 50)

    t0 = time.monotonic()
    post_data = {
        "url": target_url,
        "device": device_ip,
        "name": dev_name,
        "kind": cast_kind,
        "quality": cast_quality,
    }
    if media_url:
        post_data["media"] = media_url
    if cast_title:
        post_data["title"] = cast_title
    if cast_strategy:
        post_data["strategy"] = cast_strategy
    if headers_val:
        post_data["headers"] = headers_val
    if items_val:
        post_data["items"] = items_val
    queue_mode = args.mode or (stored_cast.get("queue_mode") if stored_cast else "")
    if queue_mode:
        post_data["mode"] = queue_mode
        if queue_mode == "append":
            post_data["append_mode"] = "1"

    cast_res = daemon.api_call("/cast", method="POST", data=post_data)

    if not cast_res.get("ok"):
        print(f"Cast failed: {cast_res.get('error', 'unknown error')}", file=sys.stderr)
        sys.exit(1)

    print(f"Request accepted. Waiting for {dev_name} to start playback...")

    started = False
    last_pos_str = ""
    for i in range(args.timeout):
        time.sleep(1)
        elapsed = time.monotonic() - t0

        st = "WAITING"
        pos_info = ""
        if cast_kind == "dlna":
            dev = dlna_cmd.resolve_device(device_ip)
            ctrl = dev.get("control_url") if dev else ""
            if ctrl:
                try:
                    info = dlna_cmd.soap_call(ctrl, "GetTransportInfo", "<InstanceID>0</InstanceID>")
                    m_st = re.search(r"<CurrentTransportState>(.*?)</CurrentTransportState>", info)
                    st = m_st.group(1) if m_st else "?"
                    
                    # Also try GetPositionInfo
                    pinfo = dlna_cmd.soap_call(ctrl, "GetPositionInfo", "<InstanceID>0</InstanceID>")
                    m_rel = re.search(r"<RelTime>(.*?)</RelTime>", pinfo)
                    m_dur = re.search(r"<TrackDuration>(.*?)</TrackDuration>", pinfo)
                    if m_rel and m_dur:
                        rel = m_rel.group(1)
                        dur = m_dur.group(1)
                        if rel != "00:00:00" or dur != "00:00:00":
                            pos_info = f" ({rel} / {dur})"
                except Exception:
                    st = "WAITING"
            else:
                st = "NO_CTRL"
        else:
            status = daemon.api_call("/status")
            st = "PLAYING" if status.get("ok") and status.get("url") else "WAITING"

        print(f"  t={elapsed:.1f}s: state={st}{pos_info}")
        if st in ("PLAYING", "TRANSITIONING"):
            started = True
            print("-" * 50)
            print(f"SUCCESS: Playback entered {st}{pos_info} in {elapsed:.1f}s!")
            break
        elif st in ("STOPPED", "ERROR"):
            # If it went to stopped after attempting to play
            if elapsed > 3:
                print(f"Playback entered {st} state unexpectedly.")
                break

    if not started:
        print("-" * 50)
        print(f"WARNING: Did not enter PLAYING within {args.timeout}s.")
        cast_log = os.path.join(home, "logs", "cast.log")
        if os.path.exists(cast_log):
            print("\nRecent entries from cast.log:")
            try:
                with open(cast_log, "r", encoding="utf-8", errors="replace") as f:
                    clines = f.readlines()
                for l in clines[-15:]:
                    sys.stdout.write("  " + l)
            except Exception:
                pass
        sys.exit(1)

    if args.stop_after > 0:
        print(f"Playing for {args.stop_after} seconds...")
        time.sleep(args.stop_after)
        daemon.cmd_stop(None)
        print("Test cast completed and stopped.")

if __name__ == "__main__":
    main()
