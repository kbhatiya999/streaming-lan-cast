#!/usr/bin/env python3
"""
Developer CLI to control DLNA/UPnP renderers directly via AVTransport SOAP actions.
Quickly tests play, pause, stop, seek, and inspects transport state in 1 line.
"""
import sys, os, time, re, json, urllib.request, argparse

def get_devices():
    token_file = os.path.expanduser("~/.streaming-lan-cast/token")
    token = ""
    if os.path.exists(token_file):
        with open(token_file, "r") as f:
            token = f.read().strip()
    headers = {"X-LanCast-Token": token} if token else {}
    try:
        req = urllib.request.Request("http://127.0.0.1:9988/devices", headers=headers)
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode("utf-8"))
            return data.get("devices", [])
    except Exception:
        return []

def resolve_device(target_ip=None):
    devs = get_devices()
    dlna_devs = [d for d in devs if d.get("kind") == "dlna"]
    if target_ip:
        matched = [d for d in dlna_devs if d.get("host") == target_ip]
        if matched:
            return matched[0]
        # Return fallback control url on target_ip
        return {"host": target_ip, "name": target_ip, "control_url": ""}
    
    if dlna_devs:
        return dlna_devs[0]
    return None

def soap_call(control_url, action, body=""):
    payload = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
        f'{body}'
        f'</u:{action}></s:Body></s:Envelope>'
    )
    req = urllib.request.Request(
        control_url,
        data=payload.encode("utf-8"),
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"urn:schemas-upnp-org:service:AVTransport:1#{action}"'
        }
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.read().decode("utf-8")

def format_time(target):
    if ":" in str(target):
        parts = target.split(":")
        if len(parts) == 2:
            return f"00:{int(parts[0]):02d}:{int(parts[1]):02d}"
        elif len(parts) == 3:
            return f"{int(parts[0]):02d}:{int(parts[1]):02d}:{int(parts[2]):02d}"
    try:
        secs = int(float(target))
        h = secs // 3600
        m = (secs % 3600) // 60
        s = secs % 60
        return f"{h:02d}:{m:02d}:{s:02d}"
    except Exception:
        return target

def main():
    p = argparse.ArgumentParser(description="Direct DLNA/UPnP renderer AVTransport control")
    p.add_argument("--device", "-d", help="Device IP (auto-detects if omitted)")
    sub = p.add_subparsers(dest="cmd", required=True)
    
    sub.add_parser("status", help="Query transport state, current track, and position")
    sub.add_parser("play", help="Send Play action")
    sub.add_parser("pause", help="Send Pause action")
    sub.add_parser("stop", help="Send Stop action")
    
    sk = sub.add_parser("seek", help="Seek to time offset")
    sk.add_argument("target", help="Seek position (e.g., 00:01:30 or seconds: 90)")
    
    args = p.parse_args()
    dev = resolve_device(args.device)
    if not dev:
        print("Error: No DLNA device found on network. Ensure renderer (e.g. 4XVR) is running.", file=sys.stderr)
        sys.exit(1)
        
    ctrl = dev.get("control_url")
    if not ctrl:
        # Try finding control URL from helper's discovery cache or common paths
        host = dev.get("host")
        ctrl = f"http://{host}:37811/upnp/dev/c3e2d02d-a296-35b3-ba69-2806859551f0/svc/upnp-org/AVTransport/action"
    
    dev_name = dev.get("name") or dev.get("host")
    print(f"Device: {dev_name} ({dev.get('host')})")
    
    try:
        if args.cmd == "status":
            info = soap_call(ctrl, "GetTransportInfo", "<InstanceID>0</InstanceID>")
            m_st = re.search(r"<CurrentTransportState>(.*?)</CurrentTransportState>", info)
            state = m_st.group(1) if m_st else "UNKNOWN"
            
            pos = soap_call(ctrl, "GetPositionInfo", "<InstanceID>0</InstanceID>")
            m_uri = re.search(r"<TrackURI>(.*?)</TrackURI>", pos)
            m_rel = re.search(r"<RelTime>(.*?)</RelTime>", pos)
            m_dur = re.search(r"<TrackDuration>(.*?)</TrackDuration>", pos)
            
            print(f"State:    {state}")
            print(f"URI:      {m_uri.group(1) if m_uri else 'None'}")
            print(f"Position: {m_rel.group(1) if m_rel else '00:00:00'} / {m_dur.group(1) if m_dur else '00:00:00'}")
            
        elif args.cmd == "play":
            soap_call(ctrl, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
            print("Action: Play sent.")
            
        elif args.cmd == "pause":
            soap_call(ctrl, "Pause", "<InstanceID>0</InstanceID>")
            print("Action: Pause sent.")
            
        elif args.cmd == "stop":
            soap_call(ctrl, "Stop", "<InstanceID>0</InstanceID>")
            print("Action: Stop sent.")
            
        elif args.cmd == "seek":
            target_time = format_time(args.target)
            soap_call(ctrl, "Seek", f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{target_time}</Target>")
            print(f"Action: Seek to {target_time} sent.")
            
    except Exception as e:
        print(f"SOAP Action Error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
