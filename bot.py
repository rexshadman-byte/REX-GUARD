import asyncio
import base64
import html
import json
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict, deque
from pathlib import Path

from aiohttp import web
from pytgcalls import PyTgCalls
from pytgcalls.types import AudioQuality, MediaStream
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Conflict
from telegram.ext import (Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler,
                          MessageHandler, filters)
from telethon import TelegramClient, events
from telethon.errors import AuthKeyDuplicatedError
from telethon.sessions import StringSession
from telethon.tl.functions.channels import DeleteParticipantHistoryRequest

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR)))
AUDIO_DIR = BASE_DIR / "downloads"
COOKIES_FILE = BASE_DIR / "cookies.txt"
DB_FILE = DATA_DIR / "bot_data.json"

# === টেস্ট শেষে সব রিভোক করে Render Environment-এ নতুনগুলো দিন ===
BOT_TOKEN = os.getenv("BOT_TOKEN", "9028182424:AAHn0_t5VqwWTbJk2_zOdmzac0zZ_BzUxM4")
VC_CHAT_ID = int(os.getenv("VC_CHAT_ID", "-1004344483261"))
OWNER_IDS = {8574277447, 8889897444}
API_ID = int(os.getenv("API_ID", "34686898"))
API_HASH = os.getenv("API_HASH", "0388fdee383544ee20ccdac8d736b8a2")
# session কোডে রাখবেন না, শুধু Render Environment-এ দিন
USER_SESSION = os.getenv("USER_SESSION", "")
# ডিপ্লয়ের সময় পুরনো বট বন্ধ হওয়া পর্যন্ত অপেক্ষা (সেকেন্ড)
STARTUP_DELAY = int(os.getenv("STARTUP_DELAY", "100"))

WARN_MUTE_SECONDS = 300      # ওয়ার্নিং দিলে ৫ মিনিট মিউট
WARN_LIMIT = 3               # ৩টা ওয়ার্নিং = ব্যান
FILTER_REPLY_SECONDS = 60    # অটো রিপ্লাই কতক্ষণ থাকবে
WELCOME_SECONDS = 300        # ওয়েলকাম ৫ মিনিট থাকবে
FORWARD_MUTE_SECONDS = 600   # ফরোয়ার্ড দিলে ১০ মিনিট মিউট
FORWARD_BURST = 5            # একসাথে ৫টা ফরোয়ার্ড = ওয়ার্নিং
BRAND = "REX SHADMAN"
LINE = "━━━━━━━━━━━━━━━━"
# গান আটকালে Render Environment-এ AUDIO_QUALITY=LOW দিন (HIGH / MEDIUM / LOW)
QUALITY = getattr(AudioQuality, os.getenv("AUDIO_QUALITY", "MEDIUM").upper(), AudioQuality.MEDIUM)

INBOX_TEXT = ("⚠️ দয়া করে কেউ ইনবক্সে যাবেন না। ইনবক্সে গিয়ে প্রতারিত হলে আমাদের "
              "কর্তৃপক্ষ দায়ী নয়। সবাই অ্যাডমিনের মাধ্যমে ডিল করবেন।")

