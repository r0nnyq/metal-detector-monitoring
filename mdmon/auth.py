"""Пользователи, пароли, входы и роли."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time

from .storage import Storage

ROLES = {"operator": "Оператор", "engineer": "Инженер", "admin": "Администратор"}
RANK = {"device": 0, "operator": 1, "engineer": 2, "admin": 3}
SESSION_HOURS = 12
MIN_PASSWORD = 10
_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P)
    return f"{salt.hex()}:{key.hex()}"


def check_password(password: str, stored: str) -> bool:
    salt, key = stored.split(":")
    got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=_N, r=_R, p=_P)
    return hmac.compare_digest(got.hex(), key)


_DUMMY = hash_password(secrets.token_hex(8))


class TooManyAttempts(RuntimeError):
    pass


class Auth:
    """В базе хранится только хеш метки входа, поэтому копия базы не даёт войти в систему."""

    def __init__(self, store: Storage, attempts: int = 5, pause: int = 60):
        self.store, self.attempts, self.pause = store, attempts, pause
        self._failed: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def login(self, login: str, password: str) -> str | None:
        now = time.time()
        with self._lock:
            count, since = self._failed.get(login, (0, now))
            if count >= self.attempts and now - since < self.pause:
                raise TooManyAttempts
            if count >= self.attempts:
                count = 0
            if len(self._failed) > 10_000:
                self._failed.clear()
            self._failed[login] = (count + 1, now)  # учитываем попытку до проверки, чтобы не обойти параллельно
        user = self.store.user(login)
        # Для неизвестного имени тоже считаем хеш: время ответа не выдаёт, есть ли такой пользователь.
        ok = check_password(password, user["password"] if user else _DUMMY)
        if not user or not ok or user["disabled"]:
            return None
        with self._lock:
            self._failed.pop(login, None)
        token = secrets.token_urlsafe(32)
        self.store.add_session(self._digest(token), user["id"], int(now), int(now) + SESSION_HOURS * 3600)
        return token

    def user(self, token: str) -> dict | None:
        return self.store.session_user(self._digest(token), int(time.time()))

    def logout(self, token: str) -> None:
        self.store.drop_session(self._digest(token))

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()
