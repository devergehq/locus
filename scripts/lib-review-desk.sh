# What the six test-dispatcher-review-desk*.sh files share: the stand-ins, the throwaway
# instance, the helpers and `ok`. Read in with `.`, never run, and named so that CI's
# `scripts/test-*.sh` does not pick it up.
#
# They were one file until CI took 198 seconds to run it on one core. Each part now runs beside
# the others and can be run alone. A helper that two parts need belongs here.
#
# They are the unit tests for the Review Desk half of skills/dispatcher/dispatcher.py (DEV-865).
#
# Three things are stood in for, and nothing else is:
#
#   review-desk  a shell script on PATH that answers from a recorded document and a mode file.
#                Since DEV-945 one of its commands is a small STORE rather than a recorded
#                answer -- `review open`, whose whole behaviour is what a second call does --
#                and the run in test-dispatcher-review-desk-controls.sh drives the real binary instead.
#                The real binary is Rust and needs a database; a recorded answer is what lets
#                the four kinds, an empty list, exit 1 and exit 2 all be driven from one place.
#                Every call it receives is appended to $work/rd.calls, so "the poller asked per
#                repository" is an assertion about argv rather than about an outcome.
#   gh           a shell script on PATH. The REAL `gh()` wrapper runs, so its JSON parsing and
#                its non-zero handling are under test; only the network is replaced.
#   linear()     mocked in the Python driver, because it goes out over urllib and no PATH fake
#                can reach it. It is the one thing a test here must not let through.
#
# Everything else is the real code path: the real argparse, the real `review_desk_run`, the real
# `allele_state` over a file this script writes, and the real cursor files.
#
# Nothing here touches ~/.locus/data/dispatcher or ~/.review-desk. Every instance is a throwaway
# under mktemp, which is not tidiness: a live dispatcher is polling one of those directories and
# a live Review Desk holds the other, and a test that wrote to either would be an outage.
#
# No test makes a network call, needs a credential, or needs a built binary, so this runs in CI
# beside the other harnesses.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
disp="$root/skills/dispatcher/dispatcher.py"

# A full template: plain `mktemp -d` ignores TMPDIR on macOS.
tmp=${TMPDIR:-/tmp}
work=$(mktemp -d "${tmp%/}/locus.XXXXXX")
inst="$work/inst"
finished=
trap 'code=$?; rm -rf "$work"; if [ -z "$finished" ]; then echo "  FAIL  ended before finish"; exit 1; fi; exit "$code"' EXIT
mkdir -p "$work/bin"
PATH="$work/bin:$PATH"
export PATH
export RDWORK="$work"
# A temporary database, before anything in this file can run a review-desk command. The
# stand-in ignores it and the real binary in test-dispatcher-review-desk-controls.sh needs it, and between
# those two there is one case this line exists for: a real `review-desk` that reaches PATH by
# some route $MINPATH did not anticipate would otherwise open the live store under
# `~/.review-desk` -- and since DEV-945 the poller WRITES to it, which is how review 13 got
# into the maintainer's real database in the first place.
export REVIEW_DESK_DB="$work/test.db"
# Two PATHs, because "no review-desk on PATH" has to mean no review-desk on ANY entry. The
# developer who runs this harness is the one most likely to have the real binary installed —
# `~/.local/bin/review-desk` — and `hide` used to remove only the stand-in, so every absent-command
# assertion fell through to the real one. That failed seven assertions on their machine while
# passing in CI, and worse: the fall-through calls `work list`, which opens the live store under
# `~/.review-desk`. $MINPATH keeps the fakes and drops everything else.
FULLPATH="$PATH"
MINPATH="$work/bin:/usr/bin:/bin:/usr/sbin:/sbin:$(dirname "$(command -v python3)")"

pass=0
fail=0
ok () {
  if [ "$2" = "$3" ]; then
    pass=$((pass + 1)); printf '  ok    %-60s %s\n' "$1" "$2"
  else
    fail=$((fail + 1)); printf '  FAIL  %-60s expected %s, got %s\n' "$1" "$3" "$2"
  fi
}

# ---- the stand-in review-desk ---------------------------------------------------------------
# $RDWORK/rd.mode decides how `work list` answers. The exit codes are Review Desk's own, read off
# its README's table and confirmed against the real 0.1.0 binary: 0 including an empty list, 1
# understood-and-refused, 2 could-not-run.

cat > "$work/bin/review-desk" <<'STANDIN'
#!/bin/sh
printf '%s\n' "$*" >> "$RDWORK/rd.calls"
mode=$(cat "$RDWORK/rd.mode" 2>/dev/null || echo ok)
case "$1" in
  --version) echo "review-desk 9.9.9"; exit 0 ;;
esac
if [ "$1" = "db" ] && [ "$2" = "path" ]; then
  echo "{\"path\":\"$RDWORK/fake.db\"}"; exit 0
fi
case "$mode" in
  broken)
    echo '{"error":{"code":"cannot_open_database","message":"scripted broken","kind":"broken"}}'
    exit 2 ;;
  refused)
    echo '{"error":{"code":"not_found","message":"no review with id 7","kind":"refused"}}'
    exit 1 ;;
  notjson)
    # An older build whose `work list` prints a line for a person and no JSON at all.
    echo 'review-desk: nothing is waiting'; exit 0 ;;
  nowork)
    # The shape an even older build answers with: valid JSON, no `work` array.
    echo '{"reviews":[]}'; exit 0 ;;
  unexecutable) exit 126 ;;
esac
# mode ok. `brief` and `finding` are not answered from a recorded document, because what is
# under test for those is the SHAPE of what a review worker is told to write rather than what
# the dispatcher does with an answer. $RDWORK/rd_brief.py stands in for the store's own
# validation instead.
case "$1" in
  brief|finding) exec python3 "$RDWORK/rd_brief.py" "$@" ;;
  # `review` keeps the nit ticket's state, because what is under test is a LOOP: the developer's
  # request is on the work list, the session reports what it filed, and the request leaves the
  # list. A recorded document cannot answer the second half of that.
  review) exec python3 "$RDWORK/rd_review.py" "$@" ;;
  # `message list` answers from its own file, so a test can hand the watcher the developer's
  # questions while `work list` answers as it always does. Unwritten, it is the answer an
  # older Review Desk gives: a usage error, exit 1. `message read` is recorded in rd.calls.
  message)
    case "$2" in
      list) if [ -f "$RDWORK/rd.messages" ]; then cat "$RDWORK/rd.messages"; exit 0; fi
            echo "error: unrecognized subcommand 'message'" >&2; exit 1 ;;
      read) echo '{"message":{}}'; exit 0 ;;
      # DEV-1368. Help is text on standard output and exit 0, as clap prints it. A build from
      # DEV-1332 on lists `--answer`; $RDWORK/rd.noanswer is one from before, `--body` alone.
      reply) if [ -f "$RDWORK/rd.replyhelp.broken" ]; then
               echo "review-desk: scripted help failure" >&2; exit 2
             elif [ -f "$RDWORK/rd.noanswer" ]; then
               echo "Usage: review-desk message reply --review <ID> --step <STEP> --body <TEXT>"
             else
               echo "Usage: review-desk message reply --review <ID> --step <STEP> <--body <TEXT>|--answer <PATH>>"
             fi; exit 0 ;;
    esac ;;
  # `harvest` and `draft show` answer from their own files, and from their own mode files, so a
  # harvest can fail while `work list` answers. A WHOLE install that is broken or absent is
  # $RDWORK/rd.mode above, and still governs both of these.
  harvest)
    case "$(cat "$RDWORK/rd.harvest.mode" 2>/dev/null || echo ok)" in
      broken) echo '{"error":{"code":"gh_unreachable","message":"scripted harvest failure"}}'
              exit 2 ;;
      refused) echo '{"error":{"code":"not_found","message":"no such repository"}}'; exit 1 ;;
      slow) sleep 3; echo '{"harvest":{"reviews":[]}}'; exit 0 ;;
    esac
    cat "$RDWORK/rd.harvest" 2>/dev/null || echo '{"harvest":{"reviews":[]}}'
    exit 0 ;;
  draft)
    case "$(cat "$RDWORK/rd.draft.mode" 2>/dev/null || echo ok)" in
      broken) echo '{"error":{"code":"cannot_open_database","message":"scripted"}}'; exit 2 ;;
      # The ordinary answer for most of a review's life: `draft show` before `draft put`.
      nodraft) echo '{"error":{"code":"not_found","message":"no draft for review 7"}}'; exit 1 ;;
    esac
    printf '{"draft":{"review_id":7,"status":"%s","event":"APPROVE","approved_at":1791520400,' \
      "$(cat "$RDWORK/rd.draft.status" 2>/dev/null || echo drafting)"
    printf '"body":"the approved body","lint":{}}}\n'
    exit 0 ;;
esac
# mode ok: answer from a per-repository document if one exists, else the shared one.
doc="$RDWORK/rd.work"
for a in "$@"; do
  case "$prev" in --repo) slug=$(echo "$a" | tr '/' '-'); [ -f "$RDWORK/rd.work.$slug" ] && doc="$RDWORK/rd.work.$slug" ;; esac
  prev=$a
done
cat "$doc" 2>/dev/null || echo '{"work":[]}'
STANDIN
# `prev` is referenced before it is set on the first pass of that loop, and `set -u` is not in
# force inside the stand-in. Seed it anyway rather than relying on that.
sed -i.bak '1a\
prev=""
' "$work/bin/review-desk" && rm -f "$work/bin/review-desk.bak"
chmod +x "$work/bin/review-desk"
"$work/bin/review-desk" >/dev/null 2>&1 </dev/null || :   # a first start can be very slow (DEV-2052)

# ---- the stand-in's brief and finding ------------------------------------------------------
# The other commands answer from a recorded document. These two validate instead, because the
# behaviour under test is whether the document `workers/review.md` tells a worker to write is
# one Review Desk accepts. `finding add` validates nothing -- it allocates a sequence number,
# which is all the brief needs of it: a disagreement has to name a finding that exists.
#
# EVERY RULE BELOW WAS READ OFF THE REAL BINARY, by building review-desk's origin/master at
# 8631335 (DEV-882) and running it against a temporary database. The accepted field list is
# that binary's own refusal message, verbatim:
#
#   unknown field `blind_pass_state`, expected one of `problem`, `diagram`, `option_map`,
#   `options`, `approach_verdict`, `provenance`, `confirmation_required`,
#   `confirmation_not_required_because`, `headline`, `how_it_works_today`,
#   `flow_before_caption`, `flow_after_caption`, `flow_before`, `flow_after`, `problems`,
#   `support_table`, `blind_pass`, `parts`, `open_choices`, `disagreements`
#
# It is pinned here rather than read from `brief put --help` at run time for the reason the
# whole harness keeps the real binary off PATH: the one most likely to be installed on the
# machine running this is OLDER than DEV-882 and would pin the list as it was before the
# fields existed. Nothing here writes outside $RDWORK.

cat > "$work/rd_brief.py" <<'RDBRIEF'
import json, os, pathlib, sys

