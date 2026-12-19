import os
import re
import sys
import uuid
from pathlib import Path

from decouple import config
import django

from connection import execute

BASE_DIR = Path(__file__).resolve().parent.parent
os.chdir(BASE_DIR)
sys.path.append(str(BASE_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mulearnbackend.settings")
django.setup()

DB_NAME = config("DATABASE_NAME")
SYSTEM_ADMIN_ID = config("SYSTEM_ADMIN_ID")

REQUIRED_ACTION_TYPES = [
    "TASK_CREATE",
    "TASK_UPDATE",
    "TASK_RESUBMIT",
    "TASK_DELETE",
    "TASK_REVIEW",
]

CLUSTER_ROLES = [
    ("coder ClusterIGLead", "Coder Cluster IG Lead"),
    ("creative ClusterIGLead", "Creative Cluster IG Lead"),
    ("maker ClusterIGLead", "Maker Cluster IG Lead"),
    ("manager ClusterIGLead", "Manager Cluster IG Lead"),
    ("others ClusterIGLead", "Others Cluster IG Lead"),
]


def extend_system_action_log_enum():
    query = f"""
        SELECT COLUMN_TYPE
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = '{DB_NAME}'
          AND TABLE_NAME = 'system_action_log'
          AND COLUMN_NAME = 'action_type';
    """
    result = execute(query)
    if not result:
        raise RuntimeError(
            "[alter-1.65] Table/column system_action_log.action_type not found; aborting migration."
        )

    col_type = result[0][0]
    if not col_type.lower().startswith("enum("):
        print(f"[alter-1.65] action_type is '{col_type}', not ENUM. Skipping.")
        return

    existing_values = re.findall(r"'([^']*)'", col_type)
    missing = [val for val in REQUIRED_ACTION_TYPES if val not in existing_values]
    if not missing:
        print("[alter-1.65] system_action_log.action_type already includes all task audit actions.")
        return

    updated_values = existing_values + missing
    enum_sql = ", ".join(f"'{val}'" for val in updated_values)
    execute(
        f"ALTER TABLE `system_action_log` MODIFY COLUMN `action_type` ENUM({enum_sql}) NOT NULL;"
    )
    print(f"[alter-1.65] Added {missing} to system_action_log.action_type ENUM.")


def seed_cluster_lead_roles():
    for title, description in CLUSTER_ROLES:
        existing = execute(f"SELECT id, description FROM `role` WHERE `title` = '{title}' LIMIT 1;")
        if existing:
            if existing[0][1] != description:
                execute(
                    f"""
                    UPDATE `role`
                    SET `description` = '{description}', `updated_by` = '{SYSTEM_ADMIN_ID}', `updated_at` = NOW()
                    WHERE `id` = '{existing[0][0]}';
                    """
                )
                print(f"[alter-1.65] Updated description for role '{title}'.")
            else:
                print(f"[alter-1.65] Role '{title}' already exists. Skipping.")
            continue

        legacy_title = title.replace(" ClusterIGLead", " ClusterLead")
        legacy_existing = execute(
            f"SELECT id FROM `role` WHERE `title` = '{legacy_title}' LIMIT 1;"
        )
        if legacy_existing:
            execute(
                f"""
                UPDATE `role`
                SET `title` = '{title}', `description` = '{description}', `updated_by` = '{SYSTEM_ADMIN_ID}', `updated_at` = NOW()
                WHERE `id` = '{legacy_existing[0][0]}';
                """
            )
            print(f"[alter-1.65] Renamed role '{legacy_title}' -> '{title}'.")
            continue

        role_id = str(uuid.uuid4())
        execute(
            f"""
            INSERT INTO `role` (`id`, `title`, `description`, `updated_by`, `updated_at`, `created_by`, `created_at`, `is_execom_role`)
            VALUES ('{role_id}', '{title}', '{description}', '{SYSTEM_ADMIN_ID}', NOW(), '{SYSTEM_ADMIN_ID}', NOW(), 0);
            """
        )
        print(f"[alter-1.65] Created role '{title}'.")


def _parse_version_tuple(version_str: str) -> tuple[int, ...]:
    parts = []
    for part in str(version_str).strip().split("."):
        if not part.isdigit():
            return ()
        parts.append(int(part))
    return tuple(parts)


def bump_db_version():
    existing = execute("SELECT value FROM `system_setting` WHERE `key` = 'db.version' LIMIT 1;")
    target = (1, 65)
    if existing and existing[0][0]:
        current_ver = _parse_version_tuple(existing[0][0])
        if current_ver and current_ver >= target:
            print(f"[alter-1.65] db.version is '{existing[0][0]}' (>= 1.65). Skipping downgrade.")
            return
    execute("UPDATE system_setting SET value = '1.65', updated_at = now() WHERE `key` = 'db.version';")


if __name__ == "__main__":
    extend_system_action_log_enum()
    seed_cluster_lead_roles()
    bump_db_version()
    print("[alter-1.65] Database migration completed.")
