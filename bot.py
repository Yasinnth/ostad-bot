import os
import re
import json as jsonlib
import asyncio
import logging
from collections import Counter

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile,
    ReplyKeyboardMarkup, KeyboardButton,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("ostad-bot")

# ---------------------------------------------------------------- settings
BOT_TOKEN = os.environ["BOT_TOKEN"]
SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
if SUPABASE_URL.endswith("/rest/v1"):
    SUPABASE_URL = SUPABASE_URL[: -len("/rest/v1")]
SUPABASE_KEY = os.environ["SUPABASE_KEY"].strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))

CHANNEL_LINK = "https://t.me/learnin_Everything"
CHANNEL_HANDLE = "@learnin_Everything"
RESULTS_CHANNEL_HANDLE = "@teacherZBMU"
FORM_BOT_HANDLE = "@Teacherzbmu_bot"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)


# ---------------------------------------------------------------- database (plain REST, works with legacy and sb_secret keys)
class DB:
    def __init__(self, url: str, key: str):
        self.base = f"{url}/rest/v1"
        self.headers = {"apikey": key, "Content-Type": "application/json"}
        if key.startswith("eyJ"):  # legacy JWT keys also go in Authorization
            self.headers["Authorization"] = f"Bearer {key}"
        self.session = None

    async def start(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))

    async def close(self):
        if self.session:
            await self.session.close()

    async def request(self, method, table, params=None, body=None, prefer=None):
        headers = dict(self.headers)
        if prefer:
            headers["Prefer"] = prefer
        async with self.session.request(
            method, f"{self.base}/{table}", params=params, json=body, headers=headers
        ) as r:
            text = await r.text()
            if r.status >= 400:
                raise RuntimeError(f"DB {r.status} on {table}: {text[:300]}")
            return jsonlib.loads(text) if text else []


db = DB(SUPABASE_URL, SUPABASE_KEY)


# ---------------------------------------------------------------- helpers
def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


TITLES = {"دکتر", "دکترا", "استاد", "خانم", "آقای", "اقای", "مهندس", "پروفسور"}
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def norm(text: str) -> str:
    """Normalise a name so tiny spelling differences map to the same key."""
    t = text.translate(_DIGITS)
    t = t.replace("ي", "ی").replace("ك", "ک").replace("ۀ", "ه").replace("ة", "ه")
    t = re.sub(r"[آأإ]", "ا", t)
    t = re.sub(r"[\u200c\u200d\u064b-\u065f\u0670\u0640]", "", t)
    t = t.lower()
    t = re.sub(r"[^\w\s]", " ", t)
    tokens = [x for x in t.split() if x]
    cleaned = [x for x in tokens if x not in TITLES]
    return " ".join(cleaned or tokens)


async def get_or_create_professor(name: str, faculty: str) -> int:
    key = norm(name)
    params = {"select": "id", "name_key": f"eq.{key}", "limit": "1"}
    rows = await db.request("GET", "professors", params=params)
    if rows:
        return rows[0]["id"]
    try:
        rows = await db.request(
            "POST", "professors",
            body={"name": name.strip(), "name_key": key, "faculty": faculty},
            prefer="return=representation",
        )
        return rows[0]["id"]
    except RuntimeError:
        rows = await db.request("GET", "professors", params=params)  # someone created it a moment ago
        if rows:
            return rows[0]["id"]
        raise


async def get_or_create_course(professor_id: int, name: str) -> int:
    key = norm(name)
    params = {"select": "id", "professor_id": f"eq.{professor_id}", "name_key": f"eq.{key}", "limit": "1"}
    rows = await db.request("GET", "courses", params=params)
    if rows:
        return rows[0]["id"]
    try:
        rows = await db.request(
            "POST", "courses",
            body={"professor_id": professor_id, "name": name.strip(), "name_key": key},
            prefer="return=representation",
        )
        return rows[0]["id"]
    except RuntimeError:
        rows = await db.request("GET", "courses", params=params)
        if rows:
            return rows[0]["id"]
        raise


