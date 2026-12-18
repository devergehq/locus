#!/usr/bin/env python3
"""Plan and fold a surgical re-run: run again only what is open or what the fixes touched.

    python3 rerun.py plan  EV_DIR --repo-dir REPO [--head SHA]   # writes runs/N/plan.json
    python3 rerun.py merge EV_DIR [--run N]                       # folds runs/N/rerun.json in

`plan` decides what run N+1 repeats:
  - every matrix row whose status is partial, not_met, diverges or not_run
  - every row cited by a finding still open
  - every flow whose `touches` globs match a file changed since run N's head, and every row
    that flow produced evidence for
  - a flow with no `touches` is treated as touching everything, and the plan says so: a
    flow nobody scoped cannot be skipped honestly
Rows that are met or outside and that nothing touched are carried, not repeated. It writes
EV_DIR/runs/N/plan.json and EV_DIR/.next-evidence-id, so the harness continues the evidence
numbering instead of reusing ids a review may already cite.

`merge` snapshots EV_DIR/evidence.json to runs/N-1/evidence.json, then folds runs/N/rerun.json
into it, checking it against runs/N/plan.json: new evidence is appended,
re-run rows take their new status, every other row is carried with `carried: true`, and
each row's history gains run N+1. Nothing from run N is deleted, so the page can show the
delta and every E-id a review cited still resolves.

Exit 0 on success, 1 when the inputs disagree, 2 when it could not run.
"""

from __future__ import annotations

import argparse
import copy
import fnmatch
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evidence_common as ec  # noqa: E402


def changed_files(repo: Path, old: str, new: str) -> list[str]:
    r = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", f"{old}..{new}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git diff {old}..{new} failed: {r.stderr.strip()} "
                           f"(fetch the previous head, or pass --changed-file)")
    return [line for line in r.stdout.splitlines() if line]


def resolve_head(repo: Path, head: str | None) -> str:
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", head or "HEAD"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"cannot resolve {head or 'HEAD'} in {repo}: {r.stderr.strip()}")
    return r.stdout.strip()


def touches(flow: dict, files: list[str]) -> list[str]:
    globs = flow.get("touches") or []
    if not globs:
        return list(files)
    return [f for f in files if any(fnmatch.fnmatch(f, g) for g in globs)]


def make_plan(doc: dict, files: list[str], head: str) -> dict:
    flows = {f["id"]: f for f in doc["flows"]}
    ev_flow = {e["id"]: e.get("flow") for e in doc["evidence"]}
    reasons: dict[str, list[str]] = {}
    rerun_flows: dict[str, str] = {}
    unscoped = []

    for fid, f in flows.items():
        hit = touches(f, files)
        if hit:
            rerun_flows[fid] = (f"touches {len(hit)} changed file(s): {', '.join(hit[:3])}"
                                + ("…" if len(hit) > 3 else ""))
            if not f.get("touches"):
                unscoped.append(fid)

    open_finding_rows = {m for f in doc["findings"] if f.get("status", "open") == "open" for m in f.get("matrix") or []}

    for row in doc["matrix"]:
        rid = row["id"]
        row_flows = set(row.get("flows") or []) | {ev_flow.get(e) for e in row.get("evidence") or []} - {None}
        if row["status"] in ec.OPEN_STATUSES:
            reasons.setdefault(rid, []).append(f"{row['status']} in run {ec.current_run(doc)}")
        if rid in open_finding_rows:
            reasons.setdefault(rid, []).append("cited by an open finding")
        for fid in sorted(row_flows & set(rerun_flows)):
            reasons.setdefault(rid, []).append(f"flow {fid} {rerun_flows[fid]}")
        if rid in reasons:
            for fid in row_flows:
                rerun_flows.setdefault(fid, f"covers {rid}")

    return {
        "previous_run": ec.current_run(doc),
        "next_run": ec.current_run(doc) + 1,
        "previous_head": doc["run"]["head_sha"],
        "head": head,
        "changed_files": files,
        "rerun": {"matrix": [r["id"] for r in doc["matrix"] if r["id"] in reasons],
                  "flows": [fid for fid in flows if fid in rerun_flows]},
        "carry": [r["id"] for r in doc["matrix"] if r["id"] not in reasons],
        "reasons": {**{k: "; ".join(v) for k, v in reasons.items()},
                    **{fid: why for fid, why in rerun_flows.items()}},
        "unscoped_flows": unscoped,
        "next_evidence_id": ec.next_evidence_number(doc),
    }


