import os
import uuid
import pytest

# Only reach a throwaway schema (scripts/run_oracle_free_tests.sh), never a database with real data.
pytestmark = pytest.mark.skipif(
    not (os.getenv("ORAHERMES_ALLOW_ORACLE_TEST_DB") == "1" and os.getenv("ORACLE_DSN")),
    reason="needs a throwaway Oracle schema (scripts/run_oracle_free_tests.sh)",
)


def test_create_session():
    from plugins.memory.oracle.store import OracleSessionDB

    db = OracleSessionDB()
    sid = str(uuid.uuid4())
    result = db.create_session(session_id=sid, source="cli", model="xai.grok-3-mini")
    assert result == sid
    session = db.get_session(sid)
    assert session is not None
    assert session["source"] == "cli"


def test_add_and_get_messages():
    from plugins.memory.oracle.store import OracleSessionDB

    db = OracleSessionDB()
    sid = str(uuid.uuid4())
    db.create_session(session_id=sid, source="cli", model="test-model")
    db.append_message(sid, role="user", content="Hello")
    db.append_message(sid, role="assistant", content="Hi there")
    msgs = db.get_messages(sid)
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[1]["content"] == "Hi there"


def test_search_messages():
    from plugins.memory.oracle.store import OracleSessionDB

    db = OracleSessionDB()
    sid = str(uuid.uuid4())
    db.create_session(session_id=sid, source="cli", model="test-model")
    db.append_message(sid, role="user", content="unique_search_term_xyz")
    results = db.search_messages("unique_search_term_xyz")
    assert len(results) > 0


def test_update_system_prompt():
    from plugins.memory.oracle.store import OracleSessionDB

    db = OracleSessionDB()
    sid = str(uuid.uuid4())
    db.create_session(session_id=sid, source="cli", model="test-model")
    db.update_system_prompt(sid, "You are a helpful assistant.")
    # Verify via get_session — system_prompt not in the default get_session return,
    # but the method should not error
