"""plugin.yaml (manifest v2) must not drift from what the code registers (#53).

``hermes plugins validate`` fails when registered tools differ from ``provides_tools`` and
``hermes plugins doctor`` reports hook drift, so this test makes the same comparison offline.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from chatlytics_hermes import read_scope
from chatlytics_hermes._version import __version__
from chatlytics_hermes.tools import TOOLS

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = yaml.safe_load((ROOT / "plugin.yaml").read_text("utf-8"))


def test_manifest_v2_header():
    assert MANIFEST["manifest_version"] == 2
    assert isinstance(MANIFEST["api_version"], int)
    assert MANIFEST["kind"] == "platform"
    assert MANIFEST["license"] == "MIT"
    assert MANIFEST["homepage"].startswith("https://github.com/omernesh/chatlytics-hermes")
    assert MANIFEST["requires_hermes"].startswith(">=0.14")


def test_provides_tools_is_exactly_the_registered_tools():
    registered = [name for name, _schema, _handler in TOOLS]
    assert len(registered) == len(set(registered)), "duplicate tool name in TOOLS"
    assert sorted(MANIFEST["provides_tools"]) == sorted(registered)


def test_provides_hooks_is_exactly_the_registered_hooks():
    class Ctx:
        def __init__(self):
            self.hooks = []

        def register_hook(self, name, _callback):
            self.hooks.append(name)

    ctx = Ctx()
    read_scope.register_scope(ctx)
    # Names, as the host's validator compares them: one hook can have two callbacks.
    assert sorted(MANIFEST["provides_hooks"]) == sorted(set(ctx.hooks))


def test_provides_middleware_is_exactly_the_registered_middleware():
    from chatlytics_hermes import memory_strip

    class Ctx:
        def __init__(self):
            self.middleware = []

        def register_middleware(self, name, _callback):
            self.middleware.append(name)

    ctx = Ctx()
    memory_strip.register_strip(ctx)
    assert sorted(MANIFEST["provides_middleware"]) == sorted(ctx.middleware)


def test_version_matches_the_package():
    assert str(MANIFEST["version"]) == __version__


def test_python_dependencies_mirror_pyproject():
    text = (ROOT / "pyproject.toml").read_text("utf-8")
    block = re.search(r"^dependencies = \[(.*?)\]", text, re.S | re.M).group(1)
    declared = re.findall(r'"([^"]+)"', block)
    assert sorted(MANIFEST["python_dependencies"]) == sorted(declared)
    assert not any("hermes-agent" in d for d in MANIFEST["python_dependencies"])  # #4


def test_requires_env_lists_names_only():
    names = [e["name"] if isinstance(e, dict) else e for e in MANIFEST["requires_env"]]
    assert names == ["CHATLYTICS_BOT_TOKEN"]
    for entry in MANIFEST["requires_env"] + MANIFEST["optional_env"]:
        assert "value" not in entry and "default" not in entry



def test_doc_banners_match_the_real_version():
    for path in sorted((ROOT / "docs").glob("*.md")):
        banner = re.search(r"Applies to plugin \*\*v([\d.]+)\*\*", path.read_text("utf-8"))
        if path.name == "install.md":
            assert banner, path.name
        if banner:
            assert banner.group(1) == __version__, path.name


def test_install_docs_follow_the_official_flow():
    for doc in ("docs/install.md", "README.md"):
        text = (ROOT / doc).read_text("utf-8")
        assert "hermes plugins update" in text and "check-updates" in text and "--ref" in text
    install = (ROOT / "docs" / "install.md").read_text("utf-8")
    assert "git pull" not in install.split("## 5.")[0]
    assert "--yes-deps" in install
    # --yes only applies to a nameless `update` (host plugins_cmd.py), so no "update <name> --yes"
    assert not re.search(r"update chatlytics\s+--yes|update chatlytics.*add --yes", (ROOT / "README.md").read_text("utf-8"))
