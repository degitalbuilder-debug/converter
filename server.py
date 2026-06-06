import os
import re
import base64
import hashlib
import asyncio
import tempfile
import secrets
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI, HTTPException, Query, BackgroundTasks
from fastapi.responses import Response, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# ─────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────
VIDEO_SECRET     = "ason23sjldfi__43#clsjsfjs"
ENCRYPT_API_KEY  = "ason23sjldfi__43#clsjsfjs"

app = FastAPI(title="HLS Video Streamer")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

HLS_DIR = Path(tempfile.gettempdir()) / "hls_streams"
HLS_DIR.mkdir(exist_ok=True)


# ─────────────────────────────────────────────
# AES-GCM encrypt / decrypt
# ─────────────────────────────────────────────

def derive_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def encrypt_url(url: str) -> str:
    """Encrypt any URL → base64url token."""
    key        = derive_key(VIDEO_SECRET)
    iv         = secrets.token_bytes(12)
    ciphertext = AESGCM(key).encrypt(iv, url.encode("utf-8"), None)
    return base64.urlsafe_b64encode(iv + ciphertext).decode().rstrip("=")


def decrypt_url(token: str) -> str:
    """Decrypt a token → original URL."""
    # strip optional .m3u8 suffix
    if token.endswith(".m3u8"):
        token = token[:-5]

    # restore base64 padding
    pad = 4 - len(token) % 4
    if pad != 4:
        token += "=" * pad

    data = base64.urlsafe_b64decode(token)

    if len(data) < 13:
        raise ValueError("Token too short")

    iv         = data[:12]
    ciphertext = data[12:]
    key        = derive_key(VIDEO_SECRET)

    try:
        plaintext = AESGCM(key).decrypt(iv, ciphertext, None)
    except Exception:
        raise ValueError("Decryption failed — wrong secret or tampered token")

    return plaintext.decode("utf-8")


