#!/bin/sh
# Review Desk and the dispatcher: a request is recorded on sight, and dismissals (DEV-945).
# One of six parts; the stand-ins and helpers are in lib-review-desk.sh.
. "$(dirname -- "$0")/lib-review-desk.sh"

# =============================================================================================
printf '\nDEV-945 -- the request is recorded the moment the poller sees it\n'
# Review Desk heard nothing about a review request until a session ran `review open`, so it
# could not say how many requests came in or which were never started. These assertions are
# about the GitHub source, which is why they are the first in this file to put a row in the
# search page: `$RDWORK/gh.search`, through the real `gh()` wrapper.

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "a request GitHub shows exits clean"                "$rc" 0
ok "  and is emitted as a review_request"              "$(count '"event": "review_request"')" 1
ok "  and is recorded in Review Desk"                  "$(opens)" 1
ok "  with the repository, pull request, head and ledger" "$(last_open)" \
  "review open --repo acme/portal --pr 412 --head sha412 --title=Retry --ledger gh-portal-412 --json"
ok "  the ledger id is this instance's own key"        "$(grep -c '^gh-portal-412$' "$work/rd.open.argv")" 1
ok "  and no ticket is invented for it"                "$(grep -c '^--ticket$' "$work/rd.open.argv")" 0

printf '\n  DEV-996: the request is recorded as a request, and the two writes are independent\n'
# A neutral repository slug in this block, so these lines add no client-looking name to a tracked
# file. Nothing in the fixtures is keyed by the repository, so it reads the same as its
# neighbours otherwise.
instance '{"mode":"auto"}'
search_doc o/r 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "the request is recorded as a request"              "$(grep -c '^review requested --repo o/r --pr 412 --requested-at [0-9]* --json$' "$work/rd.calls")" 1
ok "  and the round is still recorded as a round"      "$(opens)" 1
ok "  and the tick exits clean"                        "$rc" 0

# The independence that matters most, and the reason `tell_requested` does not touch
# `record_stopped`: until Review Desk ships the verb, EVERY build answers `review requested`
# with clap's refusal -- and that must not stop the poller recording rounds, which is what every
# instance already depends on.
instance '{"mode":"auto"}'
echo norequested > "$work/rd.requested.mode"
search_doc o/r 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "a build without the verb still records the round"  "$(opens)" 1
ok "  and says what is missing, once"                  "$(count '"call": "review requested"')" 1
ok "  and still offers the request for dispatch"       "$(count '"event": "review_request"')" 1
ok "  and the tick exits clean"                        "$rc" 0

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 "Retry failed webhook deliveries"
rc=$(run "$disp" poll 1)
ok "a title with spaces is ONE argument"               "$(grep -c '^--title=Retry failed webhook deliveries$' "$work/rd.open.argv")" 1

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 -
rc=$(run "$disp" poll 1)
ok "a row with no title is still recorded"             "$(opens)" 1
ok "  and --title is not passed empty"                 "$(grep -c '^--title' "$work/rd.open.argv")" 0

# The ordering the ticket is actually about: the record exists before anybody could have been
# dispatched. One file, so this is a comparison of line numbers rather than of two logs.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll_order)
first_open=$(grep -n '^review open ' "$work/rd.calls" | head -1 | cut -d: -f1)
first_said=$(grep -n '^emit review_request$' "$work/rd.calls" | head -1 | cut -d: -f1)
ok "the recording happens BEFORE the request is emitted" "$([ -n "$first_open" ] && [ -n "$first_said" ] && [ "$first_open" -lt "$first_said" ] && echo yes || echo no)" yes

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
put gh-portal-412 mode=review status=active repo=acme/portal number=412 session_id=live-9 --by test
session live-9
rc=$(run "$disp" poll 1)
# **DEV-962 reverses this, deliberately.** It used to read "a request a live session holds is
# NOT recorded", because `review open` on a started review's new head opened round N+1 -- so the
# poller stayed away and the worker spent the round when it next looked. A round is now a posted
# review, so an unposted one MOVES and the poller is the right caller: it is the one that sees
# the push every tick and the only one that can tell the Dispatcher not to dispatch.
ok "a request a live session holds IS recorded now"    "$(opens)" 1
ok "  and no round is spent on it"                     "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 1
ok "  and nothing is offered for it"                   "$(count '"event": "review_request"')" 0
no_sessions

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 --by test
rc=$(run "$disp" poll 1)
ok "a request whose session was lost IS recorded"      "$(opens)" 1

# **Recorded, dispatched, then the author pushes.** The sequence DEV-945's other half asked for:
# once a session is linked, `review open` on a new commit starts a round rather than moving the
# request, so a poller that went on recording would spend a round nobody asked for -- and
# `work list` would offer that round as a request of its own.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
put gh-portal-412 mode=review status=active repo=acme/portal number=412 session_id=live-2 --by dispatcher
link acme/portal 412 live-2
session live-2
search_doc acme/portal 412 sha999 Retry
rc=$(run "$disp" poll 1)
# Two writes for two ticks, and the second one MOVES rather than opening a round -- which is the
# whole of DEV-962 item 5. The claim this test was written to make is unchanged and is the third
# assertion: the review stays on its round.
ok "a push on a dispatched request moves its head"     "$(opens)" 2
ok "  and dispatches nothing"                          "$(count '"event": "review_request"')" 0
ok "  the review stays on its round"                   "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 1
ok "  and the session holding it is woken instead"     "$(count '"event": "review_head_moved"')" 1
no_sessions

