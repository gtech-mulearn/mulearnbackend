"""Fitness function: no new code writes karma_activity_log or wallet outside contributions (issue 0095).

contributions owns both tables (ADR-038). The [writers] section of
tests/architecture/allowlists/legacy_writers.toml lists the functions that still write them
directly; legacy_writers_scan.py finds the writes it recognises (its docstring says which, and what
stays out of reach). A writer not listed fails, so a new one is routed through
modules.contributions.public instead, and so does a listed entry that no longer writes, so the
list only shrinks as issues 0096-0099 move the writers.
"""

import ast
from functools import cache
from pathlib import Path

import pytest
from django.apps import apps

from db.task import KarmaActivityLog, Wallet
from tests.architecture import legacy_writers_scan as scan
from tests.schema.enum_parity import tomllib

ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = ROOT / "tests" / "architecture" / "allowlists" / "legacy_writers.toml"


def listed() -> dict[str, list[str]]:
    with ALLOWLIST.open("rb") as file:
        return tomllib.load(file)["writers"]


def related() -> dict[str, str]:
    """Each reverse relation to the two models (user.wallet_user), to the model's table."""
    accessors = {}
    for model in (KarmaActivityLog, Wallet):
        for field in model._meta.fields:
            if field.is_relation:
                accessors[field.remote_field.get_accessor_name()] = model._meta.db_table
    return accessors


@cache
def found() -> dict[str, set[str]]:
    return scan.writers(ROOT, related())


def test_the_scan_knows_the_tables_the_models_map():
    assert {model.__name__: model._meta.db_table for model in (KarmaActivityLog, Wallet)} == scan.MODELS
    assert related()["wallet_user"] == "wallet"


def test_only_the_listed_functions_write_karma_activity_log_or_wallet():
    writers = listed()
    allowed = [*writers["functions"], *writers["coin"]]
    assert len(allowed) == len(set(allowed)), "an entry is listed twice"

    new = sorted(set(found()) - set(allowed))
    stale = sorted(set(allowed) - set(found()))
    assert not new, (
        "These functions write karma_activity_log or wallet directly. Call modules.contributions.public "
        f"instead (ADR-038): {new}"
    )
    assert not stale, f"These listed functions no longer write the tables: remove them from {ALLOWLIST.name}: {stale}"


def test_no_other_model_maps_the_tables():
    # The scan follows db.task's two models; contributions' own rows are the owner's.
    mapped = sorted(
        f"{model._meta.app_label}.{model.__name__}"
        for model in apps.get_models(include_auto_created=True)
        if model._meta.db_table in scan.MODELS.values()
    )
    assert mapped == [
        "contributions.KarmaActivityLogRow",
        "contributions.WalletRow",
        "db.KarmaActivityLog",
        "db.Wallet",
    ]


def test_the_coin_writer_writes_only_the_wallet():
    for entry in listed()["coin"]:
        assert found().get(entry) == {"wallet"}, entry


COIN_COLUMNS = {"coin", "updated_at", "updated_by", "updated_by_id"}


def written_columns(call: ast.Call) -> set[str] | None:
    """The columns a save(update_fields=[...]) or update(column=...) writes; None for every column."""
    if call.func.attr == "update":
        return {keyword.arg for keyword in call.keywords}
    for keyword in call.keywords:
        if keyword.arg == "update_fields" and isinstance(keyword.value, (ast.List, ast.Tuple, ast.Set)):
            return {element.value for element in keyword.value.elts if isinstance(element, ast.Constant)}
    return None


# Referral.post saves the whole wallet row it read, karma included, until issue 0099 names only coin.
@pytest.mark.xfail(strict=True, reason="Referral.post saves the whole wallet row (issue 0099)")
def test_the_coin_writer_writes_no_column_but_the_coin():
    for entry in listed()["coin"]:
        path, _, qualified = entry.partition("::")
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8-sig"))
        node = tree
        for name in qualified.split("."):
            node = next(child for child in node.body if getattr(child, "name", None) == name)
        writes = [
            call
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr in {"save", "update"}
        ]
        assert writes, entry
        for call in writes:
            columns = written_columns(call)
            assert columns is not None and columns <= COIN_COLUMNS, f"{entry} line {call.lineno} writes {columns}"


# The scan itself, on code written for each case


RELATED = {"wallet_user": "wallet", "karma_activity_log_user": "karma_activity_log"}


def writers_in(source: str, relative: str = "api/probe/views.py") -> dict[str, set[str]]:
    return scan.file_writers(source, relative, RELATED)


