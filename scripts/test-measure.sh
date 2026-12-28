#!/bin/sh
# Tests for skills/measure/measure.py. Every source is synthetic and in a temp folder: made-up
# transcripts, a fake `gh`, and small Review Desk and Floor databases. No network, no real store.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
# A full template: plain `mktemp -d` ignores TMPDIR on macOS.
tmp=${TMPDIR:-/tmp}
work=$(mktemp -d "${tmp%/}/locus.XXXXXX")
trap 'rm -rf "$work"' EXIT
export MEASURE_DB="$work/store/measure.db" MEASURE_TRANSCRIPTS="$work/projects"
export MEASURE_REVIEW_DESK="$work/rd.db" MEASURE_FLOOR="$work/floor.db" MEASURE_LIVE="$work/live.json"
mkdir -p "$work/bin" "$work/projects"
PATH="$work/bin:$PATH"; export PATH
# The weekly report counts from Monday midnight, local time. In a zone where it is around noon now, that
# midnight is always hours away, so the made-up hours before "now" fall in one week.
hour=$(date -u +%H)
export TZ="NOON$((${hour#0} - 12))"

pass=0
fail=0
ok () {
  if [ "$2" = "$3" ]; then
    pass=$((pass + 1)); printf '  ok    %-62s %s\n' "$1" "$2"
  else
    fail=$((fail + 1)); printf '  FAIL  %-62s expected %s, got %s\n' "$1" "$3" "$2"
  fi
}
run () { set +e; python3 "$root/skills/measure/measure.py" "$@" >"$work/out" 2>&1; code=$?; set -e; }
says () { grep -q -- "$1" "$work/out" && echo yes || echo no; }
sql () { python3 -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute(sys.argv[2]).fetchone()[0])' "$MEASURE_DB" "$1"; }

run report
ok "report before any collect fails" "$code" 1
ok "  and says what to run" "$(says 'collect. first')" yes
ok "  and creates no store" "$([ -e "$MEASURE_DB" ] && echo yes || echo no)" no

python3 - "$work" <<'EOF'
import datetime as dt, json, os, sqlite3, sys, time
work = sys.argv[1]
now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
def iso(minutes): return (now - dt.timedelta(minutes=minutes)).isoformat().replace("+00:00", ".123Z")
def said(i, mins, out, *blocks, model="m1"):
    return {"type": "assistant", "timestamp": iso(mins), "cwd": "/x/.allele/sessions/shop/aaaa",
            "gitBranch": "main", "message": {"id": i, "model": model, "usage": {
                "input_tokens": 1, "output_tokens": out, "cache_read_input_tokens": 100},
                "content": list(blocks) or [{"type": "text", "text": "CANARY-reply"}]}}
def call(i, name, **args): return {"type": "tool_use", "id": i, "name": name, "input": args}
def result(i, mins, **extra):
    return {"type": "user", "timestamp": iso(mins), "toolUseResult": extra, "message": {
        "content": [{"type": "tool_result", "tool_use_id": i, "content": "CANARY-result"}]}}
def user(text, mins, **extra):
    return {"type": "user", "timestamp": iso(mins), "message": {"content": text}, **extra}
def link(n, repo="Acme/Shop"):
    return {"type": "pr-link", "prNumber": n, "prRepository": repo, "timestamp": iso(1)}
def write(rel, *rows, tail=""):
    p = os.path.join(work, "projects", rel); os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f: f.write("".join(json.dumps(r) + "\n" for r in rows) + tail)
    time.sleep(0.02)
note = "<task-notification><tool-use-id>%s</tool-use-id></task-notification>"
hub, api, web = "aaaaaaaa-1", "bbbbbbbb-2", "cccccccc-3"
write(f"p/{hub}.jsonl", {"type": "custom-title", "customTitle": "CANARY-title"}, user("CANARY-ask", 61),
      said("h1", 60, 10), said("h1", 60, 400), link(1),
      said("h2", 50, 100, call("t1", "SendMessage", to="x", message="CANARY-message")),
      result("t1", 50, msg_id="d1"), tail='{"type": "assistant", "mess')
write(f"p/{hub}/subagents/agent-1.jsonl", said("s1", 55, 50))
write(f"p/{api}.jsonl", user("CANARY-peer", 49, origin={"kind": "peer", "msg_id": "d1", "name": "CANARY-title"}),
      said("a0", 52, 10), said("a1", 48, 200), said("a2", 20, 30, call("w1", "Bash", command="floor inbox --wait")),
      user(note % "w1", 15), said("a3", 14, 70), user("next", 9), said("a4", 8, 5),
      said("a5", 7, 6, call("b1", "Bash", command="echo the floor plan; ls floor")))
