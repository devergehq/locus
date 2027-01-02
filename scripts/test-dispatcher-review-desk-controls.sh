#!/bin/sh
# Review Desk and the dispatcher: negative controls, and the run against a real Review Desk.
# One of six parts; the stand-ins and helpers are in lib-review-desk.sh.
. "$(dirname -- "$0")/lib-review-desk.sh"

# =============================================================================================
printf '\nNegative controls -- reverse each guard and require these tests to fail\n'
# Without these, every assertion above could be passing for a reason unrelated to the behaviour.
# Each substitution is counted rather than assumed: a sed that matched nothing would turn a
# control into a second copy of the test it is controlling.

sed 's/^        if held and not self\.cannot_be_told(kind, key, entry):$/        if False:  # LIVENESS REVERSED/' \
    "$disp" > "$work/nolive.py"
ok "the liveness reversal changed one line"            "$(grep -c 'LIVENESS REVERSED' "$work/nolive.py")" 1
instance '{"mode":"auto"}'
work_doc draft_approved 5 acme/portal 416 1791520400 gh-portal-416
put gh-portal-416 mode=review status=active repo=acme/portal number=416 session_id=live-1 --by test
session live-1
rc=$(run "$work/nolive.py" poll 1)
ok "no liveness: a live session gets a second one"     "$(count '"event": "review_desk_resume"')" 1
no_sessions
# The fifth kind through the same reversal. Its own assertion passed on a reused instance
# whatever liveness said, which is why this one is here and not only the `draft_approved` above.
instance '{"mode":"auto"}'
work_doc nits_to_ticket 9 acme/portal 418 1791520400 gh-portal-418
put gh-portal-418 mode=review status=active repo=acme/portal number=418 session_id=live-8 --by test
session live-8
rc=$(run "$work/nolive.py" poll 1)
ok "  and so does a live session holding a nits_to_ticket" "$(count '"event": "review_desk_resume"')" 1
no_sessions

sed 's/^        if not self\.due(f"review_desk|{kind}|{rid}|{item\.get(.entered_at.)}", every):$/        if False:  # RATE LIMIT REVERSED/' \
    "$disp" > "$work/norate.py"
ok "the rate-limit reversal changed one line"          "$(grep -c 'RATE LIMIT REVERSED' "$work/norate.py")" 1
instance '{"mode":"auto"}'
work_doc review_requested 1 acme/portal 412
rc=$(run "$work/norate.py" poll 3)
ok "no rate limit: three ticks dispatch three times"   "$(count '"event": "review_desk_requested"')" 3

sed 's/^            if ident in seen:$/            if False:  # CURSOR REVERSED/' \
    "$disp" > "$work/nocursor.py"
ok "the cursor reversal changed one line"              "$(grep -c 'CURSOR REVERSED' "$work/nocursor.py")" 1
instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=active review_desk_id=7 --by test
work_doc draft_approved 7 acme/portal 412
rc=$(run "$work/nocursor.py" watch gh-portal-412 3)
ok "no cursor: three ticks emit three times"           "$(count '"event": "draft_approved"')" 3

# The control that did not exist when this field list was wrong, and would have caught it. The
# first version asked `gh pr view --json state,merged`; `merged` is the REST API's field and not
# one `gh pr view` has, so every call raised and `pr_state` was null for every item -- a merged
# pull request was never skipped. Restore the old field list and the skip must break.
sed 's/"--json", "state")$/"--json", "state,merged")/' "$disp" > "$work/oldfield.py"
ok "the field-list reversal changed one line"          "$(grep -c '"--json", "state,merged")' "$work/oldfield.py")" 1
instance '{"mode":"auto"}'
work_doc review_requested 1 acme/portal 412
echo '{"state":"MERGED"}' > "$work/pr.412.json"
rc=$(run "$work/oldfield.py" poll 1)
ok "old field list: a MERGED pull request is NOT skipped" "$(count '"event": "review_desk_requested"')" 1
ok "  and it reports a state it could not establish"   "$(says '"pr_state": null')" yes

# The four controls for DEV-934. The gap this ticket closes was a tuple with four names in it,
# which is the cheapest possible thing to get wrong and the cheapest possible thing to assert
# without actually asserting -- so each half of the fix is shown failing.

sed 's/^        if kind not in REVIEW_DESK_KINDS:$/        if False:  # KIND GUARD REVERSED/' \
    "$disp" > "$work/nokind.py"
ok "the kind-guard reversal changed one line"          "$(grep -c 'KIND GUARD REVERSED' "$work/nokind.py")" 1
instance '{"mode":"auto"}'
work_doc rubric_settled 11 acme/portal 420
rc=$(run "$work/nokind.py" poll 1)
ok "no kind guard: an unknown kind is dispatched"      "$(count '"event": "review_desk_resume"')" 1
ok "  as work nobody knows what to do with"            "$(says '"kind": "rubric_settled"')" yes

sed 's/^        if not self\.due(f"review_desk|unknown_kind|{kind}", every):$/        if False:  # UNKNOWN RATE LIMIT REVERSED/' \
    "$disp" > "$work/noloud.py"
ok "the unknown rate-limit reversal changed one line"  "$(grep -c 'UNKNOWN RATE LIMIT REVERSED' "$work/noloud.py")" 1
instance '{"mode":"auto"}'
work_doc rubric_settled 11 acme/portal 420
rc=$(run "$work/noloud.py" poll 3)
ok "no rate limit: three ticks say it three times"     "$(count '"event": "review_desk_unknown_kind"')" 3

# The crossing's own teeth. Take the fifth kind back out and the contract assertion must say so
# -- otherwise it is a list compared against itself, which is the shape CLAUDE.md names: a check
# whose passing carries no information.
sed 's/^                     "nits_to_ticket")$/                     )  # FIFTH KIND REMOVED/' \
    "$disp" > "$work/nofifth.py"
ok "the fifth-kind reversal changed one line"          "$(grep -c 'FIFTH KIND REMOVED' "$work/nofifth.py")" 1
ok "a kind the contract lists and this file drops is caught" \
   "$(placed "json.dumps(sorted(d['kinds'] + d['ignored']))" "$work/nofifth.py")" \
   '["brief_settled", "draft_approved", "draft_sent_back", "fresh_session_requested", "review_requested"]'
# And the half the crossing cannot see, which is what the relay tests are for: a kind in
# REVIEW_DESK_KINDS and not in REVIEW_DESK_WATCH_KINDS is placed and reaches no session.
sed 's/^REVIEW_DESK_WATCH_KINDS = ("brief_settled", "draft_sent_back", "draft_approved",$/REVIEW_DESK_WATCH_KINDS = ("brief_settled", "draft_sent_back", "draft_approved",  # RELAY REVERSED/' \
    "$disp" > "$work/nowatch.py"
sed -i.bak 's/^                           "nits_to_ticket")$/                           )/' "$work/nowatch.py"
rm -f "$work/nowatch.py.bak"
ok "the relay reversal changed one line"               "$(grep -c 'RELAY REVERSED' "$work/nowatch.py")" 1
ok "  and dropped the fifth from the relay list"       "$(placed "json.dumps(sorted(set(d['kinds']) - set(d['watch'])))" "$work/nowatch.py")" \
   '["fresh_session_requested", "nits_to_ticket", "review_requested"]'
instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=active review_desk_id=7 --by test
work_doc nits_to_ticket 7 acme/portal 412 1791520400
rc=$(run "$work/nowatch.py" watch gh-portal-412 1)
ok "no relay: the session that owns the review is told nothing" "$(count '"event": "nits_to_ticket"')" 0

sed 's/^        if state in PR_CLOSED and kind != "nits_to_ticket":$/        if state in PR_CLOSED:  # MERGE EXEMPTION REVERSED/' \
    "$disp" > "$work/nomerged.py"
ok "the merge-exemption reversal changed one line"     "$(grep -c 'MERGE EXEMPTION REVERSED' "$work/nomerged.py")" 1
instance '{"mode":"auto"}'
work_doc nits_to_ticket 9 acme/portal 418 1791520400 gh-portal-418
echo '{"state":"MERGED"}' > "$work/pr.418.json"
rc=$(run "$work/nomerged.py" poll 1)
ok "no exemption: a merged pull request loses the ticket" "$(count review_desk)" 0

sed 's/^        if kind != "nits_to_ticket" or entry\.get("status") not in WORKER_ARMED:$/        if True:  # DEAF SESSION REVERSED/' \
    "$disp" > "$work/nodeaf.py"
ok "the deaf-session reversal changed one line"        "$(grep -c 'DEAF SESSION REVERSED' "$work/nodeaf.py")" 1
instance '{"mode":"auto"}'
work_doc nits_to_ticket 9 acme/portal 418 1791520400 gh-portal-418
put gh-portal-418 mode=review status=done repo=acme/portal number=418 session_id=live-7 --not-ready closed --by test
no_sessions
session live-7
echo '{"pr_status":"merged","pr":{"repo":"acme/portal","number":418}}' \
  > "$inst/runtime/watch/gh-portal-418.json"
echo '{"state":"MERGED"}' > "$work/pr.418.json"
rc=$(run "$work/nodeaf.py" poll 1)
ok "no bypass: a shut watcher still owns the ticket"   "$(count review_desk)" 0
no_sessions

# The ABSENT-CURSOR half on its own. The reversal above turns the whole condition off, so it
# says nothing about which way a missing cursor is read -- and reading it the wrong way is the
# defect this commit exists to fix.
sed 's/^        if not isinstance(cursor, dict) or not cursor:$/        if False:  # ABSENT CURSOR REVERSED/' \
    "$disp" > "$work/nocursor2.py"
ok "the absent-cursor reversal changed one line"       "$(grep -c 'ABSENT CURSOR REVERSED' "$work/nocursor2.py")" 1
instance '{"mode":"auto"}'
work_doc nits_to_ticket 9 acme/portal 418 1791520400 gh-portal-418
put gh-portal-418 mode=review status=done repo=acme/portal number=418 session_id=live-7 --not-ready closed --by test
no_sessions
session live-7
echo '{"state":"MERGED"}' > "$work/pr.418.json"
rc=$(run "$work/nocursor2.py" poll 1)
ok "read as 'not yet': a deleted cursor loses the ticket" "$(count review_desk)" 0
# And the same reversal on a cursor that is not an object, which is where it raises.
instance '{"mode":"auto"}'
work_doc nits_to_ticket 9 acme/portal 418 1791520400 gh-portal-418
put gh-portal-418 mode=review status=done repo=acme/portal number=418 session_id=live-7 --not-ready closed --by test
no_sessions
session live-7
echo '[]' > "$inst/runtime/watch/gh-portal-418.json"
echo '{"state":"MERGED"}' > "$work/pr.418.json"
rc=$(run "$work/nocursor2.py" poll 1)
ok "  and a half-written one raises inside the tick"   "$(count '"event": "error"')" 1
no_sessions

# The last line of the gate, which nothing above reverses: a cursor that EXISTS and has not
# concluded must keep the item, and an unconditional yes would hand every one of them away.
sed 's/^        return cursor\.get("pr_status") in PR_CLOSED$/        return True  # CURSOR TEST REVERSED/' \
    "$disp" > "$work/nocursortest.py"
ok "the cursor-test reversal changed one line"         "$(grep -c 'CURSOR TEST REVERSED' "$work/nocursortest.py")" 1
instance '{"mode":"auto"}'
work_doc nits_to_ticket 9 acme/portal 418 1791520400 gh-portal-418
put gh-portal-418 mode=review status=done repo=acme/portal number=418 session_id=live-7 --not-ready closed --by test
no_sessions
session live-7
echo '{"pr_status":"open","pr":{"repo":"acme/portal","number":418}}' \
  > "$inst/runtime/watch/gh-portal-418.json"
rc=$(run "$work/nocursortest.py" poll 1)
ok "no cursor test: a listening watcher loses the item" "$(count '"event": "review_desk_resume"')" 1
no_sessions

# The KIND half on its own, which the reversal above cannot isolate: it turns the whole
# condition off, where this deletes only the test that keeps the bypass to one kind.
sed 's/^        if kind != "nits_to_ticket" or entry\.get("status") not in WORKER_ARMED:$/        if entry.get("status") not in WORKER_ARMED:  # KIND HALF REMOVED/' \
    "$disp" > "$work/nokindhalf.py"
ok "the kind-half reversal changed one line"           "$(grep -c 'KIND HALF REMOVED' "$work/nokindhalf.py")" 1
instance '{"mode":"auto"}'
work_doc draft_approved 9 acme/portal 418 1791520400 gh-portal-418
put gh-portal-418 mode=review status=done repo=acme/portal number=418 session_id=live-7 --not-ready closed --by test
no_sessions
session live-7
echo '{"pr_status":"merged","pr":{"repo":"acme/portal","number":418}}' \
  > "$inst/runtime/watch/gh-portal-418.json"
echo '{"state":"OPEN"}' > "$work/pr.418.json"
rc=$(run "$work/nokindhalf.py" poll 1)
ok "no kind half: draft_approved takes the bypass too" "$(count '"event": "review_desk_resume"')" 1
no_sessions

printf '\n  DEV-945: recording on sight, and the three guards it needs\n'

sed 's/^        if kind == "review_requested" and self\.request_spoken_for(key, entry, item):$/        if False:  # SPOKEN FOR REVERSED/' \
    "$disp" > "$work/nospoken.py"
ok "the whole-guard reversal changed one line"         "$(grep -c 'SPOKEN FOR REVERSED' "$work/nospoken.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
rc=$(run "$work/nospoken.py" poll 1)
ok "no guard: one request reaches the Dispatcher twice" "$(( $(count '"event": "review_request"') + $(count '"event": "review_desk_requested"') ))" 2

sed 's/^        if requested_key(key) in self\.requested and entry\.get("status") in REDISPATCHABLE:$/        if False:  # TICK TEST REVERSED/' \
    "$disp" > "$work/notick.py"
ok "the this-tick reversal changed one line"           "$(grep -c 'TICK TEST REVERSED' "$work/notick.py")" 1
# With a ledger entry, so the no-such-entry guard cannot pass this one for it.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 --by test
rc=$(run "$work/notick.py" poll 1)
ok "  without it Review Desk offers it again"          "$(count '"event": "review_desk_requested"')" 1

sed 's/^        if entry\.get("status") in DECIDED:$/        if False:  # SKIP TEST REVERSED/' \
    "$disp" > "$work/noskip.py"
