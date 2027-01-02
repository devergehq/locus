#!/bin/sh
# `take` and `release`: two dispatchers never start the same review (DEV-2003).
#
# Two made-up Macs, each with a home folder, a dispatcher instance and an Allele of its own, share
# one stand-in Review Desk. The commands run as SKILL.md has them run. No network and no real store.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
DISP="$root/skills/dispatcher/dispatcher.py" exec python3 - <<'PY'
import json, os, pathlib, socket, subprocess, sys, tempfile, threading, time, unittest

DISP = os.environ["DISP"]

# What `review take`, `release` and `show` of Review Desk's several-macs branch (0fc2dd1) answer.
DESK = r'''#!/usr/bin/env python3
import fcntl, json, os, sys, time
at, mac, workspace = os.environ["DESK"], os.environ["MAC"], os.environ["WORKSPACE"]
argv = sys.argv[1:]
opt = lambda name: next((argv[i + 1] for i, a in enumerate(argv) if a == name), None)
def end(code, doc):
    print(json.dumps(doc)); sys.exit(code)
def refuse(code, message):
    end(1, {"error": {"code": code, "message": message, "kind": "refused"}})
def killed():
    """The test kills the program that called this. It started it, so nothing else can be hit."""
    parent = os.getppid()
    open(at + ".kill", "w").close()
    for _ in range(200):
        if os.getppid() != parent:
            sys.exit(1)
        time.sleep(0.05)
    sys.exit(1)
lock = open(at + ".lock", "w"); fcntl.flock(lock, fcntl.LOCK_EX)
desk = json.load(open(at))
def save():
    json.dump(desk, open(at, "w"))
desk["calls"].append([mac, *argv]); save()
mode = desk["mode"].get(argv[1], "")
if "--help" in argv:
    if desk["mode"].get("help") == "old":
        sys.stderr.write("error: unrecognized subcommand 'take'\n"); sys.exit(1)
    if desk["mode"].get("help") == "broken":
        sys.exit(2)
    print("Usage: review-desk review take [OPTIONS]"); sys.exit(0)
if mode == "unreachable":
    end(69, {"error": "Tower cannot be reached. Nothing was done."})
if mode == "broken":
    end(2, {"error": {"code": "cannot_open_database", "message": "scripted", "kind": "broken"}})
review = desk["review"]
if argv[0] == "work":
    # Another pull request of the repository always waits for its ticket.
    end(0, {"work": [{"kind": "nits_to_ticket", "review_id": 99, "pr": 8},
                     {"kind": desk.get("work") or "draft_sent_back", "review_id": review["id"], "pr": 7}]})
def taken():
    t = review["taken"]
    return t and {**t, "same_mac": t["mac"] == mac}
shown = lambda: {k: review[k] for k in ("id", "session_id", "head_sha")}
if argv[1] == "show":
    on = review["session_mac"]
    end(0, {"review": shown(), "taken": taken(),
            **({"session_on": {"mac_name": on, "same_mac": on == mac}} if on else {})})
if argv[1] == "release":
    t = taken()
    if t and not t["same_mac"]:
        refuse("taken_elsewhere", "taken on " + t["mac_name"])
    review["taken"] = None; save()
    if mode == "lost":
        sys.exit(76)
    end(0, {"outcome": "released" if t else "not_taken", "review_id": review["id"]})
if mode == "killed-before":
    killed()
if opt("--head") != review["head_sha"]:
    refuse("old_head", "the pull request has moved on")
t = taken()
if t and not (t["same_mac"] and t["workspace"] == workspace):
    end(1, {"error": {"code": "held", "message": "taken on " + t["mac_name"], "kind": "refused"},
            "outcome": "held", "taken": t, "review": shown()})
outcome = "already_yours" if t else "taken"
if not t:
    if review["posted"]:
        refuse("already_posted", "the review of this commit is posted")
    desk["takings"] += 1
    review["taken"] = {"id": desk["takings"], "mac": mac, "mac_name": mac, "workspace": workspace}
    save()
if mode == "lost":
    sys.exit(76)
if mode == "killed-after":
    killed()
if mode == "half":
    end(0, {"outcome": outcome, "taken": taken(), "review": shown()})
end(0, {"outcome": outcome, "taken": taken(), "review": shown(), "started": review["started"]})
'''


