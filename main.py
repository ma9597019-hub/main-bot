import os
import logging
import re
import random
import shutil
import subprocess
import zipfile
import asyncio
import time
import functools
from pathlib import Path

try:
    import py7zr
    PY7ZR_OK = True
except ImportError:
    PY7ZR_OK = False

try:
    import rarfile
    RARFILE_OK = True
except ImportError:
    RARFILE_OK = False

try:
    import uvloop
    uvloop.install()
except ImportError:
    pass

try:
    loop = asyncio.get_running_loop()
except RuntimeError:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

import enum
import re
from dotenv import load_dotenv

# تشخيص آمن لطرق إرسال رموز Telegram؛ لا نسجل رقم الهاتف أو الكود أو phone_code_hash.
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
login_logger = logging.getLogger("telegram_login")


def _sent_code_type_name(value):
    """
    يرجّع اسم نوع الإرسال بصيغة موحّدة (APP / SMS / CALL / FLASH_CALL ...).

    السبب الجذري للمشكلة: في Pyrogram 2.x الحقلين `SentCode.type` و`SentCode.next_type`
    هما enum (pyrogram.enums.SentCodeType / NextCodeType) وليسا كائنات TL خام،
    فالكود القديم كان يقرأ اسم الكلاس ("SentCodeType") ويبحث عن `.ID` غير الموجود في الـ enum،
    فيفشل التعرف دائماً حتى لو كان Telegram أبلغ بوضوح أنه أرسل الكود داخل التطبيق.
    """
    if value is None:
        return None

    # الحالة الأساسية (Pyrogram 2.x / Kurigram): enum له .name
    if isinstance(value, enum.Enum):
        return str(value.name).upper()

    cls_name = type(value).__name__

    # كائنات TL الخام: SentCodeTypeApp / SentCodeTypeSms ... -> APP / SMS ...
    if cls_name.startswith("SentCodeType") and cls_name != "SentCodeType":
        tail = cls_name[len("SentCodeType"):]
        return re.sub(r"(?<!^)(?=[A-Z])", "_", tail).upper()

    # طابق constructor ID مع أنواع raw المعروفة إن كان الاسم عاماً.
    type_id = getattr(value, "ID", None)
    auth_types = getattr(raw.types, "auth", None)
    if auth_types is not None and type_id is not None:
        for candidate_name in dir(auth_types):
            if not candidate_name.startswith("SentCodeType") or candidate_name == "SentCodeType":
                continue
            candidate = getattr(auth_types, candidate_name, None)
            if getattr(candidate, "ID", object()) == type_id:
                tail = candidate_name[len("SentCodeType"):]
                return re.sub(r"(?<!^)(?=[A-Z])", "_", tail).upper()

    # لا نخمّن النوع؛ نعيد None ليظهر للمستخدم أنه غير معروف.
    return None


_SENT_CODE_LABELS = {
    "APP": "📱 داخل تطبيق Telegram (محادثة Telegram الرسمية على جهاز مسجّل) — وليس SMS",
    "SMS": "💬 رسالة SMS",
    "CALL": "📞 مكالمة صوتية",
    "FLASH_CALL": "📞 مكالمة فائتة للتحقق",
    "MISSED_CALL": "📞 مكالمة فائتة للتحقق",
    "FRAGMENT_SMS": "💬 رسالة تحقق عبر Fragment",
    "FIREBASE_SMS": "💬 رسالة SMS عبر Firebase",
    "SMS_WORD": "💬 رسالة SMS تحتوي كلمة تحقق",
    "SMS_PHRASE": "💬 رسالة SMS تحتوي عبارة تحقق",
    "EMAIL_CODE": "✉️ رسالة على البريد الإلكتروني المرتبط بالحساب",
    "SETUP_EMAIL_REQUIRED": "✉️ Telegram يطلب ربط بريد إلكتروني أولاً",
}

_UNKNOWN_DELIVERY_LABEL = "لم يحدد Telegram طريقة الإرسال بشكل يمكن التعرف عليه"


def _sent_code_type_label(value):
    name = _sent_code_type_name(value)
    return name, _SENT_CODE_LABELS.get(name, _UNKNOWN_DELIVERY_LABEL)


def _log_sent_code_result(stage, sent_code):
    code_type = getattr(sent_code, "type", None)
    next_type = getattr(sent_code, "next_type", None)
    name, _ = _sent_code_type_label(code_type)
    next_name = _sent_code_type_name(next_type)
    # نسجل نوع الإرسال فقط؛ لا نسجل SentCode كاملاً لأنه يحتوي phone_code_hash.
    try:
        type_details = repr(code_type)[:200]
    except Exception:
        type_details = "<unavailable>"
    login_logger.info(
        "%s accepted by Telegram; delivery_type=%s; next_type=%s; timeout=%s; type_repr=%s; type_class=%s",
        stage, name or "unknown", next_name or "none",
        getattr(sent_code, "timeout", None), type_details, type(code_type).__name__
    )
    return name, next_name


def _next_type_label(next_name):
    """نص عرض للطريقة التالية؛ بدون اختراع خيار غير موجود."""
    if not next_name:
        return "لا توجد طريقة إرسال أخرى متاحة الآن"
    return _SENT_CODE_LABELS.get(next_name, next_name)


def _login_error_text(e):
    """رسالة عربية واضحة لأخطاء تسجيل الدخول، بالاعتماد على رمز RPC بدل نص الاستثناء."""
    rpc = str(getattr(e, "ID", "") or type(e).__name__)
    if isinstance(e, FloodWait) or rpc.startswith("FLOOD_WAIT"):
        secs = max(1, int(getattr(e, "value", 0) or 1))
        return f"⏳ Telegram طلب الانتظار {secs} ثانية قبل أي محاولة جديدة. لا تكرر الطلب."
    table = {
        "PHONE_NUMBER_INVALID": "❌ رقم الهاتف غير صحيح. اكتبه بالصيغة الدولية مثل `+201234567890`.",
        "PHONE_NUMBER_BANNED": "🚫 Telegram يقول إن هذا الرقم محظور.",
        "PHONE_NUMBER_FLOOD": "⏳ تم طلب أكواد كثيرة لهذا الرقم. انتظر عدة ساعات قبل المحاولة.",
        "PHONE_PASSWORD_FLOOD": "⏳ محاولات كثيرة لهذا الرقم. انتظر قبل المحاولة.",
        "PHONE_NUMBER_UNOCCUPIED": "❌ الرقم غير مسجّل في Telegram.",
        "API_ID_INVALID": "❌ API_ID أو API_HASH غير صحيح في إعدادات Railway.",
        "API_ID_PUBLISHED_FLOOD": "❌ هذا الـ API_ID محظور مؤقتاً. استخدم API_ID/API_HASH خاصين بك من my.telegram.org.",
        "AUTH_RESTART": "🔁 Telegram طلب إعادة العملية من البداية. اضغط تسجيل الدخول وحاول مرة واحدة.",
        "PHONE_CODE_EXPIRED": "⌛ الكود انتهت صلاحيته. اضغط تسجيل الدخول واطلب كوداً جديداً.",
        "PHONE_CODE_EMPTY": "⚠️ الكود فاضي. أرسله بصيغة `1-2-3-4-5`.",
        "PHONE_CODE_INVALID": "❌ الكود غير صحيح. أرسله مرة أخرى بصيغة `1-2-3-4-5`.",
    }
    return table.get(rpc)


from pyrogram import Client, filters, idle, raw
from pyrogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, BotCommand
)
from pyrogram.enums import ParseMode
from pyrogram.errors import (
    SessionPasswordNeeded, PhoneCodeInvalid, PhoneCodeExpired, PasswordHashInvalid,
    AuthKeyUnregistered, SessionRevoked, SessionExpired, UserDeactivated, FloodWait
)

# بث الملفات الكبيرة بالتوازي مع التحميل (مع رجوع تلقائي للطريقة المحلية عند الفشل).
try:
    from stream_relay import stream_relay, can_stream
    STREAM_RELAY_OK = True
except Exception as _stream_import_error:
    stream_relay = None
    STREAM_RELAY_OK = False
    print(f"⚠️ Stream Relay غير متاح؛ سيتم استخدام التحميل التقليدي: {_stream_import_error}")

try:
    import tgcrypto  # noqa: F401
    TGCRYPTO_OK = True
    print("✅ TgCrypto شغّال: التحميل والرفع بالسرعة الكاملة (10-50 MB/s+).")
except ImportError:
    TGCRYPTO_OK = False
    print("=" * 60)
    print("❌ TgCrypto غير مثبت!")
    print("   بدونه السرعة ~77-200 KB/s فقط!")
    print("   لتفعيل السرعة الكاملة شغّل:")
    print("   pip install tgcrypto")
    print("=" * 60)

ENV_PATH = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path=ENV_PATH)

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_ID = os.getenv("API_ID")
API_HASH = os.getenv("API_HASH")

if not all([BOT_TOKEN, API_ID, API_HASH]):
    print("❌ خطأ: يرجى إدخال BOT_TOKEN و API_ID و API_HASH داخل ملف .env")
    raise SystemExit

# عدد أجزاء التحميل المتوازي. يجب أن يكون حد النقل المتزامن في Pyrogram أكبر منه،
# وإلا كل الأجزاء تقف في طابور سيمافور واحد وتبقى السرعة بطيئة.
# 1 = التحميل المتوازي متوقف (تحميل عادي متسلسل). ارفعه من Railway Variables فقط لو أردت التجربة.
_DL_PARTS_ENV = max(1, int(os.getenv("PARALLEL_DL_PARTS", "1")))
_MAX_TX = max(4, _DL_PARTS_ENV + 1)
# FloodWait أقصر من هذه المدة (بالثواني) يتعامل معه Pyrogram تلقائياً بالنوم ثم إعادة نفس الطلب،
# فيكمل التحميل من نفس المكان. الافتراضي في Pyrogram هو 10 ثوانٍ فقط، فكان FloodWait مثل 14 ثانية
# يصل للكود ويُعاد تحميل الملف كله من الصفر (وهذا يضخّم زمن ملف 3 GB إلى ساعات).
SLEEP_THRESHOLD = int(os.getenv("TG_SLEEP_THRESHOLD", "300"))

# عيب في Pyrogram 2.0.x: عند إعادة المحاولة بعد TimeoutError/OSError، دالة Session.invoke تستدعي نفسها
# بدون تمرير sleep_threshold، فيرجع للقيمة الافتراضية (10 ث) ويصل FloodWait أقصر من 300 ث للكود.
# نرفع الافتراضي نفسه حتى تنتظر المكتبة وتكمل نفس الطلب بدل أن تفشل وتعيد الملف من الصفر.
try:
    from pyrogram.session import Session as _PySession
    _defaults = list(_PySession.invoke.__defaults__ or ())
    if _defaults:
        _defaults[-1] = SLEEP_THRESHOLD
        _PySession.invoke.__defaults__ = tuple(_defaults)
except Exception as _e:
    print(f"⚠️ لم يتم ضبط sleep_threshold الافتراضي في Pyrogram: {_e}")

bot = Client(
    "file_zip_bot",
    api_id=int(API_ID),
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workers=8,
    max_concurrent_transmissions=_MAX_TX,
    sleep_threshold=SLEEP_THRESHOLD
)

# Railway: mount a persistent Volume at /data and set DATA_DIR=/data.
# Temporary download/processing files remain in the container's temporary storage.
DATA_DIR = Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parent / "data"))).resolve()
TEMP_DIR = Path(os.getenv("TEMP_DIR", "/tmp/telegram_bot_temp")).resolve()
SESSIONS_DIR = DATA_DIR / "user_sessions"
TEMP_DIR.mkdir(parents=True, exist_ok=True)
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

# New user-account logins are paused by default while Telegram account freezes
# are investigated. Existing authorized sessions continue to work, including
# access to private channels the account is already allowed to view.
ALLOW_NEW_USER_LOGINS = os.getenv("ALLOW_NEW_USER_LOGINS", "1").strip().lower() in {"1", "true", "yes", "on"}

users = {}
user_clients = {}
active_tasks = {}

# حماية من تداخل العمليات على حساب المستخدم نفسه. لا تمنع القنوات الخاصة؛
# بل تضمن تنفيذ عملية ثقيلة واحدة في كل مرة لكل جلسة.
_user_operation_locks = {}
_login_last_attempt = {}
_resend_last_attempt = {}
LOGIN_COOLDOWN_SECONDS = 120
RESEND_COOLDOWN_SECONDS = 120

_user_queues = {}
_user_queue_workers = {}
MAX_QUEUED = 10

async def _queue_worker(user_id):
    """ينفذ طلبات المستخدم واحد ورا التاني."""
    queue = _user_queues[user_id]
    while not queue.empty():
        job, message = queue.get_nowait()
        try:
            async with _user_operation_locks.setdefault(user_id, asyncio.Lock()):
                await job()
        except asyncio.CancelledError:
            pass
        except Exception as error:
            logging.exception("queued job failed")
            try:
                await message.reply_text(f"❌ خطأ: `{error}`")
            except Exception:
                pass
    _user_queue_workers.pop(user_id, None)

def clear_user_queue(user_id):
    queue = _user_queues.get(user_id)
    count = 0
    while queue and not queue.empty():
        queue.get_nowait()
        count += 1
    return count

def serialize_user_operation(fn):
    @functools.wraps(fn)
    async def wrapper(client, message, *args, **kwargs):
        user_id = kwargs.get("user_id_override") or getattr(getattr(message, "from_user", None), "id", None)
        if user_id is None:
            return await fn(client, message, *args, **kwargs)
        queue = _user_queues.setdefault(user_id, asyncio.Queue())
        if queue.qsize() >= MAX_QUEUED:
            await message.reply_text(f"⚠️ الطابور ممتلئ ({MAX_QUEUED} طلبات). استنى لما يخلص بعضها.")
            return
        # احفظ اختيارات الطلب وقت إرساله، عشان طلب تاني ما يغيرهاش
        user = users.get(user_id, {})
        mode = user.get("mode", "zip")
        repack = user.pop("auto_repack_download", False)

        async def job():
            current = users.get(user_id)
            if current is not None:
                current["mode"] = mode
                current["auto_repack_download"] = repack
            await fn(client, message, *args, **kwargs)

        queue.put_nowait((job, message))
        worker = _user_queue_workers.get(user_id)
        if worker and not worker.done():
            await message.reply_text(f"🕐 اتضاف للطابور، ترتيبه: {queue.qsize()}")
        else:
            _user_queue_workers[user_id] = asyncio.create_task(_queue_worker(user_id))
    return wrapper

MAX_ZIP_SIZE_BYTES = 20 * 1024 * 1024 * 1024  # 20 GB للضغط
MAX_DOWNLOAD_SIZE_BYTES = 5 * 1024 * 1024 * 1024  # 5 GB للسحب المباشر
MAX_UPLOAD_PART_BYTES = 1900 * 1024 * 1024  # 1.9 GB الحد الأقصى لكل جزء مرفوع (أقل من حد تيليجرام 2000 MiB)
REPACK_MAX_PART_BYTES = 2_000_000_000  # حد أجزاء أرشيف فك الحماية: 2 GB بالضبط

def format_size(size):
    if size == 0:
        return "0 Bytes"
    units = ["Bytes", "KB", "MB", "GB"]
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    return f"{size:.2f} {units[index]}"

def _progress_card(title, current, total, speed=0.0, eta=0.0, unit="bytes", extra=""):
    """بطاقة تقدم بنفس شكل شريط الرفع: عنوان + شريط 20 خانة + نسبة + الحجم + السرعة والوقت المتبقي."""
    pct = min(100.0, current * 100 / total) if total > 0 else 0.0
    filled = int(pct / 5)
    bar = "🟩" * filled + "⬜" * (20 - filled)
    if unit == "bytes":
        amount = f"{format_size(current)} / {format_size(total)}"
        tail = f"🚀 `{format_size(speed)}/s` | ⏱ `{int(eta)}ث`"
    else:
        amount = f"{int(current)} / {int(total)} رسالة"
        tail = ""
    lines = [f"**{title}**", bar, f"`{pct:.0f}%`", f"`{amount}`"]
    if tail:
        lines.append(tail)
    if extra:
        lines.append(extra)
    return "\n".join(lines)

def get_media_size(msg):
    if not msg:
        return None
    for attr in (
        "document", "video", "audio", "voice", "photo",
        "animation", "video_note", "sticker"
    ):
        media = getattr(msg, attr, None)
        if media is not None:
            size = getattr(media, "file_size", None)
            if size:
                return size
    return None

def get_media_file_name(msg, fallback_index=1):
    if msg.document and msg.document.file_name:
        return msg.document.file_name
    if msg.video and msg.video.file_name:
        return msg.video.file_name
    if msg.audio and msg.audio.file_name:
        return msg.audio.file_name
    if msg.animation and msg.animation.file_name:
        return msg.animation.file_name
    if msg.photo:
        return f"photo_{fallback_index}.jpg"
    if msg.video_note:
        return f"video_note_{fallback_index}.mp4"
    if msg.sticker:
        ext = "webp"
        if getattr(msg.sticker, "is_animated", False):
            ext = "tgs"
        elif getattr(msg.sticker, "is_video", False):
            ext = "webm"
        return f"sticker_{fallback_index}.{ext}"
    return f"file_{fallback_index}"

def build_original_dest(folder, msg_id, file_name, counter=None):
    safe_name = Path(file_name).name or f"file_{msg_id}"
    sub_name = f"msg_{msg_id}" if counter is None else f"msg_{msg_id}_{counter}"
    return folder / sub_name / safe_name

class Progress:
    def __init__(self, message, task_id, title="جاري الرفع 🚀", file_name=""):
        self.message = message
        self.task_id = task_id
        self.title = title
        self.file_name = file_name  # اسم الملف للعرض
        self.start_time = time.time()
        self.last_update = 0
        self.finished = False
        self.samples = []
        self.loop = asyncio.get_running_loop()
        self.cancel_event = asyncio.Event()
        active_tasks[task_id] = self.cancel_event

    def _build_text(self, current, total):
        """بناء نص شريط التقدم — منفصل لإعادة الاستخدام."""
        percentage = current * 100 / total if total > 0 else 0
        now = time.time()
        elapsed = now - self.start_time
        self.samples.append((now, current))
        self.samples = [x for x in self.samples if now - x[0] <= 15]
        t0, c0 = self.samples[0]
        if now - t0 >= 2 and current > c0:
            speed = (current - c0) / (now - t0)
        else:
            speed = current / elapsed if elapsed > 0 else 0
        eta = (total - current) / speed if speed > 0 else 0

        filled = int(percentage / 5)
        bar = "🟩" * filled + "⬜" * (20 - filled)
        name_line = f"**{self.file_name}** — {self.title}" if self.file_name else f"**{self.title}**"

        slow_warn = ""
        if elapsed > 10 and speed < 500 * 1024 and not TGCRYPTO_OK:
            slow_warn = "\n\n⚠️ **السرعة بطيئة!** ثبّت TgCrypto:\n`pip install tgcrypto`"
        elif elapsed > 10 and speed < 500 * 1024:
            slow_warn = "\n\n⚠️ **السرعة بطيئة!** ضغط على سيرفرات تيليجرام."

        return (
            f"{name_line}\n"
            f"{bar}\n"
            f"`{percentage:.0f}%`\n"
            f"`{format_size(current)} / {format_size(total)}`\n"
            f"🚀 `{format_size(speed)}/s` | 🕐 `{int(eta)}ث`"
            f"{slow_warn}"
        )

    # ── Pyrogram يستدعي progress كـ coroutine (async) ──────────────
    async def __call__(self, current, total):
        if self.cancel_event.is_set():
            raise asyncio.CancelledError("تم إلغاء العملية بواسطة المستخدم.")

        now = time.time()
        if now - self.last_update < 2.5 and current != total:
            return
        self.last_update = now

        text = self._build_text(current, total)
        cancel_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("إلغاء العملية ❌", callback_data=f"cancel_{self.task_id}")]
        ])
        await self.safe_edit(text, cancel_markup)

    def sync_call(self, current, total):
        """للاستخدام من سياق sync (مثل ffmpeg progress) — يبعت للـ loop."""
        if self.cancel_event.is_set():
            raise asyncio.CancelledError("تم إلغاء العملية بواسطة المستخدم.")
        now = time.time()
        if now - self.last_update < 2.5 and current != total:
            return
        self.last_update = now
        text = self._build_text(current, total)
        cancel_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("إلغاء العملية ❌", callback_data=f"cancel_{self.task_id}")]
        ])
        try:
            asyncio.run_coroutine_threadsafe(self.safe_edit(text, cancel_markup), self.loop)
        except Exception:
            pass

    async def safe_edit(self, text, markup):
        if self.finished:
            return
        try:
            await self.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass

    def cleanup(self):
        self.finished = True
        active_tasks.pop(self.task_id, None)

@bot.on_callback_query(filters.regex(r"^cancel_(.+)"))
async def cancel_callback(client, callback_query):
    task_id = callback_query.matches[0].group(1)
    event = active_tasks.get(task_id)
    if event:
        event.set()
        await callback_query.answer("⚠️ يتم الآن إلغاء العملية...", show_alert=True)
    else:
        await callback_query.answer("⚠️ لا توجد عملية نشطة للإلغاء.", show_alert=True)

def get_user_folder(user_id):
    folder = TEMP_DIR / str(user_id)
    folder.mkdir(parents=True, exist_ok=True)
    return folder

def get_user_total_size(files):
    return sum(Path(f).stat().st_size for f in files if Path(f).exists())

def _pending_keep_paths(user_id):
    """مسارات أرشيفات معلّقة (تنتظر كلمة مرور/اختيار) يجب ألا تُمسح تلقائياً."""
    u = users.get(user_id, {}) or {}
    keep = []
    for key in ("pending_multi_repack", "pending_archive"):
        item = u.get(key)
        if item and item.get("path"):
            keep.append(Path(item["path"]).resolve())
    pr = u.get("pending_repack")
    if pr:
        for k in ("dir", "source"):
            if pr.get(k):
                keep.append(Path(pr[k]).resolve())
    return keep

def clean_user_folder(user_id, keep_pending=True):
    folder = TEMP_DIR / str(user_id)
    if not folder.exists():
        return
    keep = _pending_keep_paths(user_id) if keep_pending else []
    if not keep:
        shutil.rmtree(folder)
        return
    for child in folder.iterdir():
        c = child.resolve()
        if any(k == c or c in k.parents for k in keep):
            continue  # يحتوي أرشيفاً معلّقاً بانتظار كلمة المرور
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)

TEXT_EXTS = {".txt", ".json", ".csv", ".html", ".xml", ".md", ".log", ".py"}

def create_zip(files, zip_path, password=None):
    used = set()
    if password:
        try:
            import pyzipper
        except ImportError:
            raise RuntimeError("دعم كلمة مرور ZIP يحتاج تثبيت pyzipper.")
        zip_file = pyzipper.AESZipFile(zip_path, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES)
        zip_file.setpassword(password.encode("utf-8"))
    else:
        zip_file = zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED)
    with zip_file:
        for file in files:
            file_p = Path(file)
            arcname = file_p.name
            i = 1
            while arcname in used:
                arcname = f"{file_p.stem}_{i}{file_p.suffix}"
                i += 1
            used.add(arcname)
            comp = zipfile.ZIP_DEFLATED if file_p.suffix.lower() in TEXT_EXTS else zipfile.ZIP_STORED
            zip_file.write(file_p, arcname=arcname, compress_type=comp)

def create_7z(files, out_path, password=None):
    """ضغط الملفات بصيغة 7z"""
    if not PY7ZR_OK:
        raise RuntimeError("مكتبة py7zr غير مثبتة. شغّل: pip install py7zr")
    out_path = Path(out_path)
    kw = {"password": password} if password else {}
    with py7zr.SevenZipFile(out_path, mode="w", **kw) as sz:
        for file in files:
            fp = Path(file)
            if fp.exists():
                sz.write(fp, arcname=fp.name)

def create_rar(files, out_path):
    """ضغط الملفات بصيغة RAR عن طريق rar CLI"""
    import subprocess
    out_path = Path(out_path)
    rar_bin = shutil.which("rar") or shutil.which("rar5")
    if not rar_bin:
        raise RuntimeError("برنامج rar غير مثبت على السيرفر. شغّل: apt install rar")
    cmd = [rar_bin, "a", "-ep", str(out_path)] + [str(Path(f)) for f in files if Path(f).exists()]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode not in (0, 1):  # 1 = warning قبول
        raise RuntimeError(f"rar فشل: {result.stderr.decode()[:200]}")

async def create_archive(files, out_path, fmt, password=None):
    """واجهة موحدة لإنشاء أرشيف بأي صيغة"""
    fmt = fmt.lower().lstrip(".")
    if fmt == "zip":
        await asyncio.to_thread(create_zip, files, out_path, password)
    elif fmt == "7z":
        await asyncio.to_thread(create_7z, files, out_path, password)
    elif fmt == "rar":
        if password:
            raise RuntimeError("إضافة كلمة مرور إلى RAR غير مفعّلة على هذا السيرفر؛ اختر ZIP أو 7z.")
        await asyncio.to_thread(create_rar, files, out_path)
    else:
        raise ValueError(f"صيغة غير مدعومة: {fmt}")

