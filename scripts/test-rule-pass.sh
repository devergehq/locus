#!/bin/sh
# The rule pass: work can't be reported ready while an active rule has no answer (DEV-2228).
#
# Two programs, one chain: skills/review-craft/rule_lint.py says what is missing from a rule pass's
# record, and `ledger put <KEY> status=done` in skills/dispatcher/dispatcher.py refuses on its word.
#
# `rulebook` is a fake on PATH that answers from files, so the real store is never opened, and the
# suite says the same on a machine without the binary. Nothing here goes near ~/.locus/data/dispatcher.
# The rules, the repository and the findings are invented.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
ROOT="$root" exec python3 - <<'PY'
import json, os, pathlib, shutil, subprocess, sys, tempfile, unittest

ROOT = pathlib.Path(os.environ["ROOT"])
LINT = ROOT / "skills/review-craft/rule_lint.py"
DISPATCHER = ROOT / "skills/dispatcher/dispatcher.py"
HEAD, FIX, OLD = "a" * 40, "b" * 40, "c" * 40
PLAIN = "/usr/bin:/bin:/usr/sbin:/sbin"

FAKE = """#!/bin/sh
# rulebook --json for <repo> <stage>
echo "$*" >> "$FAKE_RULES/calls"
[ -f "$FAKE_RULES/fail" ] && { echo "the store is locked" >&2; exit 1; }
cat "$FAKE_RULES/$4.json"
"""


def holds(rule, **more):
    return {"rule": rule, "answer": "holds", "where": "app/Price.php:12", "why": "One reader.", **more}


def broken(rule, **more):
    return {"rule": rule, "answer": "broken", "where": "app/Price.php:40", "why": "A second list.", **more}


SET_ASIDE = {"outcome": "set_aside", "reason": "the first list is read only", "checked": "config/prices.php:3"}


class Case(unittest.TestCase):
    unsigned = []

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="locus.", dir=os.environ.get("TMPDIR") or None))
        self.addCleanup(shutil.rmtree, self.dir)
        (self.dir / "bin").mkdir()
        fake = self.dir / "bin/rulebook"
        fake.write_text(FAKE)
        fake.chmod(0o755)
        self.active(build=["R1", "R2"], integrate=["R2", "R8"], review=["R1", "R2"])
        self.env = {"PATH": f"{self.dir / 'bin'}:{PLAIN}", "FAKE_RULES": str(self.dir),
                    "HOME": str(self.dir), "DISPATCHER_HOME": str(self.dir / "home")}

    def active(self, **stages):
        for stage, keys in stages.items():
            (self.dir / f"{stage}.json").write_text(json.dumps(
                {"read": True, "rules": [{"key": k} for k in keys], "unsigned": self.unsigned}))

    def record(self, *answers, **more):
        path = self.dir / "answers.json"
        path.write_text(json.dumps({"head": HEAD, "by": "fresh session", "answers": list(answers),
                                    "took_stock": [{"adds": "a price list", "project_already": "none", "kinds": "one"}],
                                    **more}))
        return path

    def run_it(self, *command, **env):
        return subprocess.run([sys.executable, *map(str, command)], capture_output=True, text=True,
                              env={**self.env, **env})


