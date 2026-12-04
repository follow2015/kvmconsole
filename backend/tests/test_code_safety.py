"""独立代码安全判据；旧领域门禁保留待接回。"""

import ast
import re
import unicodedata
from collections import defaultdict
from pathlib import Path
import pytest
from tests import repo_source

pytestmark = pytest.mark.smoke
ROOT = Path(__file__).resolve().parents[1]
HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def _py_tree(rel):
    return ast.parse(repo_source.read(rel))


def test_no_homoglyph_identifiers() -> None:
    bad: list[str] = []
    for path in repo_source.source_files("app"):
        rel = path.relative_to(ROOT).as_posix()
        tree = _py_tree(rel)
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Name):
                names.append(node.id)
            elif isinstance(node, ast.Attribute):
                names.append(node.attr)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(node.name)
            elif isinstance(node, ast.arg):
                names.append(node.arg)
            bad.extend(
                f"{rel}: {name!r}"
                for name in names
                if not name.isascii() or unicodedata.normalize("NFKC", name) != name
            )
    assert not bad, f"发现同形字/非 ASCII 标识符：{bad[:10]}"


def test_no_module_import_cycles() -> None:
    graph: dict[str, set[str]] = defaultdict(set)

    def module_name(path: Path) -> str:
        parts = path.relative_to(ROOT / "app").with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        return "app" + ("." + ".".join(parts) if parts else "")

    for path in repo_source.source_files("app"):
        rel = path.relative_to(ROOT).as_posix()
        src = module_name(path)
        for node in ast.walk(_py_tree(rel)):
            if isinstance(node, ast.ImportFrom) and node.module:
                if (node.module == "app" or node.module.startswith("app.")) and node.module != src:
                    graph[src].add(node.module)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if (alias.name == "app" or alias.name.startswith("app.")) and alias.name != src:
                        graph[src].add(alias.name)

    assert graph, "应用依赖图不应为空"

    cycles: list[list[str]] = []

    def find_cycle(start: str) -> list[str] | None:
        stack: list[tuple[str, list[str]]] = [(start, [start])]
        seen: set[str] = set()
        while stack:
            node, path = stack.pop()
            if node in path[:-1]:
                return path[path.index(node) :] + [node]
            if node in seen:
                continue
            seen.add(node)
            stack.extend((nxt, path + [nxt]) for nxt in sorted(graph.get(node, ())))
        return None

    for node in sorted(graph):
        cycle = find_cycle(node)
        if cycle:
            cycles.append(cycle)
    assert not cycles, f"发现 import 环：{cycles[:3]}"


def test_no_broad_except_before_specific() -> None:
    deaths: list[str] = []
    for path in repo_source.source_files("app"):
        rel = path.relative_to(ROOT).as_posix()
        for node in ast.walk(_py_tree(rel)):
            if not isinstance(node, ast.Try):
                continue
            broad_seen = False
            for handler in node.handlers:
                exc = handler.type
                name = ""
                if isinstance(exc, ast.Name):
                    name = exc.id
                elif isinstance(exc, ast.Attribute):
                    name = exc.attr
                if name in {"Exception", "BaseException"}:
                    broad_seen = True
                elif broad_seen and name:
                    deaths.append(f"{rel}:{handler.lineno} {name} 位于宽捕获之后")
    assert not deaths, f"不可达的异常处理器：{deaths}"


def test_5xx_never_echoes_raw_exception() -> None:
    rel = "app/exceptions/handlers.py"
    tree = _py_tree(rel)
    debug_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.IfExp)) and "debug" in ast.dump(node.test):
            body = node.body if isinstance(node, ast.If) else [node.body]
            for branch in body:
                for child in ast.walk(branch):
                    debug_lines.add(getattr(child, "lineno", node.lineno))

    raw_lines = {
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "str"
        and node.args
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "exc"
    }
    assert raw_lines, "未发现 str(exc)（判据可能已失效）"
    leaked = raw_lines - debug_lines
    assert not leaked, f"5xx 响应可能在非 debug 分支回显异常原文：行 {sorted(leaked)}"


def test_no_duplicate_api_routes() -> None:
    seen: dict[tuple[str, str], str] = {}
    total = 0
    for path in repo_source.source_files("app/api"):
        if path.stem == "__init__":
            continue
        rel = path.relative_to(ROOT).as_posix()
        tree = _py_tree(rel)
        prefix = ""
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not any(isinstance(t, ast.Name) and t.id == "router" for t in node.targets):
                continue
            if isinstance(node.value, ast.Call):
                for kw in node.value.keywords:
                    if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                        prefix = str(kw.value.value)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for deco in node.decorator_list:
                if not (isinstance(deco, ast.Call) and isinstance(deco.func, ast.Attribute)):
                    continue
                methods = {deco.func.attr.upper()}
                if deco.func.attr == "api_route":
                    methods = set()
                    for kw in deco.keywords:
                        if kw.arg != "methods" or not isinstance(
                            kw.value, (ast.List, ast.Tuple, ast.Set)
                        ):
                            continue
                        methods.update(
                            element.value.upper()
                            for element in kw.value.elts
                            if isinstance(element, ast.Constant) and isinstance(element.value, str)
                        )
                methods &= HTTP_METHODS
                if not methods or not deco.args or not isinstance(deco.args[0], ast.Constant):
                    continue
                path = prefix + str(deco.args[0].value)
                for method in sorted(methods):
                    key = (path, method)
                    total += 1
                    assert key not in seen, f"路由冲突 {key}: {seen.get(key)} vs {rel}"
                    seen[key] = rel
    assert total >= 10, f"只扫描到 {total} 条路由（覆盖面失效）"


def test_alembic_revision_chain_sane() -> None:
    revisions: set[str] = set()
    downs: set[str] = set()
    for path in (ROOT / "alembic" / "versions").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        rev = re.search(r"(?m)^revision\s*=\s*['\"]([^'\"]+)", text)
        assert rev, f"{path.name} 缺少 revision"
        assert rev.group(1) not in revisions, f"重复 revision：{rev.group(1)}"
        revisions.add(rev.group(1))
        down = re.search(r"(?m)^down_revision\s*=\s*(.*)$", text)
        if down:
            expr = ast.parse(down.group(1).strip(), mode="eval").body
            if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                downs.add(expr.value)
            elif isinstance(expr, (ast.Tuple, ast.List)):
                downs.update(
                    element.value
                    for element in expr.elts
                    if isinstance(element, ast.Constant) and isinstance(element.value, str)
                )
    assert revisions, "未发现任何迁移（覆盖面失效）"
    heads = revisions - downs
    assert len(heads) == 1, f"迁移链应只有一个 head，实际为：{sorted(heads)}"


def test_biz_error_codes_unique() -> None:
    seen: dict[int, str] = {}
    total = 0
    tree = _py_tree("app/core/errors.py")
    for node in tree.body:
        if (
            not isinstance(node, ast.Assign)
            or len(node.targets) != 1
            or not isinstance(node.targets[0], ast.Name)
            or not isinstance(node.value, ast.Tuple)
            or not node.value.elts
        ):
            continue
        code = node.value.elts[0]
        if not isinstance(code, ast.Constant) or not isinstance(code.value, int):
            continue
        name = node.targets[0].id
        total += 1
        assert code.value not in seen, f"错误码 {code.value} 重复：{seen[code.value]} vs {name}"
        seen[code.value] = name
    assert total >= 30, f"只扫描到 {total} 个错误码（覆盖面失效）"