# And the same when the LEDGER cannot say it: this entry carries no `session_id` -- a hand-written
# `lost` with none, which is also what a dashboard-started review looks like here -- so the guard
# doing the work is the session Review Desk itself reports on the review. The two together are
# why there are two tests: the ledger is immediate, and this one covers what it does not know.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
link acme/portal 412 dead-1
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 --by test
rc=$(run "$disp" poll 1)
ok "the session on the review is remembered"           "$(remembered gh-portal-412 session)" dead-1
search_doc acme/portal 412 sha999 Retry
age_marker 'gh-portal-412|review_request'
rc=$(run "$disp" poll 1)
ok "a push on a lost session's review spends no round" "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 1
# It is written to now -- the head moves -- and the ROUND is what the claim was always about.
# And it is a wake rather than an offer, because the review itself says somebody began it: the
# Dispatcher reads `session_live` and dispatches ONE replacement, linked to the same review.
ok "  being written to, which moves it"                "$(opens)" 2
ok "  and the move is a wake, not an offer"            "$(count '"event": "review_head_moved"')" 1
ok "  saying the session that began it is gone"        "$(says '"session_live": false')" yes

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 3)
ok "three ticks on one commit record once"             "$(opens)" 1
ok "  and the state remembers the commit"              "$(remembered gh-portal-412 head)" sha412
ok "  and the review it recorded"                      "$(remembered gh-portal-412 review)" 1
ok "  which it does not think dismissed"               "$(remembered gh-portal-412 dismissed)" False

# A new commit on a request nobody started MOVES it in Review Desk, which is why the mark is
# the pair and not the key: a dispatcher that recorded once per key would leave the record
# pointing at a commit the author has replaced.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
search_doc acme/portal 412 sha999 Retry
rc=$(run "$disp" poll 1)
ok "a new head commit is recorded again"               "$(opens)" 2
ok "  on the new commit"                               "$(last_open)" \
  "review open --repo acme/portal --pr 412 --head sha999 --title=Retry --ledger gh-portal-412 --json"
ok "  and the review did not move round"               "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 1

# The commit is remembered as GITHUB spelled it, which is the side the next tick compares. A
# head GitHub gave in upper case is still one recording: Review Desk lower-cases what it stores,
# so a dispatcher that remembered the answer rather than the question would see its own record
# disagree with the search on every tick and write to the store on every tick.
instance '{"mode":"auto"}'
search_doc acme/portal 412 SHA412UPPER Retry
rc=$(run "$disp" poll 3)
ok "a head GitHub spells in upper case records once"   "$(opens)" 1
ok "  remembered as GitHub spelled it"                 "$(remembered gh-portal-412 head)" SHA412UPPER
ok "  and Review Desk stored its own form"             "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["head"])' "$work/rd.opens.json")" sha412upper

# And the case the comparison exists for: a record seeded by the LOOK, which carries Review
# Desk's normalised spelling, against the commit GitHub is showing. Nothing has moved, so
# nothing is written -- and the two sides are spelled differently.
instance '{"mode":"auto"}'
preopen acme/portal 412 sha412upper 7
search_doc acme/portal 412 SHA412UPPER Retry
rc=$(run "$disp" poll 3)
ok "a looked-up commit in another case is the same commit" "$(opens)" 0
ok "  looked up once, not once a tick"                 "$(finds)" 1

# **Nothing is written to a review this poller has not looked at.** The first call on a key
# used to be the write, and a review somebody else opened -- the dashboard, another instance --
# may already have a session on it, which makes a push the next ROUND. So the first sight of a
# request LOOKS, and the look is a read.
instance '{"mode":"auto"}'
preopen acme/portal 412 oldhead 7 sess-dash
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "the first sight of a request looks first"          "$(finds)" 1
# The look's job changed with DEV-962 and is still the reason it happens first. It used to decide
# whether to WRITE; the write is now safe either way, and what the look supplies is whose review
# this is -- the `session_id` and `started` that decide whether the move is relayed to the session
# holding it or offered as work. A review opened from the dashboard has neither on this
# instance's ledger, which is the case the look exists for.
ok "  and the linked review is moved, not spent"       "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 1
ok "  while remembering what it found"                 "$(remembered gh-portal-412 review)" 7
ok "  including the session on it"                     "$(remembered gh-portal-412 session)" sess-dash
ok "  which makes the move a wake for that session"    "$(count '"event": "review_head_moved"')" 1
ok "  and offers the request to nobody else"           "$(count '"event": "review_request"')" 0

# The same look on a review nobody has started: the head moves, as it always did.
instance '{"mode":"auto"}'
preopen acme/portal 412 oldhead 7
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "an unstarted review it never opened is moved"      "$(opens)" 1
ok "  to the commit GitHub showed"                     "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["head"])' "$work/rd.opens.json")" sha412

# A pull request with no review at all: the look answers `reviews: []`, exit 0, and the write
# creates it. That is the ordinary case and it must not read as a failure.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "a pull request with no review is looked up"        "$(finds)" 1
ok "  and then created"                                "$(opens)" 1
ok "  with nothing said about it"                      "$(count review_desk_unavailable)" 0
rc=$(run "$disp" poll 1)
ok "  and not looked up again once recorded"           "$(finds)" 1

# **A build with no `review find` records without looking**, which is the behaviour that
# preceded the look. Looking guards against spending a round on a review somebody else opened;
# recording at all is the ticket, so the look is what degrades, loudly and once -- and the
# `--ledger` retry for old builds stays reachable, which it was not when this stopped recording.
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo oldfind > "$work/rd.find.mode"
rc=$(run "$disp" poll 1)
ok "a build with no \`review find\` still records"      "$(opens)" 2
ok "  looking once, not once per request"              "$(finds)" 1
ok "  and says the look is unavailable, once"          "$(count '"event": "review_desk_unavailable"')" 1
ok "  naming the call"                                 "$(says '"call": "review find"')" yes
ok "  and both requests are dispatched"                "$(count '"event": "review_request"')" 2

# A look REFUSED for this pull request is a different fact: the look is available and this
# request could not be looked at, so nothing is written to it and the page carries on.
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo refused > "$work/rd.find.mode"
rc=$(run "$disp" poll 1)
ok "a refused look writes nothing"                     "$(opens)" 0
ok "  is reported once for the repository"             "$(count '"event": "review_desk_unavailable"')" 1
ok "  as a refusal, with one request as its example"   "$(says '"example": true')" yes
ok "  and both requests are still dispatched"          "$(count '"event": "review_request"')" 2

# A look that cannot be made stops the recording: a write nobody could look at first is the
# thing the look exists to prevent.
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo broken > "$work/rd.find.mode"
rc=$(run "$disp" poll 1)
ok "a broken look writes nothing"                      "$(opens)" 0
ok "  is asked once a tick"                            "$(finds)" 1
ok "  and is said, naming the call"                    "$(says '"call": "review find"')" yes

