import os
import re
import time
import tempfile
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from requests.adapters import HTTPAdapter
from urllib.parse import urljoin

from downloader import (
    COOKIES_FILE,
    USER_AGENT,
    SITE_ORIGIN,
    REQUEST_TIMEOUT,
    load_cookies_from_file,
    get_course_data,
    download_pdf_guidebook,
    sanitize_filename,
)

DOWNLOAD_WORKERS = 12
SINGLE_FILE_CHUNK_SIZE = 2 * 1024 * 1024  # 2 MB
MAX_RETRIES = 3


def resolve_master_playlist(session, player_config, lecture_sku):
    """Resolve a lecture SKU via link.theplatform.com to its Akamai master.m3u8 URL and content."""
    base_url = player_config['baseUrl'].rstrip('/') + '/'
    manifest_param = player_config.get('manifestParam', 'manifest')
    manifest_value = player_config.get('manifest', 'm3u')

    platform_url = f"{base_url}{lecture_sku}"
    platform_headers = {
        'Origin': SITE_ORIGIN,
        'Referer': f"{SITE_ORIGIN}/",
        'Accept': '*/*',
    }

    try:
        resp = session.get(
            platform_url,
            params={manifest_param: manifest_value},
            headers=platform_headers,
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )

        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get('Location')
            if not location:
                print(f"Error: Redirect from thePlatform missing Location header for {lecture_sku}.")
                return None, None
            master_url = urljoin(platform_url, location)
        elif resp.status_code == 200 and '#EXTM3U' in resp.text:
            return resp.url, resp.text
        else:
            print(f"Error: thePlatform returned status {resp.status_code} for {lecture_sku}.")
            return None, None

        master_resp = session.get(
            master_url,
            headers={'Referer': f"{SITE_ORIGIN}/", 'Accept': '*/*'},
            timeout=REQUEST_TIMEOUT,
        )
        if master_resp.status_code != 200:
            print(f"Error: Failed to fetch master.m3u8 (status {master_resp.status_code}) for {lecture_sku}.")
            return None, None

        return master_resp.url, master_resp.text

    except requests.RequestException as e:
        print(f"Error resolving master playlist for {lecture_sku}: {e}")
        return None, None


def parse_subtitle_variant_from_master(master_content, master_url):
    """Return a sidecar HLS subtitle playlist URL (#EXT-X-MEDIA:TYPE=SUBTITLES) if present."""
    candidates = []
    for raw_line in master_content.splitlines():
        line = raw_line.strip()
        if not line.startswith('#EXT-X-MEDIA:') or 'TYPE=SUBTITLES' not in line:
            continue

        uri_match = re.search(r'URI="([^"]+)"', line)
        if not uri_match:
            continue

        uri = uri_match.group(1)
        is_default = 'DEFAULT=YES' in line
        is_english = bool(re.search(r'LANGUAGE="en(?:-[A-Za-z]+)?"', line, re.IGNORECASE))
        score = (2 if is_default else 0) + (1 if is_english else 0)
        candidates.append((score, uri))

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    return urljoin(master_url, candidates[0][1])


def parse_lowest_video_variant_from_master(master_content, master_url):
    """Pick the lowest-bandwidth video variant URL so CC1 extraction is as fast as possible."""
    variants = []
    lines = [line.strip() for line in master_content.splitlines() if line.strip()]

    for i, line in enumerate(lines):
        if not line.startswith('#EXT-X-STREAM-INF:'):
            continue
        if i + 1 >= len(lines) or lines[i + 1].startswith('#'):
            continue

        bw_match = re.search(r'BANDWIDTH=(\d+)', line)
        bandwidth = int(bw_match.group(1)) if bw_match else 0
        res_match = re.search(r'RESOLUTION=(\d+x\d+)', line)
        resolution = res_match.group(1) if res_match else 'unknown'
        uri = urljoin(master_url, lines[i + 1])
        variants.append((bandwidth, resolution, uri))

    if not variants:
        return None, None

    variants.sort(key=lambda item: item[0])
    return variants[0][2], variants[0][1]


