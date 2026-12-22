#!/usr/bin/env python3
"""land: do a repository's open pull requests work together, and not just alone?

GitHub checks each pull request against its base branch. Two that are each mergeable can still
clash with each other, and nobody hears about it until one of them has landed. This tries them
together first.

  land.py plan OWNER/REPO     Order the ready pull requests, trial-merge them in turn, and
                              report each clash: the files, the other pull request, the owner.
  land.py check OWNER/REPO    Run the repository's tests on the combined tree. If they fail,
                              find the first pull request that breaks them.
  land.py where OWNER/REPO    Print where the trial log and the private clone are.

Runs on its own, or as `dispatcher.py land ...`. Needs `git` 2.40 or later and a signed-in `gh`.
Standard library only.

It never pushes, merges, labels or comments. The clone's push address is deliberately invalid.
`plan` runs nobody's code: it asks git to merge trees and never checks one out. `check` does run
code, on this machine, as you: never a fork's, and a bot's (a dependency bump, so third-party
code nobody here has read) only with --include-bots.

THE TRIAL LOG is append-only, one JSON object per line, in the instance's
`runtime/land/trials.jsonl`. With no instance for the repository it is in
`~/.locus/data/dispatcher/_land/runtime/land/trials.jsonl`, so one glob finds every log.

  trial_id      the same for the same kind, base and pull request heads, so a repeat is not
                logged twice
  kind          merge (from plan) | tests (from check)
  at, seconds, session_id, repo, base_sha
  prs           [{key: owner/repo#n, head_sha, ready_at}] in merge order. For `merge` the last
                one is the pull request on trial and the others had already gone in.
  trigger       first | retry_after_fix | master_moved | set_changed
  result        fits | conflict | tests_failed
  culprit       owner/repo#n, or null when unknown
  clashes_with  [owner/repo#n]; empty on a conflict means it clashes with the base branch
  files         the conflicting files

A later line with the same trial_id and `landed_at`, `merge_sha` says that trial's last pull
request landed. `closed_at` instead says it was closed unmerged.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DISPATCHER_HOME = Path(os.environ.get("DISPATCHER_HOME", "~/.locus/data/dispatcher")).expanduser()
# Not under ~/.locus/data: that folder can be a synced git repository, and these are full clones
# of repositories that may be private.
CACHE = Path(os.environ.get("LAND_CACHE", "~/.cache/locus/land")).expanduser()
TRANSCRIPTS = Path(os.environ.get("LAND_TRANSCRIPTS", "~/.claude/projects")).expanduser()
ALLELE_SOCKET = Path(os.environ.get("LAND_ALLELE_SOCKET", "~/.allele/control.sock")).expanduser()

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
BLOCKED_BY = re.compile(r"\b(?:depends on|blocked by|stacked on)\s*:?\s*#(\d+)", re.I)
SESSION_BRANCH = re.compile(r"(?:^|-)session-([0-9a-f]{8})$")
SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_?KEY|PRIVATE_KEY|"
                         r"^AWS_|^GH_|^GITHUB_|^SSH_AUTH_SOCK$|^GIT_", re.I)
TEST_TIMEOUT = 1800


class LandError(Exception):
    """Something stopped the trial. Nothing is concluded about any pull request."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------------------- git and gh

def git(where: Path, *args: str, ok=(0,), timeout: int = 600) -> subprocess.CompletedProcess:
    # The user's own git config is left out: a pull request's .gitattributes can name a merge
    # driver, and one configured globally would then run on its content.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_NAME="land", GIT_AUTHOR_EMAIL="land@localhost",
               GIT_COMMITTER_NAME="land", GIT_COMMITTER_EMAIL="land@localhost")
    done = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True,
                          errors="replace", env=env, timeout=timeout)
    if done.returncode not in ok:
        raise LandError(f"git {args[0]} failed: {done.stderr.strip()[-400:]}")
    return done


def graphql(query: str, **variables):
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in variables.items():
        if value is not None:
            args += ["-F" if isinstance(value, int) else "-f", f"{name}={value}"]
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=90)
    except FileNotFoundError:
        raise LandError("gh is not installed") from None
    except subprocess.TimeoutExpired:
        raise LandError("GitHub did not answer within 90 seconds") from None
    if done.returncode != 0:
        raise LandError(f"gh: {done.stderr.strip()[:400]}")
    return json.loads(done.stdout)["data"]


OPEN_Q = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    nameWithOwner squashMergeAllowed
    defaultBranchRef { name target { oid } }
    pullRequests(states: OPEN, first: 50, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url isDraft isCrossRepository createdAt body
        headRefName headRefOid baseRefName author { login __typename }
        timelineItems(itemTypes: [READY_FOR_REVIEW_EVENT], last: 1) {
          nodes { ... on ReadyForReviewEvent { createdAt } } }
      } } } }"""

ENDED_Q = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) { state mergedAt closedAt mergeCommit { oid } } } }"""


