"""Upload grant signing, ids and URLs (utils/media_grants.py). No database."""
import json
import re
from types import SimpleNamespace

import jwt
import pytest

from utils import media_grants
from utils.media_purposes import get_purpose
from utils.tests import media_grant_vector as vector

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


@pytest.fixture(autouse=True)
def grant_settings(settings):
    settings.MEDIA_GRANT_PRIVATE_KEY = vector.TEST_PRIVATE_KEY_PEM
    settings.MEDIA_GRANT_KEY_ID = vector.TEST_KEY_ID
    settings.MEDIA_WORKER_URL = "https://worker.example.org/"
    settings.MEDIA_PUBLIC_BASE_URL = "https://media.example.org/"
    settings.MEDIA_SERVICE_SECRET = vector.SERVICE_SECRET


def test_ids_have_prefix_and_are_unique():
    ids = {media_grants.new_media_id() for _ in range(200)}
    assert len(ids) == 200
    assert all(media_grants.is_media_id(i) for i in ids)
    assert media_grants.new_upload_id().startswith("upl_")


@pytest.mark.parametrize("value", [
    None, 1, "", "med_", "med_short", "upl_" + "a" * 22, "med_" + "a" * 21, "med_" + "a" * 23,
    "med_" + "a" * 21 + "-", "med_../../etc/passwd0000", "MED_" + "a" * 22,
])
def test_is_media_id_rejects_bad_values(value):
    assert not media_grants.is_media_id(value)


def test_storage_key_is_in_purpose_folder():
    key = media_grants.new_storage_key(get_purpose("ig_icon"))
    assert re.fullmatch(rf"interest_group/icon/{UUID}\.webp", key)


def test_urls():
    assert media_grants.public_url("med_x") == "https://media.example.org/v1/media/med_x"
    assert media_grants.public_url(None) is None
    assert media_grants.upload_url("upl_x") == "https://worker.example.org/v1/uploads/upl_x"


def test_grant_verifies_with_public_key_and_has_all_claims():
    asset = SimpleNamespace(
        id="med_" + "A" * 22, upload_id="upl_" + "B" * 22, owner_id="user-1",
        storage_key="interest_group/cover/x.webp",
    )
    token, expires_in = media_grants.make_upload_grant(asset, get_purpose("ig_cover"), now=1_000_000)
    assert expires_in == 300
    assert jwt.get_unverified_header(token) == {"alg": "ES256", "typ": "JWT", "kid": vector.TEST_KEY_ID}
    claims = jwt.decode(
        token, vector.TEST_PUBLIC_KEY_PEM, algorithms=["ES256"], audience="media-worker",
        issuer="mulearn-api", options={"verify_exp": False},
    )
    encrypted = claims.pop("storage_key_enc")
    assert claims == {
        "iss": "mulearn-api", "aud": "media-worker", "sub": "user-1",
        "jti": asset.upload_id, "media_id": asset.id, "purpose": "ig_cover",
        "max_bytes": 5 * 1024 * 1024, "max_dim": 2000,
        "iat": 1_000_000, "exp": 1_000_300,
    }
    assert media_grants.decrypt_storage_key(encrypted, asset.upload_id) == asset.storage_key


def test_token_does_not_show_the_storage_path():
    """Anyone can decode a JWT payload; the R2 key must not be readable in it."""
    asset = SimpleNamespace(
        id="med_" + "A" * 22, upload_id="upl_" + "B" * 22, owner_id="user-1",
        storage_key="interest_group/cover/7f3c9e2a-1b4d-4c8e-9a10-5d2e6b7c8f90.webp",
    )
    token, _ = media_grants.make_upload_grant(asset, get_purpose("ig_cover"))
    payload = jwt.decode(token, options={"verify_signature": False})
    assert "storage_key" not in payload
    assert "interest_group" not in json.dumps(payload)
    assert "7f3c9e2a" not in json.dumps(payload)


def test_encrypted_key_is_bound_to_its_upload_and_secret():
    enc = media_grants.encrypt_storage_key("a/b.webp", "upl_one")
    assert media_grants.decrypt_storage_key(enc, "upl_one") == "a/b.webp"
    with pytest.raises(ValueError):
        media_grants.decrypt_storage_key(enc, "upl_two")  # moved to another grant
    with pytest.raises(ValueError):
        media_grants.decrypt_storage_key(enc, "upl_one", secret="other-secret")
    # Random IV: the same key encrypts differently each time.
    assert media_grants.encrypt_storage_key("a/b.webp", "upl_one") != enc


def test_grant_does_not_verify_with_another_key():
    from Crypto.PublicKey import ECC

    other = ECC.generate(curve="P-256").public_key().export_key(format="PEM")
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(vector.token(), other, algorithms=["ES256"], audience="media-worker")


def test_private_key_on_one_line_with_backslash_n(settings):
    settings.MEDIA_GRANT_PRIVATE_KEY = vector.TEST_PRIVATE_KEY_PEM.replace("\n", "\\n")
    token = media_grants.sign_jwt({"a": 1}, settings.MEDIA_GRANT_PRIVATE_KEY, "k")
    assert jwt.decode(token, vector.TEST_PUBLIC_KEY_PEM, algorithms=["ES256"]) == {"a": 1}


def test_shared_vector_token_is_valid():
    """The token the worker's tests use must be a real backend grant."""
    claims = jwt.decode(vector.token(), vector.PUBLIC_KEY_PEM, algorithms=["ES256"], audience="media-worker")
    assert claims == vector.CLAIMS
    assert media_grants.decrypt_storage_key(claims["storage_key_enc"], claims["jti"]) == vector.STORAGE_KEY
    assert jwt.get_unverified_header(vector.token())["kid"] == vector.KEY_ID
