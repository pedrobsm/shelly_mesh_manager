"""Application entrypoint: static frontend + API on one origin (SPEC §3.1)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import router
from .backup import BackupManager
from .bulk import BulkManager
from .config import settings
from .db import init_db
from .demo_fixtures import seed_demo
from .discovery import ScanManager, close_unfinished_scans, migrate_device_ids, seed_addresses
from .graph import rebuild_edges
from .links import LinkManager
from .replace import ReplaceManager

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs every URL it calls, and an action URL may carry a password.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("shelly_mesh_manager")

BACKEND_DIR = Path(__file__).resolve().parent.parent
STATIC_CANDIDATES = [BACKEND_DIR / "static", BACKEND_DIR.parent / "frontend" / "dist"]


def static_dir() -> Path | None:
    for candidate in STATIC_CANDIDATES:
        if (candidate / "index.html").is_file():
            return candidate
    return None


async def _periodic_scan(app: FastAPI) -> None:
    interval = settings.scan_interval_min * 60
    while True:
        await asyncio.sleep(interval)
        scans: ScanManager = app.state.scans
        if scans.running or app.state.bulk.running:
            continue
        try:
            await scans.start()
        except Exception:  # pragma: no cover - never kill the loop
            log.exception("periodic scan failed to start")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = await init_db(settings.db_path)
    app.state.db = db
    app.state.settings = settings
    app.state.scans = ScanManager(db, settings)
    app.state.bulk = BulkManager(db, settings, app.state.scans)
    app.state.replace = ReplaceManager(app.state.bulk)
    app.state.backup = BackupManager(db, settings, app.state.scans, app.state.bulk)
    app.state.links = LinkManager(app.state.replace)

    # Housekeeping before anything reads or writes the inventory: records stored
    # under a stale id are re-keyed (#27, #28) and scans a restart cut short are
    # closed (#29). The fixtures are named by hand and answer to no hardware, so
    # re-keying them would only fight with the seeding that follows.
    if not settings.demo_mode:
        await migrate_device_ids(db)
    await seed_addresses(db)
    await close_unfinished_scans(db)
    await app.state.replace.close_interrupted()

    if settings.demo_mode:
        log.info("DEMO_MODE=true — seeding fixture network, no network I/O")
        await seed_demo(db)
        await rebuild_edges(db)
    else:
        # The boot scan goes through the manager, so POST /api/scan answers 409
        # while it runs instead of starting a second, overlapping scan (#11).
        await app.state.scans.start()

    tickers = []
    if not settings.demo_mode:
        tickers.append(asyncio.create_task(app.state.backup.run_daily()))
        if settings.scan_interval_min > 0:
            tickers.append(asyncio.create_task(_periodic_scan(app)))

    try:
        yield
    finally:
        for ticker in tickers:
            ticker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ticker
        await app.state.bulk.cancel()
        await app.state.scans.cancel()
        await db.close()


app = FastAPI(title="Shelly Mesh Manager", version=__version__, lifespan=lifespan)
app.include_router(router)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, dict) and "error" in detail:
        body = detail
    else:
        body = {"error": "http_error", "detail": str(detail)}
    return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": "invalid_request",
            # Without `input`: it repeats the request, which may hold a password.
            "detail": "; ".join(
                f"{'.'.join(str(part) for part in error.get('loc', ()))}: {error.get('msg')}"
                for error in exc.errors()
            ),
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error on %s", request.url.path)
    return JSONResponse(
        status_code=500, content={"error": "internal_error", "detail": str(exc)}
    )


_static = static_dir()
if _static is not None:
    app.mount("/assets", StaticFiles(directory=_static / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str) -> Response:
        """Serve the built SPA; all paths stay relative so Ingress can host it."""
        if full_path.startswith("api/"):
            return JSONResponse(
                status_code=404, content={"error": "not_found", "detail": f"/{full_path}"}
            )
        candidate = (_static / full_path).resolve()
        if full_path and candidate.is_file() and _static.resolve() in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(_static / "index.html")

else:  # pragma: no cover - only before the frontend is built

    @app.get("/", include_in_schema=False)
    async def missing_frontend() -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={
                "error": "frontend_not_built",
                "detail": "run `make dev` or build the image; expected frontend/dist/index.html",
            },
        )


def main() -> None:
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
