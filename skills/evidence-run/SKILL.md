---
id: evidence-run
name: Evidence Run
description: Agentic QA — drive a PR, a branch or your own uncommitted work end to end (UI through a headless browser, API as request and response with the rows and queue entries it wrote, CLI and data jobs as input, command and output), trace every requirement from its original source through the ticket to the work, and publish one evidence page rendered from a versioned JSON contract, with a verdict. Re-runs after fixes are surgical — only the open, failed or touched rows run again — and the page shows run 1 → run 2. USE WHEN the user says "evidence run", "evidence pass", "run an evidence pass on PR #12", "do the QA run for BAK-12", "QA run", "agentic UAT", "UAT this", "prove it works", "re-run the evidence", "requirements traceability", or a review needs to show the change working against its requirements.
triggers:
  - evidence run
  - evidence pass
  - qa run
  - qa pass
  - agentic uat
  - uat run
  - uat this
  - evidence page
  - evidence report
  - prove it works
  - re-run the evidence
  - rerun the evidence
  - requirements traceability
  - traceability matrix
---

# Evidence run

**The agent drives the QA step, records all of it, and gives a verdict against the requirements.**

You are handed a change — a PR, a branch, or work in this workspace that has no PR yet — and its
requirements. You exercise every behaviour it adds or changes, the failure and edge states
included. You trace every requirement through three layers: the original sources, the ticket,
and the work. Then you publish **one page, rendered from one data file**, so that every run of
every change looks the same and Review Desk, a review and a person can all read it.

| Say | Gets |
|---|---|
| "run an evidence pass on PR #12" | a full run against the PR's head and its linked tickets |
| "do the QA run for BAK-12" | the ticket's branch or PR, found from the ticket |
| "evidence run on this branch" / "on my changes" | the branch, or the working tree, with no PR |
| "re-run the evidence" | a **surgical** run: only what is open or what the new commits touched |

## Hard rules

1. **Never push, comment, approve, merge or move a ticket.** The run is read-only towards GitHub
   and Linear. The page is published private; sharing it is the human's call. Where they have
   made that call for a repository or its owner, it is written in a sharing guide: `method.md`,
   "When the readers can't open the page".
2. **Seed and fixture data stay local.** Nothing the run creates is committed.
3. **Drive from a scratch directory outside the repository.** The harness, its `node_modules` and
   its output never land in the tree under test.
4. **If a permission rule blocks a step** — typing a credential, writing another session's
   database, reaching a production host — **stop and ask the human. Never work around it.** A
   run that found a way round a rule has evidence of nothing.
5. **No secret reaches disk.** The harness does not capture sign-in traffic at all, and redacts
   credential headers, secret-named fields, URL secrets and OAuth codes in everything else.
   `render.py` redacts again, and `evidence_lint.py` **fails** on any bearer token, JWT, API key,
   secret-named field, or password in a form or JSON body kept as text that slipped through. A
   secret is never forced past the linter. Signed-in state passes between flows in memory, never
   through a file.
6. **Say how sign-in was done.** `run.env.auth` is `real_signin`, `bypass`, `token_injected` or
   `none`, and the page prints it in the header. Nothing that was stubbed is shown as real:
   each stubbed item carries `stubbed: true` and names its entry in `run.env.stubs`. Fixtures
   the change itself ships are a stub with `origin: "change"`; **fixture data never proves the
   data**.
7. **A claim without evidence is not met.** The linter fails a `met` row that cites nothing.
8. **Never force your way to a tool.** Nothing is installed globally or into the repository, and
   nothing is installed without asking. When something the run needs is missing or refused,
   record it and carry on with what still works (next section). A missing tool is a gap in the
   evidence, not an error to retry.

## What a run needs, and when it is not there

Claude drives the change; the project needs no test framework of its own. What Claude needs
depends on the mode:

| Mode | Needs | When it is missing or refused |
|---|---|---|
| any | `python3` (standard library only) to assemble, lint and render | No page. Write what you exercised into the review's **Not verified** instead and stop the run there |
| UI | a browser to drive: Playwright in the scratch directory, or a browser tool this session already has (the Chrome extension, the built-in browser) | Run the API, CLI and data flows. Every UI row goes to `plan.not_run` with the reason, and stays `not_run`, never `met` |
| UI, recordings | Playwright's video encoder | `openRun({ video: false })`: screenshots only, and `plan.not_run` says there are no recordings |
| API | `curl`, `fetch`, or the harness's `mode: "api"` (no browser) | Nearly always there |
| CLI, data | the project's own commands and a database client | Rows that need them go to `plan.not_run` |
| sign-in | a fixture account the human has allowed (rule 4) | UI rows behind sign-in go to `plan.not_run`. Never type a real person's credentials |

