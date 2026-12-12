#!/usr/bin/env python3
"""
ask_vault.py

"Ask My Vault" - High-speed, local in-memory search, recency window synthesis,
and proposal-only conceptual collision detection.
Requires 0 cloud API tokens. Uses TF-IDF BM25 scoring over note titles, tags, summaries,
mechanisms, and wikilink connections across 01_Wiki/.
"""

import os
import re
import sys
import math
import json
from datetime import datetime, timedelta
from typing import Dict, List, Any, Tuple, Optional
from local_llm_engine import cross_process_vault_lock
from vault_runtime import QUERY_SESSION_STATE_PATH as SESSION_STATE_PATH

VAULT_DIR = os.path.dirname(os.path.abspath(__file__))
WIKI_DIR = os.path.join(VAULT_DIR, "01_Wiki")
CONFIG_PATH = os.path.join(VAULT_DIR, "vault_config.json")


def load_vault_config() -> Dict[str, Any]:
    default_cfg = {"recency_days": 14}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                return {**default_cfg, **cfg}
        except Exception:
            pass
    return default_cfg


def load_query_session() -> Dict[str, Any]:
    if os.path.exists(SESSION_STATE_PATH):
        try:
            with open(SESSION_STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"last_query": "", "shown_titles": [], "timestamp": 0, "turns": []}


def save_query_session(
    last_query: str,
    shown_titles: List[str],
    turns: Optional[List[Dict[str, str]]] = None,
) -> None:
    existing = load_query_session()
    if turns is None:
        turns = existing.get("turns") or []
    turns = turns[-6:]
    try:
        with cross_process_vault_lock(timeout=10.0):
            with open(SESSION_STATE_PATH, "w", encoding="utf-8") as f:
                json.dump({
                    "last_query": last_query,
                    "shown_titles": shown_titles,
                    "timestamp": datetime.now().timestamp(),
                    "turns": turns[-6:],
                }, f, indent=2)
    except Exception:
        pass


def append_chat_turns(user_text: str, assistant_text: str) -> List[Dict[str, str]]:
    session = load_query_session()
    turns = list(session.get("turns") or [])
    if user_text:
        turns.append({"role": "user", "text": user_text[:1200]})
    if assistant_text:
        turns.append({"role": "assistant", "text": assistant_text[:1200]})
    turns = turns[-6:]
    session["turns"] = turns
    save_query_session(session.get("last_query", ""), session.get("shown_titles") or [], turns)
    return turns


def append_conversation_turn(role: str, text: str, event_id: Optional[str] = None) -> List[Dict[str, str]]:
    """Stores one Matrix turn without changing vault-query follow-up state."""
    if role not in {"user", "assistant"} or not text:
        return load_query_session().get("turns") or []
    try:
        with cross_process_vault_lock(timeout=10.0):
            session = load_query_session()
            turns = list(session.get("turns") or [])
            if event_id and any(turn.get("event_id") == event_id for turn in turns):
                return turns[-6:]
            if turns and turns[-1].get("role") == role and (turns[-1].get("text") or "").strip() == text.strip():
                return turns[-6:]
            turn = {"role": role, "text": text[:1200]}
            if event_id:
                turn["event_id"] = event_id
            turns.append(turn)
            session["turns"] = turns[-6:]
            with open(SESSION_STATE_PATH, "w", encoding="utf-8") as f:
                json.dump(session, f, ensure_ascii=False, indent=2)
            return session["turns"]
    except Exception:
        return load_query_session().get("turns") or []


def is_rejection_or_more_followup(query: str) -> bool:
    """Detects when the user says 'no that's not the one I was thinking of', 'something else?', 'what else?'"""
    q = query.lower().strip()
    patterns = [
        r"\b(?:no|nah|nope|now)\b.*\b(?:not\s+quite|not\s+the\s+one|wasn'?t\s+the\s+one|not\s+what\s+i|different\s+one|wrong\s+one|something\s+else|keep\s+going|next\s+one|another\s+one)\b",
        r"\b(?:wasn'?t\s+the\s+one|not\s+the\s+one\s+i\s+was\s+thinking|not\s+quite\s+what\s+i'?m\s+looking\s+for)\b",
        r"\b(?:is\s+there\s+something\s+else|what\s+else\s+did\s+i|anything\s+else\s+i\s+said|show\s+me\s+the\s+other\s+ones|other\s+things\s+i\s+mentioned)\b",
        r"\b(?:something\s+else|keep\s+reminding\s+me|next\s+one|another\s+one|try\s+again|different\s+thing)\b",
    ]
    return any(re.search(p, q) for p in patterns)


