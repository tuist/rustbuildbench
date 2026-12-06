// Builds the site into public/ from static/ and results/*.json.
//   node scripts/build.mjs            production: real results only
//   PREVIEW=1 node scripts/build.mjs  falls back to results/sample.json
// Every page gets a Markdown twin (index.md, tools/<id>.md, scenarios/<id>.md);
// report.md, data.json, and llms.txt come from the same data.
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const out = join(root, "public");
const SITE = "https://rustbuildbench.com";
const preview = process.env.PREVIEW === "1";

// ------------------------------------------------------------------ data

function loadData() {
  const dir = join(root, "results");
  const real = existsSync(dir)
    ? readdirSync(dir)
        .filter((f) => f.endsWith(".json") && f !== "sample.json")
        .map((f) => JSON.parse(readFileSync(join(dir, f), "utf8")))
        .filter((d) => !d.sample)
        .sort((a, b) => a.run_date.localeCompare(b.run_date))
    : [];
  if (real.length) return real.at(-1);
  if (preview) return JSON.parse(readFileSync(join(dir, "sample.json"), "utf8"));
  return null;
}

const data = loadData();
const byId = (list) => Object.fromEntries((list ?? []).map((x) => [x.id, x]));
const tools = byId(data?.tools);
const scenarios = byId(data?.scenarios);
const networks = byId(data?.network_profiles);
const noise = Object.fromEntries((data?.noise ?? []).map((n) => [n.scenario, n.aa_spread]));

// A tool is faster or slower only when its whole 95% interval clears Cargo's own noise.
function verdict(r) {
  if (r.status !== "ok") return { kind: r.status === "incorrect" ? "failed" : r.status, text: { unsupported: "not supported", incorrect: "edit missing from output" }[r.status] ?? "failed" };
  if (tools[r.tool]?.baseline) return { kind: "baseline", text: "baseline" };
  const n = noise[r.scenario] ?? 0;
  const { median, lo, hi } = r.ratio;
  if (hi < 1 - n) return { kind: "faster", text: `${fmtX(1 / median)} faster` };
  if (lo > 1 + n) return { kind: "slower", text: `${fmtX(median)} slower` };
  return { kind: "close", text: "too close to call" };
}
const fmtX = (x) => `${x >= 10 ? x.toFixed(0) : x.toFixed(x >= 2 ? 1 : 2)}×`;
const fmtS = (s) => (s >= 60 ? `${Math.floor(s / 60)} m ${Math.round(s % 60)} s` : s >= 1 ? `${s.toFixed(1)} s` : `${Math.round(s * 1000)} ms`);
const fmtMB = (mb) => (mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.round(mb)} MB`);
const diskText = (r) => (r.disk_left_mb != null ? `${fmtMB(r.disk_mb)} peak, ${fmtMB(r.disk_left_mb)} left, ${fmtMB(r.disk_after_gc_mb)} after cleanup` : `${fmtMB(r.disk_mb)}`);
const netText = (r) => (r.network_mb != null ? `${r.network_mb} MB${r.network_requests ? `, ${r.network_requests} requests` : ""}${r.network_peak_connections ? `, up to ${r.network_peak_connections} connections` : ""}` : "–");
const PREFETCH = { yes: "Ahead of the build", parallel: "Parallel fetch", no: "No", unconfirmed: "Not confirmed" };
const GC = { automatic: "Automatic", command: "Command", none: "None" };
const detail = (r) => [detailCore(r), outputNote(r), r.status === "incorrect" ? r.note : ""].filter(Boolean).join("; ");
const detailCore = (r) =>
  r.status === "ok" ? `${fmtS(r.wall_s.median)}; ratio ${r.ratio.median} (95% interval ${r.ratio.lo}–${r.ratio.hi}); ${r.runs} runs` : r.note ?? "";

// Cargo first, then Cargo's reference configurations, then every other tool by name.
const rank = (id) => (tools[id]?.baseline ? 0 : tools[id]?.reference ? 1 : 2);
const toolOrder = (a, b) => rank(a) - rank(b) || (tools[a]?.name ?? a).localeCompare(tools[b]?.name ?? b);
// Output that differs from Cargo's by more than 10% means different settings, such as stripped debug info.
const outputNote = (r) => (r.output_ratio != null && Math.abs(r.output_ratio - 1) > 0.1 ? `binary ${r.output_ratio}× Cargo's size` : "");
const rowsFor = (filter) => (data?.results ?? []).filter(filter);
// Rows are tool (and network, for remote scenarios); columns are projects.
function grid(scenarioId, filter = () => true) {
  const rows = rowsFor((r) => r.scenario === scenarioId && filter(r));
  const keys = [...new Set(rows.map((r) => `${r.tool}|${r.network ?? ""}`))].sort((a, b) => {
    const [ta, na] = a.split("|"), [tb, nb] = b.split("|");
    return toolOrder(ta, tb) || netOrder(na) - netOrder(nb);
  });
  const lines = keys.map((key) => {
    const [tool, network] = key.split("|");
    return { tool, network: network || null, cells: data.projects.map((p) => rows.find((r) => r.tool === tool && (r.network ?? "") === network && r.project === p.id)) };
  });
  // A tool unsupported on every network gets one row, not one per network.
  const unsupported = (tool) => lines.filter((l) => l.tool === tool).every((l) => l.cells.every((c) => c?.status === "unsupported"));
  return lines.filter((l, i) => !unsupported(l.tool) || lines.findIndex((x) => x.tool === l.tool) === i).map((l) => (unsupported(l.tool) ? { ...l, network: null } : l));
}
const netOrder = (id) => (id ? (data.network_profiles ?? []).findIndex((n) => n.id === id) : -1);
const toolLabel = (id) => `${tools[id]?.name ?? id}${tools[id]?.experimental ? " (experimental)" : ""}${tools[id]?.different_toolchain ? ` (${tools[id].rustc})` : ""}`;
// A tool's own site when it has one, otherwise its repository.
const toolUrl = (t) => t.homepage ?? `https://github.com/${t.repo}`;
const netLabel = (id) => (id ? networks[id]?.name ?? id : "");

