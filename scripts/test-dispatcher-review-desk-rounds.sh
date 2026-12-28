#!/bin/sh
# Review Desk and the dispatcher: a round is a posted review, and out of play (DEV-962, DEV-981).
# One of six parts; the stand-ins and helpers are in lib-review-desk.sh.
. "$(dirname -- "$0")/lib-review-desk.sh"

# =============================================================================================
printf '\nDEV-962 -- a round is a posted review\n'
# Review Desk and this poller opened a new round whenever commits arrived on a started review,
# posted or not: the maintainer's queue showed one pull request twice, round 1 and round 2 "changes
# since your last review", though they had never posted round 1 -- and the only new commits were
# the author merging the base branch in. Another reached round 4 unposted before it merged.
#
# The model, as they decided it: **a round is a POSTED review.** Before a post, new commits move
# the same round's head and the session already on it updates its draft in place. Commits that
# only bring the base branch in change nothing at all.
#
# Everything below is driven through the stand-in, whose `review open` now models the contract
# review-desk's own author measured on 13 October 2026: `action`, `--diff-unchanged`, `started`
# on the open's own answer, and an out-of-play that a created round INHERITS. The real binary at
# the bottom of this file skips these loudly until a build carrying the contract is installed.


printf '\n  shape A: round 1 unposted, and then the base branch arrives\n'
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 "Retry failed webhook deliveries"
rc=$(run "$disp" poll 1)
ok "the request is recorded as round 1"                "$(store_round acme/portal 412)" "1 1 sha412"
ok "  and is offered for dispatch"                     "$(count '"event": "review_request"')" 1
ok "  nothing is woken, there being nobody on it"      "$(count review_head_moved)" 0
ok "  and the contract was probed once, as a read"     "$(probes)" 1
ok "  which is not counted as a write"                 "$(opens)" 1

# A session picks it up and begins. From here the round is STARTED, which is what makes the
# next push a wake rather than an offer.
put gh-portal-412 mode=review status=active repo=acme/portal number=412 \
  session_id=sess-a session_name="Review #412" review_desk_id=1 --by dispatcher
session sess-a
"$work/bin/review-desk" review link --review 1 --session sess-a --json > /dev/null 2>&1 || true
python3 - "$work/rd.opens.json" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1]); s = json.loads(p.read_text())
s["acme/portal#412"].update({"session": "sess-a", "started": True})
p.write_text(json.dumps(s))
PY

# The author pushes a real change. ONE row, still round 1, the head moved, and the session that
# holds it is woken -- the whole of item 5.
files_doc 412 "$DIFF_TWO"
search_doc acme/portal 412 sha777 "Retry failed webhook deliveries"
rc=$(run "$disp" poll 1)
ok "a push before a post moves the head"               "$(store_round acme/portal 412)" "1 1 sha777"
ok "  so no round is spent"                            "$(count '"event": "review_request"')" 0
ok "  and the session on it is woken once"             "$(count '"event": "review_head_moved"')" 1
ok "  naming the commit it moved from"                 "$(says '"previous": "sha412"')" yes
ok "  and the one it moved to"                         "$(says '"current": "sha777"')" yes
ok "  and the round, which did not change"             "$(says '"round": 1')" yes
ok "  and the review, which is the same review"        "$(says '"review_desk_id": 1')" yes
ok "  and that the session is there to be woken"       "$(says '"session_live": true')" yes
ok "  naming it, so the Dispatcher can message it"     "$(says '"session_id": "sess-a"')" yes
ok "  and no --diff-unchanged was claimed"             "$(last_open | grep -c -- --diff-unchanged || true)" 0

# Said once per move, not once per tick. A wake repeated every fifteen minutes is a worker
# re-reading the same delta every fifteen minutes.
forget_calls
rc=$(run "$disp" poll 2)
ok "the same push is not said again"                   "$(count '"event": "review_head_moved"')" 0
ok "  and nothing is written for it"                   "$(opens)" 0

# **And now the base branch arrives.** The commits moved; the pull request's own diff against
# its base did not -- the file list is byte-identical. Item 6: nothing in Review Desk changes
# and nobody is woken.
search_doc acme/portal 412 sha888 "Retry failed webhook deliveries"
rc=$(run "$disp" poll 1)
ok "a base-branch merge claims the diff is unchanged"  "$(last_open | grep -c -- --diff-unchanged)" 1
ok "  so the head does not move"                       "$(store_round acme/portal 412)" "1 1 sha777"
ok "  and nobody is woken"                             "$(count review_head_moved)" 0
ok "  and nothing is offered"                          "$(count '"event": "review_request"')" 0
ok "  and the store records it as base-only"           "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"].get("base_only"))' "$work/rd.opens.json")" 1

# A second base merge on top of it is the same answer, and still one row.
search_doc acme/portal 412 sha999 "Retry failed webhook deliveries"
rc=$(run "$disp" poll 1)
ok "a second base merge changes nothing either"        "$(store_round acme/portal 412)" "1 1 sha777"
ok "  and still wakes nobody"                          "$(count review_head_moved)" 0

printf '\n  shape B: four pushes before a post are one round, not four\n'
# The shape that reached round 4 unposted before its pull request merged. Four real pushes --
# the diff changes every time, so nothing here is the base-merge case -- and the answer is one
# review on round 1 with four moves, where it used to be four rows.
instance '{"mode":"auto"}'
put gh-portal-568 mode=review status=active repo=acme/portal number=568 \
  session_id=sess-b session_name="Review #568" --by dispatcher
session sess-b
files_doc 568 "$DIFF_ONE"
search_doc acme/portal 568 head1 "A scheduled export keeps its context"
rc=$(run "$disp" poll 1)
python3 - "$work/rd.opens.json" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1]); s = json.loads(p.read_text())
s["acme/portal#568"].update({"session": "sess-b", "started": True})
p.write_text(json.dumps(s))
PY
moves=0
for h in head2 head3 head4; do
  files_doc 568 "$(printf '[{"filename":"src/export.py","status":"modified","patch":"%s"}]' "$h")"
  search_doc acme/portal 568 "$h" "A scheduled export keeps its context"
  rc=$(run "$disp" poll 1)
  moves=$((moves + $(count '"event": "review_head_moved"')))
done
ok "four pushes leave ONE review"                      "$(store_round acme/portal 568)" "1 1 head4"
ok "  on round 1, not round 4"                         "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#568"]["round"])' "$work/rd.opens.json")" 1
ok "  with one wake per push"                          "$moves" 3
ok "  and no round offered for any of them"            "$(count '"event": "review_request"')" 0

