"""Fitness function: a module's models never relate to another module's model (issue 0024, ADR-038).

A ForeignKey, OneToOneField or ManyToManyField under modules/<name>/data/ may only point at a model
of the same module; a reference to another module's row (or to a legacy model) is an id column. The
database keeps the foreign key. Reads the source with ast; it never imports the models it checks.

A target counts as the same module when it is "self", a bare model name, a "<name>.Model" string
(a module's app label is its name), a class defined in the same file, or a class imported from
modules.<name> (absolute or relative). Anything else, including a target the scan can't resolve,
fails.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

RELATIONS = {"ForeignKey", "OneToOneField", "ManyToManyField"}
RULE = (
    "a ForeignKey, OneToOneField or ManyToManyField may only point at a model in the same module; "
    "reference another module's row with an id column (docs/architecture/04-module-rules.md, ADR-038)"
)


def package_of(relative: Path) -> list[str]:
    """The dotted package of a file, as parts: modules/events/data/models.py -> modules.events.data."""
    return list(relative.parent.parts)


def imported_names(tree: ast.Module, package: list[str]) -> dict[str, str]:
    """Each name a module-level import binds, mapped to the dotted path it comes from."""
    names = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    names[alias.asname] = alias.name
                else:
                    top = alias.name.split(".")[0]
                    names[top] = top
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            source = ".".join([*base, *(node.module.split(".") if node.module else [])])
            for alias in node.names:
                if alias.name != "*":
                    names[alias.asname or alias.name] = f"{source}.{alias.name}"
    return names


def dotted(node: ast.expr) -> list[str] | None:
    """a.b.C as ["a", "b", "C"]; None for anything that isn't a name or an attribute chain."""
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        parts = dotted(node.value)
        return parts + [node.attr] if parts else None
    return None


def relation_kind(call: ast.Call, imports: dict[str, str]) -> str | None:
    parts = dotted(call.func)
    if not parts:
        return None
    if len(parts) == 1:
        parts = imports.get(parts[0], parts[0]).split(".")
    return parts[-1] if parts[-1] in RELATIONS else None


def target_of(call: ast.Call) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == "to":
            return keyword.value
    return call.args[0] if call.args else None


def same_module(target: ast.expr | None, module: str, imports: dict[str, str], classes: set[str]) -> tuple[bool, str]:
    """Whether the target is a model of `module`, and how to name the target in a failure."""
    if isinstance(target, ast.Constant) and isinstance(target.value, str):
        label = target.value.split(".")[0] if "." in target.value else module
        return label == module, repr(target.value)
    parts = dotted(target) if target is not None else None
    if not parts:
        return False, "a target the scan can't resolve"
    if len(parts) == 1 and parts[0] in classes:
        return True, parts[0]
    if parts[0] not in imports:
        return False, f"{'.'.join(parts)} (not defined or imported in this file)"
    origin = ".".join([imports[parts[0]], *parts[1:]])
    return origin.startswith(f"modules.{module}."), origin


def file_violations(path: Path, root: Path, module: str) -> list[str]:
    relative = path.relative_to(root)
    # utf-8-sig: a file saved with a byte-order mark (some Windows editors add one) still parses.
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=relative.as_posix())
    imports = imported_names(tree, package_of(relative))
    classes = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        kind = relation_kind(node, imports)
        if kind is None:
            continue
        ok, target = same_module(target_of(node), module, imports, classes)
        if not ok:
            found.append(f"{relative.as_posix()}:{node.lineno}: {kind} to {target} from module {module!r}: {RULE}")
    return found


def cross_module_relations(root: Path) -> list[str]:
    """One "path:line: ..." line per relation under modules/*/data/ that leaves its module."""
    found = []
    for data in sorted((root / "modules").glob("*/data")):
        module = data.parent.name
        for path in sorted(data.rglob("*.py")):
            if "__pycache__" not in path.parts:
                found += file_violations(path, root, module)
    return found


def test_no_model_relates_to_another_module():
    found = cross_module_relations(ROOT)

    assert not found, "\n".join(found)


def write_models(root: Path, module: str, source: str, relative: str = "data/models.py") -> None:
    path = root / "modules" / module / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def lines(found: list[str]) -> list[str]:
    return [line.split(": ")[0] for line in found]