printf '\n  a Review Desk that is off, absent, broken or older\n'

instance '{"mode":"off"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "off records nothing"                               "$(opens)" 0
ok "  and says nothing about review_desk"              "$(count review_desk)" 0
ok "  and still emits the request"                     "$(count '"event": "review_request"')" 1

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
hide
rc=$(run "$disp" poll 1)
ok "an absent Review Desk exits clean"                 "$rc" 0
ok "  records nothing"                                 "$(opens)" 0
ok "  adds no notice under auto"                       "$(count review_desk_unavailable)" 0
ok "  and still emits the request"                     "$(count '"event": "review_request"')" 1
show

instance '{"mode":"on"}'
search_doc acme/portal 412 sha412 Retry
hide
rc=$(run "$disp" poll 1)
ok "under \`on\` an absent one is loud exactly once"     "$(count '"event": "review_desk_unavailable"')" 1
ok "  which is the notice this file already had"       "$(says '"state": "absent"')" yes
show

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo broken > "$work/rd.mode"
rc=$(run "$disp" poll 1)
ok "a broken Review Desk exits clean"                  "$rc" 0
ok "  nothing is recorded"                             "$(recorded_count)" 0
ok "  and the notice is still one notice"              "$(count '"event": "review_desk_unavailable"')" 1

# Broken on one tick, mended on the next. The mark is written only when the call succeeded, so
# an install that is fixed is used on the very next poll -- the rule the rest of this file keeps
# for READING Review Desk, kept here for writing to it.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo broken > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "a \`review open\` that fails records nothing"        "$(recorded_count)" 0
echo ok > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "  and is tried again on the next tick"             "$(opens)" 2
ok "  which records it"                                "$(remembered gh-portal-412 head)" sha412

# One install answers for every request, so an absent or broken one is asked ONCE a tick. At a
# 30s timeout the alternative is one stalled tick per page of requests.
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo broken > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "two requests and a broken \`review open\`: asked once" "$(opens)" 1
echo ok > "$work/rd.open.mode"
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
rc=$(run "$disp" poll 1)
ok "  where a working one records both"                "$(opens)" 2

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo oldledger > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "an older Review Desk refusing --ledger exits clean" "$rc" 0
ok "  is retried once, without the flag"               "$(opens)" 2
ok "  and the second call carries no ledger id"        "$(last_open)" \
  "review open --repo acme/portal --pr 412 --head sha412 --title=Retry --json"
ok "  the request is recorded all the same"            "$(remembered gh-portal-412 head)" sha412
ok "  and nothing extra is said about it"              "$(count review_desk_unavailable)" 0

# **A build with no `--ledger` has no MOVE either**, so the head is not followed on it: one
# `review open` on a new commit would be a second unstarted review for one request, which is
# the thing DEV-945's other half exists to prevent. Recorded once, then left alone -- the
# behaviour that preceded this branch, which is where every degradation here lands.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo oldledger > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "an older build records the request once"           "$(opens)" 2
ok "  and is remembered as old"                        "$(remembered gh-portal-412 old)" True
search_doc acme/portal 412 sha999 Retry
age_marker 'gh-portal-412|review_request'
rc=$(run "$disp" poll 1)
# The ROUND, not the number of rows: this store keeps one row per pull request because a new
# round replaces the one before it, so a second review shows as round 2. The first draft of
# this counted rows and would have passed without the guard.
ok "  a push on it opens no second review"             "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 1
ok "  and the request is still dispatched"             "$(count '"event": "review_request"')" 1

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo refused > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "a refusal that is not about the flag is not retried" "$(opens)" 1
ok "  records nothing"                                 "$(recorded_count)" 0
# Said, and said once: no other voice covers a refusal of ONE recording, and a refusal that
# repeats would otherwise leave the Reviews page reading "no requests came in".
ok "  is reported once"                                "$(count '"event": "review_desk_unavailable"')" 1
ok "  as a refusal"                                    "$(says '"state": "refused"')" yes
ok "  naming the pull request"                         "$(says '"number": 412')" yes
ok "  and Review Desk's own words"                     "$(says 'no repository acme/portal')" yes
rc=$(run "$disp" poll 2)
ok "  and not again inside the window"                 "$(count '"event": "review_desk_unavailable"')" 0
ok "  though the recording is tried each tick"         "$(opens)" 3

# A refusal is almost never about one request: a store that does not know the repository refuses
# every request in it. One voice per repository, naming one of them as an example.
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo refused > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "two refusals in one repository are one notice"     "$(count '"event": "review_desk_unavailable"')" 1
ok "  which says the request it names is an example"   "$(says '"example": true')" yes
ok "  and both were still attempted"                   "$(opens)" 2

# A build with no `review show`: the answer is about the BUILD, so it is asked once a tick rather
# than once per recorded request, and recording itself carries on.
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
rc=$(run "$disp" poll 1)
echo oldshow > "$work/rd.show.mode"
rc=$(run "$disp" poll 1)
ok "a build with no \`review show\` is asked once a tick" "$(shows)" 1
rc=$(run "$disp" poll 1)
ok "  and once on the next tick, not once per request" "$(shows)" 2

# JSON that parses and is not an object. Every other strange answer here is called broken, said
# once and dispatched around; this one used to be an AttributeError in the middle of the tick,
# which would have emitted no review request at all.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo notobject > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "an answer that is not an object exits clean"       "$rc" 0
ok "  throws nothing"                                  "$(count '"event": "error"')" 0
ok "  records nothing"                                 "$(recorded_count)" 0
ok "  and the request is still emitted"                "$(count '"event": "review_request"')" 1

