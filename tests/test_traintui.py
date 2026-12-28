import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from traintui.control import Controller
from traintui.logs import MAX_LINES, WINDOW, Tail
from traintui.session import KIND, PROTOCOL, State, discover, snapshot
from traintui.ui import App, duration, fit, trend


def write(path, /, **doc):
    path.write_text(json.dumps(doc))


class Fixture(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve() / "job" / "session"
        self.attempt = self.root / "attempts" / "0001-123456abcdef"
        self.control = self.attempt / "control"
        self.control.mkdir(parents=True)
        meta = self.root / "session.json"
        write(
            meta,
            name="实验",
            architecture="PPO",
            updates=1000,
            num_envs=4,
            seed=1,
            device="cpu",
            protocol=PROTOCOL,
            kind=KIND,
        )
        write(
            self.root / "session.pin.json",
            path=str(meta),
            bytes=meta.stat().st_size,
            sha256=hashlib.sha256(meta.read_bytes()).hexdigest(),
        )
        write(self.root / "current.json", attempt=self.attempt.name)
        write(
            self.attempt / "request.json",
            root=str(self.root),
            attempt=str(self.attempt),
            token="one",
            submitted_epoch=time.time(),
            start_update=0,
            target_update=1000,
            prior_transitions=0,
            prior_active_elapsed_s=0,
        )
        write(self.control / "request.json", token="one", operation="resume", sequence=0)
        self.identity = {
            "pid": os.getpid(),
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "start_ticks": int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]),
        }
        self.data = {
            "token": "one",
            "phase": "collecting",
            "ack_sequence": 0,
            "identity": self.identity,
            "update": 10,
            "session_active_elapsed_s": 100,
        }
        write(self.control / "status.json", **self.data)

    def test_discovery_read_only(self):
        self.assertEqual(
            discover([self.root.parent.parent, self.root.parent, self.root]), [self.root]
        )
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        state = snapshot(self.root)
        self.assertEqual(state.actions, ("pause", "release"))
        self.assertEqual(state.update, 10)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*")})

    def test_wrong_token_or_broken_json(self):
        write(self.control / "request.json", token="bad", sequence=1, operation="stop")
        self.assertTrue(snapshot(self.root).error)
        (self.control / "request.json").write_bytes(b"{")
        self.assertEqual(snapshot(self.root).actions, ())

    def test_identity_reuse(self):
        self.identity["start_ticks"] += 1
        write(self.control / "status.json", **self.data)
        self.assertEqual(snapshot(self.root).phase, "interrupted")

    def test_never_follow_foreign_attempt(self):
        write(self.root / "current.json", attempt="../escape")
        self.assertIsNone(snapshot(self.root).path)
        (self.root / "current.json").write_text("{}")
        self.assertNotIn("start", snapshot(self.root).actions)

    def test_pending_stale_and_corrupt_pin(self):
        state = snapshot(self.root)
        self.assertEqual(replace(state, age=121).actions, ())
        write(self.control / "request.json", token="one", sequence=1, operation="pause")
        self.assertFalse(snapshot(self.root).actions)
        (self.root / "session.json").write_text("{}")
        self.assertTrue(snapshot(self.root).error)

    def test_wait_for_parent_exit_and_verify_identity(self):
        write(self.control / "result.json", token="one", summary={**self.data, "phase": "stopped"})
        self.assertEqual(snapshot(self.root).phase, "closing")
        write(self.attempt / "exit.json", token="one", identity={}, returncode=0)
        self.assertEqual(snapshot(self.root).phase, "failed")
        write(self.attempt / "exit.json", token="one", identity=self.identity, returncode=0)
        self.assertEqual(snapshot(self.root).actions, ("resume",))

    @patch("traintui.control.subprocess.Popen")
    def test_read_only_and_state_change_never_spawn(self, popen):
        state = snapshot(self.root)
        ctl = Controller(["unused"], True)
        with self.assertRaises(ValueError):
            ctl.ask(state, "pause")
        ctl.readonly = False
        ctl.ask(state, "release")
        write(self.control / "request.json", token="one", sequence=1, operation="stop")
        with self.assertRaises(ValueError):
            ctl.confirm(self.root)
        popen.assert_not_called()

    @patch("traintui.control.subprocess.Popen")
    def test_cancel_timeout_and_log_keys(self, popen):
        state = snapshot(self.root)
        ctl = Controller(["unused"], False)
        app = App([self.root], [state], 2, ctl)
        app.screen = SimpleNamespace(w=80, h=24)
        app.key("p")
        self.assertTrue(ctl.pending)
        app.key("n")
        self.assertIsNone(ctl.pending)
        app.key("f")
        ctl.pending = replace(ctl.pending, deadline=0)
        with self.assertRaises(ValueError):
            app.key("y")
        for key in "lpyfyry":
            app.key(key)
        popen.assert_not_called()

    def test_release_error_inside_zero_exit(self):
        response = {
            "release": {"level": "error", "message": "bad checkpoint"},
            "phase": "paused",
            "active": True,
        }
        ctl = Controller([sys.executable, "-c", f"print({json.dumps(response)!r})"], False)
        ctl.ask(snapshot(self.root), "release")
        ctl.confirm(self.root)
        ctl.job.wait(timeout=5)
        ok, message = ctl.poll()
        self.assertFalse(ok)
        self.assertIn("bad checkpoint", message)

    def test_cold_start_confirmation(self):
        ctl = Controller(["unused"], False)
        ctl.cold = self.root, self.attempt.name
        state = snapshot(self.root)
        self.assertIsNone(ctl.observe([replace(state, phase="starting")]))
        self.assertTrue(ctl.observe([state])[0])
        self.assertIsNone(ctl.cold)


