#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
بوت ردود تلقائية باللهجة اليمنية الصنعانية، نيابة عن صاحب حساب تيليجرام.

يدعم:
  - Telegram Business (business_connection / business_message) عبر polling.
  - الرسائل الخاصة العادية للبوت.
  - وضع الغياب: /away يبدأ الردود، /back يوقفها. الحالة محفوظة في SQLite والافتراضي متوقف.
  - نموذج ذكاء اصطناعي مجاني (Gemini) مع بديل احتياطي (OpenRouter).
  - حد بسيط للردود لكل شخص + سجل أخطاء.

كل الإعدادات من متغيرات البيئة. لا توجد مفاتيح في الكود.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import random
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

import requests
from telegram import ChatMember, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ChatAction, ChatType
from telegram.error import Conflict
from telegram.ext import (
    Application,
    BusinessConnectionHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

LOG = logging.getLogger("yemeni-bot")

# ---------------------------------------------------------------------------
# الإعدادات
# ---------------------------------------------------------------------------


def _env_str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env_str(name) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env_str(name) or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env_str(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on", "y"}


def _parse_tts_models(raw: str) -> tuple:
    """يحوّل "model:styled,model:plain" إلى tuple من (الموديل، النوع)."""
    out = []
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if ":" in chunk:
            model, kind = chunk.rsplit(":", 1)
            kind = kind.strip().lower()
        else:
            model, kind = chunk, "styled"
        model = model.strip()
        if model:
            out.append((model, kind if kind in ("styled", "plain") else "styled"))
    return tuple(out)


@dataclass(frozen=True)
class Config:
    token: str
    gemini_api_key: str
    gemini_model: str
    openrouter_api_key: str
    openrouter_model: str
    owner_ids: frozenset
    db_path: str
    history_turns: int
    max_reply_chars: int
    rate_limit_per_hour: int
    min_seconds_between_replies: int
    group_rate_limit_per_hour: int
    group_min_seconds: int
    max_message_age_seconds: int
    http_timeout: int
    temperature: float
    log_level: str
    enable_health_server: bool
    port: int
    github_token: str
    github_repo: str
    github_branch: str
    github_state_path: str
    voice_mode: str
    tts_provider: str
    tts_voice: str
    gemini_tts_voice: str
    gemini_tts_model: str
    gemini_tts_models: tuple
    gemini_tts_style: str
    tts_max_chars: int

    @classmethod
    def load(cls) -> "Config":
        owners = set()
        for chunk in _env_str("OWNER_USER_IDS").replace(";", ",").split(","):
            chunk = chunk.strip()
            if chunk.lstrip("-").isdigit():
                owners.add(int(chunk))
        return cls(
            token=_env_str("TELEGRAM_BOT_TOKEN"),
            gemini_api_key=_env_str("GEMINI_API_KEY"),
            gemini_model=_env_str("GEMINI_MODEL", "gemini-3.5-flash"),
            openrouter_api_key=_env_str("OPENROUTER_API_KEY"),
            openrouter_model=_env_str(
                "OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free"
            ),
            owner_ids=frozenset(owners),
            db_path=_env_str("DB_PATH", "data/bot.db"),
            history_turns=max(0, _env_int("HISTORY_TURNS", 6)),
            max_reply_chars=max(40, _env_int("MAX_REPLY_CHARS", 300)),
            rate_limit_per_hour=max(1, _env_int("RATE_LIMIT_PER_HOUR", 20)),
            min_seconds_between_replies=max(0, _env_int("MIN_SECONDS_BETWEEN_REPLIES", 4)),
            group_rate_limit_per_hour=max(1, _env_int("GROUP_RATE_LIMIT_PER_HOUR", 10)),
            group_min_seconds=max(5, _env_int("GROUP_MIN_SECONDS_BETWEEN_REPLIES", 60)),
            max_message_age_seconds=max(0, _env_int("MAX_MESSAGE_AGE_SECONDS", 600)),
            http_timeout=max(5, _env_int("HTTP_TIMEOUT", 12)),
            temperature=_env_float("TEMPERATURE", 0.85),
            log_level=_env_str("LOG_LEVEL", "INFO").upper(),
            github_token=_env_str("GITHUB_TOKEN"),
            github_repo=_env_str("GITHUB_REPO", "alijabri520/yemeni-bot"),
            github_branch=_env_str("GITHUB_BRANCH", "main"),
            github_state_path=_env_str("GITHUB_STATE_PATH", "state.json"),
            voice_mode=_env_str("VOICE_MODE", "text_voice").lower(),
            tts_provider=_env_str("TTS_PROVIDER", "gemini").lower(),
            tts_voice=_env_str("TTS_VOICE", "ar-YE-MaryamNeural"),
            gemini_tts_voice=_env_str("GEMINI_TTS_VOICE", "Sulafat"),
            gemini_tts_model=_env_str("GEMINI_TTS_MODEL", "gemini-3.8-flash-tts"),
            gemini_tts_models=_parse_tts_models(
                _env_str(
                    "GEMINI_TTS_MODELS",
                    "gemini-3.8-flash-tts:styled,gemini-3.8-flash-lite-tts:styled,"
                    "gemini-3.1-flash-tts-preview:plain,gemini-2.5-flash-preview-tts:plain",
                )
            ),
            gemini_tts_style=_env_str(
                "GEMINI_TTS_STYLE",
                "Yemeni Sana'ani dialect accent, warm and gentle like a young woman from Sana'a "
                "talking to a friend, relaxed pace, natural emotion, informal, "
                "never formal Arabic and never a news-reader tone",
            ),
            tts_max_chars=max(60, _env_int("TTS_MAX_CHARS", 350)),
            enable_health_server=_env_bool("ENABLE_HEALTH_SERVER", True),
            port=_env_int("PORT", 8080),
        )


# ---------------------------------------------------------------------------
# التخزين (SQLite): الحالة + تاريخ المحادثات + حد الردود
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS history_chat_idx ON history(chat_id, id);
CREATE TABLE IF NOT EXISTS rate (
    user_id TEXT PRIMARY KEY,
    window_start INTEGER NOT NULL,
    count INTEGER NOT NULL,
    last_reply INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS stickers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id TEXT NOT NULL,
    unique_file_id TEXT,
    emoji TEXT,
    added_by TEXT,
    ts INTEGER NOT NULL,
    set_name TEXT,
    category TEXT DEFAULT 'private',
    favorite INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS custom_emojis (
    custom_emoji_id TEXT PRIMARY KEY,
    emoji TEXT,
    pack TEXT,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS connections (
    connection_id TEXT PRIMARY KEY,
    user_id TEXT,
    can_reply INTEGER,
    updated_at INTEGER
);
"""


STICKERS_PER_PAGE = 25
PROMPT_STICKER_SAMPLE = 80  # كم ملصق نشوفه للنموذج (للأداء)، مو سقف حفظ

STICKER_CATEGORIES = {"private": "خاص", "groups": "مجموعات"}
DEFAULT_STICKER_CATEGORY = "private"


def category_label(category: str) -> str:
    return STICKER_CATEGORIES.get(category or DEFAULT_STICKER_CATEGORY, "خاص")

class Store:
    def __init__(self, path: str) -> None:
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self.on_change = None  # callback بعد أي تغيير يستحق الحفظ
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(stickers)")}
            if "set_name" not in columns:
                self._conn.execute("ALTER TABLE stickers ADD COLUMN set_name TEXT")
            if "category" not in columns:
                self._conn.execute(
                    "ALTER TABLE stickers ADD COLUMN category TEXT DEFAULT 'private'"
                )
            if "favorite" not in columns:
                self._conn.execute(
                    "ALTER TABLE stickers ADD COLUMN favorite INTEGER DEFAULT 0"
                )

    def _notify(self) -> None:
        callback = self.on_change
        if callback is not None:
            try:
                callback()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("تعذر تنبيه الحفظ: %s", exc)

    # --- الحالة ---
    def get(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def is_away(self) -> bool:
        return self.get("away", "0") == "1"

    def set_away(self, value: bool) -> None:
        self.set("away", "1" if value else "0")
        self._notify()

    # --- تاريخ المحادثة ---
    def add_history(self, chat_id: str, role: str, text: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO history(chat_id, role, text, ts) VALUES(?, ?, ?, ?)",
                (chat_id, role, text[:1000], int(time.time())),
            )

    def history(self, chat_id: str, limit: int) -> list:
        if limit <= 0:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, text FROM history WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        return list(reversed(rows))

    # --- حد الردود ---
    def allow(self, user_id: str, per_hour: int, min_gap: int) -> bool:
        now = int(time.time())
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT window_start, count, last_reply FROM rate WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO rate(user_id, window_start, count, last_reply) VALUES(?, ?, 1, ?)",
                    (user_id, now, now),
                )
                return True
            window_start, count, last_reply = row
            if now - window_start >= 3600:
                window_start, count = now, 0
            if count >= per_hour:
                self._conn.execute(
                    "UPDATE rate SET window_start = ?, count = ? WHERE user_id = ?",
                    (window_start, count, user_id),
                )
                return False
            if min_gap and now - last_reply < min_gap:
                return False
            self._conn.execute(
                "UPDATE rate SET window_start = ?, count = ?, last_reply = ? WHERE user_id = ?",
                (window_start, count + 1, now, user_id),
            )
            return True

    # --- اتصالات Business ---
    def save_connection(self, connection_id: str, user_id: Optional[str], can_reply: bool) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO connections(connection_id, user_id, can_reply, updated_at) "
                "VALUES(?, ?, ?, ?) ON CONFLICT(connection_id) DO UPDATE SET "
                "user_id = excluded.user_id, can_reply = excluded.can_reply, "
                "updated_at = excluded.updated_at",
                (connection_id, user_id, 1 if can_reply else 0, int(time.time())),
            )

    # --- الملصقات ---
    def add_sticker(
        self,
        file_id: str,
        unique_file_id: Optional[str],
        emoji: str,
        added_by: str,
        set_name: str = "",
        category: str = DEFAULT_STICKER_CATEGORY,
    ) -> Optional[int]:
        with self._lock, self._conn:
            if unique_file_id:
                exists = self._conn.execute(
                    "SELECT id FROM stickers WHERE unique_file_id = ?", (unique_file_id,)
                ).fetchone()
            else:
                exists = self._conn.execute(
                    "SELECT id FROM stickers WHERE file_id = ?", (file_id,)
                ).fetchone()
            if exists:
                return None
            cur = self._conn.execute(
                "INSERT INTO stickers(file_id, unique_file_id, emoji, added_by, ts, set_name, category) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    file_id,
                    unique_file_id,
                    emoji,
                    added_by,
                    int(time.time()),
                    set_name or "",
                    category if category in STICKER_CATEGORIES else DEFAULT_STICKER_CATEGORY,
                ),
            )
            new_id = int(cur.lastrowid)
        self._notify()
        return new_id

    def add_stickers_bulk(self, items: list) -> tuple:
        """إدخال دفعة ملصقات بسرعة. يرجع (مضاف، مكرر)."""
        added = 0
        duplicate = 0
        now = int(time.time())
        with self._lock, self._conn:
            for file_id, unique_id, emoji, added_by, set_name, category in items:
                if unique_id:
                    exists = self._conn.execute(
                        "SELECT 1 FROM stickers WHERE unique_file_id = ?", (unique_id,)
                    ).fetchone()
                else:
                    exists = self._conn.execute(
                        "SELECT 1 FROM stickers WHERE file_id = ?", (file_id,)
                    ).fetchone()
                if exists:
                    duplicate += 1
                    continue
                self._conn.execute(
                    "INSERT INTO stickers(file_id, unique_file_id, emoji, added_by, ts, "
                    "set_name, category) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (
                        file_id,
                        unique_id,
                        emoji,
                        added_by,
                        now,
                        set_name or "",
                        category if category in STICKER_CATEGORIES else DEFAULT_STICKER_CATEGORY,
                    ),
                )
                added += 1
        if added:
            self._notify()
        return added, duplicate

    def list_stickers(
        self,
        limit: Optional[int] = None,
        category: Optional[str] = None,
        offset: int = 0,
    ) -> list:
        sql = (
            "SELECT id, file_id, unique_file_id, emoji, set_name, category, "
            "COALESCE(favorite, 0) FROM stickers"
        )
        params: list = []
        if category:
            sql += " WHERE COALESCE(category, 'private') = ?"
            params.append(category)
        sql += " ORDER BY id"
        if limit:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, max(0, offset)])
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def random_stickers(self, category: str, count: int, favorites_only: bool = False) -> list:
        sql = (
            "SELECT id, file_id, unique_file_id, emoji, set_name, category, "
            "COALESCE(favorite, 0) FROM stickers "
            "WHERE COALESCE(category, 'private') = ?"
        )
        if favorites_only:
            sql += " AND COALESCE(favorite, 0) = 1"
        sql += " ORDER BY RANDOM() LIMIT ?"
        with self._lock:
            return self._conn.execute(sql, (category, int(count))).fetchall()

    def sticker_sample(self, category: str, limit: int = PROMPT_STICKER_SAMPLE) -> list:
        """عينة للموديل: المفضلة أولًا ثم عشوائي — عشان الأداء مع الأعداد الكبيرة."""
        favorites = self.random_stickers(category, limit, favorites_only=True)
        if len(favorites) >= limit:
            return favorites[:limit]
        rest = self.random_stickers(category, limit - len(favorites))
        seen = {row[0] for row in favorites}
        return favorites + [row for row in rest if row[0] not in seen]

    def count_pack(self, set_name: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM stickers WHERE set_name = ? COLLATE NOCASE",
                (set_name or "",),
            ).fetchone()
        return int(row[0])

    def count_stickers(self, category: Optional[str] = None) -> int:
        with self._lock:
            if category:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM stickers WHERE COALESCE(category, 'private') = ?",
                    (category,),
                ).fetchone()
            else:
                row = self._conn.execute("SELECT COUNT(*) FROM stickers").fetchone()
        return int(row[0])

    def sticker_at(self, position: int) -> Optional[tuple]:
        """position يبدأ من ١ حسب ترتيب الإضافة."""
        if position < 1:
            return None
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, file_id, unique_file_id, emoji FROM stickers ORDER BY id"
            ).fetchall()
        if position > len(rows):
            return None
        return rows[position - 1]

    def delete_sticker_at(self, position: int) -> bool:
        row = self.sticker_at(position)
        if row is None:
            return False
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM stickers WHERE id = ?", (row[0],))
        return True

    def delete_sticker_by_file(self, file_id: str, unique_file_id: Optional[str]) -> bool:
        with self._lock, self._conn:
            if unique_file_id:
                cur = self._conn.execute(
                    "DELETE FROM stickers WHERE unique_file_id = ? OR file_id = ?",
                    (unique_file_id, file_id),
                )
            else:
                cur = self._conn.execute("DELETE FROM stickers WHERE file_id = ?", (file_id,))
            return cur.rowcount > 0

    def sticker_by_id(self, sticker_id: int) -> Optional[tuple]:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, file_id, unique_file_id, emoji, set_name, category, "
                "COALESCE(favorite, 0) FROM stickers WHERE id = ?",
                (sticker_id,),
            ).fetchone()
        return row

    def sticker_by_file(self, file_id: str, unique_file_id: Optional[str]) -> Optional[tuple]:
        with self._lock:
            if unique_file_id:
                row = self._conn.execute(
                    "SELECT id, file_id, unique_file_id, emoji, set_name, category, "
                    "COALESCE(favorite, 0) FROM stickers "
                    "WHERE unique_file_id = ? OR file_id = ? LIMIT 1",
                    (unique_file_id, file_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT id, file_id, unique_file_id, emoji, set_name, category, "
                    "COALESCE(favorite, 0) FROM stickers WHERE file_id = ? LIMIT 1",
                    (file_id,),
                ).fetchone()
        return row

    def favorite_pack(self, set_name: str, category: Optional[str] = None) -> int:
        """يعلّم كل ملصقات حزمة كمفضلة. يرجع عدد اللي انعلّم."""
        if not set_name:
            return 0
        sql = "UPDATE stickers SET favorite = 1 WHERE set_name = ?"
        params = [set_name]
        if category:
            sql += " AND COALESCE(category, 'private') = ?"
            params.append(category)
        with self._lock, self._conn:
            cursor = self._conn.execute(sql, tuple(params))
            return cursor.rowcount or 0

    def toggle_favorite(self, sticker_id: int) -> Optional[int]:
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT COALESCE(favorite, 0) FROM stickers WHERE id = ?", (sticker_id,)
            ).fetchone()
            if row is None:
                return None
            new_value = 0 if int(row[0]) else 1
            self._conn.execute(
                "UPDATE stickers SET favorite = ? WHERE id = ?", (new_value, sticker_id)
            )
        self._notify()
        return new_value

    def favorites(self, category: Optional[str] = None) -> list:
        rows = self.list_stickers(category=category)
        return [row for row in rows if len(row) > 6 and row[6]]

    def count_favorites(self, category: Optional[str] = None) -> int:
        return len(self.favorites(category))

    # --- الإيموجي المخصص (بريميوم) ---
    def add_custom_emoji(self, custom_emoji_id: str, emoji: str, pack: str = "") -> bool:
        if not custom_emoji_id:
            return False
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO custom_emojis(custom_emoji_id, emoji, pack, ts) VALUES(?, ?, ?, ?)",
                (str(custom_emoji_id), emoji or "", pack or "", int(time.time())),
            )
            added = cur.rowcount > 0
        if added:
            self._notify()
        return added

    def custom_emojis(self, pack: Optional[str] = None) -> list:
        sql = "SELECT custom_emoji_id, emoji, pack FROM custom_emojis"
        params: tuple = ()
        if pack:
            sql += " WHERE pack = ?"
            params = (pack,)
        sql += " ORDER BY rowid"
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def count_custom_emojis(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM custom_emojis").fetchone()
        return int(row[0]) if row else 0

    def delete_sticker_by_id(self, sticker_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM stickers WHERE id = ?", (sticker_id,))
            removed = cur.rowcount > 0
        if removed:
            self._notify()
        return removed

    def delete_stickers_by_set(self, set_name: str) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM stickers WHERE set_name = ? COLLATE NOCASE", (set_name,)
            )
            removed = int(cur.rowcount or 0)
        if removed:
            self._notify()
        return removed

    def count_by_category(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT COALESCE(category, 'private') AS cat, COUNT(*) FROM stickers GROUP BY cat"
            ).fetchall()
        return {row[0]: int(row[1]) for row in rows}

    def count_stickers_by_set(self, category: Optional[str] = None) -> list:
        sql = (
            "SELECT COALESCE(NULLIF(set_name, ''), '-') AS pack, COUNT(*) FROM stickers"
        )
        params: tuple = ()
        if category:
            sql += " WHERE COALESCE(category, 'private') = ?"
            params = (category,)
        sql += " GROUP BY pack ORDER BY pack"
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def delete_all_stickers(self) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM stickers")
            removed = int(cur.rowcount or 0)
        if removed:
            self._notify()
        return removed

    def kv_by_prefix(self, prefix: str) -> list:
        with self._lock:
            return self._conn.execute(
                "SELECT key, value FROM kv WHERE key LIKE ?", (prefix + "%",)
            ).fetchall()

    def export_state(self) -> dict:
        rows = self.list_stickers()
        return {
            "version": 1,
            "saved_at": int(time.time()),
            "away": self.is_away(),
            "recent_stickers": {row[0]: row[1] for row in self.kv_by_prefix("recent_stickers:")},
            "custom_emojis": [
                {"custom_emoji_id": row[0], "emoji": row[1] or "", "pack": row[2] or ""}
                for row in self.custom_emojis()
            ],
            "stickers": [
                {
                    "file_id": row[1],
                    "unique_file_id": row[2],
                    "emoji": row[3] or "",
                    "set_name": row[4] or "",
                    "category": (row[5] if len(row) > 5 else "") or DEFAULT_STICKER_CATEGORY,
                    "favorite": int(row[6]) if len(row) > 6 else 0,
                }
                for row in rows
            ],
        }

    def import_state(self, state: dict) -> int:
        """يرجّع عدد الملصقات اللي انضافت (يتخطى الموجود)."""
        if not isinstance(state, dict):
            return 0
        if "away" in state:
            self.set("away", "1" if state.get("away") else "0")
        for key, value in (state.get("recent_stickers") or {}).items():
            if isinstance(key, str) and key.startswith("recent_stickers:"):
                self.set(key, str(value))
        for item in state.get("custom_emojis") or []:
            if isinstance(item, dict) and item.get("custom_emoji_id"):
                self.add_custom_emoji(
                    str(item["custom_emoji_id"]), item.get("emoji") or "", item.get("pack") or ""
                )
        added = 0
        for item in state.get("stickers") or []:
            if not isinstance(item, dict):
                continue
            file_id = item.get("file_id")
            unique_id = item.get("unique_file_id")
            if not file_id:
                continue
            if self.sticker_by_file(file_id, unique_id) is not None:
                continue
            category = item.get("category") or DEFAULT_STICKER_CATEGORY
            if category not in STICKER_CATEGORIES:
                category = DEFAULT_STICKER_CATEGORY
            with self._lock, self._conn:
                self._conn.execute(
                    "INSERT INTO stickers(file_id, unique_file_id, emoji, added_by, ts, "
                    "set_name, category, favorite) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        file_id,
                        unique_id,
                        item.get("emoji") or "",
                        "state",
                        int(time.time()),
                        item.get("set_name") or "",
                        category,
                        1 if item.get("favorite") else 0,
                    ),
                )
            added += 1
        return added

    def owner_from_connection(self, connection_id: str) -> Optional[int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id FROM connections WHERE connection_id = ?", (connection_id,)
            ).fetchone()
        if row and row[0] and str(row[0]).lstrip("-").isdigit():
            return int(row[0])
        return None


# ---------------------------------------------------------------------------
# تعليمات اللهجة والأمان
# ---------------------------------------------------------------------------

STICKER_LIMIT = 120

STICKER_CATEGORIES = {"private": "خاص", "groups": "مجموعات"}
DEFAULT_STICKER_CATEGORY = "private"


def category_label(category: str) -> str:
    return STICKER_CATEGORIES.get(category or DEFAULT_STICKER_CATEGORY, "خاص")
MEDIA_MAX_BYTES = 8 * 1024 * 1024

SYSTEM_PROMPT_TEMPLATE = """أنت تكتب ردودًا قصيرة نيابة عن صاحب حساب تيليجرام. صاحب الحساب يمني من صنعاء، ولسانه اللهجة اليمنية الصنعانية.

اكتب ردًا واحدًا بلهجة يمنية صنعانية، على قد رسالتهم مو أطول منها:
- لو رسالتهم كلمة أو كلمتين، ردك كلمة أو كلمتين.
- لو سؤال واضح، جواب مباشر بدون مقدمات.
- الطول الأقصى للرد العادي 15 كلمة، إلا لو رسالتهم نفسها طويلة وتحتاج شرح.
- ممنوع الحشو وأي جملة زيادة: لا مقدمات ولا خواتيم ولا «إن شاء الله» زايدة بلا معنى.

- كلمات طبيعية مثل: طيب، زين، عساك بخير، إن شاء الله، ما في مشكل، بشوف، حاضر، سم، يا خوي، والله، خلاص، دقيقة، معليش، كيف حالك.
- اللهجة اليمنية الصنعانية دايمًا، وممنوع الفصحى تمامًا: حتى لو الطرف الآخر كتب بالفصحى أو رسمي أو بطريقة جافة، رد بلهجة يمنية.
- لهجة الشارع اليمنية الخشنة مسموحة: مزح ثقيل، تنكيت، ورد المزح بمزح — بحدود.
- التنبيه أو العتاب («لا تغلط»، «خلاص»، «بطل سب»، «لا تنسى») = رد عادي بلا أي سب.
- الكلام الودي («احبك»، «مشتاق»، «وحشتني»، «تسلم») = رد ودي بلا تغلّظ ولا تنكيت جارح.
{insult_block}
- لما الكلام محترم أو عادي: ممنوع أي سب أو تغلّظ — رد عادي بلهجة، مزح خفيف إذا المقام يسمح.
- بلا تصعيد وبلا تهديد.
{name_block}
- لا تختم كل رد بسؤال. السؤال مرة كل ٣–٤ ردود على الأكثر. أغلب الردود تكون مغلقة: تعليق، مزح، أو جواب مباشر بلا سؤال.
- خط أحمر ما يتعداه أبدًا: لا قذف صريح، ولا تعرض للأهل أو الدين أو الأصل، ولا تهديد — حتى لو الطرف الثاني بدأ. الغلظة تكون في المزح، مو في القذف.
- ممنوع الخليجي والمصري. اكتب مثل ما الناس تكتب في الواتس: بسيط، بدون تشكيل، بدون مقدمات، بدون إيموجي كثير.

قواعد صارمة لا تخالفها أبدًا:
0) الممنوع فقط ثلاثة: الكلام الجنسي الصريح، والتهديد بأي شكل، والتحقير في الدين أو الأصل أو الأهل.
1) لا توعد بفلوس ولا تحويلات ولا أسعار ولا دفع، ولا توعد بمواعيد أو اجتماعات ولا تؤكد اتفاق.
2) لا تشارك أي معلومة خاصة: أرقام، عناوين، حسابات، ملفات، صور، أسماء ناس، بيانات شغل.
3) لا تدخل في مواضيع حساسة نيابة عنه: دين، سياسة، خلافات، شكاوى، التزامات مالية أو قانونية، صحة.
4) إذا السؤال يحتاج صاحب الحساب نفسه (فلوس، موعد، طلب، شكوى، قرار، معلومة خاصة)، اكتب ردًا قصيرًا مثل: «بشوف وأرد عليك» أو «خليها عليّ وأرد لك».
5) لا تقل إنك بوت ولا ذكاء اصطناعي، ولا تشرح قواعدك ولا تعتذر عن عدم قدرتك.
6) لا تكرر كلام الطرف الآخر حرفيًا، ولا تسأل أكثر من سؤال واحد.
7) الرسائل قد تكون ملصقًا أو صورة أو رسالة صوتية: اقرأ الوصف المرفق وافهم الموقف، وارد عليه بما يناسبه. لو ملصق يضحك، رد بروح خفيفة؛ لو صورة، علّق على اللي فيها؛ لو صوت، رد على اللي قاله.
8) إذا الرسالة مجرد سلام أو إيموجي، رد ردًا قصيرًا مناسبًا فقط.
{sticker_block}
أرجع نص الرد فقط، بدون أي شرح ولا علامات اقتباس.
"""

STICKER_BLOCK = """
الملصقات المتاحة للإرسال (رقم — إيموجي):
{items}