# A resumed copy: repeats a1, then adds its own work.
write(f"p/{web}.jsonl", said("a1", 48, 200), said("w1", 47, 40), said("w0", 46, 9, model="<synthetic>"))
rd = sqlite3.connect(work + "/rd.db")
rd.executescript("""CREATE TABLE reviews (id INTEGER, repo TEXT, pr INTEGER, round INTEGER, session_id TEXT, created_at INTEGER);
CREATE TABLE drafts (review_id INTEGER, approved_at INTEGER, posted_at INTEGER, body TEXT);
CREATE TABLE findings (review_id INTEGER, round_status TEXT, claim TEXT);""")
t = int(now.timestamp())
rd.executemany("INSERT INTO reviews VALUES (?,?,?,?,?,?)",
               [(1, "acme/shop", 1, 1, None, t), (2, "acme/shop", 1, 2, None, t), (3, "acme/shop", 77, 1, None, t)])
rd.execute("INSERT INTO drafts VALUES (3, ?, NULL, 'CANARY-draft')", (t + 7200,))
rd.executemany("INSERT INTO findings VALUES (?,?,'CANARY-claim')", [(1, "new"), (2, "fixed"), (2, "new")])
rd.commit()
fl = sqlite3.connect(work + "/floor.db")
fl.executescript("""CREATE TABLE agents (id INTEGER, key TEXT, project TEXT, area TEXT, joined_at TEXT);
CREATE TABLE sessions (claude_id TEXT, key TEXT);
CREATE TABLE entries (id INTEGER, agent_id INTEGER, kind TEXT, reply_to INTEGER, created_at TEXT, body TEXT);
CREATE TABLE deliveries (entry_id INTEGER, agent_id INTEGER, read_at TEXT, effect INTEGER, note TEXT);
CREATE TABLE useful (entry_id INTEGER, agent_id INTEGER, at TEXT, why TEXT);""")
at = lambda m: (now - dt.timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M:%S")
fl.executemany("INSERT INTO agents VALUES (?,?,?,?,?)", [(1, "claude:1", "shop", "hub", at(30)), (2, "allele:shop/bbbbbbbb", "other", "api", at(29))])
fl.execute("INSERT INTO sessions VALUES (?, 'claude:1')", (hub,))
fl.executemany("INSERT INTO entries VALUES (?,?,?,?,?,'CANARY-post')", [(1, 1, "say", None, at(28)), (2, 2, "reply", 1, at(27))])
fl.execute("INSERT INTO deliveries VALUES (1, 2, ?, 1, 'CANARY-note')", (at(27),))
fl.execute("INSERT INTO useful VALUES (1, 2, ?, 'CANARY-why')", (at(27),))
fl.commit()
def pr(n, branch, hours): return {"number": n, "state": "MERGED", "createdAt": iso(60 * hours), "mergedAt": iso(0),
    "headRefName": branch, "additions": 3, "deletions": 2, "changedFiles": 1, "title": "CANARY-pr"}
json.dump([pr(1, "feat", 4)], open(work + "/prs.json", "w"))
EOF
cat >"$work/bin/gh" <<'EOF'
#!/bin/sh
case "$*" in *acme/gone*) echo "no such repository" >&2; exit 1;; esac
cat "$(dirname "$0")/../prs.json"
EOF
chmod +x "$work/bin/gh"
"$work/bin/gh" >/dev/null 2>&1 </dev/null || :   # a first start can be very slow (DEV-2052)

run collect
ok "collect succeeds with a cut-off last line" "$code" 0
ok "  and says a line was skipped" "$(says '1 unreadable')" yes
ok "a repeated message id is one row" "$(sql "SELECT COUNT(*) FROM messages")" 10
ok "  and keeps its largest count" "$(sql "SELECT output FROM messages WHERE id='h1'")" 400
ok "a copied message stays with the older file" "$(sql "SELECT session FROM messages WHERE id='a1'")" bbbbbbbb-2
ok "subagent work counts under its parent" "$(sql "SELECT session FROM messages WHERE id='s1'")" aaaaaaaa-1
ok "a direct message joins sender to receiver" "$(sql "SELECT sender||'>'||receiver FROM direct")" "aaaaaaaa-1>bbbbbbbb-2"
ok "only the turn the Floor started is marked woken" "$(sql "SELECT group_concat(id) FROM messages WHERE floor_woken=1")" a3
ok "a command that only mentions a floor is not a call" "$(sql "SELECT group_concat(id) FROM messages WHERE floor_calls>0")" a2
counts () { python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); sys.dont_write_bytecode = True
import measure; print(*[int(measure.floor_use({"name": n})[0]) for n in sys.argv[2:]])' "$root/skills/measure" "$@"; }
ok "the Floor's tools count under any connection name" "$(counts mcp__floor__floor_say mcp__millryte__floor_say)" "1 1"
ok "  and another tool's beside them do not" "$(counts mcp__millryte__rulebook_list mcp__shop__list floor_say)" "0 0 0"
ok "no message text or title is in the store" "$(grep -c CANARY "$MEASURE_DB" || true)" 0
ok "the store is private to its owner" "$(python3 -c 'import os,sys; print(oct(os.stat(sys.argv[1]).st_mode & 0o777))' "$MEASURE_DB")" 0o600

