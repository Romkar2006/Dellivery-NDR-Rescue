"""FastAPI application entrypoint for Dellivery NDR Rescue."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from backend.api import chat_routes, eval_hooks, ops_routes
from backend.api.workflow import BASE_URL, reconcile, tenant_scope
from backend.tms.client import TMSClient, TMSClientError
from backend.db.database import get_connection, init_db
from backend.db.repository import NDRRepository

load_dotenv()


def create_app(db_path: str | None = None) -> FastAPI:
    conn = get_connection(db_path)
    init_db(conn)
    repo = NDRRepository(conn)

    def _get_repo() -> NDRRepository:
        return repo

    worker_health = {}

    async def run_worker(name, task, interval):
        while True:
            try:
                await task()
                worker_health[name] = "ok"
            except Exception as exc:
                worker_health[name] = "degraded"
                logging.warning("Worker %s failed (%s)", name, type(exc).__name__)
            await asyncio.sleep(interval)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        tasks = []
        key = os.getenv("TMS_API_KEY", "").strip()
        if key:
            interval = max(15, int(os.getenv("POLL_INTERVAL_SECONDS", "60")))
            timeout = max(1, int(os.getenv("NO_REPLY_TIMEOUT_MINUTES", "15")))
            scope = tenant_scope(key, "tms")
            tms = TMSClient(os.getenv("TMS_BASE_URL", BASE_URL), key)

            async def recover():
                await reconcile(repo, scope, tms)
                for conv in repo.awaiting_delivery(scope):
                    try:
                        shipment = await tms.get_shipment(conv["awb"])
                    except TMSClientError:
                        continue
                    if shipment.get("awb") == conv["awb"]:
                        repo.record_delivery(conv, shipment.get("status"))
                    with repo.conn:
                        repo.conn.execute("UPDATE conversations SET last_checked=datetime('now') WHERE id=?",
                                          (conv["id"],))

            tasks = [
                asyncio.create_task(run_worker("reconciliation", recover, interval)),
                asyncio.create_task(run_worker("poll", lambda: ops_routes.sync_ndrs(limit=200, repo=repo), interval)),
                asyncio.create_task(run_worker("reminders", lambda: ops_routes.sweep_no_reply_timeouts(repo, timeout), interval)),
            ]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            conn.close()

    app = FastAPI(title="Dellivery NDR Rescue", version="1.0.0", lifespan=lifespan)
    raw_origins = os.getenv("CORS_ALLOW_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    allow_origins = [o.strip() for o in raw_origins.split(",") if o.strip()] or ["http://localhost:8000"]
    allow_credentials = "*" not in allow_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins,
        allow_credentials=allow_credentials,
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Ops-Key", "X-Chat-Token"],
    )

    app.dependency_overrides[eval_hooks.get_repo] = _get_repo
    app.dependency_overrides[ops_routes.get_repo] = _get_repo
    app.dependency_overrides[chat_routes.get_repo] = _get_repo

    app.include_router(eval_hooks.router)
    app.include_router(ops_routes.router)
    app.include_router(chat_routes.router)

    @app.api_route("/health", methods=["GET", "HEAD"])
    async def health() -> dict[str, str]:
        if not repo.ping():
            raise HTTPException(status_code=503, detail="Database unavailable")
        return {"status": "ok"}

    @app.get("/ready")
    async def readiness():
        if not repo.ping() or "degraded" in worker_health.values():
            raise HTTPException(503, "Service degraded")
        return {"workers": worker_health, "revision": os.getenv("RENDER_GIT_COMMIT", "local")}

    dist_dir = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if not dist_dir.exists():
        dist_dir = Path("frontend/dist")
    if dist_dir.exists():
        app.mount("/", StaticFiles(directory=str(dist_dir), html=True), name="frontend")

    return app


app = create_app()
