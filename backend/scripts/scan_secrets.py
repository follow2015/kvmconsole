#!/usr/bin/env python3
"""轻量凭证扫描（精简自 ipip scripts/scan-secrets.py）。"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    "dist",
    "build",
    "venv",
    "novnc",
}
VENV_PREFIX = ".venv"
SKIP_FILES = {"uv.lock", "package-lock.json", "pnpm-lock.yaml", "scan_secrets.py"}
SUFFIXES = {
    ".py",
    ".sh",
    ".md",
    ".yaml",
    ".yml",
    ".toml",
    ".json",
    ".ini",
    ".example",
    ".txt",
    ".mjs",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
}

ASSIGNMENT_RE = re.compile(
    r"""(?im)\b(token|password|passwd|secret|api[_-]?key|access[_-]?key)\b
        \s*[:=]\s*
        ["']?([A-Za-z0-9_\-]{12,})["']?""",
    re.X,
)
BEARER_RE = re.compile(r"(?i)authorization\s*[:=]\s*['\"]?token\s+([0-9a-f]{40})\b")
PEM_RE = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")

ALLOWED_VALUES = {
    "your-token-here",
    "changeme",
    "replace-me",
    "example-token",
    "placeholder",
    "test-secret-key-at-least-32-bytes-long-ok",
    "test-token",
    "dummy-token",
}


def iter_files() -> list[Path]:
    files: list[Path] = []
    for path in REPO.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS or part.startswith(VENV_PREFIX) for part in path.parts):
            continue
        if path.name in SKIP_FILES:
            continue
        if path.suffix not in SUFFIXES and not path.name.endswith(".env.example"):
            continue
        files.append(path)
    return files


def scan_text(text: str, label: str) -> list[str]:
    findings: list[str] = []
    text = "\n".join(
        line for line in text.splitlines() if "pragma: allow-secret-fixture" not in line
    )
    for match in ASSIGNMENT_RE.finditer(text):
        value = match.group(2)
        if value.lower() in ALLOWED_VALUES or set(value) <= {"x", "*", "0", "_", "-"}:
            continue
        findings.append(f"{label}: {match.group(1)} 疑似明文凭证")
    findings.extend(f"{label}: Authorization token 疑似明文凭证" for _ in BEARER_RE.finditer(text))
    findings.extend(f"{label}: PEM 私钥内容" for _ in PEM_RE.finditer(text))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="扫描仓库中的明文凭证")
    parser.add_argument("--self-test", action="store_true", help="验证扫描器能抓到违规样本")
    args = parser.parse_args(argv)

    if args.self_test:
        sample = 'api_key = "abcdefghijklmnopqrstuvwxyz123456"\n'
        if not scan_text(sample, "<self-test>"):
            print("自检失败：扫描器抓不到违规样本，判据已失效", file=sys.stderr)
            return 2
        print("OK：扫描器自检通过")
        return 0

    files = iter_files()
    if len(files) < 10:
        print(f"扫描面异常：只找到 {len(files)} 个文件", file=sys.stderr)
        return 2

    findings: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError, OSError:
            continue
        findings.extend(scan_text(text, path.relative_to(REPO).as_posix()))

    if findings:
        for finding in findings[:50]:
            print(finding, file=sys.stderr)
        return 1
    print(f"OK：扫描 {len(files)} 个文件，未发现明文凭证")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
