# orahermes-agent

Fork of NousResearch/hermes-agent (Python 3.14, uv) where Oracle AI Database is the agent's memory.
The Oracle layer: `plugins/memory/oracle/` (default `memory.provider`; archives turns and memory writes, `semantic_recall` tool) over `plugins/memory/oracle/store.py` (`OracleSessionDB`), schema in `oracle_setup.sql` and `oracle_setup_vector.sql`, plus `oci_client.py`, `dashboard_server.py` and `gotui/`.
Upstream's storage interface (`persistence/`, provider `sqlite`) still holds the working session store; no new local database may appear: `tests/oracle_local_db_ratchet.txt` lists the modules still on one, and `tests/test_architecture.py` enforces it (port a module, delete its line).
`AGENTS.md` holds the upstream conventions and is not auto-loaded next to this file: read it before editing upstream-derived code.
Tests: `scripts/run_tests.sh tests/<path> -q`. Lint: `.venv/bin/ruff check .`.
Oracle-backed tests only reach a database with `ORAHERMES_ALLOW_ORACLE_TEST_DB=1`: use `scripts/run_oracle_free_tests.sh` (throwaway schema), never a database holding real data.
Commits: conventional, no AI attribution.
