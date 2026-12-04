"""Python reference implementation of the Agent contract used to exercise the Worker end to end."""

import asyncio
import hashlib
import json
import urllib.request
from collections.abc import Awaitable, Callable
from pathlib import Path

import grpc

from app.agent import agent_pb2 as pb
from app.agent import agent_pb2_grpc as rpc
from app.security.node_certificates import control_uri

CONTROL = control_uri("worker").encode()
TARGET_POWER = {"INSTANCE_START": "running", "INSTANCE_STOP": "stopped"}
IDEMPOTENT = {
    *TARGET_POWER,
    "INSTANCE_CREATE",
    "INSTANCE_DELETE",
    "IMAGE_SYNC",
    "IMAGE_VERIFY",
    "IMAGE_REMOVE",
}


class AgentError(Exception):
    def __init__(self, error_class: int, message: str):
        super().__init__(message)
        self.error_class = error_class


class Hypervisor:
    def __init__(self):
        self.power: dict[str, str] = {}
        self.provisioned: set[str] = set()
        self.images: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []


Behavior = Callable[[pb.ExecuteRequest, Hypervisor], Awaitable[None]]


class ReferenceAgent(rpc.AgentCommandServicer):
    def __init__(self, journal: Path, hypervisor: Hypervisor | None = None):
        self.path = journal
        self.hypervisor = hypervisor or Hypervisor()
        self.behaviors: dict[str, Behavior] = {}
        self.records: dict[str, dict] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        if journal.exists():
            self.records = json.loads(journal.read_text())
            for record in self.records.values():
                if record["state"] == "RUNNING":
                    record["state"] = "INTERRUPTED"
            self._save()

    def _save(self) -> None:
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.records))
        temporary.replace(self.path)

    @staticmethod
    async def _authenticate(context) -> None:
        if CONTROL not in context.auth_context().get("x509_subject_alternative_name", []):
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "control identity required")

    @staticmethod
    def _download(url: str) -> bytes:
        return urllib.request.urlopen(url).read()  # noqa: S310 - test control-plane URL

    async def _image(self, request: pb.ExecuteRequest) -> dict:
        image = json.loads(request.payload_json)["image"]
        name, action = image["name"], request.operation_type
        if action == "IMAGE_SYNC":
            data = await asyncio.to_thread(self._download, image["url"])
            digest = hashlib.sha256(data).hexdigest()
            if digest != image["sha256"] or len(data) != image["size"]:
                raise AgentError(pb.ERROR_CLASS_PERMANENT, f"sha256 mismatch: got {digest}")
            self.hypervisor.images[name] = data
        elif action == "IMAGE_REMOVE":
            self.hypervisor.images.pop(name, None)
            return {"removed": True}
        elif name not in self.hypervisor.images:
            raise AgentError(pb.ERROR_CLASS_PERMANENT, "image file missing")
        data = self.hypervisor.images[name]
        return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}

    async def _run(self, request: pb.ExecuteRequest) -> None:
        record = self.records[request.operation_id]
        try:
            behavior = self.behaviors.get(request.operation_type)
            if behavior:
                await behavior(request, self.hypervisor)
            self.hypervisor.calls.append((request.operation_type, request.instance_id))
            if request.operation_type.startswith("IMAGE_"):
                record.update(state="SUCCEEDED", result=await self._image(request))
            elif request.operation_type == "INSTANCE_DELETE":
                self.hypervisor.provisioned.discard(request.instance_id)
                self.hypervisor.power.pop(request.instance_id, None)
                record.update(state="SUCCEEDED", result={"deleted": True})
            else:
                if request.operation_type == "INSTANCE_CREATE":
                    self.hypervisor.provisioned.add(request.instance_id)
                target = TARGET_POWER.get(request.operation_type, "running")
                self.hypervisor.power[request.instance_id] = target
                record.update(state="SUCCEEDED", result={"power": target})
        except AgentError as exc:
            record.update(state="FAILED", error_class=exc.error_class, message=str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- unclassified failures are RESULT_UNKNOWN
            record.update(
                state="FAILED", error_class=pb.ERROR_CLASS_RESULT_UNKNOWN, message=repr(exc)
            )
        self._save()

    def _reply(self, record: dict) -> pb.ExecuteReply:
        state = {
            "RUNNING": pb.EXEC_STATE_RUNNING,
            "SUCCEEDED": pb.EXEC_STATE_SUCCEEDED,
            "FAILED": pb.EXEC_STATE_FAILED,
            "INTERRUPTED": pb.EXEC_STATE_INTERRUPTED,
        }[record["state"]]
        return pb.ExecuteReply(
            state=state,
            error_class=record.get("error_class", 0),
            result_json=json.dumps(record.get("result", {})).encode(),
            message=record.get("message", ""),
        )

    async def Execute(self, request, context):
        await self._authenticate(context)
        record = self.records.get(request.operation_id)
        if record is not None:
            if record["hash"] != request.request_hash:
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION, "request hash mismatch")
            if request.lease_epoch < record["epoch"]:
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION, "stale lease epoch")
            rerun = request.lease_epoch > record["epoch"] and (
                (
                    record["state"] == "FAILED"
                    and record.get("error_class") == pb.ERROR_CLASS_TRANSIENT_NO_EFFECT
                )
                or (record["state"] == "INTERRUPTED" and request.operation_type in IDEMPOTENT)
            )
            if rerun:
                record = None
        if record is None:
            record = {
                "hash": request.request_hash,
                "epoch": request.lease_epoch,
                "type": request.operation_type,
                "instance": request.instance_id,
                "state": "RUNNING",
            }
            self.records[request.operation_id] = record
            self._save()
            self._tasks[request.operation_id] = asyncio.create_task(self._run(request))
        task = self._tasks.get(request.operation_id)
        if record["state"] == "RUNNING" and task is not None:
            await asyncio.wait({task}, timeout=request.wait_ms / 1000)
        return self._reply(record)

    async def Probe(self, request, context):
        await self._authenticate(context)
        record = self.records.get(request.operation_id)
        if record is None:
            return pb.ProbeReply(
                verdict=pb.VERDICT_NO_EFFECT_STOPPED, evidence="no journal record for operation"
            )
        state = record["state"]
        if state == "RUNNING":
            return pb.ProbeReply(verdict=pb.VERDICT_STILL_RUNNING, evidence="executing")
        if state == "SUCCEEDED":
            return pb.ProbeReply(verdict=pb.VERDICT_ACHIEVED, evidence="journal: succeeded")
        if state == "FAILED" and record.get("error_class") == pb.ERROR_CLASS_TRANSIENT_NO_EFFECT:
            return pb.ProbeReply(
                verdict=pb.VERDICT_NO_EFFECT_STOPPED, evidence="journal: no effect"
            )
        kind = record["type"]
        if kind == "INSTANCE_CREATE" and record["instance"] in self.hypervisor.provisioned:
            return pb.ProbeReply(verdict=pb.VERDICT_ACHIEVED, evidence="hypervisor: provisioned")
        if kind == "INSTANCE_DELETE" and record["instance"] not in self.hypervisor.provisioned:
            return pb.ProbeReply(verdict=pb.VERDICT_ACHIEVED, evidence="hypervisor: absent")
        if state == "INTERRUPTED" and kind in IDEMPOTENT - set(TARGET_POWER):
            return pb.ProbeReply(
                verdict=pb.VERDICT_NO_EFFECT_STOPPED,
                evidence="interrupted; provisioning is idempotent by resource_ref",
            )
        target = TARGET_POWER.get(kind)
        if target and self.hypervisor.power.get(record["instance"]) == target:
            return pb.ProbeReply(verdict=pb.VERDICT_ACHIEVED, evidence=f"hypervisor power={target}")
        if target and state == "INTERRUPTED":
            return pb.ProbeReply(
                verdict=pb.VERDICT_NO_EFFECT_STOPPED,
                evidence=f"interrupted; hypervisor power is not {target}; replay is idempotent",
            )
        return pb.ProbeReply(verdict=pb.VERDICT_INDETERMINATE, evidence=f"journal state {state}")

    async def cancel(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
