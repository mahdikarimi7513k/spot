from __future__ import annotations

import asyncio
import json as _json
import logging as _logging
import shutil
import threading as _threading
import time as _time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.methods import SendRichMessage
from aiogram.types import CallbackQuery, FSInputFile, Message

from .botdb import BotDB
from .catalog import output_relpath, safe_name
from .config import Config
from .converter import ConversionError, SpotConverter, validate_database
from .rich_ui import EMOJI_FALLBACKS, RichButton, RichPage, Ui, esc

router = Router(name="main")


class S(StatesGroup):
    waiting_database = State()
    waiting_single = State()
    collecting = State()
    admin_broadcast = State()
    admin_emoji = State()


class Ctx:
    def __init__(self, bot: Bot, cfg: Config, db: BotDB, ui: Ui, converter: SpotConverter, mtproto=None):
        self.bot = bot
        self.cfg = cfg
        self.db = db
        self.ui = ui
        self.converter = converter
        self.mtproto = mtproto
        self.sem = asyncio.Semaphore(cfg.max_concurrent)
        self.locks: dict[int, asyncio.Lock] = {}

    def lock(self, user_id: int) -> asyncio.Lock:
        return self.locks.setdefault(user_id, asyncio.Lock())

    def is_admin(self, user_id: int) -> bool:
        return user_id == self.cfg.admin_id

    def maintenance(self) -> bool:
        return self.db.get_setting("maintenance") == "1"


