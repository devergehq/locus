#!/usr/bin/env python3
"""Lint a posted review against house-style.md. Deterministic, read-only.

    python3 review_lint.py <PR> --repo OWNER/REPO                 # agent review, else your latest
    python3 review_lint.py <PR> --repo OWNER/REPO --review-id ID  # exactly this review
    python3 review_lint.py <PR> --repo OWNER/REPO --evidence EV_DIR/site/evidence.json
                                                    # and every E-id it cites resolves

Exit 0 when every check passes, 1 otherwise, 2 when there was nothing to lint. Workers run this
before reporting done; the Dispatcher runs it before reporting that a review is ready.

A review posted as the principal carries no `agent:` marker — house-style forbids one — and this
linter used to find only marked reviews, so it printed "no agent review found" and checked nothing
on exactly the reviews posted most. With no marked review it now lints your latest review, and says
which one it chose: a PASS that does not name what it read carries no information.

`--repo` is required and has no default. It carried one for as long as this script lived
beside a single repo's dispatcher, which made it a silent footgun the moment it did not:
run from anywhere else and it lints the wrong repository's PR of the same number, reporting
PASS or FAIL about a pull request nobody asked about.
"""
from __future__ import annotations
import argparse, json, re, subprocess, sys

MARKER = re.compile(r"agent:[A-Za-z0-9-]+/\w+")
SEV = re.compile(r"\*\*(Blocker|Should|Nit|Question)\b", re.I)
ALERT = {"blocker": "caution", "should": "warning", "question": "note"}
PARTS = ("**What**", "**Why it matters**", "**What I'd do**")
# An evidence-run id, and one cited as plain text rather than as a link to the page's anchor.
EVID = re.compile(r"\bE-\d+\b")
BARE_EVID = re.compile(r"(?<![\[#\w-])E-\d+\b(?!\]\()")


def gh_full(path):
    """Ask for body_text/body_html: the linter should judge what GitHub rendered, not what we sent."""
    return gh("api", "-H", "Accept: application/vnd.github.full+json", path, "--paginate")


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    if r.returncode:
        sys.exit(f"gh {' '.join(args[:3])}: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout) if r.stdout.strip() else None


def die(msg):
    """Nothing to lint is 'could not run' (2), never a verdict on a review nobody read."""
    print(msg, file=sys.stderr)
    sys.exit(2)


MERMAID = re.compile(r"^[ \t>]*```mermaid\b.*?^[ \t>]*```[ \t]*$", re.S | re.M)


COMMENT = re.compile(r"<!--.*?-->", re.S)


def visible(md: str) -> str:
    """Folds, diagrams and HTML comments removed. A mermaid fence is read as a picture, not as
    prose, and its source alone runs ~700 characters for a dozen nodes — a single-finding thread's
    whole budget. Charging it would punish exactly the findings house-style asks to draw.

    An HTML comment renders as nothing at all, so charging one is charging a reader for text they
    cannot see. That is load-bearing from DEV-929: Review Desk ends every composed thread with
    `<!-- review-desk:F<seq> -->`, the marker a session joins each posted comment to its finding
    by, so every thread in a composed review carries one. Measured on review-desk `bae4f5e`.
    Stripping it is right either way — a comment has never been readable — and the marker is
    only what made charging for one stop being theoretical."""
    s = re.sub(r"<details>.*?</details>", "", md or "", flags=re.S)
    return COMMENT.sub("", MERMAID.sub("", s))


def prose(md: str) -> str:
    """What a reader actually reads: markup, the marker and required provenance don't count.

    Budgeting raw markdown punishes a finding for the blockquote it is required to sit in, which
    pushed one worker to move a call path out of the visible layer to satisfy the gate — the opposite
    of "a specific outranks the budget"."""
    s = visible(md)
    s = re.sub(r"^\s*>\s?", "", s, flags=re.M)            # blockquote markers
    s = re.sub(r"^\s*\[!(CAUTION|WARNING|NOTE|TIP|IMPORTANT)\]\s*$", "", s, flags=re.M)
    s = re.sub(r"<sub>.*?</sub>", "", s, flags=re.S)        # the agent marker
    s = re.sub(r"resolved by the PR author[^.\n]*\.?", "", s, flags=re.I)  # required provenance
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)        # links keep their text, lose the URL
    s = re.sub(r"[*`_#]+", "", s)                           # emphasis, code ticks, headings
    return re.sub(r"\s+", " ", s).strip()


