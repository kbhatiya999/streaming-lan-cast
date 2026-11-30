# macOS launchd Plist Primer for Streaming LAN Cast

This guide explains how `launchd` manages the Streaming LAN Cast background helper daemon on macOS, the architecture of the LaunchAgent property list (`.plist`), critical resource limits (such as file descriptor limits), lifecycle controls, and debugging practices.

---

## 1. Overview & Location

On macOS, background user daemons are managed by `launchd` through **LaunchAgents**. 

- **Plist File Location**: `~/Library/LaunchAgents/com.fabriziosantidev.streaming-lan-cast.plist`
- **Job Label**: `com.fabriziosantidev.streaming-lan-cast`
- **Scope**: User session domain (`gui/<UID>`, typically `gui/501`). It runs with the user's permissions, has access to the user's network interfaces, VPN routing tables, local proxy ports, and token directories (`~/.streaming-lan-cast/`).

---

## 2. Plist Structure & Keys

A standard configuration looks like:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.fabriziosantidev.streaming-lan-cast</string>

  <key>ProgramArguments</key>
  <array>
    <string>/Users/myuser/.local/share/streaming-lan-cast/venv/bin/python</string>
    <string>/Users/myuser/.local/share/streaming-lan-cast/streaming-lan-cast-helper.py</string>
    <string>--serve</string>
  </array>

  <key>RunAtLoad</key>
  <true/>

  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>

  <!-- Crucial for preventing EMFILE (Too many open files) -->
  <key>SoftResourceLimits</key>
  <dict>
    <key>NumberOfFiles</key>
    <integer>10240</integer>
  </dict>

  <key>StandardOutPath</key>
  <string>/Users/myuser/.streaming-lan-cast/logs/launchd.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/myuser/.streaming-lan-cast/logs/launchd.stderr.log</string>
</dict>
</plist>
```

### Key Reference

| Key | Type | Description |
|---|---|---|
| `Label` | string | Unique reverse-DNS identifier for the job in `launchd`. |
| `ProgramArguments` | array | The executable and arguments to run. Must specify the full path to the virtualenv Python binary and helper script. |
| `RunAtLoad` | boolean | Set to `true` so the helper automatically launches when the user logs in. |
| `KeepAlive` | dict / bool | `<dict><key>SuccessfulExit</key><false/></dict>` keeps the process running automatically if it crashes or is killed with an error (`exit != 0`), but permits intentional, clean shutdowns. |
| `SoftResourceLimits` | dict | Overrides default system limits for the spawned process tree. |
| `StandardOutPath` / `StandardErrorPath` | string | File paths for standard output and standard error redirection (useful for catching early interpreter startup errors before application loggers attach). |

---

## 3. The File Descriptor Limit Trap (`EMFILE`)

### The Problem
By default, macOS `launchd` starts LaunchAgents with a very restrictive soft file descriptor limit of **256** (`ulimit -n 256`), even though the OS hard limit is often unlimited or `1048576`.

Streaming LAN Cast is an asynchronous network daemon that concurrently handles:
1. Periodic SSDP (UPnP/DLNA) discovery probes across all active LAN interfaces.
2. Google Cast mDNS (`zeroconf`) queries and service browsing.
3. Local HTTP control server requests from the browser extension (`127.0.0.1:9988`).
4. On-demand HLS proxying, TS remuxing, segment downloads, and socket connections to TVs/headsets.

If transient network shifts or sleep/wake cycles delay mDNS cleanup, lingering sockets can accumulate. Once open descriptors reach **256**, new socket calls immediately fail with:
```text
OSError: [Errno 24] Too many open files
```
When this happens, SSDP multicast and mDNS discovery fail, and `/devices` returns empty lists (`[]`).

### The Defense
1. **In the Plist**: Configure `SoftResourceLimits`:
   ```xml
   <key>SoftResourceLimits</key>
   <dict>
     <key>NumberOfFiles</key>
     <integer>10240</integer>
   </dict>
   ```
2. **In Python Code (`core/lifecycle.py`)**: During daemon pre-flight bootstrap, programmatic adjustment is performed:
   ```python
   import resource
   soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
   target = min(hard, 10240) if hard > 0 else 10240
   if soft < target:
       resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
   ```

---

## 4. Management & Troubleshooting Commands

### Modern `launchctl` CLI (macOS 11+)

Modern macOS uses domain-targeted subcommands (`gui/<UID>`):

```bash
# Get your numeric User ID (usually 501)
UID=$(id -u)

# 1. Check if the LaunchAgent is registered and inspect status
launchctl list | grep streaming-lan-cast
launchctl print gui/$UID/com.fabriziosantidev.streaming-lan-cast

# 2. Restart the daemon cleanly (kills current instance, launchd restarts it)
launchctl kickstart -k gui/$UID/com.fabriziosantidev.streaming-lan-cast

# 3. Load / Enable the job
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.fabriziosantidev.streaming-lan-cast.plist

# 4. Unload / Disable the job
launchctl bootout gui/$UID/com.fabriziosantidev.streaming-lan-cast
```

### Inspecting Process Open Descriptors

To verify that the daemon is not leaking sockets:

```bash
# Find daemon PID
PID=$(lsof -ti :9988)

# Count open file descriptors (should normally be between 20 and 45 when idle)
lsof -p $PID | wc -l

# Check for leaked UDP sockets
lsof -p $PID | grep -E "UDP|mdns"
```

---

## 5. Permissions & macOS Security Traps

1. **Local Network Privacy (macOS 15 Sequoia / Sonoma)**:
   - When Python first binds to multicast addresses (SSDP `239.255.255.250:1900` or mDNS `224.0.0.251:5353`), macOS displays a permission prompt: *"Python would like to find devices on local networks"*.
   - If denied, or if a Python binary update changes the signature, discovery fails silently.
   - Verify in **System Settings > Privacy & Security > Local Network**, ensuring Python is allowed.
2. **Virtualenv Symlinks & Python Upgrades**:
   - If Homebrew or `mise` upgrades the underlying Python installation, the virtualenv interpreter symlink (`~/.local/share/streaming-lan-cast/venv/bin/python`) may break.
   - Running the installer script (`curl .../install.sh | bash`) re-creates the virtualenv and updates the LaunchAgent plist seamlessly.
