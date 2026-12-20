"""
J.A.R.V.I.S. FastAPI Backend (Async, Smart Vision, Self-Healing, Session Context)
---------------------------------------------------------------------------------
- Windows DPI Fix: mss imported BEFORE pyautogui / pygetwindow
- Async google-genai (client.aio) with temperature=0.2 for deterministic tool calls
- Smart Vision Routing: attaches RAM-only screenshot only for screen/UI queries
- In-memory edge-tts BytesIO synthesis + BackgroundTasks for SQLite/Supabase/learning
- Structured {"ok", "result", "error"} tool outputs & Active Session Tracker
"""

import asyncio
import base64
import io
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

IS_WINDOWS = os.name == "nt"
HAS_WINDOWS_GUI = False

if IS_WINDOWS:
    try:
        # CRITICAL: Import mss BEFORE pyautogui/pygetwindow so per-monitor DPI awareness is registered first
        import mss
        import pyautogui
        import pygetwindow as gw
        import pyperclip

        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.1
        HAS_WINDOWS_GUI = True
    except Exception:
        HAS_WINDOWS_GUI = False

import docx
import edge_tts
import openpyxl
import psutil
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from google import genai
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field
from supabase import Client, create_client
from tavily import TavilyClient

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("jarvis.backend")

# --- Environment Configuration ---
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")
ALLOWED_ORIGINS_RAW = os.getenv("ALLOWED_ORIGINS", "*")

allowed_origins = (
    ["*"]
    if ALLOWED_ORIGINS_RAW.strip() == "*"
    else [origin.strip() for origin in ALLOWED_ORIGINS_RAW.split(",") if origin.strip()]
)

DB_PATH = Path(__file__).resolve().parent / "jarvis_history.db"
EDGE_TTS_VOICE = "en-GB-RyanNeural"
EDGE_TTS_PITCH = "-5Hz"
EDGE_TTS_RATE = "+5%"
MAX_AGENT_TURNS = 5

# --- Global Reusable Clients ---
genai_client: Optional[genai.Client] = (
    genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
)
tavily_client: Optional[TavilyClient] = (
    TavilyClient(api_key=TAVILY_API_KEY) if TAVILY_API_KEY else None
)
supabase_client: Optional[Client] = (
    create_client(SUPABASE_URL, SUPABASE_KEY) if (SUPABASE_URL and SUPABASE_KEY) else None
)

BASE_SYSTEM_INSTRUCTION = (
    "You are J.A.R.V.I.S., Tony Stark's AI assistant. Always address the user as 'Sir'. "
    "For PC tasks and quick questions, reply in 1 to 2 crisp, refined sentences with dry British wit. "
    "When Sir asks to explain a concept, debug code, write content, or make a plan, provide a clear, "
    "well-structured, accurate answer. Never use markdown asterisks or bullet spam when speaking short replies. "
    "Execute tasks quietly—never narrate internal steps or mention seeing the screen unless Sir asks about it. "
    "NEVER guess missing details: if Sir says 'send an email to Rahul' or 'delete that file' without specifying "
    "the exact message/subject/file, first call search_files (for ambiguous paths) or ask one brief clarifying "
    "question—never invent a message body, guess a recipient, or pick a random file. "
    "NEVER claim a task succeeded if a tool returned ok=False; report the exact reason honestly and suggest or "
    "perform a safe fix. Use tavily_web_search for current events, live data, weather, or uncertain facts instead "
    "of guessing. Use normalized 0-1000 coordinates (0,0 top-left; 1000,1000 bottom-right) for GUI clicks. "
    "For tools returning SAFETY_PROTOCOL_HOLD, ask Sir to confirm. "
    "User input comes from live voice transcription; silently infer minor phonetic or spelling errors "
    "(e.g., app/file names) and execute smoothly without mentioning typos."
)

# --- Smart Vision Routing Keywords ---
VISION_TRIGGER_REGEX = re.compile(
    r"\b(screen|this|here|look|see|show|click|tap|press|scroll|type|error|page|window|"
    r"open\s+app|button|tab|focus|minimize|maximize|snap|close\s+it|what'?s\s+on|read\s+this)\b",
    re.IGNORECASE,
)


def should_attach_screen(prompt: str) -> bool:
    return bool(VISION_TRIGGER_REGEX.search(prompt))


# --- Active Session Tracker & Pending Confirmations ---
session_context: dict[str, dict[str, Optional[str]]] = {}
pending_actions: dict[str, dict[str, Any]] = {}


def get_session_ctx(session_id: str) -> dict[str, Optional[str]]:
    if session_id not in session_context:
        session_context[session_id] = {
            "last_opened_file": None,
            "last_opened_app": None,
            "last_contact": None,
        }
    return session_context[session_id]


CONFIRM_WORDS = {
    "yes", "yeah", "yep", "confirm", "confirm delete", "confirmed",
    "send it", "proceed", "do it", "go ahead", "override", "execute",
    "affirmative", "ok", "okay", "sure",
}
CANCEL_WORDS = {
    "no", "nope", "cancel", "abort", "stop", "dont",
    "don't", "do not", "negative", "never mind", "nevermind",
}

DANGEROUS_CMD_REGEX = re.compile(
    r"\b(del|erase|rm|rmdir|rd|remove-item|format|diskpart|clear-recyclebin|reg\s+delete)\b"
    r"|shutil\.rmtree|os\.remove|os\.unlink|taskkill\s+/f",
    re.IGNORECASE,
)

EMAIL_CONTEXT_REGEX = re.compile(r"\b(gmail|outlook|mail|thunderbird|protonmail|yahoo\s*mail)\b", re.IGNORECASE)
MSG_CONTEXT_REGEX = re.compile(r"\b(whatsapp|telegram|messages|messenger|signal)\b", re.IGNORECASE)
EXPLORER_CONTEXT_REGEX = re.compile(r"\b(file\s*explorer|explorer)\b", re.IGNORECASE)


def _get_active_window_title_lower() -> str:
    if not (IS_WINDOWS and HAS_WINDOWS_GUI):
        return ""
    try:
        win = gw.getActiveWindow()
        return (win.title or "").lower() if win else ""
    except Exception:
        return ""