// ------------------------------------------------------------------ html

const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

const ORG = {
  "@type": "Organization",
  "@id": "https://tuist.dev/#organization",
  name: "Tuist",
  url: "https://tuist.dev",
  logo: "https://tuist.dev/images/tuist_social.jpeg",
  description: "Tuist is build infrastructure for engineering teams and coding agents. It makes builds faster and tests reliable across Xcode, Gradle, Bazel, and more.",
  sameAs: ["https://github.com/tuist", "https://www.linkedin.com/company/tuistio", "https://bsky.app/profile/tuist.dev", "https://fosstodon.org/@tuist"],
};
const DISCLOSURE = "Built and run by Tuist (https://tuist.dev). Tuist builds one of the measured tools, Struo, and marks it on every page.";

function page({ path, mdPath, title, description, body, graph = [] }) {
  const url = SITE + path;
  const ld = { "@context": "https://schema.org", "@graph": [ORG, { "@type": "WebSite", "@id": `${SITE}/#website`, url: `${SITE}/`, name: "Rust Build Bench", inLanguage: "en", publisher: { "@id": ORG["@id"] }, creator: { "@id": ORG["@id"] } }, { "@type": "WebPage", "@id": `${url}#webpage`, url, name: title, description, isPartOf: { "@id": `${SITE}/#website` }, primaryImageOfPage: `${SITE}/og.png`, dateModified: data?.run_date ?? "2026-12-06", publisher: { "@id": ORG["@id"] } }, ...graph] };
  return `<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>${esc(title)}</title>
    <meta name="description" content="${esc(description)}" />
    <link rel="canonical" href="${url}" />
    <meta name="robots" content="${data?.sample ? "noindex, nofollow" : "index, follow, max-image-preview:large"}" />
    <meta name="author" content="Tuist" />
    <meta name="theme-color" content="#2e2459" />
    <link rel="icon" href="/favicon.svg" type="image/svg+xml" />
    <link rel="alternate" type="text/markdown" href="${mdPath}" title="This page as Markdown" />
    <link rel="alternate" type="text/plain" href="/llms.txt" title="LLM-readable summary" />
    <meta property="og:type" content="website" />
    <meta property="og:site_name" content="Rust Build Bench" />
    <meta property="og:url" content="${url}" />
    <meta property="og:title" content="${esc(title)}" />
    <meta property="og:description" content="${esc(description)}" />
    <meta property="og:image" content="${SITE}/og.png" />
    <meta property="og:image:width" content="1200" />
    <meta property="og:image:height" content="630" />
    <meta property="og:image:alt" content="Rust Build Bench: an open benchmark of Rust build tools, by Tuist" />
    <meta property="og:locale" content="en_US" />
    <meta name="twitter:card" content="summary_large_image" />
    <meta name="twitter:title" content="${esc(title)}" />
    <meta name="twitter:description" content="${esc(description)}" />
    <meta name="twitter:image" content="${SITE}/og.png" />
    <script type="application/ld+json">${JSON.stringify(ld)}</script>
    <link rel="preconnect" href="https://fonts.googleapis.com" />
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
    <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Alfa+Slab+One&family=Fira+Sans:wght@400;500;700&display=swap" />
    <link rel="stylesheet" href="/styles.css" />
  </head>
  <body>
    <header class="site-header container">
      <a class="wordmark" href="/">rustbuildbench</a>
      <nav>
        <a href="/#results">Results</a>
        <a href="/#tools">Tools</a>
        <a href="/#rules">Rules</a>
        <a href="/#faq">Questions</a>
        <a href="${mdPath}">Markdown</a>
      </nav>
    </header>
${sampleBanner()}
    <main>
${body}
    </main>

    <footer>
      <div class="container">
        <p>
          Built and run by <a href="https://tuist.dev">Tuist</a>, build infrastructure for engineering teams and
          coding agents. Tuist builds one of the tools measured here, <a href="https://struo.run">Struo</a>. The
          harness, adapters, and raw data are open so anyone can rerun or dispute a result.
        </p>
        <p class="fineprint">
          <a href="/data.json">data.json</a> · <a href="/report.md">report.md</a> · <a href="/llms.txt">llms.txt</a> ·
          Not affiliated with or endorsed by the Rust Project or the Rust Foundation. Rust and Cargo are trademarks of
          the Rust Foundation.
        </p>
      </div>
    </footer>
  </body>
</html>
`;
}