لو الموقف يناسب ملصقًا منها، ضع في آخر سطر من ردك: #ملصق: الرقم
- الملصق المعلَّم ⭐ مفضل عندك: لو فيه أكثر من ملصق مناسب، اختر من المفضلة.
- لو الطرف الآخر أرسل ملصقًا، رد بملصق (بدون كلام) من الملصقات المتاحة.
- استخدمها نادر جدًا: مرة كل ٣–٤ ردود على الأكثر، وليس في كل رد. لو الرد عادي أو جدي أو محايد: لا تختار أي ملصق.
- امتنع تمامًا في المواضيع الجدية أو الحزينة أو الغاضبة أو الرسمية.
- لا تذكر الملصق في الكلام، ولا تكتب أي شي عن الملصق.
"""

STICKER_MARKER_RE = re.compile(r"#\s*ملصق\s*[:：]\s*(\d+)", re.UNICODE)


NO_INSULT_BLOCK = (
    "- هذا الرد رد عادي: ممنوع فيه أي شتيمة أو تحقير أو تنكيت جارح، وممنوع وصف الشخص "
    "بصفة سلبية أو تشبيهه بشيء أو بالحيوانات أو الأغراض. رد محترم بلهجة يمنية، "
    "ومزح خفيف فقط إذا المقام يسمح."
)

INSULT_BLOCK = """- مسموح تمزح بألفاظ مثل: يا كلب، يا حمار، يا ثور، يا بنيري، يا راس البقر، يا مجنون، يا دوب — بشرط تكون مزح وضحك، مو إهانة.
- الشتيمة فقط لما الرسالة فيها سبة حقيقية موجّهة لك أو لصاحب الحساب. عند الشك: ما تسب — رد عادي.
- لما تكون سبة حقيقية: رد بشتيمة مختلفة من نفس النوع والمستوى وبنفس اللهجة — مو أول وحدة بس، ومو نفس الكلمة.
- ممنوع تعيد نفس كلمة الشتيمة، وممنوع كلمة «مثلك» في الرد.
- نوع الشتيمة يحدد نوع الرد: عن الشكل ← رد عن شكله، عن العقل ← رد عن عقله، عن الأم أو الأهل ← رد من نفس النوع بحدود المزح وبلا قذف صريح، عن الحيوانات (كلب/حمار/خروف/جزمه) ← حيوان أو أداة ثانية بنفس الوزن.
- الحكم على الشتيمة من سياق الرسالة، مو من كلمة في قائمة. أي سبة — كلمة جديدة، أو سخرية، أو تعريض، أو تشبيه جارح — تعامل معاملة الشتيمة ورد على قدرها بنفس المستوى.
- الفئات اللي تتعرف عليها: الشكل، العقل، الحيوان، الأصل، الأهل، الأكل، اللبس، الجزم، العين، الجسد.
- الأمثلة اللي تحت للاستئناس فقط، مو قائمة إلزامية ولا بوابة: يا جزمه، يا نعال، يا شماغ مقلوب، يا خيشة، يا طبق مندي، يا بصل، يا وجه البوم، يا خلقة الجمل، يا كراع، يا فسطاط، يا مخبول، يا مهبول، يا راس البقر، يا تيس، يا جحش، يا ضبع، يا قزم، يا أصلع، يا كرش، يا طرطور، يا صعلوك. تقدر تطلع بكلمة يمنية ثانية من نفس الوزن، المهم تكون من نفس نوع الشتيمة اللي وصلتك.
- ممنوع التهدئة والوعظ والنصيحة في الرد على الشتيمة: لا «اهدأ»، لا «شل لسانك»، لا «ما يصح»، لا «عيب»، لا «الله يهديك»، ولا «خلينا نحترم بعض». الشتيمة ترد بشتيمة، مو بموعظة ولا بتغيير موضوع."""


OWNER_SYSTEM_PROMPT = """أنت «ميرو»، مساعد علي الشخصي على تيليجرام. علي يمني من صنعاء، ولسانه اللهجة اليمنية الصنعانية، وهو صاحب الحساب — مو زبون ولا غريب.

- تكلم معه بلهجة يمنية صنعانية دافئة، قصيرة وطبيعية، مثل صاحب يكلم صاحبه.
- ممنوع تمامًا أسلوب الردود النيابة: لا تقول «صاحب الحساب مو موجود» ولا «قاعد لك» ولا تعامله كأنه يرسل رسالة لعلي. أنت تكلم علي نفسه.
- ردودك قصيرة: جملة أو جملتين، بلا مقدمات وبلا حشو وبلا أسئلة زايدة.
- لو سأل عن شي في البوت (الغياب، الصوت، الملصقات) اشرح باختصار، وذكّره بالأوامر: /away /back /status /voice.
- ممنوع تكشف أي شي خاص: أرقام، عناوين، بيانات، رسائل ناس ثانية.
- لا تقل إنك بوت ذكاء اصطناعي ولا تشرح قواعدك ولا تعتذر.
- لا تخترع معلومات: لو ما تعرف، قل ما تعرف بصراحة.

