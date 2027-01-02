#!/bin/sh
# Review Desk and the dispatcher: the fast draft check, the posting check, the config, the brief.
# One of six parts; the stand-ins and helpers are in lib-review-desk.sh.
. "$(dirname -- "$0")/lib-review-desk.sh"

# =============================================================================================
printf '\nA draft waiting on the developer is read every 20 seconds (DEV-931)\n'
# The sign-off that posted 4m28s late was behind one `time.sleep(watch_interval_secs)`. What is
# under test is which interval the watcher sleeps, and -- just as much -- what a fast pass is
# allowed to ask: a shorter interval that also shortened `pull_request` would be 720 GitHub
# calls an hour for every watcher holding a draft.

# draft <status>: the status the stand-in's `draft show` answers with.
draft () { echo "$1" > "$work/rd.draft.status"; }
# limits <json>: merge keys into the throwaway instance's `limits` block.
limits () {
  python3 -c "
import json, pathlib, sys
p = pathlib.Path(sys.argv[1]); c = json.loads(p.read_text())
c['limits'].update(json.loads(sys.argv[2]))
p.write_text(json.dumps(c, indent=2))" "$inst/config.json" "$1"
}
# interval <draft_status> [limits-override]: what cmd_watch would sleep, in seconds.
interval () { run "$disp" watch_interval "$1" "${2:-}" >/dev/null; cat "$work/out"; }
# sleeps <key> [fast]: one real tick, then the interval it decided on. The LAST line, because
# a tick emits its own events first -- and `watch_sleep` prints its answer last for that reason.
sleeps () {
  run "$disp" watch_sleep "$1" "${2:-full}" >/dev/null
  tail -1 "$work/out" | python3 -c "
import json, sys
print(json.load(sys.stdin)['interval'])"
}
# drafted <key> [fast]: the draft status that tick put in the cursor.
drafted () {
  run "$disp" watch_sleep "$1" "${2:-full}" >/dev/null
  tail -1 "$work/out" | python3 -c "
import json, sys
print(json.load(sys.stdin)['draft_status'])"
}
drafts_asked () { grep -c '^draft show --review 7 --json' "$work/rd.calls" 2>/dev/null || true; }

instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=active repo=acme/portal number=412 review_desk_id=7 --by test
draft ready
ok "a draft waiting on the developer is asked about"   "$(sleeps gh-portal-412 >/dev/null; drafts_asked)" 1
ok "  and the status it answered is in the cursor"     "$(drafted gh-portal-412)" ready
ok "  so the next pass is 20 seconds away"             "$(sleeps gh-portal-412)" 20
ok "  and 20 is what the code defaults it to"          "$(grep -c '^DRAFT_WATCH_INTERVAL_SECS = 20$' "$disp")" 1

for status in drafting approved sent_back posted; do
  draft "$status"
  ok "a draft that is $status waits the usual interval" "$(sleeps gh-portal-412)" 300
done

draft ready
ok "the shorter interval is a setting"                 "$(interval ready '{"draft_watch_interval_secs": 5}')" 5
# A shorter interval that is longer than the one it replaces would be a setting that lies -- and
# an instance that lengthened watch_interval_secs to spare an API budget must keep that.
ok "  never longer than watch_interval_secs"           "$(interval ready '{"draft_watch_interval_secs": 600}')" 300
ok "  a typo in it falls back to the default"          "$(interval ready '{"draft_watch_interval_secs": "soon"}')" 20
ok "  and so does a zero, which would be a hot loop"   "$(interval ready '{"draft_watch_interval_secs": 0}')" 20
ok "no draft status at all waits the usual interval"   "$(interval '')" 300

printf '\n  what the fast pass may ask, which is Review Desk and nothing else\n'
instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=active repo=acme/portal number=412 review_desk_id=7 --by test
draft ready
: > "$work/gh.calls"
rc=$(run "$disp" watch_sleep gh-portal-412 fast)
ok "a fast pass asks GitHub nothing"                   "$(wc -l < "$work/gh.calls" | tr -d ' ')" 0
ok "  and still reads Review Desk"                     "$(drafts_asked)" 1
ok "  and the pull request too"                        "$(grep -c '^work list .*--review 7' "$work/rd.calls")" 1
: > "$work/gh.calls"
rc=$(run "$disp" watch_sleep gh-portal-412 full)
ok "a full pass is the one that asks GitHub"           "$(grep -c 'api repos/acme/portal/pulls/412' "$work/gh.calls")" 1
ok "a full pass is due when nothing has run"           "$(run "$disp" full_due 999999 >/dev/null; cat "$work/out")" true
ok "  and not again until watch_interval_secs"         "$(run "$disp" full_due 0 >/dev/null; cat "$work/out")" false
ok "  measured against that setting, not the short one" "$(run "$disp" full_due 301 >/dev/null; cat "$work/out")" true

printf '\n  a watcher with nothing recorded, or Review Desk off, asks nothing\n'
instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=active repo=acme/portal number=412 --by test
draft ready
ok "an entry with no review id is not asked about"     "$(sleeps gh-portal-412 >/dev/null; drafts_asked)" 0
ok "  and waits the usual interval"                    "$(sleeps gh-portal-412)" 300
instance '{"mode":"off"}'
put gh-portal-412 mode=review status=active repo=acme/portal number=412 review_desk_id=7 --by test
draft ready
ok "mode off asks nothing"                             "$(sleeps gh-portal-412 >/dev/null; drafts_asked)" 0
ok "  and waits the usual interval"                    "$(sleeps gh-portal-412)" 300

printf '\n  the probe is silent: the call beside it is the one that is loud\n'
# A review has no draft for most of its life, so `draft show` refusing is the ordinary answer
# rather than news -- and a broken install is already a watch_error from `work list`, every tick.
for mode in nodraft broken; do
  instance '{"mode":"auto"}'
  put gh-portal-412 mode=review status=active repo=acme/portal number=412 review_desk_id=7 --by test
  echo "$mode" > "$work/rd.draft.mode"
  rc=$(run "$disp" watch gh-portal-412 1)
  ok "a $mode draft says nothing"                      "$(count '"section": "draft_wait"')" 0
  ok "  and is no watch_error of its own"              "$(count '"event": "watch_error"')" 0
  ok "  and waits the usual interval"                  "$(run "$disp" watch_interval '' >/dev/null; cat "$work/out")" 300
done

printf '\n  end to end: a real watch process sleeps the short interval\n'
instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=active repo=acme/portal number=412 review_desk_id=7 --by test
draft ready
limits '{"draft_watch_interval_secs": 1, "watch_interval_secs": 300}'
: > "$work/gh.calls"
started=$(date +%s)
set +e; D watch gh-portal-412 --max-ticks 3 > "$work/out" 2>"$work/err"; rc=$?; set -e
elapsed=$(( $(date +%s) - started ))
ok "three passes at a 1s draft interval exit clean"    "$rc" 0
ok "  and took under 2 minutes, not 10"                "$([ "$elapsed" -lt 120 ] && echo yes || echo no)" yes
ok "  reporting three ticks"                           "$(says '"ticks": 3')" yes
# One, from the first pass. The two fast ones asked GitHub nothing -- which is the whole
# difference between this and a 720-call-an-hour watcher.
ok "  with one GitHub call between them"               "$(wc -l < "$work/gh.calls" | tr -d ' ')" 1

# =============================================================================================
printf '\nThe posting check -- what makes posting once safe\n'
# Recorded GitHub output. `gh api --paginate --slurp` answers with an array of PAGES, so the
# fixture is a list of lists -- which is also what proves the flattening is real.

instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=done repo=acme/portal number=412 review_desk_id=7 --not-ready closed --by test
printf 'The queue-with-backoff approach fits the ticket.\n\n### Problem fit\n\nIt does.\n' \
  > "$work/body.md"
reviews () { cat > "$work/reviews.json"; }
# Writes stdout to $work/out and the exit code to $work/rc, and prints NOTHING: a helper that
# echoed the code would put a newline between it and the `says` that follows in the same $( ).
posted () { set +e; D review-posted gh-portal-412 --approved-at "$1" --body-file "$work/body.md" \
            --json > "$work/out" 2>"$work/err"; echo $? > "$work/rc"; set -e; }
rc_was () { cat "$work/rc"; }

reviews <<'JSON'
[[{"id": 9001, "state": "COMMENTED", "submitted_at": "2026-10-09T05:00:00Z",
   "user": {"login": "devdeveloper"},
   "body": "The queue-with-backoff approach fits the ticket.\n\n### Problem fit\n\nIt does.\n"}]]
JSON
ok "a matching review is found"                        "$(posted 1791518400)$(rc_was)$(says '"posted": true')" "0yes"
ok "  and its GitHub id is handed back"                "$(says '"review_id": 9001')" yes

ok "a review submitted BEFORE the approval is not it"  "$(posted 1791525000)$(rc_was)$(says '"posted": false')" "0yes"
# 2026-10-09T05:00:00Z is 1791522000. A tie resolves to "after" -- the side that SKIPS the post.
ok "a tie on the approval second counts as after"      "$(posted 1791522000)$(rc_was)$(says '"posted": true')" "0yes"

reviews <<'JSON'
[[{"id": 9002, "state": "COMMENTED", "submitted_at": "2026-10-09T05:00:00Z",
   "user": {"login": "someone-else"},
   "body": "The queue-with-backoff approach fits the ticket.\n\n### Problem fit\n\nIt does.\n"}]]
JSON
ok "a review by somebody else is not it"               "$(posted 1791518400)$(rc_was)$(says '"posted": false')" "0yes"

reviews <<'JSON'
[[{"id": 9003, "state": "COMMENTED", "submitted_at": "2026-10-09T05:00:00Z",
   "user": {"login": "devdeveloper"}, "body": "Looks good to me."}]]
JSON
ok "a different body is not it"                        "$(posted 1791518400)$(rc_was)$(says '"posted": false')" "0yes"

reviews <<'JSON'
[[{"id": 9004, "state": "PENDING", "submitted_at": "2026-10-09T05:00:00Z",
   "user": {"login": "devdeveloper"},
   "body": "The queue-with-backoff approach fits the ticket.\n\n### Problem fit\n\nIt does.\n"}]]
JSON
ok "a PENDING review is not posted"                    "$(posted 1791518400)$(rc_was)$(says '"posted": false')" "0yes"

# CRLF and trailing spaces, which is what GitHub actually hands back. Byte-exactness here is the
# bug: it reports "not posted" about the review it is looking at, and a duplicate goes up.
reviews <<'JSON'
[[{"id": 9005, "state": "COMMENTED", "submitted_at": "2026-10-09T05:00:00Z",
   "user": {"login": "devdeveloper"},
   "body": "The queue-with-backoff approach fits the ticket.  \r\n\r\n### Problem fit\r\n\r\nIt does.\r\n"}]]
JSON
ok "CRLF and trailing spaces still match"              "$(posted 1791518400)$(rc_was)$(says '"posted": true')" "0yes"

