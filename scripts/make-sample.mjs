// Writes results/sample.json: made-up numbers in the results format that
// bench/rbb.py aggregate writes, used to preview the site before real runs exist.
// Usage: node scripts/make-sample.mjs
import { writeFileSync } from "node:fs";

let seed = 7;
const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;

const projects = [
  { id: "ripgrep", name: "ripgrep", repo: "BurntSushi/ripgrep", commit: "sample", crates: 61 },
  { id: "cargo", name: "cargo", repo: "rust-lang/cargo", commit: "sample", crates: 312 },
  { id: "nushell", name: "nushell", repo: "nushell/nushell", commit: "sample", crates: 618 },
];
const network_profiles = [
  { id: "rack", name: "Same rack", rtt_ms: 0.2, bandwidth_mbps: 10000 },
  { id: "region", name: "Cross-region", rtt_ms: 40, bandwidth_mbps: 1000 },
  { id: "broadband", name: "Office broadband", rtt_ms: 25, bandwidth_mbps: 100 },
];
const scenarios = [
  { id: "cold", name: "Cold build", headline: true, summary: "No target directory and an empty tool cache.", baseline: "Cargo, clean build" },
  { id: "noop", name: "No-op rebuild", summary: "Nothing changed since the last build.", baseline: "Cargo with its target directory intact" },
  { id: "leaf-edit", name: "Leaf edit", headline: true, summary: "One line changed in a crate nothing else depends on.", baseline: "Cargo incremental, target directory intact" },
  { id: "hub-edit", name: "Hub edit", summary: "One line changed in a crate many others depend on.", baseline: "Cargo incremental, target directory intact" },
  { id: "next-commit", name: "Next commit", summary: "A real parent-to-child commit from the project's history.", baseline: "Cargo with the parent commit's target directory" },
  { id: "worktree", name: "Second worktree", headline: true, summary: "A new git worktree of a commit already built in another worktree.", baseline: "Cargo with no reuse" },
  { id: "fresh-ci", name: "Fresh CI machine", headline: true, remote: true, summary: "An empty machine with a remote cache warmed at the parent commit, restore and save included.", baseline: "Cargo uncached" },
];
const tools = [
  { id: "cargo", name: "Cargo", baseline: true, category: "Baseline", repo: "rust-lang/cargo", license: "Apache-2.0 OR MIT", version: "1.100.1", approach: "Rust's own build tool, with incremental compilation and its target directory." },
  { id: "sccache", name: "sccache", category: "Compiler cache", repo: "mozilla/sccache", license: "Apache-2.0", version: "0.21.0", remote: true, approach: "RUSTC_WRAPPER cache keyed on compiler inputs; local disk or S3-compatible storage." },
  { id: "kache", name: "kache", category: "Compiler cache", repo: "kunobi-ninja/kache", license: "Apache-2.0", version: "2.5.0", remote: true, approach: "RUSTC_WRAPPER plus daemon; content-addressed store with reflinks and S3 remotes." },
  { id: "mbx", name: "mbx", category: "Cargo wrapper", repo: "jdx/mr-boxington", license: "MIT", version: "2.0.0", remote: true, approach: "Wraps Cargo, manages target directories, shares path-independent outputs." },
  { id: "mitts", name: "Mitts", category: "Cargo replacement", repo: "alex09x/mitts", license: "Apache-2.0", version: "0.5.12", approach: "Plans the build itself and calls rustc directly; machine-wide local store." },
  { id: "forge", name: "Forge", category: "Codegen backend + store", repo: "0xtlt/forge", license: "Apache-2.0", version: "0.1.3", experimental: true, approach: "Replaces LLVM code generation and shares outputs through a copy-on-write store." },
  { id: "struo", name: "Struo", category: "Build system", repo: "tuist/struo", license: "MIT", version: "2.62.15", remote: true, tuist: true, approach: "Derives a per-crate action graph from Cargo and caches each action locally or remotely." },
  { id: "tuist-cargo", name: "Tuist Cargo cache", category: "Compiler cache", repo: "tuist/tuist", license: "MIT", version: "4.220.0", tuist: true, approach: "RUSTC_WRAPPER through tuist cargo; caches dependency and workspace units." },
];

