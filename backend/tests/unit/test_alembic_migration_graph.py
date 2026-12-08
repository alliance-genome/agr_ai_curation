"""Regression checks for the Alembic revision graph."""

from __future__ import annotations

import ast
import sys
from collections import defaultdict
from pathlib import Path

import pytest

from alembic.config import Config
from alembic.script import ScriptDirectory


BACKEND_DIR = Path(__file__).resolve().parents[2]
VERSIONS_DIR = BACKEND_DIR / "alembic" / "versions"


def _literal_assignment(module: ast.Module, name: str) -> object:
    for node in module.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
                return ast.literal_eval(node.value)
        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name:
                if node.value is None:
                    return None
                return ast.literal_eval(node.value)
    raise KeyError(name)


def _load_revision_graph() -> tuple[dict[str, tuple[str, object]], dict[str, set[str]]]:
    revisions: dict[str, tuple[str, object]] = {}
    children: dict[str, set[str]] = defaultdict(set)

    for path in VERSIONS_DIR.glob("*.py"):
        text = path.read_text()
        module = ast.parse(text, filename=str(path))
        try:
            revision = _literal_assignment(module, "revision")
        except KeyError:
            continue
        try:
            down_revision = _literal_assignment(module, "down_revision")
        except KeyError:
            down_revision = None
        assert isinstance(revision, str)
        assert down_revision is None or isinstance(down_revision, str | tuple)
        if isinstance(down_revision, tuple):
            assert all(isinstance(parent, str) for parent in down_revision)

        assert revision not in revisions, (
            f"duplicate Alembic revision {revision!r}: "
            f"{revisions[revision][0]} and {path.name}"
        )
        revisions[revision] = (path.name, down_revision)

        if isinstance(down_revision, tuple):
            for parent in down_revision:
                children[parent].add(revision)
        elif down_revision is not None:
            children[down_revision].add(revision)

    return revisions, children


def test_alembic_revision_graph_has_single_head():
    revisions, children = _load_revision_graph()

    heads = sorted(revision for revision in revisions if revision not in children)

    assert heads == ["a9c4e7f2b1d0"]


def test_alembic_revision_graph_rejects_duplicate_revision_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    for name in ("first.py", "second.py"):
        (tmp_path / name).write_text(
            'revision = "duplicate"\ndown_revision = None\n'
        )
    monkeypatch.setattr(sys.modules[__name__], "VERSIONS_DIR", tmp_path)

    with pytest.raises(
        AssertionError,
        match=r"duplicate Alembic revision 'duplicate': .* and .*",
    ):
        _load_revision_graph()


