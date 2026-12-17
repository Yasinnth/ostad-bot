import os
import re
import json as jsonlib
import asyncio
import logging
from collections import Counter

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile,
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


# ---------------------------------------------------------------- states + keyboards (same questions as before)
class Review(StatesGroup):
    professor = State()
    faculty = State()
    course = State()
    semester = State()
    resources = State()
    attendance = State()
    exam_resources = State()
    grading = State()
    score_continuity = State()
    score_knowledge = State()
    score_responsiveness = State()
    score_communication = State()
    score_management = State()
    contact = State()
    comment = State()
    confirm = State()


def kb(options):
    buttons = [[InlineKeyboardButton(text=o, callback_data=o)] for o in options]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def score_kb():
    buttons = [[InlineKeyboardButton(text=str(i), callback_data=str(i)) for i in range(1, 6)],
               [InlineKeyboardButton(text=str(i), callback_data=str(i)) for i in range(6, 11)]]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def restart_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 ثبت نظر برای استاد دیگر", callback_data="restart")]])


FACULTY_OPTIONS = ["پزشکی", "داروسازی", "پرستاری", "مامایی", "بهداشت", "علوم آزمایشگاهی", "➕ سایر"]
SEMESTER_OPTIONS = ["ترم ۱", "ترم ۲", "ترم ۳", "ترم ۴", "ترم ۵", "ترم ۶",
                    "ترم ۷", "ترم ۸", "ترم ۹", "ترم ۱۰", "ترم ۱۱", "ترم ۱۲", "➕ سایر"]
RESOURCE_OPTIONS = ["جزوه", "PowerPoint/PDF", "کتاب مرجع", "جزوه‌نویسی در کلاس", "ویدیوی آموزشی", "منبع مشخصی معرفی نمی‌کند"]
ATTENDANCE_OPTIONS = ["حضور خیلی مهم است", "حضور مهم است", "تأثیر مثبت دارد", "حضور مهم نیست", "حضور و غیاب ندارد"]
EXAM_OPTIONS = ["بله کاملاً", "تا حدودی", "خیر"]
GRADING_OPTIONS = ["خیلی دست‌باز", "دست‌باز و با ارفاق", "منصفانه", "سخت‌گیر", "خیلی سخت‌گیر"]
CONTACT_OPTIONS = ["تلگرام", "نماینده کلاس", "ایتا", "گروه درسی", "راه ارتباطی مشخصی ندارد"]


async def read_text(message: Message, min_len=2, max_len=100):
    t = (message.text or "").strip()
    if t.startswith("/") or len(t) < min_len:
        await message.answer("✏️ لطفاً یه متن معتبر بنویس.")
        return None
    if len(t) > max_len:
        await message.answer(f"✂️ متنت خیلی بلنده (حداکثر {max_len} کاراکتر). کوتاه‌ترش کن و دوباره بفرست.")
        return None
    return t


def is_admin(user_id: int) -> bool:
    return bool(ADMIN_ID) and user_id == ADMIN_ID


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
    return [k for k, _ in Counter(v for v in values if v).most_common()]


def counts_line(values):
    c = Counter(v for v in values if v)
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
        "7) فارسی روان و محاوره‌ای. خروجی فقط خود پست باشه، بدون هیچ توضیح اضافه."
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


# ---------------------------------------------------------------- review flow (same questions as the original bot)
@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "👋 سلام! به ربات استادشناسی خوش اومدی.\n\n"
        "این ربات برای جمع‌آوری تجربه‌های واقعی دانشجویان درباره استادها ساخته شده.\n\n"
        "⚠️ <b>لطفاً اطلاعات دقیق و واقعی وارد کن.</b>\n"
        "این نظرات جمع‌بندی و توسط هوش مصنوعی تحلیل می‌شن تا خروجی درست و قابل‌استفاده برای بقیه دانشجوها تولید بشه. "
        "پس لطفاً از نوشتن مطالب بی‌ربط، شوخی یا اطلاعات نادرست خودداری کن و با دقت جواب بده.\n\n"
        "🧑‍🏫 نام و نام خانوادگی استاد رو بنویس:",
        parse_mode="HTML"
    )
    await state.set_state(Review.professor)