printf '\n  after a post, the next push IS the next round\n'
# The one case DEV-962 leaves exactly as it was. A round is a posted review, so commits after a
# post are a new round and reach the Dispatcher as work.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
preopen acme/portal 412 sha412 1 "" 1 posted
search_doc acme/portal 412 sha777 "Retry failed webhook deliveries"
rc=$(run "$disp" poll 1)
ok "a push after a post opens round 2"                 "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 2
ok "  and is offered for dispatch, not woken"          "$(count '"event": "review_request"')" 1
ok "  with nothing woken"                              "$(count review_head_moved)" 0
# And a base-only push after a post is still nothing, which is what the ticket's table says in
# both of its columns.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
preopen acme/portal 412 sha412 1 "" 1 posted
search_doc acme/portal 412 sha412 "Retry failed webhook deliveries"
rc=$(run "$disp" poll 1)
search_doc acme/portal 412 sha888 "Retry failed webhook deliveries"
rc=$(run "$disp" poll 1)
ok "a base-only push after a post opens no round"      "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 1

printf '\n  a round nobody has begun is still work, however its head moves\n'
# **The regression this branch caused itself and this is the control for it.** An unclaimed
# request moves its head too -- that is what every request has done since DEV-945 -- and
# suppressing its `review_request` would take a review nobody has started off the Dispatcher's
# list the moment its author pushed. Only a round somebody is ON has a session to wake.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
files_doc 412 "$DIFF_TWO"
search_doc acme/portal 412 sha777 Retry
age_marker 'gh-portal-412|review_request'
rc=$(run "$disp" poll 1)
ok "an unstarted round's head moves"                   "$(store_round acme/portal 412)" "1 1 sha777"
ok "  and the request is STILL offered"                "$(count '"event": "review_request"')" 1
ok "  and nobody is woken for it"                      "$(count review_head_moved)" 0
# The same for a base-only push on an unclaimed request: nothing changed in the record, and the
# request is still unclaimed work.
search_doc acme/portal 412 sha888 Retry
age_marker 'gh-portal-412|review_request'
rc=$(run "$disp" poll 1)
ok "a base-only push on an unclaimed request"          "$(store_round acme/portal 412)" "1 1 sha777"
ok "  still offers the request"                        "$(count '"event": "review_request"')" 1

printf '\n  whose session is gone, and whose liveness is unknown\n'
# The fallback: ONE replacement, on the same review and the same round. Never two workers on one
# review, which is item 5's own wording.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
preopen acme/portal 412 sha412 7 dead-9
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 \
  session_id=dead-9 review_desk_id=7 --by worker
search_doc acme/portal 412 sha777 Retry
rc=$(run "$disp" poll 1)
ok "a moved head whose session is gone is still a move" "$(count '"event": "review_head_moved"')" 1
ok "  and says the session is not there"                "$(says '"session_live": false')" yes
ok "  naming the review to link the replacement to"     "$(says '"review_desk_id": 7')" yes
ok "  and offering no round for it"                     "$(count '"event": "review_request"')" 0
# allele's state file unreadable: `null`, not a guess. `false` would offer a replacement for a
# session that is sitting there -- two workers on one review -- and `true` would leave a moved
# head with nobody reading it.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
preopen acme/portal 412 sha412 7 sess-c
put gh-portal-412 mode=review status=active repo=acme/portal number=412 \
  session_id=sess-c review_desk_id=7 --by dispatcher
printf 'not json at all' > "$work/allele.json"
search_doc acme/portal 412 sha777 Retry
rc=$(run "$disp" poll 1)
ok "an unreadable allele state says unknown"           "$(says '"session_live": null')" yes
ok "  and still exits clean"                           "$rc" 0
echo '{"sessions":[],"archived_sessions":[]}' > "$work/allele.json"

printf '\n  DEV-954: `started` is the store'"'"'s judgement, not a guess from session_id\n'
# **A round holding a brief and no link is STARTED, and `session_id` cannot see it.** That is
# DEV-954's whole gap, and under DEV-962 it decides a different question from the one it was
# filed about: a moved head on a started round is a WAKE, and on an unstarted one it is work
# nobody has picked up. Read through `session_id` alone, a session that had written its brief
# and not yet linked itself would have its push offered to somebody else -- a second worker on
# a review that already has one, which is the one thing item 5 forbids.
#
# `started` and `action` are the same Review Desk commit (849abe4, confirmed by its author), so
# there is no build where this field protects an older round rule. What it protects is the
# routing, and that is what these three assert.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
preopen acme/portal 412 sha412 7 "" 1 started
search_doc acme/portal 412 sha777 Retry
rc=$(run "$disp" poll 1)
ok "a started round with no session is still a wake"   "$(count '"event": "review_head_moved"')" 1
ok "  and is offered to nobody"                        "$(count '"event": "review_request"')" 0
ok "  while its head moves, no round being spent"      "$(store_round acme/portal 412)" "1 1 sha777"
# And the control: take `started` off the answer and the same shape is OFFERED, because
# `session_id` is all that is left to read and it says nobody is on it. That is the behaviour
# that preceded DEV-954, kept as the fallback for a build that has `action` and not `started` --
# a combination nobody expects and which this poller still has to survive.
instance '{"mode":"auto"}'
touch "$work/rd.nostarted"
files_doc 412 "$DIFF_ONE"
preopen acme/portal 412 sha412 7 "" 1 started
search_doc acme/portal 412 sha777 Retry
rc=$(run "$disp" poll 1)
ok "without the field it falls back to session_id"     "$(count '"event": "review_request"')" 1
ok "  so the brief-and-no-link window is offered"      "$(count review_head_moved)" 0
ok "  and the head still moves, spending no round"     "$(store_round acme/portal 412)" "1 1 sha777"
rm -f "$work/rd.nostarted"

printf '\n  a Review Desk older than the contract, which falls back and says so\n'
# The probe is `review open --help`, a READ: it opens nothing and spends no round. A build
# without `--diff-unchanged` has no `action`, no move on a started round and no out-of-play, so
# it gets exactly the behaviour this file had before DEV-962 and one loud line.
instance '{"mode":"auto"}'
contract pre962
files_doc 412 "$DIFF_ONE"
preopen acme/portal 412 sha412 7 sess-d
put gh-portal-412 mode=review status=active repo=acme/portal number=412 \
  session_id=sess-d review_desk_id=7 --by dispatcher
