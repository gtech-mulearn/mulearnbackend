import uuid
from email.mime.image import MIMEImage
from io import BytesIO
from tempfile import NamedTemporaryFile

import decouple
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Value
from django.db.models.functions import Coalesce
from django.http import FileResponse
from openpyxl import load_workbook
from rest_framework.views import APIView

from db.task import VoucherLog, TaskList
from db.user import User
from utils.karma_voucher import generate_karma_voucher, generate_ordered_id
from utils.permission import CustomizePermission, JWTUtils, role_required
from utils.response import CustomResponse
from utils.types import RoleType
from utils.utils import DateTimeUtils
from utils.utils import ImportCSV, CommonUtils
from .karma_voucher_serializer import VoucherLogCSVSerializer, VoucherLogSerializer, VoucherLogCreateSerializer, \
    VoucherLogUpdateSerializer, ALLOWED_MONTHS, ALLOWED_WEEKS
from drf_spectacular.utils import extend_schema, OpenApiResponse


def voucher_serializer_rows(rows):
    """Keep only the fields VoucherLogCSVSerializer accepts from each import row.

    By this point the row's muid and hashtag have been looked up and stored on it as
    user_id and task_id, which is what voucher_log saves, so the text columns aren't
    passed on (the response reads them back from the linked user and task). Columns
    the serializer doesn't know are left out too: extra spreadsheet columns, and the
    None key openpyxl gives a column without a header, e.g. formatted empty cells past
    column G. The project-wide strict serializer patch (mulearnbackend/__init__.py)
    would otherwise fail every row with "<key>: Unknown field.".
    """
    fields = set(VoucherLogCSVSerializer.Meta.fields)
    return [{key: value for key, value in row.items() if key in fields} for row in rows]


class ImportVoucherLogAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value, RoleType.FELLOW.value, RoleType.ASSOCIATE.value])
    @extend_schema(
        tags=['Dashboard - Karma Voucher'],
        description="Create Import Voucher Log.",
        request=VoucherLogCSVSerializer,
        responses={200: VoucherLogCSVSerializer},
    )
    def post(self, request):
        try:
            file_obj = request.FILES['voucher_log']
        except KeyError:
            return CustomResponse(general_message={'File not found.'}).get_failure_response()
        excel_data = ImportCSV()
        excel_data = excel_data.read_excel_file(file_obj)
        if not excel_data:
            return CustomResponse(general_message={'Empty csv file.'}).get_failure_response()

        temp_headers = ['muid', 'karma', 'hashtag',
                        'month', 'week', 'description', 'event']
        first_entry = excel_data[0]
        for key in temp_headers:
            if key not in first_entry:
                return CustomResponse(general_message={f'{key} does not exist in the file.'}).get_failure_response()
        current_user = JWTUtils.fetch_user_id(request)

        excel_data = [row for row in excel_data if any(row.values())]
        valid_rows = []
        error_rows = []
        success_rows = []
        users_to_fetch = set()
        tasks_to_fetch = set()
        for row in excel_data[1:]:
            task_hashtag = row.get('hashtag')
            muid = row.get('muid')
            users_to_fetch.add(muid)
            tasks_to_fetch.add(task_hashtag)
        # Fetching users and tasks in bulk
        users = User.objects.filter(muid__in=users_to_fetch).values(
            'id', 'email', 'full_name', 'muid')
        tasks = TaskList.objects.filter(
            hashtag__in=tasks_to_fetch).values('id', 'hashtag')
        user_dict = {
            user['muid']: (
                user['id'], user['email'],
                user['full_name']
            ) for user in users
        }

        task_dict = {task['hashtag']: task['id'] for task in tasks}

        count = 1
        for row in excel_data[1:]:
            task_hashtag = row.get('hashtag')
            karma = row.get('karma')
            month = row.get('month')
            week = row.get('week')
            muid = row.get('muid')
            description = row.get('description')
            event = row.get('event')
            user_info = user_dict.get(muid)
            if user_info is None:
                row['error'] = f"Invalid muid: {muid}"
                error_rows.append(row)
            else:
                user_id, email, full_name = user_info
                task_id = task_dict.get(task_hashtag)
                if task_id is None:
                    row['error'] = f"Invalid task hashtag: {task_hashtag}"
                    error_rows.append(row)
                elif karma == 0:
                    row['error'] = "Karma cannot be 0"
                    error_rows.append(row)
                elif month is None:
                    row['error'] = "Month cannot be empty"
                    error_rows.append(row)
                elif month not in ALLOWED_MONTHS:
                    row['error'] = f"Month must be one of {ALLOWED_MONTHS}"
                    error_rows.append(row)
                elif week and week not in ALLOWED_WEEKS:
                    row['error'] = f"Week must be one of {ALLOWED_WEEKS}"
                    error_rows.append(row)
                else:
                    existing_codes = set(
                        VoucherLog.objects.values_list('code', flat=True))
                    while generate_ordered_id(count) in existing_codes:
                        count += 1
                    # Preparing valid row data
                    row['user_id'] = user_id
                    row['task_id'] = task_id
                    row['id'] = str(uuid.uuid4())
                    row['code'] = generate_ordered_id(count)
                    row['claimed'] = False
                    row['created_by_id'] = current_user
                    row['updated_by_id'] = current_user
                    row['created_at'] = DateTimeUtils.get_current_utc_time()
                    row['updated_at'] = DateTimeUtils.get_current_utc_time()
                    count += 1
                    valid_rows.append(row)

        voucher_serializer = VoucherLogCSVSerializer(
            data=voucher_serializer_rows(valid_rows), many=True)
        with transaction.atomic():
            if voucher_serializer.is_valid():
                voucher_serializer.save()
            else:
                for row, error in zip(valid_rows, voucher_serializer.errors):
                    if not error:
                        continue
                    if 'code' in error and 'error' in error:
                        error_value = str(error['error'][0])
                    else:
                        # Standard DRF field-level errors, e.g.
                        # {'karma': ['A valid integer is required.']}
                        field, messages = next(iter(error.items()))
                        error_value = f"{field}: {messages[0]}"
                    error_rows.append({
                        'muid': row['muid'],
                        'karma': row['karma'],
                        'week': row['week'],
                        'month': row['month'],
                        'hashtag': row['hashtag'],
                        'description': row['description'],
                        'event': row['event'],
                        'error': error_value,
                    })

                return CustomResponse(
                    general_message='Fix the errors and try again ',
                    response={"Success": [], "Failed": error_rows}
                ).get_failure_response()
            if len(voucher_serializer.data) != len(valid_rows):
                transaction.set_rollback(True)
                return CustomResponse(
                    general_message='Something went wrong. Please try again.').get_failure_response()

        for voucher in voucher_serializer.data:
            muid = voucher['muid']
            code = voucher['code']
            month = voucher['month']
            week = voucher['week']
            karma = voucher['karma']
            task_hashtag = voucher['hashtag']
            full_name = voucher['full_name']
            email = voucher['email']
            description = voucher['description']
            time_or_event = f'{month}/{week}'
            event = voucher['event']
            if event != '' and event is not None:
                time_or_event = f'{event}/{description}'

            success_rows.append({
                'muid': muid,
                'code': code,
                'user': full_name,
                'task': task_hashtag,
                'karma': karma,
                'month': month,
                'week': week,
                'description': description,
                'event': event
            })
            # Preparing email context and attachment
            from_mail = decouple.config("FROM_MAIL")
            subject = "Congratulations on earning Karma points!"
            text = f"""Greetings from GTech MuLearn!
            Great news! You are just one step away from claiming your internship/contribution Karma points.

            Name: {full_name}
            Email: {email}

            To claim your karma points copy this `voucher {code}` and paste it #task-dropbox channel along with your voucher image.
            """

            month_week = f'{month}/{week}'
            karma_voucher_image = generate_karma_voucher(
                name=str(full_name), karma=str(int(karma)), code=code, hashtag=task_hashtag,
                month=month_week)
            karma_voucher_image.seek(0)
            email_obj = EmailMessage(
                subject=subject,
                body=text,
                from_email=from_mail,
                to=[email],
            )
            email_obj.encoding = 'utf-8'
            attachment = MIMEImage(karma_voucher_image.read())
            attachment.add_header(
                'Content-Disposition',
                'attachment',
                filename=f'{str(full_name)}.jpg',
            )
            email_obj.attach(attachment)
            try:
                email_obj.send(fail_silently=False)
            except Exception as e:
                # Log the email error but don't fail the entire operation
                print(f"Failed to send email to {email}: {str(e)}")

        return CustomResponse(
            response={"Success": success_rows, "Failed": error_rows}
        ).get_success_response()


class VoucherLogAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value, RoleType.FELLOW.value, RoleType.ASSOCIATE.value])
    @extend_schema(
        tags=['Dashboard - Karma Voucher'],
        description="Retrieve Voucher Log.",
        responses={200: VoucherLogSerializer},
    )
    def get(self, request):
        voucher_queryset = VoucherLog.objects.select_related(
            'user', 'task', 'created_by', 'updated_by')
        paginated_queryset = CommonUtils.get_paginated_queryset(
            voucher_queryset, request,
            search_fields=["user__full_name",
                           "task__title", "karma", "month", "week", "claimed",
                           "updated_by__full_name",
                           "created_by__full_name",
                           "description", "event", "code"],

            sort_fields={'user': 'user__full_name',
                         'code': 'code',
                         'karma': 'karma',
                         'claimed': 'claimed',
                         'task': 'task__title',
                         'week': 'week',
                         'month': 'month',
                         'updated_by': 'updated_by__full_name',
                         'updated_at': 'updated_at',
                         'created_at': 'created_at',
                         'event': 'event',
                         'description': 'description'
                         }
        )
        voucher_serializer = VoucherLogSerializer(
            paginated_queryset.get('queryset'), many=True).data
        return CustomResponse().paginated_response(data=voucher_serializer,
                                                   pagination=paginated_queryset.get('pagination'))

    @role_required([RoleType.ADMIN.value, RoleType.FELLOW.value, RoleType.ASSOCIATE.value])
    @extend_schema(
        tags=['Dashboard - Karma Voucher'],
        description="Create Voucher Log.",
        request=VoucherLogCreateSerializer,
        responses={200: VoucherLogSerializer},
    )
    def post(self, request):
        serializer = VoucherLogCreateSerializer(
            data=request.data, context={'request': request})
        if serializer.is_valid():
            with transaction.atomic():
                voucher_id = serializer.save().id
                voucher_obj = VoucherLog.objects.select_related(
                    'user', 'task', 'created_by', 'updated_by'
                ).filter(id=voucher_id).first()
                if not voucher_obj:
                    transaction.set_rollback(True)
                    return CustomResponse(
                        general_message='Something went wrong. Please try again.').get_failure_response()
            voucher_data = VoucherLogSerializer(voucher_obj).data
            code = voucher_data['code']
            month = voucher_data['month']
            week = voucher_data['week']
            karma = voucher_data['karma']
            task_hashtag = voucher_obj.task.hashtag
            full_name = voucher_obj.user.full_name
            email = voucher_obj.user.email

            # Preparing email context and attachment
            from_mail = decouple.config("FROM_MAIL")
            subject = "Congratulations on earning Karma points!"
            text = f"""Greetings from GTech µLearn!

            Great news! You are just one step away from claiming your internship/contribution Karma points.
            
            Name: {full_name}
            Email: {email}
            
            To claim your karma points copy this `voucher {code}` and paste it #task-dropbox channel along with your voucher image.
            """

            month_week = f'{month}/{week}'
            karma_voucher_image = generate_karma_voucher(
                name=str(full_name), karma=str(int(karma)), code=code, hashtag=task_hashtag,
                month=month_week)
            karma_voucher_image.seek(0)
            email_obj = EmailMessage(
                subject=subject,
                body=text,
                from_email=from_mail,
                to=[email],
            )
            email_obj.encoding = 'utf-8'
            attachment = MIMEImage(karma_voucher_image.read())
            attachment.add_header(
                'Content-Disposition',
                'attachment',
                filename=f'{str(full_name)}.jpg',
            )
            email_obj.attach(attachment)
            try:
                email_obj.send(fail_silently=False)
            except Exception as e:
                print(f"Failed to send email to {email}: {str(e)}")
            return CustomResponse(general_message='Voucher created successfully',
                                  response=voucher_data).get_success_response()
        return CustomResponse(message=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value, RoleType.FELLOW.value, RoleType.ASSOCIATE.value])
    @extend_schema(
        tags=['Dashboard - Karma Voucher'],
        description="Partially update Voucher Log.",
        request=VoucherLogUpdateSerializer,
        responses={200: VoucherLogSerializer},
    )
    def patch(self, request, voucher_id):
        user_id = JWTUtils.fetch_user_id(request)
        context = {'user_id': user_id}
        voucher = VoucherLog.objects.filter(
            id=voucher_id, claimed=False).first()
        if not voucher:
            return CustomResponse(general_message="Voucher Not available").get_failure_response()
        serializer = VoucherLogUpdateSerializer(
            voucher, data=request.data, context=context)
        if serializer.is_valid():
            serializer.save()
            voucher = VoucherLog.objects.select_related(
                'user', 'task', 'created_by', 'updated_by'
            ).get(id=voucher_id)
            voucher_data = VoucherLogSerializer(voucher).data
            return CustomResponse(general_message='Voucher updated successfully',
                                  response=voucher_data).get_success_response()
        return CustomResponse(message=serializer.errors).get_failure_response()

    @role_required([RoleType.ADMIN.value, RoleType.FELLOW.value, RoleType.ASSOCIATE.value])
    @extend_schema(tags=['Dashboard - Karma Voucher'], description="Delete Voucher Log.",
        responses={200: VoucherLogSerializer},
    )
    def delete(self, request, voucher_id):
        if voucher_log := VoucherLog.objects.filter(id=voucher_id).first():
            if voucher_log.claimed:
                return CustomResponse(
                    general_message='Cannot delete a voucher that has already been claimed.'
                ).get_failure_response()
            voucher_log.delete()
            return CustomResponse(
                general_message='Voucher successfully deleted'
            ).get_success_response()
        return CustomResponse(
            general_message='Invalid Voucher'
        ).get_failure_response()


