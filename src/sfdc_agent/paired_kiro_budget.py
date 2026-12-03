"""Optional, durable per-arm Kiro dispatch ceiling for isolated comparisons."""

import fcntl
import os
import stat
from pathlib import Path


PAIRED_KIRO_BUDGET_ENV = "SFDC_PAIRED_KIRO_BUDGET_ROOT"
# The unmodified baseline has one initial generation and up to three repairs.
PAIRED_KIRO_MAX_CALLS = 4
_LEDGER = "model-turns"
_RECORD = b"1\n"


class PairedKiroBudgetError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def paired_kiro_budget_enabled() -> bool:
    return PAIRED_KIRO_BUDGET_ENV in os.environ


def reserve_paired_kiro_turn() -> None:
    """Persist a reservation immediately before launching a Kiro model turn.

    Start the two isolated services with separate fresh directories. Reservations
    are never refunded after an unknown provider response or a restart.
    """
    raw = os.environ.get(PAIRED_KIRO_BUDGET_ENV)
    if raw is None:
        return
    try:
        root = Path(raw)
        root_info = root.stat(follow_symlinks=False)
        if (not root.is_absolute() or root.resolve(strict=True) != root
                or not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.getuid()
                or root_info.st_mode & 0o077):
            raise ValueError
        fd = os.open(root / _LEDGER, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "r+b", buffering=0) as ledger:
            fcntl.flock(ledger.fileno(), fcntl.LOCK_EX)
            info = os.fstat(ledger.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1
                    or info.st_size > PAIRED_KIRO_MAX_CALLS * len(_RECORD)):
                raise ValueError
            recorded = ledger.read(PAIRED_KIRO_MAX_CALLS * len(_RECORD) + 1)
            used = len(recorded) // len(_RECORD)
            if recorded != _RECORD * used:
                raise ValueError
            if used == PAIRED_KIRO_MAX_CALLS:
                raise PairedKiroBudgetError("KIRO_EVAL_BUDGET_EXHAUSTED")
            if ledger.write(_RECORD) != len(_RECORD):
                raise OSError("Could not reserve a complete dispatch slot")
            os.fsync(ledger.fileno())
    except PairedKiroBudgetError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise PairedKiroBudgetError("KIRO_EVAL_BUDGET_INVALID") from None
