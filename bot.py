#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fal-e Hafez Telegram bot — stdlib only, long polling.

Modes:
  - private chat: any message -> random fal
  - group (bot member): @mention or /hafez -> reply with fal
  - guest mode (bot NOT a member): mention @bot in any chat -> answerGuestQuery
  - inline mode: @bot ... -> article with random fal

Corpus: 495 ghazals of Hafez fetched from Ganjoor API (corpus.json).
"""

import datetime
import json
import logging
import logging.handlers
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
CORPUS_PATH = os.path.join(BASE, "corpus.json")
MOLANA_CORPUS_PATH = os.environ.get("HAFEZ_MOLANA_CORPUS", os.path.join(BASE, "corpus_molana.json"))
TOKEN_FILE = os.path.join(BASE, ".token")
LOG_FILE = os.path.join(BASE, "bot.log")
STATE_FILE = os.environ.get("HAFEZ_STATE_FILE", os.path.join(BASE, "state.json"))
# groups the bot was already in before stats tracking existed (seeded on startup)
SEED_CHATS = [-1002260763884, -1001849136015, -1003008348387, -1004340400564]

API = "https://api.telegram.org/bot{token}/{method}"
MAX_MSG = 4000  # Telegram limit 4096, keep margin
DEFAULT_REACTIONS = ["👍", "🔥", "❤️", "⚡️", "🙏", "🐳", "👌", "🫡"]
OWNER_IDS = {5669842121, 6733701110}
OWNER_IDS.update(int(x) for x in os.environ.get("HAFEZ_OWNER_IDS", "").split(",") if x.strip())

log = logging.getLogger("hafez")


def setup_logging():
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    log.setLevel(logging.INFO)
    log.addHandler(fh)
    log.addHandler(sh)


# ---------------------------------------------------------------- corpus

class Corpus:
    def __init__(self, path):
        with open(path, encoding="utf-8") as f:
            self.poems = json.load(f)
        if not self.poems:
            raise RuntimeError("empty corpus")
        self.by_id = {p["id"]: p for p in self.poems}

    def pick(self, avoid=None):
        if avoid and len(self.poems) > 1:
            choices = [p for p in self.poems if p["id"] != avoid]
            return random.choice(choices)
        return random.choice(self.poems)


# ---------------------------------------------------------------- persian date

TEHRAN = datetime.timezone(datetime.timedelta(hours=3, minutes=30))
J_MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
            "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]
J_WEEKDAYS = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه"]
YEAR_OFFSET = 1180  # display 1405 as 2585 (always +1180, so next year rolls over too)


def g2j(gy, gm, gd):
    """Gregorian -> Jalali (arithmetic, no deps)."""
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100
            + (gy2 + 399) // 400 + gd + g_d_m[gm - 1])
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm, jd = 1 + days // 31, 1 + days % 31
    else:
        jm, jd = 7 + (days - 186) // 30, 1 + (days - 186) % 30
    return jy, jm, jd


def html_esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fa_digits(s):
    return str(s).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def jalali_now(now=None):
    """(jalali year+1180, month, day, weekday-name, YYYY-MM-DD Tehran day key)."""
    now = now or datetime.datetime.now(TEHRAN)
    jy, jm, jd = g2j(now.year, now.month, now.day)
    return (jy + YEAR_OFFSET, jm, jd, J_WEEKDAYS[now.weekday()], now.strftime("%Y-%m-%d"))


def jalali_today(now=None):
    jy, jm, jd, wd, _ = jalali_now(now)
    return f"{wd} {fa_digits(jd)} {J_MONTHS[jm - 1]} {fa_digits(jy)}"


def jalali_short(now=None):
    jy, jm, jd, _, _ = jalali_now(now)
    return f"{fa_digits(jd)} {J_MONTHS[jm - 1]} {fa_digits(jy)}"


G_MONTHS_FA = ["ژانویه", "فوریه", "مارس", "آوریل", "مه", "ژوئن",
                "ژوئیه", "اوت", "سپتامبر", "اکتبر", "نوامبر", "دسامبر"]
EN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def to_ascii_digits(x):
    return str(x).translate(EN_DIGITS)


def _norm_fa(t):
    return (str(t).replace("ي", "ی").replace("ك", "ک").replace("\u200c", "")
            .strip().lower())


_MONTH_INDEX = {_norm_fa(m): i + 1 for i, m in enumerate(J_MONTHS)}


def _month_of(word):
    return _MONTH_INDEX.get(_norm_fa(word))


def _valid_jmd(jm, jd):
    if not (1 <= jm <= 12) or jd < 1:
        return False
    if jm <= 6:
        return jd <= 31
    if jm <= 11:
        return jd <= 30
    return jd <= 30  # 30 Esfand only leap years; scan skips to next occurrence


def parse_custom_date(tokens):
    """Parse trailing Jalali month/day from tokens -> (jm, jd, consumed) or None.
    Forms: ۱۲خرداد | 12 خرداد | خرداد ۱۲ (Persian or ASCII digits)."""
    if not tokens:
        return None
    import re as _re
    last = _norm_fa(tokens[-1]).translate(EN_DIGITS)
    m = _re.fullmatch(r"(\d{1,2})[-/ ]?([^\d]+)", last)
    if m:
        jd, jm = int(m.group(1)), _month_of(m.group(2))
        if jm and _valid_jmd(jm, jd):
            return jm, jd, 1
        return None
    m = _re.fullmatch(r"([^\d]+)(\d{1,2})", last)
    if m:
        jm, jd = _month_of(m.group(1)), int(m.group(2))
        if jm and _valid_jmd(jm, jd):
            return jm, jd, 1
        return None
    if len(tokens) >= 2:
        a = _norm_fa(tokens[-2]).translate(EN_DIGITS)
        b = last
        if _re.fullmatch(r"\d{1,2}", a) and _month_of(b):
            jm, jd = _month_of(b), int(a)
            if _valid_jmd(jm, jd):
                return jm, jd, 2
        if _month_of(a) and _re.fullmatch(r"\d{1,2}", b):
            jm, jd = _month_of(a), int(b)
            if _valid_jmd(jm, jd):
                return jm, jd, 2
    return None


COUNTDOWN_EVENTS = [
    ("شب یلدا", "🍉", 9, 30),
    ("عید نوروز", "🌸", 1, 1),
    ("۹ اسفند", "💌", 12, 9),
]
# tentative: official dates not announced yet (update month/day here when announced)
TENTATIVE_EVENTS = [
    ("امتحانات نهایی خرداد ۲۵۸۶", "📝", 3, 3, "تاریخ تقریبی — برنامهٔ رسمی هنوز اعلام نشده"),
    ("کنکور سراسری ۲۵۸۶", "📚", 4, 10, "تاریخ تقریبی — سنجش هنوز تاریخ رسمی را اعلام نکرده"),
]


def jalali_to_gregorian_scan(jm, jd, start_date=None):
    """First occurrence (>= today Tehran) of Jalali month/day; scan avoids leap-year math."""
    base = start_date or datetime.datetime.now(TEHRAN).date()
    for d in range(0, 1500):
        dt = base + datetime.timedelta(days=d)
        jy, m, dd = g2j(dt.year, dt.month, dt.day)
        if m == jm and dd == jd:
            return d, dt, (jy, m, dd)
    return None


def countdown_html(now=None, extras=None):
    now = now or datetime.datetime.now(TEHRAN)
    today = now.date()
    rows = []
    events = [(l, e, m, d, "") for l, e, m, d in COUNTDOWN_EVENTS]
    events += [(l, e, m, d, n) for l, e, m, d, n in TENTATIVE_EVENTS]
    for x in extras or []:
        try:
            events.append((str(x.get("label") or "رویداد"), x.get("emoji") or "🎂",
                           int(x.get("jm")), int(x.get("jd")), ""))
        except Exception:
            continue
    for label, emoji, jm, jd, note in events:
        hit = jalali_to_gregorian_scan(jm, jd, today)
        if not hit:
            continue
        days, gdate, (jy, m, dd) = hit
        when = "امروز! 🎉" if days == 0 else ("فردا" if days == 1 else f"{fa_digits(days)} روز مانده")
        jdate = f"{J_WEEKDAYS[gdate.weekday()]} {fa_digits(dd)} {J_MONTHS[m - 1]} {fa_digits(jy + YEAR_OFFSET)}"
        gdate_txt = f"{fa_digits(gdate.day)} {G_MONTHS_FA[gdate.month - 1]} {fa_digits(gdate.year)}"
        note_html = f"\n   📌 <i>{html_esc(note)}</i>" if note else ""
        rows.append((days, f"{emoji} <b>{html_esc(label)}</b> — {when}\n   <i>{jdate} ({gdate_txt})</i>{note_html}"))
    rows.sort(key=lambda r: r[0])
    lines = ["⏳ <b>شمارش معکوس</b>", f"🗓 امروز: {jalali_today(now)}", ""]
    lines += [r[1] for r in rows]
    body = "\n".join(lines)
    if len(body) > MAX_MSG:
        body = body[: MAX_MSG - 1] + "…"
    return body


def first_beyt(poem):
    lines = [ln.strip() for ln in poem["text"].split("\n") if ln.strip()]
    return "\n".join(lines[:2])


def summary_block(poem):
    """Summary text + AI/non-AI label; empty when Ganjoor has no summary."""
    summary = (poem.get("summary") or "").strip()
    if not summary:
        return ""
    if poem.get("summary_ai"):
        label = "🤖 <b>خلاصه (هوش مصنوعی):</b>"
    else:
        label = "📝 <b>خلاصه (غیر هوش مصنوعی):</b>"
    return f"{label}\n{html_esc(summary)}\n\n"


def summary_html(poem, source="hafez"):
    """Standalone summary for a replied-to fal message."""
    block = summary_block(poem)
    if not block:
        return ""
    if source == "molana":
        label = "🪶 <b>خلاصهٔ فال مولانا</b>"
        link_label = "دیوان شمس مولانا، گنجور"
    else:
        label = "🔮 <b>خلاصهٔ فال حافظ</b>"
        link_label = "دیوان حافظ، گنجور"
    url = poem.get("url") or "https://ganjoor.net/hafez"
    body = (f"📖 <b>همین فال</b>\n{label}\n<i>{html_esc(poem['title'])}</i>\n\n"
            f"{block}— <a href=\"{url}\">{link_label}</a>")
    if len(body) > MAX_MSG:
        body = body[: MAX_MSG - 1] + "…"
    return body


def tafsir_html(poem, source="hafez"):
    """Old Hafez tafsir for a replied-to fal (not the Ganjoor AI summary)."""
    tafsir = (poem.get("tafsir") or "").strip()
    if not tafsir:
        return ""
    if source == "molana":
        label = "🪶 <b>تفسیر فال مولانا</b>"
        link_label = "دیوان شمس مولانا، گنجور"
    else:
        label = "🔮 <b>تفسیر فال حافظ</b>"
        link_label = "دیوان حافظ، گنجور"
    url = poem.get("url") or "https://ganjoor.net/hafez"
    body = (f"📖 <b>تفسیر فال:</b>\n{label}\n<i>{html_esc(poem['title'])}</i>\n\n"
            f"{html_esc(tafsir)}\n\n— <a href=\"{url}\">{link_label}</a>")
    if len(body) > MAX_MSG:
        body = body[: MAX_MSG - 1] + "…"
    return body


def fal_html(poem, source="hafez", extra=""):
    """Formatted fal text (HTML parse mode). Long poems are truncated, date/link kept."""
    text = html_esc(poem["text"])
    url = poem.get("url") or "https://ganjoor.net/hafez"
    if source == "molana":
        header = "🪶 <b>فال مولانا (دیوان شمس)</b>\n"
        link_label = "دیوان شمس مولانا، گنجور"
    else:
        header = "🔮 <b>فال حافظ</b>\n"
        link_label = "دیوان حافظ، گنجور"
    head = header + f"<i>{html_esc(poem['title'])}</i>\n\n"
    tail = summary_block(poem)
    if extra:
        tail += extra + "\n"
    tail += f"🗓 <i>{jalali_today()}</i>\n"
    tail += f"— <a href=\"{url}\">{link_label}</a>"
    budget = MAX_MSG - len(head) - len(tail) - 4
    if len(text) > budget:
        cut = text[: max(0, budget - 1)]
        if cut.rfind("&") > cut.rfind(";"):
            cut = cut[: cut.rfind("&")]
        text = cut.rstrip() + "…"
    body = head + text + "\n\n" + tail
    if len(body) > MAX_MSG:
        body = body[: MAX_MSG - 1] + "…"
    return body


def article_result(poem, result_id, source="hafez", extra=""):
    label = "فال مولانا" if source == "molana" else "فال حافظ"
    return {
        "type": "article",
        "id": str(result_id),
        "title": f"{label} — {poem['title']}",
        "description": first_beyt(poem)[:180],
        "input_message_content": {
            "message_text": fal_html(poem, source, extra),
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        },
    }


# ---------------------------------------------------------------- API

class Telegram:
    def __init__(self, token):
        self.token = token
        self.me = None

    def call(self, method, http_timeout=90, **params):
        url = API.format(token=self.token, method=method)
        data = json.dumps(params, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}
        )
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as r:
                payload = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode("utf-8"))
            except Exception:
                raise
        if not payload.get("ok"):
            raise TelegramError(method, payload.get("error_code"), payload.get("description", ""), params)
        return payload.get("result")

    def get_me(self):
        self.me = self.call("getMe")
        return self.me

    def get_updates(self, offset):
        # long poll: server-side timeout 50s, socket timeout 90s
        return self.call(
            "getUpdates", timeout=50, offset=offset, limit=50,
            allowed_updates=["message", "callback_query", "inline_query", "guest_message", "my_chat_member"],
        )


class TelegramError(Exception):
    def __init__(self, method, code, desc, params=None):
        super().__init__(f"{method}: {code} {desc}")
        self.method = method
        self.code = code
        self.desc = desc
        self.params = params or {}



# ---------------------------------------------------------------- stats

class Stats:
    """Persistent usage/presence stats in state.json (atomic writes)."""

    def __init__(self, path=STATE_FILE):
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except Exception:
            self.data = {}
        d = self.data
        d.setdefault("users", {})
        d.setdefault("chats", {})
        d.setdefault("daily", {})
        d.setdefault("blocked", {})
        t = d.setdefault("totals", {})
        for k in ("fal", "private", "group", "inline", "guest"):
            t.setdefault(k, 0)

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def touch_user(self, user, now=None):
        if not user or not user.get("id"):
            return None
        now = now or time.time()
        u = self.data["users"].setdefault(str(user["id"]), {"first": now, "fales": 0})
        u["name"] = ((user.get("first_name") or "") + " " + (user.get("last_name") or "")).strip()
        if user.get("username"):
            u["username"] = user["username"]
        else:
            u.pop("username", None)
        u.setdefault("last", now)
        return u

    def touch_chat(self, chat, now=None, members=None):
        now = now or time.time()
        cid = str(chat["id"])
        c = self.data["chats"].setdefault(cid, {"first": now, "last": now, "fales": 0, "left": False})
        if chat.get("type"):
            c["type"] = chat["type"]
        title = chat.get("title") or chat.get("username")
        if title:
            c["title"] = title
        if chat.get("username"):
            c["username"] = chat["username"]
        if members is not None:
            c["members"] = members
        return c

    def update_streak(self, user, now=None):
        """Idempotent per Tehran day. Returns (streak, best, new_record) or None."""
        if not user or not user.get("id"):
            return None
        now = now or time.time()
        dt = datetime.datetime.fromtimestamp(now, TEHRAN)
        day = dt.strftime("%Y-%m-%d")
        yday = (dt.date() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        u = self.touch_user(user, now)
        prev = u.get("streak_last")
        new_record = False
        if prev != day:
            if prev == yday:
                u["streak"] = int(u.get("streak") or 0) + 1
            else:
                u["streak"] = 1
            u["streak_last"] = day
            if int(u["streak"]) > int(u.get("best") or 0):
                u["best"] = u["streak"]
                new_record = True
            self.save()
        return int(u.get("streak") or 1), int(u.get("best") or 1), new_record

    def streak_of(self, user, now=None):
        """Returns (current_streak, best, total_fales, streak_last). Live current = 0 if day(s) missed."""
        if not user or not user.get("id"):
            return None
        u = self.data["users"].get(str(user["id"])) or {}
        now = now or time.time()
        dt = datetime.datetime.fromtimestamp(now, TEHRAN)
        day = dt.strftime("%Y-%m-%d")
        yday = (dt.date() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        last = u.get("streak_last")
        cur = int(u.get("streak") or 0) if last in (day, yday) else 0
        return cur, int(u.get("best") or 0), int(u.get("fales") or 0), last

    def countdowns_of(self, chat_id, create=False):
        d = self.data.setdefault("countdowns", {}) if create else self.data.get("countdowns") or {}
        key = str(chat_id)
        if create:
            return d.setdefault(key, [])
        return list(d.get(key) or [])

    def add_countdown(self, chat_id, label, emoji, jm, jd, by=None):
        items = self.countdowns_of(chat_id, create=True)
        items.append({"label": label, "emoji": emoji, "jm": int(jm), "jd": int(jd),
                      "by": by, "t": int(time.time())})
        self.save()
        return items[-1]

    def remove_countdown(self, chat_id, idx):
        d = self.data.get("countdowns") or {}
        items = d.get(str(chat_id)) or []
        if not (0 <= idx < len(items)):
            return None
        item = items.pop(idx)
        if not items:
            d.pop(str(chat_id), None)
        self.save()
        return item

    def clear_countdowns(self, chat_id):
        d = self.data.get("countdowns") or {}
        items = d.pop(str(chat_id), None) or []
        self.save()
        return len(items)

    def record_fal(self, kind="private", user=None, chat=None, now=None):
        now = now or time.time()
        t = self.data["totals"]
        t["fal"] = t.get("fal", 0) + 1
        t[kind] = t.get(kind, 0) + 1
        day = datetime.datetime.fromtimestamp(now, TEHRAN).strftime("%Y-%m-%d")
        daily = self.data["daily"]
        daily[day] = daily.get(day, 0) + 1
        if len(daily) > 180:
            for k in sorted(daily)[:-180]:
                daily.pop(k, None)
        u = self.touch_user(user, now)
        if u is not None:
            u["fales"] = u.get("fales", 0) + 1
            u["last"] = now
            if not u.get("first"):
                u["first"] = now
        if chat and chat.get("type") != "private":
            c = self.touch_chat(chat, now)
            c["fales"] = c.get("fales", 0) + 1
            c["last"] = now
            c["left"] = False
            if not c.get("first"):
                c["first"] = now
        self.save()

    def remember_fal_msg(self, chat_id, msg_id, poem_id, source):
        """Map a sent fal message to its poem so replies can fetch the same summary."""
        if not msg_id:
            return
        msgs = self.data.setdefault("fal_msgs", {})
        msgs[f"{chat_id}:{msg_id}"] = {"id": poem_id, "source": source, "t": int(time.time())}
        if len(msgs) > 5000:
            keep = sorted(msgs.items(), key=lambda kv: kv[1].get("t", 0))[-4000:]
            self.data["fal_msgs"] = dict(keep)
        self.save()

    def fal_msg_of(self, chat_id, msg_id):
        if not msg_id:
            return None
        return (self.data.get("fal_msgs") or {}).get(f"{chat_id}:{msg_id}")

    def is_blocked(self, uid):
        return bool(uid) and str(uid) in (self.data.get("blocked") or {})

    def block_user(self, uid, name="", username="", by=None):
        b = self.data.setdefault("blocked", {})
        b[str(uid)] = {"name": name or "", "username": username or "",
                       "by": by, "at": int(time.time())}
        self.save()

    def unblock_user(self, uid):
        b = self.data.get("blocked") or {}
        rec = b.pop(str(uid), None)
        if rec is not None:
            self.data["blocked"] = b
            self.save()
        return rec


# ---------------------------------------------------------------- bot

class Bot:
    def __init__(self, token, corpus, molana=None):
        self.tg = Telegram(token)
        self.corpus = corpus
        self.molana = molana
        self.username = None
        self.bot_id = None
        self.last_by_chat = {}
        self.stats = Stats()
        self.reactions = [r for r in self.stats.data.get("reactions") or [] if r] or list(DEFAULT_REACTIONS)

    # ---- helpers
    def fal_for(self, chat_key=None, source="hafez"):
        corpus = self.molana if (source == "molana" and self.molana) else self.corpus
        if chat_key is not None:
            chat_key = f"{source}:" + chat_key
        poem = corpus.pick(self.last_by_chat.get(chat_key))
        if chat_key is not None:
            self.last_by_chat[chat_key] = poem["id"]
            if len(self.last_by_chat) > 5000:
                self.last_by_chat.clear()
        return poem

    def mentioned(self, text):
        return bool(self.username) and ("@" + self.username).lower() in (text or "").lower()

    def group_should_answer(self, text):
        """Group rule. Returns fal source ("hafez"/"molana") or None.

        - bare 'فال' (optionally 'فال حافظ') or 'فال مولانا'/'فال ناب' -> answer; more words -> silent
        - @mention alone (tag) -> hafez; /hafez /start -> hafez; /molana /مولانا -> molana
        """
        text = (text or "").strip()
        if not text:
            return None
        low = text.lower()
        if low.startswith("/molana") or low.startswith("/مولانا") or low.startswith("/مولوی"):
            return "molana"
        if low.startswith("/hafez") or low.startswith("/start"):
            return "hafez"
        me = ("@" + (self.username or "")).lower()
        had_mention = False
        rest = []
        for tok in text.split():
            cleaned = tok.strip(".,!?؟،:;؛\"'()[]{}«»…-~_")
            if not cleaned:
                continue
            if cleaned.lower() == me:
                had_mention = True
                continue
            rest.append(cleaned)
        if not rest:
            return "hafez" if had_mention else None
        if len(rest) > 2:
            return None
        if any(w == "فال" for w in rest):
            if any(w in ("مولانا", "مولوی", "ناب", "شمس") for w in rest):
                return "molana"
            return "hafez"
        return None

    def streak_extra(self, user, now=None):
        """🔥 line for fal messages; bumps streak. Empty if no user."""
        if not user or not user.get("id"):
            return ""
        try:
            info = self.stats.update_streak(user, now=now)
        except Exception:
            log.exception("update_streak failed")
            return ""
        if not info:
            return ""
        st, best, new_rec = info
        line = f"🔥 استریک: {fa_digits(st)} روز — رکورد: {fa_digits(best)} روز"
        if new_rec and st > 1:
            line += " 🏆 رکورد جدید!"
        return line

    def send_streak(self, chat_id, reply_to=None, user=None, kind="private"):
        info = self.stats.streak_of(user)
        if not info or (info[0] == 0 and info[1] == 0 and info[2] == 0):
            body = ("🔥 <b>استریک فال شما</b>\n\n"
                    "هنوز استریکی نداری! یک فال بگیر تا استریک روزانه‌ات شروع شود.\n"
                    "فال: هر پیام در پیوی یا /Hafez / /molana")
        else:
            cur, best, total, last = info
            body = ("🔥 <b>استریک فال شما</b>\n\n"
                    f"🔥 استریک فعلی: <b>{fa_digits(cur)}</b> روز\n"
                    f"🏆 رکورد استریک: <b>{fa_digits(best)}</b> روز\n"
                    f"🔮 کل فال‌ها: {fa_digits(total)}")
            if last and cur == 0:
                body += f"\n\n⚠️ استریک‌ات قطع شده — دوباره شروع کن (آخرین فال: {jalali_short(datetime.datetime.fromtimestamp(self.stats.data['users'].get(str(user.get('id')), {}).get('last') or 0, TEHRAN))})"
        params = {"chat_id": chat_id, "text": body, "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        res = self.tg.call("sendMessage", **params)
        log.info("streak sent chat=%s kind=%s", chat_id, kind)
        self.react(chat_id, reply_to)
        return res

    def react(self, chat_id, reply_to):
        if not reply_to:
            return
        emoji = random.choice(self.reactions) if self.reactions else "👍"
        try:
            self.tg.call("setMessageReaction", chat_id=chat_id, message_id=reply_to,
                         reaction=[{"type": "emoji", "emoji": emoji}])
        except TelegramError as e:
            log.warning("setMessageReaction failed chat=%s msg=%s emoji=%r: %s",
                        chat_id, reply_to, emoji, e)

    def send_note(self, chat_id, reply_to, text):
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        res = self.tg.call("sendMessage", **params)
        if reply_to:
            self.react(chat_id, reply_to)
        return res

    def is_group_admin(self, chat_id, uid):
        if not uid:
            return False
        try:
            r = self.tg.call("getChatMember", chat_id=chat_id, user_id=uid)
            return isinstance(r, dict) and r.get("status") in ("creator", "administrator")
        except Exception:
            return False

    def handle_countdown_group(self, chat_id, msg, text, sender):
        """Per-group custom countdown entries: /countdown add|del|list|clear."""
        reply_to = msg.get("message_id")
        parts = (text or "").strip().split()
        cmd = parts[0].split("@")[0].lower() if parts else ""
        if not cmd.startswith("/countdown") or len(parts) < 2:
            self.send_countdown(chat_id, reply_to=reply_to, kind="group")
            return
        args = parts[1:]
        sub = _norm_fa(args[0])
        uid = sender.get("id") if sender else None
        items = self.stats.countdowns_of(chat_id)
        owner = uid in OWNER_IDS

        if sub in ("add", "اضافه", "افزودن"):
            rest = args[1:]
            parsed = parse_custom_date(rest)
            if not parsed:
                self.send_note(chat_id, reply_to,
                               "⛔️ تاریخ درست نیست. نمونه:\n<code>/countdown add تولد علی ۱۲ خرداد</code>\nماه‌ها: فروردین … اسفند؛ روز با ماه هم می‌شود: <code>۱۲خرداد</code>")
                return
            jm, jd, used = parsed
            label = " ".join(rest[:len(rest) - used]).strip()
            if not label:
                self.send_note(chat_id, reply_to,
                               "⛔️ اسم رویداد را هم بنویس؛ نمونه:\n<code>/countdown add تولد علی ۱۲ خرداد</code>")
                return
            emoji = "🎂"
            first = label[0]
            if not (first.isalnum() or first in "_\u200c"):
                emoji, label = first, label[1:].strip()
                if not label:
                    self.send_note(chat_id, reply_to, "⛔️ اسم رویداد را بعد از ایموجی بنویس.")
                    return
            norm = _norm_fa(label)
            if len(label) > 40:
                self.send_note(chat_id, reply_to, "⛔️ اسم رویداد حداکثر ۴۰ کاراکتر.")
                return
            if len(items) >= 50:
                self.send_note(chat_id, reply_to, "⛔️ سقف ۵۰ شمارش برای هر گروه پر است؛ اول یکی را حذف کن.")
                return
            if any(_norm_fa(x.get("label")) == norm for x in items):
                self.send_note(chat_id, reply_to,
                               f"⛔️ «{html_esc(label)}» از قبل هست؛ برای تغییرش اول حذفش کن: <code>/countdown del {html_esc(label)}</code>")
                return
            self.stats.add_countdown(chat_id, label, emoji, jm, jd, by=uid)
            self.send_note(chat_id, reply_to,
                           f"✅ اضافه شد: {emoji} <b>{html_esc(label)}</b> — {fa_digits(jd)} {J_MONTHS[jm - 1]}\n"
                           "برای دیدن: بنویس «شمارش معکوس» · حذف: <code>/countdown del شماره/اسم</code>")
            return

        if sub in ("del", "delete", "remove", "حذف"):
            target = " ".join(args[1:]).strip()
            if not target:
                self.send_note(chat_id, reply_to,
                               "نمونه حذف:\n<code>/countdown del ۱</code> یا <code>/countdown del تولد علی</code>\nلیست: <code>/countdown list</code>")
                return
            idx = None
            tdig = to_ascii_digits(target)
            if tdig.isdigit():
                idx = int(tdig) - 1
            else:
                tn = _norm_fa(target)
                hits = [i for i, x in enumerate(items) if _norm_fa(x.get("label")) == tn]
                if not hits:
                    hits = [i for i, x in enumerate(items) if tn in _norm_fa(x.get("label"))]
                if len(hits) == 1:
                    idx = hits[0]
            if idx is None or not (0 <= idx < len(items)):
                self.send_note(chat_id, reply_to, "⛔️ همچین رویدادی پیدا نشد. لیست: <code>/countdown list</code>")
                return
            item = items[idx]
            allowed = owner or item.get("by") == uid or self.is_group_admin(chat_id, uid)
            if not allowed:
                self.send_note(chat_id, reply_to,
                               "⛔️ حذف فقط با اضافه‌کننده، ادمین گروه یا مالک ربات است.")
                return
            self.stats.remove_countdown(chat_id, idx)
            self.send_note(chat_id, reply_to,
                           f"🗑 حذف شد: {item.get('emoji') or '🎂'} <b>{html_esc(item.get('label') or '')}</b> — "
                           f"{fa_digits(item.get('jd'))} {J_MONTHS[int(item.get('jm')) - 1]}")
            return

        if sub in ("clear", "پاک", "حذف‌همه", "حذفهمه"):
            if not (owner or self.is_group_admin(chat_id, uid)):
                self.send_note(chat_id, reply_to, "⛔️ پاک‌کردن لیست فقط با ادمین گروه یا مالک ربات است.")
                return
            n = self.stats.clear_countdowns(chat_id)
            self.send_note(chat_id, reply_to,
                           f"🗑 همهٔ شمارش‌های مخصوص این گروه پاک شد ({fa_digits(n)} مورد). شمارش‌های پیش‌فرض (یلدا، نوروز، ۹ اسفند) سر جایشان‌اند.")
            return

        if sub in ("list", "لیست", "ls"):
            if not items:
                self.send_note(chat_id, reply_to,
                               "📋 هنوز رویداد مخصوصی برای این گروه ثبت نشده.\n"
                               "اضافه کن: <code>/countdown add تولد علی ۱۲ خرداد</code>")
                return
            lines = ["📋 <b>شمارش‌های مخصوص این گروه</b>", ""]
            for i, x in enumerate(items, 1):
                lines.append(f"{fa_digits(i)}. {x.get('emoji') or '🎂'} {html_esc(x.get('label') or '')} — "
                             f"{fa_digits(x.get('jd'))} {J_MONTHS[int(x.get('jm')) - 1]}")
            lines += ["", "حذف: <code>/countdown del شماره</code> · پاک‌کردن همه: <code>/countdown clear</code>"]
            self.send_note(chat_id, reply_to, "\n".join(lines))
            return

        # unknown sub -> treat as plain show + hint
        self.send_note(chat_id, reply_to,
                       "دستورهای شمارش معکوس:\n"
                       "<code>/countdown add تولد علی ۱۲ خرداد</code>\n"
                       "<code>/countdown list</code> · <code>/countdown del ۱</code> · <code>/countdown clear</code>")

    def send_countdown(self, chat_id, reply_to=None, kind="private"):
        customs = self.stats.countdowns_of(chat_id) if kind == "group" else []
        text = countdown_html(extras=customs)
        params = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        res = self.tg.call("sendMessage", **params)
        msg_id = res.get("message_id") if isinstance(res, dict) else None
        log.info("countdown sent chat=%s msg=%s kind=%s", chat_id, msg_id, kind)
        self.react(chat_id, reply_to)
        return res

    def send_fal(self, chat_id, reply_to=None, chat_key=None, kind="private",
                 user=None, chat_info=None, source="hafez"):
        poem = self.fal_for(chat_key or f"chat:{chat_id}", source=source)
        extra = self.streak_extra(user)
        params = {
            "chat_id": chat_id,
            "text": fal_html(poem, source, extra),
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        res = self.tg.call("sendMessage", **params)
        msg_id = res.get("message_id") if isinstance(res, dict) else None
        if msg_id:
            self.stats.remember_fal_msg(chat_id, msg_id, poem["id"], source)
        log.info("fal sent chat=%s msg=%s kind=%s source=%s", chat_id, msg_id, kind, source)
        self.react(chat_id, reply_to)
        try:
            sent_at = res.get("date") if isinstance(res, dict) and res.get("date") else None
            self.stats.record_fal(kind, user=user, chat=chat_info, now=sent_at)
        except Exception:
            log.exception("stats.record_fal failed")
        return res

    def bot_authored(self, m):
        if not m or not self.bot_id:
            return False
        return ((m.get("from") or {}).get("id") == self.bot_id or
                (m.get("via_bot") or {}).get("id") == self.bot_id)

    def find_poem_in_text(self, text):
        """Fallback for old/inline fal messages that predate the message-id map."""
        text = text or ""
        if not text:
            return None
        pools = [("hafez", self.corpus)]
        if self.molana:
            pools.append(("molana", self.molana))
        for source, corpus in pools:
            for poem in corpus.poems:
                title = poem.get("title") or ""
                first = (poem.get("text") or "").split("\n", 1)[0].strip()
                if title and title in text and first and first in text:
                    return poem, source
        return None

    def reply_fal_summary(self, chat_id, msg, kind="private"):
        """If msg replies to a bot fal, send its tafsir (keywords) or summary."""
        reply = msg.get("reply_to_message") or {}
        if not reply:
            return False
        found = None
        rec = self.stats.fal_msg_of(chat_id, reply.get("message_id"))
        if rec:
            corpus = self.molana if (rec.get("source") == "molana" and self.molana) else self.corpus
            poem = corpus.by_id.get(rec.get("id"))
            if poem:
                found = (poem, rec.get("source") or "hafez")
        if not found and self.bot_authored(reply):
            found = self.find_poem_in_text(reply.get("text") or reply.get("caption") or "")
        if not found:
            return False
        poem, source = found
        text = msg.get("text") or msg.get("caption") or ""
        wants_tafsir = any(k in text for k in ("تفسیر", "تعبیر", "تفسير", "تعبير"))
        if wants_tafsir:
            body = tafsir_html(poem, source)
            if not body:
                body = ("📖 <b>تفسیر فال</b>\n"
                        "برای این فال تفسیری ثبت نشده است.")
            label = "tafsir"
        else:
            body = summary_html(poem, source)
            if not body:
                body = ("📖 <b>همین فال</b>\n"
                        "برای این فال خلاصه‌ای در گنجور ثبت نشده است.")
            label = "summary"
        self.send_note(chat_id, msg.get("message_id"), body)
        log.info("%s sent chat=%s reply_to=%s poem=%s source=%s kind=%s",
                 label, chat_id, reply.get("message_id"), poem.get("id"), source, kind)
        return True

    # ---- startup
    def setup(self):
        me = self.tg.get_me()
        self.bot_id = me.get("id")
        self.username = me.get("username")
        log.info("bot @%s id=%s guest=%s inline=%s", self.username, me.get("id"),
                 me.get("supports_guest_queries"), me.get("supports_inline_queries"))
        # best effort: turn on inline + guest mode via API (Bot API 10.5+)
        # enable separately: guest needs a Fragment collectible username, inline doesn't
        for name, param in (("inline", "supports_inline_queries"), ("guest", "supports_guest_queries"),
                            ("group_all_messages", "can_read_all_group_messages")):
            try:
                self.tg.call("setMySettings", **{param: True})
                log.info("setMySettings: %s enabled", name)
            except TelegramError as e:
                if name == "guest" and "FRAGMENT_USERNAME" in (e.desc or ""):
                    log.warning("guest mode needs a Fragment collectible username (paid) — "
                                "inline/group/DM modes work; guest disabled")
                else:
                    log.warning("setMySettings %s failed: %s", name, e)
        try:
            self.tg.call("setMyCommands", commands=[
                {"command": "hafez", "description": "فال حافظ"},
                {"command": "molana", "description": "فال مولانا (دیوان شمس)"},
                {"command": "countdown", "description": "شمارش معکوس + لیست مخصوص گروه"},
                {"command": "streak", "description": "🔥 استریک و رکورد فال"},
                {"command": "help", "description": "راهنما"},
            ])
        except TelegramError as e:
            log.warning("setMyCommands failed: %s", e)
        # seed groups that already exist (Bot API cannot list a bot's chats)
        for cid in SEED_CHATS:
            if str(cid) not in self.stats.data["chats"]:
                self.sync_chat_info(cid)

    def sync_chat_info(self, chat_id):
        """Ask Telegram about a chat (title/members). Marks it left if bot is out."""
        key = str(chat_id)
        try:
            info = self.tg.call("getChat", chat_id=chat_id)
        except TelegramError as e:
            c = self.stats.data["chats"].get(key)
            if c and not c.get("left"):
                c["left"] = True
                c["left_at"] = time.time()
                self.stats.save()
            log.info("getChat %s failed (%s)", chat_id, e)
            return None
        c = self.stats.data["chats"].get(key)
        if c is None:
            c = {"first": time.time(), "last": 0, "fales": 0}
            self.stats.data["chats"][key] = c
        if info.get("type"):
            c["type"] = info["type"]
        c["title"] = info.get("title") or info.get("username") or key
        if info.get("username"):
            c["username"] = info["username"]
        if info.get("member_count"):
            c["members"] = info["member_count"]
        elif info.get("type") in ("group", "supergroup", "channel"):
            try:
                c["members"] = self.tg.call("getChatMemberCount", chat_id=chat_id)
            except TelegramError:
                pass
        c["left"] = False
        self.stats.save()
        log.info("chat info: %s %r members=%s", key, c.get("title"), c.get("members"))
        return c

    def on_my_chat_member(self, u):
        chat = u.get("chat") or {}
        cid = chat.get("id")
        status = ((u.get("new_chat_member") or {}).get("status") or "").lower()
        log.info("my_chat_member chat=%s type=%s status=%s", cid, chat.get("type"), status)
        if cid is None:
            return
        if status in ("member", "administrator", "creator"):
            now = time.time()
            c = self.stats.touch_chat(chat, now=now)
            c["left"] = False
            c["added"] = now
            c["last"] = now
            self.stats.save()
            self.sync_chat_info(cid)
        elif status in ("left", "kicked"):
            c = self.stats.data["chats"].get(str(cid))
            if c:
                c["left"] = True
                c["left_at"] = time.time()
                self.stats.save()

    # ---- update handlers
    def handle(self, upd):
        if "message" in upd:
            self.on_message(upd["message"])
        elif "callback_query" in upd:
            self.on_callback(upd["callback_query"])
        elif "guest_message" in upd:
            self.on_guest(upd["guest_message"])
        elif "inline_query" in upd:
            self.on_inline(upd["inline_query"])
        elif "my_chat_member" in upd:
            self.on_my_chat_member(upd["my_chat_member"])

    def on_message(self, msg):
        text = msg.get("text") or msg.get("caption") or ""
        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        chat_type = chat.get("type")
        log.info("msg chat=%s type=%s from=%s text=%r", chat_id, chat_type,
                 (msg.get("from") or {}).get("id"), (text or "")[:80])
        sender = msg.get("from") or {}
        if self.user_blocked(sender):
            log.info("blocked user ignored chat=%s uid=%s", chat_id, sender.get("id"))
            return
        if chat_type == "private":
            cmd = ((text or "").strip().split() or [""])[0].split("@")[0].lower()
            if cmd == "/reactions" or cmd == "/reaction" or cmd == "/ری‌اکشن":
                if sender.get("id") in OWNER_IDS:
                    self.handle_reactions(chat_id, text, sender)
                else:
                    self.tg.call("sendMessage", chat_id=chat_id,
                                 text="این دستور فقط برای مالک ربات است.")
                return
            if cmd == "/stats" or (text or "").strip() == "/آمار":
                if sender.get("id") in OWNER_IDS:
                    self.send_stats(chat_id, reply_to=msg.get("message_id"))
                else:
                    self.tg.call("sendMessage", chat_id=chat_id,
                                 text="این دستور فقط برای مالک ربات است.")
                return
            if (cmd in ("/admin", "/panel", "/پنل", "/مدیریت", "/پنل_مدیریت",
                        "/ban", "/unban", "/blocked", "/بلاک", "/مسدود",
                        "/آنبلاک", "/رفع_مسدودی", "/آزاد", "/مسدودها")
                    or "پنل مدیریت" in (text or "")):
                self.handle_admin_command(chat_id, text, sender, msg)
                return
            if text.startswith("/help"):
                hint = "\n/stats — آمار استفاده و حضور\n/admin — پنل مدیریت و مسدود کردن کاربر\n/reactions — لیست ری‌اکشن‌ها (فقط مالک)" if sender.get("id") in OWNER_IDS else ""
                self.tg.call("sendMessage", chat_id=chat_id,
                             text="برای گرفتن فال، هر پیامی بفرست یا /Hafez را بزن.\n"
                                  "ریپلای روی پیام فال با «تفسیر/تعبیر» = تفسیر همان فال؛ ریپلای دیگر = خلاصهٔ همان فال\n"
                                  "/molana — فال مولانا (دیوان شمس)\n"
                                  "بنویس «شمارش معکوس» — تا یلدا، نوروز و ۹ اسفند؛ در گروه لیست مخصوص هم دارد:\n"
                                  "  /countdown add تولد علی ۱۲ خرداد · /countdown list · /countdown del ۱ · /countdown clear\n"
                                  "بنویس «استریک» — 🔥 استریک و رکوردت\n"
                                  "در گروه‌ها: فقط بنویس «فال» یا «فال حافظ» یا /Hafez؛ برای مولانا: «فال مولانا» یا /molana (نیازی به ری‌پلای نیست).\n"
                                  "در هر چتی که عضو نیستم: منشن کن تا «حالت مهمان» جواب بدهد." + hint)
                return
            if "استریک" in (text or "") or cmd in ("/streak", "/استریک"):
                self.send_streak(chat_id, reply_to=msg.get("message_id"), user=sender, kind="private")
                return
            if "شمارش معکوس" in (text or "") or cmd in ("/countdown", "/شمارش_معکوس"):
                if cmd.startswith("/countdown") and len((text or "").split()) > 1:
                    self.send_note(chat_id, msg.get("message_id"),
                                   "➕ لیست مخصوص هر گروه داخل خود گروه تنظیم می‌شود؛ آنجا بنویس:\n"
                                   "<code>/countdown add تولد علی ۱۲ خرداد</code>")
                    return
                self.send_countdown(chat_id, reply_to=msg.get("message_id"), kind="private")
                return
            if self.reply_fal_summary(chat_id, msg, kind="private"):
                return
            src = "molana" if (cmd in ("/molana", "/مولانا", "/مولوی")
                               or any(k in (text or "") for k in ("مولانا", "مولوی", "فال ناب"))) else "hafez"
            self.send_fal(chat_id, reply_to=msg.get("message_id"), user=sender, source=src)
            return
        # remember presence/activity of the group (throttled: once per hour)
        key = str(chat_id)
        c = self.stats.data["chats"].get(key)
        if c is None or (time.time() - c.get("last", 0) > 3600 and c.get("fales", 0) == 0):
            self.stats.touch_chat(chat)
            c = self.stats.data["chats"][key]
            c["last"] = time.time()
            c["left"] = False
            if "first" not in c or not c.get("first"):
                c["first"] = time.time()
            self.stats.save()
        # owner can make the bot leave a group: /leave (works without admin rights)
        if text.strip().lower().startswith("/leave"):
            if (msg.get("from") or {}).get("id") in OWNER_IDS:
                self.tg.call("leaveChat", chat_id=chat_id)
                log.info("left chat %s by owner request", chat_id)
            else:
                log.info("ignored /leave from non-owner %s in %s",
                         (msg.get("from") or {}).get("id"), chat_id)
            return
        if "استریک" in text or text.strip().lower().startswith("/streak"):
            self.send_streak(chat_id, reply_to=msg.get("message_id"), user=sender, kind="group")
            return
        if "شمارش معکوس" in text or text.strip().lower().startswith("/countdown"):
            self.handle_countdown_group(chat_id, msg, text, sender)
            return
        if self.reply_fal_summary(chat_id, msg, kind="group"):
            return
        # groups / channels: fal keyword rule (see group_should_answer)
        src = self.group_should_answer(text)
        if src:
            self.send_fal(chat_id, reply_to=msg.get("message_id"), chat_key=f"chat:{chat_id}",
                          kind="group", user=sender, source=src,
                          chat_info={"id": chat_id, "type": chat_type,
                                     "title": chat.get("title"), "username": chat.get("username")})

    def on_guest(self, msg):
        qid = msg.get("guest_query_id")
        if not qid:
            log.warning("guest_message without guest_query_id: %s", json.dumps(msg, ensure_ascii=False)[:500])
            return
        if self.user_blocked(msg.get("from")):
            log.info("blocked guest ignored uid=%s", (msg.get("from") or {}).get("id"))
            return
        chat = msg.get("chat") or {}
        gtext = msg.get("query") or msg.get("text") or ""
        if "شمارش معکوس" in gtext:
            result = {
                "type": "article",
                "id": f"countdown-{int(time.time()*1000) % 10**9}",
                "title": "⏳ شمارش معکوس — یلدا، نوروز، ۹ اسفند، نهایی و کنکور",
                "description": "شب یلدا، عید نوروز، ۹ اسفند و امتحانات/کنکور — چند روز مانده؟",
                "input_message_content": {
                    "message_text": countdown_html(),
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                },
            }
        else:
            src = "molana" if any(k in gtext for k in ("مولانا", "مولوی", "ناب", "شمس")) else "hafez"
            poem = self.fal_for(f"chat:{chat.get('id')}", source=src)
            extra = self.streak_extra(msg.get("from"))
            result = article_result(poem, f"{poem['id']}-{int(time.time()*1000) % 10**9}", src, extra)
        try:
            self.tg.call("answerGuestQuery", guest_query_id=qid, result=result)
        except TelegramError as e:
            if "result" in (e.desc or "").lower():
                self.tg.call("answerGuestQuery", guest_query_id=qid, result=json.dumps(result, ensure_ascii=False))
            else:
                raise
        log.info("guest answer -> %s (%s)", chat.get("title") or chat.get("id"), poem["title"])
        try:
            self.stats.record_fal("guest", user=msg.get("from"))
        except Exception:
            log.exception("stats guest failed")

    def on_inline(self, q):
        if self.user_blocked(q.get("from")):
            try:
                self.tg.call("answerInlineQuery", inline_query_id=q["id"], results=[],
                             cache_time=0, is_personal=True)
            except TelegramError as e:
                log.warning("blocked inline answer failed: %s", e)
            log.info("blocked inline ignored uid=%s", (q.get("from") or {}).get("id"))
            return
        qtext = q.get("query") or ""
        if "شمارش معکوس" in qtext:
            result = {
                "type": "article",
                "id": f"countdown-{int(time.time()*1000) % 10**9}",
                "title": "⏳ شمارش معکوس — یلدا، نوروز، ۹ اسفند، نهایی و کنکور",
                "description": "شب یلدا، عید نوروز، ۹ اسفند و امتحانات/کنکور — چند روز مانده؟",
                "input_message_content": {
                    "message_text": countdown_html(),
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                },
            }
            self.tg.call("answerInlineQuery", inline_query_id=q["id"], results=[result],
                         cache_time=0, is_personal=True)
            return
        src = "molana" if any(k in qtext for k in ("مولانا", "مولوی", "ناب", "شمس")) else "hafez"
        poem = self.fal_for(f"user:{q['from'].get('id')}", source=src)
        extra = self.streak_extra(q.get("from"))
        result = article_result(poem, f"{poem['id']}-{int(time.time()*1000) % 10**9}", src, extra)
        self.tg.call("answerInlineQuery", inline_query_id=q["id"], results=[result],
                     cache_time=0, is_personal=True)
        try:
            self.stats.record_fal("inline", user=q.get("from"))
        except Exception:
            log.exception("stats inline failed")

    def save_reactions(self):
        self.stats.data["reactions"] = list(self.reactions)
        self.stats.save()

    def handle_reactions(self, chat_id, text, sender):
        def reply(t):
            self.tg.call("sendMessage", chat_id=chat_id, text=t,
                         link_preview_options={"is_disabled": True})
        parts = (text or "").strip().split()
        sub = parts[1].lower() if len(parts) > 1 else ""
        vals = parts[2:] if len(parts) > 2 else []
        if sub in ("set", "add", "del", "reset"):
            if sub == "reset":
                self.reactions = list(DEFAULT_REACTIONS)
            elif sub == "set":
                if not vals:
                    reply("استفاده: /reactions set 👍 🔥 ❤️")
                    return
                vals = [v for v in vals if v][:20]
                # drop duplicates, keep order
                self.reactions = list(dict.fromkeys(vals))
            elif sub == "add":
                if not vals:
                    reply("استفاده: /reactions add 🔥")
                    return
                for v in vals:
                    if v not in self.reactions and len(self.reactions) < 20:
                        self.reactions.append(v)
            elif sub == "del":
                if not vals:
                    reply("استفاده: /reactions del 🐳")
                    return
                self.reactions = [r for r in self.reactions if r not in vals]
                if not self.reactions:
                    self.reactions = list(DEFAULT_REACTIONS)
            self.save_reactions()
            log.info("reactions updated by %s: %s", sender.get("id"), self.reactions)
            reply("✅ لیست ری‌اکشن‌ها: " + " ".join(self.reactions))
            return
        reply("ری‌اکشن‌های فعلی (" + str(len(self.reactions)) + "): " + " ".join(self.reactions) +
              "\n\nدستورها:\n/reactions set 👍 🔥 ❤️\n/reactions add ⚡️\n/reactions del 🐳\n/reactions reset")
        return

    def send_stats(self, chat_id, reply_to=None):
        now = time.time()
        # refresh membership/member_count for known chats (best effort)
        for key, c in list(self.stats.data["chats"].items()):
            if not c.get("left"):
                self.sync_chat_info(int(key))
        d = self.stats.data
        t = d["totals"]
        users = d["users"]
        chats = d["chats"]
        live = [c for c in chats.values() if not c.get("left")]
        left = len(chats) - len(live)
        act24 = sum(1 for u in users.values() if u.get("last", 0) >= now - 86400)
        act7 = sum(1 for u in users.values() if u.get("last", 0) >= now - 7 * 86400)
        week_key = datetime.datetime.fromtimestamp(now - 7 * 86400, TEHRAN).strftime("%Y-%m-%d")
        week_fal = sum(n for k, n in d["daily"].items() if k >= week_key)
        members_sum = sum(c.get("members") or 0 for c in live)
        lines = [
            "📊 <b>آمار ربات فال حافظ</b>",
            f"🗓 {jalali_today()}",
            "",
            "<b>استفاده</b>",
            f"• کل فال‌ها: <b>{t['fal']}</b> (۷ روز اخیر: {week_fal})",
            f"• خصوصی: {t['private']} | گروه: {t['group']} | اینلاین: {t['inline']} | مهمان: {t['guest']}",
            f"• کاربران یکتا: <b>{len(users)}</b> — فعال ۲۴س: {act24}، ۷روز: {act7}",
            "",
            "<b>حضور</b>",
            f"• گروه/کانال دارای ربات: <b>{len(live)}</b> فعال"
            + (f" ({left} لفت‌داده)" if left else ""),
            f"• مجموع اعضای گروه‌های فعال: {members_sum}",
        ]
        active_groups = sorted(live, key=lambda c: c.get("last", 0), reverse=True)[:15]
        if active_groups:
            lines += ["", "<b>گروه‌ها</b>"]
        for c in active_groups:
            ttl = c.get("title") or "?"
            if c.get("username"):
                ttl += f" (@{c['username']})"
            mem = f"{c['members']} عضو" if c.get("members") else "اعضا؟"
            last_txt = jalali_short(datetime.datetime.fromtimestamp(c.get("last") or 0, TEHRAN))                 if c.get("last") else "—"
            lines.append(f"• {html_esc(ttl)} — {mem}، {c.get('fales', 0)} فال، آخرین: {last_txt}")
        top = sorted(users.values(), key=lambda u: u.get("fales", 0), reverse=True)[:5]
        if top:
            lines += ["", "<b>پرمصرف‌ترین کاربران</b>"]
            for u in top:
                nm = (u.get("name") or "?") + (f" (@{u['username']})" if u.get("username") else "")
                lines.append(f"• {html_esc(nm)} — {u.get('fales', 0)} فال")
        body = "\n".join(lines)
        if len(body) > MAX_MSG:
            body = body[: MAX_MSG - 1] + "…"
        params = {"chat_id": chat_id, "text": body, "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        self.tg.call("sendMessage", **params)

    # ---- admin panel / blocking
    def user_blocked(self, user):
        uid = (user or {}).get("id")
        return bool(uid) and uid not in OWNER_IDS and self.stats.is_blocked(uid)

    def admin_rows(self):
        users = self.stats.data.get("users") or {}
        blocked = self.stats.data.get("blocked") or {}
        ids = set(users) | set(blocked)
        rows = []
        for uid in ids:
            u = users.get(uid) or {}
            b = blocked.get(uid) or {}
            rows.append({
                "id": uid,
                "name": b.get("name") or u.get("name") or "?",
                "username": b.get("username") or u.get("username") or "",
                "fales": int(u.get("fales") or 0),
                "last": float(u.get("last") or 0),
                "blocked": uid in blocked,
            })
        rows.sort(key=lambda r: (r["blocked"], -r["last"], -r["fales"]))
        return rows

    def admin_panel(self, page=0):
        rows = self.admin_rows()
        per_page = 8
        pages = max(1, (len(rows) + per_page - 1) // per_page)
        page = max(0, min(page, pages - 1))
        chunk = rows[page * per_page:(page + 1) * per_page]
        nblocked = sum(1 for r in rows if r["blocked"])
        text = (f"🛠 <b>پنل مدیریت</b>\n"
                f"👥 کاربران: <b>{len(rows)}</b> — 🚫 مسدود: <b>{nblocked}</b>\n"
                f"📄 صفحه {fa_digits(page + 1)} از {fa_digits(pages)}\n\n"
                "برای مسدود/آزاد کردن روی دکمهٔ کاربر بزن:")
        keyboard = []
        for r in chunk:
            nm = r["name"] or "?"
            if r["username"]:
                nm += f" (@{r['username']})"
            nm = nm[:34]
            icon = "✅" if r["blocked"] else "🚫"
            act = "unban" if r["blocked"] else "ban"
            label = f"{icon} {nm}"
            if r["fales"]:
                label += f" — {fa_digits(r['fales'])} فال"
            keyboard.append([{"text": label, "callback_data": f"adm:{act}:{r['id']}:{page}"}])
        if not chunk:
            text += "\n\nهنوز کاربری ثبت نشده است."
        nav = []
        if page > 0:
            nav.append({"text": "◀️ قبلی", "callback_data": f"adm:page:{page - 1}"})
        nav.append({"text": f"{fa_digits(page + 1)}/{fa_digits(pages)}",
                    "callback_data": f"adm:page:{page}"})
        if page < pages - 1:
            nav.append({"text": "بعدی ▶️", "callback_data": f"adm:page:{page + 1}"})
        keyboard.append(nav)
        keyboard.append([{"text": "🔄 بروزرسانی", "callback_data": f"adm:page:{page}"}])
        return text, {"inline_keyboard": keyboard}, page

    def send_admin_panel(self, chat_id, reply_to=None, page=0, edit_message_id=None):
        text, kb, page = self.admin_panel(page)
        if edit_message_id:
            try:
                self.tg.call("editMessageText", chat_id=chat_id, message_id=edit_message_id,
                             text=text, parse_mode="HTML",
                             link_preview_options={"is_disabled": True}, reply_markup=kb)
                return
            except TelegramError as e:
                if "not modified" in (e.desc or "").lower():
                    return
                log.warning("edit admin panel failed: %s", e)
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}, "reply_markup": kb}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        res = self.tg.call("sendMessage", **params)
        log.info("admin panel sent chat=%s page=%s", chat_id, page)
        return res

    def answer_callback(self, cq_id, text=""):
        try:
            self.tg.call("answerCallbackQuery", callback_query_id=cq_id, text=text)
        except TelegramError as e:
            log.warning("answerCallbackQuery failed: %s", e)

    def admin_target(self, msg, parts):
        reply = msg.get("reply_to_message") or {}
        ru = reply.get("from") or {}
        if ru.get("id") and ru.get("id") != self.bot_id:
            return ru["id"]
        for arg in parts[1:]:
            arg = (arg or "").strip()
            if arg.startswith("@"):
                uname = arg[1:].lower()
                for uid, u in (self.stats.data.get("users") or {}).items():
                    if (u.get("username") or "").lower() == uname:
                        return int(uid)
            elif arg.lstrip("-").isdigit():
                return int(arg)
        return None

    def target_meta(self, uid):
        u = (self.stats.data.get("users") or {}).get(str(uid)) or {}
        b = (self.stats.data.get("blocked") or {}).get(str(uid)) or {}
        return (b.get("name") or u.get("name") or "", b.get("username") or u.get("username") or "")

    def handle_admin_command(self, chat_id, text, sender, msg):
        parts = (text or "").strip().split()
        cmd = parts[0].split("@")[0].lower() if parts else ""
        if sender.get("id") not in OWNER_IDS:
            self.tg.call("sendMessage", chat_id=chat_id, text="این دستور فقط برای مالک ربات است.")
            return
        if cmd in ("/admin", "/panel", "/پنل", "/مدیریت", "/پنل_مدیریت") or "پنل مدیریت" in (text or ""):
            self.send_admin_panel(chat_id, reply_to=msg.get("message_id"), page=0)
            return
        if cmd in ("/ban", "/بلاک", "/مسدود"):
            uid = self.admin_target(msg, parts)
            if not uid:
                self.tg.call("sendMessage", chat_id=chat_id,
                             text="استفاده: /ban <user_id|@username> یا روی پیام کاربر ریپلای کن.")
                return
            if uid in OWNER_IDS:
                self.tg.call("sendMessage", chat_id=chat_id, text="مالک ربات را نمی‌توان مسدود کرد.")
                return
            name, username = self.target_meta(uid)
            self.stats.block_user(uid, name=name, username=username, by=sender.get("id"))
            self.tg.call("sendMessage", chat_id=chat_id,
                         text=f"🚫 کاربر <code>{uid}</code> از خدمات ربات مسدود شد.")
            return
        if cmd in ("/unban", "/آنبلاک", "/رفع_مسدودی", "/آزاد"):
            uid = self.admin_target(msg, parts)
            if not uid:
                self.tg.call("sendMessage", chat_id=chat_id,
                             text="استفاده: /unban <user_id|@username>")
                return
            rec = self.stats.unblock_user(uid)
            self.tg.call("sendMessage", chat_id=chat_id,
                         text=f"✅ مسدودی کاربر <code>{uid}</code> برداشته شد." if rec else
                              f"کاربر <code>{uid}</code> مسدود نبود.")
            return
        if cmd in ("/blocked", "/مسدودها"):
            b = self.stats.data.get("blocked") or {}
            if not b:
                body = "هیچ کاربری مسدود نیست."
            else:
                lines = ["🚫 <b>کاربران مسدود</b>", ""]
                for uid, rec in b.items():
                    nm = rec.get("name") or "?"
                    if rec.get("username"):
                        nm += f" (@{rec['username']})"
                    lines.append(f"• {html_esc(nm)} — <code>{uid}</code>")
                body = "\n".join(lines)
            self.tg.call("sendMessage", chat_id=chat_id, text=body, parse_mode="HTML",
                         link_preview_options={"is_disabled": True})
            return

    def on_callback(self, cq):
        cq_id = cq.get("id")
        if not cq_id:
            return
        data = cq.get("data") or ""
        sender = cq.get("from") or {}
        if sender.get("id") not in OWNER_IDS:
            self.answer_callback(cq_id, "فقط مالک ربات")
            return
        parts = data.split(":")
        if len(parts) < 3 or parts[0] != "adm":
            self.answer_callback(cq_id, "")
            return
        msg = cq.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        mid = msg.get("message_id")
        try:
            page = int(parts[-1])
        except (TypeError, ValueError):
            page = 0
        action = parts[1]
        if action == "page":
            self.answer_callback(cq_id, "")
            if chat_id and mid:
                self.send_admin_panel(chat_id, page=page, edit_message_id=mid)
            return
        if action in ("ban", "unban") and len(parts) >= 4:
            uid_text = parts[2]
            try:
                uid = int(uid_text)
            except ValueError:
                self.answer_callback(cq_id, "شناسه نامعتبر")
                return
            if action == "ban":
                if uid in OWNER_IDS:
                    self.answer_callback(cq_id, "مالک ربات را نمی‌توان مسدود کرد")
                    return
                name, username = self.target_meta(uid)
                self.stats.block_user(uid, name=name, username=username, by=sender.get("id"))
                self.answer_callback(cq_id, "🚫 مسدود شد")
                log.info("user %s blocked by %s", uid, sender.get("id"))
            else:
                self.stats.unblock_user(uid)
                self.answer_callback(cq_id, "✅ آزاد شد")
                log.info("user %s unblocked by %s", uid, sender.get("id"))
            if chat_id and mid:
                self.send_admin_panel(chat_id, page=page, edit_message_id=mid)
            return
        self.answer_callback(cq_id, "")

    # ---- loop
    def run(self):
        offset = None
        backoff = 1
        while True:
            try:
                updates = self.tg.get_updates(offset)
                backoff = 1
                for upd in updates:
                    offset = upd["update_id"] + 1
                    try:
                        self.handle(upd)
                    except TelegramError as e:
                        log.error("update %s failed: %s", upd.get("update_id"), e)
                    except Exception:
                        log.exception("update %s crashed", upd.get("update_id"))
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                log.warning("polling error: %s (retry in %ss)", e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
            except TelegramError as e:
                log.error("getUpdates failed: %s (retry in %ss)", e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)


def load_token():
    tok = os.environ.get("HAFEZ_BOT_TOKEN", "").strip()
    if not tok and os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, encoding="utf-8") as f:
            tok = f.read().strip()
    if not tok:
        sys.exit("no token: set HAFEZ_BOT_TOKEN or put it in " + TOKEN_FILE)
    return tok


def main():
    setup_logging()
    corpus = Corpus(CORPUS_PATH)
    log.info("corpus loaded: %d ghazals", len(corpus.poems))
    molana = Corpus(MOLANA_CORPUS_PATH) if os.path.exists(MOLANA_CORPUS_PATH) else None
    if molana:
        log.info("molana corpus loaded: %d ghazals", len(molana.poems))
    bot = Bot(load_token(), corpus, molana)
    while True:
        try:
            bot.setup()
            break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            log.warning("startup network error: %s (retry in 10s)", e)
            time.sleep(10)
        except TelegramError as e:
            if e.code in (401, 404):
                sys.exit(f"bad token: {e}")
            log.warning("startup error: %s (retry in 10s)", e)
            time.sleep(10)
    bot.run()


if __name__ == "__main__":
    main()
