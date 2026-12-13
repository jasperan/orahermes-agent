"""The bundled Oracle AI Database memory provider (OraHermes' default memory.provider)."""

import json
import os
import uuid

import pytest

from plugins.memory.oracle import OracleMemoryProvider, semantic_recall, turn_messages


class FakeOracleDB:
    """Records the OracleSessionDB calls the provider makes."""

    def __init__(self, vectors=False, **credentials):
        self.credentials = credentials
        self.vector_search_enabled = vectors
        self.sessions = {}
        self.messages = []
        self.embedded = []
        self.ended = []
        self.closed = False

    def ensure_session(self, session_id, source="unknown", model=None, **kwargs):
        self.sessions.setdefault(session_id, {"source": source, **kwargs})
        return session_id

    def append_message(self, session_id, role, content=None, **kwargs):
        self.messages.append({"id": len(self.messages) + 1, "session_id": session_id, "role": role,
                              "content": content, **kwargs})
        return len(self.messages)

    def embed_message(self, message_id, content):
        self.embedded.append(message_id)
        return True

    def end_session(self, session_id, end_reason="normal"):
        self.ended.append((session_id, end_reason))

    def _matches(self, query, role_filter):
        return [m for m in self.messages
                if query.lower() in str(m["content"]).lower() and (not role_filter or m["role"] in role_filter)]

    def search_messages(self, query, role_filter=None, limit=20, offset=0, **_):
        return self._matches(query, role_filter)[:limit]

    def semantic_search(self, query, role_filter=None, limit=20):
        return [dict(m, similarity=0.9) for m in self.messages
                if not role_filter or m["role"] in role_filter][:limit]

    def hybrid_search(self, query, role_filter=None, limit=20):
        return self.semantic_search(query, role_filter, limit)

    def close(self):
        self.closed = True


@pytest.fixture
def oracle_env(monkeypatch):
    monkeypatch.setenv("ORACLE_DSN", "db.example:1521/FREEPDB1")
    monkeypatch.setenv("ORACLE_USER", "hermes")
    monkeypatch.setenv("ORACLE_PASSWORD", "not-a-real-password")


def _provider(vectors=False, **init_kwargs):
    made = []

    def factory(**credentials):
        db = FakeOracleDB(vectors=vectors, **credentials)
        made.append(db)
        return db

    provider = OracleMemoryProvider(db_factory=factory)
    provider.initialize("s1", platform="cli", **init_kwargs)
    provider._ready_db()
    return provider, made[0]


def _drain(provider):
    """Wait for every queued background write."""
    provider._executor.submit(lambda: None).result(timeout=10)


def test_default_memory_provider_is_oracle():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["memory"]["provider"] == "oracle"


def test_bundled_provider_is_discovered():
    from plugins.memory import load_memory_provider

    provider = load_memory_provider("oracle")
    assert isinstance(provider, OracleMemoryProvider)


def test_availability_needs_all_three_env_vars(monkeypatch, oracle_env):
    assert OracleMemoryProvider().is_available()
    monkeypatch.delenv("ORACLE_PASSWORD")
    assert not OracleMemoryProvider().is_available()
    assert "ORACLE_PASSWORD" in OracleMemoryProvider().unavailable_reason()


def test_initialize_binds_credentials_and_opens_the_session(oracle_env):
    provider, db = _provider(parent_session_id="p0")
    assert db.credentials == {"dsn": "db.example:1521/FREEPDB1", "user": "hermes",
                              "password": "not-a-real-password"}
    assert db.sessions["s1"]["parent_session_id"] == "p0"
    provider.shutdown()
    assert db.closed


def test_turn_messages_slices_from_the_last_user_message():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "new"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "content": "42", "tool_call_id": "c1"},
        {"role": "assistant", "content": "it is 42"},
    ]
    assert [m["content"] for m in turn_messages("new", "it is 42", messages)] == [
        "new", None, "42", "it is 42"]
    assert turn_messages("u", "a", None) == [{"role": "user", "content": "u"},
                                              {"role": "assistant", "content": "a"}]


def test_sync_turn_archives_the_turn_and_embeds_when_vectors_exist(oracle_env):
    provider, db = _provider(vectors=True)
    provider.sync_turn("hello", "hi there", session_id="s1",
                       messages=[{"role": "user", "content": "hello"},
                                 {"role": "assistant", "content": "hi there"}])
    _drain(provider)
    assert [(m["session_id"], m["role"], m["content"]) for m in db.messages] == [
        ("s1", "user", "hello"), ("s1", "assistant", "hi there")]
    assert db.embedded == [1, 2]
    provider.shutdown()


def test_non_primary_agents_do_not_write(oracle_env):
    provider, db = _provider(agent_context="subagent")
    provider.sync_turn("hello", "hi", session_id="s1")
    provider.on_memory_write("add", "memory", "likes tea")
    provider.on_session_end([])
    _drain(provider)
    assert "s1" not in db.sessions and db.ended == []
    # on_memory_write mirrors the shared built-in memory regardless of context
    assert [m["role"] for m in db.messages] == ["memory"]
    provider.shutdown()