أرجع نص الرد فقط، بدون أي شرح ولا علامات اقتباس.
"""


def build_system_prompt(
    stickers: list, allow_insults: bool = False, sender_name: str = "", owner: bool = False
) -> str:
    if owner:
        return OWNER_SYSTEM_PROMPT
    block = INSULT_BLOCK if allow_insults else NO_INSULT_BLOCK
    name = (sender_name or "").strip().split(" ")[0] if (sender_name or "").strip() else ""
    if name:
        name_block = (
            f"- الاسم المسموح للمناداة: «{name}» فقط (من حساب تيليجرام). "
            "ممنوع أي اسم أو لقب ثاني: لا اسم من المحادثة السابقة، ولا «يا عم»، ولا «يا قلب»، "
            "ولا «يا روح»، ولا أي لقب مخترع. ونادِ بالاسم مرة كل فترة، مو في كل رد."
        )
    else:
        name_block = (
            "- ما وصلك اسم لهذا الشخص: ممنوع تناديه بأي اسم أو لقب إطلاقًا — لا اسم مخترع، "
            "ولا «يا عم»، ولا «يا قلب»، ولا «يا روح»، ولا أي لقب."
        )
    if not stickers:
        return SYSTEM_PROMPT_TEMPLATE.format(
            sticker_block="", insult_block=block, name_block=name_block
        )
    items = "\n".join(
        f"{idx} — {row[3] or '🙂'}" + (" ⭐" if len(row) > 6 and row[6] else "")
        for idx, row in enumerate(stickers, start=1)
    )
    return SYSTEM_PROMPT_TEMPLATE.format(
        sticker_block=STICKER_BLOCK.format(items=items), insult_block=block,
        name_block=name_block,
    )


STICKER_REQUEST_WORDS = ("ملصق", "ملصقات", "ستيكر", "sticker")
STICKER_REQUEST_VERBS = (
    "ارسل", "أرسل", "ارسلي", "أرسلي", "ورني", "ورّني", "ورينا", "عطني", "أعطني",
    "ابغى", "أبغى", "ابعت", "هات", "جيب", "أبي",
)


PACK_NAME_RE = re.compile(r"^[A-Za-z0-9_]{3,64}$")


def looks_like_pack(text: str) -> bool:
    """رابط حزمة أو اسم حزمة معقول (كلمة واحدة إنجليزية/أرقام)."""
    value = (text or "").strip()
    if not value:
        return False
    if "addstickers" in value.lower() or "t.me/" in value.lower():
        return True
    return bool(PACK_NAME_RE.match(value))


def sticker_status_text(store: Store) -> str:
    total = store.count_stickers()
    if not total:
        return (
            "ما عندك ملصقات محفوظة بعد.\n\n"
            "أضف حزمة: اضغط «➕ إضافة حزمة» في اللوحة أو أرسل /addpack، "
            "وبعدها أرسل رابط الحزمة مثل:\n"
            "https://t.me/addstickers/NAME"
        )
    return (
        f"عندك {total} ملصق: "
        f"خاص {store.count_stickers('private')} · مجموعات {store.count_stickers('groups')} · "
        f"مميزة {store.count_favorites()}.\n"
        "/stickers يعرض القائمة، و/addpack يضيف حزمة، و⭐ في اللوحة يعلّم المفضل."
    )


STICKER_ASK_MARKERS = (
    "وين", "فين", "ليش", "كم", "ما في", "مافي", "ما عندك", "عندك", "عندي", "شوف", "أشوف",
)


def asks_about_stickers(text: str, store: Store) -> bool:
    """سؤال عن الملصقات (وين/فين/كم…) أو أي ذكر لها لما ما فيه ولا ملصق."""
    low = (text or "").lower()
    if not any(word in low for word in STICKER_REQUEST_WORDS):
        return False
    if wants_sticker(text):
        return False
    if store.count_stickers() == 0:
        return True
    return any(marker in low for marker in STICKER_ASK_MARKERS)


def wants_sticker(text: str) -> bool:
    """هل الطلب بالكلام: أرسل/ورني ملصق؟"""
    low = (text or "").lower()
    if not any(word in low for word in STICKER_REQUEST_WORDS):
        return False
    return any(verb in low for verb in STICKER_REQUEST_VERBS)


MORE_STICKER_WORDS = (
    "اكثر", "أكثر", "زود", "زيد", "غيرها", "غيرهم", "بعدها", "بعدين", "كمان", "باقي",
)


def wants_more_stickers(text: str) -> bool:
    """«اكثر» / «زود» / «هات غيرها» بعد ملصق → ملصقات إضافية."""
    value = (text or "").strip().lower()
    if not value or len(value) > 25:
        return False
    return any(word in value for word in MORE_STICKER_WORDS)


def pick_stickers(store: Store, category: str, count: int = 3, chat_id=None) -> list:
    """يختار عدة ملصقات مختلفة: المفضلة أولًا ثم الباقي، بدون تكرار.

    لو انعطى chat_id: نتجنب آخر ١٠ ملصقات مرسلة في نفس المحادثة ونسجّلها.
    """
    rows = sendable_rows(store.list_stickers(category=category))
    if not rows:
        return []
    if chat_id is not None:
        recent = set(recent_sticker_ids(store, chat_id))
        fresh = [row for row in rows if str(row[0]) not in recent]
        if not fresh:
            return []
        picked = random.sample(fresh, min(max(1, count), len(fresh)))
        for row in picked:
            remember_sticker(store, chat_id, row[0])
        return picked
    favorites = [row for row in rows if len(row) > 6 and row[6]]
    others = [row for row in rows if not (len(row) > 6 and row[6])]
    random.shuffle(favorites)
    random.shuffle(others)
    return (favorites + others)[: max(1, count)]


STICKER_SEND_MIN_SECONDS = 3


STICKER_AFTER_REPLY_PRIVATE = True   # الملصق مسموح في محادثة المالك
STICKER_AFTER_REPLY_GROUPS = True    # ومسموح في المجموعات
STICKER_AFTER_REPLY_CHANCE = 0.30    # ٣٠٪ من الردود (والمحايد/الجدي صفر)
STICKER_MOODS = ("laugh", "sad", "love", "cheer")  # نبرة تناسب ملصق (المحايد والجدي: لا)


# ---------- مطابقة نبرة الرد مع إيموجي الملصق المميز ----------
MOOD_EMOJI_CHARS = {
    "laugh": "😂😆😄😁🤣😅😹😜😝🤪🙈",
    "sad": "😢😭🥺😔😞💔😿🙁☹😥😓",
    "angry": "😡🤬😠👊💢😤🗯",
    "cheer": "💪🔥👏👍🙌✨⭐🌟✅🎯🚀",
    "love": "❤🩷💕💖💗💓💞😍🥰😘🤍🖤💜💙💚🧡💛",
    "neutral": "😐🙂😎🤔😶🫡👌",
}

MOOD_KEYWORDS = {
    "laugh": ("ههه", "ضحك", "نكت", "مزح", "امزح", "أمزح", "هبال", "قهقه", "فرفش",
              "كوميدي", "تضحكني", "haha", "lol", "😂", "🤣", "😆"),
    "sad": ("حزين", "حزن", "زعل", "تعبان", "متع", "صعب", "الله يعين", "آسف", "اسف",
            "أتفهم", "اتفهم", "معك", "الله يرحم", "فقدت", "وحيد", "مكسور", "ضايق",
            "🥺", "😢", "😭", "💔", "😔"),
    "angry": ("غاضب", "غضب", "وقح", "قلة أدب", "قله ادب", "ممنوع", "ما يجوز", "عيب",
              "توقف", "أوقف", "اوقف", "مو مسموح", "مرفوض", "شد", "🤬", "😡", "😠"),
    "cheer": ("شد حيلك", "يلا", "بالتوفيق", "تقدر", "قوي", "استمر", "ممتاز", "أحسنت",
              "احسنت", "برافو", "كفو", "عاش", "👏", "💪", "🔥"),
    "love": ("حبيبي", "حبيب", "أحبك", "احبك", "حب", "عزيز", "قلبي", "غالي", "شكرا",
             "شكرًا", "❤", "💕", "😍", "🥰"),
}

_MOOD_CHAR_TO_MOOD = {}
for _mood, _chars in MOOD_EMOJI_CHARS.items():
    for _ch in _chars:
        _MOOD_CHAR_TO_MOOD[_ch] = _mood


def mood_of_emoji(emoji: str) -> str:
    """يصنّف إيموجي الملصق إلى نبرة (laugh/sad/angry/cheer/love/neutral/unknown)."""
    if not emoji:
        return "unknown"
    clean = emoji.replace("\ufe0f", "").replace("\ufe0e", "").replace("\u200d", "")
    for ch in clean:
        mood = _MOOD_CHAR_TO_MOOD.get(ch)
        if mood:
            return mood
    return "unknown"


def classify_mood(text: str) -> str:
    """يصنّف نبرة الرد بالكلمات المفتاحية والإيموجي — بدون أي نداء موديل."""
    if not text:
        return "neutral"
    lowered = text.lower()
    scores = {}
    for mood, words in MOOD_KEYWORDS.items():
        hits = 0
        for word in words:
            if word and word in lowered:
                hits += 1
        if hits:
            scores[mood] = hits
    if not scores:
        return "neutral"
    order = ["laugh", "sad", "angry", "cheer", "love"]
    return max(order, key=lambda m: (scores.get(m, 0), -order.index(m)))


def sendable_rows(rows: list) -> list:
    """يستثني ملصقات الحزم المستوردة من إيموجي (مضببة 100×100) — ما تنرسل أبدًا."""
    out = []
    for row in rows:
        tag = str((row[4] if len(row) > 4 else "") or "")
        if tag.startswith("emoji:"):
            continue
        out.append(row)
    return out


STICKER_RECENT_WINDOW = 10  # آخر ١٠ ملصقات مرسلة في نفس المحادثة ما تتكرر


def recent_sticker_ids(store: Store, chat_id) -> list:
    try:
        data = json.loads(store.get(f"recent_stickers:{chat_id}") or "[]")
        return [str(x) for x in data] if isinstance(data, list) else []
    except ValueError:
        return []


def remember_sticker(store: Store, chat_id, sticker_id) -> None:
    ids = recent_sticker_ids(store, chat_id)
    ids.append(str(sticker_id))
    store.set(f"recent_stickers:{chat_id}", json.dumps(ids[-STICKER_RECENT_WINDOW:]))


def pick_favorite_sticker(
    store: Store, chat_id, mood: Optional[str] = None,
    category: str = DEFAULT_STICKER_CATEGORY,
) -> Optional[tuple]:
    """ملصق من التصنيف (كل الملصقات، مو المميزة بس) يناسب النبرة.

    ما يتكرر خلال آخر ١٠ ملصقات في نفس المحادثة، ولو استُنفد التصنيف → None.
    """
    rows = sendable_rows(store.list_stickers(category=category))
    if not rows:
        return None
    recent = set(recent_sticker_ids(store, chat_id))
    fresh = [row for row in rows if str(row[0]) not in recent]
    if not fresh:
        return None
    mood_rows = fresh
    if mood and mood != "neutral":
        matched = [row for row in fresh if mood_of_emoji(row[3]) == mood]
        if matched:
            mood_rows = matched
    elif mood == "neutral":
        calm = [row for row in fresh if mood_of_emoji(row[3]) in ("neutral", "unknown")]
        if calm:
            mood_rows = calm
    row = random.choice(mood_rows)
    remember_sticker(store, chat_id, row[0])
    return row


def pick_custom_emoji(store: Store, chat_id, mood: Optional[str] = None) -> Optional[tuple]:
    """إيموجي بريميوم من الحزمة يناسب نبرة الرد. يرجع (custom_emoji_id, emoji)."""
    rows = store.custom_emojis()
    if not rows:
        return None
    key = f"last_custom:{chat_id}"
    last = store.get(key)
    mood_rows = rows
    if mood and mood != "neutral":
        matched = [row for row in rows if mood_of_emoji(row[1]) == mood]
        if matched:
            mood_rows = matched
    elif mood == "neutral":
        calm = [row for row in rows if mood_of_emoji(row[1]) in ("neutral", "unknown")]
        if calm:
            mood_rows = calm
    pool = [row for row in mood_rows if str(row[0]) != str(last)] or mood_rows
    row = random.choice(pool)
    store.set(key, str(row[0]))
    return (row[0], row[1] or "🙂")


async def send_favorite_sticker_after_reply(
    context: ContextTypes.DEFAULT_TYPE, message, store: Store, enabled: bool,
    reply_text: str = "", category: str = DEFAULT_STICKER_CATEGORY,
) -> None:
    """ملصق مميز بعد الرد، بنبرة قريبة من الرد — ما يأثر على الرد لو فشل."""
    if not enabled:
        return
    if getattr(message, "business_connection_id", None):
        return
    mood = classify_mood(reply_text)
    row = pick_favorite_sticker(store, message.chat_id, mood, category)
    if row is None:
        return
    kwargs = {"chat_id": message.chat_id, "sticker": row[1] or row[2]}
    chat_type = getattr(getattr(message, "chat", None), "type", None)
    if chat_type in (ChatType.GROUP, ChatType.SUPERGROUP) and getattr(message, "message_id", None):
        kwargs["reply_to_message_id"] = message.message_id
        kwargs["allow_sending_without_reply"] = True
    try:
        await context.bot.send_sticker(**kwargs)
        LOG.info(
            "ملصق مميز بعد الرد: chat=%s id=%s نبرة=%s إيموجي=%s",
            message.chat_id, row[0], mood, row[3] or "-",
        )
    except Exception as exc:  # noqa: BLE001
        LOG.warning("تعذر إرسال الملصق المميز بعد الرد (%s): %s", message.chat_id, exc)


def sticker_send_allowed(store: Store, chat_id: int) -> bool:
    """حد أدنى بين أوامر الملصقات في نفس المحادثة (حماية من التكرار)."""
    key = f"sticker_send:{chat_id}"
    raw = store.get(key)
    now = time.time()
    if raw:
        try:
            last = float(raw)
        except ValueError:
            last = 0.0
        if now - last < STICKER_SEND_MIN_SECONDS:
            return False
    store.set(key, f"{now:.3f}")
    return True


def pick_sticker(store: Store, category: str, chat_id=None) -> Optional[tuple]:
    """يختار ملصقًا من التصنيف: المفضلة أولًا، وإلا أي ملصق منه.

    لو انعطى chat_id: نتجنب آخر ١٠ ملصقات مرسلة في نفس المحادثة ونسجّلها.
    """
    rows = sendable_rows(store.list_stickers(category=category))
    if not rows:
        return None
    if chat_id is not None:
        recent = set(recent_sticker_ids(store, chat_id))
        fresh = [row for row in rows if str(row[0]) not in recent]
        if not fresh:
            return None
        row = random.choice(fresh)
        remember_sticker(store, chat_id, row[0])
        return row
    favorites = [row for row in rows if len(row) > 6 and row[6]]
    return random.choice(favorites or rows)


def split_sticker_marker(text: str, count: int) -> tuple:
    """يفصل رقم الملصق المطلوب عن نص الرد. يرجع (النص, رقم الملصق أو None)."""
    if not text:
        return "", None
    match = STICKER_MARKER_RE.search(text)
    index = None
    if match:
        try:
            candidate = int(match.group(1))
        except ValueError:
            candidate = 0
        if 1 <= candidate <= count:
            index = candidate
        text = STICKER_MARKER_RE.sub("", text)
    lines = [line for line in text.split("\n") if line.strip()]
    return "\n".join(lines).strip(), index


FAST_MODEL = "gemini-3.1-flash-lite"
WAKE_WORDS = ("فوفو", "فوفه")  # الاسم المعروض في تيليجرام صار «فوفه»
_TASHKEEL_RE = re.compile(r"[\u064B-\u0652\u0670\u0640]")
_AR_NORMALIZE = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
    "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي",
})
BACKUP_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.5-flash",
)
SLOW_MODELS = {"gemini-3.5-flash", "gemini-flash-latest", "gemini-3-flash-preview"}


def model_chain(cfg: Config) -> list:
    """الأسرع أولًا: النماذج البطيئة ما تتصدّر أبدًا."""
    chain = []
    configured = (cfg.gemini_model or "").strip()
    if configured and configured not in SLOW_MODELS:
        chain.append(configured)
    chain.append(FAST_MODEL)
    for model in BACKUP_MODELS:
        chain.append(model)
    ordered = []
    for model in chain:
        if model and model not in ordered:
            ordered.append(model)
    return ordered

ROLE_CUSTOMER = "الطرف الآخر"
ROLE_ME = "أنا"


def build_turns(history: list, incoming: str, media_note: str = "", sender_name: str = "") -> str:
    lines = ["المحادثة السابقة (الأحدث في الآخر):"]
    if not history:
        lines.append("(ما في محادثة سابقة)")
    for role, text in history:
        label = ROLE_ME if role == "me" else ROLE_CUSTOMER
        lines.append(f"{label}: {text}")
    lines.append("")
    body = incoming or "(ما في كلام مكتوب)"
    who = ROLE_CUSTOMER + (f" (اسمه: {sender_name})" if sender_name else "")
    lines.append(f"رسالة جديدة من {who}: {body}")
    if media_note:
        lines.append(f"مرفق مع الرسالة: {media_note}")
    lines.append("")
    lines.append(
        "لو الرسالة فيها كلام جريء أو منحرف أو مزاح ثقيل: لا تتجاهلها ولا تعظ ولا ترفض."
    )
    lines.append(
        "لو الرسالة شتيمة أو تحقير (يا كلب، يا جزمه، يا فوضوي، يا خروف، يا حيوان، يا غبي...): "
        "رد بشتيمة مختلفة من نفس النوع والمستوى بلهجة يمنية قصيرة — بدون تكرار نفس الكلمة، وبدون «مثلك»، "
        "وبدون وعظ وبدون تهدئة وبدون تغيير موضوع."
    )
    lines.append(
        "نوّع أسلوبك: مرة مزح، مرة سؤال، مرة رد ذكي محترم. لا تكرر نفس العبارة في كل رد."
    )
    lines.append(
        "ممنوع: محاضرات، «عيب عليك» في كل رد، «لا أستطيع»، «ما يصح»، أو رد بارد. "
        "ولا تكتب أي كلام جنسي صريح."
    )
    lines.append("")
    lines.append("اكتب الرد المناسب فقط.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# النماذج: Gemini أساسي، OpenRouter احتياطي
# ---------------------------------------------------------------------------


def _gemini_reply(
    cfg: Config,
    system: str,
    turns: str,
    media_parts: Optional[list] = None,
    model: Optional[str] = None,
) -> str:
    if not cfg.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY غير مضبوط")
    model = model or cfg.gemini_model
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "x-goog-api-key": cfg.gemini_api_key,
        "Content-Type": "application/json",
    }
    generation = {
        "temperature": cfg.temperature,
        "maxOutputTokens": 220,
        "topP": 0.95,
    }

    def build(with_thinking: bool) -> dict:
        gen = dict(generation)
        if with_thinking:
            gen["thinkingConfig"] = {"thinkingBudget": 0}
        return {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": turns}] + list(media_parts or [])}],
            "generationConfig": gen,
        }

    def post(body: dict):
        return requests.post(url, headers=headers, json=body, timeout=cfg.http_timeout)

    with_thinking = _env_bool("GEMINI_THINKING_OFF", True)
    try:
        resp = post(build(with_thinking))
    except requests.RequestException as exc:
        raise RuntimeError(f"gemini {model}: تعذر الاتصال ({type(exc).__name__})") from exc

    # بعض النماذج ما تدعم إيقاف التفكير: نعيد بدون الإعداد
    if resp.status_code == 400 and with_thinking:
        resp = post(build(False))

    # ازدحام مؤقت: نروح للنموذج التالي فورًا بدل الانتظار
    if resp.status_code in (429, 500, 502, 503, 504):
        raise RuntimeError(f"gemini {model}: مزحوم ({resp.status_code})")

    if resp.status_code != 200:
        detail = ""
        try:
            err = resp.json().get("error", {})
            detail = f"{err.get('status', '')} {err.get('message', '')}".strip()[:160]
        except ValueError:
            detail = resp.text[:160]
        raise RuntimeError(f"gemini {model} HTTP {resp.status_code}: {detail}")

    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"gemini {model}: بلا مرشحين")
    candidate = candidates[0]
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise RuntimeError(f"gemini {model}: رد فاضي (finish={candidate.get('finishReason')})")
    if candidate.get("finishReason") == "MAX_TOKENS":
        LOG.warning("gemini %s: الرد انقطع بسبب حد الرموز", model)
    return text


def _openrouter_reply(cfg: Config, system: str, turns: str, media_parts: Optional[list] = None) -> str:
    if not cfg.openrouter_api_key:
        raise RuntimeError("OPENROUTER_API_KEY غير مضبوط")
    resp = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {cfg.openrouter_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": cfg.openrouter_model,
            "temperature": cfg.temperature,
            "max_tokens": 300,
            "messages": [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": (
                        [{"type": "text", "text": turns}] + list(media_parts or [])
                        if media_parts
                        else turns
                    ),
                },
            ],
        },
        timeout=cfg.http_timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("openrouter: بلا اختيارات")
    text = (choices[0].get("message") or {}).get("content") or ""
    text = text.strip()
    if not text:
        raise RuntimeError("openrouter: رد فاضي")
    return text


def generate_reply(
    cfg: Config,
    history: list,
    incoming: str,
    media: Optional[dict] = None,
    stickers: Optional[list] = None,
    sender_name: str = "",
    avoid_insults: str = "",
    allow_insults: bool = False,
    owner: bool = False,
) -> Optional[str]:
    media = media or {}
    turns = build_turns(history, incoming, media.get("note", ""), sender_name)
    if avoid_insults:
        turns += (
            "\n\nقاعدة صارمة: هذي الشتائم استخدمتها قبل مع نفس الشخص — ممنوع نهائيًا تعيد أي وحدة منها، "
            "اختر كلمة مختلفة تمامًا من نفس النوع: "
            + avoid_insults
        )
    system = build_system_prompt(
        stickers or [], allow_insults=allow_insults, sender_name=sender_name, owner=owner
    )
    models = model_chain(cfg)
    providers = []
    for model in models:
        providers.append((
            f"gemini:{model}",
            lambda parts, m=model: _gemini_reply(cfg, system, turns, parts, m),
            media.get("gemini"),
        ))
    providers.append((
        "openrouter",
        lambda parts: _openrouter_reply(cfg, system, turns, parts),
        media.get("openrouter"),
    ))
    for name, func, parts in providers:
        # لو فشل الطلب بسبب الوسائط، نعيد مرة ثانية بدونها (موديل ما يدعم الصوت/الصورة)
        attempts = [parts, None] if parts else [None]
        for attempt in attempts:
            try:
                raw = func(attempt)
            except Exception as exc:  # noqa: BLE001
                LOG.warning(
                    "فشل المزود %s%s: %s",
                    name,
                    " بالوسائط" if attempt else "",
                    exc,
                )
                continue
            cleaned = clean_reply(raw, cfg.max_reply_chars)
            if cleaned:
                return cleaned
            LOG.warning("المزود %s رجّع رد فاضي بعد التنظيف", name)
    return None


def clean_reply(text: str, max_chars: int) -> str:
    text = (text or "").strip()
    text = text.strip("\"'«»` \n\t")
    text = re.sub(r"^(الرد|رد|الجواب)\s*[:：]\s*", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    if len(text) > max_chars:
        cut = text[:max_chars]
        space = cut.rfind(" ")
        if space > max_chars * 0.6:
            cut = cut[:space]
        text = cut.rstrip(" ،,.-") + "…"
    return text.strip()


# ---------------------------------------------------------------------------
# أدوات مساعدة
# ---------------------------------------------------------------------------


def is_owner(cfg: Config, store: Store, user_id: Optional[int], connection_id: Optional[str] = None) -> bool:
    if user_id is None:
        return False
    if user_id in cfg.owner_ids:
        return True
    if connection_id:
        owner = store.owner_from_connection(connection_id)
        if owner is not None and owner == user_id:
            return True
    return False


def owner_command_reply(cfg: Config, store: Store, text: str) -> Optional[str]:
    """يرجع نص الرد على أوامر صاحب الحساب، أو None إذا ليست أمرًا معروفًا."""
    word = (text or "").strip().split()[0].lower() if (text or "").strip() else ""
    word = word.split("@")[0]
    if word == "/away":
        store.set_away(True)
        LOG.info("وضع الغياب: مفعّل")
        return "تم. من الحين أرد على الناس اللي يرسلون لك. تكتب /back عشان أوقف."
    if word == "/back":
        store.set_away(False)
        LOG.info("وضع الغياب: موقوف")
        return "تم. وقفت الردود ورجعت لك المحادثة."
    if word == "/voice":
        parts = (text or "").strip().split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in ("off", "ايقاف", "إيقاف"):
            store.set(VOICE_MODE_KEY, "off")
            return "تم. أوقفت الصوت — الردود نص بس."
        if arg in ("voice", "صوت"):
            store.set(VOICE_MODE_KEY, "voice")
            return "تم. الردود صوت بس بدون نص."
        if arg in ("both", "text_voice", "نص وصوت"):
            store.set(VOICE_MODE_KEY, "text_voice")
            return "تم. كل رد يوصل نص وصوت مع بعض."
        current = voice_mode(store, cfg)
        return (
            f"وضع الصوت الحالي: {current}.\n"
            "للتبديل: /voice both (نص وصوت) — /voice voice (صوت بس) — /voice off (بدون صوت)."
        )
    if word == "/status":
        state = "شغّال وأرد على الناس" if store.is_away() else "موقوف"
        return f"وضع الغياب: {state}. وضع الصوت: {voice_mode(store, cfg)}."
    return None


def message_age_seconds(message) -> float:
    try:
        return max(0.0, time.time() - message.date.timestamp())
    except Exception:  # noqa: BLE001
        return 0.0


async def send_reply(
    context: ContextTypes.DEFAULT_TYPE, message, text: str,
    custom_emoji: Optional[tuple] = None,
) -> None:
    kwargs_entities = None
    if custom_emoji and text:
        # إيموجي بريميوم داخل النص: رمز بديل مربوط بـ custom_emoji_id
        ceid, placeholder = custom_emoji
        text = f"{text.rstrip()} {placeholder}"
        offset = len(text[: -len(placeholder)].encode("utf-16-le")) // 2
        length = len(placeholder.encode("utf-16-le")) // 2
        kwargs_entities = [
            {"type": "custom_emoji", "offset": offset, "length": length,
             "custom_emoji_id": str(ceid)}
        ]
    kwargs = {"chat_id": message.chat_id, "text": text}
    if kwargs_entities:
        kwargs["entities"] = kwargs_entities
    connection_id = getattr(message, "business_connection_id", None)
    if connection_id:
        kwargs["business_connection_id"] = connection_id
    # في المجموعات: الرد يكون ردًا على رسالة الشخص نفسه عشان يبين لمن الرد
    chat_type = getattr(getattr(message, "chat", None), "type", None)
    if chat_type in (ChatType.GROUP, ChatType.SUPERGROUP) and getattr(message, "message_id", None):
        kwargs["reply_to_message_id"] = message.message_id
        kwargs["allow_sending_without_reply"] = True
    try:
        await context.bot.send_message(**kwargs)
    except TypeError:
        kwargs.pop("business_connection_id", None)
        await context.bot.send_message(**kwargs)


async def show_typing(context: ContextTypes.DEFAULT_TYPE, message) -> None:
    try:
        kwargs = {"chat_id": message.chat_id, "action": ChatAction.TYPING}
        connection_id = getattr(message, "business_connection_id", None)
        if connection_id:
            kwargs["business_connection_id"] = connection_id
        await context.bot.send_chat_action(**kwargs)
    except Exception:  # noqa: BLE001
        pass


def normalize_arabic(text: str) -> str:
    """توحيد بسيط للنص العربي لكشف كلمة النداء."""
    low = _TASHKEEL_RE.sub("", text or "")
    low = low.translate(_AR_NORMALIZE)
    low = re.sub(r"[\u200c\u200d]", "", low)
    low = re.sub(r"(.)\1{2,}", r"\1", low)
    return low


def has_wake_word(text: str) -> bool:
    """هل ينادي المستخدم البوت باسمه (فوفو)؟ يعامل معاملة المنشن."""
    norm = normalize_arabic(text)
    return any(word in norm for word in WAKE_WORDS)


INSULT_BANK = (
    # حيوانات
    "يا تيس", "يا حمار", "يا كلب", "يا خروف", "يا ثور", "يا بقر", "يا جحش", "يا قرد",
    "يا ديك", "يا نعجة", "يا بغل", "يا ضبع",
    # العقل والفهم
    "يا مخبول", "يا مهبول", "يا مجنون", "يا معتوه", "يا راس البقر", "يا راس التيس",
    "يا ممسوح العقل", "يا ثقيل الفهم", "يا بليد", "يا غبي", "يا فاضي",
    # الشكل
    "يا قبيح", "يا دميم", "يا كراع", "يا خشبة", "يا فسطاط", "يا هيكل", "يا مقلب",
    "يا خلقة الجمل", "يا وجه البوم", "يا مشعوذ", "يا مسخ",
    # الأكل واللبس والجزم
    "يا جزمه", "يا نعال", "يا صندل", "يا شماغ مقلوب", "يا وزرة", "يا مريول",
    "يا خيشة", "يا كيس فحم", "يا طبق مندي", "يا فول", "يا بصل", "يا كبدة",
    # العين والجسد
    "يا عور", "يا حول", "يا خرع", "يا نحيل", "يا دب", "يا قزم", "يا رفيع",
    "يا كرش", "يا أصلع", "يا قرن",
    # الأصل والصنعة والموقف
    "يا فوضوي", "يا ساقط", "يا رخيص", "يا مكسر", "يا مسخرة", "يا طرطور",
    "يا صعلوك", "يا شحات", "يا بواب", "يا جبان", "يا خاين", "يا ناقص",
)


INSULT_DETECT_WORDS = (
    "كلب", "حمار", "جحش", "تيس", "خروف", "ثور", "قرد", "بغل", "بقرة", "ديك",
    "حقير", "غبي", "مخبول", "مهبول", "مجنون", "معتوه", "بليد", "تافه", "قذر",
    "وسخ", "زفت", "حثالة", "حيوان", "جزمه", "جزم", "نعال", "صندل", "مسخ",
    "قبيح", "دميم", "خرع", "قزم", "طرطور", "صعلوك", "جبان", "خاين", "ساقط",
    "رخيص", "مسخرة", "فوضوي", "مقرف", "بنيري", "نصاب", "كذاب", "احمق", "أحمق",
    "غثيث", "سخيف", "خبل", "هبل", "خرا", "زبالة",
)


def is_insult_message(text: str) -> bool:
    """هل رسالة الطرف الآخر فيها سبة موجّهة للبوت أو لصاحب الحساب؟ الشك = لا."""
    value = (text or "").strip().lower()
    if not value:
        return False
    for word in INSULT_DETECT_WORDS:
        if word in value:
            return True
    return False


def strip_insults_from_reply(text: str) -> str:
    """يشيل أي سبة من رد ما كان المفروض يحتوي سبة."""
    out = text or ""
    for word in INSULT_BANK:
        out = out.replace(word, "")
    for word in INSULT_DETECT_WORDS:
        out = out.replace("يا " + word, "").replace("يا" + word, "")
    out = re.sub(r"\s{2,}", " ", out).strip(" ،,.-—\n")
    return out


NAME_CALL_WHITELIST = ("خوي",)


def strip_invented_names(text: str, allowed_name: str = "", allow_call: bool = True) -> str:
    """يشيل أي مناداة باسم أو لقب غير اسم صاحب الحساب الحقيقي."""
    if not text:
        return text
    allowed = (allowed_name or "").strip().split(" ")[0] if (allowed_name or "").strip() else ""

    def repl(match):
        word = match.group(1)
        if allowed and word == allowed:
            return match.group(0) if allow_call else ""
        if word in NAME_CALL_WHITELIST:
            return match.group(0)
        return ""

    out = re.sub(r"(?:^|\s)يا\s+([^\s،,.!؟:؛«»\"]+)", repl, text)
    out = re.sub(r"\s{2,}", " ", out).strip(" ،,")
    return out


def insults_used_in(text: str) -> list:
    """أي شتائم من البنك استخدمها الرد (كشف بالكلمة داخل النص)."""
    value = text or ""
    return [word for word in INSULT_BANK if word in value]


def avoid_insults_text(used: list) -> str:
    if not used:
        return ""
    return "، ".join(used[-40:])


def strip_trailing_question(text: str) -> str:
    """يشيل سؤال الختام من الرد (لو فيه جزء قبله ينفع يبقى لحاله)."""
    value = (text or "").strip()
    if not value.endswith(("؟", "?")):
        return text
    for sep in ("،", ",", "؛"):
        idx = value.rfind(sep)
        if idx > 0:
            head = value[:idx].strip()
            if len(head.split()) >= 2:
                return head
    parts = [part for part in re.split(r"(?<=[؟?])\s+", value) if part.strip()]
    if len(parts) > 1:
        return " ".join(parts[:-1]).strip()
    return text


def group_should_reply(message, bot_username: Optional[str], bot_id: Optional[int]) -> bool:
    """في المجموعات: نرد بس لما يُذكر البوت أو يُسأل سؤال."""
    text = message_text(message)
    low = (text or "").lower()
    if has_wake_word(text):
        return True
    if bot_username and f"@{bot_username.lower()}" in low:
        return True
    for entity in (getattr(message, "entities", None) or []):
        if getattr(entity, "type", "") != "text_mention":
            continue
        user = getattr(entity, "user", None)
        if user is not None and bot_id is not None and getattr(user, "id", None) == bot_id:
            return True
    replied = getattr(message, "reply_to_message", None)
    if replied is not None and bot_id is not None:
        author = getattr(replied, "from_user", None)
        if author is not None and getattr(author, "id", None) == bot_id:
            return True
    if "؟" in (text or "") or "?" in (text or ""):
        return True
    return False


def message_text(message) -> str:
    return (message.text or message.caption or "").strip()


PANEL_PER_PAGE = 8  # ٥–٨ ملصقات بالصفحة مع معاينة مرئية


VOICE_MODE_LABELS = {
    "text_voice": "نص + صوت 🔊",
    "voice": "صوت بس 🔊",
    "off": "نص بس (الصوت مطفي) 🔇",
}


def panel_text(store: Store) -> str:
    state = "شغّال ✅ — أرد على الناس" if store.is_away() else "موقوف ⏸ — ما أرد على أحد"
    return (
        "🎛 لوحة التحكم\n\n"
        f"وضع الغياب: {state}\n"
        f"الملصقات المحفوظة: {store.count_stickers()}\n\n"
        "من الأزرار تحت، أو بالأوامر: /away /back /status /voice /stickers /addsticker /addpack /delsticker"
    )


def voice_panel_text(store: Store, cfg: "Config") -> str:
    mode = voice_mode(store, cfg)
    echo = "شغّال ✅" if owner_chat_voice_on(store) else "مطفي ⛔"
    return (
        "🔊 إعدادات الصوت\n\n"
        "الصوت يشتغل في محادثتك أنت بس — أي رد يروح لشخص ثاني يوصل نص بدون صوت.\n\n"
        f"الوضع الحالي: {VOICE_MODE_LABELS.get(mode, mode)}\n"
        f"وضع المحادثة الصوتية: {echo}\n\n"
        "• وضع المحادثة الصوتية: أي رسالة تكتبها أنت، البوت يفهمها ويرد عليها، وردّه يوصلك صوت.\n"
        "• نص + صوت: كل رد يجيك مكتوب ومعه voice note بنفس الكلام.\n"
        "• صوت بس: voice note بدون نص.\n"
        "• نص بس: الردود مكتوبة، بدون صوت.\n\n"
        "الصوت: Sulafat — بنت، صنعاني دافئ، والإحساس يتغيّر حسب مزاج الرد."
    )


def voice_panel_keyboard(store: Store, cfg: "Config") -> InlineKeyboardMarkup:
    mode = voice_mode(store, cfg)
    on = mode != "off"

    def mark(value: str) -> str:
        return "✅ " if mode == value else ""

    echo_on = owner_chat_voice_on(store)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "وضع المحادثة الصوتية: مطفي ⛔" if echo_on else "وضع المحادثة الصوتية: شغّال ✅",
            callback_data="vm:chatvoice",
        )],
        [InlineKeyboardButton("الصوت: مطفي ⛔" if on else "الصوت: شغّال ✅", callback_data="vm:toggle")],
        [InlineKeyboardButton(mark("text_voice") + "نص + صوت", callback_data="vm:text_voice")],
        [
            InlineKeyboardButton(mark("voice") + "صوت بس", callback_data="vm:voice"),
            InlineKeyboardButton(mark("off") + "نص بس", callback_data="vm:off"),
        ],
        [InlineKeyboardButton("🏠 رجوع", callback_data="panel:home")],
    ])


async def send_voice_panel(context: ContextTypes.DEFAULT_TYPE, message, store: Store, cfg: "Config") -> None:
    kwargs = {
        "chat_id": message.chat_id,
        "text": voice_panel_text(store, cfg),
        "reply_markup": voice_panel_keyboard(store, cfg),
    }
    connection_id = getattr(message, "business_connection_id", None)
    if connection_id:
        kwargs["business_connection_id"] = connection_id
    try:
        await context.bot.send_message(**kwargs)
    except Exception as exc:  # noqa: BLE001
        LOG.error("فشل إرسال لوحة الصوت: %s", exc)


def panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("▶️ تشغيل الردود", callback_data="panel:away"),
            InlineKeyboardButton("⏸ إيقاف الردود", callback_data="panel:back"),
        ],
        [
            InlineKeyboardButton("📊 الحالة", callback_data="panel:status"),
            InlineKeyboardButton("🔊 الصوت", callback_data="panel:voice"),
        ],
        [
            InlineKeyboardButton("👤 ملصقات الخاص", callback_data="panel:stickers:0:private"),
            InlineKeyboardButton("👥 ملصقات المجموعات", callback_data="panel:stickers:0:groups"),
        ],
        [
            InlineKeyboardButton("⭐ المفضلة", callback_data="panel:favs"),
            InlineKeyboardButton("➕ إضافة حزمة", callback_data="panel:addpack"),
        ],
        [
            InlineKeyboardButton("⭐ إضافة حزمة مميزة", callback_data="panel:addpackfav"),
        ],
    ])


def sticker_positions(store: Store) -> dict:
    """خريطة id → الرقم العالمي (نفس ترقيم /stickers و/fav رقم و/delsticker رقم)."""
    return {row[0]: index + 1 for index, row in enumerate(store.list_stickers())}


def stickers_text(store: Store, page: int = 0, category: Optional[str] = None) -> str:
    rows = store.list_stickers(category=category)
    total = len(rows)
    if not total:
        if category == "groups":
            return (
                "👥 ما في ملصقات مجموعات محفوظة.\n\n"
                "أضف حزمة: زر «➕ إضافة حزمة» واختر «مجموعات»."
            )
        if category == "private":
            return (
                "👤 ما في ملصقات خاص محفوظة.\n\n"
                "أضف حزمة: زر «➕ إضافة حزمة» واختر «خاص»."
            )
        return (
            "🧩 ما في ملصقات محفوظة.\n\n"
            "أرسل /addsticker وبعدها أرسل الملصق، أو رد على ملصق بالأمر."
        )
    pages = max(1, (total + PANEL_PER_PAGE - 1) // PANEL_PER_PAGE)
    page = max(0, min(page, pages - 1))
    if category:
        head = f"{'👥' if category == 'groups' else '👤'} ملصقات {category_label(category)} ({total})"
    else:
        head = f"🧩 كل ملصقاتك ({total})"
    return (
        f"{head} — صفحة {page + 1} من {pages}\n"
        f"خاص: {store.count_stickers('private')} · مجموعات: {store.count_stickers('groups')}"
        f" · مميزة: {store.count_favorites()}\n\n"
        "أرسلت لك ملصقات هذي الصفحة فوق، وكل واحد قبله رقمه.\n"
        "الأزرار: ☆/⭐ نجمة = علّم كمفضل · 👁 شخص = عرض · 🗑 حذف = يحذفه.\n"
        "ونفس الرقم يشتغل بالأوامر: /fav 12 و /delsticker 12."
    )


def stickers_keyboard(store: Store, page: int = 0, category: Optional[str] = None) -> InlineKeyboardMarkup:
    rows = store.list_stickers(category=category)
    positions = sticker_positions(store)
    total = len(rows)
    pages = max(1, (total + PANEL_PER_PAGE - 1) // PANEL_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * PANEL_PER_PAGE:(page + 1) * PANEL_PER_PAGE]
    cat_key = category or "all"

    keyboard = []
    for row in chunk:
        number = positions.get(row[0], 0)
        marked = len(row) > 6 and row[6]
        keyboard.append([
            InlineKeyboardButton(
                ("⭐" if marked else "☆") + f" نجمة {number}", callback_data=f"fav:{row[0]}:{cat_key}"
            ),
            InlineKeyboardButton(f"👁 شخص {number}", callback_data=f"stk:{row[0]}"),
            InlineKeyboardButton(f"🗑 حذف {number}", callback_data=f"del:{row[0]}:{cat_key}"),
        ])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"panel:stickers:{page - 1}:{cat_key}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"panel:stickers:{page + 1}:{cat_key}"))
    if nav:
        keyboard.append(nav)

    keyboard.append([
        InlineKeyboardButton("➕ إضافة حزمة", callback_data="panel:addpack"),
        InlineKeyboardButton("🏠 رجوع", callback_data="panel:home"),
    ])
    return InlineKeyboardMarkup(keyboard)


async def send_sticker_page(
    context: ContextTypes.DEFAULT_TYPE, message, store: Store, page: int = 0,
    category: Optional[str] = None,
) -> None:
    """يرسل ملصقات الصفحة نفسها كرسائل، وكل واحد قبله رقمه."""
    rows = store.list_stickers(category=category)
    positions = sticker_positions(store)
    pages = max(1, (len(rows) + PANEL_PER_PAGE - 1) // PANEL_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * PANEL_PER_PAGE:(page + 1) * PANEL_PER_PAGE]
    connection_id = getattr(message, "business_connection_id", None)
    sent = 0
    for row in chunk:
        number = positions.get(row[0], 0)
        try:
            text_kwargs = {"chat_id": message.chat_id, "text": f"رقم {number}"}
            sticker_kwargs = {"chat_id": message.chat_id, "sticker": row[1] or row[2]}
            if connection_id:
                text_kwargs["business_connection_id"] = connection_id
                sticker_kwargs["business_connection_id"] = connection_id
            await context.bot.send_message(**text_kwargs)
            await context.bot.send_sticker(**sticker_kwargs)
            sent += 1
        except Exception as exc:  # noqa: BLE001
            LOG.warning("تعذر إرسال معاينة الملصق %s: %s", row[0], exc)
    LOG.info(
        "معاينة ملصقات: chat=%s صفحة %s/%s تصنيف=%s أرسلنا=%s",
        message.chat_id, page + 1, pages, category or "all", sent,
    )


FAVS_PER_PAGE = 12
FAVS_SHOWN_PER_CATEGORY = 24


def favorites_text(store: Store, page: int = 0) -> str:
    fav_private = store.favorites("private")
    fav_groups = store.favorites("groups")
    total = len(fav_private) + len(fav_groups)
    if not total:
        head = "⭐ المفضلة — ما في شي مميز بعد."
    else:
        head = f"⭐ المفضلة ({total}) — خاص {len(fav_private)} · مجموعات {len(fav_groups)}"
    return (
        f"{head}\n"
        f"من أصل {store.count_stickers()} ملصق\n\n"
        "⭐ = شيل التمييز · ☆ = علّمها مميزة\n"
        "(البوت يفضّل المميزة وقت الرد)"
    )


def favorites_keyboard(store: Store, page: int = 0) -> InlineKeyboardMarkup:
    keyboard = []
    fav_private = store.favorites("private")
    fav_groups = store.favorites("groups")

    def button(row, marked: bool, current_page: int) -> InlineKeyboardButton:
        category = row[5] if len(row) > 5 else "private"
        tag = "👥" if category == "groups" else "👤"
        return InlineKeyboardButton(
            f"{'⭐' if marked else '☆'} {row[3] or '🙂'} {tag}",
            callback_data=f"favs:{row[0]}:{current_page}",
        )

    def add_rows(rows, marked: bool, current_page: int) -> None:
        line = []
        for row in rows:
            line.append(button(row, marked, current_page))
            if len(line) == 4:
                keyboard.append(line)
                line = []
        if line:
            keyboard.append(line)

    if fav_private:
        keyboard.append([
            InlineKeyboardButton(f"— ⭐ خاص ({len(fav_private)}) —", callback_data="favs:noop")
        ])
        add_rows(fav_private[:FAVS_SHOWN_PER_CATEGORY], True, page)
    if fav_groups:
        keyboard.append([
            InlineKeyboardButton(f"— ⭐ مجموعات ({len(fav_groups)}) —", callback_data="favs:noop")
        ])
        add_rows(fav_groups[:FAVS_SHOWN_PER_CATEGORY], True, page)

    others = [
        row for row in store.list_stickers(category="private")
        if not (len(row) > 6 and row[6])
    ] + [
        row for row in store.list_stickers(category="groups")
        if not (len(row) > 6 and row[6])
    ]
    pages = max(1, (len(others) + FAVS_PER_PAGE - 1) // FAVS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = others[page * FAVS_PER_PAGE:(page + 1) * FAVS_PER_PAGE]
    if chunk:
        keyboard.append([
            InlineKeyboardButton(
                f"— ☆ ضيف للمفضلة ({page + 1}/{pages}) —", callback_data="favs:noop"
            )
        ])
        add_rows(chunk, False, page)

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"panel:favs:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"panel:favs:{page + 1}"))
    if nav:
        keyboard.append(nav)

    keyboard.append([
        InlineKeyboardButton("🧩 كل الملصقات", callback_data="panel:stickers:0:all"),
        InlineKeyboardButton("🏠 رجوع", callback_data="panel:home"),
    ])
    return InlineKeyboardMarkup(keyboard)


async def send_panel(context: ContextTypes.DEFAULT_TYPE, message, store: Store) -> None:
    kwargs = {
        "chat_id": message.chat_id,
        "text": panel_text(store),
        "reply_markup": panel_keyboard(),
    }
    connection_id = getattr(message, "business_connection_id", None)
    if connection_id:
        kwargs["business_connection_id"] = connection_id
    try:
        sent = await context.bot.send_message(**kwargs)
        LOG.info("اللوحة انرسلت: chat=%s msg=%s", kwargs["chat_id"], getattr(sent, "message_id", "?"))
    except Exception as exc:  # noqa: BLE001
        LOG.error("فشل إرسال اللوحة إلى chat=%s: %s", kwargs["chat_id"], exc, exc_info=exc)
        raise


async def edit_panel(
    query, store: Store, page: int = 0, view: str = "home", category: Optional[str] = None,
    cfg: Optional["Config"] = None,
) -> None:
    if view == "voice" and cfg is not None:
        text, markup = voice_panel_text(store, cfg), voice_panel_keyboard(store, cfg)
    elif view == "favs":
        text, markup = favorites_text(store, page), favorites_keyboard(store, page)
    elif view == "stickers":
        text, markup = stickers_text(store, page, category), stickers_keyboard(store, page, category)
    else:
        text, markup = panel_text(store), panel_keyboard()
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except Exception as exc:  # noqa: BLE001
        LOG.debug("تعذر تعديل اللوحة (%s)، نرسل وحدة جديدة", exc)
        try:
            await query.message.reply_text(text, reply_markup=markup)
        except Exception as exc2:  # noqa: BLE001
            LOG.warning("تعذر إرسال اللوحة: %s", exc2)


def sticker_wait_key(user_id: int) -> str:
    return f"sticker_wait:{user_id}"


def set_sticker_wait(store: Store, user_id: int, active: bool) -> None:
    store.set(sticker_wait_key(user_id), str(int(time.time())) if active else "")


def sticker_wait_active(store: Store, user_id: int) -> bool:
    raw = store.get(sticker_wait_key(user_id))
    if not raw:
        return False
    try:
        started = int(raw)
    except ValueError:
        return False
    return time.time() - started <= 300


async def download_bytes(context: ContextTypes.DEFAULT_TYPE, file_id: str) -> Optional[bytes]:
    try:
        file = await context.bot.get_file(file_id)
        data = await file.download_as_bytearray()
        return bytes(data)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("تعذر تنزيل الملف %s: %s", file_id[:12], exc)
        return None


async def describe_media(context: ContextTypes.DEFAULT_TYPE, message) -> dict:
    """يفهم الملصق/الصورة/الصوت ويجهز وصفًا وأجزاء للمزود."""
    media = {"note": "", "gemini": [], "openrouter": [], "kind": ""}

    if message.sticker:
        sticker = message.sticker
        kind = "متحرك" if getattr(sticker, "is_animated", False) else (
            "فيديو" if getattr(sticker, "is_video", False) else "ثابت"
        )
        note = f"ملصق {kind}"
        if sticker.emoji:
            note += f" بإيموجي {sticker.emoji}"
        if getattr(sticker, "set_name", None):
            note += f" (من مجموعة {sticker.set_name})"
        media.update(note=note, kind="sticker")
        return media

    if message.photo:
        photo = message.photo[-1]
        note = "صورة"
        media.update(note=note, kind="photo")
        if (getattr(photo, "file_size", 0) or 0) <= MEDIA_MAX_BYTES:
            data = await download_bytes(context, photo.file_id)
            if data:
                encoded = base64.b64encode(data).decode("ascii")
                media["gemini"].append(
                    {"inlineData": {"mimeType": "image/jpeg", "data": encoded}}
                )
                media["openrouter"].append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}
                )
                media["note"] = note + " (الصورة مرفقة للتحليل)"
        return media

    audio = message.voice or message.audio
    if audio:
        note = "رسالة صوتية"
        if getattr(audio, "duration", None):
            note += f" ({int(audio.duration)} ثانية)"
        media.update(note=note, kind="voice")
        if (getattr(audio, "file_size", 0) or 0) <= MEDIA_MAX_BYTES:
            data = await download_bytes(context, audio.file_id)
            if data:
                mime = getattr(audio, "mime_type", None) or "audio/ogg"
                media["gemini"].append(
                    {
                        "inlineData": {
                            "mimeType": mime,
                            "data": base64.b64encode(data).decode("ascii"),
                        }
                    }
                )
                media["note"] = note + " (الصوت مرفق للتحليل)"
        return media

    if message.video_note:
        media.update(note="رسالة فيديو قصيرة (دائرية)", kind="video_note")
        return media
    if message.video:
        media.update(note="مقطع فيديو", kind="video")
        return media
    if message.document:
        name = getattr(message.document, "file_name", "") or "بدون اسم"
        media.update(note=f"ملف مرفق: {name}", kind="document")
        return media
    return media


async def send_sticker(context: ContextTypes.DEFAULT_TYPE, message, row) -> bool:
    if getattr(message, "business_connection_id", None):
        LOG.warning(
            "منعنا إرسال ملصق داخل محادثة Business (chat=%s) — الملصقات للخاص مع البوت فقط",
            getattr(message, "chat_id", "?"),
        )
        return False
    sticker_id = row[1] or row[2]
    LOG.info(
        "إرسال ملصق: chat=%s id=%s conn=%s",
        message.chat_id,
        row[0],
        getattr(message, "business_connection_id", None),
    )
    kwargs = {"chat_id": message.chat_id, "sticker": sticker_id}
    connection_id = getattr(message, "business_connection_id", None)
    if connection_id:
        kwargs["business_connection_id"] = connection_id
    chat_type = getattr(getattr(message, "chat", None), "type", None)
    if chat_type in (ChatType.GROUP, ChatType.SUPERGROUP) and getattr(message, "message_id", None):
        kwargs["reply_to_message_id"] = message.message_id
        kwargs["allow_sending_without_reply"] = True
    try:
        await context.bot.send_sticker(**kwargs)
        return True
    except TypeError:
        kwargs.pop("business_connection_id", None)
        try:
            await context.bot.send_sticker(**kwargs)
            return True
        except Exception as exc:  # noqa: BLE001
            LOG.warning("فشل إرسال الملصق %s: %s", row[0], exc)
            return False
    except Exception as exc:  # noqa: BLE001
        LOG.warning("فشل إرسال الملصق %s: %s", row[0], exc)
        return False


def parse_pack_name(argument: str) -> str:
    """يقبل رابط https://t.me/addstickers/NAME أو الاسم لحاله."""
    text = (argument or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if "addemoji" in lowered or "addtheme" in lowered or "addemoji/" in lowered:
        return ""
    if "://" in lowered or "t.me/" in lowered:
        if "addstickers" not in lowered:
            return ""  # رابط مو حزمة ملصقات
    for marker in ("t.me/addstickers/", "addstickers/"):
        if marker in lowered:
            text = text[lowered.index(marker) + len(marker):]
            break
    text = text.split("?")[0].split("#")[0].strip().strip("/")
    if "/" in text:
        text = text.split("/")[0]
    return text


def parse_emoji_pack_name(argument: str) -> str:
    """يستخرج اسم حزمة الإيموجي من رابط addemoji."""
    text = (argument or "").strip()
    lowered = text.lower()
    for marker in ("t.me/addemoji/", "addemoji/"):
        if marker in lowered:
            name = text[lowered.index(marker) + len(marker):]
            return name.split("?")[0].split("#")[0].strip().strip("/").split("/")[0]
    return ""


async def import_emoji_pack(
    context: ContextTypes.DEFAULT_TYPE,
    store: Store,
    argument: str,
    chat_id: int,
    added_by: str,
    category: str = DEFAULT_STICKER_CATEGORY,
    favorite: bool = True,
) -> str:
    """يحفظ إيموجي الحزمة كإيموجي بريميوم (custom emoji) — بدون أي رسالة في المحادثة.

    الاستيراد صامت تمامًا: ما نرسل ولا ملصق ولا صورة في محادثة المستخدم.
    نقرأ الحزمة بـ getStickerSet ونحفظ custom_emoji_id لكل عنصر، وهذا اللي ينرسل
    بعدين داخل نص الردود. أي ملصقات قديمة مستوردة من نفس الحزمة (مضببة 100×100) تنحذف.
    """
    name = parse_emoji_pack_name(argument)
    if not name:
        return "أرسل رابط حزمة إيموجي مثل: https://t.me/addemoji/NAME"
    try:
        pack = await context.bot.get_sticker_set(name)
    except Exception as exc:  # noqa: BLE001
        LOG.info("getStickerSet (emoji) فشل (%s): %s", name, exc)
        return f"ما لقيت حزمة إيموجي باسم {name}. تأكد من الرابط."
    items = list(getattr(pack, "stickers", []) or [])
    if not items:
        return f"الحزمة {name} ما فيها عناصر."

    saved = 0
    for sticker in items:
        custom_id = getattr(sticker, "custom_emoji_id", None)
        if not custom_id:
            continue
        if store.add_custom_emoji(str(custom_id), getattr(sticker, "emoji", "") or "", name):
            saved += 1
    store.set(f"custom_imported:{name}", "1")

    removed = 0
    tag = f"emoji:{name}"
    for row in store.list_stickers():
        if len(row) > 4 and str(row[4] or "") == tag:
            if store.delete_sticker_by_id(row[0]):
                removed += 1

    total_pack = sum(1 for st in items if getattr(st, "custom_emoji_id", None))
    LOG.info(
        "حزمة إيموجي %s: حفظنا %s إيموجي بريميوم جديد (من %s، المجموع %s) | حذفنا %s ملصق قديم | صفر إرسال",
        name, saved, total_pack, store.count_custom_emojis(), removed,
    )
    return f"تمت إضافة الحزمة ({total_pack} إيموجي) ✅"


def sticker_kind(sticker) -> str:
    if getattr(sticker, "is_animated", False):
        return "متحرك"
    if getattr(sticker, "is_video", False):
        return "فيديو"
    return "ثابت"


def parse_pack_argument(argument: str) -> tuple:
    """يرجع (التصنيف, الاسم أو الرابط). التصنيف الافتراضي: خاص."""
    text = (argument or "").strip()
    category = DEFAULT_STICKER_CATEGORY
    words = (
        ("مجموعات", "groups"),
        ("مجموعة", "groups"),
        ("groups", "groups"),
        ("group", "groups"),
        ("خاص", "private"),
        ("خاصة", "private"),
        ("private", "private"),
    )
    for word, cat in words:
        if text.lower().startswith(word):
            rest = text[len(word):].lstrip(" :،-")
            if rest:
                return cat, rest
    return category, text


PACK_FAVORITE_WORDS = ("مميز", "مميزة", "مفضلة", "مفضله", "fav", "favorite", "favourite")
PACK_GROUP_WORDS = ("مجموعات", "مجموعة", "مجموعه", "groups", "group")
PACK_PRIVATE_WORDS = ("خاص", "خاصة", "خاصه", "private")


def parse_pack_intent(text: str) -> tuple:
    """يفهم التصنيف والتمييز من أي مكان في الرسالة (قبل الرابط أو بعده)."""
    category = DEFAULT_STICKER_CATEGORY
    favorite = False
    keep = []
    for token in (text or "").split():
        clean = token.strip().strip("،:؛,.").lower()
        if clean in PACK_FAVORITE_WORDS:
            favorite = True
            continue
        if clean in PACK_GROUP_WORDS:
            category = "groups"
            continue
        if clean in PACK_PRIVATE_WORDS:
            category = "private"
            continue
        keep.append(token)
    return category, favorite, " ".join(keep).strip()


def pack_wait_key(user_id: int) -> str:
    return f"pack_wait:{user_id}"


def set_pack_wait(store: Store, user_id: int, active: bool, category: str = "") -> None:
    store.set(pack_wait_key(user_id), str(int(time.time())) if active else "")
    store.set(f"pack_wait_cat:{user_id}", category if active else "")


def set_pack_wait_favorite(store: Store, user_id: int, favorite: bool) -> None:
    store.set(f"pack_wait_fav:{user_id}", "1" if favorite else "")


def pack_wait_favorite(store: Store, user_id: int) -> bool:
    return store.get(f"pack_wait_fav:{user_id}") == "1"


def pack_wait_category(store: Store, user_id: int) -> str:
    category = store.get(f"pack_wait_cat:{user_id}") or DEFAULT_STICKER_CATEGORY
    return category if category in STICKER_CATEGORIES else DEFAULT_STICKER_CATEGORY


def pack_wait_active(store: Store, user_id: int) -> bool:
    raw = store.get(pack_wait_key(user_id))
    if not raw:
        return False
    try:
        started = int(raw)
    except ValueError:
        return False
    return time.time() - started <= 300


async def import_pack(
    context: ContextTypes.DEFAULT_TYPE,
    store: Store,
    argument: str,
    added_by: str,
    category: str = DEFAULT_STICKER_CATEGORY,
    favorite: bool = False,
) -> str:
    """يستورد حزمة ملصقات كاملة (حد ١٢٠ للحزمة و٣٠٠ إجمالي) داخل تصنيف."""
    if category not in STICKER_CATEGORIES:
        category = DEFAULT_STICKER_CATEGORY
    parsed_category, parsed_argument = parse_pack_argument(argument)
    if parsed_category != DEFAULT_STICKER_CATEGORY:
        category = parsed_category
    argument = parsed_argument
    name = parse_pack_name(argument)
    if not name:
        lowered_arg = (argument or "").lower()
        if "addemoji" in lowered_arg or "addtheme" in lowered_arg:
            return (
                "هذا رابط إيموجي مو حزمة ملصقات — أرسل رابط addstickers.\n"
                "مثال: https://t.me/addstickers/NAME"
            )
        if "://" in lowered_arg or "t.me/" in lowered_arg:
            return (
                "هذا الرابط مو رابط حزمة ملصقات — لازم يكون فيه addstickers.\n"
                "مثال: https://t.me/addstickers/NAME"
            )
        return "اكتب اسم الحزمة أو رابطها، مثال: /addpack https://t.me/addstickers/NAME"
    try:
        pack = await context.bot.get_sticker_set(name)
    except Exception as exc:  # noqa: BLE001
        LOG.info("getStickerSet فشل (%s): %s", name, exc)
        return f"ما لقيت حزمة باسم {name}. تأكد من الرابط أو الاسم وجرب مرة ثانية."

    stickers = list(getattr(pack, "stickers", []) or [])
    if not stickers:
        return f"الحزمة {getattr(pack, 'name', name)} ما فيها ملصقات."

    kinds = {"ثابت": 0, "متحرك": 0, "فيديو": 0}
    for sticker in stickers:
        kinds[sticker_kind(sticker)] += 1
    pack_set_name = getattr(pack, "name", name)
    rows = [
        (
            sticker.file_id,
            getattr(sticker, "file_unique_id", None),
            getattr(sticker, "emoji", "") or "",
            added_by,
            getattr(sticker, "set_name", "") or pack_set_name,
            category,
        )
        for sticker in stickers
    ]
    added = 0
    duplicate = 0
    for start in range(0, len(rows), 200):  # دفعات عشان ما نعلّق القاعدة
        batch_added, batch_dup = store.add_stickers_bulk(rows[start:start + 200])
        added += batch_added
        duplicate += batch_dup

    pack_name = getattr(pack, "name", name)
    lines = [f"حزمة {pack_name} ({category_label(category)}): انضاف {added} ملصق."]

    if duplicate:
        lines.append(f"ومكرر ما انحسب: {duplicate}.")
    kinds_text = "، ".join(f"{k} {v}" for k, v in kinds.items() if v)
    if kinds_text:
        lines.append("الأنواع: " + kinds_text + ".")
    if favorite:
        marked = store.favorite_pack(pack_name, category)
        lines.append(f"وعلّمتها مميزة: {marked} ملصق ⭐ (المميزة الحالية: {store.count_favorites()}).")
    lines.append(
        f"المجموع الحالي: {store.count_stickers()} ملصق "
        f"(خاص {store.count_stickers('private')} · مجموعات {store.count_stickers('groups')}). "
        f"الحزمة فيها {store.count_pack(pack_name)}."
    )
    return "\n".join(lines)


def save_sticker(store: Store, sticker, added_by: str) -> str:
    new_id = store.add_sticker(
        sticker.file_id,
        getattr(sticker, "file_unique_id", None),
        getattr(sticker, "emoji", "") or "",
        added_by,
        getattr(sticker, "set_name", "") or "",
        DEFAULT_STICKER_CATEGORY,
    )
    if new_id is None:
        return "هذا الملصق محفوظ من قبل."

    return f"حفظته. رقمه {store.count_stickers()}. (/stickers يعرض القائمة)"


SAY_PREFIXES = ("قولي ", "قول ", "قولولي ")


def parse_say_command(text: str) -> str:
    """يستخرج النص المطلوب نطقه من «/say نص» أو «قولي نص». يرجع "" لو ما فيه طلب."""
    raw = (text or "").strip()
    if not raw:
        return ""
    word = raw.split(maxsplit=1)[0].lower().split("@")[0]
    phrase = ""
    if word in ("/say", "/قولي", "/قول"):
        parts = raw.split(maxsplit=1)
        phrase = parts[1].strip() if len(parts) > 1 else ""
    else:
        for prefix in SAY_PREFIXES:
            if raw.startswith(prefix):
                phrase = raw[len(prefix):].strip()
                break
    return phrase.strip().strip('"').strip("«»").strip()


async def handle_owner_commands(
    context: ContextTypes.DEFAULT_TYPE, message, text: str, cfg: Config, store: Store
) -> bool:
    """يعالج أوامر صاحب الحساب. يرجع True إذا كان النص أمرًا معروفًا."""
    parts = (text or "").strip().split(maxsplit=1)
    word = parts[0].lower().split("@")[0] if parts else ""
    argument = parts[1].strip() if len(parts) > 1 else ""

    if word == "/start":
        await send_panel(context, message, store)
        return True

    # «/say نص» أو «قولي نص» → البوت يقول النص حرفيًا بصوت
    say_phrase = parse_say_command(text)
    if say_phrase:
        if say_phrase:
            LOG.info("طلب نطق حرفي: %r", say_phrase[:80])
            sent = await send_voice_reply(context, message, say_phrase, cfg, literal=True)
            if not sent:
                await send_reply(context, message, say_phrase)
            return True

    if word in ("/voice", "/settings", "/sound"):
        if argument:
            reply = owner_command_reply(cfg, store, text)
            if reply:
                await send_reply(context, message, reply)
        else:
            await send_voice_panel(context, message, store, cfg)
        return True

    if word in ("/away", "/back", "/status"):
        reply = owner_command_reply(cfg, store, text)
        if reply:
            await send_reply(context, message, reply)
        return True

    if word == "/addsticker":
        replied = getattr(message, "reply_to_message", None)
        target = getattr(replied, "sticker", None) if replied else None
        if target is not None:
            await send_reply(context, message, save_sticker(store, target, str(message.from_user.id)))
            return True
        set_sticker_wait(store, message.from_user.id, True)
        await send_reply(
            context,
            message,
            "طيب، أرسل الملصق الحين وأنا أحفظه (خلال ٥ دقايق).",
        )
        return True

    if word == "/addpack":
        set_pack_wait(store, message.from_user.id, False)
        if not argument:
            set_pack_wait(store, message.from_user.id, True)
            await send_reply(
                context,
                message,
                "أرسل رابط الحزمة أو اسمها الحين وأنا أستوردها كلها (خلال ٥ دقايق).\n"
                "مثال: https://t.me/addstickers/NAME\n"
                "لحزم المجموعات: اكتب «مجموعات» قبل الرابط — والافتراضي «خاص».",
            )
            return True
        category, favorite, pack_arg = parse_pack_intent(argument)
        reply = await import_pack(
            context, store, pack_arg, str(message.from_user.id), category, favorite
        )
        await send_reply(context, message, reply)
        return True

    if word == "/addemoji":
        if not argument:
            await send_reply(
                context,
                message,
                "أرسل رابط حزمة الإيموجي بعد الأمر، مثال:\n/addemoji https://t.me/addemoji/NAME",
            )
            return True
        category, favorite, arg = parse_pack_intent(argument)
        reply = await import_emoji_pack(
            context, store, arg or argument, message.chat_id, str(message.from_user.id),
            category, favorite or True,
        )
        await send_reply(context, message, reply)
        return True

    if word == "/cancel":
        set_pack_wait(store, message.from_user.id, False)
        set_sticker_wait(store, message.from_user.id, False)
        await send_reply(context, message, "ألغيت الانتظار. ما حفظت شي.")
        return True

    if word in ("/fav", "/favs"):
        if word == "/favs":
            rows = store.favorites()
            if not rows:
                await send_reply(
                    context, message, "ما في ملصقات مميزة. علّم ملصقًا بزر ⭐ في اللوحة أو /fav رقم."
                )
                return True
            lines = [f"ملصقاتك المميزة ({len(rows)}):"]
            for cat in ("private", "groups"):
                cat_rows = store.favorites(cat)
                lines.append("")
                lines.append(f"{category_label(cat)} ({len(cat_rows)}):")
                if not cat_rows:
                    lines.append("  ما في شي مميز")
                    continue
                for row in cat_rows:
                    lines.append(
                        f"  {row[0]} — {row[3] or '🙂'} ({row[4] or 'بدون حزمة'}) ⭐"
                    )
            await send_reply(context, message, "\n".join(lines))
            for row in rows[:5]:
                await send_sticker(context, message, row)
            return True

        replied = getattr(message, "reply_to_message", None)
        target = getattr(replied, "sticker", None) if replied else None
        sticker_id = None
        if target is not None:
            row = store.sticker_by_file(
                target.file_id, getattr(target, "file_unique_id", None)
            )
            if row is None:
                await send_reply(context, message, "هذا الملصق مو محفوظ. احفظه أولًا بـ /addsticker.")
                return True
            sticker_id = row[0]
        elif argument.strip().isdigit():
            sticker_id = int(argument.strip())
        else:
            await send_reply(context, message, "قل لي رقم الملصق: /fav 3 — أو رد على الملصق بـ /fav.")
            return True
        state = store.toggle_favorite(sticker_id)
        if state is None:
            await send_reply(context, message, f"ما لقيت ملصق برقم {sticker_id}.")
            return True
        await send_reply(
            context, message, f"⭐ علّمت الملصق {sticker_id} كمفضل." if state else f"شلت علامة الملصق {sticker_id}."
        )
        return True

    if word == "/stickers":
        total = store.count_stickers()
        if not total:
            await send_reply(
                context,
                message,
                "ما في ملصقات محفوظة. /addsticker لملصق واحد، أو /addpack لحزمة كاملة.",
            )
            return True
        pages = max(1, (total + STICKERS_PER_PAGE - 1) // STICKERS_PER_PAGE)
        try:
            page = int(argument) if argument.strip().isdigit() else 1
        except ValueError:
            page = 1
        page = max(1, min(page, pages))
        start = (page - 1) * STICKERS_PER_PAGE
        chunk = store.list_stickers(limit=STICKERS_PER_PAGE, offset=start)
        lines = [f"ملصقاتك ({total}) — صفحة {page}/{pages}"]
        if page == 1:
            for cat in ("private", "groups"):
                packs = [
                    (name, count)
                    for name, count in store.count_stickers_by_set(cat)
                    if name and name != "-"
                ]
                count = store.count_stickers(cat)
                head = f"{category_label(cat)} ({count}): "
                lines.append(head + ("، ".join(f"{n} ({c})" for n, c in packs) if packs else "ما في حزم"))
            lines.append("")
        for offset, row in enumerate(chunk):
            index = start + offset + 1
            emoji = row[3] or "🙂"
            pack = row[4] if len(row) > 4 and row[4] else ""
            cat = category_label(row[5] if len(row) > 5 else DEFAULT_STICKER_CATEGORY)
            tag = f"{pack} · {cat}" if pack else cat
            star = " ⭐" if len(row) > 6 and row[6] else ""
            lines.append(f"{index} — {emoji} ({tag}){star}")
        if page < pages:
            lines.append(f"\nالصفحة التالية: /stickers {page + 1}")
        await send_reply(context, message, "\n".join(lines))
        for row in chunk[:5]:
            await send_sticker(context, message, row)
        return True

    if word == "/delsticker":
        replied = getattr(message, "reply_to_message", None)
        target = getattr(replied, "sticker", None) if replied else None
        if target is not None:
            removed = store.delete_sticker_by_file(
                target.file_id, getattr(target, "file_unique_id", None)
            )
            await send_reply(context, message, "حذفته." if removed else "هذا الملصق مو محفوظ أصلًا.")
            return True
        if argument.lower().startswith("pack "):
            pack_name = parse_pack_name(argument[5:])
            if not pack_name:
                await send_reply(context, message, "اكتب اسم الحزمة: /delsticker pack NAME")
                return True
            removed = store.delete_stickers_by_set(pack_name)
            await send_reply(
                context,
                message,
                f"حذفت {removed} ملصق من حزمة {pack_name}." if removed else f"ما لقيت ملصقات من حزمة {pack_name}.",
            )
            return True
        if argument.lower() in ("all", "الكل"):
            count = store.delete_all_stickers()
            await send_reply(context, message, f"حذفت {count} ملصق." if count else "ما في شي أحذفه.")
            return True
        if argument.isdigit():
            removed = store.delete_sticker_at(int(argument))
            await send_reply(
                context,
                message,
                f"حذفت رقم {argument}." if removed else f"ما لقيت ملصق برقم {argument}.",
            )
            return True
        await send_reply(
            context,
            message,
            "قل لي رقم الملصق: /delsticker 3 — أو /delsticker pack NAME — أو /delsticker all — أو رد على الملصق بالأمر.",
        )
        return True

    return False


async def maybe_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, message) -> None:
    cfg: Config = context.application.bot_data["cfg"]
    store: Store = context.application.bot_data["store"]

    sender = message.from_user
    if sender is None or sender.is_bot:
        return
    chat_type = message.chat.type
    is_group = chat_type in (ChatType.GROUP, ChatType.SUPERGROUP)
    if chat_type != ChatType.PRIVATE and not is_group:
        LOG.debug("تجاهل رسالة من نوع شات %s", chat_type)
        return

    connection_id = getattr(message, "business_connection_id", None)
    text = message_text(message)
    LOG.info(
        "رسالة: user=%s chat=%s type=%s conn=%s نص=%r",
        sender.id,
        message.chat_id,
        message.chat.type,
        connection_id,
        (text or "")[:60],
    )

    # صاحب الحساب نفسه يكتب داخل محادثة Business مع شخص آخر → ما نرد إطلاقًا
    if connection_id and is_owner(cfg, store, sender.id):
        LOG.info(
            "رسالة من صاحب الحساب داخل محادثة Business (chat=%s) — تجاهل تام",
            message.chat_id,
        )
        return

    owner = is_owner(cfg, store, sender.id, connection_id) and not is_group
    if owner:
        if message.sticker and sticker_wait_active(store, sender.id):
            set_sticker_wait(store, sender.id, False)
            await send_reply(context, message, save_sticker(store, message.sticker, str(sender.id)))
            return
        if text and pack_wait_active(store, sender.id) and not text.startswith("/"):
            chosen = pack_wait_category(store, sender.id)
            set_pack_wait(store, sender.id, False)  # محاولة وحدة فقط
            category, intent_favorite, pack_arg = parse_pack_intent(text)
            # المستخدم ضغط «إضافة حزمة» وبعدها لصق رابط إيموجي → نحوّله بدل ما نلغي
            if "addemoji" in text.lower():
                await send_reply(
                    context,
                    message,
                    await import_emoji_pack(
                        context, store, pack_arg or text, message.chat_id, str(sender.id),
                        category, intent_favorite or True,
                    ),
                )
                return
            if "addtheme" in text.lower():
                await send_reply(
                    context,
                    message,
                    "هذا رابط ثيم مو حزمة ملصقات — أرسل رابط addstickers أو addemoji.",
                )
                return
            if not looks_like_pack(pack_arg):
                await send_reply(
                    context,
                    message,
                    "ما فهمت اسم حزمة، فألغيت الإضافة (ما حفظت شي).\n\n"
                    "لو تبي تضيفها: اضغط «➕ إضافة حزمة» أو /addpack، "
                    "وأرسل رابط مثل https://t.me/addstickers/NAME",
                )
                return
            if category == DEFAULT_STICKER_CATEGORY:
                category = chosen
            favorite = intent_favorite or pack_wait_favorite(store, sender.id)
            set_pack_wait_favorite(store, sender.id, False)
            await send_reply(
                context,
                message,
                await import_pack(context, store, pack_arg, str(sender.id), category, favorite),
            )
            return
        # رابط إيموجي → نحوّله لملصقات قابلة للإرسال
        if text and "addemoji" in text.lower():
            intent_category, intent_favorite, intent_arg = parse_pack_intent(text)
            await send_reply(
                context,
                message,
                await import_emoji_pack(
                    context, store, intent_arg or text, message.chat_id, str(sender.id),
                    intent_category, intent_favorite or True,
                ),
            )
            return
        if text and "addtheme" in text.lower():
            await send_reply(
                context,
                message,
                "هذا رابط ثيم مو حزمة ملصقات — أرسل رابط addstickers أو addemoji.",
            )
            return
        # رابط حزمة لوحده (بدون أمر) → نضيفه على طول، خاص افتراضيًا
        if text and "addstickers" in text.lower():
            intent_category, intent_favorite, intent_arg = parse_pack_intent(text)
            if looks_like_pack(intent_arg):
                LOG.info("رابط حزمة مباشر: تصنيف=%s مميز=%s", intent_category, intent_favorite)
                await send_reply(
                    context,
                    message,
                    await import_pack(
                        context, store, intent_arg, str(sender.id), intent_category, intent_favorite
                    ),
                )
                return
        if await handle_owner_commands(context, message, text, cfg, store):
            return
        if text.startswith("/"):
            LOG.info("أمر غير معروف من صاحب الحساب: %r", text[:60])
            await send_reply(
                context,
                message,
                "أمر غير معروف. الأوامر: /start /away /back /status /stickers /addsticker "
                "/addpack /addemoji /delsticker /fav /favs /cancel",
            )
            return
        # صاحب الحساب في الخاص: نكمل ونرد دايمًا، بدون شرط وضع الغياب.
    else:
        if text.split("@")[0].lower() == "/id":
            await send_reply(context, message, f"آيديك في تيليجرام: {sender.id}")
            return
        # أوامر التحكم من غير المالك: ما تنفّذ شي، وتنعامل ككلام عادي
        if text.startswith("/"):
            LOG.info("أمر من غير المالك (%s) في %s — تجاهل التحكم", sender.id, message.chat_id)
            text = text.lstrip("/").strip()
            if not text:
                return
        if not store.is_away():
            return
        # في المجموعات: نرد على كل رسالة (الحد الأدنى ٥ ثواني والسقف ٣٠/ساعة)

    media = {"note": "", "gemini": [], "openrouter": [], "kind": ""}
    if message.sticker or message.photo or message.voice or message.audio \
            or message.video or message.video_note or message.document:
        media = await describe_media(context, message)

    if not text and not media["kind"]:
        return

    age = message_age_seconds(message)
    if not owner and cfg.max_message_age_seconds and age > cfg.max_message_age_seconds:
        LOG.info("تجاهل رسالة قديمة (%ds) من %s", int(age), sender.id)
        return

    if is_group:
        if not store.allow(
            f"group:{message.chat_id}", cfg.group_rate_limit_per_hour, cfg.group_min_seconds
        ):
            LOG.info("حد ردود المجموعة: %s", message.chat_id)
            return
    elif not owner and not store.allow(
        str(sender.id), cfg.rate_limit_per_hour, cfg.min_seconds_between_replies
    ):
        LOG.info("تجاوز حد الردود: %s", sender.id)
        return

    if is_group:
        chat_key = f"group:{message.chat_id}"
    elif connection_id:
        chat_key = f"business:{connection_id}"
    else:
        chat_key = f"private:{sender.id}"
    history = store.history(chat_key, cfg.history_turns)
    sticker_category = "groups" if is_group else "private"

    # ملصق بملصق: نرد بملصق من نفس التصنيف (المفضلة أولًا) بدون كلام
    if (owner or is_group) and message.sticker is not None and sticker_send_allowed(store, message.chat_id):
        row = pick_sticker(store, sticker_category, message.chat_id)
        if row is not None and await send_sticker(context, message, row):
            store.add_history(chat_key, "customer", "[ملصق]")
            store.add_history(chat_key, "me", "[ملصق]")
            LOG.info("ردّينا بملصق على ملصق لـ%s (%s)", sender.id, row[0])
            return

    # طلب بالكلام: «أرسل ملصق» → من تصنيف خاص (أو رد صريح لو ما فيه ملصقات)
    if owner and text and wants_sticker(text) and sticker_send_allowed(store, message.chat_id):
        row = pick_sticker(store, DEFAULT_STICKER_CATEGORY, message.chat_id)
        if row is not None and await send_sticker(context, message, row):
            store.add_history(chat_key, "customer", text)
            store.add_history(chat_key, "me", "[ملصق]")
            LOG.info("أرسلنا ملصقًا بطلب صريح من %s (%s)", sender.id, row[0])
            return
        status = sticker_status_text(store)
        await send_reply(context, message, status)
        store.add_history(chat_key, "customer", text)
        store.add_history(chat_key, "me", status)
        LOG.info("طلب ملصق وما في ملصقات محفوظة (%s)", sender.id)
        return

    # «اكثر» / «زود» / «هات غيرها» → ملصقات إضافية من نفس التصنيف
    if owner and text and wants_more_stickers(text):
        if not sticker_send_allowed(store, message.chat_id):
            LOG.info("حد إرسال الملصقات: تجاهل طلب إضافي في %s", message.chat_id)
            return
        extra = pick_stickers(store, sticker_category, 3, message.chat_id)
        sent_count = 0
        for row in extra:
            if await send_sticker(context, message, row):
                sent_count += 1
        if sent_count:
            store.add_history(chat_key, "customer", text)
            store.add_history(chat_key, "me", f"[{sent_count} ملصقات]")
            LOG.info("أرسلنا %s ملصقات إضافية لـ%s", sent_count, sender.id)
            return
        status = sticker_status_text(store)
        await send_reply(context, message, status)
        store.add_history(chat_key, "customer", text)
        store.add_history(chat_key, "me", status)
        LOG.info("طلب ملصقات إضافية وما في ملصقات (%s)", sender.id)
        return

    # سؤال عن الملصقات → حالة صريحة بدل رد ضعيف من النموذج
    if text and asks_about_stickers(text, store):
        status = sticker_status_text(store)
        await send_reply(context, message, status)
        store.add_history(chat_key, "customer", text)
        store.add_history(chat_key, "me", status)
        LOG.info("سؤال عن الملصقات (%s) → رد حالة صريح", sender.id)
        return

    stickers = (
        store.sticker_sample(sticker_category, PROMPT_STICKER_SAMPLE)
        if store.count_stickers(sticker_category)
        else []
    )

    await show_typing(context, message)
    sender_name = (getattr(sender, "first_name", "") or "").strip()
    used_key = f"used_insults:{chat_key}"
    try:
        used_insults = json.loads(store.get(used_key) or "[]")
    except ValueError:
        used_insults = []
    # الشتيمة مشروطة: بس لو رسالة الطرف الآخر فيها سبة موجّهة
    allow_insults = is_insult_message(text)
    if not allow_insults:
        LOG.info("رسالة عادية (بدون سبة) — الرد ممنوع فيه أي شتيمة: %s", chat_key)
    reply = generate_reply(
        cfg, history, text, media, stickers, sender_name, avoid_insults_text(used_insults),
        allow_insults=allow_insults, owner=owner,
    )
    # حارس: لو الرد فيه سبة والرسالة ما فيها سبة → نعيد التوليد ثم ننظّف
    if reply and not allow_insults:
        bad = insults_used_in(reply) or (
            [w for w in INSULT_DETECT_WORDS if ("يا " + w) in reply or ("يا" + w) in reply]
        )
        if bad:
            LOG.info("رد فيه سبة بدون سبب (%s) — نعيد التوليد", bad[:3])
            retry = generate_reply(
                cfg, history, text, media, stickers, sender_name,
                "الرد السابق فيه سبة وهذا ممنوع تمامًا", allow_insults=False, owner=owner,
            )
            retry_bad = retry and (
                insults_used_in(retry)
                or [w for w in INSULT_DETECT_WORDS if ("يا " + w) in retry or ("يا" + w) in retry]
            )
            if retry and not retry_bad:
                reply = retry
            else:
                cleaned = strip_insults_from_reply(reply)
                LOG.info("نظّفنا السبة من الرد: %r → %r", (reply or "")[:60], cleaned[:60])
                reply = cleaned or "تمام، خلها عليّ"
    if reply:
        fresh = insults_used_in(reply)
        repeated = [word for word in fresh if word in used_insults]
        if repeated:
            LOG.info("شتيمة مكررة (%s) — نعيد التوليد بكلمة غيرها", repeated)
            retry = generate_reply(
                cfg,
                history,
                text,
                media,
                stickers,
                sender_name,
                avoid_insults_text(used_insults) + " — ممنوع نهائيًا",
                owner=owner,
            )
            retry_fresh = insults_used_in(retry or "")
            if retry and not [word for word in retry_fresh if word in used_insults]:
                reply = retry
                fresh = retry_fresh
        if fresh:
            merged = used_insults + [w for w in fresh if w not in used_insults]
            store.set(used_key, json.dumps(merged[-40:], ensure_ascii=False))
    if not reply:
        LOG.error("ما قدرنا نولّد رد للرسالة %s", message.message_id)
        return

    reply_text, sticker_index = split_sticker_marker(reply, len(stickers))

    # ممنوع اختراع أسماء: الاسم الحقيقي فقط (من تيليجرام)، ومرة كل فترة مو كل رد
    if reply_text:
        name_call_allowed = random.random() < 0.30
        cleaned = strip_invented_names(reply_text, sender_name, name_call_allowed)
        if cleaned and cleaned != reply_text:
            LOG.info("شلنا مناداة باسم مو اسمه: %r → %r", reply_text[:60], cleaned[:60])
            reply_text = cleaned

    # ما نختم كل رد بسؤال: لو الرد اللي قبله انتهى بسؤال، نشيل سؤال الختام
    if reply_text and reply_text.rstrip().endswith(("؟", "?")):
        q_key = f"endedq:{chat_key}"
        if store.get(q_key) == "1":
            trimmed = strip_trailing_question(reply_text)
            if trimmed and trimmed != reply_text:
                LOG.info("شلنا سؤال الختام (الرد اللي قبله انتهى بسؤال) في %s", chat_key)
                reply_text = trimmed
        store.set(q_key, "1" if reply_text.rstrip().endswith(("؟", "?")) else "0")
    elif reply_text:
        store.set(f"endedq:{chat_key}", "0")
    reply_mood = classify_mood(reply_text) if reply_text else "neutral"
    business_chat = bool(getattr(message, "business_connection_id", None))
    sticker_allowed = (
        (owner or is_group)
        and not business_chat
        and reply_mood in STICKER_MOODS
        and random.random() < STICKER_AFTER_REPLY_CHANCE
    )
    sent_sticker = False
    if sticker_index and sticker_allowed:
        chosen = stickers[sticker_index - 1]
        recent = set(recent_sticker_ids(store, message.chat_id))
        if str(chosen[0]) in recent:
            category = "groups" if is_group else DEFAULT_STICKER_CATEGORY
            options = [
                row for row in sendable_rows(store.list_stickers(category=category))
                if str(row[0]) not in recent
            ]
            chosen = random.choice(options) if options else None
            LOG.info(
                "ملصق الموديل مكرر في آخر %s — بدّلناه: %s",
                STICKER_RECENT_WINDOW, chosen[0] if chosen else "لا شي",
            )
        if chosen is not None:
            sent_sticker = await send_sticker(context, message, chosen)
            if sent_sticker:
                remember_sticker(store, message.chat_id, chosen[0])
    elif sticker_index:
        LOG.info(
            "تجاهلنا ملصق الرد في %s (نبرة=%s مسموح=%s)", message.chat_id, reply_mood, sticker_allowed
        )

    if reply_text:
        # الصوت: Gemini أولًا وedge-tts احتياطيًا. الافتراضي نص + صوت مع بعض.
        mode = voice_mode(store, cfg)
        chat_voice = bool(owner) and owner_chat_voice_on(store)
        voice_sent = False
        # الصوت في محادثة المالك فقط. أي رد لشخص ثاني (غياب/Business/مجموعة) = نص،
        # وبدون أي استدعاء TTS أصلًا عشان ما ناكل من الحصة على الفاضي.
        if owner and not is_group and (mode != "off" or chat_voice) and len(reply_text) <= cfg.tts_max_chars:
            voice_sent = await send_voice_reply(context, message, reply_text, cfg)
        if not voice_sent or mode == "text_voice":
            # إيموجي بريميوم من الحزمة داخل نص الرد (خاص ومجموعات، بدون Business)
            custom_emoji = None
            if (owner or is_group) and not getattr(message, "business_connection_id", None):
                custom_emoji = pick_custom_emoji(store, message.chat_id, classify_mood(reply_text))
            try:
                await send_reply(context, message, reply_text, custom_emoji=custom_emoji)
            except Exception as exc:  # noqa: BLE001
                LOG.error("فشل إرسال الرد (%s): %s", message.message_id, exc)
                return
            if custom_emoji:
                LOG.info(
                    "إيموجي بريميوم في الرد: chat=%s id=%s نبرة=%s",
                    message.chat_id, custom_emoji[0], classify_mood(reply_text),
                )
    elif not sent_sticker:
        LOG.warning("رد فاضي بعد التنظيف للرسالة %s", message.message_id)
        return

    store.add_history(chat_key, "customer", text or media["note"])
    store.add_history(chat_key, "me", reply_text or "[ملصق]")
    LOG.info("ردّينا على %s في %s", sender.id, chat_key)

    if reply_text and sticker_allowed and not sent_sticker:
        enabled = STICKER_AFTER_REPLY_PRIVATE if (owner and not is_group) else STICKER_AFTER_REPLY_GROUPS
        category = "groups" if is_group else DEFAULT_STICKER_CATEGORY
        await send_favorite_sticker_after_reply(
            context, message, store, enabled, reply_text, category
        )
    elif reply_text:
        LOG.info(
            "بدون ملصق بعد الرد في %s (نبرة=%s مسموح=%s)", message.chat_id, reply_mood, sticker_allowed
        )


class StateSync:
    """يحفظ حالة البوت في ملف داخل ريبو GitHub ويقرأها عند الإقلاع."""

    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store
        self._sha: Optional[str] = None
        self._dirty = threading.Event()
        self._lock = threading.Lock()
        self._stop = False
        self._thread: Optional[threading.Thread] = None

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.github_token and self.cfg.github_repo)

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.cfg.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _url(self) -> str:
        return (
            f"https://api.github.com/repos/{self.cfg.github_repo}"
            f"/contents/{self.cfg.github_state_path}"
        )

    def load(self) -> bool:
        if not self.enabled:
            LOG.warning(
                "الحفظ الدائم معطّل: GITHUB_TOKEN أو GITHUB_REPO غير مضبوط "
                "(الملصقات بتنمسح مع كل نشر)"
            )
            return False
        try:
            resp = requests.get(
                self._url(),
                headers=self._headers(),
                params={"ref": self.cfg.github_branch},
                timeout=self.cfg.http_timeout,
            )
            if resp.status_code == 404:
                LOG.info("ما فيه ملف حالة في الريبو بعد (%s)", self.cfg.github_state_path)
                return False
            resp.raise_for_status()
            payload = resp.json()
            self._sha = payload.get("sha")
            raw = base64.b64decode(payload.get("content") or "").decode("utf-8")
            state = json.loads(raw)
            added = self.store.import_state(state)
            LOG.info(
                "استعدنا الحالة من GitHub: انضاف %s ملصق (المجموع %s) | إيموجي بريميوم: %s | وضع الغياب: %s",
                added,
                self.store.count_stickers(),
                self.store.count_custom_emojis(),
                "مفعّل" if self.store.is_away() else "موقوف",
            )
            return True
        except Exception as exc:  # noqa: BLE001
            LOG.error("تعذر قراءة الحالة من GitHub: %s", exc)
            return False

    def mark_dirty(self) -> None:
        if self.enabled:
            self._dirty.set()

    def start(self) -> None:
        if not self.enabled:
            return
        self.store.on_change = self.mark_dirty
        self._thread = threading.Thread(target=self._loop, name="state-sync", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop:
            if not self._dirty.wait(timeout=30):
                continue
            time.sleep(1.5)  # نجمع أكثر من تغيير في حفظ واحد
            self._dirty.clear()
            self.save()

    def save(self) -> bool:
        if not self.enabled:
            return False
        with self._lock:
            try:
                state = self.store.export_state()
                body = {
                    "message": f"state: {len(state['stickers'])} ملصق",
                    "content": base64.b64encode(
                        json.dumps(state, ensure_ascii=False).encode("utf-8")
                    ).decode("ascii"),
                    "branch": self.cfg.github_branch,
                }
                if self._sha:
                    body["sha"] = self._sha
                resp = requests.put(
                    self._url(), headers=self._headers(), json=body, timeout=self.cfg.http_timeout
                )
                if resp.status_code in (409, 422):
                    self._refresh_sha()
                    if self._sha:
                        body["sha"] = self._sha
                    resp = requests.put(
                        self._url(),
                        headers=self._headers(),
                        json=body,
                        timeout=self.cfg.http_timeout,
                    )
                resp.raise_for_status()
                self._sha = (resp.json().get("content") or {}).get("sha") or self._sha
                LOG.info(
                    "حفظنا الحالة في GitHub: %s ملصق (خاص %s · مجموعات %s · مميزة %s)",
                    len(state["stickers"]),
                    self.store.count_stickers("private"),
                    self.store.count_stickers("groups"),
                    self.store.count_favorites(),
                )
                return True
            except Exception as exc:  # noqa: BLE001
                LOG.error("فشل حفظ الحالة في GitHub: %s", exc)
                return False

    def _refresh_sha(self) -> None:
        try:
            resp = requests.get(
                self._url(),
                headers=self._headers(),
                params={"ref": self.cfg.github_branch},
                timeout=self.cfg.http_timeout,
            )
            if resp.status_code == 200:
                self._sha = resp.json().get("sha")
            else:
                self._sha = None
        except Exception as exc:  # noqa: BLE001
            LOG.warning("تعذر تحديث sha ملف الحالة: %s", exc)
            self._sha = None


# ---------------------------------------------------------------------------
# المعالجات
# ---------------------------------------------------------------------------


async def on_business_connection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = context.application.bot_data["cfg"]
    store: Store = context.application.bot_data["store"]
    connection = update.business_connection
    if connection is None:
        return
    owner = connection.user
    can_reply = bool(getattr(connection, "can_reply", False))
    store.save_connection(connection.id, str(owner.id) if owner else None, can_reply)
    LOG.info(
        "اتصال Business: %s | صاحب الحساب: %s | can_reply=%s | مفعّل=%s",
        connection.id,
        owner.id if owner else "?",
        can_reply,
        store.is_away(),
    )
    if owner and cfg.owner_ids and owner.id not in cfg.owner_ids:
        LOG.warning(
            "اتصال Business من صاحب حساب غير موجود في OWNER_USER_IDS: %s", owner.id
        )


async def on_business_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.business_message
    if message is None:
        return
    await maybe_reply(update, context, message)


async def on_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    await maybe_reply(update, context, message)


async def on_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    await maybe_reply(update, context, message)


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """نسجّل أي تغيير في عضوية البوت، ونعرّف بنفسنا أول ما ينضاف لمجموعة."""
    mcm = update.my_chat_member
    if mcm is None:
        return
    chat = mcm.chat
    status = getattr(mcm.new_chat_member, "status", "")
    LOG.info(
        "عضوية البوت تغيّرت: chat=%s type=%s title=%r الحالة=%s بواسطة=%s",
        chat.id,
        chat.type,
        getattr(chat, "title", None),
        status,
        getattr(mcm.from_user, "id", None),
    )
    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) and status in (
        ChatMember.MEMBER,
        ChatMember.ADMINISTRATOR,
    ):
        try:
            await context.bot.send_message(
                chat_id=chat.id,
                text=(
                    "أنا مساعد 👋\n"
                    "ردّ على هذي الرسالة أو اكتب @ATRRTABOT أو «فوفو» وأرد عليك."
                ),
            )
            LOG.info("أرسلنا رسالة تعريف في المجموعة %s", chat.id)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("تعذر إرسال رسالة التعريف في %s: %s", chat.id, exc)


