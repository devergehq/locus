# The contract: `evidence-run/v1`

`schema/evidence-run.v1.schema.json` is authoritative; this page is the reading of it. A field
added later is a minor change (v1 readers ignore it). Renaming or removing one, or changing what
a value means, is `v2`, a new schema file beside this one, and a renderer that reads both.

## Ids

| Collection | Id | Unique within | Notes |
|---|---|---|---|
| `requirements` | the source's own (`FR-C02`, `AC-1.7.1`), else `T1…` / `O1…` for ticket lines and outcomes, `W1…` for the work | the document | cited by matrix rows, criteria, trace notes |
| `flows` | kebab-case (`f3-update`), with a display `label` (`F3`) | the document | |
| `evidence` | `E-1`, `E-2`, … | **every run of the change** | never reused, never renumbered. A review cites these |
| `matrix` | `M-1`, … | every run | a re-run keeps a row's id |
| `findings` | `F1`, … | every run | review-craft's `F{seq}` |
| `success` | `G-1`, … | the document | |
| `run.env.stubs` | `S1`, … | the document | |

## Top level

| Field | Holds |
|---|---|
| `schema` | `"evidence-run/v1"` |
| `purpose` | the one question the page answers |
| `run` | the latest run: target, repo, branch, head and base sha, PR, tickets, `env`, times, `artifact_url`, `generated_by` (an object: `{skill, version, agent}`, never a sentence) |
| `run.env` | `stack`, `urls`, **`auth`** (`real_signin`, `bypass`, `token_injected`, `none`) and `auth_note`, `users` (role and login, never a password), `driver`, `data`, `capture` {excluded_sign_in, excluded_hosts, ignored_dev_tools} from the harness, `dependencies[]` {name, ref, brought_forward, note}, **`stubs`** {id, what, why, **`origin`** (`run`, the default, or `change` when the change itself ships it, e.g. fixtures), flows} |
| `runs[]` | every run, oldest first: `n`, `head_sha`, `date`, `scope` (`full` or `surgical`), `reason`, `changed_files`, `rerun.{matrix,flows}`, `verdict` |
| `requirements[]` | `id`, `layer` (`original`, `ticket`, `work`), `source.{kind,title,ref,url}`, `text`, `priority` (only when the source has one), `traces_to[]`, `before` |
| `trace_notes[]` | `kind` (`mistranslated`, `dropped`, `ticket_only`, `consistent`, `beyond_ticket`, `decided_otherwise`), `requirements[]`, `text` |
| `acceptance[]` | `id`, `text` (given/when/then), `source`, `requirements[]`, `status`, `evidence[]`, `note` |
| `plan` | `ran[]` {item, detail}, `not_run[]` {item, why} (required, may be empty), `workarounds[]` {what, why, evidence} |
| `flows[]` | `id`, `label`, `title`, `actor`, `mode` (`ui`, `api`, `cli`, `data`), **`touches[]`**, `video` (an evidence id), `stubs[]`, `note`, `run` |
| `evidence[]` | below |
| `matrix[]` | `id`, `original[]`, `ticket[]`, `work`, `evidence[]`, `status`, `note`, **`blocked_by`** (what other work a row that is not met waits on), `flows[]`, **`history[]`** {run, status, carried, note} |
| `findings[]` | `id`, `severity` (`blocker`, `should`, `nit`, `question`), `title`, `text`, `evidence[]`, `matrix[]`, `status` (`open`, `fixed`, `wont_fix`) |
| `success[]` | `id`, `text`, `status`, `evidence[]` |
| `verdict` | `decision` (`ready`, `ready_with_fixes`, `request_changes`, `blocked`, `cannot_verify`), `headline`, `summary`, `reasons[]`, `missing[]` {text, weight, evidence, matrix}, `split[]` |

Statuses everywhere: `met`, `partial`, `not_met`, `diverges`, `outside`, `not_run`.

## An evidence item

Every item has `id`, `kind`, `caption` (what the step was), `run`, and usually `flow`, `step`
and `observed` (what it showed). Then, by kind:

| `kind` | Carries |
|---|---|
| `screenshot` | `file` (`shots/…png`), `thumb` (render makes it), `shot` (`full_page`, `viewport` when the app scrolls inside a container, `element` for a close-up) and, for a close-up, `target` |
| `video` | `file` (`video/…webm`); the flow's `video` names it |
| `http` | `http.{method, url, status, duration_ms, request.{headers, body}, response.{headers, body}}` |
| `db` | `db.{engine, query, columns[], rows[][]}` and/or `db.before` / `db.after` as text |
| `log` | `log.{source, lines[]}` |
| `cli` | `cli.{command, cwd, exit_code, stdin, stdout, stderr}` |
| `file` | `file`: any other artefact (an export, a generated PDF) |
| `note` | a step with nothing to capture: an observation only |

`stubbed: true` plus `stub: "S1"` (or `["S1", "S2"]`) marks an item any part of which came from a stub. The page
shows it on the item itself, in the lightbox and in the header's stub list; a stub whose
`origin` is `change` shows as *Fixture data*.

**Headers keep only what explains the call** — content type, location, retry-after, request id —
and every credential header is `[REDACTED]`. **Sign-in traffic is not captured at all.** In what
is, a secret-named field in a JSON or form body, a secret in a URL's query, and an OAuth code
beside its state are `[REDACTED]` at capture and again at render; a body kept as text is checked
as if it were parsed. Bodies over 20,000 characters are cut, and the note says how many were
dropped.

## The evidence directory

```
EV_DIR/
  evidence.json          the current document: every run merged
  shots/ video/ files/   every run's files; run N>1 names start rN-
  .next-evidence-id      where the next run's ids start
  runs/N/fragments/      what the harness captured in run N
  runs/N/plan.json       rerun.py's plan for run N (N > 1)
  runs/N/rerun.json      run N's own document before the merge (N > 1)
  runs/N/evidence.json   a snapshot of the merged document after run N
  site/                  the rendered page, its files, evidence.json and publish.json
```

`site/evidence.json` is what other tools read (so any change to `evidence.json` is followed by
`render.py page`, or readers keep the old copy): the same document, redacted, with thumbnails
filled in. **The page renders from it and from nothing else.** `index.html` carries a copy
inline so the page works offline and in a sandbox, and the footer links the file.

## Reading it from another tool

- Validate against the schema, then trust the references: `evidence_lint.py` has already checked
  the schema too, that every id resolves and that every file exists.
- A screenshot with `shot: "element"` (a close-up) has no `thumb`: draw its `file`.
- A trace note may cite `evidence`: the item that shows the drift.
- A retried flow's second and later attempts carry `attempt: N` on every item; absent means
  the first. The flow's `video` is the last attempt's recording.
- One directory holds every run of a change, so a document's `runs` always start at 1 and
  grow. A document whose run 1 is newer than a stored run 2 is not a continuation: refuse it.
- The latest run is `runs[-1]`. A row's change in that run is `history[-2]` → `history[-1]`,
  unless `history[-1].carried`.
- An evidence id's page anchor is `#E-14`: opening it shows the item (a screenshot opens in the
  viewer). Matrix rows anchor as `#M-3`, findings as `#F2`.
