"""The bulk voucher import must ignore spreadsheet columns that aren't voucher fields.

openpyxl returns every column up to the sheet's used range, so a column past G that
only carries formatting, or a stray note, comes back with a None header and every row
dict gets a None key. The project-wide strict serializer patch (mulearnbackend/__init__.py)
rejects keys a serializer doesn't declare, so every row failed with "None: Unknown field."
(reported from production on 2026-12-04: 0 imported, 42 failed).
"""
import io

import openpyxl
import pytest
from openpyxl.styles import Font
from rest_framework.exceptions import ValidationError

from api.dashboard.karma_voucher.karma_voucher_serializer import VoucherLogCSVSerializer
from api.dashboard.karma_voucher.karma_voucher_view import voucher_serializer_rows
from utils.utils import ImportCSV

HEADERS = ["muid", "karma", "hashtag", "month", "week", "description", "event"]


def _workbook(add_extra_column):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(HEADERS)
    ws.append(["learner@mulearn", 50, "#task", "July", "W1", "Intern work", None])
    add_extra_column(ws)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _formatted_empty_column(ws):
    ws.cell(row=1, column=8).font = Font(bold=True)


def _stray_note(ws):
    ws.cell(row=2, column=8, value="note")


def _named_extra_column(ws):
    ws.cell(row=1, column=8, value="name")
    ws.cell(row=2, column=8, value="Learner")


def _with_view_fields(row):
    """A data row as the view has it after resolving the user and task."""
    return {
        **row,
        "user_id": "user-1",
        "task_id": "task-1",
        "id": "voucher-1",
        "code": "P0412260001",
        "claimed": False,
        "created_by_id": "admin-1",
        "updated_by_id": "admin-1",
        "created_at": "2026-12-04T10:00:00Z",
        "updated_at": "2026-12-04T10:00:00Z",
    }


@pytest.mark.parametrize(
    "add_extra_column",
    [_formatted_empty_column, _stray_note, _named_extra_column],
    ids=["formatted-empty-column", "stray-note", "named-extra-column"],
)
def test_rows_sent_to_the_serializer_carry_only_its_fields(add_extra_column):
    header, data_row = ImportCSV().read_excel_file(_workbook(add_extra_column))

    [cleaned] = voucher_serializer_rows([_with_view_fields(data_row)])

    assert set(cleaned) <= set(VoucherLogCSVSerializer().fields)
    assert cleaned == {
        "user_id": "user-1",
        "task_id": "task-1",
        "id": "voucher-1",
        "code": "P0412260001",
        "claimed": False,
        "created_by_id": "admin-1",
        "updated_by_id": "admin-1",
        "created_at": "2026-12-04T10:00:00Z",
        "updated_at": "2026-12-04T10:00:00Z",
        "karma": 50,
        "month": "July",
        "week": "W1",
        "description": "Intern work",
        "event": None,
    }


def test_a_column_without_a_header_reaches_the_rows_as_a_none_key():
    # The precondition behind the production failure.
    header, data_row = ImportCSV().read_excel_file(_workbook(_formatted_empty_column))

    assert None in header
    assert None in data_row


def test_the_strict_patch_rejects_a_none_key_with_the_reported_message():
    # Unfiltered, this is the error every row got in production.
    with pytest.raises(ValidationError) as excinfo:
        VoucherLogCSVSerializer().to_internal_value({None: None, "karma": 50})

    assert excinfo.value.detail == {None: ["Unknown field."]}