# ---------------------------------------------------------------- admin: /id and /export (registered first so states never swallow them)
@router.message(Command("id"))
async def show_id(message: Message):
    await message.answer(f"آیدی عددی شما: {message.from_user.id}")


@router.message(Command("export"))
async def export_list(message: Message):
    if not is_admin(message.from_user.id):
        return
    try:
        rows = await db.request("GET", "professors", params={"select": "id,name,reviews(count)", "limit": "500"})
    except Exception as e:
        log.exception("export list failed")
        await message.answer(f"❌ خطا در دیتابیس:\n{str(e)[:300]}")
        return
    items = []
    for r in rows:
        cnt = (r.get("reviews") or [{"count": 0}])[0].get("count", 0)
        if cnt > 0:
            items.append((cnt, r["id"], r["name"]))
    if not items:
        await message.answer("هنوز نظری ثبت نشده.")
        return
    items.sort(reverse=True)
    buttons = [[InlineKeyboardButton(text=f"{name} ({cnt})", callback_data=f"exp:{pid}")]
               for cnt, pid, name in items[:60]]
    await message.answer("کدوم استاد؟ (عدد = تعداد نظر)", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


def tree(items):
    if not items:
        return "    ┘ —"
    out = []
    for i, it in enumerate(items):
        mark = "┘" if i == len(items) - 1 else "┤"
        out.append(f"    {mark} {it}")
    return "\n".join(out)


def ordered(values):
    return [k for k, _ in Counter(v for v in values if v and v != FORGOT).most_common()]


def counts_line(values):
    c = Counter(v for v in values if v and v != FORGOT)
    return "، ".join(f"{k}: {n} نفر" for k, n in c.most_common()) or "—"


def avg(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    return f"{sum(vals) / len(vals):.1f}" if vals else "—"


def build_export(prof_name: str, reviews: list) -> str:
    n = len(reviews)
    faculties = ordered([r.get("faculty") for r in reviews])
    semesters = ordered([r.get("semester") for r in reviews])
    resources = ordered([r.get("resources") for r in reviews])
    contacts = ordered([r.get("contact_methods") for r in reviews])

    courses = {}
    for r in reviews:
        c = (r.get("courses") or {}).get("name")
        if c:
            courses.setdefault(norm(c), c)

    comments = []
    for i, r in enumerate(reviews, 1):
        txt = (r.get("comment") or "").strip().replace("\n", " ")
        if txt:
            comments.append(f"{i}) {txt[:1500]}")

    stats = (
        f"تعداد نظرها: {n}\n"
        f"حضور و غیاب: {counts_line([r.get('attendance') for r in reviews])}\n"
        f"کافی بودن منابع برای امتحان: {counts_line([r.get('exam_resources') for r in reviews])}\n"
        f"نمره‌دهی: {counts_line([r.get('grading') for r in reviews])}"
    )

    skeleton = (
        f"🧑‍🏫 {prof_name}\n"
        f"مدرس دانشکده {' و '.join(faculties) or '—'}\n\n"
        f"📖 دروس دانشجو با این استاد:\n{tree(list(courses.values()))}\n\n"
        f"📚 منابع آموزش\n{tree(resources)}\n\n"
        f"✅ حضور و غیاب\n    ┘ [[جمع‌بندی حضور و غیاب]]\n\n"
        f"📝 منابع معرفی شده برای امتحان کافی است؟\n    ┘ [[جمع‌بندی]]\n\n"
        f"⭐ وضعیت نمره دادن:\n    ┘ [[جمع‌بندی]]\n\n"
        f"📄 ارزیابی دانشجو از 1 تا 10:\n"
        f"    ┤ پیوستگی و یکپارچگی تدریس: {avg([r.get('teaching_continuity') for r in reviews])}\n"
        f"    ┤ دانش عمومی و تسلط: {avg([r.get('knowledge') for r in reviews])}\n"
        f"    ┤ پاسخگویی(حضوری و غیرحضوری): {avg([r.get('responsiveness') for r in reviews])}\n"
        f"    ┤ توانایی انتقال مطالب: {avg([r.get('communication') for r in reviews])}\n"
        f"    ┘ مدیریت کلاس ( نظم و زمان ): {avg([r.get('class_management') for r in reviews])}\n\n"
        f"📲 راه های ارتباطی:\n{tree(contacts)}\n\n"
        f"🗓️ ترمی که دانشجو با این استاد کلاس داشته:\n{tree(semesters)}\n\n"
        f"➕ توضیحات اضافه:\n    ┘ [[خلاصه‌ی نظرهای آزاد]]\n\n"
        f"---\n\n"
        f"برای ارسال فرم از ربات زیر استفاده کنید\n"
        f"🤖 {FORM_BOT_HANDLE}\n\n"
        f"کانال استاد شناسی\n"
        f"📣 {RESULTS_CHANNEL_HANDLE}"
    )

    rules = (
        "تو یه دستیار خلاصه‌سازی نظرات دانشجویی هستی. با داده‌های زیر یه پست کانال تلگرام برای این استاد بساز.\n\n"
        "قوانین:\n"
        "1) فقط از همین داده‌ها استفاده کن و چیزی از خودت اضافه نکن.\n"
        "2) بخش‌های آماده‌ی قالب (اسم، دروس، منابع، نمره‌ها، ارتباط، ترم) رو دقیقاً همون‌طور کپی کن و هیچ عددی رو تغییر نده.\n"
        "3) فقط جاهایی که داخل [[ ]] هست رو پر کن و خود [[ ]] رو حذف کن.\n"
        "4) اگه نظرها متفاوت بود بنویس «نظرات دانشجوها متفاوت بوده؛ بعضی‌ها ... و بعضی‌ها ...».\n"
        "5) توهین، اسم افراد و اطلاعات شخصی رو وارد نکن.\n"
        "6) «توضیحات اضافه» یه پاراگراف کوتاه و بی‌طرف باشه: تکرارشده‌ترین نکات، نقاط قوت، و توصیه برای دانشجوهای ترم بعد.\n"
        "7) فارسی روان و محاوره‌ای. خروجی فقط خود پست باشه، بدون هیچ توضیح اضافه.\n"
        "8) گزینه‌ی «به خاطر ندارم» از شمارش‌ها حذف شده؛ اگه توی نظرها دیدی نادیده‌ش بگیر."
    )

    return (
        f"{rules}\n\n=== آمار ===\n{stats}\n\n"
        f"=== نظرهای آزاد دانشجوها ===\n" + ("\n".join(comments) or "نظر آزادی ثبت نشده") +
        f"\n\n=== قالب خروجی ===\n{skeleton}\n"
    )


@router.callback_query(F.data.startswith("exp:"))
async def export_one(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer("در حال ساخت...")
    try:
        pid = int(call.data.split(":", 1)[1])
        prof = await db.request("GET", "professors", params={"select": "name", "id": f"eq.{pid}", "limit": "1"})
        reviews = await db.request("GET", "reviews", params={
            "select": "*,courses(name)", "professor_id": f"eq.{pid}", "order": "created_at.asc", "limit": "1000"})
    except Exception as e:
        log.exception("export failed")
        await call.message.answer(f"❌ خطا در دیتابیس:\n{str(e)[:300]}")
        return
    if not prof or not reviews:
        await call.message.answer("نظری برای این استاد پیدا نشد.")
        return
    text = build_export(prof[0]["name"], reviews)
    if len(text) <= 3900:
        await call.message.answer(text)
    else:
        await call.message.answer_document(
            BufferedInputFile(text.encode("utf-8"), filename=f"prompt_{pid}.txt"),
            caption="📎 کل این فایل رو بده به هوش مصنوعی",
        )



# ---------------------------------------------------------------- review flow: all options appear at the bottom (reply keyboard)
class Review(StatesGroup):
    flow = State()


BACK = "⬅️ مرحله قبل"
RESTART = "🔄 شروع از اول"
CANCEL = "❌ لغو عملیات"
NEW_REVIEW = "🔄 ثبت نظر برای استاد دیگر"
SKIP = "⏭ ندارم / رد کردن"
FORGOT = "به خاطر ندارم"
CONFIRM = "✅ ثبت نهایی"
EDIT_NAME = "✏️ اصلاح نام استاد"
EDIT_COURSE = "✏️ اصلاح نام درس"
OTHER = "➕ سایر"


def rk(rows):
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t) for t in row] for row in rows],
        resize_keyboard=True,
    )


