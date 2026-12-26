#!/bin/sh
# Unit tests for skills/review-craft/pr_lint.py.
#
# Every case here is a LOCAL draft. That is deliberate: the two checks that need
# GitHub (the real diff size, and whether the working-notes comment exists) are
# the ones a test cannot fake without either a network call or a mock of `gh`
# elaborate enough to be its own bug surface. What is tested is the arithmetic,
# the pattern matching and the exit contract — the parts that decide whether a
# description passes.
#
# The one GitHub-side behaviour that IS covered is the draft's own degradation:
# a draft that links to working notes must warn rather than pass silently,
# because a linter that reports PASS about a check it did not run is worse than
# one that reports nothing.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
lint="$root/skills/review-craft/pr_lint.py"

# A full template: plain `mktemp -d` ignores TMPDIR on macOS.
tmp=${TMPDIR:-/tmp}
work=$(mktemp -d "${tmp%/}/locus.XXXXXX")
trap 'rm -rf "$work"' EXIT

pass=0
fail=0
ok () {
  if [ "$2" = "$3" ]; then
    pass=$((pass + 1)); printf '  ok    %-54s %s\n' "$1" "$2"
  else
    fail=$((fail + 1)); printf '  FAIL  %-54s expected %s, got %s\n' "$1" "$3" "$2"
  fi
}

# run <changed-lines> <file>  -> exit code
run () { set +e; python3 "$lint" "$2" --changed-lines "$1" >"$work/out" 2>"$work/err"; c=$?; set -e; echo "$c"; }
# says <text> -> yes/no: is this text anywhere in the last run's output?
says () { grep -q -- "$1" "$work/out" && echo yes || echo no; }
# rule <name> -> yes/no: did the last run RAISE this finding?
#
# `says budget` is not the same question: the header line prints the budget on
# every run, pass or fail, so grepping for the word reports a finding that was
# never raised. The header is the thing this linter exists to make visible, so
# it is not going anywhere - the test has to be the precise one.
rule () { grep -qE "^  (ERROR|WARN ) $1( |\$)" "$work/out" && echo yes || echo no; }

# A description that carries the five things and stops.
cat > "$work/good.md" <<'EOF'
## Why

`OrderSurchargeExemption` compared the exemption against a hard-coded band
name that has not existed since the 2026-03 rename, so every exempt order was
charged the standard rate.

## What changed

The comparison now resolves the band through `BandRepository` rather than a
literal. One line of application code; the rest is the test that fails without it.

## What to look at

Whether `BandRepository::byCode` is the right lookup, or whether the exemption
should hold a band id instead of a code.

## Risks

Orders already charged at the wrong rate are not corrected by this change.
A backfill is TICKET-561.

## References

TICKET-543. Working notes: the comment titled Working notes.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
EOF

# The measured worst case from the census: 50 changed lines, 17,638 characters.
{
  printf '## Why\n\n'
  i=0
  while [ "$i" -lt 240 ]; do
    printf 'The census counted every write site in the billing module and recorded the query output below, row by row, with the order id and the band code.\n'
    i=$((i + 1))
  done
} > "$work/huge.md"

echo "Budget arithmetic"
ok "a small diff with a short body passes"      "$(run 50 "$work/good.md")" 0
ok "50 changed lines target 800 not 600"        "$(run 50 "$work/good.md" >/dev/null; grep -o 'target 800' "$work/out")" "target 800"
ok "300 changed lines target 3,600"             "$(run 300 "$work/good.md" >/dev/null; grep -o 'target 3,600' "$work/out")" "target 3,600"
ok "25,594 changed lines caps at 4,000"         "$(run 25594 "$work/good.md" >/dev/null; grep -o 'target 4,000' "$work/out")" "target 4,000"
ok "17k body on a 50-line diff fails"           "$(run 50 "$work/huge.md")" 1
ok "and names the budget rule"                  "$(rule 'budget')" yes
ok "and tells the author where it goes"         "$(says 'Working notes')" yes
ok "the same body on a huge diff still fails"   "$(run 25594 "$work/huge.md")" 1
ok "1.1x over is a warning, not an error"       "$(python3 -c "
import sys; sys.argv=['x']
open('$work/slightly.md','w').write('## Why\n\n' + 'word ' * 176)
")$(run 50 "$work/slightly.md")" 0

