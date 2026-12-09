import time
import unittest
from unittest.mock import patch

from PIL import Image

from deskbridge.files import Files
from deskbridge.session import Session
from deskbridge.window_input import WindowInput, preview_key
from deskbridge.window_share import Window, WindowShare, window_frame


class WindowShareTest(unittest.TestCase):
    def wait_for(self, condition):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.015)
        self.fail("peer did not respond")

    def test_window_frames_and_graceful_host_disconnect(self):
        frames, states, controls, input_messages = [], [], [], []
        window = Window(12, "test window", (0, 0, 300, 200), 31)
        source = WindowShare(lambda msg: None, lambda *frame: None)
        viewer = WindowShare(lambda msg: None, lambda *frame: frames.append(frame))
        files = Files(lambda: None, lambda msg: None, lambda path: None, lambda offer: None)
        host = Session(input_messages.append, lambda *args: None, files, source)
        peer = Session(controls.append, lambda *state: states.append(state), files, viewer)
        try:
            invite = host.host("127.0.0.1", 0)
            peer.join("127.0.0.1", host.listener.getsockname()[1], invite)
            self.wait_for(lambda: host.ready.is_set() and peer.ready.is_set())
            self.assertEqual(frames, [])
            with (patch("deskbridge.window_share.list_windows", return_value=[window]),
                  patch("deskbridge.window_share.capture", side_effect=lambda _: Image.new("RGB", (72, 48), "red"))):
                source.start(window, interactive=True)
                host.send({"type": "test", "value": "control stays live"})
                self.wait_for(lambda: frames and controls)
                identity, title, frame, interactive = frames[0]
                self.assertEqual(title, window.title)
                self.assertEqual(frame.size, (72, 48))
                self.assertTrue(interactive)
                request = {"type": "view-input", "id": identity, "event": "release"}
                self.assertTrue(peer.send(request))
                self.wait_for(lambda: request in input_messages)
                source.stop(identity)
                self.wait_for(lambda: any(item[2] is None for item in frames))
            host.disconnect()
            self.wait_for(lambda: any(state[0] == "closed" for state in states))
            self.assertFalse(peer.ready.is_set())
            self.assertIn("The peer disconnected", states[-1][1])
        finally:
            for session in (host, peer):
                session.close()
                if session.worker:
                    session.worker.join(2)

    def test_connection_timeout_names_tcp_stage_and_target(self):
        session = Session(lambda msg: None, lambda *args: None, None)
        with (patch("deskbridge.session.socket.create_connection", side_effect=TimeoutError),
              self.assertRaisesRegex(TimeoutError, r"Could not reach 127\.0\.0\.1:47671")):
            session._join("127.0.0.1", 47671, b"", b"")

    def test_black_capture_recovers_when_window_graphics_returns_a_frame(self):
        window = Window(5, "test", (0, 0, 300, 200), 31)
        with (patch("deskbridge.window_share.sys.platform", "win32"),
              patch("deskbridge.window_share.capture", return_value=Image.new("RGB", (32, 16), "black")),
              patch("deskbridge.window_share.GraphicsCapture") as graphics):
            graphics.return_value.read.side_effect = [Image.new("RGB", (32, 16), "black"),
                                                       Image.new("RGB", (32, 16), "white")]
            first, backend = window_frame(window, None)
            self.assertIsNone(first)
            second, _ = window_frame(window, backend)
            with second:
                self.assertEqual(second.getpixel((3, 3)), (255, 255, 255))
            graphics.assert_called_once_with(window)

    def test_preview_input_is_scoped_and_released(self):
        from unittest.mock import Mock, call

        window = Window(5, "test", (100, 200, 500, 400), 31)
        native, warning = Mock(spec=["inject"]), Mock()
        sender = WindowInput(native, warning)
        button = {"id": "active", "event": "button", "name": "left", "down": True,
                  "x": 5000, "y": 2500}
        with patch("deskbridge.window_input.window_target", return_value=(300, 250)) as target:
            sender.handle(("active", window, False), button)
            sender.handle(("old", window, True), button)
            native.inject.assert_not_called()
            sender.handle(("active", window, True), button)
            target.assert_called_once_with(window, (5000, 2500))
            sender.handle(("active", window, True), {"id": "active", "event": "release"})
        self.assertEqual(native.inject.call_args_list, [
            call("position", {"x": 300, "y": 250}),
            call("button", {"name": "left", "down": True}),
            call("button", {"name": "left", "down": False}),
        ])
        self.assertEqual(preview_key("Control_L", 17, "win32"), "primary_l")
        self.assertEqual(preview_key("Meta_L", 0, "darwin"), "primary_l")
        self.assertEqual(preview_key("exclam", 0, "darwin"), "1")