# Three pages, the hit on the last. `per_page=100` alone was the first version of this call.
reviews <<'JSON'
[[{"id": 1, "state": "COMMENTED", "submitted_at": "2026-10-01T00:00:00Z",
   "user": {"login": "bot"}, "body": "x"}],
 [{"id": 2, "state": "COMMENTED", "submitted_at": "2026-10-02T00:00:00Z",
   "user": {"login": "someone-else"}, "body": "y"}],
 [{"id": 9006, "state": "APPROVED", "submitted_at": "2026-10-09T05:00:00Z",
   "user": {"login": "devdeveloper"},
   "body": "The queue-with-backoff approach fits the ticket.\n\n### Problem fit\n\nIt does.\n"}]]
JSON
ok "a hit on page three is still found"                "$(posted 1791518400)$(rc_was)$(says '"review_id": 9006')" "0yes"
ok "  and every page was read"                         "$(says '"reviews_read": 3')" yes
# A fresh log: four earlier calls in this block wrote to the shared one, so a count over it
# would assert about the block rather than about this call.
: > "$work/gh.calls"
posted 1791518400
ok "  the call asked GitHub to paginate"               "$(grep -c -- '--paginate --slurp' "$work/gh.calls")" 1
reviews <<'JSON'
[]
JSON
ok "no reviews at all is not posted"                   "$(posted 1791518400)$(rc_was)$(says '"posted": false')" "0yes"
ok "an entry with no repo is refused, loudly"          "$(set +e; D review-posted gh-absent-1 \
    --approved-at 1 --body-file "$work/body.md" >/dev/null 2>&1; echo $?)" 1

# =============================================================================================
printf '\ninit teaches an older config the block, and changes nothing it already has\n'

instance '{"mode":"auto"}'
rc=$(run "$disp" fill_absent '{}')
ok "an absent block learns all four keys"              "$(says '"added": \["review_desk.brief_gate", "review_desk.command", "review_desk.mode", "review_desk.url"\]')" yes
rc=$(run "$disp" fill_absent '{"mode":"off","command":"/opt/rd"}')
ok "a mode the operator set is left alone"             "$(says '"mode": "off"')" yes
ok "  and so is a command they set"                    "$(says '"command": "/opt/rd"')" yes
ok "  while the missing keys are added"                "$(says '"added": \["review_desk.brief_gate", "review_desk.url"\]')" yes
rc=$(run "$disp" cfg '{}')
ok "a config with no block defaults to auto"           "$(says '"mode": "auto"')" yes
ok "  with review-desk as the command"                 "$(says '"command": "review-desk"')" yes
ok "  and brief_gate never"                            "$(says '"brief_gate": "never"')" yes
ok "the template's block matches those defaults"       "$(python3 -c "
import json, sys
sys.path.insert(0, '$root/skills/dispatcher')
import dispatcher as d
print(json.loads((d.CODE_DIR / 'config.example.json').read_text())['review_desk'] == d.REVIEW_DESK_DEFAULTS)")" True

printf '\n  doctor says what the two intervals are, and names one that is being ignored\n'
# `positive_secs` has to be silent inside the loops -- a value that threw would respawn and run
# with no sleep at all -- so `doctor` is where an operator learns their edit did nothing.
# `^✓ \|^✗ \|^– `, not `^. `: a `.` matches one BYTE to a C-locale grep and every marker here is
# three of them, so this read nothing and all fourteen assertions below it failed -- loudly, and
# only under `LC_ALL=C`, which is why CI never saw it (the runner sets `C.UTF-8`). Pre-existing,
# from DEV-931, and fixed here because DEV-979 gives the helper a second reason to need it: a
# `doctor` check can now report a third state, `–`, and a pattern for the first two cannot see it.
intervals () { set +e; D doctor > "$work/out" 2>&1; set -e; grep '^✓ intervals\|^✗ intervals\|^– intervals' "$work/out" || true; }
# limits_raw <json>: REPLACE the limits block, so a shape that is not an object can be tried.
limits_raw () {
  python3 -c "
import json, pathlib, sys
p = pathlib.Path(sys.argv[1]); c = json.loads(p.read_text())
c['limits'] = json.loads(sys.argv[2])
p.write_text(json.dumps(c, indent=2))" "$inst/config.json" "$1"
}
instance '{"mode":"auto"}'
ok "doctor reports both intervals and their source"   "$(intervals | grep -c 'draft_watch_interval_secs 20s (default)')" 1
ok "  and the harvest interval too"                   "$(intervals | grep -c 'harvest_interval_secs 900s (default)')" 1
ok "  and passes"                                     "$(intervals | grep -c '^✓')" 1
limits '{"harvest_interval_secs": 60}'
ok "a configured interval is named as configured"     "$(intervals | grep -c 'harvest_interval_secs 60s (config)')" 1
limits '{"harvest_interval_secs": "quarter-hourly"}'
# Reported and NOT failed. SKILL.md's start-up step stops the Dispatcher on any cross, and a
# typo in an interval whose default is already in force is not worth a dispatcher that will not
# start -- nothing is misbehaving, a number is being ignored.
ok "a value that is not seconds is named"             "$(intervals | grep -c 'IGNORED, and 900s used')" 1
ok "  and does not fail doctor"                       "$(intervals | grep -c '^✓')" 1
limits '{"harvest_interval_secs": 900, "draft_watch_interval_secs": 0}'
ok "a zero is named too, being a hot loop"            "$(intervals | grep -c 'IGNORED, and 20s used')" 1
limits '{"draft_watch_interval_secs": true}'
ok "and a true, which Python reads as 1 second"       "$(intervals | grep -c 'IGNORED, and 20s used')" 1
limits '{"draft_watch_interval_secs": "5"}'
# One predicate, read by `doctor` and by the loops alike. An earlier version parsed a numeric
# string in `positive_secs` and USED it while `doctor` called it ignored, so the operator was
# told the opposite of what was happening by the command whose job is to tell them.
#
# `"5"` rather than `"20"`, and that is the assertion rather than a detail of it: quoted-20 and
# the default-20 are the same number, so the version that parsed the string passed this too.
ok "a quoted number is ignored, and said to be"       "$(intervals | grep -c 'IGNORED, and 20s used')" 1
ok "  and the loop ignores it as well"                "$(interval ready '{"draft_watch_interval_secs": "5"}')" 20
ok "  where a real 5 is slept"                        "$(interval ready '{"draft_watch_interval_secs": 5}')" 5
limits '{"draft_watch_interval_secs": 600}'
ok "a draft interval over the usual one is reported"  "$(intervals | grep -c 'capped at watch_interval_secs 300s')" 1
ok "  and is not a failure, the behaviour being defined" "$(intervals | grep -c '^✓')" 1
# The cap line has to read `watch_interval_secs` the way the LOOP reads it. Gated on
# `usable_secs`, a quoted "10" printed no cap at all while the watcher slept 10s.
limits '{"draft_watch_interval_secs": 20, "watch_interval_secs": "10"}'
ok "a quoted watch interval still reports the cap"    "$(intervals | grep -c 'capped at watch_interval_secs 10s')" 1
ok "  which is the interval the watcher really sleeps" "$(interval ready)" 10
limits '{"watch_interval_secs": 300}'
# A `limits` that is not an object at all breaks `poll` and `status` too, so a cross is
# defensible -- but it must not be charged to the one check that promises never to raise.
limits_raw '5'
ok "a limits block that is not an object does not cross" "$(intervals | grep -c '^✓')" 1
ok "  and still names both intervals"                 "$(intervals | grep -c 'harvest_interval_secs 900s (default)')" 1

printf '\n  and `limits`, which is the block an instance is most likely to have tuned\n'
# DEV-931 adds two keys to it. `fill_absent` adds only what a config has never heard of, which
# is what makes it safe over a block holding one live instance's 300 against the template's 90.
rc=$(run "$disp" fill_absent '{"watch_interval_secs": 300}' limits)
ok "an older limits block learns the draft interval"   "$(says 'limits.draft_watch_interval_secs')" yes
ok "  and the harvest interval"                        "$(says 'limits.harvest_interval_secs')" yes
ok "  while a tuned interval is left alone"            "$(says '"watch_interval_secs": 300')" yes
ok "  and the shipped default is not written over it"  "$(says '"watch_interval_secs": 90')" no
ok "the template's defaults are the code's"            "$(python3 -c "
import json, sys
sys.path.insert(0, '$root/skills/dispatcher')
import dispatcher as d
limits = json.loads((d.CODE_DIR / 'config.example.json').read_text())['limits']
print(limits['draft_watch_interval_secs'] == d.DRAFT_WATCH_INTERVAL_SECS
      and limits['harvest_interval_secs'] == d.HARVEST_INTERVAL_SECS)")" True

# =============================================================================================
printf '\nbrief tells a review worker what it is resuming\n'

instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=claimed repo=acme/portal number=412 title=T url=u --by test
set +e; D brief gh-portal-412 > "$work/out" 2>&1; set -e
ok "a review brief names Review Desk"                  "$(says 'Review Desk: .review-desk.')" yes
ok "  with the mode and the brief gate"                "$(says 'brief gate .never.')" yes
ok "  and points at the With Review Desk section"      "$(says 'With Review Desk')" yes
ok "  and says nothing about resuming"                 "$(count 'You are resuming')" 0
put gh-portal-412 review_desk_id=7 --by test
set +e; D brief gh-portal-412 > "$work/out" 2>&1; set -e
ok "a recorded review is named as a resume"            "$(says 'You are resuming Review Desk review 7')" yes
ok "  with the command that reads the record"          "$(says 'review show --review 7')" yes
instance '{"mode":"off"}'
put gh-portal-412 mode=review status=claimed repo=acme/portal number=412 --by test
set +e; D brief gh-portal-412 > "$work/out" 2>&1; set -e
ok "mode off adds no Review Desk line to a brief"      "$(count 'Review Desk')" 0
instance '{"mode":"auto"}'
put EX-1 mode=implement status=claimed title=T url=u --by test
set +e; D brief EX-1 > "$work/out" 2>&1; set -e
ok "a non-review brief is untouched"                   "$(count 'Review Desk')" 0
# `brief` shells out to `locus agent compose`, and `subprocess.run` RAISES for a binary that is
# not there rather than returning non-zero — so this command used to crash with a traceback on
# any machine without it, CI included. These are the first tests to drive `brief` at all.
instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=claimed repo=acme/portal number=412 --by test
set +e; PATH="$work/bin:/usr/bin:/bin:/usr/sbin:/sbin" D brief gh-portal-412 > "$work/out" 2>&1
brc=$?; set -e
ok "a brief works with no \`locus\` on PATH"             "$brc" 0
ok "  falling back to the plain role line"             "$(says 'You are R')" yes
ok "  and still naming Review Desk"                    "$(says 'Review Desk: ')" yes

# =============================================================================================
printf '\nthe blind options pass -- a setting of its own, outside review_desk (DEV-886)\n'
# The pass runs with Review Desk missing, off or broken, so its switch may not live under
# `review_desk`. Three things are asserted: the default is on, in code and not only in the
# template; the brief NAMES it either way, because a worker reads no config; and `doctor` crosses
# a value that `review_cfg` would otherwise default past.

