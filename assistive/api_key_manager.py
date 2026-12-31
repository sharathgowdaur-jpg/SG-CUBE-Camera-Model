import os
import sys
import json
import time
import base64
import secrets
import google.genai as genai
from typing import Optional, Tuple, List, Dict

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_PREF_DIR = os.path.join(PROJECT_ROOT, "data", "user_preferences")

def _resolve_pref_dir(pref_dir: Optional[str] = None) -> str:
    if pref_dir and pref_dir not in ("data/user_preferences", "user_preferences", "data"):
        return os.path.abspath(pref_dir)
    env_dir = os.getenv("SGCUBE_USER_DATA")
    if env_dir:
        p = os.path.join(os.path.abspath(env_dir), "user_preferences")
        os.makedirs(p, exist_ok=True)
        return p
    if os.name == 'nt':
        local_appdata = os.getenv("LOCALAPPDATA")
        if local_appdata:
            p2 = os.path.join(local_appdata, "Programs", "SG-CUBE", "data", "user_preferences")
            if os.path.exists(os.path.join(p2, "multi_api_credentials.dat")):
                return p2
            p1 = os.path.join(local_appdata, "SG CUBE", "data", "user_preferences")
            if os.path.exists(os.path.join(p1, "multi_api_credentials.dat")):
                return p1
            if os.path.exists(os.path.join(local_appdata, "Programs", "SG-CUBE", "data")):
                os.makedirs(p2, exist_ok=True)
                return p2
            if os.path.exists(os.path.join(local_appdata, "SG CUBE", "data")):
                os.makedirs(p1, exist_ok=True)
                return p1
    return DEFAULT_PREF_DIR

# Stored credentials carry the scheme that produced them, so a file written by an
# older build (plain base64, no prefix) still loads and is upgraded in place.
_DPAPI_PREFIX = "dpapi:"

# Extra entropy binds a blob to this application: a DPAPI blob produced by some
# other program running as the same user cannot be swapped into the .dat file.
_DPAPI_ENTROPY = b"SG-CUBE::multi_api_credentials::v2"

def _dpapi_available() -> bool:
    """ True when Windows DPAPI can be used to encrypt credentials """
    if os.name != "nt":
        return False
    try:
        import win32crypt  # noqa: F401
    except Exception:
        return False
    return True

def _obfuscate(text: str) -> str:
    """
    Encrypts a credential for storage.

    On Windows this is DPAPI (CryptProtectData), which ties the ciphertext to the
    logged-in Windows account: copying multi_api_credentials.dat to another user or
    machine yields nothing. Never persist new credentials if DPAPI is unavailable.
    """
    if not text:
        return ""

    if not _dpapi_available():
        raise RuntimeError("Secure API-key storage is unavailable.")
    try:
        import win32crypt
        blob = win32crypt.CryptProtectData(
            text.encode("utf-8"), "SG CUBE API key", _DPAPI_ENTROPY, None, None, 0
        )
        return _DPAPI_PREFIX + base64.b64encode(blob).decode("utf-8")
    except Exception as exc:
        raise RuntimeError("Secure API-key encryption failed.") from exc

