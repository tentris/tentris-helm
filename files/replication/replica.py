import base64
import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

SOURCE = os.environ["REPLICATION_SOURCE"]
AUTH = "Basic " + base64.b64encode(
    ("%s:%s" % (os.environ["TENTRIS_USERNAME"], os.environ["TENTRIS_PASSWORD"])).encode()).decode()
NAME = os.environ["POD_NAME"]
DATA, DB, STAGING, OLD = "/data", "/data/db", "/data/staging", "/data/old"
STATE = "/data/replication.json"
RUN = "/run/replication"
LOCAL = os.environ.get("TENTRIS_LOCAL", "http://127.0.0.1:9090")
CLOCK = re.compile(r"<urn:replication:at> (\d+)")
READY_PORT = int(os.environ.get("READY_PORT", "9091"))
MAX_AGE = int(os.environ.get("MAX_AGE_SECONDS", "8"))
INTERVAL = int(os.environ.get("REPLICATION_INTERVAL", "60"))
MERGE_BYTES = int(os.environ.get("MERGE_BYTES", str(16 << 20)))
READ_AHEAD = 4 * MERGE_BYTES
INSERT_DATA = re.compile(r"\s*INSERT\s+DATA\s*\{(.*)\}\s*", re.DOTALL)
ALONE = re.compile(r"\bBASE\b|\bPREFIX\b|_:", re.IGNORECASE)
CLOCK_UPDATE = re.compile(r"\s*DELETE WHERE \{ <urn:replication:clock> <urn:replication:at> \?t \} ; "
                          r"INSERT DATA \{ <urn:replication:clock> <urn:replication:at> (\d+) \}\s*")
health = {"started": False, "clock": None}
SELF = ("DELETE WHERE { GRAPH <urn:replica:state> { <urn:replica:self> <urn:replica:offset> ?o } } ; "
        "INSERT DATA { GRAPH <urn:replica:state> { <urn:replica:self> <urn:replica:offset> %d } }")


def log(msg):
    print(time.strftime("%H:%M:%S ", time.gmtime()) + msg, flush=True)


def source(path, timeout):
    req = urllib.request.Request(SOURCE + path, headers={"Authorization": AUTH})
    return urllib.request.urlopen(req, timeout=timeout)


