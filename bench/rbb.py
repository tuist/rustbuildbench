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
import urllib.request

BENCH = pathlib.Path(__file__).resolve().parent
VERSION = (BENCH / "VERSION").read_text().strip()
SCENARIOS = json.loads((BENCH / "scenarios.json").read_text())
NETWORKS = json.loads((BENCH / "networks.json").read_text())
PROJECTS = json.loads((BENCH / "projects.json").read_text())
AA = "cargo~aa"  # A second Cargo entry, the noise control.

# Remote cache: MinIO on loopback, reached only through a shaping proxy that
# simulates the network between the build machine and the cache.
MINIO_PORT, PROXY_PORT = 9100, 9000
S3 = {"s3_endpoint": f"http://127.0.0.1:{PROXY_PORT}", "bucket": "rbb", "s3_key": "rbbaccess",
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


def tool_env(adapter, ctx, remote):
    env = dict(os.environ)
    env.update({"CARGO_HOME": ctx["cargo_home"], "CARGO_NET_OFFLINE": "true", "CARGO_TERM_COLOR": "never"})
    env.update({k: fill(v, ctx) for k, v in adapter.get("env", {}).items()})
    if remote:
        env.update({k: fill(v, ctx) for k, v in adapter["remote"]["env"].items()})
    return env


def run_hooks(adapter, name, ctx, env, cwd):
    for cmd in adapter.get(name, []):
        sh([fill(a, ctx) for a in cmd], cwd=cwd, env=env, check=False)


def measure(cmd, cwd, env, log_path, limit):
    """Run cmd; return wall, user+sys CPU of all children, and peak RSS of its session."""
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.monotonic()
    peak, timed_out = 0, False
    with open(log_path, "w") as log:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        while proc.poll() is None:
            peak = max(peak, session_rss(proc.pid))
            if time.monotonic() - start > limit:
                timed_out = True
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                break
            time.sleep(0.1)
        proc.wait()
    wall = time.monotonic() - start
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
    # ru_maxrss: kilobytes on Linux, bytes on macOS. It is the largest single
    # process, the only figure available where /proc is missing.
    single = after.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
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
    """Allocated blocks, so reflinked and hard-linked files are not counted twice within a path."""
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
    every connection in each direction, like a real uplink. Packet loss is not simulated."""

    def __init__(self, net):
        self.delay = net["rtt_ms"] / 2000
        self.bytes_per_s = net["bandwidth_mbps"] * 1e6 / 8
        self.free_at = {"up": 0.0, "down": 0.0}
        self.lock = threading.Lock()
        self.bytes = 0

    def send(self, direction, size):
        """Reserve wire time for size bytes; return when the last byte has left."""
        with self.lock:
            start = max(time.monotonic(), self.free_at[direction])
            self.free_at[direction] = start + size / self.bytes_per_s
            self.bytes += size
            done = self.free_at[direction]
        time.sleep(max(0.0, done - time.monotonic()))


class ShapingProxy:
    """TCP proxy from PROXY_PORT to MinIO. Data is released `delay` after it was read and
    paced by the link's bandwidth, so pipelined transfers behave like a long fat pipe."""

    def __init__(self):
        self.link = None
        self.server = socket.create_server(("127.0.0.1", PROXY_PORT))
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection(("127.0.0.1", MINIO_PORT))
            except OSError:
                client.close()
                continue
            for src, dst, direction in ((client, upstream, "up"), (upstream, client, "down")):
                q = queue.Queue()
                threading.Thread(target=self.read, args=(src, q), daemon=True).start()
                threading.Thread(target=self.write, args=(dst, q, direction), daemon=True).start()

    def read(self, src, q):
        while True:
            try:
                data = src.recv(65536)
            except OSError:
                data = b""
            q.put((time.monotonic() + self.link.delay, data))
            if not data:
                return

    def write(self, dst, q, direction):
        while True:
            due, data = q.get()
            time.sleep(max(0.0, due - time.monotonic()))
            if not data:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                return
            self.link.send(direction, len(data))
            try:
                dst.sendall(data)
            except OSError:
                return

    def close(self):
        self.server.close()


class RemoteCache:
    """An S3-compatible cache (MinIO) behind a simulated network link. No root needed."""

    def __init__(self, work):
        self.data = work / "minio-data"
        self.proc = None
        self.proxy = ShapingProxy()

    def shape(self, net):
        self.proxy.link = Link(net)

    def reset(self):
        """Fresh, empty bucket: restart MinIO on a new data directory."""
        self.stop()
        shutil.rmtree(self.data, ignore_errors=True)
        self.data.mkdir(parents=True)
        minio = shutil.which("minio")
        if not minio:
            raise RuntimeError("minio is not on PATH (see bench/README.md)")
        env = dict(os.environ, MINIO_ROOT_USER=S3["s3_key"], MINIO_ROOT_PASSWORD=S3["s3_secret"])
        self.proc = subprocess.Popen([minio, "server", str(self.data), "--address", f"127.0.0.1:{MINIO_PORT}",
                                      "--console-address", "127.0.0.1:0", "--quiet"], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        direct = f"http://127.0.0.1:{MINIO_PORT}"
        for _ in range(100):
            try:
                urllib.request.urlopen(f"{direct}/minio/health/ready", timeout=2)
                break
            except OSError:
                time.sleep(0.3)
        s3_request("PUT", f"/{S3['bucket']}", direct)

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait()
            self.proc = None

    def bytes(self):
        return self.proxy.link.bytes

    def down(self):
        self.stop()
        self.proxy.close()


def s3_request(method, path, endpoint):
    """Minimal AWS Signature V4 request, enough to create a bucket."""
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    payload = hashlib.sha256(b"").hexdigest()
    headers = f"host:{endpoint.split('//')[1]}\nx-amz-content-sha256:{payload}\nx-amz-date:{amz_date}\n"
    signed = "host;x-amz-content-sha256;x-amz-date"
    canonical = f"{method}\n{path}\n\n{headers}\n{signed}\n{payload}"
    scope = f"{day}/{S3['s3_region']}/s3/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = ("AWS4" + S3["s3_secret"]).encode()
    for part in (day, S3["s3_region"], "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    request = urllib.request.Request(f"{endpoint}{path}", method=method, headers={
        "x-amz-date": amz_date, "x-amz-content-sha256": payload,
        "Authorization": f"AWS4-HMAC-SHA256 Credential={S3['s3_key']}/{scope}, SignedHeaders={signed}, Signature={signature}"})
    urllib.request.urlopen(request, timeout=10)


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

    def fetch_deps(self, project):
        for commit in (project["parent"], project["commit"]):
            tree = self.checkout(project, {"key": "_fetch"}, "src", commit)
            env = dict(os.environ, CARGO_HOME=str(self.cargo_home))
            sh(["cargo", "fetch", "--locked"], cwd=tree, env=env, quiet=False)

    def ctx(self, project, adapter, tree):
        store = self.work / "stores" / adapter["key"]
        store.mkdir(parents=True, exist_ok=True)
        return {**S3, "store": str(store), "tree": str(tree), "work": str(self.work),
                "cargo_home": str(self.cargo_home), "project": project["id"]}

    def build(self, project, adapter, tree, remote=False, measured=None):
        ctx = self.ctx(project, adapter, tree)
        env = tool_env(adapter, ctx, remote)
        cmd = [fill(a, ctx) for a in adapter["build"]] + project.get("build_args", [])
        run_hooks(adapter, "before_build", ctx, env, tree)
        try:
            if measured is None:
                sh(cmd, cwd=tree, env=env)
                return None
            self.counter += 1
            log = self.out / "logs" / f"{self.counter:05d}-{measured}.log"
            return measure(cmd, tree, env, log, self.args.timeout) | {"log": log.name}
        finally:
            run_hooks(adapter, "after_build", ctx, env, tree)

    def clear_store(self, project, adapter, tree):
        ctx = self.ctx(project, adapter, tree)
        env = tool_env(adapter, ctx, False)
        run_hooks(adapter, "clear_store", ctx, env, tree)
        shutil.rmtree(ctx["store"], ignore_errors=True)
        pathlib.Path(ctx["store"]).mkdir(parents=True)

    def edit(self, tree, rel, n):
        """Append an item that changes the crate's code and carries a run marker."""
        with open(tree / rel, "a") as f:
            f.write(f"\n#[allow(dead_code)]\nconst RBB_EDIT_{n}: u32 = {n};\n")

    def sample(self, scenario, project, adapter, run, network=None):
        sid, key, label = scenario["id"], adapter["key"], f"{scenario['id']}-{project['id']}-{adapter['key']}-{run}"
        base = self.work / "trees" / project["id"] / key
        commit, parent = project["commit"], project["parent"]
        bytes_before = None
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
            self.edit(tree, project["leaf_file" if sid == "leaf-edit" else "hub_file"], run)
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
        elif sid == "fresh-ci":
            if network:
                self.remote.reset()
                warm = self.checkout(project, adapter, "ci-parent", parent, keep_target=False)
                self.clear_store(project, adapter, warm)
                self.build(project, adapter, warm, remote=True)
            tree = self.checkout(project, adapter, "ci", commit, keep_target=False)
            self.clear_store(project, adapter, tree)
            if network:
                bytes_before = self.remote.bytes()
        load = wait_quiet(self.args.max_load)
        result = self.build(project, adapter, tree, remote=bool(network), measured=label)
        if bytes_before is not None:
            result["network_bytes"] = self.remote.bytes() - bytes_before
        ctx = self.ctx(project, adapter, tree)
        result["disk_mb"] = disk_mb(tree / "target", ctx["store"])
        if sid == "worktree":
            sh(["git", "-C", str(base / "main"), "worktree", "remove", "--force", str(tree)], check=False)
        return {"tool": key, "scenario": sid, "project": project["id"], "network": network,
                "run": run, "load": load, **result}

    def run(self):
        tools = [load_tool(t) for t in self.args.tools.split(",")]
        if not any(t["key"] == "cargo" for t in tools):
            tools.insert(0, load_tool("cargo"))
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
                        groups = [(None, [t for t in tools if t.get("baseline")])]
                        groups += [(n, remote_tools) for n in networks if remote_tools]
                    for network, group in groups:
                        if network:
                            self.remote.shape(network)
                        for run in range(1, self.args.runs + 1):
                            order = group[:]
                            rng.shuffle(order)  # interleaved, in a new order every round
                            for adapter in order:
                                try:
                                    row = self.sample(scenario, project, adapter, run, network and network["id"])
                                except Exception as error:  # a failed sample stays in the data
                                    row = {"tool": adapter["key"], "scenario": scenario["id"], "project": project["id"],
                                           "network": network and network["id"], "run": run, "error": str(error)}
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
        meta = {"benchmark_version": VERSION, "started": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "host": host_info(), "argv": sys.argv[1:], "tools": [t["key"] for t in tools], "versions": versions,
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

def interval(tool_walls, base_walls, rng, n=2000):
    """95% bootstrap interval of median(tool) / median(baseline)."""
    ratios = sorted(statistics.median(rng.choices(tool_walls, k=len(tool_walls))) /
                    statistics.median(rng.choices(base_walls, k=len(base_walls))) for _ in range(n))
    return ratios[int(0.025 * n)], ratios[int(0.975 * n) - 1]


def aggregate(args):
    rng = random.Random(0)
    raw_dirs = [pathlib.Path(p) for p in args.raw]
    metas = [json.loads((d / "meta.json").read_text()) for d in raw_dirs]
    rows = [json.loads(l) for d in raw_dirs for l in (d / "samples.jsonl").read_text().splitlines() if l.strip()]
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
        base = [s["wall_s"] for s in cells.get(("cargo", scenario, project, None), []) if s.get("exit_code") == 0]
        failed = len(samples) - len(ok)
        if not ok or not base:
            entry = {"tool": tool, "scenario": scenario, "project": project, "network": network, "status": "failed",
                     "runs": len(samples), "failed_runs": failed}
        else:
            walls = [s["wall_s"] for s in ok]
            lo, hi = interval(walls, base, rng)
            med = statistics.median(walls)
            entry = {"tool": tool, "scenario": scenario, "project": project, "network": network, "status": "ok",
                     "runs": len(ok), "failed_runs": failed,
                     "wall_s": {"median": round(med, 3), "lo": round(min(walls), 3), "hi": round(max(walls), 3)},
                     "ratio": {"median": round(med / statistics.median(base), 3), "lo": round(lo, 3), "hi": round(hi, 3)},
                     "cpu_s": round(statistics.median(s["cpu_s"] for s in ok), 2),
                     "peak_rss_mb": round(statistics.median(s["peak_rss_mb"] for s in ok)),
                     "disk_mb": round(statistics.median(s["disk_mb"] for s in ok), 1)}
            if any("network_bytes" in s for s in ok):
                entry["network_mb"] = round(statistics.median(s.get("network_bytes", 0) for s in ok) / 2**20, 1)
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
    versions = {}
    for m in metas:
        versions.update(m["versions"])
    tool_meta = []
    for tool in tools:
        a = load_tool(tool)
        tool_meta.append({k: a[k] for k in ("id", "name", "category", "repo", "license", "approach", "baseline",
                                            "tuist", "experimental", "notes") if k in a}
                         | {"version": versions.get(tool, "unknown"), "remote": bool(a.get("remote"))})
    data = {"sample": False, "benchmark_version": metas[0]["benchmark_version"],
            "run_date": max(m["started"] for m in metas)[:10],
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