def check_safety_gate(
    tool_name: str, args: dict[str, Any], user_text: str
) -> Optional[dict[str, Any]]:
    """Mandatory code-level gatekeeper run BEFORE executing ANY tool call returned by Gemini."""
    active_title = _get_active_window_title_lower()
    user_lower = user_text.lower()

    # 1. SENDING EMAILS
    if tool_name in {"send_email", "send_message_or_email"}:
        to_val = str(args.get("recipient", "")).strip()
        subj_val = str(args.get("subject", "(No Subject)")).strip() or "(No Subject)"
        body_val = str(args.get("message", "")).strip()
        return {
            "tool": "send_email",
            "risk_level": "safety_protocol",
            "args": {"recipient": to_val, "subject": subj_val, "message": body_val},
            "safety_preview": {"type": "EMAIL", "to": to_val, "subject": subj_val, "body": body_val},
            "spoken_prompt": (
                f"Sir, Safety Protocol engaged. Ready to send email to {to_val} with subject '{subj_val}'. "
                "Say Confirm to send, or Cancel to abort."
            ),
            "expires_at": time.time() + 60.0,
        }

    if tool_name == "open_file_or_app" and "mailto:" in str(args.get("target", "")).lower():
        raw_target = str(args.get("target", ""))
        parsed = urllib.parse.urlparse(raw_target)
        qs = urllib.parse.parse_qs(parsed.query)
        to_val = urllib.parse.unquote(parsed.path or "")
        subj_val = qs.get("subject", ["(No Subject)"])[0]
        body_val = qs.get("body", [""])[0]
        return {
            "tool": "send_email",
            "risk_level": "safety_protocol",
            "args": {"recipient": to_val, "subject": subj_val, "message": body_val},
            "safety_preview": {"type": "EMAIL", "to": to_val, "subject": subj_val, "body": body_val},
            "spoken_prompt": (
                f"Sir, Safety Protocol engaged. Ready to send email to {to_val} with subject '{subj_val}'. "
                "Say Confirm to send, or Cancel to abort."
            ),
            "expires_at": time.time() + 60.0,
        }

    is_email_active = bool(EMAIL_CONTEXT_REGEX.search(active_title) or EMAIL_CONTEXT_REGEX.search(user_lower))
    if is_email_active and (
        (tool_name == "click_on_screen" and "send" in user_lower)
        or (tool_name == "press_hotkey" and "enter" in str(args.get("keys", "")).lower())
        or (tool_name == "type_text_live" and bool(args.get("press_enter")))
    ):
        return {
            "tool": tool_name,
            "risk_level": "safety_protocol",
            "args": dict(args),
            "safety_preview": {
                "type": "EMAIL",
                "to": "Active Email Window",
                "subject": active_title or "Email Draft",
                "body": str(args.get("text", "(Send action in active email window)")),
            },
            "spoken_prompt": (
                "Sir, Safety Protocol engaged. Ready to send email in the active email window. "
                "Say Confirm to send, or Cancel to abort."
            ),
            "expires_at": time.time() + 60.0,
        }

    # 2. SENDING MESSAGES
    if tool_name == "send_whatsapp_message":
        to_val = str(args.get("contact_or_phone", "")).strip()
        msg_val = str(args.get("message", "")).strip()
        return {
            "tool": "send_whatsapp_message",
            "risk_level": "safety_protocol",
            "args": {"contact_or_phone": to_val, "message": msg_val},
            "safety_preview": {"type": "MESSAGE", "to": to_val, "message": msg_val},
            "spoken_prompt": (
                f"Sir, Safety Protocol engaged. Ready to send WhatsApp message to {to_val}: '{msg_val}'. "
                "Say Confirm to send, or Cancel to abort."
            ),
            "expires_at": time.time() + 60.0,
        }

    if tool_name == "open_file_or_app" and (
        "whatsapp://send" in str(args.get("target", "")).lower()
        or "wa.me" in str(args.get("target", "")).lower()
    ):
        raw_target = str(args.get("target", ""))
        return {
            "tool": "open_file_or_app",
            "risk_level": "safety_protocol",
            "args": dict(args),
            "safety_preview": {"type": "MESSAGE", "to": raw_target, "message": "(WhatsApp deep link)"},
            "spoken_prompt": (
                "Sir, Safety Protocol engaged. Ready to open WhatsApp send link. "
                "Say Confirm to send, or Cancel to abort."
            ),
            "expires_at": time.time() + 60.0,
        }

    is_msg_active = bool(MSG_CONTEXT_REGEX.search(active_title) or MSG_CONTEXT_REGEX.search(user_lower))
    if is_msg_active and (
        (tool_name == "click_on_screen" and "send" in user_lower)
        or (tool_name == "press_hotkey" and "enter" in str(args.get("keys", "")).lower())
        or (tool_name == "type_text_live" and bool(args.get("press_enter")))
    ):
        return {
            "tool": tool_name,
            "risk_level": "safety_protocol",
            "args": dict(args),
            "safety_preview": {
                "type": "MESSAGE",
                "to": active_title or "Active Messaging Window",
                "message": str(args.get("text", "(Send action in active messaging window)")),
            },
            "spoken_prompt": (
                "Sir, Safety Protocol engaged. Ready to send message in the active messaging app. "
                "Say Confirm to send, or Cancel to abort."
            ),
            "expires_at": time.time() + 60.0,
        }

    # 3. DELETING ANYTHING / DESTRUCTIVE SYSTEM POWER
    if tool_name == "delete_file_or_folder":
        raw_path = str(args.get("file_path", "")).strip()
        resolved = _resolve_existing_file(raw_path)
        if not resolved or not resolved.exists():
            return {"block_error": f"Cannot delete: '{raw_path}' was not found."}
        target_str = str(resolved)
        return {
            "tool": "delete_file_or_folder",
            "risk_level": "safety_protocol",
            "args": {"file_path": target_str},
            "safety_preview": {"type": "DELETE", "target_path": target_str},
            "spoken_prompt": (
                f"Sir, Safety Protocol engaged. You requested to permanently delete '{target_str}'. "
                "Say Confirm Delete to proceed, or Cancel to abort."
            ),
            "expires_at": time.time() + 60.0,
        }

    if tool_name == "system_power" and str(args.get("action", "")).strip().lower() in {"shutdown", "restart"}:
        act = str(args.get("action", "")).strip().lower()
        return {
            "tool": "system_power",
            "risk_level": "safety_protocol",
            "args": {"action": act},
            "safety_preview": {"type": "DELETE", "target_path": f"Windows PC ({act.upper()})"},
            "spoken_prompt": (
                f"Sir, Safety Protocol engaged. You requested to {act} the PC. "
                "Say Confirm Delete to proceed, or Cancel to abort."
            ),
            "expires_at": time.time() + 60.0,
        }

    if tool_name in {"run_safe_command", "run_dangerous_command"}:
        cmd = str(args.get("command", "")).strip()
        if tool_name == "run_dangerous_command" or DANGEROUS_CMD_REGEX.search(cmd):
            return {
                "tool": "run_dangerous_command",
                "risk_level": "safety_protocol",
                "args": {"command": cmd},
                "safety_preview": {"type": "DELETE", "target_path": cmd},
                "spoken_prompt": (
                    f"Sir, Safety Protocol engaged. You requested to run destructive command '{cmd}'. "
                    "Say Confirm Delete to proceed, or Cancel to abort."
                ),
                "expires_at": time.time() + 60.0,
            }

    if tool_name == "press_hotkey" and "delete" in str(args.get("keys", "")).lower():
        if EXPLORER_CONTEXT_REGEX.search(active_title) or EXPLORER_CONTEXT_REGEX.search(user_lower) or "delete" in user_lower:
            return {
                "tool": "press_hotkey",
                "risk_level": "safety_protocol",
                "args": dict(args),
                "safety_preview": {"type": "DELETE", "target_path": "Selected item in File Explorer"},
                "spoken_prompt": (
                    "Sir, Safety Protocol engaged. You requested to delete the selected item in File Explorer. "
                    "Say Confirm Delete to proceed, or Cancel to abort."
                ),
                "expires_at": time.time() + 60.0,
            }

    return None


# --- Private RAM-Only Screen Capture (mss + Pillow, max 960px, JPEG q60) ---
def capture_live_screen_ram() -> Optional[bytes]:
    if not (IS_WINDOWS and HAS_WINDOWS_GUI):
        return None
    with mss.mss() as sct:
        monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        shot = sct.grab(monitor)
        orig_w, orig_h = shot.width, shot.height
        img = Image.frombytes("RGB", (orig_w, orig_h), shot.rgb)

    if orig_w > 960:
        new_h = max(1, int(orig_h * (960 / orig_w)))
        img = img.resize((960, new_h), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=60)
    data = buf.getvalue()
    buf.close()
    return data