def clean_query_text(query: str) -> str:
    """Strips conversational boilerplate, question words, and meta-words from query for BM25 ranking."""
    q = query.strip()
    # Strip common leading question prefixes
    prefixes = [
        r"^(?:hey|hi|yo|so|btw|quick question[:\s]*)+",
        r"^(?:can you|could you|would you|please|tell me|explain|summarize|show me|find|list|check|recall|remind me|look up)+",
        r"^(?:what is|what are|what was|what were|what do|what does|how does|how do|how is|how are|why is|why does|where is|when is)+",
        r"^(?:what was that about|what did i say about|what did we note about|what do we have on|tell me about|what about)+",
        r"^(?:have i thought about|have i explored|did i ever think about|check collision on|does|is there|are there)+",
    ]
    for pat in prefixes:
        q = re.sub(pat, "", q, flags=re.IGNORECASE).strip()

    # Strip conversational meta-words so BM25 focuses purely on technical/project nouns
    meta_words = (
        r"\b(about|that|this|the|regarding|with|on|in|vault|notes?|said|some|stuff|yesterday|today|"
        r"wanted|work|working|things?|specifically|other|type|could|you|remind|me|please|what|were|those|"
        r"thinking|looking|for|wasn'?t|one|something|else|there|quite)\b"
    )
    q = re.sub(meta_words, " ", q, flags=re.IGNORECASE)
    q = re.sub(r"\s+", " ", q).strip(" ?.!/\\-")
    return q.strip()


def tokenize(text: str) -> List[str]:
    """Tokenizes and normalizes text into lower-case alphanumeric terms."""
    clean = re.sub(r"[^\w\s-]", " ", text.lower())
    tokens = clean.split()
    stop_words = {"the", "a", "an", "is", "and", "or", "to", "in", "of", "for", "with", "on", "at", "by", "from", "up", "about", "into", "over", "after"}
    return [t for t in tokens if len(t) > 1 and t not in stop_words]


def index_vault() -> List[Dict[str, Any]]:
    """Builds an in-memory document corpus of all notes in 01_Wiki/."""
    corpus = []
    if not os.path.exists(WIKI_DIR):
        return corpus

    for root, _, files in os.walk(WIKI_DIR):
        for f in files:
            if not f.endswith(".md"):
                continue
            path = os.path.join(root, f)
            rel_path = os.path.relpath(path, VAULT_DIR).replace("\\", "/")
            title = os.path.splitext(f)[0]

            try:
                stat = os.stat(path)
                mtime = stat.st_mtime
            except Exception:
                mtime = 0

            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    content = fh.read()
            except Exception:
                content = ""

            # Extract sections
            summary = ""
            sum_match = re.search(r"##\s+Quick Summary\s*\r?\n>\s*([^\r\n]+(?:\r?\n>[^\r\n]+)*)", content)
            if sum_match:
                summary = sum_match.group(1).replace(">", "").replace("\n", " ").strip()

            principles = []
            mech_match = re.search(r"##\s+Key Principles & Mechanisms\s*\r?\n(.*?)(?=\r?\n##|\Z)", content, re.DOTALL)
            if mech_match:
                raw_pts = re.findall(r"^[*-]\s+([^\r\n]+)", mech_match.group(1), re.MULTILINE)
                principles = [p.strip() for p in raw_pts]

            personal_context = ""
            ctx_match = re.search(r"##\s+Personal Context & Rationale\s*\r?\n>\s*([^\r\n]+(?:\r?\n>[^\r\n]+)*)", content)
            if ctx_match:
                personal_context = ctx_match.group(1).replace(">", "").replace("\n", " ").strip()

            tags = []
            tag_match = re.search(r"tags:\s*\[(.*?)\]", content)
            if tag_match:
                tags = [t.strip().strip("'\"") for t in tag_match.group(1).split(",")]

            epistemic_status = "Observation"
            st_match = re.search(r"epistemic_status:\s*([^\r\n]+)", content)
            if st_match:
                epistemic_status = st_match.group(1).strip()

            note_status = ""
            note_status_match = re.search(r"(?m)^status:\s*([^\r\n]+)", content)
            if note_status_match:
                note_status = note_status_match.group(1).strip().strip("'\"").lower()

            created_date = ""
            cr_match = re.search(r"created:\s*([^\r\n]+)", content)
            if cr_match:
                created_date = cr_match.group(1).strip()

            domain_rel = os.path.relpath(root, WIKI_DIR).replace("\\", "/")

            tokens = (
                tokenize(title) * 4 +
                tokenize(" ".join(tags)) * 2 +
                tokenize(summary) * 2 +
                tokenize(" ".join(principles)) +
                tokenize(personal_context) +
                tokenize(content)
            )

            corpus.append({
                "title": title,
                "file": rel_path,
                "mtime": mtime,
                "created_date": created_date or datetime.fromtimestamp(mtime).strftime("%Y-%m-%d"),
                "domain": domain_rel if domain_rel != "." else "General",
                "epistemic_status": epistemic_status,
                "note_status": note_status,
                "summary": summary or "No summary available.",
                "principles": principles[:3],
                "personal_context": personal_context,
                "tags": tags,
                "content": content,
                "tokens": tokens,
                "token_set": set(tokens),
                "doc_len": len(tokens)
            })

    return corpus


