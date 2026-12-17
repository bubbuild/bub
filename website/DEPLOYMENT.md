# Website Deployment

## Goal

The `website/` directory is the docs and marketing site for Bub, built as a pure
static Astro + Starlight site and deployed to GitHub Pages via GitHub Actions.

## GitHub Pages

Deployment is handled by [`.github/workflows/pages.yml`](../.github/workflows/pages.yml)
using the official GitHub Pages Actions workflow (`actions/configure-pages`,
`actions/upload-pages-artifact`, and `actions/deploy-pages`), without a
`gh-pages` branch.

### One-Time Repository Setup

In GitHub repository settings (**Settings -> Pages**):

- **Build and deployment -> Source**: **GitHub Actions**
- **Custom domain**: `bub.build`
- **Enforce HTTPS**: enabled once DNS and TLS provisioning complete

When deploying with GitHub Actions (`actions/deploy-pages`), GitHub Pages
manages the custom domain through repository settings and ignores any `CNAME`
file in the uploaded artifact, so the repo does not keep a `public/CNAME` file.
Because the site is deployed from an Actions artifact rather than a Jekyll
branch build, `/_astro/` assets are served directly without needing `.nojekyll`.

Ensure DNS for `bub.build` points to GitHub Pages (removing any previous
Cloudflare Workers route for the domain during cutover).

### Build Configuration

- Output directory: `website/dist` (pure static HTML, CSS, JS, images, OG PNGs,
  Pagefind index, `llms.txt`, and `404.html`)
- Canonical URL: `SITE_URL=https://bub.build` (default in `astro.config.mjs`,
  also passed explicitly by `pages.yml`)
- Node version: pinned in `website/.node-version`
- Package manager version: pinned as `packageManager` in `website/package.json`
- GitHub API stats: fetched at build time by the `github` Content Layer
  collection in `src/content.config.ts`; `pages.yml` passes `${{ github.token }}`
  as `GITHUB_TOKEN` to avoid unauthenticated rate limits

## Local Development

The local developer entrypoints target `website/`:

- `make docs`: start `astro dev`
- `make docs-test`: run the production static build (`astro build`)
- `make docs-preview`: serve the built static output locally (`astro preview`)

## GitHub Actions Responsibilities

- `main.yml` runs `astro check`, `oxfmt --check`, `pele.test.mjs`, and
  `astro build` on pull requests and pushes to `main`
- `pages.yml` builds and deploys `website/dist` to GitHub Pages on pushes to
  `main` affecting `website/` (or `.github/workflows/pages.yml`) and on manual
  `workflow_dispatch`
- `on-release-main.yml` handles package and container release tasks