# ---------------- ডাটা ----------------
def load_db() -> dict:
    try:
        data = json.loads(DB_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except Exception as e:
        print(f"[DB WARN] {e}")
        data = {}
    data.setdefault("filters", {"inbox*": INBOX_TEXT, "ইনবক্স*": INBOX_TEXT})
    data.setdefault("warns", {})
    data.setdefault("links", {})
    data.setdefault("playlists", {})
    data.setdefault("rules", "• লিংক/ফরোয়ার্ড নিষেধ\n• গালি/NSFW নিষেধ\n• অ্যাডমিন ছাড়া ডিল করবেন না")
    cfg = data.setdefault("cfg", {})
    for key in ("links", "forward", "badword", "filters", "flood", "welcome", "clean"):
        cfg.setdefault(key, True)
    cfg.setdefault("locked", False)
    return data


DB = load_db()


def save_db() -> None:
    tmp = DB_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(DB, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DB_FILE)


# ---------------- টেক্সট ম্যাচিং ----------------
# বাংলা কার-চিহ্নকে \b শব্দের অংশ ধরে না, তাই নিজের boundary
WORD = r"[\w\u0980-\u09FF]"


def phrase_regex(phrase: str) -> re.Pattern:
    prefix = phrase.endswith("*")
    core = r"\s+".join(map(re.escape, phrase.rstrip("*").split()))
    tail = "" if prefix else f"(?!{WORD})"
    return re.compile(f"(?<!{WORD}){core}{tail}", re.IGNORECASE)


def match_filter(text: str) -> str | None:
    for phrase, reply in DB["filters"].items():
        if phrase_regex(phrase).search(text):
            return reply
    return None


BAD_WORDS = ["porn*", "xxx", "nsfw", "sex", "nude", "nudes", "fuck*", "shit*", "bitch*", "asshole",
             "dick", "pussy", "cock", "whore", "slut", "bastard", "চোদা*", "চুদি*", "মাগি*", "খানকি*",
             "বাল", "ভোদা*", "নুনু*", "পর্ন*", "সেক্স*", "harami*", "madarchod*", "bhosd*"]
BAD_REGEXES = [phrase_regex(w) for w in BAD_WORDS]
LINK_REGEX = re.compile(r"(https?://|www\.|t\.me/|telegram\.me/|joinchat/)\S+", re.IGNORECASE)

# ---------------- সাধারণ হেল্পার ----------------
TASKS: set = set()


def spawn(coro):
    task = asyncio.create_task(coro)
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
    return task


async def delete(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass


def expire(bot, chat_id, message_id, ttl):
    async def later():
        await asyncio.sleep(ttl)
        await delete(bot, chat_id, message_id)
    spawn(later())


async def say(bot, chat_id, text, ttl: float = 10, markup=None):
    try:
        msg = await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup,
                                     disable_web_page_preview=True)
    except Exception as e:
        print(f"[SEND ERR] {e}")
        return None
    if ttl:
        expire(bot, chat_id, msg.message_id, ttl)
    return msg


def esc(value) -> str:
    return html.escape(str(value))


def fmt(seconds) -> str:
    m, s = divmod(max(0, int(seconds or 0)), 60)
    return f"{m:02d}:{s:02d}"


ADMIN_CACHE: dict = {}


async def is_admin(bot, chat_id, user_id) -> bool:
    if user_id in OWNER_IDS:
        return True
    cached = ADMIN_CACHE.get((chat_id, user_id))
    if cached and time.time() - cached[1] < 120:
        return cached[0]
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        result = member.status in ("creator", "administrator")
    except Exception:
        return False
    ADMIN_CACHE[(chat_id, user_id)] = (result, time.time())
    return result


def is_owner_msg(update) -> bool:
    user, msg, chat = update.effective_user, update.effective_message, update.effective_chat
    anonymous = bool(msg and msg.sender_chat and msg.sender_chat.id == chat.id)
    return anonymous or bool(user and user.id in OWNER_IDS)


def group_of(update) -> int:
    chat = update.effective_chat
    return VC_CHAT_ID if chat.type == "private" else chat.id


def command(owner_only=True):
    def wrap(fn):
        async def inner(update, context):
            msg, chat = update.effective_message, update.effective_chat
            if not msg or not chat:
                return
            allowed = is_owner_msg(update)
            if chat.type != "private":
                await delete(context.bot, chat.id, msg.message_id)
            if allowed or not owner_only:
                await fn(update, context)
        return inner
    return wrap


# ---------------- MTProto কানেকশন ----------------
CONNECT_LOCK = asyncio.Lock()
SESSION_DEAD = "USER_SESSION বাতিল হয়ে গেছে, নতুন session দিন।"


async def ensure_connected(client):
    """কানেকশন কেটে গেলে আবার জোড়া লাগায় (MTProto client not connected ফিক্স)।"""
    async with CONNECT_LOCK:
        if client.is_connected():
            return
        print("[MTPROTO] reconnecting...")
        await asyncio.wait_for(client.connect(), 30)
        if not await client.is_user_authorized():
            raise RuntimeError("USER_SESSION বাতিল হয়ে গেছে, নতুন session দিন।")


async def watchdog(client):
    while True:
        await asyncio.sleep(10)
        try:
            await ensure_connected(client)
        except AuthKeyDuplicatedError:
            PLAYER.error = SESSION_DEAD
            print(f"[MTPROTO ERR] {SESSION_DEAD}")
            return
        except Exception as e:
            print(f"[MTPROTO ERR] {e!r}")


# ---------------- ডাউনলোড ----------------
def clean_cookies() -> None:
    """পেস্ট করার সময় ট্যাব স্পেস হয়ে গেলে বা লিংক ঢুকে গেলে ঠিক করে।"""
    if not COOKIES_FILE.is_file():
        return
    lines = ["# Netscape HTTP Cookie File"]
    for line in COOKIES_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = re.sub(r"\[([^\]]+)\]\(https?://[^)]*\)", r"\1", line.strip())
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        parts = line.split(None, 6)
        if len(parts) >= 6:
            lines.append("\t".join(parts + [""] * (7 - len(parts))))
    COOKIES_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def prepare_cookies() -> None:
    try:
        b64 = os.getenv("YTDLP_COOKIES_B64", "").strip()
        secret = Path(os.getenv("YTDLP_COOKIES_FILE", "/etc/secrets/cookies.txt"))
        if secret.is_file():
            shutil.copyfile(secret, COOKIES_FILE)  # secret file read-only, তাই কপি
        elif b64:
            COOKIES_FILE.write_bytes(base64.b64decode(b64))
    except Exception as e:
        print(f"[COOKIES WARN] {e}")
    clean_cookies()
    size = COOKIES_FILE.stat().st_size if COOKIES_FILE.is_file() else 0
    print(f"[COOKIES] {size} bytes" if size else "[COOKIES] পাওয়া যায়নি")


def ytdlp(args: list, timeout=180) -> subprocess.CompletedProcess:
    base = ["yt-dlp", "--no-playlist", "--socket-timeout", "20"]
    if os.getenv("YTDLP_PROXY"):
        base += ["--proxy", os.getenv("YTDLP_PROXY")]
    cookies, copy = [], COOKIES_FILE.with_name(f"cookies-{uuid.uuid4().hex[:8]}.txt")
    if COOKIES_FILE.is_file() and COOKIES_FILE.stat().st_size:
        shutil.copyfile(COOKIES_FILE, copy)  # একসাথে কয়েকটা ডাউনলোডে মূল ফাইল নষ্ট হবে না
        cookies = ["--cookies", str(copy)]
    # YouTube "bot" বলে আটকালে অন্য player client দিয়ে আবার চেষ্টা (কিছু client কুকি নেয় না)
    attempts = [cookies,
                cookies + ["--extractor-args", "youtube:player_client=tv,web_safari,mweb"],
                ["--extractor-args", "youtube:player_client=android_vr"]]
    for extra in attempts:
        proc = subprocess.run(base + extra + args, capture_output=True, text=True, timeout=timeout)
        if not proc.returncode or "not a bot" not in (proc.stderr or ""):
            break
        print("[YT BOT CHECK] অন্যভাবে চেষ্টা হচ্ছে...")
    copy.unlink(missing_ok=True)
    return proc


def search(query: str, limit=5, source="ytsearch") -> list:
    try:
        proc = ytdlp(["--flat-playlist", "--dump-single-json", f"{source}{limit}:{query}"], 60)
        entries = json.loads(proc.stdout).get("entries") or []
    except Exception as e:
        print(f"[SEARCH ERR] {e}")
        entries = []
    results = [{"title": e.get("title") or query, "duration": int(e.get("duration") or 0),
                "url": e.get("webpage_url") or e.get("url")} for e in entries if e]
    results = [r for r in results if r["url"]]
    if source == "scsearch":
        results = [r for r in results if r["duration"] > 60]  # ৩০ সেকেন্ডের preview বাদ
    if not results and source == "ytsearch":
        return search(query, limit, "scsearch")
    return results


def download(target: str) -> dict:
    folder = AUDIO_DIR / uuid.uuid4().hex[:10]  # প্রতি গানের আলাদা ফোল্ডার
    folder.mkdir(parents=True)
    try:
        proc = ytdlp(["-f", "bestaudio/best", "--max-filesize", "100M", "--match-filter", "!is_live",
                      "--write-thumbnail", "--convert-thumbnails", "jpg", "--print-json",
                      "-o", str(folder / "track.%(ext)s"), target], 300)
        audio = [p for p in folder.glob("track.*")
                 if p.suffix not in (".jpg", ".jpeg", ".webp", ".png", ".part", ".ytdl")]
        if proc.returncode or not audio:
            raise RuntimeError((proc.stderr or "ফাইল পাওয়া যায়নি (লাইভ বা ১০০MB-এর বড় হতে পারে)").strip()[-600:])
        info = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    thumb = folder / "track.jpg"
    return {"title": info.get("title") or target, "duration": int(info.get("duration") or 0),
            "url": info.get("webpage_url") or target, "path": str(audio[0]),
            "thumb": str(thumb) if thumb.exists() else None}


def short_names(name: str) -> list:
    """লম্বা YouTube টাইটেল ভেঙে ছোট ছোট সার্চ বানায়।"""
    parts = [re.sub(r"(?i)\b(new|trending|song|official|video|lyrics?|status)\b|#\S+", " ", p)
             for p in re.split(r"[।|()\[\]]| - ", name)]
    parts = [" ".join(p.split()) for p in parts]
    return list(dict.fromkeys(p for p in parts if len(p) > 5))[:3] or [name]


def youtube_title(url: str) -> str | None:
    """ডাউনলোড ব্লক হলেও YouTube লিংকের নাম সাধারণত পাওয়া যায়।"""
    if "youtu" not in url:
        return None
    try:
        api = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url, safe="")
        with urllib.request.urlopen(api, timeout=10) as response:
            return json.load(response).get("title")
    except Exception as e:
        print(f"[TITLE ERR] {e}")
        return None


def same_song(wanted: str, found: str) -> bool:
    """নামের অন্তত ৭০% শব্দ না মিললে অন্য গান ধরা হয়।"""
    a, b = (set(re.findall(WORD + "+", x.lower())) for x in (wanted, found))
    return bool(a) and len(a & b) / len(a) >= 0.7


def fetch(query: str, title: str | None = None) -> dict:
    """YouTube ব্যর্থ হলে SoundCloud থেকে চেষ্টা করে।"""
    is_url = query.startswith(("http://", "https://"))
    try:
        return download(query if is_url else f"ytsearch1:{query}")
    except Exception as first:
        print(f"[YT FAIL] {first}")
        name = title if title and title != query else (youtube_title(query) if is_url else query)
        found = []
        for part in short_names(name) if name else []:
            found = [r for r in search(part, 8, "scsearch") if same_song(part, r["title"])]
            if found:
                break
        for item in found:
            try:
                track = download(item["url"])
                track["title"] += " (SoundCloud)"
                return track
            except Exception as e:
                print(f"[SC FAIL] {e}")
        raise first


def forget(track: dict | None) -> None:
    if track and track.get("path"):
        shutil.rmtree(Path(track["path"]).parent, ignore_errors=True)
        track["path"] = track["thumb"] = None


