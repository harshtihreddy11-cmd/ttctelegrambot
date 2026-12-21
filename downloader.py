import os
import re
import sys
import json
import time
import subprocess
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin

# --- CONFIGURATION ---
COOKIES_FILE = "cookies.txt"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:162.0) Gecko/20100101 Firefox/162.0"
SITE_ORIGIN = "https://plus.thegreatcourses.com"
REQUEST_TIMEOUT = 30


def sanitize_filename(name):
    """Remove characters that are invalid in filenames."""
    return re.sub(r'[\\/*?:"<>|]', "", name).strip().rstrip('.')


def load_cookies_from_file(filepath):
    """Load cookies from Netscape format file (including #HttpOnly_) into a requests session."""
    session = requests.Session()
    session.headers.update({'User-Agent': USER_AGENT})

    if not os.path.exists(filepath):
        print(f"Error: {filepath} not found.")
        sys.exit(1)

    with open(filepath, 'r', encoding='utf-8', errors='replace') as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue

            is_http_only = False
            if line.startswith('#HttpOnly_'):
                is_http_only = True
                line = line[len('#HttpOnly_'):]
            elif line.startswith('#'):
                continue

            parts = line.split('\t')
            if len(parts) >= 7:
                # Domain, IncludeSubdomains, Path, Secure, Expiry, Name, Value
                domain, _flag, path, secure, _expiry, name, value = parts[:7]
                rest = {'HttpOnly': None} if is_http_only else {}
                session.cookies.set(
                    name,
                    value,
                    domain=domain,
                    path=path,
                    secure=(secure.lower() == 'true'),
                    rest=rest,
                )
    return session


def extract_player_config(soup, html_text):
    """Extract rbBitPlayer configuration (baseUrl, manifestParam, manifest, courseId, courseTitle)."""
    for script in soup.find_all('script', type='text/x-magento-init'):
        raw = script.string or ''
        if 'rbBitPlayer' not in raw:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            player_cfg = data.get('*', {}).get('rbBitPlayer')
            if isinstance(player_cfg, dict) and player_cfg.get('baseUrl'):
                return player_cfg

    # Fallback regex in case Magento init JSON contains minor formatting quirks
    base_url_match = re.search(r'"baseUrl"\s*:\s*"(https://link\.theplatform\.com/[^"]+)"', html_text)
    if not base_url_match:
        base_url_match = re.search(r'(https://link\.theplatform\.com/s/[^"\'\s]+/media/guid/\d+/)', html_text)

    if not base_url_match:
        return None

    manifest_param_match = re.search(r'"manifestParam"\s*:\s*"([^"]+)"', html_text)
    manifest_match = re.search(r'"manifest"\s*:\s*"([^"]+)"', html_text)
    course_id_match = re.search(r'"courseId"\s*:\s*"(\d+)"', html_text)
    course_title_match = re.search(r'"courseTitle"\s*:\s*"([^"]+)"', html_text)

    return {
        'baseUrl': base_url_match.group(1),
        'manifestParam': manifest_param_match.group(1) if manifest_param_match else 'manifest',
        'manifest': manifest_match.group(1) if manifest_match else 'm3u',
        'courseId': course_id_match.group(1) if course_id_match else None,
        'courseTitle': course_title_match.group(1) if course_title_match else None,
    }


def extract_episodes(soup, course_id=None):
    """Extract ordered episode list with real thePlatform video IDs (SKUs)."""
    episodes = []

    # 1. Primary source: DOM .play-lecture elements carry the real SKU/video_id (e.g. ZV10710-L01)
    #    Note: JSON-LD episodeNumber is a numeric product code (e.g. 80331), NOT the video SKU.
    lecture_items = soup.select('.play-lecture[data-video-id], .play-lecture[data-sku], .play-lecture[data-lec-id]')
    for pos, item in enumerate(lecture_items, 1):
        sku = (item.get('data-video-id') or item.get('data-sku') or item.get('data-lec-id') or '').strip()
        if not sku:
            continue

        raw_idx = item.get('data-idx')
        try:
            idx = int(raw_idx) if raw_idx is not None else pos
        except ValueError:
            idx = pos

        title = (item.get('data-title') or '').strip()
        if not title:
            title_elem = item.find('span', class_='title')
            title = title_elem.get_text(strip=True) if title_elem else f"Lecture {idx}"

        episodes.append({
            'index': idx,
            'sku': sku,
            'title': title,
        })

    if episodes:
        return episodes

    # 2. Fallback: JSON-LD Course schema (only used if DOM elements are absent)
    json_scripts = soup.find_all('script', type='application/ld+json')
    for script in json_scripts:
        if not script.string:
            continue
        try:
            data = json.loads(script.string)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict) and data.get('@type') == 'Course':
            has_part = data.get('hasCourseInstance', {}).get('hasPart', [])
            for pos, ep in enumerate(has_part, 1):
                if ep.get('@type') != 'Episode':
                    continue
                ep_num = str(ep.get('episodeNumber') or '').strip()
                if re.match(r'^[A-Z]+\d+', ep_num):
                    sku = ep_num
                elif course_id:
                    sku = f"ZV{course_id}-L{pos:02d}"
                else:
                    sku = ''
                if sku:
                    episodes.append({
                        'index': pos,
                        'sku': sku,
                        'title': (ep.get('name') or f"Lecture {pos}").strip(),
                    })
            if episodes:
                print("Warning: Used JSON-LD fallback for episodes; derived lecture SKUs may need verification.")
                return episodes

    return episodes


