#!/bin/sh
# Tests for `dispatcher.py ci-green`, the gate a coordinator runs before it calls a pull request
# green (DEV-1667). `gh` is a stand-in that prints made-up output, so nothing here uses the network,
# a credential or a live Dispatcher. Every repository and check name is invented.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
disp="$root/skills/dispatcher/dispatcher.py"
# A full template: plain `mktemp -d` ignores TMPDIR on macOS.
tmp=${TMPDIR:-/tmp}
work=$(cd "$(mktemp -d "${tmp%/}/locus.XXXXXX")" && pwd -P)
trap 'rm -rf "$work"' EXIT
inst="$work/inst"
mkdir -p "$inst" "$work/bin"

cat > "$work/bin/gh" <<'EOF'
#!/bin/sh
echo "$*" >> "$GH_FAKE/calls"
cat "$GH_FAKE/stdout"
cat "$GH_FAKE/stderr" >&2
exit "$(cat "$GH_FAKE/code")"
EOF
chmod +x "$work/bin/gh"
PATH="$work/bin:$PATH"; GH_FAKE="$work"
export PATH GH_FAKE
"$work/bin/gh" >/dev/null 2>&1 </dev/null || :   # a first start can be very slow (DEV-2052)

pass=0
fail=0
ok () {
  if [ "$2" = "$3" ]; then
    pass=$((pass + 1)); printf '  ok    %s\n' "$1"
  else
    fail=$((fail + 1)); printf '  FAIL  %s\n        expected %s\n        got      %s\n' "$1" "$3" "$2"
  fi
}

config () { printf '%s\n' "$1" > "$inst/config.json"; }
# gh_says 'Name=STATE;Name=STATE' [exit code] [stderr]
gh_says () {
  python3 - "$1" > "$work/stdout" <<'EOF'
import json, sys
rows = [r.rsplit("=", 1) for r in sys.argv[1].split(";") if r]
print(json.dumps([{"name": n, "state": s} for n, s in rows]) if rows else "", end="")
EOF
  printf '%s' "${2:-0}" > "$work/code"; printf '%s' "${3:-}" > "$work/stderr"
}
# gate [pull request] -> $out is the first line, with the temp folder's path taken out; $rc
gate () {
  : > "$work/calls"
  rc=0
  python3 "$disp" --instance "$inst" ci-green "${1:-acme/storefront#12}" > "$work/out" 2>&1 || rc=$?
  out=$(sed "s|$inst|INST|g" "$work/out")
}
unset_is () {
  ok "$1: says NOT SET" "$(printf '%s' "$out" | cut -c1-8)" "NOT SET:"
  ok "$1: exits 1" "$rc" 1
  ok "$1: never asks GitHub" "$(wc -c < "$work/calls" | tr -d ' ')" 0
}

SET='{"ci":{"required_checks":{"acme/storefront":["Unit Tests","Lint","Type Check"]}}}'

printf 'With the names set\n'
config "$SET"
gh_says 'Unit Tests=SUCCESS;Lint=SUCCESS;Type Check=SUCCESS;labeller=FAILURE'
gate
ok "all passed" "$out" "ok: 3 of 3 required checks passed"
ok "all passed: exits 0" "$rc" 0
ok "it asks about that pull request" "$(cat "$work/calls")" \
  "pr checks 12 --repo acme/storefront --json name,state"
gate 'Acme/Storefront#12'
ok "the repository matches in any case" "$out" "ok: 3 of 3 required checks passed"

gh_says 'Unit Tests=FAILURE;Lint=SUCCESS;Type Check=SKIPPED'
gate
ok "failed and skipped" "$out" "FAILING: Unit Tests=FAILURE, Type Check=SKIPPED"
ok "failed: exits 1" "$rc" 1
gh_says 'Unit Tests=IN_PROGRESS;Lint=SUCCESS;Type Check=SUCCESS' 8
gate
ok "still running is not a pass" "$out" "FAILING: Unit Tests=IN_PROGRESS"
gh_says 'Unit Tests=SUCCESS;Unit Tests=FAILURE;Lint=SUCCESS;Type Check=SUCCESS'
gate
ok "one name, two results: both must pass" "$out" "FAILING: Unit Tests=FAILURE"

