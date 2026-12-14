# -*- coding: utf-8 -*-
"""
بوت لعبة الامبوستر لتلي - بدون أي مكتبات خارجية (بايثون 3.8+ فقط).

التشغيل:
    export BOT_TOKEN="التوكن من BotFather"
    python3 bot.py
"""
import html
import json
import logging
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

from words import EDITIONS

MIN_PLAYERS = 3
GUESS_SECONDS = 90
log = logging.getLogger("imposter")


# ----------------------------------------------------------------- Telegram API
class Api:
    def __init__(self, token):
        self.base = "https://api.telegram.org/bot%s/" % token

    def call(self, method, _http_timeout=40, **params):
        data = json.dumps(params).encode("utf-8")
        req = urllib.request.Request(
            self.base + method, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=_http_timeout) as r:
                return json.loads(r.read().decode("utf-8"))["result"]
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")
            raise RuntimeError("%s failed: %s" % (method, body))


# ----------------------------------------------------------------- helpers
def esc(s):
    return html.escape(s or "")


def mention(uid, name):
    return '<a href="tg://user?id=%s">%s</a>' % (uid, esc(name))


def norm(s):
    s = re.sub(r"[ً-ْـ]", "", s or "")
    s = re.sub("[إأآا]", "ا", s)
    s = s.replace("ة", "ه").replace("ى", "ي").replace("گ", "ك").replace("چ", "ج")
    return re.sub(r"\s+", " ", s).strip().lower()


class Game:
    def __init__(self, chat_id, host_id):
        self.chat_id = chat_id
        self.host = host_id
        self.players = {}  # uid -> name (ordered)
        self.edition = list(EDITIONS)[0]
        self.phase = "lobby"  # lobby / playing / voting / guess
        self.word = None
        self.imposter = None
        self.order = []
        self.votes = {}
        self.lobby_msg = None
        self.vote_msg = None
        self.guess_deadline = None


