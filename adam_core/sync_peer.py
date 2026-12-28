"""Loopback-only HTTP peer transport for encrypted sync bundles.

The server binds 127.0.0.1 (never a public interface). Payloads are the
existing authenticated/encrypted ADAMSYNC1 envelopes, so the transport does
not expose conversation, memory, recipe or knowledge content in clear text.
Remote use goes through the existing SSH host with a narrowly scoped loopback
forward; no SSH or firewall setting is changed by this module.
"""
import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .sync import SyncCrypto, SyncError, make_envelope, open_envelope

MAX_BODY = 24 * 1024 * 1024
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def is_loopback_url(url):
    try:
        parsed = urllib.parse.urlparse(str(url))
    except Exception:
        return False
    return parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")


def _device_name(name):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(name or "unknown"))[:80]


def _atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


class SyncHTTPServer:
    """Small threaded HTTP server for one local sync profile.

    Endpoints:
      GET  /v1/health
      GET  /v1/pull?after=<unix-time>&requester=<device-id>
      POST /v1/push   (body = ADAMSYNC1 envelope, X-Sync-Device header)
    """

    def __init__(self, folder, port=10202, host="127.0.0.1", device_id="", now=time.time):
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("Sync server must bind to loopback only.")
        self.folder = Path(folder)
        self.sync_dir = self.folder / "sync"
        self.outbox = self.sync_dir / "outbox"
        self.inbox = self.sync_dir / "peer_inbox"
        self.outbox.mkdir(parents=True, exist_ok=True)
        self.inbox.mkdir(parents=True, exist_ok=True)
        for d in (self.outbox, self.inbox):
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
        self.port = int(port)
        self.host = host
        self.device_id = str(device_id or "")
        self._now = now
        self.httpd = None
        self.thread = None
        self.error = ""

    def _make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                return  # do not leak device metadata or paths to logs

            def _send(self, code, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except OSError:
                    pass

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/v1/health":
                    self._send(200, {"ok": True, "service": "adam-sync", "protocol": "adam-oracle-sync-v1",
                                     "device": server.device_id, "server_time": server._now()})
                    return
                if parsed.path == "/v1/pull":
                    q = urllib.parse.parse_qs(parsed.query)
                    try:
                        after = float((q.get("after") or ["0"])[0])
                    except ValueError:
                        after = 0.0
                    requester = str((q.get("requester") or [""])[0])
                    bundles = []
                    if server.outbox.exists():
                        files = sorted(server.outbox.glob("*.adamsync"), key=lambda p: p.stat().st_mtime)
                        for f in files[-20:]:
                            try:
                                st = f.stat()
                                if st.st_mtime > after and f.name != requester:
                                    bundles.append({"name": f.name, "created": st.st_mtime,
                                                    "payload": base64.b64encode(f.read_bytes()).decode("ascii")})
                            except OSError:
                                continue
                    self._send(200, {"ok": True, "device": server.device_id, "bundles": bundles})
                    return
                self._send(404, {"ok": False, "error": "Not found"})

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/v1/push":
                    self._send(404, {"ok": False, "error": "Not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length <= 0 or length > MAX_BODY:
                    self._send(413, {"ok": False, "error": "Invalid bundle size"})
                    return
                blob = self.rfile.read(length)
                try:
                    wrapped = json.loads(blob.decode("utf-8"))
                    payload = base64.b64decode(wrapped["payload"])
                    if not payload.startswith(SyncCrypto.MAGIC):
                        raise ValueError("bad magic")
                    sender = _device_name(self.headers.get("X-Sync-Device") or wrapped.get("device"))
                    created = float(wrapped.get("created") or server._now())
                except Exception:
                    self._send(400, {"ok": False, "error": "Invalid sync envelope"})
                    return
                # Store only the opaque encrypted envelope. It is merged by the
                # sync engine on the main application cycle, never in this thread.
                filename = f"{int(created * 1000)}-{sender}-{os.getpid()}-{int(server._now() * 1000) % 100000}.adamsync"
                try:
                    _atomic_write(server.inbox / filename, blob)
                except OSError as exc:
                    self._send(500, {"ok": False, "error": "Cannot store bundle: " + str(exc)})
                    return
                self._send(200, {"ok": True, "stored": filename, "device": server.device_id,
                                 "encrypted": True})

        return Handler

    def start(self):
        if self.httpd is not None:
            return True
        try:
            self.httpd = ThreadingHTTPServer((self.host, self.port), self._make_handler())
            self.port = int(self.httpd.server_address[1])  # supports ephemeral port 0 in tests
            self.httpd.daemon_threads = True
            self.httpd.timeout = 1
            self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2},
                                           name="sync-server", daemon=True)
            self.thread.start()
            return True
        except OSError as exc:
            self.error = str(exc)
            self.httpd = None
            return False

    def stop(self):
        httpd, self.httpd = self.httpd, None
        self.thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass

    def url(self):
        host = "127.0.0.1" if self.host in ("localhost", "127.0.0.1") else self.host
        host = f"[{host}]" if ":" in host else host
        return f"http://{host}:{self.port}"


class SyncClient:
    """Loopback-only HTTP client for a peer sync server."""

    def __init__(self, base_url="http://127.0.0.1:10202", device_id="", timeout=6):
        if not is_loopback_url(base_url):
            raise SyncError("Peer URL must be loopback (for example http://127.0.0.1:10202).")
        self.base_url = str(base_url).rstrip("/")
        self.device_id = str(device_id or "")
        self.timeout = float(timeout)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, method, path, data=None, headers=None):
        req = urllib.request.Request(self.base_url + path, data=data, method=method,
                                     headers={"X-Sync-Device": self.device_id, **(headers or {})})
        with self._opener.open(req, timeout=self.timeout) as resp:
            raw = resp.read(MAX_BODY)
        return json.loads(raw.decode("utf-8"))

    def health(self):
        return self._request("GET", "/v1/health")

    def pull(self, after=0.0):
        q = urllib.parse.urlencode({"after": f"{float(after):.6f}", "requester": self.device_id})
        res = self._request("GET", "/v1/pull?" + q)
        out = []
        for b in res.get("bundles") or []:
            out.append((str(b.get("name", "peer.adamsync")), base64.b64decode(b["payload"]),
                        float(b.get("created") or 0)))
        return out

    def push(self, blob):
        res = self._request("POST", "/v1/push", data=bytes(blob),
                            headers={"Content-Type": "application/json"})
        if not res.get("ok"):
            raise SyncError("Peer refused bundle: " + str(res.get("error", "unknown")))
        return res


