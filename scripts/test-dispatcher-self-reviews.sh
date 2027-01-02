#!/bin/sh
# Review Desk and the dispatcher: a review of the principal's own pull request (DEV-2106).
#
# The setting is `github.self_review_repos`. What is pinned: that an instance without it makes the
# same calls and says the same things as before, that a ready pull request is offered once and a
# draft never, that nothing but a draft, a close or a posted review ends one, that neither search
# can clear what the other found, that switching it on starts nothing, and that a rebased stack
# wakes nobody. The part at the bottom breaks each rule in a copy and requires a different answer.
. "$(dirname -- "$0")/lib-self-reviews.sh"

# =============================================================================================
printf '\n1. off unless configured\n'
instance '{"mode":"auto"}'; no_sessions
pr 10 ready=$SOON
search_doc acme/portal 412 sha412
tick
ok "without the setting nothing of theirs is offered"   "$(count 'gh-portal-10')" 0
ok "  and GitHub is not asked about it"                "$(selfcalls)" 0
ok "  the review request is offered as before"         "$(says 'gh-portal-412')" yes
ok "  without the new mark"                            "$(count self_review)" 0
ok "  and the poll state holds nothing new"            "$(grep -c self "$inst/runtime/poll-state.json" || true)" 0
own
tick
ok "an empty list is the same as no setting"           "$(selfcalls)" 0

printf '\n2. ready pull requests they wrote, in the repositories listed\n'
on
pr 10 ready=$SOON
pr 11 ready=$SOON draft=true
pr 12 ready=$SOON repo=acme/other
pr 13 ready=$SOON author=someone
tick
ok "a ready one is offered"                            "$(offers)" 1
ok "  it is theirs"                                    "$(says '"key": "gh-portal-10"')" yes
ok "  marked as a self-review"                         "$(says '"self_review": true')" yes
ok "  and starts without asking"                       "$(says '"backlog": false')" yes
ok "  dated from when it was marked ready"             "$(grep '^review requested' "$work/rd.calls" | grep -c 4070908800 || true)" 1
tick
ok "a second tick does not offer it again"             "$(offers)" 0
# The index lags: a draft and a closed pull request still come back, whatever the query said.
on
python3 - "$inst/config.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1])); c["github"]["skip_drafts"] = False; json.dump(c, open(sys.argv[1], "w"))
PY
pr 11 ready=$SOON draft=true
pr 14 ready=$SOON state=MERGED
pr 15 ready=$SOON repo=acme/other
echo stale > "$work/self.mode"
tick
ok "a stale index starts no draft, skip_drafts off"    "$(count 'gh-portal-11')" 0
ok "  and no merged one"                               "$(count 'gh-portal-14')" 0
ok "  and none from another repository"                "$(count 'gh-other-15')" 0

printf '\n3. found both ways: one event\n'
on
pr 10 ready=$SOON head=aaa0010
search_doc acme/portal 10 aaa0010
sed -i.bak 's/"someone"/"devdeveloper"/' "$work/gh.search"
tick
ok "found by both searches it is offered once"         "$(offers)" 1
ok "  and is a self-review"                            "$(says '"self_review": true')" yes
ok "  recorded once"                                   "$(opens)" 1

