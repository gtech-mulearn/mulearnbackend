"""
Complexity questionnaire for intern tasks.

A Lead answers seven questions when creating a task. The points add up to a
score, and the score suggests a complexity. The Lead may move it one level with
a written reason. Complexity sets the task's base karma
(utils/intern_task_karma.py), so everything here is worked out on the server.

If the questions, points or bands change, raise QUESTIONNAIRE_VERSION: each task
stores the version it was answered with.
"""
from utils.types import InternTaskComplexity

QUESTIONNAIRE_VERSION = 1
OVERRIDE_REASON_MAX_LENGTH = 500

LEVELS = [level.value[0] for level in InternTaskComplexity]  # LOW .. CRITICAL, in order

# An answer is sent as its points; the options of a question are worth 0, 1, 2, ...
QUESTIONS = [
    {
        "key": "duration",
        "question": "How long should this take a typical intern?",
        "options": ["Under 4 hours", "4–8 hours", "2–3 days", "4 or more days"],
    },
    {
        "key": "size",
        "question": "How big is the change?",
        "options": [
            "One small fix", "One screen, endpoint or feature", "Several connected parts",
            "Across several systems or repos",
        ],
    },
    {
        "key": "learning",
        "question": "Does the intern need to learn something new?",
        "options": ["No", "A little", "Mostly new ground"],
    },
    {
        "key": "clarity",
        "question": "How clear are the requirements?",
        "options": ["Fully specified", "Some decisions to make", "The intern must design the solution"],
    },
    {
        "key": "dependencies",
        "question": "Does it depend on other people?",
        "options": ["No", "Waits on someone's work or review", "Coordinates across people or teams"],
    },
    {
        "key": "risk",
        "question": "What if it's done wrong?",
        "options": ["Minor or internal", "Slows the team", "Affects real users, production or data"],
    },
    {
        "key": "testing",
        "question": "How much testing does it need?",
        "options": [
            "Quick manual check", "Tests or a review",
            "Thorough testing, such as security or data correctness",
        ],
    },
]
MAX_SCORE = sum(len(question["options"]) - 1 for question in QUESTIONS)

# (highest score of the band, level)
BANDS = [(3, "LOW"), (7, "MEDIUM"), (11, "HIGH"), (MAX_SCORE, "CRITICAL")]

# Limits set by the "duration" answer: a task under 4 hours is at most MEDIUM,
# one of 4 or more days is at least MEDIUM.
SHORT_TASK, SHORT_TASK_MAX = 0, "MEDIUM"
LONG_TASK, LONG_TASK_MIN = 3, "MEDIUM"


class ComplexityError(Exception):
    """An invalid answer set or level. `field` is the request field it is about."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field = field
        self.message = message


def allowed_levels(answers):
    """The levels the duration answer allows, lowest first."""
    levels = LEVELS
    if answers["duration"] == SHORT_TASK:
        levels = levels[:levels.index(SHORT_TASK_MAX) + 1]
    if answers["duration"] == LONG_TASK:
        levels = levels[levels.index(LONG_TASK_MIN):]
    return levels


def clean_answers(answers):
    """The answers as {question key: points}. Raises ComplexityError unless every question is answered."""
    if not isinstance(answers, dict):
        raise ComplexityError("complexity_answers", "Answer all the complexity questions.")
    unknown = set(answers) - {question["key"] for question in QUESTIONS}
    if unknown:
        raise ComplexityError("complexity_answers", f"Unknown question: {sorted(map(str, unknown))[0]}.")
    cleaned = {}
    for question in QUESTIONS:
        key, highest = question["key"], len(question["options"]) - 1
        value = answers.get(key)
        if value is None:
            raise ComplexityError("complexity_answers", f"Answer the question: {question['question']}")
        # bool is an int in Python: true would count as 1 point.
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= highest:
            raise ComplexityError("complexity_answers", f"'{key}' must be a whole number from 0 to {highest}.")
        cleaned[key] = value
    return cleaned


def suggest(answers):
    """(score, suggested level) for cleaned answers."""
    score = sum(answers.values())
    level = next(level for highest, level in BANDS if score <= highest)
    allowed = allowed_levels(answers)
    if level not in allowed:
        level = allowed[-1] if LEVELS.index(level) > LEVELS.index(allowed[-1]) else allowed[0]
    return score, level


def evaluate(answers, chosen=None, reason=None):
    """
    The questionnaire fields to store on a task. `chosen` is the Lead's level (the
    suggestion when empty); one that differs from the suggestion needs a reason and
    can be at most one level away. Raises ComplexityError.
    """
    answers = clean_answers(answers)
    score, suggested = suggest(answers)
    chosen = chosen or suggested
    if chosen not in LEVELS:
        raise ComplexityError("complexity", f"Complexity must be one of {', '.join(LEVELS)}.")
    reason = (reason or "").strip() or None

    if chosen not in allowed_levels(answers):
        if answers["duration"] == SHORT_TASK:
            raise ComplexityError("complexity", f"A task under 4 hours can't be above {SHORT_TASK_MAX}.")
        raise ComplexityError("complexity", "A task of 4 or more days can't be LOW.")
    if abs(LEVELS.index(chosen) - LEVELS.index(suggested)) > 1:
        raise ComplexityError(
            "complexity", f"The suggested complexity is {suggested}. You can move it one level at most."
        )
    if chosen == suggested:
        reason = None
    elif not reason:
        raise ComplexityError(
            "complexity_override_reason", f"Give a reason for choosing {chosen} instead of {suggested}."
        )
    elif len(reason) > OVERRIDE_REASON_MAX_LENGTH:
        raise ComplexityError(
            "complexity_override_reason", f"The reason can be at most {OVERRIDE_REASON_MAX_LENGTH} characters."
        )

    return {
        "complexity": chosen,
        "complexity_answers": answers,
        "complexity_score": score,
        "suggested_complexity": suggested,
        "complexity_override_reason": reason,
        "questionnaire_version": QUESTIONNAIRE_VERSION,
    }


def questionnaire():
    """The questionnaire as the API returns it, with everything needed to score it live."""
    return {
        "version": QUESTIONNAIRE_VERSION,
        "max_score": MAX_SCORE,
        "questions": [
            {
                "key": question["key"],
                "question": question["question"],
                "options": [{"points": i, "label": label} for i, label in enumerate(question["options"])],
            }
            for question in QUESTIONS
        ],
        "bands": [{"max_score": highest, "complexity": level} for highest, level in BANDS],
        "limits": [
            {"question": "duration", "points": SHORT_TASK, "max_complexity": SHORT_TASK_MAX},
            {"question": "duration", "points": LONG_TASK, "min_complexity": LONG_TASK_MIN},
        ],
        "levels": LEVELS,
        "max_override_levels": 1,
    }
