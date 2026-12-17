from django.db.models import Min
from rest_framework.views import APIView

from db.user import DynamicRole, Role, DynamicUser
from utils.permission import CustomizePermission, JWTUtils, verified_role_required
from utils.response import CustomResponse
from utils.types import RoleType, ManagementType
from utils.utils import CommonUtils
from .dynamic_management_serializer import DynamicRoleCreateSerializer, DynamicRoleListSerializer, \
    DynamicRoleUpdateSerializer, RoleDropDownSerializer, DynamicUserCreateSerializer, DynamicUserListSerializer, \
    DynamicUserUpdateSerializer
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers as s


class DynamicRoleAPI(APIView):
    authentication_classes = [CustomizePermission]

    # Verified Admins only: a grant here opens capability-gated endpoints
    # (capability_required), which require a verified Admin themselves.
    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Dynamic Management'],
        description="Create Dynamic Role.",
        request=DynamicRoleCreateSerializer,
        responses={200: DynamicRoleCreateSerializer},
    )
    def post(self, request):  # create
        serializer = DynamicRoleCreateSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(general_message='Dynamic Role created successfully',
                                  response=serializer.data).get_success_response()
        return CustomResponse(message=serializer.errors).get_failure_response()

    # Verified Admins only: a grant here opens capability-gated endpoints
    # (capability_required), which require a verified Admin themselves.
    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Dynamic Management'],
        description="Retrieve Dynamic Role.",
        responses={200: DynamicRoleListSerializer},
    )
    def get(self, request):  # list
        dynamic_roles = DynamicRole.objects.values('type').annotate(role_title=Min('role__title')).order_by('type')

        paginated_queryset = CommonUtils.get_paginated_queryset(
            dynamic_roles, request,
            search_fields=["type", "role__title"],
            sort_fields={'type': 'type',
                         'role': ('role_title', 'type')}
        )
        dynamic_role_serializer = DynamicRoleListSerializer(paginated_queryset.get('queryset'), many=True).data
        return CustomResponse().paginated_response(data=dynamic_role_serializer,
                                                   pagination=paginated_queryset.get('pagination'))

    # Verified Admins only: a grant here opens capability-gated endpoints
    # (capability_required), which require a verified Admin themselves.
    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Dynamic Management'],
        description="Delete Dynamic Role.",
        responses={200: DynamicRoleUpdateSerializer},
    )
    def delete(self, request, type_id):  # delete
        if dynamic_role := DynamicRole.objects.filter(id=type_id).first():
            DynamicRoleUpdateSerializer().destroy(dynamic_role)
            return CustomResponse(
                general_message='Dynamic Role successfully deleted'
            ).get_success_response()
        return CustomResponse(
            general_message='Invalid Dynamic Role'
        ).get_failure_response()

    # Verified Admins only: a grant here opens capability-gated endpoints
    # (capability_required), which require a verified Admin themselves.
    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - Dynamic Management'], description="Partially update Dynamic Role.",
        responses={200: DynamicRoleCreateSerializer},
    )
    def patch(self, request, type_id):
        user_id = JWTUtils.fetch_user_id(request)
        context = {'user_id': user_id}
        dynamic_role = DynamicRole.objects.filter(id=type_id).first()
        serializer = DynamicRoleUpdateSerializer(dynamic_role, data=request.data, context=context)
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(general_message='Dynamic Role updated successfully').get_success_response()
        return CustomResponse(message=serializer.errors).get_failure_response()


class DynamicUserAPI(APIView):
    authentication_classes = [CustomizePermission]

    # Verified Admins only: a grant here opens capability-gated endpoints
    # (capability_required), which require a verified Admin themselves.
    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Dynamic Management'],
        description="Create Dynamic User.",
        request=DynamicUserCreateSerializer,
        responses={200: DynamicUserCreateSerializer},
    )
    def post(self, request):
        serializer = DynamicUserCreateSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(general_message='Dynamic User created successfully',
                                  response=serializer.data).get_success_response()
        return CustomResponse(message=serializer.errors).get_failure_response()

    # Verified Admins only: a grant here opens capability-gated endpoints
    # (capability_required), which require a verified Admin themselves.
    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Dynamic Management'],
        description="Retrieve Dynamic User.",
        responses={200: DynamicUserListSerializer},
    )
    def get(self, request):
        dynamic_users = DynamicUser.objects.values('type').annotate(user_name=Min('user__full_name')).order_by('type')
        if type_filter := request.query_params.get("type"):
            dynamic_users = dynamic_users.filter(type=type_filter)

        paginated_queryset = CommonUtils.get_paginated_queryset(
            dynamic_users, request,
            search_fields=["type", "user__full_name"],
            sort_fields={'type': 'type',
                         'user': ('user_name', 'type')}
        )
        dynamic_user_serializer = DynamicUserListSerializer(paginated_queryset.get('queryset'), many=True).data
        return CustomResponse().paginated_response(data=dynamic_user_serializer,
                                                   pagination=paginated_queryset.get('pagination'))

    # Verified Admins only: a grant here opens capability-gated endpoints
    # (capability_required), which require a verified Admin themselves.
    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(
        tags=['Dashboard - Dynamic Management'],
        description="Delete Dynamic User.",
        responses={200: DynamicUserUpdateSerializer},
    )
    def delete(self, request, type_id):
        if dynamic_user := DynamicUser.objects.filter(id=type_id).first():
            DynamicUserUpdateSerializer().destroy(dynamic_user)
            return CustomResponse(
                general_message='Dynamic User successfully deleted'
            ).get_success_response()
        return CustomResponse(
            general_message='Invalid Dynamic User'
        ).get_failure_response()

    # Verified Admins only: a grant here opens capability-gated endpoints
    # (capability_required), which require a verified Admin themselves.
    @verified_role_required([RoleType.ADMIN.value])
    @extend_schema(tags=['Dashboard - Dynamic Management'], description="Partially update Dynamic User.",
        responses={200: DynamicUserCreateSerializer},
    )
    def patch(self, request, type_id):  # update
        user_id = JWTUtils.fetch_user_id(request)
        context = {'user_id': user_id}
        dynamic_user = DynamicUser.objects.filter(id=type_id).first()
        serializer = DynamicUserUpdateSerializer(dynamic_user, data=request.data, context=context)
        if serializer.is_valid():
            serializer.save()
            return CustomResponse(general_message='Dynamic User updated successfully').get_success_response()
        return CustomResponse(message=serializer.errors).get_failure_response()


class DynamicTypeDropDownAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Dynamic Management'], description="Retrieve Dynamic Type Drop Down.",
        responses={200: inline_serializer(
            name='DynamicTypeDropDownResponse',
            fields={'types': s.ListField(child=s.CharField())},
        )},
    )
    def get(self, request):
        dynamic_types = ManagementType.get_all_values()
        return CustomResponse(response=dynamic_types).get_success_response()


class RoleDropDownAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(
        tags=['Dashboard - Dynamic Management'],
        description="Retrieve Role Drop Down.",
        responses={200: RoleDropDownSerializer},
    )
    def get(self, request):
        roles = Role.objects.all()
        serializer = RoleDropDownSerializer(roles, many=True)
        return CustomResponse(response=serializer.data).get_success_response()
