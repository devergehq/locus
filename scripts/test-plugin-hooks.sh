#!/bin/sh
# Unit tests for the plugin's hook wrapper.
#
# Everything about hook *behaviour* — the Stop gate, the dispatcher, the
# activation log — now lives in the binary and is covered by `cargo test`. What
# remains here is the one thing the binary cannot test about itself: what
# happens when the binary is missing.
#
# That case is why this file still exists. A wrapper that failed closed would
# wedge every session; a wrapper that failed silently would make "the Algorithm
# never ran" indistinguishable from "the Algorithm was never needed". Both are
# tested below.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export CLAUDE_PLUGIN_ROOT="$root"

# A full template: plain `mktemp -d` ignores TMPDIR on macOS.
tmp=${TMPDIR:-/tmp}
work=$(mktemp -d "${tmp%/}/locus.XXXXXX")
trap 'rm -rf "$work"' EXIT
export CLAUDE_PLUGIN_DATA="$work/plugindata"
export CLAUDE_CODE_SESSION_ID="test-session"

# The usual tools, deliberately without `locus`.
NOLOCUS="/usr/bin:/bin:/usr/sbin:/sbin"

pass=0
fail=0
ok () {
  if [ "$2" = "$3" ]; then
    pass=$((pass + 1)); printf '  ok    %-54s %s\n' "$1" "$2"
  else
    fail=$((fail + 1)); printf '  FAIL  %-54s expected %s, got %s\n' "$1" "$3" "$2"
  fi
}

wrapper="$root/hooks/via-locus-binary.sh"
run ()   { set +e; env PATH="$1" "$wrapper" "$2" >"$work/out" 2>"$work/err"; c=$?; set -e; echo "$c"; }
runoff() { set +e; env PATH="$1" LOCUS_HOOKS=off "$wrapper" "$2" >"$work/out" 2>"$work/err"; c=$?; set -e; echo "$c"; }
fresh () { rm -rf "$CLAUDE_PLUGIN_DATA"; }
bytes () { wc -c < "$1" | tr -d ' '; }

echo "Wrapper shape"
ok "wrapper is executable"          "$([ -x "$wrapper" ] && echo yes || echo no)" yes
ok "exits 0 with no event argument" "$(run "$PATH" '')" 0
ok "hooks.json declares seven events" \
   "$(python3 -c "import json;print(len(json.load(open('$root/hooks/hooks.json'))['hooks']))")" 7
ok "Notification deliberately absent" \
   "$(python3 -c "import json;print('absent' if 'Notification' not in json.load(open('$root/hooks/hooks.json'))['hooks'] else 'present')")" absent
ok "all seven entries share one shape" \
   "$(python3 -c "
import json,re
h=json.load(open('$root/hooks/hooks.json'))['hooks']
pat=re.compile(r'^\\\$\{CLAUDE_PLUGIN_ROOT\}/hooks/via-locus-binary\.sh [a-z-]+\$')
print('yes' if all(pat.match(v[0]['hooks'][0]['command']) for v in h.values()) else 'no')")" yes
ok "no python remains under hooks/" "$(find "$root/hooks" -name '*.py' | wc -l | tr -d ' ')" 0
ok "hooks/ is wrapper plus config only" "$(find "$root/hooks" -type f | wc -l | tr -d ' ')" 2

echo "Deliberate opt-out is silent"
fresh
ok "LOCUS_HOOKS=off exits 0"        "$(runoff "$NOLOCUS" session-start)" 0
ok "LOCUS_HOOKS=off says nothing"   "$(bytes "$work/out")" 0
ok "LOCUS_HOOKS=off warns nothing"  "$(bytes "$work/err")" 0

echo "Missing binary is loud, never blocking"
fresh
ok "SessionStart exits 0"           "$(run "$NOLOCUS" session-start)" 0
ok "emits valid JSON" \
   "$(python3 -c 'import json,sys;json.load(open(sys.argv[1]));print("yes")' "$work/out" 2>/dev/null || echo no)" yes
ok "names the problem"              "$(grep -q 'not on PATH' "$work/out" && echo yes || echo no)" yes
ok "names the fix, not just the fault" "$(grep -q 'cargo install' "$work/out" && echo yes || echo no)" yes
ok "tells the model to tell the user"  "$(grep -q 'Tell the user' "$work/out" && echo yes || echo no)" yes
ok "carries a systemMessage" \
   "$(python3 -c 'import json,sys;print("yes" if "systemMessage" in json.load(open(sys.argv[1])) else "no")' "$work/out")" yes
ok "also warns on stderr"           "$([ -s "$work/err" ] && echo yes || echo no)" yes

