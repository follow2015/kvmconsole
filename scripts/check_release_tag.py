#!/usr/bin/env python3
"""check_release_tag.py — 发布前校验 git tag 与 pyproject 版本一致。"""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from pathlib import Path

EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_USAGE = 2

TAG_ENV = "GITHUB_REF_NAME"
TAG_ENV_FALLBACK = "GITEA_REF_NAME"
DEFAULT_PYPROJECT = "backend/pyproject.toml"


def read_version(pyproject: Path) -> str:
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"{pyproject} 不是合法 TOML：{exc}") from exc
    version = (data.get("project") or {}).get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"{pyproject} 里没有可用的 project.version（收到 {version!r}）")
    return version.strip()


def normalize_tag(tag: str) -> str:
    return tag[1:] if tag.startswith("v") else tag


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="校验 tag 与 pyproject 版本一致")
    parser.add_argument("--tag", default=None, help=f"默认取环境变量 {TAG_ENV}")
    parser.add_argument("--pyproject", default=DEFAULT_PYPROJECT)
    args = parser.parse_args(argv)

    raw_tag = (args.tag if args.tag is not None
               else os.environ.get(TAG_ENV) or os.environ.get(TAG_ENV_FALLBACK, ""))
    tag = raw_tag.strip()
    if not tag:
        print(
            f"错误：没有 tag —— --tag 未给出，{TAG_ENV}/{TAG_ENV_FALLBACK} 都是空的。",
            file=sys.stderr,
        )
        return EXIT_USAGE

    path = Path(args.pyproject)
    if not path.is_file():
        print(f"错误：找不到 {path}", file=sys.stderr)
        return EXIT_USAGE

    try:
        version = read_version(path)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return EXIT_USAGE

    if normalize_tag(tag) != version:
        print(
            f"❌ tag 「{tag}」与 {path} 的 version 「{version}」不一致。\n"
            f"   这样产出的是「名叫 {tag}、内容是 {version}」的包：装上去很难察觉，\n"
            f"   却让所有 issue 与回归都无法复现。\n"
            f"   修法：把 pyproject 的 version 改成 {normalize_tag(tag)}，或重新打 tag。",
            file=sys.stderr,
        )
        return EXIT_MISMATCH

    print(f"✅ 版本一致：{version}（tag {tag}）")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
