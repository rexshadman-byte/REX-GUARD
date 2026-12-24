import asyncio
import base64
import glob
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

from aiohttp import web
from pytgcalls import PyTgCalls
from pytgcalls.types import MediaStream
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telethon import TelegramClient
from telethon.sessions import StringSession

BASE_DIR = Path(__file__).resolve().parent
VC_QUEUE_FILE = BASE_DIR / "vc_queue.json"
VC_STATE_FILE = BASE_DIR / "vc_state.json"
PLAYLISTS_FILE = BASE_DIR / "playlists.json"
WARN_FILE = BASE_DIR / "link_warnings.json"
MOD_FILE = BASE_DIR / "mod_warnings.json"
RULES_FILE = BASE_DIR / "rules.json"
GROUP_STATE_FILE = BASE_DIR / "group_state.json"
SESSION_FILE = BASE_DIR / "assistant_session.txt"
AUDIO_DIR = BASE_DIR / "downloads"
COOKIES_FILE = BASE_DIR / "cookies.txt"

AUDIO_DIR.mkdir(exist_ok=True)

# === Environment / Fallback Configuration ===
BOT_TOKEN = os.getenv("BOT_TOKEN", "9028182424:AAH8L2DGtKVYOlUvpYFjfcoz8H2uZQQGFYc")
VC_CHAT_ID = int(os.getenv("VC_CHAT_ID", "-1004344483261"))
OWNER_IDS = {8574277447, 8889897444}

API_ID = int(os.getenv("API_ID", "34686898"))
API_HASH = os.getenv("API_HASH", "0388fdee383544ee20ccdac8d736b8a2")
DEFAULT_USER_SESSION = os.getenv(
    "USER_SESSION",
    "1BVtsOL0BuzNgBoKoetY3CDDyGyOV5Crt5ORMQhJbO6lvrgr1Aqr-GiYAM3bYv34y__Mu88Xzt3HcZYFDDePoB8-ntk2RlfTMORd40Pv0Cd0gpoD6iASfRnsJSkWMb6RAoGlv8rn0cE_pnuIfTfbojffCj6-qimFFMcCo6RqZHcvhd9Q8v91drQUEg-wbbGBmz_2I-Xhxdu2__0UV5hPFeY_5FCXVzhiluT7ETiwntF-PxA5tL31F7lNgASmx3qliR8ZclPe9v8KvNP9btGtOutBMYX2hFlbR9h1SdDKQY6FokEJ83W0zJ4g3zRK_kKXa2s0SrzTmq-1vgKt_2IW7TG7HO_0QP-s=",
)

SEARCH_PICK_CACHE: dict[str, dict] = {}
FILE_IO_LOCK = asyncio.Lock()
BOT_APP_REF: Application | None = None

LINK_REGEX = re.compile(
    r"(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|joinchat/\S+|\+[A-Za-z0-9_-]{8,})",
    re.IGNORECASE,
)
DURATION_REGEX = re.compile(r"^(\d+)([smhd])$", re.IGNORECASE)

PROFANITY_PATTERNS = [
    r"\bporn\b", r"\bxxx\b", r"\bnsfw\b", r"\bsex\b", r"\bnude\b", r"\bnudes\b",
    r"\bfuck\w*\b", r"\bshit\w*\b", r"\bbitch\w*\b", r"\basshole\b", r"\bdick\b",
    r"\bpussy\b", r"\bcock\b", r"\bwhore\b", r"\bslut\b", r"\bbastard\b",
    r"চোদা\w*", r"চুদি\w*", r"মাগি\w*", r"খানকি\w*", r"বাল\b", r"ভোদা\w*",
    r"নুনু\w*", r"পর্ন\w*", r"সেক্স\w*", r"harami\w*", r"madarchod\w*", r"bhosd\w*",
]
PROFANITY_REGEX = re.compile("|".join(PROFANITY_PATTERNS), re.IGNORECASE)

DEFAULT_RULES_TEXT = (
    "👑 REX SHADMAN • Rules: No links/forwards; no NSFW/abuse (10m mute→ban); respect VC & owner."
)


def load_cookies_from_env() -> None:
    b64_val = os.getenv("YTDLP_COOKIES_B64", "").strip()
    if not b64_val:
        return
    try:
        raw = base64.b64decode(b64_val)
        if raw:
            COOKIES_FILE.write_bytes(raw)
            print(f"[OK] Wrote cookies.txt from YTDLP_COOKIES_B64 ({len(raw)} bytes)")
    except Exception as e:
        print(f"[WARN] YTDLP_COOKIES_B64 decode failed: {e}")


async def start_health_server() -> web.AppRunner:
    async def health(_request):
        return web.Response(text="OK - REX Bot Alive")

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)

    runner = web.AppRunner(web_app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"[OK] HTTP health server listening on 0.0.0.0:{port}")
    return runner


def ensure_ffmpeg_in_path() -> str | None:
    patterns = [
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg*\*\bin"),
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\*FFmpeg*\*\bin"),
        r"C:\ffmpeg\bin",
        r"C:\Program Files\ffmpeg\bin",
        "/usr/bin",
        "/usr/local/bin",
    ]
    for pattern in patterns:
        for folder in glob.glob(pattern):
            if os.path.isfile(os.path.join(folder, "ffprobe.exe")) or os.path.isfile(
                os.path.join(folder, "ffprobe")
            ):
                cur = os.environ.get("PATH", "")
                if folder.lower() not in cur.lower():
                    os.environ["PATH"] = folder + os.pathsep + cur
                return folder
    return None


def cleanup_downloads_dir(keep_paths: set[str] | None = None) -> None:
    keep = {str(Path(p).resolve()) for p in (keep_paths or set()) if p}
    for f in AUDIO_DIR.iterdir():
        if not f.is_file():
            continue
        if str(f.resolve()) in keep:
            continue
        try:
            f.unlink(missing_ok=True)
        except Exception as e:
            print(f"[CLEANUP WARN] {f.name}: {e}")


def cleanup_track_files(item: dict | None) -> None:
    if not item:
        return
    for key in ("audio_path", "thumb_path"):
        p = item.get(key)
        if p:
            try:
                Path(p).unlink(missing_ok=True)
            except Exception as e:
                print(f"[TRACK CLEANUP WARN] {p}: {e}")


def resolve_user_session() -> str:
    env_raw = re.sub(r"\s+", "", (DEFAULT_USER_SESSION or "").strip())
    if env_raw:
        StringSession(env_raw)
        print(f"[OK] Loaded USER session (len={len(env_raw)})")
        return env_raw

    if SESSION_FILE.exists():
        raw = re.sub(r"\s+", "", SESSION_FILE.read_text(encoding="utf-8").strip())
        if raw:
            StringSession(raw)
            print(f"[OK] Loaded USER session from assistant_session.txt (len={len(raw)})")
            return raw

    raise RuntimeError("USER_SESSION env বা assistant_session.txt পাওয়া যায়নি!")


def is_owner(user_id: int | None) -> bool:
    return user_id is not None and user_id in OWNER_IDS


def read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def is_group_locked(chat_id: int) -> bool:
    data = read_json(GROUP_STATE_FILE, {})
    return bool(data.get(str(chat_id), False)) if isinstance(data, dict) else False


def set_group_locked(chat_id: int, locked: bool) -> None:
    data = read_json(GROUP_STATE_FILE, {})
    if not isinstance(data, dict):
        data = {}
    data[str(chat_id)] = bool(locked)
    write_json(GROUP_STATE_FILE, data)


