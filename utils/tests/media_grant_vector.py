"""
Shared test vector for upload grants (TEST ONLY).

A grant the backend's signing code made, with a test key pair made only for
this. The private key is not kept anywhere; only its public half is here, so
this cannot sign anything. Tests that need to sign their own grants make a
fresh key pair at run time (TEST_PRIVATE_KEY_PEM below).

The token is kept as its parts (the exact header and payload JSON that were
signed, and the signature) and put together by token(). The media worker's
test/grant-vector.ts has the same parts and checks that it accepts this
backend-made grant, so a format change on either side breaks a test.
"""
import base64

from Crypto.PublicKey import ECC

# Public half of the key that signed the vector.
PUBLIC_KEY_PEM = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEEXOy8wfi9e3Gz+gQipvWeVpH3d6b
lc0/2/3FDAnu+3+3Vd4JxzNwDxVVJD3yOvEoJWxRpQUh9UEH6oH0lQklHw==
-----END PUBLIC KEY-----"""

KEY_ID = "test-key-1"

# MEDIA_SERVICE_SECRET used to encrypt storage_key_enc (same in the worker's test/grant-vector.ts).
SERVICE_SECRET = "ssssssssssssssssssssssssssssssssssssssss"

# What storage_key_enc decrypts to.
STORAGE_KEY = "interest_group/cover/7f3c9e2a-1b4d-4c8e-9a10-5d2e6b7c8f90.webp"

# The exact JSON text that was signed.
HEADER_JSON = "{\"alg\":\"ES256\",\"typ\":\"JWT\",\"kid\":\"test-key-1\"}"
PAYLOAD_JSON = "{\"iss\":\"mulearn-api\",\"aud\":\"media-worker\",\"sub\":\"test-user-1\",\"jti\":\"upl_TestUpload000000000001\",\"media_id\":\"med_TestMedia0000000000001\",\"purpose\":\"ig_cover\",\"storage_key_enc\":\"0l9Q4QSxe65g9wm0kvlFLsgcqskFxIaJKWHiCVbPseZhkARH4mTBZEYUnwGml68k6XUtFGDxYtwmuEHwRZkcgDRoHFKXc1vkTl2CXtPKVFaCdgWluuo7oY5F\",\"max_bytes\":5242880,\"max_dim\":2000,\"iat\":1796030000,\"exp\":4102444800}"
# ES256 signature over the two parts above (raw r || s, base64url).
SIGNATURE = "N4BHqBXAmz2-0DM5_p3XNDKfg5hbr4PRnHbe3HPyAYRCHNcUobKkrCb-hM49P9tvXWH40zwH78KDYt5FUdIbHQ"

CLAIMS = {
    "iss": "mulearn-api",
    "aud": "media-worker",
    "sub": "test-user-1",
    "jti": "upl_TestUpload000000000001",
    "media_id": "med_TestMedia0000000000001",
    "purpose": "ig_cover",
    "storage_key_enc": "0l9Q4QSxe65g9wm0kvlFLsgcqskFxIaJKWHiCVbPseZhkARH4mTBZEYUnwGml68k6XUtFGDxYtwmuEHwRZkcgDRoHFKXc1vkTl2CXtPKVFaCdgWluuo7oY5F",
    "max_bytes": 5242880,
    "max_dim": 2000,
    "iat": 1796030000,
    "exp": 4102444800
}


def _b64url(text):
    return base64.urlsafe_b64encode(text.encode()).rstrip(b"=").decode()


def token():
    """The backend-made grant as a JWT string."""
    return f"{_b64url(HEADER_JSON)}.{_b64url(PAYLOAD_JSON)}.{SIGNATURE}"


# A fresh key pair for tests that sign their own grants (made at import, never stored).
_test_key = ECC.generate(curve="P-256")
TEST_PRIVATE_KEY_PEM = _test_key.export_key(format="PEM")
TEST_PUBLIC_KEY_PEM = _test_key.public_key().export_key(format="PEM")
TEST_KEY_ID = "test-run-key"
