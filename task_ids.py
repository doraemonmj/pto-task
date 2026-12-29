"""The queue filename is the public ID. Never resolve an ID by prefix or suffix."""

import re

# Keep the same grammar in schedulers/_task_ids.sh. Do not accept partial IDs.
SHORT = r"[0-9]{4}_[0-9a-f]{8}"
ID = re.compile(r"task_[0-9]{8}_[0-9]{6}_[0-9]+|" + SHORT)
# Older imports used names such as task_01. Scans may see those records, but
# the client accepts only actual IDs when looking up or modifying a task.
RECORD = re.compile(r"task_[A-Za-z0-9_-]+|" + SHORT)


def archive_key(task):
    return task[5:13] if task.startswith("task_") else task[:4]
