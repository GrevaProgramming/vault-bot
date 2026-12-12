#!/usr/bin/env python3
"""
local_llm_engine.py

Low-Priority Local LLM Client & Resource-Isolated Server Manager for Obsidian Second-Brain.
Uses a local llama-server model configured by the installer.

Resource Isolation Guarantees:
  1. Process Priority: Keeps background model work at low priority when the system's
     process manager allows it.
  2. CPU Core Pinning: Uses the local process manager's low-impact settings where available.
  3. Automatic Fallback: Checks the configured local endpoints, then starts llama-server on port 8089.
  4. Zero-Token Bypass: Micro-notes (< 30 words) and ambient noise bypass the LLM completely.
"""

import os
import re
import sys
import json
import time
import uuid
import difflib
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Dict, List, Any, Optional, Tuple

import requests
_LOCAL_HTTP = requests.Session()
_LOCAL_HTTP.trust_env = False

try:
    import psutil
except ImportError:
    psutil = None

from vault_runtime import (
    RUNTIME_DIR,
    STATE_PATH,
    QUERY_SESSION_STATE_PATH,
    IPC_LOCK_PATH as _IPC_LOCK_PATH,
    apply_zero_impact_isolation,
    hidden_subprocess_kwargs,
    is_process_lasso_active,
    pid_path,
    read_pid_file,
    write_pid_file,
    is_pid_alive,
)

VAULT_DIR = os.path.dirname(os.path.abspath(__file__))
WIKI_DIR = os.path.join(VAULT_DIR, "01_Wiki")
INBOX_DIR = os.path.join(VAULT_DIR, "_Inbox")
CONFIG_PATH = os.path.join(VAULT_DIR, "vault_config.json")
PENDING_INTENT_PATH = os.path.join(VAULT_DIR, "pending_intent.json")
_LLM_LEASES_PATH = os.path.join(RUNTIME_DIR, "llm_leases.json")

# Thread-safe write lock for vault_runtime_state.json and pending_intent.json
VAULT_WRITE_LOCK = threading.Lock()

try:
    import msvcrt
    _HAS_MSVCRT = True
except ImportError:
    _HAS_MSVCRT = False


@contextmanager
def cross_process_vault_lock(timeout: float = 10.0, poll_interval: float = 0.1):
    """Windows-native cross-process file lock using msvcrt.locking on .vault_ipc.lock."""
    if not _HAS_MSVCRT:
        yield
        return
    start = time.time()
    os.makedirs(os.path.dirname(_IPC_LOCK_PATH), exist_ok=True)
    f = open(_IPC_LOCK_PATH, "a+")
    try:
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.time() - start > timeout:
                    raise TimeoutError("Could not acquire cross-process vault lock")
                time.sleep(poll_interval)
        yield
    finally:
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        f.close()


ALLOWED_L1 = ["Hardware", "Systems", "Computer_Vision", "Reference", "Life"]
LIFE_L2 = ["Tasks", "Shopping", "Health", "Personal"]
INTENT_CONFIDENCE_THRESHOLD = 0.6
PENDING_INTENT_TTL_SECONDS = 15 * 60

NOTE_MODE_MAP = {
    "Engineering Study": "Engineering Study / Technical Fact",
    "Engineering Study / Technical Fact": "Engineering Study / Technical Fact",
    "Architecture": "System / Architecture Requirement",
    "System / Architecture Requirement": "System / Architecture Requirement",
    "Bench Log": "Bench Log / Observation",
    "Bench Log / Observation": "Bench Log / Observation",
    "Personal": "Personal",
    "Task": "Task",
}

DELETE_LAST_PATTERNS = [
    r"\b(?:please\s+)?(?:delete|ignore|remove|cancel|discard|drop|trash)\s+(?:that|the|this|a|an)?\s*(?:last|previous)?\s*(?:voice\s*memo|memo|note|recording|message|thought|text|one|it)\b",
    r"\b(?:that|the)\s+last\s+(?:voice\s*memo|memo|note|recording|message|thought|text|one).{0,120}\b(?:nonsense|mistake|accident|not meant|wasn'?t meant|should\s+be\s+deleted|delete)\b",
    r"\byou\s+can\s+delete\s+(?:that|the|this)?\s*(?:one|memo|recording|note|message|it)?\b",
    r"\bplease\s+(?:delete|remove)\s+it\b",
    r"\b(?:that|the)\s+last\s+(?:note|message|memo)\s+was\s+(?:some\s+sort\s+of\s+)?(?:arbitrary\s+)?nonsense\b",
    r"\b(?:that\s+was\s+(?:an\s+accident|nonsense|a\s+mistake)|oops\s+ignore\s+that|never\s+mind\s+that|ignore\s+that\s+last\s+one)\b",
]

IGNORE_THIS_PATTERNS = [
    r"\b(?:don'?t|do\s+not|never)\s+(?:file|save|ingest|keep)\s+(?:this|that)\b",
    r"\bignore\s+this\s+(?:one|message|note|memo)?\b",
    r"\b(?:not\s+a\s+note|skip\s+(?:this|filing)|don'?t\s+save\s+this)\b",
    r"\b(?:oops\s+ignore\s+that|never\s+mind\s+that|ignore\s+that\s+last\s+one)\b",
]

def is_delete_last_intent(text: str) -> bool:
    """Fast check whether a message is an instruction to delete/cancel the last note or memo."""
    lower = text.lower().strip()
    if any(re.search(p, lower) for p in DELETE_LAST_PATTERNS):
        return True
    exact = [
        r"^(?:delete|delete\s+last|remove|remove\s+last|cancel|cancel\s+that|ignore|discard|undo|trash|drop)$|^(?:delete|remove|cancel)\s+(?:message|note|memo)$",
        r"^(?:delete|remove|cancel|ignore|discard|drop|trash)\s+(?:it|that|this|last|previous)$",
        r"^(?:delete|remove|cancel|trash)\s+(?:that|the|this|a|an)?\s*(?:last|previous)?\s*(?:message|note|memo|voice\s*memo|recording|thought)$",
    ]
    return any(re.search(p, lower) for p in exact)


def execute_delete_last_note(vault_dir: Optional[str] = None) -> Optional[str]:
    """Moves the most recently modified note in 01_Wiki/ to _Archive/Trash/ and returns its title."""
    vdir = vault_dir or VAULT_DIR
    trash_dir = os.path.join(vdir, "_Archive", "Trash")
    os.makedirs(trash_dir, exist_ok=True)
    now = datetime.now().timestamp()
    recent_notes = []
    wiki_dir = os.path.join(vdir, "01_Wiki")
    if os.path.exists(wiki_dir):
        for root, _, files in os.walk(wiki_dir):
            for f in files:
                if f.endswith(".md"):
                    fp = os.path.join(root, f)
                    mt = os.path.getmtime(fp)
                    if (now - mt) < 3600:  # Within 1 hour
                        recent_notes.append((fp, f, mt))
    recent_notes.sort(key=lambda x: x[2], reverse=True)
    if recent_notes:
        target_fp, target_f, _ = recent_notes[0]
        dest_trash = os.path.join(trash_dir, target_f)
        try:
            os.replace(target_fp, dest_trash)
            title = os.path.splitext(target_f)[0]
            return title
        except Exception as e:
            sys.stderr.write(f"[DELETE LAST] Could not trash note: {e}\n")
    return None



def load_llm_config() -> Dict[str, Any]:
    app_data = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    default_cfg = {
        "enabled": True,
        "model_name": "Qwen3.6-35B-A3B-Q4_K_M",
        "model_path": os.path.join(app_data, "VaultBot", "models", "Qwen3.6-35B-A3B-Q4_K_M.gguf"),
        "server_exe": os.path.join(app_data, "VaultBot", "llama", "llama-server.exe"),
        "primary_endpoint": "http://127.0.0.1:8089",
        "fallback_endpoint": "http://127.0.0.1:8089",
        "priority_class": "IDLE",
        "cpu_affinity": [10, 11],
        "threads": max(4, (os.cpu_count() or 8) - 2),
        "context_size": 8192,
        "timeout_seconds": 300,
        "startup_timeout_seconds": 240
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {**default_cfg, **data.get("local_llm", {})}
        except Exception:
            pass
    return default_cfg


_LAST_RUNTIME_STATE: Optional[Tuple[str, str, str]] = None


def update_runtime_state(status: str, detail: str = "", active_model: Optional[str] = None) -> None:
    """Writes live activity state to %LOCALAPPDATA%\\VaultBot\\vault_runtime_state.json when changed."""
    global _LAST_RUNTIME_STATE
    if not active_model:
        active_model = load_llm_config().get("model_name", "Qwen3.6-35B-A3B-Q4_K_M")
    sig = (status, detail, active_model)
    if _LAST_RUNTIME_STATE == sig and os.path.exists(STATE_PATH):
        return
    state = {
        "status": status,  # "listening", "working", "offline", "error"
        "detail": detail,
        "model": active_model,
        "updated_at": datetime.now().isoformat(),
        "timestamp": time.time()
    }
    try:
        with cross_process_vault_lock(timeout=10.0):
            if os.path.exists(STATE_PATH):
                try:
                    with open(STATE_PATH, "r", encoding="utf-8") as rf:
                        prev = json.load(rf)
                    if (prev.get("status"), prev.get("detail"), prev.get("model")) == sig:
                        _LAST_RUNTIME_STATE = sig
                        return
                except Exception:
                    pass
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2)
            _LAST_RUNTIME_STATE = sig
    except Exception:
        pass