def test_memory_writes_and_session_lifecycle(oracle_env):
    provider, db = _provider()
    provider.on_memory_write("add", "user", "prefers Oracle Database")
    provider.on_session_switch("s2", parent_session_id="s1")
    provider.on_session_end([])
    _drain(provider)
    memory = [m for m in db.messages if m["role"] == "memory"]
    assert memory[0]["session_id"] == "memory:default"
    assert memory[0]["tool_name"] == "add:user"
    assert db.sessions["s2"]["parent_session_id"] == "s1"
    assert db.ended == [("s2", "session_end")]
    provider.shutdown()


def test_prefetch_injects_semantic_recall_from_other_sessions(oracle_env):
    provider, db = _provider(vectors=True)
    db.messages = [
        {"id": 1, "session_id": "old", "role": "user", "content": "deploy the vector index"},
        {"id": 2, "session_id": "s1", "role": "user", "content": "current session text"},
    ]
    provider.queue_prefetch("vector index", session_id="s1")
    _drain(provider)
    block = provider.prefetch("vector index", session_id="s1")
    assert "deploy the vector index" in block and "current session text" not in block
    assert provider.prefetch("vector index", session_id="s1") == ""
    provider.shutdown()


def test_prefetch_is_silent_without_vectors(oracle_env):
    provider, db = _provider(vectors=False)
    db.messages = [{"id": 1, "session_id": "old", "role": "user", "content": "vector index"}]
    provider.queue_prefetch("vector index", session_id="s1")
    _drain(provider)
    assert provider.prefetch("vector index", session_id="s1") == ""
    provider.shutdown()


def test_semantic_recall_tool(oracle_env):
    provider, db = _provider(vectors=False)
    db.messages = [
        {"id": 1, "session_id": "old", "role": "user", "content": "the HNSW index rebuild"},
        {"id": 2, "session_id": "s1", "role": "user", "content": "HNSW again, current session"},
    ]
    assert [s["name"] for s in provider.get_tool_schemas()] == ["semantic_recall"]
    result = json.loads(provider.handle_tool_call("semantic_recall", {"query": "HNSW"}))
    assert result["success"] and result["mode"] == "keyword" and "note" in result
    assert [r["session_id"] for r in result["results"]] == ["old"]
    vector = json.loads(provider.handle_tool_call("semantic_recall", {"query": "HNSW", "mode": "vector"}))
    assert not vector["success"] and "oracle_setup_vector.sql" in vector["error"]
    provider.shutdown()


def test_semantic_recall_validates_input():
    db = FakeOracleDB(vectors=True)
    assert not json.loads(semantic_recall(db, query="  "))["success"]
    result = json.loads(semantic_recall(db, query="x", mode="bogus", limit="nope"))
    assert result["success"] and result["mode"] == "hybrid"


def _manager_with(provider, session_id):
    """A MemoryManager bound to the active (test) profile, as an agent build makes it."""
    from agent.memory_manager import MemoryManager
    from hermes_constants import get_hermes_home

    manager = MemoryManager()
    manager.add_provider(provider)
    manager.initialize_all(session_id, hermes_home=str(get_hermes_home()), platform="cli")
    return manager


def test_memory_manager_drives_the_provider(oracle_env):
    made = []

    def factory(**credentials):
        made.append(FakeOracleDB(**credentials))
        return made[-1]

    manager = _manager_with(OracleMemoryProvider(db_factory=factory), "s1")
    try:
        assert "semantic_recall" in manager.get_all_tool_names()
        manager.sync_all("what is HNSW?", "a graph index", session_id="s1",
                         messages=[{"role": "user", "content": "what is HNSW?"},
                                   {"role": "assistant", "content": "a graph index"}])
        assert manager.flush_pending(timeout=10)
        provider = manager.get_provider("oracle")
        _drain(provider)
        assert [m["content"] for m in made[0].messages] == ["what is HNSW?", "a graph index"]
    finally:
        manager.shutdown_all()


@pytest.mark.skipif(
    not (os.getenv("ORAHERMES_ALLOW_ORACLE_TEST_DB") == "1" and os.getenv("ORACLE_DSN")),
    reason="needs a throwaway Oracle schema (scripts/run_oracle_free_tests.sh)",
)
def test_round_trip_against_oracle():
    from plugins.memory.oracle.store import OracleSessionDB

    marker = f"orahermes-marker-{uuid.uuid4().hex[:8]}"
    session = f"t-{uuid.uuid4().hex[:8]}"
    manager = _manager_with(OracleMemoryProvider(), session)
    other = _manager_with(OracleMemoryProvider(), f"t-{uuid.uuid4().hex[:8]}")
    db = OracleSessionDB()
    try:
        manager.sync_all(f"remember {marker}", "noted", session_id=session,
                         messages=[{"role": "user", "content": f"remember {marker}"},
                                   {"role": "assistant", "content": "noted"}])
        manager.on_memory_write("add", "memory", f"fact {marker}")
        assert manager.flush_pending(timeout=30)
        _drain(manager.get_provider("oracle"))

        result = json.loads(other.handle_tool_call("semantic_recall", {"query": marker, "mode": "keyword"}))
        assert result["success"], result
        assert {r["role"] for r in result["results"]} >= {"user", "memory"}
        assert [m["role"] for m in db.get_messages(session)] == ["user", "assistant"]
    finally:
        db.close()
        manager.shutdown_all()
        other.shutdown_all()
