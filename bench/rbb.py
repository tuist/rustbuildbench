#!/usr/bin/env python3
"""Rust Build Bench harness.

Runs Rust build tools through the same scenarios on the same projects and
writes raw samples, then aggregates them into the results format the site
reads. Standard library only, Python 3.9 or newer. See bench/README.md.

  python3 bench/rbb.py run --tools cargo,sccache --projects ripgrep --runs 10
  python3 bench/rbb.py aggregate results/raw/<run> -o results/<date>.json
"""
import argparse
import datetime
import hashlib
import hmac
import json
import os
import pathlib
import platform
import queue
import random
import resource
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

BENCH = pathlib.Path(__file__).resolve().parent
VERSION = (BENCH / "VERSION").read_text().strip()
SCENARIOS = json.loads((BENCH / "scenarios.json").read_text())
NETWORKS = json.loads((BENCH / "networks.json").read_text())
PROJECTS = json.loads((BENCH / "projects.json").read_text())
AA = "cargo~aa"  # A second Cargo entry, the noise control.
REFERENCES = ["cargo-shared-target", "cargo-ci-cache"]  # Cargo's own best reuse, always measured

# Remote cache: MinIO on loopback, reached only through a shaping proxy that
# simulates the network between the build machine and the cache.
# Each backend listens on loopback and is reached only through its own shaping
# proxy; all proxies share one simulated link. (listen port, backend port)
PORTS = {"s3": (9000, 9100), "http": (8080, 8180), "reapi": (9092, 9192)}
S3 = {"s3_endpoint": "http://127.0.0.1:9000", "http_endpoint": "http://127.0.0.1:8080",
      "reapi_endpoint": "grpc://127.0.0.1:9092", "bucket": "rbb", "s3_key": "rbbaccess",
      "s3_secret": "rbbsecret123", "s3_region": "us-east-1"}


def load_tool(tool_id):
    adapter = json.loads((BENCH / "tools" / f"{tool_id.split('~')[0]}.json").read_text())
    adapter["key"] = tool_id
    return adapter


def sh(cmd, cwd=None, env=None, check=True, quiet=True):
    out = subprocess.DEVNULL if quiet else None
    proc = subprocess.run(cmd, cwd=cwd, env=env, stdout=out, stderr=out)
    if check and proc.returncode != 0:
        raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(map(str, cmd))} in {cwd}")
    return proc.returncode


def fill(value, ctx):
    return value.format(**ctx) if isinstance(value, str) else value


class Accounting:
    """One cgroup v2 per tool (Linux, needs sudo once). Everything a tool starts, including
    daemons that outlive the build, runs in it, so CPU and memory count the daemon's share.
    Without cgroups (macOS) the harness falls back to the build's own process session."""

    ROOT = pathlib.Path("/sys/fs/cgroup/rbb")

    def __init__(self, enable=True):
        self.enabled = False
        if not enable or not pathlib.Path("/sys/fs/cgroup/cgroup.controllers").exists():
            return
        r = self.ROOT
        script = (f"mkdir -p {r}/harness && echo '+cpu +memory' > /sys/fs/cgroup/cgroup.subtree_control"
                  f" && echo '+cpu +memory' > {r}/cgroup.subtree_control"
                  f" && chown -R {os.getuid()}:{os.getgid()} {r} && echo {os.getpid()} > {r}/harness/cgroup.procs")
        self.enabled = sh(["sudo", "-n", "sh", "-c", script], check=False) == 0

    def path(self, key):
        d = self.ROOT / key
        d.mkdir(exist_ok=True)
        return d

    def wrap(self, key, cmd):
        if not self.enabled:
            return cmd
        return ["sh", "-c", 'echo $$ > "$0" && exec "$@"', str(self.path(key) / "cgroup.procs"), *cmd]

    def cpu_s(self, key):
        stat = dict(l.split() for l in (self.path(key) / "cpu.stat").read_text().splitlines())
        return int(stat["usage_usec"]) / 1e6

    def anon_bytes(self, key):
        stat = dict(l.split() for l in (self.path(key) / "memory.stat").read_text().splitlines())
        return int(stat["anon"])

    def kill(self, key):
        """Stop every process the tool left running, such as cache daemons."""
        if not self.enabled:
            return
        d = self.path(key)
        (d / "cgroup.kill").write_text("1")
        for _ in range(100):
            if not (d / "cgroup.procs").read_text().strip():
                return
            time.sleep(0.05)


def tool_env(adapter, ctx, remote):
    env = dict(os.environ)
    env.update({"CARGO_HOME": ctx["cargo_home"], "CARGO_NET_OFFLINE": "true", "CARGO_TERM_COLOR": "never",
                # Default cache locations go inside the tool's store, so cold runs clear them
                # and disk numbers count them. mise keeps its own cache where it was.
                "XDG_CACHE_HOME": f"{ctx['store']}/xdg-cache",
                "MISE_CACHE_DIR": os.environ.get("MISE_CACHE_DIR", str(pathlib.Path.home() / ".cache" / "mise"))})
    env.update({k: fill(v, ctx) for k, v in adapter.get("env", {}).items()})
    if remote:
        env.update({k: fill(v, ctx) for k, v in adapter["remote"]["env"].items()})
    return env