ACCEPTED = {
    "problem", "diagram", "option_map", "options", "approach_verdict", "provenance",
    "confirmation_required", "confirmation_not_required_because", "headline",
    "how_it_works_today", "flow_before_caption", "flow_after_caption", "flow_before",
    "flow_after", "problems", "support_table", "blind_pass", "parts", "open_choices",
    "disagreements",
}
# A PART's own members, read off master's `BriefPart`, which carries `deny_unknown_fields`:
# `title`, `summary`, `fixes`, `files`. `one_line` is DEV-919's and is in flight, so both sides
# of it are kept here -- a worker has to write against an install either side, and the refusal
# for the field is itself the behaviour under test. `$RDWORK/rd.parts` holding `pre919` is an
# install from before the field; anything else, including the file's absence, is one with it.
#
# A LIST and not a set, in DECLARATION order, because serde names the members in the order the
# struct declares them and the order is the half of the message a worker reads past. Measured
# 11 October 2026 against a binary built from DEV-919 at cc85cf0, which prints
# `expected one of `title`, `summary`, `one_line`, `fixes`, `files``. A sorted stand-in would
# have pinned an order nothing ever prints.
PART_ACCEPTED = ["title", "summary", "fixes", "files"]
PART_WITH_ONE_LINE = ["title", "summary", "one_line", "fixes", "files"]
# What `brief problem-statement` serves, and the whole of it. Built by naming what belongs in
# it, never by subtracting, which is the contract's own argument: a read that subtracts grows
# a leak every time the brief grows a field.
SERVED = ("problem", "how_it_works_today", "flow_before_caption", "flow_before", "problems")
VERDICTS = {"fixed", "partly", "stays", "not_assessed"}
# `finding add`'s own accepted list, read off the refusal a binary built from review-desk
# master `e37d64a` prints, verbatim and in DECLARATION order for the reason PART_ACCEPTED is:
# serde names the members in the order the struct declares them, and the order is half of what
# a worker reads the message for. `$RDWORK/rd.pre978` is an install from before DEV-978 (#59),
# which has every name here but `line_sha` -- measured against a binary built from `91ecfcb`,
# the commit before it. Both print `review-desk 0.1.0`, which is why the brief probes the help
# and not the version.
FINDING_ACCEPTED = [
    "lens", "severity", "file", "line", "line_sha", "claim", "title", "evidence",
    "disposition", "disposition_reason", "rule_id", "hunk", "flagged_line", "inline_comment",
    "why_it_matters", "proof", "proof_note", "verification", "suggested_fix", "fix_references",
    "introduced_by_commit", "introduced_by_seq",
]

work = pathlib.Path(os.environ["RDWORK"])


def refuse(message):
    sys.stderr.write("review-desk: %s\n" % message)
    raise SystemExit(1)


def opt(argv, name, default=None):
    return argv[argv.index(name) + 1] if name in argv else default


def load(review):
    path = work / ("rd.brief.%s.json" % review)
    return json.loads(path.read_text()) if path.exists() else None


def put(argv, review):
    source = opt(argv, "--file")
    raw = sys.stdin.read() if source == "-" else pathlib.Path(source).read_text()
    doc = json.loads(raw)

    unknown = sorted(set(doc) - ACCEPTED)
    if unknown:
        refuse("cannot use the JSON: unknown field `%s`" % unknown[0])
    if not doc.get("problem"):
        refuse("problem is required")

    required = doc.get("confirmation_required", True)
    if required is False and not doc.get("confirmation_not_required_because"):
        refuse("confirmation_not_required_because is required when confirmation_required is false")
    held = load(review)
    if held is not None and held.get("confirmation_required", True) is True and required is False:
        refuse('confirmation_required holds "false", which is not a valid confirmation_required; '
               "this brief was written as requiring the developer's confirmation, and a "
               "confirmation already asked for cannot be withdrawn by rewriting the brief")

    numbers = set()
    for problem in doc.get("problems", []):
        number = problem.get("number")
        if not isinstance(number, int) or number < 1:
            refuse("problems[].number holds %r; one or more" % number)
        if number in numbers:
            refuse("problems[].number %d appears twice" % number)
        numbers.add(number)
    for field in ("flow_before", "flow_after"):
        for row in doc.get(field, []):
            for box in row:
                mark = box.get("problem")
                if mark is not None and mark not in numbers:
                    refuse("%s names problem %s, which this brief does not carry" % (field, mark))
            if not 1 <= len(row) <= 3:
                refuse("%s has a row of %d boxes; one to three" % (field, len(row)))

    if "option_map" in doc and "options" in doc:
        refuse("option_map and options are the same fact; giving both is refused")

    keys = set()
    for option in doc.get("options", []):
        if option.get("key") in keys:
            refuse("options[].key %s appears twice" % option.get("key"))
        keys.add(option.get("key"))
        if not option.get("argument_for") or not option.get("argument_against"):
            refuse("options[].argument_for and .argument_against are required")
        for verdict in option.get("verdicts", []):
            if verdict.get("problem") not in numbers:
                refuse("options[].verdicts[].problem names problem %s, which this brief does "
                       "not carry" % verdict.get("problem"))
            if verdict.get("verdict") not in VERDICTS:
                refuse("options[].verdicts[].verdict holds %r" % verdict.get("verdict"))
            if verdict.get("verdict") != "not_assessed" and not verdict.get("why"):
                refuse("options[].verdicts[].why is required for every verdict but not_assessed")

    pre919 = (work / "rd.parts").read_text().strip() == "pre919" \
        if (work / "rd.parts").exists() else False
    members = PART_ACCEPTED if pre919 else PART_WITH_ONE_LINE
    for part in doc.get("parts", []):
        unknown = [key for key in part if key not in members]
        if unknown:
            # The nested shape of the refusal: the object's OWN members named, in the order the
            # struct declares them, which is what `workers/review.md` tells a worker to read it
            # for.
            refuse("cannot use the JSON: unknown field `%s`, expected one of %s"
                   % (unknown[0], ", ".join("`%s`" % m for m in members)))
        for fixes in part.get("fixes", []):
            if fixes not in numbers:
                refuse("parts[].fixes names problem %s, which this brief does not carry" % fixes)
        for entry in part.get("files", []):
            if entry.get("in_diff") is False and (entry.get("lines_added") or
                                                  entry.get("lines_removed")):
                refuse("parts[].files[] claims a file outside the diff with lines changed")

    blind = doc.get("blind_pass")
    if blind is not None:
        if not blind.get("given") or not blind.get("looked_up"):
            refuse("blind_pass.given and blind_pass.looked_up are required")
        if (blind.get("pick_key") is None) != (blind.get("pick_why") is None):
            refuse("blind_pass.pick_why is non-null exactly when blind_pass.pick_key is")
        if blind.get("pick_key") is not None and blind["pick_key"] not in keys:
            refuse('blind_pass.pick_key holds "%s", which is not a valid blind_pass.pick_key; '
                   "expected one of: the key of one of this brief's own options"
                   % blind["pick_key"])
    else:
        # The other direction, and the one the `not_run` row of review.md's state table is
        # written against: an option attributed to a pass the brief does not record would badge
        # the Alternatives page "Blind" with no blind column to put it in. Without this the
        # `not_run` recipe had no control -- a brief that omitted `blind_pass` and left an
        # option on `blind_pass` read green here and exits 1 against the real store.
        for option in doc.get("options", []):
            if option.get("proposed_by") in ("blind_pass", "both"):
                refuse("options.proposed_by holds option %s: %s; an option from a pass this "
                       "brief does not record is a pass nothing can show"
                       % (option.get("key"), option.get("proposed_by")))

    counter = work / ("rd.findings.%s" % review)
    highest = int(counter.read_text()) if counter.exists() else 0
    pointers = [(row.get("finding_seq"), True) for row in doc.get("disagreements", [])]
    # An open choice MAY name a finding and is checked the same way when it does -- a choice is
    # a choice, not a fault, but a pointer that dangles is a pointer that dangles.
    pointers += [(choice.get("finding_seq"), False) for choice in doc.get("open_choices", [])]
    for seq, must in pointers:
        if seq is None and not must:
            continue
        if seq is None or not 1 <= seq <= highest:
            refuse("brief refers to finding %s/%s, which does not exist" % (review, seq))

    (work / ("rd.brief.%s.json" % review)).write_text(json.dumps(doc))
    # Both derived, by the contract's own rules, so a test can assert the state a document
    # produces rather than a state somebody wrote.
    if blind is None:
        state = "not_run"
    elif any(o.get("proposed_by") in ("blind_pass", "both") for o in doc.get("options", [])):
        state = "ran"
    else:
        state = "ran_and_found_nothing"
    (work / ("rd.state.%s" % review)).write_text(state)
    (work / ("rd.layer2.%s" % review)).write_text("done" if required is False
                                                  else "waiting_on_you")
    print("brief stored for review %s" % review)


def problem_statement(argv, review):
    doc = load(review)
    if doc is None:
        refuse("no brief for review %s" % review)
    served = {
        "review_id": int(review),
        "problem": doc.get("problem"),
        "how_it_works_today": doc.get("how_it_works_today"),
        "flow_before_caption": doc.get("flow_before_caption"),
        "flow_before": doc.get("flow_before", []),
        "problems": [{"number": p.get("number"), "was_wrong": p.get("was_wrong")}
                     for p in doc.get("problems", [])],
    }
    if "--json" in argv:
        print(json.dumps({"problem_statement": served}, sort_keys=True))
        return
    print("review %s — the problem, and nothing of the change" % review)
    print("  problem: %s" % served["problem"])


def finding_add(argv, review):
    source = opt(argv, "--file")
    raw = sys.stdin.read() if source == "-" else pathlib.Path(source).read_text()
    # The one thing this validates, because it is the one thing that loses a whole finding:
    # `NewFinding` carries `deny_unknown_fields`, so a field the install has never heard of is
    # refused rather than dropped. Everything else about a finding is the store's business and
    # this stand-in allocates a number for it.
    doc = json.loads(raw) if raw.strip() else {}
    pre978 = (work / "rd.pre978").exists()
    members = [m for m in FINDING_ACCEPTED if not (pre978 and m == "line_sha")]
    unknown = [key for key in doc if key not in members]
    if unknown:
        refuse("cannot use the JSON: unknown field `%s`, expected one of %s"
               % (unknown[0], ", ".join("`%s`" % m for m in members)))
    counter = work / ("rd.findings.%s" % review)
    seq = (int(counter.read_text()) if counter.exists() else 0) + 1
    counter.write_text(str(seq))
    (work / ("rd.finding.%s.%s.json" % (review, seq))).write_text(json.dumps(doc))
    print(seq)


argv = sys.argv[1:]
review = opt(argv, "--review")
if argv[:2] == ["brief", "put"]:
    put(argv, review)
elif argv[:2] == ["brief", "problem-statement"]:
    problem_statement(argv, review)
elif argv[:2] == ["finding", "add"]:
    finding_add(argv, review)
