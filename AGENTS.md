# AGENTS.md

Plant sequencing metadata curation: `genesis sheets` builds run-ready sample sheets for
[genesis-preprocessing](https://github.com/kundajelab/genesis-preprocessing); the web app and
`genesis curation` curate study metadata with an LLM and human review. No pipeline processing
happens here.

- Setup: `uv sync --frozen --extra web` (Python 3.14; Node 24 for the frontend). Run tools
  with `uv run genesis ...`.
- Checks: `scripts/check.sh` (ruff, ty, tests; 10-25 minutes). Run it before committing.
- Docs: `docs/usage/` (`sample-sheets.md` for sheets, `cli.md`, `deployment.md`).
- Gold sheets are on the Hugging Face bucket listed in `evals/gold.yaml`; fetch them with
  `genesis sheets gold-fetch`. Gold changes need review.
- ENA throttles many parallel downloads; GSA (download.cncb.ac.cn) is often unreachable.
- Model calls cost money: ask before running anything that calls a provider.
- Keep credentials, private data and machine paths out of Git. Personal agent settings go in
  untracked `CLAUDE.local.md` and `.claude/settings.local.json`.
