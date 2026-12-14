"""IG member count and the cached IG lists (issue #3531).

`members` counts active learner links only, and every change to learner
links clears the cached IG lists once it commits.

Real tables in in-memory SQLite. Run with the SQLite environment only:

    DATABASE_ENGINE=django.db.backends.sqlite3 DATABASE_NAME=":memory:" \
    DATABASE_USER= DATABASE_PASSWORD= DATABASE_HOST= DATABASE_PORT= \
    python -m pytest api/dashboard/ig/tests/test_ig_member_count.py \
        -p no:cacheprovider --import-mode=importlib
"""
import uuid
from unittest import mock

from django.core.cache import cache
from django.db import transaction
from rest_framework.test import APIRequestFactory

import db.community_partner  # noqa: F401  (registers IG.community_partner_links used by the serializer)
from api.dashboard.campus.ig_views import CampusIGChapterJoinAPI, CampusIGChapterLeaveAPI
from api.dashboard.ig import dash_ig_view
from api.dashboard.ig.dash_ig_serializer import InterestGroupSerializer
from api.dashboard.profile.profile_serializer import UserIgEditSerializer
from api.dashboard.user.dash_user_serializer import UserDetailsEditSerializer, UserDetailsSerializer
from api.register.serializers import UserSerializer as RegisterUserSerializer
from db.campus import CampusIGChapter
from db.organization import Country, District, Organization, State, UserOrganizationLink, Zone
from db.task import InterestGroup, Level, UserIgLink, UserIgLvlLink, UserLvlLink, Wallet
from db.user import DynamicRole, DynamicUser, Role, Socials, User, UserRoleLink, UserSettings
from utils.permission import JWTUtils
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user

factory = APIRequestFactory()

# Literal keys, so these tests also run (and fail) against the old code.
LIST_KEYS = ("ig:list:dashboard:members", "ig:list:dashboard:anon", "ig:list:public")
LEARNER, MENTOR = "LEARNER", "MENTOR"

BASE_MODELS = [User, Role, UserRoleLink, DynamicUser, DynamicRole]
IG_MODELS = [InterestGroup, UserIgLink, UserIgLvlLink, Level, UserLvlLink]


def call(view_cls, method, auth, **kwargs):
    request = getattr(factory, method)("/x", {}, format="json", HTTP_AUTHORIZATION=auth)
    return view_cls.as_view()(request, **kwargs)


def ok(response):
    return response.status_code == 200 and response.data.get("hasError") is False


class Base(UnmanagedDbTestCase):
    MODELS = BASE_MODELS + IG_MODELS

    def setUp(self):
        super().setUp()
        self.admin = make_user("admin")
        self.ig = self.make_ig("web")

    def make_ig(self, code):
        return InterestGroup.objects.create(
            id=f"ig-{code}", name=code, code=code.upper()[:10], status="active",
            updated_by=self.admin, created_by=self.admin,
        )

    def link(self, user, ig=None, kind=LEARNER, active=True):
        return UserIgLink.objects.create(
            id=str(uuid.uuid4()), user=user, ig=ig or self.ig,
            assignment_type=kind, is_active=active, created_by=self.admin,
        )

    def count(self, ig=None):
        """members as the list/detail views annotate it."""
        return (
            InterestGroup.objects.annotate(members=dash_ig_view._ig_member_count())
            .get(id=(ig or self.ig).id)
            .members
        )

    def fallback_count(self, ig=None):
        """members as get_members counts an un-annotated IG (public ig/<id>/)."""
        fresh = InterestGroup.objects.get(id=(ig or self.ig).id)
        self.assertFalse(hasattr(fresh, "members"))
        return InterestGroupSerializer().get_members(fresh)

    def prime_lists(self):
        for key in LIST_KEYS:
            cache.set(key, ["stale"], 600)

    def assertListsCleared(self):
        self.assertEqual([k for k in LIST_KEYS if cache.get(k) is not None], [])

    def assertListsKept(self):
        self.assertEqual([k for k in LIST_KEYS if cache.get(k) is None], [])


