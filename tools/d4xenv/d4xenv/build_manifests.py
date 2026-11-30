"""Generate `environment/manifest.json` for every case in a dataset checkout.

Usage:
    python3 -m d4xenv.build_manifests --repo /path/to/Defects --dry-run
    python3 -m d4xenv.build_manifests --repo /path/to/Defects --write
    python3 -m d4xenv.build_manifests --repo /path/to/Defects --write --validate-only

The builder is idempotent: it records the sha256 of the case.json it derived
from, so a re-run on unchanged input produces byte-identical output.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from .profiles import build_manifest


def validate(manifest: dict, schema: dict, jsonschema_module=None) -> list[str]:
    """Validate against the bundled schema.

    Uses `jsonschema` when available; otherwise falls back to the structural
    invariants the schema expresses, so the builder still self-checks on hosts
    without the dependency.
    """
    errors: list[str] = []
    if jsonschema_module is not None:
        for err in sorted(jsonschema_module.Draft202012Validator(schema).iter_errors(manifest),
                          key=lambda e: list(e.path)):
            errors.append(f"{'/'.join(str(p) for p in err.path)}: {err.message}")
        return errors

    required = schema.get("required") or []
    for key in required:
        if key not in manifest:
            errors.append(f"missing required field: {key}")
    if manifest.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    net = manifest.get("network") or {}
    if net.get("mode") not in ("offline", "pre_resolve", "live"):
        errors.append("network.mode invalid")
    if net.get("mode") == "offline" and net.get("required_hosts"):
        errors.append("offline case must not declare required hosts")
    for key in ("compile_s", "test_s"):
        if not isinstance((manifest.get("budget") or {}).get(key), int):
            errors.append(f"budget.{key} must be an integer")
    if not isinstance(manifest.get("checks"), list) or not manifest["checks"]:
        errors.append("checks must be a non-empty list")
    for check in manifest.get("checks") or []:
        for key in ("id", "kind", "severity"):
            if key not in check:
                errors.append(f"check missing {key}: {check}")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="d4xenv.build_manifests")
    ap.add_argument("--repo", required=True, help="dataset checkout containing cases/")
    ap.add_argument("--write", action="store_true", help="actually write files")
    ap.add_argument("--dry-run", action="store_true", help="report only (default)")
    ap.add_argument("--languages", default="", help="comma separated filter")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--schema", default=None, help="path to the manifest schema")
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve()
    cases_root = repo / "cases"
    if not cases_root.is_dir():
        raise SystemExit(f"no cases/ under {repo}")

    schema_path = Path(args.schema) if args.schema else \
        Path(__file__).resolve().parent.parent / "schema" / "environment-manifest-1.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8")) if schema_path.is_file() else {}

    try:
        import jsonschema  # type: ignore
    except ImportError:
        jsonschema = None

    langs = {s.strip() for s in args.languages.split(",") if s.strip()}
    case_files = sorted(cases_root.glob("*/*/case.json"))
    if langs:
        case_files = [p for p in case_files if p.parent.parent.name in langs]
    if args.limit:
        case_files = case_files[:args.limit]

    written = same = failed = 0
    problems: list[str] = []
    for case_path in case_files:
        try:
            manifest = build_manifest(case_path)
        except Exception as exc:
            failed += 1
            problems.append(f"{case_path.parent.name}: build failed {type(exc).__name__}: {exc}")
            continue
        errs = validate(manifest, schema, jsonschema)
        if errs:
            failed += 1
            problems.append(f"{case_path.parent.name}: " + "; ".join(errs[:3]))
            continue
        target = case_path.parent / "environment" / "manifest.json"
        text = json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        if args.write:
            if target.is_file() and target.read_text(encoding="utf-8") == text:
                same += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            written += 1
        else:
            digest = hashlib.sha256(text.encode()).hexdigest()[:12]
            print(f"{manifest['case_id']:14s} {manifest['language']:8s} "
                  f"net={manifest['network']['mode']:12s} "
                  f"checks={len(manifest['checks']):2d} {digest}")

    print(f"\ncases={len(case_files)} written={written} unchanged={same} failed={failed}", flush=True)
    for p in problems[:20]:
        print("  ", p)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
