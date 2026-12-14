"""IntegrationEvent's envelope, its CloudEvents names and its checks (issue 0060)."""

import enum
import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from django.db import transaction

from building_blocks.messaging import outbox
from building_blocks.messaging.events import IntegrationEvent, parse_time, parse_type, plain, rfc3339
from building_blocks.messaging.models import InboxRecord
from building_blocks.observability import context


class Tier(enum.Enum):
    GOLD = "gold"


@dataclass(frozen=True)
class SubmissionApproved(IntegrationEvent):
    EVENT_TYPE = "contributions.submission_approved"
    VERSION = 2
    PRODUCER = "contributions"

    user_id: str
    amount: int


@dataclass(frozen=True)
class Everything(IntegrationEvent):
    EVENT_TYPE = "contributions.everything"
    VERSION = 1
    PRODUCER = "contributions"

    entry_id: uuid.UUID
    amount: Decimal
    at: datetime
    period: date
    tier: Tier
    tags: tuple


def approved(**overrides):
    values = {"aggregate_type": "submission", "aggregate_id": "6f0c", "user_id": "a3b1", "amount": 200}
    return SubmissionApproved(**(values | overrides))


def test_the_envelope_has_the_cloudevents_names():
    envelope = approved().to_envelope()

    assert list(envelope) == [
        "specversion",
        "id",
        "source",
        "type",
        "subject",
        "time",
        "datacontenttype",
        "traceparent",
        "correlationid",
        "causationid",
        "data",
    ]
    assert envelope["specversion"] == "1.0"
    assert envelope["source"] == "/mulearn/contributions"
    assert envelope["type"] == "org.mulearn.contributions.submission_approved.v2"
    assert envelope["subject"] == "submission:6f0c"
    assert envelope["datacontenttype"] == "application/json"
    assert envelope["data"] == {"user_id": "a3b1", "amount": 200}


def test_the_id_is_a_uuid7_and_the_time_is_utc_with_milliseconds():
    event = approved()
    envelope = event.to_envelope()

    assert uuid.UUID(envelope["id"]).version == 7
    assert envelope["time"].endswith("Z") and len(envelope["time"]) == len("2026-12-10T09:30:12.481Z")
    assert abs((parse_time(envelope["time"]) - event.occurred_at).total_seconds()) < 0.001


def test_every_envelope_of_one_event_names_the_same_event():
    event = approved()

    assert event.to_envelope()["id"] == event.to_envelope()["id"] == event.event_id
    assert event.to_envelope()["time"] == event.to_envelope()["time"]
    assert approved().event_id != event.event_id


def test_correlation_is_the_request_id_and_causation_is_given_by_the_consumer():
    token = context.request_id.set("req_42")
    try:
        envelope = approved().to_envelope(causation_id="01936b2e-0000-7000-8000-000000000000")
    finally:
        context.request_id.reset(token)

    assert envelope["correlationid"] == "req_42"
    assert envelope["causationid"] == "01936b2e-0000-7000-8000-000000000000"
    assert envelope["traceparent"] is None


def test_outside_a_request_there_is_no_correlation_id():
    assert approved().to_envelope()["correlationid"] is None


def test_payload_values_become_json():
    at = datetime(2026, 12, 10, 9, 30, 12, 481000, tzinfo=timezone.utc)
    entry = uuid.UUID("01936b2e-5b7e-7c2a-9d1e-3f4a5b6c7d8e")
    event = Everything(
        aggregate_type="entry",
        aggregate_id=entry,
        entry_id=entry,
        amount=Decimal("2.50"),
        at=at,
        period=date(2026, 12, 1),
        tier=Tier.GOLD,
        tags=("a", "b"),
    )

    envelope = event.to_envelope()

    assert envelope["subject"] == f"entry:{entry}"
    assert envelope["data"] == {
        "entry_id": str(entry),
        "amount": "2.50",
        "at": "2026-12-10T09:30:12.481Z",
        "period": "2026-12-01",
        "tier": "gold",
        "tags": ["a", "b"],
    }
    json.dumps(envelope)


def test_a_naive_time_is_refused():
    with pytest.raises(ValueError, match="timezone-aware"):
        rfc3339(datetime(2026, 12, 10, 9, 30))


