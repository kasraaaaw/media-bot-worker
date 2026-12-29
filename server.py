import os
import re
import math
import glob
import json
import time
import random
import shutil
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

def write_yt_cookiefile(raw_cookie: Optional[str], out_dir: str) -> Optional[str]:
    cookie_str = (raw_cookie or os.environ.get("YT_COOKIE", "") or os.environ.get("YOUTUBE_COOKIE", "") or "").strip()
    if not cookie_str:
        return None
    cookie_path = os.path.join(out_dir, "yt_cookies.txt")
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
            lines.append(f".youtube.com\tTRUE\t/\tTRUE\t2147483647\t{name}\t{val}")
    if len(lines) <= 1:
        return None
    with open(cookie_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return cookie_path

def resolve_ig_via_treg(url: str, treg_token: Optional[str]) -> Optional[dict]:
    token = (treg_token or os.environ.get("TREG_API_KEY", "") or "").strip()
    if not token:
        return None
    diag = []

    def _extract_anyapi(item: dict, fallback_title: str = "Instagram Media"):
        if not isinstance(item, dict):
            return None
        v = str(
            item.get("videoUrl")
            or item.get("video_url")
            or ((item.get("videos") or [{}])[0].get("url") if isinstance(item.get("videos"), list) and item.get("videos") else "")
            or ((item.get("videoVersions") or [{}])[0].get("url") if isinstance(item.get("videoVersions"), list) and item.get("videoVersions") else "")
            or ((item.get("video_versions") or [{}])[0].get("url") if isinstance(item.get("video_versions"), list) and item.get("video_versions") else "")
            or ""
        ).strip()
        cap = item.get("caption")
        title_base = cap if isinstance(cap, str) else ((cap or {}).get("text") if isinstance(cap, dict) else "")
        title = str(title_base or item.get("title") or item.get("owner") or item.get("username") or fallback_title)[:60]
        if v.startswith("http"):
            return {"ok": True, "url": v, "title": title, "is_video": True}
        img_raw = item.get("imageUrl") or item.get("image_url") or item.get("displayUrl") or item.get("display_url")
        if not img_raw:
            im = item.get("image")
            img_raw = im if isinstance(im, str) else ((im or {}).get("url") if isinstance(im, dict) else "")
        if not img_raw:
            cands = ((item.get("image_versions2") or {}).get("candidates") or [])
            if isinstance(cands, list) and cands and isinstance(cands[0], dict):
                img_raw = cands[0].get("url")
        img = str(img_raw or "").strip()
        if img.startswith("http"):
            return {"ok": True, "url": img, "title": title, "is_video": False}
        return None

    m_story = re.search(r"instagram\.com/stories/([A-Za-z0-9_.]+)(?:/(\d+))?", url, re.I)
    if m_story and m_story.group(1).lower() != "highlights":
        story_user = m_story.group(1)
        story_id = m_story.group(2)
        try:
            r = requests.post(
                "https://treg.to/call/anyapi.instagram.stories_full:free",
                headers={"X-Treg-Token": token, "Content-Type": "application/json"},
                json={"username": story_user},
                timeout=12,
            )
            if r.ok:
                j = r.json() or {}
                items = ((j.get("output") or {}).get("data") or {}).get("items") or (j.get("data") or {}).get("items") or []
                if isinstance(items, list) and items:
                    chosen = next(
                        (it for it in items if str(it.get("id") or "").split("_")[0] == str(story_id) or str(it.get("pk") or "") == str(story_id)),
                        items[0],
                    ) if story_id else items[0]
                    res = _extract_anyapi(chosen, "Instagram Story")
                    if res:
                        return res
                diag.append("rw_treg_st:empty")
            else:
                diag.append(f"rw_treg_st:{r.status_code}({r.text[:60]})")
        except Exception as e:
            diag.append(f"rw_treg_st:{type(e).__name__}")
        return {"ok": False, "diag": "|".join(diag)}

    m_code = re.search(r"instagram\.com/(?:reel|reels|p|tv|post)/([A-Za-z0-9_-]+)", url, re.I)
    shortcode = m_code.group(1) if m_code else None
    is_post = bool(re.search(r"instagram\.com/p/", url, re.I))
    canonical = f"https://www.instagram.com/{'p' if is_post else 'reel'}/{shortcode}/" if shortcode else url

    try:
        code_or_url = shortcode or canonical
        r = requests.get(
            "https://treg.to/call/tikhub.instagram-v2-fetch-post-info:free",
            params={"code_or_url": code_or_url},
            headers={"X-Treg-Token": token},
            timeout=10,
        )
        if r.ok:
            j = r.json() or {}
            item = ((j.get("data") or {}).get("data")) or ((j.get("raw") or {}).get("data")) or ((j.get("output") or {}).get("data")) or {}
            res = _extract_anyapi(item, "Instagram Reel")
            if res:
                return res
            diag.append("rw_treg_tk:empty")
        else:
            diag.append(f"rw_treg_tk:{r.status_code}({r.text[:60]})")
    except Exception as e:
        diag.append(f"rw_treg_tk:{type(e).__name__}")

    try:
        r = requests.post(
            "https://treg.to/call/anyapi.instagram.post.detail:free",
            headers={"X-Treg-Token": token, "Content-Type": "application/json"},
            json={"url": canonical},
            timeout=12,
        )
        if r.ok:
            j = r.json() or {}
            item = ((j.get("output") or {}).get("data")) or ((j.get("data") or {}).get("data")) or (j.get("data") if isinstance(j.get("data"), dict) else {})
            res = _extract_anyapi(item, "Instagram Reel")
            if res:
                return res
            diag.append("rw_treg_aa:empty")
        else:
            diag.append(f"rw_treg_aa:{r.status_code}({r.text[:60]})")
    except Exception as e:
        diag.append(f"rw_treg_aa:{type(e).__name__}")

    return {"ok": False, "diag": "|".join(diag)}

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
    treg_token: Optional[str] = None
    yt_cookie: Optional[str] = None
    yt_cookie_backup: Optional[str] = None
    audio_only: Optional[bool] = False
    max_part_mb: Optional[float] = 44.0
    batch_size: Optional[int] = 0

class SendBatchRequest(BaseModel):
    job_id: str
    start_part: int = 1
    batch_size: int = 3
    chat_id: int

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
    yt_cookie: Optional[str] = None
    yt_cookie_backup: Optional[str] = None
    audio_only: Optional[bool] = False
    max_part_mb: Optional[float] = 44.0
    batch_size: Optional[int] = 0

class SendBatchRequest(BaseModel):
    job_id: str
    start_part: int = 1
    batch_size: int = 3
    chat_id: int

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

async def tg_bot_send_message(chat_id: int, text: str, reply_markup: Optional[dict] = None, parse_mode: Optional[str] = None):
    if not BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload) as resp:
                data = await resp.json()
                return (data.get("result") or {}).get("message_id")
    except Exception:
        return None

