"""Opt-in wire test against a real libvirt domain on the test host."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from tests.test_go_agent_wire import (
    go_world as _go_world_fixture,
    test_go_agent_start_succeeds_over_wire as _wire_start,
)
from tests.test_worker_e2e import raw_url

go_world = _go_world_fixture

pytestmark = pytest.mark.skipif(
    not os.environ.get("KVM_REAL_DOMAIN"),
    reason="KVM_REAL_DOMAIN not set",
)


async def _run_operation(world, operation_type: str, domain: str) -> dict:
    async with world.tenants.transaction(world.actor.tenant_id) as session:
        response = await world.operations.submit(
            session,
            world.actor,
            uuid4().hex,
            operation_type,
            (world.placed,),
            {"domain": domain},
        )
    operation_id = response["operation_id"]
    for _ in range(100):
        await world.worker.cycle()
        await world.worker.idle()
        with psycopg.connect(raw_url()) as conn:
            state, error, result = conn.execute(
                "SELECT state, error_class, result FROM t_operation WHERE id=%s", (operation_id,)
            ).fetchone()
        if state in {"SUCCEEDED", "FAILED", "REVOKED"}:
            break
        await asyncio.sleep(0.3)
    else:
        pytest.fail("operation did not settle")
    assert (state, error) == ("SUCCEEDED", None), result
    return result


async def test_real_domain_start_over_wire(go_world) -> None:
    await _wire_start(go_world)


async def test_real_domain_stop_over_wire(go_world) -> None:
    domain = os.environ["KVM_REAL_DOMAIN"]
    result = await _run_operation(go_world, "INSTANCE_STOP", domain)
    assert result["power"] == "stopped"


async def test_real_domain_reboot_over_wire(go_world) -> None:
    domain = os.environ["KVM_REAL_DOMAIN"]
    await _run_operation(go_world, "INSTANCE_START", domain)
    result = await _run_operation(go_world, "INSTANCE_REBOOT", domain)
    assert result["power"] == "running"


def test_remote_gate_forwards_real_domain_env() -> None:
    script = (Path(__file__).resolve().parents[1] / "scripts" / "check_db_remote.sh").read_text(
        encoding="utf-8"
    )

    assert 'env KVM_REAL_DOMAIN="$KVM_REAL_DOMAIN"' in script
    assert 'REAL_DOMAIN="$KVM_REAL_DOMAIN"' in script
    assert 'LIBVIRT_URI="$KVM_LIBVIRT_URI"' in script
    assert 'GO_AGENT="$KVM_GO_AGENT"' in script
    makefile = (Path(__file__).resolve().parents[1] / "Makefile").read_text(encoding="utf-8")
    assert "tests/test_go_agent_real_domain.py" in makefile
