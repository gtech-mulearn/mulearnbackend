"""GET /api/v1/leaderboard/students/, as it behaves today (one of issue 0040's busy routes).

Public: no token. A student shows when they have the Student role, a college and exist_in_guild.
"""

import pytest
from rest_framework.test import APIClient

from db.task import Wallet
from tests.characterization import factories

pytestmark = [pytest.mark.mysql, pytest.mark.django_db]

URL = "/api/v1/leaderboard/students/"


@pytest.fixture
def board(make_user):
    college = factories.OrganizationFactory(title="Board College", code="BRDCOL")
    for name, karma in (("Board First", 300), ("Board Second", 200)):
        slug = name.lower().replace(" ", "-")
        user = make_user(
            roles=["Student"], muid=f"{slug}@mulearn", full_name=name, email=f"{slug}@example.com", exist_in_guild=True
        )
        factories.UserOrganizationLinkFactory(user=user, org=college)
        Wallet.objects.filter(user=user).update(karma=karma)
    # Not on the board: no college.
    make_user(
        roles=["Student"],
        muid="board-away@mulearn",
        full_name="Board Away",
        email="board-away@example.com",
        exist_in_guild=True,
    )


def test_anyone_gets_the_top_students(board, assert_envelope, golden):
    response = APIClient().get(URL)

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "leaderboard_students")


def test_a_page_of_the_board(board, assert_envelope, golden):
    response = APIClient().get(URL, {"pageIndex": 2, "perPage": 1})

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "leaderboard_students_page")


def test_a_search_keeps_full_board_ranks(board, assert_envelope, golden):
    response = APIClient().get(URL, {"search": "second"})

    assert_envelope(response, has_error=False, status_code=200)
    golden(response, "leaderboard_students_search")


def test_a_page_index_that_isnt_a_number(board, golden):
    response = APIClient().get(URL, {"pageIndex": "abc", "perPage": "x"})

    golden(response, "leaderboard_students_bad_page")
