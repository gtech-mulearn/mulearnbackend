from rest_framework.views import APIView
from django.db import transaction
from django.db.models import Q
from utils.permission import CustomizePermission, JWTUtils, role_required
from utils.response import CustomResponse
from utils.types import RoleType
from utils.utils import CommonUtils
from db.company import Company, CompanyAdminLink
from db.user import User
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiTypes
from api.notification.service import NotificationService
from api.notification.types import NotificationType
from api.notification.audience import Audience
from . import serializers
from utils.public_endpoint import public_endpoint


# PRD §4.4.5 open question, resolved: a small cap keeps the co-admin access
# list auditable and bounds the abuse surface of a compromised owner account
# minting many delegates.
MAX_ACCEPTED_ADMIN_LINKS_PER_COMPANY = 5


def is_company_owner_or_admin(user_id, company):
    """
    Addon §6.5 — true if `user_id` is the company's true owner OR a delegate
    who has ACCEPTED their invite (CompanyAdminLink). A pending/declined/
    revoked link grants no authority. Delegates cannot create further
    delegates (see CompanyAdminLinkCreateAPI, which is owner-only).
    """
    if not company:
        return False
    if company.company_user_id == user_id:
        return True
    return CompanyAdminLink.objects.filter(
        company=company, user_id=user_id, status=CompanyAdminLink.Status.ACCEPTED
    ).exists()


class CompanyAdminLinkCreateAPI(APIView):
    """Owner-only: invite a second user to delegate approval authority to."""
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Invite a delegate for company approval authority (owner only). The invitee must accept before it takes effect.",
    )
    def post(self, request):
        from db.user import User
        from utils.utils import DateTimeUtils
        user_id = JWTUtils.fetch_user_id(request)
        company = Company.objects.filter(company_user_id=user_id, status="verified").first()
        if not company:
            return CustomResponse(general_message="Verified company profile not found.").get_failure_response(status_code=403)

        muid = request.data.get('muid')
        delegate = User.objects.filter(muid=muid).first() if muid else None
        if not delegate:
            return CustomResponse(general_message="Delegate user not found.").get_failure_response(status_code=404)

        if delegate.id == user_id:
            return CustomResponse(general_message="You are already the owner.").get_failure_response()

        now = DateTimeUtils.get_current_utc_time()
        link = CompanyAdminLink.objects.filter(company=company, user=delegate).first()
        if link and link.status == CompanyAdminLink.Status.ACCEPTED:
            return CustomResponse(general_message="This user is already an accepted delegate.").get_failure_response()

        # PRD §4.4.5 — cap co-admins per company to keep the access list
        # auditable. Counts accepted + still-pending invites so the owner
        # can't queue past the cap either.
        active_link_count = CompanyAdminLink.objects.filter(
            company=company, status__in=[CompanyAdminLink.Status.ACCEPTED, CompanyAdminLink.Status.PENDING],
        ).exclude(user=delegate).count()
        if active_link_count >= MAX_ACCEPTED_ADMIN_LINKS_PER_COMPANY:
            return CustomResponse(
                general_message=f"You already have {MAX_ACCEPTED_ADMIN_LINKS_PER_COMPANY} accepted/pending delegates. Revoke one before inviting another."
            ).get_failure_response(status_code=429)

        if link:
            link.status = CompanyAdminLink.Status.PENDING
            link.invited_by_id = user_id
            link.invited_at = now
            link.responded_at = None
            link.revoked_by = None
            link.revoked_at = None
            link.updated_by_id = user_id
            link.save(update_fields=[
                "status", "invited_by_id", "invited_at", "responded_at",
                "revoked_by", "revoked_at", "updated_by_id",
            ])
        else:
            link = CompanyAdminLink.objects.create(
                company=company, user=delegate,
                status=CompanyAdminLink.Status.PENDING,
                invited_by_id=user_id, invited_at=now,
                created_by_id=user_id, updated_by_id=user_id,
            )

        NotificationService.dispatch(
            notif_type = NotificationType.COMPANY_DELEGATE_INVITED,
            audience   = Audience.user(str(delegate.id)),
            context    = {"company_name": company.name, "inviter_name": User.objects.filter(id=user_id).values_list("full_name", flat=True).first() or ""},
            entity_id  = str(company.id),
            occurrence = f"{link.id}:{now.isoformat()}",
            actor_id   = user_id,
        )

        return CustomResponse(general_message="Delegate invited successfully. Awaiting their acceptance.").get_success_response()


