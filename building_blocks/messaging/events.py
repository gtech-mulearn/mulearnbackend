"""IntegrationEvent: one envelope, with CloudEvents attribute names, for every event (issue 0060, ADR-035).

A module declares its events in its contracts.py and publishes them with outbox.publish:

    @dataclass(frozen=True)
    class SubmissionApproved(IntegrationEvent):
        EVENT_TYPE = "contributions.submission_approved"
        VERSION = 1
        PRODUCER = "contributions"

        user_id: str
        amount: int

    outbox.publish(SubmissionApproved(aggregate_type="submission", aggregate_id=sid, user_id=uid, amount=200))

- **Two names for one type.** EVENT_TYPE (contributions.submission_approved) routes: the outbox row
  and the consumer registry use it. The CloudEvents type (org.mulearn.contributions.submission_approved.v1)
  appears only inside the envelope; parse_type turns it back into (EVENT_TYPE, VERSION).
- **One event, one id.** The id (a UUIDv7) and the time are taken when the event is created, so
  every envelope made from one event names the same event.
- **data is the subclass's own fields.** aggregate_type and aggregate_id become the subject.
- **Ids and facts only** (ADR-052): no field may look personal or reuse an envelope name.
  tests/architecture/test_event_payloads.py checks every subclass.
- **correlationid** is the request id of the request that published the event, if any.
  **causationid** is the id of the event being handled when this one was published: a consumer
  (issue 0062) passes it to outbox.publish. **traceparent** stays null until tracing is wired up
  (issue 0043).
"""

import dataclasses
import enum
import math
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import ClassVar

from building_blocks import clock
from building_blocks.ids import uuid7
from building_blocks.observability.context import current_request_id

SPEC_VERSION = "1.0"
CONTENT_TYPE = "application/json"
TYPE_PREFIX = "org.mulearn."

# The envelope's own attribute names. A payload field may not reuse one.
ENVELOPE_NAMES = frozenset(
    {
        "specversion",
        "id",
        "source",
        "type",
        "subject",
        "time",
        "datacontenttype",
        "dataschema",
        "traceparent",
        "tracestate",
        "correlationid",
        "causationid",
        "data",
    }
)

NAME = re.compile(r"[a-z][a-z0-9_]*")
EVENT_TYPE = re.compile(r"(?P<producer>[a-z][a-z0-9_]*)\.[a-z][a-z0-9_]*")
CLOUDEVENTS_TYPE = re.compile(
    r"org\.mulearn\.(?P<event_type>[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)\.v(?P<version>[1-9][0-9]*)"
)

# The outbox columns these go in: outbox_event.source is VARCHAR(64), subject VARCHAR(191).
MAX_SOURCE = 64
MAX_SUBJECT = 191


def rfc3339(moment: datetime) -> str:
    """An aware datetime as an RFC 3339 UTC time with milliseconds: 2026-12-10T09:30:12.481Z."""
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("an event time must be timezone-aware")
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value: str) -> datetime:
    """The inverse of rfc3339. Python 3.10's fromisoformat doesn't read a trailing Z."""
    moment = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if moment.tzinfo is None:
        raise ValueError(f"{value!r} has no time zone")
    return moment