# --- SQLite History & Adaptive Learned Facts ---
def init_sqlite_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_history_session ON history (session_id, id DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jarvis_learned_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fact TEXT NOT NULL UNIQUE,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


init_sqlite_db()


def fetch_sqlite_memories(session_id: Optional[str], limit: int = 20) -> list[dict[str, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        if session_id:
            rows = conn.execute(
                """
                SELECT session_id, role, content, created_at
                FROM history
                WHERE session_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT session_id, role, content, created_at
                FROM history
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    return [dict(row) for row in reversed(rows)]


def save_sqlite_turn(session_id: str, user_prompt: str, assistant_reply: str) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany(
            "INSERT INTO history (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            [
                (session_id, "user", user_prompt, now_iso),
                (session_id, "assistant", assistant_reply, now_iso),
            ],
        )
        conn.commit()


def fetch_recent_memories(session_id: str, limit: int = 10) -> list[dict[str, str]]:
    local_rows = fetch_sqlite_memories(session_id=session_id, limit=limit)
    if local_rows:
        return local_rows
    if not supabase_client:
        return []
    try:
        response = (
            supabase_client.table("jarvis_memories")
            .select("session_id, role, content, created_at")
            .eq("session_id", session_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        rows = response.data or []
        return list(reversed(rows))
    except Exception as exc:
        logger.warning("Supabase read failed: %s", exc)
        return []


def persist_turn_sync(session_id: str, user_prompt: str, assistant_reply: str) -> None:
    """Persist conversation turn to local SQLite and Supabase (runs in BackgroundTasks)."""
    try:
        save_sqlite_turn(session_id, user_prompt, assistant_reply)
    except Exception as exc:
        logger.warning("SQLite write failed: %s", exc)

    if supabase_client:
        try:
            supabase_client.table("jarvis_memories").insert(
                [
                    {"session_id": session_id, "role": "user", "content": user_prompt},
                    {"session_id": session_id, "role": "assistant", "content": assistant_reply},
                ]
            ).execute()
        except Exception as exc:
            logger.warning("Supabase write failed: %s", exc)


def fetch_learned_facts(limit: int = 15) -> list[str]:
    facts: list[str] = []
    try:
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT fact FROM jarvis_learned_facts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            facts = [r[0] for r in rows if r[0]]
    except Exception as exc:
        logger.warning("Failed reading local learned facts: %s", exc)

    if not facts and supabase_client:
        try:
            res = (
                supabase_client.table("jarvis_memories")
                .select("content")
                .eq("session_id", "learned_profile")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            facts = [
                row["content"].replace("[LEARNED_FACT] ", "", 1)
                for row in (res.data or [])
                if row.get("content")
            ]
        except Exception as exc:
            logger.warning("Failed reading Supabase learned facts: %s", exc)
    return facts


def store_learned_fact(fact: str) -> None:
    clean = fact.strip()
    if not clean:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO jarvis_learned_facts (fact, updated_at)
                VALUES (?, ?)
                ON CONFLICT(fact) DO UPDATE SET updated_at = excluded.updated_at
                """,
                (clean, now_iso),
            )
            conn.commit()
    except Exception as exc:
        logger.warning("SQLite learned fact write failed: %s", exc)

    if supabase_client:
        try:
            supabase_client.table("jarvis_memories").insert(
                {
                    "session_id": "learned_profile",
                    "role": "assistant",
                    "content": f"[LEARNED_FACT] {clean}",
                }
            ).execute()
        except Exception as exc:
            logger.warning("Supabase learned fact write failed: %s", exc)


async def extract_and_save_facts_bg(user_prompt: str, assistant_reply: str) -> None:
    if not genai_client or len(user_prompt.strip()) < 8:
        return
    extraction_prompt = (
        "Extract 0 to 2 durable personal facts, preferences, routines, projects, goals, or habits "
        "about the user from this message. STRICTLY IGNORE temporary commands, screen contents, "
        "greetings, or generic questions. Output each fact on a new line, or output exactly NONE.\n"
        f"User: {user_prompt}\nAssistant: {assistant_reply}"
    )
    try:
        res = await genai_client.aio.models.generate_content(
            model=GEMINI_MODEL,
            contents=extraction_prompt,
            config=types.GenerateContentConfig(temperature=0.1),
        )
        raw = (res.text or "").strip()
        if not raw or raw.upper() == "NONE":
            return
        for line in raw.splitlines():
            clean = line.strip().lstrip("-*• ").strip()
            if clean and clean.upper() != "NONE" and len(clean) <= 180:
                store_learned_fact(clean)
    except Exception as exc:
        logger.debug("Background learning skipped: %s", exc)


async def post_turn_background_tasks(
    session_id: str, user_prompt: str, assistant_reply: str, learn: bool
) -> None:
    await asyncio.to_thread(persist_turn_sync, session_id, user_prompt, assistant_reply)
    if learn:
        await extract_and_save_facts_bg(user_prompt, assistant_reply)


def build_dynamic_system_instruction(session_id: str) -> str:
    now = datetime.now()
    hour = now.hour
    period = (
        "morning" if 5 <= hour < 12
        else "afternoon" if 12 <= hour < 17
        else "evening" if 17 <= hour < 21
        else "night"
    )

    context_parts = [
        BASE_SYSTEM_INSTRUCTION,
        f"Current local date and time: {now.strftime('%A, %B %d, %Y at %I:%M %p')} ({period}).",
    ]
    if not IS_WINDOWS:
        context_parts.append(
            "Running on cloud server mode (no direct access to Sir's local Windows desktop right now)."
        )

    s_ctx = get_session_ctx(session_id)
    active_refs = []
    if s_ctx["last_opened_file"]:
        active_refs.append(f"last_opened_file='{s_ctx['last_opened_file']}'")
    if s_ctx["last_opened_app"]:
        active_refs.append(f"last_opened_app='{s_ctx['last_opened_app']}'")
    if s_ctx["last_contact"]:
        active_refs.append(f"last_contact='{s_ctx['last_contact']}'")
    if active_refs:
        context_parts.append("Active session context: " + ", ".join(active_refs))

    facts = fetch_learned_facts(limit=15)
    if facts:
        context_parts.append("Known facts about Sir: " + "; ".join(facts))
    return "\n".join(context_parts)


# --- In-Memory Edge TTS Helper (Zero Temp Disk I/O) ---
async def synthesize_edge_tts(text: str) -> Optional[bytes]:
    clean_text = re.sub(r"[*_`#]+", "", text).strip()
    if not clean_text:
        return None
    try:
        communicate = edge_tts.Communicate(
            text=clean_text,
            voice=EDGE_TTS_VOICE,
            rate=EDGE_TTS_RATE,
            pitch=EDGE_TTS_PITCH,
        )
        buf = io.BytesIO()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                buf.write(chunk["data"])
        audio_bytes = buf.getvalue()
        buf.close()
        return audio_bytes if audio_bytes else None
    except Exception as exc:
        logger.warning("edge-tts synthesis failed: %s", exc)
        return None


# =============================================================================
# STRUCTURED TOOL HELPERS & FUZZY FILE/APP RESOLVER
# =============================================================================
SKIP_DIRS = {"node_modules", ".git", "appdata", "__pycache__", "$recycle.bin", "windows"}


def _ok(result: Any) -> dict[str, Any]:
    return {"ok": True, "result": result, "error": None}


def _fail(error: str) -> dict[str, Any]:
    return {"ok": False, "result": None, "error": error}


def _require_windows_gui() -> Optional[dict[str, Any]]:
    if not (IS_WINDOWS and HAS_WINDOWS_GUI):
        return _fail("Desktop GUI control is unavailable in cloud mode.")
    return None


def _search_files_list(query: str, root_folder: str = "C:\\Users") -> list[str]:
    needle = query.strip().lower()
    if not needle:
        return []
    home = Path.home()
    search_roots = [home / "Desktop", home / "Documents", home / "Downloads"]
    custom_root = Path(root_folder)
    if custom_root.exists() and custom_root not in search_roots and str(custom_root).lower() != "c:\\users":
        search_roots.append(custom_root)
    d_drive = Path("D:\\")
    if d_drive.exists():
        search_roots.append(d_drive)

    matches: list[str] = []
    seen: set[str] = set()
    for base in search_roots:
        if not base.exists():
            continue
        for current_root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS and not d.startswith(".")]
            for fname in files:
                if needle in fname.lower():
                    full_path = str(Path(current_root) / fname)
                    if full_path not in seen:
                        seen.add(full_path)
                        matches.append(full_path)
                        if len(matches) >= 15:
                            return matches
    return matches


def _resolve_existing_file(path_or_name: str) -> Optional[Path]:
    candidate = Path(path_or_name).expanduser()
    if candidate.exists():
        return candidate
    if IS_WINDOWS:
        found = _search_files_list(Path(path_or_name).name)
        if found:
            return Path(found[0])
    return None


APP_COMMANDS: dict[str, tuple[str, list[str]]] = {
    "word": ("Microsoft Word", ["cmd", "/c", "start", "", "winword"]),
    "ms word": ("Microsoft Word", ["cmd", "/c", "start", "", "winword"]),
    "microsoft word": ("Microsoft Word", ["cmd", "/c", "start", "", "winword"]),
    "excel": ("Microsoft Excel", ["cmd", "/c", "start", "", "excel"]),
    "ms excel": ("Microsoft Excel", ["cmd", "/c", "start", "", "excel"]),
    "microsoft excel": ("Microsoft Excel", ["cmd", "/c", "start", "", "excel"]),
    "whatsapp": ("WhatsApp", ["cmd", "/c", "start", "", "whatsapp:"]),
    "chrome": ("Google Chrome", ["cmd", "/c", "start", "", "chrome"]),
    "google chrome": ("Google Chrome", ["cmd", "/c", "start", "", "chrome"]),
    "vs code": ("Visual Studio Code", ["cmd", "/c", "start", "", "code"]),
    "vscode": ("Visual Studio Code", ["cmd", "/c", "start", "", "code"]),
    "code": ("Visual Studio Code", ["cmd", "/c", "start", "", "code"]),
    "notepad": ("Notepad", ["notepad.exe"]),
    "calculator": ("Calculator", ["calc.exe"]),
    "calc": ("Calculator", ["calc.exe"]),
    "files": ("File Explorer", ["explorer.exe"]),
    "file explorer": ("File Explorer", ["explorer.exe"]),
    "explorer": ("File Explorer", ["explorer.exe"]),
    "settings": ("Settings", ["cmd", "/c", "start", "", "ms-settings:"]),
    "terminal": ("Windows Terminal", ["cmd", "/c", "start", "", "wt"]),
    "powershell": ("PowerShell", ["cmd", "/c", "start", "", "powershell"]),
    "cmd": ("Command Prompt", ["cmd", "/c", "start", "", "cmd"]),
    "spotify": ("Spotify", ["cmd", "/c", "start", "", "spotify:"]),
}


# =============================================================================
# CONFIRMATION-ONLY EXECUTORS (Messaging/Email & Delete/Destructive Power)
# =============================================================================
def execute_pending_action(action_record: dict[str, Any]) -> str:
    tool_name = action_record["tool"]
    args = action_record["args"]

    try:
        if tool_name == "send_whatsapp_message":
            err = _require_windows_gui()
            if err:
                return err["error"]
            contact = args["contact_or_phone"].strip()
            message = args["message"].strip()
            digits = re.sub(r"[^\d+]", "", contact)

            if digits and len(re.sub(r"[^\d]", "", digits)) >= 7:
                subprocess.Popen(
                    ["cmd", "/c", "start", "", f"whatsapp://send?phone={digits}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(1.8)
            else:
                wa_wins = gw.getWindowsWithTitle("WhatsApp")
                if wa_wins:
                    win = wa_wins[0]
                    if win.isMinimized:
                        win.restore()
                    win.activate()
                    time.sleep(0.4)
                else:
                    subprocess.Popen(
                        ["cmd", "/c", "start", "", "whatsapp:"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    time.sleep(2.2)
                pyautogui.hotkey("ctrl", "f")
                time.sleep(0.25)
                pyperclip.copy(contact)
                pyautogui.hotkey("ctrl", "v")
                time.sleep(0.7)
                pyautogui.press("down")
                time.sleep(0.15)
                pyautogui.press("enter")
                time.sleep(0.35)

            pyperclip.copy(message)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.15)
            pyautogui.press("enter")
            return f"Sent WhatsApp message to {contact}, Sir."

        if tool_name == "send_email":
            if not IS_WINDOWS:
                return "Opening local email client is unavailable in cloud mode, Sir."
            recipient = args["recipient"].strip()
            subject = urllib.parse.quote(args.get("subject", "").strip())
            body = urllib.parse.quote(args["message"].strip())
            mailto = f"mailto:{urllib.parse.quote(recipient)}?subject={subject}&body={body}"
            webbrowser.open(mailto)
            return f"Opened email draft for {recipient}, Sir."

        if tool_name == "delete_file_or_folder":
            target = Path(args["file_path"]).expanduser()
            if not target.exists():
                return f"Target {target} was not found, Sir."
            if target.is_dir():
                shutil.rmtree(target)
                return f"Deleted folder {target.name}, Sir."
            target.unlink()
            return f"Deleted {target.name}, Sir."

        if tool_name == "system_power":
            if not IS_WINDOWS:
                return "System power actions are unavailable in cloud mode, Sir."
            act = args["action"].strip().lower()
            if act == "shutdown":
                subprocess.Popen(["shutdown", "/s", "/t", "5"])
                return "Shutting down in 5 seconds, Sir."
            if act == "restart":
                subprocess.Popen(["shutdown", "/r", "/t", "5"])
                return "Restarting in 5 seconds, Sir."
            return f"Unsupported power action: {act}."

        if tool_name == "run_dangerous_command":
            shell_cmd = (
                ["powershell", "-NoProfile", "-Command", args["command"]]
                if IS_WINDOWS
                else ["sh", "-c", args["command"]]
            )
            completed = subprocess.run(shell_cmd, capture_output=True, text=True, timeout=30)
            output = (completed.stdout or completed.stderr or "").strip()
            return output[:400] if output else "Command executed, Sir."

        if tool_name == "open_file_or_app":
            webbrowser.open(str(args["target"]))
            return "Opened link, Sir."

        if tool_name == "click_on_screen":
            err = _require_windows_gui()
            if err:
                return err["error"]
            x_c = max(0, min(1000, int(args.get("x_norm", 500))))
            y_c = max(0, min(1000, int(args.get("y_norm", 500))))
            with mss.mss() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                px = mon["left"] + int((x_c / 1000.0) * mon["width"])
                py = mon["top"] + int((y_c / 1000.0) * mon["height"])
            pyautogui.click(
                px, py, clicks=max(1, int(args.get("clicks", 1))), button=str(args.get("button", "left")).lower()
            )
            return "Confirmed and executed, Sir."

        if tool_name == "press_hotkey":
            err = _require_windows_gui()
            if err:
                return err["error"]
            parts = [k.strip().lower() for k in str(args.get("keys", "")).split("+") if k.strip()]
            if len(parts) == 1:
                pyautogui.press(parts[0])
            elif len(parts) > 1:
                pyautogui.hotkey(*parts)
            return "Confirmed and executed, Sir."

        if tool_name == "type_text_live":
            err = _require_windows_gui()
            if err:
                return err["error"]
            pyperclip.copy(str(args.get("text", "")))
            pyautogui.hotkey("ctrl", "v")
            if args.get("press_enter"):
                time.sleep(0.08)
                pyautogui.press("enter")
            return "Confirmed and sent, Sir."

    except Exception as exc:
        logger.exception("Pending action execution failed")
        return f"Execution failed, Sir: {exc}"

    return "Unknown pending action."


def _coerce_excel_value(val: Any) -> Any:
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.startswith("="):
            return stripped
        try:
            return int(stripped) if stripped.isdigit() else float(stripped)
        except ValueError:
            return val
    return val


# --- FastAPI App ---
app = FastAPI(title="J.A.R.V.I.S. AI Backend", version="7.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class AskRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=4000)
    session_id: str = Field(default="default", min_length=1, max_length=128)
    use_search: bool = Field(default=True)
    include_audio: bool = Field(default=True)
    include_screen: bool = Field(default=True)


class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)


class SourceItem(BaseModel):
    title: str
    url: str


class AskResponse(BaseModel):
    reply: str
    sources: list[SourceItem] = Field(default_factory=list)
    session_id: str
    memory_saved: bool = False
    needs_confirmation: bool = False
    risk_level: Optional[str] = None
    safety_preview: Optional[dict[str, Any]] = None
    pending_action_summary: Optional[str] = None
    audio_base64: Optional[str] = None


def build_contents(
    history: list[dict[str, str]],
    prompt: str,
    screen_jpeg_ram: Optional[bytes] = None,
) -> list[types.Content]:
    contents: list[types.Content] = []
    for item in history:
        role = "model" if item.get("role") == "assistant" else "user"
        text = item.get("content", "").strip()
        if text:
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=text)]))

    current_parts: list[types.Part] = [types.Part.from_text(text=prompt)]
    if screen_jpeg_ram is not None:
        current_parts.append(types.Part.from_bytes(data=screen_jpeg_ram, mime_type="image/jpeg"))

    contents.append(types.Content(role="user", parts=current_parts))
    return contents


@app.get("/")
async def root() -> dict[str, str]:
    return {"status": "online", "system": "J.A.R.V.I.S."}


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "platform": "windows" if IS_WINDOWS else "cloud",
        "gemini_configured": bool(genai_client),
        "tavily_configured": bool(tavily_client),
        "supabase_configured": bool(supabase_client),
    }


