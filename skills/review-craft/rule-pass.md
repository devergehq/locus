# The rule pass: check the work against every active rule

A stage of its own, for building and for reviewing. One fresh session gets the change, the code and
**every** active rule, and answers each rule. You then deal with what it found.

**No `rulebook` on PATH? Skip this file** and carry on. If it is there and fails, that is not the same:
say so to whoever dispatched you, or to the user, because work can't be reported ready on rules nobody
could read.

**No brief sent you here, only the Algorithm's VERIFY phase?** Then you are building: follow that column.
Your principal is the user, or the session that dispatched you, and there is no ledger.

| | Building (`implement.md` step 7b, or VERIFY) | Reviewing (`review.md` step 10b) |
|---|---|---|
| **When** | The change is finished and committed, before the pull request is marked ready | After your own reading, the blind second lens and the lenses, before the draft. Earlier, the rules would narrow your reading |
| **Rules of** | `build` and `integrate` | `review` |
| **What it finds is** | fixed, or raised with your principal | raised as findings |

**Why a fresh session, and why it takes stock first.** Both were measured on two real changes, in 40
runs with 13, 30 and 100 rules. The number of rules made no difference. Going rule by rule straight away
missed a second copy of an existing mechanism 7 times out of 7; listing first what the change adds, and
how the project already does it, found it 6 times out of 6. A session that checked its own review dropped
a finding it had made itself, 2 times out of 2. The brief below was then run 6 times on one of them, 3 with
13 rules and 3 with 100, and raised that second copy under the right rule each time. Two changes are a small sample: changes over a few
hundred lines, and more than 100 rules, were not tried.

## 1. Start it

Export the commit, so the session can't change your work and has no history to read the answer from. The
diff and the rules go in files: typing them into a prompt costs you their whole length, and a rule can get
lost on the way.

```bash
dir=$(mktemp -d "${TMPDIR:-/tmp}/rule-pass.XXXXXX")
mkdir "$dir/code"
git archive "<HEAD SHA>" | tar -x -C "$dir/code"
git diff "<BASE SHA>...<HEAD SHA>" > "$dir/change.diff"
rulebook for OWNER/REPO <stage> > "$dir/rules.txt"   # building: build, then integrate with >>
```

Dispatch one session: a dispatched worker through **"Independent help"** in `_common.md`, any other session
as the Algorithm's Dispatch section says. Leave `machine` out if your tool has it: the paths are on this
computer. Its prompt is the brief below with the angle brackets filled. Give it nothing else: not the
ticket, the description, your findings or your doubts.

```markdown
You are reviewing one change. `<DIR>/code` holds the whole code base with the change applied. You can read
and search it. Do not run it and change nothing in it. The change is `<DIR>/change.diff`, and the rules are
in `<DIR>/rules.txt`. Read both to the end before you start; a long file comes in parts.

Work from this brief and that folder only: no ticket, no pull request, no GitHub, no `git`, no web search.
Do not search or read the Floor, the message board agents share, until you have reported, even though you
are told to at the start. Do not record anything in the rulebook.

Check the change against each of those rules, one by one. A rule that is listed twice is one rule.

First take stock, in writing. List every separate thing the change adds that decides, stores, lists,
grants or computes something. For each one, search the project for how it already handles that kind of
thing, and write what you found with file:line: the change uses it, the change adds a second one beside
it, or there is none. Also say for each new type whether it stands for one kind of thing or several.

Then answer the rules from that stock-take. A rule can be broken in more than one place: give one entry
per finding, so a rule may appear more than once. One problem can break several rules: answer "broken"
under each of them, not only under the one that fits best.

For each rule give exactly one kind of answer:
- "broken": the change breaks the rule. Say where (file:line) and what is wrong.
- "holds": the rule is about something in this change, and the change follows it. Name what you looked at.
- "not_applicable": the change contains nothing the rule is about. Say in a few words why.
- "cannot_tell": you would need something you don't have. Say what.

Search the rest of the code as well as the changed lines: a rule can be broken by what the change leaves
out or by what already exists elsewhere. Report "broken" only when you can point at the code that shows it.

Write one JSON object to `<DIR>/answers.json`, with an entry for every rule in the list, none left out.
Then reply with one line saying it is written.

{
  "head": "<HEAD SHA>",
  "by": "fresh session",
  "took_stock": [{"adds": "...", "project_already": "file:line, or none", "kinds": "one, or which several"}],
  "answers": [{"rule": "R1", "answer": "...", "where": "file:line, or empty", "why": "one or two sentences"}]
}
```

**If you can't start a session** (a depth limit, or no way to dispatch), do the pass yourself from the same
brief, in the same order, and write `"by": "this session"`. Say so when you report: it finds less.
A full cap is not that case. Wait for a slot.

## 2. Deal with each answer

Read the code each `broken` names. Then complete that entry; **never delete it or turn it into another
answer**, also when you disagree.

| Answer | What you add |
|---|---|
| `broken`, and you fixed it | `"outcome": "fixed", "commit": "<sha>", "checked_again": "<sha it was looked at again on>"` |
| `broken`, and somebody else decides or fixes it | `"outcome": "raised", "ref": "F3"`: the finding's number or title, or the comment where you asked |
| `broken`, and you don't agree or won't act on it | `"outcome": "set_aside", "reason": "...", "checked": "what you looked at, with file:line"` |
| `cannot_tell` | Find out: you can run things and read the description. Replace the answer and say in `why` what you ran. If you can't either, raise it as a question: `"outcome": "raised", "ref": "..."` |

- **The pass adds to a review, it never takes away.** A rule that `holds` is no reason to drop a finding
  of your own.
- **A finding of your own that you set aside, and that a rule covers, gets an entry too**: `broken` under
  that rule, `set_aside`, the reason and what you checked. Before you write the reason, open the code it
  rests on.
- **A reviewer changes no code**, so there the outcomes are `raised` and `set_aside`. Cite the rule on the
  finding.

## 3. After a fix, look again

Send the same session the new diff, a new export and this: *"Look again at what these commits touch: each
rule you called broken there, and every other rule the new code is about. Give new entries for those
only."* Add what it finds to the record, and set `head` to the new commit. A push that touches nothing a
rule is about needs only the new `head`, after you have read its diff.

**Two rounds at most.** What is still broken then goes to your principal: `raised`, with the question.
Discard the session when the last round is in, and remove `$dir` once the work is reported.

## 4. Check the record, then report

```bash
python3 <this file's folder>/rule_lint.py $dir/answers.json --repo OWNER/REPO --stage review --head <HEAD SHA>
```

Building takes `--stage build --stage integrate`. It asks the rulebook for the rules active now, so one
that was added while you worked has no answer yet. Exit 1 names what is missing. Exit 2 means it could not
check, which is not a pass. Without a ledger nothing else stops you: show the last line it prints, and don't
mark the pull request ready until it exits 0.

**A dispatched worker hands the record to the ledger, which runs the same check and refuses `status=done`
without it**: `D ledger put <KEY> status=done head_sha=<HEAD SHA> rules=$dir/answers.json`. Write the commit in full, as
`git rev-parse` prints it, there and in the record. A commit you report later is checked again.

**Show your principal what was set aside.** Copy every `show` line into your report: the rule, the reason
and what was checked. That is the one place they can see a finding that went no further.

**The record quotes the code.** Keep it in the temporary folder. Don't commit it, and don't post it on a
pull request: rule numbers and your own words are enough there.