class Bot:
    def __init__(self, api):
        self.api = api
        self.games = {}  # chat_id -> Game
        self.user_game = {}  # uid -> chat_id (للّي جوّه لعبة)
        self.used = {}  # chat_id -> كلمات انلعبت (حتى ما تتكرر)
        self.custom = {}  # chat_id -> كلمات ضافها أهل الكروب
        self.username = api.call("getMe")["username"]

    # ---- sending
    def send(self, chat_id, text, kb=None):
        p = dict(chat_id=chat_id, text=text, parse_mode="HTML", disable_web_page_preview=True)
        if kb:
            p["reply_markup"] = {"inline_keyboard": kb}
        try:
            return self.api.call("sendMessage", **p)
        except Exception as e:
            log.warning("send failed: %s", e)

    def edit(self, chat_id, msg_id, text, kb=None):
        p = dict(chat_id=chat_id, message_id=msg_id, text=text, parse_mode="HTML",
                 disable_web_page_preview=True)
        p["reply_markup"] = {"inline_keyboard": kb or []}
        try:
            self.api.call("editMessageText", **p)
        except Exception as e:
            if "not modified" not in str(e):
                log.warning("edit failed: %s", e)

    def answer(self, cq_id, text="", alert=False):
        try:
            self.api.call("answerCallbackQuery", callback_query_id=cq_id, text=text, show_alert=alert)
        except Exception as e:
            log.warning("answer failed: %s", e)

    # ---- words
    MIXED = "🎲 مختلط"
    OURS = "✍️ كلماتنا"

    def edition_names(self, chat_id):
        names = list(EDITIONS) + [self.MIXED]
        if self.custom.get(chat_id):
            names.append(self.OURS)
        return names

    def pick_word(self, g):
        if g.edition == self.MIXED:
            pool = [w for ws in EDITIONS.values() for w in ws] + list(self.custom.get(g.chat_id, []))
        elif g.edition == self.OURS:
            pool = list(self.custom.get(g.chat_id, []))
        else:
            pool = list(EDITIONS[g.edition])
        used = self.used.setdefault(g.chat_id, set())
        fresh = [w for w in pool if w not in used]
        if not fresh:  # خلصت الكلمات؟ نبدأ من جديد
            used.difference_update(pool)
            fresh = pool
        w = random.choice(fresh)
        used.add(w)
        return w

    def add_words(self, chat_id, raw):
        words = [w.strip() for w in re.split(r"[,\n،]", raw) if w.strip()]
        lst = self.custom.setdefault(chat_id, [])
        added = [w for w in words if w not in lst][:50]
        lst.extend(added)
        return len(added), len(lst)

    # ---- lobby
    def lobby_text(self, g):
        lines = ["🕵️ <b>لعبة الامبوستر</b>", "",
                 "📂 الفئة: <b>%s</b>" % esc(g.edition), "",
                 "👥 اللاعبين (%d):" % len(g.players)]
        for i, (uid, name) in enumerate(g.players.items(), 1):
            lines.append("%d. %s" % (i, mention(uid, name)))
        if not g.players:
            lines.append("— ما أحد انضم للحين —")
        lines += ["", "دوس <b>انضم</b> وبعدين <b>Start</b> بالخاص حتى توصلك الكلمة.",
                  "الحد الأدنى %d لاعبين. المضيف يدوس ابدأ." % MIN_PLAYERS]
        return "\n".join(lines)

    def lobby_kb(self, g):
        c = g.chat_id
        return [
            [{"text": "🙋 انضم", "url": "https://t.me/%s?start=join_%s" % (self.username, c)}],
            [{"text": "📂 الفئة: %s 🔁" % g.edition, "callback_data": "ed:%s" % c}],
            [{"text": "▶️ ابدأ اللعبة", "callback_data": "go:%s" % c}],
        ]

    def refresh_lobby(self, g):
        if g.lobby_msg:
            self.edit(g.chat_id, g.lobby_msg, self.lobby_text(g), self.lobby_kb(g))

    def new_game(self, chat_id, user):
        old = self.games.get(chat_id)
        if old and old.phase != "lobby":
            self.send(chat_id, "فيه لعبة شغالة. المضيف يكتب /cancel إذا يريد يلغيها.")
            return
        if old:
            self.drop(old)
        g = Game(chat_id, user["id"])
        self.games[chat_id] = g
        m = self.send(chat_id, self.lobby_text(g), self.lobby_kb(g))
        g.lobby_msg = m and m["message_id"]

    def drop(self, g):
        self.games.pop(g.chat_id, None)
        for uid in list(g.players):
            if self.user_game.get(uid) == g.chat_id:
                del self.user_game[uid]

    def join(self, chat_id, user):
        g = self.games.get(chat_id)
        if not g or g.phase != "lobby":
            self.send(user["id"], "ما فيه لعبة مفتوحة للانضمام بهذاك الكروب. اطلبوا /newgame بالكروب.")
            return
        uid = user["id"]
        if self.user_game.get(uid) not in (None, chat_id):
            self.send(uid, "أنت أصلاً داخل لعبة ثانية. خلصها أول.")
            return
        g.players[uid] = user.get("first_name") or user.get("username") or str(uid)
        self.user_game[uid] = chat_id
        self.send(uid, "✅ انضممت للعبة. ارجع للكروب وانتظر المضيف يبدأ، والكلمة توصلك هنا.")
        self.refresh_lobby(g)

    # ---- start round
    def start_round(self, g):
        g.word = self.pick_word(g)
        g.imposter = random.choice(list(g.players))
        g.order = list(g.players)
        random.shuffle(g.order)
        g.votes = {}
        g.phase = "playing"
        for uid in g.players:
            if uid == g.imposter:
                txt = "🕵️ <b>أنت الامبوستر!</b>\nالفئة: %s\nما تعرف الكلمة — اسمع الباقين وتصرّف مثلهم." % esc(g.edition)
            else:
                txt = "🔤 الكلمة: <b>%s</b>\nالفئة: %s\nوصفها بدون ما تكشفها للامبوستر." % (esc(g.word), esc(g.edition))
            self.send(uid, txt)
        order = "\n".join("%d. %s" % (i, mention(u, g.players[u])) for i, u in enumerate(g.order, 1))
        self.edit(g.chat_id, g.lobby_msg, "🎮 <b>بدأت اللعبة!</b> (الفئة: %s)" % esc(g.edition))
        self.send(
            g.chat_id,
            "📩 الكلمات وصلت بالخاص.\n\n<b>ترتيب الكلام:</b>\n%s\n\n"
            "كل واحد يوصف الكلمة بجملة قصيرة بدوره. لما تكونون مستعدين المضيف يدوس الزر." % order,
            [[{"text": "🗳 جاهزين للتصويت", "callback_data": "ready:%s" % g.chat_id}]],
        )

    # ---- voting
    def vote_text(self, g):
        voted = len(g.votes)
        lines = ["🗳 <b>التصويت!</b> مين الامبوستر؟", "",
                 "صوّت %d من %d" % (voted, len(g.players)), ""]
        for u in g.players:
            lines.append(("✅ " if u in g.votes else "⏳ ") + mention(u, g.players[u]))
        return "\n".join(lines)

    def vote_kb(self, g):
        c = g.chat_id
        rows = [[{"text": n, "callback_data": "vote:%s:%s" % (c, u)}] for u, n in g.players.items()]
        rows.append([{"text": "🏁 إنهاء التصويت", "callback_data": "endvote:%s" % c}])
        return rows

    def open_voting(self, g):
        g.phase = "voting"
        m = self.send(g.chat_id, self.vote_text(g), self.vote_kb(g))
        g.vote_msg = m and m["message_id"]

    def finish_voting(self, g):
        tally = {}
        for t in g.votes.values():
            tally[t] = tally.get(t, 0) + 1
        top = max(tally.values()) if tally else 0
        leaders = [u for u, c in tally.items() if c == top]
        summary = "\n".join(
            "%s ← %d" % (mention(u, g.players[u]), c)
            for u, c in sorted(tally.items(), key=lambda x: -x[1])
        ) or "ما أحد صوّت"
        self.edit(g.chat_id, g.vote_msg, "🗳 <b>انتهى التصويت</b>\n\n" + summary)
        if len(leaders) == 1 and leaders[0] == g.imposter:
            g.phase = "guess"
            g.guess_deadline = time.time() + GUESS_SECONDS
            self.send(g.chat_id, "🎯 انمسك الامبوستر: %s!\nبس عنده فرصة أخيرة يخمن الكلمة بالخاص (%d ثانية)."
                      % (mention(g.imposter, g.players[g.imposter]), GUESS_SECONDS))
            self.send(g.imposter, "انكشفت! 😅 خمّن الكلمة (الفئة: %s) وارسلها هنا. إذا صح تفوز!" % esc(g.edition))
        elif len(leaders) == 1:
            self.reveal(g, "imposter", "صوتوا على %s وهو بريء 😈" % mention(leaders[0], g.players[leaders[0]]))
        else:
            self.reveal(g, "imposter", "تعادل بالأصوات، فالامبوستر نجا 😈")

    def reveal(self, g, winner, reason):
        imp = mention(g.imposter, g.players[g.imposter])
        who = "🕵️ فاز الامبوستر!" if winner == "imposter" else "🎉 فاز الفريق!"
        self.send(g.chat_id, "%s\n%s\n\nالامبوستر كان: %s\nالكلمة: <b>%s</b>\n\nلجولة جديدة اكتبوا /newgame"
                  % (who, reason, imp, esc(g.word)))
        self.drop(g)

    def tick(self):
        now = time.time()
        for g in list(self.games.values()):
            if g.phase == "guess" and now > g.guess_deadline:
                self.reveal(g, "crew", "الامبوستر انمسك وما خمّن بالوقت")

    # ---- updates
    def handle(self, upd):
        if "message" in upd:
            self.on_message(upd["message"])
        elif "callback_query" in upd:
            self.on_callback(upd["callback_query"])

    def on_message(self, m):
        text = (m.get("text") or "").strip()
        user = m.get("from") or {}
        chat = m["chat"]
        if not text or user.get("is_bot"):
            return
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else None
        arg = text.split(maxsplit=1)[1] if cmd and len(text.split(maxsplit=1)) > 1 else ""

        if chat["type"] == "private":
            if cmd == "/start":
                if arg.startswith("join_"):
                    try:
                        self.join(int(arg[5:]), user)
                    except ValueError:
                        pass
                else:
                    self.send(chat["id"], "هلا! 👋 ضيفني لكروبكم واكتبوا /newgame حتى نلعب الامبوستر.")
                return
            g = self.games.get(self.user_game.get(user.get("id")))
            if g and g.phase == "guess" and user["id"] == g.imposter and not cmd:
                if norm(text) == norm(g.word):
                    self.reveal(g, "imposter", "الامبوستر انمسك بس خمّن الكلمة صح! 🧠")
                else:
                    self.reveal(g, "crew", "الامبوستر انمسك وتخمينه غلط (خمّن: %s)" % esc(text))
            return

        # group
        if cmd == "/newgame":
            self.new_game(chat["id"], user)
        elif cmd == "/addword":
            if not arg.strip():
                self.send(chat["id"], "اكتب الكلمات بعد الأمر، مثلاً:\n/addword حنون، سيارة أبو جاسم، كهوة العصر")
            else:
                n, total = self.add_words(chat["id"], arg)
                self.send(chat["id"], "✅ انضافت %d كلمة. عدكم %d كلمة بفئة <b>%s</b> (تظهر بزر الفئة)."
                          % (n, total, self.OURS))
        elif cmd == "/cancel":
            g = self.games.get(chat["id"])
            if g and user["id"] == g.host:
                self.drop(g)
                self.send(chat["id"], "🛑 انلغت اللعبة.")
            elif g:
                self.send(chat["id"], "بس المضيف يقدر يلغي.")
        elif cmd in ("/help", "/start"):
            self.send(chat["id"], "اكتبوا /newgame لفتح لعبة. الكل ياخذ نفس الكلمة بالخاص إلا الامبوستر، "
                                  "وبعدين توصفون وتصوتون.")

    def on_callback(self, q):
        data = q.get("data", "")
        user = q["from"]
        parts = data.split(":")
        try:
            kind, chat_id = parts[0], int(parts[1])
        except (IndexError, ValueError):
            return self.answer(q["id"])
        g = self.games.get(chat_id)
        if not g:
            return self.answer(q["id"], "هاي اللعبة خلصت.", True)
        is_host = user["id"] == g.host

        if kind == "ed":
            if not is_host or g.phase != "lobby":
                return self.answer(q["id"], "بس المضيف يغيّر الفئة.", True)
            names = self.edition_names(chat_id)
            g.edition = names[(names.index(g.edition) + 1) % len(names)]
            self.refresh_lobby(g)
            self.answer(q["id"])
        elif kind == "go":
            if not is_host:
                return self.answer(q["id"], "بس المضيف يبدأ.", True)
            if g.phase != "lobby":
                return self.answer(q["id"])
            if len(g.players) < MIN_PLAYERS:
                return self.answer(q["id"], "نحتاج %d لاعبين على الأقل." % MIN_PLAYERS, True)
            self.answer(q["id"])
            self.start_round(g)
        elif kind == "ready":
            if not is_host:
                return self.answer(q["id"], "بس المضيف يفتح التصويت.", True)
            if g.phase != "playing":
                return self.answer(q["id"])
            self.answer(q["id"])
            self.edit(chat_id, q["message"]["message_id"], "✅ الكل جاهز، نروح للتصويت.")
            self.open_voting(g)
        elif kind == "vote":
            if g.phase != "voting":
                return self.answer(q["id"], "التصويت مو شغال.", True)
            if user["id"] not in g.players:
                return self.answer(q["id"], "أنت مو لاعب بهاي الجولة.", True)
            target = int(parts[2])
            if target == user["id"]:
                return self.answer(q["id"], "ما تقدر تصوّت على نفسك 😄", True)
            g.votes[user["id"]] = target
            self.answer(q["id"], "صوّتت على %s" % g.players[target])
            if len(g.votes) == len(g.players):
                self.finish_voting(g)
            else:
                self.edit(chat_id, g.vote_msg, self.vote_text(g), self.vote_kb(g))
        elif kind == "endvote":
            if not is_host:
                return self.answer(q["id"], "بس المضيف ينهي التصويت.", True)
            if g.phase != "voting":
                return self.answer(q["id"])
            if not g.votes:
                return self.answer(q["id"], "ما أحد صوّت للحين.", True)
            self.answer(q["id"])
            self.finish_voting(g)

    # ---- main loop
    def run(self):
        offset = None
        log.info("bot @%s running", self.username)
        while True:
            try:
                ups = self.api.call("getUpdates", _http_timeout=30, timeout=10, offset=offset,
                                    allowed_updates=["message", "callback_query"])
            except Exception as e:
                log.warning("poll error: %s", e)
                time.sleep(3)
                continue
            for u in ups:
                offset = u["update_id"] + 1
                try:
                    self.handle(u)
                except Exception:
                    log.exception("handler error")
            self.tick()


def keep_alive():
    """سيرفر ويب صغير (لـ Render وأمثاله): يرد OK على أي طلب."""
    port = os.environ.get("PORT")
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("0.0.0.0", int(port)), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("حط التوكن: export BOT_TOKEN=...")
    keep_alive()
    Bot(Api(token)).run()
