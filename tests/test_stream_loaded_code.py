"""The gateway says which code it runs, and the doctor compares it with the plugin folder."""

from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any, List

import pytest

from chatlytics_hermes import loaded
from chatlytics_hermes import doctor as doctor_mod
from tests.test_setup_check import BASE_URL, _doctor, home  # noqa: F401
from tests.test_stream import FakeServer, _adapter, server  # noqa: F401


@pytest.fixture
def gateway(home: Path, monkeypatch: pytest.MonkeyPatch) -> List[Any]:  # noqa: F811
    """What hermes-agent says is the gateway's process, and a plugin folder with the code that runs here."""
    pid: List[Any] = [os.getpid()]
    monkeypatch.setattr(loaded, "_gateway_pid", lambda: pid[0])
    shutil.copytree(loaded.FOLDER, _folder(home), ignore=shutil.ignore_patterns("__pycache__"))
    return pid


def _folder(home: Path) -> Path:  # noqa: F811
    return home / "plugins" / "chatlytics" / "src" / "chatlytics_hermes"


def _new_commit(home: Path) -> None:  # noqa: F811
    with (_folder(home) / "lane.py").open("a", encoding="utf-8") as handle:
        handle.write("# changed\n")


def _report(home: Path) -> "tuple[int, str]":  # noqa: F811
    (home / ".env").write_text(f"CHATLYTICS_BOT_TOKEN=sk_bot_x\nCHATLYTICS_BASE_URL={BASE_URL}\n", "utf-8")
    code, report, _ = _doctor({"name": "Bot", "webhook_url": None})
    return code, report


def _line(home: Path) -> str:  # noqa: F811
    code, report = _report(home)
    assert code == 0
    [line] = [x for x in report.splitlines() if "code: " in x]
    return line


def test_the_same_code(home: Path, gateway: List[Any]) -> None:  # noqa: F811
    loaded.write_down()
    line = _line(home)
    assert line.startswith("PASS — code: the running gateway has the code of the plugin folder") and loaded.CHECKSUM in line


def test_a_pull_that_the_built_copy_does_not_have(home: Path, gateway: List[Any]) -> None:  # noqa: F811
    loaded.write_down()
    _new_commit(home)
    line = _line(home)
    assert line.startswith("WARN — code: the running gateway has code " + loaded.CHECKSUM)
    assert str(loaded.FOLDER) in line and "hermes plugins update chatlytics" in line and "restart" in line


def test_a_pull_without_a_restart(home: Path, gateway: List[Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(loaded, "FOLDER", _folder(home))
    loaded.write_down()
    _new_commit(home)
    line = _line(home)
    assert line.startswith("WARN — code: ") and "restart the gateway's whole process" in line and "plugins update" not in line


@pytest.mark.parametrize("wrote", [False, True])
def test_a_gateway_with_an_older_version_says_nothing(home: Path, gateway: List[Any], wrote: bool) -> None:  # noqa: F811
    if wrote:
        loaded.write_down()  # an earlier process did
    gateway[0] = 999_999
    assert _line(home).startswith("WARN — code: ") and "didn't say which code it runs" in _line(home)


def test_two_gateways_that_share_a_home(home: Path, gateway: List[Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    loaded.write_down()
    with monkeypatch.context() as other:  # with other code, in another container
        other.setattr(loaded.socket, "gethostname", lambda: "b.example")
        other.setattr(loaded, "CHECKSUM", "0" * 12)
        loaded.write_down()
        assert _line(home).startswith("WARN — code: the running gateway has code 000000000000")
    assert _line(home).startswith("PASS — code: the running gateway")


def test_the_files_of_processes_that_are_gone_go_too(home: Path, gateway: List[Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(loaded, "_pid_exists", lambda pid: pid != 11)
    gone, alive = home / loaded._name(11), home / loaded._name(12)
    elsewhere, old = home / "chatlytics-running-c-11.json", home / "chatlytics-running-d-11.json"
    for file in (gone, alive, elsewhere, old):
        file.write_text("{}")
    os.utime(old, (1, 1))
    loaded.write_down()
    assert [f.exists() for f in (gone, alive, elsewhere, old)] == [False, True, True, False]


def test_no_gateway_runs(home: Path, gateway: List[Any]) -> None:  # noqa: F811
    gateway[0] = None
    assert "No gateway has connected with it yet" in _line(home)
    loaded.write_down()
    assert _line(home).startswith("PASS — code: the last gateway that connected")


def test_without_the_files_there_is_nothing_to_say(home: Path) -> None:  # noqa: F811
    assert "code: " not in _report(home)[1]


@pytest.mark.parametrize("content", ["", "[]", "{}", "[" * 100_000])
def test_a_broken_file(home: Path, gateway: List[Any], content: str) -> None:  # noqa: F811
    (home / loaded._name(os.getpid())).write_text(content, "utf-8")
    assert _line(home).startswith("WARN — code: ")


def test_the_checksum(tmp_path: Path) -> None:
    (tmp_path / "b.py").write_bytes(b"x\r\ny\r\n")
    (tmp_path / "a.py").write_bytes(b"1\n")
    first = loaded.checksum(tmp_path)
    assert first == "661f26450cd4", "a gateway and a doctor of two versions must agree"
    (tmp_path / "b.py").write_bytes(b"x\ny\n")
    (tmp_path / "README.md").write_text("no code")
    assert loaded.checksum(tmp_path) == first
    (tmp_path / "b.py").rename(tmp_path / "c.py")
    assert loaded.checksum(tmp_path) != first
    assert loaded.checksum(tmp_path / "none") is None


async def test_the_gateway_writes_it_down_at_connect(
    server: FakeServer, gateway: List[Any], home: Path, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    a, _ = _adapter(server)
    with caplog.at_level(logging.INFO, logger="chatlytics_hermes.adapter"):
        await a.connect()
    assert f"this gateway runs the plugin {loaded.describe()}" in caplog.text
    await a.disconnect()
    stored = json.loads((home / loaded._name(os.getpid())).read_text("utf-8"))
    assert (stored["code"], stored["pid"], stored["folder"]) == (loaded.CHECKSUM, os.getpid(), str(loaded.FOLDER))


def test_the_log_line_names_the_code(caplog: pytest.LogCaptureFixture) -> None:
    from chatlytics_hermes import register

    class Ctx:
        def register_platform(self, **_kwargs: Any) -> None:
            pass

    with caplog.at_level(logging.INFO, logger="chatlytics_hermes.adapter"):
        register(Ctx())
    [line] = [r.getMessage() for r in caplog.records if "plugin registered" in r.getMessage()]
    assert f"code {loaded.CHECKSUM} from {loaded.FOLDER}" in line
    assert doctor_mod.loaded is loaded