def lower_current_process_priority() -> None:
    """Enforces IDLE_PRIORITY_CLASS, EcoQoS, IoPriorityVeryLow, and E-core affinity."""
    apply_zero_impact_isolation()


_ISOLATED_LLAMA_PIDS = set()
_LAST_ISOLATION_SCAN = 0.0

def _get_vault_llm_port() -> str:
    endpoint = str(load_llm_config().get("primary_endpoint", "http://127.0.0.1:8089"))
    m = re.search(r":(\d+)", endpoint)
    return m.group(1) if m else "8089"


def enforce_tiny_server_isolation() -> None:
    """Isolates ONLY Vault Bot's configured llama-server port (never non-Vault servers like 8091)."""
    global _LAST_ISOLATION_SCAN
    now = time.time()
    port = _get_vault_llm_port()
    pid_key = f"llama_{port}"
    cached_pid = read_pid_file(pid_key)
    if cached_pid and is_pid_alive(cached_pid, expected_exe="llama-server"):
        if cached_pid in _ISOLATED_LLAMA_PIDS and (now - _LAST_ISOLATION_SCAN) < 120.0:
            return
        apply_zero_impact_isolation(pid=cached_pid)
        _ISOLATED_LLAMA_PIDS.add(cached_pid)
        _LAST_ISOLATION_SCAN = now
        return

    if psutil is None:
        return
    if _ISOLATED_LLAMA_PIDS and all(is_pid_alive(pid, expected_exe="llama-server") for pid in list(_ISOLATED_LLAMA_PIDS)):
        if (now - _LAST_ISOLATION_SCAN) < 120.0:
            return
    _LAST_ISOLATION_SCAN = now
    _ISOLATED_LLAMA_PIDS.clear()
    port_flags = (f"--port {port}", f"--port={port}")
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            name = (proc.info.get('name') or '').lower()
            if 'llama-server' not in name:
                continue
            cmd = " ".join(proc.cmdline() or [])
            if any(flag in cmd for flag in port_flags):
                pid = proc.info['pid']
                apply_zero_impact_isolation(pid=pid)
                write_pid_file(pid_key, pid)
                _ISOLATED_LLAMA_PIDS.add(pid)
        except Exception:
            pass


def is_llm_healthy(timeout: float = 0.8) -> bool:
    """Fast health probe for the tiny local LLM endpoint."""
    cfg = load_llm_config()
    primary = cfg.get("primary_endpoint", "http://127.0.0.1:8083")
    return check_endpoint_health(primary, timeout=timeout)


def check_endpoint_health(base_url: str, timeout: float = 1.5) -> bool:
    try:
        res = _LOCAL_HTTP.get(f"{base_url}/health", timeout=timeout)
        return res.status_code == 200
    except Exception:
        return False


def is_llm_configured_on_demand() -> bool:
    """Returns True when Vault Bot's on-demand llama-server binary and model exist (or endpoint is live)."""
    cfg = load_llm_config()
    if not cfg.get("enabled", True):
        return False
    exe = cfg.get("server_exe", os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "VaultBot", "llama", "llama-server.exe"))
    model = cfg.get("model_path", os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "VaultBot", "models", "Qwen3.6-35B-A3B-Q4_K_M.gguf"))
    if os.path.exists(exe) and os.path.exists(model):
        return True
    return is_llm_healthy(timeout=0.5)


def _remove_pid_file_quiet(service_name: str) -> None:
    try:
        p = pid_path(service_name)
        if os.path.exists(p):
            os.remove(p)
    except Exception:
        pass


def stop_tiny_llm_server(reason: str = "task finished") -> bool:
    """Safely stops ONLY Vault Bot's configured llama-server port (never non-Vault servers like 8091)."""
    port = _get_vault_llm_port()
    pid_key = f"llama_{port}"
    port_flags = (f"--port {port}", f"--port={port}")
    stopped = False

    target_pids: List[int] = []
    cached_pid = read_pid_file(pid_key)
    if cached_pid and is_pid_alive(cached_pid, expected_exe="llama-server"):
        target_pids.append(cached_pid)
    elif psutil is not None:
        # Fallback lookup if PID file was missing, strictly matched by Vault Bot port flag
        for proc in psutil.process_iter(['pid', 'name']):
            try:
                name = (proc.info.get('name') or '').lower()
                if 'llama-server' not in name:
                    continue
                cmd = " ".join(proc.cmdline() or [])
                if any(flag in cmd for flag in port_flags):
                    target_pids.append(proc.info['pid'])
            except Exception:
                pass

    for pid in target_pids:
        try:
            if psutil is not None:
                proc = psutil.Process(pid)
                cmd = " ".join(proc.cmdline() or [])
                if not any(flag in cmd for flag in port_flags):
                    continue
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    proc.kill()
                stopped = True
            else:
                res = subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    capture_output=True,
                    timeout=5,
                    **hidden_subprocess_kwargs(),
                )
                if res.returncode == 0:
                    stopped = True
        except Exception:
            pass

    _ISOLATED_LLAMA_PIDS.clear()
    _remove_pid_file_quiet(pid_key)
    if stopped:
        update_runtime_state("listening", f"Standing by (AI on-demand: {reason})")
    return stopped


def _has_pending_inbox_items() -> bool:
    """Returns True if _Inbox/ currently has files waiting to be ingested."""
    try:
        if not os.path.isdir(INBOX_DIR):
            return False
        return any(not f.startswith(".") for f in os.listdir(INBOX_DIR))
    except Exception:
        return False


