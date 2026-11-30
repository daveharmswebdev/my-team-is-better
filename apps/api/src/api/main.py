"""FastAPI application entrypoint for apps/api.

Per docs/ARCHITECTURE.md §2, this app is a top-layer consumer of the
cfb-engine, exactly like cfb_strength.cli and cfb_strength.mcp_server are --
it may import cfb_strength.evidence, cfb_strength.db, cfb_strength.contracts
and cfb_strength.config, and no other top-level engine module. That rule is
checked rather than merely documented (issue #54): `apps/api/.importlinter`
fails on a violating import, and tests/test_import_layering_classification.py
fails on any engine module left unclassified.

`/api/verdict/*` implements PRD §5.1's three structured question types as
evidence JSON (issue #3) wrapped in a persona narration envelope (issue
#4). `/api/years` and `/api/teams` (issue #13) are plain evidence-catalog
reads backing `apps/web`'s year/team picker fields. This module wires up the
app, the liveness check, both routers, the engine-exception -> HTTP mapping,
CORS (issue #14, so the browser-based `apps/web` frontend on a separate
origin can call these routes), and (via `lifespan`) the one-time
`ensure_schema` call for issue #4's Postgres response cache, plus that
cache's connection pool, opened at startup and closed at shutdown (issue
#207) -- a `lifespan` context manager rather than the deprecated
`@app.on_event("startup")`.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.catalog import router as catalog_router
from api.config import CORS_ALLOWED_ORIGINS, DATABASE_URL
from api.deps import install_cache_pool
from api.errors import register_exception_handlers
from api.persona.cache import (
    CONNECT_TIMEOUT_SECONDS,
    CachePool,
    build_cache_pool,
    ensure_schema,
)
from api.players import router as players_router
from api.share import router as share_router
from api.verdict import router as verdict_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # `DATABASE_URL` is intentionally unset in CI (see CLAUDE.md/issue #4's
    # negative scope) -- skip schema setup rather than failing startup.
    pool: CachePool | None = None
    if DATABASE_URL:
        # Issue #206: the persona cache is optional, the app is not. A
        # Postgres failure here is logged and the app serves anyway: verdicts
        # and the catalog come from SQLite, and the cache store fails open
        # per request (see `api.persona.cache`).
        try:
            with psycopg.connect(DATABASE_URL, connect_timeout=CONNECT_TIMEOUT_SECONDS) as conn:
                ensure_schema(conn)
        except psycopg.Error as exc:
            logger.warning("Persona cache schema setup failed, starting without a cache: %s", exc)
        # Issue #207: the cache's one connection pool for this process,
        # opened whatever the schema setup did. `wait=False`: the pool
        # connects in the background, so an unreachable Postgres never holds
        # up startup; until it connects, each borrow times out into a miss.
        # Building it parses the DSN, so a malformed one is logged here too
        # and the app serves uncached.
        try:
            pool = build_cache_pool(DATABASE_URL)
        except psycopg.Error as exc:
            logger.warning("Persona cache pool setup failed, starting without a cache: %s", exc)
    if pool is None:
        yield
        return
    pool.open(wait=False)
    install_cache_pool(pool)
    try:
        yield
    finally:
        install_cache_pool(None)
        pool.close()


app = FastAPI(title="My Team Is Better API", lifespan=lifespan)
# Guest-first per PRD §5.3 -- no cookies/auth on this path, so an explicit
# origin allowlist with `allow_credentials=False` (never `allow_origins=["*"]`
# with credentials, and never credentialed CORS this app doesn't need).
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(verdict_router)
app.include_router(catalog_router)
# Issue #296: the NFL player read layer (`cfb_strength.players`), backing
# apps/web's leaders and career pages.
app.include_router(players_router)
# Issue #185: link-preview pages for share links (HTML, outside the OpenAPI
# document); the web domain proxies /s and /s/nfl/compare to them.
app.include_router(share_router)
register_exception_handlers(app)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
