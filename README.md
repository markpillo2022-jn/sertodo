# Sertodo BFCM report

Live page: https://markpillo2022-jn.github.io/sertodo/

- `config.json`: everything specific to this ad account (account id, phases, campaign ids, notes).
- `scripts/fetch_meta.py`: pulls fresh numbers from Meta and writes `data.json`.
- `.github/workflows/refresh.yml`: runs the pull every 6 hours, or on demand from the Actions tab.

Needs the repo secret `META_ACCESS_TOKEN` (a Meta token that can read ad account 228883631797537).