def search_vault(query: str, corpus: List[Dict[str, Any]], top_k: int = 3, timeframe: Optional[Tuple[datetime, datetime, str]] = None) -> List[Tuple[float, Dict[str, Any]]]:
    """Scores notes against the query using a BM25 ranking algorithm with optional temporal grounding."""
    query_tokens = tokenize(query)
    if not query_tokens:
        return []

    N = len(corpus)
    if N == 0:
        return []

    avg_dl = sum(doc["doc_len"] for doc in corpus) / N
    k1 = 1.5
    b = 0.75

    df = {}
    for term in set(query_tokens):
        df[term] = sum(1 for doc in corpus if term in doc["token_set"])

    scores = []
    for doc in corpus:
        score = 0.0
        doc_tokens = doc["tokens"]
        doc_len = doc["doc_len"]

        for term in query_tokens:
            if term not in doc["token_set"]:
                continue
            tf = doc_tokens.count(term)
            idf = math.log((N - df[term] + 0.5) / (df[term] + 0.5) + 1.0)
            term_score = idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * (doc_len / avg_dl)))
            score += term_score

        q_lower = query.lower()
        if q_lower in doc["title"].lower():
            score += 15.0
        if q_lower in doc["summary"].lower():
            score += 5.0

        # Temporal boost/filter
        if timeframe:
            start_dt, end_dt, label = timeframe
            doc_dt = None
            if doc.get("created_date"):
                try:
                    doc_dt = datetime.strptime(doc["created_date"][:10], "%Y-%m-%d")
                except Exception:
                    pass
            if not doc_dt and doc.get("mtime"):
                doc_dt = datetime.fromtimestamp(doc["mtime"])

            if doc_dt:
                # Hard filter: if explicitly bound to time, exclude notes outside window
                is_explicit_time = any(k in q_lower for k in ["today", "yesterday", "this week", "last week", "earlier this week", "over the weekend", "on "])
                if is_explicit_time:
                    if not (start_dt <= doc_dt < end_dt):
                        continue  # skip notes outside the window
                    score *= 2.0  # strong boost for exact window matches
                else:
                    # Soft boost for loosely time-bound queries
                    if start_dt <= doc_dt < end_dt:
                        score *= 1.5

        if score > 0:
            scores.append((score, doc))

    scores.sort(key=lambda x: x[0], reverse=True)
    return scores[:top_k]


def parse_recency_days(query: str, default_days: int = 14) -> int:
    """Parses natural language timeframe from query (e.g., 'last 30 days', 'past 2 months')."""
    q = query.lower()

    # Days pattern
    day_match = re.search(r"(?:last|past|in the last|in the past)\s+(\d+)\s+days?", q)
    if day_match:
        return int(day_match.group(1))

    # Weeks pattern
    week_match = re.search(r"(?:last|past|in the last|in the past)\s+(\d+)\s+weeks?", q)
    if week_match:
        return int(week_match.group(1)) * 7

    # Months pattern
    month_match = re.search(r"(?:last|past|in the last|in the past)\s+(\d+)\s+months?", q)
    if month_match:
        return int(month_match.group(1)) * 30

    # Words like 'month', 'week'
    if "past month" in q or "last month" in q:
        return 30
    if "past week" in q or "last week" in q:
        return 7
    if "past year" in q or "last year" in q:
        return 365

    return default_days


def resolve_timeframe(query: str) -> Optional[Tuple[datetime, datetime, str]]:
    """Resolves relative temporal anchors into actual date windows.

    Returns (start_dt, end_dt, label) or None if no temporal anchor found.
    """
    q = query.lower()
    now = datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    # "today" / "earlier today"
    if re.search(r"\btoday\b", q):
        return (today_start, now, "today")

    # "yesterday"
    if re.search(r"\byesterday\b", q):
        yesterday_start = today_start - timedelta(days=1)
        yesterday_end = today_start
        return (yesterday_start, yesterday_end, "yesterday")

    # "this week" / "past few days" / "past couple days"
    if re.search(r"\b(this\s+week|past\s+(?:few|couple)\s+days?|over\s+the\s+weekend)\b", q):
        week_start = today_start - timedelta(days=7)
        return (week_start, now, "past 7 days")

    # "earlier this week"
    if re.search(r"\bearlier\s+this\s+week\b", q):
        week_start = today_start - timedelta(days=today_start.weekday())  # Monday
        if now.weekday() < 5:  # Mon-Thu
            return (week_start, now, "earlier this week")
        return (week_start, today_start - timedelta(days=3), "earlier this week")

    # "last week"
    if re.search(r"\blast\s+week\b", q):
        week_start = today_start - timedelta(days=today_start.weekday() + 7)
        week_end = week_start + timedelta(days=7)
        return (week_start, week_end, "last week")

    # Specific date patterns: "on November 4", "Nov 4", "11/4"
    date_patterns = [
        r"\b(?:on\s+)?(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(\d{1,2})(?:st|nd|rd|th)?\b",
        r"\b(\d{1,2})[/\-](\d{1,2})(?:[/\-](\d{2,4}))?\b",
    ]
    for pat in date_patterns:
        m = re.search(pat, q)
        if m:
            # Try to parse the date
            try:
                date_str = m.group(0)
                # Simple date extraction
                day = int(re.search(r"\d{1,2}", date_str).group())
                month_map = {"jan":1,"feb":2,"mar":3,"apr":4,"may":5,"jun":6,"jul":7,"aug":8,"sep":9,"oct":10,"nov":11,"dec":12}
                month = None
                for name, num in month_map.items():
                    if name in q:
                        month = num
                        break
                if month:
                    year = now.year
                    start_dt = datetime(year, month, day)
                    end_dt = start_dt + timedelta(days=1)
                    return (start_dt, end_dt, f"on {date_str}")
            except Exception:
                pass

    # Fallback to parse_recency_days for "last N days/weeks/months"
    days = parse_recency_days(query, default_days=14)
    if days != 14:  # non-default means we found a pattern
        start_dt = now - timedelta(days=days)
        return (start_dt, now, f"past {days} days")

    return None