def test_supported_head_includes_both_retired_attachment_repairs():
    from alembic.script import ScriptDirectory

    # Loading the actual script graph also resolves historical helper imports.
    scripts = ScriptDirectory(str(VERSIONS_DIR.parent))
    revisions = {item.revision for item in scripts.walk_revisions()}
    assert {"e2f3a4b5c6d7", "i6j7k8l9m0n1"} <= revisions
    upgrade = {item.revision for item in scripts.iterate_revisions("heads", "e2f3a4b5c6d7")}
    assert "i6j7k8l9m0n1" in upgrade


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        (
            "7c9e2a4b6d80",
            {
                "3cea536116c6", "fd396e8286ab", "314e1a470941",
                "i6d7e8f9a0b1", "j7e8f9a0b1c2", "k8f9a0b1c2d3",
                "l9a0b1c2d3e4", "m0b1c2d3e4f5", "n1c2d3e4f5a6",
                "o2d3e4f5a6b7", "p3e4f5a6b7c8", "f54e2c6f6848", "7b3168a940de",
            },
        ),
        (
            "p3e4f5a6b7c8",
            {
                "e2f3a4b5c6e8", "f3a4b5c6d7e8", "g4b5c6d7e8f9",
                "h5c6d7e8f9a0", "i6j7k8l9m0n1", "j7k8l9m0n1o2",
                "k8l9m0n1o2p3", "l9m0n1o2p3q4", "m0n1o2p3q4r5",
                "n0o1p2q3r4s5", "7c9e2a4b6d80", "f54e2c6f6848", "7b3168a940de",
            },
        ),
    ],
)
def test_convergence_runs_only_the_missing_parent_branch(start, expected):
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory(str(VERSIONS_DIR.parent))
    upgrade = {
        # Match Alembic command.upgrade, including the other merge branch.
        item.revision for item in scripts.iterate_revisions("heads", start, implicit_base=True)
    }
    assert upgrade == expected | {"f2a6b7c8d9e0", "a3b7c8d9e0f1", "b4c8d9e0f1a2", "c5d9e0f1a2b3", "d6e0f1a2b3c4", "e7f1a2b3c4d5", "f8a2b3c4d5e6", "a9b3c4d5e6f7", "b0c4d5e6f7a8", "c1d5e6f7a8b9", "d2e6f7a8b9c0", "e3f7a9b1c2d4", "f4a8b0c2d3e5", "a2b3c4d5e6f7", "b5c6d7e8f9a0", "a9b8c7d6e5f4", "c6d7e8f9a0b1", "d7e8f9a0b1c2", "a1460f6b2c3d", "b1460f8e9a0c", "d1460fa1b2c3", "c1460f9a0b1d", "e1343a1b2c3d", "f1649a1b2c3d", "f2008a1b2c3d", "f2241a1b2c3d", "f2132a1b2c3d", "f2133a1b2c3d", "f2247a1b2c3d", "f2230a1b2c3d", "f1861a1b2c3d", "f1296a1b2c3d", "b7e3a91c4d2e", "a9c4e7f2b1d0"} | {"8c4279ba51ef", "q4f5a6b7c8d9", "r5a6b7c8d9e0", "s6t7u8v9w0x1", "92a22b250925", "a31c05e0925a", "b42c05e0925b", "c53c05e0925c", "d64c05e0925d", "e75c05e0926e", "f86c05e0926f", "a97c05e0926a", "b08d16f1037b", "b09c1d2e3f4a", "s6b7c8d9e0f1", "t7c8d9e0f1a2", "u8d9e0f1a2b3", "a7f1c2e3d4b5", "b8a2d3f4e5c6", "b8f2c3d4e5a6", "c9d3e4f5a6b7", "c9b3e4f5a6d7", "d0e4f5a6b7c8", "e1f5a6b7c8d9"}

def test_alembic_script_directory_resolves_exactly_one_head():
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    script = ScriptDirectory.from_config(config)

    assert script.get_heads() == ["a9c4e7f2b1d0"]


@pytest.mark.parametrize("start", ["8c4279ba51ef", "s6t7u8v9w0x1"])
def test_v0922_convergence_reaches_head_from_each_deployed_branch(start):
    scripts = ScriptDirectory(str(VERSIONS_DIR.parent))
    upgrade = {item.revision for item in scripts.iterate_revisions("heads", start, implicit_base=True)}
    assert "92a22b250925" in upgrade
    assert start not in upgrade


@pytest.mark.parametrize(("start", "expected"), [
    ("c9d3e4f5a6b7", {"c9b3e4f5a6d7", "d0e4f5a6b7c8", "e1f5a6b7c8d9"}),
    ("c9b3e4f5a6d7", {"b8f2c3d4e5a6", "c9d3e4f5a6b7", "d0e4f5a6b7c8", "e1f5a6b7c8d9"}),
])
def test_v0107_convergence_applies_only_missing_branch(start, expected):
    scripts = ScriptDirectory(str(VERSIONS_DIR.parent))
    assert {r.revision for r in scripts.iterate_revisions("heads", start, implicit_base=True)} == expected | {"f2a6b7c8d9e0", "a3b7c8d9e0f1", "b4c8d9e0f1a2", "c5d9e0f1a2b3", "d6e0f1a2b3c4", "e7f1a2b3c4d5", "f8a2b3c4d5e6", "a9b3c4d5e6f7", "b0c4d5e6f7a8", "c1d5e6f7a8b9", "d2e6f7a8b9c0", "e3f7a9b1c2d4", "f4a8b0c2d3e5", "a2b3c4d5e6f7", "b5c6d7e8f9a0", "a9b8c7d6e5f4", "c6d7e8f9a0b1", "d7e8f9a0b1c2", "a1460f6b2c3d", "b1460f8e9a0c", "d1460fa1b2c3", "c1460f9a0b1d", "e1343a1b2c3d", "f1649a1b2c3d", "f2008a1b2c3d", "f2241a1b2c3d", "f2132a1b2c3d", "f2133a1b2c3d", "f2247a1b2c3d", "f2230a1b2c3d", "f1861a1b2c3d", "f1296a1b2c3d", "b7e3a91c4d2e", "a9c4e7f2b1d0"}