class CompanyAdminLinkAcceptAPI(APIView):
    """The invited delegate accepts or declines their invitation."""
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Accept or decline a company delegate invitation.",
    )
    def post(self, request, link_id):
        from utils.utils import DateTimeUtils
        user_id = JWTUtils.fetch_user_id(request)
        accept = bool(request.data.get('accept', True))

        link = CompanyAdminLink.objects.filter(id=link_id, user_id=user_id, status=CompanyAdminLink.Status.PENDING).first()
        if not link:
            return CustomResponse(general_message="Pending invitation not found.").get_failure_response(status_code=404)

        link.status = CompanyAdminLink.Status.ACCEPTED if accept else CompanyAdminLink.Status.DECLINED
        link.responded_at = DateTimeUtils.get_current_utc_time()
        link.updated_by_id = user_id
        link.save(update_fields=["status", "responded_at", "updated_by_id"])

        return CustomResponse(
            general_message=f"Invitation {'accepted' if accept else 'declined'} successfully."
        ).get_success_response()


class CompanyAdminLinkMyInvitationsAPI(APIView):
    """BE-1 — the caller's pending co-admin invitations (any signed-in user)."""
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="List the authenticated user's pending co-admin invitations to verified companies.",
        responses={200: serializers.CompanyAdminLinkInvitationSerializer(many=True)},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        links = CompanyAdminLink.objects.filter(
            user_id=user_id,
            status=CompanyAdminLink.Status.PENDING,
            company__status="verified",
        ).select_related("company", "invited_by").order_by("-invited_at")
        serializer = serializers.CompanyAdminLinkInvitationSerializer(links, many=True)
        return CustomResponse(response=serializer.data).get_success_response()


class CompanyAdminLinkRevokeAPI(APIView):
    """Owner-only: revoke a delegate's authority, or cancel a pending invite (BE-2)."""
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Revoke a delegate's company approval authority (owner only).",
    )
    def delete(self, request, link_id):
        user_id = JWTUtils.fetch_user_id(request)
        company = Company.objects.filter(company_user_id=user_id, status="verified").first()
        if not company:
            return CustomResponse(general_message="Verified company profile not found.").get_failure_response(status_code=403)

        link = CompanyAdminLink.objects.filter(
            id=link_id,
            company=company,
            status__in=[CompanyAdminLink.Status.ACCEPTED, CompanyAdminLink.Status.PENDING],
        ).first()
        if not link:
            return CustomResponse(general_message="Accepted or pending delegate link not found.").get_failure_response(status_code=404)

        # A pending invite is cancelled (frees its seat under the 5-link cap);
        # only someone who had accepted is told their access was revoked.
        was_accepted = link.status == CompanyAdminLink.Status.ACCEPTED
        from utils.utils import DateTimeUtils
        link.status = CompanyAdminLink.Status.REVOKED
        link.revoked_by_id = user_id
        link.revoked_at = DateTimeUtils.get_current_utc_time()
        link.updated_by_id = user_id
        link.save(update_fields=["status", "revoked_by_id", "revoked_at", "updated_by_id"])

        if not was_accepted:
            return CustomResponse(general_message="Invitation cancelled.").get_success_response()

        NotificationService.dispatch(
            notif_type = NotificationType.COMPANY_DELEGATE_REVOKED,
            audience   = Audience.user(str(link.user_id)),
            context    = {"company_name": company.name},
            entity_id  = str(company.id),
            occurrence = f"{link.id}:{link.revoked_at.isoformat()}",
            actor_id   = user_id,
        )

        return CustomResponse(general_message="Delegate revoked successfully.").get_success_response()


