# Environment manifests

Every case now carries a machine-readable description of the environment it
needs: `cases/<language>/<CASE>/environment/manifest.json`. The goal is that a
case which cannot run is reported as an environment problem *before* it runs,
instead of producing a log that later reads like a model failure.

This directory also ships the toolkit that generates and consumes these files
(`tools/d4xenv/`), and the runner copies that carry the fixes the manifests
depend on (`scripts/envfix/`).

## The three problems this addresses

Replaying the dataset surfaced failures that were not the model's fault and were
nevertheless recorded as such:

1. **Version mismatch.** `PERL-364` pins `docker.1ms.run/library/perl:5.24`, but
   the evaluation path used a host `perl-5.36.3`. The compile failed and the
   verdict blamed the candidate.
2. **Dead proxy.** A shared `GRADLE_USER_HOME/gradle.properties` pointed every
   JVM at `127.0.0.1:17891`, which no longer listened. Kotlin builds failed with
   `Connection refused`.
3. **Sandbox shape.** Swift replay trees are git worktrees whose `.git` names an
   absolute host path; inside the validation container that path does not exist,
   so `swift package resolve` died with `fatal: not a git repository`.

None of these can be inferred from a compile log alone, which is why the
contract has to be declared per case and probed before the run.

## Manifest shape

```jsonc
{
  "schema_version": 1,
  "case_id": "KOTLIN-176",
  "language": "kotlin",
  "toolchain": {
    "jdk":    {"version": "21", "path_hint": "jdk-21"},
    "gradle": {"version": "8.3", "user_home_hint": "gradle-home-separate",
               "read_only_dep_cache": true}
  },
  "network": {
    "mode": "pre_resolve",          // offline | pre_resolve | live
    "required_hosts": [],
    "proxy": {"mode": "host"}       // none | host | explicit
  },
  "build_env": {
    "env": {"KOTLIN_DAEMON_JVMARGS": "-XX:-UseParallelGC -Xmx4g"},
    "forbid": ["systemProp.*proxy*"]
  },
  "isolation": {"container": false, "needs_git_metadata": false, "nofile": 65536},
  "budget": {"compile_s": 5400, "test_s": 1800, "wall_s": 9000, "rss_mb": 4096},
  "determinism": {"seed_env": null, "seed": null, "flaky_prone": false},
  "checks": [ /* individually executable probes, see below */]
}
```

Two fields deserve explanation because they were originally got wrong:

* **`network.mode` vs `network.proxy`** answer different questions. `mode` says
  whether the build may reach a network at all; `proxy` says whether it must go
  through one when it does. Collapsing them into a single "forbidden" flag broke
  `KOTLIN-200`: its build does need the proxy, and stripping it made a direct
  connection time out.
* **`checks`** is what makes the contract enforceable. Every entry is a probe
  (`command`, `docker_image`, `docker_run`, `http`, `file_sha256`, `symlink`,
  `git_layout`, `env_absent`, `disk`) that runs in seconds. `d4x doctor` turns
  them into a verdict of `READY`, `READY_WITH_SHIMS`, `BLOCKED_ENV` or `UNKNOWN`.

## Using it

```bash
export PYTHONPATH=$PWD/tools/d4xenv

# 1) regenerate manifests from case.json (idempotent; records the sha256 it
#    derived from, so a rerun on unchanged input writes nothing)
python -m d4xenv.build_manifests --repo .

# 2) probe every case before running anything
python -m d4xenv.doctor cases --json > doctor.json
python -m d4xenv.doctor cases/kotlin --only-blocked
```

Current state of the 850 cases on the reference host:

| Status | Cases | Meaning |
|---|---:|---|
| `READY` | 759 | every required probe passed |
| `READY_WITH_SHIMS` | 57 | Swift: the dependency snapshot is an external asset, or the image id differs after a local rebuild |
| `BLOCKED_ENV` | 34 | Perl: the case names a build-host-local `perl-defects4j/runtime-*:local` image that no registry distributes |

The 34 Perl rows are a known gap in the dataset, not a host misconfiguration.
`images/manifest.json` on Hugging Face declares 250 images and covers only ArkTS
(50, device), Elixir (100) and Swift (100); there is no Perl entry. The four
`perl-defects4j/runtime-*:local` tags those cases reference exist only on the
machine that built them, and `images/build/` ships no Perl Dockerfile. Reporting
them as `BLOCKED_ENV` is the intended behaviour: they cannot run as declared.

## Runner copies in `scripts/envfix/`

The evaluation path (`d4x compile` / `d4x test`) and the replay path
(`d4x run`) differ in ways the manifests depend on:

* `d4x_apr_strict.localkotlin.py` — `cmd_compile` honours `D4X_CONTAINER_NET`,
  and the Kotlin trigger matcher resolves the trailing-`*` test names that 50 of
  100 cases use (`kotlin_triggers_passed_junit`). Without the wildcard handling
  those cases can never be confirmed and a passing candidate is labelled
  `BLOCKED`.
* `d4x_apr_strict.swift.py` — bind-mounts the real gitdir of a replay worktree
  into the container, sets `safe.directory`, and retries `swift package resolve`
  (GitHub intermittently drops TLS mid-clone).
* `perl_d4x_container.py` — runs a Perl case in its pinned image and sets
  `AUTOMATED_TESTING=1`, which is the upstream switch meaning "unattended":
  it skips the valgrind target, the only thing that reads the dangling
  `sandbox/perl.supp` symlink present in four Cpan::JSON::XS cases.

## Validation status

A 20-case A/B check compared these manifests + runners against the verdicts the
previous (uninstrumented) path produced. Result: **20/20 identical**, covering
seven verdict shapes and six languages. The cases and expected verdicts are in
`tools/d4xenv/tests/known_20.json` terms; the check itself is
`tools/d4xenv/compare_known.py`.

## Determinism

`determinism` in the manifest records what the case needs to be repeatable:
a fixed seed (`D4X_ELIXIR_SEED=0` for order-dependent ExUnit suites), a repeat
count for suites that are genuinely timing dependent (ArkTS UI, Elixir fixed-port
endpoints), and a `flaky_prone` flag so a single run is not reported as a stable
result. `tools/d4xenv/stabilize.py` implements seed pinning, free-port allocation
and pass@1 / pass@N aggregation.

Timeouts are split into `SLOW` (the log kept growing, worth a bigger budget) and
`HANG` (the log froze; the run is killed early). `tools/d4xenv/timeout_guard.py`
implements the freeze detector — a fixed wall-clock timeout cannot tell the two
apart, and this dataset contains both.