def rows(md: str, heading: str) -> list[str]:
    m = re.search(rf"###\s+{heading}.*?\n(.*?)(?=\n###|\n<details|\Z)", md, re.S | re.I)
    if not m:
        return []
    return [l for l in m.group(1).splitlines()
            if l.strip().startswith("|") and not re.match(r"^\|[\s:|-]+\|$", l.strip())][1:]


def count_findings(row_lines: list[str]) -> int:
    """A grouped row must declare how many it holds as '×N'; that is what makes the counts auditable."""
    n = 0
    for line in row_lines:
        mult = re.search(r"[×x]\s*(\d+)", line)
        n += int(mult.group(1)) if mult else 1
    return n


# A finding written in the body rather than on a thread: a heading carrying a severity word.
# Case-sensitive on purpose — "what should change" is a heading, "Should" is a severity.
FINDING_HEAD = re.compile(r"^#{2,6}[ \t]+.*\b(Blocker|Should|Nit|Question)\b.*$", re.M)
HEADING = re.compile(r"^#{1,6}[ \t]+.*$", re.M)
FENCE = re.compile(r"^[ \t>]*```.*?^[ \t>]*```[ \t]*$", re.S | re.M)


def headings(md: str) -> list[re.Match]:
    """Headings outside code fences — a `# comment` in a shell block is not a section."""
    fences = [m.span() for m in FENCE.finditer(md)]
    return [m for m in HEADING.finditer(md) if not any(a <= m.start() < b for a, b in fences)]


def sections(md: str) -> list[tuple[str, str]]:
    """(heading, whole section) for each finding written in the body — the sectioned layout."""
    md = md or ""
    heads = headings(md)
    return [(m.group(0), md[m.start():heads[i + 1].start() if i + 1 < len(heads) else len(md)])
            for i, m in enumerate(heads) if FINDING_HEAD.fullmatch(m.group(0))]


def first_line(section: str) -> str:
    """The section's first line of content, below its heading."""
    return next((l for l in section.splitlines()[1:] if l.strip()), "")


# The status line a finding section opens with: the in-diff tag, then the disposition as a code
# span. A section heading may be *composed* rather than written — Review Desk builds
# `### {Severity} · F{seq} · {title}` from the finding's live severity and number — so a status
# that changes cannot live in it, and house style gives it the line beneath instead.
#
# BOTH halves are required, and the tag is what makes the check mean anything. A chip alone
# matches `**What** · `handle` returns …`, which is the next line of every well-formed finding:
# measured on a two-finding body, deleting the whole status line still passed a chip-only check.
# The tag is prose no other part of the shape carries.
IN_DIFF = re.compile(r"\b(in diff|pre-existing)\b", re.I)
CHIP = re.compile(r"·\s*`[^`]+`")

# A finding in the composed body carries BOTH an index row and — when it has nowhere to anchor —
# a section, so adding every section heading to the rows counts that finding twice. Measured on
# the body Review Desk composes for a six-finding draft with four findings anchored: a correct
# `2 Blockers · 2 Should · 2 Nits` verdict failed as "says 2 Should, rows hold 3" and again as
# "says 2 Nits, rows hold 3". The two findings with no line in the diff were each counted as a
# row and as a section. **A section counts only where its finding has no row.**
#
# Identity is the finding's number. Review Desk composes the row's first cell as
# `{glyph} {Severity} · F{seq}` and the heading as `### {Severity} · F{seq} · {title}`, so
# `F{seq}` is the one token both carry — and it is the finding's identity across rounds, which
# the severity and the title are not. A heading written by hand may have no number at all; it
# falls back to its title, which the index's Finding column holds character for character.
FSEQ = re.compile(r"\bF(\d+)\b")


