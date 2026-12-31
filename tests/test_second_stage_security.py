"""
SG CUBE — Second-Stage Security Audit & Acceptance Tests
Covers:
- Per-operation, single-use, client-bound, expiring, thread-safe vault authorization
- Argon2id KDF versioning, legacy PBKDF2 backward compatibility, and safe rollback migration
- Secure legacy API-key migration to DPAPI and retirement guarantees
- Static & API security headers (CSP, frame-ancestors 'none', X-Content-Type-Options, etc.)
- Strict one-time bootstrap cookie for /api/bridge-token
- Safe diagnostic logging without leaking user text
- Pillow Image.MAX_IMAGE_PIXELS defensive bound
"""

import base64
import hashlib
import json
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from starlette.testclient import TestClient

from bridge_server import BridgeServer, _BOOTSTRAP_COOKIE_NAME
from assistive.api_key_manager import APIKeyManager, _DPAPI_PREFIX
from assistive.secure_vault import SecureVaultController, VaultAuthenticator
from assistive.secure_vault.vault_storage import SecureVaultStorage

ORIGIN = "http://127.0.0.1:8000"
BASE_URL = "http://127.0.0.1:8000"


def _make_vault_bridge(tmp_path):
    vault = SecureVaultController(
        db_path=str(tmp_path / "vault.db"),
        verifier_file=str(tmp_path / "verifier.json"),
        master_key_file=str(tmp_path / "master.dpapi"),
    )
    app = SimpleNamespace(
        engine=SimpleNamespace(vault=vault, security=None, local_memory=None)
    )
    server = BridgeServer(sgcube_app=app, dist_dir=str(tmp_path / "dist"))
    return server, vault


def _client(server):
    return TestClient(server.build_starlette_app(), base_url=BASE_URL)


def _auth_headers(client, client_id="client-A", extra=None):
    token_resp = client.get("/api/bridge-token", headers={"Origin": ORIGIN})
    assert token_resp.status_code == 200
    token = token_resp.json()["token"]
    headers = {
        "Origin": ORIGIN,
        "Authorization": f"Bearer {token}",
        "X-Client-Id": client_id,
    }
    if extra:
        headers.update(extra)
    return headers


def _grant(client, headers, password, operation):
    r = client.post(
        "/api/vault/authorize",
        headers=headers,
        json={"master_password": password, "operation": operation},
    )
    assert r.status_code == 200, r.text
    return r.json()["vault_auth_token"]


# =========================================================================
# 1. Per-Operation Single-Use Client-Bound Vault Authorization
# =========================================================================

def test_vault_operations_require_single_use_grant_even_when_unlocked(tmp_path):
    server, vault = _make_vault_bridge(tmp_path)
    pw = "StrongDesktopPass!2026"
    with _client(server) as client:
        headers = _auth_headers(client)
        assert client.post("/api/vault/setup", headers=headers, json={"master_password": pw}).status_code == 200
        assert vault.is_unlocked()
        assert vault.is_per_request_auth_enabled()

        # Without X-Vault-Auth-Token, EVERY sensitive operation is denied despite unlocked state
        assert client.get("/api/vault/records", headers=headers).status_code == 403
        assert client.post("/api/vault/record", headers=headers, json={"key": "k1", "value": "v1"}).status_code == 403
        assert client.post("/api/vault/record/reveal", headers=headers, json={"key": "k1"}).status_code == 403
        assert client.post("/api/vault/record/delete", headers=headers, json={"key": "k1"}).status_code == 403
        assert client.post(
            "/api/vault/change-password",
            headers=headers,
            json={"old_password": pw, "new_password": "NewStrongPass!2026"},
        ).status_code == 403


