# IPTV — Free Live TV Channels

A fast, static, automatically maintained live-TV directory and player.
Watch Bangladeshi priority channels plus world news, sports, movies, music,
documentaries and kids channels directly in your browser — no app, no
registration. Every channel carries **all of its eligible stream links**;
if one link fails, the player automatically tries the next source.

**Production hosting:** Cloudflare Pages (GitHub is the source of truth).
GitHub Pages remains available as an optional backup deployment target.
See [docs/AUTOMATION.md](docs/AUTOMATION.md) for the one-time Cloudflare
account setup that only the repository owner can complete.

## Current catalog (auto-generated, do not edit by hand)

| Metric | Count |
| --- | --- |
| Channels | 94 |
| Stream links (all variants) | 354 |
| Bangladeshi channels | 9 |
| Countries | 18 |
| Categories | 16 |
| Languages | 19 |
| Channels with EPG programme data | 70 (2,877 programmes) |

Latest stream verification (automated, server-side): 273 playable,
2 HLS-valid, 34 geo-restricted from the checker region, 24 unsupported,
19 broken. 80 channels available, 7 degraded, 7 unverified, 0 offline.
See `reports/health-report.json` for the full honest breakdown —
"playable" means the HLS playlist and a media segment were reachable;
video decoding is not tested by the monitor.

_Manual entries preserved:_ BTV National and BTV World (official
`btvlive.gov.bd` streams) are curated by hand in
`data/manual_channels.json` and are never overwritten by automation.

## Features

- **One canonical record per channel, many streams** (`streams[]` with
  per-stream quality, source repository, trust, status, latency,
  failure count and discovery timestamps). `url` + `fallback_urls` are
  kept as a backward-compatible view of the ranked streams.
- **Intelligent player** — custom accessible controls (play/pause,
  volume, mute, seek, fullscreen, PiP, keyboard shortcuts, prev/next
  channel), manual source selection, automatic failover with a
  per-session retry policy, EPG now/next, related channels.
- **TV Guide (EPG)** — now/next and full-day schedules in Asia/Dhaka
  time from filtered XMLTV data (`data/epg.json`, `epg.xml`). Channels
  without published guide data say so instead of inventing schedules.
- **Playlist Manager** — import your own M3U/M3U8 files or URLs
  (subject to CORS), organise multiple playlists, detect duplicates,
  export `.m3u`. Stored only in your browser.
- **Discovery** — search (including aliases), country/language/quality
  filters, category tabs, sorting, favorites, recently watched,
  Countries and Categories directories, maintenance dashboard.
- **PWA** — installable manifest, offline app shell (service worker
  never caches third-party streams), generated icons.
- **Two generated playlists** — `playlist.m3u` (one preferred stream per
  channel) and `playlist-all.m3u` (every eligible stream variant).

## Run locally

```bash
python scripts/build_data.py --offline   # use cache, or drop --offline to fetch
python scripts/build_epg.py
python scripts/validate_site.py
python -m pytest tests -q
python scripts/stage_site.py             # builds ./_site
python -m http.server 8137 --directory _site
# open http://127.0.0.1:8137
```

## How the data stays fresh (automation summary)

GitHub Actions does all routine maintenance; no approval is needed for
validated data updates, and application code never changes automatically.

| Job | Schedule (Asia/Dhaka) | UTC cron |
| --- | --- | --- |
| Data synchronization | Daily 09:17 | `17 3 * * *` |
| Stream health verification | Every 12 h (09:17, 21:17) | `17 3,15 * * *` |
| EPG refresh | Every 6 h (03:17, 09:17, 15:17, 21:17) | `17 3,9,15,21 * * *` |
| Deployment | Immediately after a successful data commit in the same run, or on code pushes to `main` | — |

Each maintenance workflow validates everything, commits **only generated
data files** to `main` when they changed, then deploys in the same run
(a `GITHUB_TOKEN` commit cannot trigger a second workflow, so deployment
is an explicit step — see docs/AUTOMATION.md). Timestamps are rounded to
the hour in CI, so a rerun with unchanged upstream data produces no diff
and no commit.

## Legal & safety policy

Only publicly available, free-to-view streams are published. The build
rejects tokenized/signed URLs, embedded credentials, private IPTV panel
URLs (including encoded Xtream-style credentials), raw-IP hosts, DRM
indicators, HTTP-only streams, and known subscription-only/pay-TV
channels, and honours the iptv-org blocklist. Uncertain items go to
`data/review-queue.json` (URLs redacted) instead of being published.
Channel metadata/logos from iptv-org are Unlicense/CC0-style public data
(see [SOURCES.md](SOURCES.md)).

## Repository layout

```
index.html / player.html   static site (Cloudflare Pages output: _site/)
assets/                    CSS, JS (directory, player, guide, playlists), icons, manifest
sw.js                      offline app-shell service worker
channels.json              canonical catalog (schema v3, generated)
playlist.m3u               standard playlist (generated)
playlist-all.m3u           all-streams playlist (generated)
epg.xml                    filtered XMLTV (generated)
data/                      curated/manual inputs, policy, maintenance config, EPG JSON, reports data
reports/                   stream-status.json/.csv, health-report.json, build & EPG reports
scripts/                   pipeline: build_data, build_epg, check_streams, validate_site, stage_site
tests/                     pytest suite (policy, M3U, multi-stream, health, EPG, build)
.github/workflows/         data-sync, stream-health, epg-refresh, deploy
docs/AUTOMATION.md         schedules, permissions, Cloudflare setup, operations runbook
SOURCES.md                 upstream research, licenses and attribution
```

## Contributing

- **Code changes:** open a pull request. Automation never commits code.
- **Channel data:** routine updates are automatic. To propose a channel,
  check it passes the policy in `data/policy.json`, then add it to
  `data/curated_channels.json` (iptv-org channel id) or
  `data/manual_channels.json` (official/manual entry) via PR.

## License

Code and site assets: MIT (see `LICENSE`). Channel/stream metadata is
attributed per-source in `channels.json` (`sources`, `provenance`) and
documented in `SOURCES.md`; iptv-org data is Unlicense. Stream URLs
belong to their respective broadcasters/platforms.

---
Built by [Md Maruf Hossen](https://mdmarufhossen71.site) · Data:
[iptv-org/iptv](https://github.com/iptv-org/iptv) +
[iptv-org/api](https://github.com/iptv-org/api) (Unlicense)