# The budget is a target, not a gate. The ERROR band starts at 2x (BUDGET_ERROR_MULTIPLE),
# raised from 1.25x on 20 September 2026 because 1.25x put a red check below the level
# practitioners call acceptable - a 1,200-char body for a small diff is 1.5x. These
# three pin the boundary, because a threshold nobody tests is a threshold that drifts back.
python3 -c "open('$work/b15.md','w').write('## Why\n\n' + 'x' * 1200)"   # 1.5x of 800
python3 -c "open('$work/b19.md','w').write('## Why\n\n' + 'x' * 1580)"   # 1.98x of 800
python3 -c "open('$work/b20.md','w').write('## Why\n\n' + 'x' * 1610)"   # 2.01x of 800
ok "1.5x is advisory, exits 0"                 "$(run 1 "$work/b15.md")" 0
ok "and says so rather than demanding a move"  "$(run 1 "$work/b15.md" >/dev/null; says 'Advisory below 2x')" yes
ok "just under 2x is still a warning"          "$(run 1 "$work/b19.md")" 0
ok "2x is an error"                            "$(run 1 "$work/b20.md")" 1
ok "and that is where the move is named"       "$(run 1 "$work/b20.md" >/dev/null; says 'Working notes')" yes
ok "the threshold constant is 2.0"             "$(python3 -c "import sys;sys.path.insert(0,'$root/skills/review-craft');import pr_lint;print(pr_lint.BUDGET_ERROR_MULTIPLE)")" 2.0

echo "Template fidelity"
mkdir -p "$work/tpl"
cat > "$work/tpl/bugfix.md" <<'EOF'
# Bug Fix Pull Request
## Summary
## Reviewer focus areas
## Security impact
## Deployment / rollback
## Related
EOF
cat > "$work/tpl/README.md" <<'EOF'
# Not a template
## This heading must never be matched against
EOF
tpl () { set +e; python3 "$lint" "$2" --changed-lines "$1" --templates "$work/tpl" ${3:-} >"$work/out" 2>&1; c=$?; set -e; echo "$c"; }
cat > "$work/full.md" <<'EOF'
## Summary
The exemption compared against a display label, not the enum name.
## Reviewer focus areas
Now on a money path; moves no money today.
## Security impact
None; the exemption only gets stricter.
## Deployment / rollback
None required. Rollback: revert the commit.
## Related
TICKET-543. Working notes: the comment titled Working notes.
EOF
ok "a filled template is quiet"          "$(tpl 50 "$work/full.md" >/dev/null; rule 'template')" no
ok "and exits 0"                         "$(tpl 50 "$work/full.md")" 0
{ cat "$work/full.md"; printf '\n## Extra thing we added\n\nMore detail.\n'; } > "$work/extra.md"
ok "extra headings are not a fault"      "$(tpl 50 "$work/extra.md" >/dev/null; rule 'template')" no
printf '## Summary\n\nJust this.\n' > "$work/thin.md"
ok "a missing section is reported"       "$(tpl 50 "$work/thin.md" >/dev/null; rule 'template')" yes
ok "and names the closest template"      "$(says 'bugfix.md')" yes
ok "README.md is not a template"         "$(tpl 50 "$work/thin.md" >/dev/null; says 'never be matched')" no
printf '## Wholly Unrelated\n\nNothing in common.\n' > "$work/alien.md"
ok "matching nothing is called out"      "$(tpl 50 "$work/alien.md" >/dev/null; rule 'template')" yes
ok "a repo with no templates is silent"  "$(run 50 "$work/thin.md" >/dev/null; rule 'template')" no

