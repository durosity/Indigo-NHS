"""
Fernet-encrypted on-disk storage, same pattern as the AA Instructor / Sky
Mobile / FamilyLink token stores. Holds, per account device:
  session_<id>.enc  – NHS App session (cookies, CSRF headers, bearer token)
  login_<id>.enc    – saved NHS login email + password (optional)
  state_<id>.enc    – plugin bookkeeping (seen record IDs, calendar event IDs, reminder IDs)
"""
import json
import os

from cryptography.fernet import Fernet, InvalidToken


class SessionStore:
    def __init__(self, storage_dir, logger=None):
        self.logger = logger
        self.storage_dir = storage_dir
        os.makedirs(self.storage_dir, exist_ok=True)
        try:
            os.chmod(self.storage_dir, 0o700)
        except OSError:
            pass
        self.key_path = os.path.join(self.storage_dir, ".sessionkey")
        self._fernet = Fernet(self._load_or_create_key())

    def _load_or_create_key(self):
        if os.path.exists(self.key_path):
            with open(self.key_path, "rb") as f:
                return f.read()
        key = Fernet.generate_key()
        with open(self.key_path, "wb") as f:
            f.write(key)
        self._lock_down(self.key_path)
        return key

    @staticmethod
    def _lock_down(path):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _path(self, kind, dev_id):
        return os.path.join(self.storage_dir, f"{kind}_{dev_id}.enc")

    def save_blob(self, kind, dev_id, payload):
        path = self._path(kind, dev_id)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(self._fernet.encrypt(json.dumps(payload).encode("utf-8")))
        self._lock_down(tmp)
        os.replace(tmp, path)

    def load_blob(self, kind, dev_id):
        path = self._path(kind, dev_id)
        if not os.path.exists(path):
            return None
        try:
            with open(path, "rb") as f:
                return json.loads(self._fernet.decrypt(f.read()).decode("utf-8"))
        except (InvalidToken, ValueError) as exc:
            if self.logger:
                self.logger.error(f"Could not decrypt stored {kind} data: {exc}")
            return None

    def clear_blob(self, kind, dev_id):
        path = self._path(kind, dev_id)
        if os.path.exists(path):
            os.remove(path)

    # session helpers kept for readability in plugin.py
    def save(self, dev_id, payload):
        self.save_blob("session", dev_id, payload)

    def load(self, dev_id):
        return self.load_blob("session", dev_id)

    def clear(self, dev_id):
        for kind in ("session", "login", "state"):
            self.clear_blob(kind, dev_id)
