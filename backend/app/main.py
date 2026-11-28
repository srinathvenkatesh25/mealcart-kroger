import logging
from contextlib import asynccontextmanager

import aiosqlite
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.api import kroger, runs, ws
from app.config import get_settings
from app.db import close as close_db
from app.db import init_db, recover_runs_after_restart
from app.graph.graph import build_graph, checkpoint_serde
from app.graph.registry import RunRegistry
from app.graph.runner import Deps, Runner, default_deps

log = logging.getLogger(__name__)


async def open_checkpointer():
    """Where paused runs are saved: Supabase Postgres when hosted (survives restarts and Render's sleep),
    a local SQLite file otherwise. Returns the saver and a function that closes it."""
    settings = get_settings()
    if settings.database_url:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool
        pool = AsyncConnectionPool(settings.database_url, min_size=1, max_size=3, open=False,
                                   kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        await pool.open()
        saver = AsyncPostgresSaver(pool, serde=checkpoint_serde())
        await saver.setup()
        # LangGraph creates its own tables; like MealCart's, they must be closed to Supabase's public key.
        async with pool.connection() as conn:
            for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"):
                await conn.execute(f"ALTER TABLE IF EXISTS {table} ENABLE ROW LEVEL SECURITY")
        return saver, pool.close
    conn = await aiosqlite.connect(settings.checkpoint_path)
    return AsyncSqliteSaver(conn, serde=checkpoint_serde()), conn.close


def create_app(deps: Deps | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await init_db()
        resumable = await recover_runs_after_restart()
        if resumable:
            log.info("runs waiting for plan approval after restart: %s", resumable)
        checkpointer, close_checkpointer = await open_checkpointer()
        app.state.deps = deps or default_deps()
        app.state.registry = RunRegistry()
        app.state.runner = Runner(build_graph(checkpointer), app.state.registry, app.state.deps)
        try:
            yield
        finally:
            for task in app.state.runner.tasks.values():
                task.cancel()
            await close_checkpointer()
            await close_db()

    app = FastAPI(title="MealCart Agent", lifespan=lifespan)
    # The web page (Next.js dev server) runs on its own port on this machine.
    app.add_middleware(CORSMiddleware, allow_origins=get_settings().web_origins.split(","),
                       allow_methods=["GET", "POST"], allow_headers=["content-type", "authorization"])
    app.include_router(runs.router)
    app.include_router(kroger.router)
    app.include_router(ws.router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
