# -*- coding: utf-8 -*-
import os
import asyncio
import logging
logging.getLogger("httpx").setLevel(logging.WARNING)
from typing import List
from flask import Flask
import threading

app = Flask(__name__)

@app.route('/')
def home():
    return "Bot is running!"

def run_web():
    app.run(host="0.0.0.0", port=8080)

import psycopg2
import psycopg2.extras as pgx

from telegram import Update, ReplyKeyboardMarkup, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    CallbackQueryHandler,   # ← جديد
    filters,
)


# =======================
# إعدادات عامة + تسجيل
# =======================
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("badi-shop-bot")

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not TOKEN:
    raise RuntimeError("BOT_TOKEN is required")

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if not DATABASE_URL:
    # Heroku عادة يوفّر DATABASE_URL تلقائيًا عند إضافة Postgres
    raise RuntimeError("DATABASE_URL is required (Heroku Postgres)")


# =======================
# اتصال قاعدة البيانات
# =======================
def get_connection():
    ssl_mode = "require" if "render.com" in DATABASE_URL or "heroku" in DATABASE_URL else "disable"
    return psycopg2.connect(
        DATABASE_URL, sslmode=ssl_mode, cursor_factory=pgx.RealDictCursor
    )

def init_db():
    """تهيئة الجداول + أعمدة epoch + جدول الإعدادات + أعمدة game."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            # جدول الأكواد (المخزون)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS codes (
                    id SERIAL PRIMARY KEY,
                    game TEXT DEFAULT 'PUBG',
                    offer_name TEXT NOT NULL,
                    code TEXT NOT NULL,
                    buy_price NUMERIC DEFAULT 0,
                    sell_price NUMERIC DEFAULT 0,
                    epoch INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            cur.execute("ALTER TABLE codes ADD COLUMN IF NOT EXISTS epoch INTEGER DEFAULT 0;")
            cur.execute("ALTER TABLE codes ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;")
            cur.execute("ALTER TABLE codes ADD COLUMN IF NOT EXISTS game TEXT DEFAULT 'PUBG';")

            # جدول المبيعات
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sales (
                    id SERIAL PRIMARY KEY,
                    game TEXT DEFAULT 'PUBG',
                    offer_name TEXT NOT NULL,
                    code TEXT NOT NULL,
                    buy_price NUMERIC,
                    sell_price NUMERIC,
                    profit NUMERIC,
                    epoch INTEGER DEFAULT 0,
                    sold_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            cur.execute("ALTER TABLE sales ADD COLUMN IF NOT EXISTS epoch INTEGER DEFAULT 0;")
            cur.execute("ALTER TABLE sales ADD COLUMN IF NOT EXISTS sold_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;")
            cur.execute("ALTER TABLE sales ADD COLUMN IF NOT EXISTS game TEXT DEFAULT 'PUBG';")

            # إعدادات عامة
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    val TEXT NOT NULL
                );
                """
            )
            # current_epoch الافتراضي
            cur.execute(
                "INSERT INTO settings(key, val) VALUES ('current_epoch','0') "
                "ON CONFLICT (key) DO NOTHING;"
            )
            conn.commit()


def _get_setting(key: str, default: str = "0") -> str:
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT val FROM settings WHERE key=%s", (key,))
        row = cur.fetchone()
        return (row["val"] if row else default)


def _set_setting(key: str, val: str):
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO settings(key, val) VALUES (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET val=EXCLUDED.val",
            (key, val),
        )
        conn.commit()


def get_current_epoch() -> int:
    try:
        return int(_get_setting("current_epoch", "0"))
    except Exception:
        return 0


def set_current_epoch(v: int):
    _set_setting("current_epoch", str(int(v)))


def format_money(x) -> str:
    try:
        return f"{float(x):.2f}"
    except Exception:
        return str(x)


# =======================
# العروض + القوائم
# =======================
OFFERS = {
    "PUBG": [
        "60 شدة",
        "325 شدة",
        "660 شدة",
        "1800 شدة",
        "3850 شدة",
        "8100 شدة",
    ],
    "Free Fire": [
        "100 دايموند",
        "210 دايموند",
        "520 دايموند",
        "1060 دايموند",
        "2180 دايموند",
    ],
}

main_keyboard = [
    ["الألعاب", "إضافة أكواد"],
    ["إضافة سعر", "إحصائيات البيع"],
    ["أكواد متبقية", "إجمالي شراء/فايدة"],
]

games_keyboard = [["PUBG"], ["Free Fire"], ["عودة"]]


