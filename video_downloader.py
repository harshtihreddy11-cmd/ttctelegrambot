import os
import re
import time
import subprocess
import requests
from urllib.parse import urljoin

from downloader import (
    COOKIES_FILE,
    USER_AGENT,
    SITE_ORIGIN,
    REQUEST_TIMEOUT,
    load_cookies_from_file,
    get_course_data,
    parse_audio_variant_from_master,
    is_adts_ts_playlist,
    download_pdf_guidebook,
    sanitize_filename,
)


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


def parse_video_variants_from_master(master_content, master_url):
    """Parse all video variants from #EXT-X-STREAM-INF lines, sorted highest quality first."""
    variants = []
    lines = [line.strip() for line in master_content.splitlines() if line.strip()]

    for i, line in enumerate(lines):
        if not line.startswith('#EXT-X-STREAM-INF:'):
            continue
        if i + 1 >= len(lines) or lines[i + 1].startswith('#'):
            continue

        bw_match = re.search(r'BANDWIDTH=(\d+)', line)
        bandwidth = int(bw_match.group(1)) if bw_match else 0

        res_match = re.search(r'RESOLUTION=(\d+)x(\d+)', line)
        if res_match:
            width, height = int(res_match.group(1)), int(res_match.group(2))
            resolution = f"{width}x{height}"
        else:
            width, height = 0, 0
            resolution = 'unknown'

        variants.append({
            'bandwidth': bandwidth,
            'width': width,
            'height': height,
            'resolution': resolution,
            'url': urljoin(master_url, lines[i + 1]),
        })

    variants.sort(key=lambda v: (v['height'], v['bandwidth']), reverse=True)
    return variants


def select_video_variant(variants, preferred_quality='best'):
    """Pick a video variant matching preferred_quality ('best', '720p', '480p', '360p', etc.)."""
    if not variants:
        return None

    pref = preferred_quality.strip().lower().rstrip('p')
    if not pref or pref == 'best':
        return variants[0]
    if pref == 'worst':
        return variants[-1]

    if pref.isdigit():
        target_h = int(pref)
        # Exact height match first
        for v in variants:
            if v['height'] == target_h:
                return v
        # Otherwise pick highest variant at or below target height
        below = [v for v in variants if v['height'] and v['height'] <= target_h]
        if below:
            return below[0]
        # Otherwise lowest available
        return variants[-1]

    return variants[0]


def format_video_filename(index, title):
    """Build a clean video filename matching downloader.py / subtitile_downloader.py."""
    cleaned_title = re.sub(rf'^0?{index}\s*[:\-]\s*', '', title).strip()
    safe_ep_title = sanitize_filename(cleaned_title or title)
    return f"{index:02d} - {safe_ep_title}.mp4"


def download_video_with_ffmpeg(video_m3u8_url, audio_m3u8_url, output_path, use_adtstoasc=False):
    """Download and losslessly mux HLS video + audio into an MP4 file."""
    if not video_m3u8_url:
        print("Skipping: No valid video m3u8 URL provided.")
        return False

    print(f"Downloading Video: {os.path.basename(output_path)}")
    tmp_path = output_path + ".part.mp4"
    header_arg = f'Referer: {SITE_ORIGIN}/\r\n'

    cmd = [
        'ffmpeg',
        '-user_agent', USER_AGENT,
        '-headers', header_arg,
        '-i', video_m3u8_url,
    ]
    if audio_m3u8_url:
        cmd.extend([
            '-user_agent', USER_AGENT,
            '-headers', header_arg,
            '-i', audio_m3u8_url,
            '-map', '0:v:0',
            '-map', '1:a:0',
        ])
    else:
        cmd.extend([
            '-map', '0:v:0',
            '-map', '0:a:0?',
        ])

    cmd.extend(['-c', 'copy'])
    if use_adtstoasc:
        # Only needed for ADTS AAC inside MPEG-TS; CMAF/fMP4 (.cmfa) must NOT use aac_adtstoasc.
        cmd.extend(['-bsf:a', 'aac_adtstoasc'])
    cmd.extend(['-movflags', '+faststart', '-y', tmp_path])

    try:
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        os.replace(tmp_path, output_path)
        print("Video Download Complete.")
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


def main():
    print("--- The Great Courses Video Downloader (No Selenium) ---")

    # 1. Load Session with Cookies
    session = load_cookies_from_file(COOKIES_FILE)

    # 2. Get Course URL from User
    course_url = input("Paste Course URL: ").strip()
    if not course_url:
        course_url = "https://plus.thegreatcourses.com/civilization-and-the-cosmos-an-integrated-history?tn=1099_tray_Course_17_1_80342"
        print(f"Using default: {course_url}")

    preferred_quality = input("Preferred Quality (best / 720p / 480p / 360p) [default: best]: ").strip() or "best"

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
    print(f"Quality Preference: {preferred_quality}")

    # 4. Create Folder
    safe_title = sanitize_filename(course_title)
    os.makedirs(safe_title, exist_ok=True)

    # 5. Download Guidebook (skipped if already present)
    if course['guidebook_url']:
        download_pdf_guidebook(session, course['guidebook_url'], safe_title, course_title)
    else:
        print("Guidebook URL not found in page source.")

    # 6. Download Videos
    print("\n--- Starting Video Downloads ---")
    for pos, ep in enumerate(episodes, 1):
        ep_index = ep['index']
        ep_sku = ep['sku']
        ep_title = ep['title']

        filename = format_video_filename(ep_index, ep_title)
        filepath = os.path.join(safe_title, filename)

        if os.path.exists(filepath):
            print(f"Skipping {ep_index}: Already exists ({filename}).")
            continue

        print(f"\nProcessing Episode {pos}/{len(episodes)} [{ep_sku}]: {ep_title}")

        master_url, master_content = resolve_master_playlist(session, player_config, ep_sku)
        if not master_url or not master_content:
            print("Could not resolve master playlist. Skipping.")
            continue

        variants = parse_video_variants_from_master(master_content, master_url)
        selected = select_video_variant(variants, preferred_quality)
        if not selected:
            print("Could not find a video variant in master.m3u8. Skipping.")
            continue

        audio_url = parse_audio_variant_from_master(master_content, master_url)
        use_adtstoasc = is_adts_ts_playlist(session, audio_url) if audio_url else False

        print(f"Selected Video: {selected['resolution']} ({selected['bandwidth'] // 1000} kbps)")
        if audio_url:
            print(f"Audio Track: {audio_url}")
        else:
            print("No separate audio URI found; muxing audio from video playlist if present.")

        success = download_video_with_ffmpeg(selected['url'], audio_url, filepath, use_adtstoasc=use_adtstoasc)
        if not success:
            print("Failed to download video. Moving to next.")

        time.sleep(1)


if __name__ == "__main__":
    main()
