import base64
import hashlib
import http.server
import json
import os
import signal
import stat
import threading
import time
import urllib.request
import zlib

DS = "/data/db"
LOG = os.path.join(DS, "transaction-log")
AUTH = "Basic " + base64.b64encode(
    ("%s:%s" % (os.environ["TENTRIS_USERNAME"], os.environ["TENTRIS_PASSWORD"])).encode()).decode()
PORT = int(os.environ.get("REPLICATION_PORT", "9081"))
LOCAL = os.environ.get("TENTRIS_LOCAL", "http://127.0.0.1:9080")


def log(msg):
    print(time.strftime("%H:%M:%S ", time.gmtime()) + msg, flush=True)


def clock():
    failing = False
    while True:
        t = int(time.time())
        body = ("DELETE WHERE { <urn:replication:clock> <urn:replication:at> ?t } ; "
                "INSERT DATA { <urn:replication:clock> <urn:replication:at> %d }" % t).encode()
        req = urllib.request.Request(LOCAL + "/update", data=body, method="POST",
                                     headers={"Authorization": AUTH, "Content-Type": "application/sparql-update"})
        try:
            urllib.request.urlopen(req, timeout=600).read()
            if failing:
                log("clock writes work again")
            failing = False
        except Exception as e:
            if not failing:
                log("clock write failed: %s" % e)
            failing = True
        time.sleep(max(0.0, t + 1 - time.time()))


def base_of(fd):
    return hashlib.sha256(os.pread(fd, 4096, 0).split(b"\n", 1)[0]).hexdigest()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.headers.get("Authorization") != AUTH:
            self.send_response(401)
            self.end_headers()
            return
        path, _, query = self.path.partition("?")
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        try:
            if path == "/bootstrap":
                self.bootstrap()
            elif path == "/log":
                self.follow(int(params.get("from", "0")), params.get("base", ""))
            else:
                self.send_response(404)
                self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def put(self, header, data=b""):
        raw = json.dumps(header).encode()
        self.wfile.write(len(raw).to_bytes(4, "big") + raw + data)

    def bootstrap(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        t0 = time.time()
        snap = os.readlink(os.path.join(DS, "snapshot-auto-latest"))
        names = []
        for root, dirs, files in os.walk(os.path.join(DS, snap)):
            dirs.sort()
            rel = os.path.relpath(root, DS)
            names.append(rel)
            names += [os.path.join(rel, f) for f in sorted(files)]
        names += ["snapshot-auto-latest", "transaction-log", "transaction-log-index", "transaction-log-version"]
        names += sorted(n for n in os.listdir(DS) if n.startswith("supplementary-file-"))
        sent, log_offset, base = 0, 0, ""
        for rel in names:
            path = os.path.join(DS, rel)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                self.put({"t": "l", "p": rel, "to": os.readlink(path)})
            elif stat.S_ISDIR(st.st_mode):
                self.put({"t": "d", "p": rel})
            else:
                size = st.st_size
                self.put({"t": "f", "p": rel, "s": size})
                fd = os.open(path, os.O_RDONLY)
                off = 0
                while off < size:
                    try:
                        start = os.lseek(fd, off, os.SEEK_DATA)
                    except OSError:
                        break
                    if start >= size:
                        break
                    end = min(os.lseek(fd, start, os.SEEK_HOLE), size)
                    while start < end:
                        chunk = os.pread(fd, min(end - start, 4 << 20), start)
                        if chunk.count(0) != len(chunk):
                            packed = zlib.compress(chunk, 1)
                            self.put({"t": "c", "o": start, "n": len(packed)}, packed)
                            sent += len(packed)
                        start += len(chunk)
                    off = end
                if rel == "transaction-log":
                    tail = os.pread(fd, min(size, 1 << 20), max(0, size - (1 << 20)))
                    if b"\n" in tail:
                        log_offset = max(0, size - len(tail)) + tail.rfind(b"\n") + 1
                    base = base_of(fd)
                os.close(fd)
                self.put({"t": "e"})
        unchanged = os.readlink(os.path.join(DS, "snapshot-auto-latest")) == snap
        self.put({"t": "x", "snapshot": snap, "unchanged": unchanged, "sent": sent,
                  "log_offset": log_offset, "base": base})
        log("bootstrap for %s: %d bytes, log offset %d, %.1fs" % (self.client_address[0], sent, log_offset,
                                                                  time.time() - t0))

    def follow(self, off, base):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        fd = os.open(LOG, os.O_RDONLY)
        log("follower %s from log byte %d" % (self.client_address[0], off))
        try:
            last = time.time()
            while True:
                size = os.fstat(fd).st_size
                if size < off or base_of(fd) != base or os.stat(LOG).st_ino != os.fstat(fd).st_ino:
                    self.wfile.write(b"TRUNCATED\n")
                    self.wfile.flush()
                    log("follower %s: the log no longer matches, told it to bootstrap" % self.client_address[0])
                    return
                if size > off:
                    data = os.pread(fd, size - off, off)
                    start, out = 0, []
                    while True:
                        nl = data.find(b"\n", start)
                        if nl < 0:
                            break
                        out.append(b"%d\t%s\n" % (off + nl + 1, data[start:nl]))
                        start = nl + 1
                    if out:
                        self.wfile.write(b"".join(out))
                        self.wfile.flush()
                        last = time.time()
                    off += start
                if time.time() - last > 5:
                    self.wfile.write(b"HEARTBEAT\n")
                    self.wfile.flush()
                    last = time.time()
                time.sleep(0.1)
        finally:
            os.close(fd)
            log("follower %s left at log byte %d" % (self.client_address[0], off))


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    threading.Thread(target=clock, daemon=True).start()
    server = http.server.ThreadingHTTPServer(("", PORT), Handler)
    server.daemon_threads = True
    log("serving replication on port %d" % PORT)
    server.serve_forever()
