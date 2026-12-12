#!/usr/bin/env python3
"""
Matrix Listener for Obsidian Vault

Headless, hardened Matrix listener with:
- Direct client long-polling via Matrix Sync v3 API
- Auto-joining invites from allowed user
- Ingress staging barrier (_Staging/ -> _Inbox/)
- Asynchronous local LLM orchestration and Fast-Path regex routing
- Voice transcription via local Whisper CLI (_Tools/transcribe_cli.py)
- In-place note body mutations (toggle_task, append_to_note, update_note_status)
- Cross-process file locking via msvcrt
- Zero console flicker & EcoQoS / IDLE priority scheduling
"""

import os
import sys
import time
import json
import re
import ctypes
import msvcrt
import uuid
import threading
import subprocess
from datetime import datetime
from typing import Dict, Any, Optional, List
from concurrent.futures import ThreadPoolExecutor

import requests

from vault_runtime import (
    STAGING_DIR,
    IPC_LOCK_PATH as VAULT_IPC_LOCK,
    STATE_PATH as VAULT_RUNTIME_STATE,
    QUERY_SESSION_STATE_PATH as QUERY_SESSION_STATE_FILE,
    log_path,
    apply_zero_impact_isolation,
    hidden_subprocess_kwargs,
    write_pid_file,
)

# -----------------------------------------------------------------------------
# Path Configurations
# -----------------------------------------------------------------------------
VAULT_ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(VAULT_ROOT, "matrix_config.json")
LOG_FILE = log_path("matrix_listener.log")
INBOX_DIR = os.path.join(VAULT_ROOT, "_Inbox")
TOOLS_DIR = os.path.join(VAULT_ROOT, "_Tools")
INDEX_FILE = os.path.join(VAULT_ROOT, "vault_index.json")
STATE_FILE = os.path.join(VAULT_ROOT, "matrix_session_state.json")

PYTHON_EXE = sys.executable
if PYTHON_EXE.lower().endswith("python.exe"):
    candidate = os.path.join(os.path.dirname(PYTHON_EXE), "pythonw.exe")
    if os.path.exists(candidate):
        PYTHON_EXE = candidate
TRANSCRIBE_CLI = os.path.join(TOOLS_DIR, "transcribe_cli.py")

os.makedirs(INBOX_DIR, exist_ok=True)
os.makedirs(STAGING_DIR, exist_ok=True)

# -----------------------------------------------------------------------------
# Engine & Retrieval Imports
# -----------------------------------------------------------------------------
try:
    from local_llm_engine import (
        orchestrate_conversational_turn,
        toggle_task,
        append_to_note,
        execute_delete_last_note,
        is_llm_configured_on_demand,
        llm_task_session,
        update_runtime_state,
    )
    from ask_vault import query_vault, load_query_session, append_conversation_turn
except ImportError as e:
    sys.stderr.write(f"[MATRIX_LISTENER] Failed importing local_llm_engine or ask_vault: {e}\n")

# -----------------------------------------------------------------------------
# Locks & Concurrency
# -----------------------------------------------------------------------------
VAULT_WRITE_LOCK = threading.Lock()
active_jobs: Dict[str, Dict[str, Any]] = {}
active_jobs_lock = threading.Lock()
llm_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="MatrixLLMWorker")

class cross_process_vault_lock:
    """Cross-process file lock using msvcrt.locking on .vault_ipc.lock."""
    def __init__(self, lock_file: str = VAULT_IPC_LOCK, timeout: float = 10.0):
        self.lock_file = lock_file
        self.timeout = timeout
        self.fd = None

    def __enter__(self):
        start_time = time.time()
        while True:
            try:
                self.fd = os.open(self.lock_file, os.O_CREAT | os.O_RDWR)
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                return self
            except (IOError, OSError):
                if self.fd is not None:
                    try:
                        os.close(self.fd)
                    except OSError:
                        pass
                    self.fd = None
                if time.time() - start_time >= self.timeout:
                    return self
                time.sleep(0.05)

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.fd is not None:
            try:
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            except (IOError, OSError):
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

# -----------------------------------------------------------------------------
# Logging
# -----------------------------------------------------------------------------
def write_log(message: str) -> None:
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] {message}\n"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    print(line, end="", flush=True)

def prune_log_file() -> None:
    if os.path.exists(LOG_FILE):
        try:
            if os.path.getsize(LOG_FILE) > 5 * 1024 * 1024:
                old_log = LOG_FILE + ".old"
                if os.path.exists(old_log):
                    os.remove(old_log)
                os.rename(LOG_FILE, old_log)
                write_log("[SYSTEM] Rotated matrix_listener.log to .old")
        except Exception as e:
            write_log(f"[SYSTEM] Failed to rotate log file: {e}")