search_doc acme/portal 412 sha777 Retry
rc=$(run "$disp" poll 1)
ok "an older build is not written to at all"           "$(opens)" 0
ok "  so no round is spent"                            "$(store_round acme/portal 412)" "1 1 sha412"
ok "  and it is said, once, as broken"                 "$(count '"event": "review_desk_unavailable"')" 1
ok "  naming the flag that is missing"                  "$(says 'has no .--diff-unchanged.')" yes
ok "  and that it predates DEV-962"                    "$(says 'predates DEV-962')" yes
ok "  and that nothing is blocked"                     "$(says 'Nothing is blocked')" yes
ok "  and the poller exits clean"                      "$rc" 0
rc=$(run "$disp" poll 2)
ok "  and is not said again inside the window"         "$(count review_desk_unavailable)" 0
# **Never the flag on a build that would refuse it.** clap rejects an unknown argument and takes
# the whole call with it, so a `--diff-unchanged` sent to an older build would record nothing at
# all -- and the `--ledger` retry beside it would drop the wrong flag and refuse again.
instance '{"mode":"auto"}'
contract pre962
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
search_doc acme/portal 412 sha888 Retry
rc=$(run "$disp" poll 1)
ok "an older build is never sent the flag"             "$(grep -c -- '--diff-unchanged' "$work/rd.calls")" 0
ok "  and its recording still lands"                   "$(opens)" 2
contract

printf '\n  the diff fingerprint refuses to guess\n'
# Every uncertainty omits the flag, and an omitted flag MOVES the head: it wakes a session that
# need not have woken, where a wrongly-asserted one hides a real change of the maintainer's from them.
# Four uncertainties, one assertion each.
oneshot () {
  # oneshot <files-json>: record at sha412, then push to sha888 with that file list unchanged,
  # so the ONLY reason the flag could be withheld is the list itself.
  instance '{"mode":"auto"}'
  printf '%s\n' "$1" > "$work/files.412.json"
  search_doc acme/portal 412 sha412 Retry
  rc=$(run "$disp" poll 1)
  search_doc acme/portal 412 sha888 Retry
  rc=$(run "$disp" poll 1)
  last_open | grep -c -- --diff-unchanged || true
}
ok "an identical patch list claims unchanged"          "$(oneshot "$DIFF_ONE")" 1
ok "a file with no patch and no blob sha does not"      "$(oneshot '[{"filename":"a.bin","status":"modified"}]')" 0
ok "a binary file with a blob sha does"                 "$(oneshot '[{"filename":"a.bin","status":"modified","sha":"abc123"}]')" 1
ok "a page that is not a list does not"                 "$(oneshot '{"files": []}')" 0
# A `gh` that fails: no flag, and nothing raised. The fingerprint is an optimisation whose
# failure costs a wake, so the recording on the page must carry on.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
rm -f "$work/files.412.json"
printf '[{"filename":"x","status":"modified","patch":"p"}]' > "$work/files.412.json"
search_doc acme/portal 412 sha888 Retry
rc=$(run "$disp" poll 1)
ok "a diff that changed claims nothing"                "$(last_open | grep -c -- --diff-unchanged || true)" 0
ok "  and the push is still recorded"                  "$(store_round acme/portal 412)" "1 1 sha888"
# And a key with NO stored fingerprint -- the first recording, or a poll state that was lost --
# claims nothing either. The flag is moot on a first open by the contract's own wording.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "a first recording claims nothing"                  "$(last_open | grep -c -- --diff-unchanged || true)" 0
ok "  and the fingerprint is kept for the next push"   "$(python3 -c '
import json,sys
state = json.load(open(sys.argv[1]))
print(bool((state["recorded"]["gh-portal-412"].get("diff") or {}).get("digest")))' "$inst/runtime/poll-state.json")" True

printf '\n  item 7: draft and withdrawn leave play, and come back\n'
# Both reversible, which is what makes this different from DEV-957's finished state: the rounds,
# the drafts and any sign-off are KEPT, and the review returns on the round it was on.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
# The author converts it to a draft. With `skip_drafts` on -- the shipped default -- the row
# simply stops arriving, so the clearance is what sees it, and `isDraft` on the live read is
# what tells a conversion from a withdrawal.
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "a draft pull request leaves play as a draft"       "$(oops)" 1
ok "  with the reason the live read gave"              "$(last_oop | grep -c 'reason draft')" 1
ok "  and the store holds it"                          "$(oop_state acme/portal 412 | cut -d@ -f1)" draft
ok "  and it is said once, nobody having held it"      "$(count '"event": "review_out_of_play"')" 1
ok "  naming which of the two it was"                  "$(says '"out_of_play": "draft"')" yes
ok "  and the sentence the live read gave"             "$(says 'PR converted to draft')" yes
ok "  and no round was spent on it"                    "$(store_round acme/portal 412 | cut -d' ' -f2)" 1
# Said once, not once a tick. Two things keep it so and both are asserted: the `once` mark on
# the event, and -- once the key has left `prs_present` -- the clearance sweep not reaching it
# again at all.
forget_calls
rc=$(run "$disp" poll 2)
ok "  and not again while it stays out of play"        "$(count review_out_of_play)" 0
ok "  and not written again either"                    "$(oops)" 0
# Ready again: `review in-play`, and the request comes back round on the round it was on.
cleared_doc 412 OPEN ready
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "a pull request marked ready comes back in play"    "$(inplays)" 1
ok "  and the store says it is in play"                "$(oop_state acme/portal 412)" "None@None"
ok "  which is said once"                              "$(count '"event": "review_in_play"')" 1
ok "  and the round it returns on is the one it left"  "$(store_round acme/portal 412 | cut -d' ' -f2)" 1

printf '\n  a withdrawn request, which is the other reason\n'
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN ready
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "a withdrawn request leaves play as withdrawn"      "$(oop_state acme/portal 412 | cut -d@ -f1)" withdrawn
ok "  and is said with that reason"                    "$(says '"out_of_play": "withdrawn"')" yes
ok "  and the sentence the live read gave"             "$(says 'review request removed')" yes

