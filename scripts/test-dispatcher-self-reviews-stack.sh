#!/bin/sh
# Self-reviews (DEV-2106): a stack of pull requests that is rebased, the brief, and doctor.
# The other half is test-dispatcher-self-reviews.sh.
. "$(dirname -- "$0")/lib-self-reviews.sh"

# =============================================================================================
printf '\n7. a stack\n'
# A real one, so the patches are git's own: three branches, each based on the one below. The files
# GitHub serves are the diff against the merge base with the pull request's OWN base.
g () { git -C "$work/stack" -c user.name=t -c user.email=t@example.com -c commit.gpgsign=false "$@" >/dev/null 2>&1; }
serve () {   # <n> <branch> <base>
  python3 - "$work/stack" "$2" "$3" > "$work/files.$1.json" <<'PY'
import json, subprocess, sys
repo, head, base = sys.argv[1:]
def git(*a): return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, check=True).stdout
rng = base + "..." + head
names = git("diff", "--name-only", rng).split()
def patch(n):
    text = git("diff", "-U3", rng, "--", n)
    return text[text.index("@@"):].rstrip("\n")
print(json.dumps([{"filename": n, "status": "modified", "patch": patch(n)} for n in names]))
PY
  pr "$1" ready=$SOON head="$(git -C "$work/stack" rev-parse "$2")"
}
serve_all () { serve 21 one main; serve 22 two one; serve 23 three two; }
stack () {
  rm -rf "$work/stack"; git init -q -b main "$work/stack"
  for f in a b c; do seq 1 40 | sed "s/^/$f /" > "$work/stack/$f.txt"; done
  g add .; g commit -m base
  below=main
  for pair in one:a two:b three:c; do
    name=${pair%%:*}; f=${pair##*:}
    g checkout -b "$name" "$below"; sed -i.bak "s/^$f 20\$/$f changed/" "$work/stack/$f.txt"; rm -f "$work/stack/"*.bak
    g commit -am "$name"; below=$name
  done
}
restack () {   # main moved: every branch is rebased, bottom first, so each one's BASE moves too
  g checkout one; g rebase main; g checkout two; g rebase --onto one "$1" two
  g checkout three; g rebase --onto two "$2" three
}
stack; on "${1:-$disp}"; serve_all
tick
ok "three become ready together: three events"         "$(offers)" 3
ok "  each with one record"                            "$(opens)" 3
for n in 21 22 23; do take $n active; started $n; done
tick
o1=$(git -C "$work/stack" rev-parse one); o2=$(git -C "$work/stack" rev-parse two); o3=$(git -C "$work/stack" rev-parse three)
g checkout main; echo new > "$work/stack/d.txt"; g add .; g commit -m more
restack "$o1" "$o2"; serve_all
ok "the rebase moved every head"                       "$(for p in one:$o1 two:$o2 three:$o3; do [ "$(git -C "$work/stack" rev-parse "${p%%:*}")" = "${p#*:}" ] || echo moved; done | grep -c moved)" 3
forget_calls; tick; lapse; tick
ok "  and wakes and starts nobody"                     "$(nothing)" 0
ok "  each one recorded as the same diff"              "$(grep '^review open' "$work/rd.calls" | grep -v -- --help | grep -c -- --diff-unchanged)" 3
# main changes the same files higher up: the diffs are the same, their line numbers are not.
o1=$(git -C "$work/stack" rev-parse one); o2=$(git -C "$work/stack" rev-parse two)
g checkout main; for f in a b c; do { echo top; cat "$work/stack/$f.txt"; } > "$work/t"; cp "$work/t" "$work/stack/$f.txt"; done; g commit -am shift
restack "$o1" "$o2"; serve_all
tick
ok "lines that moved wake each live session once"      "$(count '"event": "review_head_moved"')" 3
ok "  and start no new one"                            "$(offers)$(count review_desk_requested)" 00
tick
ok "  and are not said twice"                          "$(nothing)" 0
# A change in the bottom one reaches its own review and no other.
g checkout one; o1=$(git -C "$work/stack" rev-parse one); o2=$(git -C "$work/stack" rev-parse two)
sed -i.bak 's/^a 30$/a fixed/' "$work/stack/a.txt"; rm -f "$work/stack/"*.bak; g commit -am fix
g checkout two; g rebase --onto one "$o1" two; g checkout three; g rebase --onto two "$o2" three; serve_all
tick
ok "a fix at the bottom wakes the bottom review only"  "$(count '"event": "review_head_moved"')$(says '"key": "gh-portal-21"')" 1yes
# Fifteen at once. The limit is the Dispatcher's rule and no code enforces it, so what is pinned is
# what that rule needs: each arrives once, and a queued one comes back without being asked about.
on
n=100; while [ $n -lt 115 ]; do pr $n ready=$SOON; n=$((n + 1)); done
tick
ok "fifteen ready together are fifteen events"         "$(offers)" 15
ok "  none of them backlog"                            "$(count '"backlog": true')" 0
put gh-portal-100 mode=review status=queued repo=acme/portal number=100 --by dispatcher
lapse; tick
ok "  a queued one is offered again"                   "$(grep '"key": "gh-portal-100"' "$work/out" | grep -c '"ledger_status": "queued"')" 1
ok "  still not as backlog"                            "$(count '"backlog": true')" 0

printf '\n8. the brief\n'
instance '{"mode":"auto"}'; own acme/portal
put gh-portal-10 mode=review status=claimed repo=acme/portal number=10 author=devdeveloper --by dispatcher
put gh-portal-11 mode=review status=claimed repo=acme/portal number=11 author=someone --by dispatcher
D brief gh-portal-10 > "$work/out"
ok "the worker is told the principal is the author"    "$(says 'your principal wrote this pull request')" yes
ok "  that the review is a comment"                    "$(says 'posted as a COMMENT')" yes
ok "  and that it never changes the code"              "$(says 'never change the code')" yes
D brief gh-portal-11 > "$work/out"
ok "a review for somebody else is not told so"         "$(says 'Self-review')" no
own; D brief gh-portal-10 > "$work/out"
ok "nor is anything said without the setting"          "$(says 'Self-review')" no
ok "review.md has the section the brief names"         "$(grep -c '^## When your principal is the author' "$worker_md")" 1

printf '\n9. doctor\n'
doctor () { D doctor > "$work/out" 2>&1 || true; }
instance ''; doctor
ok "no line without the setting"                       "$(count 'self-reviews')" 0
own acme/portal; doctor
ok "a repository GitHub cannot show is a cross"        "$(says '✗ self-reviews: acme/portal cannot be read')" yes
own portal; doctor
ok "so is one that is not OWNER/REPO"                  "$(says '✗ self-reviews: .*not OWNER/REPO')" yes
tick
ok "  and the poller says it and searches nothing"     "$(says 'not OWNER/REPO')$(selfcalls)" yes0
own acme/portal
python3 - "$inst/config.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1])); c["github"]["login"] = ""; json.dump(c, open(sys.argv[1], "w"))
PY
tick
ok "without a login nothing is searched"               "$(selfcalls)$(says 'no author to look for')" 0yes

# =============================================================================================
printf '\nwithout each rule the answer is different\n'
broken "the unchanged diff" 'return bool(now == was["digest"])' 'return False'
stack; on "$b"; serve_all; tick "$b"; for n in 21 22 23; do take $n active; started $n; done; tick "$b"
o1=$(git -C "$work/stack" rev-parse one); o2=$(git -C "$work/stack" rev-parse two)
g checkout main; echo new > "$work/stack/d.txt"; g add .; g commit -m more; restack "$o1" "$o2"; serve_all; tick "$b"
ok "7: without $label a rebase wakes the stack"        "$(count '"event": "review_head_moved"')" 3


finish
