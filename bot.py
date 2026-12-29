import os
import re
import glob
import uuid
import json
import asyncio
import logging
import shutil
import urllib.request
from dotenv import load_dotenv
from yt_dlp import YoutubeDL
from telegram import Update, InputMediaPhoto, InputMediaVideo
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

# --- CONFIGURATION ---
load_dotenv()
BOT_TOKEN = os.environ.get("BOT_TOKEN")
DOWNLOAD_FOLDER = "downloads"
os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)

URL_REGEX = r"https?://[^\s<>\"']+"

# Telegram Bot API upload limit for bots is 50 MB
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_PLAYLIST_ITEMS = 10
MAX_DOWNLOAD_SECONDS = 280

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("telegram.ext").setLevel(logging.WARNING)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
ALLOWED_EXTS = IMAGE_EXTS | VIDEO_EXTS

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
}


# ---------------- CLEANUP TASK ----------------
async def cleanup_old_files(context):
    try:
        if os.path.exists(DOWNLOAD_FOLDER):
            shutil.rmtree(DOWNLOAD_FOLDER)
            os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)
            logging.info("Cleaned up downloads folder.")
    except Exception as e:
        logging.warning(f"Cleanup task error: {e}")


# ---------------- HELP COMMAND ----------------
HELP_TEXT = (
    "<blockquote>"
    "🏴‍☠️ <b>Kaizoku Bot</b>\n\n"
    "Send a link from YouTube, Facebook, Instagram, TikTok, X/Twitter, Reddit, "
    "Vimeo, Pinterest, SoundCloud and 1000+ other sites, and I'll download it for you.\n\n"
    "Supports:\n"
    "• Videos\n"
    "• Reels / Shorts\n"
    "• Photos and carousels\n"
    "• Playlists (first 10 items)\n\n"
    "Just paste a link like:\n"
    "https://www.youtube.com/watch?v=ABC123\n"
    "https://www.facebook.com/watch/?v=12345\n"
    "https://www.instagram.com/reel/ABC123/\n"
    "https://www.tiktok.com/@user/video/12345\n"
    "</blockquote>"
)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode="HTML")


# ---------------- INSTAGRAM PHOTO FALLBACK ----------------
def download_instagram_photo(job_dir, url):
    os.makedirs(job_dir, exist_ok=True)
    match = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url)
    if not match:
        raise Exception("Unsupported URL")
    shortcode = match.group(1)

    api_url = f"https://www.instagram.com/api/v1/oembed/?url=https://www.instagram.com/p/{shortcode}/"
    headers = {
        **HEADERS,
        "x-ig-app-id": "936619743392459",
        "Accept": "application/json",
    }
    req = urllib.request.Request(api_url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))

    image_url = data.get("thumbnail_url")
    if not image_url:
        raise Exception("No media found")

    req = urllib.request.Request(image_url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=60) as resp:
        image_bytes = resp.read()

    out_path = os.path.join(job_dir, "00001.jpg")
    with open(out_path, "wb") as f:
        f.write(image_bytes)

    meta = {
        "uploader": data.get("author_name") or "Instagram User",
        "description": data.get("title") or "",
        "title": data.get("title") or "",
    }
    return meta, [out_path]


# ---------------- DOWNLOAD FUNCTION ----------------
def download_media(url):
    job_id = uuid.uuid4().hex
    job_dir = os.path.join(DOWNLOAD_FOLDER, job_id)
    os.makedirs(job_dir, exist_ok=True)

    meta = {"uploader": "Unknown", "description": "", "title": ""}

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "ignoreerrors": False,
        "outtmpl": os.path.join(job_dir, "%(autonumber)s.%(ext)s"),
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "socket_timeout": 30,
        "retries": 3,
        "noplaylist": bool(re.search(r"[?&]list=", url)),
        "playlistend": MAX_PLAYLIST_ITEMS,
        "restrictfilenames": True,
        "http_headers": HEADERS,
        "writethumbnail": False,
        "max_filesize": MAX_UPLOAD_BYTES,
        "paths": {"temp": job_dir},
    }
    try:
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as e:
        shutil.rmtree(job_dir, ignore_errors=True)
        if "instagram.com" in url and "no video in this post" in str(e).lower():
            logging.info("Instagram video extractor found no video, trying photo fallback")
            meta, media_files = download_instagram_photo(job_dir, url)
            return meta, media_files, job_dir
        raise

    if info:
        if info.get("_type") == "playlist" and info.get("entries"):
            entries = [e for e in info["entries"] if e]
            top = entries[0] if entries else info
        else:
            top = info
        meta = {
            "uploader": top.get("uploader") or top.get("channel") or "Unknown",
            "description": top.get("description") or top.get("title") or "",
            "title": top.get("title") or "",
        }

    all_files = sorted(glob.glob(os.path.join(job_dir, "*")))
    media_files = [
        f for f in all_files
        if os.path.isfile(f) and os.path.splitext(f)[1].lower() in ALLOWED_EXTS
    ]

    return meta, media_files, job_dir


