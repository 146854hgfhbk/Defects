"""Per-language derivation rules for environment manifests.

Each profile turns one `case.json` into the machine-executable fields the runner
needs. The rules encode what this project learned the hard way: a container
image digest is authoritative over a host interpreter, a shared mutable Gradle
home is not acceptable, a Swift replay tree is a git worktree, and so on.

Nothing here reads the network; every field is derived from declared case data
plus the language-level defaults below.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

TOOLCHAIN_ROOT_HINT = "/home/yifeipei/d4x"

# Languages whose replay trees are git worktrees whose .git points at a host
# absolute path, so the real gitdir has to be bound into the container.
WORKTREE_LANGUAGES = {"swift"}

# Languages executed inside a container.
CONTAINER_LANGUAGES = {"swift", "elixir", "perl"}

DEFAULT_BUDGET = {
    "compile_s": 1800,
    "test_s": 1800,
    "wall_s": 5400,
    "rss_mb": 4096,
}

# Languages that need a bigger compile budget because the build is genuinely
# large (IntelliJ-sized Gradle builds, TeX distributions).
LARGE_BUILD_LANGUAGES = {"kotlin"}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def case_json_sha256(case_path: Path) -> str:
    return _sha256_bytes(case_path.read_bytes())


def _norm_version(value: Any) -> str | None:
    """Pull a dotted numeric version out of whatever the case declares.

    A JDK is often declared as the bare integer 21, so a single numeric segment
    must be accepted; requiring "x.y" silently fell back to the profile default
    and ran KOTLIN-176 on JDK 17 instead of 21.
    """
    import re

    if value is None or isinstance(value, bool):
        return None
    m = re.search(r"\d+(?:\.\d+)*", str(value).strip())
    return m.group(0) if m else None


def _lang_of(case_path: Path) -> str:
    # cases/<lang>/<CASE>/case.json
    return case_path.parent.parent.name


def _image_entry(ref: str, digest: str, probe: str, expect: str,
                 digest_severity: str = "required") -> dict:
    """Build an image requirement, omitting an empty digest.

    The schema treats a digest as authoritative when present, so an absent
    digest must be represented by omission rather than by an empty string.

    `digest_severity` exists because two very different pins are in play:
      * registry pins (Perl): the digest comes from the public registry and must
        match exactly — a mismatch means the wrong interpreter is installed;
      * reference-host image ids (Swift): the id was recorded on the author's
        machine, and a locally rebuilt image legitimately has a different id,
        so only the *tag* is portable and the id is advisory.
    """
    entry = {"ref": ref or "", "probe": probe, "expect": expect,
             "digest_severity": digest_severity}
    if digest and re.fullmatch(r"sha256:[0-9a-f]{64}", str(digest)):
        entry["digest"] = digest
    return entry


def _repo_root(case_path: Path) -> Path:
    # <repo>/cases/<lang>/<CASE>/case.json
    return case_path.parents[3]


def _swift_tag_map(case_path: Path) -> dict:
    """image_id -> local tag, as recorded by the dataset."""
    path = _repo_root(case_path) / "metadata" / "image-tags.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("swift") or {}
    except (OSError, ValueError):
        return {}


def _container(case: dict) -> dict:
    env = case.get("environment") or {}
    return env.get("container") or {}


def _runtime_release(case: dict) -> dict:
    rel = case.get("runtime_release")
    return rel if isinstance(rel, dict) else {}


def _net_from_snapshot(case: dict, lang: str) -> dict:
    """Decide the declared network contract for a case.

    Two independent things are declared here:

      * `mode` — whether the build may reach a network at all:
        `offline` (never), `pre_resolve` (only while fetching dependencies),
        `live` (tests themselves reach out).
      * `proxy.mode` — whether it must go through a proxy when it does:
        `none` (strip all proxy vars), `host` (inherit the host's proxy),
        `explicit` (use the address below).

    These must stay separate. Clearing the dead 17891 proxy was a fix; banning
    every proxy was an over-correction that broke cases whose build genuinely
    needs one (KOTLIN-200 timed out on a direct connection).
    """
    env = case.get("environment") or {}
    snap = None
    for name in ("dependency-cache.tar.gz", "dependencies.tar.gz"):
        declared = env.get(name)
        if isinstance(declared, dict) and declared.get("sha256"):
            snap = {"path": f"environment/{name}", "kind": "dependency_cache",
                    "sha256": declared["sha256"]}
            break
    runtime = _runtime_release(case)
    for asset in runtime.get("assets") or []:
        if isinstance(asset, dict) and asset.get("kind") == "dependency_cache":
            snap = {"path": asset.get("case_relative_path", ""),
                    "kind": "dependency_cache",
                    "sha256": asset.get("sha256", ""),
                    # the asset is referenced from a store outside the checkout
                    "external": bool(asset.get("remote_path"))}
            break

    pre_resolve = lang in {"swift", "elixir"}
    mode = "pre_resolve" if pre_resolve else "offline"
    # Languages whose baseline runs relied on the host proxy keep it.
    proxy_mode = "host" if lang in {"kotlin", "elixir", "swift"} else "none"
    network = {"mode": mode, "required_hosts": [],
               "proxy": {"mode": proxy_mode}}
    if snap and snap.get("sha256"):
        network["snapshot"] = snap
    return network


def _checks(lang: str, toolchain: dict, network: dict, isolation: dict) -> list[dict]:
    """Expand the manifest into individually executable probes for `doctor`."""
    checks: list[dict] = []

    if toolchain.get("jdk"):
        jdk = toolchain["jdk"]
        checks.append({
            "id": f"jdk:{jdk['version']}",
            "kind": "command",
            "severity": "required",
            "cmd": f"{TOOLCHAIN_ROOT_HINT}/{jdk.get('path_hint', 'jdk-' + jdk['version'])}/bin/java -version",
            "expect": jdk.get("expect", r'version "'),
            "timeout_s": 30,
            "message": f"JDK {jdk['version']} not usable at the declared path",
        })

    if toolchain.get("gradle"):
        g = toolchain["gradle"]
        checks.append({
            "id": f"gradle:{g.get('version', 'any')}",
            "kind": "file_sha256",
            "severity": "advisory",
            "path": f"{TOOLCHAIN_ROOT_HINT}/{g.get('user_home_hint', 'gradle-home')}/gradle.properties",
            "expect": "absent",
            "timeout_s": 10,
            "message": "private Gradle home must not carry a shared gradle.properties",
        })
        checks.append({
            "id": "gradle:proxy-forbidden",
            "kind": "env_absent",
            "severity": "required",
            "expect": "http_proxy,https_proxy,HTTP_PROXY,HTTPS_PROXY,http.nonProxyHosts",
            "timeout_s": 5,
            "message": "a host-level proxy would leak into the build",
        })

    if toolchain.get("image"):
        img = toolchain["image"]
        checks.append({
            "id": "image:digest",
            "kind": "docker_image",
            "severity": "required",
            "image": img["ref"],
            "digest": img.get("digest", ""),
            "digest_severity": img.get("digest_severity", "required"),
            "timeout_s": 30,
            "message": "pinned image digest is not present locally",
        })
        if img.get("probe"):
            checks.append({
                "id": "image:runtime",
                "kind": "docker_run",
                "severity": "required",
                "image": img["ref"],
                "cmd": img["probe"],
                "expect": img.get("expect", ""),
                "timeout_s": 60,
                "message": "image runtime version does not match the case pin",
            })

    if toolchain.get("runtime"):
        rt = toolchain["runtime"]
        if rt.get("probe"):
            checks.append({
                "id": f"runtime:{rt.get('name', lang)}",
                "kind": "command",
                "severity": "required",
                "cmd": rt["probe"],
                "expect": rt.get("expect", ""),
                "timeout_s": 30,
                "message": f"{rt.get('name', lang)} runtime missing or wrong version",
            })

    if network.get("snapshot"):
        snap = network["snapshot"]
        # Assets that live outside the checkout (declared with a remote path)
        # are fetched by the runner; their absence here is a warning, not a
        # reason to refuse the case.
        severity = "advisory" if snap.get("external") else "required"
        checks.append({
            "id": "snapshot:sha256",
            "kind": "file_sha256",
            "severity": severity,
            "path": snap["path"],
            "sha256": snap["sha256"],
            "timeout_s": 120,
            "message": "dependency snapshot is missing or its hash changed",
        })

    if isolation.get("needs_git_metadata"):
        checks.append({
            "id": "git:worktree-gitdir",
            "kind": "git_layout",
            "severity": "advisory",
            "path": ".",
            "timeout_s": 10,
            "message": ".git points at a host path; the runner must bind the gitdir into the container",
        })

    if isolation.get("needs_absolute_paths"):
        checks.append({
            "id": "isolation:absolute-symlinks",
            "kind": "symlink",
            "severity": "advisory",
            "path": ".",
            "timeout_s": 10,
            "message": "case contains absolute symlinks that only resolve on the author host",
        })

    if isolation.get("requires_device"):
        checks.append({
            "id": "device:emulator",
            "kind": "docker_image",
            "severity": "required",
            "image": (toolchain.get("device") or {}).get("image", "d4x-ohos-emu:1"),
            "digest": "",
            "timeout_s": 30,
            "message": "no emulator/device image available; ArkTS cannot run",
        })

    checks.append({
        "id": "disk:free",
        "kind": "disk",
        "severity": "required",
        "expect": "100",
        "timeout_s": 10,
        "message": "less than the configured free-space floor",
    })
    return checks


def profile_kotlin(case: dict) -> dict:
    build = case.get("build") or {}
    jdk = _norm_version(build.get("java_version")) or "17"
    gradle = _norm_version(build.get("gradle_version")) or "any"
    toolchain = {
        "jdk": {"version": jdk, "path_hint": f"jdk-{jdk}",
                "probe": "java -version", "expect": r'version "'},
        # A private user home per run, plus the shared read-only dependency
        # cache: the shared home's gradle.properties carried a dead proxy and
        # a mutable build cache, both of which silently corrupted verdicts.
        "gradle": {"version": gradle, "user_home_hint": "gradle-home-separate",
                   "read_only_dep_cache": True},
    }
    isolation = {"container": False, "needs_git_metadata": False,
                 "needs_absolute_paths": False, "nofile": 65536}
    # mode=pre_resolve: Gradle may fetch missing dependencies, but the test step
    # stays offline. proxy=host: baseline runs reached Maven / Plugin Portal
    # through the host proxy; stripping it made a direct connection time out
    # (KOTLIN-200). Forbidding *every* proxy was an over-correction.
    network = {"mode": "pre_resolve", "required_hosts": [],
               "proxy": {"mode": "host"}}
    env = {
        # The Kotlin compile daemon aborts when GC auto-selection fails.
        "KOTLIN_DAEMON_JVMARGS": "-XX:-UseParallelGC -Xmx4g",
        "ANDROID_HOME": f"{TOOLCHAIN_ROOT_HINT}/android-sdk",
        "ANDROID_SDK_ROOT": f"{TOOLCHAIN_ROOT_HINT}/android-sdk",
        "GRADLE_RO_DEP_CACHE": f"{TOOLCHAIN_ROOT_HINT}/gradle-home/caches",
        # A cached test task produces no JUnit XML, so the trigger-identity
        # check would see zero reports and mislabel a PASS as BLOCKED.
        "ORG_GRADLE_CACHING": "false",
        "ORG_GRADLE_CONFIGURATION_CACHE": "false",
    }
    budget = dict(DEFAULT_BUDGET, compile_s=5400, wall_s=9000)
    return {"toolchain": toolchain, "network": network, "isolation": isolation,
            "build_env": {"env": env,
                          "forbid": ["systemProp.*proxy*", "org.gradle.caching=true"]},
            "budget": budget,
            "determinism": {"seed_env": None, "seed": None, "retries": 0,
                            "flaky_prone": "TeXiFy" in json.dumps(case)[:200000],
                            "repeat": 1,
                            "notes": "trigger names may carry a trailing '*' wildcard"}}


def profile_swift(case: dict) -> dict:
    runtime = _runtime_release(case)
    image_id = runtime.get("image_id") or ""
    toolchain = {"image": _image_entry(runtime.get("image_name") or image_id or "",
                                       image_id, "swift --version",
                                       r"Swift version")}
    network = {"mode": "pre_resolve", "required_hosts": [],
               "proxy": {"mode": "none"}}
    for asset in runtime.get("assets") or []:
        if isinstance(asset, dict) and asset.get("kind") == "dependency_cache":
            network["snapshot"] = {"path": asset.get("case_relative_path", ""),
                                   "kind": "dependency_cache",
                                   "sha256": asset.get("sha256", "")}
            break
    isolation = {"container": True, "needs_git_metadata": True,
                 "needs_absolute_paths": False, "nofile": 65536}
    env = {"D4X_SWIFT_RESOLVE_ATTEMPTS": "3"}
    # SwiftPM resolves over the host proxy during the pre_resolve stage.
    network["proxy"] = {"mode": "host"}
    return {"toolchain": toolchain, "network": network, "isolation": isolation,
            "build_env": {"env": env, "forbid": []},
            "budget": dict(DEFAULT_BUDGET, compile_s=3600, test_s=2400),
            "determinism": {"seed_env": None, "seed": None, "retries": 1,
                            "flaky_prone": False, "repeat": 1,
                            "notes": "network only during package resolve"}}


def profile_perl(case: dict) -> dict:
    cont = _container(case)
    image = cont.get("image") or ""
    digest = cont.get("digest") or ""
    toolchain = {
        "image": _image_entry(image or "perl:5.36", digest,
                              "perl -e 'print $^V'", r"v5\.\d+"),
    }
    isolation = {"container": True, "needs_git_metadata": False,
                 # four Cpanel::JSON::XS cases carry a dangling absolute
                 # symlink (sandbox/perl.supp) that only resolves upstream
                 "needs_absolute_paths": True, "nofile": 65536}
    env = {
        "LANG": "C", "LC_ALL": "C",
        "D4X_PERL_DERIVE_CMD": "1", "D4X_PERL_DERIVE_BUILD": "1",
        "D4X_PERL_MAKE_ARGS": 'DEFINE="-Wno-error=declaration-after-statement"',
        "PERL5LIB": "lib",
        # upstream switch meaning "unattended": skips the valgrind target, which
        # is the only thing that reads sandbox/perl.supp
        "AUTOMATED_TESTING": "1",
    }
    return {"toolchain": toolchain,
            "network": {"mode": "offline", "required_hosts": [], "proxy": {"mode": "none"}},
            "isolation": isolation,
            "build_env": {"env": env, "forbid": []},
            "budget": dict(DEFAULT_BUDGET, compile_s=900, test_s=900),
            "determinism": {"seed_env": None, "seed": None, "retries": 0,
                            "flaky_prone": False, "repeat": 1}}


def profile_elixir(case: dict) -> dict:
    cont = _container(case) or case.get("environment") or {}
    image = cont.get("image") or ""
    digest = cont.get("digest") or ""
    toolchain = {}
    if image:
        toolchain["image"] = _image_entry(image, digest, "elixir --version",
                                          r"Elixir \d+\.\d+")
    isolation = {"container": True, "needs_git_metadata": False,
                 "needs_absolute_paths": False, "nofile": 65536}
    env = {"D4X_ELIXIR_COMPILE_ENV": "test",
           # ExUnit randomises test order; pinning the seed removes a real
           # source of order-dependent flakiness.
           "D4X_ELIXIR_SEED": "0"}
    return {"toolchain": toolchain,
            # hex needs the network to resolve deps and the host proxy to reach it
            "network": {"mode": "pre_resolve", "required_hosts": [],
                        "proxy": {"mode": "host"}},
            "isolation": isolation,
            "build_env": {"env": env, "forbid": []},
            "budget": dict(DEFAULT_BUDGET, compile_s=2400, test_s=1800),
            "determinism": {"seed_env": "D4X_ELIXIR_SEED", "seed": "0",
                            "retries": 1,
                            # a fixed-port Endpoint causes eaddrinuse races
                            "flaky_prone": True, "repeat": 3,
                            "notes": "one isolated netns per run avoids port reuse"}}


def profile_julia(case: dict) -> dict:
    ver = _norm_version(case.get("language_version")) or "1.10.12"
    toolchain = {"runtime": {"name": "julia", "version": ver,
                             "path_hint": f"julia-{ver}",
                             "probe": f"{TOOLCHAIN_ROOT_HINT}/julia-{ver}/bin/julia --version",
                             "expect": r"julia version"}}
    env = {}
    if case.get("id") == "JULIA-490":
        env["D4X_JULIA_PRECOMPILE"] = "1"
    return {"toolchain": toolchain,
            "network": {"mode": "offline", "required_hosts": [], "proxy": {"mode": "none"}},
            "isolation": {"container": False, "needs_git_metadata": False,
                          "needs_absolute_paths": False, "nofile": 65536},
            "build_env": {"env": env, "forbid": []},
            "budget": dict(DEFAULT_BUDGET),
            "determinism": {"seed_env": None, "seed": None, "retries": 0,
                            "flaky_prone": False, "repeat": 1}}


def profile_lua(case: dict) -> dict:
    return {"toolchain": {},
            "network": {"mode": "offline", "required_hosts": [], "proxy": {"mode": "none"}},
            "isolation": {"container": False, "needs_git_metadata": False,
                          "needs_absolute_paths": False, "nofile": 65536},
            "build_env": {"env": {
                "LUA54": "1",
                "LUA_PATH": "./lua/?.lua;./lua/?/init.lua;./src/?.lua;./src/?/init.lua;;",
                "LUA_CPATH": f"{TOOLCHAIN_ROOT_HINT}/luarocks-tree/lib/lua/5.4/?.so;;",
            }, "forbid": []},
            "budget": dict(DEFAULT_BUDGET),
            "determinism": {"seed_env": None, "seed": None, "retries": 0,
                            "flaky_prone": False, "repeat": 1}}


def profile_r(case: dict) -> dict:
    # R lives in the micromamba env; without this PATH `R CMD INSTALL` fails with
    # "R: not found", which the toolkit must report as ENV_TOOLCHAIN, not as a
    # candidate defect.
    r_bin = "/home/yifeipei/tools/micromamba/root/envs/d4x/bin"
    toolchain = {"runtime": {"name": "R", "version": "4.4",
                             "path_hint": "tools/micromamba/root/envs/d4x/bin",
                             "probe": f"{r_bin}/R --version",
                             "expect": r"R version"}}
    return {"toolchain": toolchain,
            "network": {"mode": "offline", "required_hosts": [], "proxy": {"mode": "none"}},
            "isolation": {"container": False, "needs_git_metadata": False,
                          "needs_absolute_paths": False, "nofile": 65536},
            "build_env": {"env": {
                "D4X_R_CASE_LIB": "1",
                "NOT_CRAN": "true",
            }, "forbid": []},
            "budget": dict(DEFAULT_BUDGET),
            "determinism": {"seed_env": None, "seed": None, "retries": 0,
                            "flaky_prone": False, "repeat": 1}}


def profile_dart(case: dict) -> dict:
    # `language_version` can be truncated ("3.10") while `sdk_version` carries
    # the real directory ("3.10.0"). Prefer whichever has more components, so
    # DART-1401 resolves to an installed SDK instead of a missing dart-3.10.
    candidates = [_norm_version(case.get("language_version")),
                  _norm_version(case.get("sdk_version")), "2.19.6"]
    ver = max((v for v in candidates if v),
              key=lambda v: (v.count("."), v))
    major = int(ver.split(".")[0])
    toolchain = {"runtime": {"name": "dart", "version": ver,
                             "path_hint": f"dart-{ver}",
                             "probe": f"{TOOLCHAIN_ROOT_HINT}/dart-{ver}/bin/dart --version",
                             # Dart 1.x prints "Dart VM version", 2.x+ "Dart SDK"
                             "expect": r"Dart (VM version|SDK)"}}
    env = {"PUB_CACHE": f"{TOOLCHAIN_ROOT_HINT}/pub-cache-{ver}"}
    if major < 3:
        env["D4X_DART_UNSOUND"] = "1"
    return {"toolchain": toolchain,
            "network": {"mode": "offline", "required_hosts": [], "proxy": {"mode": "none"}},
            "isolation": {"container": False, "needs_git_metadata": False,
                          "needs_absolute_paths": False, "nofile": 65536},
            "build_env": {"env": env, "forbid": []},
            "budget": dict(DEFAULT_BUDGET),
            "determinism": {"seed_env": None, "seed": None, "retries": 0,
                            "flaky_prone": False, "repeat": 1}}


def profile_arkts(case: dict) -> dict:
    # ArkTS needs an emulator/device, which is not a network host; declare it as
    # a toolchain requirement so `doctor` reports it as BLOCKED_ENV rather than
    # pretending the case can run offline on any machine.
    toolchain = {"device": {"kind": "emulator", "image": "d4x-ohos-emu:1"}}
    return {"toolchain": toolchain,
            "network": {"mode": "offline", "required_hosts": [], "proxy": {"mode": "none"}},
            "isolation": {"container": True, "needs_git_metadata": False,
                          "needs_absolute_paths": False, "nofile": 65536,
                          "requires_device": True},
            "build_env": {"env": {}, "forbid": []},
            "budget": dict(DEFAULT_BUDGET, compile_s=3600, test_s=3600),
            "determinism": {"seed_env": None, "seed": None, "retries": 0,
                            "flaky_prone": True, "repeat": 3,
                            "notes": "requires an emulator/device; UI timing dependent"}}


PROFILES = {
    "kotlin": profile_kotlin,
    "swift": profile_swift,
    "perl": profile_perl,
    "elixir": profile_elixir,
    "julia": profile_julia,
    "lua": profile_lua,
    "r": profile_r,
    "dart": profile_dart,
    "arkts": profile_arkts,
}


def build_manifest(case_path: Path) -> dict:
    """Derive one manifest dict from a case.json path."""
    case = json.loads(case_path.read_text(encoding="utf-8-sig"))
    lang = _lang_of(case_path)
    case.setdefault("id", case_path.parent.name)
    profile = PROFILES[lang](case)

    network = profile.get("network") or {}
    iso = profile["isolation"]
    toolchain = profile.get("toolchain") or {}

    # Swift records a reference-host image id, which a locally rebuilt image
    # will not match; the portable identity is the tag in metadata/image-tags.json.
    if lang == "swift" and toolchain.get("image"):
        img = toolchain["image"]
        tag = _swift_tag_map(case_path).get(img.get("digest") or "")
        if tag:
            img["ref"] = tag
        img["digest_severity"] = "advisory"
        toolchain["image"] = img

    # A declared snapshot that is not physically in the checkout is an external
    # asset the runner has to fetch; its absence must be a warning, not a veto.
    snap = (network or {}).get("snapshot")
    if snap and snap.get("path"):
        if not (case_path.parent / snap["path"]).exists():
            snap["external"] = True
            network["snapshot"] = snap

    manifest = {
        "schema_version": 1,
        "case_id": case["id"],
        "language": lang,
        "derived_from": {
            "case_json_sha256": case_json_sha256(case_path),
            "builder": "d4xenv.build_manifests@1",
        },
        "toolchain": toolchain,
        "network": network,
        "build_env": profile.get("build_env") or {"env": {}, "forbid": []},
        "isolation": iso,
        "budget": profile["budget"],
        "determinism": profile["determinism"],
    }
    manifest["checks"] = _checks(lang, toolchain, network, iso)
    return manifest