async def tg_bot_edit_message(chat_id: int, message_id: Optional[int], text: str):
    if not BOT_TOKEN or not message_id:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageText"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            await session.post(url, json={"chat_id": chat_id, "message_id": int(message_id), "text": text})
    except Exception:
        pass

def _format_yt_part_caption(title: str, quality_label: str, part_num: int, total_parts: int) -> str:
    clean_title = (title or "Video").strip()
    lines = [f"🎬 {clean_title}"]
    if quality_label:
        lines.append(f"📺 کیفیت: {quality_label}")
    if total_parts > 1:
        lines.append(f"📦 بخش {part_num} از {total_parts}")
    return "\n".join(lines)

def _probe_video_meta(file_path: str):
    duration, width, height = 0, 0, 0
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration",
             "-of", "json", file_path],
            text=True, timeout=15
        )
        info = json.loads(out or "{}")
        streams = info.get("streams") or []
        if streams:
            width = int(streams[0].get("width") or 0)
            height = int(streams[0].get("height") or 0)
        duration = int(round(float((info.get("format") or {}).get("duration") or 0)))
    except Exception as exc:
        logger.warning(f"ffprobe meta failed: {exc}")
    return duration, width, height

def _extract_thumbnail(file_path: str, thumb_path: str) -> bool:
    for seek in ("1", "0"):
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-ss", seek, "-i", file_path, "-vframes", "1", "-vf", "scale=320:-2", "-q:v", "5", thumb_path],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15
            )
            if os.path.isfile(thumb_path) and os.path.getsize(thumb_path) > 0:
                return True
        except Exception:
            continue
    return False

