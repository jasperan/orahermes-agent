# orahermes-agent

Fork of NousResearch/hermes-agent (Python 3.11+) with Oracle-only persistence.
Persistence is `oracle_state.py` behind the `hermes_state.py` facade; upstream features built on local storage (SQLite sessions, kanban, memory providers) are disabled, not ported.
`AGENTS.md` holds the upstream conventions and is not auto-loaded next to this file: read it before editing upstream-derived code.
Tests: `scripts/run_tests.sh tests/<path> -q`. Lint: `.venv/bin/ruff check .`, `.venv/bin/python scripts/check-windows-footguns.py --all`.
Files listed in `_ORACLE_INCOMPATIBLE_TESTS` (`tests/conftest.py`) are never collected unless `--orahermes-include-legacy-local-db` is passed. Oracle-backed tests only reach a database with `ORAHERMES_ALLOW_ORACLE_TEST_DB=1`: use `scripts/run_oracle_free_tests.sh` (throwaway schema), never a database holding real data.
Commits: conventional, no AI attribution.