printf '\n4. only a draft, a close or a posted review ends one\n'
on
pr 10 ready=$SOON
tick; take 10 active; started 10
tick; tick
ok "not being a requested reviewer clears nothing"     "$(nothing)" 0
ok "  takes nothing out of play"                       "$(oops)" 0
ok "  and withdraws nothing"                           "$(grep -c -- --withdrawn "$work/rd.calls" || true)" 0
echo 10 > "$work/self.hide"
tick; tick; tick
ok "a row the index lost is read live and kept"        "$(nothing)$(held 10)" 0yes
touch "$work/self.one.fail"
tick
ok "  also when that read fails"                       "$(nothing)$(held 10)" 0yes
rm -f "$work/self.one.fail" "$work/self.hide"
tick
ok "  and its return is not a new request"             "$(nothing)" 0
pr 10 draft=true
left
ok "going to draft clears it"                          "$(says '"reason": "PR converted to draft"')" yes
ok "  out of play as a draft"                          "$(last_oop | grep -c 'reason draft')" 1
pr 10 draft=false ready=$LATER
tick
ok "ready again wakes the session on the open round"   "$(count '"event": "review_rerequested"')" 1
ok "  and starts no second one"                        "$(offers)" 0
ok "  and the review is back in play"                  "$(inplays)" 1
pr 10 state=MERGED
left
ok "a merge clears it"                                 "$(says '"reason": "PR merged"')" yes
on
pr 10 ready=$SOON
tick; take 10 active; started 10
pr 10 state=CLOSED
left
ok "a close clears it"                                 "$(says '"reason": "PR closed"')" yes
# A round whose draft waits is `done` in the ledger and not posted.
on
pr 10 ready=$SOON
tick; take 10 done; started 10
pr 10 draft=true; left
pr 10 draft=false ready=$LATER; tick
ok "ready again with an unposted draft starts nobody"  "$(offers)" 0
ok "  it wakes the session that has it"                "$(count '"event": "review_rerequested"')" 1

printf '\n4b. a posted self-review is over until the next time it is marked ready\n'
on
pr 10 ready=$SOON
tick; take 10 done; started 10
reviewed 10 900 $LATER; posted_as 10 900
tick
ok "posting it clears it, as for a requested review"   "$(says 'you submitted a review (commented)')" yes
forget_calls
pr 10 head=bbb0010; files_doc 10 "$DIFF_TWO"
tick; lapse; tick
ok "a push after the post starts nothing"              "$(nothing)" 0
ok "  and opens no round"                              "$(opens)" 0
put gh-portal-10 status=discarded --by dispatcher
pr 10 head=ccc0010; tick; lapse; tick
ok "  also when its session was discarded"             "$(nothing)$(opens)" 00
put gh-portal-10 status=done --not-ready closed --by dispatcher
pr 10 draft=true; left
pr 10 draft=false ready=$LAST; tick
ok "draft then ready again asks for the next review"   "$(offers)" 1
ok "  as a new request"                                "$(says '"new_request"')" yes
ok "  that starts without asking"                      "$(says '"backlog": false')" yes
# A review they wrote by hand, while the round is open.
on
pr 10 ready=$SOON
tick; take 10 active; started 10
reviewed 10 901 $LATER
tick; tick
ok "a hand-written review does not end an open round"  "$(nothing)$(held 10)" 0yes
echo broken > "$work/rd.find.mode"
tick
ok "  nor when Review Desk fails for a moment"         "$(count review_cleared)$(held 10)" 0yes
# No Review Desk to ask: GitHub's word is all there is.
for how in off oldfind; do
  if [ $how = off ]; then on "$disp" '{"mode":"off"}'; else on; echo oldfind > "$work/rd.find.mode"; fi
  pr 10 ready=$SOON
  tick; take 10 active
  reviewed 10 902 $LATER ""
  tick
  ok "without its record ($how) a thread reply ends nothing" "$(count review_cleared)" 0
  reviewed 10 903 $LATER
  tick
  ok "  and a review with a body does"                 "$(says 'you submitted a review (commented)')" yes
done

printf '\n5. neither search clears what the other found\n'
both () {   # two reviews in progress, one from each search
  on "${1:-$disp}"
  pr 10 ready=$SOON
  search_doc acme/portal 412 sha412
  cleared_doc 412 OPEN ready "" devdeveloper
  tick "${1:-$disp}"; take 10 active; take 412 active
}
for mode in fail empty truncated; do
  both; echo $mode > "$work/self.mode"; echo 10 > "$work/self.hide"; [ $mode != truncated ] || pr 16 ready=$SOON
  tick
  ok "the self search $mode: the self-review stays"    "$(count review_cleared)$(held 10)" 0yes
  ok "  and so does the review request"                "$(held 412)" yes
