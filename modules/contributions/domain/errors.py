"""The contributions module's domain errors (issue 0082). Registered codes are a public contract:
clients branch on them, so never rename or remove one (building_blocks/errors.py)."""

from building_blocks.errors import Conflict, Forbidden, NotFound, Unprocessable, ValidationFailed, error_code


@error_code("contributions.self_approval_not_allowed", "Can't decide your own submission")
class SelfApprovalNotAllowed(Forbidden):
    public_message = "You can't approve, reject or peer-approve your own submission."


@error_code("contributions.stale_generation", "Submission has moved on")
class StaleGeneration(Conflict):
    public_message = "This submission changed since you loaded it. Reload it and decide again."


@error_code("contributions.invalid_transition", "Not allowed in this state")
class InvalidTransition(Conflict):
    public_message = "This submission's current state doesn't allow that."


@error_code("contributions.already_reversed", "Already reversed")
class AlreadyReversed(Conflict):
    public_message = "That entry has already been reversed."


@error_code("contributions.not_reversible", "Entry can't be reversed")
class NotReversible(Unprocessable):
    public_message = "Only awards and adjustments can be reversed."


@error_code("contributions.adjustment_below_zero", "Adjustment would go below zero")
class AdjustmentBelowZero(Unprocessable):
    public_message = "A negative adjustment can't take a balance below zero."


@error_code("contributions.invalid_amount", "Invalid amount")
class InvalidAmount(ValidationFailed):
    public_message = "The amount must be a whole number above zero."


@error_code("contributions.invalid_source_ref", "Invalid source reference")
class InvalidSourceRef(ValidationFailed):
    public_message = "The source reference isn't valid."


@error_code("contributions.source_ref_taken", "Source reference already used")
class SourceRefTaken(Conflict):
    public_message = "That source reference already belongs to another submission."


@error_code("contributions.invalid_proof", "Invalid proof")
class InvalidProof(ValidationFailed):
    public_message = "The proof must be a link of at most 500 characters."


@error_code("contributions.task_not_available", "Task not available")
class TaskNotAvailable(Unprocessable):
    public_message = "That task doesn't take submissions."


@error_code("contributions.task_not_found", "Task not found")
class TaskNotFound(NotFound):
    public_message = "No task that takes submissions has this hashtag."


@error_code("contributions.submission_not_found", "Submission not found")
class SubmissionNotFound(NotFound):
    public_message = "There's no such submission."


@error_code("contributions.entry_not_found", "Ledger entry not found")
class EntryNotFound(NotFound):
    public_message = "There's no such ledger entry."


@error_code("contributions.invalid_decision", "Invalid decision")
class InvalidDecision(ValidationFailed):
    public_message = 'The decision must be "approve" or "reject".'


@error_code("contributions.invalid_reason", "Invalid reason")
class InvalidReason(ValidationFailed):
    public_message = "Give a reason of at most 255 characters."


@error_code("contributions.wallet_missing", "No wallet")
class WalletMissing(Conflict):
    public_message = "This member has no wallet, so no karma can be added or taken. Signup creates one."


@error_code("contributions.self_adjustment_not_allowed", "Can't change your own balance")
class SelfAdjustmentNotAllowed(Forbidden):
    public_message = "Nobody adjusts their own karma or reverses an entry on their own account: another admin must."
