from __future__ import annotations

from cryptography.fernet import Fernet, MultiFernet
from pydantic import SecretStr


class InvalidCredentialsKeyError(ValueError):
    """The application credentials key is absent or malformed."""


def build_credentials_cipher(encryption_key: SecretStr | None) -> MultiFernet:
    """Build a cipher that encrypts with the current key and decrypts with all keys."""
    try:
        configured = encryption_key.get_secret_value() if encryption_key else ""
        if not configured.strip():
            raise ValueError
        keys = []
        for item in configured.split(","):
            item = item.strip()
            if not item:
                raise ValueError
            keys.append(Fernet(item.encode("ascii")))
        return MultiFernet(keys)
    except (TypeError, ValueError):
        raise InvalidCredentialsKeyError from None