class CompanyAdminLinkListAPI(APIView):
    """Owner or accepted co-admin: view the full admin-link audit trail for the company."""
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="List the full history of co-admin invites/acceptances/revocations for the authenticated company (owner or accepted co-admin only).",
        responses={200: serializers.CompanyAdminLinkSerializer(many=True)},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        company = Company.objects.filter(company_user_id=user_id, status="verified").first()
        if not company:
            company = Company.objects.filter(
                admin_links__user_id=user_id,
                admin_links__status=CompanyAdminLink.Status.ACCEPTED,
                status="verified",
            ).first()

        if not company:
            return CustomResponse(general_message="Verified company profile not found or access denied.").get_failure_response(status_code=403)

        links = CompanyAdminLink.objects.filter(company=company).select_related(
            "user", "invited_by", "revoked_by"
        ).order_by("-created_at")
        serializer = serializers.CompanyAdminLinkSerializer(links, many=True)
        return CustomResponse(response=serializer.data).get_success_response()


class CompanyAdminLinkLeaveAPI(APIView):
    """Self-removal: a co-admin voluntarily gives up their own delegate authority."""
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Voluntarily leave as a company delegate (self-removal, no owner action required).",
    )
    def delete(self, request, link_id):
        user_id = JWTUtils.fetch_user_id(request)

        link = CompanyAdminLink.objects.filter(
            id=link_id, user_id=user_id, status=CompanyAdminLink.Status.ACCEPTED
        ).first()
        if not link:
            return CustomResponse(general_message="Accepted delegate link not found.").get_failure_response(status_code=404)

        from utils.utils import DateTimeUtils
        link.status = CompanyAdminLink.Status.REVOKED
        link.revoked_by_id = user_id
        link.revoked_at = DateTimeUtils.get_current_utc_time()
        link.updated_by_id = user_id
        link.save(update_fields=["status", "revoked_by_id", "revoked_at", "updated_by_id"])

        NotificationService.dispatch(
            notif_type = NotificationType.COMPANY_DELEGATE_LEFT,
            audience   = Audience.user(str(link.company.company_user_id)),
            context    = {"company_name": link.company.name, "delegate_name": User.objects.filter(id=user_id).values_list("full_name", flat=True).first() or ""},
            entity_id  = str(link.company_id),
            occurrence = f"{link.id}:{link.revoked_at.isoformat()}",
            actor_id   = user_id,
        )

        return CustomResponse(general_message="You have left as a company delegate successfully.").get_success_response()


class CompanyRegistrationAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Submit a new company registration.",
        request=serializers.CompanyRegisterSerializer,
        responses={200: serializers.CompanyRegisterSerializer},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        
        if Company.objects.filter(company_user_id=user_id).exists():
            return CustomResponse(
                general_message="A company request already exists for your account."
            ).get_failure_response()

        serializer = serializers.CompanyRegisterSerializer(
            data=request.data, context={"user_id": user_id}
        )

        if serializer.is_valid():
            serializer.save()
            NotificationService.dispatch(
                notif_type = NotificationType.ADMIN_COMPANY_PENDING,
                audience   = Audience.admins(),
                context    = {"company_name": serializer.instance.name},
                entity_id  = str(serializer.instance.id),
                occurrence = "1",
                actor_id   = user_id,
            )
            return CustomResponse(
                general_message="Company registration submitted successfully.",
                response=serializer.data
            ).get_success_response()

        return CustomResponse(message=serializer.errors).get_failure_response()

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Update or resubmit a pending/rejected company registration.",
        request=serializers.CompanyUpdateSerializer,
        responses={200: serializers.CompanyUpdateSerializer},
    )
    def patch(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        company = Company.objects.filter(company_user_id=user_id).first()

        if not company:
            return CustomResponse(
                general_message="No company registration request found for your account."
            ).get_failure_response(status_code=404)

        if company.status == "verified":
            return CustomResponse(
                general_message="Your company is already verified. Please use the profile endpoint to update your details."
            ).get_failure_response()

        serializer = serializers.CompanyUpdateSerializer(
            company, data=request.data, partial=True, context={"user_id": user_id}
        )

        if serializer.is_valid():
        
            if company.status == "rejected":
                serializer.save(status="pending", rejection_reason=None)
                msg = "Company registration updated and resubmitted successfully."
                from utils.utils import DateTimeUtils
                NotificationService.dispatch(
                    notif_type = NotificationType.ADMIN_COMPANY_PENDING,
                    audience   = Audience.admins(),
                    context    = {"company_name": company.name},
                    entity_id  = str(company.id),
                    occurrence = f"resubmitted:{DateTimeUtils.get_current_utc_time().isoformat()}",
                    actor_id   = user_id,
                )
            else:
                serializer.save()
                msg = "Company registration updated successfully."

            return CustomResponse(
                general_message=msg,
                response=serializer.data
            ).get_success_response()
            
        return CustomResponse(message=serializer.errors).get_failure_response()

class CompanyStatusAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Check the status of a company registration.",
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        
        company = Company.objects.filter(company_user_id=user_id).first()
        if not company:
            return CustomResponse(
                general_message="No company request found for your account."
            ).get_failure_response(status_code=404)
            
        serializer = serializers.CompanyDetailSerializer(company)
        response_data = serializer.data
        response_data["company_id"] = company.id
        
        return CustomResponse(
            response=response_data
        ).get_success_response()

class CompanyProfileAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Retrieve the profile of the authenticated company (creator or approved company mentor).",
        responses={200: serializers.CompanyDetailSerializer},
    )
    def get(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        company = _get_company_for_user(user_id)
        
        if not company:
            return CustomResponse(
                general_message="Company profile not found or access denied."
            ).get_failure_response(status_code=404)
            
        serializer = serializers.CompanyDetailSerializer(company)
        return CustomResponse(response=serializer.data).get_success_response()

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Update the profile of the authenticated company (creator only).",
        request=serializers.CompanyUpdateSerializer,
        responses={200: serializers.CompanyUpdateSerializer},
    )
    def patch(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        company = Company.objects.filter(company_user_id=user_id, status="verified").first()
        
        if not company:
            return CustomResponse(
                general_message="Company profile not found or access denied."
            ).get_failure_response(status_code=404)
            
        serializer = serializers.CompanyUpdateSerializer(
            company, data=request.data, partial=True, context={"user_id": user_id}
        )
        
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(
                general_message="Company profile updated successfully.",
                response=serializer.data
            ).get_success_response()
            
        return CustomResponse(message=serializer.errors).get_failure_response()

class CompanyListAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="List all companies with filtering.",
        parameters=[
            OpenApiParameter("status", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("industry_sector", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("company_size", OpenApiTypes.STR, OpenApiParameter.QUERY, required=False),
            OpenApiParameter("district_id", OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False, description="Filter by district UUID"),
            OpenApiParameter("state_id", OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False, description="Filter by state UUID"),
            OpenApiParameter("country_id", OpenApiTypes.UUID, OpenApiParameter.QUERY, required=False, description="Filter by country UUID"),
        ],
        responses={200: serializers.CompanyListSerializer(many=True)},
    )
    @role_required([RoleType.ADMIN.value])
    def get(self, request):
        companies = Company.objects.all()

        status = request.query_params.get("status")
        industry_sector = request.query_params.get("industry_sector")
        company_size = request.query_params.get("company_size")
        district_id = request.query_params.get("district_id")
        state_id = request.query_params.get("state_id")
        country_id = request.query_params.get("country_id")

        if status:
            companies = companies.filter(status=status)
        if industry_sector:
            companies = companies.filter(industry_sector=industry_sector)
        if company_size:
            companies = companies.filter(company_size=company_size)
        if district_id:
            companies = companies.filter(district_id=district_id)
        if state_id:
            companies = companies.filter(district__zone__state_id=state_id)
        if country_id:
            companies = companies.filter(district__zone__state__country_id=country_id)

        # Newest verification request first unless the client sorts; pk
        # breaks ties so offset pagination stays stable.
        companies = companies.order_by("-verification_requested_at", "pk")

        paginated_queryset = CommonUtils.get_paginated_queryset(
            companies, request, 
            search_fields=["name", "slug", "email", "industry_sector"],
            sort_fields={
                "name": "name",
                "status": "status",
                "industry_sector": "industry_sector",
                "verification_requested_at": "verification_requested_at",
                "created_at": "created_at",
            }
        )
        
        serializer = serializers.CompanyListSerializer(paginated_queryset.get("queryset"), many=True)
        return CustomResponse(
            response={
                "data": serializer.data,
                "pagination": paginated_queryset.get("pagination"),
            }
        ).get_success_response()

class CompanyDetailAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Get details of a specific company by ID.",
        responses={200: serializers.CompanyDetailSerializer},
    )
    @role_required([RoleType.ADMIN.value])
    def get(self, request, company_id):
        company = Company.objects.filter(id=company_id).first()
        if not company:
            return CustomResponse(
                general_message="Company not found."
            ).get_failure_response(status_code=404)
            
        serializer = serializers.CompanyDetailSerializer(company)
        return CustomResponse(response=serializer.data).get_success_response()

class CompanyVerifyAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Verify or reject a company.",
        request=serializers.CompanyVerifySerializer,
    )
    @role_required([RoleType.ADMIN.value])
    def patch(self, request, company_id):
        user_id = JWTUtils.fetch_user_id(request)

        with transaction.atomic():
            company = Company.objects.select_for_update().filter(id=company_id).first()

            if not company:
                return CustomResponse(
                    general_message="Company not found."
                ).get_failure_response(status_code=404)

            if company.status == "verified":
                return CustomResponse(
                    general_message="Company is already verified."
                ).get_failure_response()

            serializer = serializers.CompanyVerifySerializer(
                company, data=request.data, context={"user_id": user_id}
            )

            if not serializer.is_valid():
                return CustomResponse(message=serializer.errors).get_failure_response()

            updated_status = serializer.validated_data.get('status')
            serializer.save()

        from utils.utils import DateTimeUtils
        decided_at = DateTimeUtils.get_current_utc_time().isoformat()

        if updated_status == 'verified':
            NotificationService.dispatch(
                notif_type = NotificationType.COMPANY_VERIFIED,
                audience   = Audience.user(str(company.company_user_id)),
                context    = {"company_name": company.name},
                entity_id  = str(company.id),
                occurrence = decided_at,
                actor_id   = user_id,
            )
        elif updated_status == 'rejected':
            NotificationService.dispatch(
                notif_type = NotificationType.COMPANY_REJECTED,
                audience   = Audience.user(str(company.company_user_id)),
                context    = {"company_name": company.name},
                entity_id  = str(company.id),
                occurrence = decided_at,
                actor_id   = user_id,
            )

        return CustomResponse(
            general_message=f"Company status updated to {updated_status} successfully."
        ).get_success_response()