else:
    refuse("stand-in: unhandled call: %s" % " ".join(argv))
RDBRIEF

# ---- the stand-in's review -----------------------------------------------------------------
# The nit ticket, which is a LOOP rather than an answer: the developer's request is on the work
# list, the session reports the ticket it filed, and the request leaves the list. Review Desk is
# level-triggered and derives `nits_to_ticket` from `nit_ticket_status == requested`
# (`crates/store/src/entities/work.rs`), so reporting a filing has to remove the item here too —
# a stand-in whose list never cleared would let a dispatcher that re-dispatched for ever pass.
#
# Read off review-desk at 2656e54:
#
#   review nit-ticket --review N --ticket X   records a filing. `--ticket` is REQUIRED and there
#                                             is no form that asks for a ticket: clap refuses a
#                                             missing one, which Review Desk remaps to exit 1.
#                                             An empty one is `InvalidValue`, also exit 1.
#   review show --review N --json             the whole review, including the four nit-ticket
#                                             columns on `review` and `findings[].disposition`,
#                                             which is where the held-back findings are. There is
#                                             NO `finding list` subcommand in 0.1.0, which is why
#                                             `workers/review.md` must not name one.

cat > "$work/rd_review.py" <<'RDREVIEW'
import json, os, pathlib, sys

work = pathlib.Path(os.environ["RDWORK"])
nit = work / "rd.nit"


def refuse(code, message, status=1):
    print(json.dumps({"error": {"code": code, "message": message}}))
    sys.exit(status)


def opt(argv, flag):
    """`--flag value` and `--flag=value`, because clap accepts both and DEV-945 sends the second
    for `--title`: a pull request may be called `-fix the thing`, and a separate value beginning
    with a hyphen is read by clap as a flag it has never heard of."""
    for i, arg in enumerate(argv):
        if arg == flag and len(argv) > i + 1:
            return argv[i + 1]
        if arg.startswith(flag + "="):
            return arg[len(flag) + 1:]
    return None


def state():
    if nit.exists():
        return json.loads(nit.read_text())
    return {"status": "none", "ticket_id": None}


def held_back():
    path = work / "rd.held"
    return json.loads(path.read_text()) if path.exists() else []


def document(review):
    held = held_back()
    current = state()
    doc = {"id": int(review), "repo": "acme/portal", "pr": 412, "head_sha": "3f9c2ab",
           "round": 1, "title": "Retry failed webhook deliveries", "ticket_id": "ABC-231",
           "dismissed_at": None, "dismissed_reason": None, "session_id": None,
           "started": False, "out_of_play": None, "out_of_play_at": None,
           "nit_ticket_status": current["status"], "nit_ticket_id": current["ticket_id"]}
    # A review this stand-in has OPENED answers from that store instead, for the three fields a
    # reader of `review show` acts on: the commit it is of, and whether the developer dismissed
    # it. A hardcoded `head_sha` here would tell the poller its recorded commit had changed and
    # send it back to `review open` every tick. Reviews the opens store has never heard of keep
    # the fixed document above, which is what the nit-ticket assertions were written against.
    for slot, held_open in opened().items():
        if held_open["id"] != int(review):
            continue
        repo, pr = slot.split("#")
        doc.update({"repo": repo, "pr": int(pr), "head_sha": held_open["head"],
                    "round": held_open["round"], "session_id": held_open.get("session"),
                    "started": bool(held_open.get("started")),
                    "dismissed_at": held_open.get("dismissed_at"),
                    "dismissed_reason": held_open.get("dismissed_reason"),
                    "out_of_play": held_open.get("out_of_play"),
                    "out_of_play_at": held_open.get("out_of_play_at")})
    return {"review": doc, "findings": held}


def opened():
    path = work / "rd.opens.json"
    return json.loads(path.read_text()) if path.exists() else {}


def open_review(argv):
    """`review open`, as review-desk 0e0bf1b answers it. DEV-945.

    Every rule here was read off a binary built from that commit and run against a temporary
    database, not off its prose:

      the same head again      one review, `created` false, no round spent
      a new head, unstarted    the review MOVES, `head_moved_from` naming the commit before
      a new head, session on it a NEW ROUND: `created` true, round + 1, no `head_moved_from`
      `--ledger`               written on the review, and the SECOND call with it writes again

    The round rule was re-measured at review-desk 2180224, where a linked session is what makes
    a request "started": `review link --session` then `review open` on a new commit answers
    `created: true` and round 2, and `work list` offers that round as a request of its own. A
    brief or a finding makes a round started too, and this stand-in does not model those: the
    poller cannot write either one, so nothing here could exercise them, and the run against the
    real binary in test-dispatcher-review-desk-controls.sh is what reads the store's own judgement.

    `$RDWORK/rd.open.mode` is this ONE command's health, so an older or refusing `review open`
    can be driven while `work list` still answers. A whole install that is absent or broken is
    `$RDWORK/rd.mode` and governs this command too, from the stand-in above.
    """
    # One argument per line, which is the only way an assertion can tell a title that arrived
    # whole from one the shell split in two. `rd.calls` holds `"$*"`, and `$*` cannot say.
    (work / "rd.open.argv").write_text("\n".join(argv) + "\n")
    mode = (work / "rd.open.mode").read_text().strip() \
        if (work / "rd.open.mode").exists() else "ok"
    ledger = opt(argv, "--ledger")
    # `$RDWORK/rd.open.oldfor` narrows `oldledger` to the pull requests it names, which is the
    # only way to have ONE tick meet an old answer and a modern one: the mode file is read per
    # call, and a shell cannot change it between two calls inside one tick. What it is for is
    # the per-key question -- whether a fact measured about one request leaks onto the next.
    oldfor = (work / "rd.open.oldfor").read_text().split() \
        if (work / "rd.open.oldfor").exists() else None
    if oldfor is not None and (opt(argv, "--pr") or "") not in oldfor:
        mode = "ok" if mode == "oldledger" else mode
    if mode == "oldledger" and ledger is not None:
        # An older Review Desk: `review open` is there and `--ledger` is not. clap's own usage
        # error, which review-desk's `main.rs` remaps from 2 to 1 and gives the code `usage`.
        refuse("usage", "error: unexpected argument '--ledger' found\n\nUsage: review-desk "
                        "review open --repo <OWNER/REPO> --pr <N> --head <SHA>")
    if mode == "broken":
        refuse("cannot_open_database", "scripted broken review open", 2)
    if mode == "notobject":
        # Exit 0 with JSON that PARSES and is not an object: a wrapper script, or a build that
        # prints a list. `review_desk_run` hands back whatever parses, so this is the shape that
        # turns a `.get` into an AttributeError in the middle of a poll tick.
        print("[]")
        raise SystemExit(0)
    if mode == "refused":
        # A refusal that is NOT about an argument this build has never heard of, so nothing may
        # retry it. Its message names the pull request, as a real one would -- which is what
        # makes "one voice per repository" a testable claim rather than an accident of two
        # requests sharing a sentence.
        refuse("not_found", "no repository acme/portal for pull request %s"
               % (opt(argv, "--pr") or "?"))
    repo, pr, head = opt(argv, "--repo"), opt(argv, "--pr"), opt(argv, "--head")
    if not repo or not pr or not head:
        refuse("usage", "the following required arguments were not provided: --repo --pr --head")
    # NORMALISED, as the real store does: `normalise::head_sha` trims and lower-cases, and
    # `normalise::repo` does the same to the slug. It matters to the caller rather than to the
    # record -- a dispatcher that remembered this echo and compared it with GitHub's own
    # spelling would read any difference as "the commit moved", every tick, for ever.
    repo, head = repo.strip().lower(), head.strip().lower()
    session = opt(argv, "--session")
    unchanged_claim = "--diff-unchanged" in argv
    if unchanged_claim and not contract():
        # A build with no such flag: clap refuses the whole call, which is why the poller must
        # never pass it without probing first.
        refuse("usage", "error: unexpected argument '--diff-unchanged' found\n\nUsage: "
                        "review-desk review open --repo <OWNER/REPO> --pr <N> --head <SHA>")
    store = opened()
    slot = "%s#%s" % (repo, pr)
    held = store.get(slot)

    def fresh(number, inherit):
        """A new round of this pull request. Out-of-play is INHERITED, which is review-desk's own
        answer of 13 October 2026: round 1 posted, the pull request pulled back to draft, the
        author pushes -- and a round 2 that did not carry the reason would put the pull request
        back on the work list without anybody bringing it back."""
        return {"id": max([h["id"] for h in store.values()] + [0]) + 1, "head": head,
                "ledger": ledger, "round": number, "session": session,
                "started": bool(session), "posted": False,
                "out_of_play": inherit.get("out_of_play"),
                "out_of_play_at": inherit.get("out_of_play_at")}

    if held is None:
        held = fresh(1, {})
        created, moved, action = True, None, "created"
    elif held["head"] == head:
        # **The same commit back again comes first, and `--diff-unchanged` does not change it.**
        # review-desk, measured: the "this is already the commit it is of" answer wins, nothing
        # is written and no `base_only` note is recorded either.
        created, moved, action = False, None, "unchanged"
        if ledger is not None:
            held["ledger"] = ledger
        if session is not None:
            held["session"], held["started"] = session, True
    elif mode == "oldledger":
        # A build from before DEV-945: no `--ledger`, and no MOVE either -- the two landed in
        # review-desk 0e0bf1b together. Measured against the installed 0.1.0: a new head on an
        # unstarted request answers `created: true`, round 2, a second row for one request.
        held = fresh(held["round"] + 1, held)
        held["ledger"] = None
        created, moved, action = True, None, "created"
    elif unchanged_claim:
        # **The caller asserts the pull request's own diff has not changed**, so the commits only
        # brought the base in: no round, no head move, no sign-off withdrawn, and a `base_only`
        # note. Before the posted test, because the ticket's table says the same thing in both
        # columns -- base-only commits change nothing whether or not a round has posted.
        held["base_only"] = held.get("base_only", 0) + 1
        created, moved, action = False, None, "diff_unchanged"
    elif not contract() and held.get("started"):
        # A build before DEV-962: a STARTED round's new head is round N+1, which is the whole
        # harm the ticket is about. `started` rather than `session`, because review-desk has
        # always judged it on five facts and DEV-954 is what made the caller able to see it.
        held = fresh(held["round"] + 1, held)
        created, moved, action = True, None, "created"
    elif held.get("posted"):
        # **A round is a posted review.** Commits after a post are the next round, whatever the
        # build -- this is the one case DEV-962 leaves exactly as it was.
        held = fresh(held["round"] + 1, held)
        created, moved, action = True, None, "created"
    else:
        # Unposted: the head MOVES, whoever called and whether or not anybody has started.
        created, moved, action = False, held["head"], "head_moved"
        held["head"] = head
        if ledger is not None:
            held["ledger"] = ledger
        if session is not None:
            held["session"], held["started"] = session, True
    store[slot] = held
    (work / "rd.opens.json").write_text(json.dumps(store))
    review = {"id": held["id"], "repo": repo, "pr": int(pr), "head_sha": held["head"],
              "round": held["round"], "title": opt(argv, "--title"),
              "ticket_id": opt(argv, "--ticket"), "ledger_id": held["ledger"],
              "session_id": held.get("session"),
              # On every one of the three paths -- created, found and moved -- as review-desk
              # 5dae8f6 answers. A push on a dismissed request moves its head and leaves it
              # dismissed, because a push is not the developer changing their mind.
              "dismissed_at": held.get("dismissed_at"),
              "dismissed_reason": held.get("dismissed_reason"),
              "out_of_play": held.get("out_of_play"),
              "out_of_play_at": held.get("out_of_play_at")}
    answer = {"review": review, "created": created, "head_moved_from": moved,
              "carryable": None}
    if contract():
        # `action` and `started` are DEV-962's and DEV-954's; a build without the contract
        # answers exactly the document it answered before, which is what the poller's derive
        # path is written against.
        answer["action"] = action
        # `$RDWORK/rd.nostarted` takes `started` off BOTH answers, not just `review find`'s
        # rows: review-desk put it on the open's answer too (13 October 2026), so a stand-in
        # that withheld it from only one would leave the poller reading it from the other and
        # the fallback path untested.
        if not (work / "rd.nostarted").exists():
            review["started"] = bool(held.get("started"))
    print(json.dumps(answer))
    raise SystemExit(0)


