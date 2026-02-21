import os
import re
import glob
import uuid
import time
import socket
import asyncio
import logging
import requests
import shutil
import instaloader
from yt_dlp import YoutubeDL
from telegram import Update, InputMediaPhoto, InputMediaVideo
from telegram.ext import ApplicationBuilder, MessageHandler, ContextTypes, filters

# --- CONFIGURATION ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
DOWNLOAD_FOLDER = "downloads"
os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)

INSTAGRAM_REGEX = r"(https?://(?:www\.)?instagram\.com/(?:reel|p|tv)/[^\s?#]+)"

logging.basicConfig(level=logging.INFO)

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("telegram.ext").setLevel(logging.WARNING)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
ALLOWED_EXTS = IMAGE_EXTS | VIDEO_EXTS

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Referer": "https://www.instagram.com/",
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


# ---------------- DOWNLOAD FUNCTION ----------------
def download_instagram(url):
    socket.setdefaulttimeout(60)

    job_id = uuid.uuid4().hex
    job_dir = os.path.join(DOWNLOAD_FOLDER, job_id)
    os.makedirs(job_dir, exist_ok=True)

    shortcode_match = re.search(r"/(?:p|reel|tv)/([^/?#]+)", url)
    if not shortcode_match:
        raise Exception("Could not parse Instagram shortcode from URL.")
    shortcode = shortcode_match.group(1)

    # --- STAGE 1: yt-dlp (best for reels/videos) ---
    ydl_opts = {
        "quiet": False,
        "outtmpl": os.path.join(job_dir, "%(autonumber)s.%(ext)s"),
        "ignoreerrors": True,
        "socket_timeout": 30,
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "writethumbnail": False,
        "http_headers": HEADERS,
    }

    meta = None
    try:
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
        if info:
            meta = info
            if info.get("_type") == "playlist" and info.get("entries"):
                entries = [e for e in info["entries"] if e]
                meta = entries[0] if entries else info
    except Exception as e:
        logging.warning(f"yt-dlp stage failed: {e}")

    all_files = sorted(glob.glob(os.path.join(job_dir, "*")))
    media_files = [f for f in all_files if os.path.splitext(f)[1].lower() in ALLOWED_EXTS]

    # --- STAGE 2: Instaloader fallback (best for photos/carousels) ---
    if not media_files:
        logging.info("yt-dlp got nothing — trying instaloader...")
        try:
            L = instaloader.Instaloader(
                download_videos=True,
                download_video_thumbnails=False,
                download_geotags=False,
                download_comments=False,
                save_metadata=False,
                compress_json=False,
                post_metadata_txt_pattern="",
                quiet=True,
                request_timeout=60,
            )

            post = instaloader.Post.from_shortcode(L.context, shortcode)

            if not meta:
                meta = {
                    "uploader": post.owner_username,
                    "description": post.caption or "",
                    "title": post.caption or "",
                }

            if post.typename == "GraphSidecar":
                logging.info(f"Carousel detected — downloading {post.mediacount} items...")
                for idx, node in enumerate(post.get_sidecar_nodes()):
                    try:
                        url_to_fetch = node.video_url if node.is_video else node.display_url
                        ext = ".mp4" if node.is_video else ".jpg"
                        out_path = os.path.join(job_dir, f"{idx:03d}{ext}")
                        resp = requests.get(url_to_fetch, timeout=60, headers=HEADERS)
                        resp.raise_for_status()
                        with open(out_path, "wb") as f:
                            f.write(resp.content)
                        logging.info(f"Downloaded carousel node {idx}: {out_path}")
                    except Exception as e:
                        logging.warning(f"Failed to download carousel node {idx}: {e}")
                        continue
            else:
                try:
                    url_to_fetch = post.video_url if post.is_video else post.url
                    ext = ".mp4" if post.is_video else ".jpg"
                    out_path = os.path.join(job_dir, f"000{ext}")
                    resp = requests.get(url_to_fetch, timeout=60, headers=HEADERS)
                    resp.raise_for_status()
                    with open(out_path, "wb") as f:
                        f.write(resp.content)
                    logging.info(f"Downloaded single post: {out_path}")
                except Exception as e:
                    logging.error(f"Failed to download single post: {e}")

            all_files = sorted(glob.glob(os.path.join(job_dir, "*")))
            media_files = [
                f for f in all_files
                if os.path.splitext(f)[1].lower() in ALLOWED_EXTS
            ]

        except Exception as e:
            logging.error(f"Instaloader stage failed: {e}")

    if not meta:
        meta = {"uploader": "Instagram User", "description": "", "title": ""}

    return meta, media_files, job_dir


