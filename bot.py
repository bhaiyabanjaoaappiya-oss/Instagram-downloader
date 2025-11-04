# file: bot.py
import os
import re
import time
import json
import html
import shutil
from threading import RLock
import telebot
from telebot.types import (InlineKeyboardMarkup, InlineKeyboardButton,
                           InputMediaPhoto, InputMediaVideo)
from ig_downloader import download_instagram_media

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise SystemExit("Please export BOT_TOKEN=<your_telegram_bot_token>")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# ---------- Config ----------
DATA_DIR = os.getenv("DATA_DIR", "./data")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "5"))  # per chat per 60s
TELEGRAM_ALBUM_MAX = 10

os.makedirs(DATA_DIR, exist_ok=True)

URL_RE = re.compile(
    r"(https?://(?:www\.)?instagram\.com/(?:p|reel|tv)/[A-Za-z0-9_-]+)/?",
    re.IGNORECASE,
)
SHORT_REDIR_RE = re.compile(
    r"(https?://(?:www\.)?(?:instagr\.am|instagram\.com)/(?:p|reel|tv)/[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)

# ---------- Persistence ----------
class PrefsStore:
    """
    Simple thread-safe JSON kv store:
    { "<chat_id>": {"mode":"media|document", "caption_on":true } }
    """
    def __init__(self, path: str):
        self.path = path
        self.lock = RLock()
        self.data = {}
        self._load()

    def _load(self):
        if os.path.isfile(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    self.data = json.load(f)
            except Exception:
                self.data = {}

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def get(self, chat_id: int, key: str, default):
        with self.lock:
            return self.data.get(str(chat_id), {}).get(key, default)

    def set(self, chat_id: int, key: str, value):
        with self.lock:
            cid = str(chat_id)
            if cid not in self.data:
                self.data[cid] = {}
            self.data[cid][key] = value
            self._save()

PREFS = PrefsStore(SETTINGS_FILE)

def get_mode(chat_id: int) -> str:
    return PREFS.get(chat_id, "mode", "media")

def set_mode(chat_id: int, mode: str):
    PREFS.set(chat_id, "mode", "media" if mode not in ("media", "document") else mode)

def get_caption_on(chat_id: int) -> bool:
    return bool(PREFS.get(chat_id, "caption_on", True))

def set_caption_on(chat_id: int, on: bool):
    PREFS.set(chat_id, "caption_on", bool(on))

# ---------- Rate limiting ----------
# very small per-chat token bucket
TOKENS = {}  # chat_id -> (tokens, last_refill_ts)
def rate_ok(chat_id: int) -> bool:
    now = time.time()
    tokens, last = TOKENS.get(chat_id, (RATE_LIMIT_PER_MIN, now))
    # refill per minute
    if now - last >= 60:
        tokens = RATE_LIMIT_PER_MIN
        last = now
    if tokens <= 0:
        TOKENS[chat_id] = (tokens, last)
        return False
    tokens -= 1
    TOKENS[chat_id] = (tokens, last)
    return True

# ---------- Helpers ----------
def send_typing(chat_id: int):
    try:
        bot.send_chat_action(chat_id, "upload_photo")
    except Exception:
        pass

def sanitize_url(text: str) -> str | None:
    # pick first IG url and strip query/fragment
    m = URL_RE.search(text) or SHORT_REDIR_RE.search(text)
    if not m:
        return None
    url = m.group(1)
    # normalize trailing slash
    if not url.endswith("/"):
        url += "/"
    # strip share junk
    url = url.split("?")[0].split("#")[0]
    return url

def fmt_meta_caption(meta: dict, include_body: bool) -> str:
    owner = meta.get("owner_username") or "unknown"
    count = meta.get("mediacount", 1)
    link = html.escape(meta.get("permalink", ""))
    sc = html.escape(meta.get("shortcode", ""))
    header = f"<b>Instagram</b> • @{html.escape(owner)}  •  {count} media"
    body = ""
    if include_body:
        cap = (meta.get("caption") or "").strip()
        if cap:
            if len(cap) > 900:
                cap = cap[:900].rstrip() + "…"
            body = "\n" + html.escape(cap)
    footer = f"\n<a href=\"{link}\">Link</a>  |  <code>{sc}</code>"
    return header + body + footer

def settings_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    mode = get_mode(chat_id)
    cap = "on" if get_caption_on(chat_id) else "off"
    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton(
            f"Mode: {mode} (tap to toggle)", callback_data=f"toggle:mode"
        )
    )
    kb.row(
        InlineKeyboardButton(
            f"Caption: {cap} (tap to toggle)", callback_data=f"toggle:caption"
        )
    )
    return kb

# ---------- Commands ----------
@bot.message_handler(commands=["start", "help"])
def start(msg):
    # initialize defaults if missing
    set_mode(msg.chat.id, get_mode(msg.chat.id))
    set_caption_on(msg.chat.id, get_caption_on(msg.chat.id))

    bot.reply_to(
        msg,
        "👋 Send me a public Instagram post/reel/tv URL and I’ll fetch the media.\n\n"
        "Commands:\n"
        "• /settings — quick toggles (mode, caption)\n"
        "• /mode media — send as photo/video (default)\n"
        "• /mode document — send as file (original quality)\n\n"
        "<i>Only download/share content you’re allowed to. Scraping may be restricted by Instagram’s Terms.</i>",
        reply_markup=settings_keyboard(msg.chat.id),
    )

@bot.message_handler(commands=["settings"])
def cmd_settings(msg):
    bot.reply_to(
        msg,
        "⚙️ Settings",
        reply_markup=settings_keyboard(msg.chat.id),
    )

@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("toggle:"))
def on_toggle(cb):
    chat_id = cb.message.chat.id
    if cb.data == "toggle:mode":
        new_mode = "document" if get_mode(chat_id) == "media" else "media"
        set_mode(chat_id, new_mode)
        bot.answer_callback_query(cb.id, f"Mode → {new_mode}")
    elif cb.data == "toggle:caption":
        new_state = not get_caption_on(chat_id)
        set_caption_on(chat_id, new_state)
        bot.answer_callback_query(cb.id, f"Caption → {'on' if new_state else 'off'}")
    # refresh keyboard
    try:
        bot.edit_message_reply_markup(
            chat_id, cb.message.message_id, reply_markup=settings_keyboard(chat_id)
        )
    except Exception:
        pass