def get_offers_keyboard(game: str) -> List[List[str]]:
    items = OFFERS.get(game, [])
    rows, row = [], []
    for i, name in enumerate(items, 1):
        row.append(name)
        if i % 2 == 0:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(["عودة"])
    return rows


offer_options_keyboard = [["سحب كود", "إلغاء"], ["عودة"]]


def is_valid_offer(game: str, name: str) -> bool:
    return name in OFFERS.get(game, [])


# =======================
# محادثة إضافة الأكواد
# =======================
ADD_CODES_SELECT_GAME, ADD_CODES_SELECT_OFFER, ADD_CODES_INPUT = range(3)


async def add_code_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "اختر اللعبة لإضافة أكواد:",
        reply_markup=ReplyKeyboardMarkup(games_keyboard, resize_keyboard=True),
    )
    return ADD_CODES_SELECT_GAME


async def add_code_select_game(update: Update, context: ContextTypes.DEFAULT_TYPE):
    game = (update.message.text or "").strip()
    if game == "عودة":
        await update.message.reply_text(
            "تم الرجوع إلى القائمة الرئيسية:",
            reply_markup=ReplyKeyboardMarkup(main_keyboard, resize_keyboard=True),
        )
        return ConversationHandler.END

    if game not in OFFERS:
        await update.message.reply_text("الرجاء اختيار لعبة صحيحة من الأزرار.")
        return ADD_CODES_SELECT_GAME

    context.user_data["current_game"] = game
    await update.message.reply_text(
        f"اختر العرض الذي تريد إضافة أكواد له ({game}):",
        reply_markup=ReplyKeyboardMarkup(get_offers_keyboard(game), resize_keyboard=True),
    )
    return ADD_CODES_SELECT_OFFER


async def add_code_select_offer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    game = context.user_data.get("current_game")
    text = update.message.text
    if text == "عودة":
        await update.message.reply_text(
            "اختر اللعبة:",
            reply_markup=ReplyKeyboardMarkup(games_keyboard, resize_keyboard=True),
        )
        return ADD_CODES_SELECT_GAME

    if not (game and is_valid_offer(game, text)):
        await update.message.reply_text("الرجاء اختيار عرض صحيح من الأزرار.")
        return ADD_CODES_SELECT_OFFER

    context.user_data["current_offer"] = text
    await update.message.reply_text(
        f"أرسل الأكواد المراد تخزينها للعبة {game} والعرض {text}، كل كود في سطر منفصل.\n\nمثال:\nCODE1\nCODE2\nCODE3"
    )
    return ADD_CODES_INPUT


async def add_code_save(update: Update, context: ContextTypes.DEFAULT_TYPE):
    game = context.user_data.get("current_game")
    offer = context.user_data.get("current_offer")
    codes_text = (update.message.text or "").strip()
    codes_list = [c.strip() for c in codes_text.split("\n") if c.strip()]

    if not game or not offer or not codes_list:
        await update.message.reply_text("لم يتم استلام أكواد. أعد المحاولة من جديد.")
        return ConversationHandler.END

    epoch = get_current_epoch()
    with get_connection() as conn:
        with conn.cursor() as cur:
            for code in codes_list:
                cur.execute(
                    "INSERT INTO codes (game, offer_name, code, epoch) VALUES (%s, %s, %s, %s)",
                    (game, offer, code, epoch),
                )
            conn.commit()

    await update.message.reply_text(
        f"تم تخزين {len(codes_list)} كود/أكواد للعبة {game} - العرض {offer}.",
        reply_markup=ReplyKeyboardMarkup(main_keyboard, resize_keyboard=True),
    )
    return ConversationHandler.END


conv_add_code = ConversationHandler(
    entry_points=[MessageHandler(filters.Regex("^إضافة أكواد$"), add_code_start)],
    states={
        ADD_CODES_SELECT_GAME: [
            MessageHandler(filters.TEXT & ~filters.COMMAND, add_code_select_game)
        ],
        ADD_CODES_SELECT_OFFER: [
            MessageHandler(filters.TEXT & ~filters.COMMAND, add_code_select_offer)
        ],
        ADD_CODES_INPUT: [
            MessageHandler(filters.TEXT & ~filters.COMMAND, add_code_save)
        ],
    },
    fallbacks=[MessageHandler(filters.Regex("^عودة$"), add_code_start)],
)

# =======================
# محادثة إضافة سعر
# =======================
ADD_PRICE_SELECT_GAME, ADD_PRICE_SELECT_OFFER, ADD_PRICE_INPUT = range(3)


