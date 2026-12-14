"""Deleting a meeting report takes its karma back once, even when two deletes race.

A double click sends two deletes. Both pass the view's checks before either commits. The second
used to wait on the first's row locks, then remove each attendee's newest award for the hashtag,
which by then was an earlier meeting's, and debit again. Now each delete withdraws the report with
a conditional update first, and the one that matches nothing stops.

transaction=True: the race needs two connections, so the rows are committed, and each test
deletes what it created (every table is unmanaged, so Django's flush doesn't).
"""

import threading
import time
import uuid
from datetime import timedelta

import pytest
from django.conf import settings
from django.db import connections
from rest_framework.test import APIClient

from api.dashboard.learningcircle import learningcircle_views
from db.learning_circle import CircleMeetingAttendees, CircleMeetingLog, LearningCircle
from db.task import InterestGroup, KarmaActivityLog, TaskList, TaskType, Wallet
from db.user import User
from tests.characterization.harness import mint_token
from utils import karma as karma_utils
from utils.types import Lc
from utils.utils import DateTimeUtils

pytestmark = [pytest.mark.mysql, pytest.mark.django_db(transaction=True)]

START = 500
# How long the first delete holds its transaction open while the second one runs into its locks.
OVERLAP_SECONDS = 1.0


def make_user(world_tag):
    tag = f"{world_tag}-{uuid.uuid4().hex[:8]}"
    user = User.objects.create(
        id=str(uuid.uuid4()), muid=f"lc-race-{tag}@mulearn", full_name="LC race", email=f"lc-race-{tag}@example.com"
    )
    Wallet.objects.create(id=str(uuid.uuid4()), user=user, karma=START, created_by_id=user.id, updated_by_id=user.id)
    return user


def award(user, task, days_ago):
    row = KarmaActivityLog.objects.create(
        id=str(uuid.uuid4()),
        user=user,
        task=task,
        karma=task.karma,
        created_by_id=user.id,
        updated_by_id=user.id,
        appraiser_approved=True,
        peer_approved=True,
    )
    # created_at decides which award is the newest.
    KarmaActivityLog.objects.filter(id=row.id).update(
        created_at=DateTimeUtils.get_current_utc_time() - timedelta(days=days_ago)
    )
    return row.id


@pytest.fixture
def world(monkeypatch):
    """An organizer, two attendees, a meeting whose report is submitted, and two awards each:
    an earlier meeting's and this one's, for both report hashtags."""
    monkeypatch.setattr(karma_utils, "notify_karma_change", lambda *args, **kwargs: None)
    system = settings.SYSTEM_ADMIN_ID
    tag = uuid.uuid4().hex[:8]
    created_tasks = []
    try:
        yield _build(tag, system, created_tasks)
    finally:
        # Also after a failed setup: whatever was created is committed.
        _remove(tag, created_tasks)


def _build(tag, system, created_tasks):
    """The rows world() yields. Tasks for the two hashtags are created only if the database has none."""

    def task_for(hashtag, karma):
        task = TaskList.objects.filter(hashtag=hashtag).first()
        if task is None:
            task_type = TaskType.objects.create(
                id=str(uuid.uuid4()),
                title=f"lc-race-{uuid.uuid4().hex[:8]}",
                created_by_id=system,
                updated_by_id=system,
            )
            task = TaskList.objects.create(
                id=str(uuid.uuid4()),
                hashtag=hashtag,
                title=hashtag,
                karma=karma,
                type=task_type,
                created_by_id=system,
                updated_by_id=system,
            )
            created_tasks.append(task)
        return task

    lc_task = task_for(Lc.LC_REPORT_HASHTAG.value, Lc.LC_REPORT_KARMA.value)
    attendee_task = task_for(Lc.ATTENDEE_REPORT_SUBMIT_HASHTAG.value, Lc.ATTENDEE_REPORT_SUBMIT_KARMA.value)
    organizer = make_user(tag)
    attendees = [make_user(tag), make_user(tag)]
    ig = InterestGroup.objects.create(
        id=str(uuid.uuid4()), name=f"LC race {tag}", code=tag[:10], created_by=organizer, updated_by=organizer
    )
    circle = LearningCircle.objects.create(
        id=str(uuid.uuid4()), ig=ig, title="LC race", description="LC race", created_by=organizer
    )
    meeting = CircleMeetingLog.objects.create(
        id=str(uuid.uuid4()),
        circle_id=circle,
        meet_code=tag[:6],
        title="Meeting",
        description="Meeting",
        mode="online",
        coord_x=0,
        coord_y=0,
        meet_place="online",
        meet_time=DateTimeUtils.get_current_utc_time() - timedelta(hours=2),
        duration=60,
        is_report_submitted=True,
        report_text="minutes",
        created_by=organizer,
    )
    for attendee in attendees:
        CircleMeetingAttendees.objects.create(
            id=str(uuid.uuid4()),
            meet_id=meeting,
            user_id=attendee,
            is_joined=True,
            is_lc_approved=True,
            is_report_submitted=True,
            report_text="mine",
        )
        for task in (lc_task, attendee_task):
            award(attendee, task, days_ago=7)  # an earlier meeting's
            award(attendee, task, days_ago=0)  # this meeting's
    return {
        "organizer": organizer,
        "attendees": attendees,
        "meeting": meeting,
        "lc_task": lc_task,
        "attendee_task": attendee_task,
    }