def v_name(t):
    if re.search(r"[0-9۰-۹٠-٩@/\\]|https?|www|t\.me", t, re.I):
        return False, "✏️ فقط نام و نام خانوادگی استاد رو بنویس (بدون عدد، لینک یا آیدی)."
    if len(norm(t).split()) < 2:
        return False, "✏️ لطفاً نام و نام خانوادگی کامل استاد رو بنویس (مثلاً: علی رضایی)."
    return True, t


FACULTY_OPTIONS = ["پزشکی", "داروسازی", "پرستاری", "مامایی", "بهداشت", "علوم آزمایشگاهی"]
SEMESTER_OPTIONS = [f"ترم {n}" for n in "۱ ۲ ۳ ۴ ۵ ۶ ۷ ۸ ۹ ۱۰ ۱۱ ۱۲".split()]
RESOURCE_OPTIONS = [
    "یک کتاب مرجع معرفی می‌کند",
    "جزوه‌نویسی در حین تدریس",
    "استفاده از جزوه‌های ترم‌های پیشین",
    "در اختیار قرار دادن فایل PDF یا PowerPoint",
    "ویدیوی آموزشی",
    "منبعی معرفی نمی‌کند",
    FORGOT,
]
ATTENDANCE_OPTIONS = ["حضور خیلی مهم است", "حضور مهم است", "تأثیر مثبت دارد", "حضور مهم نیست", "حضور و غیاب ندارد", FORGOT]
EXAM_OPTIONS = ["بله کاملاً", "تا حدودی", "خیر", FORGOT]
GRADING_OPTIONS = ["خیلی دست‌باز", "دست‌باز و با ارفاق", "منصفانه", "سخت‌گیر", "خیلی سخت‌گیر", FORGOT]
CONTACT_OPTIONS = ["نماینده کلاس", "گروه درسی", "راه ارتباطی مشخصی ندارد", FORGOT]
CONTACT_OTHER = "✍️ نوشتن آیدی/شماره‌ی استاد"