gh_says 'labeller=SUCCESS;Lint=SUCCESS'
gate
ok "never created" "$out" \
  "MISSING: only 1 of 3 required checks exist, no Unit Tests, Type Check"
ok "missing: exits 1" "$rc" 1
gh_says 'Lint=FAILURE;Unit Tests=SUCCESS'
gate
ok "missing and failing are both said" "$out" \
  "MISSING: only 2 of 3 required checks exist, no Type Check; FAILING: Lint=FAILURE"
gh_says 'Unit Tests (1/3)=SUCCESS;Unit Tests (2/3)=SUCCESS;Unit Tests (3/3)=SUCCESS;Lint=SUCCESS'
gate
ok "shards do not stand in for another check" "$out" \
  "MISSING: only 1 of 3 required checks exist, no Unit Tests, Type Check"
gh_says '' 1 "no checks reported on the 'some-branch' branch"
gate
ok "no checks at all is MISSING" "$out" \
  "MISSING: only 0 of 3 required checks exist, no Unit Tests, Lint, Type Check"

printf '\nWhen GitHub or the config cannot be read\n'
gh_says '' 1 'HTTP 502'
gate
ok "gh failed" "$out" "UNKNOWN: the checks on acme/storefront#12 could not be read: gh pr checks: HTTP 502"
ok "gh failed: exits 1" "$rc" 1
gate 'acme/storefront'
ok "no number" "$out" "'acme/storefront' is not OWNER/REPO#N"
config '{ not json'
gate
ok "broken config" "$(printf '%s' "$out" | cut -c1-8) $rc" "UNKNOWN: 1"

# Everything has passed here, under the example names too, so any fallback would answer "ok".
printf '\nWithout the names, even when every check passed\n'
gh_says 'Unit Tests=SUCCESS;Lint=SUCCESS;Type Check=SUCCESS;Unit Test Coverage=SUCCESS;API Lint=SUCCESS;Contract Tests=SUCCESS;Web Unit Tests=SUCCESS;Type Generation=SUCCESS'
config '{}';                                                          gate; unset_is "no ci block"
ok "it names the repository, the setting and the file" "$out" \
  "NOT SET: no required check names for acme/storefront — add them to ci.required_checks in INST/config.json. This is not a pass: nothing was checked."
config '{"ci":{"required_checks":{"acme/other":["Lint"]}}}';          gate; unset_is "another repository's names"
config '{"ci":{"required_checks":{"acme/storefront":[]}}}';           gate; unset_is "an empty list"
config '{"ci":{"required_checks":{"acme/storefront":null}}}';         gate; unset_is "null"
config '{"ci":{"required_checks":{"acme/storefront":"Lint"}}}';       gate; unset_is "a string"
config '{"ci":{"required_checks":{"acme/storefront":["Lint",""]}}}';  gate; unset_is "a blank name"
config '{"ci":{"required_checks":{"acme/storefront":["Lint"],"Acme/Storefront":["Unit Tests"]}}}'
gate; unset_is "the same repository twice"
config '{"ci":{"required_checks":{"acme/storefront":["Lint","Never Ran"],"acme/storefront":["Lint"]}}}'
gate
ok "the same key twice does not drop the first list" "$out" \
  "UNKNOWN: INST/config.json could not be read: 'acme/storefront' is written twice"
ok "the same key twice: exits 1" "$rc" 1
cp "$root/skills/dispatcher/config.example.json" "$inst/config.json"; gate; unset_is "the shipped template"

printf '\nThe coordinator runs this gate\n'
doc="$root/skills/dispatcher/workers/stack.v2.md"
ok "stack.v2.md runs ci-green" "$(grep -c '^D ci-green ' "$doc")" 1
ok "  and picks out no check by a name of its own" "$(grep -c 'select(.name' "$doc" || true)" 0

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