# ---------------- প্লেয়ার ----------------
class Player:
    def __init__(self):
        self.queue: list = []
        self.current = None
        self.paused = self.loop = False
        self.action = None
        self.elapsed = 0
        self.banner = None
        self.wake, self.done = asyncio.Event(), asyncio.Event()
        self.call = self.bot = self.client = None
        self.ready, self.error = False, None

    def add(self, track, now=False):
        if now:
            self.queue.insert(0, track)
            self.control("skip")
        else:
            self.queue.append(track)
        self.wake.set()

    def control(self, action) -> bool:
        if action == "stop":
            for t in self.queue:
                forget(t)
            self.queue.clear()
        if not self.current:
            return False
        self.action = action
        self.done.set()
        return True

    async def toggle_pause(self) -> str:
        if not self.current:
            return "এখন কিছু বাজছে না।"
        try:
            await ensure_connected(self.client)
            method = self.call.resume if self.paused else self.call.pause
            await asyncio.wait_for(method(VC_CHAT_ID), 15)
            self.paused = not self.paused
            return "⏸ Paused" if self.paused else "▶️ Resumed"
        except Exception as e:
            print(f"[PAUSE ERR] {e!r}")
            return "❌ করা যায়নি, আবার চেষ্টা করুন।"

    def progress(self):
        total = self.current["duration"]
        pos = min(13, int(self.elapsed / total * 14)) if total else 0
        return "▬" * pos + "🔘" + "▬" * (13 - pos)

    def caption(self):
        t = self.current
        if not t:
            return "🎵 এখন কিছু বাজছে না।"
        return (f"{'⏸ <b>PAUSED</b>' if self.paused else '🎶 <b>NOW PLAYING</b>'}\n{LINE}\n"
                f"🎧 <b>{esc(t['title'][:200])}</b>\n\n{self.progress()}\n"
                f"<code>{fmt(self.elapsed)} / {fmt(t['duration'])}</code>\n\n"
                f"👤 Requested by: {esc(t['by'])}\n📜 Queue: {len(self.queue)}  •  "
                f"🔁 Loop: {'ON' if self.loop else 'OFF'}\n{LINE}\n✨ <i>{BRAND}</i>")

    def keyboard(self):
        b = InlineKeyboardButton
        return InlineKeyboardMarkup([
            [b("▶️" if self.paused else "⏸", callback_data="vc:pause"), b("↻", callback_data="vc:replay"),
             b("⏭", callback_data="vc:skip"), b("⏹", callback_data="vc:stop")],
            [b("🔄 Refresh", callback_data="vc:refresh"), b("📜 Queue", callback_data="vc:queue"),
             b("✖️ Close", callback_data="vc:close")],
        ])

    def queue_text(self):
        lines = ["📜 <b>Queue</b>", LINE]
        if self.current:
            lines.append(f"▶️ {esc(self.current['title'][:80])}")
        lines += [f"{i}. {esc(t['title'][:80])}" for i, t in enumerate(self.queue[:15], 1)] or ["• কিউ খালি।"]
        return "\n".join(lines)

    async def drop_banner(self):
        if self.banner:
            await delete(self.bot, *self.banner)
            self.banner = None

    async def show_banner(self):
        chat_id, t = self.current["chat"], self.current
        await self.drop_banner()
        msg = None
        if t.get("thumb"):
            try:
                with open(t["thumb"], "rb") as photo:
                    msg = await self.bot.send_photo(chat_id, photo, caption=self.caption(),
                                                    parse_mode="HTML", reply_markup=self.keyboard())
            except Exception as e:
                print(f"[BANNER ERR] {e}")
        if not msg:
            msg = await say(self.bot, chat_id, self.caption(), 0, self.keyboard())
        self.banner = (chat_id, msg.message_id) if msg else None

    async def start_stream(self, path):
        """প্লে ব্যর্থ হলে কল ছেড়ে, রিকানেক্ট করে একবার আবার চেষ্টা করে।"""
        stream = MediaStream(path, audio_parameters=QUALITY, video_flags=MediaStream.Flags.IGNORE)
        for attempt in (1, 2):
            try:
                await ensure_connected(self.client)
                await asyncio.wait_for(self.call.play(VC_CHAT_ID, stream), 45)
                return
            except Exception as e:
                print(f"[PLAY TRY {attempt}] {e!r}")
                if attempt == 2:
                    raise
                await self.leave()
                await asyncio.sleep(2)

    async def tg_download(self, track) -> dict:
        """টেলিগ্রামের অডিও/ভিডিও ফাইল নামায় (YouTube লাগে না)।"""
        await ensure_connected(self.client)
        chat_id, message_id = track["tg"]
        message = await self.client.get_messages(chat_id, ids=message_id)
        if not message or not message.file:
            raise RuntimeError("ফাইলটা আর পাওয়া যাচ্ছে না।")
        if (message.file.size or 0) > 100 * 1024 * 1024:
            raise RuntimeError("ফাইল ১০০MB-এর বড়।")
        folder = AUDIO_DIR / uuid.uuid4().hex[:10]
        folder.mkdir(parents=True)
        path = await message.download_media(file=str(folder / f"track{message.file.ext or ''}"))
        return {"path": path, "thumb": None}

    async def leave(self):
        try:
            await asyncio.wait_for(self.call.leave_call(VC_CHAT_ID), 15)
        except Exception:
            pass

    async def run(self):
        while True:
            if not self.queue:
                self.wake.clear()
                await self.wake.wait()
                continue
            track = self.queue.pop(0)
            self.current, self.action, self.elapsed, self.paused = track, None, 0, False
            self.done.clear()
            finished = False
            try:
                if not track.get("path"):
                    if track.get("tg"):
                        meta = await self.tg_download(track)
                    else:
                        meta = await asyncio.to_thread(fetch, track.get("url") or track["title"], track["title"])
                    track.update(meta)
                while self.action in (None, "replay"):
                    self.action, self.elapsed, self.paused = None, 0, False
                    self.done.clear()
                    await self.start_stream(track["path"])
                    await self.show_banner()
                    while not self.done.is_set():
                        try:
                            await asyncio.wait_for(self.done.wait(), 1)
                        except asyncio.TimeoutError:
                            self.elapsed += 0 if self.paused else 1
                            if self.elapsed > (track["duration"] or 10800) + 5:
                                break
                    if self.action != "replay":
                        break
                finished = True
            except Exception as e:
                print(f"[PLAY ERR] {e!r}")
                await say(self.bot, track["chat"], f"❌ <b>{esc(track['title'][:100])}</b> বাজানো যায়নি।\n"
                          f"<code>{esc((str(e) or type(e).__name__)[-300:])}</code>", 30)
            forget(track)
            self.current = None
            if finished and self.loop and self.action != "stop":
                self.queue.append(track)
            if self.action == "stop" or not self.queue:
                await self.leave()
                await self.drop_banner()


PLAYER: Player | None = None
PICKS: dict = {}


def who(update) -> str:
    return (update.effective_user.first_name if update.effective_user else None) or "Admin"


async def play_now(update, context, query, label):
    chat_id = update.effective_chat.id
    if PLAYER.error:
        return await say(context.bot, chat_id, f"❌ মিউজিক বন্ধ: {esc(PLAYER.error)}", 30)
    if not PLAYER.ready:
        await say(context.bot, chat_id, "⏳ মিউজিক চালু হচ্ছে, গানটা একটু পরে বাজবে।", 15)
    status = await say(context.bot, chat_id, f"⏳ <b>{esc(label)}</b> লোড হচ্ছে...", 0)
    try:
        track = await asyncio.to_thread(fetch, query)
        PLAYER.add(dict(track, by=who(update), chat=chat_id), now=True)
    except Exception as e:
        await say(context.bot, chat_id, f"❌ নামানো যায়নি:\n<code>{esc(str(e)[-300:])}</code>", 30)
    if status:
        await delete(context.bot, chat_id, status.message_id)


