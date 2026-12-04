"""Acceptance matrix: deterministic crash points in the Worker and Agent with exactly-once effects."""

import asyncio

import psycopg
import pytest
from sqlalchemy.exc import OperationalError

from app.worker.faults import POINTS, FaultPoints, SimulatedCrash
from tests.test_worker_e2e import drive, raw_url, submit, world  # noqa: F401


def attempts(operation_id: str) -> int:
    with psycopg.connect(raw_url()) as conn:
        return conn.execute(
            "SELECT attempt FROM t_operation WHERE id=%s", (operation_id,)
        ).fetchone()[0]


@pytest.mark.parametrize("point", ["after_claim", "before_agent_call"])
async def test_crash_before_agent_call_is_retried_once(world, point):  # noqa: F811
    world.worker.faults = FaultPoints.parse(point)
    op = await submit(world, "INSTANCE_START", world.placed)
    state, error, _ = await drive(world, op, {"SUCCEEDED"}, seconds=45)
    assert (state, error) == ("SUCCEEDED", None)
    assert world.worker.faults.fired[point] == 1
    assert world.hypervisor.calls == [("INSTANCE_START", str(world.placed))]
    assert attempts(op) == 2


@pytest.mark.parametrize("point", ["after_agent_reply", "finish_db_down"])
@pytest.mark.parametrize("op_type", ["INSTANCE_START", "INSTANCE_REBOOT"])
async def test_agent_succeeded_but_unsettled_is_confirmed_not_replayed(world, point, op_type):  # noqa: F811
    world.worker.faults = FaultPoints.parse(point)
    op = await submit(world, op_type, world.placed)
    state, error, _ = await drive(world, op, {"SUCCEEDED"}, seconds=45)
    assert (state, error) == ("SUCCEEDED", None)
    assert world.worker.faults.fired[point] == 1
    assert world.hypervisor.calls == [(op_type, str(world.placed))]
    assert attempts(op) == 1


async def test_agent_crash_before_effect_replays_idempotent_operation(world):  # noqa: F811
    gate = asyncio.Event()

    async def hang(request, hypervisor):
        await gate.wait()

    world.host.agent.behaviors["INSTANCE_START"] = hang
    op = await submit(world, "INSTANCE_START", world.placed)
    await world.worker.dispatch()
    await asyncio.sleep(0.8)
    assert world.hypervisor.calls == []
    await world.host.stop()
    await world.host.start()
    state, error, _ = await drive(world, op, {"SUCCEEDED"}, seconds=45)
    assert (state, error) == ("SUCCEEDED", None)
    assert world.hypervisor.calls == [("INSTANCE_START", str(world.placed))]


def test_fault_specification_is_strict_and_bounded():
    faults = FaultPoints.parse("after_claim:2, finish_db_down")
    assert faults.armed == {"after_claim": 2, "finish_db_down": 1}
    for _ in range(2):
        with pytest.raises(SimulatedCrash):
            faults.hit("after_claim")
    faults.hit("after_claim")
    with pytest.raises(OperationalError):
        faults.hit("finish_db_down")
    faults.hit("before_agent_call")
    for bad in ("nowhere", "after_claim:0", "after_claim:x"):
        with pytest.raises(ValueError, match="."):
            FaultPoints.parse(bad)
    assert {"after_claim", "before_agent_call", "after_agent_reply", "finish_db_down"} == POINTS


def test_environment_requires_explicit_enable(monkeypatch):
    monkeypatch.delenv("KVM_FAULTS", raising=False)
    assert FaultPoints.from_environment() is None
    monkeypatch.setenv("KVM_FAULTS", "after_claim")
    monkeypatch.delenv("KVM_ALLOW_FAULT_INJECTION", raising=False)
    with pytest.raises(RuntimeError, match="KVM_ALLOW_FAULT_INJECTION"):
        FaultPoints.from_environment()
    monkeypatch.setenv("KVM_ALLOW_FAULT_INJECTION", "1")
    assert FaultPoints.from_environment().armed == {"after_claim": 1}
