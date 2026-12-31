"""Security audit P1.1 / H15: a token of a suspended or deleted user is refused.

The authserver already refuses to refresh tokens of suspended users, but the
backend accepted their access tokens. Now every main token check also reads
the account (exists, not suspended), cached per user for a minute.

Real tables in in-memory SQLite. Run with the SQLite environment only:

    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \
    python -m pytest utils/tests/test_account_check.py -p no:cacheprovider
"""
from unittest import mock

import pytest
from django.db import connection
from django.db.models.signals import post_delete
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from db.user import Role, User, UserRoleLink
from utils import permission
from utils.exception import UnauthorizedAccessException
from utils.permission import (
    CustomizePermission,
    JWTUtils,
    authenticated_payload,
    invalidate_verified_roles,
    user_account_state,
)
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user

factory = APIRequestFactory()


def req(user_id):
    return factory.get("/x/", HTTP_AUTHORIZATION=bearer(user_id, []))


class Protected(APIView):
    permission_classes = [CustomizePermission]

    def get(self, request):
        return Response({"id": JWTUtils.fetch_user_id(request)})


@pytest.mark.real_account_check
class AccountCheckTests(UnmanagedDbTestCase):
    MODELS = [User, Role, UserRoleLink]

    def assertRefused(self, user_id):
        with self.assertRaises(UnauthorizedAccessException) as ctx:
            authenticated_payload(req(user_id))
        self.assertEqual(ctx.exception.detail["statusCode"], 1000)

    def assertAccepted(self, user_id):
        self.assertEqual(authenticated_payload(req(user_id))["id"], user_id)

    # -------------------------------------------------- states

    def test_active_user_is_accepted(self):
        make_user("u-active")
        self.assertAccepted("u-active")
        self.assertEqual(user_account_state("u-active"), "active")

    def test_user_suspended_with_a_date_is_refused(self):
        user = make_user("u-susp")
        User.every.filter(pk=user.pk).update(suspended_at=timezone.now())
        self.assertRefused("u-susp")
        self.assertEqual(user_account_state("u-susp"), "suspended")

    def test_user_suspended_by_an_admin_without_a_date_is_refused(self):
        admin = make_user("u-admin")
        make_user("u-susp2")
        User.every.filter(pk="u-susp2").update(suspended_by=admin)
        self.assertRefused("u-susp2")

    def test_unknown_user_is_refused(self):
        self.assertRefused("u-nobody")
        self.assertEqual(user_account_state("u-nobody"), "missing")

    def test_protected_view_refuses_a_suspended_user(self):
        make_user("u-view")
        ok = Protected.as_view()(req("u-view"))
        self.assertEqual(ok.status_code, 200)
        User.every.filter(pk="u-view").update(suspended_at=timezone.now())
        invalidate_verified_roles("u-view")
        refused = Protected.as_view()(req("u-view"))
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.data["statusCode"], 1000)

    # -------------------------------------------------- the cache follows the row

    def test_suspending_through_the_orm_applies_at_once(self):
        user = make_user("u-orm")
        self.assertAccepted("u-orm")  # "active" is now cached
        user = User.every.get(pk=user.pk)
        user.suspended_at = timezone.now()
        user.save()
        self.assertRefused("u-orm")

    def test_unsuspending_through_the_orm_applies_at_once(self):
        user = make_user("u-back")
        User.every.filter(pk=user.pk).update(suspended_at=timezone.now())
        self.assertRefused("u-back")  # "suspended" is now cached
        user = User.every.get(pk=user.pk)
        user.suspended_at = None
        user.save()
        self.assertAccepted("u-back")

    def test_deleting_a_user_applies_at_once(self):
        user = make_user("u-gone")
        self.assertAccepted("u-gone")
        # A real delete cascades into tables this test does not create, so the
        # row goes in SQL and the signal Django sends per deleted row is sent
        # by hand.
        with connection.cursor() as cursor:
            cursor.execute('DELETE FROM "user_role_link" WHERE user_id = %s', ["u-gone"])
            cursor.execute(f'DELETE FROM "{User._meta.db_table}" WHERE id = %s', ["u-gone"])
        post_delete.send(sender=User, instance=user, using="default", origin=user)
        self.assertRefused("u-gone")

    def test_suspension_in_raw_sql_applies_when_the_cache_entry_expires(self):
        make_user("u-sql")
        self.assertAccepted("u-sql")
        User.every.filter(pk="u-sql").update(suspended_at=timezone.now())  # no signal
        self.assertAccepted("u-sql")  # still the cached "active", for up to the TTL
        permission.cache.clear()  # the TTL passing
        self.assertRefused("u-sql")

    def test_the_cache_ttl_is_one_minute(self):
        make_user("u-ttl")
        with mock.patch.object(permission.cache, "set", wraps=permission.cache.set) as set_:
            user_account_state("u-ttl")
        ttls = [c.args[2] for c in set_.call_args_list if c.args[0].startswith("account_state:")]
        self.assertEqual(ttls, [60])

    def test_role_invalidation_also_refreshes_the_account_state(self):
        make_user("u-shared")
        self.assertAccepted("u-shared")
        User.every.filter(pk="u-shared").update(suspended_at=timezone.now())
        invalidate_verified_roles("u-shared")
        self.assertRefused("u-shared")

    def test_late_reader_cannot_cache_a_stale_active_state(self):
        """A request that read "active" before the suspension and stores it
        after the invalidation stores it under a version nobody reads."""
        user = make_user("u-race")
        version = permission._verified_roles_version("u-race")
        stale_key = permission._account_state_cache_key("u-race", version)
        user = User.every.get(pk=user.pk)
        user.suspended_at = timezone.now()
        user.save()  # bumps the version
        permission.cache.set(stale_key, "active", 60)  # the late write
        self.assertRefused("u-race")

    def test_other_spellings_of_an_id_do_not_share_an_answer(self):
        make_user("abc-def")
        self.assertEqual(user_account_state("ABC-DEF"), "missing")  # SQLite: exact match
        self.assertEqual(user_account_state("abc-def"), "active")
        self.assertEqual(user_account_state(" abc-def "), "active")

    # -------------------------------------------------- cost and outages

    def test_one_account_query_per_request(self):
        make_user("u-cost")
        permission.cache.clear()
        request = req("u-cost")
        with CaptureQueriesContext(connection) as queries:
            JWTUtils.is_jwt_authenticated(request)
            JWTUtils.fetch_user_id(request)
            JWTUtils.fetch_muid(request)
            JWTUtils.is_logged_in(request)
        user_queries = [q for q in queries.captured_queries if User._meta.db_table in q["sql"]]
        self.assertEqual(len(user_queries), 1)

    def test_cached_state_needs_no_query_on_the_next_request(self):
        make_user("u-cached")
        self.assertAccepted("u-cached")
        with CaptureQueriesContext(connection) as queries:
            self.assertAccepted("u-cached")
        self.assertEqual(
            [q for q in queries.captured_queries if User._meta.db_table in q["sql"]], []
        )

    def test_works_when_the_cache_is_down(self):
        make_user("u-nocache")
        broken = mock.Mock(side_effect=ConnectionError("redis down"))
        with mock.patch.object(permission.cache, "get", broken), \
                mock.patch.object(permission.cache, "set", broken), \
                mock.patch.object(permission.cache, "add", broken):
            self.assertAccepted("u-nocache")
            User.every.filter(pk="u-nocache").update(suspended_at=timezone.now())
            self.assertRefused("u-nocache")  # read from the database every time

    def test_a_garbage_cache_value_is_ignored(self):
        make_user("u-garbage")
        User.every.filter(pk="u-garbage").update(suspended_at=timezone.now())
        version = permission._verified_roles_version("u-garbage")
        permission.cache.set(permission._account_state_cache_key("u-garbage", version), "yes", 60)
        self.assertRefused("u-garbage")