ok "the skip reversal changed one line"                "$(grep -c 'SKIP TEST REVERSED' "$work/noskip.py")" 1
# GitHub silent, so the this-tick guard cannot pass this one for it.
instance '{"mode":"auto"}'
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
put gh-portal-412 mode=review status=skipped repo=acme/portal number=412 --by principal
rc=$(run "$work/noskip.py" poll 1)
ok "  without it a human skip is overridden"           "$(count '"event": "review_desk_requested"')" 1

sed 's/^        return bool(item\.get("ledger_id")) and not entry$/        return False  # ORPHAN TEST REVERSED/' \
    "$disp" > "$work/noorphan.py"
ok "the no-such-entry reversal changed one line"       "$(grep -c 'ORPHAN TEST REVERSED' "$work/noorphan.py")" 1
instance '{"mode":"auto"}'
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
rc=$(run "$work/noorphan.py" poll 1)
ok "  without it a withdrawn request is dispatched"    "$(count '"event": "review_desk_requested"')" 1

sed 's/^                   and not same_commit(held\.get("head"), head))$/                   and True)  # MARK REVERSED/' \
    "$disp" > "$work/nomark.py"
ok "the mark reversal changed one line"                "$(grep -c 'MARK REVERSED' "$work/nomark.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/nomark.py" poll 3)
ok "no mark: three ticks record the same request thrice" "$(opens)" 3

# **The gate this used to reverse is gone, and DEV-962 removed it deliberately.** It was
# `if recording and status not in ALIVE:` -- the poller stayed out of a live session's review
# entirely -- and a push to a live, unposted review is now exactly what the poller has to tell
# Review Desk about. What remains of the rule is narrower and still load-bearing: the DISMISSAL
# READ stays out of a live session's review, because a dismissal is a reason not to dispatch and
# a key a live session holds is not a candidate for dispatch whatever the developer did. That is
# the `not alive` in the read branch, and this is its control.
sed 's/^        elif rid is not None and not alive and not self\.read_stopped and self\.due(asked, every):$/        elif rid is not None and not self.read_stopped and self.due(asked, every):  # ALIVE READ REVERSED/' \
    "$disp" > "$work/noalive.py"
ok "the live-session read reversal changed one line"   "$(grep -c 'ALIVE READ REVERSED' "$work/noalive.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
put gh-portal-412 mode=review status=active repo=acme/portal number=412 session_id=live-9 review_desk_id=7 --by test
session live-9
rc=$(run "$disp" poll 1)
ok "a live session's review is not read for a dismissal" "$(shows)" 0
rc=$(run "$work/noalive.py" poll 1)
ok "  without the gate it is read behind the session"  "$(shows)" 1
no_sessions

sed 's/^            self\.record_stopped = True$/            pass  # STOP REVERSED/' \
    "$disp" > "$work/nostop.py"
ok "the stop-once reversal changed every line of it"  "$(grep -c 'STOP REVERSED' "$work/nostop.py")" 5
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo broken > "$work/rd.open.mode"
rc=$(run "$work/nostop.py" poll 1)
ok "  without it a broken install is asked per request" "$(opens)" 2

sed 's/^            state, payload, detail = review_desk_run(rd, \*facts, "--json")$/            pass  # RETRY REMOVED/' \
    "$disp" > "$work/noretry.py"
ok "the retry reversal changed one line"               "$(grep -c 'RETRY REMOVED' "$work/noretry.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo oldledger > "$work/rd.open.mode"
rc=$(run "$work/noretry.py" poll 1)
ok "  without it an older Review Desk records nothing" "$(recorded_count)" 0

printf '\n  DEV-945: and the dismissal that stops a dispatch\n'

sed 's/^                if status not in ALIVE and self\.dismissed_request(rd, key, repo, pr):$/                if False:  # DISMISSAL IGNORED/' \
    "$disp" > "$work/nodismiss.py"
ok "the dismissal reversal changed one line"           "$(grep -c 'DISMISSAL IGNORED' "$work/nodismiss.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
dismiss acme/portal 412 "closed unmerged"
# The re-emission clock as well, or this control would pass for the wrong reason: the request
# was emitted on the tick above, and that alone keeps it quiet for fifteen minutes.
age_marker 'gh-portal-412|review_request'
rc=$(run "$work/nodismiss.py" poll 1)
ok "  without it a dismissed review is dispatched"     "$(count '"event": "review_request"')" 1
ok "  and nothing says why it should not have been"    "$(count '"event": "review_dismissed"')" 0

sed 's/^        elif rid is not None and not alive and not self\.read_stopped and self\.due(asked, every):$/        elif False:  # DISMISSAL NEVER READ/' \
    "$disp" > "$work/noread.py"
ok "the re-read reversal changed one line"             "$(grep -c 'DISMISSAL NEVER READ' "$work/noread.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/noread.py" poll 1)
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$work/noread.py" poll 1)
ok "  without it a dismissal on the same commit is missed" "$(count '"event": "review_dismissed"')" 0

sed 's/^            self\.state\["once"\]\.pop(mark, None)$/            pass  # MARK KEPT/' \
    "$disp" > "$work/nounmark.py"
ok "the clear-on-restore reversal changed one line"    "$(grep -c 'MARK KEPT' "$work/nounmark.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/nounmark.py" poll 1)
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$work/nounmark.py" poll 1)
restore acme/portal 412
age_marker 'review_desk|dismissal|gh-portal-412'
rc=$(run "$work/nounmark.py" poll 1)
dismiss acme/portal 412 "closed again"
age_marker 'review_desk|dismissal|gh-portal-412'
rc=$(run "$work/nounmark.py" poll 1)
ok "  without it a second dismissal is never said"     "$(count '"event": "review_dismissed"')" 0

# =============================================================================================
printf '\nAgainst the real Review Desk, when one is given\n'
# `REVIEW_DESK_BIN=/path/to/review-desk sh scripts/test-dispatcher-review-desk.sh` runs the
# poller against the real binary on its own temporary database. It is the only thing in this
# file that can say the stand-in above tells the truth, and it is OPT-IN for the reason the
# header gives: nothing here may need a built binary, or this harness stops running in CI.
#
# What it does NOT do: touch `~/.review-desk`, serve anything on a port, or ask GitHub for
# anything. `REVIEW_DESK_DB` is a file under $work, and the dismissal is written with `sqlite3`
# because a dismissal has no command line at all -- it is the dashboard's API, which is the
# whole of why no session can perform one.
#
# One noise to expect and not to read as a failure: `harvest` is real here too, and the real
# harvest asks GitHub through `gh`, which is a stand-in that answers its calls with nothing it
# understands. The assertions below are about the recording, the guard and the dismissal, and
# the harvest's own notice is counted separately so it is named rather than ignored.

if [ -z "${REVIEW_DESK_BIN:-}" ]; then
  printf '  skipped -- set REVIEW_DESK_BIN=/path/to/review-desk to run this section\n'
elif [ ! -x "${REVIEW_DESK_BIN}" ]; then
  fail=$((fail + 1)); printf '  FAIL  REVIEW_DESK_BIN is not executable: %s\n' "$REVIEW_DESK_BIN"