def _deactivate_company(company, actor_user_id):
    """
    PRD §4.2/§4.3 — soft-offboard a company: reuses the existing unused
    deleted_at/deleted_by columns and flips status to 'deactivated' so every
    existing status='verified' gate (public profile, job/task creation,
    mentor nomination, etc.) rejects it for free. Also revokes all ACCEPTED
    admin-links so a later reactivation doesn't silently resurrect stale
    co-admin authority.
    """
    from utils.utils import DateTimeUtils
    now = DateTimeUtils.get_current_utc_time()

    company.status = "deactivated"
    company.deleted_at = now
    company.deleted_by = actor_user_id
    company.updated_by = actor_user_id
    company.updated_at = now
    company.save(update_fields=["status", "deleted_at", "deleted_by", "updated_by", "updated_at"])

    revoked_links = list(CompanyAdminLink.objects.filter(company=company, status=CompanyAdminLink.Status.ACCEPTED))
    CompanyAdminLink.objects.filter(company=company, status=CompanyAdminLink.Status.ACCEPTED).update(
        status=CompanyAdminLink.Status.REVOKED, revoked_by_id=actor_user_id, revoked_at=now, updated_by_id=actor_user_id,
    )

    # A deactivated company's mentors keep no scoped authority — otherwise a
    # COMPANY_MENTOR grant scoped to this org silently survives deactivation
    # and still grants session/opportunity powers.
    if company.org_id:
        from db.user import MentorScopeGrant
        MentorScopeGrant.objects.filter(
            scope_type=MentorScopeGrant.ScopeType.COMPANY_MENTOR,
            scope_id=str(company.org_id),
            is_active=True,
        ).update(is_active=False, revoked_by_id=actor_user_id, revoked_at=now)

    # Clear any IG sponsorship this company holds — a deactivated company
    # should not keep "sponsored by" branding or sponsor-only metrics access.
    from db.task import InterestGroup
    InterestGroup.objects.filter(sponsor_company=company).update(
        sponsor_company=None, sponsor_status=None, updated_by_id=actor_user_id, updated_at=now,
    )

    return revoked_links


