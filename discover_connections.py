#!/usr/bin/env python3
"""
discover_connections.py

Semantic Link Discovery ("Orphan Connector") for Obsidian Vault.

Capabilities:
  1. Scans all concept notes across 01_Wiki/ (extracting title, folder, tags, and key terms).
  2. Identifies all existing outbound and inbound [[wikilinks]].
  3. Detects note pairs across the vault that:
     - Share 1+ matching technical keywords or tags, OR share a topic hierarchy.
     - Have ZERO direct [[wikilinks]] connecting them.
  4. Uses the local LLM to verify semantic relatedness of candidate pairs.
  5. Formats up to 8 suggested unexplored linkages with conceptual rationale.
  6. Automatically writes or updates a '### 🔗 Unexplored Connections' callout block
     inside 00_Dashboard/Wiki_Board.md.
"""

import json
import os
import re
import sys
from typing import Dict, List, Set, Any, Tuple

VAULT_DIR = os.path.dirname(os.path.abspath(__file__))
WIKI_DIR = os.path.join(VAULT_DIR, "01_Wiki")
BOARD_FILE = os.path.join(VAULT_DIR, "00_Dashboard", "Wiki_Board.md")

STOP_WORDS = {
    "the", "a", "an", "is", "and", "or", "to", "in", "of", "for", "with", "on", "at",
    "by", "from", "up", "about", "into", "over", "after", "it", "this", "that", "these",
    "those", "are", "was", "were", "be", "been", "being", "have", "has", "had", "do",
    "does", "did", "can", "could", "should", "would", "wiki", "topic", "seedling",
    "web-clipper", "audio-memo", "ocr-diagram",
    # Common verbs/prepositions/adjectives that are not conceptually meaningful
    "going", "getting", "doing", "making", "coming", "looking", "working", "getting",
    "really", "very", "much", "some", "sort", "mething", "sometimes", "often", "always",
    "just", "like", "love", "hate", "want", "need", "know", "think", "feel", "see",
    "look", "seem", "appear", "become", "seems", "looks", "core", "functional",
    "architecture", "system", "systems", "overview", "general",
}

# Topic hierarchy: parent -> children
TOPIC_HIERARCHY = {
    "motors": ["bldc", "stepper", "servo", "actuator", "rotor", "stator", "torque", "encoder"],
    "power": ["inverter", "buck", "boost", "flyback", "mosfet", "gate driver", "h-bridge", "pwm"],
    "control": ["sensorless", "foc", "pid", "feedback", "regulator", "closed loop"],
    "robotics": ["arm", "gripper", "mobile", "drone", "manipulator"],
    "shopping": ["hanger", "body wash", "face wipe", "saline", "pharmacy", "store"],
    "health": ["medicine", "doctor", "dentist", "vitamin", "gym", "workout"],
}

# Folder alias mapping for hierarchy
FOLDER_ALIASES = {
    "hardware/power_electronics": "power",
    "hardware/motors_and_actuators": "motors",
    "hardware/sensors": "control",
    "systems/robotics": "robotics",
    "life/shopping": "shopping",
    "life/health": "health",
}


def extract_terms(text: str) -> Set[str]:
    """Extracts distinctive lower-case keyword terms."""
    clean = re.sub(r"[^\w\s-]", " ", text.lower())
    words = clean.split()
    return {w for w in words if len(w) >= 4 and w not in STOP_WORDS}


def get_topic_hierarchy(folder: str, terms: Set[str]) -> Set[str]:
    """Returns ancestor topics for a note based on folder and terms."""
    ancestors = set()
    folder_key = folder.lower().replace("\\", "/").replace(" ", "_")
    for alias, parent in FOLDER_ALIASES.items():
        if alias in folder_key:
            ancestors.add(parent)
            break
    for term in terms:
        for parent, children in TOPIC_HIERARCHY.items():
            if term in children or term == parent:
                ancestors.add(parent)
                break
    return ancestors