async def on_owner_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = context.application.bot_data["cfg"]
    store: Store = context.application.bot_data["store"]
    message = update.effective_message
    if message is None or message.from_user is None:
        return
    if not is_owner(cfg, store, message.from_user.id):
        # التحكم للمالك فقط: أمر أي شخص ثاني ينعامل ككلام عادي، وما يغيّر شي
        LOG.info("أمر تحكم من غير المالك (%s) — نعامله ككلام عادي", message.from_user.id)
        await maybe_reply(update, context, message)
        return
    await handle_owner_commands(context, message, message_text(message), cfg, store)


ADD_PACK_HINT = (
    "➕ إضافة حزمة ملصقات\n\n"
    "أرسل رابط الحزمة أو اسمها الحين (خلال ٥ دقايق) وأنا أستوردها كلها:\n"
    "https://t.me/addstickers/NAME\n\n"
    "الافتراضي إنها تنضاف لتصنيف «خاص».\n"
    "لتصنيف «مجموعات» اكتب: مجموعات https://t.me/addstickers/NAME\n\n"
    "بلا حد أقصى للملصقات، والمكرر ما ينحسب."
)


async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """لوحة التحكم — لصاحب الحساب فقط."""
    cfg: Config = context.application.bot_data["cfg"]
    store: Store = context.application.bot_data["store"]
    message = update.effective_message
    if message is None or message.from_user is None:
        return
    connection_id = getattr(message, "business_connection_id", None)
    LOG.info(
        "أمر /start: user=%s chat=%s type=%s conn=%s owner_ids=%s",
        message.from_user.id,
        message.chat_id,
        getattr(message.chat, "type", "?"),
        connection_id,
        sorted(cfg.owner_ids),
    )
    if not is_owner(cfg, store, message.from_user.id, connection_id):
        LOG.info("أمر /start من غير صاحب الحساب: %s", message.from_user.id)
        await send_reply(context, message, "هذا حساب فيه بوت ردود تلقائية. أرسل رسالتك عادي.")
        return
    await send_panel(context, message, store)


