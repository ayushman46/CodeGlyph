"""Authenticated encryption for GitHub OAuth tokens at rest."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterable

from cryptography.fernet import Fernet, InvalidToken


class TokenCryptoError(RuntimeError):
    """Raised when token encryption is not configured or data is invalid."""


_DERIVATION_CONTEXT = b"codebase-intel/github-token/v1:"
# "v1:" holds only the token; "v2:" also holds the user it belongs to, so a
# ciphertext copied into another user's row does not decrypt there.
_LEGACY_PREFIX = "v1:"
_OWNED_PREFIX = "v2:"
ENCRYPTED_PREFIXES = (_LEGACY_PREFIX, _OWNED_PREFIX)


def _fernet(key: str) -> Fernet:
    value = key.strip()
    if not value:
        raise TokenCryptoError("GitHub token encryption is not configured on the server.")
    try:
        return Fernet(value.encode("ascii"))
    except Exception:
        # Render secrets are often entered as ordinary random text rather
        # than as a 44-character Fernet key. Derive a deterministic Fernet
        # key for strong, stable secrets while preserving direct support for
        # existing Fernet keys. The secret must remain unchanged across
        # deploys or previously encrypted tokens cannot be decrypted.
        if len(value) < 32:
            raise TokenCryptoError(
                "GitHub token encryption key must be a valid Fernet key or a stable secret of at least 32 characters."
            )
        derived = base64.urlsafe_b64encode(
            hashlib.sha256(_DERIVATION_CONTEXT + value.encode("utf-8")).digest()
        )
        return Fernet(derived)


def assert_token_key_usable(key: str) -> None:
    """Raise TokenCryptoError when ``key`` cannot encrypt tokens."""
    _fernet(key)


def encrypt_token(token: str, key: str, *, user_id: str | None = None) -> str:
    """Encrypt a token for storage, bound to its owner when ``user_id`` is given.

    Stored rows always pass ``user_id``; without it the older unbound "v1:"
    format is written.
    """
    if not token or len(token) > 4096:
        raise TokenCryptoError("GitHub token is invalid.")
    if user_id is not None:
        payload = json.dumps({"u": str(user_id), "t": token}, separators=(",", ":"))
        return _OWNED_PREFIX + _fernet(key).encrypt(payload.encode("utf-8")).decode("ascii")
    return _LEGACY_PREFIX + _fernet(key).encrypt(token.encode("utf-8")).decode("ascii")


def _decrypt_with(fernet: Fernet, value: str, user_id: str | None) -> str:
    plain = fernet.decrypt(value[3:].encode("ascii"), ttl=None).decode("utf-8")
    if value.startswith(_LEGACY_PREFIX):
        return plain
    payload = json.loads(plain)
    # Fail closed: a caller that does not say whose row this is gets nothing.
    if not isinstance(payload, dict) or user_id is None or payload.get("u") != str(user_id):
        raise TokenCryptoError("Stored GitHub credentials belong to a different account. Reconnect GitHub.")
    return str(payload.get("t") or "")


def open_stored_token(
    value: str, key: str, *, user_id: str | None = None, previous_keys: Iterable[str] = ()
) -> tuple[str, bool]:
    """Decrypt a stored value; also say whether it should be written again.

    The second item is True for a value in the older format or one that only a
    previous key could open.
    """
    if not value.startswith(ENCRYPTED_PREFIXES):
        raise TokenCryptoError("Stored GitHub credentials need to be reconnected.")
    candidates = [_fernet(key)]
    for previous in previous_keys:
        try:
            candidates.append(_fernet(previous))
        except TokenCryptoError:
            # A bad old value must not break tokens under the current key.
            continue
    failure: Exception | None = None
    for index, fernet in enumerate(candidates):
        try:
            token = _decrypt_with(fernet, value, user_id)
        except (InvalidToken, ValueError) as error:
            failure = error
            continue
        if not token:
            raise TokenCryptoError("Stored GitHub credentials are invalid. Reconnect GitHub.")
        return token, index > 0 or value.startswith(_LEGACY_PREFIX)
    raise TokenCryptoError("Stored GitHub credentials could not be decrypted. Reconnect GitHub.") from failure


def decrypt_token(
    value: str, key: str, *, user_id: str | None = None, previous_keys: Iterable[str] = ()
) -> str:
    """Decrypt current rows; reject legacy plaintext instead of leaking it."""
    return open_stored_token(value, key, user_id=user_id, previous_keys=previous_keys)[0]