STEPS = [
    dict(key="professor", kind="text", q="🧑‍🏫 نام و نام خانوادگی استاد رو بنویس:", min=2, max=80, validate=v_name),
    dict(key="faculty", kind="choice", q="🎓 رشته‌ی خودتون رو مشخص کنید:", options=FACULTY_OPTIONS, cols=2,
         other=OTHER, other_q="✏️ اگر رشته‌ی شما در بین گزینه‌ها نبود، نام رشته‌تون رو بنویسید:"),
    dict(key="course", kind="text", q="📖 نام درس (یا درس‌هایی که با این استاد داشتید) رو بنویس:", min=2, max=100),
    dict(key="semester", kind="choice", q="🗓️ در چه ترمی با این استاد کلاس داشتی؟", options=SEMESTER_OPTIONS, cols=3,
         other=OTHER, other_q="✏️ ترم رو بنویس:"),
    dict(key="resources", kind="choice", q="📚 استاد برای تدریس از چه منابعی استفاده می‌کرد؟", options=RESOURCE_OPTIONS),
    dict(key="attendance", kind="choice", q="✅ وضعیت حضور و غیاب استاد چطور بود؟", options=ATTENDANCE_OPTIONS),
    dict(key="exam_resources", kind="choice", q="📝 آیا منابعی که استاد معرفی کرده برای امتحان کافی بود؟", options=EXAM_OPTIONS),
    dict(key="grading", kind="choice", q="⭐ وضعیت نمره‌دهی استاد چطور بود؟", options=GRADING_OPTIONS),
    dict(key="teaching_continuity", kind="score", q="📊 پیوستگی و یکپارچگی تدریس رو از ۱ تا ۱۰ نمره بده:"),
    dict(key="knowledge", kind="score", q="🧠 دانش عمومی و تسلط استاد رو از ۱ تا ۱۰ نمره بده:"),
    dict(key="responsiveness", kind="score", q="💬 پاسخگویی استاد به سوالاتتون رو از ۱ تا ۱۰ نمره بده:"),
    dict(key="communication", kind="score", q="📢 توانایی انتقال مطالب رو از ۱ تا ۱۰ نمره بده:"),
    dict(key="class_management", kind="score", q="⏰ نظم و مدیریت کلاس رو از ۱ تا ۱۰ نمره بده:"),
    dict(key="contact_methods", kind="choice",
         q=("📲 استاد از چه راهی با دانشجوها ارتباط داشت؟\n\n"
            "اگه آیدی تلگرام، ایتا یا اینستاگرام استاد رو داری، دکمه‌ی «✍️ نوشتن آیدی/شماره‌ی استاد» رو بزن و واردش کن."),
         options=CONTACT_OPTIONS, other=CONTACT_OTHER, other_prefix="آیدی/شماره: ",
         other_q="✍️ آیدی تلگرام، ایتا، اینستاگرام یا شماره‌ای که خود استاد برای ارتباط با دانشجوها اعلام کرده رو بنویس:"),
    dict(key="comment_exam", kind="text", min=3, max=700,
         q=("📝 درباره‌ی امتحان و سوال‌هاش بنویس: نوع سوال‌ها (تستی، تشریحی)، سختی، و اینکه سوال‌ها از کجا میاد (جزوه، کتاب، ترم‌های قبل).\n\n"
            "• جزوه یا سوالات خاصی از ترم‌های قبل دست‌به‌دست میشه؟\n\n"
            "✍️ حالا مهم‌ترین بخش: نکته‌های ریز و تجربه‌ای که بچه‌های ترم بعد باید بدونن رو بنویس.\n\n"
            "⚠️ لطفاً از توهین و اطلاعات شخصی خودداری کن.")),
    dict(key="comment_class", kind="text", min=3, max=700, skip=True,
         q="🏫 درباره‌ی کلاس و رفتار استاد بنویس: برخورد با دانشجو، نکات و ریزه‌کاری‌هایی که بچه‌های ترم بعد باید بدونن.\n\n(اختیاریه؛ اگه چیزی نداری «⏭ ندارم / رد کردن» رو بزن.)"),
]
STEP_INDEX = {s["key"]: i for i, s in enumerate(STEPS)}
CONFIRM_STEP = len(STEPS)


