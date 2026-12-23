---
id: measure
name: Measure
description: What a shipped change costs, in tokens, waiting and rework. Collects counts and ids from Claude Code transcripts, GitHub, Review Desk and the Floor into its own store before transcripts expire, then reports by week, by pull request, or for a hub and its area sessions before and after a change. USE WHEN the user asks what a PR, a week or a multi-agent run cost, whether more agents are helping, how long PRs wait, how many review rounds they need, whether the Floor is saving work, or says "measure", "cost per PR", "token report", "collect the transcripts".
triggers:
  - cost per pr
  - what did this pr cost
  - token report
  - weekly report on agents
  - are more agents helping
  - is the floor worth it
  - collect transcripts
  - are agents posting
---

# Measure

One script, `measure.py`, beside this file. It needs Python 3.9, and `gh` signed in for pull request times.

| To answer | Run |
|---|---|
| Save what exists now | `python3 measure.py collect` |
| How is each week going? | `python3 measure.py report --weeks 8 [--repo OWNER/NAME]` |
| What did this change cost? | `python3 measure.py pr OWNER/REPO#N` |
| Did a coordinated run get cheaper? | `python3 measure.py run show NAME` |
| What does the Floor cost? | `python3 measure.py floor --days 7` |
| Is it said on the Floor, or privately? | `python3 measure.py posting --since 7d` |
| Did the reminders to post change that? | `python3 measure.py posting --split live` |
| What was said privately? | `python3 measure.py private --since 30m` |

**Run `collect` first, every time.** Claude Code deletes old transcripts, and what was not collected is
gone. It is safe to repeat and skips files that have not changed. It exits 1 and names the source when
one fails; the others are still saved.

## Compare a run before and after

```
python3 measure.py run set checkout --hub 1a2b3c4d --area api=5e6f7a8b --area web=9c0d1e2f \
    --split 2026-01-31T09:00:00+11:00
python3 measure.py run show checkout
```

Session ids can be shortened if they stay unique. Without `--split`, the split is when the first of these
sessions joined the Floor. Find the hub by who sent the messages, not by title: `direct` in the store
has the sender and receiver of each one.

## Reading the numbers honestly

- **Quote the coverage with the cost.** "hidden" means too many PRs have no session, or their transcripts
  had expired. Never fill it in by hand.
- **Output per PR divides all output by merged PRs**, including work that shipped nothing. It is the price
  of the week, not of one change.
- **`pr` shows whole sessions.** If a session has other PRs, say so. Do not split its tokens by guesswork.
- **Compare within one repository.** PR size and kind differ too much between them. With `--repo`, only
  sessions started in that project count, so a coordinator working from another project is left out.
- **Hours are five-minute slots with a message in them.** Long silent commands are undercounted.
- **It shows what moved together, not why.** Check a surprising number against its PRs before repeating it.
- **`posting` counts sessions with 20 or more tool calls** (`--calls` changes it). A subagent's calls count for
  the session that started it. More posts are not proof of more use: read them with `floor`.
- **`--split live` compares equal periods** before and after the day the reminders first ran on this machine.
  Locus records that day by itself. Other things changed too, so name them.
- **The Floor's cost is an upper limit, and its savings are not logged anywhere.** Say both.

## What it keeps

`~/.locus/data/measure/measure.db`, readable only by the user: ids, times, token counts, model and branch
names, project folder names, and the labels given to `run set`. Never message text, session titles or PR
titles. It writes to nothing else.

`private` prints message text from the transcripts. The store keeps none of it, but the transcript of the
session that runs the command does. It is for the Floor moderator, or for the user. Do not copy its output to
the Floor, which every project reads, or into a repository, a pull request or a ticket.

**Reading it costs tokens:** very roughly 300 for each message, and a busy day has hundreds. Keep the period
short, or read a long one in parts with `--since` and `--until`. The first line gives the size.
