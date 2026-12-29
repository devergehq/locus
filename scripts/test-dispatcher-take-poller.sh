#!/bin/sh
# Review Desk and the dispatcher: the poller and reviews that another Mac has (DEV-2003).
# The stand-ins and helpers are in lib-review-desk.sh. `take` itself is in test-dispatcher-take.sh.
. "$(dirname -- "$0")/lib-review-desk.sh"

mine='{"id":4,"mac_name":"Laptop","same_mac":true}'
theirs='{"id":5,"mac_name":"Tower","same_mac":false}'
here='{"mac_name":"Laptop","same_mac":true}'
there='{"mac_name":"Tower","same_mac":false}'
# item <kind> <taken> <session_on>: one row of `work list`, as a Review Desk that can take answers.
item () {
  printf '{"work":[{"kind":"%s","review_id":7,"repo":"acme/portal","pr":412,"head_sha":"sha412","round":1,"session_id":"s-there","ledger_id":"gh-portal-412","entered_at":1791520400,"taken":%s,"session_on":%s}]}\n' \
    "$1" "$2" "$3" > "$work/rd.work"
}
# A poll whose rate limits never hold anything back, so that each tick shows what it would do.
fresh () {
  instance '{"mode":"auto"}'
  sed -i.bak 's/"reemit_after_secs": 900/"reemit_after_secs": 0/' "$inst/config.json"
}
resumes () { count '"event": "review_desk_resume"'; }
offers () { count '"event": "review_request"'; }

printf '\nWork on the shared list that belongs to another Mac\n'
for kind in review_requested brief_settled draft_sent_back draft_approved nits_to_ticket fresh_session_requested; do
  fresh; item "$kind" "$theirs" "$there"
  rc=$(run "$disp" poll 1)
  ok "$kind, taken elsewhere: offered to nobody here" "$(count '"event": "review_desk_re')" 0
  ok "  and nothing is declined over there"           "$(grep -c '^review fresh-session' "$work/rd.calls")" 0
done
fresh; item draft_approved null "$there"
rc=$(run "$disp" poll 1)
ok "never taken, its session elsewhere: not offered"  "$(resumes)" 0
fresh; item draft_approved null null
rc=$(run "$disp" poll 1)
ok "nobody's: offered, as before"                     "$(resumes)" 1
fresh; put gh-portal-412 mode=review status=active repo=acme/portal number=412 session_id=s1 --by test
item draft_approved "$mine" "$here"
rc=$(run "$disp" poll 1)
ok "this Mac's, and its session is gone: offered"     "$(resumes)" 1
fresh; item draft_approved "$mine" "$there"
rc=$(run "$disp" poll 1)
ok "this Mac's, but its session is elsewhere: not offered" "$(resumes)" 0
ok "  and it says so"                                 "$(says '"state": "unknown_liveness"')" yes
fresh; put gh-portal-412 mode=review status=elsewhere desk_review=7 desk_held=4 repo=acme/portal number=412 --by test
item draft_approved "$mine" "$here"
rc=$(run "$disp" poll 1)
ok "another dispatcher's on this Mac: not offered"    "$(resumes)" 0

printf '\nThe developer releases it on the page, because the other Mac is gone\n'
fresh; item nits_to_ticket "$theirs" "$there"
rc=$(run "$disp" poll 1)
item nits_to_ticket null "$there"
rc=$(run "$disp" poll 1)
ok "seen taken before, free now: offered here"        "$(resumes)" 1
fresh; put gh-portal-412 mode=review status=elsewhere desk_review=7 desk_held=5 repo=acme/portal number=412 --by test
item nits_to_ticket null "$there"
rc=$(run "$disp" poll 1)
ok "or known from the ledger: offered here"           "$(resumes)" 1

