# The method

Seven steps. Each ends in something written to the evidence directory, so a run interrupted at
step 4 can be finished by someone else from what is on disk.

```mermaid
flowchart LR
  A[1 Target] --> B[2 Requirements] --> C[3 Plan flows] --> D[4 Drive] --> E[5 Trace] --> F[6 Decide] --> G[7 Publish]
  G -. fixes pushed .-> H[rerun.py plan] --> D
```

## 1. Fix the target

| Given | Resolve to |
|---|---|
| `PR #59` / a PR URL | `gh pr view 59 --json number,url,title,headRefName,headRefOid,baseRefName,body` — the head sha is what you test |
| a ticket key | the ticket's attached PR or branch (Linear's attachments, or `gh pr list --search KEY`) |
| a branch | `git rev-parse <branch>`, base from the repo's default branch |
| "my changes" | the working tree: `target: worktree`, head is `HEAD`, and say in `plan.ran` that uncommitted changes were included |

Write `run.target`, `repo`, `branch`, `head_sha`, `base_sha`, `pr` and `tickets` first. The
evidence directory is `~/.locus/data/evidence/<owner>-<repo>/<KEY or pr-N or branch>/` — one per
change, shared by every run of it.

## 2. Gather the requirements, in three layers

**(b) The ticket comes first, because it names the rest.** Read it through `linear-mcp` in the
workspace the repo or the dispatch names — never guess the workspace; ask if two are plausible.
Read the description, the acceptance criteria, "done when", the comments (`list_comments`: the
decisions are usually there), and linked or parent issues. Number every ticket line `T1…` and
every outcome `O1…` unless the ticket numbers them itself.

**(a) The originals are whatever the ticket or the repo points to:** a spec, an architecture
pack, functional requirements, user stories and their ACs, a decision record, a Figma frame. Use
the source's own ids (`FR-C02`, `AC-1.7.1`, `W05`). Record `priority` only where the source
states one. Where the source says what was true before, put it in `before`.

**(c) The work** is the matrix's `work` column: what the change does, in plain words, one row per
behaviour. Add a `work`-layer requirement only for something the change does that neither the
ticket nor an original asks for.

Then write the **trace notes** — this is the section a reviewer reads first:

| Kind | When |
|---|---|
| `mistranslated` | the ticket says something the original does not, or the opposite |
| `dropped` | an original requirement the change should carry, which the ticket never mentions |
| `ticket_only` | the ticket asks for something no original does (often from a design or a decision) |
| `decided_otherwise` | the original was overruled by a recorded decision, and that is fine |
| `beyond_ticket` | the change does something the ticket did not ask for |
| `consistent` | they agree — say so once, briefly, so the reader knows you checked |

## 3. Plan the flows

One flow per user-visible journey or API contract. **Every behaviour the change adds or alters
gets driven, and so does each way it can fail**: the refusals (403, 409, 422, 429), the empty
state, the at-limit and over-limit values, the second tab, the stale read, the role that must
not see it. Give each flow:

- an id (`f3-update`), a short `label` (`F3`), the `actor` it signs in as, and its `mode`
- **`touches`**: the path globs it exercises. This is what makes a re-run surgical. A flow with
  no `touches` is re-run on every change, and `rerun.py` says so.

Write the plan into `plan.ran` before you drive, and `plan.not_run` as you go. **Not run is the
most honest list on the page; never leave it empty because nothing occurred to you.**

## 4. Drive, by mode

Bring the stack up the way the repo's CLAUDE.md says. Sign in as the seeded users through the
real sign-in where you can (`auth: real_signin`). If a rule stops you typing a credential,
**stop and ask** — do not switch to a bypass on your own. If the human gives you a bypass or a
token, use it and record `bypass` or `token_injected` with an `auth_note`.

| Mode | Drive with | Capture per step |
|---|---|---|
| `ui` | `capture.mjs`: one recorded context per flow, `f.step(caption, {observed})` after each action | a full-page screenshot, the flow's video, every non-GET call and every 4xx/5xx since the last step |
| `api` | `f.http(method, url, {body, headers})` | request and response, status, duration; then `f.record('db', …)` for the rows it wrote and `f.record('log', …)` for the queue, outbox or log lines |
| `cli` | run the command; `f.record('cli', caption, {command, exit_code, stdout, stderr})` | the input data as a `file` or `db` item before, the output after |
| `data` | the job, against a local copy | input rows → command → output rows and the job's log, each a `db` / `cli` / `log` item |

