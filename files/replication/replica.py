import base64
import http.server
import json
import os
import queue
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
ALONE = re.compile(r"\bBASE\b|_:", re.IGNORECASE)
GROUP_BYTES = 3 << 20
GROUP_ENTRIES = 500
READY_PORT = int(os.environ.get("READY_PORT", "9091"))
MAX_AGE = int(os.environ.get("MAX_AGE_SECONDS", "8"))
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
    log("%s applying from log byte %d" % (NAME, offset))

    while True:
        q = queue.Queue()
        threading.Thread(target=read_log, args=(offset, state["base"], q), daemon=True).start()
        failed = None
        while failed is None:
            items = [q.get()]
            while len(items) < GROUP_ENTRIES:
                try:
                    items.append(q.get_nowait())
                except queue.Empty:
                    break
            group, size = [], 0
            for kind, end, text in items:
                if kind == "error":
                    failed = text
                    break
                if kind == "truncated":
                    flush(group)
                    stall("the master's log no longer matches this replica")
                entry = json.loads(text)
                if "Query" in entry and entry["Query"]["target"] == "RdfStore":
                    qq = entry["Query"]
                    params = {k: v for k, v in (("using-graph-uri", qq["default_graph_iris"]),
                                                ("using-named-graph-uri", qq["named_graph_iris"])) if v}
                    body = qq["query"].rstrip().rstrip(";")
                    if params or ALONE.search(body):
                        flush(group)
                        group, size = [], 0
                        if params:
                            apply(qq["query"], params, end)
                            apply(SELF % end, None, end)
                        else:
                            apply(body + "\n;\n" + SELF % end, None, end)
                        note_clock([body])
                    else:
                        if group and size + len(body) > GROUP_BYTES:
                            flush(group)
                            group, size = [], 0
                        group.append((end, body))
                        size += len(body)
                elif "GraphStoreProtocol" in entry:
                    flush(group)
                    stall("a graph store protocol write at log byte %d cannot be replayed" % end)
                offset = end
            flush(group)
        log("following the master failed: %s, reconnecting" % failed)
        time.sleep(1)


def read_log(offset, base, q):
    try:
        stream = source("/log?from=%d&base=%s" % (offset, base), 20)
        for raw in stream:
            line = raw.decode().rstrip("\n")
            if line == "HEARTBEAT":
                continue
            if line == "TRUNCATED":
                q.put(("truncated", None, None))
                return
            end, _, text = line.partition("\t")
            q.put(("entry", int(end), text))
        q.put(("error", None, "the stream ended"))
    except Exception as e:
        q.put(("error", None, str(e)))


def note_clock(bodies):
    clocks = [int(m.group(1)) for b in bodies for m in [CLOCK.search(b)] if m]
    if clocks:
        with open(RUN + "/clock.tmp", "w") as f:
            f.write(str(max(clocks)))
        os.rename(RUN + "/clock.tmp", RUN + "/clock")
        health["clock"] = max(clocks)


def flush(group):
    if not group:
        return
    last = group[-1][0]
    update = "\n;\n".join(b for _, b in group) + "\n;\n" + SELF % last
    while True:
        t0 = time.time()
        status, _ = local("/update", update, "application/sparql-update", None, timeout=3600)
        took = time.time() - t0
        if status in (200, 204):
            if took > 5 or len(group) > 50:
                log("applied %d updates (%.1f MB) up to log byte %d in %.1fs" % (len(group), len(update) / 2**20, last, took))
            break
        if isinstance(status, int) and 400 <= status < 500:
            log("a group of %d updates was refused (%s), applying them one by one" % (len(group), status))
            for end, body in group:
                apply(body + "\n;\n" + SELF % end, None, end)
            break
        log("a group of %d updates failed (%s), retrying" % (len(group), status))
        time.sleep(0.5)
    note_clock([b for _, b in group])


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    main()
