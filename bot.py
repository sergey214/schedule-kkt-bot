"""Telegram-бот расписания Камчатского кооперативного техникума (очная форма).

Запускает:
  - бота (long polling),
  - планировщик: ежедневная сверка 07:00 (Камчатка) + проверка при старте,
  - мини-сервер Mini App: отдаёт app/index.html и data/schedule.json на порту PORT,
  - keepalive: самопинг каждые 10 минут, чтобы бесплатный тариф не засыпал.

Конфиг: config.json (копия config.example.json) либо переменные окружения.
"""
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp
import aiohttp.web as web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes)

import parser as P

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
APP_DIR = os.path.join(HERE, "app")
KAMCHATKA = ZoneInfo("Asia/Kamchatka")

cfg = {}
cfg_path = os.path.join(HERE, "config.json")
if os.path.exists(cfg_path):
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
TOKEN = os.environ.get("TELEGRAM_TOKEN") or cfg.get("telegram_token")
PORT = int(os.environ.get("PORT", cfg.get("port", 8080)))
MINI_APP_URL = (os.environ.get("MINI_APP_URL") or cfg.get("mini_app_url") or "").rstrip("/")
BASE_URL = (os.environ.get("BASE_URL") or cfg.get("base_url") or MINI_APP_URL).rstrip("/")

USERS_PATH = os.path.join(DATA_DIR, "users.json")