printf '\n  and the reasons that are NOT out of play\n'
# Merged and closed are DEV-957's finished state and never come back the way these two do, so
# the record must not say "out of play" about them. A review of the principal's being submitted
# is the request answered, not withdrawn. And a `gh pr view` that failed is not a withdrawal:
# nothing may be written on the strength of a call that did not answer.
for pair in "MERGED ready" "CLOSED ready"; do
  set -- $pair
  instance '{"mode":"auto"}'
  files_doc 412 "$DIFF_ONE"
  search_doc acme/portal 412 sha412 Retry
  rc=$(run "$disp" poll 1)
  cleared_doc 412 "$1" "$2"
  printf '{"state":"%s"}' "$1" > "$work/pr.412.json"
  search_doc acme/portal 999 shaother Retry
  rc=$(run "$disp" poll 1)
  ok "a $1 pull request is not taken out of play"      "$(oops)" 0
  rm -f "$work/pr.412.json"
done
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN ready devdeveloper
# A session on the ledger, or there is nobody for the clearance to be reported TO:
# `review_cleared` names a session and is emitted only for a key one is working.
put gh-portal-412 mode=review status=active repo=acme/portal number=412 session_id=sess-g --by test
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "a review you submitted is not a withdrawal"        "$(oops)" 0
ok "  and it is still reported as cleared"             "$(says 'you submitted a review')" yes

# DEV-996's own consequence for THIS pass, and it is a fix rather than a side effect: the live
# read now asks for `reviewRequests`, and a list it cannot attribute to the principal -- a team's
# request -- is not a withdrawal. Before it, every such clearance reached `review out-of-play` as
# `withdrawn` by elimination, and the principal's own review on a `done` key made it certain.
# A neutral repository slug here, as in the DEV-996 block above, so these lines add no
# client-looking name to a tracked file. Nothing in the fixtures is keyed by the repository.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc o/r 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN ready devdeveloper team
put gh-r-412 mode=review status=active repo=o/r number=412 session_id=sess-t --by test
search_doc o/r 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "a team-held request is not taken out of play"      "$(oops)" 0
ok "  and the reason says it could not tell"           "$(says 'could not tell whether it still is')" yes
ok "  and the tick exits clean"                        "$rc" 0

printf '\n  the reason is written once, and a change of reason cannot be seen\n'
# **A stated limit rather than a hole, and the reason it is a limit is that there is no signal.**
# A pull request that goes draft and then has its review request withdrawn leaves GitHub showing
# neither: the row is filtered as a draft and the request is gone, so no tick can tell the two
# apart -- the clearance sweep only reaches a key that LEFT the list this tick, and it left once.
# The first reason recorded therefore stands, and `draft` is the more informative of the two.
#
# `review out-of-play` is idempotent and accepts a reason change, measured by review-desk's own
# author on 13 October 2026 -- so if a signal ever appears, nothing here has to be unpicked.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
was_at=$(oop_state acme/portal 412 | cut -d@ -f2)
ok "the reason is written once"                        "$(oops)" 1
# Two more ticks with the pull request still a draft and still off the list: nothing is asked,
# because the key is in neither `present` nor `previous` -- so "out of play since" cannot drift.
forget_calls
cleared_doc 412 OPEN ready
rc=$(run "$disp" poll 2)
ok "  and never again while it stays off the list"     "$(oops)" 0
ok "  so the time it left play cannot drift"           "$(oop_state acme/portal 412 | cut -d@ -f2)" "$was_at"
ok "  and the reason it holds is the first one seen"   "$(oop_state acme/portal 412 | cut -d@ -f1)" draft

printf '\n  out of play is never written on a tick nobody believes\n'
# **The one thing that could take a LIVE review out of play is GitHub'"'"'s list looking empty
# when it is not**, and the guard is where this sweep sits: inside the trusted block, past the
# return a disbelieved or truncated tick takes. `source_empty` is what that tick says instead.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN draft
echo '{"data":{"search":{"issueCount":4,"nodes":[]}}}' > "$work/gh.search"
rc=$(run "$disp" poll 1)
ok "a disbelieved page writes no out-of-play"          "$(oops)" 0
ok "  and says why it believed nothing"                "$(count '"event": "source_empty"')" 1
# A truncated page is FULL, so the loop runs and the recordings are attempted -- and the tick
# still returns before the sweep. The out-of-play write must be on the far side of that return.
instance '{"mode":"auto"}'
search_page acme/portal 50 60
rc=$(run "$disp" poll 1)
cleared_doc 1 OPEN draft
rc=$(run "$disp" poll 1)
ok "a truncated page writes no out-of-play either"     "$(oops)" 0

printf '\n  the three things a review of this branch found\n'
# **An out-of-play recording survives the prune**, like a dismissal and a closed one. A key taken
# out of play has by definition just left `present`, so without this the field is discarded on
# the same tick it is written -- and bringing the review back then depends on `find_request`
# re-reading it when the pull request returns. That read is skipped whenever `look_stopped` or
# `record_stopped` is set, so one transient broken `review find` on the return tick left the
# review out of play in Review Desk while the poller went on offering the key.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "an out-of-play recording survives the prune"       "$(remembered gh-portal-412 out_of_play)" draft
# And that is what makes the return work even on a tick whose look cannot be made.
cleared_doc 412 OPEN ready
search_doc acme/portal 412 sha412 Retry
echo broken > "$work/rd.find.mode"
forget_calls
rc=$(run "$disp" poll 1)
ok "  so a broken look still brings it back in play"   "$(inplays)" 1
ok "  and the record says it is in play again"         "$(remembered gh-portal-412 out_of_play)" None
rm -f "$work/rd.find.mode"

# **The wake marks are pruned with the record they are about.** `emitted` is persisted and
# nothing pruned it but the Linear trigger marks, so `review_desk|head_moved|<key>|<from>|<to>`
# -- keyed on both commits, which is what makes a second push speak and the same push not --
# was one permanent entry per push per reviewed pull request for the life of the instance.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
preopen acme/portal 412 sha412 7 sess-h
search_doc acme/portal 412 sha777 Retry
rc=$(run "$disp" poll 1)
ok "a wake leaves a mark behind it"                    "$(marks 'review_desk|head_moved|')" 1
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "  which is pruned once the request is gone"        "$(marks 'review_desk|head_moved|')" 0

