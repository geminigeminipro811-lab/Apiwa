"""Scraping TikTok: cari video lewat kata kunci, lalu kumpulkan link/QR grup WhatsApp dari komentarnya."""
import io
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin, urlparse

import requests
import zxingcpp
from PIL import Image, ImageOps

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)
MOBILE_USER_AGENT = (
    "com.ss.android.ugc.trill/261399 (Linux; U; Android 10; en_US; Pixel 4; "
    "Build/QQ3A.200805.001; Cronet/58.0.2991.0)"
)
LANG = "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7"
WIB = timezone(timedelta(hours=7))  # server Vercel memakai UTC
TIMEOUT = (4, 8)  # (connect, read) supaya proxy mati cepat dilewati
# Env PROXY_LIST_URL menimpa sumber proxy; isi "off" untuk tanpa proxy
PROXY_LIST_URL = os.environ.get("PROXY_LIST_URL") or "https://api.ikyyxd.my.id/v2l/proxy-free/ikyy-xsample"
PROXY_CACHE_SECONDS = 600
PROXY_TRIES = 3
_proxy_cache = {"at": 0.0, "items": []}
# Ingatan sementara (selama instance server hidup)
BAD_PROXY_SECONDS = 600
_bad_proxies = {}
_good_proxy = {"url": None}
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_REPLY_PAGES = 5

SEARCH_COUNT = 12  # jumlah video per halaman pencarian web
SEARCH_ENDPOINTS = (
    "https://www.tiktok.com/api/search/general/full/",
    "https://www.tiktok.com/api/search/item/full/",
)
MOBILE_SEARCH_URL = "https://api16-normal-c-useast1a.tiktokv.com/aweme/v1/search/item/"