function sampleBanner() {
  if (!data?.sample) return "";
  return `    <div class="sample-banner"><div class="container"><strong>Sample data.</strong> These numbers are made up to preview the layout. No tool has been measured yet.</div></div>`;
}

function cellHtml(r, withTime = false) {
  if (!r) return `<td class="v-none">–</td>`;
  const v = verdict(r);
  const sub = [withTime && r.status === "ok" ? fmtS(r.wall_s.median) : "", r.disk_left_mb != null ? `${fmtMB(r.disk_after_gc_mb)} left` : "", outputNote(r)].filter(Boolean).join(" · ");
  const time = sub ? `<span class="time">${sub}</span>` : "";
  return `<td class="v-${v.kind}" title="${esc(detail(r))}">${esc(v.text)}${time}</td>`;
}

function gridHtml(scenarioId, { withTime = false, link = true } = {}) {
  const head = data.projects.map((p) => `<th scope="col">${esc(p.name)}</th>`).join("");
  const body = grid(scenarioId)
    .map(({ tool, network, cells }) => {
      const name = link ? `<a href="/tools/${tool}/">${esc(toolLabel(tool))}</a>` : esc(toolLabel(tool));
      const net = network ? ` <span class="net">${esc(netLabel(network))}</span>` : "";
      return `<tr class="${tools[tool]?.tuist ? "tuist" : ""}"><th scope="row">${name}${net}</th>${cells.map((c) => cellHtml(c, withTime)).join("")}</tr>`;
    })
    .join("\n");
  return `<div class="table-wrap"><table class="results"><thead><tr><th scope="col">Tool</th>${head}</tr></thead><tbody>\n${body}\n</tbody></table></div>`;
}

function runLine() {
  return `Benchmark v${esc(data.benchmark_version)}, run ${esc(data.run_date)} on ${esc(data.hosts.map((h) => h.name).join("; "))}.`;
}

function resultsSection() {
  if (!data) return "";
  const headline = data.scenarios.filter((s) => s.headline);
  const blocks = headline
    .map(
      (s) => `          <div class="scenario">
            <h3><a href="/scenarios/${s.id}/">${esc(s.name)}</a></h3>
            <p>${esc(s.summary)} Compared with: ${esc(s.baseline)}. Cargo-against-Cargo noise: ±${Math.round((noise[s.id] ?? 0) * 100)}%.</p>
            ${gridHtml(s.id)}
          </div>`,
    )
    .join("\n");
  const others = data.scenarios.filter((s) => !s.headline).map((s) => `<a href="/scenarios/${s.id}/">${esc(s.name)}</a>`).join(", ");
  return `      <section id="results" class="band white">
        <div class="container">
          <h2>Results<span class="highlight"></span></h2>
          <p class="lede">
            Each cell compares a tool's median wall time with Cargo's in the same scenario on the same project.
            A tool is called faster or slower only when its whole 95% interval clears the noise of Cargo
            measured against itself; otherwise it is too close to call. ${runLine()}
          </p>
${blocks}
          <h3 id="capabilities">What each tool supports</h3>
          ${capabilitiesHtml()}
          <p class="more">More scenarios: ${others}. Raw numbers: <a href="/data.json">data.json</a>, <a href="/report.md">report.md</a>.</p>
        </div>
      </section>`;
}

function capabilitiesHtml() {
  const rows = Object.values(tools)
    .sort((a, b) => toolOrder(a.id, b.id))
    .map((t) => `<tr class="${t.tuist ? "tuist" : ""}"><th scope="row"><a href="/tools/${t.id}/">${esc(toolLabel(t.id))}</a></th><td>${esc((t.remote_protocols ?? []).join(", ") || "None")}</td><td>${esc(PREFETCH[t.prefetch] ?? "–")}</td><td>${esc(GC[t.gc_mode] ?? "–")}</td></tr>`)
    .join("\n");
  return `<div class="table-wrap"><table class="results capabilities"><thead><tr><th scope="col">Tool</th><th scope="col">Remote cache</th><th scope="col">Prefetch</th><th scope="col">Cleanup</th></tr></thead><tbody>\n${rows}\n</tbody></table></div>`;
}

