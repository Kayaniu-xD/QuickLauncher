"""Password-based authenticated encryption for the accounts file and for backups.

Current scheme (version 2)
    password --scrypt--> 256-bit key --AES-256-GCM--> ciphertext
    * scrypt is memory-hard (128 MiB per guess by default), so brute-forcing a stolen
      file with GPUs/ASICs is far more expensive than with the old PBKDF2.
    * AES-256-GCM is an authenticated cipher: a wrong password or any change to the
      file is detected. The unencrypted header (format, KDF settings, salt) is
      authenticated too, so it cannot be tampered with (e.g. to weaken the KDF).
    * Every encryption uses a fresh random 96-bit nonce.

Legacy scheme (version 1, files written by QuickLauncher <= 0.3.18)
    PBKDF2-SHA256 (390k iterations) + Fernet (AES-128-CBC + HMAC). Still readable;
    callers re-encrypt such files with version 2 (see `Opened.legacy`).

Deriving the key costs ~0.4 s. To keep saving instant (accounts are saved often) the
derived key of the unlocked vault is kept in memory for the life of the process, only
the nonce changes per save. The master password itself is already held in memory by
the application.
"""

import base64
import binascii
import hmac
import json
import os
from collections import OrderedDict
from typing import NamedTuple, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

VERSION = 2
CIPHER = "aes-256-gcm"
KDF = "scrypt"

# scrypt cost: N * r * 128 bytes of memory (2**17 * 8 * 128 = 128 MiB). Stored in every
# file, so it can be raised later without breaking old files.
SCRYPT_N = 2 ** 17
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 32
NONCE_BYTES = 12

# Limits for values read from a file (a backup can come from anywhere): refuse settings
# that would use absurd amounts of memory/CPU, or that are weaker than we ever wrote.
_MIN_N, _MAX_MEMORY = 2 ** 14, 512 * 2 ** 20
_MAX_R, _MAX_P = 16, 4
_LEGACY_MIN_ITER, _LEGACY_MAX_ITER = 100_000, 2_000_000


class VaultError(Exception):
    """Base class for problems with an encrypted file."""


class WrongPasswordError(VaultError):
    """Wrong password - or the file was modified (the two cannot be told apart)."""


class VaultFormatError(VaultError):
    """Not a vault file, damaged, or made by a newer version."""


class Opened(NamedTuple):
    plaintext: bytes
    legacy: bool        # True if it was read with the old scheme and should be re-saved


# ---------------------------------------------------------------------------
# key handling
# ---------------------------------------------------------------------------

# (format, salt, n, r, p) -> (password bytes, key); a few entries only
_key_cache: "OrderedDict[tuple, Tuple[bytes, bytes]]" = OrderedDict()
_CACHE_SIZE = 6


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text) -> bytes:
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except (AttributeError, ValueError, binascii.Error, UnicodeError) as exc:
        raise VaultFormatError("The file is damaged.") from exc


def _scrypt(password: bytes, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(password)


def _remember(ident: tuple, password: bytes, key: bytes) -> None:
    _key_cache[ident] = (password, key)
    _key_cache.move_to_end(ident)
    while len(_key_cache) > _CACHE_SIZE:
        _key_cache.popitem(last=False)


def _cached_key(ident: tuple, password: bytes) -> Optional[bytes]:
    hit = _key_cache.get(ident)
    if hit and hmac.compare_digest(hit[0], password):
        return hit[1]
    return None


def forget_keys() -> None:
    """Drop every derived key from memory (e.g. after the master password changed)."""
    _key_cache.clear()


def _aad(header: dict) -> bytes:
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------------------
# encrypt
# ---------------------------------------------------------------------------

def seal(password: str, plaintext: bytes, format_name: str, *,
         extra_header: Optional[dict] = None, reuse_key: bool = False) -> dict:
    """
    Encrypt `plaintext` and return a JSON-serialisable envelope.

    reuse_key: for a vault that is saved repeatedly (accounts file). If this process
    already derived the key for the same password, its salt and key are reused (only
    a new nonce is drawn), so the save does not pay for scrypt again. Anything else
    (a new password, a backup) gets a fresh random salt.
    """
    pw = password.encode("utf-8")
    n, r, p = SCRYPT_N, SCRYPT_R, SCRYPT_P
    salt = key = None
    if reuse_key:
        for (fmt, cached_salt, cn, cr, cp), (cached_pw, cached) in reversed(list(_key_cache.items())):
            if (fmt == format_name and (cn, cr, cp) == (n, r, p)
                    and hmac.compare_digest(cached_pw, pw)):
                salt, key = cached_salt, cached
                break
        else:
            # different password than before: old keys of this format are obsolete
            for ident in [i for i in _key_cache if i[0] == format_name]:
                del _key_cache[ident]
    if key is None:
        salt = os.urandom(SALT_BYTES)
        key = _scrypt(pw, salt, n, r, p)
        if reuse_key:
            _remember((format_name, salt, n, r, p), pw, key)

    header = {"format": format_name, "version": VERSION, "kdf": KDF, "cipher": CIPHER,
              "n": n, "r": r, "p": p, "salt": _b64e(salt)}
    header.update(extra_header or {})
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, _aad(header))
    return {**header, "nonce": _b64e(nonce), "data": _b64e(ciphertext)}


