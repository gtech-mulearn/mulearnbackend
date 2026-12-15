"""IG member count and the cached IG lists (issue #3531).

`members` counts active learner links only, and every committed change to
learner links makes the cached IG lists rebuild (utils/ig_members.py).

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

# Literal base keys, so these tests also run (and fail) against the old code.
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

    # The cache is read and filled through the views' own helper, so these
    # checks hold whatever key layout it uses (fixed keys before, versioned now).
    def prime_lists(self):
        for key in LIST_KEYS:
            dash_ig_view._cached_ig_list(key, lambda: ["stale"])

    def served(self, key):
        """What the next list request would get: the cached copy, else a rebuild."""
        return dash_ig_view._cached_ig_list(key, lambda: ["fresh"])

    def assertListsCleared(self):
        self.assertEqual({k: self.served(k) for k in LIST_KEYS}, {k: ["fresh"] for k in LIST_KEYS})

    def assertListsKept(self):
        self.assertEqual({k: self.served(k) for k in LIST_KEYS}, {k: ["stale"] for k in LIST_KEYS})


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
    def test_lists_rebuild_only_after_commit(self):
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

    def test_cache_outage_fails_neither_the_change_nor_the_list(self):
        from utils.ig_members import invalidate_ig_list_cache

        with mock.patch("utils.ig_members.cache.incr", side_effect=ConnectionError):
            invalidate_ig_list_cache()  # must not raise
        with mock.patch("utils.ig_members.cache.get", side_effect=ConnectionError):
            self.assertEqual(self.served(LIST_KEYS[0]), ["fresh"])  # built, not cached

    def test_lost_version_never_serves_an_old_list(self):
        """If Redis loses the version key (flush/eviction) but not a list, the
        new version must not match the one that list was cached under."""
        from utils.ig_members import IG_LIST_VERSION_KEY

        self.prime_lists()
        cache.delete(IG_LIST_VERSION_KEY)
        self.assertListsCleared()

    def test_change_with_no_version_yet_still_rebuilds(self):
        from utils.ig_members import IG_LIST_VERSION_KEY, invalidate_ig_list_cache

        self.prime_lists()
        cache.delete(IG_LIST_VERSION_KEY)
        invalidate_ig_list_cache()  # incr on a missing key: creates a fresh version
        self.assertListsCleared()

    def test_list_views_use_the_keys_that_are_invalidated(self):
        from utils import ig_members

        self.assertEqual(ig_members.IG_LIST_CACHE_KEYS, LIST_KEYS)
        self.assertEqual(ig_members.ACTIVE_LEARNER_FILTER["assignment_type"], UserIgLink.AssignmentType.LEARNER)


class DashboardListEndToEndTests(Base):
    """The cached dashboard list shows the new count straight after a join/leave."""

    def setUp(self):
        super().setUp()
        self.auth = bearer("learner", [])
        make_user("learner")

    def counts(self):
        return [
            {"id": ig.id, "members": ig.members}
            for ig in InterestGroup.objects.annotate(members=dash_ig_view._ig_member_count())
        ]

    def members_in_list(self, build=None):
        build = build or (lambda strip_emails=True: self.counts())  # real count, no serializer tables
        with mock.patch.object(dash_ig_view.InterestGroupListApi, "_build", staticmethod(build)):
            response = call(dash_ig_view.InterestGroupListApi, "get", self.auth)
        return {row["id"]: row["members"] for row in response.data["response"]["interestGroup"]}[self.ig.id]

    def join(self):
        return call(dash_ig_view.InterestGroupMembershipAPI, "post", self.auth, pk=self.ig.id)

    def test_list_follows_join_and_leave(self):
        self.assertEqual(self.members_in_list(), 0)  # now cached
        self.join()
        self.assertEqual(self.members_in_list(), 1)
        call(dash_ig_view.InterestGroupMembershipAPI, "delete", self.auth, pk=self.ig.id)
        self.assertEqual(self.members_in_list(), 0)

    def test_list_built_during_a_join_does_not_bring_back_the_old_count(self):
        """Greptile on #3535: a list request reads the old rows, a join commits
        and invalidates, then the request caches what it read. The next
        request must still see the join."""
        def slow_build(strip_emails=True):
            rows = self.counts()  # old count: 0
            self.assertTrue(ok(self.join()))  # commits and invalidates mid-build
            return rows

        self.assertEqual(self.members_in_list(build=slow_build), 0)  # that request's own answer
        self.assertEqual(self.members_in_list(), 1)


class LearnerLinkDeleteTests(Base):
    """Greptile on #3535: deleting learner links (user deletion, a signup
    rolled back by user.delete()) must refresh the lists too. Deleting a user
    removes their links through Django's cascade, which deletes them the same
    way QuerySet.delete() does and sends post_delete for each."""
    MODELS = Base.MODELS + [Wallet, Socials, UserSettings]

    def setUp(self):
        super().setUp()
        self.user = make_user("learner")

    def test_deleting_a_learner_link_rebuilds_the_lists(self):
        link = self.link(self.user)
        self.prime_lists()
        link.delete()
        self.assertListsCleared()
        self.assertEqual(self.count(), 0)

    def test_deleting_a_users_links_rebuilds_the_lists(self):
        self.link(self.user)
        self.link(self.user, ig=self.make_ig("ai"))
        self.prime_lists()
        UserIgLink.objects.filter(user=self.user).delete()
        self.assertListsCleared()

    def test_signup_rolled_back_by_user_delete_rebuilds_the_lists(self):
        """RegisterDataAPI deletes the new user when the auth service fails;
        that removes the links signup created (with bulk_create)."""
        RegisterUserSerializer().create(
            {"full_name": "Gone", "email": "gone@test.invalid", "area_of_interest": [self.ig]}
        )
        self.prime_lists()  # a list request cached the new member meanwhile
        UserIgLink.objects.filter(user__email="gone@test.invalid").delete()
        self.assertListsCleared()
        self.assertEqual(self.count(), 0)

    def test_deleting_a_mentor_link_keeps_the_lists(self):
        link = self.link(self.user, kind=MENTOR)
        self.prime_lists()
        link.delete()
        self.assertListsKept()

    def test_saving_a_mentor_link_keeps_the_lists(self):
        self.prime_lists()
        self.link(self.user, kind=MENTOR)
        self.assertListsKept()

    def test_rolled_back_delete_keeps_the_lists(self):
        link = self.link(self.user)
        self.prime_lists()
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                link.delete()
                raise RuntimeError
        self.assertListsKept()
        self.assertEqual(self.count(), 1)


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
