// Writes results/sample.json: made-up numbers in the results format that
// bench/rbb.py aggregate writes, used to preview the site before real runs exist.
// Usage: node scripts/make-sample.mjs
import { readFileSync, writeFileSync } from "node:fs";

let seed = 7;
const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;

const projects = [
  { id: "ripgrep", name: "ripgrep", repo: "BurntSushi/ripgrep", commit: "sample", crates: 61 },
  { id: "cargo", name: "cargo", repo: "rust-lang/cargo", commit: "sample", crates: 312 },
  { id: "nushell", name: "nushell", repo: "nushell/nushell", commit: "sample", crates: 618 },
];
const network_profiles = JSON.parse(readFileSync(new URL("../bench/networks.json", import.meta.url), "utf8"));
const scenarios = JSON.parse(readFileSync(new URL("../bench/scenarios.json", import.meta.url), "utf8"));
const adapterIds = ["cargo", "sccache", "kache", "mbx", "mitts", "forge", "struo", "cargo-shared-target", "cargo-ci-cache"];
const sampleVersions = { cargo: "1.100.1", sccache: "0.21.0", kache: "2.5.0", mbx: "2.0.0", mitts: "0.5.12", forge: "0.1.3", struo: "2.62.15", "cargo-shared-target": "1.100.1", "cargo-ci-cache": "1.100.1" };
const keys = ["id", "name", "category", "repo", "license", "approach", "baseline", "reference", "tuist", "experimental", "notes", "homepage", "gc_policy", "gc_mode", "remote_protocols", "prefetch", "prefetch_notes"];
const tools = adapterIds.map((id) => {
  const a = JSON.parse(readFileSync(new URL(`../bench/tools/${id}.json`, import.meta.url), "utf8"));
  return { ...Object.fromEntries(keys.filter((k) => k in a).map((k) => [k, a[k]])), version: sampleVersions[id], remote: Boolean(a.remote) };
});

// Invented tool/baseline wall-time ratios per scenario, in the order of `tools`.
const base = {
  cold: [1, 1.04, 1.06, 1.02, 0.98, 0.62, 1.03, 1.0, 1.0],
  noop: [1, 1.1, 0.9, 0.7, 0.6, 0.4, 1.4, 1.0, 1.0],
  "leaf-edit": [1, 1.02, 1.01, 1.0, 2.4, 0.55, 1.6, 1.0, 1.0],
  "hub-edit": [1, 0.95, 0.9, 0.92, 1.3, 0.6, 1.1, 1.0, 1.0],
  "next-commit": [1, 0.62, 0.55, 0.5, 0.7, 0.45, 0.58, 1.0, 1.0],
  worktree: [1, 0.35, 0.12, 0.1, 0.09, 0.05, 0.2, 0.45, 1.0],
  churn: [1, 0.7, 0.4, 0.35, 0.3, 0.25, 0.45, 0.6, 1.0],
  "fresh-ci": [1, 0.42, 0.33, 0.5, 0.45, null, 0.3, null, 0.55],
};
const coldSeconds = { ripgrep: 18, cargo: 74, nushell: 162 };
const scenarioScale = { churn: 2.2, cold: 1, noop: 0.004, "leaf-edit": 0.03, "hub-edit": 0.18, "next-commit": 0.35, worktree: 1, "fresh-ci": 1.15 };
// Latency hurts tools that fetch one entry per crate far more than prefetching ones.
const networkFactor = { rack: 1, region: 1.45, far: 2.4, broadband: 2.6 };
const latencyShield = { struo: 0.45, kache: 0.8, sccache: 1, mbx: 1.6, mitts: 1.6, "cargo-ci-cache": 1.8 };

const results = [];
for (const s of scenarios) {
  for (const p of projects) {
    const baseWall = coldSeconds[p.id] * scenarioScale[s.id];
    tools.forEach((t, i) => {
      const r = base[s.id][i];
      const networks = s.remote && !t.baseline ? network_profiles.map((n) => n.id) : [null];
      for (const network of networks) {
        if (r === null) {
          results.push({ tool: t.id, scenario: s.id, project: p.id, network, status: "unsupported", note: "No remote cache the harness can measure" });
          continue;
        }
        let ratio = t.baseline ? 1 : r * (0.9 + rnd() * 0.2);
        if (network) ratio = Math.min(1.6, ratio * (1 + (networkFactor[network] - 1) * (latencyShield[t.id] ?? 1)) * (0.95 + rnd() * 0.1));
        const spread = 0.02 + rnd() * 0.05;
        const wall = baseWall * ratio;
        results.push({
          tool: t.id, scenario: s.id, project: p.id, network, status: "ok", runs: 10,
          wall_s: { median: +wall.toFixed(3), lo: +(wall * (1 - spread)).toFixed(3), hi: +(wall * (1 + spread)).toFixed(3) },
          ratio: { median: +ratio.toFixed(3), lo: +(ratio * (1 - spread)).toFixed(3), hi: +(ratio * (1 + spread)).toFixed(3) },
          ...(t.id === "forge" ? { output_ratio: 0.7 } : {}),
          cpu_s: +(wall * (t.id === "forge" ? 2.5 : 5.5) * (0.9 + rnd() * 0.2)).toFixed(2),
          peak_rss_mb: Math.round((t.id === "mitts" ? 2600 : 1800) * (0.8 + rnd() * 0.4)),
          disk_mb: Math.round(p.crates * (t.id === "forge" || t.id === "mbx" ? 1.2 : 3.4) * (s.id === "churn" ? (t.baseline || t.id === "sccache" ? 5 : 2) : 1) * (0.9 + rnd() * 0.2)),
          ...(network ? { network_mb: Math.round(p.crates * (t.id === "struo" ? 1.1 : 1.6) * (0.95 + rnd() * 0.1)), network_requests: p.crates * (t.id === "struo" ? 3 : 2), network_peak_connections: t.id === "struo" ? 32 : t.id === "kache" ? 16 : 8 } : {}),
          ...(s.id === "churn" ? { disk_left_mb: t.baseline ? 0 : Math.round(p.crates * ({ sccache: 1.5, kache: 2.6, mbx: 0.4, mitts: 3.2, forge: 2.8, struo: 2.2, "cargo-shared-target": 4, "cargo-ci-cache": 0 })[t.id] * 5), disk_after_gc_mb: t.baseline ? 0 : Math.round(p.crates * ({ sccache: 1.5, kache: 2.6, mbx: 0.4, mitts: 1.6, forge: 1.4, struo: 1.8, "cargo-shared-target": 4, "cargo-ci-cache": 0 })[t.id] * 5) } : {}),
        });
      }
    });
  }
}

// Peak disk can never be below what is left behind.
for (const r of results) if (r.disk_left_mb != null) r.disk_mb = Math.max(r.disk_mb, Math.round(r.disk_left_mb * 1.3));
const noise = scenarios.map((s) => ({ scenario: s.id, aa_spread: s.id === "leaf-edit" || s.id === "noop" ? 0.08 : 0.03 }));
const data = {
  sample: true, benchmark_version: "0.0-sample", run_date: "2026-12-06",
  hosts: [{ id: "linux-x64", name: "Linux x86-64 reference host (sample)" }],
  projects, scenarios, network_profiles, tools, noise, results,
};
writeFileSync(new URL("../results/sample.json", import.meta.url), JSON.stringify(data, null, 1) + "\n");
console.log(`wrote ${results.length} sample results`);