# -----------------------------------------------------------------------------
# Config Management
# -----------------------------------------------------------------------------
def load_config() -> Optional[Dict[str, Any]]:
    if not os.path.exists(CONFIG_FILE):
        return None
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        write_log(f"[CONFIG] Error reading config: {e}")
        return None

def save_config(cfg: Dict[str, Any]) -> None:
    try:
        tmp_file = CONFIG_FILE + ".tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp_file, CONFIG_FILE)
    except Exception as e:
        write_log(f"[CONFIG] Error saving config: {e}")

# -----------------------------------------------------------------------------
# Matrix HTTP Client Helpers
# -----------------------------------------------------------------------------
def send_matrix_reply(homeserver_url: str, access_token: str, room_id: str, text: Any, session: Optional[requests.Session] = None) -> bool:
    if isinstance(text, dict):
        text = text.get("answer") or json.dumps(text, ensure_ascii=False)
    elif not isinstance(text, str):
        text = str(text)
    s = session or requests.Session()
    txn_id = f"m{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
    url = f"{homeserver_url.rstrip('/')}/_matrix/client/v3/rooms/{room_id}/send/m.room.message/{txn_id}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    payload = {
        "msgtype": "m.text",
        "body": text
    }
    try:
        resp = s.put(url, headers=headers, json=payload, timeout=15)
        if resp.status_code == 200:
            write_log(f"[MATRIX REPLY] Sent message to room {room_id}: {text[:60]}...")
            return True
        else:
            write_log(f"[MATRIX REPLY ERROR] Status {resp.status_code}: {resp.text}")
            return False
    except Exception as e:
        write_log(f"[MATRIX REPLY EXCEPTION] {e}")
        return False

def redact_matrix_event(homeserver_url: str, access_token: str, room_id: str, event_id: str, reason: str = "Voice memo transcribed (burn-on-ingest)", session: Optional[requests.Session] = None) -> bool:
    s = session or requests.Session()
    txn_id = f"m{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
    url = f"{homeserver_url.rstrip('/')}/_matrix/client/v3/rooms/{room_id}/redact/{event_id}/{txn_id}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    payload = {"reason": reason}
    try:
        resp = s.put(url, headers=headers, json=payload, timeout=15)
        if resp.status_code == 200:
            write_log(f"[MATRIX REDACT] Successfully redacted voice event {event_id} in room {room_id}")
            return True
        elif resp.status_code == 403:
            write_log(f"[MATRIX REDACT FORBIDDEN] Bot lacks permission to redact {event_id}. Ensure bot has Moderator (PL 50+) in room: {resp.text}")
            return False
        else:
            write_log(f"[MATRIX REDACT ERROR] Status {resp.status_code}: {resp.text}")
            return False
    except Exception as e:
        write_log(f"[MATRIX REDACT EXCEPTION] {e}")
        return False