def new_flow():
    return {"step": 0, "answers": {}, "other_for": False, "edit_return": False}


def control_rows(i):
    rows = []
    if i > 0:
        rows.append([BACK, RESTART])
    rows.append([CANCEL])
    return rows


def ask(flow):
    """Return (question text, keyboard rows) for the current position."""
    i = flow["step"]
    st = STEPS[i]
    if flow.get("other_for"):
        return st["other_q"], control_rows(i)
    rows = []
    if st["kind"] == "score":
        rows = [[str(n) for n in range(1, 6)], [str(n) for n in range(6, 11)]]
    elif st["kind"] == "choice":
        opts = list(st["options"])
        if st.get("other"):
            opts.append(st["other"])
        cols = st.get("cols", 1)
        rows = [opts[k:k + cols] for k in range(0, len(opts), cols)]
    elif st.get("skip"):
        rows = [[SKIP]]
    return st["q"], rows + control_rows(i)


def advance(flow):
    if flow.get("edit_return"):
        flow["edit_return"] = False
        flow["step"] = CONFIRM_STEP
    else:
        flow["step"] += 1


def go_back(flow):
    flow["edit_return"] = False
    if flow.get("other_for"):
        flow["other_for"] = False
    elif flow["step"] > 0:
        flow["step"] -= 1