**The app's own dependencies are not a tool.** Installing what the project under review declares
in its own lockfile, into its own workspace, the way its README or session setup says (`npm ci`,
`composer install`, `bundle install`), is setting the app up, and needs no asking. Record it
under `plan.workarounds` when the environment should have done it. Rule 8 is about what the
*run* brings: a browser, a recorder, anything outside the project's lockfile. Never borrow
another workspace's installed packages.

**Check before you install, and ask once.** Look first: is Playwright already in the scratch
directory, and is a browser in its cache? If not, ask the human once whether to install it into
the scratch directory (`npm i playwright && npx playwright install chromium`, about 150 MB). A
browser tool this session already has is a fair substitute for screenshots, though not for the
harness's recorded requests; say which driver you used in `run.env.driver`.

**One attempt, then record it.** When an install is declined, fails (offline, a proxy, a
permission prompt refused) or a browser will not start, the harness throws `NoDriver` with the
reason. Do not retry, do not look for another way to install, do not change the user's machine.
Put the affected rows under `plan.not_run` with that reason and carry on; the verdict can never
be `ready` with a requirement nobody exercised. The run, the review and Review Desk all show the
gap under **Not verified**, so whoever has the tool can re-run it: `rerun.py plan` picks up every
`not_run` row.

## What is here

| File | What it is | Read it when |
|---|---|---|
| `method.md` | The run itself: find the requirements, plan the flows, drive them by mode, trace, decide, publish, re-run | Before you start, every time |
| `contract.md` | `evidence-run/v1`, field by field, with the ids and the evidence directory | When you write `evidence.json` |
| `schema/evidence-run.v1.schema.json` | The JSON Schema: the contract for every other reader | When a tool other than these reads the file |
| `harness/capture.mjs` | Playwright helper: one recorded context per flow, a screenshot per step, the step's HTTP calls attached, API calls, DB/log/CLI records | Copy it to your scratch directory |
| `render.py` | `assemble` folds captured fragments into the document; `page` lints, redacts, thumbnails and renders the site | After driving, and after every edit |
| `evidence_lint.py` | References, files, traceability, verdict consistency, history, secrets | Before `page`, and before you say it's done |
| `rerun.py` | `plan` picks what run N+1 repeats; `merge` folds it in and keeps the history | On every run after the first |
| `template/index.html` | **The** page. One template, every run. Never hand-build a page | Never edit per run |
| `examples/synthetic.evidence.json` | A two-run example of an invented shop, run 2 surgical | When you want the shape |

## The short version

```bash
SK=${EVIDENCE_SKILL_DIR:-${CLAUDE_PLUGIN_ROOT:-$HOME/.locus}/skills/evidence-run}   # wherever this file is
EV=~/.locus/data/evidence/<owner>-<repo>/<KEY>      # one directory per change, every run

# run 1
cp $SK/harness/capture.mjs $SCRATCH/ && chmod u+w $SCRATCH/capture.mjs && (cd $SCRATCH && npm i playwright)
node $SCRATCH/drive.mjs $EV 1             # your driver, using capture.mjs
python3 $SK/render.py assemble $EV        # → $EV/evidence.json; now write the trace
#   a source.kind is spec, architecture, fr, story, ac, decision, design, linear, pr, code or other;
#   a met row resting only on stubbed evidence needs a note saying why the stub proves it
python3 $SK/evidence_lint.py $EV/evidence.json
python3 $SK/render.py page $EV            # → $EV/site/ + publish.json → publish_files

# run 2, after fixes
python3 $SK/rerun.py plan $EV --repo-dir <repo>      # → runs/2/plan.json
node $SCRATCH/drive.mjs $EV 2 <planned flows>
python3 $SK/render.py assemble $EV                   # → runs/2/rerun.json; write rows + verdict
python3 $SK/rerun.py merge $EV && python3 $SK/render.py page $EV
```