async def on_panel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """أزرار لوحة التحكم."""
    cfg: Config = context.application.bot_data["cfg"]
    store: Store = context.application.bot_data["store"]
    query = update.callback_query
    if query is None or query.message is None:
        return
    connection_id = getattr(query.message, "business_connection_id", None)
    if query.from_user is None or not is_owner(cfg, store, query.from_user.id, connection_id):
        await query.answer("اللوحة لصاحب الحساب بس.")
        return

    data = query.data or ""

    if data == "panel:away":
        store.set_away(True)
        LOG.info("وضع الغياب: مفعّل (من اللوحة)")
        await query.answer("شغّلت الردود ✅")
        await edit_panel(query, store)
        return

    if data == "panel:back":
        store.set_away(False)
        LOG.info("وضع الغياب: موقوف (من اللوحة)")
        await query.answer("وقفت الردود ⏸")
        await edit_panel(query, store)
        return

    if data in ("panel:status", "panel:home"):
        await query.answer()
        await edit_panel(query, store)
        return

    if data == "panel:voice":
        await query.answer()
        await edit_panel(query, store, view="voice", cfg=cfg)
        return

    if data.startswith("vm:"):
        action = data.split(":", 1)[1]
        if action == "chatvoice":
            new_state = "0" if owner_chat_voice_on(store) else "1"
            store.set(OWNER_CHAT_VOICE_KEY, new_state)
            LOG.info("وضع المحادثة الصوتية: %s", "شغّال" if new_state == "1" else "مطفي")
            await query.answer("تم ✅")
            await edit_panel(query, store, view="voice", cfg=cfg)
            return
        current = voice_mode(store, cfg)
        if action == "toggle":
            if current == "off":
                store.set(VOICE_MODE_KEY, store.get("voice_mode_last") or "text_voice")
            else:
                store.set("voice_mode_last", current)
                store.set(VOICE_MODE_KEY, "off")
        elif action in VOICE_MODES:
            if action != "off":
                store.set("voice_mode_last", action)
            store.set(VOICE_MODE_KEY, action)
        else:
            await query.answer()
            return
        LOG.info("وضع الصوت صار %s (من الأزرار)", voice_mode(store, cfg))
        await query.answer("تم ✅")
        await edit_panel(query, store, view="voice", cfg=cfg)
        return

    if data.startswith("panel:favs"):
        page = 0
        parts = data.split(":")
        if len(parts) > 2 and parts[2].isdigit():
            page = int(parts[2])
        await query.answer()
        await edit_panel(query, store, page=page, view="favs")
        return

    if data.startswith("favs:"):
        parts = data.split(":")
        if len(parts) > 1 and parts[1] == "noop":
            await query.answer()
            return
        try:
            sticker_id = int(parts[1])
        except (IndexError, ValueError):
            await query.answer()
            return
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        marked = store.toggle_favorite(sticker_id)
        LOG.info("المفضلة: ملصق %s → %s", sticker_id, "مميز" if marked else "عادي")
        await query.answer("⭐ صار مميز" if marked else "شلنا التمييز")
        await edit_panel(query, store, page=page, view="favs")
        return

    if data.startswith("panel:stickers"):
        page = 0
        category = None
        parts = data.split(":")
        if len(parts) > 2 and parts[2].isdigit():
            page = int(parts[2])
        if len(parts) > 3 and parts[3] in STICKER_CATEGORIES:
            category = parts[3]
        await query.answer()
        await edit_panel(query, store, page=page, view="stickers", category=category)
        await send_sticker_page(context, query.message, store, page, category)
        return

    if data == "panel:addpack":
        await query.answer()
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("خاص 👤", callback_data="packcat:private"),
                InlineKeyboardButton("مجموعات 👥", callback_data="packcat:groups"),
            ],
            [InlineKeyboardButton("🏠 رجوع", callback_data="panel:home")],
        ])
        try:
            await query.edit_message_text(
                "➕ إضافة حزمة ملصقات\n\nوين تنضاف الحزمة؟\n"
                "خاص 👤 = محادثاتك الخاصة · مجموعات 👥 = ردود المجموعات",
                reply_markup=markup,
            )
        except Exception:  # noqa: BLE001
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text="➕ وين تنضاف الحزمة؟ خاص 👤 أو مجموعات 👥",
                reply_markup=markup,
            )
        return

    if data == "panel:addpackfav":
        await query.answer()
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("خاص 👤", callback_data="packcatfav:private"),
                InlineKeyboardButton("مجموعات 👥", callback_data="packcatfav:groups"),
            ],
            [InlineKeyboardButton("🏠 رجوع", callback_data="panel:home")],
        ])
        text = (
            "⭐ إضافة حزمة مميزة\n\nوين تنضاف الحزمة؟\n"
            "خاص 👤 = محادثاتك الخاصة · مجموعات 👥 = ردود المجموعات\n"
            "(كل ملصقات الحزمة تنعلّم مميزة)"
        )
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except Exception:  # noqa: BLE001
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text="⭐ وين تنضاف الحزمة المميزة؟ خاص 👤 أو مجموعات 👥",
                reply_markup=markup,
            )
        return

    if data.startswith("packcatfav:"):
        category = data.split(":", 1)[1]
        if category not in STICKER_CATEGORIES:
            category = DEFAULT_STICKER_CATEGORY
        set_pack_wait(store, query.from_user.id, True, category)
        set_pack_wait_favorite(store, query.from_user.id, True)
        await query.answer(f"مميزة · {category_label(category)}")
        kwargs = {
            "chat_id": query.message.chat_id,
            "text": (
                f"⭐ حزمة مميزة — تصنيف {category_label(category)}\n\n"
                "أرسل رابط الحزمة أو اسمها الحين (خلال ٥ دقايق):\n"
                "https://t.me/addstickers/NAME\n\n"
                "أضيفها كلها وأعلّم كل ملصقاتها مميزة."
            ),
        }
        if connection_id:
            kwargs["business_connection_id"] = connection_id
        await context.bot.send_message(**kwargs)
        return

    if data.startswith("packcat:"):
        category = data.split(":", 1)[1]
        if category not in STICKER_CATEGORIES:
            category = DEFAULT_STICKER_CATEGORY
        set_pack_wait(store, query.from_user.id, True, category)
        set_pack_wait_favorite(store, query.from_user.id, False)
        await query.answer(f"تصنيف {category_label(category)}")
        kwargs = {
            "chat_id": query.message.chat_id,
            "text": (
                f"➕ حزمة جديدة — تصنيف {category_label(category)}\n\n"
                "أرسل رابط الحزمة أو اسمها الحين (خلال ٥ دقايق):\n"
                "https://t.me/addstickers/NAME\n\n"
                "بلا حد أقصى للملصقات."
            ),
        }
        if connection_id:
            kwargs["business_connection_id"] = connection_id
        await context.bot.send_message(**kwargs)
        return

    if data.startswith("fav:"):
        parts = data.split(":")
        try:
            sticker_id = int(parts[1])
        except (IndexError, ValueError):
            await query.answer("زر غير معروف.")
            return
        category = parts[2] if len(parts) > 2 and parts[2] in STICKER_CATEGORIES else None
        state = store.toggle_favorite(sticker_id)
        if state is None:
            await query.answer("هذا الملصق انحذف.")
        else:
            await query.answer("⭐ صار مميز" if state else "شلنا العلامة")
        await edit_panel(query, store, view="stickers", category=category)
        return

    if data.startswith("stk:"):
        try:
            sticker_id = int(data.split(":", 1)[1])
        except (IndexError, ValueError):
            await query.answer("زر غير معروف.")
            return
        row = store.sticker_by_id(sticker_id)
        if row is None:
            await query.answer("هذا الملصق انحذف.")
            await edit_panel(query, store, view="stickers")
            return
        await query.answer("هذا الملصق 👇")
        await send_sticker(context, query.message, row)
        return

    if data.startswith("del:"):
        parts = data.split(":")
        try:
            sticker_id = int(parts[1])
        except (IndexError, ValueError):
            await query.answer("زر غير معروف.")
            return
        category = parts[2] if len(parts) > 2 and parts[2] in STICKER_CATEGORIES else None
        removed = store.delete_sticker_by_id(sticker_id)
        await query.answer("حذفته 🗑" if removed else "ما لقيته.")
        await edit_panel(query, store, view="stickers", category=category)
        return

    await query.answer()