def answer(flow, text):
    """Apply one user answer. Returns an error message, or None if accepted."""
    st = STEPS[flow["step"]]
    text = text.strip()
    key = st["key"]
    if flow.get("other_for"):
        if not (1 <= len(text) <= 60) or text.startswith("/"):
            return "✏️ یه متن معتبر (حداکثر ۶۰ کاراکتر) بنویس."
        flow["answers"][key] = st.get("other_prefix", "") + text
        flow["other_for"] = False
        advance(flow)
        return None
    kind = st["kind"]
    if kind == "choice":
        if st.get("other") and text == st["other"]:
            flow["other_for"] = True
            return None
        if text not in st["options"]:
            return "👇 لطفاً یکی از گزینه‌های پایین صفحه رو انتخاب کن."
        flow["answers"][key] = text
        advance(flow)
        return None
    if kind == "score":
        try:
            v = int(text.translate(_DIGITS))
        except ValueError:
            v = 0
        if not 1 <= v <= 10:
            return "👇 یکی از عددهای ۱ تا ۱۰ پایین صفحه رو بزن."
        flow["answers"][key] = v
        advance(flow)
        return None
    # free text
    if st.get("skip") and text == SKIP:
        flow["answers"][key] = ""
        advance(flow)
        return None
    if text.startswith("/"):
        return "✏️ لطفاً یه متن بنویس یا از دکمه‌های پایین استفاده کن."
    if len(text) < st["min"]:
        return "✏️ جوابت خیلی کوتاهه. کامل‌تر بنویس."
    if len(text) > st["max"]:
        return f"✂️ متنت خیلی بلنده (حداکثر {st['max']} کاراکتر). کوتاه‌ترش کن و دوباره بفرست."
    if st.get("validate"):
        ok, val = st["validate"](text)
        if not ok:
            return val
        text = val
    flow["answers"][key] = text
    advance(flow)
    return None


def compose_comment(a):
    parts = []
    if a.get("comment_exam"):
        parts.append("📝 امتحان: " + a["comment_exam"])
    if a.get("comment_class"):
        parts.append("🏫 کلاس و رفتار استاد: " + a["comment_class"])
    return "\n".join(parts)


def summary_text(a):
    return (
        f"👀 اطلاعات ثبت‌شده:\n\n"
        f"🧑‍🏫 استاد: {a['professor']}\n"
        f"🎓 رشته: {a['faculty']}\n"
        f"📖 درس: {a['course']}\n"
        f"🗓️ ترم: {a['semester']}\n"
        f"📚 منابع: {a['resources']}\n"
        f"✅ حضور و غیاب: {a['attendance']}\n"
        f"📝 منابع امتحان: {a['exam_resources']}\n"
        f"⭐ نمره‌دهی: {a['grading']}\n"
        f"📊 پیوستگی: {a['teaching_continuity']}/10\n"
        f"🧠 تسلط: {a['knowledge']}/10\n"
        f"💬 پاسخگویی: {a['responsiveness']}/10\n"
        f"📢 انتقال مطلب: {a['communication']}/10\n"
        f"⏰ مدیریت کلاس: {a['class_management']}/10\n"
        f"📲 ارتباط: {a['contact_methods']}\n"
        f"✍️ توضیحات:\n{compose_comment(a) or '—'}\n\n"
        f"اگه اسم استاد یا درس اشتباه نوشته شده، با دکمه‌های پایین اصلاحش کن."
    )


