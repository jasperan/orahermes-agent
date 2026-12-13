<p align="center">
  <img src="assets/banner.png" alt="orahermes-agent" width="100%">
</p>

# orahermes-agent

**The Hermes agent with Oracle AI Database as its long-term memory**

<p align="center">
  <a href="https://www.oracle.com/database/free/"><img src="https://img.shields.io/badge/Oracle-AI_Database_26ai-F80000.svg?style=for-the-badge&logo=oracle&logoColor=white" alt="Oracle AI Database"></a>&nbsp;
  <a href="https://docs.oracle.com/en/database/oracle/oracle-database/23/vecse/"><img src="https://img.shields.io/badge/Oracle-AI_Vector_Search-F80000.svg?style=for-the-badge&logo=oracle&logoColor=white" alt="Oracle AI Vector Search"></a>&nbsp;
  <a href="https://docs.oracle.com/en/database/oracle/oracle-database/23/ccref/"><img src="https://img.shields.io/badge/Oracle-Text-F80000.svg?style=for-the-badge&logo=oracle&logoColor=white" alt="Oracle Text"></a>&nbsp;
  <a href="https://docs.oracle.com/en-us/iaas/Content/generative-ai/home.htm"><img src="https://img.shields.io/badge/OCI-GenAI-F80000.svg?style=for-the-badge&logo=oracle&logoColor=white" alt="OCI GenAI"></a>&nbsp;
  <a href="https://ollama.com/"><img src="https://img.shields.io/badge/Backend-Ollama-00DC82.svg?style=for-the-badge&logo=ollama&logoColor=white" alt="Ollama"></a>&nbsp;
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.14-3776AB.svg?style=for-the-badge&logo=python&logoColor=white" alt="Python"></a>&nbsp;
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge" alt="License: MIT"></a>
</p>

A fork of [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) that makes
**Oracle AI Database** the agent's memory:

- **Every conversation is archived in Oracle.** The bundled `oracle` memory provider, on by
  default, writes each completed turn (user message, tool calls, tool results, answer) and each
  built-in memory write to Oracle `sessions` / `messages` tables.
- **Recall by meaning, in the database.** Messages are embedded with an in-database ONNX model
  (`VECTOR_EMBEDDING`, no Python-side inference) and searched with an HNSW vector index. The
  `semantic_recall` tool searches the archive by meaning, by keyword, or both, and relevant
  excerpts from past sessions are injected before each turn.
- **One store for every surface.** CLI, TUI, desktop, gateway platforms and cron all land in the
  same Oracle schema, so a conversation on Telegram is recallable from the terminal and from any
  machine pointed at that database.
- **OCI Generative AI** through its OpenAI-compatible endpoint (`oci_client.py`), beside every
  provider upstream supports, Ollama included.