def split_file_inplace(file_path, part_size=MAX_UPLOAD_PART_BYTES):
    """
    تقسيم ملف كبير مع حذف الملف الأصلي فور الانتهاء من قراءته
    لتوفير مساحة الديسك — أقصى استخدام = part_size واحد فقط زيادة.
    """
    file_path = Path(file_path)
    total_size = file_path.stat().st_size
    if total_size <= part_size:
        return [file_path]

    COPY_CHUNK = 32 * 1024 * 1024  # 32 MB per read
    parts = []
    part_num = 1

    with open(file_path, "rb") as src:
        while True:
            part_path = file_path.parent / f"{file_path.name}.{part_num:03d}"
            written = 0
            with open(part_path, "wb") as dst:
                while written < part_size:
                    chunk = src.read(min(COPY_CHUNK, part_size - written))
                    if not chunk:
                        break
                    dst.write(chunk)
                    written += len(chunk)
            if written == 0:
                part_path.unlink(missing_ok=True)
                break
            parts.append(part_path)
            print(f"   ✂️ جزء {part_num}: {part_path.name} ({written / 1024**3:.2f} GB)")
            part_num += 1

    # حذف الأصلي بعد اكتمال التقسيم
    file_path.unlink(missing_ok=True)
    print(f"   🗑️ حُذف الملف الأصلي لتحرير المساحة")
    return parts

def split_file(file_path, part_size=MAX_UPLOAD_PART_BYTES, progress=None):
    """تقسيم ملف كبير لأجزاء — بدون تحميل كل الجزء في الذاكرة. progress(done, total) اختياري."""
    file_path = Path(file_path)
    total_size = file_path.stat().st_size
    if total_size <= part_size:
        return [file_path]

    COPY_CHUNK = 32 * 1024 * 1024  # 32 MB في كل مرة قراءة
    parts = []
    split_done = 0
    with open(file_path, "rb") as f:
        part_num = 1
        while True:
            part_path = file_path.parent / f"{file_path.name}.{part_num:03d}"
            written = 0
            with open(part_path, "wb") as pf:
                while written < part_size:
                    to_read = min(COPY_CHUNK, part_size - written)
                    chunk = f.read(to_read)
                    if not chunk:
                        break
                    pf.write(chunk)
                    written += len(chunk)
                    split_done += len(chunk)
                    if progress:
                        progress(split_done, total_size)
            if written == 0:
                part_path.unlink(missing_ok=True)
                break
            parts.append(part_path)
            print(f"   ✂️ جزء {part_num}: {part_path.name} ({written / 1024**3:.2f} GB)")
            part_num += 1
    return parts

def get_session_file(user_id):
    return SESSIONS_DIR / f"user_{user_id}.session"

def delete_user_session(user_id):
    # امسح كل الملفات الممكنة للـ session
    patterns = [
        f"user_{user_id}.session",
        f"user_{user_id}.session-journal",
        f"{user_id}.session",
        f"{user_id}.session-journal",
        f"{user_id}.txt",
    ]
    for name in patterns:
        try:
            (SESSIONS_DIR / name).unlink(missing_ok=True)
        except Exception:
            pass
    # امسح أي ملف تاني بيحتوي على الـ user_id
    try:
        for f in SESSIONS_DIR.glob(f"*{user_id}*"):
            f.unlink(missing_ok=True)
    except Exception:
        pass

def is_user_logged_in(user_id):
    checks = [
        SESSIONS_DIR / f"user_{user_id}.session",
        SESSIONS_DIR / f"{user_id}.session",
        SESSIONS_DIR / f"{user_id}.txt",
    ]
    return any(p.exists() for p in checks)

async def warmup_user_client(cli):
    try:
        await asyncio.wait_for(cli.get_me(), timeout=10)
    except Exception:
        pass

def build_keyboard(user_id):
    user = users.get(user_id, {})
    mode = user.get("mode", "zip")
    logged = is_user_logged_in(user_id)
    file_count = len(user.get("files", []))
    files_badge = f" ({file_count})" if file_count > 0 else ""

    # ── أيقونة الوضع الحالي ──
    mode_icon   = "📦" if mode == "zip" else "⚡"
    mode_label  = "ZIP" if mode == "zip" else "مباشر"

    # ── زر تسجيل الدخول / الخروج ──
    login_btn = (
        InlineKeyboardButton("🔓 تسجيل الخروج", callback_data="logout")
        if logged else
        InlineKeyboardButton("🔐 تسجيل الدخول بحسابك", callback_data="login")
    )

    return InlineKeyboardMarkup([

        # ── قسم: السحب ──────────────────────────────
        [InlineKeyboardButton("━━━━  📥 السحب  ━━━━", callback_data="noop")],

        # سحب رسالة واحدة (مباشر أو ZIP حسب الوضع)
        [InlineKeyboardButton(f"{mode_icon} سحب رسالة واحدة ({mode_label})", callback_data="single_dl_help")],

        # سحب متعدد — مباشر
        [InlineKeyboardButton("⚡ سحب متعدد مباشر", callback_data="multi_direct_start")],

        # سحب متعدد — ثم ضغط (يختار الصيغة)
        [InlineKeyboardButton("🗜️ سحب متعدد ثم ضغط...", callback_data="multi_compress_pick")],
        [InlineKeyboardButton("🔓 سحب متعدد + فك حماية الأرشيف", callback_data="multi_repack_start")],
        [InlineKeyboardButton("🔓 سحب منفرد + فك حماية الأرشيف", callback_data="single_repack_start")],

        # ── قسم: الضغط / فك الضغط ───────────────────
        [InlineKeyboardButton("━━━━  🗜️ الضغط  ━━━━", callback_data="noop")],

        # صف الضغط: زر التنفيذ + اختيار الصيغة + تسمية
        [
            InlineKeyboardButton(f"🗜️ ضغط{files_badge} ({(user.get('compress_fmt') or 'ZIP').upper()})", callback_data="execute_action"),
            InlineKeyboardButton("🔀 تغيير الصيغة", callback_data="pick_compress_fmt"),
            InlineKeyboardButton("✏️ تسمية",        callback_data="rename_zip"),
        ],
        [InlineKeyboardButton("📂 فك ضغط (ZIP / RAR / 7z)",    callback_data="unzip_help")],
        [InlineKeyboardButton("🔓 فك الحماية وإعادة الضغط بدون باسورد", callback_data="repack_archive_help")],

        # ── قسم: الفيديو ────────────────────────────
        [InlineKeyboardButton("━━━━  🎬 الفيديو  ━━━━", callback_data="noop")],

        [InlineKeyboardButton("🎬 ضغط حجم فيديو",          callback_data="compress_video_btn")],
        [InlineKeyboardButton("🔄 تحويل ثم ضغط ملف", callback_data="convert_compress_btn")],
        [
            InlineKeyboardButton("🖼️ إضافة غلاف للفيديو",  callback_data="addthumb_btn"),
            InlineKeyboardButton("🗑️ إزالة غلاف الفيديو",  callback_data="removethumb_btn"),
        ],

        # ── قسم: الوضع الحالي ───────────────────────
        [InlineKeyboardButton("━━━━  ⚙️ الوضع  ━━━━", callback_data="noop")],

        [
            InlineKeyboardButton(("✅ " if mode == "direct" else "　") + "⚡ مباشر", callback_data="mode_direct"),
            InlineKeyboardButton(("✅ " if mode == "zip"    else "　") + "📦 ZIP",   callback_data="mode_zip"),
        ],

        # ── قسم: إدارة ──────────────────────────────
        [InlineKeyboardButton("━━━━  🛠️ إدارة  ━━━━", callback_data="noop")],

        [
            InlineKeyboardButton("🗑️ مسح الملفات",   callback_data="clear"),
            InlineKeyboardButton("🔄 بدء من جديد",   callback_data="restart"),
        ],
        [login_btn],
    ])

# ── اختيار صيغة الضغط (من الكيبورد الرئيسي) ─────────────
@bot.on_callback_query(filters.regex("^pick_compress_fmt$"))
async def pick_compress_fmt_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    current = users[user_id].get("compress_fmt") or "zip"
    await callback_query.answer()
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(("✅ " if current=="zip" else "") + "📦 ZIP", callback_data="set_fmt_zip"),
            InlineKeyboardButton(("✅ " if current=="rar" else "") + "📁 RAR", callback_data="set_fmt_rar"),
            InlineKeyboardButton(("✅ " if current=="7z"  else "") + "🗜️ 7z",  callback_data="set_fmt_7z"),
        ],
    ])
    await callback_query.message.reply_text(
        "🗜️ **اختر صيغة الضغط الافتراضية:**\n\n"
        "▪️ **ZIP** — متوافق مع كل الأجهزة\n"
        "▪️ **RAR** — ضغط أقوى (يحتاج WinRAR)\n"
        "▪️ **7z**  — أعلى نسبة ضغط",
        reply_markup=keyboard
    )

@bot.on_callback_query(filters.regex(r"^set_fmt_(zip|rar|7z)$"))
async def set_fmt_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    fmt = callback_query.matches[0].group(1)
    users[user_id]["compress_fmt"] = fmt
    fmt_label = {"zip": "📦 ZIP", "rar": "📁 RAR", "7z": "🗜️ 7z"}[fmt]
    await callback_query.answer(f"✅ تم اختيار {fmt_label}", show_alert=True)
    try:
        await callback_query.message.edit_reply_markup(reply_markup=build_keyboard(user_id))
    except Exception:
        pass

# ── زر وهمي للفواصل ───────────────────────────────────────
@bot.on_callback_query(filters.regex("^noop$"))
async def noop_callback(client, callback_query):
    await callback_query.answer()   # لا شيء — مجرد فاصل عنوان

# ── سحب رسالة واحدة (تعليمات) ───────────────────────────
@bot.on_callback_query(filters.regex("^single_dl_help$"))
async def single_dl_help_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    mode = users[user_id].get("mode", "zip")
    await callback_query.answer()
    await callback_query.message.reply_text(
        f"📥 **سحب رسالة واحدة — وضع {'📦 ZIP' if mode == 'zip' else '⚡ مباشر'}**\n\n"
        "فقط أرسل رابط الرسالة مباشرة:\n"
        "`https://t.me/channel/123`\n\n"
        "أو رابط قناة خاصة:\n"
        "`https://t.me/c/1234567890/123`\n\n"
        f"{'📦 الملف سيُضاف لقائمة الضغط — اضغط «تنفيذ الضغط» بعدها.' if mode == 'zip' else '⚡ سيُرسل لك مباشرة في الشات.'}"
    )

# ── سحب رسالة واحدة + فك حماية الأرشيف ───────────────────
@bot.on_callback_query(filters.regex(r"^single_repack_start$"))
async def single_repack_start_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    users[user_id]["state"] = "waiting_single_repack"
    users[user_id]["mode"] = "zip"
    users[user_id]["auto_repack_download"] = True
    await callback_query.answer()
    await callback_query.message.reply_text(
        "🔓 **السحب المنفرد + فك حماية الأرشيف**\n\n"
        "أرسل رابط رسالة واحدة تحتوي على ملف ZIP أو RAR أو 7z.\n"
        "سيتم تنزيل الأرشيف، وطلب كلمة المرور إذا كان محمياً، ثم فكّه وإعادة ضغط محتوياته في ZIP بدون كلمة مرور وإرساله لك.\\n\\n"
        "❌ للإلغاء: /cancel"
    )

# ── سحب متعدد مباشر ──────────────────────────────────────
@bot.on_callback_query(filters.regex("^multi_direct_start$"))
async def multi_direct_start_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    users[user_id]["state"] = "waiting_multi"
    users[user_id]["mode"]  = "direct"
    await callback_query.answer()
    await callback_query.message.reply_text(
        "⚡ **السحب المتعدد المباشر**\n\n"
        "أرسل أول رابط وآخر رابط في رسالة واحدة:\n\n"
        "`https://t.me/channel/100`\n"
        "`https://t.me/channel/200`\n\n"
        "الرسائل ستُرسل في الشات مباشرة بدون ضغط.\n"
        "❌ للإلغاء: /cancel"
    )

# ── سحب متعدد ثم ضغط — اختيار الصيغة ───────────────────
@bot.on_callback_query(filters.regex("^multi_repack_start$"))
async def multi_repack_start_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    users[user_id]["state"] = "waiting_multi_repack"
    users[user_id]["mode"] = "zip"
    users[user_id]["auto_repack_download"] = True
    await callback_query.answer()
    await callback_query.message.reply_text(
        "🔓 **السحب المتعدد + فك حماية الأرشيف**\n\n"
        "أرسل رابط أول رسالة ورابط آخر رسالة في نفس الرسالة.\n"
        "سيتم تنزيل الملفات، وإذا وُجد أرشيف ZIP/RAR/7z واحد فسيطلب كلمة مروره عند الحاجة، "
        "ثم يفكّه ويعيد ضغط محتوياته في ZIP بدون كلمة مرور ويرسله لك.\n\n"
        "⚠️ يجب أن يحتوي النطاق على أرشيف واحد فقط. للإلغاء أرسل /cancel."
    )

@bot.on_callback_query(filters.regex("^multi_compress_pick$"))
async def multi_compress_pick_callback(client, callback_query):
    await callback_query.answer()
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📦 ZIP",  callback_data="multi_compress_fmt_zip"),
            InlineKeyboardButton("📁 RAR",  callback_data="multi_compress_fmt_rar"),
            InlineKeyboardButton("🗜️ 7z",   callback_data="multi_compress_fmt_7z"),
        ],
        [InlineKeyboardButton("❌ إلغاء", callback_data="noop")],
    ])
    await callback_query.message.reply_text(
        "🗜️ **اختر صيغة الضغط:**\n\n"
        "▪️ **ZIP** — متوافق مع كل الأجهزة\n"
        "▪️ **RAR** — ضغط أقوى، يحتاج WinRAR\n"
        "▪️ **7z** — أعلى نسبة ضغط",
        reply_markup=keyboard
    )

@bot.on_callback_query(filters.regex(r"^multi_compress_fmt_(zip|rar|7z)$"))
async def multi_compress_fmt_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    fmt = callback_query.matches[0].group(1)
    users[user_id]["state"]        = "waiting_multi"
    users[user_id]["mode"]         = "zip"
    users[user_id]["compress_fmt"] = fmt          # الصيغة المختارة
    fmt_label = {"zip": "📦 ZIP", "rar": "📁 RAR", "7z": "🗜️ 7z"}[fmt]
    await callback_query.answer(f"تم اختيار {fmt_label}")
    await callback_query.message.reply_text(
        f"🗜️ **السحب المتعدد ثم الضغط {fmt_label}**\n\n"
        "أرسل أول رابط وآخر رابط في رسالة واحدة:\n\n"
        "`https://t.me/channel/100`\n"
        "`https://t.me/channel/200`\n\n"
        f"بعد اكتمال السحب اضغط **🗜️ تنفيذ الضغط** لاستلام الأرشيف بصيغة **{fmt.upper()}**.\n"
        "❌ للإلغاء: /cancel"
    )

# ── إضافة غلاف فيديو من الكيبورد ────────────────────────
@bot.on_callback_query(filters.regex("^addthumb_btn$"))
async def addthumb_btn_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    users[user_id]["state"]      = "waiting_thumb_video"
    users[user_id]["thumb_data"] = {}
    await callback_query.answer()
    await callback_query.message.reply_text(
        "🖼️ **إضافة صورة غلاف للفيديو**\n\n"
        "الخطوة **1 من 2**: أرسل الفيديو الذي تريد إضافة الغلاف له.\n\n"
        "❌ للإلغاء: /cancel"
    )

# ── إزالة غلاف فيديو من الكيبورد ────────────────────────
@bot.on_callback_query(filters.regex("^removethumb_btn$"))
async def removethumb_btn_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    users[user_id]["state"]      = "waiting_removethumb_video"
    users[user_id]["thumb_data"] = {}
    await callback_query.answer()
    await callback_query.message.reply_text(
        "🗑️ **إزالة صورة غلاف الفيديو**\n\n"
        "أرسل الفيديو الذي تريد إزالة صورة الغلاف منه.\n\n"
        "❌ للإلغاء: /cancel"
    )

async def get_user_client(user_id):
    session_file_path = SESSIONS_DIR / f"user_{user_id}"
    session_sqlite = Path(f"{session_file_path}.session")
    session_txt = SESSIONS_DIR / f"{user_id}.txt"

    if not session_sqlite.exists() and not session_txt.exists():
        return None

    if user_id in user_clients:
        cli = user_clients[user_id]
        try:
            if not cli.is_connected:
                await asyncio.wait_for(cli.connect(), timeout=15)
            return cli
        except asyncio.TimeoutError:
            user_clients.pop(user_id, None)
            try: await cli.disconnect()
            except Exception: pass
            # لا نحذف الـ session، فقط نعيد المحاولة من جديد أدناه
        except (AuthKeyUnregistered, SessionRevoked, SessionExpired, UserDeactivated):
            user_clients.pop(user_id, None)
            try: await cli.disconnect()
            except Exception: pass
            delete_user_session(user_id)
            return None

    # لو عنده Telethon session string - حوّله لـ Pyrogram
    if session_txt.exists() and not session_sqlite.exists():
        try:
            from telethon import TelegramClient as TelethonClient
            from telethon.sessions import StringSession
            session_string = session_txt.read_text().strip()
            tl = TelethonClient(StringSession(session_string), int(API_ID), API_HASH)
            await tl.connect()
            # احفظه كـ Pyrogram session
            await tl.session.save()
            # خزّن الـ Telethon client مباشرة كـ wrapper
            user_clients[user_id] = tl
            return tl
        except Exception:
            delete_user_session(user_id)
            return None

    cli = Client(
        name=str(session_file_path),
        api_id=int(API_ID),
        api_hash=API_HASH,
        workers=2,
        max_concurrent_transmissions=_MAX_TX,
        sleep_threshold=SLEEP_THRESHOLD
    )
    try:
        await asyncio.wait_for(cli.connect(), timeout=20)
        await asyncio.wait_for(cli.get_me(), timeout=15)
    except asyncio.TimeoutError:
        try: await cli.disconnect()
        except Exception: pass
        raise RuntimeError("⏱️ انتهت مهلة الاتصال بتيليجرام (timeout). حاول مجدداً.")
    except (AuthKeyUnregistered, SessionRevoked, SessionExpired, UserDeactivated):
        try: await cli.disconnect()
        except Exception: pass
        delete_user_session(user_id)
        return None
    except Exception:
        try: await cli.disconnect()
        except Exception: pass
        raise

    await warmup_user_client(cli)
    user_clients[user_id] = cli
    return cli

async def show_start_message(client, chat_id, first_name):
    if chat_id not in users:
        users[chat_id] = {"files": [], "zip_name": "files", "state": None, "auth": {}, "mode": "zip"}

    logged = is_user_logged_in(chat_id)
    status_text = "✅ **الحساب مسجل** (سحب القنوات الخاصة والمحمية متاح)." if logged else "⚠️ **غير مسجل** (سحب القنوات العامة فقط)."

    await client.send_message(
        chat_id=chat_id,
        text=(
            f"👋 أهلاً {first_name}\n\n"
            "🚀 **بوت للسحب والضغط مع دعم القنوات الخاصة التي يملك حسابك صلاحية الوصول إليها**.\n\n"
            f"🔐 **حالة الحساب:** {status_text}\n\n"
            "📁 أرسل روابط تلغرام، أو وجه رسالة من قناة خاصة، أو ملفات مباشرة.\n"
            "📂 فك ضغط: ZIP • RAR • 7z (مع دعم كلمة المرور)\n"
            "🚀 السحب المتعدد: بدل ما تبعت رابط رابط، ابعت أول رابط وآخر رابط."
        ),
        reply_markup=build_keyboard(chat_id)
    )

MENU_BUTTON_TEXT = "📋 القائمة"

def reply_menu_keyboard():
    return ReplyKeyboardMarkup([[KeyboardButton(MENU_BUTTON_TEXT)]], resize_keyboard=True)

def ensure_user(user_id):
    if user_id not in users:
        users[user_id] = {"files": [], "zip_name": "files", "state": None, "auth": {}, "mode": "zip", "compress_fmt": None}

@bot.on_message(filters.command("start") & filters.private)
async def start_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    # /start ينهي انتظار إدخال روابط العملية السابقة فقط، ولا يغيّر وضع السحب الذي اختاره المستخدم.
    users[user_id]["state"] = None
    await message.reply_text("👇 زر القائمة موجود تحت في أي وقت.", reply_markup=reply_menu_keyboard())
    await show_start_message(client, message.chat.id, message.from_user.first_name)

@bot.on_message((filters.command("menu") | filters.regex(f"^{MENU_BUTTON_TEXT}$")) & filters.private)
async def menu_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    # فتح القائمة لا يعيد وضع ZIP تلقائياً ولا يترك المستخدم عالقاً في خطوة قديمة.
    users[user_id]["state"] = None
    await show_start_message(client, message.chat.id, message.from_user.first_name)

@bot.on_message(filters.command("mode") & filters.private)
async def mode_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    new_mode = "direct" if users[user_id].get("mode", "zip") == "zip" else "zip"
    users[user_id]["mode"] = new_mode
    name = "سحب مباشر ⚡ (الرسائل تظهر في الشات)" if new_mode == "direct" else "ضغط ZIP 📦"
    await message.reply_text(f"⚙️ تم تغيير الوضع إلى: **{name}**", reply_markup=build_keyboard(user_id))

@bot.on_message(filters.command("clear") & filters.private)
async def clear_command(client, message):
    user_id = message.from_user.id
    clean_user_folder(user_id, keep_pending=False)
    ensure_user(user_id)
    for _k in ("pending_multi_repack", "pending_archive", "pending_repack"):
        users[user_id].pop(_k, None)
    users[user_id]["files"] = []
    await message.reply_text("🗑️ تم مسح الملفات.")

@bot.on_message(filters.command("login") & filters.private)
async def login_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    login_logger.info("login command received; user_id=%s; new_logins_enabled=%s",
                      user_id, ALLOW_NEW_USER_LOGINS)
    if not ALLOW_NEW_USER_LOGINS:
        await message.reply_text(
            "🔒 تسجيل الحسابات الجديدة متوقف مؤقتًا لحماية الحسابات أثناء مراجعة مشكلة تجميد تيليجرام.\n\n"
            "الجلسات المحفوظة مسبقًا تظل متاحة، بما فيها الوصول إلى القنوات الخاصة التي يملك الحساب صلاحية دخولها.\n"
            "لا ترسل كود التحقق أو كلمة مرور تيليجرام داخل البوت."
        )
        return
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📱 QR Code (الأسهل)", callback_data="login_qr")],
        [InlineKeyboardButton("📞 رقم الهاتف", callback_data="login_phone")],
    ])
    await message.reply_text(
        "🔐 **اختار طريقة تسجيل الدخول:**\n\n"
        "▪️ **QR Code** - امسح الكود من تليغرام على موبايلك (بدون SMS)\n"
        "▪️ **رقم الهاتف** - ادخل رقمك وكود التحقق",
        reply_markup=keyboard
    )

@bot.on_callback_query(filters.regex("^login_phone$"))
async def login_phone_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    login_logger.info("phone-login button selected; user_id=%s; new_logins_enabled=%s",
                      user_id, ALLOW_NEW_USER_LOGINS)
    if not ALLOW_NEW_USER_LOGINS:
        await callback_query.answer("تسجيل الدخول الجديد متوقف مؤقتًا للحماية.", show_alert=True)
        return
    users[user_id]["state"] = "waiting_phone"
    await callback_query.answer()
    await callback_query.message.reply_text("📱 **أرسل رقم هاتفك مع رمز الدولة** (مثال: `+201000000000`):")

@bot.on_callback_query(filters.regex("^login_qr$"))
async def login_qr_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    if not ALLOW_NEW_USER_LOGINS:
        await callback_query.answer("تسجيل الدخول الجديد متوقف مؤقتًا للحماية.", show_alert=True)
        return
    await callback_query.answer()
    status_msg = await callback_query.message.reply_text("⏳ جاري إنشاء QR Code...")

    # إنهاء أي client قديم
    old_cli = user_clients.pop(user_id, None)
    if old_cli:
        try: await old_cli.disconnect()
        except Exception: pass
    delete_user_session(user_id)

    try:
        from telethon import TelegramClient as TelethonClient
        from telethon.sessions import StringSession
        import qrcode as qr_lib
        import io

        tl_client = TelethonClient(StringSession(), int(API_ID), API_HASH)
        await tl_client.connect()

        qr_login = await tl_client.qr_login()

        def make_qr_image(url):
            qr_img = qr_lib.make(url)
            buf = io.BytesIO()
            qr_img.save(buf, format="PNG")
            buf.seek(0)
            return buf

        buf = make_qr_image(qr_login.url)
        await status_msg.delete()
        qr_msg = await client.send_photo(
            chat_id=user_id,
            photo=buf,
            caption=(
                "📱 **امسح الكود ده من تليغرام على موبايلك:**\n\n"
                "تليغرام ← Settings ← Devices ← Link Desktop Device\n\n"
                "⏳ الكود صالح لـ 30 ثانية"
            )
        )

        # انتظر مسح الـ QR
        logged_in = False
        for _ in range(4):  # جرب 4 مرات (كل مرة 30 ثانية)
            try:
                await asyncio.wait_for(qr_login.wait(), timeout=30)
                logged_in = True
                break
            except asyncio.TimeoutError:
                # جدّد الـ QR
                try:
                    await qr_login.recreate()
                    buf = make_qr_image(qr_login.url)
                    await qr_msg.delete()
                    qr_msg = await client.send_photo(
                        chat_id=user_id,
                        photo=buf,
                        caption=(
                            "🔄 **تم تجديد QR Code - امسحه من تليغرام:**\n\n"
                            "تليغرام ← Settings ← Devices ← Link Desktop Device\n\n"
                            "⏳ الكود صالح لـ 30 ثانية"
                        )
                    )
                except Exception:
                    break
            except Exception:
                break

        if logged_in:
            # احفظ الـ session كـ Pyrogram session
            session_string = tl_client.session.save()
            await tl_client.disconnect()

            # احفظ الـ session string في ملف
            session_txt = SESSIONS_DIR / f"{user_id}.txt"
            session_txt.write_text(session_string)

            await qr_msg.delete()
            await client.send_message(
                user_id,
                "✅ **تم تسجيل الدخول بنجاح!**",
                reply_markup=build_keyboard(user_id)
            )
        else:
            await tl_client.disconnect()
            await qr_msg.edit_caption("❌ انتهى وقت QR Code. ابعت /login تاني.")

    except Exception as e:
        await status_msg.edit_text(f"❌ خطأ: `{e}`")