class CompanyDeactivateAPI(APIView):
    """Owner-only self-service deactivation (PRD §4.4.4 — co-admins are explicitly excluded)."""
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Deactivate your own company (owner only). Co-admins cannot perform this action.",
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)
        company = Company.objects.filter(company_user_id=user_id, status="verified").first()
        if not company:
            return CustomResponse(general_message="Verified company profile not found.").get_failure_response(status_code=403)

        revoked_links = _deactivate_company(company, user_id)

        try:
            if revoked_links:
                NotificationService.dispatch(
                    notif_type = NotificationType.COMPANY_DEACTIVATED,
                    audience   = Audience.users([str(link.user_id) for link in revoked_links]),
                    context    = {"company_name": company.name},
                    entity_id  = str(company.id),
                    occurrence = f"delegates:{company.updated_at.isoformat()}",
                    actor_id   = user_id,
                )
            actor = User.every.filter(id=user_id).first()
            _notify_admins_company_action(actor, company, "deactivated (self-service by owner)")
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Failed to notify on company self-deactivation")

        return CustomResponse(general_message="Company deactivated successfully.").get_success_response()


class CompanyAdminDeactivateAPI(APIView):
    """Platform-Admin-only offboarding of any company (fraud, policy violation, etc)."""
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Deactivate any company (platform admin only).",
    )
    @role_required([RoleType.ADMIN.value])
    def post(self, request, company_id):
        user_id = JWTUtils.fetch_user_id(request)
        company = Company.objects.filter(id=company_id, status="verified").first()
        if not company:
            return CustomResponse(general_message="Verified company not found.").get_failure_response(status_code=404)

        revoked_links = _deactivate_company(company, user_id)

        try:
            from db.mentor import SystemActionLog
            actor = User.every.filter(id=user_id).first()

            recipient_ids = [str(company.company_user_id)] + [str(link.user_id) for link in revoked_links]
            NotificationService.dispatch(
                notif_type = NotificationType.COMPANY_DEACTIVATED,
                audience   = Audience.users(recipient_ids),
                context    = {"company_name": company.name},
                entity_id  = str(company.id),
                occurrence = f"admin-triggered:{company.updated_at.isoformat()}",
                actor_id   = user_id,
            )
            SystemActionLog.objects.create(
                action_type=SystemActionLog.ActionType.COMPANY_DEACTIVATED,
                actor_user=actor,
                subject_user=company.company_user,
                entity_name='company',
                entity_id=company.id,
                old_data={'status': 'verified'},
                new_data={'status': 'deactivated'},
                remarks="deactivated by platform admin",
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Failed to notify on admin-triggered company deactivation")

        return CustomResponse(general_message="Company deactivated successfully.").get_success_response()


class CompanyReactivateAPI(APIView):
    """Platform-Admin-only reactivation of a previously deactivated company."""
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Reactivate a previously-deactivated company, restoring verified status (platform admin only).",
    )
    @role_required([RoleType.ADMIN.value])
    def post(self, request, company_id):
        user_id = JWTUtils.fetch_user_id(request)
        company = Company.objects.filter(id=company_id, status="deactivated").first()
        if not company:
            return CustomResponse(general_message="Deactivated company not found.").get_failure_response(status_code=404)

        company.status = "verified"
        company.deleted_at = None
        company.deleted_by = None
        company.updated_by = user_id
        company.save(update_fields=["status", "deleted_at", "deleted_by", "updated_by", "updated_at"])

        NotificationService.dispatch(
            notif_type = NotificationType.COMPANY_REACTIVATED,
            audience   = Audience.user(str(company.company_user_id)),
            context    = {"company_name": company.name},
            entity_id  = str(company.id),
            occurrence = f"reactivated:{company.updated_at.isoformat()}",
            actor_id   = user_id,
        )

        return CustomResponse(general_message="Company reactivated successfully.").get_success_response()


