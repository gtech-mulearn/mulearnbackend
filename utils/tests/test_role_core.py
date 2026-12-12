"""Every role check reads verified, active role links from the database.

Security audit C1/H3 (P0.3): the token's "roles" claim lists unverified and
inactive links and keeps revoked roles until it expires, so no check may trust
it. Real tables in in-memory SQLite; run with the SQLite environment only.
"""
from datetime import timedelta
from unittest import mock

import jwt
from django.conf import settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from db.user import DynamicRole, DynamicUser, Role, User, UserRoleLink
from utils import permission
from utils.exception import UnauthorizedAccessException
from utils.permission import (
    HasRole,
    JWTUtils,
    RoleRequired,
    capability_required,
    current_roles,
    dynamic_role_required,
    has_role,
    invalidate_verified_roles,
    require_roles,
    role_required,
    role_titles,
    verified_role_required,
)
from utils.response import CustomResponse
from utils.tests.unmanaged_db import UnmanagedDbTestCase, bearer, make_user
from utils.types import RoleType

ADMIN = RoleType.ADMIN.value


def ok(*_args, **_kwargs):
    return CustomResponse(general_message="ok").get_success_response()


def request(user_id="u1", roles=(ADMIN,), header=None):
    """A request whose token claims `roles` (the claim must not matter)."""
    auth = header if header is not None else bearer(user_id, list(roles))
    return APIRequestFactory().get("/x", HTTP_AUTHORIZATION=auth)


def allowed(response):
    return response.status_code == 200 and response.data["hasError"] is False


