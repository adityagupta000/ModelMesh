import secrets
import os
from pathlib import Path
import subprocess
import sys

import pytest
from conftest import auth_header

pytestmark = pytest.mark.asyncio(scope="session")


def _fresh_process(code, values=None, stdin=None):
    environment = {key: os.environ[key] for key in
                   ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE")
                   if key in os.environ}
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "gateway")
    environment["DATABASE_URL"] = "postgresql://test:test@127.0.0.1:15432/modelmesh_test"
    environment.update(values or {})
    return subprocess.run([sys.executable, "-c", code], env=environment, input=stdin,
                          capture_output=True, text=True, timeout=20)


@pytest.mark.parametrize("secret", [None, "", "   ", "change-me-in-production",
                                    "change-me-in-production".ljust(40),
                                    "your-very-long-random-secret-key-here", "short-secret-value"],
                         ids=["missing", "empty", "blank", "placeholder", "padded-placeholder",
                              "template-placeholder", "short"])
async def test_startup_rejects_invalid_signing_secret(secret):
    result = _fresh_process("import auth", {} if secret is None else {"JWT_SECRET": secret})
    assert result.returncode != 0, "unsafe signing configuration accepted"
    assert "JWT_SECRET" in result.stderr
    if secret and secret.strip():
        assert secret not in result.stdout + result.stderr, "signing value leaked"


async def test_valid_secret_signing_verification_and_rotation():
    first, second = secrets.token_urlsafe(48), secrets.token_urlsafe(48)
    signed = _fresh_process(
        "from auth import create_access_token,decode_token; "
        "token=create_access_token('test-user'); "
        "assert decode_token(token)=='test-user'; print(token)", {"JWT_SECRET": first},
    )
    assert signed.returncode == 0, "valid signing configuration refused"
    checked = _fresh_process(
        "import sys; from auth import create_access_token,decode_token; "
        "assert decode_token(sys.stdin.read().strip()) is None; "
        "assert decode_token(create_access_token('rotated-user'))=='rotated-user'",
        {"JWT_SECRET": second}, signed.stdout,
    )
    assert checked.returncode == 0, "rotation did not invalidate the old token"
    for result in (signed, checked):
        assert first not in result.stdout + result.stderr, "signing value leaked"
        assert second not in result.stdout + result.stderr, "signing value leaked"


async def test_signing_secret_length_uses_utf8_bytes():
    result = _fresh_process("import auth", {"JWT_SECRET": "\u00e9" * 16})
    assert result.returncode == 0, "32 UTF-8 byte signing value refused"


async def test_database_configuration_required_without_import_connection():
    missing = _fresh_process("import os; os.environ.pop('DATABASE_URL',None); import db")
    assert missing.returncode != 0
    assert "DATABASE_URL" in missing.stderr
    configured = _fresh_process(
        "import databases; "
        "databases.Database.connect=lambda *a,**k: (_ for _ in ()).throw(RuntimeError('connection during import')); "
        "import db"
    )
    assert configured.returncode == 0, "database connected during import"


async def test_register_rejects_short_password(client):
    resp = await client.post(
        "/v1/auth/register",
        json={
            "email": f"short-{secrets.token_hex(4)}@example.com",
            "password": "abc",
        },
    )
    assert resp.status_code == 422


@pytest.mark.parametrize('password,expected', [('a'*72,200), ('a'*73,422), ('é'*36,200), ('é'*36+'a',422)])
async def test_registration_password_utf8_boundary(client, password, expected):
    response = await client.post('/v1/auth/register', json={'email': 'test_'+secrets.token_hex(4)+'@example.com', 'password': password})
    assert response.status_code == expected


async def test_legacy_overlength_bcrypt_behavior_remains_compatible(client, db):
    import auth
    email = 'legacy-'+secrets.token_hex(4)+'@example.com'
    hashed = auth.hash_password('x'*73)
    assert auth.verify_password('x'*72, hashed)  # Pinned bcrypt4.1.3 historical behavior.
    await db.execute('INSERT INTO users(email,password_hash) VALUES(:e,:p)', {'e': email, 'p': hashed})
    response = await client.post('/v1/auth/login', json={'email': email, 'password': 'x'*73})
    assert response.status_code == 200


