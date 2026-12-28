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
| `PR #12` / a PR URL | `gh pr view 12 --json number,url,title,headRefName,headRefOid,baseRefName,body` — the head sha is what you test |
| a ticket key | the ticket's attached PR or branch (Linear's attachments, or `gh pr list --search KEY`) |
| a branch | `git rev-parse <branch>`, base from the repo's default branch |
| "my changes" | the working tree: `target: worktree`, head is `HEAD`, and say in `plan.ran` that uncommitted changes were included |

Write `run.target`, `repo`, `branch`, `head_sha`, `base_sha`, `pr` and `tickets` first. The
evidence directory is `~/.locus/data/evidence/<owner>-<repo>/<KEY or pr-N or branch>/` — one per
change, shared by every run of it. **Never one per head:** a new head is the next run in the same
directory (`rerun.py plan`). A new directory restarts at run 1, and Review Desk refuses it.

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

**Sign in once, in memory.** Drive a sign-in flow, take `await f.storageState()`, and hand it to
every later flow as `storageState`. It holds the session cookies, so it never goes to a file.
The harness does not capture sign-in traffic at all (login, OAuth, callback, token and session
paths, any body with a password, any host in `excludeHosts`), and redacts what it does capture.
A sign-in seen on another host (an identity provider) excludes that whole host for the rest of
the run, since its console logs and pings can carry anything; add the host to `excludeHosts`
up front when its sign-in paths are unusual. Dev-tool traffic (Next's dev overlay, HMR, Vite,
Laravel Boost) is skipped as noise. Both counts land in `runs/N/capture.json`, and the page
says what was left out.