# **`why_cleared`'s live read is made only when something will read its answer.** It was computed
# for every key that left the list, and on an instance with Review Desk off a cleared key with no
# live session discards it at once -- one `gh pr view` per key for a value nobody looks at, on a
# tick where a page's worth of requests clears together.
instance '{"mode":"off"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
search_doc acme/portal 999 shaother Retry
: > "$work/gh.calls"
rc=$(run "$disp" poll 1)
ok "a clearance nobody reads costs no live read"       "$(grep -c '^pr view ' "$work/gh.calls" || true)" 0
# Both readers still get it: a live session, through `review_cleared`...
instance '{"mode":"off"}'
search_doc acme/portal 412 sha412 Retry
put gh-portal-412 mode=review status=active repo=acme/portal number=412 session_id=sess-i --by test
rc=$(run "$disp" poll 1)
search_doc acme/portal 999 shaother Retry
: > "$work/gh.calls"
rc=$(run "$disp" poll 1)
ok "  but a live session's clearance still reads it"   "$(grep -c '^pr view ' "$work/gh.calls" || true)" 1
ok "  and is told the reason"                          "$(count '"event": "review_cleared"')" 1
# ...and the out-of-play write, through `recording`.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
: > "$work/gh.calls"
rc=$(run "$disp" poll 1)
ok "  and a recording instance reads it with no session" "$(grep -c '^pr view ' "$work/gh.calls" || true)" 1
ok "  and takes the pull request out of play"          "$(oops)" 1

# **A store that accepts `review in-play` and does not clear it.** The poller believes the
# ANSWER, not the request -- `out_of_play`'s own rule in the other direction, because believing
# the request would send the next tick looking for a change that had not happened. That leaves
# one problem and these four assertions are it: the gate re-reads the field, so without a bound
# this is one subprocess per tick for as long as the key is present, which is the
# `last_activity_at` churn this whole path is arranged to avoid.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
echo sticky > "$work/rd.oop.mode"
cleared_doc 412 OPEN ready
search_doc acme/portal 412 sha412 Retry
forget_calls
# The request's own re-emission clock, or "the request is still dispatched" below passes or fails
# on the fifteen-minute window rather than on anything this test is about.
age_marker 'gh-portal-412|review_request'
rc=$(run "$disp" poll 1)
ok "a store that will not clear it is asked once"      "$(inplays)" 1
ok "  and the record keeps what the ANSWER said"       "$(remembered gh-portal-412 out_of_play)" draft
ok "  and it is said, loudly, as a broken install"     "$(count '"event": "review_desk_unavailable"')" 1
ok "  naming the call and what it costs"               "$(says 'review in-play exited 0 and the review is still out of play')" yes
ok "  and saying nothing is blocked"                   "$(says 'Nothing is blocked')" yes
ok "  while the request is still dispatched"           "$(count '"event": "review_request"')" 1
# **Not once per tick**, which is the whole of the bound: three more ticks, no more calls and no
# more notices, and the request goes on being offered.
forget_calls
rc=$(run "$disp" poll 3)
ok "  and not asked again inside the window"           "$(inplays)" 0
ok "  nor said again"                                  "$(count review_desk_unavailable)" 0
# Once the window is out it tries again -- and says nothing, because the reason has not changed.
age_marker 'review_desk|in_play|gh-portal-412'
forget_calls
rc=$(run "$disp" poll 1)
ok "  and is retried when the window is out"           "$(inplays)" 1
ok "  without saying it twice"                         "$(count review_desk_unavailable)" 0
# And when the store is fixed, it comes back and says so.
rm -f "$work/rd.oop.mode"
age_marker 'review_desk|in_play|gh-portal-412'
forget_calls
rc=$(run "$disp" poll 1)
ok "a store that is fixed brings it back"              "$(oop_state acme/portal 412)" "None@None"
ok "  and the return is said"                          "$(count '"event": "review_in_play"')" 1

# **The fifth exit: SUCCESS, which clears the window too.** The retry bound was reasoned about as
# four exits and there are five. Keeping the marker on the one that WORKS can never rate-limit a
# retry -- a successful clear makes the gate's own first condition false, so there is nothing left
# to retry -- and all it can do is land on the next genuine return and skip it. Raised by a review
# of this branch, which measured it against two commits: out of play, back, out of play, back
# again inside one `reemit_after_secs`, which is a developer marking a pull request ready, putting
# it back to draft and marking it ready again within fifteen minutes.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN ready
search_doc acme/portal 412 sha412 Retry
forget_calls
rc=$(run "$disp" poll 1)
ok "the first return brings it back"                   "$(oop_state acme/portal 412)" "None@None"
ok "  and leaves no marker to skip the next one"       "$(marks 'review_desk|in_play|')" 0
# Out of play again and back again, with no window aged in between. Every assertion here failed
# before the pop, and the one above is why: the marker written by the first return was still
# there, so `due` refused the second.
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "a second draft takes it out of play again"         "$(oop_state acme/portal 412 | cut -d@ -f1)" draft
cleared_doc 412 OPEN ready
search_doc acme/portal 412 sha412 Retry
forget_calls
rc=$(run "$disp" poll 1)
ok "and a second return inside the window still asks"  "$(inplays)" 1
ok "  bringing it back"                                "$(oop_state acme/portal 412)" "None@None"
ok "  clearing the record with it"                     "$(remembered gh-portal-412 out_of_play)" None
ok "  and saying so, it being a new decision"          "$(count '"event": "review_in_play"')" 1

# **The sixth exit: exit 0 with an answer carrying no review.** `review_desk_run` has four
# answer shapes and the split above covered three; an `ok` whose body is not a review fell to the
# same arm as a store saying "it is back in play". Without the guard the Dispatcher is told the
# review is back, the store still holds it out of play, the record agrees with the announcement
# rather than the store, the retry window is popped and nothing ever tries again -- a silent
# permanent divergence with a false `review_in_play` already on the principal's stream. Raised by
# a review of this branch, which measured all nine of those facts passing.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
echo notobject > "$work/rd.oop.mode"
cleared_doc 412 OPEN ready
search_doc acme/portal 412 sha412 Retry
forget_calls
rc=$(run "$disp" poll 1)
ok "an unreadable in-play announces no return"         "$(count review_in_play)" 0
ok "  and leaves the record saying out of play"        "$(remembered gh-portal-412 out_of_play)" draft
ok "  the store agreeing with it"                      "$(oop_state acme/portal 412 | cut -d@ -f1)" draft
ok "  and it is reported as a broken install"          "$(count '"event": "review_desk_unavailable"')" 1
ok "  naming the call and the shape"                   "$(says 'review in-play exited 0 with an answer carrying no review')" yes
ok "  and the poller exits clean"                      "$rc" 0
# **The window is LEFT STANDING on this one**, so the retry is one per interval rather than none.
# That is the opposite of the broken path below, and deliberately: nothing was learned, but the
# call did happen and answered.
age_marker 'review_desk|in_play|gh-portal-412'
rm -f "$work/rd.oop.mode"
forget_calls
rc=$(run "$disp" poll 1)
ok "  and the next window brings it back"              "$(oop_state acme/portal 412)" "None@None"

