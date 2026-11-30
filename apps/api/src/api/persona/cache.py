"""issue #4 §4.1's Postgres-backed persona response cache.

`NarrationCacheStore` is the small storage interface both implementations
satisfy structurally (a `Protocol`, no shared base class needed):
`PostgresNarrationCache` for production/the real integration test, and
`InMemoryNarrationCache` for the rest of the test suite -- which is what
lets the bulk of `apps/api`'s tests run with no live Postgres connection.

`ensure_schema` mirrors `cfb_strength.db.connection.ensure_schema`'s own
pattern (plain SQL, no migration framework) rather than pulling in Alembic
for one additive table.

**The cache is optional; the verdict is not (issue #206).** The verdict is
computed from SQLite, and this cache only saves a Claude call, so a Postgres
problem must never fail a request. `PostgresNarrationCache` treats a failed
read as a miss and a failed write as a skip, logging one warning each. Only
`psycopg.Error` is swallowed: a programming bug in this path must still
surface. `DisabledNarrationCache` is the store served when `DATABASE_URL` is
unset outside test mode, or when no pool is open (see
`api.deps.get_narration_cache`).

**One pool per process (issue #207).** `PostgresNarrationCache` never
connects: it borrows from the `psycopg_pool.ConnectionPool` that
`build_cache_pool` builds and `api.main.lifespan` opens at startup and closes
at shutdown. Connecting per call cost every verdict two TCP connects, TLS
handshakes and auths. The pool is small (`POOL_MIN_SIZE`..`POOL_MAX_SIZE`):
the api is one uvicorn process on Render's starter plan, and Postgres is the
entry-level plan. Three bounds keep a sick Postgres from holding a request:
every pooled connect carries `CONNECT_TIMEOUT_SECONDS`; every pooled
connection runs with `statement_timeout` = `STATEMENT_TIMEOUT_MS`; and a
borrow waits at most `POOL_ACQUIRE_TIMEOUT_SECONDS` before `PoolTimeout`.
`PoolTimeout` and the server's `QueryCanceled` are both `psycopg.Error`s, so
both are the same logged miss (or skipped write) as any other database error.
Each connection is checked (`ConnectionPool.check_connection`, one empty
round trip) before it is lent, so a connection the server dropped while idle
is replaced instead of failing a read.
"""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import TupleRow
from psycopg_pool import ConnectionPool

logger = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# libpq's `connect_timeout`, in seconds, for every Postgres connect this app
# makes (the cache pool's connections, and `api.main.lifespan`'s schema
# setup). Short because a cache miss only costs one Claude call; a hung
# connect costs the whole request.
CONNECT_TIMEOUT_SECONDS = 3

# The cache pool (issue #207; module docstring). One warm connection, at most
# four: one uvicorn process, an entry-level Postgres plan.
POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 4
# How long a request waits to borrow a pooled connection before its read is a
# miss (or its write is skipped).
POOL_ACQUIRE_TIMEOUT_SECONDS = 2.0
# Postgres's `statement_timeout` on every pooled connection, in milliseconds.
# The cache's statements are a one-row lookup and a one-row upsert.
STATEMENT_TIMEOUT_MS = 2000

CachePool = ConnectionPool[psycopg.Connection[TupleRow]]


@dataclass(frozen=True)
class CachedNarration:
    text: str
    contested: bool


# The model every key before issue #463 was written under. A key for it leaves
# the model out of the payload, so those keys stay byte-for-byte what they
# were; any other model is hashed in (`cache_key`, `qb_cache_key`).
UNKEYED_MODEL = "claude-haiku-4-5"


def _with_model(payload: dict[str, object], model: str) -> dict[str, object]:
    return payload if model == UNKEYED_MODEL else {**payload, "model": model}


class NarrationCacheStore(Protocol):
    def get(self, key: str) -> CachedNarration | None: ...

    def set(self, key: str, narration: CachedNarration) -> None: ...


class ConnectionSource(Protocol):
    """What `PostgresNarrationCache` borrows connections from: the one
    method of `psycopg_pool.ConnectionPool` it uses (tests pass a fake)."""

    def connection(
        self, timeout: float | None = None
    ) -> AbstractContextManager[psycopg.Connection[Any]]: ...


