#!/bin/sh
# Where dispatcher.py reads Allele's sessions from (DEV-1632).
#
# Allele moved them from one `state.json` to one file per workspace, and the poller went on
# reading the old file: no sessions, no `session_blocked`, no error. Each case here builds an
# Allele folder under mktemp, with a stand-in control socket where the case needs one. Nothing
# reads or writes the developer's own ~/.allele.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
# A full template: plain `mktemp -d` ignores TMPDIR on macOS.
tmp=${TMPDIR:-/tmp}
work=$(mktemp -d "${tmp%/}/locus.XXXXXX")
trap 'rm -rf "$work"' EXIT
DISP_WORK="$work" DISP_SKILL="$root/skills/dispatcher" PYTHONDONTWRITEBYTECODE=1 \
  DISPATCHER_HOME="$work/home" python3 - <<'PY'
import contextlib, io, json, os, socket, sys, tempfile, threading, unittest
from pathlib import Path

for name in ("DISPATCHER_INSTANCE", "DISPATCHER_RUNTIME"):
    os.environ.pop(name, None)
sys.path.insert(0, os.environ["DISP_SKILL"])
import dispatcher


def saved(sid, status, kind="dispatched"):
    return {"id": sid, "last_known_status": status, "origin": {"kind": kind}}


def listed(sid, state, dispatched=True):
    return {"session_id": sid, "name": sid, "state": state, "dispatched": dispatched}


