"""Парсер расписания очной формы Камчатского кооперативного техникума (koop41.ru)."""
import io
import os
import re
import json
import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
import openpyxl

SITE_URL = "https://koop41.ru/schedule"
KAMCHATKA = ZoneInfo("Asia/Kamchatka")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
}

WEEKDAYS = {
    "понедельник": "Понедельник", "вторник": "Вторник", "среда": "Среда",
    "четверг": "Четверг", "пятница": "Пятница", "суббота": "Суббота",
}


def _get(url, timeout=90, retries=3):
    import time
    last_exc = None
    for i in range(retries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r.content
        except Exception as e:
            last_exc = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"Не удалось скачать {url}: {last_exc}")


def find_full_time_file_link():
    """Возвращает (drive_file_id, week_label, changes_note) со страницы расписания."""
    html = _get(SITE_URL).decode("utf-8", "ignore")
    file_id = None
    for href, inner in re.findall(
        r'<a[^>]+href="(https://(?:docs|drive)\.google\.com[^"]*)"[^>]*>(.*?)</a>', html, re.S
    ):
        text = re.sub(r"<[^>]+>", " ", inner)
        text = re.sub(r"\s+", " ", text).strip()
        if text == "Очная форма":
            m = re.search(r"/file/d/([A-Za-z0-9_-]+)", href)
            if m:
                file_id = m.group(1)
            break
    if not file_id:
        raise RuntimeError("Не нашёл ссылку на файл очной формы на странице сайта")

    pos = html.find(">Очная форма<")
    if pos == -1:
        pos = html.find("Очная форма")
    chunk = html[pos:pos + 3000]
    week_label = None
    m_week = re.search(r"\d{1,2}-\d{1,2}\s+[а-яё]+\s+\d{4}", chunk)
    if m_week:
        week_label = m_week.group(0)
    note = None
    m_note = re.search(r"Внесены изменения[^<]*", chunk)
    if m_note:
        note = re.sub(r"\s+", " ", m_note.group(0)).strip()
    return file_id, week_label, note


def download_schedule_xlsx():
    file_id, week_label, note = find_full_time_file_link()
    url = f"https://drive.google.com/uc?export=download&id={file_id}"
    data = _get(url)
    if data[:2] != b"PK" and data[:5] != b"%PDF-":
        raise RuntimeError("Файл расписания имеет неожиданный формат")
    return data, file_id, week_label, note


