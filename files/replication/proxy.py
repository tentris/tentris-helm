import http.client
import http.server
import os
import signal
import time
import urllib.parse

UPSTREAM = urllib.parse.urlsplit(os.environ.get("TENTRIS_LOCAL", "http://127.0.0.1:9090"))
PORT = int(os.environ.get("PROXY_PORT", "9080"))
POD = os.environ.get("POD_NAME", "")
CLOCK = os.environ.get("CLOCK_FILE", "/run/replication/clock")
READ_POSTS = {"/sparql", "/stream", "/shacl", "/login", "/logout"}
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade", "content-length"}


def lag():
    try:
        with open(CLOCK) as f:
            return str(max(0, int(time.time()) - int(f.read().strip())))
    except (OSError, ValueError):
        return "unknown"


class Proxy(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def tag(self):
        self.send_header("X-Tentris-Role", "replica")
        self.send_header("X-Tentris-Pod", POD)
        self.send_header("X-Tentris-Lag", lag())

    def refuse(self):
        body = b"This is a read-only replica. Send writes to the read-write endpoint.\n"
        self.send_response(403)
        self.tag()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            data = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    return bytes(data)
                data += self.rfile.read(size)
                self.rfile.readline()
        length = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(length) if length else None

    def forward(self):
        path = urllib.parse.urlsplit(self.path).path
        if self.command not in ("GET", "HEAD", "OPTIONS") and not (self.command == "POST" and path in READ_POSTS):
            self.body()
            self.refuse()
            return
        data = self.body()
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP and k.lower() != "host"}
        headers["Host"] = UPSTREAM.netloc
        if data is not None:
            headers["Content-Length"] = str(len(data))
        conn = http.client.HTTPConnection(UPSTREAM.hostname, UPSTREAM.port, timeout=3600)
        try:
            conn.request(self.command, self.path, body=data, headers=headers)
            resp = conn.getresponse()
        except OSError:
            self.send_response(502)
            self.tag()
            self.send_header("Content-Length", "0")
            self.end_headers()
            conn.close()
            return
        self.send_response(resp.status, resp.reason)
        for k, v in resp.getheaders():
            if k.lower() not in HOP:
                self.send_header(k, v)
        self.tag()
        length = resp.getheader("Content-Length")
        if self.command == "HEAD" or resp.status in (204, 304):
            self.send_header("Content-Length", length or "0")
            self.end_headers()
        elif length is not None:
            self.send_header("Content-Length", length)
            self.end_headers()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        else:
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.write(b"0\r\n\r\n")
        conn.close()

    do_GET = do_HEAD = do_OPTIONS = do_POST = do_PUT = do_DELETE = do_PATCH = forward


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Proxy)
    server.daemon_threads = True
    server.serve_forever()