def out_of_play(argv):
    """`review out-of-play`, as review-desk's author measured it on 13 October 2026.

      the same reason again      success, and `out_of_play_at` is LEFT WHERE IT WAS
      a different reason         success, and it takes its own time
      a pull request with no review  refused `not_found`
      a build without it         clap's own unrecognised-subcommand, code `usage`

    `$RDWORK/rd.oop.mode` is this one subcommand's health, so an older or refusing
    `out-of-play` can be driven while `review open` still answers.
    """
    mode = (work / "rd.oop.mode").read_text().strip() \
        if (work / "rd.oop.mode").exists() else "ok"
    if mode == "oldoop":
        refuse("usage", "error: unrecognized subcommand 'out-of-play'")
    if mode == "broken":
        refuse("cannot_open_database", "scripted broken out-of-play", 2)
    if mode == "notobject":
        # Exit 0 with JSON that PARSES and carries no review. `review show` has been modelled
        # with this shape since the fifth review pass of DEV-945 and both out-of-play commands
        # had no guard for it, which is the fourth time this file has met the same asymmetry.
        print("[]")
        raise SystemExit(0)
    if mode == "refused":
        refuse("database_locked", "the database is locked by another writer")
    reason = opt(argv, "--reason")
    if reason not in ("draft", "withdrawn"):
        refuse("invalid_value", "out_of_play: expected one of draft, withdrawn")
    repo, pr = (opt(argv, "--repo") or "").strip().lower(), opt(argv, "--pr")
    store = opened()
    slot = "%s#%s" % (repo, pr)
    held = store.get(slot)
    if held is None:
        refuse("not_found", "no review of %s#%s" % (repo, pr))
    if held.get("out_of_play") != reason:
        held["out_of_play"] = reason
        # A stopped clock, so "the time only moves when the reason does" is assertable: the
        # counter in $RDWORK/rd.clock is bumped per write rather than read off the wall.
        clock = work / "rd.clock"
        nth = (int(clock.read_text()) if clock.exists() else 0) + 1
        clock.write_text(str(nth))
        held["out_of_play_at"] = 1791780000 + nth * 900
    store[slot] = held
    (work / "rd.opens.json").write_text(json.dumps(store))
    print(json.dumps({"review": {"id": held["id"], "repo": repo, "pr": int(pr),
                                 "round": held["round"], "head_sha": held["head"],
                                 "session_id": held.get("session"),
                                 "started": bool(held.get("started")),
                                 "dismissed_at": held.get("dismissed_at"),
                                 "dismissed_reason": held.get("dismissed_reason"),
                                 "out_of_play": held["out_of_play"],
                                 "out_of_play_at": held["out_of_play_at"]}}))
    raise SystemExit(0)


def in_play(argv):
    """`review in-play`: clears every round of the pull request. Success when already in play.

    `$RDWORK/rd.oop.mode` of `sticky` is a build that accepts the call, exits 0, and reports the
    pull request STILL out of play. Nothing in the real binary does that — review-desk's author
    measured in-play clearing every round — and it is modelled because the poller believes the
    answer rather than the request, which is `out_of_play`'s own rule in the other direction. Un-
    modelled, no test could reach the branch that decides what such a store costs.
    """
    mode = (work / "rd.oop.mode").read_text().strip() \
        if (work / "rd.oop.mode").exists() else "ok"
    if mode == "oldoop":
        refuse("usage", "error: unrecognized subcommand 'in-play'")
    if mode == "broken":
        refuse("cannot_open_database", "scripted broken in-play", 2)
    if mode == "notobject":
        print("[]")
        raise SystemExit(0)
    repo, pr = (opt(argv, "--repo") or "").strip().lower(), opt(argv, "--pr")
    store = opened()
    slot = "%s#%s" % (repo, pr)
    held = store.get(slot)
    if held is None:
        refuse("not_found", "no review of %s#%s" % (repo, pr))
    if mode != "sticky":
        held["out_of_play"], held["out_of_play_at"] = None, None
        store[slot] = held
        (work / "rd.opens.json").write_text(json.dumps(store))
    print(json.dumps({"review": {"id": held["id"], "repo": repo, "pr": int(pr),
                                 "round": held["round"], "head_sha": held["head"],
                                 "session_id": held.get("session"),
                                 "started": bool(held.get("started")),
                                 "dismissed_at": held.get("dismissed_at"),
                                 "dismissed_reason": held.get("dismissed_reason"),
                                 "out_of_play": held.get("out_of_play"),
                                 "out_of_play_at": held.get("out_of_play_at")}}))
    raise SystemExit(0)


def requested(argv):
    """`review requested`: a record of a REQUEST rather than of a round. DEV-996.

    **Modelled here because the poller now calls it on every request it sees**, and a stand-in
    that answered this call the way the fall-through does — `--review is required`, exit 1 —
    makes the poller report a refused install on every tick of every scenario in this file. It
    was 13 assertions about events nobody asked for before this function existed.

    Keyed on (repo, pr), idempotent, and `--withdrawn` is the end of the request rather than a
    row of its own; the fixture keeps the last call per key so a test can read back what the
    poller asserted. `$RDWORK/rd.requested.mode` is this ONE command's health:

      `norequested`  a build that has never heard of the verb — clap's own refusal, remapped to
                     exit 1 with `code: usage`. **This is every Review Desk there is until the
                     other half of DEV-996 ships**, so it is the ordinary answer and not an
                     exotic one.
      `broken`       could not run, exit 2.
      `refused`      understood and refused, about this pull request rather than the install.
    """
    mode = (work / "rd.requested.mode").read_text().strip() \
        if (work / "rd.requested.mode").exists() else "ok"
    if mode == "norequested":
        refuse("usage", "error: unrecognized subcommand 'requested'")
    if mode == "broken":
        refuse("cannot_open_database", "scripted broken review requested", 2)
    if mode == "refused":
        refuse("not_found", "no such repository")
    repo, pr = (opt(argv, "--repo") or "").strip().lower(), opt(argv, "--pr")
    at, withdrawn = opt(argv, "--requested-at"), "--withdrawn" in argv
    if not repo or not pr or not at:
        refuse("usage", "the following required arguments were not provided: "
                        "--repo --pr --requested-at")
    store = {}
    path = work / "rd.requests.json"
    if path.exists():
        store = json.loads(path.read_text())
    row = {"repo": repo, "pr": int(pr), "requested_at": int(at), "withdrawn": withdrawn}
    store["%s#%s" % (repo, pr)] = row
    path.write_text(json.dumps(store))
    print(json.dumps({"request": row}))
    raise SystemExit(0)


def find_review(argv):
    """`review find`: a pull request's rounds, NEWEST FIRST, as review-desk 82c0a09 answers it.

    Dismissed rounds are included -- measured, not assumed -- which is what the caller wants:
    the newest round is the row `review open` would act on. This store keeps one row per pull
    request because a new round replaces the one before it, so "newest first" is a list of one
    or of none, and none is `reviews: []` with exit 0 rather than a refusal.
    """
    mode = (work / "rd.find.mode").read_text().strip() \
        if (work / "rd.find.mode").exists() else "ok"
    if mode == "broken":
        refuse("cannot_open_database", "scripted broken review find", 2)
    if mode == "refused":
        refuse("not_found", "no such repository")
    if mode == "oldfind":
        # A build with `review open` and no `review find`: clap's own refusal, which review-desk
        # answers as the `usage` document when `--json` is given -- measured at 82c0a09 for an
        # unrecognised subcommand as well as an unexpected argument.
        refuse("usage", "error: unrecognized subcommand 'find'")
    if mode == "notobject":
        print("[]")
        raise SystemExit(0)
    if mode == "badround":
        # A non-empty `reviews` whose newest entry is not an object. Modelled because DEV-959's
        # recording carve-out reads a clean `None` from this command as "the store holds no
        # review of this pull request" and WRITES one -- so a malformed round falling through to
        # `None` would be a `review open` against a pull request that already has a review.
        print(json.dumps({"pr": 0, "repo": "x", "reviews": ["not an object"]}))
        raise SystemExit(0)
    repo, pr = opt(argv, "--repo"), opt(argv, "--pr")
    held = opened().get("%s#%s" % (repo, pr))
    rounds = []
    if held is not None:
        row = {"id": held["id"], "repo": repo, "pr": int(pr), "head_sha": held["head"],
               "round": held["round"], "ledger_id": held.get("ledger"),
               "session_id": held.get("session"),
               "dismissed_at": held.get("dismissed_at"),
               "dismissed_reason": held.get("dismissed_reason"),
               "github_review_id": held.get("github_review"),
               "out_of_play": held.get("out_of_play"),
               "out_of_play_at": held.get("out_of_play_at")}
        if contract():
            # DEV-954's field, and it is on the ROW rather than inferred from `session_id`: a
            # round holding a brief and no link is started, and nothing else on this row says so.
            # `$RDWORK/rd.nostarted` takes it off a build that has `action` and not this, which is
            # a combination nobody expects and which the poller still has to survive.
            if not (work / "rd.nostarted").exists():
                row["started"] = bool(held.get("started"))
        rounds.append(row)
    print(json.dumps({"pr": int(pr), "repo": repo, "reviews": rounds}))
    raise SystemExit(0)


def contract():
    """Does this build carry DEV-962's contract? `$RDWORK/rd.contract` of `pre962` says no.

    Default YES, deliberately: the contract is what ships, so every assertion that does not say
    otherwise is written against it and a test has to opt INTO the old build. The reverse
    default would leave the new behaviour exercised only where somebody remembered to ask.
    """
    path = work / "rd.contract"
    return not (path.exists() and path.read_text().strip() == "pre962")