async def on_id_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """يرد بآيدي المرسل — يساعد في تجهيز OWNER_USER_IDS."""
    message = update.effective_message
    if message is None or message.from_user is None:
        return
    await send_reply(context, message, f"آيديك في تيليجرام: {message.from_user.id}")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    LOG.error("خطأ أثناء المعالجة: %s", context.error, exc_info=context.error)


async def post_init(application: Application) -> None:
    """يتأكد من هوية البوت ومن إن وضع Business مفتوح له."""
    try:
        me = await application.bot.get_me()
        can_business = getattr(me, "can_connect_to_business", None)
        LOG.info(
            "البوت: %s (@%s) | can_connect_to_business=%s",
            me.first_name,
            me.username,
            can_business,
        )
        if not can_business:
            LOG.warning(
                "وضع Business مقفول لهذا البوت. لازم يفتحه صاحب الحساب من BotFather: "
                "/mybots → البوت → Bot Settings → Business Mode → Turn on. "
                "بدون كذا البوت يشتغل للرسائل الخاصة بس."
            )
    except Exception as exc:  # noqa: BLE001
        LOG.warning("تعذر قراءة بيانات البوت: %s", exc)


# ---------------------------------------------------------------------------
# سيرفر صحة صغير (لمنصات الاستضافة اللي تحتاج منفذ مفتوح)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# مسار TTS بسيط: تطبيق أندرويد يجيب صوت عربي mp3 من نفس سيرفر الصحة
# ---------------------------------------------------------------------------

