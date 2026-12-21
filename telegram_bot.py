import os
import re
import sys
import math
import time
import base64
import random
import shutil
import zipfile
import asyncio
import tempfile
import threading

from telethon import TelegramClient, events, Button, functions, types
from telethon.network import MTProtoSender
from telethon.sessions import MemorySession
from telethon.tl.alltlobjects import LAYER
from telethon.crypto import aes as telethon_aes, libssl as telethon_libssl
from telethon.errors import MessageNotModifiedError, FloodWaitError

from downloader import (
    COOKIES_FILE,
    load_cookies_from_file,
    get_course_data,
    parse_audio_variant_from_master,
    is_adts_ts_playlist,
    download_audio_with_ffmpeg,
    download_pdf_guidebook,
    format_episode_filename,
    sanitize_filename,
)
from video_downloader import (
    resolve_master_playlist,
    parse_video_variants_from_master,
    select_video_variant,
    format_video_filename,
    download_video_with_ffmpeg,
)
from subtitile_downloader import (
    parse_subtitle_variant_from_master,
    parse_lowest_video_variant_from_master,
    format_subtitle_filename,
    download_sidecar_subtitles_with_ffmpeg,
    extract_cc1_subtitles_with_ffmpeg,
)

# --- CONFIGURATION FROM ENVIRONMENT ---
API_ID_RAW = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

ALLOWED_USER_IDS = {
    int(uid.strip())
    for uid in os.getenv("ALLOWED_USER_IDS", "").split(",")
    if uid.strip().isdigit()
}

# Safely under Telegram's 2 GB (2000 MiB) MTProto bot upload limit
MAX_PART_SIZE_MB = int(os.getenv("MAX_PART_SIZE_MB", "1900"))
MAX_PART_BYTES = MAX_PART_SIZE_MB * 1024 * 1024
ZIP_HEADER_MARGIN = 4 * 1024 * 1024  # 4 MB margin for zip headers/central directory

DOWNLOAD_ROOT = os.getenv("DOWNLOAD_ROOT", os.path.join(tempfile.gettempdir(), "ttc_telegram_bot"))
MAX_RUN_MINUTES = int(os.getenv("MAX_RUN_MINUTES", "0"))  # 0 = run indefinitely
UPLOAD_WORKERS = max(1, min(16, int(os.getenv("UPLOAD_WORKERS", "8"))))
UPLOAD_PART_SIZE = 512 * 1024  # 512 KB (maximum allowed by Telegram MTProto)
FAST_UPLOAD_THRESHOLD = 10 * 1024 * 1024  # Use parallel upload for files > 10 MB

MODE_LABELS = {
    "audio": "Audio",
    "video": "Video",
    "subtitle": "Subtitles",
}

UNCOMPRESSED_EXTS = {".mp4", ".m4a", ".mp3", ".aac", ".mkv", ".webm", ".zip"}

# Per-user conversation state: {user_id: {"mode": ..., "state": ..., "url": ..., "course": ...}}
USER_STATES = {}

# Active download job tracking (one job at a time to protect cloud disk/RAM)
JOB_LOCK = asyncio.Lock()
CURRENT_JOB = {
    "running": False,
    "user_id": None,
    "chat_id": None,
    "title": None,
    "mode": None,
    "status": "Idle",
    "cancel_event": None,
}


def format_bytes(num_bytes):
    """Format byte count as a human-readable string."""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} TB"