def open_help():
    """`review open --help`, which is clap's and is printed before the store is opened at all.

    **Answered BEFORE any `$RDWORK/rd.open.mode`, and that ordering is the model rather than a
    convenience.** A mode here stands for a store that is broken, refusing or answering
    nonsense, and none of those can stop clap printing its own help: the flag list is compiled
    in. A stand-in that let a write's health answer a read would have the poller read "this
    build has no `--diff-unchanged`" out of a locked database, which is a fact it must never
    infer from a failure.
    """
    flags = ["--repo <OWNER/REPO>", "--pr <N>", "--head <SHA>", "--title <TEXT>",
             "--ticket <ID>", "--ticket-url <URL>", "--changed-lines <N>",
             "--not-checked <TEXT>", "--ledger <ID>", "--session <ID>"]
    if contract():
        flags.append("--diff-unchanged")
    flags.append("--json")
    print("Usage: review-desk review open --repo <OWNER/REPO> --pr <N> --head <SHA>\n")
    print("Options:")
    for flag in flags:
        print("      %s" % flag)
    raise SystemExit(0)


argv = sys.argv[1:]
if argv[:2] == ["review", "open"] and "--help" in argv:
    open_help()
if argv[:2] == ["review", "open"]:
    open_review(argv)
if argv[:2] == ["review", "out-of-play"]:
    out_of_play(argv)
if argv[:2] == ["review", "in-play"]:
    in_play(argv)
if argv[:2] == ["review", "find"]:
    find_review(argv)
if argv[:2] == ["review", "requested"]:
    requested(argv)

review = opt(argv, "--review")
if review is None:
    refuse("missing_argument", "--review is required")

if argv[:2] == ["review", "nit-ticket"]:
    ticket = opt(argv, "--ticket")
    if ticket is None:
        # clap's own missing-required-argument, which Review Desk's README remaps to 1.
        refuse("usage", "the following required arguments were not provided: --ticket")
    if not ticket.strip():
        refuse("invalid_value", "nit_ticket_id: expected the id of the ticket the nits were "
                                "filed as")
    nit.write_text(json.dumps({"status": "filed", "ticket_id": ticket.strip()}))
    # Level-triggered, as above: the request is gone from the list the moment it is answered.
    doc = work / "rd.work"
    if doc.exists():
        payload = json.loads(doc.read_text())
        payload["work"] = [i for i in payload.get("work", []) if i.get("kind") != "nits_to_ticket"]
        doc.write_text(json.dumps(payload))
    seqs = [f["seq"] for f in held_back()]
    print(json.dumps({"nit_ticket": {"review_id": int(review), "status": "filed",
                                     "ticket_id": ticket.strip(), "finding_seqs": seqs,
                                     "requested_at": 1791520400, "filed_at": 1791520500}}))
elif argv[:2] == ["review", "show"]:
    # Its own health, so a `review show` that refuses can be driven while `review open` still
    # answers. `refused` is a review that is GONE -- the developer deleted one that never
    # started, which is the only delete Review Desk allows.
    show = (work / "rd.show.mode").read_text().strip() \
        if (work / "rd.show.mode").exists() else "ok"
    if show == "broken":
        refuse("cannot_open_database", "scripted broken review show", 2)
    if show == "refused":
        refuse("not_found", "no review with id %s" % review)
    # A review this store once held and holds no longer: the developer deleted one that never
    # started. Modelled by its absence rather than by a mode, so `review find` agrees with
    # `review show` about it -- a mode that made one refuse while the other still answered is
    # how the first version of this let a test pass for the wrong reason.
    gone = work / "rd.deleted"
    if gone.exists() and review.strip() in gone.read_text().split():
        refuse("not_found", "no review with id %s" % review)
    if show == "notobject":
        # Exit 0 with JSON that parses and is not a review. The write path has had a guard for
        # this shape since the third review pass; the read path had none until the fifth.
        print("[]")
        raise SystemExit(0)
    if show == "locked":
        # Understood and refused, and about neither the command nor the row: the record must be
        # left exactly where it was.
        refuse("database_locked", "the database is locked by another writer")
    if show == "oldshow":
        # A build that has never heard of `review show`: clap's own refusal, code `usage`, which
        # is a different fact from a review that is gone.
        refuse("usage", "error: unrecognized subcommand 'show'")
    doc = document(review)
    # DEV-2003: who has the review, as `taken` and `session_on`. No file is a Review Desk from
    # before it, which answers without either.
    if (work / "rd.taken").exists():
        doc.update(json.loads((work / "rd.taken").read_text()))
    print(json.dumps(doc))
else:
    # Loud, not null: a call site this stand-in has never seen must not pass by being answered.
    print("stand-in review: unhandled call: %s" % " ".join(argv), file=sys.stderr)
    sys.exit(2)
RDREVIEW

# ---- the stand-in gh ------------------------------------------------------------------------
# One case per call dispatcher.py actually makes. An unrecognised call exits 1 loudly rather
# than echoing null, so a new call site cannot pass these tests by being silently answered.

cat > "$work/bin/gh" <<'GHSTANDIN'
#!/bin/sh
printf '%s\n' "$*" >> "$RDWORK/gh.calls"
case "$*" in
  *"reviews(last"*) exec python3 "$RDWORK/gh_self.py" "$@" ;;
  *timelineItems*)
    # DEV-996's `REQUESTED_Q`: one pull request's review-requested events, which is where
    # `--requested-at` comes from. One event, attributed to this instance's `github.login`, and
    # dated well BEFORE any ledger stamp in this file -- so the request is datable (Review Desk
    # is told about nothing it cannot date) while the second test of "a new request" stays
    # silent, leaving every assertion here testing what it was written to test. The dated half
    # is driven in test-dispatcher-poller.sh, where the page and the timeline are one fixture.
    #
    # Matched before the search arm because both patterns match an `api graphql` call and the
    # first wins.
    printf '{"data":{"repository":{"pullRequest":{"timelineItems":{"nodes":[%s]}}}}}\n' \
      '{"createdAt":"2026-09-01T00:00:00Z","requestedReviewer":{"login":"devdeveloper"}}'
    exit 0 ;;
  *"api graphql"*)
    # A page of review requests, from a document when one has been written and an empty page
    # otherwise. Empty is the default on purpose: every assertion in this file that predates
    # DEV-945 was written against a dispatcher whose GitHub source said nothing, and a page of
    # rows appearing under them would change what they are testing.
    #
    # **The query must ask for each row's state (DEV-959), and this refuses one that does not.**
    # Every stand-in for this search in this repo returns rows with NO `state` key, and the
    # poller reads a missing one as open -- so dropping the field from `REVIEWS_Q` in a bad merge
    # would revert DEV-959 with the whole suite still green. Taught to refuse rather than
    # asserted elsewhere, because that is what the `pr view` arm below had to learn the hard way:
    # "the stand-in `gh` answered the shape I had assumed; the real run is what caught it".
    case "$*" in
      *"query=\$q: String!"*|*PullRequest*)
        case "$*" in
          *"isDraft state headRefOid"*) : ;;
          *) echo 'stand-in gh: REVIEWS_Q does not ask for state (DEV-959)' >&2; exit 1 ;;
        esac ;;
    esac
    cat "$RDWORK/gh.search" 2>/dev/null || echo '{"data":{"search":{"issueCount":0,"nodes":[]}}}'
    exit 0 ;;
  "pr view "*)
    # Real `gh pr view` has NO `merged` field -- that one belongs to the REST API -- and it
    # exits 1 on an unknown one. The first version of this stand-in answered whatever it was
    # asked, so it confirmed a wrong field list instead of refusing it and a null `pr_state`
    # shipped. Refuse anything but the two field lists this file actually asks for.
    #
    # **`state,isDraft,latestReviews` is `why_cleared`'s, and `isDraft` in it is DEV-962's.** A
    # pull request converted to draft is still OPEN, so without that field the clearance reads
    # as "review request removed" -- a withdrawal that never happened, which the out-of-play
    # write would then record. Refused if the field goes missing, for the same reason the
    # graphql arm refuses a query with no `state`: a stand-in that answers a field list this
    # file does not send is a stand-in that confirms a bug.
    case "$*" in
      *"--json state") : ;;
      # DEV-996 added `reviewRequests`, which is what turns `why_cleared`'s last branch from an
      # inference out of a row's absence into a reading of the request itself. Refused if it
      # goes missing, for the same reason `isDraft` is: a stand-in that answers a field list
      # this file does not send is a stand-in that confirms a bug.
      *"--json state,isDraft,latestReviews,reviewRequests") : ;;
      *) echo 'Unknown JSON field: "'"${*##*--json }"'"' >&2; exit 1 ;;
    esac
    n=$3
    case "$*" in
      *reviewRequests)
        # `reviewRequests: []` by default: the principal is no longer being asked, which is what
        # every clearance in this file meant before DEV-996 and what its assertions were written
        # against. `cleared_doc`'s sixth argument is how a scenario says otherwise.
        cat "$RDWORK/cleared.$n.json" 2>/dev/null \
          || echo '{"state":"OPEN","isDraft":false,"latestReviews":[],"reviewRequests":[]}'
        exit 0 ;;
    esac
    cat "$RDWORK/pr.$n.json" 2>/dev/null || echo '{"state":"OPEN"}'
    exit 0 ;;
  *"/pulls/"*"/files?"*)
    # The pull request's OWN file list, which is what DEV-962's `--diff-unchanged` rests on.
    # One page: every fixture here is well under 100 files, so page 1 is the whole list and
    # page 2 is the empty page that ends the walk.
    #
    # **The default answers a file the walk CANNOT fingerprint**, and that default is chosen
    # rather than convenient. `[]` would be a legitimate empty diff with a stable digest, so
    # every test in this file that moves a head would start claiming the diff was unchanged --
    # `--diff-unchanged` would be passed where nobody wrote a fixture for it, which is the one
    # direction this feature must never fail in. A file with neither a `patch` nor a blob `sha`
    # is a file the walk refuses, so the flag stays off until a fixture says otherwise.
    # `$all` first, then strip. `${*#pattern}` strips from EVERY positional parameter and
    # rejoins them, so the pull request number came out as `api 412` and every fixture read as
    # the fallback -- which is a file the walk refuses, so `--diff-unchanged` was never passed
    # and four assertions passed for the wrong reason. Found by driving the digest alone.
    all="$*"; which=${all#*/pulls/}; which=${which%%/files*}
    case "$*" in
      *page=1) cat "$RDWORK/files.$which.json" 2>/dev/null \
                 || echo '[{"filename":"src/a.py","status":"modified"}]' ;;
      *) echo '[]' ;;
    esac
    exit 0 ;;
  *--slurp*reviews*)
    cat "$RDWORK/reviews.json" 2>/dev/null || echo '[[]]'
    exit 0 ;;
  *"api repos/"*"/pulls/"*)
    echo '{"head":{"sha":"deadbee"},"state":"open","merged":false}'; exit 0 ;;
  *)
    echo "stand-in gh: unhandled call: $*" >&2; exit 1 ;;