@router.callback_query(F.data == "restart")
async def restart(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.answer("🧑‍🏫 نام و نام خانوادگی استاد رو بنویس:")
    await state.set_state(Review.professor)
    await call.answer()


@router.message(Review.professor)
async def get_professor(message: Message, state: FSMContext):
    text = await read_text(message, 2, 80)
    if not text:
        return
    await state.update_data(professor=text)
    await message.answer("🎓 رشته‌ی خودتون رو مشخص کنید:", reply_markup=kb(FACULTY_OPTIONS))
    await state.set_state(Review.faculty)


@router.callback_query(Review.faculty)
async def get_faculty(call: CallbackQuery, state: FSMContext):
    if call.data == "➕ سایر":
        await call.message.answer("✏️ اگر رشته‌ی شما در بین گزینه‌ها نبود، نام رشته‌تون رو بنویسید:")
        await call.answer()
        return
    await state.update_data(faculty=call.data)
    await call.message.answer("📖 نام درس (یا درس‌هایی که با این استاد داشتید) رو بنویس:")
    await state.set_state(Review.course)
    await call.answer()


@router.message(Review.faculty)
async def get_faculty_custom(message: Message, state: FSMContext):
    text = await read_text(message, 2, 60)
    if not text:
        return
    await state.update_data(faculty=text)
    await message.answer("📖 نام درس (یا درس‌هایی که با این استاد داشتید) رو بنویس:")
    await state.set_state(Review.course)


@router.message(Review.course)
async def get_course(message: Message, state: FSMContext):
    text = await read_text(message, 2, 100)
    if not text:
        return
    await state.update_data(course=text)
    await message.answer("🗓️ در چه ترمی با این استاد کلاس داشتی؟", reply_markup=kb(SEMESTER_OPTIONS))
    await state.set_state(Review.semester)


@router.callback_query(Review.semester)
async def get_semester(call: CallbackQuery, state: FSMContext):
    if call.data == "➕ سایر":
        await call.message.answer("✏️ ترم رو بنویس:")
        await call.answer()
        return
    await state.update_data(semester=call.data)
    await call.message.answer("📚 استاد برای تدریس از چه منابعی استفاده می‌کرد؟", reply_markup=kb(RESOURCE_OPTIONS))
    await state.set_state(Review.resources)
    await call.answer()


@router.message(Review.semester)
async def get_semester_custom(message: Message, state: FSMContext):
    text = await read_text(message, 1, 40)
    if not text:
        return
    await state.update_data(semester=text)
    await message.answer("📚 استاد برای تدریس از چه منابعی استفاده می‌کرد؟", reply_markup=kb(RESOURCE_OPTIONS))
    await state.set_state(Review.resources)


@router.callback_query(Review.resources)
async def get_resources(call: CallbackQuery, state: FSMContext):
    await state.update_data(resources=call.data)
    await call.message.answer("✅ وضعیت حضور و غیاب استاد چطور بود؟", reply_markup=kb(ATTENDANCE_OPTIONS))
    await state.set_state(Review.attendance)
    await call.answer()


@router.callback_query(Review.attendance)
async def get_attendance(call: CallbackQuery, state: FSMContext):
    await state.update_data(attendance=call.data)
    await call.message.answer("📝 آیا منابعی که استاد معرفی کرده برای امتحان کافی بود؟", reply_markup=kb(EXAM_OPTIONS))
    await state.set_state(Review.exam_resources)
    await call.answer()


@router.callback_query(Review.exam_resources)
async def get_exam_resources(call: CallbackQuery, state: FSMContext):
    await state.update_data(exam_resources=call.data)
    await call.message.answer("⭐ وضعیت نمره‌دهی استاد چطور بود؟", reply_markup=kb(GRADING_OPTIONS))
    await state.set_state(Review.grading)
    await call.answer()


@router.callback_query(Review.grading)
async def get_grading(call: CallbackQuery, state: FSMContext):
    await state.update_data(grading=call.data)
    await call.message.answer("📊 پیوستگی و یکپارچگی تدریس رو از ۱ تا ۱۰ نمره بده:", reply_markup=score_kb())
    await state.set_state(Review.score_continuity)
    await call.answer()


def _score(call: CallbackQuery):
    try:
        v = int(call.data)
    except (TypeError, ValueError):
        return None
    return v if 1 <= v <= 10 else None


@router.callback_query(Review.score_continuity)
async def score_continuity(call: CallbackQuery, state: FSMContext):
    v = _score(call)
    if v is None:
        await call.answer()
        return
    await state.update_data(teaching_continuity=v)
    await call.message.answer("🧠 دانش عمومی و تسلط استاد رو از ۱ تا ۱۰ نمره بده:", reply_markup=score_kb())
    await state.set_state(Review.score_knowledge)
    await call.answer()


@router.callback_query(Review.score_knowledge)
async def score_knowledge(call: CallbackQuery, state: FSMContext):
    v = _score(call)
    if v is None:
        await call.answer()
        return
    await state.update_data(knowledge=v)
    await call.message.answer("💬 پاسخگویی استاد به سوالاتتون رو از ۱ تا ۱۰ نمره بده:", reply_markup=score_kb())
    await state.set_state(Review.score_responsiveness)
    await call.answer()


@router.callback_query(Review.score_responsiveness)
async def score_responsiveness(call: CallbackQuery, state: FSMContext):
    v = _score(call)
    if v is None:
        await call.answer()
        return
    await state.update_data(responsiveness=v)
    await call.message.answer("📢 توانایی انتقال مطالب رو از ۱ تا ۱۰ نمره بده:", reply_markup=score_kb())
    await state.set_state(Review.score_communication)
    await call.answer()


@router.callback_query(Review.score_communication)
async def score_communication(call: CallbackQuery, state: FSMContext):
    v = _score(call)
    if v is None:
        await call.answer()
        return
    await state.update_data(communication=v)
    await call.message.answer("⏰ نظم و مدیریت کلاس رو از ۱ تا ۱۰ نمره بده:", reply_markup=score_kb())
    await state.set_state(Review.score_management)
    await call.answer()


@router.callback_query(Review.score_management)
async def score_management(call: CallbackQuery, state: FSMContext):
    v = _score(call)
    if v is None:
        await call.answer()
        return
    await state.update_data(class_management=v)
    await call.message.answer("📲 استاد از چه راهی با دانشجویان ارتباط داشت؟", reply_markup=kb(CONTACT_OPTIONS))
    await state.set_state(Review.contact)
    await call.answer()


@router.callback_query(Review.contact)
async def get_contact(call: CallbackQuery, state: FSMContext):
    await state.update_data(contact_methods=call.data)
    await call.message.answer(
        "✍️ حالا مهم‌ترین بخش: تجربه‌ای که بچه‌های ترم بعد باید بدونن رو بنویس.\n\n"
        "مثلاً:\n"
        "• برای امتحان باید تو طول ترم خوند یا شب امتحان جمع میشه؟\n"
        "• جزوه یا سوالات خاصی از ترم‌های قبل دست‌به‌دست میشه؟\n"
        "• نحوه‌ی طرح سوالات امتحان چطوره (تستی، تشریحی، از کجا میاد)؟\n"
        "• رفتار استاد با دانشجو، نکات و ریزه‌کاری‌های کلاس چیه؟\n\n"
        "⚠️ لطفاً از توهین و اطلاعات شخصی خودداری کن."
    )
    await state.set_state(Review.comment)
    await call.answer()


@router.message(Review.comment)
async def get_comment(message: Message, state: FSMContext):
    text = await read_text(message, 3, 1500)
    if not text:
        return
    await state.update_data(comment=text)
    data = await state.get_data()

    summary = (
        f"👀 اطلاعات ثبت‌شده:\n\n"
        f"🧑‍🏫 استاد: {data['professor']}\n"
        f"🎓 رشته: {data['faculty']}\n"
        f"📖 درس: {data['course']}\n"
        f"🗓️ ترم: {data['semester']}\n"
        f"📚 منابع: {data['resources']}\n"
        f"✅ حضور و غیاب: {data['attendance']}\n"
        f"📝 منابع امتحان: {data['exam_resources']}\n"
        f"⭐ نمره‌دهی: {data['grading']}\n"
        f"📊 پیوستگی: {data['teaching_continuity']}/10\n"
        f"🧠 تسلط: {data['knowledge']}/10\n"
        f"💬 پاسخگویی: {data['responsiveness']}/10\n"
        f"📢 انتقال مطلب: {data['communication']}/10\n"
        f"⏰ مدیریت کلاس: {data['class_management']}/10\n"
        f"📲 ارتباط: {data['contact_methods']}\n"
        f"✍️ توضیحات: {data['comment']}\n"
    )
    await message.answer(summary, reply_markup=kb(["✅ ثبت نهایی", "❌ لغو"]))
    await state.set_state(Review.confirm)


@router.callback_query(Review.confirm)
async def confirm(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.clear()  # clear first so a double tap can't save twice

    if call.data == "✅ ثبت نهایی":
        try:
            prof_id = await get_or_create_professor(data["professor"], data["faculty"])
            course_id = await get_or_create_course(prof_id, data["course"])
            await db.request("POST", "reviews", body={
                "professor_id": prof_id,
                "course_id": course_id,
                "faculty": data["faculty"],
                "semester": data["semester"],
                "resources": data["resources"],
                "attendance": data["attendance"],
                "exam_resources": data["exam_resources"],
                "grading": data["grading"],
                "teaching_continuity": data["teaching_continuity"],
                "knowledge": data["knowledge"],
                "responsiveness": data["responsiveness"],
                "communication": data["communication"],
                "class_management": data["class_management"],
                "contact_methods": data["contact_methods"],
                "comment": data["comment"],
                "telegram_user_id": call.from_user.id,
                "status": "pending",
            })
        except Exception as e:
            log.exception("saving review failed")
            await state.set_state(Review.confirm)
            await state.set_data(data)
            await call.message.answer("⚠️ مشکلی پیش اومد و نظرت ثبت نشد. چند لحظه بعد دوباره روی «✅ ثبت نهایی» بزن.")
            if ADMIN_ID:
                try:
                    await bot.send_message(ADMIN_ID, f"❌ خطا در ثبت نظر:\n{str(e)[:400]}")
                except Exception:
                    pass
            await call.answer()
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
        await call.message.answer(final_text, reply_markup=restart_kb(), parse_mode="HTML", disable_web_page_preview=True)

        if ADMIN_ID:
            try:
                await bot.send_message(ADMIN_ID, f"🔔 نظر جدید ثبت شد:\n\n{data['professor']} - {data['course']}")
            except Exception:
                pass
    else:
        await call.message.answer(
            "❌ <b>لغو شد.</b>\nبرای شروع دوباره روی دکمه‌ی زیر بزن 🔄",
            reply_markup=restart_kb(),
            parse_mode="HTML"
        )

    await call.answer()


# ---------------------------------------------------------------- fallbacks (e.g. after a restart the in-memory state is gone)
@router.callback_query()
async def stale_callback(call: CallbackQuery):
    await call.answer("این مرحله منقضی شده. /start رو بزن و از اول شروع کن.", show_alert=True)


@router.message()
async def fallback_message(message: Message):
    await message.answer("برای ثبت نظر /start رو بزن 🙂\n(اگه وسط ثبت نظر هستی، از دکمه‌های بالا انتخاب کن.)")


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