def get_rules_text(chat_id: int) -> str:
    data = read_json(RULES_FILE, {})
    if isinstance(data, dict):
        val = data.get(str(chat_id))
        if isinstance(val, str) and val.strip():
            return val.strip()
    return DEFAULT_RULES_TEXT


def set_rules_text(chat_id: int, text: str) -> None:
    data = read_json(RULES_FILE, {})
    if not isinstance(data, dict):
        data = {}
    data[str(chat_id)] = text.strip()
    write_json(RULES_FILE, data)


def parse_duration_arg(token: str | None, default_seconds: int = 86400) -> tuple[int, str]:
    if not token:
        return default_seconds, "24h"
    m = DURATION_REGEX.match(token.strip())
    if not m:
        return default_seconds, "24h"
    val = int(m.group(1))
    unit = m.group(2).lower()
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return max(30, val * mult), f"{val}{unit}"


async def resolve_target_user(update: Update, context: ContextTypes.DEFAULT_TYPE, arg_index: int = 0):
    msg = update.effective_message
    if msg and msg.reply_to_message and msg.reply_to_message.from_user:
        return msg.reply_to_message.from_user, None
    args = context.args or []
    if arg_index < len(args):
        target = args[arg_index].strip()
        if target.lstrip("-").isdigit():
            uid = int(target)
            try:
                member = await context.bot.get_chat_member(update.effective_chat.id, uid)
                return member.user, None
            except Exception:
                return None, uid
        if target.startswith("@"):
            try:
                chat = await context.bot.get_chat(target)
                return chat, None
            except Exception:
                return None, target
    return None, None


def get_vc_state() -> dict:
    state = read_json(
        VC_STATE_FILE,
        {
            "enabled": True,
            "paused": False,
            "stop_requested": False,
            "skip_requested": False,
            "replay_requested": False,
            "loop_mode": False,
            "current_track": None,
            "banner_chat_id": None,
            "banner_message_id": None,
        },
    )
    for k, v in (
        ("enabled", True),
        ("paused", False),
        ("stop_requested", False),
        ("skip_requested", False),
        ("replay_requested", False),
        ("loop_mode", False),
        ("current_track", None),
        ("banner_chat_id", None),
        ("banner_message_id", None),
    ):
        state.setdefault(k, v)
    return state


def get_playlists() -> dict:
    data = read_json(PLAYLISTS_FILE, {})
    return data if isinstance(data, dict) else {}


def save_playlists(data: dict) -> None:
    write_json(PLAYLISTS_FILE, data)


def format_duration(seconds: int | float | None) -> str:
    sec = int(seconds or 0)
    m, s = divmod(max(0, sec), 60)
    return f"{m:02d}:{s:02d}"


def build_progress_bar(elapsed: int, total: int, length: int = 11) -> str:
    if total <= 0:
        return "00:00 --●--------- 00:00"
    pos = min(int(min(max(elapsed / total, 0.0), 1.0) * (length - 1)), length - 1)
    bar = "".join("●" if i == pos else "-" for i in range(length))
    return f"{format_duration(elapsed)} -{bar}- {format_duration(total)}"


def admin_keyboard(state: dict) -> InlineKeyboardMarkup:
    vc_lbl = "VC: ON ✅" if state.get("enabled", True) else "VC: OFF ⛔"
    lock_lbl = "Loop Queue: ON 🔁" if state.get("loop_mode", False) else "Loop Queue: OFF"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(vc_lbl, callback_data="adm:toggle_vc"),
            InlineKeyboardButton("⏹ Stop VC", callback_data="adm:stop"),
        ],
        [
            InlineKeyboardButton(lock_lbl, callback_data="adm:toggle_loop"),
            InlineKeyboardButton("🗑 Clear Queue", callback_data="adm:clear"),
        ],
        [InlineKeyboardButton("📊 Status", callback_data="adm:open")],
    ])


def format_admin_text(state: dict) -> str:
    queue = read_json(VC_QUEUE_FILE, [])
    pending = sum(1 for x in queue if x.get("status") == "pending")
    playing = sum(1 for x in queue if x.get("status") == "playing")
    errors = sum(1 for x in queue if x.get("status") == "error")
    playlists = get_playlists()
    return (
        "🛠 *Owner Admin Panel*\n"
        "• Engine: `LIVE VC ✅`\n"
        f"• VC State: `{'ON' if state.get('enabled') else 'OFF'}`\n"
        f"• Loop Queue: `{'ON' if state.get('loop_mode') else 'OFF'}`\n"
        f"• Pending: `{pending}` | Playing: `{playing}` | Errors: `{errors}`\n"
        f"• Playlists: `{len(playlists)}`"
    )


def player_keyboard(track: dict, state: dict) -> InlineKeyboardMarkup:
    tid = track.get("id", "cur")
    paused = state.get("paused", False)
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("▷" if paused else "❚❚", callback_data=f"vc:toggle_pause:{tid}"),
            InlineKeyboardButton("↻", callback_data=f"vc:replay:{tid}"),
            InlineKeyboardButton("⏭ Next", callback_data=f"vc:skip:{tid}"),
            InlineKeyboardButton("⏹", callback_data=f"vc:stop:{tid}"),
        ],
        [
            InlineKeyboardButton(
                build_progress_bar(int(track.get("elapsed", 0)), int(track.get("duration", 0))),
                callback_data=f"vc:refresh:{tid}",
            )
        ],
        [
            InlineKeyboardButton("📜 Queue", callback_data="vc:queue_view"),
            InlineKeyboardButton("CLOSE", callback_data=f"vc:close:{tid}"),
        ],
    ])


def format_banner_caption(track: dict, state: dict) -> str:
    status = "⏸ PAUSED" if state.get("paused") else "⟳ STARTED STREAMING"
    note = track.get("note", "")
    extra = f"\n▸ ⚠️ {note}" if note else ""
    queue = read_json(VC_QUEUE_FILE, [])
    pending = sum(1 for x in queue if x.get("status") == "pending")
    return (
        f"{status} |\n\n"
        f"▸ Title : {track.get('title', 'Unknown Track')}\n"
        f"▸ Duration : {format_duration(track.get('duration', 0))}\n"
        f"▸ Requested by : {track.get('requested_by', 'REX')}\n"
        f"▸ Next in Queue : {pending}{extra}"
    )


async def delete_msg_safe(bot, chat_id: int | None, message_id: int | None) -> None:
    if not chat_id or not message_id:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def auto_delete_temp_message(bot, chat_id: int, message_id: int, delay: float = 4.0) -> None:
    await asyncio.sleep(delay)
    await delete_msg_safe(bot, chat_id, message_id)


async def send_notice_safe(bot, chat_id: int, text: str, delay: float = 12.0) -> None:
    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        if delay > 0:
            asyncio.create_task(auto_delete_temp_message(bot, chat_id, sent.message_id, delay))
    except Exception as e:
        print(f"[NOTICE ERR] {e}")


