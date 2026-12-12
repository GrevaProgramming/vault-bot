#!/usr/bin/env python3
"""
ingest_preprocessor.py

Multi-Modal, Zero-Token Deterministic Pre-Processor, Audio Transcriber, OCR Engine,
Flashcard Generator & Local Assembler for Obsidian Wiki Ingestion.

Capabilities:
  1. Multi-Modal Intake (Voice Memos & Images):
     - Audio (.m4a, .mp3, .wav, .aac): Local transcription via faster-whisper base.en (0 API tokens).
       Auto-titles from first spoken sentence or timestamp. Moves processed audio to _Archive/Audio/.
     - Images (.png, .jpg, .jpeg): Local OCR via pytesseract (with Windows Media OCR fallback).
       Extracts text & annotations. Moves processed image to _Archive/Images/.
  2. Spaced Repetition Flashcard Extraction (Active Recall):
     - Ingestion schema generates conceptual Q::A flashcards under '## Spaced Repetition Review'.
  3. Bloat Stripping (0 tokens):
     - Strips frontmatter, HTML, base64 images, tracking URLs, cookie notices.
     - Caps high-signal excerpt to first 800 words.
  4. Deterministic Deduplication & Matching (0 tokens):
     - Uses difflib.SequenceMatcher (>0.75 ratio) or aliases to match existing notes.
  5. Deterministic Folder Routing (0 tokens):
     - Keyword engine maps to Level 1 / Level 2 folders (strict max depth = 2).
  6. Candidate Link Pruning (0 tokens):
     - Returns top 10 relevant candidate note titles for the AI prompt.
  7. Local Post-Processing & Assembly (0 tokens):
     - Populates 99_Templates/Wiki_Topic.md, formats YAML frontmatter, updates Wiki_Board.md,
       and triggers canvas_layout_engine.py with zero LLM calls.
"""

import os
import re
import sys
import json
import difflib
import subprocess
import threading
import time
from datetime import date, datetime

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
from typing import Dict, List, Any, Optional, Tuple
import hashlib
import requests

from vault_runtime import STAGING_DIR, apply_zero_impact_isolation, hidden_subprocess_kwargs, set_thread_cap_env

VAULT_DIR = os.path.dirname(os.path.abspath(__file__))
INBOX_DIR = os.path.join(VAULT_DIR, "_Inbox")
WIKI_DIR = os.path.join(VAULT_DIR, "01_Wiki")
ARCHIVE_DIR = os.path.join(VAULT_DIR, "_Archive")
ARCHIVE_AUDIO_DIR = os.path.join(ARCHIVE_DIR, "Audio")
ARCHIVE_IMAGES_DIR = os.path.join(ARCHIVE_DIR, "Images")
ARCHIVE_TRASH_DIR = os.path.join(ARCHIVE_DIR, "Trash")
MATRIX_CONFIG_PATH = os.path.join(VAULT_DIR, "matrix_config.json")
TEMPLATE_FILE = os.path.join(VAULT_DIR, "99_Templates", "Wiki_Topic.md")
BOARD_FILE = os.path.join(VAULT_DIR, "00_Dashboard", "Wiki_Board.md")
CANVAS_FILE = os.path.join(VAULT_DIR, "00_Dashboard", "Wiki_System_Canvas.canvas")
INDEX_CACHE_PATH = os.path.join(VAULT_DIR, "vault_index.json")
LAYOUT_ENGINE = os.path.join(VAULT_DIR, "canvas_layout_engine.py")
WINDOWS_OCR_SCRIPT = os.path.join(VAULT_DIR, "windows_ocr.ps1")

AUDIO_EXTENSIONS = {".m4a", ".mp3", ".wav", ".aac", ".ogg"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}

# Thread-safe write lock for vault_index.json and Wiki_System_Canvas.canvas
VAULT_WRITE_LOCK = threading.Lock()

# Keyword routing dictionary (maps keywords to (Level 1, Level 2))
# Ordered by specificity so exact matches route accurately. Life rules first so
# personal errands are not swallowed by engineering keywords (e.g. "camera").
FOLDER_ROUTING_RULES = [
    (r"\b(pharmacy|saline|prescription|doctor|dentist|vitamin|gym|workout|traps|lats|delts?|deadlift|health|sick|cold medicine|nasal|knee)\b",
     ("Life", "Health")),
    (r"\b(buy|shopping|amazon|hangers?|boots?|pants|clothes|clothing|linen|shirt|jacket|store run|backpack|undershirt|oxiclean|stain\s*stick)\b",
     ("Life", "Shopping")),
    (r"\b(need to|remember to|pick up|to-?do|don'?t forget|errand|remind me to|membership\s+applications?|apply\s+for)\b",
     ("Life", "Tasks")),
    (r"\b(diary|journal|feeling|mood|personal note|today i)\b",
     ("Life", "Personal")),
    # Hardware / Power_Electronics: mosfet, gate, bridge, h-bridge, inverter, switching, buck, boost, driver, pwm
    (r"\b(mosfet|gate|gate driver|bridge|h-bridge|inverter|switching|buck|boost|driver|pwm|pulse width modulation|power electronics|voltage regulator|flyback|gan|sic)\b",
     ("Hardware", "Power_Electronics")),
    # Hardware / Motors_and_Actuators: bldc, motor, stepper, encoder, torque, rotor, stator, actuator, imu
    (r"\b(bldc|motor|motors|stepper|encoder|torque|rotor|stator|actuator|actuators|imu|accelerometer|gyroscope|brushless|servo)\b",
     ("Hardware", "Motors_and_Actuators")),
    # Systems / Embedded: microcontroller, stm32, esp32, register, gpio, uart, spi, i2c, timer, firmware, interrupt
    (r"\b(microcontroller|microcontrollers|mcu|stm32|esp32|arduino|register|registers|gpio|uart|spi|i2c|timer|timers|firmware|interrupt|interrupts|can bus|adc|dac|embedded|arm cortex|dma|rtos|direct memory access)\b",
     ("Systems", "Embedded")),
    # Computer_Vision / Object_Detection: yolo, opencv, camera, detection, bounding box, segmentation
    (r"\b(yolo|opencv|camera|detection|bounding box|segmentation|object detection|nms|darknet|vision transformer|iou|map)\b",
     ("Computer_Vision", "Object_Detection")),
    # Systems / AI_and_Benchmarks
    (r"\b(llm|transformer|quantization|gguf|ollama|benchmark|tokens/s|vram|tensor|latency|throughput|inference engine)\b",
     ("Systems", "AI_and_Benchmarks")),
    # Systems / Software_Architecture & Storage (storage allocation, compression, cleanup, deduplication, validation gate)
    (r"\b(storage\s*allocation|compress(ion)?|disk\s*space|cold\s*data|deduplicat|prun(ing)?|cleanup|validator|librarian|peer\s*review|database\s*schema|caching\s*layer)\b",
     ("Systems", "Embedded")),
]

FILLER_SENTENCE_PATTERNS = [
    r"^(?:that|the)?\s*(?:last|previous)\s*(?:voice\s*memo|memo|note|recording|one)\s+(?:was\s+not\s+meant\s+to\s+be\s+sent|was\s+a\s+mistake|was\s+an\s+accident|should\s+be\s+deleted).*$",
    r"^(?:you\s+can\s+delete\s+(?:that|the)\s+(?:one|memo|recording|note)|delete\s+(?:that|the)\s+(?:one|memo|recording|note)).*$",
    r"^(?:anyway|so|well|ok|okay)?[\s,:]*(?:on\s+to\s+this|back\s+to\s+this|moving\s+on|let\'?s\s+see|let\s+me\s+think).*$",
    r"^(?:i\s+wanted\s+to\s+say\s+that[\s,]*)*(?:oh[\s,]*)*i\s+forgot\s+what\s+i\s+was\s+going\s+to\s+say.*$",
    r"^(?:oh[\s,]*)+(?:yeah[\s,]*)*(?:that\'?s\s+right|i\s+remember).*$",
    r"^(?:so\s+yeah|yeah|so)[\s,]+that\'?s\s+(?:basically|pretty\s+much)?\s*it.*$",
    r"^(?:that\'?s\s+all|that\'?s\s+it|that\'?s\s+pretty\s+much\s+what\s+i\s+wanted\s+to\s+say).*$",
    r"^(?:so[\s,]+yeah[\s,]+|so[\s,]+)?that\'?s\s+(?:something\s+that\s+will\s+eventually\s+need\s+to\s+get\s+done|about\s+it).*$",
    r"^(?:uh[\s,]*|hey[\s,]*|so[\s,]*|well[\s,]*)*(?:i\s+was\s+just\s+walking|walking\s+back|thinking\s+about[\s,]*wait|wait[\s,]*what\s+was\s+it).*$",
    r"^(?:anyway[\s,]*|yeah[\s,]*|so[\s,]*)*(?:remind\s+me\s+to|check\s+the\s+scope|tomorrow\s+morning).*$",
    r"^(?:um[\s,]*|uh[\s,]*)*(?:that\'?s\s+pretty\s+much\s+it|that\'?s\s+basically\s+it|just\s+don\'?t\s+want\s+to\s+blow\s+up).*$"
]

from local_llm_engine import (
    DELETE_LAST_PATTERNS as VOICE_COMMAND_DELETE_PATTERNS,
    IGNORE_THIS_PATTERNS,
    classify_intent,
    is_life_note,
    normalize_note_mode,
    INTENT_CONFIDENCE_THRESHOLD,
    cross_process_vault_lock,
)