@command()
async def play_cmd(update, context):
    query = " ".join(context.args)
    chat, reply = update.effective_chat, update.effective_message.reply_to_message
    media = reply and (reply.audio or reply.voice or reply.video or reply.video_note or reply.document)
    if media and not query and chat.type != "private":
        if PLAYER.error:
            return await say(context.bot, chat.id, f"❌ মিউজিক বন্ধ: {esc(PLAYER.error)}", 30)
        title = getattr(media, "title", None) or getattr(media, "file_name", None) or "Telegram Audio"
        PLAYER.add({"title": title, "duration": int(getattr(media, "duration", 0) or 0),
                    "tg": (chat.id, reply.message_id), "by": who(update), "chat": chat.id}, now=True)
        return await say(context.bot, chat.id, f"⏳ <b>{esc(title)}</b> চালু হচ্ছে...", 8)
    if not query:
        return await say(context.bot, update.effective_chat.id, "ব্যবহার: <code>/play গানের নাম</code>")
    await play_now(update, context, query, query)


@command()
async def link_cmd(update, context):
    """/link URL  বা লিংকওয়ালা মেসেজে রিপ্লাই দিয়ে /link"""
    reply = update.effective_message.reply_to_message
    source = " ".join(context.args) or ((reply.text or reply.caption or "") if reply else "")
    found = re.search(r"(https?://\S+|(?:www\.|youtu\.be/|youtube\.com/|m\.youtube\.com/)\S+)", source)
    if not found:
        return await say(context.bot, update.effective_chat.id, "ব্যবহার: <code>/link https://youtu.be/...</code>")
    url = found[1] if found[1].startswith("http") else f"https://{found[1]}"
    await play_now(update, context, url, "লিংক")


@command()
async def add_cmd(update, context):
    chat_id, query = update.effective_chat.id, " ".join(context.args)
    if not query:
        return
    found = await asyncio.to_thread(search, query, 1)
    if not found:
        return await say(context.bot, chat_id, "❌ গান পাওয়া যায়নি।")
    PLAYER.add(dict(found[0], by=who(update), chat=chat_id))
    await say(context.bot, chat_id, f"➕ কিউতে যোগ হলো: <b>{esc(found[0]['title'])}</b>")


@command()
async def pick_cmd(update, context):
    chat_id, query = update.effective_chat.id, " ".join(context.args)
    if not query:
        return
    found = await asyncio.to_thread(search, query, 5)
    if not found:
        return await say(context.bot, chat_id, "❌ কোনো রেজাল্ট নেই।")
    token = uuid.uuid4().hex[:8]
    PICKS[token] = found
    rows = [[InlineKeyboardButton(f"{i + 1}. {t['title'][:40]} ({fmt(t['duration'])})",
                                  callback_data=f"pick:{token}:{i}")] for i, t in enumerate(found)]
    await say(context.bot, chat_id, "🎵 গান বেছে নিন:", 60, InlineKeyboardMarkup(rows))


@command(owner_only=False)
async def search_cmd(update, context):
    chat_id, query = update.effective_chat.id, " ".join(context.args)
    if not query or ("://" in query and not is_owner_msg(update)):
        return
    status = await say(context.bot, chat_id, "🔎 খোঁজা হচ্ছে...", 0)
    track = None
    try:
        track = await asyncio.to_thread(fetch, query)
        with open(track["path"], "rb") as audio:
            await context.bot.send_audio(chat_id, audio, title=track["title"], duration=track["duration"])
    except Exception as e:
        print(f"[SEARCH SEND ERR] {e}")
        await say(context.bot, chat_id, "❌ গানটা আনা যায়নি।")
    finally:
        forget(track)
        if status:
            await delete(context.bot, chat_id, status.message_id)


@command(owner_only=False)
async def queue_cmd(update, context):
    await say(context.bot, update.effective_chat.id, PLAYER.queue_text(), 20)


@command()
async def music_cmd(update, context):
    name = update.effective_message.text.split()[0][1:].split("@")[0].lower()
    if name in ("pause", "resume"):
        if PLAYER.paused == (name == "resume"):
            await PLAYER.toggle_pause()
    elif name == "clearq":
        for t in PLAYER.queue:
            forget(t)
        PLAYER.queue.clear()
    elif name == "loop":
        PLAYER.loop = not PLAYER.loop
    else:
        PLAYER.control("stop" if name == "stop" else "skip")
    await say(context.bot, update.effective_chat.id, f"✅ /{name} সম্পন্ন", 5)


@command()
async def playlist_cmd(update, context):
    chat_id, args, lists = update.effective_chat.id, context.args, DB["playlists"]
    sub = args[0].lower() if args else "list"
    name = args[1].lower() if len(args) > 1 else ""
    if sub == "list":
        text = "\n".join(f"• {esc(n)} ({len(t)})" for n, t in lists.items()) or "কোনো প্লেলিস্ট নেই।"
        return await say(context.bot, chat_id, f"📂 {text}", 20)
    if sub in ("save", "add") and len(args) > 2:
        found = await asyncio.to_thread(search, " ".join(args[2:]), 1)
        if not found:
            return await say(context.bot, chat_id, "❌ গান পাওয়া যায়নি।")
        lists[name] = (lists.get(name, []) if sub == "add" else []) + found
    elif sub == "del" and name:
        lists.pop(name, None)
    elif sub == "play" and lists.get(name):
        for t in lists[name]:
            PLAYER.add(dict(t, by=who(update), chat=chat_id))
    else:
        return await say(context.bot, chat_id, "<code>/playlist save|add|play|del নাম গান</code>")
    save_db()
    await say(context.bot, chat_id, "✅ হয়ে গেছে।", 5)


# ---------------- মেসেজ ডিলিট ----------------
USERNAMES: dict = {}


async def find_user(name: str) -> int | None:
    """@username থেকে User ID বের করে।"""
    name = name.lstrip("@").lower()
    if PLAYER.ready:
        try:
            await ensure_connected(PLAYER.client)
            entity = await PLAYER.client.get_entity(name)
            return entity.id if type(entity).__name__ == "User" else None
        except Exception as e:
            print(f"[USERNAME ERR] {e!r}")
    return USERNAMES.get(name)


async def resolve_target(reply, args: list):
    """(user_id, label, বাকি লেখা) দেয়। রিপ্লাই, @username বা ID, তিনটাই চলে।"""
    if args and args[0].startswith("@"):
        uid = await find_user(args[0])
        return uid, esc(args[0]), args[1:]
    if args and args[0].isdigit() and len(args[0]) > 4:
        return int(args[0]), f"<code>{args[0]}</code>", args[1:]
    if reply and reply.from_user:
        return reply.from_user.id, reply.from_user.mention_html(), args
    return None, "", args


async def delete_last(chat_id, user_id) -> bool:
    if not PLAYER.ready:
        return False
    await ensure_connected(PLAYER.client)
    async for message in PLAYER.client.iter_messages(chat_id, from_user=user_id, limit=1):
        await message.delete()
        return True
    return False


async def purge_user(bot, chat_id, user_id=None, message_id=None) -> None:
    """User account (Telethon) দিয়ে একজনের সব মেসেজ মোছে।"""
    if not PLAYER.ready:
        raise RuntimeError("userbot ready না")
    client = PLAYER.client
    await ensure_connected(client)
    if message_id:
        found = await client.get_messages(chat_id, ids=message_id)
        participant = await found.get_input_sender()
    else:
        try:
            participant = await client.get_input_entity(user_id)
        except ValueError:
            await client.get_participants(chat_id)
            participant = await client.get_input_entity(user_id)
    channel = await client.get_input_entity(chat_id)
    while (await client(DeleteParticipantHistoryRequest(channel, participant))).offset > 0:
        pass