printf '\n  an instance the reading pass asks nothing for\n'
# `review_desk_repos` answers nothing for an instance whose map is unedited and whose ledger is
# empty, so the `review_desk` pass returns before probing anything -- and "broken is loud in
# every mode but off" had nothing to be loud about. The recording path now runs on that
# instance, so the fact exists, and exactly one voice says it.
NOMAP=1 instance '{"mode":"on"}'
search_doc acme/portal 412 sha412 Retry
echo broken > "$work/rd.mode"
rc=$(run "$disp" poll 1)
ok "a broken install is loud with no repositories"     "$(count '"event": "review_desk_unavailable"')" 1
ok "  naming it broken"                                "$(says '"state": "broken"')" yes
ok "  and exits clean"                                 "$rc" 0
NOMAP=1 instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
hide
rc=$(run "$disp" poll 1)
ok "an absent one stays silent under auto"             "$(count review_desk_unavailable)" 0
show
NOMAP=1 instance '{"mode":"on"}'
search_doc acme/portal 412 sha412 Retry
hide
rc=$(run "$disp" poll 1)
ok "  and is loud under \`on\`, once"                   "$(count '"event": "review_desk_unavailable"')" 1
show
# **A truncated page is where this matters most, and is where it was missing.** A page at the
# query's limit is FULL, so the loop runs and the recordings are attempted -- but the tick
# returns before committing anything, and the notice used to be on the far side of that return.
NOMAP=1 instance '{"mode":"on"}'
search_page acme/portal 50 60
echo broken > "$work/rd.mode"
rc=$(run "$disp" poll 1)
ok "a truncated page still reports a broken install"   "$(count '"event": "review_desk_unavailable"')" 1
ok "  and still says the page was truncated"           "$(count '"event": "source_empty"')" 1
ok "  and still emits the requests it did see"         "$(count '"event": "review_request"')" 50

# **One subcommand can fail while the other answers.** `work list` is a read and `review open`
# is a write, so write contention with the dashboard breaks one and not the other -- and the
# reading pass has nothing to say about a write it never makes. The recording path says it.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
echo broken > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "a broken \`review open\` is reported on its own"    "$(count '"event": "review_desk_unavailable"')" 1
ok "  as broken"                                       "$(says '"state": "broken"')" yes
ok "  naming the repository it was met on"             "$(says '"repo": "acme/portal"')" yes
ok "  and the call that failed"                        "$(says '"call": "review open"')" yes
ok "  while the work list is still read"               "$(grep -c '^work list' "$work/rd.calls")" 1

# With a repository to ask about, BOTH paths meet the same broken install and it is still one
# line: they share the event, the mode rule and the rate-limit mark.
instance '{"mode":"on"}'
search_doc acme/portal 412 sha412 Retry
echo broken > "$work/rd.mode"
rc=$(run "$disp" poll 1)
ok "with repositories it is still one notice"          "$(count '"event": "review_desk_unavailable"')" 1

# **A dismissed review whose worker died.** The dismissal must be read and honoured for every
# request that could be DISPATCHED, which is a wider set than the requests that are written to:
# this entry carries a `session_id`, so nothing may write to its review, and it is `lost`, so a
# replacement is exactly what the poller would otherwise ask for.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
dismiss acme/portal 412 "the pull request was closed unmerged"
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 session_id=dead-9 --by test
age_marker 'gh-portal-412|review_request'
rc=$(run "$disp" poll 1)
ok "a dismissed review with a dead session is read"    "$(shows)" 1
ok "  and is not dispatched"                           "$(count '"event": "review_request"')" 0
ok "  and the dismissal is said"                       "$(count '"event": "review_dismissed"')" 1
ok "  with nothing written to it"                      "$(opens)" 1

# And the id can come from the LEDGER, which is the only source for a review this poller never
# recorded: a worker writes `review_desk_id` on its entry before anything else.
# **Reached through a REFUSED look, which is the one shape that leaves no review id anywhere
# but the ledger.** Before DEV-962 this test drove it through a linked session, because `linked`
# took the write away and left the read; the write is now safe on a linked review, so the only
# thing that still takes it away is a look that did not happen -- and `looked` is exactly that
# flag. The ledger is then the sole source of the id, which is what this asserts.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 session_id=dead-9 review_desk_id=11 --by worker
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
echo refused > "$work/rd.find.mode"
rc=$(run "$disp" poll 1)
ok "a review only the ledger knows the id of is read"  "$(shows)" 1
ok "  and nothing was written to it"                   "$(opens)" 0

# An exit-0 answer this file cannot read is BROKEN, said, and stopped -- because nothing lands
# in the record, so the commit never matches, so the next tick would write again, and the next.
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo notobject > "$work/rd.open.mode"
rc=$(run "$disp" poll 2)
ok "an unreadable answer is asked once a tick"         "$(opens)" 2
ok "  and said once"                                   "$(count '"event": "review_desk_unavailable"')" 1
ok "  as too old to use"                               "$(says 'too old to use')" yes

# A title beginning with a hyphen. clap reads a separate value starting with `-` as a flag it
# has never heard of, which this file would read as "no `--ledger` on this build", retry, fail
# the same way, and report a refusal -- for every tick that pull request stayed open.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 "-fix the thing"
rc=$(run "$disp" poll 1)
ok "a title beginning with a hyphen is recorded"       "$(remembered gh-portal-412 head)" sha412
ok "  as one argument carrying its own flag"           "$(grep -c '^--title=-fix the thing$' "$work/rd.open.argv")" 1
ok "  with no refusal reported"                        "$(count review_desk_unavailable)" 0

printf '\n  one request reaches the Dispatcher once\n'
# A recorded request IS `review_requested` on `work list`, so without these three guards the
# same request arrives as `review_request` from GitHub and `review_desk_requested` from Review
# Desk in one tick, and two sessions could land on one review.

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
rc=$(run "$disp" poll 1)
ok "a request GitHub showed is emitted once"           "$(count '"event": "review_request"')" 1
ok "  and not a second time by Review Desk"            "$(count '"event": "review_desk_requested"')" 0