async def tg_bot_send_video(chat_id: int, file_path: str, caption: str, as_document: bool = False, status_msg_id: Optional[int] = None, part_num: int = 0):
    method = "sendDocument" if as_document else "sendVideo"
    field = "document" if as_document else "video"
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    timeout = aiohttp.ClientTimeout(total=120, sock_connect=20, sock_read=45)
    thumb_path = ""
    thumb_fp = None
    try:
        if as_document:
            duration, width, height = 0, 0, 0
        else:
            duration, width, height = await asyncio.to_thread(_probe_video_meta, file_path)
            cand_thumb = file_path + ".thumb.jpg"
            if await asyncio.to_thread(_extract_thumbnail, file_path, cand_thumb):
                thumb_path = cand_thumb
        last_up_err = None
        for attempt in range(2):
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    with open(file_path, "rb") as f:
                        data = aiohttp.FormData()
                        data.add_field("chat_id", str(chat_id))
                        data.add_field("caption", caption[:1024])
                        if not as_document:
                            data.add_field("supports_streaming", "true")
                            if duration > 0:
                                data.add_field("duration", str(duration))
                            if width > 0:
                                data.add_field("width", str(width))
                            if height > 0:
                                data.add_field("height", str(height))
                            if thumb_path:
                                thumb_fp = open(thumb_path, "rb")
                                data.add_field("thumbnail", thumb_fp, filename="thumb.jpg", content_type="image/jpeg")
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
            except (asyncio.TimeoutError, aiohttp.ClientError) as up_exc:
                last_up_err = up_exc
                if thumb_fp:
                    try:
                        thumb_fp.close()
                    except Exception:
                        pass
                    thumb_fp = None
                if attempt == 0:
                    if status_msg_id and part_num > 0:
                        await tg_bot_edit_message(chat_id, status_msg_id, f"🔄 آپلود پارت {part_num} کند شد؛ تلاش مجدد...")
                    await asyncio.sleep(2)
                    continue
                raise last_up_err
    finally:
        if thumb_fp:
            try:
                thumb_fp.close()
            except Exception:
                pass
        if thumb_path and os.path.exists(thumb_path):
            try:
                os.remove(thumb_path)
            except Exception:
                pass

async def archive_to_storage_channel(storage_chat_id: str, uploaded_parts: list, title: str, source_url: str, total_parts: int = 0, start_index: int = 1):
    if not BOT_TOKEN or not storage_chat_id or not str(storage_chat_id).strip().startswith("-"):
        return
    target = str(storage_chat_id).strip()
    total = int(total_parts) if total_parts and total_parts > 0 else len(uploaded_parts)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        for offset, p in enumerate(uploaded_parts):
            fid = p.get("file_id")
            if not fid:
                continue
            part_num = int(p.get("part_num") or (start_index + offset))
            method = p.get("method") or "sendVideo"
            field = p.get("field") or ("document" if method == "sendDocument" else "video")
            part_line = f" (بخش {part_num} از {total})" if total > 1 else ""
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

def _cleanup_old_yt_batches(root_dir: str = "/tmp/yt_batches", max_age_sec: int = 7200):
    try:
        if not os.path.isdir(root_dir):
            return
        now = time.time()
        for name in os.listdir(root_dir):
            p = os.path.join(root_dir, name)
            try:
                if os.path.isdir(p) and (now - os.path.getmtime(p)) > max_age_sec:
                    shutil.rmtree(p, ignore_errors=True)
            except Exception:
                pass
    except Exception:
        pass

