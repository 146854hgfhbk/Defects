#!/usr/bin/env python3
"""d4x_apr_strict shim for selected Perl cases.

The original command runner is imported unchanged. For Perl 5.24 and the
non-threaded Cpanel/Test-Simple cases, this shim changes the local mode emitted
by validator.py into a container invocation and injects the documented Perl
flags. It is intentionally standalone and never edits the original runner.

ENVFIX 2026-11-26: the exact image the 22 cases pin,
docker.1ms.run/library/perl@sha256:ba684dacb39a922febd9677e609320f6753790c1ed2bbfeadc10a59b75ac61cf
(v5.24.4, useithreads=undef), is present on the server and verified, so the
earlier 5.26.3 "provisional fallback" is gone and results are no longer an
approximation.
"""
from __future__ import annotations
import importlib.util
import os
import sys
from pathlib import Path

ORIG = Path(os.environ.get("D4X_ORIG_D4X", "/home/yifeipei/d4x/Defects-pr16/scripts/d4x_apr_strict.py"))
if not ORIG.is_file():
    raise SystemExit(f"original d4x_apr_strict.py missing: {ORIG}")
spec = importlib.util.spec_from_file_location("d4x_apr_strict_original", ORIG)
if spec is None or spec.loader is None:
    raise SystemExit(f"cannot import original runner: {ORIG}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

NONTHREADS = os.environ.get("D4X_PERL_NONTHREADS_IMAGE", "aprbench/perl:5.36.3-nothreads-tieixhash-task5-20261120")
PERL524 = os.environ.get(
    "D4X_PERL_524_IMAGE",
    "docker.1ms.run/library/perl@sha256:ba684dacb39a922febd9677e609320f6753790c1ed2bbfeadc10a59b75ac61cf",
)
PERL536_IMAGE = os.environ.get("D4X_PERL_536_IMAGE", "perl:5.36")
NONTHREAD_CASES = {"PERL-243", "PERL-307"}
PERL536_CASES = {"PERL-026", "PERL-027", "PERL-030"}
PERL524_CASES = {
    # IDs derived from case.json image=docker.1ms.run/library/perl:5.24.
    "PERL-150", "PERL-152", "PERL-156", "PERL-166", "PERL-174", "PERL-175",
    "PERL-178", "PERL-179", "PERL-186", "PERL-188", "PERL-190",
    "PERL-196", "PERL-197", "PERL-241", "PERL-243", "PERL-246",
    "PERL-358", "PERL-360", "PERL-361", "PERL-362", "PERL-364", "PERL-372",
}


def selected_image(cid: str):
    # PERL-243 is both a 5.24 case and a non-threaded requirement; the exact
    # 5.24 image already has useithreads=undef, so it satisfies both.
    if cid in PERL536_CASES:
        return PERL536_IMAGE
    if cid in PERL524_CASES:
        return PERL524
    if cid in NONTHREAD_CASES:
        return NONTHREADS
    return None


def _with_env(args):
    """Add env flags before the image token in a docker run argv."""
    values = {
        "LANG": "C", "LC_ALL": "C", "D4X_PERL_DERIVE_CMD": "1",
        "D4X_PERL_DERIVE_BUILD": "1",
        "D4X_PERL_MAKE_ARGS": 'DEFINE="-Wno-error=declaration-after-statement"',
        # The prepared images carry their own dependency tree; keep checkout
        # modules first without referring to a host-only /home path.
        "PERL5LIB": "lib",
        # Cpanel::JSON::XS (and related XS cases) gate the valgrind "test"
        # target on AUTOMATED_TESTING != 1. Without it the generated Makefile
        # requires sandbox/perl.supp, a dangling absolute symlink
        # (/pro/3gl/CPAN/perl/t/perl.supp) that validator.external_symlink()
        # rejects, so those cases could only ever report BLOCKED. The upstream
        # project defines automated testing as the no-valgrind path, so this is
        # the project's own switch rather than a bypass of the verdict.
        "AUTOMATED_TESTING": "1",
    }
    try:
        image_at = args.index("bash") - 1
    except ValueError:
        image_at = -1
    if image_at < 0:
        return args
    flags = []
    for k, v in values.items():
        flags += ["-e", f"{k}={v}"]
    return args[:image_at] + flags + args[image_at:]


_orig_wrap = mod.wrap_container


def wrap_container(cmd, image, workdir, net=False):
    out = _orig_wrap(cmd, image, workdir, net=net)
    return _with_env(out)


mod.wrap_container = wrap_container

# d4x_apr_strict receives: compile|test CASE --work ... --mode local.
argv = list(sys.argv[1:])
if len(argv) >= 2 and argv[0] in {"compile", "test"}:
    cid = argv[1]
    image = selected_image(cid)
    if image:
        # Replace validator.py's --mode local. Insert --image explicitly so
        # case.json's unavailable docker.1ms.run image is never pulled.
        for i, token in enumerate(argv):
            if token == "--mode" and i + 1 < len(argv):
                argv[i + 1] = "container"
                break
        else:
            argv += ["--mode", "container"]
        if "--image" not in argv:
            argv += ["--image", image]
        os.environ["D4X_PERL_SELECTED_IMAGE"] = image
    else:
        # Non-targeted Perl cases retain the validator's native local path.
        pass
sys.argv = [str(ORIG)] + argv
mod.main()