CONFIRM_ROWS = [[CONFIRM], [EDIT_NAME, EDIT_COURSE], [BACK, RESTART], [CANCEL]]

INTRO = (
    "👋 سلام! به ربات استادشناسی خوش اومدی.\n\n"
    "این ربات برای جمع‌آوری تجربه‌های واقعی دانشجویان درباره استادها ساخته شده.\n\n"
    "⚠️ <b>لطفاً اطلاعات دقیق و واقعی وارد کن.</b>\n"
    "این نظرات جمع‌بندی و توسط هوش مصنوعی تحلیل می‌شن تا خروجی درست و قابل‌استفاده برای بقیه دانشجوها تولید بشه. "
    "پس لطفاً از نوشتن مطالب بی‌ربط، شوخی یا اطلاعات نادرست خودداری کن و با دقت جواب بده.\n\n"
    "🧑‍🏫 نام و نام خانوادگی استاد رو بنویس:"
)


async def show(message: Message, state: FSMContext, flow: dict):
    await state.update_data(flow=flow)
    if flow["step"] >= CONFIRM_STEP:
        await message.answer(summary_text(flow["answers"]), reply_markup=rk(CONFIRM_ROWS))
        return
    text, rows = ask(flow)
    await message.answer(text, reply_markup=rk(rows))


async def begin(message: Message, state: FSMContext, intro: str = None):
    await state.clear()
    await state.set_state(Review.flow)
    flow = new_flow()
    await state.update_data(flow=flow)
    _, rows = ask(flow)
    await message.answer(intro or STEPS[0]["q"], reply_markup=rk(rows), parse_mode="HTML" if intro else None)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await begin(message, state, intro=INTRO)


@router.message(F.text == NEW_REVIEW)
async def new_review(message: Message, state: FSMContext):
    await begin(message, state)


@router.message(Review.flow, F.text)
async def on_flow(message: Message, state: FSMContext):
    flow = (await state.get_data()).get("flow")
    text = message.text.strip()
    if not flow:
        await state.clear()
        await message.answer("برای ثبت نظر دکمه‌ی پایین یا /start رو بزن 🙂", reply_markup=rk([[NEW_REVIEW]]))
        return
    if text == CANCEL:
        await state.clear()
        await message.answer("❌ <b>لغو شد.</b>\nبرای شروع دوباره روی دکمه‌ی پایین بزن 🔄",
                             reply_markup=rk([[NEW_REVIEW]]), parse_mode="HTML")
        return
    if text == RESTART:
        await begin(message, state)
        return
    if text == BACK:
        go_back(flow)
        await show(message, state, flow)
        return
    if flow["step"] >= CONFIRM_STEP:  # confirmation page
        if text == CONFIRM:
            await save_review(message, state, flow)
        elif text in (EDIT_NAME, EDIT_COURSE):
            flow["step"] = STEP_INDEX["professor" if text == EDIT_NAME else "course"]
            flow["edit_return"] = True
            flow["other_for"] = False
            await show(message, state, flow)
        else:
            await message.answer("👇 یکی از دکمه‌های پایین صفحه رو بزن.")
        return
    err = answer(flow, text)
    if err:
        await message.answer(err)
        return
    await show(message, state, flow)


@router.message(Review.flow)
async def on_flow_non_text(message: Message):
    await message.answer("✏️ لطفاً فقط متن بفرست یا از دکمه‌های پایین صفحه استفاده کن.")