class AlleleState(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=os.environ["DISP_WORK"]))
        self.allele = self.dir / "a"
        (self.dir / "runtime").mkdir()
        self.allele.mkdir()
        (self.dir / "config.json").write_text("{}")
        dispatcher._instance = self.dir
        self.cfg = {"allele": {"state_file": str(self.allele / "state.json")},
                    "limits": {"blocked_alert_after_secs": 0}}

    def old_file(self, *sessions, archived=()):
        self.write(self.allele / "state.json", sessions, archived)

    def workspace(self, name, *sessions, archived=()):
        (self.allele / "state").mkdir(exist_ok=True)
        self.write(self.allele / "state" / f"{name}.json", sessions, archived)

    def write(self, path, sessions, archived):
        path.write_text(json.dumps({"sessions": list(sessions),
                                    "archived_sessions": [{"id": a} for a in archived]}))

    def answers(self, reply):
        """A control socket giving this reply to `sessions_list` and none it knows to the rest."""
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.allele / "control.sock"))
        server.listen(8)
        self.addCleanup(server.close)

        def serve():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn:
                    asked = json.loads(conn.makefile("r").readline())
                    said = reply if asked["op"] == "sessions_list" else {
                        "result": "error", "code": "session_not_found", "message": "no session"}
                    conn.sendall((json.dumps(said) + "\n").encode())
        threading.Thread(target=serve, daemon=True).start()

    def lists(self, *sessions):
        self.answers({"result": "sessions", "sessions": list(sessions)})

    def events(self, *tracked, status="active"):
        ledger = {sid: {"session_id": sid, "status": status, "mode": "implement"}
                  for sid in tracked}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            dispatcher.Poller().liveness(self.cfg, ledger, False)
        return [(e["event"], e["session_id"])
                for e in map(json.loads, out.getvalue().splitlines())]

    def status(self, sid):
        return (dispatcher.allele_state(self.cfg)[0].get(sid) or {}).get("last_known_status")

    # ---- the report: sessions held only in per-workspace files
    def test_a_blocked_worker_is_reported(self):
        self.old_file()
        self.workspace("one", saved("s1", "AwaitingInput"))
        self.assertEqual(self.events("s1"), [("session_blocked", "s1")])

    def test_a_suspended_worker_is_reported(self):
        self.old_file()
        self.workspace("one", saved("other", "Idle"))
        self.workspace("two", saved("s1", "Suspended"))
        self.assertEqual(self.events("s1"), [("session_suspended", "s1")])

    # ---- the socket decides where it can answer
    def test_the_socket_beats_a_file_that_lags(self):
        self.workspace("one", saved("s1", "Running"), saved("s2", "AwaitingInput"))
        self.lists(listed("s1", "awaiting_input"), listed("s2", "running"))
        self.assertEqual(self.events("s1", "s2"), [("session_blocked", "s1")])

    def test_the_socket_is_enough_without_any_file(self):
        self.lists(listed("s1", "suspended"))
        self.assertEqual(self.events("s1"), [("session_suspended", "s1")])

    def test_a_session_gone_from_an_open_workspace_is_lost(self):
        self.workspace("one", saved("s1", "Running"), saved("s2", "Running"))
        self.lists(listed("s2", "running"))
        self.assertEqual(self.events("s1", "s2"), [("session_lost", "s1")])

    def test_a_session_in_a_closed_workspace_is_suspended_not_lost_or_blocked(self):
        self.workspace("open", saved("s2", "Running"))
        self.workspace("closed", saved("s1", "AwaitingInput"))
        self.lists(listed("s2", "running"))
        self.assertEqual(self.events("s1"), [("session_suspended", "s1")])

    def test_a_socket_that_cannot_list_leaves_it_to_the_files(self):
        for reply in ({"result": "error", "code": "bad_request"}, {"result": "sessions"},
                      {"result": "sessions", "sessions": [{"name": "no id"}]}, ["odd"]):
            with self.subTest(reply=reply):
                self.setUp()
                self.workspace("one", saved("s1", "AwaitingInput"))
                self.answers(reply)
                self.assertEqual(self.status("s1"), "AwaitingInput")

    # ---- an older Allele
    def test_an_older_allele_with_one_file_still_works(self):
        self.old_file(saved("s1", "AwaitingInput"), saved("s2", "Suspended"))
        self.assertEqual(self.events("s1", "s2"),
                         [("session_blocked", "s1"), ("session_suspended", "s2")])

    def test_an_older_allele_with_a_socket_has_no_closed_workspaces(self):
        self.old_file(saved("s1", "Running"))
        self.lists()
        self.assertEqual(self.events("s1"), [("session_lost", "s1")])

    def test_the_old_file_is_ignored_once_there_are_workspace_files(self):
        self.old_file(saved("s1", "Running"), archived=["a1"])
        self.workspace("one", saved("s2", "Running"), archived=["a2"])
        live, archived = dispatcher.allele_state(self.cfg)
        self.assertEqual((set(live), archived), ({"s2"}, {"a1", "a2"}))

    # ---- nothing readable is said, never read as "no sessions"
    def test_nothing_to_read_raises(self):
        with self.assertRaisesRegex(RuntimeError, "state"):
            self.events("s1")

    def test_one_unreadable_workspace_raises_when_there_is_no_socket(self):
        self.workspace("one", saved("s2", "Running"))
        for text in ("{half", "[]", '{"other": 1}'):
            (self.allele / "state" / "two.json").write_text(text)
            with self.subTest(text=text), self.assertRaisesRegex(RuntimeError, "two.json"):
                self.events("s1")

    def test_an_unreadable_workspace_does_not_matter_when_the_socket_answers(self):
        self.workspace("one")
        (self.allele / "state" / "one.json").write_text("{half")
        self.lists(listed("s1", "awaiting_input"))
        self.assertEqual(self.events("s1"), [("session_blocked", "s1")])

    def test_the_poller_says_so_and_goes_on(self):
        poller, out = dispatcher.Poller(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                poller.liveness(self.cfg, {}, False)
            except Exception as exc:
                poller.error("liveness", exc)
        event = json.loads(out.getvalue())
        self.assertEqual((event["event"], event["section"]), ("error", "liveness"))

    # ---- the other readers
    def test_dispatched_sessions_are_counted_from_either_source(self):
        self.workspace("one", saved("s1", "Idle"), saved("s2", "Idle", kind="human"))
        count = lambda: dispatcher.allele_dispatched(dispatcher.allele_state(self.cfg)[0])
        self.assertEqual(count(), 1)
        self.lists(listed("s1", "idle"), listed("s2", "idle", False), listed("s3", "idle"))
        self.assertEqual(count(), 2)


unittest.main(argv=["allele-state"], verbosity=1)
PY
