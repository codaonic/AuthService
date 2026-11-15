import json
import os
import time
import uuid
from functools import lru_cache
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from joserfc.jwk import KeySet, RSAKey

from app.config import get_settings

CURRENT_FILE = "current.json"


class KeyManager:
    def __init__(self, key_dir: str):
        self.key_dir = Path(key_dir)
        self.key_dir.mkdir(parents=True, exist_ok=True)
        # A key file never changes once written, so each is read and parsed
        # once. The directory listing and current.json are still checked per
        # call, so a rotation (e.g. from the CLI, another process) is picked
        # up right away.
        self._keys: dict[str, RSAKey] = {}
        self._jwks: tuple[frozenset[str], dict, KeySet] | None = None

    def _current_path(self) -> Path:
        return self.key_dir / CURRENT_FILE

    def _key_path(self, kid: str) -> Path:
        return self.key_dir / f"{kid}.pem"

    def _list_kids(self) -> list[str]:
        return [p.stem for p in self.key_dir.glob("*.pem")]

    def generate_key(self, make_current: bool = True) -> str:
        kid = uuid.uuid4().hex
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        # Owner-only: anyone who can read this file can sign valid tokens.
        fd = os.open(self._key_path(kid), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        if make_current:
            state = self._state() if self._current_path().exists() else {}
            retired = dict(state.get("retired", {}))
            if state.get("kid"):
                retired[state["kid"]] = time.time()
            self._write_state({"kid": kid, "since": time.time(), "retired": retired})
        return kid

    def _state(self) -> dict:
        return json.loads(self._current_path().read_text())

    def _write_state(self, state: dict) -> None:
        tmp = self._current_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(self._current_path())

    def current_kid(self) -> str:
        if not self._current_path().exists():
            return self.generate_key(make_current=True)
        return self._state()["kid"]

    def rotate_if_due(self, max_age_seconds: float, retire_after_seconds: float) -> str | None:
        """Start a new key once the current one is `max_age_seconds` old, and
        delete keys retired more than `retire_after_seconds` ago (long enough
        for every token they signed to expire). Returns the new kid, if any."""
        current = self.current_kid()
        state = self._state()
        since = state.get("since") or self._key_path(current).stat().st_mtime
        new_kid = None
        if max_age_seconds > 0 and time.time() - since > max_age_seconds:
            new_kid = self.rotate()
            state = self._state()
        retired = dict(state.get("retired", {}))
        now = time.time()
        # Keys from before this was tracked count as retired from now.
        for kid in self._list_kids():
            if kid != state["kid"] and kid not in retired:
                retired[kid] = now
        for kid, at in list(retired.items()):
            if now - at > retire_after_seconds:
                self._key_path(kid).unlink(missing_ok=True)
                self._keys.pop(kid, None)
                del retired[kid]
        if retired != state.get("retired"):
            self._write_state({**state, "retired": retired})
        return new_kid

    def _load_private_pem(self, kid: str) -> bytes:
        return self._key_path(kid).read_bytes()

    def _key(self, kid: str) -> RSAKey:
        key = self._keys.get(kid)
        if key is None:
            key = self._keys[kid] = RSAKey.import_key(self._load_private_pem(kid))
        return key

    def signing_key(self) -> tuple[str, RSAKey]:
        kid = self.current_kid()
        return kid, self._key(kid)

    def _public(self) -> tuple[dict, KeySet]:
        self.current_kid()  # ensure at least one key exists
        kids = frozenset(self._list_kids())
        if self._jwks is None or self._jwks[0] != kids:
            keys = []
            for kid in sorted(kids):
                public_jwk = self._key(kid).as_dict(private=False)
                public_jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
                keys.append(public_jwk)
            jwks = {"keys": keys}
            self._jwks = (kids, jwks, KeySet.import_key_set(jwks))
        return self._jwks[1], self._jwks[2]

    def jwks(self) -> dict:
        return self._public()[0]

    def public_key_set(self) -> KeySet:
        """The public keys, ready to verify a token with."""
        return self._public()[1]

    def rotate(self) -> str:
        return self.generate_key(make_current=True)


@lru_cache
def get_key_manager() -> KeyManager:
    settings = get_settings()
    return KeyManager(settings.signing_key_dir)