def get_thematic_review(corpus: List[Dict[str, Any]], days: int = 14) -> Dict[str, Any]:
    """Filters notes by modification/creation within the recency window and groups by domain & tags."""
    cutoff_time = datetime.now() - timedelta(days=days)
    recent_notes = []

    for doc in corpus:
        # Check mtime or created_date
        doc_dt = None
        if doc.get("created_date"):
            try:
                doc_dt = datetime.strptime(doc["created_date"][:10], "%Y-%m-%d")
            except Exception:
                pass
        if not doc_dt and doc.get("mtime"):
            doc_dt = datetime.fromtimestamp(doc["mtime"])

        if doc_dt and doc_dt >= cutoff_time:
            recent_notes.append(doc)

    if not recent_notes:
        return {
            "found": False,
            "days": days,
            "message": f"No notes or thoughts captured in the past {days} days."
        }

    # Group by domain
    domain_groups: Dict[str, List[Dict[str, Any]]] = {}
    tag_counts: Dict[str, int] = {}

    for doc in recent_notes:
        dom = doc["domain"]
        domain_groups.setdefault(dom, []).append(doc)
        for t in doc.get("tags", []):
            if t.lower() not in ["wiki", "topic"]:
                tag_counts[t] = tag_counts.get(t, 0) + 1

    top_tags = sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)[:5]
    top_tags_str = ", ".join(f"#{t}" for t, _ in top_tags) if top_tags else "General notes"

    lines = [f"📅 Recent Thinking (Past {days} days - {len(recent_notes)} notes):", f"🏷️ Active Focus: {top_tags_str}", ""]
    for dom, notes in domain_groups.items():
        lines.append(f"📁 {dom}:")
        for n in notes:
            lines.append(f"  • [[{n['title']}]] ({n['epistemic_status']}) — {n['summary'][:110]}...")
        lines.append("")

    return {
        "found": True,
        "days": days,
        "count": len(recent_notes),
        "text": "\n".join(lines).strip(),
        "recent_notes": [n["title"] for n in recent_notes]
    }