Republish run 2 to **the same artifact** (pass its slug), so the link a review cited keeps
working and now shows the delta. **A new head on the same change is always a re-run in the same
directory**, never a fresh run 1: ids are stable only inside one directory, and a fresh run
republished over an old page would point every cited id at a different item.

## With review-craft

`review-craft` reads a change; this skill exercises it. In a review, an evidence run is the
QA and requirements layer between the Solution step and the lenses (see `understand.md` there):
a matrix row that is not met or diverges is a candidate finding, and a finding cites its proof
as `E-14` — "returns 503: see E-14" — linked to `#E-14` on the page, which opens that item.

## Revision

**16 December 2026.** New. Distilled from five hand-built evidence pages — two UI flows on
fixtures, a backend change with a gate, a 55-screen UI port, an autofill form and a rate
editor — that answered the same question in five different looks, and from a sixth, API-only,
in progress. What they shared became the method and the contract; what differed became one
template. Branded to Deverge (Chiron GoRound TC, navy #1E3D59). The layout follows the
Pencil design `qa-skill-artifact.pen` (16 December 2026): the header with the verdict card, the
run strip, three requirement lanes, the matrix with one dot per run, evidence by flow, findings
beside the verdict, the test plan and the success lines, each drawn at desktop and 400px.

**17 December 2026.** Hardened after the first live run (`bakery`, real sign-in
through a local identity app). That run found the harness would have written the login POST,
password included, into its evidence, and that the linter missed a password in a form or JSON
body kept as text, and an OAuth code in a callback URL. Now sign-in traffic is never captured,
everything else is redacted at capture, and both are checked again at lint and render, with
tests. It also added: `launchOptions` / `contextOptions`; a viewport and sign-in state per flow;
sign-in once, in memory; close-ups; `waitFor` before a capture; an honest `shot` scope; stubs
with `origin: "change"` for fixtures the change ships; and `blocked_by` with the decision rule
for rows waiting on other work. The page's section menu now sits in the content column.

**17 December 2026, later.** A second live run on the hardened skill, with no patches, proved
the sign-in exclusion on a real login and found the next layer: an identity provider's console
logs captured beside its sign-in; `observed` read before `waitFor`; dev-server noise (120 calls
in one flow); no count of what was left out; one stub per item; a failed wait burning a step;
nowhere to say a service was brought forward; and a fresh run republished over an older page,
which renumbered its ids. All fixed: a host that served a sign-in is excluded for the run,
dev-tool paths are skipped, `runs/N/capture.json` puts both counts on the page, `observed` may
be a function called after the wait, `stub` may be a list, `run.env.dependencies` records what
was brought forward, and a new head is a re-run in the same directory. The environment panel's
values now sit under their labels.

**17 December 2026, third pass.** The first live surgical re-run (`rerun.py` plan, drive,
assemble, merge, page) worked first time on real data, and found the edges of retrying: a
re-driven flow overwrote its video, a second harness pass overwrote the first's counts, a failed
flow left nothing saying it failed, a module path containing "Auth" taught the harness to
exclude a dev server's whole host, and a brief's run number disagreed with the directory's.
Now a retry needs `retry: true` and gets its own numbered files, `capture.json` sums every pass,
`f.fail()` records why a flow stopped, only a page load or a POST teaches a host, `rerun.py plan`
prints the run number loudly, sign-in flows are named as infrastructure rather than a widening,
a flow's stubs reach its video, and a republish replaces the page's files rather than adding.

**17 December 2026, convergence.** A fourth live run checked six behaviours on real data and all
held, including a real page crash recovered with `f.fail()` and `retry: true`. Its last notes
made the counts honest: sign-in requests are counted apart from a learned host's other traffic,
an asset whose path says "auth" is no longer counted as a sign-in, a crash says why it has no
screenshot, a crashed flow keeps its evidence, a stub that differs by run carries `run_notes`,
and `render.py` reports the number of files it will publish.

**18 December 2026, Review Desk's first read.** Building Review Desk's store against the real
document found that it failed its own schema (`generated_by` written as a sentence) and nothing
here noticed, because the lint never checked the schema. It does now, with a small validator
that agrees with a full one on every case tried. A retry's items carry `attempt`, and the
method says outright that a new head is the next run in the same directory, never a new one.