esac
GHSTANDIN
# DEV-2106: the principal's own pull requests, from one small world in $RDWORK/world.json. The search
# applies the query's own words, so a poller that asked for too much would be shown too much, and
# the live read of one pull request answers from the same rows. `self.mode` is the search's health
# and `self.hide` lists pull requests the index has lost.
cat > "$work/gh_self.py" <<'GHSELF'
import json, os, pathlib, sys
work = pathlib.Path(os.environ["RDWORK"])
args = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a)
def read(name, default):
    path = work / name
    return path.read_text().split() if path.exists() else default
path = work / "world.json"
world = json.loads(path.read_text()) if path.exists() else []
def node(p):
    ready = [{"createdAt": p["ready"]}] if p.get("ready") else []
    mine = [r for r in p.get("reviews", []) if r["by"] == args["login"]]
    return {"number": p["n"], "title": "Change %d" % p["n"], "headRefOid": p["head"],
            "url": "https://github.com/%s/pull/%d" % (p["repo"], p["n"]),
            "author": {"login": p["author"]}, "repository": {"nameWithOwner": p["repo"]},
            "state": p.get("state", "OPEN"), "isDraft": p.get("draft", False),
            "createdAt": p["created"], "timelineItems": {"nodes": ready},
            "reviews": {"nodes": [{"databaseId": r["id"], "state": r.get("state", "COMMENTED"),
                                   "submittedAt": r["at"], "body": r["body"]} for r in mine]}}
if "number" in args:
    if (work / "self.one.fail").exists():
        sys.exit("stand-in gh: scripted failure of the live read")
    repo = args["owner"] + "/" + args["name"]
    hit = [p for p in world if p["repo"] == repo and p["n"] == int(args["number"])]
    print(json.dumps({"data": {"repository": {"pullRequest": node(hit[0]) if hit else None}}}))
    sys.exit(0)
mode = "".join(read("self.mode", ["ok"]))
if mode == "fail":
    sys.exit("stand-in gh: scripted failure of the self search")
words = args["q"].split()
repos = {w[5:].lower() for w in words if w.startswith("repo:")}
hide = set(read("self.hide", []))
rows = [node(p) for p in world
        if (not repos or p["repo"].lower() in repos)
        and ("author:" + p["author"]) in words
        and ("draft:false" not in words or not p.get("draft"))
        and ("is:open" not in words or p.get("state", "OPEN") == "OPEN")
        and str(p["n"]) not in hide]
if mode == "stale":      # the index has not caught up: a draft and a closed row still come back
    rows = [node(p) for p in world if p["author"] == args["login"]]
matched = len(rows)
if mode == "empty":
    matched, rows = 0, []
if mode == "truncated":
    matched, rows = len(rows) + 50, (rows * 50)[:50]
print(json.dumps({"data": {"search": {"issueCount": matched, "nodes": rows}}}))
GHSELF
chmod +x "$work/bin/gh"
"$work/bin/gh" >/dev/null 2>&1 </dev/null || :   # a first start can be very slow (DEV-2052)

echo '{"sessions":[],"archived_sessions":[]}' > "$work/allele.json"

# ---- the instance ---------------------------------------------------------------------------
# rd_block "" leaves config.json with NO review_desk block at all, which is the state every
# existing instance is in and the one the silence assertions are about.

# $NOMAP=1 leaves `allele.repo_project_map` EMPTY, which with an empty ledger is the instance
# `review_desk_repos` answers nothing for -- the one where the reading pass probes nothing and
# so reports nothing. DEV-945's recording path still runs on it, which is why it has a test.
instance () {
  rm -rf "$inst"; mkdir -p "$inst/runtime/ledger" "$inst/runtime/watch"
  python3 - "$inst/config.json" "$work/allele.json" "${1:-}" "${2:-}" <<'PY'
import json, os, sys, pathlib
dest, state, block, review = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
cfg = {
  "linear": {"api_key_env": "TEST_NO_SUCH_TOKEN", "mcp_workspace": "ws", "team_key": "ZZ",
             "label_group_id": "g",
             "labels": {"todo": {"id": "L-todo", "name": "Agent - Todo"}},
             "modes": {"implement": {"trigger": "todo", "working": "todo"}}},
  "github": {"login": "devdeveloper", "review_query": "is:pr is:open", "skip_drafts": True},
  "allele": {"state_file": state, "default_project": "p",
             "repo_project_map": {} if os.environ.get("NOMAP") else {"acme/portal": "portal"}},
  "traits": {"review": {"traits": "t", "role": "R"},
             "implement": {"traits": "t", "role": "R"}},
  "limits": {"max_workers": 15, "poll_interval_secs": 300, "watch_interval_secs": 300,
             "watch_max_hours": 1, "reemit_after_secs": 900, "blocked_alert_after_secs": 120,
             "max_lost_retries": 1},
}
if block:
    cfg["review_desk"] = json.loads(block)
if review:
    cfg["review"] = json.loads(review)
dest.write_text(json.dumps(cfg, indent=2))
PY
  : > "$work/rd.calls"; : > "$work/gh.calls"
  echo ok > "$work/rd.mode"
  echo '{"work":[]}' > "$work/rd.work"
  rm -f "$work/rd.work."* "$work/pr."*.json "$work/reviews.json"
  rm -f "$work/rd.brief."*.json "$work/rd.findings."* "$work/rd.state."* "$work/rd.layer2."*
  rm -f "$work/rd.parts"
  rm -f "$work/rd.harvest" "$work/rd.harvest.mode" "$work/rd.draft.mode"
  rm -f "$work/rd.nit" "$work/rd.held"
  # DEV-945's three: the recorded reviews, how `review open` answers, and what GitHub shows.
  rm -f "$work/rd.opens.json" "$work/rd.open.mode" "$work/rd.open.argv" "$work/gh.search"
  rm -f "$work/rd.show.mode" "$work/rd.find.mode" "$work/rd.deleted" "$work/rd.open.oldfor"
  # DEV-962's: which contract the stand-in carries, the out-of-play subcommand's health, whether
  # `started` is offered at all, the stopped clock behind `out_of_play_at`, and the two GitHub
  # fixtures -- the pull request's own file list and what `why_cleared`'s live read answers.
  # Leaking any of these between scenarios is a test passing on the previous one's setup.
  rm -f "$work/rd.contract" "$work/rd.oop.mode" "$work/rd.nostarted" "$work/rd.clock"
  rm -f "$work/files."*.json "$work/cleared."*.json
  # DEV-996's: the requests the poller has recorded, and the health of the verb that records
  # them. Leaking `norequested` forward would make every later scenario meet a build that
  # cannot record a request, which is a test passing on the previous one's setup.
  rm -f "$work/rd.requests.json" "$work/rd.requested.mode"
  # DEV-2106's: the principal's own pull requests.
  rm -f "$work/rd.taken"
  rm -f "$work/world.json" "$work/self.mode" "$work/self.hide" "$work/self.one.fail"
  unset NOMAP 2>/dev/null || true
  echo drafting > "$work/rd.draft.status"
}

D () { python3 "$disp" --instance "$inst" "$@"; }
# hide/show: an absent command, which is a different fact from a broken one. Both halves matter —
# the stand-in goes away AND the PATH narrows to the fakes, or a real install answers instead.
hide () { mv "$work/bin/review-desk" "$work/review-desk.hidden"; PATH="$MINPATH"; export PATH; }
show () { mv "$work/review-desk.hidden" "$work/bin/review-desk"; PATH="$FULLPATH"; export PATH; }
put () { D ledger put "$@" >/dev/null; }
says  () { grep -q -- "$1" "$work/out" && echo yes || echo no; }
count () { grep -c -- "$1" "$work/out" 2>/dev/null || true; }
# session <id> [status]: add a live allele session, so review_desk_live has something to find
session () {
  python3 - "$work/allele.json" "$1" "${2:-Idle}" <<'PY'
import json, sys, pathlib
p = pathlib.Path(sys.argv[1]); s = json.loads(p.read_text())
s["sessions"].append({"id": sys.argv[2], "last_known_status": sys.argv[3],
                      "origin": {"kind": "dispatched"}})
p.write_text(json.dumps(s))
PY
}
no_sessions () { echo '{"sessions":[],"archived_sessions":[]}' > "$work/allele.json"; }

# search_doc <repo> <pr> <head> [title] [draft]: the page of review requests GitHub answers
# with. One row, because what is under test is what the poller does with a request rather than
# how it pages. `title` of `-` is a row with no title at all, which `review open` must then not
# be given a `--title` for.
search_doc () {
  python3 - "$work/gh.search" "$@" <<'PY'
import json, sys, pathlib
dest = pathlib.Path(sys.argv[1])
repo, pr, head = sys.argv[2], int(sys.argv[3]), sys.argv[4]
title = sys.argv[5] if len(sys.argv) > 5 and sys.argv[5] else "Retry failed webhook deliveries"
draft = len(sys.argv) > 6 and sys.argv[6] == "draft"
node = {"number": pr, "title": None if title == "-" else title,
        "url": "https://github.com/%s/pull/%d" % (repo, pr), "isDraft": draft,
        "headRefOid": head, "createdAt": "2026-10-01T00:00:00Z",
        "author": {"login": "someone"}, "repository": {"nameWithOwner": repo}}
dest.write_text(json.dumps({"data": {"search": {"issueCount": 1, "nodes": [node]}}}))
PY
}

# search_pair <repo> <pr1> <head1> <pr2> <head2>: two rows on one page, for the assertions
# about what ONE install answering badly costs the rest of the page.
search_pair () {
  python3 - "$work/gh.search" "$@" <<'PY'
import json, sys, pathlib
dest = pathlib.Path(sys.argv[1])
repo = sys.argv[2]
rows = [(int(sys.argv[3]), sys.argv[4]), (int(sys.argv[5]), sys.argv[6])]
nodes = [{"number": pr, "title": "Retry", "url": "https://github.com/%s/pull/%d" % (repo, pr),
          "isDraft": False, "headRefOid": head, "createdAt": "2026-10-01T00:00:00Z",
          "author": {"login": "someone"}, "repository": {"nameWithOwner": repo}}
         for pr, head in rows]
dest.write_text(json.dumps({"data": {"search": {"issueCount": len(nodes), "nodes": nodes}}}))
PY
}

# search_page <repo> <nodes> <matched>: a FULL page, which is what truncation looks like --
# `issueCount` says there is more work than the query can see. The rows are real requests and
# the loop runs on them; what the poller must not do is commit "nothing is requested".
search_page () {
  python3 - "$work/gh.search" "$@" <<'PY'
import json, sys, pathlib
dest, repo, nodes, matched = pathlib.Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
rows = [{"number": 500 + n, "title": "Request %d" % n, "isDraft": False,
         "url": "https://github.com/%s/pull/%d" % (repo, 500 + n),
         "headRefOid": "sha%d" % (500 + n), "createdAt": "2026-10-01T00:00:00Z",
         "author": {"login": "someone"}, "repository": {"nameWithOwner": repo}}
        for n in range(nodes)]
dest.write_text(json.dumps({"data": {"search": {"issueCount": matched, "nodes": rows}}}))
PY
}