`observed` is what the step showed — the status, the toast, the number — in a sentence. It is
what the reader sees under the thumbnail, so write it as you go, not from memory afterwards.

**Stubs.** Where something cannot run locally (a partner API, a payment provider), stub the
smallest thing, in one flow, and declare it: an `env.stubs` entry (`S1`, what, why, flows), and
`stub: 'S1'` on every step it touched. Drive the same case **unstubbed** too where you can, so
the reader sees both.

**Workarounds.** If you had to do something to get the app running that a clean checkout would
not need (an undeclared dependency, a missing migration), that is a finding, and the workaround
goes in `plan.workarounds` with the evidence of the failure it worked around.

Then `python3 render.py assemble $EV`.

## 5. Trace

Write one **matrix row** per behaviour: `original[]` ↔ `ticket[]` ↔ `work` ↔ `evidence[]` ↔
`status`, and a `note` wherever the status needs a reason.

| Status | Means |
|---|---|
| `met` | does what both layers ask, and the evidence shows it |
| `partial` | does some of it; the note says which part is missing |
| `not_met` | does not do it, or fails when driven |
| `diverges` | does something other than asked. Possibly rightly: the note says which layer it follows |
| `outside` | the change does it and the ticket does not ask for it |
| `not_run` | could not be exercised in this run; `plan.not_run` says why |

Every original and ticket requirement reaches a row, or a trace note says why it does not
(`dropped`, `decided_otherwise`). The linter enforces this.

Write the **acceptance criteria** as given / when / then, each with its result and evidence, and
**what success looks like**: three to six lines that would make the change done, each with what
this run could show.

## 6. Decide

**Findings** use review-craft's four severities — blocker, should, nit, question — and the Google
question still applies: name the action the author takes, or leave it out. Each cites evidence
ids and matrix rows.

| Decision | When |
|---|---|
| `ready` | no blocker, no row not met or diverging |
| `ready_with_fixes` | no open blocker; should-fix findings remain |
| `request_changes` | a blocker, or a requirement the change exists for is not met |
| `blocked` | it cannot work as it stands: it does not build, or a dependency is missing |
| `cannot_verify` | the run could not reach the behaviour; say what would let it |

The **headline** is the answer in one sentence. The page opens with it.

## 7. Publish

```bash
python3 evidence_lint.py $EV/evidence.json      # 0 errors, or fix and re-run
python3 render.py page $EV                      # → $EV/site/ and site/publish.json
```

Publish `site/` with the artifacts server's `publish_files`, using the files and title in
`publish.json`. It starts private. Record the URL in `run.artifact_url`, and send it with the
headline and the open findings. **Republish later runs to the same artifact.**

## Re-running after fixes

```bash
python3 rerun.py plan $EV --repo-dir <repo>     # what run N+1 repeats, and why
```

The plan repeats every row that is open (partial, not met, diverges, not run), every row an open
finding cites, and every flow whose `touches` match a file changed since the last run — with
every row that flow produced evidence for. Everything else is carried, marked `carried`, and
not driven again. Read the plan before you accept it: a change to shared code may deserve a
wider run than the globs say, and widening it is your call.

Re-read the ticket too. A requirement added since run 1 gets a new row, and that row is re-run.

Drive the planned flows with `run: N` (the harness continues evidence ids from
`.next-evidence-id` and prefixes the files `rN-`), `render.py assemble $EV`, then fill
`runs/N/rerun.json`: the `run` block at the new head, each re-run matrix row with its new status
and evidence, **every** finding (mark fixed ones `status: fixed` rather than deleting them),
success, plan and verdict. Then:

```bash
python3 rerun.py merge $EV && python3 evidence_lint.py $EV/evidence.json && python3 render.py page $EV
```

Old evidence is never deleted. A review that cited `E-14` in run 1 still opens `E-14`, folded
under "Run 1" in its flow.
