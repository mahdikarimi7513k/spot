"""Rich-message UI: sendRichMessage (Bot API 10.1+) with in-message buttons,
custom (premium) emoji, and a plain-message + inline-keyboard fallback.

Buttons inside rich messages can carry a ``style`` (``primary`` / ``success``
/ ``danger`` / ``link``).  ``link`` is the frameless "glass" style.
Custom emoji are emitted as ``<tg-emoji emoji-id="...">fallback</tg-emoji>``
and need a real emoji id (BotFather/premium eligibility rules apply -- see
README).  Ids come from env vars or the admin panel; none are invented.
"""

from __future__ import annotations

import html
import os
from dataclasses import dataclass, field

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

# Documented in Telegram's official rich-message examples.
_DOC_EXAMPLE_EMOJI_ID = "5368324170671202286"  # 👍

# name -> unicode fallback
EMOJI_FALLBACKS: dict[str, str] = {
    "rocket": "🚀",
    "db": "🗃️",
    "file": "🎞️",
    "folder": "📂",
    "bolt": "⚡",
    "check": "✅",
    "ok": "👍",
    "x": "❌",
    "warn": "⚠️",
    "home": "🏠",
    "admin": "🛡️",
    "users": "👥",
    "broadcast": "📣",
    "trash": "🗑️",
    "end": "🏁",
    "back": "↩️",
    "clock": "🕐",
    "chart": "📊",
    "help": "❓",
    "gear": "⚙️",
    "sparkles": "✨",
    "film": "🎬",
    "send": "📤",
    "download": "📥",
}


@dataclass
class EmojiRegistry:
    """Custom-emoji ids keyed by semantic name (env + admin overrides)."""

    ids: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        for name in EMOJI_FALLBACKS:
            env_val = os.getenv(f"EMOJI_{name.upper()}")
            if env_val:
                self.ids[name] = env_val.strip()
        self.ids.setdefault("ok", _DOC_EXAMPLE_EMOJI_ID)

    def set(self, name: str, emoji_id: str | None) -> None:
        if emoji_id:
            self.ids[name] = emoji_id
        else:
            self.ids.pop(name, None)

    def render(self, name: str) -> str:
        fallback = EMOJI_FALLBACKS.get(name, "")
        emoji_id = self.ids.get(name)
        if emoji_id:
            return f'<tg-emoji emoji-id="{html.escape(emoji_id, quote=True)}">{fallback}</tg-emoji>'
        return fallback


@dataclass(frozen=True)
class RichButton:
    label: str
    callback: str
    style: str = "primary"  # primary | success | danger | link (glass)
    emoji: str | None = None


@dataclass
class RichPage:
    html: str
    text: str  # plain HTML fallback (for sendMessage)
    keyboard: InlineKeyboardMarkup | None = None

    def rich_payload(self, chat_id: int) -> dict:
        return {"chat_id": chat_id, "rich_message": {"html": self.html}}


def esc(text: object) -> str:
    return html.escape(str(text or ""), quote=True)


class Ui:
    def __init__(self, emojis: EmojiRegistry):
        self.e = emojis

    # -- building blocks -------------------------------------------------
    def heading(self, title: str, emoji: str | None = None, level: int = 1) -> str:
        prefix = f"{self.e.render(emoji)} " if emoji else ""
        return f"<h{level}>{prefix}{esc(title)}</h{level}>"

    def para(self, text: str) -> str:
        return f"<p>{text}</p>"

    def bold(self, text: str) -> str:
        return f"<b>{esc(text)}</b>"

    def code(self, text: str) -> str:
        return f"<code>{esc(text)}</code>"

    def quote(self, text: str) -> str:
        return f"<blockquote>{esc(text)}</blockquote>"

    def table(self, headers: list[str], rows: list[list[str]]) -> str:
        head = "".join(f"<th>{esc(h)}</th>" for h in headers)
        body = ""
        for row in rows:
            body += "<tr>" + "".join(f"<td>{esc(c)}</td>" for c in row) + "</tr>"
        return f"<table><tr>{head}</tr>{body}</table>"

    def checklist(self, items: list[tuple[str, bool]]) -> str:
        lis = "".join(
            f'<li><input type="checkbox"{" checked" if done else ""}>{esc(t)}</li>'
            for t, done in items
        )
        return f"<ul>{lis}</ul>"

    def details(self, summary: str, body_html: str, open_: bool = False) -> str:
        attrs = " open" if open_ else ""
        return f"<details{attrs}><summary>{esc(summary)}</summary>{body_html}</details>"

    def buttons(self, *rows: list[RichButton]) -> str:
        out = ""
        for row in rows:
            btns = ""
            for b in row:
                label = f"{self.e.render(b.emoji)} {b.label}" if b.emoji else b.label
                style = f' style="{b.style}"' if b.style else ""
                btns += (
                    f'<tg-button type="callback_data"{style} '
                    f'data="{html.escape(b.callback, quote=True)}">{esc(label)}</tg-button>'
                )
            out += f'<tg-button-row align="center">{btns}</tg-button-row>'
        return out

    def fallback_keyboard(self, *rows: list[RichButton]) -> InlineKeyboardMarkup:
        kb_rows = []
        for row in rows:
            kb_row = []
            for b in row:
                label = f"{EMOJI_FALLBACKS.get(b.emoji, '')} {b.label}".strip() if b.emoji else b.label
                style = b.style if b.style in ("primary", "success", "danger") else None
                kb_row.append(
                    InlineKeyboardButton(
                        text=label,
                        callback_data=b.callback,
                        style=style,
                        icon_custom_emoji_id=self.e.ids.get(b.emoji) if b.emoji else None,
                    )
                )
            kb_rows.append(kb_row)
        return InlineKeyboardMarkup(inline_keyboard=kb_rows)

    def page(self, html_body: str, text_body: str, *rows: list[RichButton]) -> RichPage:
        return RichPage(
            html=html_body + (self.buttons(*rows) if rows else ""),
            text=text_body,
            keyboard=self.fallback_keyboard(*rows) if rows else None,
        )