def extract_core_cargo(text: str) -> str:
    """Strips conversational containers, preamble, and meta-commentary to retain technical core cargo."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    cargo = []
    for s in sentences:
        s_clean = s.strip().rstrip(".!?")
        is_filler = False
        for pat in FILLER_SENTENCE_PATTERNS:
            if re.match(pat, s_clean, re.IGNORECASE):
                is_filler = True
                break
        if not is_filler and len(s_clean.split()) > 0:
            # Strip intra-sentence conversational lead-ins
            cleaned_s = re.sub(r"^(?:oh\s+yeah[\s,]*|yeah[\s,]*|so[\s,]*|well[\s,]*)+", "", s.strip(), flags=re.IGNORECASE).strip()
            # Capitalize first character if lowercase
            if cleaned_s and cleaned_s[0].islower():
                cleaned_s = cleaned_s[0].upper() + cleaned_s[1:]
            if cleaned_s:
                cargo.append(cleaned_s)

    result = " ".join(cargo).strip()
    return result if result else text.strip()


def derive_semantic_title(text: str) -> str:
    """Derives title strictly from technical cargo/thesis rather than opening words."""
    clean = text.lower()
    patterns = [
        # Explicit domain architectures
        (r"\b(gate\s*ringing|high-side\s*(?:mosfet)?|parasitic\s*inductance|bootstrap\s*trace|kelvin[\s-]connected|damping\s*resistor|snubber)\b",
         "High-Side MOSFET Gate Ringing Suppression"),
        (r"\b(quadrature\s*encoder|qei|optical\s*encoder)\b",
         "Quadrature Encoder Interface Architecture"),
        (r"\b(second\s*test|second\s*try)\b",
         "Automated Voice Intake Pipeline Testing"),
        (r"\b(test\s*voice\s*memo|voice\s*memo\s*to\s*the\s*vault|test\s*image)\b",
         "Automated Vault Voice & Intake Verification"),
        (r"\b(compress(ion)?|storage\s+allocation|disk\s+space|cleanup|prun(ing)?|deduplicat(ion)?)\b",
         "Automated Vault Data Compression & Cleanup"),
        (r"\b(validator|librarian|peer\s*review|data\s+valid(ity)?)\b",
         "Project Engineer Librarian & Validation Gate"),
        (r"\b(build\s+off\s+other\s+projects|github\s+research|open\s*source\s+research)\b",
         "Automated Open-Source Project Research & Synthesis"),
        (r"\b(foc|field[\s-]oriented\s+control)\b", "Field-Oriented Control"),
        (r"\b(pwm|pulse\s+width\s+modulation)\b", "Pulse Width Modulation"),
        (r"\b(bldc|brushless\s+dc)\b", "Brushless DC Motors"),
        (r"\b(yolo|object\s+detection)\b", "YOLO Real-Time Object Detection"),
        (r"\b(microcontroller|stm32|esp32)\b", "Microcontroller Architecture"),
        (r"\b(h-bridge|gate\s+driver|mosfet)\b", "H-Bridge Gate Driver Circuitry"),
        (r"\b(dma|direct\s+memory\s+access)\b", "Direct Memory Access Architecture"),
        (r"\b(imu|inertial\s+measurement|gyroscope|accelerometer)\b", "Inertial Measurement Units"),
    ]
    for pat, title in patterns:
        if re.search(pat, clean):
            return title

    # Strip leading conversational filler phrases before keyword extraction
    stripped = re.sub(
        r"^(?:(?:ok(?:ay)?|so|well|actually|tomorrow|today|later|maybe|just|remember(?:\s+to)?|"
        r"note\s+to\s+self|matrix\s+note(?:\s+\d+)*|"
        r"i(?:'m|'ll|'ve|\s+am|\s+will|\s+need\s+to|\s+want\s+to|\s+going\s+to|\s+was\s+thinking|\s+wanted\s+to|\s+should|\s+could)?|"
        r"need\s+to|want\s+to|going\s+to|get\s+the|get\s+some|get\s+a|seems\s+(?:like)?)\b[\s,:-]*)+",
        "",
        text.strip(),
        flags=re.IGNORECASE,
    )
    candidate_text = stripped or text

    # Extract dominant non-stopword keywords (allow 3+ char nouns/acronyms after stopword filtering)
    stop = {
        "the", "and", "for", "are", "but", "not", "you", "all", "can", "had", "her", "was", "one", "our", "out",
        "this", "that", "there", "these", "those", "have", "with", "from", "system", "some", "sort", "need", "want",
        "going", "tags", "wiki", "topic", "just", "maybe", "okay", "well", "actually", "tomorrow", "today", "later",
        "remember", "wonder", "seems", "like", "very", "much", "many", "more", "most", "least", "start", "able",
        "should", "would", "could", "might", "also", "when", "what", "where", "which", "into", "about", "around",
        "stuff", "thing", "things", "make", "made", "take", "took", "get", "got", "getting", "know", "think",
        "thought", "note", "memo", "matrix", "quite", "really", "then", "than", "been", "being", "will",
        "your", "they", "them", "their", "she", "him", "his", "its", "here", "such", "only", "even", "back"
    }
    words = [
        w for w in re.findall(r"\b[A-Za-z0-9-]{3,}\b", candidate_text)
        if w.lower() not in stop and not re.fullmatch(r"20\d{6}|\d{6,}", w)
    ]
    if words:
        return " ".join(words[:min(5, len(words))]).title()
    return "General Note"


_TITLE_BLACKLIST_PATTERNS = [
    r"\bthis is\b", r"\bthat last\b", r"\bthe last\b", r"\banyway\b",
    r"\bso yeah\b", r"\bnote to self\b", r"\bi wanted to\b",
    r"\b(?:voice\s*)?memo(?:\s*\d+)?\b",
    r"^(?:matrix|voice)\s*(?:note|memo)\b",
    r"\b20\d{6}(?:\s+\d{6})?\b",
    r"\buntitled(?:\s*topic)?\b", r"\bokay so\b", r"\bso i was\b",
    r"\bi was thinking\b", r"\bi need to\b", r"\bi want to\b", r"\bi(?:'m| am) going to\b",
]
_BANNED_TITLE_STARTERS = {
    "the", "a", "an", "this", "that", "just", "maybe", "okay", "so", "well",
    "i", "im", "ill", "ive", "need", "want", "going", "seems", "tomorrow",
    "today", "actually", "remember", "wonder", "matrix", "voice",
}


def is_flawed_title(title: str) -> bool:
    """Returns True if a title is generic, timestamped, or conversational filler."""
    t_lower = (title or "").strip().lower()
    if not t_lower:
        return True
    first_word = re.sub(r"[^a-z0-9]", "", (t_lower.split()[0] if t_lower.split() else ""))
    return (
        any(re.search(pat, t_lower) for pat in _TITLE_BLACKLIST_PATTERNS)
        or (first_word in _BANNED_TITLE_STARTERS)
        or (len(t_lower.split()) <= 2 and t_lower.startswith("test"))
    )


def detect_note_mode(title: str, text: str) -> str:
    """Detects note mode: Engineering Study / Technical Fact, System / Architecture Requirement, Bench Log / Observation, Personal, or Task."""
    combined = f"{title} {text}".lower()

    # 1. Life / Task / Personal
    l1_rule, l2_rule = route_folder(title, text)
    if l1_rule == "Life":
        if l2_rule in ("Tasks", "Shopping"):
            return "Task"
        return "Personal"

    task_patterns = [
        r"\b(need\s+to\s+(?:buy|get|go|pick\s+up|remember|apply|start)|remember\s+to|pick\s+up|to-?do|don'?t\s+forget|errand|shopping|pharmacy)\b"
    ]
    if any(re.search(p, combined) for p in task_patterns):
        return "Task"

    personal_patterns = [
        r"\b(gym|workout|traps|lats|delts?|hiking\s+boots?|hangers?|linen\s+pants|backpack|undershirt|clothing|clothes|diary|journal|personal\s+help|knee)\b"
    ]
    if any(re.search(p, combined) for p in personal_patterns):
        return "Personal"

    # 2. Bench Log / Observation
    bench_patterns = [
        r"\b(bench\s*log|lab\s*readings?|measurements?|oscilloscope|pin\s*voltage|measured\s+\d+|draws?\s+\d+\s*(?:ma|a|v|mv)|waveform|sensor\s*data)\b",
        r"\b(\d+\.?\d*\s*(?:khz|mhz|ghz|v|mv|ma|a|rpm|deg|celsius))\b"
    ]
    if any(re.search(p, combined) for p in bench_patterns) and any(w in combined for w in ["tested", "measured", "reading", "logged"]):
        return "Bench Log / Observation"

    # 3. System / Architecture Requirement
    req_patterns = [
        r"\b(requirement|storage\s*allocation|compress|cleanup|pruning|deduplicat|feature|architecture|project\s*engineer|validator|librarian|pipeline|database|workflow|trade-offs?|design\s*idea|down\s*the\s*road|capability|build\s*off)\b",
        r"\b(going\s+to\s+need|should\s+have\s+the\s+capability|system\s+will\s+need|need\s+a\s+way\s+to|eventually\s+going\s+to\s+need)\b"
    ]
    if any(re.search(p, combined) for p in req_patterns):
        return "System / Architecture Requirement"

    # 4. Default to Engineering Study / Technical Fact
    return "Engineering Study / Technical Fact"


def handle_voice_commands(raw_transcript: str) -> Optional[str]:
    """Detects explicit voice instructions to delete/ignore prior memos and removes/archives them."""
    clean_lower = raw_transcript.lower()
    is_cmd = any(re.search(p, clean_lower) for p in VOICE_COMMAND_DELETE_PATTERNS)
    if not is_cmd:
        return None

    print("[VOICE COMMAND] Operational instruction detected in voice transcript: Delete previous memo.")
    now = datetime.now().timestamp()
    trash_dir = ARCHIVE_TRASH_DIR
    os.makedirs(trash_dir, exist_ok=True)

    # Search 01_Wiki for notes created in the last 20 minutes (or immediately preceding)
    recent_notes = []
    if os.path.exists(WIKI_DIR):
        for root, _, files in os.walk(WIKI_DIR):
            for f in files:
                if f.endswith(".md"):
                    fp = os.path.join(root, f)
                    mt = os.path.getmtime(fp)
                    # Exclude our self if already existing
                    if (now - mt) < 1800:  # Within 30 minutes
                        recent_notes.append((fp, f, mt))

    recent_notes.sort(key=lambda x: x[2], reverse=True)
    if recent_notes:
        target_fp, target_f, target_mt = recent_notes[0]
        dest_trash = os.path.join(trash_dir, target_f)
        try:
            os.replace(target_fp, dest_trash)
            print(f"[VOICE COMMAND SUCCESS] Moved previous note '{target_f}' to {dest_trash}")

            # Notify Matrix
            if os.path.exists(MATRIX_CONFIG_PATH):
                try:
                    with open(MATRIX_CONFIG_PATH, "r", encoding="utf-8") as f:
                        mx_config = json.load(f)
                    homeserver = mx_config.get("homeserver_url", "https://matrix-client.matrix.org").rstrip("/")
                    access_token = mx_config.get("access_token")
                    room_id = mx_config.get("room_id")
                    if access_token and room_id:
                        import uuid
                        txn_id = f"m{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
                        url = f"{homeserver}/_matrix/client/v3/rooms/{room_id}/send/m.room.message/{txn_id}"
                        headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
                        msg = f"🗑️ Deleted previous memo [[{os.path.splitext(target_f)[0]}]] per your instruction."
                        requests.put(url, headers=headers, json={"msgtype": "m.text", "body": msg}, timeout=15)
                except Exception as e:
                    print(f"Warning: could not notify Matrix of voice command: {e}")

            return target_f
        except Exception as e:
            print(f"Warning: could not move superseded note to trash: {e}")

    return None

_whisper_model = None

def patch_faster_whisper_audio():
    """Patches av.open to gracefully handle metadata_errors keyword across all PyAV versions."""
    import av
    orig_open = av.open
    def safe_av_open(*args, **kwargs):
        kwargs.pop("metadata_errors", None)
        return orig_open(*args, **kwargs)
    av.open = safe_av_open


def get_whisper_model():
    """Lazily loads faster-whisper base.en model with capped E-core threads."""
    global _whisper_model
    if _whisper_model is None:
        set_thread_cap_env(2)
        patch_faster_whisper_audio()
        from faster_whisper import WhisperModel
        print("[WHISPER] Initializing faster-whisper (base.en)...")
        _whisper_model = WhisperModel("base.en", device="cpu", compute_type="int8", cpu_threads=2)
    return _whisper_model


def transcribe_audio_file(audio_path: str) -> Tuple[str, str]:
    """Transcribes an audio file locally via _Tools/transcribe_cli.py subprocess."""
    CLI_PATH = os.path.join(VAULT_DIR, "_Tools", "transcribe_cli.py")
    PYTHON_EXE = sys.executable
    if PYTHON_EXE.lower().endswith("python.exe"):
        candidate = os.path.join(os.path.dirname(PYTHON_EXE), "pythonw.exe")
        if os.path.exists(candidate):
            PYTHON_EXE = candidate

    try:
        result = subprocess.run(
            [PYTHON_EXE, CLI_PATH, str(audio_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            **hidden_subprocess_kwargs(),
        )
        if result.returncode != 0:
            raise RuntimeError(f"Transcription failed: {result.stderr.strip()}")
    except subprocess.TimeoutExpired as exc:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(exc.pid)], capture_output=True, **hidden_subprocess_kwargs())
        raise RuntimeError("Transcription worker timed out and was killed.") from exc

    transcript = result.stdout.strip()
    if not transcript:
        return "Voice Memo Ambient Noise", ""

    # Derive title from transcript content
    cargo = extract_core_cargo(transcript)
    title = derive_semantic_title(cargo)
    return title, transcript


def extract_image_text(image_path: str) -> Tuple[str, str]:
    """Extracts text from an image using pytesseract or Windows Media OCR fallback."""
    print(f"[OCR] Processing image: {os.path.basename(image_path)}...")
    extracted_text = ""

    # Attempt pytesseract first
    try:
        import pytesseract
        from PIL import Image
        img = Image.open(image_path)
        extracted_text = pytesseract.image_to_string(img).strip()
    except Exception as e:
        extracted_text = ""

    # Windows Media OCR fallback
    if not extracted_text and os.path.exists(WINDOWS_OCR_SCRIPT):
        try:
            cmd = ["powershell", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", WINDOWS_OCR_SCRIPT, "-ImagePath", image_path]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, **hidden_subprocess_kwargs())
            extracted_text = res.stdout.strip()
        except Exception as e:
            print(f"Warning: Windows OCR failed: {e}")

    if not extracted_text:
        extracted_text = f"Visual capture diagram from {os.path.basename(image_path)}."

    base_name = os.path.splitext(os.path.basename(image_path))[0]
    clean_base = re.sub(r"^\d{4}-\d{2}-\d{2}[_-]?", "", base_name).replace("_", " ").strip()

    is_generic_name = (
        len(clean_base) < 4 or
        clean_base.lower() in ["image", "screenshot", "diagram", "scan", "capture", "photo"] or
        bool(re.match(r"^[\d\s\-_]+$", clean_base))
    )

    if is_generic_name and extracted_text:
        words = re.findall(r"\b[A-Za-z0-9-]+\b", extracted_text)
        if words:
            selected_words = words[:min(7, len(words))]
            title = " ".join(selected_words).title()
        else:
            title = "Visual Diagram Note"
    else:
        title = clean_base.title() if clean_base else "Visual Diagram Note"

    return title, extracted_text


def clean_text_bloat(text: str) -> str:
    """Strips frontmatter, headers, HTML tags, images, base64 strings, tracking URLs, and web boilerplate."""
    text = re.sub(r"(?s)^---\s*[\r\n]+.*?[\r\n]+---\s*", "", text)
    text = re.sub(r"(?m)^>\s*IntentHint:[^\r\n]*\r?\n?", "", text)
    text = re.sub(r"data:image\/[a-zA-Z]+;base64,[A-Za-z0-9+/=]+", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^\)]+\)", "", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[?&]utm_[a-zA-Z_0-9]+=[^&\s)]+", "", text)
    boilerplate_patterns = [
        r"(?i)(cookie policy|accept cookies|cookie banner|privacy policy|terms of service|all rights reserved|click here to subscribe).*",
        r"(?i)(share this article|follow us on|sign up for newsletter|advertisement).*"
    ]
    for pat in boilerplate_patterns:
        text = re.sub(pat, "", text)
    text = re.sub(r"(?m)^#+\s+[^\r\n]+", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def extract_title(file_path: str, raw_text: str) -> str:
    """Extracts high-signal title from filename or top header; checks against conversational blacklist."""
    base_name = os.path.splitext(os.path.basename(file_path))[0]
    clean_base = re.sub(r"^\d{4}-\d{2}-\d{2}[_-]?", "", base_name)
    clean_base = clean_base.replace("_", " ").strip()

    title = clean_base or "Untitled Topic"
    h1_match = re.search(r"^#\s+([^\r\n]+)", raw_text, re.MULTILINE)
    if h1_match:
        h1_text = h1_match.group(1).strip()
        title = h1_text

    # Title Sanity Check: if header contains conversational/generic markers, derive semantic title
    if (
        is_flawed_title(title)
        or clean_base.lower() in ["index", "article", "clip", "source", "test", "untitled topic", "matrix note"]
    ):
        cargo = extract_core_cargo(raw_text)
        return derive_semantic_title(cargo or raw_text)

    return title


def cap_word_count(text: str, max_words: int = 1200) -> str:
    """Smart Buffer: Raises input ceiling to 1,200 words (covering 8-10 mins of continuous audio).

    If text exceeds 1,200 words, prioritizes the beginning (context: first 1,000 words)
    and the final 200 words (conclusions/next steps) rather than blindly truncating the end.
    """
    words = text.split()
    if len(words) <= max_words:
        return text

    head_count = max_words - 200
    head_part = " ".join(words[:head_count])
    tail_part = " ".join(words[-200:])
    return f"{head_part}\n\n... [intermediate context summarized across long recording] ...\n\n{tail_part}"


def scan_vault_notes() -> Dict[str, Dict[str, Any]]:
    """O(1) cached note lookup: reads from vault_index.json if present; falls back to single-pass walk and caches."""
    if os.path.exists(INDEX_CACHE_PATH):
        try:
            with open(INDEX_CACHE_PATH, "r", encoding="utf-8") as f:
                cached = json.load(f)
                if isinstance(cached, dict) and cached:
                    return cached
        except Exception:
            pass

    notes = {}
    if not os.path.exists(WIKI_DIR):
        return notes
    for root, _, files in os.walk(WIKI_DIR):
        for f in files:
            if f.endswith(".md"):
                full_path = os.path.join(root, f)
                title = os.path.splitext(f)[0]
                rel_path = os.path.relpath(full_path, VAULT_DIR).replace("\\", "/")
                notes[title] = {
                    "title": title,
                    "full_path": full_path,
                    "rel_path": rel_path
                }

    try:
        with cross_process_vault_lock(timeout=10.0):
            with open(INDEX_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(notes, f, indent=2)
    except Exception:
        pass

    return notes


def update_cached_index_note(title: str, full_path: str) -> None:
    """O(1) incremental update to vault_index.json for newly created/renamed note."""
    notes = scan_vault_notes()
    rel_path = os.path.relpath(full_path, VAULT_DIR).replace("\\", "/")
    notes[title] = {
        "title": title,
        "full_path": full_path,
        "rel_path": rel_path
    }
    try:
        with cross_process_vault_lock(timeout=10.0):
            with open(INDEX_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(notes, f, indent=2)
    except Exception:
        pass


def extract_content_keywords(text: str, max_keywords: int = 5) -> List[str]:
    """Extracts top technical keywords from transcript or text by filtering stopwords."""
    stop_words = {
        "the", "a", "an", "is", "and", "or", "to", "in", "of", "for", "with", "on", "at", "by", "from",
        "up", "about", "into", "over", "after", "this", "that", "there", "here", "what", "which", "how",
        "when", "where", "why", "who", "all", "any", "both", "each", "few", "more", "most", "other",
        "some", "such", "no", "nor", "not", "only", "own", "same", "so", "than", "too", "very", "can",
        "will", "just", "don", "should", "now", "voice", "memo", "note", "recording", "audio", "test",
        "vault", "think", "maybe", "like", "need", "well", "also", "would", "could", "have", "been"
    }
    words = re.findall(r"\b[a-zA-Z]{3,}\b", text.lower())
    freq = {}
    for w in words:
        if w not in stop_words:
            freq[w] = freq.get(w, 0) + 1
    sorted_words = sorted(freq.items(), key=lambda x: x[1], reverse=True)
    return [w for w, _ in sorted_words[:max_keywords]]


def find_similar_note(title: str, text: str, existing_notes: Dict[str, Dict[str, Any]], threshold: float = 0.75) -> Optional[Dict[str, Any]]:
    """Finds matching notes by normalizing case/punctuation and cross-matching transcript content."""
    norm_title = re.sub(r"[^a-z0-9]", "", title.lower())

    aliases = {
        "pwm": "Pulse Width Modulation",
        "pulse width modulation": "Pulse Width Modulation",
        "bldc": "Brushless DC Motors",
        "brushless dc": "Brushless DC Motors",
        "foc": "Field-Oriented Control",
        "field oriented control": "Field-Oriented Control",
        "imu": "Inertial Measurement Units",
        "mcu": "Microcontrollers",
        "microcontroller": "Microcontrollers",
        "microcontrollers": "Microcontrollers",
        "yolo": "YOLO Real-Time Object Detection",
        "local llm": "Local LLM Performance Benchmarks",
        "dma": "Direct Memory Access",
        "direct memory access": "Direct Memory Access"
    }

    if norm_title in aliases and aliases[norm_title] in existing_notes:
        return existing_notes[aliases[norm_title]]

    # 1. Exact or Fuzzy Title match (with punctuation and casing stripped)
    best_match = None
    best_ratio = 0.0

    for note_title, meta in existing_notes.items():
        norm_existing = re.sub(r"[^a-z0-9]", "", note_title.lower())
        if norm_title and norm_title == norm_existing:
            return meta

        ratio = difflib.SequenceMatcher(None, norm_title, norm_existing).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_match = meta

    if best_ratio >= threshold:
        return best_match

    # 2. Cross-Match Transcript & Keywords against Note Content, Headings & Aliases
    top_keywords = extract_content_keywords(f"{title} {text}", max_keywords=5)
    if top_keywords:
        for note_title, meta in existing_notes.items():
            full_path = meta.get("full_path")
            if not full_path or not os.path.exists(full_path):
                continue
            try:
                with open(full_path, "r", encoding="utf-8", errors="replace") as fh:
                    note_content = fh.read().lower()
            except Exception:
                continue

            # Check overlap between top keywords and note title, headings, and aliases
            overlap_count = 0
            for kw in top_keywords:
                # Direct presence in title or content
                if kw in note_title.lower() or f"# {kw}" in note_content or f"## {kw}" in note_content or f"[[{kw}" in note_content:
                    overlap_count += 1
                elif f" {kw} " in note_content:
                    overlap_count += 0.5

            if overlap_count >= 2.0:
                print(f"[NOTE MATCHER] Cross-matched transcript keywords {top_keywords} with existing note [[{note_title}]] (overlap={overlap_count}).")
                return meta

    return None


def route_folder(title: str, text: str) -> Tuple[str, str]:
    """Deterministically routes content to Level 1 / Level 2 folders based on content text and title."""
    # Prioritize body text (e.g. transcript or document body), then title
    combined = f"{text} {title}".lower()
    for pattern, (l1, l2) in FOLDER_ROUTING_RULES:
        if re.search(pattern, combined):
            return l1, l2
    return "Reference", "General"


def prune_candidate_links(text: str, existing_notes: Dict[str, Dict[str, Any]], max_candidates: int = 5, life_note: bool = False) -> List[str]:
    """Finds top candidate note titles mentioned or scored in the clip (hard-capped at 5)."""
    lower_text = text.lower()
    scored_candidates = []

    for note_title in existing_notes.keys():
        t_lower = note_title.lower()
        score = 0
        if t_lower in lower_text:
            score += 10
        for w in t_lower.split():
            if len(w) > 3 and w in lower_text:
                score += 2
        if score > 0:
            scored_candidates.append((score, note_title))

    scored_candidates.sort(key=lambda x: x[0], reverse=True)
    candidates = [item[1] for item in scored_candidates[:max_candidates]]

    if not life_note:
        fallback_cores = ["Microcontrollers", "Pulse Width Modulation", "Brushless DC Motors"]
        for c in fallback_cores:
            if c in existing_notes and c not in candidates and len(candidates) < max_candidates:
                candidates.append(c)

    return candidates[:max_candidates]


def extract_intent_hint(raw_text: str) -> Optional[Dict[str, Any]]:
    """Extracts pre-classified intent JSON when present."""
    m = re.search(r"^>\s*IntentHint:\s*(\{[^\r\n]+\})", raw_text, re.MULTILINE)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            pass
    return None


def prepare_ai_payload(file_path: str) -> Dict[str, Any]:
    """Builds lean AI input payload (0 tokens wasted, capped text), handling text, audio, and images."""
    ext = os.path.splitext(file_path)[1].lower()
    is_audio = ext in AUDIO_EXTENSIONS
    is_image = ext in IMAGE_EXTENSIONS

    if is_audio:
        title, raw_text = transcribe_audio_file(file_path)
    elif is_image:
        title, raw_text = extract_image_text(file_path)
    else:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            raw_text = f.read()
        title = extract_title(file_path, raw_text)

    intent_hint = extract_intent_hint(raw_text) if not (is_audio or is_image) else None
    cleaned = clean_text_bloat(raw_text)
    if is_audio and not raw_text:
        cleaned = ""
    elif not is_audio and not is_image:
        raw_text = cleaned

    # Strip conversational noise and false starts for speech / text
    cargo = extract_core_cargo(cleaned)
    excerpt = cap_word_count(cargo, max_words=1200)

    # Check for operational actions BEFORE any note assembly
    is_action_skip = False
    action_type = "none"
    if not is_image and (raw_text or cargo):
        utterance = raw_text or cargo
        if handle_voice_commands(utterance):
            is_action_skip = True
            action_type = "delete_last"
        elif any(re.search(p, utterance.lower()) for p in IGNORE_THIS_PATTERNS):
            is_action_skip = True
            action_type = "ignore_this"
        elif intent_hint is None:
            intent_info = classify_intent(utterance)
            if intent_info.get("intent") == "action":
                action_type = intent_info.get("action", "ignore_this")
                if action_type == "delete_last":
                    handle_voice_commands("please delete the last note")
                is_action_skip = True
            else:
                intent_hint = intent_info

    # Route folder & detect note mode (Classifier topic_l1/l2 wins when confidence >= 0.6)
    l1, l2 = route_folder(title, cargo)
    note_mode = detect_note_mode(title, cargo)

    if intent_hint and float(intent_hint.get("confidence", 0.0)) >= INTENT_CONFIDENCE_THRESHOLD:
        hint_l1 = intent_hint.get("topic_l1")
        hint_l2 = intent_hint.get("topic_l2")
        hint_mode = intent_hint.get("note_mode")
        if hint_l1 and hint_l1 != "Reference":
            l1 = hint_l1
            if hint_l2 and hint_l2 != "General":
                l2 = hint_l2
            elif l1 == "Life" and l2 == "General":
                # Pick specific Life L2 from rules if possible, else Personal
                r_l1, r_l2 = route_folder(title, cargo)
                l2 = r_l2 if r_l1 == "Life" else ("Tasks" if normalize_note_mode(hint_mode) == "Task" else "Personal")
        if hint_mode:
            norm_m = normalize_note_mode(hint_mode)
            if norm_m in ("Personal", "Task") or l1 == "Life":
                note_mode = norm_m

    life_flag = is_life_note(l1, note_mode)

    # Check for short note / micro-thought zero-token bypass (< 30 words)
    words_count = len(re.findall(r"\b\w+\b", cargo or cleaned or raw_text))
    is_short_note = (words_count < 30)

    # Check for low-signal / OCR failure bypass
    is_low_signal_ocr = False
    if is_image:
        alphanumeric_chars = len(re.findall(r"[a-zA-Z0-9]", raw_text))
        if alphanumeric_chars < 20:
            is_low_signal_ocr = True

    # If short note or generic/flawed title, derive semantic title from core cargo
    if is_short_note and (is_audio or is_flawed_title(title)):
        title = derive_semantic_title(cargo or raw_text)

    existing_notes = scan_vault_notes()
    similar = find_similar_note(title, cargo, existing_notes, threshold=0.75) if not life_flag else None
    candidate_links = prune_candidate_links(cargo, existing_notes, max_candidates=5, life_note=life_flag)

    payload = {
        "source_file": file_path,
        "is_audio": is_audio,
        "is_image": is_image,
        "is_short_note": is_short_note,
        "is_low_signal_ocr": is_low_signal_ocr,
        "is_action_skip": is_action_skip,
        "action_type": action_type,
        "is_life_note": life_flag,
        "note_mode": note_mode,
        "word_count": words_count,
        "title": title,
        "raw_text": raw_text,
        "cargo_text": cargo,
        "is_update": similar is not None,
        "update_target": similar["full_path"] if similar else None,
        "target_level1": l1,
        "target_level2": l2,
        "target_dir": os.path.join(WIKI_DIR, l1, l2),
        "target_file": similar["full_path"] if similar else os.path.join(WIKI_DIR, l1, l2, f"{title}.md"),
        "candidate_wikilinks": candidate_links,
        "sanitized_excerpt": excerpt
    }
    return payload


def generate_local_flashcards(title: str, summary: str, principles: List[str]) -> List[Dict[str, str]]:
    """Generates 1-2 active recall spaced repetition flashcards deterministically."""
    flashcards = []
    if summary and len(summary.split()) > 4:
        flashcards.append({
            "q": f"What is the primary function and definition of {title}?",
            "a": summary
        })
    if principles and len(principles) > 0:
        first_mech = principles[0].rstrip(".")
        flashcards.append({
            "q": f"How does {title} operate at a mechanism level?",
            "a": f"{first_mech}."
        })
    return flashcards


def derive_epistemic_status_and_rationale(text: str, is_audio: bool, is_image: bool) -> Tuple[str, str]:
    """Analyzes intent and linguistic modality to classify epistemic status and extract personal context/rationale."""
    clean = text.lower()

    # Rule 1: Hypothesis / Opinion if containing: think, maybe, guess, theory, could, might
    if any(h in clean for h in ["think", "maybe", "guess", "theory", "could", "might", "opinion", "hunch", "seems like", "perhaps", "speculate"]):
        status = "Hypothesis / Opinion"
    # Rule 2: Verified Conclusion if containing: tested, measured, confirmed, verified, works, solved
    elif any(v in clean for v in ["tested", "measured", "confirmed", "verified", "works", "solved", "proven", "benchmark shows", "works reliably", "concluded"]):
        status = "Verified Conclusion"
    # Rule 3: Open Question if containing: ?, wondering, why, how to, figure out
    elif any(q in clean for q in ["?", "wondering", "why", "how to", "figure out", "how does", "what if", "should we", "trade-off", "tradeoff", "unresolved", "not sure"]):
        status = "Open Question"
    # Rule 4: Fleeting Thought (off-the-cuff remarks, brain-dumps, unrefined ideas)
    elif any(f in clean for f in ["quick thought", "brain dump", "idea:", "just thinking", "random idea", "fleeting", "note to self", "reminder to", "hey remember"]):
        status = "Fleeting Thought"
    # Rule 5: Observation (raw sensory data, lab readings, measurements, field notes, default)
    else:
        status = "Observation"

    # Derive personal context & rationale
    rationale = ""
    # Look for self-referential or motivational statements
    reasoning_matches = re.findall(r"(?:because|since|so that|in order to|i want to|i need to|reason being|trying to|context:)\s+([^\r\n.]+)", text, re.IGNORECASE)
    if reasoning_matches:
        rationale = f"Recorded to address: {reasoning_matches[0].strip()}."
    elif is_audio:
        # Full unedited spoken voice capture context (never truncated)
        rationale = f"Spoken voice capture: {text.strip()}" if text.strip() else "Captured via mobile voice intake."
    elif is_image:
        rationale = "Captured visual diagram or hardware schematic for reference."
    else:
        rationale = "Web clip or research note captured for technical reference."

    return status, rationale


def check_idea_collision(new_title: str, new_text: str, candidate_notes: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[Dict[str, str]]:
    """Proposal-only idea collision detector: checks for trade-offs or conflicting conclusions strictly against the 1-hop neighborhood.

    Limits collision audits strictly to the 1-hop candidate notes rather than crawling the full vault.
    """
    clean_new = new_text.lower()
    if candidate_notes is None:
        candidate_notes = scan_vault_notes()

    # Heuristics for direct engineering tradeoffs
    tradeoffs = [
        # (pattern in new text, keyword to find conflicting note, tension description, proposed synthesis)
        (r"\b(high(er)?\s+(pwm|switching|frequency))\b",
         "pwm frequency",
         "Higher switching frequency reduces audible coil whine and ripple but sharply increases MOSFET switching losses and thermal dissipation.",
         "Verify whether switching losses at this frequency require active heatsinking or a gate driver with faster slew rate."),
        (r"\b(low(er)?\s+(gate\s+resistor|rg))\b",
         "gate driver",
         "Lower gate resistance increases turn-on speed but causes severe voltage ringing and EMI spikes across parasitic inductances.",
         "Consider damping gate ringing with a series ferrite bead or split turn-on/turn-off diodes."),
        (r"\b(high(er)?\s+(gate\s+resistance|rg))\b",
         "gate driver",
         "Higher gate resistance smooths switching transitions and lowers EMI but increases switching losses and thermal load during Miller plateau traversal.",
         "Evaluate thermal dissipation in the switching devices to confirm junction temperature remains within safe operating area."),
        (r"\b(sensorless|back-emf|sliding mode)\b",
         "field-oriented control",
         "Sensorless FOC struggles at zero and ultra-low RPM due to weak back-EMF amplitude compared to sensored encoder/resolver feedback.",
         "Check if high-frequency injection (HFI) or encoder-based startup transition is required for low-speed torque.")
    ]

    for pat, match_term, tension, synthesis in tradeoffs:
        if re.search(pat, clean_new):
            for existing_title, meta in candidate_notes.items():
                if match_term in existing_title.lower():
                    return {
                        "conflicting_note": existing_title,
                        "point_of_tension": tension,
                        "proposed_synthesis": synthesis
                    }

    return None


def local_deterministic_synthesis(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Generates a concise fallback summary, principles, and conditional flashcards locally with 0 LLM tokens."""
    excerpt = payload["sanitized_excerpt"]
    title = payload["title"]
    is_audio = payload.get("is_audio", False)
    is_short_note = payload.get("is_short_note", False)
    note_mode = payload.get("note_mode", "Engineering Study / Technical Fact")
    raw_text = payload.get("raw_text", "")

    # Noise guardrail: If audio memo has under 10 chars, create a short stub note (0 tokens)
    if is_audio and (not raw_text or len(raw_text.strip()) < 10):
        summary = "Voice memo audio recording with no speech or only ambient noise detected."
        principles = ["Audio recording contained only background ambient noise or sub-threshold sound."]
        return {
            "summary": summary,
            "principles": principles,
            "links": payload["candidate_wikilinks"][:3],
            "flashcards": []
        }

    # Short Note / Micro-Thought (< 30 words) zero-token direct synthesis
    if is_short_note:
        clean_stmt = raw_text.strip().replace("\n", " ")
        summary = clean_stmt if len(clean_stmt.split()) <= 25 else " ".join(clean_stmt.split()[:25]) + "."
        principles = [f"Spoken/written micro-thought: {clean_stmt}"]
        return {
            "summary": summary,
            "principles": principles,
            "links": payload["candidate_wikilinks"][:3],
            "flashcards": []
        }

    sentences = re.split(r"(?<=[.!?])\s+", excerpt)
    summary_sentences = [s.strip() for s in sentences if len(s.split()) >= 6][:2]
    life_flag = payload.get("is_life_note") or is_life_note(payload.get("target_level1", "Reference"), note_mode)
    default_sum = f"{title} personal note." if life_flag else f"{title} mechanisms and technical applications."
    summary = " ".join(summary_sentences) if summary_sentences else default_sum
    if len(summary.split()) > 25:
        summary = " ".join(summary.split()[:25]) + "."

    bullets = re.findall(r"^[*-]\s+([^\r\n]+)", excerpt, re.MULTILINE)
    if not bullets:
        bullets = [s.strip() for s in sentences[1:5] if len(s.split()) >= 5]
    default_prin = [summary] if life_flag else [f"Core functional architecture of {title}."]
    principles = bullets[:2] if bullets else default_prin

    # Conditional Flashcards: ONLY for Engineering Study / Technical Fact (and never for Life notes)
    flashcards = []
    if note_mode == "Engineering Study / Technical Fact" and not life_flag:
        flashcards = generate_local_flashcards(title, summary, principles)

    return {
        "summary": summary,
        "principles": principles,
        "links": payload["candidate_wikilinks"][:3],
        "flashcards": flashcards
    }


