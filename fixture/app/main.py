from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .cache import AsyncTTLCache
from .config import Settings
from .db import Database
from .dispatcher import Dispatcher
from .routes import router


def create_app(
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    cfg = settings or Settings()
    db = Database(cfg.db_path)
    cache = AsyncTTLCache(default_ttl=cfg.cache_ttl_seconds, clock=cfg.clock)
    dispatcher = Dispatcher(db=db, cache=cache, settings=cfg, transport=transport)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db.init_schema()
        yield
        db.close()

    app = FastAPI(title="LedgerFlow", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.cache = cache
    app.state.dispatcher = dispatcher

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )

    app.include_router(router)
    return app


app = create_app()
