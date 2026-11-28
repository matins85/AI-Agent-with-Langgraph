"""
Encrypted model fields (Fernet).

Replaces django-encrypted-model-fields, which pins ancient cryptography
and conflicts with everything modern.

Usage:
    from common.fields import EncryptedCharField, EncryptedTextField

    class MyModel(models.Model):
        secret = EncryptedCharField(max_length=256, blank=True)

The field stores base64-encoded Fernet ciphertext in the DB as TEXT.
Keys come from settings.FIELD_ENCRYPTION_KEY (bytes).

If no key is configured, the field stores values as plaintext and logs a
warning on first use — useful for local dev but surfaces in logs.
"""
from __future__ import annotations
import logging
from functools import lru_cache

from django.conf import settings
from django.db import models

logger = logging.getLogger(__name__)
_WARNED_NO_KEY = False


@lru_cache(maxsize=1)
def _get_fernet():
    from cryptography.fernet import Fernet
    key = getattr(settings, "FIELD_ENCRYPTION_KEY", None)
    if not key:
        return None
    if isinstance(key, str):
        key = key.encode("utf-8")
    try:
        return Fernet(key)
    except Exception as exc:
        logger.warning(
            "FIELD_ENCRYPTION_KEY is set but invalid (%s). "
            "Generate one with: python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\". Falling back to plaintext storage.",
            exc,
        )
        return None


def _encrypt(value: str) -> str:
    global _WARNED_NO_KEY
    f = _get_fernet()
    if f is None:
        if not _WARNED_NO_KEY:
            logger.warning(
                "FIELD_ENCRYPTION_KEY is not set — encrypted model fields "
                "are storing PLAINTEXT. Set a Fernet key in the environment."
            )
            _WARNED_NO_KEY = True
        return value
    return f.encrypt(value.encode("utf-8")).decode("utf-8")


def _decrypt(value: str) -> str:
    f = _get_fernet()
    if f is None:
        return value
    try:
        return f.decrypt(value.encode("utf-8")).decode("utf-8")
    except Exception:
        # Pre-encryption (plaintext) values stored before the key was set.
        return value


class _EncryptedFieldMixin:
    """Encrypt on save, decrypt on load. Underlying storage is TEXT."""

    def get_internal_type(self):
        return "TextField"

    def get_prep_value(self, value):
        if value is None or value == "":
            return value
        return _encrypt(str(value))

    def from_db_value(self, value, expression, connection):
        if value is None or value == "":
            return value
        return _decrypt(value)

    def to_python(self, value):
        if value is None or value == "":
            return value
        # If the value is already decrypted (fresh object), return as-is
        return value


class EncryptedCharField(_EncryptedFieldMixin, models.CharField):
    """A CharField whose value is encrypted at rest."""
    description = "CharField stored encrypted with Fernet"


class EncryptedTextField(_EncryptedFieldMixin, models.TextField):
    """A TextField whose value is encrypted at rest."""
    description = "TextField stored encrypted with Fernet"