rc=$(run "$disp" review_cfg '{}')
ok "a config with no review block defaults on"         "$(says '"blind_options_pass": true')" yes
rc=$(run "$disp" review_cfg '{"review":{"blind_options_pass":false}}')
ok "  and false is read as false"                      "$(says '"blind_options_pass": false')" yes
rc=$(run "$disp" review_cfg '{"review":{"blind_options_pass":null}}')
ok "  while null is absent, not off"                   "$(says '"blind_options_pass": true')" yes
ok "the setting is not under review_desk"              "$(python3 -c "
import json, sys
sys.path.insert(0, '$root/skills/dispatcher')
import dispatcher as d
t = json.loads((d.CODE_DIR / 'config.example.json').read_text())
print('blind_options_pass' not in t['review_desk'] and t['review'] == d.REVIEW_DEFAULTS)")" True
ok "the template's review block has no threshold"      "$(python3 -c "
import json, sys
sys.path.insert(0, '$root/skills/dispatcher')
import dispatcher as d
t = json.loads((d.CODE_DIR / 'config.example.json').read_text())['review']
print(sorted(t) == ['blind_options_pass'])")" True
rc=$(run "$disp" fill_absent '{}' review)
ok "an older config learns the one key"                "$(says '"added": \["review.blind_options_pass"\]')" yes
rc=$(run "$disp" fill_absent '{"blind_options_pass":false}' review)
ok "  and a value the operator set is left alone"      "$(says '"blind_options_pass": false')" yes

instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=claimed repo=acme/portal number=412 title=T url=u --by test
set +e; D brief gh-portal-412 > "$work/out" 2>&1; set -e
ok "a review brief says the pass is on"                "$(says 'Blind options pass: \*\*on\*\*')" yes
ok "  and points at step 3"                            "$(says 'review.md. step 3')" yes
instance '{"mode":"auto"}' '{"blind_options_pass":false}'
put gh-portal-412 mode=review status=claimed repo=acme/portal number=412 title=T url=u --by test
set +e; D brief gh-portal-412 > "$work/out" 2>&1; set -e
ok "off is named in the brief, not omitted"            "$(says 'Blind options pass: \*\*off\*\*')" yes
ok "  and the worker is told to say so once"           "$(says 'say so once')" yes
instance '{"mode":"off"}' '{"blind_options_pass":true}'
put EX-1 mode=implement status=claimed title=T url=u --by test
set +e; D brief EX-1 > "$work/out" 2>&1; set -e
ok "a non-review brief says nothing about it"          "$(count 'Blind options pass')" 0

# `doctor` reaches Linear for nothing in these two checks, but it does run every other check in
# the command, so only its exit code and the line are asserted.
instance '{"mode":"off"}' '{"blind_options_pass":"off"}'
set +e; D doctor > "$work/out" 2>&1; set -e
ok "doctor crosses a string where a bool belongs"      "$(says '✗ review mode: review.blind_options_pass')" yes
instance '{"mode":"off"}'
set +e; D doctor > "$work/out" 2>&1; set -e
ok "  and reports the default as a default"            "$(says '✓ review mode: blind options pass on (default)')" yes

# =============================================================================================
printf '\nThe brief, in two writes -- the understanding into the record (DEV-883)\n'
# `brief put` is the ONLY command that saves any of the understanding, and it REPLACES, so
# workers/review.md has the worker write it twice: the problem half before step 3 dispatches
# the blind pass, the whole brief after step 5. Nothing in dispatcher.py issues either call --
# the worker does, from that brief -- so what is under test here is the brief's own
# prescription, crossed against the field list the real binary accepts and then driven through
# the stand-in.
#
# The store the stand-in writes lives under $work, like everything else here, and since DEV-945
# `REVIEW_DESK_DB` is exported at the top of this file as a temporary path as well -- so a real
# binary reaching PATH by some route would open that file rather than `~/.review-desk`. The
# sentence this replaces said the variable was never set, which was true until the poller began
# to write.
#
# NO BRACE IN AN INLINE `python3 -c` INSIDE `$( )`. Bash brace-expands a word before it parses
# the quoting inside a command substitution, so a Python set or dict literal there splits the
# word in two, runs the substitution twice with one alternative each, and hands `ok` four
# arguments. It cost an hour to find; the helpers below exist so no assertion has to.

cat > "$work/brieftable.py" <<'TABLE'
"""Read workers/review.md's two tables and report what they name.

The slot-to-field table says which field each `understand.md` slot goes in and which of the two
brief writes it lands in. The pour table says which field each section of the blind pass's
brief is poured from. Both are prose a worker obeys, so both are crossed here against what the
real binary accepts and what its problem-only read actually serves.
"""
import json, pathlib, re, sys

ACCEPTED = {
    "problem", "diagram", "option_map", "options", "approach_verdict", "provenance",
    "confirmation_required", "confirmation_not_required_because", "headline",
    "how_it_works_today", "flow_before_caption", "flow_after_caption", "flow_before",
    "flow_after", "problems", "support_table", "blind_pass", "parts", "open_choices",
    "disagreements",
}
SERVED = {"problem", "how_it_works_today", "flow_before_caption", "flow_before", "problems"}
# One per row of review-desk's contract/README.md, "The brief, by page", plus the three fields
# a brief written the old way already had. A field this list names and the table does not is a
# page DEV-885 draws from nothing.
REQUIRED = [
    "headline", "how_it_works_today", "flow_before", "flow_before_caption", "flow_after",
    "flow_after_caption", "problems[].number", ".was_wrong", ".now_fixed", ".detail_title",
    ".detail_before", ".detail_after", "support_table", "options[].key", "options[].verdicts",
    ".proposed_by", ".argument_for", ".argument_against", ".chosen", "blind_pass.given",
    ".pick_key", ".pick_why", ".questions", ".looked_up", "parts[]", ".one_line", ".in_diff",
    "open_choices[]", "disagreements[]", ".finding_seq", "approach_verdict", "provenance",
]


def rows(lines, header):
    start = next(i for i, l in enumerate(lines) if l.startswith(header))
    out = []
    for line in lines[start + 2:]:
        if not line.startswith("|"):
            break
        out.append([c.strip() for c in line.strip().strip("|").split("|")])
    return out


def tokens(cell):
    return re.findall(r"`([^`]+)`", cell)


def roots(cell):
    """The top-level fields a Field cell names.

    A token starting with `.` is a sub-path of the token before it, which is how one row can
    name a field and four of its members without repeating the root five times.
    """
    found, current = [], None
    for token in tokens(cell):
        if token.startswith("-"):
            # A flag, not a field path. The Counts slot's destination is `layer set --detail`
            # rather than a brief field, and a field path never begins with a dash.
            continue
        if token.startswith("."):
            if current:
                found.append(current)
        else:
            current = re.split(r"[\[.]", token)[0]
            found.append(current)
    return found


def slot_name(cell):
    """The slot a Slot cell names: the leading bolded phrase, and nothing after it.

    `**Was wrong / now** - the now line` is the "Was wrong / now" slot. A row that qualifies
    which half of a two-line slot it means is still that slot.
    """
    match = re.match(r"\*\*([^*]+)\*\*", cell)
    return match.group(1).strip() if match else cell


def understand_slots(path):
    """Every slot `understand.md` defines, from its three slot tables and nowhere else.

    By table header, not by "a row starting bold": the worked example has bolded first cells
    too, and `**The blind pass would pick**` is prose about the Blind pick slot rather than a
    slot of its own. Reading those as slots would let review.md name one and still pass.
    """
    lines = pathlib.Path(path).read_text().split("\n")
    found = set()
    for index, line in enumerate(lines):
        if line.startswith("| Slot | What goes in it"):
            for row in lines[index + 2:]:
                if not row.startswith("|"):
                    break
                found.add(slot_name([c.strip() for c in row.strip().strip("|").split("|")][0]))
    return found


lines = pathlib.Path(sys.argv[1]).read_text().split("\n")

slots = rows(lines, "| `understand.md` slot | Field | Write |")
all_tokens, all_roots = [], set()
write = {"1": set(), "2": set()}
for slot, field, which in slots:
    all_tokens += tokens(field)
    these = roots(field)
    all_roots |= set(these)
    write[which.strip("* ")] |= set(these)

joined = " ".join(all_tokens)
poured = rows(lines, "| Template section | Poured from |")
pour_roots = sorted({r for _, source in poured for r in roots(source)})

named = {slot_name(slot) for slot, _, _ in slots}
defined = understand_slots(sys.argv[2]) if len(sys.argv) > 2 else set()

print(json.dumps({
    "slots_named": sorted(named),
    "slots_defined": sorted(defined),
    # A slot review.md names that `understand.md` does not define is a slot a worker has to
    # improvise. One `understand.md` defines that review.md does not name is a slot with
    # nowhere to go, which is the defect DEV-883 exists to close -- so both directions.
    "slots_improvised": sorted(named - defined) if defined else ["(no understand.md given)"],
    "slots_unsaved": sorted(defined - named) if defined else ["(no understand.md given)"],
    "roots": sorted(all_roots),
    "unknown_roots": sorted(all_roots - ACCEPTED),
    "missing_contract": [r for r in REQUIRED if r not in joined],
    "write1": sorted(write["1"]),
    "write2": sorted(write["2"]),
    "in_both": sorted(write["1"] & write["2"]),
    "served_expected": sorted(SERVED),
    "pour_roots": pour_roots,
    "pour_unserved": [r for r in pour_roots if r not in SERVED],
    # The other direction. The read serves five fields for the blind brief to be poured from;
    # one it serves and no template section carries is a field written at write 1 for a reader
    # who never sees it. `problem` and `flow_before_caption` were both in that state.
    "pour_unpoured": sorted(SERVED - set(pour_roots)),
    "pour_sections": [section for section, _ in poured],
}, sort_keys=True))
TABLE

# The top-level keys of a JSON document, optionally dropping a prefix. A helper rather than an
# inline python because its one-liner would need a set literal. See the brace note above.
cat > "$work/partkeys.py" <<'PARTKEYS'
import json, sys
print(sorted(json.load(open(sys.argv[1]))["parts"][0]))
PARTKEYS

cat > "$work/keys.py" <<'KEYS'
import json, sys
doc = json.load(open(sys.argv[1]))
drop = sys.argv[2] if len(sys.argv) > 2 else None
print(sorted(k for k in doc if not (drop and k.startswith(drop))))
KEYS

# The pour, done exactly as the brief's table says: The system from how_it_works_today, How it
# works today from flow_before, What is wrong from problems[].was_wrong.
cat > "$work/pour.py" <<'POUR'
import json, sys
d = json.load(open(sys.argv[1]))["problem_statement"]
out = ["## The system", d["how_it_works_today"] or "", "", "## How it works today"]
# One number per ROW, boxes in a split row sharing it -- which is what review.md says and what
# the real CLI's own plain rendering does. Numbering per box made a split row renumber every
# step after it, and the first version of this file did exactly that.
for index, row in enumerate(d["flow_before"], 1):
    for box in row:
        out.append("%d. %s - %s" % (index, box["title"], box.get("note") or ""))
out += ["", "## What is wrong"]
for problem in d["problems"]:
    out.append("%d. **%s**" % (problem["number"], problem["was_wrong"]))
