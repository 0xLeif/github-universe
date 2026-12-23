# github-universe

A self-updating public dashboard of my GitHub activity: commit clock, 3D repo
galaxy, language breakdown, starred-repo tracker, org activity, contribution
heatmap, and a full public-repo table.

**Live page:** GitHub Pages (link in the repo About section).

## Privacy

This repo is generated from **public GitHub data only**:

- Private repositories never enter the dataset (filtered at ingest).
- Commit **messages** are never stored — only timestamps and counts.
- Work/employer organizations are omitted.
- No emails, no local paths, no personal information beyond the public profile.

`scripts/generate.py` enforces all of the above; review it before changing it.

## How it works

- `scripts/generate.py` — fetches public data from the GitHub API (REST + GraphQL),
  merges with the previous snapshot when a call fails (so a rate-limited run
  never produces a broken page), and renders `docs/index.html` from
  `scripts/template.html`.
- `data/public.json` — the committed data snapshot.
- `.github/workflows/refresh.yml` — regenerates and redeploys weekly (Mondays)
  and on manual dispatch.

## Run locally

```sh
python3 scripts/generate.py   # uses `gh auth token` if logged in
open docs/index.html
```

Charts: Chart.js + Plotly (CDN) + a hand-rolled canvas commit clock. No build step.