"""Shared helpers for tests that need real tables for managed=False models.

Run ONLY with the in-memory SQLite environment (see test_push_db.py); the
class refuses to touch any other database.
"""
from datetime import timedelta

import jwt
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from db.user import Role, User, UserRoleLink


def with_dependencies(models: list) -> list:
    """Models plus every model they reference through forward FKs, in an
    order where each table is created after the tables it points at."""
    ordered, seen = [], set()

    def visit(model):
        if model in seen:
            return
        seen.add(model)
        for f in model._meta.fields:
            target = getattr(f, "related_model", None)
            if f.is_relation and target and target is not model:
                visit(target)
        ordered.append(model)

    for m in models:
        visit(m)
    return ordered


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
class UnmanagedDbTestCase(TransactionTestCase):
    MODELS: list = []
    _tables: list = []      # tables this class created (and drops again)
    _all_tables: list = []  # every table its models use, managed ones too

    @classmethod
    def setUpClass(cls):
        assert "sqlite" in settings.DATABASES["default"]["ENGINE"], (
            "run with the in-memory SQLite env"
        )
        super().setUpClass()
        # Managed models already have tables from the test database's
        # migrations; only create (and later drop) the ones that are missing.
        existing = set(connection.introspection.table_names())
        cls._all_tables = with_dependencies(cls.MODELS)
        cls._tables = [m for m in cls._all_tables if m._meta.db_table not in existing]
        with connection.schema_editor() as editor:
            for model in cls._tables:
                editor.create_model(model)

    @classmethod
    def _clear_rows(cls):
        """Empty every table the models use. TransactionTestCase's flush skips
        managed=False tables, and can't empty a managed table (district) while
        an unmanaged one (organization) still points at it, so clear them all
        here with foreign-key checks off. Plain SQL: an ORM delete() would
        follow cascades into tables not created here."""
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA foreign_keys = OFF")
            try:
                for model in reversed(cls._all_tables):
                    cursor.execute(f'DELETE FROM "{model._meta.db_table}"')
            finally:
                cursor.execute("PRAGMA foreign_keys = ON")

    @classmethod
    def tearDownClass(cls):
        cls._clear_rows()
        with connection.schema_editor() as editor:
            for model in reversed(cls._tables):
                editor.delete_model(model)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self._clear_rows()
        cache.clear()


def make_user(user_id: str, verified: dict[str, bool] | None = None) -> User:
    """A user plus one role link per {title: verified} entry."""
    user = User.objects.create(
        id=user_id,
        full_name=user_id,
        email=f"{user_id}@test.invalid",
        muid=f"{user_id}@mulearn",
    )
    for title, is_verified in (verified or {}).items():
        role = Role.objects.filter(title=title).first() or Role.objects.create(
            id=f"role-{title}", title=title, updated_by=user, created_by=user
        )
        UserRoleLink.objects.create(
            user=user, role=role, verified=is_verified, created_by=user
        )
    return user


def bearer(user_id: str, roles: list[str]) -> str:
    """Authorization header value carrying a real signed JWT."""
    expiry = (timezone.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S%z")
    token = jwt.encode(
        {"id": user_id, "muid": f"{user_id}@mulearn", "expiry": expiry,
         "roles": list(roles), "tokenType": "access"},
        settings.SECRET_KEY,
        algorithm="HS256",
    )
    return f"Bearer {token}"
