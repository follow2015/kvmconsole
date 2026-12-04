"""Detect whether a dev-only fixture is present before a gate reads it."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def has(path: str) -> bool:
    return (ROOT / path).exists()


def dev_only_tree() -> bool:
    return (
        (ROOT / "scripts" / "sync_to_deploy.py").is_file()
        and (ROOT.parent / ".gitea" / "hooks" / "pre-commit").is_file()
        and (ROOT.parent / "archive").is_dir()
    )


def dev_ci_workflow() -> bool:
    path = ROOT / ".gitea" / "workflows" / "ci.yml"
    if not path.is_file():
        return False
    return "deadsnakes" in path.read_text(encoding="utf-8")