async def send_welcome_and_rules(bot, chat_id: int, user) -> None:
    mention = user.mention_html()
    caption = (
        "<b>WELCOME TO REX SHADMAN API COMMUNITY CHAT</b>\n\n"
        f"▸ Name : {mention}\n"
        f"▸ User ID : <code>{user.id}</code>\n\n"
        "<i>(এই ওয়েলকাম কার্ড ২০ মিনিট পর অটো চলে যাবে)</i>"
    )
    welcome_msg = None
    try:
        photos = await bot.get_user_profile_photos(user.id, limit=1)
        if photos and photos.total_count > 0:
            file_id = photos.photos[0][-1].file_id
            welcome_msg = await bot.send_photo(chat_id=chat_id, photo=file_id, caption=caption, parse_mode="HTML")
        else:
            welcome_msg = await bot.send_message(
                chat_id=chat_id, text=caption, parse_mode="HTML", disable_web_page_preview=True
            )
    except Exception as e:
        print(f"[WELCOME PHOTO FALLBACK] {e}")
        try:
            welcome_msg = await bot.send_message(
                chat_id=chat_id, text=caption, parse_mode="HTML", disable_web_page_preview=True
            )
        except Exception as e2:
            print(f"[WELCOME SEND ERR] {e2}")

    rules_text = get_rules_text(chat_id)
    rules_msg = None
    try:
        rules_msg = await bot.send_message(
            chat_id=chat_id,
            text=(
                f"📌 {mention} এর জন্য <b>Group Rules</b>:\n"
                f"{rules_text}\n\n"
                "<i>(রুলস ৩ মিনিট পর অটো চলে যাবে)</i>"
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as e:
        print(f"[RULES SEND ERR] {e}")

    print(f"[WELCOME] Sent to user={user.id} in chat={chat_id} (welcome_id={getattr(welcome_msg, 'message_id', None)})")
    if welcome_msg:
        asyncio.create_task(auto_delete_temp_message(bot, chat_id, welcome_msg.message_id, 1200.0))
    if rules_msg:
        asyncio.create_task(auto_delete_temp_message(bot, chat_id, rules_msg.message_id, 180.0))


async def upsert_banner_card(bot, chat_id: int, track: dict, state: dict, replace_old: bool = True) -> None:
    caption = format_banner_caption(track, state)
    markup = player_keyboard(track, state)

    if replace_old:
        old_chat = state.get("banner_chat_id")
        old_mid = state.get("banner_message_id")
        if old_chat and old_mid:
            await delete_msg_safe(bot, old_chat, old_mid)

    thumb = track.get("thumb_path")
    sent = None
    if thumb and Path(thumb).exists():
        with open(thumb, "rb") as photo:
            sent = await bot.send_photo(chat_id=chat_id, photo=photo, caption=caption, reply_markup=markup)
    else:
        sent = await bot.send_message(chat_id=chat_id, text=caption, reply_markup=markup)

    async with FILE_IO_LOCK:
        st = get_vc_state()
        st["banner_chat_id"] = chat_id
        st["banner_message_id"] = sent.message_id
        st["current_track"] = track
        write_json(VC_STATE_FILE, st)


def _yt_base_args() -> list[str]:
    args = ["yt-dlp", "--no-playlist"]
    if COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0:
        args += ["--cookies", str(COOKIES_FILE)]
    return args


def search_top_results(query: str, limit: int = 5) -> list[dict]:
    cmds = [
        _yt_base_args() + ["--flat-playlist", "--dump-single-json", f"ytsearch{limit}:{query}"],
        _yt_base_args()
        + ["--extractor-args", "youtube:player_client=android,web_safari", "--flat-playlist", "--dump-single-json", f"ytsearch{limit}:{query}"],
    ]
    for cmd in cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except Exception:
            continue
        if proc.returncode == 0 and proc.stdout:
            try:
                data = json.loads(proc.stdout)
                entries = data.get("entries") or []
                results = []
                for e in entries[:limit]:
                    if not isinstance(e, dict):
                        continue
                    vid = e.get("id") or ""
                    url = e.get("webpage_url") or e.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else "")
                    results.append({
                        "id": vid or str(uuid.uuid4())[:8],
                        "title": e.get("title") or query,
                        "duration": int(e.get("duration") or 0),
                        "url": url,
                    })
                if results:
                    return results
            except Exception:
                pass
    return []


def fetch_track_meta_and_audio(query_or_url: str) -> tuple[dict | None, str]:
    cleanup_downloads_dir()
    out_tmpl = str(AUDIO_DIR / "%(id)s.%(ext)s")
    target = query_or_url if query_or_url.startswith(("http://", "https://")) else f"ytsearch1:{query_or_url}"

    cmds = [
        _yt_base_args() + ["-x", "--audio-format", "mp3", "--write-thumbnail", "--convert-thumbnails", "jpg", "--print-json", "-o", out_tmpl, target],
        _yt_base_args()
        + ["--extractor-args", "youtube:player_client=android,web_safari", "-x", "--audio-format", "mp3", "--write-thumbnail", "--convert-thumbnails", "jpg", "--print-json", "-o", out_tmpl, target],
    ]

    last_err = "Download failed"
    for cmd in cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        except Exception as exc:
            last_err = str(exc)
            continue

        if proc.returncode == 0:
            info = None
            for line in reversed((proc.stdout or "").splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        info = json.loads(line)
                        break
                    except Exception:
                        pass

            vid_id = (info or {}).get("id", str(int(time.time())))
            audio_path = AUDIO_DIR / f"{vid_id}.mp3"
            if not audio_path.exists():
                mp3s = sorted(AUDIO_DIR.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
                if mp3s:
                    audio_path = mp3s[0]

            thumb_path = AUDIO_DIR / f"{vid_id}.jpg"
            if audio_path.exists():
                return {
                    "id": vid_id,
                    "title": (info or {}).get("title") or query_or_url,
                    "duration": int((info or {}).get("duration") or 0),
                    "url": (info or {}).get("webpage_url") or (query_or_url if query_or_url.startswith("http") else ""),
                    "audio_path": str(audio_path),
                    "thumb_path": str(thumb_path) if thumb_path.exists() else None,
                    "elapsed": 0,
                }, "OK"

        last_err = (proc.stderr or proc.stdout or "HTTP 403").strip()[-220:]

    return None, last_err


async def enqueue_track(
    meta: dict,
    req_name: str,
    banner_chat_id: int,
    override_now: bool = False,
    as_next: bool = False,
    set_current_if_idle: bool = False,
) -> int:
    async with FILE_IO_LOCK:
        meta["requested_by"] = req_name
        queue = read_json(VC_QUEUE_FILE, [])
        entry = {
            "qid": uuid.uuid4().hex[:8],
            "chat_id": VC_CHAT_ID,
            "banner_chat_id": banner_chat_id,
            "id": meta["id"],
            "title": meta["title"],
            "url": meta.get("url", ""),
            "duration": meta.get("duration", 0),
            "requested_by": req_name,
            "audio_path": meta.get("audio_path"),
            "thumb_path": meta.get("thumb_path"),
            "status": "pending",
        }

        state = get_vc_state()
        if override_now:
            for x in queue:
                if x.get("status") in ("pending", "playing"):
                    x["status"] = "replaced"
            queue.append(entry)
            state["skip_requested"] = True
            state["paused"] = False
            state["stop_requested"] = False
            state["enabled"] = True
            state["current_track"] = meta
            pos = 1
        elif as_next:
            first_pending = next((i for i, x in enumerate(queue) if x.get("status") == "pending"), len(queue))
            queue.insert(first_pending, entry)
            pos = 1
        else:
            queue.append(entry)
            pos = sum(1 for x in queue if x.get("status") == "pending")

        write_json(VC_QUEUE_FILE, queue[-300:])
        state["enabled"] = True
        state["stop_requested"] = False
        state["banner_chat_id"] = banner_chat_id
        if set_current_if_idle or not state.get("current_track"):
            state["paused"] = False
            state["current_track"] = meta
        write_json(VC_STATE_FILE, state)
        return pos


async def group_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    msg = update.effective_message
    await delete_msg_safe(context.bot, chat.id, msg.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return

    args = context.args or []
    action = args[0].lower() if args else ""
    if action not in ("on", "off"):
        await send_notice_safe(context.bot, chat.id, "ব্যবহার: <code>/group off</code> বা <code>/group on</code>", delay=8.0)
        return

    if action == "off":
        perms = ChatPermissions(can_send_messages=False)
        try:
            await context.bot.set_chat_permissions(chat_id=chat.id, permissions=perms)
            set_group_locked(chat.id, True)
            await send_notice_safe(
                context.bot,
                chat.id,
                "🔒 <b>Group Locked!</b> এখন গ্রুপে মেসেজ পাঠানো বন্ধ। Owner <code>/group on</code> দিলে আবার চালু হবে।",
                delay=0,
            )
        except Exception as e:
            print(f"[GROUP OFF ERR] {e}")
            await send_notice_safe(context.bot, chat.id, "❌ গ্রুপ লক করা যায়নি (বটের Admin permission চেক করুন)।", delay=10.0)
    else:
        perms = ChatPermissions(
            can_send_messages=True,
            can_send_audios=True,
            can_send_documents=True,
            can_send_photos=True,
            can_send_videos=True,
            can_send_video_notes=True,
            can_send_voice_notes=True,
            can_send_polls=True,
            can_send_other_messages=True,
            can_add_web_page_previews=True,
        )
        try:
            await context.bot.set_chat_permissions(chat_id=chat.id, permissions=perms)
            set_group_locked(chat.id, False)
            await send_notice_safe(context.bot, chat.id, "🔓 <b>Group Unlocked!</b> আবার মেসেজ পাঠানো চালু হয়েছে।", delay=12.0)
        except Exception as e:
            print(f"[GROUP ON ERR] {e}")
            await send_notice_safe(context.bot, chat.id, "❌ গ্রুপ আনলক করা যায়নি (বটের Admin permission চেক করুন)।", delay=10.0)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await delete_msg_safe(context.bot, update.effective_chat.id, update.message.message_id)
    user = update.effective_user
    rows = [[InlineKeyboardButton("🎧 Search & Listen", callback_data="usr:help")]]
    if is_owner(user.id if user else None):
        rows.append([InlineKeyboardButton("🛠 Owner Admin Panel", callback_data="adm:open")])
    sent = await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=(
            "কমান্ডসমূহ:\n"
            "• `/play <গান>` — আগেরটা অফ করে সাথে সাথে VC-তে প্লে\n"
            "• `/pick <গান>` — প্রথম ৫টা থেকে বেছে VC-তে প্লে\n"
            "• `/add <গান>` — কিউতে গান যোগ\n"
            "• `/queue` — কিউ দেখুন\n"
            "• `/playlist save|add|play|list|del`\n"
            "• `/setrules <নিয়ম>`, `/rules`\n"
            "• `/group off`, `/group on`\n"
            "• `/ban`, `/unban`, `/mute [time]`, `/unmute`, `/warn`, `/warnings`"
        ),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    asyncio.create_task(auto_delete_temp_message(context.bot, update.effective_chat.id, sent.message_id, 12.0))


async def setrules_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    msg = update.effective_message
    await delete_msg_safe(context.bot, chat_id, msg.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return

    text = " ".join(context.args).strip()
    if not text and msg.reply_to_message:
        text = (msg.reply_to_message.text or msg.reply_to_message.caption or "").strip()
    if not text:
        await send_notice_safe(context.bot, chat_id, "ব্যবহার: <code>/setrules নিয়মাবলী...</code>", delay=8.0)
        return

    set_rules_text(chat_id, text)
    await send_notice_safe(context.bot, chat_id, "✅ Group Rules আপডেট করা হয়েছে!", delay=8.0)


async def rules_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await delete_msg_safe(context.bot, chat_id, update.message.message_id)
    rules_text = get_rules_text(chat_id)
    await send_notice_safe(
        context.bot,
        chat_id,
        f"📌 <b>Group Rules</b>\n{rules_text}\n\n<i>(৩ মিনিট পর অটো চলে যাবে)</i>",
        delay=180.0,
    )


async def new_members_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or not msg.new_chat_members:
        return
    for member in msg.new_chat_members:
        if member.is_bot:
            continue
        await send_welcome_and_rules(context.bot, chat.id, member)


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await delete_msg_safe(context.bot, update.effective_chat.id, update.message.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return
    state = get_vc_state()
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=format_admin_text(state),
        parse_mode="Markdown",
        reply_markup=admin_keyboard(state),
    )


async def ban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    await delete_msg_safe(context.bot, chat.id, update.message.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return
    target_user, raw = await resolve_target_user(update, context, 0)
    uid = target_user.id if target_user else (raw if isinstance(raw, int) else None)
    if not uid or is_owner(uid):
        return
    try:
        await context.bot.ban_chat_member(chat_id=chat.id, user_id=uid)
        name = target_user.mention_html() if target_user else f"<code>{uid}</code>"
        await send_notice_safe(context.bot, chat.id, f"🚫 {name} গ্রুপ থেকে ব্যান করা হয়েছে।", delay=8.0)
    except Exception as e:
        print(f"[BAN CMD ERR] {e}")


async def unban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    await delete_msg_safe(context.bot, chat.id, update.message.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return
    target_user, raw = await resolve_target_user(update, context, 0)
    uid = target_user.id if target_user else (raw if isinstance(raw, int) else None)
    if not uid:
        return
    try:
        await context.bot.unban_chat_member(chat_id=chat.id, user_id=uid, only_if_banned=True)
        name = target_user.mention_html() if target_user else f"<code>{uid}</code>"
        await send_notice_safe(context.bot, chat.id, f"✅ {name} আনব্যান করা হয়েছে।", delay=8.0)
    except Exception as e:
        print(f"[UNBAN CMD ERR] {e}")


async def mute_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    await delete_msg_safe(context.bot, chat.id, update.message.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return

    msg = update.effective_message
    has_reply = bool(msg and msg.reply_to_message and msg.reply_to_message.from_user)
    target_user, raw = await resolve_target_user(update, context, 0)
    dur_token = (context.args or [None])[0] if has_reply else ((context.args or [None, None])[1] if len(context.args or []) > 1 else None)
    seconds, label = parse_duration_arg(dur_token, default_seconds=86400)

    uid = target_user.id if target_user else (raw if isinstance(raw, int) else None)
    if not uid or is_owner(uid):
        return
    try:
        perms = ChatPermissions(can_send_messages=False)
        await context.bot.restrict_chat_member(
            chat_id=chat.id,
            user_id=uid,
            permissions=perms,
            until_date=int(time.time()) + seconds,
        )
        name = target_user.mention_html() if target_user else f"<code>{uid}</code>"
        await send_notice_safe(context.bot, chat.id, f"🔇 {name} <b>{label}</b> সময়ের জন্য মিউট করা হয়েছে।", delay=8.0)
    except Exception as e:
        print(f"[MUTE CMD ERR] {e}")


async def unmute_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    await delete_msg_safe(context.bot, chat.id, update.message.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return
    target_user, raw = await resolve_target_user(update, context, 0)
    uid = target_user.id if target_user else (raw if isinstance(raw, int) else None)
    if not uid:
        return
    try:
        perms = ChatPermissions(
            can_send_messages=True,
            can_send_audios=True,
            can_send_documents=True,
            can_send_photos=True,
            can_send_videos=True,
            can_send_video_notes=True,
            can_send_voice_notes=True,
            can_send_polls=True,
            can_send_other_messages=True,
            can_add_web_page_previews=True,
        )
        await context.bot.restrict_chat_member(chat_id=chat.id, user_id=uid, permissions=perms)
        name = target_user.mention_html() if target_user else f"<code>{uid}</code>"
        await send_notice_safe(context.bot, chat.id, f"🔊 {name} আনমিউট করা হয়েছে।", delay=8.0)
    except Exception as e:
        print(f"[UNMUTE CMD ERR] {e}")


async def warn_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    msg = update.effective_message
    await delete_msg_safe(context.bot, chat.id, msg.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return

    reply_msg = msg.reply_to_message if msg else None
    target_user, raw = await resolve_target_user(update, context, 0)
    uid = target_user.id if target_user else (raw if isinstance(raw, int) else None)
    if not uid or is_owner(uid):
        return

    if reply_msg:
        await delete_msg_safe(context.bot, chat.id, reply_msg.message_id)

    async with FILE_IO_LOCK:
        mods = read_json(MOD_FILE, {})
        key = f"{chat.id}:{uid}"
        count = int(mods.get(key, 0)) + 1
        mods[key] = count
        write_json(MOD_FILE, mods)

    name = target_user.mention_html() if target_user else f"<code>{uid}</code>"
    if count >= 3:
        try:
            await context.bot.ban_chat_member(chat_id=chat.id, user_id=uid)
            await send_notice_safe(context.bot, chat.id, f"🚫 {name} ৩/৩ ওয়ার্নিং পূর্ণ হওয়ায় অটো ব্যান করা হয়েছে।", delay=12.0)
        except Exception as e:
            print(f"[WARN BAN ERR] {e}")
    else:
        await send_notice_safe(
            context.bot,
            chat.id,
            f"⚠️ {name} ওয়ার্নিং পেয়েছেন (<b>{count}/3</b>)! এভাবে চললে অ্যাডমিন ব্যান করে দিবে।",
            delay=12.0,
        )


async def warnings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    msg = update.effective_message
    await delete_msg_safe(context.bot, chat.id, msg.message_id)

    target_user, raw = await resolve_target_user(update, context, 0)
    if target_user:
        uid = target_user.id
        name = target_user.mention_html()
    elif isinstance(raw, int):
        uid = raw
        name = f"<code>{uid}</code>"
    else:
        uid = update.effective_user.id
        name = update.effective_user.mention_html()

    mods = read_json(MOD_FILE, {})
    links = read_json(WARN_FILE, {})
    key = f"{chat.id}:{uid}"
    m_cnt = int(mods.get(key, 0))
    l_cnt = int(links.get(key, 0))

    await send_notice_safe(
        context.bot,
        chat.id,
        f"📊 {name} এর স্ট্যাটাস:\n• Warnings: <b>{m_cnt}/3</b>\n• Link Strikes: <b>{l_cnt}/5</b>",
        delay=12.0,
    )


async def play_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await delete_msg_safe(context.bot, chat_id, update.message.message_id)
    user = update.effective_user
    if not is_owner(user.id if user else None):
        return

    query = " ".join(context.args).strip()
    if not query:
        sent = await context.bot.send_message(chat_id, "ব্যবহার: `/play Malemo`", parse_mode="Markdown")
        asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, sent.message_id, 5.0))
        return

    status = await context.bot.send_message(chat_id, f"⏳ `{query}` লোড হচ্ছে...", parse_mode="Markdown")
    meta, err = await asyncio.to_thread(fetch_track_meta_and_audio, query)
    req_name = (user.first_name or "REX") if user else "REX"
    await delete_msg_safe(context.bot, chat_id, status.message_id)

    state = get_vc_state()
    if not meta:
        fail_track = {"id": str(int(time.time())), "title": query, "duration": 0, "requested_by": req_name, "note": err[:90], "elapsed": 0}
        state["current_track"] = fail_track
        write_json(VC_STATE_FILE, state)
        await upsert_banner_card(context.bot, chat_id, fail_track, state, replace_old=True)
        return

    await enqueue_track(meta, req_name, banner_chat_id=chat_id, override_now=True)
    await upsert_banner_card(context.bot, chat_id, meta, get_vc_state(), replace_old=True)


async def pick_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await delete_msg_safe(context.bot, chat_id, update.message.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return

    query = " ".join(context.args).strip()
    if not query:
        return

    msg = await context.bot.send_message(chat_id, f"🔎 `{query}`-এর প্রথম ৫টা রেজাল্ট খুঁজছি...", parse_mode="Markdown")
    results = await asyncio.to_thread(search_top_results, query, 5)
    if not results:
        await msg.edit_text("❌ কোনো রেজাল্ট পাওয়া যায়নি।")
        asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, msg.message_id, 5.0))
        return

    token = uuid.uuid4().hex[:8]
    SEARCH_PICK_CACHE[token] = {"owner_id": update.effective_user.id, "results": results}

    lines = [f"🎵 *Top 5 Results for:* `{query}`\nযেটা বাজাতে চান সেটার বাটন চাপুন:"]
    rows = []
    for idx, item in enumerate(results, 1):
        dur = format_duration(item.get("duration", 0))
        title = item.get("title", "Track")
        lines.append(f"{idx}. {title} (`{dur}`)")
        rows.append([InlineKeyboardButton(f"{idx}. {title[:36]}", callback_data=f"pick:{token}:{idx-1}")])
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"pick_cancel:{token}")])

    await msg.edit_text("\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(rows))


async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await delete_msg_safe(context.bot, chat_id, update.message.message_id)
    user = update.effective_user
    if not is_owner(user.id if user else None):
        return
    query = " ".join(context.args).strip()
    if not query:
        return
    msg = await context.bot.send_message(chat_id, f"➕ `{query}` কিউতে যোগ হচ্ছে...", parse_mode="Markdown")
    results = await asyncio.to_thread(search_top_results, query, 1)
    track = results[0] if results else {"id": str(int(time.time())), "title": query, "duration": 0, "url": ""}
    track["audio_path"] = None
    track["thumb_path"] = None
    pos = await enqueue_track(track, (user.first_name or "REX") if user else "REX", banner_chat_id=chat_id, override_now=False)
    await msg.edit_text(f"✅ কিউতে যোগ হয়েছে (#{pos}): `{track['title']}`", parse_mode="Markdown")
    asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, msg.message_id, 4.0))


def format_queue_text() -> str:
    queue = read_json(VC_QUEUE_FILE, [])
    playing = [x for x in queue if x.get("status") == "playing"]
    pending = [x for x in queue if x.get("status") == "pending"]
    lines = ["📜 *VC Queue*"]
    if playing:
        lines.append(f"▶️ Now: `{playing[-1].get('title', 'Unknown')}`")
    if pending:
        for i, item in enumerate(pending[:15], 1):
            lines.append(f"{i}. {item.get('title', 'Unknown')} (`{format_duration(item.get('duration', 0))}`)")
        if len(pending) > 15:
            lines.append(f"... এবং আরও `{len(pending) - 15}`টি গান")
    else:
        lines.append("• কিউ খালি।")
    return "\n".join(lines)


async def queue_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await delete_msg_safe(context.bot, chat_id, update.message.message_id)
    sent = await context.bot.send_message(chat_id, format_queue_text(), parse_mode="Markdown")
    asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, sent.message_id, 12.0))


async def clearq_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await delete_msg_safe(context.bot, chat_id, update.message.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return
    async with FILE_IO_LOCK:
        write_json(VC_QUEUE_FILE, [])
    sent = await context.bot.send_message(chat_id, "🗑 Queue পরিষ্কার করা হয়েছে।")
    asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, sent.message_id, 4.0))