async def _send_yt_batch_from_dir(job_id: str, start_part: int, batch_size: int, chat_id: int, status_msg_id: Optional[int] = None):
    try:
        job_dir = os.path.join("/tmp/yt_batches", re.sub(r"[^A-Za-z0-9_-]", "", job_id))
        meta_path = os.path.join(job_dir, "meta.json")
        if not os.path.isfile(meta_path):
            await tg_bot_send_message(chat_id, "⚠️ این درخواست منقضی شده است؛ لطفاً لینک را دوباره بفرستید.")
            return False
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        parts = meta.get("parts") or []
        total = len(parts)
        if total == 0:
            return False
        start_idx = max(0, int(start_part) - 1)
        end_idx = min(total - 1, start_idx + max(1, int(batch_size)) - 1)
        storage_chat_id = meta.get("storage_chat_id") or ""
        title = meta.get("title") or "Video"
        quality_label = meta.get("quality_label") or ""
        source_url = meta.get("source_url") or ""
        as_doc = bool(meta.get("as_document", False))
        if not status_msg_id:
            status_msg_id = await tg_bot_send_message(chat_id, f"📤 [۳/۴] در حال ارسال پارت {start_idx + 1} از {total}...")
        sent_now = []
        for idx in range(start_idx, end_idx + 1):
            part_path = parts[idx]
            if not os.path.isfile(part_path):
                continue
            part_num = idx + 1
            await tg_bot_edit_message(chat_id, status_msg_id, f"📤 [۳/۴] در حال ارسال پارت {part_num} از {total}...")
            part_cap = _format_yt_part_caption(title, quality_label, part_num, total)
            up_info = await tg_bot_send_video(chat_id, part_path, part_cap, as_document=as_doc, status_msg_id=status_msg_id, part_num=part_num)
            up_info["caption"] = part_cap
            up_info["part_num"] = part_num
            sent_now.append(up_info)
        if storage_chat_id and sent_now:
            await archive_to_storage_channel(storage_chat_id, sent_now, title, source_url, total_parts=total, start_index=start_idx + 1)
        await tg_bot_edit_message(chat_id, status_msg_id, f"✅ ارسال پارت‌های {start_idx + 1} تا {end_idx + 1} از {total} انجام شد.")
        if end_idx < total - 1:
            next_start = end_idx + 2
            next_end = min(total, next_start + max(1, int(batch_size)) - 1)
            next_count = next_end - next_start + 1
            btn_text = f"📦 ارسال {next_count} پارت بعدی (بخش {next_start} تا {next_end})"
            await tg_bot_send_message(
                chat_id,
                f"📦 پارت‌های {start_idx + 1} تا {end_idx + 1} از {total} با موفقیت ارسال شد.\n\nبرای دریافت بخش‌های بعدی روی دکمهٔ زیر بزنید:",
                reply_markup={"inline_keyboard": [[{"text": btn_text, "callback_data": f"rwparts:{job_id}:{next_start}"}]]}
            )
        else:
            await tg_bot_send_message(chat_id, f"✅ همهٔ {total} بخش مستقل ویدیو با موفقیت ارسال شد!")
            try:
                shutil.rmtree(job_dir, ignore_errors=True)
            except Exception:
                pass
        return True
    except Exception as exc:
        logger.error(f"Batch send failed for {job_id}: {type(exc).__name__}: {repr(exc)}")
        try:
            err_text = f"❌ خطا در ارسال پارت‌ها:\n{type(exc).__name__}: {repr(exc)[:200]}"
            if status_msg_id:
                await tg_bot_edit_message(chat_id, status_msg_id, err_text)
            else:
                await tg_bot_send_message(chat_id, err_text)
        except Exception:
            pass
        return False