def read_repo(repo: str) -> dict:
    """The base branch and every open pull request, in our own shape."""
    owner, name = repo.split("/")
    after, prs = None, []
    while True:
        found = graphql(OPEN_Q, owner=owner, name=name, after=after)["repository"]
        if not found or not found["defaultBranchRef"]:
            raise LandError(f"{repo}: not found, or it has no default branch")
        prs += found["pullRequests"]["nodes"]
        page = found["pullRequests"]["pageInfo"]
        if not page["hasNextPage"]:
            break
        after = page["endCursor"]
    full = found["nameWithOwner"]
    out = {}
    for pr in prs:
        author = pr["author"] or {}
        ready = (pr["timelineItems"]["nodes"] or [{}])[-1].get("createdAt") or pr["createdAt"]
        out[pr["number"]] = {
            "number": pr["number"], "key": f"{full}#{pr['number']}", "title": pr["title"],
            "url": pr["url"], "draft": pr["isDraft"],
            # Anything but a plain "no" counts as a fork: the answer decides what may be run.
            "fork": pr["isCrossRepository"] is not False,
            "bot": author.get("__typename") == "Bot", "author": author.get("login") or "unknown",
            "head": pr["headRefName"], "head_sha": pr["headRefOid"], "base": pr["baseRefName"],
            "ready_at": None if pr["isDraft"] else ready, "opened_at": pr["createdAt"],
            "blockers": sorted({int(n) for n in BLOCKED_BY.findall(pr["body"] or "")}
                               - {pr["number"]}),
        }
    return {"repo": full, "base": found["defaultBranchRef"]["name"],
            "base_sha": found["defaultBranchRef"]["target"]["oid"],
            "squash": bool(found["squashMergeAllowed"]), "prs": out}


def clone_dir(repo: str) -> Path:
    return CACHE / "repos" / (repo.lower().replace("/", "__") + ".git")