elif ! "${REVIEW_DESK_BIN}" review open --help 2>/dev/null | grep -q -- '--ledger'; then
  # **The section asserts DEV-945's own half, so it needs a Review Desk that has it.** `--ledger`
  # is the probe because it landed with the rest of it -- the move, the dismissal field -- in
  # review-desk 0e0bf1b, so a build without the flag fails four of these assertions by being
  # older rather than by anything being wrong. Said once, rather than four confusing failures:
  # a developer pointing this at the binary on their PATH is the likeliest way to meet it, and
  # that binary is usually whatever was last built next door.
  printf '  skipped -- %s predates DEV-945 (no `--ledger` on `review open`)\n' "$REVIEW_DESK_BIN"
else
  real=$(python3 -c 'import json,sys;print(json.dumps({"mode":"auto","command":sys.argv[1]}))' \
    "$REVIEW_DESK_BIN")
  printf '  %s\n' "$("$REVIEW_DESK_BIN" --version)"
  export REVIEW_DESK_DB="$work/real.db"
  rm -f "$REVIEW_DESK_DB"

  instance "$real"
  search_doc acme/portal 412 sha412 "Retry failed webhook deliveries"
  rc=$(run "$disp" poll 1)
  ok "a real Review Desk records the request"            "$rc" 0
  ok "  the review it opened is remembered"              "$(remembered gh-portal-412 review)" 1
  ok "  on the commit GitHub showed"                     "$(remembered gh-portal-412 head)" sha412
  ok "  and it is not dismissed"                          "$(remembered gh-portal-412 dismissed)" False
  ok "  the request is emitted once"                      "$(count '"event": "review_request"')" 1
  real_work () { "$REVIEW_DESK_BIN" work list --repo acme/portal --json; }
  ok "  the real work list calls it review_requested"     "$(real_work | python3 -c 'import json,sys;w=json.load(sys.stdin)["work"];print(len(w) and w[0]["kind"])')" review_requested
  ok "  carrying the ledger entry it was given"           "$(real_work | python3 -c 'import json,sys;print(json.load(sys.stdin)["work"][0]["ledger_id"])')" gh-portal-412
  ok "  and the Review Desk pass does not offer it again" "$(count '"event": "review_desk_requested"')" 0

  # The same request on a new commit: ONE review, moved, and still one item on the real list.
  search_doc acme/portal 412 sha999 "Retry failed webhook deliveries"
  rc=$(run "$disp" poll 1)
  ok "a push moves the real review"                       "$(real_work | python3 -c 'import json,sys;w=json.load(sys.stdin)["work"];print("%d %s %s" % (len(w), w[0]["head_sha"], w[0]["round"]))')" "1 sha999 1"
  ok "  which the poller remembers"                       "$(remembered gh-portal-412 head)" sha999

  # **The round rule, against the real store.** `review link --session` is the worker's own
  # command and the thing that makes a request "started"; after it, `review open` on a new commit
  # is the next ROUND, which `work list` would offer as a request of its own. So the poller must
  # stop writing, and this is the sequence that proves it does.
  put gh-portal-412 mode=review status=active repo=acme/portal number=412 session_id=sess-real
  "$REVIEW_DESK_BIN" review link --review 1 --session sess-real --json > /dev/null
  search_doc acme/portal 412 sha777 "Retry failed webhook deliveries"
  age_marker 'gh-portal-412|review_request'
  rc=$(run "$disp" poll 1)
  ok "a push after a session is linked opens no round"   "$(real_work | python3 -c 'import json,sys;w=json.load(sys.stdin)["work"];print("%d %s %s" % (len(w), w[0]["round"], w[0]["head_sha"]))')" "1 1 sha999"
  ok "  and the review it dispatched for is the one kept" "$(remembered gh-portal-412 review)" 1

  # **Dismissed, in the only way there is: the record, not a command.** On its own pull request
  # and its own instance, so none of the state above can answer for it. The review's id is read
  # back from what the poller remembered rather than assumed, because the round rule above means
  # ids are not positions.
  instance "$real"
  search_doc acme/portal 611 head611 "A scheduled export keeps its context"
  rc=$(run "$disp" poll 1)
  ok "a second request is recorded on its own review"     "$(count '"event": "review_request"')" 1
  dismissed_id=$(remembered gh-portal-611 review)
  # Guarded, because a review-desk without migration 16 has no such column and `set -eu` would
  # take the remaining assertions and the summary line down with the statement -- a developer
  # who set REVIEW_DESK_BIN would get a truncated report rather than the failures this section
  # promises. Skipped loudly instead.
  has_dismissal=$(sqlite3 "$REVIEW_DESK_DB" "PRAGMA table_info(reviews);" | grep -c dismissed_at || true)
  if [ "$has_dismissal" -eq 0 ]; then
    printf '  skipped -- this review-desk has no dismissal column (migration 16)\n'
  else
  sqlite3 "$REVIEW_DESK_DB" "UPDATE reviews SET dismissed_at = 1791780000, dismissed_reason = 'the pull request was closed unmerged' WHERE id = $dismissed_id;"
  ok "  a dismissed review leaves the real work list"     "$("$REVIEW_DESK_BIN" work list --repo acme/portal --json | python3 -c 'import json,sys;print(len([w for w in json.load(sys.stdin)["work"] if w["pr"] == 611]))')" 0
  age_marker 'gh-portal-611|review_request'
  rc=$(run "$disp" poll 1)
  ok "  the poller reads the dismissal"                   "$(remembered gh-portal-611 dismissed)" True
  ok "  dispatches nothing"                               "$(count '"event": "review_request"')" 0
  ok "  and says so once, with the reason"                "$(count 'the pull request was closed unmerged')" 1

  # Restored, the same way. A dismissal is a decision and so is taking it back.
  sqlite3 "$REVIEW_DESK_DB" "UPDATE reviews SET dismissed_at = NULL, dismissed_reason = NULL WHERE id = $dismissed_id;"
  age_marker 'review_desk|dismissal|gh-portal-611'
  age_marker 'gh-portal-611|review_request'
  rc=$(run "$disp" poll 1)
  ok "a restored review is dispatched again"              "$(count '"event": "review_request"')" 1
  ok "  and is no longer remembered as dismissed"         "$(remembered gh-portal-611 dismissed)" False
  fi

  # ---- DEV-962, against the real binary ----------------------------------------------------
  # **The contract probe, read off a real `review open --help`.** Everything in the DEV-962
  # section above is driven through the stand-in, so this is the one place that can say the
  # stand-in's two builds are both real shapes rather than two of my assumptions.
  if "$REVIEW_DESK_BIN" review open --help 2>/dev/null | grep -q -- '--diff-unchanged'; then
    instance "$real"
    export REVIEW_DESK_DB="$work/real962.db"
    rm -f "$REVIEW_DESK_DB"
    files_doc 412 "$DIFF_ONE"
    search_doc acme/portal 412 sha412 "Retry failed webhook deliveries"
    rc=$(run "$disp" poll 1)
    rid=$(remembered gh-portal-412 review)
    "$REVIEW_DESK_BIN" review link --review "$rid" --session sess-real962 --json > /dev/null
    files_doc 412 "$DIFF_TWO"
    search_doc acme/portal 412 sha777 "Retry failed webhook deliveries"
    rc=$(run "$disp" poll 1)
    real_find () { "$REVIEW_DESK_BIN" review find --repo acme/portal --pr 412 --json; }
    ok "a real Review Desk moves an unposted round"      "$(real_find | python3 -c 'import json,sys;r=json.load(sys.stdin)["reviews"];print("%d %s %s" % (len(r), r[0]["round"], r[0]["head_sha"]))')" "1 1 sha777"
    ok "  and the poller wakes the session on it"        "$(count '"event": "review_head_moved"')" 1
    ok "  offering a round to nobody"                    "$(count '"event": "review_request"')" 0
    # The base branch arriving, against the real store: the file list is unchanged, so the
    # poller asserts it and the real binary leaves the head where it was.
    search_doc acme/portal 412 sha888 "Retry failed webhook deliveries"
    rc=$(run "$disp" poll 1)
    ok "a real base-only push leaves the head alone"     "$(real_find | python3 -c 'import json,sys;print(json.load(sys.stdin)["reviews"][0]["head_sha"])')" sha777
    ok "  and wakes nobody"                              "$(count review_head_moved)" 0
    # Out of play, against the real store, and back again.
    cleared_doc 412 OPEN draft
    search_doc acme/portal 999 shaother "Something else"
    rc=$(run "$disp" poll 1)
    ok "a real review goes out of play as a draft"       "$(real_find | python3 -c 'import json,sys;print(json.load(sys.stdin)["reviews"][0]["out_of_play"])')" draft
    ok "  and leaves the real work list"                 "$("$REVIEW_DESK_BIN" work list --repo acme/portal --json | python3 -c 'import json,sys;print(len([w for w in json.load(sys.stdin)["work"] if w["pr"] == 412]))')" 0
    cleared_doc 412 OPEN ready
    search_doc acme/portal 412 sha888 "Retry failed webhook deliveries"
    rc=$(run "$disp" poll 1)
    ok "a real review comes back in play"                "$(real_find | python3 -c 'import json,sys;print(json.load(sys.stdin)["reviews"][0]["out_of_play"])')" None
    ok "  on the round it was on"                        "$(real_find | python3 -c 'import json,sys;print(json.load(sys.stdin)["reviews"][0]["round"])')" 1
    export REVIEW_DESK_DB="$work/real.db"
  else
    # **Loud, and it asserts the FALLBACK rather than skipping in silence.** A build without the
    # flag is the legacy path, and the whole house rule about it is that it degrades to today's
    # behaviour and says so once -- so a real one is the best possible witness for exactly that.
    printf '  skipped -- %s predates DEV-962 (no `--diff-unchanged` on `review open`);\n' \
      "$REVIEW_DESK_BIN"
    printf '             asserting the FALLBACK against it instead\n'
    # The LEDGER carries the session, which is what the Dispatcher writes at claim time -- and
    # on a build with no `started` it is the only witness the poller has. With it, the legacy
    # guard holds and nothing is written.
    instance "$real"
    export REVIEW_DESK_DB="$work/real962.db"
    rm -f "$REVIEW_DESK_DB"
    search_doc acme/portal 412 sha412 "Retry failed webhook deliveries"
    rc=$(run "$disp" poll 1)
    # **Said on the FIRST tick that probes**, which is the tick that first has something to
    # write -- not on the tick the guard then stops. Asserted here rather than after the push,
    # because the rate limit is doing its job by then and `count` reads one run's output.
    ok "the real older build is reported, as broken"     "$(count 'predates DEV-962')" 1
    ok "  naming the flag that is missing"               "$(says 'has no .--diff-unchanged.')" yes
    ok "  and saying nothing is blocked"                 "$(says 'Nothing is blocked')" yes
    rid=$(remembered gh-portal-412 review)
    "$REVIEW_DESK_BIN" review link --review "$rid" --session sess-real962 --json > /dev/null
    put gh-portal-412 mode=review status=active repo=acme/portal number=412 \
      session_id=sess-real962 --by dispatcher
    search_doc acme/portal 412 sha777 "Retry failed webhook deliveries"
    age_marker 'gh-portal-412|review_request'
    rc=$(run "$disp" poll 1)
    ok "a real older build is not written to on a push"  "$("$REVIEW_DESK_BIN" review find --repo acme/portal --pr 412 --json | python3 -c 'import json,sys;r=json.load(sys.stdin)["reviews"];print("%d %s" % (len(r), r[0]["round"]))')" "1 1"
    ok "  and the fallback is not said twice"            "$(count 'predates DEV-962')" 0
    ok "  and nothing is blocked by it"                  "$rc" 0
    # **One gap stays open on such a build, and it is DEV-954's own.** A review linked by a
    # session this instance has no ledger entry for -- one started from the dashboard -- is
    # started, and a build with no `started` has nothing on its row that says so. The poller
    # learns the session from its 15-minute `review show`, so the window is one re-read wide,
    # and closing it needs the field. Measured here rather than claimed: drop the ledger entry
    # and the same push DOES reach the store.
    instance "$real"
    rm -f "$REVIEW_DESK_DB"
    search_doc acme/portal 611 head611 "A scheduled export keeps its context"
    rc=$(run "$disp" poll 1)
    rid=$(remembered gh-portal-611 review)
    "$REVIEW_DESK_BIN" review link --review "$rid" --session sess-dash962 --json > /dev/null
    search_doc acme/portal 611 head777 "A scheduled export keeps its context"
    age_marker 'gh-portal-611|review_request'
    rc=$(run "$disp" poll 1)
    ok "  a dashboard-linked one on an old build is not" "$("$REVIEW_DESK_BIN" review find --repo acme/portal --pr 611 --json | python3 -c 'import json,sys;print(json.load(sys.stdin)["reviews"][0]["round"])')" 2
    # **DEV-954 against the real binary**, which the installed 0.1.0 CAN answer: `--session`
    # landed in review-desk #44, before DEV-962, so the first open links the session in one call.
    # `-gt 0` rather than a count: clap prints a flag in its usage line as well as its options
    # list on some builds, and the claim is that the flag exists.
    instance "$real"
    rm -f "$REVIEW_DESK_DB"
    ok "the real binary takes --session on review open"  "$([ "$("$REVIEW_DESK_BIN" review open --help | grep -c -- '--session')" -gt 0 ] && echo yes || echo no)" yes
    ok "  and sets session_id from that one call"        "$("$REVIEW_DESK_BIN" review open --repo acme/portal --pr 412 --head sha412 --session sess-first --json | python3 -c 'import json,sys;print(json.load(sys.stdin)["review"]["session_id"])')" sess-first
    export REVIEW_DESK_DB="$work/real.db"
  fi

  # Nothing this harness ran could have dismissed, restored or deleted anything: the binary has
  # no such command. Asserted against the real one's own help rather than claimed.
  set +e
  "$REVIEW_DESK_BIN" review dismiss --review 1 > "$work/noway" 2>&1; code=$?
  set -e
  # Exit 1: review-desk remaps clap's usage exit to its own "understood and refused", which
  # is the same door a `--ledger` an older build has never heard of comes back through.
  ok "the real binary has no \`review dismiss\`"            "$code" 1
  ok "  and says so as a usage error"                     "$(grep -c 'unrecognized subcommand' "$work/noway")" 1

  export REVIEW_DESK_DB="$work/test.db"