class ExportVoucherLogAPI(APIView):
    authentication_classes = [CustomizePermission]

    @role_required([RoleType.ADMIN.value, RoleType.FELLOW.value, RoleType.ASSOCIATE.value])
    @extend_schema(
        tags=['Dashboard - Karma Voucher'],
        description="Retrieve Export Voucher Log.",
        responses={200: VoucherLogSerializer},
    )
    def get(self, request):
        voucher_serializer = VoucherLog.objects.all()
        voucher_serializer_data = VoucherLogSerializer(
            voucher_serializer, many=True).data

        return CommonUtils.generate_csv(voucher_serializer_data, 'Voucher Log')


class VoucherBaseTemplateAPI(APIView):
    authentication_classes = [CustomizePermission]

    @extend_schema(tags=['Dashboard - Karma Voucher'], description="Retrieve Voucher Base Template.",
        responses={200: OpenApiResponse(description="XLSX file download")},
    )
    def get(self, request):
        wb = load_workbook('./excel-templates/voucher_base_template.xlsx')
        ws = wb['Data Definitions']
        hashtags = TaskList.objects.all().values_list('hashtag', flat=True)
        data = {
            'hashtag': hashtags,
            'month': ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September',
                      'October', 'November', 'December'],
            'week': ['W1', 'W2', 'W3', 'W4', 'W5']
        }
        # Write data column-wise
        for col_num, (col_name, col_values) in enumerate(data.items(), start=1):
            for row, value in enumerate(col_values, start=2):
                ws.cell(row=row, column=col_num, value=value)
        # Save the file
        with NamedTemporaryFile() as tmp:
            tmp.close()  # with statement opened tmp, close it so wb.save can open it
            wb.save(tmp.name)
            with open(tmp.name, 'rb') as f:
                f.seek(0)
                new_file_object = f.read()
        return FileResponse(BytesIO(new_file_object), as_attachment=True, filename='voucher_base_template.xlsx')