@app.post("/send_batch")
async def send_batch(req: SendBatchRequest, background_tasks: BackgroundTasks, authorization: Optional[str] = Header(None)):
    verify_token(authorization)
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", req.job_id or "")
    meta_path = os.path.join("/tmp/yt_batches", safe_id, "meta.json")
    if not safe_id or not os.path.isfile(meta_path):
        raise HTTPException(status_code=404, detail="JOB_NOT_FOUND")
    background_tasks.add_task(_send_yt_batch_from_dir, safe_id, max(1, int(req.start_part or 1)), max(1, int(req.batch_size or 3)), int(req.chat_id))
    return {"ok": True, "job_id": safe_id, "start_part": req.start_part}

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
    seg_time = max(10, int(math.ceil(duration / num_parts)) + 2) if duration > 0 else 180
    pattern = os.path.join(out_dir, "part_%03d.mp4")
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", input_path, "-c", "copy", "-map", "0", "-f", "segment", "-segment_time", str(seg_time), "-segment_format_options", "movflags=+faststart", "-reset_timestamps", "1", pattern],
        capture_output=True, text=True
    )
    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout or "").strip()[-200:]
        raise RuntimeError(f"ffmpeg split failed ({proc.returncode}): {err_tail}")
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
        if req.audio_only:
            ydl_format = "ba[ext=m4a]/ba/bestaudio"
        elif req.max_height and req.max_height > 0:
            h = min(int(req.max_height), 480)
            ydl_format = f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/b[height<={h}][ext=mp4]/b[height<={h}]/bv*[ext=mp4]+ba[ext=m4a]/b"
        elif req.format and req.format.strip():
            ydl_format = req.format.strip()

        lower_u = req.url.lower()
        is_yt_url = ("youtube.com" in lower_u or "youtu.be" in lower_u)
        ig_ck_file = write_ig_cookiefile(req.ig_cookie, tmpdir) if "instagram.com" in lower_u else None
        yt_ck_file = write_yt_cookiefile(req.yt_cookie, tmpdir) if is_yt_url else None
        yt_bkp_dir = os.path.join(tmpdir, "bkp_ck")
        if is_yt_url and req.yt_cookie_backup:
            os.makedirs(yt_bkp_dir, exist_ok=True)
        yt_ck_backup_file = write_yt_cookiefile(req.yt_cookie_backup, yt_bkp_dir) if (is_yt_url and req.yt_cookie_backup) else None
        ydl_opts = {
            "outtmpl": out_path,
            "format": ydl_format,
            "merge_output_format": "m4a" if req.audio_only else "mp4",
            "quiet": True,
            "no_warnings": True,
            "max_filesize": 2000 * 1024 * 1024,
        }
        if ig_ck_file:
            ydl_opts["cookiefile"] = ig_ck_file
        elif yt_ck_file:
            ydl_opts["cookiefile"] = yt_ck_file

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

            cookie_attempts = [yt_ck_file, yt_ck_backup_file, None] if is_yt_url else [ig_ck_file]
            last_err = None
            for idx_ck, ck_path in enumerate(cookie_attempts):
                if idx_ck > 0 and ck_path is None and is_yt_url and cookie_attempts[0] is None and cookie_attempts[1] is None:
                    break
                attempt_opts = dict(ydl_opts)
                if ck_path:
                    attempt_opts["cookiefile"] = ck_path
                else:
                    attempt_opts.pop("cookiefile", None)
                try:
                    with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                        info = ydl.extract_info(req.url, download=True)
                        downloaded_file = ydl.prepare_filename(info)
                        base, _ = os.path.splitext(downloaded_file)
                        target_ext = ".m4a" if req.audio_only else ".mp4"
                        cand_file = base + target_ext
                        if os.path.exists(cand_file):
                            downloaded_file = cand_file
                        return downloaded_file, info.get("title", req.title)
                except Exception as exc:
                    last_err = exc
                    if not is_yt_url:
                        raise
            raise last_err

        status_msg_id = None
        try:
            if is_yt_url and not has_mtproto:
                status_msg_id = await tg_bot_send_message(req.chat_id, "⏳ [۱/۴] در حال دانلود ویدیو و صدا از سرور...")
            downloaded_file, detected_title = await loop.run_in_executor(None, download_media)
            if not os.path.exists(downloaded_file):
                logger.error("Downloaded file not found")
                await tg_bot_edit_message(req.chat_id, status_msg_id, "❌ خطا: فایل دانلودشده یافت نشد.")
                return

            caption = req.caption or f"🎬 {detected_title}"
            quality_label = "فقط صدا" if req.audio_only else (req.quality or (f"{req.max_height}p" if req.max_height else ""))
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
                target_part_mb = float(req.max_part_mb or 44.0)
                if target_part_mb <= 0 or target_part_mb > 45.0:
                    target_part_mb = 44.0
                target_batch_size = int(req.batch_size or 0)
                if is_yt_url and target_batch_size > 0:
                    _cleanup_old_yt_batches()
                    job_id = f"yt_{int(time.time())}_{os.getpid()}_{random.randint(100,999)}"
                    job_dir = os.path.join("/tmp/yt_batches", job_id)
                    os.makedirs(job_dir, exist_ok=True)
                    parts = await loop.run_in_executor(None, split_mp4_for_bot_api, downloaded_file, job_dir, target_part_mb)
                    await tg_bot_edit_message(req.chat_id, status_msg_id, f"🎞 [۲/۴] در حال ترکیب و تقسیم به {len(parts)} پارت...")
                    if len(parts) > target_batch_size:
                        meta = {
                            "parts": parts,
                            "caption": caption,
                            "storage_chat_id": req.storage_chat_id or "",
                            "title": detected_title or req.title or "Video",
                            "quality_label": quality_label,
                            "source_url": req.source_url or "",
                            "as_document": bool(req.as_document)
                        }
                        with open(os.path.join(job_dir, "meta.json"), "w", encoding="utf-8") as mf:
                            json.dump(meta, mf)
                        await _send_yt_batch_from_dir(job_id, 1, target_batch_size, int(req.chat_id), status_msg_id=status_msg_id)
                        return
                    total = len(parts)
                    for idx, part_path in enumerate(parts, start=1):
                        await tg_bot_edit_message(req.chat_id, status_msg_id, f"📤 [۳/۴] در حال ارسال پارت {idx} از {total}...")
                        part_cap = _format_yt_part_caption(detected_title or req.title or "Video", quality_label, idx, total)
                        up_info = await tg_bot_send_video(req.chat_id, part_path, part_cap, as_document=bool(req.as_document), status_msg_id=status_msg_id, part_num=idx)
                        up_info["caption"] = part_cap
                        up_info["part_num"] = idx
                        uploaded_parts.append(up_info)
                    await tg_bot_edit_message(req.chat_id, status_msg_id, f"✅ ارسال پارت‌های 1 تا {total} از {total} انجام شد.")
                    if req.storage_chat_id:
                        await archive_to_storage_channel(req.storage_chat_id, uploaded_parts, detected_title or req.title or "Video", req.source_url or "", total_parts=total, start_index=1)
                    shutil.rmtree(job_dir, ignore_errors=True)
                else:
                    parts = await loop.run_in_executor(None, split_mp4_for_bot_api, downloaded_file, tmpdir, target_part_mb)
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
            logger.error(f"Error during download/upload: {type(e).__name__}: {repr(e)}")
            err_msg = f"❌ خطا در دانلود/تبدیل ویدیو:\n{type(e).__name__}: {str(e)[:200]}"
            try:
                if has_mtproto:
                    await client.send_message(req.chat_id, err_msg)
                elif status_msg_id:
                    await tg_bot_edit_message(req.chat_id, status_msg_id, err_msg)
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
            treg_res = resolve_ig_via_treg(req.url, req.treg_token)
            if treg_res and treg_res.get("ok") and treg_res.get("url"):
                return treg_res
            if treg_res and treg_res.get("diag"):
                api_diag = treg_res["diag"]
            api_res = resolve_ig_via_api(req.url, req.ig_cookie)
            if api_res and api_res.get("ok") and api_res.get("url"):
                return api_res
            if api_res and api_res.get("diag"):
                api_diag = f"{api_diag} | {api_res['diag']}" if api_diag else api_res["diag"]
        with tempfile.TemporaryDirectory() as tmpdir:
            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "format": "b[ext=mp4]/bv*[ext=mp4]+ba[ext=m4a]/b/bestvideo+bestaudio/best",
            }
            lower_u = req.url.lower()
            if "instagram.com" in lower_u:
                ck = write_ig_cookiefile(req.ig_cookie, tmpdir)
                if ck:
                    ydl_opts["cookiefile"] = ck
            elif "youtube.com" in lower_u or "youtu.be" in lower_u:
                yt_ck = write_yt_cookiefile(req.yt_cookie, tmpdir)
                if yt_ck:
                    ydl_opts["cookiefile"] = yt_ck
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