def head_title(head: str) -> str:
    """A section heading's title: what is left after the severity word and the finding's number."""
    s = re.sub(r"^(Blocker|Should|Nit|Question)\b", "", prose(head), flags=re.I).strip(" \u00b7")
    return re.sub(r"^F\d+\b", "", s).strip(" \u00b7")


def unrowed(heads: list[str], row_lines: list[str]) -> list[str]:
    """The section headings whose finding has no row — the only ones a count may add to the rows.

    A title has to be substantial before it is matched, because a short one is a word that could
    appear in any row; with no number and no title to go on, the heading counts, which keeps the
    old behaviour for a body nobody composed."""
    seqs = {m.group(1) for r in row_lines for m in FSEQ.finditer(r)}
    out = []
    for head in heads:
        nums = {m.group(1) for m in FSEQ.finditer(head)}
        if nums:
            if not nums & seqs:
                out.append(head)
            continue
        title = head_title(head)
        if not (len(title) >= 12 and any(title in prose(r) for r in row_lines)):
            out.append(head)
    return out


# A heading's severity is NOT read with `SEV`: that pattern requires the word in bold, which is
# right for a thread's title line and wrong for a heading, where the word stands on its own.
# Reading section severities with `SEV` returned "" for every one of them, which made every
# section exempt from the check below and the check itself unfalsifiable. First occurrence, not
# last: the severity opens the heading and a title may legitimately contain the word again.
HEAD_SEV = re.compile(r"\b(Blocker|Should|Nit|Question)\b")


# GitHub renders a body in a ~760px column. A table wider than that is not scrolled: its cells
# are squeezed, and long words are broken between letters ("Que stio n"). Two things cause it —
# a prose cell that claims the width, and a token too long to wrap. Thresholds are set to catch
# those and nothing a house index carries. Calibrated on live reviews: one-sentence claims ran to
# 131 characters and read fine; the cells that broke were quoted passages of 160+ carrying paths.
# A `basename.ts:NN` link stays under 30; a full path is what crosses 40.
CELL_PROSE, CELL_TOKEN = 140, 40

# What the per-cell checks above cannot see is how many columns a row asks for. GitHub ships
# `.markdown-body table { width: max-content; max-width: 100%; display: block; overflow: auto }`,
# so a table it cannot fit is *scrolled*, not reflowed: the last column leaves the page, and an
# index whose Disposition sits off-screen has stopped answering "is there anything for me to do".
#
# The budget is four, and it is a count rather than a width because a count is the only thing the
# evidence separates. Measured over 103 tables in real posted review bodies, 102 carry four
# columns or fewer; the single exception is the index that prompted this check, whose fifth `Id`
# column was carried over from an earlier round. Two rejected alternatives, so nobody re-derives
# them: summing each column's widest cell does not work — over the 96 harvested tables that pass
# the per-cell checks that sum runs to a median of 133 characters and the table reported broken
# was 129, *below* the median — and neither does estimated rendered width, since eight four-column
# tables in the same corpus measure wider than the five-column one (626-679px against 662px).
#
# Threads are exempt. A thread's table is pasted evidence, and the one 5-column thread table in
# the corpus is a query result (`user_id | has_login | live orgs | rows | roles`) that is exactly
# what a thread is for.
BODY_COLS = 4


def split_row(line: str) -> list[str] | None:
    """A table row's cells; `[]` for the `|---|` delimiter, `None` for a line that is not a row.
    The three answers are distinct because the delimiter sits *inside* a table: treating it as
    "not a row" would end the table there and read every header as a one-row table of its own."""
    line = re.sub(r"^[ \t>]*", "", line).strip()
    if not line.startswith("|"):
        return None
    if re.match(r"^\|[\s:|-]+\|?$", line):
        return []
    # split on pipes outside code spans
    parts, buf, code = [], "", False
    for ch in line.strip("|"):
        if ch == "`":
            code = not code
        if ch == "|" and not code:
            parts.append(buf); buf = ""
        else:
            buf += ch
    parts.append(buf)
    return [p.strip() for p in parts]


