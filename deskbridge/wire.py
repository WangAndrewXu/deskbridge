"""Framed, mutually authenticated TLS connections for one paired desktop."""

import base64
import hashlib
import hmac
import json
import secrets
import ssl
import struct
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

MAX_FRAME = 1024 * 1024
CHANNELS = ("control", "upload", "download", "view_up", "view_down")
ALPN = "deskbridge/2"


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError("Connection closed")
        data.extend(chunk)
    return bytes(data)


def send_json(sock, message):
    data = json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode()
    if len(data) > MAX_FRAME:
        raise ValueError("Message too large")
    sock.sendall(struct.pack("!I", len(data)) + data)


def recv_json(sock):
    size = struct.unpack("!I", read_exact(sock, 4))[0]
    if not 0 < size <= MAX_FRAME:
        raise ValueError("Invalid message length")
    message = json.loads(read_exact(sock, size))
    if not isinstance(message, dict):
        raise ValueError("Invalid message format")  # noqa: TRY004 - invalid wire data.
    return message


def server_identity():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "DeskBridge")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=30)).sign(key, hashes.SHA256()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_alpn_protocols([ALPN])
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "identity.pem"
        path.touch(mode=0o600)
        path.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        ctx.load_cert_chain(path)
    secret = secrets.token_bytes(32)
    fingerprint = cert.fingerprint(hashes.SHA256())
    invite = base64.urlsafe_b64encode(fingerprint + secret).decode().rstrip("=")
    return ctx, secret, invite


def parse_invite(invite):
    try:
        if len(invite) != 86:
            raise ValueError()
        raw = base64.b64decode(invite + "==", altchars=b"-_", validate=True)
        if len(raw) != 64:
            raise ValueError()
        return raw[:32], raw[32:]
    except ValueError as error:
        raise ValueError("Invalid invite code") from error


def client_tls(raw, fingerprint):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.set_alpn_protocols([ALPN])
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    sock = ctx.wrap_socket(raw)
    if sock.selected_alpn_protocol() != ALPN:
        sock.close()
        raise ValueError("Incompatible protocol. Update DeskBridge on both computers.")
    if not hmac.compare_digest(hashlib.sha256(sock.getpeercert(binary_form=True)).digest(), fingerprint):
        sock.close()
        raise ValueError("The server identity does not match the invite code.")
    return sock


def authenticate(sock, secret, channel, session):
    challenge = recv_json(sock).get("challenge")
    if not isinstance(challenge, str) or len(challenge) != 64:
        raise ValueError("Incompatible pairing protocol")
    proof = hmac.digest(secret, f"{challenge}:{channel}:{session}".encode(), "sha256")
    send_json(sock, {"channel": channel, "session": session, "proof": proof.hex()})
    if recv_json(sock).get("ok") is not True:
        raise ValueError("Pairing failed")


def authenticate_peer(sock, secret):
    if sock.selected_alpn_protocol() != ALPN:
        raise ValueError("Incompatible pairing protocol")
    challenge = secrets.token_hex(32)
    send_json(sock, {"challenge": challenge})
    hello = recv_json(sock)
    channel, session, proof = (hello.get(key) for key in ("channel", "session", "proof"))
    if (not isinstance(channel, str) or channel not in CHANNELS or
            not isinstance(session, str) or len(session) != 32 or
            not isinstance(proof, str) or len(proof) != 64 or not proof.isascii()):
        raise ValueError("Invalid pairing message")
    expected = hmac.digest(secret, f"{challenge}:{channel}:{session}".encode(), "sha256")
    if not hmac.compare_digest(proof, expected.hex()):
        raise ValueError("Pairing failed")
    return channel, session
