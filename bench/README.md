# The Rust Build Bench harness

`rbb.py` measures any Rust build tool against Cargo in the same scenarios, on the same
pinned projects, and writes raw samples you can publish or compare. It is the harness
behind [rustbuildbench.com](https://rustbuildbench.com), and anyone can run it: tool
authors checking a change, teams choosing a tool, or people disputing a published
result. It uses only the Python standard library.

## Run it

```sh
cd bench
mise install                    # Python, Rust, sccache, MinIO, bazel-remote (see mise.toml)
python3 rbb.py run --tools cargo,sccache --projects ripgrep --runs 10
python3 rbb.py aggregate ../results/raw/<run> -o ../results/<date>-<host>.json
```

Install every other tool you measure yourself and put it on `PATH`; its adapter records
the version it finds. `run` takes:

| Option | Default | Meaning |
| --- | --- | --- |
| `--tools` | required | Adapter ids from `tools/`. Cargo is always added as the baseline. |
| `--projects` | all | Ids from `projects.json`. |
| `--scenarios` | all | Ids from `scenarios.json`. |
| `--networks` | all | Ids from `networks.json`, used by remote-cache scenarios. |
| `--runs` | 10 | Runs per tool, scenario, and project. |
| `--max-load` | 1.0 | Waits until the 1-minute load average is below this before each run. |
| `--drop-caches` | off | Drops the OS page cache before cold builds (needs `sudo`). |
| `--no-aa` | off | Skips the Cargo-against-Cargo noise control. |
| `--allow-draft` | off | Runs adapters their maintainers have not reviewed yet. |
| `--work` | `/var/tmp/rbb` | Checkouts, stores, and the Cargo home. Needs tens of GB for large projects. |

Each sample is appended to `samples.jsonl` as soon as it finishes, so an interrupted run
keeps its data. Failed and timed-out builds stay in the file.

## What it does

- **Interleaving.** Every round runs each tool once, in a new random order (`--seed`),
  so drift on the machine spreads over all tools instead of landing on one.
- **Noise control.** A second Cargo entry, `cargo~aa`, runs as if it were another tool.
  Its spread against Cargo is the noise floor. A tool is called faster or slower only
  when its 95% bootstrap interval clears that noise; otherwise the site says "too close
  to call".
- **Isolation.** Each tool has its own checkouts and its own store under `--work`; cold
  scenarios empty the store and delete `target/`. Dependencies are fetched once with
  `cargo fetch --locked` and builds run offline, so download speed is not measured.
- **Metrics.** Wall time; user plus system CPU of every child process; peak memory as
  the sum of RSS over the build's whole process session, sampled every 100 ms (on macOS,
  the largest single process); allocated disk of `target/` and the tool's store; bytes
  to and from the remote cache.

## Scenarios

`scenarios.json` defines them; `Bench.sample` in `rbb.py` implements them.

| Id | Setup before the measured build | Cargo baseline |
| --- | --- | --- |
| `cold` | Clean checkout, empty store | Cargo, clean |
| `noop` | Built once, nothing changed | Cargo, `target/` intact |
| `leaf-edit` | Built, then an item added to `leaf_file` | Cargo incremental |
| `hub-edit` | Built, then an item added to `hub_file` | Cargo incremental |
| `next-commit` | Built at `parent`, then checked out `commit` | Cargo with the parent's `target/` |
| `worktree` | Built in one worktree, then a new worktree of the same commit | Cargo, no reuse |
| `churn` | Five consecutive commits, each built in a new worktree; the worktrees are then deleted and the tool's `gc` command runs | Cargo, one `target/` per worktree |
| `fresh-ci` | Remote cache warmed by building `parent`; empty machine builds `commit` | Cargo, uncached |

## Remote caches and the simulated network

Remote caches are only as fast as the link to them, so `fresh-ci` runs once per network
profile in `networks.json`. Every tool of a protocol shares one backend, started fresh
for each sample:

| Protocol | Backend | Endpoint placeholder |
| --- | --- | --- |
| S3 | MinIO | `{s3_endpoint}`, `{bucket}` |
| HTTP cache (Bazel style) | bazel-remote | `{http_endpoint}` |
| REAPI, gRPC (Bazel style) | bazel-remote | `{reapi_endpoint}` |

The harness reaches each backend only through a proxy written in Python (`ShapingProxy`
in `rbb.py`). All proxies share one simulated link that:

- delays every chunk by half the round-trip time in each direction, and
- paces both directions to the profile's bandwidth, shared by all connections, as on
  a real uplink.