@bot.on_message(filters.command("resend_sms") & filters.private)
async def resend_sms_command(client, message):
    user_id = message.from_user.id
    auth_data = users.get(user_id, {}).get("auth", {})
    user_cli = auth_data.get("client")
    sent_code_obj = auth_data.get("sent_code_obj")

    if not user_cli or not sent_code_obj or users.get(user_id, {}).get("state") != "waiting_code":
        await message.reply_text("⚠️ مفيش عملية تسجيل دخول جارية. ابدأ تسجيل الدخول من جديد.")
        return

    now = time.time()
    last_attempt = _resend_last_attempt.get(user_id, 0)
    remaining = RESEND_COOLDOWN_SECONDS - (now - last_attempt)
    if remaining > 0:
        await message.reply_text(f"⏳ انتظر {int(remaining) + 1} ثانية قبل طلب محاولة إرسال أخرى.")
        return

    if getattr(sent_code_obj, "next_type", None) is None:
        await message.reply_text(
            "ℹ️ Telegram لم يعرض طريقة إرسال أخرى لهذا الطلب، فلا يمكن إعادة الإرسال.\n"
            "تحقق من تطبيق Telegram على أجهزتك، أو ابدأ تسجيل الدخول من جديد بعد انتهاء مدة الانتظار."
        )
        return

    _resend_last_attempt[user_id] = now
    status_msg = await message.reply_text("⏳ جاري طلب طريقة إرسال أخرى من Telegram...")

    try:
        resent_code = await asyncio.wait_for(
            user_cli.resend_code(
                phone_number=auth_data["phone"],
                phone_code_hash=auth_data["phone_code_hash"]
            ),
            timeout=30
        )

        # Telegram قد يعيد phone_code_hash أو طريقة إرسال/محاولة تالية مختلفة.
        auth_data["sent_code_obj"] = resent_code
        auth_data["phone_code_hash"] = resent_code.phone_code_hash
        code_type, next_type = _log_sent_code_result("resend_code", resent_code)
        _, type_label = _sent_code_type_label(getattr(resent_code, "type", None))

        await status_msg.edit_text(
            "✅ Telegram قبل طلب إعادة إرسال الرمز.\n\n"
            f"▪️ **الطريقة الحالية:** {type_label}\n"
            f"▪️ **الطريقة التالية المتاحة:** {_next_type_label(next_type)}\n\n"
            "ملحوظة: قبول الطلب لا يضمن وصول الرمز؛ تحقق من الوسيلة المذكورة أعلاه."
        )
    except asyncio.TimeoutError:
        login_logger.warning("resend_code timed out for user_id=%s", user_id)
        await status_msg.edit_text("⏱️ Telegram لم يرد في الوقت المحدد. انتظر قليلًا قبل أي محاولة أخرى.")
    except FloodWait as e:
        wait_seconds = max(1, int(getattr(e, "value", 1)))
        login_logger.warning("resend_code FloodWait for user_id=%s; seconds=%s", user_id, wait_seconds)
        await status_msg.edit_text(f"⏳ Telegram طلب الانتظار {wait_seconds} ثانية. لا تطلب كودًا جديدًا قبل انتهاء المدة.")
    except Exception as e:
        login_logger.error("resend_code failed for user_id=%s; error_type=%s; rpc_id=%s", user_id, type(e).__name__, getattr(e, "ID", None))
        await status_msg.edit_text(
            _login_error_text(e)
            or f"❌ Telegram رفض إعادة الإرسال أو حدث خطأ: `{type(e).__name__}`.\n"
               "راجع سجل Railway لمعرفة تفاصيل الخطأ."
        )

@bot.on_message(filters.command("logout") & filters.private)
async def logout_command(client, message):
    user_id = message.from_user.id
    # قطع الاتصال وامسح الـ client
    cli = user_clients.pop(user_id, None)
    if cli:
        try:
            if cli.is_connected:
                await cli.disconnect()
        except Exception:
            pass
    # امسح كل ملفات الـ session
    delete_user_session(user_id)
    # تأكيد: هل لسه في ملفات؟
    still_logged = is_user_logged_in(user_id)
    if still_logged:
        # حاول تمسح يدوياً
        try:
            for f in SESSIONS_DIR.glob(f"*{user_id}*"):
                f.unlink(missing_ok=True)
        except Exception:
            pass
    await message.reply_text(
        "✅ تم تسجيل الخروج بنجاح." if not is_user_logged_in(user_id)
        else "⚠️ تم قطع الاتصال، لكن تعذر حذف ملف الجلسة. امسح مجلد `user_sessions` يدوياً.",
        reply_markup=build_keyboard(user_id)
    )

MULTI_USAGE = (
    "🚀 **السحب المتعدد**\n\n"
    "أرسل الرابطين (الأول والأخير) في رسالة واحدة:\n\n"
    "`https://t.me/channel/100`\n"
    "`https://t.me/channel/200`\n\n"
    "💡 تقدر كمان تكتب الأمر والروابط مع بعض:\n"
    "`/multi رابط1 رابط2`\n"
    "❌ للإلغاء: /cancel"
)

def parse_multi_args(text):
    links = re.findall(r"https?://t\.me/(?:c/\d+|[a-zA-Z0-9_]+)/\d+(?:/\d+)?", text)
    lowered = text.lower()
    mode = None
    if re.search(r"\bdirect\b", lowered):
        mode = "direct"
    elif re.search(r"\bzip\b", lowered):
        mode = "zip"
    return links, mode

@bot.on_message(filters.command("multi") & filters.private)
async def multi_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    links, mode = parse_multi_args(message.text or "")
    if len(links) >= 2:
        users[user_id]["state"] = None
        # لو المستخدم كتب /multi ... direct أو zip، احترم اختياره؛ وإلا استخدم الوضع المحدد من القائمة.
        if mode:
            users[user_id]["mode"] = mode
        await run_message_range_download(
            client, message, links[0], links[-1],
            force_mode=mode or users[user_id].get("mode", "zip")
        )
        return
    users[user_id]["state"] = "waiting_multi"
    await message.reply_text(MULTI_USAGE)

@bot.on_message(filters.command("cancel") & filters.private)
async def cancel_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    users[user_id]["state"] = None
    users[user_id].pop("thumb_data", None)
    cancelled = clear_user_queue(user_id)
    for task_id, event in list(active_tasks.items()):
        if task_id.startswith(f"{user_id}_"):
            event.set()
            cancelled += 1
    if cancelled:
        await message.reply_text("⚠️ يتم الآن إلغاء العمليات الجارية...")
    else:
        await message.reply_text("ℹ️ لا توجد عملية جارية للإلغاء.")

@bot.on_callback_query(filters.regex("^multi_scrape_help$"))
async def multi_scrape_help_callback(client, callback_query):
    await callback_query.answer()
    await callback_query.message.reply_text(
        "🚀 **السحب المتعدد**\n\n"
        "أرسل رسالتين في نفس الرسالة بهذا الشكل:\n\n"
        "🔗 الرابط الأول: https://t.me/channel/100\n"
        "🔗 الرابط الأخير: https://t.me/channel/200\n\n"
        "وسيتم سحب الرسائل من 100 إلى 200 بكامل محتواها.\n"
        "💡 أو استخدم الأمر: /multi"
    )

@bot.on_callback_query(filters.regex("^unzip_help$"))
async def unzip_help_callback(client, callback_query):
    await callback_query.answer()
    await callback_query.message.reply_text(
        "📂 **فك الضغط المتعدد الصيغ**\n\n"
        "✅ الصيغ المدعومة: `.zip` | `.rar` | `.7z`\n\n"
        "أرسل أي ملف مضغوط هنا، وبعد اكتمال التحميل:\n"
        "• **بدون باسورد:** يظهر لك زر 📂 فك الضغط مباشرة.\n"
        "• **بباسورد:** يطلب منك كلمة المرور تلقائياً، أرسلها وسيفك الضغط.\n\n"
        "🔑 يدعم أرشيفات مشفرة بكلمة مرور لجميع الصيغ."
    )

@bot.on_callback_query(filters.regex("^multi_execute_help$"))
async def multi_execute_help_callback(client, callback_query):
    await callback_query.answer()
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    users[user_id]["state"] = "waiting_multi_execute"
    await callback_query.message.reply_text(
        "🚀 **السحب المتعدد للتنفيذ**\n\n"
        "أرسل أول رابط وآخر رابط في رسالة واحدة:\n\n"
        "`https://t.me/channel/100`\n"
        "`https://t.me/channel/200`\n\n"
        "▪️ وضع **ZIP** ← يجمع الملفات ويضغطها ثم يرسل ZIP.\n"
        "▪️ وضع **مباشر** ← يرسل الرسائل مباشرة.\n\n"
        "الوضع الحالي: **{}**\n"
        "⚡ ابعت الروابط أو اضغط /cancel للإلغاء.".format(
            "📦 ZIP" if users[user_id].get("mode", "zip") == "zip" else "⚡ مباشر"
        )
    )

@bot.on_callback_query(filters.regex(r"^multi_exec_(zip|direct)_(.+)$"))
async def multi_exec_mode_callback(client, callback_query):
    """تأكيد تنفيذ السحب المتعدد بوضع محدد"""
    user_id = callback_query.from_user.id
    m = callback_query.matches[0]
    chosen_mode = m.group(1)
    import base64
    try:
        links_raw = base64.b64decode(m.group(2).encode()).decode()
        first_link, last_link = links_raw.split("|||")
    except Exception:
        await callback_query.answer("❌ خطأ في البيانات.", show_alert=True)
        return
    await callback_query.answer()
    users[user_id]["mode"] = chosen_mode
    await callback_query.message.edit_text(
        f"🚀 جاري السحب بوضع **{'📦 ZIP' if chosen_mode == 'zip' else '⚡ مباشر'}**..."
    )
    await run_message_range_download(
        client, callback_query.message, first_link, last_link,
        force_mode=chosen_mode, user_id_override=user_id
    )

@bot.on_callback_query(filters.regex("^toggle_mode$"))
async def toggle_mode_callback(client, callback_query):
    user_id = callback_query.from_user.id
    if user_id not in users:
        users[user_id] = {"files": [], "zip_name": "files", "state": None, "auth": {}, "mode": "zip"}
    current_mode = users[user_id].get("mode", "zip")
    users[user_id]["mode"] = "direct" if current_mode == "zip" else "zip"
    await callback_query.answer("تم تبديل الوضع")
    await callback_query.message.edit_reply_markup(reply_markup=build_keyboard(user_id))

@bot.on_callback_query(filters.regex("^mode_(direct|zip)$"))
async def set_mode_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    new_mode = callback_query.matches[0].group(1)
    users[user_id]["mode"] = new_mode
    if new_mode == "direct":
        await callback_query.answer("⚡ سحب مباشر: الرسائل تظهر في الشات")
    else:
        await callback_query.answer("📦 سحب ZIP: تتجمع الملفات وتتضغط")
    try:
        await callback_query.message.edit_reply_markup(reply_markup=build_keyboard(user_id))
    except Exception:
        pass

@bot.on_callback_query(filters.regex("^login$"))
async def login_start(client, callback_query):
    user_id = callback_query.from_user.id
    if user_id not in users:
        users[user_id] = {"files": [], "zip_name": "files", "state": None, "auth": {}, "mode": "zip"}
    await callback_query.answer()
    # إصلاح: نعرض اختيار طريقة الدخول بدل القفز لرقم الهاتف مباشرة
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📱 QR Code (الأسهل)", callback_data="login_qr")],
        [InlineKeyboardButton("📞 رقم الهاتف", callback_data="login_phone")],
    ])
    await callback_query.message.reply_text(
        "🔐 **اختار طريقة تسجيل الدخول:**\n\n"
        "▪️ **QR Code** - امسح الكود من تليغرام على موبايلك (بدون SMS)\n"
        "▪️ **رقم الهاتف** - ادخل رقمك وكود التحقق",
        reply_markup=keyboard
    )

@bot.on_callback_query(filters.regex("^logout$"))
async def logout_user(client, callback_query):
    user_id = callback_query.from_user.id
    if user_id in user_clients:
        try: await user_clients[user_id].disconnect()
        except Exception: pass
        del user_clients[user_id]
    delete_user_session(user_id)
    await callback_query.answer("✅ تم تسجيل الخروج.", show_alert=True)
    await show_start_message(client, user_id, callback_query.from_user.first_name)

@bot.on_message(filters.text & filters.private)
async def handle_text(client, message):
    user_id = message.from_user.id
    text = message.text.strip()
    if time.time() < users.get(user_id, {}).get("ignore_until", 0):
        return

    if user_id not in users:
        users[user_id] = {
            "files": [],
            "zip_name": "files",
            "state": None,
            "auth": {},
            "mode": "zip"
        }

    state = users[user_id].get("state")

    # ── ضغط الفيديو: قيمة CRF مخصصة ──
    if state == "waiting_compress_crf":
        if not text.isdigit() or not (0 <= int(text) <= 51):
            await message.reply_text("⚠️ أرسل رقم صحيح بين 0 و 51.")
            return
        crf = int(text)
        users[user_id]["cvideo_data"]["crf"]    = crf
        users[user_id]["cvideo_data"]["preset"] = "medium"
        users[user_id]["state"] = None
        status_msg = await message.reply_text(f"⬇️ جاري تحميل الفيديو... (CRF={crf})")
        await _do_video_compress(client, user_id, status_msg)
        return

    # ── ضغط الفيديو: استقبال رابط تيليجرام ──
    if state == "waiting_compress_video":
        tg_match = re.match(r"https?://t\.me/(?:c/(\d+)|([a-zA-Z0-9_]+))/(\d+)(?:/(\d+))?", text.strip())
        if tg_match:
            channel_c   = tg_match.group(1)
            channel_usr = tg_match.group(2)
            msg_id      = int(tg_match.group(4) or tg_match.group(3))
            parsed      = {"channel_c": channel_c, "username": channel_usr, "message_id": msg_id}
            status_msg  = await message.reply_text("🔎 جاري جلب الرسالة...")
            fetch_client, chat_target, error = await get_fetch_client_and_target(
                client, user_id, parsed, notify=lambda t: safe_edit_text(status_msg, t)
            )
            if error:
                await status_msg.edit_text(error)
                return
            tg_msg = await fetch_client.get_messages(chat_id=chat_target, message_ids=msg_id)
            if not tg_msg or getattr(tg_msg, "empty", False) or not has_media(tg_msg):
                await status_msg.edit_text("❌ لم أجد فيديو في هذا الرابط.")
                return
            # تحقق إنه فيديو
            is_video_msg = bool(tg_msg.video) or (
                tg_msg.document and
                tg_msg.document.mime_type and
                tg_msg.document.mime_type.startswith("video/")
            )
            if not is_video_msg:
                await status_msg.edit_text("❌ الرسالة لا تحتوي على فيديو.")
                return
            file_name = get_media_file_name(tg_msg, tg_msg.id)
            file_size = get_media_size(tg_msg) or 0
            users[user_id]["cvideo_data"] = {
                "source":       "link",
                "fetch_client": fetch_client,
                "tg_message":   tg_msg,
                "file_name":    file_name,
                "file_size":    file_size,
            }
            users[user_id]["state"] = "waiting_compress_quality"
            await status_msg.delete()
            await _ask_compress_quality(client, message, user_id, file_name, file_size)
            return
        else:
            await message.reply_text(
                "⚠️ أرسل رابط تيليجرام صحيح أو أرسل الفيديو مباشرة.\n"
                "❌ للإلغاء: /cancel"
            )
            return

    if state == "waiting_phone":
        phone = text.replace(" ", "")
        if not re.fullmatch(r"\+?[0-9\-()]{7,20}", phone):
            await message.reply_text("⚠️ اكتب رقم الهاتف بالصيغة الدولية، مثال: `+201234567890`")
            return
        login_logger.info("phone number received; user_id=%s; starting Telegram auth request",
                          user_id)
        now = time.time()
        last_attempt = _login_last_attempt.get(user_id, 0)
        remaining = LOGIN_COOLDOWN_SECONDS - (now - last_attempt)
        if remaining > 0:
            await message.reply_text(f"⏳ لحماية حسابك، انتظر {int(remaining) + 1} ثانية قبل طلب رمز جديد.")
            return
        _login_last_attempt[user_id] = now
        status_msg = await message.reply_text("⏳ جاري إرسال رمز التحقق...")

        old_cli = user_clients.pop(user_id, None)
        if old_cli:
            try: await old_cli.disconnect()
            except Exception: pass
        delete_user_session(user_id)

        session_file_path = str(SESSIONS_DIR / f"user_{user_id}")
        user_cli = Client(
            name=session_file_path,
            api_id=int(API_ID),
            api_hash=API_HASH,
            workers=2,
            max_concurrent_transmissions=_MAX_TX,
            sleep_threshold=SLEEP_THRESHOLD,
            lang_code="ar",
        )

        try:
            login_logger.info("connecting user client; user_id=%s", user_id)
            await asyncio.wait_for(user_cli.connect(), timeout=20)
            login_logger.info("user client connected; requesting Telegram login code; user_id=%s",
                              user_id)
            sent_code = await asyncio.wait_for(user_cli.send_code(phone), timeout=30)

            login_logger.info("Telegram send_code returned successfully; user_id=%s", user_id)
            code_type, next_type = _log_sent_code_result("send_code", sent_code)
            _, type_msg = _sent_code_type_label(getattr(sent_code, "type", None))

            users[user_id]["auth"] = {
                "phone": phone,
                "phone_code_hash": sent_code.phone_code_hash,
                "client": user_cli,
                "sent_code_obj": sent_code,
            }
            users[user_id]["state"] = "waiting_code"

            # لا ندّعي وصول الرمز فعليًا؛ نعرض ما أبلغ به Telegram فقط.
            if code_type == "APP":
                where_txt = (
                    "افتح تطبيق Telegram على أي جهاز مسجّل عليه الحساب، وابحث عن محادثة **Telegram** الرسمية "
                    "(الإشعار قد يصل داخل التطبيق فقط). **لن يصلك SMS** بهذه الطريقة."
                )
            elif code_type in ("SMS", "FRAGMENT_SMS", "FIREBASE_SMS", "SMS_WORD", "SMS_PHRASE"):
                where_txt = "تحقق من رسائل SMS على الرقم الذي أدخلته (قد يتأخر دقائق)."
            elif code_type in ("CALL", "FLASH_CALL", "MISSED_CALL"):
                where_txt = "Telegram سيتصل بالرقم؛ انتبه للمكالمة."
            elif code_type == "EMAIL_CODE":
                where_txt = "تحقق من بريدك الإلكتروني المرتبط بالحساب."
            else:
                where_txt = "تحقق من تطبيق Telegram على أجهزتك ثم من SMS. لم يحدد Telegram الوسيلة بوضوح."
            resend_hint = (
                "\nلو لم يصل: /resend_sms لطلب الطريقة التالية (مرة واحدة فقط وبعد الانتظار)."
                if next_type else ""
            )
            await status_msg.edit_text(
                "📨 Telegram قبل طلب إرسال رمز تسجيل الدخول.\n\n"
                f"▪️ **طريقة الإرسال التي أبلغ بها Telegram:** {type_msg}\n"
                f"▪️ **الطريقة التالية المتاحة:** {_next_type_label(next_type)}\n\n"
                f"{where_txt}\n\n"
                "أرسل الرمز بصيغة: `1-2-3-4-5` (بشرطات، حتى لا يلغيه Telegram عند مشاركته)."
                f"{resend_hint}"
            )
        except asyncio.TimeoutError:
            login_logger.warning("send_code timed out for user_id=%s", user_id)
            try: await user_cli.disconnect()
            except Exception: pass
            delete_user_session(user_id)
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            await status_msg.edit_text("⏱️ انتهت مهلة الاتصال بتيليجرام، حاول مجدداً.")
        except Exception as e:
            login_logger.error("send_code failed for user_id=%s; error_type=%s; rpc_id=%s", user_id, type(e).__name__, getattr(e, "ID", None))
            try: await user_cli.disconnect()
            except Exception: pass
            delete_user_session(user_id)
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            await status_msg.edit_text(
                _login_error_text(e)
                or f"❌ Telegram لم يقبل طلب إرسال الرمز: `{type(e).__name__}`.\n"
                   "راجع سجل Railway لمعرفة تفاصيل الخطأ، ولا تكرر الطلب بسرعة."
            )
        return

    if state == "waiting_code":
        login_logger.info("login code submitted to bot; user_id=%s", user_id)
        code = text.replace("-", "").replace(" ", "").strip()
        auth_data = users[user_id].get("auth", {})
        user_cli = auth_data.get("client")
        if not user_cli:
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            await message.reply_text("⚠️ انتهت الجلسة، اضغط تسجيل الدخول وابدأ من جديد.")
            return
        status_msg = await message.reply_text("⏳ جاري التحقق...")
        try:
            await asyncio.wait_for(user_cli.sign_in(
                phone_number=auth_data["phone"],
                phone_code_hash=auth_data["phone_code_hash"],
                phone_code=code
            ), timeout=30)
            await asyncio.wait_for(user_cli.get_me(), timeout=15)
            await user_cli.storage.save()
            await user_cli.disconnect()
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            user_clients.pop(user_id, None)
            await status_msg.edit_text("✅ تم تسجيل الدخول بنجاح!")
            await show_start_message(client, user_id, message.from_user.first_name)
        except SessionPasswordNeeded:
            users[user_id]["state"] = "waiting_password"
            await status_msg.edit_text("🔐 أرسل كلمة مرور التحقق بخطوتين:")
        except PhoneCodeInvalid:
            # كود خاطئ: نبقي الجلسة وphone_code_hash كما هما ونسمح بمحاولة أخرى.
            login_logger.warning("invalid login code; user_id=%s", user_id)
            await status_msg.edit_text(_login_error_text(PhoneCodeInvalid()) )
        except asyncio.TimeoutError:
            try: await user_cli.disconnect()
            except Exception: pass
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            await status_msg.edit_text("⏱️ انتهت المهلة، حاول مجدداً.")
        except Exception as e:
            login_logger.error("sign_in failed for user_id=%s; error_type=%s; rpc_id=%s", user_id, type(e).__name__, getattr(e, "ID", None))
            try: await user_cli.disconnect()
            except Exception: pass
            delete_user_session(user_id)
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            await status_msg.edit_text(
                (_login_error_text(e) or f"❌ خطأ: `{e}`") + "\n\nاضغط تسجيل الدخول وحاول من جديد."
            )
        return

    if state == "waiting_password":
        auth_data = users[user_id].get("auth", {})
        user_cli = auth_data.get("client")
        if not user_cli:
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            await message.reply_text("⚠️ انتهت الجلسة، اضغط تسجيل الدخول وابدأ من جديد.")
            return
        status_msg = await message.reply_text("⏳ جاري التحقق من كلمة المرور...")
        try:
            await asyncio.wait_for(user_cli.check_password(text), timeout=30)
            await asyncio.wait_for(user_cli.get_me(), timeout=15)
            await user_cli.storage.save()
            await user_cli.disconnect()
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            user_clients.pop(user_id, None)
            await status_msg.edit_text("✅ تم تسجيل الدخول بنجاح!")
            await show_start_message(client, user_id, message.from_user.first_name)
        except PasswordHashInvalid:
            await status_msg.edit_text("❌ كلمة المرور غير صحيحة، أرسلها مرة أخرى:")
        except asyncio.TimeoutError:
            try: await user_cli.disconnect()
            except Exception: pass
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            await status_msg.edit_text("⏱️ انتهت المهلة، حاول مجدداً.")
        except Exception as e:
            try: await user_cli.disconnect()
            except Exception: pass
            delete_user_session(user_id)
            users[user_id]["state"] = None
            users[user_id]["auth"] = {}
            await status_msg.edit_text(f"❌ خطأ: `{e}`\n\nاضغط تسجيل الدخول وحاول من جديد.")
        return

    # لو الحالة اتصفّرت (قائمة/إلغاء/إعادة تشغيل الواجهة) وفيه أرشيف ينتظر كلمة المرور، اعتبر النص كلمة المرور.
    if state is None and text and not text.startswith("/") and "t.me/" not in text:
        _pm = users[user_id].get("pending_multi_repack")
        _pa = users[user_id].get("pending_archive")
        if _pm and Path(_pm.get("path", "")).is_file():
            state = "waiting_multi_repack_password"
        elif _pa and Path(_pa.get("path", "")).is_file():
            state = "waiting_archive_password"
        elif _pm or _pa:
            # كان فيه أرشيف ينتظر الباسورد لكن ملفه اختفى (غالباً إعادة تشغيل/نشر جديد على Railway).
            users[user_id].pop("pending_multi_repack", None)
            users[user_id].pop("pending_archive", None)
            await message.reply_text(
                "⚠️ الأرشيف اللي كان ينتظر كلمة المرور لم يعد موجوداً على السيرفر "
                "(غالباً البوت اتعمله إعادة تشغيل). ابدأ السحب من جديد.",
                reply_markup=build_keyboard(user_id))
            return
        elif users[user_id].get("auto_repack_download"):
            # التحميل لسه شغال: احتفظ بالباسورد واستخدمه أول ما يخلص بدل رفضه كأنه رابط غلط.
            users[user_id]["early_password"] = text
            await message.reply_text("🔐 استلمت كلمة المرور. هستخدمها تلقائياً أول ما التحميل يخلص.")
            return

    if state == "waiting_multi_repack_password":
        pending = users[user_id].get("pending_multi_repack")
        if not pending or not Path(pending.get("path", "")).is_file():
            users[user_id]["state"] = None
            users[user_id].pop("pending_multi_repack", None)
            await message.reply_text("⚠️ ملف الأرشيف غير موجود. ابدأ العملية من جديد.", reply_markup=build_keyboard(user_id))
            return
        users[user_id]["state"] = None
        await finish_multi_repack(client, user_id, pending["path"], pending["ext"], text.strip(), message)
        return

    if state == "waiting_archive_password":
        password = text.strip()
        arch_info = users[user_id].get("pending_archive")
        if not arch_info:
            users[user_id]["state"] = None
            await message.reply_text("⚠️ لا يوجد أرشيف معلّق. أرسل الملف من جديد.", reply_markup=build_keyboard(user_id))
            return
        archive_path = Path(arch_info["path"])
        if not archive_path.exists():
            users[user_id]["state"] = None
            users[user_id].pop("pending_archive", None)
            await message.reply_text("❌ الملف غير موجود. أرسله من جديد.", reply_markup=build_keyboard(user_id))
            return
        users[user_id]["state"] = None
        users[user_id].pop("pending_archive", None)
        status_msg = await message.reply_text("🔐 جاري فك الضغط بكلمة المرور...")
        await do_extract_and_send(client, user_id, archive_path, arch_info["ext"], status_msg,
                                  password=password, auto_finish=bool(arch_info.get("auto")))
        return

    if state == "waiting_for_name":
        new_name = text.replace(".zip", "")
        clean_name = "".join(c for c in new_name if c.isalnum() or c in (" ", "_", "-")).strip() or "files"
        users[user_id]["zip_name"] = clean_name
        users[user_id]["state"] = None
        await message.reply_text(f"✅ تم تغيير الاسم إلى: `{clean_name}.zip`", reply_markup=build_keyboard(user_id))
        return

    if state == "waiting_repack_name":
        data = users[user_id].get("pending_repack")
        if not data:
            users[user_id]["state"] = None
            await message.reply_text("⚠️ لا توجد عملية إعادة ضغط معلقة.")
            return
        clean = "".join(ch for ch in text.strip() if ch.isalnum() or ch in " _-").strip(" .")
        if not clean:
            await message.reply_text("⚠️ الاسم غير صالح. أرسل اسماً آخر بدون امتداد.")
            return
        data["name"] = clean[:100]
        users[user_id]["state"] = None
        await message.reply_text(f"✅ تم ضبط الاسم الجديد: `{clean}`")
        return

    if state == "waiting_repack_password":
        data = users[user_id].get("pending_repack")
        if not data:
            users[user_id]["state"] = None
            await message.reply_text("⚠️ لا توجد عملية إعادة ضغط معلقة.")
            return
        if data.get("fmt") == "rar":
            await message.reply_text("⚠️ كلمة المرور مدعومة حالياً مع ZIP و7z فقط. اختر ZIP أو 7z أولاً.")
            return
        data["password"] = text
        users[user_id]["state"] = None
        await message.reply_text("🔐 تم تعيين كلمة المرور. اضغط زر إنشاء وإرسال الأرشيف.")
        return

    if state == "waiting_single_repack":
        links, _requested_mode = parse_multi_args(text)
        if not links:
            await message.reply_text("⚠️ أرسل رابط رسالة واحدة صحيحاً تحتوي على أرشيف ZIP أو RAR أو 7z. أو /cancel للإلغاء.")
            return
        users[user_id]["state"] = None
        users[user_id]["auto_repack_download"] = True
        users[user_id]["mode"] = "zip"
        await run_message_range_download(client, message, links[0], links[0], force_mode="zip")
        return

    if state == "waiting_multi_repack":
        links, _requested_mode = parse_multi_args(text)
        if len(links) < 2:
            await message.reply_text("⚠️ أرسل رابطين: الأول والأخير في نفس الرسالة. أو /cancel للإلغاء.")
            return
        users[user_id]["state"] = None
        users[user_id]["auto_repack_download"] = True
        users[user_id]["mode"] = "zip"
        await run_message_range_download(client, message, links[0], links[-1], force_mode="zip")
        return

    if state == "waiting_multi":
        links, requested_mode = parse_multi_args(text)
        if len(links) >= 2:
            users[user_id]["state"] = None
            # الوضع الصريح داخل الرسالة له الأولوية، ثم اختيار المستخدم الحالي من أزرار القائمة.
            selected_mode = requested_mode or users[user_id].get("mode", "zip")
            users[user_id]["mode"] = selected_mode
            await run_message_range_download(
                client, message, links[0], links[-1], force_mode=selected_mode
            )
        else:
            await message.reply_text("⚠️ لازم رابطين (الأول والأخير) في نفس الرسالة. أو /cancel للإلغاء.")
        return

    if state == "waiting_multi_execute":
        links, requested_mode = parse_multi_args(text)
        if len(links) < 2:
            await message.reply_text("⚠️ لازم رابطين (الأول والأخير). أو /cancel للإلغاء.")
            return
        users[user_id]["state"] = None
        import base64
        links_encoded = base64.b64encode(f"{links[0]}|||{links[-1]}".encode()).decode()
        # لو الروابط طويلة جداً، اشتغل مباشرة بالوضع الحالي
        if len(links_encoded) > 50:
            cur_mode = requested_mode or users[user_id].get("mode", "zip")
            users[user_id]["mode"] = cur_mode
            await message.reply_text(
                f"🚀 جاري السحب بوضع **{'📦 ZIP' if cur_mode == 'zip' else '⚡ مباشر'}**..."
            )
            await run_message_range_download(
                client, message, links[0], links[-1], force_mode=cur_mode
            )
            return
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📦 ضغط ZIP", callback_data=f"multi_exec_zip_{links_encoded}"),
             InlineKeyboardButton("⚡ مباشر", callback_data=f"multi_exec_direct_{links_encoded}")],
            [InlineKeyboardButton("❌ إلغاء", callback_data="restart")]
        ])
        first_p = parse_telegram_link(links[0])
        last_p = parse_telegram_link(links[-1])
        count = abs((last_p["message_id"] if last_p else 0) - (first_p["message_id"] if first_p else 0)) + 1
        await message.reply_text(
            f"✅ تم استلام الروابط\n"
            f"📬 عدد الرسائل المتوقع: **{count}**\n\n"
            f"اختار وضع التنفيذ:",
            reply_markup=keyboard
        )
        return

    links = re.findall(r"https?://t\.me/(?:c/\d+|[a-zA-Z0-9_]+)/\d+(?:/\d+)?", text)

    if len(links) >= 2:
        await run_message_range_download(client, message, links[0], links[-1])
        return

    tg_match = re.match(r"https?://t\.me/(?:c/(\d+)|([a-zA-Z0-9_]+))/(\d+)(?:/(\d+))?", text)
    if tg_match:
        real_message_id = tg_match.group(4) or tg_match.group(3)
        await run_single_download(client, message, tg_match.group(1), tg_match.group(2), int(real_message_id))
        return

    await message.reply_text(
        "⚠️ أرسل رابط Telegram صحيح.\n\n"
        "لسحب عدة رسائل مرة واحدة أرسل:\n"
        "🔗 الرابط الأول\n"
        "🔗 الرابط الأخير"
    )