def load_users():
    if os.path.exists(USERS_PATH):
        with open(USERS_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_users(users):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(USERS_PATH, "w", encoding="utf-8") as f:
        json.dump(users, f, ensure_ascii=False, indent=1)


def load_schedule():
    path = os.path.join(DATA_DIR, "schedule.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return None


WEEKDAY_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]


def pairs_of(schedule, group, weekday):
    day = schedule["groups"].get(group, {}).get(weekday)
    return day["lessons"] if day else []


def format_lesson(l, idx):
    if idx is None:
        subject = l.get("subject")
        teacher = l.get("teacher")
        room = l.get("room")
        extra = l.get("extra") or []
    else:
        subject = l.get(f"subject{idx}")
        teacher = l.get(f"teacher{idx}")
        room = l.get(f"room{idx}")
        extra = l.get(f"extra{idx}") or []
    if not subject:
        return None
    parts = [subject]
    tail = ", ".join(x for x in (teacher, f"каб. №{room}" if room else None) if x)
    if tail:
        parts.append(tail)
    if extra:
        parts.append(", ".join(extra))
    return " — ".join(parts)


def format_day(schedule, group, weekday, date=None):
    lessons = pairs_of(schedule, group, weekday)
    if not lessons:
        return f"{weekday}" + (f" ({date})" if date else "") + " — пар нет 🎉"
    lines = []
    for l in lessons:
        time_str = l.get("time", "").strip()
        if l.get("common"):
            t = format_lesson(l, None) or l.get("raw", "")
            lines.append(f"{l['pair']}. {time_str}\n{t}")
        else:
            s1 = format_lesson(l, 1)
            s2 = format_lesson(l, 2)
            body = []
            if s1:
                body.append(f"П1: {s1}")
            if s2:
                body.append(f"П2: {s2}")
            if not body and l.get("raw"):
                body.append(l["raw"])
            lines.append(f"{l['pair']}. {time_str}\n" + "\n".join(body))
    header = f"📅 <b>{weekday}</b>" + (f" — {date}" if date else "") + f"\nГруппа <b>{group}</b>"
    return header + "\n\n" + "\n\n".join(lines)


def group_buttons(prefix, selected=None):
    schedule = load_schedule()
    names = list(schedule["groups"].keys()) if schedule else []
    rows = []
    row = []
    for name in names:
        if name != selected:
            row.append(InlineKeyboardButton(name, callback_data=f"{prefix}:{name}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    users = load_users()
    uid = str(update.effective_user.id)
    users.setdefault(uid, {"name": update.effective_user.first_name, "groups": []})
    save_users(users)
    text = (
        "Привет! Это расписание очной формы Камчатского кооперативного техникума.\n\n"
        "Выбери свою группу — и я буду присылать изменения, когда они появятся.\n\n"
        "Команды: /today — на сегодня, /week — на неделю, /changes — свежие изменения, /group — сменить группу."
    )
    kb = []
    if MINI_APP_URL:
        kb.append([InlineKeyboardButton("📱 Открыть расписание (Mini App)", web_app=WebAppInfo(url=MINI_APP_URL))])
    kb.append([InlineKeyboardButton("✅ Выбрать группу", callback_data="choose_group")])
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(kb))


async def cmd_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Выбери свою группу:", reply_markup=group_buttons("set"))


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    users = load_users()
    uid = str(update.effective_user.id)
    schedule = load_schedule()
    if not schedule:
        await update.message.reply_text("Расписание ещё не загружено, попробуй позже.")
        return
    saved = users.get(uid, {}).get("groups") or []
    if not saved:
        await update.message.reply_text("Сначала выбери группу:", reply_markup=group_buttons("set"))
        return
    now = datetime.now(KAMCHATKA)
    wd = WEEKDAY_RU[now.weekday()]
    if wd == "Воскресенье":
        await update.message.reply_text("Сегодня воскресенье — пар нет 🎉")
        return
    out = []
    for g in saved:
        out.append(format_day(schedule, g, wd, schedule["groups"].get(g, {}).get(wd, {}).get("date")))
    await update.message.reply_text("\n\n".join(out), parse_mode=ParseMode.HTML)


async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    users = load_users()
    uid = str(update.effective_user.id)
    schedule = load_schedule()
    if not schedule:
        await update.message.reply_text("Расписание ещё не загружено, попробуй позже.")
        return
    saved = users.get(uid, {}).get("groups") or []
    if not saved:
        await update.message.reply_text("Сначала выбери группу:", reply_markup=group_buttons("set"))
        return
    for g in saved:
        lines = [f"📅 <b>{g}</b> — {schedule.get('week_start', '')}–{schedule.get('week_end', '')}"]
        for wd in schedule.get("days_order", []):
            day = schedule["groups"].get(g, {}).get(wd)
            if not day or not day["lessons"]:
                lines.append(f"\n<b>{wd}</b>: пар нет")
            else:
                lines.append(f"\n<b>{wd}</b> ({day['date']}):")
                for l in day["lessons"]:
                    if l.get("common"):
                        lines.append(f"  {l['pair']}. {l['time']} — {l['raw']}")
                    else:
                        if l.get("raw1"):
                            lines.append(f"  {l['pair']}. {l['time']} П1 — {l['raw1']}")
                        if l.get("raw2"):
                            lines.append(f"  {l['pair']}. {l['time']} П2 — {l['raw2']}")
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_changes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    schedule = load_schedule()
    note = (schedule or {}).get("changes_note")
    when = (schedule or {}).get("parsed_at")
    text = "Сведений об изменениях нет — таблица совпадает с последней загрузкой."
    if note:
        text = f"На сайте: {note}\nОбновлено: {when}"
    await update.message.reply_text(text)


async def cb_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    users = load_users()
    uid = str(update.effective_user.id)
    if data == "choose_group":
        await q.message.reply_text("Выбери свою группу:", reply_markup=group_buttons("set"))
        await q.answer()
        return
    if data.startswith("set:"):
        group = data[4:]
        user = users.setdefault(uid, {"name": update.effective_user.first_name, "groups": []})
        if group not in user["groups"]:
            user["groups"].append(group)
        save_users(users)
        await q.message.reply_text(f"Запомнил: {group}. Теперь /today покажет твоё расписание.")
        await q.answer("Готово")
        return


# ---------- планировщик и keepalive ----------

def next_run(hour, minute):
    now = datetime.now(KAMCHATKA)
    run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if run <= now:
        run += timedelta(days=1)
    return run


async def daily_check(app: Application):
    users = load_users()
    try:
        schedule, changes = P.refresh(DATA_DIR)
    except Exception as e:
        log.error("Не удалось обновить расписание: %s", e)
        for uid in users:
            try:
                await app.bot.send_message(int(uid), f"⚠️ Не удалось проверить расписание: {e}")
            except Exception:
                pass
        return
    if not changes:
        log.info("Сверка: изменений нет")
        return
    by_group = {}
    global_msgs = []
    for g, text in changes:
        if g:
            by_group.setdefault(g, []).append(text)
        else:
            global_msgs.append(text)
    for uid, u in users.items():
        subscribed = set(u.get("groups") or [])
        msgs = list(global_msgs)
        for g in subscribed:
            msgs.extend(by_group.get(g, []))
        if not msgs:
            continue
        text = "🔔 <b>Изменения в расписании</b>\n\n" + "\n\n".join(msgs)
        try:
            await app.bot.send_message(int(uid), text, parse_mode=ParseMode.HTML)
        except Exception as e:
            log.warning("Не отправилось %s: %s", uid, e)


async def scheduler_loop(app: Application):
    await daily_check(app)
    while True:
        target = next_run(7, 0)
        wait = (target - datetime.now(KAMCHATKA)).total_seconds()
        log.info("Следующая сверка через %.0f сек", wait)
        await asyncio.sleep(max(wait, 1))
        await daily_check(app)


async def keepalive(app: Application):
    """Самопинг каждые 10 минут, чтобы на бесплатном тарифе сервис не засыпал."""
    if not BASE_URL:
        log.info("BASE_URL не задан — keepalive выключен")
        return
    async with aiohttp.ClientSession() as s:
        while True:
            await asyncio.sleep(600)
            try:
                async with s.get(f"{BASE_URL}/healthz", timeout=aiohttp.ClientTimeout(total=30)) as r:
                    log.info("keepalive ping: %s", r.status)
            except Exception as e:
                log.warning("keepalive: %s", e)


# ---------- сервер Mini App ----------

async def h_index(request):
    return web.FileResponse(os.path.join(APP_DIR, "index.html"))


async def h_schedule(request):
    path = os.path.join(DATA_DIR, "schedule.json")
    if not os.path.exists(path):
        return web.json_response({"error": "not_ready"}, status=503)
    return web.FileResponse(path, headers={"Cache-Control": "no-store"})


async def h_health(request):
    return web.json_response({"ok": True})


def main():
    if not TOKEN:
        raise SystemExit("Нет токена: создай config.json по образцу config.example.json или задай переменную TELEGRAM_TOKEN")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("group", cmd_group))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("week", cmd_week))
    app.add_handler(CommandHandler("changes", cmd_changes))
    app.add_handler(CallbackQueryHandler(cb_query))

    web_app = web.Application()
    web_app.router.add_get("/", h_index)
    web_app.router.add_get("/schedule.json", h_schedule)
    web_app.router.add_get("/healthz", h_health)

    async def run():
        runner = web.AppRunner(web_app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        log.info("Mini App сервер на порту %s", PORT)
        tasks = [asyncio.create_task(scheduler_loop(app)), asyncio.create_task(keepalive(app))]
        try:
            await app.initialize()
            await app.start()
            await app.updater.start_polling(drop_pending_updates=True)
            await asyncio.Event().wait()
        finally:
            for t in tasks:
                t.cancel()

    asyncio.run(run())


if __name__ == "__main__":
    main()
