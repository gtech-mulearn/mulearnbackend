"""Fitness function: event payloads carry ids and facts only (issue 0060, ADR-035, ADR-052).

Every IntegrationEvent subclass a module declares (in modules/<name>/contracts.py) is checked:
- it is a dataclass itself, so its fields are what goes in data;
- no field reuses an envelope attribute name;
- no field name looks personal: email, phone, name, muid, address or dob.

There is no allowlist. The μCoin events' muid exception is on hold with that integration
(ADR-054), so none is allowed. This file is on the two-reviewer list (scripts/two_reviewers.py):
letting a personal field through is a privacy decision.
"""

import dataclasses
import importlib
import importlib.util
import pkgutil

import modules
from building_blocks.messaging.events import ENVELOPE_NAMES, IntegrationEvent

# Personal as a whole word of a snake_case name: first_name, home_address, dob.
PERSONAL_WORDS = frozenset({"email", "phone", "name", "muid", "address", "dob"})
# Personal anywhere in a name: emailid, phonenumber, user_muid.
PERSONAL_PARTS = ("email", "phone", "muid")


def import_contracts():
    for info in pkgutil.iter_modules(modules.__path__):
        if info.ispkg and importlib.util.find_spec(f"modules.{info.name}.contracts"):
            importlib.import_module(f"modules.{info.name}.contracts")


def subclasses(cls=IntegrationEvent):
    for subclass in cls.__subclasses__():
        yield subclass
        yield from subclasses(subclass)


def declared_events():
    """The events modules declare. Events that tests define for themselves aren't checked."""
    import_contracts()
    return sorted(
        (cls for cls in subclasses() if cls.__module__.startswith("modules.") and ".tests" not in cls.__module__),
        key=lambda cls: f"{cls.__module__}.{cls.__qualname__}",
    )


def looks_personal(field: str) -> bool:
    lowered = field.lower()
    return bool(PERSONAL_WORDS & set(lowered.split("_"))) or any(part in lowered for part in PERSONAL_PARTS)


def payload_problems(cls) -> list[str]:
    where = f"{cls.__module__}.{cls.__qualname__}"
    if "__dataclass_fields__" not in vars(cls):
        return [f"{where} isn't decorated with @dataclass(frozen=True), so its fields aren't in its payload"]
    problems = []
    for field in cls.payload_fields():
        if field in ENVELOPE_NAMES:
            problems.append(f"{where}.{field} reuses an envelope attribute name")
        if looks_personal(field):
            problems.append(f"{where}.{field} looks personal: payloads carry ids and facts only (ADR-052)")
    return problems


def test_every_event_payload_carries_ids_and_facts_only():
    problems = [problem for cls in declared_events() for problem in payload_problems(cls)]

    assert not problems, "\n".join(problems)


def planted(**fields):
    namespace = {
        "__annotations__": dict.fromkeys(fields, str),
        "EVENT_TYPE": "planted.happened",
        "VERSION": 1,
        "PRODUCER": "planted",
    }
    return dataclasses.dataclass(frozen=True)(type("Planted", (IntegrationEvent,), namespace))


def test_an_event_with_ids_and_facts_passes():
    assert payload_problems(planted(user_id=str, amount=int, period=str)) == []


def test_an_event_with_an_email_field_fails():
    assert payload_problems(planted(user_id=str, email=str)) == [
        f"{__name__}.Planted.email looks personal: payloads carry ids and facts only (ADR-052)"
    ]


def test_an_event_with_a_muid_field_fails():
    assert [problem.split(" ")[0].rsplit(".", 1)[1] for problem in payload_problems(planted(muid=str))] == ["muid"]


def test_personal_looking_names_are_caught():
    caught = [
        name
        for name in ("full_name", "phone_number", "emailid", "home_address", "dob", "user_muid")
        if looks_personal(name)
    ]
    passed = [
        name
        for name in ("user_id", "entry_id", "amount", "period", "task_scope_path", "hashtag")
        if looks_personal(name)
    ]

    assert (len(caught), passed) == (6, [])


def test_an_event_reusing_an_envelope_name_fails():
    assert [problem.split(" ", 1)[1] for problem in payload_problems(planted(type=str, time=str))] == [
        "reuses an envelope attribute name",
        "reuses an envelope attribute name",
    ]


def test_an_event_that_isnt_a_dataclass_fails():
    namespace = {
        "__annotations__": {"user_id": str},
        "EVENT_TYPE": "planted.happened",
        "VERSION": 1,
        "PRODUCER": "planted",
    }
    undecorated = type("Undecorated", (IntegrationEvent,), namespace)

    assert payload_problems(undecorated) == [
        f"{__name__}.Undecorated isn't decorated with @dataclass(frozen=True), so its fields aren't in its payload"
    ]
