"""Turn a manifest into a concrete execution plan.

The plan is what the runner consumes: an environment dict, container options,
budgets and the determinism policy. Crucially the resolver *enforces* declared
constraints instead of trusting the ambient environment:

  * `network.proxy == "forbidden"` actively clears proxy variables, so a
    host-level proxy cannot leak into a build (the Kotlin failure mode);
  * `network.mode == "offline"` forbids a networked container;
  * `build_env.forbid` globs are rejected if the resulting environment matches.

Every decision is recorded in `plan.rationale` so a verdict can be explained
without reading logs.
"""
from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from typing import Any

PROXY_VARS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
              "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY")


@dataclass
class ExecutionPlan:
    env: dict[str, str]
    container: bool
    network_mode: str
    allow_network: bool
    mounts: list[tuple[str, str, bool]] = field(default_factory=list)
    nofile: int = 65536
    budget: dict[str, int] = field(default_factory=dict)
    determinism: dict[str, Any] = field(default_factory=dict)
    rationale: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations


def _toolchain_paths(manifest: dict, root: str) -> dict[str, str]:
    out = {}
    tc = manifest.get("toolchain") or {}
    jdk = tc.get("jdk") or {}
    if jdk.get("version"):
        hint = jdk.get("path_hint") or f"jdk-{jdk['version']}"
        out["JAVA_HOME"] = f"{root}/{hint}"
    gradle = tc.get("gradle") or {}
    if gradle.get("user_home_hint"):
        out["GRADLE_USER_HOME"] = f"{root}/{gradle['user_home_hint']}"
    rt = tc.get("runtime") or {}
    if rt.get("path_hint"):
        out["__RUNTIME_BIN__"] = f"{root}/{rt['path_hint']}/bin"
    return out