# The same shape on the OTHER half. Returning the reason asked for on an answer this file cannot
# read would tell the Dispatcher a pull request is out of play when nothing established that it
# is -- and the record would not say so either, so the prune drops it and the return is never
# detected. One shape, one guard.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
echo notobject > "$work/rd.oop.mode"
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
forget_calls
rc=$(run "$disp" poll 1)
ok "an unreadable out-of-play claims nothing"          "$(count review_out_of_play)" 0
ok "  and remembers no reason"                         "$(remembered gh-portal-412 out_of_play)" ""
ok "  while reporting the broken install"              "$(says 'review out-of-play exited 0 with an answer carrying no review')" yes
ok "  and exiting clean"                               "$rc" 0
rm -f "$work/rd.oop.mode"

# **A broken in-play does NOT spend the window**, which is the other half of the bound: `due`
# writes its marker when it is evaluated, so a Review Desk broken for one tick would otherwise
# put the return fifteen minutes away -- a review coming back late, which is worse than the churn
# the bound was added to stop. The same rule `record_request` applies to its dismissal read.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
echo broken > "$work/rd.oop.mode"
cleared_doc 412 OPEN ready
search_doc acme/portal 412 sha412 Retry
forget_calls
rc=$(run "$disp" poll 1)
ok "a broken in-play is one attempt"                   "$(inplays)" 1
ok "  and still out of play, nothing having answered"  "$(oop_state acme/portal 412 | cut -d@ -f1)" draft
# **And it is SAID**, which is the half the first version of this block left unasserted. A review
# of this branch was part-way through probing exactly this when its session was discarded, so it
# is finished here: `note_broken` keys `record_broken` by the COMMAND, and the second
# `record_unreachable` call -- the one after the clearance sweep -- is what reports it. Without
# that second call this is silent, which is the hole the same commit closed.
ok "  and it is reported, naming the call"             "$(says '"call": "review in-play"')" yes
ok "  as broken"                                       "$(says '"state": "broken"')" yes
rm -f "$work/rd.oop.mode"
forget_calls
rc=$(run "$disp" poll 1)
ok "  and the very next tick tries again"              "$(inplays)" 1
ok "  bringing it back without waiting the interval"   "$(oop_state acme/portal 412)" "None@None"
# **A review that is GONE is forgotten, not retried.** The only way to reach it is a delete
# between the out-of-play write and now, which the developer may do while a review never
# started -- and the record saying out-of-play is then stale. Kept, it was one `review in-play`
# every `reemit_after_secs` for the life of the instance on a review that does not exist.
# Raised against my own change: I had filed this exit beside the build that has no subcommand,
# on the reasoning that both answered. Both do, but one answered about the BUILD and this one
# about a row the very next tick may recreate.
# **Two ticks before the delete, and the second one is what makes this shape reachable.** The
# dismissal read is `reemit_after_secs` apart, so a tick that spends its window is a tick on
# which `review show` will not run again -- and that is the only window in which `review in-play`
# meets a review that is gone before the read has forgotten it. Without the second tick the read
# fires first, answers from the store, and the gate never sees an out-of-play record at all. A
# test is only about the branch it can reach.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
rc=$(run "$disp" poll 1)
ok "the dismissal read has spent its window"           "$(shows)" 1
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "the record says it is out of play"                 "$(remembered gh-portal-412 out_of_play)" draft
# `delete`, not an emptied store: the helper pops the row AND writes the tombstone, so
# `review show` refuses the id it refuses in life. Emptying `rd.opens.json` leaves `review show`
# answering for an id `review open`, `find` and `in-play` no longer hold, which is the
# half-deleted shape this file's own `in_play` comment calls "how the first version of this let a
# test pass for the wrong reason" -- and it changes what happens AFTER: measured, the record is
# never dropped and the request is never re-recorded until the author pushes, where a real delete
# recovers within one window. Raised by a review of this branch.
delete acme/portal 412
cleared_doc 412 OPEN ready
search_doc acme/portal 412 sha412 Retry
forget_calls
rc=$(run "$disp" poll 1)
ok "a review that is gone is asked once"               "$(inplays)" 1
ok "  and the read did not run ahead of it"            "$(shows)" 0
ok "  and forgotten rather than remembered as out"     "$(remembered gh-portal-412 out_of_play)" None
ok "  saying nothing about a review that does not exist" "$(count review_desk_unavailable)" 0
forget_calls
rc=$(run "$disp" poll 3)
ok "  and never asked again"                           "$(inplays)" 0

# A build that has never heard of the subcommand is the other way: it ANSWERED, so asking again
# every tick would learn the same thing for ever and the window is kept.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
echo oldoop > "$work/rd.oop.mode"
cleared_doc 412 OPEN ready
search_doc acme/portal 412 sha412 Retry
forget_calls
rc=$(run "$disp" poll 2)
ok "a build with no in-play is asked once, not twice"  "$(inplays)" 1
rm -f "$work/rd.oop.mode"
# And the stuck-marks are dropped over the CONSTANT, so a pull request that sticks, comes back,
# and sticks again is said both times rather than once.
instance '{"mode":"auto"}'
ok "the stuck marks are dropped over the constant"     "$(grep -c 'for reason in OUT_OF_PLAY_REASONS:' "$disp")" 2
# **The enumeration is written out, because getting it wrong twice is how it came to be.** Seven
# return paths from `back_in_play` in three dispositions, and the one that was missed each time
# was not a failure mode: the first miss was the exit that SUCCEEDS, the second was that success
# itself splits two ways. A comment that said "four exits" or "cleared on success" was the defect
# both times, so the count and the split are pinned here rather than trusted to prose.
ok "the seven paths are enumerated in the comment"     "$(grep -c 'there are seven, in three' "$disp")" 1
ok "  and the wrong first wording is named"            "$(grep -c '"Cleared on success" was the first wording and it is wrong' "$disp")" 1
# And the mark prefixes the prune sweeps, with the shape that does NOT match named. The claim is
# checked against the file rather than asserted: these are the only mark strings whose third
# field is a ledger key.
# One tuple, named, with the invariant beside it: field 3 is a ledger key. One character
# separates `review_desk|in_play|` from `review_desk|in_play_refused|`, whose third field is a
# repository slug, so a mark shaped `review_desk|in_play|<repo>` would be swept on every tick
# with no symptom but a rate limit that never holds. **`review_desk|undated|` is DEV-996's and
# joins them**; `review_desk|withdraw|` and `review_desk|settle|` deliberately do NOT, because a
# key owing a withdrawal is by definition absent from `present` and sweeping them there would
# clear their limit on every tick. `forget_request` pops those two instead.
ok "the prune sweeps one named tuple of prefixes"      "$(grep -c 'swept = ("review_desk|head_moved|", "review_desk|in_play|", "review_desk|undated|")' "$disp")" 1
# Two sites, and both are a record dying rather than a tick passing: `forget_request`, and the
# branch where a stamp that has not moved clears a debt that was never the row's fault.
ok "  and the one it must not sweep is popped"         "$(grep -c 'review_desk|withdraw|{key}", None' "$disp")" 2
ok "  with the invariant named beside it"              "$(grep -c 'the invariant is that field 3 is a LEDGER KEY' "$disp")" 1
ok "  and in_play_refused is keyed by repository"      "$(grep -c 'review_desk|in_play_refused|{repo}' "$disp")" 1


