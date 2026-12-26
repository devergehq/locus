#!/bin/sh
# Every shell script here must give mktemp a full path template.
#
# On macOS, `mktemp`, `mktemp -d` and `mktemp -d -t name` all ignore TMPDIR and write to
# /var/folders on the internal disk. Only a path template follows it:
#
#   tmp=${TMPDIR:-/tmp}
#   work=$(mktemp -d "${tmp%/}/locus.XXXXXX")
#
# Run: sh scripts/test-temp-folders.sh
set -eu

cd "$(dirname "$0")/.."

# Reads grep-style lines and prints those that call mktemp without a "…/name.XXXXXX" template.
# Whole-line comments are skipped, and so is this file, which has to spell the bad forms out.
plain_calls () {
  grep -E '(\$\(|`|^[^:]*:[0-9]+:[[:space:]]*)mktemp([^[:alnum:]_-]|$)' \
    | grep -vE '^[^:]*:[0-9]+:[[:space:]]*#' \
    | grep -vE 'mktemp (-d )?"[^"]*/[^"/]*XXXXXX"' || true
}

fail=0
for bad in 'x=$(mktemp)' 'x=$(mktemp -d)' 'x=$(cd "$(mktemp -d)" && pwd)' 'x=$(mktemp -d -t name)' 'mktemp -d'; do
  if [ -z "$(printf 'f:1:%s\n' "$bad" | plain_calls)" ]; then
    echo "  FAIL  the check misses: $bad"; fail=1
  fi
done
for good in 'x=$(mktemp -d "${tmp%/}/locus.XXXXXX")' 'x="$(mktemp "${tmp%/}/a.XXXXXX")"' '# plain `mktemp -d`'; do
  if [ -n "$(printf 'f:1:%s\n' "$good" | plain_calls)" ]; then
    echo "  FAIL  the check wrongly flags: $good"; fail=1
  fi
done

calls=$(git grep -nE 'mktemp' -- '*.sh' ':!scripts/test-temp-folders.sh' || true)
# No calls at all means the search broke, not that the scripts are clean.
[ -n "$calls" ] || { echo "  FAIL  found no mktemp call to check"; fail=1; }
found=$(printf '%s\n' "$calls" | plain_calls)
if [ -n "$found" ]; then
  echo "  FAIL  mktemp without a full template ignores TMPDIR on macOS:"
  printf '%s\n' "$found"
  fail=1
fi

[ "$fail" -eq 0 ] && echo "  ok    every mktemp call follows TMPDIR"
exit "$fail"