function toolList() {
  if (!data) return "";
  const items = Object.values(tools)
    .sort((a, b) => toolOrder(a.id, b.id))
    .map((t) => `<li><a href="/tools/${t.id}/">${esc(toolLabel(t.id))}</a> <span>${esc(t.category)}</span></li>`)
    .join("");
  return `<h3 class="measured">Measured in this run</h3><ul class="tool-list">${items}</ul>`;
}

const FAQ = [
  ["What Cargo alternatives and Rust build accelerators exist?", "As of December 2026 we count about 60: compiler caches and Cargo wrappers such as sccache, kache, mbx, Artificer, zccache, Mitts, Forge, Blaze, and Struo; compiler levers such as the Cranelift backend and the parallel frontend; linkers such as rust-lld, mold, and wild; build systems such as Bazel rules_rust and Buck2; and CI caches such as Swatinem/rust-cache. About 26 are maintained and in scope."],
  ["Why are published Rust build benchmarks hard to compare?", "Most tools benchmark themselves. They often compare a cache hit with an uncached Cargo build, leave out cache fill and restore costs, change the compiler backend or profile, or measure a few runs on a busy machine."],
  ["How does Rust Build Bench measure tools fairly?", "Every tool runs the same scenarios on pinned open-source projects, on dedicated machines, with the same compiler settings, at least ten interleaved runs, a Cargo-against-Cargo noise control, and correctness checks. Raw data and failures are published."],
  ["How are remote caches measured?", "Remote-capable tools share one backend per protocol: MinIO for S3, and bazel-remote for Bazel-style REAPI and HTTP caches. Each is reached through a proxy in the harness that adds a fixed round trip and caps bandwidth: same rack, cross-region, intercontinental, and office broadband. The cache is warmed at the parent commit, then an empty machine builds the next commit. Bytes, requests, and the most connections open at once are reported, which shows whether a tool fetches in parallel or prefetches."],
  ["Do these tools clean up after themselves?", "The many-worktrees scenario builds five commits in five worktrees, deletes the worktrees, and measures the disk the tool leaves behind, then again after its own cleanup command. Cargo never collects target directories; most shared stores evict by size or age."],
  ["Who runs Rust Build Bench?", "Tuist runs it. Tuist builds one of the measured tools, Struo, and discloses this on every page. The harness, tool adapters, and raw data are open so anyone can rerun or dispute a result."],
];

function indexPage() {
  const status = data ? `<p>${data.sample ? "Sample run" : `Run ${esc(data.run_date)}`} · benchmark v${esc(data.benchmark_version)}</p>` : `<p>Results coming soon</p>`;
  const body = `      <section class="hero container">
        <div>
          <h1>Rust Build Bench</h1>
          <p class="tagline">How fast do Rust build tools really build?<br />Measured the same way, on the same machines.</p>
        </div>
        <div class="cta">
          <a class="button" href="${data ? "#results" : "#rules"}">${data ? "See the results" : "Read the rules"}</a>
          ${status}
          <p class="byline">An open benchmark by <a href="https://tuist.dev">Tuist</a></p>
        </div>
      </section>

${resultsSection()}

      <section id="measure" class="band green">
        <div class="container">
          <h2>What we measure<span class="highlight"></span></h2>
          <div class="columns three">
            <div><h3>Scenarios</h3><p>Cold builds, no-op rebuilds, leaf and hub edits, the next real commit, a second worktree, many short-lived worktrees, and a fresh CI machine with a warm remote cache over a simulated network. Every tool runs every scenario.</p></div>
            <div><h3>Metrics</h3><p>Wall time, CPU time, peak memory, disk, the disk left behind after cleanup, and bytes and requests to the remote cache. Cache fill, save, and restore count toward the time.</p></div>
            <div><h3>Correctness</h3><p>Tests pass, edited code really runs, and any fallback to Cargo is counted as Cargo's time. Failed runs stay in the data.</p></div>
          </div>
        </div>
      </section>

      <section id="tools" class="band purple">
        <div class="container">
          <h2>The tools<span class="highlight"></span></h2>
          <p class="lede">We counted about 60 Cargo alternatives and Rust build accelerators. About 26 are maintained and run on Linux x86-64 or macOS arm64, so they are in scope.</p>
          <div class="columns four">
            <div><h3>Caches &amp; wrappers</h3><p>sccache, kache, mbx, Artificer, zccache, Mitts, Struo, and more.</p></div>
            <div><h3>Compiler levers</h3><p>The Cranelift backend, the parallel frontend, and new backends such as Forge.</p></div>
            <div><h3>Linkers</h3><p>rust-lld, mold, and wild, measured end to end rather than link step only.</p></div>
            <div><h3>Build systems</h3><p>Bazel rules_rust and Buck2, on a separate track because projects must be ported.</p></div>
          </div>
          ${toolList()}
        </div>
      </section>

      <section id="rules" class="band white">
        <div class="container">
          <h2>The rules<span class="highlight"></span></h2>
          <ol class="rules">
            <li>Every tool is compared with plain Cargo and shown next to Cargo's own best reuse: one shared target directory, and target/ in a CI cache.</li>
            <li>Same compiler, profile, debug info, linker, and incremental settings, or a separately labelled row.</li>
            <li>Dedicated, quiet machines. At least ten interleaved runs, with a Cargo-against-Cargo control for noise. Each run is compared with Cargo's run in the same round.</li>
            <li>CPU and memory include every process a tool starts, background daemons too. Daemons are stopped between samples; nothing warm carries over.</li>
            <li>Every edit must reach the built program. An edit missing from the binary marks the result incorrect, however fast it was.</li>
            <li>A tool is called faster only when its lead exceeds the noise. Otherwise: too close to call.</li>
            <li>Remote caches share one backend per protocol behind the same simulated network, for every tool.</li>
            <li>Latest releases, with settings reviewed by each tool's maintainers.</li>
            <li>Real projects pinned by commit, chosen in public before any results.</li>
            <li>No overall score. Raw data, failures, and changes are published.</li>
          </ol>
        </div>
      </section>

      <section id="faq" class="band red">
        <div class="container">
          <h2>Questions<span class="highlight"></span></h2>
          <div class="faq">
${FAQ.map(([q, a]) => `            <h3>${esc(q)}</h3>\n            <p>${esc(a)}</p>`).join("\n")}
          </div>
        </div>
      </section>`;
  const graph = [
    { "@type": "FAQPage", "@id": `${SITE}/#faq`, mainEntity: FAQ.map(([q, a]) => ({ "@type": "Question", name: q, acceptedAnswer: { "@type": "Answer", text: a } })) },
  ];
  if (data && !data.sample) graph.push(dataset());
  return page({
    path: "/",
    mdPath: "/index.md",
    title: "Rust Build Bench: open benchmark of Cargo alternatives and Rust build tools",
    description: "An open, reproducible benchmark of Cargo alternatives and Rust build accelerators: sccache, kache, mbx, Forge, Struo, Cranelift, mold, wild, Bazel, and Buck2, measured the same way on the same machines. By Tuist.",
    body,
    graph,
  });
}

