"""
SG CUBE Secure Memory — Isolated Vault Authenticator
Handles master passphrase setup, credential verification, key derivation,
and in-memory authentication state.

Plaintext passphrases are never stored, logged, or printed.
"""

import os
import json
import time
import hmac
import hashlib
import math
import secrets
import threading
from typing import Optional, Tuple, Dict, Any

from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

try:
    from argon2.low_level import hash_secret_raw, Type as Argon2Type
    _ARGON2_AVAILABLE = True
except Exception:
    hash_secret_raw = None
    Argon2Type = None
    _ARGON2_AVAILABLE = False


class VaultAuthenticator:
    """
    Isolated master passphrase authenticator and key derivation manager.
    Uses versioned KDF metadata:
    - v2.0 (default): Argon2id (64 MiB memory, time_cost=3, parallelism=4, 32-byte key)
    - v1.0 (legacy read-only compatibility): PBKDF2-HMAC-SHA256 (stored iterations)
    Maintains derived encryption keys strictly in memory during active authentication.
    """

    ITERATIONS = 600_000  # Fallback PBKDF2 floor (legacy v1.0 reads stored iterations)
    LEGACY_DEFAULT_ITERATIONS = 100_000
    KEY_LENGTH_BYTES = 32  # 256-bit symmetric key

    ARGON2_TIME_COST = 3
    ARGON2_MEMORY_COST = 65536  # 64 MiB (appropriate for Windows desktop)
    ARGON2_PARALLELISM = 4
    KDF_VERSION_CURRENT = "2.0"
    KDF_NAME_ARGON2ID = "argon2id"
    KDF_NAME_PBKDF2 = "pbkdf2_hmac_sha256"

    def __init__(self, verifier_file: Optional[str] = None):
        if verifier_file is None:
            base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "secure_vault"))
            os.makedirs(base_dir, exist_ok=True)
            self.verifier_file = os.path.join(base_dir, "vault_verifier.json")
        else:
            self.verifier_file = os.path.abspath(verifier_file)
            os.makedirs(os.path.dirname(self.verifier_file), exist_ok=True)

        self._active_key: Optional[bytes] = None
        self._is_authenticated: bool = False
        self._failed_attempts: int = 0
        self._locked_until: float = 0.0
        self._lockout_file = f"{self.verifier_file}.lockout"
        self._lockout_lock = threading.Lock()
        self._verify_lock = threading.Lock()
        self._cached_verifier: Optional[Dict[str, Any]] = None
        self._setup_lock = threading.Lock()
        self._load_verifier()
        self._load_lockout_state()

    def is_locked_out(self) -> Tuple[bool, float]:
        """ Returns (is_locked_out, remaining_seconds) """
        with self._lockout_lock:
            now = time.time()
            if now < self._locked_until:
                return True, max(0.0, self._locked_until - now)
            return False, 0.0

    def _load_lockout_state(self):
        if not os.path.exists(self._lockout_file):
            return
        try:
            with open(self._lockout_file, "r", encoding="utf-8") as f:
                state = json.load(f)
            attempts = state["failed_attempts"]
            locked_until = state["locked_until"]
            if (
                type(attempts) is not int
                or attempts < 0
                or not isinstance(locked_until, (int, float))
                or not math.isfinite(locked_until)
            ):
                raise ValueError("Invalid lockout state.")
            self._failed_attempts = attempts
            self._locked_until = float(locked_until)
        except Exception:
            self._failed_attempts = 10
            self._locked_until = time.time() + 300.0

    def _save_lockout_state(self):
        temp_file = os.path.join(
            os.path.dirname(self._lockout_file),
            f"tmp_lockout_{secrets.token_hex(6)}.json",
        )
        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "failed_attempts": self._failed_attempts,
                        "locked_until": self._locked_until,
                    },
                    f,
                )
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_file, self._lockout_file)
        finally:
            if os.path.exists(temp_file):
                os.unlink(temp_file)

    def _register_failed_attempt(self):
        """ Increments failed attempts and applies progressive lockout timers """
        with self._lockout_lock:
            self._failed_attempts += 1
            now = time.time()
            if self._failed_attempts >= 10:
                self._locked_until = now + 300.0
            elif self._failed_attempts >= 5:
                self._locked_until = now + 30.0
            elif self._failed_attempts >= 3:
                self._locked_until = now + 5.0
            self._save_lockout_state()

    def _reset_failed_attempts(self):
        """ Clears failed attempt counters upon successful authentication """
        with self._lockout_lock:
            self._failed_attempts = 0
            self._locked_until = 0.0
            self._save_lockout_state()

    def reset_lockout_for_tests(self):
        """ Resets lockout state strictly for automated test suites """
        self._reset_failed_attempts()

    def _load_verifier(self):
        """ Loads cached verifier record from disk if present """
        if os.path.exists(self.verifier_file):
            try:
                with open(self.verifier_file, "r", encoding="utf-8") as f:
                    self._cached_verifier = json.load(f)
            except Exception:
                self._cached_verifier = None

    def _save_verifier(self, verifier_dict: Dict[str, Any]) -> bool:
        """Creates the verifier once; never replaces an existing vault verifier."""
        temp_file = None
        try:
            dir_name = os.path.dirname(self.verifier_file)
            temp_file = os.path.join(dir_name, f"tmp_verifier_{secrets.token_hex(6)}.json")
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(verifier_dict, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.link(temp_file, self.verifier_file)
            self._cached_verifier = verifier_dict
            return True
        except Exception:
            return False
        finally:
            if temp_file and os.path.exists(temp_file):
                try:
                    os.unlink(temp_file)
                except OSError:
                    pass

    def _replace_verifier(self, verifier_dict: Dict[str, Any]) -> bool:
        """Atomically updates verifier data only after existing-credential verification."""
        temp_file = None
        try:
            dir_name = os.path.dirname(self.verifier_file)
            temp_file = os.path.join(dir_name, f"tmp_verifier_{secrets.token_hex(6)}.json")
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(verifier_dict, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_file, self.verifier_file)
            self._cached_verifier = verifier_dict
            return True
        except Exception:
            return False
        finally:
            if temp_file and os.path.exists(temp_file):
                try:
                    os.unlink(temp_file)
                except OSError:
                    pass

    def is_setup(self) -> bool:
        """ Returns True if a master passphrase verifier is already configured """
        return self._cached_verifier is not None and "verifier_hash" in self._cached_verifier

    def get_kdf_metadata(self) -> Dict[str, Any]:
        """ Returns non-secret KDF metadata for the currently loaded verifier """
        if not self._cached_verifier:
            return {"version": None, "kdf": None, "params": {}}
        return {
            "version": str(self._cached_verifier.get("version", "1.0")),
            "kdf": str(self._cached_verifier.get("kdf", self.KDF_NAME_PBKDF2)),
            "params": dict(self._cached_verifier.get("kdf_params") or (
                {"iterations": int(self._cached_verifier.get("iterations", self.LEGACY_DEFAULT_ITERATIONS))}
            )),
        }

    def needs_kdf_upgrade(self) -> bool:
        """ Returns True if stored verifier uses a legacy KDF and should be migrated to Argon2id """
        if not self.is_setup() or not _ARGON2_AVAILABLE:
            return False
        kdf_name = str(self._cached_verifier.get("kdf", self.KDF_NAME_PBKDF2)).lower()
        return kdf_name != self.KDF_NAME_ARGON2ID

    def _current_kdf_spec(self) -> Tuple[str, str, Dict[str, Any]]:
        """ Returns (version, kdf_name, params_dict) for newly created verifiers """
        if _ARGON2_AVAILABLE:
            return (
                self.KDF_VERSION_CURRENT,
                self.KDF_NAME_ARGON2ID,
                {
                    "time_cost": self.ARGON2_TIME_COST,
                    "memory_cost": self.ARGON2_MEMORY_COST,
                    "parallelism": self.ARGON2_PARALLELISM,
                    "hash_len": self.KEY_LENGTH_BYTES,
                },
            )
        return (
            "1.1",
            self.KDF_NAME_PBKDF2,
            {"iterations": self.ITERATIONS},
        )

    def _derive_key_with_spec(
        self,
        passphrase: str,
        salt: bytes,
        kdf_name: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> bytes:
        """ Derives a 256-bit symmetric key using the specified KDF algorithm and parameters """
        algo = (kdf_name or self.KDF_NAME_PBKDF2).lower()
        p = params or {}
        if algo == self.KDF_NAME_ARGON2ID:
            if not _ARGON2_AVAILABLE:
                raise RuntimeError("Argon2id support (argon2-cffi) is required to unlock this vault.")
            time_cost = max(1, int(p.get("time_cost", self.ARGON2_TIME_COST)))
            memory_cost = max(8192, int(p.get("memory_cost", self.ARGON2_MEMORY_COST)))
            parallelism = max(1, int(p.get("parallelism", self.ARGON2_PARALLELISM)))
            hash_len = int(p.get("hash_len", self.KEY_LENGTH_BYTES))
            if hash_len != self.KEY_LENGTH_BYTES:
                raise ValueError("Unsupported derived key length.")
            return hash_secret_raw(
                secret=passphrase.encode("utf-8"),
                salt=salt,
                time_cost=time_cost,
                memory_cost=memory_cost,
                parallelism=parallelism,
                hash_len=hash_len,
                type=Argon2Type.ID,
            )
        elif algo == self.KDF_NAME_PBKDF2:
            iterations = max(1000, int(p.get("iterations", self.LEGACY_DEFAULT_ITERATIONS)))
            kdf = PBKDF2HMAC(
                algorithm=hashes.SHA256(),
                length=self.KEY_LENGTH_BYTES,
                salt=salt,
                iterations=iterations,
            )
            return kdf.derive(passphrase.encode("utf-8"))
        raise ValueError(f"Unsupported vault KDF algorithm: {algo}")

    def _derive_key(self, passphrase: str, salt: bytes, verifier_record: Optional[Dict[str, Any]] = None) -> bytes:
        """
        Derives a 256-bit symmetric encryption key.
        If verifier_record is supplied, honors its stored algorithm and parameters.
        Otherwise uses the current default KDF (Argon2id when available).
        """
        if verifier_record is not None:
            kdf_name = str(verifier_record.get("kdf", self.KDF_NAME_PBKDF2))
            params = verifier_record.get("kdf_params") or {
                "iterations": int(verifier_record.get("iterations", self.LEGACY_DEFAULT_ITERATIONS))
            }
            return self._derive_key_with_spec(passphrase, salt, kdf_name, params)
        _, kdf_name, params = self._current_kdf_spec()
        return self._derive_key_with_spec(passphrase, salt, kdf_name, params)

    def build_verifier_record(self, passphrase: str, *, updated: bool = False) -> Tuple[Dict[str, Any], bytes]:
        """
        Builds a versioned verifier record and returns (record_dict, derived_key)
        without modifying disk state. Used for atomic KDF and password migrations.
        """
        clean_passphrase = passphrase.strip()
        version, kdf_name, params = self._current_kdf_spec()
        salt = secrets.token_bytes(16)
        derived_key = self._derive_key_with_spec(clean_passphrase, salt, kdf_name, params)
        verifier_hash = self._compute_verifier_hash(derived_key, salt)
        ts_field = "updated_at" if updated else "created_at"
        record: Dict[str, Any] = {
            "version": version,
            "kdf": kdf_name,
            "kdf_params": params,
            "salt_hex": salt.hex(),
            "verifier_hash": verifier_hash,
            ts_field: time.time(),
        }
        if kdf_name == self.KDF_NAME_PBKDF2 and "iterations" in params:
            record["iterations"] = params["iterations"]
        return record, derived_key

    def _compute_verifier_hash(self, derived_key: bytes, salt: bytes) -> str:
        """ Computes a verification tag from the derived key for zero-knowledge auth check """
        tag = hashlib.sha256(derived_key + salt + b"SG-CUBE-VAULT-VERIFIER").hexdigest()
        return tag

    def setup(self, passphrase: str) -> Tuple[bool, Optional[bytes]]:
        """
        Configures initial master passphrase using current versioned KDF (Argon2id).
        Returns (success, derived_key). Never overwrites an existing verifier.
        """
        if not passphrase or len(passphrase.strip()) < 4:
            return False, None

        with self._setup_lock:
            if self.is_setup() or os.path.exists(self.verifier_file):
                return False, None

            record, derived_key = self.build_verifier_record(passphrase, updated=False)

            if self._save_verifier(record):
                self._active_key = derived_key
                self._is_authenticated = True
                return True, derived_key

            return False, None

    def verify(self, passphrase: str) -> Tuple[bool, Optional[bytes]]:
        """
        Verifies the master passphrase against the stored verifier using constant-time comparison.
        If valid, retains derived key in-memory and returns (True, derived_key).
        """
        with self._verify_lock:
            return self._verify_serialized(passphrase)

    def _verify_serialized(self, passphrase: str) -> Tuple[bool, Optional[bytes]]:
        locked, _ = self.is_locked_out()
        if locked:
            return False, None

        if not isinstance(passphrase, str) or not passphrase.strip() or not self.is_setup():
            self._register_failed_attempt()
            return False, None

        try:
            salt = bytes.fromhex(self._cached_verifier["salt_hex"])
            expected_hash = self._cached_verifier["verifier_hash"]
        except Exception:
            return False, None

        clean_passphrase = passphrase.strip()
        from ..security_manager import get_candidate_forms
        candidates = get_candidate_forms(clean_passphrase)
        if clean_passphrase not in candidates:
            candidates.insert(0, clean_passphrase)

        for cand in candidates:
            candidate_key = self._derive_key(cand, salt, verifier_record=self._cached_verifier)
            candidate_hash = self._compute_verifier_hash(candidate_key, salt)
            if hmac.compare_digest(expected_hash, candidate_hash):
                self._active_key = candidate_key
                self._is_authenticated = True
                self._reset_failed_attempts()
                return True, candidate_key

        self._register_failed_attempt()
        return False, None

    def get_active_key(self) -> Optional[bytes]:
        """ Returns the currently active 256-bit symmetric encryption key if authenticated """
        if self._is_authenticated and self._active_key is not None:
            return self._active_key
        return None

    def is_authenticated(self) -> bool:
        """ Returns True if the vault is currently unlocked in memory """
        return self._is_authenticated and self._active_key is not None

    def lock(self):
        """ Clears in-memory keys and wipes authentication state """
        self._active_key = None
        self._is_authenticated = False

    def change_credential(self, old_passphrase: str, new_passphrase: str) -> Tuple[bool, Optional[bytes]]:
        """
        Verifies old passphrase and establishes new master passphrase with current KDF (Argon2id).
        Returns (success, new_derived_key).
        """
        verified, _ = self.verify(old_passphrase)
        if not verified:
            return False, None

        if not new_passphrase or len(new_passphrase.strip()) < 4:
            return False, None

        record, new_key = self.build_verifier_record(new_passphrase, updated=True)

        if self._replace_verifier(record):
            self._active_key = new_key
            self._is_authenticated = True
            return True, new_key

        return False, None
