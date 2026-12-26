# Gnoix-sync

Daily GitHub Actions job: keeps fork `Gnoix` in sync with upstream `oilycn/Gnoix` (branch + tags).
Stops automatically (disables its own workflow) when the upstream repo is archived or deleted.

- workflow: `.github/workflows/sync.yml` (cron 00:30 UTC = 08:30 CST daily)
- script: `sync.py`
- state: `state.json`, `sync.log`, `STOPPED`
