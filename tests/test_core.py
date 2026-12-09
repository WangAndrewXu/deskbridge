import errno
import tempfile
import time
import unittest
from pathlib import Path

from deskbridge.control import Control
from deskbridge.files import Files, file_error, safe_name, verify_destination
from deskbridge.session import Session
from deskbridge.wire import server_identity


class Native:
    bounds = (0, 0, 100, 100)

    def __init__(self):
        self.events = []

    def inject(self, kind, data):
        self.events.append((kind, data))


class ControlTest(unittest.TestCase):
    def setUp(self):
        self.a_events, self.b_events = [], []
        def sink(events):
            def send(message):
                events.append(message)
                return True
            return send

        self.a = Control(Native(), sink(self.a_events), lambda fn, *args: fn(*args), lambda msg: None)
        self.b = Control(Native(), sink(self.b_events), lambda fn, *args: fn(*args), lambda msg: None)
        self.a.start("right", True)
        self.b.start("left", False)

    def move(self, engine, x, dx):
        return engine.hardware("move", {"x": x, "y": 50, "dx": dx, "dy": 0})

    def test_cross_and_local_takeover_both_ways(self):
        self.assertFalse(self.move(self.a, 70, 1))
        self.assertTrue(self.move(self.a, 99, 5))
        claim = self.a_events.pop(0)
        self.b.handle(claim)
        self.assertEqual(self.b.native.events[-1], ("position", {"x": 3, "y": 50}))
        self.assertTrue(self.a.hardware("key", {"name": "a", "down": True}))
        key = self.a_events.pop(0)
        self.b.handle(key)
        self.assertFalse(self.move(self.b, 25, 2))
        self.a.handle(self.b_events.pop(0))
        self.assertEqual(self.b.native.events[-1], ("key", {"name": "a", "down": False}))
        self.b.handle(key)
        self.assertEqual(self.b.native.events[-1], ("key", {"name": "a", "down": False}))
        self.move(self.b, 25, -1)
        self.assertTrue(self.move(self.b, 0, -5))
        self.a.handle(self.b_events.pop(0))
        self.assertEqual((self.b.role, self.a.role), ("outgoing", "incoming"))

    def test_simultaneous_claims_and_return(self):
        self.a.switch()
        self.b.switch()
        self.a.handle(self.b_events.pop(0))
        self.b.handle(self.a_events.pop(0))
        self.b.handle(self.a_events.pop(0))
        self.assertEqual((self.a.role, self.b.role), ("outgoing", "incoming"))
        self.assertTrue(self.move(self.a, 50, 20))
        self.b.handle(self.a_events.pop(0))
        self.assertTrue(self.move(self.a, 50, -20))
        self.b.handle(self.a_events.pop(0))
        self.assertTrue(self.move(self.a, 50, -15))
        self.b.handle(self.a_events.pop(0))
        self.a.handle(self.b_events.pop(0))
        self.assertEqual((self.a.role, self.b.role), ("local", "local"))
        self.assertEqual(self.a.native.events[-1], ("position", {"x": 96, "y": 50}))

    def test_disconnect_releases_mouse_and_keys(self):
        self.a.switch()
        self.b.handle(self.a_events.pop(0))
        for kind, name in (("key", "primary_l"), ("button", "left")):
            self.a.hardware(kind, {"name": name, "down": True})
            self.b.handle(self.a_events.pop(0))
        self.b.shutdown()
        self.assertEqual(self.b.native.events[-2:], [
            ("button", {"name": "left", "down": False}),
            ("key", {"name": "primary_l", "down": False}),
        ])

    def test_edge_uses_absolute_motion_when_relative_delta_is_zero(self):
        self.assertFalse(self.move(self.a, 94, 0))
        self.assertFalse(self.move(self.a, 94, 0))
        self.assertTrue(self.move(self.a, 96, 0))
        self.b.handle(self.a_events.pop(0))
        self.b.handle({"type": "move", "token": self.b.token, "dx": -20, "dy": 0})
        self.assertEqual(self.b.role, "incoming")
        self.b.handle({"type": "move", "token": self.b.token, "dx": 20, "dy": 0})
        self.b.handle({"type": "move", "token": self.b.token, "dx": -30, "dy": 0})
        self.a.handle(self.b_events.pop(0))
        self.assertFalse(self.move(self.a, 98, 1))

    def test_pointer_gain_retains_small_moves_and_restores_cursor_on_disconnect(self):
        unparked = []
        self.a.native.unpark_pointer = lambda: unparked.append(True)
        self.a.set_motion_gain(0.5)
        self.a.switch()
        self.a_events.clear()
        self.assertTrue(self.move(self.a, 50, 1))
        self.assertEqual(self.a_events, [])
        self.assertTrue(self.move(self.a, 50, 1))
        self.assertEqual(self.a_events[0]["dx"], 1)
        self.a.shutdown()
        self.assertEqual(unparked, [True])