class AnalyzePdfRequest(BaseModel):
    file_base64: Optional[str] = None
    text_content: Optional[str] = None
    filename: str = "document.pdf"
    max_chars: int = 24000


class CodeExecRequest(BaseModel):
    code: str
    file_base64: Optional[str] = None
    filename: Optional[str] = None
    timeout_sec: int = 10


FORBIDDEN_CODE_PATTERNS = (
    "os.environ",
    "os.getenv",
    "subprocess",
    "socket",
    "shutil.rmtree",
    "__import__",
    "pty.spawn",
    "ctypes",
)


@app.post("/tools/analyze_pdf")
async def analyze_pdf_tool(
    req: AnalyzePdfRequest,
    authorization: Optional[str] = Header(None)
):
    import base64
    import io

    verify_token(authorization)
    max_chars = max(500, min(int(req.max_chars or 24000), 50000))

    if req.text_content is not None:
        raw_text = str(req.text_content)
        truncated = len(raw_text) > max_chars
        return {
            "ok": True,
            "filename": req.filename,
            "pages": 1,
            "char_count": min(len(raw_text), max_chars),
            "truncated": truncated,
            "text": raw_text[:max_chars],
        }

    if not req.file_base64:
        raise HTTPException(status_code=400, detail="Missing file_base64 or text_content")

    try:
        raw_bytes = base64.b64decode(req.file_base64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid base64 payload: {exc}")

    is_pdf = req.filename.lower().endswith(".pdf") or raw_bytes[:5] == b"%PDF-"
    if not is_pdf:
        decoded = raw_bytes.decode("utf-8", errors="replace")
        truncated = len(decoded) > max_chars
        return {
            "ok": True,
            "filename": req.filename,
            "pages": 1,
            "char_count": min(len(decoded), max_chars),
            "truncated": truncated,
            "text": decoded[:max_chars],
        }

    extracted_pages = []
    page_count = 0
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw_bytes))
        page_count = len(reader.pages)
        total_len = 0
        for idx, page in enumerate(reader.pages, start=1):
            page_txt = (page.extract_text() or "").strip()
            if page_txt:
                chunk = f"--- Page {idx} ---\n{page_txt}"
                extracted_pages.append(chunk)
                total_len += len(chunk)
                if total_len >= max_chars:
                    break
    except ImportError:
        try:
            import fitz
            doc = fitz.open(stream=raw_bytes, filetype="pdf")
            page_count = len(doc)
            total_len = 0
            for idx, page in enumerate(doc, start=1):
                page_txt = (page.get_text() or "").strip()
                if page_txt:
                    chunk = f"--- Page {idx} ---\n{page_txt}"
                    extracted_pages.append(chunk)
                    total_len += len(chunk)
                    if total_len >= max_chars:
                        break
        except ImportError:
            raise HTTPException(status_code=500, detail="Neither pypdf nor pymupdf is installed")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"PDF extraction failed: {exc}")

    full_text = "\n\n".join(extracted_pages)
    truncated = len(full_text) > max_chars
    return {
        "ok": True,
        "filename": req.filename,
        "pages": page_count,
        "char_count": min(len(full_text), max_chars),
        "truncated": truncated,
        "text": full_text[:max_chars],
    }


