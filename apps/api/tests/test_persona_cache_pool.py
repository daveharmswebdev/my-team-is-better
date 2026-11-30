"""The narration cache borrows from one connection pool (issue #207).

`PostgresNarrationCache` used to `psycopg.connect` twice per verdict (a TCP
connect, TLS and auth for the read, again for the write). Now it borrows from
the one `psycopg_pool.ConnectionPool` `api.main.lifespan` opens at startup and
closes at shutdown, and never connects itself. Every pooled connection
carries a short `statement_timeout` and a `connect_timeout`, and borrowing has
a short timeout of its own, so a slow or saturated Postgres costs a request at
most a few seconds. Whatever goes wrong -- a borrow that times out
(`PoolTimeout`), a statement the server cancels (`QueryCanceled`), any other
`psycopg.Error` -- stays #206's logged cache miss, never a 500.

No real Postgres and no Claude call: the pools here are fakes, the narrator
is the `FakeNarrator`, and `build_cache_pool` is only built, never opened.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

import psycopg
import psycopg.errors
import pytest
from fastapi.testclient import TestClient
from fixtures.narrator_fake import FakeNarrator
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import PoolTimeout

import api.deps as deps_module
import api.main as main_module
import api.persona.cache as cache_module
from api.config import PROMPT_VERSION
from api.deps import get_narration_cache, get_narrator
from api.main import app
from api.persona.cache import (
    CachedNarration,
    CachePool,
    ConnectionSource,
    DisabledNarrationCache,
    PostgresNarrationCache,
    build_cache_pool,
)

REAL_NARRATION = "Solid case, no notes."
FAKE_DSN = "postgresql://cache.invalid/persona"


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class _FakeConn:
    """A psycopg-shaped connection. `execute` raises `error` when given;
    otherwise every SELECT returns `row` and every INSERT is recorded."""

    def __init__(self, *, error: BaseException | None = None, row: Any = None) -> None:
        self.error = error
        self.row = row
        self.queries: list[str] = []
        self.commits = 0

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> _FakeConn:
        self.queries.append(query)
        if self.error is not None:
            raise self.error
        return self

    def fetchone(self) -> Any:
        return self.row

    def commit(self) -> None:
        self.commits += 1


class _FakePool:
    """Stands in for `psycopg_pool.ConnectionPool`: `connection()` lends
    `conn`, or raises `borrow_error` (e.g. `PoolTimeout`) instead. Also
    records `open`/`close`, for the lifespan tests."""

    def __init__(
        self, conn: _FakeConn | None = None, *, borrow_error: BaseException | None = None
    ) -> None:
        self.conn = conn if conn is not None else _FakeConn()
        self.borrow_error = borrow_error
        self.borrows = 0
        self.returns = 0
        self.opened: list[bool] = []
        self.closed = 0

    @contextmanager
    def connection(self, timeout: float | None = None) -> Iterator[Any]:
        if self.borrow_error is not None:
            raise self.borrow_error
        self.borrows += 1
        try:
            yield self.conn
        finally:
            self.returns += 1

    def open(self, wait: bool = False, timeout: float = 30.0) -> None:
        self.opened.append(wait)

    def close(self, timeout: float = 5.0) -> None:
        self.closed += 1


def _source(pool: _FakePool) -> ConnectionSource:
    return cast(ConnectionSource, pool)


def _forbid_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    def _connect(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the cache must borrow from the pool, never psycopg.connect")

    monkeypatch.setattr(psycopg, "connect", _connect)


def _api_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("api")]


@contextmanager
def _wired(store: PostgresNarrationCache, narrator: FakeNarrator) -> Iterator[None]:
    app.dependency_overrides[get_narration_cache] = lambda: store
    app.dependency_overrides[get_narrator] = lambda: narrator
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_narration_cache, None)
        app.dependency_overrides.pop(get_narrator, None)


# ---------------------------------------------------------------------------
# the store borrows from the pool
# ---------------------------------------------------------------------------


def test_get_and_set_borrow_from_the_pool_and_never_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_connect(monkeypatch)
    pool = _FakePool(_FakeConn(row=("Cached take.", True)))
    cache = PostgresNarrationCache(_source(pool), prompt_version="persona-test")

    assert cache.get("k") == CachedNarration(text="Cached take.", contested=True)
    cache.set("k", CachedNarration(text="New take.", contested=False))

    assert pool.borrows == 2
    assert pool.returns == 2
    assert "SELECT" in pool.conn.queries[0]
    assert "INSERT INTO persona_cache" in pool.conn.queries[1]


def test_a_relabelled_store_borrows_from_the_same_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_connect(monkeypatch)
    pool = _FakePool()
    team = PostgresNarrationCache(_source(pool), prompt_version=PROMPT_VERSION)
    qb = team.with_prompt_version("qb-persona-test")

    qb.set("k", CachedNarration(text="QB.", contested=False))

    assert qb.prompt_version == "qb-persona-test"
    assert pool.borrows == 1


def test_a_verdict_through_the_pooled_store_misses_then_hits(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_connect(monkeypatch)
    pool = _FakePool()
    narrator = FakeNarrator([REAL_NARRATION])

    with _wired(PostgresNarrationCache(_source(pool), prompt_version=PROMPT_VERSION), narrator):
        first = client.post("/api/verdict/champion", json={"year": 2005})
        # The write landed; serve it back on the next read.
        pool.conn.row = (REAL_NARRATION, False)
        second = client.post("/api/verdict/champion", json={"year": 2005})

    assert first.status_code == 200
    assert first.json()["narration"]["cached"] is False
    assert second.status_code == 200
    assert second.json()["narration"]["cached"] is True
    assert len(narrator.calls) == 1
    # read, write, read: three borrows, all returned.
    assert pool.borrows == 3
    assert pool.returns == 3


# ---------------------------------------------------------------------------
# statement_timeout: a cancelled query is a miss (issue #206's review)
# ---------------------------------------------------------------------------


def test_a_cancelled_statement_is_a_logged_miss_and_the_verdict_still_narrates(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _forbid_connect(monkeypatch)
    cancelled = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    pool = _FakePool(_FakeConn(error=cancelled))
    narrator = FakeNarrator([REAL_NARRATION])

    with (
        _wired(PostgresNarrationCache(_source(pool), prompt_version=PROMPT_VERSION), narrator),
        caplog.at_level(logging.WARNING),
    ):
        response = client.post("/api/verdict/champion", json={"year": 2005})

    assert response.status_code == 200
    body = response.json()
    assert body["narration"]["text"] == REAL_NARRATION
    assert body["narration"]["cached"] is False
    assert len(narrator.calls) == 1
    messages = [r.getMessage() for r in _api_warnings(caplog)]
    # The store logs each side once (read miss, write skip) and never raises.
    assert len(messages) == 2
    assert all("statement timeout" in m for m in messages)
    assert "treating as a miss" in messages[0]
    assert "not cached" in messages[1]


# ---------------------------------------------------------------------------
# the pool's acquire timeout: a saturated pool is a miss
# ---------------------------------------------------------------------------


def test_a_pool_acquire_timeout_is_a_logged_miss_from_the_store(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _forbid_connect(monkeypatch)
    pool = _FakePool(borrow_error=PoolTimeout("couldn't get a connection after 2.00 sec"))
    cache = PostgresNarrationCache(_source(pool), prompt_version="persona-test")

    with caplog.at_level(logging.WARNING):
        assert cache.get("k") is None
        cache.set("k", CachedNarration(text="Lost.", contested=False))  # must not raise

    messages = [r.getMessage() for r in _api_warnings(caplog)]
    assert len(messages) == 2
    assert "treating as a miss" in messages[0]
    assert "couldn't get a connection" in messages[0]
    assert "not cached" in messages[1]


def test_a_pool_acquire_timeout_never_500s_the_verdict(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_connect(monkeypatch)
    pool = _FakePool(borrow_error=PoolTimeout("couldn't get a connection after 2.00 sec"))
    narrator = FakeNarrator([REAL_NARRATION])

    with _wired(PostgresNarrationCache(_source(pool), prompt_version=PROMPT_VERSION), narrator):
        response = client.post("/api/verdict/champion", json={"year": 2005})

    assert response.status_code == 200
    assert response.json()["narration"]["cached"] is False
    assert response.json()["narration"]["text"] == REAL_NARRATION


def test_a_non_database_error_from_the_pool_still_propagates() -> None:
    pool = _FakePool(borrow_error=RuntimeError("a programming bug"))
    cache = PostgresNarrationCache(_source(pool), prompt_version="persona-test")

    with pytest.raises(RuntimeError, match="programming bug"):
        cache.get("k")
    with pytest.raises(RuntimeError, match="programming bug"):
        cache.set("k", CachedNarration(text="x", contested=False))


# ---------------------------------------------------------------------------
# the pool's configuration
# ---------------------------------------------------------------------------


def _connect_kwargs(pool: CachePool) -> dict[str, Any]:
    """The keyword arguments the pool passes to every connect (a dict here:
    `build_cache_pool` never passes a callable)."""
    kwargs = pool.kwargs
    assert isinstance(kwargs, dict)
    return kwargs


def test_the_pool_is_small_bounded_and_times_out_fast() -> None:
    pool = build_cache_pool(FAKE_DSN)
    try:
        assert pool.closed  # built, not opened: nothing connected here
        assert pool.min_size == cache_module.POOL_MIN_SIZE
        assert pool.max_size == cache_module.POOL_MAX_SIZE
        assert 0 <= pool.min_size <= 1
        assert 1 <= pool.max_size <= 5
        assert pool.timeout == cache_module.POOL_ACQUIRE_TIMEOUT_SECONDS
        assert 0 < pool.timeout <= 5
        kwargs = _connect_kwargs(pool)
        assert kwargs["connect_timeout"] == cache_module.CONNECT_TIMEOUT_SECONDS
        assert kwargs["options"] == (f"-c statement_timeout={cache_module.STATEMENT_TIMEOUT_MS}")
        assert 0 < cache_module.STATEMENT_TIMEOUT_MS <= 5000
    finally:
        pool.close()


def test_the_statement_timeout_keeps_options_the_dsn_already_sets() -> None:
    """libpq takes one `options` string: a keyword argument replaces the
    DSN's own (the scratch-schema tests set `search_path` there, and a
    production DSN may set anything). The timeout is appended instead."""
    dsn = "postgresql://cache.invalid/persona?options=-c%20search_path%3Dscratch"
    pool = build_cache_pool(dsn)
    try:
        kwargs = _connect_kwargs(pool)
        options = kwargs["options"]
        assert "-c search_path=scratch" in options
        assert f"-c statement_timeout={cache_module.STATEMENT_TIMEOUT_MS}" in options
        # The merged value is what libpq sees once the kwargs override the DSN.
        assert isinstance(pool.conninfo, str)
        merged = conninfo_to_dict(pool.conninfo, **kwargs)
        assert merged["options"] == options
    finally:
        pool.close()


# ---------------------------------------------------------------------------
# api.deps hands out a store on the process's pool
# ---------------------------------------------------------------------------


def test_get_narration_cache_builds_its_store_on_the_installed_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_connect(monkeypatch)
    monkeypatch.setattr(deps_module, "APP_TEST_MODE", False)
    monkeypatch.setattr(deps_module, "DATABASE_URL", FAKE_DSN)
    pool = _FakePool()
    monkeypatch.setattr(deps_module, "_cache_pool", None)
    deps_module.install_cache_pool(_source(pool))

    first = deps_module.get_narration_cache()
    second = deps_module.get_narration_cache()
    first.set("a", CachedNarration(text="a", contested=False))
    second.set("b", CachedNarration(text="b", contested=False))

    assert isinstance(first, PostgresNarrationCache)
    assert pool.borrows == 2


def test_get_narration_cache_serves_uncached_when_no_pool_is_open(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """`DATABASE_URL` is set but the lifespan has not opened a pool (or has
    closed it): serve uncached, and say so, rather than 500 or connect."""
    _forbid_connect(monkeypatch)
    monkeypatch.setattr(deps_module, "APP_TEST_MODE", False)
    monkeypatch.setattr(deps_module, "DATABASE_URL", FAKE_DSN)
    monkeypatch.setattr(deps_module, "_cache_pool", None)

    with caplog.at_level(logging.WARNING):
        cache = deps_module.get_narration_cache()

    assert isinstance(cache, DisabledNarrationCache)
    warnings = _api_warnings(caplog)
    assert len(warnings) == 1
    assert "pool" in warnings[0].getMessage()


# ---------------------------------------------------------------------------
# the lifespan opens the pool and closes it
# ---------------------------------------------------------------------------


class _SchemaConn:
    def __enter__(self) -> _SchemaConn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_the_lifespan_opens_the_pool_and_closes_it_on_shutdown(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _FakePool()
    built_for: list[str] = []

    def _build(dsn: str) -> Any:
        built_for.append(dsn)
        return pool

    monkeypatch.setattr(main_module, "DATABASE_URL", FAKE_DSN)
    monkeypatch.setattr(main_module, "build_cache_pool", _build)
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _SchemaConn())
    monkeypatch.setattr(main_module, "ensure_schema", lambda conn: None)
    monkeypatch.setattr(deps_module, "_cache_pool", None)

    with client as started:
        assert started.get("/health").status_code == 200
        # Opened without waiting: an unreachable Postgres must not hold up startup.
        assert pool.opened == [False]
        assert pool.closed == 0
        assert deps_module.cache_pool() is pool

    assert built_for == [FAKE_DSN]
    assert pool.closed == 1
    assert deps_module.cache_pool() is None


def test_the_lifespan_opens_no_pool_without_database_url(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _build(dsn: str) -> Any:
        raise AssertionError("no DATABASE_URL, no pool")

    monkeypatch.setattr(main_module, "DATABASE_URL", "")
    monkeypatch.setattr(main_module, "build_cache_pool", _build)
    monkeypatch.setattr(deps_module, "_cache_pool", None)

    with client as started:
        assert started.get("/health").status_code == 200
        assert deps_module.cache_pool() is None


def test_a_pool_that_cannot_be_built_is_logged_and_the_app_still_serves(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A malformed `DATABASE_URL` was a logged startup warning before #207
    (`ensure_schema`'s connect failed with a `psycopg.Error`). Parsing it for
    the pool must not turn that into a crashed startup."""
    monkeypatch.setattr(main_module, "DATABASE_URL", "not a dsn = = =")
    monkeypatch.setattr(deps_module, "_cache_pool", None)

    with caplog.at_level(logging.WARNING), client as started:
        assert started.get("/health").status_code == 200
        assert deps_module.cache_pool() is None

    messages = [r.getMessage() for r in _api_warnings(caplog)]
    assert any("pool" in m for m in messages)