def resolve_cookies_path(temp_dir):
    """
    Locate cookies.txt from:
      1. COOKIES_BASE64 env var (ideal for GitHub Secrets / cloud env vars)
      2. COOKIES_CONTENT env var (raw Netscape cookie text)
      3. COOKIES_FILE env var or local cookies.txt
    """
    b64_val = os.getenv("COOKIES_BASE64", "").strip()
    if b64_val:
        path = os.path.join(temp_dir, "cookies.txt")
        with open(path, "wb") as f:
            f.write(base64.b64decode(b64_val))
        return path

    raw_val = os.getenv("COOKIES_CONTENT", "").strip()
    if raw_val:
        path = os.path.join(temp_dir, "cookies.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(raw_val)
        return path

    env_path = os.getenv("COOKIES_FILE", COOKIES_FILE).strip() or COOKIES_FILE
    if os.path.exists(env_path):
        return env_path

    raise FileNotFoundError(
        "No cookies found. Set COOKIES_BASE64 / COOKIES_CONTENT env var or place cookies.txt next to the script."
    )


def is_authorized(user_id):
    """Allow all users if ALLOWED_USER_IDS is empty; otherwise restrict to listed IDs."""
    if not ALLOWED_USER_IDS:
        return True
    return user_id in ALLOWED_USER_IDS


def extract_first_url(text):
    """Return the first HTTP(S) URL found in text, or None."""
    match = re.search(r"https?://\S+", text.strip())
    return match.group(0) if match else None


def zip_compression_for(filepath):
    """Avoid wasting CPU re-compressing media files; deflate text/PDF files."""
    ext = os.path.splitext(filepath)[1].lower()
    return zipfile.ZIP_STORED if ext in UNCOMPRESSED_EXTS else zipfile.ZIP_DEFLATED


def split_binary_file(filepath, max_bytes):
    """Split an oversized single file into sequential binary chunks (.001, .002, ...)."""
    part_paths = []
    idx = 1
    with open(filepath, "rb") as src:
        while True:
            chunk = src.read(max_bytes)
            if not chunk:
                break
            part_path = f"{filepath}.{idx:03d}"
            with open(part_path, "wb") as dst:
                dst.write(chunk)
            part_paths.append(part_path)
            idx += 1
    os.remove(filepath)
    return part_paths


def zip_batch_and_cleanup(batch_files, output_dir, zip_name, max_part_bytes=MAX_PART_BYTES):
    """
    Create a single ZIP archive from batch_files [(fpath, relpath, fsize), ...],
    deleting each source file immediately after adding it to keep peak disk usage low.
    If the resulting archive exceeds max_part_bytes, binary-split it into .zip.001, .zip.002, ...
    """
    zip_path = os.path.join(output_dir, zip_name)
    with zipfile.ZipFile(zip_path, "w", allowZip64=True) as zf:
        for fpath, relpath, _ in batch_files:
            if not os.path.exists(fpath):
                continue
            zf.write(fpath, arcname=relpath, compress_type=zip_compression_for(fpath))
            # Remove raw file immediately after writing into the zip to minimize disk usage
            try:
                os.remove(fpath)
            except OSError:
                pass

    if os.path.getsize(zip_path) <= max_part_bytes:
        return [zip_path]
    return split_binary_file(zip_path, max_part_bytes)


def create_zip_parts(source_dir, output_dir, archive_base, max_part_bytes=MAX_PART_BYTES):
    """
    Package all files in source_dir into one or more ZIP archives, each <= max_part_bytes.
    """
    files = []
    for root, _, filenames in os.walk(source_dir):
        for fname in sorted(filenames):
            fpath = os.path.join(root, fname)
            relpath = os.path.relpath(fpath, source_dir)
            files.append((fpath, relpath, os.path.getsize(fpath)))

    files.sort(key=lambda item: item[1])
    if not files:
        return []

    safe_limit = max(1024 * 1024, max_part_bytes - ZIP_HEADER_MARGIN)
    total_size = sum(size for _, _, size in files)

    if total_size <= safe_limit:
        return zip_batch_and_cleanup(files, output_dir, f"{archive_base}.zip", max_part_bytes=max_part_bytes)

    batches = []
    current_batch = []
    current_size = 0

    for fpath, relpath, fsize in files:
        if fsize > safe_limit:
            if current_batch:
                batches.append(current_batch)
                current_batch = []
                current_size = 0
            batches.append([(fpath, relpath, fsize)])
            continue

        if current_batch and (current_size + fsize > safe_limit):
            batches.append(current_batch)
            current_batch = []
            current_size = 0

        current_batch.append((fpath, relpath, fsize))
        current_size += fsize

    if current_batch:
        batches.append(current_batch)

    out_paths = []
    for idx, batch in enumerate(batches, 1):
        out_paths.extend(
            zip_batch_and_cleanup(batch, output_dir, f"{archive_base}.part{idx:02d}.zip", max_part_bytes=max_part_bytes)
        )
    return out_paths


def download_single_episode(session, player_config, course_dir, ep, mode, quality):
    """Download one episode and return (filepath_or_None, error_message_or_None)."""
    ep_index = ep["index"]
    ep_sku = ep["sku"]
    ep_title = ep["title"]

    master_url, master_content = resolve_master_playlist(session, player_config, ep_sku)
    if not master_url or not master_content:
        return None, f"{ep_index:02d} ({ep_sku}): could not resolve master playlist"

    if mode == "audio":
        filename = format_episode_filename(ep_index, ep_title)
        filepath = os.path.join(course_dir, filename)
        audio_url = parse_audio_variant_from_master(master_content, master_url) or master_url
        use_adtstoasc = is_adts_ts_playlist(session, audio_url)
        ok = download_audio_with_ffmpeg(audio_url, filepath, use_adtstoasc=use_adtstoasc)

    elif mode == "video":
        filename = format_video_filename(ep_index, ep_title)
        filepath = os.path.join(course_dir, filename)
        variants = parse_video_variants_from_master(master_content, master_url)
        selected = select_video_variant(variants, quality)
        if not selected:
            return None, f"{ep_index:02d} ({ep_sku}): no video variant found"
        audio_url = parse_audio_variant_from_master(master_content, master_url)
        use_adtstoasc = is_adts_ts_playlist(session, audio_url) if audio_url else False
        ok = download_video_with_ffmpeg(selected["url"], audio_url, filepath, use_adtstoasc=use_adtstoasc)

    elif mode == "subtitle":
        filename = format_subtitle_filename(ep_index, ep_title)
        filepath = os.path.join(course_dir, filename)
        sidecar_url = parse_subtitle_variant_from_master(master_content, master_url)
        if sidecar_url:
            ok = download_sidecar_subtitles_with_ffmpeg(sidecar_url, filepath)
        else:
            low_url, _ = parse_lowest_video_variant_from_master(master_content, master_url)
            if not low_url:
                return None, f"{ep_index:02d} ({ep_sku}): no video variant for CC1"
            ok = extract_cc1_subtitles_with_ffmpeg(low_url, filepath)
    else:
        return None, f"{ep_index:02d} ({ep_sku}): unknown mode {mode}"

    if ok and os.path.exists(filepath):
        return filepath, None
    return None, f"{ep_index:02d} ({ep_sku}): download failed"


def probe_course_and_qualities(cookies_path, course_url, fetch_qualities=False):
    """Fetch course metadata (and optionally available video resolutions from Episode 1)."""
    session = load_cookies_from_file(cookies_path)
    course = get_course_data(session, course_url)
    qualities = []

    if fetch_qualities and course["episodes"]:
        ep1 = course["episodes"][0]
        master_url, master_content = resolve_master_playlist(session, course["player_config"], ep1["sku"])
        if master_url and master_content:
            variants = parse_video_variants_from_master(master_content, master_url)
            seen = set()
            for v in variants:
                if v["height"]:
                    label = f"{v['height']}p"
                    if label not in seen:
                        seen.add(label)
                        qualities.append((label, f"{v['resolution']} ({v['bandwidth'] // 1000} kbps)"))

    return course, qualities


def run_course_download(cookies_path, course, mode, quality, work_dir, progress_cb, cancel_event):
    """Run the full download synchronously inside a worker thread."""
    session = load_cookies_from_file(cookies_path)
    course_title = course["title"]
    player_config = course["player_config"]
    episodes = course["episodes"]

    safe_title = sanitize_filename(course_title)
    course_dir = os.path.join(work_dir, safe_title)
    os.makedirs(course_dir, exist_ok=True)

    if course.get("guidebook_url"):
        progress_cb(f"Downloading guidebook for {course_title}...")
        download_pdf_guidebook(session, course["guidebook_url"], course_dir, course_title)

    downloaded = 0
    failed = []
    total = len(episodes)

    for pos, ep in enumerate(episodes, 1):
        if cancel_event.is_set():
            progress_cb(f"Cancelled at episode {pos}/{total}.")
            return course_dir, downloaded, failed, True

        ep_index = ep["index"]
        ep_sku = ep["sku"]
        ep_title = ep["title"]

        progress_cb(
            f"[{MODE_LABELS[mode]}] {course_title}\n"
            f"Episode {pos}/{total}: {ep_title}"
            + (f"\nQuality: {quality}" if mode == "video" else "")
        )

        master_url, master_content = resolve_master_playlist(session, player_config, ep_sku)
        if not master_url or not master_content:
            failed.append(f"{ep_index:02d} ({ep_sku}): could not resolve master playlist")
            continue

        if mode == "audio":
            filename = format_episode_filename(ep_index, ep_title)
            filepath = os.path.join(course_dir, filename)
            audio_url = parse_audio_variant_from_master(master_content, master_url) or master_url
            use_adtstoasc = is_adts_ts_playlist(session, audio_url)
            ok = download_audio_with_ffmpeg(audio_url, filepath, use_adtstoasc=use_adtstoasc)

        elif mode == "video":
            filename = format_video_filename(ep_index, ep_title)
            filepath = os.path.join(course_dir, filename)
            variants = parse_video_variants_from_master(master_content, master_url)
            selected = select_video_variant(variants, quality)
            if not selected:
                failed.append(f"{ep_index:02d} ({ep_sku}): no video variant found")
                continue
            audio_url = parse_audio_variant_from_master(master_content, master_url)
            use_adtstoasc = is_adts_ts_playlist(session, audio_url) if audio_url else False
            ok = download_video_with_ffmpeg(selected["url"], audio_url, filepath, use_adtstoasc=use_adtstoasc)

        elif mode == "subtitle":
            filename = format_subtitle_filename(ep_index, ep_title)
            filepath = os.path.join(course_dir, filename)
            sidecar_url = parse_subtitle_variant_from_master(master_content, master_url)
            if sidecar_url:
                ok = download_sidecar_subtitles_with_ffmpeg(sidecar_url, filepath)
            else:
                low_url, _ = parse_lowest_video_variant_from_master(master_content, master_url)
                if not low_url:
                    failed.append(f"{ep_index:02d} ({ep_sku}): no video variant for CC1")
                    continue
                ok = extract_cc1_subtitles_with_ffmpeg(low_url, filepath)
        else:
            ok = False

        if ok:
            downloaded += 1
        else:
            failed.append(f"{ep_index:02d} ({ep_sku}): download failed")

        time.sleep(0.5)

    return course_dir, downloaded, failed, False


async def safe_edit(message, text):
    """Edit a Telegram status message safely without crashing on rate limits or identical text."""
    try:
        await message.edit(text)
    except MessageNotModifiedError:
        pass
    except FloodWaitError as e:
        await asyncio.sleep(e.seconds + 1)
    except Exception:
        pass


def build_mode_buttons():
    return [
        [
            Button.inline("🎵 Audio (.m4a)", b"mode:audio"),
            Button.inline("🎬 Video (.mp4)", b"mode:video"),
            Button.inline("📝 Subtitle (.srt)", b"mode:subtitle"),
        ]
    ]


def build_quality_buttons(qualities):
    rows = [[Button.inline("⭐ Best Available", b"qual:best")]]
    if qualities:
        for label, desc in qualities:
            rows.append([Button.inline(f"📺 {desc}", f"qual:{label}".encode())])
    else:
        rows.append([
            Button.inline("720p", b"qual:720p"),
            Button.inline("480p", b"qual:480p"),
            Button.inline("360p", b"qual:360p"),
        ])
    rows.append([Button.inline("❌ Cancel", b"qual:cancel")])
    return rows


async def create_parallel_sender(client, dc):
    """Create and initialize an extra MTProtoSender sharing the bot's auth key on the same DC."""
    sender = MTProtoSender(client.session.auth_key, loggers=client._log, updates_queue=None)
    await sender.connect(client._connection(
        dc.ip_address,
        dc.port,
        dc.id,
        loggers=client._log,
        proxy=client._proxy,
        local_addr=client._local_addr,
    ))
    init_src = client._init_request
    init_req = functions.InitConnectionRequest(
        api_id=client.api_id,
        device_model=init_src.device_model,
        system_version=init_src.system_version,
        app_version=init_src.app_version,
        system_lang_code=init_src.system_lang_code,
        lang_pack=init_src.lang_pack,
        lang_code=init_src.lang_code,
        query=functions.help.GetConfigRequest(),
    )
    await sender.send(functions.InvokeWithLayerRequest(LAYER, init_req))
    return sender


async def fast_upload_big_file(client, file_path, progress_callback=None, workers=UPLOAD_WORKERS):
    """
    Upload a >10 MB file using multiple parallel MTProto connections with 512 KB chunks
    (typically 8x-15x faster than Telethon's single-connection send_file on cloud hosts).
    """
    file_size = os.path.getsize(file_path)
    file_name = os.path.basename(file_path)
    part_size = UPLOAD_PART_SIZE
    total_parts = math.ceil(file_size / part_size)
    file_id = random.randrange(-(2 ** 63), 2 ** 63 - 1)
    worker_count = min(workers, total_parts)

    dc = await client._get_dc(client.session.dc_id)
    senders = []
    sent_bytes = 0
    progress_lock = asyncio.Lock()
    file_lock = threading.Lock()
    queue = asyncio.Queue()

    for part_idx in range(total_parts):
        queue.put_nowait(part_idx)

    with open(file_path, "rb") as f:
        def read_part(idx):
            with file_lock:
                f.seek(idx * part_size)
                return f.read(part_size)

        try:
            # Open parallel senders (concurrently for fast startup)
            senders = await asyncio.gather(
                *[create_parallel_sender(client, dc) for _ in range(worker_count)]
            )

            async def worker_loop(sender_idx):
                nonlocal sent_bytes
                sender = senders[sender_idx]
                while True:
                    try:
                        part_idx = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break

                    data = await asyncio.to_thread(read_part, part_idx)
                    req = functions.upload.SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=part_idx,
                        file_total_parts=total_parts,
                        bytes=data,
                    )

                    last_err = None
                    for attempt in range(5):
                        try:
                            ok = await sender.send(req)
                            if ok:
                                break
                            last_err = RuntimeError(f"SaveBigFilePart returned {ok} for part {part_idx}")
                        except FloodWaitError as e:
                            last_err = e
                            await asyncio.sleep(e.seconds + 1)
                        except Exception as e:
                            last_err = e
                            await asyncio.sleep(0.5 * (2 ** attempt))
                            # Try recreating the dropped sender before retrying
                            try:
                                await sender.disconnect()
                            except Exception:
                                pass
                            try:
                                sender = await create_parallel_sender(client, dc)
                                senders[sender_idx] = sender
                            except Exception:
                                pass
                    else:
                        raise RuntimeError(f"Upload failed on part {part_idx}: {last_err}")

                    queue.task_done()
                    async with progress_lock:
                        sent_bytes += len(data)
                        current = sent_bytes
                    if progress_callback:
                        await progress_callback(current, file_size)

            await asyncio.gather(*[worker_loop(i) for i in range(worker_count)])
        finally:
            await asyncio.gather(
                *[s.disconnect() for s in senders if s is not None],
                return_exceptions=True,
            )

    return types.InputFileBig(id=file_id, parts=total_parts, name=file_name)