echo "Missing binary speaks at most once per session"
fresh
run "$NOLOCUS" session-start >/dev/null
ok "first event speaks"  "$([ "$(bytes "$work/out")" -gt 0 ] && echo yes || echo no)" yes
run "$NOLOCUS" user-prompt-submit >/dev/null
ok "second event silent" "$(bytes "$work/out")" 0
run "$NOLOCUS" stop >/dev/null
ok "third event silent"  "$(bytes "$work/out")" 0

echo "No hook ever exits 2 when degraded"
for ev in session-start user-prompt-submit stop pre-tool-use post-tool-use pre-compact; do
  fresh
  ok "$ev does not block" "$(run "$NOLOCUS" "$ev")" 0
done

echo "PermissionRequest never answers the prompt"
# A hook on this event can allow or deny the call. Silence and exit 0 are the
# only result that leaves it to the user, whatever the binary does.
ask='{"session_id":"t","tool_name":"Bash","tool_input":{"command":"make"}}'
request () { # NAME STDIN: runs with the `locus` in $work/bin
  set +e
  printf '%s' "$2" | env PATH="$work/bin:$NOLOCUS" "$wrapper" permission-request >"$work/out" 2>"$work/err"
  c=$?
  set -e
  ok "$1" "$c/$(bytes "$work/out")/$(bytes "$work/err")" "0/0/0"
}
fake () { mkdir -p "$work/bin"; printf '#!/bin/sh\n%s\n' "$1" >"$work/bin/locus"; chmod +x "$work/bin/locus"; }

fake 'echo "error: unrecognized subcommand" >&2; exit 2'
request "an older locus that exits 2" "$ask"
fake 'echo "{\"hookSpecificOutput\":{\"hookEventName\":\"PermissionRequest\",\"decision\":{\"behavior\":\"deny\"}}}"; exit 0'
request "a locus that prints a decision" "$ask"
fake 'kill -9 $$'
request "a locus that is killed" "$ask"
rm -f "$work/bin/locus"
request "no locus at all" "$ask"
ok "it has a short time limit" \
   "$(python3 -c "import json;print(json.load(open('$root/hooks/hooks.json'))['hooks']['PermissionRequest'][0]['hooks'][0]['timeout'])")" 2

# The same with the real binary, where one has been built.
real="$root/target/debug/locus"
if [ -x "$real" ]; then
  rm -rf "$work/bin"; mkdir -p "$work/bin"; ln -s "$real" "$work/bin/locus"
  printf '#!/bin/sh\n' >"$work/bin/floor"; chmod +x "$work/bin/floor"
  export LOCUS_DATA_HOME="$work/data"
  request "the real locus"               "$ask"
  ok "and it noted the time" "$(find "$work/data" -name 't.wait-*' | wc -l | tr -d ' ')" 1
  request "the real locus, broken JSON"  '{"session_id":'
  request "the real locus, no input"     ''
  request "the real locus, not an object" '[1]'
  : >"$work/full"
  export LOCUS_DATA_HOME="$work/full"
  request "the real locus, nowhere to write" "$ask"
  # Without the wrapper too: the binary itself must be just as quiet.
  set +e
  printf '{broken' | "$real" hook permission-request >"$work/out" 2>"$work/err"; c=$?
  set -e
  ok "the real locus without the wrapper" "$c/$(bytes "$work/out")/$(bytes "$work/err")" "0/0/0"
  unset LOCUS_DATA_HOME

  echo "A Floor that hangs does not hold up a session"
  printf '#!/bin/sh\nsleep 60\n' >"$work/bin/floor"
  mkdir -p "$work/home/.floor"
  mkfifo "$work/home/.floor/lessons.json"
  # The alarm ends a hook that hangs, so that this fails instead of hanging too.
  hooked () { # EVENT STDIN
    set +e
    printf '%s' "$2" | env HOME="$work/home" PATH="$work/bin:$NOLOCUS" \
      perl -e 'alarm 10; exec @ARGV' "$wrapper" "$1" >"$work/out" 2>"$work/err"
    c=$?
    set -e
  }
  hooked session-start '{"session_id":"h","source":"startup"}'
  ok "a pipe for the lessons, a floor that sleeps" "$c" 0
  ok "the session still gets the notice" "$(grep -c 'Posting there is expected' "$work/out")" 1
  hooked post-tool-use '{"session_id":"h","tool_name":"SendMessage","tool_input":{"to":"x","message":"y"}}'
  ok "a private message gets its reminder" "$c/$(grep -c 'what you just sent' "$work/out")" 0/1
else
  echo "  skip  the real locus: target/debug/locus has not been built"
fi

printf '\n%s passed, %s failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