fi

sed 's|^    return (a or "")\.strip()\.lower() == (b or "")\.strip()\.lower()$|    return a == b  # COMMIT COMPARED RAW|' \
    "$disp" > "$work/noheadq.py"
ok "the commit-comparison reversal changed one line"   "$(grep -c 'COMMIT COMPARED RAW' "$work/noheadq.py")" 1
instance '{"mode":"auto"}'
preopen acme/portal 412 sha412upper 7
search_doc acme/portal 412 SHA412UPPER Retry
rc=$(run "$work/noheadq.py" poll 3)
# ONE write, not one per tick, and the difference is worth the sentence: the record holds
# GitHub's spelling after a write, so the raw comparison agrees from the second tick on. The
# review that raised this expected a write per tick for ever; measured, it is a single spurious
# write per request whose looked-up commit is spelled differently. Still a write nobody asked
# for, on a row this path works hard not to touch.
ok "  without it a spelling difference buys one write" "$(opens)" 1

# The test moved into `review_desk_missing` when DEV-962 gave it a third caller, so the
# reversal is one line in one place rather than three inline `startswith`es -- which makes this
# control stronger than it was: it now reverses the question for `out-of-play` and `in-play` as
# well, where reading any refusal as "gone" would stop them saying anything at all.
sed 's/^    return (detail or "")\.startswith(REVIEW_DESK_MISSING_REFUSAL)$/    return True  # ANY REFUSAL FORGETS/' \
    "$disp" > "$work/nomissinggate.py"