async def add_price_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "اختر اللعبة لضبط الأسعار:",
        reply_markup=ReplyKeyboardMarkup(games_keyboard, resize_keyboard=True),
    )
    return ADD_PRICE_SELECT_GAME


async def add_price_select_game(update: Update, context: ContextTypes.DEFAULT_TYPE):
    game = (update.message.text or "").strip()
    if game == "عودة":
        await update.message.reply_text(
            "تم الرجوع إلى القائمة الرئيسية:",
            reply_markup=ReplyKeyboardMarkup(main_keyboard, resize_keyboard=True),
        )
        return ConversationHandler.END

    if game not in OFFERS:
        await update.message.reply_text("الرجاء اختيار لعبة صحيحة من الأزرار.")
        return ADD_PRICE_SELECT_GAME

    context.user_data["current_game_price"] = game
    await update.message.reply_text(
        f"اختر العرض لضبط الأسعار ({game}):",
        reply_markup=ReplyKeyboardMarkup(get_offers_keyboard(game), resize_keyboard=True),
    )
    return ADD_PRICE_SELECT_OFFER


async def add_price_select_offer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    game = context.user_data.get("current_game_price")
    text = update.message.text
    if text == "عودة":
        await update.message.reply_text(
            "اختر اللعبة:",
            reply_markup=ReplyKeyboardMarkup(games_keyboard, resize_keyboard=True),
        )
        return ADD_PRICE_SELECT_GAME

    if not (game and is_valid_offer(game, text)):
        await update.message.reply_text("الرجاء اختيار عرض صحيح من الأزرار.")
        return ADD_PRICE_SELECT_OFFER

    context.user_data["current_offer_price"] = text
    await update.message.reply_text(
        "أرسل سعر الشراء وسعر البيع بالصيغة:\nسعر_شراء,سعر_بيع\n\nمثال:\n40,50",
    )
    return ADD_PRICE_INPUT


async def add_price_save(update: Update, context: ContextTypes.DEFAULT_TYPE):
    game = context.user_data.get("current_game_price")
    offer = context.user_data.get("current_offer_price")
    try:
        buy_price, sell_price = map(float, (update.message.text or "").split(","))
    except Exception:
        await update.message.reply_text("⚠️ صيغة غير صحيحة. جرّب مثل: 40,50")
        return ADD_PRICE_INPUT

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE codes SET buy_price=%s, sell_price=%s "
                "WHERE game=%s AND offer_name=%s AND buy_price=0",
                (buy_price, sell_price, game, offer),
            )
            updated = cur.rowcount
            conn.commit()

    await update.message.reply_text(
        f"تم تحديث الأسعار ({updated} كود) للعبة {game} - العرض {offer}.",
        reply_markup=ReplyKeyboardMarkup(main_keyboard, resize_keyboard=True),
    )
    return ConversationHandler.END


conv_add_price = ConversationHandler(
    entry_points=[MessageHandler(filters.Regex("^إضافة سعر$"), add_price_start)],
    states={
        ADD_PRICE_SELECT_GAME: [
            MessageHandler(filters.TEXT & ~filters.COMMAND, add_price_select_game)
        ],
        ADD_PRICE_SELECT_OFFER: [
            MessageHandler(filters.TEXT & ~filters.COMMAND, add_price_select_offer)
        ],
        ADD_PRICE_INPUT: [
            MessageHandler(filters.TEXT & ~filters.COMMAND, add_price_save)
        ],
    },
    fallbacks=[MessageHandler(filters.Regex("^عودة$"), add_price_start)],
)

# =======================
# تقارير/إحصائيات
# =======================
async def show_remaining_codes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT game, offer_name, COUNT(*) AS cnt
            FROM codes
            GROUP BY game, offer_name
            ORDER BY game, offer_name
            """
        )
        rows = cur.fetchall()

    if not rows:
        await update.message.reply_text("لا توجد أكواد مخزنة حالياً.")
        return

    lines = ["📦 الأكواد المتبقية لكل لعبة/عرض:"]
    last_game = None
    for r in rows:
        game, offer_name, cnt = r["game"], r["offer_name"], r["cnt"]
        if game != last_game:
            lines.append(f"\n🎮 {game}:")
            last_game = game
        lines.append(f"  • {offer_name}: {cnt}")
    await update.message.reply_text("\n".join(lines))


async def show_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    epoch = get_current_epoch()
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT game, offer_name,
                   COUNT(*) AS n_sales,
                   COALESCE(SUM(buy_price),0) AS buy_sum,
                   COALESCE(SUM(sell_price),0) AS sell_sum,
                   COALESCE(SUM(profit),0) AS profit_sum
            FROM sales
            WHERE epoch=%s
            GROUP BY game, offer_name
            ORDER BY game, offer_name
            """,
            (epoch,),
        )
        rows = cur.fetchall()

    if not rows:
        await update.message.reply_text("لا توجد مبيعات في الـ epoch الحالي.")
        return

    lines = [f"📊 إحصائيات المبيعات (epoch={epoch}):"]
    last_game = None
    for r in rows:
        game, offer, n = r["game"], r["offer_name"], r["n_sales"]
        buy_sum, sell_sum, profit_sum = r["buy_sum"], r["sell_sum"], r["profit_sum"]
        if game != last_game:
            lines.append(f"\n🎮 {game}:")
            last_game = game
        lines.append(
            f"  • {offer}: {n} عملية | شراء {format_money(buy_sum)} | بيع {format_money(sell_sum)} | ربح {format_money(profit_sum)}"
        )
    await update.message.reply_text("\n".join(lines))