@bot.message_handler(commands=["mode"])
def cmd_mode(msg):
    parts = msg.text.strip().split(maxsplit=1)
    if len(parts) == 1:
        bot.reply_to(
            msg,
            f"Current mode: <b>{get_mode(msg.chat.id)}</b>\nUse /mode media or /mode document.",
        )
        return
    choice = parts[1].strip().lower()
    if choice not in ("media", "document"):
        bot.reply_to(msg, "Use: /mode media  or  /mode document")
        return
    set_mode(msg.chat.id, choice)
    bot.reply_to(msg, f"✅ Mode updated to <b>{choice}</b>.")

# ---------- Core handler ----------
@bot.message_handler(regexp=r"instagram\.com/(?:p|reel|tv)/|instagr\.am/(?:p|reel|tv)/")
def handle_instagram(msg):
    chat_id = msg.chat.id

    if not rate_ok(chat_id):
        bot.reply_to(
            msg,
            "⏳ Slow down a bit — too many requests. Try again in a minute.",
        )
        return

    url = sanitize_url(msg.text or "")
    if not url:
        bot.reply_to(msg, "Please send a valid Instagram URL.")
        return

    send_typing(chat_id)
    notice = bot.reply_to(msg, f"Fetching…\n<code>{html.escape(url)}</code>")

    tmpdir = None
    try:
        login_user = os.getenv("IG_USER")  # optional
        login_pass = os.getenv("IG_PASS")  # optional

        tmpdir, files, meta = download_instagram_media(url, login_user, login_pass)
        mode = get_mode(chat_id)
        caption_on = get_caption_on(chat_id)
        caption = fmt_meta_caption(meta, include_body=caption_on)

        # Send
        if mode == "document":
            # Caption separate (to preserve file originals)
            bot.send_message(chat_id, caption, disable_web_page_preview=True)
            for path in files[:TELEGRAM_ALBUM_MAX]:
                with open(path, "rb") as fh:
                    bot.send_document(chat_id, fh)
        else:
            if len(files) == 1:
                path = files[0]
                if path.lower().endswith(".mp4"):
                    with open(path, "rb") as fh:
                        bot.send_video(chat_id, fh, caption=caption)
                else:
                    with open(path, "rb") as fh:
                        bot.send_photo(chat_id, fh, caption=caption)
            else:
                album = []
                for i, path in enumerate(files[:TELEGRAM_ALBUM_MAX]):
                    if path.lower().endswith(".mp4"):
                        with open(path, "rb") as fh:
                            media = InputMediaVideo(fh.read())
                    else:
                        with open(path, "rb") as fh:
                            media = InputMediaPhoto(fh.read())
                    if i == 0 and caption:
                        media.caption = caption
                        media.parse_mode = "HTML"
                    album.append(media)
                bot.send_media_group(chat_id, album)

        bot.edit_message_text("Done ✅", chat_id, notice.message_id)

    except Exception as e:
        # common nicer messages
        msg_text = str(e)
        if "Login required" in msg_text or "Private" in msg_text:
            pretty = "Post may be private or requires login. Try with IG_USER/IG_PASS for accounts you follow."
        elif "Too many requests" in msg_text or "429" in msg_text:
            pretty = "Rate-limited by Instagram. Please wait and try again."
        elif "Invalid/unsupported Instagram URL" in msg_text:
            pretty = "Invalid/unsupported Instagram URL (needs /p/, /reel/, or /tv/)."
        else:
            pretty = msg_text
        try:
            bot.edit_message_text(f"⚠️ Error: {html.escape(pretty)}", chat_id, notice.message_id)
        except Exception:
            bot.reply_to(msg, f"⚠️ Error: {html.escape(pretty)}")
    finally:
        if tmpdir and os.path.isdir(tmpdir):
            shutil.rmtree(tmpdir, ignore_errors=True)

bot.infinity_polling(skip_pending=True)