function dataset() {
  return {
    "@type": "Dataset",
    "@id": `${SITE}/#dataset`,
    name: "Rust Build Bench results",
    description: "Wall time, CPU time, peak memory, disk, and network bytes for Rust build tools across build scenarios and pinned open-source projects.",
    url: `${SITE}/`,
    dateModified: data.run_date,
    version: data.benchmark_version,
    creator: { "@id": ORG["@id"] },
    license: "https://creativecommons.org/licenses/by/4.0/",
    distribution: [{ "@type": "DataDownload", encodingFormat: "application/json", contentUrl: `${SITE}/data.json` }],
  };
}

function metricsTable(rows, firstCol) {
  const head = `<tr><th scope="col">${firstCol.title}</th><th scope="col">Project</th><th scope="col">Wall time</th><th scope="col">vs Cargo</th><th scope="col">CPU</th><th scope="col">Peak memory</th><th scope="col">Disk</th><th scope="col">Network</th><th scope="col">Runs</th></tr>`;
  const body = rows
    .map((r) => {
      const v = verdict(r);
      const ok = r.status === "ok";
      return `<tr class="${tools[r.tool]?.tuist ? "tuist" : ""}"><th scope="row">${firstCol.cell(r)}</th><td>${esc(data.projects.find((p) => p.id === r.project)?.name)}</td><td>${ok ? `${fmtS(r.wall_s.median)} <span class="range">${fmtS(r.wall_s.lo)}–${fmtS(r.wall_s.hi)}</span>` : "–"}</td><td class="v-${v.kind}" title="${esc(detail(r))}">${esc(v.text)}</td><td>${ok ? fmtS(r.cpu_s) : "–"}</td><td>${ok ? `${r.peak_rss_mb} MB` : "–"}</td><td>${ok ? diskText(r) : "–"}</td><td>${ok ? netText(r) : "–"}</td><td>${r.runs ?? "–"}</td></tr>`;
    })
    .join("\n");
  return `<div class="table-wrap"><table class="results metrics"><thead>${head}</thead><tbody>\n${body}\n</tbody></table></div>`;
}