def measure(cmd, cwd, env, log_path, limit, acct, key):
    """Run cmd; return wall time, CPU, and peak memory. With cgroups: CPU and anonymous
    memory of the tool's cgroup, daemons included. Otherwise: user+sys CPU of child
    processes and summed RSS of the build's session."""
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    cg_before = acct.cpu_s(key) if acct.enabled else None
    start = time.monotonic()
    peak, timed_out = 0, False
    with open(log_path, "w") as log:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        done = threading.Event()
        peaks = [0]

        def sample_memory():  # every 100 ms, in its own thread so it never delays the end time
            while not done.is_set():
                peaks[0] = max(peaks[0], acct.anon_bytes(key) if acct.enabled else session_rss(proc.pid))
                done.wait(0.1)

        sampler = threading.Thread(target=sample_memory, daemon=True)
        sampler.start()
        expired = []

        def kill():  # wait(timeout=...) polls in up to 50 ms steps, so a timer enforces the limit
            expired.append(True)
            for sig, grace in ((signal.SIGTERM, 10), (signal.SIGKILL, 0)):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    return
                time.sleep(grace)

        watchdog = threading.Timer(limit, kill)
        watchdog.daemon = True
        watchdog.start()
        proc.wait()  # blocking waitpid: returns as soon as the build exits
        end = time.monotonic()
        watchdog.cancel()
        timed_out = bool(expired)
        done.set()
        sampler.join()
        peak = peaks[0]
    wall = end - start
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
    # ru_maxrss: kilobytes on Linux, bytes on macOS. It is the largest single
    # process, the only figure available where /proc is missing.
    single = after.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    if acct.enabled:
        cpu, single = acct.cpu_s(key) - cg_before, 0
    return {"exit_code": proc.returncode, "timed_out": timed_out, "wall_s": round(wall, 4),
            "cpu_s": round(cpu, 3), "peak_rss_mb": round(max(peak, single) / 2**20, 1)}


def session_rss(sid):
    """Sum of RSS over every process in the session (Linux); 0 elsewhere."""
    total, page = 0, os.sysconf("SC_PAGE_SIZE")
    proc = pathlib.Path("/proc")
    if not proc.exists():
        return 0
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            if int(fields[3]) == sid:  # session id
                total += int(fields[21]) * page
        except (OSError, ValueError, IndexError):
            pass
    return total


def disk_mb(*paths):
    """Allocated blocks. Hard links count once; du cannot see reflinked (cloned) extents,
    so tools that clone files are over-counted, never under-counted."""
    existing = [str(p) for p in paths if pathlib.Path(p).exists()]
    if not existing:
        return 0
    out = subprocess.run(["du", "-sk", "-c", *existing], capture_output=True, text=True).stdout
    return round(int(out.strip().splitlines()[-1].split()[0]) / 1024, 1)


def wait_quiet(max_load, timeout=600):
    """Block until the 1-minute load average is below max_load; return the load seen."""
    deadline = time.time() + timeout
    while os.getloadavg()[0] > max_load and time.time() < deadline:
        time.sleep(5)
    return round(os.getloadavg()[0], 2)


def drop_caches():
    if sys.platform.startswith("linux"):
        sh(["sudo", "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"], check=False)
    elif sys.platform == "darwin":
        sh(["sudo", "purge"], check=False)


# ---------------------------------------------------------------- remote cache

class Link:
    """One simulated network link: a fixed one-way delay and a bandwidth cap shared by
    every connection in each direction, like a real uplink. Packet loss is not simulated.
    Counts bytes, connections, the most connections open at once, and HTTP/1.1 requests
    (gRPC multiplexes requests inside HTTP/2, so they are not counted)."""

    def __init__(self, net):
        self.delay = net["rtt_ms"] / 2000
        self.bytes_per_s = net["bandwidth_mbps"] * 1e6 / 8
        self.free_at = {"up": 0.0, "down": 0.0}
        self.lock = threading.Lock()
        self.bytes = self.connections = self.open = self.peak_open = self.requests = 0

    def send(self, direction, size):
        """Reserve wire time for size bytes; return when the last byte has left."""
        with self.lock:
            start = max(time.monotonic(), self.free_at[direction])
            self.free_at[direction] = start + size / self.bytes_per_s
            self.bytes += size
            done = self.free_at[direction]
        time.sleep(max(0.0, done - time.monotonic()))

    def opened(self, delta):
        with self.lock:
            self.open += delta
            if delta > 0:
                self.connections += 1
                self.peak_open = max(self.peak_open, self.open)

    def counters(self):
        with self.lock:
            return {"bytes": self.bytes, "connections": self.connections, "requests": self.requests}


class ShapingProxy:
    """TCP proxy from one port to a backend. Data is released `delay` after it was read and
    paced by the link's bandwidth, so pipelined transfers behave like a long fat pipe."""

    def __init__(self, owner, listen, target):
        self.owner, self.target = owner, target
        self.server = socket.create_server(("127.0.0.1", listen))
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection(("127.0.0.1", self.target))
            except OSError:
                client.close()
                continue
            link = self.owner.link
            link.opened(1)
            done = threading.Barrier(2, action=lambda: link.opened(-1))
            for src, dst, direction in ((client, upstream, "up"), (upstream, client, "down")):
                q = queue.Queue()
                threading.Thread(target=self.read, args=(src, q, link, direction), daemon=True).start()
                threading.Thread(target=self.write, args=(dst, q, link, direction, done), daemon=True).start()

    def read(self, src, q, link, direction):
        while True:
            try:
                data = src.recv(65536)
            except OSError:
                data = b""
            if direction == "up" and data:
                n = data.count(b" HTTP/1.1\r\n")
                if n:
                    with link.lock:
                        link.requests += n
            q.put((time.monotonic() + link.delay, data))
            if not data:
                return

    def write(self, dst, q, link, direction, done):
        while True:
            due, data = q.get()
            time.sleep(max(0.0, due - time.monotonic()))
            if not data:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                try:
                    done.wait(timeout=3600)
                except threading.BrokenBarrierError:
                    pass
                return
            link.send(direction, len(data))
            try:
                dst.sendall(data)
            except OSError:
                return

    def close(self):
        self.server.close()


