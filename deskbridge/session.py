"""Transport lifecycle, with file streams isolated from the input channel."""

import collections
import secrets
import select
import socket
import threading
import time

from .wire import (
    CHANNELS,
    authenticate,
    authenticate_peer,
    client_tls,
    parse_invite,
    recv_json,
    send_json,
    server_identity,
)

PORT = 47671
TIMEOUT = 5
HEARTBEAT = 1
MAX_EVENTS = 2048


class Session:
    def __init__(self, on_message, on_state, files, views=None):
        self.on_message = on_message
        self.on_state = on_state
        self.files = files
        self.views = views
        self.outbox = collections.deque()
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.sockets = {}
        self.listener = None
        self.is_host = False
        self.worker = None
        self.wakeup = None
        self.departing = False

    def host(self, bind, port):
        ctx, secret, invite = server_identity()
        family = socket.AF_INET6 if ":" in bind else socket.AF_INET
        listener = socket.socket(family)
        try:
            if family == socket.AF_INET6 and bind == "::":
                listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((bind, port))
            listener.listen(8)
            listener.settimeout(0.4)
        except OSError:
            listener.close()
            raise
        self.listener = listener
        self.is_host = True
        self.on_state("waiting", f"Waiting for pairing on TCP {listener.getsockname()[1]}")
        self._start(self._host, ctx, secret)
        return invite

    def join(self, host, port, invite, source=None):
        fingerprint, secret = parse_invite(invite.strip())
        self.on_state("waiting", "Connecting")
        self._start(self._join, host, port, fingerprint, secret, source)

    def _start(self, function, *args):
        self.worker = threading.Thread(target=self._run, args=(function, args), daemon=True)
        self.worker.start()

    def _run(self, function, args):
        error = "Connection ended"
        try:
            function(*args)
        except (OSError, EOFError, ValueError, OverflowError, RecursionError) as exc:
            error = str(exc)
        finally:
            self.close()
            self.on_state("closed", error)

    def _host(self, ctx, secret):
        session = None
        deadline = None
        while len(self.sockets) < len(CHANNELS) and not self.stop.is_set():
            if deadline and time.monotonic() > deadline:
                raise TimeoutError("Pairing timed out. Reconnect and try again.")
            try:
                raw, _ = self.listener.accept()
            except TimeoutError:
                continue
            sock = None
            try:
                raw.settimeout(TIMEOUT)
                sock = ctx.wrap_socket(raw, server_side=True)
                channel, token = authenticate_peer(sock, secret)
                if channel in self.sockets or (session is None and channel != "control"):
                    continue
                if session is not None and token != session:
                    continue
                send_json(sock, {"ok": True})
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._save(channel, sock)
                sock = None
                if session is None:
                    session = token
                    deadline = time.monotonic() + len(CHANNELS) * TIMEOUT
            except (OSError, EOFError, ValueError, RecursionError):
                pass
            finally:
                raw.close()
                if sock:
                    sock.close()
        self._serve()

    def _join(self, host, port, fingerprint, secret, source=None):
        session = secrets.token_hex(16)
        for channel in CHANNELS:
            target = f"{host}:{port}"
            try:
                raw = socket.create_connection((host, port), timeout=TIMEOUT,
                                               source_address=(source, 0) if source else None)
            except TimeoutError as error:
                raise TimeoutError(f"Could not reach {target}. Check that the host is waiting for pairing, the address is correct, and the network allows the connection.") from error
            except OSError as error:
                raise OSError(f"Could not connect to {target}: {error}") from error
            with raw:
                try:
                    sock = client_tls(raw, fingerprint)
                except TimeoutError as error:
                    raise TimeoutError(f"Reached {target} over TCP, but the TLS handshake timed out.") from error
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    authenticate(sock, secret, channel, session)
                    self._save(channel, sock)
                except TimeoutError as error:
                    sock.close()
                    raise TimeoutError(f"Established TLS with {target}, but invite verification timed out.") from error
                except BaseException:
                    sock.close()
                    raise
        self._serve()

    def _save(self, channel, sock):
        with self.lock:
            if self.stop.is_set():
                raise EOFError("Connection canceled")
            self.sockets[channel] = sock

    def _serve(self):
        if self.stop.is_set():
            return
        if self.listener:
            self.listener.close()
        reader = self.sockets["upload" if self.is_host else "download"]
        writer = self.sockets["download" if self.is_host else "upload"]
        wake_read, wake_write = socket.socketpair()
        with wake_read, wake_write:
            wake_read.setblocking(False)
            wake_write.setblocking(False)
            with self.lock:
                self.wakeup = wake_write
                if self.stop.is_set():
                    self.wakeup = None
                    return
                self.ready.set()
            try:
                self.on_state("ready", "Connected")
                for fn, sock in ((self.files.receive_loop, reader), (self.files.send_loop, writer)):
                    threading.Thread(target=self._file_worker, args=(fn, sock), daemon=True).start()
                if self.views is not None:
                    watch = self.sockets["view_up" if self.is_host else "view_down"]
                    show = self.sockets["view_down" if self.is_host else "view_up"]
                    for fn, sock in ((self.views.receive_loop, watch), (self.views.send_loop, show)):
                        threading.Thread(target=self._view_worker, args=(fn, sock), daemon=True).start()
                self._control(self.sockets["control"], wake_read)
            finally:
                with self.lock:
                    self.wakeup = None

    def _file_worker(self, fn, sock):
        try:
            fn(sock, self.stop)
        except (EOFError, OSError, ValueError, RecursionError) as exc:
            if not self.stop.is_set():
                self.files.report("File channel disconnected: " + str(exc))
                self.close()

    def _view_worker(self, fn, sock):
        try:
            fn(sock, self.stop)
        except (EOFError, OSError, ValueError, RecursionError) as exc:
            if not self.stop.is_set():
                self.views.close()
                self.views.report("Window sharing channel disconnected: " + str(exc))

    def send(self, message):
        with self.lock:
            if not self.ready.is_set() or self.stop.is_set():
                return False
            # Only merge adjacent movement messages. Buttons, keys and role changes stay ordered.
            if (message["type"] == "move" and self.outbox and
                    self.outbox[-1]["type"] == "move" and
                    message["token"] == self.outbox[-1]["token"]):
                self.outbox[-1]["dx"] += message["dx"]
                self.outbox[-1]["dy"] += message["dy"]
            elif (message["type"] == "view-input" and message["event"] == "move" and self.outbox and
                  self.outbox[-1].get("type") == "view-input" and self.outbox[-1].get("event") == "move" and
                  self.outbox[-1]["id"] == message["id"]):
                self.outbox[-1] = message
            elif len(self.outbox) == MAX_EVENTS:
                self.close()
                return False
            else:
                idle = not self.outbox
                self.outbox.append(message)
                if idle:
                    self._wake()
            return True

    def _wake(self):
        if self.wakeup is not None:
            try:
                self.wakeup.send(b"\x01")
            except OSError:
                pass

    def _control(self, sock, wake_read):
        received = sent = time.monotonic()
        while not self.stop.is_set():
            with self.lock:
                batch = [self.outbox.popleft() for _ in range(min(len(self.outbox), 64))]
            for message in batch:
                send_json(sock, message)
                if message.get("type") == "bye":
                    return
            now = time.monotonic()
            if batch:
                sent = now
            elif now - sent >= HEARTBEAT:
                send_json(sock, {"type": "ping"})
                sent = now
            if now - received > TIMEOUT:
                raise TimeoutError("Connection timed out. Local control restored.")
            pending = sock.pending()
            timeout = 0 if batch or pending else max(0, min(HEARTBEAT - (now - sent), TIMEOUT - (now - received)))
            readable, _, _ = select.select([sock, wake_read], [], [], timeout)
            if wake_read in readable:
                wake_read.recv(4096)
            if pending or sock in readable:
                message = recv_json(sock)
                received = time.monotonic()
                if message.get("type") == "bye":
                    raise EOFError("The peer disconnected. Local control restored.")
                if message.get("type") != "ping":
                    self.on_message(message)

    def disconnect(self):
        with self.lock:
            if self.ready.is_set() and not self.stop.is_set():
                self.ready.clear()
                self.departing = True
                self.outbox.clear()
                self.outbox.append({"type": "bye"})
                self._wake()
                return
            if not self.departing:
                self.close()

    def close(self):
        self.stop.set()
        self.ready.clear()
        with self.lock:
            self._wake()
            for sock in list(self.sockets.values()):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            if self.listener:
                self.listener.close()