ok "the gone-review reversal changed one line"         "$(grep -c 'ANY REFUSAL FORGETS' "$work/nomissinggate.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/nomissinggate.py" poll 1)
echo locked > "$work/rd.show.mode"
rc=$(run "$work/nomissinggate.py" poll 2)
ok "  without it any refusal forgets the record"       "$(finds)" 2

sed 's/^    return str(key)\.lower()$/    return str(key)  # CASE KEPT/' "$disp" > "$work/nocase.py"
ok "the key-case reversal changed one line"            "$(grep -c 'CASE KEPT' "$work/nocase.py")" 1
instance '{"mode":"auto"}'
search_doc Acme/Portal 412 sha412 Retry
work_doc review_requested 11 acme/portal 412
rc=$(run "$work/nocase.py" poll 1)
ok "  without it a capital letter buys a second event" "$(count '"event": "review_desk_requested"')" 1

sed 's/^                self\.state\["emitted"\]\.pop(asked, None)$/                pass  # WINDOW SPENT/' \
    "$disp" > "$work/nowindow.py"
ok "the spent-window reversal changed one line"        "$(grep -c 'WINDOW SPENT' "$work/nowindow.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/nowindow.py" poll 1)
echo broken > "$work/rd.show.mode"
rc=$(run "$work/nowindow.py" poll 1)
echo ok > "$work/rd.show.mode"
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$work/nowindow.py" poll 1)
ok "  without it the dismissal waits out the interval" "$(remembered gh-portal-412 dismissed)" False

sed -e 's/^                                  if k in present or v\.get("dismissed") or v\.get("closed")$/                                  if k in present}  # DISMISSAL PRUNED/' \
    -e 's/^                                  or v\.get("out_of_play")}$//' \
    "$disp" > "$work/noprunekeep.py"
ok "the keep-a-dismissal reversal changed one line"    "$(grep -c 'DISMISSAL PRUNED' "$work/noprunekeep.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/noprunekeep.py" poll 1)
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$work/noprunekeep.py" poll 1)
rm -f "$work/gh.search"
rc=$(run "$work/noprunekeep.py" poll 2)
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/noprunekeep.py" poll 1)
ok "  without it a dismissed review is looked up again" "$(finds)" 2

sed 's/^            if self\.due(f"review_desk|record_refused|{repo}", every):$/            if self.due(f"review_desk|record_refused|{detail[:60]}", every):  # PER REQUEST/' \
    "$disp" > "$work/noperrepo.py"
ok "the per-repository reversal changed one line"      "$(grep -c 'PER REQUEST' "$work/noperrepo.py")" 1
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo refused > "$work/rd.open.mode"
rc=$(run "$work/noperrepo.py" poll 1)
ok "  without it one cause is reported per request"    "$(count '"event": "review_desk_unavailable"')" 2

sed 's/^                self\.read_stopped = True$/                pass  # READ STOP REMOVED/' \
    "$disp" > "$work/noreadstop.py"
ok "the ask-once-a-tick reversal changed its lines"    "$(grep -c 'READ STOP REMOVED' "$work/noreadstop.py")" 5
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
rc=$(run "$work/noreadstop.py" poll 1)
echo oldshow > "$work/rd.show.mode"
rc=$(run "$work/noreadstop.py" poll 1)
ok "  without it a build is asked once per request"    "$(shows)" 2

sed 's/^    return bool(entry\.get("session_id")) or bool(held\.get("session"))$/    return bool(held.get("session"))  # LEDGER SESSION IGNORED/' \
    "$disp" > "$work/noledgersession.py"
ok "the ledger-session reversal changed one line"      "$(grep -c 'LEDGER SESSION IGNORED' "$work/noledgersession.py")" 1
# **Its harm changed with DEV-962 and the control changed with it.** A push to an unposted
# round no longer spends one whatever this reads, so "it opens round 2" is no longer the thing
# at stake. What is at stake is the ROUTING: a session the Dispatcher has claimed but that has
# not yet run `review link --session` leaves `session_id` on this instance's ledger and nothing
# on the review, so a build offering no `started` has the ledger as its only witness. Read
# without it, the move is OFFERED -- a second worker for a review that already has one, which is
# the one thing item 5 forbids.
# `lost`, not `active`: the status has to be one the emission speaks for, or the control measures
# silence instead of the offer. `lost` is REDISPATCHABLE and still carries the `session_id` the
# Dispatcher wrote at claim time, which is exactly the fact under test.
instance '{"mode":"auto"}'
touch "$work/rd.nostarted"
preopen acme/portal 412 sha412 7
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 session_id=live-7 \
  review_desk_id=7 --by dispatcher
search_doc acme/portal 412 sha999 Retry
rc=$(run "$disp" poll 1)
ok "the ledger's own session makes the move a wake"    "$(count '"event": "review_head_moved"')" 1
ok "  and offers it to nobody"                         "$(count '"event": "review_request"')" 0
instance '{"mode":"auto"}'
touch "$work/rd.nostarted"
preopen acme/portal 412 sha412 7
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 session_id=live-7 \
  review_desk_id=7 --by dispatcher
search_doc acme/portal 412 sha999 Retry
rc=$(run "$work/noledgersession.py" poll 1)
ok "  without it the move is offered to a second worker" "$(count '"event": "review_request"')" 1
ok "  and nobody is woken for it"                      "$(count review_head_moved)" 0
rm -f "$work/rd.nostarted"

sed 's/^        writing = (looked and not self\.record_stopped and not held\.get("dismissed")$/        writing = (looked and not self.record_stopped  # DISMISSAL WRITTEN TO/' \
    "$disp" > "$work/nodismisswrite.py"
ok "the leave-a-dismissal-alone reversal changed one line" "$(grep -c 'DISMISSAL WRITTEN TO' "$work/nodismisswrite.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/nodismisswrite.py" poll 1)
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$work/nodismisswrite.py" poll 1)
search_doc acme/portal 412 sha999 Retry
rc=$(run "$work/nodismisswrite.py" poll 1)
ok "  without it every push writes to a dismissed row" "$(opens)" 2

