"""Oracle AI Database memory provider, OraHermes' default ``memory.provider``.

Every completed turn of a primary agent is archived in Oracle (the ``sessions`` and ``messages``
tables of ``oracle_setup.sql``, written through ``store.OracleSessionDB``), as is every
built-in memory write. The archive is recalled three ways: by meaning with Oracle AI Vector Search
(``oracle_setup_vector.sql`` plus an in-database ONNX embedding model), by keyword with Oracle
Text, or both (hybrid). Recall is offered to the model as the ``semantic_recall`` tool and, when
vectors are available, injected before each turn from a background prefetch.

Writes run on one background thread per provider instance, in order, so the agent loop never
waits on the database. The instance binds its credentials in ``initialize()`` and keeps them, as
the multiplexing contract in ``agent.memory_provider`` requires.
"""

from __future__ import annotations

import json
import logging
import os
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Optional

from agent.memory_provider import MemoryProvider

logger = logging.getLogger(__name__)

_ENV_VARS = ("ORACLE_DSN", "ORACLE_USER", "ORACLE_PASSWORD")
_ARCHIVED_ROLES = ("user", "assistant", "tool")
_MEMORY_ROLE = "memory"
_DB_READY_TIMEOUT_S = 30.0
_PREFETCH_LIMIT = 3
_PREFETCH_CHARS = 400

SEMANTIC_RECALL_SCHEMA = {
    "name": "semantic_recall",
    "description": (
        "Search past conversations archived in Oracle AI Database by MEANING. Unlike "
        "session_search (keyword-based), this finds conceptually related content even with "
        "completely different wording.\n\n"
        "MODES:\n"
        "- hybrid (default): Oracle Text keywords + vector similarity, weighted 40/60.\n"
        "- vector: pure semantic similarity (Oracle AI Vector Search).\n"
        "- keyword: substring match over the archive.\n\n"
        "Use it when you need to recall a past conversation but not its exact words, or to find "
        "every conversation about a topic. Without the vector migration, hybrid falls back to keyword."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Natural-language description of what to recall; a full sentence is fine.",
            },
            "mode": {
                "type": "string",
                "enum": ["hybrid", "vector", "keyword"],
                "description": "hybrid (default), vector (pure semantic) or keyword (exact terms).",
                "default": "hybrid",
            },
            "limit": {
                "type": "integer",
                "description": "Max results to return (default 10, max 50).",
                "default": 10,
            },
            "role_filter": {
                "type": "string",
                "description": "Comma-separated roles to search, e.g. 'user,assistant' to skip tool output.",
            },
        },
        "required": ["query"],
    },
}


