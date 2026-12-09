import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from deskbridge.native import MARK, Mac


class MacTapTest(unittest.TestCase):
    def setUp(self):
        self.mac = Mac.__new__(Mac)
        self.mac.stopped = threading.Event()
        self.mac.ready = threading.Event()
        self.mac.start_error = None
        self.mac.tap = None
        self.mac.key_events = (10, 11, 12)
        self.mac.mouse_events = (5, 22)
        self.mac._keyboard = Mock(return_value=None)
        self.mac._mouse = Mock(side_effect=lambda kind, event: event)
        self.mac.q = SimpleNamespace(
            kCGEventTapDisabledByTimeout=0xFFFFFFFE,
            kCGEventSourceUserData=42,
            kCGSessionEventTap=1,
            kCGHeadInsertEventTap=0,
            kCGEventTapOptionDefault=0,
            CGEventGetIntegerValueField=lambda event, field: event,
            CGEventTapCreate=Mock(return_value="tap"),
            CGEventTapEnable=Mock(),
        )
        self.mac.cf = SimpleNamespace(
            kCFRunLoopDefaultMode="default",
            kCFRunLoopRunFinished=1,
            kCFRunLoopRunStopped=2,
            CFMachPortCreateRunLoopSource=Mock(return_value="source"),
            CFRunLoopGetCurrent=Mock(return_value="loop"),
            CFRunLoopAddSource=Mock(),
            CFRunLoopRunInMode=Mock(return_value=1),
            CFRunLoopRemoveSource=Mock(),
            CFMachPortInvalidate=Mock(),
        )

    def test_tap_installs_and_cleans_up_on_the_same_run_loop(self):
        self.mac._listen()
        mask = sum(1 << kind for kind in (5, 10, 11, 12, 22))
        self.mac.q.CGEventTapCreate.assert_called_once_with(1, 0, 0, mask, self.mac._dispatch, None)
        self.mac.cf.CFRunLoopAddSource.assert_called_once_with("loop", "source", "default")
        self.mac.cf.CFRunLoopRemoveSource.assert_called_once_with("loop", "source", "default")
        self.mac.cf.CFMachPortInvalidate.assert_called_once_with("tap")
        self.assertTrue(self.mac.ready.is_set())
        self.assertIsNone(self.mac.tap)

    def test_dispatch_suppresses_hardware_keys_but_ignores_injected_events(self):
        self.assertIsNone(self.mac._dispatch(None, 10, 1, None))
        self.assertEqual(self.mac._dispatch(None, 10, MARK, None), MARK)
        self.assertEqual(self.mac._dispatch(None, 5, 2, None), 2)
        self.mac._keyboard.assert_called_once_with(10, 1)
        self.mac._mouse.assert_called_once_with(5, 2)

    def test_missing_tap_reports_error_without_starting_run_loop(self):
        self.mac.q.CGEventTapCreate.return_value = None
        with self.assertLogs("deskbridge.native", level="ERROR"):
            self.mac._listen()
        self.assertTrue(self.mac.ready.is_set())
        self.assertIn("Input Monitoring", str(self.mac.start_error))
        self.mac.cf.CFRunLoopRunInMode.assert_not_called()

    def test_trackpad_without_reported_delta_uses_cursor_location(self):
        self.mac._mouse = Mac._mouse.__get__(self.mac, Mac)
        self.mac.q.kCGEventMouseMoved = 5
        self.mac.q.kCGEventLeftMouseDragged = 6
        self.mac.q.kCGEventRightMouseDragged = 7
        self.mac.q.kCGEventOtherMouseDragged = 27
        self.mac.q.kCGMouseEventDeltaX = 4
        self.mac.q.kCGMouseEventDeltaY = 5
        self.mac.q.CGEventGetLocation = lambda event: event
        self.mac.q.CGEventGetIntegerValueField = lambda event, field: 0
        self.mac.mouse_point = (20, 20)
        self.mac.event = Mock(return_value=True)
        self.assertIsNone(self.mac._dispatch(None, 5, SimpleNamespace(x=24, y=17), None))
        self.mac.event.assert_called_once_with("move", {"dx": 4, "dy": -3, "x": 24, "y": 17})
        self.mac.parked_point = (20, 20)
        self.mac.q.CGEventSetLocation = Mock()
        event = SimpleNamespace(x=23, y=21)
        self.assertIs(self.mac._dispatch(None, 5, event, None), event)
        self.mac.q.CGEventSetLocation.assert_called_once_with(event, (20, 20))