def compute_corpus_idf(notes: Dict[str, Dict[str, Any]]) -> Dict[str, float]:
    """Compute IDF for terms across the vault. High-frequency structural terms get near-zero weight."""
    N = max(len(notes), 1)
    doc_freq: Dict[str, int] = {}
    for n in notes.values():
        for t in n.get("terms", set()) | n.get("tags", set()):
            doc_freq[t] = doc_freq.get(t, 0) + 1

    idf: Dict[str, float] = {}
    for term, df in doc_freq.items():
        # Terms appearing in >20% of notes are structural boilerplate
        if df / N > 0.20:
            idf[term] = 0.05
        else:
            idf[term] = 1.0
    return idf


def scan_notes() -> Dict[str, Dict[str, Any]]:
    """Gathers metadata, tags, wikilinks, and keywords for each note in 01_Wiki/."""
    notes = {}
    if not os.path.exists(WIKI_DIR):
        return notes

    for root, _, files in os.walk(WIKI_DIR):
        for f in files:
            if not f.endswith(".md"):
                continue
            path = os.path.join(root, f)
            title = os.path.splitext(f)[0]
            rel_folder = os.path.relpath(root, WIKI_DIR).replace("\\", "/")

            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    content = fh.read()
            except Exception:
                content = ""

            # Extract existing wikilinks
            raw_links = re.findall(r"\[\[(.*?)\]\]", content)
            wikilinks = {link.split("|")[0].strip() for link in raw_links}

            # Extract tags
            tags = set()
            tag_match = re.search(r"tags:\s*\[(.*?)\]", content)
            if tag_match:
                tags = {t.strip().strip("'\"\"").lower() for t in tag_match.group(1).split(",") if t.strip()}

            # Extract summary
            summary = ""
            sum_match = re.search(r"##\s+Quick Summary\s*\r?\n>\s*([^\r\n]+)", content)
            if sum_match:
                summary = sum_match.group(1).strip()

            # Terms from title, summary, and principles
            terms = extract_terms(title) | extract_terms(summary)
            mech_match = re.search(r"##\s+Key Principles & Mechanisms\s*\r?\n(.*?)(?=\r?\n##|\Z)", content, re.DOTALL)
            if mech_match:
                terms |= extract_terms(mech_match.group(1))

            notes[title] = {
                "title": title,
                "folder": rel_folder,
                "path": path,
                "wikilinks": wikilinks,
                "tags": tags - STOP_WORDS,
                "terms": terms,
                "summary": summary,
                "content": content[:2000],  # first 2000 chars for LLM context
            }

    return notes