def ssh_tunnel_procedure(assistant="ADAM", peer_host="Rapture", port=10202):
    """Text of the narrowly scoped, approval-required SSH sync tunnel procedure."""
    if str(assistant).upper() == "ADAM":
        return (
            "Narrowly scoped SSH sync tunnel procedure (approval required)\n"
            "================================================================\n"
            "No public port is opened. No firewall or SSH server setting changes.\n"
            "Both sync servers bind only 127.0.0.1 on port 10202.\n\n"
            "On Eden (ADAM), add a second local forward to the existing SSH host/key:\n"
            f"  ssh -N -L 127.0.0.1:{port}:127.0.0.1:{port} <existing-user>@{peer_host}\n"
            "Keep this terminal open while syncing, or add the same -L option to\n"
            "your existing user tunnel command. Do not grant a shell or new key.\n\n"
            "In ADAM: Settings -> Sync and Devices -> Transport: Loopback peer.\n"
            "Peer URL: http://127.0.0.1:10202. Use the same passphrase on both laptops.\n"
            "Enable only the categories you want and click Sync now.\n\n"
            "On Rapture (ORACLE), start ORACLE once so its loopback sync server runs.\n"
            "To sync the other direction, add the same narrow forward on Rapture to\n"
            "Eden using the existing user/key approved for that direction.\n"
            "Verify with: ssh -N -L ... , then Tools -> Sync status in both apps.\n"
            "Rollback: close the tunnel terminal and set Transport back to Local folder."
        )
    return (
        "Narrowly scoped SSH sync tunnel procedure (approval required)\n"
        "================================================================\n"
        "Rapture (ORACLE) hosts the loopback sync server on 127.0.0.1:10202.\n"
        "No firewall, SSH daemon or public listener change is needed.\n\n"
        "Eden -> Rapture (for ADAM to pull/push data): on Eden run\n"
        f"  ssh -N -L 127.0.0.1:{port}:127.0.0.1:{port} <existing-user>@{peer_host}\n"
        "using the existing approved host/key only.\n\n"
        "Rapture -> Eden (for ORACLE to pull/push data): on Rapture run the same\n"
        "loopback forward to Eden with an existing approved user/key.\n\n"
        "In ORACLE: Settings -> Sync and Devices -> Transport: Loopback peer;\n"
        "Peer URL: http://127.0.0.1:10202; same passphrase as ADAM. Select only\n"
        "the categories and knowledge collections to share, then Sync now.\n"
        "Close the tunnel terminal to roll back connectivity. Nothing is public."
    )


def roundtrip_test(blob, crypto):
    return open_envelope(blob, crypto)