# The same, with a ledger entry on the key, which is what tells THIS guard apart from the
# no-such-entry one below: a review whose session was lost is work either source may name, and
# the only thing stopping it being named twice is that GitHub named it first.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 --by test
rc=$(run "$disp" poll 1)
ok "a lost review GitHub still requests is emitted once" "$(count '"event": "review_request"')" 1
ok "  and not a second time by Review Desk"            "$(count '"event": "review_desk_requested"')" 0

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
put gh-portal-412 mode=review status=skipped repo=acme/portal number=412 --by principal
rc=$(run "$disp" poll 1)
ok "a skipped request is recorded"                     "$(opens)" 1
ok "  and offered to nobody"                           "$(count '"event": "review_desk_requested"')" 0
ok "  nor emitted as a request"                        "$(count '"event": "review_request"')" 0

# The same skip with GitHub silent, which is the shape that outlives the request: the poller's
# own row stays on the work list for ever until the developer dismisses it.
instance '{"mode":"auto"}'
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
put gh-portal-412 mode=review status=skipped repo=acme/portal number=412 --by principal
rc=$(run "$disp" poll 1)
ok "a skipped request GitHub no longer shows stays quiet" "$(count '"event": "review_desk_requested"')" 0

instance '{"mode":"auto"}'
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
rc=$(run "$disp" poll 1)
ok "a recorded request with no ledger entry is not offered" "$(count '"event": "review_desk_requested"')" 0
# The control, and without it the assertion above would pass for a dispatcher that had simply
# stopped dispatching from Review Desk: a review the DASHBOARD opened carries no ledger id, and
# it must still reach a session.
instance '{"mode":"auto"}'
work_doc review_requested 11 acme/portal 412
rc=$(run "$disp" poll 1)
ok "  where a dashboard review still is"               "$(count '"event": "review_desk_requested"')" 1

# A `work list` item whose `ledger_id` is not a string. Nothing here type-checks it, and the
# key-case comparison would otherwise raise out of the per-repository loop and lose the whole
# Review Desk pass for that tick.
instance '{"mode":"auto"}'
python3 -c "
import json, pathlib, sys
doc = {'work': [{'kind': 'review_requested', 'review_id': 11, 'repo': 'acme/portal', 'pr': 412,
                 'head_sha': 'sha412', 'round': 1, 'sign_off': None, 'session_id': None,
                 'ledger_id': 412, 'entered_at': 1791520282, 'note': None,
                 'nit_ticket_status': 'none', 'nit_ticket_requested_at': None}]}
pathlib.Path(sys.argv[1]).write_text(json.dumps(doc))" "$work/rd.work"
rc=$(run "$disp" poll 1)
ok "a non-string ledger id does not throw"             "$(count '"event": "error"')" 0
ok "  and exits clean"                                 "$rc" 0

# **The look, on a repository GitHub spells with capitals.** `review find` is the one `--repo`
# Review Desk does not normalise, and it echoes the query back, so a mismatch answers "no review
# here" and looks like an answer. The stand-in is case-sensitive in the same way the real binary
# is -- measured -- which is what makes this assertion mean anything.
instance '{"mode":"auto"}'
preopen acme/portal 412 oldhead 7 sess-dash
search_doc Acme/Portal 412 Retry
rc=$(run "$disp" poll 1)
ok "the look finds a review on a mixed-case slug"      "$(remembered gh-Portal-412 review)" 7
ok "  so the session on it is found too"               "$(remembered gh-Portal-412 session)" sess-dash
ok "  and no round is spent"                           "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["round"])' "$work/rd.opens.json")" 1
ok "  and the move is relayed to that session"         "$(count '"event": "review_head_moved"')" 1

# **A repository GitHub spells with capitals.** The two sources key the same pull request
# differently — GitHub's `nameWithOwner` as registered, Review Desk's `repo` lower-cased — so
# this is the case where comparing the keys as strings misses and both sources speak. No ledger
# id on the item, because that is the shape where `review_desk_item` has to derive the key.
instance '{"mode":"auto"}'
search_doc Acme/Portal 412 sha412 Retry
work_doc review_requested 11 acme/portal 412
rc=$(run "$disp" poll 1)
ok "a mixed-case repository is recorded once"          "$(opens)" 1
ok "  the request is emitted once"                     "$(count '"event": "review_request"')" 1
ok "  and Review Desk does not offer it again"         "$(count '"event": "review_desk_requested"')" 0

# **A key somebody has already decided about is offered to nobody**, and `skipped` is only one
# of the three. `deferred` is the status this file itself defines as "never dispatched again",
# and recording on sight is what gave it a `review_requested` item to be offered through. GitHub
# is silent in these, which is the tick where the first guard cannot help.
for decided in skipped deferred merged; do
  instance '{"mode":"auto"}'
  work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
  put gh-portal-412 mode=review status=$decided repo=acme/portal number=412 --by test
  rc=$(run "$disp" poll 1)
  ok "a $decided key is not offered for dispatch"      "$(count '"event": "review_desk_requested"')" 0
done

# **A status the GitHub pass says nothing about is not suppressed.** `done`, `stopped` and
# `blocked` are ALIVE, so the GitHub pass emits nothing for them and the recording never runs;
# if the Review Desk pass went quiet too, a review whose worker stopped before writing a brief
# would stall with no source speaking for it. SKILL.md names that fifteen-minute re-offer as
# the net under a session that keeps dying.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
put gh-portal-412 mode=review status=stopped repo=acme/portal number=412 session_id=gone-1 --by test
no_sessions
rc=$(run "$disp" poll 1)
ok "a stopped review GitHub still requests is offered" "$(count '"event": "review_desk_requested"')" 1
ok "  and the GitHub pass said nothing for it"         "$(count '"event": "review_request"')" 0

# A lost session's review, which carries a ledger id AND an entry: still work, and the one case
# that tells the ledger-entry test apart from a test on the ledger id alone.
instance '{"mode":"auto"}'
work_doc review_requested 11 acme/portal 412 1791520282 gh-portal-412
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 --by test
rc=$(run "$disp" poll 1)
ok "  and so is one whose session was lost"            "$(count '"event": "review_desk_requested"')" 1

# The other four kinds are about a review in progress, and GitHub goes on showing the request
# for the whole of it. None of the three guards may touch them.
for kind in brief_settled draft_sent_back draft_approved nits_to_ticket; do
  instance '{"mode":"auto"}'
  search_doc acme/portal 412 sha412 Retry
  work_doc "$kind" 11 acme/portal 412 1791520282 gh-portal-412
  echo '{"state":"OPEN"}' > "$work/pr.412.json"
  rc=$(run "$disp" poll 1)
  ok "a requested PR still relays $kind"               "$(count '"event": "review_desk_resume"')" 1
