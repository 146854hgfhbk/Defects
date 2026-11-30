"""`d4x doctor`: probe a case's declared environment before running anything.

Every check is executable. The point is that a case which cannot possibly run
is reported as BLOCKED_ENV in seconds, instead of producing a log that later
gets misread as a model failure (the Perl 5.24 incident).

Status vocabulary:
  READY             all required checks pass
  READY_WITH_SHIMS  all required checks pass, but an advisory fired (e.g. the
                    tree is a git worktree whose gitdir must be bound in)
  BLOCKED_ENV       a required check failed: do not run, do not blame the model
  UNKNOWN           a check could not be evaluated (probe missing/timeout)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DISK_FLOOR_GB = 100


@dataclass
class CheckResult:
    id: str
    kind: str
    severity: str
    result: str  # OK | FAIL | WARN | SKIP
    detail: str = ""


@dataclass
class CaseReport:
    case_id: str
    status: str
    checks: list[CheckResult] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"case_id": self.case_id, "status": self.status,
                "checks": [c.__dict__ for c in self.checks]}


def _run(cmd: str, timeout: int) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd + " 2>&1", shell=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout, text=True)
        return proc.returncode, proc.stdout or ""
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as exc:
        return 125, str(exc)


def _matches(expect: str, out: str) -> bool:
    """`expect` is a regex; fall back to a substring test if it is not valid."""
    if not expect:
        return True
    try:
        return re.search(expect, out) is not None
    except re.error:
        return expect in out


def _probe_command(check: dict) -> CheckResult:
    rc, out = _run(check["cmd"], check.get("timeout_s", 30))
    if rc != 0:
        return CheckResult(check["id"], check["kind"], check["severity"], "FAIL",
                           f"rc={rc} {out.strip()[:200]}")
    if not _matches(check.get("expect") or "", out):
        return CheckResult(check["id"], check["kind"], check["severity"], "FAIL",
                           f"output does not match {check.get('expect')!r}: {out.strip()[:160]}")
    return CheckResult(check["id"], check["kind"], check["severity"], "OK",
                       out.strip().splitlines()[0] if out.strip() else "")


def _probe_docker_image(check: dict) -> CheckResult:
    if not shutil.which("docker"):
        return CheckResult(check["id"], check["kind"], check["severity"], "SKIP",
                           "docker not installed")
    ref = check.get("image") or ""
    digest = (check.get("digest") or "").strip()
    # A digest recorded on another host identifies the same *reference* image but
    # not necessarily the same local build, so it is only advisory there.
    severity = check.get("digest_severity") or check.get("severity", "required")
    rc, out = _run(f"docker image inspect {ref!r} --format '{{{{.Id}}}}'", 30)
    if rc != 0:
        return CheckResult(check["id"], check["kind"], check["severity"], "FAIL",
                           f"image not present: {out.strip()[:160]}")
    actual = out.strip().strip("'")
    if digest and actual and not digest.endswith(actual.replace("sha256:", "")):
        return CheckResult(check["id"], check["kind"], severity, "WARN" if severity == "advisory" else "FAIL",
                           f"digest differs: pinned {digest[:19]}… vs local {actual[:19]}… "
                           f"(rebuilt image)" if severity == "advisory" else
                           f"digest mismatch: want {digest[:19]}… got {actual[:19]}…")
    return CheckResult(check["id"], check["kind"], check["severity"], "OK", actual[:19])


def _probe_docker_run(check: dict) -> CheckResult:
    if not shutil.which("docker"):
        return CheckResult(check["id"], check["kind"], check["severity"], "SKIP",
                           "docker not installed")
    # --pull=never: an absent image must fail fast instead of triggering a pull
    # that blocks until the command times out.
    cmd = (f"docker run --rm --pull=never --network none {check['image']!r} "
           f"sh -lc {check.get('cmd', 'true')!r}")
    rc, out = _run(cmd, check.get("timeout_s", 60))
    if rc != 0:
        detail = out.strip()[:200]
        severity = check["severity"]
        if "No such image" in out or "Unable to find image" in out:
            # The image is simply absent; the docker_image check already says so.
            return CheckResult(check["id"], check["kind"], severity, "SKIP",
                               f"image absent: {detail[:120]}")
        return CheckResult(check["id"], check["kind"], severity, "FAIL",
                           f"rc={rc} {detail}")
    if not _matches(check.get("expect") or "", out):
        return CheckResult(check["id"], check["kind"], check["severity"], "FAIL",
                           f"runtime mismatch, want {check.get('expect')!r}: {out.strip()[:160]}")
    return CheckResult(check["id"], check["kind"], check["severity"], "OK",
                       out.strip().splitlines()[0] if out.strip() else "")


def _probe_http(check: dict) -> CheckResult:
    url = check["url"]
    ok = 0
    detail = ""
    for _ in range(3):  # a single failure is often transient
        try:
            req = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(req, timeout=check.get("timeout_s", 10)) as resp:
                if resp.status < 400:
                    ok += 1
        except (urllib.error.URLError, socket.timeout, OSError) as exc:
            detail = str(exc)[:160]
    if ok >= 2:
        return CheckResult(check["id"], check["kind"], check["severity"], "OK",
                           f"{ok}/3 reachable")
    return CheckResult(check["id"], check["kind"], check["severity"], "FAIL",
                       f"{ok}/3 reachable {detail}")


def _probe_file_sha256(check: dict) -> CheckResult:
    import hashlib

    path = Path(check["path"])
    if check.get("expect") == "absent":
        if path.exists():
            return CheckResult(check["id"], check["kind"], check["severity"], "WARN",
                               f"{path} exists and may override the environment")
        return CheckResult(check["id"], check["kind"], check["severity"], "OK", "absent")
    if not path.is_file():
        return CheckResult(check["id"], check["kind"], check["severity"], "FAIL",
                           f"missing {path}")
    want = check.get("sha256") or ""
    if want:
        got = hashlib.sha256(path.read_bytes()).hexdigest()
        if got != want:
            return CheckResult(check["id"], check["kind"], check["severity"], "FAIL",
                               f"sha256 {got[:16]}… != {want[:16]}…")
        return CheckResult(check["id"], check["kind"], check["severity"], "OK", got[:16])
    return CheckResult(check["id"], check["kind"], check["severity"], "OK", str(path))


def _probe_symlink(check: dict) -> CheckResult:
    root = Path(check["path"])
    dangling = []
    if root.is_dir():
        for path in root.rglob("*"):
            if path.is_symlink() and not path.exists():
                dangling.append(str(path.relative_to(root)))
                if len(dangling) >= 5:
                    break
    if dangling:
        return CheckResult(check["id"], check["kind"], check["severity"], "WARN",
                           "dangling: " + ", ".join(dangling))
    return CheckResult(check["id"], check["kind"], check["severity"], "OK", "")


def _probe_git_layout(check: dict) -> CheckResult:
    root = Path(check["path"])
    gitfile = root / ".git"
    if not gitfile.is_file():
        return CheckResult(check["id"], check["kind"], check["severity"], "OK",
                           "not a worktree pointer")
    text = gitfile.read_text(encoding="utf-8", errors="replace").strip()
    if text.startswith("gitdir:"):
        target = Path(text.split(":", 1)[1].strip())
        state = "resolves" if target.exists() else "MISSING"
        return CheckResult(check["id"], check["kind"], check["severity"], "WARN",
                           f"gitdir {target} ({state}); must be bound into the container")
    return CheckResult(check["id"], check["kind"], check["severity"], "OK", "")


def _probe_env(check: dict, present_wanted: bool) -> CheckResult:
    names = [n.strip() for n in (check.get("expect") or "").split(",") if n.strip()]
    found = [n for n in names if os.environ.get(n)]
    if present_wanted and len(found) != len(names):
        missing = [n for n in names if n not in found]
        return CheckResult(check["id"], check["kind"], check["severity"], "FAIL",
                           f"missing env: {','.join(missing)}")
    if not present_wanted and found:
        return CheckResult(check["id"], check["kind"], check["severity"], "WARN",
                           f"present: {','.join(found)}")
    return CheckResult(check["id"], check["kind"], check["severity"], "OK", "")


def _probe_disk(check: dict) -> CheckResult:
    floor_gb = int(check.get("expect") or DEFAULT_DISK_FLOOR_GB)
    worst = None
    for mount in ("/mnt/data", "/"):
        try:
            free_gb = shutil.disk_usage(mount).free / 1024**3
        except OSError:
            continue
        if worst is None or free_gb < worst[1]:
            worst = (mount, free_gb)
    if worst is None:
        return CheckResult(check["id"], check["kind"], check["severity"], "SKIP",
                           "no mount to measure")
    if worst[1] < floor_gb:
        return CheckResult(check["id"], check["kind"], check["severity"], "FAIL",
                           f"{worst[0]} has {worst[1]:.0f} GB < {floor_gb} GB floor")
    return CheckResult(check["id"], check["kind"], check["severity"], "OK",
                       f"{worst[0]} {worst[1]:.0f} GB free")


HANDLERS = {
    "command": _probe_command,
    "docker_image": _probe_docker_image,
    "docker_run": _probe_docker_run,
    "http": _probe_http,
    "file_sha256": _probe_file_sha256,
    "symlink": _probe_symlink,
    "git_layout": _probe_git_layout,
    "env_absent": lambda c: _probe_env(c, present_wanted=False),
    "env_present": lambda c: _probe_env(c, present_wanted=True),
    "disk": _probe_disk,
}


def _cache_key(check: dict) -> tuple:
    """Identity of a probe, so identical probes run once across many cases.

    Without this, `doctor` over 350 containerised cases would re-run the same
    `docker run --rm <image> <probe>` hundreds of times.
    """
    return (check.get("kind"), check.get("image", ""), check.get("digest", ""),
            check.get("cmd", ""), check.get("url", ""), check.get("path", ""),
            check.get("sha256", ""), check.get("expect", ""))


def examine(manifest: dict, cache: dict | None = None) -> CaseReport:
    """Run every declared check for one manifest.

    `cache` memoises probe results for the lifetime of a batch, so a shared
    image or interpreter is inspected once.
    """
    cache = {} if cache is None else cache
    results: list[CheckResult] = []
    for check in manifest.get("checks") or []:
        handler = HANDLERS.get(check.get("kind"))
        if handler is None:
            results.append(CheckResult(check["id"], check["kind"],
                                       check["severity"], "SKIP", "no handler"))
            continue
        # Per-case paths (snapshot, git layout, symlinks, disk) must not be
        # cached: they describe this case, not the host.
        cacheable = check.get("kind") in ("command", "docker_image", "docker_run", "http")
        key = _cache_key(check) if cacheable else None
        if key is not None and key in cache:
            cached = cache[key]
            results.append(CheckResult(check["id"], check["kind"],
                                       check["severity"], cached.result, cached.detail))
            continue
        try:
            res = handler(check)
        except Exception as exc:  # a probe must never crash doctor
            res = CheckResult(check["id"], check["kind"], check["severity"],
                              "SKIP", f"{type(exc).__name__}: {exc}")
        if key is not None:
            cache[key] = res
        results.append(res)

    required = [r for r in results if r.severity == "required"]
    advisory = [r for r in results if r.severity != "required"]
    if any(r.result == "FAIL" for r in required):
        status = "BLOCKED_ENV"
    elif any(r.result == "SKIP" for r in required):
        status = "UNKNOWN"
    elif any(r.result in ("WARN", "FAIL") for r in advisory):
        status = "READY_WITH_SHIMS"
    else:
        status = "READY"
    return CaseReport(manifest["case_id"], status, results)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="d4x doctor",
                                 description="probe declared case environments")
    ap.add_argument("manifests", nargs="+", help="manifest.json files or directories")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--only-blocked", action="store_true")
    args = ap.parse_args(argv)

    paths: list[Path] = []
    for raw in args.manifests:
        p = Path(raw)
        if p.is_dir():
            paths.extend(sorted(p.rglob("environment/manifest.json")))
        elif p.is_file():
            paths.append(p)
    if not paths:
        print("no manifests found")
        return 2

    reports = []
    cache: dict = {}
    for path in paths:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        reports.append(examine(manifest, cache))

    if args.json:
        print(json.dumps([r.to_dict() for r in reports], ensure_ascii=False, indent=1))
    else:
        counts: dict[str, int] = {}
        for rep in reports:
            counts[rep.status] = counts.get(rep.status, 0) + 1
            if args.only_blocked and rep.status != "BLOCKED_ENV":
                continue
            print(f"{rep.case_id:14s} {rep.status}")
            for c in rep.checks:
                if c.result in ("FAIL", "WARN"):
                    print(f"    {c.result:4s} {c.id:26s} {c.detail[:100]}")
        print("\nsummary:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