def _text(content: Any) -> str:
    """Plain text of an OpenAI-style message content (string or list of parts)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"):
                parts.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(p for p in parts if p)
    return str(content)


def turn_messages(user_content: str, assistant_content: str, messages: Optional[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """The messages of the turn that just completed: from the last user message to the end.

    Per-turn slicing keeps the archive free of duplicates across resume and compression, which
    rewrite earlier history but never the turn that just ran. Without a message list (or without
    a user message in it), the turn is the user/assistant pair the manager passed.
    """
    if messages:
        for index in range(len(messages) - 1, -1, -1):
            if messages[index].get("role") == "user":
                return [m for m in messages[index:] if m.get("role") in _ARCHIVED_ROLES]
    pair = []
    if user_content:
        pair.append({"role": "user", "content": user_content})
    if assistant_content:
        pair.append({"role": "assistant", "content": assistant_content})
    return pair


class OracleMemoryProvider(MemoryProvider):
    """Archive and recall conversations in Oracle AI Database."""

    name = "oracle"

    def __init__(self, db_factory: Optional[Callable[..., Any]] = None) -> None:
        self._db_factory = db_factory
        self._db: Any = None
        self._db_future: Optional[Future] = None
        self._executor: Optional[ThreadPoolExecutor] = None
        self._session_id = ""
        self._source = "cli"
        self._user_id: Optional[str] = None
        self._memory_session = "memory:default"
        self._writes_enabled = True
        self._prefetched: dict[str, str] = {}

    # -- lifecycle -------------------------------------------------------------

    def is_available(self) -> bool:
        if not all(os.getenv(name) for name in _ENV_VARS):
            return False
        try:
            import oracledb
        except ImportError:
            return False
        return True

    def unavailable_reason(self) -> str:
        return (
            "Oracle memory needs ORACLE_DSN, ORACLE_USER and ORACLE_PASSWORD (and the schema from "
            "oracle_setup.sql); see the OraHermes README."
        )

    def initialize(self, session_id: str, **kwargs) -> None:
        from hermes_constants import profile_name_for_home

        self._session_id = session_id or ""
        self._source = str(kwargs.get("platform") or "cli")
        self._user_id = kwargs.get("user_id")
        # Subagents, cron runs and flush forks would archive turns the primary agent already owns.
        self._writes_enabled = kwargs.get("agent_context", "primary") == "primary"
        hermes_home = kwargs.get("hermes_home")
        profile = "default"
        if hermes_home:
            try:
                profile = profile_name_for_home(hermes_home) or "default"
            except Exception:
                profile = "default"
        self._memory_session = f"memory:{profile}"

        credentials = {name.split("_", 1)[1].lower(): os.getenv(name) for name in _ENV_VARS}
        parent = kwargs.get("parent_session_id") or None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="oracle-memory")
        self._db_future = self._executor.submit(self._open, credentials, parent)

    def _open(self, credentials: dict[str, Optional[str]], parent_session_id: Optional[str]) -> Any:
        factory = self._db_factory
        if factory is None:
            from .store import OracleSessionDB

            factory = OracleSessionDB
        db = factory(**credentials)
        self._db = db
        if self._writes_enabled and self._session_id:
            db.ensure_session(self._session_id, source=self._source, user_id=self._user_id,
                              parent_session_id=parent_session_id)
        return db

    def _ready_db(self) -> Any:
        """The open database, waiting for the background open; raises what the open raised."""
        if self._db is not None:
            return self._db
        if self._db_future is None:
            raise RuntimeError("Oracle memory provider is not initialized")
        return self._db_future.result(timeout=_DB_READY_TIMEOUT_S)

    def _submit(self, fn: Callable[..., Any], *args: Any) -> None:
        if self._executor is None:
            return

        def run() -> None:
            try:
                fn(self._ready_db(), *args)
            except Exception as exc:
                logger.warning("Oracle memory: %s failed: %s", getattr(fn, "__name__", "write"), exc)

        self._executor.submit(run)

    def shutdown(self) -> None:
        executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=True)
        db, self._db = self._db, None
        if db is not None:
            try:
                db.close()
            except Exception as exc:
                logger.debug("Oracle memory: close failed: %s", exc)

    # -- archive -----------------------------------------------------------------

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "",
                  messages: Optional[list[dict[str, Any]]] = None, **_: Any) -> None:
        if not self._writes_enabled:
            return
        target = session_id or self._session_id
        turn = turn_messages(user_content, assistant_content, messages)
        if target and turn:
            self._submit(self._archive_turn, target, turn)

    def _archive_turn(self, db: Any, session_id: str, turn: list[dict[str, Any]]) -> None:
        db.ensure_session(session_id, source=self._source, user_id=self._user_id)
        embed = bool(getattr(db, "vector_search_enabled", False))
        for message in turn:
            content = message.get("content")
            msg_id = db.append_message(
                session_id,
                role=message.get("role"),
                content=content,
                tool_name=message.get("name") or message.get("tool_name"),
                tool_calls=message.get("tool_calls"),
                tool_call_id=message.get("tool_call_id"),
                finish_reason=message.get("finish_reason"),
                reasoning=message.get("reasoning"),
            )
            text = _text(content)
            if embed and text.strip():
                db.embed_message(msg_id, text)

    def on_session_switch(self, new_session_id: str, *, parent_session_id: str = "", reset: bool = False,
                          rewound: bool = False, **kwargs) -> None:
        self._session_id = new_session_id or ""
        if self._writes_enabled and self._session_id:
            self._submit(self._ensure, self._session_id, parent_session_id or None)

    def _ensure(self, db: Any, session_id: str, parent_session_id: Optional[str]) -> None:
        db.ensure_session(session_id, source=self._source, user_id=self._user_id,
                          parent_session_id=parent_session_id)

    def on_session_end(self, messages: list[dict[str, Any]]) -> None:
        if self._writes_enabled and self._session_id:
            self._submit(self._end, self._session_id)

    @staticmethod
    def _end(db: Any, session_id: str) -> None:
        db.end_session(session_id, "session_end")

    def on_memory_write(self, action: str, target: str, content: str,
                        metadata: Optional[dict[str, Any]] = None) -> None:
        """Mirror a built-in memory write so curated memory lives in Oracle beside the archive."""
        if not content:
            return
        self._submit(self._archive_memory, action, target, content)

    def _archive_memory(self, db: Any, action: str, target: str, content: str) -> None:
        db.ensure_session(self._memory_session, source="memory", user_id=self._user_id)
        msg_id = db.append_message(self._memory_session, role=_MEMORY_ROLE, content=content,
                                   tool_name=f"{action}:{target}")
        if getattr(db, "vector_search_enabled", False):
            db.embed_message(msg_id, content)

    # -- recall ------------------------------------------------------------------

    def system_prompt_block(self) -> str:
        return (
            "Past conversations are archived in Oracle AI Database. Use the semantic_recall tool to "
            "search them by meaning when the user refers to earlier work."
        )

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        if not query or not query.strip() or self._executor is None:
            return
        current = session_id or self._session_id
        self._submit(self._prefetch, query, current)

    def _prefetch(self, db: Any, query: str, current_session_id: str) -> None:
        # Keyword search matches the whole query as one substring, which a conversational prompt
        # almost never is, so only semantic recall is worth injecting unprompted.
        if not getattr(db, "vector_search_enabled", False):
            return
        rows = db.semantic_search(query=query, role_filter=["user", "assistant", _MEMORY_ROLE],
                                  limit=_PREFETCH_LIMIT * 2)
        rows = [r for r in rows if r.get("session_id") != current_session_id][:_PREFETCH_LIMIT]
        if not rows:
            return
        lines = ["Related past conversation excerpts (Oracle AI Vector Search):"]
        for row in rows:
            excerpt = _text(row.get("content")).strip().replace("\n", " ")[:_PREFETCH_CHARS]
            lines.append(f"- [{row.get('role')}, session {row.get('session_id')}] {excerpt}")
        self._prefetched[current_session_id] = "\n".join(lines)

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        return self._prefetched.pop(session_id or self._session_id, "")

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [SEMANTIC_RECALL_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs) -> str:
        if tool_name != "semantic_recall":
            return json.dumps({"success": False, "error": f"Unknown tool {tool_name}"})
        try:
            db = self._ready_db()
        except Exception as exc:
            return json.dumps({"success": False, "error": f"Oracle memory unavailable: {exc}"})
        return semantic_recall(
            db,
            query=str(args.get("query") or ""),
            mode=str(args.get("mode") or "hybrid"),
            limit=args.get("limit", 10),
            role_filter=args.get("role_filter"),
            current_session_id=self._session_id,
        )

    def get_config_schema(self) -> list[dict[str, Any]]:
        return [
            {"key": "dsn", "description": "Oracle DSN, e.g. localhost:1521/FREEPDB1", "required": True,
             "env_var": "ORACLE_DSN"},
            {"key": "user", "description": "Oracle schema user", "required": True, "env_var": "ORACLE_USER"},
            {"key": "password", "description": "Oracle schema password", "required": True, "secret": True,
             "env_var": "ORACLE_PASSWORD"},
        ]


def semantic_recall(db: Any, *, query: str, mode: str = "hybrid", limit: Any = 10,
                    role_filter: Optional[str] = None, current_session_id: str = "") -> str:
    """Search the Oracle archive; returns the tool's JSON result."""
    query = query.strip()
    if not query:
        return json.dumps({"success": False, "error": "Query is required for semantic recall."})
    try:
        limit = min(max(int(limit), 1), 50)
    except (TypeError, ValueError):
        limit = 10
    mode = mode.lower() if mode.lower() in ("hybrid", "vector", "keyword") else "hybrid"
    roles = [r.strip() for r in role_filter.split(",") if r.strip()] if role_filter else None

    vectors = bool(getattr(db, "vector_search_enabled", False))
    note = None
    if mode == "vector" and not vectors:
        return json.dumps({
            "success": False,
            "error": "Oracle AI Vector Search is not set up: apply oracle_setup_vector.sql and load the "
                     "ALL_MINILM_L6_V2 embedding model, or use mode='keyword'.",
        })
    if mode == "hybrid" and not vectors:
        mode, note = "keyword", "vector search not set up; fell back to keyword"

    try:
        # Ask for one extra page so dropping the current session still fills the limit.
        if mode == "vector":
            results = db.semantic_search(query=query, role_filter=roles, limit=limit * 2)
        elif mode == "keyword":
            results = db.search_messages(query=query, role_filter=roles, limit=limit * 2, offset=0)
        else:
            results = db.hybrid_search(query=query, role_filter=roles, limit=limit * 2)
    except Exception as exc:
        logger.error("Oracle semantic recall failed: %s", exc, exc_info=True)
        return json.dumps({"success": False, "error": f"Semantic recall failed: {exc}"})

    results = [r for r in results or [] if r.get("session_id") != current_session_id][:limit]
    payload: dict[str, Any] = {
        "success": True,
        "query": query,
        "mode": mode,
        "results": results,
        "count": len(results),
        "sessions_matched": len({r.get("session_id") for r in results}),
    }
    if note:
        payload["note"] = note
    return json.dumps(payload, ensure_ascii=False, default=str)


def register(ctx) -> None:
    ctx.register_memory_provider(OracleMemoryProvider())
