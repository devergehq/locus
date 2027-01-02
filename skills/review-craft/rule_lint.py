#!/usr/bin/env python3
"""Check that every active rule has an answer before work is reported ready.

    rule_lint.py answers.json --repo OWNER/REPO --stage review --head SHA
    rule_lint.py answers.json --repo OWNER/REPO --stage build --stage integrate --head SHA

Reads the record a rule pass left (`rule-pass.md` has its shape) and asks `rulebook` which rules are
active NOW, so a rule the pass never saw counts as unanswered. It checks that the record is complete,
not that an answer is right.

Exit 0: every rule is answered and every broken one is fixed, raised or set aside with its reason.
Exit 1: something is missing. Exit 2: it could not check, which is never a pass.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

ANSWERS = ("broken", "holds", "not_applicable", "cannot_tell")
NEEDS = {"fixed": ("commit", "checked_again"), "raised": ("ref",), "set_aside": ("reason", "checked")}
STOCK = ("adds", "project_already", "kinds")
SHA = re.compile(r"[0-9a-f]{7,40}", re.I)


class CannotCheck(Exception):
    pass


def active_rules(repo: str, stages: list[str]) -> tuple[list[str], list[str]]:
    """The active rules of these stages, each once, and the ones the rulebook calls unsigned.

    Unsigned means that an entry in the rule's history was ignored, not that the rule is out of
    force. A rule can be in both lists, and then it needs an answer like any other. The rulebook
    names unsigned rules of every project and stage.
    """
    keys: dict[str, None] = {}
    unsigned: dict[str, None] = {}
    for stage in stages:
        try:
            done = subprocess.run(["rulebook", "--json", "for", repo, stage],
                                  capture_output=True, text=True, timeout=30)
        except FileNotFoundError:
            raise CannotCheck("`rulebook` is not on PATH, so no rule was checked") from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise CannotCheck(f"`rulebook for {repo} {stage}` did not answer: {exc}") from None
        if done.returncode:
            raise CannotCheck(f"`rulebook for {repo} {stage}` failed: "
                              f"{(done.stderr or done.stdout).strip()[:300]}")
        try:
            answer = json.loads(done.stdout)
            # A rulebook with no rules and one that couldn't read them both list none. `read` tells
            # them apart, so an answer without it is no answer.
            if answer.get("read") is not True:
                raise ValueError("it doesn't say that it read its rules")
            keys.update(dict.fromkeys(str(rule["key"]) for rule in answer["rules"]))
            unsigned.update(dict.fromkeys(
                str(r.get("key", r)) if isinstance(r, dict) else str(r)
                for r in answer.get("unsigned") or []))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise CannotCheck(f"`rulebook for {repo} {stage}` gave an answer this can't read: "
                              f"{exc}") from None
    return list(keys), list(unsigned)


def read_record(path: str) -> dict:
    try:
        with (sys.stdin if path == "-" else open(path, encoding="utf-8")) as handle:
            record = json.load(handle)
    except (OSError, ValueError) as exc:
        raise CannotCheck(f"can't read {path}: {exc}") from None
    if not isinstance(record, dict) or not isinstance(record.get("answers"), list) \
            or not all(isinstance(a, dict) for a in record["answers"]):
        raise CannotCheck(f"{path} is not a rule pass record: it needs `answers`, a list of objects")
    return record


def said(item: dict, field: str) -> str:
    value = item.get(field)
    return value.strip() if isinstance(value, str) else ""


def answer_faults(item: dict) -> list[str]:
    answer, faults = item.get("answer"), []
    if answer not in ANSWERS:
        return [f"the answer is {answer!r}; use one of {', '.join(ANSWERS)}"]
    if not said(item, "why"):
        faults.append("no `why`")
    if answer in ("broken", "holds") and not said(item, "where"):
        faults.append(f"`{answer}` without `where`: name what was looked at")
    outcome = item.get("outcome")
    if answer in ("holds", "not_applicable"):
        return faults + ([f"`{answer}` with an outcome: only a broken rule has one"] if outcome else [])
    if answer == "cannot_tell" and outcome != "raised":
        return faults + ["nobody settled it: find out and replace the answer, or raise it as a question"]
    if outcome not in NEEDS:
        return faults + [f"broken, and no outcome: use one of {', '.join(NEEDS)}"]
    for field in NEEDS[outcome]:
        value = said(item, field)
        if not value:
            faults.append(f"`{outcome}` without `{field}`")
        elif outcome == "fixed" and not SHA.fullmatch(value):
            faults.append(f"`{field}` is {value!r}, not a commit")
    return faults


def lint(record: dict, active: list[str], head: str) -> tuple[list[str], list[str]]:
    """What is missing, and what the user has to be shown."""
    faults, show = [], []
    answers = record["answers"]
    seen = said(record, "head")
    if not SHA.fullmatch(seen):
        faults.append("`head` is missing: say which commit was checked")
    elif seen.lower() != head.lower():
        faults.append(f"the answers are about {seen[:12]}, and the work is at {head[:12]}: "
                      "look again at the rules the new commits touch")
    if record.get("by") not in ("fresh session", "this session"):
        faults.append("`by` must say who answered: `fresh session` or `this session`")
    stock = record.get("took_stock")
    if not stock or not isinstance(stock, list):
        faults.append("`took_stock` is empty: the list of what the change adds comes before the answers")
    else:
        faults += [f"`took_stock` entry {n} needs {', '.join(STOCK)}" for n, item in enumerate(stock, 1)
                   if not isinstance(item, dict) or not all(said(item, field) for field in STOCK)]
    have = {said(a, "rule") for a in answers}
    faults += [f"{key}: no answer" for key in active if key not in have]
    for item in answers:
        key = said(item, "rule") or "(no rule named)"
        faults += [f"{key}: {fault}" for fault in answer_faults(item)]
        if item.get("outcome") == "set_aside":
            show.append(f"{key} set aside: {said(item, 'reason')} (checked: {said(item, 'checked')})")
        elif item.get("outcome") == "raised":
            show.append(f"{key} raised: {said(item, 'ref')}")
    return faults, show


def summary(record: dict, active: list[str], unsigned: list[str]) -> str:
    """One line of rule numbers and counts. It goes into the ledger, so it carries no other text."""
    line = f"{len(active)} active rules answered by {record['by']}"
    for outcome in NEEDS:
        keys = dict.fromkeys(said(a, "rule") for a in record["answers"] if a.get("outcome") == outcome)
        if keys:
            line += f"; {outcome.replace('_', ' ')}: {', '.join(keys)}"
    return line + (f"; unsigned: {', '.join(unsigned)}" if unsigned else "")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("record", help="the rule pass record as JSON, or - for standard input")
    ap.add_argument("--repo", required=True, help="OWNER/REPO")
    ap.add_argument("--stage", required=True, action="append", choices=("design", "build", "integrate", "review"),
                    help="repeat it for work that has to meet the rules of several stages")
    ap.add_argument("--head", required=True, help="the commit the work is at")
    a = ap.parse_args()
    try:
        if not SHA.fullmatch(a.head):
            raise CannotCheck(f"--head is {a.head!r}, not a commit")
        active, unsigned = active_rules(a.repo, a.stage)
        record = read_record(a.record)
    except CannotCheck as exc:
        print(f"rule_lint: not checked. {exc}", file=sys.stderr)
        return 2
    faults, show = lint(record, active, a.head)
    for line in show:
        print(f"  show  {line}")
    if unsigned:
        print(f"  show  the rulebook ignored an unsigned entry in the history of {', '.join(unsigned)}. "
              f"In force here, and needing an answer: {', '.join(k for k in unsigned if k in active) or 'none'}")
    for fault in faults:
        print(f"  FAIL  {fault}")
    if faults:
        print(f"{len(faults)} missing. {len(active)} rules are active for {a.repo}.")
        return 1
    print(summary(record, active, unsigned))
    return 0


if __name__ == "__main__":
    sys.exit(main())