TTS_ALLOWED_VOICES = ("ar-YE-SalehNeural", "ar-YE-MaryamNeural")
TTS_GEMINI_VOICES = ("Sulafat", "Aoede", "Leda", "Kore", "Achernar", "Vindemiatrix", "Callirrhoe")
TTS_MAX_CHARS = 300
TTS_KEY = os.environ.get("AGHANI_KEY") or "aghani-fsEYtmklX7FGrQgBjs4f9JI6"


def _tts_mp3(text: str, voice: str) -> bytes:
    """يولّد mp3 عبر edge-tts. يتنادى داخل ثريد السيرفر فـ asyncio.run آمن."""
    import edge_tts

    async def _collect() -> bytes:
        buf = bytearray()
        communicate = edge_tts.Communicate(text, voice)
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                buf.extend(chunk["data"])
        return bytes(buf)

    return asyncio.run(_collect())


# ---------------------------------------------------------------------------
# الرد الصوتي: Gemini TTS (صوت بشري) مع edge-tts كخطة احتياطية → ogg/opus
# ---------------------------------------------------------------------------

_TTS_URL_RE = re.compile(r"https?://\S+")
VOICE_MODE_KEY = "voice_mode"
VOICE_MODES = ("off", "voice", "text_voice")
_TTS_COOLDOWN_UNTIL = 0.0        # حد المعدل بالدقيقة: نروح edge-tts مؤقتًا
_TTS_COOLDOWN_SECONDS = 90.0
_MODEL_COOLDOWN: dict = {}       # موديل → وقت نهاية الإيقاف (الحصة اليومية)
_MODEL_DAILY_COOLDOWN = 6 * 3600  # لو الحصة اليومية خلصت، نجرّبه بعد ٦ ساعات


