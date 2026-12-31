"""Write paths for campus submissions (Campus Lead side).

Status-dependent writes lock the submission row and re-check its status inside
the transaction. Submit also writes its system_action_log row there; drafts'
create / edit / delete aren't logged (system_action_log has no value for them).
"""
from django.db import transaction
from django.utils import timezone

from db.campus_submission import (
    CampusCvpTask,
    CampusMument,
    CampusProgram,
    CampusSubmission,
    CampusSubmissionIgLink,
    CampusSubmissionUserLink,
)
from db.events import Event
from db.impact_project import ImpactProject, ImpactProjectUserLink

from .. import audit, queries
from ..errors import SubmissionError
from . import submit_checks

Type = CampusSubmission.SubmissionType
Status = CampusSubmission.Status
UserType = CampusSubmissionUserLink.UserType

# Details keys that map 1:1 onto columns (proof_types, ig_id and ig_ids are handled apart).
LC_FIELDS = [
    "program_type", "circle_meeting_id", "event_id", "topic", "start_date", "end_date",
    "mode", "batch_department", "participant_count",
]
MUMENT_FIELDS = ["theme", "start_date", "end_date", "project_count", "college_recognition"]
IP_FIELDS = [
    "ig_id", "problem_statement", "project_type", "work_summary", "beneficiaries", "beneficiary_count", "reach",
]


# ── helpers ──────────────────────────────────────────────────────────────────

def _pick(data, fields):
    return {f: data[f] for f in fields if f in data}


def _proof_types_value(values):
    return ",".join(values) if values else None


def _lock(submission, allowed_statuses, action_label):
    """Re-read the submission FOR UPDATE and check its status."""
    locked = CampusSubmission.objects.select_for_update().filter(
        pk=submission.pk, deleted_at__isnull=True,
    ).first()
    if locked is None:
        raise SubmissionError("Submission not found.", 404)
    if locked.status not in allowed_statuses:
        raise SubmissionError(f"A {locked.status} submission can't be {action_label}.", 409)
    return locked


def _lock_event(event_id):
    """Lock the event a draft is about to claim and check it's still there.
    Cancelling takes the same lock, so a claim and a cancellation can't pass
    each other. Call inside the write's transaction."""
    event = Event.objects.select_for_update().filter(id=event_id, deleted_at__isnull=True).first()
    if event is None:
        message = "This event has been cancelled or removed."
        raise SubmissionError(message, 409, {"event_id": [message]})


def _lock_cvp_task(task_id, org_id, submission_id=None):
    """Lock the CVP task a draft is about to claim, then check the claim again:
    the serializer checked it before the transaction, so two saves at once could
    both pass. Call inside the write's transaction."""
    task = CampusCvpTask.objects.select_for_update().filter(id=task_id, deleted_at__isnull=True).first()
    if task is None:
        message = "CVP task not found."
    elif queries.cvp_claimed(task_id, org_id, submission_id):
        message = "Your campus already has another submission for this CVP task."
    else:
        return
    raise SubmissionError(message, 409, {"cvp_task_id": [message]})


def _check_lc_source(program, details):
    """Check the program type and its link against the locked row: another edit
    may have changed them since the serializer read them."""
    errors = submit_checks.lc_source_errors(*(
        details.get(field, getattr(program, field))
        for field in ("program_type", "circle_meeting_id", "event_id")
    ))
    if errors:
        raise SubmissionError(" ".join(errors.values()), 409, {k: [v] for k, v in errors.items()})


def _apply(instance, values, actor):
    """Set changed values and save only those columns. True if anything changed."""
    changed = [field for field, value in values.items() if getattr(instance, field) != value]
    if not changed:
        return False
    for field in changed:
        setattr(instance, field, values[field])
    update_fields = list(changed)
    if hasattr(instance, "updated_by_id"):
        instance.updated_by = actor
        update_fields.append("updated_by")
    if any(f.name == "updated_at" for f in instance._meta.concrete_fields):
        update_fields.append("updated_at")
    instance.save(update_fields=update_fields)
    return True


def _soft_delete(instance, actor, now, extra=None):
    values = {"deleted_at": now, "deleted_by_id": actor.id, **(extra or {})}
    for field, value in values.items():
        setattr(instance, field, value)
    instance.updated_by = actor
    instance.save(update_fields=[*values, "updated_by", "updated_at"])