For each sample it records bytes, TCP connections, the most connections open at once,
and HTTP/1.1 requests. Those show how a tool copes with latency: one that fetches an
entry per crate as Cargo reaches it pays a round trip each time and slows down most
between `rack` and `far`; one that fetches in parallel or prefetches opens more
connections and holds up. Each adapter also states what it does in `prefetch` (`yes`,
`parallel`, `no`, or `unconfirmed`).

The proxy needs no root and runs on Linux and macOS. It does not simulate packet loss
or TCP slow start, so real links can be slower than the profile.

| Profile | Round trip | Bandwidth | Isolates |
| --- | --- | --- | --- |
| `rack` | 0.2 ms | 10 Gbit/s | best case |
| `region` | 40 ms | 1 Gbit/s | |
| `far` | 150 ms | 1 Gbit/s | latency, against `region` |
| `broadband` | 25 ms | 100 Mbit/s | bandwidth |

Add a profile to `networks.json` to model your own CI. A hosted cache is measured over
its real network and labelled as a separate tool.

## Disk and cleanup

People running many worktrees run out of disk, so `churn` reports three disk numbers:
the peak of all live `target/` directories plus the tool's store, what the store holds
once the worktrees are deleted, and what it holds after the tool's own `gc` command.
Adapters describe their policy in `gc_policy` and `gc_mode` (`automatic`, `command`, or
`none`) and list the command in `gc`.

## Add or change a tool

Each tool is one JSON adapter in `tools/`. Tool authors are asked to review their own
adapter by pull request; until then it carries `"draft": true` and needs
`--allow-draft`.

```json
{
  "id": "sccache",
  "name": "sccache",
  "category": "Compiler cache",
  "repo": "mozilla/sccache",
  "license": "Apache-2.0",
  "approach": "One sentence on how it works.",
  "version": ["sccache", "--version"],
  "build": ["cargo", "build", "--locked"],
  "env": {"RUSTC_WRAPPER": "sccache", "SCCACHE_DIR": "{store}"},
  "before_build": [["sccache", "--stop-server"]],
  "after_build": [["sccache", "--stop-server"]],
  "clear_store": [],
  "remote": {"protocol": "s3", "env": {"SCCACHE_BUCKET": "{bucket}", "SCCACHE_ENDPOINT": "{s3_endpoint}"}},
  "remote_protocols": ["S3", "GCS", "Redis"],
  "prefetch": "no",
  "gc_mode": "automatic",
  "gc_policy": "Evicts least recently used entries above SCCACHE_CACHE_SIZE.",
  "gc": []
}
```

Placeholders: `{store}` (the tool's private cache directory, emptied for cold runs),
`{tree}` (the checkout), `{work}`, `{cargo_home}`, `{project}`, and for remote caches
`{s3_endpoint}`, `{bucket}`, `{s3_key}`, `{s3_secret}`, `{s3_region}`, `{http_endpoint}`, and
`{reapi_endpoint}`. Optional flags:
`baseline`, `tuist` (built by Tuist, marked on every page), `experimental`,
`changes_codegen`, and `notes`.

Rules for adapters:

- Use the settings the tool's own documentation recommends.
- Keep the compiler, profile, debug info, linker, and incremental setting the same as
  Cargo's, or say in `notes` what differs. Such a tool is shown as a separate row.
- The store must live under `{store}` or be emptied by `clear_store`, so cold runs are
  really cold.

## Add a project

Add an entry to `projects.json` with a pinned `commit` and its `parent`, a `leaf_file`
in a crate nothing depends on, and a `hub_file` in a crate many others depend on.
Optional `churn_commits` sets how many commits `churn` builds (default 5).
Projects are chosen in a public issue before results are seen, and are not swapped
because of results.

## Results format

`aggregate` writes one JSON file per run; the site in `scripts/build.mjs` reads it.
`results/sample.json` (made by `scripts/make-sample.mjs`) shows the format with made-up
numbers and is used only by preview builds. Every result has `tool`, `scenario`,
`project`, `network`, `status` (`ok`, `failed`, `unsupported`), and when `ok`:
`wall_s` and `ratio` (`median`, `lo`, `hi`), `cpu_s`, `peak_rss_mb`, `disk_mb`, `runs`,
`failed_runs`; `network_mb`, `network_requests`, `network_connections`, and
`network_peak_connections` for remote scenarios; `disk_left_mb` and `disk_after_gc_mb`
for `churn`. `noise` lists the A/A spread per
scenario.

## Submitting or disputing a result

Open an issue with your `meta.json` and `samples.jsonl`. Results from machines other
than the reference hosts are shown as community results, labelled with their hardware.
A tool author who disputes a result gets a rerun with the settings they propose, and the
correction is logged.

Benchmark version: see `VERSION`. Any change to scenarios, metrics, or statistics bumps
it.
