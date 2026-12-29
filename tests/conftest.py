"""
Test fixtures.

Tests run only against the explicitly opted-in disposable local/CI services.
Run bash scripts/test_stack.sh prepare, then source its env mode in a subshell.
"""

from contextlib import asynccontextmanager
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
import redis

def validate_test_targets(database_url, redis_url, mode, github_actions=None,
                          postgres_port="15432", redis_port="16379"):
    """Pure guard: no clients, DNS lookups, assertions or secret-bearing errors."""
    if mode not in {"local", "ci"} or (mode == "ci" and github_actions != "true"):
        raise ValueError("explicit local or GitHub Actions test opt-in required")
    ports = ("15432", "16379") if mode == "ci" else (postgres_port, redis_port)
    try:
        expected_ports = tuple(int(port) for port in ports)
        if any(port < 1024 or port > 65535 or port in {5432, 6379}
               for port in expected_ports) or len(set(expected_ports)) != 2:
            raise ValueError
        for value, scheme, path, port in zip(
            (database_url, redis_url), ("postgresql", "redis"),
            ("/modelmesh_test", "/1"), expected_ports,
        ):
            target = urlsplit(value)
            if (target.scheme != scheme or target.hostname not in {"localhost", "127.0.0.1", "::1"}
                    or target.port != port or target.path != path
                    or target.query or target.fragment or "?" in value or "#" in value
                    or any(character.isspace() for character in value)):
                raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise ValueError("refusing unsafe test database or Redis target") from None


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
TEST_REDIS_URL = os.getenv("TEST_REDIS_URL", "")
TEST_MODE = os.getenv("MODEL_MESH_TEST_MODE", "")


def _validate_targets():
    validate_test_targets(
        TEST_DATABASE_URL, TEST_REDIS_URL, TEST_MODE, os.getenv("GITHUB_ACTIONS"),
        os.getenv("TEST_POSTGRES_PORT", "15432"), os.getenv("TEST_REDIS_PORT", "16379"),
    )


# Reject before importing application modules or constructing any client.
_validate_targets()
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if TEST_MODE == "local":
    try:
        subprocess.run([shutil.which("bash") or "bash", "scripts/test_stack.sh", "status"], cwd=ROOT,
                       check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        raise RuntimeError("test stack ownership/readiness check failed; run the status helper") from None

# Set configuration before importing the application singletons.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["REDIS_URL"] = TEST_REDIS_URL
os.environ["JWT_SECRET"] = "modelmesh-tests-only-not-for-application-use"

_PROTO_OUTPUT = tempfile.TemporaryDirectory(prefix="modelmesh-test-proto-")
subprocess.run(
    [
        sys.executable,
        "-m",
        "grpc_tools.protoc",
        f"-I{ROOT}",
        f"--python_out={_PROTO_OUTPUT.name}",
        f"--grpc_python_out={_PROTO_OUTPUT.name}",
        os.path.join(ROOT, "inference.proto"),
    ],
    cwd=ROOT,
    check=True,
)

sys.path.insert(0, _PROTO_OUTPUT.name)
sys.path.insert(0, os.path.join(ROOT, "workers"))
sys.path.insert(0, os.path.join(ROOT, "gateway"))

from main import app  # noqa: E402
from db import database, redis as app_redis  # noqa: E402
import auth as _auth  # noqa: E402
import registry  # noqa: E402


# pytest-asyncio's session loop is shared by session fixtures and marked tests.


async def _snapshot(connection):
    return {table: {row["id"]: dict(row) for row in await connection.fetch_all(f"SELECT * FROM {table}")}
            for table in ("users", "api_keys", "models", "requests")}


def _check_initial_data(before):
    if (any(before[table] for table in ("users", "api_keys", "requests"))
            or {(row["name"], row["version"]) for row in before["models"].values()}
            != {("doc-ocr", "v1"), ("asr", "v1")} or len(before["models"]) != 2):
        raise RuntimeError("existing non-test data found; refusing test database mutation")


async def _remove_run_data(connection, before):
    """Delete only new, recognizable test IDs, and verify original seeds unchanged."""
    after = await _snapshot(connection)
    new = {table: set(after[table]) - set(before[table]) for table in before}
    for table in before:
        if any(after[table].get(key) != row for key, row in before[table].items()):
            raise RuntimeError("original test seed state changed; refusing cleanup")
    if (new["requests"]
            or any(not re.fullmatch(r"(?:test_|admin_|legacy-|user-)[0-9a-f]{8}@example\.com",
                                    after["users"][key]["email"]) for key in new["users"])
            or any(not re.fullmatch(r"test-ocr-[0-9a-f]{8}", after["models"][key]["name"])
                   for key in new["models"])
            or any(after["api_keys"][key]["user_id"] not in new["users"] for key in new["api_keys"])):
        raise RuntimeError("unexpected non-test data found; refusing cleanup")
    async with connection.transaction():
        for table in ("api_keys", "users", "models"):
            for key in new[table]:
                await connection.execute(f"DELETE FROM {table} WHERE id=:id", {"id": key})
        if await _snapshot(connection) != before:
            raise RuntimeError("test database cleanup did not preserve initial state")


@asynccontextmanager
async def isolated_database(connection):
    _validate_targets()
    await connection.connect()
    try:
        before = await _snapshot(connection)
        _check_initial_data(before)
        try:
            yield connection
        finally:
            await _remove_run_data(connection, before)
    finally:
        await connection.disconnect()


# ── DB + redis fixtures ───────────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def db():
    async with isolated_database(database) as connection:
        yield connection


@pytest_asyncio.fixture(scope="session")
async def redis_client():
    _validate_targets()
    try:
        yield app_redis
    finally:
        await app_redis.aclose()


@pytest.fixture(autouse=True)
def _clean_redis():
    _validate_targets()
    client = redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    try:
        client.flushdb()
        yield
    finally:
        try:
            client.flushdb()
        finally:
            client.close()


# ── HTTP client ───────────────────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def client(db, redis_client):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


# ── seed a regular user + API key ─────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def regular_user(db):
    email = f"test_{secrets.token_hex(4)}@example.com"
    pw_hash = _auth.hash_password("testpass")
    row = await db.fetch_one(
        "INSERT INTO users (email, password_hash) VALUES (:e, :p) RETURNING id",
        {"e": email, "p": pw_hash},
    )
    return {"id": str(row["id"]), "email": email}


@pytest_asyncio.fixture(scope="session")
async def regular_key(db, regular_user) -> str:
    raw = await _auth.create_api_key(db, regular_user["id"], rate_limit_per_min=60, is_admin=False)
    return raw


@pytest_asyncio.fixture(scope="session")
async def admin_user(db):
    email = f"admin_{secrets.token_hex(4)}@example.com"
    pw_hash = _auth.hash_password("adminpass")
    row = await db.fetch_one(
        "INSERT INTO users (email, password_hash) VALUES (:e, :p) RETURNING id",
        {"e": email, "p": pw_hash},
    )
    return {"id": str(row["id"]), "email": email}


@pytest_asyncio.fixture(scope="session")
async def admin_key(db, admin_user) -> str:
    raw = await _auth.create_api_key(db, admin_user["id"], rate_limit_per_min=1000, is_admin=True)
    return raw


# ── fetch the seeded doc-ocr model id ────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def doc_ocr_model_id(db) -> str:
    row = await db.fetch_one(
        "SELECT id FROM models WHERE name = 'doc-ocr' AND version = 'v1'"
    )
    assert row, "doc-ocr model not seeded — run db/init.sql"
    return str(row["id"])


def auth_header(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}