def get_aes_backend_name():
    """Return which AES implementation Telethon is using for MTProto encryption."""
    if telethon_aes.cryptg is not None:
        return "cryptg (fast C/Rust)"
    if telethon_libssl.encrypt_ige and telethon_libssl.decrypt_ige:
        return "libssl (fast C)"
    return "pyaes (SLOW pure Python - install cryptg)"


async def upload_zip_files(client, chat_id, status_msg, course_title, label, zip_paths, part_counter):
    """Upload one or more zip files to Telegram and delete each file immediately after sending."""
    for zpath in zip_paths:
        part_counter[0] += 1
        part_num = part_counter[0]
        zsize = os.path.getsize(zpath)
        zname = os.path.basename(zpath)
        t_start = time.time()
        upload_last_edit = [0.0]
        upload_last_log = [0.0]

        async def upload_progress(sent, total_bytes):
            now = time.time()
            elapsed = max(now - t_start, 0.001)
            speed_bps = sent / elapsed
            eta_s = int((total_bytes - sent) / speed_bps) if speed_bps > 0 else 0
            pct = (sent / total_bytes * 100) if total_bytes else 0

            if now - upload_last_log[0] >= 15.0 or sent == total_bytes:
                upload_last_log[0] = now
                print(
                    f"  Uploading Part {part_num} ({zname}): "
                    f"{format_bytes(sent)} / {format_bytes(total_bytes)} ({pct:.1f}%) "
                    f"@ {format_bytes(speed_bps)}/s | ETA {eta_s}s"
                )

            if now - upload_last_edit[0] >= 4.0 or sent == total_bytes:
                upload_last_edit[0] = now
                await safe_edit(
                    status_msg,
                    f"Uploading Part {part_num}: {zname}\n"
                    f"{format_bytes(sent)} / {format_bytes(total_bytes)} ({pct:.1f}%)\n"
                    f"Speed: {format_bytes(speed_bps)}/s | ETA: {eta_s}s",
                )

        caption = (
            f"{course_title}\n"
            f"Mode: {label}\n"
            f"Part {part_num} ({format_bytes(zsize)})"
        )
        if zname.endswith(".001"):
            caption += "\n\nNote: Single file exceeded 2 GB and was split into binary parts (.001, .002, ...). Join with 7-Zip or cat."

        CURRENT_JOB["status"] = f"Uploading Part {part_num} ({zname})"
        print(f"Starting upload Part {part_num}: {zname} ({format_bytes(zsize)})")

        mime = "application/zip" if zname.lower().endswith(".zip") else "application/octet-stream"
        uploaded_big = None
        if zsize > FAST_UPLOAD_THRESHOLD and UPLOAD_WORKERS > 1:
            try:
                print(f"  Using parallel MTProto upload ({UPLOAD_WORKERS} connections, 512 KB chunks)...")
                uploaded_big = await fast_upload_big_file(
                    client,
                    zpath,
                    progress_callback=upload_progress,
                    workers=UPLOAD_WORKERS,
                )
            except Exception as e:
                print(f"  Parallel upload failed ({e}); falling back to standard Telethon upload.")
                uploaded_big = None

        if uploaded_big is not None:
            await client.send_file(
                chat_id,
                uploaded_big,
                caption=caption,
                force_document=True,
                mime_type=mime,
                attributes=[types.DocumentAttributeFilename(zname)],
            )
        else:
            await client.send_file(
                chat_id,
                zpath,
                caption=caption,
                force_document=True,
                progress_callback=upload_progress,
            )

        total_elapsed = max(time.time() - t_start, 0.001)
        print(f"Finished upload Part {part_num}: {zname} in {total_elapsed:.1f}s (avg {format_bytes(zsize / total_elapsed)}/s)")

        try:
            os.remove(zpath)
        except OSError:
            pass