WA_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?chat\.whatsapp\.com/(?:invite/)?([A-Za-z0-9_-]{15,32})(?![A-Za-z0-9_-])(?:\?[^\s\"'<>)\],;]*)?",
    re.IGNORECASE,
)
VIDEO_ID_RE = re.compile(r"/(?:video|photo)/(\d+)")


class TikTokError(Exception):
    """TikTok menolak atau mengembalikan respons yang tidak bisa dipakai."""


def extract_wa_links(text):
    codes = dict.fromkeys(m.group(1) for m in WA_LINK_RE.finditer(text or ""))
    return [f"https://chat.whatsapp.com/{c}" for c in codes]


def _check_tiktok_url(url):
    """Hanya host tiktok.com, supaya API tidak bisa dipakai membuka URL sembarang."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "tiktok.com" or host.endswith(".tiktok.com")):
        raise ValueError("URL harus mengarah ke tiktok.com")


def resolve_video(session, url_or_id):
    text = url_or_id.strip()
    if re.fullmatch(r"\d{15,22}", text):
        return text, f"https://www.tiktok.com/@_/video/{text}"
    if not text.startswith(("http://", "https://")):
        text = "https://" + text
    text = text.replace("http://", "https://", 1)

    # Redirect diikuti manual agar setiap hop dicek
    for _ in range(6):
        _check_tiktok_url(text)
        match = VIDEO_ID_RE.search(urlparse(text).path)
        if match:
            return match.group(1), text
        resp = session.get(text, timeout=TIMEOUT, allow_redirects=False)
        location = resp.headers.get("location")
        if not location:
            html = re.search(r"/(?:video|photo)/(\d{15,22})", resp.text)
            if html:
                return html.group(1), f"https://www.tiktok.com/@_/video/{html.group(1)}"
            break
        text = urljoin(text, location)
    raise ValueError("Tidak bisa mengambil video_id dari URL tersebut")


def _parse_proxies(entries):
    items = []
    for entry in entries:
        parts = str(entry).strip().split(":")
        if len(parts) == 4 and parts[1].isdigit():
            host, port, user, password = parts
            items.append(f"http://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}")
    return items


def pick_proxies(proxies):
    """Proxy terakhir yang berhasil dulu; yang baru saja gagal dilewati."""
    now = time.monotonic()
    usable = [p for p in proxies if now - _bad_proxies.get(p, -BAD_PROXY_SECONDS) >= BAD_PROXY_SECONDS]
    usable = usable or proxies
    random.shuffle(usable := list(usable))
    if _good_proxy["url"] in usable:
        usable.remove(_good_proxy["url"])
        usable.insert(0, _good_proxy["url"])
    return usable[:PROXY_TRIES]


def load_proxies():
    """Daftar "ip:port:user:pass" -> URL proxy HTTP. Disimpan sebentar di memori."""
    own = os.environ.get("PROXIES", "")  # proxy milik sendiri: ip:port:user:pass,ip:port:user:pass
    if own:
        return _parse_proxies(own.split(","))
    if PROXY_LIST_URL.lower() == "off":
        return []
    if _proxy_cache["items"] and time.monotonic() - _proxy_cache["at"] < PROXY_CACHE_SECONDS:
        return _proxy_cache["items"]
    try:
        resp = requests.get(PROXY_LIST_URL, timeout=TIMEOUT)
        resp.raise_for_status()
        items = _parse_proxies(resp.json())
    except (requests.RequestException, ValueError, TypeError):
        return _proxy_cache["items"]
    _proxy_cache.update(at=time.monotonic(), items=items)
    return items


def proxy_label(proxy):
    """ip:port saja, tanpa username/password."""
    return proxy.rsplit("@", 1)[-1] if proxy else "direct"


def _clean(message):
    return re.sub(r"//[^/\s'@]+@", "//***@", str(message))


def _short(error):
    """Pesan error ringkas untuk respons API."""
    text = _clean(error)
    if "ProxyError" in text or "Unable to connect to proxy" in text:
        return "proxy tidak bisa dihubungi"
    if "timed out" in text.lower():
        return "timeout"
    return text[:150]


def new_session(proxy=None):
    session = requests.Session()
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
        session.trust_env = False  # jangan sampai ditimpa env HTTPS_PROXY
    session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": LANG})
    return session


def warmup(session, video_url):
    """Ambil cookie tamu (ttwid, msToken). Kegagalan di sini tidak fatal."""
    for url in ("https://www.tiktok.com/", video_url):
        try:
            session.get(url, timeout=TIMEOUT, headers={"Accept": "text/html,*/*;q=0.8"})
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout):
            raise
        except requests.RequestException:
            pass


def warmup_search(session, keyword):
    """Ambil cookie tamu + cookie halaman pencarian (ttwid, msToken, dll)."""
    pages = ("https://www.tiktok.com/", "https://www.tiktok.com/search/video?q=" + quote(keyword))
    for url in pages:
        try:
            session.get(url, timeout=TIMEOUT, headers={"Accept": "text/html,*/*;q=0.8"})
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout):
            raise
        except requests.RequestException:
            pass


def api_get_json(session, url, params, referer):
    for cookie in session.cookies:
        if cookie.name == "msToken" and cookie.value:
            params["msToken"] = cookie.value
    try:
        resp = session.get(
            url,
            params=params,
            timeout=TIMEOUT,
            headers={"Accept": "application/json, text/plain, */*", "Referer": referer},
        )
        if resp.status_code != 200:
            raise TikTokError(f"HTTP {resp.status_code}")
        if not resp.text.strip():
            raise TikTokError("respons kosong (kemungkinan filter anti-bot)")
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        raise TikTokError(str(e)) from e
    if data.get("status_code", 0) != 0:
        raise TikTokError(f"status_code={data.get('status_code')} {data.get('status_msg', '')}")
    return data


def image_candidates(comment):
    """Daftar URL per gambar komentar, resolusi terbesar lebih dulu."""

    def urls(obj):
        if isinstance(obj, str):
            return [obj] if obj.startswith(("http://", "https://")) else []
        if isinstance(obj, dict):
            return [u for x in obj.get("url_list") or [] for u in urls(x)]
        return []

    items = []
    for key in ("image_list", "images", "comment_images"):
        if isinstance(comment.get(key), list):
            items.extend(comment[key])
    if isinstance(comment.get("image"), dict):
        items.append(comment["image"])

    keys = ("origin_url", "large_url", "display_image", "medium_url", "crop_url", "thumb_url")
    results = []
    for item in items:
        found = []
        if isinstance(item, dict):
            for key in keys:
                found.extend(urls(item.get(key)))
        found = list(dict.fromkeys(found or urls(item)))
        if found:
            results.append(found)
    return results


def _variants(img):
    """Variasi gambar untuk screenshot QR yang sulit dibaca (dibuat satu per satu)."""
    rgb = img.convert("RGB")
    yield ImageOps.expand(rgb, border=20, fill=(255, 255, 255))
    gray = ImageOps.grayscale(rgb)
    w, h = gray.size
    if max(w, h) < 1600:
        gray = gray.resize((w * 2, h * 2), Image.Resampling.LANCZOS)
    contrast = ImageOps.autocontrast(gray)
    yield ImageOps.expand(contrast, border=24, fill=255)
    gw, gh = contrast.size
    yield contrast.crop((int(gw * 0.08), int(gh * 0.12), int(gw * 0.92), int(gh * 0.88)))
    for threshold in (140, 185):
        yield contrast.point(lambda p, t=threshold: 255 if p > t else 0)


def decode_qr_texts(image_bytes):
    """Baca semua teks QR di gambar (link grup WA, QRIS, teks apa saja)."""
    found = []
    for variant in _variants(Image.open(io.BytesIO(image_bytes))):
        for result in zxingcpp.read_barcodes(variant):
            text = (result.text or "").strip()
            if text and text not in found:
                found.append(text)
        if any(extract_wa_links(t) for t in found):
            break
    return found


def scan_image(urls):
    """Kembalikan (daftar teks QR, pesan_error)."""
    error = "gagal mengunduh gambar"
    for url in urls:
        try:
            with requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, stream=True) as r:
                r.raise_for_status()
                content = r.raw.read(MAX_IMAGE_BYTES + 1, decode_content=True)
            if len(content) > MAX_IMAGE_BYTES:
                error = "gambar terlalu besar"
                continue
            return decode_qr_texts(content), ""
        except Exception as e:  # gambar rusak / jaringan: coba URL berikutnya
            error = str(e)
    return [], error


def _process(comment, results, seen, warnings, use_qr, video_id="", keyword="", qr_images=None):
    cid = str(comment.get("cid") or "")
    if not cid:
        return
    ts = comment.get("create_time")
    user = comment.get("user") or {}
    text = comment.get("text") or ""
    base = {
        "cid": cid,
        "video_id": video_id,
        "keyword": keyword,
        "waktu": datetime.fromtimestamp(ts, WIB).strftime("%Y-%m-%d %H:%M:%S") if ts else "",
        "username": user.get("unique_id") or user.get("nickname") or "unknown",
        "komentar_asli": " ".join(text.split()),
    }

    def add(link, source, image="", qr_text=""):
        if link not in seen:
            seen.add(link)
            row = {**base, "sumber": source, "link_wa": link}
            if image:
                row["qr_gambar"] = image
            if qr_text:
                row["qr_teks"] = qr_text
            results.append(row)

    for link in extract_wa_links(text):
        add(link, "TEKS")
    if use_qr:
        for urls in image_candidates(comment):
            texts, error = scan_image(urls)
            if error:
                warnings.append(f"QR cid={cid}: {error}")
            if texts and qr_images is not None:
                qr_images.append({
                    "video_id": video_id,
                    "cid": cid,
                    "waktu": base["waktu"],
                    "username": base["username"],
                    "komentar_asli": base["komentar_asli"],
                    "gambar": urls[0],
                    "teks_qr": texts,
                })
            for t in texts:
                for link in extract_wa_links(t):
                    add(link, "QR", urls[0], t[:200])
    for reply in comment.get("reply_comment") or []:
        _process(reply, results, seen, warnings, use_qr, video_id, keyword, qr_images)


# ---------------------------------------------------------------------------
# Pencarian video lewat kata kunci
# ---------------------------------------------------------------------------

def _search_params(session, keyword, offset, count):
    """Parameter lengkap web search TikTok (sama seperti yang dikirim browser)."""
    params = {
        "aid": "1988",
        "keyword": keyword,
        "offset": str(offset),
        "count": str(count),
        "app_language": "id-ID",
        "app_name": "tiktok_web",
        "browser_language": "id-ID",
        "browser_name": "Mozilla",
        "browser_online": "true",
        "browser_platform": "Win32",
        "browser_version": "5.0 (Windows)",
        "channel": "tiktok_web",
        "cookie_enabled": "true",
        "device_platform": "web_pc",
        "focus_state": "true",
        "from_page": "search",
        "history_len": "1",
        "is_fullscreen": "false",
        "is_page_visible": "true",
        "language": "id",
        "os": "windows",
        "priority_region": "ID",
        "referer": "",
        "region": "ID",
        "screen_height": "1080",
        "screen_width": "1920",
        "tz_name": "Asia/Jakarta",
        "search_source": "normal_search",
        "query_type": "general",
    }
    for cookie in session.cookies:
        if cookie.name == "msToken" and cookie.value:
            params["msToken"] = cookie.value
            break
    return params


def _extract_search_videos(items):
    """Ambil data video dari daftar hasil pencarian (format web maupun mobile)."""
    videos, seen = [], set()
    for entry in items or []:
        obj = entry
        if isinstance(entry, dict) and isinstance(entry.get("item"), dict):
            obj = entry["item"]  # search/general/full: {"type": 1, "item": {...}}
        if not isinstance(obj, dict):
            continue
        vid = str(obj.get("aweme_id") or obj.get("id") or "")
        if not re.fullmatch(r"\d{15,22}", vid) or vid in seen:
            continue
        seen.add(vid)
        author = obj.get("author") or {}
        stats = obj.get("stats") or obj.get("statistics") or {}
        video = obj.get("video") or {}
        cover = ""
        for key in ("cover", "origin_cover", "dynamic_cover"):
            value = video.get(key)
            if isinstance(value, dict) and value.get("url_list"):
                cover = value["url_list"][0]
                break
            if isinstance(value, str) and value:
                cover = value
                break
        try:
            comment_count = int(stats.get("comment_count") or obj.get("comment_count") or 0)
        except (TypeError, ValueError):
            comment_count = 0
        videos.append({
            "video_id": vid,
            "url": f"https://www.tiktok.com/@{author.get('unique_id') or '_'}/video/{vid}",
            "desc": " ".join((obj.get("desc") or "").split())[:200],
            "author": author.get("unique_id") or author.get("nickname") or "",
            "cover": cover,
            "comment_count": comment_count,
        })
    return videos


def _mobile_search(session, keyword, offset):
    """Cadangan: endpoint pencarian aplikasi Android."""
    mobile = requests.Session()
    mobile.proxies = dict(session.proxies or {})
    mobile.trust_env = session.trust_env
    mobile.headers.update({"User-Agent": MOBILE_USER_AGENT, "Accept-Language": LANG, "Accept": "application/json"})
    params = {
        "keyword": keyword,
        "offset": str(offset),
        "count": "20",
        "search_source": "normal_search",
        "query_type": "general",
        "aid": "1180",
        "app_language": "id",
        "region": "ID",
        "language": "id",
        "device_platform": "android",
        "os_version": "10",
        "os_api": "29",
        "device_type": "Pixel 4",
        "device_brand": "google",
        "channel": "googleplay",
        "resolution": "1080*1920",
        "dpi": "420",
        "timezone_offset": "25200",
    }
    data = api_get_json(mobile, MOBILE_SEARCH_URL, params, "")
    videos = _extract_search_videos(data.get("aweme_list") or [])
    has_more = bool(data.get("has_more"))
    return {
        "videos": videos,
        "has_more": has_more,
        "next_offset": offset + 20 if has_more else None,
        "cursor": data.get("cursor"),
        "search_id": "",
        "source": "mobile",
    }


def _html_search(session, keyword, offset, count):
    """Cadangan terakhir: baca id video langsung dari halaman pencarian."""
    url = "https://www.tiktok.com/search/video?q=" + quote(keyword)
    if offset:
        url += f"&offset={offset}"
    resp = session.get(url, timeout=TIMEOUT, headers={"Accept": "text/html,*/*;q=0.8"})
    if resp.status_code != 200:
        raise TikTokError(f"HTTP {resp.status_code}")
    ids = list(dict.fromkeys(re.findall(r"/(?:video|photo)/(\d{15,22})", resp.text)))
    videos = [{
        "video_id": vid,
        "url": f"https://www.tiktok.com/@_/video/{vid}",
        "desc": "",
        "author": "",
        "cover": "",
        "comment_count": -1,
    } for vid in ids]
    return {
        "videos": videos,
        "has_more": bool(videos),
        "next_offset": offset + count if videos else None,
        "cursor": None,
        "search_id": "",
        "source": "html",
    }


def search_page(session, keyword, offset=0, count=SEARCH_COUNT, search_id=""):
    """Satu halaman pencarian video TikTok.

    Hasil: {"videos": [...], "has_more": bool, "next_offset": int|None,
            "cursor": ..., "search_id": str, "source": str}
    """
    referer = "https://www.tiktok.com/search/video?q=" + quote(keyword)
    errors = []

    for endpoint in SEARCH_ENDPOINTS:
        params = _search_params(session, keyword, offset, count)
        if search_id:
            params["search_id"] = search_id
        try:
            data = api_get_json(session, endpoint, params, referer)
        except TikTokError as e:
            errors.append(f"{endpoint.split('/')[-3]}: {_short(e)}")
            continue
        videos = _extract_search_videos(data.get("data") or data.get("aweme_list") or [])
        has_more = bool(data.get("has_more") or data.get("hasMore"))
        cursor = data.get("cursor")
        extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
        sid = data.get("search_id") or extra.get("search_id") or search_id or ""
        next_offset = None
        if has_more:
            try:
                next_offset = int(cursor) if cursor and int(cursor) > offset else offset + count
            except (TypeError, ValueError):
                next_offset = offset + count
        return {
            "videos": videos,
            "has_more": has_more,
            "next_offset": next_offset,
            "cursor": cursor,
            "search_id": sid,
            "source": endpoint,
        }

    try:
        return _mobile_search(session, keyword, offset)
    except (TikTokError, requests.RequestException) as e:
        errors.append(f"mobile: {_short(e)}")

    try:
        return _html_search(session, keyword, offset, count)
    except (TikTokError, requests.RequestException) as e:
        errors.append(f"html: {_short(e)}")

    raise TikTokError("pencarian gagal | " + " | ".join(errors))


# ---------------------------------------------------------------------------
# Scan komentar
# ---------------------------------------------------------------------------

def _scan_replies(session, video_id, referer, cid, results, seen, warnings, use_qr, deadline,
                  keyword="", qr_images=None):
    cursor = 0
    for _ in range(MAX_REPLY_PAGES):
        if time.monotonic() > deadline:
            warnings.append(f"Balasan cid={cid} belum lengkap (batas waktu)")
            return False
        try:
            data = api_get_json(
                session,
                "https://www.tiktok.com/api/comment/list/reply/",
                {"aid": "1988", "item_id": video_id, "comment_id": cid, "count": 20,
                 "cursor": cursor, "app_language": "id-ID", "region": "ID"},
                referer,
            )
        except TikTokError as e:
            warnings.append(f"Balasan cid={cid}: {_short(e)}")
            return True
        for reply in data.get("comments") or []:
            _process(reply, results, seen, warnings, use_qr, video_id, keyword, qr_images)
        if not data.get("has_more"):
            return True
        cursor = data.get("cursor", cursor + 20)
    return True


def _scan_comments(session, video_id, video_url, cursor, offset, pages, replies, use_qr,
                   results, seen, warnings, deadline, keyword="", qr_images=None):
    """Scan komentar satu video. Return (complete, cursor, offset)."""
    pages_done = 0
    while pages_done < pages:
        if (pages_done or offset) and time.monotonic() > deadline:
            return False, cursor, offset
        try:
            data = api_get_json(
                session,
                "https://www.tiktok.com/api/comment/list/",
                {"aid": "1988", "aweme_id": video_id, "count": 20, "cursor": cursor,
                 "app_language": "id-ID", "region": "ID"},
                video_url,
            )
        except TikTokError as e:
            warnings.append(f"Komentar video {video_id} gagal: {_short(e)}")
            return True, 0, 0
        if pages_done:
            time.sleep(0.4)
        comments = data.get("comments") or []
        for index in range(offset, len(comments)):
            if time.monotonic() > deadline:
                return False, cursor, index
            comment = comments[index]
            _process(comment, results, seen, warnings, use_qr, video_id, keyword, qr_images)
            if replies and int(comment.get("reply_comment_total") or 0) > 0:
                complete = _scan_replies(
                    session, video_id, video_url, str(comment.get("cid")),
                    results, seen, warnings, use_qr, deadline, keyword, qr_images,
                )
                if not complete and time.monotonic() > deadline:
                    return False, cursor, index + 1
        offset = 0
        pages_done += 1
        has_more = bool(data.get("has_more")) and bool(comments)
        cursor = data.get("cursor", cursor + len(comments))
        if not has_more:
            return True, 0, 0
    return True, 0, 0


def _response(video_id, results, warnings, cursor, offset, has_more, timed_out,
              qr_images=None, keyword=""):
    return {
        "video_id": video_id,
        "keyword": keyword,
        "total": len(results),
        "links": [r["link_wa"] for r in results],
        "results": results,
        "qr_images": qr_images or [],
        "has_more": has_more,
        "next": {"cursor": cursor, "offset": offset} if has_more else None,
        "timed_out": timed_out,
        "warnings": warnings,
    }


def scan(url_or_id, cursor=0, offset=0, pages=2, replies=False, use_qr=True, budget=45):
    """Scan beberapa halaman komentar SATU video. Berhenti sebelum batas waktu dan beri posisi lanjutan."""
    start = time.monotonic()
    deadline = start + budget

    def fetch(session, video_id, video_url, page_cursor):
        return api_get_json(
            session,
            "https://www.tiktok.com/api/comment/list/",
            {"aid": "1988", "aweme_id": video_id, "count": 20, "cursor": page_cursor,
             "app_language": "id-ID", "region": "ID"},
            video_url,
        )

    # Coba beberapa proxy acak, terakhir koneksi langsung
    proxies = load_proxies()
    attempts = pick_proxies(proxies) + [None]
    errors = []
    for proxy in attempts:
        if proxy and errors and time.monotonic() - start > budget / 2:
            continue  # waktu menipis, langsung ke percobaan terakhir
        session = new_session(proxy)
        try:
            video_id, video_url = resolve_video(session, url_or_id)
            warmup(session, video_url)
            data = fetch(session, video_id, video_url, cursor)
            _good_proxy["url"] = proxy
            break
        except (TikTokError, requests.RequestException) as e:
            if proxy:
                _bad_proxies[proxy] = time.monotonic()
            errors.append(f"{proxy_label(proxy)}: {_short(e)}")
    else:
        raise TikTokError("semua percobaan gagal | " + " | ".join(errors))

    results, seen, warnings = [], set(), [f"Gagal lewat {e}" for e in errors]
    qr_images = []
    has_more, pages_done, processed = True, 0, 0

    while has_more and pages_done < pages:
        if pages_done:
            time.sleep(0.5)
            for retry in range(PROXY_TRIES):
                try:
                    data = fetch(session, video_id, video_url, cursor)
                    break
                except TikTokError as e:
                    failure = _short(e)
                    proxy = random.choice(proxies) if proxies and retry < PROXY_TRIES - 2 else None
                    session = new_session(proxy)
                    try:
                        warmup(session, video_url)
                    except requests.RequestException:
                        pass
            else:
                warnings.append(f"Berhenti di cursor={cursor}: {failure}")
                break

        comments = data.get("comments") or []
        for index in range(offset, len(comments)):
            # minimal satu komentar diproses per request supaya posisi selalu maju
            if processed and time.monotonic() > deadline:
                return {**_response(video_id, results, warnings, cursor, index, True, True, qr_images),
                        "proxy": proxy_label(proxy)}
            comment = comments[index]
            _process(comment, results, seen, warnings, use_qr, video_id, "", qr_images)
            processed += 1

            if replies and int(comment.get("reply_comment_total") or 0) > 0:
                complete = _scan_replies(session, video_id, video_url, str(comment.get("cid")),
                                         results, seen, warnings, use_qr, deadline, "", qr_images)
                if not complete and processed > 1:
                    return {**_response(video_id, results, warnings, cursor, index, True, True, qr_images),
                            "proxy": proxy_label(proxy)}

        offset = 0
        pages_done += 1
        has_more = bool(data.get("has_more")) and bool(comments)
        cursor = data.get("cursor", cursor + len(comments))
        if time.monotonic() > deadline:
            break

    return {**_response(video_id, results, warnings, cursor, 0, has_more, False, qr_images),
            "proxy": proxy_label(proxy)}


def scan_keyword(keyword, search_offset=0, video_index=0, video_id="", cursor=0, offset=0,
                 pages=1000, replies=True, use_qr=True, budget=260, max_videos=0):
    """Cari video TikTok lewat kata kunci lalu scan komentarnya sampai waktu habis.

    Mengembalikan posisi lanjutan di ``next`` supaya pemanggilan berikutnya tinggal
    mengirim ulang nilai ``next`` (search_offset, video_index, video_id, cursor, offset).
    """
    keyword = " ".join(str(keyword).split())
    if not keyword:
        raise ValueError("Kata kunci tidak boleh kosong")
    start = time.monotonic()
    deadline = start + budget

    proxies = load_proxies()
    attempts = pick_proxies(proxies) + [None]
    errors = []
    session = proxy = None
    prefetched = None
    for candidate in attempts:
        if candidate and errors and time.monotonic() - start > budget / 2:
            continue
        current = new_session(candidate)
        try:
            warmup_search(current, keyword)
            if video_id:
                api_get_json(
                    current,
                    "https://www.tiktok.com/api/comment/list/",
                    {"aid": "1988", "aweme_id": video_id, "count": 1, "cursor": "0",
                     "app_language": "id-ID", "region": "ID"},
                    f"https://www.tiktok.com/@_/video/{video_id}",
                )
            else:
                prefetched = search_page(current, keyword, search_offset)
            session, proxy = current, candidate
            _good_proxy["url"] = candidate
            break
        except (TikTokError, requests.RequestException) as e:
            if candidate:
                _bad_proxies[candidate] = time.monotonic()
            errors.append(f"{proxy_label(candidate)}: {_short(e)}")
    else:
        raise TikTokError("semua percobaan gagal | " + " | ".join(errors))

    results, seen, warnings, qr_images = [], set(), [f"Gagal lewat {e}" for e in errors], []
    seen_videos = set()
    scanned = []

    sp_offset = search_offset          # offset halaman pencarian yang sedang dipakai
    sp_videos = []
    sp_next_offset = None
    page_loaded = False
    # kalau lanjut video yang belum selesai, halaman dicari ulang lalu lanjut ke video SESUDAHNYA
    start_index = video_index + 1 if video_id else video_index
    sp_idx = start_index
    exhausted = False

    active = None
    active_cursor, active_offset = cursor, offset
    if video_id:
        active = {"video_id": video_id, "url": f"https://www.tiktok.com/@_/video/{video_id}",
                  "author": "", "desc": "", "comment_count": -1}
        seen_videos.add(video_id)

    while True:
        if time.monotonic() > deadline:
            break
        if active is None:
            if sp_idx >= len(sp_videos):
                if page_loaded and sp_next_offset is None:
                    exhausted = True
                    break
                if prefetched is not None:
                    page, prefetched = prefetched, None
                else:
                    if page_loaded and sp_next_offset is not None:
                        sp_offset = sp_next_offset
                    try:
                        page = search_page(session, keyword, sp_offset)
                    except TikTokError as e:
                        warnings.append(f"Pencarian offset={sp_offset}: {_short(e)}")
                        break
                page_loaded = True
                sp_videos = page.get("videos") or []
                sp_next_offset = page.get("next_offset") if page.get("has_more") else None
                sp_idx = start_index
                start_index = 0
                if sp_idx >= len(sp_videos):
                    if sp_next_offset is None:
                        exhausted = True
                        break
                    sp_offset = sp_next_offset
                    page_loaded = False
                    continue
            video = sp_videos[sp_idx]
            sp_idx += 1
            if video["video_id"] in seen_videos:
                continue
            seen_videos.add(video["video_id"])
            if video.get("comment_count") == 0:
                continue  # tidak ada komentar, tidak mungkin ada link
            active = video
            active_cursor, active_offset = 0, 0

        before = len(results)
        complete, active_cursor, active_offset = _scan_comments(
            session,
            active["video_id"],
            active.get("url") or f"https://www.tiktok.com/@_/video/{active['video_id']}",
            active_cursor,
            active_offset,
            pages,
            replies,
            use_qr,
            results,
            seen,
            warnings,
            deadline,
            keyword,
            qr_images,
        )
        if complete:
            scanned.append({
                "video_id": active["video_id"],
                "url": active.get("url") or "",
                "author": active.get("author") or "",
                "desc": active.get("desc") or "",
                "komentar": active.get("comment_count", -1),
                "link_baru": len(results) - before,
            })
            active = None
            if max_videos and len(scanned) >= max_videos:
                break
        else:
            break  # kena batas waktu, posisi disimpan di next

    if active is not None:
        nxt = {
            "keyword": keyword,
            "search_offset": sp_offset,
            "video_index": max(sp_idx - 1, 0),
            "video_id": active["video_id"],
            "cursor": active_cursor,
            "offset": active_offset,
        }
        has_more = True
    elif exhausted:
        nxt, has_more = None, False
    else:
        nxt = {
            "keyword": keyword,
            "search_offset": sp_offset,
            "video_index": sp_idx,
            "video_id": "",
            "cursor": 0,
            "offset": 0,
        }
        has_more = True

    return {
        "keyword": keyword,
        "total": len(results),
        "links": [r["link_wa"] for r in results],
        "results": results,
        "qr_images": qr_images,
        "videos": scanned,
        "has_more": has_more,
        "next": nxt if has_more else None,
        "timed_out": bool(has_more),
        "warnings": warnings,
        "proxy": proxy_label(proxy),
    }