def test_relations_inside_the_module_pass(tmp_path):
    write_models(
        tmp_path,
        "events",
        "from django.db import models\n"
        "from django.db.models import ForeignKey\n"
        "from modules.events.data.venues import Venue\n"
        "from .tags import Tag\n"
        "class Event(models.Model):\n"
        "    venue = ForeignKey(Venue, on_delete=models.CASCADE)\n"
        "    parent = models.ForeignKey('self', on_delete=models.CASCADE)\n"
        "    series = models.OneToOneField('Series', on_delete=models.CASCADE)\n"
        "    host = models.ForeignKey(to='events.Host', on_delete=models.CASCADE)\n"
        "    tags = models.ManyToManyField(Tag)\n"
        "    organiser = models.ForeignKey(Organiser, on_delete=models.CASCADE)\n"
        "    owner_id = models.CharField(max_length=36)\n"
        "class Organiser(models.Model):\n"
        "    pass\n",
    )

    assert cross_module_relations(tmp_path) == []


def test_relations_to_other_modules_and_legacy_models_are_found(tmp_path):
    write_models(
        tmp_path,
        "events",
        "from django.conf import settings\n"
        "from django.db import models\n"
        "import modules.people.data.models as people\n"
        "from db.user import User\n"
        "from modules.karma.data.models import Wallet as KarmaWallet\n"
        "class Event(models.Model):\n"
        "    created_by = models.ForeignKey(User, on_delete=models.CASCADE)\n"
        "    wallet = models.OneToOneField(KarmaWallet, on_delete=models.CASCADE)\n"
        "    attendees = models.ManyToManyField('people.Person')\n"
        "    profile = models.ForeignKey(people.Profile, on_delete=models.CASCADE)\n"
        "    approver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)\n"
        "    org = models.ForeignKey(to='organizations.Org', on_delete=models.CASCADE)\n",
    )

    found = cross_module_relations(tmp_path)

    assert lines(found) == [f"modules/events/data/models.py:{line}" for line in range(7, 13)]
    assert "ForeignKey to db.user.User" in found[0]
    assert "OneToOneField to modules.karma.data.models.Wallet" in found[1]
    assert "ManyToManyField to 'people.Person'" in found[2]
    assert all("an id column" in line for line in found)


def test_a_relation_whose_target_cannot_be_resolved_is_found(tmp_path):
    write_models(
        tmp_path,
        "events",
        "from django.db import models\n"
        "from modules.people.data.models import *\n"
        "class Event(models.Model):\n"
        "    person = models.ForeignKey(Person, on_delete=models.CASCADE)\n"
        "    other = models.ForeignKey(**options)\n",
    )

    assert lines(cross_module_relations(tmp_path)) == [
        "modules/events/data/models.py:4",
        "modules/events/data/models.py:5",
    ]


def test_every_file_under_data_is_scanned(tmp_path):
    write_models(
        tmp_path,
        "karma",
        "from django.db import models\n"
        "class Entry(models.Model):\n"
        "    event = models.ForeignKey('events.Event', on_delete=models.CASCADE)\n",
        relative="data/models/ledger.py",
    )

    assert lines(cross_module_relations(tmp_path)) == ["modules/karma/data/models/ledger.py:3"]


def test_a_two_level_relative_import_inside_the_module_passes(tmp_path):
    # From modules/events/data/models.py, "..venues" is modules.events.venues: the same module.
    write_models(
        tmp_path,
        "events",
        "from django.db import models\nfrom ..venues import Venue\n"
        "class Event(models.Model):\n    venue = models.ForeignKey(Venue, on_delete=models.CASCADE)\n",
    )

    assert cross_module_relations(tmp_path) == []


def test_a_module_whose_name_starts_with_this_one_is_another_module(tmp_path):
    write_models(
        tmp_path,
        "events",
        "from django.db import models\nfrom modules.events_archive.data.models import Old\n"
        "class Event(models.Model):\n    old = models.ForeignKey(Old, on_delete=models.CASCADE)\n",
    )

    assert len(cross_module_relations(tmp_path)) == 1


def test_a_file_saved_with_a_byte_order_mark_is_still_scanned(tmp_path):
    write_models(
        tmp_path,
        "events",
        "\ufefffrom django.db import models\nfrom db.user import User\n"
        "class Event(models.Model):\n    user = models.ForeignKey(User, on_delete=models.CASCADE)\n",
    )

    assert len(cross_module_relations(tmp_path)) == 1