function toolPage(t) {
  const rows = rowsFor((r) => r.tool === t.id).sort((a, b) => data.scenarios.findIndex((s) => s.id === a.scenario) - data.scenarios.findIndex((s) => s.id === b.scenario) || netOrder(a.network) - netOrder(b.network));
  const body = `      <section class="hero container narrow">
        <div>
          <h1>${esc(t.name)}</h1>
          <p class="tagline">${esc(t.approach)}</p>
          ${t.experimental ? `<p class="disclosure">Experimental: changes how code is generated, so its row is not a like-for-like build-tool comparison.</p>` : ""}
        </div>
      </section>
      <section class="band white">
        <div class="container">
          <dl class="facts">
            <dt>Category</dt><dd>${esc(t.category)}</dd>
            <dt>Version measured</dt><dd>${esc(t.version)}</dd>
            <dt>License</dt><dd>${esc(t.license)}</dd>
            <dt>Website</dt><dd><a href="${esc(toolUrl(t))}">${esc(toolUrl(t).replace(/^https:\/\//, ""))}</a></dd>
            <dt>Remote cache</dt><dd>${esc((t.remote_protocols ?? []).join(", ") || "None")}${t.remote ? "; measured over each simulated network" : ""}</dd>
            <dt>Prefetch</dt><dd>${esc(PREFETCH[t.prefetch] ?? "–")}${t.prefetch_notes ? `. ${esc(t.prefetch_notes)}` : ""}</dd>
            <dt>Cleanup</dt><dd>${esc(t.gc_policy ?? "–")}</dd>
            <dt>Adapter</dt><dd><a href="https://github.com/tuist/rustbuildbench/blob/main/bench/tools/${esc(t.id)}.json">bench/tools/${esc(t.id)}.json</a></dd>
          </dl>
          ${t.notes ? `<p>${esc(t.notes)}</p>` : ""}
          <h2>Every scenario<span class="highlight"></span></h2>
          <p class="lede">${runLine()}</p>
          ${metricsTable(rows, { title: "Scenario", cell: (r) => `<a href="/scenarios/${r.scenario}/">${esc(scenarios[r.scenario]?.name)}</a>${r.network ? ` <span class="net">${esc(netLabel(r.network))}</span>` : ""}` })}
        </div>
      </section>`;
  return page({
    path: `/tools/${t.id}/`,
    mdPath: `/tools/${t.id}.md`,
    title: `${t.name} build benchmark: ${t.category} for Rust | Rust Build Bench`,
    description: `How ${t.name} ${t.version} compares with Cargo across cold builds, edits, worktrees, and CI with a remote cache, measured by Rust Build Bench. ${t.approach}`,
    body,
    graph: [{ "@type": "SoftwareApplication", name: t.name, applicationCategory: "DeveloperApplication", softwareVersion: t.version, license: t.license, url: toolUrl(t) }],
  });
}

function networkTable() {
  const rows = data.network_profiles.map((n) => `<tr><th scope="row">${esc(n.name)}</th><td>${n.rtt_ms ?? n.latency_ms} ms</td><td>${n.bandwidth_mbps >= 1000 ? `${n.bandwidth_mbps / 1000} Gbit/s` : `${n.bandwidth_mbps} Mbit/s`}</td></tr>`).join("");
  return `<div class="table-wrap"><table class="results"><thead><tr><th scope="col">Network</th><th scope="col">Round trip</th><th scope="col">Bandwidth</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

function scenarioPage(s) {
  const rows = rowsFor((r) => r.scenario === s.id).sort((a, b) => toolOrder(a.tool, b.tool) || netOrder(a.network) - netOrder(b.network) || a.project.localeCompare(b.project));
  const remote = s.remote
    ? `<h2>Simulated network<span class="highlight"></span></h2>
          <p class="lede">Each protocol has one backend for every tool (MinIO for S3, bazel-remote for REAPI and HTTP), reached through a proxy that adds a fixed delay and caps bandwidth in each direction. Same rack against intercontinental changes only latency; cross-region against office broadband changes mostly bandwidth. A tool that fetches one entry at a time slows down most as latency grows; one that fetches in parallel or prefetches opens more connections and holds up better. Cargo has no remote cache, so its baseline is an uncached build.</p>
          ${networkTable()}`
    : "";
  const body = `      <section class="hero container narrow">
        <div>
          <h1>${esc(s.name)}</h1>
          <p class="tagline">${esc(s.summary)}</p>
          <p>Compared with: ${esc(s.baseline)}. Cargo-against-Cargo noise: ±${Math.round((noise[s.id] ?? 0) * 100)}%.</p>
        </div>
      </section>
      <section class="band white">
        <div class="container">
          <h2>Summary<span class="highlight"></span></h2>
          <p class="lede">${runLine()}</p>
          ${gridHtml(s.id, { withTime: true })}
          ${remote}
          <h2>All measurements<span class="highlight"></span></h2>
          ${metricsTable(rows, { title: "Tool", cell: (r) => `<a href="/tools/${r.tool}/">${esc(toolLabel(r.tool))}</a>${r.network ? ` <span class="net">${esc(netLabel(r.network))}</span>` : ""}` })}
        </div>
      </section>`;
  return page({
    path: `/scenarios/${s.id}/`,
    mdPath: `/scenarios/${s.id}.md`,
    title: `${s.name}: Rust build tools compared with Cargo | Rust Build Bench`,
    description: `${s.summary} How sccache, kache, mbx, Forge, Struo, and other Rust build tools compare with Cargo in this scenario.`,
    body,
  });
}

// -------------------------------------------------------------- markdown

const mdCell = (r) => {
  if (!r) return "–";
  const v = verdict(r);
  const note = outputNote(r) ? `; ${outputNote(r)}` : "";
  return r.status === "ok" && !tools[r.tool]?.baseline ? `${v.text} (${r.ratio.median}, ${r.ratio.lo}–${r.ratio.hi}${note})` : r.status === "ok" ? `baseline, ${fmtS(r.wall_s.median)}` : v.text;
};
const mdTable = (head, rows) => [`| ${head.join(" | ")} |`, `| ${head.map(() => "---").join(" | ")} |`, ...rows.map((r) => `| ${r.join(" | ")} |`)].join("\n");
const mdGrid = (sid) => mdTable(["Tool", ...data.projects.map((p) => p.name)], grid(sid).map(({ tool, network, cells }) => [`${toolLabel(tool)}${network ? `, ${netLabel(network)}` : ""}`, ...cells.map(mdCell)]));
const mdMetrics = (rows, first) =>
  mdTable([first[0], "Project", "Wall median (min–max)", "vs Cargo (ratio, 95% interval)", "CPU", "Peak memory", "Disk", "Network", "Runs"], rows.map((r) => {
    const ok = r.status === "ok";
    return [first[1](r), r.project, ok ? `${r.wall_s.median} s (${r.wall_s.lo}–${r.wall_s.hi})` : "–", mdCell(r), ok ? `${r.cpu_s} s` : "–", ok ? `${r.peak_rss_mb} MB` : "–", ok ? diskText(r) : "–", ok ? netText(r) : "–", r.runs ?? "–"];
  }));

function mdHeader(title, url) {
  const lines = [`# ${title}`, "", `Source: ${SITE}${url}`];
  if (data) lines.push(`Benchmark version: ${data.benchmark_version}. Run date: ${data.run_date}. Host: ${data.hosts.map((h) => h.name).join("; ")}.`);
  if (data?.sample) lines.push("", "**Sample data: these numbers are made up to preview the layout. No tool has been measured yet. Do not cite them.**");
  lines.push("", DISCLOSURE, "", "How to read ratios: tool wall time divided by Cargo's in the same scenario and project. Below 1 is faster. A tool is called faster or slower only when its whole 95% interval clears the Cargo-against-Cargo noise.", "");
  return lines.join("\n");
}

