"""Deterministic fault points for the acceptance matrix; inert unless explicitly constructed."""

import os
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy.exc import OperationalError

POINTS = frozenset({"after_claim", "before_agent_call", "after_agent_reply", "finish_db_down"})
ENABLE_VARIABLE = "KVM_ALLOW_FAULT_INJECTION"


class SimulatedCrash(BaseException):
    pass


@dataclass
class FaultPoints:

    armed: dict[str, int]
    fired: Counter = field(default_factory=Counter)

    @classmethod
    def parse(cls, spec: str) -> FaultPoints:
        armed: dict[str, int] = {}
        for entry in filter(None, (part.strip() for part in spec.split(","))):
            name, _, count = entry.partition(":")
            if name not in POINTS:
                raise ValueError(f"unknown fault point {name!r}")
            times = int(count) if count else 1
            if times < 1:
                raise ValueError("fault count must be positive")
            armed[name] = times
        return cls(armed)

    @classmethod
    def from_environment(cls) -> FaultPoints | None:
        spec = os.environ.get("KVM_FAULTS", "")
        if not spec:
            return None
        if os.environ.get(ENABLE_VARIABLE) != "1":
            raise RuntimeError(f"KVM_FAULTS is set but {ENABLE_VARIABLE}=1 is not")
        return cls.parse(spec)

    def hit(self, name: str) -> None:
        if self.armed.get(name, 0) <= self.fired[name]:
            return
        self.fired[name] += 1
        if name == "finish_db_down":
            raise OperationalError("injected: database unavailable", None, Exception("injected"))
        raise SimulatedCrash(name)