@pytest.mark.parametrize(
    "body",
    [
        "Wallet.objects.filter(user_id=u).update(karma=1)",
        "Wallet.objects.create(user_id=u)",
        "Wallet(user_id=u).save()",
        "wallet = Wallet.objects.get(user_id=u)\n    wallet.karma += 1\n    wallet.save()",
        "wallet, _ = Wallet.objects.get_or_create(user_id=u)\n    wallet.save()",
        "for wallet in Wallet.objects.filter(user_id=u):\n        wallet.delete()",
        "[w.save() for w in Wallet.objects.all()]",
        "wallet = Wallet.objects.filter(user_id=u).first() or Wallet(user_id=u)\n    wallet.save()",
        "rows = [Wallet(user_id=x) for x in u]\n    for row in rows:\n        row.save()",
        "u.wallet_user.save()",
        "wallet = u.wallet_user\n    wallet.save()",
        "cursor.execute('UPDATE `wallet` SET karma = karma + 1 WHERE user_id = %s', [u])",
        "cursor.execute('UPDATE wallet w SET w.karma = 0')",
        "cursor.execute('UPDATE user u JOIN wallet w ON w.user_id = u.id SET w.karma = 0')",
        "cursor.execute('DELETE w FROM wallet w WHERE w.karma < 0')",
        "cursor.execute('INSERT INTO mulearn.wallet (id) VALUES (%s)', [u])",
        "cursor.execute('INSERT wallet (id) VALUES (%s)', [u])",
        "cursor.execute('TRUNCATE TABLE wallet')",
        "cursor.execute('DELETE w FROM wallet w')",
        "cursor.execute('DELETE FROM w USING wallet AS w WHERE w.karma < 0')",
        "cursor.execute('DELETE LOW_PRIORITY FROM wallet ORDER BY karma LIMIT 10')",
        "cursor.execute('INSERT INTO wallet SELECT * FROM wallet_archive')",
        "cursor.execute('UPDATE wallet ' + 'SET karma = 0')",
        "cursor.execute(f'UPDATE wallet SET karma = {u}')",
        "w = get_object_or_404(Wallet, user_id=u)\n    w.save()",
        "ws = list(Wallet.objects.filter(user_id=u))\n    for w in ws:\n        w.save()",
        "{w.user_id: w for w in Wallet.objects.all()}[u].save()",
        "w = getattr(u, 'wallet_user', None)\n    w.save()",
        "apps.get_model('db', 'Wallet').objects.filter(user_id=u).update(karma=0)",
        "W = apps.get_model('db.Wallet')\n    W.objects.create(user_id=u)",
        "Wallet.objects.values('id').update(karma=0)",
        "cursor.execute('''\n        DELETE FROM wallet WHERE user_id = %s''', [u])",
    ],
)
def test_a_write_to_wallet_is_found(body):
    source = f"from db.task import Wallet\n\n\ndef credit(u, cursor):\n    {body}\n"

    assert writers_in(source) == {"api/probe/views.py::credit": {"wallet"}}


@pytest.mark.parametrize(
    "imports, model",
    [
        ("from db.task import KarmaActivityLog as Log", "Log"),
        ("from db import task", "task.KarmaActivityLog"),
        ("from db import task as legacy", "legacy.KarmaActivityLog"),
        ("import db.task", "db.task.KarmaActivityLog"),
    ],
)
def test_a_model_imported_any_way_is_followed(imports, model):
    source = f"{imports}\n\n\ndef log(u):\n    {model}.objects.bulk_create([{model}(user_id=u)])\n"

    assert writers_in(source) == {"api/probe/views.py::log": {"karma_activity_log"}}


def test_a_method_a_nested_function_and_a_closure_are_named_for_where_they_write():
    source = """from db.task import Wallet


class Probe:
    def post(self, request):
        self.wallet = Wallet.objects.get(user_id=request.user_id)
        self.wallet.save()

    def get(self, request):
        wallet = Wallet.objects.get(user_id=request.user_id)

        def credit():
            wallet.save()

        credit()
"""
    assert writers_in(source) == {
        "api/probe/views.py::Probe.post": {"wallet"},
        "api/probe/views.py::Probe.get.credit": {"wallet"},
    }


@pytest.mark.parametrize("annotation", ["Wallet", '"Wallet"', "Wallet | None", "Optional[Wallet]", "list[Wallet]"])
def test_a_name_annotated_with_the_model_is_followed(annotation):
    source = (
        f"from db.task import Wallet\n\n\ndef credit(wallet: {annotation}, u):\n    wallet.save()\n"
        f"    other: {annotation} = helper(u)\n    other.save()\n"
    )

    assert writers_in(source) == {"api/probe/views.py::credit": {"wallet"}}


@pytest.mark.parametrize(
    "write",
    [
        "(await Wallet.objects.aget(user_id=u)).asave()",
        "(await Wallet.objects.filter(user_id=u).afirst()).adelete()",
        "Wallet.objects.filter(user_id=u).aupdate(karma=0)",
        "Wallet.objects.acreate(user_id=u)",
    ],
)
def test_an_async_write_is_found(write):
    source = f"from db.task import Wallet\n\n\nasync def credit(u):\n    await {write}\n"

    assert writers_in(source) == {"api/probe/views.py::credit": {"wallet"}}