def verify_and_sanitize_note(note_data: Dict[str, Any]) -> Dict[str, Any]:
    """Inline Self-Verification Gate: Executes automatically on EVERY note before saving to disk.

    1. Title Sanity Check: Checks against conversational-marker blacklist and banned starters;
       forces immediate fallback to derive_semantic_title().
    2. Flashcard Audit: Completely strips flashcards if note_mode != 'Engineering Study / Technical Fact',
       and discards any cards containing conversational fragments.
    3. Core Cargo Leakage Check: Scans summary and principles for meta-commentary; re-runs extract_core_cargo.
    4. Routing Sanity Check: If routed to Reference/General/, checks if body contains domain keywords to re-route.
    """
    title = note_data.get("title", "")
    raw_text = note_data.get("raw_text", "")
    cargo_text = note_data.get("cargo_text", "") or extract_core_cargo(raw_text)
    summary = note_data.get("summary", "")
    principles = note_data.get("principles", [])
    note_mode = note_data.get("note_mode", "Engineering Study / Technical Fact")
    l1 = note_data.get("target_level1", "Reference")
    l2 = note_data.get("target_level2", "General")
    flashcards = note_data.get("flashcards", [])

    # 1. Title Sanity Check
    if is_flawed_title(title):
        new_title = derive_semantic_title(cargo_text or raw_text)
        print(f"[VERIFY GATE: TITLE SANITIZED] '{title}' -> '{new_title}'")
        title = new_title

    # 2. Flashcard Audit (Zero Garbage Reviews)
    sanitized_flashcards = []
    if note_mode == "Engineering Study / Technical Fact":
        for fc in flashcards:
            q = fc.get("q", "")
            a = fc.get("a", "")
            # Check if question or answer has conversational leakage
            q_lower = q.lower()
            if any(re.search(pat, q_lower) for pat in title_blacklist_patterns) or "that last" in q_lower or "voice memo" in q_lower:
                print(f"[VERIFY GATE: FLASHCARD DISCARDED] Conversational leakage in question: '{q}'")
                continue
            sanitized_flashcards.append(fc)
    else:
        if flashcards:
            print(f"[VERIFY GATE: FLASHCARDS STRIPPED] Mode '{note_mode}' is not Engineering Study.")
        sanitized_flashcards = []

    # 3. Core Cargo Leakage Check
    summary_lower = summary.lower()
    filler_found = any(re.search(pat, summary_lower) for pat in FILLER_SENTENCE_PATTERNS)
    if filler_found:
        print("[VERIFY GATE: CARGO LEAKAGE DETECTED] Re-filtering summary from core cargo...")
        cargo_clean = extract_core_cargo(summary + " " + cargo_text)
        sentences = re.split(r"(?<=[.!?])\s+", cargo_clean.strip())
        summary_sentences = [s.strip() for s in sentences if len(s.split()) >= 6][:2]
        summary = " ".join(summary_sentences) if summary_sentences else f"{title} operational mechanisms and technical principles."
        if len(summary.split()) > 25:
            summary = " ".join(summary.split()[:25]) + "."

    sanitized_principles = []
    for p in principles:
        p_lower = p.lower()
        if not any(re.search(pat, p_lower) for pat in FILLER_SENTENCE_PATTERNS):
            sanitized_principles.append(p)
    if not sanitized_principles:
        if is_life_note(l1, note_mode):
            sanitized_principles = [summary or f"Personal note regarding {title}."]
        else:
            sanitized_principles = [f"Core functional architecture and specifications for {title}."]

    # 4. Routing Sanity Check
    if l1 == "Reference" and l2 == "General":
        body_to_check = f"{cargo_text} {summary} {title}".lower()
        # Test against domain rules
        for pattern, (rule_l1, rule_l2) in FOLDER_ROUTING_RULES:
            matches = re.findall(pattern, body_to_check)
            if len(matches) >= 2 or (len(matches) >= 1 and rule_l1 != "Reference"):
                print(f"[VERIFY GATE: RE-ROUTED] General note upgraded to {rule_l1}/{rule_l2} based on keyword match: {matches}")
                l1 = rule_l1
                l2 = rule_l2
                break

    # Recalculate target paths
    target_dir = os.path.join(WIKI_DIR, l1, l2)
    target_file = os.path.join(target_dir, f"{title}.md")

    note_data["title"] = title
    note_data["summary"] = summary
    note_data["principles"] = sanitized_principles
    note_data["flashcards"] = sanitized_flashcards
    note_data["target_level1"] = l1
    note_data["target_level2"] = l2
    note_data["target_dir"] = target_dir
    note_data["target_file"] = target_file
    return note_data