class RemoteCache:
    """Remote caches behind one simulated network link: MinIO for S3, and bazel-remote
    for Bazel-style REAPI (gRPC) and plain HTTP caches. No root needed."""

    def __init__(self, work):
        self.work = work
        self.procs = []
        self.link = None
        self.proxies = [ShapingProxy(self, listen, target) for listen, target in PORTS.values()]

    def shape(self, net):
        self.link = Link(net)

    def reset(self):
        """Fresh, empty backends on new data directories."""
        self.stop()
        for name in ("minio-data", "bazel-remote-data"):
            shutil.rmtree(self.work / name, ignore_errors=True)
            (self.work / name).mkdir(parents=True)
        minio, bazel_remote = shutil.which("minio"), shutil.which("bazel-remote")
        if not minio or not bazel_remote:
            raise RuntimeError("minio and bazel-remote must be on PATH (see bench/README.md)")
        env = dict(os.environ, MINIO_ROOT_USER=S3["s3_key"], MINIO_ROOT_PASSWORD=S3["s3_secret"])
        quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        self.procs.append(subprocess.Popen([minio, "server", str(self.work / "minio-data"), "--address",
                                            f"127.0.0.1:{PORTS['s3'][1]}", "--console-address", "127.0.0.1:0",
                                            "--quiet"], env=env, **quiet))
        self.procs.append(subprocess.Popen([bazel_remote, "--dir", str(self.work / "bazel-remote-data"),
                                            "--max_size", "100", "--http_address", f"127.0.0.1:{PORTS['http'][1]}",
                                            "--grpc_address", f"127.0.0.1:{PORTS['reapi'][1]}"], **quiet))
        for url in (f"http://127.0.0.1:{PORTS['s3'][1]}/minio/health/ready", f"http://127.0.0.1:{PORTS['http'][1]}/status"):
            for _ in range(100):
                try:
                    urllib.request.urlopen(url, timeout=2)
                    break
                except OSError:
                    time.sleep(0.3)
        for attempt in range(50):  # MinIO answers 503 for a moment after it reports ready
            try:
                s3_request("PUT", f"/{S3['bucket']}", f"http://127.0.0.1:{PORTS['s3'][1]}")
                break
            except OSError:
                if attempt == 49:
                    raise
                time.sleep(0.3)

    def stop(self):
        for proc in self.procs:
            proc.terminate()
            proc.wait()
        self.procs = []

    def counters(self):
        return self.link.counters()

    def wait_idle(self, quiet=1.0, limit=600):
        """Wait until no bytes cross the link for `quiet` seconds, so uploads a tool
        finishes in the background after its command returns are counted. Returns the
        time spent before the link went quiet."""
        start = last_change = time.monotonic()
        seen = self.link.counters()["bytes"]
        while time.monotonic() - last_change < quiet and time.monotonic() - start < limit:
            time.sleep(0.1)
            now = self.link.counters()["bytes"]
            if now != seen:
                seen, last_change = now, time.monotonic()
        return max(0.0, last_change - start)

    def down(self):
        self.stop()
        for proxy in self.proxies:
            proxy.close()


def s3_request(method, path, endpoint, upload=None, download=None):
    """Minimal AWS Signature V4 request: create a bucket, or stream a file up or down."""
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    payload = "UNSIGNED-PAYLOAD" if upload or download else hashlib.sha256(b"").hexdigest()
    headers = f"host:{endpoint.split('//')[1]}\nx-amz-content-sha256:{payload}\nx-amz-date:{amz_date}\n"
    signed = "host;x-amz-content-sha256;x-amz-date"
    canonical = f"{method}\n{path}\n\n{headers}\n{signed}\n{payload}"
    scope = f"{day}/{S3['s3_region']}/s3/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = ("AWS4" + S3["s3_secret"]).encode()
    for part in (day, S3["s3_region"], "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers = {"x-amz-date": amz_date, "x-amz-content-sha256": payload,
               "Authorization": f"AWS4-HMAC-SHA256 Credential={S3['s3_key']}/{scope}, SignedHeaders={signed}, Signature={signature}"}
    if upload:
        headers["Content-Length"] = str(os.path.getsize(upload))
        with open(upload, "rb") as body:
            urllib.request.urlopen(urllib.request.Request(f"{endpoint}{path}", data=body, method=method, headers=headers), timeout=3600)
        return
    with urllib.request.urlopen(urllib.request.Request(f"{endpoint}{path}", method=method, headers=headers), timeout=3600) as resp:
        if download:
            with open(download, "wb") as out:
                shutil.copyfileobj(resp, out, 1 << 20)


# ------------------------------------------------------------------- scenarios