def test_a_star_import_and_a_module_level_queryset_are_followed():
    source = """from db.task import *

NEGATIVE = Wallet.objects.filter(karma__lt=0)


def reset():
    NEGATIVE.update(karma=0)
"""
    assert writers_in(source) == {"api/probe/views.py::reset": {"wallet"}}


def test_a_view_s_model_and_queryset_and_attributes_set_in_another_method_are_followed():
    source = """from db.task import KarmaActivityLog, Wallet


class LogView:
    model = KarmaActivityLog

    def delete(self, request):
        self.get_queryset().filter(user_id=request.user_id).delete()


class WalletView:
    queryset = Wallet.objects.all()

    def __init__(self, user):
        self.wallet = Wallet.objects.get(user_id=user)

    def post(self, request):
        self.wallet.save()

    def put(self, request):
        self.get_object().save()
"""
    assert writers_in(source) == {
        "api/probe/views.py::LogView.delete": {"karma_activity_log"},
        "api/probe/views.py::WalletView.post": {"wallet"},
        "api/probe/views.py::WalletView.put": {"wallet"},
    }


def test_reads_are_not_writes():
    source = '''"""UPDATE wallet SET karma = 0 in a docstring is no write."""
from db.task import KarmaActivityLog, Wallet


class Profile:
    def get(self, user, serializer):
        karma = Wallet.objects.get(user_id=user).karma
        totals = Wallet.objects.filter(user_id=user).values("karma").first()
        totals.update({"rank": 1})
        rows = KarmaActivityLog.objects.filter(user_id=user).values_list("karma", flat=True)
        user.save()
        self.user = user
        self.user.save()
        serializer.update(user, {"karma": karma})
        logger.info("Could not update wallet for %s", user)
        return rows
'''
    assert writers_in(source) == {}


@pytest.mark.parametrize(
    "body",
    [
        "w = Wallet.objects.get(user_id=u)\n    w.user.save()",
        "Wallet.objects.get(user_id=u).user.save()",
        "log = KarmaActivityLog.objects.get(id=u)\n    log.task.save()",
        "cursor.execute('SELECT karma FROM wallet WHERE user_id = %s', [u])",
        "cursor.execute('INSERT INTO archive SELECT * FROM wallet')",
        "cursor.execute('INSERT INTO archive (karma) SELECT karma FROM wallet WHERE user_id = %s', [u])",
        "cursor.execute('REPLACE INTO archive VALUES ((SELECT karma FROM wallet LIMIT 1))')",
        "cursor.execute('UPDATE archive SET karma = (SELECT karma FROM wallet WHERE user_id = %s)', [u])",
        "cursor.execute('DELETE FROM archive WHERE user_id IN (SELECT user_id FROM karma_activity_log)')",
        "logger.info('Truncate wallet names to 20 characters')",
        "logger.info('Update wallet settings later')",
    ],
)
def test_a_row_s_foreign_key_and_reads_are_not_the_table(body):
    source = f"from db.task import KarmaActivityLog, Wallet\n\n\ndef show(u, cursor, logger):\n    {body}\n"

    assert writers_in(source) == {}


def test_a_parameter_hides_the_outer_name_it_shares():
    source = """from db.task import Wallet


def outer(u):
    item = Wallet.objects.get(user_id=u)

    def save_form(item):
        item.save()

    return save_form
"""
    assert writers_in(source) == {}


def test_an_attribute_set_from_a_row_does_not_mark_its_owner():
    source = """from db.task import Wallet


def show(profile, user):
    profile.karma = Wallet.objects.get(user_id=user).karma
    profile.wallet = Wallet.objects.get(user_id=user)
    profile.save()
"""
    assert writers_in(source) == {}


def test_code_outside_a_function_is_the_module():
    source = "from db.task import Wallet\n\nWallet.objects.filter(karma__lt=0).update(karma=0)\n"

    assert writers_in(source) == {"api/probe/views.py::<module>": {"wallet"}}


@pytest.mark.parametrize(
    "relative",
    [
        "modules/contributions/services/commands.py",
        "api/probe/tests/test_views.py",
        "tests/characterization/factories.py",
        "mu_celery/test_board.py",
        "api/probe/conftest.py",
        "alter-scripts/alter-1.43.py",
        ".venv/lib/django/db.py",
    ],
)
def test_the_owner_tests_and_alter_scripts_are_not_scanned(relative):
    assert not scan.is_scanned(relative)


@pytest.mark.parametrize("relative", ["utils/karma.py", "scripts/fix_wallets.py", "modules/events/services/x.py"])
def test_the_rest_of_the_backend_is_scanned(relative):
    assert scan.is_scanned(relative)