# ---------------- MESSAGE HANDLER ----------------
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    match = re.search(INSTAGRAM_REGEX, update.message.text)
    if not match:
        return

    url = match.group(1)
    chat_id = update.effective_chat.id
    thread_id = update.message.message_thread_id

    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="⚡ Extracting media...",
        message_thread_id=thread_id if thread_id else None,
    )

    job_dir = None
    try:
        info, files, job_dir = await asyncio.wait_for(
            asyncio.to_thread(download_instagram, url),
            timeout=300,
        )

        if not files:
            await context.bot.edit_message_text(
                "❌ No media found. This post may be private or age-restricted.",
                chat_id=chat_id,
                message_id=status_msg.message_id,
            )
            return

        # Build caption
        uploader = info.get("uploader") or info.get("channel") or "Instagram User"
        description = info.get("description") or info.get("title") or ""
        caption = f"👤 **{uploader}**\n\n{description[:400]}\n\n🔗 [Link]({url})"

        # Send carousel in chunks of 10, caption on very last item
        if len(files) > 1:
            chunks = [files[i:i+10] for i in range(0, len(files), 10)]
            last_chunk_idx = len(chunks) - 1
            for chunk_idx, chunk in enumerate(chunks):
                media_group = []
                last_item_idx = len(chunk) - 1
                for i, f_path in enumerate(chunk):
                    ext = os.path.splitext(f_path)[1].lower()
                    is_vid = ext in VIDEO_EXTS
                    MediaClass = InputMediaVideo if is_vid else InputMediaPhoto
                    media_group.append(
                        MediaClass(
                            open(f_path, "rb"),
                            caption=caption if (chunk_idx == last_chunk_idx and i == last_item_idx) else "",
                            parse_mode="Markdown",
                        )
                    )
                await context.bot.send_media_group(
                    chat_id=chat_id,
                    media=media_group,
                    message_thread_id=thread_id,
                )

        # Send single file
        else:
            f_path = files[0]
            ext = os.path.splitext(f_path)[1].lower()
            is_vid = ext in VIDEO_EXTS
            with open(f_path, "rb") as f:
                if is_vid:
                    await context.bot.send_video(
                        chat_id=chat_id,
                        video=f,
                        caption=caption,
                        parse_mode="Markdown",
                        message_thread_id=thread_id,
                        supports_streaming=True,
                    )
                else:
                    await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=f,
                        caption=caption,
                        parse_mode="Markdown",
                        message_thread_id=thread_id,
                    )

        await context.bot.delete_message(chat_id=chat_id, message_id=status_msg.message_id)

    except asyncio.TimeoutError:
        logging.error("Download timed out after 5 minutes")
        await context.bot.edit_message_text(
            "❌ Download timed out. The post may be too large or Instagram is being slow.",
            chat_id=chat_id,
            message_id=status_msg.message_id,
        )

    except Exception as e:
        logging.exception("Download/send failed")
        await context.bot.edit_message_text(
            f"❌ Failed: {str(e)[:200]}",
            chat_id=chat_id,
            message_id=status_msg.message_id,
        )

    finally:
        if job_dir and os.path.exists(job_dir):
            try:
                shutil.rmtree(job_dir)
            except Exception:
                pass


# ---------------- MAIN ----------------
def main():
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

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    # Wipe and recreate downloads folder every hour
    app.job_queue.run_repeating(cleanup_old_files, interval=3600, first=3600)

    app.run_polling()


if __name__ == "__main__":
    main()