def parse_xlsx(data: bytes):
    """Разбирает xlsx расписания в структуру JSON."""
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    ws = wb.active

    merged_value = {}
    for rng in ws.merged_cells.ranges:
        v = ws.cell(rng.min_row, rng.min_col).value
        if v is None or str(v).strip() == "":
            continue
        for row in range(rng.min_row, rng.max_row + 1):
            for col in range(rng.min_col, rng.max_col + 1):
                merged_value[(row, col)] = v

    def cell_raw(r, c):
        if (r, c) in merged_value:
            return merged_value[(r, c)]
        return ws.cell(r, c).value

    ranges = list(ws.merged_cells.ranges)

    def merged_span(r, c):
        for x in ranges:
            if x.min_row <= r <= x.max_row and x.min_col <= c <= x.max_col:
                return x
        return None

    max_row, max_col = ws.max_row, ws.max_column

    week_text = ""
    for r in range(1, 8):
        for c in range(1, 4):
            v = ws.cell(r, c).value
            if v and "расписание с" in str(v).lower():
                week_text = re.sub(r"\s+", " ", str(v)).strip()

    groups = {}
    group_order = []
    for c in range(4, max_col + 1):
        v = cell_raw(7, c)
        if v is None:
            continue
        name = str(v).strip()
        if not name or name.lower().startswith("подгруппа"):
            continue
        span = merged_span(7, c)
        col_start = span.min_col if (span and span.min_row == 7 and span.max_row == 7) else c
        if col_start == c and not any(g[1] == c for g in group_order):
            groups[name] = c
            group_order.append((name, c))

    def _split_lesson(raw_str):
        """Из текста ячейки выделяет предмет, преподавателя, кабинет и примечания."""
        lines = [x.strip() for x in raw_str.splitlines() if x.strip()]
        subject = lines[0] if lines else re.sub(r"\s+", " ", raw_str).strip()
        teacher, room, extra = None, None, []
        for line in lines[1:]:
            m_room = re.search(r"№\s*([0-9]{1,3}[А-Яа-я]?)", line)
            if m_room and room is None:
                room = m_room.group(1)
            m_teach = re.search(r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+[А-ЯЁ]\.[А-ЯЁ]\.", line)
            if m_teach and teacher is None:
                teacher = m_teach.group(0)
            rest = re.sub(r"№\s*[0-9]{1,3}[А-Яа-я]?", "", line)
            rest = re.sub(r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+[А-ЯЁ]\.[А-ЯЁ]\.", "", rest).strip(" ,")
            if rest:
                extra.append(rest)
        return subject, teacher, room, extra

    def parse_lesson(raw, pair_no, time_str, common):
        if raw is None:
            return None
        raw_str = str(raw).strip()
        text = re.sub(r"\s+", " ", raw_str).strip()
        if not text:
            return None
        subject, teacher, room, extra = _split_lesson(raw_str)
        return {
            "pair": pair_no,
            "time": time_str,
            "subject": subject,
            "teacher": teacher,
            "room": room,
            "extra": extra,
            "raw": text,
        }

    days_order = []
    schedule = {name: {} for name, _ in group_order}

    day_rows = []
    seen_dates = set()
    for r in range(1, max_row + 1):
        v = cell_raw(r, 1)
        if not v:
            continue
        s = str(v)
        m = re.search(r"(\d{2}\.\d{2}\.\d{4})", s)
        wd = None
        for k, name in WEEKDAYS.items():
            if k in s.lower():
                wd = name
                break
        if m and wd and m.group(1) not in seen_dates:
            seen_dates.add(m.group(1))
            day_rows.append((r, m.group(1), wd))

    for di, (start_row, date, weekday) in enumerate(day_rows):
        end_row = day_rows[di + 1][0] if di + 1 < len(day_rows) else max_row + 1
        rows = []
        for r in range(start_row, end_row):
            pair_no = cell_raw(r, 2)
            if pair_no is None or not re.match(r"^\s*\d+\s*$", str(pair_no)):
                continue
            pair_no = int(pair_no)
            time_str = re.sub(r"\s+", " ", str(cell_raw(r, 3) or "")).strip()
            rows.append((r, pair_no, time_str))
        for name, c in group_order:
            col1, col2 = c, c + 1
            lessons = []
            for r, pair_no, time_str in rows:
                v1 = cell_raw(r, col1)
                v2 = cell_raw(r, col2)
                s1 = str(v1).strip() if v1 is not None and str(v1).strip() else None
                s2 = str(v2).strip() if v2 is not None and str(v2).strip() else None
                span1 = merged_span(r, col1)
                common = bool(span1) and span1.min_col <= col1 and col2 <= span1.max_col
                if common and not s1:
                    continue
                if not s1 and not s2:
                    continue
                if common:
                    parsed = parse_lesson(s1, pair_no, time_str, common=True)
                    parsed["common"] = True
                    parsed["sub1"] = s1
                    parsed["sub2"] = s1
                    lesson = parsed
                else:
                    lesson = {"pair": pair_no, "time": time_str, "common": False}
                    for idx, s in ((1, s1), (2, s2)):
                        if s:
                            parsed = parse_lesson(s, pair_no, time_str, common=False)
                            lesson.update({f"{k}{idx}": v for k, v in parsed.items() if k not in ("pair", "time")})
                        else:
                            lesson.update({f"{k}{idx}": None for k in ("subject", "teacher", "room", "extra", "raw")})
                lessons.append(lesson)
            if lessons:
                schedule[name][weekday] = {"date": date, "lessons": lessons}
                if weekday not in days_order:
                    days_order.append(weekday)

    m = re.search(r"с\s*([0-9]{2}\.[0-9]{2}\.[0-9]{4})\s*по\s*([0-9]{2}\.[0-9]{2}\.[0-9]{4})", week_text)
    return {
        "title": week_text or "Расписание очной формы",
        "week_start": m.group(1) if m else None,
        "week_end": m.group(2) if m else None,
        "days_order": days_order,
        "groups": schedule,
    }


def lesson_text(l):
    if l.get("raw"):
        return l["raw"]
    parts = [x for x in (l.get("raw1"), l.get("raw2")) if x]
    return " | ".join(parts) if parts else None


def diff_schedules(old, new):
    """Список изменений: (group или None для всех, человекочитаемый текст)."""
    changes = []
    if old is None:
        return changes
    if (old.get("week_start"), old.get("week_end")) != (new.get("week_start"), new.get("week_end")):
        changes.append((None, f"Опубликовано расписание на новую неделю: с {new.get('week_start')} по {new.get('week_end')} (прошлая была: {old.get('week_start')} — {old.get('week_end')})"))
    for g, days_new in new["groups"].items():
        days_old = old["groups"].get(g, {})
        for wd, data_new in days_new.items():
            data_old = days_old.get(wd)
            if data_old is None:
                changes.append((g, f"{wd} ({data_new.get('date', '')}): день добавлен"))
                continue
            old_by_pair = {l["pair"]: l for l in data_old["lessons"]}
            for l_new in data_new["lessons"]:
                l_old = old_by_pair.get(l_new["pair"])
                if l_old is None:
                    changes.append((g, f"{wd}, {l_new['pair']} пара ({l_new['time']}): пара добавлена — {lesson_text(l_new)}"))
                    continue
                keys = ("raw", "raw1", "raw2")
                if [l_old.get(k) for k in keys] != [l_new.get(k) for k in keys]:
                    changes.append((g, f"{wd}, {l_new['pair']} пара ({l_new['time']}):\n  было: {lesson_text(l_old) or '—'}\n  стало: {lesson_text(l_new) or '—'}"))
            for pair_no, l_old in old_by_pair.items():
                if pair_no not in {l["pair"] for l in data_new["lessons"]}:
                    changes.append((g, f"{wd}, {pair_no} пара: пара убрана ({lesson_text(l_old) or '—'})"))
    return changes


def build_json(raw_xlsx, file_id, note):
    data = parse_xlsx(raw_xlsx)
    data["file_id"] = file_id
    data["changes_note"] = note
    data["parsed_at"] = datetime.now(KAMCHATKA).isoformat(timespec="seconds")
    return data


def refresh(data_dir="data"):
    """Цикл: скачать, распарсить, сравнить с сохранённым. Возвращает (json, changes)."""
    os.makedirs(data_dir, exist_ok=True)
    prev_path = os.path.join(data_dir, "schedule.json")
    prev = None
    if os.path.exists(prev_path):
        with open(prev_path, encoding="utf-8") as f:
            prev = json.load(f)
    raw, file_id, week_label, note = download_schedule_xlsx()
    checksum = hashlib.md5(raw).hexdigest()
    if prev and prev.get("checksum") == checksum:
        return prev, []
    parsed = build_json(raw, file_id, note)
    parsed["checksum"] = checksum
    parsed["site_week_label"] = week_label
    changes = diff_schedules(prev, parsed)
    with open(prev_path, "w", encoding="utf-8") as f:
        json.dump(parsed, f, ensure_ascii=False, indent=1)
    return parsed, changes


if __name__ == "__main__":
    data, changes = refresh("data")
    print("Неделя:", data.get("week_start"), "-", data.get("week_end"))
    print("Группы:", len(data["groups"]))
    print("Пометка:", data.get("changes_note"))
    print("Изменений:", len(changes))
    for ch in changes[:10]:
        print(" -", ch)
