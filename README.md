# Rust Build Bench

Source for [rustbuildbench.com](https://rustbuildbench.com), an open, reproducible
benchmark of Rust build tools. Run by [Tuist](https://tuist.dev), which builds two of
the tools it measures (Struo and Tuist's Cargo cache).

## Site

A Cloudflare Worker (`src/index.js`) serves the static files in `public/` on
`rustbuildbench.com` and redirects `www` and `rustbuildbench.dev` to it.

```sh
mise install
mise run dev      # local preview
```

## Deployment

Every push to `main` deploys through `.github/workflows/deploy.yml`, which runs
`wrangler deploy` in the `cloudflare` environment. It needs the environment secret
`CLOUDFLARE_API_TOKEN` (Workers Scripts and Workers Routes edit, plus DNS edit on
both zones) and the environment variable `CLOUDFLARE_ACCOUNT_ID`.