def check_hypothesis_graduation(payload: Dict[str, Any], ai_output: Dict[str, Any]) -> Optional[str]:
    """Inspects if bench data / verified conclusions resolve an open hypothesis or question note in the 1-hop neighborhood.

    If the incoming memo is classified as Verified Conclusion or Bench Log / Observation,
    and a 1-hop candidate note is an unresolved Hypothesis / Opinion or Open Question sharing 2+ keywords:
    - Updates candidate note frontmatter to epistemic_status: Verified Conclusion, status: evergreen.
    - Appends a ### Thought Evolution (YYYY-MM-DD) block with resolution data and outcome.
    - Updates vault_index.json and Wiki_Board.md.
    - Returns the path of the graduated note (preventing creation of a separate duplicate file).
    """
    raw_text = payload.get("raw_text", "")
    cargo_text = payload.get("cargo_text", "") or raw_text
    summary = ai_output.get("summary", "")
    epistemic_status = ai_output.get("epistemic_status")
    note_mode = payload.get("note_mode", "")
    source_file = payload.get("source_file")
    is_audio = payload.get("is_audio", False)
    is_image = payload.get("is_image", False)
    today = date.today().isoformat()

    combined_text = f"{raw_text} {cargo_text} {summary}".lower()

    # Resolution Detection: Check if incoming thought is an empirical bench test / verified conclusion
    # Guardrail: Never trigger graduation if the speaker is brainstorming future plans ("eventually", "near future", "start planning", "want to", "going to need")
    is_future_brainstorm = any(fp in combined_text for fp in [
        "eventually", "near future", "start planning", "start thinking about",
        "going to need", "i want to", "would need to", "should probably", "down the road"
    ])
    is_resolution = (
        not is_future_brainstorm and (
            epistemic_status == "Verified Conclusion" or
            note_mode == "Bench Log / Observation" or
            any(v in combined_text for v in [
                "tested", "measured", "confirmed", "verified", "dropped ringing",
                "eliminated", "quenched", "solved", "resolved", "validated", "bench result", "proves"
            ])
        )
    )

    if not is_resolution:
        return None

    # Retrieve candidate notes from 1-hop neighborhood
    candidate_links = payload.get("candidate_wikilinks", [])
    existing_notes = scan_vault_notes()

    # Also check if title or similar note matches
    candidates_to_check = []
    if payload.get("is_update") and payload.get("update_target"):
        target_title = os.path.splitext(os.path.basename(payload["update_target"]))[0]
        candidates_to_check.append((target_title, payload["update_target"]))

    for link in candidate_links:
        if link in existing_notes:
            candidates_to_check.append((link, existing_notes[link]["full_path"]))

    incoming_keywords = set(extract_content_keywords(combined_text, max_keywords=10))

    for cand_title, cand_path in candidates_to_check:
        if not os.path.exists(cand_path):
            continue

        try:
            with open(cand_path, "r", encoding="utf-8") as f:
                cand_content = f.read()
        except Exception:
            continue

        cand_status_match = re.search(r"epistemic_status:\s*([^\r\n]+)", cand_content)
        cand_status = cand_status_match.group(1).strip() if cand_status_match else ""

        # Target must be Hypothesis / Opinion or Open Question
        if cand_status not in ["Hypothesis / Opinion", "Open Question"]:
            continue

        # Check technical keyword overlap (>= 2 technical keywords)
        cand_keywords = set(extract_content_keywords(cand_content, max_keywords=15))
        shared_keywords = incoming_keywords.intersection(cand_keywords)
        # Filter generic words
        shared_keywords = {k for k in shared_keywords if len(k) > 2 and k not in {"test", "note", "voice", "memo", "board"}}

        if len(shared_keywords) >= 2 or cand_title.lower() in combined_text:
            print(f"[GRADUATION MATCH] Bench result correlates with [[{cand_title}]] (Shared keywords: {shared_keywords})")

            # 1. Update frontmatter
            updated_content = cand_content
            if "epistemic_status:" in updated_content:
                updated_content = re.sub(r"epistemic_status:\s*[^\r\n]+", "epistemic_status: Verified Conclusion", updated_content, count=1)
            else:
                updated_content = re.sub(r"(^---\s*[\r\n]+)", "\\1epistemic_status: Verified Conclusion\n", updated_content, count=1)

            if "status: seedling" in updated_content:
                updated_content = updated_content.replace("status: seedling", "status: evergreen")

            if re.search(r"^modified:\s*.*$", updated_content, re.MULTILINE):
                updated_content = re.sub(r"^modified:\s*.*$", f"modified: {today}", updated_content, flags=re.MULTILINE)
            elif re.search(r"^created:\s*.*$", updated_content, re.MULTILINE):
                updated_content = re.sub(r"(^created:\s*.*$)", f"\\1\nmodified: {today}", updated_content, flags=re.MULTILINE)

            # 2. Build Thought Evolution block
            clean_bench_data = cargo_text.strip() or raw_text.strip()
            evolution_block = (
                f"\n\n### Thought Evolution ({today})\n"
                f"- **Status**: Graduated from `{cand_status}` to `Verified Conclusion`.\n"
                f"- **Resolution Data**: {clean_bench_data}\n"
                f"- **Outcome**: Empirical verification eliminates previous uncertainty/trade-off.\n"
            )

            # Append before Spaced Repetition or Connections, or at bottom
            if "## Spaced Repetition Review" in updated_content:
                updated_content = updated_content.replace("## Spaced Repetition Review", f"{evolution_block.strip()}\n\n## Spaced Repetition Review")
            elif "## Connections" in updated_content:
                updated_content = updated_content.replace("## Connections", f"{evolution_block.strip()}\n\n## Connections")
            elif "## Raw Transcript" in updated_content:
                updated_content = updated_content.replace("## Raw Transcript", f"{evolution_block.strip()}\n\n## Raw Transcript")
            else:
                updated_content += evolution_block

            # If raw transcript available, append
            if is_audio and raw_text and raw_text not in updated_content:
                updated_content += f"\n\n### Bench Voice Log ({today})\n> {raw_text}\n"

            with open(cand_path, "w", encoding="utf-8", newline="\n") as f:
                f.write(updated_content)

            print(f"[GRADUATION SUCCESS] [[{cand_title}]] graduated to Verified Conclusion in {cand_path}")

            # 3. Update vault_index.json & Wiki_Board.md
            update_cached_index_note(cand_title, cand_path)
            cand_rel = os.path.relpath(cand_path, VAULT_DIR).replace("\\", "/")
            cand_folder = os.path.dirname(cand_rel)
            item_type = "Voice" if is_audio else ("Image" if is_image else "Bench Log")
            log_intake_activity(item_type, cand_title, cand_folder, "Graduated")

            # 5. Archive the incoming source file
            if source_file and os.path.exists(source_file):
                dest_folder = ARCHIVE_AUDIO_DIR if is_audio else (ARCHIVE_IMAGES_DIR if is_image else ARCHIVE_DIR)
                os.makedirs(dest_folder, exist_ok=True)
                dest = os.path.join(dest_folder, os.path.basename(source_file))
                if os.path.exists(dest):
                    stem, ext = os.path.splitext(os.path.basename(source_file))
                    dest = os.path.join(dest_folder, f"{stem}_{today}{ext}")
                try:
                    os.replace(source_file, dest)
                    print(f"[ARCHIVED GRADUATION SOURCE] Moved {source_file} -> {dest}")
                except Exception as e:
                    print(f"Warning: could not move graduation source file: {e}")

            return cand_path

    return None


