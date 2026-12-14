import datetime
import json

from celery import shared_task
from django.core.cache import cache

from api.leaderboard.boards import display_rows, monthly_college_board, monthly_student_board, student_board
from building_blocks.scheduling import scheduled

STUDENTS_ALL_KEY = "leaderboard:students:all"
TTL = 60 * 60 * 13  # 13 hours


def _build_students_leaderboard():
    board = student_board()
    return display_rows(board[:20], students=True)


def _build_students_monthly_leaderboard():
    board = monthly_student_board()
    return display_rows(board[:20], students=True)


def _build_college_monthly_leaderboard():
    return list(monthly_college_board()[:20])


@shared_task
@scheduled("refresh-leaderboards-cron")
def refresh_leaderboards():
    # Board 1 — students all-time
    data = _build_students_leaderboard()
    cache.set(STUDENTS_ALL_KEY, json.dumps(data), timeout=TTL)
    print(f"[leaderboard_cron] students:all pushed — {len(data)} rows")

    # Board 2 — students monthly
    month_label = datetime.datetime.utcnow().strftime("%Y-%m")
    monthly_key = f"leaderboard:students:month:{month_label}"
    monthly_data = _build_students_monthly_leaderboard()
    cache.set(monthly_key, json.dumps(monthly_data), timeout=TTL)
    print(f"[leaderboard_cron] students:month:{month_label} pushed — {len(monthly_data)} rows")

    # Board 3 — college monthly
    college_monthly_key = f"leaderboard:college:month:{month_label}"
    college_monthly_data = _build_college_monthly_leaderboard()
    cache.set(college_monthly_key, json.dumps(college_monthly_data), timeout=TTL)
    print(f"[leaderboard_cron] college:month:{month_label} pushed — {len(college_monthly_data)} rows")