def parse_telegram_link(link):
    match = re.match(r"https?://t\.me/(?:c/(\d+)|([a-zA-Z0-9_]+))/(\d+)(?:/(\d+))?", link.strip())
    if not match:
        return None
    channel_c, username, first_num, second_num = match.groups()
    message_id = second_num or first_num
    return {"channel_c": channel_c, "username": username, "message_id": int(message_id)}

async def resolve_private_chat_id(fetch_client, raw_channel_id, notify=None):
    target_id = int(f"-100{raw_channel_id}")
    try:
        chat = await fetch_client.get_chat(target_id)
        if chat and chat.id:
            return chat.id, None
    except Exception:
        pass
    if notify:
        await notify("🔎 جاري البحث عن القناة في محادثات حسابك (أول مرة بس، ممكن ياخد وقت)...")
    try:
        async for dialog in fetch_client.get_dialogs():
            chat = dialog.chat
            if chat and chat.id == target_id:
                return chat.id, None
    except (AuthKeyUnregistered, SessionRevoked, SessionExpired, UserDeactivated):
        return None, "⚠️ جلسة حسابك انتهت أو أُلغيت. اضغط تسجيل الخروج ثم سجّل الدخول من جديد."
    except Exception as error:
        return None, f"تعذر الوصول إلى قائمة المحادثات: {error}"
    return None, f"⚠️ لم أستطع الوصول إلى القناة الخاصة. التأكد أن الحساب عضو فيها. المعرف: `{target_id}`"

async def get_fetch_client_and_target(client, user_id, parsed, notify=None):
    has_session = is_user_logged_in(user_id)
    if notify and has_session and user_id not in user_clients:
        await notify("🔌 جاري الاتصال بحسابك...")
    if parsed["channel_c"]:
        user_cli = await get_user_client(user_id)
        if not user_cli:
            resolved_id, resolve_error = await resolve_private_chat_id(client, parsed["channel_c"], notify)
            if resolved_id: return client, resolved_id, None
            return None, None, "⚠️ الرابط لقناة خاصة أو محمية، ويجب تسجيل الدخول بحسابك أولاً لتجاوز الحماية."
        resolved_id, resolve_error = await resolve_private_chat_id(user_cli, parsed["channel_c"], notify)
        if not resolved_id: return None, None, resolve_error
        return user_cli, resolved_id, None
    user_cli = await get_user_client(user_id)
    return (user_cli if user_cli else client), parsed["username"], None

@serialize_user_operation
async def run_single_download(client, message, channel_c, channel_username, message_id):
    user_id = message.from_user.id
    mode = users.get(user_id, {}).get("mode", "zip")
    folder = get_user_folder(user_id)
    status_msg = await message.reply_text("🚀 جاري معالجة المحتوى...")

    try:
        parsed = {"channel_c": channel_c, "username": channel_username, "message_id": message_id}
        fetch_client, chat_target, error = await get_fetch_client_and_target(
            client, user_id, parsed, notify=lambda t: safe_edit_text(status_msg, t)
        )
        if error:
            await status_msg.edit_text(error)
            return

        if mode == "direct":
            sent = False
            last_copy_err = None
            if channel_username:
                try:
                    copied = await client.copy_message(
                        chat_id=user_id, from_chat_id=channel_username, message_id=message_id
                    )
                    if copied:
                        sent = True
                except Exception as e:
                    last_copy_err = e
                    sent = False

            if not sent:
                await status_msg.edit_text("⬇️ جاري التحميل والإرسال...")
                target_msg = await fetch_client.get_messages(chat_id=chat_target, message_ids=message_id)

                # debug: وضّح إيه اللي رجع بالظبط
                is_empty = getattr(target_msg, "empty", False)
                msg_id_got = getattr(target_msg, "id", None)
                client_name = "user_client" if fetch_client is not client else "bot_client"
                debug_txt = (
                    f"🔍 **Debug:**\n"
                    f"▪️ fetch_client: `{client_name}`\n"
                    f"▪️ chat_target: `{chat_target}`\n"
                    f"▪️ message_id: `{message_id}`\n"
                    f"▪️ msg returned id: `{msg_id_got}`\n"
                    f"▪️ empty flag: `{is_empty}`\n"
                    f"▪️ type: `{type(target_msg).__name__}`"
                )

                if not target_msg or is_empty:
                    err_detail = f"\n(`{last_copy_err}`)" if last_copy_err else ""
                    await status_msg.edit_text(
                        f"❌ لم نجد الرسالة أو تعذر الوصول إليها.{err_detail}\n\n{debug_txt}"
                    )
                    return

                result = await download_and_send(client, fetch_client, target_msg, user_id, folder, status_msg=status_msg)
                if result is not True:
                    await status_msg.edit_text(
                        "ℹ️ الرسالة دي فارغة أو من نوع خدمة/محتوى غير قابل لإعادة الإرسال، "
                        "فتيليجرام لم يسمح بنسخها. تم تخطيها بدون اعتبارها خطأ في السحب.",
                        reply_markup=build_keyboard(user_id)
                    )
                    return


            # حذف رسالة اللينك ورسالة الحالة بعد نجاح السحب
            try:
                await message.delete()
            except Exception:
                pass
            try:
                await status_msg.delete()
            except Exception:
                pass
            return

        if mode != "direct":
            target_msg = await fetch_client.get_messages(chat_id=chat_target, message_ids=message_id)
            if not target_msg:
                await status_msg.edit_text("❌ لم نجد الرسالة.")
                return

            text_content = target_msg.text or target_msg.caption or ""
            media_attr = None
            for attr in ("document", "video", "photo", "audio", "voice", "animation", "video_note", "sticker"):
                if getattr(target_msg, attr, None) is not None:
                    media_attr = attr
                    break

            if media_attr:
                file_name = get_media_file_name(target_msg, len(users[user_id]["files"]) + 1)
                dest_path = build_original_dest(folder, message_id, file_name, counter=int(time.time() * 1000))
                await status_msg.edit_text("⬇️ جاري التحميل لتجاوز حماية القناة...")
                task_id = f"{user_id}_single_{int(time.time())}"
                progress_dl = Progress(status_msg, task_id, title="جاري التحميل ⬇️", file_name=file_name)
                try:
                    await fast_download(fetch_client, target_msg, dest_path, progress=progress_dl)
                finally:
                    progress_dl.cleanup()
                users[user_id]["files"].append(str(dest_path))
            else:
                if text_content:
                    dest_path = build_original_dest(folder, message_id, f"message_{message_id}.txt", counter=int(time.time() * 1000))
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    dest_path.write_text(text_content, encoding="utf-8")
                    users[user_id]["files"].append(str(dest_path))

            total_size = get_user_total_size(users[user_id]["files"])
            await status_msg.edit_text(
                f"✅ تمت إضافة المحتوى للضغط\n📁 الملفات: {len(users[user_id]['files'])}\n📦 الحجم: {format_size(total_size)} / 20.00 GB",
                reply_markup=build_keyboard(user_id)
            )
            # حذف رسالة اللينك بعد نجاح السحب
            try:
                await message.delete()
            except Exception:
                pass

    except (AuthKeyUnregistered, SessionRevoked, SessionExpired, UserDeactivated):
        user_clients.pop(user_id, None)
        delete_user_session(user_id)
        await status_msg.edit_text("⚠️ جلسة حسابك انتهت، تم مسحها. سجّل الدخول من جديد.", reply_markup=build_keyboard(user_id))
    except Exception as error:
        await status_msg.edit_text(f"❌ خطأ: `{error}`")

# تحميل متوازي للملفات الكبيرة: عدة طلبات في نفس الوقت لنفس الملف (أسرع بكثير من التحميل المتسلسل).
# للتعطيل ضع PARALLEL_DL_PARTS=1 في متغيرات Railway، ولتخفيف الضغط قلّله إلى 2.
PARALLEL_PARTS = _DL_PARTS_ENV
PARALLEL_MIN_SIZE = int(os.getenv("PARALLEL_DL_MIN_MB", "8")) * 1024 * 1024
CHUNK_SIZE = 1024 * 1024               # حجم القطعة في Pyrogram stream_media (ثابت 1 MiB)
WRITE_BUFFER_BYTES = 8 * 1024 * 1024   # حجم المخزن المؤقت قبل الكتابة على الديسك لكل جزء
WORKER_START_DELAY = 0                 # بدون تأخير بين بدء الأجزاء

DL_STATE = {"flood_until": 0.0}


class _FloodLogHandler(logging.Handler):
    """Pyrogram ينتظر FloodWait القصير تلقائياً ويكتفي بتسجيله؛ نلتقطه لنعرضه على بطاقة التقدم."""
    def emit(self, record):
        try:
            m = re.search(r"Waiting for (\d+(?:\.\d+)?) seconds before continuing", record.getMessage())
            if m:
                DL_STATE["flood_until"] = time.time() + float(m.group(1))
        except Exception:
            pass

logging.getLogger("pyrogram.session.session").addHandler(_FloodLogHandler())

