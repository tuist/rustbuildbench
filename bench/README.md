# The Rust Build Bench harness

`rbb.py` measures any Rust build tool against Cargo in the same scenarios, on the same
pinned projects, and writes raw samples you can publish or compare. It is the harness
behind [rustbuildbench.com](https://rustbuildbench.com), and anyone can run it: tool
authors checking a change, teams choosing a tool, or people disputing a published
result. It uses only the Python standard library.

## Run it

```sh
cd bench
mise install                    # Python, Rust, sccache, MinIO (see mise.toml)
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
| `fresh-ci` | Remote cache warmed by building `parent`; empty machine builds `commit` | Cargo, uncached |

## Simulated network for remote caches

Remote caches are only as fast as the link to them, so `fresh-ci` runs once per network
profile in `networks.json`. All remote-capable tools share one S3-compatible store
(MinIO), and the harness puts a proxy in front of it that:

- delays every chunk by half the round-trip time in each direction, and
- paces both directions to the profile's bandwidth, shared by all connections, as on
  a real uplink.

The harness counts the bytes that cross the proxy. It needs no root and works on Linux
and macOS. It does not simulate packet loss or TCP slow start, so real links can be
slower than the profile. On Linux you can add both on top with `tc qdisc add dev lo
root netem loss 0.1%` if your kernel has `sch_netem`.

| Profile | Round trip | Bandwidth |
| --- | --- | --- |
| `rack` | 0.2 ms | 10 Gbit/s |
| `region` | 40 ms | 1 Gbit/s |
| `broadband` | 25 ms | 100 Mbit/s |

Add a profile to `networks.json` to model your own CI. A hosted cache, such as Tuist's,
is measured over its real network and labelled as a separate tool.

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
  "remote": {"env": {"SCCACHE_BUCKET": "{bucket}", "SCCACHE_ENDPOINT": "{s3_endpoint}"}}
}
```

Placeholders: `{store}` (the tool's private cache directory, emptied for cold runs),
`{tree}` (the checkout), `{work}`, `{cargo_home}`, `{project}`, and for remote caches
`{s3_endpoint}`, `{bucket}`, `{s3_key}`, `{s3_secret}`, `{s3_region}`. Optional flags:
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
Projects are chosen in a public issue before results are seen, and are not swapped
because of results.

## Results format

`aggregate` writes one JSON file per run; the site in `scripts/build.mjs` reads it.
`results/sample.json` (made by `scripts/make-sample.mjs`) shows the format with made-up
numbers and is used only by preview builds. Every result has `tool`, `scenario`,
`project`, `network`, `status` (`ok`, `failed`, `unsupported`), and when `ok`:
`wall_s` and `ratio` (`median`, `lo`, `hi`), `cpu_s`, `peak_rss_mb`, `disk_mb`, `runs`,
`failed_runs`, and `network_mb` for remote scenarios. `noise` lists the A/A spread per
scenario.

## Submitting or disputing a result

Open an issue with your `meta.json` and `samples.jsonl`. Results from machines other
than the reference hosts are shown as community results, labelled with their hardware.
A tool author who disputes a result gets a rerun with the settings they propose, and the
correction is logged.

Benchmark version: see `VERSION`. Any change to scenarios, metrics, or statistics bumps
it.