async def process_course_job(client, chat_id, user_id, course, mode, quality="best"):
    """
    Download a course in rolling <= ~1.9 GB batches, zip & upload each batch immediately,
    and delete raw/zip files as soon as they are processed so cloud disk usage stays low.
    """
    if JOB_LOCK.locked():
        await client.send_message(
            chat_id,
            f"Another job is currently running ({CURRENT_JOB.get('title')}). Use /status to check or /cancel to stop it.",
        )
        return

    async with JOB_LOCK:
        cancel_event = threading.Event()
        job_dir = tempfile.mkdtemp(prefix="ttc_job_", dir=DOWNLOAD_ROOT)
        zip_dir = os.path.join(job_dir, "_zips")
        os.makedirs(zip_dir, exist_ok=True)

        course_title = course["title"]
        safe_title = sanitize_filename(course_title)
        course_dir = os.path.join(job_dir, safe_title)
        os.makedirs(course_dir, exist_ok=True)

        label = f"{MODE_LABELS[mode]} ({quality})" if mode == "video" else MODE_LABELS[mode]
        archive_base = sanitize_filename(f"{course_title} - {label}")
        safe_limit = max(1024 * 1024, MAX_PART_BYTES - ZIP_HEADER_MARGIN)

        CURRENT_JOB.update({
            "running": True,
            "user_id": user_id,
            "chat_id": chat_id,
            "title": course_title,
            "mode": mode,
            "status": "Starting...",
            "cancel_event": cancel_event,
        })

        status_msg = await client.send_message(
            chat_id,
            f"Starting {MODE_LABELS[mode]} download:\n{course_title}\n"
            f"Episodes: {len(course['episodes'])}"
            + (f"\nQuality: {quality}" if mode == "video" else "")
            + f"\nStreaming in <= {MAX_PART_SIZE_MB} MB ZIP parts",
        )

        last_edit_time = [0.0]

        async def throttled_status(text, force=False):
            CURRENT_JOB["status"] = text
            now = time.time()
            if force or (now - last_edit_time[0] >= 4.0):
                last_edit_time[0] = now
                await safe_edit(status_msg, text)

        try:
            cookies_path = resolve_cookies_path(job_dir)
            session = load_cookies_from_file(cookies_path)

            episodes = course["episodes"]
            total = len(episodes)
            downloaded = 0
            failed = []
            cancelled = False

            current_batch = []
            current_batch_bytes = 0
            part_counter = [0]
            flushed_any = False

            async def flush_batch(batch_items, is_final=False):
                nonlocal flushed_any
                if not batch_items:
                    return
                next_idx = part_counter[0] + 1
                if is_final and not flushed_any:
                    zname = f"{archive_base}.zip"
                else:
                    zname = f"{archive_base}.part{next_idx:02d}.zip"

                await throttled_status(f"Zipping {len(batch_items)} file(s) into {zname}...", force=True)
                zip_paths = await asyncio.to_thread(
                    zip_batch_and_cleanup,
                    batch_items,
                    zip_dir,
                    zname,
                    MAX_PART_BYTES,
                )
                flushed_any = True
                await upload_zip_files(client, chat_id, status_msg, course_title, label, zip_paths, part_counter)

            # Download guidebook into the first batch if available
            if course.get("guidebook_url"):
                await throttled_status(f"Downloading guidebook for {course_title}...", force=True)
                await asyncio.to_thread(
                    download_pdf_guidebook,
                    session,
                    course["guidebook_url"],
                    course_dir,
                    course_title,
                )
                guidebook_path = os.path.join(course_dir, f"{safe_title}_Guidebook.pdf")
                if os.path.exists(guidebook_path):
                    gsize = os.path.getsize(guidebook_path)
                    current_batch.append((guidebook_path, os.path.basename(guidebook_path), gsize))
                    current_batch_bytes += gsize

            for pos, ep in enumerate(episodes, 1):
                if cancel_event.is_set():
                    cancelled = True
                    break

                free_gb = shutil.disk_usage(DOWNLOAD_ROOT).free / (1024 ** 3)
                await throttled_status(
                    f"[{label}] {course_title}\n"
                    f"Episode {pos}/{total}: {ep['title']}\n"
                    f"Current batch: {format_bytes(current_batch_bytes)} / {MAX_PART_SIZE_MB} MB\n"
                    f"Sent parts: {part_counter[0]} | Free disk: {free_gb:.1f} GB",
                    force=True,
                )

                fpath, err = await asyncio.to_thread(
                    download_single_episode,
                    session,
                    course["player_config"],
                    course_dir,
                    ep,
                    mode,
                    quality,
                )

                if err or not fpath:
                    failed.append(err or f"{ep['index']:02d}: download failed")
                    continue

                downloaded += 1
                fsize = os.path.getsize(fpath)
                item = (fpath, os.path.basename(fpath), fsize)

                # If adding this file would exceed the part limit, zip & upload current batch first
                if current_batch and (current_batch_bytes + fsize > safe_limit):
                    await flush_batch(current_batch, is_final=False)
                    current_batch = []
                    current_batch_bytes = 0

                if fsize > safe_limit:
                    await flush_batch([item], is_final=(pos == total and not flushed_any))
                else:
                    current_batch.append(item)
                    current_batch_bytes += fsize

                await asyncio.sleep(0.5)

            if cancelled:
                await safe_edit(
                    status_msg,
                    f"Cancelled: {course_title} ({downloaded} downloaded, {part_counter[0]} part(s) sent before cancel).",
                )
                return

            if downloaded == 0:
                details = "\n".join(failed[:10]) if failed else "No files were downloaded."
                await safe_edit(status_msg, f"Download failed for {course_title}:\n{details}")
                return

            # Flush the final batch
            await flush_batch(current_batch, is_final=True)

            summary = (
                f"Done! {course_title}\n"
                f"Mode: {label}\n"
                f"Downloaded: {downloaded}/{total}\n"
                f"Sent: {part_counter[0]} zip part(s)."
            )
            if failed:
                summary += "\n\nFailed:\n" + "\n".join(failed[:10])
                if len(failed) > 10:
                    summary += f"\n...and {len(failed) - 10} more."
            await safe_edit(status_msg, summary)

        except Exception as e:
            await safe_edit(status_msg, f"Error processing {course_title}:\n{e}")
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)
            CURRENT_JOB.update({
                "running": False,
                "user_id": None,
                "chat_id": None,
                "title": None,
                "mode": None,
                "status": "Idle",
                "cancel_event": None,
            })


