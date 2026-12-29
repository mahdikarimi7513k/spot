"""Course/section/lesson naming from the SpotPlayer database.

The desktop app organises output as::

    <course>/<section>/<NNN - lesson title>.mp4

using the tree stored in ``courses.data`` (JSON).  Here we walk that JSON
generically: the node that references a lesson's ``mid`` (24 hex chars,
or the raw 12 bytes) gives the lesson title, its ancestors give the
course/section titles.  Anything not found falls back to ``downloads.name``.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from pathlib import Path

from .converter import parse_spot_header

_HEX24 = re.compile(r"[0-9a-fA-F]{24}")
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_TITLE_KEYS = ("title", "name", "label", "text")


def safe_name(value: str, fallback: str = "بدون نام") -> str:
    text = unicodedata.normalize("NFC", str(value or ""))
    text = _BAD_CHARS.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:120] or fallback


def _title_of(node) -> str | None:
    if isinstance(node, dict):
        for key in _TITLE_KEYS:
            val = node.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return None


def _find_path(node, mid_hex: str, mid_bytes: bytes, trail: list[str]) -> list[str] | None:
    if isinstance(node, dict):
        title = _title_of(node)
        here = trail + ([title] if title else [])
        # Does this node reference our media?
        for key, val in node.items():
            if isinstance(val, str) and val.lower() == mid_hex:
                return here
            if isinstance(val, (bytes, bytearray)) and bytes(val) == mid_bytes:
                return here
            if key.lower() == mid_hex:
                return here
        for val in node.values():
            found = _find_path(val, mid_hex, mid_bytes, here)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_path(item, mid_hex, mid_bytes, trail)
            if found is not None:
                return found
    elif isinstance(node, str):
        if node.lower() == mid_hex:
            return trail
    return None


def _find_flat(data, mid_hex: str):
    """Flat SpotPlayer tree: [{'type':'seg',...}, {'type':'vid',...}, ...].

    Sections are siblings preceding their videos, so track the last 'seg'.
    Returns (section_title_or_None, lesson_node) or None.
    """
    if not isinstance(data, list):
        return None
    section = None
    for node in data:
        if not isinstance(node, dict):
            continue
        if node.get("type") == "seg":
            section = _title_of(node)
            continue
        nid = node.get("_id") or node.get("id") or node.get("mid")
        if isinstance(nid, str) and nid.lower() == mid_hex:
            return section, node
    return None


def locate_lesson(db_path: Path, spot_path: Path) -> tuple[str, str, str] | None:
    """Return (course, section, lesson) titles for a spot file, or None."""
    header = parse_spot_header(spot_path)
    lid, mid = header["lid"], header["mid"]
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        try:
            rows = conn.execute(
                "SELECT data, info FROM courses WHERE lid=?", (lid,)
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(uri, uri=True)
            rows = [(r[0], None) for r in conn.execute(
                "SELECT data FROM courses WHERE lid=?", (lid,)
            ).fetchall()]
            conn.close()
        except sqlite3.Error:
            return None

    for raw, info in rows:
        try:
            data = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
        except (ValueError, UnicodeDecodeError):
            continue
        course_title = "دوره عمومی"
        if info:
            try:
                info_obj = json.loads(info.decode("utf-8") if isinstance(info, (bytes, bytearray)) else info)
                if isinstance(info_obj, dict) and info_obj.get("name"):
                    course_title = info_obj["name"]
            except (ValueError, UnicodeDecodeError):
                pass
        flat = _find_flat(data, mid.hex())
        if flat is not None:
            section, node = flat
            return (course_title, section or "جلسات عمومی", _title_of(node) or "جلسه")
        path = _find_path(data, mid.hex(), mid, [])
        if path:
            if len(path) == 1:
                return (course_title, "جلسات عمومی", path[0])
            if len(path) == 2:
                return (course_title, path[0], path[1])
            return (path[0], path[1], path[-1])
    return None


def output_relpath(db_path: Path, spot_path: Path, fallback_name: str, index: int = 0) -> Path:
    """Relative output path (course/section/lesson.mp4) for one file."""
    located = locate_lesson(db_path, spot_path)
    if located:
        course, section, lesson = located
        return Path(safe_name(course), safe_name(section), f"{safe_name(lesson)}.mp4")
    stem = Path(fallback_name).stem if fallback_name else f"lesson-{index + 1}"
    return Path("دسته‌بندی‌نشده", f"{safe_name(stem)}.mp4")