async def playlist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await delete_msg_safe(context.bot, chat_id, update.message.message_id)
    user = update.effective_user
    if not is_owner(user.id if user else None):
        return

    args = context.args or []
    if not args:
        return
    sub = args[0].lower()
    playlists = get_playlists()

    if sub == "list":
        lines = ["📂 *Saved Playlists*"] + [f"• `{n}` — `{len(t)}` tracks" for n, t in playlists.items()]
        sent = await context.bot.send_message(chat_id, "\n".join(lines) if playlists else "📂 কোনো প্লেলিস্ট নেই।", parse_mode="Markdown")
        asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, sent.message_id, 10.0))
        return

    if len(args) < 2:
        return
    name = args[1].lower()
    query = " ".join(args[2:]).strip()

    if sub in ("save", "add"):
        if not query:
            return
        msg = await context.bot.send_message(chat_id, f"💾 `{name}` প্লেলিস্টে `{query}` সেভ হচ্ছে...", parse_mode="Markdown")
        results = await asyncio.to_thread(search_top_results, query, 1)
        track = results[0] if results else {"id": str(int(time.time())), "title": query, "duration": 0, "url": ""}
        if sub == "save" or name not in playlists:
            playlists[name] = []
        playlists[name].append(track)
        save_playlists(playlists)
        await msg.edit_text(f"✅ `{name}`-এ `{track['title']}` সেভ হয়েছে।", parse_mode="Markdown")
        asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, msg.message_id, 4.0))
        return

    if sub == "del":
        playlists.pop(name, None)
        save_playlists(playlists)
        sent = await context.bot.send_message(chat_id, f"🗑 `{name}` ডিলিট করা হয়েছে।", parse_mode="Markdown")
        asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, sent.message_id, 4.0))
        return

    if sub == "play":
        tracks = playlists.get(name) or []
        if not tracks:
            return
        msg = await context.bot.send_message(chat_id, f"▶️ `{name}` প্লেলিস্ট কিউতে যুক্ত হচ্ছে...", parse_mode="Markdown")
        req_name = (user.first_name or "REX") if user else "REX"
        for i, t in enumerate(tracks):
            entry = {
                "id": t.get("id", str(int(time.time()))),
                "title": t.get("title", "Track"),
                "duration": t.get("duration", 0),
                "url": t.get("url", ""),
                "audio_path": None,
                "thumb_path": None,
            }
            await enqueue_track(entry, req_name, banner_chat_id=chat_id, override_now=(i == 0))
        await msg.edit_text(f"✅ `{name}`-এর `{len(tracks)}`টি গান কিউতে যুক্ত হয়েছে।", parse_mode="Markdown")
        asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, msg.message_id, 5.0))


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await delete_msg_safe(context.bot, chat_id, update.message.message_id)
    query = " ".join(context.args).strip()
    if not query:
        return
    msg = await context.bot.send_message(chat_id, f"🔎 `{query}` খুঁজছি...", parse_mode="Markdown")
    meta, err = await asyncio.to_thread(fetch_track_meta_and_audio, query)
    if not meta:
        await msg.edit_text(f"❌ `{err}`", parse_mode="Markdown")
        asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, msg.message_id, 5.0))
        return
    try:
        with open(meta["audio_path"], "rb") as af:
            await context.bot.send_audio(chat_id=chat_id, audio=af, title=meta["title"], caption="🎧 Listen-only")
    finally:
        cleanup_track_files(meta)
    await delete_msg_safe(context.bot, chat_id, msg.message_id)


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await delete_msg_safe(context.bot, chat_id, update.message.message_id)
    if not is_owner(update.effective_user.id if update.effective_user else None):
        return
    async with FILE_IO_LOCK:
        state = get_vc_state()
        state["stop_requested"] = True
        state["enabled"] = False
        state["paused"] = False
        write_json(VC_STATE_FILE, state)
    cleanup_downloads_dir()
    sent = await context.bot.send_message(chat_id, "⏹ VC Stop করা হয়েছে।", reply_markup=admin_keyboard(state))
    asyncio.create_task(auto_delete_temp_message(context.bot, chat_id, sent.message_id, 5.0))


