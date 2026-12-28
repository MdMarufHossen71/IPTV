# Automation & hosting runbook

How this static IPTV site maintains itself, how it is deployed to
Cloudflare Pages, and how the owner operates and inspects every job.
No permanently running server is involved: GitHub Actions performs all
scheduled maintenance and publishes static files.

## 1. Workflows at a glance

| Workflow file | Trigger | What it does | Commits |
| --- | --- | --- | --- |
| `.github/workflows/data-sync.yml` | Daily 09:17 Asia/Dhaka (`17 3 * * *` UTC) + manual | Fetch iptv-org API + BD playlist, build catalog/playlists/EPG, validate + test, commit generated data if changed, deploy | Generated data only |
| `.github/workflows/stream-health.yml` | Every 12 h at 09:17 & 21:17 BD (`17 3,15 * * *` UTC) + manual | Check every stream independently, fold health into `channels.json`, regenerate playlists, validate, commit if changed, deploy | Health data only |
| `.github/workflows/epg-refresh.yml` | Every 6 h (`17 3,9,15,21 * * *` UTC) + manual | Fetch XMLTV guide, filter to catalog channels, write compact `data/epg.json` + `epg.xml`, validate, commit if changed, deploy | EPG data only |
| `.github/workflows/deploy.yml` | Push to `main` (human/PR merges) + manual | Test + validate, stage `_site`, deploy | Never commits |

Convert any Bangladesh time to cron as: **UTC = BD − 6 hours** (no DST).
Schedules avoid minute 0 on purpose.

### Why deployment is inside each maintenance workflow

Commits created with the built-in `GITHUB_TOKEN` do **not** trigger
ordinary `push` workflows. Therefore every maintenance workflow is
self-contained: *build → validate → conditional commit (generated files
only) → stage `_site` → deploy*. The standalone `deploy.yml` covers
normal code pushes to `main`. Nothing assumes a bot commit will retrigger
CI.

### No-op behaviour

- Timestamps in CI are rounded to the hour (`IPTV_GENERATED_AT`), so a
  rerun with unchanged upstream data produces byte-identical files.
- Each workflow stages an explicit whitelist of generated files and uses
  `git diff --cached --quiet`; empty diffs produce **no commit and no
  deployment** (unless you tick `force_deploy` on a manual run).
- Automated commits only ever touch: `channels.json`, `playlist.m3u`,
  `playlist-all.m3u`, `epg.xml`, `data/catalog.json`, `data/epg.json`,
  `data/sources.json`, `data/review-queue.json`,
  `reports/stream-status.json`, `reports/stream-status.csv`,
  `reports/health-report.json`, `reports/build-report.json`,
  `reports/legacy-audit.json`, `reports/epg-report.json`.
  Application code can never be overwritten by automation.

### Failure behaviour

- A failing upstream source never destroys existing data: the sync merges
  streams into the previous catalog, retains not-rediscovered streams as
  `stale` for the configured retention window (30 days,
  `data/maintenance.json`), and never deletes manually pinned streams.
- The EPG build refuses to overwrite good data if *all* guide sources fail.
- Validation failure (`scripts/validate_site.py`) or test failure blocks
  both commit and deployment.
- A channel is marked offline only when **all** its streams repeatedly
  fail (`offline_failure_threshold`, default 3 consecutive broken checks).
  One failed check changes only that stream's status.
- Every run uploads its reports as a workflow artifact (30-day retention)
  and writes a deployment summary to the run page.

## 2. Permissions (least privilege)

Top-level permissions are `contents: read` everywhere. Only the jobs that
need them add:

| Permission | Used by | Why |
| --- | --- | --- |
| `contents: write` | maintenance *sync/check/epg* jobs only | Commit generated data to `main` |
| `pages: write` + `id-token: write` | deploy jobs | GitHub Pages backup deployment (optional) and environment URL reporting |
| `actions: write` | — | Not used; not granted |

