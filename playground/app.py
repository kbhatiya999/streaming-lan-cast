"""FastAPI REST API for casting playground (localhost:7870).

Provides REST endpoints for automated Bruno runs, curls, and AI agent testing:
- /api/devices: LAN device discovery
- /api/devices/{ip}/caps: device capabilities & overrides
- /api/probe: media URL inspection
- /api/plan: strategy selection & params
- /api/runs: run execution & tracking
- /api/runs/{id}/wait: blocking outcome evaluation (>=10s advance)
- /api/runs/{id}/stop: graceful run cancellation
- /api/runs/{id}/events: live event stream
- /api/runs/{id}/log: log tail
"""

import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional

# Ensure repo root is on sys.path
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from fastapi import FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from playground import core

app = FastAPI(
    title="Streaming LAN Cast Playground",
    description="Isolated experimentation environment for LAN casting and receiver testing",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:7870", "http://localhost:7870"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

logger = logging.getLogger("playground.app")


# ---------------------------------------------------------------------------
# Request & Response Models
# ---------------------------------------------------------------------------

class ProbeRequest(BaseModel):
    url: Optional[str] = None
    urls: Optional[List[str]] = None
    headers: Dict[str, str] = Field(default_factory=dict)


class PlanRequest(BaseModel):
    url: Optional[str] = None
    urls: Optional[List[str]] = None
    ip: Optional[str] = None
    overrides: Dict[str, Any] = Field(default_factory=dict)
    pin: Optional[str] = None
    headers: Dict[str, str] = Field(default_factory=dict)


class RunSpecModel(BaseModel):
    url: str
    headers: Dict[str, str] = Field(default_factory=dict)
    device: Optional[str] = None
    strategy: str = "auto"
    params: Dict[str, Any] = Field(default_factory=dict)
    quality: str = "best"
    caps_overrides: Dict[str, Any] = Field(default_factory=dict)
    start_at: float = -1.0
    experiment: Optional[str] = None
    raw_cast_load: Optional[Dict[str, Any]] = None
    raw_dlna: Optional[Dict[str, Any]] = None
    label: str = ""
    force: bool = False


class WaitRequest(BaseModel):
    until: str = "playing"
    min_advance: float = 10.0
    timeout: float = 90.0


class CurlImportRequest(BaseModel):
    curl: str


# ---------------------------------------------------------------------------
# REST Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/devices")
def get_devices(refresh: bool = Query(False)):
    """List discovered DLNA and Cast devices on LAN."""
    devs = core.devices(refresh=refresh)
    return {"ok": True, "devices": devs}


@app.get("/api/devices/{ip}/caps")
def get_caps(ip: str, overrides: Optional[str] = Query(None)):
    """Get effective capabilities for device, with optional JSON-encoded overrides."""
    ov_dict = {}
    if overrides:
        try:
            ov_dict = json.loads(overrides)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid JSON in overrides parameter")
    return {"ok": True, **core.caps(ip, overrides=ov_dict)}


@app.post("/api/probe")
def post_probe(req: ProbeRequest):
    """Inspect media URLs and return Source metadata."""
    target = req.urls or req.url
    if not target:
        raise HTTPException(status_code=400, detail="Must provide 'url' or 'urls'")
    data = core.probe(target, headers=req.headers)
    return {"ok": True, "source": data}


@app.post("/api/plan")
def post_plan(req: PlanRequest):
    """Plan strategies for given source and target device."""
    target = req.urls or req.url
    if not target:
        raise HTTPException(status_code=400, detail="Must provide 'url' or 'urls'")
    plans = core.plan(target, ip=req.ip, overrides=req.overrides, pin=req.pin, headers=req.headers)
    return {"ok": True, "strategies": plans}


@app.post("/api/import/curl")
def post_import_curl(req: CurlImportRequest):
    """Import browser 'Copy as cURL' command string into url and headers.

    Response goes directly to caller and is never logged.
    """
    from .curl_import import parse_curl
    res = parse_curl(req.curl)
    return res


@app.post("/api/runs")
def create_run(spec: RunSpecModel):
    """Spawn a new isolated cast or headless run."""
    try:
        run_id = core.start_run(spec.model_dump())
        return {"ok": True, "id": run_id, "state": "starting"}
    except core.DeviceBusyError as e:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"ok": False, "error": "device busy", "detail": str(e)},
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/runs")
def list_runs(device: Optional[str] = Query(None), limit: int = Query(200)):
    """List historical runs from runs.jsonl."""
    return {"ok": True, "runs": core.runs(device=device, limit=limit)}


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    """Get metadata, state, and telemetry for a specific run."""
    data = core.run(run_id)
    if not data:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
    return {"ok": True, "run": data}


@app.post("/api/runs/{run_id}/wait")
def wait_run(run_id: str, req: WaitRequest):
    """Server-side blocking wait for run to achieve target outcome."""
    if not core.run(run_id):
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
    res = core.wait(
        run_id,
        until=req.until,
        min_advance=req.min_advance,
        timeout=req.timeout,
    )
    return {"ok": True, **res}


@app.post("/api/runs/{run_id}/stop")
def stop_run(run_id: str):
    """Stop active run process and clean up hardware transport."""
    if not core.run(run_id):
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
    res = core.stop(run_id)
    return {"ok": True, "run": res}


@app.get("/api/runs/{run_id}/events")
def get_events(run_id: str, since: Optional[int] = Query(None)):
    """Retrieve raw event stream from events.jsonl."""
    run_info = core.run(run_id)
    if not run_info:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

    events_path = run_info["paths"]["events"]
    events = []
    if os.path.exists(events_path):
        with open(events_path, "r", encoding="utf-8") as f:
            for idx, line in enumerate(f):
                line = line.strip()
                if not line:
                    continue
                if since is not None and idx < since:
                    continue
                try:
                    ev = json.loads(line)
                    ev["_idx"] = idx
                    events.append(ev)
                except ValueError:
                    pass
    return {"ok": True, "events": events}


@app.get("/api/runs/{run_id}/log")
def get_log(run_id: str, tail: int = Query(200)):
    """Retrieve log output lines for run."""
    run_info = core.run(run_id)
    if not run_info:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

    log_path = run_info["paths"]["log"]
    lines = []
    if os.path.exists(log_path):
        with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
            lines = [line.rstrip() for line in lf]
            lines = lines[-tail:]
    return {"ok": True, "lines": lines}


def main():
    import uvicorn
    uvicorn.run("playground.app:app", host="127.0.0.1", port=7870, reload=False)


if __name__ == "__main__":
    main()