async def group_guard_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or not chat or chat.type == "private":
        return
    if is_owner(user.id):
        return

    if is_group_locked(chat.id):
        await delete_msg_safe(context.bot, chat.id, msg.message_id)
        return

    mention = user.mention_html()
    text = msg.text or msg.caption or ""

    # 1) Anti-Profanity / NSFW
    if text and PROFANITY_REGEX.search(text):
        await delete_msg_safe(context.bot, chat.id, msg.message_id)
        try:
            await context.bot.restrict_chat_member(
                chat_id=chat.id,
                user_id=user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=int(time.time()) + 600,
            )
        except Exception as e:
            print(f"[PROFANITY MUTE ERR] {e}")
        await send_notice_safe(
            context.bot,
            chat.id,
            f"🔇 {mention} অশ্লীল ভাষা/NSFW দেওয়ায় মেসেজ ডিলিট ও <b>১০ মিনিটের জন্য মিউট</b> করা হয়েছে! খুব সাবধান—এরপরে আরও দিলে ওনার কিন্তু ডাইরেক্ট ব্যান মারবে!",
            delay=15.0,
        )
        return

    # 2) Anti-Forward
    is_forwarded = bool(getattr(msg, "forward_origin", None) or getattr(msg, "forward_date", None))
    if is_forwarded:
        await delete_msg_safe(context.bot, chat.id, msg.message_id)
        await send_notice_safe(
            context.bot,
            chat.id,
            f"⛔ {mention} ফরোয়ার্ড মেসেজ এলাউ না! সাবধান—এভাবে দিলে কিন্তু অ্যাডমিন ব্যান করে দিবে।",
            delay=12.0,
        )
        return

    # 3) Anti-Link
    has_link_entity = any(
        e.type in ("url", "text_link")
        for e in (msg.entities or []) + (msg.caption_entities or [])
    )
    if not (has_link_entity or LINK_REGEX.search(text)):
        return

    await delete_msg_safe(context.bot, chat.id, msg.message_id)

    async with FILE_IO_LOCK:
        warns = read_json(WARN_FILE, {})
        key = f"{chat.id}:{user.id}"
        count = int(warns.get(key, 0)) + 1
        warns[key] = count
        write_json(WARN_FILE, warns)

    if count >= 5:
        try:
            await context.bot.ban_chat_member(chat_id=chat.id, user_id=user.id)
            await send_notice_safe(
                context.bot,
                chat.id,
                f"🚫 {mention} ৫বার লিংক দেওয়ায় অ্যাডমিন <b>ব্যান</b> করে দিয়েছে।",
                delay=15.0,
            )
        except Exception as e:
            print(f"[LINK BAN ERR] {e}")
    elif count == 2:
        try:
            await context.bot.restrict_chat_member(
                chat_id=chat.id,
                user_id=user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=int(time.time()) + 86400,
            )
        except Exception as e:
            print(f"[LINK MUTE ERR] {e}")
        await send_notice_safe(
            context.bot,
            chat.id,
            f"⚠️ {mention} <b>সাবধান!</b> ২য়বার লিংক দেওয়ায় ওয়ার্নিং + <b>২৪ ঘণ্টার জন্য মিউট</b> করা হলো। এভাবে দিলে কিন্তু অ্যাডমিন ব্যান করে দিবে!",
            delay=15.0,
        )
    else:
        await send_notice_safe(
            context.bot,
            chat.id,
            f"⚠️ {mention} <b>সাবধান! লিংক নট এলাউড!</b> (Strike <b>{count}/5</b>) এভাবে দিলে কিন্তু অ্যাডমিন ব্যান করে দিবে!",
            delay=12.0,
        )


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    user_id = q.from_user.id if q.from_user else None
    data = q.data or ""

    if data == "usr:help":
        await q.answer()
        await q.edit_message_text("🎧 `/search গানের নাম` লিখে সরাসরি গান শুনুন।", parse_mode="Markdown")
        return

    if not is_owner(user_id):
        await q.answer("⛔ Owner only.", show_alert=True)
        return

    await q.answer()

    if data.startswith("pick_cancel:"):
        token = data.split(":", 1)[1]
        SEARCH_PICK_CACHE.pop(token, None)
        await q.delete_message()
        return

    if data.startswith("pick:"):
        _, token, idx_s = data.split(":", 2)
        cached = SEARCH_PICK_CACHE.get(token)
        if not cached:
            await q.delete_message()
            return
        idx = int(idx_s)
        results = cached.get("results") or []
        if idx < 0 or idx >= len(results):
            return
        chosen = dict(results[idx])
        chosen["audio_path"] = None
        chosen["thumb_path"] = None
        req_name = q.from_user.first_name or "REX"
        queue = read_json(VC_QUEUE_FILE, [])
        has_active = any(x.get("status") in ("playing", "pending") for x in queue)
        pos = await enqueue_track(
            chosen, req_name, banner_chat_id=q.message.chat_id, override_now=False, set_current_if_idle=not has_active
        )
        await q.delete_message()
        info = await context.bot.send_message(
            q.message.chat_id, f"➕ কিউতে যোগ হয়েছে (#{pos}): `{chosen['title']}`", parse_mode="Markdown"
        )
        asyncio.create_task(auto_delete_temp_message(context.bot, q.message.chat_id, info.message_id, 4.0))
        return

    async with FILE_IO_LOCK:
        state = get_vc_state()

        if data == "vc:queue_view":
            info = await q.message.reply_text(format_queue_text(), parse_mode="Markdown")
            asyncio.create_task(auto_delete_temp_message(context.bot, q.message.chat_id, info.message_id, 10.0))
            return

        if data.startswith("adm:"):
            action = data.split(":", 1)[1]
            if action == "toggle_vc":
                state["enabled"] = not state.get("enabled", True)
                if state["enabled"]:
                    state["stop_requested"] = False
            elif action == "stop":
                state["stop_requested"] = True
                state["enabled"] = False
                state["paused"] = False
                cleanup_downloads_dir()
            elif action == "toggle_loop":
                state["loop_mode"] = not state.get("loop_mode", False)
            elif action == "clear":
                write_json(VC_QUEUE_FILE, [])
            write_json(VC_STATE_FILE, state)
            await q.edit_message_text(format_admin_text(state), parse_mode="Markdown", reply_markup=admin_keyboard(state))
            return

        parts = data.split(":")
        if len(parts) >= 3 and parts[0] == "vc":
            action = parts[1]
            track = state.get("current_track") or {
                "id": parts[2], "title": "Unknown Track", "duration": 0, "requested_by": "REX", "elapsed": 0
            }
            if action == "toggle_pause":
                state["paused"] = not state.get("paused", False)
            elif action == "replay":
                state["replay_requested"] = True
                state["paused"] = False
                track["elapsed"] = 0
            elif action == "skip":
                state["skip_requested"] = True
                state["paused"] = False
            elif action == "stop":
                state["stop_requested"] = True
                state["enabled"] = False
                state["paused"] = False
                track["note"] = "Stopped by Owner"
                cleanup_downloads_dir()
            elif action == "close":
                await delete_msg_safe(context.bot, q.message.chat_id, q.message.message_id)
                return

            state["current_track"] = track
            write_json(VC_STATE_FILE, state)
            caption = format_banner_caption(track, state)
            markup = player_keyboard(track, state)
            try:
                if q.message.photo:
                    await q.edit_message_caption(caption=caption, reply_markup=markup)
                else:
                    await q.edit_message_text(text=caption, reply_markup=markup)
            except Exception:
                pass


