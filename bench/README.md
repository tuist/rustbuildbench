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
| `--no-references` | off | Skips the Cargo reference rows. |
| `--no-cgroups` | off | Counts CPU and memory by process session only. |
| `--allow-draft` | off | Runs adapters their maintainers have not reviewed yet. |
| `--work` | `/var/tmp/rbb` | Checkouts, stores, and the Cargo home. Needs tens of GB for large projects. |

Each sample is appended to `samples.jsonl` as soon as it finishes, so an interrupted run
keeps its data. Failed and timed-out builds stay in the file.

## What keeps it apples to apples

- **Paired, interleaved rounds.** Every round runs each tool once, in a new random order
  (`--seed`). A tool's ratio is the median of its per-round ratios to Cargo's run in the
  same round, with a 95% bootstrap interval, so machine drift during a run cancels out.
- **Noise control.** A second Cargo entry, `cargo~aa`, runs as if it were another tool.
  Its spread against Cargo is the noise floor. A tool is called faster or slower only
  when its interval clears that noise; otherwise the site says "too close to call".
- **Cargo's own best reuse is always measured.** Two reference rows run in every
  scenario: `cargo-shared-target` (one `CARGO_TARGET_DIR` for every checkout) and
  `cargo-ci-cache` (`target/` saved to and restored from the remote store, keyed on
  `Cargo.lock` like Swatinem/rust-cache). A tool that only beats a cold Cargo shows it.
  `--no-references` turns them off.
- **Daemons are counted and reset.** On Linux each tool runs in its own cgroup, so CPU
  and memory include background daemons, such as the sccache server, that a process
  session misses. Memory is the cgroup's peak anonymous memory, sampled every 100 ms.
  Before each sample the tool's `stop` hook runs and the cgroup is emptied, so nothing
  warm carries over; a warm scenario's setup build leaves the daemon running, as on a
  developer machine, and fresh CI machines start without one. On macOS the harness falls
  back to the build's process session (recorded as `accounting` in the results).
- **Isolation.** Each tool has its own checkouts and its own store under `--work`.
  `XDG_CACHE_HOME` points into the store, so default cache locations are cleared for cold
  runs and counted in disk. Dependencies are fetched once with `cargo fetch --locked` and
  builds run offline, so download speed is not measured.
- **Exact timing.** The harness blocks on the build's exit instead of polling, and a
  separate thread samples memory, so wall time has no polling error.
- **Correct output.** Edits append a `#[used]` static with a unique marker. The marker
  must appear in the built binary, or the result is marked incorrect: a fast build that
  left a stale binary does not count. The binary's size is compared with Cargo's; a
  difference over 10% (stripped debug info, another codegen backend) is shown next to
  the result.
- **Same compiler.** The harness records `rustc -V` as each tool sees it. A tool on
  another toolchain is labelled with it.
- **Remote work counts until the last byte.** In `fresh-ci`, restore, build, and save
  are all timed, including uploads a tool finishes in the background after its command
  returns.

For a reference run, also pass `--drop-caches`, pin the CPU governor to `performance`,
disable turbo boost, and keep `--max-load` at its default.

### Known limits

- `du` cannot see reflinked (cloned) extents, so tools that clone files are over-counted
  on disk, never under-counted.
- Only the dev profile is measured; release builds are not yet a scenario.
- Packet loss and TCP slow start are not simulated.
- The harness's own transfer of CI-cache archives runs outside the tool's cgroup, so
  that CPU is not counted (`tar` and `zstd` are).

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
  "stop": [["sccache", "--stop-server"]],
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
`{reapi_endpoint}`. `stop` stops the tool's daemons; `target_dir` says where its `target/` lives
(default `{tree}/target`); `remote.protocol` is `s3` for tools that talk to the store
themselves, or `archive` with `remote.paths` for tools whose remote is a CI cache.
Optional flags:
`baseline`, `tuist` (built by Tuist, marked on every page), `experimental`,
`changes_codegen`, and `notes`.

Rules for adapters:

- Use the settings the tool's own documentation recommends.
- Keep the compiler, profile, debug info, linker, and incremental setting the same as
  Cargo's, or say in `notes` what differs. Such a tool is shown as a separate row.
- The store must live under `{store}` or be emptied by `clear_store`, so cold runs are
  really cold.

## Add a project

Add an entry to `projects.json` with a pinned `commit` and its `parent`, the `bin` it builds, a `leaf_file`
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
