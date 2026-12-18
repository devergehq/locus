#!/usr/bin/env python3
"""Check an evidence.json before its page is rendered or published.

    python3 evidence_lint.py RUN_DIR/evidence.json          # check it
    python3 evidence_lint.py evidence.json --no-files       # skip files on disk
    python3 evidence_lint.py evidence.json --json           # machine-readable result
    python3 evidence_lint.py evidence.json --redact         # rewrite it with secrets redacted, then check

Exit 0 on pass, 1 on a fault, 2 when it could not run. Like every Locus linter it checks
mechanics only: a clean run means every claim points at something that exists and nothing
leaks, not that the verdict is right.

What it checks that a schema cannot:
  - every id a row, finding, criterion or flow cites exists, in the collection it names
  - every evidence file is on disk, next to evidence.json
  - every original and ticket requirement reaches a matrix row, or a trace note says why not
  - a `met` row carries evidence; a ready verdict has no blocker and no unmet row
  - each row's history ends in its current status; runs count 1, 2, 3 with no gap
  - stubbed evidence names a stub the environment declares; a met row or criterion proven by
    stubbed evidence alone says why in its note
  - blocked_by only on a row that is not met; ready_with_fixes only when every unmet row is
    blocked_by other work or cited by an open finding
  - no credential anywhere: Authorization / Cookie headers, secret-named fields, bearer
    tokens, JWTs, API keys, and the same inside strings: a form-encoded or JSON body kept as
    text, a URL's query, an OAuth code beside its state. One unredacted secret fails the run.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evidence_common as ec  # noqa: E402

REQUIRED_TOP = ("schema", "purpose", "run", "runs", "requirements", "flows", "evidence",
                "matrix", "findings", "plan", "success", "verdict")


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def err(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def _ids(items, label, rep, pattern=None):
    seen: dict[str, int] = {}
    for i, item in enumerate(items or []):
        iid = item.get("id") if isinstance(item, dict) else None
        if not iid:
            rep.err(f"{label}[{i}] has no id")
            continue
        if pattern and not re.fullmatch(pattern, iid):
            rep.err(f"{label} id {iid!r} does not match {pattern}")
        if iid in seen:
            rep.err(f"{label} id {iid!r} is used twice")
        seen[iid] = i
    return seen


def _stubbed_only(ids, ev_by_id) -> list[str]:
    """The stubs behind `ids` when every cited item is stubbed, else []."""
    items = [ev_by_id[i] for i in ids or [] if i in ev_by_id]
    if not items or not all(e.get("stubbed") for e in items):
        return []
    return sorted({sid for e in items for sid in (ec.stub_list(e) or ["?"])})


def lint(doc: dict, base: Path | None) -> Report:
    rep = Report()

    if not isinstance(doc, dict):
        rep.err("the document is not a JSON object")
        return rep
    for key in REQUIRED_TOP:
        if key not in doc:
            rep.err(f"missing top-level {key!r}")
    if doc.get("schema") != ec.SCHEMA_ID:
        rep.err(f"schema is {doc.get('schema')!r}, expected {ec.SCHEMA_ID!r}")
    if rep.errors:
        return rep
    # The schema is the contract other readers enforce (Review Desk refuses a document that
    # fails it), so a document that fails it never passes here either.
    for e in ec.schema_errors(doc):
        rep.err(f"schema: {e}")

    run = doc["run"]
    env = run.get("env") or {}
    if env.get("auth") not in ec.AUTH_MODES:
        rep.err(f"run.env.auth is {env.get('auth')!r}; say how sign-in was done: {', '.join(ec.AUTH_MODES)}")
    if run.get("target") == "pr" and not run.get("pr"):
        rep.err("run.target is pr but run.pr is missing")
    stub_ids = _ids(env.get("stubs"), "run.env.stubs", rep, r"S\d+")
    for s in env.get("stubs") or []:
        if s.get("origin", "run") not in ec.STUB_ORIGINS:
            rep.err(f"stub {s.get('id')} has origin {s.get('origin')!r}; expected {' or '.join(ec.STUB_ORIGINS)}")

    # ---- runs: 1, 2, 3 …, and the last one is this document's head
    runs = doc["runs"]
    ns = [r.get("n") for r in runs]
    if ns != list(range(1, len(runs) + 1)):
        rep.err(f"runs are numbered {ns}; expected 1..{len(runs)} in order")
    if runs and runs[0].get("scope") != "full":
        rep.err("run 1 must be a full run: a surgical run needs a run before it")
    if runs and runs[-1].get("head_sha") and run.get("head_sha") and not (
        runs[-1]["head_sha"].startswith(run["head_sha"][:7]) or run["head_sha"].startswith(runs[-1]["head_sha"][:7])
    ):
        rep.err(f"the last run's head {runs[-1]['head_sha']} is not run.head_sha {run['head_sha']}")
    last_run = len(runs)

    # ---- collections and their ids
    reqs = _ids(doc["requirements"], "requirements", rep)
    flows = _ids(doc["flows"], "flows", rep, r"[a-z0-9][a-z0-9-]*")
    evid = _ids(doc["evidence"], "evidence", rep, r"E-\d+")
    mx = _ids(doc["matrix"], "matrix", rep, r"M-\d+")
    _ids(doc["findings"], "findings", rep, r"F\d+")
    _ids(doc.get("acceptance"), "acceptance", rep)
    _ids(doc["success"], "success", rep, r"G-\d+")

    req_by_id = {r["id"]: r for r in doc["requirements"] if isinstance(r, dict) and r.get("id")}
    ev_by_id = {e["id"]: e for e in doc["evidence"] if isinstance(e, dict) and e.get("id")}

    def check_evidence_refs(where: str, ids) -> None:
        for eid in ids or []:
            if eid not in evid:
                rep.err(f"{where} cites {eid}, which is not in evidence[]")

    def check_req_refs(where: str, ids, layer: str | None = None) -> None:
        for rid in ids or []:
            if rid not in reqs:
                rep.err(f"{where} cites requirement {rid!r}, which is not in requirements[]")
            elif layer and req_by_id[rid].get("layer") != layer:
                rep.warn(f"{where} lists {rid} as {layer}, but it is a {req_by_id[rid].get('layer')} requirement")

    for r in doc["requirements"]:
        if r.get("layer") not in ec.LAYERS:
            rep.err(f"requirement {r.get('id')} has layer {r.get('layer')!r}")
        check_req_refs(f"requirement {r.get('id')} traces_to", r.get("traces_to"))

    for n in doc.get("trace_notes") or []:
        check_req_refs(f"trace note ({n.get('kind')})", n.get("requirements"))
        check_evidence_refs(f"trace note ({n.get('kind')})", n.get("evidence"))

    # ---- flows
    for f in doc["flows"]:
        if f.get("video") and f["video"] not in evid:
            rep.err(f"flow {f['id']} names video {f['video']}, which is not in evidence[]")
        elif f.get("video") and ev_by_id[f["video"]].get("kind") != "video":
            rep.err(f"flow {f['id']} names {f['video']} as its video, but it is a {ev_by_id[f['video']].get('kind')}")
        for s in f.get("stubs") or []:
            if s not in stub_ids:
                rep.err(f"flow {f['id']} names stub {s}, which run.env.stubs does not declare")
        if f.get("run", 0) > last_run:
            rep.err(f"flow {f['id']} says run {f.get('run')}, but there are {last_run} runs")
        if f.get("mode") == "ui" and not f.get("video"):
            rep.warn(f"flow {f['id']} is a UI flow with no recording")

    # ---- evidence
    for e in doc["evidence"]:
        eid = e.get("id", "?")
        kind = e.get("kind")
        if kind not in ec.EVIDENCE_KINDS:
            rep.err(f"{eid} has kind {kind!r}")
        if e.get("flow") and e["flow"] not in flows:
            rep.err(f"{eid} belongs to flow {e['flow']!r}, which is not in flows[]")
        if e.get("run", 0) > last_run:
            rep.err(f"{eid} says run {e.get('run')}, but there are {last_run} runs")
        if kind in ("screenshot", "video", "file") and not e.get("file"):
            rep.err(f"{eid} is a {kind} with no file")
        if e.get("shot") is not None and (kind != "screenshot" or e["shot"] not in ec.SHOT_SCOPES):
            rep.err(f"{eid} has shot {e['shot']!r}; only a screenshot has one: {', '.join(ec.SHOT_SCOPES)}")
        if e.get("shot") == "element" and not e.get("target"):
            rep.warn(f"{eid} is an element close-up that does not say which element (target)")
        if kind in ("http", "db", "log", "cli") and not e.get(kind):
            rep.err(f"{eid} is a {kind} item with no {kind} block")
        if e.get("stubbed"):
            if not e.get("stub"):
                rep.err(f"{eid} is stubbed but does not name which stub (run.env.stubs)")
            for sid in ec.stub_list(e):
                if sid not in stub_ids:
                    rep.err(f"{eid} names stub {sid}, which run.env.stubs does not declare")
        if base is not None:
            for key in ("file", "thumb"):
                if e.get(key) and not (base / e[key]).is_file():
                    rep.err(f"{eid} {key} {e[key]!r} is not on disk next to evidence.json")

    # ---- matrix
    traced: set[str] = set()
    for row in doc["matrix"]:
        rid = row.get("id", "?")
        check_req_refs(f"{rid} original", row.get("original"), "original")
        check_req_refs(f"{rid} ticket", row.get("ticket"), "ticket")
        check_evidence_refs(rid, row.get("evidence"))
        traced.update(row.get("original") or [])
        traced.update(row.get("ticket") or [])
        for fl in row.get("flows") or []:
            if fl not in flows:
                rep.err(f"{rid} names flow {fl!r}, which is not in flows[]")
        status = row.get("status")
        if status not in ec.STATUSES:
            rep.err(f"{rid} has status {status!r}")
        if status == "met" and not row.get("evidence"):
            rep.err(f"{rid} is met with no evidence: a claim with nothing behind it")
        stubbed_only = _stubbed_only(row.get("evidence"), ev_by_id)
        if status == "met" and stubbed_only and not row.get("note"):
            rep.err(f"{rid} is met on stubbed evidence only ({', '.join(stubbed_only)}): say in its note why "
                    "that proves it, or mark it not_met")
        if row.get("blocked_by") and status not in ("not_met", "partial", "not_run"):
            rep.err(f"{rid} is {status} but names blocked_by: only a row that is not met, partial or not run waits on other work")
        hist = row.get("history") or []
        if not hist:
            rep.err(f"{rid} has no history")
        else:
            if hist[-1].get("status") != status:
                rep.err(f"{rid} history ends in {hist[-1].get('status')!r} but its status is {status!r}")
            if hist[-1].get("run") != last_run:
                rep.err(f"{rid} history ends at run {hist[-1].get('run')}, not the last run ({last_run})")
            hr = [h.get("run") for h in hist]
            if hr != sorted(set(hr)):
                rep.err(f"{rid} history runs {hr} are not increasing")

    for n in doc.get("trace_notes") or []:
        if n.get("kind") in ("dropped", "decided_otherwise", "consistent"):
            traced.update(n.get("requirements") or [])
    for r in doc["requirements"]:
        if r.get("layer") in ("original", "ticket") and r["id"] not in traced:
            rep.err(f"requirement {r['id']} ({r['layer']}) reaches no matrix row and no trace note says why")

    # ---- acceptance, success, findings, plan
    for a in doc.get("acceptance") or []:
        check_evidence_refs(f"acceptance {a.get('id')}", a.get("evidence"))
        check_req_refs(f"acceptance {a.get('id')}", a.get("requirements"))
        if a.get("status") == "met" and not a.get("evidence"):
            rep.err(f"acceptance {a.get('id')} is met with no evidence")
        a_stubbed = _stubbed_only(a.get("evidence"), ev_by_id)
        if a.get("status") == "met" and a_stubbed and not a.get("note"):
            rep.err(f"acceptance {a.get('id')} is met on stubbed evidence only ({', '.join(a_stubbed)}): "
                    "say in its note why that proves it, or mark it not_met")
    for s in doc["success"]:
        check_evidence_refs(f"success {s.get('id')}", s.get("evidence"))
    for f in doc["findings"]:
        check_evidence_refs(f"finding {f.get('id')}", f.get("evidence"))
        for m in f.get("matrix") or []:
            if m not in mx:
                rep.err(f"finding {f.get('id')} cites {m}, which is not in matrix[]")
        if f.get("severity") not in ec.SEVERITIES:
            rep.err(f"finding {f.get('id')} has severity {f.get('severity')!r}")
        if not f.get("evidence") and not f.get("matrix"):
            rep.warn(f"finding {f.get('id')} cites no evidence and no matrix row")
    for w in (doc["plan"].get("workarounds") or []):
        check_evidence_refs("a workaround", w.get("evidence"))
    if not isinstance(doc["plan"].get("not_run"), list):
        rep.err("plan.not_run is missing: say what was not checked, even if it is nothing")

    # ---- verdict
    v = doc["verdict"]
    decision = v.get("decision")
    if decision not in ec.DECISIONS:
        rep.err(f"verdict.decision is {decision!r}")
    open_blockers = [f["id"] for f in doc["findings"]
                     if f.get("severity") == "blocker" and f.get("status", "open") == "open"]
    unmet = [r["id"] for r in doc["matrix"] if r.get("status") in ("not_met", "diverges")]
    if decision in ("ready", "ready_with_fixes") and open_blockers:
        rep.err(f"verdict is {decision} with open blockers {', '.join(open_blockers)}")
    if decision == "ready" and unmet:
        rep.err(f"verdict is ready with rows not met or diverging: {', '.join(unmet)}")
    if decision == "ready_with_fixes":
        # Every row that is not met is either waiting on other work (blocked_by) or has a
        # finding the author can act on. Otherwise the change fails a requirement it owns and
        # the decision is request_changes.
        cited = {m for f in doc["findings"] if f.get("status", "open") == "open" for m in f.get("matrix") or []}
        owned = [r["id"] for r in doc["matrix"]
                 if r.get("status") == "not_met" and not r.get("blocked_by") and r["id"] not in cited]
        if owned:
            rep.err(f"verdict is ready_with_fixes, but {', '.join(owned)} not met with no blocked_by and no open "
                    "finding: a requirement the change owns is unmet, which is request_changes")
    for m in v.get("missing") or []:
        check_evidence_refs("verdict.missing", m.get("evidence"))
        for mid in m.get("matrix") or []:
            if mid not in mx:
                rep.err(f"verdict.missing cites {mid}, which is not in matrix[]")
    if runs and runs[-1].get("verdict") and runs[-1]["verdict"] != decision:
        rep.err(f"run {last_run} records verdict {runs[-1]['verdict']!r} but verdict.decision is {decision!r}")

    # ---- secrets, last and loudest
    for where, what in ec.find_secrets(doc):
        rep.err(f"SECRET: {what} at {where}. Run with --redact, then check the capture that wrote it")

    return rep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("path", help="evidence.json")
    ap.add_argument("--no-files", action="store_true", help="do not check evidence files on disk")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument("--redact", action="store_true", help="rewrite the file with credentials redacted first")
    args = ap.parse_args(argv)

    path = Path(args.path)
    try:
        doc = ec.load(path)
    except FileNotFoundError:
        print(f"evidence_lint: no such file {path}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print(f"evidence_lint: {path} is not JSON: {exc}", file=sys.stderr)
        return 2

    if args.redact:
        found = len(ec.find_secrets(doc))
        doc = ec.redact(doc)
        ec.dump(doc, path)
        print(f"redacted {found} credential(s) in {path}")

    rep = lint(doc, None if args.no_files else path.parent)
    if args.json:
        print(json.dumps({"ok": not rep.errors, "errors": rep.errors, "warnings": rep.warnings}, indent=2))
    else:
        for e in rep.errors:
            print(f"ERROR  {e}")
        for w in rep.warnings:
            print(f"WARN   {w}")
        n_ev, n_mx = len(doc.get("evidence", [])), len(doc.get("matrix", []))
        print(("FAIL" if rep.errors else "PASS")
              + f"  {len(rep.errors)} error(s), {len(rep.warnings)} warning(s) · {n_ev} evidence items, {n_mx} matrix rows")
    return 1 if rep.errors else 0


if __name__ == "__main__":
    sys.exit(main())