def test_vault_grant_is_single_use_and_operation_scoped(tmp_path):
    server, vault = _make_vault_bridge(tmp_path)
    pw = "SingleUsePass!123"
    with _client(server) as client:
        headers = _auth_headers(client)
        assert client.post("/api/vault/setup", headers=headers, json={"master_password": pw}).status_code == 200

        # Save grant works once, replay is blocked
        save_tok = _grant(client, headers, pw, "SAVE_RECORD")
        ok_save = client.post(
            "/api/vault/record",
            headers={**headers, "X-Vault-Auth-Token": save_tok},
            json={"key": "bank_pin", "value": "4829"},
        )
        assert ok_save.status_code == 200
        replay_save = client.post(
            "/api/vault/record",
            headers={**headers, "X-Vault-Auth-Token": save_tok},
            json={"key": "bank_pin_2", "value": "9999"},
        )
        assert replay_save.status_code == 403

        # Wrong-operation grant is rejected (and does not reveal secret)
        list_tok = _grant(client, headers, pw, "LIST_RECORDS")
        wrong_op = client.post(
            "/api/vault/record/reveal",
            headers={**headers, "X-Vault-Auth-Token": list_tok},
            json={"key": "bank_pin"},
        )
        assert wrong_op.status_code == 403

        # Correct reveal grant succeeds once
        rev_tok = _grant(client, headers, pw, "REVEAL_RECORD")
        rev = client.post(
            "/api/vault/record/reveal",
            headers={**headers, "X-Vault-Auth-Token": rev_tok},
            json={"key": "bank_pin"},
        )
        assert rev.status_code == 200
        assert rev.json()["value"] == "4829"
        # Replay rejected
        assert client.post(
            "/api/vault/record/reveal",
            headers={**headers, "X-Vault-Auth-Token": rev_tok},
            json={"key": "bank_pin"},
        ).status_code == 403

        # Delete grant succeeds once
        del_tok = _grant(client, headers, pw, "DELETE_RECORD")
        assert client.post(
            "/api/vault/record/delete",
            headers={**headers, "X-Vault-Auth-Token": del_tok},
            json={"key": "bank_pin"},
        ).status_code == 200
        assert client.post(
            "/api/vault/record/delete",
            headers={**headers, "X-Vault-Auth-Token": del_tok},
            json={"key": "bank_pin"},
        ).status_code == 403


def test_vault_grant_rejects_cross_client_and_expired_reuse(tmp_path):
    server, vault = _make_vault_bridge(tmp_path)
    pw = "CrossClientPass!123"
    with _client(server) as client:
        headers_a = _auth_headers(client, client_id="client-A")
        headers_b = _auth_headers(client, client_id="client-B")
        assert client.post("/api/vault/setup", headers=headers_a, json={"master_password": pw}).status_code == 200

        tok_a = _grant(client, headers_a, pw, "LIST_RECORDS")
        # Client B cannot consume Client A's grant
        assert client.get(
            "/api/vault/records",
            headers={**headers_b, "X-Vault-Auth-Token": tok_a},
        ).status_code == 403

        # Expired grant is rejected even for Client A
        tok_exp = vault.issue_operation_grant(client_id="dummy", operation="LIST_RECORDS", ttl_seconds=0.05)
        assert tok_exp is not None
        # Force immediate expiry
        with vault._auth_lock:
            vault._operation_grants[tok_exp]["expires_at"] = time.monotonic() - 1
        assert not vault.consume_operation_grant(tok_exp, client_id="dummy", operation="LIST_RECORDS")


def test_vault_grant_prevents_concurrent_reuse(tmp_path):
    vault = SecureVaultController(
        db_path=str(tmp_path / "vault.db"),
        verifier_file=str(tmp_path / "verifier.json"),
        master_key_file=str(tmp_path / "master.dpapi"),
    )
    assert vault.setup_vault("ConcurrentPass!123")
    tok = vault.issue_operation_grant(client_id="cid-1", operation="REVEAL_RECORD", ttl_seconds=30.0)
    assert tok is not None

    barrier = threading.Barrier(8)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        ok = vault.consume_operation_grant(tok, client_id="cid-1", operation="REVEAL_RECORD")
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(True) == 1
    assert results.count(False) == 7


# =========================================================================
# 2. Argon2id KDF Versioning & Safe Migration / Rollback
# =========================================================================

def test_new_vault_uses_versioned_argon2id_kdf(tmp_path):
    verifier_file = tmp_path / "verifier.json"
    auth = VaultAuthenticator(verifier_file=str(verifier_file))
    ok, key = auth.setup("ModernArgon2id!Pass")
    assert ok and len(key) == 32
    meta = auth.get_kdf_metadata()
    assert meta["kdf"] == "argon2id"
    assert meta["version"] == "2.0"
    assert meta["params"]["memory_cost"] >= 65536