@app.post("/tools/code_exec")
async def code_exec_tool(
    req: CodeExecRequest,
    authorization: Optional[str] = Header(None)
):
    import base64
    import subprocess
    import sys

    verify_token(authorization)
    code_str = str(req.code or "").strip()
    if not code_str:
        raise HTTPException(status_code=400, detail="Code cannot be empty")
    if len(code_str) > 12000:
        raise HTTPException(status_code=400, detail="Code exceeds maximum length (12000 chars)")

    lowered = code_str.lower()
    for pat in FORBIDDEN_CODE_PATTERNS:
        if pat.lower() in lowered:
            raise HTTPException(status_code=403, detail=f"Forbidden pattern in code: {pat}")

    timeout_sec = max(1, min(int(req.timeout_sec or 10), 10))

    with tempfile.TemporaryDirectory() as tmpdir:
        safe_data_name = ""
        if req.file_base64 and req.filename:
            safe_data_name = os.path.basename(req.filename).replace("..", "_")
            data_path = os.path.join(tmpdir, safe_data_name)
            try:
                with open(data_path, "wb") as f:
                    f.write(base64.b64decode(req.file_base64))
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid data file base64: {exc}")

        user_script_path = os.path.join(tmpdir, "_user_code.py")
        with open(user_script_path, "w", encoding="utf-8") as f:
            f.write(code_str)

        runner_path = os.path.join(tmpdir, "_runner.py")
        runner_code = (
            "import os, sys\n"
            "try:\n"
            "    import matplotlib\n"
            "    matplotlib.use('Agg')\n"
            "    import matplotlib.pyplot as plt\n"
            "except Exception:\n"
            "    plt = None\n"
            f"DATA_FILE = {safe_data_name!r}\n"
            "ns = {'__name__': '__main__', 'DATA_FILE': DATA_FILE}\n"
            "with open('_user_code.py', 'r', encoding='utf-8') as f:\n"
            "    exec(compile(f.read(), '_user_code.py', 'exec'), ns)\n"
            "if plt is not None and plt.get_fignums():\n"
            "    plt.savefig('_chart_out.png', bbox_inches='tight', dpi=150)\n"
        )
        with open(runner_path, "w", encoding="utf-8") as f:
            f.write(runner_code)

        try:
            proc = subprocess.run(
                [sys.executable, runner_path],
                cwd=tmpdir,
                env={},
                timeout=timeout_sec,
                capture_output=True,
                text=True,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": "EXECUTION_TIMEOUT",
                "stdout": "",
                "stderr": f"Execution exceeded {timeout_sec}s limit",
                "exit_code": -1,
                "chart_base64": None,
            }

        chart_b64 = None
        chart_path = os.path.join(tmpdir, "_chart_out.png")
        if os.path.exists(chart_path):
            with open(chart_path, "rb") as cf:
                chart_b64 = base64.b64encode(cf.read()).decode("ascii")

        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": (proc.stdout or "")[:8000],
            "stderr": (proc.stderr or "")[:4000],
            "chart_base64": chart_b64,
        }


