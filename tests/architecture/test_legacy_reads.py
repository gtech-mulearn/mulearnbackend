"""Fitness function: a module's read of another module's table can't write (issue 0081).

Every [reads] entry in tests/architecture/allowlists/legacy_writers.toml names a model that
exists, is unmanaged, and refuses save() and delete(), and whose default manager refuses the
bulk writes that skip both, so a transitional read never turns into a write to a table the
module doesn't own.
"""

import importlib
from pathlib import Path

import pytest
from django.db import models

from tests.schema.enum_parity import tomllib

ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = ROOT / "tests" / "architecture" / "allowlists" / "legacy_writers.toml"


def read_entries() -> list[str]:
    with ALLOWLIST.open("rb") as file:
        return tomllib.load(file)["reads"]["models"]


def resolve(entry: str):
    """ "modules/x/data/y.py::Model" -> the model class."""
    path, _, name = entry.partition("::")
    module = importlib.import_module(path.removesuffix(".py").replace("/", "."))
    return getattr(module, name)


def test_each_listed_read_is_named_by_its_path():
    # The list empties as owners' public.py offer the reads; until then each entry must resolve.
    for entry in read_entries():
        path, separator, name = entry.partition("::")
        assert separator and path.endswith(".py") and (ROOT / path).is_file() and name.isidentifier(), entry


@pytest.mark.parametrize("entry", read_entries())
def test_each_listed_read_exists_and_is_unmanaged(entry):
    model = resolve(entry)

    assert issubclass(model, models.Model)
    assert model._meta.managed is False


@pytest.mark.parametrize("entry", read_entries())
def test_each_listed_read_refuses_to_write(entry):
    row = resolve(entry)()

    with pytest.raises(TypeError):
        row.save()
    with pytest.raises(TypeError):
        row.delete()


@pytest.mark.parametrize("entry", read_entries())
def test_each_listed_read_refuses_bulk_writes(entry):
    model = resolve(entry)
    rows = model.objects.all()

    # Each raises before it builds a query, so no database is needed.
    for write in (
        lambda: rows.update(pk=None),
        lambda: rows.delete(),
        lambda: model.objects.bulk_create([model()]),
        lambda: model.objects.bulk_update([model()], ["pk"]),
    ):
        with pytest.raises(TypeError):
            write()
