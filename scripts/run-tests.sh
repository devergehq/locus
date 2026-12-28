#!/bin/sh
# Runs every test-*.sh in a folder, several at once, and fails unless every one of them passed.
#
#   sh scripts/run-tests.sh             the test scripts beside this file
#   sh scripts/run-tests.sh <folder>    those in another folder
#   TEST_JOBS=8 sh scripts/run-tests.sh how many at once; one per processor core otherwise
#
# A new test-*.sh is found by its name and needs no entry anywhere. A line is printed when a
# script starts and when it ends. The full output comes afterwards, one script at a time, with
# the scripts that failed last and their names on the last line.
set -eu

# One script, for the xargs call below: its output to a file, its exit code to another.
if [ "${1:-}" = --one ]; then
  out=$2 name=$(basename "$3")
  echo "start  $name"
  began=$(date +%s)
  code=0
  sh "$3" > "$out/$name.log" 2>&1 < /dev/null || code=$?
  took=$(($(date +%s) - began))
  echo "$code" > "$out/$name.code"
  if [ "$code" -eq 0 ]; then echo "ok     $name (${took}s)"; else echo "FAILED $name (${took}s, exit $code)"; fi
  exit 0
fi

dir=${1:-$(dirname -- "$0")}
jobs=${TEST_JOBS:-$(getconf _NPROCESSORS_ONLN)}
tmp=${TMPDIR:-/tmp}
out=$(mktemp -d "${tmp%/}/locus.XXXXXX")
trap 'rm -rf "$out"' EXIT

[ -e "$(ls "$dir"/test-*.sh 2>/dev/null | head -1)" ] || { echo "no test-*.sh in $dir" >&2; exit 1; }

# Biggest file first: the long ones then start early, and none is left running alone at the end.
# `-n 1`, not `-I`: macOS refuses `-I` once the path is longer than 255 characters.
ls -S "$dir"/test-*.sh | tr '\n' '\0' | xargs -0 -n 1 -P "$jobs" sh "$0" --one "$out" || true

# What counts is the exit code each script left behind. One that left none was killed, or never
# ran, and that is a failure too.
show () {
  if [ -n "${GITHUB_ACTIONS:-}" ] && [ "$2" = ok ]; then echo "::group::$1"; else echo "== $1"; fi
  cat "$out/$1.log" 2>/dev/null || echo "(no output)"
  if [ -n "${GITHUB_ACTIONS:-}" ] && [ "$2" = ok ]; then echo "::endgroup::"; fi
}
failed= total=0
for f in "$dir"/test-*.sh; do
  name=$(basename "$f"); total=$((total + 1))
  if [ "$(cat "$out/$name.code" 2>/dev/null)" = 0 ]; then show "$name" ok; else failed="$failed $name"; fi
done
for name in $failed; do show "$name" failed; done

if [ -n "$failed" ]; then
  echo
  [ -z "${GITHUB_ACTIONS:-}" ] || echo "::error::Test scripts failed:$failed"
  echo "FAILED:$failed"
  exit 1
fi
echo
echo "All $total test scripts passed."