def signed(payload):
    expiry = (timezone.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S%z")
    token = jwt.encode({"expiry": expiry, **payload}, settings.SECRET_KEY, algorithm="HS256")
    return f"Bearer {token}"


GUARDS = {
    "role_required": lambda roles: role_required(roles)(ok),
    "verified_role_required": lambda roles: verified_role_required(roles)(ok),
    "RoleRequired": lambda roles: RoleRequired(roles)(ok),
    "require_roles": lambda roles: require_roles(roles)(ok),
}


class RoleCoreTests(UnmanagedDbTestCase):
    MODELS = [User, Role, UserRoleLink, DynamicRole, DynamicUser]

    def check_all(self, user_id, roles, expected, claim=(ADMIN,)):
        for name, build in GUARDS.items():
            got = allowed(build(roles)(None, request(user_id, claim)))
            assert got is expected, f"{name}: expected {expected}, got {got}"
        assert has_role(request(user_id, claim), roles) is expected

    # ── the token's claim is ignored ───────────────────────────────────────

    def test_unverified_admin_claimed_in_token_is_refused_everywhere(self):
        make_user("u1", {ADMIN: False})
        self.check_all("u1", [ADMIN], expected=False)

    def test_verified_admin_passes_everywhere(self):
        make_user("u1", {ADMIN: True})
        self.check_all("u1", [ADMIN], expected=True)

    def test_inactive_verified_link_is_refused(self):
        make_user("u1", {ADMIN: True})
        UserRoleLink.objects.filter(user_id="u1").update(is_active=False)
        invalidate_verified_roles("u1")
        self.check_all("u1", [ADMIN], expected=False)

    def test_role_missing_from_token_but_verified_in_db_passes(self):
        make_user("u1", {ADMIN: True})
        self.check_all("u1", [ADMIN], expected=True, claim=())

    def test_unknown_user_has_no_roles(self):
        self.check_all("ghost", [ADMIN], expected=False)

    def test_fetch_role_returns_only_verified_active_roles(self):
        make_user("u1", {ADMIN: False, "Student": True, "Mentor": True})
        UserRoleLink.objects.filter(user_id="u1", role__title="Mentor").update(is_active=False)
        invalidate_verified_roles("u1")
        assert JWTUtils.fetch_role(request("u1", [ADMIN, "Student", "Mentor"])) == ["Student"]

    # ── changes take effect on the next request ────────────────────────────

    def test_revoked_role_stops_working_at_once(self):
        make_user("u1", {ADMIN: True})
        assert has_role(request("u1"), [ADMIN])  # now cached
        UserRoleLink.objects.filter(user_id="u1").delete()  # signal clears the cache
        assert not has_role(request("u1"), [ADMIN])

    def test_unverifying_a_link_stops_it_at_once(self):
        make_user("u1", {ADMIN: True})
        assert has_role(request("u1"), [ADMIN])
        link = UserRoleLink.objects.get(user_id="u1")
        link.verified = False
        link.save()
        assert not has_role(request("u1"), [ADMIN])

    def test_granted_role_works_without_a_new_token(self):
        user = make_user("u1", {"Student": True})
        assert not has_role(request("u1", ["Student"]), [ADMIN])  # cached: Student only
        role = Role.objects.create(id="role-admin", title=ADMIN, updated_by=user, created_by=user)
        UserRoleLink.objects.create(user=user, role=role, verified=True, created_by=user)
        assert has_role(request("u1", ["Student"]), [ADMIN])

    def test_renamed_role_is_seen_at_once(self):
        make_user("u1", {"Old Title": True})
        assert has_role(request("u1"), ["Old Title"])
        role = Role.objects.get(title="Old Title")
        role.title = "New Title"
        role.save()
        r = request("u1")
        assert has_role(r, ["New Title"]) and not has_role(r, ["Old Title"])

    def test_invalidation_repeats_after_commit(self):
        with mock.patch.object(permission, "_bump_verified_roles") as bump, \
                mock.patch.object(permission.transaction, "get_connection") as conn, \
                mock.patch.object(permission.transaction, "on_commit") as on_commit:
            conn.return_value.in_atomic_block = True
            invalidate_verified_roles("u1", None, "u2")
            bump.assert_called_once_with(["u1", "u2"])
            on_commit.call_args.args[0]()
            assert bump.call_count == 2

    def test_late_reader_cannot_restore_a_removed_role(self):
        """A reader that read the role before it was removed, and stores it
        after both invalidations ran, must not bring it back."""
        make_user("u1", {ADMIN: True})
        real_filter = UserRoleLink.objects.filter
        state = {"removed": False}

        def filter_then_remove(*args, **kwargs):
            rows = list(real_filter(*args, **kwargs).values_list("role__title", flat=True))
            if not state["removed"]:
                # The admin removes the role after this reader queried, before
                # it calls cache.set(): the immediate and the on-commit bump.
                state["removed"] = True
                real_filter(user_id="u1").delete()
                invalidate_verified_roles("u1")
            qs = mock.MagicMock()
            qs.values_list.return_value = rows
            return qs

        with mock.patch.object(UserRoleLink.objects, "filter", side_effect=filter_then_remove):
            assert permission.verified_role_titles("u1") == {ADMIN}  # the in-flight read
        assert permission.verified_role_titles("u1") == frozenset()  # not the stale copy
        assert not has_role(request("u1"), [ADMIN])

    def test_id_spellings_share_one_cache_entry(self):
        make_user("ab-cd", {ADMIN: True})
        assert permission.verified_role_titles("ab-cd") == {ADMIN}  # cached
        UserRoleLink.objects.filter(user_id="ab-cd").update(verified=False)  # no signal
        invalidate_verified_roles(" AB-CD ")
        assert permission.verified_role_titles("ab-cd") == frozenset()

    def test_roles_are_read_without_a_cache(self):
        make_user("u1", {ADMIN: True})
        with mock.patch.object(permission.cache, "get", side_effect=ConnectionError("down")):
            assert has_role(request("u1"), [ADMIN])
            invalidate_verified_roles("u1")  # must not raise either

    # ── what counts as a logged-in caller ──────────────────────────────────

    def test_bad_tokens_have_no_roles(self):
        make_user("u1", {ADMIN: True})
        bad = {
            "no header": "",
            "garbage": "Bearer not-a-jwt",
            "refresh token": signed({"id": "u1", "tokenType": "refresh"}),
            "launchpad token": signed({"id": "u1", "tokenType": "access", "user_type": "company"}),
            "no token type": signed({"id": "u1"}),
            "expired": "Bearer " + jwt.encode(
                {"id": "u1", "tokenType": "access", "expiry": "2000-01-01 00:00:00+0000"},
                settings.SECRET_KEY, algorithm="HS256"),
            "wrong key": "Bearer " + jwt.encode(
                {"id": "u1", "tokenType": "access", "expiry": "2999-01-01 00:00:00+0000"},
                "not-the-key", algorithm="HS256"),
        }
        for name, header in bad.items():
            r = request(header=header)
            assert has_role(r, [ADMIN]) is False, name
            for guard, build in GUARDS.items():
                assert not allowed(build([ADMIN])(None, request(header=header))), (name, guard)
            try:
                current_roles(request(header=header))
            except UnauthorizedAccessException:
                pass
            else:
                raise AssertionError(f"{name}: current_roles did not refuse")

    # ── role specs ─────────────────────────────────────────────────────────

    def test_role_specs(self):
        assert role_titles(RoleType.ADMIN) == {ADMIN}
        assert role_titles(ADMIN) == {ADMIN}
        assert role_titles([RoleType.ADMIN, "Student"]) == {ADMIN, "Student"}
        assert role_titles(None) == frozenset() and role_titles([]) == frozenset()

    def test_single_string_spec_is_not_matched_by_substring(self):
        make_user("u1", {"Admin": True})  # a title inside "Admins"
        assert not has_role(request("u1"), ADMIN)
        assert not allowed(role_required(ADMIN)(ok)(None, request("u1")))

    def test_empty_spec_allows_nobody(self):
        make_user("u1", {ADMIN: True})
        assert not has_role(request("u1"), [])

    def test_legacy_ig_campus_lead_title_counts_as_the_new_one(self):
        make_user("u1", {"WEB CampusLead": True})
        assert has_role(request("u1"), ["WEB CampusIGLead"])

    def test_roles_are_read_once_per_request(self):
        make_user("u1", {ADMIN: True})
        r = request("u1")
        with mock.patch.object(permission, "verified_role_titles",
                               wraps=permission.verified_role_titles) as read:
            has_role(r, [ADMIN])
            JWTUtils.fetch_role(r)
            has_role(r, ["Student"])
        assert read.call_count == 1

    # ── class decorator and DRF permission ─────────────────────────────────

    def test_class_decorator_guards_every_handler(self):
        @require_roles([ADMIN])
        class View(APIView):
            authentication_classes = []
            permission_classes = []

            def get(self, request):
                return ok()

            def post(self, request):
                return ok()

        make_user("u1", {ADMIN: False})
        make_user("u2", {ADMIN: True})
        factory = APIRequestFactory()
        for method in ("get", "post"):
            denied = getattr(factory, method)("/x", HTTP_AUTHORIZATION=bearer("u1", [ADMIN]))
            granted = getattr(factory, method)("/x", HTTP_AUTHORIZATION=bearer("u2", [ADMIN]))
            assert not allowed(View.as_view()(denied)), method
            assert allowed(View.as_view()(granted)), method

    def test_has_role_permission_class(self):
        class View(APIView):
            authentication_classes = []
            permission_classes = [HasRole.of(RoleType.ADMIN)]

            def get(self, request):
                return ok()

        make_user("u1", {ADMIN: False})
        make_user("u2", {ADMIN: True})
        factory = APIRequestFactory()
        assert View.as_view()(factory.get("/x", HTTP_AUTHORIZATION=bearer("u1", [ADMIN]))).status_code == 403
        assert allowed(View.as_view()(factory.get("/x", HTTP_AUTHORIZATION=bearer("u2", [ADMIN]))))

    # ── dynamic management and capabilities ────────────────────────────────

    def test_dynamic_role_needs_a_verified_role(self):
        unverified = make_user("u1", {"Discord Moderator": False})
        make_user("u2", {"Discord Moderator": True})
        role = Role.objects.get(title="Discord Moderator")
        DynamicRole.objects.create(type="Discord Moderation", role=role,
                                   created_by=unverified, updated_by=unverified)
        guard = dynamic_role_required("Discord Moderation")(ok)
        assert not allowed(guard(None, request("u1", ["Discord Moderator"])))
        assert allowed(guard(None, request("u2", ["Discord Moderator"])))

    def test_dynamic_user_grant_needs_a_valid_token(self):
        user = make_user("u1", {"Student": True})
        DynamicUser.objects.create(type="Discord Moderation", user=user,
                                   created_by=user, updated_by=user)
        guard = dynamic_role_required("Discord Moderation")(ok)
        assert allowed(guard(None, request("u1", ["Student"])))
        refresh = signed({"id": "u1", "tokenType": "refresh"})
        assert not allowed(guard(None, request(header=refresh)))

    def test_capability_needs_a_verified_admin(self):
        make_user("u1", {ADMIN: False})
        make_user("u2", {ADMIN: True})
        guard = capability_required("Manage Organization")(ok)
        assert not allowed(guard(None, request("u1")))
        assert allowed(guard(None, request("u2")))
        assert not allowed(guard(None, request(header="Bearer junk")))