def assemble_and_save(payload: Dict[str, Any], ai_output: Dict[str, Any]) -> str:
    """Assembles final markdown note with flashcards, updates Wiki_Board, and moves source file."""
    today = date.today().isoformat()
    title = payload["title"]
    is_update = payload["is_update"]
    target_file = payload["target_file"]
    is_audio = payload.get("is_audio", False)
    is_image = payload.get("is_image", False)
    is_short_note = payload.get("is_short_note", False)
    is_low_signal_ocr = payload.get("is_low_signal_ocr", False)
    source_file = payload.get("source_file")
    raw_text = payload.get("raw_text", "")

    # Low-Signal / OCR Failure Bypass
    if is_low_signal_ocr:
        dest_folder = ARCHIVE_IMAGES_DIR
        os.makedirs(dest_folder, exist_ok=True)
        if source_file and os.path.exists(source_file):
            dest = os.path.join(dest_folder, os.path.basename(source_file))
            if os.path.exists(dest):
                stem, ext = os.path.splitext(os.path.basename(source_file))
                dest = os.path.join(dest_folder, f"{stem}_{today}{ext}")
            try:
                os.replace(source_file, dest)
                print(f"[OCR BYPASS] Image yielded < 20 alphanumeric characters. Moved to unindexed archive: {dest}")
            except Exception as e:
                print(f"Warning: could not move low-signal image: {e}")

        send_completion_callback(source_file, "Low-Signal Image (Unindexed)", "_Archive/Images/", "Image had insufficient legible text for OCR. Saved to archive without note creation.")
        return ""

    # Package note data for inline self-verification gate
    verification_input = {
        "title": title,
        "raw_text": raw_text,
        "cargo_text": payload.get("cargo_text", ""),
        "summary": ai_output.get("summary", f"{title} overview and operational characteristics."),
        "principles": ai_output.get("principles", [f"Fundamental principles governing {title}."]),
        "flashcards": ai_output.get("flashcards", []),
        "note_mode": payload.get("note_mode", "Engineering Study / Technical Fact"),
        "target_level1": payload.get("target_level1", "Reference"),
        "target_level2": payload.get("target_level2", "General"),
        "target_file": target_file
    }
    verified = verify_and_sanitize_note(verification_input)

    title = verified["title"]
    summary = verified["summary"]
    principles = verified["principles"]
    flashcards = verified["flashcards"]
    payload["target_level1"] = verified["target_level1"]
    payload["target_level2"] = verified["target_level2"]
    payload["title"] = title
    target_file = verified["target_file"]

    # Conditional Spaced Repetition Review (ONLY for Engineering Study / Technical Fact)
    fc_block = ""
    fc_lines = ""
    note_mode = verified["note_mode"]
    if note_mode == "Engineering Study / Technical Fact" and flashcards:
        fc_lines = "\n".join(f"{fc['q']}::{fc['a']}" for fc in flashcards if fc.get("q") and fc.get("a"))
        if fc_lines:
            fc_block = f"\n## Spaced Repetition Review\n{fc_lines}\n"

    links = ai_output.get("links", payload.get("candidate_wikilinks", []))

    os.makedirs(os.path.dirname(target_file), exist_ok=True)

    raw_text = payload.get("raw_text", "")

    if is_update and os.path.exists(target_file):
        with open(target_file, "r", encoding="utf-8") as f:
            existing = f.read()

        if re.search(r"^modified:\s*.*$", existing, re.MULTILINE):
            existing = re.sub(r"^modified:\s*.*$", f"modified: {today}", existing, flags=re.MULTILINE)
        elif re.search(r"^created:\s*.*$", existing, re.MULTILINE):
            existing = re.sub(r"(^created:\s*.*$)", f"\\1\nmodified: {today}", existing, flags=re.MULTILINE)

        source_label = "Voice Memo" if is_audio else ("OCR Capture" if is_image else "Web Clipper")
        synth_block = f"\n\n## Additional Insights ({source_label} - {today})\n> {summary}\n\n"
        synth_block += "\n".join(f"- {p}" for p in principles)

        if is_audio and raw_text:
            synth_block += f"\n\n### Spoken Transcript ({today})\n> {raw_text}\n"
        elif is_image and raw_text:
            synth_block += f"\n\n### OCR Extracted Text ({today})\n> {raw_text}\n"

        if fc_lines:
            if "## Spaced Repetition Review" in existing:
                existing = existing.replace("## Spaced Repetition Review", f"{synth_block}\n\n## Spaced Repetition Review\n{fc_lines}\n")
            elif "## Connections" in existing:
                existing = existing.replace("## Connections", f"{synth_block}\n\n## Connections")
                existing += f"\n\n## Spaced Repetition Review\n{fc_lines}\n"
            else:
                existing += synth_block
                existing += f"\n\n## Spaced Repetition Review\n{fc_lines}\n"
        else:
            if "## Connections" in existing:
                existing = existing.replace("## Connections", f"{synth_block}\n\n## Connections")
            else:
                existing += synth_block

        with open(target_file, "w", encoding="utf-8", newline="\n") as f:
            f.write(existing)
        print(f"[ASSEMBLE: UPDATE] Synthesized new insights into {target_file}")
    else:
        origin_tag = "audio-memo" if is_audio else ("ocr-diagram" if is_image else "web-clipper")
        tags = ["wiki", "topic", origin_tag, payload["target_level1"].lower(), payload["target_level2"].lower()]
        conn_lines = "\n".join(f"- [[{lnk}]]" for lnk in links) or "- *(None)*"
        principle_lines = "\n".join(f"- {p}" for p in principles)

        epistemic_status = ai_output.get("epistemic_status")
        personal_context = ai_output.get("personal_context")
        if not epistemic_status or not personal_context:
            auto_status, auto_context = derive_epistemic_status_and_rationale(raw_text or summary, is_audio, is_image)
            epistemic_status = epistemic_status or auto_status
            personal_context = personal_context or auto_context

        # 1-Hop Neighborhood Collision Check (No Vault Crawling)
        neighborhood_notes = {lnk: {"title": lnk} for lnk in links}
        collision_info = check_idea_collision(title, raw_text or summary, neighborhood_notes)
        collision_block = ""
        if collision_info:
            collision_block = (
                f"\n> [!warning] Potential Tension with [[{collision_info['conflicting_note']}]]\n"
                f"> Point of Tension: {collision_info['point_of_tension']}\n"
                f"> Proposed Synthesis: {collision_info['proposed_synthesis']}\n"
            )

        content = (
            "---\n"
            f"tags: [{', '.join(tags)}]\n"
            f"created: {today}\n"
            "status: seedling\n"
            f"epistemic_status: {epistemic_status}\n"
            "---\n"
            f"# {title}\n\n"
            "## Quick Summary\n"
            f"> {summary}\n\n"
            "## Key Principles & Mechanisms\n"
            f"{principle_lines}\n\n"
            "## Personal Context & Rationale\n"
            f"> {personal_context}\n\n"
            "## Connections\n"
            f"{conn_lines}\n"
        )
        if fc_block:
            content += fc_block
        if collision_block:
            content += f"\n## Collision & Tension Proposal\n{collision_block}\n"

        if is_audio:
            content += f"\n## Raw Transcript\n> {raw_text if raw_text else '(No spoken speech detected)'}\n"
        elif is_image and raw_text:
            content += f"\n## OCR Extracted Text\n> {raw_text}\n"

        with open(target_file, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        print(f"[ASSEMBLE: NEW] Created note at: {target_file}")

        update_wiki_board(title, summary, links, payload["target_level1"], payload["target_level2"])

    # Log activity in 00_Dashboard/Wiki_Board.md
    item_type = "Voice" if is_audio else ("Image" if is_image else "Clip")
    folder_rel = f"01_Wiki/{payload['target_level1']}/{payload['target_level2']}/"
    log_intake_activity(item_type, title, folder_rel, "Updated" if is_update else "Filed")

    source_file = payload.get("source_file")
    send_completion_callback(source_file, title, folder_rel, raw_text or summary)

    # Move processed file to appropriate _Archive/ folder
    source_file = payload.get("source_file")
    if source_file and os.path.exists(source_file):
        if is_audio:
            dest_folder = ARCHIVE_AUDIO_DIR
        elif is_image:
            dest_folder = ARCHIVE_IMAGES_DIR
        else:
            dest_folder = ARCHIVE_DIR

        os.makedirs(dest_folder, exist_ok=True)
        dest = os.path.join(dest_folder, os.path.basename(source_file))
        if os.path.exists(dest):
            stem, ext = os.path.splitext(os.path.basename(source_file))
            dest = os.path.join(dest_folder, f"{stem}_{today}{ext}")
        try:
            os.replace(source_file, dest)
            print(f"[ARCHIVED] Moved source to {dest}")
        except Exception as e:
            print(f"Warning: could not move to archive: {e}")

    # O(1) Incremental Canvas Node Patch (zero vault re-indexing overhead) — skip for Life/Personal/Task notes
    rel_note_path = os.path.relpath(target_file, VAULT_DIR).replace("\\", "/")
    if not is_life_note(payload["target_level1"], note_mode):
        canvas_placement = ai_output.get("canvas_placement") if isinstance(ai_output, dict) else None
        patch_canvas_single_node(title, rel_note_path, payload["target_level1"], payload["target_level2"], links, canvas_placement)

    # O(1) Update in-memory index cache
    update_cached_index_note(title, target_file)

    return target_file


def patch_canvas_single_node(
    title: str,
    rel_file_path: str,
    l1: str,
    l2: str,
    candidate_links: List[str],
    canvas_placement: Optional[Dict[str, Any]] = None
) -> bool:
    """O(1) incremental patch: appends only the single new card/edge to Wiki_System_Canvas.canvas.
    Supports neuro-symbolic AI grid placement (group, column, row, connect_from, edge_label)
    with automatic AABB collision repulsion.
    """
    if not os.path.exists(CANVAS_FILE):
        return False
    try:
        with open(CANVAS_FILE, "r", encoding="utf-8") as f:
            canvas = json.load(f)

        nodes = canvas.get("nodes", [])
        edges = canvas.get("edges", [])

        # Check if node already exists
        for n in nodes:
            if n.get("file") == rel_file_path:
                return True

        nid = f"node-{hashlib.sha256(title.encode()).hexdigest()[:8]}"

        # Column & Group assignment (AI placement first, domain rule fallback)
        col_map = {0: 80, 1: 1180, 2: 2280, 3: 3380}
        row_map = {1: 140, 2: 760, 3: 1380, 4: 2000}

        if canvas_placement and isinstance(canvas_placement, dict):
            target_group = canvas_placement.get("group", "group-systems")
            col_idx = canvas_placement.get("column", 0)
            row_idx = canvas_placement.get("row", 2)
            col_x = col_map.get(col_idx, 80)
            desired_y = row_map.get(row_idx, 760)
        else:
            col_x = 80
            target_group = "group-systems"
            if l1 == "Hardware" and l2 in ["Power_Electronics"]:
                col_x = 1180
                target_group = "group-power"
            elif l1 == "Hardware" and l2 in ["Motors_and_Actuators"]:
                col_x = 3380
                target_group = "group-actuation"
            desired_y = None

        cards_in_col = [n for n in nodes if n.get("type") == "file" and abs(n.get("x", 0) - col_x) < 300]
        if desired_y is not None:
            new_y = desired_y
            # AABB Collision Repulsion along column: shift down until >= 120px vertical clearance
            while any(abs(new_y - c.get("y", 0)) < (c.get("height", 420) + 100) for c in cards_in_col):
                new_y += 540
        else:
            max_y = max([n.get("y", 0) + n.get("height", 420) for n in cards_in_col], default=140)
            new_y = max_y + 120

        new_node = {
            "id": nid,
            "type": "file",
            "file": rel_file_path,
            "x": col_x,
            "y": new_y,
            "width": 420,
            "height": 420
        }
        nodes.append(new_node)

        # Expand group box boundary if needed
        for g in nodes:
            if g.get("id") == target_group:
                if (new_y + 420 + 80) > (g.get("y", 60) + g.get("height", 0)):
                    g["height"] = (new_y + 420 + 80) - g.get("y", 60)

        # Connect edge to AI-selected connect_from or first candidate link in 1-hop neighborhood
        connect_target = (canvas_placement or {}).get("connect_from") or (candidate_links[0] if candidate_links else None)
        edge_label = (canvas_placement or {}).get("edge_label") or "Context link"
        if len(edge_label) > 36:
            edge_label = edge_label[:33] + "..."

        if connect_target:
            cand_node = next((n for n in nodes if n.get("type") == "file" and connect_target in n.get("file", "")), None)
            if cand_node and cand_node["id"] != nid:
                target_nid = cand_node["id"]
                edge_hash = hashlib.sha256(f"{target_nid}->{nid}".encode()).hexdigest()[:8]
                eid = f"edge-{edge_hash}"
                c_x = cand_node.get("x", 0)
                c_y = cand_node.get("y", 0)
                if abs(c_x - col_x) < 200:
                    from_side = "bottom" if c_y <= new_y else "top"
                    to_side = "top" if c_y <= new_y else "bottom"
                else:
                    from_side = "right" if c_x <= col_x else "left"
                    to_side = "left" if c_x <= col_x else "right"

                edges.append({
                    "id": eid,
                    "fromNode": target_nid,
                    "fromSide": from_side,
                    "toNode": nid,
                    "toSide": to_side,
                    "label": edge_label
                })

        canvas["nodes"] = nodes
        canvas["edges"] = edges
        with cross_process_vault_lock(timeout=10.0):
            with open(CANVAS_FILE, "w", encoding="utf-8", newline="\n") as f:
                json.dump(canvas, f, indent=2)
        print(f"[CANVAS PATCH] Placed node [[{title}]] at ({col_x}, {new_y}) in {target_group} (Edge: {edge_label}).")
        return True
    except Exception as e:
        print(f"Notice: could not patch canvas incrementally: {e}")
        return False


def log_intake_activity(item_type: str, title: str, folder: str, status: str = "Filed") -> None:
    """Maintains an ### 📥 Recent Intake Activity table of the last 10 ingested items in Wiki_Board.md."""
    if not os.path.exists(BOARD_FILE):
        return
    with cross_process_vault_lock(timeout=10.0):
        with open(BOARD_FILE, "r", encoding="utf-8") as f:
            board_text = f.read()

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    clean_title = title.replace("|", "-")
    clean_folder = folder.replace("\\", "/").replace("|", "-")
    new_entry = f"| {timestamp} | {item_type} | [[{clean_title}]] | `{clean_folder}` | {status} |"

    activity_section_header = "### 📥 Recent Intake Activity"
    header_block = (
        "### 📥 Recent Intake Activity\n"
        "| Timestamp | Type | Generated Note | Folder | Status |\n"
        "| :--- | :---: | :--- | :--- | :---: |\n"
    )

    if activity_section_header in board_text:
        # Extract existing rows under ### 📥 Recent Intake Activity up to next section or end
        pattern = rf"{re.escape(activity_section_header)}\r?\n\|[^\r\n]+\r?\n\|[^\r\n]+\r?\n((?:\|[^\r\n]+\r?\n)*)"
        match = re.search(pattern, board_text)
        if match:
            existing_lines = [line.strip() for line in match.group(1).strip().splitlines() if line.strip().startswith("|")]
            # Keep newest first, max 9 existing + 1 new = 10 rows
            updated_lines = [new_entry] + existing_lines[:9]
            table_replacement = header_block + "\n".join(updated_lines) + "\n"
            board_text = re.sub(pattern, table_replacement, board_text, count=1)
        else:
            board_text = board_text.replace(activity_section_header, header_block + new_entry + "\n")
    else:
        # Place before ## 📥 Topic Queue or at end
        new_activity_block = f"\n{header_block}{new_entry}\n"
        if "## 📥 Topic Queue" in board_text:
            board_text = board_text.replace("## 📥 Topic Queue", f"{new_activity_block}\n## 📥 Topic Queue")
        else:
            board_text += f"\n{new_activity_block}"

    with cross_process_vault_lock(timeout=10.0):
        with open(BOARD_FILE, "w", encoding="utf-8", newline="\n") as f:
            f.write(board_text)
    print(f"[ACTIVITY LOG] Logged intake event for [[{title}]] ({item_type}).")


def send_completion_callback(source_file: str, title: str, folder_rel: str, text_snippet: str) -> None:
    """Sends completion callbacks for Element X (Matrix) intakes."""
    if not source_file:
        return

    base_name = os.path.basename(source_file)
    is_matrix = base_name.startswith(("matrix_memo_", "matrix_img_", "matrix_note_"))

    if not is_matrix:
        return

    is_voice = base_name.startswith("matrix_memo_")
    is_image = base_name.startswith("matrix_img_")
    type_header = "🎙️ Transcript" if is_voice else ("🖼️ OCR Extracted" if is_image else "📝 Note Preview")

    clean_snippet = text_snippet.strip()
    if len(clean_snippet) > 250:
        clean_snippet = clean_snippet[:247] + "..."
    if not clean_snippet:
        clean_snippet = "(No spoken speech or OCR text detected)"

    folder_disp = folder_rel.replace("\\", "/")
    if not folder_disp.endswith("/"):
        folder_disp += "/"

    msg_lines = [
        "✅ Processed to Vault:",
        f"📄 Note: [[{title}]]",
        f"📂 Path: {folder_disp}",
        "",
        f"{type_header}:",
        f'"{clean_snippet}"'
    ]
    message_text = "\n".join(msg_lines)

    # Handle Matrix
    if is_matrix and os.path.exists(MATRIX_CONFIG_PATH):
        try:
            with open(MATRIX_CONFIG_PATH, "r", encoding="utf-8") as f:
                mx_config = json.load(f)
            homeserver = mx_config.get("homeserver_url", "https://matrix-client.matrix.org").rstrip("/")
            access_token = mx_config.get("access_token")
            room_id = mx_config.get("room_id")
            if access_token and room_id:
                import uuid, time
                txn_id = f"m{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
                url = f"{homeserver}/_matrix/client/v3/rooms/{room_id}/send/m.room.message/{txn_id}"
                headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
                requests.put(url, headers=headers, json={"msgtype": "m.text", "body": message_text}, timeout=15)
                print(f"[MATRIX CALLBACK] Sent completion notification to room {room_id}.")
        except Exception as e:
            print(f"Warning: could not send Matrix callback: {e}")



def update_wiki_board(title: str, summary: str, links: List[str], l1: str, l2: str) -> None:
    """Updates 00_Dashboard/Wiki_Board.md table deterministically."""
    if not os.path.exists(BOARD_FILE):
        return
    with open(BOARD_FILE, "r", encoding="utf-8") as f:
        board_text = f.read()

    if f"[[{title}]]" in board_text:
        return

    clean_sum = summary.replace("|", "-")
    conns = ", ".join(f"[[{c}]]" for c in links) if links else "—"
    new_row = f"| [[{title}]] | `seedling` | {clean_sum} | {conns} |\n"

    target_header_key = f"01_Wiki/{l1}/{l2}/"
    header_pattern = rf"(###\s+[^\r\n]*{re.escape(target_header_key)}[^\r\n]*\r?\n\|[^\r\n]+\r?\n\|[^\r\n]+\r?\n)"

    if re.search(header_pattern, board_text):
        board_text = re.sub(header_pattern, rf"\1{new_row}", board_text, count=1)
    else:
        new_section = (
            f"\n### {l1} / {l2} (`01_Wiki/{l1}/{l2}/`)\n"
            "| Topic | Status | Summary | Key Connections |\n"
            "| :--- | :---: | :--- | :--- |\n"
            f"{new_row}"
        )
        if "## 📥 Topic Queue" in board_text:
            board_text = board_text.replace("## 📥 Topic Queue", f"{new_section}\n## 📥 Topic Queue")
        else:
            board_text += f"\n{new_section}"

    with cross_process_vault_lock(timeout=10.0):
        with open(BOARD_FILE, "w", encoding="utf-8", newline="\n") as f:
            f.write(board_text)
    print(f"[BOARD SYNC] Registered [[{title}]] in Wiki_Board.md.")


def main():
    """CLI handler for watch_inbox.ps1 and standalone execution."""
    if len(sys.argv) < 2:
        print("Usage: python ingest_preprocessor.py <file_in_inbox> [--payload-only] [--ai-output <json_file>]")
        sys.exit(1)

    input_file = sys.argv[1]
    from local_llm_engine import llm_task_session
    with llm_task_session("ingest"):
        _run_ingest_main(input_file)


def _run_ingest_main(input_file: str) -> None:
    payload = prepare_ai_payload(input_file)

    if "--payload-only" in sys.argv:
        print(json.dumps(payload, indent=2))
        return

    # Never file operational actions (e.g., delete_last, ignore_this) as notes
    if payload.get("is_action_skip"):
        src = payload.get("source_file")
        if src and os.path.exists(src):
            os.makedirs(ARCHIVE_TRASH_DIR, exist_ok=True)
            dest = os.path.join(ARCHIVE_TRASH_DIR, os.path.basename(src))
            try:
                os.replace(src, dest)
            except Exception:
                pass
        print(f"[ACTION GATE] Executed action '{payload.get('action_type')}' — skipped note creation.")
        return

    # Also skip filing empty/ambient-noise voice memos
    if payload.get("is_audio") and (not payload.get("raw_text") or len(payload.get("raw_text", "").strip()) < 10):
        src = payload.get("source_file")
        if src and os.path.exists(src):
            os.makedirs(ARCHIVE_AUDIO_DIR, exist_ok=True)
            dest = os.path.join(ARCHIVE_AUDIO_DIR, os.path.basename(src))
            try:
                os.replace(src, dest)
            except Exception:
                pass
        print("[AUDIO NOISE GATE] Empty/ambient voice recording — archived audio without creating a note.")
        return

    ai_output = None
    if "--ai-output" in sys.argv:
        idx = sys.argv.index("--ai-output")
        if idx + 1 < len(sys.argv):
            with open(sys.argv[idx + 1], "r", encoding="utf-8") as f:
                ai_output = json.load(f)

    if not ai_output:
        # Use the configured local LLM for semantic title + summary when >= 3 words and not low-signal OCR
        if payload.get("word_count", 0) >= 3 and not payload.get("is_low_signal_ocr"):
            try:
                from local_llm_engine import synthesize_with_local_llm
                llm_res = synthesize_with_local_llm(payload)
                if llm_res and isinstance(llm_res, dict):
                    if llm_res.get("title"):
                        payload["title"] = llm_res["title"]
                    note_mode = payload.get("note_mode", "Engineering Study / Technical Fact")
                    flashcards = []
                    if note_mode == "Engineering Study / Technical Fact" and not payload.get("is_life_note"):
                        flashcards = generate_local_flashcards(
                            payload["title"],
                            llm_res.get("summary", ""),
                            llm_res.get("principles", [])
                        )
                    llm_res["flashcards"] = flashcards
                    ai_output = llm_res
            except Exception as e:
                print(f"[LOCAL LLM] Fallback to deterministic synthesis: {e}")

    if not ai_output:
        ai_output = local_deterministic_synthesis(payload)

    # Hypothesis-to-Verification Graduation Check
    graduated_target = check_hypothesis_graduation(payload, ai_output)
    if graduated_target:
        print(f"[INGEST PIPELINE] Graduated existing hypothesis [[{os.path.splitext(os.path.basename(graduated_target))[0]}]] instead of creating new note.")
        return

    assemble_and_save(payload, ai_output)


if __name__ == "__main__":
    main()