class TransportTest(unittest.TestCase):
    def wait_for(self, condition):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.015)
        self.fail("timed out waiting for peer")

    def test_tls_pairing_bidirectional_files_and_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            left, right = root / "left", root / "right"
            left.mkdir()
            right.mkdir()
            received_a, received_b, messages_a, messages_b = [], [], [], []
            offers_a, offers_b = [], []
            files_a = Files(lambda: left, lambda msg: None, received_a.append, offers_a.append)
            files_b = Files(lambda: right, lambda msg: None, received_b.append, offers_b.append)
            a = Session(messages_a.append, lambda *args: None, files_a)
            b = Session(messages_b.append, lambda *args: None, files_b)
            wrong = Session(lambda msg: None, lambda *args: None, files_b)
            try:
                invite = a.host("127.0.0.1", 0)
                port = a.listener.getsockname()[1]
                wrong.join("127.0.0.1", port, server_identity()[2])
                self.wait_for(wrong.stop.is_set)
                self.assertFalse(wrong.ready.is_set())
                b.join("127.0.0.1", port, invite, source="127.0.0.1")
                self.wait_for(lambda: a.ready.is_set() and b.ready.is_set())
                data = b"deskbridge" * 850_000
                (left / "测试 文件.txt").write_bytes(data)
                (right / "测试 文件.txt").write_bytes(b"original")
                (left / "skip.txt").write_bytes(b"not approved")
                (left / "also.txt").write_text("approved")
                (right / "empty").touch()
                files_a.enqueue([left / "测试 文件.txt", left / "skip.txt", left / "also.txt"])
                files_b.enqueue([right / "empty"])
                self.assertTrue(a.send({"type": "clipboard", "text": "你好"}))
                self.assertTrue(b.send({"type": "test", "direction": "reverse"}))
                self.wait_for(lambda: messages_a and messages_b and offers_a and offers_b)
                self.assertEqual([item["name"] for item in offers_b[0].items],
                                 ["测试 文件.txt", "skip.txt", "also.txt"])
                self.assertEqual(sorted(path.name for path in right.iterdir()), ["empty", "测试 文件.txt"])
                offers_a[0].respond([0], left)
                offers_b[0].respond([0, 2], right)
                self.wait_for(lambda: received_a and len(received_b) == 2)
                self.assertEqual(messages_b[-1]["text"], "你好")
                self.assertEqual(messages_a[-1]["direction"], "reverse")
                self.assertEqual((right / "测试 文件.txt").read_bytes(), b"original")
                self.assertEqual(received_b[0].read_bytes(), data)
                self.assertEqual(received_b[1].read_text(), "approved")
                self.assertEqual(received_a[-1].stat().st_size, 0)
                self.assertFalse((right / "skip.txt").exists())
            finally:
                for session in (a, b, wrong):
                    session.close()
                    if session.worker:
                        session.worker.join(6)

    def test_portable_filename_rules(self):
        for name in ("..", "../bad", "a:b", "COM1.txt", "x.", "folder\\item",
                     "\ud800.txt", "界" * 81):
            with self.subTest(name=name):
                self.assertFalse(safe_name(name))
        self.assertTrue(safe_name("一份 文件.txt"))

    def test_receive_reports_disabled_directory_and_allows_retry_on_same_connection(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            inbox = directory / "inbox"
            inbox.mkdir()
            custom = directory / "custom"
            custom.mkdir()
            source = directory / "file.txt"
            source.write_text("message")
            reports, received, messages, offers = [], [], [], []
            destination = None
            sending = Files(lambda: None, reports.append, lambda path: None, lambda offer: None)
            receiving = Files(lambda: destination, lambda msg: None, received.append, offers.append)
            a = Session(lambda message: None, lambda *args: None, sending)
            b = Session(messages.append, lambda *args: None, receiving)
            try:
                invite = a.host("127.0.0.1", 0)
                b.join("127.0.0.1", a.listener.getsockname()[1], invite)
                self.wait_for(lambda: a.ready.is_set() and b.ready.is_set())
                sending.enqueue([source])
                self.wait_for(lambda: any("disabled file receiving" in msg for msg in reports))
                self.assertTrue(a.send({"type": "test"}))
                self.wait_for(lambda: bool(messages))
                verify_destination(inbox)
                self.assertEqual(list(inbox.iterdir()), [])
                destination = inbox
                sending.enqueue([source])
                self.wait_for(lambda: len(offers) >= 1)
                offers[0].respond([], inbox)
                self.wait_for(lambda: any("declined these files" in msg for msg in reports))
                self.assertEqual(list(inbox.iterdir()), [])
                sending.enqueue([source])
                self.wait_for(lambda: len(offers) >= 3)
                offers[2].respond([0], custom)
                self.wait_for(lambda: bool(received))
                self.assertEqual(received[0].read_text(), "message")
                self.assertEqual(received[0].parent, custom)
                self.assertEqual(list(inbox.iterdir()), [])
            finally:
                for session in (a, b):
                    session.close()
                    if session.worker:
                        session.worker.join(6)

    def test_receive_errors_distinguish_permissions_and_capacity(self):
        self.assertIn("write permission", file_error(OSError(errno.EACCES, "permission")))
        self.assertIn("disk space or quota", file_error(OSError(errno.ENOSPC, "disk full")))


if __name__ == "__main__":
    unittest.main()
