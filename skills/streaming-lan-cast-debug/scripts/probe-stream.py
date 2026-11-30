#!/usr/bin/env python3
"""
Developer CLI to probe stream URLs using the helper's internal classification logic.
Tests YouTube DASH formats, HLS ladders, and direct media files in seconds without starting a cast.
"""
import sys, os, time, json, argparse

# Ensure helper module can be imported
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, "..", ".."))
HELPER_DIR = os.path.join(PROJECT_ROOT, "helper")
sys.path.insert(0, HELPER_DIR)
sys.path.insert(0, os.path.expanduser("~/.local/share/streaming-lan-cast"))

try:
    helper = __import__("streaming-lan-cast-helper")
except ImportError as e:
    # Try with venv
    venv_py = os.path.expanduser("~/.local/share/streaming-lan-cast/venv/bin/python")
    if os.path.exists(venv_py) and sys.executable != venv_py:
        os.execv(venv_py, [venv_py] + sys.argv)
    print(f"Error importing helper: {e}", file=sys.stderr)
    sys.exit(1)

def main():
    p = argparse.ArgumentParser(description="Probe and classify streaming URLs")
    p.add_argument("url", help="Media URL or page URL to probe")
    p.add_argument("--max-h", type=int, default=1080, help="Max height for YouTube VOD (default 1080)")
    p.add_argument("--codecs", default="avc", choices=["avc", "any"], help="Codecs filter for remux compatibility")
    args = p.parse_args()

    url = args.url.strip()
    print(f"Target URL: {url}\n" + "-" * 50)

    # 1. YouTube Check
    if any(h in url for h in ("youtube.com", "youtu.be")):
        print("Source Type: YouTube")
        t0 = time.monotonic()
        yt = helper._resolve_youtube(url, max_h=args.max_h, codecs=args.codecs)
        elapsed = time.monotonic() - t0
        
        if not yt:
            print(f"yt-dlp resolve failed (took {elapsed:.2f}s).")
            sys.exit(1)
            
        kind = yt.get("kind")
        print(f"Classification: YouTube {kind.upper()} (resolved in {elapsed:.2f}s)")
        
        if kind == "vod":
            v = yt.get("v") or {}
            a = yt.get("a") or {}
            dur = float(yt.get("duration") or 0)
            mins = int(dur // 60)
            secs = int(dur % 60)
            
            print(f"Duration:       {mins}m {secs}s ({dur:.0f}s)")
            print(f"Video Format:   itag {v.get('format_id')} - {v.get('height')}p ({v.get('vcodec')})")
            print(f"Audio Format:   itag {a.get('format_id')} - {a.get('acodec')} @ {a.get('tbr', '?')}kbps")
            print(f"DLNA Pipeline:  FFmpeg HLS event remux (video: copy, audio: aac) -> /index.m3u8")
            print(f"Cast Pipeline:  Direct DASH manifest or HLS remux")
            
            # Fetch quality ladder from metadata
            meta = helper._youtube_meta(url)
            if meta:
                print(f"Title:          {meta.get('title')}")
                print(f"Channel:        {meta.get('author')}")
                print(f"Qualities:      {', '.join(meta.get('qualities', []))}")
        else:
            print("DLNA Pipeline:  Streamlink live pipe (MPEG-TS) -> /live.ts")
            print("Cast Pipeline:  Streamlink low-latency HLS")
        return

    # 2. General / Direct URL classification
    t0 = time.monotonic()
    kind, is_vod, ctnr, ll = helper._classify_source(url, {})
    elapsed = time.monotonic() - t0
    
    print(f"Classification: {kind.upper()} ({'VOD' if is_vod else 'LIVE'}) (probed in {elapsed:.2f}s)")
    print(f"Container:      {ctnr}")
    print(f"Low-Latency:    {ll}")
    
    if kind == "file":
        print(f"DLNA Pipeline:  Direct sliced file HTTP proxy with byte ranges (206) -> /video.{ctnr}")
    elif is_vod:
        print(f"DLNA Pipeline:  VodSpool on-demand pull or HLS proxy")
    else:
        print(f"DLNA Pipeline:  Live chunked stream (Streamlink) -> /live.ts")

if __name__ == "__main__":
    main()
