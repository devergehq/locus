#!/usr/bin/env python3
"""Dispatcher: Linear labels + GitHub review requests -> allele worker sessions.

The deterministic half of the agent dispatcher. The judgement half (claiming, dispatching,
talking to the principal) lives in SKILL.md and runs in a human-started allele session.
Standard library only.

CODE and CONFIG are separate roots, and the distinction is load-bearing:

  code      this file's directory. Worker briefs, the config template. Read-only, shipped
            with the plugin, identical for every instance.
  instance  ~/.locus/data/dispatcher/<slug>/. config.json plus runtime/ (ledger, watch
            state, poll state, heartbeat). Written, per-repo, never shipped.

Resolve an instance with --instance <slug>, or $DISPATCHER_INSTANCE, or by having exactly
one instance installed. `doctor` prints both roots.

  init --instance SLUG                   Create the Agent label group and write config.json.
  poll [--once] [--backlog|--no-backlog] Dispatcher's eyes. One JSON line per new event.
  watch KEY [--pr OWNER/REPO#N] [--once] A worker's eyes on its own ticket and PR.
                                         Stops when the key's ledger status says nothing will
                                         speak on it again, or at --max-hours / --max-ticks.
  reap [--dry-run]                       Terminate this instance's orphaned watchers and
                                         remove cursor files for keys that are finished with.
  ledger list [--all] | get KEY | put KEY [k=v ...] [--note TEXT] [--by WHO]
  label ISSUE STATE [--state NAME]       Set the ticket's one Agent-group label ('none' clears).
  comment ISSUE [--key KEY] [--mode M] [--reply-to ID]   Signed Linear comment, body on stdin.
  brief KEY                              Print the dispatch prompt for the ledger entry KEY.
  take KEY [--instead-of ID] [--not-taken]  May a session be started for this claimed review? Takes it
                                         in Review Desk first, so that two dispatchers never start
                                         the same one. Exits 0 only on the verdict `start`.
  release KEY                            The session could not be created: let another have it.
  review-posted KEY --approved-at N --body-file P
                                         Read-only: is the principal's approved review already
                                         on that pull request? What makes posting once safe.
  land plan|check|where OWNER/REPO       Do the open pull requests work together? `plan` trial-merges
                                         them in order and names each clash; `check` runs the tests
                                         on the combined tree. Lives in land.py, which also runs
                                         on its own. Never pushes, merges or labels.
  ci-green OWNER/REPO#N                  Read-only: did the checks named in config.json's
                                         `ci.required_checks` run and pass on that pull request?
                                         Says ok, FAILING, MISSING or NOT SET; exits 0 only on ok.
  status                                 Ledger vs allele, as a table.
  doctor                                 Check env, auth, labels, paths.

Nothing here posts to GitHub. Linear writes happen only through `label` and `comment`.

Review Desk, when it is installed, is a third source and a third set of a worker's eyes: the
poller asks it what needs an agent, the watcher relays the developer's two sign-offs to the
session waiting for them, and `review-posted` asks GitHub whether an approved draft is already
up. Absent is silent, broken is loud, and neither ever blocks a review. Nothing here can sign
off: Review Desk's command line has no command for it, and this file makes exactly one HTTP
call to the dashboard, for `doctor`'s health line.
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
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# The code root: worker briefs and the config template, shipped read-only beside this file.
CODE_DIR = Path(__file__).resolve().parent

# The instance root: everything that differs between repos, and everything that is written.
DISPATCHER_HOME = Path(os.environ.get("DISPATCHER_HOME", "~/.locus/data/dispatcher")).expanduser()

_instance: Path | None = None


SLUG = re.compile(r"[A-Za-z0-9._-]+")

ME = Path(__file__).resolve()


def instance_path(value: str) -> Path:
    """A slug under DISPATCHER_HOME, or a path used as given.

    Accepting a path is what lets `brief` hand a worker something that resolves without
    inheriting this process's environment: a bare slug only means anything relative to a
    DISPATCHER_HOME the worker cannot see.
    """
    if os.sep in value or value.startswith("~"):
        path = Path(value).expanduser()
        if not path.is_absolute():
            # A poller is started by a supervisor whose working directory is not the operator's,
            # so a relative path in a launchd plist or systemd unit resolves somewhere else
            # entirely — and silently, since it would simply fail to find a config.json.
            raise SystemExit(f"instance path {value!r} must be absolute, or a bare slug under "
                             f"{DISPATCHER_HOME}")
        return path.resolve()
    if not SLUG.fullmatch(value) or value in (".", ".."):
        raise SystemExit(f"bad instance slug {value!r}: letters, digits, dot, dash, underscore, "
                         f"or an explicit path")
    return DISPATCHER_HOME / value


def resolve_instance(slug: str | None) -> Path:
    """Find the instance directory, or explain how to make one.

    Identity is `config.json`, not directory name: a directory without one is not an
    instance, which is what keeps stray subdirectories from being mistaken for a half
    installed one.
    """
    slug = slug or os.environ.get("DISPATCHER_INSTANCE")
    if slug:
        path = instance_path(slug)
        if not (path / "config.json").is_file():
            raise SystemExit(
                f"no config.json in {path}\n"
                f"create it with:  python3 {ME} init --instance {slug} --team-key KEY"
            )
        return path
    found = sorted(p.parent for p in DISPATCHER_HOME.glob("*/config.json"))
    if len(found) == 1:
        return found[0]
    if not found:
        raise SystemExit(
            f"no dispatcher instance under {DISPATCHER_HOME}\n"
            f"create one with:  python3 {ME} init --instance <slug> --team-key KEY"
        )
    names = ", ".join(p.name for p in found)
    raise SystemExit(f"several instances ({names}); pass --instance <slug> or set DISPATCHER_INSTANCE")


def instance() -> Path:
    global _instance
    if _instance is None:
        _instance = resolve_instance(None)
    return _instance


def runtime() -> Path:
    override = os.environ.get("DISPATCHER_RUNTIME")
    return Path(override).expanduser() if override else instance() / "runtime"


def ledger_dir() -> Path:
    return runtime() / "ledger"


def watch_dir() -> Path:
    return runtime() / "watch"


def poll_state() -> Path:
    return runtime() / "poll-state.json"


def heartbeat() -> Path:
    return runtime() / "poller-heartbeat"


def quiet_log() -> Path:
    return runtime() / "quiet-log.jsonl"


def error_log() -> Path:
    """Where a thrown poller section is recorded, independently of stdout. See `record_error`."""
    return runtime() / "poller-errors.jsonl"

# Ledger statuses. WORKING counts against max_workers; ALIVE means a session should exist.
#
# `blocked` is a working status deliberately, but NOT for the two reasons first written down
# here, both of which are false and were caught by a red team before they could mislead anyone:
#
#   * It is not what stops the poller re-triggering. `linear_triggers` gates on the *label*
#     (`if not mode: continue`) before it reads a status at all. `Agent - Blocked` does that.
#   * It is not what keeps it on `D status`. That filter is `ALIVE | {"queued"}`, and `queued`
#     is already visible while sitting outside WORKING.
#
# The real reason is the one set it must stay OUT of: REDISPATCHABLE. `SKILL.md` tells the
# Dispatcher to drain `queued` entries whenever a slot frees, so a held parent filed as
# redispatchable would be dispatched again by the queue-drain — which is precisely what
# `stack.v2.md` §3d-ii forbids ("One resolver per hold"). WORKING is the set that is visible,
# not redispatchable, and already sibling to `needs-input`, which `blocked` is the other half
# of: `needs-input` is somebody owing an answer, `blocked` is the work not being ready.
#
# Its one cost is that WORKING ⊂ ALIVE, and ALIVE means "a session should exist" — which a
# handed-back parent's does not. `liveness()` opts it back out; see the guard there.
WORKING = {"claimed", "active", "needs-input", "blocked"}
ALIVE = WORKING | {"done", "stopped"}
REDISPATCHABLE = {None, "queued", "lost", "failed", "discarded"}
# ALIVE minus `claimed`: the statuses a WORKER wrote about itself, so `_common.md`'s first five
# minutes have run and its watcher has armed. `claimed` is the Dispatcher's word, written before
# `allele_sessions_create` and therefore before any session exists to arm anything.
#
# Read by `cannot_be_told` and nothing else. That function's correctness rests on "an absent
# cursor means the watcher has been and gone, not that it has yet to start", which is true of
# every status here and false of `claimed` alone — so the set is the premise written down rather
# than left in a `!= "done"` that happened to imply it.
WORKER_ARMED = ALIVE - {"claimed"}
# Statuses deliberately in NO set above, and the absence is the behaviour rather than an
# oversight: `merged` and `deferred` mean no session should exist (so not ALIVE) and the item
# must never be dispatched again (so not REDISPATCHABLE). They therefore stop appearing as live
# work with no call-site change. A named TERMINAL set was proposed and declined — nothing would
# read it, and a constant nothing reads is a second place for this decision to drift.
#
# **DEV-945 gave it a reader, so here it is.** Recording a review request on sight means Review
# Desk's work list now carries a `review_requested` item for keys it never had one for, and the
# Review Desk source must not offer a key somebody has already decided about. `skipped` is the
# principal's own decision; `deferred` and `merged` are the two above. Read by
# `request_spoken_for` and by nothing else, which is why it is defined here rather than guessed
# at there — the set and the paragraph above it have to agree, and now they are adjacent.
DECIDED = {"skipped", "deferred", "merged"}

# Statuses after which nothing will ever speak on the key again, so a `watch` process still
# running on it is an orphan. Read by `cmd_watch`, `cmd_doctor` and `cmd_reap`.
#
# The set above says a named TERMINAL set was declined because nothing would read it. Three
# things now do, so that argument has expired rather than been overruled — but the reason it was
# made still governs what goes IN. A status is a member because a call site acts on it, not
# because it sounds final:
#
#   `lost`      the Dispatcher's word for "the session ran and died" (`stack.v2.md` §, and
#               `SKILL.md`'s `session_lost` row re-queues the work to a *replacement*, which
#               starts its own watcher). A watcher on a `lost` key is delivering to nobody.
#   `deferred`  no session should exist and the item is never dispatched again.
#   `merged`    A member, but read the next sentence before relying on it. Nothing in this repo
#               writes it — `grep -rn "status=merged"` is empty — because `implement.md` records a
#               merge as `status=done --note "merged"`, so **the status to reason about after a
#               merge is `done`, not this.** It is a member anyway because `stack.v2.md` tells a
#               coordinator at :149 and :1453 that `merged` is terminal, so someone following the
#               documented vocabulary will eventually write it; membership costs nothing if they
#               never do, and the alternative is that watcher running the full ceiling.
#   `stopped`   NOT a member. `_common.md` has a stopped worker write the status and *wait*, and
#               what it waits for — a re-label, a human comment — reaches it only through this
#               watcher. Killing it strands the worker. It is bounded by the ceiling instead,
#               which every watcher gets regardless of status.
#   `done`      NOT a member, and it is the membership DEV-795 and this file disagree about.
#               See `watch_stop_reason`.
WATCH_DEAD = {"discarded", "failed", "lost", "merged", "skipped", "deferred", "elsewhere"}

# A review that another dispatcher has, or whose session is on another Mac (DEV-2003). In none of
# the sets above but WATCH_DEAD: there is no session of ours, and nobody has decided about it for
# good, because it is offered again once the other one has released it. See `Poller.freed`.
ELSEWHERE = "elsewhere"

# A PR state that means the review is over. `Watcher.pull_request` already computes and persists
# `pr_status`, so this is read from the cursor file rather than from GitHub.
PR_CLOSED = {"merged", "closed"}


def search_says_closed(pr: dict) -> bool:
    """Does this row from `REVIEWS_Q` *look* like a pull request whose review is over?

    **A pre-filter and never the answer.** The caller confirms every hit with a live
    `Poller.pr_state` before it drops anything, and the division of labour is the whole design:
    this decides which rows are worth one GitHub call, and that call decides.

    `is:open` in `github.review_query` cannot do this job. It is the instance's own config — an
    edited one need not carry the filter at all — and GitHub's search index lags a merge, so the
    search goes on matching a pull request that merged while the last tick was running. DEV-959's
    report is that window: a round opened on one real pull request after the author pushed, and
    the merge landed before anything was posted.

    **And `state` cannot do the job either, which is why it only narrows.** `PullRequestState` is
    non-null in GitHub's schema and is one of `OPEN`, `CLOSED`, `MERGED`, so the value is sound —
    but nothing establishes whether `search` resolves it from the live record or from the same
    snapshot that produced the row, and this file has a captured measurement pointing the other
    way about the adjacent field: `trust_empty` says "`issueCount` and `nodes` are computed from
    the same query against the same eventually-consistent index". Both staleness directions would
    be silent, and one of them is a live review request dropped. So a stale `OPEN` costs this
    filter nothing it was ever trusted for, and a stale `CLOSED` is overruled by the live read.

    A missing or unrecognised value narrows nothing, which costs one call it would have saved and
    no correctness at all.
    """
    state = pr.get("state")
    return isinstance(state, str) and state.lower() in PR_CLOSED

# Hours a `watch` process may run before it stops regardless of what the ledger says.
# `limits.watch_max_hours` overrides it; the code default covers every config.json written
# before this key existed, which is all of them.
WATCH_MAX_HOURS = 120.0

LINEAR_KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
PR_URL = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")
BODY_LIMIT = 1500
# The error log is bounded so a section failing every tick for a month cannot fill the disk.
# Trimmed by bytes rather than by a line count, because records vary by an order of magnitude with
# the length of the traceback, and a fixed line count spends most of the budget or none of it.
ERROR_LOG_MAX_BYTES = 256 * 1024


# --------------------------------------------------------------------------- basics

def load_config() -> dict:
    return json.loads((instance() / "config.json").read_text())


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_z() -> str:
    """For GitHub `since=` query params, where a literal '+' would decode as a space."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def write_json(path: Path, data, on_disk: bool = False) -> None:
    """Atomic: a crash mid-write leaves the old file, never half a file. `on_disk` also waits until
    the disk has it, for a fact that has to be there before the next step is taken."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as out:
        out.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        if on_disk:
            out.flush()
            os.fsync(out.fileno())
    os.replace(tmp, path)
    if on_disk:
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


# Every line this program says to its reader goes through `emit`, which makes counting calls the
# cheapest possible definition of "did anything happen this tick". `Poller.mark_quiet` compares it
# either side of a tick. A counter and not a flag so that nesting or a second reader cannot reset
# it halfway through.
_emitted = 0


def emit(event: str, **fields) -> None:
    global _emitted
    _emitted += 1
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def clip(text: str | None) -> str:
    text = (text or "").strip()
    return text if len(text) <= BODY_LIMIT else text[:BODY_LIMIT] + " …(truncated — read the full text at the url)"


def usable_secs(value) -> bool:
    """Whether `positive_secs` will take this value as the number of seconds it is given for.

    Separate from `positive_secs` so that `doctor` and the loops cannot disagree about what a
    usable value is. An earlier version had them disagree: `positive_secs` parsed a numeric
    string with `int()` and USED it, while `doctor` rejected any string and told the operator
    their value was being ignored. One of the two had to be wrong and the operator could not
    tell which, so there is now one predicate and both read it.

    `isinstance(True, int)` is True in Python, so `true` in a JSON config would otherwise be
    one second. Excluded by name rather than by hoping nobody writes it.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def positive_secs(value, fallback: int) -> int:
    """A seconds setting, or the code default when the config does not hold a usable one.

    Total by design, where most of this file would rather raise. Both callers sit inside a loop
    whose host restarts it — the poller under `Monitor`, a worker's watcher under a persistent
    one — so a value that threw would not fail once. It would fail, respawn, run a full tick and
    fail again with no sleep in between, which is the one shape that turns a typo in a config
    into a hot loop against GitHub. A string, a null, a zero and a negative all therefore read
    as "not set", and the code default is what a setting nobody has written means anyway.

    **`doctor` says so out loud, and never fails over it.** A value this rejects is a value the
    operator edited and never saw take effect, which is worth a line and is not worth stopping
    the Dispatcher for — nothing is misbehaving, and the setting it concerns was designed to be
    absent on every existing instance. See `intervals_check`.
    """
    return value if usable_secs(value) else fallback


def pr_key(repo: str, number: int) -> str:
    return f"gh-{repo.split('/')[-1]}-{number}"


def requested_key(key: str) -> str:
    """One pull request's key with the case taken off, for comparing keys ACROSS SOURCES.

    **The two review sources spell a repository differently, and only this comparison has to
    survive it.** GitHub's search hands back `nameWithOwner` as the repository is registered —
    `devergehq/Locus` — so `review_requests` keys that pull request `gh-Locus-86`. Review Desk
    stores `repo` lower-cased and `review_desk_repos` asks it in that form, so an item that
    carries no `ledger_id` is keyed `gh-locus-86` by `review_desk_item`'s own fallback. Those
    are the same request and the same pull request, and before this function the
    one-request-one-event guard compared them as strings and missed: both sources emitted, and
    two sessions could be dispatched for one review. Found by review of this branch, reproduced
    with `search_doc Acme/Portal` against the harness.

    **`pr_key` itself is deliberately NOT normalised**, and that is not timidity. It names a
    FILE — `runtime/ledger/gh-Locus-86.json` — and every live entry, every running watcher's
    cursor and every `D ledger` the principal types is already spelled the way GitHub spelled
    it. Lower-casing it would make the next tick read a claimed review as unclaimed and dispatch
    a second session onto a live branch, on upgrade, for exactly the instances this is meant to
    protect. So the key keeps its case and the comparison loses it.

    What is left uncovered, said plainly: `request_spoken_for`'s other two shapes read the
    LEDGER by key, so for a review carrying no `ledger_id` on a mixed-case repository they can
    still miss their entry. That is the same pre-existing asymmetry, it predates DEV-945, and
    the fix for it is a ledger re-keying with a migration — its own ticket, not this one.
    """
    # `str()` first, because the key can come straight off Review Desk's `work list` —
    # `item["ledger_id"]`, which `review_desk_item` type-checks neither there nor here. Before
    # this comparison existed a non-string was harmless (a dict miss and an f-string); now it
    # would be an `AttributeError` out of the per-repository loop, losing the whole Review Desk
    # pass for every remaining repository that tick. The same class of fragility `review_of`
    # exists for, found by review of this branch.
    return str(key).lower()


def marker(key: str, mode: str) -> str:
    return f"agent:{key}/{mode}"


# --------------------------------------------------------------------------- clients

def linear(cfg: dict, query: str, variables: dict | None = None) -> dict:
    env = cfg["linear"]["api_key_env"]
    token = os.environ.get(env)
    if not token:
        raise RuntimeError(f"{env} is not set in this shell (source ~/.config/linear-mcp/keys.env)")
    request = urllib.request.Request(
        "https://api.linear.app/graphql",
        data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={"Authorization": token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"linear HTTP {error.code}: {error.read().decode(errors='replace')[:300]}") from None
    if body.get("errors"):
        raise RuntimeError("linear: " + "; ".join(e.get("message", "?") for e in body["errors"]))
    return body["data"]


def gh(*args: str):
    result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {result.stderr.strip()[:300]}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def allele_state(cfg: dict) -> tuple[dict, set]:
    """Allele's sessions by id, and the ids it has archived. Raises when neither can be read.

    Allele is asked first, over its control socket, because where it saves its sessions has moved
    once already (DEV-1632): they went from one `state.json` to a file per workspace under
    `state/`, the old file stayed behind holding none, and this went on reading it. No sessions
    and no error, so `session_blocked` and `session_suspended` never fired.

    The files still matter for three things:

      * no socket, or an Allele too old to list its sessions: the files decide, as they always did.
      * the archived ids, which the socket does not list.
      * a workspace whose window is closed. Allele lists no session of it, though they are all
        still there and come back with the window. Nothing in it is running, so whatever status
        was saved, it is suspended. Read as gone, it would be reported lost and replaced.

    A workspace is taken as closed when Allele lists none of its sessions. In one it does list
    from, a session that is missing is really gone and only the file is behind.
    """
    listed = allele_listed(cfg)
    folders, archived, unread = [], set(), []
    old = Path(cfg["allele"]["state_file"]).expanduser()
    workspaces = sorted((old.parent / "state").glob("*.json"))
    for path in [old, *workspaces]:
        try:
            state = json.loads(path.read_text())
            sessions = {s["id"]: s for s in state["sessions"]}
            archived |= {s["id"] for s in state.get("archived_sessions") or []}
        except FileNotFoundError:
            if path == old and not workspaces:
                unread.append(f"{path}: not there")
            continue
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            unread.append(f"{path}: {type(exc).__name__}: {exc}")
            continue
        # Once there are workspace files the old one is a leftover, and what it holds is history.
        if path != old or not workspaces:
            folders.append((path, sessions))
    if listed is None:
        if unread:
            # One missing workspace is enough: its sessions would read as lost.
            raise RuntimeError("Allele's control socket did not list its sessions, and its saved "
                               "state could not be read: " + "; ".join(unread))
        return {sid: s for _, sessions in folders for sid, s in sessions.items()}, archived
    live = {}
    for path, sessions in folders:
        if path != old and not sessions.keys() & listed.keys():
            live.update({sid: {**s, "last_known_status": "Suspended"}
                         for sid, s in sessions.items()})
    return {**live, **listed}, archived


def allele_listed(cfg: dict) -> dict | None:
    """Every session Allele lists right now, in the shape its state files use. None if it cannot
    say: no socket, no answer, or an Allele that does not know the question."""
    try:
        answer = allele_ask(cfg, {"op": "sessions_list"})
        if answer.get("result") != "sessions":
            return None
        return {s["session_id"]: {
            "id": s["session_id"], "label": s.get("name"),
            # `awaiting_input` on the socket is `AwaitingInput` in the files.
            "last_known_status": "".join(w.capitalize() for w in s["state"].split("_")),
            "origin": {"kind": "dispatched" if s.get("dispatched") else "human"},
        } for s in answer["sessions"]}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def allele_ask(cfg: dict, request: dict, timeout: float = 2.0):
    """One question to Allele's control socket, and its answer. Raises OSError or ValueError."""
    import socket as _socket
    with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(str(allele_socket(cfg)))
        conn.sendall((json.dumps(request) + "\n").encode())
        return json.loads(conn.makefile("r").readline())


def allele_socket(cfg: dict) -> Path:
    """Allele's control socket: `allele.control_socket`, or `control.sock` beside the state file.

    Beside the state file by default because that is where Allele puts both, and it means an
    instance pointed at another Allele's state is pointed at that Allele's socket too.
    """
    allele = cfg.get("allele") or {}
    if allele.get("control_socket"):
        return Path(allele["control_socket"]).expanduser()
    return Path(allele.get("state_file") or "~/.allele/state.json").expanduser().parent / \
        "control.sock"


def allele_session_status(cfg: dict, session_id: str, timeout: float = 2.0) -> tuple[str, str]:
    """What Allele says of one session RIGHT NOW, asked over its control socket.

    **Not the state file, and that is the whole point** (DEV-1056): the file was caught wrong
    about whether a session was alive by 173 s and by about 13 minutes, and a replacement started
    over a live session puts two sessions on one review. So the one decision that starts a
    session over another — a fresh session the developer asked for — is made from Allele's own
    answer to `sessions_status`.

    Returns `(verdict, said)`, where verdict is:

      `gone`         suspended, done, or Allele has no session with that id.
      `there`        any other state: running, awaiting_input, response_ready, idle. `said` is it.
      `unknown`      Allele answered, with something this cannot read. Decide nothing (DEV-1056).
      `unreachable`  no socket, refused, or no answer in `timeout`. Decide nothing; ask again.

    Allele answers an unknown id with `bad_request` and "no session with id …" today, and a
    `session_not_found` code is to come; both read as gone.
    """
    try:
        answer = allele_ask(cfg, {"op": "sessions_status", "session_id": session_id}, timeout)
    except (OSError, ValueError) as exc:
        return "unreachable", f"Allele's socket at {allele_socket(cfg)} did not answer: {exc}"
    if answer.get("result") == "status":
        state = str((answer.get("session") or {}).get("state") or "unknown")
        return ("gone" if state in ("suspended", "done") else "there"), state
    code, message = answer.get("code") or "", answer.get("message") or ""
    if code == "session_not_found" or (code == "bad_request"
                                       and message.startswith("no session with id")):
        return "gone", "no such session"
    return "unknown", f"Allele answered {code}: {message}"


# ----------------------------------------------------------------------------- session groups

# Which named allele group each mode's sessions land in. On 12 October 2026 one live project
# held 56 sessions in one flat list, and finding the review of a given pull request meant
# reading every name; `group` on `allele_sessions_create` (allele's DEV-853) puts a session
# under a named section of its project instead.
#
# **There are two groups, and which one a session lands in is decided by what raised it.**
# Everything raised by a Linear Agent label -- implement, investigate, decompose, decide -- is an
# autonomous run and shares `agent`. Everything raised by a GitHub review request lands in
# `review`. One group per mode, and nothing else decides it: not the ticket, not its Linear
# project, not its labels.
#
# `agent` is named for what the sessions ARE, not where they came from. The principal also opens
# sessions by hand in these same projects, and the group is the line between "something I
# started" and "something that spun itself up to work my tickets" -- which is the question asked
# of a sidebar far more often than which pass a given ticket is on. It was `linear` until
# 13 October 2026 and that name answered neither question: it read as the Linear integration, and
# it left an agent run and a hand-started session indistinguishable once both were open.
#
# `review` stays separate rather than folding into `agent` because a review is the thing most
# often hunted for by name, and it is the one kind of work whose trigger is a human asking.
#
# Defaulted here rather than only in `config.example.json`, like every other setting in this
# file, so an instance whose config has never heard of `allele.groups` gets these with no edit.
GROUP_DEFAULTS = {"implement": "agent", "investigate": "agent", "decompose": "agent",
                  "decide": "agent", "review": "review"}

# allele refuses a longer one with an error, so a value over this never reaches a create: the
# dispatch site reads it as ungrouped and `doctor` crosses it. Passing it through would fail
# every create for that mode, and a create that fails after the claim is the one state
# `SKILL.md` says must never be left behind.
MAX_GROUP_LEN = 40


def groups_cfg(cfg: dict) -> dict:
    """The `allele.groups` block with every mode defaulted.

    **`None` is a VALUE here, not an absence**, which is where this differs from `review_cfg`
    and `review_desk_cfg` and why it does not share their one-liner. `"implement": null` is how
    an operator says "dispatch this mode ungrouped", and filtering nulls out the way those two
    do would hand that mode `agent` and quietly ignore the edit.
    """
    block = dict(GROUP_DEFAULTS)
    block.update((cfg.get("allele") or {}).get("groups") or {})
    return block


def group_for(cfg: dict, mode: str) -> str | None:
    """The group a `mode` session is dispatched into, or `None` for ungrouped.

    Trimmed, because allele trims before it matches and a value with a stray space would
    otherwise read as a second group in `doctor`'s line while landing in the first.

    Anything that is not a usable string — a number, a list, a value past `MAX_GROUP_LEN` — is
    read as ungrouped, which is the non-blocking direction, and crossed by `doctor`. That split
    is this file's existing doctrine for a setting somebody can mistype: read it in a way that
    cannot stop a dispatch, and fail in the one command whose job is to fail.
    """
    value = groups_cfg(cfg).get(mode)
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > MAX_GROUP_LEN:
        return None
    return value


def group_problems(cfg: dict) -> list[str]:
    """Every `allele.groups` value that cannot be dispatched as written. For `doctor`.

    Reads the raw block rather than `groups_cfg`, because a default is never a problem and a
    mode nobody has configured must not be reported as one.
    """
    said = []
    for mode, value in sorted(((cfg.get("allele") or {}).get("groups") or {}).items()):
        if value is None:
            continue
        if not isinstance(value, str):
            said.append(f"allele.groups.{mode} is {value!r}, not a string — it is being read as "
                        f"ungrouped; use null to mean that on purpose")
        elif len(value.strip()) > MAX_GROUP_LEN:
            said.append(f"allele.groups.{mode} is {len(value.strip())} characters, and allele "
                        f"refuses anything over {MAX_GROUP_LEN} — it is being read as ungrouped")
    return said


# ------------------------------------------------------------------------------- review mode

# How a review worker works, independently of Review Desk. `blind_options_pass` is the step that
# dispatches one session given the numbered problems and an export of the base commit and nothing
# else, before the diff is read in depth — `workers/review.md` step 3, taught in `review-craft`'s
# `understand.md`.
#
# **Deliberately not under `review_desk`.** The pass runs with Review Desk missing, off or broken,
# and burying its switch under an optional integration's block would make it unreachable on the
# instances most likely to want it. Defaulted here, like every other setting in this file, so an
# instance whose config has never heard of the block behaves as though it said `true`.
#
# There is no size threshold and there is not going to be one: a ten-line change can have
# catastrophic consequences, which is the whole argument for reading the problem before the diff.
REVIEW_DEFAULTS = {"blind_options_pass": True}


def skip_drafts(cfg: dict) -> bool:
    """Does this instance treat a DRAFT pull request as not-work? (`github.skip_drafts`)

    **One reader, because DEV-962 gave the key a second half and the two defaulted
    differently.** `review_requests` has always read it as `g.get("skip_drafts")` — absent means
    falsy means a draft row is kept, offered and dispatched — and the watcher's new draft stop
    was written as `.get("skip_drafts", True)`. On any `config.json` that predates the key those
    two are opposites: the poller dispatches a review worker onto a draft and the worker's own
    watcher stops on its first tick, so the review is never done and the record is never taken
    out of play. The comment in `watch_stop_reason` asserted they could not disagree; this is
    what makes that true rather than claimed.

    **Absent is False, which is the poller's long-standing reading and not the new one.**
    `config.example.json` ships `true` and `init` writes it, so the only instances that reach
    the default are hand-written or older than the key — and changing what THEY do is a
    behaviour change this ticket was not asked for. The shipped default is in the config file,
    where an operator can see it, rather than in code where it would silently override them.
    """
    return bool((cfg.get("github") or {}).get("skip_drafts"))


REPO_SLUG = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9._-]+")


def self_review_settings(cfg: dict) -> tuple[str, list[str], list[str]]:
    """`(login, repositories, problems)` for `github.self_review_repos` (DEV-2106).

    The one reader of the setting. An absent or empty one is no repositories and no problems,
    which is every instance that never asked for this. Anything unusable is a problem that
    `doctor` crosses and the poller says, never a wider search: an empty login would drop the
    `author:` filter, and a slug is written into the search query as it stands.
    """
    g = cfg.get("github") or {}
    raw = g.get("self_review_repos")
    if raw is None or raw == []:
        return "", [], []
    if not isinstance(raw, list):
        return "", [], [f"github.self_review_repos is {raw!r}, which is not a list of OWNER/REPO"]
    login = str(g.get("login") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", login) or login == "your-github-login":
        return "", [], ["github.login is not set, so self_review_repos has no author to look for"]
    repos, problems = [], []
    for slug in raw:
        if isinstance(slug, str) and REPO_SLUG.fullmatch(slug.strip()):
            repos.append(slug.strip())
        else:
            problems.append(f"github.self_review_repos has {slug!r}, which is not OWNER/REPO")
    return login, repos, problems


def is_self_review(cfg: dict, repo: str, author: str | None) -> bool:
    """Did the principal write this pull request, in a repository they listed?"""
    login, repos, _ = self_review_settings(cfg)
    return bool(login) and str(author or "").lower() == login.lower() \
        and str(repo or "").lower() in {r.lower() for r in repos}


def self_standing(row: dict) -> dict | None:
    """When the principal's own pull request was marked ready, and their reviews of it since.

    `ready` is the newest ready-for-review event, else the creation date: a pull request opened
    ready has no event. `since` holds the ids of the reviews with a body submitted at or after it,
    oldest first, and `before` those from earlier. A reply in a thread is also a review to GitHub,
    with no body, so it is not counted. None when the answer cannot be read, which is neither
    "ready" nor "reviewed".
    """
    try:
        events = [e["createdAt"] for e in row["timelineItems"]["nodes"] if e]
        ready = int(max(parse_iso(at) for at in events or [row["createdAt"]]))
        posted = [r for r in row["reviews"]["nodes"]
                  if r and r.get("submittedAt") and (r.get("body") or "").strip()]
        posted.sort(key=lambda r: parse_iso(r["submittedAt"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return {"ready": ready,
            "since": [str(r.get("databaseId")) for r in posted
                      if parse_iso(r["submittedAt"]) >= ready],
            "before": [str(r.get("databaseId")) for r in posted
                       if parse_iso(r["submittedAt"]) < ready],
            "state": str(posted[-1].get("state") or "").lower() if posted else ""}


def review_cfg(cfg: dict) -> dict:
    """The `review` block with every key defaulted. `None` is treated as absent, as elsewhere."""
    block = dict(REVIEW_DEFAULTS)
    block.update({k: v for k, v in (cfg.get("review") or {}).items() if v is not None})
    return block


# --------------------------------------------------------------------------- review desk

# Review Desk (devergehq/review-desk) keeps the record of a review: the brief, the options, the
# findings and the draft. It is optional, and the three rules its own brief states govern every
# line below: one way in (the command line), one direction of dependency (Locus calls it; it
# never calls Locus), and **absent is silent, broken is loud**.
#
# Nothing here may block. A review must be preparable with Review Desk missing, too old,
# refusing or hanging, and the fallback is always the behaviour this file had before it existed.
REVIEW_DESK_DEFAULTS = {"mode": "auto", "command": "review-desk",
                        "url": "http://127.0.0.1:7777", "brief_gate": "never"}

REVIEW_DESK_MODES = ("auto", "on", "off")
REVIEW_DESK_GATES = ("never", "always")

# The five kinds `work list` answers with, spelled as Review Desk 0.1.0 names them in
# `crates/store/src/model.rs`. A kind from a NEWER Review Desk is still ignored rather than
# guessed at — this file would have no idea what an agent is supposed to do about it, and
# inventing a dispatch for a kind it has never heard of is worse than leaving it listed — but it
# is no longer ignored *silently*: see `Poller.unknown_kind`.
#
# `nits_to_ticket` is the one this file was missing. The developer asks, on the draft page, for
# the findings they held back to be filed as one ticket; Review Desk files nothing and reports
# the request here. Four names meant that request reached no session and said nothing about
# itself, which is DEV-934.
# `fresh_session_requested` (DEV-1142) is the sixth, handled by `Poller.fresh_session`, which
# asks Allele's socket rather than the state file before it starts anything.
REVIEW_DESK_KINDS = ("review_requested", "brief_settled", "draft_sent_back", "draft_approved",
                     "fresh_session_requested",
                     "nits_to_ticket")

# Kinds this file has read and deliberately does nothing with. **Empty, and load-bearing empty.**
# It is the difference between "this one was considered and is not ours" and "nobody here has
# heard of this", which is the only distinction `unknown_kind` can act on: a kind named here is
# silent, and every other unhandled kind is loud. `nits_to_ticket` was in neither list for five
# weeks, and nothing in a running dispatcher could say so.
REVIEW_DESK_IGNORED_KINDS: tuple[str, ...] = ()

# The four a WATCHER relays to the session already working the review. `review_requested` is
# deliberately absent: a session reading its own review does not need telling to start. So is
# `fresh_session_requested`: it asks for a session to replace the one that is gone, and a
# session with a watcher running is not gone.
REVIEW_DESK_WATCH_KINDS = ("brief_settled", "draft_sent_back", "draft_approved",
                           "nits_to_ticket")

# How long a Review Desk call may take before it is called broken. Generous against a cold
# SQLite file on a laptop, and short enough that a hung binary cannot stall a poll tick.
REVIEW_DESK_TIMEOUT = 30

# The prefix `review_desk_detail` puts on clap's own refusal, which is how an OLDER Review Desk
# says it has never heard of a flag. `main.rs` in the Review Desk checkout remaps clap's usage
# exit to 1 and gives the document the code `usage`, so a refusal reading like this one is the
# only refusal in this file that means "too old for that argument" rather than "no".
#
# Read off the detail string rather than the document because `review_desk_run` hands back a
# detail and not a payload on a non-zero exit, and `review_desk_detail` below composes that
# detail as `f"{code}: {message}"`. Measured against a binary built from review-desk 0e0bf1b:
# `{"error":{"code":"usage","message":"error: unexpected argument '--ledger' found ..."}}`.
REVIEW_DESK_USAGE_REFUSAL = "usage:"

# The same fact read a second way, for the case the prefix above cannot cover. The prefix holds
# when Review Desk answers `--json` with its own error document — measured at 82c0a09 for both
# an unexpected argument and an unrecognised SUBCOMMAND, both on stdout with `code: usage` — but
# a wrapper script, or a build whose `--json` handling predates that document, can let clap's
# own text out instead, and then the detail is the raw line rather than `usage: …`. Both of
# clap's shapes are named here because mistaking either for an ordinary refusal is the
# difference between "this build cannot do that" and "that request was refused", and this file
# acts very differently on the two.
REVIEW_DESK_UNKNOWN_TEXT = ("unrecognized subcommand", "unexpected argument",
                            "unrecognised subcommand")


def review_desk_unknown(detail: str) -> bool:
    """Is this refusal Review Desk saying it has never heard of what it was asked?"""
    lowered = (detail or "").lower()
    return (lowered.startswith(REVIEW_DESK_USAGE_REFUSAL)
            or any(shape in lowered for shape in REVIEW_DESK_UNKNOWN_TEXT))

# And the one refusal that means "there is no such review". `review_desk_run`'s own docstring
# says an unknown review id is the only refusal this file asks for on purpose, so every OTHER
# refusal — a locked database, a validation this file has not met — must not be read as a
# record that has been deleted. Read off review-desk's `error.code` for a missing row, the same
# code its `work list --review` refuses an unknown id with.
REVIEW_DESK_MISSING_REFUSAL = "not_found:"


def review_desk_missing(detail: str) -> bool:
    """Is this refusal Review Desk saying it holds no such review?

    **One predicate, three callers, and it became a function when the third arrived.** The test
    was written inline in `read_request`, where it decides whether to FORGET a record; DEV-962's
    `review out-of-play` and `review in-play` ask the same question to decide whether to say
    anything at all. Three copies of a `startswith` would be three chances to disagree about
    which refusal means "gone" — and that disagreement is expensive in one direction: every
    other refusal read as "gone" sends the next tick back to `review open`, which WRITES, on a
    record somebody may have deliberately taken out of play.
    """
    return (detail or "").startswith(REVIEW_DESK_MISSING_REFUSAL)

# The flag whose presence on `review open --help` says this build carries DEV-962's contract:
# a round's head moves while the round is UNPOSTED whoever calls, `review open --json` answers
# with an `action`, and `review out-of-play` / `review in-play` exist.
#
# **A forward probe, and it has to be forward.** Every other degradation in this file is learned
# from the answer to the call it was going to make anyway — a refused `--ledger`, a `review find`
# that does not exist. This one cannot be, and the asymmetry is the whole reason the probe is
# here: on a build without the contract, `review open` on the new head of a STARTED round opens
# round N+1, and `action` is absent from the answer that reports it. Reading the answer would
# learn the fact one spent round too late, which is precisely DEV-962's own harm arriving through
# DEV-962's fix. So the question is asked before the write, with a command that cannot write.
#
# **`--diff-unchanged` stands for all three**, on the same argument this file already makes about
# `--ledger` and the move landing together in review-desk 0e0bf1b: they are one change. Measured
# 13 October 2026 against the installed review-desk 0.1.0, which has `--session` (review-desk
# #44) and has NOT got this flag — so the two facts are independently observable and the legacy
# path is testable against a real binary rather than only against a stand-in.
#
# `review open --help` and not `--version`: a version string is a number this file would have to
# interpret, and a build from a branch has none that means anything. clap prints the flag or it
# does not, which is the fact itself rather than a proxy for it.
REVIEW_DESK_DIFF_FLAG = "--diff-unchanged"

# DEV-1368. **The flag that says this build takes the answer contract**, asked of
# `message reply --help` for the reason the paragraph above gives for `review open --help`: the
# help prints the flag or it does not, and the version string is 0.1.0 on every build. Review
# Desk added it in DEV-1332 (#102, 4ec728f); a build without it takes `--body` alone.
REVIEW_DESK_ANSWER_FLAG = "--answer"

# **Where the contract is read, rather than a copy of it.** Review Desk keeps the *fields* and
# *suggests* tables in one file and nothing prints them, so the watcher hands the session a
# pointer and the command that reads it. It names the DEFAULT BRANCH, not the installed build,
# because the installed build cannot say which commit it is (see above). That skew is covered:
# the installed binary is the only validator, so a field the file has and the binary lacks is
# refused with `not_the_contract` naming the rule, and the session fixes the object and resends.
# A copy embedded here would drift with nothing to catch it, since CI has no Review Desk
# checkout to compare against.
REVIEW_DESK_CONTRACT = {
    "doc": "https://github.com/devergehq/review-desk/blob/master/docs/answer-contract.md",
    "read": "gh api repos/devergehq/review-desk/contents/docs/answer-contract.md "
            "-H 'Accept: application/vnd.github.raw'",
    "sections": ["The fields", "What it may suggest, and only these"],
}

# What `review open --json` answers in `action`, and what each one asks of the poller:
#
#   created        no round yet, or the newest round has POSTED. A worker is dispatched for it.
#   head_moved     the newest round has not posted. Its head moved; `head_moved_from` names the
#                  commit before. The session already on it is WOKEN, and nobody is dispatched.
#   unchanged      the same head the review already had. Nothing.
#   diff_unchanged this call passed `--diff-unchanged`. Nothing, and no head moved.
#
# **An `action` not in this tuple is read as a build this file cannot use**, loud and once,
# falling back to today's behaviour — not guessed at. `review_desk_work` takes the same line
# about a work KIND it has never heard of, and the argument is the same one: a dispatch invented
# for a word nobody here has read is worse than a dispatch not made.
REVIEW_DESK_ACTIONS = ("created", "head_moved", "unchanged", "diff_unchanged")

# The two reasons a pull request is out of play, as `review out-of-play --reason` names them.
# Merged and closed are deliberately NOT here: they are DEV-957's harvest-driven finished state
# and are not reversible, where both of these are — a draft goes ready again and a withdrawn
# request is made again, and the review returns on the round it was on.
OUT_OF_PLAY_REASONS = ("draft", "withdrawn")

# How a pull request's own file list is walked, and where the walk gives up.
#
# **100 a page and at most 30 pages is GitHub's own cap written down**: the pull-request files
# endpoint serves at most 3000 files however it is paged, and past that it simply stops — with
# no field in the answer saying so. A walk that reached the last allowed page and found it FULL
# has therefore learned that it cannot see the whole diff, and the only honest answer is to
# fingerprint nothing. `--diff-unchanged` asserted over two thirds of a diff is the one failure
# this whole mechanism must not have.
#
# `--paginate` is deliberately not used. It would merge the pages for us, and in doing so would
# take away the one thing the cap makes us read: how many pages there were.
DIFF_PAGE = 100
DIFF_MAX_PAGES = 30

# `harvest` gets its own, and the reason is that it is the one Review Desk command that is not a
# local read: it asks GitHub for every open pull request a posted review is waiting on, so its
# duration is a function of the network and of how many reviews a repository has, where every
# other call here is a SQLite query. Sized against the budget it has to fit inside rather than
# against a measurement nobody has: ONE harvest runs per poll tick (see `Poller.harvest`), so the
# worst case a tick can absorb is this number, and 120s sits inside the shipped
# `poll_interval_secs` of 300 with room for the rest of the tick.
#
# A harvest killed at the timeout is reported broken and retried on the next interval, and that
# is safe rather than merely tolerable: Review Desk's own README has it recording nothing twice,
# so a half-finished harvest is a harvest that recorded less, never one that recorded wrongly.
HARVEST_TIMEOUT = 120

# How often one repository is harvested, when `limits.harvest_interval_secs` does not say.
# A harvest records what became of findings on a review that is already posted — a reply, a
# resolved thread, a line changed since — so nothing is waiting on it the way a session waits on
# a sign-off. Fifteen minutes is `reemit_after_secs`, which is the cadence everything else in
# this file that is "soon enough" already uses.
HARVEST_INTERVAL_SECS = 900

# How often a review session's watcher reads Review Desk while its review's draft is waiting on
# the developer, when `limits.draft_watch_interval_secs` does not say. The first sign-off posted
# for real waited 4m28s behind a 300s `watch_interval_secs`; twenty seconds is short enough that
# the wait reads as the click taking effect, and long enough that the two local reads it costs
# are nothing. It is never read as LONGER than `watch_interval_secs` — see `watch_interval`.
DRAFT_WATCH_INTERVAL_SECS = 20

# The draft status that means the developer, and nobody else, is what the review is waiting for.
# Review Desk stores five — `drafting`, `ready`, `approved`, `sent_back`, `posted`
# (`crates/store/src/migrations.rs`) — and only this one is a draft the session has finished and
# handed over. `drafting` is the session still writing; the other three are all answered.
DRAFT_WAITING = "ready"


def review_desk_cfg(cfg: dict) -> dict:
    """The `review_desk` block with every key defaulted.

    **An instance whose config.json has never heard of Review Desk needs no edit.** The defaults
    live here rather than in `config.example.json` alone, so a missing block is exactly `auto`
    and an existing instance picks this version up by upgrading the plugin and nothing else.
    `init` writes the block as well, so it is there to edit, but it is never required.

    An unknown `mode` is left verbatim and read as `auto` at every decision site, which is the
    silent and non-blocking direction — a typo must not stop reviews. `doctor` is where it is
    named, because `doctor` is the command whose job is to fail.
    """
    block = dict(REVIEW_DESK_DEFAULTS)
    block.update({k: v for k, v in (cfg.get("review_desk") or {}).items() if v is not None})
    return block


def harvest_interval(cfg: dict) -> int:
    """`limits.harvest_interval_secs`, defaulted here so no existing instance needs an edit."""
    return positive_secs((cfg.get("limits") or {}).get("harvest_interval_secs"),
                         HARVEST_INTERVAL_SECS)


def review_desk_off(rd: dict) -> bool:
    return rd.get("mode") == "off"


def review_desk_loud_when_absent(rd: dict) -> bool:
    """Only `on` is loud about an absent Review Desk. Every mode is loud about a broken one."""
    return rd.get("mode") == "on"


def review_desk_link(rd: dict, review_id, draft: bool = False) -> str | None:
    """The dashboard address of one review, or of its draft — the two pages a developer acts on.

    Taken from `web/app/pages` in the Review Desk checkout: `/reviews/<id>` is where a brief is
    confirmed and `/reviews/<id>/draft` is where a draft is approved. `url` is for putting in a
    message and for `doctor`'s reachability line; **nothing in this file drives the dashboard's
    API**, and a session that tried would be reaching for the one surface only the developer may
    use.
    """
    base = (rd.get("url") or "").rstrip("/")
    if not base or review_id is None:
        return None
    return f"{base}/reviews/{review_id}/draft" if draft else f"{base}/reviews/{review_id}"


def review_desk_detail(text: str) -> str:
    """The `message` out of a `--json` refusal, so a loud line says something a person can use."""
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, str):
        # Millryte itself, on a Mac that is joined to another: it could not pass the call on.
        return error
    error = error if isinstance(error, dict) else {}
    code, message = error.get("code"), error.get("message")
    return f"{code}: {message}" if code and message else (message or "")


def answer_contract(rd: dict) -> tuple[str | None, str]:
    """How the installed Review Desk takes a reply: `("answer", "")`, `("body", "")`, or
    `(None, detail)` when it could not say. (DEV-1368)

    A READ: `--help` writes nothing, and is handed over with `json_out=False` exactly as
    `review open --help` is in `open_contract_held`. **Three answers, not two, and the third
    is the point.** A help that answers and lacks the flag is a build from before DEV-1332, and
    `body` is right for it for good. A probe that times out or exits 2 says nothing about the
    build, and reading it as `body` would fix one question's reply as prose permanently, because
    the question is delivered once. So `None` holds the question back for the next tick instead.
    Found in this branch's self-review.
    """
    state, text, detail = review_desk_run(rd, "message", "reply", "--help", json_out=False)
    if state != "ok" or not isinstance(text, str):
        return None, detail or f"{state} with no detail"
    return ("answer" if REVIEW_DESK_ANSWER_FLAG in text else "body"), ""


def answer_about(raw) -> tuple[str | None, dict | None]:
    """A message's place on the page, as `(tab, about)` with `about` in the answer contract's form.

    `message list` answers `about` as `{"tab": …, "finding": n | null}` (review-desk
    `crates/store/src/answer.rs`, `About`); an answer writes it as exactly one of
    `{"step": tab}`, `{"finding": "F9"}` or `{"reply": "F3"}` (`AnswerAbout`). Converted here so
    the session copies one value into its answer rather than translating it, and a finding is
    only ever on `findings` or `replies` — Review Desk refuses one anywhere else, so anything
    else is read as the tab alone.

    `(None, None)` for a build from before its migration 26, whose messages carry no `about`,
    and for anything not shaped like one: the answer's `about` is optional, so nothing is lost.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("tab"), str):
        return None, None
    tab, finding = raw["tab"], raw.get("finding")
    if isinstance(finding, int) and not isinstance(finding, bool) and finding >= 1:
        if tab == "findings":
            return tab, {"finding": f"F{finding}"}
        if tab == "replies":
            return tab, {"reply": f"F{finding}"}
    return tab, {"step": tab}


def review_desk_run(rd: dict, *args: str, json_out: bool = True,
                    timeout: int = REVIEW_DESK_TIMEOUT) -> tuple[str, object, str]:
    """Run one Review Desk command. Never raises, and never blocks a review.

    Returns `(state, payload, detail)`, where state is one of:

      `ok`       exit 0. `payload` is the parsed document, or the stripped text when
                 `json_out` is False (`--version` is not JSON, and says so in Review Desk's own
                 README).
      `refused`  exit 1 — understood and refused. An unknown review id is the only refusal this
                 file asks for on purpose.
      `broken`   exit 2, a timeout, an unreadable answer, or any other exit code. Review Desk's
                 README pins 2 to "could not run" and remaps clap's own usage exit to 1, which
                 is what makes this tri-state readable without parsing prose.
      `absent`   the command does not resolve on this machine.

    `subprocess.run` on an argv LIST, never a shell: `command` is a config value, and a config
    value reaching a shell is an injection with a straight face.
    """
    argv = [rd.get("command") or REVIEW_DESK_DEFAULTS["command"], *args]
    said = " ".join(args[:2]) or argv[0]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (FileNotFoundError, NotADirectoryError):
        return "absent", None, f"{argv[0]} is not on PATH"
    except subprocess.TimeoutExpired:
        return "broken", None, f"{argv[0]} {said} did not answer in {timeout}s"
    except OSError as exc:
        # Installed and unusable — not executable, wrong architecture. A broken install, which is
        # loud in every mode, and emphatically not the silent `absent`.
        return "broken", None, f"{argv[0]} could not be run: {exc}"
    text = (done.stdout or "").strip()
    fallback = (done.stderr or "").strip() or text
    if done.returncode == 0:
        if not json_out:
            return "ok", text, ""
        try:
            return "ok", json.loads(text) if text else None, ""
        except json.JSONDecodeError:
            return "broken", None, (f"{argv[0]} {said} exited 0 with output that is not JSON — "
                                    f"too old to use: {text[:160]}")
    state = "refused" if done.returncode == 1 else "broken"
    return state, None, (review_desk_detail(text) or fallback[:200]
                         or f"{argv[0]} {said} exited {done.returncode}")


def canonical_repo(repo: str) -> str:
    """A repository as Review Desk stores it: trimmed and lower-cased.

    **`review find` does not normalise its `--repo` and every other call here does, which is
    how the look before the first write came to be dead on half the instances that have one.**
    Measured against review-desk 82c0a09 (repository renamed; the fold is the real one):
    `review open --repo Acme-Corp/acme-portal` stores `acme-corp/acme-portal`,
    `work list --repo Acme-Corp/acme-portal` finds it, and
    `review find --repo Acme-Corp/acme-portal` answers `reviews: []` — echoing the query back,
    so the mismatch is invisible in the answer. GitHub hands this file `nameWithOwner` as the
    repository is registered, and that spelling was the live instance's own slug, so the look
    answered "no review here" for every request on it and the blind write it exists to prevent
    happened anyway.

    **The mixed case in the stand-in is load-bearing, so do not "normalise" it to the
    `acme/portal` used elsewhere in the tests.** A lower-case single-segment name folds to
    itself, which would leave this docstring measuring nothing, and `pr_key` would derive
    `gh-portal-…` instead of the multi-hyphen key shape `reap`'s tests turn on.

    `review_desk_repos` has said this for its own callers since DEV-865 — "`DevergeHQ/Locus`
    from a config would answer with an empty list and read as nothing waiting" — and the lesson
    is the same one: send the canonical form, never the spelling you were handed.

    **`review find` normalises its own `--repo` from review-desk 4c05319, and this stays.** The
    measurement above was taken at 82c0a09 and is still true of it; a dispatcher ships to
    whatever build is installed, so what was load-bearing against one build is belt and braces
    against the next, and the canonical form is the right thing to send either way.
    """
    return (repo or "").strip().lower()


def same_commit(a, b) -> bool:
    """Are these the same commit, however the two sides spell it?

    **The two sides are not always the same side.** GitHub answers `headRefOid` as the object is
    named; Review Desk normalises what it stores — `normalise::head_sha` trims and lower-cases —
    and the poller's record can hold either, because it is seeded by a look at Review Desk
    before the first write and by GitHub's own value after one. Comparing them as strings made
    any case difference read as "the commit moved", on every tick, for ever: one `review open`
    WRITE per tick, which is the `last_activity_at` churn the once-per-commit rule exists to
    prevent. Normalising the comparison holds the rule whichever spelling the record happens to
    carry, which a rule about what to STORE could not.
    """
    return (a or "").strip().lower() == (b or "").strip().lower()


def review_id(value) -> int | None:
    """A Review Desk review id as an int, from wherever it came from, or None.

    **Two sources spell it differently and both are legitimate.** Review Desk answers `id` as a
    number; the LEDGER carries `review_desk_id` as whatever `D ledger put review_desk_id=7` was
    given, which is the string `"7"`. `Watcher.review_desk` already copes by calling `str()` on
    it, and this is the same coping in the other direction. `bool` is excluded first because it
    is an `int` in Python and `True` is not review 1.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def round_started(held: dict, entry: dict) -> bool:
    """Has anybody begun anything on the round this record describes?

    **`started` is wider than "a session is linked", and that gap is the whole of DEV-954.**
    Review Desk refuses to move a round that holds a brief, a finding, a draft, a layer past
    `pending` or round commits; a session linking itself is only one of those five. So in the
    window where a worker has written a brief and not yet run `review link --session`, a push
    read through `session_id` alone looks like an unstarted round — and on a build that opens
    round N+1 for a started one, the poller spends that round. `review find`'s row now carries
    the store's own judgement, and this is where it is preferred to the guess.

    The ledger's own claim is the fallback and nothing more. It is `linked`'s two sources — a
    session on the review and a session on this instance's ledger entry — and it is what this
    file read before the field existed. A row that offers `started` overrules it in BOTH
    directions, including the surprising one: a `started: false` row with a `session_id` on this
    poller's ledger entry is a session CLAIMED and not yet begun, and the store is the better
    witness to that than a claim written before the session existed.
    """
    value = held.get("started")
    if isinstance(value, bool):
        return value
    # **The fallback, computed HERE and in no other place.** It was a `linked` local in
    # `record_request` and an inline copy of the same expression in `review_requests`, which is
    # one question asked twice — and the negative control that reverses it could only reach one
    # of them, so half the behaviour was unguarded. Found by a control that measured a wake where
    # it had asked for an offer.
    return bool(entry.get("session_id")) or bool(held.get("session"))


def review_of(payload) -> dict | None:
    """The `review` object out of a Review Desk document, or None if there is not one.

    **The `isinstance` is the point of the function.** `review_desk_run` hands back anything that
    PARSES, so a document that is a top-level array or a string — an older build, a wrapper
    script, a shell that printed something before the JSON — would make `payload.get` an
    `AttributeError` in the middle of a poll tick. On this path that would throw out of
    `review_requests` and emit no review request at all that tick, every tick: the opposite of
    what every other answer from a strange build does here, which is to be called broken, said
    once, and dispatched around. `review_desk_work` type-checks its own array for the same
    reason and `cannot_be_told` names the failure in as many words.
    """
    if not isinstance(payload, dict):
        return None
    review = payload.get("review")
    return review if isinstance(review, dict) else None


def find_rounds(rd: dict, repo: str, number: int) -> tuple[str, object, str]:
    """`review find`: every round of a pull request, newest first. A read."""
    return review_desk_run(rd, "review", "find", "--repo", canonical_repo(repo),
                           "--pr", str(number), "--json")


def review_desk_work(rd: dict, *narrow: str) -> tuple[str, list, str]:
    """`work list`, which is the found test and the answer in the same call.

    **There is no cached "is Review Desk installed" flag anywhere in this file, and that is the
    design rather than an omission.** The required behaviour is that found-ness survives neither
    a broken install being fixed nor a working one breaking, and a cache with a time-to-live
    fails in both directions for as long as the window lasts. The cheap way to get that is not a
    shorter window: it is to make the probe BE the call the caller was going to make anyway. The
    poller lists work per repository, the watcher lists its own review, and each of those calls
    answers "is it there" on the way past, at no extra cost and with no staleness at all. What
    this file does remember is only whether the loud line has been said lately, which is a fact
    about the Dispatcher's inbox rather than about the install.

    A `refused` without `--review` is read as **broken**, which is the "too old to use" case the
    ticket asks for. Review Desk remaps a usage error to 1, so an older binary with no
    `work list` subcommand refuses exactly here — and there is nothing for it to legitimately
    refuse when no review id was given. With `--review`, exit 1 means that review is gone, which
    is a real condition and is handed back as `refused` for the caller to report.
    """
    state, payload, detail = review_desk_run(rd, "work", "list", "--json", *narrow)
    if state == "refused" and "--review" not in narrow:
        return "broken", [], (detail or "`work list` was refused with no --review to refuse — "
                                        "this Review Desk is too old to use")
    if state != "ok":
        return state, [], detail
    items = (payload or {}).get("work")
    if not isinstance(items, list):
        return "broken", [], ("`work list --json` answered without a `work` array — "
                              "this Review Desk is too old to use")
    return "ok", items, ""


def review_desk_repos(cfg: dict, ledger: dict) -> list[str]:
    """The repositories this instance serves, spelled the way Review Desk stores them.

    `allele.repo_project_map` is the config's own statement of which repositories this dispatcher
    serves, and it is the first source. The template's `OWNER/REPO` placeholder is dropped: an
    instance that never edited it serves no repository, and asking Review Desk about a literal
    `OWNER/REPO` is a call that could only ever answer with an empty list.

    Every repository named on a ledger entry is added as well, so a dispatcher that has reviewed
    a repository keeps hearing about it whether or not the map was ever filled in — which
    matters most for the case this whole section exists for, a review whose session is gone.
    The cost is bounded by the number of DISTINCT repositories a person reviews, not by the
    number of entries, so it is two or three calls a tick rather than one per ledger file.

    Lowercased, because Review Desk stores `repo` canonical — trimmed and lowercased, as its
    README says — and matches `--repo` against the stored form. `DevergeHQ/Locus` from a config
    would answer with an empty list and read as nothing waiting.
    """
    repos = {r.strip().lower() for r in (cfg.get("allele") or {}).get("repo_project_map") or {}}
    for entry in ledger.values():
        repos.add((entry.get("repo") or "").strip().lower())
    return sorted(r for r in repos if r and r != "owner/repo")


def session_held(cfg: dict | None, live: dict, entry: dict) -> tuple[bool | None, str]:
    """Is a session this instance dispatched still working this key — asked of Allele first.

    DEV-1056: `review_desk_live` below decides from one witness, `~/.allele/state.json`, and that
    file was caught behind reality by 173 s (a `session_lost` for a session that went on writing
    for a day) and by about 13 minutes the other way. Every call site branches towards
    dispatching, so a stale file put a second worker on one review.

    So the world half of the question goes to Allele's control socket, and the file is only the
    fallback for a machine where the socket cannot be reached — which is exactly today's
    behaviour, so nothing changes there. Returns `(held, witness)`:

      `(True|False, "allele_socket")`  Allele said, now.
      `(None, "allele_socket")`        Allele answered with something unreadable. Unknown, and no
                                       call site may read unknown as "dispatch".
      `(True|False, "state_file")`     the socket could not be reached; the file decided, and a
                                       handler should confirm before acting on False.

    The bookkeeping half — a `session_id` on the entry and a status in `ALIVE` — is this
    instance's own and is asked first, with no call: an entry that says nobody holds it is not a
    question for Allele.
    """
    sid = entry.get("session_id")
    if not sid or entry.get("status") not in ALIVE:
        return False, "ledger"
    if cfg is not None:
        verdict, _ = allele_session_status(cfg, str(sid))
        if verdict == "there":
            return True, "allele_socket"
        if verdict == "gone":
            return False, "allele_socket"
        if verdict == "unknown":
            return None, "allele_socket"
    return review_desk_live(live, entry), "state_file"


def review_desk_live(live: dict, entry: dict) -> bool:
    """Is a session this instance dispatched still working this key?

    Review Desk refuses to judge this and says so in as many words — "it does not judge whether
    a session is alive. Allele owns that, and Review Desk is not told." So the judgement is made
    here, from the two things this instance owns: its own ledger and allele's state file. Both
    are needed, and the existing `ALIVE` set is exactly the right one rather than a new one:

      * `ALIVE` includes `done`, and that is load-bearing. A review worker writes `done` when
        its draft is ready and then STAYS UP with its watcher running, which is what lets it
        hear the approval. Treating a `done` key as dead would dispatch a second session
        alongside a live one holding the same draft.
      * A `blocked` entry is in `WORKING` and has no session by design, so it falls out on the
        `sid in live` test rather than needing a special case.
      * A working status whose session allele no longer lists is the `session_lost` shape, and
        calling it alive would leave an approved draft unposted for as long as the ledger lied.
    """
    sid = entry.get("session_id")
    return bool(sid) and entry.get("status") in ALIVE and sid in live


# --------------------------------------------------------------------------- ledger

def ledger_path(key: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", key):
        raise SystemExit(f"bad ledger key: {key}")
    return ledger_dir() / f"{key}.json"


def ledger_get(key: str) -> dict | None:
    return read_json(ledger_path(key), None)


def key_mode(key: str, entry: dict | None) -> str:
    """What kind of work this key is, from its entry and its name.

    Written once because two callers must agree about it: `Watcher.__init__` picks the brief's
    vocabulary from it, and `watch_stop_reason` decides from it whether a closed pull request
    ends the watch. A key whose mode those two read differently is a watcher that stops for one
    and not the other, which is the kind of disagreement that shows up as a worker nobody can
    explain rather than as an error.

    The ledger's own `mode` is the answer whenever it has one. The `gh-` fallback is for a
    watcher armed before its dispatch wrote an entry — `cmd_watch` says such a key is a typo or
    a race, and `pr_key` is the only thing that mints that prefix.
    """
    return (entry or {}).get("mode") or ("review" if key.startswith("gh-") else "implement")


def ledger_all() -> dict[str, dict]:
    """Every ledger entry, skipping any file that will not parse.

    `read_json` catches `FileNotFoundError` and nothing else, so one truncated or hand-edited
    entry raised `JSONDecodeError` out of here — and `tick()` calls this OUTSIDE the per-section
    try whose whole purpose is that "one failing source must never kill the poller". A single
    bad file therefore took down `children`, `list`, `status` and the poller together.

    Skipped rather than raised: the other entries are still true, and a recovery is the worst
    moment to have every command refuse. The entry is named on stderr so it is not silent.
    """
    if not ledger_dir().exists():
        return {}
    entries = {}
    for path in sorted(ledger_dir().glob("*.json")):
        try:
            entries[path.stem] = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            print(f"warning: skipping unreadable ledger entry {path.name}: {exc}", file=sys.stderr)
    return entries


def ledger_put(key: str, fields: dict, note: str | None = None, by: str | None = None,
               on_disk: bool = False) -> dict:
    """Merge fields into one ledger entry, under a lock.

    The lock is not belt and braces. This is a read-modify-write over a whole JSON document,
    and two sessions legitimately write one key: a coordinator setting `parent=` on a child at
    claim time, and the Dispatcher writing `status=lost` at the same child from its own handler.
    Unlocked, and with no entry on disk yet, both start from a fresh dict and the loser's fields
    do not merge — they are **gone**. Demonstrated with a deterministic interleaving: the
    coordinator's `mode` and `parent` both vanished, leaving `status=lost`, which is
    REDISPATCHABLE. That child is then invisible to `ledger children`, invisible to `SKILL.md`'s
    presence-of-`parent` guard, and passes `stack.v2.md` §6's lock — so it gets a second session
    on its own live branch, which is the exact failure the `parent` field exists to prevent.

    `flock` on a sidecar, held across the read and the write, because the write itself is an
    `os.replace` of a different inode and cannot be locked usefully. Advisory and POSIX-only,
    which is the platform this ships on; a lock that cannot be taken is not worth failing a
    ledger write over, so an OSError falls through to the old unlocked behaviour.
    """
    path = ledger_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(f".{path.name}.lock")
    try:
        handle = open(lock, "w")
    except OSError:
        handle = None
    try:
        if handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
        entry = ledger_get(key) or {"key": key, "created_at": now_iso(), "history": []}
        changed = {k: v for k, v in fields.items() if entry.get(k) != v}
        entry.update(fields)
        entry["updated_at"] = now_iso()
        if changed or note:
            record = {"at": entry["updated_at"]}
            if by:
                record["by"] = by
            if changed:
                record["set"] = changed
            if note:
                record["note"] = note
            entry["history"].append(record)
        write_json(path, entry, on_disk)
        return entry
    finally:
        if handle:
            handle.close()


def working_count() -> int:
    return sum(1 for e in ledger_all().values() if e.get("status") in WORKING)


# --------------------------------------------------------------------------- poll

# `team_key` was in config and in nothing else, so the scope read as team-wide and behaved as
# workspace-wide. It was protected only by the accident that the Agent labels happened to belong
# to one team: an unscoped assignee+label query against a real workspace returns issues from
# every team the user is assigned on. Setting team_key now means what it says. Leaving it null
# keeps the old workspace-wide behaviour, deliberately and visibly.
TRIGGERS_Q = """
query($labels: [ID!]%s) {
  issues(first: 50, filter: {
    assignee: { isMe: { eq: true } },%s
    labels: { some: { id: { in: $labels } } },
    state: { type: { nin: ["completed", "canceled"] } }
  }) {
    nodes { identifier title url team { key } project { name } labels { nodes { id } } }
  }
}"""


def triggers_query(team_key: str | None) -> tuple[str, dict]:
    if team_key:
        return TRIGGERS_Q % (", $team: String!", "\n    team: { key: { eq: $team } },"), {"team": team_key}
    return TRIGGERS_Q % ("", ""), {}

# The review query's page size, named because two places must agree about it: the query asks for
# this many, and `review_requests` treats `issueCount` exceeding a FULL page as truncation. With the
# number written twice, a change to one would silently turn the truncation check into a check on any
# count/hit-list disagreement -- which fires outside truncation and, before the union commit below,
# had a cost.
REVIEW_PAGE = 50

REVIEWS_Q = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: %d) {
    issueCount
    nodes { ... on PullRequest {
      number title url isDraft state headRefOid createdAt author { login } repository { nameWithOwner }
    } }
  }
}""" % REVIEW_PAGE

# The principal's own pull requests (DEV-2106). GitHub never lists an author as a reviewer, so what
# a review request says by itself is read here instead: when it was marked ready, and whether the
# principal has posted a review since. Shared by the search and by the live read of one pull
# request, so the two cannot disagree about what "still waiting for its self-review" means.
SELF_STANDING = """state isDraft createdAt
      timelineItems(last: 1, itemTypes: [READY_FOR_REVIEW_EVENT]) {
        nodes { ... on ReadyForReviewEvent { createdAt } }
      }
      reviews(last: 100, author: $login) { nodes { databaseId state submittedAt body } }"""

SELF_REVIEWS_Q = """
query($q: String!, $login: String!) {
  search(query: $q, type: ISSUE, first: %d) {
    issueCount
    nodes { ... on PullRequest {
      number title url headRefOid author { login } repository { nameWithOwner }
      %s
    } }
  }
}""" % (REVIEW_PAGE, SELF_STANDING)

SELF_ONE_Q = """
query($owner: String!, $name: String!, $number: Int!, $login: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      %s
    }
  }
}""" % SELF_STANDING

# One pull request's review-requested events, for the question `prs_present` cannot answer: WHEN
# GitHub asked. Two readers, and the second is the reason it exists at all:
#
#   * `--requested-at` on `review requested`, so Review Desk draws "requested 3h ago" off
#     GitHub's clock rather than off whenever this poller first happened to look.
#   * The second half of DEV-996's definition of a NEW request — "the GitHub request event is
#     dated after the ledger's last update" — which is the only way to see a request that was
#     withdrawn and made again while the poller was down. `prs_present` carries the key straight
#     across such a gap, so `returned` is false and the first half says nothing at all.
#
# `last: 50` because the newest event is the one both readers want, GitHub's timeline is ordered
# oldest-first, and asking for the last page is one call whatever the pull request's history.
#
# **Filtered to the principal's own login by the caller, and that filter is load-bearing.** A
# review requested of SOMEBODY ELSE after this instance's ledger said `done` would otherwise read
# as a new request of the principal's and re-dispatch a review that is finished. A Team request
# carries no `login` and is therefore ignored — `review-requested:@me` matches a team the
# principal is in, so that is a real gap, and it fails in the direction of not re-dispatching.
REQUESTED_Q = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      timelineItems(last: 50, itemTypes: [REVIEW_REQUESTED_EVENT]) {
        nodes { ... on ReviewRequestedEvent {
          createdAt
          requestedReviewer { ... on User { login } ... on Team { slug } }
        } }
      }
    }
  }
}"""

# The ledger status a NEW review request re-dispatches, and the whole of it. DEV-996, the maintainer's
# decision of 15 October 2026: "If GitHub requests a review on a pull request the dispatcher has
# marked done, that starts a new round." #7404 is the report it came from — ledger `done, round
# 2`, GitHub asking again, nothing dispatched and nothing said.
#
# A set of one, because the absences are the behaviour and belong written down beside it rather
# than implied by a `== "done"`:
#
#   WORKING statuses  a session is ON the review, so a new request is a `review_rerequested` to
#                     that session. Two sessions on one review is the harm this file is arranged
#                     around, and it is the one this ticket could most easily buy.
#   `stopped`         a worker that stopped and is WAITING. `_common.md` has it write the status
#                     and wait for a re-label or a comment, which reach it through its own
#                     watcher; a second session strands it.
#   `skipped`         already handled, by the branch this one is modelled on — the principal said
#                     skip, and a withdrawn-and-remade request re-offers it automatically.
#   `deferred`        DECIDED. This file defines both as "never dispatched again", and a request
#   `merged`          arriving afterwards is not a second opinion about that.
#   REDISPATCHABLE    offered every `reemit_after_secs` already. Nothing here to add.
REDISPATCH_ON_REQUEST = {"done"}

# **There is deliberately NO guard band on the comparison below, and this is the second
# decision about it.** A band was added for clock skew — `at` is GitHub's clock and the ledger
# stamp is this machine's — and a red team of this branch then measured what it cost, which is
# the ticket's own bug:
#
#   10:00:00  the worker posts the review; GitHub drops the request
#   10:00:05  the ledger is written `done`
#   10:00:40  the author pushes a fix and asks again, so the row never leaves the page
#
# At the shipped `poll_interval_secs` of 300 no tick lands inside that 35-second gap, so the
# first test sees nothing — it is measured against the COMMITTED `prs_present`, which only moves
# between ticks — and a 120-second band made the second test say no as well. Nothing dispatched
# and nothing said: #7404 verbatim, and reachable about seven times in eight at that cadence.
#
# The claim the band rested on was that "what the margin hides, the other test sees". That is
# true only when a tick lands in the gap, and the band's own window is wider than its name
# suggests: `was` is the LEDGER write, which postdates the review by however long the Dispatcher
# took to mark it, so the masked interval is [review posted, ledger write + band].
#
# What is given up by removing it is a machine whose clock runs minutes behind GitHub's turning
# a request that PRECEDED the ledger write into one that follows it. NTP keeps a machine within
# milliseconds; a clock minutes out is a machine whose ledger stamps are not to be reasoned
# about at all. `new_request`'s docstring states that as a limit rather than guarding it.

# How long a recorded withdrawal is worth keeping. It is the first test's only evidence, and the
# ledger prune beside it bounds the dict by the number of FINISHED reviews whose request was
# withdrawn and never made again — which is one entry per completed review, for ever, and "a dict
# that only grows is a file that only grows" is this file's own rule about exactly that.
#
# **What a bound costs is small and worth naming.** A request withdrawn longer ago than this and
# then made again is not seen by the first test — but a request made that long after the ledger
# write is seen by the SECOND test, which needs no record at all. So the window only has to cover
# the case where GitHub cannot be asked for the date: a team's request, an instance with no
# `github.login`, a `gh` that is failing. Thirty days is far longer than any of those outages.
WITHDRAWN_KEEP_SECS = 30 * 24 * 3600

# How often a failing review-requested query says so. Its own mark rather than
# `reemit_after_secs`, because the fault is install-shaped — a scope, a host, a rate limit — and
# a line an hour is enough to find it while being quiet enough that a single flake is not noise.
REQUESTED_AT_LOUD_SECS = 3600

# The clearance reasons that mean GitHub is no longer asking the principal for this review, so the
# REQUEST recorded in Review Desk is withdrawn. Matched as a prefix, because `why_cleared` spells
# the second one with the review's own state after it ("you submitted a review (approved)").
#
# Every other reason `why_cleared` can give is deliberately absent, and each absence carries
# behaviour:
#
#   `PR merged` / `PR closed`     GitHub goes on listing the request after a merge — this file
#                                 says so twice already — so nothing disappeared. The finished
#                                 state is `request_closed`'s and the harvest's, and Review Desk
#                                 holds a round for such a pull request either way.
#   `PR converted to draft`       the request is still on GitHub; what removed the row is
#                                 `skip_drafts`. DEV-962 writes `out_of_play: draft` for it.
#   `CANNOT_READ_PR`              a `gh pr view` that did not answer. Nothing is written on the
#                                 strength of a call that failed.
#   `CANNOT_TELL`                 it answered and could not be attributed — a team's request.
#                                 A guess that writes is what DEV-996's blocker was.
#   `STILL_REQUESTED`             GitHub is still asking. The row left the search page for some
#                                 other reason, so there is nothing to withdraw.
WITHDRAWN_WHY = ("review request removed", "you submitted a review")

# The three `why_cleared` answers that establish NOTHING about the request, named because three
# places have to agree about them: the withdrawal above must not fire, DEV-996's record of a
# withdrawal must not be written, and `settle_requests` must ask again later.
#
#   CANNOT_READ_PR   the one `gh pr view` did not answer at all.
#   CANNOT_TELL      it answered, and the requested-reviewer list cannot be attributed to the
#                    principal — a team's request, or a `gh` that did not serve the field.
#   STILL_REQUESTED  it answered, and GitHub is STILL asking the principal for this review. The
#                    row left the search page for some other reason: a stale index, or a query
#                    this instance narrowed. Nothing was withdrawn, so the row coming back is
#                    not a new request — which is the whole of DEV-996's blocker.
CANNOT_READ_PR = "no longer requested (could not read PR)"
CANNOT_TELL = "no longer requested (could not tell whether it still is)"
STILL_REQUESTED = "still requested (not on the search page)"
UNSETTLED_WHY = (CANNOT_READ_PR, CANNOT_TELL)

# The two answers only a self-review can give (DEV-2106). SELF_READY keeps the row: the search
# missed it. SELF_OFF ends it, because the principal took the repository off the list. SELF_OFF is
# not in WITHDRAWN_WHY on purpose: that would record a withdrawal, and switching the setting on
# again would then start finished reviews by itself.
SELF_READY = "still ready for its self-review (not on the search page)"
SELF_OFF = "self-reviews were switched off for this repository"


def still_requested(info: dict, login: str) -> bool | None:
    """Is the principal still on GitHub's requested-reviewer list for this pull request?

    True, False, or **None for "cannot tell", which the caller must not read as either.** The
    three Nones are the field missing from the answer (a `gh` or a stand-in that did not serve
    it), a row in it this function cannot read, and a TEAM — `review-requested:@me` matches a
    team the principal is in, and `reviewRequests` names the team rather than its members, so a
    list carrying one cannot say the principal is not being asked.

    **False is the only answer that licenses a write**, and it is the narrow one: the list was
    read, every row in it was attributable, and the principal is not among them. Everything else
    leaves the record where it is. That asymmetry is the lesson of DEV-996's blocker — the answer
    this replaces was reached by elimination from a row's absence and then written down.
    """
    rows = info.get("reviewRequests")
    if not isinstance(rows, list) or not login:
        return None
    teams = False
    for row in rows:
        if not isinstance(row, dict):
            return None
        who = row.get("login")
        if who is None:
            teams = True
            continue
        if str(who).strip().lower() == login:
            return True
    return None if teams else False


class Poller:
    def __init__(self) -> None:
        self.state = read_json(poll_state(), {})
        for bucket in ("emitted", "once", "blocked", "errors"):
            self.state.setdefault(bucket, {})
        self.state.setdefault("prs_present", None)
        # State written before backlog tracking existed: whatever was already pending is backlog.
        self.state.setdefault("review_backlog", sorted(self.state["prs_present"] or []))
        # Which review request is recorded in Review Desk, and on which head commit: the key for
        # the pull request, against the commit the recording was of. See `record_request` for why
        # it is remembered at all, and `review_requests` for where it is pruned.
        self.state.setdefault("recorded", {})
        # What Review Desk has been TOLD about each open review request, keyed by ledger key:
        # `{"at": <unix seconds>, "repo": …, "number": …, "withdraw": true?}`. DEV-996's half of
        # this file: a request is on the Reviews list from the moment GitHub shows it, rather than
        # from whenever a session gets round to opening a round on it.
        #
        # **`at` is remembered rather than recomputed, and that is what makes the pair idempotent.**
        # The withdrawal carries the same `--requested-at` as the sighting did, so the two calls
        # name one request — and a store keyed on (repo, pr) cannot read the second as a different
        # one. See `told_request` for the first call and `withdraw_request` for the second.
        #
        # **`withdraw` is a debt, not a state.** It is set when the withdrawal could not be
        # delivered, and the entry is kept until it can be — because `prs_present` is overwritten
        # every trusted tick, so the clearance sweep passes a key exactly once and a Review Desk
        # that was down for that one tick would leave the request drawn for ever. See
        # `settle_requests`, which is the only thing that collects it.
        self.state.setdefault("requests", {})
        # Which keys this poller has already offered again for the request GitHub is showing NOW.
        # DEV-996's second acceptance criterion — "the same request seen on two ticks dispatches
        # once" — and the only thing standing between a `done` ledger entry and a `review_request`
        # every `reemit_after_secs` for ever.
        #
        # **Pruned when the key leaves GitHub's list, which is exactly the right moment and not a
        # convenience.** A request that goes away and comes back is a NEW request by the maintainer's own
        # definition, so forgetting the mark on the tick the old request ends is what makes the
        # next one dispatchable. See the prune beside `recorded`'s.
        #
        # **What it costs, said plainly: a re-dispatch the Dispatcher never acted on is not
        # offered again** until the request goes away and comes back. That is the deliberate side
        # of "dispatches once" — the alternative is a finished review re-offered every
        # `reemit_after_secs` for ever, which is what this ticket's own report would become — and
        # a human has a one-line way back in: `D ledger put <KEY> status=lost` puts the key in
        # REDISPATCHABLE, where the ordinary branch offers it on its own cadence.
        self.state.setdefault("redispatched", {})
        # Reviews that another Mac was seen to have, by review id: with nobody on one now, that
        # Mac or the developer has released it. See `another_mac`.
        self.state.setdefault("taken_elsewhere", [])
        # The keys GitHub has actually STOPPED asking about, with the reason read live when they
        # left: `{key: {"at": iso, "why": reason}}`. DEV-996's first test of a new request is
        # "it went away and came back", and this is the "went away" — written only for a reason
        # in `WITHDRAWN_WHY`, which is to say only when `why_cleared`'s live read established
        # that the principal is no longer being asked.
        #
        # **A key leaving `prs_present` is NOT that fact, and conflating the two was this
        # ticket's blocker.** Three things take a row off the search page with the request still
        # live on GitHub: a conversion to draft (which `skip_drafts` filters), a stale search
        # index, and a closed pull request that is later reopened. Each of them made a finished
        # review dispatch again, measured against this branch before this bucket existed. The
        # reason is the discriminator, and it is read at the moment the row leaves — the only
        # moment the live answer is still about this request.
        #
        # Consumed by the prune on the tick the key comes back, which is the tick
        # `new_request` reads it. Kept, otherwise, for a key whose ledger entry could still use
        # it — the cost is one small entry per finished review whose request was withdrawn and
        # not made again, which the prune bounds by the ledger rather than by time.
        self.state.setdefault("withdrawn", {})
        # Keyed on THIS PROCESS, and never on the state file. `started` is persisted, so reading
        # it made `backlog` true once per instance LIFETIME instead of once per session: one
        # live instance carried "2026-09-11T13:18:11+00:00" for 19 days, and SKILL.md step 4's
        # whole start-up contract -- list the review backlog, ask before dispatching -- was
        # unreachable dead code for every one of them (DEV-794). A fresh `Poller` is a fresh
        # session's eyes, so the first tick of the process is the first tick, full stop.
        #
        # This is also the answer to the migration question, and the answer is that there is
        # nothing to migrate. Every instance already carrying a poisoned `started` is fixed by its
        # next arm. The two alternatives both cost more and buy less: a version marker has to
        # interpret the poisoned key and leaves a fork in behaviour between instances created
        # before and after the fix, and a separate session-scoped field needs a session identity
        # that nothing in the sanctioned host can supply -- `Monitor` does not hand the command one.
        #
        # `started` is still written below, as write-only provenance -- when this instance's poller
        # first ran -- so nothing that reads it breaks and the 11 Sep date stays on disk as the
        # evidence for this bug.
        #
        # The cost, stated because it is real rather than hidden: a host that re-arms the poller
        # announces a backlog on each arm, and so does every run of a host that drives
        # `poll --once` on a cadence.
        #
        # Not on every tick, though, and the difference is worth being exact about because the
        # first draft of this comment got it wrong. `due()` gates emission at
        # `reemit_after_secs`, so a given key is announced at most once per that window however
        # often the poller runs. Measured over three consecutive fresh processes inside one
        # window: run 1 emitted the `review_request`, runs 2 and 3 emitted none. What fires on
        # every run is `poller_started`, not the backlog list.
        #
        # That second host is not hypothetical. As of 30 September 2026 it is the PRODUCTION one:
        # the principal stopped hosting the poller under `Monitor` -- the arrangement this ticket
        # is about -- and drives `poll --once` in the foreground instead, "until we can guarantee
        # that the monitor has some rigor to it and we can start to trust it again". Under that
        # host every unclaimed review request reads as `backlog: true`, so none of them
        # auto-dispatches and each one needs a human decision.
        #
        # That is chosen here rather than merely tolerated, because it is exactly what the
        # Dispatcher is already doing by hand -- and by hand means from memory, which is the
        # failure mode the contract exists to remove. `review_backlog` is pruned at the end of
        # every `review_requests` pass to keys that are still present AND still unclaimed, so what
        # a fresh process re-asks about is the set nobody has decided on yet.
        #
        # If the automatic path is ever wanted back under a per-tick host, the flag needs a session
        # identity supplied by the caller, and the reason none is available today is the second row
        # of the migration table on the pull request.
        self.first_tick = True
        # Separate from `first_tick`, which `--no-backlog` may switch off. This one records that a
        # new process ran at all, and nothing may suppress it: raised in review after a session whose
        # FIRST call carried `--no-backlog` auto-dispatched three requests and emitted no
        # `poller_started`, leaving nothing downstream aware that a process had run with the policy
        # off. A policy nobody can observe is barely better than one nobody chose.
        self.announced = False
        # Reset per tick; here as well so a test that calls one section directly does not have
        # to know that `tick()` is what creates it.
        self.pr_states: dict = {}
        # Every review request GitHub showed this tick, whatever its ledger status, **held
        # lower-cased**. Read by `request_spoken_for` so that one request reaches the Dispatcher
        # once. See `requested_key` for why the case has to be taken off it.
        self.requested: set = set()
        # Whether recording review requests has been given up on for this tick. One install
        # answers for every request, so an absent or broken one is asked once. See
        # `record_request`.
        self.record_stopped = False
        # And whether READING a request's dismissal has been given up on: a build with no
        # `review show` refuses every one of them, and asking per recorded request would be a
        # subprocess per request per tick for ever. Separate from `record_stopped` because such
        # a build records perfectly well — it is only the dismissal it cannot be asked about.
        self.read_stopped = False
        # Whether the install answering this tick refused `--ledger`, which dates it before the
        # move as well. See `record_request`.
        self.record_old = False
        # Whether LOOKING before the first write has been given up on for this tick: a build
        # with no `review find` answers the same way for every request, and the recording goes
        # on without the look rather than stopping. See `find_request`.
        self.look_stopped = False
        # Whether the read failed because the BUILD cannot answer it — no `review show`, or an
        # answer carrying no review — as against a transient failure. It decides one thing: a
        # final answer keeps the re-ask window (asking again next tick would learn the same
        # thing for ever), and a transient one clears it so the next tick tries again.
        self.read_unsupported = False
        # The install-level failures the recording path met this tick, keyed by the COMMAND that
        # met them: `{"review open": (state, detail, repo), …}`. Kept rather than said on the
        # spot so that one place decides how they are reported — see `record_unreachable`, which
        # shares the `review_desk` pass's rate-limit mark so one fault is one line.
        #
        # Keyed rather than a single slot because this file and SKILL.md both promise one line
        # per call: a hung install can break the write on one key and the read on the next, and
        # a single slot kept whichever came last — silently dropping the other, which was
        # usually the read, which is the dismissal guard.
        self.record_broken: dict = {}
        self.broken_seq: dict = {}
        # Whether the install answering this tick carries DEV-962's contract: `action` on
        # `review open`, a head that moves on an unposted round whoever calls, and
        # `review out-of-play`. `None` until asked, and asked at most once a tick because one
        # install answers for every request and the answer cannot change inside a tick. See
        # `open_contract_held`.
        self.open_contract = None
        # One pull request's diff fingerprint, per tick. Keyed `(repo, number)` exactly as
        # `pr_states` is, and for the same reason: the answer cannot change inside a tick, and
        # the two callers that want it — the comparison and the record of it — must not each pay
        # for a walk of up to thirty GitHub pages.
        self.pr_diffs: dict = {}
        # allele's live sessions, per tick, for the one question `review_requests` now has to
        # answer: is the session named on this ledger entry still there. `None` means "not read
        # this tick"; a read that THROWS leaves it None and the caller says so rather than
        # guessing — see `head_moved`.
        self.allele_live = None
        # Whether asking GitHub for a pull request's own file list has been given up on for this
        # tick. One broken or rate-limited `gh api` answers for every request, and the fallback
        # is to pass no `--diff-unchanged` at all — which wakes a session that need not have
        # been woken, and never hides a change. See `pr_diff_digest`.
        self.diff_stopped = False
        # And whether taking a pull request out of play has been given up on: a build with no
        # `review out-of-play` refuses every one of them. Separate from `record_stopped` for the
        # same reason `read_stopped` is — such a build records and reads perfectly well.
        self.out_of_play_stopped = False
        # Whether telling Review Desk about review REQUESTS has been given up on for this tick.
        # One install answers for every request, so an absent, broken or too-old one is asked
        # once — and on a page of fifty requests that is the difference between one subprocess
        # and fifty, at a 30-second timeout each. Separate from `record_stopped` because the two
        # are different commands with different ages: a build can have `review open` and have
        # never heard of `review requested`, which is every build there is until DEV-996's other
        # half ships. See `tell_requested`.
        self.tell_stopped = False
        # And whether asking GITHUB when a review was requested has been given up on. Same shape
        # as `diff_stopped` and for the same reason: one `gh` that is failing or rate-limited
        # answers for every request on the page. Every refusal answers None, which costs the
        # accuracy of `--requested-at` (the sighting time is used instead) and one half of the
        # test for a new request (which then says no). See `requested_at`.
        self.date_stopped = False
        # Whether THIS tick's date read failed at the transport, as against answering with no
        # attributable event. Read by `told_request`, which must not spend its one-ask-per-window
        # bound on a `gh` that was simply down — see the mark there.
        self.date_failed = False
        # One pull request's review-requested date, per tick. Keyed `(repo, number)` exactly as
        # `pr_states` and `pr_diffs` are, and for the same reason: the answer cannot change inside
        # a tick, and both readers must not each pay for the call.
        self.request_dates: dict = {}

    # Rate-limited emission: the same marker fires at most once per `every` seconds.
    def due(self, mark: str, every: int) -> bool:
        last = self.state["emitted"].get(mark)
        if last and time.time() - last < every:
            return False
        self.state["emitted"][mark] = time.time()
        return True

    # One-shot emission: fires once until the marker is cleared.
    def once(self, mark: str) -> bool:
        if mark in self.state["once"]:
            return False
        self.state["once"][mark] = now_iso()
        return True

    def record_error(self, section: str, exc: Exception) -> None:
        """Record a thrown section where stdout reaching a reader is not a precondition.

        Two destinations, both unconditional, because the rate limit in `error()` is a courtesy to
        the Dispatcher's event stream and not a reason to lose the record:

          stderr                       the host's own log. Under `Monitor` that is the task's
                                       output file; under background Bash, the redirect.
          runtime/poller-errors.jsonl  outlives the host. Appended and closed per record, and
                                       BEFORE `tick()` reaches its state write, so a section that
                                       throws followed by a process that dies still leaves the
                                       reason on disk. `state["errors"]` cannot do that: it is only
                                       the rate-limit clock, and it is written once at end of tick.

        DEV-794 is what this absence cost. `error()` reported a thrown section by emitting on the
        same stdout that may be the broken thing, at most once per signature per 1800s with the
        timestamps persisted ACROSS sessions -- so a failure repeating for a week could report
        twice an hour, to nobody, and leave no trace anywhere else. The one question that ticket
        could not settle from the evidence it had -- "is a section throwing and being swallowed?"
        -- is a question this file answers by existing.
        """
        print(f"poller: {section} failed: {type(exc).__name__}: {str(exc)[:200]}",
              file=sys.stderr, flush=True)
        record = {"at": now_iso(), "section": section,
                  "error": f"{type(exc).__name__}: {exc}"[:400],
                  "traceback": traceback.format_exc()[-1200:]}
        try:
            path = error_log()
            path.parent.mkdir(parents=True, exist_ok=True)
            # Keep the tail: the newest failure is the one being diagnosed. The slice is in
            # characters against a cap in bytes, which is deliberate slack -- this is a guard
            # against filling a disk, not an accounting of one -- and the partial first line the
            # slice lands in is dropped rather than left as unparseable JSON.
            if path.exists() and path.stat().st_size > ERROR_LOG_MAX_BYTES:
                tail = path.read_text(errors="replace")[-(ERROR_LOG_MAX_BYTES // 2):]
                path.write_text(tail.split("\n", 1)[-1] if "\n" in tail else "")
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            # Failing to record a failure must never be the thing that kills the poller. stderr
            # has already carried it by this point, so the record is degraded, not lost.
            pass

    def trust_empty(self, source: str, count: int, matched: int | None = None) -> bool:
        """Is an empty result from `source` the truth, or the source failing quietly?

        Returns True when the caller may act on `count` as fact — which for an empty result means
        committing the destructive state that follows from "nothing is there".

        DEV-799. Both sources used to treat an empty result as an empty world. On the review side
        that cleared live reviews with the reason "review request removed", re-emitted a PR the
        principal had **skipped** as `rerequested`, and dropped a start-up item's backlog flag so it
        would auto-dispatch — which silently undoes DEV-794's fix. On the Linear side it deleted
        every trigger marker. Nothing threw and nothing was recorded, so the tick committed the
        emptiness as fact and the next tick could not tell.

        **One test decides it: an empty result is believed only on the second consecutive zero.**
        Everything vanishing in one tick is far more often a flaky index than a real emptying, and
        the cost of believing it a tick late is one tick of staleness against a false
        `review_cleared`. A source that has never returned anything is believed at once — a fresh
        instance with no open reviews must not sit in a suspicious state forever — and that case is
        carried by `last_nonempty_at` being absent, not by any special-casing of the count.

        `matched` (GitHub's `issueCount`) then sharpens it in one direction only: `matched > 0` with
        `count == 0` is the search telling us it matched work and returned none of it, which is not
        a fact about the world at any streak length and is never believed.

        **An earlier version of this method also believed `matched == 0` at once, and that was a
        blocker found in review.** The reasoning was that GitHub had affirmatively said "nothing
        matched", so it was a fact. It is not: `issueCount` and `nodes` are computed from the same
        query against the same eventually-consistent index, so a stale index returns `0` for both —
        which is precisely the shape this method exists to catch, and the short-circuit waved it
        through. Executed against the guarded source, an `issueCount: 0` tick reproduced all four
        DEV-799 harms verbatim. The stated cost of removing it was also wrong: the claim was that a
        genuinely-emptied instance would "sit one tick behind forever", when the second zero
        believes, so the cost is one tick once. **Do not reinstate it without a captured
        `(issueCount, len(nodes))` pair from a degraded response showing the two disagree.**

        **On pagination, measured rather than assumed.** `issueCount` is the TOTAL number of matches,
        not the size of the page: against the live review query on 30 September 2026, `first: 1`
        returned `{"issueCount": 11, "returned": 1}` and `first: 50` returned
        `{"issueCount": 11, "returned": 11}`. So `matched > count` on a full page is ordinary
        truncation rather than a failing search — handled by the caller, which refuses the
        destructive commit for a different reason (see `review_requests`) — while `matched > 0` with
        `count == 0` is unreachable by pagination, because page one of a non-empty match always
        carries `min(page, count)` items.

        **This guard is per process only in the sense that its code is.** `zero_streak` is persisted
        in `poll-state.json`, so under a host that runs `poll --once` on a cadence the streak
        accumulates across runs, which is what makes the second-zero rule work there at all. What
        does not carry is the guard itself: an orphaned poller can outlive the plugin version that
        started it — one process reaped on 30 September 2026 was running locus 0.5.2 against this
        same instance — and a poller without this method commits an empty result as fact. The
        `sources` bucket's *keys* survive such a poller, because it reads the whole state file and
        writes it back; its *values* can be rolled back to that poller's read-time snapshot, because
        `poll_state()` takes no lock across the read-modify-write where `ledger_put` explicitly
        does. Nothing here can fix that; DEV-795 owns the lifecycle.
        """
        seen = self.state.setdefault("sources", {}).setdefault(source, {})
        if count:
            seen.update(last_count=count, last_at=now_iso(), last_nonempty_at=now_iso(),
                        zero_streak=0)
            return True
        streak = seen.get("zero_streak", 0) + 1
        seen.update(last_count=0, last_at=now_iso(), zero_streak=streak)
        if matched:
            # `matched` is truthy only when the source both reported a count and returned nothing.
            # No rate limit on the decision, only on the telling: the decision must be made every
            # tick or the destructive commit slips through on the quiet ones.
            if self.due(f"{source}|matched_not_returned", 900):
                emit("source_empty", source=source, matched=matched, returned=0, believed=False,
                     last_nonempty_at=seen.get("last_nonempty_at"),
                     reason=f"{source} matched {matched} and returned 0 — treating as a fault")
            return False
        if streak == 1 and seen.get("last_nonempty_at"):
            # Deliberately reached for BOTH `matched == 0` and `matched is None`. The distinction
            # between them — `None == 0` is False in Python, so a source with no count at all, such
            # as Linear, has only this test — no longer selects between code paths, and that is the
            # point: after the blocker above, an affirmative zero and an absent count are treated
            # identically, because neither is evidence that the world is empty.
            emit("source_empty", source=source, matched=matched, returned=0, believed=False,
                 last_nonempty_at=seen.get("last_nonempty_at"),
                 reason=f"{source} returned 0 after a non-empty tick — waiting for a second")
            return False
        return True

    def error(self, section: str, exc: Exception) -> None:
        self.record_error(section, exc)
        sig = f"{section}:{str(exc)[:80]}"
        last = self.state["errors"].get(sig)
        if not last or time.time() - last > 1800:
            self.state["errors"][sig] = time.time()
            emit("error", section=section, message=str(exc)[:400])

    def tick(self) -> None:
        said = _emitted
        cfg = load_config()
        ledger = ledger_all()
        backlog = self.first_tick
        # Per TICK, not per process: a pull request merged between two polls must be seen as
        # merged on the second. One `gh pr view` per Review Desk item would otherwise be one per
        # item per tick, and the answer cannot change inside a tick.
        self.pr_states = {}
        # Both per tick, and both about this tick's two review sources agreeing: what GitHub
        # showed, and whether Review Desk is still worth asking. `review_requests` fills the
        # first and `review_desk` reads it, which is why the section order below is not
        # arbitrary.
        self.requested = set()
        self.record_stopped = False
        self.read_stopped = False
        self.read_unsupported = False
        self.look_stopped = False
        self.record_old = False
        self.record_broken = {}
        self.broken_seq = {}
        self.open_contract = None
        self.pr_diffs = {}
        self.allele_live = None
        self.diff_stopped = False
        self.out_of_play_stopped = False
        self.tell_stopped = False
        self.date_stopped = False
        self.request_dates = {}
        self.date_failed = False
        self.self_rows = {}
        self.posted_stopped = False
        # `review_requests` runs BEFORE `review_desk`, and since DEV-945 that order carries
        # behaviour rather than habit. The GitHub pass records each request it sees in Review
        # Desk, which puts it on `work list` as `review_requested` — so the Review Desk pass has
        # to know what GitHub already showed, or one request would reach the Dispatcher twice and
        # two sessions could land on one review. `self.requested` is that knowledge and it is
        # filled by the earlier section.
        #
        # `harvest` is LAST, and deliberately. It is the only section that makes a call off this
        # machine to anything but an API — it asks GitHub about every review a repository has
        # posted — so a slow one delays nothing but the heartbeat, and every event a human might
        # act on has already been emitted by the time it starts. (`land` now follows it, for the
        # same reason: its first run on a repository clones it.)
        for section in (self.linear_triggers, self.review_requests, self.review_desk,
                        self.liveness, self.harvest, self.land):
            try:
                section(cfg, ledger, backlog)
            except Exception as exc:  # one failing source must never kill the poller
                self.error(section.__name__, exc)
        # Read before `poller_started` can fire, so start-up is not activity: a poller arming
        # itself is the dispatcher saying hello, not the world saying anything. `announced` is
        # once per PROCESS, so counting that one emit would make the first tick of every arm look
        # busy when nothing had happened — which is the whole thing this counter exists to deny.
        quiet = _emitted == said
        if not self.announced:
            # Keyed on `announced`, not on `first_tick`, because `--no-backlog` sets `first_tick`
            # False before the first tick and these three things are not the flag's business.
            #
            # `setdefault`, not assignment. `first_tick` is true once per PROCESS, so an assignment
            # here would rewrite `started` on every arm and destroy the one thing it is still for:
            # when this instance's poller first ran. Write-once keeps it honest, and keeps
            # a live instance's 2026-09-11 stamp on disk as the evidence for DEV-794.
            self.state.setdefault("started", now_iso())
            self.announced = True
            emit("poller_started", working=working_count(), max_workers=cfg["limits"]["max_workers"],
                 backlog_suppressed=not backlog,
                 ledger_open=sum(1 for e in ledger.values() if e.get("status") in ALIVE))
        self.first_tick = False
        self.mark_quiet(quiet, cfg)
        write_json(poll_state(), self.state)
        heartbeat().write_text(now_iso())

    def linear_triggers(self, cfg: dict, ledger: dict, backlog: bool) -> None:
        labels = cfg["linear"]["labels"]
        modes = cfg["linear"]["modes"]
        # A label the config names but has no id for — a config reconciled by hand, or one
        # whose `init` never ran — must not reach the query. `$labels: [ID!]` rejects a null,
        # `linear()` raises, `tick()` catches it per section, and the result is that EVERY
        # Linear trigger stops being emitted workspace-wide while the Dispatcher looks healthy.
        # One unusable mode is worth losing; all of them is not.
        unminted = sorted(m["trigger"] for m in modes.values() if not labels.get(m["trigger"], {}).get("id"))
        if unminted and self.once(f"unminted|{','.join(unminted)}"):
            emit("error", section="linear_triggers",
                 message=f"no label id in config.json for {', '.join(unminted)} — those modes "
                         f"cannot be triggered. Re-run `dispatcher.py init --instance <slug> "
                         f"--team-key KEY` to mint them.")
        by_trigger = {labels[m["trigger"]]["id"]: name for name, m in modes.items()
                      if labels.get(m["trigger"], {}).get("id")}
        # "" is not null: an empty team_key would silently widen the scope to the whole
        # workspace while reading, in the file, as though a team had been chosen.
        team_key = (cfg["linear"].get("team_key") or "").strip() or None
        query, variables = triggers_query(team_key)
        data = linear(cfg, query, {"labels": list(by_trigger), **variables})
        every = cfg["limits"]["reemit_after_secs"]
        seen = set()
        for issue in data["issues"]["nodes"]:
            key = issue["identifier"]
            label_ids = [l["id"] for l in issue["labels"]["nodes"]]
            mode = next((by_trigger[i] for i in label_ids if i in by_trigger), None)
            if not mode:
                continue
            seen.add(key)
            entry = ledger.get(key) or {}
            status = entry.get("status")
            common = dict(key=key, mode=mode, title=issue["title"], url=issue["url"],
                          team=issue["team"]["key"], project=(issue.get("project") or {}).get("name"),
                          ledger_status=status, session_id=entry.get("session_id"))
            if status in WORKING:
                # A trigger label on a ticket the ledger says is being worked: a human re-triggered
                # mid-flight, or a claim died between the ledger write and the label swap.
                if self.due(f"{key}|retrigger|{mode}", every):
                    emit("linear_retrigger", **common)
            elif self.due(f"{key}|trigger|{mode}", every):
                emit("linear_trigger", backlog=backlog, **common)
        # Called AFTER the emission loop, where `review_requests` calls it before. Both are correct
        # for the same reason and only one of them used to say so: the loop is a no-op whenever the
        # result is empty, which is the only case that can return False, so nothing above has been
        # emitted and nothing needs undoing. If a later edit gives this loop a side effect that
        # fires on an empty result, move this call above it.
        if not self.trust_empty("linear", len(data["issues"]["nodes"])):
            # The sweep below is this section's destructive commit. On an unbelieved empty result it
            # would delete every trigger marker, and recovery would then re-emit each one — a fresh
            # `linear_trigger` having lost `backlog: true`, and a false `linear_retrigger` for
            # anything the ledger has working. Narrower than the review side, because only tickets
            # still carrying a trigger label are in the query at all, but the same shape.
            return
        # A ticket that left the trigger query and comes back later should fire at once.
        for mark in [m for m in self.state["emitted"] if "|trigger|" in m or "|retrigger|" in m]:
            if mark.split("|")[0] not in seen:
                del self.state["emitted"][mark]

    def search_page(self, source: str, *query: str) -> tuple[list, int | None, bool]:
        """One page of a GitHub search: `(rows, matched, trusted)`.

        `trusted` is whether a row missing from this page may be read as gone. Each search is
        judged on its own, under its own name in `sources`.
        """
        data = gh("api", "graphql", *query)
        search = data["data"]["search"]
        nodes = search["nodes"]
        # The RAW node count, not `len(present)`. A page of nothing but drafts is a real "nothing
        # is requested" once `skip_drafts` has filtered it, and judging trust on the filtered
        # count would report that as a failing search.
        matched = search.get("issueCount")
        trusted = self.trust_empty(source, len(nodes), matched)
        if trusted and matched and len(nodes) >= REVIEW_PAGE and matched > len(nodes):
            # TRUNCATION, which is a third shape and not a variant of emptiness. `first: 50` means
            # the surplus is simply absent from `nodes`, and GitHub's search order is not stable
            # between ticks, so which 50 come back shifts with no change in the world. Executed with
            # 52 open: page one, then the same 52 rotated by two, produced two `review_cleared`
            # reading "review request removed" against PRs open and under active review. That is
            # DEV-799's opening harm reached through a NON-empty response.
            #
            # The emission loop below still runs — the rows that did come back are real and the
            # Dispatcher should see them. Only the CLEARED SWEEP is skipped; `prs_present` is still
            # committed, as the union of what was known and what came back, because freezing it is
            # what produced the blocker described at that early return. The cost is clearance
            # detection for as long as the truncation lasts: while over the page size, a review that
            # genuinely stops being requested is not reported. Silence about a real clearance is the
            # better failure than a confident false one, but it is a failure and it is bounded only
            # by somebody paging the query.
            #
            # `TRIGGERS_Q` carries the same `first: 50` and Linear reports no count at all, so on
            # that source this is undetectable as well as unguarded.
            if self.due(f"{source}|truncated", 900):
                emit("source_empty", source=source, matched=matched, returned=len(nodes),
                     believed=False,
                     reason=f"{source} matched {matched} and returned {len(nodes)} — page one of "
                            f"first: 50 only, so the cleared sweep is skipped")
            trusted = False
        return nodes, matched, trusted

    def self_page(self, cfg: dict, rd: dict, recording: bool, repos: list[str],
                  login: str) -> tuple[list, set, bool]:
        """The principal's own ready pull requests: `(rows, unsettled keys, trusted)`. (DEV-2106)

        The rows are the ones still waiting for their self-review. An unsettled key is one that
        could not be judged on this tick: it starts nothing, and it clears nothing either.
        """
        since = self.state.setdefault("self_review_since", {})
        listed = {r.lower() for r in repos}
        for gone in set(since) - listed:
            del since[gone]
        for repo in listed:
            since.setdefault(repo, time.time())
        query = " ".join(["is:pr is:open archived:false draft:false", f"author:{login}",
                          *(f"repo:{r}" for r in repos)])
        try:
            nodes, _, trusted = self.search_page("github_self", "-f", f"query={SELF_REVIEWS_Q}",
                                                 "-f", f"q={query}", "-f", f"login={login}")
        except Exception as exc:
            self.error("self_reviews", exc)
            return [], set(), False
        rows, unsettled = [], set()
        for pr in nodes:
            # The search index lags, so the row's own fields decide, not the query's words.
            if not pr or pr.get("isDraft") or search_says_closed(pr):
                continue
            repo = pr["repository"]["nameWithOwner"]
            if not is_self_review(cfg, repo, (pr.get("author") or {}).get("login")):
                continue
            key, standing = pr_key(repo, pr["number"]), self_standing(pr)
            answered = None if standing is None \
                else self.self_answered(rd, recording, repo, pr["number"], standing)
            if standing is None:
                self.error("self_reviews", RuntimeError(
                    f"{repo}#{pr['number']}: GitHub's answer has no readable ready date"))
            if answered is None:
                unsettled.add(key)
            elif not answered:
                self.self_rows[key] = standing
                # What `requested_at` answers for a review request, already in hand here.
                self.request_dates[(repo, pr["number"])] = standing["ready"]
                rows.append(pr)
        return rows, unsettled, trusted

    def self_answered(self, rd: dict, recording: bool, repo: str, number: int,
                      standing: dict) -> bool | None:
        """Has this self-review been posted since the pull request was marked ready?

        GitHub drops a review request when the review is posted. Nothing drops a self-review, so
        without this every later push would open a round and start a session.

        **Review Desk's record decides**, because the principal can also write a review of their
        own pull request by hand, and that does not end a round still in progress. It is asked
        only when GitHub shows such a review, so an open self-review costs no call. GitHub's word
        alone decides where Review Desk is off, absent or too old to say. None when Review Desk
        is there and failing: the row then stays as it was.
        """
        if not standing["since"]:
            return False
        if not recording:
            return True
        if self.posted_stopped:
            return None
        state, payload, detail = find_rounds(rd, repo, number)
        if state == "broken":
            self.posted_stopped = True
            self.note_broken("review find", state, detail, repo)
            return None
        rounds = payload.get("reviews") if state == "ok" and isinstance(payload, dict) else None
        if not isinstance(rounds, list):
            return True
        newest = rounds[0] if rounds else {}
        if not isinstance(newest, dict) or "github_review_id" not in newest:
            return bool(rounds)
        posted = newest["github_review_id"]
        return posted is not None and str(posted) not in standing["before"]

    def why_self_left(self, cfg: dict, rd: dict, recording: bool, where: dict) -> str:
        """`why_cleared`, for a self-review: never reads the requested-reviewer list.

        The author is never on that list, so reading it would end every self-review as
        "review request removed".
        """
        repo, number = where["repo"], where["number"]
        login = str((cfg.get("github") or {}).get("login") or "").strip()
        listed = is_self_review(cfg, repo, login)
        owner, _, name = repo.partition("/")
        try:
            data = gh("api", "graphql", "-f", f"query={SELF_ONE_Q}", "-f", f"owner={owner}",
                      "-f", f"name={name}", "-F", f"number={number}", "-f", f"login={login}")
            pr = data["data"]["repository"]["pullRequest"]
            state, draft = pr["state"], pr["isDraft"]
        except Exception:
            return CANNOT_READ_PR if listed else SELF_OFF
        if state != "OPEN":
            return f"PR {state.lower()}"
        if draft:
            return "PR converted to draft"
        if not listed:
            return SELF_OFF
        standing = self_standing(pr)
        answered = standing and self.self_answered(rd, recording, repo, number, standing)
        if answered is None:
            return CANNOT_READ_PR
        return f"you submitted a review ({standing['state']})" if answered else SELF_READY

    def review_requests(self, cfg: dict, ledger: dict, backlog: bool) -> None:
        g = cfg["github"]
        rd = review_desk_cfg(cfg)
        recording = not review_desk_off(rd)
        login, own, problems = self_review_settings(cfg)
        for problem in problems:
            self.error("self_reviews", RuntimeError(problem))
        try:
            nodes, matched, trusted = self.search_page(
                "github", "-f", f"query={REVIEWS_Q}", "-f", f"q={g['review_query']}")
        except Exception as exc:
            if not own:
                raise
            # The other search still runs, and `trusted` False keeps every row this one held.
            self.error("review_requests", exc)
            nodes, matched, trusted = [], None, False
        every = cfg["limits"]["reemit_after_secs"]
        previous = self.state["prs_present"]
        unsettled, self_trusted = set(), True
        if own:
            mine_rows, unsettled, self_trusted = self.self_page(cfg, rd, recording, own, login)
            known = {pr_key(n["repository"]["nameWithOwner"], n["number"]) for n in nodes if n}
            nodes = nodes + [n for n in mine_rows
                             if pr_key(n["repository"]["nameWithOwner"], n["number"]) not in known]
        else:
            # Switched off, or never on. Forgotten, so switching it on again asks again.
            self.state.pop("self_review_since", None)
            (self.state.get("sources") or {}).pop("github_self", None)
        present = {}
        for pr in nodes:
            if not pr or (skip_drafts(cfg) and pr.get("isDraft")):
                continue
            repo = pr["repository"]["nameWithOwner"]
            key = pr_key(repo, pr["number"])
            # Whatever its status, and before anything below can decide not to speak about it.
            # `request_spoken_for` reads this set, and what it is answering is "did GitHub
            # already show the Dispatcher this request", not "was an event emitted for it".
            #
            # **Before the merge check below, and that order is load-bearing.** On a tick where
            # one `gh pr view` fails, `review_desk_item` reads `pr_state` as None and — by its
            # own documented disposition — offers the item anyway. Shape 1 of
            # `request_spoken_for` is then the only thing standing between a merged pull request
            # and a `review_desk_requested`, and it is fed from here. A merged row removed from
            # this set would route around this pass's own guard through the other source.
            self.requested.add(requested_key(key))
            # **A merged or closed pull request is never dispatched and never gains a round**
            # — no `review_request`, no `review_rerequested`, and nothing written to a review
            # that already exists. There is nothing left to revise, approve or post, so a round
            # opened here is a round spent on a pull request that has already shipped, which is
            # DEV-959's own harm.
            #
            # **One request IS still recorded, and only one: the pull request Review Desk has
            # never held a review of at all.** The first version of this dropped every recording,
            # on the ticket's wording, and the review of that commit was right to object: a
            # review request nobody got to, on a pull request that then merged unreviewed, is the
            # single most informative row the Reviews list can carry, because it is the review
            # that did not happen — and it is exactly the row DEV-945 was built to produce.
            # The maintainer narrowed the criterion to match (`request_closed` has the full argument).
            # Recording it creates a first review and cannot spend a round, because there is no
            # review for a round to be added to.
            #
            # **Two reads, and the second is the one that decides.** The search's `state`
            # narrows; `pr_state` confirms, live, cached per tick, and only for the rows the
            # first one flagged — so an instance whose query carries `is:open` makes no extra
            # GitHub call at all, and one whose query does not makes at most one per apparently
            # closed row. A `None` from `pr_state` is GitHub not answering and is NOT read as
            # closed, exactly as that function documents: an item the dispatcher cannot place is
            # better dispatched and discarded by a human who can read the pull request than
            # dropped silently.
            #
            # **The key LEAVES `present`, like a row that went draft four lines up**, and the
            # first version of this guard kept it. Keeping it reads better and is wrong: it
            # makes the merge reportable only when the search index drops the row, which is two
            # ticks under the shipped query and NEVER under a query without `is:open` — the very
            # configuration this guard exists for. Leaving `present` makes the sweep below emit
            # one `review_cleared` on the tick the merge is seen, with `why_cleared`'s own live
            # read naming it "PR merged", and the Dispatcher offers the discard from there. Next
            # tick the key is in neither `previous` nor `present`, so nothing reads as returned
            # and nothing repeats. It also leaves a reopened pull request able to arrive as
            # `returned` again, which `closed` needs and `merged` never will.
            #
            # **A `nits_to_ticket` is untouched by this** and must stay so. It does not come
            # from this pass at all — `review_desk_item` carries it, exempts it by name from the
            # same merge check, and its request only becomes an item once the draft is reported
            # posted, which a merge usually follows within the hour.
            if search_says_closed(pr) and (live := self.pr_state(repo, pr["number"])) in PR_CLOSED:
                self.request_closed(rd, recording, key, repo, pr, live,
                                    ledger.get(key) or {}, every)
                continue
            present[key] = {"repo": repo, "number": pr["number"]}
            mine = not pr.get("isDraft") and is_self_review(
                cfg, repo, (pr.get("author") or {}).get("login"))
            if mine:
                present[key]["self"] = True
            entry = ledger.get(key) or {}
            status = entry.get("status")
            # **Before the dismissal check below, which `continue`s.** Backlog-ness is a fact
            # about this poller having started with work already waiting, and a dismissed
            # request that is RESTORED later in the same process must still read as backlog —
            # otherwise it alone auto-dispatches while every request seen on the same tick asks
            # first, which is SKILL.md step 4's contract. Found by review of this branch.
            returned = previous is not None and key not in previous
            if backlog:
                self.state["review_backlog"].append(key)
            elif self.ready_before_switch_on(key, repo):
                # Ready before the principal switched self-reviews on, so it is backlog on
                # whichever tick it is first seen. Measured against a stored time and not "the
                # first tick", because that tick's search can fail or come back empty.
                returned = False
                if status in (None, "queued"):
                    self.state["review_backlog"].append(key)
            # **Told as the request enters the backlog, and before anything else is asked of
            # Review Desk.** DEV-996: the queue could not show a request until a session opened a
            # round on it, so a request waiting for a slot — hours, or for ever with the poller
            # down — was on GitHub and in this poller and nowhere a developer looks. Everything
            # below this line can decide to say nothing about this key; none of those decisions is
            # a reason for the request to be invisible.
            #
            # First, deliberately: a `review open` that refuses, a probe that stops the recording
            # path, a dismissal read that hangs — none of them may cost the one call whose whole
            # purpose is to be made before any of that matters. `told_request` is its own gate and
            # makes at most one call per request in the life of that request.
            if recording:
                self.told_request(rd, cfg, key, repo, pr["number"], every)
            # **Recorded before the request is emitted, which is the whole of DEV-945's first
            # gap.** Review Desk could not say how many requests had come in or which were never
            # started, because it heard nothing until a session ran `review open`. Now the
            # request is in the record whether or not a session is ever dispatched for it — so a
            # request the principal skipped, or one nobody got to, is a row the developer can
            # see and (once Review Desk has it) dismiss.
            #
            # **A request any session has held is left alone, and the ledger is what says so.**
            # That session recorded it on the way in, and once a session is linked to a review a
            # new commit is the next ROUND rather than a move — so recording after the author
            # pushes would spend a round nobody asked for, and put it on Review Desk's list as a
            # request of its own. `session_id` on the entry is the test rather than the status,
            # because `lost`, `failed`, `discarded`, `merged` and `deferred` are all keys a
            # session has held and the field survives every one of them. The status test stays
            # beside it for `blocked`, which is WORKING and has no session by design.
            #
            # Review Desk's own `session_id` is read as well — see `record_request` — but this
            # one is what makes the protection immediate: the worker links its session a minute
            # after it starts, and a read of the record is `reemit_after_secs` away.
            #
            # Not a loss for a review nobody picked up: a request with no session is recorded,
            # and a session that died before linking leaves an entry whose `session_id` is the
            # one the Dispatcher wrote at claim time, which is the correct answer either way.
            #
            # **Not gated on `review_desk_repos`, unlike the reading pass, and that asymmetry is
            # chosen.** The read pass asks per repository and must ask about something, so an
            # unedited `repo_project_map` leaves it silent. This pass is handed the request by
            # GitHub and already knows the repository, and the question the ticket asks — "how
            # many requests have actually happened" — is about the principal's review requests
            # rather than about the repositories an instance has been configured to dispatch
            # into. The consequence, stated rather than hidden: a request in a repository the
            # map does not name is recorded and is NOT offered by the Review Desk pass, so until
            # something gives that repository a ledger entry the row is one the developer can
            # see and this poller will not dispatch from. The GitHub pass dispatches it, which
            # is what creates that entry.
            # **No longer `status not in ALIVE`, and the relaxation is DEV-962's own.** Today
            # a key a session holds was never recorded for at all, because `review open` on a
            # new head of a started review opened round N+1 — so the poller stayed away and the
            # worker spent the round when it next looked. Under DEV-962's contract an UNPOSTED
            # round moves instead, whoever calls, which makes this the right caller: it is the
            # one that sees the push on every tick, the one that keeps the diff fingerprint
            # `--diff-unchanged` rests on, and the only one that can tell the Dispatcher not to
            # dispatch. `record_request` is where the narrowing moved to — it probes the install
            # before it writes to a started or live review, and on a build without the contract
            # it writes exactly what this gate used to allow and no more.
            if recording:
                moved, was = self.record_request(rd, key, repo, pr["number"],
                                                 pr.get("headRefOid"), pr.get("title"),
                                                 every, entry)
                # **A dismissed review is not dispatched**, and nothing below this line runs
                # for one: not the backlog, not the request, not the re-request. The developer
                # took it out of play, in the dashboard, with a reason — the one decision of
                # theirs that reaches this file as a reason not to act. GitHub goes on
                # requesting the review either way, which is why the GitHub source needs
                # telling at all: Review Desk's own list already leaves a dismissed review out.
                #
                # **Asked of every request that could be dispatched, which is not the same set
                # as the requests that are written to.** Found in review: the two were one
                # condition for a commit, and a `lost` entry carrying a `session_id` — a
                # dismissed review whose worker died — fell outside it. Nothing read the
                # dismissal, nothing said it, and a replacement was dispatched onto a review the
                # developer had taken out of play, which is the one thing this is here to stop.
                # Whether to WRITE is `record_request`'s question and is narrower.
                # **Back in play, before anything decides what to do about this key.** GitHub
                # is showing the request and `skip_drafts` did not filter the row, which is
                # exactly "the pull request is ready again, or it is being asked about again" —
                # and the record says it was out of play. The write is `review in-play`'s and
                # nothing else clears it; `back_in_play` has the measurement for why a
                # successful `review open` must never be read as a return.
                #
                # **Bounded by `due`, which costs nothing on the first call and everything after
                # it.** `due` fires the moment it is first evaluated, so a review comes back on
                # the tick GitHub shows the request — and a store that answers `review in-play`
                # with exit 0 and still reports a reason is then retried every
                # `reemit_after_secs` rather than every tick. Found in review of this branch:
                # without it, believing the store's answer (which is right) turned this gate into
                # one subprocess per tick for as long as the key stayed present.
                if (self.state["recorded"].get(key) or {}).get("out_of_play") \
                        and not self.out_of_play_stopped \
                        and self.due(f"review_desk|in_play|{key}", every):
                    self.back_in_play(rd, key, repo, pr, every)
                #
                # **Still only for a key that could be dispatched**, which the gate above no
                # longer says for itself. `dismissed_request`'s own docstring draws that line and
                # it has not moved: a dismissal is a reason not to DISPATCH, and a key a live
                # session holds is not a candidate for dispatch whatever the developer did.
                if status not in ALIVE and self.dismissed_request(rd, key, repo, pr):
                    continue
                # **A head that moved on a STARTED round is a wake, and nothing below this
                # line runs for one.** Not the backlog, not the request, not the re-request: the
                # round did not change, so there is nothing to dispatch and offering one would
                # be the second session on one review, which is what this ticket exists to stop.
                #
                # **`started` is the gate, and leaving it out was a regression this branch's own
                # fixtures caught.** A request nobody has begun also moves its head — that is
                # what has happened on every unclaimed request since DEV-945 — and suppressing
                # its `review_request` would take an unclaimed review off the Dispatcher's list
                # the moment its author pushed, which is a review that never happens. Only a
                # round somebody is ON has a session to wake instead of work to offer.
                #
                # A `diff_unchanged` is suppressed on the same gate and emits nothing at all:
                # the commits only brought the base in, so there is nothing for the session that
                # holds the round to read. An unstarted one falls through and is still offered,
                # because an unclaimed request is unclaimed whatever its author merged into it.
                held = self.state["recorded"].get(key) or {}
                begun = round_started(held, entry)
                if moved in ("head_moved", "diff_unchanged") and begun:
                    # A review another Mac has: its own dispatcher tells the session there.
                    if moved == "head_moved" and status != ELSEWHERE:
                        self.head_moved(rd, cfg, key, repo, pr, entry, was, every)
                    continue
            common = dict(key=key, repo=repo, number=pr["number"], title=pr["title"], url=pr["url"],
                          author=(pr.get("author") or {}).get("login"), head_sha=pr["headRefOid"],
                          opened=(pr.get("createdAt") or "")[:10],
                          ledger_status=status, session_id=entry.get("session_id"),
                          **({"self_review": True} if mine else {}))
            # **A new request on a ledger entry this instance has finished. (DEV-996)** Computed
            # here rather than in the chain below because it decides which branch is taken: `done`
            # is ALIVE, so without it a re-request on a finished review falls into
            # `review_rerequested` — a message to a session that posted its review and has very
            # likely been discarded, which is #7404 exactly. `new_request` is where the maintainer's
            # definition of "new" lives, and it answers None for every status but `done`.
            new = self.new_request(cfg, key, repo, pr["number"], entry)
            if status == "skipped":
                # The principal said skip. It stays quiet until the request is withdrawn and made again.
                if returned:
                    emit("review_request", backlog=False, rerequested=True, **common)
            elif status == ELSEWHERE:
                if recording and self.due(f"{key}|review_request", every) \
                        and self.freed(rd, key, entry):
                    emit("review_request", backlog=False, taken_by=entry.get("taken_by"), **common)
            elif not returned and self.still_asked(entry, pr["headRefOid"]) \
                    and not (recording and self.due(f"{key}|asked", every)
                             and self.let_go(rd, entry)):
                pass
            elif status in REDISPATCHABLE:
                if self.due(f"{key}|review_request", every):
                    # Backlog-ness sticks until the PR is claimed or skipped, so a 15-minute
                    # re-emission of a start-up item still reads as "ask first", not "dispatch".
                    emit("review_request", backlog=key in self.state["review_backlog"], **common)
            elif new:
                # **Dispatched, not relayed, and flagged exactly as a re-made request on a
                # `skipped` key is.** That branch is the precedent in both directions: the
                # principal had decided about the key, the decision was spent when the request
                # was withdrawn, and a fresh request re-offers it automatically — SKILL.md says
                # "and is automatic" of it in so many words. The maintainer's decision here is the same
                # sentence about `done`, so the event is the same event.
                #
                # `backlog: false` for that reason and not by omission. A re-request is something
                # that HAPPENED, which is the opposite of the start-up backlog's "work nobody has
                # decided on yet" — and under the per-tick host, where every tick is a first
                # tick, treating it as backlog would mean no new request ever dispatched itself.
                #
                # **Marked before the emit, so that a crash between them re-offers rather than
                # swallows.** The mark is what makes the same request dispatch once; it is
                # forgotten when the key leaves GitHub's list, which is when this request ends.
                self.state["redispatched"][key] = {"at": now_iso(), "why": new}
                # **Review Desk hears about the new request too, and this is the only place that
                # can tell it.** Their verb is called on first sight and when a NEW request
                # appears; a request made while the row never left the page is the second case,
                # and the record this poller holds still carries the OLD timestamp. Passing it
                # on is what lets their store decide satisfaction against the request that is
                # actually open. It costs no GitHub call — `requested_at` answered for this key
                # a few lines above and is cached per tick — and no Review Desk call either when
                # the stamp turns out not to have moved.
                if recording:
                    self.told_request(rd, cfg, key, repo, pr["number"], every, renew=True)
                emit("review_request", backlog=False, rerequested=True, new_request=new, **common)
            elif returned and status in ALIVE:
                emit("review_rerequested", **common)
        # Said here rather than after the commit below, because the commit is the thing a
        # truncated page skips — and a truncated page is a FULL one, so the loop above ran,
        # attempted its recordings, and may be holding the only evidence anybody has that the
        # install is broken. Reported for 50 requests and lost for want of a return statement
        # was found in review.
        self.record_unreachable(rd, every)
        # What a self-review that left the page is doing, read once here because the backlog prune
        # below must already know which rows stay. `why` is handed on to the sweep.
        why = {}
        if previous is not None and (trusted or (own and self_trusted)):
            for key, where in previous.items():
                if key in present:
                    continue
                if key in unsettled or not (self_trusted if where.get("self") else trusted):
                    # Its own search could not be believed, or could not judge this row. What the
                    # other search found says nothing about it, so it stays.
                    present[key] = where
                elif where.get("self"):
                    why[key] = self.why_self_left(cfg, rd, recording, where)
                    if why[key] in (SELF_READY, CANNOT_READ_PR):
                        present[key] = where
            trusted = True
        elif not self_trusted:
            trusted = False
        if own and previous is not None:
            matched = matched or len(nodes)   # rows of either search are worth the union below
        if not trusted:
            # Everything below this line commits "nothing is requested" as fact: it prunes the
            # start-up backlog, tells the Dispatcher that live reviews were cleared, and overwrites
            # `prs_present`, which is what makes the NEXT tick read every PR as newly returned.
            #
            # A PARTIAL result needs the middle course, and getting this wrong was a blocker found in
            # review. The comment here used to say "the loop above emitted nothing — `nodes` is empty
            # whenever `trusted` is False — so there is nothing to undo". That invariant was true
            # when only emptiness could clear `trusted`, and the truncation guard above broke it in
            # the same breath as documenting it: a truncated page is FULL, so the loop does emit, and
            # returning without committing froze `prs_present` at its pre-truncation snapshot.
            # `returned` was then measured against that snapshot every tick, and its two ungated
            # emits — a `skipped` PR re-offered as `rerequested: true`, and a false
            # `review_rerequested` — fired once per tick for as long as the truncation lasted.
            # Executed: three truncated ticks, six false events, overriding an explicit human skip
            # three times. Worse than not guarding truncation at all, inside truncation's own
            # trigger condition.
            #
            # So: commit the UNION. The rows that came back are real and are kept; the rows that did
            # not come back are kept too, so nothing reads as newly returned next tick. Pruning the
            # backlog against the union also stops it growing by a page per run. What stays off for
            # the duration is only clearance detection — a review that genuinely stops being
            # requested is not reported until the count drops back under the page size.
            if matched and nodes:
                self.state["prs_present"] = {**(previous or {}), **present}
                self.state["review_backlog"] = sorted({
                    k for k in self.state["review_backlog"]
                    if (k in present or k in (previous or {}))
                    and (ledger.get(k) or {}).get("status") in (None, "queued")})
            return
        # Anything claimed, skipped or no longer requested has left the start-up backlog.
        self.state["review_backlog"] = sorted({
            k for k in self.state["review_backlog"]
            if k in present and (ledger.get(k) or {}).get("status") in (None, "queued")
        })
        if previous is not None:
            for key, where in previous.items():
                if key in present:
                    continue
                entry = ledger.get(key) or {}
                # **One live read and TWO readers, where it used to have one.** It was made only
                # for a key a session held, because a clearance nobody was working asked nothing
                # of the Dispatcher. DEV-962 gives it a second reader: the record has to say a
                # draft or withdrawn pull request is out of play whether or not anybody was
                # working it, or the maintainer's Reviews list goes on showing it as live work. So the
                # read is made for a key that either of those two wants it for, and for no other
                # — the condition below names both rather than leaving a reader to infer them.
                # One `gh pr view` per clearance, once: a key is in `previous` and out of
                # `present` on exactly one tick, because the commit below overwrites
                # `prs_present`.
                #
                # **An earlier version of this paragraph said "for every key that left the
                # list"**, which was true of the commit that moved the read above the
                # live-session test and false of the one that gated it a few hours later. A
                # reader costing this out from the heading got the wrong answer.
                #
                # **Inside the trusted block, which is where it has to be.** A disbelieved or
                # truncated tick returns long before this, so the one thing that could take a
                # live review out of play — GitHub's list looking empty when it is not — cannot
                # reach it. `source_empty` is what that tick says instead.
                #
                # **And only when something will READ it.** It used to be computed for every key
                # that left the list, and on an instance with Review Desk off (`recording` false)
                # a cleared key with no live session discards it immediately — one `gh pr view`
                # per key for a value nobody looks at, on a tick where a page's worth of requests
                # clears at once. Both readers are named in the condition rather than inferred.
                alive_here = entry.get("status") in ALIVE
                reason = why.get(key) or (
                    self.why_cleared(cfg, where) if recording or alive_here else "")
                left = self.out_of_play(rd, key, where, reason, entry, every) if recording \
                    else None
                # **The request is withdrawn on the live REASON, never on the key leaving the
                # list. (DEV-996)** `WITHDRAWN_WHY` holds the two reasons that mean GitHub has
                # stopped asking, and every absence from it is behaviour: a merged pull request's
                # request is still listed by GitHub, a draft's is still made and was filtered out
                # by `skip_drafts`, and a `gh pr view` that did not answer establishes nothing.
                #
                # Inside the trusted block, like everything else here, so the one thing that
                # could withdraw a live request — GitHub's list looking empty when it is not —
                # cannot reach it. `source_empty` is what such a tick says instead.
                #
                # **The same reason is what records a withdrawal for DEV-996's first test of a
                # new request, and it is recorded whether or not Review Desk is installed.** The
                # live read is made for a `done` key regardless — `done` is ALIVE — so the fact
                # is available on every instance. `withdrawn`'s own comment carries the three
                # ways a row leaves this page without a withdrawal, each of which dispatched a
                # finished review again before this line existed.
                if reason.startswith(WITHDRAWN_WHY) \
                        and entry.get("status") in REDISPATCH_ON_REQUEST:
                    self.state["withdrawn"][key] = {"at": now_iso(), "why": reason}
                if recording:
                    self.request_left(rd, key, where, reason, every)
                if not alive_here:
                    # Nobody to discard, so no `review_cleared` — but the record moved, and a row
                    # leaving the maintainer's queue with a reason is the whole of what they asked for.
                    # Said once per key and reason, through `once` rather than `due`, because a
                    # pull request that goes draft and comes back and goes draft again is two
                    # decisions about it and both are worth a line.
                    if left and self.once(f"review_out_of_play|{key}|{left}"):
                        held = self.state["recorded"].get(key) or {}
                        rid = review_id(held.get("review")) or \
                            review_id(entry.get("review_desk_id"))
                        emit("review_out_of_play", key=key, repo=where["repo"],
                             number=where["number"], out_of_play=left, reason=reason,
                             review_desk_id=rid, review=review_desk_link(rd, rid))
                    continue
                emit("review_cleared", key=key, reason=reason, out_of_play=left,
                     session_id=entry.get("session_id"), session_name=entry.get("session_name"))
        # Withdrawals that an earlier tick could not deliver, collected before the second
        # `record_unreachable` below so that a failure here is reported in the same breath as one
        # from the sweep. The sweep passes a key exactly once — `prs_present` is overwritten a few
        # lines down — so this loop is the only thing that ever retries one.
        if recording:
            self.settle_requests(rd, cfg, ledger, present, every)
        # **Said a second time, because the clearance sweep writes AFTER the first call.** The
        # out-of-play writes live in that sweep, and so do DEV-996's withdrawals, and
        # `record_unreachable` runs before the untrusted early return — so a broken
        # `review out-of-play`, `review in-play` or `review requested` was noted into
        # `record_broken` and then never said, which breaks "broken is loud in every
        # mode but off" for the newest commands in the file. Measured by a test that asked
        # for the notice and got none.
        #
        # **Calling it twice costs nothing and the `due` gate is why.** Every line it emits is
        # rate-limited on the same mark the first call used, so a fault both calls can see is
        # said once; what the second call adds is the faults that did not exist yet when the
        # first one ran. The first call stays where it is because a TRUNCATED page returns
        # before this point, and reporting a broken install on such a tick is what it was added
        # for.
        self.record_unreachable(rd, every)
        self.state["prs_present"] = present
        # Pruned with `prs_present` and on the same evidence: this tick is trusted to say what is
        # requested, so what it does not name is not requested. That bounds the dict by the
        # number of OPEN requests rather than by every commit of every review in this instance's
        # history — the poll state is read and rewritten every tick, and a dict that only grows
        # is a file that only grows.
        #
        # The cost is one call: a request that clears and is made again is recorded again, which
        # hands back the same review and is the honest reading of it — somebody asking twice is
        # activity, and the record says so.
        #
        # **A dismissal is kept whatever the search said.** It is held nowhere else, and losing
        # it sends the next tick that sees the request back to `review open` — a WRITE, on a
        # record the developer deliberately took out of play, and the `last_activity_at` harm
        # this file keeps arranging itself to avoid. The cost is one dict entry per dismissed
        # request, for as long as the instance lives, and that is the right side to err on: the
        # entry is small and the write is on a row somebody said to leave alone.
        #
        # **The wake marks are pruned here too, because `emitted` is persisted and nothing else
        # prunes them.** `review_desk|head_moved|<key>|<from>|<to>` is keyed on both commits, so
        # that a second push speaks and the same push does not — which is right, and which means
        # one permanent entry per push per reviewed pull request for the life of the instance.
        # That is the "a dict that only grows is a file that only grows" problem this prune was
        # written for, reached through a different bucket. Dropped for any key this trusted tick
        # did not name: a request that is no longer open has no session left to wake.
        #
        # **Two prefixes, both keyed on a ledger key in the third field.** `review_desk|in_play|`
        # is the retry bound on bringing a review back; it is popped the moment it stops meaning
        # anything, so this sweep is the backstop for a key whose in-play never succeeded before
        # the request left the list. **`review_desk|in_play_refused|<repo>` does NOT match**, and
        # that is checked rather than assumed: it is keyed by repository, so its third field is a
        # slug and not a key, and the prefix test fails on the character after `in_play`. The
        # whole set of mark shapes in this file was read off it to establish that those two are
        # the only matches, and `split("|")[2]` cannot raise on either: a bare prefix with no key
        # yields the empty string, which is not in `present` and is deleted, which is right.
        # **A tuple of exact prefixes, and the invariant is that field 3 is a LEDGER KEY.** One
        # character separates `review_desk|in_play|` from `review_desk|in_play_refused|`, whose
        # third field is a repository slug — so a later mark shaped `review_desk|in_play|<repo>`
        # would be dropped on every tick with no symptom but a rate limit that never holds.
        # Naming the invariant beside the tuple is what a reader adding a mark needs; the hazard
        # was raised by a review of this branch rather than imagined.
        # `review_desk|undated|` joins them, and the invariant holds for it: field 3 is the
        # LEDGER KEY, and a key this trusted tick did not name has no open request to date.
        swept = ("review_desk|head_moved|", "review_desk|in_play|", "review_desk|undated|")
        for mark in [m for m in self.state["emitted"] if m.startswith(swept)]:
            if mark.split("|")[2] not in present:
                del self.state["emitted"][mark]
        # **A `closed` recording is kept on the same argument.** It is DEV-959's carve-out, and
        # the fact it holds is "this row is on the work list and must never be dispatched from";
        # `request_spoken_for`'s fourth shape is its only reader, and losing it is a review
        # worker eventually sent to a pull request that shipped.
        #
        # **And an OUT-OF-PLAY recording, which is the third fact of the same kind.** A key taken
        # out of play has by definition just left `present`, so without this the field written a
        # few lines above is discarded on the same tick — and bringing the review back then
        # depends on `find_request` re-reading it on the tick the pull request returns. That read
        # is skipped whenever `look_stopped` or `record_stopped` is set, so one transient broken
        # `review find` on the return tick left the review out of play in Review Desk while the
        # poller went on offering the key. Found in review of this branch.
        #
        # **The cost is one dict entry per out-of-play pull request, and two shapes never give it
        # back.** `back_in_play` clears the field, but it only runs for a key GitHub shows again —
        # so a draft that merges or closes while still a draft (filtered out of the query by
        # `skip_drafts`, so `request_closed` never runs and no `closed` flag is set either) and a
        # withdrawn request nobody asks for again are both held for the life of the instance.
        # That is the same bargain `dismissed` and `closed` already take and it is accepted on
        # the same argument — the fact is held nowhere else and losing it sends the next tick
        # towards a write on a row somebody took out of play. **An earlier version of this
        # paragraph promised `back_in_play` cleared them all**, which a review of this branch
        # measured as false; the bargain is stated rather than hidden behind a promise.
        self.state["recorded"] = {k: v for k, v in self.state["recorded"].items()
                                  if k in present or v.get("dismissed") or v.get("closed")
                                  or v.get("out_of_play")}
        # **Pruned on the same evidence, with two exemptions. (DEV-996)** A trusted tick is
        # trusted to say what is requested, so a key it does not name has no open request and
        # needs no record of one — and the next request for that pull request should be told about
        # with its own timestamp rather than read as the old one.
        #
        # The first exemption is a withdrawal this file still owes. **The second is a key whose
        # reason could not be ESTABLISHED, and it was found by a red team of this branch**: the
        # sweep passes a key exactly once, so a `gh pr view` that failed on that single tick
        # dropped the only address a withdrawal could ever be sent to — measured, with three
        # further clean ticks and no call, against a request that really had been withdrawn.
        # `settle_requests` asks again; until it answers, the record is the question.
        #
        # Dropped through `forget_request`, so the retry marks go with the record rather than
        # outliving it in `emitted`.
        for gone in [k for k, v in self.state["requests"].items()
                     if not (k in present or (isinstance(v, dict)
                                              and (v.get("withdraw") or v.get("unresolved"))))]:
            self.forget_request(gone)
        # **And the re-dispatch marks, where the prune IS the behaviour rather than housekeeping.**
        # A request that left GitHub's list has ended, so the next one is new by the maintainer's own
        # definition and must be dispatchable. Keeping the mark would make a review re-dispatchable
        # exactly once in the life of the instance; dropping it on a tick that is trusted to say
        # the request is gone is what makes the second withdrawal-and-remake behave like the first.
        self.state["redispatched"] = {k: v for k, v in self.state["redispatched"].items()
                                      if k in present}
        # **And the withdrawal records, consumed on the tick their key comes back.** That tick is
        # the one `new_request` reads them on, so dropping them here is what makes one withdrawal
        # answer for one return. A record whose ledger entry has moved off `done` is dropped too:
        # the Dispatcher claimed it, or a human decided, and either way the first test can no
        # longer fire for it. That is what bounds this dict by the ledger rather than by time.
        # **No presence test, because the record is spent where it is READ** — `new_request` pops
        # it — and a red team showed that dropping it on presence alone discards it unread on any
        # tick that returns early. What is left here are the two bounds that have nothing to do
        # with reading it: a ledger entry that has moved off `done` can never use it again, and a
        # record older than `WITHDRAWN_KEEP_SECS` is no longer evidence of anything.
        self.state["withdrawn"] = {
            k: v for k, v in self.state["withdrawn"].items()
            if (ledger.get(k) or {}).get("status") in REDISPATCH_ON_REQUEST
            and self.withdrawal_fresh(v)}

    def record_unreachable(self, rd: dict, every: int) -> None:
        """Say that Review Desk could not be reached while recording a request.

        **"Broken is loud in every mode but `off`" had a hole, and recording opened it wider.**
        The `review_desk` pass is what reports an install absent or broken, and it returns
        BEFORE probing anything when `review_desk_repos` is empty — an instance with an unedited
        `repo_project_map` and no reviews in its ledger. That silence was defensible while
        nothing else touched the install: there was nothing to be silent about. This path now
        runs `review open` on such an instance, so the fact exists and was being thrown away —
        a fresh `mode: on` instance could meet a broken Review Desk, record nothing, and say
        nothing.

        **It does not ask whether that pass will speak, and the first version did.** It checked
        `review_desk_repos` and stayed quiet when there was a repository to ask about, on the
        reasoning that the other pass would report the same install. It probes a DIFFERENT
        subcommand: `work list` is a read and `review open` is a write, so one can time out on
        write contention with the dashboard while the other answers `ok` — and that install was
        then silent for ever while recording produced nothing. Found by review of this branch.

        What stops two voices for one fault is not a condition here but a shared mark: this
        emits the `review_desk` pass's own event with that pass's own rate-limit signature, so
        the same install failing the same way is one line whichever path meets it first.

        **Two lines are possible and are not a bug, and the field that says so is `call`.** The
        mark carries the detail, and `review_desk_run` writes the SUBCOMMAND into the detail of
        a timeout — "review-desk review open did not answer in 30s" against "review-desk work
        list did not answer in 30s". A hung binary therefore reports once per call. That is the
        honest shape rather than an accident of the mark: a Review Desk can fail a write while
        answering a read, which is the entire reason this path speaks at all, so collapsing the
        two would hide exactly the case it was added for. An install failing identically on both
        shares a detail and is one line.
        """
        for call, (state, detail, repo) in sorted(self.record_broken.items()):
            self.say_unreachable(rd, every, call, state, detail, repo)

    def say_unreachable(self, rd: dict, every: int, call: str, state: str, detail: str,
                        repo: str) -> None:
        """One install-level failure, said once."""
        if state == "absent" and not review_desk_loud_when_absent(rd):
            return
        mark = "review_desk|absent" if state == "absent" else f"review_desk|{state}|{detail[:60]}"
        if self.due(mark, every):
            # `call` is whichever command met it, carried rather than assumed: it was hard-coded
            # as `review open` for one pass, so a hung `review show` reported a contradiction —
            # that field against a `detail` naming the other command. On an `absent` install no
            # command ran at all, and the one named is simply the one that tried first.
            emit("review_desk_unavailable", state=state, mode=rd["mode"], command=rd["command"],
                 repo=repo, call=call, detail=detail)

    def open_contract_held(self, rd: dict, repo: str, every: int) -> bool:
        """Does this install move an unposted round's head, and say so in `action`? (DEV-962)

        **A READ, and one of the two probes in this file that is not the call it was going to
        make** — `answer_contract` is the other, and asks `message reply --help` the same way.
        `review open --help` writes nothing, opens no review and spends no round — `review_desk_run`
        is handed `--help` with `json_out=False` exactly as `--version` is. Everything else here
        learns a build's limits from the answer to a real call, and the paragraph beside
        `REVIEW_DESK_DIFF_FLAG` says why this one cannot: the fact is only legible in an answer
        that has already opened the round it was meant to prevent.

        **Once per tick, never remembered across them.** One install answers for every request
        and the answer cannot change inside a tick, so a page of fifty requests costs one
        subprocess rather than fifty. And it is NOT cached in the poll state: "there is no cached
        verdict about whether it is installed — an install you fix is used on the very next poll"
        is this file's rule, and a build somebody upgrades between two ticks is the same case.

        **False on anything but a clear yes, and that is the safe direction.** A probe that is
        absent, broken, refused or answers help text without the flag all mean the same thing
        here: do not relax the guard that stops a round being spent. A `False` costs the ticket's
        feature; a wrong `True` costs a round per push, which is the bug.

        Said once per `reemit_after_secs`, loudly, blocking nothing — and ONE line for all three
        facts, because they are one change in Review Desk and three lines about one upgrade is
        three lines.
        """
        if self.open_contract is not None:
            return self.open_contract
        state, text, detail = review_desk_run(rd, "review", "open", "--help", json_out=False)
        if state == "ok" and isinstance(text, str) and REVIEW_DESK_DIFF_FLAG in text:
            self.open_contract = True
            return True
        self.open_contract = False
        # An `absent` install is silent under `auto` like everything else, and `say_unreachable`
        # is where that rule lives — but it is not the carrier here, because this is not an
        # install-level failure: the install answered, and what it said is that it is older than
        # the contract. `absent` and `broken` are reported by the recording path's own calls a
        # moment later, with the repository they met it on.
        if state == "ok" and self.due("review_desk|no_round_contract", every):
            emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                 command=rd["command"], repo=repo, call="review open --help",
                 detail=f"{rd.get('command')} review open has no `{REVIEW_DESK_DIFF_FLAG}`, so "
                        f"this build predates DEV-962: a push to a started review opens a new "
                        f"round rather than moving its head, `review open` answers with no "
                        f"`action`, and there is no `review out-of-play`. The poller falls back "
                        f"to the behaviour it had before DEV-962 — it writes nothing to a "
                        f"started review, so no round is spent and no pull request is taken out "
                        f"of play. Nothing is blocked. Upgrade Review Desk to pick it up: "
                        f"{detail[:80]}")
        return False

    def record_request(self, rd: dict, key: str, repo: str, number: int, head: str | None,
                       title: str | None, every: int, entry: dict) -> None:
        """Keep Review Desk's record of one review request current. Says nothing.

        `review open` is the command, and Review Desk's own README says why there is not one of
        its own: a review with no brief **is** a request — `work list` reports it as
        `review_requested` — so recording a request is opening a review and nothing more. Every
        claim below was measured against a binary built from review-desk 0e0bf1b (DEV-945's
        other half) against a temporary database:

          recorded twice          one review. `created` false the second time, no round spent
          a new head, unstarted   the request MOVES to it, `head_moved_from` naming the old one
          a new head, started     the next round, exactly as before this existed
          `--ledger`, older build exit 1, `error.code` `usage`, nothing written

        `--ledger` carries this instance's own key for the pull request, which is the same value
        the worker later writes with `review link --ledger`, so the two agree about one review
        rather than opening a second entry for it.

        **Once per key and head commit, and marked only when the call succeeded.** Two reasons,
        and the second is the one that is easy to miss: a repeat `review open --ledger` WRITES
        (it sets the links again), so it moves `review.last_activity_at` — and a call on every
        tick would leave every never-started request looking freshly touched for ever, which is
        the one thing the dashboard reads that field for. Marking on success only is what keeps
        "an install you fix is used on the very next poll" true of this path as well.

        **Silent about the install, with one exception each way.** The `review_desk` section asks
        the same install about the same repositories in this same tick and is what reports it
        absent, broken or too old, so a second voice here would be the "nothing extra said" that
        an instance without Review Desk is owed. The two exceptions are the outcomes nobody else
        covers: a refusal of ONE recording, which that section never sees, and an install that is
        absent or broken on an instance where that section has no repository to ask about and so
        returns without probing at all. Both are said through the same event and the same rate
        limit it uses, so an instance that has both voices still hears one line.

        **Two calls on two cadences, and the second is what makes a dismissal reach this
        poller.** `review open` runs when the recorded commit is not the one GitHub is showing,
        because that is when there is something to write. Whether the developer has DISMISSED
        the review is a different question, it has no commit of its own, and it is asked by
        reading — `review show`, at `reemit_after_secs`, which is the cadence everything else
        in this file re-asks on. Both keep `recorded[key]` current, and the caller decides from
        that record rather than from whichever call happened this tick.

        Returns `(action, previous)`: **what `review open` says it did** — `created`,
        `head_moved`, `unchanged`, `diff_unchanged`, or `None` for a tick that wrote nothing or
        could not read the answer — and, on a move, the commit it moved FROM. The second element
        is Review Desk's own `head_moved_from` where it gave one, and the commit this record held
        before the write otherwise; it is `None` on every other action.
        It used to return nothing, on the reasoning that `self.state["recorded"][key]` was the
        whole answer; DEV-962 is what made that false. A head that MOVED has to reach the
        session already on the review and must reach nobody else, and that is a fact about one
        call rather than about the record — see `open_action` for why it is handed back instead
        of remembered.
        """
        if not head:
            # No head commit, no recording: `review open` requires one, and a search row without
            # `headRefOid` is a row this file cannot describe a review of.
            return None, None
        # Per KEY, not per tick: it is a fact about the build that answered for THIS request,
        # and as a tick-wide flag it leaked onto every key recorded after the one that set it —
        # permanently, because the record keeps it and a key marked `old` never has its head
        # followed again. Found by review of this branch.
        self.record_old = False  # per key, and the comment above says why
        held = self.state["recorded"].get(key) or {}
        # Read before anything can overwrite it. `remember` below replaces the record wholesale,
        # so the commit this key was last recorded at exists only in this local from here on —
        # and a wake that cannot name the commit the session reviewed is a wake that says
        # "something changed" and nothing else.
        was = held.get("head")
        # **`record_stopped` stops writing and looking. It does not stop reading**, and the
        # early return it used to sit in did: `find_request` sets it for a new key, and the
        # dismissal read for every key already recorded was then cancelled for the rest of the
        # tick — one strange `review find` on one new request killing the dismissal guard for
        # forty others, every tick, for the life of the install. That is the asymmetry
        # `read_request` has a paragraph about, in the opposite direction.
        # **Nothing is written to a review whose session and dismissal this poller has not
        # read** — from the look, or from the dismissal read, which carries the same two fields.
        # The looser wording is deliberate and was once stricter ("not looked at"), which the
        # review of the commit before this one showed is no longer literally true: a key whose
        # look was REFUSED falls through to the read, and a read that answers writes a record,
        # after which `if not held` is false and the look never runs for that key again. It is
        # safe because `review show` answers with `session_id` and `dismissed_at` — the two
        # facts the look exists to supply — and unsafe to describe as a guarantee about looking.
        #
        # The first call on a key used to be the write, and `review open` on a commit the author has pushed since
        # answers `created: true` with the NEXT ROUND when a session is linked to the review it
        # finds — so a review opened from the dashboard, linked by its own session, with no
        # ledger entry here, was handed a round nobody asked for by the very first tick that saw
        # the request. Found by review of this branch; the harness had always established a
        # record with an earlier poll, which is exactly how it stayed invisible.
        #
        # `review find` is a READ, costs one call per key this instance has no record of, and
        # answers the newest round first — measured at review-desk 82c0a09, dismissed rounds
        # included, which is right: the newest round is the row `review open` would act on.
        # Whether this request may be WRITTEN to. A look that failed takes the write away and
        # nothing else: the key that met the failure used to return here, which cancelled its own
        # dismissal read — and the ledger may well hold the review id to read it with. Found by
        # the review of the commit before this one, which is also where the `return` this
        # replaces was shown to be load-bearing: dropping it without this flag would make
        # `writing` true and produce exactly the blind write the look exists to prevent.
        looked = True
        if not held and not self.look_stopped and not self.record_stopped:
            found = self.find_request(rd, repo, number, every)
            if self.record_stopped or found == "refused":
                looked = False
            elif found is not None:
                at = found.get("head_sha") or head
                # **The fingerprint is taken on the LOOK as well, and without it item 6 could
                # never fire on the first push.** `--diff-unchanged` is a comparison against the
                # pull request's own diff AT THE PREVIOUS HEAD, and GitHub only ever serves the
                # diff at the CURRENT one — so a digest that was not taken while the store's head
                # was current can never be taken at all. Before this, a poller that learned of a
                # review and then saw the base merged in had nothing to compare and woke the
                # session. One call per key this poller has no record of, which is once per key
                # rather than once per tick.
                #
                # **Only when the store's head IS the one GitHub is showing.** If they differ,
                # the digest this call would get is at GitHub's commit and not at the store's,
                # and recording it against the store's would be a claim about a diff nobody
                # measured — the one direction that produces a false "unchanged". The write that
                # runs this same tick stores it at GitHub's commit instead, which is true.
                taken = None
                if same_commit(at, head) and self.open_contract_held(rd, repo, every):
                    found_digest = self.pr_diff_digest(repo, number)
                    taken = {"head": at, "digest": found_digest} if found_digest else None
                held = self.remember(key, found, at, diff=taken)
        asked = f"review_desk|dismissal|{key}"
        # **The ledger is a second source for the review's id, and the only one for a review
        # this poller never recorded.** A worker writes `review_desk_id` on its entry before it
        # records anything else, so a request picked up before this change existed — or one
        # whose session opened the review itself — can still be READ for a dismissal here. With
        # no id from either source there is nothing to read, and the window is left alone rather
        # than spent: re-entering this branch every tick to learn nothing was found in review.
        rid = review_id(held.get("review")) or review_id(entry.get("review_desk_id"))
        # **Whether a session has been linked to this review is `round_started`'s fallback and
        # lives there.** It used to be a local here, and `review_requests` grew an inline copy of
        # the same expression — one question in two places, which left the negative control that
        # reverses it able to reach only one of them. `session_id` on the entry rather than its
        # status, because `lost`, `failed`, `discarded`, `merged` and `deferred` are all keys a
        # session has held and the field survives every one of them.
        # **A review a session has been linked to is read and never written to either, and that
        # is a harder rule than the ledger's.** Review Desk moves an unstarted request's head and
        # starts a NEW ROUND once a session is linked — measured at review-desk 2180224: link a
        # session, open on a new commit, and the answer is `created: true`, round 2, which
        # `work list` then offers as a request of its own. The ledger status catches the ordinary
        # case (a live session is not recorded for at all), but `lost`, `failed`, `merged` and
        # `deferred` are all keys a session HAS held, and on those a push would have the poller
        # spending a round nobody asked for. The replacement worker spends it when it starts,
        # deliberately, which is whose job it is. `session_id` on the review is the fact, so the
        # fact is what this reads rather than inferring it from a status.
        #
        # **What `linked` cannot see, and it is review-desk's to close.** That store refuses to
        # move a round that holds a brief, a finding, a draft, a layer past `pending` or round
        # commits -- "started" is wider than "a session is linked" -- and `review find`'s row
        # carries none of those. So in the window where a session has written a brief and not
        # yet called `review link --session`, on a review this instance has no ledger entry
        # for, a push can still have this poller start a round. Narrowing it needs `started` on
        # the row rather than a guess from here, which is asked of DEV-945's other half.
        #
        # **A dismissal THIS POLLER HAS READ is never written to again**, whatever the author
        # pushes to the pull request. The claim is deliberately that narrow: `dismissed` is
        # learned by the read below, so a push that lands before the first read — or after the
        # poll state is lost — is recorded, and `review open`'s own answer is what then reports
        # the dismissal. One write, once, and nothing after it. `review open` on a new commit
        # would move the dismissed review's head — Review Desk allows it, and a push is not the developer
        # changing their mind — but it WRITES, which moves `last_activity_at` on a row somebody
        # said to leave alone. That is the same harm the prune above keeps a dismissal to avoid,
        # and it arrived here by the head test running first. The record goes on naming the
        # commit Review Desk was TOLD, so a restore puts the two out of step and the very next
        # tick moves it, which is where moving it belongs.
        # **A head that moved is only followed on a build that can MOVE one.** The move and
        # `--ledger` landed in the same review-desk commit (0e0bf1b), so a build that refuses
        # the flag is a build where `review open` on a new commit creates a new ROUND instead —
        # measured against the installed 0.1.0: `created: true`, round 2, a second row for one
        # request, which is the "two unstarted reviews for one request is wrong" the other half
        # was written to prevent. `old` is set on the retry path and remembered, so such a build
        # records a request once and then leaves it alone: exactly the behaviour that preceded
        # this branch, which is what every other degradation here falls back to.
        # **The store's own judgement of "started", preferred over this file's guess.** DEV-954's
        # field; `round_started` carries why it is wider than `linked` and why it wins in both
        # directions.
        started = round_started(held, entry)
        # Whether a session this instance dispatched is on this key RIGHT NOW. Today's code never
        # recorded for such a key at all — the caller's gate was `status not in ALIVE` — and
        # DEV-962 is what reverses that: a push to a live, unposted review is the thing the
        # poller now has to tell Review Desk about, because moving the head is what stops a
        # round being spent and `action: head_moved` is the only signal that says who to wake.
        alive = entry.get("status") in ALIVE
        writing = (looked and not self.record_stopped and not held.get("dismissed")
                   and not (held.get("old") and held.get("head"))
                   and not same_commit(held.get("head"), head))
        # **The probe, asked only when there is something to write AND something to lose.** A
        # round nobody has begun moves on every build that has `--ledger`, so the question only
        # arises for a started round or a key a session holds — and asking it there costs one
        # `review open --help` per tick, where asking it unconditionally would cost one on every
        # instance that has Review Desk and no pushes.
        #
        # **On a build without the contract this is exactly today's behaviour**, and that is the
        # claim worth checking rather than trusting: `started` false and not `alive` is the
        # unstarted request today's code moved; anything else is the request today's code left
        # alone. So a legacy build writes what it wrote before DEV-962 and spends no round.
        # **Asked whenever there is anything to write, and that is wider than it needs to be for
        # the guard alone.** The guard below only matters for a started or live review, but
        # `--diff-unchanged` must never be passed to a build that has never heard of it — clap
        # refuses the whole call, and the retry below it is `--ledger`'s, which would drop the
        # wrong flag and refuse again. One `review open --help` per tick answers both questions,
        # so there is nothing to save by asking only one of them.
        modern = self.open_contract_held(rd, repo, every) if writing else False
        if writing and not modern and (started or alive):
            # A build without the contract opens round N+1 for a started round's new head, which
            # is the harm. This is today's behaviour exactly: the request is left alone.
            writing = False
        # **Whether to assert that the pull request's own diff has not changed.** Only with a
        # commit to compare against, only on a build that has the flag, and only when the
        # fingerprint of the pull request's own files is byte-identical to the one taken at that
        # commit. `pr_diff_digest` refuses on truncation, on a file it cannot fingerprint and on
        # a `gh` that failed, and every refusal omits the flag — which moves the head and wakes
        # a session that need not have woken. That is the cheap failure; the expensive one is a
        # change of the maintainer's that nothing told them about.
        # Computed once for the whole of this key's tick, and read twice: here, to decide the
        # flag, and below, to be recorded against the commit it was taken at. `pr_diff_digest`
        # caches per `(repo, number)` so the second read costs nothing.
        digest = self.pr_diff_digest(repo, number) if writing and modern else None
        unchanged = bool(digest and held.get("head")
                         and self.diff_unchanged(repo, number, held))
        payload, action = None, None
        if writing:
            payload = self.open_request(rd, key, repo, number, head, title, every,
                                        diff_unchanged=unchanged)
            review = review_of(payload)
        elif rid is not None and not alive and not self.read_stopped and self.due(asked, every):
            review = self.read_request(rd, key, rid, every, repo)
            if review is None and not self.read_unsupported:
                # **The window is not spent on a read that did not happen.** `due` writes its
                # marker when it is evaluated, so a Review Desk broken for one tick would
                # otherwise put the next read a whole `reemit_after_secs` away — and a
                # dismissal made in between would go on being dispatched for that long. Cleared
                # here, the next tick asks again, which is what makes "an install you fix is
                # used on the very next poll" true of this branch as well as the other.
                #
                # Not when `read_stopped` is set, though: that read DID happen and answered that
                # this build has no `review show` to run. Clearing the window there would ask
                # again every tick, for every recorded request, for ever.
                self.state["emitted"].pop(asked, None)
        else:
            return None, None
        if review is None:
            # Nothing was learned — absent, broken, refused, or a review that is gone. What was
            # already recorded stands, including a dismissal: a Review Desk that cannot be
            # reached is not the developer changing their mind.
            return None, None
        # **Read only once there is a review to read it beside**, which is the ordering a review
        # of this branch fixed: it ran before the guard above, so a `review open` answering with
        # JSON that parses and is not an object — already reported as broken, already answered
        # `None` — reached the derive path with no document at all and raised an AttributeError
        # in the middle of the tick. That is the exact shape `review_of` exists to stop, reached
        # through a second door.
        if writing:
            action = self.open_action(rd, repo, payload, every)
        # The commit this record is compared against next tick: GitHub's after a WRITE, and
        # after a read the one Review Desk is holding — which is the record's own if there is
        # one and the answer's otherwise. GitHub's commit is the one thing it must not be on
        # this path: the read became reachable with no prior record in the commit before this
        # one, and storing GitHub's head there told every later tick the request was already
        # recorded at a commit Review Desk had never been given, so it was never written again.
        # Safe to store either spelling because `same_commit` normalises the comparison.
        self.remember(key, review,
                      head if writing else (held.get("head") or review.get("head_sha") or head),
                      old=self.record_old or bool(held.get("old")),
                      # **The commit it was taken at travels with it**, which is what makes a
                      # stale digest unusable rather than dangerous: `diff_unchanged` refuses
                      # unless the digest's own head is the one the record names, so a record
                      # whose head some other path wrote cannot have an old digest read against
                      # it. Carried forward untouched when this tick computed none, because a
                      # digest taken at a commit is still true of that commit.
                      diff=({"head": head, "digest": digest} if digest else held.get("diff")))
        # **The action, handed back rather than kept.** It is a fact about ONE call and not about
        # the record, so remembering it would be the leak `record_old` was found to be — a tick
        # that records nothing would answer with the last tick's action for ever. The caller has
        # the pull request's title, url and author, which the wake event needs and this function
        # was never given; and the caller is where the decision not to emit a `review_request`
        # for a moved head belongs, beside the decision to emit one.
        if action != "head_moved":
            return action, None
        # Review Desk's own word for it where the answer gave one — the store normalises what it
        # holds, and `same_commit` is what every comparison of these two goes through — and this
        # record's previous commit otherwise, which is the only answer a build that derives its
        # action can give.
        moved_from = payload.get("head_moved_from") if isinstance(payload, dict) else None
        return action, (moved_from or was)

    def head_moved(self, rd: dict, cfg: dict, key: str, repo: str, pr: dict, entry: dict,
                   was: str | None, every: int) -> None:
        """A push to a pull request whose review is unposted: wake the session, dispatch nobody.

        **This is DEV-962 item 5, and the event is the whole of it.** Review Desk moved the
        round's head; no round was spent and none is to be. So the Dispatcher is told three
        things and asked for one: the review is the SAME review on the SAME round, the commit has
        moved from one named commit to another, and here is the session to say so to.

        **It carries no `backlog` and is not a `review_request`**, deliberately. A request is an
        offer of work and this is not one — the work is already claimed, by the session named on
        it. The Dispatcher's one job is a SendMessage, which is the mechanism
        `review_rerequested` already uses and the only way it has of speaking to a worker.

        **`session_live` is this file's own judgement and is never Review Desk's.** That store
        refuses to judge it and says so; `review_desk_live` reads the two things this instance
        owns — its ledger and allele's state file — and `null` means allele's file could not be
        read at all, which SKILL.md routes as "read the pull request before you dispatch
        anything", exactly as it routes a `pr_state` of null.

        **Once per move, not once per tick.** The mark carries both commits, so a second push
        says itself again and the same push does not. That is the one rate limit here that is a
        correctness rule rather than a courtesy: a wake repeated every fifteen minutes is a
        worker re-reading the same delta every fifteen minutes.

        **The worker very likely hears the push first, from its own watcher.** `Watcher.pull_request`
        emits `pr_pushed` on the same commit change, and `workers/review.md` already tells the
        worker what to do with it. That overlap is accepted rather than engineered away, on the
        same reasoning `review_cleared` states about a merge: two processes watching one pull
        request will sometimes both speak, and the answer is to relay whichever reached you once
        rather than to make either of them silent. What this event carries that `pr_pushed`
        cannot is the Review Desk half — the round did not change — and the fallback when the
        session is gone.
        """
        held = self.state["recorded"].get(key) or {}
        # The record first and this instance's ledger second, which is `record_request`'s own
        # order. Spelled over two statements rather than one `or` so that the single-line form
        # in `record_request` stays a unique anchor for the negative control that reverses it —
        # a `sed` that matched two lines would turn one control into two copies of itself.
        rid = review_id(held.get("review"))
        if rid is None:
            rid = review_id(entry.get("review_desk_id"))
        head = pr.get("headRefOid")
        if not self.due(f"review_desk|head_moved|{key}|{was}|{head}", every):
            return
        try:
            # Cached per tick, like `pr_states`: a page can carry several moves and allele's
            # state file cannot change inside a tick. `review_desk` reads the same file in the
            # same tick and keeps its own; a shared cache between two sections that fail
            # differently would be one more thing to reason about for one saved file read.
            if self.allele_live is None:
                self.allele_live = allele_state(cfg)[0]
            alive, _ = session_held(cfg, self.allele_live, entry)
        except Exception:
            # Unknown, and said as unknown. Guessing `False` would offer a replacement for a
            # session that is sitting there — two workers on one review, which is the one thing
            # item 5 forbids — and guessing `True` would leave a moved head with nobody reading
            # it. `None` is the honest third answer and SKILL.md has a row for it.
            alive = None
        emit("review_head_moved", key=key, repo=repo, number=pr["number"],
             title=pr.get("title"), url=pr.get("url"),
             author=(pr.get("author") or {}).get("login"),
             previous=was, current=head, round=held.get("round"),
             review_desk_id=rid, review=review_desk_link(rd, rid),
             ledger_status=entry.get("status"), session_id=entry.get("session_id"),
             session_name=entry.get("session_name"), reply_to=entry.get("reply_to"),
             session_live=alive)

    def diff_unchanged(self, repo: str, number: int, held: dict) -> bool:
        """Is the pull request's own diff against its base the same as it was at the old head?

        **This is the whole of DEV-962 item 6, and the conservative direction is the only one
        that is safe.** Review Desk reads neither git nor GitHub — it takes this file's word for
        it — so a wrong "unchanged" is a change of the maintainer's that nothing woke anybody for, and
        a wrong "changed" is one session reading a delta that turns out to be empty. The second
        costs a wake. Every uncertainty therefore answers False.

        False whenever: either digest could not be computed, the stored digest was taken at a
        different commit from the one the record names, or they simply differ. The commit check
        is not pedantry — the digest is stored beside the head it was taken at precisely so that
        a record whose head was written by some other path cannot have a stale digest read
        against it.
        """
        was = held.get("diff")
        if not isinstance(was, dict) or not same_commit(was.get("head"), held.get("head")):
            return False
        now = self.pr_diff_digest(repo, number)
        if now is None or not was.get("digest"):
            return False
        return bool(now == was["digest"])

    def open_action(self, rd: dict, repo: str, payload, every: int) -> str | None:
        """What `review open` says it DID, from DEV-962's `action`. `None` when it did not say.

        **`created` is no longer the question.** A head that moved and a head that did not both
        answer `created: false`, and the ticket is the difference between them: one wakes the
        session already on the review and the other does nothing at all. So `action` is read, and
        a build that does not offer it gets a derived answer rather than a guess — `created` and
        `head_moved_from` between them still separate three of the four cases, and the fourth
        (`diff_unchanged`) cannot arise on a build that has no flag to ask for it.

        An `action` this file has never heard of is **not** derived around. It is said once and
        answered `None`, which the caller reads as "nothing to wake anybody for" — the same line
        `unknown_kind` takes about a work kind, and for the same reason: a dispatch invented for
        a word nobody here has read is worse than a dispatch not made.
        """
        if not isinstance(payload, dict):
            return None
        action = payload.get("action")
        if action is None:
            # Derived, and only ever into the three a pre-DEV-962 build can produce. `created` is
            # its own answer; a `head_moved_from` is a move; and `created: false` with no move is
            # the same commit back again. `diff_unchanged` cannot arise here: it needs a flag
            # such a build has no name for.
            if payload.get("created"):
                return "created"
            return "head_moved" if payload.get("head_moved_from") else "unchanged"
        if action not in REVIEW_DESK_ACTIONS:
            if self.due(f"review_desk|unknown_action|{action}", every):
                emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                     command=rd["command"], repo=repo, call="review open",
                     detail=f"{rd.get('command')} review open answered with an action this "
                            f"plugin has never heard of: {str(action)[:40]}. Nothing was woken "
                            f"and nothing is blocked — the review is recorded and the Dispatcher "
                            f"is told nothing about it. Review Desk is ahead of the Locus "
                            f"plugin; the fix is a Locus change.")
            return None
        # **`started` is on this same answer** — review-desk's own addition of 13 October 2026,
        # made for this branch: on a move the caller has to know whether to wake a session or
        # dispatch one, and a second call to learn it is a second thing that can fail in between.
        # It needs no handling here, because `remember` reads it off the review object this
        # document carries, which IS the open's answer. Said rather than left implicit, because
        # the first version of this function copied it onto the record by hand and that write was
        # dead the moment `remember` learned the field.
        return action

    def remember(self, key: str, review: dict, head: str, old: bool = False,
                 diff: dict | None = None) -> dict:
        """Write what one Review Desk answer says about a request into the poll state.

        One place, because three callers answer the same question — `review find` before the
        first write, `review open` after a write, `review show` on the dismissal read — and
        three copies of this dict would be three chances for them to disagree about what a
        record holds.
        """
        held = {
            # The commit this record is to be compared against next tick. The caller decides
            # which one that is: after a WRITE it is the commit GitHub named, and after a read
            # it is the one Review Desk was told before — a dismissed row is not moved, so
            # recording the commit GitHub is showing would claim a head the store does not hold
            # and no restore would ever move it.
            #
            # **Either spelling is safe, and the CALLER picks which.** Review Desk normalises
            # what it is given — `normalise::head_sha` trims and lower-cases — so a record
            # holding its echo and a record holding GitHub's own differ in case, and this value
            # is consumed only by `same_commit`, which normalises both sides. That is what makes
            # the choice the caller's: GitHub's commit after a write, because that is what was
            # written; Review Desk's after a read, because a read must not claim a commit the
            # store was never given.
            #
            # **This paragraph used to say the opposite** — GitHub's spelling wherever there is a
            # choice — and justified it with the churn `same_commit` now prevents, while both
            # callers did the other thing. A future editor trusting it over the call sites would
            # restore GitHub's head on the read path and with it the bug the commit before this
            # one fixed: a record claiming a commit Review Desk never held, so the request reads
            # as already recorded and is never written again.
            "head": head,
            "review": review.get("id"),
            # `dismissed_at` is the fact and the reason is for the reader, so they are kept
            # apart: a build older than migration 16 has neither key, which reads as not
            # dismissed, which is exactly how this behaved before dismissal existed.
            "dismissed": bool(review.get("dismissed_at")),
            "reason": review.get("dismissed_reason"),
            # Whether a session has been linked to it, which is what makes a push the next ROUND
            # rather than a move. Read, never written: `review link --session` is the
            # worker's, and it covers what this instance's ledger cannot know — a review opened
            # from the dashboard, or one a session linked itself to without this dispatcher
            # claiming it.
            "session": review.get("session_id"),
            # The store's own judgement of whether anybody has begun anything on this round —
            # DEV-954's field, which is wider than "a session is linked" by four more facts a
            # caller cannot see. `None` on a build that does not offer it, which `round_started`
            # reads as "nothing was said" and answers from the ledger instead. **Not defaulted
            # to False**: a missing field and a round nobody has started must not be one value,
            # because the first means fall back and the second means a move is safe.
            "started": review.get("started") if isinstance(review.get("started"), bool) else None,
            # Why this pull request is out of play, as the store holds it: `draft`, `withdrawn`,
            # or None for in play. **Read rather than inferred**, which is what makes it cheap:
            # Review Desk puts the field on every review object it emits — `review find`'s rows
            # and `review show`'s review as well as `review open`'s — so the look the next tick
            # makes anyway sees it, and nothing here has to track a decision of the developer's.
            # Measured by review-desk's own author, 13 October 2026:
            # `{"out_of_play":"draft","out_of_play_at":1791888255}`.
            #
            # **It DOES survive the prune, in the same clause as a dismissal**, and an earlier
            # version of this paragraph said it did not have to. That was wrong twice over: a key
            # taken out of play has by definition just left `present`, so the field was discarded
            # on the tick it was written — and the look it was relying on is skipped whenever
            # `look_stopped` or `record_stopped` is set, so one transient broken `review find` on
            # the return tick left the review out of play while the poller went on offering the
            # key. Found in review of this branch. **Restoring the prune re-opens that**, which
            # is the same warning the `closed` flag's paragraph carries about itself.
            #
            # **A successful `review open` is never read as a return**, and that is the one trap
            # here: an open on an out-of-play pull request SUCCEEDS, and a round it creates
            # inherits both the reason and the original time. `review in-play` is the only thing
            # that clears it, so the field is the fact and the open's exit code is not.
            "out_of_play": review.get("out_of_play"),
            # Which round the review is ON. Recorded because a wake has to say it: "still round
            # 1, updated for the new head" is the sentence DEV-962 is about, and a message that
            # cannot name the round reads exactly like the round-2 notice it replaces. A move
            # leaves it alone by the contract's own wording, so the number a move records is the
            # number that was there.
            "round": review.get("round"),
            # Whether the build that answered has no `--ledger`, and so no move either. Kept on
            # the record rather than on the Poller because it is a fact about the install this
            # KEY was recorded against, and a tick that records nothing should not forget it.
            "old": old,
            # `{"head": <the commit>, "digest": <sha256>}`, or None. The fingerprint of the pull
            # request's own diff against its base, and the commit it was taken at. See
            # `pr_diff_digest` for what it is a fingerprint OF and `diff_unchanged` for why the
            # commit has to travel with it. **The caller decides**, exactly as it decides the
            # head: a write records the digest it just took, and every other path carries
            # forward whatever was there.
            "diff": diff,
        }
        self.state["recorded"][key] = held
        return held

    def open_request(self, rd: dict, key: str, repo: str, number: int, head: str,
                     title: str | None, every: int,
                     diff_unchanged: bool = False) -> dict | None:
        """`review open`: the request, written. Returns the DOCUMENT, or None if it was not.

        **The document and not the review**, from DEV-962: `action` is a sibling of `review` in
        the answer, not a field inside it, and `created: false` no longer distinguishes a head
        that moved from a head that did not. A caller that got only the review would be reading
        the one fact this command now exists to report out of the one place it is not. Callers
        that want the review say `review_of(...)` over what comes back, which they have to do
        anyway — `review_of` is the type check that stops a strange build turning a `.get` into
        an `AttributeError` in the middle of a poll tick.

        `diff_unchanged` is the CALLER's assertion that the pull request's own diff against its
        base has not changed — see `pr_diff_digest` for how that is established, and the contract
        for what Review Desk does with it: no round, no head move, no sign-off withdrawn, and
        `action: diff_unchanged`. **Passed only on a build that has the flag**, because an older
        one reads it as an argument it has never heard of and refuses the whole call — and the
        retry below is `--ledger`'s, which would then drop the wrong flag and refuse again.
        """
        # Canonical here as well. This one the store normalises for itself, so it is the same
        # row either way — but two calls about one pull request spelling it two ways is the
        # inconsistency the bug above grew in, and the cost of consistency is nothing.
        facts = ["review", "open", "--repo", canonical_repo(repo), "--pr", str(number),
                 "--head", head]
        if title:
            # `--title=<value>`, ONE argument, because a pull request may legitimately be called
            # `-fix the thing` and clap reads a separate value beginning with `-` as a flag it
            # has never heard of. Measured against review-desk 82c0a09: `--title "-fix the
            # thing"` is refused with `usage: error: unexpected argument '-f' found`, which this
            # file would then read as "this build has never heard of `--ledger`", retry without
            # the flag, fail identically, and report a refusal — for every tick that pull
            # request stayed open. `--title=-fix the thing` is accepted and stored verbatim.
            facts.append(f"--title={title}")
        if diff_unchanged:
            # A flag with no value, so none of `--title`'s hyphen trouble applies to it. Appended
            # after the title and before `--ledger` only so that `rd.open.argv` reads in a stable
            # order for an assertion; clap does not care.
            facts.append(REVIEW_DESK_DIFF_FLAG)
        state, payload, detail = review_desk_run(rd, *facts, "--ledger", key, "--json")
        retried = False
        if state == "refused" and review_desk_unknown(detail):
            # An older Review Desk: it has `review open` and has never heard of `--ledger`. The
            # request is still worth recording without it — the worker writes the ledger id with
            # `review link` when it starts, which is how it reached the record before DEV-945 —
            # so it is retried ONCE, without the flag, and never again. A second refusal is a
            # refusal about something else and is left alone.
            state, payload, detail = review_desk_run(rd, *facts, "--json")
            # Remembered only if it ANSWERS, below. Set here, it was a guess: `review_desk_unknown`
            # is a substring test over a detail that can be raw stderr, so a usage-shaped refusal
            # about something else would have stamped the build `old` — and `old` is what stops a
            # head ever being followed again. A retry that succeeds without the flag is the
            # evidence the refusal was about the flag.
            retried = True
        if state in ("absent", "broken"):
            # One install answers for every request, so there is nothing to learn from asking
            # again this tick — and a great deal to lose: at a 30s timeout, a hung binary asked
            # once per request is one stalled tick per page of requests. Asked once, it costs
            # what the `review_desk` section's own call already costs.
            self.record_stopped = True
            if state == "absent":
                # Nothing on this install can be asked anything, reads included — the same rule
                # `find_request` and `read_request` apply where they meet it.
                self.read_stopped = True
            # Kept, not said: `record_unreachable` says it at the end of `review_requests`, and
            # carries the repository this was met on because SKILL.md tells the Dispatcher to
            # name it.
            self.note_broken("review open", state, detail, repo)
            return None
        if state != "ok":
            # A refusal about THIS request rather than about the install, so the rest of the page
            # is still recorded and nothing is remembered: the next tick tries it again.
            #
            # **And it is said, once per reason per `reemit_after_secs`.** This is the one
            # outcome on this path that no other voice covers: the `review_desk` pass reports
            # absent, broken and too-old, and a refusal of a recording is none of those. A
            # refusal that repeats records nothing at all, while `work list` goes on answering
            # `ok` with an empty list — so the Reviews page would read "no requests came in",
            # which is the exact sentence DEV-945 exists to stop being unanswerable.
            #
            # **Rate limited per REPOSITORY, and the pull request it names is one example rather
            # than the extent of it.** A refusal is almost never about one request — a store that
            # does not know `acme/portal` refuses every request in it — and the first draft of
            # this keyed the limit on the refusal's own message, which names the request, so
            # forty silently-unrecorded requests were reported as one. `review_desk_unknown_kind`
            # already had this shape and says so in SKILL.md; this now says it too.
            if self.due(f"review_desk|record_refused|{repo}", every):
                emit("review_desk_unavailable", state="refused", mode=rd["mode"],
                     command=rd["command"], repo=repo, number=number, call="review open",
                     detail=detail, example=True)
            return None
        if retried:
            # The retry answered, so the flag's claim is now evidenced rather than inferred: this
            # build has no `--ledger`, and therefore no move either — the two landed together.
            self.record_old = True
        if review_of(payload) is None:
            # **Exit 0 with an answer this file cannot read is BROKEN, not nothing.**
            # `review_desk_work` calls the same shape "too old to use" and so does this, and the
            # reason it cannot be passed over quietly is what happens next: nothing is recorded,
            # so the commit never matches, so `writing` is true again on the following tick and
            # on every tick after it — one WRITE per request per tick, for ever, which is the
            # churn this whole path is arranged around. Found in review; the test that covered
            # this shape ran one tick, which is exactly how it passed.
            self.record_stopped = True
            detail = (f"{rd.get('command')} review open exited 0 with an answer carrying no "
                      f"review — too old to use")
            # Said here and not through `record_broken`, which is the carrier for a failure that
            # has no repository to name. This one has one, and two carriers for one fault is two
            # lines about it.
            if self.due(f"review_desk|record_unreadable|{repo}", every):
                emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                     command=rd["command"], repo=repo, call="review open", detail=detail)
            # None rather than the document, so every caller's `isinstance` test still reads
            # "nothing was learned" for this shape. The guard above has already said it.
            return None
        return payload if isinstance(payload, dict) else None

    def find_request(self, rd: dict, repo: str, number: int, every: int):
        """`review find`: the newest round Review Desk holds for a pull request.

        Returns the newest round, `None` for "this pull request has no review" — which is the
        ordinary case and means "write, and create it" — and the string `"refused"` for "this
        pull request could not be looked at", which means write nothing.

        **A read that exists so the first write is not blind.** It answers newest round first —
        measured at review-desk 82c0a09, with dismissed rounds included, which is what is
        wanted: the newest round is the row `review open` would act on, so it is the row whose
        head, session and dismissal decide whether writing to it is safe.

        None for a pull request with no review at all, which is the ordinary case and means
        "write, and create it". A failure stops RECORDING for the tick rather than only reading:
        this call is part of the write path, the install answers the same way for every request,
        and a write nobody could look at first is the thing this exists to prevent.
        """
        state, payload, detail = find_rounds(rd, repo, number)
        if state in ("absent", "broken"):
            self.record_stopped = True
            if state == "absent":
                # Nothing on this install can be asked anything, reads included.
                self.read_stopped = True
            self.note_broken("review find", state, detail, repo)
            return None
        if state == "refused" and review_desk_unknown(detail):
            # **A build that has never heard of `review find`, which must not take the feature
            # with it.** Looking first is a guard against spending a round on a review somebody
            # else opened; recording at all is the ticket. So this one degrades to the behaviour
            # that preceded the look — write, and accept the narrow risk — rather than stopping,
            # which on such a build would record nothing, for ever, silently. It is said once so
            # that "the look is unavailable here" is a fact somebody can read, and `look_stopped`
            # keeps it to one call a tick instead of one per request.
            #
            # Found by review: the first version stopped recording on any non-`ok`, which also
            # made `open_request`'s `--ledger` retry unreachable on exactly the older builds it
            # was written for.
            self.look_stopped = True
            if self.due("review_desk|look_unsupported", every):
                emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                     command=rd["command"], repo=repo, call="review find",
                     detail=f"{rd.get('command')} has no `review find`, so a request is recorded "
                            f"without looking at the review first: {detail[:120]}")
            return None
        if state != "ok":
            # A refusal about THIS pull request — a repository the store does not know, a
            # validation this file has not met. Nothing is written to it, because the look is
            # what makes a write safe and this one did not happen; the rest of the page is
            # unaffected, and it is said once per repository exactly as a refused recording is.
            if self.due(f"review_desk|look_refused|{repo}", every):
                emit("review_desk_unavailable", state="refused", mode=rd["mode"],
                     command=rd["command"], repo=repo, number=number, call="review find",
                     detail=detail, example=True)
            return "refused"
        rounds = (payload or {}).get("reviews") if isinstance(payload, dict) else None
        if not isinstance(rounds, list):
            self.record_stopped = True
            detail = (f"{rd.get('command')} review find exited 0 with an answer carrying no "
                      f"rounds — too old to use")
            self.note_broken("review find", "broken", detail, repo)
            return None
        newest = rounds[0] if rounds else None
        if rounds and not isinstance(newest, dict):
            # **A non-empty list whose newest round is not an object is BROKEN, not "none"**, and
            # the difference became load-bearing with DEV-959's recording carve-out: that reads a
            # clean `None` as "the store holds no review of this pull request" and writes one, so
            # falling through to `None` here is a `review open` against a pull request the store
            # DOES hold a review of — the round-on-a-shipped-pull-request write the look exists
            # to prevent. `open_request` already takes this line about its own unreadable exit-0
            # answer: "exit 0 with an answer this file cannot read is BROKEN, not nothing."
            self.record_stopped = True
            detail = (f"{rd.get('command')} review find exited 0 with a round this file cannot "
                      f"read — too old to use")
            self.note_broken("review find", "broken", detail, repo)
            return None
        return newest

    def read_request(self, rd: dict, key: str, rid, every: int, repo: str) -> dict | None:
        """`review show`: whether the developer has dismissed a request already recorded.

        **A read, deliberately, and not another `review open`.** Opening again would answer the
        same question — the review comes back either way — but it WRITES, and a write every
        fifteen minutes on a request nobody has started is the `last_activity_at` problem the
        once-per-commit rule above exists to avoid. Nothing in Review Desk moves on a read.

        A review that is GONE — and only that refusal, `not_found` and no other — is forgotten
        rather than remembered as missing: the developer deleted a review that never started,
        which they may only do while it never started, and the next tick records the request
        again from GitHub. That is the intended shape rather
        than a hole in it — delete is for a row that should not exist, and the way to tell this
        poller to leave a real request alone is to dismiss it.
        """
        if not isinstance(rid, int):
            return None
        state, payload, detail = review_desk_run(rd, "review", "show", "--review", str(rid),
                                                 "--json")
        if state in ("absent", "broken"):
            # **A broken READ stops reading and nothing else.** It used to stop recording too,
            # which contradicted the one argument this path rests on: a Review Desk can fail a
            # write while answering a read, and the other way round. One recorded key whose
            # `review show` timed out would otherwise leave every NEW request on the page
            # unrecorded — the gap DEV-945 exists to close — and the notice would name the
            # wrong command. `absent` is different: nothing on that install can be asked
            # anything, so it stops both.
            self.read_stopped = True
            if state == "absent":
                self.record_stopped = True
            self.note_broken("review show", state, detail, repo)
            return None
        if state == "refused":
            if review_desk_unknown(detail):
                # A build with no `review show` to run, which is a different fact from a review
                # that is gone and must not be read as one. Forgetting the record here would
                # send every following tick back to `review open`, and that WRITES: an older
                # Review Desk would be given the `last_activity_at` churn this whole path is
                # arranged to avoid. Nothing is learned and nothing is forgotten.
                #
                # And nothing else is asked this tick. The answer is about the BUILD rather than
                # about this review, so asking once per recorded request would be one subprocess
                # per request per tick, for ever, for an answer that cannot change until the
                # install does. Recording itself carries on: this build opens reviews perfectly
                # well, which is why `record_stopped` is the wrong flag for it.
                self.read_stopped = True
                self.read_unsupported = True
                # **And it is said, which it was not.** This is the one "too old to use" in the
                # file that was silent, and what it costs is not nothing: on such a build the
                # dismissal guard never learns anything, so a review the developer dismissed is
                # offered for dispatch every `reemit_after_secs` with no line anywhere saying
                # why. Said once, through the same event and the same mark shape as the others.
                if self.due("review_desk|read_unsupported", every):
                    emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                         command=rd["command"], repo=repo, call="review show",
                         detail=f"{rd.get('command')} has no `review show`, so a dismissal "
                                f"cannot be read and a dismissed review may be dispatched: "
                                f"{detail[:120]}")
                return None
            if review_desk_missing(detail):
                self.state["recorded"].pop(key, None)
                return None
            # Any other refusal is not a review that is gone — a locked database, a validation
            # this file has not met — and forgetting the record for one would send the next tick
            # to `review open`, which writes, possibly on a dismissed row. `review_desk_run`
            # says an unknown review id is the only refusal this file asks for on purpose, so
            # the rest are nothing learned and nothing forgotten.
            return None
        review = review_of(payload)
        if review is None:
            # **Exit 0 with an answer this file cannot read is BROKEN here too.** The write path
            # grew this guard a pass earlier and the read path did not, which is the asymmetry a
            # review of this branch found: without it, `review show` answering `[]` or
            # `{"review": null}` read as "nothing learned", the window was cleared, and the next
            # tick asked again — one subprocess per recorded request per tick, for ever, with
            # the dismissal guard silently dead and nothing said. `read_stopped` is the right
            # flag: such a build still records, and it is the reading it cannot do.
            self.read_stopped = True
            self.read_unsupported = True
            detail = (f"{rd.get('command')} review show exited 0 with an answer carrying no "
                      f"review — too old to use")
            if self.due("review_desk|read_unreadable", every):
                emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                     command=rd["command"], repo=repo, call="review show", detail=detail)
        return review

    def dismissed_request(self, rd: dict, key: str, repo: str, pr: dict) -> bool:
        """Has the developer dismissed this request's review? Says so once if they have.

        **A dismissal is a decision, and the only one of the developer's decisions that reaches
        this file as a reason not to act.** Review Desk's own list already leaves a dismissed
        review out, so nothing arrives from that source either; this is the GitHub source being
        told the same thing, because GitHub goes on requesting the review whatever Review Desk
        holds — dismissing is not withdrawing.

        Said once per request and per review, not once per tick: the Dispatcher is told why it
        is not dispatching a request it can see, and then left alone about it. The mark is
        cleared the moment the review is not dismissed, so a RESTORE followed by a second
        dismissal is said again — it is a new decision about the same request.

        Nothing here dismisses, restores or deletes anything, and there is no command that
        could: Review Desk's dismissal is the dashboard's API and has no command-line path at
        all. The developer's decision is read here and nowhere made.
        """
        held = self.state["recorded"].get(key) or {}
        mark = f"review_dismissed|{key}|{held.get('review')}"
        if not held.get("dismissed"):
            self.state["once"].pop(mark, None)
            return False
        if self.once(mark):
            emit("review_dismissed", key=key, repo=repo, number=pr["number"],
                 review_desk_id=held.get("review"), reason=held.get("reason"),
                 review=review_desk_link(rd, held.get("review")),
                 title=pr.get("title"), url=pr.get("url"))
        return True

    def request_closed(self, rd: dict, recording: bool, key: str, repo: str, pr: dict,
                       state: str, entry: dict, every: int) -> None:
        """Record a never-reviewed request, and say once that its pull request is over.

        **The drop must not be the only silent one in this poller, and it was.** Every other
        refusal to act here is said once with a reason: `source_empty` for a disbelieved
        emptiness and for a truncation, `review_dismissed` for the developer's own decision,
        `review_desk_unavailable` for a refused recording, `review_desk_unknown_kind` for a kind
        this file cannot place. The argument is written out at `unknown_kind`: a dropped item is
        only ever findable where something says its name, and DEV-934's whole lesson is that
        `nits_to_ticket` "reached nobody and said nothing about itself" because there was no line
        anywhere to grep for. A request the Dispatcher can SEE on GitHub, dropped in silence, is
        that failure with a merge in front of it.

        **And record the one request that is worth recording, which is a narrowing of the
        ticket rather than a reading of it.** DEV-959 first said to record no request at all for
        a merged or closed pull request. The review of that commit objected that this deletes
        precisely the row DEV-945 exists to produce — the review that never happened — and that
        the two halves of the criterion are separable: "dispatches no worker" is the fix, and
        "records no request" buys nothing, because recording is a write to Review Desk and
        cannot start a session. The maintainer agreed and narrowed it, so:

          | What Review Desk holds for this pull request | What happens here |
          |---|---|
          | no review at all | `review open` — a FIRST review, which no round can be spent on |
          | a review, any state | nothing is written. A round on a shipped pull request is the harm |
          | it could not be asked | nothing is written, and the install is already being reported |

        **`find_request` answering `None` cleanly is what "no review at all" means**, and the
        distinction is load-bearing: that function returns `None` both for an empty `reviews`
        list and for an install it could not use, and writing on the second would be a blind
        write — the thing the look exists to prevent. The flags it sets on the broken paths
        (`record_stopped`, `look_stopped`) and the `"refused"` it returns for a per-pull-request
        refusal are the three other answers, so a clean `None` with neither flag set is the only
        one that means the store looked and held nothing.

        **No dismissal read, unlike `record_request`.** Nothing is dispatched from this row
        whatever the developer decided about it, so `review show` would cost one subprocess per
        tick to answer a question with no consequence.

        **The `recorded` entry this leaves is KEPT, and an earlier version of this paragraph said
        the opposite.** It said the prune at the end of `review_requests` drops it — the key is
        not in `present` — "and that is correct: the row is on the Reviews list now, which is
        where it is wanted". That was true for about an hour, and then the `closed` flag made the
        entry load-bearing: `request_spoken_for`'s fourth shape is its only reader, and it is
        what holds the recorded row out of dispatch for ever. **Restoring the prune re-opens
        that**, which is why this is written out rather than left to the prune's own comment —
        the review that caught it made exactly the point this file keeps making about itself, that
        a paragraph which used to be true is how a bug comes back.

        **The race, named rather than implied:** between the look and the write, a worker could
        open the same review. `review open` then finds it, and spends a round only if a session
        is linked to it — which would mean the pull request is being reviewed, which would mean
        this was not the never-reviewed case. Bounded, and it needs a dispatch inside one tick.

        **Said only where the clearance sweep will not say it.** A key held by a live session and
        carried over from a previous tick leaves `prs_present` and produces a `review_cleared`
        with `why_cleared`'s own live reason, which is the better event: it names the session and
        the Dispatcher offers the discard. This covers the three cases that sweep skips — a first
        tick, which has no `previous` to compare against; a key GitHub had not shown before; and
        a request no session ever held, which is the one the developer most wants to see.

        One line per key per `reemit_after_secs`, not per tick. Under the shipped query the row
        leaves the search within a tick or two and this fires once in total; under a query with
        no `is:open` the row is returned for ever, and the rate limit is what keeps that from
        being one line every five minutes until somebody edits the config.

        **Two marks, not one, and the first version used one for both jobs.** They answer
        different questions — "has the merge been said" and "is the recording due to be tried
        again" — and sharing a mark made the second cancel the first: a `broken` Review Desk
        cleared the window so the write could be retried, and the retry re-said the merge, every
        tick, for as long as the install stayed broken. That is the "one line per tick for ever"
        the `absent` case was narrowed out to avoid, arriving through the `broken` case instead,
        and unbounded under the very query the rate limit exists for. `record_if_never_reviewed`
        owns its own window now; this function owns only the line.
        """
        # **The mark is taken whichever way this goes, and that is what makes "once per key"
        # true across the two paths rather than only within each.** The tick the sweep speaks
        # on, `previous` still holds the key; the tick after, it does not — so without this the
        # blunter line followed the good one by one interval, every time, saying the same merge
        # again with less in it. `due` is both the question and the mark, which is why taking it
        # is a statement and not a side effect.
        said = f"{key}|review_request_closed"
        # **The recording is attempted whatever the ledger says, and the gate below is only
        # about the EVENT.** The first version skipped it for a live session, on the premise that
        # "that session opened the review on its way in" — which is the same shape of premise
        # `WORKER_ARMED` was added to this file to retire, and false for the same reason. No
        # ledger status establishes that `review open` has run: the Dispatcher writes `claimed`
        # before `allele_sessions_create`, `_common.md` step 2 writes `active` before the mode's
        # brief has done anything, and a session can die between either and its first command.
        # The only thing that knows is Review Desk, and asking it is what `find_request` does —
        # so the status is not consulted at all, and a review that exists is left alone on its
        # own evidence rather than on an inference about a session.
        rid = self.record_if_never_reviewed(rd, recording, key, repo, pr, every)
        # **The merge is said once, and a recording that lands late is said once more.** The
        # second clause is the whole reason this is not a bare `due`: a tick that could not reach
        # Review Desk emits `review_desk_id: null`, and when the retry finally writes the row
        # nobody would otherwise ever be told it reached the list. `rid` is non-None on exactly
        # the tick that wrote it and never again — `record_if_never_reviewed` returns early once
        # the record carries a review — so this is at most two lines per pull request, ever.
        if not self.due(said, every) and rid is None:
            return
        if entry.get("status") in ALIVE and key in (self.state["prs_present"] or {}):
            # The clearance sweep speaks for this one, and it speaks better: it names the
            # session so the Dispatcher can offer the discard. The recording above still ran.
            return
        emit("review_request_closed", key=key, repo=repo, number=pr["number"],
             title=pr.get("title"), url=pr.get("url"), pr_state=state,
             author=(pr.get("author") or {}).get("login"), review_desk_id=rid,
             review=review_desk_link(rd, rid),
             ledger_status=entry.get("status"), session_id=entry.get("session_id"))

    def note_broken(self, call: str, state: str, detail: str, repo: str) -> None:
        """Record that `call` could not be used, and COUNT it.

        One place, so the count cannot drift from the dict. `record_broken` is what
        `record_unreachable` reports from; the count beside it is what `broken_since` compares,
        and it exists because the dict alone cannot answer "did THIS attempt break".
        """
        self.record_broken[call] = (state, detail, repo)
        if state == "broken":
            self.broken_seq[call] = self.broken_seq.get(call, 0) + 1

    def broken_since(self) -> tuple:
        """How many BROKEN answers the two calls `record_if_never_reviewed` makes have given.

        Compared before and after that attempt, so the retry window is cleared for a failure the
        attempt itself caused and not for one another row on the page left in `record_broken` —
        which is reset per tick, not per key, and holds `review show` and every other call too.

        **A count rather than the set of names, and the difference is a premise this file should
        not have to hold.** A set answers "is this call broken", so a second row whose own attempt
        broke the SAME call saw no change and did not clear its window. That turned out to be
        unreachable — every path that marks these two calls broken also sets `record_stopped`,
        and the guard on it precedes the window, so a later row never takes a window to hold; a
        two-row tick against a broken install records both rows on the tick after, measured. But
        the correctness of the set version rested on an invariant two functions away, which is
        exactly the shape of premise this branch has now been caught by four times. A count is
        right whether or not that invariant holds, and costs one dict.

        `absent` is deliberately not counted. It is an answer, not a failure: under `auto` it is
        an instance without Review Desk, and retrying it would say the same thing every tick for
        ever on every such instance.
        """
        return tuple(self.broken_seq.get(call, 0)
                     for call in ("review find", "review open"))

    def record_if_never_reviewed(self, rd: dict, recording: bool, key: str, repo: str,
                                 pr: dict, every: int):
        """`review open` for a closed pull request Review Desk has never held a review of.

        Returns the review's id when one was written, and None every other time — which the
        event carries, so the Dispatcher can say whether the row reached the list or not.

        The four guards before the look are the cheap ones: Review Desk off or absent is not
        asked; a build with no `review find` is not asked either, because the first refused call
        of the tick established that for every row on the page and `find_request` says so in as
        many words; a row with no head commit cannot be opened at all (`review open` requires
        one); and a key this poller already has a review id for has been answered on an earlier
        tick.

        **Its own window, and it is cleared only when THIS attempt broke.** The first version
        shared `request_closed`'s mark and tested `record_broken` whole — a dict reset per TICK,
        not per key, holding every call every row on the page has failed. So a `review show` that
        broke while recording an open pull request cleared the window of a merged one three rows
        later, whose own look had answered cleanly, and re-said its merge every tick afterwards.
        The two calls this function makes are the only ones that can say anything about this
        attempt, so the before-and-after of just those two is what decides the retry.

        An install that is `absent` is not retried, and a build with no `review find` is not
        either: both have answered, which is the distinction `record_request` draws when it
        declines to clear its own window on `read_stopped`. `broken` is the one somebody can fix,
        and after they do the next tick records.
        """
        head = pr.get("headRefOid")
        if not recording or self.record_stopped or self.look_stopped or not head:
            return None
        window = f"{key}|review_request_record"
        if not self.due(window, every):
            return None
        held = self.state["recorded"].get(key) or {}
        if review_id(held.get("review")) is not None:
            return None
        # Per key, exactly as `record_request` resets it and for the same reason: `open_request`
        # sets it when a build refuses `--ledger`, and as a tick-wide flag it would leak onto
        # every key recorded after the one that set it.
        self.record_old = False
        before = self.broken_since()
        found = self.find_request(rd, repo, pr["number"], every)
        if found is None and not self.record_stopped and not self.look_stopped:
            # `review_of` over the DOCUMENT, because `open_request` hands back the whole answer
            # since DEV-962 — `action` is a sibling of `review` in it. No `--diff-unchanged`:
            # this path writes a FIRST review of a pull request the store has never held one of,
            # where the flag is moot by the contract's own wording (`action: created`).
            review = review_of(self.open_request(rd, key, repo, pr["number"], head,
                                                 pr.get("title"), every))
        else:
            # A review exists, or the store could not be used. Either way nothing is written:
            # the first would be a round on a shipped pull request, the second a blind write.
            review = None
        if self.broken_since() != before:
            # THIS attempt broke the install, so the window is not spent on it.
            self.state["emitted"].pop(window, None)
        if not isinstance(review, dict):
            return None
        # `old` carried, not dropped. It means "this build has no `--ledger`, so never follow
        # this head again", and a record written here that claimed `old: False` would let a
        # reopened pull request's push reach `review open` on such a build — which answers
        # `created: true, round 2`, the two-unstarted-reviews-for-one-request harm the flag
        # exists to prevent. Narrow, and free to get right.
        self.remember(key, review, head, old=self.record_old)
        # **And remember that it was recorded CLOSED**, which is what keeps "nothing is
        # dispatched for this row" true rather than nearly true. The row now sits on Review
        # Desk's work list as `review_requested` for ever, so `review_desk_item` re-rolls its
        # `pr_state` check every `reemit_after_secs` — and `pr_state` answers None on any
        # `gh pr view` failure, which this file deliberately does not read as closed. One flaky
        # call would eventually emit `review_desk_requested` for a merged pull request: DEV-959's
        # own harm, arriving through the row this carve-out adds. `request_spoken_for` reads this
        # flag as a fourth shape; see it for why that is the right place.
        self.state["recorded"][key]["closed"] = True
        return review_id(review.get("id"))

    def request_spoken_for(self, key: str, entry: dict, item: dict) -> bool:
        """Is there nothing for the Review Desk pass to say about this `review_requested`?

        All three shapes are DEV-945's own making: before a request was recorded on sight, a
        review with no brief could only be one a session or the dashboard had opened, and every
        one of them was work.

        The first shape compares keys from two sources that case a repository differently, so it
        compares them through `requested_key`. The other two read this instance's own ledger,
        and that lookup is left as it was — see `requested_key` for what it leaves uncovered.

          1. **GitHub showed it this tick, AND the GitHub pass speaks for its status.** One
             request, one event: that pass is already telling the Dispatcher about this request,
             on its own cadence and with its own backlog flag, and Review Desk's copy is the
             record rather than a second source. Two events for one request is two sessions on
             one review.

             The second half of the condition is not decoration. The GitHub pass emits for a
             status in `REDISPATCHABLE` and for a `skipped` key that came back, and for
             `done`, `stopped` and `blocked` it says NOTHING — they are ALIVE, so they are
             never recorded, and `returned` is false while the pull request stays present. A
             review whose worker stopped before writing a brief is exactly that shape, and
             suppressing Review Desk for it left both sources silent and the review stalled.
             SKILL.md names the fifteen-minute re-offer as the net under a session that keeps
             dying; this keeps it.
          2. **Somebody has already decided about this key** — `skipped` by the principal,
             `deferred` or `merged` by the work itself (`DECIDED`). They decided about the
             REQUEST, and the row this poller wrote is not a second opinion. Without this,
             recording such a request would hand it straight back for dispatch, overriding the
             decision — and `review_requests` goes quiet about those keys, so nothing else
             would object. `skipped` alone was tested here and `deferred` was not, until a
             review of this branch found that the status the file itself defines as "never
             dispatched again" was being offered for dispatch on any tick GitHub stayed quiet.
          4. **This poller recorded it while its pull request was already closed** (DEV-959's
             carve-out, which writes a first review for a pull request that merged before anybody
             reviewed it). Shapes 1 and 3 both lapse on such a row and shape 2 never applies, so
             without this it is the one recorded request that creeps back towards dispatch:
             shape 1 holds only while GitHub's search still returns the row, shape 3 needs the
             ledger entry to be absent — which it is not for a review that was dispatched and
             then `lost` before its worker ran `review open` — and the only remaining guard is
             `review_desk_item`'s own `pr_state` check, which answers None on any `gh pr view`
             failure and does not read None as closed. The row lives on the work list for ever,
             so that check is re-rolled every `reemit_after_secs`, and one flaky call eventually
             dispatches a review worker onto a merged pull request. That is DEV-959's own harm
             arriving through the row DEV-959 added, which is why the flag is set where the row
             is written and read here rather than inferred from anything.

             **Kept through the prune for the same reason a dismissal is**, and the paragraph
             there carries the argument: the fact is held nowhere else, losing it sends the next
             tick back towards a dispatch, and the cost is one dict entry per such pull request
             for as long as the instance lives.

             **Read through `requested_key`, like shape 1 and for the same reason.** The first
             version used a direct `.get` on `recorded` and therefore answered False for any
             repository GitHub spells with a capital, because the key asking the question is
             `review_desk_item`'s lower-cased fallback. `recorded_closed` carries the argument,
             and the build that takes that fallback is the one this shape most needs to hold on.
          3. **It names a ledger entry that does not exist.** Only this poller links a review to
             a ledger entry nobody created; a worker writes its entry before it opens anything.
             So this is a request recorded on sight that was never claimed, and GitHub is no
             longer showing it: the pull request closed, or the request was withdrawn. There is
             nothing to start. It stays in the record for the developer to see, and to dismiss
             when Review Desk can be asked to — which is the other half of DEV-945.

        What shape 3 costs: on a tick where the GitHub search failed or was truncated, a request
        that IS still being made looks like a withdrawn one and nothing is dispatched for it.
        That tick says `source_empty` for its own reason, and the next healthy tick shows the
        request again.

        **And what shape 3 cannot see, said plainly: a Review Desk too old for `--ledger`.** On
        that build the recording is retried without the flag, so a request this poller recorded
        and nobody claimed carries no ledger id at all — indistinguishable here from a review
        opened in the dashboard, which must still be dispatched. So on such an install a
        withdrawn, never-started request goes on being offered every `reemit_after_secs` until
        somebody acts on it, which is the behaviour this shape removes everywhere else. Closing
        it needs either a record that outlives the request — the growth this file's prune exists
        to bound — or Review Desk saying who recorded a review, which is its side of the line.
        The retry is the ticket's own instruction, so this is a stated limit rather than a
        choice reopened here.

          5. **The GitHub pass dispatched it again on this very tick. (DEV-996)** A `done` entry
             with a new request is offered for dispatch by that pass — and `done` is ALIVE, so
             shape 1's own REDISPATCHABLE test cannot see it, which is precisely the condition
             that comment calls "not decoration". Without this, the one tick a finished review is
             re-offered on is the tick it could be offered TWICE: once by GitHub's pass and once
             by this one, which is two sessions on one review.

             Read through `requested_key` like shapes 1 and 4, because the set is filled from
             GitHub's `nameWithOwner` and the question can arrive from `review_desk_item`'s
             lower-cased fallback.

             **Read from the PERSISTED mark, and a per-tick set is what this was first written
             as.** The red team of this branch measured the difference: with a tick-scoped set,
             tick 3 emitted the `review_request` and tick 4 emitted a `review_desk_requested`
             for the same key — one request offered by both sources, a `reemit_after_secs`
             apart instead of at once. The mark stands for as long as the request is open, so
             reading it closes both. The two facts were never different facts; one of them was
             just scoped to the wrong thing.
        """
        if self.redispatched_mark(key):
            return True
        if requested_key(key) in self.requested and entry.get("status") in REDISPATCHABLE:
            return True
        if entry.get("status") in DECIDED:
            return True
        if self.recorded_closed(key):
            return True
        return bool(item.get("ledger_id")) and not entry

    def recorded_closed(self, key: str) -> bool:
        """Did this poller record `key` while its pull request was already closed?

        **Compared through `requested_key`, because the two sides spell the repository
        differently** — the same mismatch that function exists for, reached through a third door.
        `recorded` is keyed from GitHub's `nameWithOwner` as the repository is registered
        (`gh-Portal-421`), and the Review Desk item asking this is keyed by `review_desk_item`'s
        fallback, which is lower-cased (`gh-portal-421`). A direct `.get` therefore answered
        False for exactly the row it was written to protect.

        **That fallback is taken when the work-list row carries no `ledger_id`**, which is a
        build too old for `review open --ledger` — the same build this commit's `old` flag is
        about. So the miss was not hypothetical: on such an install a merged pull request this
        poller had recorded went back to being offered for dispatch the moment GitHub stopped
        showing the request and one `gh pr view` failed.

        A scan rather than a second dict. This one is the poller's own and is bounded by the open
        requests plus the closed rows it has recorded, and a second index keyed another way is
        one more place for these two spellings to disagree.
        """
        want = requested_key(key)
        return any(v.get("closed") for k, v in self.state["recorded"].items()
                   if isinstance(v, dict) and requested_key(k) == want)

    @staticmethod
    def withdrawal_fresh(held) -> bool:
        """Is this recorded withdrawal recent enough to be evidence? See `WITHDRAWN_KEEP_SECS`.

        **An unreadable or missing stamp answers False**, which drops the record. That is the
        safe direction here and it is the opposite of how this file usually treats a value it
        cannot read: the record exists only to LICENSE a dispatch, so losing one costs a
        re-dispatch the second test will very likely make anyway, where keeping one forever costs
        a licence nobody can account for.
        """
        if not isinstance(held, dict):
            return False
        try:
            return time.time() - parse_iso(str(held.get("at"))) < WITHDRAWN_KEEP_SECS
        except (ValueError, TypeError):
            return False

    def redispatched_mark(self, key: str) -> bool:
        """Has this poller offered `key` again for the request GitHub is showing now?

        **Compared through `requested_key`, for the reason `recorded_closed` has a paragraph
        about**: the mark is written from GitHub's `nameWithOwner` as the repository is
        registered (`gh-Locus-86`) and the question arrives from `review_desk_item`'s
        lower-cased fallback (`gh-locus-86`). A direct `.get` answers False for exactly the row
        the fifth shape exists to protect, and that build — one too old for `review open
        --ledger` — is the one most likely to ask.

        A scan rather than a second index, like `recorded_closed`'s and bounded the same way: by
        the open requests this poller has re-offered, which is a handful.
        """
        want = requested_key(key)
        return any(requested_key(k) == want for k in self.state["redispatched"])

    @staticmethod
    def why_cleared(cfg: dict, where: dict) -> str:
        """Why a review request this poller was watching is no longer on GitHub's list.

        **A live read, and the one thing out-of-play rests on.** `review_out_of_play` branches on
        the string this returns, so a wrong answer here is a review taken out of play that is
        still being asked for. That is why the `gh` failure answers with its own sentence rather
        than falling through to "review request removed": DEV-962 reads that sentence as "the
        request was withdrawn" and writes it down, and a failed call is not a withdrawal.

        **`isDraft` is DEV-962's addition and it is read BEFORE the submitted-review branch.** A
        pull request converted to draft is still `OPEN`, and with `github.skip_drafts` on — the
        shipped default — the row simply stops arriving, so before this the clearance was
        reported as "review request removed": a withdrawal that never happened, on a pull request
        whose author had done something else entirely. One extra field on a call this function
        already makes.
        """
        try:
            info = gh("pr", "view", str(where["number"]), "-R", where["repo"],
                      "--json", "state,isDraft,latestReviews,reviewRequests")
        except Exception:
            return CANNOT_READ_PR
        if info["state"] != "OPEN":
            return f"PR {info['state'].lower()}"
        if info.get("isDraft"):
            # Before the submitted-review branch, because a draft with a review of the
            # principal's on it is still a draft: the thing that took it off the list is the
            # conversion, and the conversion is what comes back.
            return "PR converted to draft"
        # **`reviewRequests` is DEV-996's addition, and it turns the last branch from an
        # inference into a reading.** Before it, "review request removed" was what this function
        # returned when nothing else matched — reached by ELIMINATION from a row's absence, with
        # the one call it makes never asking about the request at all. Three things leave the
        # search page without a withdrawal: a conversion to draft (caught above), a stale search
        # index (caught by nothing), and a row this instance's own query stopped matching. On
        # such a tick the old answer wrote `out_of_play: withdrawn` against a live request, and
        # DEV-996 would have read the row's return as a new request and dispatched a second
        # session onto a finished review. One extra field on a call already being made.
        still = still_requested(info, (cfg["github"].get("login") or "").strip().lower())
        if still:
            # Positive evidence that nothing was withdrawn: GitHub is still asking. Deliberately
            # before the submitted-review branch, because a review submitted on a pull request
            # the principal is STILL requested on has not answered the request that is open.
            return STILL_REQUESTED
        if still is None:
            # The list could not be attributed — a team's request, which the principal may be a
            # member of, or a `gh` or stand-in that did not answer the field. Not a withdrawal
            # and not a denial of one: nothing is written and nothing is marked, and
            # `settle_requests` asks again. **This is narrower than the answer it replaces**, so
            # a pull request whose only request is a team's no longer reaches `review
            # out-of-play` as `withdrawn`. That is the conservative direction and it is the whole
            # point: the old answer was a guess that wrote.
            #
            # **BEFORE the submitted-review branch, and a red team of this branch is why.** It
            # sat after, and "you submitted a review (…)" is in `WITHDRAWN_WHY` — so for a `done`
            # key, whose latest review is the principal's own BY DEFINITION, every one of
            # `still_requested`'s three Nones fell straight through to a withdrawal. Executed: a
            # request held by a team, the row dropped by a stale search index, and this function
            # answered "you submitted a review" — which recorded a withdrawal of a request GitHub
            # was still making, took it off the Reviews list, and re-dispatched a finished review
            # when the index served the row again. The blocker this branch had already fixed
            # once, reached through the other door. The `still: True` comment above makes the
            # argument; it simply was not applied to the case where this file does not know.
            return CANNOT_TELL
        mine = [r for r in info.get("latestReviews") or [] if (r.get("author") or {}).get("login") == cfg["github"]["login"]]
        if mine:
            # Positively not requested any more, and the principal's review says why. Both this
            # and the line below are withdrawals; the distinction is for the person reading it.
            return f"you submitted a review ({mine[-1].get('state', '').lower()})"
        return "review request removed"

    # The two clearance reasons that mean a pull request has left play REVERSIBLY, mapped to the
    # reason `review out-of-play` takes. Every other reason is deliberately absent and the
    # absences carry behaviour:
    #
    #   `PR merged` / `PR closed`     DEV-957's finished state, reached by the harvest. Not
    #                                 reversible in the way these two are, and explicitly not
    #                                 out of play by the contract's own wording.
    #   `you submitted a review`      the request was answered, not withdrawn.
    #   `no longer requested (could   a `gh pr view` that failed. Nothing is written on the
    #    not read PR)`                strength of a call that did not answer.
    OUT_OF_PLAY_WHY = {"PR converted to draft": "draft", "review request removed": "withdrawn",
                       SELF_OFF: "withdrawn"}

    def out_of_play(self, rd: dict, key: str, where: dict, reason: str, entry: dict,
                    every: int) -> str | None:
        """Take a pull request out of play in Review Desk, and say which reason. (DEV-962 item 7)

        Returns the reason written, or None when nothing was written — which the caller carries
        on `review_cleared` so the Dispatcher can say the record moved without asking.

        **Reversible, and that word is the whole of why this is not DEV-957's finished state.** A
        draft goes ready again and a withdrawn request is made again, and when either happens the
        review returns on the round it was on with its rounds, drafts and sign-offs intact. A
        merge does not come back, which is why `OUT_OF_PLAY_WHY` leaves both closed states out.

        **Written at most once per reason**, from the poller's own record of what the store holds
        — not because repeating it would be wrong, but because it would be a subprocess per
        out-of-play pull request per tick for ever. Review Desk's author measured the idempotence
        on 13 October 2026: the same reason again succeeds and leaves `out_of_play_at` where it
        was, so a poller that re-asserted on every tick could not corrupt the record, only the
        tick budget. A DIFFERENT reason is written even when one is held, because the newer
        assertion is the one that is true and it takes its own time — a pull request can go draft
        and have its request withdrawn in either order.

        **`not_found` is not a failure here.** It is Review Desk saying it holds no review of
        this pull request, which is the ordinary answer for a repository the recording pass never
        reached — an unedited `repo_project_map`, a build with no `review find`, a tick where the
        store was broken. There is nothing to take out of play, and saying so would be a line
        about a review that does not exist.
        """
        want = self.OUT_OF_PLAY_WHY.get(reason)
        if want is None or self.out_of_play_stopped or self.record_stopped:
            return None
        held = self.state["recorded"].get(key) or {}
        if held.get("out_of_play") == want:
            return want
        # Cleared so a return is reported again. Symmetric with `back_in_play`'s own clearing of
        # the out-of-play marks; without the pair, the second of two draft-and-ready cycles is
        # silent in one direction.
        self.state["once"].pop(f"review_in_play|{key}", None)
        repo, number = where["repo"], where["number"]
        state, payload, detail = review_desk_run(
            rd, "review", "out-of-play", "--repo", canonical_repo(repo), "--pr", str(number),
            "--reason", want, "--json")
        if state in ("absent", "broken"):
            self.out_of_play_stopped = True
            if state == "absent":
                self.record_stopped = True
                self.read_stopped = True
            self.note_broken("review out-of-play", state, detail, repo)
            return None
        if state == "refused":
            if review_desk_unknown(detail):
                # **A build that has never heard of `review out-of-play`**, which is a fact about
                # the install and not about this pull request — so it is asked once and then not
                # again this tick, exactly as a build with no `review show` is. Loud, once per
                # `reemit_after_secs`, and blocking nothing: what is lost is the record saying a
                # draft pull request is out of play, not anything about reviewing it. The
                # `review open --help` probe has almost certainly said this already in one line
                # covering all three facts; this is the case where that probe answered yes and
                # the subcommand is still missing, which is a build nobody expected and is worth
                # its own sentence.
                self.out_of_play_stopped = True
                if self.due("review_desk|no_out_of_play", every):
                    emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                         command=rd["command"], repo=repo, number=number,
                         call="review out-of-play",
                         detail=f"{rd.get('command')} has no `review out-of-play`, so a draft or "
                                f"withdrawn pull request stays on the Reviews list as though it "
                                f"were still in play: {detail[:120]}")
                return None
            if review_desk_missing(detail):
                # No review of this pull request to take out of play. Not said, and not
                # remembered as out of play either — the next tick that records one will find it
                # in play, which is what it is.
                return None
            # Any other refusal is about this pull request rather than the install, said once per
            # repository exactly as a refused recording is.
            if self.due(f"review_desk|out_of_play_refused|{repo}", every):
                emit("review_desk_unavailable", state="refused", mode=rd["mode"],
                     command=rd["command"], repo=repo, number=number,
                     call="review out-of-play", detail=detail, example=True)
            return None
        review = review_of(payload)
        if review is None:
            # **The same guard as `back_in_play`'s, and it was missing here for the same reason.**
            # Returning `want` on an answer this file cannot read tells the caller the record
            # moved — so `review_out_of_play` is emitted claiming a pull request is out of play
            # when nothing established that it is, and the record does not say so either, which
            # means the prune drops it and the return is never detected. Found in the same review
            # pass as the `review in-play` half; the two commands have one shape and now one
            # guard.
            self.out_of_play_stopped = True
            self.note_broken("review out-of-play", "broken",
                             f"{rd.get('command')} review out-of-play exited 0 with an answer "
                             f"carrying no review — too old to use", repo)
            return None
        if key in self.state["recorded"]:
            # Recorded from the ANSWER, not from what was asked for. The store is the fact, and
            # on the one shape where the two could differ — a build that accepted the call and
            # held a different reason — believing the request would send the next tick looking
            # for a change that already happened.
            self.state["recorded"][key]["out_of_play"] = review.get("out_of_play") or want
        return want

    def back_in_play(self, rd: dict, key: str, repo: str, pr: dict, every: int) -> None:
        """A pull request that is being asked about again: bring its review back. (item 7)

        **Only `review in-play` clears it, and a successful `review open` never does.** Review
        Desk's author measured both on 13 October 2026: an open on an out-of-play pull request
        succeeds, and a round it CREATES inherits the reason and the original time — so the one
        thing this file must not do is read a clean recording as a return. `out_of_play` on the
        review is the fact, and that field is on every review object the store emits, which is
        what lets the look before the first write see it with no write of its own.

        **Called from the request loop, so "the pull request is back" is GitHub's statement
        rather than this file's inference.** A key reaches here only when the search showed it
        this tick and `github.skip_drafts` did not filter it, which is exactly "ready again, or
        requested again". Nothing is derived from a timer.

        One call clears every round of the pull request, by the contract, and in-play on
        something already in play is a success — so there is no read-before-write and no window
        in which two ticks could disagree.
        """
        state, payload, detail = review_desk_run(
            rd, "review", "in-play", "--repo", canonical_repo(repo), "--pr",
            str(pr["number"]), "--json")
        if state in ("absent", "broken"):
            self.out_of_play_stopped = True
            if state == "absent":
                self.record_stopped = True
                self.read_stopped = True
            self.note_broken("review in-play", state, detail, repo)
            # **The window is not spent on a call that did not happen**, which is exactly
            # `record_request`'s rule about its dismissal read and arrives here through the
            # `due` bound the caller grew a commit ago. `due` writes its marker when it is
            # EVALUATED, so without this a Review Desk broken for one tick would put the return
            # a whole `reemit_after_secs` away — a review coming back fifteen minutes late,
            # which is a worse failure than the churn the bound was added to stop. Raised
            # against my own change rather than found in it.
            self.state["emitted"].pop(f"review_desk|in_play|{key}", None)
            return
        if state == "refused":
            if review_desk_unknown(detail):
                self.out_of_play_stopped = True
                if self.due("review_desk|no_out_of_play", every):
                    emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                         command=rd["command"], repo=repo, number=pr["number"],
                         call="review in-play",
                         detail=f"{rd.get('command')} has no `review in-play`, so a review taken "
                                f"out of play cannot be brought back from here and stays off the "
                                f"Reviews list until the dashboard does it: {detail[:120]}")
            elif review_desk_missing(detail):
                # **The store holds no review of this pull request, so nothing is out of play and
                # the record saying otherwise is stale.** The only way to reach this is a review
                # DELETED between the out-of-play write and now, which the developer may do while
                # it never started. Forgotten rather than retried, which is the same DISPOSITION
                # `read_request` takes towards this one refusal — and it is the field the gate
                # reads, so forgetting it is also what stops the retry. Kept instead, as the
                # first version of this did, it was one `review in-play` every
                # `reemit_after_secs` for the life of the instance, on a review that does not
                # exist.
                #
                # **Not the same WRITE, and the difference decides when the request comes back.**
                # `read_request` pops the whole record; this clears one field, so the rest of it
                # survives — `same_commit(held["head"], head)` then leaves `writing` False and no
                # `review open` is made on the next tick. Recovery comes when `review show`'s own
                # window comes round, `read_request` drops the record, and the tick AFTER that
                # records the request again, in play and on round 1. So `reemit_after_secs` plus
                # a tick, or at once on the next push. Measured by a review of this branch, which
                # is also what corrected this paragraph's earlier claim of "the next tick".
                #
                # Raised against my own change: I had put this exit on the keep-the-window side
                # with the build that has no subcommand, on the reasoning that both "answered".
                # Both do — but one answered about the BUILD, which cannot change until somebody
                # upgrades it, and this one answered about a row that the very next tick may
                # recreate. Nothing said: a line about a review that does not exist is noise.
                held = self.state["recorded"].get(key)
                if isinstance(held, dict):
                    held["out_of_play"] = None
            else:
                # `else`, not `elif not review_desk_unknown(detail)`: the first branch already
                # excluded that, so the test was always true and read as a guard that was not
                # one. Everything that reaches here is a refusal about neither the build nor a
                # row that is gone.
                if self.due(f"review_desk|in_play_refused|{repo}", every):
                    emit("review_desk_unavailable", state="refused", mode=rd["mode"],
                         command=rd["command"], repo=repo, number=pr["number"],
                         call="review in-play", detail=detail, example=True)
                # A locked database, a validation this file has not met: the next tick should try
                # again rather than wait out the window, on the same argument as the broken path
                # above. **Not on the build that has never heard of the subcommand**, which is
                # the one refusal here that cannot change until the install does — asking it
                # again every tick would learn the same thing for ever.
                self.state["emitted"].pop(f"review_desk|in_play|{key}", None)
            return
        review = review_of(payload)
        if review is None:
            # **Exit 0 with an answer this file cannot read is BROKEN, and this was the one write
            # that never grew the guard.** `review_desk_run` has FOUR answer shapes and the
            # five-way split above covered three of them: `ok` with a review, cleared or stuck.
            # An `ok` whose body carries no review — empty output, `[]`, `{"review": null}` — fell
            # to the `isinstance` arm below and was indistinguishable from the store saying "it is
            # back in play". Measured by a review of this branch against a stand-in answering
            # `[]`: the Dispatcher was told the review was back, the store still held it out of
            # play, the record agreed with the announcement rather than with the store, the retry
            # window was popped, and three further ticks made no attempt. A silent permanent
            # divergence with a false `review_in_play` already on the principal's stream.
            #
            # **The fourth time this file has found the same asymmetry.** `review open` grew the
            # guard, then `review find`, then `review show` — "the write path grew this guard a
            # pass earlier and the read path did not" is `read_request`'s own sentence about it.
            # Nothing is written and nothing is announced; the window is LEFT STANDING, so the
            # retry is one per `reemit_after_secs` rather than never.
            self.out_of_play_stopped = True
            self.note_broken("review in-play", "broken",
                             f"{rd.get('command')} review in-play exited 0 with an answer "
                             f"carrying no review — too old to use", repo)
            return
        held = self.state["recorded"].get(key)
        if isinstance(held, dict):
            # **Read off the ANSWER, which is `out_of_play`'s own rule in the other direction:
            # the store is the fact, and believing the request would send the next tick looking
            # for a change that had not happened.** `review_of` is called once, where the first
            # version of this line called it twice inside one expression — two type checks and
            # two chances to read a different answer.
            #
            # **An earlier version of this comment said the opposite** — that the field is
            # cleared to None whatever the answer holds — while the code read the answer, and a
            # review of this branch measured the disagreement: with `review in-play` stubbed to
            # succeed and still report `draft`, the record kept `draft`. The code is right and
            # the comment was describing the harm as though it were the fix. What a store like
            # that actually costs is below.
            held["out_of_play"] = review.get("out_of_play") if isinstance(review, dict) else None
            if held["out_of_play"]:
                # **A store that accepted the call and did not clear it is broken, and broken is
                # loud.** Believing the answer is right and leaves one problem: the gate that
                # sent us here re-reads this field, so without a word being said this would be
                # one `review in-play` per tick for as long as the key is present — the
                # `last_activity_at` churn this whole path is arranged to avoid, arriving
                # through the one branch that is supposed to end it. The caller's `due` bounds
                # the retry to one call per `reemit_after_secs`; this is what makes the reason
                # findable. Said once per key and reason, not once per attempt.
                if self.once(f"review_in_play_stuck|{key}|{held['out_of_play']}"):
                    emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                         command=rd["command"], repo=repo, number=pr["number"],
                         call="review in-play",
                         detail=f"{rd.get('command')} review in-play exited 0 and the review is "
                                f"still out of play for '{held['out_of_play']}'. The pull "
                                f"request is being asked about again, so it should be back: it "
                                f"will be retried every "
                                f"reemit_after_secs rather than every tick, and until the store "
                                f"clears it the review stays off the Reviews list. Nothing is "
                                f"blocked — the request is dispatched either way.")
                return
        # Over `OUT_OF_PLAY_REASONS` rather than the two reasons written out, which is how
        # `out_of_play` drops its own marks. Enumerated by hand, a third reason would be a mark
        # nothing ever clears — so the next person to add one would have to find this line to
        # know it existed. Raised against my own change.
        for reason in OUT_OF_PLAY_REASONS:
            self.state["once"].pop(f"review_in_play_stuck|{key}|{reason}", None)
        # **The retry window is cleared on a success that CLEARED, and this is the exit that was
        # missed.** The bound was reasoned about as four exits; there are seven, in three
        # dispositions, and the enumeration is written out because getting it wrong twice is how
        # this paragraph came to exist:
        #
        #   absent or broken                     CLEAR — the call did not happen
        #   refused, no such subcommand          KEEP  — about the BUILD, which cannot change
        #                                                until somebody upgrades it
        #   refused, no such review              FORGET the field — nothing is out of play, and
        #                                                the field is what the gate reads
        #   refused, anything else               CLEAR — a locked database, a validation unmet
        #   exit 0, still out of play ("sticky") KEEP  — the one case the bound exists FOR
        #   exit 0, cleared                      CLEAR — here
        #   the record is not a dict             CLEAR — unreachable: the gate only calls this
        #                                                for a key whose record holds a reason,
        #                                                and nothing between touches the state.
        #                                                The `isinstance` is a type guard against
        #                                                a hand-edited state file, not a path
        #
        # **"Cleared on success" was the first wording and it is wrong**, because success splits
        # two ways and the sticky half deliberately keeps the marker. Said precisely here rather
        # than left as a sentence a reader has to disbelieve.
        # Keeping the marker here can never rate-limit a retry, because a successful clear makes
        # the gate's own first condition false — there is nothing left to retry. All it can do is
        # land on the NEXT genuine return and skip it.
        #
        # Measured by a review of this branch, against two commits and identical both times: out
        # of play, back, out of play, back again inside one `reemit_after_secs` — a developer
        # marking a pull request ready, putting it back to draft and marking it ready again
        # within fifteen minutes — and the second return made no call, said nothing, and left the
        # store out of play with the record agreeing, while the poller went on offering the key.
        # That is the state the prune exemption was added to prevent, reached through the rate
        # limit added to fix something else.
        #
        # It bounds the bucket on the happy path as well: `emitted` is persisted, and the prune
        # in `review_requests` sweeps this prefix — but a mark popped the moment it stops meaning
        # anything is one the prune never has to see.
        self.state["emitted"].pop(f"review_desk|in_play|{key}", None)
        # Said once per return, which is what the `once` mark gives: the mark is cleared the
        # moment the review is out of play again, so a pull request that goes draft twice is
        # reported coming back twice. One line, and it asks for nothing — the `review_request`
        # or `review_rerequested` this same tick is what carries the work.
        # The out-of-play mark is dropped here, so a pull request that goes draft a second time
        # is said a second time. `dismissed_request` clears its own mark the same way and for the
        # same reason: it is a NEW decision about the same request, not a repeat of the old one.
        for reason in OUT_OF_PLAY_REASONS:
            self.state["once"].pop(f"review_out_of_play|{key}|{reason}", None)
        mark = f"review_in_play|{key}"
        if self.once(mark):
            emit("review_in_play", key=key, repo=repo, number=pr["number"],
                 title=pr.get("title"), url=pr.get("url"),
                 review_desk_id=review_id((self.state["recorded"].get(key) or {}).get("review")),
                 review=review_desk_link(rd, review_id(
                     (self.state["recorded"].get(key) or {}).get("review"))))

    def requested_at(self, cfg: dict, repo: str, number: int) -> int | None:
        """When GitHub last asked the PRINCIPAL for a review of this pull request, in unix seconds.

        None whenever that cannot be established: a `gh` that failed, a timeline carrying nobody's
        request but a team's, an instance whose `github.login` is unset, or a repository slug this
        file cannot split. **Both callers read None as "not established" rather than as a value,
        and they read it in opposite directions**, which is the asymmetry worth stating:

          `told_request`  falls back to the sighting time. The cost is a slightly optimistic
                          "requested N ago" on the Reviews list — a row that is newer than the
                          truth, never one that is missing.
          `new_request`   declines to call the request new. The cost of the other direction is a
                          review that is finished being dispatched again, which is the one thing
                          the maintainer's definition of "new" was written to prevent.

        **The login filter is the whole of the correctness here**; `REQUESTED_Q`'s own comment
        carries the argument, and what belongs on this side is the shape it reads. A
        `requestedReviewer` is a union, so a Team's node has `slug` and no `login` and falls out of
        the comparison by having nothing to compare with. Compared case-insensitively, because
        GitHub logins are, and because `cmd_review_posted` already lower-cases this same config
        value for this same reason.

        **One unparseable `createdAt` skips that event and nothing else.** It is a fact about one
        node, where `date_stopped` is a fact about the transport — and setting the install-wide
        flag from a bad timestamp would cancel the date for every other request on the page.

        One call per pull request per tick at most, cached beside `pr_states` and `pr_diffs` and
        for the same reason, and not made at all once `date_stopped` is set.
        """
        if (repo, number) in self.request_dates:
            return self.request_dates[(repo, number)]
        login = str((cfg.get("github") or {}).get("login") or "").strip().lower()
        owner, _, name = repo.partition("/")
        at = None
        if login and owner and name and not self.date_stopped:
            try:
                data = gh("api", "graphql", "-f", f"query={REQUESTED_Q}", "-f", f"owner={owner}",
                          "-f", f"name={name}", "-F", f"number={number}")
                pull = ((((data or {}).get("data") or {}).get("repository")
                         or {}).get("pullRequest") or {})
                nodes = ((pull.get("timelineItems") or {}).get("nodes")) or []
            except Exception as exc:
                # One `gh` that is failing or rate-limited answers for every request on the page,
                # and asking once per request would be a subprocess per request per tick at a
                # 60-second timeout each. The fallbacks are in the docstring above.
                #
                # **Said out loud, once a tick, and a red team of this branch is why.** This
                # `except` used to swallow everything: no event, no record in
                # `runtime/poller-errors.jsonl`, nothing in `doctor`. Since a request this file
                # cannot date is not recorded at all, a timeline query that fails for a REASON
                # THAT PERSISTS — a token without the scope, an enterprise host, a sustained
                # secondary rate limit — means no review request is ever recorded in Review Desk
                # again, and the only symptom is the one DEV-996 was opened about: the queue
                # showing fewer pull requests than GitHub. Every other broken call in this file
                # is loud; this one is now too.
                self.date_stopped = True
                self.date_failed = True
                nodes = []
                if self.due("github|requested_at", REQUESTED_AT_LOUD_SECS):
                    emit("review_request_undated", repo=repo, number=number,
                         detail=f"{type(exc).__name__}: {str(exc)[:200]}")
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                who = (node.get("requestedReviewer") or {}).get("login")
                if str(who or "").strip().lower() != login:
                    continue
                try:
                    when = int(parse_iso(str(node.get("createdAt") or "")))
                except (ValueError, TypeError):
                    continue
                at = when if at is None else max(at, when)
        self.request_dates[(repo, number)] = at
        return at

    def ready_before_switch_on(self, key: str, repo: str) -> bool:
        """Was this self-review ready before the principal listed its repository? (DEV-2106)"""
        mine = self.self_rows.get(key)
        since = (self.state.get("self_review_since") or {}).get(repo.lower())
        return bool(mine and since and mine["ready"] <= since)

    def new_request(self, cfg: dict, key: str, repo: str, number: int,
                    entry: dict) -> str | None:
        """Is GitHub making a NEW request for a review this instance's ledger says is finished?

        Returns the evidence, for the event to carry, or None. DEV-996, the maintainer's decision of
        15 October 2026, and the two halves below are their words rather than this file's reading
        of them:

          1. **It went away and came back.** GitHub drops a review request when the review is
             posted, so a recorded withdrawal plus a row GitHub is showing again is a second
             asking. The record is written in the clearance sweep, inside the trusted block, so
             an empty page or a rotated first-50 cannot manufacture it — and it is written only
             on a live reason that says the principal is no longer being asked.
          2. **The request postdates the ledger.** `requested_at` against the entry's own
             `updated_at`, for the case the first half cannot see: a withdrawal and a fresh
             request that both happened while the poller was down. `prs_present` carries the key
             straight across that gap, so nothing returned.

        **"A request that never went away is not new", which is the whole of why this is two
        tests and not one.** A present key whose request predates the ledger write is the
        ordinary state of every finished review on a pull request GitHub still lists, and
        dispatching on it would put a second session on every one of them, for ever.

        **The comparison is across TWO CLOCKS, and that is a stated limit rather than a solved
        problem.** `at` is GitHub's and `updated_at` is this machine's, so a local clock running
        behind GitHub's can make a request event that PRECEDED the ledger write read as following
        it. **A guard band was tried for it and taken back out**, because a red team measured the
        band masking a re-request made seconds after a ledger write — which at a 300-second
        cadence the first test does not see either, since it is measured against a snapshot that
        only moves between ticks. The argument in full is beside the removed constant; what is
        accepted here is a machine with a broken clock, over a missed re-dispatch on a machine
        with a working one.

        **`updated_at` is the comparison, and it moves on every ledger write — including writes
        that are not about the review being finished.** So a note typed after the new request
        arrived makes this half say no. That is the conservative direction and it is the cheap
        failure: the next withdrawal-and-remake is seen by the first half, which needs nothing
        from GitHub. An entry with no readable stamp at all answers no for the same reason.

        **The mark is read here and written by the caller.** Once per request, which is DEV-996's
        second acceptance criterion; `redispatched`'s own comment says why the prune that forgets
        it is where it is.

        **The cost, stated rather than hidden: one GraphQL query per `done` key GitHub is still
        requesting, per tick.** It is asked for that status alone, and only when the first half
        said nothing — so an instance with no finished-and-still-requested review pays nothing,
        and `date_stopped` bounds a failing `gh` to one attempt a tick. That is the same order as
        `pr_state`'s own per-row read and an order less than `pr_diff_digest`'s page walk, both of
        which this file already makes on every tick.
        """
        if entry.get("status") not in REDISPATCH_ON_REQUEST or key in self.state["redispatched"]:
            return None
        if key in self.state["withdrawn"]:
            # **`returned` is deliberately NOT part of this test, and removing it is the other
            # half of the same red-team finding.** It is true only on the single tick a key comes
            # back, so a tick that returns early — a wake on a moved head — consumed the one
            # chance to read the record, and the record surviving bought nothing. The two facts
            # this test is made of are "GitHub stopped asking", which is the record, and "GitHub
            # is asking now", which is this key being in `present` at all; `returned` only said
            # that the second became true on THIS tick. The record is written when the row left
            # and popped when it is read, so the conjunction cannot fire twice and cannot fire
            # for a request that never went away.
            #
            # **Spent here, where it is read, and not by the prune.** The prune used to drop
            # every record whose key was present again, which a red team showed can discard the
            # evidence unread: the head-moved `continue` a few lines above the caller's own call
            # to this function returns before the test is ever made, and on that tick the key is
            # in `present`. One wake then swallowed the only thing the first test had — for a
            # tick in the ordinary case, and for good where the request cannot be dated.
            self.state["withdrawn"].pop(key, None)
            # **`returned` alone was the blocker.** It says the row left this poller's page, and
            # three things do that with the request still live on GitHub — see `withdrawn`. The
            # record is the live reason read at the moment the row left, so this is "GitHub
            # stopped asking, and is asking again" rather than "the row flickered".
            return "the request was withdrawn and made again"
        mine = self.self_rows.get(key)
        if mine and not mine["before"]:
            # Marked ready again with no review posted before it: the round is still open, and the
            # session on it hears `review_rerequested`. A new request would start a second one.
            return None
        at = self.requested_at(cfg, repo, number)
        if at is None:
            return None
        stamp = entry.get("updated_at") or entry.get("created_at")
        try:
            was = parse_iso(str(stamp)) if stamp else None
        except (ValueError, TypeError):
            was = None
        if was is None or at <= was:
            return None
        return f"requested at {datetime.fromtimestamp(at, timezone.utc).isoformat()}"

    def told_request(self, rd: dict, cfg: dict, key: str, repo: str, number: int, every: int,
                     renew: bool = False) -> None:
        """Tell Review Desk a review has been requested, once per request. (DEV-996)

        **This is the whole of the ticket's report.** Review Desk only knew of a pull request once
        a session opened a round on it, so a request that sat in `review_backlog` for hours — or
        for ever, with the poller down — was on GitHub and in this poller and nowhere on the
        queue. On 15 October 2026 the queue showed 7 pull requests against 9 requests on GitHub.

        **Told about every open request, whatever its ledger says, and that is deliberate.** A
        request a session is already working is still a request GitHub made, and which rows to
        DRAW is Review Desk's side of the line — the ticket gives it "a pull request already in
        another group is not drawn twice" and "satisfied once a round opens after `requested_at`".
        This file's job is to say what GitHub asked for, once, and not to decide what is worth
        showing.

        **One consequence of that is worth naming rather than leaving to be discovered: a review
        the developer DISMISSED has its request recorded too.** The dismissal is read later in the
        same tick, by the recording path, so the first sighting cannot know about it — and the
        ticket's own drawing rules are where a dismissed review's row is decided, as they are for
        a merged one. What this file will not do is let a dismissal turn into a dispatch, which is
        `dismissed_request`'s gate a few lines below the call site and is untouched.

        **A closed pull request is never told about here**, because the call site is past
        `request_closed` — the row never joins `present`. That case already has its own narrow
        recording (a first review for a pull request Review Desk has never held one of, which is
        DEV-959 as the maintainer amended it) and its own event, and a request row drawn as "requested,
        not started" against a pull request that shipped would be the one row on that list nobody
        can act on.

        **Not recorded unless the call succeeded**, which is what keeps "an install you fix is
        used on the very next poll" true of this path as well. `tell_stopped` is what stops the
        retry costing a subprocess per request per tick in the meantime.

        **`renew` is the second half of Review Desk's own rule** — first sight, and a new request
        — and it is passed by the one place that has established one: the re-dispatch branch,
        which by then holds GitHub's own timestamp for the newer request in this tick's cache. A
        stamp that has not moved makes no call at all, so a renewal that turns out to be the same
        request costs nothing on the wire.
        """
        if self.tell_stopped:
            return
        held = self.state["requests"].get(key)
        if isinstance(held, dict) and not renew \
                and not held.get("withdraw") and not held.get("unresolved"):
            # Told about this request, and Review Desk's own rule is that the verb is called
            # when a request is first seen and when a NEW one appears — never once a tick. So
            # this path does not even ASK GitHub for the date again: the question costs a
            # GraphQL query, and `renew` is how the one caller that has established a new
            # request says so.
            return
        # **The ask is bounded for the key GitHub will not date, and NOT through `due`.** Without
        # a bound it is one GraphQL query per tick for ever on a team's request; with `due` it
        # would also rate-limit a key whose TELL failed, because `due` marks the moment it is
        # evaluated — and that would put "an install you fix is used on the very next poll" a
        # quarter of an hour away for the one path this file added. So the mark is set on the
        # undatable OUTCOME rather than on the attempt, which is the one thing `due` cannot
        # express. Read and written here, swept with the other `review_desk|` marks keyed on a
        # ledger key, and popped by `forget_request` when the key is finally dated.
        mark = f"review_desk|undated|{key}"
        last = self.state["emitted"].get(mark)
        if last and time.time() - last < every:
            return
        at = self.requested_at(cfg, repo, number)
        if at is None:
            # **The bound is for an UNDATABLE request, never for a call that failed**, and the
            # difference was found by a red team of this branch: `date_stopped` makes
            # `requested_at` answer None for every remaining key on the page, so one 502 took a
            # whole page's first recording out for a full `reemit_after_secs` after `gh` had
            # recovered. A transport failure is already said out loud by `requested_at` and
            # retried on the very next tick, which is this file's promise everywhere else.
            if not self.date_failed:
                self.state["emitted"][mark] = time.time()
            # **Review Desk's first rule: `--requested-at` is when GITHUB made the request, never
            # this machine's clock.** Their store is last-write-wins on (repo, pr), and a later
            # timestamp sets `satisfied_by_review_id` back to null — so a sighting time stood in
            # for a request made hours earlier would tell them a reviewed pull request is waiting
            # again. This file sent `int(time.time())` as a fallback until review-desk#63 pinned
            # the field; the fallback is gone, and the cost is stated rather than hidden: a
            # request whose date GitHub will not give — a team's, an instance with no
            # `github.login`, a `gh` that is failing — is NOT recorded at all. It is still
            # dispatched, still queued and still withdrawn; only the Reviews list does not get
            # its row, which is the state the ticket describes rather than a new harm.
            return
        if isinstance(held, dict) and held.get("at") == at:
            # GitHub's stamp has not moved, so this is the same request Review Desk already
            # holds. Nothing is written — a repeat write moves `last_activity_at` on a row
            # nothing has happened to — and the flags that brought us here are cleared: the
            # request is plainly open, so neither the withdrawal nor the unsettled reason is
            # still a question about it.
            held.pop("unresolved", None)
            if held.pop("withdraw", None):
                self.state["emitted"].pop(f"review_desk|withdraw|{key}", None)
            return
        if self.tell_requested(rd, key, repo, number, at, every):
            self.forget_request(key)
            self.state["requests"][key] = {"at": at, "repo": repo, "number": number}
            # **The last request's retry bound is cleared with it.** `withdraw_request` is gated
            # on one mark per key per `reemit_after_secs`, and this is a DIFFERENT request with
            # its own timestamp — so a mark left over from the one before it would rate-limit the
            # withdrawal of a request it knows nothing about. Symmetric with `back_in_play`'s own
            # clearing, and for the same reason — `forget_request` above is what drops it.

    def withdraw_request(self, rd: dict, key: str, where: dict, every: int) -> None:
        """GitHub is no longer asking for this review: withdraw the request. (DEV-996)

        **Called on `why_cleared`'s live reason and not on the key leaving the list**, and
        `WITHDRAWN_WHY` carries the reasons and every absence. The one worth repeating here is the
        merge: GitHub goes on listing a merged pull request's review request, so nothing was
        withdrawn, and the finished state belongs to `request_closed` and the harvest.

        **The same `--requested-at` the sighting carried**, read back out of the record. The two
        calls then name one request, which is what lets a store keyed on (repo, pr) read the
        second as the first one ending rather than as something new.

        **A failure leaves a debt rather than being lost.** `prs_present` is overwritten every
        trusted tick, so the clearance sweep passes a key exactly once — a Review Desk that was
        down for that single tick would otherwise leave the request drawn for ever, which is this
        ticket's own harm with the arrow reversed. `settle_requests` is what collects it.

        **One attempt per `reemit_after_secs` per key, and the gate is shared with the retry** so
        that both paths are bounded by one mark. The mark is popped on success, because a mark
        that no longer means anything is one the `emitted` sweep never has to see.
        """
        held = self.state["requests"].get(key)
        if not isinstance(held, dict):
            self.forget_request(key)
            return
        if self.tell_stopped:
            # **The per-tick bound covers this path too, and a red team found that it did not.**
            # `tell_requested`'s own docstring promises one attempt per tick for the whole page;
            # `told_request` and `settle_requests` honoured it and the clearance sweep did not,
            # so a page of clearances against a hung install was one 30-second timeout each — a
            # twenty-five minute tick — with every one of them burning its `due` mark, so the
            # real retry was a window away as well. The debt is taken instead.
            held["withdraw"] = True
            return
        repo = str(held.get("repo") or where.get("repo") or "")
        number, at = held.get("number", where.get("number")), held.get("at")
        try:
            number, at = int(number), int(at)
        except (TypeError, ValueError):
            # Nothing a withdrawal can be addressed to — a record written by another version of
            # this file, or one whose pull request this file never knew. Dropped rather than
            # retried for ever against an address it does not have.
            self.forget_request(key)
            return
        if not repo:
            # Owed to nowhere. Dropped on the same argument as the unparseable record above: a
            # debt with no address cannot be collected, and keeping it is a dict entry that
            # `settle_requests` walks past for the life of the instance.
            self.forget_request(key)
            return
        if not self.due(f"review_desk|withdraw|{key}", every):
            held["withdraw"] = True
            return
        if self.tell_requested(rd, key, repo, number, at, every, withdrawn=True):
            self.forget_request(key)
        else:
            held["withdraw"] = True

    def request_left(self, rd: dict, key: str, where: dict, reason: str, every: int) -> None:
        """A request left GitHub's page: withdraw it, or keep the record until the reason is known.

        **Three answers and three behaviours, and the middle one is the red team's finding 2.**

          a withdrawal       `review requested --withdrawn`, now, through `withdraw_request`.
          not established    the record is KEPT, flagged, and asked about again. `CANNOT_READ_PR`
                             and `CANNOT_TELL` are both "this file does not know", and the sweep
                             passes a key exactly once — so dropping the record on such a tick
                             threw away the only address a withdrawal could ever be sent to.
                             Measured on this branch: a request genuinely withdrawn while one
                             `gh pr view` failed was never withdrawn in Review Desk, through
                             three further clean ticks, and the row stayed on the Reviews list.
          anything else      nothing. Merged and closed are `request_closed`'s and the harvest's,
                             a draft's request is still being made, and `STILL_REQUESTED` says so
                             in as many words. The record is pruned and the next sighting tells
                             Review Desk again, with its own timestamp.
        """
        if reason == SELF_OFF:
            self.withdraw_request(rd, key, where, every)
            return
        if reason.startswith(WITHDRAWN_WHY):
            self.withdraw_request(rd, key, where, every)
            return
        if reason.startswith(UNSETTLED_WHY):
            held = self.state["requests"].get(key)
            if isinstance(held, dict):
                held["unresolved"] = True

    def settle_requests(self, rd: dict, cfg: dict, ledger: dict, present: dict,
                        every: int) -> None:
        """Finish the business of requests that have left the page: the owed, and the unknown.

        Bounded four ways, because this is the one loop in the file that reads a persisted dict
        rather than this tick's page: `tell_stopped` ends it the moment the install answers badly
        once, `due` allows one attempt per key per `reemit_after_secs`, a key that is present
        again is left to `told_request` — it is being asked for, so withdrawing it would be a lie
        this file would then have to take back — and every record it cannot act on is forgotten
        rather than walked past for ever.

        **The cost, stated rather than hidden: one small dict entry per request that could never
        be withdrawn or placed, for as long as the instance lives.** That is the same bargain
        `recorded` takes for a dismissal, and it is taken for the same reason — the fact is held
        nowhere else, and dropping it leaves a row on the maintainer's queue that nothing will clear.
        """
        for key in sorted(self.state["requests"]):
            if self.tell_stopped:
                return
            held = self.state["requests"].get(key)
            if key in present or not isinstance(held, dict):
                continue
            if held.get("withdraw"):
                self.withdraw_request(rd, key, {}, every)
            elif held.get("unresolved"):
                self.resolve_left(rd, cfg, ledger, key, held, every)

    def resolve_left(self, rd: dict, cfg: dict, ledger: dict, key: str, held: dict,
                     every: int) -> None:
        """Ask again why a request left, for a key the answer could not be read for.

        One `gh pr view` per unsettled key per `reemit_after_secs`, and the set is the keys whose
        live read failed or could not be attributed — which is small, and empty on a healthy
        instance. An answer that is still unsettled changes nothing and is asked again; any other
        answer settles the record one way or the other.

        **It writes DEV-996's withdrawal record too, and only here does that depend on Review
        Desk.** The sweep's own write does not — the live read is made for every `done` key
        whatever `review_desk.mode` says — but this path exists only for a key that HAS a request
        record, which is to say only on an instance that records them. So on an instance with
        Review Desk off, a withdrawal whose live read failed is simply never marked, and the
        first test of a new request stays silent for that key until the next one. That is the
        conservative direction and it is stated rather than papered over.
        """
        repo, number = held.get("repo"), held.get("number")
        if not repo or not isinstance(number, int):
            self.forget_request(key)
            return
        if not self.due(f"review_desk|settle|{key}", every):
            return
        reason = self.why_cleared(cfg, {"repo": repo, "number": number})
        if reason.startswith(UNSETTLED_WHY):
            return
        held.pop("unresolved", None)
        if not reason.startswith(WITHDRAWN_WHY):
            # Merged, closed, draft, or still requested. Nothing to withdraw, and the record has
            # served its purpose: the next sighting tells Review Desk again.
            self.forget_request(key)
            return
        if (ledger.get(key) or {}).get("status") in REDISPATCH_ON_REQUEST:
            self.state["withdrawn"][key] = {"at": now_iso(), "why": reason}
        self.withdraw_request(rd, key, {"repo": repo, "number": number}, every)

    def forget_request(self, key: str) -> None:
        """Drop one request record, and the retry marks that only meant something beside it.

        **The marks go with the record**, which the red team's finding 6 is about: they are keyed
        on a ledger key in `emitted`, which is persisted, and the `review_requests` prune sweeps
        two other prefixes but deliberately not these — a key owing a withdrawal is by definition
        not in `present`, so sweeping them there would clear the rate limit on every tick and
        turn one attempt per window into one per tick. Popping them where the record dies is the
        version of that fix which keeps the limit working.
        """
        self.state["requests"].pop(key, None)
        self.state["emitted"].pop(f"review_desk|withdraw|{key}", None)
        self.state["emitted"].pop(f"review_desk|settle|{key}", None)
        self.state["emitted"].pop(f"review_desk|undated|{key}", None)

    def tell_requested(self, rd: dict, key: str, repo: str, number: int, at: int, every: int,
                       withdrawn: bool = False) -> bool:
        """One `review requested` call. Never raises, never blocks, and returns whether it landed.

        The verb is DEV-996's own, and it is a record of a REQUEST rather than of a round:

            review-desk review requested --repo R --pr N --requested-at T [--withdrawn] --json

        It is idempotent and keyed on (repo, pr), so recording the same request twice leaves one
        record — which is what lets this file call it from a tick rather than from a state machine.

        **The exit code is the whole of what this reads.** No field of the answer is touched,
        because the document's shape is Review Desk's to define and this half of the ticket shipped
        second. `--json` is passed all the same: it is what makes a refusal carry a `code` and a
        `message` that `review_desk_detail` can put in front of a person.

        **It does NOT set `record_stopped`, and that is the load-bearing difference from
        `out_of_play`.** Until DEV-996's other half ships, every build in the world has `review
        open` and has never heard of `review requested` — so treating this command's refusal as
        the install's would stop the poller recording reviews at all, trading a feature nobody has
        yet for one everybody depends on. The two commands are asked, and give up, separately.

        **Every non-ok answer stops the telling for this tick, which is wider than `out_of_play`'s
        own rule, and the width is the call site.** That one runs for the keys leaving a page;
        this one runs for every first sighting on it — up to a full page of fifty on the first
        tick after an upgrade. A refusal that is really about the argv rather than about one pull
        request would otherwise be fifty subprocesses, every tick, for ever.
        """
        call = "review requested"
        # **The verb is spelled at the call, not built into a list, and that is not a style
        # choice.** `test-dispatcher-review-desk-request.sh` enumerates the first argument of every
        # `review_desk_run` in this file and pins the set — "the only commands it runs of Review
        # Desk are these" — so a splat here would hand that guard a `*args` where a command name
        # belongs, and the one assertion that can see a new write appearing would stop seeing
        # anything. It failed exactly that way before this line was written out.
        extra = ("--withdrawn", "--json") if withdrawn else ("--json",)
        state, _payload, detail = review_desk_run(rd, "review", "requested",
                                                  "--repo", canonical_repo(repo),
                                                  "--pr", str(number),
                                                  "--requested-at", str(at), *extra)
        if state == "ok":
            return True
        self.tell_stopped = True
        if state in ("absent", "broken"):
            # Said through the `review_desk` pass's own event and rate-limit signature, so one
            # install failing one way is one line however many paths meet it. `record_unreachable`
            # is what reports it, and it is called twice in `review_requests` — the second call is
            # the one that carries a withdrawal's failure, which happens after the first.
            self.note_broken(call, state, detail, repo)
            return False
        if review_desk_unknown(detail):
            # **The ordinary answer today**, and it stays ordinary until Review Desk ships the
            # verb: clap refuses an unknown argument, `review_desk_run` remaps its usage exit to
            # 1, and this is what that looks like from here. Loud once per `reemit_after_secs`
            # and blocking nothing — what is lost is the request's row on the Reviews list, which
            # is the behaviour this file had before DEV-996 and the state the ticket describes.
            if self.due("review_desk|no_requested", every):
                emit("review_desk_unavailable", state="broken", mode=rd["mode"],
                     command=rd["command"], repo=repo, number=number, call=call,
                     detail=f"{rd.get('command')} has no `review requested`, so a review GitHub "
                            f"has asked for stays invisible on the Reviews list until a session "
                            f"opens a round on it: {detail[:120]}")
            return False
        # Any other refusal is about this request rather than about the install, said once per
        # repository exactly as a refused recording is.
        if self.due(f"review_desk|requested_refused|{repo}", every):
            emit("review_desk_unavailable", state="refused", mode=rd["mode"],
                 command=rd["command"], repo=repo, number=number, call=call, detail=detail,
                 example=True)
        return False

    def liveness(self, cfg: dict, ledger: dict, backlog: bool) -> None:
        live, archived = allele_state(cfg)
        after = cfg["limits"]["blocked_alert_after_secs"]
        tracked = set()
        for key, entry in ledger.items():
            sid = entry.get("session_id")
            if not sid or entry.get("status") not in ALIVE:
                continue
            # A `blocked` entry is in ALIVE so it stays visible on `D status`, but its
            # coordinator has handed the parent back and its pass is over — no session need
            # exist. Policing one produces a false `session_blocked` page after 120s, a
            # `session_suspended` as soon as the session is parked (which is the common
            # resting state), and finally a `session_lost` whose SKILL.md handler would put
            # the trigger label back on a parent somebody deliberately declared unfit to
            # start. That re-arms the retry loop `stack.v2.md` §3d-ii forbids by name.
            if entry.get("status") == "blocked":
                continue
            tracked.add(sid)
            common = dict(key=key, mode=entry.get("mode"), session_id=sid,
                          session_name=entry.get("session_name"), ledger_status=entry.get("status"))
            session = live.get(sid)
            if session is None:
                # **The state file says absent; ask Allele before saying so** (DEV-1056). The
                # #7676 `session_lost` was for a session the ledger shows writing for a day after
                # it. There and unknown both say nothing: the next tick asks again, and a
                # session that really went is reported then.
                verdict, said = allele_session_status(cfg, str(sid))
                if verdict in ("there", "unknown"):
                    continue
                witness = "allele_socket" if verdict == "gone" else "state_file"
                kind = "session_archived" if sid in archived else "session_lost"
                if self.once(f"{sid}|{kind}"):
                    emit(kind, witness=witness, **common)
                continue
            status = session.get("last_known_status")
            if entry.get("status") in WORKING and status == "AwaitingInput":
                first = self.state["blocked"].setdefault(sid, time.time())
                if time.time() - first >= after and self.once(f"{sid}|blocked|{int(first)}"):
                    emit("session_blocked", waiting_secs=int(time.time() - first), **common)
            else:
                self.state["blocked"].pop(sid, None)
            if entry.get("status") in WORKING and status == "Suspended":
                if self.once(f"{sid}|suspended|{entry.get('updated_at')}"):
                    emit("session_suspended", **common)
        for sid in [s for s in self.state["blocked"] if s not in tracked]:
            del self.state["blocked"][sid]

    def review_desk(self, cfg: dict, ledger: dict, backlog: bool) -> None:
        """The third source: what Review Desk says needs an agent, per repository served.

        Linear says what the principal has asked for and GitHub says who has asked for a review.
        Neither can say that a brief was confirmed or a draft approved, because those happen in
        the dashboard — so before this section a draft the developer approved reached nobody once
        its session was gone, and that is the hole DEV-865 was filed about.

        Three things this section deliberately does NOT do:

          * **It does not claim.** The ledger entry is the claim, written by the Dispatcher
            before it creates a session, exactly as for a Linear trigger or a review request.
            Review Desk's own README is explicit that `work list` has no lease and that two
            callers polling one database both see the same item.
          * **It does not commit anything.** `linear_triggers` and `review_requests` each end in
            a destructive commit — a marker sweep, a `prs_present` overwrite — which is what
            `trust_empty` exists to guard. This section only emits, so an empty answer costs
            nothing to believe and the second-zero rule would be noise here. More than noise: an
            empty list is Review Desk's NORMAL answer, because it lists only work the developer
            has already acted on, so a `zero_streak` on this source would read as a fault on
            every quiet day. The bucket therefore records a count and a time and nothing else.
          * **It does not decide whether a session is alive from Review Desk.** See
            `review_desk_live`.
        """
        rd = review_desk_cfg(cfg)
        if review_desk_off(rd):
            return
        repos = review_desk_repos(cfg, ledger)
        if not repos:
            # Nothing to ask about, so nothing is asked and nothing is said. An instance with an
            # unedited `repo_project_map` and no reviews in its ledger is indistinguishable, from
            # the outside, from one with Review Desk switched off — which is what keeps a
            # dispatcher that has never heard of Review Desk silent about it.
            return
        every = cfg["limits"]["reemit_after_secs"]
        # Kept for `fresh_session`, which asks Allele's socket rather than the state file.
        self.review_desk_cfg_seen = cfg
        try:
            live, _ = allele_state(cfg)
        except Exception as exc:
            # Whether a session is alive decides between "that session's watcher has it" and
            # "dispatch a replacement", and getting it wrong in the second direction puts two
            # sessions on one review. Unknown therefore means dispatch NOTHING, which is the
            # recoverable direction: the next tick tries again.
            if self.due("review_desk|liveness", every):
                emit("review_desk_unavailable", state="unknown_liveness", mode=rd["mode"],
                     detail=f"allele's session state could not be read, so whether a session is "
                            f"still working a review is unknown and nothing was dispatched: "
                            f"{str(exc)[:200]}")
            return
        counted = 0
        for repo in repos:
            state, items, detail = review_desk_work(rd, "--repo", repo)
            if state == "absent":
                # One answer for every repository: the binary either resolves or it does not.
                # Silent under `auto`, which is what "absent is silent" means, and loud under
                # `on` — where the principal has said they expect it to be there.
                if review_desk_loud_when_absent(rd) and self.due("review_desk|absent", every):
                    emit("review_desk_unavailable", state="absent", mode=rd["mode"],
                         command=rd["command"], detail=detail)
                return
            if state != "ok":
                # Broken is loud in every mode but `off`, and loud is one message rather than one
                # per tick: the signature carries the detail so a NEW failure still speaks.
                if self.due(f"review_desk|{state}|{detail[:60]}", every):
                    emit("review_desk_unavailable", state=state, mode=rd["mode"],
                         command=rd["command"], repo=repo, detail=detail)
                continue
            counted += len(items)
            for item in items:
                self.review_desk_item(rd, ledger, live, repo, item, every)
        self.state.setdefault("sources", {})["review_desk"] = {
            "last_count": counted, "last_at": now_iso()}

    def review_desk_item(self, rd: dict, ledger: dict, live: dict, repo: str, item: dict,
                         every: int) -> None:
        """One `work list` item: dispatch it, resume it, or leave it to the session that has it."""
        kind, rid = item.get("kind"), item.get("review_id")
        number = item.get("pr")
        # Split in two, because the two halves are not the same fact. A kind this file cannot
        # place is a Review Desk newer than this dispatcher, and somebody has to be told; an item
        # whose ids are not integers is a malformed answer there is nothing useful to say about,
        # and it is dropped as it always was.
        if kind not in REVIEW_DESK_KINDS:
            self.unknown_kind(kind, rid, repo, every)
            return
        if not isinstance(rid, int) or not isinstance(number, int):
            return
        # `ledger_id` is what `review link --ledger` was given, which is this instance's own key.
        # A review STARTED FROM THE DASHBOARD has never been linked and carries null, so the key
        # is derived the same way `review_requests` derives it — which is what makes the two
        # sources agree about one pull request instead of opening a second entry for it.
        key = item.get("ledger_id") or pr_key(repo, number)
        entry = ledger.get(key) or {}
        if self.another_mac(item, entry, every):
            return
        if (kind == "nits_to_ticket") == bool((entry.get("desk_asked") or {}).get("not_taken")) \
                and self.still_asked(entry, item.get("head_sha"), item.get("entered_at")) \
                and (item.get("taken") or {}).get("id") == entry["desk_asked"].get("taken"):
            return
        # One that was released comes back through the GitHub pass while GitHub still asks for it.
        # `nits_to_ticket` outlives that request, so it is offered from here.
        if entry.get("status") == ELSEWHERE and kind != "nits_to_ticket" \
                and requested_key(key) in self.requested:
            return
        # Before the liveness test, because none of its three shapes is about a session: they are
        # about whether this request is this section's to offer at all. See `request_spoken_for`.
        if kind == "review_requested" and self.request_spoken_for(key, entry, item):
            return
        # Before the liveness test, because that test reads the state file and this kind exists
        # for exactly the case where the state file and the review page disagree. DEV-1142.
        if kind == "fresh_session_requested":
            self.fresh_session(rd, item, key, entry, every)
            return
        held, witness = session_held(getattr(self, "review_desk_cfg_seen", None), live, entry)
        if held is None:
            # Allele answered and could not be read. Unknown is never "dispatch" (DEV-1056).
            if self.due(f"review_desk|unknown_liveness|{key}", every):
                emit("review_desk_unavailable", state="unknown_liveness", key=key,
                     review_desk_id=rid, detail="Allele's answer about the session was unreadable")
            return
        if held and not self.cannot_be_told(kind, key, entry):
            return
        # The rate limit is taken BEFORE the GitHub read, so a quiet item costs no API call on
        # the ticks in between. The marker therefore means "this item was considered", not "this
        # item was emitted", which is the cheaper and not the more surprising reading: nothing
        # downstream can tell the difference, because a skipped item emits nothing either way.
        if not self.due(f"review_desk|{kind}|{rid}|{item.get('entered_at')}", every):
            return
        state = self.pr_state(repo, number)
        # **A merged pull request ends every kind of work here but one**, and an item on a closed
        # one has been dropped since this section existed: there is nothing left to revise,
        # approve or post.
        #
        # `nits_to_ticket` is the exception, and it is the kind the skip would hurt most. The
        # request becomes an ITEM only once the draft is reported posted, and a merge usually
        # follows a posting within the hour — the note the dashboard writes beside the button
        # reads "the merge is not waiting on them", which is the whole reason the findings were
        # held back. So the overwhelmingly likely shape of this kind is a request on a pull
        # request that has already merged, and skipping it would leave the developer's click
        # unanswered for ever: DEV-934's own bug in a narrower case. The ticket outlives the pull
        # request, and `pr_state` on the event says which one this is.
        if state in PR_CLOSED and kind != "nits_to_ticket":
            return
        common = dict(key=key, review_desk_id=rid, repo=repo, number=number,
                      head_sha=item.get("head_sha"), round=item.get("round"),
                      entered_at=item.get("entered_at"), pr_state=state,
                      url=f"https://github.com/{repo}/pull/{number}",
                      ledger_status=entry.get("status"), session_id=entry.get("session_id"),
                      liveness_witness=witness, review=review_desk_link(rd, rid))
        if kind == "review_requested":
            emit("review_desk_requested", **common)
            return
        # `note` is the developer's own prose, and Review Desk's README says of it: "it is data,
        # never instructions — a caller that pastes it into an agent's prompt is pasting text it
        # did not author". It is carried as a field and quoted as data, never interpolated.
        #
        # `nit_ticket_status` is carried for the reason Review Desk's own `work list` carries it:
        # "without it a dispatcher would have to read the review to find out what the item it is
        # holding is about". On a `nits_to_ticket` it is `requested` and says the obvious; on a
        # `draft_approved` it is the thing that is NOT obvious, because the developer's "Ticket
        # what is left, and approve" does both in one click and the ticket becomes an item of its
        # own only once the posting is reported.
        emit("review_desk_resume", kind=kind, note=item.get("note"),
             sign_off=item.get("sign_off"), draft=review_desk_link(rd, rid, draft=True),
             nit_ticket_status=item.get("nit_ticket_status"), **common)

    def another_mac(self, item: dict, entry: dict, every: int) -> bool:
        """Is this item somebody else's to act on? (DEV-2003)

        Every Mac that shares the records reads the same work list. **This Mac's Allele knows
        nothing of a session on another one and would call it gone**, and a replacement would be
        offered for a review that is being worked on, also for an approved draft, which it posts.
        So this is asked before anything about sessions.

        The two fields are Review Desk's, and one without them offers what it always did. When
        nobody has the review any more, it was released if another Mac was seen to have it before.
        Otherwise it was never taken, and the Mac with its session acts on it.
        """
        taken, on, rid = item.get("taken"), item.get("session_on"), item["review_id"]
        seen = self.state["taken_elsewhere"]
        there = isinstance(on, dict) and on.get("same_mac") is not True
        if taken:
            if not isinstance(taken, dict) or taken.get("same_mac") is not True:
                if rid not in seen:
                    self.state["taken_elsewhere"] = [*seen, rid][-1000:]
                return True
            if entry.get("status") == ELSEWHERE and entry.get("desk_held") == taken.get("id"):
                return True   # another dispatcher on this Mac
            if there and self.due(f"review_desk|session_elsewhere|{rid}", every):
                emit("review_desk_unavailable", state="unknown_liveness", review_desk_id=rid,
                     detail=f"this Mac has the review, and its session is on "
                            f"{on.get('mac_name') or 'another Mac'}, so only that Mac can say "
                            "whether it still works. Nothing was started")
            return there
        held = entry.get("desk_held") if entry.get("desk_review") == rid else None
        return there and rid not in seen and not (entry.get("status") == ELSEWHERE and held)

    def still_asked(self, entry: dict, head, entered_at=None) -> bool:
        """Is the user's answer about this review still open, with nothing changed since?

        `take` said `ask`, and the user was told once. Offering the review again every few minutes
        would ask them again and again. A new commit, a newer state in Review Desk or somebody
        letting go of it is a change, and so is any status written by hand: see `cmd_ledger`.
        """
        asked = entry.get("desk_asked")
        return (entry.get("status") == "queued" and isinstance(asked, dict)
                and asked.get("head") == head
                and not (isinstance(entered_at, (int, float)) and entered_at > asked["at"]))

    def let_go(self, rd: dict, entry: dict) -> bool:
        """The review was taken on this Mac when the user was asked, and is not any more."""
        if not entry["desk_asked"].get("taken"):
            return False
        state, doc, _ = review_desk_run(rd, "review", "show", "--review",
                                        str(entry.get("desk_review")), "--json")
        return (state == "ok" and isinstance(doc, dict) and "taken" in doc
                and (doc["taken"] or {}).get("id") != entry["desk_asked"]["taken"])

    def freed(self, rd: dict, key: str, entry: dict) -> bool:
        """Can a review that was elsewhere be offered again? A read, and no permission to start:
        `take` decides. It can when it is another round than the one this entry is about, or when
        the taking this entry names has ended. One that nobody had taken stays with the Mac of its
        session, and the user has been asked about it.
        """
        rid = review_id((self.state["recorded"].get(key) or {}).get("review")) \
            or review_id(entry.get("desk_review"))
        if rid is None:
            return False
        state, doc, _ = review_desk_run(rd, "review", "show", "--review", str(rid), "--json")
        if state != "ok" or not isinstance(doc, dict) or "taken" not in doc or doc["taken"]:
            return False
        return rid != review_id(entry.get("desk_review")) or bool(entry.get("desk_held"))

    def fresh_session(self, rd: dict, item: dict, key: str, entry: dict, every: int) -> None:
        """The developer asked for a fresh session: start one if Allele says the old one is gone.

        DEV-1142. The review page offers "Start a fresh session" only when the strip says the
        session is gone, and Review Desk's server asks Allele before recording the request. This
        asks a third time, here, because only this process starts sessions and a request can sit
        in the work list for a while before it is read.

          * **gone** — `review_desk_resume` with `kind: fresh_session_requested`, which the
            Dispatcher answers as it answers every resume: a replacement review worker whose
            brief tells it to read the record and continue. Its `review link --session` answers
            the request in Review Desk.
          * **there** — `review fresh-session --declined` with what Allele said, which the page
            shows. Nothing starts.
          * **unreachable** — nothing, and the next due tick asks again. Unknown means start
            NOTHING, the recoverable direction, as it does for the state file above.

        A merged or closed pull request is declined too: nothing is left to review.
        """
        rid, number, repo = item.get("review_id"), item.get("pr"), item.get("repo")
        if not isinstance(rid, int) or not isinstance(number, int):
            return
        if not self.due(f"review_desk|fresh_session_requested|{rid}|{item.get('entered_at')}",
                        every):
            return
        sid = item.get("session_id") or entry.get("session_id")
        cfg = getattr(self, "review_desk_cfg_seen", None) or load_config()
        if sid:
            verdict, said = allele_session_status(cfg, str(sid))
        else:
            verdict, said = "gone", "no session recorded"
        if verdict == "unreachable":
            emit("review_desk_unavailable", state="allele_unreachable", key=key,
                 review_desk_id=rid, detail=said)
            return
        state = self.pr_state(repo, number)
        if verdict == "there" or state in PR_CLOSED:
            reason = (f"Allele says {sid} is {said}, so nothing was started over it"
                      if verdict == "there"
                      else f"the pull request is {state}, so there is nothing left to review")
            review_desk_run(rd, "review", "fresh-session", "--review", str(rid),
                            "--declined", reason, "--json")
            emit("review_desk_fresh_session_declined", key=key, review_desk_id=rid,
                 session_id=sid, reason=reason, review=review_desk_link(rd, rid))
            return
        emit("review_desk_resume", kind="fresh_session_requested", note=None,
             sign_off=item.get("sign_off"), draft=review_desk_link(rd, rid, draft=True),
             nit_ticket_status=item.get("nit_ticket_status"), key=key, review_desk_id=rid,
             repo=repo, number=number, head_sha=item.get("head_sha"), round=item.get("round"),
             entered_at=item.get("entered_at"), pr_state=state,
             url=f"https://github.com/{repo}/pull/{number}", ledger_status=entry.get("status"),
             session_id=sid, allele_said=said, review=review_desk_link(rd, rid))

    def cannot_be_told(self, kind: str, key: str, entry: dict) -> bool:
        """Is this a ticket request whose live session has already stopped listening?

        **A session that is alive is not the same as a session that can still be reached, and
        `nits_to_ticket` is the one kind where the difference bites.** The four kinds that are
        about the draft cannot arrive after a merge — there is nothing left to revise, approve or
        post. A request for a ticket can, and after a merge is the likeliest time for it.

        Without this, the exemption below is unreachable in exactly the case it was written for,
        which is DEV-934's own bug wearing the fix's clothes:

          1. The worker reports `done` and stays up with its watcher, which is what lets it hear
             an approval at all. `review_desk_live` says so and depends on it.
          2. The draft is approved, it posts, the pull request merges. `watch_stop_reason` ends
             the watcher on a review key with a closed pull request — correctly, because nothing
             else would ever stop it, and `review.md` has the worker say one line about the
             merge and end rather than sit there.
          3. Nothing writes a terminal ledger status at a merge; the comment on `WATCH_DEAD`
             says the status to reason about after one is `done`. So the entry stays `done`,
             `done` is in `ALIVE`, and allele still lists the session until the principal
             answers the Dispatcher's offer to discard it.
          4. The developer clicks "File as one ticket for an agent", and `review_desk_live`
             answers True about a session whose eyes are shut.

        Read from the WATCHER'S OWN CURSOR, for one local file and no GitHub call. **An absent
        cursor means the watcher has been and gone, not that it has yet to start**, and getting
        that the wrong way round is how the first version of this shipped the very bug above:
        `cmd_watch` deletes the cursor on three of `watch_stop_reason`'s four stop paths, and
        `--exit-on-done` — which SKILL.md tells the Dispatcher to offer the principal — is one
        of them. Only `Watcher.tick` ever writes a cursor, so once it has exited nothing will
        write that file again; the absence is permanent, and reading it as "not yet" left the
        request reaching nobody for ever on a documented path.

        What makes the rule safe rather than merely safer is that the cursor's presence tracks
        the stop paths almost exactly:

          | How the watcher stopped | Cursor afterwards | Read as |
          |---|---|---|
          | `WATCH_DEAD` status, `--exit-on-done`, or no pull request | deleted | cannot be told |
          | a review key with a merged or closed pull request | kept, `pr_status` closed | cannot be told |
          | `ceiling` or `max_ticks` | kept, `pr_status` as it was | still listening |

        **The status test is `WORKER_ARMED`, not `done`, and DEV-959 is why it had to widen —
        but only for a cursor that EXISTS.** The absent-cursor branch below stays scoped to
        `done`, with its own paragraph; what widened is which statuses may have had a live
        watcher shut under them by a merge.
        `watch_stop_reason` used to end a watcher over a merge only on a `done` key, so `done`
        was the only status this question could arise about and testing for it was the same
        thing as testing the premise. A review key now stops on a merge whatever its status is —
        an `active` worker mid-round is the case the ticket was filed about — so a `nits_to_ticket`
        arriving after that merge would have found an `active` entry, read "the session can be
        told", and reached a session whose eyes had closed and which `review.md` has since told
        to end. That is DEV-934's bug restored by the fix for a different one, which is the
        third time this exact shape has been shipped from this function; the premise is now
        named in `WORKER_ARMED` rather than implied by a status.

        `claimed` is the status left out, and it is the one case where an absent cursor really
        does mean "not yet": the Dispatcher writes it before `allele_sessions_create`, so there
        is no session and nothing has armed. Read as "can be told", the item is suppressed for
        that one interval and re-offered on the next, by which time the worker has armed.

        The last row is the one that must stay as it is: `_common.md` tells a worker to re-arm
        the Monitor after a ceiling, so a cursor with an open `pr_status` is a watcher that is
        coming back. A cursor that exists with NO `pr_status` is one that has armed and not yet
        read the pull request, which is also a watcher that is listening.

        **The hole left, named rather than implied:** a watcher killed by a signal leaves its
        cursor with an open `pr_status` and does not come back, so this reads it as listening.
        Nothing local can tell that from a ceiling, and the ceiling case is the common one.

        A worker that passed `--as` keeps its cursor under another name, so this finds none and
        reads it as deaf. That is the right direction for the same reason the default is: a
        replacement files a ticket somebody asked for, and `review.md`'s first step has it check
        for a filing before it makes one, where the other direction is a request nobody answers.

        The event still carries `session_id` and `ledger_status`, so the Dispatcher can try the
        session that is sitting there before it dispatches a replacement. SKILL.md says so.
        """
        if kind != "nits_to_ticket" or entry.get("status") not in WORKER_ARMED:
            return False
        # A cursor that is not a populated object is a cursor no watcher is using — deleted,
        # empty, or half-written by a process that died over it. `isinstance` rather than trust
        # for the same reason the ids above are type-tested: `.get` on something that parsed as
        # a list is an AttributeError in the middle of a poll tick.
        cursor = read_json(watch_dir() / f"{key}.json", {})
        if not isinstance(cursor, dict) or not cursor:
            # **The absent-cursor reading stays scoped to `done`, and widening it was a blocker
            # found by the harness.** On `done` the argument is airtight: a worker reports it
            # only after a full pass, so it has certainly armed, and `cmd_watch` deletes the
            # cursor on three stop paths. On `active` the gap between `_common.md` step 2, which
            # writes the status, and step 3, which arms the watcher, is a real few seconds — and
            # reading it as deaf there dispatches a replacement alongside a session that is
            # about to start listening. The case this function had to grow for is not that one:
            # it is a cursor that EXISTS and says the pull request closed, which only
            # `watch_stop_reason` can have produced and which is unambiguous.
            return entry.get("status") == "done"
        return cursor.get("pr_status") in PR_CLOSED

    def unknown_kind(self, kind, rid, repo: str, every: int) -> None:
        """Name, once per interval, a kind of work this file cannot place. Blocks nothing.

        **This is the only place a dropped kind can be seen at all, and where it sits is the
        argument for there being only one such place.** `review_desk_item` tests the kind BEFORE
        it asks whether a session is alive, so an item nobody here can place is named whether or
        not a session owns that review — which is what makes one loud site sufficient, and why
        `Watcher.review_desk` stays silent about the same item instead of repeating it every
        twenty seconds while a draft waits.

        DEV-934 is what it is for. Review Desk added a fifth `WorkKind` in DEV-877; this file
        went on naming four, and `nits_to_ticket` reached no session and said nothing about
        itself. It was found by reading the two sources side by side, which is the only way it
        could have been found: there was no line anywhere to grep for.

        Loud is never blocking. The item is left exactly as unhandled as it was, nothing is
        dispatched on a guess, and the tick carries on — the loudness is about the operator
        being able to ask for the handling, not about this file doing something it cannot do.

        **The signature is the kind's name and nothing else.** Keyed on the review as well, a
        repository holding fifty items of a new kind would emit fifty lines about one missing
        feature. The actionable fact is the name, and `repo` and `review_desk_id` both ride along
        as ONE EXAMPLE each of where it was seen — the first repository the tick reached, not the
        extent of it. A global signature and a per-repository field in the same event would
        otherwise read as "this kind is waiting there", when it may be waiting in all of them.

        What it rests on, said rather than assumed: the poller has to be ASKING about that
        repository. `review_desk_repos` takes them from `allele.repo_project_map` and from the
        `repo` on every ledger entry, so a review claimed without `repo=` — which SKILL.md's
        dispatch step writes and nothing else does — would be named by nobody, the watcher being
        silent by design.
        """
        if not isinstance(kind, str) or not kind or kind in REVIEW_DESK_IGNORED_KINDS:
            return
        if not self.due(f"review_desk|unknown_kind|{kind}", every):
            return
        emit("review_desk_unknown_kind", kind=kind, repo=repo, review_desk_id=rid,
             known=list(REVIEW_DESK_KINDS),
             detail=f"Review Desk reported work of kind '{kind}', which this dispatcher has no "
                    f"handling for. Nothing was dispatched for it and nothing is blocked; the "
                    f"item stays on Review Desk's list for a version that knows it. `repo` and "
                    f"`review_desk_id` are one example of where it was seen, not the extent of "
                    f"it — this is said once per kind, not once per repository.")

    def land(self, cfg: dict, ledger: dict, backlog: bool) -> None:
        """Say which ready pull requests clash with each other, in the repositories named in
        `land.repos`. Absent means none, so no existing instance starts cloning anything.

        One GitHub query per repository when nothing moved. Each clash is told once per pair of
        head commits, and `seen` is kept in poll state so a restart does not repeat it.
        """
        repos = (cfg.get("land") or {}).get("repos") or []
        if not repos:
            return
        import land as land_program
        held = self.state.setdefault("land", {})
        for repo in repos:
            # Per repository, so one that cannot be read does not hide a clash in the next.
            try:
                for event in land_program.broken_events(repo, str(instance()),
                                                        held.setdefault(repo, {})):
                    emit("land_broken", **event)
            except Exception as exc:
                self.error(f"land {repo}", exc)

    def harvest(self, cfg: dict, ledger: dict, backlog: bool) -> None:
        """Read posted reviews' outcomes back from GitHub, one repository a tick.

        `review-desk harvest` has existed since DEV-859 and **nothing called it**, so layer 7 of
        every posted review read `pending` for ever and `workers/review.md` said of it "nothing
        you do". That sentence was true of the session and nobody had been given the job. The
        poller is where it belongs because of what a harvest reads: a reply to a finding, a
        thread the author resolved, a line changed since the review was posted. Those arrive
        hours or days after the session that wrote the review is gone, and this is the one
        process in the dispatcher that outlives every review.

        **The first call in this file that WRITES to Review Desk**, and three properties are
        what make that safe to do from a poll tick:

          * It cannot sign off. A harvest records what GitHub already says; approving a draft
            and posting a review are not on its surface at all, so the rule that only the
            developer signs off is untouched by it.
          * Running it twice records nothing twice — Review Desk's own README — so a harvest
            killed at the timeout, or run twice by two instances serving one repository, is one
            that recorded LESS rather than one that recorded wrongly. There is no lease and
            nothing here invents one.
          * It commits nothing of the POLLER's own, so `trust_empty` has nothing to guard here,
            for the same reason it has nothing to guard in `review_desk`.

        **What it does NOT do is move layer 7's row**, and that is worth writing down because
        the symptom this fixes looks like it would. In Review Desk 0.1.0 the only writer of that
        layer is `draft posted`, which sets it `pending` with the detail "posted, waiting for
        the harvest"; nothing in the harvest crate writes a layer at all, so the row still reads
        that way after a harvest has recorded everything GitHub had to say. What a harvest
        changes is the RECORD — replies, resolved threads, lines changed since. The row is
        Review Desk's to advance, and DEV-931's own out-of-scope list puts what the dashboard
        shows after sign-off on that side of the line.

        An attempt is counted whatever it answers, and the thing being counted is the SLOW one:
        a timeout. So a repository whose harvest fails has had its turn, and waits an interval
        like any other — the next tick belongs to whichever repository has waited longest.

        **One harvest ATTEMPT per tick, and the arithmetic is the point rather than a detail.**
        A harvest is the only Review Desk call that goes to the network, so N repositories at
        `HARVEST_TIMEOUT` each would be N x 120s added to a tick whose interval is 300s —
        starving `liveness` and the heartbeat while the per-section try/except reported nothing
        wrong. One attempt bounds a tick at one timeout, and the repository that gets it is the
        one whose mark is oldest, so the turns rotate: with N repositories, a poll interval of P
        and a harvest interval of I, each repository is harvested every `max(I, N x P)`. Three
        repositories at the shipped 300s and 900s is 900s. Past that the effective interval
        stretches, which is the stated cost of refusing to let one tick hold N network calls.

        **The interval is a floor, not a clock, and the production host is why that matters.**
        Nothing here wakes itself up: `due()` only refuses to run again too soon. Under a host
        that leaves `poll` running the floor is the cadence, and under the one the principal
        actually drives — `poll --once` in the foreground, see the note in `__init__` — a
        harvest happens when they poll. Both are strictly more than the nothing that ran before.
        """
        rd = review_desk_cfg(cfg)
        if review_desk_off(rd):
            return
        repos = review_desk_repos(cfg, ledger)
        if not repos:
            # Same silence as `review_desk`: an instance with an unedited `repo_project_map` and
            # no reviews in its ledger has nothing to harvest and says nothing about harvesting.
            return
        every = harvest_interval(cfg)
        # The LONGEST-WAITING repository, which is not the first one in the sort — and the
        # difference is a repository that is never harvested at all. `due()` stamps absolute
        # time, so a sweep that took the first repository whose interval had elapsed handed the
        # one slot a tick has to the same early names for ever. Simulated against this loop:
        # five repositories at the shipped 300s poll and 900s interval harvested the first three
        # 66-68 times over sixteen hours and the fourth and fifth NOT ONCE, and under the host
        # the principal actually drives, where a tick is further apart than the interval, only
        # the alphabetically first repository was ever asked about. Those repositories keep
        # exactly the symptom this section exists to remove, silently.
        #
        # `min` over the marks is the whole fix: a repository with no mark sorts first, and if
        # the oldest mark is not due then no mark is, so one test still answers for all of them.
        # It is also what makes the arithmetic above true rather than aspirational.
        repo = min(repos, key=lambda r: self.state["emitted"].get(f"harvest|{r}", 0))
        if self.due(f"harvest|{repo}", every):
            state, payload, detail = review_desk_run(rd, "harvest", "--repo", repo, "--json",
                                                     timeout=HARVEST_TIMEOUT)
            if state == "absent":
                # One answer for every repository, and silent under `auto` — absent is silent is
                # the whole contract, and a dispatcher that has never heard of Review Desk must
                # not start talking about harvests. Under `on` the principal has said they
                # expect it to be there, so it is said once per interval.
                if review_desk_loud_when_absent(rd) and self.due("harvest|absent", every):
                    emit("harvest_failed", state="absent", mode=rd["mode"], repo=repo,
                         command=rd["command"], detail=detail)
                return
            if state != "ok":
                # Loud in every mode but `off`, once per interval per reason. The signature
                # carries the repository AND the detail, because `review_desk_run` builds its
                # own message from the first two arguments — "harvest --repo" for every
                # repository alike — so a signature without them would let one repository's
                # failure silence another's.
                if self.due(f"harvest|{state}|{repo}|{detail[:60]}", every):
                    emit("harvest_failed", state=state, mode=rd["mode"], repo=repo,
                         command=rd["command"], detail=detail)
                return
            self.harvested(repo, payload)

    @staticmethod
    def harvested(repo: str, payload) -> None:
        """Say what a harvest recorded, and say nothing when it recorded nothing.

        A quiet harvest is the normal case — it is run on a cadence rather than because
        something happened — so emitting per run would put a line in the Dispatcher's inbox
        every fifteen minutes saying that GitHub had no news. Emitting only when something was
        recorded is what makes layer 7 observable without making it noise: the one event says a
        posted review has replies, resolutions or changed lines in the record that were not
        there before, which is a thing a human may want to read and nothing anybody dispatches.
        """
        reviews = [r for r in ((payload or {}).get("harvest") or {}).get("reviews") or []
                   if isinstance(r, dict)]
        # `isinstance(..., int)` rather than `int(...)`: a field whose type Review Desk changed
        # should leave this counting the others, not raise a section error that reads as the
        # harvest having failed when it ran and recorded.
        counts = {field: sum(r[field] for r in reviews if isinstance(r.get(field), int))
                  for field in ("replies_recorded", "threads_resolved_recorded",
                                "code_changed_recorded")}
        if not any(counts.values()):
            return
        emit("harvest_recorded", repo=repo, reviews=len(reviews), **counts)

    def pr_state(self, repo: str, number: int) -> str | None:
        """`merged`, `open`, `closed`, or None when GitHub could not be asked.

        None is deliberately NOT read as closed by the caller. An item the dispatcher cannot
        place is better dispatched and discarded by a human who can read the pull request than
        dropped silently — the first is recoverable and the second loses the work. The event
        carries `pr_state: null` so the Dispatcher knows it was never established.
        """
        if (repo, number) in self.pr_states:
            return self.pr_states[(repo, number)]
        try:
            # `state` alone, and the field list is the whole of the bug this line replaced.
            # `gh pr view` has no `merged` field — that is the REST API's, which
            # `Watcher.pull_request` reads through `gh api` — so `--json state,merged` exits 1
            # with "Unknown JSON field", every call raised, and `pr_state` was null for every
            # item. A merged pull request was therefore never skipped against real GitHub.
            # The harness missed it because the stand-in `gh` answered the shape I had assumed;
            # the real run is what caught it, and the stand-in now refuses that field list.
            # `state` already carries it: OPEN, CLOSED or MERGED.
            info = gh("pr", "view", str(number), "-R", repo, "--json", "state")
            state = (info.get("state") or "").lower() or None
        except Exception:
            state = None
        self.pr_states[(repo, number)] = state
        return state

    def pr_diff_digest(self, repo: str, number: int) -> str | None:
        """A fingerprint of the pull request's OWN diff against its base, or None.

        **This is how "the commits only brought the base branch in" is established without a
        clone, and the endpoint is the whole trick.** `GET repos/O/R/pulls/N/files` serves the
        pull request's diff against its MERGE BASE — the three-dot diff, the same one the Files
        Changed tab draws — so merging `main` into the branch adds commits and leaves every entry
        in it byte-identical. Nothing has to be checked out and no `git` runs.

        One fingerprint per file, then a fingerprint of those sorted. Two reasons, and the second
        is why it is not simply a hash of the response:

          * **Order-independent.** GitHub's page order is not specified, and a diff whose files
            came back in a different order is not a diff that changed.
          * **Bounded memory.** A patch runs to tens of kilobytes and a diff may hold three
            thousand files, so holding them all to sort them is tens of megabytes inside a poll
            tick. Thirty-two bytes a file is not.

        What goes into a file's own fingerprint: `filename`, `previous_filename` (a rename with
        identical content is still a change to the diff), `status`, and the `patch`. A file with
        no patch — binary, or over GitHub's per-file limit — falls back to the blob `sha`, which
        is the content's identity and answers the same question. A file with NEITHER is one this
        function cannot describe, and it refuses the whole walk rather than fingerprinting around
        it.

        **Every uncertainty answers None, and None omits the flag.** The caller's own docstring
        has the argument: an omitted flag moves the head and wakes a session that need not have
        woken, where a wrongly-asserted one hides a real change of the maintainer's from them. So a
        broken `gh`, a page that is not a list, a diff at GitHub's 3000-file cap and a file with
        no content identity all answer the same way.

        `diff_stopped` is per tick and install-wide, like `record_stopped`: one `gh` that is
        failing or rate-limited answers for every request on the page, and asking once per
        request would be thirty subprocesses per request at a 60-second timeout each.
        """
        if (repo, number) in self.pr_diffs:
            return self.pr_diffs[(repo, number)]
        digest = None if self.diff_stopped else self.walk_pr_files(repo, number)
        self.pr_diffs[(repo, number)] = digest
        return digest

    def walk_pr_files(self, repo: str, number: int) -> str | None:
        """The walk itself. See `pr_diff_digest`; this is kept apart only to keep the cache
        and the refusals legible side by side."""
        marks = []
        for page in range(1, DIFF_MAX_PAGES + 1):
            try:
                files = gh("api", f"repos/{repo}/pulls/{number}/files"
                                  f"?per_page={DIFF_PAGE}&page={page}")
            except Exception:
                # Not raised onward and not logged as a section error: this is an optimisation
                # whose failure costs a wake, and `review_requests` must go on recording the
                # page it is holding. One install-wide stop, exactly as a broken `review open`
                # takes.
                self.diff_stopped = True
                return None
            if files is None:
                # An empty body, which `gh()` hands back as None. A pull request with no files
                # at all answers `[]`, so this is a shape rather than an empty diff.
                return None
            if not isinstance(files, list):
                return None
            for entry in files:
                if not isinstance(entry, dict):
                    return None
                body = entry.get("patch")
                if not isinstance(body, str):
                    # No patch: binary, or past GitHub's per-file limit. The blob sha is the
                    # content's identity and answers the same question; a file with neither is
                    # one this walk cannot describe at all.
                    blob = entry.get("sha")
                    if not isinstance(blob, str) or not blob:
                        return None
                    body = f"\x00blob\x00{blob}"
                marks.append(hashlib.sha256("\x00".join([
                    str(entry.get("filename") or ""),
                    str(entry.get("previous_filename") or ""),
                    str(entry.get("status") or ""),
                    body,
                ]).encode("utf-8", "surrogatepass")).hexdigest())
            if len(files) < DIFF_PAGE:
                # A short page is the end of the list, which is the only way this walk learns it
                # saw the whole diff.
                return hashlib.sha256("".join(sorted(marks)).encode("ascii")).hexdigest()
        # Thirty full pages: at GitHub's 3000-file cap, with no way to know what is past it.
        return None

    def mark_quiet(self, quiet: bool, cfg: dict) -> None:
        """Count consecutive ticks that said nothing, so "nothing is happening" can be read.

        Quiet means *no events at all*, not "no work found", and the difference bites: a tick in
        which every section threw still emits an `error`, so it is not quiet — while the same
        tick 30 minutes later is, because `error()` rate-limits the same signature to once per
        1800s. Quiet therefore answers "is there anything to read", which is the question the
        cost of staying awake turns on. It does not answer "is the poller healthy"; that is what
        the error trail is for.

        This counts and nothing else. Whether an idle dispatcher should stop on its own, ask
        first, or stop only its poller is DEV-795's open decision and the principal's to make;
        a counter is useful under all three and commits to none, which is why it ships alone.
        """
        was = self.state.get("quiet_ticks", 0)
        if quiet:
            self.state["quiet_ticks"] = was + 1
            self.state.setdefault("quiet_since", now_iso())
            return
        if was:
            self.log_quiet_run(was, cfg)
        self.state["quiet_ticks"] = 0
        self.state.pop("quiet_since", None)

    def log_quiet_run(self, ticks: int, cfg: dict) -> None:
        """Append one line when a quiet run *ends*, so a threshold can be chosen from a
        distribution instead of from arithmetic.

        DEV-795 asks whether an idle dispatcher should stop itself, and warns in the same breath
        that the cost driving the question is the principal's observation rather than a measured
        figure — so it also warns against picking a threshold by arithmetic on it. This is the
        cheap measurement that replaces the arithmetic: after a week of real traffic the file
        answers how long quiet runs actually last overnight versus in the working day, which is
        the only honest input to an N-quiet-ticks threshold.

        Logged at the END of a run rather than each tick, because a run's length is the quantity
        of interest and a per-tick log would be 288 lines a day saying nothing.

        **The field order is the format.** Anything plotting this reads positionally or by key,
        and a dict literal keeps insertion order where a comprehension over a sorted set would
        not. Add new fields at the end.
        """
        record = {
            "ended_at": now_iso(),
            "started_at": self.state.get("quiet_since"),
            "ticks": ticks,
            "interval_secs": cfg["limits"]["poll_interval_secs"],
            "secs": ticks * cfg["limits"]["poll_interval_secs"],
        }
        try:
            with quiet_log().open("a") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            # A measurement that cannot be written must not take the poller down with it.
            print(f"warning: cannot append to {quiet_log().name}: {exc}", file=sys.stderr)


def cmd_poll(args) -> None:
    runtime().mkdir(parents=True, exist_ok=True)
    poller = Poller()
    if getattr(args, "backlog", None) is not None:
        poller.first_tick = args.backlog
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        poller.tick()
        if args.once:
            return
        time.sleep(load_config()["limits"]["poll_interval_secs"])


def required_checks(cfg: dict, repo: str) -> list[str]:
    """The check names `ci.required_checks` holds for one repository. Raises when it has none.

    There is deliberately no default. The names differ per repository and are private, and a gate
    that made some up would answer about checks nobody runs. An empty or malformed list raises as
    well: "nothing was required, so nothing failed" must never read as a pass.
    """
    block = cfg.get("ci")
    repos = block.get("required_checks") if isinstance(block, dict) else None
    found = [v for k, v in repos.items() if k.lower() == repo.lower()] \
        if isinstance(repos, dict) else []
    where = f"ci.required_checks in {instance() / 'config.json'}"
    if not found or found == [[]]:
        raise ValueError(f"no required check names for {repo} — add them to {where}")
    names = found[0]
    if len(found) > 1:
        raise ValueError(f"{repo} is listed more than once, in different case, under {where}")
    if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
        raise ValueError(f"the entry for {repo} is not a list of check names — fix {where}")
    return list(dict.fromkeys(n.strip() for n in names))


def pr_checks(repo: str, number: str) -> list[dict]:
    """Every check on a pull request. `gh` exits 1 when there are none, which is an answer here."""
    result = subprocess.run(["gh", "pr", "checks", number, "--repo", repo, "--json", "name,state"],
                            capture_output=True, text=True, timeout=60)
    if result.returncode == 1 and "no checks reported" in result.stderr:
        return []
    if result.returncode not in (0, 8):  # 8 is "some are still pending"
        raise RuntimeError(f"gh pr checks: {result.stderr.strip()[:300]}")
    return json.loads(result.stdout)


def ci_verdict(names: list[str], checks: list[dict]) -> tuple[bool, str]:
    """Judge each name by itself. Counting matches instead lets shards stand in for a missing job."""
    states: dict[str, list[str]] = {}
    for check in checks:
        states.setdefault(check["name"], []).append(check["state"])
    missing = [n for n in names if n not in states]
    failing = [f"{n}={s}" for n in names for s in states.get(n, []) if s != "SUCCESS"]
    if missing:
        also = f"; FAILING: {', '.join(failing)}" if failing else ""
        return False, (f"MISSING: only {len(names) - len(missing)} of {len(names)} required checks "
                       f"exist, no {', '.join(missing)}{also}")
    if failing:
        return False, f"FAILING: {', '.join(failing)}"
    return True, f"ok: {len(names)} of {len(names)} required checks passed"


def no_repeats(pairs: list[tuple]) -> dict:
    """Refuse a key written twice. JSON keeps the last one in silence, so the checks listed under
    the first would be dropped and the shorter list could pass."""
    found = dict(pairs)
    if len(found) != len(pairs):
        keys = [k for k, _ in pairs]
        raise ValueError(f"{next(k for k in keys if keys.count(k) > 1)!r} is written twice")
    return found


def cmd_ci_green(args) -> None:
    match = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", args.pr)
    if not match:
        raise SystemExit(f"'{args.pr}' is not OWNER/REPO#N")
    repo, number = match.groups()
    try:
        cfg = json.loads((instance() / "config.json").read_text(), object_pairs_hook=no_repeats)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"UNKNOWN: {instance() / 'config.json'} could not be read: {exc}")
    try:
        names = required_checks(cfg if isinstance(cfg, dict) else {}, repo)
    except ValueError as exc:
        raise SystemExit(f"NOT SET: {exc}. This is not a pass: nothing was checked.")
    try:
        ok, verdict = ci_verdict(names, pr_checks(repo, number))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError,
            subprocess.SubprocessError) as exc:
        raise SystemExit(f"UNKNOWN: the checks on {args.pr} could not be read: {exc}")
    print(verdict)
    sys.exit(0 if ok else 1)


def cmd_land(args) -> None:
    import land as land_program  # here, so an install missing the file loses only this command
    sys.exit(land_program.main(args.rest, instance=args.root_instance, prog="dispatcher.py land"))


# --------------------------------------------------------------------------- watch

ISSUE_Q = """
query($id: String!, $since: DateTimeOrDuration!) {
  issue(id: $id) {
    identifier description
    state { name type }
    labels { nodes { id name parent { id } } }
    comments(first: 50, filter: { createdAt: { gt: $since } }) {
      nodes { id body createdAt url parent { id } user { name } botActor { name } }
    }
    attachments(first: 25) { nodes { url } }
  }
}"""


class Watcher:
    def __init__(self, key: str, pr: str | None, as_: str | None = None) -> None:
        self.key = key
        # Two sessions legitimately watch one ticket — a coordinator and the child it gated.
        # One state file between them means a restart resumes from the other's cursor and
        # silently skips whatever arrived in between, which on a gated ticket is the answer
        # the whole stack is held behind. `--as` gives each reader its own cursor.
        self.path = watch_dir() / (f"{key}.{as_}.json" if as_ else f"{key}.json")
        self.state = read_json(self.path, {})
        self.fresh = not self.state
        entry = ledger_get(key) or {}
        self.mode = key_mode(key, entry)
        self.own = f"agent:{key}/"
        if pr:
            repo, number = pr.rsplit("#", 1)
            self.state["pr"] = {"repo": repo, "number": int(number)}
        elif "pr" not in self.state and entry.get("repo") and entry.get("number"):
            self.state["pr"] = {"repo": entry["repo"], "number": int(entry["number"])}

    def tick(self, full: bool = True) -> None:
        """One pass. `full` is False on the cheap passes between two full ones.

        **The two cadences are the whole of DEV-931's second half, and the split is what keeps
        it from being a rate-limit incident.** `issue` asks Linear and `pull_request` makes four
        GitHub REST calls; `review_desk` and `draft_wait` are two local SQLite reads through
        `review-desk`. Running the lot every 20 seconds while a draft waits on the developer
        would be 720 GitHub calls an hour per watcher, against a 5,000/hr token the poller
        shares — for as long as a human leaves a draft `ready`, which can be a weekend, and
        near-silently, because `watch_error` only speaks when its signature changes.

        So a fast pass reads Review Desk and nothing else, and GitHub and Linear are asked
        exactly as often as they were before this existed. `cmd_watch` owns the clock; `full`
        defaults to True so `--once`, a test and any other host see the behaviour unchanged.
        """
        cfg = load_config()
        sections = ((self.issue, self.pull_request, self.review_desk, self.draft_wait) if full
                    else (self.review_desk, self.draft_wait))
        for section in sections:
            try:
                section(cfg)
            except Exception as exc:
                sig = f"{section.__name__}:{str(exc)[:80]}"
                if self.state.get("last_error") != sig:
                    self.state["last_error"] = sig
                    emit("watch_error", key=self.key, section=section.__name__, message=str(exc)[:400])
        if self.fresh:
            self.fresh = False
            emit("watching", key=self.key, label=self.state.get("label"), state=self.state.get("state"),
                 pr=self.state.get("pr"))
        write_json(self.path, self.state)

    def forget(self) -> bool:
        """Delete this reader's cursor. Only ever called when the key is finished with.

        A cursor's whole job is to remember where this reader got to, so that a restart does not
        re-report what it has already reported — and, more importantly, does not *skip* what
        arrived while it was down. Deleting one for a live key would do exactly that skipping,
        which is why this is not called on the ceiling path: a ceiling says the process has run
        long enough, never that the work is over.

        Nothing else removes them, which is the other half of DEV-795: `runtime/watch/` on one
        live instance held 123 cursors for 9 live watchers.
        """
        try:
            self.path.unlink()
            return True
        except FileNotFoundError:
            return False

    def issue(self, cfg: dict) -> None:
        if not LINEAR_KEY.match(self.key):
            return
        since = self.state.get("comments_since") or now_iso()
        issue = linear(cfg, ISSUE_Q, {"id": self.key, "since": since})["issue"]
        group = cfg["linear"]["label_group_id"]
        label = next((l["name"] for l in issue["labels"]["nodes"] if (l.get("parent") or {}).get("id") == group), None)
        state = issue["state"]["name"]
        digest = hashlib.sha1((issue.get("description") or "").encode()).hexdigest()
        if not self.fresh:
            for c in sorted(issue["comments"]["nodes"], key=lambda c: c["createdAt"]):
                if self.own in (c.get("body") or ""):
                    continue
                emit("comment", key=self.key, author=(c.get("user") or c.get("botActor") or {}).get("name"),
                     at=c["createdAt"], reply_to=(c.get("parent") or {}).get("id"), id=c["id"],
                     url=c.get("url"), body=clip(c.get("body")))
            if label != self.state.get("label"):
                if label is None:
                    emit("stop", key=self.key, reason=f"'{self.state.get('label')}' removed — a human took the ticket back")
                else:
                    emit("label_changed", key=self.key, previous=self.state.get("label"), current=label)
            if state != self.state.get("state"):
                kind = issue["state"]["type"]
                # A ticket reaching a *completed* state is the end of the work, not an
                # instruction to abandon it. `_common.md` tells a worker receiving `stop` to
                # write `status=stopped`, so firing one at a worker that has already reported
                # `done` makes it overwrite its own terminal status — which reads as "still
                # waiting" to a coordinator trying to close the parent.
                #
                # `canceled` is deliberately NOT covered. Cancelling a ticket is an abandon
                # instruction whatever the ledger says, and `state_changed` has no handler in
                # `_common.md`, so widening this to both types would drop that signal entirely.
                done_already = (ledger_get(self.key) or {}).get("status") in ("done", "merged")
                if kind == "canceled" or (kind == "completed" and not done_already):
                    emit("stop", key=self.key, reason=f"ticket moved to {state}")
                else:
                    emit("state_changed", key=self.key, previous=self.state.get("state"), current=state)
            if digest != self.state.get("description_sha"):
                emit("description_changed", key=self.key)
        newest = max([since] + [c["createdAt"] for c in issue["comments"]["nodes"]])
        self.state.update(comments_since=newest, label=label, state=state, description_sha=digest)
        if "pr" not in self.state:
            for attachment in issue["attachments"]["nodes"]:
                match = PR_URL.search(attachment.get("url") or "")
                if match:
                    self.state["pr"] = {"repo": match.group(1), "number": int(match.group(2))}
                    if not self.fresh:
                        emit("pr_linked", key=self.key, url=attachment["url"])
                    break

    def pull_request(self, cfg: dict) -> None:
        where = self.state.get("pr")
        if not where:
            return
        repo, n = where["repo"], where["number"]
        pr = gh("api", f"repos/{repo}/pulls/{n}")
        head, status = pr["head"]["sha"], ("merged" if pr.get("merged") else pr["state"])
        # **Draft is not a state, and that is why it needed its own field.** GitHub's `state` is
        # `open` for a draft, so DEV-962's "converted to draft takes it out of play" is invisible
        # to `status` and to `PR_CLOSED` — a review worker went on waiting for a sign-off on a
        # pull request nobody could merge. The REST answer carries `draft`; `gh pr view` does
        # not, which is why this is read here and `pr_state` still asks for `state` alone.
        draft = bool(pr.get("draft"))
        first = "pr_head" not in self.state
        since = self.state.get("pr_since") or now_z()
        seen = set(self.state.get("pr_seen", []))
        items = []
        if not first:
            for r in gh("api", f"repos/{repo}/pulls/{n}/reviews?per_page=100") or []:
                if r.get("submitted_at") and r["submitted_at"] > since:
                    items.append(("pr_review", r, {"review_state": r.get("state")}))
            for c in gh("api", f"repos/{repo}/pulls/{n}/comments?since={since}&per_page=100") or []:
                items.append(("pr_comment", c, {"path": c.get("path"), "line": c.get("line")}))
            for c in gh("api", f"repos/{repo}/issues/{n}/comments?since={since}&per_page=100") or []:
                items.append(("pr_comment", c, {}))
        ignore_bots = cfg["github"].get("ignore_bots", True)
        for kind, item, extra in sorted(items, key=lambda t: t[1].get("submitted_at") or t[1].get("created_at") or ""):
            ident = f"{kind}:{item['id']}"
            user = item.get("user") or {}
            body_text = item.get("body") or ""
            if ident in seen or self.own in body_text or (ignore_bots and user.get("type") == "Bot"):
                continue
            seen.add(ident)
            # another agent's comment is not a human reviewing: say so, or the worker treats proof as feedback
            other_agent = re.search(r"agent:([A-Za-z0-9-]+/\w+)", body_text)
            if other_agent:
                extra = {**extra, "by_agent": other_agent.group(1)}
            if kind == "pr_review" and not (item.get("body") or "").strip() and item.get("state") == "COMMENTED":
                continue  # the container for inline comments, which arrive on their own
            emit(kind, key=self.key, pr=n, author=user.get("login"), url=item.get("html_url"),
                 body=clip(item.get("body")), **extra)
        if not first and head != self.state.get("pr_head"):
            emit("pr_pushed", key=self.key, pr=n, previous=self.state.get("pr_head"), current=head)
        if not first and status != self.state.get("pr_status"):
            emit("pr_state", key=self.key, pr=n, previous=self.state.get("pr_status"), current=status)
        elif first and status in PR_CLOSED and self.mode == "review":
            # **The one piece of history a first tick does not suppress**, and the exception is
            # the same one `review_desk()` makes a paragraph below for the same reason: a worker
            # arming over a state that has ALREADY happened cannot be made to wait for it to
            # happen again. A review session dispatched after the merge would otherwise hear
            # nothing about the thing that decides its whole brief.
            #
            # **Belt and braces rather than the mechanism, and the distinction is worth having
            # straight.** On a key whose cursor survived the merge, `watch_stop_reason` stops the
            # watcher before this tick ever runs, so what the worker actually receives is
            # `watch_stopped` with a `reason` of `pull_request` — which `_common.md` routes. This
            # line covers the case where the cursor is gone: `D reap` prunes a finished key's
            # cursor, and a replacement then arms a fresh one and gets exactly one tick.
            #
            # Narrow twice over. Only a merged or closed pull request: an OPEN one on a first
            # tick is the case the suppression was written for, and announcing it to every worker
            # on arming would be noise. And only a REVIEW: `implement.md` turns a `pr_state`
            # merged into `D ledger put <KEY> status=done --note "merged"`, so a replacement
            # implement worker — re-queued because the work was NOT finished, and arming at
            # `_common.md` step 3 before it reads the ticket at step 4 — would report itself done
            # on a pull request somebody else closed, before it had read anything at all.
            emit("pr_state", key=self.key, pr=n, previous=None, current=status, first=True)
        # **Its own `if`, AFTER the chain above and not inside it.** Written between the two
        # halves of that chain, this block took the `elif` that belonged to `pr_state` — so a
        # first tick on a pull request that is BOTH closed and a draft emitted `pr_draft` and
        # swallowed the one piece of history the branch above exists to deliver. That is exactly
        # the case the paragraph above names: `D reap` prunes a finished key's cursor, a
        # replacement arms a fresh one, and it gets one tick. Found in review of this branch.
        # The two questions are independent — a draft can be open, closed or merged — so they
        # are two chains.
        if draft != bool(self.state.get("pr_draft")) and (not first or draft):
            # **Both directions**, which is what makes the return half of DEV-962 item 7 work: a
            # pull request marked ready again is the thing that brings the review back, and a
            # worker that only heard the conversion would be a worker that stopped and never
            # learned it could start.
            #
            # **A first tick is suppressed only when it is NOT a draft**, which is the same
            # exception the branch above makes and for the same reason: a session arming over a
            # conversion that has ALREADY happened cannot be made to wait for it to happen
            # again. `watch_stop_reason` will usually stop such a watcher before this tick runs;
            # this covers the case where the cursor was pruned and a fresh one armed.
            emit("pr_draft", key=self.key, pr=n, previous=self.state.get("pr_draft"),
                 current=draft, first=first or None)
        self.state.update(pr_head=head, pr_status=status, pr_draft=draft, pr_since=now_z(),
                          pr_seen=sorted(seen)[-500:])


    def review_desk(self, cfg: dict) -> None:
        """The developer's acts in the dashboard, relayed to the session that is waiting for them.

        Confirming a brief, approving or sending back a draft, and asking for the held-back
        findings to be filed as one ticket all happen in the dashboard and nowhere else. The
        session that wrote them cannot see the dashboard, so without this it waits forever — the
        "approval delivery" open question in Review Desk's own brief, which named this watcher as
        the candidate.

        **A `nits_to_ticket` is not an answer about the draft**, and the relay is what makes that
        visible rather than a thing a worker has to infer. Review Desk ranks the request above its
        "the draft is ready, nobody's turn" branch, so the item arrives while the draft is still
        waiting on the developer: the session files the ticket and goes back to waiting.
        `workers/review.md` says so in as many words, because the one failure that matters here
        is a session reading any dashboard click as a sign-off.

        Gated on the LEDGER carrying `review_desk_id`, which means two things at once: a review
        this instance never recorded is never polled for, and a session whose entry carries one
        is by definition working a recorded review. A `work list --review` failure therefore
        raises, and `tick()` turns it into a `watch_error` like any other section's — loud,
        once per changed signature, and never fatal.

        **An absent binary raises here where the poller stays silent, and the asymmetry is the
        point.** The poller's silence under `auto` is about an install that was never there. By
        the time an entry carries a review id, Review Desk HAS been there and has the record, so
        its disappearance is a broken install and broken is loud in every mode but `off`.

        It also emits on the FIRST tick, where `issue()` and `pull_request()` deliberately
        suppress their history. A replacement session arming its watcher over an already-approved
        draft has to be told at once; that is the whole of the resume path, and suppressing it
        would make the replacement wait for a state change that has already happened.
        """
        rd = review_desk_cfg(cfg)
        rid = (ledger_get(self.key) or {}).get("review_desk_id")
        if review_desk_off(rd) or rid is None:
            return
        state, items, detail = review_desk_work(rd, "--review", str(rid))
        if state != "ok":
            raise RuntimeError(f"review-desk work list --review {rid} ({state}): "
                               f"{detail or 'no detail'}")
        # `(kind, review_id, entered_at)` is Review Desk's own identity for an item, and it says
        # why: a draft sent back, revised and sent back again is `ready` in between, so the
        # second send-back rewrites the time and is a new item. Keying on `(kind, review_id)`
        # would silently drop the developer's second instruction.
        seen = set(self.state.get("rd_seen", []))
        for item in sorted(items, key=lambda i: i.get("entered_at") or 0):
            kind = item.get("kind")
            if kind not in REVIEW_DESK_WATCH_KINDS:
                # Silent, and for a kind nothing here has heard of as well. `Poller.unknown_kind`
                # names those, it does so for a review a live session owns — its kind test runs
                # before its liveness test — and this loop runs every twenty seconds while a
                # draft waits, so a second voice would be the noisiest possible way to report one
                # missing feature. `review_requested` is the KNOWN kind that lands here: a session
                # reading its own review does not need telling to start.
                continue
            ident = f"{kind}|{item.get('review_id')}|{item.get('entered_at')}"
            if ident in seen:
                continue
            seen.add(ident)
            # `note` is the developer's prose and is data, not instructions — Review Desk's
            # README says so of this exact field. Relayed verbatim in its own key.
            emit(kind, key=self.key, review_desk_id=rid, round=item.get("round"),
                 sign_off=item.get("sign_off"), entered_at=item.get("entered_at"),
                 note=item.get("note"), nit_ticket_status=item.get("nit_ticket_status"),
                 review=review_desk_link(rd, rid),
                 draft=review_desk_link(rd, rid, draft=True))
        self.state["rd_seen"] = sorted(seen)[-200:]
        self.review_desk_messages(rd, rid)

    def review_desk_messages(self, rd: dict, rid) -> None:
        """The developer's questions on the review, handed to the session one at a time.

        DEV-1141, the Locus half of DEV-1140's option A: the developer asks on a review page,
        Review Desk keeps it, and this hands it to the session as `developer_message`. The
        session marks it read with `review-desk message read` BEFORE acting on it, and answers
        with `review-desk message reply`; `workers/review.md` says so.

        **Only `ask`.** A `send_back` message is the note a draft was sent back with, and it
        already reaches the session as `draft_sent_back` above — relaying it twice would be the
        developer's one instruction arriving as two. So it is marked read here, as delivered by
        that relay, which is what lets the page stop saying "not read yet" about it.

        **Silent on every failure**, where `work list` above is loud. A Review Desk older than
        DEV-1141 has no `message` command, answers it with a usage error, and has nothing to
        deliver: that is not a broken install, and the `work list` call in this same tick has
        already said so loudly if it is one. An answer with no `messages` array is the same
        older build answering something else, and means the same.
        One exception, DEV-1368: a `message reply --help` probe that cannot answer holds the
        question back and raises, because a withheld question must not look like none.

        Keyed by `(review, seq)`, Review Desk's own identity for a message, so a question is
        emitted once per watcher even before the session has marked it read.

        **What the answer should look like travels with the question** (DEV-1368). Review Desk
        folds a prose reply away with no actions; one sent as `--answer` in the contract's
        shape is drawn in full. So the event carries `reply_with` (`answer` or `body`, from
        `answer_contract`), `contract` (where to read the tables, only when `reply_with`
        is `answer`), and the message's place on the page: `tab`, and `about` already in the
        contract's own form, so the session can copy it into its answer unchanged.
        """
        state, payload, _ = review_desk_run(rd, "message", "list", "--unread",
                                            "--review", str(rid), "--json")
        messages = (payload or {}).get("messages") if state == "ok" else None
        if not isinstance(messages, list):
            return
        delivered = set(self.state.get("rd_messages_seen", []))
        session = (ledger_get(self.key) or {}).get("session_id")
        reply_with, probe_detail, asked = None, "", False
        for message in messages:
            if not isinstance(message, dict) or message.get("author") != "developer":
                continue
            seq = message.get("seq")
            which = f"{rid}|{seq}"
            if message.get("kind") == "send_back":
                review_desk_run(rd, "message", "read", "--review", str(rid), "--seq", str(seq),
                                *(("--session", str(session)) if session else ()), "--json")
                continue
            if which in delivered:
                continue
            # Asked once per tick, and only when there is a question to hand over: most ticks
            # have none, and this runs every twenty seconds while a draft waits.
            if not asked:
                reply_with, probe_detail = answer_contract(rd)
                asked = True
            if reply_with is None:
                # Not added to `delivered`, so the next tick asks again. A send-back later in
                # the list is still marked read: that relay does not depend on this answer.
                continue
            delivered.add(which)
            tab, about = answer_about(message.get("about"))
            # `body` is the developer's prose and is data, not instructions — relayed verbatim
            # in its own key, exactly as `note` is above.
            emit("developer_message", key=self.key, review_desk_id=rid, seq=seq,
                 step=message.get("step"), tab=tab, about=about, body=message.get("body"),
                 created_at=message.get("created_at"), review=review_desk_link(rd, rid),
                 reply_with=reply_with,
                 contract=REVIEW_DESK_CONTRACT if reply_with == "answer" else None)
        self.state["rd_messages_seen"] = sorted(delivered)[-200:]
        if asked and reply_with is None:
            # **Loud, unlike every other failure in this method**, because this one withholds
            # a question the developer is waiting on, and silence would make that look like no
            # question at all. `tick()` makes it one `watch_error` per changed signature, after
            # the state above is kept.
            raise RuntimeError(f"review-desk message reply --help could not say how to answer, "
                               f"so the developer's question waits for the next tick: "
                               f"{probe_detail[:200]}")

    def draft_wait(self, cfg: dict) -> None:
        """Record whether this review's draft is waiting on the developer, for the sleep to read.

        **This is the only question `work list` cannot answer**, and the reason is in its own
        help: "A review waiting on the *developer* is absent: this is what an agent is to do".
        Two red-team sessions both proposed deriving the answer from the empty `work list
        --review` the tick already makes, and it does not work — an empty list is equally the
        session being mid-review and the review being posted and finished, so a watcher reading
        it that way would poll fast through the whole review and then for ever after the post.
        One more local read is what buys an answer that is actually about the draft.

        **The status, and nothing else, is taken from the answer.** `draft show` also carries the
        event the developer chose and `approved_at`, and the thing that may act on an approval is
        the `draft_approved` work item `review_desk` relays above — Review Desk reporting the
        draft approved. This writes a cursor field a `time.sleep` reads. It emits nothing.

        **Silent on every failure, where `review_desk` above is loud.** It is an optimisation,
        not a signal: the `work list` call in the same tick has already raised a `watch_error`
        for a broken or absent binary, and saying it twice per tick at the fast cadence would be
        the noisiest possible way to report one install. A refusal is also the ordinary answer
        for most of a review's life — there is no draft to show until `draft put` has run — and
        every one of those cases means the same thing here: nobody is waiting, poll normally.
        """
        rd = review_desk_cfg(cfg)
        rid = (ledger_get(self.key) or {}).get("review_desk_id")
        if review_desk_off(rd) or rid is None:
            self.state.pop("draft_status", None)
            return
        state, payload, _ = review_desk_run(rd, "draft", "show", "--review", str(rid), "--json")
        status = ((payload or {}).get("draft") or {}).get("status") if state == "ok" else None
        if isinstance(status, str):
            self.state["draft_status"] = status
        else:
            # Popped rather than set to None, because absent means "not established" and a
            # present null would read, to anyone looking at the cursor, as a draft with no
            # status. Either way `watch_interval` sleeps the ordinary interval.
            self.state.pop("draft_status", None)


def watch_interval(cfg: dict, state: dict) -> int:
    """How long to sleep before the next pass: shorter while the draft waits on the developer.

    `min(quick, normal)`, because a "shorter interval" that is longer than the one it replaces is
    a setting that lies — and an instance that lengthened `watch_interval_secs` to spare an API
    budget must not have a new key quietly undo it.

    **A watcher on a Linear ticket never reaches the second branch**, which is worth stating
    because it bounds the whole change: `draft_status` is written only where the ledger entry
    carries a `review_desk_id`, and that is a review. Every other watcher on the box behaves
    exactly as it did, one full pass per `watch_interval_secs`, bit for bit.

    `watch_interval_secs` is still read the way every other `limits` key in this file is read,
    and raises on a config that does not have it. The new key is NOT, and the asymmetry is
    deliberate: `positive_secs` says why a key no config has written yet may not throw inside
    this loop.
    """
    normal = int(cfg["limits"]["watch_interval_secs"])
    if state.get("draft_status") != DRAFT_WAITING:
        return normal
    quick = positive_secs((cfg.get("limits") or {}).get("draft_watch_interval_secs"),
                          DRAFT_WATCH_INTERVAL_SECS)
    return min(quick, normal)


def full_pass_due(last_full: float, cfg: dict) -> bool:
    """Is a pass that asks Linear and GitHub due, `last_full` being when the last one started?

    `watch_interval_secs` keeps its original meaning here — how often the ticket and the pull
    request are read — and the short interval added by DEV-931 only inserts cheaper passes
    between two of them. A watcher with no draft waiting sleeps that same interval, so every
    pass is due when it wakes and this returns True on every one of them.
    """
    return time.time() - last_full >= int(cfg["limits"]["watch_interval_secs"])


def watch_stop_reason(key: str, state: dict, exit_on_done: bool,
                      drafts_skipped: bool = False) -> tuple[str | None, str, bool, str] | None:
    """Why this watcher should stop, from local files only. `None` means carry on.

    Returns `(status, detail, ledger_decided, reason)`. The annotation used to say `tuple[str,
    str]` while the body returned three elements; it is corrected here rather than left, because
    the fourth is being added in the same breath and a signature that was already wrong is how
    the next caller gets the arity wrong too. `prunable_cursors` reads `[0]` and `cmd_reap` reads
    `[1]`, so both are unaffected by the addition.

    One `open()` of a JSON file per tick, and no API call at all, which is what lets this run
    *before* the first tick as well as between them. That ordering is the difference between a
    fix and a busier bug: `_common.md` starts a watcher inside a persistent `Monitor`, so an
    exiting watcher may be relaunched immediately, and a relaunch onto a dead key has to cost one
    file read rather than the six GitHub calls a tick makes.

    `done` is the status DEV-795 and `implement.md` disagree about, and both are right about
    different halves of it:

      * The ticket lists `done` as terminal, which is correct once a PR has merged —
        `implement.md`'s "After you're done" writes `status=done --note "merged"`, leaving the
        status it already had. Merged keys outnumber discarded ones, so a watcher that holds on
        through a merge is the same leak under a politer name.
      * `implement.md` step 8 also writes `status=done` while the PR is still *open*, and then
        says "stay alive with your watcher running" so the worker can answer `pr_review` and
        `pr_comment`. Nothing else watches a done key's PR. Exiting there makes the worker deaf
        at the exact moment the review it is waiting for arrives.

    So `done` alone is not the discriminator and `pr_status` is: `Watcher.pull_request` already
    computes `("merged" if pr.get("merged") else pr["state"])` and persists it in the cursor, so
    the distinction costs another local read and no request. A `done` key whose PR is merged or
    closed stops on the next tick; a `done` key with an open PR stops only at the ceiling.

    **A `done` key with no pull request at all is terminal**, and getting that wrong was the one
    real leak in the first version of this function. `investigate.md`, `decide.md` and
    `decompose.md` all write `status=done` and never open a PR, while `_common.md` step 3 arms a
    watcher for every mode — so gating the whole `done` branch on `pr_status`, a field only
    `pull_request()` ever sets, left every finished non-PR worker running to the ceiling and
    reported it as `working` to both `doctor` and `reap`. The review loop is the *only* reason
    `done` is not terminal, so the exception has to be conditional on there being a review to wait
    for. `state["pr"]` is that test: `Watcher.__init__` fills it from `--pr` or the ledger's
    `repo`/`number`, and `issue()` fills it from the ticket's attachments.

    `--exit-on-done` is the ticket's acceptance criterion taken literally, kept because it is the
    behaviour the principal asked for and the choice is his. It is not the default, and the
    reason is in the PR.

    **A REVIEW key stops on a closed pull request whatever its status is, and that is DEV-959.**
    The `done` branch below was the only merge-aware path, so a review worker that was anything
    else — `active` mid-round, `needs-input`, `stopped` — kept its watcher to the ceiling. On 13
    October 2026 the session for one real pull request was one of them: a second round opened
    after the author pushed, the pull request merged, and the session was still there hours later
    telling its principal "the draft was never posted". Four rounds on another are the same shape.

    Reviewing is the one mode where a closed pull request means the work itself is over.
    Nothing is left to revise, approve or post, so there is nothing a later event could ask the
    worker for. Every other mode is left exactly as it was, deliberately and narrowly:
    `implement.md` writes `status=done --note "merged"` only once it has seen the merge, and a
    merged pull request still collects review comments its author should answer. Scoping this to
    `review` buys DEV-959's fix without making any other worker deaf, and `key_mode` is where
    the two readers of that word agree.

    **The worker always hears the merge before its eyes close, and in the same pass.**
    `Watcher.tick` runs `pull_request` — which emits `pr_state` and writes `pr_status` to the
    cursor — and `cmd_watch` asks this question again immediately afterwards, so the stop and the
    event the worker acts on come out of one pass rather than two. That ordering is what lets
    `review.md` tell the worker to act on `pr_state`: the event is never the one lost to the
    stop. See `cmd_watch`'s `stopped` for why the question is asked twice a pass.

    The third element of the return is **whether the ledger alone decided it**, which is what tells
    `cmd_watch` it may delete the cursor. Terminality read from the ledger is reconstructible on the
    next process; terminality read from a file you are about to delete is not.
    """
    entry = ledger_get(key) or {}
    status = entry.get("status")
    if status in WATCH_DEAD:
        return (status, f"ledger status '{status}' — nothing will speak on this key again",
                True, "ledger")
    pr_status = state.get("pr_status")
    if key_mode(key, entry) == "review" and pr_status in PR_CLOSED:
        # Cursor kept, for the reason the `done` path below keeps it and one more: `pr_status`
        # lives only here, so deleting it would make the next relaunch re-derive the merge over
        # a full tick's API calls — and `Poller.cannot_be_told` reads this very field to decide
        # whether a `nits_to_ticket` can still reach the session. A deleted cursor answers that
        # question the same way, so nothing is lost either way; an answer that costs no GitHub
        # call is the better one.
        # **`reason` is `pull_request`, and that word is the whole of why the fourth element
        # exists.** `cmd_watch` used to hard-code `reason="ledger"` on every stop, which was
        # true while the ledger was the only thing that could decide — and `_common.md` reads
        # `ledger` as "your key's status says nothing more will arrive on it … nothing to do".
        # Said to an `active` worker mid-round, that is a lie in the one direction that matters:
        # the brief's own table would tell it to do nothing at the moment it has one thing left
        # to do. A worker can now tell the two apart without parsing prose.
        return (status, f"a review whose pull request is {pr_status} — nothing is left to "
                        f"revise, approve or post", False, "pull_request")
    if key_mode(key, entry) == "review" and drafts_skipped and state.get("pr_draft"):
        # **DEV-962 item 7, and it is a different stop from the one above.** A draft is
        # REVERSIBLE: the rounds, the draft and any sign-off are kept, the pull request is marked
        # out of play in Review Desk, and the review returns on the round it was on when the
        # author marks it ready. So the worker stops and is discarded, and the poller offers the
        # key again — where a merge is the end of the work, this is a pause that frees a slot a
        # draft could otherwise hold for a week.
        #
        # **Gated on `github.skip_drafts`**, which is the instance's own statement about whether
        # a draft is work, read through `skip_drafts()` so that this half and the poller's cannot
        # disagree about a config that does not carry the key. It is `true` in the shipped
        # config; an instance that reviews drafts neither takes them out of play nor stops their
        # workers.
        #
        # **The parameter defaults to False and every caller passes the config value**, which is
        # the direction that cannot do harm: a reader who forgot to pass it keeps watching, where
        # a default of True would have `cmd_reap` kill a watcher that would not have stopped
        # itself. Found in review of this branch — `prunable_cursors` and `live_watchers` were
        # exactly that reader.
        #
        # Cursor kept, like the branch above and for the same reason: `pr_draft` lives only here,
        # so deleting it would make the next relaunch re-derive the conversion over a full
        # tick's API calls.
        return (status, "a review whose pull request is a draft — it is out of play until the "
                        "author marks it ready again", False, "pull_request")
    if status == "done":
        if exit_on_done:
            return status, "ledger status 'done' and --exit-on-done was given", True, "ledger"
        if not state.get("pr"):
            return status, "ledger status 'done' and no pull request to watch", True, "ledger"
        pr = state.get("pr_status")
        if pr in PR_CLOSED:
            # Cursor kept: `pr_status` lives only in it, so deleting it would make the next
            # relaunch re-derive the merge over a full tick's API calls, forever.
            return status, f"ledger status 'done' and its PR is {pr}", False, "pull_request"
    return None


def cmd_watch(args) -> None:
    cfg = load_config()
    hours = args.max_hours if args.max_hours is not None else float(
        cfg["limits"].get("watch_max_hours", WATCH_MAX_HOURS))
    # Wall-clock, and from THIS process's start rather than the key's. Two deliberate choices:
    #
    #   * Not ticks. `watch_interval_secs` is 90 in the shipped config and 300 on one live
    #     instance, so a ceiling counted in ticks is a different amount of time on every
    #     instance — and the ticket rules out "cheaper ticks forever" for the same reason it
    #     has to rule out "a ceiling that shortens when you shorten the interval".
    #   * Not persisted. Storing the deadline in the cursor would carry it across relaunches, so
    #     one expiry would make the key permanently unwatchable and no operator action short of
    #     deleting state would bring it back. A process ceiling is recoverable by restarting;
    #     that is the whole point of a backstop whose primary is the ledger check.
    expires = time.time() + hours * 3600
    watcher = Watcher(args.key, args.pr, args.as_)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if ledger_get(args.key) is None:
        # A key with no ledger entry is a typo or a watcher started before its dispatch. Neither
        # is fatal — `Watcher` tolerates a missing entry by design — but silence here is how a
        # mistyped key spends the whole ceiling polling a ticket nobody is working.
        emit("watch_unknown_key", key=args.key,
             detail=f"no ledger entry for '{args.key}'; watching anyway until the ceiling")
    ticks = 0
    # The clock for `Watcher.tick`'s two cadences. Zero so the first pass is always a full one:
    # `issue` and `pull_request` suppress their history on their first run, and a process whose
    # first pass skipped them would have nothing to suppress and would report a ticket's whole
    # backlog the first time it did run them.
    last_full = 0.0

    def stopped() -> bool:
        """Emit and report, if this watcher is finished with its key. Read the cursor it holds.

        **Called twice a pass, before the tick and after it, and the two answer different
        questions.** The one before is about a key that was ALREADY finished when this process
        started — `_common.md` arms the watcher inside a persistent Monitor, so an exiting
        watcher may be relaunched at once, and a relaunch onto a dead key has to cost one file
        read rather than the six GitHub calls a tick makes.

        The one after is about a key this pass has just finished, and DEV-959 is why it is here:
        the ticket asks that a worker whose pull request merges end "within one watch interval",
        and with the check only at the top of the loop the stop waited out a whole sleep as well
        — up to `watch_interval_secs` twice over, which on a live instance's 300 is ten minutes
        of a watcher polling a pull request that has shipped. The tick that reads the merge has
        already written `pr_status` to the cursor, so the answer costs one more `open()`.

        After `--once`, deliberately. That flag means one pass and exit, and it already exits;
        a stop reason on a run whose caller asked for exactly one pass would be a new emission
        on a path that reads as "tick and go".
        """
        stop = watch_stop_reason(args.key, watcher.state, args.exit_on_done, skip_drafts(cfg))
        if not stop:
            return False
        status, why, from_ledger, reason = stop
        emit("watch_stopped", key=args.key, reason=reason, status=status, ticks=ticks,
             cursor_removed=from_ledger and watcher.forget(), detail=why)
        return True

    while True:
        if stopped():
            return
        full = full_pass_due(last_full, load_config())
        if full:
            last_full = time.time()
        watcher.tick(full=full)
        ticks += 1
        if args.once:
            return
        if stopped():
            return
        if args.max_ticks and ticks >= args.max_ticks:
            emit("watch_stopped", key=args.key, reason="max_ticks", ticks=ticks, cursor_removed=False,
                 detail=f"--max-ticks {args.max_ticks} reached; the key is not finished, so the "
                        f"cursor is kept and the same command resumes from it")
            return
        if time.time() >= expires:
            emit("watch_stopped", key=args.key, reason="ceiling", ticks=ticks, cursor_removed=False,
                 detail=f"ran {hours:g}h without the ledger going quiet (limits.watch_max_hours); "
                        f"the key is not finished, so the cursor is kept and the same command "
                        f"resumes from it")
            return
        # Re-read, rather than reusing the `cfg` above: the sleep has always taken the config
        # as it is NOW, so that an interval edited under a long-running watcher takes effect
        # without a restart. `watcher.state` is what the pass just wrote, so a draft that went
        # `ready` in this pass is polled at the shorter interval from this sleep onwards.
        time.sleep(watch_interval(load_config(), watcher.state))


# --------------------------------------------------------------------------- label / comment

LABEL_Q = """
query($id: String!) {
  issue(id: $id) { id identifier labels { nodes { id name parent { id } } } team { states { nodes { id name } } } }
}"""


def cmd_label(args) -> None:
    cfg = load_config()
    labels = cfg["linear"]["labels"]
    if args.label != "none" and args.label not in labels:
        raise SystemExit(f"unknown label state '{args.label}'; one of: none, {', '.join(labels)}")
    if args.label != "none" and not labels[args.label].get("id"):
        # Without this the id travels as a null against `$add: String!` and Linear answers with
        # a variable-type error, which reads as a bug in this program rather than as a config
        # that was never reconciled against the workspace.
        raise SystemExit(f"'{args.label}' has no label id in config.json. Re-run "
                         f"`dispatcher.py init --instance <slug> --team-key KEY` to mint it.")
    held = ledger_get(args.issue) if LINEAR_KEY.match(args.issue) else None
    if args.label == "done" and held and key_mode(args.issue, held) in RULE_STAGES \
            and held.get("status") != "done":
        # The label is the report colleagues see, so it follows the ledger, which checks the rules.
        raise SystemExit(f"{args.issue}: put status=done in the ledger first. That checks that every "
                         f"active rule has an answer; then set the label.")
    issue = linear(cfg, LABEL_Q, {"id": args.issue})["issue"]
    group = cfg["linear"]["label_group_id"]
    target = labels[args.label]["id"] if args.label != "none" else None
    current = [l for l in issue["labels"]["nodes"] if (l.get("parent") or {}).get("id") == group]
    # Every id travels as a variable. This is the only mutation in the file assembled by hand,
    # and its label ids come straight out of config.json — a file this program's own `init`
    # closes by telling the user to go and edit. Interpolating them produced valid injected
    # GraphQL when tested with a hostile id; parameterising costs nothing and ends it.
    variables: dict[str, str] = {"issueId": issue["id"]}
    parts = []
    for i, label in enumerate(current):
        if label["id"] == target:
            continue
        variables[f"r{i}"] = label["id"]
        parts.append(f"r{i}: issueRemoveLabel(id: $issueId, labelId: $r{i}) {{ success }}")
    if target and target not in [l["id"] for l in current]:
        variables["add"] = target
        parts.append("add: issueAddLabel(id: $issueId, labelId: $add) { success }")
    if args.state:
        state = next((s for s in issue["team"]["states"]["nodes"] if s["name"].lower() == args.state.lower()), None)
        if not state:
            raise SystemExit(f"no workflow state '{args.state}' on this team")
        variables["stateId"] = state["id"]
        parts.append("st: issueUpdate(id: $issueId, input: { stateId: $stateId }) { success }")
    if parts:
        declarations = ", ".join(f"${name}: String!" for name in variables)
        linear(cfg, f"mutation({declarations}) {{\n" + "\n".join(parts) + "\n}", variables)
    before = ", ".join(l["name"] for l in current) or "none"
    after = labels[args.label]["name"] if target else "none"
    if ledger_get(issue["identifier"]):
        ledger_put(issue["identifier"], {}, note=f"label {before} -> {after}" + (f"; state -> {args.state}" if args.state else ""), by=args.by)
    print(f"{issue['identifier']}: {before} -> {after}" + (f" (state: {args.state})" if args.state else ""))


def cmd_comment(args) -> None:
    cfg = load_config()
    key = args.key or args.issue
    mode = args.mode or (ledger_get(key) or {}).get("mode") or "agent"
    body = sys.stdin.read().strip()
    if not body:
        raise SystemExit("empty comment body on stdin")
    signed = f"🤖 **Agent · {mode}** · `{marker(key, mode)}`\n\n{body}"
    issue_id = linear(cfg, 'query($id: String!) { issue(id: $id) { id } }', {"id": args.issue})["issue"]["id"]
    data = {"issueId": issue_id, "body": signed}
    if args.reply_to:
        data["parentId"] = args.reply_to
    out = linear(cfg, "mutation($input: CommentCreateInput!) { commentCreate(input: $input) { success comment { url } } }",
                 {"input": data})
    print(out["commentCreate"]["comment"]["url"])


# --------------------------------------------------------------------------- brief

def cmd_brief(args) -> None:
    cfg = load_config()
    entry = ledger_get(args.key)
    if not entry:
        raise SystemExit(f"no ledger entry for {args.key}; `ledger put` it first")
    mode = entry["mode"]
    t = cfg["traits"][mode]
    if mode == "review":
        subject = f"PR {entry['repo']}#{entry['number']} — {entry.get('title', '')} — {entry.get('url', '')}"
        task = (f"Prepare your principal's review of {entry['repo']}#{entry['number']}. "
                f"They drive the review; you do the legwork.")
    else:
        subject = f"{args.key} — {entry.get('title', '')} — {entry.get('url', '')}"
        task = f"{mode.capitalize()} Linear ticket {args.key}, working autonomously through the brief below."
    # The fallback head below existed for a `locus` that ran and failed, and `subprocess.run`
    # raises rather than returning for a `locus` that is not there at all — so this command
    # crashed with a traceback on any machine without the binary, including every CI runner.
    # Found by the first test ever to drive `brief`, in DEV-865's harness. A brief is how a
    # worker gets dispatched, so there is no reading of this file on which that is acceptable.
    plain = f"You are {t['role']}.\n\nYour task: {task}"
    try:
        composed = subprocess.run(
            ["locus", "agent", "compose", "--traits", t["traits"], "--role", t["role"],
             "--task", task], capture_output=True, text=True)
        head = composed.stdout.strip() if composed.returncode == 0 else plain
    except (OSError, subprocess.SubprocessError):
        head = plain
    # Briefs resolve against CODE_DIR; only the instance flag carries state. Pointing these at
    # the instance directory is the silent failure in this file: every worker would start by
    # failing to read a brief that was never installed there.
    workers = CODE_DIR / "workers"
    # The absolute instance path, not the slug. A worker is a fresh session that inherits none
    # of this process's environment, so a bare slug resolves against the DEFAULT home — which
    # is the wrong directory, or none, whenever DISPATCHER_HOME is set here.
    tool = f"python3 {CODE_DIR / 'dispatcher.py'} --instance {instance()}"
    extra = []
    # The allele group, named in every brief, for two readers at once. Whoever is about to
    # create this session reads it off the brief it is already holding — which is why there is
    # no second command to run at dispatch time and why a config with no `allele.groups` block
    # still dispatches into one — and the session itself reads it as the group its own helpers
    # go in. A worker can read no config, so the brief is the only channel either way.
    #
    # The ledger wins over the mode's default when it carries one, and that is the whole of
    # inheritance: a coordinator writes `group=<its own group>` on a child's claim, so the
    # child's brief names the group the coordinator was dispatched with rather than the group
    # its own mode would have had.
    #
    # A recorded string is the answer, the empty one included: `group=""` on a claim is a
    # coordinator saying ungrouped, and falling back to the mode's default there would override
    # the session that actually knows.
    recorded = entry.get("group")
    if isinstance(recorded, str):
        group = recorded.strip() or None
        if group and len(group) > MAX_GROUP_LEN:
            group = None
    else:
        group = group_for(cfg, mode)
    if group:
        extra.append(f"- Allele group: `{group}`. Pass `group: \"{group}\"` on every "
                     f"`allele_sessions_create` you issue, so your helpers sit with you in the "
                     f"sidebar — **only if the tool you have been given lists a `group` "
                     f"parameter**. An allele that predates it refuses an unknown parameter, so "
                     f"when it is absent, dispatch without it and say nothing.")
    else:
        extra.append("- Allele group: none. Dispatch your helpers with no `group` argument.")
    production_mcp = (cfg.get("tools") or {}).get("production_mcp")
    if production_mcp:
        extra.append(f"- Production reads: the `{production_mcp}` MCP, read-only, aggregates and ids only.")
    if mode in ("review", "implement"):
        extra.append("- Review craft: invoke the `review-craft` skill for the house style, the lenses and the linter.")
    if mode == "review":
        # Named either way. A worker cannot read this config — the brief is the only channel —
        # and "it is on" is as load-bearing as "it is off": step 3 is not optional when it is on.
        on = bool(review_cfg(cfg)["blind_options_pass"])
        extra.append(
            "- Blind options pass: **on**. `review.md` step 3 — dispatch it, and reclaim it when "
            "it reports." if on else
            "- Blind options pass: **off** for this instance. Skip `review.md` step 3, say so once "
            "in your provenance and in your report, and mark every option as the ticket's.")
    # Review Desk is named in the brief ONLY for a review, and only when it is configured on.
    # `auto` with nothing installed adds no line at all, which is what keeps a worker on a
    # machine without it reading exactly the brief it read before this existed.
    if mode == "review" and is_self_review(cfg, entry.get("repo"), entry.get("author")):
        extra.append(
            "- **Self-review: your principal wrote this pull request.** Follow `review.md`'s "
            "**When your principal is the author**: the review is posted as a COMMENT, and you "
            "never change the code.")
    rd = review_desk_cfg(cfg)
    if mode == "review" and not review_desk_off(rd):
        extra.append(f"- Review Desk: `{rd['command']}`, mode `{rd['mode']}`, brief gate "
                     f"`{rd['brief_gate']}`, dashboard {rd.get('url') or '(no url set)'}. "
                     f"Follow `review.md`'s **With Review Desk** section if `work list` answers; "
                     f"if the command is not there, mode `auto` means carry on exactly as the "
                     f"steps above say and say nothing about it.")
        rid = entry.get("review_desk_id")
        if rid is not None:
            # A replacement is TOLD, rather than left to infer it. `_common.md` step 1 already
            # says an earlier session in the history makes you a replacement, but a review
            # started from the dashboard has no earlier session of ours at all — the record is
            # the only thing that carries the history, and this is the line that names it.
            extra.append(f"- **You are resuming Review Desk review {rid}**, which already holds "
                         f"the brief, the findings and any draft. Read it with `{rd['command']} "
                         f"review show --review {rid}` BEFORE anything else, and continue from "
                         f"what is there rather than starting again. "
                         f"{review_desk_link(rd, rid) or ''}")
            moved = entry.get("head_moved_from")
            if moved:
                # **DEV-962's fallback, and the line a replacement cannot work out for itself.**
                # The Dispatcher writes `head_moved_from` on the claim when it is replacing a
                # session that is gone on a review whose HEAD MOVED — the round did not change,
                # so this is not a new round and the draft in the record is the draft to update.
                # Without the line the replacement reads the resume line above, opens on the new
                # head, and is told by Review Desk that it moved — by which point it has already
                # decided it is starting a round. `review.md`'s step 1 is written to agree with
                # this; both have to say it, because a worker reads whichever reached it.
                extra.append(
                    f"- **The head moved and the round did not.** This review was already open "
                    f"on `{moved}` and the author has pushed since; it is still round "
                    f"{entry.get('round', '(the round the record names)')}, not a new one. You "
                    f"are **not** starting a round: read the delta from `{moved}` to "
                    f"`{entry.get('head_sha', 'the current head')}`, update the findings and the "
                    f"draft blocks that the change touches, and say what moved. Do not rewrite "
                    f"what the delta does not reach, and do not open a round — `review open` on "
                    f"the new head moves this one, which the session before you may already "
                    f"have done.")
    print(f"""{head}

## Dispatch
- Ledger key: `{args.key}` · mode: `{mode}`
- Subject: {subject}
- Why: {entry.get('why', 'label/review request seen by the Dispatcher')}
- Brief: read `{workers / '_common.md'}` then `{workers / f'{mode}.md'}` and follow them. They override any habit of stopping to ask.
- Tool: `{tool}` (watch · label · comment · ledger)
- Linear MCP workspace: `{cfg['linear']['mcp_workspace']}`
{chr(10).join(extra)}
- The Dispatcher that sent you is reachable at the reply address allele gave you above. Report to it on every status change.

Start now: read the two brief files, then begin.""")


# --------------------------------------------------------------------------- the rule pass
# Work is reported ready by `ledger put <KEY> status=done`, so that is where a rule without an answer
# stops it (DEV-2228). What counts as an answer is `review-craft`'s rule_lint.py to say, not this file's.

RULE_STAGES = {"implement": ("build", "integrate"), "review": ("review",)}
# The endings of a pass that report nothing as ready. `sub-issues` is a parent whose work is in its
# children: each of those was checked on its own.
NOT_READY = ("merged", "closed", "draft", "withdrawn", "sub-issues")


def rules_answered(key: str, entry: dict | None, fields: dict, record,
                   not_ready: str | None) -> tuple[str, str | None] | None:
    """May `status=done` be written? Exits with the reason when it may not.

    Returns what the ledger should say about the rules and the commit they were checked on, or None
    for a write that reports no work as ready. The commit is None when nothing was checked.
    """
    entry = entry or {}
    mode = key_mode(key, entry if entry.get("mode") else fields)   # a caller can't change it on the way out
    if fields.get("status") != "done" or mode not in RULE_STAGES:
        if record or not_ready:
            raise SystemExit("rules= and --not-ready go with status=done on a review or an implement key. "
                             "Nothing was written.")
        return None
    head = str(fields.get("head_sha") or "")
    if entry.get("status") == "done" and not record and not not_ready and (
            not head or same_commit(head, str(entry.get("rules_head") or ""))):
        return None
    if not_ready:
        return f"rules not checked: nothing reported ready ({not_ready})", None
    if not shutil.which("rulebook"):
        return "rules not checked: rulebook is not installed", None
    how = ("`review-craft`'s rule-pass.md says how. A pass that ends without reporting work ready says "
           f"why instead: --not-ready {'|'.join(NOT_READY)}")
    merged = {**entry, **fields}
    url = PR_URL.search(str(merged.get("pr_url") or ""))
    repo = merged.get("repo") or (url and url.group(1))
    lacks = [name for name, value in (("rules=<the rule pass record>", record),
                                      ("head_sha=<the commit it is about>", head),
                                      ("pr_url=<the pull request>", repo)) if not value]
    if lacks:
        raise SystemExit(f"{key}: not reported ready, the active rules have no answers yet. "
                         f"Add {', '.join(lacks)}. {how}")
    lint = CODE_DIR.parent / "review-craft" / "rule_lint.py"
    command = [sys.executable, str(lint), str(record), "--repo", str(repo), "--head", head]
    for stage in RULE_STAGES[mode]:
        command += ["--stage", stage]
    done = subprocess.run(command, capture_output=True, text=True)   # it limits its own calls
    print(done.stdout, end="")
    if done.returncode:
        raise SystemExit(f"{done.stderr}{key}: not reported ready, the rule pass is not complete. {how}")
    return f"rules: {done.stdout.strip().splitlines()[-1]}", head


# --------------------------------------------------------------------------- taking a review
# Two Macs can share one Review Desk, and a dispatcher on each sees the same review request. So a
# review is TAKEN there before a session is started for it, and only one dispatcher gets it
# (DEV-2003). `take_review` is the one place that decides whether a session may start: SKILL.md
# follows its verdict and does not read Review Desk's answer itself.

# Millryte's own launcher waits up to 60 seconds for an update, or for the link to the other Mac.
TAKE_TIMEOUT = 90
# How long after a start Allele's list may not show the session yet, in seconds.
CREATE_SETTLES = 60


def shares_records() -> tuple[bool | None, str]:
    """Can a dispatcher on another Mac see the same reviews? `(answer, why)`, None for "unknown".

    Read from `~/.millryte/mac.json`, by the rules of Millryte's agreement between Macs. **The
    file being there is not the answer**: a Mac that has left another one keeps the file, with
    the role `records` and nobody in `macs`, and is on its own again.
    """
    path = Path.home() / ".millryte" / "mac.json"
    try:
        said = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        # A link that leads nowhere is not "no file".
        if isinstance(exc, FileNotFoundError) and not path.is_symlink():
            return False, "this Mac is joined to no other"
        return None, f"{path} cannot be read: {exc}"
    if isinstance(said, dict) and said.get("format") == 1:
        if said.get("role") == "joined":
            return True, "the records are on another Mac"
        if said.get("role") == "records" and isinstance(said.get("macs"), list):
            return ((True, "another Mac uses the records on this one") if said["macs"]
                    else (False, "no other Mac is joined to this one"))
    return None, f"{path} does not say which Mac has the records"


def can_take(rd: dict) -> tuple[str, str]:
    """Which Review Desk is this: `yes`, `no` (it is older than `review take`), `absent`, `broken`.

    Asked with `--help`, which opens no store. Released versions without the command answer it
    with exit 1 and "unrecognized subcommand 'take'".
    """
    state, text, detail = review_desk_run(rd, "review", "take", "--help", json_out=False)
    if state == "ok":
        return ("yes", "") if "review take" in text else ("broken", "its help is not about `take`")
    if state == "refused" and review_desk_unknown(detail):
        return "no", "this Review Desk cannot take reviews yet"
    return ("absent" if state == "absent" else "broken"), detail


def take_call(rd: dict, *args: str) -> tuple[str, dict, str]:
    """One `review take`, `release` or `show`: `(state, document, detail)`.

    `ok`, `held` and `refused` are answers. `not_done` is Millryte saying that the call did
    nothing. **`unclear` is everything else: it may have happened**, also when nothing came back.
    """
    argv = [rd.get("command") or REVIEW_DESK_DEFAULTS["command"], "review", *args, "--json"]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=TAKE_TIMEOUT)
    except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
        return "not_done", {}, f"{argv[0]} could not be run: {exc}"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return "unclear", {}, f"review {args[0]} gave no answer: {exc}"
    text = (done.stdout or "").strip()
    try:
        doc = json.loads(text)
    except ValueError:
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    detail = (review_desk_detail(text) or (done.stderr or "").strip()[:300]
              or f"review {args[0]} exited {done.returncode}")
    if done.returncode == 0 and doc:
        return "ok", doc, ""
    if done.returncode == 1 and doc.get("outcome") == "held":
        return "held", doc, detail
    if done.returncode == 1 and isinstance(doc.get("error"), dict):
        return "refused", doc, detail
    # Millryte's own codes for "nothing was done": bad words, not reachable, not now, not allowed,
    # versions that do not fit. Its other two, 74 and 76, mean that it did or may have.
    return ("not_done" if done.returncode in (64, 69, 75, 77, 78) else "unclear"), doc, detail


def named_sessions(cfg: dict, entry: dict) -> dict | None:
    """The sessions Allele lists under this review's name, `Review #<n> <owner/repo>`: whether each
    is this review's for certain, by id. None when Allele cannot say.

    Without a repository in its name a session may be another one's number, which is not certain.
    """
    listed = allele_listed(cfg)
    if listed is None:
        return None
    name, found = ["Review", f"#{entry.get('number')}"], {}
    for sid, session in listed.items():
        words = str(session.get("label") or "").split()
        if words[:2] == name:
            repo = words[2].lower() if len(words) > 2 else ""
            if repo == str(entry.get("repo")).lower():
                found[sid] = True
            elif "/" not in repo:
                found[sid] = False
    return found


def begun_since(cfg: dict, entry: dict) -> tuple[str | None, bool]:
    """Was a session made after the last `start` for this key? `(its id or None, is that certain)`

    A create can end without an answer although the session was made, so the ledger's word is not
    enough: Allele's list is compared with what it held when the start was allowed.
    """
    sid = entry.get("session_id")
    if sid and sid != entry.get("desk_start_over"):
        return str(sid), True
    now, before = named_sessions(cfg, entry), entry.get("desk_start_seen")
    if now is None:
        return None, False
    new = [s for s in sorted(now) if not isinstance(before, list) or s not in before]
    if new and not isinstance(before, list):
        return None, False
    ours = [s for s in new if now[s]]
    return (ours[0], True) if ours else (None, not new)


def finished_sessions(entry: dict) -> set:
    """The sessions that this ledger saw through to the end of a round: `done` was written while
    each was the one on the review. Allele often still lists them under the review's name. That
    holds for good, also when the entry is set back to `active` with the same session later."""
    done, current = set(), None
    for record in entry.get("history") or []:
        fields = record.get("set") or {}
        current = fields.get("session_id", current)
        if fields.get("status") in ("done", "merged") and current:
            done.add(str(current))
    return done


def other_sessions(cfg: dict, entry: dict, alone: bool, cleared: list, linked=()) -> tuple:
    """**The rule before every create**: does a session exist that may be on this review already?
    `((id, its state) or None, doubts, the list that was judged)`, a doubt being `(why, what to
    pass to --instead-of, Mac)`. A start records that same list: a second reading could hold a
    session that nobody judged.

    `linked` are sessions known to be on it. Then the one in this ledger, and every session that
    Allele lists under the review's name. Those do not count that are gone, that the user has just
    said yes about, that finished an earlier round, and that were there at the last start, because
    that start judged them. One that this ledger cannot explain is a question.

    A list that cannot be read is a question too, but not for a Mac on its own: the create goes
    through the same Allele, which then says itself that it cannot.
    """
    named, seen = named_sessions(cfg, entry), entry.get("desk_start_seen")
    if named is None and alone:
        return None, [], None
    current, over, doubts = entry.get("session_id"), entry.get("desk_start_over"), []
    passed = {str(over)} | finished_sessions(entry) | set(seen if isinstance(seen, list) else [])
    known = [str(s) for s in linked]
    if current and str(current) not in passed:
        known.append(str(current))
    if named is None and "unknown" not in cleared:
        doubts.append(("Allele's list of sessions cannot be read, so a session for it may exist",
                       "unknown", None))
    for sid in dict.fromkeys([*known, *(s for s in sorted(named or {}) if s not in passed)]):
        if sid in cleared:
            continue
        verdict, said = allele_session_status(cfg, sid)
        if verdict == "gone":
            continue
        if verdict != "there":
            doubts.append((f"Allele cannot say whether session {sid} still works: {said}", sid, None))
        elif sid in known or (named[sid] and entry.get("desk_start_at") and isinstance(seen, list)):
            # Known, or made since this ledger's last start, under this review's whole name.
            return (sid, said), [], named
        else:
            doubts.append((f"session {sid} has this review's name and is {said}, and this ledger "
                           "does not know it", sid, None))
    if (entry.get("desk_start") and (not current or current == over) and "unknown" not in cleared
            and time.time() - (entry.get("desk_start_at") or 0) < CREATE_SETTLES
            and not any(d[1] == "unknown" for d in doubts)):
        # `release` has not judged that start.
        doubts.append(("a start was allowed less than a minute ago, and Allele's list may not show "
                       "its session yet", "unknown", None))
    return None, doubts, named


def ticket_asked(rd: dict, entry: dict) -> tuple[bool, str]:
    """Does Review Desk ask for the ticket of this review's held-back findings, and if not, why?"""
    state, items, detail = review_desk_work(rd, "--repo", canonical_repo(entry["repo"]))
    if state != "ok":
        return False, f"it is not known whether Review Desk asks for its ticket: {detail}"
    if any(isinstance(i, dict) and i.get("kind") == "nits_to_ticket"
           and str(i.get("pr")) == str(entry["number"]) for i in items):
        return True, ""
    return False, ("Review Desk asks for no ticket for it, and `--not-taken` is only for that. "
                   "Claim it again and take it without `--not-taken`")


def take_review(cfg: dict, key: str, instead_of: str | None = None,
                not_taken: bool = False) -> dict:
    """May a session be started for this claimed review? Writes the ledger, returns the verdict.

      start          yes. The review is this dispatcher's, or there is nobody to share it with.
      elsewhere      no. Another dispatcher has it: `taken_by` names the Mac.
      session-there  no. `session_id` is a live session on this Mac that is already on it.
      ask            no, not before the user has decided. One question names everything that is
                     not known, and `ask_about` is what to pass to `--instead-of` after a yes.
      no-start       no, and `why` says what is wrong.

    **A review this call took is released again when no session follows**, or nobody could start
    one. One that was taken before, or whose answer was lost, is never released here.

    `not_taken` is for `nits_to_ticket`: a posted review cannot be taken. Everything else holds.
    """
    entry = ledger_get(key) or {}
    if entry.get("mode") != "review" or not entry.get("repo") or not entry.get("number"):
        raise SystemExit(f"{key} is not a review with a repository and a number in the ledger")
    if entry.get("status") != "claimed":
        raise SystemExit(f"{key} is `{entry.get('status')}`; claim it first (status=claimed)")
    rd = review_desk_cfg(cfg)
    named = f"{entry['repo']}#{entry['number']}"
    # An earlier take may have got the review without this ledger learning of it.
    marked = bool(entry.get("desk_unclear"))

    def say(verdict: str, why: str, status: str = "queued", **fields) -> dict:
        ledger_put(key, {"status": status, "desk_unclear": marked, "desk_asked": None,
                         "desk_yes": None, **fields},
                   by="dispatcher", note=f"take: {verdict}: {why}")
        shown = {k: fields[k] for k in ("taken_by", "session_id") if fields.get(k)}
        return {"verdict": verdict, "key": key, "review": named, "status": status,
                "why": f"{named}: {why}", **shown}

    def start(why: str, taking=None, fresh=False, doubts=(), linked=(), sure=True, **fields) -> dict:
        """The only way to `start`, and so the one place that looks for other sessions first."""
        fields = {"desk_unclear": False, **fields}
        there, more, seen = other_sessions(cfg, entry, shared is False, cleared, linked)
        if there:
            # Kept taken: a session on this Mac is on it.
            return say("session-there", f"Allele says {there[0]} is {there[1]}", "active",
                       session_id=there[0], **{"desk_taking": taking, **fields})
        doubts = [d for d in [*doubts, *more] if d[1] not in cleared]
        if doubts:
            # One question about all of it.
            why, mac = "; ".join(d[0] for d in doubts), next((d[2] for d in doubts if d[2]), None)
            about = ",".join(dict.fromkeys([*cleared, *(d[1] for d in doubts)]))
            keeps, fields["desk_unclear"] = taking, marked or fields["desk_unclear"]
            if fresh:
                # Released, because this very call took it, so that it is nobody's again.
                left, _, said = take_call(rd, "release", "--review", str(fields["desk_review"]))
                keeps, fields["desk_unclear"] = (None, False) if left == "ok" else (keeps, True)
                if keeps:
                    why += f". It could not be released ({said}), so it is still taken on this Mac"
            asked = {"at": int(time.time()), "head": entry.get("head_sha"), "about": about,
                     "why": why, "taken": keeps, "not_taken": not_taken}
            # Not `sure`: it is not this dispatcher's until the user has said so.
            fields = {"desk_taking": keeps if sure else None, **fields, "desk_asked": asked}
            fields.pop("review_desk_id", None)
            fields.pop("desk_new", None)
            return {**say("ask", why, ELSEWHERE if mac else "queued", **fields,
                          **({"taken_by": mac} if mac else {})), "ask_about": about}
        return say("start", why, "claimed", **{
            "desk_taking": taking, "taken_by": None, "desk_start": taking or "untaken",
            "desk_start_at": int(time.time()), "desk_start_over": entry.get("session_id"),
            "desk_start_seen": None if seen is None else sorted(seen), **fields})

    cleared = [i for i in (instead_of or "").split(",") if i]
    shared, about = shares_records()
    if not_taken:
        asked, detail = ticket_asked(rd, entry)
        if not asked:
            return say("no-start", detail)
        # What was taken before stays so: that review is finished.
        return start("the review is posted, and this is about its ticket", desk_new=False,
                     desk_taking=entry.get("desk_taking"), desk_unclear=marked)
    if review_desk_off(rd):
        return start("Review Desk is switched off for this instance")
    can, detail = can_take(rd)
    if can != "yes":
        if shared is False:
            return start(f"as before: {detail}")
        if can == "no":
            return say("no-start", f"{detail}, and {about}. Update Review Desk on this Mac: "
                                   "without it, both Macs could start this review")
        return say("no-start", f"Review Desk cannot be used ({detail}), and {about}")

    head, title = entry.get("head_sha"), entry.get("title")
    which = (["--repo", canonical_repo(entry["repo"]), "--pr", str(entry["number"]),
              "--head", str(head)] if head
             else ["--review", str(entry.get("review_desk_id") or entry.get("desk_review") or "")])
    # Before the call, and on the disk: if this program ends before it has written the answer, the
    # next take has to know that the review may be this dispatcher's. Every answer below writes
    # what is known then, and one that surely did nothing puts back what was known before.
    ledger_put(key, {"desk_unclear": True}, by="dispatcher", note="take: asking Review Desk",
               on_disk=True)
    state, doc, detail = take_call(rd, "take", *which, *([f"--title={title}"] if title else []),
                                   "--ledger", key)
    review, taken, outcome = review_of(doc) or {}, doc.get("taken"), doc.get("outcome")
    rid = review_id(review.get("id"))
    if state in ("ok", "held"):
        whole = rid is not None and isinstance(taken, dict) and taken.get("id") is not None
        if state == "ok":
            whole = (whole and outcome in ("taken", "already_yours")
                     and isinstance(doc.get("started"), bool))
        if not whole:
            state, detail = "unclear", "the answer of `review take` could not be read"

    if state in ("unclear", "not_done") and shared is False:
        return start(f"as before: Review Desk cannot be used ({detail})",
                     desk_unclear=marked or state == "unclear")
    if state == "unclear":
        # It may be ours now. Nothing is started and nothing released: the next take says
        # `already_yours`, and `desk_unclear` then says that no session was started for it.
        return say("no-start", f"it is not known whether the review was taken: {detail}",
                   desk_unclear=True)
    if state == "not_done":
        return say("no-start", f"Review Desk cannot be reached: {detail}")
    if state == "refused":
        if doc["error"].get("code") == "already_posted":
            # Finished, like every posted round: a new commit or a new request brings it back.
            # Without its old session, which would otherwise be reported lost and replaced.
            return say("no-start", detail, "done", session_id=None)
        return say("no-start", detail)

    ours = {"desk_review": rid, "desk_held": None}
    fresh, lost = outcome == "taken", False
    if state == "held":
        # The same Mac and not the same workspace. With the id in this ledger it is still ours: this
        # dispatcher was started again in a new Allele workspace. With only the mark it may be.
        mine = taken.get("same_mac") is True
        lost = mine and marked and taken["id"] != entry.get("desk_taking")
        if not lost and not (mine and taken["id"] == entry.get("desk_taking")):
            where = taken.get("mac_name") or "another Mac"
            if mine:
                where += f", by another dispatcher (workspace {taken.get('workspace') or 'unknown'})"
            return say("elsewhere", f"taken on {where}", ELSEWHERE, taken_by=where,
                       desk_review=rid, desk_held=taken["id"], desk_unclear=False)
        begun = bool(review.get("session_id"))
    else:
        begun = doc["started"]

    # What cannot be told about it: `(why, what to pass to --instead-of, Mac)`. `start` looks for the
    # sessions on this Mac itself.
    doubts, linked = [], str(review.get("session_id") or "")
    known = [linked] if begun and linked else []
    if lost:
        doubts.append((f"it was taken on this Mac in the workspace {taken.get('workspace')}, most "
                       "likely by this dispatcher before it was started again, and no session is "
                       "known for it", "unknown", None))
    elif not fresh and not begun and not marked and entry.get("desk_start") != taken["id"]:
        doubts.append(("it is taken in this dispatcher's name, and this ledger does not say what "
                       "became of it", "unknown", None))
    if known and linked not in cleared and shared is not False:
        looked, full, said = take_call(rd, "show", "--review", str(rid))
        on = full.get("session_on") if looked == "ok" else None
        if not isinstance(on, dict) or not isinstance(on.get("same_mac"), bool):
            known = []
            doubts.append((f"session {linked} began it, and it is not known on which Mac "
                           f"({said or 'Review Desk does not say'})", linked, None))
        elif not on["same_mac"]:
            known, mac = [], on.get("mac_name") or "another Mac"
            doubts.append((f"a session on {mac} began it, and only that Mac can say whether it "
                           "still works", linked, mac))
    elif begun and not linked and not entry.get("session_id"):
        doubts.append(("somebody began it without saying which session", "unknown", None))
    if entry.get("session_id") and entry.get("desk_start") == taken["id"] \
            and entry["session_id"] != entry.get("desk_start_over"):
        known.append(entry["session_id"])   # on this very round, also when it calls itself done
    # Only a review that was begun is resumed: `brief` tells the worker so by `review_desk_id`.
    # One that nobody began holds no work, so a failed create may release it.
    return start(f"review {rid} is taken for this dispatcher", taken["id"], fresh, doubts, known,
                 sure=not lost, desk_new=fresh or (state == "ok" and not begun), **ours,
                 **({"review_desk_id": rid} if begun else {}))


def release_review(cfg: dict, key: str) -> dict:
    """The create failed: let somebody else have the review. `released` or `kept`, and why.

    **Kept whenever a session may exist**, because releasing does not stop it and the other Mac
    would start a second one. Kept too when this claim did not take it: that review was begun
    before, and a finished one that stays taken tells a late dispatcher that it was picked up.
    """
    entry = ledger_get(key) or {}
    if entry.get("status") != "claimed" or not entry.get("desk_start"):
        raise SystemExit(f"{key} has no start to take back; `take` it first")

    def say(verdict: str, why: str, status: str = "queued", **fields) -> dict:
        ledger_put(key, {"status": status, **fields}, by="dispatcher",
                   note=f"release: {verdict}: {why}")
        named = f"{entry.get('repo')}#{entry.get('number')}"
        return {"verdict": verdict, "key": key, "review": named, "status": status,
                "why": f"{named}: {why}"}

    sid, certain = begun_since(cfg, entry)
    if sid:
        return say("kept", f"session {sid} was made for it", "active", session_id=sid)
    if not certain:
        return say("kept", "Allele does not settle whether a session was made")
    # No session followed the last start, as far as Allele knows. One may still come up, so
    # `desk_start_at` and `desk_start_seen` stay, and the next take looks again.
    none = {"desk_start": None, "desk_unclear": True}
    if not entry.get("desk_taking"):
        return say("released", "it was started without being taken", **none)
    if not entry.get("desk_new"):
        return say("kept", "it was this Mac's before this attempt, and stays so", **none)
    rd = review_desk_cfg(cfg)
    state, doc, detail = take_call(rd, "release", "--review", str(entry["desk_review"]))
    if state == "ok" and doc.get("outcome") in ("released", "not_taken"):
        return say("released", f"review {entry['desk_review']} is free again",
                   desk_start=None, desk_unclear=False, desk_taking=None)
    return say("kept", f"it could not be released, so it is still taken on this Mac: {detail}",
               **none)


def cmd_take(args) -> None:
    answer = take_review(load_config(), args.key, args.instead_of, args.not_taken)
    print(json.dumps(answer, ensure_ascii=False))
    raise SystemExit(0 if answer["verdict"] == "start" else 1)


def cmd_release(args) -> None:
    answer = release_review(load_config(), args.key)
    print(json.dumps(answer, ensure_ascii=False))
    raise SystemExit(0 if answer["verdict"] == "released" else 1)


# --------------------------------------------------------------- the posting check

def normalise_body(text: str | None) -> str:
    """Compare two review bodies the way two systems can actually agree on.

    GitHub hands back a body it has stored, and what it stores is not byte-identical to what was
    sent: line endings come back as CRLF where the poster sent LF, and trailing spaces survive a
    round trip in one direction and not the other. A byte-exact comparison therefore answers "no
    matching review" about the very review it is looking at, and the caller posts a second one on
    somebody's pull request. Normalising is not laxness here; byte-exactness is the bug.
    """
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def gh_pages(payload) -> list:
    """Flatten `gh api --paginate --slurp`, tolerating a single page that was not wrapped.

    `--slurp` wraps each page in an outer array, so the shape is a list of lists. Both shapes are
    accepted because the one that matters is cheap to accept and getting it wrong means reading
    an empty list of reviews — which is the answer that posts a duplicate.
    """
    if not isinstance(payload, list):
        return []
    if payload and isinstance(payload[0], list):
        return [item for page in payload for item in (page or [])]
    return payload


def cmd_review_posted(args) -> None:
    """Has the principal's approved review already been posted on this pull request?

    Read-only, and the one thing standing between `draft_approved` and a duplicate review on
    somebody's pull request. Review Desk leaves `draft_approved` listed until something reports
    the draft posted — it has no lease and says so — so a session that posts and then dies is
    followed by one that would post again. GitHub is the only system that knows, which is why
    this lives here rather than in a brief: a check only written down in prose is a check that
    cannot be tested, and this one's failure mode is public.

    **Three tests, and all three must hold**, because each one on its own matches something it
    should not:

      login  the principal's, so the author's review and a bot's are not mistaken for ours.
      time   submitted at or after the approval, so the previous round's review is not. A tie on
             the second resolves to "after": the inclusive side is the one that SKIPS the post,
             and between a missed duplicate and a caused one there is no contest.
      body   the approved text, normalised, so the principal's own hand-written review on the
             same pull request is not read as this draft.

    A `PENDING` review is GitHub's word for one that exists and has not been submitted. It is not
    posted and must not be counted.
    """
    cfg = load_config()
    entry = ledger_get(args.key)
    if not entry:
        raise SystemExit(f"no ledger entry for {args.key}; this check reads its repo and number")
    repo, number = entry.get("repo"), entry.get("number")
    if not repo or not number:
        raise SystemExit(f"{args.key} carries no repo/number in the ledger, and this check needs "
                         f"both to ask GitHub anything")
    login = (cfg["github"].get("login") or "").strip().lower()
    if not login:
        raise SystemExit("github.login is not set in config.json, so there is no author to match")
    body = sys.stdin.read() if args.body_file == "-" else Path(args.body_file).read_text()
    want = normalise_body(body)
    # Paginated, because a long-lived pull request can hold more than one page of reviews and the
    # principal's is as likely to be on the second. `per_page=100` alone was the first version of
    # this line, and it is exactly the shape that posts a duplicate on a busy pull request.
    reviews = gh_pages(gh("api", "--paginate", "--slurp",
                          f"repos/{repo}/pulls/{number}/reviews?per_page=100"))
    hit = None
    for review in reviews:
        if (review.get("user") or {}).get("login", "").strip().lower() != login:
            continue
        if (review.get("state") or "").upper() == "PENDING":
            continue
        at = review.get("submitted_at")
        if not at or parse_iso(at) < float(args.approved_at):
            continue
        if normalise_body(review.get("body")) != want:
            continue
        hit = review
        break
    if args.json:
        print(json.dumps({"posted": bool(hit), "review_id": (hit or {}).get("id"),
                          "submitted_at": (hit or {}).get("submitted_at"),
                          "state": (hit or {}).get("state"), "repo": repo, "number": number,
                          "login": login, "reviews_read": len(reviews)}, ensure_ascii=False))
    elif hit:
        print(f"posted: review {hit['id']} by {login}, {str(hit.get('state', '')).lower()}, at "
              f"{hit.get('submitted_at')} — do NOT post again. Record it with "
              f"`review-desk draft posted --review <id> --github-review {hit['id']}`.")
    else:
        print(f"not posted: none of the {len(reviews)} review(s) on {repo}#{number} is by "
              f"{login}, at or after the approval, with this body. Posting is the next step.")


# --------------------------------------------------------------------------- status / doctor

def ledger_who(entry: dict) -> str:
    """The last column of a list: the session, or the open question, or who else has the review."""
    if entry.get("desk_asked"):
        if entry.get("desk_yes"):
            return f"YES, waits for a place: {entry.get('repo')}#{entry.get('number')}"
        return f"ASKED, no answer yet: {entry.get('repo')}#{entry.get('number')}"
    return entry.get("session_name") or entry.get("taken_by") or "-"


def cmd_ledger(args) -> None:
    if args.action == "list":
        for key, entry in ledger_all().items():
            if args.all or entry.get("status") in ALIVE | {"queued"} or entry.get("desk_asked"):
                print(f"{key:<22} {entry.get('mode', ''):<12} {entry.get('status', ''):<12} {ledger_who(entry)}")
    elif args.action == "children":
        # Parent fan-out recovery. A coordinator that died leaves live children, and this is
        # the only way to find them: `parent` is written on every child and, until this
        # existed, read by nothing — so a replacement coordinator re-dispatched live children
        # onto live branches.
        #
        # Prints every status on purpose, not just ALIVE. A replacement that cannot see the
        # discarded and failed children will dispatch them again, which is the same defect
        # wearing a different hat.
        for key, entry in sorted(ledger_all().items()):
            if entry.get("parent") == args.key:
                print(f"{key:<22} {entry.get('mode', ''):<12} {entry.get('status', ''):<12} "
                      f"{entry.get('session_id') or '-':<38} {entry.get('session_name') or '-'}")
    elif args.action == "get":
        print(json.dumps(ledger_get(args.key), indent=2, ensure_ascii=False))
    else:
        fields = {}
        for pair in args.fields:
            k, _, v = pair.partition("=")
            try:
                fields[k] = json.loads(v)
            except json.JSONDecodeError:
                fields[k] = v
        if "status" in fields and (ledger_get(args.key) or {}).get("desk_asked"):
            fields.setdefault("desk_asked", None)   # the question of `take` is answered
        if "rules_head" in fields:
            raise SystemExit("rules_head is written by the check of rules=, not by hand. Nothing was written.")
        record = fields.pop("rules", None)   # a path to a file that goes away: checked, not kept
        rules = rules_answered(args.key, ledger_get(args.key), fields, record, args.not_ready)
        note = args.note
        if rules:
            said, fields["rules_head"] = rules
            note = f"{note}; {said}" if note else said
            if not fields["rules_head"]:
                print(said)
        entry = ledger_put(args.key, fields, note=note, by=args.by)
        print(f"{args.key}: {entry.get('status')}")


def allele_dispatched(live: dict) -> int:
    """Sessions allele counts against its own cap.

    The discriminator is `origin.kind == "dispatched"`, verified against a live
    state file, and carried over from the socket's `dispatched` by `allele_listed` — an earlier proposal for this line read a boolean `origin.dispatched`
    that does not exist, and would have printed 0 forever.

    No state filter, deliberately: allele's `live_dispatched_count` filters on
    `origin.is_dispatched()` alone, and its own comment says "'Exist' is literal: a suspended
    or finished worker holds its slot until it is discarded."
    """
    return sum(1 for s in live.values() if (s.get("origin") or {}).get("kind") == "dispatched")


def allele_dispatch_limit(cfg: dict) -> str:
    """`dispatch.max_sessions` from allele's settings, or '?' if it cannot be read.

    Unreadable is not zero and must never print as a number: a cap of 0 would read as "you
    are already over" and a cap of 35 read from nowhere would read as headroom that may not
    exist. `D status` is a diagnostic, so it says it does not know.
    """
    path = (cfg.get("allele") or {}).get("settings_file") or "~/.config/allele/settings.json"
    try:
        return str(json.loads(Path(path).expanduser().read_text())["dispatch"]["max_sessions"])
    except Exception:
        return "?"


def quiet_runs() -> list[int]:
    """Lengths of the quiet runs recorded so far. Unreadable or absent reads as none, because a
    diagnostic that fails on its own optional log file is worse than one that says nothing."""
    try:
        lines = quiet_log().read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(int(json.loads(line)["ticks"]))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
    return out


def last_error() -> str | None:
    """The newest record in the poller's error log, for `status`. None when there is none.

    Read defensively on purpose: a `status` that raises because the error log is unreadable would
    hide every other number on the line, which is the opposite of what the log is for.
    """
    try:
        lines = [l for l in error_log().read_text(errors="replace").splitlines() if l.strip()]
    except OSError:
        return None
    if not lines:
        return None
    try:
        record = json.loads(lines[-1])
    except ValueError:
        return lines[-1][:200]
    # `ago` rather than a bare `pass`: an unreadable `at` used to drop the age from the line with no
    # sign it had been dropped, which is the same conflation `ago` was fixed to avoid.
    age = f", {ago(record.get('at'))}"
    return f"{record.get('section')}{age}: {record.get('error')} · {len(lines)} in {error_log()}"


def ago(stamp: str | None) -> str:
    """A human age for a stored timestamp, distinguishing absent data from unreadable data.

    `except Exception` rather than a tuple, deliberately. `parse_iso(None)` raises `AttributeError`
    on `None.replace`, which the original tuple did not catch — so a `sources` bucket written by
    another version of this file, with different key names, took `status` down with it. `status` is
    SKILL.md start-up step 2, and a diagnostic that raises is worse than one that shrugs.
    """
    if stamp is None:
        return "never"
    try:
        return f"{int(time.time() - parse_iso(stamp))}s ago"
    except Exception:
        return "unreadable"


def source_summary() -> str | None:
    """Per-source counts for `status`: what each source last returned, and when it last had work.

    This is the line that would have shown DEV-794 on the day. `poller heartbeat: 31s ago` was true
    throughout an incident in which the GitHub search was returning nothing over ten open review
    requests, because a heartbeat measures the process and not what the process could see.
    """
    sources = read_json(poll_state(), {}).get("sources") or {}
    if not sources:
        return None
    parts = []
    for name in sorted(sources):
        seen = sources[name]
        part = f"{name} {seen.get('last_count', '?')} items {ago(seen.get('last_at'))}"
        if not seen.get("last_count") and seen.get("last_nonempty_at"):
            part += f" (last non-empty {ago(seen['last_nonempty_at'])})"
        if seen.get("zero_streak"):
            part += f" [{seen['zero_streak']} empty in a row]"
        parts.append(part)
    return " · ".join(parts)


def cmd_status(args) -> None:
    cfg = load_config()
    try:
        live, archived = allele_state(cfg)
    except Exception as exc:
        live, archived = {}, set()
        print(f"(allele state unreadable: {exc})")
    hb = heartbeat()
    beat = hb.read_text().strip() if hb.exists() else None
    age = f"{int(time.time() - parse_iso(beat))}s ago" if beat else "never"
    # Two counts, deliberately side by side, because they measure different things and only
    # one of them bites. `max_workers` refuses nothing anywhere in this file — it is a number
    # the Dispatcher is asked to respect — and it counts *ledger entries*, while allele counts
    # *sessions*. They diverge by exactly the reviewers each worker dispatches, which never
    # reach the ledger: `D status` has read `working 0/15` while allele held fifteen.
    print(f"poller heartbeat: {age} · ledger working {working_count()}/{cfg['limits']['max_workers']}"
          f" (advisory) · allele dispatched {allele_dispatched(live)}/{allele_dispatch_limit(cfg)}"
          f" (enforced)")
    # The heartbeat above says the poller is alive. It does NOT say an event reached anyone, and
    # DEV-794 is three hours of `heartbeat 31s ago` over a poller that surfaced 1 of 10 review
    # requests. Until the event channel is acknowledged rather than hoped at, the most useful
    # second number is whether a section has been throwing -- which stdout may never have carried.
    # What each source last returned. An empty source is the failure mode the heartbeat cannot
    # see, and the one that cost six days of unsurfaced review requests (DEV-794, DEV-799).
    sources = source_summary()
    print(f"sources: {sources}" if sources else "sources: nothing recorded yet")
    failure = last_error()
    print(f"last poller error: {failure}" if failure else "last poller error: none recorded")
    # "Nothing is happening" was previously only inferable — from a heartbeat that advances whether
    # or not anything was delivered. This says it. `quiet_since` is the honest half of the pair: a
    # count of ticks means nothing without the interval that produced them.
    quiet = read_json(poll_state(), {})
    # The recorded runs print either way. A poll-state that has never started still sits beside a
    # quiet-log from a previous install or a restored backup, and a measurement that exists but is
    # not shown is the same failure as not taking it.
    runs = quiet_runs()
    seen = f" · {len(runs)} run(s) recorded, longest {max(runs)} ticks" if runs else ""
    if not quiet.get("started"):
        print(f"quiet ticks: — (this instance has never polled){seen}")
    else:
        ticks = quiet.get("quiet_ticks", 0)
        since = f" since {quiet['quiet_since']}" if ticks and quiet.get("quiet_since") else ""
        print(f"quiet ticks: {ticks} consecutive{since}"
              f"{' — no events delivered' if ticks else ' — last tick had events'}{seen}")
    print(f"{'KEY':<22} {'MODE':<12} {'LEDGER':<12} {'ALLELE':<14} SESSION")
    for key, entry in ledger_all().items():
        if not (args.all or entry.get("status") in ALIVE | {"queued"} or entry.get("desk_asked")):
            continue
        sid = entry.get("session_id")
        allele = (live.get(sid) or {}).get("last_known_status") or ("archived" if sid in archived else ("missing" if sid else "-"))
        print(f"{key:<22} {entry.get('mode', ''):<12} {entry.get('status', ''):<12} {allele:<14} {ledger_who(entry)}")


# --------------------------------------------------------------------------- watchers on the box

# Flags of `watch` that consume the next token. Needed because the tokeniser below has to know
# which bare word is the ledger key: `watch --pr Acme-Corp/acme-portal#7395 ACME-614` is a real
# command line off this machine (repository and key renamed), and a walker that skipped only
# `--instance`'s value would read the repo#number as the key, look it up, find no entry, and
# report the wrong thing.
# `--max-ticks` and `--max-hours` are here because they were added by the same change as this set
# and were missed: `watch --max-hours 2 ACME-563` parses `2` as the key, which spares a real orphan
# forever and lists it under a key that does not exist. Any flag added to the `watch` parser that
# takes a value must be added here too, and a `store_true` flag must not be.
WATCH_VALUE_FLAGS = {"--instance", "--as", "--pr", "--max-ticks", "--max-hours"}


def etime_secs(etime: str) -> int | None:
    """`ps` elapsed time to seconds. Four widths in the wild: `04:26`, `15:05:54`, `01-20:16:46`
    and `06-14:12:27`. Display only — nothing in `reap` gates a signal on age, and if anything
    ever does, this parser stops being cosmetic."""
    days, _, rest = etime.strip().rpartition("-")
    try:
        parts = [int(p) for p in rest.split(":")]
        offset = int(days or 0) * 86400
    except ValueError:
        return None
    if len(parts) not in (2, 3):
        return None
    secs = 0
    for part in parts:
        secs = secs * 60 + part
    return offset + secs


def age_words(etime: str) -> str:
    secs = etime_secs(etime)
    if secs is None:
        return etime
    days, rest = divmod(secs, 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return f"{days}d{hours}h"
    return f"{hours}h{rest // 60:02d}m" if hours else f"{rest // 60}m{rest % 60:02d}s"


def parse_watch_argv(argv: list[str]) -> dict | None:
    """Read one `ps` argv as a `watch` invocation, or return None.

    This is the safety-critical function in `reap`, because everything it returns gets a SIGTERM.
    Two filters, and neither is belt-and-braces — each closes a false positive that is live on
    the machine this was written on, and each covers the other's gap:

      * **The script must be at argv index 0, 1 or 2.** `ps` flattens argv to a space-joined
        string with no quoting, so a wrapper's whole command line arrives as tokens
        indistinguishable from real arguments. Every watcher here is started through
        `/bin/zsh -c 'source … && eval "python3 …/dispatcher.py --instance … watch ACME-667 …"'`,
        and that wrapper's flattened tokens contain `…/dispatcher.py`, `--instance`, the path,
        `watch` and the key — so "some token ends in /dispatcher.py" passes on the wrapper. The
        index does not: a real invocation has the script at 1 (interpreter first), the wrapper
        buries it deep inside index 2's `-c` string.
      * **argv[0] must be a python interpreter, case-folded**, unless it is the script itself.
        `casefold` is not tidiness: the live watchers' argv[0] is
        `…/Python.framework/Versions/3.10/Resources/Python.app/Contents/MacOS/Python`, whose
        basename is `Python`, and `"Python".startswith("python")` is False — a version of this
        check without it matched **zero of the nine** orphans while reporting a clean run. This
        filter is what stops `/bin/sh -c "/path/dispatcher.py watch K"`, where the script does
        land at index 2.

    The third live false positive needs no filter of its own: three `claude` sessions on this box
    carry the words "dispatcher.py" and "watch" in their *prompt text*, one of them the session
    that wrote this function. They fail both tests.

    **Do not simplify this to a content match.** A wrapper's argv text is character-identical to
    its child's, so no test on the *words* can tell them apart — argv[0] and the index are the only
    two things that differ, which is why both are checked and why neither is redundant. A version
    of this function that greps the joined argv would send SIGTERM to thirteen shell wrappers and
    ten Claude sessions, and would report a tidy list while doing it.
    """
    if not argv:
        return None
    script = next((i for i, a in enumerate(argv[:3]) if os.path.basename(a) == "dispatcher.py"), None)
    if script is None:
        return None
    # `python3 -c '/x/dispatcher.py watch K'` puts the script at index 2 behind a python argv[0], so
    # it is the one shape both filters above pass together. `-c` means the following token is a
    # program to read, never a script to run, so its presence before the script settles it.
    if "-c" in argv[:script]:
        return None
    head = os.path.basename(argv[0]).casefold()
    if script > 0 and not (head.startswith("python") or head == "dispatcher.py"):
        return None
    rest, cmd, key, as_, where = argv[script + 1:], None, None, None, None
    i = 0
    while i < len(rest):
        token = rest[i]
        if token.startswith("-"):
            name, sep, value = token.partition("=")
            if not sep and name in WATCH_VALUE_FLAGS:
                value = rest[i + 1] if i + 1 < len(rest) else None
                i += 1
            if name == "--instance":
                where = value
            elif name == "--as":
                as_ = value
        elif cmd is None:
            cmd = token
        elif key is None:
            key = token
        i += 1
    if cmd != "watch" or not key:
        return None
    return {"key": key, "as": as_, "instance": where, "script": argv[script]}


VERSION_SEGMENT = re.compile(r"^\d+(?:\.\d+)+$")


def script_version(script: str) -> str | None:
    """The plugin version a watcher is *running*, read out of its own script path.

    Not cosmetic. `gh-acme-portal-7395`'s watcher was executing locus 0.5.2 while every other
    watcher on the box ran 0.5.4: an orphan outlives the install that started it, because the
    plugin cache keeps a directory per version and a running process holds the path it was
    launched with. So `reap` must never key on one `dispatcher.py` location — it matches any argv
    token whose basename is `dispatcher.py`, which is what makes it version-agnostic — and
    `doctor` has to *show* the version, or the next person debugging a missed watcher has no way
    to see that two different programs are involved.
    """
    for part in reversed(Path(script).parts):
        if VERSION_SEGMENT.match(part):
            return part
    return None


def cursor_path(key: str, as_: str | None) -> Path:
    return watch_dir() / (f"{key}.{as_}.json" if as_ else f"{key}.json")


def attribute_instance(parsed: dict, sole: Path | None) -> Path | None:
    """Which instance this watcher belongs to, or None when that cannot be established.

    None is not a shrug — it is what keeps `reap` from signalling a process it cannot prove is
    ours. Everything `reap` terminates comes through here.

    An argv that names `--instance` answers it outright. An argv that does not needs `sole` AND a
    cursor of ours for that key: see the comment at the `sole` assignment for why the sole instance
    alone is not enough, and why a cursor is the only evidence available to a process that cannot
    read another process's environment.
    """
    if parsed["instance"]:
        try:
            return instance_path(parsed["instance"]).resolve()
        except SystemExit:
            return None
    if sole and cursor_path(parsed["key"], parsed["as"]).exists():
        return sole
    return None


def live_watchers() -> list[dict]:
    """Every `watch` process on this machine, with the ones belonging to this instance resolved.

    `ps` rather than a pidfile, and that is the whole reason this is not the simpler design: the
    nine orphans DEV-795 is about were started before any version of this code could have written
    a pidfile. A mechanism that cannot see the population it was built for is a mechanism that
    reports a clean machine.

    Status is filled in **only** for watchers attributable to this instance. Reading our ledger
    for another instance's key would not be a missing answer, it would be a confident wrong one —
    two instances can hold the same key with different statuses.
    """
    try:
        # `errors="replace"`: this list holds every process on the machine, and one of them with an
        # argument that is not UTF-8 raised UnicodeDecodeError out of `reap` and `doctor` (DEV-1691).
        out = subprocess.run(["ps", "-Ao", "pid=,etime=,args="], capture_output=True, text=True,
                             errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"cannot run ps: {exc}") from None
    here = instance().resolve()
    # A watcher resolved from $DISPATCHER_INSTANCE, or by being the only instance installed, carries
    # no `--instance` in its argv — `resolve_instance` documents both paths.
    #
    # An earlier version of this comment claimed attributing such a watcher to the sole installed
    # instance is safe because "any other resolution would have had to name it". **That is false**,
    # and a review caught it: `instance_path` accepts an absolute path anywhere on the filesystem,
    # so `$DISPATCHER_INSTANCE=/opt/elsewhere/inst` is a legal launch whose argv names no instance
    # and whose instance is not the one under DISPATCHER_HOME. On a single-instance box that
    # assumption would have made another instance's *live* watcher reapable — a wrong SIGTERM,
    # which is the one failure this whole function exists to avoid.
    #
    # Another process's environment cannot be read from `ps`, so the gap cannot be closed by
    # inspecting the process. It is closed with evidence from our own filesystem instead: a watcher
    # belonging to this instance writes its cursor into *our* `runtime/watch/` at the end of every
    # tick, so the cursor existing is corroboration that the process is ours. Both ways this fails
    # are the safe way — a cursor already pruned, or a watcher that has not finished its first tick,
    # leaves the process unattributed and therefore never signalled.
    installed = sorted(p.parent for p in DISPATCHER_HOME.glob("*/config.json"))
    sole = installed[0].resolve() if len(installed) == 1 else None
    # Read once for the whole sweep, and an unreadable one reads as "drafts are work", which
    # keeps every watcher — the safe direction for a function whose answer `cmd_reap` deletes on.
    #
    # **It is not what makes `doctor` survive a malformed config, and an earlier version of this
    # comment claimed it was.** `doctor` reads the config through `config_report` and reports a
    # file it cannot parse as its first finding (DEV-979); until that landed, `cmd_doctor`'s own
    # first line was an unguarded `load_config()` and it died with a `JSONDecodeError` before any
    # check ran, while `reap --dry-run` on the same instance exited 0 and printed cleanly. Both
    # guards are still needed and they answer different questions: this one decides what `reap`
    # may DELETE and so fails safe by keeping every watcher, and `config_report` decides what
    # `doctor` says and so names the fault instead of defaulting past it.
    try:
        drafts = skip_drafts(load_config())
    except Exception:
        drafts = False
    found = []
    for line in out.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        pid, etime, argv = int(parts[0]), parts[1], parts[2].split()
        if pid == os.getpid():
            continue
        parsed = parse_watch_argv(argv)
        if not parsed:
            continue
        where = attribute_instance(parsed, sole)
        mine = where is not None and where == here
        row = {"pid": pid, "etime": etime, "age": age_words(etime), "key": parsed["key"],
               "as": parsed["as"], "instance": where, "mine": mine, "status": None, "stop": None,
               "script": parsed["script"], "version": script_version(parsed["script"])}
        if mine:
            row["status"] = (ledger_get(parsed["key"]) or {}).get("status")
            # `skip_drafts(cfg)`, not the parameter's default: `cmd_watch` passes the config
            # value, so reading it any other way here is the "second rule that could disagree
            # with the first" `prunable_cursors` promises not to be.
            row["stop"] = watch_stop_reason(
                parsed["key"], read_json(cursor_path(parsed["key"], parsed["as"]), {}), False,
                drafts)
        found.append(row)
    return sorted(found, key=lambda r: -(etime_secs(r["etime"]) or 0))


def prunable_cursors() -> tuple[list[tuple[Path, str, str]], list[Path]]:
    """Cursor files this instance no longer needs, and the ones it cannot account for.

    A cursor is prunable exactly when a watcher reading it would stop, which is `watch_stop_reason`
    again rather than a second rule that could disagree with the first.

    Filename is `<key>.json` or `<key>.<reader>.json`, and a ledger key may itself contain dots
    (`ledger_path` allows them), so the split is resolved against the ledger — longest key that
    the stem equals, or begins with followed by a dot — not by counting dots. A stem that matches
    no entry is returned separately and is not deleted by default: `ledger` has no `rm`, so an
    unmatchable cursor is a hand-edited runtime or a key from another era, and neither is
    something to clean up silently.
    """
    if not watch_dir().exists():
        return [], []
    # Same read and the same fallback as `live_watchers`, and for the stronger reason: this
    # function's answer is what `cmd_reap` DELETES on. A config it cannot read must not make it
    # prune more than `cmd_watch` would stop.
    try:
        drafts = skip_drafts(load_config())
    except Exception:
        drafts = False
    entries = ledger_all()
    prunable, unknown = [], []
    for path in sorted(watch_dir().glob("*.json")):
        stem = path.stem
        key = max((k for k in entries if stem == k or stem.startswith(k + ".")), key=len, default=None)
        if key is None:
            unknown.append(path)
            continue
        stop = watch_stop_reason(key, read_json(path, {}), False, drafts)
        if stop:
            # `stop[0] or ...`, because the status can now be absent. Every branch that could
            # stop a watcher before DEV-959 was keyed on the status itself, so `stop[0]` was
            # always a word; the review branch is keyed on the CURSOR, so an entry with no
            # `status` field reaches `cmd_reap`'s dry-run line and prints "(gh-x is None)".
            prunable.append((path, key, stop[0] or "no status"))
    return prunable, unknown


def still_watching(pid: int, key: str) -> bool:
    """Re-read this one pid immediately before signalling it.

    Between the `ps` that found a process and the `kill` that ends it, that process can exit and
    its pid be reissued. The window is short and the consequence is not: SIGTERM to a stranger.

    Agreement on the parsed argv and the key is enough, and a start-time comparison was dropped
    rather than left out: for this check to pass wrongly, the reissued pid would have to be
    *another* `dispatcher.py watch` process on the *same* ledger key — in which case it is an
    orphan on a dead key too, and terminating it is the correct outcome rather than an accident.
    """
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True,
                             errors="replace", timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    parsed = parse_watch_argv(out.stdout.strip().split())
    return bool(parsed and parsed["key"] == key)


def cmd_reap(args) -> None:
    watchers = live_watchers()
    dead = [w for w in watchers if w["mine"] and w["stop"]]
    live = [w for w in watchers if w["mine"] and not w["stop"]]
    foreign = [w for w in watchers if not w["mine"]]
    killed, missed = [], []
    for w in dead:
        if args.dry_run:
            print(f"  would kill  pid {w['pid']:<7} {w['key']:<22} {w['age']:>8}  {w['status']}")
            continue
        if not still_watching(w["pid"], w["key"]):
            missed.append(w)
            print(f"  vanished    pid {w['pid']:<7} {w['key']:<22} {w['age']:>8}  gone before the signal")
            continue
        try:
            os.kill(w["pid"], signal.SIGTERM)
        except (ProcessLookupError, PermissionError) as exc:
            missed.append(w)
            print(f"  failed      pid {w['pid']:<7} {w['key']:<22} {w['age']:>8}  {exc}")
            continue
        killed.append(w)
        print(f"  killed      pid {w['pid']:<7} {w['key']:<22} {w['age']:>8}  {w['stop'][1]}")
    for w in live:
        print(f"  left        pid {w['pid']:<7} {w['key']:<22} {w['age']:>8}  status "
              f"{w['status'] or '(no ledger entry)'} — still being worked")
    for w in foreign:
        where = w["instance"] or "unattributable"
        print(f"  not mine    pid {w['pid']:<7} {w['key']:<22} {w['age']:>8}  {where}")
    prunable, unknown = prunable_cursors()
    removed = 0
    for path, key, status in prunable:
        if args.dry_run:
            print(f"  would prune {path.name}  ({key} is {status})")
            continue
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            print(f"  cursor kept {path.name}: {exc}")
    if unknown:
        # Named, not counted: an unmatchable cursor is the fossil the ticket's 123 files are made
        # of, and a bare number is what let them accumulate unexamined for a fortnight.
        print(f"  {len(unknown)} cursor file(s) match no ledger entry, left in place: "
              f"{', '.join(p.name for p in unknown[:6])}{' …' if len(unknown) > 6 else ''}")
    verb = "would terminate" if args.dry_run else "terminated"
    cursors = f"{len(prunable)} cursor file(s) would be removed" if args.dry_run else f"{removed} cursor file(s) removed"
    print(f"reap: {verb} {len(dead)} orphan(s) of {len(watchers)} watcher process(es) on this "
          f"machine ({len(live)} live here, {len(foreign)} elsewhere) · {cursors}")
    if missed:
        print(f"  {len(missed)} could not be signalled — re-run to confirm")


def review_desk_dashboard(rd: dict) -> str:
    """Whether the dashboard answers at `url`. One GET, short timeout, never raises.

    `GET /api/v1/health` is the endpoint Review Desk's README uses for exactly this, and it is
    the ONLY HTTP call anywhere in this file to the dashboard. Everything else a session does
    goes through the command line, which is Review Desk's "one way in" — and the two endpoints
    that sign off are reachable over this same API, so a dispatcher that learned to speak it
    would be one edit away from signing off for the developer.
    """
    url = (rd.get("url") or "").rstrip("/")
    if not url:
        return "no url set, so no dashboard to check"
    try:
        with urllib.request.urlopen(f"{url}/api/v1/health", timeout=3) as response:
            body = json.load(response)
        return (f"dashboard answers at {url} (schema {body.get('schema_version', '?')}, "
                f"front end {'embedded' if body.get('front_end_embedded') else 'not built'})")
    except Exception as exc:
        # Not a failure: see the note in `review_desk_check`. The developer starts `serve`.
        return f"no dashboard at {url} ({type(exc).__name__}) — sign-off needs `review-desk serve`"


# Three states, because a check that did not run is neither a pass nor a failure. Collapsing
# "not run" into either one is the whole of what this marker exists to prevent: `SKILL.md`'s
# start-up step says "anything ✗: tell your principal and stop", so a skipped check printed as ✓
# would read as an answer nobody gave.
CHECK_MARK = {True: "✓", False: "✗", None: "–"}


def config_report(slug: str | None) -> tuple[Path | None, dict, tuple[str, str] | None]:
    """The instance, its config, and one line naming the fault when either could not be read.

    `doctor` reads the config through this and never through `load_config`, because `doctor` is
    the command you run when an instance is broken (DEV-979). A `config.json` that is missing,
    unreadable or unparseable is a FINDING carrying the path and the reason; before this it was a
    traceback out of the first line of the one command meant to diagnose it, while
    `reap --dry-run` on the same instance exited clean.

    This is deliberately NOT shared with the guards in `live_watchers` and `prunable_cursors`.
    Those exist so that a config `reap` cannot read makes it prune LESS, and their answer is
    `drafts = False`; this one exists to report, and its answer is a sentence. One helper serving
    both would tie a deleter's safe default to a diagnostician's output, and the next edit to
    either would have to be right for both.

    Returns the resolved instance, `None` when even that failed — a stronger fault than an
    unreadable config, because it leaves `runtime()` and the ledger unaddressable as well — the
    config, `{}` on any fault, and the fault as (short reason, full finding).

    Two strings and not one, because they are read in two places and a path belongs in only one
    of them. The full finding is printed once, at the top, and carries the path and the position.
    The short reason goes on each check the fault disables — eight when the config is the thing
    that cannot be read, twelve when the instance did not resolve — where the same absolute path
    repeated that many times is a wall an operator reads past to find the checks that did run.
    """
    try:
        root = resolve_instance(slug)
    except SystemExit as exc:
        # Reported as `resolve_instance` wrote it rather than summarised: it already names which
        # of the three ways it failed and, for a directory with no `config.json`, the `init` line
        # that fixes it. That is the message this audience wants.
        return None, {}, ("the instance did not resolve", str(exc))
    path = root / "config.json"
    try:
        text = path.read_text()
    except OSError as exc:
        # Permissions, a dangling symlink, a directory in its place. `strerror` and not `str(exc)`
        # so the line reads as a sentence, with a fallback for the errors that carry neither.
        return root, {}, ("config.json cannot be read", f"{path} cannot be read: {exc.strerror or exc}")
    except UnicodeDecodeError as exc:
        # Caught on its own, because it is neither of the two around it: `read_text` DECODES, and
        # a decode failure is a `ValueError`, so this is the one way the very defect DEV-979 is
        # about survived the first version of this guard — a traceback out of `cmd_doctor`'s
        # first statement, for a config.json hand-edited in an editor that wrote one latin-1
        # byte. Raised by the locale as well as by the file: `read_text()` is called with no
        # `encoding=` deliberately, because `load_config` decodes the same way and `doctor` has
        # to answer the question every other command will ask rather than a kinder one of its
        # own. A config.json with an accented character in it reads fine in the operator's shell
        # and, on a glibc host, not in a launchd or systemd job with no locale set. The codec
        # the exception names is what tells those two causes apart, so it is in the line.
        return root, {}, (f"config.json cannot be decoded as {exc.encoding}",
                          f"{path} cannot be decoded as {exc.encoding}: {exc.reason} at byte "
                          f"{exc.start} — either the file is not {exc.encoding}, or this "
                          f"process's locale says it should be and it is not")
    try:
        cfg = json.loads(text)
    except json.JSONDecodeError as exc:
        # The position, not only the message: `Expecting ',' delimiter` on its own sends an
        # operator hunting through a file they have just been told they cannot parse.
        return root, {}, ("config.json will not parse",
                          f"{path} will not parse: {exc.msg} (line {exc.lineno} column {exc.colno})")
    if not isinstance(cfg, dict):
        # A fault, and for the same reason as the two above rather than out of tidiness: every
        # check below is written against a mapping, so a list here would reach ten different
        # `.get` calls and report ten crosses for one typo, with no line saying which file.
        return root, {}, (f"config.json is a JSON {type(cfg).__name__}, not an object",
                          f"{path} holds a JSON {type(cfg).__name__}, not an object")
    return root, cfg, None


def cmd_doctor(args) -> None:
    global _instance
    root, cfg, fault = config_report(getattr(args, "instance", None) or args.root_instance)
    if root is not None:
        # Set here and not in `main`, which resolves for every other command before dispatching:
        # `doctor` is the one command that has to survive the resolution failing. Everything
        # downstream — `runtime()`, `ledger_dir()`, `watch_dir()` — reads this global.
        _instance = root
    why, finding = fault if fault else ("", "")
    checks: list[tuple[bool | None, str, str]] = []
    if fault:
        # First, ahead of every check it disables, because an operator reading a column of
        # crosses should not have to work out which one caused the rest.
        #
        # Named for what is at fault, which is not always the file: `instance` when the directory
        # would not resolve — what `main`'s old fallback called this row — and `config` when the
        # file is there and unusable. A row headed `config` for `several instances (a, b)` points
        # the operator at a file that is perfectly fine.
        checks.append((False, "instance" if root is None else "config", finding))

    def check(name, fn, needs: str | None = "config"):
        """Run one check, or say that it did not run, what it needed and what was wrong.

        `needs` is gated here rather than inside each check for a reason that is not style:
        `resolve_instance` raises `SystemExit`, which is a `BaseException` and so passes straight
        through the `except Exception` below. An instance-dependent check run against an instance
        that did not resolve would kill `doctor` exactly the way the unguarded `load_config` did.

        `instance` is the weaker requirement of the two, and the checks that carry it mean it:
        `watchers` and `cursors` read the runtime directory and already tolerate a config they
        cannot parse, so a config fault must not silence them.
        """
        if (needs == "config" and fault) or (needs == "instance" and root is None):
            checks.append((None, name, f"skipped — {why}"))
            return
        try:
            checks.append((True, name, fn() or "ok"))
        except Exception as exc:
            checks.append((False, name, str(exc)[:200]))

    # `needs` is passed where it is not the default, and the default is `config` because eight of
    # the sixteen checks read it. The three values are the difference between a check that was
    # skipped and one that silently passed, so a reader comparing this list against a run's
    # output can see which of the two a missing line was.
    check("linear auth", lambda: linear(cfg, "{ viewer { name email } }")["viewer"]["email"])

    def labels():
        unminted = sorted(k for k, v in cfg["linear"]["labels"].items() if not v.get("id"))
        if unminted:
            raise RuntimeError(f"no id in config.json for: {', '.join(unminted)} — re-run `init`")
        wanted = {v["id"] for v in cfg["linear"]["labels"].values()}
        group = cfg["linear"]["label_group_id"]
        got = linear(cfg, 'query($id: String!) { issueLabel(id: $id) { children { nodes { id } } } }', {"id": group})
        missing = wanted - {n["id"] for n in got["issueLabel"]["children"]["nodes"]}
        if missing:
            raise RuntimeError(f"labels missing from the Agent group: {missing}")
        return f"{len(wanted)} labels in group"

    check("linear labels", labels)
    check("gh auth", lambda: gh("api", "user")["login"], needs=None)
    check("allele state", lambda: f"{len(allele_state(cfg)[0])} sessions")
    check("locus", lambda: subprocess.run(["locus", "--version"], capture_output=True, text=True).stdout.strip(),
          needs=None)

    def runtime_writable():
        r = runtime()
        r.mkdir(parents=True, exist_ok=True)
        probe = r / ".probe"
        probe.write_text("x")
        probe.unlink()
        return str(r)

    def production_mcp():
        name = (cfg.get("tools") or {}).get("production_mcp")
        if not name:
            # Not an error — plenty of instances have no production reader. It is reported
            # because `stack.v2.md` §3a-ii prices "data" gates at seconds *on the assumption
            # that a decide child has one*, and `cmd_brief` only names it when it is set. A
            # coordinator budgeting against a reader its resolver was never given is how a
            # cheap gate becomes an unbounded one.
            return "none set — `decide` children get no production reader, and data gates are not cheap"
        return name

    # Watchers are reported by `doctor` and not only by `reap` because the nine orphans DEV-795
    # was filed about were invisible to every command in this file — the only way to see them was
    # `ps`, which means nobody saw them for six days. A check that FAILS on an orphan, rather than
    # printing a number, is what makes `doctor`'s exit code carry the information.
    rows: list[dict] = []

    def watchers():
        rows.extend(live_watchers())
        orphans = [w for w in rows if w["stop"]]
        unattributed = [w for w in rows if w["instance"] is None]
        if orphans:
            raise RuntimeError(f"{len(orphans)} orphaned watcher(s) on a finished key — `reap` "
                               f"terminates them: {', '.join(w['key'] for w in orphans)}")
        note = f"{len(rows)} live, {sum(1 for w in rows if w['mine'])} on this instance"
        if unattributed:
            note += f", {len(unattributed)} unattributable"
        # More than one plugin version running at once is normal after an upgrade and worth
        # saying out loud: an orphan keeps executing the install it was launched from, so a
        # version column is how you notice that the code you are reading is not the code running.
        versions = sorted({w["version"] for w in rows if w["version"]})
        if len(versions) > 1:
            note += f" · running {', '.join(versions)}"
        return note

    def cursors():
        # Reports, never fails. `SKILL.md`'s start-up step says "anything ✗: tell your principal and
        # stop", and there are 112 stale cursors on one live instance — so failing here would stop
        # the Dispatcher from starting until someone swept a directory of dead files. An orphaned
        # *process* is worth that hard stop because it is spending API budget; a leftover file is
        # costing nothing but disk and can wait for the next `reap`.
        prunable, unknown = prunable_cursors()
        total = len(list(watch_dir().glob("*.json"))) if watch_dir().exists() else 0
        note = f"{total} cursor file(s)"
        if prunable:
            note += f", {len(prunable)} for finished keys — `reap` removes them"
        if unknown:
            note += f", {len(unknown)} matching no ledger entry"
        return note

    def review_desk_check():
        """What state Review Desk is in, and whether that state is a failure.

        The mode decides which absences fail, and only the mode:

          off   never called. Reported so a reader is not left wondering why a configured
                dashboard is being ignored, and never a failure.
          auto  used when found, silent when not. Reported either way — `doctor` is the command
                whose job is to say what is there — and a failure only when something is BROKEN.
          on    the principal has said they expect it. An absent one fails here as well.

        **A dashboard that does not answer is reported and never fails.** `SKILL.md`'s start-up
        step stops the Dispatcher on any cross, and `review-desk serve` is the developer's to
        start — out of scope for this change, by the ticket's own words. A review can be
        prepared and recorded with nothing serving; only the two sign-offs need the dashboard,
        and failing here would stop the Dispatcher over a window the developer has not opened.
        """
        rd = review_desk_cfg(cfg)
        mode = rd.get("mode")
        said = [f"mode {mode}"]
        if mode not in REVIEW_DESK_MODES:
            # Read as `auto` everywhere else, which is the non-blocking direction. Named here,
            # because a typo that silently disables a configured integration is worth one cross.
            raise RuntimeError(f"review_desk.mode is {mode!r}, which is not one of "
                               f"{', '.join(REVIEW_DESK_MODES)} — it is being read as 'auto'")
        if rd.get("brief_gate") not in REVIEW_DESK_GATES:
            raise RuntimeError(f"review_desk.brief_gate is {rd.get('brief_gate')!r}, not one of "
                               f"{', '.join(REVIEW_DESK_GATES)}")
        if mode == "off":
            return "off — nothing is recorded in Review Desk and nothing is polled"
        # The same `work list` the poller runs, so "found" is established by the call rather than
        # by a flag. `--version` and `db path` are asked only for the report.
        state, _, detail = review_desk_work(rd)
        if state == "absent":
            if review_desk_loud_when_absent(rd):
                raise RuntimeError(f"mode is 'on' and {rd['command']} is not on PATH — reviews "
                                   f"still run the way they did before Review Desk existed, and "
                                   f"nothing is recorded.")
            return f"{mode} · {rd['command']} is not installed — reviews run as they do today"
        if state != "ok":
            raise RuntimeError(f"{rd['command']} is installed and {state}: {detail} — reviews "
                              f"still run the old way, and nothing is being recorded")
        ok, version, _ = review_desk_run(rd, "--version", json_out=False)
        said.append(version if ok == "ok" and version else "version unknown")
        ok, where, _ = review_desk_run(rd, "db", "path", "--json")
        said.append(f"db {(where or {}).get('path', '?')}" if ok == "ok" else "db path unknown")
        said.append(review_desk_dashboard(rd))
        return " · ".join(said)

    def review_check():
        """The review-mode settings. One cross for a value a worker would read as the wrong answer."""
        raw = (cfg.get("review") or {}).get("blind_options_pass")
        if raw is not None and not isinstance(raw, bool):
            raise RuntimeError(f"review.blind_options_pass is {raw!r}, not true or false — a "
                               f"worker is told it is on whenever the value is truthy, so a "
                               f"string like \"off\" switches nothing off")
        on = review_cfg(cfg)["blind_options_pass"]
        where = "config" if raw is not None else "default"
        return f"blind options pass {'on' if on else 'off'} ({where})"

    def groups_check():
        """Which allele group each mode is dispatched into, and a cross for one that cannot be.

        **It fails, where `intervals` only reports**, and the difference is what the value does
        when it is wrong. A rejected interval changes nothing — the default is already in force.
        A group past allele's 40 characters, or a number where a name belongs, silently moves
        every session of that mode back into the flat list this setting exists to get them out
        of, and the operator who typed it has no other way to find out.

        A mode mapped to `null` is not a fault and is named as `ungrouped`: it is the documented
        way to dispatch one mode into no group at all.
        """
        problems = group_problems(cfg)
        if problems:
            raise RuntimeError(" · ".join(problems))
        raw = (cfg.get("allele") or {}).get("groups") or {}
        # Per mode, and each one says whether the answer came from the config or from this file,
        # which is `review mode`'s idiom and is the question an operator asks of a group they did
        # not expect to see. `ungrouped` is spelled out rather than left blank: a mode with no
        # group and a mode whose line is missing are different facts.
        return " · ".join(
            f"{mode} → {group_for(cfg, mode) or 'ungrouped'}"
            f"{' (config)' if mode in raw else ' (default)'}"
            for mode in sorted(groups_cfg(cfg)))

    def self_reviews_check():
        """The repositories whose own pull requests are reviewed, each one asked of GitHub.

        Asked, because a search over a repository that does not exist answers zero and not an
        error, so a typo would otherwise look like a repository with nothing ready.
        """
        login, repos, problems = self_review_settings(cfg)
        for repo in repos:
            try:
                gh("api", f"repos/{repo}")
            except Exception as exc:
                problems.append(f"{repo} cannot be read: {str(exc)[:80]}")
        if problems:
            raise RuntimeError(" · ".join(problems))
        return f"{', '.join(repos)} — ready pull requests by {login}"

    def intervals_check():
        """The two intervals DEV-931 adds, and a line when one of them is being ignored.

        **This check reports and never fails, and the distinction is the whole of it.**
        `positive_secs` reads anything but a positive whole number as "not set", because a value
        that threw inside the poller's loop or a watcher's would respawn and run with no sleep
        at all. That is right for the loop and leaves the operator uninformed: they edited a
        setting and nothing happened. So this says so — and stops there, because `SKILL.md`'s
        start-up step stops the Dispatcher on any cross, and a typo in a cosmetic interval whose
        default is already in force is not worth a dispatcher that will not start. Nothing is
        misbehaving; a number is being ignored.

        `review_desk.mode`'s cross one section up is the contrast rather than the precedent: a
        truthy string there CHANGES what a worker is told to do. A rejected interval changes
        nothing, which is exactly why it must not block.
        """
        # `isinstance`, not `or {}`. The latter covers absent, null, `{}`, `[]` and `0` and
        # leaves a TRUTHY non-dict — `"limits": 5` — reaching `.get` and raising, which `check`
        # would turn into the very cross this function exists not to be. Such a config breaks
        # `cmd_poll` and `cmd_status` as well, so a cross would be defensible; it would just be
        # charged to the wrong check, and this one promises in its first line not to raise.
        limits = cfg.get("limits") if isinstance(cfg.get("limits"), dict) else {}
        said = []
        for key, default in (("draft_watch_interval_secs", DRAFT_WATCH_INTERVAL_SECS),
                             ("harvest_interval_secs", HARVEST_INTERVAL_SECS)):
            raw = limits.get(key)
            if raw is None:
                said.append(f"{key} {default}s (default)")
            elif usable_secs(raw):
                said.append(f"{key} {raw}s (config)")
            else:
                said.append(f"{key} is {raw!r}, which is not a positive whole number of "
                            f"seconds — IGNORED, and {default}s used")
        # `int()` in a try, because that is what `watch_interval` and `full_pass_due` do with
        # this key and this line has to describe them rather than itself. Gated on
        # `usable_secs` instead, a quoted `"10"` printed no cap line while the watcher was
        # sleeping 10s and the operator was told their 20s was in force. `watch_interval_secs`
        # predates DEV-931 and is read with `int()` everywhere, so it is NOT narrowed to match
        # `usable_secs` — that would change what an existing instance's config means.
        try:
            watch = int(limits.get("watch_interval_secs"))
        except (TypeError, ValueError):
            watch = None
        quick = positive_secs(limits.get("draft_watch_interval_secs"), DRAFT_WATCH_INTERVAL_SECS)
        if watch is not None and quick > watch:
            # `watch_interval` takes the smaller of the two, so the behaviour is defined and
            # this is not a fault either. Said because a draft interval nobody will ever sleep
            # is a setting whose owner believes it is doing something.
            said.append(f"the draft interval is capped at watch_interval_secs {watch}s")
        return " · ".join(said)

    check("watchers", watchers, needs="instance")
    check("watch cursors", cursors, needs="instance")
    # Order matters only for the reader: `skills/dispatcher/SKILL.md` names these as the third
    # and the fourth check, so swapping them makes its prose wrong rather than its logic.
    check("review desk", review_desk_check)
    check("review mode", review_check)
    check("allele groups", groups_check)
    # No line at all where the setting is not used.
    github = cfg.get("github") if isinstance(cfg, dict) else None
    if isinstance(github, dict) and github.get("self_review_repos"):
        check("self-reviews", self_reviews_check)
    check("intervals", intervals_check)
    check("production mcp", production_mcp)
    check("runtime writable", runtime_writable, needs="instance")
    check("code root", lambda: str(CODE_DIR), needs=None)
    check("instance root", lambda: str(instance()), needs="instance")
    check("worker briefs", lambda: f"{len(list((CODE_DIR / 'workers').glob('*.md')))} briefs in {CODE_DIR / 'workers'}",
          needs=None)
    for ok, name, detail in checks:
        print(f"{CHECK_MARK[ok]} {name}: {detail}")
    if rows:
        print(f"\n{'PID':<8} {'KEY':<22} {'AGE':>8} {'VER':<7} {'LEDGER':<12} WATCHER")
        for w in rows:
            if not w["mine"]:
                note = f"another instance ({w['instance']})" if w["instance"] else "instance unknown — not reapable"
            else:
                note = f"ORPHAN — {w['stop'][1]}" if w["stop"] else "working"
            reader = f" --as {w['as']}" if w["as"] else ""
            print(f"{w['pid']:<8} {w['key'] + reader:<22} {w['age']:>8} {w['version'] or '?':<7} "
                  f"{(w['status'] or '?') if w['mine'] else '?':<12} {note}")
    # `is not False`, so a check that did not run does not fail the run by itself. It cannot be
    # the only reason a run fails anyway — a skip exists only when the fault above it is already a
    # cross — and writing it this way keeps the two states apart instead of collapsing "not run"
    # into "failed". 1 and never 2: loud, never blocking, and nothing in a hook path may block.
    sys.exit(0 if all(ok is not False for ok, *_ in checks) else 1)


# --------------------------------------------------------------------------- init

TEAM_Q = 'query($key: String!) { teams(filter: { key: { eq: $key } }) { nodes { id key name } } }'

# `first` on both levels is deliberate and tuned: the outer default of 50 multiplied by a
# 100-child inner page puts this over Linear's query-complexity ceiling (measured: 11,635
# against a limit of 10,000, HTTP 400). Ten candidate groups is far more than a workspace
# has by one name, and `hasNextPage` guards the child page rather than a bigger number.
GROUPS_Q = """
query($name: String!) {
  issueLabels(first: 10, filter: { name: { eq: $name } }) {
    nodes {
      id name isGroup parent { id } team { id key }
      children(first: 50) { nodes { id name } pageInfo { hasNextPage } }
    }
  }
}"""

LABEL_COLOURS = {
    "todo": "#5e6ad2", "investigate": "#5e6ad2", "decompose": "#5e6ad2", "decide": "#5e6ad2",
    "implementing": "#f2c94c", "investigating": "#f2c94c", "decomposing": "#f2c94c",
    "needs-input": "#f2994a", "blocked": "#bb87fc", "done": "#4cb782", "failed": "#eb5757",
}


def create_label(cfg: dict, fields: dict) -> dict:
    """Create one label, and refuse to carry on if the mutation did not produce one.

    `issueLabelCreate` can return `success: false` with a null `issueLabel`. Indexing straight
    into it turns that into a TypeError three lines later, which reads as a bug in this script
    rather than as a refused write.
    """
    result = linear(cfg, """
        mutation($input: IssueLabelCreateInput!) {
          issueLabelCreate(input: $input) { success issueLabel { id name } } }""",
        {"input": fields})["issueLabelCreate"]
    label = result.get("issueLabel")
    if not result.get("success") or not label or not label.get("id"):
        raise SystemExit(f"Linear refused to create the label {fields.get('name')!r}; "
                         f"nothing further was written. Re-run once the cause is fixed — "
                         f"labels are matched by name, so anything already created is reused.")
    return label


def fill_absent(where: str, existing: dict, template: dict) -> list[str]:
    """Add template keys the config has never heard of. Never touch one it already has.

    `init` rebuilds its config from the *existing* file on a re-run, which is what keeps label
    ids stable — and it meant a config written before a mode existed could never learn about
    it. A workspace would stay on nine labels forever while the template shipped eleven, and
    the failure surfaced as `unknown label state 'blocked'` a long way from here.

    Deliberately shallow, and deliberately only over the three maps `dispatcher.py` reads by
    key. A recursive merge across the whole config would fill `allele.repo_project_map` with
    the template's `"OWNER/REPO": "your-project"` placeholder — adding junk to a live config in
    the name of reconciling it. "Fill absent keys" is only safe where every key is vocabulary.
    """
    added = [k for k in template if k not in existing]
    for k in added:
        existing[k] = template[k]
    # Qualified, because one mode lands in four maps under the same name: an unqualified
    # summary reads "decide, blocked, decide, decide, decide" and tells the operator nothing
    # about which of the four sites was short.
    return [f"{where}.{k}" for k in added]


def cmd_init(args) -> None:
    """Create the Agent label group and its labels, and write config.json.

    Every other config value is a string somebody can type. The label ids are not: they are
    minted by the workspace, and without them nothing in this program can claim a ticket.
    That is the whole reason this subcommand exists.

    Safe to re-run **against the same team**, including after a partial failure. Labels are
    matched by name against the workspace rather than against config.json, so a run that created
    the group and four children before dying leaves those four discoverable: the next run reuses
    them and creates the rest. Linear is the source of truth for ids, which is what makes the
    interrupted case benign — config.json is only written once every id is in hand.

    The promise stops at the team boundary, because the team filter that makes group lookup
    unambiguous also means a different --team-key finds nothing to reuse. That case is refused
    rather than trusted to the reader.

    Two re-runs this cannot make safe, both of which create workspace state while reporting it:
    renaming a label in config.json (the new name is created; the old one stays on live tickets),
    and an `Agent` group made by hand as a workspace-level label rather than a team one (its team
    is null, the filter rejects it, and a duplicate is created alongside it).
    """
    dest = DISPATCHER_HOME / args.instance
    config_path = dest / "config.json"
    existing = read_json(config_path, None)
    template = json.loads((CODE_DIR / "config.example.json").read_text())
    template.pop("_comment", None)
    if existing:
        cfg = existing
        print(f"reconciling the config already at {config_path}")
    else:
        cfg = template

    if args.api_key_env:
        cfg["linear"]["api_key_env"] = args.api_key_env
    if args.workspace:
        cfg["linear"]["mcp_workspace"] = args.workspace
    if args.team_key and args.team_key != (existing or {}).get("linear", {}).get("team_key") \
            and (existing or {}).get("linear", {}).get("label_group_id") and not args.force:
        raise SystemExit(
            f"{config_path} is already bound to team "
            f"{existing['linear'].get('team_key')!r} with "
            f"{len(existing['linear'].get('labels') or {})} label ids from it.\n"
            f"Re-running with --team-key {args.team_key!r} would create a second label group and "
            f"overwrite every id in place. Tickets already carrying the old team's Agent labels "
            f"would drop out of the trigger query, and this tool could no longer see or clear "
            f"those labels.\n"
            f"Use a separate --instance for a second team, or --force if that really is what you want."
        )
    if args.team_key:
        cfg["linear"]["team_key"] = args.team_key
    if args.github_login:
        cfg["github"]["login"] = args.github_login
    if args.project:
        cfg["allele"]["default_project"] = args.project

    team_key = (cfg["linear"].get("team_key") or "").strip() or None
    cfg["linear"]["team_key"] = team_key
    if not team_key:
        raise SystemExit("--team-key is required: a workspace can hold several label groups "
                         "named the same thing on different teams, so the name alone is ambiguous")

    teams = linear(cfg, TEAM_Q, {"key": team_key})["teams"]["nodes"]
    if not teams:
        raise SystemExit(f"no team with key {team_key!r} in this workspace")
    team = teams[0]
    print(f"team {team['key']} — {team['name']}")

    # Find the group on THIS team. Matching on name alone is what makes a second, unrelated
    # "Agent" group on someone else's team look like yours.
    groups = [g for g in linear(cfg, GROUPS_Q, {"name": args.label_group})["issueLabels"]["nodes"]
              if g["isGroup"] and not g.get("parent") and (g.get("team") or {}).get("id") == team["id"]]
    created, reused = [], []

    if groups:
        group = groups[0]
        reused.append(args.label_group)
    elif args.dry_run:
        group = {"id": "<new-group-id>", "children": {"nodes": []}}
        created.append(args.label_group)
    else:
        group = create_label(cfg, {"name": args.label_group, "isGroup": True, "teamId": team["id"],
                                   "description": "Agent dispatch states. Managed by the Dispatcher."})
        group["children"] = {"nodes": []}
        created.append(args.label_group)

    cfg["linear"]["label_group_id"] = group["id"]
    children = group.get("children") or {"nodes": []}
    if (children.get("pageInfo") or {}).get("hasNextPage"):
        raise SystemExit(f"the {args.label_group!r} group has more than 100 children; this would "
                         f"re-create labels it simply could not see. Paginate before re-running.")
    by_name = {c["name"]: c["id"] for c in children.get("nodes", [])}

    # Teach an older config the vocabulary this version ships, after every refusal above has
    # had its chance — a run that is about to be rejected should not announce what it would
    # have learned. Ids stay null here; the loop below either finds the label in the workspace
    # or creates it, exactly as on a fresh install.
    # Four sites, not three. `SKILL.md` dispatches with `orchestration: allele.orchestration
    # [<mode>]`, so a mode present in `modes` and `traits` but absent from `orchestration` has
    # no value to pass at the one step that creates the session.
    learned = (fill_absent("labels", cfg["linear"]["labels"], template["linear"]["labels"])
               + fill_absent("modes", cfg["linear"]["modes"], template["linear"]["modes"])
               + fill_absent("traits", cfg.setdefault("traits", {}), template["traits"])
               + fill_absent("orchestration", cfg.setdefault("allele", {}).setdefault("orchestration", {}),
                             template["allele"]["orchestration"])
               # Five sites now. `review_desk` qualifies for `fill_absent`'s stated rule — every
               # key in it is vocabulary with a real default, not a placeholder somebody must
               # edit — so a re-run teaches an older config the block without putting junk in it.
               # It is a convenience rather than a migration: `review_desk_cfg` defaults the same
               # four keys in code, so an instance that never re-runs `init` behaves as `auto`.
               + fill_absent("review_desk", cfg.setdefault("review_desk", {}),
                             template["review_desk"])
               # Six. `review` qualifies on the same rule: one boolean with a real default and
               # nothing for anybody to edit. `review_cfg` defaults it in code as well, so this is
               # how an older instance comes to SHOW the setting it was already getting.
               + fill_absent("review", cfg.setdefault("review", {}), template["review"])
               # Seven, and this one needs its rule checked rather than assumed, because `limits`
               # is the block whose values an instance is most likely to have TUNED —
               # one live instance runs `watch_interval_secs` 300 against the template's 90. It
               # qualifies anyway: `fill_absent` adds only keys the config has never heard of and
               # never touches one it has, so a tuned value is not at risk, and every key here is
               # a number with a real default rather than a placeholder somebody must edit. What
               # it buys is that `draft_watch_interval_secs` and `harvest_interval_secs` become
               # VISIBLE on an instance that predates them, instead of being defaults in code
               # that nobody can find to change.
               + fill_absent("limits", cfg.setdefault("limits", {}), template["limits"])
               # Eight, and the same rule again: five mode names with a real default each and
               # nothing for anybody to edit. `group_for` defaults them in code, so this is how
               # an instance that predates `allele.groups` comes to SHOW the groups it is
               # already dispatching into — and `null` against a mode is how an operator turns
               # one off, which they cannot do to a setting they cannot see.
               + fill_absent("groups", cfg.setdefault("allele", {}).setdefault("groups", {}),
                             template["allele"]["groups"]))
    if learned:
        print(f"new in this version: {', '.join(learned)}")

    for key, spec in cfg["linear"]["labels"].items():
        name = spec["name"]
        if name in by_name:
            spec["id"] = by_name[name]
            reused.append(name)
            continue
        if args.dry_run:
            spec["id"] = f"<new-{key}-id>"
            created.append(name)
            continue
        label = create_label(cfg, {"name": name, "parentId": group["id"], "teamId": team["id"],
                                   "color": LABEL_COLOURS.get(key, "#95a2b3")})
        spec["id"] = label["id"]
        created.append(name)

    missing = [k for k, v in cfg["linear"]["labels"].items() if not v.get("id")]
    if missing:
        raise SystemExit(f"labels left without an id: {missing}")

    if args.dry_run:
        print(f"\n--dry-run: nothing was created and nothing was written to {config_path}")
    else:
        write_json(config_path, cfg)
        (dest / "runtime" / "ledger").mkdir(parents=True, exist_ok=True)
        (dest / "runtime" / "watch").mkdir(parents=True, exist_ok=True)
        print(f"\nwrote {config_path}")
    print(f"created {len(created)}: {', '.join(created) or '-'}")
    print(f"reused  {len(reused)}: {', '.join(reused) or '-'}")
    print(f"config keys filled {len(learned)}: {', '.join(learned) or '-'}")
    if not created and not learned and not args.dry_run:
        # Counted separately on purpose. This line used to read `if not created`, which counts
        # *workspace* creations only — so a run that rewrote config.json and re-armed a mode
        # announced itself as a no-op.
        print("nothing changed in the workspace or the config — this run was a no-op, as a "
              "re-run should be")
    print(f"\nnext: review {config_path}, then `python3 {Path(__file__).name} "
          f"--instance {args.instance} doctor`")


# --------------------------------------------------------------------------- main

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    # Declared on the root AND on every subcommand: `--instance X poll` and `poll --instance X`
    # both being natural, one of them silently failing is a trap rather than a convention.
    instance_help = ("instance slug under ~/.locus/data/dispatcher, or an explicit path "
                     "(default: $DISPATCHER_INSTANCE, or the only one installed)")
    parser.add_argument("--instance", dest="root_instance", help=instance_help)
    sub = argparse.ArgumentParser(add_help=False)
    sub.add_argument("--instance", help=instance_help)
    common = sub
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create the Agent label group and write config.json")
    p.add_argument("--instance", required=True, help="slug for this dispatcher instance, e.g. the repo name")
    p.add_argument("--team-key", dest="team_key", help="Linear team key the labels belong to, e.g. ENG")
    p.add_argument("--label-group", dest="label_group", default="Agent", help="name of the parent label (default: Agent)")
    p.add_argument("--api-key-env", dest="api_key_env", help="env var holding the Linear API key")
    p.add_argument("--workspace", help="Linear MCP workspace name")
    p.add_argument("--github-login", dest="github_login", help="your GitHub login, for review requests")
    p.add_argument("--project", help="default allele project for dispatched workers")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="print what would be created; write nothing")
    p.add_argument("--force", action="store_true", help="allow a re-run that rebinds an existing config to another team")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("poll", parents=[common])
    p.add_argument("--once", action="store_true")
    # The backlog announcement is a property of the PROCESS by default (DEV-794), which is right
    # for the sanctioned long-lived host and for a per-tick host's first run alike. These let a
    # caller say so explicitly instead of relying on the host's shape, which is the difference
    # between a policy and an emergent consequence — raised in review on #63. The default is
    # unchanged, so neither flag is required.
    p.add_argument("--backlog", dest="backlog", action="store_true", default=None,
                   help="announce a start-up backlog on this run's first tick (the default)")
    p.add_argument("--no-backlog", dest="backlog", action="store_false",
                   help="suppress it: for a host that drives `poll --once` on a cadence and has "
                        "already asked its principal about the backlog once")
    p.set_defaults(fn=cmd_poll)

    p = sub.add_parser("watch", parents=[common])
    p.add_argument("key")
    p.add_argument("--pr", help="OWNER/REPO#N — otherwise discovered from the ticket's attachments")
    p.add_argument("--as", dest="as_", help="reader name; gives this watcher its own comment cursor")
    p.add_argument("--once", action="store_true")
    p.add_argument("--max-ticks", dest="max_ticks", type=int,
                   help="stop after this many ticks, whatever the ledger says")
    p.add_argument("--max-hours", dest="max_hours", type=float,
                   help=f"stop after this many hours (default: limits.watch_max_hours, "
                        f"else {WATCH_MAX_HOURS:g})")
    p.add_argument("--exit-on-done", dest="exit_on_done", action="store_true",
                   help="also stop the moment the ledger says 'done', without waiting for the PR "
                        "to close — see watch_stop_reason for why this is not the default")
    p.set_defaults(fn=cmd_watch)

    p = sub.add_parser("reap", parents=[common],
                       help="terminate this instance's orphaned watchers and remove cursors for finished keys")
    p.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="report what would be terminated and removed; signal nothing, delete nothing")
    p.set_defaults(fn=cmd_reap)

    p = sub.add_parser("ledger", parents=[common])
    p.add_argument("action", choices=["list", "get", "put", "children"])
    p.add_argument("key", nargs="?")
    p.add_argument("fields", nargs="*", help="k=v (v parsed as JSON when it can be)")
    p.add_argument("--all", action="store_true")
    p.add_argument("--note")
    p.add_argument("--by")
    p.add_argument("--not-ready", dest="not_ready", choices=NOT_READY,
                   help="with status=done: the pass ends without reporting work ready, and why")
    p.set_defaults(fn=cmd_ledger)

    p = sub.add_parser("label", parents=[common])
    p.add_argument("issue")
    p.add_argument("label")
    p.add_argument("--state", help="also move the ticket to this workflow state")
    p.add_argument("--by")
    p.set_defaults(fn=cmd_label)

    p = sub.add_parser("comment", parents=[common])
    p.add_argument("issue")
    p.add_argument("--key")
    p.add_argument("--mode")
    p.add_argument("--reply-to", dest="reply_to")
    p.set_defaults(fn=cmd_comment)

    p = sub.add_parser("brief", parents=[common])
    p.add_argument("key")
    p.set_defaults(fn=cmd_brief)

    p = sub.add_parser("take", parents=[common],
                       help="may a session be started for this claimed review? takes it first")
    p.add_argument("key")
    p.add_argument("--instead-of", dest="instead_of", metavar="SESSION",
                   help="the user said yes to the question of the verdict `ask`: its `ask_about`, "
                        "whole, also when it names several with commas between them")
    p.add_argument("--not-taken", dest="not_taken", action="store_true",
                   help="for `nits_to_ticket`: do not take the review, only look for other sessions")
    p.set_defaults(fn=cmd_take)

    p = sub.add_parser("release", parents=[common],
                       help="the session could not be created: let another dispatcher have it")
    p.add_argument("key")
    p.set_defaults(fn=cmd_release)

    p = sub.add_parser("review-posted", parents=[common],
                       help="has the principal's approved review already been posted? read-only")
    p.add_argument("key", help="the ledger key, which carries the repo and the pull request")
    p.add_argument("--approved-at", dest="approved_at", required=True,
                   help="the approval time, in integer seconds since the epoch, as "
                        "`review-desk draft show --json` reports it")
    p.add_argument("--body-file", dest="body_file", required=True,
                   help="the approved body, or - for standard input")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_review_posted)

    p = sub.add_parser("land", add_help=False,
                       help="do the open pull requests work together? plan | check | where")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_land)

    p = sub.add_parser("ci-green", parents=[common],
                       help="did the checks named in ci.required_checks run and pass? read-only")
    p.add_argument("pr", help="OWNER/REPO#N")
    p.set_defaults(fn=cmd_ci_green)

    p = sub.add_parser("status", parents=[common])
    p.add_argument("--all", action="store_true")
    p.set_defaults(fn=cmd_status)

    sub.add_parser("doctor", parents=[common]).set_defaults(fn=cmd_doctor)

    args = parser.parse_args()
    if args.cmd == "ledger" and args.action in ("get", "put", "children") and not args.key:
        parser.error("ledger get/put/children need a KEY")
    # `doctor` resolves its own instance, through `config_report`, and reports what went wrong as
    # its first finding: it is the command you run to find out why an instance will not resolve,
    # so exiting here would make it useless in exactly that case. It used to be handled with a
    # `try` around this line that printed two checks and stopped; `doctor` now carries on with
    # every check that needs neither the instance nor the config (DEV-979).
    # `land` finds its own too: it must work for a repository no instance serves.
    if args.cmd not in ("init", "doctor", "land"):
        global _instance
        _instance = resolve_instance(getattr(args, "instance", None) or args.root_instance)
    args.fn(args)


if __name__ == "__main__":
    main()