def _with_statement_timeout(dsn: str) -> str:
    """The libpq `options` for a pooled connection: the DSN's own, if it sets
    any, then the statement timeout. Appended rather than replaced, because
    libpq takes one `options` string and a keyword argument overrides the
    DSN's (the scratch-schema tests set `search_path` there)."""
    timeout = f"-c statement_timeout={STATEMENT_TIMEOUT_MS}"
    existing = str(conninfo_to_dict(dsn).get("options") or "").strip()
    return f"{existing} {timeout}" if existing else timeout


def build_cache_pool(dsn: str) -> CachePool:
    """The narration cache's connection pool (issue #207), built but not
    opened: the caller opens it (`api.main.lifespan`, with `wait=False` so an
    unreachable Postgres never holds up startup) and closes it."""
    return ConnectionPool(
        dsn,
        kwargs={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "options": _with_statement_timeout(dsn),
        },
        min_size=POOL_MIN_SIZE,
        max_size=POOL_MAX_SIZE,
        timeout=POOL_ACQUIRE_TIMEOUT_SECONDS,
        check=ConnectionPool.check_connection,
        open=False,
        name="persona-cache",
    )


def cache_key(
    *,
    question_type: str,
    year: int,
    teams: tuple[str, ...],
    user_team: str | None,
    method: str,
    sport: str,
    prompt_version: str,
    fact_block_json: str,
    grounding_version: str,
    model: str,
) -> str:
    """issue #4's cache key: `hash(question_type, year, team(s), user_team,
    method, sport, PROMPT_VERSION, sha256(fact block), GROUNDING_VERSION)`.
    `teams` should be the evidence layer's *resolved* canonical name(s)
    (e.g. `TeamCaseOut.team_name`), not the raw request string, so cache
    hits survive e.g. "Bama" vs "Alabama" both resolving to the same team.

    `sport` is required with no default (issue #84): CFB and NFL share team
    names ("Houston", "Miami", "Arizona", ...), so without it a CFB question
    could be served the NFL narration for the same year/name/method, and
    keep being served it from the cache. Adding it changed every key, which
    invalidated all older entries on purpose, since they can't say which
    league they describe.

    `fact_block_json` and `grounding_version` (issue #145): a cached
    narration was generated from one exact fact block and passed the
    grounding check under one set of rules, and the key says which. Before
    #145 it did not, so every change to the block -- a new field (#83,
    #152, #130), a corrected score (#122) -- had to be paid for with a
    `PROMPT_VERSION` bump that discarded every narration in both leagues,
    and a tightening of the grounding rules could invalidate nothing at all.
    `fact_block_json` is the canonical block string the narrator and the
    checker see (`api.persona.service.team_case_fact_block_json` /
    `comparison_fact_block_json`, never a bare `model_dump_json()`); it is
    folded in as its own sha256 rather than as text, so the key stays one
    fixed-length digest whatever the block's size. `grounding_version` is
    `api.persona.claims.GROUNDING_VERSION`, the typed-claim validator's
    (issue #291; the lexical checker's before, deleted in #292). A changed block, or tightened
    rules, now miss exactly the affected entries, and `PROMPT_VERSION` is
    back to meaning the prompt wording changed. Adding these two fields
    changed every key, which invalidated all older entries on purpose (the
    same deliberate bust #84 did): they cannot say which block they were
    written from.

    `model` (issue #463) is the narrator model that writes the narration
    (`api.config.TEAM_NARRATOR_MODEL`). It is hashed in only when it is not
    `claude-haiku-4-5` (`UNKEYED_MODEL`), the model every earlier key was
    written under: the team keys stay byte-for-byte what they were, and a
    narration from another model never answers for, or is answered by, a
    haiku-4-5 one.
    """
    payload = {
        "question_type": question_type,
        "year": year,
        "teams": list(teams),
        "user_team": user_team,
        "method": method,
        "sport": sport,
        "prompt_version": prompt_version,
        "fact_block_sha256": hashlib.sha256(fact_block_json.encode("utf-8")).hexdigest(),
        "grounding_version": grounding_version,
    }
    canonical = json.dumps(_with_model(payload, model), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def qb_cache_key(
    *,
    sport: str,
    a: int,
    b: int,
    qb_score_version: str,
    prompt_version: str,
    fact_block_json: str,
    grounding_version: str,
    model: str,
) -> str:
    """The QB verdict's cache key (issue #451): one per ordered pair of
    player ids in `sport`, under `contracts.QB_SCORE_VERSION`,
    `api.config.QB_PROMPT_VERSION`, sha256(the QB fact block) and
    `api.persona.qb_claims.QB_GROUNDING_VERSION`. A refit of the score, a QB
    prompt change, a changed block or tightened QB rules each miss on their
    own. Its own function rather than `cache_key` with a QB `question_type`,
    so the team keys stay byte-for-byte what they were; the `question_type`
    in the payload keeps the two key spaces apart anyway. (a, b) and (b, a)
    are two keys: their blocks, and so their narrations, differ.

    `model` (issue #463) is `api.config.QB_NARRATOR_MODEL`, hashed in only
    when it is not `claude-haiku-4-5`, exactly as in `cache_key`, so the QB
    keys stay byte-for-byte too."""
    payload = {
        "question_type": "qb_compare",
        "sport": sport,
        "a": a,
        "b": b,
        "qb_score_version": qb_score_version,
        "prompt_version": prompt_version,
        "fact_block_sha256": hashlib.sha256(fact_block_json.encode("utf-8")).hexdigest(),
        "grounding_version": grounding_version,
    }
    canonical = json.dumps(_with_model(payload, model), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class InMemoryNarrationCache:
    """Dict-backed fake `NarrationCacheStore` -- the CI-safe unit test
    suite's only cache implementation; no live Postgres connection needed.
    """

    def __init__(self) -> None:
        self._store: dict[str, CachedNarration] = {}

    def get(self, key: str) -> CachedNarration | None:
        return self._store.get(key)

    def set(self, key: str, narration: CachedNarration) -> None:
        self._store[key] = narration


class DisabledNarrationCache:
    """A `NarrationCacheStore` that never hits: every `get` is a miss and
    `set` does nothing. Served when no `DATABASE_URL` is configured outside
    test mode (issue #206), so verdicts still narrate, just uncached."""

    def get(self, key: str) -> CachedNarration | None:
        return None

    def set(self, key: str, narration: CachedNarration) -> None:
        return None


class PostgresNarrationCache:
    """Real `persona_cache`-table-backed `NarrationCacheStore`, borrowing
    its connections from `pool` and never connecting itself (issue #207).
    Fails open on database errors, a pool timeout and a cancelled statement
    included (see the module docstring, issue #206)."""

    def __init__(self, pool: ConnectionSource, *, prompt_version: str) -> None:
        self._pool = pool
        self._prompt_version = prompt_version

    @property
    def prompt_version(self) -> str:
        """The label every row this store writes carries (`persona_cache.
        prompt_version`). Not part of any cache key: it is what
        `python -m api.admin purge-narrations --prompt-version` selects on
        (issue #447)."""
        return self._prompt_version

    def with_prompt_version(self, prompt_version: str) -> PostgresNarrationCache:
        """The same pool under another label: the QB route's store is the
        app's store relabelled `QB_PROMPT_VERSION` (issue #447,
        `api.deps.get_qb_narration_cache`), so QB rows say which prompt wrote
        them instead of claiming the team prompt's."""
        return PostgresNarrationCache(self._pool, prompt_version=prompt_version)

    def get(self, key: str) -> CachedNarration | None:
        try:
            with self._pool.connection() as conn:
                row = conn.execute(
                    "SELECT narration_text, contested FROM persona_cache WHERE cache_key = %s",
                    (key,),
                ).fetchone()
        except psycopg.Error as exc:
            logger.warning("Narration cache read failed, treating as a miss: %s", exc)
            return None
        if row is None:
            return None
        text, contested = row
        return CachedNarration(text=str(text), contested=bool(contested))

    def set(self, key: str, narration: CachedNarration) -> None:
        try:
            with self._pool.connection() as conn:
                conn.execute(
                    """
                    INSERT INTO persona_cache (cache_key, narration_text, contested, prompt_version)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (cache_key) DO UPDATE SET
                        narration_text = EXCLUDED.narration_text,
                        contested = EXCLUDED.contested,
                        prompt_version = EXCLUDED.prompt_version,
                        created_at = now()
                    """,
                    (key, narration.text, narration.contested, self._prompt_version),
                )
                conn.commit()
        except psycopg.Error as exc:
            logger.warning("Narration cache write failed, narration not cached: %s", exc)


def ensure_schema(conn: psycopg.Connection[Any]) -> None:
    """Idempotent `persona_cache` table setup. Split on `;` and executed
    statement-by-statement rather than as one `conn.execute(...)` call --
    psycopg3's extended query protocol (unlike psycopg2's simple query
    protocol) only supports one statement per `execute()`.
    """
    for statement in SCHEMA_PATH.read_text().split(";"):
        statement = statement.strip()
        if statement:
            conn.execute(statement)
    conn.commit()