class Bench:
    def __init__(self, args):
        self.args = args
        self.work = pathlib.Path(args.work).resolve()
        self.out = pathlib.Path(args.out).resolve()
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "logs").mkdir(exist_ok=True)
        self.cargo_home = self.work / "cargo-home"
        self.remote = None
        self.counter = 0
        self.acct = Accounting(not args.no_cgroups)

    def mirror(self, project):
        path = self.work / "mirrors" / f"{project['id']}.git"
        if not path.exists():
            sh(["git", "clone", "--bare", "--quiet", project["url"], str(path)], quiet=False)
        sh(["git", "-C", str(path), "fetch", "--quiet", "origin", project["commit"]], check=False)
        return path

    def checkout(self, project, adapter, slot, commit, keep_target=True):
        """A clone at commit; keep_target keeps ignored files such as target/."""
        path = self.work / "trees" / project["id"] / adapter["key"] / slot
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            sh(["git", "clone", "--quiet", "--shared", "--no-checkout", str(self.mirror(project)), str(path)])
        sh(["git", "-C", str(path), "checkout", "--quiet", "--force", "--detach", commit])
        sh(["git", "-C", str(path), "clean", "-fdq" if keep_target else "-fdxq"])
        return path

    def churn_commits(self, project):
        """The last churn_commits first-parent commits up to commit, oldest first."""
        out = subprocess.run(["git", "-C", str(self.mirror(project)), "rev-list", "--first-parent",
                              f"-n{project.get('churn_commits', 5)}", project["commit"]],
                             capture_output=True, text=True, check=True).stdout
        return out.split()[::-1]

    def fetch_deps(self, project):
        for commit in {project["parent"], project["commit"], *self.churn_commits(project)}:
            tree = self.checkout(project, {"key": "_fetch"}, "src", commit)
            env = dict(os.environ, CARGO_HOME=str(self.cargo_home))
            sh(["cargo", "fetch", "--locked"], cwd=tree, env=env, quiet=False)

    def ctx(self, project, adapter, tree):
        store = self.work / "stores" / adapter["key"]
        store.mkdir(parents=True, exist_ok=True)
        return {**S3, "store": str(store), "tree": str(tree), "work": str(self.work),
                "cargo_home": str(self.cargo_home), "project": project["id"]}

    def hooks(self, adapter, name, ctx, env, cwd):
        for cmd in adapter.get(name, []):
            sh(self.acct.wrap(adapter["key"], [fill(a, ctx) for a in cmd]), cwd=cwd, env=env, check=False)

    def build(self, project, adapter, tree, remote=False, measured=None):
        ctx = self.ctx(project, adapter, tree)
        env = tool_env(adapter, ctx, remote == "native")
        cmd = self.acct.wrap(adapter["key"], [fill(a, ctx) for a in adapter["build"]] + project.get("build_args", []))
        self.hooks(adapter, "before_build", ctx, env, tree)
        try:
            if measured is None:
                sh(cmd, cwd=tree, env=env)
                return None
            self.counter += 1
            log = self.out / "logs" / f"{self.counter:05d}-{measured}.log"
            return measure(cmd, tree, env, log, self.args.timeout, self.acct, adapter["key"]) | {"log": log.name}
        finally:
            self.hooks(adapter, "after_build", ctx, env, tree)

    def reset_daemons(self, project, adapter, tree):
        """Stop the tool's daemons, through its own stop command and then the cgroup, so
        nothing warm carries over from another sample."""
        ctx = self.ctx(project, adapter, tree)
        self.hooks(adapter, "stop", ctx, tool_env(adapter, ctx, False), tree)
        self.acct.kill(adapter["key"])

    def clear_store(self, project, adapter, tree):
        ctx = self.ctx(project, adapter, tree)
        env = tool_env(adapter, ctx, False)
        self.hooks(adapter, "clear_store", ctx, env, tree)
        shutil.rmtree(ctx["store"], ignore_errors=True)
        pathlib.Path(ctx["store"]).mkdir(parents=True)

    def edit(self, tree, rel):
        """Append a #[used] static with a unique marker. It changes the crate, and the
        marker must appear in the built binary, proving the edit reached the output."""
        marker = f"rbb-edit-{os.urandom(8).hex()}"
        with open(tree / rel, "a") as f:
            f.write(f'\n#[used]\nstatic RBB_EDIT_{marker[9:].upper()}: [u8; {len(marker)}] = *b"{marker}";\n')
        return marker

    def binary(self, project, adapter, tree):
        ctx = self.ctx(project, adapter, tree)
        return pathlib.Path(fill(adapter.get("target_dir", "{tree}/target"), ctx)) / "debug" / project["bin"]

    def check_output(self, project, adapter, tree, marker):
        """Binary size, and for edits whether the edit's marker is in the binary."""
        path = self.binary(project, adapter, tree)
        if not path.exists():
            return {"bin_missing": True}
        out = {"bin_mb": round(path.stat().st_size / 2**20, 2)}
        if marker:
            out["edit_in_output"] = marker.encode() in path.read_bytes()
        return out

    # Tools whose remote cache is a CI cache action (save and restore whole directories)
    # get the same mechanism from the harness: tar, then the S3 store, over the same link.
    def archive_parts(self, adapter, ctx):
        paths = [fill(x, ctx) for x in adapter["remote"]["paths"]]
        return [x for x in paths if not os.path.isabs(x)], [x.lstrip("/") for x in paths if os.path.isabs(x)]

    def archive_key(self, adapter, tree, name):
        """Keyed on Cargo.lock, like rust-cache: an exact hit is restored and not saved again."""
        lock = pathlib.Path(tree) / "Cargo.lock"
        digest = hashlib.sha256(lock.read_bytes() if lock.exists() else b"").hexdigest()[:16]
        return f"/{S3['bucket']}/{adapter['key']}-{name}-{digest}"

    def archive_save(self, project, adapter, tree):
        ctx = self.ctx(project, adapter, tree)
        rel, absolute = self.archive_parts(adapter, ctx)
        folder = self.work / "archives"
        folder.mkdir(exist_ok=True)
        for name, base, items in (("tree", str(tree), rel), ("abs", "/", absolute)):
            items = [i for i in items if (pathlib.Path(base) / i).exists()]
            if not items:
                continue
            tarball = folder / f"{adapter['key']}-{name}.tar.zst"
            sh(self.acct.wrap(adapter["key"], ["tar", "--zstd", "-cf", str(tarball), "-C", base, *items]))
            s3_request("PUT", self.archive_key(adapter, tree, name), S3["s3_endpoint"], upload=tarball)
            tarball.unlink()

    def archive_restore(self, project, adapter, tree):
        """Returns whether anything was restored for this exact key."""
        hit = False
        folder = self.work / "archives"
        folder.mkdir(exist_ok=True)
        for name, base in (("tree", str(tree)), ("abs", "/")):
            tarball = folder / f"{adapter['key']}-{name}.tar.zst"
            try:
                s3_request("GET", self.archive_key(adapter, tree, name), S3["s3_endpoint"], download=tarball)
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    continue
                raise
            sh(self.acct.wrap(adapter["key"], ["tar", "--zstd", "-xf", str(tarball), "-C", base]))
            tarball.unlink()
            hit = True
        return hit

    def sample(self, scenario, project, adapter, run, network=None):
        sid, key, label = scenario["id"], adapter["key"], f"{scenario['id']}-{project['id']}-{adapter['key']}-{run}"
        base = self.work / "trees" / project["id"] / key
        commit, parent = project["commit"], project["parent"]
        bytes_before, marker = None, None
        mode = adapter.get("remote", {}).get("protocol") == "archive" and "archive" or "native"
        base.mkdir(parents=True, exist_ok=True)
        self.reset_daemons(project, adapter, base)
        if sid == "cold":
            tree = self.checkout(project, adapter, "main", commit, keep_target=False)
            self.clear_store(project, adapter, tree)
            if self.args.drop_caches:
                drop_caches()
        elif sid == "noop":
            tree = self.checkout(project, adapter, "main", commit)
            self.build(project, adapter, tree)
        elif sid in ("leaf-edit", "hub-edit"):
            tree = self.checkout(project, adapter, "main", commit)
            self.build(project, adapter, tree)
            marker = self.edit(tree, project["leaf_file" if sid == "leaf-edit" else "hub_file"])
        elif sid == "next-commit":
            tree = self.checkout(project, adapter, "main", parent)
            self.build(project, adapter, tree)
            tree = self.checkout(project, adapter, "main", commit)
        elif sid == "worktree":
            main = self.checkout(project, adapter, "main", commit)
            self.build(project, adapter, main)
            tree = base / f"worktree-{run}"
            sh(["git", "-C", str(main), "worktree", "remove", "--force", str(tree)], check=False)
            shutil.rmtree(tree, ignore_errors=True)
            sh(["git", "-C", str(main), "worktree", "add", "--quiet", "--detach", str(tree), commit])
        elif sid == "churn":
            return self.churn(scenario, project, adapter, run, label)
        elif sid == "fresh-ci":
            if network:
                self.remote.reset()
                warm = self.checkout(project, adapter, "ci-parent", parent, keep_target=False)
                self.clear_store(project, adapter, warm)
                self.build(project, adapter, warm, remote=mode)
                if mode == "archive":
                    self.archive_save(project, adapter, warm)
                self.remote.wait_idle()
                self.reset_daemons(project, adapter, warm)  # a fresh machine runs no daemons
            tree = self.checkout(project, adapter, "ci", commit, keep_target=False)
            self.clear_store(project, adapter, tree)
            if network:
                bytes_before = self.remote.counters()
                self.remote.link.peak_open = self.remote.link.open
        load = wait_quiet(self.args.max_load)
        phases, exact_hit = {}, False
        if network and mode == "archive":
            start = time.monotonic()
            exact_hit = self.archive_restore(project, adapter, tree)
            phases["restore_s"] = time.monotonic() - start
        result = self.build(project, adapter, tree, remote=network and mode, measured=label)
        if network:
            start = time.monotonic()
            if mode == "archive" and result["exit_code"] == 0 and not exact_hit:
                self.archive_save(project, adapter, tree)
            # Uploads a tool finishes in the background count until the last byte; the quiet
            # window used to detect that is not counted.
            phases["save_s"] = time.monotonic() - start + self.remote.wait_idle()
            result["wall_s"] = round(result["wall_s"] + sum(phases.values()), 4)
            result.update({k: round(v, 3) for k, v in phases.items()})
        if result["exit_code"] == 0:
            result.update(self.check_output(project, adapter, tree, marker))
        if bytes_before is not None:
            after = self.remote.counters()
            result.update({f"network_{k}": after[k] - bytes_before[k] for k in after})
            result["network_peak_connections"] = self.remote.link.peak_open
        ctx = self.ctx(project, adapter, tree)
        result["disk_mb"] = disk_mb(self.binary(project, adapter, tree).parent.parent, ctx["store"])
        if sid == "worktree":
            sh(["git", "-C", str(base / "main"), "worktree", "remove", "--force", str(tree)], check=False)
        return {"tool": key, "scenario": sid, "project": project["id"], "network": network,
                "run": run, "round": f"{network or '-'}:{run}", "load": load, **result}

    def churn(self, scenario, project, adapter, run, label):
        """Build consecutive commits, each in a new worktree, then delete the worktrees.

        Measures the summed build time, the peak disk of all live target directories
        plus the tool's store, what is left once the worktrees are gone, and what is
        left after the tool's own collection command (adapter "gc"), if it has one."""
        main = self.checkout(project, adapter, "main", project["commit"])
        self.reset_daemons(project, adapter, main)
        self.clear_store(project, adapter, main)
        commits = self.churn_commits(project)
        ctx = self.ctx(project, adapter, main)
        trees, totals, peak_disk, load = [], {"wall_s": 0.0, "cpu_s": 0.0, "peak_rss_mb": 0.0}, 0.0, None
        status = {"exit_code": 0, "timed_out": False}
        for i, commit in enumerate(commits):
            tree = self.work / "trees" / project["id"] / adapter["key"] / f"churn-{run}-{i}"
            sh(["git", "-C", str(main), "worktree", "remove", "--force", str(tree)], check=False)
            shutil.rmtree(tree, ignore_errors=True)
            sh(["git", "-C", str(main), "worktree", "add", "--quiet", "--detach", str(tree), commit])
            trees.append(tree)
            load = wait_quiet(self.args.max_load) if load is None else load
            r = self.build(project, adapter, tree, measured=f"{label}-{i}")
            totals["wall_s"] += r["wall_s"]
            totals["cpu_s"] += r["cpu_s"]
            totals["peak_rss_mb"] = max(totals["peak_rss_mb"], r["peak_rss_mb"])
            if r["exit_code"] != 0 or r["timed_out"]:
                status = {"exit_code": r["exit_code"], "timed_out": r["timed_out"]}
                break
            peak_disk = max(peak_disk, disk_mb(*{self.binary(project, adapter, t).parent.parent for t in trees}, ctx["store"]))
        for tree in trees:
            sh(["git", "-C", str(main), "worktree", "remove", "--force", str(tree)], check=False)
        sh(["git", "-C", str(main), "worktree", "prune"], check=False)
        left = disk_mb(ctx["store"])
        start = time.monotonic()
        self.hooks(adapter, "gc", ctx, tool_env(adapter, ctx, False), main)
        gc_s = time.monotonic() - start if adapter.get("gc") else None
        return {"tool": adapter["key"], "scenario": scenario["id"], "project": project["id"], "network": None,
                "run": run, "round": f"-:{run}", "load": load, **status, **{k: round(v, 3) for k, v in totals.items()},
                "builds": len(trees), "disk_mb": peak_disk, "disk_left_mb": left,
                "disk_after_gc_mb": disk_mb(ctx["store"]), "gc_s": gc_s and round(gc_s, 2)}

    def run(self):
        tools = [load_tool(t) for t in self.args.tools.split(",")]
        if not any(t["key"] == "cargo" for t in tools):
            tools.insert(0, load_tool("cargo"))
        if not self.args.no_references:  # Cargo's own best reuse, so no tool is compared only with a cold Cargo
            tools += [load_tool(r) for r in REFERENCES if not any(t["key"] == r for t in tools)]
        if not self.args.no_aa:
            tools.append(load_tool(AA))
        for t in tools:
            if t.get("draft") and not self.args.allow_draft:
                sys.exit(f"{t['key']}: adapter is a draft awaiting maintainer review; pass --allow-draft to run it")
        projects = [p for p in PROJECTS if p["id"] in self.args.projects.split(",")]
        scenarios = [s for s in SCENARIOS if s["id"] in self.args.scenarios.split(",")]
        networks = [n for n in NETWORKS if n["id"] in self.args.networks.split(",")]
        self.write_meta(tools, projects, scenarios, networks)
        samples = open(self.out / "samples.jsonl", "a")
        rng = random.Random(self.args.seed)
        try:
            for project in projects:
                self.fetch_deps(project)
                for scenario in scenarios:
                    groups = [(None, tools)]
                    if scenario.get("remote"):
                        if self.remote is None:
                            self.remote = RemoteCache(self.work)
                        remote_tools = [t for t in tools if t.get("remote")]
                        # Cargo runs inside every network group, so each round pairs it with the tools.
                        groups = [(n, [t for t in tools if t.get("baseline")] + remote_tools) for n in networks]
                    for network, group in groups:
                        if network:
                            self.remote.shape(network)
                        for run in range(1, self.args.runs + 1):
                            order = group[:]
                            rng.shuffle(order)  # interleaved, in a new order every round
                            for adapter in order:
                                try:
                                    net = None if adapter.get("baseline") else network and network["id"]
                                    row = self.sample(scenario, project, adapter, run, net)
                                    row["round"] = f"{network and network['id'] or '-'}:{run}"
                                except Exception as error:  # a failed sample stays in the data
                                    row = {"tool": adapter["key"], "scenario": scenario["id"], "project": project["id"],
                                           "network": network and network["id"], "run": run, "error": str(error)}
                                if adapter.get("baseline"):  # Cargo has no remote cache; the link does not apply
                                    row["network"] = None
                                samples.write(json.dumps(row) + "\n")
                                samples.flush()
                                print(json.dumps(row), flush=True)
        finally:
            samples.close()
            if self.remote:
                self.remote.down()

    def write_meta(self, tools, projects, scenarios, networks):
        versions = {}
        for t in tools:
            if t["key"] == AA:
                continue
            try:
                out = subprocess.run(t["version"], capture_output=True, text=True, timeout=30)
                versions[t["key"]] = (out.stdout or out.stderr).strip().splitlines()[0]
            except (OSError, IndexError, subprocess.TimeoutExpired):
                versions[t["key"]] = "unknown"
        # The compiler each tool really gets, with its own environment (toolchain overrides).
        rustc = {}
        for t in tools:
            ctx = {**S3, "store": str(self.work / "stores" / t["key"]), "tree": "", "work": str(self.work),
                   "cargo_home": str(self.cargo_home), "project": ""}
            out = subprocess.run(["rustc", "-V"], capture_output=True, text=True, env=tool_env(t, ctx, False))
            rustc[t["key"]] = out.stdout.strip() or "unknown"
        meta = {"benchmark_version": VERSION, "started": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "host": host_info(), "argv": sys.argv[1:], "tools": [t["key"] for t in tools], "versions": versions, "rustc": rustc,
                "accounting": "cgroup" if self.acct.enabled else "session",
                "projects": [p["id"] for p in projects], "scenarios": [s["id"] for s in scenarios],
                "networks": [n["id"] for n in networks], "runs": self.args.runs, "seed": self.args.seed}
        (self.out / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")


def host_info():
    info = {"os": platform.platform(), "machine": platform.machine(), "cpus": os.cpu_count(), "python": platform.python_version()}
    try:
        info["rustc"] = subprocess.run(["rustc", "-vV"], capture_output=True, text=True).stdout.strip()
    except OSError:
        pass
    cpuinfo = pathlib.Path("/proc/cpuinfo")
    if cpuinfo.exists():
        info["cpu"] = next((l.split(":", 1)[1].strip() for l in cpuinfo.read_text().splitlines() if l.startswith("model name")), None)
        info["mem_gb"] = round(int(pathlib.Path("/proc/meminfo").read_text().split()[1]) / 2**20, 1)
        governor = pathlib.Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
        info["governor"] = governor.read_text().strip() if governor.exists() else None
    elif sys.platform == "darwin":
        info["cpu"] = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip()
    return info


# ------------------------------------------------------------------- aggregate

def interval(pairs, rng, n=2000):
    """95% bootstrap interval of the median per-round ratio. Runs are interleaved, so a
    tool's run and Cargo's run in the same round shared the machine's state; pairing them
    removes drift that independent resampling would count as noise."""
    ratios = [t / b for t, b in pairs]
    meds = sorted(statistics.median(rng.choices(ratios, k=len(ratios))) for _ in range(n))
    return meds[int(0.025 * n)], meds[int(0.975 * n) - 1]


def aggregate(args):
    rng = random.Random(0)
    raw_dirs = [pathlib.Path(p) for p in args.raw]
    metas = [json.loads((d / "meta.json").read_text()) for d in raw_dirs]
    rows = []
    for i, d in enumerate(raw_dirs):  # rounds pair runs within one raw directory only
        for line in (d / "samples.jsonl").read_text().splitlines():
            if line.strip():
                r = json.loads(line)
                r["round"] = f"{i}/{r.get('round', '-:%s' % r['run'])}"
                rows.append(r)
    tools = sorted({r["tool"] for r in rows} - {AA}, key=lambda t: (t != "cargo", t))
    cells = {}
    for r in rows:
        cells.setdefault((r["tool"], r["scenario"], r["project"], r["network"]), []).append(r)
    results, noise = [], {}
    used_scenarios = {r["scenario"] for r in rows}
    used_projects = {r["project"] for r in rows}
    used_networks = {r["network"] for r in rows if r["network"]}
    for (tool, scenario, project, network), samples in sorted(cells.items(), key=lambda kv: [str(x) for x in kv[0]]):
        ok = [s for s in samples if s.get("exit_code") == 0 and not s.get("timed_out")]
        base_rows = [s for s in cells.get(("cargo", scenario, project, None), []) if s.get("exit_code") == 0]
        base = [s["wall_s"] for s in base_rows]
        base_by_round = {s["round"]: s["wall_s"] for s in base_rows}
        failed = len(samples) - len(ok)
        if not ok or not base:
            entry = {"tool": tool, "scenario": scenario, "project": project, "network": network, "status": "failed",
                     "runs": len(samples), "failed_runs": failed}
        else:
            walls = [s["wall_s"] for s in ok]
            pairs = [(s["wall_s"], base_by_round[s["round"]]) for s in ok if s["round"] in base_by_round]
            pairs = pairs or [(w, statistics.median(base)) for w in walls]
            lo, hi = interval(pairs, rng)
            ratio = statistics.median(t / b for t, b in pairs)
            med = statistics.median(walls)
            entry = {"tool": tool, "scenario": scenario, "project": project, "network": network, "status": "ok",
                     "runs": len(ok), "failed_runs": failed,
                     "wall_s": {"median": round(med, 3), "lo": round(min(walls), 3), "hi": round(max(walls), 3)},
                     "ratio": {"median": round(ratio, 3), "lo": round(lo, 3), "hi": round(hi, 3)},
                     "cpu_s": round(statistics.median(s["cpu_s"] for s in ok), 2),
                     "peak_rss_mb": round(statistics.median(s["peak_rss_mb"] for s in ok)),
                     "disk_mb": round(statistics.median(s["disk_mb"] for s in ok), 1)}
            if any("edit_in_output" in s for s in ok) and not all(s.get("edit_in_output", True) for s in ok):
                entry["status"] = "incorrect"  # the edit never reached the binary: a stale or wrong output
                entry["note"] = f"Edit missing from the output in {sum(not s.get('edit_in_output', True) for s in ok)} of {len(ok)} runs"
            base_bin = [s["bin_mb"] for s in base_rows if "bin_mb" in s]
            bins = [s["bin_mb"] for s in ok if "bin_mb" in s]
            if bins and base_bin:
                entry["output_ratio"] = round(statistics.median(bins) / statistics.median(base_bin), 3)
            for k in ("disk_left_mb", "disk_after_gc_mb"):
                if any(k in s for s in ok):
                    entry[k] = round(statistics.median(s[k] for s in ok), 1)
            if any("network_bytes" in s for s in ok):
                entry["network_mb"] = round(statistics.median(s.get("network_bytes", 0) for s in ok) / 2**20, 1)
                for k in ("requests", "connections", "peak_connections"):
                    entry[f"network_{k}"] = round(statistics.median(s.get(f"network_{k}", 0) for s in ok))
        if tool == AA:
            if entry["status"] == "ok":
                spread = max(entry["ratio"]["hi"] - 1, 1 - entry["ratio"]["lo"], abs(entry["ratio"]["median"] - 1))
                noise[scenario] = max(noise.get(scenario, 0), round(spread, 3))
            continue
        results.append(entry)
    # Tools with no remote support get an explicit row in remote scenarios.
    for s in SCENARIOS:
        if s["id"] in used_scenarios and s.get("remote"):
            for tool in tools:
                adapter = load_tool(tool)
                if adapter.get("baseline") or adapter.get("remote"):
                    continue
                for project in used_projects:
                    for network in sorted(used_networks):
                        results.append({"tool": tool, "scenario": s["id"], "project": project, "network": network,
                                        "status": "unsupported", "note": "No remote cache"})
    versions, rustc = {}, {}
    for m in metas:
        versions.update(m["versions"])
        rustc.update(m.get("rustc", {}))
    tool_meta = []
    for tool in tools:
        a = load_tool(tool)
        tool_meta.append({k: a[k] for k in ("id", "name", "category", "repo", "license", "approach", "baseline", "reference",
                                            "tuist", "experimental", "notes", "homepage", "gc_policy", "gc_mode", "remote_protocols", "prefetch",
                                            "prefetch_notes") if k in a}
                         | {"version": versions.get(tool, "unknown"), "remote": bool(a.get("remote")),
                            "rustc": rustc.get(tool, "unknown"),
                            "different_toolchain": rustc.get(tool) != rustc.get("cargo")})
    data = {"sample": False, "benchmark_version": metas[0]["benchmark_version"],
            "run_date": max(m["started"] for m in metas)[:10],
            "accounting": metas[0].get("accounting", "session"),
            "hosts": [{"id": m["host"]["machine"], "name": f"{m['host'].get('cpu')} · {m['host']['cpus']} CPUs · {m['host']['os']}"} for m in metas[:1]],
            "projects": [{k: p[k] for k in ("id", "name", "repo", "commit")} for p in PROJECTS if p["id"] in used_projects],
            "scenarios": [s for s in SCENARIOS if s["id"] in used_scenarios],
            "network_profiles": [n for n in NETWORKS if n["id"] in used_networks],
            "tools": tool_meta,
            "noise": [{"scenario": k, "aa_spread": v} for k, v in sorted(noise.items())],
            "results": results}
    pathlib.Path(args.output).write_text(json.dumps(data, indent=1) + "\n")
    print(f"wrote {len(results)} results to {args.output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="measure tools and append raw samples")
    run.add_argument("--tools", required=True, help="comma-separated adapter ids from bench/tools")
    run.add_argument("--projects", default=",".join(p["id"] for p in PROJECTS))
    run.add_argument("--scenarios", default=",".join(s["id"] for s in SCENARIOS))
    run.add_argument("--networks", default=",".join(n["id"] for n in NETWORKS))
    run.add_argument("--runs", type=int, default=10)
    run.add_argument("--work", default=os.environ.get("RBB_WORK", "/var/tmp/rbb"))
    run.add_argument("--out", default=f"results/raw/{datetime.date.today()}-{platform.machine()}")
    run.add_argument("--timeout", type=float, default=3600, help="seconds before a build is killed")
    run.add_argument("--max-load", type=float, default=1.0, help="wait until the load average is below this")
    run.add_argument("--drop-caches", action="store_true", help="drop the OS page cache before cold builds (sudo)")
    run.add_argument("--no-aa", action="store_true", help="skip the Cargo-against-Cargo noise control")
    run.add_argument("--allow-draft", action="store_true", help="run adapters not yet reviewed by their maintainers")
    run.add_argument("--seed", type=int, default=1)
    run.add_argument("--no-references", action="store_true", help="skip Cargo's reference configurations")
    run.add_argument("--no-cgroups", action="store_true", help="count CPU and memory by process session only")
    agg = sub.add_parser("aggregate", help="turn raw samples into the site's results format")
    agg.add_argument("raw", nargs="+", help="raw output directories")
    agg.add_argument("-o", "--output", required=True)
    args = parser.parse_args()
    if args.command == "run":
        Bench(args).run()
    else:
        aggregate(args)


if __name__ == "__main__":
    main()
