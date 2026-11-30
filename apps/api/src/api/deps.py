"""FastAPI dependency wiring for the verdict routes.

Owns this app's database seam onto the engine: opening a read-only
`sqlite3.Connection` via `cfb_strength.db.connection.get_conn`, pointed at
`cfb_strength.config.DB_PATH`. Both of those imports are permitted by
docs/ARCHITECTURE.md §2's layering rule (apps/api may import
cfb_strength.evidence, cfb_strength.db, cfb_strength.contracts and
cfb_strength.config, and no other top-level engine module -- checked by
`apps/api/.importlinter` plus tests/test_import_layering_classification.py,
issue #54). No route imports `get_conn`/
`DB_PATH` directly -- they depend on `get_db_conn`, which tests override via
`app.dependency_overrides` to point at a fixture db instead (see
tests/conftest.py).

That connection is opened *non-strictly* (`check_same_thread=False`), which
is deliberate and must stay -- issue #44, an intermittent production HTTP
500 (`sqlite3.ProgrammingError: SQLite objects created in a thread can only
be used in that same thread`). FastAPI dispatches each sync callable in the
dependency-resolution chain to `run_in_threadpool` *independently*, so the
worker thread that runs this generator's `yield` is routinely not the one
the sync route body then uses the `Connection` on; sqlite's default
same-thread check rejects the second thread. Per-request connections were
already the right model -- only the strictness flag was wrong, so the fix is
that flag and not a pool, a lock, or `async def` routes. It is safe because
a connection opened here is closed in the same `finally` and therefore
belongs to exactly one logical request: two threads may touch it in
sequence, never at once. `cfb_strength.db.connection.get_conn` still
defaults to strict, which is correct for every single-threaded caller (CLI,
MCP server, tests), so this is the one place that opts out.
`tests/test_deps_threading.py` fails without the flag.

`get_narration_cache`/`get_narrator` (issue #4) follow the same override
pattern: every persona test replaces both with an `InMemoryNarrationCache`
and a fake `Narrator` via `app.dependency_overrides`, so the CI-safe test
suite never opens a real Postgres connection or calls the real Claude API.

Both also have a second, independent test-mode seam (issue #39's
groundwork): when `APP_TEST_MODE=1` (see `api.config`), `get_narration_cache`
returns an `InMemoryNarrationCache` instead of requiring `DATABASE_URL`/
building a `PostgresNarrationCache`, and `get_narrator` returns a
`StubNarrator` instead of a `ClaudeNarrator`. This is for a real *booted*
`uvicorn` process (e.g. the Playwright e2e job), which has no
`app.dependency_overrides` to lean on -- pytest's `TestClient`-based
overrides in `tests/conftest.py` are unaffected and unchanged by this flag.
When `APP_TEST_MODE` is false/unset, both functions behave exactly as
before, except that a missing `DATABASE_URL` no longer raises (issue #206):
`get_narration_cache` logs a warning and returns a `DisabledNarrationCache`,
so verdicts are served uncached instead of 500-ing.

Neither builds per-request setup any more (issue #207). `get_narrator` hands
every `ClaudeNarrator` the process's one `anthropic.Anthropic` client
(`anthropic_client`), and `get_narration_cache` builds its
`PostgresNarrationCache` on the connection pool `api.main.lifespan` opens and
installs here (`install_cache_pool`). With `DATABASE_URL` set but no pool
installed, it serves uncached and logs, as for a missing `DATABASE_URL`.

`get_call_budget` (issue #236) returns the one `RollingWindowCallBudget` this
process has, sized by `api.config.CLAUDE_CALLS_PER_MINUTE`: it is created at
import, not per request, because a per-request budget would bound nothing.
Under `APP_TEST_MODE` it is an `UnlimitedCallBudget` -- the `StubNarrator`
costs nothing, and a cap would only make the e2e suite flaky. The pytest
suite overrides it with an unlimited budget for every test
(`tests/conftest.py`), since this module-level budget is shared by the whole
run; `tests/test_persona_call_budget.py` injects its own with a fake clock.

This module is the dependency-injection wiring and nothing else. The
team-name queries (a names-only one from issue #13, deleted by issue #336
once grounding stopped reading it, and `list_team_records`, issue #78) lived
here until issue #209 moved them to `api.repositories.teams`:
`api.persona.service` importing them from here meant the persona layer
imported the module that builds the narrator and the cache *from* the
persona layer, an upward import that `.importlinter`'s `layers` contract
now forbids. Nothing is re-exported from here, so the old import path fails
loudly instead of quietly re-creating the cycle.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterator

import anthropic
from cfb_strength.config import DB_PATH
from cfb_strength.db.connection import get_conn
from fastapi import Depends

from api.config import (
    APP_TEST_MODE,
    CLAUDE_CALLS_PER_MINUTE,
    DATABASE_URL,
    PROMPT_VERSION,
    QB_NARRATOR_MODEL,
    QB_PROMPT_VERSION,
    TEAM_NARRATOR_MODEL,
)
from api.persona.budget import CallBudget, RollingWindowCallBudget, UnlimitedCallBudget
from api.persona.cache import (
    ConnectionSource,
    DisabledNarrationCache,
    InMemoryNarrationCache,
    NarrationCacheStore,
    PostgresNarrationCache,
)
from api.persona.claude_client import ClaudeNarrator, Narrator, StubNarrator
from api.persona.qb_claims import qb_tool_schema

logger = logging.getLogger(__name__)


def get_db_conn() -> Iterator[sqlite3.Connection]:
    # `check_same_thread=False` (issue #44) is safe here, not merely
    # expedient, and the reason is specific to this function: it opens a
    # fresh connection per request and closes it in the same `finally`, so
    # each connection belongs to exactly one logical request and is never
    # used by two threads *at once* -- only, possibly, by two threads in
    # sequence, because FastAPI dispatches this sync generator dependency
    # and the sync route handler to `run_in_threadpool` independently.
    # Don't copy this flag to anything that shares a connection across
    # concurrent work: there it would hide a real bug instead of fixing one.
    conn = get_conn(DB_PATH, read_only=True, check_same_thread=False)
    try:
        yield conn
    finally:
        conn.close()


_cache_pool: ConnectionSource | None = None


def install_cache_pool(pool: ConnectionSource | None) -> None:
    """Make `pool` the one every `PostgresNarrationCache` borrows from, or
    clear it with `None` (issue #207). `api.main.lifespan` installs the pool
    it opens at startup and clears it before closing it at shutdown."""
    global _cache_pool
    _cache_pool = pool


def cache_pool() -> ConnectionSource | None:
    """The installed narration cache pool, if the lifespan has opened one."""
    return _cache_pool


def get_narration_cache() -> NarrationCacheStore:
    if APP_TEST_MODE:
        return InMemoryNarrationCache()
    if not DATABASE_URL:
        # Issue #206: this used to raise, which 500'd every verdict route.
        # Availability beats the extra Claude calls, so serve uncached -- and
        # log it on every request, so a missing DATABASE_URL is never silent.
        logger.warning("DATABASE_URL is not configured -- persona narration cache disabled")
        return DisabledNarrationCache()
    pool = _cache_pool
    if pool is None:
        # Issue #207: the store borrows from the pool the lifespan opens and
        # never connects on its own. With no pool (the lifespan has not run,
        # or has shut down) serve uncached, the same way, and say so.
        logger.warning("No narration cache pool is open -- persona narration cache disabled")
        return DisabledNarrationCache()
    return PostgresNarrationCache(pool, prompt_version=PROMPT_VERSION)


def get_qb_narration_cache(
    cache: NarrationCacheStore = Depends(get_narration_cache),
) -> NarrationCacheStore:
    """The QB verdict's cache (issue #447): the app's store, writing its rows
    under `QB_PROMPT_VERSION` instead of `PROMPT_VERSION`, so every
    `persona_cache` row names the prompt that wrote it and
    `python -m api.admin purge-narrations --prompt-version qb-persona-v3`
    clears exactly the QB voice. Only the row's label changes; the QB cache
    key (`api.persona.cache.qb_cache_key`) already carried `QB_PROMPT_VERSION`
    and is untouched, so no existing row misses. Any store other than
    `PostgresNarrationCache` (the in-memory one under `APP_TEST_MODE`, the
    disabled one, a test's fake) records no label and is passed through.
    Built on `get_narration_cache` rather than beside it, like
    `get_qb_narrator`, so every override of `get_narration_cache` covers the
    QB route too."""
    if isinstance(cache, PostgresNarrationCache):
        return cache.with_prompt_version(QB_PROMPT_VERSION)
    return cache


_CALL_BUDGET: CallBudget = (
    UnlimitedCallBudget()
    if APP_TEST_MODE
    else RollingWindowCallBudget(CLAUDE_CALLS_PER_MINUTE, window_seconds=60.0)
)


def get_call_budget() -> CallBudget:
    return _CALL_BUDGET


_anthropic_client: anthropic.Anthropic | None = None
_anthropic_client_lock = threading.Lock()


def anthropic_client() -> anthropic.Anthropic:
    """The one Anthropic SDK client this process has (issue #207), built on
    first use. A client holds an HTTP connection pool, so building one per
    request paid a TCP connect and a TLS handshake on every verdict, cache
    hits included (the narrator is resolved before the cache is read). The
    SDK client is safe to share across the threadpool's request threads. The
    lock only stops two first requests from building two clients."""
    global _anthropic_client
    client = _anthropic_client
    if client is None:
        with _anthropic_client_lock:
            if _anthropic_client is None:
                # No explicit key: ANTHROPIC_API_KEY resolves from the
                # environment the normal way (issue #4's brief).
                _anthropic_client = anthropic.Anthropic()
            client = _anthropic_client
    return client


def get_narrator() -> Narrator:
    """The team verdicts' narrator, on `api.config.TEAM_NARRATOR_MODEL`
    (issue #463), sending on the process's one client (issue #207)."""
    if APP_TEST_MODE:
        return StubNarrator()
    return ClaudeNarrator(anthropic_client(), model=TEAM_NARRATOR_MODEL)


def get_qb_narrator(narrator: Narrator = Depends(get_narrator)) -> Narrator:
    """The QB verdict's narrator (issue #451): the app's narrator, sent with
    the QB tool (`api.persona.qb_claims.qb_tool_schema`) instead of the team
    one, on `api.config.QB_NARRATOR_MODEL` (issue #463). A real
    `ClaudeNarrator` is rebuilt on the same client with that tool and model;
    any other narrator (`StubNarrator` under `APP_TEST_MODE`, a test's fake)
    is passed through as it is. Built on `get_narrator` rather than beside it
    on purpose: every override of `get_narrator` (the pytest suite overrides
    it for every client) covers the QB route too, so no test can reach a real
    Claude call through a dependency nobody overrode."""
    if isinstance(narrator, ClaudeNarrator):
        return narrator.with_tool(qb_tool_schema(), model=QB_NARRATOR_MODEL)
    return narrator