class ProgressReporter:
    """Edits one status message with download/convert progress (throttled).

    Safe to call from worker threads via :meth:`report` (schedules the edit
    on the bot's event loop) or directly with :meth:`update`.
    """

    def __init__(self, ctx: Ctx, chat_id: int, title: str, total: int = 0):
        self.ctx = ctx
        self.chat_id = chat_id
        self.title = title
        self.total = total
        self.msg_id: int | None = None
        self._last_edit = 0.0
        self._last_pct = -1
        self._loop = asyncio.get_running_loop() if _in_loop() else None
        self._started = _time.time()
        self.mode = "download"  # download | decode | upload
        self.prefix = ""  # e.g. "فایل ۲ از ۵ — "
        self.duration: float = 0.0  # media duration (decode progress)
        self._speed_bytes = 0
        self._speed_time = self._started
        self._speed_lock = _threading.Lock()

    async def start(self) -> None:
        msg = await self.ctx.bot.send_message(
            self.chat_id,
            f"📥 <b>{esc(self.title)}</b>\nفایل دریافت شد؛ در حال دانلود…",
            parse_mode="HTML",
        )
        self.msg_id = msg.message_id
        self._last_edit = _time.time()

    def _bar(self, pct: int) -> str:
        bar_len = 14
        filled = min(bar_len, max(0, pct * bar_len // 100))
        return "█" * filled + "░" * (bar_len - filled)

    def _speed_txt(self, done_bytes: int) -> str:
        now = _time.time()
        with self._speed_lock:
            dt = now - self._speed_time
            gained = done_bytes - self._speed_bytes
            if dt >= 2 and gained > 0:
                speed = gained / dt
                self._speed_bytes = done_bytes
                self._speed_time = now
                self._last_speed = speed
                return f"{speed / 1048576:.1f} MB/s"
            speed = getattr(self, "_last_speed", 0.0)
        return f"{speed / 1048576:.1f} MB/s" if speed else ""

    def _text(self, pct: int | None, done_bytes: int, extra: str = "") -> str:
        icons = {"download": "📥 دانلود", "decode": "🎬 تبدیل", "upload": "📤 آپلود"}
        icon = icons.get(self.mode, "🎬")
        head = f"{icon} <b>{esc(self.prefix + self.title)}</b>"
        elapsed = _time.time() - self._started
        if pct is not None:
            pct = max(0, min(100, int(pct)))
            eta_txt = ""
            if self.mode in ("download", "upload") and self.total and done_bytes:
                speed = getattr(self, "_last_speed", 0.0)
                if speed > 0 and self.total > done_bytes:
                    eta_txt = f" | ⏳ ~{int((self.total - done_bytes) / speed)} ثانیه مانده"
                size_txt = f" ({done_bytes / 1048576:.1f}/{self.total / 1048576:.1f} MB)"
            elif self.mode == "decode" and self.duration and pct > 0:
                eta_txt = f" | ⏳ ~{int(elapsed * (100 - pct) / pct)} ثانیه مانده"
                size_txt = ""
            else:
                size_txt = f" ({done_bytes / 1048576:.1f} MB)" if done_bytes else ""
            speed_txt = f" | 🚀 {self._speed_txt(done_bytes)}" if self.mode in ("download", "upload") and done_bytes else ""
            return (
                f"{head}\n<code>{self._bar(pct)}</code> <b>{pct}%</b>{size_txt}{speed_txt}{eta_txt}\n"
                + (extra or "")
            )
        return f"{head}\n{extra or 'در حال پردازش…'}\n⏱ {_time.time() - self._started:.0f} ثانیه گذشته است…"

    async def update(self, pct: int | None, done_bytes: int = 0, extra: str = "", force: bool = False) -> None:
        if self.msg_id is None:
            return
        now = _time.time()
        if not force:
            if pct is not None and pct == self._last_pct and now - self._last_edit < 3:
                return
            if now - self._last_edit < 1.2:
                return
        self._last_edit = now
        if pct is not None:
            self._last_pct = pct
            if done_bytes:
                self._speed_txt(done_bytes)
        try:
            await self.ctx.bot.edit_message_text(
                text=self._text(pct, done_bytes, extra),
                chat_id=self.chat_id,
                message_id=self.msg_id,
                parse_mode="HTML",
            )
        except Exception as exc:
            if not getattr(self, "_edit_warned", False):
                self._edit_warned = True
                _logging.getLogger(__name__).warning("progress edit failed: %s", exc)

    def schedule(self, pct: int | None, done_bytes: int = 0, extra: str = "", force: bool = False) -> None:
        """Sync, thread-safe: schedule an update edit on the bot loop."""
        if self.msg_id is None or self._loop is None:
            return
        now = _time.time()
        if not force and now - self._last_edit < 1.2 and pct is not None and pct == self._last_pct:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self.update(pct, done_bytes, extra, force=force), self._loop
            )
        except RuntimeError:
            pass

    def telethon_callback(self):
        """Sync progress_callback for Telethon: schedules edits
        fire-and-forget so the download/upload loop never blocks on them."""
        state = {"last_sched": 0.0, "last_pct": -1}

        def _cb(current: int, total: int) -> None:
            if not total:
                return
            self.total = total
            pct = min(100, current * 100 // total)
            now = _time.time()
            if pct == state["last_pct"] and now - state["last_sched"] < 2:
                return
            if now - state["last_sched"] < 1.0 and pct == state["last_pct"]:
                return
            state["last_sched"] = now
            state["last_pct"] = pct
            if self._loop is None:
                return
            try:
                asyncio.run_coroutine_threadsafe(self.update(pct, current), self._loop)
            except RuntimeError:
                pass

        return _cb

    def report(self, text: str) -> None:
        """Sync entry point (converter status lines, called from a thread).

        Parses decoder JSON progress lines into live percent updates;
        falls back to plain text lines.
        """
        if self.msg_id is None or self._loop is None:
            return
        stripped = (text or "").strip()
        if not stripped:
            return
        try:
            obj = _json.loads(stripped)
        except Exception:
            self.schedule(None, 0, esc(stripped)[:200])
            return
        if not isinstance(obj, dict):
            return
        mtype = obj.get("type")
        if mtype == "opened":
            self.mode = "decode"
            self.duration = float(obj.get("duration") or 0)
            self._started = _time.time()
            self.schedule(0, 0, f"باز شد: {esc(obj.get('title') or self.title)} ({int(self.duration)} ثانیه) — در حال تبدیل…", force=True)
        elif mtype == "progress":
            self.mode = "decode"
            pct = int(obj.get("percent") or 0)
            secs = obj.get("seconds")
            extra = f"موقعیت: {secs:.0f} ثانیه" if isinstance(secs, (int, float)) else ""
            self.schedule(pct, 0, extra)
        elif mtype == "decoded":
            self.mode = "decode"
            self.schedule(100, 0, "✅ دیکد کامل شد؛ در حال ساخت MP4…", force=True)
        elif mtype == "progress" or obj.get("percent") is not None:
            self.schedule(int(obj.get("percent") or 0), 0, "")

    async def finish(self, text: str = "") -> None:
        if self.msg_id is None:
            return
        try:
            if text:
                try:
                    await self.ctx.bot.edit_message_text(
                        text=text, chat_id=self.chat_id, message_id=self.msg_id, parse_mode="HTML"
                    )
                except Exception:
                    # Never leave the user staring at a stuck status:
                    # fall back to a fresh message with the final text.
                    await self.ctx.bot.send_message(self.chat_id, text, parse_mode="HTML")
            else:
                await self.ctx.bot.delete_message(self.chat_id, self.msg_id)
        except Exception as exc:
            _logging.getLogger(__name__).warning("progress finish failed: %s", exc)
        self.msg_id = None


def _in_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


# ---------------------------------------------------------------------------
# sending helpers
# ---------------------------------------------------------------------------

async def send_page(ctx: Ctx, chat_id: int, page: RichPage, reply_to: int | None = None) -> Message | None:
    payload = page.rich_payload(chat_id)
    if reply_to is not None:
        payload["reply_parameters"] = {"message_id": reply_to}
    try:
        return await ctx.bot(SendRichMessage.model_validate(payload))
    except Exception:
        try:
            return await ctx.bot.send_message(
                chat_id,
                page.text,
                reply_markup=page.keyboard,
                parse_mode="HTML",
                reply_parameters={"message_id": reply_to} if reply_to else None,
            )
        except Exception:
            return await ctx.bot.send_message(chat_id, page.text, parse_mode=None)


async def send_page_to_message(ctx: Ctx, message: Message, page: RichPage) -> Message | None:
    return await send_page(ctx, message.chat.id, page, reply_to=message.message_id)


async def replace_with_page(ctx: Ctx, callback: CallbackQuery, page: RichPage) -> None:
    await callback.answer()
    if callback.message is not None:
        try:
            await callback.message.delete()
        except Exception:
            pass
        await send_page(ctx, callback.message.chat.id, page)
    elif callback.from_user:
        await send_page(ctx, callback.from_user.id, page)


def back_home_btn(ctx: Ctx, user_id: int) -> list[RichButton]:
    rows = [RichButton("خانه", "menu:home", style="link", emoji="home")]
    if ctx.is_admin(user_id):
        rows.append(RichButton("پنل مدیریت", "menu:admin", style="primary", emoji="admin"))
    return rows


# ---------------------------------------------------------------------------
# pages
# ---------------------------------------------------------------------------

def home_page(ctx: Ctx, user_id: int, has_db: bool) -> RichPage:
    ui = ctx.ui
    body = ui.heading("SpotPlayer to MP4", emoji="film")
    body += ui.para(
        f"{ui.e.render('sparkles')} ویدیوهای اسپات‌پلیر رو به MP4 تبدیل کن؛ "
        "سریع، بدون کدگذاری مجدد و بدون بررسی اضافه."
    )
    body += ui.checklist([
        ("حالت سریع: حفظ داده‌های فشرده اصلی (بدون re-encode)", True),
        ("نام‌گذاری و پوشه‌بندی طبق دیتابیس دوره", has_db),
        ("تبدیل تک‌فایل یا پوشه‌ای با /end", True),
    ])
    if has_db:
        body += ui.para(f"{ui.bold('دیتابیس آماده است.')} فایل بفرست تا تبدیل شروع بشه.")
        rows = [
            RichButton("شروع تبدیل", "conv:mode", style="success", emoji="rocket"),
            RichButton("راهنما", "menu:help", style="link", emoji="help"),
        ]
    else:
        body += ui.para("برای شروع، اول فایل دیتابیس اسپات‌پلیر (مثل <code>sp5.db</code>) رو بفرست:")
        rows = [RichButton("فرستادن دیتابیس", "conv:ask_db", style="primary", emoji="db")]
    if ctx.is_admin(user_id):
        rows.append(RichButton("پنل مدیریت", "menu:admin", style="danger", emoji="admin"))
    text = (
        "<b>SpotPlayer to MP4</b>\n\n"
        "ویدیوهای اسپات‌پلیر رو به MP4 تبدیل کن؛ سریع و بدون کدگذاری مجدد.\n"
        + ("دیتابیس آماده است." if has_db else "برای شروع فایل دیتابیس (sp5.db) رو بفرست.")
    )
    return ui.page(body, text, rows + back_home_btn(ctx, user_id) if ctx.is_admin(user_id) else rows)


def ask_db_page(ctx: Ctx, user_id: int) -> RichPage:
    ui = ctx.ui
    body = ui.heading("فرستادن دیتابیس", emoji="db")
    body += ui.para("فایل دیتابیس اسپات‌پلیر رو همین‌جا بفرست (معمولاً <code>sp5.db</code>).")
    body += ui.para("مسیرش در ویندوز: <code>%LOCALAPPDATA%\\SpotPlayer</code>")
    body += ui.quote("دیتابیس ممکنه اطلاعات لایسنس داشته باشه؛ بعد از تحویل، پیامت رو از چت حذف می‌کنم و نگهش نمی‌دارم.")
    text = "<b>فرستادن دیتابیس</b>\nفایل دیتابیس اسپات‌پلیر (sp5.db) رو بفرست."
    return ui.page(body, text, [RichButton("انصراف", "menu:home", style="danger", emoji="back")])


def mode_page(ctx: Ctx, user_id: int) -> RichPage:
    ui = ctx.ui
    body = ui.heading("انتخاب حالت تبدیل", emoji="rocket")
    body += ui.para("حالت سریع فعال است؛ بدون کدگذاری مجدد و بدون بررسی کامل پخش.")
    body += ui.checklist([
        ("تک‌فایل: یک .spot بفرست، همون موقع MP4 تحویل بگیر", False),
        ("چند فایل: پشت سر هم بفرست و در پایان /end بزن", False),
    ])
    text = "<b>انتخاب حالت تبدیل</b>\nحالت سریع فعال است.\n۱) تک‌فایل\n۲) چند فایل (با /end)"
    return ui.page(
        body, text,
        [RichButton("تک‌فایل", "conv:single", style="primary", emoji="file")],
        [RichButton("چند فایل (پوشه‌ای)", "conv:multi", style="primary", emoji="folder"),
         RichButton("پایان با /end", "conv:multi", style="link", emoji="end")],
        [RichButton("تغییر دیتابیس", "conv:ask_db", style="link", emoji="db"),
         RichButton("حذف دیتابیس", "conv:del_db", style="danger", emoji="trash")],
        back_home_btn(ctx, user_id),
    )


def help_page(ctx: Ctx, user_id: int) -> RichPage:
    ui = ctx.ui
    body = ui.heading("راهنمای استفاده", emoji="help")
    body += ui.para("<b>مرحله ۱:</b> ویدیوها رو داخل SpotPlayer کامل دانلود کن.")
    body += ui.para("<b>مرحله ۲:</b> دیتابیس (<code>sp5.db</code>) رو به ربات بده؛ مسیرش: <code>%LOCALAPPDATA%\\SpotPlayer</code>")
    body += ui.para("<b>مرحله ۳:</b> حالت تک‌فایل یا چندفایل رو انتخاب کن.")
    body += ui.para("در حالت چندفایل، فایل‌ها رو پشت سر هم بفرست و در پایان <code>/end</code> بزن؛ دقیقاً مثل انتخاب پوشه در برنامه دسکتاپ.")
    body += ui.quote("خروجی بر اساس دیتابیس داخل پوشه دوره/فصل با نام واقعی جلسه مرتب می‌شه.")
    text = "<b>راهنما</b>\n۱) ویدیو رو کامل دانلود کن\n۲) دیتابیس sp5.db رو بفرست\n۳) تک‌فایل یا چندفایل انتخاب کن؛ چندفایل با /end تمام می‌شه."
    return ui.page(body, text, back_home_btn(ctx, user_id))


def collecting_page(ctx: Ctx, count: int) -> RichPage:
    ui = ctx.ui
    body = ui.heading("دریافت فایل‌ها", emoji="folder")
    body += ui.para(f"{ui.bold(f'{count} فایل')} دریافت شد.")
    body += ui.para("فایل‌های بعدی رو بفرست؛ وقتی تموم شد <code>/end</code> بزن تا تبدیل پوشه‌ای شروع بشه.")
    text = f"<b>دریافت فایل‌ها</b>\n{count} فایل دریافت شد. در پایان /end بزن."
    return ui.page(
        body, text,
        [RichButton("پایان و تبدیل", "conv:end", style="success", emoji="end")],
        [RichButton("انصراف", "conv:cancel", style="danger", emoji="x")],
    )


def processing_page(ctx: Ctx, title: str) -> RichPage:
    ui = ctx.ui
    body = ui.heading("در حال تبدیل", emoji="bolt")
    body += ui.para(f"<code>{esc(title)}</code>")
    body += ui.para("حالت سریع (بدون کدگذاری مجدد) در حال اجراست؛ کمی صبر کن…")
    text = f"<b>در حال تبدیل…</b>\n{esc(title)}"
    return ui.page(body, text)


def error_page(ctx: Ctx, user_id: int, message: str) -> RichPage:
    ui = ctx.ui
    body = ui.heading("خطا", emoji="x")
    body += ui.para(esc(message))
    text = f"<b>خطا</b>\n{esc(message)}"
    return ui.page(body, text, back_home_btn(ctx, user_id))


def maintenance_page(ctx: Ctx, user_id: int) -> RichPage:
    ui = ctx.ui
    body = ui.heading("ربات در حال تعمیر است", emoji="warn")
    body += ui.para("سرویس موقتاً غیرفعاله؛ کمی بعد دوباره تلاش کن.")
    text = "<b>ربات در حال تعمیر است</b>\nکمی بعد دوباره تلاش کن."
    return ui.page(body, text)


def admin_home_page(ctx: Ctx) -> RichPage:
    ui = ctx.ui
    st = ctx.db.stats()
    conv = st["conversions"]
    total_conv = sum(conv.values())
    body = ui.heading("پنل مدیریت", emoji="admin")
    body += ui.table(
        ["شاخص", "مقدار"],
        [
            ["کاربران", str(st["users"])],
            ["کاربر جدید امروز", str(st["today"])],
            ["تبدیل‌ها (کل)", str(total_conv)],
            ["موفق", str(conv.get("success", 0))],
            ["ناموفق", str(conv.get("failed", 0))],
            ["وضعیت سرویس", "تعمیرات" if ctx.maintenance() else "فعال"],
        ],
    )
    text = (
        "<b>پنل مدیریت</b>\n"
        f"کاربران: {st['users']} | امروز: {st['today']}\n"
        f"تبدیل‌ها: {total_conv} (موفق {conv.get('success',0)} / ناموفق {conv.get('failed',0)})\n"
        f"وضعیت: {'تعمیرات' if ctx.maintenance() else 'فعال'}"
    )
    return ui.page(
        body, text,
        [RichButton("کاربران", "admin:users:0", style="primary", emoji="users"),
         RichButton("پیام همگانی", "admin:broadcast", style="primary", emoji="broadcast")],
        [RichButton("ایموجی پرمیوم", "admin:emoji", style="link", emoji="sparkles"),
         RichButton("حالت تعمیرات", "admin:maint", style="danger" if ctx.maintenance() else "link", emoji="gear")],
        [RichButton("پاکسازی فایل‌های موقت", "admin:clean", style="link", emoji="trash")],
        [RichButton("خانه", "menu:home", style="link", emoji="home")],
    )


def admin_users_page(ctx: Ctx, page_no: int) -> RichPage:
    ui = ctx.ui
    users = ctx.db.recent_users(limit=12, offset=page_no * 12)
    rows = []
    for u in users:
        name = u["first_name"] or ""
        uname = f"@{u['username']}" if u["username"] else ""
        rows.append([str(u["user_id"]), uname, name, str(u["joined_at"])[:10]])
    body = ui.heading(f"کاربران — صفحه {page_no + 1}", emoji="users")
    body += ui.table(["آیدی", "یوزرنیم", "نام", "عضویت"], rows) if rows else ui.para("کاربری ثبت نشده.")
    text = "<b>کاربران</b>\n" + "\n".join(" | ".join(r) for r in rows[:12])
    btns = [RichButton("صفحه بعد", f"admin:users:{page_no + 1}", style="link", emoji="back")] if len(users) == 12 else []
    return ui.page(
        body, text,
        btns,
        [RichButton("پنل مدیریت", "menu:admin", style="link", emoji="admin")],
    )


def admin_emoji_page(ctx: Ctx) -> RichPage:
    ui = ctx.ui
    body = ui.heading("ایموجی‌های پرمیوم", emoji="sparkles")
    body += ui.para("برای هر دکمه می‌تونی یک custom emoji واقعی ست کنی؛ روی نامش بزن و بعد استیکر کاستوم بچسبون یا آیدی عددیش رو بفرست.")
    rows_table = [[name, ctx.ui.e.ids.get(name, "—")] for name in EMOJI_FALLBACKS]
    body += ui.table(["نام", "custom_emoji_id"], rows_table)
    text = "<b>ایموجی‌های پرمیوم</b>\nروی یک نام بزن و استیکر/آیدی بفرست."
    all_rows = [
        [RichButton(name, f"admin:setemoji:{name}", style="link")] for name in EMOJI_FALLBACKS
    ]
    all_rows.append([RichButton("پنل مدیریت", "menu:admin", style="link", emoji="admin")])
    return ui.page(body, text, *all_rows)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def register(ctx: Ctx, user) -> None:
    if user is not None:
        ctx.db.upsert_user(user.id, user.username, user.first_name)


def user_paths(ctx: Ctx, user_id: int) -> tuple[Path, Path, Path]:
    base = ctx.cfg.user_dir(user_id)
    for sub in ("db", "in", "out"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    return base / "db", base / "in", base / "out"


def clean_user_files(ctx: Ctx, user_id: int) -> None:
    base = ctx.cfg.user_dir(user_id)
    for sub in ("in", "out"):
        d = base / sub
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)


CLOUD_DOWNLOAD_LIMIT = 20 * 1024 * 1024
CLOUD_UPLOAD_LIMIT = 50 * 1024 * 1024


async def download_document(ctx: Ctx, message: Message, dest: Path, reporter: ProgressReporter | None = None) -> str:
    doc = message.document
    assert doc is not None
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = doc.file_size or 0

    async def _report(done: int, total: int) -> None:
        if reporter is not None and total:
            await reporter.update(min(100, done * 100 // total), done)

    if reporter is not None:
        reporter.mode = "download"
    mtproto_ok = (
        ctx.mtproto is not None and ctx.mtproto.enabled and ctx.mtproto.client is not None
    )
    if size > CLOUD_DOWNLOAD_LIMIT and not ctx.cfg.bot_api_base_url and not mtproto_ok:
        raise ConversionError(
            f"حجم فایل ({size / 1048576:.0f}MB) از سقف دانلود Bot API ابری (۲۰MB) بیشتر است."
        )

    # Large files without a Local Bot API Server: MTProto in-process transfer.
    if size > CLOUD_DOWNLOAD_LIMIT and not ctx.cfg.bot_api_base_url and mtproto_ok:
        cb = reporter.telethon_callback() if reporter is not None else None
        if await ctx.mtproto.download(message.chat.id, message.message_id, dest, progress_cb=cb):
            return doc.file_name or dest.name
        raise ConversionError("دانلود فایل بزرگ انجام نشد. لاگ سرور (MTProto download) را ببینید.")

    # Local Bot API server: file is read from the shared local filesystem.
    if ctx.cfg.bot_api_base_url:
        if reporter is not None:
            await reporter.update(0, 0, "در حال دریافت فایل از سرور تلگرام…", force=True)
        await ctx.bot.download(doc.file_id, destination=str(dest))
        if reporter is not None:
            await reporter.update(100, size or dest.stat().st_size, "✅ دانلود کامل شد", force=True)
        return doc.file_name or dest.name

    # Manual streaming download with progress (cloud Bot API).
    if reporter is not None:
        try:
            import aiohttp

            file = await ctx.bot.get_file(doc.file_id)
            url = f"https://api.telegram.org/file/bot{ctx.cfg.token}/{file.file_path}"
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    resp.raise_for_status()
                    done = 0
                    with open(dest, "wb") as fh:
                        async for chunk in resp.content.iter_chunked(256 * 1024):
                            fh.write(chunk)
                            done += len(chunk)
                            await _report(done, size or int(resp.content_length or done))
            return doc.file_name or dest.name
        except Exception:
            pass  # fall through to aiogram's downloader
    await ctx.bot.download(doc.file_id, destination=str(dest))
    return doc.file_name or dest.name


async def convert_and_send(
    ctx: Ctx, chat_id: int, user_id: int, db_path: Path,
    spot_path: Path, original_name: str, out_rel: Path | None,
    reporter: ProgressReporter | None = None,
) -> tuple[bool, str]:
    """Returns (ok, output_rel_or_error). Sends the mp4 on success."""
    _, _, out_root = user_paths(ctx, user_id)
    rel = out_rel or Path(safe_name(Path(original_name).stem) + ".mp4")
    out_path = out_root / rel

    async def _ticker():
        # Fallback elapsed-time updates only when live decode progress
        # lines have been quiet for a while.
        while True:
            await asyncio.sleep(5)
            if reporter is not None and _time.time() - reporter._last_edit > 6:
                await reporter.update(None, 0, "⚡ در حال تبدیل (حالت سریع)…", force=True)

    tick_task = asyncio.create_task(_ticker()) if reporter is not None else None
    try:
        async with ctx.sem:
            await asyncio.to_thread(
                ctx.converter.convert_fast, db_path, spot_path, out_path, user_id,
                reporter.report if reporter is not None else None,
            )
    finally:
        if tick_task is not None:
            tick_task.cancel()
    caption = f"<b>{esc(rel.name)}</b>\n" + (f"<code>{esc(rel.as_posix())}</code>" if len(rel.parts) > 1 else "")
    out_size = out_path.stat().st_size if out_path.exists() else 0
    mtproto_ok = (
        ctx.mtproto is not None and ctx.mtproto.enabled and ctx.mtproto.client is not None
    )
    if out_size > CLOUD_UPLOAD_LIMIT and not ctx.cfg.bot_api_base_url and not mtproto_ok:
        raise ConversionError(
            f"حجم خروجی ({out_size / 1048576:.0f}MB) از سقف ارسال Bot API ابری (۵۰MB) بیشتر است."
        )
    if out_size > CLOUD_UPLOAD_LIMIT and not ctx.cfg.bot_api_base_url and mtproto_ok:
        if reporter is not None:
            reporter.mode = "upload"
            reporter.total = out_size
            reporter._started = _time.time()
            reporter._speed_bytes = 0
            reporter._speed_time = reporter._started
            await reporter.update(0, 0, "در حال آپلود فایل نهایی…", force=True)
        cb = reporter.telethon_callback() if reporter is not None else None
        sent = await ctx.mtproto.upload(chat_id, out_path, rel.as_posix(), progress_cb=cb)
        if not sent:
            raise ConversionError(
                "آپلود فایل بزرگ ناموفق بود (MTProto send_file). جزئیات در لاگ سرور است؛ "
                "دلیل اصلی معمولاً پیدا نشدن entity چت است که با ارسال یک پیام جدید به ربات برطرف می‌شود."
            )
        if reporter is not None:
            await reporter.update(100, out_size, "✅ آپلود کامل شد", force=True)
        ctx.db.record_conversion(user_id, "fast", "success", original_name, rel.as_posix())
        return True, rel.as_posix()
    if reporter is not None:
        reporter.mode = "upload"
        reporter.total = out_size
        await reporter.update(0, 0, "در حال ارسال فایل نهایی…", force=True)
    await ctx.bot.send_document(
        chat_id,
        FSInputFile(str(out_path)),
        caption=caption,
        parse_mode="HTML",
    )
    if reporter is not None:
        await reporter.update(100, out_size, "✅ ارسال کامل شد", force=True)
    ctx.db.record_conversion(user_id, "fast", "success", original_name, rel.as_posix())
    return True, rel.as_posix()


# ---------------------------------------------------------------------------
# user flow
# ---------------------------------------------------------------------------

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, ctx: Ctx):
    register(ctx, message.from_user)
    if ctx.maintenance() and not ctx.is_admin(message.from_user.id):
        await send_page_to_message(ctx, message, maintenance_page(ctx, message.from_user.id))
        return
    db_path = ctx.cfg.user_db_path(message.from_user.id)
    if db_path is None:
        await state.set_state(S.waiting_database)
        await send_page_to_message(ctx, message, ask_db_page(ctx, message.from_user.id))
    else:
        await state.clear()
        await send_page_to_message(ctx, message, home_page(ctx, message.from_user.id, has_db=True))


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext, ctx: Ctx):
    register(ctx, message.from_user)
    ctx.converter.cancel(message.from_user.id)
    clean_user_files(ctx, message.from_user.id)
    await state.clear()
    await send_page_to_message(ctx, message, home_page(ctx, message.from_user.id, has_db=ctx.cfg.user_db_path(message.from_user.id) is not None))


@router.message(Command("end"))
async def cmd_end(message: Message, state: FSMContext, ctx: Ctx):
    register(ctx, message.from_user)
    current = await state.get_state()
    if current != S.collecting.state:
        await message.answer("حالت چندفایل فعال نیست. اول «چند فایل» رو انتخاب کن و فایل‌ها رو بفرست، بعد /end بزن.")
        return
    await finish_batch(ctx, message.chat.id, message.from_user.id, state)


@router.message(Command("panel"))
async def cmd_panel(message: Message, ctx: Ctx):
    register(ctx, message.from_user)
    if not ctx.is_admin(message.from_user.id):
        await send_page_to_message(ctx, message, error_page(ctx, message.from_user.id, "این بخش فقط برای مدیر است."))
        return
    await send_page_to_message(ctx, message, admin_home_page(ctx))


@router.message(S.waiting_database, F.document)
async def got_database(message: Message, state: FSMContext, ctx: Ctx):
    register(ctx, message.from_user)
    user_id = message.from_user.id
    dbdir, _, _ = user_paths(ctx, user_id)
    doc = message.document
    suffix = Path(doc.file_name or "sp.db").suffix.lower() or ".db"
    if suffix not in {".db", ".sqlite", ".sqlite3", ".db3"}:
        await message.answer("فایل دیتابیس باید پسوند .db داشته باشد (مثل sp5.db). دوباره بفرست:")
        return
    # replace previous db
    for old in dbdir.glob("*"):
        old.unlink(missing_ok=True)
    dest = dbdir / f"spotplayer{suffix}"
    await download_document(ctx, message, dest)
    try:
        await message.delete()
    except Exception:
        pass
    try:
        await asyncio.to_thread(validate_database, dest)
    except ConversionError as exc:
        dest.unlink(missing_ok=True)
        await send_page(ctx, message.chat.id, error_page(ctx, user_id, f"{exc}\nدیتابیس مرتبط با همین ویدیوها رو بفرست."))
        return
    await state.clear()
    await send_page(ctx, message.chat.id, home_page(ctx, user_id, has_db=True))


@router.message(S.waiting_database)
async def got_database_not_doc(message: Message, ctx: Ctx):
    await message.answer("دیتابیس رو به‌صورت فایل (Document) بفرست.")


async def handle_single_file(ctx: Ctx, message: Message, state: FSMContext, db_path: Path) -> None:
    user_id = message.from_user.id
    doc = message.document
    original = doc.file_name or "video.spot"
    size = doc.file_size or 0
    _, indir, _ = user_paths(ctx, user_id)
    spot_path = indir / safe_name(original)
    # 1) immediate acknowledgement with live download progress
    reporter = ProgressReporter(ctx, message.chat.id, original, total=size)
    await reporter.start()
    try:
        await download_document(ctx, message, spot_path, reporter=reporter)
        reporter.mode = "decode"
        await reporter.update(100, size, "✅ دانلود کامل شد؛ در حال تبدیل با حالت سریع…", force=True)
        await state.clear()
        await convert_and_send(ctx, message.chat.id, user_id, db_path, spot_path, original, None, reporter=reporter)
        await reporter.finish()
    except ConversionError as exc:
        _logging.exception("single-file conversion failed for %s", original)
        ctx.db.record_conversion(user_id, "fast", "failed", original, str(exc)[:200])
        await reporter.finish(f"❌ <b>خطا</b>\n{esc(str(exc))}")
    except Exception as exc:  # never fail silently
        _logging.exception("single-file conversion crashed for %s", original)
        ctx.db.record_conversion(user_id, "fast", "failed", original, str(exc)[:200])
        await reporter.finish(f"❌ <b>خطای غیرمنتظره</b>\n{esc(str(exc))}")
    finally:
        clean_user_files(ctx, user_id)
    await send_page(ctx, message.chat.id, mode_page(ctx, user_id))


@router.message(S.waiting_single, F.document)
async def got_single(message: Message, state: FSMContext, ctx: Ctx):
    register(ctx, message.from_user)
    user_id = message.from_user.id
    if ctx.maintenance() and not ctx.is_admin(user_id):
        await send_page_to_message(ctx, message, maintenance_page(ctx, user_id)); return
    db_path = ctx.cfg.user_db_path(user_id)
    if db_path is None:
        await state.set_state(S.waiting_database)
        await send_page_to_message(ctx, message, ask_db_page(ctx, user_id)); return
    await handle_single_file(ctx, message, state, db_path)


@router.message(S.collecting, F.document)
async def got_collecting(message: Message, state: FSMContext, ctx: Ctx):
    register(ctx, message.from_user)
    user_id = message.from_user.id
    original = message.document.file_name or "video.spot"
    size = message.document.file_size or 0
    reporter = ProgressReporter(ctx, message.chat.id, original, total=size)
    await reporter.start()
    async with ctx.lock(user_id):
        data = await state.get_data()
        files: list[list[str]] = list(data.get("files", []))
        _, indir, _ = user_paths(ctx, user_id)
        stored = indir / f"{len(files):03d}_{safe_name(original)}"
        try:
            await download_document(ctx, message, stored, reporter=reporter)
        except Exception as exc:
            await reporter.finish(f"❌ <b>دانلود ناموفق بود</b>\n{esc(str(exc))}\nفایل را دوباره بفرست.")
            return
        files.append([str(stored), original])
        await state.update_data(files=files)
    await reporter.finish()
    prev_id = data.get("ack_id")
    if prev_id:
        try: await ctx.bot.delete_message(message.chat.id, prev_id)
        except Exception: pass
    ack = await send_page(ctx, message.chat.id, collecting_page(ctx, len(files)))
    if ack is not None:
        await state.update_data(ack_id=ack.message_id)


@router.message(F.document)
async def got_document_idle(message: Message, state: FSMContext, ctx: Ctx):
    register(ctx, message.from_user)
    db_path = ctx.cfg.user_db_path(message.from_user.id)
    if db_path is None:
        await state.set_state(S.waiting_database)
        await send_page_to_message(ctx, message, ask_db_page(ctx, message.from_user.id))
    else:
        # No mode selected: treat as single-file conversion right away.
        await handle_single_file(ctx, message, state, db_path)


async def finish_batch(ctx: Ctx, chat_id: int, user_id: int, state: FSMContext) -> None:
    data = await state.get_data()
    files: list[list[str]] = list(data.get("files", []))
    await state.clear()
    if not files:
        await send_page(ctx, chat_id, error_page(ctx, user_id, "هیچ فایلی دریافت نشده. اول فایل‌ها رو بفرست، بعد /end بزن."))
        return
    db_path = ctx.cfg.user_db_path(user_id)
    if db_path is None:
        await send_page(ctx, chat_id, error_page(ctx, user_id, "دیتابیس پیدا نشد. اول دیتابیس بفرست."))
        return
    reporter = ProgressReporter(ctx, chat_id, f"تبدیل پوشه‌ای — {len(files)} فایل")
    await reporter.start()
    await reporter.update(None, 0, f"شروع تبدیل {len(files)} فایل…")
    results: list[list[str]] = []
    for idx, (stored, original) in enumerate(files):
        spot_path = Path(stored)
        rel = output_relpath(db_path, spot_path, original, idx)
        reporter.prefix = f"فایل {idx + 1} از {len(files)} — "
        reporter.title = original
        reporter.mode = "decode"
        await reporter.update(None, 0, f"در حال تبدیل: <code>{esc(original)}</code>", force=True)
        try:
            await convert_and_send(ctx, chat_id, user_id, db_path, spot_path, original, rel, reporter=reporter)
            results.append([rel.name, "✅ انجام شد"])
        except Exception as exc:
            ctx.db.record_conversion(user_id, "fast", "failed", original, str(exc)[:200])
            results.append([rel.name, "❌ خطا"])
    clean_user_files(ctx, user_id)
    await reporter.finish()
    ui = ctx.ui
    ok = sum(1 for r in results if r[1].endswith("شد") and "انجام" in r[1])
    body = ui.heading("نتیجه تبدیل پوشه‌ای", emoji="check")
    body += ui.table(["خروجی", "وضعیت"], results)
    body += ui.para(f"{ui.bold('خلاصه:')} موفق {ok} از {len(results)}")
    text = "<b>نتیجه تبدیل پوشه‌ای</b>\n" + "\n".join(f"{r[0]} — {r[1]}" for r in results)
    page = ui.page(body, text, back_home_btn(ctx, user_id) + [RichButton("تبدیل جدید", "conv:mode", style="primary", emoji="rocket")])
    await send_page(ctx, chat_id, page)


# ---------------------------------------------------------------------------
# callbacks
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "menu:home")
async def cb_home(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    await state.clear()
    await replace_with_page(ctx, cb, home_page(ctx, cb.from_user.id, has_db=ctx.cfg.user_db_path(cb.from_user.id) is not None))


@router.callback_query(F.data == "menu:help")
async def cb_help(cb: CallbackQuery, ctx: Ctx):
    register(ctx, cb.from_user)
    await replace_with_page(ctx, cb, help_page(ctx, cb.from_user.id))


@router.callback_query(F.data == "menu:admin")
async def cb_admin(cb: CallbackQuery, ctx: Ctx):
    register(ctx, cb.from_user)
    if not ctx.is_admin(cb.from_user.id):
        await cb.answer("فقط مدیر", show_alert=True); return
    await replace_with_page(ctx, cb, admin_home_page(ctx))


@router.callback_query(F.data == "conv:ask_db")
async def cb_ask_db(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    await state.set_state(S.waiting_database)
    await replace_with_page(ctx, cb, ask_db_page(ctx, cb.from_user.id))


@router.callback_query(F.data == "conv:mode")
async def cb_mode(cb: CallbackQuery, ctx: Ctx):
    register(ctx, cb.from_user)
    if ctx.cfg.user_db_path(cb.from_user.id) is None:
        await replace_with_page(ctx, cb, ask_db_page(ctx, cb.from_user.id)); return
    await replace_with_page(ctx, cb, mode_page(ctx, cb.from_user.id))


@router.callback_query(F.data == "conv:del_db")
async def cb_del_db(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    dbdir, _, _ = user_paths(ctx, cb.from_user.id)
    for old in dbdir.glob("*"):
        old.unlink(missing_ok=True)
    clean_user_files(ctx, cb.from_user.id)
    await state.set_state(S.waiting_database)
    await replace_with_page(ctx, cb, ask_db_page(ctx, cb.from_user.id))


@router.callback_query(F.data == "conv:single")
async def cb_single(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    await state.set_state(S.waiting_single)
    ui = ctx.ui
    body = ui.heading("تبدیل تک‌فایل", emoji="file")
    body += ui.para("یک فایل <code>.spot</code> بفرست تا با حالت سریع تبدیل و MP4 تحویل داده بشه.")
    await replace_with_page(ctx, cb, ui.page(body, "<b>تک‌فایل</b>\nیک فایل .spot بفرست.",
        [RichButton("انصراف", "menu:home", style="danger", emoji="back")]))


@router.callback_query(F.data == "conv:multi")
async def cb_multi(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    clean_user_files(ctx, cb.from_user.id)
    await state.set_state(S.collecting)
    await state.update_data(files=[])
    await replace_with_page(ctx, cb, collecting_page(ctx, 0))


@router.callback_query(F.data == "conv:end")
async def cb_end(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    await cb.answer()
    if cb.message is not None:
        try: await cb.message.delete()
        except Exception: pass
    chat_id = cb.message.chat.id if cb.message else cb.from_user.id
    await finish_batch(ctx, chat_id, cb.from_user.id, state)


@router.callback_query(F.data == "conv:cancel")
async def cb_cancel(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    ctx.converter.cancel(cb.from_user.id)
    clean_user_files(ctx, cb.from_user.id)
    await state.clear()
    await replace_with_page(ctx, cb, home_page(ctx, cb.from_user.id, has_db=ctx.cfg.user_db_path(cb.from_user.id) is not None))


# ---------------------------------------------------------------------------
# admin callbacks
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("admin:users:"))
async def cb_admin_users(cb: CallbackQuery, ctx: Ctx):
    register(ctx, cb.from_user)
    if not ctx.is_admin(cb.from_user.id):
        await cb.answer("فقط مدیر", show_alert=True); return
    page_no = int(cb.data.rsplit(":", 1)[-1])
    await replace_with_page(ctx, cb, admin_users_page(ctx, page_no))


@router.callback_query(F.data == "admin:maint")
async def cb_admin_maint(cb: CallbackQuery, ctx: Ctx):
    register(ctx, cb.from_user)
    if not ctx.is_admin(cb.from_user.id):
        await cb.answer("فقط مدیر", show_alert=True); return
    ctx.db.set_setting("maintenance", None if ctx.maintenance() else "1")
    await replace_with_page(ctx, cb, admin_home_page(ctx))


@router.callback_query(F.data == "admin:clean")
async def cb_admin_clean(cb: CallbackQuery, ctx: Ctx):
    register(ctx, cb.from_user)
    if not ctx.is_admin(cb.from_user.id):
        await cb.answer("فقط مدیر", show_alert=True); return
    users_root = ctx.cfg.data_dir / "users"
    if users_root.exists():
        for user_dir in users_root.iterdir():
            for sub in ("in", "out"):
                d = user_dir / sub
                if d.exists():
                    shutil.rmtree(d, ignore_errors=True)
                    d.mkdir(parents=True, exist_ok=True)
    await cb.answer("فایل‌های موقت پاک شدند", show_alert=True)
    await replace_with_page(ctx, cb, admin_home_page(ctx))


@router.callback_query(F.data == "admin:broadcast")
async def cb_admin_broadcast(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    if not ctx.is_admin(cb.from_user.id):
        await cb.answer("فقط مدیر", show_alert=True); return
    await state.set_state(S.admin_broadcast)
    ui = ctx.ui
    body = ui.heading("پیام همگانی", emoji="broadcast")
    body += ui.para("متن پیام رو بفرست؛ برای همه کاربران ثبت‌شده ارسال می‌شه.")
    await replace_with_page(ctx, cb, ui.page(body, "<b>پیام همگانی</b>\nمتن پیام رو بفرست.",
        [RichButton("انصراف", "menu:admin", style="danger", emoji="back")]))


@router.callback_query(F.data == "admin:bc:send")
async def cb_admin_bc_send(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    if not ctx.is_admin(cb.from_user.id):
        await cb.answer("فقط مدیر", show_alert=True); return
    data = await state.get_data()
    text = data.get("broadcast_text") or ""
    await state.clear()
    sent = failed = 0
    for uid in ctx.db.all_user_ids():
        try:
            await ctx.bot.send_message(uid, text, parse_mode=None)
            sent += 1
        except Exception:
            failed += 1
    ui = ctx.ui
    body = ui.heading("ارسال همگانی انجام شد", emoji="broadcast")
    body += ui.table(["نتیجه", "تعداد"], [["ارسال شد", str(sent)], ["ناموفق/بلاک", str(failed)]])
    await replace_with_page(ctx, cb, ui.page(body, f"<b>ارسال همگانی</b>\nارسال شد: {sent}\nناموفق: {failed}",
        [RichButton("پنل مدیریت", "menu:admin", style="link", emoji="admin")]))


@router.message(S.admin_broadcast, F.text)
async def got_broadcast(message: Message, state: FSMContext, ctx: Ctx):
    if not ctx.is_admin(message.from_user.id):
        return
    await state.update_data(broadcast_text=message.text)
    ui = ctx.ui
    body = ui.heading("پیش‌نمایش پیام همگانی", emoji="broadcast")
    body += ui.quote(message.text)
    body += ui.para("ارسال بشه؟")
    await send_page_to_message(ctx, message, ui.page(body, "<b>پیش‌نمایش پیام همگانی</b>\nارسال بشه؟",
        [RichButton("ارسال", "admin:bc:send", style="success", emoji="send"),
         RichButton("انصراف", "menu:admin", style="danger", emoji="back")]))


@router.callback_query(F.data == "admin:emoji")
async def cb_admin_emoji(cb: CallbackQuery, ctx: Ctx):
    register(ctx, cb.from_user)
    if not ctx.is_admin(cb.from_user.id):
        await cb.answer("فقط مدیر", show_alert=True); return
    await replace_with_page(ctx, cb, admin_emoji_page(ctx))


@router.callback_query(F.data.startswith("admin:setemoji:"))
async def cb_admin_setemoji(cb: CallbackQuery, state: FSMContext, ctx: Ctx):
    register(ctx, cb.from_user)
    if not ctx.is_admin(cb.from_user.id):
        await cb.answer("فقط مدیر", show_alert=True); return
    name = cb.data.rsplit(":", 1)[-1]
    if name not in EMOJI_FALLBACKS:
        await cb.answer("نام ایموجی معتبر نیست", show_alert=True); return
    await state.set_state(S.admin_emoji)
    await state.update_data(emoji_name=name)
    await cb.answer()
    if cb.message is not None:
        await ctx.bot.send_message(
            cb.message.chat.id,
            f"برای «{name}» یک استیکر کاستوم بفرست یا آیدی عددی custom_emoji_id رو بنویس:",
        )


@router.message(S.admin_emoji, F.sticker)
async def got_emoji_sticker(message: Message, state: FSMContext, ctx: Ctx):
    if not ctx.is_admin(message.from_user.id):
        return
    data = await state.get_data()
    name = data.get("emoji_name")
    emoji_id = getattr(message.sticker, "custom_emoji_id", None) if message.sticker else None
    if not name or not emoji_id:
        await message.answer("این استیکر custom_emoji_id نداره. یک استیکر ایموجی پرمیوم بفرست.")
        return
    ctx.ui.e.set(name, str(emoji_id))
    ctx.db.set_setting(f"emoji_{name}", str(emoji_id))
    await state.clear()
    await message.answer(f"✅ ایموجی «{name}» ست شد: <code>{emoji_id}</code>", parse_mode="HTML")
    await send_page(ctx, message.chat.id, admin_emoji_page(ctx))


@router.message(S.admin_emoji, F.text)
async def got_emoji_text(message: Message, state: FSMContext, ctx: Ctx):
    if not ctx.is_admin(message.from_user.id):
        return
    data = await state.get_data()
    name = data.get("emoji_name")
    value = (message.text or "").strip()
    if not name:
        return
    if value.isdigit():
        ctx.ui.e.set(name, value)
        ctx.db.set_setting(f"emoji_{name}", value)
        await state.clear()
        await message.answer(f"✅ ایموجی «{name}» ست شد: <code>{value}</code>", parse_mode="HTML")
        await send_page(ctx, message.chat.id, admin_emoji_page(ctx))
    else:
        await message.answer("آیدی باید عددی باشه، یا یک استیکر کاستوم بفرست.")


@router.message(Command("setemoji"))
async def cmd_setemoji(message: Message, state: FSMContext, ctx: Ctx):
    register(ctx, message.from_user)
    if not ctx.is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) == 3 and parts[1] in EMOJI_FALLBACKS and parts[2].isdigit():
        ctx.ui.e.set(parts[1], parts[2])
        ctx.db.set_setting(f"emoji_{parts[1]}", parts[2])
        await message.answer(f"✅ ایموجی «{parts[1]}» ست شد.")
    else:
        await message.answer("استفاده: /setemoji <نام> <custom_emoji_id>\nنام‌ها: " + ", ".join(EMOJI_FALLBACKS))