@command()
async def delete_cmd(update, context):
    """রিপ্লাই + /del কারণ  |  /del @user কারণ  |  /delete all @user কারণ"""
    msg, bot, chat = update.effective_message, context.bot, update.effective_chat
    if chat.type == "private":
        return await say(bot, chat.id, "এই কমান্ড গ্রুপে দিন।")
    name = msg.text.split()[0][1:].split("@")[0].lower()
    args = list(context.args)
    everything = name == "deleteall"
    if args and args[0].lower() == "all":
        everything, args = True, args[1:]
    reply = msg.reply_to_message
    if reply and reply.forum_topic_created:
        reply = None  # টপিকের ভেতরে এটা আসল রিপ্লাই না
    by_reply = bool(reply) and not (args and (args[0].startswith("@") or args[0].isdigit()))
    uid, label, words = await resolve_target(reply, args)
    if not uid:
        return await say(bot, chat.id, "ইউজার পাওয়া যায়নি। রিপ্লাই, @username বা ID দিন।")
    admin = uid == chat.id or await is_admin(bot, chat.id, uid)
    if admin and (everything or not by_reply):
        return await say(bot, chat.id, "⛔ অ্যাডমিনের ওপর এই কমান্ড চলবে না।")
    try:
        if everything:
            await purge_user(bot, chat.id, uid, reply.message_id if by_reply else None)
            done = f"🧹 {label} এর সব মেসেজ মুছে দেওয়া হলো।"
        elif by_reply:
            await bot.delete_message(chat.id, reply.message_id)
            done = f"🗑 {label} এর মেসেজ মুছে দেওয়া হলো।"
        else:
            found = await delete_last(chat.id, uid)
            done = f"🗑 {label} এর শেষ মেসেজ মোছা হলো।" if found else f"{label} এর মেসেজ পাওয়া যায়নি।"
    except Exception as e:
        print(f"[DELETE ERR] {e!r}")
        return await say(bot, chat.id, "❌ মোছা যায়নি। বট ও ইউজার অ্যাকাউন্টের Delete permission দেখুন।")
    reason = esc(" ".join(words)) or "নিয়ম ভঙ্গ"
    await say(bot, chat.id, f"{done}\nকারণ: {reason}", 30)
    if not admin:
        await add_warning(bot, chat.id, uid, label, reason)


# ---------------- মডারেশন ----------------
MUTED = ChatPermissions(can_send_messages=False)
OPEN = ChatPermissions(can_send_messages=True, can_send_audios=True, can_send_documents=True,
                       can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                       can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
                       can_add_web_page_previews=True)


async def mute(bot, chat_id, user_id, seconds):
    try:
        await bot.restrict_chat_member(chat_id, user_id, MUTED, until_date=int(time.time()) + seconds)
        return True
    except Exception as e:
        print(f"[MUTE ERR] {e}")
        return False


