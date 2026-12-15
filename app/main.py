import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlmodel import Session

from app import errorlog, integrity, metrics, resourcelog, schedule, servers, sessionswitch, wake
from app import racecontrol as race_control
from app.api.v1 import api_router
from app.config import settings
from app.db import engine, init_db
from app.live import fieldrec, raceaudit
from app.stewards import engine as steward_incidents
from app.web import mount_spa

ADMIN_SERVERS_HTML = Path(__file__).parent / "admin" / "servers.html"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("acmanager")
errorlog.setup()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    steward_incidents.accept(True)
    if n_sealed := integrity.seal_new():
        log.info("sealed %d installed item(s) that had no seal", n_sealed)
    with Session(engine) as sess:
        n = await servers.adopt_running(sess)
    if n:
        log.info("re-attached to %d running acServer(s)", n)
    log.info("store ready at %s", settings.resolved_db_path())
    log.info("serve_ui=%s cors_origins=%s", settings.serve_ui, settings.cors_origins)
    ticker = asyncio.create_task(schedule.run_forever())
    aligning = asyncio.create_task(schedule.realign_forever())   # a practice that began early is started again ON the hour (once a second: the tick above is every 20 s and does Discord)
    judging = asyncio.create_task(race_control.monitor_forever())   # the virtual safety car: judges the drivers when its grace ends
    waking = asyncio.create_task(wake.run_forever())
    switching = asyncio.create_task(sessionswitch.watch_forever())   # a practice / qualifying that is over and blocked by a connection that never entered is unblocked
    sampling = asyncio.create_task(resourcelog.run_forever())   # a plain log file of CPU/RAM/steal per server, outside the pages
    retention_stop = asyncio.Event()
    retention = asyncio.create_task(metrics.purge_forever(retention_stop))
    try:
        yield
    finally:
        ticker.cancel()
        aligning.cancel()
        switching.cancel()
        judging.cancel()
        waking.cancel()
        sampling.cancel()
        retention_stop.set()
        await asyncio.gather(ticker, aligning, switching, judging, waking, sampling, return_exceptions=True)
        await retention
        if not await asyncio.to_thread(metrics.flush, 8):
            log.warning("shutting down with %s metric events still queued: they are lost", metrics.stats()["queued"])
        if not await asyncio.to_thread(fieldrec.close, 8):
            log.warning("race audit shutdown: %s", raceaudit.stats())
        steward_incidents.accept(False)   # the UDP sockets live on until the process ends: nothing may be admitted after this last flush
        if not await asyncio.to_thread(steward_incidents.flush, 8):
            log.warning("shutting down with %s steward incident(s) still queued: they are lost", steward_incidents.stats()["queued"])


app = FastAPI(
    title="AC Server Manager",
    version="0.0.0-dev",
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url=None,
    openapi_url="/api/openapi.json",
)

if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


app.add_exception_handler(Exception, errorlog.on_exception)   # an uncaught error: 500 {detail, error_id}; the traceback stays in the log and behind /api/v1/errors/{id} (admin)


@app.middleware("http")
async def count_server_errors(request: Request, call_next):
    """Every 5xx lands in the metrics log (including the ones raised as exceptions)."""
    try:
        response = await call_next(request)
    except Exception:
        metrics.enqueue(0, "http_5xx", name=request.url.path[:120], value=500)
        raise
    if response.status_code >= 500:
        metrics.enqueue(0, "http_5xx", name=request.url.path[:120], value=response.status_code)
    return response


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/admin/servers", include_in_schema=False)
def admin_servers() -> FileResponse:
    """Standalone server-browser admin page (no build step, plain fetch() to the API)."""
    return FileResponse(ADMIN_SERVERS_HTML)


app.include_router(api_router)

if settings.serve_ui:
    mount_spa(app)  # keep last: registers a catch-all route