done

printf '\n  a review the developer dismissed is not dispatched\n'
# review-desk 5dae8f6. A dismissal is the dashboard's API and has no command line at all, which
# is why `dismiss` above edits the stand-in's store directly: there is no command for this file
# to call even if it wanted one. Review Desk's own `work list` already leaves a dismissed review
# out, so this is the GITHUB source being told -- GitHub goes on requesting the review, because
# dismissing is not withdrawing.

instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "an undismissed request is dispatched as before"    "$(count '"event": "review_request"')" 1
dismiss acme/portal 412 "the pull request was closed unmerged"
rc=$(run "$disp" poll 2)
ok "once dismissed, the request is read not opened"    "$(shows)" 1
ok "  and no request is emitted for it"                "$(count '"event": "review_request"')" 0
ok "  the dismissal is said once"                      "$(count '"event": "review_dismissed"')" 1
ok "  naming the review"                               "$(says '"review_desk_id": 1')" yes
ok "  and the developer's reason"                      "$(says 'the pull request was closed unmerged')" yes
ok "  with the page it is on"                          "$(says 'reviews/1')" yes
ok "  and the state remembers it"                      "$(remembered gh-portal-412 dismissed)" True
rc=$(run "$disp" poll 1)
ok "a later tick says nothing and dispatches nothing"  "$(( $(count '"event": "review_dismissed"') + $(count '"event": "review_request"') ))" 0

# The other way the dismissal arrives: the author pushes BEFORE anything here knows about the
# dismissal, so the request is recorded again and `review open`'s own answer carries it.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
dismiss acme/portal 412 "a duplicate of 411"
search_doc acme/portal 412 sha999 Retry
rc=$(run "$disp" poll 1)
ok "a push before it is known records again"           "$(opens)" 2
ok "  on the new commit"                               "$(remembered gh-portal-412 head)" sha999
ok "  it is still dismissed"                           "$(remembered gh-portal-412 dismissed)" True
ok "  said once, with that reason"                     "$(count 'a duplicate of 411')" 1
ok "  and nothing is dispatched"                       "$(count '"event": "review_request"')" 0
ok "  without reading the review as well"              "$(shows)" 0

# And once it IS known, a push does not reach it at all. `review open` would move a dismissed
# review's head -- Review Desk allows it -- but it writes, on a row the developer took out of
# play, which is the `last_activity_at` harm this file keeps arranging itself to avoid.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$disp" poll 1)
ok "the dismissal is known"                            "$(remembered gh-portal-412 dismissed)" True
search_doc acme/portal 412 sha999 Retry
rc=$(run "$disp" poll 1)
ok "a push on a known dismissal writes nothing"        "$(opens)" 1
ok "  the record still names the commit it was told"   "$(remembered gh-portal-412 head)" sha412
ok "  and still dispatches nothing"                    "$(count '"event": "review_request"')" 0
# Restored, with the author's commit still ahead of the record: the two are out of step, and the
# very next tick is where moving it belongs.
restore acme/portal 412
age_marker 'review_desk|dismissal|gh-portal-412'
age_marker 'gh-portal-412|review_request'
# TWO ticks, and the order is the behaviour: the first learns the restore and dispatches the
# request, the second sees the record and the search disagree about the commit and moves it.
rc=$(run "$disp" poll 2)
ok "a restore dispatches the request again"            "$(count '"event": "review_request"')" 1
ok "  and the next tick moves it to the new commit"    "$(remembered gh-portal-412 head)" sha999
ok "  which is one write, now that it is wanted"       "$(opens)" 2

# Restored. The read is on `reemit_after_secs`, which is the cadence everything else in this
# file re-asks on, so the clock is moved rather than waited out.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$disp" poll 1)
ok "a dismissed request stops the dispatch"            "$(count '"event": "review_request"')" 0
restore acme/portal 412
rc=$(run "$disp" poll 1)
ok "  and a restore is not seen before it is asked for" "$(count '"event": "review_request"')" 0
age_marker 'review_desk|dismissal|gh-portal-412'
# And the re-emission clock, which is a different one: the request was emitted before it was
# dismissed, and `reemit_after_secs` governs saying it again whatever happened in between.
age_marker 'gh-portal-412|review_request'
rc=$(run "$disp" poll 1)
ok "a restored request is dispatched again"            "$(count '"event": "review_request"')" 1
ok "  and the state no longer calls it dismissed"      "$(remembered gh-portal-412 dismissed)" False
# Dismissed a second time: a new decision about the same request, so it is said again.
dismiss acme/portal 412 "closed again"
age_marker 'review_desk|dismissal|gh-portal-412'
rc=$(run "$disp" poll 1)
ok "a second dismissal is said again"                  "$(count '"event": "review_dismissed"')" 1
ok "  with the second reason"                          "$(says 'closed again')" yes

# A Review Desk older than the dismissal field answers without the two keys, which reads as not
# dismissed -- which is exactly how this behaved before dismissal existed.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "no dismissal field at all is not a dismissal"      "$(remembered gh-portal-412 dismissed)" False
ok "  and the request is dispatched"                   "$(count '"event": "review_request"')" 1

# A review that is GONE: the developer deleted one that never started. Forgotten rather than
# remembered as missing, so the next tick records the request again from GitHub.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
delete acme/portal 412
rc=$(run "$disp" poll 1)
ok "a deleted review is forgotten"                     "$(recorded_count)" 0
age_marker 'gh-portal-412|review_request'
rc=$(run "$disp" poll 1)
ok "  and the request is recorded again"               "$(opens)" 2
ok "  and still dispatched"                            "$(count '"event": "review_request"')" 1