def cells(md: str) -> list[str]:
    out = []
    for line in FENCE.sub("", md or "").splitlines():
        row = split_row(line)
        if row:
            out += [p for p in row if p]
    return out


def table_columns(md: str) -> list[int]:
    """Columns demanded by each table, widest row wins. A table ends at the first line that is
    not part of one — an empty cell still counts, since the index's first column has no header."""
    out, cur = [], 0
    for line in FENCE.sub("", md or "").splitlines():
        row = split_row(line)
        if row is None:
            if cur:
                out.append(cur)
            cur = 0
        else:
            cur = max(cur, len(row))
    if cur:
        out.append(cur)
    return out


def shown(cell: str) -> str:
    """What the cell renders as: link text without its target, no emphasis or code ticks."""
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", cell)
    return re.sub(r"[*`_]+", "", s).strip()


def layout(md: str) -> tuple[list[str], list[str]]:
    prose_cells, long_tokens = [], []
    for c in cells(md):
        t = shown(c)
        if len(t) > CELL_PROSE:
            prose_cells.append(f"{len(t)} chars: {t[:40]}…")
        long_tokens += [f"{len(w)} chars: {w[:40]}…" for w in t.split() if len(w) > CELL_TOKEN]
    return prose_cells, long_tokens


def unhomed_diagrams(md: str) -> int:
    """Mermaid blocks whose nearest heading is neither a finding nor Problem fit, with no finding
    title between them — a diagram floating free of the thing it explains."""
    n = 0
    for m in MERMAID.finditer(md or ""):
        before = md[:m.start()]
        heads = headings(before)
        head = heads[-1] if heads else None
        since = before[head.end():] if head else before
        if head and (FINDING_HEAD.fullmatch(head.group(0)) or re.search(r"problem fit", head.group(0), re.I)):
            continue
        if SEV.search(since):
            continue
        n += 1
    return n


def says_none(verdict: str) -> bool:
    """Does the verdict say outright that nothing was found: 0 Blockers, 0 Should and 0 Nits?

    All three have to be there. An empty review and one that lost its findings look the same
    from the rows alone, so only the review's own words can tell them apart.
    """
    counts = re.findall(r"(\d+)\s+(Blocker|Should|Nit|Question|open|fixed|raised)", verdict)
    return ({"Blocker", "Should", "Nit"} <= {w for _, w in counts}
            and all(int(n) == 0 for n, _ in counts))


def says_none_open(verdict: str) -> bool:
    """Does the verdict say that what was found is fixed: `0 open`, or `all fixed`?"""
    opened = re.search(r"(\d+)\s+open\b", verdict)
    return int(opened.group(1)) == 0 if opened else bool(re.search(r"\ball fixed\b", verdict, re.I))


def draft_body(path: str) -> str:
    """The body in a file: what `review-desk draft show --json` prints, or plain markdown."""
    try:
        with (sys.stdin if path == "-" else open(path, encoding="utf-8")) as fh:
            text = fh.read()
    except OSError as exc:
        die(f"cannot read draft {path}: {exc}")
    if text.lstrip().startswith("{"):
        try:
            text = json.loads(text)["draft"]["body"]
        except (ValueError, KeyError, TypeError) as exc:
            die(f"{path} is not what `review-desk draft show --json` prints: {exc!r}")
    if not (text or "").strip():
        die(f"draft {path} is empty")
    return text


