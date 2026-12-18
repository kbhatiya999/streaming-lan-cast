"""Unbounded live-stream delivery for browser preview (loopback HLS proxy -> ffmpeg empty_moov)."""

import logging
import os
import re
import select
import subprocess
import threading
from typing import Any, Dict, List, Optional

from ..config import NO_WINDOW
from ..core.pacer import NullPacer
from ..core.session import DeviceCaps
from ..servers.base import bind_server_with_fallback
from ..servers.fetch import start_fetch_bridge
from ..servers.hls_proxy import make_hls_proxy
from ..utils import _ffmpeg_bin, log


def send_live_preview(handler: Any, session: Any) -> bool:
    """Stream an unbounded live source as chunked fMP4 (X-Slc-Live: 1, no VOD duration)."""
    ff = _ffmpeg_bin()
    if not ff:
        handler._send_stream_error(502, "ffmpeg is required for live browser preview", reason="ffmpeg_required")
        return False

    if handler.command == "HEAD":
        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp4")
        handler.send_header("Accept-Ranges", "none")
        handler.send_header("X-Slc-Live", "1")
        if session.yt_state:
            handler.send_header("X-Slc-Yt-State", session.yt_state)
        handler._send_stream_cors()
        handler.end_headers()
        return True

    proxy_httpd = None
    bridge_close = None
    live_url = session.live_url
    headers = dict(session.headers or {})
    is_hls = bool(session.live_is_hls)

    try:
        if is_hls:
            preview_caps = DeviceCaps(model="Chrome Preview", transport="cast", can_hls=True, hls_fmp4=True, vcodecs={"avc", "av1"})
            proxy_handler = make_hls_proxy(
                live_url,
                headers,
                tv="127.0.0.1",
                quality=session.quality or "best",
                caps=preview_caps,
                pacer=NullPacer(),
            )
            proxy_httpd, proxy_port = bind_server_with_fallback("127.0.0.1", 0, proxy_handler)
            threading.Thread(target=proxy_httpd.serve_forever, daemon=True).start()
            in_url = f"http://127.0.0.1:{proxy_port}/live.m3u8"
            if session.low_latency:
                in_url += "?ll=1"
        else:
            if live_url.startswith(("http://", "https://")) and not live_url.startswith(("http://127.0.0.1", "http://localhost")):
                try:
                    bmap, bridge_close = start_fetch_bridge({"/live": live_url}, default_headers=headers)
                    in_url = bmap.get("/live", live_url)
                except Exception:
                    in_url = live_url
            else:
                in_url = live_url

        def _build_cmd(audio_codec: str, use_adt: bool) -> List[str]:
            cmd = [ff, "-nostdin", "-loglevel", "error", "-i", in_url, "-c:v", "copy", "-c:a", audio_codec]
            if use_adt:
                cmd.extend(["-bsf:a", "aac_adtstoasc"])
            cmd.extend(["-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1"])
            return cmd

        attempts = [("copy", True), ("copy", False), ("aac", False)]
        last_err = ""
        for audio_codec, use_adt in attempts:
            proc = None
            stderr_lines: List[str] = []
            try:
                proc = subprocess.Popen(
                    _build_cmd(audio_codec, use_adt),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=NO_WINDOW,
                )
                if proc.stderr:
                    def _drain_err(pipe=proc.stderr, sink=stderr_lines):
                        try:
                            for raw_ln in pipe:
                                txt = raw_ln.decode("utf-8", "replace").strip()
                                if txt:
                                    sink.append(txt[:240])
                                    if len(sink) > 12:
                                        del sink[0]
                        except Exception:
                            pass
                    threading.Thread(target=_drain_err, daemon=True).start()

                out_fd = -1
                if proc.stdout:
                    try:
                        out_fd = proc.stdout.fileno()
                    except Exception:
                        out_fd = -1
                first_chunk = b""
                if out_fd >= 0:
                    ready, _, _ = select.select([out_fd], [], [], 15.0)
                    if ready:
                        first_chunk = os.read(out_fd, 65536)
                elif proc.stdout:
                    first_chunk = proc.stdout.read(8192)

                if not first_chunk:
                    if stderr_lines:
                        last_err = stderr_lines[-1]
                        log(f"preview: live remux failed ({audio_codec}): {' | '.join(stderr_lines[-3:])}", logging.DEBUG)
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=2)
                    continue

                handler.send_response(200)
                handler.send_header("Content-Type", "video/mp4")
                handler.send_header("Accept-Ranges", "none")
                handler.send_header("X-Slc-Live", "1")
                if session.yt_state:
                    handler.send_header("X-Slc-Yt-State", session.yt_state)
                handler._send_stream_cors()
                handler.end_headers()
                handler.wfile.write(first_chunk)
                while True:
                    chunk = os.read(out_fd, 65536) if out_fd >= 0 else (proc.stdout.read(65536) if proc.stdout else b"")
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                return True
            except (BrokenPipeError, ConnectionResetError):
                return True
            except Exception as exc:
                last_err = str(exc)
                log(f"preview: live remux error: {exc}", logging.DEBUG)
            finally:
                if proc is not None:
                    try:
                        if proc.poll() is None:
                            proc.terminate()
                            proc.wait(timeout=2)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass

        handler._send_stream_error(502, last_err or "Failed to stream live preview", reason="remux_failed")
        return False
    finally:
        if bridge_close is not None:
            try:
                bridge_close()
            except Exception:
                pass
        if proxy_httpd is not None:
            try:
                proxy_httpd.shutdown()
            except Exception:
                pass
            try:
                proxy_httpd.server_close()
            except Exception:
                pass