def test_a_value_json_cant_hold_is_refused():
    event = Everything(
        aggregate_type="entry",
        aggregate_id="e",
        entry_id=uuid.uuid4(),
        amount=Decimal(1),
        at=datetime.now(timezone.utc),
        period=date.today(),
        tier=Tier.GOLD,
        tags=(object(),),
    )

    with pytest.raises(TypeError, match="object"):
        event.to_envelope()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("wrap", [lambda value: (value,), lambda value: ({"inner": [value]},)], ids=["list", "dict"])
def test_a_float_json_cant_hold_is_refused_wherever_it_is(value, wrap):
    event = Everything(
        aggregate_type="entry",
        aggregate_id="e",
        entry_id=uuid.uuid4(),
        amount=Decimal(1),
        at=datetime.now(timezone.utc),
        period=date.today(),
        tier=Tier.GOLD,
        tags=wrap(value),
    )

    with pytest.raises(ValueError, match="NaN or infinity"):
        event.to_envelope()


def test_a_finite_float_is_kept():
    assert plain([1.5, {"x": -0.25}]) == [1.5, {"x": -0.25}]


def test_parse_type_reverses_the_cloudevents_type():
    assert parse_type("org.mulearn.contributions.submission_approved.v1") == ("contributions.submission_approved", 1)
    assert parse_type(SubmissionApproved.cloudevents_type()) == ("contributions.submission_approved", 2)


@pytest.mark.parametrize(
    "value",
    [
        "contributions.submission_approved",
        "org.mulearn.contributions.submission_approved",
        "org.mulearn.contributions.submission_approved.v0",
        "org.mulearn.contributions.v1",
        "com.example.contributions.submission_approved.v1",
        "org.mulearn.Contributions.submission_approved.v1",
    ],
)
def test_parse_type_refuses_other_names(value):
    with pytest.raises(ValueError):
        parse_type(value)


@pytest.mark.parametrize(
    ("attributes", "problem"),
    [
        ({"EVENT_TYPE": "submission_approved"}, "EVENT_TYPE must be <module>.<event>"),
        ({"EVENT_TYPE": "events.submission_approved"}, "must start with its PRODUCER"),
        ({"VERSION": 0}, "VERSION must be a whole number"),
        ({"VERSION": True}, "VERSION must be a whole number"),
        ({"VERSION": "1"}, "VERSION must be a whole number"),
        ({"PRODUCER": "Contributions"}, "PRODUCER must be"),
        ({"PRODUCER": "x" * 60, "EVENT_TYPE": "x" * 60 + ".happened"}, "too long"),
    ],
)
def test_a_subclass_with_bad_metadata_is_refused(attributes, problem):
    namespace = {"EVENT_TYPE": "contributions.happened", "VERSION": 1, "PRODUCER": "contributions"} | attributes

    with pytest.raises(TypeError, match=problem):
        type("Bad", (IntegrationEvent,), namespace)


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"aggregate_type": "Submission"}, "aggregate_type"),
        ({"aggregate_type": ""}, "aggregate_type"),
        ({"aggregate_id": ""}, "aggregate_id"),
        ({"aggregate_id": 42}, "aggregate_id"),
        ({"aggregate_id": "x" * 200}, "longer than 191"),
    ],
)
def test_a_bad_aggregate_is_refused(overrides, problem):
    with pytest.raises(ValueError, match=problem):
        approved(**overrides)


@pytest.mark.django_db
@pytest.mark.parametrize("event_id", ["not-a-uuid", "01936B2E-5B7E-7C2A-9D1E-3F4A5B6C7D8E", None, 7])
def test_publish_raw_refuses_an_id_that_isnt_a_canonical_uuid(event_id):
    envelope = approved().to_envelope() | {"id": event_id}

    with pytest.raises(ValueError, match="lowercase, hyphenated UUID"), transaction.atomic():
        outbox.publish_raw(
            type="contributions.submission_approved", source="/mulearn/contributions", subject="s", envelope=envelope
        )


def test_publishing_outside_a_transaction_is_refused_before_the_database_is_touched():
    with pytest.raises(outbox.NotInTransaction):
        outbox.publish(approved())


def test_a_partial_key_row_cant_be_saved_or_deleted_by_instance():
    row = InboxRecord(consumer="c", event_id="e", processed_at=datetime.now(timezone.utc))

    with pytest.raises(TypeError, match="part of the primary key"):
        row.save()
    with pytest.raises(TypeError, match="part of the primary key"):
        row.delete()