# ---------------- MESSAGE HANDLER ----------------
def escape_html(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    match = re.search(URL_REGEX, update.message.text)
    if not match:
        return

    url = match.group(0).rstrip(".,;!?)]}\"'")
    chat_id = update.effective_chat.id
    thread_id = update.message.message_thread_id
    is_group = update.effective_chat.type in ("group", "supergroup")
    extra = {"message_thread_id": thread_id} if thread_id else {}

    status_msg = None
    if not is_group:
        status_msg = await context.bot.send_message(
            chat_id=chat_id,
            text="⚡ Extracting media...",
        )

    job_dir = None
    try:
        info, files, job_dir = await asyncio.wait_for(
            asyncio.to_thread(download_media, url),
            timeout=300,
        )

        if not files:
            await context.bot.send_message(
                chat_id=chat_id,
                text="❌ No media found. The post may be private, age-restricted, or the file is over 50 MB.",
                **extra,
            )
            if status_msg:
                await context.bot.delete_message(chat_id=chat_id, message_id=status_msg.message_id)
            return

        uploader = escape_html(info.get("uploader") or "Unknown")
        description = escape_html(info.get("description") or info.get("title") or "")
        caption = f"<blockquote>👤 <b>{uploader}</b>\n\n{description[:400]}\n\n🔗 <a href='{escape_html(url)}'>Link</a></blockquote>"

        # Send multiple files in chunks of 10, caption on the very last item
        if len(files) > 1:
            chunks = [files[i:i + 10] for i in range(0, len(files), 10)]
            last_chunk_idx = len(chunks) - 1
            skipped = 0
            for chunk_idx, chunk in enumerate(chunks):
                media_group = []
                handles = []
                for i, f_path in enumerate(chunk):
                    if os.path.getsize(f_path) > MAX_UPLOAD_BYTES:
                        skipped += 1
                        logging.warning(f"Skipping large file: {f_path}")
                        continue
                    ext = os.path.splitext(f_path)[1].lower()
                    MediaClass = InputMediaVideo if ext in VIDEO_EXTS else InputMediaPhoto
                    fh = open(f_path, "rb")
                    handles.append(fh)
                    media_group.append(
                        MediaClass(
                            fh,
                            caption=caption if (chunk_idx == last_chunk_idx and i == len(chunk) - 1) else "",
                            parse_mode="HTML",
                        )
                    )
                try:
                    if media_group:
                        # Put caption on the last item that will actually be sent
                        if media_group[-1].caption == caption or chunk_idx == last_chunk_idx:
                            media_group[-1].caption = caption
                        await context.bot.send_media_group(chat_id=chat_id, media=media_group, **extra)
                finally:
                    for fh in handles:
                        fh.close()
            if skipped:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"⚠️ Skipped {skipped} file(s) larger than 50 MB.",
                    **extra,
                )

        # Send single file
        else:
            f_path = files[0]
            size = os.path.getsize(f_path)
            if size > MAX_UPLOAD_BYTES:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"❌ File is {size // (1024 * 1024)} MB, over Telegram's 50 MB bot limit. Cannot send it.",
                    **extra,
                )
                return
            ext = os.path.splitext(f_path)[1].lower()
            is_vid = ext in VIDEO_EXTS
            with open(f_path, "rb") as f:
                if is_vid:
                    await context.bot.send_video(
                        chat_id=chat_id,
                        video=f,
                        caption=caption,
                        parse_mode="HTML",
                        supports_streaming=True,
                        **extra,
                    )
                else:
                    await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=f,
                        caption=caption,
                        parse_mode="HTML",
                        **extra,
                    )

        if status_msg:
            try:
                await context.bot.delete_message(
                    chat_id=chat_id,
                    message_id=status_msg.message_id,
                )
            except Exception:
                pass

    except asyncio.TimeoutError:
        logging.error("Download timed out after 5 minutes")
        await context.bot.send_message(
            chat_id=chat_id,
            text="❌ Download timed out. The video may be too large or the site is being slow.",
            **extra,
        )

    except Exception as e:
        logging.exception("Download/send failed")
        msg = str(e)
        msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
        if "Unsupported URL" in msg:
            text = "❌ This link is not supported."
        elif "no video in this post" in msg.lower():
            text = "❌ This post has no video, and I could not get the photo."
        elif "max-filesize" in msg or "larger than" in msg:
            text = "❌ File is larger than 50 MB. Telegram bots cannot send it."
        elif "Private" in msg or "login" in msg.lower() or "sign in" in msg.lower():
            text = "❌ This post is private or needs login."
        else:
            text = f"❌ Failed: {msg[:200]}"
        await context.bot.send_message(chat_id=chat_id, text=text, **extra)
        if status_msg:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=status_msg.message_id)
            except Exception:
                pass

    finally:
        if job_dir and os.path.exists(job_dir):
            try:
                shutil.rmtree(job_dir)
            except Exception:
                pass


# ---------------- MAIN ----------------
def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN environment variable is not set!")
    print("🚀 Bot starting...")
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .read_timeout(60)
        .write_timeout(120)
        .connect_timeout(30)
        .pool_timeout(30)
        .build()
    )

    app.add_handler(CommandHandler("start", help_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.job_queue.run_repeating(cleanup_old_files, interval=3600, first=3600)
    app.run_polling()


if __name__ == "__main__":
    main()