class Mac:
    """One Mac: a home folder, an instance, a workspace, and an Allele that lists `sessions`."""

    def __init__(self, case, name):
        self.name, self.case, self.workspace = name, case, "ws-" + name
        self.home = case.dir / name
        self.inst = self.home / "inst"
        (self.inst / "runtime" / "ledger").mkdir(parents=True)
        (self.home / ".millryte").mkdir()
        self.config({})
        self.sessions, self.appears = {}, {}
        self.allele()
        self.claim()

    def config(self, desk):
        (self.inst / "config.json").write_text(json.dumps({
            "review_desk": {"command": str(self.case.dir / "review-desk"), **desk},
            "allele": {"state_file": str(self.home / "state.json"),
                       "control_socket": str(self.case.dir / (self.name + ".sock"))}}))

    def role(self, **said):
        (self.home / ".millryte" / "mac.json").write_text(json.dumps({"format": 1, **said}))

    def allele(self):
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(self.case.dir / (self.name + ".sock")))
        self.server.listen(8)
        self.case.addCleanup(self.server.close)

        def serve():
            while True:
                try:
                    conn, _ = self.server.accept()
                except OSError:
                    return
                with conn:
                    asked = json.loads(conn.makefile("r").readline())
                    conn.sendall((json.dumps(self.answer(asked)) + "\n").encode())
        threading.Thread(target=serve, daemon=True).start()

    def answer(self, asked):
        if self.sessions is None:
            return {"result": "error", "code": "internal", "message": "scripted"}
        if asked["op"] == "sessions_list":
            listed = [{"session_id": i, "name": n, "state": s, "dispatched": True}
                      for i, (n, s) in self.sessions.items()]
            self.sessions.update(self.appears)   # just after this reading
            return {"result": "sessions", "sessions": listed}
        name, state = self.sessions.get(asked["session_id"], (None, None))
        if not state:
            return {"result": "error", "code": "session_not_found", "message": "none"}
        return {"result": "status", "session": {"state": state}}

    def command(self, *args):
        env = {**os.environ, "HOME": str(self.home), "DESK": str(self.case.desk_file),
               "MAC": self.name, "WORKSPACE": self.workspace}
        return [sys.executable, DISP, "--instance", str(self.inst), *args], env

    def run(self, *args):
        argv, env = self.command(*args)
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)

    def ask(self, *args):
        done = self.run(*args)
        self.case.assertTrue(done.stdout, done.stderr)
        answer = json.loads(done.stdout)
        self.case.assertEqual(done.returncode == 0, answer["verdict"] in ("start", "released"))
        return answer

    def put(self, *fields):
        done = self.run("ledger", "put", "gh-web-7", *fields)
        self.case.assertEqual(done.returncode, 0, done.stderr)

    def claim(self):
        self.put("mode=review", "status=claimed", "repo=acme/web", "number=7", "head_sha=aaa1111",
                 "title=-a title", "--by", "dispatcher")

    def take(self, *more):
        return self.ask("take", "gh-web-7", *more)

    def later(self):
        """The last start was ten minutes ago, and the review is claimed again."""
        if self.entry().get("desk_start_at"):
            self.put("desk_start_at=%d" % (time.time() - 600))
        self.claim()

    def release(self):
        return self.ask("release", "gh-web-7")

    def entry(self):
        return json.loads((self.inst / "runtime/ledger/gh-web-7.json").read_text())

    def starts(self, sid):
        """What the dispatcher does after `start`: a session, and its id in the ledger."""
        self.sessions[sid] = ("Review #7 acme/web", "running")
        self.put("status=active", "session_id=" + sid)


