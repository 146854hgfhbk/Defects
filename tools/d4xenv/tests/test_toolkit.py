"""Unit tests for the environment toolkit (no network, no docker required)."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from d4xenv import classify, resolve                # noqa: E402
from d4xenv.build_manifests import validate        # noqa: E402
from d4xenv.profiles import build_manifest         # noqa: E402
from d4xenv.stabilize import RepeatOutcome, free_port, pin_seed, repeat_count  # noqa: E402
from d4xenv import timeout_guard                   # noqa: E402

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "schema" /
                     "environment-manifest-1.schema.json").read_text(encoding="utf-8"))


def make_case(tmp: Path, lang: str, cid: str, body: dict) -> Path:
    d = tmp / "cases" / lang / cid
    (d / "environment").mkdir(parents=True, exist_ok=True)
    (d / "case.json").write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return d / "case.json"


class TestTaxonomy(unittest.TestCase):
    def test_network_is_environment(self):
        a = classify("Could not GET https://plugins.gradle.org/x; Connection refused")
        self.assertEqual(a.category, "ENV_NETWORK")
        self.assertFalse(a.counts_against_model)

    def test_gnutls_is_network(self):
        a = classify("fatal: unable to access ... GnuTLS recv error (-110)")
        self.assertEqual(a.category, "ENV_NETWORK")

    def test_dubious_ownership_is_isolation(self):
        a = classify("fatal: detected dubious ownership in repository at '/work/.build/x'")
        self.assertEqual(a.category, "ENV_ISOLATION")

    def test_not_a_git_repository_is_isolation(self):
        a = classify("fatal: not a git repository: /home/u/repo.git/worktrees/buggy")
        self.assertEqual(a.category, "ENV_ISOLATION")

    def test_toolchain_mismatch(self):
        a = classify("error: Unsupported class file major version 65")
        self.assertEqual(a.category, "ENV_TOOLCHAIN")

    def test_model_compile_on_candidate_lines(self):
        log = "e: file:///w/Foo.kt:42:7 Unresolved reference 'bar'"
        a = classify(log, {"Foo.kt": {42}})
        self.assertEqual(a.category, "MODEL_COMPILE")
        self.assertTrue(a.counts_against_model)

    def test_compile_error_off_candidate_lines_is_not_model(self):
        log = "e: file:///w/Foo.kt:42:7 Unresolved reference 'bar'"
        a = classify(log, {"Foo.kt": {100}})
        self.assertEqual(a.category, "UNKNOWN")
        self.assertFalse(a.counts_against_model)

    def test_daemon_crash_is_environment(self):
        log = ("e: The daemon has terminated unexpectedly on startup\n"
               "e: Failed connecting to the daemon in 4 retries")
        a = classify(log)
        self.assertIn(a.category, ("ENV_ISOLATION", "ENV_TOOLCHAIN", "UNKNOWN"))

    def test_oom_is_quota(self):
        a = classify("java.lang.OutOfMemoryError: Java heap space")
        self.assertEqual(a.category, "ENV_QUOTA")

    def test_compile_error_outranks_dependency_noise(self):
        # Elixir emits hex fetch noise before the real compiler verdict; the
        # verdict must win, otherwise a model defect is filed as an env failure.
        log = ("Failed to fetch record for credo (using cache instead)\n"
               "Failed to fetch record for ex_doc (using cache instead)\n"
               "\n== Compilation error in file lib/absinthe/schema/notation.ex ==\n"
               "** (CompileError) lib/absinthe/schema/notation.ex: cannot compile module")
        a = classify(log)
        self.assertEqual(a.category, "MODEL_COMPILE")
        self.assertTrue(a.counts_against_model)

    def test_r_not_found_is_toolchain(self):
        a = classify("$ mkdir -p .d4x-lib && R CMD INSTALL -l .d4x-lib .\n"
                     "/bin/sh: 1: R: not found")
        self.assertEqual(a.category, "ENV_TOOLCHAIN")


class TestResolve(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = "/mnt/toolchain"

    def tearDown(self):
        self.tmp.cleanup()

    def _manifest(self, lang, cid, body):
        path = make_case(Path(self.tmp.name), lang, cid, body)
        return build_manifest(path)

    def test_kotlin_uses_private_home_and_keeps_host_proxy(self):
        m = self._manifest("kotlin", "KOTLIN-145", {"id": "KOTLIN-145",
                                                    "build": {"java_version": 17}})
        plan = resolve(m, toolchain_root=self.root,
                       base_env={"PATH": "/usr/bin", "https_proxy": "http://127.0.0.1:17891"})
        # kotlin declares proxy.mode=host: the baseline builds reached Maven /
        # Plugin Portal through the host proxy, so it is inherited. Banning every
        # proxy made a direct connection time out (KOTLIN-200).
        self.assertIn("https_proxy", plan.env)
        self.assertEqual(plan.env["GRADLE_USER_HOME"],
                         f"{self.root}/gradle-home-separate")
        self.assertIn("-Dorg.gradle.caching=false", plan.env.get("GRADLE_OPTS", ""))
        self.assertTrue(plan.ok)
        self.assertTrue(any("inherited host proxy" in r for r in plan.rationale))

    def test_offline_language_strips_proxy(self):
        m = self._manifest("lua", "EV-LU-001", {"id": "EV-LU-001"})
        plan = resolve(m, toolchain_root=self.root,
                       base_env={"PATH": "/usr/bin", "https_proxy": "http://127.0.0.1:17891"})
        # lua declares proxy.mode=none: a dead local proxy must not leak in.
        self.assertNotIn("https_proxy", plan.env)
        self.assertTrue(any("cleared proxy" in r for r in plan.rationale))

    def test_swift_binds_gitdir(self):
        m = self._manifest("swift", "SWIFT-D009",
                           {"id": "SWIFT-D009",
                            "runtime_release": {"image_id": "sha256:" + "a" * 64}})
        plan = resolve(m, toolchain_root=self.root, gitdir="/h/repo.git")
        self.assertTrue(plan.container)
        self.assertEqual(plan.mounts, [("/h/repo.git", "/h/repo.git", True)])
        self.assertEqual(plan.env["GIT_CONFIG_KEY_0"], "safe.directory")

    def test_offline_forbids_network(self):
        m = self._manifest("lua", "EV-LU-001", {"id": "EV-LU-001"})
        plan = resolve(m, toolchain_root=self.root)
        self.assertEqual(plan.network_mode, "offline")
        self.assertFalse(plan.allow_network)
        self.assertEqual(timeout_guard and
                         __import__("d4xenv").container_network_flag(plan, "test"), "none")

    def test_pre_resolve_network_only_during_prepare(self):
        m = self._manifest("elixir", "ELIXIR-001", {"id": "ELIXIR-001"})
        plan = resolve(m, toolchain_root=self.root)
        flag = __import__("d4xenv").container_network_flag
        self.assertEqual(flag(plan, "prepare"), "host")
        self.assertEqual(flag(plan, "test"), "none")

    def test_seed_is_pinned(self):
        m = self._manifest("elixir", "ELIXIR-002", {"id": "ELIXIR-002"})
        plan = resolve(m, toolchain_root=self.root)
        self.assertEqual(plan.env["D4X_ELIXIR_SEED"], "0")


class TestManifestBuild(unittest.TestCase):
    def test_every_language_builds_and_validates(self):
        bodies = {
            "kotlin": {"id": "K", "build": {"java_version": 21}},
            "swift": {"id": "S", "runtime_release": {"image_id": "sha256:" + "b" * 64}},
            "perl": {"id": "P", "environment": {"container": {
                "image": "docker.1ms.run/library/perl",
                "digest": "sha256:" + "c" * 64}}},
            "elixir": {"id": "E"},
            "julia": {"id": "J", "language_version": "1.10.12"},
            "lua": {"id": "L"},
            "r": {"id": "R"},
            "dart": {"id": "D", "language_version": "3.5.4"},
            "arkts": {"id": "A"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            for lang, body in bodies.items():
                path = make_case(Path(tmp), lang, f"{lang.upper()}-001", body)
                m = build_manifest(path)
                errs = validate(m, SCHEMA)
                self.assertEqual(errs, [], f"{lang}: {errs}")
                self.assertEqual(m["language"], lang)
                self.assertTrue(m["checks"])

    def test_perl_pins_exact_digest_and_sets_automated_testing(self):
        with tempfile.TemporaryDirectory() as tmp:
            digest = "sha256:" + "d" * 64
            path = make_case(Path(tmp), "perl", "PERL-364",
                             {"id": "PERL-364", "environment": {"container": {
                                 "image": "docker.1ms.run/library/perl",
                                 "digest": digest}}})
            m = build_manifest(path)
            self.assertEqual(m["toolchain"]["image"]["digest"], digest)
            self.assertEqual(m["build_env"]["env"]["AUTOMATED_TESTING"], "1")
            self.assertTrue(m["isolation"]["needs_absolute_paths"])
            self.assertTrue(any(c["kind"] == "docker_image" for c in m["checks"]))

    def test_dart_unsound_below_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_case(Path(tmp), "dart", "DART-1",
                             {"id": "DART-1", "language_version": "2.19.6"})
            m = build_manifest(path)
            self.assertEqual(m["build_env"]["env"]["D4X_DART_UNSOUND"], "1")

    def test_offline_with_hosts_is_rejected(self):
        m = {"schema_version": 1, "case_id": "X", "language": "lua",
             "network": {"mode": "offline", "required_hosts": ["example.com"]},
             "budget": {"compile_s": 1, "test_s": 1},
             "determinism": {}, "isolation": {}, "toolchain": {},
             "build_env": {"env": {}, "forbid": []},
             "checks": [{"id": "c", "kind": "disk", "severity": "required"}]}
        errs = validate(m, SCHEMA)
        self.assertTrue(any("offline" in e for e in errs))


class TestStabilize(unittest.TestCase):
    def test_free_port_binds(self):
        port = free_port()
        self.assertGreater(port, 1023)

    def test_pin_seed(self):
        env = pin_seed({"A": "1"}, {"seed_env": "SEED", "seed": "0"})
        self.assertEqual(env["SEED"], "0")
        self.assertEqual(env["A"], "1")

    def test_repeat_count(self):
        self.assertEqual(repeat_count({"flaky_prone": False}), 1)
        self.assertEqual(repeat_count({"flaky_prone": True, "repeat": 3}), 3)
        self.assertEqual(repeat_count({"flaky_prone": True}), 3)

    def test_repeat_outcome_flaky(self):
        out = RepeatOutcome(["PASS", "FAIL", "PASS"]).summary()
        self.assertTrue(out["flaky"])
        self.assertTrue(out["pass_at_1"])
        self.assertFalse(out["pass_at_n"])


class TestTimeoutGuard(unittest.TestCase):
    # Commands are expressed with the running interpreter so the tests are
    # portable across Windows and Linux hosts.
    PY = f'"{sys.executable}"'

    def test_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "s.log"
            out = timeout_guard.run_guarded(
                f"{self.PY} -c \"print('hello')\"", log,
                timeout_s=30, freeze_window_s=5, poll=0.1)
            self.assertEqual(out.state, timeout_guard.DONE)
            self.assertEqual(out.returncode, 0)
            self.assertIn("hello", out.last_line)

    def test_hang_detected_when_log_freezes(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "s.log"
            # emit one byte, then sleep well past the freeze window
            cmd = (f"{self.PY} -c \"import sys,time; sys.stdout.write('x'); "
                   f"sys.stdout.flush(); time.sleep(30)\"")
            out = timeout_guard.run_guarded(cmd, log, timeout_s=60,
                                            freeze_window_s=2, poll=0.2)
            self.assertEqual(out.state, timeout_guard.HANG)
            self.assertTrue(out.notes)

    def test_slow_when_log_keeps_growing(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "s.log"
            # one line, prints and flushes repeatedly so the log keeps growing
            cmd = (f"{self.PY} -c \"import time; "
                   f"[print(i, flush=True) or time.sleep(0.4) for i in range(10)]\"")
            out = timeout_guard.run_guarded(cmd, log, timeout_s=1.2,
                                            freeze_window_s=30, poll=0.2)
            self.assertEqual(out.state, timeout_guard.SLOW)

    def test_verdict_mapping(self):
        o = timeout_guard.StageOutcome(timeout_guard.HANG, None, 1.0, 1, 3, 2.0,
                                       notes=["log frozen"])
        self.assertEqual(timeout_guard.verdict_for(o)["tier"], timeout_guard.HANG)

    def test_env_is_passed_to_the_child(self):
        # A dropped env silently made every instrumented run use the parent's
        # environment, so D4X_CONTAINER_NET / JAVA_HOME never reached the runner.
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "e.log"
            env = {"PATH": os.environ.get("PATH", ""), "D4X_PROBE": "sentinel-42"}
            cmd = (f"{self.PY} -c \"import os;print(os.environ.get('D4X_PROBE'))\"")
            out = timeout_guard.run_guarded(cmd, log, timeout_s=30,
                                            freeze_window_s=10, poll=0.1, env=env)
            self.assertEqual(out.state, timeout_guard.DONE)
            self.assertIn("sentinel-42", log.read_text(encoding="utf-8", errors="replace"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