def clean_srt_content(raw_srt):
    """Strip FFmpeg EIA-608 formatting tags (<font>, {\\an7}, \\h) and reindex cleanly."""
    blocks = re.split(r'\r?\n\r?\n+', raw_srt.strip())
    cleaned_blocks = []
    cue_num = 1

    for block in blocks:
        lines = block.splitlines()
        if len(lines) < 3:
            continue

        timestamp = lines[1].strip()
        if '-->' not in timestamp:
            continue

        text_lines = []
        for tline in lines[2:]:
            cleaned = re.sub(r'</?font[^>]*>', '', tline)
            cleaned = re.sub(r'\{\\[^}]+\}', '', cleaned)
            cleaned = cleaned.replace(r'\h', ' ')
            cleaned = re.sub(r'\s+', ' ', cleaned).strip()
            if cleaned:
                text_lines.append(cleaned)

        if not text_lines:
            continue

        cleaned_blocks.append(f"{cue_num}\n{timestamp}\n" + "\n".join(text_lines))
        cue_num += 1

    return "\n\n".join(cleaned_blocks) + ("\n" if cleaned_blocks else "")


def format_subtitle_filename(index, title):
    """Build a clean subtitle filename matching downloader.py / video_downloader.py."""
    cleaned_title = re.sub(rf'^0?{index}\s*[:\-]\s*', '', title).strip()
    safe_ep_title = sanitize_filename(cleaned_title or title)
    return f"{index:02d} - {safe_ep_title}.srt"


def escape_lavfi_url(path_or_url):
    """Escape a local file path or URL for use inside an FFmpeg lavfi movie='...' argument."""
    normalized = path_or_url.replace('\\', '/')
    return normalized.replace(':', r'\:').replace("'", r"\'")


def create_pooled_session(workers=DOWNLOAD_WORKERS):
    """Create a keep-alive requests.Session tuned for concurrent CDN segment downloads."""
    s = requests.Session()
    s.headers.update({
        'User-Agent': USER_AGENT,
        'Referer': f"{SITE_ORIGIN}/",
        'Accept': '*/*',
    })
    adapter = HTTPAdapter(pool_connections=workers, pool_maxsize=workers)
    s.mount('https://', adapter)
    s.mount('http://', adapter)
    return s


def parse_byterange(spec):
    """Parse HLS BYTERANGE string 'length@offset' into (length, offset_or_None)."""
    if not spec:
        return None
    parts = spec.strip('"').split('@')
    try:
        length = int(parts[0])
        offset = int(parts[1]) if len(parts) > 1 else None
        return (length, offset)
    except ValueError:
        return None


def parse_variant_playlist(playlist_text, playlist_url):
    """
    Parse a media playlist (.m3u8) into init map info and ordered segment list.
    Returns (init_spec, segments) where each item is (url, byterange_or_None).
    """
    init_spec = None
    segments = []
    pending_byterange = None
    prev_end_by_url = {}

    for raw_line in playlist_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith('#EXT-X-MAP:'):
            uri_match = re.search(r'URI="([^"]+)"', line)
            if uri_match:
                br_match = re.search(r'BYTERANGE="([^"]+)"', line)
                init_spec = (urljoin(playlist_url, uri_match.group(1)), parse_byterange(br_match.group(1)) if br_match else None)
            continue

        if line.startswith('#EXT-X-BYTERANGE:'):
            br_str = line.split(':', 1)[1].strip()
            pending_byterange = parse_byterange(br_str)
            continue

        if line.startswith('#'):
            continue

        seg_url = urljoin(playlist_url, line)
        br = pending_byterange
        pending_byterange = None
        if br is not None:
            length, offset = br
            if offset is None:
                offset = prev_end_by_url.get(seg_url, 0)
            prev_end_by_url[seg_url] = offset + length
            br = (length, offset)
        segments.append((seg_url, br))

    return init_spec, segments