# A build with no `review show` at all refuses it as a usage error, which must not be read as a
# review that is gone: forgetting the record would send every tick back to `review open`, and
# that writes.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
echo oldshow > "$work/rd.show.mode"
rc=$(run "$disp" poll 2)
ok "a build with no \`review show\` is not a deleted review" "$(remembered gh-portal-412 head)" sha412
ok "  and it is said, once, naming the call"           "$(count '"event": "review_desk_unavailable"')" 1
ok "  with what it costs: a dismissal cannot be read" "$(says 'a dismissal')" yes
ok "  so nothing is recorded again"                    "$(opens)" 1
ok "  and the request is still dispatched"             "$(remembered gh-portal-412 dismissed)" False

# An exit-0 `review show` whose answer carries no review is BROKEN, said once, and asked no
# more that tick -- the same rule the write path has. Without it the window was cleared on
# every tick and the dismissal guard was silently dead on such a build.
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
rc=$(run "$disp" poll 1)
echo notobject > "$work/rd.show.mode"
rc=$(run "$disp" poll 1)
ok "an unreadable \`review show\` is asked once a tick"  "$(shows)" 1
ok "  and said once"                                   "$(count '"event": "review_desk_unavailable"')" 1
ok "  naming the call that failed"                     "$(says '"call": "review show"')" yes
rc=$(run "$disp" poll 1)
ok "  and not asked twice per request after that"      "$(shows)" 2

# A refusal that is about neither the command nor the row -- a locked database -- leaves the
# record exactly where it was. Only `not_found` means a review that is gone, which is what
# `review_desk_run` says in as many words.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
echo locked > "$work/rd.show.mode"
rc=$(run "$disp" poll 1)
ok "a locked database forgets nothing"                 "$(remembered gh-portal-412 head)" sha412
ok "  and writes nothing again"                        "$(opens)" 1

# **A broken read stops reading and nothing else.** One recorded key whose `review show` times
# out must not leave every new request on the page unrecorded -- that is the gap DEV-945 exists
# to close, and one flag for both calls is how it opened.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
echo broken > "$work/rd.show.mode"
search_pair acme/portal 412 sha412 413 sha413
rc=$(run "$disp" poll 1)
ok "a broken read still records a new request"         "$(remembered gh-portal-413 head)" sha413
ok "  and says so against the call that failed"        "$(says '"call": "review show"')" yes
ok "  naming the repository, not just its name"        "$(says '"repo": "acme/portal"')" yes

# A request dismissed on the first tick still counts as backlog, so a restore later in the same
# process asks before dispatching like everything else that was waiting when the poller started.
instance '{"mode":"auto"}'
preopen acme/portal 412 sha412 7
dismiss acme/portal 412 "closed unmerged"
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "a request dismissed at start-up is not dispatched" "$(count '"event": "review_request"')" 0
ok "  but is remembered as backlog"                    "$(python3 -c 'import json,sys;print("gh-portal-412" in json.load(open(sys.argv[1]))["review_backlog"])' "$inst/runtime/poll-state.json")" True
restore acme/portal 412
age_marker 'review_desk|dismissal|gh-portal-412'
rc=$(run "$disp" poll 1)
ok "  so a restore asks before dispatching"            "$(says '"backlog": true')" yes

# **A strange `review find` on one NEW request must not cancel the dismissal read for the keys
# already recorded.** `find_request` runs only for a key with no record, so the requests it can
# poison are precisely the ones that never needed it -- and the shape is not transient: it
# recurs every tick, so the dismissal guard would be dead for the life of the install.
instance '{"mode":"auto"}'
search_doc acme/portal 413 sha413 Retry
rc=$(run "$disp" poll 1)
dismiss acme/portal 413 "closed unmerged"
search_pair acme/portal 412 sha412 413 sha413
echo notobject > "$work/rd.find.mode"
rc=$(run "$disp" poll 1)
ok "a strange look still leaves the read running"      "$(shows)" 1
ok "  so the dismissal is still learned"               "$(remembered gh-portal-413 dismissed)" True
ok "  and nothing was written for the new request"     "$(opens)" 1
ok "  with the look reported once"                     "$(count '"event": "review_desk_unavailable"')" 1

# And the old-build fact belongs to the key that measured it, not to the tick: as a tick-wide
# flag it stamped every key recorded after it, and a key marked old never has its head followed
# again.
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo oldledger > "$work/rd.open.mode"
rc=$(run "$disp" poll 1)
ok "an old build marks both keys it measured"          "$(remembered gh-portal-413 old)" True
instance '{"mode":"auto"}'
search_pair acme/portal 412 sha412 413 sha413
echo oldledger > "$work/rd.open.mode"
echo 412 > "$work/rd.open.oldfor"
rc=$(run "$disp" poll 1)
ok "the key that met the old answer is marked old"     "$(remembered gh-portal-412 old)" True
ok "  and the one after it is not"                     "$(remembered gh-portal-413 old)" False

# **The key whose own look failed is still read.** The ledger may hold the review id, and a
# dismissal readable from it must not be lost because the look for that same key came back
# unreadable -- which would also make the key record-less again next tick, for ever.
instance '{"mode":"auto"}'
preopen acme/portal 412 sha412 7
dismiss acme/portal 412 "closed unmerged"
search_doc acme/portal 412 sha999 Retry
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 review_desk_id=7 --by worker
echo notobject > "$work/rd.find.mode"
rc=$(run "$disp" poll 1)
ok "a failed look still reads the dismissal"           "$(shows)" 1
ok "  which is honoured"                               "$(remembered gh-portal-412 dismissed)" True
ok "  nothing is written to it"                        "$(opens)" 0
ok "  and nothing is dispatched for it"                "$(count '"event": "review_request"')" 0

# And a read with no record of its own stores the commit REVIEW DESK holds, not GitHub's: the
# record is compared against GitHub next tick, so a commit the store was never given would read
# as "already recorded" and the request would never be written again.
instance '{"mode":"auto"}'
preopen acme/portal 412 sha412 7
search_doc acme/portal 412 sha999 Retry
put gh-portal-412 mode=review status=lost repo=acme/portal number=412 review_desk_id=7 --by worker
echo notobject > "$work/rd.find.mode"
rc=$(run "$disp" poll 1)
ok "a read with no record keeps Review Desk's commit"  "$(remembered gh-portal-412 head)" sha412
echo ok > "$work/rd.find.mode"
age_marker 'gh-portal-412|review_request'
rc=$(run "$disp" poll 1)
ok "  so the next healthy tick moves the head"         "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["acme/portal#412"]["head"])' "$work/rd.opens.json")" sha999