# ---------------------------------------------------------------------------
# decrypt
# ---------------------------------------------------------------------------

def is_legacy(envelope: dict) -> bool:
    return isinstance(envelope, dict) and "version" not in envelope


def open_sealed(password: str, envelope: dict, format_name: str, *, remember: bool = False) -> Opened:
    """
    Decrypt an envelope made by `seal` (version 2) or by the old scheme (version 1).

    remember: keep the derived key (used for the accounts file so later saves are fast).
    Raises WrongPasswordError or VaultFormatError.
    """
    if not isinstance(envelope, dict):
        raise VaultFormatError("The file is damaged.")
    pw = password.encode("utf-8")
    if is_legacy(envelope):
        return Opened(_open_legacy(pw, envelope), True)

    version = envelope.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version > VERSION:
        raise VaultFormatError("This file was made by a newer QuickLauncher. Please update first.")
    if version != VERSION or envelope.get("format") != format_name:
        raise VaultFormatError("The file is damaged.")
    if envelope.get("kdf") != KDF or envelope.get("cipher") != CIPHER:
        raise VaultFormatError("The file uses an unsupported encryption.")

    n, r, p = envelope.get("n"), envelope.get("r"), envelope.get("p")
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (n, r, p)):
        raise VaultFormatError("The file is damaged.")
    if (n < _MIN_N or n & (n - 1) or not 1 <= r <= _MAX_R or not 1 <= p <= _MAX_P
            or 128 * n * r > _MAX_MEMORY):
        raise VaultFormatError("The file has invalid encryption settings.")
    salt, nonce, data = _b64d(envelope.get("salt")), _b64d(envelope.get("nonce")), _b64d(envelope.get("data"))
    if len(salt) < 16 or len(nonce) != NONCE_BYTES:
        raise VaultFormatError("The file is damaged.")

    ident = (format_name, salt, n, r, p)
    key = _cached_key(ident, pw)
    if key is None:
        key = _scrypt(pw, salt, n, r, p)
    header = {k: v for k, v in envelope.items() if k not in ("nonce", "data")}
    try:
        plaintext = AESGCM(key).decrypt(nonce, data, _aad(header))
    except InvalidTag as exc:
        raise WrongPasswordError("Wrong password, or the file was modified.") from exc
    if remember:
        _remember(ident, pw, key)
    return Opened(plaintext, False)


def _open_legacy(pw: bytes, envelope: dict) -> bytes:
    try:
        salt = _b64d(envelope["salt"])
        iterations = int(envelope.get("iterations", 390000))
        token = envelope["data"].encode("ascii")
    except (KeyError, TypeError, ValueError, AttributeError, UnicodeError) as exc:
        raise VaultFormatError("The file is damaged.") from exc
    if not _LEGACY_MIN_ITER <= iterations <= _LEGACY_MAX_ITER:
        raise VaultFormatError("The file has invalid encryption settings.")
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    key = base64.urlsafe_b64encode(kdf.derive(pw))
    try:
        return Fernet(key).decrypt(token)
    except InvalidToken as exc:
        raise WrongPasswordError("Wrong password, or the file was modified.") from exc
    except (ValueError, TypeError) as exc:
        raise VaultFormatError("The file is damaged.") from exc