def fetch_with_retry(session, url, byte_range=None):
    """Fetch a URL (or byte range) with retries and exponential backoff."""
    headers = {}
    if byte_range is not None:
        start, end = byte_range
        headers['Range'] = f'bytes={start}-{end}'

    last_err = None
    for attempt in range(MAX_RETRIES):
        try:
            resp = session.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
            if resp.status_code in (200, 206):
                return resp.content
            last_err = RuntimeError(f"HTTP {resp.status_code}")
        except requests.RequestException as e:
            last_err = e
        time.sleep(0.5 * (2 ** attempt))

    raise RuntimeError(f"Failed after {MAX_RETRIES} retries for {url}: {last_err}")


def download_single_file_parallel(session, url, output_path, workers=DOWNLOAD_WORKERS):
    """Download a single large media file (e.g. CMAF .cmfv) using parallel Range requests."""
    t0 = time.time()
    head = session.head(url, timeout=REQUEST_TIMEOUT)
    total_size = int(head.headers.get('Content-Length', 0))
    accept_ranges = head.headers.get('Accept-Ranges', '').lower() == 'bytes'

    if not accept_ranges or total_size <= SINGLE_FILE_CHUNK_SIZE:
        with session.get(url, stream=True, timeout=REQUEST_TIMEOUT) as resp:
            resp.raise_for_status()
            written = 0
            with open(output_path, 'wb') as f:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        f.write(chunk)
                        written += len(chunk)
        elapsed = max(time.time() - t0, 0.001)
        print(f"  Downloaded {written / 1048576:.1f} MB in {elapsed:.1f}s ({written / 1048576 / elapsed:.2f} MB/s)")
        return

    # Pre-allocate target file and write chunks at their exact offsets
    with open(output_path, 'wb') as f:
        f.truncate(total_size)

    ranges = []
    for start in range(0, total_size, SINGLE_FILE_CHUNK_SIZE):
        end = min(start + SINGLE_FILE_CHUNK_SIZE - 1, total_size - 1)
        ranges.append((start, end))

    lock = threading.Lock()
    done_bytes = 0
    done_chunks = 0
    total_chunks = len(ranges)

    def worker(rng):
        data = fetch_with_retry(session, url, byte_range=rng)
        with lock:
            with open(output_path, 'r+b') as out_f:
                out_f.seek(rng[0])
                out_f.write(data)
        return len(data)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(worker, rng) for rng in ranges]
        for fut in as_completed(futures):
            done_bytes += fut.result()
            done_chunks += 1
            if done_chunks == total_chunks or done_chunks % max(1, total_chunks // 5) == 0:
                elapsed = max(time.time() - t0, 0.001)
                mb = done_bytes / 1048576
                print(f"  Downloaded {done_chunks}/{total_chunks} chunks ({mb:.1f}/{total_size / 1048576:.1f} MB, {mb / elapsed:.2f} MB/s)")


def download_segments_parallel(session, init_spec, segments, output_path, workers=DOWNLOAD_WORKERS):
    """Download multi-file HLS segments concurrently and flush them in exact order."""
    t0 = time.time()
    total_segs = len(segments)
    total_bytes = 0
    completed = 0
    next_to_write = 0
    buffer = {}

    def fetch_seg(idx, seg_url, br):
        req_range = None
        if br is not None:
            length, offset = br
            req_range = (offset, offset + length - 1)
        return idx, fetch_with_retry(session, seg_url, byte_range=req_range)

    with open(output_path, 'wb') as out_f:
        if init_spec is not None:
            init_url, init_br = init_spec
            init_range = (init_br[1] or 0, (init_br[1] or 0) + init_br[0] - 1) if init_br else None
            init_data = fetch_with_retry(session, init_url, byte_range=init_range)
            out_f.write(init_data)
            total_bytes += len(init_data)

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = [ex.submit(fetch_seg, i, seg_url, br) for i, (seg_url, br) in enumerate(segments)]
            for fut in as_completed(futures):
                idx, data = fut.result()
                buffer[idx] = data
                total_bytes += len(data)
                completed += 1

                while next_to_write in buffer:
                    out_f.write(buffer.pop(next_to_write))
                    next_to_write += 1

                if completed == total_segs or completed % max(1, total_segs // 5) == 0:
                    elapsed = max(time.time() - t0, 0.001)
                    mb = total_bytes / 1048576
                    print(f"  Downloaded {completed}/{total_segs} segments ({mb:.1f} MB, {mb / elapsed:.2f} MB/s)")


def download_video_variant_locally(video_m3u8_url, temp_dir):
    """Download the lowest-bitrate video playlist locally for fast offline CC1 extraction."""
    pooled = create_pooled_session(DOWNLOAD_WORKERS)
    try:
        resp = pooled.get(video_m3u8_url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        init_spec, segments = parse_variant_playlist(resp.text, resp.url)
        if not segments:
            raise RuntimeError("No media segments found in video playlist.")

        unique_urls = {seg_url for seg_url, _ in segments}
        ext = os.path.splitext(segments[0][0].split('?', 1)[0])[1].lower() or '.ts'
        local_path = os.path.join(temp_dir, f"video_cc_src{ext}")

        if len(unique_urls) == 1 and segments[0][1] is not None:
            # Single-file CMAF/fMP4 byte-range stream (e.g. .cmfv)
            print(f"  Downloading single-file {ext} stream ({DOWNLOAD_WORKERS} parallel connections)...")
            download_single_file_parallel(pooled, segments[0][0], local_path, workers=DOWNLOAD_WORKERS)
        else:
            # Multi-file MPEG-TS (.ts) or multi-file fMP4 (.m4s) stream
            print(f"  Downloading {len(segments)} {ext} segments ({DOWNLOAD_WORKERS} parallel connections)...")
            download_segments_parallel(pooled, init_spec, segments, local_path, workers=DOWNLOAD_WORKERS)

        return local_path
    finally:
        pooled.close()


def download_sidecar_subtitles_with_ffmpeg(sub_m3u8_url, output_path):
    """Download sidecar HLS WebVTT/TTML subtitles and convert to SRT with FFmpeg."""
    print(f"Downloading Sidecar Subtitles: {os.path.basename(output_path)}")
    tmp_path = output_path + ".part.srt"

    cmd = [
        'ffmpeg',
        '-user_agent', USER_AGENT,
        '-headers', f'Referer: {SITE_ORIGIN}/\r\n',
        '-i', sub_m3u8_url,
        '-c:s', 'srt',
        '-y', tmp_path,
    ]

    try:
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        os.replace(tmp_path, output_path)
        print("Subtitle Download Complete.")
        return True
    except subprocess.CalledProcessError as e:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        stderr_text = e.stderr.decode(errors='replace').strip()
        print(f"FFmpeg Error:\n{stderr_text[-1000:]}")
        return False
    except FileNotFoundError:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        print("Error: ffmpeg not found. Please install FFmpeg and add it to your PATH.")
        return False


def extract_cc1_subtitles_with_ffmpeg(video_m3u8_url, output_path):
    """
    Download the lowest-bitrate video stream concurrently to a temp file, extract
    embedded CEA-608 CC1 closed captions locally with FFmpeg lavfi movie+subcc,
    and clean the resulting SRT markup.
    """
    print(f"Extracting CC1 Subtitles: {os.path.basename(output_path)}")
    tmp_path = output_path + ".part.srt"

    try:
        with tempfile.TemporaryDirectory(prefix="ttc_cc_") as temp_dir:
            local_video_path = download_video_variant_locally(video_m3u8_url, temp_dir)
            escaped_path = escape_lavfi_url(local_video_path)

            t_extract = time.time()
            print("  Extracting CC1 captions locally with FFmpeg...")
            cmd = [
                'ffmpeg',
                '-v', 'warning',
                '-f', 'lavfi',
                '-i', f"movie='{escaped_path}'[out0+subcc]",
                '-map', '0:s:0',
                '-y', tmp_path,
            ]
            subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            print(f"  CC1 extraction finished in {time.time() - t_extract:.1f}s.")

        if not os.path.exists(tmp_path):
            print("No subtitle file produced.")
            return False

        with open(tmp_path, 'r', encoding='utf-8', errors='replace') as f:
            raw_srt = f.read()

        cleaned = clean_srt_content(raw_srt)
        if not cleaned.strip():
            os.remove(tmp_path)
            print("Warning: No embedded CC1 captions found in this lecture.")
            return False

        with open(tmp_path, 'w', encoding='utf-8') as f:
            f.write(cleaned)

        os.replace(tmp_path, output_path)
        print("Subtitle Extraction Complete.")
        return True
    except subprocess.CalledProcessError as e:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        stderr_text = e.stderr.decode(errors='replace').strip()
        print(f"FFmpeg Error:\n{stderr_text[-1000:]}")
        return False
    except FileNotFoundError:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        print("Error: ffmpeg not found. Please install FFmpeg and add it to your PATH.")
        return False
    except Exception as e:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        print(f"Error extracting subtitles: {e}")
        return False


def main():
    print("--- The Great Courses Subtitle Downloader (No Selenium) ---")

    # 1. Load Session with Cookies
    session = load_cookies_from_file(COOKIES_FILE)

    # 2. Get Course URL from User
    course_url = input("Paste Course URL: ").strip()
    if not course_url:
        course_url = "https://plus.thegreatcourses.com/civilization-and-the-cosmos-an-integrated-history?tn=1099_tray_Course_17_1_80342"
        print(f"Using default: {course_url}")

    # 3. Fetch Page & Parse Course Info
    try:
        course = get_course_data(session, course_url)
    except Exception as e:
        print(f"Error: {e}")
        return

    course_title = course['title']
    course_id = course['course_id']
    player_config = course['player_config']
    episodes = course['episodes']

    print(f"Course: {course_title}")
    print(f"Detected Course ID: {course_id or 'Unknown'}")
    print(f"thePlatform Base URL: {player_config['baseUrl']}")
    print(f"Episodes Found: {len(episodes)}")

    # 4. Create Folder
    safe_title = sanitize_filename(course_title)
    os.makedirs(safe_title, exist_ok=True)

    # 5. Download Guidebook (skipped if already present)
    if course['guidebook_url']:
        download_pdf_guidebook(session, course['guidebook_url'], safe_title, course_title)
    else:
        print("Guidebook URL not found in page source.")

    # 6. Download Subtitles
    print("\n--- Starting Subtitle Downloads ---")
    for pos, ep in enumerate(episodes, 1):
        ep_index = ep['index']
        ep_sku = ep['sku']
        ep_title = ep['title']

        filename = format_subtitle_filename(ep_index, ep_title)
        filepath = os.path.join(safe_title, filename)

        if os.path.exists(filepath):
            print(f"Skipping {ep_index}: Already exists ({filename}).")
            continue

        print(f"\nProcessing Episode {pos}/{len(episodes)} [{ep_sku}]: {ep_title}")

        master_url, master_content = resolve_master_playlist(session, player_config, ep_sku)
        if not master_url or not master_content:
            print("Could not resolve master playlist. Skipping.")
            continue

        # Prefer sidecar HLS subtitle playlist if available; otherwise extract embedded CC1
        sidecar_url = parse_subtitle_variant_from_master(master_content, master_url)
        if sidecar_url:
            print(f"Sidecar Subtitle URL: {sidecar_url}")
            success = download_sidecar_subtitles_with_ffmpeg(sidecar_url, filepath)
        else:
            video_url, resolution = parse_lowest_video_variant_from_master(master_content, master_url)
            if not video_url:
                print("Could not find a video variant to extract CC1 captions from. Skipping.")
                continue
            print(f"Using {resolution} video stream for CC1 extraction.")
            success = extract_cc1_subtitles_with_ffmpeg(video_url, filepath)

        if not success:
            print("Failed to download subtitles. Moving to next.")

        time.sleep(1)


if __name__ == "__main__":
    main()
