"""FastAPI Health Endpoint for AgroScan Server Stack (3.1.5.1, TC-S1-FC01-07).

Checks PostgreSQL 17/18, MinIO S3 object storage, and the local Qwen-VL bridge
without ever returning credentials or secrets in responses.

Run locally or inside Docker Compose:
    uvicorn server.health_api:app --host 0.0.0.0 --port 8001
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import time
from typing import Any
import urllib.error
import urllib.request

from fastapi import FastAPI
from fastapi.responses import JSONResponse

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agroscan.services.database import get_connection, resolve_db_config  # noqa: E402
from agroscan.services.evidence_service import resolve_storage_backend  # noqa: E402
from agroscan.services.minio_storage_service import (  # noqa: E402
    MinioEvidenceClient,
    resolve_minio_config,
)

app = FastAPI(title="AgroScan Infrastructure Health API", version="1.0.0")


def _probe_postgresql(timeout_s: float = 2.0) -> dict[str, Any]:
    started = time.perf_counter()
    cfg = None
    try:
        cfg = replace(resolve_db_config(), connect_timeout_s=max(1, int(timeout_s)))
        with get_connection(cfg) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            conn.rollback()
        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        return {
            "status": "ok",
            "host": cfg.host,
            "port": cfg.port,
            "database": cfg.dbname,
            "latency_ms": latency_ms,
        }
    except Exception as exc:  # noqa: BLE001
        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        detail = str(exc)
        if cfg is not None and cfg.password:
            detail = detail.replace(cfg.password, "[REDACTED]")
        return {
            "status": "error",
            "latency_ms": latency_ms,
            "detail": detail,
        }


def _probe_minio(timeout_s: float = 2.0) -> dict[str, Any]:
    try:
        cfg = resolve_minio_config()
        client = MinioEvidenceClient(cfg)
        ok, latency_ms, message = client.probe(timeout_s=timeout_s)
        return {
            "status": "ok" if ok else "error",
            "endpoint": cfg.endpoint,
            "bucket": cfg.bucket,
            "secure": cfg.secure,
            "latency_ms": latency_ms,
            "detail": message,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "latency_ms": 0,
            "detail": str(exc),
        }


def _probe_vlm_bridge(timeout_s: float = 1.5) -> dict[str, Any]:
    vlm_url = os.environ.get("AGROSCAN_VLM_URL", "http://127.0.0.1:8000").strip().rstrip("/")
    health_url = f"{vlm_url}/health"
    started = time.perf_counter()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(health_url, method="GET")
        with opener.open(req, timeout=timeout_s) as resp:
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            return {
                "status": "ok" if resp.status < 400 else "error",
                "url": health_url,
                "http_status": resp.status,
                "latency_ms": latency_ms,
            }
    except Exception as exc:  # noqa: BLE001
        latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        return {
            "status": "offline",
            "url": health_url,
            "latency_ms": latency_ms,
            "detail": str(exc),
        }


def collect_health_status(*, include_vlm: bool = True) -> tuple[int, dict[str, Any]]:
    """Collect PostgreSQL, MinIO, and optional VLM health status without secrets."""
    backend = resolve_storage_backend()
    pg_res = _probe_postgresql()
    minio_res = _probe_minio() if backend == "minio" or os.environ.get("AGROSCAN_MINIO_ENDPOINT") else {
        "status": "disabled",
        "detail": "Configured backend is local_smb",
    }
    services: dict[str, Any] = {
        "postgresql": pg_res,
        "minio": minio_res,
    }
    if include_vlm:
        services["vlm_bridge"] = _probe_vlm_bridge()

    required_ok = pg_res.get("status") == "ok" and (
        backend != "minio" or minio_res.get("status") == "ok"
    )
    payload = {
        "status": "ok" if required_ok else "degraded",
        "service": "AgroScan Health API",
        "storage_backend": backend,
        "services": services,
        "checked_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    return (200 if required_ok else 503), payload


@app.get("/health")
@app.get("/api/v1/health")
def health() -> JSONResponse:
    """Return infrastructure readiness for PostgreSQL, MinIO, and VLM bridge."""
    code, payload = collect_health_status(include_vlm=True)
    return JSONResponse(status_code=code, content=payload)