async def save_review(message: Message, state: FSMContext, flow: dict):
    a = flow["answers"]
    user_id = message.from_user.id
    await state.clear()  # so a double tap can't save twice
    try:
        prof_id = await get_or_create_professor(a["professor"], a["faculty"])
        course_id = await get_or_create_course(prof_id, a["course"])
        await db.request("POST", "reviews", body={
            "professor_id": prof_id,
            "course_id": course_id,
            "faculty": a["faculty"],
            "semester": a["semester"],
            "resources": a["resources"],
            "attendance": a["attendance"],
            "exam_resources": a["exam_resources"],
            "grading": a["grading"],
            "teaching_continuity": a["teaching_continuity"],
            "knowledge": a["knowledge"],
            "responsiveness": a["responsiveness"],
            "communication": a["communication"],
            "class_management": a["class_management"],
            "contact_methods": a["contact_methods"],
            "comment": compose_comment(a),
            "telegram_user_id": user_id,
            "status": "pending",
        })
    except Exception as e:
        log.exception("saving review failed")
        await state.set_state(Review.flow)
        await state.update_data(flow=flow)
        await message.answer("⚠️ مشکلی پیش اومد و نظرت ثبت نشد. چند لحظه بعد دوباره «✅ ثبت نهایی» رو بزن.",
                             reply_markup=rk(CONFIRM_ROWS))
        if ADMIN_ID:
            try:
                await bot.send_message(ADMIN_ID, f"❌ خطا در ثبت نظر:\n{str(e)[:400]}")
            except Exception:
                pass
        return

    final_text = (
        "🎉 <b>ممنون بابت نظر ارزشمندت!</b>\n"
        "نظرت با موفقیت ثبت شد ✅\n\n"
        "📌 <u>نکته مهم:</u> وقتی نظرات کافی برای این استاد جمع بشه، همه‌شون رو "
        "<b>یکجا جمع‌بندی می‌کنیم</b> و به‌صورت یک پست کامل توی کانال منتشر می‌کنیم "
        "تا بقیه‌ی دانشجوها هم از تجربه‌ی شما استفاده کنن 📊🙌\n\n"
        f"📢 برای دیدن نتایج و آمار استادها، عضو کانال شو:\n"
        f"👉 {RESULTS_CHANNEL_HANDLE}\n\n"
        f"📌 کانال اصلی:\n"
        f'👉 <a href="{CHANNEL_LINK}">{CHANNEL_HANDLE}</a>'
    )
    await message.answer(final_text, reply_markup=rk([[NEW_REVIEW]]), parse_mode="HTML", disable_web_page_preview=True)
    if ADMIN_ID:
        try:
            await bot.send_message(ADMIN_ID, f"🔔 نظر جدید ثبت شد:\n\n{a['professor']} - {a['course']}")
        except Exception:
            pass


# ---------------------------------------------------------------- fallbacks (e.g. after a restart the in-memory state is gone)
@router.callback_query()
async def stale_callback(call: CallbackQuery):
    await call.answer("این دکمه قدیمیه. /start رو بزن و از اول شروع کن.", show_alert=True)


@router.message()
async def fallback_message(message: Message):
    if message.text == CONFIRM:
        await message.answer("این نظر قبلاً ثبت شده یا زمانش منقضی شده. برای ثبت نظر جدید دکمه‌ی پایین رو بزن.",
                             reply_markup=rk([[NEW_REVIEW]]))
        return
    await message.answer("برای ثبت نظر دکمه‌ی پایین یا /start رو بزن 🙂", reply_markup=rk([[NEW_REVIEW]]))


# ---------------------------------------------------------------- run
async def start_health_server():
    port = os.environ.get("PORT")
    if not port:
        return None
    app = web.Application()
    app.router.add_get("/", lambda request: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(port)).start()
    log.info("health server on port %s", port)
    return runner


async def main():
    await db.start()
    runner = await start_health_server()
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        log.info("bot started")
        await dp.start_polling(bot)
    finally:
        await db.close()
        await bot.session.close()
        if runner:
            await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