class Logs(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "worker.log"
        self.tail = Tail()

    def test_split_unicode_ansi_rotation_and_truncate(self):
        self.path.write_bytes(b"\x1b[31mMean reward: -1.75\x1b[0m\n" + "测".encode()[:2])
        self.tail.poll(self.path)
        with self.path.open("ab") as f:
            f.write("测".encode()[2:] + b"\n")
        self.tail.poll(self.path)
        self.tail.poll(self.path)
        self.assertEqual(self.tail.view(), ["Mean reward: -1.75", "测"])
        self.assertEqual(self.tail.view("REWARD"), ["Mean reward: -1.75"])
        self.path.write_text("x\n")
        self.tail.poll(self.path)
        self.assertEqual(self.tail.view(), ["x"])
        self.path.rename(self.path.with_suffix(".old"))
        self.path.write_text("new\n")
        self.tail.poll(self.path)
        self.assertEqual(self.tail.view(), ["new"])
        self.assertFalse(self.tail.series)

    def test_symlink_and_missing_log(self):
        self.tail.poll(self.path)
        self.assertTrue(self.tail.error)
        self.path.symlink_to("/dev/null")
        self.tail.poll(self.path)
        self.assertTrue(self.tail.error)

    def test_bounded_large_log(self):
        with self.path.open("wb") as f:
            f.seek(2**32)
            f.write(b"\n" + b"ok\n" * 20000)
        self.tail.poll(self.path)
        self.assertTrue(self.tail.skipped)
        self.assertEqual(len(self.tail.lines), MAX_LINES)
        self.assertEqual(self.tail.offset, self.path.stat().st_size)
        for _ in range(4):
            with self.path.open("ab") as f:
                f.write((b"a" * 1023 + b"\n") * 500)
            self.tail.poll(self.path)
        self.assertLessEqual(self.tail.chars, 2 * WINDOW)

    def test_eta_ignores_printed_clock_and_outlier(self):
        self.path.write_text(
            "Iteration time: 1s\nIteration time: 2s\nIteration time: 500s\nETA: 00:03:20\n"
        )
        self.tail.poll(self.path)
        s = State(Path("."), "a", "collecting", update=20, target=100000)
        self.assertEqual(self.tail.estimate(s), (2, 199960, 3))
        for state in (replace(s, phase="stopped"), replace(s, phase="paused"), replace(s, age=180)):
            self.assertIsNone(self.tail.estimate(state)[1])

    def test_display(self):
        self.assertEqual(fit("中文abc", 5), "中文a")
        self.assertEqual(duration(60 * 60 * 72 + 18), "72:00:18")
        self.assertEqual(trend([0, 1, 2], 2), "▁█")