async def _parallel_download(fetch_client, msg, dest, size, progress=None):
    """تحميل ملف واحد على عدة أجزاء متوازية بـ stream_media (قطع 1 MiB، offset بالقطع)."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    total_chunks = (size + CHUNK_SIZE - 1) // CHUNK_SIZE
    parts = max(1, min(PARALLEL_PARTS, total_chunks))
    per = (total_chunks + parts - 1) // parts

    await asyncio.to_thread(_preallocate, dest, size)
    got = [0]

    def _write_at(path, pos, data):
        with open(path, "r+b") as f:
            f.seek(pos)
            f.write(data)

    async def worker(start_chunk, count, retries=3):
        base_pos = start_chunk * CHUNK_SIZE
        for attempt in range(retries):
            buf = bytearray()
            buf_pos = base_pos
            local = 0
            try:
                async for chunk in fetch_client.stream_media(msg, limit=count, offset=start_chunk):
                    buf.extend(chunk)
                    local += len(chunk)
                    got[0] += len(chunk)
                    if len(buf) >= WRITE_BUFFER_BYTES:
                        data = bytes(buf)
                        buf.clear()
                        await asyncio.to_thread(_write_at, dest, buf_pos, data)
                        buf_pos += len(data)
                    if progress:
                        await progress(min(got[0], size), size)
                if buf:
                    await asyncio.to_thread(_write_at, dest, buf_pos, bytes(buf))
                return
            except asyncio.CancelledError:
                raise
            except FloodWait as e:
                got[0] = max(0, got[0] - local)
                wait = max(1, int(getattr(e, "value", 10))) + 1
                print(f"⏳ FloodWait {wait}s أثناء التحميل المتوازي")
                if wait > 900:
                    # لا ننام ساعات بصمت: نوقف ونُعلم المستخدم بالسبب الحقيقي.
                    raise RuntimeError(
                        f"Telegram فرض انتظار {wait // 60} دقيقة على التحميل (FloodWait). "
                        "قلّل PARALLEL_DL_PARTS في Railway وجرّب بعد انتهاء المدة."
                    ) from e
                DL_STATE["flood_until"] = time.time() + wait
                if attempt == retries - 1:
                    raise RuntimeError("تكرر FloodWait أثناء التنزيل؛ أوقفت العملية لحماية الحساب.") from e
                await asyncio.sleep(wait)
            except Exception:
                got[0] = max(0, got[0] - local)
                if attempt == retries - 1:
                    raise
                await asyncio.sleep(1.5 * (attempt + 1))

    tasks = []
    try:
        for i in range(parts):
            start = i * per
            count = min(per, total_chunks - start)
            if count <= 0:
                break
            tasks.append(asyncio.create_task(worker(start, count)))
            if i < parts - 1:
                await asyncio.sleep(WORKER_START_DELAY)
        await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    if got[0] != size:
        raise RuntimeError(f"حجم التحميل غير مكتمل ({got[0]} من {size}).")
    return str(dest)

def _preallocate(path, size):
    with open(path, "wb") as f:
        f.truncate(size)

async def fast_download(fetch_client, msg, dest, progress=None):
    """
    تحميل مباشر مع ضمان حفظ الملف بالاسم المحدد في dest.
    Pyrogram أحياناً يتجاهل اسم الملف ويحفظه باسم السيرفر،
    لذا نحفظه في المجلد المطلوب ثم نعيد تسميته.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    # Pyrogram يستدعي progress كـ coroutine أو sync — نوحّد الاستدعاء
    async def _progress_wrapper(current, total):
        if progress is not None:
            try:
                result = progress(current, total)
                if asyncio.iscoroutine(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    kw = {"progress": _progress_wrapper} if progress else {}

    # الملفات الكبيرة: تحميل متوازي، ولو فشل نرجع للتحميل المتسلسل الآمن.
    _size = get_media_size(msg) or 0
    if PARALLEL_PARTS > 1 and _size >= PARALLEL_MIN_SIZE:
        try:
            await _parallel_download(
                fetch_client, msg, dest, _size,
                progress=_progress_wrapper if progress else None
            )
            return str(dest)
        except asyncio.CancelledError:
            Path(dest).unlink(missing_ok=True)
            raise
        except Exception as _par_err:
            print(f"⚠️ فشل التحميل المتوازي ({type(_par_err).__name__}: {_par_err}) — رجوع للتحميل العادي.")
            Path(dest).unlink(missing_ok=True)

    # نمرر المجلد الأب فقط — Pyrogram سيحفظه بالاسم اللي يختاره
    try:
        downloaded = await fetch_client.download_media(
            message=msg,
            file_name=str(dest.parent) + "/",   # مجلد فقط، ينتهي بـ /
            **kw
        )
    except FloodWait as e:
        wait_seconds = max(1, int(getattr(e, "value", 10))) + 1
        await asyncio.sleep(wait_seconds)
        try:
            downloaded = await fetch_client.download_media(
                message=msg,
                file_name=str(dest.parent) + "/",
                **kw
            )
        except FloodWait as repeated:
            raise RuntimeError(
                f"تيليجرام كرر FloodWait أثناء تنزيل الملف ({getattr(repeated, 'value', wait_seconds)} ثانية). أوقفت التنزيل؛ حاول لاحقاً."
            ) from repeated
    if not downloaded:
        return None
    downloaded = Path(downloaded)
    # لو الاسم مختلف عن المطلوب — أعد التسمية
    if downloaded != dest:
        try:
            downloaded.rename(dest)
        except Exception:
            import shutil as _shutil
            _shutil.move(str(downloaded), str(dest))
    return str(dest)

async def safe_edit_text(msg, text, markup=None):
    for _ in range(5):
        try:
            await msg.edit_text(text, reply_markup=markup)
            return True
        except FloodWait as e:
            await asyncio.sleep(getattr(e, "value", 5) + 1)
        except Exception:
            return False
    return False

ITEM_TIMEOUT = 1800

async def send_text_safe(client, user_id, text):
    try:
        await client.send_message(user_id, text.html, parse_mode=ParseMode.HTML)
    except Exception:
        await client.send_message(user_id, str(text), parse_mode=ParseMode.DISABLED)

async def send_local_media(client, user_id, msg, path, progress=None):
    caption = msg.caption.html if msg.caption else None
    orig_name = Path(get_media_file_name(msg, msg.id)).name
    kw = {"caption": caption, "parse_mode": ParseMode.HTML} if caption else {}
    pk = {"progress": progress} if progress else {}

    async def _send(**extra):
        extra = {**extra, **pk}
        if msg.photo:
            return await client.send_photo(user_id, path, **extra)
        if msg.video:
            # حاول send_video أولاً، لو فشل ارجع لـ send_document باسمه الأصلي
            try:
                return await client.send_video(user_id, path, file_name=orig_name, **extra)
            except Exception:
                return await client.send_document(user_id, path, file_name=orig_name, **extra)
        if msg.animation:
            return await client.send_animation(user_id, path, file_name=orig_name, **extra)
        if msg.audio:
            return await client.send_audio(user_id, path, file_name=orig_name, **extra)
        if msg.voice:
            return await client.send_voice(user_id, path, **extra)
        if msg.video_note:
            return await client.send_video_note(user_id, path, **pk)
        if msg.sticker:
            return await client.send_sticker(user_id, path, **pk)
        return await client.send_document(user_id, path, file_name=orig_name, **extra)

    try:
        await _send(**kw)
    except Exception:
        if not kw:
            raise
        await _send()
        await send_text_safe(client, user_id, msg.caption)

async def send_special(client, user_id, msg):
    try:
        if getattr(msg, "poll", None):
            poll = msg.poll
            options = "\n".join(f"• {o.text}" for o in poll.options)
            await client.send_message(user_id, f"📊 {poll.question}\n{options}", parse_mode=ParseMode.DISABLED)
            return True
        if getattr(msg, "venue", None):
            v = msg.venue
            await client.send_venue(user_id, v.location.latitude, v.location.longitude, v.title, v.address)
            return True
        if getattr(msg, "location", None):
            await client.send_location(user_id, msg.location.latitude, msg.location.longitude)
            return True
        if getattr(msg, "contact", None):
            c = msg.contact
            await client.send_contact(user_id, c.phone_number, c.first_name, c.last_name)
            return True
    except Exception:
        raise
    # بعض رسائل تيليجرام خدمية أو فارغة ولا يمكن إعادة إرسالها كنص/ميديا.
    # أعد None حتى يتعامل معها مسار السحب المباشر كتخطي طبيعي، لا كفشل.
    return None

async def send_file_with_split(client, user_id, path, file_name, msg, status_msg=None):
    """إرسال ملف مع تقسيم تلقائي لو أكبر من 2 GB."""
    path = Path(path)
    file_size = path.stat().st_size
    display_name = Path(file_name).name  # الاسم الأصلي للعرض في شريط التقدم
    caption = msg.caption.html if msg.caption else None
    cap_kw = {"caption": caption, "parse_mode": ParseMode.HTML} if caption else {}

    # تحديد نوع الملف
    is_video = bool(msg.video) or (
        msg.document and msg.document.mime_type
        and msg.document.mime_type.startswith("video/")
    )
    is_audio = bool(msg.audio)
    is_photo = bool(msg.photo)

    if file_size <= MAX_UPLOAD_PART_BYTES:
        # ملف صغير — أرسل الميديا بالكابشن الأصلي. لو Telegram رفض الكابشن
        # (تنسيق/طول/كيانات)، أرسل الصورة أو الملف أولاً ثم أرسل النص منفصلاً
        # حتى لا نفقد نص المنشور المصاحب للصورة.
        up_prog = None
        if status_msg is not None:
            up_prog = Progress(
                status_msg,
                f"{user_id}_up_{int(time.time())}",
                title="رفع ⬆️",
                file_name=display_name
            )

        async def _send_media(include_caption=True):
            caption_args = cap_kw if include_caption else {}
            common = {"progress": up_prog, **caption_args}
            if is_video:
                try:
                    return await client.send_video(
                        user_id, str(path), file_name=display_name, **common
                    )
                except Exception:
                    return await client.send_document(
                        user_id, str(path), file_name=display_name, **common
                    )
            if is_audio:
                return await client.send_audio(user_id, str(path), file_name=display_name, **common)
            if is_photo:
                return await client.send_photo(user_id, str(path), **common)
            return await client.send_document(
                user_id, str(path), file_name=display_name, **common
            )

        try:
            try:
                await _send_media(include_caption=True)
            except Exception:
                if not cap_kw:
                    raise
                # احتفظ بالميديا حتى لو تعذر إرفاق النص كـ caption.
                await _send_media(include_caption=False)
                await send_text_safe(client, user_id, msg.caption)
        finally:
            if up_prog:
                up_prog.cleanup()
        return

    # ملف كبير — قسّمه وأرسله كأجزاء document
    print(f"🔀 تقسيم ملف {format_size(file_size)} ...")
    parts = await asyncio.to_thread(split_file_inplace, path)
    total_parts = len(parts)
    print(f"🔀 تم التقسيم إلى {total_parts} أجزاء")
    if status_msg:
        await safe_edit_text(
            status_msg,
            f"📁 **{display_name}**\n"
            f"📦 الملف كبير ({format_size(file_size)})\n"
            f"🔀 سيُرسل كـ **{total_parts} أجزاء**..."
        )
    for i, part_path in enumerate(parts, 1):
        part_size = part_path.stat().st_size
        # اسم الجزء يحتوي على الاسم الأصلي
        part_display = f"{Path(display_name).stem} — جزء {i}/{total_parts}{Path(display_name).suffix}"
        up_prog = Progress(
            status_msg if status_msg else type("_", (), {"edit_text": lambda *a, **k: asyncio.sleep(0)})(),
            f"{user_id}_up_{int(time.time())}_{i}",
            title=f"رفع الجزء {i}/{total_parts} ⬆️",
            file_name=part_display
        ) if status_msg else None
        try:
            await client.send_document(
                chat_id=user_id,
                document=str(part_path),
                file_name=f"{Path(display_name).stem}.part{i:03d}{Path(display_name).suffix}",
                caption=(
                    f"📁 **{display_name}**\n"
                    f"📦 الجزء **{i} من {total_parts}** | 📊 {format_size(part_size)}\n"
                    f"{'✅ آخر جزء!' if i == total_parts else f'⏳ تبقى {total_parts - i} أجزاء...'}"
                ),
                progress=up_prog,
            )
            print(f"✅ تم رفع الجزء {i}/{total_parts}")
        except Exception as e:
            print(f"❌ فشل رفع الجزء {i}: {e}")
            raise
        finally:
            if up_prog:
                up_prog.cleanup()
            part_path.unlink(missing_ok=True)

    # في حالة تقسيم الملف الكبير، أرسل نص المنشور الأصلي أيضاً؛
    # كابشن الأجزاء يشرح أرقام الأجزاء ولا يستبدل نص المصدر.
    if msg.caption:
        await send_text_safe(client, user_id, msg.caption)

async def download_and_send(client, fetch_client, msg, user_id, folder, status_msg=None):
    if has_media(msg):
        file_name = get_media_file_name(msg, msg.id)
        dest = build_original_dest(folder, msg.id, file_name, counter=int(time.time() * 1000))
        dl_prog = None
        path = None
        try:
            if status_msg is not None:
                dl_prog = Progress(status_msg, f"{user_id}_single_{int(time.time())}", title="تحميل + رفع مباشر 🚀", file_name=file_name)
            # جرّب البث للملفات المناسبة؛ عند أي فشل تقني نرجع للمسار الأصلي.
            if STREAM_RELAY_OK and can_stream(msg):
                try:
                    await stream_relay(fetch_client, client, msg, user_id, progress=dl_prog)
                    return True
                except asyncio.CancelledError:
                    raise
                except Exception as stream_error:
                    print(f"⚠️ فشل Stream Relay ({type(stream_error).__name__}: {stream_error}) — رجوع للتحميل المحلي.")
            path = await fast_download(fetch_client, msg, dest, progress=dl_prog)
            path = path or str(dest)
            if dl_prog:
                dl_prog.cleanup()
                dl_prog = None
            # إرسال مع دعم التقسيم للملفات الكبيرة
            await send_file_with_split(client, user_id, path, file_name, msg, status_msg)
            return True
        finally:
            if dl_prog:
                dl_prog.cleanup()
            # مسح الملف الأصلي (split_file_inplace بتمسحه هي، missing_ok يتجاهل لو مش موجود)
            if path:
                Path(path).unlink(missing_ok=True)
                try:
                    Path(path).parent.rmdir()
                except Exception:
                    pass
    text = msg.text or msg.caption
    if text:
        await send_text_safe(client, user_id, text)
        return True
    special_result = await send_special(client, user_id, msg)
    if special_result is True:
        return True

    # أنواع رسائل تيليجرام التي لا يدعمها مسار التنزيل المحلي قد ينجح نسخها
    # مباشرةً إذا كان البوت لديه صلاحية الوصول إلى المصدر.
    source_chat_id = getattr(getattr(msg, "chat", None), "id", None)
    if source_chat_id and getattr(msg, "id", None):
        try:
            copied = await client.copy_message(
                chat_id=user_id,
                from_chat_id=source_chat_id,
                message_id=msg.id,
            )
            if copied:
                return True
        except Exception as copy_error:
            print(f"⚠️ تعذر نسخ نوع الرسالة غير المدعوم مباشرة: {type(copy_error).__name__}: {copy_error}")

    # None تعني رسالة فارغة/خدمية/نوع غير قابل للإرسال، وليست خطأ تنزيل.
    return None

SEND_DELAY = 0                  # بدون تأخير اصطناعي بين الإرسال
DOWNLOAD_AHEAD = 2              # تقليل التحميل المسبق

DOWNLOAD_CONCURRENCY = 1        # عملية تنزيل واحدة في المرة
COPY_CONCURRENCY = 1            # عملية نسخ واحدة في المرة
BATCH_SIZE = 50                 # دفعات أكبر = طلبات أقل لجلب الرسائل

MEDIA_ATTRS = ("document", "video", "photo", "audio", "voice", "animation", "video_note", "sticker")

def has_media(msg):
    return any(getattr(msg, a, None) is not None for a in MEDIA_ATTRS)

def has_sendable_content(msg):
    """استبعاد الرسائل الفارغة والخدمية قبل السحب المتعدد المباشر."""
    if not msg or getattr(msg, "empty", False) or getattr(msg, "service", False):
        return False
    if getattr(msg, "text", None) or getattr(msg, "caption", None) or has_media(msg):
        return True
    if any(getattr(msg, attr, None) is not None for attr in ("poll", "venue", "location", "contact")):
        return True
    # بعض الأنواع الخاصة لها media دون أن تكون ضمن أنواع الملفات القابلة للتنزيل.
    return getattr(msg, "media", None) is not None

async def fetch_messages_batched(fetch_client, chat_target, ids, cancel_event, on_progress=None):
    result = []
    for i in range(0, len(ids), BATCH_SIZE):
        if cancel_event.is_set():
            break
        chunk = ids[i:i + BATCH_SIZE]
        try:
            msgs = await fetch_client.get_messages(chat_id=chat_target, message_ids=chunk)
        except FloodWait as e:
            wait_seconds = max(1, int(getattr(e, "value", 5)))
            await asyncio.sleep(wait_seconds + 1)
            if cancel_event.is_set():
                break
            try:
                msgs = await fetch_client.get_messages(chat_id=chat_target, message_ids=chunk)
            except FloodWait as repeated:
                raise RuntimeError(
                    f"تيليجرام كرر طلب الانتظار ({getattr(repeated, 'value', wait_seconds)} ثانية). أوقفت السحب لحماية الحساب؛ حاول لاحقاً."
                ) from repeated
        if not isinstance(msgs, list):
            msgs = [msgs]
        result.extend(
            m for m in msgs
            if has_sendable_content(m)
            and isinstance(getattr(m, "id", None), int) and m.id > 0
        )
        if on_progress:
            try:
                await on_progress(min(i + BATCH_SIZE, len(ids)), len(ids))
            except Exception:
                pass
    return result

@serialize_user_operation
async def run_message_range_download(client, message, first_link, last_link, force_mode=None, user_id_override=None):
    user_id = user_id_override or message.from_user.id
    auto_repack_existing = set(users.get(user_id, {}).get("files", [])) if users.get(user_id, {}).get("auto_repack_download") else set()
    # استخدم الوضع المحدد أو وضع المستخدم الحالي (مش hardcode على direct)
    mode = force_mode or users.get(user_id, {}).get("mode", "direct")
    first = parse_telegram_link(first_link)
    last = parse_telegram_link(last_link)

    if not first or not last or (first["channel_c"] != last["channel_c"] or first["username"] != last["username"]):
        await message.reply_text("❌ الرابطان غير صحيحين أو من قناتين مختلفتين.")
        return

    start_id = min(first["message_id"], last["message_id"])
    end_id = max(first["message_id"], last["message_id"])
    count = end_id - start_id + 1

    folder = get_user_folder(user_id)
    status_msg = await message.reply_text(f"🚀 بدء السحب للرسائل من `{start_id}` إلى `{end_id}`...")

    task_id = f"{user_id}_range_{int(time.time())}"
    cancel_event = asyncio.Event()
    active_tasks[task_id] = cancel_event
    cancel_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("إلغاء العملية ❌", callback_data=f"cancel_{task_id}")]
    ])

    try:
        fetch_client, chat_target, error = await get_fetch_client_and_target(
            client, user_id, first, notify=lambda t: safe_edit_text(status_msg, t)
        )
        if error:
            await status_msg.edit_text(error)
            return

        await safe_edit_text(status_msg, _progress_card("جاري جلب الرسائل 📡", 0, count, unit="count"), cancel_markup)
        _fetch_last = [0.0]

        async def _fetch_progress(done_n, total_n):
            _now = time.time()
            if done_n < total_n and _now - _fetch_last[0] < 2.5:
                return
            _fetch_last[0] = _now
            await safe_edit_text(status_msg, _progress_card("جاري جلب الرسائل 📡", done_n, total_n, unit="count"), cancel_markup)

        messages = await fetch_messages_batched(
            fetch_client, chat_target, list(range(start_id, end_id + 1)), cancel_event,
            on_progress=_fetch_progress
        )
        total = len(messages)
        if total == 0:
            await status_msg.edit_text("❌ لم نجد رسائل في هذا النطاق.", reply_markup=build_keyboard(user_id))
            return

        dl_sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
        stats = {"done": 0, "failed": 0, "skipped": 0, "last_error": "", "bulk_error": "", "current": "", "dl_total": 0, "dl_done": 0, "t0": 0.0, "inflight": {}}
        pace = [SEND_DELAY]
        bulk_fail = [0]

        def describe(msg):
            size = get_media_size(msg)
            return f"رسالة {msg.id}" + (f" - {format_size(size)}" if size else "")
        last_edit = [0.0]

        async def report(force=False):
            now = time.time()
            if not force and now - last_edit[0] < 3:
                return
            last_edit[0] = now
            if stats["dl_total"]:
                got = stats["dl_done"] + sum(stats["inflight"].values())
                samples = stats.setdefault("samples", [])
                samples.append((now, got))
                samples[:] = [x for x in samples if now - x[0] <= 15]
                t0_s, c0_s = samples[0]
                elapsed = max(now - (stats["t0"] or now), 1)
                if now - t0_s >= 2 and got > c0_s:
                    speed = (got - c0_s) / (now - t0_s)
                else:
                    speed = got / elapsed
                eta = (stats["dl_total"] - got) / speed if speed > 0 else 0
                extra = f"📬 الرسائل: `{stats['done']} / {total}`"
                if stats["current"]:
                    extra += f"\n▪️ الحالي: `{stats['current']}`"
                _left = DL_STATE["flood_until"] - now
                if _left <= 0 and speed < 500 * 1024 and now - (stats["t0"] or now) > 20:
                    extra += "\n⚠️ السرعة بطيئة" + ("" if TGCRYPTO_OK else " — TgCrypto غير مثبت على السيرفر!")
                text = _progress_card("جودة أصلية — بث مباشر ⚡", got, stats["dl_total"], speed, eta, "bytes", extra)
            else:
                extra = f"▪️ الحالي: `{stats['current']}`" if stats["current"] else ""
                text = _progress_card("جاري السحب المتعدد 🚀", stats["done"], total, unit="count", extra=extra)
            await safe_edit_text(status_msg, text, cancel_markup)

        def _track_file(dest_path):
            """سجّل ملفات هذه العملية بالذات (حتى لو نفس المسار نزل في محاولة سابقة)."""
            sp = str(dest_path)
            stats.setdefault("new_files", []).append(sp)
            if user_id in users and sp not in users[user_id]["files"]:
                users[user_id]["files"].append(sp)

        async def process_zip(msg):
            if cancel_event.is_set():
                return
            mid = msg.id
            try:
                if has_media(msg):
                    async with dl_sem:
                        if cancel_event.is_set():
                            return
                        file_name = get_media_file_name(msg, mid)
                        dest_path = build_original_dest(folder, mid, file_name)
                        sz = get_media_size(msg) or 0
                        def _cb(cur, tot, _mid=mid):
                            if cancel_event.is_set():
                                raise asyncio.CancelledError("تم إلغاء العملية بواسطة المستخدم.")
                            stats["inflight"][_mid] = cur
                        await fast_download(fetch_client, msg, dest_path, progress=_cb)
                        stats["inflight"].pop(mid, None)
                        stats["dl_done"] += sz
                        _track_file(dest_path)
                else:
                    text_content = msg.text or msg.caption or ""
                    if text_content:
                        dest_path = build_original_dest(folder, mid, f"message_{mid}.txt")
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        await asyncio.to_thread(dest_path.write_text, text_content, "utf-8")
                        _track_file(dest_path)
            except asyncio.CancelledError:
                if cancel_event.is_set():
                    stats["inflight"].pop(mid, None)
                    return
                raise
            except Exception as e:
                stats["failed"] += 1
                stats["last_error"] = f"{type(e).__name__}: {str(e)[:120]}"
            finally:
                stats["done"] += 1
                await report()

        async def note_wait(wait):
            await safe_edit_text(
                status_msg,
                f"⏳ تلجرام طلب الانتظار `{wait}` ثانية (حماية من الإرسال السريع).\n"
                f"السحب هيكمل تلقائياً ✅\n📬 تم: `{stats['done']} / {total}`",
                cancel_markup
            )

        async def with_flood(fn):
            if cancel_event.is_set():
                raise asyncio.CancelledError()
            try:
                return await fn()
            except FloodWait as e:
                wait = max(1, int(getattr(e, "value", 10))) + 1
                await note_wait(wait)
                await asyncio.sleep(wait)
                if cancel_event.is_set():
                    raise asyncio.CancelledError()
                try:
                    return await fn()
                except FloodWait as repeated:
                    raise RuntimeError(
                        f"تيليجرام كرر FloodWait ({getattr(repeated, 'value', wait)} ثانية). أوقفت العملية بدلاً من تكرار الطلبات."
                    ) from repeated

        async def bulk_forward(ids):
            valid_ids = [int(i) for i in ids if isinstance(i, int) and i > 0]
            if not valid_ids:
                raise ValueError("لا توجد معرفات رسائل صالحة للتحويل.")

            peer_from = await client.resolve_peer(chat_target)
            peer_to = await client.resolve_peer(user_id)
            await with_flood(lambda: client.invoke(raw.functions.messages.ForwardMessages(
                from_peer=peer_from,
                id=valid_ids,
                random_id=[client.rnd_id() for _ in valid_ids],
                to_peer=peer_to,
                drop_author=True
            )))

        async def try_user_forward(msgs):
            ensure_user(user_id)
            valid_msgs = [
                m for m in msgs
                if m and not getattr(m, "empty", False) and not getattr(m, "service", False)
                and isinstance(getattr(m, "id", None), int) and m.id > 0
            ]
            if not valid_msgs:
                return []

            try:
                me = await fetch_client.get_me()
                if me.id != user_id:
                    return valid_msgs
                bot_me = await client.get_me()
                if not bot_me.username:
                    return valid_msgs
                peer_from = await fetch_client.resolve_peer(chat_target)
                peer_to = await fetch_client.resolve_peer(bot_me.username)
            except Exception as e:
                stats["bulk_error"] = f"{type(e).__name__}: {str(e)[:100]}"
                return valid_msgs

            for i in range(0, len(valid_msgs), BATCH_SIZE):
                if cancel_event.is_set():
                    return []
                chunk = valid_msgs[i:i + BATCH_SIZE]
                ids = [m.id for m in chunk]
                try:
                    users[user_id]["ignore_until"] = time.time() + 20
                    await with_flood(lambda: fetch_client.invoke(raw.functions.messages.ForwardMessages(
                        from_peer=peer_from,
                        id=ids,
                        random_id=[fetch_client.rnd_id() for _ in ids],
                        to_peer=peer_to,
                        drop_author=True
                    )))
                except Exception as e:
                    stats["bulk_error"] = f"{type(e).__name__}: {str(e)[:100]}"
                    return valid_msgs[i:]
                stats["done"] += len(chunk)
                await report()
            users[user_id]["ignore_until"] = time.time() + 20
            return []

        async def copy_with_retry(msg):
            await with_flood(lambda: client.copy_message(
                chat_id=user_id, from_chat_id=chat_target, message_id=msg.id
            ))

        if mode != "direct":
            # الحجم الكلي يُحسب مسبقاً حتى تكون النسبة صحيحة من أول لحظة.
            stats["dl_total"] = sum((get_media_size(m) or 0) for m in messages if has_media(m))
            stats["t0"] = time.time()

            async def _zip_ticker():
                while True:
                    await asyncio.sleep(3)
                    await report(force=True)

            _zip_ticker_task = asyncio.create_task(_zip_ticker())
            try:
                await asyncio.gather(*(process_zip(m) for m in messages))
            finally:
                _zip_ticker_task.cancel()
        else:
            use_copy = False
            start_i = 0
            if first["username"] and not is_user_logged_in(user_id):
                try:
                    copied = await copy_with_retry(messages[0])
                    if copied:
                        use_copy = True
                        stats["done"] = 1
                        start_i = 1
                except Exception:
                    use_copy = False
            rest = messages[start_i:]
            if not use_copy and fetch_client is not client and rest:
                rest = await try_user_forward(rest)

            if use_copy:
                for i in range(0, len(rest), BATCH_SIZE):
                    if cancel_event.is_set():
                        break
                    chunk = rest[i:i + BATCH_SIZE]
                    try:
                        if bulk_fail[0] >= 2:
                            raise RuntimeError("bulk disabled")
                        await bulk_forward([m.id for m in chunk])
                        bulk_fail[0] = 0
                        stats["done"] += len(chunk)
                    except Exception:
                        bulk_fail[0] += 1
                        for msg in chunk:
                            if cancel_event.is_set():
                                break
                            try:
                                await copy_with_retry(msg)
                            except Exception:
                                try:
                                    await with_flood(lambda: download_and_send(client, fetch_client, msg, user_id, folder))
                                except Exception as e:
                                    stats["failed"] += 1
                                    stats["last_error"] = f"{type(e).__name__}: {str(e)[:120]}"
                            stats["done"] += 1
                    await report()
            else:
                async def process_direct(msg):
                    if cancel_event.is_set():
                        return
                    path = None
                    try:
                        if not has_media(msg):
                            text = msg.text or msg.caption
                            if text:
                                await with_flood(lambda: send_text_safe(client, user_id, text))
                            else:
                                special_result = await with_flood(lambda: send_special(client, user_id, msg))
                                if special_result is not True:
                                    source_chat_id = getattr(getattr(msg, "chat", None), "id", None) or chat_target
                                    try:
                                        copied = await with_flood(lambda: client.copy_message(
                                            chat_id=user_id,
                                            from_chat_id=source_chat_id,
                                            message_id=msg.id,
                                        ))
                                    except Exception:
                                        copied = None
                                    if not copied:
                                        stats["skipped"] += 1
                        else:
                            async with dl_sem:
                                if cancel_event.is_set():
                                    return
                                stats["current"] = describe(msg)
                                file_name = get_media_file_name(msg, msg.id)
                                dest = build_original_dest(folder, msg.id, file_name)
                                def _cb(cur, tot, _mid=msg.id):
                                    stats["inflight"][_mid] = cur
                                streamed = False
                                if STREAM_RELAY_OK and can_stream(msg):
                                    try:
                                        await with_flood(lambda: asyncio.wait_for(
                                            stream_relay(fetch_client, client, msg, user_id, progress=_cb),
                                            ITEM_TIMEOUT
                                        ))
                                        streamed = True
                                    except asyncio.CancelledError:
                                        raise
                                    except Exception as stream_error:
                                        print(f"⚠️ فشل Stream Relay للرسالة {msg.id} ({type(stream_error).__name__}: {stream_error}) — رجوع للتحميل المحلي.")
                                if streamed:
                                    stats["inflight"].pop(msg.id, None)
                                    stats["dl_done"] += get_media_size(msg) or 0
                                else:
                                    res = await asyncio.wait_for(
                                        fast_download(fetch_client, msg, dest, progress=_cb), ITEM_TIMEOUT
                                    )
                                    stats["inflight"].pop(msg.id, None)
                                    stats["dl_done"] += get_media_size(msg) or 0
                                    path = res or str(dest)
                                    # إرسال مع تقسيم تلقائي لو الملف أكبر من 2 GB
                                    await with_flood(lambda: asyncio.wait_for(
                                        send_file_with_split(client, user_id, path, file_name, msg, status_msg=None),
                                        ITEM_TIMEOUT
                                    ))
                    except Exception as e:
                        stats["failed"] += 1
                        stats["last_error"] = f"{type(e).__name__}: {str(e)[:120]}"
                    finally:
                        if path:
                            Path(path).unlink(missing_ok=True)
                            try:
                                Path(path).parent.rmdir()
                            except Exception:
                                pass
                        stats["done"] += 1
                        await report()

                if rest:
                    stats["dl_total"] = sum((get_media_size(m) or 0) for m in rest if has_media(m))
                    stats["t0"] = time.time()

                    async def ticker():
                        while True:
                            await asyncio.sleep(3)
                            await report(force=True)

                    ticker_task = asyncio.create_task(ticker())
                    try:
                        for direct_msg in rest:
                            if cancel_event.is_set():
                                break
                            await process_direct(direct_msg)
                    finally:
                        ticker_task.cancel()

        if cancel_event.is_set():
            await safe_edit_text(status_msg, "❌ تم إلغاء السحب.", build_keyboard(user_id))
        else:
            auto_repack = bool(users.get(user_id, {}).pop("auto_repack_download", False))
            if auto_repack:
                # ملفات هذه العملية فقط (بدون الاعتماد على مقارنة مسارات المحاولات السابقة)
                downloaded = [Path(x) for x in dict.fromkeys(stats.get("new_files", [])) if Path(x).is_file()]
                archives = [x for x in downloaded if detect_archive_type_any(x)]
                if len(archives) != 1:
                    users.get(user_id, {}).pop("early_password", None)
                    names = "\n".join(f"• `{x.name}`" for x in downloaded[:8]) or "• (لا توجد ملفات)"
                    await safe_edit_text(status_msg,
                        "⚠️ اكتمل السحب، لكن يلزم وجود أرشيف واحد فقط داخل الرسائل. "
                        f"تم العثور على {len(archives)} أرشيف.\n\n"
                        f"الملفات التي نزلت في هذه العملية:\n{names}\n\n"
                        "الملفات المنزّلة ما زالت محفوظة.",
                        build_keyboard(user_id))
                else:
                    archive = archives[0]
                    ext = detect_archive_type_any(archive)
                    try:
                        needs_pwd = await asyncio.to_thread(archive_needs_password, archive, ext)
                    except Exception:
                        needs_pwd = False
                    early_pwd = users.get(user_id, {}).pop("early_password", None)
                    if early_pwd:  # حتى لو الكشف لم يتعرف على التشفير (مثل رؤوس RAR5 المشفرة)
                        await finish_multi_repack(client, user_id, str(archive), ext, early_pwd, message)
                    elif needs_pwd:
                        users[user_id]["pending_multi_repack"] = {"path": str(archive), "ext": ext}
                        users[user_id]["state"] = "waiting_multi_repack_password"
                        await safe_edit_text(status_msg,
                            f"🔐 تم تنزيل الأرشيف `{archive.name}` وهو محمي. أرسل كلمة المرور لفكّه وإعادة ضغطه بدون كلمة مرور.",
                            build_keyboard(user_id))
                    else:
                        await finish_multi_repack(client, user_id, str(archive), ext, None, message)
                return
            failed_txt = ""
            if stats["failed"]:
                failed_txt = f"\n⚠️ فشل: {stats['failed']}\n🔎 آخر خطأ: `{stats['last_error']}`"
            if stats.get("skipped", 0):
                failed_txt += f"\n↩️ تم تخطي رسائل غير قابلة للإرسال: {stats['skipped']}"
            if stats["bulk_error"]:
                failed_txt += f"\nℹ️ التحويل المجمّع: `{stats['bulk_error']}`"
            if mode == "direct":
                done_txt = f"✅ **انتهى السحب!** تم إرسال الرسائل في الشات.\n📬 الرسائل: {total}{failed_txt}"
            else:
                done_txt = f"✅ **انتهى السحب!** الملفات جاهزة، اضغط **📦 تنفيذ الضغط** لاستلام ZIP.\n📬 الرسائل: {total}{failed_txt}"
            stats["current"] = ""
            await safe_edit_text(status_msg, done_txt)
            # حذف رسالة اللينك بعد نجاح السحب المتعدد
            try:
                await message.delete()
            except Exception:
                pass
            try:
                await message.reply_text(
                    f"✅ **انتهى السحب!**\n📬 الرسائل: {total}{failed_txt}",
                    reply_markup=build_keyboard(user_id)
                )
            except Exception:
                pass
    except (AuthKeyUnregistered, SessionRevoked, SessionExpired, UserDeactivated):
        user_clients.pop(user_id, None)
        delete_user_session(user_id)
        await safe_edit_text(status_msg, "⚠️ جلسة حسابك انتهت، تم مسحها. سجّل الدخول من جديد.", build_keyboard(user_id))
    except Exception as error:
        await safe_edit_text(status_msg, f"❌ خطأ أثناء السحب:\n`{error}`")
    finally:
        active_tasks.pop(task_id, None)

