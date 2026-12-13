"""Fixed public task-query protocol; reading it never loads TDLib or an account."""

import hashlib
from pathlib import Path

TASK_PROTOCOL_PATH = "telegram/task_v1/protocol.json"
TASK_PROTOCOL_SHA256 = "7870c2417e6c67fd52aa386db7ae3c1c9262f214e75824fe87a87a617d3b3313"


def verified_task_protocol(root: Path) -> None:
    path = root / TASK_PROTOCOL_PATH
    if any(parent.is_symlink() for parent in (path, *path.parents) if parent != root):
        raise ValueError("telegram_task_protocol_invalid")
    if (
        not path.is_file()
        or path.stat().st_size > 16384
        or hashlib.sha256(path.read_bytes()).hexdigest() != TASK_PROTOCOL_SHA256
    ):
        raise ValueError("telegram_task_protocol_invalid")