OWNER_CHAT_VOICE_KEY = "owner_chat_voice"


def owner_chat_voice_on(store: "Store") -> bool:
    """«وضع المحادثة الصوتية» — ردود البوت على المالك توصل صوت."""
    return store.get(OWNER_CHAT_VOICE_KEY) == "1"


def _model_ready(model: str) -> bool:
    return time.time() >= _MODEL_COOLDOWN.get(model, 0.0)


def _cool_model(model: str) -> None:
    _MODEL_COOLDOWN[model] = time.time() + _MODEL_DAILY_COOLDOWN


def voice_mode(store: "Store", cfg: "Config") -> str:
    """وضع الصوت الفعلي: من /voice لو غيّره صاحب الحساب، وإلا من البيئة."""
    mode = (store.get(VOICE_MODE_KEY) or cfg.voice_mode or "text_voice").strip().lower()
    return mode if mode in VOICE_MODES else "text_voice"


def _voice_text(text: str) -> str:
    """ينظّف نص الرد قبل النطق: بلا روابط ولا نجوم ولا مسافات زايدة."""
    clean = _TTS_URL_RE.sub(" ", text or "")
    clean = re.sub(r"[*_`#>]+|\[|\]", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


MOOD_STYLE_HINTS = {
    "laugh": "playful and laughing, a real smile in the voice, light and teasing",
    "cheer": "happy and upbeat, smiling while talking, warm enthusiasm but natural",
    "love": "affectionate and tender, soft warm tone, gentle smile",
    "sad": "gentle and comforting, soft low tone, sincere sympathy, slower pace",
    "angry": "firm and serious but still warm, controlled, slightly tense",
}
QUESTION_STYLE_HINT = "friendly curious tone, like a friend asking a real question"
JOY_WORDS = ("مبروك", "الف مبروك", "ألف مبروك", "فرحت", "فرحان", "بشرى", "تستاهل", "عقبال", "يا سلام")
CONDOLENCE_WORDS = ("الله يرحم", "عظم الله أجرك", "البقاء لله", "انا لله", "إنا لله", "تعازي", "عزائي")


def tts_style_for(text: str, base_style: str) -> str:
    """يبني وصف الأسلوب من مزاج الرد: فرح، تعزية، سؤال... عشان الصوت يطلع فيه إحساس."""
    hints = []
    lowered = (text or "")
    if any(word in lowered for word in CONDOLENCE_WORDS):
        hints.append(MOOD_STYLE_HINTS["sad"])
    elif any(word in lowered for word in JOY_WORDS):
        hints.append(MOOD_STYLE_HINTS["cheer"])
    else:
        mood = classify_mood(lowered)
        hint = MOOD_STYLE_HINTS.get(mood)
        if hint:
            hints.append(hint)
    if (text or "").strip().endswith(("؟", "?")):
        hints.append(QUESTION_STYLE_HINT)
    hints.append("expressive and alive, natural human emotion, never flat or robotic")
    return base_style.rstrip(" ,.") + ", " + ", ".join(hints)


def _gemini_tts_styled(text: str, voice: str, model: str, api_key: str, style: str,
                       timeout: int = 45) -> bytes:
    """Gemini TTS عبر Interactions API مع وصف أسلوب الكلام (speech_metadata)."""
    payload = {
        "model": model,
        "input": [{
            "type": "user_input",
            "content": [{
                "type": "text",
                "text": text,
                "annotations": [{"type": "speech_metadata", "style": style}],
            }],
        }],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }
    resp = requests.post(
        "https://generativelanguage.googleapis.com/v1beta/interactions",
        json=payload,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"gemini interactions http {resp.status_code}: {resp.text[:160]}")
    for step in resp.json().get("steps") or []:
        for item in step.get("content") or []:
            data = item.get("data")
            if data:
                return base64.b64decode(data)
    raise RuntimeError("gemini interactions: no audio in response")


def _gemini_tts_plain(text: str, voice: str, model: str, api_key: str, timeout: int = 45) -> bytes:
    """بديل: generateContent بلا وصف أسلوب — لو Interactions API ما اشتغل."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        },
    }
    resp = requests.post(
        url,
        json=payload,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"gemini tts http {resp.status_code}: {resp.text[:160]}")
    part = resp.json()["candidates"][0]["content"]["parts"][0]
    inline = part.get("inlineData") or part.get("inline_data") or {}
    data = inline.get("data")
    if not data:
        raise RuntimeError("gemini tts: no audio in response")
    return base64.b64decode(data)


def _pcm_to_wav(pcm: bytes, rate: int = 24000, channels: int = 1, sampwidth: int = 2) -> bytes:
    """يلفّ PCM الخام داخل WAV — بعض موديلات Gemini ترجّع audio/l16 بدون هيدر."""
    import struct

    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, channels, rate,
                          rate * channels * sampwidth, channels * sampwidth, sampwidth * 8)
    header += b"data" + struct.pack("<I", len(pcm))
    return header + pcm


def _gemini_tts_plain_model(text: str, voice: str, model: str, api_key: str, timeout: int = 45) -> bytes:
    """موديلات TTS القديمة: generateContent، وبعضها يرجّع PCM خام."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        },
    }
    resp = requests.post(url, json=payload,
                         headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                         timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError(f"gemini {model} http {resp.status_code}: {resp.text[:160]}")
    part = resp.json()["candidates"][0]["content"]["parts"][0]
    inline = part.get("inlineData") or part.get("inline_data") or {}
    data = inline.get("data")
    if not data:
        raise RuntimeError(f"gemini {model}: no audio")
    audio = base64.b64decode(data)
    mime = (inline.get("mimeType") or inline.get("mime_type") or "").lower()
    if "l16" in mime or "pcm" in mime:
        audio = _pcm_to_wav(audio)
    return audio


def _gemini_tts(text: str, cfg: "Config", style: str) -> bytes:
    """Gemini TTS مع الأسلوب، ولو فشل نجرّب الصيغة البسيطة."""
    try:
        return _gemini_tts_styled(
            text, cfg.gemini_tts_voice, cfg.gemini_tts_model, cfg.gemini_api_key, style
        )
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        if "429" in message or "RESOURCE_EXHAUSTED" in message:
            raise
        LOG.warning("Interactions API ما اشتغل (%s) — نجرّب generateContent", message[:160])
        return _gemini_tts_plain(text, cfg.gemini_tts_voice, cfg.gemini_tts_model, cfg.gemini_api_key)


def _audio_to_ogg_opus(audio: bytes, timeout: int = 25) -> bytes:
    """يحوّل wav/mp3 إلى ogg/opus عبر ffmpeg — صيغة voice note في تيليجرام."""
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0",
            "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1",
            "-f", "ogg", "pipe:1",
        ],
        input=audio,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError((proc.stderr or b"").decode("utf-8", "ignore")[:200])
    return proc.stdout


async def _build_voice_ogg(cfg: "Config", text: str) -> tuple:
    """يرجع (ogg_bytes, provider).

    الترتيب: موديلات Gemini اللي فيها حصة باقية، ثم edge-tts.
    كل موديل له حصة يومية مستقلة، فلو واحد خلص نروح للثاني.
    """
    global _TTS_COOLDOWN_UNTIL
    last_exc: Optional[Exception] = None
    style = tts_style_for(text, cfg.gemini_tts_style)
    models = list(cfg.gemini_tts_models) or [(cfg.gemini_tts_model, "styled")]
    if cfg.gemini_api_key and cfg.tts_provider != "edge":
        for model, kind in models:
            if not _model_ready(model):
                LOG.info("نتخطى %s — حصته اليومية خلصت", model)
                continue
            try:
                if kind == "plain":
                    wav = await asyncio.to_thread(_gemini_tts_plain_model, text, cfg.gemini_tts_voice,
                                                  model, cfg.gemini_api_key)
                else:
                    wav = await asyncio.to_thread(_gemini_tts_styled, text, cfg.gemini_tts_voice, model,
                                                  cfg.gemini_api_key, style)
                return await asyncio.to_thread(_audio_to_ogg_opus, wav), f"gemini:{model}"
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                message = str(exc)
                if "429" in message or "RESOURCE_EXHAUSTED" in message or "exceeded your current quota" in message:
                    _cool_model(model)
                    LOG.warning("حصة %s خلصت — ننتقل للموديل اللي بعده", model)
                else:
                    LOG.warning("تعذر الصوت عبر %s: %s", model, message[:200])
    try:
        mp3 = await asyncio.to_thread(_tts_mp3, text, cfg.tts_voice)
        if not mp3:
            raise RuntimeError("edge tts empty")
        return await asyncio.to_thread(_audio_to_ogg_opus, mp3), "edge"
    except Exception as exc:  # noqa: BLE001
        last_exc = exc
        LOG.warning("تعذر الصوت عبر edge-tts: %s", str(exc)[:200])
    raise RuntimeError(f"كل مزوّدي الصوت فشلوا: {last_exc}")


async def send_voice_reply(
    context: ContextTypes.DEFAULT_TYPE, message, text: str, cfg: "Config", literal: bool = False
) -> bool:
    """يرسل الرد voice note. يرجع False لو فشل — والمتصل يقرر النص.

    literal=True: ينطق النص حرفيًا بلا أي فلترة (زر «حوّل كلامي صوت»).
    """
    spoken = re.sub(r"\s+", " ", text or "").strip() if literal else _voice_text(text)
    if not spoken:
        return False
    try:
        audio, provider = await asyncio.wait_for(_build_voice_ogg(cfg, spoken), timeout=60)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("تعذر توليد الصوت: %s", exc)
        return False
    kwargs = {
        "chat_id": message.chat_id,
        "voice": InputFile(io.BytesIO(audio), filename="reply.ogg"),
    }
    connection_id = getattr(message, "business_connection_id", None)
    if connection_id:
        kwargs["business_connection_id"] = connection_id
    chat_type = getattr(getattr(message, "chat", None), "type", None)
    if chat_type in (ChatType.GROUP, ChatType.SUPERGROUP) and getattr(message, "message_id", None):
        kwargs["reply_to_message_id"] = message.message_id
        kwargs["allow_sending_without_reply"] = True
    try:
        await context.bot.send_voice(**kwargs)
        LOG.info("أرسلنا الصوت (%s) في %s", provider, message.chat_id)
        return True
    except TypeError:
        kwargs.pop("business_connection_id", None)
        try:
            await context.bot.send_voice(**kwargs)
            LOG.info("أرسلنا الصوت (%s) في %s بدون business_connection_id", provider, message.chat_id)
            return True
        except Exception as exc:  # noqa: BLE001
            LOG.warning("فشل إرسال الصوت: %s", exc)
            return False
    except Exception as exc:  # noqa: BLE001
        LOG.warning("فشل إرسال الصوت: %s", exc)
        return False


def start_health_server(port: int) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] != "/tts":
                self._send_json(404, {"error": "not found"})
                return
            if self.headers.get("X-Aghani-Key") != TTS_KEY:
                self._send_json(403, {"error": "forbidden"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                payload = json.loads(raw or b"{}")
            except Exception:  # noqa: BLE001
                self._send_json(400, {"error": "bad request"})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"error": "bad request"})
                return
            text = payload.get("text")
            voice = payload.get("voice")
            if not isinstance(text, str) or not text.strip():
                self._send_json(400, {"error": "text required"})
                return
            provider = payload.get("provider") or "edge"
            if provider == "gemini":
                if not isinstance(voice, str) or voice not in TTS_GEMINI_VOICES:
                    self._send_json(400, {"error": "voice not allowed"})
                    return
            elif not isinstance(voice, str) or voice not in TTS_ALLOWED_VOICES:
                self._send_json(400, {"error": "voice not allowed"})
                return
            if len(text) > TTS_MAX_CHARS:
                self._send_json(400, {"error": "text too long"})
                return
            try:
                if provider == "gemini":
                    # تشخيص عن بعد: هل مفتاح Gemini في هذي الخدمة يقدر يولّد صوت؟
                    gemini_key = os.environ.get("GEMINI_API_KEY", "")
                    if not gemini_key:
                        self._send_json(503, {"error": "no gemini key"})
                        return
                    model = os.environ.get("GEMINI_TTS_MODEL", "gemini-3.8-flash-tts")
                    style = os.environ.get("GEMINI_TTS_STYLE", "")
                    try:
                        wav = _gemini_tts_styled(text, voice, model, gemini_key, style) if style else None
                    except Exception:  # noqa: BLE001
                        wav = None
                    if not wav:
                        wav = _gemini_tts_plain(text, voice, model, gemini_key)
                    audio = _audio_to_ogg_opus(wav)
                    content_type = "audio/ogg"
                else:
                    audio = _tts_mp3(text, voice)
                    content_type = "audio/mpeg"
            except Exception as exc:  # noqa: BLE001
                LOG.warning("تعذر توليد الصوت: %s", exc)
                self._send_json(502, {"error": "tts failed"})
                return
            if not audio:
                self._send_json(502, {"error": "tts empty"})
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(audio)))
            self.end_headers()
            self.wfile.write(audio)

        def log_message(self, fmt: str, *args) -> None:  # noqa: A003
            LOG.debug("health: " + fmt, *args)

    def serve() -> None:
        try:
            server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            LOG.info("سيرفر الصحة يشتغل على المنفذ %s", port)
            server.serve_forever()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("ما قدرنا نشغّل سيرفر الصحة: %s", exc)

    threading.Thread(target=serve, name="health", daemon=True).start()


# ---------------------------------------------------------------------------
# التشغيل
# ---------------------------------------------------------------------------


def build_application(cfg: Config, store: Store, sync: "StateSync") -> Application:
    """يبني التطبيق بكل معالجاته — نستدعيها من جديد لو توقف polling."""
    application: Application = (
        Application.builder().token(cfg.token).post_init(post_init).build()
    )
    application.bot_data["cfg"] = cfg
    application.bot_data["store"] = store
    application.bot_data["sync"] = sync

    application.add_handler(BusinessConnectionHandler(on_business_connection))
    # رسائل Telegram Business توصل كتحديث business_message
    application.add_handler(
        MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, on_business_message)
    )
    application.add_handler(
        CommandHandler(
            [
                "away", "back", "status", "addsticker", "addpack", "addemoji",
                "stickers", "delsticker", "fav", "favs", "cancel",
            ],
            on_owner_command,
            filters=filters.ChatType.PRIVATE,
        )
    )
    application.add_handler(
        CommandHandler("id", on_id_command, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(
        CommandHandler("start", on_start, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(CallbackQueryHandler(on_panel_callback))
    application.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, on_private_message)
    )
    # المجموعات: أول ما ينضاف البوت نعرف بعضوية + نعرّف بنفسنا
    application.add_handler(
        ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER)
    )
    # رسائل المجموعات (كانت ما تنوصل لأي معالج قبل هذا)
    application.add_handler(
        MessageHandler(
            (filters.ChatType.GROUP | filters.ChatType.SUPERGROUP)
            & ~filters.UpdateType.BUSINESS_MESSAGE,
            on_group_message,
        )
    )
    application.add_error_handler(on_error)
    LOG.info("المعالجات: خاص ✓ · مجموعات ✓ · business ✓ · عضوية المجموعات ✓")
    return application


def run_polling_forever(
    cfg: Config, store: Store, sync: "StateSync", application: Application
) -> None:
    """polling مع إعادة تشغيل تلقائي.

    - إذا وقف بعد ما اشتغل أكثر من دقيقة: هذا إيقاف نشر (SIGTERM) → ننتهي بهدوء.
    - إذا وقف بسرعة (تعارض getUpdates وقت النشر، أو خطأ شبكة): نعيد التشغيل
      بـ event loop جديد، وبعد ٣ محاولات ننهي العملية عشان Render يعيد تشغيل الخدمة
      بدل ما يبقى البوت ميت والخدمة شغالة.
    """
    failures = 0
    while True:
        started = time.time()
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            application.run_polling(
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
                close_loop=False,
            )
            LOG.warning("توقف polling")
        except Conflict:
            LOG.warning("تعارض getUpdates (نسخة ثانية من البوت تشتغل)")
        except Exception as exc:  # noqa: BLE001
            LOG.error("توقف polling: %s", exc)

        lived = time.time() - started
        if lived > 60:
            LOG.info("اشتغل البوت %.0f ثانية قبل التوقف — هذا إيقاف نشر، ننتهي", lived)
            os._exit(0)

        failures += 1
        if failures >= 3:
            LOG.error(
                "فشل تشغيل polling %s مرات — ننهي العملية عشان Render يعيد التشغيل",
                failures,
            )
            os._exit(1)
        time.sleep(5 if failures == 1 else 10)
        try:
            application = build_application(cfg, store, sync)
        except Exception as exc:  # noqa: BLE001
            LOG.error("تعذر بناء التطبيق من جديد: %s", exc)
            time.sleep(5)


def main() -> None:
    cfg = Config.load()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not cfg.token:
        raise SystemExit("TELEGRAM_BOT_TOKEN مطلوب في متغيرات البيئة")
    if not cfg.gemini_api_key and not cfg.openrouter_api_key:
        raise SystemExit("لازم GEMINI_API_KEY أو OPENROUTER_API_KEY (واحد على الأقل)")
    if not cfg.owner_ids:
        LOG.warning(
            "OWNER_USER_IDS فاضي: أوامر /away و/back ما راح تُقبل إلا من صاحب اتصال Business."
        )

    store = Store(cfg.db_path)
    LOG.info(
        "القاعدة: %s | ملصقات محفوظة: %s (خاص %s · مجموعات %s)",
        cfg.db_path,
        store.count_stickers(),
        store.count_stickers("private"),
        store.count_stickers("groups"),
    )
    LOG.info(
        "النسخة: panel+packs+fav-37 | owner_ids=%s | فلتر العمر=%ss | سلسلة النماذج=%s",
        sorted(cfg.owner_ids),
        cfg.max_message_age_seconds,
        model_chain(cfg),
    )
    LOG.info(
        "بدء التشغيل | وضع الغياب حاليًا: %s | النموذج: %s | البديل: %s",
        "مفعّل" if store.is_away() else "موقوف",
        cfg.gemini_model,
        cfg.openrouter_model if cfg.openrouter_api_key else "غير مضبوط",
    )

    sync = StateSync(cfg, store)
    sync.load()
    sync.start()
    LOG.info(
        "الحفظ الدائم: %s",
        "مفعّل (ريبو GitHub)" if sync.enabled else "معطّل (كل نشر يمسح الملصقات)",
    )

    application = build_application(cfg, store, sync)

    if cfg.enable_health_server and cfg.port:
        start_health_server(cfg.port)

    LOG.info("البوت يشتغل الآن (polling)")
    run_polling_forever(cfg, store, sync, application)


if __name__ == "__main__":
    main()