def _sync_soft_links(model, submission, key, desired, actor):
    """Make the submission's live link rows match `desired` ({key value: extra
    columns}). The unique keys cover deleted rows too, so a re-added user or IG
    restores its old row instead of inserting a new one. True if anything changed."""
    now = timezone.now()
    existing = {getattr(row, key): row for row in model.objects.filter(submission=submission)}
    changed = False

    for value, row in existing.items():
        if value not in desired and row.deleted_at is None:
            _soft_delete(row, actor, now)
            changed = True

    for value, extra in desired.items():
        row = existing.get(value)
        if row is None:
            model.objects.create(submission=submission, **{key: value}, **extra, created_by=actor, updated_by=actor)
            changed = True
        elif row.deleted_at is not None:
            row.deleted_at = None
            row.deleted_by = None
            for field, field_value in extra.items():
                setattr(row, field, field_value)
            row.updated_by = actor
            row.save(update_fields=["deleted_at", "deleted_by", *extra, "updated_by", "updated_at"])
            changed = True
        else:
            changed |= _apply(row, extra, actor)
    return changed


def _ip_team_values(member):
    user_type = member["user_type"]
    return {
        "user_type": user_type,
        "contribution_type": member.get("contribution_type"),
        # is_lead stays in step with user_type until a later alter drops it.
        "is_lead": user_type == ImpactProjectUserLink.UserType.LEAD,
    }


def _sync_ip_team(project, members, actor):
    """impact_project_user_link has no soft delete: removed rows are deleted."""
    desired = {m["user"].id: _ip_team_values(m) for m in members}
    existing = {row.user_id: row for row in ImpactProjectUserLink.objects.filter(project=project)}
    changed = False
    for user_id, row in existing.items():
        if user_id not in desired:
            row.delete()
            changed = True
    for user_id, values in desired.items():
        row = existing.get(user_id)
        if row is None:
            ImpactProjectUserLink.objects.create(project=project, user_id=user_id, **values)
            changed = True
        else:
            changed |= _apply(row, values, actor)
    return changed


def _people(members, user_type=None):
    """{user_id: {"user_type": ...}} for campus_submission_user_link."""
    return {m["user"].id: {"user_type": user_type or m["user_type"]} for m in members}


# ── create ───────────────────────────────────────────────────────────────────

def create_submission(org, actor, data):
    """Create a DRAFT submission with its detail row, IGs and people. `data` is
    SubmissionCreateSerializer.validated_data (members carry a resolved `user`)."""
    submission_type = data["submission_type"]
    details = data["details"]
    members = data["members"]
    audit_fields = {"created_by": actor, "updated_by": actor}
    links = {}

    with transaction.atomic():
        if submission_type == Type.LC and details.get("event_id"):
            _lock_event(details["event_id"])
        elif submission_type == Type.CVP and details.get("cvp_task_id"):
            _lock_cvp_task(details["cvp_task_id"], org.id)

        # The parent points to the detail row, so the detail row comes first.
        if submission_type == Type.LC:
            links["campus_program"] = CampusProgram.objects.create(
                proof_types=_proof_types_value(details.get("proof_types")),
                **_pick(details, LC_FIELDS),
                **audit_fields,
            )
        elif submission_type == Type.MUMENT:
            links["campus_mument"] = CampusMument.objects.create(**_pick(details, MUMENT_FIELDS), **audit_fields)
        elif submission_type == Type.IP:
            # The submission title is the source of truth; the project copies it.
            links["impact_project"] = ImpactProject.objects.create(
                org=org,
                title=data["title"],
                description=details.get("work_summary") or "",
                **_pick(details, IP_FIELDS),
                **audit_fields,
            )
        elif submission_type == Type.CVP:
            links["cvp_task_id"] = details.get("cvp_task_id")

        submission = CampusSubmission.objects.create(
            org=org,
            submission_type=submission_type,
            status=Status.DRAFT,
            title=data["title"],
            description=data.get("description") or None,
            drive_url=data.get("drive_url") or None,
            **links,
            **audit_fields,
        )

        ig_ids = []
        if submission_type == Type.LC and details.get("ig_id"):
            ig_ids = [details["ig_id"]]
        elif submission_type == Type.MUMENT:
            ig_ids = details.get("ig_ids", [])
        CampusSubmissionIgLink.objects.bulk_create([
            CampusSubmissionIgLink(submission=submission, ig_id=ig_id, **audit_fields) for ig_id in ig_ids
        ])

        if submission_type == Type.IP:
            ImpactProjectUserLink.objects.bulk_create([
                ImpactProjectUserLink(project=links["impact_project"], user=m["user"], **_ip_team_values(m))
                for m in members
            ])
        else:
            CampusSubmissionUserLink.objects.bulk_create([
                CampusSubmissionUserLink(submission=submission, user=m["user"], user_type=m["user_type"],
                                         **audit_fields)
                for m in members
            ])

    return submission


# ── edit ─────────────────────────────────────────────────────────────────────

