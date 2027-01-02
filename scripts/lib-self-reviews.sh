# What the two test-dispatcher-self-reviews*.sh files share, on top of lib-review-desk.sh. Read in
# with `.`, never run.
. "$(dirname -- "$0")/lib-review-desk.sh"

OLD=2026-10-01T00:00:00Z     # long before any switch-on in this file
SOON=2099-01-01T00:00:00Z    # after it, whatever today's date is
LATER=2099-01-02T00:00:00Z
LAST=2099-01-03T00:00:00Z

# own [repo...]: list repositories under self_review_repos. `own` alone empties the list.
own () {
  python3 - "$inst/config.json" "$@" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
cfg["github"]["self_review_repos"] = sys.argv[2:]
json.dump(cfg, open(sys.argv[1], "w"))
PY
}
# pr <n> [field=json ...]: add or change one of the pull requests GitHub holds.
pr () {
  python3 - "$work/world.json" "$@" <<'PY'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1]); n = int(sys.argv[2])
world = json.loads(path.read_text()) if path.exists() else []
row = next((p for p in world if p["n"] == n), None)
if row is None:
    row = {"n": n, "repo": "acme/portal", "author": "devdeveloper", "head": "aaa%04d" % n,
           "created": "2026-10-01T00:00:00Z"}
    world.append(row)
for pair in sys.argv[3:]:
    field, _, value = pair.partition("=")
    try: row[field] = json.loads(value)
    except ValueError: row[field] = value
path.write_text(json.dumps(world))
PY
}
# reviewed <n> <id> <at> [body]: the principal submits a review of their own pull request.
reviewed () {
  python3 - "$work/world.json" "$1" "$2" "$3" "${4-Please look at the retry loop.}" <<'PY'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1]); world = json.loads(path.read_text())
row = next(p for p in world if p["n"] == int(sys.argv[2]))
row.setdefault("reviews", []).append(
    {"by": "devdeveloper", "id": int(sys.argv[3]), "at": sys.argv[4], "body": sys.argv[5]})
path.write_text(json.dumps(world))
PY
}
# posted_as <n> <github-review-id>: Review Desk's record that the round was posted.
posted_as () {
  post_round acme/portal "$1"
  python3 - "$work/rd.opens.json" "$1" "$2" <<'PY'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1]); store = json.loads(path.read_text())
store["acme/portal#" + sys.argv[2]]["github_review"] = sys.argv[3]
path.write_text(json.dumps(store))
PY
}
started () {
  python3 - "$work/rd.opens.json" "$1" <<'PY'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1]); store = json.loads(path.read_text())
store["acme/portal#" + sys.argv[2]].update({"session": "sess-" + sys.argv[2], "started": True})
path.write_text(json.dumps(store))
PY
}
# take <n> <status>: the Dispatcher's claim, with a live session on the review.
take () {
  put "gh-portal-$1" mode=review status="$2" repo=acme/portal number="$1" author=devdeveloper \
    session_id="sess-$1" session_name="Review #$1" \
    $([ "$2" != done ] || echo --not-ready closed) --by dispatcher
  session "sess-$1"
}
held () {   # <n>: is the key still one the poller is watching?
  python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); print("yes" if "gh-portal-"+sys.argv[2] in (s["prs_present"] or {}) else "no")' \
    "$inst/runtime/poll-state.json" "$1"
}
# tick [source]: one tick of a poller that is already running, so nothing is start-up backlog
# except what the setting itself makes backlog.
tick () { rc=$(run "${1:-$disp}" poll_on 1); }
# lapse: the re-offer window has passed for every key.
lapse () {
  python3 - "$inst/runtime/poll-state.json" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1]); s = json.loads(p.read_text())
s["emitted"] = {k: v - 100000 for k, v in s["emitted"].items()}
p.write_text(json.dumps(s))
PY
}
# left [source]: two ticks. A page that comes back empty is believed on the second one, so a pull
# request that was the only one there has left after two.
left () { rc=$(run "${1:-$disp}" poll_on 2); }
offers () { count '"event": "review_request"'; }
nothing () {   # no event that starts, wakes, clears or reoffers
  grep -cE '"event": "(review_request|review_rerequested|review_head_moved|review_cleared|review_out_of_play|review_desk_requested|review_desk_resume)"' "$work/out" || true
}
selfcalls () { grep -c 'READY_FOR_REVIEW_EVENT' "$work/gh.calls" || true; }

# on [source]: switched on, with one tick behind it, so that what follows is ordinary running.
on () {
  desk=${2:-}; [ -n "$desk" ] || desk='{"mode":"auto"}'
  instance "$desk"; no_sessions
  own acme/portal
  tick "${1:-$disp}"
}
# broken <name> <old> <new>: a copy of the source with one rule taken away.
broken () {
  python3 - "$disp" "$work/broken.py" "$2" "$3" <<'PY' || { fail=$((fail + 1)); echo "  FAIL  no such line: $1"; }
import sys
s = open(sys.argv[1]).read()
if s.count(sys.argv[3]) != 1: sys.exit(1)
open(sys.argv[2], "w").write(s.replace(sys.argv[3], sys.argv[4]))
PY
  label=$1
}
b="$work/broken.py"