**Local hosts.** Pass what the stack needs through `contextOptions` (`ignoreHTTPSErrors: true`
for a local `.test` certificate) and `launchOptions` (`channel: 'chrome'` or an
`executablePath` when Playwright's own browser is not installed).

| Mode | Drive with | Capture per step |
|---|---|---|
| `ui` | `capture.mjs`: one recorded context per flow, `f.step(caption, {observed, waitFor})` after each action, `f.closeup(caption, target)` for the part that matters | a screenshot, close-ups where asked, the flow's video, every non-GET call and every 4xx/5xx since the last step |
| `api` | `f.http(method, url, {body, headers})` | request and response, status, duration; then `f.record('db', …)` for the rows it wrote and `f.record('log', …)` for the queue, outbox or log lines |
| `cli` | run the command; `f.record('cli', caption, {command, exit_code, stdout, stderr})` | the input data as a `file` or `db` item before, the output after |
| `data` | the job, against a local copy | input rows → command → output rows and the job's log, each a `db` / `cli` / `log` item |

`observed` is what the step showed — the status, the toast, the number — in a sentence. It is
what the reader sees under the thumbnail, so write it as you go, not from memory afterwards.

**Wait for what you describe.** A menu, a toast or a search result arrives after the click.
Pass `waitFor` (a selector, a locator, or a function) naming the thing `observed` describes.
When `observed` is read from the page, pass it as a function,
`observed: (page) => page.locator('h1').innerText()`: it is called after `waitFor` holds. A
string you compute yourself before the call is read *before* the wait, and races the UI. Then
check `observed` against the screenshot, not the other way round: the screenshot is what the
reader trusts.

**Close-ups.** A full screen at thumbnail size hides a row's badge or a menu's items. Take
`f.closeup('The row menu', '[role=menu]')` beside the step's screenshot wherever the proof is
one element. A finding that cites a close-up is read in one glance.

**What a screenshot covers.** Each screenshot records `shot`: `full_page`, `viewport` or
`element`. When an app scrolls inside a container rather than the page (most app shells), a
full-page capture stops at the window and the harness records `viewport`. Pass
`expand: '<the container>'` to grow it to its content for that shot.

**One flow, one viewport.** A phone-width flow sets its own `viewport` on `run.flow(...)`; there
is no need for a second `openRun`.

**Stubs.** Where something cannot run locally (a partner API, a payment provider), stub the
smallest thing, in one flow, and declare it: an `env.stubs` entry (`S1`, what, why, flows), and
`stub: 'S1'` on every step it touched. Drive the same case **unstubbed** too where you can, so
the reader sees both.

**Fixtures the change ships.** A screen built ahead of its API often reads fixtures. That is not
something the run did, but it is just as unreal: declare it as a stub with `origin: "change"`,
and mark every item that shows fixture data with it. The page then says *Fixture data* on each
one. **Fixture data proves the screen, never the data.** A row about what the screen does with
whatever it is given (a menu item that appears only while unsigned) can be `met` on fixtures, and
its note says so. A row about the data itself (the coordinator's real packages) is `not_met`,
with `blocked_by` naming the work that brings the real data. The linter fails a `met` row whose
every item is stubbed and which has no note.

**Workarounds.** If you had to do something to get the app running that a clean checkout would
not need (an undeclared dependency, a missing migration), that is a finding, and the workaround
goes in `plan.workarounds` with the evidence of the failure it worked around.

**Services the change runs against.** List each one (another app, a local Bakery, a queue) in
`run.env.dependencies` with the ref it ran at. When the run had to bring one forward before the
change would work (the change calls an endpoint the local copy did not have yet), set
`brought_forward: true` and say what it needed. That is the environment catching up, not a
fault in the change, and the reader should see it without reading the workarounds.

**An item that shows two stubs** (a seeded record on a fixture screen) names both:
`stub: ['S1', 'S2']`.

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
| `ready` | no blocker, no row not met or diverging — `blocked_by` rows included |
| `ready_with_fixes` | no open blocker; every row not met either has an open finding the author can act on, or is `blocked_by` work outside this change |
| `request_changes` | a blocker, or a requirement this change owns is not met with no finding to fix it |
| `blocked` | it cannot work as it stands: it does not build, or a dependency is missing |
| `cannot_verify` | the run could not reach the behaviour; say what would let it |

**Rows waiting on other work.** When a requirement cannot be met until another ticket lands (the
API a screen reads), the row is `not_met` (or `partial`, or `not_run`) with
`blocked_by: "BAK-15 (R2)"`. It still counts as not met, so the verdict cannot be `ready`. But
it is not the author's to fix here, so on its own it does not make the verdict
`request_changes`. Name those rows in `verdict.missing`, so the reader sees what the change
cannot show yet. The linter enforces the line: `ready_with_fixes` with a row not met, that has
no `blocked_by` and no open finding, fails.

The **headline** is the answer in one sentence. The page opens with it.

## 7. Publish

```bash
python3 evidence_lint.py $EV/evidence.json      # 0 errors, or fix and re-run
python3 render.py page $EV                      # → $EV/site/ and site/publish.json
```

Publish `site/` with the artifacts server's `publish_files`, using the files and title in
`publish.json`. It starts private. Record the URL in `run.artifact_url`, and send it with the
headline and the open findings. When `publish.json` names an `artifact_url`, republish there
with its `mode` (`replace`), so files an earlier version had and this one does not are removed.

### When the readers can't open the page

The artifact is private, and some repositories belong to people who work somewhere else. How
their evidence is shared is the user's decision, kept on this machine and never in this skill:

```bash
ls ~/.locus/data/evidence/_share/<owner>-<repo>.md ~/.locus/data/evidence/_share/<owner>.md
```

Names are in lower case, and the first one that exists applies. **Follow that guide for where the
evidence goes, what the review links, and what must wait for the user's approval.** With no guide,
nothing changes: the page stays private. Never write a guide, or use another owner's, without
being asked. If a tool the guide needs is missing, say so and leave the link out: don't install
anything, and don't retry.

**One page per evidence directory, one evidence directory per change.** Evidence ids are only
stable inside one directory, so:

- **A new head on the same change is a re-run**, never a fresh run 1: `rerun.py plan` against
  the same directory, ids continuing. Republish it to the same artifact. A review that cited
  `E-14` still opens the same `E-14`.
- **A fresh run 1 in a new directory is a new page.** Never republish it over an older page:
  its `E-1` is a different item from the old page's `E-1`, and every id cited from the old page
  would open the wrong thing. `publish.json` carries `artifact_url` only from the document
  itself, so republish exactly when it names one.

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

**Sign-in flows are infrastructure.** A plan lists flows by the rows they prove, and a sign-in
flow proves none, so it is never in the plan. Drive it whenever the planned flows need its
state: that is not a widening, and `runs[].rerun.flows` may name it. Sign in once per browser
session; when a crash or a new `openRun` pass ends that session, sign in again with
`retry: true` on the sign-in flow. That is the only reason to sign in twice.

**A stub that differs by run** (a seeded record with a new id each time) keeps one entry; add
`run_notes: [{run: N, note}]` for what it was this run. The page shows the latest, and
`rerun.py plan` reminds you.

**Number runs by the directory, not the brief.** `rerun.py plan` prints the number (`THIS IS
RUN 2 …`) and `merge` refuses any other. A brief should say "the next run", never a number.

**A flow that fails** gets `await f.fail('why')` before `finish()`: a note, and a screenshot of
where it stopped. When the page has crashed there is no screenshot, and the note says so. A
crashed page needs a new context, which under `real_signin` means signing in again. Drive it again in the same run with `retry: true`; the attempt's files are
numbered and both attempts stay in the evidence, the retry's video becoming the flow's.

Drive the planned flows with `run: N` (the harness continues evidence ids from
`.next-evidence-id` and prefixes the files `rN-`), `render.py assemble $EV`, then fill
`runs/N/rerun.json`: the `run` block at the new head, each re-run matrix row with its new status
and evidence, **every** finding (mark fixed ones `status: fixed` rather than deleting them),
success, plan and verdict, and **every acceptance criterion whose proof this run re-drove**, citing
this run's evidence. `merge` replaces those whole and keeps the rest, so a criterion left out goes
on citing the run that last proved it, which a reader takes to be the newest proof. Then:

```bash
python3 rerun.py merge $EV && python3 evidence_lint.py $EV/evidence.json && python3 render.py page $EV
```

Old evidence is never deleted. A review that cited `E-14` in run 1 still opens `E-14`, folded
under "Run 1" in its flow.
