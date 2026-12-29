"""Destructive test operations must fail closed, including under python -O."""

import os
from pathlib import Path
import runpy
import subprocess
import sys
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

import conftest


POSTGRES = "postgresql://user:pass@127.0.0.1:15432/modelmesh_test"
REDIS = "redis://127.0.0.1:16379/1"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
@pytest.mark.parametrize("mode,actions", [("local", None), ("ci", "true")])
def test_accepts_explicit_loopback_test_targets(host, mode, actions):
    conftest.validate_test_targets(
        POSTGRES.replace("127.0.0.1", host),
        REDIS.replace("127.0.0.1", host),
        mode, actions,
    )


@pytest.mark.parametrize("database_url,redis_url,mode,actions", [
    (POSTGRES, REDIS, "", None),
    (POSTGRES, REDIS, "production", None),
    (POSTGRES, REDIS, "ci", None),
    (POSTGRES, REDIS, "ci", "false"),
    (POSTGRES.replace("127.0.0.1", "db.example.com"), REDIS, "local", None),
    (POSTGRES, REDIS.replace("127.0.0.1", "redis.example.com"), "local", None),
    (POSTGRES.replace("127.0.0.1", "localhost.evil"), REDIS, "local", None),
    (POSTGRES, REDIS.replace("127.0.0.1", "127.0.0.2"), "local", None),
    (POSTGRES.replace(":15432", ""), REDIS, "local", None),
    (POSTGRES, REDIS.replace(":16379", ""), "local", None),
    (POSTGRES.replace(":15432", ":5432"), REDIS, "local", None),
    (POSTGRES, REDIS.replace(":16379", ":6379"), "local", None),
    (POSTGRES.replace("modelmesh_test", "modelmesh"), REDIS, "local", None),
    (POSTGRES.replace("modelmesh_test", "other_modelmesh_test"), REDIS, "local", None),
    (POSTGRES.replace("modelmesh_test", "modelmesh_test/"), REDIS, "local", None),
    (POSTGRES, REDIS[:-1] + "0", "local", None),
    (POSTGRES, REDIS + "/", "local", None),
    (POSTGRES, REDIS[:-1] + "01", "local", None),
    (POSTGRES, REDIS + "?db=0", "local", None),
    (POSTGRES, REDIS + "?db=1", "local", None),
    (POSTGRES + "?host=remote", REDIS, "local", None),
    (POSTGRES + "#test", REDIS, "local", None),
    (POSTGRES, REDIS + "#test", "local", None),
    (POSTGRES.replace("postgresql:", "mysql:"), REDIS, "local", None),
    (POSTGRES, REDIS.replace("redis:", "http:"), "local", None),
    (POSTGRES.replace("15432", "invalid"), REDIS, "local", None),
], ids=lambda _: "target")
def test_rejects_unsafe_targets(database_url, redis_url, mode, actions):
    with pytest.raises(ValueError, match="test"):
        conftest.validate_test_targets(database_url, redis_url, mode, actions)


def test_parameterized_local_ports_are_explicit_and_separate():
    conftest.validate_test_targets(
        POSTGRES.replace("15432", "25432"), REDIS.replace("16379", "26379"),
        "local", None, "25432", "26379",
    )
    with pytest.raises(ValueError):
        conftest.validate_test_targets(POSTGRES, REDIS, "local", None, "5432", "6379")
    with pytest.raises(ValueError):
        conftest.validate_test_targets(
            POSTGRES.replace("15432", "25432"), REDIS, "ci", "true", "25432",
        )


def test_rejection_precedes_all_connectors(monkeypatch):
    import databases
    import redis
    import redis.asyncio

    connectors = [MagicMock(side_effect=AssertionError("connector reached")) for _ in range(4)]
    monkeypatch.setattr(databases, "Database", connectors[0])
    monkeypatch.setattr(redis.Redis, "from_url", connectors[1])
    monkeypatch.setattr(redis.asyncio, "from_url", connectors[2])
    monkeypatch.setattr(subprocess, "run", connectors[3])
    monkeypatch.setenv("TEST_DATABASE_URL", POSTGRES)
    monkeypatch.setenv("TEST_REDIS_URL", REDIS + "?db=0")
    monkeypatch.setenv("MODEL_MESH_TEST_MODE", "local")
    with pytest.raises(ValueError, match="test"):
        runpy.run_path(str(Path(conftest.__file__)))
    for connector in connectors:
        connector.assert_not_called()


def test_optimized_python_rejects_before_connectors():
    code = """
import databases, redis, redis.asyncio, runpy, subprocess, sys
def forbidden(*args, **kwargs):
    raise RuntimeError('connector reached')
databases.Database = forbidden
redis.Redis.from_url = forbidden
redis.asyncio.from_url = forbidden
subprocess.run = forbidden
try:
    runpy.run_path('tests/conftest.py')
except ValueError:
    sys.exit(0)
sys.exit('unsafe target accepted')
"""
    environment = dict(os.environ, TEST_DATABASE_URL=POSTGRES,
                       TEST_REDIS_URL=REDIS + "?db=0", MODEL_MESH_TEST_MODE="local")
    result = subprocess.run([sys.executable, "-O", "-c", code], env=environment,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio(scope="session")
async def test_cleanup_and_disconnect_after_early_exception(monkeypatch):
    before = {"users": {}, "api_keys": {}, "requests": {}, "models": {
        "ocr": {"name": "doc-ocr", "version": "v1"},
        "asr": {"name": "asr", "version": "v1"},
    }}
    after = dict(before, users={"new": {"email": "test_deadbeef@example.com"}})
    monkeypatch.setattr(conftest, "_snapshot", AsyncMock(side_effect=[before, after, before]))
    connection = MagicMock(connect=AsyncMock(), disconnect=AsyncMock(), execute=AsyncMock())

    @asynccontextmanager
    async def transaction():
        yield

    connection.transaction = transaction
    with pytest.raises(RuntimeError, match="injected"):
        async with conftest.isolated_database(connection):
            raise RuntimeError("injected")
    connection.execute.assert_awaited_once_with("DELETE FROM users WHERE id=:id", {"id": "new"})
    connection.disconnect.assert_awaited_once()


@pytest.mark.asyncio(scope="session")
async def test_existing_data_is_refused_and_preserved(monkeypatch):
    before = {"users": {"existing": {}}, "api_keys": {}, "models": {}, "requests": {}}
    monkeypatch.setattr(conftest, "_snapshot", AsyncMock(return_value=before))
    connection = MagicMock(connect=AsyncMock(), disconnect=AsyncMock(), execute=AsyncMock())
    with pytest.raises(RuntimeError, match="non-test|existing"):
        async with conftest.isolated_database(connection):
            pytest.fail("existing data accepted")
    connection.execute.assert_not_called()
    connection.disconnect.assert_awaited_once()


@pytest.mark.parametrize("state", ["unexpected-user", "changed-seed"])
@pytest.mark.asyncio(scope="session")
async def test_cleanup_refuses_unexpected_data_without_deleting(monkeypatch, state):
    before = {"users": {}, "api_keys": {}, "models": {"seed": {"status": "active"}}, "requests": {}}
    after = dict(before)
    if state == "unexpected-user":
        after["users"] = {"new": {"email": "someone@example.com"}}
    else:
        after["models"] = {"seed": {"status": "disabled"}}
    monkeypatch.setattr(conftest, "_snapshot", AsyncMock(return_value=after))
    connection = MagicMock(execute=AsyncMock())
    with pytest.raises(RuntimeError, match="non-test|seed"):
        await conftest._remove_run_data(connection, before)
    connection.execute.assert_not_called()
