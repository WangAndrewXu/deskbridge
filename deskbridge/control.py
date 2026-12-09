"""Control ownership independent of the transport's host/join roles."""

import secrets
import threading

EDGE_BAND = 3
REARM_DISTANCE = 12


def clamp(value, low, high):
    return min(high, max(low, value))


def number(message, key, low, high):
    value = message.get(key)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Invalid input field: {key}")
    return value


class Control:
    def __init__(self, native, send, post, status, crossing=lambda side: None, motion_gain=1.0):
        self.native, self.send, self.post, self.status = native, send, post, status
        self.lock = threading.RLock()
        self.role = "local"
        self.token = ""
        self.side = "right"
        self.available = False
        self.host = False
        self.until_center = False
        self.physical = set()
        self.received = set()
        self.pending_release = set()
        self.point = (0, 0)
        self.local_point = None
        self.return_armed = False
        self.crossing = crossing
        self.motion_gain = motion_gain
        self.remainder = (0.0, 0.0)

    def set_motion_gain(self, gain):
        with self.lock:
            self.motion_gain = gain
            self.remainder = (0.0, 0.0)

    def _scaled_motion(self, dx, dy):
        x = dx * self.motion_gain + self.remainder[0]
        y = dy * self.motion_gain + self.remainder[1]
        px, py = int(x), int(y)
        self.remainder = (x - px, y - py)
        return {"dx": px, "dy": py}

    def start(self, side, host):
        with self.lock:
            self.side, self.host = side, host
            self.available = True
            self.until_center = False
            self.local_point = None

    def flush_releases(self):
        with self.lock:
            held = self.pending_release.copy()
            self.pending_release.clear()
        for kind, name in sorted(held, key=lambda entry: entry[0] == "key"):
            self.native.inject(kind, {"name": name, "down": False})

    def shutdown(self):
        with self.lock:
            self.pending_release.update(self.received)
            self.received.clear()
            self.available = False
            self.role = "local"
        self.flush_releases()
        self._unpark()

    def _set_role(self, role, token=""):
        was_outgoing = self.role == "outgoing"
        if self.role == "incoming" and role != "incoming":
            self.pending_release.update(self.received)
            self.received.clear()
            self.post(self.flush_releases)
        self.role, self.token = role, token
        self.remainder = (0.0, 0.0)
        if was_outgoing and role != "outgoing":
            self.post(self._unpark)
        self.until_center = role == "local"
        labels = {"local": "Local keyboard and mouse", "incoming": "The peer is controlling this computer", "outgoing": "Controlling the other computer"}
        self.status(labels[role])

    def _emit(self, kind, **data):
        return self.send({"type": kind, "token": self.token, **data})

    def _bounds(self):
        return self.native.bounds

    def _edge(self):
        left, _, right, _ = self._bounds()
        return right - 1 if self.side == "right" else left

    def _claim(self, y):
        left, top, right, bottom = self._bounds()
        token = secrets.token_hex(12)
        self._set_role("outgoing", token)
        if self._emit("claim", y=round(10000 * clamp((y - top) / max(1, bottom - top - 1), 0, 1))):
            self.post(self._anchor, token, (left + right) // 2, (top + bottom) // 2)
            self.post(self.crossing, self.side)
        else:
            self._set_role("local")

    def _anchor(self, token, x, y):
        if self.role == "outgoing" and self.token == token:
            park = getattr(self.native, "park_pointer", None)
            if park is None:
                self.native.inject("position", {"x": x, "y": y})
            else:
                park(x, y)

    def _unpark(self):
        unpark = getattr(self.native, "unpark_pointer", None)
        if unpark is not None and self.role != "outgoing":
            unpark()

    def switch(self):
        with self.lock:
            if not self.available:
                return
            if self.role == "outgoing" or self.role == "incoming":
                self._emit("end")
                self._set_role("local")
            else:
                _, top, _, bottom = self._bounds()
                self._claim((top + bottom) // 2)

    def hardware(self, kind, data):
        """Return True when local delivery should be suppressed."""
        with self.lock:
            if kind in {"key", "button"}:
                key = (kind, data["name"])
                if data["down"]:
                    self.physical.add(key)
                else:
                    self.physical.discard(key)
            if not self.available:
                return False
            if self.role == "incoming":
                if kind == "move" and data["dx"] == data["dy"] == 0:
                    return False
                self._emit("end")
                self._set_role("local")
                return False
            if self.role == "outgoing":
                if kind == "key" and data["name"] == "f12":
                    if data["down"]:
                        self._emit("end")
                        self._set_role("local")
                    return True
                if kind == "move":
                    data = self._scaled_motion(data["dx"], data["dy"])
                    if data == {"dx": 0, "dy": 0}:
                        return True
                if self._emit(kind, **data):
                    return True
                self._set_role("local")
                return False
            if kind == "move":
                x, y = data["x"], data["y"]
                previous = self.local_point
                self.local_point = (x, y)
                left, top, right, bottom = self._bounds()
                edge = self._edge()
                if abs(x - edge) > REARM_DISTANCE:
                    self.until_center = False
                direction = 1 if self.side == "right" else -1
                traveled = x - previous[0] if previous is not None else 0
                toward = direction * data["dx"] > 0 or direction * traveled > 0
                at_edge = abs(x - edge) <= EDGE_BAND
                if (at_edge and toward and not self.until_center and not self.physical
                        and left <= x < right and top <= y < bottom):
                    self._claim(y)
                    return self.role == "outgoing"
            return False

    def handle(self, message):
        """Called on the UI thread. Event injection happens after releasing the lock."""
        self.flush_releases()
        token, kind = message.get("token"), message.get("type")
        if (not isinstance(token, str) or len(token) != 24 or
                not isinstance(kind, str)):
            raise ValueError("Invalid control message")
        with self.lock:
            if not self.available:
                return
            if kind == "claim":
                y = number(message, "y", 0, 10000)
                if self.role == "incoming" or (self.role == "outgoing" and self.host):
                    self.send({"type": "end", "token": token})
                    return
                left, top, right, bottom = self._bounds()
                entry = left + 3 if self.side == "left" else right - 4
                self.point = (entry, top + round(y * max(0, bottom - top - 1) / 10000))
                self.return_armed = False
                self._set_role("incoming", token)
                self.post(self.crossing, self.side)
                action = ("position", dict(zip(("x", "y"), self.point)))
            elif token != self.token:
                return
            elif kind == "end":
                returned_y = message.get("y")
                outgoing = self.role == "outgoing"
                self._set_role("local")
                if not outgoing or returned_y is None:
                    return
                y = number(message, "y", 0, 10000)
                left, top, right, bottom = self._bounds()
                x = right - 4 if self.side == "right" else left + 3
                action = ("position", {"x": x, "y": top + round(y * (bottom - top - 1) / 10000)})
            elif self.role != "incoming":
                return
            elif kind == "move":
                dx = number(message, "dx", -100000, 100000)
                dy = number(message, "dy", -100000, 100000)
                left, top, right, bottom = self._bounds()
                x, y = self.point[0] + dx, self.point[1] + dy
                returning = (x < left and dx < 0) if self.side == "left" else (x >= right and dx > 0)
                if returning and self.return_armed and not self.received:
                    fraction = clamp((y - top) / max(1, bottom - top - 1), 0, 1)
                    self._emit("end", y=round(fraction * 10000))
                    self._set_role("local")
                    self.post(self.crossing, self.side)
                    return
                point = (clamp(x, left, right - 1), clamp(y, top, bottom - 1))
                if point == self.point:
                    return
                self.point = point
                self.return_armed |= abs(self.point[0] - self._edge()) >= REARM_DISTANCE
                action = ("position", dict(zip(("x", "y"), self.point)))
            elif kind in {"button", "key"}:
                name, down = message.get("name"), message.get("down")
                if (not isinstance(name, str) or len(name) > 24 or type(down) is not bool or
                        (down and len(self.received) >= 256 and (kind, name) not in self.received)):
                    raise ValueError("Invalid keyboard or mouse message")
                if down:
                    self.received.add((kind, name))
                else:
                    self.received.discard((kind, name))
                action = (kind, {"name": name, "down": down})
            elif kind == "scroll":
                action = (kind, {axis: number(message, axis, -1200, 1200) for axis in ("dx", "dy")})
            else:
                raise ValueError("Unknown control message")
        # The OS hook can run synchronously while injecting, so never hold the state lock here.
        if ((self.role == "incoming" and self.token == token) or
                (kind == "end" and self.role == "local")):
            self.native.inject(*action)
