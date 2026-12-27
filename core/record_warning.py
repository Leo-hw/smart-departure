"""Persist the latest KST day claimed for a record failure warning."""

import fcntl
import os
from datetime import date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo


def claim_record_warning_day(now: datetime, path: Path) -> bool:
    """Reserve today before sending. Let storage and validation errors propagate."""
    today = now.astimezone(ZoneInfo("Asia/Seoul")).date()
    # Lock the stable parent inode because replace changes the file inode.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            raw = path.read_text(encoding="ascii")
        except FileNotFoundError:
            if path.is_symlink():
                raise
        else:
            previous = date.fromisoformat(raw)
            if raw != previous.isoformat() or previous > today:
                raise ValueError("Invalid warning date")
            if previous == today:
                return False

        tmp = NamedTemporaryFile(dir=path.parent, delete=False)
        temporary = Path(tmp.name)
        try:
            with tmp:
                tmp.write(today.isoformat().encode("ascii"))
                tmp.flush()
                os.fsync(tmp.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return True
    finally:
        os.close(directory)