def stream_id_for_url(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()


# ─────────────────────────────────────────────
# ffmpeg conversion
# ─────────────────────────────────────────────

def convert_to_hls(video_url: str, out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    m3u8_path = out_dir / "index.m3u8"

    if m3u8_path.exists():
        return  # already converted, use cache

    parsed  = urlparse(video_url)
    referer = f"{parsed.scheme}://{parsed.netloc}/"

    headers = (
        "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36\r\n"
        f"Referer: {referer}\r\n"
        "Accept: */*\r\n"
        "Accept-Language: en-US,en;q=0.9\r\n"
        "Connection: keep-alive\r\n"
    )

    cmd = [
        "ffmpeg", "-y",
        "-headers", headers,
        "-i", video_url,
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "128k",
        "-hls_time", "6",
        "-hls_list_size", "0",
        "-hls_segment_filename", str(out_dir / "seg%03d.ts"),
        "-start_number", "0",
        str(m3u8_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


# ─────────────────────────────────────────────
# Pydantic models
# ─────────────────────────────────────────────

class EncryptRequest(BaseModel):
    url: str
    api_key: str

class EncryptResponse(BaseModel):
    token: str
    stream_url: str

class EncryptImageRequest(BaseModel):
    url: str
    api_key: str

class EncryptImageResponse(BaseModel):
    token: str
    image_url: str


# ─────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────

@app.get("/")
async def root():
    return {"status": "ok", "service": "HLS Video Streamer + Image Proxy"}


# ── Video encrypt ──────────────────────────────

@app.post("/encrypt", response_model=EncryptResponse)
async def encrypt_endpoint(body: EncryptRequest):
    """
    POST /encrypt
    Body: { "url": "https://example.com/video.mp4", "api_key": "..." }
    Returns: { "token": "...", "stream_url": "/fast_stream?token=XXX.m3u8" }
    Call this from your backend — never expose to users directly.
    """
    if body.api_key != ENCRYPT_API_KEY:
        raise HTTPException(403, "Invalid API key")
    if not body.url.startswith("http"):
        raise HTTPException(400, "Invalid URL")

    token      = encrypt_url(body.url)
    stream_url = f"/fast_stream?token={token}.m3u8"

    return EncryptResponse(token=token, stream_url=stream_url)


# ── Video stream ───────────────────────────────

@app.get("/fast_stream")
@app.get("/stream")
async def fast_stream(token: str = Query(...)):
    """
    Decrypt token → convert to HLS → return .m3u8 playlist.
    Safe to expose to users — real URL stays hidden.
    """
    try:
        video_url = decrypt_url(token)
    except ValueError as e:
        raise HTTPException(400, f"Invalid token: {e}")

    parsed = urlparse(video_url)
    if not parsed.scheme.startswith("http"):
        raise HTTPException(400, "Decrypted value is not a valid URL")

    stream_id = stream_id_for_url(video_url)
    out_dir   = HLS_DIR / stream_id
    m3u8_path = out_dir / "index.m3u8"

    if not m3u8_path.exists():
        try:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, convert_to_hls, video_url, out_dir)
        except subprocess.CalledProcessError as e:
            raise HTTPException(500, f"ffmpeg error: {e.stderr.decode()}")

    if not m3u8_path.exists():
        raise HTTPException(500, "Conversion failed")

    content = m3u8_path.read_text()
    content = re.sub(
        r"(seg\d+\.ts)",
        lambda m: f"/segments/{stream_id}/{m.group(1)}",
        content
    )

    return Response(
        content=content,
        media_type="application/vnd.apple.mpegurl",
        headers={"Access-Control-Allow-Origin": "*"}
    )


# ── Video segments ─────────────────────────────

@app.get("/segments/{stream_id}/{filename}")
async def serve_segment(stream_id: str, filename: str):
    if not re.match(r"^seg\d+\.ts$", filename):
        raise HTTPException(400, "Invalid segment name")
    if not re.match(r"^[a-f0-9]{32}$", stream_id):
        raise HTTPException(400, "Invalid stream id")

    seg_path = HLS_DIR / stream_id / filename
    if not seg_path.exists():
        raise HTTPException(404, "Segment not found")

    return FileResponse(
        str(seg_path),
        media_type="video/mp2t",
        headers={"Access-Control-Allow-Origin": "*"}
    )


# ── Stream status ──────────────────────────────

@app.get("/status/{stream_id}")
async def stream_status(stream_id: str):
    out_dir  = HLS_DIR / stream_id
    segments = list(out_dir.glob("*.ts"))
    ready    = (out_dir / "index.m3u8").exists()
    return {"ready": ready, "segments": len(segments), "stream_id": stream_id}


# ── Image encrypt ──────────────────────────────

@app.post("/encrypt-image", response_model=EncryptImageResponse)
async def encrypt_image_endpoint(body: EncryptImageRequest):
    """
    POST /encrypt-image
    Body: { "url": "https://example.com/image.jpg", "api_key": "..." }
    Returns: { "token": "...", "image_url": "/image?token=XXX" }
    Call this from your backend — never expose to users directly.
    """
    if body.api_key != ENCRYPT_API_KEY:
        raise HTTPException(403, "Invalid API key")
    if not body.url.startswith("http"):
        raise HTTPException(400, "Invalid URL")

    token     = encrypt_url(body.url)
    image_url = f"/image?token={token}"

    return EncryptImageResponse(token=token, image_url=image_url)


# ── Image proxy ────────────────────────────────

@app.get("/image")
async def serve_image(token: str = Query(...)):
    """
    Decrypt token → fetch real image → serve to user.
    User never sees the real image URL.
    """
    try:
        image_url = decrypt_url(token)
    except ValueError as e:
        raise HTTPException(400, f"Invalid token: {e}")

    parsed = urlparse(image_url)
    if not parsed.scheme.startswith("http"):
        raise HTTPException(400, "Decrypted value is not a valid URL")

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
            resp = await client.get(image_url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/125.0.0.0",
                "Referer": f"{parsed.scheme}://{parsed.netloc}/"
            })
            if resp.status_code != 200:
                raise HTTPException(502, f"Could not fetch image: {resp.status_code}")

            content_type = resp.headers.get("content-type", "image/jpeg")

            return Response(
                content=resp.content,
                media_type=content_type,
                headers={"Access-Control-Allow-Origin": "*"}
            )
    except httpx.RequestError as e:
        raise HTTPException(502, f"Failed to fetch image: {str(e)}")
