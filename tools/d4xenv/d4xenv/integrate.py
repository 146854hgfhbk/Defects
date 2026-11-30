"""Wire the manifest toolkit into `validator.py` without rewriting its verdicts.

`validator.validate()` already encodes the per-language verdict rules that the
5600-row ledger was produced with, so the integration must not replace it. It
replaces exactly three seams:

  1. `validator.environment`  -> manifest-driven `resolve()` output
  2. `validator.run`          -> `timeout_guard.run_guarded()` (SLOW/HANG tier)
  3. `validator.environment_compile_failure` -> `taxonomy.classify()`

Everything else (tree copy, candidate application, per-language verdicts) stays
byte-identical, which is what makes an A/B comparison meaningful.

The adapter also records `env_facts` on every result so a verdict can be
explained later without reading logs.
"""
from __future__ import annotations

import json
import os
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from .profiles import build_manifest
from .resolve import resolve, ExecutionPlan
from .taxonomy import ENV_CATEGORIES, classify
from . import timeout_guard


@dataclass
class Instrumentation:
    """Book-keeping for one instrumented run."""
    plans: dict = field(default_factory=dict)      # case_id -> ExecutionPlan
    stages: dict = field(default_factory=dict)     # case_id -> list of stage info
    attributions: dict = field(default_factory=dict)
    missing_manifests: list = field(default_factory=list)
    stage_env: dict = field(default_factory=dict)   # case_id -> network facts
    no_candidate: list = field(default_factory=list)  # bug ids with empty blocks
    current: list = field(default_factory=lambda: [None])   # [case_id]

    @property
    def current_plan(self) -> ExecutionPlan | None:
        return self.plans.get(self.current[0]) if self.current[0] else None


def manifest_path(repo: Path, lang: str, case_id: str) -> Path:
    return repo / "cases" / lang / case_id / "environment" / "manifest.json"


def load_manifest(repo: Path, lang: str, case_id: str,
                  case: dict, instr: Instrumentation) -> dict | None:
    """Read the manifest, or derive one in memory if it was not written yet."""
    path = manifest_path(repo, lang, case_id)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    case_path = repo / "cases" / lang / case_id / "case.json"
    if case_path.is_file():
        instr.missing_manifests.append(case_id)
        return build_manifest(case_path)
    return None


def gitdir_for(repo: Path, lang: str, case_id: str) -> str | None:
    """Resolve the real gitdir of a replay worktree, if this case needs it."""
    pointer = repo.parent / "replay-20261103-current" / lang / case_id / "buggy" / ".git"
    if not pointer.is_file():
        return None
    try:
        text = pointer.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    target = Path(text.split(":", 1)[1].strip())
    if target.parent.name == "worktrees":
        target = target.parent.parent
    return str(target) if target.exists() else None


def candidate_lines(item: dict) -> dict[str, set[int]]:
    """Line spans the candidate patch touches, keyed by file basename."""
    out: dict[str, set[int]] = {}
    for region in item.get("regions") or []:
        rel = str(region.get("file") or "")
        if not rel:
            continue
        try:
            start = int(region.get("start") or 0)
            end = int(region.get("end") or start)
        except (TypeError, ValueError):
            continue
        if start < 1:
            continue
        name = rel.rsplit("/", 1)[-1]
        out.setdefault(name, set()).update(range(start, end + 1))
    return out


