#!/usr/bin/env python3
"""轻量凭证扫描（精简自 ipip scripts/scan-secrets.py）。

命中形态（不做泛熵检测，避免把 commit SHA / uv.lock 哈希误报成密钥）：
1. ``token/password/secret/api_key = "值"`` 且值长度 >= 12；
2. ``Authorization: token <40位十六进制>``；
3. PEM 私钥头。

用法：
    python scripts/scan_secrets.py             # 扫描仓库
    python scripts/scan_secrets.py --self-test # 自检：注入违规样本验证判据有效
"""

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
    # vendored 第三方静态资源（noVNC 1.7.0）：源码里的 JS 变量名（如
    # `secret` 后跟赋值形态的 JS 变量名）会被判据误报。排除扫描由 manifest.json 的
    # SHA-256 校验门禁兜底（tests/test_console.py::test_novnc_assets_hashes），
    # 篡改 vendor 文件仍会被哈希门禁抓到，不是放任。
    "novnc",
}
# 虚拟环境目录按前缀排除：本仓叫 .venv314（不是 .venv），写死名单会漏。
# 漏了就会把 venv 里第三方库的源码（如 pip 的 auth.py）报成"明文凭证"，
# 门禁必红且与项目代码无关。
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
    # 前端源码也纳入（评审 M12）：此前 .mjs/.ts/.tsx 不在扫描面，硬编码口令漏网。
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

# 示例/占位值不算泄漏（必须显式登记，不能靠"看起来像占位"）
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
    # 显式豁免：脱敏/扫描测试里的合成样本，必须逐行标注理由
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
