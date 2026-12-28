#!/bin/sh
# Tests for run-tests.sh, the runner CI trusts: what it must never do is pass over a failure.
# Run: sh scripts/test-run-tests.sh
set -eu

runner="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/run-tests.sh"
tmp=${TMPDIR:-/tmp}
work=$(mktemp -d "${tmp%/}/locus.XXXXXX")
trap 'rm -rf "$work"' EXIT
unset GITHUB_ACTIONS TEST_JOBS

pass=0
fail=0
ok () {
  if [ "$2" = "$3" ]; then pass=$((pass + 1)); echo "  ok    $1"
  else fail=$((fail + 1)); echo "  FAIL  $1: expected $3, got $2"; fi
}
new () { dir="$work/$1"; mkdir -p "$dir"; }
add () { printf '%s\n' "$2" > "$dir/$1"; }
run () { code=0; sh "$runner" "$dir" > "$work/out" 2>&1 || code=$?; }
has () { if grep -q -- "$1" "$work/out"; then echo yes; else echo no; fi; }

new good
add test-a.sh 'echo from-a'
add test-b.sh 'echo from-b'
add other.sh 'echo from-other; exit 1'
run
ok "all passing exits 0"                          "$code" 0
ok "  and says how many ran"                      "$(tail -1 "$work/out")" "All 2 test scripts passed."
ok "  with the output of the first"               "$(has '^from-a$')" yes
ok "  and of the second"                          "$(has '^from-b$')" yes
ok "  and runs no file of another name"           "$(has from-other)" no

add test-new.sh 'echo from-new'
run
ok "a new test script is found by its name"       "$(has '^from-new$')" yes

add test-a.sh 'echo why-it-broke; exit 3'
run
ok "one failing script fails the run"             "$code" 1
ok "  is named on the last line"                  "$(tail -1 "$work/out")" "FAILED: test-a.sh"
ok "  with its output"                            "$(has '^why-it-broke$')" yes
ok "  and its exit code"                          "$(has 'FAILED test-a.sh (.*exit 3)')" yes
ok "  and the others still ran"                   "$(has '^from-new$')" yes

add test-b.sh 'exit 255'
run
ok "two failing scripts are both named"           "$(tail -1 "$work/out")" "FAILED: test-a.sh test-b.sh"
ok "  and exit 255 does not stop the rest"        "$(has '^from-new$')" yes

new killed
add test-a.sh 'echo from-a'
add test-gone.sh 'kill -9 $PPID; sleep 1'
run
ok "a script that leaves no result fails the run" "$code" 1
ok "  and is named"                               "$(has '^FAILED:.* test-gone.sh')" yes

new empty
run
ok "a folder with no test scripts fails"          "$code" 1

new "with a space"
add test-a.sh 'echo from-a'
run
ok "a folder with a space in its name works"      "$code" 0

# Each waits for the other's file, so one at a time could never pass.
new together
add test-a.sh "touch '$work/a'; n=0; until [ -e '$work/b' ]; do n=\$((n+1)); [ \$n -lt 60 ] || exit 1; sleep 1; done"
add test-b.sh "touch '$work/b'; n=0; until [ -e '$work/a' ]; do n=\$((n+1)); [ \$n -lt 60 ] || exit 1; sleep 1; done"
TEST_JOBS=2 run
ok "scripts run at the same time"                 "$code" 0

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