class Take(unittest.TestCase):
    def setUp(self):
        # A short path: a socket's may not be longer than about 100 characters.
        tmp = tempfile.TemporaryDirectory(prefix="t", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.desk_file = self.dir / "desk.json"
        self.desk(mode={}, calls=[], takings=0, review={
            "id": 13, "head_sha": "aaa1111", "taken": None, "started": False, "posted": False,
            "session_id": None, "session_mac": None})
        exe = self.dir / "review-desk"
        exe.write_text(DESK)
        exe.chmod(0o755)
        self.laptop, self.tower = Mac(self, "Laptop"), Mac(self, "Tower")
        self.laptop.role(role="joined", records={"name": "Tower"}, macs=[])
        self.tower.role(role="records", macs=[{"name": "Laptop"}])

    def desk(self, **new):
        now = json.loads(self.desk_file.read_text()) if self.desk_file.exists() else {}
        now.update({k: v for k, v in new.items() if k in ("mode", "calls", "takings", "work")})
        now["review"] = {**now.get("review", {}), **new.get("review", {})}
        self.desk_file.write_text(json.dumps(now))
        return now

    def alone(self, mac):
        (mac.home / ".millryte" / "mac.json").unlink()

    def calls(self, what):
        return sum(1 for c in self.desk()["calls"] if c[2] == what and "--help" not in c)

    def holder(self):
        taken = self.desk()["review"]["taken"]
        return taken and taken["mac"]

    # ---- two Macs
    def test_of_two_macs_at_the_same_moment_one_starts(self):
        running = [subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, text=True)
                   for argv, env in (m.command("take", "gh-web-7")
                                     for m in (self.laptop, self.tower))]
        answers = [json.loads(p.communicate(timeout=60)[0]) for p in running]
        self.assertEqual(sorted(a["verdict"] for a in answers), ["elsewhere", "start"])
        lost = next(a for a in answers if a["verdict"] == "elsewhere")
        self.assertEqual(lost["taken_by"], self.holder())

    def test_the_second_one_writes_down_which_mac_has_it(self):
        self.assertEqual(self.laptop.take()["verdict"], "start")
        self.assertEqual(self.laptop.entry()["status"], "claimed")
        self.assertEqual(self.tower.take()["taken_by"], "Laptop")
        entry = self.tower.entry()
        self.assertEqual((entry["status"], entry["taken_by"]), ("elsewhere", "Laptop"))

    def test_a_session_that_could_not_be_made_frees_the_review_for_the_other(self):
        self.laptop.take()
        self.assertEqual(self.laptop.release()["verdict"], "released")
        self.assertEqual(self.laptop.entry()["status"], "queued")
        self.assertEqual(self.tower.take()["verdict"], "start")

    def test_a_create_that_failed_without_an_answer_and_made_a_session_keeps_it(self):
        self.laptop.sessions = {"old": ("Review #7 acme/web", "done"), "other": ("Review #70 acme/web", "running")}
        self.laptop.take()
        self.laptop.sessions["made"] = ("Review #7 acme/web", "running")
        said = self.laptop.release()
        self.assertEqual((said["verdict"], self.laptop.entry()["session_id"]), ("kept", "made"))
        self.assertEqual(self.holder(), "Laptop")

    def test_when_allele_cannot_say_whether_a_session_was_made_it_is_kept(self):
        self.laptop.take()
        self.laptop.sessions = None
        self.assertEqual(self.laptop.release()["verdict"], "kept")
        self.assertEqual(self.holder(), "Laptop")
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "ask")
        self.assertEqual(self.laptop.take_again_after_a_yes(), "start")

    def test_a_review_that_a_session_worked_on_is_not_released(self):
        self.laptop.take()
        self.laptop.starts("s1")
        self.desk(review={"posted": True})
        self.laptop.claim()
        self.assertEqual(self.laptop.release()["verdict"], "kept")
        self.assertEqual((self.holder(), self.calls("release")), ("Laptop", 0))

    def test_a_replacement_that_could_not_be_made_leaves_it_with_this_mac(self):
        self.laptop.take()
        self.laptop.starts("s1")
        self.desk(review={"started": True, "session_id": "s1", "session_mac": "Laptop"})
        del self.laptop.sessions["s1"]
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "start")
        self.assertEqual(self.laptop.entry()["review_desk_id"], 13)
        self.assertEqual(self.laptop.release()["verdict"], "kept")
        self.assertEqual((self.holder(), self.calls("release")), ("Laptop", 0))
        # Not `active` with the session that is dead.
        self.assertEqual(self.laptop.entry()["status"], "queued")

    # ---- answers that are lost
    def test_a_lost_answer_starts_nothing_and_releases_nothing(self):
        self.desk(mode={"take": "lost"})
        self.assertEqual(self.laptop.take()["verdict"], "no-start")
        self.assertEqual((self.holder(), self.calls("release")), ("Laptop", 0))
        self.desk(mode={})
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "start")   # `already_yours`
        self.assertEqual(self.desk()["takings"], 1)

    def killed(self, mode):
        self.desk(mode={"take": mode})
        argv, env = self.laptop.command("take", "gh-web-7")
        flag = pathlib.Path(str(self.desk_file) + ".kill")
        flag.unlink(missing_ok=True)
        with subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL) as running:
            for _ in range(400):
                if flag.exists():
                    break
                time.sleep(0.05)
            running.kill()
        self.assertTrue(flag.exists(), "it was killed too early")
        self.assertEqual(running.returncode, -9)
        self.assertEqual(self.laptop.entry()["status"], "claimed")
        self.desk(mode={})

    def test_killed_after_the_taking_and_back_in_a_new_workspace_asks(self):
        self.killed("killed-after")
        self.laptop.workspace = "ws-new"
        said = self.laptop.take()
        self.assertEqual((said["verdict"], said["ask_about"], said["status"]),
                         ("ask", "unknown", "queued"))
        self.assertIn("ws-Laptop", said["why"])
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "ask")   # still, without a yes
        self.laptop.claim()
        self.assertEqual(self.laptop.take("--instead-of", "unknown")["verdict"], "start")
        self.assertEqual(self.desk()["takings"], 1)

    def test_a_lost_answer_and_back_in_a_new_workspace_asks(self):
        self.desk(mode={"take": "lost"})
        self.laptop.take()
        self.desk(mode={})
        self.laptop.workspace = "ws-new"
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "ask")

    def test_killed_before_the_call_takes_as_if_new(self):
        self.killed("killed-before")
        self.assertIsNone(self.holder())
        self.laptop.workspace = "ws-new"
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_killed_after_the_taking_in_the_same_workspace_starts(self):
        self.killed("killed-after")
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_a_call_that_did_nothing_leaves_no_mark(self):
        self.desk(mode={"take": "unreachable"})
        self.laptop.take()
        self.assertFalse(self.laptop.entry()["desk_unclear"])
        self.desk(mode={}, review={"taken": {"id": 9, "mac": "Laptop", "mac_name": "Laptop",
                                             "workspace": "ws-else"}})
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "elsewhere")

    def test_a_call_that_did_nothing_keeps_an_earlier_mark(self):
        self.killed("killed-after")
        self.desk(mode={"take": "unreachable"})
        self.laptop.take()
        self.desk(mode={})
        self.laptop.workspace = "ws-new"
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "ask")

    def test_a_marked_review_on_the_other_mac_is_elsewhere(self):
        self.killed("killed-before")
        self.tower.take()
        self.assertEqual(self.laptop.take()["taken_by"], "Tower")

    def test_a_lost_answer_after_a_start_does_not_hide_the_session(self):
        self.laptop.take()
        self.laptop.sessions["made"] = ("Review #7 acme/web", "running")   # not in the ledger
        self.laptop.claim()
        self.desk(mode={"take": "lost"})
        self.laptop.take()
        self.desk(mode={})
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["session_id"], "made")

    def stopped_after_the_create(self, seconds_ago):
        """`start` was given and the create sent, and the session is not in the ledger."""
        self.assertEqual(self.laptop.take()["verdict"], "start")
        self.laptop.put("desk_start_at=%d" % (time.time() - seconds_ago))
        self.laptop.claim()

    def test_stopped_after_the_create_and_allele_shows_the_session(self):
        for workspace in ("ws-Laptop", "ws-new"):
            with self.subTest(workspace):
                self.setUp()
                self.stopped_after_the_create(600)
                self.laptop.sessions["made"] = ("Review #7 acme/web", "running")
                self.laptop.workspace = workspace
                said = self.laptop.take()
                self.assertEqual((said["verdict"], said["session_id"]), ("session-there", "made"))

    def test_stopped_after_the_create_and_allele_cannot_say(self):
        self.stopped_after_the_create(600)
        self.laptop.sessions = None
        self.assertEqual(self.laptop.take()["verdict"], "ask")

    def test_stopped_after_the_create_and_the_list_may_be_behind(self):
        self.stopped_after_the_create(5)
        self.assertEqual(self.laptop.take()["verdict"], "ask")

    def test_stopped_after_the_create_and_none_was_made(self):
        self.stopped_after_the_create(600)
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_a_start_without_a_taking_is_looked_up_when_review_desk_is_back(self):
        self.alone(self.laptop)
        self.desk(mode={"take": "broken"})
        self.stopped_after_the_create(600)
        self.laptop.sessions["made"] = ("Review #7 acme/web", "running")
        self.desk(mode={})
        self.assertEqual(self.laptop.take()["session_id"], "made")

    def test_a_session_that_comes_up_after_a_release_is_seen(self):
        for mode, verdict in (("unreachable", "kept"), ("", "released")):
            with self.subTest(verdict):
                self.setUp()
                self.laptop.take()
                self.desk(mode={"release": mode})
                self.assertEqual(self.laptop.release()["verdict"], verdict)
                self.laptop.sessions["late"] = ("Review #7 acme/web", "running")
                self.desk(mode={})
                self.laptop.claim()
                said = self.laptop.take()
                self.assertEqual((said["verdict"], said["session_id"]), ("session-there", "late"))

    def test_a_session_is_seen_after_the_user_released_the_review(self):
        self.stopped_after_the_create(600)
        self.laptop.sessions["made"] = ("Review #7 acme/web", "running")
        self.desk(review={"taken": None})
        self.assertEqual(self.laptop.take()["session_id"], "made")
        self.assertEqual(self.desk()["takings"], 2)

    def test_a_taking_the_ledger_does_not_know_asks_also_after_an_older_start(self):
        self.stopped_after_the_create(600)
        self.desk(review={"taken": {"id": 9, "mac": "Laptop", "mac_name": "Laptop",
                                    "workspace": "ws-Laptop"}})
        self.assertEqual(self.laptop.take()["verdict"], "ask")

    def test_one_mac_alone_a_lost_answer_a_start_and_two_kills(self):
        self.alone(self.laptop)
        self.desk(mode={"take": "lost"})
        self.stopped_after_the_create(600)
        self.killed("killed-before")
        self.laptop.sessions["made"] = ("Review #7 acme/web", "running")
        self.assertEqual(self.laptop.take()["session_id"], "made")

    def test_every_way_to_a_start_looks_at_the_list(self):
        self.alone(self.laptop)
        self.laptop.sessions["hand"] = ("Review #7 acme/web", "running")
        self.desk(work="nits_to_ticket")
        for way in ("off", "old", "broken", "lost", "ticket", "taken"):
            with self.subTest(way):
                self.laptop.config({"mode": "off"} if way == "off" else {})
                self.desk(mode={"help": "old"} if way == "old" else
                          {"take": way} if way in ("broken", "lost") else {})
                self.laptop.claim()
                said = self.laptop.take(*["--not-taken"] * (way == "ticket"))
                self.assertEqual((said["verdict"], said["ask_about"]), ("ask", "hand"))
        self.laptop.claim()
        self.assertEqual(self.laptop.take("--instead-of", "hand")["verdict"], "start")
        # The yes holds for the next attempt as well.
        self.laptop.release()
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_one_mac_alone_whose_allele_cannot_be_read_starts_as_before(self):
        self.alone(self.laptop)
        self.laptop.sessions = None
        self.desk(review={"started": True, "session_id": "s0", "session_mac": "Laptop"})
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_a_yes_about_a_live_session_starts_beside_it(self):
        self.laptop.sessions["hand"] = ("my own", "running")
        self.desk(review={"started": True, "session_id": "hand", "session_mac": "Laptop"})
        self.assertEqual(self.laptop.take("--instead-of", "hand")["verdict"], "start")

    def test_the_session_a_start_replaced_does_not_come_back(self):
        self.laptop.take()
        self.laptop.starts("s1")
        self.laptop.sessions["s1"] = ("my own", "running")
        self.laptop.claim()
        self.assertEqual(self.laptop.take("--instead-of", "s1")["verdict"], "start")
        self.laptop.release()   # its create failed
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_a_session_that_is_gone_does_not_count(self):
        self.laptop.sessions["old"] = ("Review #7 acme/web", "suspended")
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_the_ticket_is_started_without_taking_the_review(self):
        self.laptop.take()
        self.laptop.starts("s1")
        self.laptop.put("status=done", "--not-ready", "closed")
        self.desk(review={"posted": True, "started": True}, work="nits_to_ticket")
        self.laptop.claim()
        before = self.calls("take")
        self.assertEqual(self.laptop.take("--not-taken")["verdict"], "start")
        self.assertEqual(self.calls("take"), before)
        self.assertEqual(self.laptop.entry()["desk_taking"], 1)
        # And a failed create does not release the finished review.
        self.laptop.release()
        self.assertEqual((self.holder(), self.calls("release")), ("Laptop", 0))

    def test_an_ordinary_review_is_never_started_untaken(self):
        for work, mode in ((None, {}), ("brief_settled", {}), ("draft_approved", {}),
                           ("nits_to_ticket", {"list": "broken"})):
            with self.subTest(work=work, mode=mode):
                self.desk(work=work, mode=mode)
                self.laptop.claim()
                self.assertEqual(self.laptop.take("--not-taken")["verdict"], "no-start")
        self.assertEqual(self.calls("take"), 0)

    def test_a_done_session_on_this_very_round_still_counts(self):
        self.laptop.take()
        self.laptop.starts("s1")
        self.laptop.put("status=done", "--not-ready", "closed")
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["session_id"], "s1")

    def test_a_session_that_appears_while_a_start_is_judged_is_found_later(self):
        self.laptop.appears = {"late": ("Review #7 acme/web", "running")}
        self.assertEqual(self.laptop.take()["verdict"], "start")
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["session_id"], "late")

    def test_after_a_crash_the_session_that_is_found_keeps_the_taking(self):
        self.stopped_after_the_create(600)
        self.killed("killed-after")
        self.laptop.workspace = "ws-new"
        self.laptop.sessions["made"] = ("Review #7 acme/web", "running")
        self.assertEqual(self.laptop.take()["session_id"], "made")
        self.assertEqual(self.laptop.entry()["desk_taking"], 1)

    def test_a_yes_that_waits_for_a_place_is_kept(self):
        self.desk(review={"started": True})
        self.laptop.take()
        self.laptop.put("desk_yes=true")
        self.assertEqual(self.laptop.entry()["desk_asked"]["about"], "unknown")
        self.assertIn("YES", self.laptop.run("ledger", "list").stdout)
        self.laptop.claim()
        self.assertEqual(self.laptop.take("--instead-of", "unknown")["verdict"], "start")
        self.assertIsNone(self.laptop.entry()["desk_yes"])

    def test_a_new_round_after_a_finished_one_starts(self):
        self.laptop.take()
        self.laptop.starts("s1")   # and it is still in Allele's list, waiting
        self.laptop.put("status=done", "--not-ready", "closed")
        self.desk(review={"id": 14, "head_sha": "bbb2222", "taken": None})
        self.laptop.claim()
        self.laptop.put("head_sha=bbb2222")
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_an_answer_with_a_part_missing_is_not_known(self):
        self.desk(mode={"take": "half"})
        self.assertEqual(self.laptop.take()["verdict"], "no-start")
        self.assertTrue(self.laptop.entry()["desk_unclear"])

    def test_after_a_release_that_did_nothing_it_can_be_started_again(self):
        self.laptop.take()
        self.desk(mode={"release": "broken"})
        self.assertEqual(self.laptop.release()["verdict"], "kept")
        self.assertEqual(self.holder(), "Laptop")
        self.desk(mode={})
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "start")
        # Nobody has begun it, so this attempt may give it back.
        self.assertEqual(self.laptop.release()["verdict"], "released")

    def test_a_session_seen_with_no_list_from_before_is_not_certain(self):
        self.alone(self.laptop)
        self.laptop.sessions = None
        self.assertEqual(self.laptop.take()["verdict"], "start")
        self.laptop.sessions = {"some": ("Review #7 acme/web", "running")}
        said = self.laptop.release()
        self.assertEqual((said["verdict"], said["status"]), ("kept", "queued"))

    def test_the_same_number_in_another_repository_is_not_ours(self):
        self.laptop.take()
        self.laptop.sessions["api"] = ("Review #7 acme/api", "running")
        self.assertEqual(self.laptop.release()["verdict"], "released")

    def test_a_name_without_a_repository_is_not_certain(self):
        self.laptop.take()
        self.laptop.sessions["bare"] = ("Review #7", "running")
        said = self.laptop.release()
        self.assertEqual((said["verdict"], said["status"]), ("kept", "queued"))

    def test_already_yours_with_no_word_of_a_start_asks(self):
        self.desk(review={"taken": {"id": 9, "mac": "Laptop", "mac_name": "Laptop",
                                    "workspace": "ws-Laptop"}})
        self.assertEqual(self.laptop.take()["verdict"], "ask")
        self.assertEqual(self.holder(), "Laptop")

    def test_a_release_whose_answer_is_lost_can_be_taken_again(self):
        self.laptop.take()
        self.desk(mode={"release": "lost"})
        self.assertEqual(self.laptop.release()["verdict"], "kept")
        self.desk(mode={})
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "start")

    # ---- Review Desk is not there, or is old
    def test_two_macs_and_no_review_desk_start_nothing(self):
        for mode in ({"take": "unreachable"}, {"take": "broken"}, {"help": "broken"}):
            with self.subTest(mode):
                self.desk(mode=mode)
                self.laptop.claim()
                said = self.laptop.take()
                self.assertEqual((said["verdict"], self.laptop.entry()["status"]),
                                 ("no-start", "queued"))
        self.desk(mode={"take": "unreachable"})
        self.laptop.claim()
        self.assertIn("Tower cannot be reached", self.laptop.take()["why"])

    def test_two_macs_and_a_review_desk_that_cannot_take_start_nothing(self):
        self.desk(mode={"help": "old"})
        said = self.tower.take()
        self.assertEqual(said["verdict"], "no-start")
        self.assertIn("Update Review Desk", said["why"])

    def test_a_mac_on_its_own_starts_as_before_whatever_review_desk_does(self):
        for mode in ({"help": "old"}, {"help": "broken"}, {"take": "broken"}):
            with self.subTest(mode):
                self.desk(mode=mode)
                self.alone(self.laptop) if self.laptop.home.joinpath(
                    ".millryte/mac.json").exists() else None
                self.laptop.later()
                self.assertEqual(self.laptop.take()["verdict"], "start")
        self.laptop.config({"command": "/nowhere/review-desk"})
        self.laptop.later()
        self.assertEqual(self.laptop.take()["verdict"], "start")
        self.laptop.config({"mode": "off"})
        self.laptop.later()
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_a_mac_that_has_left_the_other_one_is_on_its_own(self):
        self.desk(mode={"help": "old"})
        self.laptop.role(role="records", macs=[])
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_a_role_that_cannot_be_read_starts_nothing(self):
        self.desk(mode={"help": "old"})
        at = self.laptop.home / ".millryte" / "mac.json"
        for text in ("", "[]", '{"format":2,"role":"records","macs":[]}', '{"format":1}',
                     '{"format":1,"role":"records"}'):
            with self.subTest(text):
                at.write_text(text)
                self.laptop.claim()
                self.assertEqual(self.laptop.take()["verdict"], "no-start")
        at.unlink()
        at.symlink_to("nowhere")
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "no-start")

    # ---- somebody began it already
    def test_a_session_on_the_other_mac_is_never_asked_about_here(self):
        self.desk(review={"started": True, "session_id": "t1", "session_mac": "Tower"})
        said = self.laptop.take()
        self.assertEqual((said["verdict"], said["ask_about"], said["taken_by"]),
                         ("ask", "t1", "Tower"))
        self.assertEqual((self.holder(), self.laptop.entry()["status"]), (None, "elsewhere"))
        self.assertIn("ASKED", self.laptop.run("ledger", "list").stdout)
        self.laptop.claim()
        self.assertEqual(self.laptop.take("--instead-of", "t1")["verdict"], "start")

    def test_two_sessions_that_cannot_be_judged_are_one_question(self):
        self.laptop.take()
        self.laptop.starts("s1")
        self.desk(review={"started": True, "session_id": "s2", "session_mac": "Laptop"})
        self.laptop.sessions = None
        self.laptop.claim()
        said = self.laptop.take()
        self.assertEqual((said["verdict"], said["ask_about"]), ("ask", "unknown,s2,s1"))
        self.assertIn("s1", said["why"])
        self.assertIn("s2", said["why"])
        self.laptop.claim()
        self.assertEqual(self.laptop.take("--instead-of", said["ask_about"])["verdict"], "start")

    def test_a_question_names_the_review_and_ends_with_the_answer(self):
        self.desk(review={"started": True})
        said = self.laptop.take()
        self.assertEqual(said["review"], "acme/web#7")
        self.assertTrue(said["why"].startswith("acme/web#7: "))
        self.assertIn("ASKED", self.laptop.run("ledger", "list").stdout)
        self.laptop.put("status=skipped", "--by", "principal", "--note", "not this one")
        entry = self.laptop.entry()
        self.assertIsNone(entry["desk_asked"])
        self.assertEqual((entry["history"][-1]["note"], entry["history"][-1]["by"]),
                         ("not this one", "principal"))

    def test_a_live_session_on_this_mac_is_kept_and_none_is_started(self):
        self.laptop.sessions["hand"] = ("my own", "idle")
        self.desk(review={"started": True, "session_id": "hand", "session_mac": "Laptop"})
        said = self.laptop.take()
        self.assertEqual((said["verdict"], said["session_id"]), ("session-there", "hand"))
        self.assertEqual(self.holder(), "Laptop")

    def test_when_allele_does_not_answer_about_the_session_it_asks(self):
        self.laptop.sessions = None
        self.desk(review={"started": True, "session_id": "hand", "session_mac": "Laptop"})
        self.assertEqual(self.laptop.take()["verdict"], "ask")
        self.assertIsNone(self.holder())

    def test_a_session_made_but_not_linked_yet_counts(self):
        self.laptop.take()
        self.laptop.starts("s1")
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "session-there")

    def test_begun_without_a_session_asks(self):
        self.desk(review={"started": True})
        self.assertEqual(self.laptop.take()["ask_about"], "unknown")
        self.laptop.claim()
        self.assertEqual(self.laptop.take("--instead-of", "unknown")["verdict"], "start")

    # ---- the other answers
    def test_a_dispatcher_started_again_in_another_workspace_keeps_its_reviews(self):
        self.laptop.take()
        self.laptop.starts("s1")
        self.laptop.workspace = "ws-new"
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "session-there")
        self.laptop.sessions.clear()
        self.laptop.claim()
        self.assertEqual(self.laptop.take()["verdict"], "start")

    def test_another_dispatcher_on_the_same_mac_has_it(self):
        self.desk(review={"taken": {"id": 9, "mac": "Laptop", "mac_name": "Laptop",
                                    "workspace": "ws-else"}})
        self.assertIn("ws-else", self.laptop.take()["taken_by"])

    def test_a_posted_review_is_done_and_its_old_session_forgotten(self):
        self.laptop.put("session_id=gone")
        self.desk(review={"posted": True})
        self.assertEqual(self.laptop.take()["verdict"], "no-start")
        self.assertEqual((self.laptop.entry()["status"], self.laptop.entry()["session_id"]),
                         ("done", None))

    def test_an_old_commit_waits_for_the_next_offer(self):
        self.desk(review={"head_sha": "bbb2222"})
        self.assertEqual(self.laptop.take()["verdict"], "no-start")
        self.assertEqual(self.laptop.entry()["status"], "queued")

    def test_only_a_claimed_review_is_taken(self):
        self.laptop.put("status=active")
        done = self.laptop.run("take", "gh-web-7")
        self.assertIn("claim it first", done.stderr)
        self.assertEqual(self.desk()["calls"], [])

    def test_a_fresh_review_is_not_called_a_resumed_one(self):
        self.laptop.take()
        self.assertNotIn("review_desk_id", self.laptop.entry())


Mac.take_again_after_a_yes = lambda self: (
    self.claim(), self.take("--instead-of", "unknown")["verdict"])[1]
unittest.main(argv=["take"], verbosity=1)
PY