def _notify_admins_company_action(actor, company, action_description):
    """
    Passive admin audit visibility for owner-initiated company-level actions
    (e.g. self-deactivation), mirroring notify_admins_company_mentor_decision's
    shape (PRD §4.4.6/§15): admin gets a notification + SystemActionLog entry,
    with no approval authority over the action itself.
    """
    from db.mentor import SystemActionLog

    NotificationService.dispatch(
        notif_type = NotificationType.COMPANY_DEACTIVATED,
        audience   = Audience.admins(),
        context    = {"company_name": company.name},
        entity_id  = str(company.id),
        occurrence = f"admin-audit:{company.updated_at.isoformat()}",
        actor_id   = actor.id,
    )

    SystemActionLog.objects.create(
        action_type=SystemActionLog.ActionType.COMPANY_DEACTIVATED,
        actor_user=actor,
        subject_user=company.company_user,
        entity_name='company',
        entity_id=company.id,
        old_data={'status': 'verified'},
        new_data={'status': 'deactivated'},
        remarks=action_description,
    )


@public_endpoint(reason="Public company page")
class PublicCompanyProfileAPI(APIView):
    permission_classes = []

    @extend_schema(
        tags=['Public - Company'],
        description="Public endpoint to view a company's profile.",
        responses={200: serializers.PublicCompanyProfileSerializer},
    )
    def get(self, request, slug):
        company = Company.objects.filter(slug=slug, status="verified").first()
        if not company:
            return CustomResponse(
                general_message="Company not found."
            ).get_failure_response(status_code=404)
            
        serializer = serializers.PublicCompanyProfileSerializer(company)
        return CustomResponse(response=serializer.data).get_success_response()


class CompanyAdminSummaryAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Company'],
        description="Get summary stats for companies for the admin dashboard.",
    )
    @role_required([RoleType.ADMIN.value])
    def get(self, request):
        from db.company import Company
        from db.job import CompanyJob
        from db.task import TaskList
        
        companies = Company.objects.all()
        
        data = {
            "total_companies": companies.count(),
            "verified_companies": companies.filter(status="verified").count(),
            "pending_companies": companies.filter(status="pending").count(),
            "rejected_companies": companies.filter(status="rejected").count(),
            "deactivated_companies": companies.filter(status="deactivated").count(),
            "total_jobs": CompanyJob.objects.count(),
            # Consistent with the rest of the company-task surface
            # (CompanyTaskListCreateAPI etc.), which scopes by
            # submitted_by_company rather than the requester's role links —
            # the latter join can also multiply rows per task when a user
            # holds more than one matching role link.
            "total_company_tasks": TaskList.objects.filter(
                submitted_by_company__isnull=False,
                is_deleted=False,
            ).count()
        }
        
        return CustomResponse(response=data).get_success_response()


# ---------------------------------------------------------------------------
# Shared helper — resolves Company for both creator and approved COMPANY_MENTOR
# ---------------------------------------------------------------------------
def _get_company_for_user(user_id):
    """
    Returns the verified Company for a user if they are:
    - the company creator (company_user_id == user_id), OR
    - hold an active COMPANY_MENTOR grant for that company.
    """
    from api.dashboard.mentor.dash_mentor_helper import get_verified_company_for_mentor
    return get_verified_company_for_mentor(user_id)


# ---------------------------------------------------------------------------
# Company Mentor — Nomination endpoints
# ---------------------------------------------------------------------------

class CompanyMentorNominateAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=["Dashboard - Company Mentor"],
        description=(
            "Nominate a platform user as a Company Mentor for your company. "
            "Provide the user's **muid** (e.g. `john-doe@mulearn`). "
            "The user must already be a member of the company's organisation "
            "(i.e. they appear in `UserOrganizationLink` for this company). "
            "Only the verified company creator can nominate. "
            "Nomination IS approval — there is no separate pending step; the "
            "mentor tier is granted immediately. Admin receives a passive "
            "notification and audit-log entry, but has no approval authority "
            "over this tier."
        ),
        request=serializers.CompanyMentorNominateSerializer,
        responses={200: serializers.CompanyMentorListSerializer},
    )
    def post(self, request):
        from api.dashboard.mentor.dash_mentor_helper import get_verified_company_for_mentor

        user_id = JWTUtils.fetch_user_id(request)
        company = get_verified_company_for_mentor(user_id)

        if not company or not is_company_owner_or_admin(user_id, company):
            return CustomResponse(
                general_message="You must be the company owner or an accepted co-admin to nominate mentors."
            ).get_failure_response(status_code=403)

        serializer = serializers.CompanyMentorNominateSerializer(
            data=request.data,
            context={"user_id": user_id, "company": company},
        )
        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()

        application = serializer.save()

        try:
            from db.user import User
            from api.dashboard.mentor.dash_mentor_helper import notify_admins_company_mentor_decision

            nominator = User.every.filter(id=user_id).first()

            NotificationService.dispatch(
                notif_type = NotificationType.MENTOR_NOMINATED,
                audience   = Audience.user(str(application.user_id)),
                context    = {"company_name": company.name},
                entity_id  = str(application.id),
                occurrence = "1",
                actor_id   = user_id,
            )

            # Passive admin visibility + audit log — admin has no approval
            # authority over this decision (§4.5). Left on the legacy path
            # deliberately (not migrated in this pass).
            notify_admins_company_mentor_decision(nominator, application, "approved (via nomination)")
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "Failed to notify/log company-mentor nomination for application %s", application.id
            )

        return CustomResponse(
            general_message="User approved as Company Mentor successfully.",
            response=serializers.CompanyMentorListSerializer(application).data,
        ).get_success_response()


class CompanyMentorApplyAPI(APIView):
    """
    Self-onboarding: any authenticated user applies to become a specific
    company's mentor. Sits PENDING until the company owner reviews it via
    MentorVerifyAPI (owner is the sole verifier for this tier, per §4.2/§4.5).
    """
    permission_classes = [CustomizePermission]

    @extend_schema(
        tags=["Dashboard - Company Mentor"],
        description="Apply to become a mentor for a specific company. Pending until the company owner reviews it.",
        request=serializers.CompanyMentorApplySerializer,
        responses={200: serializers.CompanyMentorListSerializer},
    )
    def post(self, request):
        user_id = JWTUtils.fetch_user_id(request)

        serializer = serializers.CompanyMentorApplySerializer(
            data=request.data, context={"user_id": user_id},
        )
        if not serializer.is_valid():
            return CustomResponse(message=serializer.errors).get_failure_response()

        company = serializer.validated_data["_company"]
        application = serializer.save()

        NotificationService.dispatch(
            notif_type = NotificationType.COMPANY_MENTOR_APPLICATION_SUBMITTED,
            audience   = Audience.user(str(company.company_user_id)),
            context    = {
                "applicant_name": User.objects.filter(id=user_id).values_list("full_name", flat=True).first() or "",
                "company_name":   company.name,
            },
            entity_id  = str(application.id),
            occurrence = "1",
            actor_id   = user_id,
        )

        return CustomResponse(
            general_message="Application submitted successfully. It is pending review by the company owner.",
            response=serializers.CompanyMentorListSerializer(application).data,
        ).get_success_response()


class CompanyMentorListAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=["Dashboard - Company Mentor"],
        description="List all Company Mentor nominations for the authenticated company.",
        responses={200: serializers.CompanyMentorListSerializer(many=True)},
    )
    def get(self, request):
        from api.dashboard.mentor.dash_mentor_helper import get_verified_company_for_mentor

        user_id = JWTUtils.fetch_user_id(request)
        company = get_verified_company_for_mentor(user_id)

        if not company or not is_company_owner_or_admin(user_id, company):
            return CustomResponse(
                general_message="You must be the company owner or an accepted co-admin to view mentor applications."
            ).get_failure_response(status_code=403)

        org = company.org

        if not org:
            return CustomResponse(
                general_message="Company organization record not found."
            ).get_failure_response(status_code=404)

        from db.user import MentorApplication
        applications = MentorApplication.objects.filter(
            mentor_tier=MentorApplication.MentorTier.COMPANY_MENTOR,
            org=org,
        ).select_related("user").order_by("-created_at")

        serializer = serializers.CompanyMentorListSerializer(applications, many=True)
        return CustomResponse(response=serializer.data).get_success_response()