# A read that failed does not spend the window: `due` writes its marker when it is evaluated,
# so without clearing it a Review Desk broken for one tick would put the next read fifteen
# minutes away -- and a dismissal made in between would be dispatched for all of it.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
echo broken > "$work/rd.show.mode"
rc=$(run "$disp" poll 1)
ok "a read that failed is asked again next tick"       "$(shows)" 1
echo ok > "$work/rd.show.mode"
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$disp" poll 1)
ok "  without waiting out the interval"                "$(shows)" 2
ok "  and the dismissal is then honoured"              "$(remembered gh-portal-412 dismissed)" True

# A dismissal is held nowhere else, so the prune that follows a tick GitHub answered empty must
# not take it: the next tick that saw the request would go back to `review open`, which WRITES,
# on a record the developer took out of play.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$disp" poll 1)
rm -f "$work/gh.search"
# TWO ticks, because one zero is not believed: `trust_empty` commits an empty result only on the
# second consecutive one, so a single empty tick never reaches the prune and this assertion
# would pass without the prune keeping anything. It did, in the first draft of it.
rc=$(run "$disp" poll 2)
ok "two empty ticks prune, and keep the dismissal"     "$(remembered gh-portal-412 dismissed)" True
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
ok "  so the request is not written again"             "$(opens)" 1
ok "  and is still not dispatched"                     "$(count '"event": "review_request"')" 0

# A read that cannot be made leaves the dismissal where it was. Not knowing is not a restore.
instance '{"mode":"auto"}'
search_doc acme/portal 412 sha412 Retry
rc=$(run "$disp" poll 1)
dismiss acme/portal 412 "closed unmerged"
rc=$(run "$disp" poll 1)
echo broken > "$work/rd.show.mode"
age_marker 'review_desk|dismissal|gh-portal-412'
rc=$(run "$disp" poll 1)
ok "a broken read leaves the dismissal standing"       "$(remembered gh-portal-412 dismissed)" True
ok "  and still dispatches nothing"                    "$(count '"event": "review_request"')" 0
ok "  and exits clean"                                 "$rc" 0

printf '\n  what the Dispatcher is told about all this\n'
ok "SKILL.md says a request is recorded on sight"      "$(grep -c 'recorded the moment your poller sees it' "$skill_md")" 1
ok "  that dispatching is unchanged"                   "$(grep -c 'Nothing changes about dispatching' "$skill_md")" 1
ok "  that one request still reaches it once"          "$(grep -c 'One request still reaches you once' "$skill_md")" 1
ok "  that a dismissed review is not dispatched"       "$(grep -c 'dismissed is not dispatched' "$skill_md")" 1
ok "  and that a linked session stops the recording"   "$(grep -c 'any session has been linked to is left alone' "$skill_md")" 1
ok "  and names the event, in prose and as a row"      "$(grep -c 'review_dismissed' "$skill_md")" 2
ok "  that a refusal is a state, with its example"    "$(grep -c 'name \*\*one example\*\* rather than the extent' "$skill_md")" 1
ok "  and that a hung install may say one line per call" "$(grep -c 'may say one line per call' "$skill_md")" 1
ok "  that dismiss, restore and delete are the developer's" "$(grep -c "are your principal.s, from the page" "$skill_md")" 1
ok "  with no command line for any of them"            "$(grep -c 'no command line for any of them' "$skill_md")" 1
ok "  and it tells nobody to dispatch a dismissed one" "$(grep -c 'do not offer to dispatch it' "$skill_md")" 1

printf '\n  only the developer signs off\n'
ok "nothing in the dispatcher dismisses, deletes, restores or approves" \
   "$(grep -cE '"(dismiss|delete|restore|approve)"' "$disp")" 0
ok "  and the only commands it runs of Review Desk are these" \
   "$(grep -o 'review_desk_run(rd, [^,)]*' "$disp" | sed 's/.*run(rd, //' | sort -u | tr '\n' ' ')" \
   '"--version" "db" "draft" "harvest" "message" "review" "work" *facts '
# DEV-1141. `message list` is a read, and `message read` marks a send-back note delivered,
# which is the one write it makes and the one this pins: never `message reply`, which is the
# session's own voice, and there is no command that writes the developer's. DEV-1368 asks
# `message reply --help`, which writes nothing -- so `reply` appears, and only ever with it.
ok "  and of \`message\`, only \`list\`, \`read\` and \`reply\`" "$(grep -oE '"message", "[a-z]+"' "$disp" | sort -u | tr '\n' ' ')" '"message", "list" "message", "read" "message", "reply" '
ok "  where \`reply\` is only ever \`--help\`"           "$(grep -oE '"message", "reply"(, "[^"]+")?' "$disp" | sort -u | tr '\n' ' ')" '"message", "reply", "--help" '
ok "  where \`facts\` is \`review open\` and nothing else"  "$(grep -c '"review", "open", "--repo"' "$disp")" 1
# Two callers: the dismissal read, and DEV-2003's look at whether another Mac has let go of one.
ok "  and the only \`review\` it reads with is \`show\`"    "$(grep -c '"review", "show", "--review"' "$disp")" 2
# DEV-2003: taking a review has a runner of its own, and these are all the commands it is given.
ok "  taking runs \`take\`, \`release\` and \`show\`, no more" \
   "$(grep -o 'take_call(rd, "[a-z]*"' "$disp" | sed 's/.*(rd, //' | sort -u | tr '\n' ' ')" '"release" "show" "take" '
ok "  or \`find\`, which is also a read"                "$(grep -c '"review", "find", "--repo"' "$disp")" 1
# DEV-996's verb, and the second thing this file writes. It records a REQUEST rather than a
# round, which is why it is named here beside `review open` rather than folded into it.
ok "  and \`requested\`, which records the request itself" "$(grep -c '"review", "requested"' "$disp")" 1

finish