# Every `review open` the stand-in was asked for, one per line, and the whole argv of the last
# one. `rd.calls` is the record; these two are how an assertion reads it.
# Writes only. `review open --help` is the contract probe DEV-962 added -- a READ, which opens
# nothing and spends no round -- and counting it here would make every "how many times was this
# request written to" assertion in this file read one or two higher for a call that writes
# nothing. `probes` counts it separately so "once a tick, not once a request" is assertable.
opens () { grep '^review open ' "$work/rd.calls" 2>/dev/null | grep -vc -- ' --help' || true; }
last_open () { grep '^review open ' "$work/rd.calls" | grep -v -- ' --help' | tail -1; }
probes () { grep -c -- '^review open --help' "$work/rd.calls" 2>/dev/null || true; }
last_oop () { grep '^review out-of-play ' "$work/rd.calls" | tail -1; }
# forget_calls: start the call log again WITHOUT resetting the instance. `instance` truncates it,
# so every count in this file is cumulative over the scenario -- which is what most assertions
# here want. A few need "and nothing more was asked on the NEXT tick", and resetting the whole
# instance would throw away the poll state those ticks are about.
forget_calls () { : > "$work/rd.calls"; }
# marks <prefix>: how many `emitted` markers the poll state holds with that prefix. `emitted` is
# PERSISTED, so a mark nothing prunes is a file that only grows -- which is what this counts.
marks () {
  python3 - "$inst/runtime/poll-state.json" "$1" <<'MARKS'
import json, sys, pathlib
state = json.loads(pathlib.Path(sys.argv[1]).read_text())
print(sum(1 for m in (state.get("emitted") or {}) if m.startswith(sys.argv[2])))
MARKS
}
oops () { grep -c '^review out-of-play ' "$work/rd.calls" 2>/dev/null || true; }
inplays () { grep -c '^review in-play ' "$work/rd.calls" 2>/dev/null || true; }
shows () { grep -c '^review show ' "$work/rd.calls" 2>/dev/null || true; }
finds () { grep -c '^review find ' "$work/rd.calls" 2>/dev/null || true; }

# dismiss <repo> <pr> <reason> / restore <repo> <pr>: the developer's act, which has no command
# line in Review Desk at all -- it is the dashboard's API -- so a test performs it on the
# stand-in's store directly. That absence IS the guarantee the dispatcher cannot do this.
dismiss () {
  python3 - "$work/rd.opens.json" "$@" <<'PY'
import json, sys, pathlib
path = pathlib.Path(sys.argv[1])
store = json.loads(path.read_text())
held = store["%s#%s" % (sys.argv[2], sys.argv[3])]
held["dismissed_at"] = 1791780000
held["dismissed_reason"] = sys.argv[4] if len(sys.argv) > 4 else "the pull request was closed"
path.write_text(json.dumps(store))
PY
}
# preopen <repo> <pr> <head> <id> [session]: a review THIS POLLER never recorded -- one opened
# from the dashboard, or by another instance -- which is the state its first sight of a request
# has to cope with. Written into the store directly because no command of the dispatcher's
# creates one.
preopen () {
  # preopen <repo> <pr> <head> <id> [session] [round] [posted|started]
  python3 - "$work/rd.opens.json" "$@" <<'PY'
import json, sys, pathlib
path = pathlib.Path(sys.argv[1])
store = json.loads(path.read_text()) if path.exists() else {}
session = sys.argv[6] if len(sys.argv) > 6 and sys.argv[6] else None
state = sys.argv[8] if len(sys.argv) > 8 else ""
store["%s#%s" % (sys.argv[2], sys.argv[3])] = {
    "id": int(sys.argv[5]), "head": sys.argv[4], "ledger": None,
    "round": int(sys.argv[7]) if len(sys.argv) > 7 and sys.argv[7] else 1,
    "session": session,
    # `started` is WIDER than a session being linked, which is the whole of DEV-954 -- a round
    # holding a brief and no link is started. `started` as the state argument drives that case:
    # no session, and the store still says somebody has begun.
    "started": bool(session) or state == "started",
    "posted": state == "posted"}
path.write_text(json.dumps(store))
PY
}
# post_round <repo> <pr>: the round has been POSTED, which is what makes the next push a round.
post_round () {
  python3 - "$work/rd.opens.json" "$@" <<'PY'
import json, sys, pathlib
path = pathlib.Path(sys.argv[1])
store = json.loads(path.read_text())
held = store["%s#%s" % (sys.argv[2], sys.argv[3])]
held["posted"], held["started"] = True, True
path.write_text(json.dumps(store))
PY
}
# files_doc <pr> <json-array>: the pull request's own file list, which is what the digest behind
# `--diff-unchanged` is taken over. Writing the SAME array twice is the base-merge shape: the
# commits moved and the pull request's own diff against its base did not.
files_doc () { printf '%s\n' "$2" > "$work/files.$1.json"; }
# contract [pre962]: whether the stand-in review-desk carries DEV-962's contract. No argument
# restores the modern one, which is the default.
contract () {
  if [ "${1:-}" = "pre962" ]; then echo pre962 > "$work/rd.contract"
  else rm -f "$work/rd.contract"; fi
}
# oop_state <repo> <pr>: what the stand-in store holds for out-of-play, as `reason@time`.
oop_state () {
  python3 - "$work/rd.opens.json" "$@" <<'PY'
import json, sys, pathlib
store = json.loads(pathlib.Path(sys.argv[1]).read_text())
held = store.get("%s#%s" % (sys.argv[2], sys.argv[3])) or {}
print("%s@%s" % (held.get("out_of_play"), held.get("out_of_play_at")))
PY
}
# cleared_doc <pr> <state> <draft|ready> [reviewer] [still-asked]: what `gh pr view --json
# state,isDraft,latestReviews,reviewRequests` answers for `why_cleared`, the one live read
# out-of-play rests on. The sixth argument is DEV-996's: a login still on the requested-reviewer
# list, which is positive evidence that nothing was withdrawn.
cleared_doc () {
  python3 - "$work/cleared.$1.json" "$@" <<'PY'
import json, sys, pathlib
dest = pathlib.Path(sys.argv[1])
reviews = [{"author": {"login": sys.argv[5]}, "state": "CHANGES_REQUESTED"}] \
    if len(sys.argv) > 5 and sys.argv[5] else []
# `team` builds a row `still_requested` cannot attribute: a team names no member, and
# `review-requested:@me` matches a team the principal is in. Everything else is a login.
asked = []
if len(sys.argv) > 6 and sys.argv[6]:
    asked = [{"slug": "reviewers"}] if sys.argv[6] == "team" else [{"login": sys.argv[6]}]
dest.write_text(json.dumps({"state": sys.argv[3], "isDraft": sys.argv[4] == "draft",
                            "latestReviews": reviews, "reviewRequests": asked}))
PY
}
# store_round <repo> <pr>: how many rows the stand-in store holds, which round this pull
# request is on, and the head it holds -- the three facts "no round was spent" is made of.
store_round () {
  python3 - "$work/rd.opens.json" "$@" <<'PY'
import json, sys, pathlib
store = json.loads(pathlib.Path(sys.argv[1]).read_text())
held = store.get("%s#%s" % (sys.argv[2], sys.argv[3])) or {}
print("%s %s %s" % (len(store), held.get("round"), held.get("head")))
PY
}

# delete <repo> <pr>: the developer deleting a review that never started, which is the only
# delete Review Desk allows and is also the dashboard's API with no command line.
delete () {
  python3 - "$work/rd.opens.json" "$@" <<'PY'
import json, sys, pathlib
path = pathlib.Path(sys.argv[1])
store = json.loads(path.read_text())
held = store.pop("%s#%s" % (sys.argv[2], sys.argv[3]))
path.write_text(json.dumps(store))
# A tombstone, so `review show` refuses the id it refuses in life. An emptied store would
# otherwise be indistinguishable from one nothing has ever opened.
gone = path.with_name("rd.deleted")
gone.write_text((gone.read_text() if gone.exists() else "") + "%d\n" % held["id"])
PY
}
restore () {
  python3 - "$work/rd.opens.json" "$@" <<'PY'
import json, sys, pathlib
path = pathlib.Path(sys.argv[1])
store = json.loads(path.read_text())
held = store["%s#%s" % (sys.argv[2], sys.argv[3])]
held["dismissed_at"] = None
held["dismissed_reason"] = None
path.write_text(json.dumps(store))
PY
}

# link <repo> <pr> <session>: what a review WORKER does when it starts -- `review link
# --session`. The dispatcher has no business calling it, which is the point: after it, a push
# makes the next round rather than moving the request, and the poller must stop writing.
link () {
  python3 - "$work/rd.opens.json" "$@" <<'PY'
import json, sys, pathlib
path = pathlib.Path(sys.argv[1])
store = json.loads(path.read_text())
held = store["%s#%s" % (sys.argv[2], sys.argv[3])]
held["session"] = sys.argv[4]
# STARTED, because linking a session is one of the five facts Review Desk judges it on. The
# stand-in set only `session` until DEV-962 gave `started` a reader, and a linked round that
# reported itself unstarted had every push routed as work to offer rather than a session to wake.
held["started"] = True
path.write_text(json.dumps(store))
PY
}

# What the poller remembers about one request: the commit recorded, the review, and whether it
# is dismissed. `recorded.<key>.<field>`, or the empty string when there is nothing there.
remembered () {
  python3 - "$inst/runtime/poll-state.json" "$1" "$2" <<'PY'
import json, sys, pathlib
state = json.loads(pathlib.Path(sys.argv[1]).read_text())
print((state.get("recorded") or {}).get(sys.argv[2], {}).get(sys.argv[3], ""))
PY
}
recorded_count () {
  python3 -c 'import json,sys;print(len(json.load(open(sys.argv[1])).get("recorded") or {}))' \
    "$inst/runtime/poll-state.json"
}

# work_doc <kind> <review_id> <repo> <pr> [entered_at] [ledger_id] [note]
work_doc () {
  python3 - "$work/rd.work" "$@" <<'PY'
import json, sys, pathlib
dest = pathlib.Path(sys.argv[1])
kind, rid, repo, pr = sys.argv[2], int(sys.argv[3]), sys.argv[4], int(sys.argv[5])
entered = int(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] else 1791520282
ledger = sys.argv[7] if len(sys.argv) > 7 and sys.argv[7] else None
note = sys.argv[8] if len(sys.argv) > 8 and sys.argv[8] else None
# The last two are the nit ticket's, and they are on every item rather than on the one kind that
# is about them: `work list`'s own `document()` puts them on all thirteen fields' worth, because
# an approved draft can carry a request for a ticket nobody has filed.
dest.write_text(json.dumps({"work": [{
    "kind": kind, "review_id": rid, "repo": repo, "pr": pr, "head_sha": "3f9c2ab", "round": 1,
    "sign_off": None if kind == "review_requested" else "developer",
    "session_id": None, "ledger_id": ledger, "entered_at": entered, "note": note,
    "nit_ticket_status": "requested" if kind == "nits_to_ticket" else "none",
    "nit_ticket_requested_at": entered if kind == "nits_to_ticket" else None}]}))
PY
}