def test_legacy_pbkdf2_vault_migrates_to_argon2id_and_preserves_records(tmp_path):
    verifier_file = tmp_path / "verifier.json"
    db_path = tmp_path / "vault.db"
    master_key_file = tmp_path / "master.dpapi"
    pw = "LegacyPbkdf2Pass!99"
    salt = os.urandom(16)
    legacy_key = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=100_000
    ).derive(pw.encode("utf-8"))
    verifier_hash = hashlib.sha256(legacy_key + salt + b"SG-CUBE-VAULT-VERIFIER").hexdigest()
    verifier_file.write_text(json.dumps({
        "version": "1.0",
        "kdf": "pbkdf2_hmac_sha256",
        "iterations": 100_000,
        "salt_hex": salt.hex(),
        "verifier_hash": verifier_hash,
        "created_at": time.time(),
    }), encoding="utf-8")

    storage = SecureVaultStorage(db_path=str(db_path))
    assert storage.unlock(legacy_key)
    assert storage.save_record("legacy_api", "SECRET_LEGACY_VALUE_123")
    storage.lock()

    vault = SecureVaultController(
        db_path=str(db_path),
        verifier_file=str(verifier_file),
        master_key_file=str(master_key_file),
    )
    assert vault.authenticator.needs_kdf_upgrade()
    assert vault.authenticate(pw)
    assert vault.retrieve_secure_record("legacy_api") == "SECRET_LEGACY_VALUE_123"

    # Migrate KDF to Argon2id
    ok, msg = vault.migrate_kdf_if_needed(pw)
    assert ok, msg
    assert vault.authenticator.get_kdf_metadata()["kdf"] == "argon2id"
    assert vault.authenticator.get_kdf_metadata()["version"] == "2.0"
    assert vault.retrieve_secure_record("legacy_api") == "SECRET_LEGACY_VALUE_123"

    # Re-open fresh and confirm persistence
    vault.lock()
    vault2 = SecureVaultController(
        db_path=str(db_path),
        verifier_file=str(verifier_file),
        master_key_file=str(master_key_file),
    )
    assert vault2.authenticate(pw)
    assert vault2.retrieve_secure_record("legacy_api") == "SECRET_LEGACY_VALUE_123"


def test_failed_kdf_migration_preserves_old_vault_and_records(tmp_path):
    vault = SecureVaultController(
        db_path=str(tmp_path / "vault.db"),
        verifier_file=str(tmp_path / "verifier.json"),
        master_key_file=str(tmp_path / "master.dpapi"),
    )
    old_pw = "KeepMeSafe!111"
    assert vault.setup_vault(old_pw)
    assert vault.save_secure_record("important", "DO_NOT_LOSE_ME")
    original_verifier_text = (tmp_path / "verifier.json").read_text(encoding="utf-8")

    # Wrong old password must fail and leave verifier & records intact
    ok, _ = vault.change_master_password("WrongOldPass!", "NewPass!222")
    assert not ok
    assert (tmp_path / "verifier.json").read_text(encoding="utf-8") == original_verifier_text
    assert vault.retrieve_secure_record("important") == "DO_NOT_LOSE_ME"

    # Simulated DB re-encryption failure must roll back verifier & preserve old records
    with patch.object(
        vault,
        "_reencrypt_storage_transactionally",
        return_value=(False, "simulated failure", None),
    ):
        ok2, _ = vault.change_master_password(old_pw, "NewPass!222")
        assert not ok2
    assert (tmp_path / "verifier.json").read_text(encoding="utf-8") == original_verifier_text
    vault.lock()
    assert vault.authenticate(old_pw)
    assert vault.retrieve_secure_record("important") == "DO_NOT_LOSE_ME"


# =========================================================================
# 3. Legacy API-Key Migration Safety
# =========================================================================

def test_legacy_api_key_migration_without_dpapi_preserves_file_and_requires_reentry(tmp_path):
    legacy_file = tmp_path / "api_credential.dat"
    synthetic_key = "synth-" + ("A" * 24)
    legacy_file.write_text(base64.b64encode(synthetic_key.encode("utf-8")).decode("utf-8"), encoding="utf-8")

    with patch("assistive.api_key_manager._dpapi_available", return_value=False):
        km = APIKeyManager(pref_dir=str(tmp_path))
        assert km.migration_required is True
        assert km.keys[1] == ""
        assert legacy_file.exists()  # Never destroyed when migration unavailable
        assert km.set_key(1, synthetic_key) is False