def update_submission(submission, actor, data):
    """Apply SubmissionUpdateSerializer.validated_data. Only allowed in DRAFT,
    CHANGES_REQUESTED and REJECTED; the status itself doesn't change."""
    with transaction.atomic():
        sub = _lock(submission, queries.EDITABLE_STATUSES, "edited")
        details = data.get("details")
        members = data.get("members")
        if sub.submission_type == Type.LC and details:
            _check_lc_source(sub.campus_program, details)
            if details.get("event_id"):
                _lock_event(details["event_id"])
        elif sub.submission_type == Type.CVP and details:
            # An unchanged task isn't rechecked, as in the serializer.
            task_id = details.get("cvp_task_id")
            if task_id and task_id != sub.cvp_task_id:
                _lock_cvp_task(task_id, sub.org_id, sub.id)

        parent_values = _pick(data, ["title", "description", "drive_url"])
        for field in ("description", "drive_url"):
            if field in parent_values:
                parent_values[field] = parent_values[field] or None
        if sub.submission_type == Type.CVP and details is not None and "cvp_task_id" in details:
            parent_values["cvp_task_id"] = details["cvp_task_id"]
        parent_changed = _apply(sub, parent_values, actor)
        changed = parent_changed

        if sub.submission_type == Type.LC and details is not None:
            program = sub.campus_program
            values = _pick(details, LC_FIELDS)
            if "proof_types" in details:
                values["proof_types"] = _proof_types_value(details["proof_types"])
            changed |= _apply(program, values, actor)
            if "ig_id" in details:
                desired = {details["ig_id"]: {}} if details["ig_id"] else {}
                changed |= _sync_soft_links(CampusSubmissionIgLink, sub, "ig_id", desired, actor)

        elif sub.submission_type == Type.MUMENT:
            if details is not None:
                changed |= _apply(sub.campus_mument, _pick(details, MUMENT_FIELDS), actor)
                if "ig_ids" in details:
                    desired = {ig_id: {} for ig_id in details["ig_ids"]}
                    changed |= _sync_soft_links(CampusSubmissionIgLink, sub, "ig_id", desired, actor)
            if members is not None:
                changed |= _sync_soft_links(CampusSubmissionUserLink, sub, "user_id", _people(members), actor)

        elif sub.submission_type == Type.IP:
            project = sub.impact_project
            values = _pick(details or {}, IP_FIELDS)
            if "title" in parent_values:
                values["title"] = parent_values["title"]
            if "work_summary" in values:
                values["description"] = values["work_summary"] or ""
            changed |= _apply(project, values, actor)
            if members is not None:
                changed |= _sync_ip_team(project, members, actor)

        elif sub.submission_type == Type.CVP and members is not None:
            changed |= _sync_soft_links(
                CampusSubmissionUserLink, sub, "user_id", _people(members, UserType.VOLUNTEER), actor,
            )

        # A details-only edit still moves the submission up the updated_at list.
        if changed and not parent_changed:
            sub.updated_by = actor
            sub.save(update_fields=["updated_by", "updated_at"])
    return sub


# ── delete ───────────────────────────────────────────────────────────────────

def delete_submission(submission, actor):
    """Soft-delete a DRAFT with its detail and link rows. An LC draft releases
    its meeting / event; an IP draft deletes the impact_project it created."""
    with transaction.atomic():
        sub = _lock(submission, queries.DELETABLE_STATUSES, "deleted")
        now = timezone.now()

        for model in (CampusSubmissionIgLink, CampusSubmissionUserLink):
            for link in model.objects.filter(submission=sub, deleted_at__isnull=True):
                _soft_delete(link, actor, now)

        if sub.submission_type == Type.LC and sub.campus_program is not None:
            # NULL the links so the PROTECT FKs don't block deleting the meeting/event later.
            _soft_delete(sub.campus_program, actor, now, {"circle_meeting_id": None, "event_id": None})
        elif sub.submission_type == Type.MUMENT and sub.campus_mument is not None:
            _soft_delete(sub.campus_mument, actor, now)
        elif sub.submission_type == Type.IP and sub.impact_project is not None:
            # The project exists only for this draft; its team and link rows cascade.
            project = sub.impact_project
            sub.impact_project = None
            sub.save(update_fields=["impact_project"])
            project.delete()

        _soft_delete(sub, actor, now)


# ── submit ───────────────────────────────────────────────────────────────────

def submit_submission(submission, actor):
    """Run the submit checks, then DRAFT -> SUBMITTED or
    CHANGES_REQUESTED / REJECTED -> RESUBMITTED."""
    with transaction.atomic():
        sub = _lock(submission, set(queries.SUBMIT_TRANSITIONS), "submitted")
        # Locks the linked meeting / event / CVP task before the "already claimed" check.
        errors = submit_checks.check_submission(sub)
        if errors:
            raise SubmissionError("Complete the submission before submitting.", 400, errors)

        old_status = sub.status
        new_status = queries.SUBMIT_TRANSITIONS[old_status]
        sub.status = new_status
        sub.updated_by = actor
        sub.save(update_fields=["status", "updated_by", "updated_at"])
        audit.log_submission_status(actor, sub, audit.ActionType.CAMPUS_SUB_SUBMIT, old_status, new_status)
    return sub
