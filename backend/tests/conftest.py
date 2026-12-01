"""通用测试入口；不加载旧模型或外部服务。"""

import os
import pytest
from httpx import ASGITransport, AsyncClient


def _ensure_entry_point_or_exit() -> None:
    if os.environ.get("KVM_TEST_ENTRY", "").strip():
        return
    if os.environ.get("KVM_PYTEST_DIRECT", "").strip() in ("1", "true", "True", "yes"):
        return

    pytest.exit(
        "[entry-guard] 检测到裸跑 pytest —— 测试必须从 make 入口走。\n"
        "[entry-guard] 原因：lint / 契约 / 凭证 / 注册门禁全部挂在 make target 上，\n"
        "[entry-guard]       裸跑绕过的失败是静默的（测试照样绿，只是少了几道闸）。\n"
        "[entry-guard] 下一步（三选一）：\n"
        "[entry-guard]   1) 单文件/单用例：make test-one F=tests/xxx.py\n"
        "[entry-guard]   2) 整层：make test-fast / make test / make check-all\n"
        "[entry-guard]   3) 确需直调：KVM_PYTEST_DIRECT=1 python -m pytest …\n"
        "[entry-guard]      （这是显式声明，不是默认路径）",
        returncode=5,
    )


def pytest_configure(config):
    _ensure_entry_point_or_exit()


@pytest.fixture
async def client():
    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
