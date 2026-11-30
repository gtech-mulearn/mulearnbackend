"""
Ids, storage keys and signed upload grants for the media worker.

An upload grant is a short-lived ES256 JWT. The backend signs it with
MEDIA_GRANT_PRIVATE_KEY; the worker only has the matching public key, so the
worker can check grants but can never make one. The grant fixes everything
about one upload: which media row, which R2 key, how big, how large. The
browser cannot choose any of it.

A JWT is signed, not encrypted: anyone holding it can read its claims. So the
R2 key is not put in it as text. It travels encrypted in "storage_key_enc":
    AES-256-GCM, key = SHA-256("media-grant-key-v1:" + MEDIA_SERVICE_SECRET),
    12-byte random IV, additional data = the upload id (jti), 16-byte tag,
    value = base64url without padding (IV || ciphertext || tag).
Only the backend and the worker have MEDIA_SERVICE_SECRET. Binding it to the
upload id means an encrypted key cannot be moved into another grant.

Keep the claims in line with the worker's src/grant.ts.
"""
import base64
import json
import secrets
import string
import time
import uuid
from functools import lru_cache

from Crypto.Cipher import AES
from Crypto.Hash import SHA256
from Crypto.PublicKey import ECC
from Crypto.Signature import DSS
from django.conf import settings

GRANT_ISSUER = "mulearn-api"
GRANT_AUDIENCE = "media-worker"
GRANT_TTL_SECONDS = 300

MEDIA_ID_PREFIX = "med_"
UPLOAD_ID_PREFIX = "upl_"
_ID_ALPHABET = string.ascii_letters + string.digits
_ID_LENGTH = 22  # ~131 bits of randomness


def _random_id(prefix):
    return prefix + "".join(secrets.choice(_ID_ALPHABET) for _ in range(_ID_LENGTH))


def new_media_id():
    return _random_id(MEDIA_ID_PREFIX)


def new_upload_id():
    return _random_id(UPLOAD_ID_PREFIX)


def is_media_id(value):
    return (
        isinstance(value, str)
        and len(value) == len(MEDIA_ID_PREFIX) + _ID_LENGTH
        and value.startswith(MEDIA_ID_PREFIX)
        and all(c in _ID_ALPHABET for c in value[len(MEDIA_ID_PREFIX):])
    )


def new_storage_key(purpose):
    """R2 object key for a new upload: "<folder>/<uuid>.webp"."""
    return f"{purpose.folder}/{uuid.uuid4()}.webp"


def public_url(media_id):
    """URL the browser uses to show an image (served by the media worker)."""
    if not media_id:
        return None
    return f"{settings.MEDIA_PUBLIC_BASE_URL.rstrip('/')}/v1/media/{media_id}"


def upload_url(upload_id):
    return f"{settings.MEDIA_WORKER_URL.rstrip('/')}/v1/uploads/{upload_id}"


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


_STORAGE_KEY_INFO = b"media-grant-key-v1:"
_IV_BYTES = 12
_TAG_BYTES = 16


def _storage_key_aes_key(secret):
    return SHA256.new(_STORAGE_KEY_INFO + secret.encode()).digest()


def encrypt_storage_key(storage_key, upload_id, secret=None):
    """Encrypt an R2 key for the grant; only the worker can read it (see module doc)."""
    secret = settings.MEDIA_SERVICE_SECRET if secret is None else secret
    iv = secrets.token_bytes(_IV_BYTES)
    cipher = AES.new(_storage_key_aes_key(secret), AES.MODE_GCM, nonce=iv, mac_len=_TAG_BYTES)
    cipher.update(upload_id.encode())
    ciphertext, tag = cipher.encrypt_and_digest(storage_key.encode())
    return _b64url(iv + ciphertext + tag)


def decrypt_storage_key(value, upload_id, secret=None):
    """Reverse of encrypt_storage_key (used by tests; the worker does this in production)."""
    secret = settings.MEDIA_SERVICE_SECRET if secret is None else secret
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    iv, ciphertext, tag = raw[:_IV_BYTES], raw[_IV_BYTES:-_TAG_BYTES], raw[-_TAG_BYTES:]
    cipher = AES.new(_storage_key_aes_key(secret), AES.MODE_GCM, nonce=iv, mac_len=_TAG_BYTES)
    cipher.update(upload_id.encode())
    return cipher.decrypt_and_verify(ciphertext, tag).decode()


@lru_cache(maxsize=4)
def _load_private_key(pem):
    # .env files often hold the PEM on one line with literal "\n".
    return ECC.import_key(pem.replace("\\n", "\n"))


def sign_jwt(claims, private_key_pem, key_id):
    """ES256 JWT (header.payload.signature, raw r||s signature as JWS requires)."""
    key = _load_private_key(private_key_pem)
    if key.curve not in ("NIST P-256", "p256", "P-256", "prime256v1", "secp256r1"):
        raise ValueError("MEDIA_GRANT_PRIVATE_KEY must be a P-256 key")
    header = {"alg": "ES256", "typ": "JWT", "kid": key_id}
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64url(json.dumps(claims, separators=(",", ":")).encode())
    )
    signature = DSS.new(key, "fips-186-3").sign(SHA256.new(signing_input.encode()))
    return f"{signing_input}.{_b64url(signature)}"


def make_upload_grant(asset, purpose, now=None):
    """Signed grant for one PENDING MediaAsset. Returns (token, expires_in)."""
    now = int(time.time() if now is None else now)
    claims = {
        "iss": GRANT_ISSUER,
        "aud": GRANT_AUDIENCE,
        "sub": str(asset.owner_id),
        "jti": asset.upload_id,
        "media_id": asset.id,
        "purpose": purpose.name,
        "storage_key_enc": encrypt_storage_key(asset.storage_key, asset.upload_id),
        "max_bytes": purpose.max_bytes,
        "max_dim": purpose.max_dimension,
        "iat": now,
        "exp": now + GRANT_TTL_SECONDS,
    }
    token = sign_jwt(claims, settings.MEDIA_GRANT_PRIVATE_KEY, settings.MEDIA_GRANT_KEY_ID)
    return token, GRANT_TTL_SECONDS