sed 's/^        for call, (state, detail, repo) in sorted(self\.record_broken\.items()):$/        for call, (state, detail, repo) in []:  # NO VOICE AT ALL/' \
    "$disp" > "$work/novoice.py"
ok "the one-voice reversal changed one line"           "$(grep -c 'NO VOICE AT ALL' "$work/novoice.py")" 1
NOMAP=1 instance '{"mode":"on"}'
search_doc acme/portal 412 sha412 Retry
echo broken > "$work/rd.mode"
rc=$(run "$work/novoice.py" poll 1)
ok "  without it a broken install says nothing at all" "$(count review_desk_unavailable)" 0

sed 's/^    if not isinstance(payload, dict):$/    if False:  # TYPE CHECK REMOVED/' \
    "$disp" > "$work/notype.py"
ok "the type-check reversal changed one line"          "$(grep -c 'TYPE CHECK REMOVED' "$work/notype.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo notobject > "$work/rd.open.mode"
rc=$(run "$work/notype.py" poll 1)
ok "  without it the whole GitHub pass throws"         "$(count '"event": "error"')" 1
ok "  and no review request is emitted at all"         "$(count '"event": "review_request"')" 0

sed 's/^    return bool(entry\.get("session_id")) or bool(held\.get("session"))$/    return bool(entry.get("session_id"))  # SESSION IGNORED/' \
    "$disp" > "$work/nosession.py"
ok "the linked-session reversal changed one line"      "$(grep -c 'SESSION IGNORED' "$work/nosession.py")" 1
# **Its harm changed with DEV-962.** A push no longer spends a round whatever this reads, so
# what is at stake is the ROUTING: the session Review Desk reports on the review is the only
# witness for a review opened from the dashboard, or one a session linked itself to without this
# dispatcher claiming it. Read without it, the move is offered as work rather than relayed --
# a second worker on a review that already has one.
instance '{"mode":"auto"}'
touch "$work/rd.nostarted"
preopen acme/portal 412 sha412 7 dead-1
search_doc acme/portal 412 sha999 Retry
rc=$(run "$disp" poll 1)
ok "the review's own session makes the move a wake"    "$(count '"event": "review_head_moved"')" 1
instance '{"mode":"auto"}'
touch "$work/rd.nostarted"
preopen acme/portal 412 sha412 7 dead-1
search_doc acme/portal 412 sha999 Retry
rc=$(run "$work/nosession.py" poll 1)
ok "  without it the move is offered to a second worker" "$(count '"event": "review_request"')" 1
rm -f "$work/rd.nostarted"

sed 's/^        self\.record_unreachable(rd, every)$/        pass  # NOTICE AFTER THE RETURN/' \
    "$disp" > "$work/nountrusted.py"
# TWO lines now: the notice is said again after the clearance sweep, because the out-of-play
# writes live there and the first call runs before the untrusted early return. Reversing both is
# equivalent for THIS control -- a truncated page returns before the second call ever runs, so
# the only one that could report on such a tick is the first -- and pinning two rather than one
# is what stops the `sed` silently matching neither after the next edit.
ok "the truncation reversal changed its lines"         "$(grep -c 'NOTICE AFTER THE RETURN' "$work/nountrusted.py")" 2
NOMAP=1 instance '{"mode":"on"}'
search_page acme/portal 50 60
echo broken > "$work/rd.mode"
rc=$(run "$work/nountrusted.py" poll 1)
ok "  without it a truncated page reports nothing"     "$(count review_desk_unavailable)" 0

sed 's/^        for call, (state, detail, repo) in sorted(self\.record_broken\.items()):$/        for call, (state, detail, repo) in ([] if review_desk_repos(cfg, ledger) else sorted(self.record_broken.items())):  # DEFERRED TO THE READER/' \
    "$disp" > "$work/nosplit.py"
ok "the split-health reversal changed one line"        "$(grep -c 'DEFERRED TO THE READER' "$work/nosplit.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo broken > "$work/rd.open.mode"
rc=$(run "$work/nosplit.py" poll 1)
ok "  without it a broken write is never reported"     "$(count review_desk_unavailable)" 0

sed 's/^        rid = review_id(held\.get("review")) or review_id(entry\.get("review_desk_id"))$/        rid = review_id(held.get("review"))  # LEDGER ID IGNORED/' \
    "$disp" > "$work/noledgerid.py"
ok "the ledger-id reversal changed one line"           "$(grep -c 'LEDGER ID IGNORED' "$work/noledgerid.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 session_id=dead-9 review_desk_id=11 --by worker
rc=$(run "$work/noledgerid.py" poll 1)
ok "  without it such a review is never read"          "$(shows)" 0

sed 's/^            self\.record_stopped = True$/            pass  # UNREADABLE NOT STOPPED/' \
    "$disp" > "$work/nounreadablestop.py"
ok "the unreadable-answer reversal changed its lines"  "$(grep -c 'UNREADABLE NOT STOPPED' "$work/nounreadablestop.py")" 5
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo notobject > "$work/rd.open.mode"
rc=$(run "$work/nounreadablestop.py" poll 1)
ok "  without it one tick writes once per request"     "$(opens)" 2

sed 's/^            self\.read_stopped = True$/            pass  # READ UNREADABLE NOT STOPPED/' \
    "$disp" > "$work/noreadbroken.py"
ok "the unreadable-read reversal changed its lines"    "$(grep -c 'READ UNREADABLE NOT STOPPED' "$work/noreadbroken.py")" 2
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
rc=$(run "$work/noreadbroken.py" poll 1)
echo notobject > "$work/rd.show.mode"
rc=$(run "$work/noreadbroken.py" poll 1)
ok "  without it one tick reads once per request"      "$(shows)" 2

sed 's/^        if not held and not self\.look_stopped and not self\.record_stopped:$/        if False:  # LOOK SKIPPED/' "$disp" > "$work/nolook.py"
ok "the look-first reversal changed one line"          "$(grep -c 'LOOK SKIPPED' "$work/nolook.py")" 1
# **What a blind first write costs changed with DEV-962, and the look is narrower for it.** It
# used to spend a round; an unposted round now moves instead, and `review open`'s own answer
# carries `session_id` and `started` -- so the ROUTING no longer needs the look either. What is
# left is the one thing a write cannot undo: a review the developer has DISMISSED. The look is
# what reads the dismissal before the first write, and a write moves `last_activity_at` on a row
# somebody deliberately took out of play, which is the harm this file keeps arranging to avoid.
instance '{"mode":"auto"}'
preopen acme/portal 412 oldhead 7
dismiss acme/portal 412 "closed unmerged"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "the look keeps the first write off a dismissed row" "$(opens)" 0
ok "  and says why nothing was dispatched"             "$(count '"event": "review_dismissed"')" 1
instance '{"mode":"auto"}'
preopen acme/portal 412 oldhead 7
dismiss acme/portal 412 "closed unmerged"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/nolook.py" poll 1)
ok "  without it the first sight of one writes to it"  "$(opens)" 1

sed 's/^            self\.read_stopped = True$/            self.read_stopped = True; self.record_stopped = True  # READ STOPS WRITES/' \
    "$disp" > "$work/noreadsplit.py"