class Lint(Case):
    def lint(self, *answers, stages=("review",), head=HEAD, env=None, **more):
        flags = [part for stage in stages for part in ("--stage", stage)]
        return self.run_it(LINT, self.record(*answers, **more), "--repo", "acme/web", "--head", head,
                           *flags, **(env or {}))

    def fails(self, done, text):
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(text, done.stdout)

    def test_every_rule_answered_passes(self):
        done = self.lint(holds("R1"), {"rule": "R2", "answer": "not_applicable", "why": "No test changed."})
        self.assertEqual((done.returncode, done.stdout.strip()),
                         (0, "2 active rules answered by fresh session"))

    def test_a_rule_without_an_answer_is_named(self):
        self.fails(self.lint(holds("R1")), "R2: no answer")

    def test_a_rule_activated_during_the_work_has_no_answer(self):
        self.active(review=["R1", "R2", "R20"])
        self.fails(self.lint(holds("R1"), holds("R2")), "R20: no answer")

    def test_building_answers_the_rules_of_both_stages(self):
        both = ("build", "integrate")
        self.fails(self.lint(holds("R1"), holds("R2"), stages=both), "R8: no answer")
        done = self.lint(holds("R1"), holds("R2"), holds("R8"), stages=both)
        self.assertEqual((done.returncode, done.stdout.split()[0]), (0, "3"))

    def test_a_broken_rule_needs_an_outcome(self):
        self.fails(self.lint(broken("R1"), holds("R2")), "R1: broken, and no outcome")

    def test_a_second_finding_under_a_rule_needs_its_own_outcome(self):
        self.fails(self.lint(broken("R1", outcome="raised", ref="F3"), broken("R1"), holds("R2")),
                   "R1: broken, and no outcome")

    def test_a_fix_needs_its_commit_and_a_second_look(self):
        self.fails(self.lint(broken("R1", outcome="fixed", commit=FIX), holds("R2")),
                   "R1: `fixed` without `checked_again`")
        self.fails(self.lint(broken("R1", outcome="fixed", commit="done", checked_again=HEAD), holds("R2")),
                   "`commit` is 'done', not a commit")
        done = self.lint(broken("R1", outcome="fixed", commit=FIX, checked_again=HEAD), holds("R2"))
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_setting_aside_needs_a_reason_and_what_was_checked(self):
        for field in ("reason", "checked"):
            item = {**SET_ASIDE, field: " "}
            self.fails(self.lint(broken("R1", **item), holds("R2")), f"`set_aside` without `{field}`")

    def test_what_was_set_aside_is_shown(self):
        done = self.lint(broken("R1", **SET_ASIDE), holds("R2"))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("show  R1 set aside: the first list is read only (checked: config/prices.php:3)", done.stdout)

    def test_the_last_line_carries_rule_numbers_and_no_text(self):
        # It goes into the ledger, which may be synced, and a reason can quote a client's code.
        last = self.lint(broken("R1", **SET_ASIDE), holds("R2")).stdout.strip().splitlines()[-1]
        self.assertEqual(last, "2 active rules answered by fresh session; set aside: R1")

    def test_cannot_tell_has_to_be_settled_or_raised(self):
        item = {"rule": "R2", "answer": "cannot_tell", "why": "Needs a run."}
        self.fails(self.lint(holds("R1"), item), "R2: nobody settled it")
        self.fails(self.lint(holds("R1"), {**item, **SET_ASIDE}), "R2: nobody settled it")
        done = self.lint(holds("R1"), {**item, "outcome": "raised", "ref": "F4"})
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_an_answer_says_what_was_looked_at(self):
        self.fails(self.lint(holds("R1", where=""), holds("R2")), "R1: `holds` without `where`")
        self.fails(self.lint(holds("R1", why=""), holds("R2")), "R1: no `why`")
        self.fails(self.lint(holds("R1", answer="fine"), holds("R2")), "R1: the answer is 'fine'")

    def test_answers_about_another_commit_do_not_count(self):
        self.fails(self.lint(holds("R1"), holds("R2"), head=FIX), "look again at the rules the new commits touch")

    def test_the_record_says_who_answered_and_took_stock(self):
        self.fails(self.lint(holds("R1"), holds("R2"), by="me"), "`by` must say who answered")
        self.fails(self.lint(holds("R1"), holds("R2"), took_stock=[]), "`took_stock` is empty")
        self.fails(self.lint(holds("R1"), holds("R2"), took_stock=[{"adds": "a price list"}]),
                   "`took_stock` entry 1 needs adds, project_already, kinds")

    def test_a_rule_that_holds_has_no_outcome(self):
        self.fails(self.lint(holds("R1", **SET_ASIDE), holds("R2")), "R1: `holds` with an outcome")

    def test_unsigned_rules_are_named_in_the_line_for_the_ledger(self):
        self.unsigned = ["R9"]
        self.active(review=["R1"])
        done = self.lint(holds("R1"))
        self.assertIn("show  the rulebook ignored an unsigned entry in the history of R9. "
                      "In force here, and needing an answer: none", done.stdout)
        self.assertEqual(done.stdout.strip().splitlines()[-1],
                         "1 active rules answered by fresh session; unsigned: R9")

    def test_an_unsigned_rule_that_is_active_needs_an_answer(self):
        # The rulebook ignored an entry in its history, and the rule itself is in force.
        self.unsigned = ["R1", "R9"]
        self.active(review=["R1", "R2"])
        self.fails(self.lint(holds("R2")), "R1: no answer")
        done = self.lint(holds("R1"), holds("R2"))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("In force here, and needing an answer: R1\n", done.stdout)
        self.assertNotIn("not checked", done.stdout)

    def test_what_cannot_be_read_is_not_a_pass(self):
        answers = holds("R1"), holds("R2")
        def refused(done, text):
            self.assertEqual((done.returncode, done.stdout), (2, ""))
            self.assertIn(text, done.stderr)
        refused(self.lint(*answers, env={"PATH": PLAIN}), "`rulebook` is not on PATH")
        refused(self.lint(*answers, head="HEAD"), "not a commit")
        review = self.dir / "review.json"
        for text in ("", "{}", '{"rules": []}', '{"read": true, "rules": null}', '{"read": false, "rules": []}'):
            review.write_text(text)
            refused(self.lint(*answers), "gave an answer this can't read")
        (self.dir / "fail").touch()
        refused(self.lint(*answers), "the store is locked")
        (self.dir / "fail").unlink()
        self.active(review=["R1"])
        refused(self.run_it(LINT, self.dir / "none.json", "--repo", "acme/web", "--head", HEAD,
                            "--stage", "review"), "can't read")
        (self.dir / "list.json").write_text("[]")
        refused(self.run_it(LINT, self.dir / "list.json", "--repo", "acme/web", "--head", HEAD,
                            "--stage", "review"), "not a rule pass record")