Only the built-in `GITHUB_TOKEN` is used for git operations — no personal
access token is required. Cloudflare credentials (below) are repository
secrets, never logged and never committed. All third-party Actions are
pinned to full commit SHAs with version comments.

## 3. Cloudflare Pages setup (owner action required — one time)

Production deployment is **not complete until these steps are done and a
real deployment is verified** in the Cloudflare dashboard / on the live
URL. The code and workflows are ready; only your Cloudflare account
authorization is missing.

### Option A — GitHub Actions deployment (recommended; works for bot commits)

1. In the [Cloudflare dashboard](https://dash.cloudflare.com) → **Workers &
   Pages** → **Create** → **Pages** → **Connect to Git** (or create a
   project named `iptv` for direct upload) if you have not already.
2. Note your **Account ID** (dashboard right sidebar / Workers & Pages
   overview URL).
3. Create an API token: **My Profile → API Tokens → Create Token →
   Custom token** with permission **Account · Cloudflare Pages · Edit**,
   scoped to your account. (Account API tokens are the least-privilege
   option for Pages deploys.) The token must belong to the **same Cloudflare
   account** that owns the `iptv` Pages project. Verify locally with:
   `npx wrangler pages deployment list --project-name=iptv` (it must not
   say "Project not found").
4. In GitHub: repo **Settings → Secrets and variables → Actions** →
   add repository secrets:
   - `CLOUDFLARE_API_TOKEN` = the token above
   - `CLOUDFLARE_ACCOUNT_ID` = your account ID
5. Optional repository variable: `CLOUDFLARE_PAGES_PROJECT_NAME`
   (defaults to `iptv` in the workflows).
6. Trigger **Actions → Data synchronization → Run workflow** on `main`.
   The deploy job must show the Cloudflare step green. Without the
   secrets the job succeeds with a warning and skips deployment — that
   warning is intentional so forks/CI without credentials don't fail.

### Option B — Dashboard Git integration (automatic code deploys)

In the Pages project settings, connect this repository and configure:

- Production branch: `main`
- Build command: `python3 scripts/stage_site.py`
- Build output directory: `_site`

Preview deployments for feature branches/PRs are then created
automatically by Cloudflare's GitHub app. Note: dashboard Git deploys
trigger on normal pushes; the Actions deployment in Option A is what
guarantees bot-generated data commits get deployed too. Using both is
fine — they deploy the same `_site` artifact.

### Verify a real production deployment

1. Open the Pages project → **Deployments** — a deployment for the
   expected commit SHA with your custom domain/`*.pages.dev` URL.
2. Visit the production URL and check: home loads, at least one channel
   plays, `#about` dashboard shows “Last deployment (recorded at build)”
   with a recent timestamp (written by `scripts/stage_site.py` from CI
   environment variables), and View-Source shows `_headers` applied
   (security/cache headers in DevTools → Network).
3. Do not report “production deployed” until step 1–2 succeed. Until the
   secrets above exist, the site is only deployed wherever you manually
   verified it (e.g. a local preview or the legacy GitHub Pages URL).

### 3A. Fixing a failed Pages build ("Missing entry-point to Worker script or to assets directory")

Observed failure (2026-12-28): the Pages project `iptv` was running the
Git-integration build command `npx wrangler deploy`, which is the
*Workers* command. Wrangler 4 then failed with:

```
✘ [ERROR] Missing entry-point to Worker script or to assets directory
```

Cause: a Pages asset project must be built as static files and uploaded
with `wrangler pages deploy` (or a build command that produces `_site`),
never `wrangler deploy`. `wrangler.toml` must not contain a `main`
entry-point for this project.

Fix (owner action, one time) — use exactly one authoritative pipeline:

**Option 1 (recommended): GitHub Actions is authoritative; disconnect Git
builds.** Cloudflare Dashboard → Workers & Pages → `iptv` → Settings →
General → **Connect to Git** → disconnect (or, if available, disable
automatic production builds). Then all production deploys go through
`.github/workflows/deploy.yml` / the maintenance workflows using
`wrangler pages deploy _site`. Preview builds from Git are lost; if you
need previews, keep Git integration but choose Option 2.

**Option 2: keep Git integration but correct its build.**
Dashboard → `iptv` → **Settings** → **Builds and deployments** (or
**Builds**):
- Build command: `python3 scripts/stage_site.py`
- Build output directory: `_site`
- Production branch: `main`
Do **not** use `npx wrangler deploy` here. If both Git and Actions deploy
production, disable one of them to avoid duplicate/racing deployments.

Local verification of the same command:

```
python scripts/stage_site.py
python scripts/validate_site.py
npx wrangler@4.177.0 pages deploy _site --project-name=iptv --branch=main
```

The deploy script also fails fast if `_site/index.html`, `player.html`,
`channels.json`, both playlists, `epg.xml`, `data/catalog.json`,
`assets/js/player.js` or `assets/css/style.css` are missing, and fails if
`CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_ACCOUNT_ID` are absent.

### Optional GitHub Pages backup

Set repository variable `ENABLE_GITHUB_PAGES=true` to additionally deploy
each `_site` to GitHub Pages. It is off by default; Cloudflare Pages is
the primary host. No stream is ever proxied through Cloudflare Workers —
Pages serves only static files, and the browser loads HLS directly from
each broadcaster/CDN.

## 4. Inspecting and manually triggering runs

GitHub UI: **Actions** tab → pick *Data synchronization* /
*Stream health verification* / *EPG refresh* / *Deploy website* →
**Run workflow** (choose `main`) → open the run → download
`*-reports-*` artifacts → read the Deployment summary at the bottom.

GitHub CLI equivalents (from a machine with `gh` authenticated):

```bash
gh workflow run data-sync.yml --ref main
gh workflow run stream-health.yml --ref main
gh workflow run epg-refresh.yml --ref main
gh workflow run deploy.yml --ref main
gh run list --workflow data-sync.yml --limit 5
gh run download <run-id>   # reports artifacts
```

Manual runs on non-`main` branches build/validate/preview-deploy but
never commit data (the commit step checks the ref is `main`).

## 5. Maintenance dashboard & reports

The site's **About & Maintenance Status** section (`#about`) shows last
sync / verification / EPG / deployment timestamps (Asia/Dhaka), channel
counts by availability, and a link to Actions. It renders only published
static reports (`data/catalog.json`, `reports/stream-status.json`,
`reports/epg-report.json`, `data/deployment.json`) — it is not live
monitoring. Full machine-readable history lives in `reports/` in git and
in per-run artifacts.

Optional alerts: configure GitHub's built-in run-failure notifications
(**Settings → Notifications → Actions**) per account; no external service
is required by this project.

## 6. Tunables (`data/maintenance.json`)

`offline_failure_threshold` (3), `health_freshness_hours` (72),
`max_streams_per_channel` (12), `stream_retention_days` (30),
`health_concurrency` (12), `health_timeout_seconds` (10),
`health_max_redirects` (5). Policy rules live in `data/policy.json`
(merged over safe defaults in `scripts/policy.py`).

## 7. Known limitations (honest)

- Stream health is point-in-time evidence from GitHub-hosted runners
  (US region): “geo-restricted” frequently means “unavailable from the
  checker’s region”, not globally. The player/browser may succeed where
  the checker could not, and vice versa.
- “Playable” from the checker = playlist + one media segment reached;
  actual decoding/playback is only proven in a real browser (the player
  performs its own failover).
- EPG coverage depends on the upstream guide: 70/94 channels currently.
  Bangladeshi channels have no published guide source and show as
  unavailable.
- Scheduled workflows can be delayed/dropped by GitHub under load;
  the next scheduled/manual run recovers automatically.
- Future backend options (Workers/KV/D1/R2) are intentionally not used:
  there is no requirement that a static site cannot meet today.
