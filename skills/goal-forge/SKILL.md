---
id: goal-forge
name: Goal Forge
description: >-
  Distil prose, docs, notes, a Linear issue or a long conversation into a `/goal`
  stop-condition that Claude Code's goal evaluator can actually rule on, plus the
  context briefing that should precede it. Use whenever the user says "make me a goal",
  "write a goal prompt", "turn this into a goal", "set a /goal for this", "distil this
  into a stop condition", "goal condition", "what should my /goal be", or hands over
  requirements and asks for something to run autonomously until done. Also use when an
  existing /goal is spinning, looping, hit the block cap, or was declared met while the
  work plainly was not done.
triggers:
  - make me a goal
  - write a goal prompt
  - turn this into a goal
  - set a /goal for this
  - distil this into a stop condition
  - stop condition
  - goal condition
  - what should my /goal be
  - run autonomously until done
  - goal is spinning
  - goal hit the block cap
  - goal declared met but not done
tags:
  - goal
  - autonomy
  - verification
  - inert
requires:
  delegation: false
---

# Goal forge

Convert unstructured intent into an armed `/goal` condition.

> **Where the facts come from.** Behaviour marked *(docs)* is stated in Anthropic's public
> Claude Code documentation — [`/goal`](https://code.claude.com/docs/en/goal),
> [hooks](https://code.claude.com/docs/en/hooks#prompt-based-hooks) and
> [environment variables](https://code.claude.com/docs/en/env-vars). Behaviour marked
> *(observed)* was seen in Claude Code 2.1.252 and is not documented, so it may change in any
> release. Section 8 lists every constant with its status.

You are not writing a prompt. You are writing **the specification a second model rules
against**, with no tools and no access to the repo. Everything below follows from that.

---

## 1. What `/goal` actually is

`/goal <condition>` is a wrapper around a **session-scoped, prompt-based Stop hook** whose
prompt is the condition. Setting it starts a turn with that same condition as the directive
*(docs)*. Nothing else changes: not the permission mode, the model or the tools *(docs)*.
*Session-scoped* means it belongs to this session rather than to the project or your
settings. It does survive `--continue` / `--resume` of the same session *(docs)*.

When a turn ends, the hook fires. Claude Code sends **the condition + the conversation so
far** to the configured small fast model (Haiku unless `ANTHROPIC_DEFAULT_HAIKU_MODEL` says
otherwise), which does not call tools *(docs)*. A prompt hook's default timeout is 30
seconds *(docs)*. Thinking is disabled for the evaluator *(observed)*. In 2.1.252 the
condition was wrapped in an instruction to judge whether the stopping condition is satisfied
on transcript evidence only *(observed)*.

It returns one of three verdicts *(docs)*:

| Verdict | Effect |
|---|---|
| `{"ok": true}` | Goal is met. It clears itself and records an achieved entry, with turns, duration and token spend. |
| `{"ok": false, "reason": …}` | Stop is **blocked**. A new turn begins and the evaluator's `reason` becomes that turn's guidance. |
| `{"ok": false, "impossible": true}` | Condition can never hold. Goal clears and records a failed entry. |

In 2.1.252 the evaluator was told to **quote evidence from the transcript**, and to answer
"insufficient evidence in transcript" when it could not find any *(observed)*. **Treat it as
defaulting to false.**

**The transcript includes what Claude surfaced, tool results included, not just its prose.**
The docs give the example directly: "All tests in `test/auth` pass" works because Claude runs
the tests and the result appears in the transcript for the evaluator to read *(docs)*. So the
stdout of a command Claude ran is quotable evidence. The entire PROOF discipline below rests
on this. (Caveat: Claude Code truncates very long tool output before it reaches the
transcript, so compress noisy proof to a single line yourself.)

## 2. The six axioms

Every rule in this skill is derived from these. If you are unsure about a judgment call,
re-derive it from here rather than guessing.

- **AX1 — The transcript is the entire universe.** The evaluator cannot run your tests,
  read your files, or check the repo. If proof does not physically appear as text in the
  conversation, it does not exist. **Corollary: an absence can never be evidence.** No
  amount of "no test was deleted" is quotable — the evaluator can only fail to find a
  contradiction. Negative properties must be proven by a positive, quotable baseline.
- **AX2 — An assertion is admissible evidence.** If Claude writes "all tests pass" without
  running anything, that sentence *is* the evidence and the goal will be declared met.
  Naming the **command** and the **output shape** is the only thing that closes this hole.
- **AX3 — Every clause costs judgment reliability.** A cheap model, thinking disabled,
  30-second budget. Clauses that are not individually quotable make the verdict noisier,
  not stricter. 4,000 is a *limit*, not a target.
- **AX4 — Evidence has a half-life.** In 2.1.252 the transcript sent to the evaluator was
  capped at **50% of the evaluator model's context window**, about 100k tokens on the
  default evaluator *(observed)*. Past that the earlier prefix was dropped and replaced by a
  notice telling the evaluator to return "insufficient evidence" *if the proof might have
  been in the omitted part*. The budget was measured in **tokens, not messages**, so a few
  enormous outputs evict faster than many small ones. The exact ratio may move; the
  principle (old evidence falls off the front) is what the rules below defend against.
- **AX5 — The condition is read twice, in two roles.** It is the kickoff directive on turn
  one *and* the acceptance test on every turn. Phrase it as a **state of the world**, never
  as a task list. "Do X then Y" reads correctly in neither role.
- **AX6 — A condition that is never satisfiable has no natural terminator.** `met`,
  `impossible` and an unrecoverable error all end a goal cleanly. But if the condition
  simply never becomes provable, the only backstops are the 8-consecutive-block cap *(docs)*
  and you. Write your own exit.

## 3. Procedure

### Step 1 — Gather

Collect everything the condition might be derived from, without asking the user to repeat
themselves:

- the current conversation (including material pasted across several earlier turns)
- files, PRDs, specs, READMEs or CHANGELOGs they point at — read them
- a Linear issue / PR / ticket if referenced — fetch it
- the repo's actual test, lint and build commands (read `Cargo.toml`, `package.json`,
  `Makefile`, the CI workflow) — you need the **real** command, not a plausible one
- **the current baseline for anything you intend to guard** (see Step 3)

If the user has been feeding material over multiple prompts, treat the **whole session** as
the source document.

### Step 2 — Split the material in two

This is the step people skip, and it is the one that matters most.

| Goes in the **briefing** (a normal message, sent first) | Goes in the **condition** (armed via `/goal`) |
|---|---|
| Motivation, background, why now | The end state |
| Design decisions, options rejected | The command that proves it |
| Architecture, file map, conventions | What must not change |
| Worked examples, edge cases, tone | The turn bound |
| Anything long | Nothing that isn't quotable |

Rich context re-read by a cheap model on a 30-second clock **every single turn** is a
liability (AX3). Send it once as prose; arm only the acceptance test.

This is a trade, not a free win: the briefing lands in the same transcript the evaluator
reads under AX4's budget, so a bloated briefing accelerates the eviction of your evidence.
Keep it as short as it can be while still being complete.

### Step 3 — Extract the four slots

| Slot | Question to answer | Source in the prose |
|---|---|---|
| **END STATE** | What one thing is true when this is done? | The deliverable noun |
| **PROOF** | Which literal command prints text proving it, and what does that text look like? | Repo config / CI, or ask |
| **GUARD** | Which baseline must still hold afterwards? | Implied constraints, regressions feared |
| **BOUND** | After how many turns should it give up and report? | Scope size |

#### GUARD — prove the negative *positively*

GUARD is the clause that stops a loop reaching "met" dishonestly — by deleting the failing
test, `#[ignore]`-ing it, loosening the assertion, wrapping a race in a `sleep`, or stubbing
a call site instead of porting it.

**Do not write it as an absence.** By AX1's corollary, "no test was deleted" is *inert*:
there is nothing for the evaluator to quote, so PROOF silently carries the verdict alone
and the guard is decoration. Convert every guard into a **quotable baseline**:

| Inert (never write this) | Quotable (write this) |
|---|---|
| no test was deleted or `#[ignore]`d | `rg -c '#\[ignore\]' src tests` prints **4**, the same as the pre-change run in the transcript, and the `cargo test` total is ≥ the starting total |
| no lint was silenced | `rg -c '#\[allow' src` prints the same count as the baseline run |
| no unrelated file was touched | `git diff --stat` in the transcript lists only files under `src/auth/` |
| no call site was stubbed | `rg -n 'todo!\(\)\|unimplemented!\(\)' src` output matches the baseline |

**Take the baseline first, and say so in the condition.** A guard that compares to "before"
needs a "before" that is *in the transcript*. Write it in: *"the pre-change output of X
appears in the transcript and the post-change output matches it."* If you did not capture a
baseline in Step 1, the guard cannot work — go get one.

### Step 4 — Assemble

Write it as a **state of the world**. Sanity test: prepend *"It is true that…"* — if the
result is not grammatical, you wrote an instruction and must rewrite it. (This test is
necessary, not sufficient — "It is true that the app is production ready" is perfectly
grammatical and completely unarmable. Run the Step 5 gate too.)

Fixed shape:

```
<END STATE>, proven by <COMMAND> run in this session after the last edit with its
output showing <LITERAL TEXT> present in the transcript; <QUOTABLE BASELINE GUARD>;
state `goal turn N/<N>` at the end of each turn; or stop after <N> turns and state
exactly what is blocking.
```

Rules that pay for themselves:

- **"in this session, after the last edit"** — defeats AX4 and stale evidence from turn 3.
- **Ask for the output, not the verdict** — and this applies to GUARD exactly as much as to
  PROOF. "…and paste the summary line" beats "…and confirm it passed."
- **Name literal expected text.** `0 failed`, `exit code 0`, `14 passed`, an empty
  `git status --porcelain`. Something the evaluator can quote character for character.
- **When proof needs repetition, compress it to one line.** Flakiness, races and
  intermittent failures cannot be disproven by a single run — but twenty full test outputs
  is exactly what blows the AX4 budget, evicting the early iterations as the late ones
  land, so the condition gets *harder* to prove the more evidence you generate. Pipe the
  repetition into one quotable number instead:
  `for i in $(seq 1 20); do cargo test 2>&1; done | grep -c 'test result: ok'` → `20`
- **Make the turn count quotable too.** The evaluator has no counter and must infer N from
  a transcript AX4 may have truncated at the front. Ask for `goal turn N/25` to be printed
  each turn and the bound becomes a number it can quote. The docs recommend exactly this
  kind of turn or time clause, and say the evaluator judges it from the conversation
  *(docs)*. The bound is **advisory**, and nothing in Claude Code enforces it. The only
  mechanical limit is the 8-consecutive-block cap. It counts only blocks with no tool call
  in between, and any tool call resets the streak to zero *(docs)*, so a bound well above 8
  is fine while real work is happening.
- **Three to six clauses.** More dilutes (AX3); fewer leaves a hole.
- **One condition per session.** A new `/goal` replaces the old one, with no stack *(docs)*.

### Step 5 — Gate before emitting

**Refuse to emit and ask the user instead if any of these hold:**

1. **No command proves THIS end state.** Not "no command exists in the repo" — `cargo fmt`
   existing does not make "the architecture is clean" provable. The test is whether the
   named command's *output* would change depending on whether the work is done. Ask:
   *"What command, run at the end, would convince you this is done?"*
2. **The end state is a state of mind.** Mechanical test: **write down the literal string
   the evaluator would quote.** If you cannot produce that string, it is a state of mind —
   whatever words were used. "properly", "cleanly", "well-architected", "production ready",
   "secure", "under control", "robust", "solid" all fail this. Do not rely on recognising
   the vocabulary; there is always another word. Run the test.
3. **The proof needs something the session cannot do** — a deploy, a human review, an
   external approval, a wall-clock wait. Say so; the evaluator will loop instead of waiting.
4. **Two unrelated end states.** Ask which one to arm — then **re-run this entire gate on
   the chosen half.** Splitting does not repair the input; more often than not the surviving
   half fails gate 1 or gate 2 on its own, and skipping the re-run is how a correctly
   refused request becomes a confidently emitted worthless one.

Never paper over a missing check with vague wording. A condition with no real proof is
strictly worse than no goal at all: it spins, blocks, and burns tokens.

**If there is nobody to ask** — an autonomous run, `-p` mode, a dispatched session — do not
silently emit anyway. Emit the best condition you can, and above it an explicit
`ASSUMPTION:` line naming the check you invented and what would invalidate it. A flagged
assumption is recoverable; a silent one is not.

## 4. Output contract

**First, check whether a `ProposeGoal` tool is in your available tools this session.** That
one fact decides the whole shape of your output. Check the actual tool list — do not assume
either way. It is absent in many sessions. `ProposeGoal` is not in Anthropic's public docs.
It was seen in some 2.1.252 sessions *(observed)*, so treat it as something that may come,
go or change shape.

### Path A — `ProposeGoal` is available (fewest keystrokes)

Emit the briefing for the user to send, then **call `ProposeGoal`** with the condition. Do
not print paste instructions and do not merely offer to propose — calling it *is* the
offer, and it costs the user one keypress instead of a copy, a `/goal`, and a paste.

The tool capped the condition at **500 code units** in 2.1.252 *(observed)*, so pass the compressed variant (below)
whenever the full condition is longer. Print the full condition too, so the user can see
what was trimmed and paste the long form instead if they prefer.

### Path B — `ProposeGoal` is absent (the default assumption)

Do **not** make the user paste twice. Write the briefing to a file yourself and let the
condition point at it — the condition is also the kickoff directive, so Claude reads the
file on turn one. The evaluator never needs to; it cannot read files, and it rules only on
your proof clauses. This keeps the condition short (AX3) while losing none of the context.

1. **If the work already has a Locus PRD, point at that.** A PRD from the Locus Algorithm
   (`{data}/memory/work/{slug}/PRD.md`) already holds the context and its criteria, and it is
   already on disk outside the repo. Reference its absolute path and write nothing new. Make
   sure the briefing material from Step 2 is in its `## Context` first; edit the PRD if it is
   not.
2. **Otherwise, name the path, get a yes, then write the briefing to `GOAL-BRIEF.md`** in the
   repo (or wherever the user prefers). Never create it as a side effect: a file appearing in
   someone's repo unasked is the one thing this skill must not do. A yes is not a paste, so
   the floor below still holds. If they decline, print the briefing instead and fold the
   context the condition depends on into the condition itself. Once written, say where it
   is and do not print it in full, because it is on disk now.
3. **Print the condition only**, opening with a reference to that file:
   `the work specified in ./GOAL-BRIEF.md is complete — <proof clauses>`
4. **The numbers** (below).
5. **Next action**, literally: *"Paste this after `/goal ` — that's the only step."*

One paste is the floor. `/goal` must be the first thing in the message. A skill or custom
slash command expands to a prompt, and a prompt cannot run a built-in command. Without
`ProposeGoal`, nothing else can arm a goal *(observed)*. Do not invent a way around this.

### The condition block, either path

A fenced block containing the condition **and nothing else**, so it can be selected and
pasted whole. Do **not** prefix it with `/goal` inside the block; say that outside.

### The numbers, either path

```
481 / 4,000   END STATE OK  PROOF OK  GUARD OK (quotable)  BOUND OK
```

Count **UTF-16 code units**. The docs say "4,000 characters"; in 2.1.252 the check counted
UTF-16 code units *(observed)*, which is the stricter reading, so counting that way is safe
either way. `len()` in Python over a BMP string is fine, but em-dashes and box characters
are 1 while emoji are 2.

### The compressed variant

**Whenever the condition exceeds 500 code units, also produce a compressed <=500 variant.**
On Path A it is what you pass to `ProposeGoal`; on Path B print it under a *ProposeGoal
variant* heading so the user has it if they move to a session that has the tool. Shorten
GUARD first, then the end-state prose; never drop PROOF or BOUND.

## 5. Worked example

**Input (prose, as the user would type it):**

> so the auth module is a mess, we've got render_v1 calls scattered everywhere and I want
> them all gone. There's a new API. It needs to not break the build obviously and I don't
> want you just commenting stuff out to make it compile. Take as long as it needs but
> don't go forever.

**Step 1 baseline captured:** `rg -c 'todo!\(\)|unimplemented!\(\)' src` → `7`.

**`ProposeGoal` checked:** absent — so Path B. Briefing written to `./GOAL-BRIEF.md`;
only the condition is printed below.

**Extraction:**

| Slot | Value |
|---|---|
| END STATE | No `render_v1` call sites remain outside its definition |
| PROOF | `rg "render_v1" --type rust` output in transcript; `cargo build` exits 0 |
| GUARD | `rg -c 'todo!()\|unimplemented!()' src` still prints 7 (not stubbed) |
| BOUND | 30 turns, printed each turn |

**Emitted condition:**

```
every call site of the old render_v1 API is gone — the output of `rg "render_v1"
--type rust`, run in this session after the last edit, appears in the transcript
showing only the definition and its deprecation note — and `cargo build` has been
run since that edit with exit code 0 in the transcript; `rg -c 'todo!()|unimplemented!()'
src` still prints 7, matching the baseline run earlier in this transcript, so no call
site was stubbed rather than ported; state `goal turn N/30` at the end of each turn;
or stop after 30 turns and list exactly which call sites remain and why.
```

```
577 / 4,000   END STATE OK  PROOF OK  GUARD OK (quotable)  BOUND OK
```

Note the guard is a **number that gets printed**, not a promise about what did not happen.

At 577 code units this exceeds 500, so the contract in section 4 requires a compressed
variant:

**ProposeGoal variant** — 400 / 500:

```
every call site of the old render_v1 API is gone - `rg "render_v1" --type rust`, run in
this session after the last edit, shows only the definition and its deprecation note in
the transcript - and `cargo build` exited 0 since that edit; `rg -c 'todo!()|unimplemented!()'
src` still prints 7, matching the baseline above; state `goal turn N/30` each turn; or
stop after 30 turns and list what remains.
```

## 6. Diagnosing a goal that went wrong

| Symptom | Mechanism | Fix in the condition |
|---|---|---|
| Loops, then a warning, goal still set | 8 consecutive blocks with no tool call between them (`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`); any tool call resets the streak | PROOF slot is missing or unquotable. Add the literal expected output. |
| Declared met, work not done | Evaluator certified a transcript claim (AX2) | Name the command. Highest-value single edit there is. |
| Met despite the guard | The guard was an absence, so it was inert (AX1 corollary) | Rewrite it as a quotable baseline. |
| Stops recognising old evidence | 50% transcript budget, in tokens (AX4) | Add "in this session, after the last edit"; compress bulky proof to one line; re-prove late. |
| Gets harder to prove the more runs you do | Repetition proof evicting itself under AX4 | Pipe the loop through `grep -c` and quote the count. |
| Nothing evaluates for a long stretch | A subagent or background shell is still running; evaluation defers | Expected. Check-ins at 30 min, 1 h, then every 2 h (`CLAUDE_CODE_GOAL_CHECKIN_MINUTES` sets the first interval; `0` turns check-ins **and automatic retries** off). **Capped at 3 idle check-ins per goal**; your next message allows three more. |
| `/goal` refuses to run | Untrusted workspace, or `disableAllHooks` / `allowManagedHooksOnly` | Accept the trust dialog or lift the hook restriction. |
| Cleared "after an unrecoverable error" | Auth failure, a disk too full to renew the login, exhausted credits, a context overflow auto-compaction couldn't clear, unavailable model | Fix the cause and re-arm. An auth failure leaves the goal armed when the host owns credentials (desktop app, cloud session). |
| `Goal still active` notice, then a retry | A transient failure (overloaded server, dropped connection); retried automatically, and after three retries the goal pauses (v2.1.269+, interactive) | Usually nothing. Send a message to retry now. |
| `Goal paused` | A failure a retry would only repeat: API rate limit, a claude.ai usage limit, a hook that ended the turn (v2.1.269+, interactive) | Send a message to continue. If the session waits for a usage-limit reset, it resumes the goal then. |

## 7. Reach for something else when…

| You want | Use |
|---|---|
| Work until a verifiable end state holds | `/goal` |
| Re-run something on a clock | `/loop` |
| The same check on every session | a Stop hook in settings |
| Deterministic pass/fail, not a model's read | a **command**-type Stop hook — it runs your script |
| Turns without approval prompts | auto mode **plus** `/goal` — orthogonal; `/goal` does not change permission mode |

## 8. Constants

Checked against Anthropic's public docs on 2026-12-07. **docs** means a page states it, with
a link. **observed** means it was seen in Claude Code 2.1.252, is not documented, and may
change in any release. Rely on an observed value only as far as you would rely on
undocumented behaviour.

| Thing | Value | Source |
|---|---|---|
| Condition length, typed `/goal` | 4,000 (docs: "characters"; counted as UTF-16 code units in 2.1.252) | docs: [goal](https://code.claude.com/docs/en/goal#write-an-effective-condition) |
| Condition length, `ProposeGoal` | 500 code units | observed; the tool itself is undocumented |
| Evaluator model | the configured small fast model; `ANTHROPIC_DEFAULT_HAIKU_MODEL` overrides it | docs: [goal](https://code.claude.com/docs/en/goal#evaluation-model-and-cost) |
| Evaluator transcript budget | 50% of its context window (~100k tokens on the default) | observed |
| Evaluator timeout | 30 s (a prompt hook's default) | docs: [hooks](https://code.claude.com/docs/en/hooks#prompt-hook-configuration) |
| Evaluator tools | none | docs: [goal](https://code.claude.com/docs/en/goal#evaluation-model-and-cost) |
| Evaluator thinking | disabled | observed |
| Verdicts | `ok`, `reason`, optional `impossible` | docs: [hooks](https://code.claude.com/docs/en/hooks#response-schema) |
| Consecutive blocks before bail-out | 8, reset by any tool call; `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`, `0` removes the cap | docs: [hooks](https://code.claude.com/docs/en/hooks#stop-input), [env-vars](https://code.claude.com/docs/en/env-vars) |
| Background check-ins | 30 min, 1 h, then every 2 h; `CLAUDE_CODE_GOAL_CHECKIN_MINUTES` sets the first, `0` turns check-ins and automatic retries off | docs: [goal](https://code.claude.com/docs/en/goal#background-work-defers-evaluation) |
| Idle check-ins per goal | 3 between your prompts | docs: [goal](https://code.claude.com/docs/en/goal#background-work-defers-evaluation) |
| Automatic retries | 3, then the goal pauses (v2.1.269+, interactive) | docs: [goal](https://code.claude.com/docs/en/goal#other-errors-retry-or-pause-the-goal) |
| Active goals per session | 1; a new one replaces it | docs: [goal](https://code.claude.com/docs/en/goal#set-a-goal) |
| Clear aliases | `clear stop off reset none cancel` | docs: [goal](https://code.claude.com/docs/en/goal#clear-a-goal) |
| Availability | not in an untrusted workspace, nor with `disableAllHooks` / `allowManagedHooksOnly` | docs: [goal](https://code.claude.com/docs/en/goal#requirements) |

Goals survive `--continue` / `--resume` and the session picker, and the turn count and
timer reset *(docs)*. The token-spend baseline reset as well in 2.1.252 *(observed)*.
`/clear` removes the goal *(docs)*.

**Re-check after a Claude Code upgrade.** Re-read the [`/goal` page](https://code.claude.com/docs/en/goal)
and the [prompt-based hooks reference](https://code.claude.com/docs/en/hooks#prompt-based-hooks),
and update this table against them. An *observed* row cannot be re-checked from the docs:
until a page states it, it keeps its *observed* label, and the skill must still work if it
turns out to be wrong. That holds because every observed value errs on the strict side:
if one is wrong, a rule here is stricter than it needs to be, not looser.

---

**If you remember nothing else:** write the condition for a reader who can only quote your
transcript back at you — then make sure the thing worth quoting gets printed. That includes
the things you are promising *did not* happen.