def local(path, body, ctype, params=None, timeout=30):
    q = ("?" + urllib.parse.urlencode(params, doseq=True)) if params else ""
    headers = {"Authorization": AUTH, "Content-Type": ctype}
    if path == "/sparql":
        headers["Accept"] = "text/csv"
    req = urllib.request.Request(LOCAL + path + q, data=body.encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        return type(e).__name__, ""


def read_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_state(state):
    with open(STATE + ".tmp", "w") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.rename(STATE + ".tmp", STATE)


def take(stream, n):
    buf = bytearray()
    while len(buf) < n:
        part = stream.read(n - len(buf))
        if not part:
            raise IOError("the bootstrap stream ended early")
        buf += part
    return bytes(buf)


def bootstrap():
    t0 = time.time()
    for path in (STAGING, OLD):
        if os.path.exists(path):
            shutil.rmtree(path)
    os.mkdir(STAGING, 0o700)
    stream = source("/bootstrap", 120)
    fd, size, written = None, 0, 0
    while True:
        h = json.loads(take(stream, int.from_bytes(take(stream, 4), "big")))
        t = h["t"]
        if t == "d":
            os.mkdir(os.path.join(STAGING, h["p"]), 0o700)
        elif t == "l":
            os.symlink(h["to"], os.path.join(STAGING, h["p"]))
        elif t == "f":
            fd = os.open(os.path.join(STAGING, h["p"]), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            size = h["s"]
        elif t == "c":
            data = zlib.decompress(take(stream, h["n"]))
            os.pwrite(fd, data, h["o"])
            written += len(data)
        elif t == "e":
            os.ftruncate(fd, size)
            os.close(fd)
        elif t == "x":
            info = h
            break
    if not info["unchanged"]:
        raise IOError("the master took a snapshot during the copy")
    t1 = time.time()
    subprocess.run(["tentris", "--datastore-path", STAGING, "repair"], cwd=DATA,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    t2 = time.time()
    if os.path.exists(DB):
        os.rename(DB, OLD)
        shutil.rmtree(OLD)
    os.rename(STAGING, DB)
    write_state({"base": info["base"], "offset": info["log_offset"], "fresh": True})
    log("bootstrapped at log byte %d: copy %.1fs (%d bytes sent, %d written), rebuild %.1fs"
        % (info["log_offset"], t1 - t0, info["sent"], written, t2 - t1))


class Checks(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path == "/started":
            ok = health["started"]
        elif self.path == "/ready":
            clock = health["clock"]
            ok = clock is not None and int(time.time()) - clock <= MAX_AGE
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"ok\n" if ok else b"not yet\n"
        self.send_response(200 if ok else 503)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve_checks():
    server = http.server.ThreadingHTTPServer(("0.0.0.0", READY_PORT), Checks)
    server.daemon_threads = True
    server.serve_forever()


def stall(reason):
    log(reason + ", this replica stops serving until its pod restarts")
    state = read_state() or {}
    state["rebootstrap"] = True
    write_state(state)
    health["clock"] = None
    try:
        os.remove(RUN + "/clock")
    except OSError:
        pass
    while True:
        time.sleep(60)
        log("waiting for a pod restart to bootstrap again (" + reason + ")")


def apply(update, params, end=None):
    tries = 0
    while True:
        t0 = time.time()
        status, _ = local("/update", update, "application/sparql-update", params, timeout=3600)
        took = time.time() - t0
        if status in (200, 204):
            if took > 5:
                log("update at log byte %s took %.1fs" % (end, took))
            return
        tries += 1
        if tries in (1, 10) or tries % 100 == 0:
            log("local update failed (%s), retrying" % status)
        time.sleep(0.5)


def main():
    os.makedirs(RUN, exist_ok=True)
    threading.Thread(target=serve_checks, daemon=True).start()
    state = read_state()
    if not state or state.get("rebootstrap") or not os.path.isdir(DB):
        while True:
            try:
                bootstrap()
                break
            except Exception as e:
                log("bootstrap failed: %s, trying again" % e)
                time.sleep(5)
        state = read_state()
    open(RUN + "/started", "w").close()
    health["started"] = True

    while True:
        try:
            if urllib.request.urlopen(LOCAL + "/health/ready", timeout=2).status == 200:
                break
        except Exception:
            pass
        time.sleep(0.5)
    offset = state["offset"]
    if not state.get("fresh"):
        status, body = local("/sparql", "SELECT ?o WHERE { GRAPH <urn:replica:state> { <urn:replica:self> <urn:replica:offset> ?o } }",
                             "application/sparql-query")
        rows = body.strip().splitlines()[1:]
        if status == 200 and rows:
            offset = int(rows[0].strip().strip('"'))
    else:
        apply(SELF % offset, None)
        state["fresh"] = False
        write_state(state)
    log("%s applying from log byte %d, every %ds" % (NAME, offset, INTERVAL))

    while True:
        buf = Buffer(READ_AHEAD)
        threading.Thread(target=read_log, args=(offset, state["base"], buf), daemon=True).start()
        failed = None
        while failed is None:
            started = time.time()
            items, behind = buf.take()
            if items:
                offset, failed = cycle(items, offset)
            if not behind:
                time.sleep(max(0.0, started + INTERVAL - time.time()))
        log("following the master failed: %s, reconnecting" % failed)
        time.sleep(1)


class Buffer:
    """Holds the entries read ahead; the reader waits while it holds at least `limit` bytes."""

    def __init__(self, limit):
        self.cv = threading.Condition()
        self.items = []
        self.size = 0
        self.limit = limit

    def put(self, item, size=0):
        with self.cv:
            while self.size >= self.limit:
                self.cv.wait()
            self.items.append(item)
            self.size += size

    def take(self):
        with self.cv:
            items, full = self.items, self.size >= self.limit
            self.items, self.size = [], 0
            self.cv.notify_all()
            return items, full


def read_log(offset, base, buf):
    try:
        stream = source("/log?from=%d&base=%s" % (offset, base), 20)
        for raw in stream:
            line = raw.decode().rstrip("\n")
            if line == "HEARTBEAT":
                continue
            if line == "TRUNCATED":
                buf.put(("truncated", None, None))
                return
            end, _, text = line.partition("\t")
            buf.put(("entry", int(end), text), len(text))
        buf.put(("error", None, "the stream ended"))
    except Exception as e:
        buf.put(("error", None, str(e)))


def set_clock(value):
    with open(RUN + "/clock.tmp", "w") as f:
        f.write(str(value))
    os.rename(RUN + "/clock.tmp", RUN + "/clock")
    health["clock"] = value


def cycle(items, offset):
    """Applies the entries in order. Consecutive INSERT DATA become one INSERT DATA, clock updates only the newest."""
    t0 = time.time()
    inserts, size, clock, done, commits, applied = [], 0, None, offset, 0, 0
    failed = None

    def flush():
        nonlocal inserts, size, clock, done, commits
        if not inserts and clock is None and done == offset_saved[0]:
            return
        parts = []
        if inserts:
            parts.append("INSERT DATA {\n" + "\n".join(b for _, b in inserts) + "\n}")
        if clock is not None:
            parts.append("DELETE WHERE { <urn:replication:clock> <urn:replication:at> ?t } ; "
                         "INSERT DATA { <urn:replication:clock> <urn:replication:at> %d }" % clock)
        parts.append(SELF % done)
        update = "\n;\n".join(parts)
        while True:
            status, _ = local("/update", update, "application/sparql-update", None, timeout=3600)
            if status in (200, 204):
                break
            if isinstance(status, int) and 400 <= status < 500:
                log("a merged update of %d inserts was refused (%s), applying them one by one" % (len(inserts), status))
                for end, body in inserts:
                    apply("INSERT DATA {\n" + body + "\n}\n;\n" + SELF % end, None, end)
                rest = parts[1:] if inserts else parts
                apply("\n;\n".join(rest), None, done)
                break
            log("a merged update failed (%s), retrying" % status)
            time.sleep(1)
        commits += 1
        offset_saved[0] = done
        if clock is not None:
            set_clock(clock)
        inserts, size, clock = [], 0, None

    offset_saved = [offset]
    for kind, end, text in items:
        if kind == "error":
            failed = text
            break
        if kind == "truncated":
            flush()
            stall("the master's log no longer matches this replica")
        entry = json.loads(text)
        applied += 1
        if "Query" in entry and entry["Query"]["target"] == "RdfStore":
            qq = entry["Query"]
            body = qq["query"]
            params = {k: v for k, v in (("using-graph-uri", qq["default_graph_iris"]),
                                        ("using-named-graph-uri", qq["named_graph_iris"])) if v}
            c = None if params else CLOCK_UPDATE.fullmatch(body)
            m = None if params or ALONE.search(body) else INSERT_DATA.fullmatch(body)
            if c:
                clock = int(c.group(1))
            elif m:
                part = m.group(1).strip()
                if part:
                    if not part.endswith("."):
                        part += " ."
                    if inserts and size + len(part) > MERGE_BYTES:
                        flush()
                    inserts.append((end, part))
                    size += len(part)
            else:
                flush()
                if params:
                    apply(body, params, end)
                    apply(SELF % end, None, end)
                else:
                    apply(body.rstrip().rstrip(";") + "\n;\n" + SELF % end, None, end)
                commits += 1
                offset_saved[0] = end
                n = CLOCK.search(body)
                if n:
                    set_clock(int(n.group(1)))
        elif "GraphStoreProtocol" in entry:
            flush()
            stall("a graph store protocol write at log byte %d cannot be replayed" % end)
        done = end
    flush()
    took = time.time() - t0
    lag = (int(time.time()) - health["clock"]) if health["clock"] else None
    log("cycle: %d log entries in %d transactions up to log byte %d in %.1fs, %s behind" % (
        applied, commits, done, took, ("%ds" % lag) if lag is not None else "?"))
    return done, failed


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    main()
