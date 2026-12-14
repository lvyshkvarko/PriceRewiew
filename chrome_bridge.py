import json
import re
import secrets
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from time import monotonic

from sources import Product, Quote, SourceError, clean_title, product_from_url, product_image_url, rubles_to_cents


PORT = 17859
CONNECTION_WINDOW = 95
EXTENSION_ORIGIN = re.compile(r"chrome-extension://[a-p]{32}")


@dataclass
class Job:
    product: Product
    ready: Event = field(default_factory=Event)
    reply: dict | None = None


class ChromePriceBridge:
    def __init__(self, key, *, port=PORT):
        self.key = key
        self.port = port
        self._jobs = {}
        self._lock = Lock()
        self._last_seen = None
        self._server = None
        self._thread = None
        self._on_connection = None

    def start(self, on_connection=None):
        self._on_connection = on_connection
        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._server.bridge = self
        self.port = self._server.server_port
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join()
        with self._lock:
            for job in self._jobs.values():
                job.ready.set()

    def pending(self):
        now = monotonic()
        with self._lock:
            connected = self._last_seen is None or now - self._last_seen > CONNECTION_WINDOW
            self._last_seen = now
            waiting = [dict(id=job_id, market=job.product.market, sku=job.product.sku, url=job.product.url)
                       for job_id, job in self._jobs.items() if not job.ready.is_set()]
        if connected and self._on_connection:
            self._on_connection()
        return waiting

    def finish(self, job_id, reply):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.ready.is_set():
                return False
            job.reply = reply
            job.ready.set()
            return True

    def get(self, product, *, timeout=75):
        job = Job(product)
        job_id = secrets.token_hex(16)
        with self._lock:
            if self._last_seen is None or monotonic() - self._last_seen > CONNECTION_WINDOW:
                raise SourceError("Откройте Chrome с расширением «Цены для Telegram»")
            self._jobs[job_id] = job
        try:
            if not job.ready.wait(timeout) or not job.reply:
                raise SourceError("Chrome не прислал цену вовремя")
            if job.reply.get("error"):
                raise SourceError("Chrome не подтвердил цену и наличие на карточке")
            opened = product_from_url(str(job.reply.get("url", "")))
            if not opened or (opened.market, opened.sku) != (product.market, product.sku):
                raise SourceError("Chrome открыл карточку с другим артикулом")
            title = clean_title(job.reply.get("title"))
            image_url = product_image_url(job.reply.get("imageUrl"), product)
            basis = f"{product.market}:local-chrome"
            if job.reply.get("available") is False:
                return Quote(title, None, basis, image_url=image_url)
            regular = rubles_to_cents(job.reply.get("regular"))
            wallet = rubles_to_cents(job.reply.get("wallet"))
            if job.reply.get("available") is not True or (regular is None and wallet is None):
                raise SourceError("Chrome не подтвердил цену и наличие на карточке")
            return Quote(title, regular, basis, wallet, image_url=image_url)
        finally:
            with self._lock:
                self._jobs.pop(job_id, None)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(4)
        super().setup()

    def log_message(self, format, *args):
        pass

    def response(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        origin = self.headers.get("Origin", "")
        if EXTENSION_ORIGIN.fullmatch(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def local_origin(self):
        origin = self.headers.get("Origin", "")
        return (self.headers.get("Host") == f"127.0.0.1:{self.server.bridge.port}"
                and (not origin or EXTENSION_ORIGIN.fullmatch(origin)))

    def authorized(self):
        key = self.headers.get("Authorization", "").encode("latin1")
        return self.local_origin() and secrets.compare_digest(key, f"Bearer {self.server.bridge.key}".encode())

    def do_OPTIONS(self):
        self.response(200 if self.local_origin() else 403, {})

    def do_GET(self):
        if not self.authorized():
            self.response(403, {})
        elif self.path == "/connection":
            self.response(200, {"available": True})
        elif self.path == "/jobs":
            self.response(200, {"jobs": self.server.bridge.pending()})
        else:
            self.response(404, {})

    def do_POST(self):
        if not self.authorized():
            self.response(403, {})
            return
        match = re.fullmatch(r"/jobs/([a-f0-9]{32})", self.path)
        if not match:
            self.response(404, {})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 4096:
                raise ValueError
            reply = json.loads(self.rfile.read(length))
            if not isinstance(reply, dict):
                raise ValueError
        except (OSError, ValueError, RecursionError):
            self.response(400, {})
            return
        accepted = self.server.bridge.finish(match[1], reply)
        self.response(200 if accepted else 404, {})
