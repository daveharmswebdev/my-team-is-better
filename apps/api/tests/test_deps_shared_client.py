"""One Anthropic client per process (issue #207).

`get_narrator` used to build a `ClaudeNarrator()` -- and with it a fresh
`anthropic.Anthropic()`, its own HTTP connection pool and TLS handshakes --
on every verdict request, cache hits included (the narrator is a route
dependency, resolved before the cache is read). Now every resolution shares
the one client this process has, and so does the QB narrator built on it.

Nothing here sends a request: the narrators are only built and compared.
"""

from __future__ import annotations

import pytest

import api.deps as deps_module
from api.config import QB_NARRATOR_MODEL, TEAM_NARRATOR_MODEL
from api.persona.claude_client import ClaudeNarrator


@pytest.fixture
def production_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps_module, "APP_TEST_MODE", False)


def test_two_resolutions_of_the_narrator_share_one_anthropic_client(
    production_mode: None,
) -> None:
    first = deps_module.get_narrator()
    second = deps_module.get_narrator()

    assert isinstance(first, ClaudeNarrator)
    assert isinstance(second, ClaudeNarrator)
    assert first.client is second.client


def test_the_qb_narrator_shares_the_same_client(production_mode: None) -> None:
    team = deps_module.get_narrator()
    qb = deps_module.get_qb_narrator(deps_module.get_narrator())

    assert isinstance(team, ClaudeNarrator)
    assert isinstance(qb, ClaudeNarrator)
    assert qb.client is team.client
    # The QB narrator still runs on its own model (#463), unchanged by #207.
    assert qb.model == QB_NARRATOR_MODEL
    assert team.model == TEAM_NARRATOR_MODEL


def test_a_narrator_given_a_client_keeps_it() -> None:
    sentinel = object()
    narrator = ClaudeNarrator(sentinel, model="claude-haiku-4-5")  # type: ignore[arg-type]  # identity only, never called

    assert narrator.client is sentinel