async def safe_call(fn, *args, **kwargs):
    try:
        res = fn(*args, **kwargs)
        return await res if asyncio.iscoroutine(res) else res
    except Exception:
        return None


async def apply_state_controls(call_py: PyTgCalls, active_chat_id: int | None, is_paused: bool) -> tuple[bool, bool, bool]:
    async with FILE_IO_LOCK:
        state = get_vc_state()
        if state.get("stop_requested"):
            if active_chat_id is not None:
                await safe_call(call_py.leave_call, active_chat_id)
            state["stop_requested"] = False
            state["enabled"] = False
            state["paused"] = False
            write_json(VC_STATE_FILE, state)
            return True, False, False

        desired_pause = bool(state.get("paused", False))
        if active_chat_id is not None and desired_pause != is_paused:
            await safe_call(call_py.pause if desired_pause else call_py.resume, active_chat_id)

        if state.get("replay_requested"):
            state["replay_requested"] = False
            write_json(VC_STATE_FILE, state)
            return False, False, True

        if state.get("skip_requested"):
            state["skip_requested"] = False
            write_json(VC_STATE_FILE, state)
            return False, True, False

        return False, False, False


async def vc_worker_loop(
    client: TelegramClient,
    call_py: PyTgCalls,
    play_done_event: asyncio.Event,
    stop_event: asyncio.Event,
) -> None:
    print("[VC] Auto-play worker online.")
    last_banner_qid = None

    while not stop_event.is_set():
        try:
            if not client.is_connected():
                await client.connect()
            await apply_state_controls(call_py, None, False)

            state = get_vc_state()
            if state.get("enabled", True):
                async with FILE_IO_LOCK:
                    queue = read_json(VC_QUEUE_FILE, [])
                    idx = next((i for i, item in enumerate(queue) if item.get("status", "pending") == "pending"), None)
                    if idx is not None:
                        item = queue[idx]
                        item["status"] = "playing"
                        write_json(VC_QUEUE_FILE, queue[-300:])

                if idx is not None:
                    chat_id = int(item.get("chat_id") or VC_CHAT_ID)
                    banner_chat_id = int(item.get("banner_chat_id") or state.get("banner_chat_id") or chat_id)
                    audio_path = item.get("audio_path") or ""
                    title = item.get("title", "Unknown Track")
                    query_or_url = item.get("url") or title

                    if not audio_path or not Path(audio_path).exists():
                        meta, err = await asyncio.to_thread(fetch_track_meta_and_audio, query_or_url)
                        if not meta:
                            async with FILE_IO_LOCK:
                                q = read_json(VC_QUEUE_FILE, [])
                                if idx < len(q):
                                    q[idx]["status"] = "error"
                                    q[idx]["error"] = err[:120]
                                    write_json(VC_QUEUE_FILE, q[-300:])
                            continue
                        audio_path = meta["audio_path"]
                        item["audio_path"] = audio_path
                        item["thumb_path"] = meta.get("thumb_path")
                        item["title"] = meta.get("title", title)
                        item["duration"] = meta.get("duration", item.get("duration", 0))
                        title = item["title"]

                    cleanup_downloads_dir({audio_path, item.get("thumb_path")})

                    track_meta = {
                        "id": item.get("id", "cur"),
                        "title": title,
                        "duration": item.get("duration", 0),
                        "requested_by": item.get("requested_by", "REX"),
                        "thumb_path": item.get("thumb_path"),
                        "elapsed": 0,
                    }
                    async with FILE_IO_LOCK:
                        st = get_vc_state()
                        st["current_track"] = track_meta
                        st["paused"] = False
                        write_json(VC_STATE_FILE, st)

                    if BOT_APP_REF is not None and item.get("qid") != last_banner_qid:
                        last_banner_qid = item.get("qid")
                        try:
                            await upsert_banner_card(BOT_APP_REF.bot, banner_chat_id, track_meta, get_vc_state(), replace_old=True)
                        except Exception as be:
                            print(f"[BANNER SYNC WARN] {be}")

                    await client.get_entity(chat_id)
                    print(f"[VC] Playing '{title}' in {chat_id}...")
                    total_dur = int(item.get("duration") or 0)

                    try:
                        while not stop_event.is_set():
                            if not Path(audio_path).exists():
                                meta, _ = await asyncio.to_thread(fetch_track_meta_and_audio, query_or_url)
                                if not meta:
                                    break
                                audio_path = meta["audio_path"]
                                item["thumb_path"] = meta.get("thumb_path")

                            play_done_event.clear()
                            await call_py.play(chat_id, MediaStream(audio_path))
                            is_paused = False
                            elapsed = 0
                            should_stop = should_skip = should_replay = False

                            while not play_done_event.is_set() and not stop_event.is_set():
                                should_stop, should_skip, should_replay = await apply_state_controls(
                                    call_py, chat_id, is_paused
                                )
                                if should_stop or should_skip or should_replay:
                                    break
                                cur_state = get_vc_state()
                                is_paused = bool(cur_state.get("paused", False))
                                await asyncio.sleep(1)
                                if not is_paused:
                                    elapsed += 1
                                    if elapsed % 5 == 0:
                                        async with FILE_IO_LOCK:
                                            cs = get_vc_state()
                                            t = cs.get("current_track") or {}
                                            t["elapsed"] = elapsed
                                            cs["current_track"] = t
                                            write_json(VC_STATE_FILE, cs)
                                    if total_dur > 0 and elapsed >= total_dur + 3:
                                        break

                            async with FILE_IO_LOCK:
                                q = read_json(VC_QUEUE_FILE, [])
                                target_idx = next(
                                    (i for i, x in enumerate(q) if x.get("qid") == item.get("qid")),
                                    idx if idx < len(q) else None,
                                )
                                if should_stop:
                                    if target_idx is not None:
                                        q[target_idx]["status"] = "stopped"
                                    write_json(VC_QUEUE_FILE, q[-300:])
                                    break
                                if should_replay:
                                    continue
                                if should_skip:
                                    if target_idx is not None:
                                        q[target_idx]["status"] = "skipped"
                                    write_json(VC_QUEUE_FILE, q[-300:])
                                    break
                                if target_idx is not None:
                                    q[target_idx]["status"] = "done"
                                    q[target_idx].pop("error", None)
                                write_json(VC_QUEUE_FILE, q[-300:])
                                break
                    finally:
                        cleanup_track_files(item)

                    async with FILE_IO_LOCK:
                        st = get_vc_state()
                        q = read_json(VC_QUEUE_FILE, [])
                        remaining = [x for x in q if x.get("status") == "pending"]
                        if not remaining and st.get("loop_mode"):
                            done_items = [x for x in q if x.get("status") in ("done", "skipped")]
                            for x in done_items:
                                x["status"] = "pending"
                                x["audio_path"] = None
                                x["thumb_path"] = None
                            write_json(VC_QUEUE_FILE, done_items[-300:])
        except Exception as e:
            print(f"[VC LOOP ERROR] {e}")

        await asyncio.sleep(2)


