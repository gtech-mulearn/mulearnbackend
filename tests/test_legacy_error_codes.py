"""Every code a legacy envelope can carry is in the error registry (issue 0017, drift fix F13).

Legacy views answer with utils.response.CustomResponse, whose failures carry the code for their
statusCode (DEFAULT_CODES), "domain_error" for any other, or "forbidden" from
get_unauthorized_response. Clients branch on these, so registry() lists them as reserved codes.
Here, not in building_blocks/tests, because building_blocks never imports legacy code.
"""

from building_blocks.errors import registry
from utils.response import DEFAULT_CODES, CustomResponse


def test_every_default_code_is_registered():
    assert sorted(set(DEFAULT_CODES.values()) - set(registry())) == []


def test_every_code_a_failure_envelope_can_carry_is_registered():
    statuses = [*DEFAULT_CODES, 400, 418, 1000]
    codes = {CustomResponse().get_failure_response(status_code=status).data["code"] for status in statuses}
    codes.add(CustomResponse().get_unauthorized_response().data["code"])

    assert "domain_error" in codes
    assert sorted(codes - set(registry())) == []