printf '\nThe same request in GitHub, while the ledger says who has it\n'
elsewhere () {
  fresh; preopen acme/portal 412 sha412 7 s-there
  put gh-portal-412 mode=review status=elsewhere desk_review=7 "desk_held=$1" taken_by=Tower repo=acme/portal number=412 --by test
  search_doc acme/portal 412 sha412
  printf '{"taken":%s,"session_on":%s}\n' "$2" "$there" > "$work/rd.taken"
}
elsewhere 5 "$theirs"
rc=$(run "$disp" poll 1)
ok "still taken: silent"                              "$(offers)" 0
ok "  and the tick exits clean"                       "$rc" 0
search_doc acme/portal 412 sha999
rc=$(run "$disp" poll 1)
ok "a push: the other Mac tells its session"          "$(count review_head_moved)" 0
elsewhere 5 null
item draft_approved null "$there"
rc=$(run "$disp" poll 1)
ok "released: offered again"                          "$(offers)" 1
ok "  and by one source only"                         "$(resumes)" 0
ok "  without asking first"                           "$(says '"backlog": false')" yes
elsewhere null null
rc=$(run "$disp" poll 1)
ok "never taken, and the user was asked: silent"      "$(offers)" 0
elsewhere 5 null
echo broken > "$work/rd.show.mode"
rc=$(run "$disp" poll 1)
ok "Review Desk does not answer: silent"              "$(offers)" 0
elsewhere 5 null
post_round acme/portal 412
search_doc acme/portal 412 sha999
rc=$(run "$disp" poll 1)
ok "a new round, which nobody has: offered"           "$(offers)" 1

printf '\nA question the user has not answered yet\n'
# asked <taken>: `take` asked at 1791520400 about the commit sha412.
asked () {
  fresh; preopen acme/portal 412 sha412 7
  put gh-portal-412 mode=review status=queued desk_review=7 repo=acme/portal number=412 --by test
  put gh-portal-412 "desk_asked={\"at\":1791520400,\"head\":\"sha412\",\"taken\":$1}" --by test
}
asked null; search_doc acme/portal 412 sha412
rc=$(run "$disp" poll 1)
ok "the request in GitHub: silent"                    "$(offers)" 0
search_doc acme/portal 412 sha999
rc=$(run "$disp" poll 1)
ok "  a new commit: offered"                          "$(offers)" 1
asked 4; search_doc acme/portal 412 sha412
printf '{"taken":%s}\n' "$mine" > "$work/rd.taken"
rc=$(run "$disp" poll 1)
ok "still taken by this Mac: silent"                  "$(offers)" 0
echo '{"taken":null}' > "$work/rd.taken"
rc=$(run "$disp" poll 1)
ok "  released on the page: offered"                  "$(offers)" 1
asked null; item draft_sent_back null null
rc=$(run "$disp" poll 1)
ok "an item of Review Desk: silent"                   "$(resumes)" 0
sed -i.bak 's/1791520400/1791520401/' "$work/rd.work"
rc=$(run "$disp" poll 1)
ok "  a newer state of it: offered"                   "$(resumes)" 1
asked 4; item draft_sent_back null null
rc=$(run "$disp" poll 1)
ok "  released since: offered"                        "$(resumes)" 1
asked null; item nits_to_ticket null null
rc=$(run "$disp" poll 1)
ok "  the ticket is no part of the question: offered" "$(resumes)" 1
put gh-portal-412 'desk_asked={"at":1791520400,"head":"sha412","taken":null,"not_taken":true}' --by test
rc=$(run "$disp" poll 1)
ok "  a question about the ticket itself: silent"     "$(resumes)" 0
asked null; put gh-portal-412 status=queued --by dispatcher; search_doc acme/portal 412 sha412
rc=$(run "$disp" poll 1)
ok "answered, by a status written by hand: offered"   "$(offers)" 1

printf '\nThe answer of a joined Mac that cannot reach the other one\n'
fresh
cat > "$work/desk69" <<'SH'
#!/bin/sh
echo '{"error":"Tower cannot be reached. Nothing was done."}'; exit 69
SH
chmod +x "$work/desk69"
sed -i.bak "s#\"mode\": \"auto\"#\"mode\": \"auto\", \"command\": \"$work/desk69\"#" "$inst/config.json"
search_doc acme/portal 412 sha412
rc=$(run "$disp" poll 1)
ok "it is said in its own words"                      "$(says '"detail": "Tower cannot be reached. Nothing was done."')" yes
ok "  and no part of the tick fails"                  "$(count '"event": "error"')" 0

finish
