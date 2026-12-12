#!/usr/bin/env python3
r"""
vault_runtime.py

Shared zero-impact runtime helpers for the Obsidian Vault Bot stack:
  - Volatile runtime paths under %LOCALAPPDATA%\VaultBot (kept outside OneDrive).
  - Windows IDLE_PRIORITY_CLASS, EcoQoS, IoPriorityVeryLow (NtSetInformationProcess),
    and E-core CPU affinity pinning (0xC00 by default from vault_config.json).
  - Lightweight O(1) PID-file & OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)
    liveness checks that avoid WMI and full-system process_iter/cmdline scans.
"""

import ctypes
import json
import os
import subprocess
import sys
from datetime import datetime
from typing import Callable, Dict, Iterable, Optional

VAULT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(VAULT_DIR, "vault_config.json")

_LOCAL_APP_DATA = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
RUNTIME_DIR = os.path.join(_LOCAL_APP_DATA, "VaultBot")
STAGING_DIR = os.path.join(RUNTIME_DIR, "_Staging")
PIDS_DIR = os.path.join(RUNTIME_DIR, "pids")
STATE_PATH = os.path.join(RUNTIME_DIR, "vault_runtime_state.json")
QUERY_SESSION_STATE_PATH = os.path.join(RUNTIME_DIR, "query_session_state.json")
IPC_LOCK_PATH = os.path.join(RUNTIME_DIR, ".vault_ipc.lock")

os.makedirs(RUNTIME_DIR, exist_ok=True)
os.makedirs(STAGING_DIR, exist_ok=True)
os.makedirs(PIDS_DIR, exist_ok=True)


def log_path(filename: str) -> str:
    return os.path.join(RUNTIME_DIR, filename)


def pid_path(service_name: str) -> str:
    return os.path.join(PIDS_DIR, f"{service_name}.pid")


def write_pid_file(service_name: str, pid: Optional[int] = None) -> None:
    target_pid = os.getpid() if pid is None else int(pid)
    try:
        os.makedirs(PIDS_DIR, exist_ok=True)
        with open(pid_path(service_name), "w", encoding="utf-8") as f:
            f.write(str(target_pid))
    except Exception:
        pass


def read_pid_file(service_name: str) -> Optional[int]:
    path = pid_path(service_name)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        return int(raw) if raw.isdigit() else None
    except Exception:
        return None


def is_pid_alive(pid: Optional[int], expected_exe: Optional[str] = None) -> bool:
    """Checks process liveness + optional image name using PROCESS_QUERY_LIMITED_INFORMATION (0x1000)."""
    if not pid or pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)
    ]
    kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != STILL_ACTIVE:
            return False
        if expected_exe:
            buf = ctypes.create_unicode_buffer(520)
            size = ctypes.c_uint32(520)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return False
            img_name = os.path.basename(buf.value).lower()
            if expected_exe.lower() not in img_name:
                return False
        return True
    finally:
        kernel32.CloseHandle(handle)


def is_process_lasso_active() -> bool:
    """Returns True if ProcessGovernor.exe is running (via Toolhelp32 snapshot, zero process handles)."""
    if sys.platform != "win32":
        return False

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = ctypes.c_int
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return False
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return False
        while True:
            if entry.szExeFile.lower() == "processgovernor.exe":
                return True
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
        return False
    finally:
        kernel32.CloseHandle(snap)


def get_configured_ecore_mask(default_cores: Iterable[int] = (10, 11)) -> int:
    """Computes bitmask for E-core pinning from vault_config.json (default 0xC00 -> cores 10,11)."""
    cores = list(default_cores)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f).get("local_llm", {})
            cfg_cores = cfg.get("cpu_affinity")
            if isinstance(cfg_cores, list) and cfg_cores:
                cores = [int(c) for c in cfg_cores if isinstance(c, int) and c >= 0]
        except Exception:
            pass
    cpu_cnt = os.cpu_count() or 12
    mask = 0
    for c in cores:
        if 0 <= c < cpu_cnt:
            mask |= (1 << c)
    if mask == 0:
        # Safe fallback to highest two logical cores
        high = max(0, cpu_cnt - 2)
        for c in range(high, cpu_cnt):
            mask |= (1 << c)
    return mask


