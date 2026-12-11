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

def write_ig_cookiefile(raw_cookie: Optional[str], out_dir: str) -> Optional[str]:
    cookie_str = (raw_cookie or os.environ.get("IG_COOKIE", "") or "").strip()
    if not cookie_str:
        return None
    cookie_path = os.path.join(out_dir, "ig_cookies.txt")
    if "\t" in cookie_str or cookie_str.startswith("# Netscape"):
        with open(cookie_path, "w", encoding="utf-8") as f:
            f.write(cookie_str)
        return cookie_path
    lines = ["# Netscape HTTP Cookie File"]
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, val = part.split("=", 1)
        name = name.strip()
        val = val.strip()
        if name and val:
            lines.append(f".instagram.com\tTRUE\t/\tTRUE\t2147483647\t{name}\t{val}")
    if len(lines) <= 1:
        return None
    with open(cookie_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return cookie_path

def resolve_ig_via_api(url: str, raw_cookie: Optional[str]) -> Optional[dict]:
    cookie_str = (raw_cookie or os.environ.get("IG_COOKIE", "") or "").strip()
    csrf = "missing"
    m_csrf = re.search(r"csrftoken=([^;\s]+)", cookie_str)
    if m_csrf:
        csrf = m_csrf.group(1)
    m_story = re.search(r"instagram\.com/stories/([A-Za-z0-9_.]+)(?:/(\d+))?", url, re.I)
    story_user = m_story.group(1) if m_story and m_story.group(1).lower() != "highlights" else None
    story_id = m_story.group(2) if m_story and m_story.group(2) else None
    web_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    mob_ua = "Instagram 315.0.0.33.109 Android (33/13; 420dpi; 1080x2400; samsung; SM-G998B; o1s; exynos2100)"
    diag = []

    def extract_item(item: dict):
        if not isinstance(item, dict):
            return None
        title = str((item.get("caption") or {}).get("text") or "Instagram Media")[:60]
        v = (item.get("video_versions") or [{}])[0].get("url") or item.get("video_url")
        if v:
            return {"ok": True, "url": v, "title": title, "is_video": True}
        img = ((item.get("image_versions2") or {}).get("candidates") or [{}])[0].get("url") or item.get("display_url")
        if img:
            return {"ok": True, "url": img, "title": title, "is_video": False}
        return None

    if story_id:
        for label, ck in ([("ck", cookie_str)] if cookie_str else []) + [("anon", "")]:
            hdrs = {"User-Agent": mob_ua, "X-IG-App-ID": "936619743392459", "Accept": "*/*"}
            if ck:
                hdrs["Cookie"] = ck
                hdrs["X-CSRFToken"] = csrf
            try:
                r = requests.get(f"https://i.instagram.com/api/v1/media/{story_id}/info/", headers=hdrs, timeout=6)
                diag.append(f"m_{label}:{r.status_code}")
                if r.ok:
                    j = r.json()
                    items = j.get("items") or []
                    diag.append(f"keys:{list(j.keys())[:5]}")
                    if items:
                        res = extract_item(items[0])
                        if res:
                            return res
            except Exception as e:
                diag.append(f"m_{label}:exc")

    if story_user:
        for label, ck in ([("ck", cookie_str)] if cookie_str else []) + [("anon", "")]:
            hdrs = {
                "User-Agent": web_ua,
                "X-IG-App-ID": "936619743392459",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"https://www.instagram.com/{story_user}/",
            }
            if ck:
                hdrs["Cookie"] = ck
                hdrs["X-CSRFToken"] = csrf
            try:
                pr = requests.get(f"https://i.instagram.com/api/v1/users/web_profile_info/?username={story_user}", headers=hdrs, timeout=6)
                diag.append(f"p_{label}:{pr.status_code}")
                if pr.ok:
                    uid = str((((pr.json() or {}).get("data") or {}).get("user") or {}).get("id") or "")
                    if uid:
                        tr = requests.get(f"https://i.instagram.com/api/v1/feed/reels_media/?reel_ids={uid}", headers=hdrs, timeout=6)
                        diag.append(f"t_{label}:{tr.status_code}")
                        if tr.ok:
                            tj = tr.json() or {}
                            items = ((tj.get("reels") or {}).get(uid) or {}).get("items") or ((tj.get("reels_media") or [{}])[0].get("items")) or []
                            if items:
                                chosen = next((it for it in items if str(it.get("pk") or "") == str(story_id) or str(it.get("id") or "").split("_")[0] == str(story_id)), items[0]) if story_id else items[0]
                                res = extract_item(chosen)
                                if res:
                                    return res
            except Exception:
                diag.append(f"p_{label}:exc")
    for aj in ["https://saveig.app/api/ajaxSearch", "https://v3.saveig.app/api/ajaxSearch", "https://snapinsta.app/api/ajaxSearch"]:
        try:
            sr = requests.post(aj, data={"q": url, "t": "media", "lang": "en"}, headers={"User-Agent": web_ua, "X-Requested-With": "XMLHttpRequest", "Referer": "https://saveig.app/"}, timeout=6)
            diag.append(f"sv:{sr.status_code}")
            if sr.ok:
                sd = sr.json() or {}
                hs = str(sd.get("data") or "")
                vm = re.search(r"""href=['"](https?://[^'"]+\.mp4[^'"]*)['"]""", hs, re.I)
                if vm:
                    return {"ok": True, "url": vm.group(1).replace("&amp;", "&"), "title": "Instagram Video", "is_video": True}
        except Exception:
            diag.append("sv:exc")
    return {"ok": False, "diag": "|".join(diag)}

class ResolveRequest(BaseModel):
    url: str
    ig_cookie: Optional[str] = None

class UploadRequest(BaseModel):
    url: str
    chat_id: int
    caption: Optional[str] = ""
    title: Optional[str] = "Media"
    as_document: Optional[bool] = False
    max_height: Optional[int] = None
    quality: Optional[str] = None
    format: Optional[str] = None
    storage_chat_id: Optional[str] = None
    source_url: Optional[str] = None
    cache_sync_url: Optional[str] = None
    ig_cookie: Optional[str] = None

@app.get("/")
async def root():
    return {
        "service": "MTProto Telegram 2GB Uploader",
        "status": "online",
        "endpoints": ["/status", "/upload", "/resolve"]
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
                msg = res.get("result") or {}
                media_obj = msg.get(field) or msg.get("document") or msg.get("video") or {}
                return {
                    "message_id": msg.get("message_id"),
                    "file_id": media_obj.get("file_id"),
                    "method": method,
                    "field": field,
                }

async def archive_to_storage_channel(storage_chat_id: str, uploaded_parts: list, title: str, source_url: str):
    if not BOT_TOKEN or not storage_chat_id or not str(storage_chat_id).strip().startswith("-"):
        return
    target = str(storage_chat_id).strip()
    total = len(uploaded_parts)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        for idx, p in enumerate(uploaded_parts, start=1):
            fid = p.get("file_id")
            if not fid:
                continue
            method = p.get("method") or "sendVideo"
            field = p.get("field") or ("document" if method == "sendDocument" else "video")
            part_line = f" (بخش {idx} از {total})" if total > 1 else ""
            cap = f"📁 [آرشیو رسانه]\nنام: {title}{part_line}\n"
            if source_url:
                cap += f"منبع: {source_url}"
            try:
                await session.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                    json={"chat_id": target, field: fid, "caption": cap.strip()[:1024]},
                )
            except Exception as exc:
                logger.warning(f"Archive send failed: {exc}")

async def sync_archive_cache(cache_sync_url: str, source_url: str, title: str, uploaded_parts: list):
    if not cache_sync_url or not source_url or not uploaded_parts:
        return
    headers = {"Content-Type": "application/json"}
    if AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {AUTH_TOKEN}"
    payload = {
        "source_url": source_url,
        "title": title,
        "parts": [
            {
                "fileId": p.get("file_id"),
                "method": p.get("method") or "sendVideo",
                "caption": p.get("caption") or "",
            }
            for p in uploaded_parts
            if p.get("file_id")
        ],
    }
    if not payload["parts"]:
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            await session.post(cache_sync_url, json=payload, headers=headers)
    except Exception as exc:
        logger.warning(f"Cache sync failed: {exc}")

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

        ig_ck_file = write_ig_cookiefile(req.ig_cookie, tmpdir) if "instagram.com" in req.url.lower() else None
        ydl_opts = {
            "outtmpl": out_path,
            "format": ydl_format,
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "max_filesize": 2000 * 1024 * 1024,
        }
        if ig_ck_file:
            ydl_opts["cookiefile"] = ig_ck_file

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
            uploaded_parts = []
            if has_mtproto:
                sent_msg = await client.send_file(
                    req.chat_id,
                    downloaded_file,
                    caption=caption,
                    force_document=req.as_document,
                    supports_streaming=True
                )
                if req.storage_chat_id and str(req.storage_chat_id).strip().startswith("-"):
                    try:
                        await client.send_file(
                            int(str(req.storage_chat_id).strip()),
                            sent_msg.media,
                            caption=f"📁 [آرشیو رسانه]\nنام: {detected_title}\nمنبع: {req.source_url or req.url}"[:1024],
                        )
                    except Exception as arch_exc:
                        logger.warning(f"MTProto archive failed: {arch_exc}")
            else:
                parts = await loop.run_in_executor(None, split_mp4_for_bot_api, downloaded_file, tmpdir)
                total = len(parts)
                for idx, part_path in enumerate(parts, start=1):
                    part_cap = f"{caption}\n📦 بخش {idx} از {total}" if total > 1 else caption
                    up_info = await tg_bot_send_video(req.chat_id, part_path, part_cap, as_document=bool(req.as_document))
                    up_info["caption"] = part_cap
                    uploaded_parts.append(up_info)
                if req.storage_chat_id:
                    await archive_to_storage_channel(req.storage_chat_id, uploaded_parts, detected_title or req.title or "Video", req.source_url or "")
                if req.cache_sync_url and req.source_url:
                    await sync_archive_cache(req.cache_sync_url, req.source_url, detected_title or req.title or "Video", uploaded_parts)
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


@app.post("/resolve")
async def resolve_media(
    req: ResolveRequest,
    authorization: Optional[str] = Header(None)
):
    verify_token(authorization)
    loop = asyncio.get_event_loop()

    def _extract():
        api_diag = ""
        if "instagram.com" in req.url.lower():
            api_res = resolve_ig_via_api(req.url, req.ig_cookie)
            if api_res and api_res.get("ok") and api_res.get("url"):
                return api_res
            if api_res and api_res.get("diag"):
                api_diag = api_res["diag"]
        with tempfile.TemporaryDirectory() as tmpdir:
            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "format": "b[ext=mp4]/bv*[ext=mp4]+ba[ext=m4a]/b/best",
            }
            if "instagram.com" in req.url.lower():
                ck = write_ig_cookiefile(req.ig_cookie, tmpdir)
                if ck:
                    ydl_opts["cookiefile"] = ck
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(req.url, download=False)
                    if isinstance(info, dict) and info.get("entries"):
                        entries = [e for e in info["entries"] if isinstance(e, dict)]
                        m_id = re.search(r"/stories/[^/]+/(\d+)", req.url)
                        chosen = None
                        if m_id and entries:
                            for e in entries:
                                if str(e.get("id", "")).split("_")[0] == m_id.group(1):
                                    chosen = e
                                    break
                        info = chosen or (entries[0] if entries else info)
                    if not isinstance(info, dict):
                        return {"ok": False, "error": f"NO_INFO ({api_diag})"}
                    direct_url = info.get("url")
                    formats = info.get("formats") or []
                    if not direct_url and formats:
                        mp4s = [f for f in formats if f.get("url") and f.get("ext") == "mp4" and f.get("vcodec") != "none"]
                        chosen_fmt = mp4s[-1] if mp4s else next((f for f in reversed(formats) if f.get("url")), None)
                        if chosen_fmt:
                            direct_url = chosen_fmt.get("url")
                    if not direct_url:
                        return {"ok": False, "error": f"NO_DIRECT_URL ({api_diag})"}
                    ext = str(info.get("ext") or "").lower()
                    is_video = ext not in ("jpg", "jpeg", "png", "webp")
                    return {
                        "ok": True,
                        "url": direct_url,
                        "title": str(info.get("title") or "Instagram Media")[:60],
                        "is_video": is_video,
                    }
            except Exception as ydl_exc:
                return {"ok": False, "error": f"{api_diag} | {str(ydl_exc)[:160]}"}

    return await loop.run_in_executor(None, _extract)