@command()
async def mod_cmd(update, context):
    msg, bot, group = update.effective_message, context.bot, group_of(update)
    here = update.effective_chat.id
    name = msg.text.split()[0][1:].split("@")[0].lower()
    args = list(context.args)
    reply = msg.reply_to_message if update.effective_chat.type != "private" else None
    if reply and reply.forum_topic_created:
        reply = None
    if args and (args[0].startswith("@") or (args[0].isdigit() and len(args[0]) > 4)):
        reply = None  # নাম/ID দিলে সেটাই টার্গেট
    uid, label, args = await resolve_target(reply, args)
    if not uid:
        return await say(bot, here, "ইউজার পাওয়া যায়নি। রিপ্লাই, @username বা ID দিন।")
    if name not in ("warnings", "warns", "unwarn", "unmute", "unban") and await is_admin(bot, group, uid):
        return await say(bot, here, "⛔ অ্যাডমিনের ওপর এই কমান্ড চলবে না।")

    key = f"{group}:{uid}"
    try:
        if name == "warn":
            if reply:
                await delete(bot, group, reply.message_id)
            count = DB["warns"].get(key, 0) + 1
            DB["warns"][key] = count
            save_db()
            if count >= WARN_LIMIT:
                await bot.ban_chat_member(group, uid)
                text = f"🚫 {label} {count}/{WARN_LIMIT} ওয়ার্নিং, তাই ব্যান।"
            else:
                ok = await mute(bot, group, uid, WARN_MUTE_SECONDS)
                text = (f"⚠️ {label} ওয়ার্নিং <b>{count}/{WARN_LIMIT}</b>"
                        + (" · ৫ মিনিট মেসেজ বন্ধ।" if ok else " · মিউট হয়নি, বটের permission দেখুন।"))
        elif name in ("warnings", "warns"):
            text = f"📊 {label}: ওয়ার্নিং {DB['warns'].get(key, 0)}/{WARN_LIMIT}, লিংক {DB['links'].get(key, 0)}/5"
        elif name == "unwarn":
            DB["warns"].pop(key, None)
            DB["links"].pop(key, None)
            save_db()
            text = f"✅ {label} এর ওয়ার্নিং মুছে দেওয়া হলো।"
        elif name == "mute":
            m = re.fullmatch(r"(\d+)([smhd])", args[0].lower()) if args else None
            seconds = max(30, int(m[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m[2]]) if m else 86400
            if not await mute(bot, group, uid, seconds):
                raise RuntimeError("mute failed")
            text = f"🔇 {label} মিউট ({args[0] if m else '24h'})।"
        elif name == "unmute":
            await bot.restrict_chat_member(group, uid, OPEN)
            text = f"🔊 {label} আনমিউট।"
        elif name == "ban":
            await bot.ban_chat_member(group, uid)
            text = f"🚫 {label} ব্যান।"
        elif name == "kick":
            await bot.ban_chat_member(group, uid)
            await bot.unban_chat_member(group, uid)
            text = f"👢 {label} কিক।"
        else:
            await bot.unban_chat_member(group, uid, only_if_banned=True)
            text = f"✅ {label} আনব্যান।"
    except Exception as e:
        print(f"[MOD ERR] {e}")
        text = "❌ করা যায়নি। বটের Admin permission চেক করুন।"
    else:
        if name == "mute" and args and re.fullmatch(r"\d+[smhd]", args[0].lower()):
            args = args[1:]
        if args and name in ("warn", "mute", "ban", "kick"):
            text += f"\nকারণ: {esc(' '.join(args))}"
    await say(bot, here, text, 15)


async def set_lock(bot, group, locked) -> bool:
    try:
        await bot.set_chat_permissions(group, MUTED if locked else OPEN)
    except Exception as e:
        print(f"[LOCK ERR] {e}")
        return False
    DB["cfg"]["locked"] = locked
    save_db()
    return True


@command()
async def group_cmd(update, context):
    action = context.args[0].lower() if context.args else ""
    if action not in ("on", "off"):
        return await say(context.bot, update.effective_chat.id, "<code>/group on</code> বা <code>/group off</code>")
    ok = await set_lock(context.bot, group_of(update), action == "off")
    text = ("🔒 গ্রুপ লক।" if action == "off" else "🔓 গ্রুপ খোলা।") if ok else "❌ permission চেক করুন।"
    await say(context.bot, update.effective_chat.id, text)


def add_filter(phrase: str, reply: str) -> bool:
    phrase = " ".join(phrase.lower().split())
    if not phrase.rstrip("*") or not reply.strip():
        return False
    DB["filters"][phrase] = reply.strip()
    save_db()
    return True


@command()
async def filter_cmd(update, context):
    """/filter শব্দ উত্তর  |  /filter মাইক টেস্টিং = উত্তর"""
    msg = update.effective_message
    body = msg.text.partition(" ")[2].strip()
    if "=" in body:
        phrase, _, reply = body.partition("=")
    elif body.startswith('"') and body.count('"') >= 2:
        _, phrase, reply = body.split('"', 2)
    elif msg.reply_to_message and msg.reply_to_message.text:
        phrase, reply = body, msg.reply_to_message.text
    else:
        phrase, _, reply = body.partition(" ")
    ok = add_filter(phrase, reply)
    await say(context.bot, update.effective_chat.id,
              "✅ ফিল্টার সেভ হলো।" if ok else "<code>/filter মাইক টেস্টিং = আপনার লেখা</code>")


@command()
async def delfilter_cmd(update, context):
    found = DB["filters"].pop(" ".join(context.args).lower(), None)
    save_db()
    await say(context.bot, update.effective_chat.id, "🗑 মুছে দেওয়া হলো।" if found else "ফিল্টারটা নেই।")


@command()
async def filters_cmd(update, context):
    text = "\n".join(f"• <code>{esc(k)}</code>" for k in DB["filters"]) or "নেই"
    await say(context.bot, update.effective_chat.id, f"🧩 <b>ফিল্টার</b>\n{text}", 30)


@command()
async def setrules_cmd(update, context):
    msg = update.effective_message
    text = msg.text.partition(" ")[2].strip() or (msg.reply_to_message.text if msg.reply_to_message else "")
    if not text:
        return await say(context.bot, update.effective_chat.id, "<code>/setrules নিয়মাবলী</code>")
    DB["rules"] = text
    save_db()
    await say(context.bot, update.effective_chat.id, "✅ Rules আপডেট হলো।")


@command(owner_only=False)
async def rules_cmd(update, context):
    await say(context.bot, update.effective_chat.id, f"📌 <b>Group Rules</b>\n{esc(DB['rules'])}", 180)


FLOOD: dict = defaultdict(lambda: deque(maxlen=6))
FORWARDS: dict = defaultdict(deque)
LAST_NOTICE: dict = {}
SPAM_REGEX = re.compile(r"air\s*drop|claim\b.{0,15}(\$|bonus|reward|usdt)|welcome\s+bonus|free\s+(usdt|crypto|money)|"
                        r"(binance|telegram).{0,20}(bonus|giveaway|reward)", re.IGNORECASE | re.DOTALL)


def once(key, seconds=30) -> bool:
    """একই ঘটনার জন্য বারবার নোটিশ/ওয়ার্নিং যেন না হয়।"""
    if time.time() - LAST_NOTICE.get(key, 0) < seconds:
        return False
    LAST_NOTICE[key] = time.time()
    return True


async def add_warning(bot, chat_id, user_id, mention, reason, mute_for=WARN_MUTE_SECONDS):
    key = f"{chat_id}:{user_id}"
    count = DB["warns"].get(key, 0) + 1
    DB["warns"][key] = count
    save_db()
    if count >= WARN_LIMIT:
        try:
            await bot.ban_chat_member(chat_id, user_id)
            text = f"🚫 {mention} {count}/{WARN_LIMIT} ওয়ার্নিং, তাই ব্যান।"
        except Exception as e:
            print(f"[BAN ERR] {e}")
            text = f"⚠️ {mention} ব্যান করা যায়নি, বটের permission দেখুন।"
    else:
        await mute(bot, chat_id, user_id, mute_for)
        text = f"⚠️ {mention} ওয়ার্নিং <b>{count}/{WARN_LIMIT}</b>\nকারণ: {reason}"
    await say(bot, chat_id, text, 30)




async def guard(update: Update, context):
    msg, user, chat, bot = update.edited_message or update.message, update.effective_user, update.effective_chat, context.bot
    if not msg or not user or not chat:
        return
    if chat.type == "private":
        return await private_input(update, context)
    if user.username:
        USERNAMES[user.username.lower()] = user.id
    if msg.sender_chat and msg.sender_chat.id == chat.id:
        return
    if msg.is_automatic_forward or await is_admin(bot, chat.id, user.id):
        return
    cfg, text, mention = DB["cfg"], msg.text or msg.caption or "", user.mention_html()

    async def remove(warning, ttl=12):
        await delete(bot, chat.id, msg.message_id)
        if warning:
            await say(bot, chat.id, warning, ttl)

    if cfg["locked"]:
        return await remove(None)
    markup = msg.reply_markup.inline_keyboard if msg.reply_markup else []
    buttons_text = " ".join(b.text for row in markup for b in row)
    has_url_button = any(b.url or b.login_url or b.web_app for row in markup for b in row)
    linked = bool(LINK_REGEX.search(text)) or any(
        e.type in ("url", "text_link") for e in list(msg.entities or []) + list(msg.caption_entities or []))
    if has_url_button or (SPAM_REGEX.search(f"{text} {buttons_text}") and (linked or msg.forward_origin or msg.via_bot)):
        await delete(bot, chat.id, msg.message_id)
        if once(("spam", chat.id, user.id)):
            await add_warning(bot, chat.id, user.id, mention, "স্প্যাম/বিজ্ঞাপন মেসেজ")
        return
    if cfg["forward"] and msg.forward_origin and not update.edited_message:
        await delete(bot, chat.id, msg.message_id)
        stamps = FORWARDS[(chat.id, user.id)]
        now = time.time()
        stamps.append(now)
        while now - stamps[0] > 30:
            stamps.popleft()
        if len(stamps) >= FORWARD_BURST:
            if once(("burst", chat.id, user.id)):
                await add_warning(bot, chat.id, user.id, mention, "একসাথে অনেক ফরোয়ার্ড", FORWARD_MUTE_SECONDS)
        elif once(("forward", chat.id, user.id)):
            ok = await mute(bot, chat.id, user.id, FORWARD_MUTE_SECONDS)
            await say(bot, chat.id, f"⛔ {mention} ফরোয়ার্ড মেসেজ নিষেধ!"
                      + (" ১০ মিনিট মিউট।" if ok else "") + "\nআবার করলে অ্যাডমিন সরাসরি ব্যান করে দিবে।", 60)
        return
    if cfg["flood"] and not update.edited_message:
        stamps = FLOOD[(chat.id, user.id)]
        stamps.append(time.time())
        if len(stamps) == 6 and stamps[-1] - stamps[0] < 8:
            stamps.clear()
            await mute(bot, chat.id, user.id, 300)
            return await remove(f"🌊 {mention} ফ্লাড করায় ৫ মিনিট মিউট।")
    if cfg["badword"] and any(r.search(text) for r in BAD_REGEXES):
        await mute(bot, chat.id, user.id, 600)
        return await remove(f"🔇 {mention} অশ্লীল ভাষার জন্য ১০ মিনিট মিউট।")
    entities = list(msg.entities or []) + list(msg.caption_entities or [])
    if cfg["links"] and (LINK_REGEX.search(text) or any(e.type in ("url", "text_link") for e in entities)):
        key = f"{chat.id}:{user.id}"
        count = DB["links"].get(key, 0) + 1
        DB["links"][key] = count
        save_db()
        if count >= 5:
            try:
                await bot.ban_chat_member(chat.id, user.id)
            except Exception as e:
                print(f"[BAN ERR] {e}")
            return await remove(f"🚫 {mention} ৫বার লিংক দেওয়ায় ব্যান।")
        if count == 2:
            await mute(bot, chat.id, user.id, 86400)
            return await remove(f"⚠️ {mention} ২য়বার লিংক, ২৪ ঘণ্টা মিউট।")
        return await remove(f"⚠️ {mention} লিংক নট এলাউড! ({count}/5)")
    if cfg["filters"]:
        reply = match_filter(text)
        if reply:
            return await remove(f"{mention}\n{esc(reply)}", FILTER_REPLY_SECONDS)


# ---------------- ওয়েলকাম ও সার্ভিস মেসেজ ----------------
WELCOMED: dict = {}


async def send_welcome(bot, chat_id, member):
    if not DB["cfg"]["welcome"] or member.id == bot.id:
        return
    if time.time() - WELCOMED.get((chat_id, member.id), 0) < 60:
        return  # দুই রকম আপডেট এলেও একবারই
    WELCOMED[(chat_id, member.id)] = time.time()
    print(f"[JOIN] {member.id}")
    text = (f"👑 <b>WELCOME TO {BRAND} COMMUNITY</b>\n{LINE}\n"
            f"👤 Name: {member.mention_html()}\n🆔 ID: <code>{member.id}</code>\n{LINE}")
    msg = None
    try:
        photos = await bot.get_user_profile_photos(member.id, limit=1)
        if photos.photos:
            msg = await bot.send_photo(chat_id, photos.photos[0][-1].file_id, caption=text, parse_mode="HTML")
    except Exception as e:
        print(f"[WELCOME PHOTO] {e}")
    if msg:
        expire(bot, chat_id, msg.message_id, WELCOME_SECONDS)
    else:  # ছবি না থাকলে শুধু লেখা
        await say(bot, chat_id, text, WELCOME_SECONDS)


async def member_update(update, context):
    """join লেখা না এলেও (বড় গ্রুপ, লিংক, approve) এটা কাজ করে।"""
    change = update.chat_member

    def inside(m):
        return m.status in ("member", "administrator", "creator") or (m.status == "restricted" and m.is_member)

    if not inside(change.old_chat_member) and inside(change.new_chat_member):
        await send_welcome(context.bot, change.chat.id, change.new_chat_member.user)


async def service(update, context):
    """joined / left / pinned ইত্যাদি লেখা মুছে দেয়।"""
    msg, chat, bot = update.effective_message, update.effective_chat, context.bot
    if DB["cfg"]["clean"]:
        await delete(bot, chat.id, msg.message_id)
    for member in msg.new_chat_members or []:
        await send_welcome(bot, chat.id, member)


# ---------------- অ্যাডমিন প্যানেল ----------------
TOGGLES = {"links": "🔗 লিংক", "forward": "↪️ ফরোয়ার্ড", "badword": "🤬 গালি",
           "filters": "🧩 অটো রিপ্লাই", "flood": "🌊 ফ্লাড", "welcome": "👋 ওয়েলকাম",
           "clean": "🧹 Join/Left মোছা"}


def panel():
    b, cfg = InlineKeyboardButton, DB["cfg"]
    btns = [b(f"{label} {'✅' if cfg[k] else '❌'}", callback_data=f"adm:t:{k}") for k, label in TOGGLES.items()]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows += [
        [b("🔓 গ্রুপ খুলুন" if cfg["locked"] else "🔒 গ্রুপ লক", callback_data="adm:lock")],
        [b("➕ অটো রিপ্লাই", callback_data="adm:addf"), b("🗑 অটো রিপ্লাই", callback_data="adm:listf")],
        [b("📌 Rules বদলান", callback_data="adm:rules"), b("♻️ ওয়ার্নিং রিসেট", callback_data="adm:reset")],
        [b("⏯", callback_data="adm:pause"), b("⏭", callback_data="adm:skip"), b("⏹", callback_data="adm:stop")],
        [b(f"🔁 Loop {'ON' if PLAYER.loop else 'OFF'}", callback_data="adm:loop"),
         b("📜 Queue", callback_data="adm:queue")],
    ]
    now = esc(PLAYER.current["title"][:80]) if PLAYER.current else "কিছু না"
    return (f"🛠 <b>{BRAND} Admin Panel</b>\n{LINE}\n▸ বাজছে: {now}\n▸ কিউ: {len(PLAYER.queue)}\n"
            f"▸ ফিল্টার: {len(DB['filters'])}"), InlineKeyboardMarkup(rows)


@command()
async def admin_cmd(update, context):
    context.user_data.pop("wait", None)
    text, markup = panel()
    await say(context.bot, update.effective_chat.id, text, 0, markup)


async def private_input(update, context):
    """প্যানেলের বাটন চাপার পর ইনবক্সে পাঠানো লেখা।"""
    text = (update.effective_message.text or "").strip()
    wait = context.user_data.get("wait")
    if not wait or not text or update.effective_user.id not in OWNER_IDS:
        return
    reply = update.effective_message.reply_text
    if wait == "phrase":
        context.user_data.update(wait="answer", phrase=text)
        return await reply("এবার অটো রিপ্লাইয়ের লেখাটা পাঠান।")
    if wait == "answer":
        add_filter(context.user_data.pop("phrase"), text)
        await reply("✅ অটো রিপ্লাই সেভ হলো।")
    else:
        DB["rules"] = text
        save_db()
        await reply("✅ Rules সেভ হলো।")
    context.user_data.pop("wait", None)


@command(owner_only=False)
async def start_cmd(update, context):
    text = f"👑 <b>{BRAND} Guard + Music</b>\n{LINE}\n🎵 /search গান\n📌 /rules"
    if is_owner_msg(update):
        text += ("\n\n<b>Owner</b>\n/admin\n/play /link /pick /add /pause /resume /skip /stop /loop /queue /clearq\n"
                 "/playlist save|add|play|list|del\n/warn /unwarn /warnings /mute /unmute /kick /ban /unban\n"
                 "/del /dlt /delete all (রিপ্লাই বা @username + কারণ)\n/filter /filters /delfilter\n/setrules /group on|off")
    await say(context.bot, update.effective_chat.id, text, 60)


async def answer(q, text=None, alert=False):
    try:
        await q.answer(text, show_alert=alert)
    except Exception as e:
        print(f"[ANSWER ERR] {e}")


async def buttons(update, context):
    q, bot = update.callback_query, context.bot
    if q.from_user.id not in OWNER_IDS and not await is_admin(bot, VC_CHAT_ID, q.from_user.id):
        return await answer(q, "⛔ Admin only", True)
    if not q.message:
        return await answer(q)
    chat_id, data = q.message.chat.id, q.data

    if data.startswith("pick:"):
        _, token, index = data.split(":")
        if token not in PICKS:
            await answer(q, "তালিকাটা পুরনো, আবার /pick দিন।", True)
            return await delete(bot, chat_id, q.message.message_id)
        track = PICKS.pop(token)[int(index)]
        await answer(q, "⏳ লোড হচ্ছে...")
        await delete(bot, chat_id, q.message.message_id)
        PLAYER.add(dict(track, by=q.from_user.first_name, chat=chat_id), now=True)  # সাথে সাথে বাজবে
        return await say(bot, chat_id, f"⏳ <b>{esc(track['title'])}</b> চালু হচ্ছে...", 8)

    area, action, *rest = data.split(":")
    owner_actions = ("t", "lock", "addf", "rules", "listf", "del", "reset")
    if action in owner_actions and q.from_user.id not in OWNER_IDS:
        return await answer(q, "⛔ Owner only", True)

    # আগে answer, তাহলে বাটনে লোডিং ঘুরবে না
    if action == "pause":
        await answer(q, "⏳")
        result = await PLAYER.toggle_pause()
        if result.startswith("❌"):
            await say(bot, chat_id, result, 8)
    elif action in ("skip", "stop", "replay"):
        worked = PLAYER.control(action)
        await answer(q, "✅ হয়ে গেছে" if worked else "এখন কিছু বাজছে না।")
        if action != "stop" or area == "adm":
            await asyncio.sleep(1)
    else:
        await answer(q, "✅")

    if action == "queue":
        return await say(bot, chat_id, PLAYER.queue_text(), 15)
    if action == "close":
        return await delete(bot, chat_id, q.message.message_id)
    if action == "loop":
        PLAYER.loop = not PLAYER.loop
    elif action == "t" and rest[0] in TOGGLES:
        DB["cfg"][rest[0]] = not DB["cfg"][rest[0]]
        save_db()
    elif action == "lock":
        if not await set_lock(bot, VC_CHAT_ID, not DB["cfg"]["locked"]):
            await say(bot, chat_id, "❌ permission চেক করুন।")
    elif action in ("addf", "rules"):
        if q.message.chat.type != "private":
            return await say(bot, chat_id, "বটের ইনবক্সে /admin দিয়ে এটা করুন।")
        context.user_data["wait"] = "phrase" if action == "addf" else "rules"
        prompt = "কোন শব্দ/বাক্যে কাজ করবে? (শেষে * দিলে ইনবক্সে-ও ধরবে)" if action == "addf" else "নতুন Rules পাঠান।"
        return await say(bot, chat_id, prompt, 0)
    elif action == "listf":
        rows = [[InlineKeyboardButton(f"❌ {k[:30]}", callback_data=f"adm:del:{i}")]
                for i, k in enumerate(DB["filters"])]
        return await say(bot, chat_id, "যেটা মুছবেন চাপুন:" if rows else "কোনো ফিল্টার নেই।", 30,
                         InlineKeyboardMarkup(rows))
    elif action == "del":
        keys = list(DB["filters"])
        if int(rest[0]) < len(keys):
            DB["filters"].pop(keys[int(rest[0])])
            save_db()
        return await delete(bot, chat_id, q.message.message_id)
    elif action == "reset":
        DB["warns"].clear()
        DB["links"].clear()
        save_db()
        await say(bot, chat_id, "♻️ সব ওয়ার্নিং রিসেট।", 5)

    text, markup = panel() if area == "adm" else (PLAYER.caption(), PLAYER.keyboard())
    try:
        if q.message.photo:
            await q.edit_message_caption(text, parse_mode="HTML", reply_markup=markup)
        else:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass  # লেখা না বদলালে বা মেসেজ মুছে গেলে Telegram error দেয়


async def on_error(update, context):
    if isinstance(context.error, Conflict):
        print("[CONFLICT] একই BOT_TOKEN দিয়ে আরেকটা বট চলছে! সেটা বন্ধ করুন।")
    else:
        print(f"[BOT ERR] {context.error!r}")


# ---------------- চালু ----------------
async def bot_spam(event):
    try:
        sender = await event.get_sender()
        if not getattr(sender, "bot", False) or sender.id == PLAYER.bot.id:
            return
        if await is_admin(PLAYER.bot, VC_CHAT_ID, sender.id):
            return
        rows = getattr(event.message.reply_markup, "rows", None) or []
        items = [b for row in rows for b in row.buttons]
        spam = SPAM_REGEX.search(" ".join([event.raw_text or ""] + [b.text for b in items]))
        if spam or any(getattr(b, "url", None) for b in items):
            await event.delete()
        if spam:
            await event.client.edit_permissions(VC_CHAT_ID, sender, view_messages=False)
    except Exception as e:
        print(f"[BOT SPAM ERR] {e!r}")


async def start_userbot(client, call):
    """মিউজিক অ্যাকাউন্ট আলাদা চালু হয়; এটা ব্যর্থ হলেও গার্ড চলতে থাকে।"""
    try:
        await asyncio.sleep(STARTUP_DELAY)
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError(SESSION_DEAD)
        await client.get_dialogs()  # group entity cache
        for kind in (events.NewMessage, events.MessageEdited):
            client.add_event_handler(bot_spam, kind(chats=VC_CHAT_ID))
        await call.start()
        PLAYER.ready = True
        spawn(watchdog(client))
        print("[OK] Music online")
        await PLAYER.run()
    except Exception as e:
        PLAYER.ready = False
        PLAYER.error = SESSION_DEAD if isinstance(e, AuthKeyDuplicatedError) else str(e)[:200]
        print(f"[USERBOT ERR] {e!r}")
        for owner in OWNER_IDS:
            await say(PLAYER.bot, owner, f"⚠️ মিউজিক বন্ধ: {esc(PLAYER.error)}", 0)


async def health_server():
    app = web.Application()

    async def ok(_):
        return web.Response(text="OK")

    app.router.add_get("/", ok)
    app.router.add_get("/health", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()


def polling_error(error):
    if isinstance(error, Conflict):
        print("[CONFLICT] একই BOT_TOKEN দিয়ে আরেকটা বট চলছে (ডিপ্লয়ের সময় ১-২ মিনিট স্বাভাবিক)।")
    else:
        print(f"[POLL ERR] {error!r}")


def build_app() -> Application:
    # concurrent_updates: গান নামানোর সময়ও গার্ড থেমে থাকবে না
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(MessageHandler(filters.StatusUpdate.ALL, service))
    app.add_handler(ChatMemberHandler(member_update, ChatMemberHandler.CHAT_MEMBER))
    commands = {
        "start": start_cmd, "admin": admin_cmd, "play": play_cmd, "link": link_cmd, "add": add_cmd,
        "pick": pick_cmd, "search": search_cmd, "queue": queue_cmd, "playlist": playlist_cmd,
        "group": group_cmd, "filter": filter_cmd, "delfilter": delfilter_cmd, "filters": filters_cmd,
        "setrules": setrules_cmd, "rules": rules_cmd,
        ("del", "dlt", "delet", "delete", "deleteall"): delete_cmd,
        ("pause", "resume", "skip", "stop", "loop", "clearq"): music_cmd,
        ("warn", "warns", "warnings", "unwarn", "mute", "unmute", "kick", "ban", "unban"): mod_cmd,
    }
    for name, handler in commands.items():
        app.add_handler(CommandHandler(name, handler, filters=filters.UpdateType.MESSAGE))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(~filters.COMMAND & ~filters.StatusUpdate.ALL, guard))
    # অচেনা /command দিয়ে গার্ড ফাঁকি দেওয়া বন্ধ
    app.add_handler(MessageHandler(filters.COMMAND, guard))
    app.add_error_handler(on_error)
    return app


async def main():
    global PLAYER
    await health_server()
    shutil.rmtree(AUDIO_DIR, ignore_errors=True)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    prepare_cookies()

    PLAYER = Player()
    app = build_app()
    PLAYER.bot = app.bot

    client = TelegramClient(StringSession(re.sub(r"\s+", "", USER_SESSION)), API_ID, API_HASH,
                            connection_retries=10, retry_delay=3, auto_reconnect=True)
    call = PyTgCalls(client)
    PLAYER.call, PLAYER.client = call, client

    @call.on_update()
    async def on_call_update(_, update):
        # শুধু গান শেষ হলেই পরেরটা; আগের গানের দেরিতে আসা সিগন্যাল বাদ
        if type(update).__name__ == "StreamEnded" and update.chat_id == VC_CHAT_ID:
            if PLAYER.elapsed >= 3:
                PLAYER.done.set()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async with app:
        # allowed_updates না দিলে বাটনের আপডেট বাদ পড়তে পারে
        await app.updater.start_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES,
                                        error_callback=polling_error)
        await app.start()
        print("[OK] Guard online")
        userbot = spawn(start_userbot(client, call))
        try:
            await stop.wait()  # Render SIGTERM দিলে ঠিকভাবে বন্ধ হবে
        finally:
            userbot.cancel()
            await client.disconnect()
            await app.updater.stop()
            await app.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