async def show_totals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    epoch = get_current_epoch()
    with get_connection() as conn, conn.cursor() as cur:
        # المخزون الحالي (حسب الـ epoch الحالي فقط)
        cur.execute(
            """
            SELECT
                COALESCE(SUM(buy_price),0) AS inv_buy_sum,
                COALESCE(SUM(sell_price),0) AS inv_sell_sum,
                COUNT(*) AS inv_cnt
            FROM codes
            WHERE epoch=%s
            """,
            (epoch,),
        )
        inv = cur.fetchone() or {"inv_buy_sum": 0, "inv_sell_sum": 0, "inv_cnt": 0}
        inv_profit = float(inv["inv_sell_sum"]) - float(inv["inv_buy_sum"])

        # المبيعات المنجزة (الـ epoch الحالي فقط)
        cur.execute(
            """
            SELECT
                COALESCE(SUM(buy_price),0) AS sales_buy_sum,
                COALESCE(SUM(sell_price),0) AS sales_sell_sum,
                COALESCE(SUM(profit),0) AS sales_profit,
                COUNT(*) AS sales_cnt
            FROM sales
            WHERE epoch=%s
            """,
            (epoch,),
        )
        s = cur.fetchone() or {"sales_buy_sum": 0, "sales_sell_sum": 0, "sales_profit": 0, "sales_cnt": 0}

    # الإجماليات
    total_capital = float(inv["inv_buy_sum"]) + float(s["sales_buy_sum"])
    total_sell    = float(inv["inv_sell_sum"]) + float(s["sales_sell_sum"])
    total_profit  = float(inv_profit) + float(s["sales_profit"])

    text = (
        "📦 المخزون الحالي:\n"
        f"• عدد الأكواد: {inv['inv_cnt']}\n"
        f"• رأس المال المستخدم: {format_money(inv['inv_buy_sum'])}\n"
        f"• قيمة البيع الإجمالية: {format_money(inv['inv_sell_sum'])}\n"
        f"• ربح محتمل: {format_money(inv_profit)}\n\n"
        "💸 المبيعات المنجزة:\n"
        f"• عدد العمليات: {s['sales_cnt']}\n"
        f"• تكلفة الشراء: {format_money(s['sales_buy_sum'])}\n"
        f"• قيمة البيع: {format_money(s['sales_sell_sum'])}\n"
        f"• ربح محقق: {format_money(s['sales_profit'])}\n\n"
        "📈 الإجمالي (مخزون + مبيعات):\n"
        f"• رأس المال: {format_money(total_capital)}\n"
        f"• قيمة البيع: {format_money(total_sell)}\n"
        f"• الربح الكلي: {format_money(total_profit)}\n\n"
        "🔄 ملاحظة: التصفير يجعل الأكواد الحالية تُحسب كمخزون جديد بدءًا من الآن، دون حذف الأكواد."
    )

    # زر التصفير (Inline)
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔄 تصفير الإحصائيات", callback_data="reset_stats")]]
    )
    await update.message.reply_text(text, reply_markup=kb)



