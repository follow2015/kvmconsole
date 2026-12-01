"""全仓源码扫描的唯一读盘入口（对齐 ipip tests/repo_source.py）。"""

from __future__ import annotations

import functools
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@functools.lru_cache(maxsize=1)
def source_files(subdir: str, suffix: str = ".py") -> tuple[Path, ...]:
    base = ROOT / subdir
    if not base.exists():
        return ()
    return tuple(sorted(p for p in base.rglob(f"*{suffix}") if "__pycache__" not in p.parts))


@functools.cache
def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def clear_cache() -> None:
    source_files.cache_clear()
    read.cache_clear()