async def begin_url_flow(client, event, mode, course_url):
    """Validate course URL, inspect metadata, and either ask video quality or start download."""
    user_id = event.sender_id
    chat_id = event.chat_id

    if JOB_LOCK.locked():
        await event.respond(
            f"A job is already running ({CURRENT_JOB.get('title')}). Use /status or /cancel."
        )
        return

    wait_msg = await event.respond("Fetching course info...")
    tmp_dir = tempfile.mkdtemp(prefix="ttc_meta_", dir=DOWNLOAD_ROOT)
    try:
        cookies_path = resolve_cookies_path(tmp_dir)
        course, qualities = await asyncio.to_thread(
            probe_course_and_qualities,
            cookies_path,
            course_url,
            mode == "video",
        )
    except Exception as e:
        await safe_edit(wait_msg, f"Failed to load course:\n{e}")
        return
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if mode == "video":
        USER_STATES[user_id] = {
            "mode": "video",
            "state": "awaiting_quality",
            "url": course_url,
            "course": course,
        }
        await wait_msg.edit(
            f"Course: {course['title']}\n"
            f"Episodes: {len(course['episodes'])}\n\n"
            "Select video quality:",
            buttons=build_quality_buttons(qualities),
        )
    else:
        USER_STATES.pop(user_id, None)
        await wait_msg.delete()
        asyncio.create_task(process_course_job(client, chat_id, user_id, course, mode))


