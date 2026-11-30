"""Determinism helpers for cases that are flaky by nature.

Three concrete sources of instability in this dataset, each with a fix that is
recorded in the manifest so a reviewer can see it was applied:

  1. randomised test order            -> pin the seed (`seed_env`)
  2. fixed ports reused across runs   -> allocate a fresh high port per run
  3. genuine timing dependence        -> run N times and report pass@1 / pass@N
"""
from __future__ import annotations

import random
import socket
from dataclasses import dataclass, field


def pin_seed(env: dict[str, str], determinism: dict) -> dict[str, str]:
    """Apply the declared seed to the environment, if any."""
    env = dict(env)
    name, value = determinism.get("seed_env"), determinism.get("seed")
    if name and value is not None:
        env[str(name)] = str(value)
    return env


def free_port(low: int = 20000, high: int = 60000, attempts: int = 40) -> int:
    """Find a port that is free right now, to avoid eaddrinuse races.

    A fixed port restarted inside one test session races with the previous
    listener; asking the OS for an ephemeral port removes that class of flake.
    """
    for _ in range(attempts):
        candidate = random.randint(low, high)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", candidate))
            except OSError:
                continue
        return candidate
    raise RuntimeError("no free port found")


@dataclass
class RepeatOutcome:
    runs: list[str] = field(default_factory=list)   # PASS / FAIL per run

    @property
    def passes(self) -> int:
        return sum(1 for r in self.runs if r == "PASS")

    @property
    def total(self) -> int:
        return len(self.runs)

    def summary(self) -> dict:
        return {
            "runs": list(self.runs),
            "pass_count": self.passes,
            "total": self.total,
            "pass_at_1": bool(self.runs) and self.runs[0] == "PASS",
            "pass_at_n": self.total > 0 and self.passes == self.total,
            "flaky": 0 < self.passes < self.total,
        }


def repeat_count(determinism: dict) -> int:
    """How many independent runs the manifest asks for."""
    if determinism.get("flaky_prone"):
        return max(1, int(determinism.get("repeat") or 3))
    return 1


def polling_assert(probe, *, timeout_s: float, interval_s: float = 0.25,
                   description: str = "condition"):
    """Poll instead of sleeping a fixed amount.

    UI and asynchronous tests that `sleep(1000)` are the reason several ArkTS
    cases passed or failed depending on machine load; polling to a deadline is
    both faster when the condition is already true and stable when it is not.
    """
    import time

    deadline = time.time() + timeout_s
    last_exc = None
    while time.time() < deadline:
        try:
            if probe():
                return True
        except Exception as exc:  # transient probe failures are expected
            last_exc = exc
        time.sleep(interval_s)
    if last_exc is not None:
        raise TimeoutError(f"{description} not satisfied within {timeout_s}s "
                           f"(last error: {last_exc})")
    raise TimeoutError(f"{description} not satisfied within {timeout_s}s")
