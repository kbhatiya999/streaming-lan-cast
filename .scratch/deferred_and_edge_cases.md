# Deferred Concerns & Edge Cases Plan

This document details the architectural concerns and edge cases that have been intentionally deferred from Part 1. These items are well-understood, have defined solutions, but are not active blockers for everyday single-device streaming.

---

## 1. VPN & Multi-NIC Subnet Ambiguity (`lan_ip`)

### Background & Risk
To determine which local IP address to expose to the television for fetching media streams (e.g. `http://{lan_ip}:8088/live.m3u8`), `lan_ip(target_ip)` currently creates a dummy UDP socket towards the target device IP:

```python
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.connect((target_ip, 80))
ip = s.getsockname()[0]
```

### Edge Case Trigger Condition
* If a full-tunnel VPN (WireGuard, OpenVPN, Tailscale, corporate VPN) is active on the host machine, the default OS routing table routes all UDP traffic through the virtual tunnel adapter.
* `s.getsockname()[0]` returns the VPN interface IP (e.g. `100.64.x.x` or `10.8.x.x`).
* The local television on your physical home Wi-Fi (`192.168.50.x`) cannot route packets to the VPN tunnel IP.
* **Symptom**: The TV displays a black loading screen or times out trying to connect to the local media server.

### Deferred Implementation Specification
When addressing this edge case, enhance `lan_ip()` with RFC 1918 subnet sanity checks and explicit overrides:

```python
import ipaddress
import socket
import os

def lan_ip(target_ip: str) -> str:
    # 1. Manual override takes highest priority
    override = os.environ.get("SLC_BIND_IP", "").strip()
    if override:
        return override

    # 2. Standard UDP route probe
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target_ip, 80))
            cand = s.getsockname()[0]
    except Exception:
        cand = "127.0.0.1"

    # 3. Subnet Sanity Check: If target is private, cand must also be private
    try:
        t_net = ipaddress.ip_network(f"{target_ip}/24", strict=False)
        c_ip = ipaddress.ip_address(cand)
        if c_ip in t_net:
            return cand  # Direct match on the same /24 subnet
    except ValueError:
        pass

    # 4. Fallback to enumerating local network interfaces via getaddrinfo
    ...
```

---

## 2. File-Based State vs. In-Memory IPC (`cast.pid`, `cast-error.json`)

### Background & Risk
The control daemon (`PID A`) and the detached child cast worker (`PID B`) currently coordinate state by polling files in `~/.streaming-lan-cast/`:
* `cast.pid`: Records the active child worker PID.
* `cast-error.json`: Written by child on fatal errors (e.g. 403, 410 expired URLs).
* `cast-seek.json` / `cast-nolive`: Handshakes for live window positions.

### Edge Case Trigger Condition
* If a child worker process is forcefully killed (`SIGKILL` or power loss), stale files can remain on disk.
* The control daemon polls the disk every 0.3s–1.0s to detect child state changes, causing continuous disk reads on SSDs.

### Deferred Implementation Specification
Migrate from filesystem polling to loopback IPC:
1. The child cast process exposes a local ephemeral endpoint or UNIX domain socket (`~/.streaming-lan-cast/ipc.sock`).
2. Alternatively, child process exit states and telemetry are streamed directly through a lightweight localhost status endpoint (`http://127.0.0.1:{cast_port}/status`).
3. Eliminates disk polling loops and race conditions on abnormal terminations.

---

## 3. Single-Cast Limitation vs. Multi-Device Simultaneous Casting

### Background & Risk
Currently, `kill_previous_proxy()` and the global `cast.pid` assume a strict **single-session model**:
* Only one cast can be active across the machine at any given time.
* If a user casts a stream to TV A in the living room, and someone casts another stream to an Oculus Quest in the bedroom, the living room cast is instantly killed.

### Edge Case Trigger Condition
* User attempts to stream different media to multiple receivers simultaneously from the same host.

### Deferred Implementation Specification
Migrate from singleton PID to session-scoped state:
1. Each active cast is assigned a unique `session_id` (e.g. `uuid4()`).
2. Child processes are recorded in a session map:
   `~/.streaming-lan-cast/sessions/{session_id}.json`
3. Port allocation is dynamic (each session claims its own media port `8088`, `8089`, etc.).
4. The Chrome Extension popup lists active sessions per target device, allowing independent Play, Pause, and Stop actions per screen.