class MemberCountRuleTests(Base):
    def test_only_active_learners_are_counted(self):
        self.link(make_user("a"))                              # counted
        self.link(make_user("b"), active=False)                # left
        self.link(make_user("c"), kind=MENTOR)                 # mentor
        self.link(make_user("d"), kind=MENTOR, active=False)   # former mentor
        self.link(make_user("e"), ig=self.make_ig("ai"))       # another IG
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.fallback_count(), 1)

    def test_ig_without_members_counts_zero(self):
        self.link(make_user("m"), kind=MENTOR)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.fallback_count(), 0)


class MembershipApiTests(Base):
    def setUp(self):
        super().setUp()
        self.user = make_user("learner")
        self.auth = bearer("learner", [])
        self.link(make_user("other"))  # one member already

    def join(self):
        return call(dash_ig_view.InterestGroupMembershipAPI, "post", self.auth, pk=self.ig.id)

    def leave(self):
        return call(dash_ig_view.InterestGroupMembershipAPI, "delete", self.auth, pk=self.ig.id)

    def test_join_leave_rejoin_moves_the_count(self):
        self.assertEqual(self.count(), 1)
        self.assertTrue(ok(self.join()))
        self.assertEqual((self.count(), self.fallback_count()), (2, 2))
        self.assertTrue(ok(self.leave()))
        self.assertEqual((self.count(), self.fallback_count()), (1, 1))
        self.assertTrue(ok(self.join()))
        self.assertEqual((self.count(), self.fallback_count()), (2, 2))
        # Rejoin reuses the row instead of adding one.
        self.assertEqual(UserIgLink.objects.filter(user=self.user, ig=self.ig).count(), 1)

    def test_join_clears_the_cached_lists(self):
        self.prime_lists()
        self.assertTrue(ok(self.join()))
        self.assertListsCleared()

    def test_rejoin_clears_the_cached_lists(self):
        self.link(self.user, active=False)
        self.prime_lists()
        self.assertTrue(ok(self.join()))
        self.assertListsCleared()

    def test_leave_clears_the_cached_lists(self):
        self.link(self.user)
        self.prime_lists()
        self.assertTrue(ok(self.leave()))
        self.assertListsCleared()

    def test_no_change_keeps_the_cached_lists(self):
        self.link(self.user)
        self.prime_lists()
        self.join()  # already joined
        self.assertListsKept()

        UserIgLink.objects.filter(user=self.user).update(is_active=False)
        self.leave()  # already left
        self.assertListsKept()

    def test_refused_join_keeps_the_cached_lists(self):
        for code in ("a1", "a2", "a3"):  # the level-less limit is 3
            self.link(self.user, ig=self.make_ig(code))
        self.prime_lists()
        self.assertFalse(ok(self.join()))
        self.assertListsKept()
        self.assertEqual(self.count(), 1)


class InvalidateAfterCommitTests(Base):
    def test_deleted_only_after_commit(self):
        from utils.ig_members import invalidate_ig_list_cache

        self.prime_lists()
        with transaction.atomic():
            invalidate_ig_list_cache()
            self.assertListsKept()  # a list rebuilt now would still see old rows
        self.assertListsCleared()

    def test_kept_on_rollback(self):
        from utils.ig_members import invalidate_ig_list_cache

        self.prime_lists()
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                invalidate_ig_list_cache()
                raise RuntimeError
        self.assertListsKept()

    def test_cache_outage_does_not_fail_the_change(self):
        from utils.ig_members import invalidate_ig_list_cache

        with mock.patch("utils.ig_members.cache.delete_many", side_effect=ConnectionError):
            invalidate_ig_list_cache()  # must not raise

    def test_list_views_read_the_keys_that_are_cleared(self):
        from utils import ig_members

        self.assertEqual(ig_members.IG_LIST_CACHE_KEYS, LIST_KEYS)
        self.assertEqual(ig_members.ACTIVE_LEARNER_FILTER["assignment_type"], UserIgLink.AssignmentType.LEARNER)


