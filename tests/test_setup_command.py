"""`hermes chatlytics setup` (issues #107 and #109), and docs that match the plugin (#110)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, List

import httpx
import pytest
import respx
import yaml

from tests.test_media import BASE_URL
from tests.test_setup_check import home  # noqa: F401

pytest.importorskip("hermes_cli.config")
from chatlytics_hermes.setup import owner_ids, setup  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _run(home: Path, *answers: str, secret: str = "sk_bot_new", me: Any = None) -> "tuple[int, str]":  # noqa: F811
    lines: List[str] = []
    left = list(answers)

    def ask(_prompt: str) -> str:
        if not left:
            raise EOFError
        return left.pop(0)

    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/health").mock(return_value=httpx.Response(200, json={}))
        router.get("/api/v1/bot/me").mock(return_value=me or httpx.Response(200, json={"name": "Bot", "webhook_url": None}))
        router.get("/api/v1/bot/stream").mock(return_value=httpx.Response(426))
        code = setup(ask, lambda _p: secret, lines.append)
    return code, "\n".join(lines)


def _env(home: Path) -> str:  # noqa: F811
    return (home / ".env").read_text()


@pytest.fixture
def new(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:  # noqa: F811
    (home / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\n")
    monkeypatch.setenv("CHATLYTICS_BASE_URL", BASE_URL)
    yield home
    import os

    for name in ("CHATLYTICS_BOT_TOKEN", "CHATLYTICS_INBOUND_MODE"):
        os.environ.pop(name, None)  # the host's save_env_value sets them for this process too


def test_a_new_bot_gets_pull_mode_a_token_and_an_owner(new: Path) -> None:
    code, said = _run(new, "+1 (555) 000-1111, 123456789012345@lid", "y")
    assert code == 0, said
    assert "CHATLYTICS_BOT_TOKEN=sk_bot_new" in _env(new) and "CHATLYTICS_INBOUND_MODE=longpoll" in _env(new)
    extra = yaml.safe_load((new / "config.yaml").read_text())["platforms"]["chatlytics"]["extra"]
    assert extra["allow_admin_from"] == "15550001111@c.us,123456789012345@lid"
    from chatlytics_hermes.owner import is_owner

    assert is_owner("15550001111@c.us", "dm", extra) and is_owner("123456789012345@lid", "dm", extra)
    assert "sk_bot_new" not in said and "WARN" not in said
    assert "hermes config set approvals.timeout 300" in said and "approvals" not in (new / "config.yaml").read_text()


def test_running_it_again_changes_nothing(new: Path) -> None:
    _run(new, "15550001111", "yes")
    before = (_env(new), (new / "config.yaml").read_text())
    code, said = _run(new)  # it has nothing to ask
    assert code == 0 and said.count("already set") == 3
    assert (_env(new), (new / "config.yaml").read_text()) == before


@pytest.mark.parametrize("me", [
    httpx.Response(200, json={"name": "Bot", "webhook_url": "https://gw.example/chatlytics/webhook"}),
    httpx.Response(200, json={"name": "an older server doesn't say"}),
    httpx.Response(401, json={"error": "bot_token_required"}),
    httpx.Response(502, text="<html>"),
])
def test_a_bot_that_may_use_a_webhook_keeps_its_mode(new: Path, me: httpx.Response) -> None:
    _run(new, "", me=me)
    assert "INBOUND_MODE" not in _env(new)


def test_a_working_gateway_is_only_switched_after_a_yes(new: Path) -> None:
    (new / ".env").write_text(f"CHATLYTICS_BASE_URL={BASE_URL}\nCHATLYTICS_BOT_TOKEN=sk_bot_old\n")
    for no in ("", "n", "longpoll"):
        code, said = _run(new, no, "")
        assert code == 0 and "If it already receives messages, answer no" in said and "For a new bot, answer yes" in said
        assert "INBOUND_MODE" not in _env(new)
    _run(new, "y", "")
    assert "CHATLYTICS_INBOUND_MODE=longpoll" in _env(new)


def test_the_owner_is_shown_and_saved_only_after_a_yes(new: Path) -> None:
    asked: List[str] = []
    answers = iter(["5550001111", ""])
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.route().mock(return_value=httpx.Response(200, json={"webhook_url": None}))
        setup(lambda q: asked.append(q) or next(answers), lambda _p: "sk_bot_new", lambda _l: None)
    assert "+5550001111 becomes the owner" in asked[1]  # no country code: the "+" shows the mistake
    config = new / "config.yaml"
    assert not config.exists() or "allow_admin_from" not in config.read_text()


def test_what_isnt_a_bot_token_is_not_saved(new: Path) -> None:
    code, _ = _run(new, secret="my password")
    assert code == 1 and "password" not in _env(new) and "BOT_TOKEN" not in _env(new)


def test_without_a_terminal_it_stops_with_an_explanation(new: Path) -> None:
    code, said = _run(new)
    assert code == 1 and "Run it in a terminal" in said


@pytest.mark.parametrize(("typed", "ids"), [
    ("", []), ("15550001111", ["15550001111@c.us"]), ("+1 555-000-1111", ["15550001111@c.us"]),
    ("123456789012345@LID", ["123456789012345@lid"]), ("0501234567", None), ("5550001", None), ("1555000111122223", None), ("1234567@c.us", None), ("me", None), ("120363000000000000@g.us", None),
])
def test_owner_ids(typed: str, ids: Any) -> None:
    assert owner_ids(typed) == ids


# --- the docs ---

MANIFEST = yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
SETUP_DOCS = ["README.md", "after-install.md", "docs/install.md", "docs/configuration.md", "docs/features.md",
              "docs/troubleshooting.md", "docs/BETA-INSTALL.md"]


def test_the_docs_name_this_version_and_number_of_tools() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"**Stable v{MANIFEST['version']}.**" in readme
    assert f"plugin **v{MANIFEST['version']}**" in (ROOT / "docs/install.md").read_text(encoding="utf-8")
    counts = set(re.findall(r"\*?\*?(\S+) (?:Hermes )?tools(?: are registered|, the full)", readme))
    assert counts == {str(len(MANIFEST["provides_tools"]))}


@pytest.mark.parametrize("name", SETUP_DOCS)
def test_the_docs_dont_contradict_the_plugin(name: str) -> None:
    text = (ROOT / name).read_text(encoding="utf-8")
    assert not re.search(r"hermes-agent>=[\d.]+,<", text), "plugin.yaml has no upper limit"
    assert "/api/v1/upload" not in text, "the server has no such route"
    assert "export CHATLYTICS_BOT_TOKEN" not in text, "it doesn't reach a gateway that runs as a service"
    assert not re.search(r"removed\s+in\s+(plugin\s+)?v5\.0", text), "it is still there"