def get_course_data(session, course_url):
    """Fetch course page once and extract title, course_id, guidebook URL, player config, and episodes."""
    print(f"Fetching course data from: {course_url}")
    response = session.get(course_url, timeout=REQUEST_TIMEOUT)

    if response.status_code != 200:
        raise Exception(f"Failed to load course page. Status: {response.status_code}. Check cookies.")

    html_text = response.text
    soup = BeautifulSoup(html_text, 'html.parser')

    # 1. Player config (contains thePlatform baseUrl, manifest params, courseId, courseTitle)
    player_config = extract_player_config(soup, html_text)
    if not player_config:
        raise Exception("Could not find rbBitPlayer / thePlatform baseUrl in course page.")

    # 2. Course title
    course_title = player_config.get('courseTitle')
    if not course_title:
        title_tag = soup.find('h1', itemprop='name') or soup.find('title')
        course_title = title_tag.get_text(strip=True) if title_tag else "Unknown Course"
    course_title = sanitize_filename(course_title)

    # 3. Course ID
    course_id = player_config.get('courseId')
    if not course_id:
        course_id_match = re.search(r'course_id["\s:=]+[\'"]?(\d+)', html_text)
        if not course_id_match:
            course_id_match = re.search(r'/(\d{4,6})[-/]', course_url)
        course_id = course_id_match.group(1) if course_id_match else None

    # 4. Guidebook PDF URL
    guidebook_url = None
    for script in soup.find_all('script'):
        raw = script.string or ''
        if 'productGuideBooksUrl' in raw:
            match = re.search(r"productGuideBooksUrl\s*:\s*['\"]([^'\"]+)['\"]", raw)
            if match:
                guidebook_url = match.group(1)
                break

    # 5. Episodes
    episodes = extract_episodes(soup, course_id=course_id)
    if not episodes:
        raise Exception("No episodes found. The page structure might have changed.")

    return {
        'title': course_title,
        'course_id': course_id,
        'guidebook_url': guidebook_url,
        'player_config': player_config,
        'episodes': episodes,
    }


def parse_audio_variant_from_master(master_content, master_url):
    """
    Parse the audio-only variant URI from an HLS master playlist.
    Handles tags like:
      #EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="AUDIOGROUP",LANGUAGE="en",NAME="English",DEFAULT=YES,AUTOSELECT=YES,CHANNELS="2",URI="...m3u8"
    """
    candidates = []
    for raw_line in master_content.splitlines():
        line = raw_line.strip()
        if not line.startswith('#EXT-X-MEDIA:') or 'TYPE=AUDIO' not in line:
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


def resolve_audio_m3u8_url(session, player_config, lecture_sku):
    """
    Resolve a lecture SKU (e.g. ZV10710-L04) via link.theplatform.com to its
    Akamai master.m3u8 URL, then extract the audio-only CMAF/HLS playlist URL.
    """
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
        # 1. Request thePlatform link without auto-redirect so we can validate the 302 Location cleanly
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
                return None
            master_url = urljoin(platform_url, location)
        elif resp.status_code == 200 and '#EXTM3U' in resp.text:
            master_url = resp.url
            audio_url = parse_audio_variant_from_master(resp.text, master_url)
            return audio_url or master_url
        else:
            print(f"Error: thePlatform returned status {resp.status_code} for {lecture_sku}.")
            return None

        # 2. Fetch the per-lecture master.m3u8 from Akamai
        master_resp = session.get(
            master_url,
            headers={'Referer': f"{SITE_ORIGIN}/", 'Accept': '*/*'},
            timeout=REQUEST_TIMEOUT,
        )
        if master_resp.status_code != 200:
            print(f"Error: Failed to fetch master.m3u8 (status {master_resp.status_code}) for {lecture_sku}.")
            return None

        # 3. Extract and resolve the audio-only variant URL from #EXT-X-MEDIA:TYPE=AUDIO
        audio_url = parse_audio_variant_from_master(master_resp.text, master_resp.url)
        if audio_url:
            return audio_url

        # Fallback: let FFmpeg pull the audio track directly from the master playlist
        print(f"Warning: No separate audio URI found in master.m3u8 for {lecture_sku}; falling back to master playlist.")
        return master_resp.url

    except requests.RequestException as e:
        print(f"Error resolving stream URL for {lecture_sku}: {e}")
        return None


