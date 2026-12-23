"""#85: a cron job's tools run on the bot of the job's own profile.

The host binds no session profile for a cron job, so the plugin took the default profile's adapter: its bot
and its upload folders. The job's secret scope carries the home of its profile. These tests bind it, and the
session, with the host's own cron functions.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional

import pytest
from gateway import session_context as sc

from chatlytics_hermes import read_scope
from chatlytics_hermes.adapter import _LIVE_ADAPTERS, _make_tool_handler, _register_live_adapter, _unregister_live_adapter
from chatlytics_hermes.tools import chatlytics_send
from tests.test_live_registry import ALPHA_SESSION, BRAVO_SESSION, _misses, _profile_bot
from tests.test_trigger_context import PEER

secret_scope = pytest.importorskip("agent.secret_scope", reason="this host has no profile scopes")
scheduler = pytest.importorskip("cron.scheduler")
provider = pytest.importorskip("cron.scheduler_provider")
if not hasattr(scheduler, "_install_fire_secret_scope"):
    pytest.skip("this host binds a cron job's scope another way", allow_module_level=True)

pytestmark = pytest.mark.asyncio

PRIMARY_SESSION = "33333333_primary"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A gateway of the default profile, multiplexing, with two more profiles."""
    home = tmp_path / "hermes"
    for name in ("alpha", "bravo", "charlie"):
        (home / "profiles" / name).mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    before = secret_scope.is_multiplex_active()
    secret_scope.set_multiplex_active(True)
    yield home
    secret_scope.set_multiplex_active(before)


async def _in_job(home: Path, call: Any, **session: str) -> Any:
    """``call`` as a tool of a cron job of the profile at ``home``, in the context the host's ticker makes."""
    async def run() -> Any:
        sc.reset_session_vars()
        with provider._profile_cron_scope(home):
            tokens = scheduler._install_fire_secret_scope()
            session_tokens = sc.set_session_vars(platform="", chat_id="", chat_name="", **session)
            try:
                # The host runs the agent in a thread with a copy of this context.
                context = contextvars.copy_context()
                return await asyncio.to_thread(context.run, lambda: asyncio.run(call()))
            finally:
                sc.clear_session_vars(session_tokens)
                scheduler._reset_fire_secret_scope(tokens)

    return await asyncio.create_task(run())


def _bots(*names: str) -> Dict[str, Any]:
    sessions = {"default": PRIMARY_SESSION, "alpha": ALPHA_SESSION, "bravo": BRAVO_SESSION}
    return {name: _profile_bot(None if name == "default" else name, sessions[name]) for name in names}


def _send() -> Any:
    tool = _make_tool_handler(SimpleNamespace(), "chatlytics_send", chatlytics_send)
    return lambda: tool({"chatId": PEER, "text": "x"})


def _senders(bots: Dict[str, Any]) -> list:
    return [name for name, (_, hub, _) in bots.items() if hub.bodies]


@pytest.mark.parametrize("last", ["default", "alpha", "bravo"])
@pytest.mark.parametrize("job", ["default", "alpha", "bravo"])
async def test_a_jobs_tool_uses_its_own_profiles_bot(root: Path, job: str, last: str, caplog: Any) -> None:
    bots = _bots("default", "alpha", "bravo")
    _register_live_adapter(bots[last][0])
    caplog.set_level(logging.WARNING)
    out = await _in_job(root if job == "default" else root / "profiles" / job, _send())
    assert json.loads(out)["success"] is True
    assert _senders(bots) == [job]
    assert _misses(caplog) == []


async def test_a_jobs_upload_uses_its_own_profiles_folders(root: Path) -> None:
    bots = _bots("default", "alpha")
    seen: list = []

    async def _media(client: Any, adapter: Any = None) -> Dict[str, Any]:
        seen.append((client, adapter))
        return {"success": True}

    tool = _make_tool_handler(SimpleNamespace(), "chatlytics_send_image", _media)
    await _in_job(root / "profiles" / "alpha", lambda: tool({}))
    alpha = bots["alpha"][0]
    assert seen == [(alpha.client, alpha)]