SUPPORTED_ARCHIVE_EXTS = {".zip", ".rar", ".7z"}

def detect_archive_type(file_name):
    ext = Path(file_name).suffix.lower()
    if ext in SUPPORTED_ARCHIVE_EXTS:
        return ext
    return None

def detect_archive_type_any(path):
    """يتعرف على الأرشيف بالامتداد، وإلا بالتوقيع الداخلي للملف (لو الاسم بدون امتداد واضح)."""
    ext = detect_archive_type(Path(path).name)
    if ext:
        return ext
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except Exception:
        return None
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return ".zip"
    if head.startswith(b"Rar!\x1a\x07"):
        return ".rar"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return ".7z"
    return None

def archive_needs_password(archive_path, ext):
    """تحقق هل الأرشيف يحتاج باسورد"""
    try:
        if ext == ".zip":
            with zipfile.ZipFile(archive_path, "r") as zf:
                for info in zf.infolist():
                    if info.flag_bits & 0x1:
                        return True
            return False
        elif ext == ".7z":
            if not PY7ZR_OK:
                return False
            with py7zr.SevenZipFile(archive_path, mode="r") as sz:
                return sz.needs_password()
        elif ext == ".rar":
            if not RARFILE_OK:
                return False
            with rarfile.RarFile(archive_path) as rf:
                return rf.needs_password()
    except Exception:
        pass
    return False

def find_7z_binary():
    """العثور على 7-Zip/7zz المثبت على السيرفر."""
    # 7zz الرسمي يدعم RAR5؛ نفضّله على p7zip الذي لا يفك RAR في Debian.
    return shutil.which("7zz") or shutil.which("7z") or shutil.which("7za")


def extract_with_7z(archive_path, extract_dir, password=None):
    """فك الأرشيف بمحرك 7-Zip لدعم طرق الضغط التي لا تدعمها zipfile."""
    binary = find_7z_binary()
    if not binary:
        raise FileNotFoundError("برنامج 7-Zip غير مثبت على السيرفر")
    cmd = [binary, "x", str(archive_path), f"-o{extract_dir}", "-y", "-bd", "-bb0"]
    if password:
        cmd.append(f"-p{password}")
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60 * 60)
    if result.returncode != 0:
        # لا نعرض كلمة المرور أو تفاصيل قد تحتوي بيانات حساسة.
        details = (result.stderr or result.stdout or "").strip()
        details = details[-1200:] if details else "7-Zip لم يتمكن من فك الأرشيف."
        raise RuntimeError(details)


async def extract_archive(archive_path, extract_dir, ext, password=None):
    """فك ZIP/RAR/7z باستخدام 7-Zip أولاً ثم المكتبات كحل احتياطي."""
    extract_dir = Path(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)
    archive_path = Path(archive_path)
    pwd = password.encode() if password else None

    # 7-Zip يدعم طرق ضغط أكثر من zipfile، لذلك نجربه أولاً لكل الصيغ.
    if find_7z_binary():
        try:
            await asyncio.to_thread(extract_with_7z, archive_path, extract_dir, password)
            return
        except Exception as seven_zip_error:
            # جرّب المكتبة المناسبة كحل احتياطي قبل إرجاع الخطأ.
            shutil.rmtree(extract_dir, ignore_errors=True)
            extract_dir.mkdir(parents=True, exist_ok=True)
            fallback_error = None
            try:
                if ext == ".zip":
                    def _do_zip():
                        with zipfile.ZipFile(archive_path, "r") as zf:
                            zf.extractall(extract_dir, pwd=pwd)
                    await asyncio.to_thread(_do_zip)
                    return
                elif ext == ".7z" and PY7ZR_OK:
                    def _do_7z():
                        with py7zr.SevenZipFile(archive_path, mode="r", password=password) as sz:
                            sz.extractall(extract_dir)
                    await asyncio.to_thread(_do_7z)
                    return
                elif ext == ".rar" and RARFILE_OK:
                    def _do_rar():
                        with rarfile.RarFile(archive_path) as rf:
                            if password:
                                rf.setpassword(password)
                            rf.extractall(extract_dir)
                    await asyncio.to_thread(_do_rar)
                    return
            except Exception as error:
                fallback_error = error
            raise RuntimeError(
                f"فشل 7-Zip والمكتبة الاحتياطية. 7-Zip: {seven_zip_error}; "
                f"المكتبة: {fallback_error or 'لا توجد مكتبة احتياطية مناسبة'}"
            )

    # عند عدم تثبيت 7-Zip نستخدم المكتبات الحالية.
    if ext == ".zip":
        def _do_zip():
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(extract_dir, pwd=pwd)
        await asyncio.to_thread(_do_zip)
    elif ext == ".7z":
        if not PY7ZR_OK:
            raise RuntimeError("مكتبة py7zr غير مثبتة، وبرنامج 7-Zip غير موجود على السيرفر.")
        def _do_7z():
            with py7zr.SevenZipFile(archive_path, mode="r", password=password) as sz:
                sz.extractall(extract_dir)
        await asyncio.to_thread(_do_7z)
    elif ext == ".rar":
        if not RARFILE_OK:
            raise RuntimeError("مكتبة rarfile غير مثبتة، وبرنامج 7-Zip غير موجود على السيرفر.")
        def _do_rar():
            with rarfile.RarFile(archive_path) as rf:
                if password:
                    rf.setpassword(password)
                rf.extractall(extract_dir)
        await asyncio.to_thread(_do_rar)
    else:
        raise ValueError(f"صيغة غير مدعومة: {ext}")

@bot.on_callback_query(filters.regex(r"^repack_archive_help$"))
async def repack_archive_help_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    await callback_query.answer()
    await callback_query.message.reply_text(
        "🔓 **فك الحماية وإعادة الضغط**\n\n"
        "أرسل ملف ZIP أو RAR أو 7z هنا.\n"
        "لو الملف محمي، هطلب منك كلمة المرور. بعد فكّه تقدر تختار صيغة جديدة، "
        "وتضيف كلمة مرور اختيارية، أو تسيبه بدون كلمة مرور.\n\n"
        "الاسم الأصلي هيفضل زي ما هو، وتقدر تختار إعادة تسميته قبل إنشاء الأرشيف الجديد."
    )


@bot.on_message(filters.document & filters.private)
async def receive_archive_file(client, message):
    user_id = message.from_user.id
    if time.time() < users.get(user_id, {}).get("ignore_until", 0):
        return
    if user_id not in users:
        users[user_id] = {"files": [], "zip_name": "files", "state": None, "auth": {}, "mode": "zip"}

    # إذا كان المستخدم في حالة انتظار باسورد الأرشيف، تجاهل المستند
    if users[user_id].get("state") == "waiting_archive_password":
        return

    document = message.document
    file_name = document.file_name or "archive.bin"
    ext = detect_archive_type(file_name)

    if not ext:
        # مش أرشيف — تجاهل (سيتعامل معه هاندلر آخر لو في)
        return

    ext_label = ext.upper().lstrip(".")
    status_msg = await message.reply_text(f"⬇️ جاري تحميل ملف {ext_label}...")
    # ضع كل عملية أرشيف في مجلد مستقل خارج مجلد التنزيلات العادي؛
    # أوامر /clear وعمليات الضغط الأخرى لن تحذف ملف .temp أثناء تنزيله.
    archive_jobs_root = TEMP_DIR / "archive_jobs" / str(user_id)
    archive_jobs_root.mkdir(parents=True, exist_ok=True)
    job_dir = archive_jobs_root / f"{int(time.time() * 1000)}_{random.randint(1000, 999999)}"
    job_dir.mkdir(parents=True, exist_ok=False)
    safe_file_name = Path(file_name).name or f"archive{ext}"
    archive_path = job_dir / safe_file_name
    task_id = f"{user_id}_archdl_{int(time.time() * 1000)}"
    progress_dl = Progress(status_msg, task_id, title=f"تحميل {ext_label} ⬇️", file_name=file_name)
    try:
        # مرّر المجلد إلى Pyrogram بدل المسار النهائي؛ في بعض الإصدارات
        # ينشئ Pyrogram ملفاً وسيطاً بلاحقة .temp ثم يعيد تسميته.
        downloaded_path = await client.download_media(
            message=message, file_name=str(job_dir) + "/", progress=progress_dl
        )
        if not downloaded_path:
            raise RuntimeError("Telegram لم يُرجع مسار الملف بعد التنزيل.")
        downloaded_path = Path(downloaded_path)
        if not downloaded_path.is_file():
            raise FileNotFoundError(f"ملف التنزيل غير موجود بعد انتهاء العملية: {downloaded_path}")
        if downloaded_path != archive_path:
            downloaded_path.replace(archive_path)
        if not archive_path.is_file() or archive_path.stat().st_size <= 0:
            raise FileNotFoundError("اكتمل التنزيل لكن الملف النهائي غير موجود أو فارغ.")
        users[user_id]["pending_archive"] = {
            "path": str(archive_path), "ext": ext, "name": safe_file_name,
            "job_dir": str(job_dir)
        }

        # تحقق هل يحتاج باسورد
        needs_pwd = await asyncio.to_thread(archive_needs_password, archive_path, ext)
        if needs_pwd:
            users[user_id]["state"] = "waiting_archive_password"
            await status_msg.edit_text(
                f"🔐 **ملف {ext_label} محمي بكلمة مرور!**\n\n"
                f"📁 الملف: `{file_name}`\n"
                f"📊 الحجم: `{format_size(archive_path.stat().st_size)}`\n\n"
                f"أرسل كلمة المرور لفك الضغط:"
            )
            return

        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"🔓 فك الحماية وإعادة الضغط ({ext_label})", callback_data="unzip_file")],
            [InlineKeyboardButton("🗑️ حذف الملف", callback_data="delete_pending_zip")]
        ])
        await status_msg.edit_text(
            f"✅ تم استلام ملف {ext_label}.\n📊 الحجم: `{format_size(archive_path.stat().st_size)}`",
            reply_markup=keyboard
        )
    except Exception as error:
        shutil.rmtree(job_dir, ignore_errors=True)
        await status_msg.edit_text(f"❌ فشل تحميل الملف:\n`{error}`")
    finally:
        progress_dl.cleanup()

async def finish_multi_repack(client, user_id, archive_path, ext, password, reply_to):
    """بعد السحب المتعدد، افتح نفس شاشة اختيار الصيغة والاسم المستخدمة في السحب المنفرد."""
    archive_path = Path(archive_path)
    status = await reply_to.reply_text("⏳ جاري فك الأرشيف...")
    users[user_id].pop("pending_multi_repack", None)
    await do_extract_and_send(client, user_id, archive_path, ext, status, password=password, auto_finish=True)

async def do_extract_and_send(client, user_id, archive_path, ext, status_msg, password=None, auto_finish=False):
    """يفك الأرشيف ثم يتيح إعادة ضغطه مع الاحتفاظ بالاسم الأصلي افتراضياً."""
    archive_path = Path(archive_path)
    extract_dir = archive_path.parent / f"repack_{user_id}"
    try:
        shutil.rmtree(extract_dir, ignore_errors=True)
        await status_msg.edit_text(f"⏳ جاري فك ضغط {ext.upper().lstrip('.')}...")
        await extract_archive(archive_path, extract_dir, ext, password=password)
        extracted_files = [p for p in extract_dir.rglob("*") if p.is_file()]
        if not extracted_files:
            await status_msg.edit_text("⚠️ الأرشيف فارغ أو لم يتم استخراج ملفات.", reply_markup=build_keyboard(user_id))
            return
        users[user_id]["pending_repack"] = {
            "dir": str(extract_dir),
            "name": archive_path.stem,
            "files": [str(p) for p in extracted_files],
            "fmt": "zip",
            "password": None,
            "source": str(archive_path),
        }
        users[user_id]["state"] = None
        if auto_finish:
            # فك الحماية: ZIP بنفس الاسم بدون كلمة مرور، بدون انتظار ضغطات إضافية.
            await status_msg.edit_text(f"✅ تم فك الضغط ({len(extracted_files)} ملف). جاري إنشاء ZIP بدون كلمة مرور وإرساله...")
            await execute_repack(client, user_id, status_msg)
            return
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📦 ZIP", callback_data="repack_fmt_zip"),
             InlineKeyboardButton("🗜️ 7z", callback_data="repack_fmt_7z"),
             InlineKeyboardButton("📁 RAR", callback_data="repack_fmt_rar")],
            [InlineKeyboardButton("✏️ إعادة تسمية الملف", callback_data="repack_rename")],
            [InlineKeyboardButton("🔐 إضافة كلمة مرور", callback_data="repack_password"),
             InlineKeyboardButton("⏭️ بدون كلمة مرور", callback_data="repack_no_password")],
            [InlineKeyboardButton("✅ إنشاء وإرسال الأرشيف", callback_data="repack_execute")],
            [InlineKeyboardButton("❌ إلغاء", callback_data="repack_cancel")],
        ])
        await status_msg.edit_text(
            f"✅ تم فك الضغط بنجاح ({len(extracted_files)} ملف).\n\n"
            f"📁 الاسم الافتراضي: `{archive_path.stem}`\n"
            "اختر صيغة الأرشيف الجديد. الاسم سيظل كما هو إلا إذا اخترت إعادة التسمية، ويمكنك إضافة كلمة مرور اختيارياً.",
            reply_markup=keyboard
        )
    except Exception as error:
        err_str = str(error)
        _low = err_str.lower()
        print(f"⚠️ extract error: {err_str[-400:]}")
        _tool_markers = ("unsupported method", "cannot find working tool", "cannot open the file as",
                         "not installed", "غير مثبت", "unsupported archive", "is not supported archive")
        _pwd_markers = ("wrong password", "bad password", "incorrect password", "password is incorrect")
        if any(m in _low for m in _tool_markers) and not any(m in _low for m in _pwd_markers):
            # السيرفر نفسه لا يدعم الصيغة؛ ليس خطأ كلمة مرور.
            await status_msg.edit_text(
                "❌ السيرفر مش قادر يفك الأرشيف ده (غالباً RAR5 أو طريقة ضغط غير مدعومة)، "
                "ومش بسبب كلمة المرور.\n"
                "المطلوب: تثبيت 7-Zip الرسمي (7zz) في الـ Dockerfile.\n\n"
                f"`{err_str[-250:]}`"
            )
            shutil.rmtree(extract_dir, ignore_errors=True)
            return
        if any(x in _low for x in ("password", "bad password", "crc-32", "encrypted")):
            await status_msg.edit_text("❌ كلمة المرور غير صحيحة أو الأرشيف مشفر. أرسل كلمة المرور الصحيحة:")
            users[user_id]["state"] = "waiting_archive_password"
            users[user_id]["pending_archive"] = {"path": str(archive_path), "ext": ext, "name": archive_path.name, "auto": auto_finish}
        else:
            await status_msg.edit_text(f"❌ خطأ فك الضغط:\n`{error}`", reply_markup=build_keyboard(user_id))
        shutil.rmtree(extract_dir, ignore_errors=True)

@bot.on_callback_query(filters.regex(r"^repack_fmt_(zip|7z|rar)$"))
async def repack_format_callback(client, callback_query):
    user = users.get(callback_query.from_user.id, {})
    data = user.get("pending_repack")
    if not data:
        await callback_query.answer("لا توجد ملفات جاهزة لإعادة الضغط.", show_alert=True); return
    data["fmt"] = callback_query.matches[0].group(1)
    await callback_query.answer(f"تم اختيار {data['fmt'].upper()}")

@bot.on_callback_query(filters.regex(r"^repack_rename$"))
async def repack_rename_callback(client, callback_query):
    user_id = callback_query.from_user.id
    if not users.get(user_id, {}).get("pending_repack"):
        await callback_query.answer("لا توجد عملية معلقة.", show_alert=True); return
    users[user_id]["state"] = "waiting_repack_name"
    await callback_query.answer()
    await callback_query.message.reply_text("✏️ أرسل الاسم الجديد بدون امتداد. لو مش عايز تغيّر الاسم اضغط إلغاء العملية أو اكتب /cancel.")

@bot.on_callback_query(filters.regex(r"^repack_password$"))
async def repack_password_callback(client, callback_query):
    user_id = callback_query.from_user.id
    if not users.get(user_id, {}).get("pending_repack"):
        await callback_query.answer("لا توجد عملية معلقة.", show_alert=True); return
    users[user_id]["state"] = "waiting_repack_password"
    await callback_query.answer()
    await callback_query.message.reply_text("🔐 أرسل كلمة المرور الجديدة للأرشيف. لا ترسلها إذا أردت الإلغاء واختيار بدون كلمة مرور.")

@bot.on_callback_query(filters.regex(r"^repack_no_password$"))
async def repack_no_password_callback(client, callback_query):
    data = users.get(callback_query.from_user.id, {}).get("pending_repack")
    if data is not None:
        data["password"] = None
    await callback_query.answer("سيتم إنشاء الأرشيف بدون كلمة مرور.")

@bot.on_callback_query(filters.regex(r"^repack_execute$"))
async def repack_execute_callback(client, callback_query):
    user_id = callback_query.from_user.id
    data = users.get(user_id, {}).get("pending_repack")
    if not data:
        await callback_query.answer("لا توجد ملفات جاهزة.", show_alert=True); return
    await callback_query.answer()
    await execute_repack(client, user_id, callback_query.message)

async def execute_repack(client, user_id, reply_to):
    data = users.get(user_id, {}).get("pending_repack")
    if not data:
        return
    fmt = data.get("fmt", "zip")
    name = data.get("name") or "archive"
    password = data.get("password")
    if fmt == "rar" and password:
        await reply_to.reply_text("⚠️ كلمة المرور غير متاحة لإنشاء RAR هنا. اختر ZIP أو 7z أو أزل كلمة المرور.")
        return

    out_path = Path(data["dir"]).parent / f"{name}.{fmt}"
    status = await reply_to.reply_text("🗜️ جاري إنشاء الأرشيف الجديد...")
    parts = []
    try:
        # هذا المسار مشترك بين السحب المنفرد والمتعدد + فك الحماية.
        # التقسيم يحدث بعد إنشاء الأرشيف النهائي، ولا يغيّر مسارات السحب العادي.
        await create_archive(data["files"], out_path, fmt, password=password)
        final_size = out_path.stat().st_size

        if final_size <= REPACK_MAX_PART_BYTES:
            up_prog = Progress(status, f"{user_id}_repack_up_{int(time.time())}",
                               title="جاري رفع الأرشيف 📤", file_name=out_path.name)
            try:
                await client.send_document(
                    user_id,
                    str(out_path),
                    file_name=out_path.name,
                    caption=f"✅ تم فك الضغط وإعادة الضغط بصيغة {fmt.upper()}\n📦 {out_path.name}\n📊 {format_size(final_size)}",
                    progress=up_prog
                )
            finally:
                up_prog.cleanup()
            part_count = 1
        else:
            await status.edit_text(
                f"✂️ حجم الأرشيف النهائي {format_size(final_size)}، أكبر من 2 GB.\n"
                "جاري تقسيمه إلى أجزاء لا يتجاوز كل جزء 2 GB..."
            )
            split_prog = Progress(status, f"{user_id}_repack_split_{int(time.time())}",
                                  title="جاري التقسيم ✂️", file_name=out_path.name)
            try:
                parts = await asyncio.to_thread(split_file, out_path, REPACK_MAX_PART_BYTES, split_prog.sync_call)
            finally:
                split_prog.cleanup()
            part_count = len(parts)

            for index, part_path in enumerate(parts, 1):
                part_size = part_path.stat().st_size
                up_prog = Progress(status, f"{user_id}_repack_part_{index}_{int(time.time())}",
                                   title=f"جاري رفع الجزء {index}/{part_count} 📤", file_name=part_path.name)
                try:
                    await client.send_document(
                        chat_id=user_id,
                        document=str(part_path),
                        file_name=part_path.name,
                        caption=(
                            f"📦 **{out_path.name}**\n"
                            f"🧩 الجزء **{index}/{part_count}**\n"
                            f"📊 الحجم: `{format_size(part_size)}`\n"
                            "احتفظ بكل الأجزاء في نفس المجلد لإعادة تجميع الأرشيف."
                        ),
                        progress=up_prog
                    )
                finally:
                    up_prog.cleanup()

            # ضم الأجزاء بالترتيب يعيد الملف الأصلي حرفياً.
            ordered_names = [part.name for part in parts]
            copy_expression = "+".join(f'"{item}"' for item in ordered_names)
            windows_command = f'copy /b {copy_expression} "{out_path.name}"'
            linux_command = "cat " + " ".join(f'"{item}"' for item in ordered_names) + f' > "{out_path.name}"'
            await client.send_message(
                user_id,
                "✅ تم إرسال كل أجزاء الأرشيف. لإعادة تجميعه بعد تنزيل الأجزاء كلها في مجلد واحد:\n\n"
                "**Windows (CMD):**\n"
                f'`{windows_command}`\n\n'
                "**Linux / macOS:**\n"
                f'`{linux_command}`\n\n'
                "بعد التجميع سيظهر الملف الأصلي بنفس الصيغة والاسم، ويمكنك فتحه بشكل طبيعي."
            )

        shutil.rmtree(data["dir"], ignore_errors=True)
        source_path = Path(data.get("source", ""))
        if str(source_path) not in ("", "."):
            source_path.unlink(missing_ok=True)
        for part_path in parts:
            part_path.unlink(missing_ok=True)
        out_path.unlink(missing_ok=True)
        users[user_id].pop("pending_repack", None)
        users[user_id]["state"] = None
        await status.edit_text(
            f"✅ تم إنشاء الأرشيف وإرساله بنجاح.\n📦 الصيغة: {fmt.upper()}\n🧩 عدد الملفات المرسلة: {part_count}",
            reply_markup=build_keyboard(user_id)
        )
    except asyncio.CancelledError:
        await safe_edit_text(status, "❌ تم إلغاء العملية. الملفات المؤقتة محفوظة، ويمكنك إعادة المحاولة.")
    except Exception as error:
        # عند فشل رفع أي جزء نحتفظ بالأرشيف والأجزاء والملفات المستخرجة لإعادة المحاولة.
        await status.edit_text(
            f"❌ فشل إنشاء أو إرسال الأرشيف: `{error}`\n"
            "احتفظت بالملفات المؤقتة حتى لا تفقد البيانات. يمكنك المحاولة مرة أخرى."
        )

@bot.on_callback_query(filters.regex(r"^repack_cancel$"))
async def repack_cancel_callback(client, callback_query):
    user_id = callback_query.from_user.id
    data = users.get(user_id, {}).pop("pending_repack", None)
    users.get(user_id, {})["state"] = None
    if data:
        shutil.rmtree(data.get("dir", ""), ignore_errors=True)
        source_path = Path(data.get("source", ""))
        if str(source_path) not in ("", "."):
            source_path.unlink(missing_ok=True)
    await callback_query.answer("تم إلغاء العملية.")
    await callback_query.message.reply_text("تم إلغاء إعادة الضغط.", reply_markup=build_keyboard(user_id))

@bot.on_callback_query(filters.regex("^unzip_file$"))
async def unzip_file_callback(client, callback_query):
    user_id = callback_query.from_user.id
    user = users.get(user_id)
    if not user:
        await callback_query.answer("⚠️ لا يوجد ملف للفك.", show_alert=True)
        return
    # دعم pending_archive (الجديد) و pending_zip (القديم للتوافق)
    arch_info = user.get("pending_archive")
    if not arch_info:
        old_zip = user.get("pending_zip")
        if old_zip:
            arch_info = {"path": old_zip, "ext": ".zip", "name": Path(old_zip).name}
        else:
            await callback_query.answer("⚠️ لا يوجد ملف للفك.", show_alert=True)
            return
    archive_path = Path(arch_info["path"])
    if not archive_path.exists():
        await callback_query.answer("❌ الملف غير موجود.", show_alert=True)
        return
    await callback_query.answer()
    status_msg = await callback_query.message.reply_text("⏳ جاري فك الضغط...")
    user.pop("pending_archive", None)
    user.pop("pending_zip", None)
    user.pop("archive_password", None)
    await do_extract_and_send(client, user_id, archive_path, arch_info["ext"], status_msg)

@bot.on_callback_query(filters.regex("^delete_pending_zip$"))
async def delete_pending_zip_callback(client, callback_query):
    user_id = callback_query.from_user.id
    user = users.get(user_id, {})
    # مسح pending_archive (الجديد)
    arch_info = user.pop("pending_archive", None)
    if arch_info:
        archive_file = Path(arch_info["path"])
        archive_file.unlink(missing_ok=True)
        shutil.rmtree(arch_info.get("job_dir", str(archive_file.parent)), ignore_errors=True)
    # مسح pending_zip (القديم)
    zip_file = user.pop("pending_zip", None)
    if zip_file:
        Path(zip_file).unlink(missing_ok=True)
    user.pop("archive_password", None)
    if users.get(user_id, {}).get("state") == "waiting_archive_password":
        users[user_id]["state"] = None
    await callback_query.answer("🗑️ تم حذف الملف.", show_alert=True)
    await callback_query.message.edit_text("🗑️ تم حذف الأرشيف.", reply_markup=build_keyboard(user_id))

SPLIT_COMPRESS_THRESHOLD = 1900 * 1024 * 1024  # 1.9 GB — فوقه يتقسّم الملفات ويضغط كل جزء لوحده (أقل من حد تيليجرام)