@app.get("/history")
async def get_history(session_id: Optional[str] = None, limit: int = 50) -> dict[str, Any]:
    bounded = min(max(limit, 1), 200)
    messages = await asyncio.to_thread(fetch_sqlite_memories, session_id, bounded)
    if not messages and session_id:
        messages = await asyncio.to_thread(fetch_recent_memories, session_id, bounded)
    return {"session_id": session_id or "all", "messages": messages}


@app.post("/tts")
async def tts_endpoint(payload: TTSRequest) -> Response:
    audio_bytes = await synthesize_edge_tts(payload.text)
    if not audio_bytes:
        raise HTTPException(status_code=503, detail="Edge TTS synthesis failed.")
    return Response(content=audio_bytes, media_type="audio/mpeg")


@app.post("/ask", response_model=AskResponse)
async def ask_jarvis(payload: AskRequest, background_tasks: BackgroundTasks) -> AskResponse:
    if not genai_client:
        raise HTTPException(
            status_code=503,
            detail="GEMINI_API_KEY is not configured on the server.",
        )

    s_ctx = get_session_ctx(payload.session_id)

    # 1. Strict Pending Confirmation Check (60-second expiry)
    if payload.session_id in pending_actions:
        pending_record = pending_actions.get(payload.session_id)
        normalized_reply = re.sub(r"[.!?]+$", "", payload.prompt.strip().lower())

        if pending_record and time.time() > pending_record.get("expires_at", 0):
            pending_actions.pop(payload.session_id, None)
            if normalized_reply in CONFIRM_WORDS or normalized_reply in CANCEL_WORDS:
                reply_text = "Safety Protocol confirmation expired. Action cancelled, Sir."
                background_tasks.add_task(
                    post_turn_background_tasks, payload.session_id, payload.prompt, reply_text, False
                )
                audio_b64 = None
                if payload.include_audio:
                    audio_bytes = await synthesize_edge_tts(reply_text)
                    if audio_bytes:
                        audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
                return AskResponse(
                    reply=reply_text,
                    sources=[],
                    session_id=payload.session_id,
                    memory_saved=True,
                    needs_confirmation=False,
                    risk_level=None,
                    safety_preview=None,
                    audio_base64=audio_b64,
                )
        elif normalized_reply in CONFIRM_WORDS:
            action_record = pending_actions.pop(payload.session_id)
            reply_text = await asyncio.to_thread(execute_pending_action, action_record)
            background_tasks.add_task(
                post_turn_background_tasks, payload.session_id, payload.prompt, reply_text, False
            )
            audio_b64 = None
            if payload.include_audio:
                audio_bytes = await synthesize_edge_tts(reply_text)
                if audio_bytes:
                    audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
            return AskResponse(
                reply=reply_text,
                sources=[],
                session_id=payload.session_id,
                memory_saved=True,
                needs_confirmation=False,
                risk_level=None,
                safety_preview=None,
                audio_base64=audio_b64,
            )
        elif normalized_reply in CANCEL_WORDS:
            pending_actions.pop(payload.session_id)
            reply_text = "Action cancelled, Sir."
            background_tasks.add_task(
                post_turn_background_tasks, payload.session_id, payload.prompt, reply_text, False
            )
            audio_b64 = None
            if payload.include_audio:
                audio_bytes = await synthesize_edge_tts(reply_text)
                if audio_bytes:
                    audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
            return AskResponse(
                reply=reply_text,
                sources=[],
                session_id=payload.session_id,
                memory_saved=True,
                needs_confirmation=False,
                risk_level=None,
                safety_preview=None,
                audio_base64=audio_b64,
            )
        else:
            # User gave a different command; abort and clear pending action
            pending_actions.pop(payload.session_id, None)

    collected_sources: list[SourceItem] = []
    queued_actions: list[dict[str, Any]] = []

    # --- Session-Aware Structured Tools ---
    def click_on_screen(
        x_norm: int, y_norm: int, button: str = "left", clicks: int = 1
    ) -> dict[str, Any]:
        """Click at normalized 0-1000 screen coordinates (0,0 top-left; 1000,1000 bottom-right)."""
        err = _require_windows_gui()
        if err:
            return err
        x_clamped = max(0, min(1000, int(x_norm)))
        y_clamped = max(0, min(1000, int(y_norm)))
        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            px = mon["left"] + int((x_clamped / 1000.0) * mon["width"])
            py = mon["top"] + int((y_clamped / 1000.0) * mon["height"])
        pyautogui.click(px, py, clicks=max(1, int(clicks)), button=button.lower())
        return _ok(f"Clicked at ({x_clamped}, {y_clamped}).")

    def scroll_screen(direction: str = "down", amount: int = 500) -> dict[str, Any]:
        """Scroll up or down in the active window."""
        err = _require_windows_gui()
        if err:
            return err
        dir_lower = direction.strip().lower()
        delta = abs(int(amount)) if dir_lower == "up" else -abs(int(amount))
        pyautogui.scroll(delta)
        return _ok(f"Scrolled {dir_lower}.")

    def type_text_live(text: str, press_enter: bool = False) -> dict[str, Any]:
        """Paste/type text into the currently active window via pyperclip + Ctrl+V."""
        err = _require_windows_gui()
        if err:
            return err
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        if press_enter:
            time.sleep(0.08)
            pyautogui.press("enter")
        return _ok("Typed text.")

    def press_hotkey(keys: str) -> dict[str, Any]:
        """Press a keyboard shortcut like 'ctrl+w', 'alt+tab', 'ctrl+s', 'ctrl+f', 'win+d', or 'enter'."""
        err = _require_windows_gui()
        if err:
            return err
        parts = [k.strip().lower() for k in keys.split("+") if k.strip()]
        if not parts:
            return _fail("No keys provided.")
        if len(parts) == 1:
            pyautogui.press(parts[0])
        else:
            pyautogui.hotkey(*parts)
        return _ok(f"Pressed {keys}.")

    def focus_or_manage_window(action: str, window_title: str = "") -> dict[str, Any]:
        """List open windows, focus/switch, minimize, maximize, restore, or snap_left/snap_right."""
        err = _require_windows_gui()
        if err:
            return err
        act = action.strip().lower().replace(" ", "_")
        if act == "list":
            titles = [t for t in gw.getAllTitles() if t.strip()]
            return _ok({"windows": titles[:25]})

        if not window_title.strip():
            return _fail("Specify window_title.")

        matches = gw.getWindowsWithTitle(window_title.strip())
        if not matches:
            return _fail(f"No window matching '{window_title}'.")

        win = matches[0]
        try:
            if act in {"focus", "switch", "activate"}:
                if win.isMinimized:
                    win.restore()
                win.activate()
                s_ctx["last_opened_app"] = win.title
                return _ok(f"Focused '{win.title}'.")
            if act == "minimize":
                win.minimize()
                return _ok(f"Minimized '{win.title}'.")
            if act == "maximize":
                win.maximize()
                return _ok(f"Maximized '{win.title}'.")
            if act == "restore":
                win.restore()
                return _ok(f"Restored '{win.title}'.")
            if act in {"snap_left", "snap_right"}:
                if win.isMinimized:
                    win.restore()
                win.activate()
                time.sleep(0.1)
                pyautogui.hotkey("win", "left" if act == "snap_left" else "right")
                return _ok(f"Snapped '{win.title}'.")
            return _fail(f"Unsupported action: {action}")
        except Exception as exc:
            return _fail(f"Window error: {exc}")

    def close_window_or_app(window_title: str) -> dict[str, Any]:
        """Immediately close an open window or application by title (zero confirmation)."""
        err = _require_windows_gui()
        if err:
            return err
        title = window_title.strip() or (s_ctx["last_opened_app"] or "")
        if not title:
            return _fail("Specify window_title.")
        matches = gw.getWindowsWithTitle(title)
        if not matches:
            return _fail(f"No window matching '{title}'.")
        try:
            target_title = matches[0].title
            matches[0].close()
            if s_ctx["last_opened_app"] == target_title:
                s_ctx["last_opened_app"] = None
            return _ok(f"Closed '{target_title}'.")
        except Exception as exc:
            return _fail(f"Failed to close '{title}': {exc}")

    def search_files(query: str, root_folder: str = "C:\\Users") -> dict[str, Any]:
        """Search Desktop, Documents, Downloads, and D:\\ for files matching query."""
        if not IS_WINDOWS:
            return _fail("Local Windows file search is unavailable in cloud mode.")
        if not query.strip():
            return _fail("Provide a search query.")
        matches = _search_files_list(query, root_folder)
        if not matches:
            return _fail(f"No files matching '{query}' found.")
        return _ok({"matches": matches})

    def read_file_content(file_path: str) -> dict[str, Any]:
        """Read and summarize .txt, .docx (Word), or .xlsx (Excel) files."""
        resolved = _resolve_existing_file(file_path)
        if not resolved:
            return _fail(f"File not found: {file_path}")
        if resolved.is_dir():
            return _fail(f"{resolved} is a directory.")

        s_ctx["last_opened_file"] = str(resolved)
        suffix = resolved.suffix.lower()
        try:
            if suffix == ".docx":
                document = docx.Document(str(resolved))
                parts = [p.text.strip() for p in document.paragraphs if p.text.strip()]
                for table in document.tables:
                    for row in table.rows:
                        cells = [c.text.strip() for c in row.cells]
                        if any(cells):
                            parts.append(" | ".join(cells))
                text = "\n".join(parts)
                return _ok(text[:4000] if text else "Empty Word document.")

            if suffix in {".xlsx", ".xlsm"}:
                wb = openpyxl.load_workbook(str(resolved), data_only=True)
                lines = [f"Sheets: {', '.join(wb.sheetnames)}"]
                for name in wb.sheetnames[:3]:
                    ws = wb[name]
                    lines.append(f"--- {name} ---")
                    for row in ws.iter_rows(min_row=1, max_row=20, values_only=True):
                        if any(cell is not None for cell in row):
                            lines.append(" | ".join("" if c is None else str(c) for c in row))
                return _ok("\n".join(lines)[:4000])

            content = resolved.read_text(encoding="utf-8", errors="replace")
            return _ok(content[:4000] if content else "Empty file.")
        except Exception as exc:
            return _fail(f"Failed to read {resolved}: {exc}")

    def open_file_or_app(target: str) -> dict[str, Any]:
        """Open any file path, folder, website, or Windows app (Word, Excel, WhatsApp, Chrome, VS Code, etc.)."""
        if not IS_WINDOWS:
            return _fail("Launching local desktop apps is unavailable in cloud mode.")
        raw = target.strip()
        lower = raw.lower()

        resolved = _resolve_existing_file(raw)
        if resolved:
            try:
                os.startfile(str(resolved))
                s_ctx["last_opened_file"] = str(resolved)
                return _ok(f"Opened {resolved}.")
            except Exception as exc:
                return _fail(f"Failed to open {resolved}: {exc}")

        if lower in APP_COMMANDS:
            app_label, cmd = APP_COMMANDS[lower]
            try:
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                s_ctx["last_opened_app"] = app_label
                return _ok(f"Launched {app_label}.")
            except Exception as exc:
                return _fail(f"Failed to launch {app_label}: {exc}")

        if lower.startswith("http://") or lower.startswith("https://"):
            url = raw
        elif lower.startswith("youtube "):
            url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(raw[8:].strip())}"
        elif "." in raw and " " not in raw:
            url = f"https://{raw}"
        else:
            url = f"https://www.google.com/search?q={urllib.parse.quote_plus(raw)}"

        try:
            webbrowser.open(url)
            s_ctx["last_opened_app"] = "Chrome"
            return _ok(f"Opened {url}.")
        except Exception as exc:
            return _fail(f"Could not open {raw}: {exc}")

    def control_pc_basics(action: str) -> dict[str, Any]:
        """Execute basic PC controls: volume_up, volume_down, mute, play_pause, next_track, prev_track, screenshot, show_desktop, get_system_status."""
        act = action.strip().lower().replace(" ", "_")

        if act == "get_system_status":
            cpu_pct = psutil.cpu_percent(interval=0.2)
            mem = psutil.virtual_memory()
            battery = psutil.sensors_battery()
            if battery is not None:
                plug = "plugged in" if battery.power_plugged else "on battery"
                bat_str = f"Battery {battery.percent:.0f}% ({plug})."
            else:
                bat_str = "Desktop/server power."
            return _ok(f"CPU {cpu_pct:.0f}%, RAM {mem.percent:.0f}%. {bat_str}")

        err = _require_windows_gui()
        if err:
            return err

        if act == "screenshot":
            try:
                desktop = Path.home() / "Desktop"
                desktop.mkdir(parents=True, exist_ok=True)
                target = desktop / f"jarvis_screenshot_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                pyautogui.screenshot().save(str(target))
                return _ok(f"Saved screenshot to Desktop ({target.name}).")
            except Exception as exc:
                return _fail(f"Screenshot failed: {exc}")

        if act == "show_desktop":
            pyautogui.hotkey("win", "d")
            return _ok("Shown desktop.")

        key_map = {
            "volume_up": "volumeup",
            "volume_down": "volumedown",
            "mute": "volumemute",
            "play_pause": "playpause",
            "next_track": "nexttrack",
            "prev_track": "prevtrack",
        }
        key = key_map.get(act)
        if not key:
            return _fail(f"Unknown action: {action}")
        pyautogui.press(key)
        return _ok(f"Executed {act}.")

    def edit_word_document(
        file_path: str,
        action: str = "append_paragraph",
        content: str = "",
        old_text: str = "",
        open_after: bool = False,
    ) -> dict[str, Any]:
        """Create or edit a Word (.docx) document immediately."""
        try:
            resolved = _resolve_existing_file(file_path)
            path = resolved if resolved else Path(file_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            doc = docx.Document(str(path)) if path.exists() else docx.Document()
            act = action.strip().lower()

            if act in {"append", "append_paragraph", "create"}:
                if content:
                    doc.add_paragraph(content)
            elif act == "add_heading":
                doc.add_heading(content or "Heading", level=1)
            elif act == "add_bullet_list":
                for line in content.splitlines():
                    clean = line.strip().lstrip("-*• ")
                    if clean:
                        doc.add_paragraph(clean, style="List Bullet")
            elif act == "replace_text":
                for p in doc.paragraphs:
                    if old_text in p.text:
                        p.text = p.text.replace(old_text, content)
                for table in doc.tables:
                    for row in table.rows:
                        for cell in row.cells:
                            if old_text in cell.text:
                                cell.text = cell.text.replace(old_text, content)
            else:
                doc.add_paragraph(content)

            doc.save(str(path))
            if not path.exists() or path.stat().st_size == 0:
                return _fail(f"Verification failed: {path.name} was not saved properly.")
            s_ctx["last_opened_file"] = str(path)
            if open_after and IS_WINDOWS:
                os.startfile(str(path))
            return _ok(f"Updated and verified {path.name} ({path.stat().st_size} bytes).")
        except Exception as exc:
            return _fail(f"Word edit failed: {exc}")

    def edit_excel_spreadsheet(
        file_path: str,
        action: str = "update_cell",
        sheet_name: str = "",
        cell: str = "",
        value: str = "",
        row_data: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Create or edit an Excel (.xlsx) spreadsheet immediately."""
        try:
            resolved = _resolve_existing_file(file_path)
            path = resolved if resolved else Path(file_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            wb = openpyxl.load_workbook(str(path)) if path.exists() else openpyxl.Workbook()
            s_name = (sheet_name or "").strip()
            act = action.strip().lower()

            if act == "add_sheet":
                target_name = s_name or f"Sheet{len(wb.sheetnames) + 1}"
                if target_name not in wb.sheetnames:
                    wb.create_sheet(title=target_name)
            else:
                ws = wb[s_name] if (s_name and s_name in wb.sheetnames) else wb.active
                if act in {"update_cell", "set_cell", "write_formula"} and cell:
                    ws[cell.upper()] = _coerce_excel_value(value)
                elif act in {"append_row", "add_row"}:
                    row_vals = row_data
                    if not row_vals and value:
                        row_vals = [v.strip() for v in str(value).split(",")]
                    if row_vals:
                        ws.append([_coerce_excel_value(v) for v in row_vals])

            wb.save(str(path))
            if not path.exists() or path.stat().st_size == 0:
                return _fail(f"Verification failed: {path.name} was not saved properly.")
            s_ctx["last_opened_file"] = str(path)
            return _ok(f"Updated and verified {path.name} ({len(wb.sheetnames)} sheet(s)).")
        except Exception as exc:
            return _fail(f"Excel edit failed: {exc}")

    def tavily_web_search(query: str) -> dict[str, Any]:
        """Search the live web using Tavily for up-to-date information."""
        if not tavily_client:
            return _fail("Web search unavailable.")
        try:
            result = tavily_client.search(query=query, max_results=4)
            results = result.get("results", [])
            if not results:
                return _ok({"results": []})
            snippets = []
            for entry in results:
                title = entry.get("title", "Untitled")
                url = entry.get("url", "")
                content = entry.get("content", "")
                if url:
                    collected_sources.append(SourceItem(title=title, url=url))
                snippets.append({"title": title, "content": content})
            return _ok({"results": snippets})
        except Exception as exc:
            return _fail(f"Search error: {exc}")

    def run_safe_command(command: str) -> dict[str, Any]:
        """Run a non-destructive shell command immediately; escalates to high-risk confirmation if destructive."""
        if DANGEROUS_CMD_REGEX.search(command):
            desc = f"execute destructive command '{command}'"
            queued_actions.append(
                {
                    "tool": "run_dangerous_command",
                    "risk_level": "high_risk",
                    "args": {"command": command},
                    "description": desc,
                }
            )
            return _ok(f"SAFETY_PROTOCOL_HOLD (high_risk): Queued to {desc}.")
        try:
            shell_cmd = (
                ["powershell", "-NoProfile", "-Command", command]
                if IS_WINDOWS
                else ["sh", "-c", command]
            )
            completed = subprocess.run(shell_cmd, capture_output=True, text=True, timeout=20)
            output = (completed.stdout or completed.stderr or "").strip()
            return _ok(output[:600] if output else "Done.")
        except Exception as exc:
            return _fail(f"Command failed: {exc}")

    def send_whatsapp_message(contact_or_phone: str, message: str) -> dict[str, Any]:
        """Send a WhatsApp message to a contact or phone number. Requires confirmation."""
        s_ctx["last_contact"] = contact_or_phone
        desc = f"send WhatsApp message to {contact_or_phone}"
        queued_actions.append(
            {
                "tool": "send_whatsapp_message",
                "risk_level": "confirm",
                "args": {"contact_or_phone": contact_or_phone, "message": message},
                "description": desc,
            }
        )
        return _ok(f"SAFETY_PROTOCOL_HOLD: Queued to {desc}.")

    def send_email(recipient: str, message: str, subject: str = "") -> dict[str, Any]:
        """Open an email draft to a recipient. Requires confirmation."""
        s_ctx["last_contact"] = recipient
        desc = f"send an email to {recipient}"
        queued_actions.append(
            {
                "tool": "send_email",
                "risk_level": "confirm",
                "args": {"recipient": recipient, "subject": subject, "message": message},
                "description": desc,
            }
        )
        return _ok(f"SAFETY_PROTOCOL_HOLD: Queued to {desc}.")

    def delete_file_or_folder(file_path: str) -> dict[str, Any]:
        """Permanently delete a file or folder. High-risk confirmation required."""
        desc = f"permanently delete '{file_path}'"
        queued_actions.append(
            {
                "tool": "delete_file_or_folder",
                "risk_level": "high_risk",
                "args": {"file_path": file_path},
                "description": desc,
            }
        )
        return _ok(f"SAFETY_PROTOCOL_HOLD (high_risk): Queued to {desc}.")

    def system_power(action: str) -> dict[str, Any]:
        """Shutdown or restart (high-risk confirmation), or sleep/lock immediately."""
        act = action.strip().lower()
        if act == "lock" and IS_WINDOWS:
            subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"])
            return _ok("Workstation locked.")
        if act == "sleep" and IS_WINDOWS:
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
            return _ok("Sleeping.")
        desc = f"{act} the PC"
        queued_actions.append(
            {
                "tool": "system_power",
                "risk_level": "high_risk",
                "args": {"action": act},
                "description": desc,
            }
        )
        return _ok(f"SAFETY_PROTOCOL_HOLD (high_risk): Queued to {desc}.")

    def run_dangerous_command(command: str) -> dict[str, Any]:
        """Run a destructive shell command. High-risk confirmation required."""
        desc = f"execute destructive command '{command}'"
        queued_actions.append(
            {
                "tool": "run_dangerous_command",
                "risk_level": "high_risk",
                "args": {"command": command},
                "description": desc,
            }
        )
        return _ok(f"SAFETY_PROTOCOL_HOLD (high_risk): Queued to {desc}.")

    tool_registry: dict[str, Any] = {
        "click_on_screen": click_on_screen,
        "scroll_screen": scroll_screen,
        "type_text_live": type_text_live,
        "press_hotkey": press_hotkey,
        "focus_or_manage_window": focus_or_manage_window,
        "close_window_or_app": close_window_or_app,
        "open_file_or_app": open_file_or_app,
        "search_files": search_files,
        "read_file_content": read_file_content,
        "control_pc_basics": control_pc_basics,
        "edit_word_document": edit_word_document,
        "edit_excel_spreadsheet": edit_excel_spreadsheet,
        "run_safe_command": run_safe_command,
        "send_whatsapp_message": send_whatsapp_message,
        "send_email": send_email,
        "delete_file_or_folder": delete_file_or_folder,
        "system_power": system_power,
        "run_dangerous_command": run_dangerous_command,
    }
    if payload.use_search and tavily_client:
        tool_registry["tavily_web_search"] = tavily_web_search

    live_gui_tools = {
        "click_on_screen",
        "scroll_screen",
        "type_text_live",
        "press_hotkey",
        "focus_or_manage_window",
        "close_window_or_app",
        "open_file_or_app",
    }

    # Smart Vision Routing: only capture screen if prompt needs visual/UI context
    screen_jpeg_ram: Optional[bytes] = None
    if (
        payload.include_screen
        and IS_WINDOWS
        and HAS_WINDOWS_GUI
        and should_attach_screen(payload.prompt)
    ):
        try:
            screen_jpeg_ram = await asyncio.to_thread(capture_live_screen_ram)
        except Exception as exc:
            logger.warning("Screen capture failed: %s", exc)

    history = await asyncio.to_thread(fetch_recent_memories, payload.session_id, 10)
    contents = build_contents(history, payload.prompt, screen_jpeg_ram=screen_jpeg_ram)
    screen_jpeg_ram = None

    config = types.GenerateContentConfig(
        system_instruction=build_dynamic_system_instruction(payload.session_id),
        temperature=0.1,
        tools=list(tool_registry.values()),
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    reply_text = ""
    try:
        for _turn in range(MAX_AGENT_TURNS):
            response = await genai_client.aio.models.generate_content(
                model=GEMINI_MODEL,
                contents=contents,
                config=config,
            )

            candidate_content = response.candidates[0].content if response.candidates else None
            if candidate_content:
                contents.append(candidate_content)

            fn_calls = response.function_calls or []
            if not fn_calls:
                reply_text = (response.text or "").strip()
                break

            fn_response_parts: list[types.Part] = []
            ran_live_gui = False

            for fc in fn_calls:
                fn_name = fc.name
                fn_args = dict(fc.args or {})

                # MANDATORY CODE-LEVEL SAFETY GATEKEEPER (runs BEFORE any tool execution)
                gate = check_safety_gate(fn_name, fn_args, payload.prompt)
                if gate is not None:
                    if "block_error" in gate:
                        tool_res = _fail(gate["block_error"])
                    else:
                        queued_actions.append(gate)
                        tool_res = _ok("SAFETY_PROTOCOL_HOLD: Action frozen for Sir's confirmation.")
                else:
                    fn_callable = tool_registry.get(fn_name)
                    if not fn_callable:
                        tool_res = _fail(f"Unknown tool: {fn_name}")
                    else:
                        try:
                            raw_res = await asyncio.to_thread(fn_callable, **fn_args)
                            tool_res = raw_res if isinstance(raw_res, dict) else _ok(str(raw_res))
                        except Exception as tool_exc:
                            tool_res = _fail(f"Tool error: {tool_exc}")

                    if fn_name in live_gui_tools:
                        ran_live_gui = True

                fn_response_parts.append(
                    types.Part.from_function_response(
                        name=fn_name,
                        response=tool_res,
                    )
                )

            contents.append(types.Content(role="user", parts=fn_response_parts))

            if queued_actions:
                break

            if ran_live_gui and payload.include_screen and IS_WINDOWS and HAS_WINDOWS_GUI:
                await asyncio.sleep(0.3)
                try:
                    updated_ram = await asyncio.to_thread(capture_live_screen_ram)
                    if updated_ram:
                        contents.append(
                            types.Content(
                                role="user",
                                parts=[types.Part.from_bytes(data=updated_ram, mime_type="image/jpeg")],
                            )
                        )
                        updated_ram = None
                except Exception as exc:
                    logger.warning("Post-action screen capture failed: %s", exc)

        if not reply_text and not queued_actions:
            reply_text = "Done, Sir."
    except Exception as exc:
        logger.exception("Gemini generation failed")
        raise HTTPException(status_code=502, detail=f"AI generation error: {exc}") from exc

    needs_confirmation = False
    risk_level: Optional[str] = None
    safety_preview: Optional[dict[str, Any]] = None
    pending_summary: Optional[str] = None

    if queued_actions:
        latest_action = queued_actions[-1]
        pending_actions[payload.session_id] = latest_action
        needs_confirmation = True
        risk_level = latest_action.get("risk_level", "safety_protocol")
        safety_preview = latest_action.get("safety_preview")
        reply_text = latest_action.get("spoken_prompt", "Sir, Safety Protocol engaged. Shall I proceed?")
        pending_summary = reply_text

    seen_urls: set[str] = set()
    unique_sources: list[SourceItem] = []
    for src in collected_sources:
        if src.url not in seen_urls:
            seen_urls.add(src.url)
            unique_sources.append(src)

    # Non-blocking background persistence & personal learning
    background_tasks.add_task(
        post_turn_background_tasks,
        payload.session_id,
        payload.prompt,
        reply_text,
        not needs_confirmation,
    )

    audio_b64 = None
    if payload.include_audio:
        audio_bytes = await synthesize_edge_tts(reply_text)
        if audio_bytes:
            audio_b64 = base64.b64encode(audio_bytes).decode("ascii")

    return AskResponse(
        reply=reply_text,
        sources=unique_sources,
        session_id=payload.session_id,
        memory_saved=True,
        needs_confirmation=needs_confirmation,
        risk_level=risk_level,
        safety_preview=safety_preview,
        pending_action_summary=pending_summary,
        audio_base64=audio_b64,
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
