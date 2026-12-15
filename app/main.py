from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from app import jobs
from app.api import router


@asynccontextmanager
async def lifespan(_: FastAPI):
    await jobs.fail_stale_jobs()
    yield


app = FastAPI(title="Tradefolio API", version="0.1.0", lifespan=lifespan)
app.include_router(router)


@app.middleware("http")
async def revalidate_static(request: Request, call_next):
    """Make browsers re-check the page and its scripts on every load (a cheap 304 when
    unchanged), so a deploy is never hidden behind a stale cached live.js."""
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


STATIC = Path(__file__).resolve().parent.parent / "static"
if STATIC.exists():
    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