def _remove(tag, created_tasks):
    user_ids = list(User.objects.filter(muid__startswith=f"lc-race-{tag}-").values_list("id", flat=True))
    KarmaActivityLog.objects.filter(user_id__in=user_ids).delete()
    CircleMeetingAttendees.objects.filter(user_id__in=user_ids).delete()
    CircleMeetingLog.objects.filter(created_by__in=user_ids).delete()
    LearningCircle.objects.filter(ig__name=f"LC race {tag}").delete()
    InterestGroup.objects.filter(name=f"LC race {tag}").delete()
    for task in created_tasks:
        TaskList.objects.filter(id=task.id).delete()
        TaskType.objects.filter(id=task.type_id).delete()
    Wallet.objects.filter(user_id__in=user_ids).delete()
    User.objects.filter(id__in=user_ids).delete()


def client_for(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {mint_token(user, ['Student'])}")
    return client


def awards_left(user, task):
    return KarmaActivityLog.objects.filter(user=user, task=task).count()


def karma_of(user):
    return Wallet.objects.get(user=user).karma


def race(monkeypatch, send):
    """Two calls of send(): the second starts while the first is inside its transaction, holding
    its row locks, and gets OVERLAP_SECONDS to reach them. Returns both responses."""
    responses = {}
    real_remove = learningcircle_views.remove_karma
    second = threading.Thread(target=lambda: _run(responses, "second", send))

    def remove_while_another_delete_runs(*args, **kwargs):
        if not second.is_alive() and "second" not in responses:
            second.start()
            time.sleep(OVERLAP_SECONDS)
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(learningcircle_views, "remove_karma", remove_while_another_delete_runs)
    responses["first"] = send()
    second.join(timeout=30)
    assert not second.is_alive()
    return responses["first"], responses["second"]


def _run(responses, key, send):
    try:
        responses[key] = send()
    finally:
        connections.close_all()


def test_two_racing_deletes_of_the_meeting_report_take_the_karma_back_once(world, monkeypatch):
    url = f"/api/v1/dashboard/learningcircle/meeting/report/{world['meeting'].id}/"
    organizer = world["organizer"]

    first, second = race(monkeypatch, lambda: client_for(organizer).delete(url))

    assert first.json()["hasError"] is False
    assert second.json()["hasError"] is True
    for attendee in world["attendees"]:
        assert awards_left(attendee, world["lc_task"]) == 1  # the earlier meeting's award stays
        assert karma_of(attendee) == START - Lc.LC_REPORT_KARMA.value
    meeting = CircleMeetingLog.objects.get(id=world["meeting"].id)
    assert (meeting.is_report_submitted, meeting.report_text) == (False, None)


def test_two_racing_deletes_of_an_attendee_report_take_the_karma_back_once(world, monkeypatch):
    # An attendee can withdraw their own report until the organizer submits the meeting's.
    CircleMeetingLog.objects.filter(id=world["meeting"].id).update(is_report_submitted=False)
    attendee = world["attendees"][0]
    url = f"/api/v1/dashboard/learningcircle/meeting/attendee-report/{world['meeting'].id}/"

    first, second = race(monkeypatch, lambda: client_for(attendee).delete(url))

    assert first.json()["hasError"] is False
    assert second.json()["hasError"] is True
    assert awards_left(attendee, world["attendee_task"]) == 1
    assert karma_of(attendee) == START - Lc.ATTENDEE_REPORT_SUBMIT_KARMA.value
    row = CircleMeetingAttendees.objects.get(meet_id=world["meeting"], user_id=attendee)
    assert (row.is_report_submitted, row.report_text, row.report_link) == (False, None, None)