def resolve(manifest: dict, *, toolchain_root: str = "/home/yifeipei/d4x",
            base_env: dict[str, str] | None = None,
            gitdir: str | None = None) -> ExecutionPlan:
    """Build the execution plan for one case."""
    env = dict(base_env if base_env is not None else os.environ)
    rationale: list[str] = []
    violations: list[str] = []

    network = manifest.get("network") or {}
    mode = network.get("mode", "offline")
    iso = manifest.get("isolation") or {}
    budget = dict(manifest.get("budget") or {})
    det = dict(manifest.get("determinism") or {})

    # --- proxy policy -----------------------------------------------------
    # `proxy` may be the legacy string form or the {mode: ...} mapping.
    raw_proxy = network.get("proxy", "none")
    if isinstance(raw_proxy, dict):
        proxy_mode = raw_proxy.get("mode", "none")
        proxy_addr = raw_proxy.get("address", "")
    else:
        proxy_mode = "none" if raw_proxy in ("forbidden", None) else str(raw_proxy)
        proxy_addr = ""

    if proxy_mode == "none":
        cleared = [v for v in PROXY_VARS if env.pop(v, None) is not None]
        if cleared:
            rationale.append(f"cleared proxy vars: {','.join(cleared)}")
    elif proxy_mode == "host":
        kept = [v for v in PROXY_VARS if env.get(v)]
        if kept:
            rationale.append(f"inherited host proxy via {','.join(kept)}")
        else:
            rationale.append("proxy mode host but no proxy in environment")
    elif proxy_mode == "explicit":
        for var in ("http_proxy", "https_proxy"):
            env[var] = proxy_addr
        rationale.append(f"explicit proxy {proxy_addr}")

    # --- toolchain --------------------------------------------------------
    paths = _toolchain_paths(manifest, toolchain_root)
    runtime_bin = paths.pop("__RUNTIME_BIN__", None)
    env.update(paths)
    if runtime_bin:
        env["PATH"] = runtime_bin + ":" + env.get("PATH", "")
    if paths.get("JAVA_HOME"):
        env["PATH"] = paths["JAVA_HOME"] + "/bin:" + env.get("PATH", "")

    # --- declared build switches -----------------------------------------
    for key, value in (manifest.get("build_env") or {}).get("env", {}).items():
        # A few switches are structural rather than literal: they are realised
        # as Gradle properties, not as environment variables.
        if key == "KOTLIN_DAEMON_JVMARGS":
            env["GRADLE_OPTS"] = (env.get("GRADLE_OPTS", "") +
                                  f" -Dkotlin.daemon.jvmargs={value}").strip()
            rationale.append("kotlin daemon jvmargs from manifest")
            continue
        if key.startswith("ORG_GRADLE_"):
            # ORG_GRADLE_CACHING=false means -Dorg.gradle.caching=false
            prop = "org.gradle." + key[len("ORG_GRADLE_"):].lower().replace("_", "-")
            env["GRADLE_OPTS"] = (env.get("GRADLE_OPTS", "") +
                                  f" -D{prop}={value}").strip()
            rationale.append(f"gradle property {prop}={value}")
            continue
        env[key] = value

    jdk_paths = [f"{toolchain_root}/jdk-{v}" for v in ("8", "11", "17", "21", "25")]
    if (manifest.get("toolchain") or {}).get("jdk"):
        # Order matters: JAVA_HOME decides which JDK Gradle runs on. The
        # installations list only lets the *build-logic toolchain* pick an older
        # JDK; if it does not start with JAVA_HOME, Gradle may pick a toolchain
        # JDK as the daemon JVM and fail with "class file version 64.0 > 61.0".
        java_home = env.get("JAVA_HOME", "")
        ordered = [java_home] if java_home else []
        ordered += [p for p in jdk_paths if p != java_home]
        env["GRADLE_OPTS"] = (env.get("GRADLE_OPTS", "") +
                              " -Dorg.gradle.java.installations.paths=" +
                              ",".join(p for p in ordered if p) +
                              " -Dorg.gradle.java.installations.auto-download=false"
                              " -Dorg.gradle.daemon=false -Dorg.gradle.workers.max=1").strip()

    # --- determinism ------------------------------------------------------
    if det.get("seed_env") and det.get("seed") is not None:
        env[det["seed_env"]] = str(det["seed"])
        rationale.append(f"seed {det['seed_env']}={det['seed']}")

    # --- isolation / mounts ----------------------------------------------
    mounts: list[tuple[str, str, bool]] = []
    if iso.get("needs_git_metadata") and gitdir:
        mounts.append((gitdir, gitdir, True))
        env.setdefault("GIT_CONFIG_COUNT", "1")
        env["GIT_CONFIG_KEY_0"] = "safe.directory"
        env["GIT_CONFIG_VALUE_0"] = "*"
        rationale.append(f"bind gitdir {gitdir} read-only")

    # --- enforce forbids --------------------------------------------------
    forbid = (manifest.get("build_env") or {}).get("forbid") or []
    for pattern in forbid:
        for key in env:
            if fnmatch.fnmatch(key, pattern):
                violations.append(f"forbidden env key present: {key} ~ {pattern}")

    if mode == "offline" and network.get("required_hosts"):
        violations.append("offline mode but required_hosts is non-empty")

    allow_network = mode in ("pre_resolve", "live") and not network.get("required_hosts") == ["device"]

    plan = ExecutionPlan(
        env=env,
        container=bool(iso.get("container")),
        network_mode=mode,
        allow_network=allow_network,
        mounts=mounts,
        nofile=int(iso.get("nofile") or 65536),
        budget=budget,
        determinism=det,
        rationale=rationale,
        violations=violations,
    )
    return plan


def container_network_flag(plan: ExecutionPlan, stage: str) -> str:
    """Which docker --network value applies to a given stage.

    `pre_resolve` is only allowed to reach the network during preparation;
    the build/test stages must stay hermetic even for those cases.
    """
    if plan.network_mode == "offline":
        return "none"
    if plan.network_mode == "live":
        return "host"
    return "host" if stage in ("prepare", "resolve") else "none"