@bot.on_callback_query(filters.regex("^execute_action$"))
async def execute_action_callback(client, callback_query):
    user_id = callback_query.from_user.id
    user = users.get(user_id)
    if not user or not user["files"]:
        await callback_query.answer("⚠️ لا توجد ملفات جاهزة للضغط.", show_alert=True)
        return
    await callback_query.answer()
    total_size = get_user_total_size(user["files"])
    if total_size > MAX_ZIP_SIZE_BYTES:
        await callback_query.message.reply_text("❌ الحجم أكبر من 20GB!")
        return
    # لو مفيش صيغة محددة — اعرض اختيار الصيغة أولاً
    fmt = user.get("compress_fmt")
    if not fmt:
        file_count = len(user["files"])
        total_size = get_user_total_size(user["files"])
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📦 ZIP", callback_data="exec_fmt_zip"),
                InlineKeyboardButton("📁 RAR", callback_data="exec_fmt_rar"),
                InlineKeyboardButton("🗜️ 7z",  callback_data="exec_fmt_7z"),
            ],
        ])
        await callback_query.message.reply_text(
            f"🗜️ **اختر صيغة الضغط:**\n\n"
            f"📁 الملفات: `{file_count}` | 📊 الحجم: `{format_size(total_size)}`\n\n"
            "▪️ **ZIP** — متوافق مع كل الأجهزة\n"
            "▪️ **RAR** — ضغط أقوى (يحتاج WinRAR)\n"
            "▪️ **7z**  — أعلى نسبة ضغط",
            reply_markup=keyboard
        )
        return
    await _do_compress_and_send(client, callback_query.message, user_id, fmt)

@bot.on_callback_query(filters.regex(r"^exec_fmt_(zip|rar|7z)$"))
async def exec_fmt_callback(client, callback_query):
    user_id = callback_query.from_user.id
    user = users.get(user_id)
    if not user or not user["files"]:
        await callback_query.answer("⚠️ لا توجد ملفات.", show_alert=True)
        return
    fmt = callback_query.matches[0].group(1)
    users[user_id]["compress_fmt"] = fmt
    await callback_query.answer()
    await _do_compress_and_send(client, callback_query.message, user_id, fmt)

def _split_file_list(files, threshold=SPLIT_COMPRESS_THRESHOLD):
    """
    تقسيم قائمة الملفات على مجموعات (batches) بحيث حجم كل مجموعة
    لا يتجاوز الحد المحدد — يُستخدم لضغط الملفات الكبيرة على أجزاء.
    """
    batches = []
    current_batch = []
    current_size = 0
    for f in files:
        fsize = Path(f).stat().st_size if Path(f).exists() else 0
        # لو الملف الواحد نفسه أكبر من الحد، ابعته لوحده في batch
        if fsize >= threshold:
            if current_batch:
                batches.append(current_batch)
                current_batch = []
                current_size = 0
            batches.append([f])
        elif current_size + fsize > threshold:
            batches.append(current_batch)
            current_batch = [f]
            current_size = fsize
        else:
            current_batch.append(f)
            current_size += fsize
    if current_batch:
        batches.append(current_batch)
    return batches


async def _do_compress_and_send(client, ref_msg, user_id, fmt):
    """ضغط الملفات وإرسالها — مشترك بين execute_action وexec_fmt"""
    user      = users[user_id]
    files     = user["files"]
    arc_name  = user.get("zip_name", "files")
    folder    = get_user_folder(user_id)
    ext       = f".{fmt}"
    fmt_label = {"zip": "📦 ZIP", "rar": "📁 RAR", "7z": "🗜️ 7z"}[fmt]

    total_size = get_user_total_size(files)
    status_msg = await ref_msg.reply_text(f"⏳ جاري الضغط بصيغة {fmt_label}...")

    try:
        # ── تقسيم الملفات على أجزاء لو إجمالي الحجم أكبر من 2 GB ──
        if total_size > SPLIT_COMPRESS_THRESHOLD and len(files) > 1:
            batches = _split_file_list(files, SPLIT_COMPRESS_THRESHOLD)
        else:
            batches = [files]

        total_batches = len(batches)
        sent_arcs = 0

        for batch_idx, batch_files in enumerate(batches, 1):
            batch_label = f"_{batch_idx}" if total_batches > 1 else ""
            out_path = folder / f"{arc_name}{batch_label}{ext}"

            if total_batches > 1:
                await safe_edit_text(
                    status_msg,
                    f"⏳ جاري ضغط الجزء **{batch_idx} من {total_batches}** ({fmt_label})..."
                )

            await create_archive(batch_files, out_path, fmt)
            arc_size = out_path.stat().st_size

            # تقسيم الأرشيف نفسه لو أكبر من 1.9 GB (حد تيليجرام الفعلي أقل من 2000 MiB)
            upload_parts = await asyncio.to_thread(split_file, out_path, MAX_UPLOAD_PART_BYTES)

            if len(upload_parts) == 1:
                task_id = f"{user_id}_arcup_{int(time.time())}_{batch_idx}"
                prog    = Progress(
                    status_msg, task_id,
                    title=f"رفع {fmt.upper()} {'الجزء ' + str(batch_idx) + '/' + str(total_batches) + ' ' if total_batches > 1 else ''}⬆️",
                    file_name=out_path.name
                )
                caption_txt = (
                    f"{fmt_label} **الجزء {batch_idx} من {total_batches}**\n"
                    f"📊 الحجم: {format_size(arc_size)}\n"
                    f"{'✅ آخر جزء!' if batch_idx == total_batches else f'⏳ تبقى {total_batches - batch_idx} أجزاء...'}"
                ) if total_batches > 1 else (
                    f"{fmt_label} **تم الضغط والإرسال!**\n📊 الحجم: {format_size(arc_size)}"
                )
                try:
                    await client.send_document(
                        chat_id=user_id,
                        document=str(out_path),
                        file_name=out_path.name,
                        caption=caption_txt,
                        progress=prog
                    )
                finally:
                    prog.cleanup()
                    out_path.unlink(missing_ok=True)
                sent_arcs += 1
            else:
                # الأرشيف نفسه أكبر من 1.9 GB — أرسله كأجزاء صغيرة
                await safe_edit_text(
                    status_msg,
                    f"{fmt_label} الجزء {batch_idx} كبير ({format_size(arc_size)})\n"
                    f"🔀 سيتم الإرسال كـ **{len(upload_parts)} أجزاء**..."
                )
                for i, part_path in enumerate(upload_parts, 1):
                    part_size = part_path.stat().st_size
                    task_id   = f"{user_id}_arcup_{int(time.time())}_{batch_idx}_{i}"
                    prog      = Progress(
                        status_msg, task_id,
                        title=f"رفع الجزء {i}/{len(upload_parts)} ⬆️",
                        file_name=part_path.name
                    )
                    try:
                        await client.send_document(
                            chat_id=user_id,
                            document=str(part_path),
                            file_name=part_path.name,
                            caption=(
                                f"{fmt_label} **الجزء {i} من {len(upload_parts)}**\n"
                                f"📊 الحجم: {format_size(part_size)}\n"
                                f"{'✅ آخر جزء!' if i == len(upload_parts) else f'⏳ تبقى {len(upload_parts)-i} أجزاء...'}"
                            ),
                            progress=prog
                        )
                    finally:
                        prog.cleanup()
                        part_path.unlink(missing_ok=True)
                sent_arcs += 1

        clean_user_folder(user_id)
        users[user_id]["files"]        = []
        users[user_id]["compress_fmt"] = None
        summary = (
            f"✅ تم إرسال **{total_batches} أجزاء** بصيغة {fmt.upper()} وتنظيف المجلد!"
            if total_batches > 1 else
            f"✅ تم إرسال الأرشيف {fmt.upper()} وتنظيف المجلد!"
        )
        await status_msg.edit_text(summary, reply_markup=build_keyboard(user_id))
    except Exception as error:
        await status_msg.edit_text(f"❌ خطأ أثناء الضغط:\n`{error}`")

@bot.on_callback_query(filters.regex("^rename_zip$"))
async def rename_callback(client, callback_query):
    user_id = callback_query.from_user.id
    if user_id not in users: users[user_id] = {"files": [], "zip_name": "files", "state": None, "auth": {}, "mode": "zip"}
    users[user_id]["state"] = "waiting_for_name"
    await callback_query.answer()
    await callback_query.message.reply_text("✏️ أرسل اسم الـ ZIP الجديد (بدون .zip):")

@bot.on_callback_query(filters.regex("^clear$"))
async def clear_callback(client, callback_query):
    user_id = callback_query.from_user.id
    clean_user_folder(user_id, keep_pending=False)
    if user_id in users:
        users[user_id]["files"] = []
        for _k in ("pending_multi_repack", "pending_archive", "pending_repack"):
            users[user_id].pop(_k, None)
    await callback_query.answer("🗑️ تم مسح الملفات.", show_alert=True)

@bot.on_callback_query(filters.regex("^restart$"))
async def restart_callback(client, callback_query):
    actual_user_id = callback_query.from_user.id
    clean_user_folder(actual_user_id)
    # إعادة البدء تمسح الملفات والحالة المؤقتة فقط، وتحافظ على وضع السحب الذي اختاره المستخدم.
    previous = users.get(actual_user_id, {})
    selected_mode = previous.get("mode", "zip")
    selected_fmt = previous.get("compress_fmt")
    users[actual_user_id] = {
        "files": [], "zip_name": "files", "state": None, "auth": {},
        "mode": selected_mode, "compress_fmt": selected_fmt
    }
    # لا نفقد أرشيفاً ينتظر كلمة المرور بسبب الضغط على تحديث/إلغاء.
    for _k in ("pending_multi_repack", "pending_archive", "pending_repack"):
        if previous.get(_k):
            users[actual_user_id][_k] = previous[_k]
    await callback_query.answer("🔄 تم التحديث مع الاحتفاظ بوضع السحب المختار.")
    await show_start_message(client, actual_user_id, callback_query.from_user.first_name)

# ══════════════════════════════════════════════
#  إضافة / إزالة صورة غلاف (Thumbnail) للفيديو
# ══════════════════════════════════════════════

