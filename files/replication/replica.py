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
        try:
            stream = source("/log?from=%d&base=%s" % (offset, state["base"]), 20)
            for raw in stream:
                line = raw.decode().rstrip("\n")
                if line == "HEARTBEAT":
                    continue
                if line == "TRUNCATED":
                    stall("the master's log no longer matches this replica")
                end, _, text = line.partition("\t")
                end = int(end)
                entry = json.loads(text)
                if "Query" in entry and entry["Query"]["target"] == "RdfStore":
                    q = entry["Query"]
                    params = {k: v for k, v in (("using-graph-uri", q["default_graph_iris"]),
                                                ("using-named-graph-uri", q["named_graph_iris"])) if v}
                    if params:
                        apply(q["query"], params, end)
                        apply(SELF % end, None, end)
                    else:
                        apply(q["query"].rstrip().rstrip(";") + "\n;\n" + SELF % end, None, end)
                    m = CLOCK.search(q["query"])
                    if m:
                        with open(RUN + "/clock.tmp", "w") as f:
                            f.write(m.group(1))
                        os.rename(RUN + "/clock.tmp", RUN + "/clock")
                        health["clock"] = int(m.group(1))
                elif "GraphStoreProtocol" in entry:
                    stall("a graph store protocol write at log byte %d cannot be replayed" % end)
                offset = end
        except Exception as e:
            log("following the master failed: %s, reconnecting" % e)
            time.sleep(1)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    main()
