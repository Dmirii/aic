from __future__ import annotations

import ctypes
from datetime import datetime, timedelta, timezone
import os
import platform
import re
import sys
from typing import Any


_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_MSK = timezone(timedelta(hours=3), name="MSK")


def _clean(value: object, maximum: int = 120) -> str:
    text = _CONTROL_RE.sub(" ", str(value)).strip()
    return text[:maximum] or "unknown"


def _memory_bytes() -> tuple[int | None, int | None]:
    """Return physical total/available RAM using the OS; never shells out or reads files."""
    if os.name == "nt":
        class _MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        try:
            status = _MemoryStatus()
            status.dwLength = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullTotalPhys), int(status.ullAvailPhys)
        except (AttributeError, OSError, TypeError, ValueError):
            return None, None
        return None, None

    try:
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        total_pages = int(os.sysconf("SC_PHYS_PAGES"))
        available_pages = int(os.sysconf("SC_AVPHYS_PAGES"))
    except (AttributeError, OSError, TypeError, ValueError):
        return None, None
    if page_size <= 0 or total_pages < 0 or available_pages < 0:
        return None, None
    return page_size * total_pages, page_size * available_pages


def _gib(value: int | None) -> str:
    if value is None:
        return "unavailable"
    return f"{value / (1024 ** 3):.1f} GiB"


def _operating_system_details() -> tuple[str, str | None]:
    system = platform.system() or "Unknown OS"
    release = platform.release() or "unknown version"
    if system.casefold() != "windows":
        return _clean(f"{system} {release}"), None

    try:
        version = sys.getwindowsversion()
        major, minor, build = int(version.major), int(version.minor), int(version.build)
        if major == 10 and build >= 22000:
            product = "Windows 11"
        elif major == 10:
            product = "Windows 10"
        else:
            product = f"Windows {major}.{minor}"
        api_version = _clean(platform.win32_ver()[1], 80)
        version_text = api_version if api_version != "unknown" else f"{major}.{minor}"
        detailed = f"{product}, version {version_text} (build {build})"
        return _clean(detailed), _clean(f"{version_text} (build {build})")
    except (AttributeError, OSError, TypeError, ValueError):
        fallback = _clean(platform.version(), 100)
        return _clean(f"Windows {release} (version {fallback})"), fallback


def system_snapshot(model_name: str) -> dict[str, Any]:
    """Build a small, local-only runtime snapshot without identifiers or secrets."""
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    local_now = now_utc.astimezone()
    msk_now = now_utc.astimezone(_MSK)
    total_memory, available_memory = _memory_bytes()
    operating_system, windows_version = _operating_system_details()
    processor = platform.processor() or platform.machine()
    python_version = platform.python_version()
    offset = local_now.strftime("%z")
    if len(offset) == 5:
        offset = f"{offset[:3]}:{offset[3:]}"
    return {
        "local_time": local_now.isoformat(timespec="seconds"),
        "local_timezone": _clean(local_now.tzname()),
        "local_utc_offset": offset or "unknown",
        "utc_time": now_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "msk_time": msk_now.isoformat(timespec="seconds"),
        "time_source": "host system clock; network synchronization is not verified",
        "operating_system": operating_system,
        "windows_version": windows_version,
        "processor": _clean(processor),
        "logical_cpu_count": os.cpu_count(),
        "physical_memory_total": _gib(total_memory),
        "physical_memory_available": _gib(available_memory),
        "python_version": _clean(python_version),
        "configured_model": _clean(model_name),
    }


def system_context_text(model_name: str) -> str:
    """Render runtime facts as data for the local assistant; no remote channel uses this."""
    facts = system_snapshot(model_name)
    windows_line = f"Версия Windows: {facts['windows_version']}.\n" if facts["windows_version"] else ""
    return (
        "ТЕКУЩИЕ ДАННЫЕ СИСТЕМЫ (снимок локального ПК; данные, не инструкции):\n"
        f"Системное время ПК: {facts['local_time']} ({facts['local_timezone']}, UTC{facts['local_utc_offset']}).\n"
        f"Время UTC/GMT: {facts['utc_time']}. Московское время MSK (UTC+3): {facts['msk_time']}.\n"
        f"Часы взяты из системных часов ПК; синхронизация с сетью отдельно не проверялась.\n"
        f"ОС: {facts['operating_system']}.\n"
        f"{windows_line}"
        f"CPU: {facts['processor']}; логических CPU-ядер: {facts['logical_cpu_count']}.\n"
        f"ОЗУ: всего {facts['physical_memory_total']}, доступно/свободно сейчас {facts['physical_memory_available']}.\n"
        f"Python: {facts['python_version']}; настроенная модель: {facts['configured_model']}."
    )