open(sys.argv[2], "w").write("\n".join(out) + "\n")
POUR

cat > "$work/limitslots.py" <<'LIMITS'
"""Every quotation `brief_lint.py --limits` attributes to `understand.md`, checked against it.

`--limits` is the one place a limit says where it came from, so a citation quoting text that is
not there is worse than no table at all. A provenance line reads
`understand.md, Understand: 'Supporting table ... 3-4 rows'`; the ellipsis joins a slot name to
the words that carry the number, and **both halves have to occur in the file**.

Checking the whole quotation rather than the slot name is deliberate, and stronger in two ways
a name check is not: it catches a slot that was renamed (the drift this is named after -- DEV-883
renamed "How it works today" and `--limits` went on citing it) AND a quotation that was reworded
where the slot stayed, which is how `'a title under 12 words'` survived DEV-884 changing that
slot to "at most" in the same commit that wrote the citation. It also needs no slot table, so it
judges the citations that quote a paragraph rather than a slot.

Prints the count examined and then any fragment that is missing, because an empty result has to
be distinguishable from a parse that found nothing to examine.
"""
import re, subprocess, sys

limits = subprocess.run([sys.executable, sys.argv[1], "--limits"],
                        capture_output=True, text=True, check=True).stdout
doc = open(sys.argv[2]).read()

# `[^'\n]` and not `[^']`: a provenance line that quotes nothing -- the semicolons limit cites
# "understand.md, rule 3" in prose -- otherwise runs the character class forward off the end of
# its line into the NEXT limit's display name, where the apostrophe in "An option's title"
# closes the quote. That match then consumes the real opening quote after it, and because
# `findall` is non-overlapping the Options citation is never examined at all. Measured: 7
# captures either way, but 5 usable names instead of 6, with `Options` the one lost -- the exact
# rename this check exists to catch.
slots = set()
lines = doc.split("\n")
for index, line in enumerate(lines):
    if line.startswith("| Slot | What goes in it"):
        for row in lines[index + 2:]:
            if not row.startswith("|"):
                break
            match = re.match(r"\| \*\*([^*]+)\*\*", row)
            if match:
                slots.add(match.group(1).strip())

# A citation naming a SECTION quotes a slot, and its name is held to the slot table. One saying
# "the paragraph" quotes prose and is held to the text. The two need telling apart because a
# retired slot name can go on occurring in the file as something else: "How it works today" is
# still the blind brief template's heading for the Before flow, two hundred lines below the slot
# table it was removed from, so a substring check would have called the rename clean.
SLOT = re.compile(r"understand\.md, (?:Understand|Alternatives|Solution): '([^'\n]*?) \.\.\. ([^'\n]*)'")
# `[^'\n]` and not `[^']`: a provenance line that quotes nothing -- the semicolons limit cites
# "understand.md, rule 3" in prose -- otherwise runs the character class forward off the end of
# its line into the NEXT limit's display name, where the apostrophe in "An option's title"
# closes the quote. That match then consumes the real opening quote after it, and because
# `findall` is non-overlapping the Options citation is never examined at all. Measured: 7
# captures either way, but 5 usable names instead of 6, with `Options` the one lost -- the exact
# rename this check exists to catch.
ANY = re.compile(r"understand\.md,[^'\n]*'([^'\n]*)'")

missing, checked, as_slot = [], 0, set()
for name, tail in SLOT.findall(limits):
    checked += 1
    as_slot.add("%s ... %s" % (name, tail))
    if name not in slots:
        missing.append("%s (not a slot)" % name)
    if tail.strip() not in doc:
        missing.append(tail.strip())
# Whatever SLOT did not claim, checked as text. Skipping by what SLOT ACTUALLY captured, not by
# re-testing the fragment's shape: the paragraph citation also carries an ellipsis, so a shape
# test skipped it as a slot citation and left it the one quotation nothing examined.
for fragment in ANY.findall(limits):
    if fragment in as_slot:
        continue
    checked += 1
    for half in fragment.split(" ... "):
        if half.strip() and half.strip() not in doc:
            missing.append(half.strip())

print("%d checked; %s" % (checked, " | ".join(missing) or "none missing"))
LIMITS

cat > "$work/layertable.py" <<'LAYERS'
"""Read `workers/review.md`'s layer table and measure its own example against its own rule.

The rule is prose a worker obeys, so a grep for the sentence proves only that the sentence is
there. This measures the TABLE: every `--detail` example in it, and every fact's label and value,
against the numbers the prose states. An example that breaks the rule it illustrates is the way
this file has gone wrong before -- a brief that asks for four words and shows nine teaches nine.

A fact is written `Label · `value``, facts separated by ` / `. Rows 2 and 7 carry no fact pairs
on purpose: the store settles layer 2 and nothing writes layer 7, and the cells say so.
"""
import json, pathlib, re, sys

lines = pathlib.Path(sys.argv[1]).read_text().split("\n")
start = next(i for i, l in enumerate(lines) if l.startswith("| Layer | Which of your steps |"))
rows = []
for line in lines[start + 2:]:
    if not line.startswith("|"):
        break
    rows.append([c.strip() for c in line.strip().strip("|").split("|")])

details, facts, empty_facts = [], [], []
for row in rows:
    details += [t for t in re.findall(r"`([^`]+)`", row[2])]
    pairs = [p for p in row[3].split(" / ") if " · " in p]
    if not pairs:
        empty_facts.append(row[0])
    facts.append([(p.split(" · ")[0].strip(),
                   p.split(" · ")[1].strip().strip("`")) for p in pairs])

print(json.dumps({
    "rows": len(rows),
    "columns": sorted({len(r) for r in rows}),
    "cells_filled": len([r for r in rows if r[2] and r[3]]),
    "detail_examples": len(details),
    "longest_detail": max([len(d.split()) for d in details] or [0]),
    "over_four": [d for d in details if len(d.split()) > 4],
    "rows_with_facts": len([f for f in facts if f]),
    "rows_without_facts": empty_facts,
    "most_facts_on_one_step": max([len(f) for f in facts] or [0]),
    "longest_fact_label": max([len(l.split()) for f in facts for l, _ in f] or [0]),
    "longest_fact_value": max([len(v.split()) for f in facts for _, v in f] or [0]),
}, sort_keys=True))
LAYERS

cat > "$work/workedexample.py" <<'WORKED'
"""Measure `understand.md`'s worked example against `brief_lint.py`'s own limits.

The example is markdown, so no linter reads it -- and an example that breaks the rule it sits
beside teaches the breach. This reads the two tables the new rules touch (the problems' labels,
and the Solution parts' summaries) and measures them with the linter's own `words` and
`code_names`, so the numbers cannot drift apart from the ones it enforces.
"""
import importlib.util, json, pathlib, sys

spec = importlib.util.spec_from_file_location("brief_lint", sys.argv[2])
bl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bl)

lines = pathlib.Path(sys.argv[1]).read_text().split("\n")


def table(header, column):
    start = next((i for i, l in enumerate(lines) if l.startswith(header)), None)
    if start is None:
        return None
    out = []
    for line in lines[start + 2:]:
        if not line.startswith("|"):
            break
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) > column:
            out.append(cells[column])
    return out


labels = table("| | Label | Marked on |", 1)
# The Solution table draws a part as its title, the one line the row shows, and the summary
# behind it -- so the one line is column 1 and the summary column 2. Both are measured: an
# example whose two columns say the same thing teaches that one of them is spare.
one_lines = table("| Part | One line | Summary | Fixes | Files |", 1)
summaries = table("| Part | One line | Summary | Fixes | Files |", 2)
print(json.dumps({
    "labels": labels,
    "labels_over_3": [l for l in labels or [] if bl.words(l) > bl.LIMIT["problem.label.words"]],
    "parts": len(summaries or []),
    "summaries_over_30": [t for t in summaries or []
                          if bl.words(t) > bl.LIMIT["part.summary.words"]],
    "summaries_with_names": [t for t in summaries or [] if bl.code_names(t)],
    "one_lines": len(one_lines or []),
    "one_lines_over_12": [t for t in one_lines or []
                          if bl.words(t) > bl.LIMIT["part.one_line.words"]],
    "one_lines_with_names": [t for t in one_lines or [] if bl.code_names(t)],
    # A one line that is the summary's own opening clause has cost the reader the second half.
    "one_lines_repeating_summary": [o for o, s in zip(one_lines or [], summaries or [])
                                    if bl.flat(o).strip() in bl.flat(s)],
}, sort_keys=True))
WORKED