def plain(value):
    """A payload value as JSON: ids and decimals as strings, times as RFC 3339, enums as their value.

    A float must be finite: JSON has no NaN or infinity, and MySQL's JSON column refuses them, so
    the producer hears about it here rather than from the insert."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{value!r} can't go in an event payload: JSON has no NaN or infinity")
        return value
    if isinstance(value, enum.Enum):
        return plain(value.value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return rfc3339(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    raise TypeError(f"a {type(value).__name__} can't go in an event payload")


def parse_type(cloudevents_type: str) -> tuple[str, int]:
    """org.mulearn.contributions.submission_approved.v1 -> ("contributions.submission_approved", 1)."""
    match = CLOUDEVENTS_TYPE.fullmatch(cloudevents_type)
    if match is None:
        raise ValueError(f"{cloudevents_type!r} isn't an org.mulearn.<module>.<event>.v<version> type")
    return match["event_type"], int(match["version"])


@dataclasses.dataclass(frozen=True, kw_only=True)
class IntegrationEvent:
    EVENT_TYPE: ClassVar[str]
    VERSION: ClassVar[int]
    PRODUCER: ClassVar[str]

    aggregate_type: str
    aggregate_id: str
    event_id: str = dataclasses.field(init=False, repr=False, compare=False)
    occurred_at: datetime = dataclasses.field(init=False, repr=False, compare=False)

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        problems = metadata_problems(cls)
        if problems:
            raise TypeError(f"{cls.__qualname__}: " + "; ".join(problems))

    def __post_init__(self):
        aggregate_id = self.aggregate_id
        if isinstance(aggregate_id, uuid.UUID):
            aggregate_id = str(aggregate_id)
            object.__setattr__(self, "aggregate_id", aggregate_id)
        if not NAME.fullmatch(self.aggregate_type or ""):
            raise ValueError(f"aggregate_type {self.aggregate_type!r} must be a lowercase name such as submission")
        if not isinstance(aggregate_id, str) or not aggregate_id:
            raise ValueError("aggregate_id must be a non-empty string")
        if len(self.subject) > MAX_SUBJECT:
            raise ValueError(f"the subject {self.subject!r} is longer than {MAX_SUBJECT} characters")
        object.__setattr__(self, "event_id", str(uuid7()))
        object.__setattr__(self, "occurred_at", clock.now())

    @classmethod
    def cloudevents_type(cls) -> str:
        return f"{TYPE_PREFIX}{cls.EVENT_TYPE}.v{cls.VERSION}"

    @classmethod
    def source(cls) -> str:
        return f"/mulearn/{cls.PRODUCER}"

    @classmethod
    def payload_fields(cls) -> tuple[str, ...]:
        """The fields that go in data: the subclass's own, not the base class's."""
        base = {field.name for field in dataclasses.fields(IntegrationEvent)}
        return tuple(field.name for field in dataclasses.fields(cls) if field.name not in base)

    @property
    def subject(self) -> str:
        return f"{self.aggregate_type}:{self.aggregate_id}"

    def to_envelope(self, *, causation_id: str | None = None) -> dict:
        return {
            "specversion": SPEC_VERSION,
            "id": self.event_id,
            "source": self.source(),
            "type": self.cloudevents_type(),
            "subject": self.subject,
            "time": rfc3339(self.occurred_at),
            "datacontenttype": CONTENT_TYPE,
            "traceparent": None,
            "correlationid": current_request_id(),
            "causationid": causation_id,
            "data": {name: plain(getattr(self, name)) for name in self.payload_fields()},
        }


def metadata_problems(cls) -> list[str]:
    """What's wrong with a subclass's EVENT_TYPE, VERSION and PRODUCER."""
    problems = []
    event_type = getattr(cls, "EVENT_TYPE", None)
    version = getattr(cls, "VERSION", None)
    producer = getattr(cls, "PRODUCER", None)
    if not isinstance(producer, str) or not NAME.fullmatch(producer):
        problems.append(f"PRODUCER must be the producing module's name, not {producer!r}")
    elif len(f"/mulearn/{producer}") > MAX_SOURCE:
        problems.append(f"PRODUCER {producer!r} is too long for the {MAX_SOURCE}-character source")
    match = EVENT_TYPE.fullmatch(event_type) if isinstance(event_type, str) else None
    if match is None:
        problems.append(
            f"EVENT_TYPE must be <module>.<event>, such as contributions.submission_approved, not {event_type!r}"
        )
    elif match["producer"] != producer:
        problems.append(f"EVENT_TYPE {event_type!r} must start with its PRODUCER, {producer!r}")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        problems.append(f"VERSION must be a whole number from 1, not {version!r}")
    return problems