# ---- the Python driver ----------------------------------------------------------------------
# One Poller or Watcher scenario against the source named in $DISP, with `linear` mocked and
# nothing else. $DISP so the negative controls at the bottom can run the same scenarios against
# a reversed copy of the source.

cat > "$work/driver.py" <<'DRIVER'
import importlib.util, json, os, sys

spec = importlib.util.spec_from_file_location("disp_under_test", os.environ["DISP"])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
os.environ["DISPATCHER_INSTANCE"] = os.environ["INST"]
# The one thing no PATH fake can reach. Everything else -- gh, review-desk, allele's state file
# -- runs for real against a stand-in or a temp file.
m.linear = lambda cfg, q, v=None: {"issues": {"nodes": []}}

scenario, rest = sys.argv[1], sys.argv[2:]

if scenario == "poll":
    ticks = int(rest[0]) if rest else 1
    p = m.Poller()
    for i in range(ticks):
        print(json.dumps({"tick": i + 1}))
        p.tick()

elif scenario == "poll_on":
    # A poller that has been running for a while: nothing it sees is start-up backlog.
    p = m.Poller()
    p.first_tick = False
    for _ in range(int(rest[0]) if rest else 1):
        p.tick()

elif scenario == "poll_order":
    # One tick with every emission APPENDED TO THE SAME FILE the stand-in logs its calls to, so
    # "recorded before the request was emitted" is an assertion about one ordered record rather
    # than about two files nobody can interleave. The events still go to stdout, so the usual
    # `says` and `count` assertions work on this scenario too.
    import pathlib
    calls = pathlib.Path(os.environ["RDWORK"]) / "rd.calls"
    spoke = m.emit

    def tee(event, **fields):
        with calls.open("a") as handle:
            handle.write("emit %s\n" % event)
        spoke(event, **fields)

    m.emit = tee
    m.Poller().tick()

elif scenario == "poll_fresh":
    # One tick per PROCESS-equivalent: a new Poller each time, as a host driving `poll --once`
    # on a cadence produces. The rate limit is persisted, so this must still emit once.
    for i in range(int(rest[0])):
        print(json.dumps({"run": i + 1}))
        m.Poller().tick()

elif scenario == "watch":
    w = m.Watcher(rest[0], None, None)
    for i in range(int(rest[1]) if len(rest) > 1 else 1):
        print(json.dumps({"tick": i + 1}))
        w.tick()
    print(json.dumps({"cursor": w.state.get("rd_seen")}))

elif scenario == "watch_reenter":
    # Tick, rewrite the recorded document with a NEW entered_at, tick again. A draft sent back,
    # revised and sent back again is `ready` in between, so the second send-back is a new item.
    w = m.Watcher(rest[0], None, None)
    w.tick()
    import pathlib
    doc = pathlib.Path(os.environ["RDWORK"]) / "rd.work"
    payload = json.loads(doc.read_text())
    payload["work"][0]["entered_at"] = int(payload["work"][0]["entered_at"]) + 90
    doc.write_text(json.dumps(payload))
    print(json.dumps({"tick": 2}))
    w.tick()

elif scenario == "fill_absent":
    # `init`'s reconciliation, without `init`: cmd_init needs Linear auth to mint labels, and the
    # behaviour under test is one function over two dicts. The section defaults to `review_desk`,
    # so the calls written before `review` existed read exactly as they did.
    section = rest[1] if len(rest) > 1 else "review_desk"
    template = json.loads((m.CODE_DIR / "config.example.json").read_text())[section]
    existing = json.loads(rest[0])
    added = m.fill_absent(section, existing, template)
    print(json.dumps({"added": sorted(added), "result": existing}))

elif scenario == "watch_interval":
    # The real instance config, with `limits` overridden by the second argument when given, so
    # the default path and a configured one are the same call.
    cfg = m.load_config()
    if len(rest) > 1 and rest[1]:
        cfg["limits"].update(json.loads(rest[1]))
    print(m.watch_interval(cfg, {"draft_status": rest[0]} if rest[0] else {}))

elif scenario == "full_due":
    # `last_full` as a number of seconds ago, so "a pass is due again" is testable without one.
    import time as clock
    print(json.dumps(m.full_pass_due(clock.time() - float(rest[0]), m.load_config())))

elif scenario == "watch_sleep":
    # One real tick, then the interval `cmd_watch` would sleep after it: the two halves joined.
    w = m.Watcher(rest[0], None, None)
    w.tick(full=(rest[1] != "fast") if len(rest) > 1 else True)
    print(json.dumps({"draft_status": w.state.get("draft_status"),
                      "interval": m.watch_interval(m.load_config(), w.state)}))

elif scenario == "rd_run":
    # `review_desk_run`'s new `timeout`, against the stand-in's `slow` harvest.
    state, _, detail = m.review_desk_run(m.review_desk_cfg(m.load_config()), *rest[1:],
                                         timeout=int(rest[0]))
    print(json.dumps({"state": state, "detail": detail}))

elif scenario == "kinds":
    # The three tuples, so the crossing below is against the source rather than against a grep.
    print(json.dumps({"kinds": list(m.REVIEW_DESK_KINDS),
                      "ignored": list(m.REVIEW_DESK_IGNORED_KINDS),
                      "watch": list(m.REVIEW_DESK_WATCH_KINDS)}))

elif scenario == "cfg":
    print(json.dumps(m.review_desk_cfg(json.loads(rest[0]))))

elif scenario == "review_cfg":
    print(json.dumps(m.review_cfg(json.loads(rest[0]))))

else:
    sys.exit("unknown scenario " + scenario)
DRIVER

run () {
  src=$1; scenario=$2; shift 2
  set +e
  DISP="$src" INST="$inst" python3 "$work/driver.py" "$scenario" "$@" >"$work/out" 2>"$work/err"
  c=$?
  set -e
  echo "$c"
}

# ---- helpers more than one part uses --------------------------------------------------------
# age_marker <mark> [secs]: push one `due()` marker that far into the past, 100000s by default.
# The clock, rather than a sleep: an interval is a number this test should not have to wait out.
# The seconds matter for the rotation case below, where two marks must differ in age.
age_marker () {
  # A marker that is not there is counted as a FAILURE rather than raised. It used to raise a
  # KeyError, which under `set -e` took the whole harness down -- including its tally -- so a
  # mistyped or not-yet-set mark read as "the suite stopped" rather than as one bad assertion.
  python3 -c "
import json, pathlib, sys
p = pathlib.Path(sys.argv[1]); s = json.loads(p.read_text())
if sys.argv[2] not in s['emitted']:
    sys.exit('no such marker')
s['emitted'][sys.argv[2]] -= int(sys.argv[3])
p.write_text(json.dumps(s))" "$inst/runtime/poll-state.json" "$1" "${2:-100000}" 2>/dev/null \
    || { fail=$((fail + 1)); printf '  FAIL  %-60s %s\n' "age_marker found no such marker" "$1"; }
}

worker_md="$root/skills/dispatcher/workers/review.md"
skill_md="$root/skills/dispatcher/SKILL.md"
# desk_rc: one stand-in call, for its exit code.
desk_rc () { set +e; review-desk "$@" > "$work/out" 2>"$work/err"; echo $?; set -e; }

# placed <expr> [source]: one question about the three tuples, as the source under test holds them.
placed () { run "${2:-$disp}" kinds > /dev/null; python3 -c "
import json
d = json.load(open('$work/out'))
print($1)"; }

# The pull request's own diff, as `gh api .../pulls/N/files` serves it -- the THREE-dot diff
# against the merge base, which is why merging the base in leaves it identical. Two different
# ones, so "the diff changed" and "the diff did not" are both drivable.
DIFF_ONE='[{"filename":"src/retry.py","status":"modified","patch":"@@ -1,2 +1,2 @@\n-was\n+is\n"}]'
DIFF_TWO='[{"filename":"src/retry.py","status":"modified","patch":"@@ -1,3 +1,3 @@\n-was\n+other\n"},{"filename":"src/queue.py","status":"added","patch":"@@ -0,0 +1 @@\n+new\n"}]'

# `finish`: the last line of every part. Its exit code is the part's. A part that ends without
# it fails, by the trap at the top: its failures would otherwise be printed and not counted.
finish () {
  finished=yes
  printf '\n%d passed, %d failed\n' "$pass" "$fail"
  [ "$fail" -eq 0 ]
}

# =============================================================================================
printf '\nThis file runs every assertion it contains\n'
# `$source` is this file and the part that read it in, so both are checked in every part.
cat "$root/scripts/lib-review-desk.sh" "$0" > "$work/source.sh"
source="$work/source.sh"
# **First, because the failure it guards can swallow whatever follows it.** A `printf` heading
# that loses its closing quote is still valid shell -- `sh -n` passes -- and the lines after it
# are taken as string content and PRINTED rather than run. It has happened three times in this
# file's history: once hiding 2 assertions and once about 37, including the end-to-end filing
# loop, while the suite went on reporting "0 failed". Running first does not make the guard
# unloseable -- several hundred lines of quote-bearing shell still precede it -- but it does put
# it ahead of every assertion it is guarding.
#
# **What it catches is one shape**: a `printf` whose opening quote is there and whose closing
# one is not, single- or double-quoted, indented or not. A lost OPENING quote swallows just as
# well and is not caught; neither is an unbalanced quote in any other command. The shape checked
# is the shape that has actually occurred here, three times.
ok "no heading in this harness is missing its quote"   "$(grep -c "^[[:space:]]*printf '[^']*$" "$source")" 0
ok "  nor a double-quoted one"                         "$(grep -c "^[[:space:]]*printf \"[^\"]*$" "$source")" 0
sed "s/^printf '\\\\nThis file runs every assertion it contains\\\\n'\$/printf '\\\\nThis file runs every assertion it contains\\\\n/" \
    "$source" > "$work/noquote.sh"
ok "  and the reversal of one is caught"               "$(grep -c "^[[:space:]]*printf '[^']*$" "$work/noquote.sh")" 1
# Indented, which the anchor this replaced could not see and which this file has five live
# instances of. The first version of THIS control named a line the file does not contain, so it
# matched nothing and counted 0 either way -- the third no-information check found in this
# change, and the one that was written while fixing the other two.
cp "$source" "$work/noquote2.sh"
printf '  printf "\\nbroken\\n\n' >> "$work/noquote2.sh"
printf '  printf %s\\nalso broken\\n\n' "'" >> "$work/noquote2.sh"
ok "the indented reversal added two headings"          "$(diff "$source" "$work/noquote2.sh" | grep -c '^>')" 2
ok "  and both are caught, either quote"               "$(( $(grep -c "^[[:space:]]*printf '[^']*$" "$work/noquote2.sh") + $(grep -c "^[[:space:]]*printf \"[^\"]*$" "$work/noquote2.sh") ))" 2