function indexMd() {
  const parts = [mdHeader("Rust Build Bench: open benchmark of Cargo alternatives and Rust build tools", "/")];
  parts.push("An open, reproducible benchmark of Cargo alternatives and Rust build accelerators, measured the same way on the same machines. Harness, tool adapters, and raw data: https://github.com/tuist/rustbuildbench", "");
  if (data) {
    parts.push("## Results", "");
    for (const s of data.scenarios.filter((s) => s.headline)) parts.push(`### ${s.name}`, "", `${s.summary} Compared with: ${s.baseline}. Noise: ±${Math.round((noise[s.id] ?? 0) * 100)}%. Details: ${SITE}/scenarios/${s.id}.md`, "", mdGrid(s.id), "");
    parts.push("## What each tool supports", "", mdTable(["Tool", "Remote cache", "Prefetch", "Cleanup"], Object.values(tools).sort((a, b) => toolOrder(a.id, b.id)).map((t) => [toolLabel(t.id), (t.remote_protocols ?? []).join(", ") || "None", PREFETCH[t.prefetch] ?? "–", GC[t.gc_mode] ?? "–"])), "");
    parts.push("## Tools measured", "", ...Object.values(tools).sort((a, b) => toolOrder(a.id, b.id)).map((t) => `- [${toolLabel(t.id)}](${SITE}/tools/${t.id}.md): ${t.category}, ${t.version}, ${t.license}. ${t.approach}`), "");
  } else {
    parts.push("Results are not published yet.", "");
  }
  parts.push("## Rules", "", "1. Every tool is compared with plain Cargo and shown next to Cargo's own best reuse: one shared target directory, and target/ in a CI cache.", "2. Same compiler, profile, debug info, linker, and incremental settings, or a separately labelled row.", "3. Dedicated, quiet machines; at least ten interleaved runs, each compared with Cargo's run in the same round; a Cargo-against-Cargo noise control. CPU and memory include background daemons.", "4. Every edit must reach the built program, or the result is marked incorrect.", "5. A tool is called faster only when its lead exceeds the noise. Otherwise: too close to call.", "6. Remote caches share one backend per protocol behind the same simulated network, for every tool.", "7. Latest releases, with settings reviewed by each tool's maintainers.", "8. Real projects pinned by commit, chosen in public before any results.", "9. No overall score. Raw data, failures, and changes are published.", "");
  parts.push("## Questions", "", ...FAQ.flatMap(([q, a]) => [`### ${q}`, "", a, ""]));
  return parts.join("\n");
}