printf '\n  a Review Desk with no out-of-play at all\n'
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
echo oldoop > "$work/rd.oop.mode"
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "a build with no \`out-of-play\` says so once"       "$(count '"event": "review_desk_unavailable"')" 1
ok "  naming the subcommand"                            "$(says '"call": "review out-of-play"')" yes
ok "  and what is lost by it"                           "$(says 'stays on the Reviews list')" yes
ok "  and nothing is blocked"                           "$rc" 0
ok "  and it is not remembered as out of play"          "$(remembered gh-portal-412 out_of_play)" ""
rm -f "$work/rd.oop.mode"
# A pull request Review Desk holds no review of: `not_found`, which is not a failure. There is
# nothing to take out of play and a line about a review that does not exist is noise.
#
# **Driven by deleting the STORE and not by a fresh instance**, which is the shape of a developer
# deleting a review that never started. A fresh `instance` wipes the poll state too, so
# `prs_present` is None and the clearance sweep does not run at all -- a test written that way
# would assert nothing and pass.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
put gh-portal-412 mode=review status=active repo=acme/portal number=412 session_id=s1 --by test
rc=$(run "$disp" poll 1)
echo '{}' > "$work/rd.opens.json"
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "a pull request with no review says nothing"        "$(count review_desk_unavailable)" 0
ok "  and still reports the clearance to its session"  "$(count '"event": "review_cleared"')" 1
ok "  carrying no out-of-play, there being none"       "$(says '"out_of_play": null')" yes

printf '\n  what a session that HELD it is told\n'
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
put gh-portal-412 mode=review status=active repo=acme/portal number=412 \
  session_id=sess-e session_name="Review #412" --by dispatcher
cleared_doc 412 OPEN draft
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "a cleared review carries what the record did"      "$(says '"out_of_play": "draft"')" yes
ok "  as a review_cleared, which names the session"    "$(count '"event": "review_cleared"')" 1
ok "  and not as a review_out_of_play as well"         "$(count review_out_of_play)" 0
# And the other direction: a clearance that moved no record carries null, which is every reason
# but those two.
instance '{"mode":"auto"}'
files_doc 412 "$DIFF_ONE"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
put gh-portal-412 mode=review status=active repo=acme/portal number=412 session_id=sess-f --by test
cleared_doc 412 MERGED ready
printf '{"state":"MERGED"}' > "$work/pr.412.json"
search_doc acme/portal 999 shaother Retry
rc=$(run "$disp" poll 1)
ok "a merge carries no out-of-play"                    "$(says '"out_of_play": null')" yes
rm -f "$work/pr.412.json"

printf '\n  the brief a replacement reads\n'
# The Dispatcher writes `head_moved_from` on the claim when it replaces a session that is gone
# on a review whose head moved. `D brief` is what turns that into a line, and without the line
# the replacement reads the resume line, opens on the new head, and has already decided it is
# starting a round by the time Review Desk tells it otherwise.
instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=claimed repo=acme/portal number=412 \
  title=Retry url=u review_desk_id=7 round=1 head_sha=sha777 head_moved_from=sha412 --by dispatcher
set +e; D brief gh-portal-412 > "$work/out" 2>&1; set -e
ok "the brief says the head moved and the round did not" "$(says 'The head moved and the round did not')" yes
ok "  naming the commit it moved from"                 "$(says 'already open on .sha412')" yes
ok "  and the one it is on now"                        "$(says 'to .sha777')" yes
ok "  and the round it is still on"                    "$(says 'still round 1')" yes
ok "  and that it is not to open one"                  "$(says 'do not open a round')" yes
ok "  and it still says it is resuming the review"     "$(says 'You are resuming Review Desk review 7')" yes
# No `head_moved_from`: no line. A replacement for a session that simply died is resuming a
# round, not updating one for a push.
instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=claimed repo=acme/portal number=412 \
  title=Retry url=u review_desk_id=7 --by dispatcher
set +e; D brief gh-portal-412 > "$work/out" 2>&1; set -e
ok "without it the brief says nothing about a move"    "$(says 'The head moved')" no
ok "  and still resumes"                               "$(says 'You are resuming Review Desk review 7')" yes