async def main() -> None:
    global BOT_APP_REF
    runner = await start_health_server()
    load_cookies_from_env()
    cleanup_downloads_dir()

    ff = ensure_ffmpeg_in_path()
    if ff:
        print(f"[OK] FFmpeg path: {ff}")

    async with FILE_IO_LOCK:
        st = get_vc_state()
        st["stop_requested"] = False
        st["enabled"] = True
        write_json(VC_STATE_FILE, st)

    app = Application.builder().token(BOT_TOKEN).build()
    BOT_APP_REF = app

    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, new_members_handler))
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("group", group_cmd))
    app.add_handler(CommandHandler("setrules", setrules_cmd))
    app.add_handler(CommandHandler("rules", rules_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("ban", ban_cmd))
    app.add_handler(CommandHandler("unban", unban_cmd))
    app.add_handler(CommandHandler("mute", mute_cmd))
    app.add_handler(CommandHandler("unmute", unmute_cmd))
    app.add_handler(CommandHandler("warn", warn_cmd))
    app.add_handler(CommandHandler("warnings", warnings_cmd))
    app.add_handler(CommandHandler("warns", warnings_cmd))
    app.add_handler(CommandHandler("play", play_cmd))
    app.add_handler(CommandHandler("pick", pick_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("queue", queue_cmd))
    app.add_handler(CommandHandler("clearq", clearq_cmd))
    app.add_handler(CommandHandler("playlist", playlist_cmd))
    app.add_handler(CommandHandler("search", search_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(MessageHandler(~filters.COMMAND, group_guard_handler))

    session_str = resolve_user_session()
    loop = asyncio.get_running_loop()
    client = TelegramClient(StringSession(session_str), API_ID, API_HASH, loop=loop)
    call_py = PyTgCalls(client)
    play_done_event = asyncio.Event()
    stop_event = asyncio.Event()

    @call_py.on_update()
    async def on_call_update(_, update):
        name = type(update).__name__.lower()
        if any(k in name for k in ("end", "finish", "left", "stream")):
            play_done_event.set()

    await app.initialize()
    await app.updater.start_polling(drop_pending_updates=True)
    await app.start()
    print(f"[OK] Bot online. Owners: {sorted(OWNER_IDS)}")

    await client.start()
    me = await client.get_me()
    print(f"[OK] VC USER online: {getattr(me, 'first_name', '')} (id={getattr(me, 'id', '')})")

    if not client.is_connected():
        await client.connect()
    await call_py.start()

    worker_task = asyncio.create_task(vc_worker_loop(client, call_py, play_done_event, stop_event))

    try:
        await stop_event.wait()
    finally:
        stop_event.set()
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass
        for fn in (call_py.stop, client.disconnect):
            await safe_call(fn)
        for fn in (app.updater.stop, app.stop, app.shutdown):
            await safe_call(fn)
        await safe_call(runner.cleanup)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[OK] Stopped cleanly.")
