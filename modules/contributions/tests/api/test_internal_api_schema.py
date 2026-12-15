"""The OpenAPI schema of the internal contributions API (issue 0091) says what the views do.

Each route's documented body and answer are checked against the serializers the views parse with
and the bodies they build, so the schema can't drift from the code.
"""

from datetime import datetime, timezone

import pytest
from django.urls import include, path
from drf_spectacular.generators import SchemaGenerator

from building_blocks.api.dry_run import DRY_RUN_HEADER
from building_blocks.api.service_authentication import ACT_AS_HEADER
from modules.contributions.api import serializers as shapes
from modules.contributions.contracts import AwardResult, EntryResult, ReversalResult, SubmissionResult, TaskDTO

PREFIX = "/api/v1/internal/contributions/"
SUBMISSION = SubmissionResult(submission_id="s", status="submitted", award_generation=0, created=True)
AWARD = AwardResult(submission_id="s", status="approved", award_generation=1, entry_id="e", amount=200, created=True)
TASK = TaskDTO(
    task_id="t",
    hashtag="#t",
    karma=200,
    bonus_karma=0,
    bonus_time=datetime(2027, 1, 1, tzinfo=timezone.utc),
    variable_karma=False,
    ig_id=None,
    org_id=None,
)

# Route -> (method, the request serializer or None, the body the view answers with, its statuses).
ROUTES = {
    "submissions/": ("post", shapes.RecordSubmissionRequest, shapes.submission_body(SUBMISSION), {"200", "201"}),
    "submissions/{submission_id}/peer-approve/": ("post", None, shapes.submission_body(SUBMISSION), {"200"}),
    "submissions/{submission_id}/appraise/": ("post", shapes.AppraiseRequest, shapes.award_body(AWARD), {"200"}),
    "entries/{entry_id}/reverse/": (
        "post",
        shapes.ReverseRequest,
        shapes.reversal_body(ReversalResult(entry_id="r", reversed_entry_id="e", amount=-200)),
        {"200"},
    ),
    "penalties/": (
        "post",
        shapes.PenaltyRequest,
        shapes.entry_body(EntryResult(entry_id="p", amount=-50, created=True)),
        {"200", "201"},
    ),
    "tasks/by-hashtag/{hashtag}/": ("get", None, shapes.task_body(TASK), {"200"}),
}


@pytest.fixture(scope="module")
def schema():
    generator = SchemaGenerator(patterns=[path("api/v1/internal/", include("modules.internal_urls"))])
    return generator.get_schema(request=None, public=True)


def resolve(schema, node):
    if "$ref" in node:
        return schema["components"]["schemas"][node["$ref"].rsplit("/", 1)[1]]
    return node


def operation(schema, route):
    method = ROUTES[route][0]
    return schema["paths"][PREFIX + route][method]


def test_every_route_is_documented(schema):
    documented = {route.removeprefix(PREFIX) for route in schema["paths"] if route.startswith(PREFIX)}

    assert documented == set(ROUTES)


@pytest.mark.parametrize("route", ROUTES)
def test_a_route_is_tagged_internal_and_signed_in_as_a_service_client(schema, route):
    documented = operation(schema, route)

    assert documented["tags"] == ["Internal"]
    assert documented["security"] == [{"serviceAuth": []}]  # never the token scheme: a token gets 401
    assert schema["components"]["securitySchemes"]["serviceAuth"]["name"] == "Authorization"


@pytest.mark.parametrize("route", ROUTES)
def test_a_route_names_the_member_header_and_the_dry_run_header(schema, route):
    headers = {p["name"]: p for p in operation(schema, route)["parameters"] if p["in"] == "header"}

    assert headers[ACT_AS_HEADER]["required"] is True
    assert set(headers[DRY_RUN_HEADER]["schema"]["enum"]) == {"true", "false"}


@pytest.mark.parametrize("route", ROUTES)
def test_a_routes_body_is_the_one_its_view_parses(schema, route):
    request_serializer = ROUTES[route][1]
    documented = operation(schema, route).get("requestBody")

    if request_serializer is None:
        assert documented is None
    else:
        body = resolve(schema, documented["content"]["application/json"]["schema"])
        assert set(body["properties"]) == set(request_serializer().fields)


@pytest.mark.parametrize("route", ROUTES)
def test_a_routes_answer_is_the_body_its_view_builds_in_the_envelope(schema, route):
    _, _, answer, statuses = ROUTES[route]
    responses = operation(schema, route)["responses"]

    assert {status for status in responses if status.startswith("2")} == statuses
    for status in statuses:
        envelope = responses[status]["content"]["application/json"]["schema"]
        assert {"hasError", "statusCode", "code", "requestId"} <= set(envelope["properties"])
        assert set(resolve(schema, envelope["properties"]["response"])["properties"]) == set(answer)


@pytest.mark.parametrize("route", ROUTES)
def test_a_route_documents_its_refusals(schema, route):
    assert {"400", "401", "403", "404"} <= set(operation(schema, route)["responses"])