async def extract_first_frame(video_path: Path, out_path: Path) -> bool:
    """استخرج أول فريم من الفيديو بـ ffmpeg كصورة thumbnail"""
    try:
        proc = await asyncio.create_subprocess_exec(
            FFMPEG_BIN, "-y", "-i", str(video_path),
            "-ss", "00:00:01", "-vframes", "1",
            "-vf", "scale=320:-1",
            str(out_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()
        return out_path.exists() and out_path.stat().st_size > 0
    except Exception:
        return False

async def embed_thumbnail(video_path: Path, thumb_path: Path, out_path: Path) -> bool:
    """دمج صورة غلاف مع الفيديو بـ ffmpeg"""
    try:
        proc = await asyncio.create_subprocess_exec(
            FFMPEG_BIN, "-y",
            "-i", str(video_path),
            "-i", str(thumb_path),
            "-map", "0", "-map", "1",
            "-c", "copy",
            "-disposition:v:1", "attached_pic",
            str(out_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()
        return out_path.exists() and out_path.stat().st_size > 0
    except Exception:
        return False

_VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".m4v", ".webm", ".avi", ".ts", ".3gp"}
_MIME_TO_EXT = {
    "video/mp4": ".mp4", "video/x-matroska": ".mkv", "video/quicktime": ".mov",
    "video/webm": ".webm", "video/x-msvideo": ".avi", "video/mp2t": ".ts", "video/3gpp": ".3gp",
}

def _video_name_with_ext(message, file_name):
    """فيديوهات تيليجرام كثيراً بلا اسم ملف (file_123)، وffmpeg لا يستطيع اختيار صيغة الإخراج بدون امتداد."""
    if Path(file_name).suffix.lower() in _VIDEO_EXTS:
        return file_name
    mime = ""
    if message.video and getattr(message.video, "mime_type", None):
        mime = message.video.mime_type
    elif message.document and message.document.mime_type:
        mime = message.document.mime_type
    return file_name + _MIME_TO_EXT.get(mime, ".mp4")

LAST_FFMPEG_ERROR = ""

async def _run_ffmpeg(*args) -> bool:
    """يشغّل ffmpeg ويحفظ آخر سطور الخطأ للتشخيص بدل إخفائها."""
    global LAST_FFMPEG_ERROR
    proc = await asyncio.create_subprocess_exec(
        FFMPEG_BIN, *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    LAST_FFMPEG_ERROR = (err or b"").decode("utf-8", "ignore").strip()[-300:]
    if proc.returncode != 0:
        print(f"⚠️ ffmpeg rc={proc.returncode}: {LAST_FFMPEG_ERROR[-200:]}")
    return proc.returncode == 0

async def remove_thumbnail(video_path: Path, out_path: Path) -> bool:
    """إزالة صورة الغلاف (attached_pic) من الفيديو بدون إعادة ترميز."""
    global LAST_FFMPEG_ERROR
    try:
        # 0:V = مسارات الفيديو الحقيقية فقط (يستثني صور الغلاف)، وباقي المسارات تُنسخ كما هي.
        ok = await _run_ffmpeg(
            "-y", "-i", str(video_path),
            "-map", "0:V", "-map", "0:a?", "-map", "0:s?",
            "-c", "copy", str(out_path)
        )
        if not ok:
            # محاولة ثانية بدون الترجمات (بعض الحاويات لا تقبل نسخ مسارات الترجمة)
            Path(out_path).unlink(missing_ok=True)
            ok = await _run_ffmpeg(
                "-y", "-i", str(video_path),
                "-map", "0:V", "-map", "0:a?",
                "-c", "copy", str(out_path)
            )
        return ok and out_path.exists() and out_path.stat().st_size > 0
    except FileNotFoundError:
        LAST_FFMPEG_ERROR = "ffmpeg غير مثبت على السيرفر"
        print("❌ ffmpeg غير موجود:", FFMPEG_BIN)
        return False
    except Exception as e:
        LAST_FFMPEG_ERROR = f"{type(e).__name__}: {e}"[:300]
        return False

# ── /addthumb ──────────────────────────────────
@bot.on_message(filters.command("addthumb") & filters.private)
async def addthumb_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    users[user_id]["state"] = "waiting_thumb_video"
    users[user_id]["thumb_data"] = {}
    await message.reply_text(
        "🖼️ **إضافة صورة غلاف للفيديو**\n\n"
        "الخطوة **1 من 2**: أرسل الفيديو الذي تريد إضافة الغلاف له.\n\n"
        "❌ للإلغاء: /cancel"
    )

# ── /removethumb ───────────────────────────────
@bot.on_message(filters.command("removethumb") & filters.private)
async def removethumb_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    users[user_id]["state"] = "waiting_removethumb_video"
    users[user_id]["thumb_data"] = {}
    await message.reply_text(
        "🗑️ **إزالة صورة غلاف الفيديو**\n\n"
        "أرسل الفيديو الذي تريد إزالة صورة الغلاف منه.\n\n"
        "❌ للإلغاء: /cancel"
    )

# ── استقبال الفيديو: handler موحد (ضغط الفيديو + thumb + أرشيف) ──
@bot.on_message((filters.video | filters.audio | filters.document) & filters.private)
async def receive_video_unified(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    state = users[user_id].get("state")

    # ── تحويل ثم ضغط ملف فيديو/صوت ──
    if state == "waiting_convert_compress_file":
        mime = (getattr(getattr(message, "document", None), "mime_type", None) or "")
        is_video = bool(message.video) or mime.startswith("video/")
        is_audio = bool(message.audio) or mime.startswith("audio/")
        if not (is_video or is_audio):
            await message.reply_text("⚠️ أرسل ملف فيديو أو صوت فقط.")
            return
        fname = get_media_file_name(message, message.id)
        users[user_id]["convert_compress_data"] = {"message": message, "file_name": fname}
        users[user_id]["state"] = "waiting_convert_compress_format"
        formats = ([InlineKeyboardButton("MP4", callback_data="ccfmt_mp4"), InlineKeyboardButton("MKV", callback_data="ccfmt_mkv"), InlineKeyboardButton("WEBM", callback_data="ccfmt_webm")] if is_video else [InlineKeyboardButton("MP3", callback_data="ccfmt_mp3"), InlineKeyboardButton("AAC", callback_data="ccfmt_aac"), InlineKeyboardButton("WAV", callback_data="ccfmt_wav")])
        await message.reply_text("اختر صيغة الإخراج:", reply_markup=InlineKeyboardMarkup([formats, [InlineKeyboardButton("❌ إلغاء", callback_data="ccfmt_cancel")]]))
        return

    # ── انتظار فيديو لضغط الحجم ──
    if state == "waiting_compress_video":
        is_vid = bool(message.video)
        is_vid_doc = (
            message.document and
            message.document.mime_type and
            message.document.mime_type.startswith("video/")
        )
        if not is_vid and not is_vid_doc:
            await message.reply_text("⚠️ أرسل فيديو من فضلك أو رابط تيليجرام.")
            return
        file_name = get_media_file_name(message, message.id)
        file_size = get_media_size(message) or 0
        users[user_id]["cvideo_data"] = {
            "message":   message,
            "file_name": file_name,
            "file_size": file_size,
            "source":    "upload"
        }
        users[user_id]["state"] = "waiting_compress_quality"
        await _ask_compress_quality(client, message, user_id, file_name, file_size)
        return

    # ── انتظار فيديو لـ addthumb ──
    if state == "waiting_thumb_video":
        # تحقق إن المرسل فيديو فعلاً
        is_video = bool(message.video)
        is_video_doc = (
            message.document and
            message.document.mime_type and
            message.document.mime_type.startswith("video/")
        )
        if not is_video and not is_video_doc:
            await message.reply_text("⚠️ أرسل فيديو من فضلك.")
            return

        folder = get_user_folder(user_id)
        file_name = _video_name_with_ext(message, get_media_file_name(message, message.id))
        dest = folder / file_name
        status_msg = await message.reply_text("⬇️ جاري تحميل الفيديو...")
        task_id = f"{user_id}_thumbvid_{int(time.time())}"
        prog = Progress(status_msg, task_id, title="تحميل الفيديو ⬇️", file_name=file_name)
        await client.download_media(message=message, file_name=str(dest), progress=prog)
        prog.cleanup()

        users[user_id]["thumb_data"]["video_path"] = str(dest)
        users[user_id]["thumb_data"]["video_name"] = file_name
        users[user_id]["state"] = "waiting_thumb_image"
        await status_msg.edit_text(
            f"✅ تم استلام الفيديو: `{file_name}`\n\n"
            "الخطوة **2 من 2**: أرسل الآن صورة الغلاف (Photo)."
        )
        return

    # ── انتظار فيديو لـ removethumb ──
    if state == "waiting_removethumb_video":
        is_video = bool(message.video)
        is_video_doc = (
            message.document and
            message.document.mime_type and
            message.document.mime_type.startswith("video/")
        )
        if not is_video and not is_video_doc:
            await message.reply_text("⚠️ أرسل فيديو من فضلك.")
            return

        folder = get_user_folder(user_id)
        file_name = _video_name_with_ext(message, get_media_file_name(message, message.id))
        dest = folder / file_name
        status_msg = await message.reply_text("⬇️ جاري تحميل الفيديو...")
        task_id = f"{user_id}_rmthumb_{int(time.time())}"
        prog = Progress(status_msg, task_id, title="تحميل الفيديو ⬇️", file_name=file_name)
        await client.download_media(message=message, file_name=str(dest), progress=prog)
        prog.cleanup()

        users[user_id]["state"] = None
        await status_msg.edit_text("⚙️ جاري إزالة صورة الغلاف...")

        out_name = f"nothumb_{file_name}"
        out_path = folder / out_name
        ok = await remove_thumbnail(dest, out_path)
        dest.unlink(missing_ok=True)

        if not ok:
            _why = LAST_FFMPEG_ERROR.splitlines()[-1][:160] if LAST_FFMPEG_ERROR else "لا يوجد خطأ مسجل"
            await status_msg.edit_text(
                "❌ فشل إزالة الغلاف. تأكد إن الملف فيديو صحيح.\n\n"
                f"🔧 ffmpeg: `{FFMPEG_BIN}`\n"
                f"السبب: `{_why}`"
            )
            return

        await status_msg.edit_text("⬆️ جاري رفع الفيديو بدون غلاف...")
        task_id2 = f"{user_id}_rmthumbup_{int(time.time())}"
        prog2 = Progress(status_msg, task_id2, title="رفع الفيديو ⬆️", file_name=out_name)
        try:
            await client.send_video(
                chat_id=user_id,
                video=str(out_path),
                file_name=file_name,
                caption="✅ تم إزالة صورة الغلاف.",
                progress=prog2
            )
        except Exception:
            await client.send_document(
                chat_id=user_id,
                document=str(out_path),
                file_name=file_name,
                caption="✅ تم إزالة صورة الغلاف.",
                progress=prog2
            )
        finally:
            prog2.cleanup()
            out_path.unlink(missing_ok=True)
        await status_msg.delete()
        return

@bot.on_message(filters.photo & filters.private)
async def receive_photo_for_thumb(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    state = users[user_id].get("state")

    if state != "waiting_thumb_image":
        return  # مش في سياق addthumb — تجاهل

    thumb_data = users[user_id].get("thumb_data", {})
    video_path = thumb_data.get("video_path")
    video_name = thumb_data.get("video_name", "video.mp4")

    if not video_path or not Path(video_path).exists():
        users[user_id]["state"] = None
        await message.reply_text("❌ الفيديو غير موجود. ابدأ من جديد بـ /addthumb")
        return

    folder = get_user_folder(user_id)
    thumb_path = folder / f"thumb_{message.id}.jpg"
    status_msg = await message.reply_text("⬇️ جاري تحميل الصورة...")

    await client.download_media(message=message, file_name=str(thumb_path))

    users[user_id]["state"] = None
    users[user_id]["thumb_data"] = {}

    await status_msg.edit_text("⚙️ جاري دمج صورة الغلاف مع الفيديو...")

    stem = Path(video_name).stem
    suffix = Path(video_name).suffix or ".mp4"
    out_name = f"{stem}_thumb{suffix}"
    out_path = folder / out_name

    ok = await embed_thumbnail(Path(video_path), thumb_path, out_path)
    Path(video_path).unlink(missing_ok=True)
    thumb_path.unlink(missing_ok=True)

    if not ok:
        await status_msg.edit_text("❌ فشل دمج صورة الغلاف. تأكد إن الملف فيديو صحيح.")
        return

    await status_msg.edit_text("⬆️ جاري رفع الفيديو مع الغلاف الجديد...")
    task_id = f"{user_id}_thumbup_{int(time.time())}"
    prog = Progress(status_msg, task_id, title="رفع الفيديو ⬆️", file_name=out_name)
    try:
        await client.send_video(
            chat_id=user_id,
            video=str(out_path),
            file_name=video_name,
            caption="✅ تم إضافة صورة الغلاف بنجاح! 🖼️",
            progress=prog
        )
    except Exception:
        await client.send_document(
            chat_id=user_id,
            document=str(out_path),
            file_name=video_name,
            caption="✅ تم إضافة صورة الغلاف بنجاح! 🖼️",
            progress=prog
        )
    finally:
        prog.cleanup()
        out_path.unlink(missing_ok=True)
    await status_msg.delete()

# ══════════════════════════════════════════════
#  ضغط حجم الفيديو (Video Compress)
# ══════════════════════════════════════════════

# جودة الضغط: (label, crf, preset, وصف)
VIDEO_QUALITY_PRESETS = {
    "high":   ("🟢 عالية",    18, "slow",   "جودة عالية — ضغط خفيف (~60-70% من الأصل)"),
    "medium": ("🟡 متوسطة",   26, "medium", "توازن جيد — ضغط متوسط (~40-50% من الأصل)"),
    "low":    ("🔴 منخفضة",   34, "fast",   "ضغط قوي — جودة مقبولة (~20-30% من الأصل)"),
    "custom": ("⚙️ مخصصة",   None, None,   "أدخل قيمة CRF يدوياً (0=بدون فقد، 51=أدنى جودة)"),
}

def _find_bin(name: str) -> str:
    """ابحث عن binary في متغيرات البيئة ثم PATH ثم مسارات شائعة."""
    import shutil
    # أولاً: متغيرات البيئة (FFMPEG_BINARY / FFPROBE_BINARY)
    env_key = f"{name.upper()}_BINARY"
    env_val = os.environ.get(env_key, "")
    if env_val and Path(env_val).exists():
        return env_val
    # ثانياً: PATH
    found = shutil.which(name)
    if found:
        return found
    # ثالثاً: مسارات شائعة
    common = [
        f"/usr/bin/{name}", f"/usr/local/bin/{name}",
        f"/opt/homebrew/bin/{name}", f"/snap/bin/{name}",
        f"/usr/ffmpeg/bin/{name}", f"/home/user/bin/{name}",
    ]
    for p in common:
        if Path(p).exists():
            return p
    return name  # fallback — نحاول بالاسم

FFMPEG_BIN  = _find_bin("ffmpeg")
FFPROBE_BIN = _find_bin("ffprobe")
print(f"✅ ffmpeg  → {FFMPEG_BIN}")
print(f"✅ ffprobe → {FFPROBE_BIN}")

def _get_video_info(video_path: Path) -> dict:
    """استخرج معلومات الفيديو بـ ffprobe"""
    import json, subprocess
    try:
        result = subprocess.run(
            [
                FFPROBE_BIN, "-v", "quiet", "-print_format", "json",
                "-show_streams", "-show_format", str(video_path)
            ],
            capture_output=True, text=True, timeout=30
        )
        data = json.loads(result.stdout)
        fmt  = data.get("format", {})
        duration = float(fmt.get("duration", 0))
        size     = int(fmt.get("size", 0))
        # استخرج الـ video stream
        vstream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
        width   = vstream.get("width", 0)
        height  = vstream.get("height", 0)
        codec   = vstream.get("codec_name", "unknown")
        return {"duration": duration, "size": size, "width": width, "height": height, "codec": codec}
    except Exception:
        return {}

async def compress_video_ffmpeg(
    input_path: Path,
    output_path: Path,
    crf: int = 26,
    preset: str = "medium",
    progress_cb=None
) -> tuple:
    """
    ضغط الفيديو بـ ffmpeg مع H.264 + AAC.
    progress_cb(current_seconds, total_seconds) يُستدعى كل ثانية تقريباً.
    يرجع (True, "") عند النجاح أو (False, "رسالة الخطأ") عند الفشل.
    """
    try:
        info = await asyncio.to_thread(_get_video_info, input_path)
        total_dur = info.get("duration", 0)

        # ملف مؤقت لـ faststart (يُحذف تلقائياً بعد الانتهاء)
        tmp_output = output_path.with_suffix(".tmp.mp4")

        # اختر preset حسب حجم الفيديو
        input_size = input_path.stat().st_size
        if input_size < 50 * 1024 * 1024:        # أقل من 50MB → medium
            auto_preset = "medium"
        elif input_size < 200 * 1024 * 1024:     # أقل من 200MB → fast
            auto_preset = "fast"
        else:                                     # أكبر → veryfast
            auto_preset = "veryfast"

        # لو المستخدم حدد preset يدوياً استخدمه، غير كده استخدم التلقائي
        effective_preset = preset if preset != "medium" else auto_preset

        cmd = [
            FFMPEG_BIN, "-y",
            "-i", str(input_path),
            "-c:v", "libx264",
            "-crf", str(crf),
            "-preset", effective_preset,
            "-c:a", "aac",
            "-b:a", "128k",
            "-threads", "2",
            "-max_muxing_queue_size", "1024",
            "-progress", "pipe:1",
            "-nostats",
            str(tmp_output)
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        # اقرأ stdout (progress) و stderr بالتوازي حتى ينتهي ffmpeg
        stderr_chunks = []

        async def read_stderr():
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                stderr_chunks.append(chunk)

        async def read_stdout():
            cur_time = 0.0
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                line = line.decode(errors="ignore").strip()
                if line.startswith("out_time_ms="):
                    try:
                        ms_val = line.split("=")[1].strip()
                        if ms_val not in ("N/A", ""):
                            cur_time = int(ms_val) / 1_000_000
                            if progress_cb and total_dur > 0:
                                progress_cb(cur_time, total_dur)
                    except Exception:
                        pass
                elif line == "progress=end":
                    if progress_cb and total_dur > 0:
                        progress_cb(total_dur, total_dur)

        # شغّل القراءتين بالتوازي وانتظر ffmpeg يخلص تماماً
        await asyncio.gather(read_stdout(), read_stderr())
        returncode = await proc.wait()

        stderr_text = b"".join(stderr_chunks).decode(errors="ignore")[-1000:]

        print(f"[ffmpeg] returncode={returncode}")
        print(f"[ffmpeg] tmp_output exists={tmp_output.exists()}, size={tmp_output.stat().st_size if tmp_output.exists() else 0}")
        print(f"[ffmpeg] stderr tail:\n{stderr_text[-500:]}")

        if returncode != 0 or not tmp_output.exists() or tmp_output.stat().st_size == 0:
            tmp_output.unlink(missing_ok=True)
            err_lines = [l.strip() for l in stderr_text.splitlines() if l.strip()]
            real_errors = [l for l in err_lines if any(
                kw in l.lower() for kw in ("error", "invalid", "failed", "no such", "unable", "cannot")
            )]
            err_summary = real_errors[-3:] if real_errors else err_lines[-3:] if err_lines else [f"ffmpeg خرج بكود: {returncode}"]
            return False, "\n".join(err_summary)

        # خطوة faststart منفصلة (تحريك moov atom للبداية)
        fs_stderr = []
        try:
            fs_proc = await asyncio.create_subprocess_exec(
                FFMPEG_BIN, "-y",
                "-i", str(tmp_output),
                "-c", "copy",
                "-movflags", "+faststart",
                str(output_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE
            )
            fs_out, fs_err = await fs_proc.communicate()
            if fs_proc.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                tmp_output.unlink(missing_ok=True)
                return True, ""
            else:
                # faststart فشل — استخدم الملف بدونه (يشتغل بس بطيء)
                tmp_output.rename(output_path)
                return True, ""
        except Exception:
            # faststart فشل — استخدم الملف بدونه
            if tmp_output.exists():
                tmp_output.rename(output_path)
            return True, ""

    except FileNotFoundError:
        return False, f"ffmpeg غير موجود في المسار: `{FFMPEG_BIN}`\nشغّل: `apt install ffmpeg`"
    except Exception as e:
        return False, str(e)


# ── تحويل ثم ضغط الملفات (فيديو/صوت) ─────────────────────
@bot.on_message(filters.command("convertcompress") & filters.private)
async def convert_compress_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    users[user_id]["state"] = "waiting_convert_compress_file"
    await message.reply_text(
        "🔄 **تحويل ثم ضغط ملف**\n\n"
        "أرسل ملف فيديو أو صوت (أو مستند يحتوي عليه).\n"
        "بعد استلامه اختر الصيغة المطلوبة، وسيتم التحويل مع ضغط مناسب تلقائيًا.\n\n"
        "🎬 فيديو: MP4 / MKV / WEBM\n🎵 صوت: MP3 / AAC / WAV\n"
        "❌ للإلغاء: /cancel"
    )

@bot.on_callback_query(filters.regex("^convert_compress_btn$"))
async def convert_compress_btn_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    users[user_id]["state"] = "waiting_convert_compress_file"
    await callback_query.answer()
    await callback_query.message.reply_text(
        "🔄 **تحويل ثم ضغط ملف**\n\nأرسل ملف فيديو أو صوت، وبعد استلامه اختر الصيغة المطلوبة.\n"
        "🎬 فيديو: MP4 / MKV / WEBM\n🎵 صوت: MP3 / AAC / WAV\n\n❌ للإلغاء: /cancel"
    )

@bot.on_callback_query(filters.regex("^ccfmt_cancel$"))
async def convert_compress_cancel_callback(client, callback_query):
    users.get(callback_query.from_user.id, {}).update({"state": None, "convert_compress_data": {}})
    await callback_query.answer("تم الإلغاء")
    await callback_query.message.edit_reply_markup(reply_markup=None)

@bot.on_callback_query(filters.regex(r"^ccfmt_(mp4|mkv|webm|mp3|aac|wav)$"))
async def convert_compress_format_callback(client, callback_query):
    import subprocess
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    data = users[user_id].get("convert_compress_data") or {}
    msg = data.get("message")
    if not msg:
        await callback_query.answer("انتهت بيانات الملف. ابدأ من جديد.", show_alert=True)
        return
    fmt = callback_query.matches[0].group(1)
    await callback_query.answer("بدأ التحويل والضغط")
    users[user_id]["state"] = None
    status = await callback_query.message.reply_text("⬇️ جاري تنزيل الملف...")
    folder = get_user_folder(user_id)
    stamp = int(time.time())
    source_name = data.get("file_name") or f"media_{stamp}"
    ext = Path(source_name).suffix or (".mp4" if fmt in {"mp4","mkv","webm"} else ".mp3")
    input_path = folder / f"cc_input_{stamp}{ext}"
    output_path = folder / f"converted_{stamp}.{fmt}"
    try:
        downloaded = await client.download_media(msg, file_name=str(input_path))
        if not downloaded:
            raise RuntimeError("تعذر تنزيل الملف من تيليجرام")
        input_path = Path(downloaded)
        if fmt == "mp4":
            cmd = [FFMPEG_BIN, "-y", "-i", str(input_path), "-c:v", "libx264", "-crf", "28", "-preset", "medium", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(output_path)]
        elif fmt == "mkv":
            cmd = [FFMPEG_BIN, "-y", "-i", str(input_path), "-c:v", "libx264", "-crf", "28", "-preset", "medium", "-c:a", "aac", "-b:a", "128k", str(output_path)]
        elif fmt == "webm":
            cmd = [FFMPEG_BIN, "-y", "-i", str(input_path), "-c:v", "libvpx-vp9", "-crf", "35", "-b:v", "0", "-c:a", "libopus", "-b:a", "96k", str(output_path)]
        elif fmt == "mp3":
            cmd = [FFMPEG_BIN, "-y", "-i", str(input_path), "-vn", "-c:a", "libmp3lame", "-b:a", "128k", str(output_path)]
        elif fmt == "aac":
            cmd = [FFMPEG_BIN, "-y", "-i", str(input_path), "-vn", "-c:a", "aac", "-b:a", "128k", str(output_path)]
        else:
            cmd = [FFMPEG_BIN, "-y", "-i", str(input_path), "-vn", "-c:a", "pcm_s16le", str(output_path)]
        await safe_edit_text(status, "⚙️ جاري التحويل والضغط...")
        result = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=7200)
        if result.returncode != 0 or not output_path.exists():
            raise RuntimeError((result.stderr or "فشل FFmpeg")[-1200:])
        old_size, new_size = input_path.stat().st_size, output_path.stat().st_size
        await client.send_document(user_id, str(output_path), caption=f"✅ تم التحويل والضغط إلى {fmt.upper()}\n📉 الحجم قبل: {format_size(old_size)}\n📦 الحجم بعد: {format_size(new_size)}")
        await status.delete()
    except Exception as e:
        await safe_edit_text(status, f"❌ تعذر إتمام التحويل: `{str(e)[:900]}`")
    finally:
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        users[user_id]["convert_compress_data"] = {}

# ── /compressvideo command ────────────────────────────────
@bot.on_message(filters.command("compressvideo") & filters.private)
async def compressvideo_command(client, message):
    user_id = message.from_user.id
    ensure_user(user_id)
    users[user_id]["state"]       = "waiting_compress_video"
    users[user_id]["cvideo_data"] = {}
    await message.reply_text(
        "🎬 **ضغط حجم الفيديو**\n\n"
        "أرسل الفيديو الذي تريد ضغطه **مباشرة** هنا،\n"
        "أو أرسل **رابط تيليجرام** لفيديو في قناة.\n\n"
        "📌 الصيغ المدعومة: MP4 • MKV • AVI • MOV • وأي فيديو آخر\n"
        "🔧 يستخدم ffmpeg مع H.264 للضغط\n\n"
        "❌ للإلغاء: /cancel"
    )

# ── زر ضغط الفيديو من الكيبورد الرئيسي ──────────────────
@bot.on_callback_query(filters.regex("^compress_video_btn$"))
async def compress_video_btn_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    users[user_id]["state"]        = "waiting_compress_video"
    users[user_id]["cvideo_data"]  = {}
    await callback_query.answer()
    await callback_query.message.reply_text(
        "🎬 **ضغط حجم الفيديو**\n\n"
        "أرسل الفيديو الذي تريد ضغطه **مباشرة** هنا،\n"
        "أو أرسل **رابط تيليجرام** لفيديو في قناة.\n\n"
        "📌 الصيغ المدعومة: MP4 • MKV • AVI • MOV • وأي فيديو آخر\n"
        "🔧 يستخدم ffmpeg مع H.264 للضغط\n\n"
        "❌ للإلغاء: /cancel"
    )

    # ── receive_video_for_compress placeholder (الـ handler الموحد في الأسفل) ──


async def _ask_compress_quality(client, ref_msg, user_id, file_name, file_size):
    """اعرض اختيار جودة الضغط"""
    size_txt = format_size(file_size) if file_size else "غير معروف"
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🟢 عالية",    callback_data="cvq_high"),
            InlineKeyboardButton("🟡 متوسطة",   callback_data="cvq_medium"),
            InlineKeyboardButton("🔴 منخفضة",   callback_data="cvq_low"),
        ],
        [InlineKeyboardButton("⚙️ مخصصة (CRF يدوي)", callback_data="cvq_custom")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="cvq_cancel")],
    ])
    await ref_msg.reply_text(
        f"🎬 **تم استلام الفيديو!**\n\n"
        f"📄 الاسم: `{file_name}`\n"
        f"📊 الحجم: `{size_txt}`\n\n"
        f"اختر **جودة الضغط**:\n\n"
        f"🟢 **عالية** (CRF 18) — جودة ممتازة، ضغط خفيف\n"
        f"🟡 **متوسطة** (CRF 26) — توازن جودة وحجم ✅ مُوصى به\n"
        f"🔴 **منخفضة** (CRF 34) — ضغط قوي، جودة مقبولة\n"
        f"⚙️ **مخصصة** — أدخل قيمة CRF يدوياً (0–51)",
        reply_markup=keyboard
    )


@bot.on_callback_query(filters.regex(r"^cvq_(high|medium|low|custom|cancel)$"))
async def compress_quality_callback(client, callback_query):
    user_id = callback_query.from_user.id
    ensure_user(user_id)
    choice = callback_query.matches[0].group(1)

    if choice == "cancel":
        users[user_id]["state"] = None
        users[user_id]["cvideo_data"] = {}
        await callback_query.answer("❌ تم الإلغاء.")
        await callback_query.message.edit_reply_markup(reply_markup=None)
        return

    cvideo = users[user_id].get("cvideo_data", {})
    if not cvideo:
        await callback_query.answer("⚠️ لا يوجد فيديو. ابدأ من جديد.", show_alert=True)
        return

    await callback_query.answer()

    if choice == "custom":
        users[user_id]["state"]             = "waiting_compress_crf"
        users[user_id]["cvideo_data"]["quality"] = "custom"
        await callback_query.message.reply_text(
            "⚙️ **CRF مخصص**\n\n"
            "أرسل قيمة CRF (رقم من 0 إلى 51):\n"
            "▪️ `0` — بدون فقدان جودة (ملف كبير جداً)\n"
            "▪️ `18` — جودة عالية جداً\n"
            "▪️ `26` — متوسط ✅\n"
            "▪️ `34` — ضغط قوي\n"
            "▪️ `51` — أدنى جودة (ملف صغير جداً)\n\n"
            "❌ للإلغاء: /cancel"
        )
        return

    # جودة جاهزة — ابدأ الضغط
    label, crf, preset, _ = VIDEO_QUALITY_PRESETS[choice]
    users[user_id]["cvideo_data"]["quality"] = choice
    users[user_id]["cvideo_data"]["crf"]     = crf
    users[user_id]["cvideo_data"]["preset"]  = preset
    users[user_id]["state"] = None

    status_msg = await callback_query.message.reply_text(
        f"⬇️ جاري تحميل الفيديو..."
    )
    await _do_video_compress(client, user_id, status_msg)


@bot.on_message(filters.text & filters.private)
async def handle_compress_crf_input(client, message):
    """استقبال قيمة CRF المخصصة — يُدمج مع handle_text"""
    user_id = message.from_user.id
    ensure_user(user_id)
    if users[user_id].get("state") != "waiting_compress_crf":
        return  # مش حالتنا — نتجاهل (handle_text يمسكه)

    text = message.text.strip()
    if not text.isdigit() or not (0 <= int(text) <= 51):
        await message.reply_text("⚠️ أرسل رقم صحيح بين 0 و 51.")
        return

    crf = int(text)
    users[user_id]["cvideo_data"]["crf"]    = crf
    users[user_id]["cvideo_data"]["preset"] = "medium"
    users[user_id]["state"] = None

    status_msg = await message.reply_text(f"⬇️ جاري تحميل الفيديو... (CRF={crf})")
    await _do_video_compress(client, user_id, status_msg)


async def _do_video_compress(client, user_id, status_msg):
    """تحميل الفيديو → ضغطه → رفعه"""
    cvideo  = users[user_id].get("cvideo_data", {})
    folder  = get_user_folder(user_id)
    source  = cvideo.get("source", "upload")
    crf     = cvideo.get("crf", 26)
    preset  = cvideo.get("preset", "medium")
    file_name = cvideo.get("file_name", "video.mp4")

    input_path  = folder / f"cvinput_{int(time.time())}_{file_name}"
    stem        = Path(file_name).stem
    output_name = f"{stem}_compressed.mp4"
    output_path = folder / output_name

    try:
        # ── تحميل الفيديو ──
        if source == "upload":
            orig_msg = cvideo.get("message")
            if not orig_msg:
                await safe_edit_text(status_msg, "❌ الرسالة غير موجودة، ابدأ من جديد.")
                return
            task_id = f"{user_id}_cvdl_{int(time.time())}"
            dl_prog = Progress(status_msg, task_id, title="تحميل ⬇️", file_name=file_name)
            try:
                await client.download_media(
                    message=orig_msg,
                    file_name=str(input_path),
                    progress=dl_prog
                )
            finally:
                dl_prog.cleanup()
        elif source == "link":
            fetch_client = cvideo.get("fetch_client", client)
            orig_msg     = cvideo.get("tg_message")
            if not orig_msg:
                await safe_edit_text(status_msg, "❌ لم أجد الرسالة، ابدأ من جديد.")
                return
            task_id = f"{user_id}_cvdl_{int(time.time())}"
            dl_prog = Progress(status_msg, task_id, title="تحميل ⬇️", file_name=file_name)
            try:
                await fetch_client.download_media(
                    message=orig_msg,
                    file_name=str(input_path),
                    progress=dl_prog
                )
            finally:
                dl_prog.cleanup()
        else:
            await safe_edit_text(status_msg, "❌ مصدر غير معروف.")
            return

        if not input_path.exists() or input_path.stat().st_size == 0:
            await safe_edit_text(status_msg, "❌ فشل تحميل الفيديو.")
            return

        orig_size = input_path.stat().st_size

        # ── الحصول على معلومات الفيديو ──
        info = await asyncio.to_thread(_get_video_info, input_path)
        total_dur = info.get("duration", 0)
        w, h = info.get("width", 0), info.get("height", 0)
        res_txt = f"{w}×{h}" if w and h else "غير معروف"

        await safe_edit_text(
            status_msg,
            f"⚙️ **جاري ضغط الفيديو...**\n\n"
            f"📄 `{file_name}`\n"
            f"📐 الدقة: `{res_txt}` | ⏱ المدة: `{int(total_dur)}ث`\n"
            f"📊 الحجم الأصلي: `{format_size(orig_size)}`\n"
            f"🔧 CRF: `{crf}` | Preset: `{preset}`\n\n"
            f"[⬜⬜⬜⬜⬜⬜⬜⬜⬜⬜] `0%`"
        )

        # ── Progress callback للضغط ──
        last_prog_update = [0.0]

        _compress_loop = asyncio.get_running_loop()

        def ffmpeg_progress(cur_sec, tot_sec):
            now = time.time()
            if now - last_prog_update[0] < 4:
                return
            last_prog_update[0] = now
            pct    = cur_sec / tot_sec * 100 if tot_sec > 0 else 0
            filled = int(pct / 10)
            bar    = "🟩" * filled + "⬜" * (10 - filled)
            eta    = int((tot_sec - cur_sec))
            text   = (
                f"⚙️ **جاري ضغط الفيديو...**\n\n"
                f"📄 `{file_name}`\n"
                f"📊 الحجم الأصلي: `{format_size(orig_size)}`\n"
                f"🔧 CRF: `{crf}` | Preset: `{preset}`\n\n"
                f"[{bar}] `{pct:.0f}%`\n"
                f"⏱ الوقت المتبقي: ~`{eta}ث`"
            )
            asyncio.run_coroutine_threadsafe(
                safe_edit_text(status_msg, text), _compress_loop
            )

        # ── تشغيل ffmpeg ──
        ok, err_msg = await compress_video_ffmpeg(input_path, output_path, crf=crf, preset=preset, progress_cb=ffmpeg_progress)
        input_path.unlink(missing_ok=True)

        if not ok or not output_path.exists():
            await safe_edit_text(
                status_msg,
                f"❌ **فشل ضغط الفيديو! [v5]**\n\n"
                f"🔍 **السبب:**\n`{err_msg}`"
            )
            return

        new_size    = output_path.stat().st_size
        saved       = orig_size - new_size
        saved_pct   = (saved / orig_size * 100) if orig_size > 0 else 0

        # لو الملف المضغوط أكبر من الأصلي → احذفه وأبلغ المستخدم
        if new_size >= orig_size:
            output_path.unlink(missing_ok=True)
            await safe_edit_text(
                status_msg,
                f"⚠️ **الفيديو لا يحتاج ضغطاً إضافياً**\n\n"
                f"📊 الأصلي: `{format_size(orig_size)}`\n"
                f"📉 بعد الضغط: `{format_size(new_size)}`\n\n"
                f"💡 الفيديو مضغوط مسبقاً بشكل جيد.\n"
                f"جرب CRF أعلى (مثلاً 35) للحصول على حجم أصغر."
            )
            return

        await safe_edit_text(
            status_msg,
            f"✅ **تم الضغط!** جاري الرفع...\n\n"
            f"📊 الأصلي: `{format_size(orig_size)}`\n"
            f"📉 بعد الضغط: `{format_size(new_size)}`\n"
            f"💾 توفير: `{format_size(saved)}` (`{saved_pct:.1f}%`)"
        )

        # ── رفع الفيديو المضغوط ──
        upload_client = user_clients.get(user_id) or client
        # حد الرفع: user=2GB, bot=2GB (نستخدم 1.9 GB هامش أمان)
        PART_LIMIT = 1900 * 1024 * 1024  # 1.9 GB هامش أمان من حد تيليجرام

        thumb_path = folder / f"thumb_cv_{int(time.time())}.jpg"
        thumb_ok   = await extract_first_frame(output_path, thumb_path)

        caption_text = (
            f"🎬 **فيديو مضغوط**\n"
            f"📊 الأصلي: `{format_size(orig_size)}`\n"
            f"📉 بعد الضغط: `{format_size(new_size)}` (-{saved_pct:.1f}%)\n"
            f"🔧 CRF: `{crf}`"
        )

        try:
            if new_size <= PART_LIMIT:
                # ── رفع مباشر ──
                task_id2 = f"{user_id}_cvup_{int(time.time())}"
                up_prog  = Progress(status_msg, task_id2, title="رفع الفيديو المضغوط ⬆️", file_name=output_name)
                try:
                    send_kw = dict(
                        chat_id=user_id,
                        video=str(output_path),
                        file_name=output_name,
                        caption=caption_text,
                        supports_streaming=True,
                        progress=up_prog,
                    )
                    if thumb_ok:
                        send_kw["thumb"] = str(thumb_path)
                    try:
                        await upload_client.send_video(**send_kw)
                    except Exception:
                        send_kw.pop("thumb", None)
                        send_kw.pop("supports_streaming", None)
                        await upload_client.send_document(
                            chat_id=user_id,
                            document=str(output_path),
                            file_name=output_name,
                            caption=caption_text,
                            progress=up_prog,
                        )
                finally:
                    up_prog.cleanup()
            else:
                # ── تقسيم ورفع أجزاء ──
                await safe_edit_text(status_msg, f"✂️ الفيديو كبير — جاري تقسيمه لأجزاء...")
                parts = await asyncio.to_thread(split_file_inplace, output_path, PART_LIMIT)
                total_parts = len(parts)
                for i, part in enumerate(parts, 1):
                    part_name = f"{stem}_compressed.part{i:03d}.mp4"
                    part_caption = (
                        f"🎬 **فيديو مضغوط** — جزء {i}/{total_parts}\n"
                        f"📊 الأصلي: `{format_size(orig_size)}`\n"
                        f"📉 بعد الضغط: `{format_size(new_size)}` (-{saved_pct:.1f}%)\n"
                        f"🔧 CRF: `{crf}`"
                    )
                    task_id2 = f"{user_id}_cvup_{int(time.time())}_{i}"
                    up_prog  = Progress(status_msg, task_id2, title=f"رفع جزء {i}/{total_parts} ⬆️", file_name=part_name)
                    try:
                        await upload_client.send_document(
                            chat_id=user_id,
                            document=str(part),
                            file_name=part_name,
                            caption=part_caption,
                            progress=up_prog,
                        )
                    finally:
                        up_prog.cleanup()
                        part.unlink(missing_ok=True)
        finally:
            output_path.unlink(missing_ok=True)
            if thumb_ok:
                thumb_path.unlink(missing_ok=True)

        await status_msg.delete()
        users[user_id]["cvideo_data"] = {}

    except asyncio.CancelledError:
        await safe_edit_text(status_msg, "❌ تم إلغاء العملية.")
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
    except Exception as e:
        await safe_edit_text(status_msg, f"❌ خطأ:\n`{e}`")
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)


# ── استقبال رابط تيليجرام لضغط الفيديو ──────────────────
# (يُعالج داخل handle_text — نضيف حالة waiting_compress_video)


if __name__ == "__main__":
    print("================================")
    print("🚀 Turbo Telegram Multi-Mode Bot Running...")
    print("================================")

    async def main():
        await bot.start()
        await bot.set_bot_commands([
            BotCommand("start",         "🏠 البدء"),
            BotCommand("menu",          "📋 القائمة الرئيسية"),
            BotCommand("multi",         "🚀 السحب المتعدد"),
            BotCommand("compressvideo", "🎬 ضغط حجم فيديو"),
            BotCommand("convertcompress", "🔄 تحويل ثم ضغط ملف"),
            BotCommand("addthumb",      "🖼️ إضافة صورة غلاف لفيديو"),
            BotCommand("removethumb",   "🗑️ إزالة صورة غلاف من فيديو"),
            BotCommand("cancel",        "❌ إلغاء العملية الجارية"),
            BotCommand("mode",          "⚙️ تبديل الوضع (ZIP / مباشر)"),
            BotCommand("clear",         "🗑️ مسح الملفات"),
            BotCommand("login",         "🔐 تسجيل الدخول بحسابك"),
            BotCommand("logout",        "🔓 تسجيل الخروج"),
        ])
        await idle()
        await bot.stop()

    bot.run(main())