done
both; printf 'not json' > "$work/gh.search"
tick
ok "the review search failed: its row stays"           "$(count review_cleared)$(held 412)" 0yes
ok "  the failure is said"                             "$(says '"section": "review_requests"')" yes
pr 17 ready=$SOON
tick
ok "  and the other search still works"                "$(says '"key": "gh-portal-17"')" yes
both; echo '{"data":{"search":{"issueCount":0,"nodes":[]}}}' > "$work/gh.search"
tick
ok "the review search came back empty: its row stays"  "$(count review_cleared)$(held 412)$(held 10)" 0yesyes
both; search_page acme/portal 50 52
tick
ok "the review search was truncated: its row stays"    "$(count review_cleared)$(held 412)$(held 10)" 0yesyes

printf '\n6. switching it on starts nothing\n'
instance '{"mode":"auto"}'; no_sessions
pr 10 ready=$OLD
pr 11
tick
own acme/portal
tick
ok "what was ready before is offered"                  "$(offers)" 2
ok "  as backlog, so it is asked about"                "$(count '"backlog": true')" 2
ok "  with or without a ready-for-review event"        "$(says '"key": "gh-portal-11"')" yes
lapse; tick
ok "  and still on a later tick"                       "$(count '"event": "review_request".*"backlog": true')" 2
pr 12 ready=$SOON
tick
ok "one marked ready afterwards starts by itself"      "$(count '"backlog": false')" 1
# The first search failing must not turn the backlog into new work.
for mode in fail empty; do
  instance '{"mode":"auto"}'; no_sessions
  pr 10 ready=$OLD
  tick; own acme/portal
  echo $mode > "$work/self.mode"; tick
  echo ok > "$work/self.mode"; tick
  ok "the first search $mode: still backlog"           "$(count '"backlog": true')$(count '"backlog": false')" 10
done
# Off and on again.
put gh-portal-10 mode=review status=skipped repo=acme/portal number=10 --by principal
tick; own; tick
ok "switched off, it leaves without a claim about it"  "$(nothing)" 1
ok "  saying why"                                      "$(says 'switched off for this repository')" yes
own acme/portal; tick
ok "switched on again, a skipped one stays skipped"    "$(offers)" 0

# =============================================================================================
printf '\nwithout each rule the answer is different\n'
broken "requested-reviewer list" 'elif where.get("self"):' 'elif False:'
on "$b"; pr 10 ready=$SOON; tick "$b"; take 10 active; echo 10 > "$work/self.hide"; left "$b"
ok "4: $label read for an author ends it"              "$(says 'review request removed')" yes
broken "posted rounds" 'elif not answered:' 'else:'
on "$b"; pr 10 ready=$SOON; tick "$b"; take 10 done; started 10; reviewed 10 900 $LATER; posted_as 10 900
pr 10 head=bbb0010; files_doc 10 "$DIFF_TWO"; tick "$b"
ok "4b: $label ignored, a push opens a round"          "$(store_round acme/portal 10 | cut -d' ' -f2)" 2
broken "Review Desk's record" 'if not recording:
            return True
        if self.posted' 'if True:
            return True
        if self.posted'
on "$b"; pr 10 ready=$SOON; tick "$b"; take 10 active; started 10; reviewed 10 901 $LATER; tick "$b"
ok "4b: $label ignored, a hand-written review ends it" "$(count review_cleared)" 1
broken "each search judged alone" 'if key in unsettled or not (self_trusted if where.get("self") else trusted):' 'if key in unsettled:'
both "$b"; printf 'not json' > "$work/gh.search"; cleared_doc 412 OPEN ready; tick "$b"
ok "5: without $label a failure clears a review"       "$(count review_cleared)" 1
broken "the switch-on time" 'elif self.ready_before_switch_on(key, repo):' 'elif False:'
instance '{"mode":"auto"}'; no_sessions; pr 10 ready=$OLD; tick "$b"; own acme/portal; tick "$b"
ok "6: without $label old ones start by themselves"    "$(count '"backlog": false')" 1

finish
