"""Two-tier timeouts: distinguish "slow" from "hung".

A single wall-clock timeout cannot tell these apart, and this project paid for
that: genuine hangs (a busted run stuck at 140 bytes, a Julia trigger spinning
at 100% CPU with no output) were bucketed together with cases that merely
needed more time.

This module watches the stage log while the stage runs. If the log stops
growing for `freeze_window_s` consecutive samples, the stage is declared HANG
and killed early. If it keeps growing but exceeds the budget, it is SLOW.
"""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

SLOW = "SLOW"
HANG = "HANG"
DONE = "DONE"


@dataclass
class StageOutcome:
    state: str                      # DONE | SLOW | HANG
    returncode: int | None
    elapsed_s: float
    bytes_written: int
    samples: int
    frozen_for_s: float
    last_line: str = ""
    notes: list[str] = field(default_factory=list)


def run_guarded(cmd: str,
                log: Path,
                *,
                timeout_s: float,
                freeze_window_s: float = 180.0,
                sample_s: float = 30.0,
                cwd: str | None = None,
                env: dict[str, str] | None = None,
                poll: float = 2.0) -> StageOutcome:
    """Run `cmd`, tee to `log`, and classify the outcome.

    Freeze detection only starts after the first byte appears; a stage that is
    legitimately silent while it prepares (Gradle configuration, Julia
    precompilation) is not mistaken for a hang.
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    last_size = -1
    frozen_since: float | None = None
    samples = 0
    notes: list[str] = []

    with log.open("wb") as sink:
        popen_kwargs = {"shell": True, "stdout": sink, "stderr": subprocess.STDOUT,
                        "cwd": cwd,
                        # The caller builds a per-case environment (manifest-derived
                        # PATH, JAVA_HOME, D4X_CONTAINER_NET, proxy policy). Dropping
                        # it here made every instrumented run silently use the
                        # process's own environment instead.
                        "env": env if env is not None else os.environ}
        if os.name == "posix":
            # A new session lets us kill the whole tree; Gradle and mix spawn
            # grandchildren that would otherwise survive.
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)
        try:
            while True:
                if proc.poll() is not None:
                    break
                time.sleep(poll)
                now = time.time()
                try:
                    size = log.stat().st_size
                except OSError:
                    size = 0

                if size != last_size:
                    last_size = size
                    frozen_since = None
                    samples = 0
                elif size > 0:
                    samples += 1
                    if frozen_since is None:
                        frozen_since = now
                    if now - frozen_since >= freeze_window_s:
                        notes.append(
                            f"log frozen at {size} bytes for "
                            f"{now - frozen_since:.0f}s ({samples} samples)")
                        _kill_group(proc)
                        return StageOutcome(HANG, None, now - started, size,
                                            samples, now - frozen_since,
                                            _tail(log), notes)

                if now - started > timeout_s:
                    # A brief pause is not a hang: only call it HANG when the
                    # log has been frozen for the whole freeze window.
                    frozen_for = (now - frozen_since) if frozen_since else 0.0
                    state = HANG if frozen_for >= freeze_window_s else SLOW
                    notes.append(
                        f"budget {timeout_s:.0f}s exceeded; last growth "
                        f"{frozen_for:.0f}s ago -> {state}")
                    _kill_group(proc)
                    return StageOutcome(state, None, now - started, last_size,
                                        samples, frozen_for, _tail(log), notes)
        finally:
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
    elapsed = time.time() - started
    return StageOutcome(DONE, proc.returncode, elapsed, last_size, samples, 0.0,
                        _tail(log), notes)


def _kill_tree(pid: int, sig: int) -> bool:
    """Kill a process and its descendants; returns True if anything was signalled."""
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(pid), sig)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False
    # Windows: taskkill /T walks the child tree, /F forces it.
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _kill_group(proc: subprocess.Popen) -> None:
    """Stop the whole process group so grandchildren do not linger."""
    if not _kill_tree(proc.pid, 15):
        try:
            proc.terminate()
        except OSError:
            pass
    time.sleep(2)
    if not _kill_tree(proc.pid, 9):
        try:
            proc.kill()
        except OSError:
            pass


def _tail(log: Path, limit: int = 400) -> str:
    try:
        data = log.read_bytes()
    except OSError:
        return ""
    return data[-limit:].decode("utf-8", "replace").strip()


def verdict_for(outcome: StageOutcome) -> dict:
    """Map an outcome to the ledger vocabulary."""
    if outcome.state == DONE:
        return {"status": "PASS" if outcome.returncode == 0 else "FAIL",
                "tier": DONE, "reason": None}
    if outcome.state == HANG:
        return {"status": "BLOCKED", "tier": HANG,
                "reason": f"hang: {outcome.notes[0] if outcome.notes else 'log frozen'}"}
    return {"status": "BLOCKED", "tier": SLOW,
            "reason": f"slow: exceeded budget after {outcome.elapsed_s:.0f}s"}
