"""Identité OS durable et arrêt sûr des processus relus depuis le store."""

from __future__ import annotations

import ctypes
import os
import re
import signal
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence


PROCESS_IDENTITY_FIELDS = ("pid", "boot_id", "process_start_id")


class _DarwinProcBSDInfo(ctypes.Structure):
    """Sous-ensemble exact de proc_bsdinfo utilisé par PROC_PIDTBSDINFO."""

    _fields_ = [
        ("pbi_flags", ctypes.c_uint32), ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32), ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32), ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32), ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32), ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32), ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32), ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32), ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32), ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


def _parse_linux_process_start(stat: str) -> str | None:
    """Extrait starttime même si comm contient espaces ou parenthèses."""

    opening = stat.find("(")
    closing = stat.rfind(")")
    if opening < 1 or closing <= opening:
        return None
    fields = stat[closing + 1:].split()
    # Après comm, l'index 0 est le champ 3 (state) ; starttime est le champ 22.
    if len(fields) <= 19 or not fields[19].isdigit():
        return None
    return fields[19]


@lru_cache(maxsize=1)
def _boot_identity() -> str | None:
    if sys.platform.startswith("linux"):
        try:
            value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            return None
        return f"linux:{value}" if value else None
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["/usr/sbin/sysctl", "-n", "kern.boottime"],
                check=True, capture_output=True, text=True, timeout=2,
                env={"LC_ALL": "C"},
            )
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.search(r"sec\s*=\s*(\d+)\s*,\s*usec\s*=\s*(\d+)", result.stdout)
        return f"darwin:{match.group(1)}:{match.group(2)}" if match else None
    return None


def _process_start_identity(pid: int) -> str | None:
    if sys.platform.startswith("linux"):
        try:
            value = _parse_linux_process_start(Path(f"/proc/{pid}/stat").read_text())
        except OSError:
            return None
        return f"linux:{value}" if value is not None else None
    if sys.platform == "darwin":
        try:
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            libproc.proc_pidinfo.argtypes = [
                ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                ctypes.c_void_p, ctypes.c_int,
            ]
            libproc.proc_pidinfo.restype = ctypes.c_int
            info = _DarwinProcBSDInfo()
            size = ctypes.sizeof(info)
            read = libproc.proc_pidinfo(pid, 3, 0, ctypes.byref(info), size)
        except (AttributeError, OSError):
            return None
        if read != size or info.pbi_pid != pid or info.pbi_start_tvsec == 0:
            return None
        return f"darwin:{info.pbi_start_tvsec}:{info.pbi_start_tvusec}"
    return None


def process_identity(pid: Any) -> dict[str, Any] | None:
    """Lit une identité OS stable ; une lecture partielle n'est jamais acceptée."""

    if type(pid) is not int or pid <= 0:
        return None
    boot_id = _boot_identity()
    process_start_id = _process_start_identity(pid)
    if boot_id is None or process_start_id is None:
        return None
    return {"pid": pid, "boot_id": boot_id, "process_start_id": process_start_id}


def process_started_payload(pid: Any) -> dict[str, Any]:
    """Construit l'événement durable, explicite même si l'identité est indisponible."""

    identity = process_identity(pid)
    if identity is not None:
        return identity
    return {"pid": pid, "boot_id": None, "process_start_id": None}


def _persisted_identity(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    values = {field: payload.get(field) for field in PROCESS_IDENTITY_FIELDS}
    if (
        type(values["pid"]) is not int or values["pid"] <= 0
        or not isinstance(values["boot_id"], str) or not values["boot_id"]
        or not isinstance(values["process_start_id"], str)
        or not values["process_start_id"]
    ):
        return None
    return values


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _persisted_process_status(payload: Mapping[str, Any]) -> str:
    pid = payload.get("pid")
    if type(pid) is not int or pid <= 0:
        return "process_pid_missing"
    expected = _persisted_identity(payload)
    if expected is None:
        return "process_exited" if not _pid_is_alive(pid) else "process_identity_missing"
    current = process_identity(pid)
    if current is None:
        return "process_exited" if not _pid_is_alive(pid) else "process_identity_unavailable"
    return "process_identity_match" if current == expected else "process_identity_mismatch"


def stop_persisted_process_group(
    payload: Mapping[str, Any], *,
    termination_signals: Sequence[int] = (signal.SIGTERM, signal.SIGKILL),
    confirmation_timeout: float = 2.0,
    poll_interval: float = 0.05,
) -> tuple[bool, str]:
    """Signale seulement le process group dont l'identité durable correspond encore."""

    pid = payload.get("pid")
    status = _persisted_process_status(payload)
    if status == "process_exited":
        return True, status
    if status != "process_identity_match":
        return False, status
    for termination_signal in termination_signals:
        # Revalide juste avant chaque signal, notamment avant un éventuel SIGKILL.
        status = _persisted_process_status(payload)
        if status == "process_exited":
            return True, status
        if status != "process_identity_match":
            return False, status
        try:
            os.killpg(pid, termination_signal)
        except ProcessLookupError:
            return True, "process_exited"
        except PermissionError:
            return False, "process_signal_denied"
        deadline = time.monotonic() + confirmation_timeout
        while time.monotonic() < deadline:
            status = _persisted_process_status(payload)
            if status == "process_exited":
                return True, status
            if status == "process_identity_unavailable":
                time.sleep(poll_interval)
                continue
            if status != "process_identity_match":
                return False, status
            time.sleep(poll_interval)
    status = _persisted_process_status(payload)
    return status == "process_exited", (
        status if status != "process_identity_match" else "process_stop_unconfirmed"
    )