def download_matrix_media(homeserver_url: str, access_token: str, mxc_url: str, dest_path: str, session: Optional[requests.Session] = None) -> bool:
    if not mxc_url.startswith("mxc://"):
        write_log(f"[MEDIA] Invalid MXC URL: {mxc_url}")
        return False

    parts = mxc_url[6:].split("/", 1)
    if len(parts) != 2:
        write_log(f"[MEDIA] Could not parse server and media_id from {mxc_url}")
        return False

    server_name, media_id = parts
    s = session or requests.Session()
    url = f"{homeserver_url.rstrip('/')}/_matrix/client/v1/media/download/{server_name}/{media_id}"
    headers = {"Authorization": f"Bearer {access_token}"}

    try:
        with s.get(url, headers=headers, stream=True, timeout=30) as r:
            if r.status_code != 200:
                # Fallback to legacy v3 / r0
                fallback_urls = [
                    f"{homeserver_url.rstrip('/')}/_matrix/media/v3/download/{server_name}/{media_id}",
                    f"{homeserver_url.rstrip('/')}/_matrix/media/r0/download/{server_name}/{media_id}",
                ]
                downloaded = False
                for fb_url in fallback_urls:
                    with s.get(fb_url, headers=headers, stream=True, timeout=30) as r_fb:
                        if r_fb.status_code == 200:
                            with open(dest_path, "wb") as f:
                                for chunk in r_fb.iter_content(chunk_size=8192):
                                    f.write(chunk)
                            downloaded = True
                            break
                if not downloaded:
                    write_log(f"[MEDIA DOWNLOAD ERROR] Failed downloading from client v1 and legacy media endpoints for {mxc_url}")
                    return False
            else:
                with open(dest_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        f.write(chunk)
        write_log(f"[MEDIA DOWNLOAD] Successfully downloaded to {dest_path}")
        return True
    except Exception as e:
        write_log(f"[MEDIA DOWNLOAD EXCEPTION] {e}")
        return False

def join_matrix_room(homeserver_url: str, access_token: str, room_id: str, session: Optional[requests.Session] = None) -> bool:
    s = session or requests.Session()
    url = f"{homeserver_url.rstrip('/')}/_matrix/client/v3/join/{room_id}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    try:
        resp = s.post(url, headers=headers, json={}, timeout=15)
        if resp.status_code == 200:
            write_log(f"[MATRIX JOIN] Successfully joined room {room_id}")
            return True
        else:
            write_log(f"[MATRIX JOIN ERROR] Status {resp.status_code}: {resp.text}")
            return False
    except Exception as e:
        write_log(f"[MATRIX JOIN EXCEPTION] {e}")
        return False

# -----------------------------------------------------------------------------
# Jobs & Staging Handlers
# -----------------------------------------------------------------------------
def _register_active_job(task_id: str, job_type: str, staging_path: str) -> None:
    with active_jobs_lock:
        active_jobs[task_id] = {
            "type": job_type,
            "staging_path": staging_path,
            "registered_at": time.time()
        }

def cancel_active_jobs() -> int:
    count = 0
    with active_jobs_lock:
        for task_id, job in list(active_jobs.items()):
            staging_path = job.get("staging_path")
            if staging_path and os.path.exists(staging_path):
                try:
                    os.remove(staging_path)
                except OSError:
                    pass
            count += 1
        active_jobs.clear()
    return count

def _move_staging_to_inbox(staging_path: str, dest_filename: str) -> Optional[str]:
    if not os.path.exists(staging_path):
        return None
    dest_path = os.path.join(INBOX_DIR, dest_filename)
    with cross_process_vault_lock():
        try:
            os.replace(staging_path, dest_path)
            return dest_path
        except OSError as e:
            write_log(f"[STAGING] Error moving {staging_path} to inbox: {e}")
            return None

def _purge_staging(staging_path: str) -> None:
    if os.path.exists(staging_path):
        try:
            os.remove(staging_path)
        except OSError:
            pass

def save_note_to_inbox(text_content: str, timestamp_str: str, intent_info: Optional[Dict[str, Any]] = None) -> str:
    note_filename = f"matrix_note_{timestamp_str}.md"
    note_path = os.path.join(INBOX_DIR, note_filename)
    header_content = ""
    if intent_info and intent_info.get("title"):
        header_content += f"# {intent_info['title']}\n\n"
    full_content = header_content + text_content + "\n"
    with cross_process_vault_lock():
        with open(note_path, "w", encoding="utf-8") as f:
            f.write(full_content)
    return note_path

# -----------------------------------------------------------------------------
# LLM Health & Context Utilities
# -----------------------------------------------------------------------------
_llm_health_cache: Dict[str, Any] = {"timestamp": 0.0, "status": False}

def _check_llm_health_cached() -> bool:
    now = time.time()
    if now - _llm_health_cache["timestamp"] < 10.0:
        return _llm_health_cache["status"]
    try:
        if is_llm_configured_on_demand():
            is_healthy = True
        else:
            cfg_path = os.path.join(VAULT_ROOT, "vault_config.json")
            endpoint = "http://127.0.0.1:8089"
            if os.path.exists(cfg_path):
                with open(cfg_path, "r", encoding="utf-8") as f:
                    endpoint = json.load(f).get("local_llm", {}).get("endpoint", endpoint)
            r = requests.get(f"{endpoint.rstrip('/')}/health", timeout=1.5)
            is_healthy = (r.status_code == 200)
    except Exception:
        is_healthy = False
    _llm_health_cache["timestamp"] = now
    _llm_health_cache["status"] = is_healthy
    return is_healthy

def _enqueue_llm_work(fn, *args, **kwargs):
    return llm_executor.submit(fn, *args, **kwargs)


def _is_transient_bot_message(text: str) -> bool:
    """Excludes progress notices from reasoning context while keeping substantive bot turns."""
    normalized = re.sub(r"^[^A-Za-z0-9]+", "", (text or "").strip().lower())
    transient_phrases = (
        "working on that",
        "searching your vault",
        "queued to file",
        "audio memo received, transcribing",
    )
    return any(normalized.startswith(phrase) for phrase in transient_phrases)

def _deterministic_fallback_reply() -> str:
    return (
        "I processed your request, but the local synthesis engine is currently unavailable. "
        "Your note has been filed safely into the vault."
    )

# -----------------------------------------------------------------------------
# Action Dispatcher & In-Place Note Mutations
# -----------------------------------------------------------------------------
def dispatch_intent_routed_message(
    action: str,
    params: Dict[str, Any],
    room_id: str,
    homeserver_url: str,
    access_token: str,
    staging_file: Optional[str] = None,
    timestamp_str: str = "",
    raw_utterance: str = ""
) -> None:
    if action == "toggle_task":
        target_note = params.get("target_note") or params.get("target")
        task_pattern = params.get("task_pattern") or params.get("task")
        mark_done = params.get("mark_done", True)
        if staging_file:
            _purge_staging(staging_file)
        target_notes = params.get("target_notes") or params.get("targets")
        if mark_done and isinstance(target_notes, list):
            _dispatch_complete_tasks(target_notes, room_id, homeserver_url, access_token)
            return
        if not target_note or not task_pattern:
            send_matrix_reply(homeserver_url, access_token, room_id, "Could not determine task or note to update.")
            return
        msg = toggle_task(task_pattern, target_note)
        if mark_done and msg.startswith("Could not find an open checkbox") and _complete_task_note(target_note):
            msg = f"Marked [[{target_note}]] completed and kept its note in your vault."
        send_matrix_reply(homeserver_url, access_token, room_id, msg)
        return

    elif action == "complete_tasks":
        if staging_file:
            _purge_staging(staging_file)
        targets = params.get("target_notes") or params.get("targets") or params.get("target_note") or params.get("target")
        if not isinstance(targets, list):
            targets = [targets] if targets else []
        _dispatch_complete_tasks(targets, room_id, homeserver_url, access_token)
        return

    elif action == "append_to_note":
        target_note = params.get("target_note") or params.get("target")
        content = params.get("content") or raw_utterance
        header = params.get("header", "Log")
        if staging_file:
            _purge_staging(staging_file)
        if not target_note or not content:
            send_matrix_reply(homeserver_url, access_token, room_id, "Could not determine target note or content to append.")
            return
        success, msg = append_to_note(target_note, content, header=header)
        send_matrix_reply(homeserver_url, access_token, room_id, msg)
        return

    elif action == "update_note_status":
        target_note = params.get("target_note") or params.get("target")
        new_status = params.get("new_status", "evergreen")
        if staging_file:
            _purge_staging(staging_file)
        if target_note:
            if _update_note_status_on_disk(target_note, new_status):
                send_matrix_reply(homeserver_url, access_token, room_id, f"Updated [[{target_note}]] status to `{new_status}`.")
            else:
                send_matrix_reply(homeserver_url, access_token, room_id, f"I couldn't update [[{target_note}]] to `{new_status}`, so I left it unchanged.")
        else:
            send_matrix_reply(homeserver_url, access_token, room_id, "Could not identify the note to update status.")
        return

    elif action in ("delete_last", "delete_note"):
        if staging_file:
            _purge_staging(staging_file)
        del_count = cancel_active_jobs()
        deleted_title = execute_delete_last_note()
        if deleted_title:
            send_matrix_reply(homeserver_url, access_token, room_id, f"🗑️ Deleted previous note *{deleted_title}*.")
        elif del_count > 0:
            send_matrix_reply(homeserver_url, access_token, room_id, f"🛑 Canceled {del_count} in-flight capture(s).")
        else:
            send_matrix_reply(homeserver_url, access_token, room_id, "Skipped filing that (no recent note found to delete).")
        return

    elif action == "query_vault":
        if staging_file:
            _purge_staging(staging_file)
        query_str = params.get("query") or raw_utterance
        query_res = query_vault(query_str, record_chat_turns=False)
        if isinstance(query_res, dict):
            answer = query_res.get("answer") or "I searched your vault but didn't find any matching notes on that topic."
            sources = query_res.get("sources", [])
            src_inline = ", ".join(f"[[{s}]]" for s in sources) if sources else ""
            if src_inline and query_res.get("intent") not in ["thematic_review", "open_loops"]:
                answer += f"\n\n🔗 Notes: {src_inline}"
        else:
            answer = str(query_res)
        send_matrix_reply(homeserver_url, access_token, room_id, answer)
        return

    elif action == "create_note":
        content_to_save = params.get("content") or raw_utterance
        if staging_file and os.path.exists(staging_file):
            ext = os.path.splitext(staging_file)[1].lower()
            if ext == ".md":
                dest = f"matrix_note_{timestamp_str}.md"
            else:
                dest = f"matrix_memo_{timestamp_str}{ext}"
            _move_staging_to_inbox(staging_file, dest)
        else:
            save_note_to_inbox(content_to_save, timestamp_str, params)
        send_matrix_reply(homeserver_url, access_token, room_id, f"📥 Filed that thought into your vault.")
        return

    else:
        if staging_file and os.path.exists(staging_file):
            _move_staging_to_inbox(staging_file, f"matrix_note_{timestamp_str}.md")
        else:
            save_note_to_inbox(raw_utterance, timestamp_str, None)
        send_matrix_reply(homeserver_url, access_token, room_id, "📥 Filed that thought into your vault.")

def _note_index_entry(title: str) -> Optional[Dict[str, Any]]:
    if not os.path.exists(INDEX_FILE):
        return None
    try:
        with open(INDEX_FILE, "r", encoding="utf-8") as f:
            index_data = json.load(f)
        nested_notes = index_data.get("notes")
        notes = nested_notes if isinstance(nested_notes, dict) else index_data
        target_lower = str(title or "").strip().strip("[]# ").lower()
        for note_title, info in notes.items():
            if isinstance(info, dict) and str(note_title).lower() == target_lower:
                return info
    except Exception as e:
        write_log(f"[INDEX] Error resolving task note {title}: {e}")
    return None


def _note_path_from_index(info: Dict[str, Any]) -> Optional[str]:
    raw_path = info.get("rel_path") or info.get("path") or info.get("full_path")
    if not raw_path:
        return None
    vault_root = os.path.abspath(VAULT_ROOT)
    target_path = os.path.abspath(raw_path if os.path.isabs(raw_path) else os.path.join(vault_root, raw_path))
    try:
        if os.path.commonpath([vault_root, target_path]) != vault_root:
            return None
    except ValueError:
        return None
    return target_path


def _is_completable_note(title: str) -> bool:
    info = _note_index_entry(title)
    if not info:
        return False
    note_path = _note_path_from_index(info)
    if not note_path or not os.path.isfile(note_path):
        return False
    rel_path = os.path.relpath(note_path, VAULT_ROOT)
    rel_path = os.path.normcase(os.path.normpath(rel_path)).replace("/", "\\")
    if rel_path.startswith(("01_wiki\\life\\tasks\\", "01_wiki\\life\\shopping\\")):
        return True
    try:
        with open(note_path, "r", encoding="utf-8") as f:
            frontmatter = f.read(4096)
        return bool(re.search(
            r"(?m)^epistemic_status:\s*(?:Hypothesis\s*/\s*Opinion|Open Question)\s*$",
            frontmatter,
            flags=re.IGNORECASE,
        ))
    except OSError as e:
        write_log(f"[INDEX] Error checking completion status for {title}: {e}")
        return False


def _update_note_status_on_disk(title: str, new_status: str) -> bool:
    if new_status not in {"evergreen", "seedling", "archived", "completed"}:
        return False
    if not os.path.exists(INDEX_FILE):
        return False
    info = _note_index_entry(title)
    target_path = _note_path_from_index(info) if info else None

    if not target_path or not os.path.exists(target_path):
        return False

    with cross_process_vault_lock():
        try:
            with open(target_path, "r", encoding="utf-8") as f:
                content = f.read()
            pattern = r"^(status:\s*)[^\n]+"
            if re.search(pattern, content, flags=re.MULTILINE):
                updated = re.sub(pattern, rf"\g<1>{new_status}", content, count=1, flags=re.MULTILINE)
            else:
                if content.startswith("--- "):
                    parts = content.split("--- ", 2)
                    if len(parts) >= 3:
                        updated = f"--- {parts[1]}status: {new_status}\n--- {parts[2]}"
                    else:
                        updated = f"--- \nstatus: {new_status}\n--- \n{content}"
                else:
                    updated = f"--- \nstatus: {new_status}\n--- \n{content}"
            with open(target_path, "w", encoding="utf-8") as f:
                f.write(updated)
            write_log(f"[STATUS] Updated status of {title} to {new_status}")
            return True
        except Exception as e:
            write_log(f"[STATUS] Error updating status in {target_path}: {e}")
            return False


def _complete_task_note(title: str) -> bool:
    if not _is_completable_note(title):
        return False
    return _update_note_status_on_disk(title, "completed")


def _dispatch_complete_tasks(targets: List[Any], room_id: str, homeserver_url: str, access_token: str) -> None:
    completed = []
    missed = []
    seen = set()
    for item in targets:
        if isinstance(item, dict):
            title = item.get("target_note") or item.get("target") or item.get("title")
        else:
            title = item
        title = str(title or "").strip().strip("[]# ")
        if not title or title.lower() in seen:
            continue
        seen.add(title.lower())
        if _complete_task_note(title):
            completed.append(title)
        else:
            missed.append(title)

    if completed:
        reply = "Marked completed and kept these task notes: " + ", ".join(f"[[{title}]]" for title in completed) + "."
        if missed:
            reply += " I couldn't confirm these as task notes, so I left them unchanged: " + ", ".join(f"[[{title}]]" for title in missed) + "."
    else:
        reply = "I couldn't match those to task notes, so I left your vault unchanged."
    send_matrix_reply(homeserver_url, access_token, room_id, reply)

# -----------------------------------------------------------------------------
# Background Workers
# -----------------------------------------------------------------------------
def _bg_process_text_note(text: str, timestamp_str: str, staging_path: str, room_id: str, homeserver_url: str, access_token: str) -> None:
    update_runtime_state("working", "Reasoning about your Matrix message...")
    try:
        with llm_task_session("mx_text"):
            _bg_process_text_note_inner(text, timestamp_str, staging_path, room_id, homeserver_url, access_token)
    finally:
        update_runtime_state("listening", "Listening for Matrix messages")


def _bg_process_text_note_inner(text: str, timestamp_str: str, staging_path: str, room_id: str, homeserver_url: str, access_token: str) -> None:
    write_log(f"[BG_TEXT] Processing text note: '{text[:60]}...'")
    # Matrix sync records the inbound turn before this worker starts. Exclude that current
    # turn while passing the preceding user and assistant messages to the reasoning model.
    history = load_query_session().get("turns", [])
    history = [
        {"role": turn.get("role", "user"), "text": turn.get("text") or turn.get("content") or ""}
        for turn in history[-6:] if isinstance(turn, dict)
    ]
    if history and history[-1].get("role") == "user" and history[-1].get("text", "").strip() == text.strip():
        history = history[:-1]
    try:
        plan = orchestrate_conversational_turn(text, chat_history=history)
        if plan and plan.get("actions"):
            for act in plan.get("actions", []):
                dispatch_intent_routed_message(
                    act.get("type", "create_note"), act, room_id, homeserver_url, access_token,
                    staging_file=staging_path, timestamp_str=timestamp_str, raw_utterance=text
                )
            return
        if plan is not None and not plan.get("actions"):
            _purge_staging(staging_path)
            reply = (plan.get("conversational_reply") or "I’m here. What would you like to look up or save?").strip()
            send_matrix_reply(homeserver_url, access_token, room_id, reply)
            return
    except Exception as e:
        write_log(f"[BG_TEXT ERROR] Orchestrator exception: {e}")

    # If reasoning failed or returned invalid JSON, preserve the message and ask the user.
    try:
        _purge_staging(staging_path)
        send_matrix_reply(
            homeserver_url, access_token, room_id,
            "I’m not confident I understood that, so I haven’t changed your vault. Did you want me to save it, look something up, or just respond?",
        )
    except Exception as e:
        write_log(f"[BG_TEXT ERROR] Could not ask for intent clarification: {e}")

def _bg_process_voice(audio_path: str, timestamp_str: str, room_id: str, homeserver_url: str, access_token: str, event_id: Optional[str] = None) -> None:
    update_runtime_state("working", "Transcribing and reasoning about your voice message...")
    try:
        with llm_task_session("mx_voice"):
            _bg_process_voice_inner(audio_path, timestamp_str, room_id, homeserver_url, access_token, event_id=event_id)
    finally:
        update_runtime_state("listening", "Listening for Matrix messages")


def _bg_process_voice_inner(audio_path: str, timestamp_str: str, room_id: str, homeserver_url: str, access_token: str, event_id: Optional[str] = None) -> None:
    write_log(f"[BG_VOICE] Processing voice file: {audio_path}")
    cmd = [PYTHON_EXE, TRANSCRIBE_CLI, audio_path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, **hidden_subprocess_kwargs())
        transcript = res.stdout.strip()
    except Exception as e:
        write_log(f"[BG_VOICE ERROR] Whisper transcription error: {e}")
        transcript = ""

    if not transcript:
        write_log("[BG_VOICE] No speech recognized from audio memo.")
        send_matrix_reply(homeserver_url, access_token, room_id, "Could not transcribe audio memo.")
        _purge_staging(audio_path)
        return

    append_conversation_turn("user", transcript, event_id)
    write_log(f"[BG_VOICE] Transcribed: '{transcript}'")
    send_matrix_reply(homeserver_url, access_token, room_id, f"🎙️ Transcribed: \"{transcript}\"")

    # Burn-on-ingest: redact raw voice recording from Matrix now that transcript is posted
    if event_id:
        redact_matrix_event(homeserver_url, access_token, room_id, event_id, reason="Voice memo transcribed (burn-on-ingest)")

    # Route transcribed text through standard pipeline
    _bg_process_text_note(transcript, timestamp_str, audio_path, room_id, homeserver_url, access_token)

# -----------------------------------------------------------------------------
# Stealth Priority & Process Cleanup
# -----------------------------------------------------------------------------
def apply_stealth_priority():
    from vault_runtime import is_process_lasso_active
    if is_process_lasso_active():
        apply_zero_impact_isolation()
        write_log("[STEALTH] Skipped priority/affinity overrides; ProcessGovernor.exe is active.")
    elif apply_zero_impact_isolation():
        write_log("[STEALTH] IDLE, EcoQoS, IoPriorityVeryLow, and E-core affinity configured.")
    else:
        write_log("[STEALTH] Failed applying stealth priority.")

def prune_orphaned_listeners(keep_current: bool = True) -> int:
    my_pid = os.getpid()
    pruned = 0
    try:
        import psutil
        for p in psutil.process_iter(['pid', 'name']):
            try:
                pid = p.info.get('pid')
                if keep_current and pid == my_pid:
                    continue
                name = (p.info.get('name') or "").lower()
                if "python" not in name:
                    continue
                cmdline = " ".join(p.cmdline() or []).lower()
                if "matrix_listener.py" in cmdline:
                    try:
                        p.kill()
                        pruned += 1
                    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                        pass
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        return pruned
    except Exception as e:
        write_log(f"[PRUNE] Error pruning listeners: {e}")
        return 0

# -----------------------------------------------------------------------------
# Main Matrix Polling Loop
# -----------------------------------------------------------------------------
def run_matrix_listener():
    prune_log_file()
    apply_stealth_priority()
    write_pid_file("matrix_listener")
    pruned = prune_orphaned_listeners(keep_current=True)
    if pruned > 0:
        write_log(f"[INIT] Pruned {pruned} orphaned matrix_listener process(es).")

    config = load_config()
    if not config:
        write_log("[FATAL] matrix_config.json not found or invalid. Exiting.")
        sys.exit(1)

    homeserver_url = config.get("homeserver_url", "https://matrix-client.matrix.org").rstrip("/")
    access_token = config.get("access_token")
    allowed_user = config.get("allowed_user_id")
    bot_user_id = config.get("user_id")
    current_room_id = config.get("room_id")

    if not access_token or not allowed_user:
        write_log("[FATAL] Missing access_token or allowed_user_id in config. Exiting.")
        sys.exit(1)

    write_log(f"[INIT] Matrix listener initialized for {config.get('user_id')} with allowed_user={allowed_user}")

    session = requests.Session()
    headers = {"Authorization": f"Bearer {access_token}"}

    # Seed initial sync token to ignore historical messages
    since_token = None
    try:
        write_log("[SYNC] Performing initial sync to establish baseline timeline...")
        r = session.get(f"{homeserver_url}/_matrix/client/v3/sync?timeout=0", headers=headers, timeout=20)
        if r.status_code == 200:
            data = r.json()
            since_token = data.get("next_batch")
            write_log(f"[SYNC] Initial sync complete. Baseline token: {since_token[:15]}...")
            # Seed the conversation context from recent Element X messages without reprocessing them.
            for room_data in data.get("rooms", {}).get("join", {}).values():
                for evt in room_data.get("timeline", {}).get("events", []):
                    if evt.get("type") != "m.room.message":
                        continue
                    sender = evt.get("sender")
                    content = evt.get("content", {})
                    body = (content.get("body") or "").strip()
                    if content.get("msgtype") != "m.text" or not body:
                        continue
                    if sender == allowed_user:
                        append_conversation_turn("user", body, evt.get("event_id"))
                    elif sender == bot_user_id and not _is_transient_bot_message(body):
                        append_conversation_turn("assistant", body, evt.get("event_id"))
            # Check for any pending room invites
            invites = data.get("rooms", {}).get("invite", {})
            for inv_room_id, inv_info in invites.items():
                join_matrix_room(homeserver_url, access_token, inv_room_id, session=session)
        else:
            write_log(f"[SYNC ERROR] Initial sync status {r.status_code}: {r.text}")
    except Exception as e:
        write_log(f"[SYNC EXCEPTION] Initial sync failed: {e}")

    processed_event_ids = set()
    backoff_sec = 0

    while True:
        try:
            sync_url = f"{homeserver_url}/_matrix/client/v3/sync?timeout=30000"
            if since_token:
                sync_url += f"&since={since_token}"

            r = session.get(sync_url, headers=headers, timeout=45)
            if r.status_code != 200:
                backoff_sec = min(60, max(5, backoff_sec * 2)) if backoff_sec else 5
                write_log(f"[SYNC WARN] Sync returned {r.status_code}, backing off {backoff_sec}s...")
                time.sleep(backoff_sec)
                continue

            backoff_sec = 0
            sync_data = r.json()
            since_token = sync_data.get("next_batch", since_token)

            rooms_data = sync_data.get("rooms", {})

            # 1. Handle Room Invites from Allowed User
            invites = rooms_data.get("invite", {})
            for inv_room_id, inv_data in invites.items():
                # Inspect invite events
                events = inv_data.get("invite_state", {}).get("events", [])
                sender = next((e.get("sender") for e in events if e.get("sender") == allowed_user), None)
                if sender == allowed_user:
                    write_log(f"[INVITE] Received invite from {allowed_user} to room {inv_room_id}. Auto-joining...")
                    if join_matrix_room(homeserver_url, access_token, inv_room_id, session=session):
                        config["room_id"] = inv_room_id
                        save_config(config)
                        send_matrix_reply(homeserver_url, access_token, inv_room_id, "Vault Bot joined and ready!", session=session)

            # 2. Handle Timeline Events in Joined Rooms
            joined_rooms = rooms_data.get("join", {})
            for room_id, room_info in joined_rooms.items():
                events = room_info.get("timeline", {}).get("events", [])
                for evt in events:
                    evt_id = evt.get("event_id")
                    sender = evt.get("sender")
                    evt_type = evt.get("type")

                    if not evt_id or evt_id in processed_event_ids:
                        continue
                    processed_event_ids.add(evt_id)
                    if len(processed_event_ids) > 1000:
                        processed_event_ids.clear()

                    # Preserve the bot's own recent words so short replies can be understood in context.
                    if sender == bot_user_id and evt_type == "m.room.message":
                        bot_content = evt.get("content", {})
                        bot_body = (bot_content.get("body") or "").strip()
                        if bot_content.get("msgtype") == "m.text" and bot_body and not _is_transient_bot_message(bot_body):
                            append_conversation_turn("assistant", bot_body, evt_id)
                        continue

                    # Security boundary: Only accept commands from the configured user.
                    if sender != allowed_user:
                        continue

                    if evt_type == "m.room.message":
                        content = evt.get("content", {})
                        msgtype = content.get("msgtype")
                        timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")

                        # Case A: Plain Text Note / Command
                        if msgtype == "m.text":
                            body_text = content.get("body", "").strip()
                            if not body_text:
                                continue
                            append_conversation_turn("user", body_text, evt_id)
                            write_log(f"[MSG INTAKE] Received text from {sender}: {body_text[:60]}")

                            send_matrix_reply(homeserver_url, access_token, room_id, "💭 Working on that...", session=session)

                            staging_file = os.path.join(STAGING_DIR, f"matrix_note_{timestamp_str}.md")
                            with open(staging_file, "w", encoding="utf-8") as f:
                                f.write(body_text)

                            _enqueue_llm_work(
                                _bg_process_text_note,
                                body_text, timestamp_str, staging_file, room_id, homeserver_url, access_token
                            )

                        # Case B: Voice Memo or Audio Attachment
                        elif msgtype == "m.audio" or (msgtype == "m.file" and any(ext in content.get("body", "").lower() for ext in [".ogg", ".m4a", ".mp3", ".wav"])):
                            mxc_url = content.get("url")
                            if not mxc_url:
                                continue
                            filename = content.get("body", f"voice_{timestamp_str}.ogg")
                            ext = os.path.splitext(filename)[1].lower() or ".ogg"
                            staging_audio = os.path.join(STAGING_DIR, f"matrix_memo_{timestamp_str}{ext}")

                            write_log(f"[AUDIO INTAKE] Downloading audio from {mxc_url} to {staging_audio}")
                            send_matrix_reply(homeserver_url, access_token, room_id, "🎙️ Audio memo received, transcribing...", session=session)

                            if download_matrix_media(homeserver_url, access_token, mxc_url, staging_audio, session=session):
                                _enqueue_llm_work(
                                    _bg_process_voice,
                                    staging_audio, timestamp_str, room_id, homeserver_url, access_token, evt_id
                                )
                            else:
                                send_matrix_reply(homeserver_url, access_token, room_id, "Failed downloading audio memo from Matrix.", session=session)

        except requests.exceptions.RequestException as e:
            backoff_sec = min(60, max(5, backoff_sec * 2)) if backoff_sec else 5
            write_log(f"[SYNC ERROR] Network request error: {e}. Retrying in {backoff_sec}s...")
            time.sleep(backoff_sec)
        except Exception as e:
            backoff_sec = min(60, max(5, backoff_sec * 2)) if backoff_sec else 5
            write_log(f"[LOOP EXCEPTION] Unexpected error: {e}. Retrying in {backoff_sec}s...")
            time.sleep(backoff_sec)

if __name__ == "__main__":
    run_matrix_listener()
