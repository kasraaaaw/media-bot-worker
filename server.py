import os
import re
import math
import glob
import asyncio
import subprocess
import tempfile
import logging
from typing import Optional
import aiohttp
import requests
from fastapi import FastAPI, Header, HTTPException, BackgroundTasks
from pydantic import BaseModel
from telethon import TelegramClient
from telethon.sessions import StringSession
import yt_dlp

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("MTProto-Uploader")

API_ID = int(os.environ.get("API_ID", "0") or "0")
API_HASH = os.environ.get("API_HASH", "").strip()
SESSION_STRING = os.environ.get("SESSION_STRING", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "").strip()

app = FastAPI(title="MTProto Telegram Uploader", version="1.0.0")

client: Optional[TelegramClient] = None

@app.on_event("startup")
async def startup_event():
    global client
    if API_ID and API_HASH and SESSION_STRING:
        try:
            client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
            await client.connect()
            if await client.is_user_authorized():
                me = await client.get_me()
                logger.info(f"Connected to Telegram as: {me.first_name} (@{me.username})")
            else:
                logger.warning("Session string provided but user is not authorized.")
        except Exception as e:
            logger.error(f"Failed to initialize Telethon: {e}")

def verify_token(authorization: Optional[str] = Header(None)):
    if AUTH_TOKEN:
        expected = f"Bearer {AUTH_TOKEN}"
        if not authorization or authorization.strip() != expected:
            raise HTTPException(status_code=401, detail="Unauthorized")

class UploadRequest(BaseModel):
    url: str
    chat_id: int
    caption: Optional[str] = ""
    title: Optional[str] = "Media"
    as_document: Optional[bool] = False
    max_height: Optional[int] = None
    quality: Optional[str] = None
    format: Optional[str] = None

@app.get("/")
async def root():
    return {
        "service": "MTProto Telegram 2GB Uploader",
        "status": "online",
        "endpoints": ["/status", "/upload"]
    }

@app.get("/status")
async def get_status(authorization: Optional[str] = Header(None)):
    verify_token(authorization)
    if client and client.is_connected():
        try:
            me = await client.get_me()
            return {
                "ok": True,
                "connected": True,
                "mode": "mtproto",
                "account": {
                    "id": me.id,
                    "first_name": me.first_name,
                    "username": me.username,
                    "phone": getattr(me, "phone", "")
                }
            }
        except Exception as e:
            return {"ok": False, "connected": False, "error": str(e)}
    if BOT_TOKEN:
        return {
            "ok": True,
            "connected": True,
            "mode": "bot_api",
            "account": {
                "id": 0,
                "first_name": "Bot API + ffmpeg",
                "username": "bot_api_mode",
                "phone": ""
            }
        }
    return {
        "ok": False,
        "connected": False,
        "error": "CLIENT_NOT_INITIALIZED",
        "message": "Set BOT_TOKEN (or API_ID, API_HASH and SESSION_STRING) in Environment Secrets."
    }

async def tg_bot_send_message(chat_id: int, text: str):
    if not BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    async with aiohttp.ClientSession() as session:
        await session.post(url, json={"chat_id": chat_id, "text": text})

async def tg_bot_send_video(chat_id: int, file_path: str, caption: str, as_document: bool = False):
    method = "sendDocument" if as_document else "sendVideo"
    field = "document" if as_document else "video"
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    timeout = aiohttp.ClientTimeout(total=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        with open(file_path, "rb") as f:
            data = aiohttp.FormData()
            data.add_field("chat_id", str(chat_id))
            data.add_field("caption", caption[:1024])
            if not as_document:
                data.add_field("supports_streaming", "true")
            data.add_field(field, f, filename=os.path.basename(file_path), content_type="video/mp4")
            async with session.post(url, data=data) as resp:
                res = await resp.json()
                if not res.get("ok"):
                    raise RuntimeError(f"Telegram {method} failed: {res.get('description', resp.status)}")

def split_mp4_for_bot_api(input_path: str, out_dir: str, max_mb: float = 44.0):
    size_bytes = os.path.getsize(input_path)
    max_bytes = int(max_mb * 1024 * 1024)
    if size_bytes <= max_bytes:
        return [input_path]
    dur_out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", input_path],
        text=True
    ).strip()
    duration = float(dur_out or 0)
    num_parts = max(2, math.ceil(size_bytes / max_bytes))
    seg_time = max(10, int(duration / num_parts)) if duration > 0 else 180
    pattern = os.path.join(out_dir, "part_%03d.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-i", input_path, "-c", "copy", "-map", "0", "-f", "segment", "-segment_time", str(seg_time), "-reset_timestamps", "1", pattern],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    parts = sorted(glob.glob(os.path.join(out_dir, "part_*.mp4")))
    return parts if parts else [input_path]