def is_adts_ts_playlist(session, m3u8_url):
    """Return True if playlist segments appear to be MPEG-TS (ADTS), False for CMAF/fMP4."""
    try:
        resp = session.get(
            m3u8_url,
            headers={'Referer': f"{SITE_ORIGIN}/", 'Accept': '*/*'},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return False
        text = resp.text
        if '#EXT-X-MAP:' in text or '.cmfa' in text or '.m4s' in text or '.mp4' in text:
            return False
        return '.ts' in text or '.aac' in text
    except requests.RequestException:
        return False


def download_audio_with_ffmpeg(m3u8_url, output_path, use_adtstoasc=False):
    """Download HLS audio using FFmpeg into a temporary file, then move into place on success."""
    if not m3u8_url:
        print("Skipping: No valid m3u8 URL provided.")
        return False

    print(f"Downloading Audio: {os.path.basename(output_path)}")
    tmp_path = output_path + ".part.m4a"

    cmd = [
        'ffmpeg',
        '-user_agent', USER_AGENT,
        '-headers', f'Referer: {SITE_ORIGIN}/\r\n',
        '-i', m3u8_url,
        '-map', '0:a:0',
        '-vn',
        '-c:a', 'copy',
    ]
    if use_adtstoasc:
        # Only needed for ADTS AAC inside MPEG-TS; CMAF/fMP4 (.cmfa) must NOT use aac_adtstoasc.
        cmd.extend(['-bsf:a', 'aac_adtstoasc'])
    cmd.extend(['-y', tmp_path])

    try:
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        os.replace(tmp_path, output_path)
        print("Audio Download Complete.")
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


def download_pdf_guidebook(session, guidebook_url, folder_path, course_title):
    """Download the PDF guidebook."""
    if not guidebook_url:
        print("No guidebook URL found.")
        return

    pdf_filename = os.path.join(folder_path, f"{sanitize_filename(course_title)}_Guidebook.pdf")
    if os.path.exists(pdf_filename):
        print(f"Guidebook already exists: {pdf_filename}")
        return

    print("Downloading Guidebook...")
    try:
        resp = session.get(guidebook_url, timeout=REQUEST_TIMEOUT)
        if resp.status_code == 200 and resp.content.startswith(b'%PDF'):
            with open(pdf_filename, 'wb') as f:
                f.write(resp.content)
            print(f"Guidebook saved to: {pdf_filename}")
        elif resp.status_code == 200:
            print("Warning: Guidebook response was not a valid PDF.")
        else:
            print(f"Failed to download guidebook. Status: {resp.status_code}")
    except requests.RequestException as e:
        print(f"Error downloading guidebook: {e}")


def format_episode_filename(index, title):
    """Build a clean episode filename without duplicating a leading lecture number."""
    cleaned_title = re.sub(rf'^0?{index}\s*[:\-]\s*', '', title).strip()
    safe_ep_title = sanitize_filename(cleaned_title or title)
    return f"{index:02d} - {safe_ep_title}.m4a"


def main():
    print("--- The Great Courses Downloader (No Selenium) ---")

    # 1. Load Session with Cookies
    session = load_cookies_from_file(COOKIES_FILE)

    # 2. Get Course URL from User
    course_url = input("Paste Course URL: ").strip()
    if not course_url:
        course_url = "https://plus.thegreatcourses.com/civilization-and-the-cosmos-an-integrated-history?tn=1099_tray_Course_17_1_80342"
        print(f"Using default: {course_url}")

    # 3. Fetch Page & Parse Everything Once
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

    # 5. Download Guidebook
    if course['guidebook_url']:
        download_pdf_guidebook(session, course['guidebook_url'], safe_title, course_title)
    else:
        print("Guidebook URL not found in page source.")

    # 6. Download Episodes
    print("\n--- Starting Episode Downloads ---")
    for pos, ep in enumerate(episodes, 1):
        ep_index = ep['index']
        ep_sku = ep['sku']
        ep_title = ep['title']

        filename = format_episode_filename(ep_index, ep_title)
        filepath = os.path.join(safe_title, filename)

        if os.path.exists(filepath):
            print(f"Skipping {ep_index}: Already exists ({filename}).")
            continue

        print(f"\nProcessing Episode {pos}/{len(episodes)} [{ep_sku}]: {ep_title}")

        m3u8_url = resolve_audio_m3u8_url(session, player_config, ep_sku)
        if m3u8_url:
            print(f"Stream URL: {m3u8_url}")
            use_adtstoasc = is_adts_ts_playlist(session, m3u8_url)
            success = download_audio_with_ffmpeg(m3u8_url, filepath, use_adtstoasc=use_adtstoasc)
            if not success:
                print("Failed to download audio. Moving to next.")
        else:
            print("Could not resolve stream URL. Skipping.")

        time.sleep(1)


if __name__ == "__main__":
    main()