// Invented tool/baseline wall-time ratios per scenario, in the order of `tools`.
const base = {
  cold: [1, 1.04, 1.06, 1.02, 0.98, 0.62, 1.03, 1.05],
  noop: [1, 1.1, 0.9, 0.7, 0.6, 0.4, 1.4, 1.2],
  "leaf-edit": [1, 1.02, 1.01, 1.0, 2.4, 0.55, 1.6, 1.03],
  "hub-edit": [1, 0.95, 0.9, 0.92, 1.3, 0.6, 1.1, 0.97],
  "next-commit": [1, 0.62, 0.55, 0.5, 0.7, 0.45, 0.58, 0.6],
  worktree: [1, 0.35, 0.12, 0.1, 0.09, 0.05, 0.2, 0.3],
  "fresh-ci": [1, 0.42, 0.33, 0.36, null, null, 0.3, null],
};
const coldSeconds = { ripgrep: 18, cargo: 74, nushell: 162 };
const scenarioScale = { cold: 1, noop: 0.004, "leaf-edit": 0.03, "hub-edit": 0.18, "next-commit": 0.35, worktree: 1, "fresh-ci": 1.15 };
const networkFactor = { rack: 1, region: 1.45, broadband: 2.6 };

const results = [];
for (const s of scenarios) {
  for (const p of projects) {
    const baseWall = coldSeconds[p.id] * scenarioScale[s.id];
    tools.forEach((t, i) => {
      const r = base[s.id][i];
      const networks = s.remote && !t.baseline ? network_profiles.map((n) => n.id) : [null];
      for (const network of networks) {
        if (r === null) {
          results.push({ tool: t.id, scenario: s.id, project: p.id, network, status: "unsupported", note: t.id === "tuist-cargo" ? "Cross-machine reuse not confirmed yet" : "No remote cache" });
          continue;
        }
        let ratio = t.baseline ? 1 : r * (0.9 + rnd() * 0.2);
        if (network) ratio = Math.min(1.6, ratio * networkFactor[network] * (0.95 + rnd() * 0.1));
        const spread = 0.02 + rnd() * 0.05;
        const wall = baseWall * ratio;
        results.push({
          tool: t.id, scenario: s.id, project: p.id, network, status: "ok", runs: 10,
          wall_s: { median: +wall.toFixed(3), lo: +(wall * (1 - spread)).toFixed(3), hi: +(wall * (1 + spread)).toFixed(3) },
          ratio: { median: +ratio.toFixed(3), lo: +(ratio * (1 - spread)).toFixed(3), hi: +(ratio * (1 + spread)).toFixed(3) },
          cpu_s: +(wall * (t.id === "forge" ? 2.5 : 5.5) * (0.9 + rnd() * 0.2)).toFixed(2),
          peak_rss_mb: Math.round((t.id === "mitts" ? 2600 : 1800) * (0.8 + rnd() * 0.4)),
          disk_mb: Math.round(p.crates * (t.id === "forge" || t.id === "mbx" ? 1.2 : 3.4) * (0.9 + rnd() * 0.2)),
          ...(network ? { network_mb: Math.round(p.crates * (t.id === "struo" ? 1.1 : 1.6) * (0.95 + rnd() * 0.1)) } : {}),
        });
      }
    });
  }
}

const noise = scenarios.map((s) => ({ scenario: s.id, aa_spread: s.id === "leaf-edit" || s.id === "noop" ? 0.08 : 0.03 }));
const data = {
  sample: true, benchmark_version: "0.0-sample", run_date: "2026-12-06",
  hosts: [{ id: "linux-x64", name: "Linux x86-64 reference host (sample)" }],
  projects, scenarios, network_profiles, tools, noise, results,
};
writeFileSync(new URL("../results/sample.json", import.meta.url), JSON.stringify(data, null, 1) + "\n");
console.log(`wrote ${results.length} sample results`);