# Severity follows the STRENGTH OF THE CLAIM, not any repo's policy. A template the caller
# supplied is an assertion - this is the shape here - so drift is an error. One this script
# discovered by walking conventional paths is an inference, so drift is a warning. This is
# the whole policy, and it deliberately knows nothing about any particular repository.
ok "a SUPPLIED template makes drift fatal"  "$(tpl 50 "$work/thin.md")" 1
ok "and the header says it was supplied"    "$(says 'supplied template')" yes
ok "--template-advisory softens it"         "$(tpl 50 "$work/thin.md" --template-advisory)" 0
ok "a DISCOVERED template only warns"       "$(cd "$work" && mkdir -p docs/pr-templates && cp tpl/bugfix.md docs/pr-templates/ && set +e; python3 "$lint" "$work/thin.md" --changed-lines 50 >"$work/out" 2>&1; c=$?; set -e; echo $c)" 0
ok "and the header says it was discovered"  "$(says 'discovered template')" yes
ok "--require-template hardens that"        "$(cd "$work" && set +e; python3 "$lint" "$work/thin.md" --changed-lines 50 --require-template >"$work/out" 2>&1; c=$?; set -e; echo $c)" 1
ok "--no-templates skips the check"         "$(cd "$work" && set +e; python3 "$lint" "$work/thin.md" --changed-lines 50 --no-templates >"$work/out" 2>&1; c=$?; set -e; echo $c)" 0
ok "contradictory flags exit 2"             "$(tpl 50 "$work/thin.md" "--require-template --template-advisory")" 2
ok "a missing --template path exits 2"      "$(set +e; python3 "$lint" "$work/thin.md" --changed-lines 50 --template "$work/nope" >"$work/out" 2>&1; c=$?; set -e; echo $c)" 2
rm -rf "$work/docs"

echo "The caller can name sections the default list does not"
# The default exempt list is an intersection of what templates commonly ask for, not a
# closed set. A template with its own fixed-overhead sections passes them through.
python3 -c "
open('$work/custom.md','w').write(
  '## Summary\n\n' + 'x'*700 + '\n\n## On-call runbook\n\n' + 'y'*700 + '\n')"
ok "an unlisted section is charged"      "$(run 1 "$work/custom.md" >/dev/null; rule 'budget')" yes
xmpt () { set +e; python3 "$lint" "$2" --changed-lines "$1" --exempt-section "$3" >"$work/out" 2>&1; c=$?; set -e; echo "$c"; }
ok "until --exempt-section names it"     "$(xmpt 1 "$work/custom.md" 'on-call runbook' >/dev/null; rule 'budget')" no
ok "matching is case-insensitive"        "$(xmpt 1 "$work/custom.md" 'ON-CALL RUNBOOK' >/dev/null; rule 'budget')" no
ok "and it exits 0"                      "$(xmpt 1 "$work/custom.md" 'on-call runbook')" 0
python3 -c "
open('$work/rel.md','w').write(
  '## Summary\n\n' + 'x'*700 + '\n\n## Related\n\n' + 'y'*700 + '\n')"
# 1,420 counted against 800 is 1.8x - over the target, under the 2x error band, so the
# budget rule fires as a WARNING and the run still exits 0. Both halves are the point.
ok "--no-default-exempt drops the rest"  "$(set +e; python3 "$lint" "$work/rel.md" --changed-lines 1 --exempt-section 'on-call runbook' --no-default-exempt >"$work/out" 2>&1; c=$?; set -e; echo $c)" 0
ok "and then Related IS charged"         "$(rule 'budget')" yes
python3 -c "
open('$work/bigrel.md','w').write(
  '## Summary\n\n' + 'x'*700 + '\n\n## Related\n\n' + 'y'*4000 + '\n')"
ok "the cap charges the overflow"        "$(run 1 "$work/bigrel.md" >/dev/null; rule 'budget')" yes
ok "--exempt-cap moves the ceiling"      "$(set +e; python3 "$lint" "$work/bigrel.md" --changed-lines 1 --exempt-cap 6000 >"$work/out" 2>&1; c=$?; set -e; echo $c)" 0

echo "The budget charges content sections, not the template's fixed overhead"
# Exempt sections carry free up to EXEMPT_SECTION_CAP, so an author never shaves a ticket
# link, a security sentence or a rollback step to reach a character count.
python3 -c "
open('$work/exempt.md','w').write(
  '## Summary\n\n' + 'x'*700 + '\n\n## Related\n\n' + 'y'*700 + '\n')"
