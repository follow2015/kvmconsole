"""日志门禁：防绕过统一日志与脱敏（对齐 ipip 的"可执行判据"思路）。"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests import repo_source

pytestmark = pytest.mark.smoke

ROOT = Path(__file__).resolve().parents[1]


def test_no_print_in_app():
    offenders: list[str] = []
    for path in repo_source.source_files("app"):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(repo_source.read(rel), filename=rel)
        offenders.extend(
            f"{rel}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "print"
        )
    assert not offenders, f"app/ 中出现 print：{offenders}"


def test_no_bare_logging_calls():
    offenders: list[str] = []
    for path in repo_source.source_files("app"):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("app/logging/"):
            continue
        tree = ast.parse(repo_source.read(rel), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in {
                "debug",
                "info",
                "warning",
                "error",
                "critical",
                "exception",
            }:
                base = func.value
                if isinstance(base, ast.Name) and base.id == "logging":
                    offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, f"出现 logging.* 裸调（应经 get_logger）：{offenders}"


REQUIRED_HANDLERS = {
    "biz_error_handler",
    "validation_error_handler",
    "db_error_handler",
    "unhandled_error_handler",
}


def _calls_named(node: ast.AST, name: str) -> bool:
    return any(
        isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == name
        for sub in ast.walk(node)
    )


def _registered_handlers(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_exception_handler"
            and len(node.args) >= 2
        ):
            handler = node.args[1]
            if isinstance(handler, ast.Name):
                names.add(handler.id)
            elif isinstance(handler, ast.Attribute):
                names.add(handler.attr)
    return names


def test_error_handlers_registered():
    registered = _registered_handlers(ast.parse(repo_source.read("app/main.py")))
    assert registered >= REQUIRED_HANDLERS, (
        f"main.py 未注册：{sorted(REQUIRED_HANDLERS - registered)}"
    )


def test_error_handler_registration_detector_self_check():
    fake = ast.parse(
        "from app.exceptions import biz_error_handler\n"
        "TEXT = 'biz_error_handler'\n"
        "app.add_exception_handler(Exception, other_handler)\n"
    )
    assert _registered_handlers(fake).isdisjoint({"biz_error_handler"})


def test_request_id_single_source():
    tree = ast.parse(repo_source.read("app/exceptions/handlers.py"))
    funcs = {
        n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "_request_id" in funcs, "缺少统一的 request_id 取值函数"
    rid_func = funcs["_request_id"]
    assert _calls_named(rid_func, "current_context"), "_request_id 未从上下文取值"
    assert _calls_named(rid_func, "new_request_id"), "_request_id 缺少兜底生成分支"
    offenders = [
        name
        for name, node in funcs.items()
        if name != "_request_id" and _calls_named(node, "new_request_id")
    ]
    assert not offenders, f"handler 自行生成 request_id（会与响应头/日志不一致）：{offenders}"


EXCLUDED_LOGGER_PREFIXES = ("app/logging/",)


def _bare_logger_calls(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        func = node.func if isinstance(node, ast.Call) else None
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "logging"
            and func.attr in ("getLogger", "Logger")
        ):
            found.append((node.lineno, f"logging.{func.attr}"))
    return found


def _logger_assignments(tree: ast.AST) -> list[tuple[int, ast.Call]]:
    found: list[tuple[int, ast.Call]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if any(n == "logger" or n.endswith("_logger") for n in names):
            found.append((node.lineno, node.value))
    return found


def _factory_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def test_logger_convergence():
    offenders: list[str] = []
    scanned = 0
    paths = repo_source.source_files("app")
    for path in paths:
        rel = path.relative_to(ROOT).as_posix()
        if any(rel.startswith(p) for p in EXCLUDED_LOGGER_PREFIXES):
            continue
        scanned += 1
        tree = ast.parse(repo_source.read(rel), filename=rel)
        for lineno, what in _bare_logger_calls(tree):
            offenders.append(f"{rel}:{lineno} -> {what}")
        for lineno, call in _logger_assignments(tree):
            if _factory_name(call) != "get_logger":
                offenders.append(f"{rel}:{lineno} -> {ast.unparse(call.func)}")
    expected = [
        p
        for p in (ROOT / "app").rglob("*.py")
        if "__pycache__" not in p.parts and "logging" not in p.parts
    ]
    min_scanned = len(expected)
    assert min_scanned > 0
    assert scanned == min_scanned, "日志扫描覆盖面不完整"
    assert scanned >= min_scanned, (
        f"日志收敛扫描面过小：{scanned} 个文件（期望 >={min_scanned}，判据可能空转）"
    )
    assert not offenders, "下列模块绕过统一 logger（脱敏 / 上下文注入失效）：\n  " + "\n  ".join(
        offenders
    )


def test_logger_convergence_predicate_has_teeth():
    bad = ast.parse("import logging\nlogger = logging.getLogger(__name__)\n")
    assert _bare_logger_calls(bad), "裸 logger 未被识别（门禁空转）"
    assert any(_factory_name(c) != "get_logger" for _, c in _logger_assignments(bad))

    ok = ast.parse(
        "# [WARN] 统一用 get_logger，不要写 logging.getLogger\nlogger = get_logger(__name__)\n"
    )
    assert not _bare_logger_calls(ok), "注释里的函数名被误判为违规"
    assert all(_factory_name(c) == "get_logger" for _, c in _logger_assignments(ok))
