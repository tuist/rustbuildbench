# Rust Build Bench

Source for [rustbuildbench.com](https://rustbuildbench.com), an open, reproducible
benchmark of Rust build tools. Run by [Tuist](https://tuist.dev), which builds two of
the tools it measures (Struo and Tuist's Cargo cache).

| Directory | What it holds |
| --- | --- |
| [`bench/`](bench/README.md) | The harness, tool adapters, projects, scenarios, and network profiles. Anyone can run it. |
| `results/` | Aggregated results the site publishes, plus `raw/` samples. `sample.json` is made-up preview data. |
| `scripts/` | `build.mjs` builds the site into `public/`; `make-sample.mjs` writes `results/sample.json`. |
| `static/` | Stylesheet, favicon, and `og.png`, copied into `public/`. |
| `og/` | Source of `og.png`, which uses the site's stylesheet. Regenerate with `og/render.sh`. |
| `src/` | The Cloudflare Worker. |

## Site

`scripts/build.mjs` turns the newest `results/*.json` into HTML pages, a Markdown twin of
every page (`/index.md`, `/tools/<id>.md`, `/scenarios/<id>.md`), `report.md`,
`data.json`, `llms.txt`, and the sitemap. Production builds never use sample data;
without real results the site shows "results coming soon".

The Worker (`src/index.js`) serves `public/` on `rustbuildbench.com`, returns the
Markdown twin when a request sends `Accept: text/markdown`, and redirects `www` and
`rustbuildbench.dev` to the canonical host.

```sh
mise install
mise run preview   # build with sample data into public/
mise run build     # production build
```

## Deployment

Every push to `main` deploys through `.github/workflows/deploy.yml`, which runs
`mise run deploy` (build, then `wrangler deploy`) in the `cloudflare` environment. It
needs the environment secret `CLOUDFLARE_API_TOKEN` (Workers Scripts and Workers Routes
edit, plus DNS edit on both zones) and the environment variable `CLOUDFLARE_ACCOUNT_ID`.
