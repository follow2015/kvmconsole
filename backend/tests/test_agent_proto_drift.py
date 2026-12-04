"""Generated stubs must match proto/agent/v1/agent.proto; the Worker catalog must be self-consistent."""

import os
import shutil
import sys
import subprocess
from pathlib import Path

import pytest

from app.agent import agent_pb2 as pb
from app.domain.catalog import CONTRACTS, build_registry
from app.domain.operations import RecoveryPolicy
from tests.release_assets import dev_only_tree

pytestmark = pytest.mark.smoke
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(
    not dev_only_tree(),
    reason="发布树剥离了生成物注释，重生成逐字节比对只适用于开发仓",
)
def test_generated_stubs_are_current(tmp_path):
    env = {**os.environ, "OUT": str(tmp_path), "PYTHON": sys.executable}
    script = ROOT / "scripts" / "gen_proto.sh"
    if os.name == "nt":
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("gen_proto.sh needs bash on Windows")
        subprocess.run([bash, str(script)], check=True, env=env, cwd=ROOT)
    else:
        subprocess.run([str(script)], check=True, env=env, cwd=ROOT)
    for name in ("agent_pb2.py", "agent_pb2.pyi", "agent_pb2_grpc.py"):
        assert (tmp_path / name).read_text() == (ROOT / "app" / "agent" / name).read_text(), name


def test_wire_enums_match_executor_contract():
    assert pb.ERROR_CLASS_TRANSIENT_NO_EFFECT == 2
    assert pb.VERDICT_NO_EFFECT_STOPPED == 2
    assert pb.EXEC_STATE_INTERRUPTED == 4


def test_catalog_is_explicit_and_fail_closed():
    registry = build_registry()
    assert {c.type for c in CONTRACTS} == {
        "INSTANCE_START",
        "INSTANCE_STOP",
        "INSTANCE_REBOOT",
        "INSTANCE_CREATE",
        "INSTANCE_DELETE",
    }
    assert registry.get("INSTANCE_REBOOT").recovery_policy is RecoveryPolicy.CONFIRM_ONLY
    with pytest.raises(Exception, match="."):
        registry.get("INSTANCE_FORMAT")