def _load_active_leases_unlocked() -> Dict[str, Dict[str, Any]]:
    now = time.time()
    raw: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(_LLM_LEASES_PATH):
        try:
            with open(_LLM_LEASES_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                raw = data
        except Exception:
            raw = {}

    cleaned: Dict[str, Dict[str, Any]] = {}
    for lid, meta in raw.items():
        if not isinstance(meta, dict):
            continue
        ts = float(meta.get("ts", 0.0))
        pid = int(meta.get("pid", 0) or 0)
        if (now - ts) > 300.0:
            continue
        if pid and not is_pid_alive(pid):
            continue
        cleaned[lid] = meta
    return cleaned


def _save_active_leases_unlocked(leases: Dict[str, Dict[str, Any]]) -> None:
    try:
        os.makedirs(os.path.dirname(_LLM_LEASES_PATH), exist_ok=True)
        with open(_LLM_LEASES_PATH, "w", encoding="utf-8") as f:
            json.dump(leases, f)
    except Exception:
        pass


def acquire_llm_lease(owner: str) -> str:
    """Registers an active cross-process LLM usage lease so idle shutdown waits until all tasks finish."""
    lease_id = f"{owner}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    try:
        with cross_process_vault_lock(timeout=10.0):
            leases = _load_active_leases_unlocked()
            leases[lease_id] = {"pid": os.getpid(), "ts": time.time(), "owner": owner}
            _save_active_leases_unlocked(leases)
    except Exception:
        pass
    return lease_id


def release_llm_lease(lease_id: str, check_inbox: bool = True) -> None:
    """Releases an active lease and stops port 8089 immediately once no leases or inbox items remain."""
    should_stop = False
    try:
        with cross_process_vault_lock(timeout=10.0):
            leases = _load_active_leases_unlocked()
            leases.pop(lease_id, None)
            _save_active_leases_unlocked(leases)
            if not leases and (not check_inbox or not _has_pending_inbox_items()):
                should_stop = True
    except Exception:
        pass

    if should_stop:
        stop_tiny_llm_server("task finished")


@contextmanager
def llm_task_session(owner: str, check_inbox: bool = True):
    """Acquires an on-demand LLM lease for a task block and shuts down port 8089 on exit when idle."""
    lease_id = acquire_llm_lease(owner)
    try:
        yield lease_id
    finally:
        release_llm_lease(lease_id, check_inbox=check_inbox)


def ensure_tiny_llm_server() -> Optional[str]:
    """Returns a healthy endpoint URL for the tiny local model, starting the isolated fallback if needed."""
    cfg = load_llm_config()
    if not cfg.get("enabled", True):
        return None

    primary = cfg.get("primary_endpoint", "http://127.0.0.1:8083")
    fallback = cfg.get("fallback_endpoint", "http://127.0.0.1:8089")

    # 1. Check if primary (8083) is alive
    if check_endpoint_health(primary):
        enforce_tiny_server_isolation()
        return primary

    # 2. Check if fallback (8089) is already alive
    if check_endpoint_health(fallback):
        enforce_tiny_server_isolation()
        return fallback

    # 3. Launch isolated, idle-priority CPU server on fallback port 8089
    exe = cfg.get("server_exe", os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "VaultBot", "llama", "llama-server.exe"))
    model = cfg.get("model_path", os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "VaultBot", "models", "Qwen3.6-35B-A3B-Q4_K_M.gguf"))
    if not os.path.exists(exe) or not os.path.exists(model):
        return None

    port = fallback.split(":")[-1].strip("/")
    threads = str(cfg.get("threads", 2))
    ctx = str(cfg.get("context_size", 2048))

    try:
        extra = 0 if is_process_lasso_active() else (subprocess.IDLE_PRIORITY_CLASS if sys.platform == "win32" else 0)
        proc = subprocess.Popen(
            [
                exe,
                "-m", model,
                "--host", "127.0.0.1",
                "--port", port,
                "--no-webui",
                "-c", ctx,
                "-b", "256",
                "-ub", "128",
                "-t", threads,
                "-tb", threads,
                "-ngl", str(cfg.get("gpu_layers", 0))
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **hidden_subprocess_kwargs(extra_flags=extra),
        )

        apply_zero_impact_isolation(pid=proc.pid)
        write_pid_file("llama_8089", proc.pid)

        startup_checks = max(60, int(cfg.get("startup_timeout_seconds", 240)) * 2)
        for _ in range(startup_checks):
            if proc.poll() is not None:
                break
            if check_endpoint_health(fallback, timeout=1.0):
                return fallback
            time.sleep(0.5)
    except Exception as e:
        print(f"[LOCAL LLM] Could not spawn fallback tiny server: {e}")

    return None


def normalize_note_mode(raw: Optional[str]) -> str:
    if not raw:
        return "Engineering Study / Technical Fact"
    return NOTE_MODE_MAP.get(raw.strip(), raw.strip())


def is_life_note(l1: str, note_mode: str) -> bool:
    return (l1 or "") == "Life" or normalize_note_mode(note_mode) in {"Personal", "Task"}


def list_wiki_folders() -> List[Tuple[str, str]]:
    """Returns existing (L1, L2) pairs plus the Life defaults."""
    pairs: List[Tuple[str, str]] = []
    seen = set()
    if os.path.isdir(WIKI_DIR):
        for l1 in sorted(os.listdir(WIKI_DIR)):
            l1_path = os.path.join(WIKI_DIR, l1)
            if not os.path.isdir(l1_path) or l1.startswith("."):
                continue
            for l2 in sorted(os.listdir(l1_path)):
                l2_path = os.path.join(l1_path, l2)
                if os.path.isdir(l2_path) and not l2.startswith("."):
                    key = (l1, l2)
                    if key not in seen:
                        seen.add(key)
                        pairs.append(key)
    for l2 in LIFE_L2:
        key = ("Life", l2)
        if key not in seen:
            seen.add(key)
            pairs.append(key)
    return pairs


def sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", (name or "").strip()).strip("_")
    if not cleaned:
        return ""
    return "_".join(part[:1].upper() + part[1:] if part else "" for part in cleaned.split("_"))


def load_pending_intent() -> Optional[Dict[str, Any]]:
    if not os.path.exists(PENDING_INTENT_PATH):
        return None
    try:
        with open(PENDING_INTENT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = float(data.get("timestamp") or 0)
        if time.time() - ts > PENDING_INTENT_TTL_SECONDS:
            clear_pending_intent()
            return None
        return data
    except Exception:
        return None


def save_pending_intent(payload: Dict[str, Any]) -> None:
    payload = dict(payload)
    payload["timestamp"] = time.time()
    try:
        with cross_process_vault_lock(timeout=10.0):
            with open(PENDING_INTENT_PATH, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
    except Exception:
        pass


def clear_pending_intent() -> None:
    try:
        if os.path.exists(PENDING_INTENT_PATH):
            os.remove(PENDING_INTENT_PATH)
    except Exception:
        pass


def locate_target_note(target_title: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Locates a target note via vault_index.json, direct walk of 01_Wiki, or query_session_state.json.
    Returns (full_path, resolved_title).
    """
    clean_target = ""
    if target_title:
        t_str = str(target_title).strip()
        if t_str.startswith('[[') and t_str.endswith(']]'):
            t_str = t_str[2:-2].strip()
        clean_target = t_str.strip("'").strip('"').strip()

    vault_dir = os.path.dirname(os.path.abspath(__file__))
    wiki_dir = os.path.join(vault_dir, "01_Wiki")
    index_path = os.path.join(vault_dir, "vault_index.json")

    # 1. Try vault_index.json if target_title given
    if clean_target and os.path.exists(index_path):
        try:
            with open(index_path, "r", encoding="utf-8") as f:
                index_data = json.load(f)
            if isinstance(index_data, dict):
                if clean_target in index_data:
                    info = index_data[clean_target]
                    fp = info.get("full_path")
                    if fp and os.path.exists(fp):
                        return (fp, info.get("title", clean_target))
                target_lower = clean_target.lower()
                for k, info in index_data.items():
                    if k.lower() == target_lower:
                        fp = info.get("full_path")
                        if fp and os.path.exists(fp):
                            return (fp, info.get("title", k))
                for k, info in index_data.items():
                    if target_lower in k.lower() or k.lower() in target_lower:
                        fp = info.get("full_path")
                        if fp and os.path.exists(fp):
                            return (fp, info.get("title", k))
        except Exception:
            pass

    # 2. Try direct scan in 01_Wiki and root if target_title given
    if clean_target:
        target_lower = clean_target.lower()
        direct_root = os.path.join(vault_dir, f"{clean_target}.md")
        if os.path.exists(direct_root):
            return (direct_root, clean_target)
        if os.path.exists(wiki_dir):
            for root, _, files in os.walk(wiki_dir):
                for f in files:
                    if f.endswith(".md"):
                        stem = os.path.splitext(f)[0]
                        if stem.lower() == target_lower:
                            return (os.path.join(root, f), stem)
            for root, _, files in os.walk(wiki_dir):
                for f in files:
                    if f.endswith(".md"):
                        stem = os.path.splitext(f)[0]
                        if target_lower in stem.lower() or stem.lower() in target_lower:
                            return (os.path.join(root, f), stem)

    # 3. Fallback to active session note if target_title not provided or not found
    session_path = QUERY_SESSION_STATE_PATH
    if os.path.exists(session_path):
        try:
            with open(session_path, "r", encoding="utf-8") as sf:
                sdata = json.load(sf)
                shown = sdata.get("shown_titles") or []
                if shown:
                    active_title = shown[0]
                    if active_title and active_title.lower() != clean_target.lower():
                        res_path, res_title = locate_target_note(active_title)
                        if res_path:
                            return (res_path, res_title)
        except Exception:
            pass

    return (None, clean_target or "Unknown Note")


def _fuzzy_task_match(query_task: str, line_task: str) -> bool:
    """Fuzzy case-insensitive matching between query description and line task."""
    q = query_task.strip().lower()
    t = line_task.strip().lower()
    if not q or not t:
        return False
    if q == t:
        return True
    if q in t or t in q:
        return True
    q_words = set(re.findall(r"\w+", q))
    t_words = set(re.findall(r"\w+", t))
    if q_words and q_words.issubset(t_words):
        return True
    if q_words and len(q_words & t_words) / len(q_words) >= 0.6:
        return True
    ratio = difflib.SequenceMatcher(None, q, t).ratio()
    return ratio >= 0.7


def toggle_task(task_desc: str, target_title: Optional[str] = None) -> str:
    """Toggles the first matching unchecked task '- [ ] <item>' to '- [x] <item>'.

    Returns:
        "Checked off '<item>' in [[<Note Title>]]." on success, or
        "Could not find an open checkbox for '<item>' in [[<Note Title>]]." if no match.
    """
    clean_desc = (task_desc or "").strip()
    full_path, resolved_title = locate_target_note(target_title)
    if not full_path or not os.path.exists(full_path):
        return f"Could not find an open checkbox for '{clean_desc}' in [[{resolved_title or 'Note'}]]."

    with cross_process_vault_lock(timeout=10.0):
        with open(full_path, "r", encoding="utf-8") as f:
            note_content = f.read()

        lines = note_content.splitlines(keepends=True)
        matched_index = -1
        matched_item = ""
        new_lines = []
        task_re = re.compile(r"^(\s*[-*]\s*\[\s*\]\s*)(.+)$")
        eol_chars = chr(13) + chr(10)

        for idx, line in enumerate(lines):
            m = task_re.match(line)
            if m and matched_index == -1:
                item_text = m.group(2).strip()
                if _fuzzy_task_match(clean_desc, item_text):
                    matched_index = idx
                    matched_item = item_text
                    prefix = m.group(1)
                    new_prefix = re.sub(r"\[\s*\]", "[x]", prefix, count=1)
                    raw_ending = line[len(line.rstrip(eol_chars)):]
                    new_lines.append(f"{new_prefix}{m.group(2).rstrip(eol_chars)}{raw_ending}")
                    continue
            new_lines.append(line)

        if matched_index != -1:
            with open(full_path, "w", encoding="utf-8") as f:
                f.writelines(new_lines)
            return f"Checked off '{matched_item}' in [[{resolved_title}]]."
        else:
            return f"Could not find an open checkbox for '{clean_desc}' in [[{resolved_title}]]."


def append_to_note(text: str, target_title: Optional[str] = None) -> str:
    """Appends a timestamped log bullet to the target note under '## Log' or '## Notes'.
    If header not found, appends '\n\n## Log\n- YYYY-MM-DD HH:MM: [Text]\n' to the end.

    Returns:
        "Appended log entry to [[<Note Title>]]."
    """
    clean_text = (text or "").strip()
    full_path, resolved_title = locate_target_note(target_title)
    if not full_path or not os.path.exists(full_path):
        return f"Could not locate note '{target_title or 'active note'}' in vault."

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    bullet = f"- {now_str}: {clean_text}"

    with cross_process_vault_lock(timeout=10.0):
        with open(full_path, "r", encoding="utf-8") as f:
            note_content = f.read()

        header_re = re.compile(r"^(##\s*(?:Log|Notes))\b.*$", re.MULTILINE | re.IGNORECASE)
        m = header_re.search(note_content)

        nl = (chr(13) + chr(10)) if (chr(13) + chr(10)) in note_content else chr(10)
        if m:
            header_end = m.end()
            if note_content[header_end:].startswith(chr(13) + chr(10)):
                insert_pos = header_end + 2
            elif note_content[header_end:].startswith(chr(10)):
                insert_pos = header_end + 1
            else:
                insert_pos = header_end
                bullet = nl + bullet

            new_content = note_content[:insert_pos] + bullet + nl + note_content[insert_pos:]
        else:
            new_content = note_content.rstrip() + nl + nl + "## Log" + nl + bullet + nl

        with open(full_path, "w", encoding="utf-8") as f:
            f.write(new_content)

    return f"Appended log entry to [[{resolved_title}]]."


def parse_toggle_task_phrase(utterance: str) -> Optional[Dict[str, str]]:
    raw = (utterance or "").strip()
    if not raw:
        return None

    # 1. "check off X in [Note]"
    m = re.match(
        r"^(?:please\s+)?check\s+off\s+(.+?)\s+in\s+(?:\[\[)?([^\]]+?)(?:\]\])?\.?$",
        raw,
        flags=re.IGNORECASE,
    )
    if m:
        return {"action": "toggle_task", "task": m.group(1).strip(), "target": m.group(2).strip()}

    # 2. "mark X as done/completed/finished in [Note]"
    m = re.match(
        r"^(?:please\s+)?mark\s+(.+?)\s+as\s+(?:done|completed|finished)\s+in\s+(?:\[\[)?([^\]]+?)(?:\]\])?\.?$",
        raw,
        flags=re.IGNORECASE,
    )
    if m:
        return {"action": "toggle_task", "task": m.group(1).strip(), "target": m.group(2).strip()}

    # 3. "completed X in [Note]"
    m = re.match(
        r"^(?:i\s+|have\s+)?completed\s+(.+?)\s+in\s+(?:\[\[)?([^\]]+?)(?:\]\])?\.?$",
        raw,
        flags=re.IGNORECASE,
    )
    if m:
        return {"action": "toggle_task", "task": m.group(1).strip(), "target": m.group(2).strip()}

    # 4. "check off X" (target active session note)
    m = re.match(r"^(?:please\s+)?check\s+off\s+(.+?)\.?$", raw, flags=re.IGNORECASE)
    if m:
        return {"action": "toggle_task", "task": m.group(1).strip(), "target": ""}

    # 5. "mark X as done" (if not note status update)
    m = re.match(
        r"^(?:please\s+)?mark\s+(.+?)\s+as\s+(?:done|completed|finished)\.?$",
        raw,
        flags=re.IGNORECASE,
    )
    if m:
        cand = m.group(1).strip()
        if not re.search(r"(?:note|evergreen|seedling|archived)", cand, flags=re.IGNORECASE):
            return {"action": "toggle_task", "task": cand, "target": ""}

    # 6. "completed X" (e.g. "completed test the gate driver")
    m = re.match(r"^(?:i\s+|have\s+)?completed\s+(.+?)\.?$", raw, flags=re.IGNORECASE)
    if m:
        cand = m.group(1).strip()
        if not re.search(r"(?:note)", cand, flags=re.IGNORECASE):
            return {"action": "toggle_task", "task": cand, "target": ""}

    return None


def parse_append_to_note_phrase(utterance: str) -> Optional[Dict[str, str]]:
    raw = (utterance or "").strip()
    if not raw:
        return None

    # 1. "append to [Note]: [Text]"
    m = re.match(
        r"^(?:please\s+)?append\s+to\s+(?:\[\[)?([^:]+?)(?:\]\])?\s*:\s*(.+)$",
        raw,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m:
        return {"action": "append_to_note", "target": m.group(1).strip(), "text": m.group(2).strip()}

    # 2. "note for [Note]: [Text]"
    m = re.match(
        r"^(?:please\s+)?note\s+for\s+(?:\[\[)?([^:]+?)(?:\]\])?\s*:\s*(.+)$",
        raw,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m:
        return {"action": "append_to_note", "target": m.group(1).strip(), "text": m.group(2).strip()}

    # 3. "add to [Note]: [Text]" or "log for [Note]: [Text]"
    m = re.match(
        r"^(?:please\s+)?(?:add\s+(?:a\s+)?(?:note|entry|log)\s+to|log\s+for)\s+(?:\[\[)?([^:]+?)(?:\]\])?\s*:\s*(.+)$",
        raw,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m:
        return {"action": "append_to_note", "target": m.group(1).strip(), "text": m.group(2).strip()}

    return None


def parse_clarify_reply(text: str) -> Optional[Dict[str, Any]]:
    """Maps a short conversational reply onto the pending intent."""
    raw = (text or "").strip()
    if not raw or len(raw.split()) > 120:
        return None
    lower = raw.lower().strip().strip(".!")
    if lower.startswith("/"):
        lower = lower[1:]

    # Broad conversational pivots
    if re.search(r"\b(actually\s+make\s+it\s+a|make\s+it\s+a|treat\s+it\s+as\s+a)\s+(query|search|question)\b", lower):
        return {"intent": "query", "action": "none", "confidence": 1.0, "source": "clarify"}
    if re.search(r"\b(search\s+instead|look\s+it\s+up|ask\s+about\s+it)\b", lower):
        return {"intent": "query", "action": "none", "confidence": 1.0, "source": "clarify"}
    if re.search(r"\b(never\s+mind\s+don'?t\s+file|don'?t\s+file\s+that|no\s+don'?t\s+file|do\s+not\s+file)\b", lower):
        return {"intent": "action", "action": "ignore_this", "confidence": 1.0, "source": "clarify"}
    if re.search(r"\b(delete\s+it|trash\s+it|remove\s+it|get\s+rid\s+of\s+it)\b", lower):
        return {"intent": "action", "action": "delete_last", "confidence": 1.0, "source": "clarify"}
    if re.search(r"\b(file|save|note|remember|keep)\b", lower) and not re.search(r"\b(don'?t|do\s+not|not|never)\b", lower):
        return {"intent": "note", "action": "none", "confidence": 1.0, "source": "clarify"}
    if re.search(r"\b(question|ask|query|search|look\s+it\s+up)\b", lower):
        return {"intent": "query", "action": "none", "confidence": 1.0, "source": "clarify"}
    if re.search(r"\b(delete|trash|remove)\b", lower):
        return {"intent": "action", "action": "delete_last", "confidence": 1.0, "source": "clarify"}
    if re.search(r"\b(skip|ignore|don'?t\s+file|do\s+not\s+file|never\s+mind|nvm|drop)\b", lower):
        return {"intent": "action", "action": "ignore_this", "confidence": 1.0, "source": "clarify"}
    return None


def _fast_path_intent(text: str) -> Optional[Dict[str, Any]]:
    raw = (text or "").strip()
    if not raw:
        return {
            "intent": "unclear",
            "action": "none",
            "confidence": 0.0,
            "topic_l1": "Reference",
            "topic_l2": "General",
            "note_mode": "Personal",
            "source": "fast_path",
        }

    lower = raw.lower()
    if lower.startswith("ask:"):
        return _intent_result("query", confidence=0.95, source="fast_path")
    if lower.startswith("/ask"):
        return _intent_result("query", confidence=0.95, source="fast_path")
    if raw.endswith("?"):
        return _intent_result("query", confidence=0.92, source="fast_path")

    # Instant conversational / exact action commands (no LLM needed)
    if is_delete_last_intent(raw):
        return _intent_result("action", action="delete_last", confidence=0.99, source="fast_path")

    exact_action_patterns = [
        r"^(?:delete|delete\s+last|remove|remove\s+last|cancel|ignore|discard|undo|trash|drop)$",
        r"^(?:delete|remove|ignore|discard|drop|trash)\s+(?:it|that|this)$",
    ]
    for pat in exact_action_patterns:
        if re.search(pat, lower):
            return _intent_result("action", action="delete_last", confidence=0.95, source="fast_path")

    # Fast path: in-place body mutations (toggle_task, append_to_note)
    toggle_cand = parse_toggle_task_phrase(raw)
    if toggle_cand:
        return _intent_result(
            "action",
            action="toggle_task",
            confidence=0.99,
            actions=[{
                "type": "toggle_task",
                "task": toggle_cand.get("task", ""),
                "target": toggle_cand.get("target", ""),
            }],
            target=toggle_cand.get("target", ""),
            task=toggle_cand.get("task", ""),
            source="fast_path",
        )

    append_cand = parse_append_to_note_phrase(raw)
    if append_cand:
        return _intent_result(
            "action",
            action="append_to_note",
            confidence=0.99,
            actions=[{
                "type": "append_to_note",
                "target": append_cand.get("target", ""),
                "text": append_cand.get("text", ""),
            }],
            target=append_cand.get("target", ""),
            text=append_cand.get("text", ""),
            source="fast_path",
        )

    # Status update actions: "mark X as completed/done/finished"
    status_update_patterns = [
        r"\b(?:mark|set|change|update)\b.+(?:as\s+)?(?:completed|done|finished|complete|verified|evergreen)\b",
        r"\b(?:completed|done|finished|verified)\b.+\b(?:note|task|item)\b",
        r"\b(?:no\s+longer\s+needed|got\s+it|picked\s+up|finished)\b.+\b(?:saline|hanger|spray|item|thing)\b",
    ]
    for pat in status_update_patterns:
        if re.search(pat, lower):
            return _intent_result("action", action="update_note_status", confidence=0.90, source="fast_path")

    conversational_cancel = r"(?:that\s+was\s+(?:an\s+accident|nonsense|a\s+mistake)|oops\s+ignore\s+that|never\s+mind\s+that|ignore\s+that\s+last\s+one)"
    if re.search(conversational_cancel, lower):
        return _intent_result("action", action="delete_last", confidence=0.95, source="fast_path")

    # Shopping / supply depletion fast-path (Life/Shopping) — broadened
    shopping_depletion = r"(?:out\s+of|running\s+low\s+on|need\s+(?:new|more|to\s+get|to\s+buy|some|a)|pick\s+up\s+some|buy\s+some|get\s+some|order|remind\s+me\s+to\s+(?:get|buy|order|pick\s+up))\s+(.+)"
    if re.search(shopping_depletion, lower):
        return _intent_result("note", confidence=0.95, topic_l1="Life", topic_l2="Shopping", note_mode="Task", source="fast_path")

    # Generic shopping keywords (Life/Shopping)
    shopping_keywords = r"\b(?:hangers?|body\s+wash|face\s+wipes|saline|spray|pills?|medicine|pharmacy|store\s+run|amazon|undershirt|linen\s+pants|boots?|shirt|jacket|backpack|stain\s*stick|oxiclean)\b"
    if re.search(shopping_keywords, lower):
        return _intent_result("note", confidence=0.90, topic_l1="Life", topic_l2="Shopping", note_mode="Task", source="fast_path")

    # Reminder-setting fast-path (Life/Tasks) — must come BEFORE query patterns
    remind_pattern = r"^(?:remind\s+me\s+to|don't\s+forget\s+to|remember\s+to)\s+(.+)"
    if re.search(remind_pattern, lower):
        return _intent_result("note", confidence=0.95, topic_l1="Life", topic_l2="Tasks", note_mode="Task", source="fast_path")

    if any(re.search(p, lower) for p in IGNORE_THIS_PATTERNS):
        return _intent_result("action", action="ignore_this", confidence=0.93, source="fast_path")
    if any(re.search(p, lower) for p in DELETE_LAST_PATTERNS):
        return _intent_result("action", action="delete_last", confidence=0.93, source="fast_path")

    # Fast-path conversational queries & follow-ups
    query_fast_patterns = [
        r"^(?:what|how|why|when|where|who|which)\s+(?:is|are|was|were|did|do|does|have|has|should|can|could)\b",
        r"^(?:can\s+you|could\s+you|tell\s+me|show\s+me|find|list|check|recall|look\s+up)\b",
        r"\b(what\s+have\s+i\s+been\s+thinking|recent\s+themes|recent\s+notes|recent\s+thoughts|open\s+loops|untested\s+hypotheses)\b",
        r"\b(not\s+quite\s+what\s+i'?m\s+looking\s+for|not\s+the\s+one\s+i\s+was\s+thinking|wasn'?t\s+the\s+one|what\s+else\s+did\s+i|anything\s+else\s+i\s+said|show\s+me\s+the\s+other\s+ones)\b",
    ]
    if any(re.search(p, lower) for p in query_fast_patterns):
        return _intent_result("query", confidence=0.90, source="fast_path")

    # Fast-path obvious Life notes (Shopping, Health, Tasks, Personal)
    life_fast_rules = [
        (r"\b(pharmacy|saline|prescription|doctor|dentist|vitamin|gym|workout|traps|lats|delts?|deadlift|cold\s+medicine|nasal|knee)\b", "Health", "Personal"),
        (r"\b(buy|shopping|amazon|hangers?|boots?|pants|clothes|clothing|linen|shirt|jacket|store\s+run|backpack|undershirt|oxiclean|stain\s*stick)\b", "Shopping", "Task"),
        (r"\b(need\s+to|remember\s+to|pick\s+up|to-?do|don'?t\s+forget|errand|membership\s+applications?|apply\s+for)\b", "Tasks", "Task"),
        (r"\b(diary|journal|feeling|mood|personal\s+note|today\s+i)\b", "Personal", "Personal"),
    ]
    for pat, l2_cat, mode_cat in life_fast_rules:
        if re.search(pat, lower):
            return _intent_result("note", confidence=0.88, topic_l1="Life", topic_l2=l2_cat, note_mode=mode_cat, source="fast_path")

    return None


def _intent_result(
    intent: str,
    action: str = "none",
    confidence: float = 0.5,
    topic_l1: str = "Reference",
    topic_l2: str = "General",
    note_mode: str = "Engineering Study / Technical Fact",
    source: str = "fast_path",
    **kwargs: Any,
) -> Dict[str, Any]:
    res = {
        "intent": intent,
        "action": action,
        "confidence": float(confidence),
        "topic_l1": topic_l1,
        "topic_l2": topic_l2,
        "note_mode": normalize_note_mode(note_mode),
        "source": source,
    }
    res.update(kwargs)
    return res


def _post_chat_completion(
    messages: List[Dict[str, str]],
    *,
    temperature: float,
    max_tokens: int,
    response_format: Optional[Dict[str, Any]] = None,
    timeout: Optional[float] = None,
    enable_thinking: bool = False,
) -> Optional[str]:
    lower_current_process_priority()
    cfg = load_llm_config()
    hard_timeout = timeout if timeout is not None else min(float(cfg.get("timeout_seconds", 180)), 300.0)
    payload: Dict[str, Any] = {
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": enable_thinking},
    }
    if not enable_thinking:
        payload["reasoning_format"] = "none"
    if response_format:
        payload["response_format"] = response_format
    for attempt in range(2):
        endpoint = ensure_tiny_llm_server()
        if not endpoint:
            return None
        try:
            res = _LOCAL_HTTP.post(
                f"{endpoint}/v1/chat/completions",
                json=payload,
                timeout=hard_timeout,
            )
            if res.status_code == 200:
                msg = res.json()["choices"][0]["message"]
                content = msg.get("content") or ""
                # Strip any residual <think>...</think> blocks if model emitted them
                content = re.sub(r"(?s)<think>.*?</think>\s*", "", content).strip()
                return content
            if attempt == 1:
                print(f"[LOCAL LLM WARNING] Chat completion returned HTTP {res.status_code}.")
        except requests.exceptions.ConnectionError as e:
            print(f"[LOCAL LLM WARNING] Chat completion connection failed ({e}).")
            if attempt == 0:
                time.sleep(2.0)
        except Exception as e:
            print(f"[LOCAL LLM WARNING] Chat completion failed ({e}).")
            break
    return None


def classify_intent(text: str, last_bot_reply: Optional[str] = None, conversation_history: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    """Classify an utterance as note, query, action, or unclear."""
    fast = _fast_path_intent(text)
    if fast:
        return fast

    # Build follow-up context for the LLM
    history_block = ""
    if conversation_history:
        lines = []
        for turn in conversation_history[-4:]:
            role = turn.get("role", "user")
            t = (turn.get("text") or "")[:200]
            lines.append(f"{role}: {t}")
        history_block = "\n".join(lines)

    # Simple LLM classification: intent + L1 with tolerant JSON parsing.
    prompt = (
        "You are a routing gate for a personal Obsidian second brain.\n"
        "Decide what the user utterance is.\n"
        "- note: something to remember/file (errands, ideas, facts, shopping, health, engineering).\n"
        "  Examples: 'remind me to buy hangers', 'I'm out of face wipes', 'sensorless control', 'inverter driver'.\n"
        "- query: asking what is already in the vault, or a conversational question to the assistant.\n"
        "  Examples: 'did i ever think about sensorless control', 'check collision on inverter driver', 'what is in my vault about motors'.\n"
        "- action: operate on the vault (delete last note, skip/don't file this). Not a new note.\n"
        "  Examples: 'delete last', 'that was an accident', 'cancel', 'ignore that'.\n"
        "- unclear: cannot tell; do not guess a note.\n"
        "Conversation rules:\n"
        "- Read the recent dialogue as one conversation. The current message may answer, correct, or continue the assistant's last message.\n"
        "- Do not classify a short reply as a note just because it is a statement or lacks a question mark.\n"
        "- Honor the user's meaning when they say not to save or file something; never route that message as a note.\n"
        "- If the message is ambiguous in context, choose unclear instead of guessing that it is a note.\n"
        "- 'no, something else', 'keep reminding me', 'next one', and 'try again' after a vault answer continue the query.\n"
    )
    if history_block:
        prompt += f"\nRecent conversation (for context only):\n{history_block}\n\n"
    prompt += (
        f"Utterance:\n\"{(text or '')[:1200]}\"\n\n"
        'Output exactly: {"intent": "note"|"query"|"action"|"unclear", "topic_l1": "Hardware"|"Systems"|"Computer_Vision"|"Reference"|"Life"}'
    )
    raw = _post_chat_completion(
        [{"role": "user", "content": prompt}],
        temperature=0.1,
        max_tokens=1800,
        timeout=300.0,
        enable_thinking=True,
    )
    if not raw:
        return _intent_result("unclear", confidence=0.0, source="timeout", note_mode="Personal")

    # Strip residual  blocks and extract fields
    think_end = raw.find("</think>")
    if think_end != -1:
        raw = raw[think_end + len("</think>"):].strip()
    intent = "unclear"
    topic_l1 = "Reference"
    confidence = 0.5
    try:
        m_intent = re.search(r'"intent"\s*:\s*"(\w+)"', raw)
        m_l1 = re.search(r'"topic_l1"\s*:\s*"(\w+)"', raw)
        if m_intent:
            intent = m_intent.group(1)
        if m_l1:
            topic_l1 = m_l1.group(1)
        if intent in {"note", "query", "action"}:
            confidence = 0.8
    except Exception:
        pass
    if intent not in {"note", "query", "action", "unclear"}:
        intent = "unclear"

    action = "none"
    if intent == "action":
        action = "delete_last"

    # Deterministic routing for L2 and note_mode
    l2 = "General"
    note_mode = "Engineering Study / Technical Fact"
    if intent == "note":
        lower = (text or "").lower()
        if topic_l1 == "Life":
            if re.search(r"\b(pharmacy|saline|prescription|doctor|dentist|vitamin|gym|workout|traps|lats|delts?|deadlift|cold\s+medicine|nasal|knee)\b", lower):
                l2, note_mode = "Health", "Personal"
            elif re.search(r"\b(buy|shopping|amazon|hangers?|boots?|pants|clothes|clothing|linen|shirt|jacket|store\s+run|backpack|undershirt|oxiclean|stain\s*stick)\b", lower):
                l2, note_mode = "Shopping", "Task"
            elif re.search(r"\b(need\s+to|remember\s+to|pick\s+up|to-?do|don'?t\s+forget|errand|membership\s+applications?|apply\s+for)\b", lower):
                l2, note_mode = "Tasks", "Task"
            else:
                l2, note_mode = "Personal", "Personal"
        elif topic_l1 == "Hardware":
            if re.search(r"\b(mosfet|gate|gate\s+driver|bridge|h-bridge|inverter|switching|buck|boost|driver|pwm|pulse\s+width\s+modulation|power\s+electronics|voltage\s+regulator|flyback|gan|sic)\b", lower):
                l2 = "Power_Electronics"
            elif re.search(r"\b(bldc|motor|motors|stepper|encoder|torque|rotor|stator|actuator|actuators|imu|accelerometer|gyroscope|brushless|servo)\b", lower):
                l2 = "Motors_and_Actuators"
            else:
                l2 = "General"
            note_mode = "Engineering Study / Technical Fact"
        elif topic_l1 == "Systems":
            if re.search(r"\b(microcontroller|microcontrollers|mcu|stm32|esp32|arduino|register|registers|gpio|uart|spi|i2c|timer|timers|firmware|interrupt|interrupts|can\s+bus|adc|dac|embedded|arm\s+cortex|dma|rtos|direct\s+memory\s+access)\b", lower):
                l2 = "Embedded"
            elif re.search(r"\b(yolo|opencv|camera|detection|bounding\s+box|segmentation|object\s+detection|nms|darknet|vision\s+transformer|iou|map)\b", lower):
                l2 = "Object_Detection"
            elif re.search(r"\b(llm|transformer|quantization|gguf|ollama|benchmark|tokens/s|vram|tensor|latency|throughput|inference\s+engine)\b", lower):
                l2 = "AI_and_Benchmarks"
            elif re.search(r"\b(storage\s*allocation|compress(ion)?|disk\s+space|cold\s+data|deduplicat|prun(ing)?|cleanup|validator|librarian|peer\s*review|database\s*schema|caching\s*layer)\b", lower):
                l2 = "Embedded"
            else:
                l2 = "General"
            note_mode = "Engineering Study / Technical Fact"
        elif topic_l1 == "Computer_Vision":
            l2 = "Object_Detection"
            note_mode = "Engineering Study / Technical Fact"
        else:
            l2 = "General"
            note_mode = "Engineering Study / Technical Fact"

    result = _intent_result(
        intent,
        action=action,
        confidence=confidence,
        topic_l1=topic_l1,
        topic_l2=l2,
        note_mode=note_mode,
        source="llm",
    )
    if intent == "unclear" or confidence < INTENT_CONFIDENCE_THRESHOLD:
        result["intent"] = "unclear"
    return result




def orchestrate_conversational_turn(
    user_text: str,
    recent_vault_context: Optional[List[Dict[str, Any]]] = None,
    chat_history: Optional[List[Dict[str, str]]] = None,
) -> Optional[Dict[str, Any]]:
    """Decomposes a compound conversational message into an ordered action plan.

    Returns None if the model is unavailable or the response cannot be parsed.
    """
    lower_current_process_priority()
    endpoint = ensure_tiny_llm_server()
    if not endpoint:
        return None

    context_lines = []
    for item in (recent_vault_context or [])[:5]:
        title = item.get("title", "")
        folder = item.get("folder", "")
        ts = item.get("timestamp", "")
        context_lines.append(f"- [[{title}]] ({folder}) {ts}")
    context_block = "\n".join(context_lines) if context_lines else "(no recent vault context)"

    history_lines = []
    for turn in (chat_history or [])[-4:]:
        role = turn.get("role", "user")
        text = (turn.get("text") or "")[:300]
        history_lines.append(f"{role}: {text}")
    history_block = "\n".join(history_lines) if history_lines else "(no recent chat history)"

    prompt = (
        "You are the conversational assistant for an Obsidian vault. Interpret the user's intent by reasoning "
        "over the whole recent dialogue, including your own prior messages. Return a natural reply and only the "
        "vault actions the user intends.\n\n"
        "Rules:\n"
        "- CRITICAL: If the message contains BOTH an explicit question/lookup AND a reminder/task/note, emit both actions.\n"
        "- Use 'query_vault' when the dialogue indicates the user wants information retrieved from the vault, including indirect or context-dependent follow-ups. Do not query when they are expressing a thought to capture.\n"
        "- Treat a user's short reply as a continuation when it plausibly answers or reacts to your most recent message. Resolve its intent from that context; do not file it as a new thought merely because it is a statement.\n"
        "- If the user is responding to your question, confirmation request, or connectivity check, answer conversationally and do not create a note unless they clearly add that intent.\n"
        "- Respect the user's stated intent not to save or file. Never emit create_note when the user says the content is only a test or should not be kept.\n"
        "- When the user says one or more tasks, reminders, or open loops you just listed are finished or can be closed, resolve every referenced title from the recent conversation and emit one complete_tasks action with all their note titles. Keep the notes and mark them completed; do not delete them.\n"
        "- Use toggle_task only for an actual unchecked Markdown checkbox. For task notes, reminders, or open-loop notes without checkboxes, use complete_tasks with the note titles.\n"
        "- File a thought when the dialogue makes clear that the user is capturing it for later, or when it is a standalone personal thought, fact, topic, or task with no stronger conversational meaning.\n"
        "- When meaning remains uncertain, ask a brief clarifying question and return an empty actions array. Never guess a file action.\n"
        "- Return an empty actions array for ordinary conversation that does not need vault operations.\n"
        "- Only emit 'delete_last' when the user explicitly asks to delete the previous note. If the meaning is not explicit, do not delete; ask what they mean.\n"
        "- If the user says not to save or file, do not emit create_note even if the message contains note-like content.\n"
        "- Never include meta-commentary like 'Based on your notes' or 'Action:' in the reply.\n\n"
        "Examples:\n"
        "User: What did I look into yesterday, and remind me to test dead time on the inverter driver\n"
        'JSON: {"conversational_reply": "Checking yesterday notes and saving task.", "actions": [{"type": "query_vault", "query": "What did I look into yesterday"}, {"type": "create_note", "content": "Test dead time on the inverter driver", "topic_l1": "Life", "topic_l2": "Tasks", "note_mode": "Actionable Task / Next Step"}]}'
        "\n\n"
        "Recent conversation: assistant listed two task notes, [[Task One]] and [[Task Two]].\n"
        "Current user: I finished both of those.\n"
        '{"conversational_reply":"Marked both tasks complete and kept their notes.","actions":[{"type":"complete_tasks","target_notes":["Task One","Task Two"]}]}'
        "\n\n"
        "Recent conversation:\nassistant: Send the words 'Element X is connected' as a test; do not save it.\n"
        "Current user: Element X is connected.\n"
        'JSON: {"conversational_reply": "Got it — the Element X check came through. I have not saved it.", "actions": []}'
        "\n\n"
        "Recent conversation: (no chat history)\n"
        "Current user: sensorless control for the next motor prototype\n"
        'JSON: {"conversational_reply": "I’ll save that idea.", "actions": [{"type": "create_note", "content": "Explore sensorless control for the next motor prototype"}]}'
        "\n\n"
        f"Recent conversation (oldest first):\n{history_block}\n\n"
        f"User message:\n{user_text[:1200]}\n\n"
        "Allowed action types:\n"
        "- delete_last: delete the most recently filed note only when explicitly requested\n"
        "- toggle_task: target_note, task_pattern, mark_done\n"
        "- complete_tasks: target_notes array of task-note titles to mark completed without deleting\n"
        "- append_to_note: target_note, content, header optional\n"
        "- update_note_status: target note title, new_status (evergreen|seedling|archived|completed)\n"
        "- query_vault: query string\n"
        "- create_note: distilled content, topic_l1, topic_l2, note_mode\n\n"
        'Output ONLY this JSON (no markdown, no extra text):\n'
        '{"conversational_reply":"...","actions":[{"type":"...", ...}]}'
    )

    raw = _post_chat_completion(
        [{"role": "user", "content": prompt}],
        temperature=0.6,
        max_tokens=2800,
        timeout=300.0,
        enable_thinking=True,
    )
    if not raw:
        return None

    think_end = raw.find("</think>")
    if think_end != -1:
        raw = raw[think_end + len("</think>"):].strip()
    raw = raw.replace("```json", "").replace("```", "").strip()

    try:
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            return None
        data = json.loads(m.group(0))
        if not isinstance(data, dict):
            return None
        actions = data.get("actions")
        if not isinstance(actions, list):
            return None
        allowed_types = {
            "delete_last", "toggle_task", "complete_tasks", "append_to_note", "update_note_status", "query_vault", "create_note"
        }
        if any(not isinstance(action, dict) or action.get("type") not in allowed_types for action in actions):
            return None
        data["actions"] = actions
        return data
    except Exception:
        return None


def synthesize_with_local_llm(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Calls the configured local model with strict JSON Schema to synthesize note summary, principles,
    epistemic status, 1-hop links, and semantic Canvas grid placement.
    """
    lower_current_process_priority()
    endpoint = ensure_tiny_llm_server()
    if not endpoint:
        return None

    cfg = load_llm_config()
    model_name = cfg.get("model_name", "Qwen3.6-35B-A3B-Q4_K_M")
    raw_hint = (payload.get("title") or "").strip()
    hint_lower = raw_hint.lower()
    is_generic_hint = (
        not raw_hint
        or hint_lower in {"untitled topic", "matrix note", "technical note", "technical topic"}
        or bool(re.match(r"^(?:matrix|voice)\s*(?:note|memo)\b", hint_lower))
        or bool(re.match(r"^(?:i|i'm|im|i'll|ill|need|want|going|seems|tomorrow|actually|remember|wonder|the|a|an|this|that|so|well|okay)\b", hint_lower))
    )
    title_hint = "Derive directly from content" if is_generic_hint else raw_hint
    cargo_text = payload.get("cargo_text") or payload.get("sanitized_excerpt") or payload.get("raw_text", "")
    candidate_links = payload.get("candidate_wikilinks", [])
    note_mode = normalize_note_mode(payload.get("note_mode", "Engineering Study / Technical Fact"))
    l1 = payload.get("target_level1", "Reference")
    life_note = is_life_note(l1, note_mode)

    if not cargo_text or len(cargo_text.strip()) < 15:
        return None

    update_runtime_state("working", f"Synthesizing: {title_hint[:32]}...", model_name)

    if life_note:
        valid_candidates = list(dict.fromkeys([c for c in candidate_links if c] + ["(none)"]))[:10]
    else:
        valid_candidates = list(dict.fromkeys(candidate_links + [
            "Microcontrollers",
            "Pulse Width Modulation",
            "H-Bridge Motor Drivers",
            "Brushless DC Motors",
            "Field-Oriented Control",
            "PWM Frequency Guide",
            "Inertial Measurement Units",
            "Local LLM Performance Benchmarks"
        ]))[:10]

    cand_formatted = "\n".join(f"- {c}" for c in valid_candidates)

    if life_note:
        schema: Dict[str, Any] = {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "epistemic_status": {
                    "type": "string",
                    "enum": [
                        "Observation",
                        "Hypothesis / Opinion",
                        "Verified Conclusion",
                        "Open Question",
                        "Fleeting Thought"
                    ]
                },
                "summary": {"type": "string"},
                "principles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 2
                },
                "links": {
                    "type": "array",
                    "items": {"type": "string", "enum": valid_candidates},
                    "minItems": 1,
                    "maxItems": 3
                }
            },
            "required": ["title", "epistemic_status", "summary", "principles", "links"]
        }
        prompt = (
            "You are a personal second-brain clerk. This is a LIFE note (errand, shopping, health, or personal),\n"
            "NOT an engineering wiki article. Output concise JSON.\n"
            "- title: Concise 2-6 word noun-phrase summarizing the actual subject & intent (e.g. 'Raw Milk Grocery Errand', 'Winter Hiking Boots Search', 'Matrix Bot Migration Plan'). NEVER copy opening filler words or start with 'I', 'Need', 'Want', 'Seems', 'Remember', 'Tomorrow', or timestamps.\n"
            "- epistemic_status: Speaker's certainty\n"
            "- summary: 1 sentence of what to remember (max 25 words)\n"
            "- principles: 1-2 practical takeaways (not engineering mechanisms)\n"
            "- links: Related notes from the candidate list, or '(none)'\n\n"
            f"Candidate Vault Notes:\n{cand_formatted}\n\n"
            f"Note Title Hint: {title_hint}\n"
            f"Note Content:\n\"{cargo_text[:1800]}\""
        )
        schema_name = "vault_life_ingestion"
    else:
        schema = {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "epistemic_status": {
                    "type": "string",
                    "enum": [
                        "Observation",
                        "Hypothesis / Opinion",
                        "Verified Conclusion",
                        "Open Question",
                        "Fleeting Thought"
                    ]
                },
                "summary": {"type": "string"},
                "principles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 2
                },
                "links": {
                    "type": "array",
                    "items": {"type": "string", "enum": valid_candidates},
                    "minItems": 1,
                    "maxItems": 3
                },
                "canvas_placement": {
                    "type": "object",
                    "properties": {
                        "group": {
                            "type": "string",
                            "enum": ["group-systems", "group-power", "group-actuation"]
                        },
                        "column": {"type": "integer", "minimum": 0, "maximum": 3},
                        "row": {"type": "integer", "minimum": 1, "maximum": 4},
                        "connect_from": {"type": "string", "enum": valid_candidates},
                        "edge_label": {"type": "string"}
                    },
                    "required": ["group", "column", "row", "connect_from", "edge_label"]
                }
            },
            "required": ["title", "epistemic_status", "summary", "principles", "links", "canvas_placement"]
        }
        prompt = (
            "You are an Obsidian Second-Brain Librarian & Spatial Canvas Architect.\n"
            "Analyze the engineering note below and output concise JSON:\n"
            "- title: Concise 2-6 word technical noun-phrase summarizing the core topic (e.g. 'MOSFET Gate Ringing Suppression', 'Matrix Bot Notification System'). NEVER copy opening conversational words or start with 'I', 'Need', 'Want', 'Seems', 'Remember', or timestamps.\n"
            "- epistemic_status: Speaker's epistemic certainty\n"
            "- summary: 1 concise technical sentence (max 25 words)\n"
            "- principles: 2 key engineering mechanisms or takeaways\n"
            "- links: Pick 1-3 closely related notes from Candidate Vault Notes\n"
            "- canvas_placement: Place note in the visual architecture pipeline:\n"
            "  * group: 'group-systems' (Col 0: MCU/AI/Vision/Software), 'group-power' (Col 1-2: PWM/FOC/Drivers/Inverters), or 'group-actuation' (Col 3: Motors/IMUs/Encoders)\n"
            "  * column: 0, 1, 2, or 3\n"
            "  * row: 1 (Primary pipeline), 2 (Control/Feedback), 3 (Aux/Sensing), or 4 (Reference)\n"
            "  * connect_from: Best upstream/related note from Candidate Vault Notes\n"
            "  * edge_label: Concise 2-4 word relationship label\n\n"
            f"Candidate Vault Notes:\n{cand_formatted}\n\n"
            f"Note Title Hint: {title_hint}\n"
            f"Note Content:\n\"{cargo_text[:1800]}\""
        )
        schema_name = "vault_ingestion"

    try:
        t0 = time.time()
        raw_content = _post_chat_completion(
            [{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=200,
            timeout=60.0,
        )
        elapsed = time.time() - t0
        if raw_content:
            cleaned = raw_content
            think_end = cleaned.find("</think>")
            if think_end != -1:
                cleaned = cleaned[think_end + len("</think>"):].strip()
            cleaned = cleaned.replace("```json", "").replace("```", "").strip()
            try:
                parsed = json.loads(cleaned)
            except Exception:
                m = re.search(r'\{.*\}', cleaned, re.DOTALL)
                parsed = json.loads(m.group(0)) if m else None
            if parsed:
                links = [lnk for lnk in parsed.get("links", []) if lnk and lnk != "(none)"]
                parsed["links"] = links
                print(f"[LOCAL LLM: {model_name}] Synthesized note in {elapsed:.2f}s via {endpoint}")
                update_runtime_state("listening", f"Last synthesized: {parsed.get('title', title_hint)[:28]} ({elapsed:.1f}s)", model_name)
                return parsed
    except Exception as e:
        print(f"[LOCAL LLM WARNING] Inference failed or timed out ({e}); falling back to deterministic synthesis.")
        update_runtime_state("listening", "Fallback deterministic synthesis used", model_name)

    return None


def synthesize_conversational_answer(
    user_query: str,
    candidate_docs: List[Dict[str, Any]],
    is_followup_rejection: bool = False,
    timeframe_label: str = "",
    chat_turns: Optional[List[Dict[str, str]]] = None,
    cardinality: str = "pinpoint",
) -> Optional[str]:
    """Uses the configured local model to answer from retrieved notes."""
    if not candidate_docs:
        return None

    count = len(candidate_docs)
    if is_followup_rejection:
        if count == 1:
            lead_in = f"Got it — skipping those earlier ones, here is another note {timeframe_label or 'from your vault'} that matches:"
        else:
            lead_in = f"Got it — skipping those earlier ones, here is a quick look at {count} other notes {timeframe_label or 'in your vault'}:"
    else:
        if count == 1:
            lead_in = f"Here is the note {timeframe_label or 'from your vault'} that best matches:"
        else:
            lead_in = f"Here is a quick look at {count} notes {timeframe_label or 'in your vault'} that match:"

    bullet_lines = []
    note_lines = []
    associative_lines = []

    for idx, doc in enumerate(candidate_docs, 1):
        title = doc["title"]
        summary = doc.get("summary", "").strip()
        summary = re.sub(r"^(?:Okay,?\s*so\s+|Uh\s*hey,?\s*so\s+|So\s+yeah,?\s*)", "", summary, flags=re.IGNORECASE).strip()
        summary = re.sub(r"\s+I\.$", ".", summary)
        if summary and summary[0].islower():
            summary = summary[0].upper() + summary[1:]
        if len(summary) > 220:
            summary = summary[:217].rsplit(" ", 1)[0].rstrip(" .,;") + "..."

        # Check if this is an associative neighbor
        if doc.get("_associative_link"):
            seed = doc.get("_associative_seed", "")
            associative_lines.append(f"- [[{title}]] (via [[{seed}]]): {summary}")
        else:
            bullet_lines.append(f"{idx}. **{title}** — {summary}")
            note_lines.append(f"- {title}: {summary}")

    if cardinality == "inventory":
        fallback = f"📋 **Inventory** ({count} items {timeframe_label or 'in your vault'}):\n\n" + "\n\n".join(bullet_lines + associative_lines)
    else:
        fallback = f"{lead_in}\n\n" + "\n\n".join(bullet_lines)
        if associative_lines:
            fallback += "\n\n**Related connections:**\n\n" + "\n\n".join(associative_lines)

    cfg = load_llm_config()
    model_name = cfg.get("model_name", "Qwen3.6-35B-A3B-Q4_K_M")
    update_runtime_state("working", f"Answering: {user_query[:32]}...", model_name)

    # Build cardinality-aware system prompt
    if cardinality == "inventory":
        system_prompt = (
            "You are a concise second-brain assistant for a personal Obsidian vault. "
            "Format the retrieved notes as a consolidated, deduplicated bulleted inventory. "
            "Use [[Note Title]] wikilinks for every entry. "
            "Group related items under short category headers if helpful. "
            "Do not invent vault facts. Do not assume every note is engineering project work."
        )
    else:
        system_prompt = (
            "You are a concise second-brain assistant for a personal Obsidian vault. "
            "Answer directly and only from the provided vault excerpts. Do not invent vault facts. "
            "For temporal or recall queries (e.g., 'what did I look into yesterday' or 'what did I note recently'), "
            "summarize the provided vault excerpts directly without questioning dates, wording, or whether the prompt is a typo. "
            "Be conversational and brief. Offer to file something only if the user asked to remember it. "
            "Do not assume every note is engineering project work. "
            "When notes include [Associative Link via [[Seed Note]]], weave those connections into your answer naturally."
        )

    messages: List[Dict[str, str]] = [
        {
            "role": "system",
            "content": system_prompt,
        }
    ]
    # Only include chat history if it is a relevant conversational continuation
    # Keep only recent turns to reduce repeated answer content across topic changes:
    if chat_turns and not is_followup_rejection:
        for turn in chat_turns[-4:]:
            if not isinstance(turn, dict):
                continue
            role = turn.get("role", "user")
            content = turn.get("text") or turn.get("content") or ""
            if content:
                messages.append({"role": role, "content": content[:800]})

    # Format notes cleanly without mid-sentence truncations
    formatted_notes = []
    for idx, (nl) in enumerate(note_lines + associative_lines, 1):
        formatted_notes.append(nl[:250])

    ref_excerpts = "\n".join(formatted_notes)
    user_content = f"Question: {user_query}\n\nRelevant notes in vault:\n{ref_excerpts}"
    messages.append({
        "role": "user",
        "content": user_content
    })

    raw = _post_chat_completion(
        messages, temperature=0.4,
        max_tokens=2800 if cardinality == "inventory" else 2200,
        timeout=300.0, enable_thinking=True,
    )
    if raw and raw.strip():
        answer = raw.strip()
        update_runtime_state("listening", f"Answered: {user_query[:24]}...", model_name)
        return answer
    update_runtime_state("listening", "Used template fallback answer", model_name)
    return fallback