printf '\n  what the Dispatcher and the worker are told about DEV-962\n'
ok "SKILL.md routes a moved head"                      "$(grep -c 'review_head_moved' "$skill_md")" 2
ok "  telling it to dispatch nobody"                   "$(grep -c 'Dispatch nobody' "$skill_md")" 1
ok "  and never two workers on one review"             "$(grep -c 'Never two workers on one review' "$skill_md")" 1
ok "  and what to do when the session is gone"         "$(grep -c 'head_moved_from=<previous>' "$skill_md")" 1
ok "  and when its liveness is unknown"                "$(grep -c 'session_live: null' "$skill_md")" 1
ok "  it routes out of play, and back"                 "$(grep -c 'review_out_of_play' "$skill_md")" 2
ok "  and review_in_play"                              "$(grep -c 'review_in_play' "$skill_md")" 2
ok "  it says a push before a post moves the round"    "$(grep -c 'A push before a post moves the round' "$skill_md")" 1
ok "  and that an older build falls back, loudly"      "$(grep -c 'older than DEV-962 it falls back' "$skill_md")" 1
ok "  and review_cleared carries whether it moved"     "$(grep -c 'out_of_play. says whether the record moved' "$skill_md")" 1
ok "review.md passes --session on the first open"      "$(grep -c 'review open --repo OWNER/REPO --pr <n> --head <sha> --session' "$worker_md")" 1
ok "  saying that is the whole point of it"            "$(grep -c 'FIRST .review open. and that is the whole point' "$worker_md")" 1
ok "  and what an older build does with it"            "$(grep -c 'drop only .--session.' "$worker_md")" 1
ok "  it reads action, not created"                    "$(grep -c 'created: false. no longer tells you which' "$worker_md")" 1
ok "  and carries a row for each of the four"          "$(grep -cE '^   \| .(created|head_moved|unchanged|diff_unchanged). \|' "$worker_md")" 4
ok "  telling it to update in place on a move"         "$(grep -c 'update in place' "$worker_md")" 1
ok "  and not to start a round"                        "$(grep -c 'Do not start a round' "$worker_md")" 1
ok "  it has a section for draft and withdrawn"        "$(grep -c '^## When it goes to draft, or the request is withdrawn' "$worker_md")" 1
ok "  saying both are reversible"                      "$(grep -c 'Both are reversible' "$worker_md")" 1
ok "  and that done, never merged, is the status"      "$(grep -c 'never .merged.' "$worker_md")" 1
ok "  and that the poller writes the out-of-play"      "$(grep -c 'The poller writes the out-of-play itself' "$worker_md")" 1
ok "  and that a replacement continues the round"      "$(grep -c 'it reads the record, finds your round' "$worker_md")" 1
# THREE: the two rows under `## After that`, and the row in the draft section's own table
# that says which of the two events tells a worker it was converted. Pinned at three rather
# than loosened to "at least one", because a count that cannot go down cannot notice a deletion.
ok "  and it routes pr_draft both ways"                "$(grep -c 'pr_draft. with' "$worker_md")" 3

printf '\n  only the developer signs off, still\n'
# The new commands are both WRITES about whether a pull request is in play, which is a fact
# about GitHub rather than a decision of the developer's -- so the list of Review Desk commands
# this file may run grows by exactly two and by nothing else. Dismissing, restoring, deleting
# and approving are still nowhere in it.
ok "the only \`review\` writes are open, out-of-play and in-play" \
   "$(grep -oE '"review", "(open|find|show|out-of-play|in-play)"' "$disp" | sort -u | tr '\n' ' ')" \
   '"review", "find" "review", "in-play" "review", "open" "review", "out-of-play" "review", "show" '
ok "  and nothing dismisses, deletes, restores or approves" \
   "$(grep -cE '"(dismiss|delete|restore|approve)"' "$disp")" 0

# =============================================================================================
printf '\nDEV-981 -- the commit each finding line was read on\n'
# The brief's own worked document, sent to a stand-in that refuses what `NewFinding` refuses.
# What is under test is the DOCUMENT `workers/review.md` tells a worker to write, against an
# install either side of DEV-978 -- the arrangement `parts[].one_line` is already kept under,
# and for the same reason: a worker has to write against both, and the refusal for the field
# IS the behaviour.
python3 - "$worker_md" "$work/finding981.json" <<'FINDING'
import json, pathlib, re, sys
doc = pathlib.Path(sys.argv[1]).read_text()
block = re.search(r"\*\*The JSON, for one finding, complete:\*\*\n\n```json\n(.*?)\n```", doc,
                  re.S)
pathlib.Path(sys.argv[2]).write_text(block.group(1) if block else "{}")
FINDING
has () { python3 -c "
import json
print(json.load(open('$work/finding981.json')).get('$1', 'none'))"; }
ok "the brief gives one complete finding document"   "$(python3 -c "
import json
print(len(json.load(open('$work/finding981.json'))) > 3)")" True
ok "  carrying the commit its line was read on"      "$(has line_sha)" a1b2c3d
ok "  the same commit its evidence names"            "$(python3 -c "
import json
doc = json.load(open('$work/finding981.json'))
print(doc['evidence'].startswith('read at ' + doc['line_sha']))")" True
ok "a Review Desk with DEV-978 takes it"             "$(desk_rc finding add --review 981 --file "$work/finding981.json")" 0
ok "  and stores the field it was given"             "$(python3 -c "
import json
print(json.load(open('$work/rd.finding.981.1.json'))['line_sha'])")" a1b2c3d

# The older build, which is the whole of the version tolerance: the field is not dropped, the
# finding is lost. Measured on a binary built from review-desk `91ecfcb`, the commit before
# DEV-978 -- `error.code` bad_input, exit 1, and the message names every field it does take.
echo pre978 > "$work/rd.pre978"
ok "one without it refuses the whole finding"        "$(desk_rc finding add --review 981 --file "$work/finding981.json")" 1
ok "  as an unknown field, not a dropped one"        "$(grep -c 'unknown field .line_sha.' "$work/err")" 1
ok "  naming the fields it does take"                "$(grep -c 'expected one of .lens., .severity.' "$work/err")" 1
ok "  and the hunk goes with it: nothing is stored"  "$(test -f "$work/rd.finding.981.2.json" && echo stored || echo none)" none
python3 -c "
import json, pathlib
doc = json.loads(pathlib.Path('$work/finding981.json').read_text())
doc.pop('line_sha')
pathlib.Path('$work/finding981-omitted.json').write_text(json.dumps(doc))"
ok "the same document without the field is taken"    "$(desk_rc finding add --review 981 --file "$work/finding981-omitted.json")" 0
ok "  with the hunk and the flagged line intact"     "$(python3 -c "
import json
doc = json.load(open('$work/rd.finding.981.2.json'))
print(len(doc['hunk']['lines']), doc['flagged_line'], 'line_sha' in doc)")" "8 16 False"
rm -f "$work/rd.pre978"

ok "which is why the brief probes the command"       "$(grep -c 'review-desk finding add --help' "$worker_md")" 1
ok "  and never the version, which is the same"      "$(grep -c 'Both builds print .review-desk 0.1.0.' "$worker_md")" 1
ok "the brief says to omit it and say so once"       "$(grep -c 'leave the field out of every finding document and say so once' "$worker_md")" 1
ok "  loud, once, and never blocking"                "$(grep -c 'Loud, once, never blocking' "$worker_md")" 1
ok "  never filled from the head unread"             "$(grep -c "Never fill it from the review's head without having read" "$worker_md")" 1

finish
