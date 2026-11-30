"""Run the 20 known cases through the instrumented validator and diff verdicts.

A/B contract: the only differences from the run that produced the baseline are
   * environment comes from the case manifest (resolve()),
   * the stage runner is timeout_guard (SLOW/HANG tiering),
   * compile-failure attribution is widened by taxonomy.
Tree copying, candidate application and every per-language verdict rule stay
untouched, so any verdict change is attributable to the three seams.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import sys
from pathlib import Path

PENDING = Path("/mnt/data/users/yifeipei/pending_not_run_retest_20261122")
RECOVERY = Path("/mnt/data/users/yifeipei/not_run_recovery_20261123")
TOOLCHAIN_ROOT = "/home/yifeipei/d4x"

# One runner copy per language, matching the baseline runs.
# Elixir and the other local-mode languages go through the same patched copy as
# Kotlin: that is the one with the cmd_compile network fix. Leaving them off
# this table silently pointed them at the pristine runner, so D4X_CONTAINER_NET
# never reached cmd_compile and Elixir always ran on --network none.
DEFAULT_D4X = "/home/yifeipei/d4x/Defects-pr16/scripts/d4x_apr_strict.ktwildcard.py"
D4X_BY_LANG = {
    "kotlin": DEFAULT_D4X,
    "elixir": DEFAULT_D4X,
    "dart": DEFAULT_D4X,
    "julia": DEFAULT_D4X,
    "lua": DEFAULT_D4X,
    "r": DEFAULT_D4X,
    "swift": "/mnt/data/users/yifeipei/d4x_envfix_lead_20261126/d4x_apr_strict.swiftfix.py",
    "perl": "/mnt/data/users/yifeipei/d4x_envfix_lead_20261126/perl_d4x_container.py",
}


def read_item(model: str, lang: str, bug: str):
    for root in (PENDING, RECOVERY):
        for path in (root / model / "candidate_bundle.jsonl.gz",
                     root / "remote_queue" / model / "candidate_bundle.jsonl.gz"):
            if not path.is_file():
                continue
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    item = json.loads(line)
                    if item.get("language") == lang and item.get("bug_id") == bug:
                        if item.get("candidate_blocks"):
                            return item, str(path)
            break
    return None, None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--known", required=True)
    ap.add_argument("--repo", default="/home/yifeipei/d4x/Defects-pr16")
    ap.add_argument("--validator", default="/mnt/data/users/yifeipei/apr-pending-validation-20261116/validator.py")
    ap.add_argument("--scratch", default="/mnt/data/users/yifeipei/d4x_envfix_lead_20261126/ab20")
    ap.add_argument("--out", default="/mnt/data/users/yifeipei/d4x_envfix_lead_20261126/ab20_results.csv")
    ap.add_argument("--timeout", type=int, default=3600)
    ap.add_argument("--only", default="",
                    help="comma separated 'MODEL|BUG' slice for a parallel shard")
    ap.add_argument("--tag", default="", help="suffix for the output files")
    args = ap.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from d4xenv.integrate import Instrumentation, install, env_facts

    validator_path = Path(args.validator)
    sys.path.insert(0, str(validator_path.parent))
    import importlib.util
    spec = importlib.util.spec_from_file_location("validator_ab", validator_path)
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)

    instr = Instrumentation()
    repo = Path(args.repo)
    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    known = json.loads(Path(args.known).read_text(encoding="utf-8"))
    if args.only:
        wanted = {s.strip() for s in args.only.split(",") if s.strip()}
        known = [k for k in known if f"{k['model']}|{k['bug_id']}" in wanted]
        if not known:
            raise SystemExit(f"--only matched nothing: {sorted(wanted)}")
    # Shards write to distinct files so parallel processes never interleave.
    if args.tag:
        args.out = str(Path(args.out).with_name(Path(args.out).stem + f"_{args.tag}.csv"))
        scratch = scratch / args.tag
        scratch.mkdir(parents=True, exist_ok=True)
    # Instrument once: install() wraps the validator seams, and wrapping them
    # repeatedly inside the loop would nest the wrappers.
    install(validator, repo=repo, toolchain_root=TOOLCHAIN_ROOT, instr=instr)
    rows = []
    for entry in known:
        model, bug, lang = entry["model"], entry["bug_id"], entry["language"]
        d4x = D4X_BY_LANG.get(lang)
        if d4x:
            validator.D4X = Path(d4x)
        item, bundle = read_item(model, lang, bug)
        pair = scratch / model / bug
        print(f"[{len(rows)+1}/{len(known)}] {lang} {bug} {model}", flush=True)
        if item is None:
            rows.append({**entry, "new_compile": "NO_CANDIDATE",
                         "new_plausible": "NOT_RUN", "same": False,
                         "note": "no usable candidate in either bundle"})
            continue
        pair.mkdir(parents=True, exist_ok=True)
        try:
            result = validator.validate(item, pair, args.timeout)
        except Exception as exc:
            result = {"bug_id": bug, "compile_status": "EXCEPTION",
                      "plausible_status": "EXCEPTION",
                      "reason": f"{type(exc).__name__}: {exc}"}
        new_c = result.get("compile_status")
        new_p = result.get("plausible_status")
        same = (new_c == entry["known_compile"] and new_p == entry["known_plausible"])
        facts = env_facts(instr, bug)
        rows.append({
            "language": lang, "bug_id": bug, "model": model,
            "known_compile": entry["known_compile"], "known_plausible": entry["known_plausible"],
            "new_compile": new_c, "new_plausible": new_p,
            "same": same, "reason": result.get("reason") or "",
            "network_mode": facts.get("network_mode", ""),
            "container": facts.get("container", ""),
            "bundle": Path(bundle).name if bundle else "",
        })
        print(f"    known={entry['known_compile']}/{entry['known_plausible']} "
              f"new={new_c}/{new_p} same={same} {result.get('reason') or ''}", flush=True)

    out = Path(args.out)
    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    agree = sum(1 for r in rows if r["same"])
    print(f"\nAGREEMENT {agree}/{len(rows)}")
    for r in rows:
        if not r["same"]:
            print(f"  DIFF {r['language']:8s} {r['bug_id']:12s} {r['model']:22s} "
                  f"{r['known_compile']}/{r['known_plausible']} -> "
                  f"{r['new_compile']}/{r['new_plausible']} ({r['reason'][:60]})")
    print(f"\nwrote {out}")
    return 0 if agree == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())