class Ledger(Case):
    def setUp(self):
        super().setUp()
        self.inst = self.dir / "home/one"
        (self.inst / "runtime/ledger").mkdir(parents=True)
        (self.inst / "config.json").write_text(json.dumps({"linear": {
            "label_group_id": "g", "labels": {"done": {"id": "l1", "name": "Done"}}}}))

    def put(self, key, *fields, **env):
        return self.run_it(DISPATCHER, "--instance", self.inst, "ledger", "put", key, *fields, **env)

    def entry(self, key):
        return json.loads((self.inst / f"runtime/ledger/{key}.json").read_text())

    def working(self, key="gh-web-7", mode="review", **more):
        done = self.put(key, f"mode={mode}", "status=active", "repo=acme/web",
                        *(f"{k}={v}" for k, v in more.items()))
        self.assertEqual(done.returncode, 0, done.stderr)

    def refused(self, done, text, key="gh-web-7", status="active"):
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(text, done.stderr)
        self.assertEqual(self.entry(key)["status"], status)

    def test_a_review_is_not_ready_without_a_record(self):
        self.working()
        self.refused(self.put("gh-web-7", "status=done", f"head_sha={HEAD}"), "Add rules=<the rule pass record>")

    def test_a_review_is_not_ready_while_a_rule_has_no_answer(self):
        self.working()
        done = self.put("gh-web-7", "status=done", f"head_sha={HEAD}", f"rules={self.record(holds('R1'))}")
        self.refused(done, "the rule pass is not complete")
        self.assertIn("R2: no answer", done.stdout)

    def test_a_complete_record_reports_it_and_leaves_rule_numbers_only(self):
        self.working()
        record = self.record(broken("R1", **SET_ASIDE), holds("R2"))
        done = self.put("gh-web-7", "status=done", f"head_sha={HEAD}", f"rules={record}")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("R1 set aside: the first list is read only", done.stdout)
        entry = self.entry("gh-web-7")
        self.assertEqual(entry["status"], "done")
        self.assertEqual(entry["history"][-1]["note"],
                         "rules: 2 active rules answered by fresh session; set aside: R1")
        self.assertNotIn("rules", entry)
        self.assertNotIn("read only", json.dumps(entry))

    def test_an_implementation_answers_build_and_integrate(self):
        self.working("EX-5", "implement")
        fields = ["status=done", f"head_sha={HEAD}", "pr_url=https://github.com/acme/web/pull/9"]
        self.refused(self.put("EX-5", *fields, f"rules={self.record(holds('R1'), holds('R2'))}"),
                     "the rule pass is not complete", "EX-5")
        done = self.put("EX-5", *fields, f"rules={self.record(holds('R1'), holds('R2'), holds('R8'))}")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_rulebook_that_fails_is_not_a_pass(self):
        self.working()
        (self.dir / "fail").touch()
        self.refused(self.put("gh-web-7", "status=done", f"head_sha={HEAD}",
                              f"rules={self.record(holds('R1'), holds('R2'))}"), "the store is locked")

    def test_without_rulebook_the_work_carries_on_and_says_so(self):
        self.working()
        done = self.put("gh-web-7", "status=done", f"head_sha={HEAD}", PATH=PLAIN)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("rules not checked: rulebook is not installed", done.stdout)
        self.assertIn("rulebook is not installed", self.entry("gh-web-7")["history"][-1]["note"])

    def test_an_ending_that_reports_nothing_ready_says_which(self):
        self.working()
        done = self.put("gh-web-7", "status=done", "--not-ready", "draft")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("nothing reported ready (draft)", self.entry("gh-web-7")["history"][-1]["note"])
        self.assertEqual(self.put("gh-web-7", "status=done", "--not-ready", "busy").returncode, 2)

    def test_done_again_is_checked_only_for_a_new_commit(self):
        self.working(head_sha=OLD)
        self.put("gh-web-7", "status=done", f"head_sha={HEAD}", f"rules={self.record(holds('R1'), holds('R2'))}")
        self.assertEqual(self.put("gh-web-7", "status=done", "--note", "merged").returncode, 0)
        self.assertEqual(self.put("gh-web-7", "status=done", f"head_sha={HEAD}").returncode, 0)
        self.refused(self.put("gh-web-7", "status=done", f"head_sha={FIX}"), "Add rules=", status="done")

    def test_done_without_a_check_does_not_count_as_checked(self):
        self.working(head_sha=HEAD)
        self.put("gh-web-7", "status=done", "--not-ready", "draft")
        self.refused(self.put("gh-web-7", "status=done", f"head_sha={HEAD}"), "Add rules=", status="done")
        self.refused(self.put("gh-web-7", f"rules_head={HEAD}"), "not by hand", status="done")
        self.put("gh-web-7", "status=done", "--not-ready", "closed")
        self.assertIn("(closed)", self.entry("gh-web-7")["history"][-1]["note"])

    def test_a_key_without_an_entry_is_checked_too(self):
        done = self.put("gh-web-8", "mode=review", "repo=acme/web", "status=done", f"head_sha={HEAD}")
        self.assertEqual(done.returncode, 1)
        self.assertFalse((self.inst / "runtime/ledger/gh-web-8.json").exists())

    def test_the_mode_cannot_be_changed_on_the_way_out(self):
        self.working()
        self.refused(self.put("gh-web-7", "mode=investigate", "status=done", f"head_sha={HEAD}"), "Add rules=")

    def test_other_modes_and_other_statuses_are_left_alone(self):
        self.working("EX-6", "investigate")
        self.assertEqual(self.put("EX-6", "status=done").returncode, 0)
        self.working()
        self.assertEqual(self.put("gh-web-7", "status=needs-input").returncode, 0)
        self.assertFalse((self.dir / "calls").exists())

    def test_a_record_nobody_would_check_is_refused(self):
        self.working()
        self.refused(self.put("gh-web-7", f"rules={self.record(holds('R1'))}"), "Nothing was written")
        self.refused(self.put("gh-web-7", "--not-ready", "draft"), "Nothing was written")

    def test_the_label_waits_for_the_ledger(self):
        self.working("EX-5", "implement")
        # No network: it has to refuse before it asks Linear for anything.
        done = self.run_it(DISPATCHER, "--instance", self.inst, "label", "EX-5", "done")
        self.assertEqual(done.returncode, 1)
        self.assertIn("put status=done in the ledger first", done.stderr)


unittest.main(argv=["test-rule-pass"], verbosity=1)
PY