@contextmanager
def private_clone(repo: str, shas: list[str]):
    """A bare clone of our own holding these commits, locked for as long as it is in use."""
    path = clone_dir(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    CACHE.chmod(0o700)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (path / "HEAD").exists():
            path.mkdir(exist_ok=True)
            git(path, "init", "--bare", "--quiet")
        url = os.environ.get("LAND_REMOTE") or f"https://github.com/{repo}.git"
        git(path, "config", "remote.origin.url", url)
        git(path, "config", "remote.origin.pushurl", "land-never-pushes://invalid")
        # Fetched by commit id, not by branch, so what is tried is exactly what GitHub listed.
        git(path, "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
            "fetch", "--quiet", "--no-tags", "origin",
            *[f"+{sha}:refs/land/{sha}" for sha in dict.fromkeys(shas)], timeout=1800)
        yield path


# ------------------------------------------------------------------------------- the order

def order(prs: dict, base: str) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Blockers first, then oldest ready. Returns the order and what had to be left out."""
    by_head = {p["head"]: p for p in prs.values() if not p["fork"]}
    waiting, chosen = [], {}
    for pr in prs.values():
        pr["parent"] = None
        if pr["draft"] and not pr.get("wanted"):
            continue
        if pr["base"] != base:
            parent = by_head.get(pr["base"])
            if not parent or parent["number"] == pr["number"]:
                waiting.append((pr, f"it targets {pr['base']}, which no open pull request is on"))
                continue
            pr["parent"] = parent["number"]
        chosen[pr["number"]] = pr
    # A child cannot land before its parent, so leaving one out leaves out all above it.
    while True:
        stuck = [p for p in chosen.values() if p["parent"] and p["parent"] not in chosen]
        if not stuck:
            break
        for pr in stuck:
            del chosen[pr["number"]]
            parent = prs[pr["parent"]]
            why = "a draft" if parent["draft"] else "not in this trial"
            waiting.append((pr, f"it is stacked on #{parent['number']}, which is {why}"))
    ordered, left = [], dict(chosen)
    while left:
        free = [p for p in left.values()
                if p["parent"] not in left and not any(b in left for b in p["blockers"])]
        # In a circle of "depends on" lines, only a real stack still has to be respected.
        free = free or [p for p in left.values() if p["parent"] not in left]
        if not free:
            waiting += [(p, "its stack goes round in a circle") for p in left.values()]
            break
        pick = min(free, key=lambda p: (p["draft"], p["ready_at"] or p["opened_at"], p["number"]))
        ordered.append(left.pop(pick["number"]))
    return ordered, waiting


# ------------------------------------------------------------------------------- merging

class Trial:
    """Lands pull requests on a pretend base branch, the way GitHub would."""

    def __init__(self, clone: Path, state: dict):
        self.clone, self.state, self.prs = clone, state, state["prs"]

    def merge(self, tip: str, head: str, base: str | None = None) -> tuple[str, list[str]]:
        extra = [f"--merge-base={base}"] if base else []
        done = git(self.clone, "merge-tree", "--write-tree", "--allow-unrelated-histories",
                   "--name-only", "--no-messages", "-z", *extra, tip, head, ok=(0, 1))
        tree, *files = [part for part in done.stdout.split("\0") if part]
        if done.returncode == 1 and not files:
            raise LandError("git reported a conflict and named no file")
        return tree, files

    def land(self, tip: str, pr: dict) -> tuple[str | None, list[str], bool]:
        """(new tip, conflicting files, whether its branch will need a rebase first).

        A stacked pull request is measured from its parent. Its branch still carries the
        parent's commits, and once the parent has been squashed git cannot tell they are the
        same work, so a plain merge would report a clash that a routine rebase clears.
        """
        rebase = False
        if pr["parent"]:
            parent = self.prs[pr["parent"]]
            base = git(self.clone, "merge-base", parent["head_sha"], pr["head_sha"],
                       ok=(0, 1)).stdout.strip()
            tree, files = self.merge(tip, pr["head_sha"], base or None)
            if not files and self.state["squash"]:
                rebase = bool(self.merge(tip, pr["head_sha"])[1])
        else:
            tree, files = self.merge(tip, pr["head_sha"])
        if files:
            return None, files, False
        parents = ["-p", tip] + ([] if self.state["squash"] else ["-p", pr["head_sha"]])
        return git(self.clone, "commit-tree", tree, *parents, "-m",
                   f"land trial: {pr['key']}").stdout.strip(), [], rebase

    def land_all(self, prs: list[dict]) -> str | None:
        tip = self.state["base_sha"]
        for pr in prs:
            tip, _, _ = self.land(tip, pr)
            if tip is None:
                return None
        return tip

    def below(self, pr: dict) -> list[int]:
        """Its stack, from the bottom, without itself."""
        chain = []
        while pr["parent"] and pr["parent"] not in chain:
            chain.insert(0, pr["parent"])
            pr = self.prs[pr["parent"]]
        return chain

    def blame(self, pr: dict, landed: list[dict], files: list[str]) -> tuple[list[dict], str]:
        """Which of those already in does it clash with? (the pull requests, how we know)."""
        own = self.below(pr)
        stack = [self.prs[n] for n in own]
        # Its own parent first: a parent that moved on is that pull request's news, not master's.
        if stack and self.merge(stack[-1]["head_sha"], pr["head_sha"])[1]:
            return [stack[-1]], "parent"
        if self.land_all(stack + [pr]) is None:
            return [], "base"
        pairs = []
        for other in landed:
            if other["number"] in own:
                continue
            need = set(own) | set(self.below(other)) | {other["number"]}
            if self.land_all([p for p in landed if p["number"] in need] + [pr]) is None:
                pairs.append(other)
        # Something stacked on the real culprit clashes too, only because it carries it along.
        numbers = {p["number"] for p in pairs}
        pairs = [p for p in pairs if not numbers & set(self.below(p))]
        if pairs:
            return pairs, "pair"
        # No single one clashes with it. Name those that touched the same files.
        near = [p for p in landed if p["number"] not in own and self.touched(p) & set(files)]
        return near, "together"

    def touched(self, pr: dict) -> set[str]:
        against = self.prs[pr["parent"]]["head_sha"] if pr["parent"] else self.state["base_sha"]
        out = git(self.clone, "diff", "--name-only", "-z", f"{against}...{pr['head_sha']}").stdout
        return set(filter(None, out.split("\0")))


# ------------------------------------------------------------------------------- the log

def instance_for(repo: str, given: str | None) -> Path:
    """The Dispatcher instance that serves this repository, or a shared folder when none does."""
    given = given or os.environ.get("DISPATCHER_INSTANCE")
    if given:
        path = Path(given).expanduser() if os.sep in given else DISPATCHER_HOME / given
        if not (path / "config.json").is_file():
            raise LandError(f"no Dispatcher instance at {path}")
        return path
    serving = [p.parent for p in sorted(DISPATCHER_HOME.glob("*/config.json"))
               if repo.lower() in served(config(p.parent))]
    return serving[0] if len(serving) == 1 else DISPATCHER_HOME / "_land"


def config(instance: Path) -> dict:
    try:
        found = json.loads((instance / "config.json").read_text())
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def settings(cfg: dict) -> dict:
    land = cfg.get("land")
    return land if isinstance(land, dict) else {}


def served(cfg: dict) -> set[str]:
    mapped = (cfg.get("allele") or {}).get("repo_project_map") or {}
    return {str(r).lower() for r in [*mapped, *(settings(cfg).get("repos") or [])]}


def land_dir(instance: Path) -> Path:
    override = os.environ.get("DISPATCHER_RUNTIME")
    return (Path(override).expanduser() if override else instance / "runtime") / "land"


class Log:
    def __init__(self, folder: Path, repo: str):
        self.path, self.repo, self.lines = folder / "trials.jsonl", repo, []
        if self.path.exists():
            for line in self.path.read_text(errors="replace").splitlines():
                try:
                    self.lines.append(json.loads(line))
                except ValueError:
                    continue  # a half-written line must not stop the next trial
        self.known = {x.get("trial_id") for x in self.lines}
        self.ended = {x["trial_id"] for x in self.lines if "landed_at" in x or "closed_at" in x}

    def append(self, record: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a") as out:
            fcntl.flock(out, fcntl.LOCK_EX)
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.lines.append(record)

    def last(self, kind: str, key: str | None = None) -> dict | None:
        for line in reversed(self.lines):
            if (line.get("kind") == kind and line.get("repo") == self.repo and line.get("prs")
                    and (key is None or line["prs"][-1]["key"] == key)):
                return line
        return None

    def trigger(self, before: dict | None, base_sha: str, prs: list[dict]) -> str:
        if not before:
            return "first"
        heads = {p["key"]: p["head_sha"] for p in before["prs"]}
        blamed = before.get("culprit") or before["prs"][-1]["key"]
        now = {p["key"]: p["head_sha"] for p in prs}
        if before["result"] != "fits" and blamed in now and now[blamed] != heads.get(blamed):
            return "retry_after_fix"
        return "master_moved" if before["base_sha"] != base_sha else "set_changed"

    def trial(self, kind: str, state: dict, prs: list[dict], **result) -> dict:
        parts = [kind, state["repo"], state["base_sha"],
                 *[f"{p['key']}@{p['head_sha']}" for p in prs]]
        tid = hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]
        before = self.last(kind, prs[-1]["key"] if kind == "merge" else None)
        record = {
            "trial_id": tid, "kind": kind, "at": now_iso(),
            "trigger": self.trigger(before, state["base_sha"], prs),
            "session_id": os.environ.get("CLAUDE_CODE_SESSION_ID"), "repo": state["repo"],
            "base_sha": state["base_sha"],
            "prs": [{k: p[k] for k in ("key", "head_sha", "ready_at")} for p in prs], **result}
        if tid not in self.known:
            self.append(record)
            self.known.add(tid)
        return record

    def note_ended(self, open_numbers: set[int]) -> None:
        """Add the landing line for each pull request tried before that is no longer open."""
        latest = {}
        for line in self.lines:
            if line.get("kind") == "merge" and line.get("repo") == self.repo and line.get("prs"):
                latest[line["prs"][-1]["key"]] = line["trial_id"]
        owner, name = self.repo.split("/")
        for key, tid in latest.items():
            number = int(key.rsplit("#", 1)[1])
            if number in open_numbers or tid in self.ended:
                continue
            pr = (graphql(ENDED_Q, owner=owner, name=name, number=number)["repository"]
                  or {}).get("pullRequest")
            if not pr or pr["state"] == "OPEN":
                continue
            record = {"trial_id": tid, "repo": self.repo, "pr": key}
            if pr["state"] == "MERGED":
                record.update(landed_at=pr["mergedAt"],
                              merge_sha=(pr["mergeCommit"] or {}).get("oid"))
            else:
                record.update(closed_at=pr["closedAt"])
            self.append(record)
            self.ended.add(tid)


# ------------------------------------------------------------------------------- the owner

def search(patterns: list[str]) -> list[tuple[str, str]]:
    """(file, line) for every transcript line holding one of these exact strings."""
    if not TRANSCRIPTS.is_dir() or not patterns:
        return []
    wanted = [arg for p in patterns for arg in ("-e", p)]
    if shutil.which("rg"):
        args = ["rg", "--no-config", "--no-ignore", "--hidden", "--no-heading",
                "--with-filename", "--null", "-F", "-g", "*.jsonl", *wanted, "--",
                str(TRANSCRIPTS)]
    else:
        args = ["grep", "-r", "-F", "-H", "--null", "--include=*.jsonl", *wanted, "--",
                str(TRANSCRIPTS)]
    try:
        out = subprocess.run(args, capture_output=True, text=True, errors="replace",
                             timeout=120).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []  # an owner is a help, never a reason to lose the plan
    return [tuple(line.split("\0", 1)) for line in out.splitlines() if "\0" in line]


def live_sessions() -> dict[str, dict]:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(3)
            conn.connect(str(ALLELE_SOCKET))
            conn.sendall(b'{"op": "sessions_list"}\n')
            answer = json.loads(conn.makefile("r").readline())
        return {s["session_id"]: s for s in answer.get("sessions") or []}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def find_owners(repo: str, prs: list[dict], folder: Path) -> dict[int, dict]:
    """The session most likely to be able to fix each pull request, and why we think so.

    Best evidence first: the Dispatcher's ledger, then a branch Allele named after its session,
    then a session that linked the pull request from the branch it is on. A session that only linked it may have been reviewing it, so that
    is reported as a maybe. Transcripts expire, so what is found is kept in owners.json.
    """
    kept_at = folder / "owners.json"
    try:
        kept = json.loads(kept_at.read_text())
    except (OSError, ValueError):
        kept = {}
    found = {}
    for path in DISPATCHER_HOME.glob("*/runtime/ledger/*.json"):
        try:
            entry = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if entry.get("mode") == "review" or not entry.get("session_id"):
            continue
        for pr in prs:
            if str(entry.get("pr_url") or "").lower().rstrip("/") == pr["url"].lower():
                found[pr["number"]] = {"session_id": entry["session_id"], "sure": True,
                                       "why": "the Dispatcher's ledger"}
    for pr in prs:
        named = SESSION_BRANCH.search(pr["head"])
        if named and not pr["fork"] and pr["number"] not in found:
            found[pr["number"]] = {"session_id": named.group(1), "sure": True,
                                   "why": "the branch is named after it"}
    links: dict[int, dict[str, set]] = {}
    urls = {pr["url"].lower(): pr for pr in prs if pr["number"] not in found}
    for file, line in search([f'"prUrl":"{pr["url"]}"' for pr in urls.values()]):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        # The address also turns up inside messages. Only the record itself is a link.
        if not isinstance(record, dict) or record.get("type") != "pr-link":
            continue
        pr = urls.get(str(record.get("prUrl")).lower())
        if pr and record.get("sessionId"):
            links.setdefault(pr["number"], {}).setdefault(record["sessionId"], set()).add(file)
    for pr in urls.values():
        sessions = links.get(pr["number"], {})
        on_branch = [s for s, files in sessions.items()
                     if any(on(file, pr["head"]) for file in files)]
        if len(on_branch) == 1:
            found[pr["number"]] = {"session_id": on_branch[0], "sure": True,
                                   "why": "it worked on that branch"}
        elif len(sessions) == 1:
            found[pr["number"]] = {"session_id": next(iter(sessions)), "sure": False,
                                   "why": "the only session that linked it, maybe as a reviewer"}
        elif sessions:
            found[pr["number"]] = {"session_id": None, "sure": False,
                                   "why": f"{len(on_branch or sessions)} sessions could own it"}
    for pr in prs:
        now, before = found.get(pr["number"]), kept.get(pr["key"])
        if now and (now["sure"] or not before):
            kept[pr["key"]] = now
        elif before:
            found[pr["number"]] = before
    folder.mkdir(parents=True, exist_ok=True)
    partial = kept_at.with_name(f".owners.{os.getpid()}.tmp")
    partial.write_text(json.dumps(kept, indent=1))
    os.replace(partial, kept_at)
    live = live_sessions() if found else {}
    for pr in prs:
        owner = found.setdefault(pr["number"], {"session_id": None, "sure": False,
                                                "why": "no session found"})
        # A branch name carries only the first eight characters of the id.
        session = next((s for sid, s in live.items()
                        if owner["session_id"] and sid.startswith(owner["session_id"])), {})
        owner["session_id"] = session.get("session_id") or owner["session_id"]
        owner.update(author=pr["author"], name=session.get("name"), state=session.get("state"))
    return found


def on(file: str, branch: str) -> bool:
    needle = f'"gitBranch":{json.dumps(branch)}'
    try:
        with open(file, errors="replace") as lines:
            return any(needle in line for line in lines)
    except OSError:
        return False


def owner_text(owner: dict) -> str:
    if not owner["session_id"]:
        return f"{owner['author']} on GitHub ({owner['why']})"
    named = f"\"{owner['name']}\" " if owner["name"] else ""
    state = f", {owner['state']}" if owner["state"] else ", not open in Allele"
    return (f"{'' if owner['sure'] else 'maybe '}session {named}"
            f"{owner['session_id'][:8]}{state} ({owner['why']})")


# ------------------------------------------------------------------------------- plan

def pick(state: dict, drafts: bool, only: set[int] | None) -> None:
    for pr in state["prs"].values():
        pr["wanted"] = drafts or bool(only and pr["number"] in only)
    if only:
        missing = only - set(state["prs"])
        if missing:
            raise LandError("not open: " + ", ".join(f"#{n}" for n in sorted(missing)))
        # A stack comes with what it stands on.
        by_head = {p["head"]: p for p in state["prs"].values() if not p["fork"]}
        keep, todo = set(), sorted(only)
        while todo:
            number = todo.pop()
            if number in keep:
                continue
            keep.add(number)
            pr = state["prs"][number]
            pr["wanted"] = True
            if pr["base"] != state["base"] and pr["base"] in by_head:
                todo.append(by_head[pr["base"]]["number"])
        state["prs"] = {n: p for n, p in state["prs"].items() if n in keep}


def run_plan(trial: Trial, ordered: list[dict], log: Log | None) -> tuple[list, list, list, str]:
    """(landed, clashes, left out, the tip commit)."""
    state, landed, clashes, out = trial.state, [], [], []
    tip, failed = state["base_sha"], set()
    for pr in ordered:
        if pr["parent"] in failed:
            failed.add(pr["number"])
            out.append((pr, f"it is stacked on #{pr['parent']}, which did not go in"))
            continue
        started = time.monotonic()
        new, files, rebase = trial.land(tip, pr)
        others, how = ([], None) if new else trial.blame(pr, landed, files)
        if log:
            log.trial("merge", state, landed + [pr], result="fits" if new else "conflict",
                      culprit=None if new else pr["key"],
                      clashes_with=[p["key"] for p in others], files=files,
                      seconds=round(time.monotonic() - started, 2))
        if new:
            pr["rebase"] = rebase
            landed.append(pr)
            tip = new
        else:
            failed.add(pr["number"])
            clashes.append({"pr": pr, "files": files, "with": others, "how": how})
    return landed, clashes, out, tip


def plan(repo: str, instance: str | None = None, drafts: bool = False,
         only: set[int] | None = None, state: dict | None = None, record: bool = True) -> dict:
    started = time.monotonic()
    state = state or read_repo(repo)
    open_numbers = set(state["prs"])
    folder = land_dir(instance_for(state["repo"], instance))
    log = Log(folder, state["repo"]) if record else None
    pick(state, drafts, only)
    ordered, waiting = order(state["prs"], state["base"])
    landed, clashes, owners = [], [], {}
    if ordered:
        shas = [state["base_sha"], *[p["head_sha"] for p in ordered]]
        with private_clone(state["repo"], shas) as clone:
            landed, clashes, out, _ = run_plan(Trial(clone, state), ordered, log)
            waiting += out
    if log:
        log.note_ended(open_numbers)
    involved = {p["number"]: p for c in clashes for p in [c["pr"], *c["with"]]}
    if involved:
        owners = find_owners(state["repo"], list(involved.values()), folder)
    return {"repo": state["repo"], "base": state["base"], "base_sha": state["base_sha"],
            "landed": landed, "clashes": clashes, "waiting": waiting, "owners": owners,
            "drafts": 0 if drafts else sum(p["draft"] and not p["wanted"]
                                           for p in state["prs"].values()),
            "log": str(log.path) if log else None,
            "seconds": round(time.monotonic() - started, 1)}


def as_json(result: dict) -> dict:
    def short(pr):
        return {k: pr[k] for k in ("key", "title", "url", "head_sha", "ready_at", "draft")}
    return {
        **{k: result[k] for k in ("repo", "base", "base_sha", "log", "seconds")},
        "fits": [{**short(p), "needs_rebase": p["rebase"]} for p in result["landed"]],
        "clashes": [{**short(c["pr"]), "files": c["files"], "how": c["how"],
                     "clashes_with": [short(p) for p in c["with"]],
                     "owner": result["owners"][c["pr"]["number"]],
                     "other_owners": [result["owners"][p["number"]] for p in c["with"]]}
                    for c in result["clashes"]],
        "not_tried": [{**short(p), "why": why} for p, why in result["waiting"]]}


def show_plan(result: dict) -> None:
    landed, clashes = result["landed"], result["clashes"]
    total = len(landed) + len(clashes)
    print(f"{result['repo']}: {len(landed)} of {total} go in together on {result['base']} "
          f"{result['base_sha'][:8]}, {len(clashes)} clash{'' if len(clashes) == 1 else 'es'}")
    if landed:
        print("\nMerge in this order")
    for i, pr in enumerate(landed, 1):
        notes = [n for n in (f"on #{pr['parent']}" if pr["parent"] else "",
                             "needs a rebase once its parent is squashed" if pr["rebase"] else "",
                             "draft" if pr["draft"] else "", "fork" if pr["fork"] else "") if n]
        print(f"  {i:>2}. #{pr['number']} {pr['title'][:70]}"
              + (f"  [{'; '.join(notes)}]" if notes else ""))
    if clashes:
        print("\nClashes")
    for clash in clashes:
        pr, others = clash["pr"], ", ".join(f"#{p['number']}" for p in clash["with"])
        against = {"base": f"{result['base']} as it is now", "pair": others,
                   "parent": f"{others}, which it is stacked on and which has moved",
                   "together": "several at once"
                               + (f", which touch the same files: {others}" if others else "")}
        print(f"  #{pr['number']} {pr['title'][:70]}\n      with   {against[clash['how']]}")
        for name in clash["files"][:8]:
            print(f"      file   {name}")
        if len(clash["files"]) > 8:
            print(f"      file   and {len(clash['files']) - 8} more")
        print(f"      owner  {owner_text(result['owners'][pr['number']])}")
        for other in clash["with"]:
            print(f"      #{other['number']} is {owner_text(result['owners'][other['number']])}")
    if result["waiting"]:
        print("\nNot tried")
    for pr, why in result["waiting"]:
        print(f"  #{pr['number']} {pr['title'][:70]}\n      because {why}")
    if result["drafts"]:
        print(f"\n{result['drafts']} drafts left out. Add --drafts to try them too.")
    print(f"\n{result['seconds']}s. Nothing was pushed, merged or labelled."
          + (f" Log: {result['log']}" if result["log"] else " Nothing was logged."))


# ------------------------------------------------------------------------------- check

class Tests:
    """Runs one command on one tree after another, in a throwaway checkout."""

    def __init__(self, clone: Path, tree: Path, command: str, output: Path, timeout: int):
        self.clone, self.tree, self.command = clone, tree, command
        self.output, self.timeout, self.runs = output, timeout, 0
        # Tests need no credentials, and this is code nobody has merged yet. This is hygiene and
        # not a sandbox: the command can still read your files.
        self.env = {k: v for k, v in os.environ.items() if not SECRET_NAME.search(k)}
        self.env["CI"] = "1"

    def passes(self, commit: str, label: str) -> bool:
        git(self.tree, "checkout", "--quiet", "--force", "--detach", commit)
        # Ignored files stay, so the second build does not start from nothing.
        git(self.tree, "clean", "-ffdq")
        self.runs += 1
        started = time.monotonic()
        with open(self.output, "a") as out:
            out.write(f"\n===== run {self.runs}: {label}\n")
            out.flush()
            proc = subprocess.Popen(["/bin/sh", "-c", self.command], cwd=self.tree, env=self.env,
                                    stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code = proc.wait(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                raise LandError(f"the tests were still running after {self.timeout}s on {label}, "
                                f"so nothing is concluded. Output: {self.output}") from None
            finally:
                try:  # and anything the tests left running
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait()
        print(f"  {'pass' if code == 0 else 'FAIL'}  {label}  "
              f"({time.monotonic() - started:.0f}s)", flush=True)
        return code == 0


def find_breaker(tests: Tests, tips: list[str], names: list[str]) -> tuple[str, int | None]:
    """tips[0] is the base alone and tips[i] adds names[i-1]. Returns (verdict, index).

    Verdicts: pass, flaky (failed then passed), base (fails with nothing merged), broken (index
    is the first that breaks it), unsure (a rerun contradicted the search, so nobody is blamed).
    """
    last = len(names)

    def label(i: int) -> str:
        return "the base alone" if i == 0 else f"up to {names[i - 1]}"

    if tests.passes(tips[last], f"all {last} together"):
        return "pass", None
    if tests.passes(tips[last], f"all {last} together, again"):
        return "flaky", None
    if not tests.passes(tips[0], label(0)):
        return "base", None
    good, bad = 0, last
    while bad - good > 1:
        middle = (good + bad) // 2
        if tests.passes(tips[middle], label(middle)):
            good = middle
        else:
            bad = middle
    # One failure on a prefix might have been luck. The full set has already failed twice.
    if bad != last and tests.passes(tips[bad], label(bad) + ", again"):
        return "unsure", None
    return "broken", bad


def check(repo: str, instance: str | None, command: str | None, drafts: bool, bots: bool,
          only: set[int] | None, timeout: int) -> int:
    state = read_repo(repo)
    home = instance_for(state["repo"], instance)
    if not command:
        commands = settings(config(home)).get("checks") or {}
        command = next((c for r, c in commands.items() if r.lower() == state["repo"].lower()),
                       None)
    if not command:
        raise LandError(f"no test command for {state['repo']}. Pass --cmd 'make test', or set "
                        f"land.checks in {home / 'config.json'}")
    pick(state, drafts, only)
    refused = {n: "a fork, whose code is never run here" if p["fork"]
               else "a bot's, so new third-party code (--include-bots runs it)"
               for n, p in state["prs"].items()
               if p["fork"] or (p["bot"] and not bots)}
    # Kept in the set until the order is made, so that what is stacked on one goes with it.
    ordered, _ = order(state["prs"], state["base"])
    allowed = []
    for pr in ordered:
        if pr["number"] in refused:
            print(f"  skip  #{pr['number']}: {refused[pr['number']]}")
        elif pr["parent"] in refused:
            refused[pr["number"]] = f"stacked on #{pr['parent']}"
            print(f"  skip  #{pr['number']}: stacked on #{pr['parent']}, which was skipped")
        else:
            allowed.append(pr)
    if not allowed:
        print(f"{state['repo']}: no pull request to test.")
        return 0
    folder = land_dir(home)
    log = Log(folder, state["repo"])
    started = time.monotonic()
    with private_clone(state["repo"], [state["base_sha"], *[p["head_sha"] for p in allowed]]) as c:
        trial = Trial(c, state)
        landed, clashes, left, _ = run_plan(trial, allowed, None)
        for pr in [clash["pr"] for clash in clashes] + [pr for pr, _ in left]:
            print(f"  skip  #{pr['number']}: it does not merge. See `land plan`.")
        if not landed:
            print(f"{state['repo']}: nothing merges, so there is nothing to test.")
            return 1
        tips = [state["base_sha"]]
        for pr in landed:
            tips.append(trial.land(tips[-1], pr)[0])
        output = CACHE / "output" / f"{state['repo'].replace('/', '__')}-{int(time.time())}.log"
        output.parent.mkdir(parents=True, exist_ok=True)
        print(f"Testing {', '.join('#' + str(p['number']) for p in landed)} on {state['base']} "
              f"{state['base_sha'][:8]} with: {command}", flush=True)
        scratch = Path(tempfile.mkdtemp(prefix="land-check-"))
        try:
            git(c, "worktree", "add", "--quiet", "--detach", str(scratch / "tree"), tips[-1])
            tests = Tests(c, scratch / "tree", command, output, timeout)
            verdict, index = find_breaker(tests, tips, [f"#{p['number']}" for p in landed])
            breaker = landed[index - 1] if index else None
            alone = None
            if breaker and index > 1:
                needed = [state["prs"][n] for n in trial.below(breaker)] + [breaker]
                tip = trial.land_all(needed)
                alone = tip and not tests.passes(tip, f"#{breaker['number']} without the others")
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
            git(c, "worktree", "prune", ok=(0, 128))
    fits = verdict in ("pass", "flaky")
    log.trial("tests", state, landed, result="fits" if fits else "tests_failed",
              culprit=breaker["key"] if breaker else None, clashes_with=[], files=[],
              verdict=verdict, runs=tests.runs, seconds=round(time.monotonic() - started, 1))
    print({"pass": "\nThey pass together.",
           "flaky": "\nThey failed once and then passed. Treat a test as flaky, not a clash.",
           "base": f"\n{state['base']} fails on its own, before any pull request. Fix that first; "
                   f"no pull request is blamed.",
           "unsure": "\nThey fail together, but a rerun disagreed with the search, so no pull "
                     "request is blamed.",
           "broken": ""}[verdict], end="" if verdict == "broken" else "\n")
    if breaker:
        owner = find_owners(state["repo"], [breaker], folder)[breaker["number"]]
        how = ("" if alone is None else " It fails without the others too." if alone
               else " It passes without them, so it only breaks in combination.")
        print(f"\n#{breaker['number']} {breaker['title']} is the first to break the tests.{how}\n"
              f"  owner  {owner_text(owner)}")
    print(f"Output: {output}\nLog: {log.path}")
    return 0 if fits else 1


# ------------------------------------------------------------------------------- the poller

def broken_events(repo: str, instance: str, seen: dict) -> list[dict]:
    """The clashes in `repo` nobody has been told about. `seen` is the caller's to keep.

    One GitHub query when nothing has moved. Each clash is told once per pair of head commits.
    """
    state = read_repo(repo)
    mark = hashlib.sha256(json.dumps(
        [state["base_sha"], sorted((n, p["head_sha"], p["draft"], p["base"], p["blockers"])
                                   for n, p in state["prs"].items())]).encode()).hexdigest()
    if seen.get("mark") == mark:
        return []
    result = plan(repo, instance, state=state)
    told, events = seen.get("told") or [], []
    current = []
    for clash in as_json(result)["clashes"]:
        others = clash["clashes_with"]
        pair = "|".join(sorted([f"{clash['key']}@{clash['head_sha']}",
                                *[f"{p['key']}@{p['head_sha']}" for p in others]]))
        current.append(pair)
        if pair not in told:
            events.append({"repo": result["repo"], "pr": clash["key"], "url": clash["url"],
                           "title": clash["title"], "clashes_with": [p["key"] for p in others],
                           "how": clash["how"], "files": clash["files"][:20],
                           "base_sha": result["base_sha"], "owner": clash["owner"],
                           "other_owners": clash["other_owners"]})
    # Set last, so a plan that threw is tried again on the next tick.
    seen.update(mark=mark, told=(told + [p for p in current if p not in told])[-200:])
    return events


# ------------------------------------------------------------------------------- command line

def numbers(value: str) -> set[int]:
    try:
        return {int(n.strip().lstrip("#")) for n in value.split(",") if n.strip()}
    except ValueError:
        raise argparse.ArgumentTypeError("expected pull request numbers, like 12,15") from None


def seconds(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError("expected a whole number of seconds")
    return int(value)


def main(argv: list[str] | None = None, instance: str | None = None, prog: str = "land.py") -> int:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("repo", metavar="OWNER/REPO")
    common.add_argument("--instance", default=instance,
                        help="the Dispatcher instance whose log to use (default: the one that "
                             "serves this repository, else a shared log)")
    choose = argparse.ArgumentParser(add_help=False)
    choose.add_argument("--drafts", action="store_true", help="try drafts too")
    choose.add_argument("--only", type=numbers, metavar="N,N",
                        help="only these pull requests, and what they are stacked on")
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("plan", parents=[common, choose], help="order and trial-merge")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-log", dest="record", action="store_false", help="write no trial lines")
    p = sub.add_parser("check", parents=[common, choose], help="test the combined tree")
    p.add_argument("--cmd", help="the test command (default: land.checks in the instance config)")
    p.add_argument("--include-bots", dest="bots", action="store_true",
                   help="also run pull requests a bot opened")
    p.add_argument("--timeout", type=seconds, default=TEST_TIMEOUT, metavar="SECONDS",
                   help=f"give up on one run after this long (default {TEST_TIMEOUT})")
    sub.add_parser("where", parents=[common], help="print the log and clone paths")
    args = parser.parse_args(argv)
    if not REPO.fullmatch(args.repo):
        parser.error(f"expected OWNER/REPO, got {args.repo!r}")
    try:
        if args.action == "plan":
            result = plan(args.repo, args.instance, args.drafts, args.only, record=args.record)
            if args.json:
                print(json.dumps(as_json(result), indent=2, ensure_ascii=False))
            else:
                show_plan(result)
            return 0
        if args.action == "check":
            return check(args.repo, args.instance, args.cmd, args.drafts, args.bots, args.only,
                         args.timeout)
        print(f"log    {land_dir(instance_for(args.repo, args.instance)) / 'trials.jsonl'}\n"
              f"clone  {clone_dir(args.repo)}")
        return 0
    except (LandError, subprocess.TimeoutExpired) as exc:
        print(f"land: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