def _deobfuscate(encoded: str) -> str:
    """ Reads a stored credential written by either scheme """
    if not encoded:
        return ""

    if encoded.startswith(_DPAPI_PREFIX):
        try:
            import win32crypt
            raw = base64.b64decode(encoded[len(_DPAPI_PREFIX):].encode("utf-8"))
            _, plain = win32crypt.CryptUnprotectData(raw, _DPAPI_ENTROPY, None, None, 0)
            return plain.decode("utf-8")
        except Exception:
            # Different Windows account, different machine, or a corrupt blob. The
            # key is unrecoverable here by design — the user re-enters it in Settings.
            return ""

    try:
        return base64.b64decode(encoded.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""

class APIKeyManager:
    """
    Secure Desktop Multi-API-Key Manager for Gemini Live AI.
    Supports up to 3 Gemini API keys with priority ordering, automatic failover,
    temporary failure cooldown, masked representations, and isolated connection testing.
    """

    def __init__(self, pref_dir: str = None):
        self.pref_dir = _resolve_pref_dir(pref_dir)
        os.makedirs(self.pref_dir, exist_ok=True)
        self.cred_file = os.path.join(self.pref_dir, "multi_api_credentials.dat")
        self.legacy_file = os.path.join(self.pref_dir, "api_credential.dat")

        self.keys: Dict[int, str] = {1: "", 2: "", 3: ""}
        self.priority: List[int] = [1, 2, 3]
        self.active_key_num: Optional[int] = None
        self.key_cooldowns: Dict[int, float] = {}  # key_num -> expiry_timestamp
        self.cooldown_duration: float = 60.0       # 60s cooldown for failed keys

        self.load_all_credentials()

    def _secure_retire_file(self, filepath: str) -> bool:
        """ Overwrites a legacy plaintext/base64 credential file before removing it """
        if not filepath or not os.path.isfile(filepath):
            return False
        try:
            size = max(1, os.path.getsize(filepath))
            with open(filepath, "r+b") as f:
                f.write(b"\x00" * size)
                f.flush()
                os.fsync(f.fileno())
        except Exception:
            pass
        try:
            os.unlink(filepath)
            return True
        except Exception:
            return False

    def _verify_saved_credentials_file(self, expected_keys: Dict[int, str]) -> bool:
        """ Verifies that the saved DPAPI credential file can be read and decrypted cleanly """
        try:
            with open(self.cred_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            keys_data = data.get("keys", {})
            for k_num in (1, 2, 3):
                expected = expected_keys.get(k_num, "")
                stored = keys_data.get(str(k_num), "")
                if expected:
                    if not stored or not stored.startswith(_DPAPI_PREFIX):
                        return False
                    if _deobfuscate(stored) != expected:
                        return False
            return True
        except Exception:
            return False

    def load_all_credentials(self):
        """ Loads all saved API keys and priority settings securely from disk """
        self.migration_required = False
        self.migration_error = ""
        if os.path.exists(self.cred_file):
            needs_upgrade = False
            all_recovered = True
            try:
                with open(self.cred_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    keys_data = data.get("keys", {})
                    for k_str, val in keys_data.items():
                        try:
                            k_num = int(k_str)
                            if k_num in (1, 2, 3):
                                decoded = _deobfuscate(val)
                                if val and not val.startswith(_DPAPI_PREFIX):
                                    needs_upgrade = True
                                if val and not decoded:
                                    all_recovered = False
                                self.keys[k_num] = decoded
                        except Exception:
                            all_recovered = False

                    prio_data = data.get("priority", [1, 2, 3])
                    if isinstance(prio_data, list) and all(p in (1, 2, 3) for p in prio_data):
                        self.priority = prio_data
            except Exception:
                print("[API-KEY-ERROR] Unable to load saved API-key settings.")

            # One-time atomic upgrade of a legacy base64 file. Only runs when every
            # stored value decoded cleanly AND DPAPI is available; verifies decryption
            # round-trip before retiring legacy state.
            if needs_upgrade:
                if all_recovered and any(self.keys.values()) and _dpapi_available():
                    expected_snapshot = dict(self.keys)
                    if self._migrate_dict_to_dpapi(expected_snapshot, self.priority):
                        print("[API-KEY] Stored credentials migrated to DPAPI encryption.")
                    else:
                        self.migration_required = True
                        self.migration_error = "Legacy API-key migration failed; original file preserved."
                        print("[API-KEY-ERROR] Legacy credential migration failed; please re-enter API keys in Settings.")
                elif not _dpapi_available():
                    # Do NOT keep legacy reversible credentials silently active without DPAPI.
                    self.keys = {1: "", 2: "", 3: ""}
                    self.migration_required = True
                    self.migration_error = "Windows DPAPI is unavailable; please re-enter your API key on a supported Windows system."
                    print("[API-KEY-WARN] Secure DPAPI storage unavailable; legacy credential migration skipped.")

        # Migration / fallback to single legacy key or environment variable
        if not any(self.keys.values()) and not self.migration_required:
            env_key = os.getenv("GEMINI_API_KEY")
            if env_key and not env_key.startswith("your_key") and len(env_key.strip()) > 10:
                self.keys[1] = env_key.strip()
            elif os.path.exists(self.legacy_file):
                try:
                    with open(self.legacy_file, "r", encoding="utf-8") as f:
                        raw_legacy = f.read().strip()
                    key = _deobfuscate(raw_legacy)
                    if key and len(key) > 10:
                        if _dpapi_available():
                            migrated = {1: key, 2: "", 3: ""}
                            if self._migrate_dict_to_dpapi(migrated, self.priority):
                                self.keys[1] = key
                                self._secure_retire_file(self.legacy_file)
                                print("[API-KEY] Legacy credential file migrated to DPAPI and retired.")
                            else:
                                self.migration_required = True
                                self.migration_error = "Legacy credential migration failed; original file preserved."
                        else:
                            self.migration_required = True
                            self.migration_error = "Windows DPAPI is unavailable; please re-enter your API key."
                except Exception:
                    self.migration_required = True
                    self.migration_error = "Unable to read legacy API-key file."

    def _migrate_dict_to_dpapi(self, keys_map: Dict[int, str], priority_list: List[int]) -> bool:
        """
        Atomically encrypts keys_map with DPAPI to a temp file, verifies round-trip
        decryption on the temp file, and only then replaces self.cred_file.
        """
        temp_file = None
        try:
            encrypted_keys = {str(k): _obfuscate(v) for k, v in keys_map.items()}
            # Verify every non-empty value uses DPAPI and round-trips identically
            for k, orig in keys_map.items():
                enc = encrypted_keys[str(k)]
                if orig:
                    if not enc.startswith(_DPAPI_PREFIX):
                        return False
                    if _deobfuscate(enc) != orig:
                        return False

            data = {"keys": encrypted_keys, "priority": priority_list}
            temp_file = os.path.join(self.pref_dir, f"tmp_migrate_{secrets.token_hex(6)}.dat")
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_file, self.cred_file)
            return self._verify_saved_credentials_file(keys_map)
        except Exception:
            return False
        finally:
            if temp_file and os.path.exists(temp_file):
                try:
                    os.unlink(temp_file)
                except OSError:
                    pass

    def save_all_credentials(self) -> bool:
        """ Saves all keys and priority settings obfuscated to disk """
        temp_file = None
        try:
            data = {
                "keys": {str(k): _obfuscate(v) for k, v in self.keys.items()},
                "priority": self.priority
            }
            temp_file = os.path.join(self.pref_dir, f"tmp_credentials_{secrets.token_hex(6)}.dat")
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_file, self.cred_file)
            print("[API-KEY] Secure API-key settings saved.")
            return True
        except Exception:
            print("[API-KEY-ERROR] Secure API-key settings could not be saved.")
            return False
        finally:
            if temp_file and os.path.exists(temp_file):
                try:
                    os.unlink(temp_file)
                except OSError:
                    pass

    def set_key(self, key_num: int, api_key: str) -> bool:
        """ Sets a specific API key (1, 2, or 3) and persists to disk """
        if key_num not in (1, 2, 3):
            return False
        clean_key = api_key.strip() if api_key else ""
        previous_key = self.keys[key_num]
        previous_cooldown = self.key_cooldowns.get(key_num)
        self.keys[key_num] = clean_key
        # Clear any cooldown on key update
        if key_num in self.key_cooldowns:
            del self.key_cooldowns[key_num]
        if self.save_all_credentials():
            return True
        self.keys[key_num] = previous_key
        if previous_cooldown is not None:
            self.key_cooldowns[key_num] = previous_cooldown
        return False

    def clear_key(self, key_num: int) -> bool:
        """ Clears a specific key slot (1, 2, or 3) """
        if key_num in (1, 2, 3):
            previous_key = self.keys[key_num]
            previous_cooldown = self.key_cooldowns.get(key_num)
            previous_active_key_num = self.active_key_num
            self.keys[key_num] = ""
            if key_num in self.key_cooldowns:
                del self.key_cooldowns[key_num]
            if self.active_key_num == key_num:
                self.active_key_num = None
            if self.save_all_credentials():
                return True
            self.keys[key_num] = previous_key
            if previous_cooldown is not None:
                self.key_cooldowns[key_num] = previous_cooldown
            self.active_key_num = previous_active_key_num
            return False
        return False

    def set_priority(self, new_priority: List[int]) -> bool:
        """ Updates key priority order (e.g. [2, 1, 3]) """
        if isinstance(new_priority, list) and set(new_priority) == {1, 2, 3}:
            previous_priority = self.priority
            self.priority = new_priority
            if self.save_all_credentials():
                return True
            self.priority = previous_priority
        return False

    def get_masked_key(self, key_num: int = 1) -> str:
        """ Returns safe masked key representation (e.g. '••••••••••••a1b2') """
        key = self.keys.get(key_num, "")
        if not key:
            return "Not Configured"
        if len(key) <= 8:
            return "••••••••"
        return f"••••••••••••{key[-4:]}"

    def get_active_key_label(self) -> str:
        """ Returns safe active key indicator string (e.g. 'Gemini • Key 1') """
        if self.active_key_num in (1, 2, 3) and self.keys.get(self.active_key_num):
            return f"Gemini • Key {self.active_key_num}"
        return "Gemini Disconnected"

    def classify_failure(self, error: Optional[Exception] = None) -> Tuple[str, float]:
        """
        Classifies an API exception into specific failure categories and assigns appropriate cooldown.
        Categories:
        0. Local Python Programming Errors -> 0s cooldown, NEVER mark keys failed or failover!
        1. Invalid Key / Auth Failure -> Long cooldown (30 days / user re-entry required)
        2. Daily Quota Exhaustion -> 24 hours (86400s)
        3. Rate Limit / 429 -> 60s or parsed Retry-After
        4. Server-Side Temporary (500/502/503/504) -> 30s
        5. Network / Connectivity Drop -> 15s
        """
        if error is None:
            return "GENERIC_ERROR", self.cooldown_duration

        # 0. Local Python Programming Errors / Application Bugs
        # NEVER penalize or failover API keys due to local code bugs!
        if isinstance(error, (NameError, TypeError, AttributeError, SyntaxError, ImportError, KeyError, IndexError, UnboundLocalError, ValueError)):
            err_module = getattr(type(error), "__module__", "")
            if err_module == "builtins":
                return "LOCAL_APP_ERROR", 0.0

        err_str = str(error).lower()
        if any(k in err_str for k in ["name '", "not defined", "attributeerror", "typeerror", "cannot import name"]):
            return "LOCAL_APP_ERROR", 0.0

        # 1. Invalid Key / Authentication & Permission Errors
        if any(k in err_str for k in ["api_key_invalid", "api key not valid", "invalid api key", "permission_denied", "unauthenticated", "invalid_argument"]):
            return "INVALID_KEY", 86400.0 * 30

        # 2. Daily Quota Exhaustion
        if "daily" in err_str or "perday" in err_str or "day_limit" in err_str:
            return "DAILY_QUOTA_EXHAUSTED", 86400.0

        # 3. Rate Limit / 429 Too Many Requests
        if "429" in err_str or "resource_exhausted" in err_str or "rate" in err_str:
            import re
            match = re.search(r"retry[ -_]?after[:\s]+(\d+)", err_str)
            if match:
                return "RATE_LIMIT", max(float(match.group(1)), 5.0)
            return "RATE_LIMIT", 60.0

        # 4. Server-Side Temporary Errors
        if any(k in err_str for k in ["500", "502", "503", "504", "unavailable", "internal", "bad gateway"]):
            return "SERVER_ERROR", 30.0

        # 5. Network / Connectivity Errors
        if any(k in err_str for k in ["connect", "network", "timeout", "resolution", "connectionclosed", "socket"]):
            return "NETWORK_ERROR", 15.0

        return "GENERIC_ERROR", self.cooldown_duration

    def mark_key_failed(self, key_num: int, error: Optional[Exception] = None, duration: Optional[float] = None):
        """ Temporarily or permanently marks a failed key as unavailable based on error classification """
        if key_num in (1, 2, 3):
            if duration is not None:
                cd = duration
                reason = "EXPLICIT"
            elif error is not None:
                reason, cd = self.classify_failure(error)
            else:
                reason = "GENERIC"
                cd = self.cooldown_duration

            if reason == "LOCAL_APP_ERROR":
                print(f"[API-KEY-FAILOVER] Key {key_num} NOT marked unavailable (LOCAL_APP_ERROR: local code exception, key remains valid).")
                return

            self.key_cooldowns[key_num] = time.time() + cd
            print(f"[API-KEY-FAILOVER] Key {key_num} marked unavailable ({reason}, cooldown {cd:.0f}s).")
            if self.active_key_num == key_num:
                self.active_key_num = None

    def get_active_key(self) -> Optional[Tuple[int, str]]:
        """
        Returns currently active (key_num, key_value) in priority order,
        excluding keys under active cooldown.
        """
        now = time.time()
        # Clean expired cooldowns
        expired = [k for k, exp in self.key_cooldowns.items() if now >= exp]
        for k in expired:
            del self.key_cooldowns[k]

        # 1. Return current active key if still valid
        if self.active_key_num and self.keys.get(self.active_key_num) and (self.active_key_num not in self.key_cooldowns):
            return self.active_key_num, self.keys[self.active_key_num]

        # 2. Iterate through priority order for next available key
        for k_num in self.priority:
            k_val = self.keys.get(k_num, "").strip()
            if k_val and len(k_val) > 10 and k_num not in self.key_cooldowns:
                self.active_key_num = k_num
                os.environ["GEMINI_API_KEY"] = k_val
                print(f"[API-KEY] Activated Gemini Key {k_num}")
                return k_num, k_val

        self.active_key_num = None
        return None

    def get_next_failover_key(self, current_failed_num: int, error: Optional[Exception] = None) -> Optional[Tuple[int, str]]:
        """ Marks current key as failed with error classification and returns next available key in priority order """
        if error is not None:
            reason, _ = self.classify_failure(error)
            if reason == "LOCAL_APP_ERROR":
                print(f"[API-KEY-FAILOVER] Suppressed failover for Key {current_failed_num}: error '{type(error).__name__}: {error}' is a local application issue, not an API key issue.")
                return None
        self.mark_key_failed(current_failed_num, error=error)
        return self.get_active_key()

    def get_active_api_key(self) -> str:
        """ Returns the active API key string or empty string """
        key_tuple = self.get_active_key()
        if key_tuple:
            return key_tuple[1]
        return ""

    def load_api_key(self) -> str:
        """ Loads and returns primary active API key """
        return self.get_active_api_key()

    def test_connection(self, api_key: str) -> Tuple[bool, str]:
        """ Tests an individual Gemini API key using isolated test query without modifying active production key """
        if not api_key or not api_key.strip():
            return False, "API key cannot be empty."

        clean_key = api_key.strip()
        if len(clean_key) < 15 or clean_key.startswith("your_key"):
            return False, "The API key format is invalid."

        try:
            client = genai.Client(api_key=clean_key)
            models_pager = client.models.list(config={"page_size": 1})
            _ = next(iter(models_pager), None)
            print("[API-KEY] Connection test successful. Key validated with Gemini server.")
            try:
                from assistive.api_usage_tracker import get_usage_tracker
                get_usage_tracker().record_request(success=True)
            except Exception:
                pass
            return True, "Connection successful. Gemini API key is valid."
        except Exception as e:
            try:
                from assistive.api_usage_tracker import get_usage_tracker
                get_usage_tracker().record_request(success=False, error=str(e))
            except Exception:
                pass
            err_msg = str(e).lower()
            if "connect" in err_msg or "network" in err_msg or "resolution" in err_msg or "timeout" in err_msg:
                return False, "Could not reach Gemini server. Please check your network connection."
            else:
                return False, f"The API key could not be verified. Invalid key."

    # Backwards compatibility methods
    def load_api_key(self) -> Optional[str]:
        res = self.get_active_key()
        return res[1] if res else None

    def save_api_key(self, api_key: str) -> bool:
        return self.set_key(1, api_key)

    def remove_api_key(self) -> bool:
        return self.clear_key(1)