def test_legacy_api_key_migration_retires_old_file_only_after_dpapi_verify(tmp_path):
    legacy_file = tmp_path / "api_credential.dat"
    synthetic_key = "synth-" + ("B" * 24)
    legacy_file.write_text(base64.b64encode(synthetic_key.encode("utf-8")).decode("utf-8"), encoding="utf-8")

    def fake_obfuscate(val):
        if not val:
            return ""
        return _DPAPI_PREFIX + base64.b64encode(f"ENC:{val}".encode("utf-8")).decode("utf-8")

    def fake_deobfuscate(enc):
        if not enc:
            return ""
        if enc.startswith(_DPAPI_PREFIX):
            raw = base64.b64decode(enc[len(_DPAPI_PREFIX):].encode("utf-8")).decode("utf-8")
            assert raw.startswith("ENC:")
            return raw[4:]
        return base64.b64decode(enc.encode("utf-8")).decode("utf-8")

    with (
        patch("assistive.api_key_manager._dpapi_available", return_value=True),
        patch("assistive.api_key_manager._obfuscate", side_effect=fake_obfuscate),
        patch("assistive.api_key_manager._deobfuscate", side_effect=fake_deobfuscate),
    ):
        km = APIKeyManager(pref_dir=str(tmp_path))
        assert km.keys[1] == synthetic_key
        assert not legacy_file.exists()  # Safely retired after verified DPAPI write
        saved = json.loads((tmp_path / "multi_api_credentials.dat").read_text(encoding="utf-8"))
        assert saved["keys"]["1"].startswith(_DPAPI_PREFIX)


# =========================================================================
# 4. Security Headers, Strict Bootstrap, and Logging Redaction
# =========================================================================

def test_security_headers_applied_to_static_html_and_api_responses(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><html><body>OK</body></html>", encoding="utf-8")
    server = BridgeServer(dist_dir=str(dist))
    with _client(server) as client:
        for path in ("/", "/api/health"):
            resp = client.get(path, headers={"Origin": ORIGIN})
            assert resp.status_code == 200
            csp = resp.headers.get("Content-Security-Policy", "")
            assert "frame-ancestors 'none'" in csp
            assert "'unsafe-eval'" not in csp
            assert "default-src 'self'" in csp
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp.headers.get("X-Frame-Options") == "DENY"
            assert resp.headers.get("Referrer-Policy") == "no-referrer"
            assert "camera=(self)" in resp.headers.get("Permissions-Policy", "")
            assert resp.headers.get("Cache-Control") == "no-store"


def test_strict_bootstrap_protects_bridge_token_endpoint(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><html><body>OK</body></html>", encoding="utf-8")
    server = BridgeServer(dist_dir=str(dist))
    server.enable_strict_bootstrap()

    with _client(server) as client:
        # Direct unbootstrapped request MUST be rejected
        denied = client.get("/api/bridge-token", headers={"Origin": ORIGIN})
        assert denied.status_code == 403

        # Load index.html to receive one-time HttpOnly bootstrap cookie
        page = client.get("/", headers={"Origin": ORIGIN})
        assert page.status_code == 200
        assert _BOOTSTRAP_COOKIE_NAME in page.cookies

        # First token bootstrap succeeds
        ok = client.get("/api/bridge-token", headers={"Origin": ORIGIN})
        assert ok.status_code == 200
        assert "token" in ok.json()

        # Replaying token bootstrap without reloading index.html fails (cookie consumed)
        replay = client.get("/api/bridge-token", headers={"Origin": ORIGIN})
        assert replay.status_code == 403


def test_notepad_diagnostic_logs_do_not_leak_user_text(capsys):
    from assistive.vision_engine import VisionEngine

    secret_text = "PRIVATE_NOTEPAD_DIARY_ENTRY_987654"
    dummy_notepad = SimpleNamespace(
        write_text=lambda txt: (True, f"Wrote {txt}", f"typed {txt}"),
        select_all=lambda: (True, "Selected all", "ok"),
        copy=lambda select_all_first=False: (True, "Copied", "ok"),
        paste=lambda: (True, "Pasted", "ok"),
        clear_document=lambda: (True, "Cleared", "ok"),
        open_notepad=lambda: (True, "Opened", "ok"),
    )
    dummy_self = SimpleNamespace(
        notepad_controller=dummy_notepad,
        response_manager=SimpleNamespace(add_response=lambda *a, **k: None),
        last_action_summary="",
    )
    # Invoke unbound method directly on dummy namespace for isolated check
    VisionEngine._execute_intent(
        dummy_self,
        "NOTEPAD_WRITE",
        {"params": {"text": secret_text}},
        f"write {secret_text}",
    )
    out = capsys.readouterr().out
    assert secret_text not in out
    assert f"char_count={len(secret_text)}" in out


def test_pillow_max_image_pixels_is_bounded():
    from PIL import Image
    import visionclaw_gui  # noqa: F401
    assert Image.MAX_IMAGE_PIXELS is not None
    assert Image.MAX_IMAGE_PIXELS <= 25_000_000
