#!/bin/sh
# Tests for skills/dispatcher/land.py: do open pull requests work together?
#
# Everything is local. The remote is a repository made here, `gh` is a stand-in that answers from
# a file, and the log, clone, transcripts and Allele socket all live under mktemp. No network, no
# credentials, and nothing of the developer's own is read.
#
# Not covered: the GraphQL queries themselves, and fetching from github.com with gh's login.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
# A full template: plain `mktemp -d` ignores TMPDIR on macOS.
tmp=${TMPDIR:-/tmp}
work=$(mktemp -d "${tmp%/}/locus.XXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir "$work/bin"
cat > "$work/bin/gh" <<'GH'
#!/usr/bin/env python3
import json, os, sys
if sys.argv[1:3] != ["api", "graphql"]:
    sys.exit("the stand-in gh was asked for something land should never do: %s" % sys.argv[1:])
args = dict(a.split("=", 1) for a in sys.argv[3:] if "=" in a)
print("x", file=open(os.environ["GH_CALLS"], "a"))
world = json.load(open(os.environ["GH_WORLD"]))
if "number" in args:
    found = {"pullRequest": world["ended"].get(args["number"])}
else:
    found = world["repo"]
print(json.dumps({"data": {"repository": found}}))
GH
chmod +x "$work/bin/gh"
"$work/bin/gh" >/dev/null 2>&1 </dev/null || :   # a first start can be very slow (DEV-2052)
LAND_WORK="$work" LAND_SKILL="$root/skills/dispatcher" PATH="$work/bin:$PATH" \
  PYTHONDONTWRITEBYTECODE=1 python3 - <<'PY'
import contextlib, io, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

WORK, SKILL = Path(os.environ["LAND_WORK"]), os.environ["LAND_SKILL"]
for name in ("DISPATCHER_INSTANCE", "DISPATCHER_RUNTIME"):
    os.environ.pop(name, None)
sys.path.insert(0, SKILL)
import land

REPO = "acme/portal"
ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t"}


class Land(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=WORK))
        self.remote = self.dir / "remote"
        self.remote.mkdir()
        self.git("init", "-q", "-b", "master")
        self.commit("master", {"a.txt": "a\n", "b.txt": "b\n", "test.sh": "exit 0\n"})
        self.prs, self.ended, self.squash = [], {}, True
        land.DISPATCHER_HOME, land.CACHE = self.dir / "home", self.dir / "cache"
        land.TRANSCRIPTS, land.ALLELE_SOCKET = self.dir / "transcripts", self.dir / "no.sock"
        os.environ.update(LAND_REMOTE=str(self.remote), GH_WORLD=str(self.dir / "world.json"),
                          GH_CALLS=str(self.dir / "calls"))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.remote), *args], check=True, text=True,
                              capture_output=True, env=ENV).stdout.strip()

    def commit(self, branch, files, start=None):
        if start:
            self.git("checkout", "-q", "-B", branch, start)
        elif self.git("branch", "--list", branch):
            self.git("checkout", "-q", branch)
        for name, text in files.items():
            (self.remote / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", branch)
        return self.git("rev-parse", "HEAD")

    def pr(self, number, branch, files, base="master", ready=None, **more):
        self.commit(branch, files, start=base)
        self.prs.append({
            "number": number, "title": f"PR {number}", "isDraft": False,
            "url": f"https://github.com/{REPO}/pull/{number}", "isCrossRepository": False,
            "createdAt": f"2026-01-{number:02d}T00:00:00Z", "body": "", "headRefName": branch,
            "baseRefName": base, "author": {"login": "dev", "__typename": "User"},
            "timelineItems": {"nodes": [{"createdAt": ready}] if ready else []}, **more})

    def world(self):
        for pr in self.prs:
            pr["headRefOid"] = self.git("rev-parse", pr["headRefName"])
        (self.dir / "world.json").write_text(json.dumps({"ended": self.ended, "repo": {
            "nameWithOwner": REPO, "squashMergeAllowed": self.squash,
            "defaultBranchRef": {"name": "master",
                                 "target": {"oid": self.git("rev-parse", "master")}},
            "pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                             "nodes": self.prs}}}))

    def plan(self, **options):
        self.world()
        return land.plan(REPO, **options)

    def log(self):
        path = land.DISPATCHER_HOME / "_land/runtime/land/trials.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def landed(self, result):
        return [p["number"] for p in result["landed"]]

    def main(self, *args):
        self.world()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = land.main(list(args))
        return code, out.getvalue() + err.getvalue()

    # ---- order
    def test_oldest_ready_first_and_drafts_left_out(self):
        self.pr(1, "one", {"1": "1"}, ready="2026-03-01T00:00:00Z")
        self.pr(2, "two", {"2": "2"})
        self.pr(3, "three", {"3": "3"}, isDraft=True)
        self.assertEqual(self.landed(self.plan()), [2, 1])
        self.assertEqual(self.landed(self.plan(drafts=True)), [2, 1, 3])

    def test_a_named_blocker_goes_first(self):
        self.pr(1, "one", {"1": "1"}, body="Depends on #2")
        self.pr(2, "two", {"2": "2"})
        self.assertEqual(self.landed(self.plan()), [2, 1])

    def test_a_circle_of_blockers_still_ends(self):
        self.pr(1, "one", {"1": "1"}, body="blocked by #2")
        self.pr(2, "two", {"2": "2"}, body="blocked by #1")
        self.assertEqual(sorted(self.landed(self.plan())), [1, 2])

    def test_a_child_waits_for_a_draft_parent_with_its_own_children(self):
        self.pr(1, "one", {"1": "1"}, isDraft=True)
        self.pr(2, "two", {"2": "2"}, base="one")
        self.pr(3, "three", {"3": "3"}, base="two")
        result = self.plan()
        self.assertEqual(self.landed(result), [])
        self.assertEqual({p["number"] for p, _ in result["waiting"]}, {2, 3})

    def test_a_base_nobody_has_open_is_reported(self):
        self.git("branch", "release")
        self.pr(1, "one", {"1": "1"}, base="release")
        self.assertIn("release", self.plan()["waiting"][0][1])

    # ---- merging
    def test_a_clash_names_the_files_and_the_other_pull_request(self):
        self.pr(1, "one", {"1": "1"})
        self.pr(2, "two", {"a.txt": "two\n"})
        self.pr(3, "three", {"a.txt": "three\n"})
        clash, = self.plan()["clashes"]
        self.assertEqual((clash["pr"]["number"], clash["files"], clash["how"]),
                         (3, ["a.txt"], "pair"))
        self.assertEqual([p["number"] for p in clash["with"]], [2])

    def test_a_clash_with_the_base_blames_no_pull_request(self):
        self.pr(1, "one", {"b.txt": "one\n"})
        self.pr(2, "two", {"a.txt": "two\n"})
        self.commit("master", {"a.txt": "moved\n"})
        result = self.plan()
        clash, = result["clashes"]
        self.assertEqual((clash["pr"]["number"], clash["with"], clash["how"]), (2, [], "base"))
        self.assertEqual(self.landed(result), [1])

    def stack(self):
        self.pr(1, "one", {"a.txt": "one\n"})
        self.pr(2, "two", {"a.txt": "two\n"}, base="one")

    def test_a_squashed_stack_is_not_a_clash_but_needs_a_rebase(self):
        self.stack()
        result = self.plan()
        self.assertEqual((self.landed(result), result["clashes"]), ([1, 2], []))
        self.assertTrue(result["landed"][1]["rebase"])

    def test_a_merged_stack_needs_no_rebase(self):
        self.squash = False
        self.stack()
        self.assertFalse(self.plan()["landed"][1]["rebase"])

    def test_a_child_clashing_with_its_moved_parent_blames_the_parent(self):
        self.stack()
        self.commit("one", {"a.txt": "one, again\n"})
        self.pr(3, "three", {"3": "3"}, base="two")
        result = self.plan()
        clash, = result["clashes"]
        self.assertEqual((clash["pr"]["number"], clash["how"]), (2, "parent"))
        self.assertEqual([p["number"] for p in clash["with"]], [1])
        self.assertEqual(result["waiting"][0][0]["number"], 3)

    def test_what_is_stacked_on_the_culprit_is_not_blamed_too(self):
        self.pr(1, "one", {"a.txt": "one\n"})
        self.pr(2, "two", {"2": "2"}, base="one")
        self.pr(3, "three", {"a.txt": "three\n"})
        clash, = self.plan()["clashes"]
        self.assertEqual([p["number"] for p in clash["with"]], [1])

    def test_only_brings_what_it_stands_on(self):
        self.stack()
        self.pr(3, "three", {"3": "3"})
        self.assertEqual(self.landed(self.plan(only={2})), [1, 2])
        self.assertEqual(self.main("plan", REPO, "--only", "9")[0], 2)

    # ---- the log
    def test_the_log_has_the_agreed_fields_and_repeats_add_nothing(self):
        self.pr(1, "one", {"a.txt": "one\n"}, ready="2026-02-01T00:00:00Z")
        self.pr(2, "two", {"a.txt": "two\n"})
        self.plan()
        self.plan()
        lines = self.log()
        self.assertEqual([x["result"] for x in lines], ["fits", "conflict"])
        last = lines[1]
        self.assertEqual(last["culprit"], f"{REPO}#1")
        self.assertEqual(last["clashes_with"], [f"{REPO}#2"])
        self.assertEqual(last["prs"][-1]["ready_at"], "2026-02-01T00:00:00Z")
        self.assertEqual(set(last["prs"][0]), {"key", "head_sha", "ready_at"})
        for field in ("trial_id", "at", "trigger", "session_id", "repo", "base_sha", "seconds"):
            self.assertIn(field, last)

    def test_triggers(self):
        self.pr(1, "one", {"a.txt": "one\n"})
        self.pr(2, "two", {"a.txt": "two\n"})
        self.plan()
        self.commit("two", {"a.txt": "a\n", "2": "2"})
        self.plan()
        self.commit("master", {"new": "new"})
        self.plan()
        self.pr(3, "three", {"3": "3"}, ready="2025-01-01T00:00:00Z")
        self.plan()
        of_two = [x["trigger"] for x in self.log() if x["prs"][-1]["key"].endswith("#2")]
        self.assertEqual(of_two, ["first", "retry_after_fix", "master_moved", "set_changed"])

    def test_landing_and_closing_are_noted_once(self):
        self.pr(1, "one", {"1": "1"})
        self.pr(2, "two", {"2": "2"})
        self.plan()
        self.prs = []
        self.ended = {"1": {"state": "MERGED", "mergedAt": "T1", "closedAt": "T1",
                            "mergeCommit": {"oid": "abc"}},
                      "2": {"state": "CLOSED", "mergedAt": None, "closedAt": "T2",
                            "mergeCommit": None}}
        self.plan()
        self.plan()
        first, second, *ends = self.log()
        self.assertEqual(len(ends), 2)
        self.assertEqual((ends[0]["trial_id"], ends[0]["landed_at"], ends[0]["merge_sha"]),
                         (first["trial_id"], "T1", "abc"))
        self.assertEqual((ends[1]["trial_id"], ends[1]["closed_at"]), (second["trial_id"], "T2"))

    def test_a_broken_log_line_does_not_stop_a_plan(self):
        self.pr(1, "one", {"1": "1"})
        self.plan()
        path = land.DISPATCHER_HOME / "_land/runtime/land/trials.jsonl"
        path.write_text(path.read_text() + '{"half\n')
        self.assertEqual(self.landed(self.plan()), [1])

    def test_the_instance_that_serves_the_repository_gets_the_log(self):
        home = land.DISPATCHER_HOME / "acme"
        home.mkdir(parents=True)
        (home / "config.json").write_text(json.dumps({"land": {"repos": ["Acme/Portal"]}}))
        self.pr(1, "one", {"1": "1"})
        self.assertTrue(self.plan()["log"].startswith(str(home)))
        self.assertEqual(self.main("plan", REPO, "--instance", "nope")[0], 2)

    def test_the_clone_cannot_push(self):
        self.pr(1, "one", {"1": "1"})
        self.plan()
        done = subprocess.run(["git", "-C", str(land.clone_dir(REPO)), "push", "origin",
                               "refs/land/" + self.prs[0]["headRefOid"] + ":refs/heads/x"],
                              env=ENV, capture_output=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.git("branch", "--list", "x"), "")

    # ---- owners
    def link(self, session, branch, number, kind="pr-link"):
        folder = land.TRANSCRIPTS / "p"
        folder.mkdir(parents=True, exist_ok=True)
        url = f"https://github.com/{REPO}/pull/{number}"
        with open(folder / f"{session}.jsonl", "a") as out:
            for record in ({"type": "user", "gitBranch": branch},
                           {"type": kind, "sessionId": session, "prUrl": url}):
                out.write(json.dumps(record, separators=(",", ":")) + "\n")

    def owners(self):
        self.world()
        state = land.read_repo(REPO)
        return land.find_owners(REPO, list(state["prs"].values()), self.dir / "owned")

    def test_the_author_beats_a_reviewer_and_a_lone_link_is_a_maybe(self):
        self.pr(1, "one", {"1": "1"})
        self.pr(2, "two", {"2": "2"})
        self.pr(3, "three", {"3": "3"})
        self.link("writer", "one", 1)
        self.link("reader", "elsewhere", 1)
        self.link("reader", "elsewhere", 2)
        self.link("talker", "three", 3, kind="user")
        found = self.owners()
        self.assertEqual((found[1]["session_id"], found[1]["sure"]), ("writer", True))
        self.assertEqual((found[2]["session_id"], found[2]["sure"]), ("reader", False))
        self.assertIsNone(found[3]["session_id"])

    def test_an_owner_outlives_its_transcript(self):
        self.pr(1, "one", {"1": "1"})
        self.link("writer", "one", 1)
        self.owners()
        (land.TRANSCRIPTS / "p/writer.jsonl").unlink()
        self.assertEqual(self.owners()[1]["session_id"], "writer")

    def test_the_ledger_and_the_branch_name(self):
        self.pr(1, "fix-session-0a1b2c3d", {"1": "1"})
        self.pr(2, "two", {"2": "2"})
        folder = land.DISPATCHER_HOME / "acme/runtime/ledger"
        folder.mkdir(parents=True)
        url = f"https://github.com/{REPO}/pull/2"
        (folder / "a.json").write_text(json.dumps(
            {"mode": "review", "session_id": "reviewer", "pr_url": url}))
        (folder / "b.json").write_text(json.dumps(
            {"mode": "implement", "session_id": "builder", "pr_url": url}))
        found = self.owners()
        self.assertEqual((found[1]["session_id"], found[2]["session_id"]),
                         ("0a1b2c3d", "builder"))

    # ---- check
    def ran(self):
        path = self.dir / "ran"
        return path.read_text().split() if path.exists() else []

    def check(self, command, *more):
        return self.main("check", REPO, "--cmd", command, *more)

    def test_check_finds_the_first_that_breaks(self):
        for n in range(1, 6):
            self.pr(n, f"b{n}", {f"f{n}": "bad" if n == 3 else "ok"})
        code, said = self.check("! grep -q bad f*")
        self.assertEqual(code, 1)
        self.assertIn("#3 PR 3 is the first to break the tests. It fails without the others", said)
        self.assertEqual((self.log()[-1]["result"], self.log()[-1]["culprit"]),
                         ("tests_failed", f"{REPO}#3"))

    def test_check_sees_a_break_only_in_combination(self):
        self.pr(1, "one", {"1": "1"})
        self.pr(2, "two", {"2": "2"})
        code, said = self.check("! { test -e 1 && test -e 2; }")
        self.assertEqual(code, 1)
        self.assertIn("only breaks in combination", said)

    def test_check_passes_and_leaves_no_checkout(self):
        self.pr(1, "one", {"1": "1"})
        code, said = self.check(f"pwd > '{self.dir}/ran'; test -e 1")
        self.assertEqual((code, self.log()[-1]["result"]), (0, "fits"))
        self.assertFalse(Path(self.ran()[0]).exists())

    def test_a_flaky_test_blames_nobody(self):
        self.pr(1, "one", {"1": "1"})
        code, said = self.check(f"test -e '{self.dir}/ran' || {{ touch '{self.dir}/ran'; exit 1; }}")
        self.assertEqual((code, self.log()[-1]["culprit"], self.log()[-1]["verdict"]),
                         (0, None, "flaky"))

    def test_a_broken_base_blames_nobody(self):
        self.pr(1, "one", {"1": "1"})
        code, said = self.check("exit 1")
        self.assertEqual((code, self.log()[-1]["culprit"], self.log()[-1]["verdict"]),
                         (1, None, "base"))

    def test_a_contradicted_search_blames_nobody(self):
        answers = iter([False, False, True, False, True])
        class Fake:
            def passes(self, commit, label): return next(answers)
        self.assertEqual(land.find_breaker(Fake(), list("0123"), list("abc")), ("unsure", None))

    def test_a_hung_test_is_stopped_and_concludes_nothing(self):
        self.pr(1, "one", {"1": "1"})
        code, said = self.check("sleep 60", "--timeout", "1")
        self.assertEqual((code, self.log()), (2, []))
        self.assertIn("nothing is concluded", said)

    def test_a_forks_code_never_runs_nor_what_stands_on_it(self):
        self.pr(1, "one", {"evil": "1"}, isCrossRepository=True)
        self.pr(2, "two", {"2": "2"})
        self.check(f"ls >> '{self.dir}/ran'", "--include-bots")
        self.assertIn("2", self.ran())
        self.assertNotIn("evil", self.ran())
        self.prs[0]["isCrossRepository"] = None
        self.prs.pop()
        self.assertIn("no pull request to test", self.check("true")[1])

    def test_a_bots_code_runs_only_when_asked(self):
        self.pr(1, "one", {"1": "1"}, author={"login": "dependabot", "__typename": "Bot"})
        self.pr(2, "two", {"2": "2"}, base="one")
        code, said = self.check(f"echo x >> '{self.dir}/ran'")
        self.assertEqual((self.ran(), said.count("  skip  ")), ([], 2))
        self.check(f"echo x >> '{self.dir}/ran'", "--include-bots")
        self.assertEqual(self.ran(), ["x"])

    def test_the_tests_get_no_credentials(self):
        self.pr(1, "one", {"1": "1"})
        os.environ.update(LINEAR_API_KEY="hush", GH_TOKEN="hush", PLAIN="seen")
        self.check(f"env > '{self.dir}/ran'")
        self.assertNotIn("hush", (self.dir / "ran").read_text())
        self.assertIn("PLAIN=seen", self.ran())

    def test_check_needs_a_command_and_reads_one_from_config(self):
        self.pr(1, "one", {"1": "1"})
        self.assertEqual(self.main("check", REPO)[0], 2)
        home = land.DISPATCHER_HOME / "acme"
        home.mkdir(parents=True)
        (home / "config.json").write_text(json.dumps(
            {"land": {"repos": [REPO], "checks": {REPO: "test -e 1"}}}))
        self.assertEqual(self.main("check", REPO)[0], 0)

    # ---- plan runs nothing, and the poller
    def test_plan_runs_no_code_from_a_pull_request(self):
        config = self.dir / "gitconfig"
        config.write_text(f'[merge "evil"]\n\tdriver = touch {self.dir}/ran\n')
        os.environ["GIT_CONFIG_GLOBAL"] = str(config)
        try:
            self.commit("master", {".gitattributes": "a.txt merge=evil\n"})
            self.pr(1, "one", {"a.txt": "one\n"})
            self.pr(2, "two", {"a.txt": "two\n"})
            self.assertEqual(len(self.plan()["clashes"]), 1)
            self.assertFalse((self.dir / "ran").exists())
        finally:
            del os.environ["GIT_CONFIG_GLOBAL"]

    def test_the_poller_says_each_clash_once_per_pair_of_heads(self):
        import dispatcher
        home = land.DISPATCHER_HOME / "acme"
        home.mkdir(parents=True)
        cfg = {"land": {"repos": [REPO]}}
        (home / "config.json").write_text(json.dumps(cfg))
        dispatcher._instance = home
        self.pr(1, "one", {"a.txt": "one\n"})
        self.pr(2, "two", {"a.txt": "two\n"})

        def tick(cfg=cfg):
            self.world()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                poller = dispatcher.Poller()
                poller.land(cfg, {}, False)
                dispatcher.write_json(dispatcher.poll_state(), poller.state)
            return [json.loads(x) for x in out.getvalue().splitlines()]

        self.assertEqual(tick({}), [])
        self.assertFalse((self.dir / "calls").exists())
        event, = tick()
        self.assertEqual((event["event"], event["pr"], event["clashes_with"], event["files"]),
                         ("land_broken", f"{REPO}#2", [f"{REPO}#1"], ["a.txt"]))
        self.assertEqual(tick(), [])
        self.commit("master", {"new": "new"})
        self.assertEqual(tick(), [])
        self.commit("two", {"a.txt": "two, again\n"})
        self.assertEqual(len(tick()), 1)
        broken = {"land": {"repos": ["acme/gone", REPO]}}
        real = land.read_repo
        land.read_repo = lambda r: real(r) if r == REPO else (_ for _ in ()).throw(
            land.LandError("not found"))
        try:
            self.commit("two", {"a.txt": "two, third\n"})
            self.assertEqual([e["event"] for e in tick(broken)], ["error", "land_broken"])
        finally:
            land.read_repo = real

    def test_the_dispatcher_command_needs_no_instance(self):
        self.pr(1, "one", {"1": "1"})
        self.world()
        done = subprocess.run(
            [sys.executable, SKILL + "/dispatcher.py", "land", "plan", REPO, "--json"],
            capture_output=True, text=True,
            env={**os.environ, "DISPATCHER_HOME": str(land.DISPATCHER_HOME),
                 "LAND_CACHE": str(land.CACHE), "LAND_TRANSCRIPTS": str(land.TRANSCRIPTS)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([p["key"] for p in json.loads(done.stdout)["fits"]], [f"{REPO}#1"])


unittest.main(argv=["land"], verbosity=1)
PY