class DashboardListEndToEndTests(Base):
    """The cached dashboard list shows the new count straight after a join/leave."""

    def setUp(self):
        super().setUp()
        self.auth = bearer("learner", [])
        make_user("learner")

    def members_in_list(self):
        fake = lambda strip_emails=True: [  # noqa: E731  (real count, no serializer tables)
            {"id": ig.id, "members": ig.members}
            for ig in InterestGroup.objects.annotate(members=dash_ig_view._ig_member_count())
        ]
        with mock.patch.object(dash_ig_view.InterestGroupListApi, "_build", staticmethod(fake)):
            response = call(dash_ig_view.InterestGroupListApi, "get", self.auth)
        return {row["id"]: row["members"] for row in response.data["response"]["interestGroup"]}[self.ig.id]

    def test_list_follows_join_and_leave(self):
        self.assertEqual(self.members_in_list(), 0)  # now cached
        call(dash_ig_view.InterestGroupMembershipAPI, "post", self.auth, pk=self.ig.id)
        self.assertEqual(self.members_in_list(), 1)
        call(dash_ig_view.InterestGroupMembershipAPI, "delete", self.auth, pk=self.ig.id)
        self.assertEqual(self.members_in_list(), 0)


class CampusChapterTests(Base):
    MODELS = Base.MODELS + [Organization, UserOrganizationLink, CampusIGChapter]

    def setUp(self):
        super().setUp()
        self.user = make_user("learner")
        self.auth = bearer("learner", [])
        audit = dict(updated_by=self.admin, created_by=self.admin)
        country = Country.objects.create(id="c1", name="India", **audit)
        state = State.objects.create(id="s1", name="Kerala", country=country, **audit)
        zone = Zone.objects.create(id="z1", name="South", state=state, **audit)
        district = District.objects.create(id="d1", name="Ekm", zone=zone, **audit)
        org = Organization.objects.create(
            id="org-campus", title="Campus", code="CMP", org_type="College", district=district,
            updated_by=self.admin, created_by=self.admin,
        )
        UserOrganizationLink.objects.create(
            id="uol-1", user=self.user, org=org, verified=True, created_by=self.admin,
        )
        self.chapter = CampusIGChapter.objects.create(
            id="ch-1", org=org, ig=self.ig, is_active=True, created_by=self.admin, updated_by=self.admin,
        )

    def test_join_and_leave_clear_the_cached_lists(self):
        self.prime_lists()
        self.assertTrue(ok(call(CampusIGChapterJoinAPI, "post", self.auth, chapter_id=self.chapter.id)))
        self.assertListsCleared()
        self.assertEqual(self.count(), 1)

        self.prime_lists()
        self.assertTrue(ok(call(CampusIGChapterLeaveAPI, "delete", self.auth, chapter_id=self.chapter.id)))
        self.assertListsCleared()
        self.assertEqual(self.count(), 0)


class OtherLearnerWritersTests(Base):
    """Profile IG edit and the two admin user edits replace learner links
    with bulk_create (no signals), so they clear the lists themselves."""

    def setUp(self):
        super().setUp()
        self.user = make_user("learner")
        self.prime_lists()

    def test_profile_ig_edit(self):
        UserIgEditSerializer().update(self.user, {"interest_group": [self.ig.id]})
        self.assertListsCleared()
        self.assertEqual(self.count(), 1)

    def test_admin_user_details_edit(self):
        request = mock.Mock()
        with mock.patch.object(JWTUtils, "fetch_user_id", return_value=self.admin.id):
            UserDetailsSerializer(context={"request": request}).update(
                self.user, {"id": self.user.id, "igs": [self.ig.id]}
            )
        self.assertListsCleared()
        self.assertEqual(self.count(), 1)

    def test_admin_user_edit(self):
        UserDetailsEditSerializer().update(
            self.user, {"admin": self.admin.id, "interest_groups": [self.ig.id]}
        )
        self.assertListsCleared()
        self.assertEqual(self.count(), 1)

    def test_admin_edit_without_igs_keeps_the_lists(self):
        UserDetailsEditSerializer().update(self.user, {"admin": self.admin.id})
        self.assertListsKept()


class SignupTests(Base):
    MODELS = Base.MODELS + [Wallet, Socials, UserSettings]

    def signup(self, igs):
        self.prime_lists()
        RegisterUserSerializer().create(
            {"full_name": "New Person", "email": "new@test.invalid", "area_of_interest": igs}
        )

    def test_signup_with_interests_clears_the_lists(self):
        self.signup([self.ig])
        self.assertListsCleared()
        self.assertEqual(self.count(), 1)

    def test_signup_without_interests_keeps_the_lists(self):
        self.signup([])
        self.assertListsKept()