def hidden_subprocess_kwargs(extra_flags: int = 0) -> Dict[str, object]:
    """Returns Windows subprocess kwargs with CREATE_NO_WINDOW + STARTF_USESHOWWINDOW/SW_HIDE."""
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return {
        "creationflags": 0x08000000 | int(extra_flags),
        "startupinfo": si,
    }


def set_thread_cap_env(threads: int = 2) -> None:
    """Caps OpenMP / CTranslate2 / ONNX thread pools before library import."""
    t_str = str(max(1, int(threads)))
    os.environ.setdefault("OMP_NUM_THREADS", t_str)
    os.environ.setdefault("MKL_NUM_THREADS", t_str)
    os.environ.setdefault("OPENBLAS_NUM_THREADS", t_str)
    os.environ.setdefault("CT2_INTER_THREADS", "1")
    os.environ.setdefault("CT2_INTRA_THREADS", t_str)
    os.environ.setdefault("ONNXRUNTIME_INTRA_OP_NUM_THREADS", t_str)


_LOGGED_LASSO_SKIP = False


def apply_zero_impact_isolation(
    pid: Optional[int] = None,
    affinity_mask: Optional[int] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> bool:
    """Enforces IDLE_PRIORITY_CLASS, EcoQoS, IoPriorityVeryLow (0), and E-core affinity on Windows.

    When ProcessGovernor.exe (Process Lasso) is running, skips OS priority/affinity/IoPriority
    overrides so Vault Bot never fights Process Lasso's rules.
    """
    global _LOGGED_LASSO_SKIP
    if sys.platform != "win32":
        return False

    if is_process_lasso_active():
        if not _LOGGED_LASSO_SKIP:
            _LOGGED_LASSO_SKIP = True
            msg = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [STEALTH] Skipped priority/affinity overrides; ProcessGovernor.exe is active (pid={pid or os.getpid()})."
            try:
                with open(log_path("vault_runtime.log"), "a", encoding="utf-8") as lf:
                    lf.write(msg + "\n")
            except Exception:
                pass
            if log_fn:
                try:
                    log_fn(msg)
                except Exception:
                    pass
        return False

    kernel32 = ctypes.windll.kernel32
    ntdll = ctypes.windll.ntdll

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.SetPriorityClass.restype = ctypes.c_int
    kernel32.SetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    kernel32.SetProcessInformation.restype = ctypes.c_int
    kernel32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    kernel32.SetProcessAffinityMask.restype = ctypes.c_int
    ntdll.NtSetInformationProcess.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    ntdll.NtSetInformationProcess.restype = ctypes.c_long

    PROCESS_SET_INFORMATION = 0x0200
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    IDLE_PRIORITY_CLASS = 0x00000040
    ProcessPowerThrottling = 4
    ProcessIoPriority = 33
    IoPriorityVeryLow = 0

    class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
        _fields_ = [
            ("Version", ctypes.c_ulong),
            ("ControlMask", ctypes.c_ulong),
            ("StateMask", ctypes.c_ulong),
        ]

    own_proc = pid is None or int(pid) == os.getpid()
    handle = (
        kernel32.GetCurrentProcess()
        if own_proc
        else kernel32.OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    )
    if not handle:
        return False

    ok = True
    try:
        # 1. IDLE_PRIORITY_CLASS
        if not kernel32.SetPriorityClass(handle, IDLE_PRIORITY_CLASS):
            ok = False

        # 2. Windows EcoQoS (Efficiency Mode)
        throttle = PROCESS_POWER_THROTTLING_STATE(1, 0x1, 0x1)
        kernel32.SetProcessInformation(handle, ProcessPowerThrottling, ctypes.byref(throttle), ctypes.sizeof(throttle))

        # 3. IoPriorityVeryLow (0) via NtSetInformationProcess(ProcessIoPriority = 33)
        io_prio = ctypes.c_int(IoPriorityVeryLow)
        ntdll.NtSetInformationProcess(handle, ProcessIoPriority, ctypes.byref(io_prio), ctypes.sizeof(io_prio))

        # 4. E-core Affinity Mask (default 0xC00)
        mask = get_configured_ecore_mask() if affinity_mask is None else int(affinity_mask)
        if mask > 0:
            kernel32.SetProcessAffinityMask(handle, mask)
    except Exception:
        ok = False
    finally:
        if not own_proc:
            kernel32.CloseHandle(handle)
    return ok
