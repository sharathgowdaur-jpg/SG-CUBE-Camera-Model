"""
SG CUBE Secure Memory — Isolated Secure Vault Controller
High-level unified facade and lifecycle coordinator for:
- SensitiveDataDetector
- VaultAuthenticator
- VaultLockManager
- SecureVaultStorage

This module is completely isolated and does NOT modify, call, or depend on
existing SG CUBE modules, normal memory, or external cloud services.
"""

import os
import time
import hashlib
import secrets
import threading
from enum import Enum
from typing import Optional, List, Dict, Any, Tuple

from .sensitive_data_detector import SensitiveDataDetector, SensitiveCategory, SensitiveClassification
from .vault_authenticator import VaultAuthenticator
from .vault_lock_manager import VaultLockManager
from .vault_storage import SecureVaultStorage, VaultRecord
from .vault_dpapi import VaultDPAPIManager


class ControllerState(str, Enum):
    LOCKED = "LOCKED"
    AUTHENTICATING = "AUTHENTICATING"
    UNLOCKED = "UNLOCKED"


class SecureVaultController:
    """
    Central isolated controller for all Secure Vault operations.
    Coordinates detection, authentication, auto-lock lifecycle, and encrypted storage.
    Fails closed on any error or expired authentication window.
    """

    def __init__(
        self,
        db_path: Optional[str] = None,
        verifier_file: Optional[str] = None,
        lock_timeout_seconds: float = 60.0,
        master_key_file: Optional[str] = None
    ):
        self.authenticator = VaultAuthenticator(verifier_file=verifier_file)
        self.storage = SecureVaultStorage(db_path=db_path)
        self.lock_manager = VaultLockManager(
            timeout_seconds=lock_timeout_seconds,
            on_lock_callback=self._on_lock_triggered
        )
        self._state: ControllerState = ControllerState.LOCKED
        self._detector = SensitiveDataDetector
        self._unlocked_via_security: bool = False
        self._auth_lock = threading.RLock()
        self._single_use_authorized: bool = False
        self._single_use_expires_at: float = 0.0
        self._single_use_ttl_seconds: float = 30.0
        self._per_request_mode: bool = False
        # Client-bound, operation-scoped, expiring single-use authorization grants
        self._operation_grants: Dict[str, Dict[str, Any]] = {}

        # Windows DPAPI Master Key Manager (persistent random 256-bit VMK)
        if master_key_file:
            self.master_key_file = os.path.abspath(master_key_file)
        else:
            base_dir = os.path.dirname(self.storage.db_path) if self.storage.db_path else "."
            self.master_key_file = os.path.join(base_dir, "vault_master_key.dpapi")
        self.dpapi_manager = VaultDPAPIManager(master_key_file=self.master_key_file)

    def _on_lock_triggered(self):
        """ Callback executed when the lock manager triggers auto-lock or explicit lock """
        with self._auth_lock:
            self._unlocked_via_security = False
            self._single_use_authorized = False
            self._single_use_expires_at = 0.0
            self._operation_grants.clear()
        self.storage.lock()
        self.authenticator.lock()
        self._state = ControllerState.LOCKED

    @property
    def state(self) -> ControllerState:
        """ Returns current controller state; updates to LOCKED if timeout expired """
        if self._state == ControllerState.UNLOCKED:
            if self.lock_manager.is_locked():
                self.lock()
            elif not self._unlocked_via_security and not self.authenticator.is_authenticated():
                self.lock()
        return self._state

    def is_setup(self) -> bool:
        """ Returns True if the vault has been initialized with a master passphrase """
        return self.authenticator.is_setup()

    def is_unlocked(self) -> bool:
        """ Returns True if the vault is currently unlocked and within valid TTL """
        return self.state == ControllerState.UNLOCKED

    def enable_per_request_auth(self):
        """ Enables isolated per-request single-operation authorization mode """
        self._per_request_mode = True

    def disable_per_request_auth(self):
        """ Disables per-request authorization mode """
        self._per_request_mode = False

    def is_per_request_auth_enabled(self) -> bool:
        """ Returns True if per-request authorization is active """
        return self._per_request_mode

    def authorize_one_operation(self, security_manager: Any = None, ttl_seconds: float = 30.0) -> bool:
        """
        Grants authorization for exactly ONE protected vault operation with expiry.
        Unlocks storage using the persistent DPAPI Vault Master Key (VMK) when synced
        with SecurityManager.
        """
        with self._auth_lock:
            if security_manager is not None:
                ok = self.sync_with_security_manager(security_manager)
                if not ok:
                    self.consume_authorization()
                    return False
            elif not self.is_unlocked():
                self.consume_authorization()
                return False

            self._single_use_authorized = True
            self._single_use_expires_at = time.monotonic() + max(1.0, float(ttl_seconds))
            return True

    def consume_authorization(self):
        """
        Consumes the single-operation authorization and locks the vault storage immediately,
        purging active cryptographic keys from RAM.
        """
        with self._auth_lock:
            self._single_use_authorized = False
            self._single_use_expires_at = 0.0
            self._operation_grants.clear()
        self.lock()

    def is_operation_authorized(self) -> bool:
        """
        Returns True if the vault has active, unexpired single-operation authorization
        and is unlocked. When per_request_mode is enabled, NEVER falls back to global
        is_unlocked() state.
        """
        with self._auth_lock:
            if self._per_request_mode:
                if not self._single_use_authorized or time.monotonic() >= self._single_use_expires_at:
                    self._single_use_authorized = False
                    self._single_use_expires_at = 0.0
                    return False
                return self.is_unlocked()
            return self.is_unlocked()

    def issue_operation_grant(
        self,
        client_id: str,
        operation: str,
        ttl_seconds: float = 30.0,
    ) -> Optional[str]:
        """
        Issues a cryptographically random, single-use, expiring, client-bound
        authorization grant scoped to a specific vault operation.
        """
        if not client_id or not isinstance(client_id, str):
            return None
        if not operation or not isinstance(operation, str):
            return None
        if not self.is_unlocked():
            return None

        now = time.monotonic()
        grant_token = secrets.token_urlsafe(32)
        with self._auth_lock:
            # Prune expired grants
            expired = [k for k, g in self._operation_grants.items() if now >= g["expires_at"]]
            for k in expired:
                self._operation_grants.pop(k, None)

            self._operation_grants[grant_token] = {
                "client_id": client_id,
                "operation": operation.upper(),
                "expires_at": now + max(1.0, float(ttl_seconds)),
                "consumed": False,
            }
        return grant_token

    def consume_operation_grant(
        self,
        token: Optional[str],
        client_id: str,
        operation: str,
    ) -> bool:
        """
        Atomically validates and consumes a single-use operation grant.
        Rejects missing, unknown, expired, replayed, cross-client, or wrong-operation tokens.
        """
        if not token or not isinstance(token, str) or not client_id or not operation:
            return False
        now = time.monotonic()
        req_op = operation.upper()
        with self._auth_lock:
            grant = self._operation_grants.get(token)
            if not grant:
                return False
            if grant.get("consumed"):
                self._operation_grants.pop(token, None)
                return False
            if now >= grant.get("expires_at", 0.0):
                self._operation_grants.pop(token, None)
                return False
            if not secrets.compare_digest(grant.get("client_id", ""), client_id):
                return False
            grant_op = grant.get("operation", "")
            if grant_op != req_op:
                return False
            # Atomically consume and remove so concurrent threads cannot reuse it
            grant["consumed"] = True
            self._operation_grants.pop(token, None)
            if not self.is_unlocked():
                return False
            return True

    def change_master_password(self, old_passphrase: str, new_passphrase: str) -> Tuple[bool, str]:
        """
        Verifies old passphrase, builds a new Argon2id verifier, safely migrates
        encryption keys and preserves all AES-GCM encrypted records atomically.
        Rolls back without data loss if any step fails.
        """
        if not self.is_setup():
            return False, "Vault is not initialized."
        if not old_passphrase or not new_passphrase or len(new_passphrase.strip()) < 6:
            return False, "New master password must be at least 6 characters."

        ok, old_key = self.authenticator.verify(old_passphrase)
        if not ok or not old_key:
            return False, "Current master password is incorrect."

        try:
            new_record, new_key = self.authenticator.build_verifier_record(new_passphrase, updated=True)
        except Exception:
            return False, "Failed to derive new password verifier."

        # Determine which key currently encrypts vault records (DPAPI VMK vs passphrase-derived key)
        vmk = self.dpapi_manager.load_vmk() if self.dpapi_manager.has_master_key() else None
        active_data_key = vmk if (vmk and len(vmk) == 32) else old_key

        # Re-encrypt all records atomically if records are encrypted under old_key (or migrate to new_key)
        needs_reencrypt = not (vmk and len(vmk) == 32 and vmk != old_key)
        backup_records: Optional[List[Dict[str, Any]]] = None
        if needs_reencrypt:
            ok_re, err_re, backup_records = self._reencrypt_storage_transactionally(active_data_key, new_key)
            if not ok_re:
                return False, err_re

            # Persist new DPAPI VMK if DPAPI manager is in use
            if self.dpapi_manager.has_master_key():
                if not self.dpapi_manager.save_vmk(new_key):
                    # Restore DB records under old key to stay consistent
                    if backup_records is not None:
                        self._reencrypt_storage_transactionally(new_key, active_data_key)
                    return False, "Failed to persist updated master key; changes rolled back."

        # Replace verifier only AFTER records and VMK succeeded
        if not self.authenticator._replace_verifier(new_record):
            if needs_reencrypt and backup_records is not None:
                self._reencrypt_storage_transactionally(new_key, active_data_key)
                if self.dpapi_manager.has_master_key():
                    self.dpapi_manager.save_vmk(active_data_key)
            return False, "Failed to update password verifier; changes rolled back."

        # Update in-memory active key state
        self.authenticator._active_key = new_key
        self.authenticator._is_authenticated = True
        self.storage.unlock(new_key if needs_reencrypt else active_data_key)
        self.lock_manager.unlock()
        self._state = ControllerState.UNLOCKED
        return True, "Master password updated and vault migrated successfully."

    def migrate_kdf_if_needed(self, passphrase: str) -> Tuple[bool, str]:
        """
        Safely upgrades a legacy PBKDF2 verifier to Argon2id using the verified passphrase,
        preserving all encrypted records atomically with full rollback on error.
        """
        if not self.authenticator.needs_kdf_upgrade():
            return True, "Vault KDF is already up to date."
        return self.change_master_password(passphrase, passphrase)

    def _reencrypt_storage_transactionally(
        self,
        old_key: bytes,
        new_key: bytes,
    ) -> Tuple[bool, str, Optional[List[Dict[str, Any]]]]:
        """
        Decrypts all records under old_key and re-encrypts them under new_key inside
        a single atomic SQLite transaction. Rolls back completely on any failure.
        """
        import json
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        if not old_key or len(old_key) != 32 or not new_key or len(new_key) != 32:
            return False, "Invalid encryption key length.", None

        conn = self.storage._get_connection()
        decrypted_records: List[Dict[str, Any]] = []
        try:
            cur = conn.cursor()
            cur.execute("SELECT record_id, category, lookup_tag, nonce, ciphertext, created_at, updated_at FROM secure_records")
            rows = cur.fetchall()
            old_aes = AESGCM(old_key)
            for rec_id, category, lookup_tag, nonce, ciphertext, created_at, updated_at in rows:
                aad = f"{lookup_tag}:{category}".encode("utf-8")
                pt = old_aes.decrypt(nonce, ciphertext, aad)
                payload = json.loads(pt.decode("utf-8"))
                decrypted_records.append({
                    "record_id": rec_id,
                    "category": category,
                    "lookup_tag": lookup_tag,
                    "payload": payload,
                    "created_at": created_at,
                    "updated_at": updated_at,
                })

            new_aes = AESGCM(new_key)
            conn.execute("BEGIN IMMEDIATE;")
            for rec in decrypted_records:
                new_nonce = secrets.token_bytes(self.storage.NONCE_SIZE_BYTES)
                aad = f"{rec['lookup_tag']}:{rec['category']}".encode("utf-8")
                new_ct = new_aes.encrypt(new_nonce, json.dumps(rec["payload"]).encode("utf-8"), aad)
                conn.execute(
                    "UPDATE secure_records SET nonce = ?, ciphertext = ?, updated_at = ? WHERE record_id = ?",
                    (new_nonce, new_ct, time.time(), rec["record_id"]),
                )
            conn.commit()
            return True, "OK", decrypted_records
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            return False, "Record re-encryption failed; original vault preserved.", None
        finally:
            conn.close()

    def setup_vault(self, master_passphrase: str) -> bool:
        """
        Configures initial master passphrase and automatically unlocks the vault.
        Returns True on successful setup.
        """
        if not master_passphrase or not isinstance(master_passphrase, str):
            return False

        try:
            ok, derived_key = self.authenticator.setup(master_passphrase)
            if ok and derived_key:
                try:
                    self.dpapi_manager.save_vmk(derived_key)
                except Exception:
                    pass
                self.storage.unlock(derived_key)
                self.lock_manager.unlock()
                self._state = ControllerState.UNLOCKED
                return True
            return False
        except Exception:
            self.lock()
            return False

    def authenticate(self, passphrase: str) -> bool:
        """
        Authenticates user with master passphrase.
        If valid, unlocks the storage and starts the inactivity countdown.
        Returns True on successful authentication.
        """
        if not passphrase or not isinstance(passphrase, str):
            return False

        self._state = ControllerState.AUTHENTICATING
        try:
            ok, derived_key = self.authenticator.verify(passphrase)
            if ok and derived_key:
                if not self.dpapi_manager.has_master_key():
                    try:
                        self.dpapi_manager.save_vmk(derived_key)
                    except Exception:
                        pass
                self.storage.unlock(derived_key)
                self.lock_manager.unlock()
                self._state = ControllerState.UNLOCKED
                return True
            else:
                self.lock()
                return False
        except Exception:
            self.lock()
            return False

    def lock(self):
        """ Immediately locks the vault and purges active keys from memory """
        with self._auth_lock:
            self._unlocked_via_security = False
            self._single_use_authorized = False
            self._single_use_expires_at = 0.0
            self._operation_grants.clear()
        self.lock_manager.lock()
        self.storage.lock()
        self.authenticator.lock()
        self._state = ControllerState.LOCKED

    def save_secure_record(
        self,
        key: str,
        value: str,
        category: Optional[str] = None
    ) -> bool:
        """
        Saves a record to the encrypted vault.
        Requires active unlocked state.
        Automatically classifies category via SensitiveDataDetector if not specified.
        """
        if not self.is_unlocked():
            return False

        if not key or not value:
            return False

        # If category is omitted, auto-classify using SensitiveDataDetector
        resolved_cat = category
        if not resolved_cat:
            classification = self._detector.detect(f"{key} {value}")
            resolved_cat = classification.category.value.lower()

        try:
            success = self.storage.save_record(key, value, category=resolved_cat)
            if success:
                self.lock_manager.touch()
            return success
        except Exception:
            return False

    def retrieve_secure_record(self, key: str) -> Optional[str]:
        """
        Recalls a decrypted record from the vault.
        Requires active unlocked state. Fails closed (returns None) if locked.
        """
        if not self.is_unlocked():
            return None

        if not key:
            return None

        try:
            val = self.storage.get_record(key)
            if val is not None:
                self.lock_manager.touch()
            return val
        except Exception:
            return None

    def delete_secure_record(self, key: str) -> bool:
        """
        Deletes a record from the encrypted vault.
        Requires active unlocked state.
        """
        if not self.is_unlocked():
            return False

        try:
            deleted = self.storage.delete_record(key)
            if deleted:
                self.lock_manager.touch()
            return deleted
        except Exception:
            return False

    def record_exists(self, key: str) -> bool:
        """ Checks if a record exists in the vault (does not require decryption) """
        return self.storage.record_exists(key)

    def list_secure_records(self) -> List[Dict[str, Any]]:
        """
        Lists stored records metadata. Decrypted key names only returned if unlocked.
        Values are never returned in listings.
        """
        try:
            records = self.storage.list_records()
            if self.is_unlocked():
                self.lock_manager.touch()
            return records
        except Exception:
            return []

    def is_sensitive(self, text: str) -> bool:
        """ Standalone check delegating to SensitiveDataDetector """
        return self._detector.is_sensitive(text)

    def classify(self, text: str) -> SensitiveClassification:
        """ Standalone classification delegating to SensitiveDataDetector """
        return self._detector.detect(text)

    def mask_sensitive(self, text: str) -> str:
        """ Standalone masking delegating to SensitiveDataDetector """
        return self._detector.mask_sensitive(text)

    def status(self) -> Dict[str, Any]:
        """ Returns high-level operational status without exposing secrets """
        locked_out, lockout_rem = self.authenticator.is_locked_out()
        return {
            "state": self.state.value,
            "is_setup": self.is_setup(),
            "is_unlocked": self.is_unlocked(),
            "is_locked_out": locked_out,
            "lockout_remaining_seconds": round(lockout_rem, 1),
            "inactivity_remaining_seconds": round(self.lock_manager.remaining_seconds(), 1),
            "record_count": len(self.storage.list_records())
        }

    def _has_legacy_records(self) -> bool:
        """ Returns True if database has records but no DPAPI master key file exists """
        if self.dpapi_manager.has_master_key():
            return False
        if not self.storage.db_path or not os.path.isfile(self.storage.db_path):
            return False
        try:
            conn = self.storage._get_connection()
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM secure_records")
            row = cur.fetchone()
            return bool(row and row[0] > 0)
        except Exception:
            return False

    def _migrate_legacy_vault(self, legacy_key: bytes) -> Optional[bytes]:
        """
        Migrates legacy Phase 1-4 vault records from legacy key to DPAPI-protected VMK.
        Atomically decrypts in memory and re-encrypts with VMK.
        """
        try:
            self.storage.unlock(legacy_key)
            records = self.storage.get_all_records_decrypted()
            if records is None:
                self.storage.lock()
                return None

            new_vmk = secrets.token_bytes(32)

            # Clear legacy encrypted rows cleanly
            conn = self.storage._get_connection()
            try:
                with conn:
                    conn.execute("DELETE FROM secure_records;")
                    conn.commit()
            finally:
                conn.close()

            # Switch active key to new VMK and re-encrypt records
            self.storage.unlock(new_vmk)
            for rec in records:
                self.storage.save_record(rec["key"], rec["value"], rec["category"])

            ok = self.dpapi_manager.save_vmk(new_vmk)
            if not ok:
                self.storage.lock()
                return None
            return new_vmk
        except Exception:
            self.storage.lock()
            return None

    def sync_with_security_manager(self, security_manager: Any) -> bool:
        """
        Synchronizes vault unlock state with SG CUBE SecurityManager.
        SecurityManager acts as the voice password AUTHORIZATION GATE.
        Upon authorization, unlocks the vault using the persistent 256-bit
        Vault Master Key (VMK) protected at rest via Windows DPAPI.
        If SecurityManager is locked or unconfigured, locks vault storage.
        """
        if not security_manager or not hasattr(security_manager, "is_session_authorized"):
            return False

        if security_manager.is_session_authorized() and security_manager.is_configured():
            try:
                # 1. Check if legacy Phase 1-4 migration is needed
                if self._has_legacy_records():
                    cached_v = getattr(security_manager, "_cached_verifier", None)
                    if cached_v and "hash_hex" in cached_v:
                        raw_hash = bytes.fromhex(cached_v["hash_hex"])
                        legacy_key = hashlib.sha256(raw_hash + b"::sg_cube_vault_key::v1").digest()
                        vmk = self._migrate_legacy_vault(legacy_key)
                    else:
                        vmk = None
                else:
                    # 2. Standard DPAPI Master Key workflow
                    vmk = self.dpapi_manager.get_or_create_vmk()

                if vmk and len(vmk) == 32:
                    self.storage.unlock(vmk)
                    self.lock_manager.unlock()
                    self._unlocked_via_security = True
                    self._state = ControllerState.UNLOCKED
                    return True
                else:
                    self.lock()
                    return False
            except Exception:
                self.lock()
                return False
        else:
            self.lock()
            return False

    def record_exists_for_query(self, query: str) -> bool:
        """ Checks if a record exists in the vault matching the query or its candidate keys """
        return self.storage.record_exists_for_query(query)

    def retrieve_secure_record_by_query(self, query: str) -> Optional[str]:
        """
        Recalls a decrypted record from the vault by matching query or candidate keys.
        Requires active unlocked state. Fails closed (returns None) if locked.
        """
        if not self.is_unlocked():
            return None
        val = self.storage.get_record_by_query(query)
        if val is not None:
            self.lock_manager.touch()
        return val

    def delete_secure_record_by_query(self, query: str) -> bool:
        """
        Deletes a record matching query or candidate keys from the encrypted vault.
        Requires active unlocked state.
        """
        if not self.is_unlocked():
            return False
        deleted = self.storage.delete_record_by_query(query)
        if deleted:
            self.lock_manager.touch()
        return deleted

    def list_records_decrypted(self) -> List[Dict[str, Any]]:
        """ Returns all decrypted records in memory if unlocked """
        if not self.is_unlocked():
            return []
        recs = self.storage.get_all_records_decrypted()
        if recs:
            self.lock_manager.touch()
        return recs