def cmd_plan(args) -> int:
    ev_dir = Path(args.ev_dir)
    try:
        doc = ec.load(ev_dir / "evidence.json")
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"rerun: {exc}", file=sys.stderr)
        return 2
    repo = Path(args.repo_dir)
    try:
        head = resolve_head(repo, args.head)
        files = args.changed_file or changed_files(repo, doc["run"]["head_sha"], head)
    except RuntimeError as exc:
        print(f"rerun: {exc}", file=sys.stderr)
        return 2
    plan = make_plan(doc, files, head)
    nd = ev_dir / "runs" / str(plan["next_run"])
    nd.mkdir(parents=True, exist_ok=True)
    (nd / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    (ev_dir / ".next-evidence-id").write_text(str(plan["next_evidence_id"]), encoding="utf-8")
    if args.json:
        print(json.dumps(plan, indent=2))
        return 0
    print(f"=== THIS IS RUN {plan['next_run']} OF THIS EVIDENCE DIRECTORY ===")
    print("    Number it by this directory, whatever a brief called it: capture with run="
          f"{plan['next_run']}, and merge refuses any other number.")
    print(f"Run {plan['next_run']} at {head[:7]} (run {plan['previous_run']} was {plan['previous_head'][:7]}): "
          f"{len(files)} file(s) changed")
    print(f"Re-run {len(plan['rerun']['matrix'])} of {len(doc['matrix'])} rows, "
          f"{len(plan['rerun']['flows'])} of {len(doc['flows'])} flows; carry {len(plan['carry'])} rows")
    for rid in plan["rerun"]["matrix"]:
        print(f"  {rid:6} {plan['reasons'][rid]}")
    for fid in plan["rerun"]["flows"]:
        print(f"  flow {fid}: {plan['reasons'][fid]}")
    for fid in plan["unscoped_flows"]:
        print(f"  WARN flow {fid} has no `touches`, so every change re-runs it")
    stubs = (doc["run"].get("env") or {}).get("stubs") or []
    if stubs:
        print(f"  Stubs carried from run {plan['previous_run']}: {', '.join(s['id'] for s in stubs)}. If one is different "
              "this run (a new seeded record), add a run_notes entry for it in runs/N/rerun.json.")
    print("  Sign-in flows are not in this plan because they prove no row; drive them as needed for "
          "signed-in state. That is not a widening.")
    print(f"New evidence starts at E-{plan['next_evidence_id']}. Drive with run={plan['next_run']}, "
          f"then `render.py assemble {ev_dir}`")
    return 0


def by_id(items):
    return {i["id"]: i for i in items or []}


def merge(prev: dict, nxt: dict, plan: dict | None) -> tuple[dict, list[str]]:
    problems: list[str] = []
    out = copy.deepcopy(prev)
    n = ec.current_run(prev) + 1

    clash = set(by_id(prev["evidence"])) & set(by_id(nxt.get("evidence")))
    if clash:
        problems.append(f"the re-run reuses evidence ids from run {n - 1}: {', '.join(sorted(clash))}")

    next_rows = by_id(nxt.get("matrix"))
    planned = set((plan or {}).get("rerun", {}).get("matrix") or [])
    missing = planned - set(next_rows)
    if missing:
        problems.append(f"the plan re-runs {', '.join(sorted(missing))} but the re-run reports no status for them")

    # The re-run's run block updates the old one field by field, env included, so a re-run that
    # only carries what changed (its head, its times, what the harness left out) keeps the rest.
    nrun = nxt.get("run") or {}
    if not nrun.get("head_sha"):
        problems.append("the re-run's run block names no head_sha: say which commit run "
                        f"{n} drove, even when it is the same as before")
    out["run"] = {**out["run"], **nrun, "env": {**(out["run"].get("env") or {}), **(nrun.get("env") or {})}}
    out["runs"].append({
        "n": n,
        "head_sha": out["run"]["head_sha"],
        "date": out["run"].get("finished_at") or out["run"]["started_at"],
        "scope": "surgical",
        "reason": (nxt.get("runs") or [{}])[-1].get("reason") or "Re-run after changes",
        "changed_files": (plan or {}).get("changed_files", []),
        "rerun": {"matrix": sorted(next_rows, key=lambda s: int(s.split("-")[1])),
                  "flows": [f["id"] for f in nxt.get("flows") or []]},
        "verdict": nxt["verdict"]["decision"],
    })

    for key in ("requirements", "acceptance", "flows", "success"):
        merged = by_id(out.get(key))
        for item in nxt.get(key) or []:
            merged[item["id"]] = item
        order = [i["id"] for i in out.get(key) or []]
        order += [i for i in merged if i not in order]
        out[key] = [merged[i] for i in order]

    out["evidence"] = out["evidence"] + [e for e in nxt.get("evidence") or [] if e["id"] not in clash]

    rows = []
    for row in out["matrix"]:
        if row["id"] in next_rows:
            new = copy.deepcopy(next_rows[row["id"]])
            new["history"] = row["history"] + [{"run": n, "status": new["status"]}]
            rows.append(new)
        else:
            row["history"] = row["history"] + [{"run": n, "status": row["status"], "carried": True}]
            rows.append(row)
    for rid, new in next_rows.items():
        if rid not in by_id(out["matrix"]):
            new = copy.deepcopy(new)
            new["history"] = [{"run": n, "status": new["status"], "note": "new in this run"}]
            rows.append(new)
    out["matrix"] = rows

    for key in ("findings", "trace_notes", "plan", "verdict", "purpose"):
        if key in nxt:
            out[key] = nxt[key]
    return out, problems


def cmd_merge(args) -> int:
    ev_dir = Path(args.ev_dir)
    try:
        prev = ec.load(ev_dir / "evidence.json")
        n = args.run or ec.current_run(prev) + 1
        nxt = ec.load(ev_dir / "runs" / str(n) / "rerun.json")
        plan_path = ev_dir / "runs" / str(n) / "plan.json"
        plan = ec.load(plan_path) if plan_path.exists() else None
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"rerun: {exc}", file=sys.stderr)
        return 2
    if n != ec.current_run(prev) + 1:
        print(f"rerun: evidence.json is at run {ec.current_run(prev)}; run {n} cannot follow it", file=sys.stderr)
        return 1
    out, problems = merge(prev, nxt, plan)
    for p in problems:
        print(f"ERROR  {p}")
    if problems:
        return 1
    snap = ev_dir / "runs" / str(n - 1)
    snap.mkdir(parents=True, exist_ok=True)
    ec.dump(prev, snap / "evidence.json")
    ec.dump(out, ev_dir / "evidence.json")
    print(f"merged run {n} into {ev_dir / 'evidence.json'}: "
          f"{len(out['runs'][-1]['rerun']['matrix'])} rows re-run, "
          f"{sum(1 for r in out['matrix'] if r['history'][-1].get('carried'))} carried; "
          f"run {n - 1} kept at {snap / 'evidence.json'}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="decide what the next run repeats")
    p.add_argument("ev_dir")
    p.add_argument("--repo-dir", default=".")
    p.add_argument("--head")
    p.add_argument("--changed-file", action="append", help="use these instead of git diff (repeatable)")
    p.add_argument("--json", action="store_true")
    m = sub.add_parser("merge", help="fold runs/N/rerun.json into evidence.json")
    m.add_argument("ev_dir")
    m.add_argument("--run", type=int)
    args = ap.parse_args(argv)
    return cmd_plan(args) if args.cmd == "plan" else cmd_merge(args)


if __name__ == "__main__":
    sys.exit(main())
