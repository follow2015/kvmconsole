#!/usr/bin/env python3
"""strip-comments.py — 交付态注释剥离器。"""
from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from pathlib import Path

_KEEP_PY_COMMENT = re.compile(
    r"^#!"
    r"|^#\s*(?:-\*-\s*)?coding[:=]"
    r"|^#\s*(?:noqa|type:\s*ignore|pragma:|pylint:|fmt:|ruff:|isort:|mypy:|pyright:)"
)
_KEEP_JS_LINE = re.compile(
    r"^\s*///"
    r"|^\s*//\s*(?:eslint|prettier-ignore|@ts-|@jsx|@license|@preserve|@copyright|biome-ignore)"
)
_KEEP_JS_BLOCK = re.compile(
    r"eslint|@ts-|@jsx|@license|@preserve|@copyright|prettier-ignore|biome-ignore"
)

_OPAQUE_EXTS = {
    ".md", ".json", ".yml", ".yaml", ".toml", ".lock", ".txt", ".ini", ".cfg",
    ".sh", ".sql", ".example", ".service", ".timer",
}
_JS_EXTS = {".js", ".cjs", ".mjs", ".ts", ".tsx"}


def _eol(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n"):
        return "\n"
    return ""


def _indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _docstring_expr(node: ast.AST) -> ast.Expr | None:
    body = getattr(node, "body", None)
    if not body:
        return None
    first = body[0]
    if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)):
        return first
    return None


def _module_contract_line(text: str) -> str:
    return next((s.strip() for s in text.splitlines() if s.strip()), "")


def _emit_oneline_docstring(text: str, indent: str, eol: str) -> str:
    if '"""' not in text:
        quote = '"""'
    elif "'''" not in text:
        quote = "'''"
    else:
        return f"{indent}# {text}{eol}"
    return f"{indent}{quote}{text}{quote}{eol}"


def _strip_python(text: str) -> str:
    lines = text.splitlines(keepends=True)
    try:
        tree = ast.parse(text)
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (SyntaxError, tokenize.TokenError, ValueError):
        return text

    drop: set[int] = set()
    rewrite: dict[int, str] = {}
    insert_after: dict[int, list[str]] = {}

    module_doc = _docstring_expr(tree)
    if module_doc is not None:
        head = lines[module_doc.lineno - 1]
        for ln in range(module_doc.lineno, module_doc.end_lineno + 1):
            drop.add(ln)
        rewrite[module_doc.lineno] = _emit_oneline_docstring(
            _module_contract_line(module_doc.value.value), _indent_of(head), _eol(head)
        )

    for node in ast.walk(tree):
        if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        doc = _docstring_expr(node)
        if doc is None or doc.lineno == node.lineno:
            continue
        head = lines[doc.lineno - 1]
        for ln in range(doc.lineno, doc.end_lineno + 1):
            drop.add(ln)
        if len(node.body) == 1:
            insert_after.setdefault(doc.end_lineno, []).append(
                f"{_indent_of(head)}pass{_eol(head)}"
            )

    for tok in tokens:
        if tok.type != tokenize.COMMENT or _KEEP_PY_COMMENT.match(tok.string):
            continue
        row, col = tok.start
        if row in rewrite or row in drop:
            continue
        if not lines[row - 1][:col].strip():
            drop.add(row)
        else:
            rewrite[row] = lines[row - 1][:col].rstrip() + _eol(lines[row - 1])

    out: list[str] = []
    for idx, line in enumerate(lines, start=1):
        if idx in rewrite:
            out.append(rewrite[idx])
        elif idx not in drop:
            out.append(line)
        out.extend(insert_after.get(idx, []))
    return "".join(out)


def _strip_js(text: str) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        cur = lines[i]
        if cur.lstrip().startswith("/*"):
            block = [cur]
            j = i
            while "*/" not in lines[j] and j + 1 < len(lines):
                j += 1
                block.append(lines[j])
            if _KEEP_JS_BLOCK.search("".join(block)):
                out.extend(block)
            i = j + 1
            continue
        if cur.lstrip().startswith("//") and not _KEEP_JS_LINE.match(cur):
            i += 1
            continue
        out.append(cur)
        i += 1
    return "".join(out)


def strip_text(text: str, ext: str) -> str:
    if ext in _OPAQUE_EXTS:
        return text
    if ext == ".py":
        return _strip_python(text)
    if ext in _JS_EXTS:
        return _strip_js(text)
    return text


def strip_file(path: Path) -> str:
    return strip_text(path.read_text(encoding="utf-8"), path.suffix.lower())


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("用法: strip-comments.py <file>   # 剥离结果输出到 stdout", file=sys.stderr)
        return 2
    sys.stdout.write(strip_file(Path(args[0])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