async def process_and_upload(req: UploadRequest):
    has_mtproto = bool(client and client.is_connected())
    if not has_mtproto and not BOT_TOKEN:
        logger.error("Neither MTProto client nor BOT_TOKEN is configured")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = os.path.join(tmpdir, "video.%(ext)s")
        ydl_format = "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b"
        if req.max_height and req.max_height > 0:
            h = min(int(req.max_height), 480)
            ydl_format = f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/b[height<={h}][ext=mp4]/b[height<={h}]/bv*[ext=mp4]+ba[ext=m4a]/b"
        elif req.format and req.format.strip():
            ydl_format = req.format.strip()

        ydl_opts = {
            "outtmpl": out_path,
            "format": ydl_format,
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "max_filesize": 2000 * 1024 * 1024,
        }

        loop = asyncio.get_event_loop()
        is_direct_mp4 = ("/dlproxy/" in req.url) or bool(re.search(r"\.mp4(?:\?|$)", req.url, re.IGNORECASE))

        def download_media():
            if is_direct_mp4:
                direct_path = os.path.join(tmpdir, "video.mp4")
                max_bytes = 2000 * 1024 * 1024
                written = 0
                with requests.get(
                    req.url,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; MediaBot/1.0)"},
                    stream=True,
                    timeout=(20, 600),
                    allow_redirects=True,
                ) as resp:
                    resp.raise_for_status()
                    with open(direct_path, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            written += len(chunk)
                            if written > max_bytes:
                                raise ValueError("File exceeds 2GB limit")
                            f.write(chunk)
                return direct_path, req.title or "Video"

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(req.url, download=True)
                downloaded_file = ydl.prepare_filename(info)
                base, _ = os.path.splitext(downloaded_file)
                mp4_file = base + ".mp4"
                if os.path.exists(mp4_file):
                    downloaded_file = mp4_file
                return downloaded_file, info.get("title", req.title)

        try:
            downloaded_file, detected_title = await loop.run_in_executor(None, download_media)
            if not os.path.exists(downloaded_file):
                logger.error("Downloaded file not found")
                return

            caption = req.caption or f"🎬 {detected_title}"
            if has_mtproto:
                await client.send_file(
                    req.chat_id,
                    downloaded_file,
                    caption=caption,
                    force_document=req.as_document,
                    supports_streaming=True
                )
            else:
                parts = await loop.run_in_executor(None, split_mp4_for_bot_api, downloaded_file, tmpdir)
                total = len(parts)
                for idx, part_path in enumerate(parts, start=1):
                    part_cap = f"{caption}\n📦 بخش {idx} از {total}" if total > 1 else caption
                    await tg_bot_send_video(req.chat_id, part_path, part_cap, as_document=bool(req.as_document))
            logger.info(f"Successfully uploaded {downloaded_file} to {req.chat_id}")
        except Exception as e:
            logger.error(f"Error during download/upload: {e}")
            err_msg = f"❌ خطا در دانلود/تبدیل ویدیو:\n{str(e)[:200]}"
            try:
                if has_mtproto:
                    await client.send_message(req.chat_id, err_msg)
                elif BOT_TOKEN:
                    await tg_bot_send_message(req.chat_id, err_msg)
            except Exception:
                pass

@app.post("/upload")
async def trigger_upload(
    req: UploadRequest,
    background_tasks: BackgroundTasks,
    authorization: Optional[str] = Header(None)
):
    verify_token(authorization)
    if (not client or not client.is_connected()) and not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Neither MTProto client nor BOT_TOKEN is configured")

    background_tasks.add_task(process_and_upload, req)
    return {
        "ok": True,
        "status": "queued",
        "message": "Upload queued via background worker"
    }