class TtsRequest(BaseModel):
    text: str
    voice: str = "fa-IR-FaridNeural"
    rate: str = "-4%"


@app.post("/tools/tts")
async def tts_tool(
    req: TtsRequest,
    authorization: Optional[str] = Header(None)
):
    import base64
    import shutil
    import subprocess

    verify_token(authorization)
    clean_text = str(req.text or "").strip()
    if not clean_text:
        return {"ok": False, "error": "EMPTY_TEXT"}
    clean_text = clean_text[:3500]
    chosen_voice = str(req.voice or "fa-IR-FaridNeural").strip() or "fa-IR-FaridNeural"
    chosen_rate = str(req.rate or "-4%").strip() or "-4%"
    voices_to_try = [chosen_voice]
    fallback_voice = "fa-IR-DilaraNeural" if chosen_voice == "fa-IR-FaridNeural" else "fa-IR-FaridNeural"
    if fallback_voice not in voices_to_try:
        voices_to_try.append(fallback_voice)

    try:
        import edge_tts
    except Exception as imp_exc:
        return {"ok": False, "error": f"EDGE_TTS_IMPORT_FAILED: {imp_exc}"}

    errors = []
    audio_bytes = b""
    used_voice = chosen_voice
    for v in voices_to_try:
        try:
            comm = edge_tts.Communicate(clean_text, v, rate=chosen_rate)
            audio_chunks = []
            async for chunk in comm.stream():
                if chunk.get("type") == "audio" and chunk.get("data"):
                    audio_chunks.append(chunk["data"])
            candidate = b"".join(audio_chunks)
            if candidate:
                audio_bytes = candidate
                used_voice = v
                break
            errors.append(f"{v}:EMPTY_AUDIO")
        except Exception as exc:
            errors.append(f"{v}:{type(exc).__name__}:{str(exc)[:140]}")

    if not audio_bytes:
        return {
            "ok": False,
            "error": "TTS_FAILED",
            "detail": " | ".join(errors)[:300],
        }

    # Convert MP3 to OGG/Opus with ffmpeg so Telegram sendVoice plays natively
    out_bytes = audio_bytes
    out_mime = "audio/mpeg"
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                in_path = os.path.join(tmpdir, "in.mp3")
                out_path = os.path.join(tmpdir, "out.ogg")
                with open(in_path, "wb") as f:
                    f.write(audio_bytes)
                proc = subprocess.run(
                    [ffmpeg_bin, "-y", "-i", in_path, "-c:a", "libopus", "-b:a", "32k", "-vbr", "on", "-compression_level", "10", out_path],
                    capture_output=True,
                    timeout=10,
                )
                if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                    with open(out_path, "rb") as f:
                        out_bytes = f.read()
                    out_mime = "audio/ogg"
        except Exception as ff_exc:
            logger.warning(f"ffmpeg ogg conversion skipped: {ff_exc}")

    return {
        "ok": True,
        "audio_base64": base64.b64encode(out_bytes).decode("ascii"),
        "mime_type": out_mime,
        "voice": used_voice,
        "provider": "edge-tts",
    }
