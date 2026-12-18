#!/usr/bin/env python3
"""Turn a run directory into the evidence page: one template, one data file.

    python3 render.py assemble EV_DIR [--run N]   # fold runs/N/fragments into the document
    python3 render.py page EV_DIR                 # lint, redact, thumbnail, write EV_DIR/site/
    python3 render.py page EV_DIR --out DIR --template PATH

EV_DIR is one evidence directory per change, shared by every run of it:

    evidence.json          the current document: every run merged
    shots/ video/ files/   every run's files; run N>1 names start rN-
    runs/N/fragments/      what the harness captured in run N
    runs/N/plan.json       rerun.py's plan for run N (N > 1)
    runs/N/rerun.json      run N's own document before it is merged (N > 1)
    runs/N/evidence.json   the merged document as it stood after run N (a snapshot)
    site/                  the rendered page

`page` is the only way a page is made. It lints first and stops on any error; a secret is
never waved through, `--force` or not. It then writes a self-contained site directory:

    site/index.html       the template with evidence.json inlined, so it renders offline
    site/evidence.json    the same data, redacted: the contract other tools read
    site/shots/ thumbs/ video/ files/    every file the data cites, and nothing else
    site/publish.json     {title, files: [{as, path}], artifact_url?} for publish_files; artifact_url
                          only when the document already lives on a page (republish there)

Exit 0 on success, 1 when the data fails lint, 2 when it could not run.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import evidence_common as ec  # noqa: E402
import evidence_lint  # noqa: E402

DEFAULT_TEMPLATE = HERE / "template" / "index.html"
DATA_SLOT = "/*__EVIDENCE_JSON__*/"
TITLE_SLOT = "__EVIDENCE_TITLE__"


# ------------------------------------------------------------------ assemble


def latest_fragment_run(ev_dir: Path) -> int:
    runs = [int(p.parent.name) for p in (ev_dir / "runs").glob("*/fragments") if p.parent.name.isdigit()]
    return max(runs, default=0)


def assemble(ev_dir: Path, run: int | None) -> int:
    """Fold runs/N/fragments into a document.

    Run 1 builds (or extends) EV_DIR/evidence.json. A later run builds EV_DIR/runs/N/rerun.json:
    only that run's flows and evidence, for the agent to complete with the rows it re-ran and
    the new verdict, and for `rerun.py merge` to fold in. The two are kept apart on purpose:
    a surgical run must never overwrite the document a review may already cite.
    """
    run = run or latest_fragment_run(ev_dir)
    frag_dir = ev_dir / "runs" / str(run) / "fragments"
    # A retried flow's attempts are f1.json, f1.a2.json, …: fold them in attempt order, so the
    # last attempt's flow block (its video) is the one that stands.
    def attempt_key(p: Path):
        m = re.fullmatch(r"(.+?)(?:\.a(\d+))?\.json", p.name)
        return (m.group(1), int(m.group(2) or 1)) if m else (p.name, 1)
    frags = sorted(frag_dir.glob("*.json"), key=attempt_key) if run else []
    if not frags:
        print(f"render: no fragments in {frag_dir}", file=sys.stderr)
        return 2
    target = ev_dir / "evidence.json" if run == 1 else ev_dir / "runs" / str(run) / "rerun.json"
    doc = ec.load(target) if target.exists() else skeleton(run)
    flows = {f["id"]: f for f in doc.get("flows", [])}
    evidence = {e["id"]: e for e in doc.get("evidence", [])}
    added = 0
    for path in frags:
        frag = json.loads(path.read_text(encoding="utf-8"))
        flows[frag["flow"]["id"]] = {**flows.get(frag["flow"]["id"], {}), **frag["flow"]}
        for e in frag.get("evidence", []):
            added += e["id"] not in evidence
            evidence[e["id"]] = e
    order = [f["id"] for f in doc.get("flows", [])]
    order += [fid for fid in flows if fid not in order]
    doc["flows"] = [flows[fid] for fid in order]
    doc["evidence"] = sorted(evidence.values(), key=lambda e: ec.evidence_number(e["id"]))
    # What the harness left out, so the page can say so (runs/N/capture.json).
    cap_file = ev_dir / "runs" / str(run) / "capture.json"
    if cap_file.exists():
        doc.setdefault("run", {}).setdefault("env", {})["capture"] = json.loads(cap_file.read_text(encoding="utf-8"))
    doc = ec.strip_home(ec.redact(doc))
    ec.dump(doc, target)
    print(f"assembled run {run}: {len(frags)} fragment(s), {added} new evidence item(s) → {target}")
    if run == 1:
        print("next: write purpose, run, requirements, matrix, findings, plan, success and verdict; then lint")
    else:
        print(f"next: write run, the re-run matrix rows, findings, success and verdict; then `rerun.py merge {ev_dir} --run {run}`")
    return 0


def skeleton(run: int = 1) -> dict:
    if run > 1:
        return {"schema": ec.SCHEMA_ID, "runs": [{"n": run, "reason": "TODO: why this run"}],
                "flows": [], "evidence": [], "matrix": [], "findings": [], "success": [],
                "verdict": {"decision": "cannot_verify", "headline": "TODO", "reasons": []}}
    return {
        "schema": ec.SCHEMA_ID,
        "purpose": "TODO: the one question this page answers",
        "run": {"target": "branch", "repo": "TODO/TODO", "head_sha": "0000000",
                "env": {"auth": "real_signin", "stack": "TODO", "stubs": []},
                "started_at": "1970-01-01T00:00:00Z",
                "generated_by": {"skill": "evidence-run", "version": "1"}},
        "runs": [{"n": 1, "head_sha": "0000000", "date": "1970-01-01T00:00:00Z", "scope": "full", "reason": "First pass"}],
        "requirements": [], "trace_notes": [], "acceptance": [],
        "plan": {"ran": [], "not_run": [], "workarounds": []},
        "flows": [], "evidence": [], "matrix": [], "findings": [], "success": [],
        "verdict": {"decision": "cannot_verify", "headline": "TODO", "reasons": []},
    }


# ---------------------------------------------------------------------- page


def title_for(doc: dict) -> str:
    """A short name to find the page by: the ticket, else the PR, else the branch."""
    run = doc["run"]
    tickets = run.get("tickets") or []
    if tickets:
        label = " + ".join(t["key"] for t in tickets[:2])
    elif run.get("pr"):
        label = f"PR #{run['pr']['number']}"
    else:
        label = run.get("branch") or run["repo"]
    return f"{label} evidence run"


def make_thumb(src: Path, dst: Path) -> bool:
    if src.suffix.lower() == ".svg" or not shutil.which("sips"):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["sips", "-Z", "720", "-s", "format", "jpeg", "-s", "formatOptions", "70",
                        str(src), "--out", str(dst)], capture_output=True)
    return r.returncode == 0 and dst.exists()


def page(run_dir: Path, out: Path | None, template: Path, force: bool) -> int:
    src = run_dir / "evidence.json"
    try:
        doc = ec.load(src)
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"render: cannot read {src}: {exc}", file=sys.stderr)
        return 2
    if not template.is_file():
        print(f"render: no template at {template}", file=sys.stderr)
        return 2

    rep = evidence_lint.lint(doc, run_dir)
    secrets = [e for e in rep.errors if e.startswith("SECRET")]
    for e in rep.errors:
        print(f"ERROR  {e}")
    if secrets or (rep.errors and not force):
        print("render: not rendering; fix the errors above"
              + (" (a secret is never forced through)" if secrets else ""), file=sys.stderr)
        return 1

    out = out or run_dir / "site"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    doc = ec.strip_home(ec.redact(doc))
    files: list[str] = []
    for e in doc["evidence"]:
        f = e.get("file")
        if not f:
            continue
        files.append(f)
        # A close-up is already small; shrinking it again only blurs it, so it has no thumb and
        # readers draw `file`.
        if e["kind"] == "screenshot" and not e.get("thumb") and e.get("shot") != "element":
            thumb = f"thumbs/{Path(f).stem}.jpg"
            if make_thumb(run_dir / f, out / thumb):
                e["thumb"] = thumb
        if e.get("thumb") and e["thumb"] not in files:
            files.append(e["thumb"])

    for rel in files:
        dst = out / rel
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(run_dir / rel, dst)

    title = title_for(doc)
    data = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
    data = data.replace("</", "<\\/").replace("<!--", "<\\!--")
    html = template.read_text(encoding="utf-8")
    if DATA_SLOT not in html or TITLE_SLOT not in html:
        print(f"render: the template has no {DATA_SLOT} or {TITLE_SLOT} slot", file=sys.stderr)
        return 2
    esc_title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    html = html.replace(TITLE_SLOT, esc_title).replace(DATA_SLOT, data)
    (out / "index.html").write_text(html, encoding="utf-8")
    ec.dump(doc, out / "evidence.json")

    manifest = {
        "title": title,
        "files": [{"as": "index.html", "path": str((out / "index.html").resolve())},
                  {"as": "evidence.json", "path": str((out / "evidence.json").resolve())}]
                 + [{"as": rel, "path": str((out / rel).resolve())} for rel in sorted(set(files))],
    }
    # Republish only to the page this document already lives on. A fresh run in a new evidence
    # directory has no artifact_url, so it gets a new page and never renumbers an old one.
    if doc["run"].get("artifact_url"):
        manifest["artifact_url"] = doc["run"]["artifact_url"]
        # `files` is the whole page. Republish in replace mode, so a file an earlier version
        # had and this one does not is removed rather than left behind.
        manifest["mode"] = "replace"
    (out / "publish.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"rendered {title!r} → {out}/index.html ({len(manifest['files'])} files to publish, "
          f"index.html and evidence.json included)")
    for w in rep.warnings:
        print(f"WARN   {w}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("assemble", help="fold harness fragments into evidence.json or runs/N/rerun.json")
    a.add_argument("ev_dir")
    a.add_argument("--run", type=int, help="which run's fragments (default: the latest)")
    p = sub.add_parser("page", help="lint, redact and render the page")
    p.add_argument("run_dir")
    p.add_argument("--out")
    p.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    p.add_argument("--force", action="store_true", help="render despite lint errors (never secrets)")
    args = ap.parse_args(argv)
    if args.cmd == "assemble":
        return assemble(Path(args.ev_dir), args.run)
    return page(Path(args.run_dir), Path(args.out) if args.out else None, Path(args.template), args.force)


if __name__ == "__main__":
    sys.exit(main())