def install(validator, *, repo: Path, toolchain_root: str,
            instr: Instrumentation) -> None:
    """Patch the three seams on an imported validator module."""
    original_environment = validator.environment
    original_run = validator.run
    original_infra = getattr(validator, "environment_compile_failure", None)
    original_validate = validator.validate

    # A candidate with no executable blocks never reaches a compile stage, so
    # the environment checks that run first would label it BLOCKED_ENV even
    # though the truth is "the model produced nothing". The baseline records
    # that as NOT_RUN; keep the same ordering so the two agree.
    def validate(item, scratch_path, timeout):
        if not (item.get("candidate_blocks") or []):
            instr.no_candidate.append(item.get("bug_id"))
            return {"bug_id": item.get("bug_id"), "language": item.get("language"),
                    "api_status": item.get("api_status"),
                    "apply_status": "NOT_RUN",
                    "compile_status": "NOT_RUN", "plausible_status": "NOT_RUN",
                    "reason": "no_candidate_blocks"}
        return original_validate(item, scratch_path, timeout)

    validator.validate = validate

    def environment(lang: str, case: dict):
        case_id = str(case.get("id") or case.get("case_id") or "")
        manifest = load_manifest(repo, lang, case_id, case, instr)
        if manifest is None:
            return original_environment(lang, case)
        baseline = original_environment(lang, case)
        plan = resolve(manifest, toolchain_root=toolchain_root,
                       # Start from the validator's own environment, not the
                       # ambient one: it already carries the PATH / PUB_CACHE /
                       # R_LIBS_USER rewrites each language needs. resolve()
                       # then layers the manifest on top and strips what the
                       # manifest forbids.
                       base_env=baseline,
                       gitdir=gitdir_for(repo, lang, case_id))
        instr.plans[case_id] = plan
        instr.current[0] = case_id
        env = dict(plan.env)
        # Anything the baseline had that the manifest does not model is kept,
        # so behaviour can only change where the manifest says it should.
        for key, value in baseline.items():
            env.setdefault(key, value)
        # A `pre_resolve` case must be allowed to reach its registry during the
        # compile/dependency step; without this the container stays on
        # --network none and hex/CPAN resolution fails as ENV_DEPENDENCY.
        if plan.network_mode == "pre_resolve":
            env["D4X_CONTAINER_NET"] = "1"
        elif plan.network_mode == "offline":
            env.pop("D4X_CONTAINER_NET", None)
        # The runner copies os.environ, so the value must also be visible to the
        # child process for any code path that reads it outside `env`.
        if os.environ.get("D4X_TRACE_ENV") == "1":
            print(f"[d4xenv] {case_id} mode={plan.network_mode} "
                  f"NET={env.get('D4X_CONTAINER_NET')} "
                  f"proxy={plan.env.get('https_proxy', '-')}", flush=True)
        instr.stage_env[case_id] = {"D4X_CONTAINER_NET": env.get("D4X_CONTAINER_NET")}
        return env

    def run(cmd, env, timeout, log):
        # Budget comes from the manifest of the case currently being validated.
        # validator.py invokes [python, D4X, 'compile'|'test', CASE, '--work', ...],
        # so the stage name is argv[2], not argv[1] (which is the runner path).
        plan = instr.current_plan
        argv = cmd if isinstance(cmd, list) else shlex.split(str(cmd))
        stage = next((a for a in argv[1:3] if a in ("compile", "test")), "compile")
        budget = (plan.budget if plan else {}) or {}
        stage_budget = budget.get(f"{stage}_s") or timeout
        limit = min(float(timeout), float(stage_budget or timeout))
        command = cmd if isinstance(cmd, str) else shlex.join([str(a) for a in cmd])
        outcome = timeout_guard.run_guarded(
            command,
            Path(log), timeout_s=limit,
            freeze_window_s=float(os.environ.get("D4X_FREEZE_WINDOW", "180")),
            sample_s=float(os.environ.get("D4X_FREEZE_SAMPLE", "30")),
            cwd=str(validator.REPO), env=env)
        verdict = timeout_guard.verdict_for(outcome)
        instr.stages.setdefault(str(log), []).append(
            {"state": outcome.state, "rc": outcome.returncode,
             "elapsed_s": round(outcome.elapsed_s, 1),
             "frozen_for_s": round(outcome.frozen_for_s, 1),
             "tier": verdict["tier"]})
        if outcome.state == timeout_guard.DONE:
            return outcome.returncode, "completed"
        return verdict["status"], verdict["reason"] or outcome.state.lower()

    validator.environment = environment
    validator.run = run

    if original_infra is not None:
        def environment_compile_failure(path, rc):
            # Preserve the original four patterns, then widen with the taxonomy.
            hit = original_infra(path, rc)
            if hit:
                return hit
            text = ""
            if Path(path).is_file():
                text = Path(path).read_text(encoding="utf-8", errors="replace")
            attribution = classify(text, None, exit_code=rc)
            instr.attributions[str(path)] = attribution.category
            if attribution.is_environment:
                return f"taxonomy:{attribution.category}"
            return None

        validator.environment_compile_failure = environment_compile_failure


def env_facts(instr: Instrumentation, case_id: str) -> dict:
    """What was actually used, for the result row."""
    plan = instr.plans.get(case_id)
    if plan is None:
        return {}
    facts = {
        "network_mode": plan.network_mode,
        "container": plan.container,
        "mounts": [list(m) for m in plan.mounts],
        "budget": plan.budget,
        "rationale": plan.rationale,
    }
    for key in ("JAVA_HOME", "GRADLE_USER_HOME", "GRADLE_OPTS",
                "D4X_ELIXIR_SEED", "LANG", "PERL5LIB", "AUTOMATED_TESTING"):
        if key in plan.env:
            facts[key] = plan.env[key]
    if plan.violations:
        facts["violations"] = plan.violations
    return facts