@pytest.mark.parametrize("gone", [False, True])
async def test_a_job_of_a_profile_with_no_live_bot_is_refused(root: Path, gone: bool) -> None:
    bots = _bots("default", "alpha", "bravo")
    if gone:
        _unregister_live_adapter(bots["alpha"][0])
    out = await _in_job(root / "profiles" / ("alpha" if gone else "charlie"), _send())
    assert "not connected" in json.loads(out)["error"]
    assert _senders(bots) == []


async def test_a_job_of_the_default_profile_with_no_live_bot_is_refused(root: Path) -> None:
    bots = _bots("alpha", "bravo")
    out = await _in_job(root, _send())
    assert "not connected" in json.loads(out)["error"]
    assert _senders(bots) == []


async def test_a_job_with_a_home_that_names_no_profile_is_refused(root: Path, tmp_path: Path, caplog: Any) -> None:
    bots = _bots("default", "alpha")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    caplog.set_level(logging.WARNING)
    out = await _in_job(elsewhere, _send())
    assert "not connected" in json.loads(out)["error"]
    assert _senders(bots) == [] and len(_misses(caplog)) == 1


async def test_the_only_live_bot_still_serves_every_job(root: Path) -> None:
    bots = _bots("default")
    await _in_job(root / "profiles" / "alpha", _send())
    assert _senders(bots) == ["default"] and _LIVE_ADAPTERS["chatlytics"] is bots["default"][0]


@pytest.mark.parametrize(
    "session,expected",
    [({}, "alpha"), ({"profile": "bravo"}, "bravo"), ({"platform": "telegram"}, "")],
)
async def test_the_session_goes_before_the_secret_scope(root: Path, session: Dict[str, str], expected: str) -> None:
    def read() -> Optional[str]:
        sc.reset_session_vars()
        if session:
            sc.set_session_vars(**session)
        secret_scope.set_secret_scope({}, profile_home=str(root / "profiles" / "alpha"))
        return read_scope.tool_turn_profile()

    assert contextvars.copy_context().run(read) == expected


@pytest.mark.parametrize(
    "home,expected",
    [
        (".", ""),
        ("./", ""),
        ("profiles/alpha", "alpha"),
        ("profiles/alpha/", "alpha"),
        ("profiles/bravo/../alpha", "alpha"),
        ("profiles/linked", "linked"),
        ("profiles", None),
        ("profiles/alpha/sub", None),
        (None, None),
    ],
)
async def test_the_profile_of_a_scopes_home(root: Path, home: Optional[str], expected: Optional[str]) -> None:
    (root.parent / "other").mkdir()
    (root / "profiles" / "linked").symlink_to(root.parent / "other")

    def read() -> Optional[str]:
        secret_scope.set_secret_scope({}, profile_home=None if home is None else f"{root}/{home}")
        return read_scope._secret_scope_profile()

    assert contextvars.copy_context().run(read) == expected


async def test_a_gateway_started_as_a_named_profile_is_the_primary(root: Path, monkeypatch: Any) -> None:
    secret_scope.set_multiplex_active(False)
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "alpha"))
    secret_scope.set_multiplex_active(True)  # the host notes its own home here

    def read(home: Path) -> Optional[str]:
        secret_scope.set_secret_scope({}, profile_home=str(home))
        return read_scope._secret_scope_profile()

    assert contextvars.copy_context().run(read, root / "profiles" / "alpha") == ""
    assert contextvars.copy_context().run(read, root / "profiles" / "bravo") == "bravo"
    # The default profile's home has no name to go by, and it isn't this gateway's primary.
    assert contextvars.copy_context().run(read, root) is None


async def test_a_scope_with_no_home_doesnt_say_whose_it_is(root: Path) -> None:
    def read() -> Optional[str]:
        secret_scope.set_secret_scope({"A": "b"})
        return read_scope._secret_scope_profile()

    assert contextvars.copy_context().run(read) is None