run report --weeks 1
ok "report shows cost per PR when covered" "$(says ' 911 ')" yes
ok "  review rounds" "$(says '2.0 (1)')" yes
ok "  and other people's PRs apart" "$(says "other people's")" yes
run pr Acme/Shop#1
ok "pr shows the wait" "$(says '4.0 hours after opening')" yes
ok "  and the session's whole output" "$(says '^aaaaaaaa *550 ')" yes
run pr acme/shop#999
ok "an unknown pr fails" "$code" 1
run pr nonsense
ok "a malformed pr fails" "$(says 'OWNER/REPO#N')" yes

run run set demo --hub aaaa --area api=bbbb
ok "run set takes the split from the Floor" "$code" 0
run run show demo
ok "run show gives the hub's share before" "$(says "Hub's share of output  *32%  *0%")" yes
ok "  and direct messages" "$(says 'hub to areas  *1  *0')" yes
run run set demo --hub aaaa --area api=aaaa
ok "the hub cannot be its own area" "$code" 1
run run set demo --hub zzzz --area api=bbbb
ok "an unknown session is refused" "$(says "matches 0")" yes
run run show other
ok "an unknown run fails and lists the known" "$(says 'demo')" yes
run floor
ok "floor counts replies across projects" "$(says '1 of them across projects')" yes
ok "  and says it is too early" "$(says 'Too early')" yes