# =======================
# الرسائل العامة
# =======================
async def reset_stats_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    old_epoch = get_current_epoch()
    new_epoch = old_epoch + 1

    # نقل المخزون الحالي إلى الـ epoch الجديد
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE codes SET epoch=%s WHERE epoch=%s", (new_epoch, old_epoch))
        conn.commit()

    # حفظ الـ epoch الجديد
    set_current_epoch(new_epoch)

    # إزالة الأزرار من الرسالة القديمة وإعلام المستخدم
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    await query.message.reply_text("✅ تم تصفير الإحصائيات. سيُحتسب المخزون الحالي كبداية جديدة من الآن.")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "مرحبًا 👋\nاختر من القائمة:",
        reply_markup=ReplyKeyboardMarkup(main_keyboard, resize_keyboard=True),
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()

    # ===== القائمة الرئيسية =====
    if text == "الألعاب":
        await update.message.reply_text(
            "اختر اللعبة:",
            reply_markup=ReplyKeyboardMarkup(games_keyboard, resize_keyboard=True),
        )
        return

    if text == "إحصائيات البيع":
        return await show_stats(update, context)

    if text == "أكواد متبقية":
        return await show_remaining_codes(update, context)

    if text == "إجمالي شراء/فايدة":
        return await show_totals(update, context)

    # ===== اختيار لعبة =====
    if text in OFFERS.keys():
        context.user_data["selected_game"] = text
        context.user_data.pop("selected_offer", None)
        await update.message.reply_text(
            f"اختر العرض ({text}):",
            reply_markup=ReplyKeyboardMarkup(get_offers_keyboard(text), resize_keyboard=True),
        )
        return

    # ===== اختيار عرض ضمن اللعبة المختارة =====
    current_game = context.user_data.get("selected_game")
    if current_game and text in OFFERS.get(current_game, []):
        context.user_data["selected_offer"] = text
        await update.message.reply_text(
            f"لقد اخترت {current_game} / {text}. اختر التالي:",
            reply_markup=ReplyKeyboardMarkup(offer_options_keyboard, resize_keyboard=True),
        )
        return

    # ===== تنفيذ سحب كود =====
    if text == "سحب كود":
        game = context.user_data.get("selected_game")
        offer = context.user_data.get("selected_offer")
        if not (game and offer):
            await update.message.reply_text("اختر لعبة ثم عرضاً أولاً.")
            return

        epoch = get_current_epoch()
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, code, COALESCE(buy_price,0) AS buy, COALESCE(sell_price,0) AS sell "
                    "FROM codes "
                    "WHERE game=%s AND offer_name=%s AND epoch=%s "
                    "ORDER BY id ASC LIMIT 1",
                    (game, offer, epoch),
                )
                row = cur.fetchone()

                if not row:
                    await update.message.reply_text("لا يوجد أكواد متاحة لهذا العرض.")
                    return

                code_id, code, buy, sell = row["id"], row["code"], row["buy"], row["sell"]
                profit = (sell or 0) - (buy or 0)

                cur.execute(
                    "INSERT INTO sales (game, offer_name, code, buy_price, sell_price, profit, epoch) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (game, offer, code, buy, sell, profit, epoch),
                )
                cur.execute("DELETE FROM codes WHERE id=%s", (code_id,))
                conn.commit()

        await update.message.reply_text(
            f"تم سحب كود [{game}] {offer}:\n"
            f"الكود: {code}\n"
            f"سعر الشراء: {format_money(buy)}\n"
            f"سعر البيع: {format_money(sell)}\n"
            f"الربح: {format_money(profit)}"
        )
        return

    # ===== أزرار عامة =====
    if text == "إلغاء":
        game = context.user_data.get("selected_game") or "PUBG"
        await update.message.reply_text(
            "تم الإلغاء، عد إلى العروض:",
            reply_markup=ReplyKeyboardMarkup(get_offers_keyboard(game), resize_keyboard=True),
        )
        return

    if text == "عودة":
        await update.message.reply_text(
            "تم الرجوع إلى القائمة الرئيسية:",
            reply_markup=ReplyKeyboardMarkup(main_keyboard, resize_keyboard=True),
        )
        return

    # ===== الافتراضي =====
    await update.message.reply_text("اختر أحد الخيارات من الأزرار.")


# =======================
# main
# =======================
def build_application():
    init_db()
    app = ApplicationBuilder().token(TOKEN).build()

    # 1) محادثات يجب إضافتها قبل الهاندلر العام
    app.add_handler(conv_add_code)
    app.add_handler(conv_add_price)

    # 2) أوامر
    app.add_handler(CommandHandler("start", start))

    # 3) الهاندلر العام
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    app.add_handler(CallbackQueryHandler(reset_stats_cb, pattern=r"^reset_stats$"))

    return app


def main():
    app = build_application()
    logger.info("✅ Bot is running. Press Ctrl+C to stop.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

# --- Keep Render web service alive (fake HTTP server) ---
from threading import Thread
from http.server import BaseHTTPRequestHandler, HTTPServer

class PingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running")

def run_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), PingHandler)
    server.serve_forever()

Thread(target=run_server).start()

if __name__ == "__main__":
    threading.Thread(target=run_web).start()
    main()