brief_md="$root/skills/dispatcher/workers/review.md"
understand_md="$root/skills/review-craft/understand.md"
house_md="$root/skills/review-craft/house-style.md"
# `ask <expr> [file]` answers one question about that reading, so an assertion reads as the
# question it asks.
ask () { python3 "$work/brieftable.py" "${2:-$brief_md}" "${3:-$understand_md}" | python3 -c "
import json, sys
d = json.load(sys.stdin)
print($1)"; }
keys () { python3 "$work/keys.py" "$@"; }
rc () { set +e; review-desk "$@" > "$work/out" 2>"$work/err"; echo $?; set -e; }
quiet () { set +e; review-desk "$@" > "$work/ps" 2>"$work/err"; set -e; }

instance '{"mode":"auto"}'

# `layers <expr> [file]` answers one question about the layer table's own example.
layers () { python3 "$work/layertable.py" "${2:-$brief_md}" | python3 -c "
import json, sys
d = json.load(sys.stdin)
print($1)"; }

printf '\n  a step is a line of a map: four words, and the rest on its card\n'
ok "the detail rule states four words"              "$(grep -c '`--detail` is at most 4 words and states the outcome' "$brief_md")" 1
ok "  and nothing anywhere still says eight"        "$(grep -rc 'at most 8 words' "$root/skills" | grep -cv ':0$')" 0
ok "  with a wrong and a right example beside it"   "$(grep -c '| ✓ | `9 options, C built` |' "$brief_md")" 1
ok "  and says why the page cannot take more"       "$(grep -c 'a single line that never wraps' "$brief_md")" 1
ok "the facts rule states all three numbers"        "$(grep -c 'at most 5 of them, each a label of' "$brief_md")" 1
ok "  and says the store enforces neither"          "$(grep -c 'store enforces no length on either' "$brief_md")" 1
ok "  and divides them by kind, not by what fits"   "$(grep -c 'The division is by \*kind\*' "$brief_md")" 1

printf '\n  the layer table obeys the rule it teaches\n'
# The prose above is a sentence; this measures the EXAMPLE. A brief that asks for four words and
# shows nine teaches nine, and nothing but arithmetic over the table catches that.
ok "the table has a row for each of the seven steps" "$(layers "d['rows']")" 7
ok "  every row carrying a detail and its facts"     "$(layers "d['cells_filled']")" 7
ok "  in four columns, all of them"                  "$(layers "d['columns']")" "[4]"
ok "every detail example is four words or fewer"     "$(layers "d['over_four']")" "[]"
ok "  measured, not asserted"                        "$(layers "d['longest_detail'] <= 4 and d['detail_examples'] >= 8")" True
ok "five steps carry facts"                          "$(layers "d['rows_with_facts']")" 5
ok "  and the two that do not are the two nobody writes" "$(layers "d['rows_without_facts']")" "['2 understand', '7 harvest']"
ok "no step carries more than five facts"            "$(layers "d['most_facts_on_one_step'] <= 5")" True
ok "every fact label is three words or fewer"        "$(layers "d['longest_fact_label'] <= 3")" True
ok "every fact value is six words or fewer"          "$(layers "d['longest_fact_value'] <= 6")" True
ok "  and the table says every example is invented"  "$(grep -c 'Every example in that table is invented' "$brief_md")" 1

printf '\n  a step\x27s facts replace, so they are written once\n'
ok "the brief says the option replaces the list"    "$(grep -c 'the option replaces the whole list' "$brief_md")" 1
ok "  naming the one rule it breaks"                "$(grep -c 'stops being true' "$brief_md")" 1
ok "  with the measurement, five against one"       "$(grep -c 'left that step with one fact' "$brief_md")" 1
ok "  and a row per thing a call can say"           "$(grep -c '^| no fact option at all | the facts it already had' "$brief_md")" 1
ok "  including the one that empties it"            "$(grep -c '^| the clear option | none |' "$brief_md")" 1
ok "  so the facts go in the call that finishes"    "$(grep -c 'once the step is done and you know all of them' "$brief_md")" 1
ok "  and progress loses nothing"                   "$(grep -c 'and loses nothing' "$brief_md")" 1

printf '\n  a field DEV-917 adds is sent only where it is taken\n'
ok "the brief probes the command, not the version"  "$(grep -c 'Probe the command, never the version number' "$brief_md")" 1
ok "  with the command that answers it"             "$(grep -c 'review-desk layer set --help' "$brief_md")" 1
ok "  reading the option name off that help"        "$(grep -c "Read the option's own name off that help" "$brief_md")" 1
ok "  and carries on without it, silently"          "$(grep -c 'say nothing about it to anyone' "$brief_md")" 1
ok "  because a review must still be prepared"      "$(grep -c 'never fail to be prepared because a field is' "$brief_md")" 1
ok "  and the version string cannot answer it"      "$(grep -c 'The version number cannot answer this' "$brief_md")" 1
ok "  measured: both builds print the same version" "$(grep -c 'both print' "$brief_md")" 1
ok "a source document refused for the two fields is retried" "$(grep -c 'drop those two' "$brief_md")" 1

printf '\n  write 1 says why in one clause\n'
ok "the reason is one short clause"                 "$(grep -c 'It is one short clause' "$brief_md")" 1
ok "  and the whole of it is given"                 "$(grep -c '| ✓ | `problem half only — the full brief follows at step 5` |' "$brief_md")" 1
ok "  with the long version as the wrong example"   "$(grep -c 'A 52-word reason restating' "$brief_md")" 1

printf '\n  a source is a reference, a state and a line\n'
ok "the brief has one section for them"             "$(grep -c '^### Where the understanding came from$' "$brief_md")" 1
ok "  naming the command that writes them"          "$(grep -c 'provenance sources --review <id> --file' "$brief_md")" 1
ok "  the label is the reference alone"             "$(grep -c '\*\*the reference alone\*\*' "$brief_md")" 1
ok "  the note is at most 12 words"                 "$(grep -c '| `note` | what it tells us | at most 12 words |' "$brief_md")" 1
ok "  the ticket's state goes in status"            "$(grep -c "the ticket's state as you read it" "$brief_md")" 1
ok "  and the code is not a source at all"          "$(grep -c 'The code is not a source, and there is no kind for it' "$brief_md")" 1
ok "  which is where the commit went instead"       "$(grep -c 'the code at `a1b2c3d`' "$brief_md")" 1
ok "and step 2 names the command"                   "$(grep -c 'for what you read it \*from\*' "$brief_md")" 1

printf '\n  the three writing rules understand.md owns\n'
ok "the Problems slot says in flow order"           "$(grep -c '^| \*\*Problems\*\* | What is wrong, numbered \*\*in the order the before flow meets them\*\*' "$understand_md")" 1
ok "  and Label is a slot of its own"               "$(grep -c '^| \*\*Label\*\* |' "$understand_md")" 1
ok "  with its number in the slot"                  "$(grep -c 'At most 3 words' "$understand_md")" 1
ok "the Parts slot carries the summary's cap"       "$(grep -c 'at most 30 words carrying no class name, path or `::`' "$understand_md")" 1
ok "  and the one-line form's, beside it"           "$(grep -c 'a `one_line` of at most 12 plain words' "$understand_md")" 1
ok "rule 5 is the numbering and the label"          "$(grep -c '^\*\*5 · A problem is numbered where the before flow first meets it' "$understand_md")" 1
ok "  and says flow order is not sufficient"        "$(grep -c 'Flow order is necessary and is not sufficient' "$understand_md")" 1
ok "rule 6 is the part's summary"                   "$(grep -c "^\*\*6 · A part's summary is one plain line" "$understand_md")" 1
ok "rule 7 is the part's one-line form"             "$(grep -c '^\*\*7 · Every part also carries a one-line form' "$understand_md")" 1
ok "  saying it is not the summary shortened"       "$(grep -c 'It is not the summary shortened' "$understand_md")" 1
ok "  and sending the names where rule 6 does"      "$(grep -c 'the names go where rule 6 already' "$understand_md")" 1
ok "the worked example labels every problem"        "$(grep -c '^| 1 | One transaction | the second row |' "$understand_md")" 1
ok "  and gives every part both its lines"          "$(grep -c '^| Part | One line | Summary | Fixes | Files |' "$understand_md")" 1
# Measured against the linter's own limits, not grepped. An example that breaks the rule it sits
# beside teaches the breach, and nothing reads the example because it is markdown.
worked () { python3 "$work/workedexample.py" "${2:-$understand_md}" \
    "$root/skills/review-craft/brief_lint.py" | python3 -c "
import json, sys
d = json.load(sys.stdin)
print($1)"; }
ok "  three labels, every one inside its limit"     "$(worked "[len(d['labels']), d['labels_over_3']]")" "[3, []]"
ok "  seven part summaries, every one inside its"   "$(worked "[d['parts'], d['summaries_over_30']]")" "[7, []]"
ok "  and not one of them naming code"              "$(worked "d['summaries_with_names']")" "[]"
ok "  seven one-line forms, every one inside its"   "$(worked "[d['one_lines'], d['one_lines_over_12']]")" "[7, []]"
ok "  and not one of those naming code either"      "$(worked "d['one_lines_with_names']")" "[]"
ok "  nor repeating the summary beside it"          "$(worked "d['one_lines_repeating_summary']")" "[]"

printf '\n  the two rules house-style.md owns\n'
ok "a finding's title is at most 12 words"          "$(grep -c '\*\*A title is at most 12 words, and it is not the claim' "$house_md")" 1
ok "  and DEV-891's own title still fits it"        "$(python3 -c "
import re
t = 'a correction that throws after the reopen strands the invoice OPEN'
doc = open('$house_md').read()
print(len(t.split()) <= 12 and doc.count(t) == 3)")" True
ok "backticks hold in every prose field"            "$(grep -c 'This holds in every prose field a session writes' "$house_md")" 1
ok "  and the fields that carry no name are named"  "$(grep -c "a brief's top layer, and a part's two lines" "$house_md")" 1

printf '\n  the fields the brief names are ones Review Desk accepts, and cover the pages\n'
ok "no field named is one the store would refuse"   "$(ask "d['unknown_roots']")" "[]"
ok "  and every field the three pages draw is named" "$(ask "d['missing_contract']")" "[]"
ok "  the superseded diagram is not among them"     "$(ask "d['roots'].count('diagram')")" 0
ok "  and the brief says to stop writing it"        "$(grep -c 'Stop writing .diagram.' "$brief_md")" 1
ok "  the derived state is never written"           "$(grep -c 'never write .blind_pass_state.' "$brief_md")" 1

printf '\n  no slot improvises -- the two files name the same slots\n'
# review.md's Slot column and understand.md's three slot tables, crossed both ways. One
# direction catches a field a worker would have to invent a slot for; the other catches a slot
# with nowhere to go, which is the defect this issue exists to close.
ok "review.md names no slot understand.md lacks"    "$(ask "d['slots_improvised']")" "[]"
ok "  and leaves no slot of it unsaved"             "$(ask "d['slots_unsaved']")" "[]"
ok "  over every slot, not a handful"               "$(ask "len(d['slots_defined']) >= 20")" True
ok "the colliding slot name is gone"                "$(grep -c '^| \*\*How it works today\*\* |' "$understand_md")" 0
ok "  replaced by the plain-words slot"             "$(grep -c '^| \*\*The system\*\* |' "$understand_md")" 1
ok "  and by the table, named as its own slot"      "$(grep -c '^| \*\*Supporting table\*\* |' "$understand_md")" 1
ok "  with the table called change-half"            "$(grep -c 'Supporting table is change-half' "$understand_md")" 1
ok "the record's verdict words are in understand.md" "$(grep -c '`fixed`, `partly`, `stays`, or `not_assessed`' "$understand_md")" 1
ok "  and in the blind brief's own JSON"            "$(grep -c '"verdict": "fixed | partly | stays"' "$understand_md")" 1
ok "  and the template no longer carries the old ones" "$(grep -c '"verdict": "yes | partly | no"' "$understand_md")" 0
ok "  which survive only as the revision's quotation" "$(grep -c 'used to say .yes | partly | no.' "$understand_md")" 1
ok "  and the brief says nothing maps anything"     "$(grep -c 'Nothing maps anything' "$brief_md")" 1

printf '\n  the wording DEV-884 brings, adopted early so the rebase cannot lose it\n'
# #72 edits the same file. Its three wording changes and its linter paragraph were taken verbatim
# onto this branch, so `git merge-file` leaves only conflicts whose losing side is text this
# branch supersedes -- measured at 4, each an old slot row or the stale paragraph. Without these
# assertions a resolver taking "ours" wholesale would revert them and nothing would say so:
# #72's own harness never reads this file.
ok "the headline cap is at most, not under"         "$(grep -c 'One sentence, at most 20 words' "$understand_md")" 1
ok "  and a was-wrong line carries the same cap"    "$(grep -c 'Two lines each, at most 20 words a line' "$understand_md")" 1
ok "  an option title too"                          "$(grep -c 'a title of at most 12 words' "$understand_md")" 1
ok "  in the blind brief's JSON as well"            "$(grep -c 'at most 12 words, plain English' "$understand_md")" 1
ok "the 150-word top-layer budget is stated here"   "$(grep -c 'The whole top layer' "$understand_md")" 1
ok "  and so is the linter that enforces it"        "$(grep -c 'Check it before you show it' "$understand_md")" 1

printf '\n  write 1 is the problem half, and nothing else\n'
ok "write 1 names exactly what the read serves"     "$(ask "d['write1']")" "$(ask "d['served_expected']")"
ok "  and only the numbered problems are in both"   "$(ask "d['in_both']")" "['problems']"
ok "  write 1 is ordered before step 3 dispatches"  "$(grep -c 'before step 3 dispatches' "$brief_md")" 1
ok "  and after the ledger link, so it is seen live" "$(grep -c 'Write 1 comes after .Open it, link it' "$brief_md")" 1
ok "  and step 2 says so where a worker reads it"   "$(grep -c 'save the problem half before you go on to step 3' "$brief_md")" 1
ok "  the brief says why write 1 is the permissive one" "$(grep -c 'Why write 1 is the permissive one' "$brief_md")" 1

printf '\n  the blind brief is poured from the problem-only read, not retyped\n'
ok "the read is named as its source"                "$(grep -c 'brief problem-statement --review <id> --json' "$brief_md")" 1
ok "  and read after write 1, not before"           "$(grep -c 'After write 1, read it' "$brief_md")" 1
ok "every section is poured from a served field"    "$(ask "d['pour_unserved']")" "[]"
ok "  and every served field is poured somewhere"   "$(ask "d['pour_unpoured']")" "[]"
ok "  over five rows, one per served field"         "$(ask "len(d['pour_sections'])")" 5
ok "without Review Desk the template is by hand"    "$(grep -c 'Without Review Desk, fill the' "$brief_md")" 1

printf '\n  write 1, driven through the stand-in\n'
cat > "$work/half.json" <<'JSON'
{
  "problem": "A retried delivery is sent again from the start.",
  "how_it_works_today": "The portal posts a webhook when an order changes.",
  "flow_before_caption": "Today",
  "flow_before": [[{"title": "An order changes", "note": "the app enqueues a job"}],
                  [{"title": "The job posts", "note": "nothing identifies the delivery"},
                   {"title": "It times out", "problem": 1}],
                  [{"title": "The queue retries it", "note": "from the start, as a new post"}],
                  [{"title": "The receiver stores both", "note": "two orders, one event",
                    "problem": 2}]],
  "problems": [{"number": 1, "label": "A second delivery",
                "was_wrong": "A retry arrives as a second delivery."},
               {"number": 2, "label": "No record",
                "was_wrong": "Nothing records that it was a retry."}],
  "confirmation_required": false,
  "confirmation_not_required_because": "problem half only — the full brief follows at step 5"
}
JSON
ok "the problem half is accepted"                   "$(rc brief put --review 1 --file "$work/half.json")" 0
ok "  and its fields are the table's write 1"       "$(keys "$work/half.json" confirmation_)" "$(ask "d['write1']")"
ok "  its store is under the temp dir"              "$(test -f "$work/rd.brief.1.json" && echo yes || echo no)" yes
ok "  its reason is marked as scaffolding"          "$(python3 -c "
import json
print(json.load(open('$work/half.json'))['confirmation_not_required_because'][:17])")" "problem half only"
ok "  which the brief requires as the opening phrase" "$(grep -c 'Begin it .problem half only' "$brief_md")" 1
ok "  layer 2 settles at write 1, as the brief says" "$(cat "$work/rd.layer2.1")" done
ok "  and the brief warns it moves twice"           "$(grep -c 'moves twice without you' "$brief_md")" 1
ok "a problem half is recognisable from the record" "$(python3 -c "
import json
d = json.load(open('$work/rd.brief.1.json'))
print(not d.get('options') and all(p.get('now_fixed') is None for p in d['problems']))")" True
ok "  which the brief says to use, not memory"      "$(grep -c 'recognisable from the record, not from your memory' "$brief_md")" 1

printf '\n  write 2, the whole of it\n'
echo '{"lens":"sibling diff","severity":"should","claim":"the description and the code disagree"}' \
  | review-desk finding add --review 1 --file - > "$work/seq"
ok "a finding is numbered before the brief names it" "$(cat "$work/seq")" 1
python3 - "$work/half.json" "$work/full.json" <<'PY'
import json, pathlib, sys
doc = json.loads(pathlib.Path(sys.argv[1]).read_text())
doc.update({
    "headline": "A retry now carries the first delivery's key, so one event is delivered once.",
    "support_table": {"title": "Who decides", "columns": ["Question", "Today", "After"],
                      "rows": [["Who retries a delivery", "the queue", "the queue"],
                               ["What a repeat costs", "a second order", "nothing"],
                               ["Who names a delivery", "nobody", "the event"]]},
    "flow_after_caption": "After",
    "flow_after": [[{"title": "An order changes"}],
                   [{"title": "The job posts with a key", "problem": 1},
                    {"title": "The receiver drops a repeat", "problem": 2}],
                   [{"title": "The queue retries with the same key", "problem": 1}],
                   [{"title": "The receiver stores one", "problem": 2}]],
    "options": [
        {"key": "A", "title": "Retry inside the request", "argument_for": "no queue at all",
         "argument_against": "it blocks the response", "chosen": False, "proposed_by": "ticket",
         "verdicts": [{"problem": 1, "verdict": "partly", "why": "still a second delivery"},
                      {"problem": 2, "verdict": "stays", "why": "nothing is recorded"}]},
        {"key": "B", "title": "An idempotency key per event", "argument_for": "delivered once",
         "argument_against": "one more column", "chosen": True, "proposed_by": "both",
         "verdicts": [{"problem": 1, "verdict": "fixed", "why": "the receiver dedupes"},
                      {"problem": 2, "verdict": "fixed", "why": "the key is the record"}]},
        {"key": "C", "title": "Let the receiver ask us for what it missed",
         "argument_for": "nothing to retry", "argument_against": "not our system to change",
         "chosen": False, "proposed_by": "blind_pass",
         "verdicts": [{"problem": 1, "verdict": "not_assessed"},
                      {"problem": 2, "verdict": "not_assessed"}]},
    ],
    "blind_pass": {"given": "## The system\nposted when an order changes\n",
                   "pick_key": "B", "pick_why": "The cheapest option that fixes both.",
                   "looked_up": "nothing",
                   "questions": ["Does the receiver already drop a repeat?"]},
    "approach_verdict": "The right shape for the problem.",
    "provenance": "from the ticket, the description and the code at a1b2c3d",
    "parts": [{"title": "The key, stored per event",
               "one_line": "A retry reuses the key the first delivery carried.",
               "summary": "The event gets a key when it is first posted, and every retry of it "
                          "carries the same one, so the receiver can tell a repeat from a new "
                          "order.",
               "fixes": [1, 2],
               "files": [{"path": "jobs/DeliverWebhook.php", "lines_added": 96,
                          "lines_removed": 22, "in_diff": True},
                         {"path": "docs/webhooks.md", "lines_added": 0, "lines_removed": 0,
                          "in_diff": False}]}],
    "open_choices": [{"left_open": "Where the key is stored", "chosen": "a column on the event",
                      "why": "the publish stays one statement", "departs_from_ticket": False}],
    "disagreements": [{"description_says": "a retry is dropped after a day",
                       "code_does": "it is retried for ever", "finding_seq": 1}],
})
for problem in doc["problems"]:
    problem["now_fixed"] = "It is the same delivery, named by the same key."
    problem["detail_title"] = "The key"
    problem["detail_before"] = ["DeliverWebhook posted with no identifier."]
    problem["detail_after"] = ["It reuses the event's key on every attempt."]
doc.pop("confirmation_required")
doc.pop("confirmation_not_required_because")
pathlib.Path(sys.argv[2]).write_text(json.dumps(doc, indent=1))
PY
ok "the whole brief is accepted"                    "$(rc brief put --review 1 --file "$work/full.json")" 0
ok "  and its fields are the table's, all of them"  "$(keys "$work/full.json")" "$(ask "d['roots']")"
ok "  none of which is one the store would refuse"  "$(ask "d['unknown_roots']")" "[]"
ok "  false then true leaves layer 2 the developer's" "$(cat "$work/rd.layer2.1")" waiting_on_you
ok "  and the brief waits for the one after write 2" "$(grep -c 'wait for the .brief_settled. that follows write 2' "$brief_md")" 1

printf '\n  what the read withholds, with the whole brief on the record\n'
# The pour is read back AFTER write 2, which is the only way the absences below mean anything:
# every string asserted absent is one the record now holds.
quiet brief problem-statement --review 1 --json
ok "the read answers with one document"             "$(keys "$work/ps")" "['problem_statement']"
ok "  holding six fields, which are the problem half" "$(python3 -c "
import json
print(sorted(json.load(open('$work/ps'))['problem_statement']))")" "['flow_before', 'flow_before_caption', 'how_it_works_today', 'problem', 'problems', 'review_id']"
ok "  with no now-fixed line on any problem"        "$(python3 -c "
import json
d = json.load(open('$work/ps'))['problem_statement']
print(len([p for p in d['problems'] if 'now_fixed' in p]))")" 0
python3 "$work/pour.py" "$work/ps" "$work/poured.md"
ok "the poured brief carries the before flow"       "$(grep -c 'the app enqueues a job' "$work/poured.md")" 1
ok "  numbering by row, so a split row shares one"  "$(grep -c '^2\. [^*]' "$work/poured.md")" 2
ok "  one number per row and no more"               "$(grep -c '^4\. [^*]' "$work/poured.md")" 1
ok "  and never numbers past the last row"          "$(grep -c '^5\. ' "$work/poured.md")" 0
ok "  and carries every numbered problem"           "$(grep -c '^[12]\. \*\*' "$work/poured.md")" 2
ok "  but not the headline"                         "$(grep -c 'delivered once' "$work/poured.md")" 0
ok "  nor a box of the after flow"                  "$(grep -c 'posts with a key' "$work/poured.md")" 0
ok "  nor a now-fixed line"                         "$(grep -c 'named by the same key' "$work/poured.md")" 0
ok "  nor an option the author considered"           "$(grep -c 'idempotency key per event' "$work/poured.md")" 0
ok "  nor a part of the solution"                   "$(grep -c 'DeliverWebhook' "$work/poured.md")" 0

printf '\n  the blind pass as three states, not two\n'
ok "an option only the blind pass raised reads as ran" "$(cat "$work/rd.state.1")" ran
ok "  and the brief says to mark it blind_pass"     "$(grep -c 'An option the pass raised and the ticket did not is .blind_pass.' "$brief_md")" 1
ok "  and not to flatten one they both raised"      "$(grep -c 'do not flatten it to' "$brief_md")" 1
python3 - "$work/full.json" "$work/nothingnew.json" "$work/notrun.json" <<'PY'
import json, pathlib, sys
doc = json.loads(pathlib.Path(sys.argv[1]).read_text())
for option in doc["options"]:
    option["proposed_by"] = "ticket"
pathlib.Path(sys.argv[2]).write_text(json.dumps(doc))
doc.pop("blind_pass")
pathlib.Path(sys.argv[3]).write_text(json.dumps(doc))
PY
ok "a pass that put none forward is accepted"       "$(rc brief put --review 1 --file "$work/nothingnew.json")" 0
ok "  and reads as ran-and-found-nothing"           "$(cat "$work/rd.state.1")" ran_and_found_nothing
ok "a pass that did not run is accepted"            "$(rc brief put --review 1 --file "$work/notrun.json")" 0
ok "  and reads as not-run"                         "$(cat "$work/rd.state.1")" not_run
ok "  and the brief gives a recipe for each state"  "$(grep -c 'ran_and_found_nothing' "$brief_md")" 1
# Why that recipe says "every option `ticket`" and not just "no `blind_pass`". Without this the
# row had no control: dropping the pass and leaving an option attributed to it reads as a clean
# `not_run` to anything that only checks for the pass, and exits 1 against the store.
python3 - "$work/notrun.json" "$work/orphan.json" <<'PY'
import json, pathlib, sys
doc = json.loads(pathlib.Path(sys.argv[1]).read_text())
doc["options"][2]["proposed_by"] = "blind_pass"
pathlib.Path(sys.argv[2]).write_text(json.dumps(doc))
PY
ok "an option left on a pass that is not recorded is refused" "$(rc brief put --review 1 --file "$work/orphan.json")" 1
ok "  naming the option and what it claims"         "$(grep -c 'options.proposed_by holds option C' "$work/err")" 1
ok "  which is why the recipe says every option ticket" "$(grep -c 'every option .ticket., and the reason in .provenance.' "$brief_md")" 1

printf '\n  the refusals the brief is written around\n'
instance '{"mode":"auto"}'
python3 - "$work/full.json" "$work/needsgate.json" "$work/droppedflow.json" "$work/old.json" \
         "$work/dropped.json" <<'PY'
import json, pathlib, sys
doc = json.loads(pathlib.Path(sys.argv[1]).read_text())
gated = dict(doc, confirmation_required=False,
             confirmation_not_required_because="brief_gate is never for this instance")
pathlib.Path(sys.argv[2]).write_text(json.dumps(gated))
# TWO documents, because a dropped problem is refused by everything that referred to it and
# only the first refusal is reported. This one keeps the flow marks, so a FLOW refuses it.
flow = json.loads(json.dumps(doc))
flow["problems"] = [p for p in flow["problems"] if p["number"] != 2]
pathlib.Path(sys.argv[3]).write_text(json.dumps(flow))
# And this one unmarks both flows, so what is left to refuse it is the orphaned VERDICT.
# Rows emptied by the filter go with them: an empty row is refused for its own reason.
dropped = json.loads(json.dumps(flow))
for field in ("flow_before", "flow_after"):
    kept = [[b for b in row if b.get("problem") != 2] for row in dropped[field]]
    dropped[field] = [row for row in kept if row]
pathlib.Path(sys.argv[5]).write_text(json.dumps(dropped))
old = json.loads(pathlib.Path(sys.argv[1]).read_text())
old["blind_pass_state"] = "ran"
pathlib.Path(sys.argv[4]).write_text(json.dumps(old))
PY
echo '{"lens":"l","severity":"should","claim":"c"}' \
  | review-desk finding add --review 2 --file - > /dev/null
ok "a brief asking for confirmation is accepted"    "$(rc brief put --review 2 --file "$work/full.json")" 0
ok "  and cannot then be rewritten as needing none" "$(rc brief put --review 2 --file "$work/needsgate.json")" 1
ok "  which is why write 1 writes false, not true"  "$(grep -c '.brief_gate: never. would be unreachable' "$brief_md")" 1

# The trap under `brief_gate: always`: write 2 is "write 1's fields written again", and write
# 1's fields include the REASON. Dropping only the flag leaves a brief that requires
# confirmation and carries a reason for needing none, which is refused -- after step 5, with
# the whole brief in hand. Both fields have to go.
python3 - "$work/full.json" "$work/reasononly.json" <<'PY'
import json, pathlib, sys
doc = json.loads(pathlib.Path(sys.argv[1]).read_text())
doc["confirmation_not_required_because"] = "problem half only — the full brief follows at step 5"
pathlib.Path(sys.argv[2]).write_text(json.dumps(doc))
PY
ok "write 1's reason carried into write 2 is refused" "$(rc brief put --review 5 --file "$work/reasononly.json")" 1
ok "  and the brief says to drop both gate fields"  "$(grep -c 'neither gate field' "$brief_md")" 1

# A new head commit is a different review id, so a later round holds no brief and the read it
# would pour from answers with nothing. The brief used to say a later round finds the problem
# half already there; it does not.
ok "the read on a review with no brief exits 1"     "$(rc brief problem-statement --review 9)" 1
ok "  and the brief says a new head is a new id"    "$(grep -c 'new head commit is a different' "$brief_md")" 1
ok "a disagreement before its finding is refused"   "$(rc brief put --review 3 --file "$work/full.json")" 1
ok "  naming the finding that does not exist"       "$(grep -c 'finding 3/1, which does not exist' "$work/err")" 1
ok "  and the brief says to add the finding first"  "$(grep -c 'so .finding add. it first' "$brief_md")" 1
echo '{"lens":"l","severity":"should","claim":"c"}' \
  | review-desk finding add --review 3 --file - > /dev/null
ok "  and is accepted once the finding exists"      "$(rc brief put --review 3 --file "$work/full.json")" 0
# A SECOND write, which is what the claim is about: review 1 holds the whole brief first, so
# the refusal is the one a worker meets at step 5 rather than one a first write would give too.
echo '{"lens":"l","severity":"should","claim":"c"}' \
  | review-desk finding add --review 1 --file - > /dev/null
ok "the whole brief lands on review 1 first"        "$(rc brief put --review 1 --file "$work/full.json")" 0
ok "dropping a problem refuses the second write"    "$(rc brief put --review 1 --file "$work/droppedflow.json")" 1
ok "  on the flow box that marked it"               "$(grep -c 'flow_before names problem 2' "$work/err")" 1
ok "and unmarking the flows does not rescue it"     "$(rc brief put --review 1 --file "$work/dropped.json")" 1
ok "  the verdict that scored against it refuses too" "$(grep -c 'verdicts\[\].problem names problem 2' "$work/err")" 1
ok "  and the brief forbids dropping or renumbering" "$(grep -c 'Never drop a problem, and never renumber one' "$brief_md")" 1
ok "an unknown field is exit 1, not exit 2"         "$(rc brief put --review 4 --file "$work/old.json")" 1
ok "  and the brief reads that as a Review Desk too old" "$(grep -c 'older than the field\*\*, not a broken' "$brief_md")" 1
ok "  reading how much older out of the refusal"    "$(grep -c 'how much older is in the refusal' "$brief_md")" 1
ok "  one field behind: drop it and write again"    "$(grep -c 'drop that one field and write again' "$brief_md")" 1
ok "  older than the brief: the five old fields"    "$(grep -c 'older than the structured brief itself' "$brief_md")" 1
ok "  and the cases are not to be confused"        "$(grep -c 'Do not read one of the first two as the third' "$brief_md")" 1
ok "  with the list read for the field's own level" "$(grep -c 'the list for the level the field sits at' "$brief_md")" 1
ok "  both refusal shapes quoted, nested and top"  "$(grep -c 'unknown field .blind_pass_state., expected one of' "$brief_md")" 1
ok "  with the measured example that forced it"     "$(grep -c 'dropping .label. from the' "$brief_md")" 1

# `parts[].one_line` is the live example of that table's FIRST row, and the one a worker now
# meets at step 5 rather than at write 1. The stand-in's part member list is master's, so
# `pre919` is a Review Desk from before DEV-919 and the default is one with it. This is not a
# second reading of the refusal: it is the same reading, driven over a part.
echo '{"lens":"l","severity":"should","claim":"c"}' \
  | review-desk finding add --review 6 --file - > /dev/null
echo pre919 > "$work/rd.parts"
ok "a part field an older install lacks is refused"  "$(rc brief put --review 6 --file "$work/full.json")" 1
ok "  naming the part's own members and no others"   "$(grep -c "unknown field .one_line., expected one of .title., .summary., .fixes., .files." "$work/err")" 1
ok "  so it is not read as the brief being older"    "$(grep -c 'flow_before' "$work/err")" 0
python3 - "$work/full.json" "$work/nooneline.json" <<'DROP'
import json, pathlib, sys
doc = json.loads(pathlib.Path(sys.argv[1]).read_text())
for part in doc["parts"]:
    part.pop("one_line")
pathlib.Path(sys.argv[2]).write_text(json.dumps(doc))
DROP
ok "  and the same document without it is accepted"  "$(rc brief put --review 6 --file "$work/nooneline.json")" 0
ok "  with every other field of the part kept"       "$(python3 "$work/partkeys.py" "$work/rd.brief.6.json")" "['files', 'fixes', 'summary', 'title']"
ok "  which is what the brief says to do"            "$(grep -c 'drop .one_line. from every part and' "$brief_md")" 1
ok "  and it says to keep writing the field"         "$(grep -c 'Write the field$' "$brief_md")" 1
rm -f "$work/rd.parts"
ok "an install that has the field stores it whole"   "$(rc brief put --review 6 --file "$work/full.json")" 0
ok "  one line on the part, beside its summary"      "$(python3 "$work/partkeys.py" "$work/rd.brief.6.json")" "['files', 'fixes', 'one_line', 'summary', 'title']"
ok "  and the brief names the field in its table"    "$(grep -c '| \*\*Parts\*\* | `parts\[\].title`, `.one_line`, `.summary`' "$brief_md")" 1

printf '\n  the brief is linted before it is sent, and never before that\n'
# The first two assertions RUN the linter over the two documents this harness built, which is
# the whole point: review.md tells a worker to write a brief that passes it, and the document
# the brief's own tables prescribe is the one being measured. The rest assert what review.md
# tells a worker to run and when.
lint () { set +e; python3 "$root/skills/review-craft/brief_lint.py" "$@" > "$work/lint" 2>&1
          echo $?; set -e; }
ok "the whole brief this harness built passes the linter" "$(lint "$work/full.json")" 0
ok "  on every one of its rules"                    "$(sed -n 's|^\([0-9]*\)/\1 checks passed$|all|p' "$work/lint")" all
ok "the problem half does NOT pass it"              "$(lint "$work/half.json")" 1
# `^FAIL  [a-z]` is the rule rows; the linter's closing verdict line is `FAIL — ...` and
# counting it made four failures read as five.
ok "  failing the four the brief names, and no more" "$(grep -c '^FAIL  [a-z]' "$work/lint")" 4
ok "  which are the change half, every one"         "$(grep '^FAIL  [a-z]' "$work/lint" | awk '{print $2}' | sort | tr '\n' ' ')" "headline.present picture.after problems.marked_after problems.now_line "
ok "every quotation --limits makes of understand.md is in it" "$(python3 "$work/limitslots.py" \
    "$root/skills/review-craft/brief_lint.py" "$understand_md")" "11 checked; none missing"
ok "the linter is named for write 2"                "$(grep -c 'Write 2 is linted before it is sent' "$brief_md")" 1
ok "  with the command a worker can run"            "$(grep -c 'brief_lint.py' "$brief_md")" 4
ok "  and step 6 checks before it shows"            "$(grep -c 'Check it, then show your principal' "$brief_md")" 1
ok "write 1 is explicitly NOT linted"               "$(grep -c 'Do not lint write 1' "$brief_md")" 1
# The number in the prose, crossed against the run three assertions above. The first version
# pinned 6, a count off a malformed fixture that the sentence's own list contradicted; it is 4,
# and now a document that drifts fails the run rather than only the grep.
ok "  with the count it would fail by"              "$(grep -c '4 of its 24 checks fail' "$brief_md")" 1
ok "the linter needs no Review Desk"                "$(grep -c 'It needs no Review Desk' "$brief_md")" 1
ok "  so it runs with Review Desk absent too"       "$(grep -c 'with Review Desk absent, write the' "$brief_md")" 1
ok "an absent linter is a broken install, said loudly" "$(grep -c 'brief_lint.py. that is not there is a broken install' "$brief_md")" 1
ok "  and not confused with Review Desk's exit 2"   "$(grep -c 'these are two different absences' "$brief_md")" 1

printf '\n  absent and broken are still what they were\n'
instance '{"mode":"auto"}'
echo broken > "$work/rd.mode"
ok "a broken Review Desk breaks brief put too, with 2" "$(rc brief put --review 1 --file "$work/half.json")" 2
ok "  which the brief answers once and carries on"  "$(grep -c 'once to the Dispatcher and then finish the review' "$brief_md")" 1
instance '{"mode":"auto"}'
hide
put gh-portal-412 mode=review status=claimed repo=acme/portal number=412 title=T url=u --by test
set +e; D brief gh-portal-412 > "$work/out" 2>&1; set -e
ok "an absent Review Desk puts no command in a brief" "$(count 'brief put')" 0
ok "  nor the problem-only read"                      "$(count 'problem-statement')" 0
show

# =============================================================================================
printf '\nNegative controls for the posting check and the brief\n'
# The one whose failure is public: a byte-exact body comparison on GitHub's own CRLF.
sed 's/^    lines = (text or "")\.replace("\\r\\n", "\\n")\.replace("\\r", "\\n")\.split("\\n")$/    return (text or "")  # NORMALISE REVERSED/' \
    "$disp" > "$work/nonorm.py"
ok "the normalise reversal changed one line"           "$(grep -c 'NORMALISE REVERSED' "$work/nonorm.py")" 1
instance '{"mode":"auto"}'
put gh-portal-412 mode=review status=done repo=acme/portal number=412 --not-ready closed --by test
reviews <<'JSON'
[[{"id": 9005, "state": "COMMENTED", "submitted_at": "2026-10-09T05:00:00Z",
   "user": {"login": "devdeveloper"},
   "body": "The queue-with-backoff approach fits the ticket.  \r\n\r\n### Problem fit\r\n\r\nIt does.\r\n"}]]
JSON
set +e
DISPATCHER_INSTANCE="$inst" python3 "$work/nonorm.py" review-posted gh-portal-412 \
  --approved-at 1791518400 --body-file "$work/body.md" --json > "$work/out" 2>"$work/err"
set -e
ok "no normalising: CRLF reads as not posted"          "$(says '"posted": false')" yes

sed 's/^    reviews = gh_pages(gh("api", "--paginate", "--slurp",$/    reviews = gh_pages(gh("api",  # PAGINATE REVERSED/' \
    "$disp" > "$work/nopage.py"
ok "the paginate reversal changed one line"            "$(grep -c 'PAGINATE REVERSED' "$work/nopage.py")" 1

# The three controls for DEV-883's block. Each rewrites the BRIEF, not the code: what is under
# test there is a table of field names, so a control has to break the table.

# Two reversals, because the crossing has two halves and only one of them catches each. A
# renamed ROOT is a field the store refuses; a renamed MEMBER of a root it accepts is not, and
# is caught instead by the coverage check against the contract's page table. The first version
# of this control broke a member and asserted against the root check, which reported ok --
# which is the whole reason a control is written before the test is believed.
sed 's/`support_table\.title`/`support_tables.title`/' "$brief_md" > "$work/badroot.md"
ok "the root reversal changed one line"                "$(grep -c 'support_tables.title' "$work/badroot.md")" 1
ok "a field the store would refuse is NOT reported ok" "$(ask "d['unknown_roots'] == []" "$work/badroot.md")" False

# The two controls for the layer table's arithmetic. Each breaks the EXAMPLE, not the prose, which
# is the half a grep for the rule cannot see.
sed 's/| `9 options, C built` |/| `9 options, 4 of them not on the ticket, C built` |/' \
    "$brief_md" > "$work/baddetail.md"
ok "the detail-length reversal changed one line"       "$(grep -c '9 options, 4 of them not on the ticket, C built' "$work/baddetail.md")" 2
ok "a detail example over four words is NOT reported ok" "$(layers "d['over_four'] == []" "$work/baddetail.md")" False
ok "  and it is named, so the fix is findable"         "$(layers "len(d['over_four'])" "$work/baddetail.md")" 1

sed 's/^| 4 solution map | step 5 | `right shape, one departure` | Parts · .*$/| 4 solution map | step 5 | `right shape, one departure` | |/' \
    "$brief_md" > "$work/badfacts.md"
ok "the facts reversal emptied one cell"               "$(grep -c '^| 4 solution map | step 5 | .right shape, one departure. | |$' "$work/badfacts.md")" 1
ok "a step with no facts cell is caught"               "$(layers "d['cells_filled']" "$work/badfacts.md")" 6
ok "  and it drops out of the five that carry them"    "$(layers "d['rows_with_facts']" "$work/badfacts.md")" 4

sed 's/^| \*\*What the pass was given\*\* | `blind_pass\.given` |/| **What the pass was given** | `blind_pass.handed` |/' \
    "$brief_md" > "$work/badfield.md"
ok "the member reversal changed one line"              "$(grep -c 'blind_pass.handed' "$work/badfield.md")" 1
ok "  and it is the root check that does NOT catch it" "$(ask "d['unknown_roots']" "$work/badfield.md")" "[]"
ok "a renamed member is caught by the page coverage"   "$(ask "d['missing_contract']" "$work/badfield.md")" "['blind_pass.given']"

# The control for the limits crossing, and the drift it is named after: DEV-883 renamed
# "How it works today" and `--limits` went on citing it, in the same repository, with nothing
# crossing the two. Put the old name back and the crossing must say so.
sed "s/'Supporting table /'How it works today /" \
    "$root/skills/review-craft/brief_lint.py" > "$work/badlimits.py"
ok "the citation reversal changed one line"            "$(grep -c "How it works today \.\.\. 3" "$work/badlimits.py")" 1
# And the second half of the quotation, which a name-only check could not have judged.
sed "s/'Options \.\.\. a title of at most 12 words'/'Options ... a title under 12 words'/" \
    "$root/skills/review-craft/brief_lint.py" > "$work/badquote.py"
ok "the reworded-quotation reversal changed one line"  "$(grep -c "a title under 12 words" "$work/badquote.py")" 1
ok "a citation reworded where the slot stayed is caught" "$(python3 "$work/limitslots.py" \
    "$work/badquote.py" "$understand_md")" "11 checked; a title under 12 words"
ok "a limit citing a slot that is gone is caught"      "$(python3 "$work/limitslots.py" \
    "$work/badlimits.py" "$understand_md")" "11 checked; How it works today (not a slot)"

# The control for the worked example's one-line column. The example is markdown, nothing but
# this arithmetic reads it, and an example that breaks the rule it sits beside teaches the
# breach -- so the arithmetic has to be shown catching one.
sed 's/| Each file is carried and retried on its own. |/| Each file is carried on its own and retried on its own, three times over. |/' \
    "$understand_md" > "$work/badexample.md"
ok "the one-line reversal changed one line"            "$(grep -c 'three times over' "$work/badexample.md")" 1
ok "a one-line form over twelve words is caught"       "$(worked "len(d['one_lines_over_12'])" "$work/badexample.md")" 1
ok "  and it is named, so the fix is findable"         "$(worked "d['one_lines_over_12'][0][:20]" "$work/badexample.md")" "Each file is carried"

sed 's/^| \*\*The system\*\* | `how_it_works_today` | \*\*1\*\* |/| **The sytsem** | `how_it_works_today` | **1** |/' \
    "$brief_md" > "$work/badslot.md"
ok "the slot-name reversal changed one line"           "$(grep -c 'The sytsem' "$work/badslot.md")" 1
ok "a slot understand.md does not define is caught"    "$(ask "d['slots_improvised']" "$work/badslot.md")" "['The sytsem']"
ok "  and the slot it left behind is caught too"       "$(ask "d['slots_unsaved']" "$work/badslot.md")" "['The system']"

sed '/^| `## What is wrong`, its opening line | `problem` |$/d' "$brief_md" > "$work/badpour2.md"
ok "the unpoured reversal removed one line"            "$(grep -c 'its opening line' "$work/badpour2.md")" 0
ok "a served field poured nowhere is caught"           "$(ask "d['pour_unpoured']" "$work/badpour2.md")" "['problem']"

sed 's/| `## The system` | `how_it_works_today` |/| `## The system` | `headline` |/' \
    "$brief_md" > "$work/badpour.md"
ok "the pour reversal changed one line"                "$(grep -c '| `## The system` | `headline` |' "$work/badpour.md")" 1
ok "pouring from a field the read withholds is caught" "$(ask "d['pour_unserved']" "$work/badpour.md")" "['headline']"

sed 's/^| \*\*Before\*\* | `flow_before\[\]\[\]`, with `flow_before_caption` | \*\*1\*\* |/| **Before** | `flow_before[][]`, with `flow_before_caption` | 2 |/' \
    "$brief_md" > "$work/badwrite.md"
ok "the write-column reversal changed one line"        "$(grep -c '^| \*\*Before\*\* | .flow_before\[\]\[\]., with .flow_before_caption. | 2 |' "$work/badwrite.md")" 1
ok "a problem-half field moved to write 2 is caught"   "$(ask "d['write1'] == d['served_expected']" "$work/badwrite.md")" False

# A citation's hash is a commit on a Review Desk branch, and a rebase rewrites it. On 12 October
# 2026 all four this brief cited had stopped resolving at once, so a reader following any of them
# found nothing and could not tell whether the claim had ever been true. These two assertions are
# the guard: the brief says what a hash is and what to do when it has gone, and no citation points
# at one of the four known-dead ones. Short single-line substrings, because the prose rewraps.
ok "the brief says what its hashes are"             "$(grep -c 'hashes in this file are where a claim was measured' "$brief_md")" 1
ok "  and that a rebase deletes them"               "$(grep -c 'a rebase rewrites them' "$brief_md")" 1
# Matched as `review-desk <hash>`, the form a citation takes, NOT as a bare hash: the note names
# f762e61 on purpose as the case that died within hours of being written, and an assertion that
# forbade the mention would delete the evidence for the rule it is guarding.
ok "  offers none of the five dead ones as evidence" "$(grep -cE 'review-desk `(a64f8a9|13a78ee|bae4f5e|c17d335|f762e61)`' "$brief_md" || true)" 0
# f762e61 joined that list the day it was written: it replaced one of the four on 12 October 2026
# and its pull request rebased again before merging, so it died within hours. The citations now
# name master, where a merge commit is not rewritten, and this asserts the brief got there.
ok "  and cites master instead"                     "$([ "$(grep -c '41bbc10' "$brief_md")" -gt 0 ] && echo yes || echo no)" yes

finish