def detect_idea_collision(query: str, corpus: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Strictly proposal-only collision and trade-off detector against existing vault notes."""
    q_lower = query.lower()

    # Domain contradiction heuristics
    collision_patterns = [
        {
            "trigger": r"\bhigh(er)?\s+(gate\s+resistor|gate\s+resistance|rg)\b",
            "search_term": "gate driver",
            "tension": "Higher gate resistance dampens parasitic oscillation and lowers EMI, but prolongs the MOSFET switching transition time and increases switching thermal losses.",
            "synthesis": "Verify whether switching losses at your operational PWM frequency stay within the transistor's safe thermal dissipation margin."
        },
        {
            "trigger": r"\blow(er)?\s+(gate\s+resistor|gate\s+resistance|rg)\b",
            "search_term": "gate driver",
            "tension": "Lower gate resistance speeds up switching transitions and slashes switching losses, but induces sharp dV/dt and di/dt voltage ringing and EMI across PCB parasitic inductance.",
            "synthesis": "Consider a series ferrite bead or split asymmetric turn-on/turn-off diodes to maintain fast turn-off while suppressing turn-on overshoot."
        },
        {
            "trigger": r"\b(high(-|\s+)?side\s+switching\s+frequency|high(er)?\s+(pwm|switching)\s+frequency)\b",
            "search_term": "pwm frequency",
            "tension": "Higher PWM switching frequency pushes audible coil whine out of human hearing (>20 kHz) and reduces current ripple, but scales switching dissipation linearly.",
            "synthesis": "Check PWM Frequency Guide recommendation (16 kHz to 32 kHz) against gate drive power capabilities and heatsink capacity."
        },
        {
            "trigger": r"\blow(er)?\s+(pwm|switching|frequency)\b",
            "search_term": "pwm frequency",
            "tension": "Lower PWM frequency reduces inverter thermal dissipation, but can induce severe audible acoustic coil whine and higher current ripple in low-inductance BLDC motor coils.",
            "synthesis": "Ensure the current loop sample rate and phase current ripple stay within acceptable motor torque ripple bounds."
        },
        {
            "trigger": r"\b(sensorless|back-emf|sliding\s+mode)\b",
            "search_term": "field-oriented control",
            "tension": "Sensorless back-EMF estimation provides zero cost sensor hardware, but produces zero signal at stall or low speeds, causing startup jitter compared to sensored QEI feedback.",
            "synthesis": "Evaluate high-frequency injection (HFI) or open-loop forced commutation during the startup ramp before transitioning to closed-loop FOC."
        }
    ]

    for rule in collision_patterns:
        if re.search(rule["trigger"], q_lower):
            # Find best matching note for the trade-off
            target_notes = [d for d in corpus if rule["search_term"] in d["title"].lower() or rule["search_term"] in d["summary"].lower()]
            if not target_notes:
                # Fallback to BM25 search
                search_res = search_vault(rule["search_term"], corpus, top_k=1)
                if search_res:
                    target_notes = [search_res[0][1]]

            if target_notes:
                target_doc = target_notes[0]
                return {
                    "has_collision": True,
                    "query": query,
                    "conflicting_note": target_doc["title"],
                    "note_date": target_doc.get("created_date", "Recorded"),
                    "note_status": target_doc.get("epistemic_status", "Observation"),
                    "point_of_tension": rule["tension"],
                    "proposed_synthesis": rule["synthesis"]
                }

    # General concept exploration check
    results = search_vault(query, corpus, top_k=2)
    if results and results[0][0] >= 3.0:
        top_doc = results[0][1]
        return {
            "has_collision": False,
            "has_prior_art": True,
            "query": query,
            "note_title": top_doc["title"],
            "note_status": top_doc.get("epistemic_status", "Observation"),
            "note_summary": top_doc["summary"],
            "personal_context": top_doc.get("personal_context", "")
        }

    return None


def classify_query_cardinality(query: str) -> str:
    """Classify whether a query needs pinpoint synthesis or an aggregated inventory.

    Returns: "pinpoint" | "inventory"
    """
    q = query.lower().strip()

    # Pinpoint triggers: queries asking about a specific topic, fact, mechanism, or check
    pinpoint_patterns = [
        r"\b(?:what\s+(?:do|did|should)\s+i\s+(?:need\s+to\s+)?(?:check|verify|investigate|look\s+into|inspect|review))\b",
        r"\b(?:check|verify|investigate|look\s+into|inspect|review)\b",
        r"\b(?:what\s+(?:is|are|was|were)\s+(?:the\s+)?(?:value|resistance|voltage|current|frequency|size|part|model|number|code|spec|setting|parameter))\b",
        r"\b(?:why\s+(?:did|does|do|is|are|was|were))\b",
        r"\b(?:how\s+(?:does|do|did|is|are|was|were))\b",
        r"\b(?:when\s+(?:did|do|does|is|are|was|were))\b",
        r"\b(?:where\s+(?:is|are|was|were|did))\b",
        r"\b(?:which\s+(?:one|note|file|document))\b",
        r"\b(?:explain|describe|detail|elaborate)\b",
        r"\b(?:for|about|on|regarding)\s+[\w\s-]{3,}\b",
    ]
    for pat in pinpoint_patterns:
        if re.search(pat, q):
            return "pinpoint"

    # Inventory triggers: explicit collection, rollup, or multi-item aggregation prompts
    inventory_patterns = [
        r"\b(?:what\s+(?:are|were)\s+(?:all|some|the)\s+(?:things|items|tasks?|errands?|projects?|notes?|ideas?|supplies?|shopping|purchases?|gifts?))\b",
        r"\b(?:list|enumerate|show\s+me\s+(?:all|every|any))\b",
        r"\b(?:what\s+(?:do|did)\s+i\s+(?:need|have|mention|say)\s+(?:to\s+)?(?:buy|get|pick\s+up))\b",
        r"\b(?:what\s+did\s+i\s+mention\s+(?:wanting|want|needing|needing?\s+to))\b",
        r"\b(?:what\s+(?:projects?|tasks?|items?|things?)\s+(?:are|were)\s+(?:currently\s+)?(?:blocked|pending|open|unresolved|incomplete|left))\b",
        r"\b(?:give\s+me\s+(?:a\s+)?(?:list|summary|overview|rollup|inventory))\b",
        r"\b(?:anything\s+else\s+i\s+(?:mentioned?|said|noted?))\b",
        r"\b(?:what\s+else|show\s+everything|all\s+the)\b",
        r"\btasks?\b.*?\bpending\b",
        r"\bpending\b.*?\btasks?\b",
    ]
    for pat in inventory_patterns:
        if re.search(pat, q):
            return "inventory"

    # Default to pinpoint for high precision on personal vault notes
    return "pinpoint"


def get_1hop_neighbors(seed_docs: List[Dict[str, Any]], corpus: List[Dict[str, Any]], max_hops: int = 1) -> List[Dict[str, Any]]:
    """Extracts 1-hop connected notes from seed documents via wikilinks.

    For each seed doc:
    - Collects outlinks: [[wikilinks]] within the seed note body
    - Collects backlinks: all corpus notes that link to the seed title

    Returns deduplicated list of neighbor docs not already in seeds.
    """
    if not seed_docs or max_hops < 1:
        return []

    seed_titles = {doc["title"] for doc in seed_docs}
    neighbor_titles = set()
    title_to_doc = {doc["title"]: doc for doc in corpus}

    for seed in seed_docs:
        seed_title = seed["title"]

        # Outlinks: extract [[wikilinks]] from seed content
        content = seed.get("content", "")
        outlinks = set(re.findall(r"\[\[(.*?)\]\]", content))
        outlinks = {link.split("|")[0].strip() for link in outlinks}
        neighbor_titles.update(outlinks)

        # Backlinks: find all docs that mention this seed title
        for doc in corpus:
            if doc["title"] == seed_title:
                continue
            doc_content = doc.get("content", "")
            if f"[[{seed_title}]]" in doc_content or seed_title in doc_content:
                neighbor_titles.add(doc["title"])

    # Remove seeds themselves and return neighbor docs
    neighbors = []
    seen = set()
    for title in neighbor_titles:
        if title in seed_titles or title in seen:
            continue
        if title in title_to_doc:
            neighbors.append(title_to_doc[title])
            seen.add(title)

    return neighbors[:10]  # cap neighbors to prevent context explosion


def get_open_loops(corpus: List[Dict[str, Any]]) -> Dict[str, Any]:
    unresolved_statuses = {"Hypothesis / Opinion", "Open Question"}
    open_notes = [
        d for d in corpus
        if d.get("epistemic_status") in unresolved_statuses
        and d.get("note_status") not in {"completed", "archived"}
    ]

    if not open_notes:
        return {
            "found": True,
            "count": 0,
            "answer": "🎉 No open loops or unresolved hypotheses found in the vault! All indexed notes are verified conclusions or empirical observations.",
            "sources": []
        }

    # Group by domain
    domain_groups: Dict[str, List[Dict[str, Any]]] = {}
    for doc in open_notes:
        dom = doc.get("domain", "General")
        domain_groups.setdefault(dom, []).append(doc)

    lines = [
        f"📋 Open Loops & Untested Hypotheses ({len(open_notes)} items pending):",
        ""
    ]

    for dom, notes in domain_groups.items():
        lines.append(f"📁 {dom}:")
        for n in notes:
            created = n.get("created_date", "")
            date_str = f"Logged: {created}" if created else "Pending bench test"
            summary_snip = n.get("summary", "").strip()
            if len(summary_snip) > 130:
                summary_snip = summary_snip[:127] + "..."
            lines.append(f"  • [[{n['title']}]] — *{n['epistemic_status']}* ({date_str})")
            if summary_snip and summary_snip != "No summary available.":
                lines.append(f"    ↳ {summary_snip}")
        lines.append("")

    return {
        "found": True,
        "count": len(open_notes),
        "answer": "\n".join(lines).strip(),
        "sources": [n["title"] for n in open_notes]
    }


def query_vault(
    query: str,
    top_k: int = 3,
    conversation_history: Optional[List[Dict[str, str]]] = None,
    *,
    record_chat_turns: bool = True,
) -> Dict[str, Any]:
    """Smart dispatcher handling Open Loops, Thematic Review, Idea Collision, and Direct Retrieval."""
    cfg = load_vault_config()
    default_recency = cfg.get("recency_days", 14)
    corpus = index_vault()

    # Normalize conversation_history to standard {"role": ..., "text": ...} format
    normalized_history: List[Dict[str, str]] = []
    if conversation_history:
        for turn in conversation_history:
            if isinstance(turn, dict):
                normalized_history.append({
                    "role": turn.get("role", "user"),
                    "text": turn.get("text", ""),
                })
            elif isinstance(turn, (list, tuple)) and len(turn) >= 2:
                normalized_history.append({"role": str(turn[0]), "text": str(turn[1])})
            else:
                normalized_history.append({"role": "user", "text": str(turn)})
    chat_turns = normalized_history if normalized_history else (load_query_session().get("turns") or [])

    q_lower = query.lower()

    # Intent 0: Open Loops Query Engine
    # Phrases: open loops, unresolved, what's left to test, pending questions, untested hypotheses, what needs testing, open questions
    open_loops_patterns = [
        r"\b(?:open\s*loops?|unresolved|what'?s\s*left\s*to\s*test|pending\s+questions?|untested\s*hypothes(?:is|es)|what\s*needs\s*testing|open\s+questions?)\b"
    ]
    if any(re.search(pat, q_lower) for pat in open_loops_patterns):
        loops_res = get_open_loops(corpus)
        return {
            "intent": "open_loops",
            "found": loops_res["found"],
            "count": loops_res.get("count", 0),
            "answer": loops_res["answer"],
            "sources": loops_res.get("sources", [])
        }

    # Intent 1: Thematic Review ("what have I been thinking about [lately / past X days]")
    if any(k in q_lower for k in ["thinking about lately", "thinking about recently", "thought about lately", "what have i been thinking", "what have i thought", "recent thoughts", "past few days", "lately"]):
        days = parse_recency_days(query, default_days=default_recency)
        review = get_thematic_review(corpus, days=days)
        if review["found"]:
            return {
                "intent": "thematic_review",
                "found": True,
                "answer": review["text"],
                "sources": review["recent_notes"]
            }
        else:
            return {
                "intent": "thematic_review",
                "found": False,
                "answer": review["message"],
                "sources": []
            }

    # Intent 2: Idea Collision & Prior Art ("have I thought about X?", "does X conflict with my notes?", "check collision on X")
    is_collision_query = any(k in q_lower for k in ["collision", "conflict", "contradict", "tension", "have i thought about", "have i explored", "did i ever think"])
    if is_collision_query:
        # Extract core topic
        core_query = re.sub(r"^(?:ask:\s*|/ask\s*)?(?:have i thought about|have i explored|did i ever think about|check collision on|does\s+|is there a collision on)\s*", "", query, flags=re.IGNORECASE).strip(" ?.")
        col_res = detect_idea_collision(core_query or query, corpus)

        if col_res and col_res.get("has_collision"):
            rep = (
                f"⚡ Conceptual Collision Detected:\n"
                f"- New Thought: {core_query or query}\n"
                f"- Conflicting Note: [[{col_res['conflicting_note']}]] (Logged: {col_res['note_date']} as {col_res['note_status']})\n"
                f"- Point of Tension: {col_res['point_of_tension']}\n\n"
                f"💡 Proposed Synthesis:\n"
                f"{col_res['proposed_synthesis']}"
            )
            return {
                "intent": "collision",
                "found": True,
                "answer": rep,
                "sources": [col_res['conflicting_note']]
            }
        elif col_res and col_res.get("has_prior_art"):
            rep = (
                f"🧠 Prior Vault Thought Found:\n"
                f"- Topic: [[{col_res['note_title']}]] ({col_res['note_status']})\n"
                f"- Summary: {col_res['note_summary']}\n"
            )
            if col_res["personal_context"]:
                rep += f"- Personal Context: {col_res['personal_context']}\n"
            rep += f"\n💡 No direct contradictions detected. New concept can be filed as complementary."
            return {
                "intent": "collision",
                "found": True,
                "answer": rep,
                "sources": [col_res['note_title']]
            }

    # Intent 3: Conversational Multi-Note Retrieval & Session Follow-up
    session = load_query_session()
    is_followup = is_rejection_or_more_followup(query)
    shown_titles: List[str] = []

    if is_followup and (datetime.now().timestamp() - session.get("timestamp", 0)) < 3600:
        shown_titles = session.get("shown_titles", [])
        effective_query = clean_query_text(query) or session.get("last_query", "") or query
    else:
        effective_query = clean_query_text(query) or query

    # Filter out ambient noise / empty test stubs
    noise_titles = {"Test Memo", "Voice Memo Ambient Noise", "That Last Voice Memo Was Not Meant To", "test delta ingest", "Automated Vault Voice & Intake Verification", "Automated Voice Intake Pipeline Testing"}
    filtered_corpus = [d for d in corpus if d["title"] not in noise_titles]

    # Keep completed task notes searchable for history, but out of requests for current to-dos.
    active_task_request = any(re.search(pat, q_lower) for pat in (
        r"\b(?:need|needed)\s+to\s+(?:take\s+care\s+of|get|do|finish)\b",
        r"\bon\s+(?:my|the)\s+(?:to[- ]?do\s+)?list\b",
        r"\b(?:things?|items?|tasks?)\b.{0,100}\b(?:left\s+to\s+do|get\s+done|need(?:ed)?\s+to)\b",
    ))
    completed_task_request = any(re.search(pat, q_lower) for pat in (
        r"\b(?:completed|finished|done)\s+(?:tasks?|items?|things?)\b",
        r"\bwhat\s+have\s+i\s+(?:completed|finished|done)\b",
    ))
    if active_task_request and not completed_task_request:
        filtered_corpus = [
            doc for doc in filtered_corpus
            if not (
                doc.get("note_status") in {"completed", "archived"}
                and (
                    doc.get("domain", "").lower().startswith(("life/tasks", "life/shopping"))
                    or {tag.lower() for tag in doc.get("tags", [])} & {"tasks", "shopping"}
                )
            )
        ]

    # =========================================================================
    # Phase A: Universal Temporal Grounding
    # =========================================================================
    timeframe = resolve_timeframe(query)
    timeframe_label = ""
    if timeframe:
        start_dt, end_dt, label = timeframe
        timeframe_label = f"from {label}"
        # For explicit time queries, pre-filter corpus to the window for ranking
        is_explicit_time = any(k in q_lower for k in ["today", "yesterday", "this week", "last week", "earlier this week", "over the weekend", "on "])
        if is_explicit_time:
            filtered_corpus = [
                d for d in filtered_corpus
                if (datetime.strptime(d["created_date"][:10], "%Y-%m-%d") if d.get("created_date") else datetime.fromtimestamp(d.get("mtime", 0))) >= start_dt
            ]

    # =========================================================================
    # Phase B: Query Cardinality Classification
    # =========================================================================
    cardinality = classify_query_cardinality(query)
    if cardinality == "inventory":
        top_k = 10
        score_floor = 1.0  # lower floor for broader recall
    else:
        top_k = 3
        score_floor = 3.0  # higher floor for precise answers

    # =========================================================================
    # Phase C: 1-Hop Graph Traversal (applied after initial BM25 seeds)
    # =========================================================================
    # Initial BM25 search
    seed_results = search_vault(effective_query, filtered_corpus, top_k=top_k, timeframe=timeframe)
    if not seed_results and effective_query != query:
        seed_results = search_vault(query, filtered_corpus, top_k=top_k, timeframe=timeframe)

    # Extract seed docs and find 1-hop neighbors
    seed_docs = [doc for _, doc in seed_results]
    neighbor_docs = get_1hop_neighbors(seed_docs, corpus, max_hops=1)

    # Combine seeds + neighbors, deduplicate by title
    combined_docs = seed_docs[:]
    seen_titles = {doc["title"] for doc in combined_docs}
    for doc in neighbor_docs:
        if doc["title"] not in seen_titles and doc["title"] not in noise_titles:
            combined_docs.append(doc)
            seen_titles.add(doc["title"])

    # If follow-up or broad query, include more recent notes
    if is_followup or (timeframe and len(combined_docs) < 3):
        existing_titles = {d["title"] for d in combined_docs}
        for d in sorted(filtered_corpus, key=lambda x: x.get("mtime", 0), reverse=True):
            if d["title"] not in existing_titles and d["title"] not in noise_titles:
                combined_docs.append(d)
                existing_titles.add(d["title"])
            if len(combined_docs) >= (15 if cardinality == "inventory" else 8):
                break

    # Exclude already-shown notes if this is a "no, not that one / what else?" follow-up
    if is_followup and shown_titles:
        unseen = [d for d in combined_docs if d["title"] not in shown_titles]
        if unseen:
            combined_docs = unseen

    if not combined_docs:
        return {
            "intent": "direct_lookup",
            "found": False,
            "answer": "I checked through the rest of your vault notes, and didn't find any other matching items on that topic.",
            "sources": []
        }

    # =========================================================================
    # Phase B: Dynamic selection based on cardinality
    # =========================================================================
    if cardinality == "inventory":
        selected_docs = combined_docs[:10]
    else:
        # Pinpoint: take top 2-3 from combined (seeds first, then neighbors)
        selected_docs = combined_docs[:3]

    # Update session state so follow-up "not that one" skips what we just showed
    updated_shown = list(dict.fromkeys((shown_titles if is_followup else []) + [d["title"] for d in selected_docs]))
    save_query_session(effective_query, updated_shown)

    # =========================================================================
    # Synthesis with cardinality-aware formatting
    # =========================================================================
    conv_answer = None
    try:
        from local_llm_engine import synthesize_conversational_answer
        conv_answer = synthesize_conversational_answer(
            user_query=query,
            candidate_docs=selected_docs,
            is_followup_rejection=is_followup,
            timeframe_label=timeframe_label,
            chat_turns=chat_turns,
            cardinality=cardinality,
        )
    except Exception:
        pass

    if not conv_answer:
        if cardinality == "inventory":
            bullet_lines = [f"- [[{d['title']}]] — {(d.get('summary') or d.get('content') or '')[:1200]}" for d in selected_docs]
            conv_answer = f"📋 **Inventory** ({len(selected_docs)} items {timeframe_label or 'in your vault'}):\n\n" + "\n\n".join(bullet_lines)
        else:
            bullet_lines = [f"{i}. **{d['title']}** — {(d.get('summary') or d.get('content') or '')[:1200]}" for i, d in enumerate(selected_docs, 1)]
            conv_answer = f"Here is the note {timeframe_label or 'from your vault'} that best matches:\n\n" + "\n\n".join(bullet_lines)

    if record_chat_turns:
        append_chat_turns(query, conv_answer)

    source_meta = []
    for doc in selected_docs:
        created_str = doc.get("created_date", "")
        if created_str:
            source_meta.append(f"[[{doc['title']}]] (Logged: {created_str})")
        else:
            source_meta.append(f"[[{doc['title']}]]")

    return {
        "intent": "direct_lookup",
        "found": True,
        "score": seed_results[0][0] if seed_results else 0,
        "answer": conv_answer,
        "sources": [doc["title"] for doc in selected_docs],
        "source_meta": source_meta,
        "cardinality": cardinality,
    }


def main():
    # Configure stdout UTF-8 encoding support on Windows consoles
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    corpus = index_vault()

    if len(sys.argv) > 1 and sys.argv[1] == "--collision":
        query = " ".join(sys.argv[2:])
        col_res = detect_idea_collision(query, corpus)
        if col_res and col_res.get("has_collision"):
            print("\n" + "=" * 66)
            print("⚡ CONCEPTUAL COLLISION DETECTED (PROPOSAL-ONLY)")
            print("=" * 66)
            print(f"- New Thought: {query}")
            print(f"- Conflicting Note: [[{col_res['conflicting_note']}]] (Logged: {col_res['note_date']} as {col_res['note_status']})")
            print(f"- Point of Tension: {col_res['point_of_tension']}")
            print(f"\n💡 Proposed Synthesis:\n{col_res['proposed_synthesis']}")
            print("=" * 66 + "\n")
        elif col_res and col_res.get("has_prior_art"):
            print("\n" + "=" * 66)
            print("🧠 PRIOR VAULT THOUGHT FOUND")
            print("=" * 66)
            print(f"- Note: [[{col_res['note_title']}]] ({col_res['note_status']})")
            print(f"- Summary: {col_res['note_summary']}")
            print(f"- Personal Context: {col_res['personal_context']}")
            print("💡 No direct contradiction detected.")
            print("=" * 66 + "\n")
        else:
            print("\nNo direct collisions or prior art found for that thought.")
        return

    if len(sys.argv) > 1:
        query = " ".join(sys.argv[1:])
        res = query_vault(query, top_k=3)
        print("\n" + "=" * 66)
        print(f"[ASK MY VAULT] Query: \"{query}\"")
        print("=" * 66)
        print(res["answer"])
        if res.get("sources"):
            print("\n📚 Sources:")
            for s in res["sources"]:
                print(f"  - [[{s}]]")
        print("=" * 66 + "\n")
    else:
        print("--- Ask My Vault (Interactive Local Search & Collision Engine) ---")
        print("Type your query or 'exit' / 'q' to quit.\n")
        while True:
            try:
                query = input("Ask Vault > ").strip()
                if not query or query.lower() in ["exit", "q", "quit"]:
                    break
                res = query_vault(query, top_k=3)
                print("\n" + "=" * 66)
                print(res["answer"])
                if res.get("sources"):
                    print("\n📚 Sources:")
                    for s in res["sources"]:
                        print(f"  - [[{s}]]")
                print("=" * 66 + "\n")
            except (KeyboardInterrupt, EOFError):
                print("\nExiting Ask My Vault.")
                break


if __name__ == "__main__":
    from local_llm_engine import llm_task_session
    with llm_task_session("ask_cli"):
        main()