ok "700 chars of Related are free"       "$(run 1 "$work/exempt.md" >/dev/null; rule 'budget')" no
ok "and the header says how many"        "$(says 'characters not budgeted')" yes
python3 -c "
open('$work/dump.md','w').write(
  '## Summary\n\n' + 'x'*700 + '\n\n## Related\n\n' + 'y'*4000 + '\n')"
ok "but Related is not a hiding place"   "$(run 1 "$work/dump.md" >/dev/null; rule 'budget')" yes
ok "the cap is 750"                      "$(python3 -c "import sys;sys.path.insert(0,'$root/skills/review-craft');import pr_lint;print(pr_lint.EXEMPT_SECTION_CAP)")" 750
ok "an exempt section shows its cap"     "$(run 1 "$work/dump.md" >/dev/null; says '750 of')" yes

echo "Headings"
printf '## Why\n\n%s\n' "$(python3 -c "print('sentence about the change. ' * 70)")" > "$work/headed.md"
python3 -c "print('sentence about the change. ' * 70)" > "$work/flat.md"
ok "long body with headings is quiet"    "$(run 3000 "$work/headed.md" >/dev/null; rule 'headings')" no
ok "long body with none warns"           "$(run 3000 "$work/flat.md" >/dev/null; rule 'headings')" yes
ok "and a warning alone still exits 0"   "$(run 3000 "$work/flat.md")" 0

echo "Template placeholders"
for debris in '<!-- describe the change -->' '*(what changed)*' 'TBD' '<insert ticket>' 'Lorem ipsum' 'XXX'; do
  { cat "$work/good.md"; printf '\n%s\n' "$debris"; } > "$work/debris.md"
  ok "unfilled: $debris" "$(run 50 "$work/debris.md")" 1
done
ok "a filled description has none"       "$(run 50 "$work/good.md" >/dev/null; rule 'placeholder')" no

echo "Rotting date words"
{ cat "$work/good.md"; printf '\nThis is currently the only caller.\n'; } > "$work/rot.md"
ok "'currently' warns"                   "$(run 50 "$work/rot.md" >/dev/null; rule 'rotting-date')" yes
ok "but does not fail the build"         "$(run 50 "$work/rot.md")" 0
{ cat "$work/good.md"; printf '\n```\n# currently\n```\n'; } > "$work/rotfence.md"
ok "inside a code fence it is ignored"   "$(run 50 "$work/rotfence.md" >/dev/null; rule 'rotting-date')" no
{ cat "$work/good.md"; printf '\nAs of 2026-09-18 this is the only caller.\n'; } > "$work/dated.md"
ok "a real date is not a rotting word"   "$(run 50 "$work/dated.md" >/dev/null; rule 'rotting-date')" no

echo "The unit is raw characters, not a stripped 'visible' count"
# The constants were measured from raw stored bodies. A stripped count made the
# effective budget about a quarter looser than anything measured, and cost one
# author the ambiguity this test pins shut: 958 raw vs 797 "visible".
# 780 characters of prose - under the 800 floor - plus a link whose target is 120
# characters. Stripped of its target the body fits; as stored it does not, and as
# stored is what the squash copies.
printf '## Why\n\n[%s](https://example.test/%s)\n' \
  "$(python3 -c "print('x' * 770)")" "$(python3 -c "print('q' * 110)")" > "$work/linky.md"
ok "prose alone would fit the floor"     "$(python3 -c "print(len('x'*770) + len('## Why') + 4)")" 780
ok "but the link target takes it over"   "$(run 1 "$work/linky.md" >/dev/null; rule 'budget')" yes
ok "the attribution footer does not"     "$(python3 -c "
import sys; sys.path.insert(0,'$root/skills/review-craft'); import pr_lint
b='## Why\n\nbody text here.\n\n\u0001\u0001'.replace('\u0001\u0001','') + '\n🤖 Generated with [Claude Code](https://claude.com/claude-code)'
print(len(pr_lint.budgeted(b)))
")" "$(python3 -c "
import sys; sys.path.insert(0,'$root/skills/review-craft'); import pr_lint
print(len(pr_lint.budgeted('## Why\n\nbody text here.')))
")"

