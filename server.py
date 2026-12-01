import os
import re
import asyncio
import tempfile
import logging
from typing import Optional
import requests
from fastapi import FastAPI, Header, HTTPException, BackgroundTasks
from pydantic import BaseModel
from telethon import TelegramClient
from telethon.sessions import StringSession
import yt_dlp

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("MTProto-Uploader")

API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
SESSION_STRING = os.environ.get("SESSION_STRING", "")
AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "")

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
    if not client or not client.is_connected():
        return {
            "ok": False,
            "connected": False,
            "error": "CLIENT_NOT_INITIALIZED",
            "message": "Set API_ID, API_HASH and SESSION_STRING in Environment Secrets."
        }
    try:
        me = await client.get_me()
        return {
            "ok": True,
            "connected": True,
            "account": {
                "id": me.id,
                "first_name": me.first_name,
                "username": me.username,
                "phone": getattr(me, "phone", "")
            }
        }
    except Exception as e:
        return {"ok": False, "connected": False, "error": str(e)}

async def process_and_upload(req: UploadRequest):
    if not client or not client.is_connected():
        logger.error("Client not connected")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = os.path.join(tmpdir, "video.%(ext)s")
        ydl_format = "best[ext=mp4]/best"
        if req.max_height and req.max_height > 0:
            h = min(int(req.max_height), 480)
            ydl_format = f"best[height<={h}][ext=mp4]/best[height<={h}]/best[ext=mp4]/best"
        elif req.format and req.format.strip():
            ydl_format = req.format.strip()
        ydl_opts = {
            "outtmpl": out_path,
            "format": ydl_format,
            "quiet": True,
            "no_warnings": True,
            "max_filesize": 2000 * 1024 * 1024, # 2 GB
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
                return downloaded_file, info.get("title", req.title)

        try:
            downloaded_file, detected_title = await loop.run_in_executor(None, download_media)
            if not os.path.exists(downloaded_file):
                logger.error("Downloaded file not found")
                return

            caption = req.caption or f"🎬 **{detected_title}**\n\n⚡ آپلود اختصاصی با پروتکل MTProto بدون محدودیت حجم"
            await client.send_file(
                req.chat_id,
                downloaded_file,
                caption=caption,
                force_document=req.as_document,
                supports_streaming=True
            )
            logger.info(f"Successfully uploaded {downloaded_file} to {req.chat_id}")
        except Exception as e:
            logger.error(f"Error during download/upload: {e}")
            try:
                await client.send_message(
                    req.chat_id,
                    f"❌ خطا در دانلود/آپلود فایل MTProto:\n`{str(e)[:200]}`"
                )
            except Exception:
                pass

@app.post("/upload")
async def trigger_upload(
    req: UploadRequest,
    background_tasks: BackgroundTasks,
    authorization: Optional[str] = Header(None)
):
    verify_token(authorization)
    if not client or not client.is_connected():
        raise HTTPException(status_code=503, detail="MTProto Telegram Client is not connected")

    background_tasks.add_task(process_and_upload, req)
    return {
        "ok": True,
        "status": "queued",
        "message": "Upload queued via background worker"
    }