async def test_existing_short_password_can_still_login(client, db):
    import auth as _auth

    email = f"legacy-{secrets.token_hex(4)}@example.com"
    password_hash = _auth.hash_password("abc")
    await db.execute(
        "INSERT INTO users (email, password_hash) VALUES (:email, :password_hash)",
        {"email": email, "password_hash": password_hash},
    )

    resp = await client.post(
        "/v1/auth/login",
        json={"email": email, "password": "abc"},
    )
    assert resp.status_code == 200
    assert "access_token" in resp.json()


async def test_register_user(client):
    resp = await client.post(
        "/v1/auth/register",
        json={
            "email": f"user-{secrets.token_hex(4)}@example.com",
            "password": "secret123",
        },
    )
    assert resp.status_code == 200


async def test_register_duplicate_email(client):
    payload = {
        "email": f"user-{secrets.token_hex(4)}@example.com",
        "password": "valid-pass",
    }
    await client.post("/v1/auth/register", json=payload)
    resp = await client.post("/v1/auth/register", json=payload)
    assert resp.status_code == 400


async def test_login_success(client, regular_user):
    resp = await client.post(
        "/v1/auth/login",
        json={"email": regular_user["email"], "password": "testpass"},
    )
    assert resp.status_code == 200
    assert "access_token" in resp.json()


async def test_login_wrong_password(client, regular_user):
    resp = await client.post(
        "/v1/auth/login",
        json={"email": regular_user["email"], "password": "wrongpass"},
    )
    assert resp.status_code == 401


async def test_rejects_missing_key(client):
    resp = await client.post(
        "/v1/infer/doc-ocr",
        files={"file": ("x.jpg", b"\xff\xd8\xff", "image/jpeg")},
    )
    assert resp.status_code == 401


async def test_rejects_invalid_key(client):
    resp = await client.post(
        "/v1/infer/doc-ocr",
        headers={"Authorization": "Bearer totally-fake-key"},
        files={"file": ("x.jpg", b"\xff\xd8\xff", "image/jpeg")},
    )
    assert resp.status_code == 401


async def test_shared_lookup_rejects_revoked_key(db, regular_user):
    import auth as _auth

    raw_key = await _auth.create_api_key(db, regular_user["id"], rate_limit_per_min=60)
    valid = await _auth.lookup_key(db, raw_key)
    assert valid is not None

    await db.execute(
        "UPDATE api_keys SET revoked = TRUE WHERE key_hash = :key_hash",
        {"key_hash": _auth._hash_key(raw_key)},
    )

    record = await _auth.lookup_key(db, raw_key)
    assert record is None


async def test_rate_limit_enforced(client, db, regular_user):
    """A key with limit=2 should 429 on the third request."""
    import auth as _auth

    raw_key = await _auth.create_api_key(db, regular_user["id"], rate_limit_per_min=2)
    headers = auth_header(raw_key)

    # Exhaust the limit (requests may 404/503 on the worker, that's fine)
    for _ in range(2):
        await client.post(
            "/v1/infer/doc-ocr",
            headers=headers,
            files={"file": ("x.jpg", b"\xff\xd8\xff", "image/jpeg")},
        )

    # Third call should be rate-limited
    resp = await client.post(
        "/v1/infer/doc-ocr",
        headers=headers,
        files={"file": ("x.jpg", b"\xff\xd8\xff", "image/jpeg")},
    )
    assert resp.status_code == 429


@pytest.mark.parametrize("rate_limit", [0, -1, 1001])
async def test_api_key_rate_limit_must_be_between_one_and_one_thousand(
    client, regular_user, rate_limit
):
    import auth as _auth

    token = _auth.create_access_token(regular_user["id"])
    response = await client.post(
        "/v1/auth/api-keys",
        headers={"Authorization": f"Bearer {token}"},
        json={"rate_limit_per_min": rate_limit},
    )

    assert response.status_code == 422