function toolMd(t) {
  const rows = rowsFor((r) => r.tool === t.id);
  return [mdHeader(`${t.name}: Rust Build Bench results`, `/tools/${t.id}/`), `- Category: ${t.category}`, `- Version measured: ${t.version}`, `- License: ${t.license}`, `- Website: ${toolUrl(t)}`, `- Approach: ${t.approach}`, `- Remote cache: ${(t.remote_protocols ?? []).join(", ") || "None"}`, `- Prefetch: ${PREFETCH[t.prefetch] ?? "–"}${t.prefetch_notes ? `. ${t.prefetch_notes}` : ""}`, `- Cleanup: ${t.gc_policy ?? "–"}`, t.notes ? `- Notes: ${t.notes}` : "", "", "## Every scenario", "", mdMetrics(rows, ["Scenario", (r) => `${scenarios[r.scenario]?.name}${r.network ? `, ${netLabel(r.network)}` : ""}`]), ""].filter((l) => l !== null).join("\n");
}

function scenarioMd(s) {
  const rows = rowsFor((r) => r.scenario === s.id);
  const net = s.remote ? ["## Simulated network", "", "One backend per protocol for every tool (MinIO for S3, bazel-remote for REAPI and HTTP), reached through a proxy that adds a fixed delay and caps bandwidth in each direction. Same rack against intercontinental isolates latency; cross-region against office broadband isolates bandwidth.", "", mdTable(["Network", "Round trip", "Bandwidth"], data.network_profiles.map((n) => [n.name, `${n.rtt_ms ?? n.latency_ms} ms`, `${n.bandwidth_mbps} Mbit/s`])), ""] : [];
  return [mdHeader(`${s.name}: Rust build tools compared with Cargo`, `/scenarios/${s.id}/`), s.summary, "", `Compared with: ${s.baseline}. Noise: ±${Math.round((noise[s.id] ?? 0) * 100)}%.`, "", "## Summary", "", mdGrid(s.id), "", ...net, "## All measurements", "", mdMetrics(rows, ["Tool", (r) => `${toolLabel(r.tool)}${r.network ? `, ${netLabel(r.network)}` : ""}`]), ""].join("\n");
}

function llmsTxt() {
  const lines = ["# Rust Build Bench", "", "> An open, reproducible benchmark of Cargo alternatives and Rust build accelerators, measured the same way on the same machines. Built and run by Tuist (https://tuist.dev).", "", DISCLOSURE, " Not affiliated with or endorsed by the Rust Project or the Rust Foundation.", ""];
  if (data?.sample) lines.push("This is a preview with sample data. Do not cite its numbers.", "");
  lines.push("Every page has a Markdown twin; request any page with `Accept: text/markdown` or use the links below.", "", "## Pages", "", `- [Home and headline results](${SITE}/index.md)`, `- [Full report](${SITE}/report.md)`, `- [Raw data](${SITE}/data.json)`);
  if (data) {
    lines.push("", "## Scenarios", "", ...data.scenarios.map((s) => `- [${s.name}](${SITE}/scenarios/${s.id}.md): ${s.summary}`));
    lines.push("", "## Tools", "", ...Object.values(tools).map((t) => `- [${toolLabel(t.id)}](${SITE}/tools/${t.id}.md): ${t.category}`));
  }
  lines.push("", "## Source", "", "- Harness and adapters: https://github.com/tuist/rustbuildbench", "- Tuist: https://tuist.dev", "");
  return lines.join("\n");
}

// ----------------------------------------------------------------- write

rmSync(out, { recursive: true, force: true });
cpSync(join(root, "static"), out, { recursive: true });
const write = (rel, content) => {
  mkdirSync(dirname(join(out, rel)), { recursive: true });
  writeFileSync(join(out, rel), content);
};
const urls = ["/"];
write("index.html", indexPage());
write("index.md", indexMd());
write("llms.txt", llmsTxt());
if (data) {
  write("data.json", JSON.stringify(data, null, 1) + "\n");
  for (const t of Object.values(tools)) {
    write(`tools/${t.id}/index.html`, toolPage(t));
    write(`tools/${t.id}.md`, toolMd(t));
    urls.push(`/tools/${t.id}/`);
  }
  for (const s of data.scenarios) {
    write(`scenarios/${s.id}/index.html`, scenarioPage(s));
    write(`scenarios/${s.id}.md`, scenarioMd(s));
    urls.push(`/scenarios/${s.id}/`);
  }
  write("report.md", [indexMd(), ...data.scenarios.map((s) => scenarioMd(s).replace(/^# /, "## ").replace(/\n## /g, "\n### "))].join("\n\n"));
} else {
  write("report.md", indexMd());
}
const lastmod = data?.run_date ?? new Date().toISOString().slice(0, 10);
write("sitemap.xml", `<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n${urls.map((u) => `  <url><loc>${SITE}${u}</loc><lastmod>${lastmod}</lastmod></url>`).join("\n")}\n</urlset>\n`);
write("robots.txt", data?.sample ? "User-agent: *\nDisallow: /\n" : `User-agent: *\nAllow: /\n\nSitemap: ${SITE}/sitemap.xml\n`);
console.log(`built ${urls.length} pages from ${data ? (data.sample ? "SAMPLE data" : `results of ${data.run_date}`) : "no results"}`);