ok "the read-stops-writes reversal changed its lines"  "$(grep -c 'READ STOPS WRITES' "$work/noreadsplit.py")" 2
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/noreadsplit.py" poll 1)
echo broken > "$work/rd.show.mode"
search_pair acme/portal 412 sha412 413 sha413
rc=$(run "$work/noreadsplit.py" poll 1)
ok "  without it a broken read loses a new request"    "$(remembered gh-portal-413 head)" ""

sed 's/^            self\.look_stopped = True$/            self.record_stopped = True  # LOOK FAILURE STOPS EVERYTHING/' \
    "$disp" > "$work/nolookdegrade.py"
ok "the degrade-the-look reversal changed one line"    "$(grep -c 'LOOK FAILURE STOPS EVERYTHING' "$work/nolookdegrade.py")" 1
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo oldfind > "$work/rd.find.mode"
rc=$(run "$work/nolookdegrade.py" poll 1)
ok "  without it such a build records nothing at all"  "$(opens)" 0

sed 's/^                if self\.due("review_desk|read_unsupported", every):$/                if False:  # READ UNSUPPORTED UNSAID/' \
    "$disp" > "$work/nosayread.py"
ok "the say-it reversal changed one line"              "$(grep -c 'READ UNSUPPORTED UNSAID' "$work/nosayread.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/nosayread.py" poll 1)
echo oldshow > "$work/rd.show.mode"
rc=$(run "$work/nosayread.py" poll 1)
ok "  without it a build that cannot read is silent"   "$(count review_desk_unavailable)" 0

sed 's|^    return (repo or "")\.strip()\.lower()$|    return repo  # REPO AS HANDED|' \
    "$disp" > "$work/norepocase.py"
ok "the canonical-repository reversal changed one line" "$(grep -c 'REPO AS HANDED' "$work/norepocase.py")" 1
instance '{"mode":"auto"}'
preopen acme/portal 412 oldhead 7 sess-dash
dismiss acme/portal 412 "closed unmerged"
search_doc Acme/Portal 412 Retry
rc=$(run "$work/norepocase.py" poll 1)
ok "  without it the look answers nothing and writes"  "$(opens)" 1
# And the write is blind in the way the control above describes: a mixed-case slug makes the
# look answer "no review here" about a row the store does hold.
#
# **The dismissal is still SAID, and that is the measurement rather than a hole in the control.**
# `review open`'s own answer carries `dismissed_at`, so the poller learns the dismissal from the
# write it should not have made -- one write too late. The write is therefore the whole of the
# harm and `opens` above is the whole of the assertion; a second one about the notice would be
# asserting something that is true either way.
ok "  and says so only after writing to it"           "$(count '"event": "review_dismissed"')" 1

sed 's/^                self.state\["review_backlog"\]\.append(key)$/                pass  # BACKLOG AFTER THE DISMISSAL/' \
    "$disp" > "$work/nobacklog.py"
# ONE line. `linear_triggers` appends to the same list, but from inside an `if backlog:` whose
# body is indented differently, so this pattern reaches only the review path -- which is the
# one under test. Pinning the count is what stops the sed quietly matching neither.
ok "the backlog-order reversal changed one line"      "$(grep -c 'BACKLOG AFTER THE DISMISSAL' "$work/nobacklog.py")" 1
instance '{"mode":"auto"}'
preopen acme/portal 412 sha412 7
dismiss acme/portal 412 "closed unmerged"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$work/nobacklog.py" poll 1)
restore acme/portal 412
age_marker 'review_desk|dismissal|gh-portal-412'
rc=$(run "$work/nobacklog.py" poll 1)
ok "  without it a restored request auto-dispatches"   "$(says '"backlog": false')" yes

sed 's/^                   and not (held\.get("old") and held\.get("head"))$/                   and True  # OLD BUILD FOLLOWS THE HEAD/' \
    "$disp" > "$work/noold.py"
ok "the old-build reversal changed one line"           "$(grep -c 'OLD BUILD FOLLOWS THE HEAD' "$work/noold.py")" 1
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo oldledger > "$work/rd.open.mode"
rc=$(run "$work/noold.py" poll 1)
search_doc acme/portal 412 sha999 Retry
rc=$(run "$work/noold.py" poll 1)
ok "  without it a push opens a second review"         "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 2

sed 's/^        if not head:$/        if self.record_stopped or not head:  # WRITE FAILURE STOPS THE READ/' \
    "$disp" > "$work/nosplitread.py"
ok "the stop-the-read reversal changed one line"       "$(grep -c 'WRITE FAILURE STOPS THE READ' "$work/nosplitread.py")" 1
# The recorded key comes SECOND on the page, which is the ordering that shows it: the flag is
# set by the new request's look, and everything after it in the loop is what gets cancelled.
instance '{"mode":"auto"}'
search_doc acme/portal 413 sha413 Retry
rc=$(run "$work/nosplitread.py" poll 1)
dismiss acme/portal 413 "closed unmerged"
search_pair acme/portal 412 sha412 413 sha413
echo notobject > "$work/rd.find.mode"
rc=$(run "$work/nosplitread.py" poll 1)
ok "  without it one new request kills every read"     "$(shows)" 0

sed 's/^        self\.record_old = False  # per key, and the comment above says why$/        pass  # OLD LEAKS ACROSS KEYS/' \
    "$disp" > "$work/noperkeyold.py"
ok "the per-key reversal changed one line"             "$(grep -c 'OLD LEAKS ACROSS KEYS' "$work/noperkeyold.py")" 1
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo oldledger > "$work/rd.open.mode"
echo 412 > "$work/rd.open.oldfor"
rc=$(run "$work/noperkeyold.py" poll 1)
ok "  without it the flag leaks onto another key"      "$(remembered gh-portal-413 old)" True

# `return None, None`, not a bare `return`: `record_request` hands back `(action, previous)`
# since DEV-962, so a bare one would make the caller's unpacking a TypeError and this control
# would measure a crash rather than the degradation it is about.
sed 's/^                looked = False$/                return None, None  # LOOK FAILURE RETURNS/' \
    "$disp" > "$work/nolooked.py"
ok "the look-failed reversal changed one line"         "$(grep -c 'LOOK FAILURE RETURNS' "$work/nolooked.py")" 1
instance '{"mode":"auto"}'
preopen acme/portal 412 sha412 7
dismiss acme/portal 412 "closed unmerged"
search_doc acme/portal 412 sha999 Retry
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 review_desk_id=7 --by worker
echo notobject > "$work/rd.find.mode"
rc=$(run "$work/nolooked.py" poll 1)
ok "  without it that key's dismissal is never read"   "$(shows)" 0
ok "  and a dismissed review is dispatched"            "$(count '"event": "review_request"')" 1

sed 's|^                      head if writing else (held\.get("head") or review\.get("head_sha") or head),$|                      head if writing else (held.get("head") or head),  # GITHUB HEAD ON A READ|' \
    "$disp" > "$work/noreadhead.py"
ok "the read-commit reversal changed one line"         "$(grep -c 'GITHUB HEAD ON A READ' "$work/noreadhead.py")" 1
instance '{"mode":"auto"}'
preopen acme/portal 412 sha412 7
search_doc acme/portal 412 sha999 Retry
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 review_desk_id=7 --by worker
echo notobject > "$work/rd.find.mode"
rc=$(run "$work/noreadhead.py" poll 1)
ok "  without it the record claims GitHub's commit"    "$(remembered gh-portal-412 head)" sha999

finish