def register_handlers(client):
    """Attach all Telegram command, callback, and message handlers."""

    @client.on(events.NewMessage(pattern=r"^/(start|help)(?:@\S+)?$"))
    async def cmd_start(event):
        if not is_authorized(event.sender_id):
            await event.respond("Unauthorized user.")
            return
        await event.respond(
            "The Great Courses Downloader Bot\n\n"
            "Commands:\n"
            "/audio [url] - Download audio (.m4a) as ZIP\n"
            "/video [url] - Download video (.mp4) with quality selection as ZIP\n"
            "/subtitle [url] - Download subtitles (.srt) as ZIP\n"
            "/status - Show current job status\n"
            "/cancel - Cancel running job or clear prompt\n\n"
            f"Archives larger than {MAX_PART_SIZE_MB} MB are automatically split into parts.\n\n"
            "Choose an option below:",
            buttons=build_mode_buttons(),
        )

    @client.on(events.NewMessage(pattern=r"^/(audio|video|subtitle|subtitile)(?:@\S+)?(?:\s+(.*))?$"))
    async def cmd_mode(event):
        if not is_authorized(event.sender_id):
            await event.respond("Unauthorized user.")
            return
        raw_mode = event.pattern_match.group(1).lower()
        mode = "subtitle" if raw_mode == "subtitile" else raw_mode
        arg = (event.pattern_match.group(2) or "").strip()
        url = extract_first_url(arg)

        if url:
            await begin_url_flow(client, event, mode, url)
        else:
            USER_STATES[event.sender_id] = {"mode": mode, "state": "awaiting_url"}
            await event.respond(f"Selected {MODE_LABELS[mode]}. Now paste the course URL:")

    @client.on(events.NewMessage(pattern=r"^/status(?:@\S+)?$"))
    async def cmd_status(event):
        if not is_authorized(event.sender_id):
            return
        if not CURRENT_JOB["running"]:
            await event.respond("No active download job.")
            return
        await event.respond(
            f"Active Job: {CURRENT_JOB['title']}\n"
            f"Mode: {MODE_LABELS.get(CURRENT_JOB['mode'], CURRENT_JOB['mode'])}\n"
            f"Status: {CURRENT_JOB['status']}"
        )

    @client.on(events.NewMessage(pattern=r"^/cancel(?:@\S+)?$"))
    async def cmd_cancel(event):
        if not is_authorized(event.sender_id):
            return
        USER_STATES.pop(event.sender_id, None)
        if CURRENT_JOB["running"] and CURRENT_JOB["cancel_event"] is not None:
            CURRENT_JOB["cancel_event"].set()
            await event.respond("Cancelling current download after the active FFmpeg step finishes...")
        else:
            await event.respond("Prompt cleared. No active download running.")

    @client.on(events.CallbackQuery(pattern=rb"^mode:(audio|video|subtitle)$"))
    async def on_mode_button(event):
        if not is_authorized(event.sender_id):
            await event.answer("Unauthorized user.", alert=True)
            return
        mode = event.pattern_match.group(1).decode()
        USER_STATES[event.sender_id] = {"mode": mode, "state": "awaiting_url"}
        await event.answer()
        await event.edit(f"Selected {MODE_LABELS[mode]}. Now paste the course URL:")

    @client.on(events.CallbackQuery(pattern=rb"^qual:(.+)$"))
    async def on_quality_button(event):
        if not is_authorized(event.sender_id):
            await event.answer("Unauthorized user.", alert=True)
            return
        choice = event.pattern_match.group(1).decode()
        state = USER_STATES.get(event.sender_id)

        if choice == "cancel":
            USER_STATES.pop(event.sender_id, None)
            await event.answer("Cancelled.")
            await event.edit("Cancelled.")
            return

        if not state or state.get("state") != "awaiting_quality":
            await event.answer("No pending video selection. Send /video again.", alert=True)
            return

        course = state["course"]
        USER_STATES.pop(event.sender_id, None)
        await event.answer(f"Quality: {choice}")
        await event.delete()
        asyncio.create_task(process_course_job(client, event.chat_id, event.sender_id, course, "video", quality=choice))

    @client.on(events.NewMessage)
    async def on_text_message(event):
        if not event.raw_text or event.raw_text.startswith("/"):
            return
        if not is_authorized(event.sender_id):
            return

        state = USER_STATES.get(event.sender_id)
        if not state or state.get("state") != "awaiting_url":
            return

        url = extract_first_url(event.raw_text)
        if not url:
            await event.respond("Please send a valid http/https course URL (or /cancel).")
            return

        mode = state["mode"]
        USER_STATES.pop(event.sender_id, None)
        await begin_url_flow(client, event, mode, url)