This branch tracks upstream `main` as of 2026-12-13. See [What's different from upstream](#whats-different-from-upstream)
for the exact Oracle surface and what is still on upstream's local storage.

---

## Quick start

### 1. Install

```bash
git clone https://github.com/jasperan/orahermes-agent.git
cd orahermes-agent
uv sync                     # core deps, python-oracledb included
uv sync --extra oracle      # optional: OCI GenAI client (oci-openai)
```

Upstream's installers (`setup-hermes.sh`, `setup-hermes.ps1`) work unchanged.

### 2. Start Oracle AI Database Free and create the schema

```bash
docker run -d --name oracle-26ai -p 127.0.0.1:1521:1521 \
  -e ORACLE_PWD=YourPassword123 \
  container-registry.oracle.com/database/free:latest-lite

# once healthy: create the hermes user
sqlplus sys/YourPassword123@localhost:1521/FREEPDB1 as sysdba <<'SQL'
CREATE USER hermes IDENTIFIED BY HermesPass123;
GRANT CONNECT, RESOURCE, CTXAPP, DB_DEVELOPER_ROLE, UNLIMITED TABLESPACE TO hermes;
SQL

# base schema: sessions + messages + Oracle Text index (also created on first connect)
sqlplus hermes/HermesPass123@localhost:1521/FREEPDB1 @oracle_setup.sql
# semantic recall: embedding column + HNSW index (needs the ALL_MINILM_L6_V2 ONNX model loaded)
sqlplus hermes/HermesPass123@localhost:1521/FREEPDB1 @oracle_setup_vector.sql
```

`oracle_setup_vector.sql` explains how to load the ONNX embedding model with
`DBMS_VECTOR.LOAD_ONNX_MODEL`. Without it everything works except vector and hybrid recall,
which fall back to keyword search.

### 3. Point the agent at it

```bash
# ~/.hermes/.env
ORACLE_DSN=localhost:1521/FREEPDB1
ORACLE_USER=hermes
ORACLE_PASSWORD=HermesPass123
```

`memory.provider` already defaults to `oracle`. `hermes memory setup` lists it and its three
fields; `hermes memory status` shows whether it is active.

### 4. Run

```bash
uv run hermes              # interactive CLI
uv run hermes --tui        # Ink TUI
uv run hermes doctor       # diagnostics
```

---

## Oracle AI Database memory

The provider lives in [`plugins/memory/oracle/`](plugins/memory/oracle/__init__.py) and stores
through [`store.py`](plugins/memory/oracle/store.py) (`OracleSessionDB`, a pooled python-oracledb client).

| Hook | What lands in Oracle |
|---|---|
| `sync_turn` | the turn that just completed, from the user message to the final answer, tool calls and results included; embedded when vector search is set up |
| `on_memory_write` | every built-in `memory` tool write (add / replace / remove), in a `memory:<profile>` session |
| `on_session_switch`, `on_session_end` | session rows with their parent (compression, `/branch`, `/resume`) and end time |
| `queue_prefetch` / `prefetch` | after each turn, a background vector search for the next turn; up to three excerpts from other sessions are injected |

All writes run on one background thread per agent, in order, so the agent loop never waits on
the database. Subagents, cron runs and flush forks do not archive turns (the primary agent owns
them). Schema is unchanged from earlier OraHermes releases, so an existing archive stays
searchable.

### `semantic_recall`

```
User: "Remember when we debugged the deployment issue?"
Agent: semantic_recall(query="debugging deployment problems")
       -> sessions about "rollout failures", "CI pipeline errors", "nginx config"
```

- `hybrid` (default): Oracle Text keyword hits and vector similarity, weighted 40/60.
- `vector`: pure semantic similarity over the HNSW index (`VECTOR_DISTANCE ... COSINE`).
- `keyword`: substring match over the archive; always available.

Results from the current session are dropped; `role_filter` limits the roles searched.

### Live dashboard

A D3.js dashboard over the same tables: sessions, messages, role mix, tool usage, token
estimates, a live message feed. Loopback-only unless a dashboard key is set.

```bash
ORACLE_DSN=localhost:1521/FREEPDB1 ORACLE_USER=hermes ORACLE_PASSWORD=<password> \
  uv run python dashboard_server.py --port 8501
```

<p align="center"><img src="assets/dashboard-viewport.png" alt="Dashboard" width="100%"></p>

### OCI Generative AI

`oci_client.create_oci_client()` / `create_oci_async_client()` return OpenAI-compatible clients
for the OCI GenAI inference endpoint, signed with an OCI config profile (`OCI_PROFILE`,
`OCI_COMPARTMENT_ID`). Install with `uv sync --extra oracle`.

### Go terminal UI (`gotui`)

A Bubble Tea v2 front-end that is a peer client of the same Python `tui_gateway` as `hermes --tui`
(newline-delimited JSON-RPC over stdio). See [`gotui/README.md`](gotui/README.md).

```bash
cd gotui && go build ./cmd/orahermes-tui && ./orahermes-tui
```

---

## What's different from upstream

| Area | Upstream | orahermes-agent |
|---|---|---|
| Long-term memory | built-in `MEMORY.md`/`USER.md`; external providers from the plugin catalog | built-in memory **plus** the bundled `oracle` provider, default `memory.provider` |
| Conversation recall | `session_search` over the local store | `session_search` plus `semantic_recall` over Oracle (vector, keyword, hybrid) |
| Embeddings | none | in-database ONNX model `ALL_MINILM_L6_V2` (384d), HNSW index, 95% target accuracy |
| Dependencies | — | `oracledb` (core), `oci-openai` (`oracle` extra) |
| Extras | — | `dashboard_server.py`, `gotui/`, `scripts/run_oracle_free_tests.sh` |

**Still on upstream's local storage.** Upstream moved session storage behind a pluggable
storage interface (`persistence/`, provider `sqlite`), and Kanban, cron bookkeeping, gateway
coordination and browser profiles keep their own SQLite files. The working session store
(transcripts the agent resumes from) is therefore upstream's SQLite backend; Oracle holds the
durable, searchable archive and memory. An Oracle provider for the storage interface is the next
step. [`tests/oracle_local_db_ratchet.txt`](tests/oracle_local_db_ratchet.txt) lists every module
still importing a local-database driver: `tests/test_architecture.py` fails if a new one appears,
and fails if a listed module is ported but left on the list.

---

## Testing

```bash
# hermetic suite, as CI runs it
scripts/run_tests.sh

# a few files directly
uv run --no-sync python -m pytest tests/plugins/memory/test_oracle_provider.py tests/test_architecture.py -q

# Oracle-backed tests against a throwaway schema in a local Oracle Free container
ORAHERMES_ORACLE_CONTAINER=oracle-26ai scripts/run_oracle_free_tests.sh \
  tests/plugins/memory/test_oracle_store.py tests/plugins/memory/test_oracle_provider.py -q
```

Oracle-backed tests reach a database only when `ORAHERMES_ALLOW_ORACLE_TEST_DB=1`, which
`run_oracle_free_tests.sh` sets after creating a disposable schema (dropped on exit). Never point
them at a database holding real data.

---

## License

MIT, same as upstream. See [LICENSE](LICENSE).

## Credit

Based on [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) by [Nous Research](https://nousresearch.com).

<div align="center">

[![GitHub](https://img.shields.io/badge/GitHub-jasperan-181717?style=for-the-badge&logo=github&logoColor=white)](https://github.com/jasperan)&nbsp;
[![LinkedIn](https://img.shields.io/badge/LinkedIn-jasperan-0077B5?style=for-the-badge&logo=linkedin&logoColor=white)](https://www.linkedin.com/in/jasperan/)&nbsp;
[![Oracle](https://img.shields.io/badge/Oracle_Database-Free-F80000?style=for-the-badge&logo=oracle&logoColor=white)](https://www.oracle.com/database/free/)

</div>