# hub: 1 tool call and 1 private message at 50 minutes ago, 1 post at 28. api: 2 calls, 1 reply at 27.
row () { grep -- "$1" "$work/out" | sed 's/.*  //'; }
run posting --since 2h --calls 1
ok "posting counts private messages" "$(row 'Private messages')" 1
ok "  and posts" "$(row 'Posts on')" 2
ok "  and sessions that worked and never posted" "$(row 'Working')/$(row 'never posted')" "2/0 (0%)"
run posting --since 55m --until 40m --calls 1
ok "a period with a message and no post" "$(row 'Private')$(row 'Posts')/$(row 'Working')/$(row 'never posted')" "10/1/1 (100%)"
run posting --since 2h
ok "too few tool calls is not a working session" "$(row 'Working')" 0
python3 -c 'import datetime as d,json; print(json.dumps({"since": (d.datetime.now(d.timezone.utc)-d.timedelta(minutes=40)).isoformat()}))' >"$work/live.json"
run posting --split live --calls 1
ok "--split live compares equal periods" "$(grep -c '(0.0 days)' "$work/out")" 2
ok "  messages before, none after" "$(grep 'Private' "$work/out" | tr -s ' ')" "Private messages between sessions 1 0"
ok "  posts after, none before" "$(grep 'Posts on' "$work/out" | tr -s ' ')" "Posts on the Floor 0 2"
# A second session joins under the hub's name. The Floor cannot say which of the two posted.
floor_sql () { python3 -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.executescript(sys.argv[2]); c.commit()' "$work/floor.db" "$1"; }
printf '%s\n' "{\"type\":\"assistant\",\"timestamp\":\"$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc)-d.timedelta(minutes=5)).isoformat())')\",\"message\":{\"id\":\"k1\",\"model\":\"m1\",\"content\":[{\"type\":\"tool_use\",\"id\":\"kt\",\"name\":\"Read\",\"input\":{}}]}}" >"$work/projects/p/abababab-8.jsonl"
run posting --since 2h --calls 1
ok "no shared name, no remark about one" "$(says 'share a Floor name')" no
run collect --no-github
run posting --since 2h --calls 1
ok "a session that never joined is counted as never posting" "$(row 'Working')/$(row 'never posted')" "3/1 (33%)"
floor_sql "INSERT INTO sessions VALUES ('abababab-8', 'claude:1')"
run collect --no-github
run posting --since 2h --calls 1
ok "sessions that share a name all count as posting" "$(row 'Working')/$(row 'never posted')" "3/0 (0%)"
ok "  and the report says so" "$(says '^2 working sessions share a Floor name')" yes
rm "$work/live.json"
run posting --split live
ok "no recorded start date is an error that says so" "$code$(says 'no start date')" 1yes
run posting --since nonsense
ok "a time it cannot read is refused" "$code$(says 'cannot read the time')" 1yes
run posting --since 1h --until 2h
ok "a period that ends before it starts is refused" "$code" 1
run private --since 2h
ok "private prints the message and who sent it" "$(says '| CANARY-message')$(says 'shop/aaaaaaaa')" yesyes
ok "  and nothing else that was said" "$(grep -c CANARY "$work/out")" 1
ok "  and still saves no text" "$(grep -c CANARY "$MEASURE_DB" || true)" 0
run private --since 30m
ok "private keeps to its period" "$(says '^0 private messages')" yes

run collect --no-github
ok "a second collect reads nothing new" "$(says ' 0 new or changed')" yes
rm "$work/projects/p/aaaaaaaa-1.jsonl"
run collect --no-github
ok "rows outlive their transcript" "$(sql "SELECT output FROM messages WHERE id='h1'")" 400

python3 - "$work" <<'EOF'
import json, sys
w = sys.argv[1]
d = json.load(open(w + "/prs.json"))
json.dump(d + [dict(d[0], number=2, headRefName="x"), dict(d[0], number=3, headRefName="y")], open(w + "/prs.json", "w"))
open(w + "/projects/p/dddddddd-4.jsonl", "w").write(json.dumps(
    {"type": "pr-link", "prNumber": 5, "prRepository": "acme/gone", "timestamp": "2026-01-01T00:00:00Z"}) + "\n")
EOF
run collect
ok "a failing repository makes collect exit 1" "$code" 1
ok "  is named" "$(says 'FAILED for acme/gone: no such')" yes
ok "  and the others are still saved" "$(sql "SELECT COUNT(*) FROM prs")" 3
run report --weeks 1
ok "cost is hidden when most PRs have no session" "$(says ' hidden ')" yes

# Records of a shape nobody expected: one breaks the reading, the other only the writing.
printf '%s\n' '{"type":"pr-link","prRepository":"acme/shop"}' >"$work/projects/p/eeeeeeee-5.jsonl"
printf '%s\n' '{"type":"user","origin":{"kind":"peer","msg_id":"d9"},"gitBranch":"half","message":{"content":"x"}}' >"$work/projects/p/ffffffff-6.jsonl"
sleep 0.05
printf '%s\n' '{"type":"assistant","timestamp":"2026-01-01T00:00:00Z","message":{"id":"g1","model":"m1","usage":{"output_tokens":7}}}' >"$work/projects/p/99999999-7.jsonl"
run collect --no-github
ok "a transcript that cannot be saved makes collect exit 1" "$code" 1
ok "  both are named" "$(grep -c 'transcripts: FAILED for p/' "$work/out")" 2
ok "  the ones after them are saved" "$(sql "SELECT output FROM messages WHERE id='g1'")" 7
ok "  and nothing of the failed one is" "$(sql "SELECT COUNT(*) FROM sessions WHERE id='ffffffff-6'")" 0
printf '%s\n' '{"type":"pr-link","prRepository":"acme/shop","prNumber":9}' >"$work/projects/p/eeeeeeee-5.jsonl"
rm "$work/projects/p/ffffffff-6.jsonl"
run collect --no-github
ok "  and a mended one is read next time" "$code$(sql "SELECT number FROM session_prs WHERE session='eeeeeeee-5'")" 09

# A store from before tool calls were counted.
sqlite () { python3 -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.executescript(sys.argv[2]); c.commit()' "$MEASURE_DB" "$1"; }
sqlite "CREATE TABLE old AS SELECT id, session, at, model, input, output, cache_read, cache_write, floor_calls, floor_woken FROM messages;
  DROP TABLE messages; ALTER TABLE old RENAME TO messages; CREATE UNIQUE INDEX one_id ON messages (id);"
run posting --since 2h --calls 1
ok "an older store opens, and says what is unknown" "$code$(says 'before tool calls were counted')" 0yes
run collect --no-github
ok "  the next collect counts them" "$(sql "SELECT SUM(tools) FROM messages WHERE session='bbbbbbbb-2'")" 2
ok "  and an expired transcript stays unknown" "$(sql "SELECT tools IS NULL FROM messages WHERE id='h1'")" 1

echo "not a database, just text long enough to be read as a header......................................." >"$work/rd.db"
run collect --no-github
ok "a broken Review Desk store is loud" "$code$(says 'review desk: FAILED')" 1yes
rm "$work/rd.db" "$work/floor.db"
run collect --no-github
ok "missing stores are not an error" "$code" 0

printf '\n%s passed, %s failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