def find_candidate_pairs(notes: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Generates candidate note pairs with shared concepts but no direct wikilink."""
    note_titles = list(notes.keys())
    candidate_pairs = []
    corpus_idf = compute_corpus_idf(notes)

    for i in range(len(note_titles)):
        for j in range(i + 1, len(note_titles)):
            t1 = note_titles[i]
            t2 = note_titles[j]
            n1 = notes[t1]
            n2 = notes[t2]

            # Skip if direct link already exists in either direction
            if t2 in n1["wikilinks"] or t1 in n2["wikilinks"]:
                continue

            # L1 Domain Boundary Penalties:
            # Life/* ↔ Hardware/* or Systems/* require an extremely high relevance bar.
            # Suppress cross-domain candidate generation unless a hardware note specifically
            # mentions a personal task / life concept, or vice versa.
            folder1 = n1.get("folder", "").lower()
            folder2 = n2.get("folder", "").lower()
            life_domains = {"life", "life/shopping", "life/health"}
            tech_domains = {"hardware", "hardware/power_electronics", "hardware/motors_and_actuators", "hardware/sensors", "systems", "systems/robotics"}
            is_life1 = any(folder1.startswith(ld) for ld in life_domains)
            is_life2 = any(folder2.startswith(ld) for ld in life_domains)
            is_tech1 = any(folder1.startswith(td) for td in tech_domains)
            is_tech2 = any(folder2.startswith(td) for td in tech_domains)
            if (is_life1 and is_tech2) or (is_life2 and is_tech1):
                # Require explicit life-tech bridge terms to even consider the pair
                bridge_terms = {"control", "driver", "sensor", "feedback", "pid", "foc", "inverter", "motor", "gate", "mosfet", "bldc", "encoder", "imu", "regulator", "pwm", "h-bridge"}
                if not (n1["terms"] & n2["terms"] & bridge_terms):
                    continue

            # Shared keywords and tags
            shared_tags = n1["tags"] & n2["tags"]
            shared_terms = (n1["terms"] & n2["terms"]) | shared_tags

            # Apply corpus IDF weighting: suppress high-frequency structural terms
            weighted_shared = set()
            for term in shared_terms:
                weight = corpus_idf.get(term, 1.0)
                if weight >= 0.5:  # drop near-zero IDF terms
                    weighted_shared.add(term)

            # Topic hierarchy match
            ancestors1 = get_topic_hierarchy(n1["folder"], n1["terms"])
            ancestors2 = get_topic_hierarchy(n2["folder"], n2["terms"])
            shared_ancestors = ancestors1 & ancestors2

            # Score: require at least 2 weighted shared terms for non-ancestor pairs,
            # or 1 weighted term if they share a topic ancestor
            if len(weighted_shared) >= 2 or (len(weighted_shared) >= 1 and shared_ancestors):
                score = len(weighted_shared) * 2 + len(shared_tags) * 3 + len(shared_ancestors) * 5
                candidate_pairs.append({
                    "note1": t1,
                    "folder1": n1["folder"],
                    "note2": t2,
                    "folder2": n2["folder"],
                    "shared": sorted(list(weighted_shared | shared_ancestors)),
                    "shared_tags": sorted(list(shared_tags)),
                    "score": score,
                    "summary1": n1.get("summary", ""),
                    "summary2": n2.get("summary", ""),
                    "content1": n1.get("content", ""),
                    "content2": n2.get("content", ""),
                })

    candidate_pairs.sort(key=lambda x: x["score"], reverse=True)
    return candidate_pairs


def llm_verify_connections(pairs: List[Dict[str, Any]], max_to_verify: int = 20) -> List[Dict[str, Any]]:
    """Uses the local LLM to verify semantic relatedness of candidate pairs in batch."""
    try:
        from local_llm_engine import _post_chat_completion, ensure_tiny_llm_server
    except ImportError:
        return pairs[:8]

    if not ensure_tiny_llm_server():
        return pairs[:8]

    # Batch top candidates into one LLM call
    top_pairs = pairs[:max_to_verify]
    prompt_lines = [
        "You are a strict knowledge graph critic for an Obsidian vault.",
        "Your job is to REJECT bad connections and only approve genuinely informative links.",
        "",
        "SCORING RULES (follow exactly):",
        "0-3: Unrelated. Reject connections based merely on shared category, broad utility, or generic traits.",
        "   Examples to REJECT: 'both are physical objects', 'both are items to purchase', 'both are functional', 'both are part of life'.",
        "   Do not approve links just because both notes mention shopping, architecture, core concepts, or personal tasks.",
        "4-6: Weakly related. Approve only if they share a specific technique, component, or principle.",
        "7-10: Strongly related. Approve only if one note directly informs, depends on, or technically deepens the other.",
        "",
        "Respond ONLY as JSON array:",
        '[{"note1":"...","note2":"...","score":0-10,"rationale":"..."}]',
        "",
        "Pairs to evaluate:",
    ]
    for p in top_pairs:
        prompt_lines.append(f"- {p['note1']} ({p['folder1']}) <-> {p['note2']} ({p['folder2']})")
        if p.get("summary1") and p.get("summary2"):
            prompt_lines.append(f"  Summary1: {p['summary1'][:100]}")
            prompt_lines.append(f"  Summary2: {p['summary2'][:100]}")

    prompt = "\n".join(prompt_lines)

    raw = _post_chat_completion(
        [{"role": "user", "content": prompt}],
        temperature=0.2,
        max_tokens=600,
        timeout=35.0,
    )

    if not raw:
        return pairs[:8]

    # Parse LLM response
    try:
        think_end = raw.find("</think>")
        if think_end != -1:
            raw = raw[think_end + len("</think>"):].strip()
        m = re.search(r"\[.*\]", raw, re.DOTALL)
        if not m:
            return pairs[:8]
        llm_results = json.loads(m.group(0))
        score_map = {}
        for item in llm_results:
            key = (item.get("note1", ""), item.get("note2", ""))
            score_map[key] = item.get("score", 0)

        # Merge LLM scores into pairs
        for p in pairs[:max_to_verify]:
            key = (p["note1"], p["note2"])
            llm_score = score_map.get(key, 0)
            p["llm_score"] = llm_score
            p["combined_score"] = p["score"] + llm_score * 2  # weight LLM judgment higher

        pairs.sort(key=lambda x: x.get("combined_score", x["score"]), reverse=True)
        return pairs[:8]
    except Exception:
        return pairs[:8]


def update_dashboard_with_connections(suggestions: List[Dict[str, Any]]) -> None:
    """Writes or replaces the '### 🔗 Unexplored Connections' block in 00_Dashboard/Wiki_Board.md."""
    if not os.path.exists(BOARD_FILE):
        return

    with open(BOARD_FILE, "r", encoding="utf-8") as f:
        board_text = f.read()

    # Build the callout block
    lines = [
        "### 🔗 Unexplored Connections",
        "> [!TIP] Semantic Orphan Connector",
        "> These notes share concepts or topic families but currently lack direct `[[wikilinks]]`:",
        ">"
    ]

    if not suggestions:
        lines.append("> *(All detected conceptual clusters across domains are currently connected!)*")
    else:
        for item in suggestions:
            terms_str = ", ".join(f"`{term}`" for term in item.get("shared", [])[:4])
            rationale = item.get("rationale", "")
            score = item.get("combined_score", item.get("score", 0))
            lines.append(f"> - [[{item['note1']}]] (`{item['folder1']}`) ↔ [[{item['note2']}]] (`{item['folder2']}`)")
            lines.append(f">   *Shared*: {terms_str} | *Strength*: {score:.0f}")
            if rationale:
                lines.append(f">   *Why*: {rationale[:120]}")

    new_block = "\n".join(lines) + "\n"

    # Regex to find existing block or insert before Topic Queue
    pattern = r"(?s)### 🔗 Unexplored Connections\r?\n>.*?(?=\r?\n###|\r?\n##|\Z)"
    if re.search(pattern, board_text):
        board_text = re.sub(pattern, new_block.strip(), board_text, count=1)
    elif "## 📥 Topic Queue" in board_text:
        board_text = board_text.replace("## 📥 Topic Queue", f"{new_block}\n## 📥 Topic Queue")
    else:
        board_text += f"\n\n{new_block}"

    with open(BOARD_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(board_text)

    print(f"[SEMANTIC DISCOVERY] Updated Wiki_Board.md with {len(suggestions)} suggested cross-domain linkages.")


def main():
    print("--- [SEMANTIC LINK DISCOVERY: ORPHAN CONNECTOR] ---")
    notes = scan_notes()
    print(f"Scanned {len(notes)} notes in 01_Wiki/.")

    candidates = find_candidate_pairs(notes)
    print(f"Found {len(candidates)} raw candidate pairs (keyword/tag/hierarchy match).")

    suggestions = llm_verify_connections(candidates, max_to_verify=20)
    print(f"Top {len(suggestions)} LLM-verified connections:")
    for s in suggestions:
        print(f"  * [[{s['note1']}]] <-> [[{s['note2']}]] (Score: {s.get('combined_score', s.get('score', 0)):.0f})")
        if s.get("shared"):
            print(f"    Shared: {', '.join(s['shared'][:5])}")

    update_dashboard_with_connections(suggestions)


if __name__ == "__main__":
    main()