async def run_bot():
    if not (API_ID_RAW.isdigit() and API_HASH and BOT_TOKEN):
        print("Error: Missing required environment variables: API_ID, API_HASH, BOT_TOKEN.")
        sys.exit(1)

    os.makedirs(DOWNLOAD_ROOT, exist_ok=True)
    # Use MemorySession so a full disk can never trigger sqlite3 OperationalError
    client = TelegramClient(MemorySession(), int(API_ID_RAW), API_HASH)
    register_handlers(client)

    await client.start(bot_token=BOT_TOKEN)
    me = await client.get_me()
    print(f"Bot running as @{me.username} (max part size: {MAX_PART_SIZE_MB} MB, upload workers: {UPLOAD_WORKERS})")
    print(f"MTProto AES backend: {get_aes_backend_name()}")
    if ALLOWED_USER_IDS:
        print(f"Restricted to user IDs: {sorted(ALLOWED_USER_IDS)}")
    else:
        print("Warning: ALLOWED_USER_IDS is not set; anyone who finds the bot can use it.")

    if MAX_RUN_MINUTES > 0:
        print(f"Auto-shutdown scheduled in {MAX_RUN_MINUTES} minutes.")
        stop_task = asyncio.create_task(asyncio.sleep(MAX_RUN_MINUTES * 60))
        disconnect_task = asyncio.create_task(client.run_until_disconnected())
        done, pending = await asyncio.wait(
            [stop_task, disconnect_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if client.is_connected():
            await client.disconnect()
        print("Bot stopped gracefully.")
    else:
        await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(run_bot())