class Lint:
    def __init__(self):
        self.results: list[tuple[bool, str, str]] = []

    def check(self, ok, rule, detail="", warn_only=False):
        self.results.append((bool(ok) or warn_only and "warn", rule, detail) if not ok and warn_only
                            else (bool(ok), rule, detail))

    def report(self) -> int:
        width = max(len(r) for _, r, _ in self.results)
        for ok, rule, detail in self.results:
            label = {True: "PASS", False: "FAIL", "warn": "WARN"}[ok]
            shown = detail if (ok is not True or re.search(r"\d", detail)) else ""
            print(f"{label}  {rule.ljust(width)}  {shown}".rstrip())
        bad = [r for ok, r, _ in self.results if ok is False]
        warned = [r for ok, r, _ in self.results if ok == "warn"]
        passed = len(self.results) - len(bad) - len(warned)
        print(f"\n{passed}/{len(self.results)} checks passed" + (f", {len(warned)} warning(s)" if warned else ""))
        return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pr", type=int, nargs="?")
    ap.add_argument("--draft", metavar="PATH",
                    help="lint a review before it is posted, without asking GitHub: what "
                         "`review-desk draft show --json` prints, or markdown; - is standard input")
    ap.add_argument("--repo", metavar="OWNER/REPO",
                    help="the repository the PR belongs to; no default, deliberately")
    ap.add_argument("--review-id", type=int, metavar="ID",
                    help="lint exactly this review, marker or not, whoever posted it")
    ap.add_argument("--evidence", metavar="PATH",
                    help="the evidence run's evidence.json: every E-id the review cites must be in it")
    a = ap.parse_args()
    if a.draft and (a.pr or a.repo or a.review_id):
        ap.error("--draft reads a file, so it takes no PR, --repo or --review-id")
    if not a.draft and not (a.pr and a.repo):
        ap.error("a PR and --repo are required, or --draft")
    L = Lint()

    if a.draft:
        reviews, me = [], "you"
        index = {"id": 0, "user": {"login": me}, "body": draft_body(a.draft),
                 "submitted_at": "not posted"}
        bodies = [index]
    else:
        reviews = gh("api", f"repos/{a.repo}/pulls/{a.pr}/reviews", "--paginate") or []
        me = gh("api", "user")["login"]
        bodies = [r for r in reviews if r["user"]["login"] == me and MARKER.search(r["body"] or "")]
    if a.draft:
        pass
    elif a.review_id:
        index = next((r for r in reviews if r["id"] == a.review_id), None)
        if not index:
            die(f"review {a.review_id} is not on {a.repo}#{a.pr}")
    elif bodies:
        index = max(bodies, key=lambda r: len(r["body"]))
    else:
        # A principal's review: no marker, by house style. Reviews come back oldest first.
        mine = [r for r in reviews if r["user"]["login"] == me and (r["body"] or "").strip()]
        if not mine:
            die(f"no review by {me} with a body on {a.repo}#{a.pr} — pass --review-id to lint another")
        index = mine[-1]
    agent = bool(MARKER.search(index["body"] or ""))
    author = index["user"]["login"]
    print((f"draft {a.draft} · " if a.draft else f"review {index['id']} by {author} · ") + ("agent review" if agent else "principal review, no marker")
          + f" · submitted {index.get('submitted_at') or '?'}\n")
    b = index["body"]
    found = sections(b)
    rest = b
    for _, sec in found:          # a finding in the body is budgeted as a thread, not as index prose
        rest = rest.replace(sec, "")
    vis = visible(rest)

    # ---- index
    if agent:
        # A principal's review is one of their reviews on the PR, not the only one; and it
        # carries neither the header nor the marker, deliberately. Those checks are the agent's.
        L.check(len([x for x in bodies if len(x["body"]) > 600]) == 1, "index.single",
                f"{len(bodies)} agent bodies, {len([x for x in bodies if len(x['body']) > 600])} substantial")
        L.check(b.lstrip().startswith("🤖"), "index.header")
        L.check(MARKER.search(b), "index.marker")
    method = next((l for l in b.splitlines() if l.startswith("**Method")), "")
    L.check(method and re.search(r"not (reviewed|checked)", method, re.I), "method.coverage",
            "the Method line must name what was NOT reviewed, as a count or a list")
    verdict = re.search(r"\*\*(?P<v>[^*]*?(Blocker|Should|Nit)[^*]*?)\*\*", b)
    L.check(verdict, "index.verdict")
    L.check(re.search(r"\*\*Method\*\*|^\*\*Method", b, re.M), "index.method",
            "method line under the verdict")
    L.check("### Problem fit" in b, "index.problem_fit")
    open_rows, done_rows = rows(b, "Open"), rows(b, "Resolved")
    none = bool(verdict) and says_none(verdict.group("v"))
    L.check(open_rows or done_rows or found or none, "index.tables",
            f"{len(open_rows)} open rows, {len(done_rows)} resolved rows, {len(found)} body sections"
            + ("" if none else " — with no findings, say 0 Blockers · 0 Should · 0 Nits in the verdict"))
    L.check(re.search(r"Suppressed", b), "index.suppressed")
    L.check("](#" not in b, "index.no_dead_anchors", "anchors never resolve in a review body")
    words = len(re.sub(r"^\|.*\|$", "", vis, flags=re.M).split())
    L.check(words <= 400, "index.length", f"{words} visible prose words (<=400)")
    unlinked = [r for r in open_rows + done_rows if "](http" not in r]
    L.check(not unlinked, "index.rows_linked", f"{len(unlinked)} row(s) with no link")

    # verdict arithmetic — the trap: a grouped row is several findings
    if verdict:
        claimed_open = re.search(r"(\d+)\s+open", verdict.group("v"))
        claimed_fixed = re.search(r"(\d+)\s+fixed", verdict.group("v"))
        if claimed_open:
            n = count_findings(open_rows) if open_rows or done_rows else count_findings([h for h, _ in found])
            L.check(int(claimed_open.group(1)) == n, "verdict.open_count",
                    f"says {claimed_open.group(1)} open, tables hold {n}")
        if not claimed_fixed and re.search(r"all fixed", verdict.group("v"), re.I):
            raised = re.search(r"(\d+)\s+raised during development", verdict.group("v"))
            if raised:
                n = count_findings(done_rows)
                L.check(int(raised.group(1)) == n, "verdict.fixed_count",
                        f"says {raised.group(1)} raised and all fixed, tables hold {n}")
        if claimed_fixed:
            n = count_findings(done_rows)
            L.check(int(claimed_fixed.group(1)) == n, "verdict.fixed_count",
                    f"says {claimed_fixed.group(1)} fixed, tables hold {n}")

    if verdict:
        table_rows = open_rows + done_rows
        all_rows = table_rows + unrowed([h for h, _ in found], table_rows)
        for word, plural in (("Blocker", "Blockers"), ("Should", "Should"), ("Nit", "Nits")):
            claimed = re.search(rf"(\d+)\s+{plural}\b", verdict.group("v"))
            if not claimed:
                continue
            actual = count_findings([r for r in all_rows if re.search(rf"\b{word}\b", r)])
            L.check(int(claimed.group(1)) == actual, f"verdict.{word.lower()}_split",
                    f"says {claimed.group(1)} {plural}, rows hold {actual}")

    # ---- threads
    comments = [] if a.draft else (
        gh("api", f"repos/{a.repo}/pulls/{a.pr}/comments?per_page=100", "--paginate") or [])
    # Everything found is fixed and in the Resolved table, so no thread is owed.
    settled = (bool(done_rows) and not open_rows and not found
               and bool(verdict) and says_none_open(verdict.group("v")))
    # replies (moved proof, answers to the author) are not findings and carry no shape rules
    if agent:
        mine = [c for c in comments if MARKER.search(c["body"] or "") and not c.get("in_reply_to_id")]
        L.check(mine or none or settled or a.draft and open_rows, "threads.exist", f"{len(mine)} agent threads")
        bad_marker = [c for c in mine if not MARKER.search(c["body"].strip().splitlines()[-1])]
        L.check(not bad_marker, "threads.marker_last", f"{len(bad_marker)} thread(s) not ending with the marker")
    else:
        # No marker to find them by: the threads this review carries, and the author's
        # finding-shaped threads from earlier rounds. Their casual comments are not ours to grade.
        mine = [c for c in comments if not c.get("in_reply_to_id") and (
                c.get("pull_request_review_id") == index["id"]
                or c["user"]["login"] == author and SEV.search(c["body"] or ""))]
        L.check(mine or found or none or settled or a.draft and open_rows, "threads.exist",
                f"{len(mine)} threads, {len(found)} body sections")
    if a.draft and open_rows:
        # Review Desk keeps a comment on the code beside the body, so it is not in this file.
        # Said out loud: a pass here must not read as "the comments are fine".
        L.check(False, "threads.not_seen",
                f"{len(open_rows)} open row(s): comments on the code are not in the draft and were "
                "not checked", warn_only=True)
    if none:
        # Earlier rounds' threads are fine; a thread of this review contradicts its own verdict.
        own = [c for c in mine if c.get("pull_request_review_id") == index["id"]]
        L.check(not own, "verdict.none_found",
                f"says nothing was found, but carries {len(own)} thread(s)")
    # read the title (the line carrying the severity), not line 0 — an alert marker sits above it,
    # and a check that depends on layout tests the wrong thing
    def title_of(c):
        return next((l for l in c["body"].splitlines() if SEV.search(l)), "")
    GROUPED = re.compile(
        r"\bgrouped\b|\b(two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(findings?|nits?|issues?|corrections?|items?|sites?|cases?|inconsistencies|problems?)\b", re.I)
    ungrouped = [c for c in mine if GROUPED.search(title_of(c)) and not re.search(r"[×x]\s*\d", title_of(c))]
    L.check(not ungrouped, "threads.grouped_declared",
            f"{len(ungrouped)} grouped thread(s) not declaring ×N in the title")

    bad_alert, bad_parts, over, no_disp = [], [], [], []
    for c in mine:
        body, v = c["body"], visible(c["body"])
        sev = SEV.search(body)
        sev = sev.group(1).lower() if sev else ""
        wants = ALERT.get(sev)
        has = re.search(r"\[!(CAUTION|WARNING|NOTE)\]", body)
        if wants and (not has or has.group(1).lower() != wants):
            bad_alert.append(f"#{c['id']} {sev}")
        if sev == "nit" and has:
            bad_alert.append(f"#{c['id']} nit has a rail")
        if wants:
            if not all(p in body for p in PARTS):
                bad_parts.append(str(c["id"]))
            title = next((l for l in body.splitlines() if SEV.search(l)), "")
            if not re.search(r"·\s*`[^`]+`", title):
                no_disp.append(str(c["id"]))
        held = count_findings([body])
        budget = 700 if held == 1 else 250 * held
        n = len(prose(body))
        if n > budget:
            over.append(f"#{c['id']} {n}>{budget}")
    heavy_nits = [str(c["id"]) for c in mine
                  if (SEV.search(c["body"]) or [None]) and (SEV.search(c["body"]).group(1).lower() if SEV.search(c["body"]) else "") == "nit"
                  and all(p in c["body"] for p in PARTS)]
    L.check(not heavy_nits, "threads.nit_light",
            f"{len(heavy_nits)} nit(s) carrying the full four labels — weight should track severity",
            warn_only=True)
    L.check(not bad_alert, "threads.severity_rail", "; ".join(bad_alert[:3]))
    L.check(not bad_parts, "threads.four_parts", f"{len(bad_parts)} missing What/Why/What I'd do")
    L.check(not no_disp, "threads.disposition_top", f"{len(no_disp)} without a disposition chip")
    L.check(not over, "threads.budget", "; ".join(over[:3]))
    over_sec, sec_no_disp = [], []
    for head, sec in found:
        held = count_findings([head])
        budget, n = (700 if held == 1 else 250 * held), len(prose(sec))
        if n > budget:
            over_sec.append(f"{prose(head)[:40]} {n}>{budget}")
        sev = HEAD_SEV.search(head)
        sev = sev.group(1).lower() if sev else ""
        line = first_line(sec)
        # Nits are exempt, exactly as on a thread: the lighter shape is the point of a nit.
        if ALERT.get(sev) and not (IN_DIFF.search(line) and CHIP.search(line)):
            sec_no_disp.append(prose(head)[:40])
    if found:
        L.check(not over_sec, "sections.budget", "; ".join(over_sec[:3]))
        L.check(not sec_no_disp, "sections.status_line",
                f"{len(sec_no_disp)} section(s) not opening with an in-diff tag and a "
                "disposition chip — a composed heading cannot carry them; "
                + "; ".join(sec_no_disp[:2]))

    # ---- layout at GitHub's width
    wide, long_tok = [], []
    for md in [b] + [c["body"] for c in mine]:
        p, t = layout(md)
        wide += p; long_tok += t
    L.check(not wide, "layout.table_prose",
            f"{len(wide)} table cell(s) over {CELL_PROSE} characters — prose goes under a heading; "
            + "; ".join(wide[:2]))
    L.check(not long_tok, "layout.table_tokens",
            f"{len(long_tok)} unbroken token(s) over {CELL_TOKEN} characters in a table cell — "
            "GitHub breaks them between letters; " + "; ".join(long_tok[:2]))
    over_cols = [n for n in table_columns(b) if n > BODY_COLS]
    L.check(not over_cols, "layout.table_columns",
            f"{len(over_cols)} body table(s) over {BODY_COLS} columns — GitHub scrolls a table it "
            "cannot fit, taking the last column off the page"
            + (f"; found {', '.join(map(str, over_cols))}" if over_cols else ""))
    floating = unhomed_diagrams(b)
    L.check(not floating, "layout.diagram_homed",
            f"{floating} diagram(s) in the body not under a finding or Problem fit", warn_only=True)

    # An unpaired backtick is the signature of a mis-paired span; a backtick *surviving into the
    # rendered text* is not — ``code with a `tick` inside`` is legitimate and renders correctly.
    rendered = [] if a.draft else (
        gh_full(f"repos/{a.repo}/pulls/{a.pr}/comments?per_page=100") or [])
    broken = []
    ids = {c["id"] for c in mine}
    for c in rendered:
        if not (MARKER.search(c.get("body") or "") if agent else c["id"] in ids):
            continue
        raw = re.sub(r"```.*?```", "", c["body"], flags=re.S)   # fenced blocks pair by definition
        if raw.count("`") % 2:
            broken.append(str(c["id"]))
    L.check(not broken, "threads.renders_clean",
            f"{len(broken)} comment(s) with an unpaired backtick — a mis-paired span swallows words")

    # The PR description is not checked here. It once was, on the premise that descriptions were
    # out of scope and a `<details>` or mermaid block in one meant the review style had leaked in.
    # Both are now house style for descriptions, and `pr_lint.py` owns that artefact - its budget
    # counts folds and fences raw, and `fold-in-body` warns on bulk. A review linter that failed
    # on the author's description graded the reviewer for something they did not write.

    # ---- evidence: a cited id that resolves to nothing is a dead proof (house-style, "Cite the
    # evidence by id"). Only with --evidence: without the run's data there is nothing to resolve
    # against, and guessing which page a review meant would check the wrong run.
    if a.evidence:
        try:
            with open(a.evidence, encoding="utf-8") as fh:
                known = {e["id"] for e in json.load(fh).get("evidence", [])}
        except (OSError, ValueError, KeyError) as exc:
            die(f"cannot read evidence {a.evidence}: {exc}")
        texts = [b] + [c["body"] or "" for c in mine]
        cited = sorted({m for t in texts for m in EVID.findall(t)}, key=lambda x: int(x[2:]))
        L.check(not [e for e in cited if e not in known], "evidence.resolves",
                f"{len(cited)} cited; unknown: {', '.join(e for e in cited if e not in known)}"
                if [e for e in cited if e not in known] else f"{len(cited)} cited, all in the run")
        bare = [m for t in texts for m in BARE_EVID.findall(t)]
        L.check(not bare, "evidence.linked", f"{len(bare)} E-id(s) cited without a link to the page",
                warn_only=True)

    sys.exit(L.report())


if __name__ == "__main__":
    main()