echo "Folds render, and the squash copies the tags, so they count"
{
  cat "$work/good.md"
  printf '\n<details><summary>Changed files</summary>\n\n'
  python3 -c "print('app/Billing/SomeLongFileName.php\n' * 120)"
  printf '</details>\n'
} > "$work/folded.md"
ok "a big fold in the body warns"        "$(run 50 "$work/folded.md" >/dev/null; rule 'fold-in-body')" yes
# The opposite of a review body and of a Linear ticket: a fold here is copied into
# the commit message in full, tags and all, so it is charged in full.
ok "folded text IS on the budget"        "$(run 50 "$work/folded.md" >/dev/null; rule 'budget')" yes

echo "Working notes are found by heading, never by position"
ok "a draft linking to them warns"       "$(run 50 "$work/good.md" >/dev/null; rule 'working-notes')" yes
grep -v 'Working notes' "$work/good.md" > "$work/nolink.md"
ok "one that does not is quiet"          "$(run 50 "$work/nolink.md" >/dev/null; rule 'working-notes')" no
# On the first PR written to this convention the working-notes comment is the SEVENTH,
# three days after the other six: the working moves out of the body late. A positional
# check would have failed the one PR written to this convention.
wn () { python3 -c "
import sys, json; sys.path.insert(0,'$root/skills/review-craft'); import pr_lint
body='## Related\nWorking notes: [link](x)'
print(','.join(f.rule for f in pr_lint.check_working_notes(body, json.loads(sys.argv[1]))) or 'none')
" "$1"; }
ok "heading on the newest of seven passes" \
   "$(wn '[{"body":"<!-- linear-linkback -->"},{"body":"a review"},{"body":"another"},{"body":"## Working notes (moved 18 Sep)\n\nthe census"}]')" none
ok "no such comment is an error"          "$(wn '[{"body":"<!-- linear-linkback -->"},{"body":"a review"}]')" working-notes
ok "a comment that merely mentions them does not count" \
   "$(wn '[{"body":"Description moved; the working notes are in a comment now."}]')" working-notes
ok "the heading must be on the first line" \
   "$(wn '[{"body":"Some preamble.\n\n## Working notes\n\nthe census"}]')" working-notes

echo "Exit contract: 0 pass, 1 errors, 2 could not run"
ok "no arguments exits 2"                "$(set +e; python3 "$lint" >/dev/null 2>&1; echo $?)" 2
ok "a draft with no --changed-lines is 2" "$(set +e; python3 "$lint" "$work/good.md" >/dev/null 2>&1; echo $?)" 2
ok "--pr without --repo is 2"            "$(set +e; python3 "$lint" --pr 1 >/dev/null 2>&1; echo $?)" 2
ok "a missing file is 2"                 "$(set +e; python3 "$lint" "$work/absent.md" --changed-lines 1 >/dev/null 2>&1; echo $?)" 2
: > "$work/empty.md"
ok "an empty description is an error"    "$(run 50 "$work/empty.md")" 1
ok "an unclosed code fence is an error"  "$(printf '## Why\n\n```\nnot closed\n' > "$work/fence.md"; run 50 "$work/fence.md")" 1

echo "The house style's own numbers"
ok "floor is 800"     "$(python3 -c "import sys;sys.path.insert(0,'$root/skills/review-craft');import pr_lint;print(pr_lint.budget_for(1))")" 800
ok "slope is 12"      "$(python3 -c "import sys;sys.path.insert(0,'$root/skills/review-craft');import pr_lint;print(pr_lint.budget_for(200))")" 2400
ok "ceiling is 4000"  "$(python3 -c "import sys;sys.path.insert(0,'$root/skills/review-craft');import pr_lint;print(pr_lint.budget_for(99999))")" 4000

printf '\n%s passed, %s failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
