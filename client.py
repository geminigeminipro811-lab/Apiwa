"""Pengganti loop pantau script lama: cari video TikTok dari kata kunci lewat API, simpan ke CSV + TXT."""
import csv
import os
import time
from pathlib import Path

import requests

API_URL = os.environ.get("API_URL") or input("URL API (https://xxx.vercel.app): ").strip()
API_KEY = os.environ.get("API_KEY") or input("API key: ").strip()
FIELDS = ["cid", "video_id", "waktu", "username", "sumber", "link_wa", "status", "nama_grup", "komentar_asli"]
CSV_PATH, TXT_PATH = Path("wa_grup_tiktok.csv"), Path("wa_links.txt")
INTERVAL = 30


def load_seen():
    seen = set()
    if TXT_PATH.exists():
        seen.update(TXT_PATH.read_text(encoding="utf-8").split())
    return seen


def save(rows, seen):
    new = [r for r in rows if r.get("link_wa") and r["link_wa"] not in seen]
    if not new:
        return
    write_header = not CSV_PATH.exists() or CSV_PATH.stat().st_size == 0
    with CSV_PATH.open("a", newline="", encoding="utf-8-sig") as fc, TXT_PATH.open("a", encoding="utf-8") as ft:
        writer = csv.DictWriter(fc, fieldnames=FIELDS, extrasaction="ignore")
        if write_header:
            writer.writeheader()
        for r in new:
            seen.add(r["link_wa"])
            writer.writerow({k: r.get(k, "") for k in FIELDS})
            ft.write(r["link_wa"] + "\n")
            print(f"[{r.get('sumber', '?')}] @{r.get('username', '?')} -> {r['link_wa']}")


def request_page(keyword, replies, state, seen):
    params = {"keyword": keyword, "replies": replies}
    for key, value in (state or {}).items():
        if key == "keyword" or value in ("", None):
            continue
        params[key] = value
    resp = requests.get(
        API_URL.rstrip("/") + "/api/scan",
        params=params,
        headers={"X-API-Key": API_KEY},
        timeout=320,
    )
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
    if not data.get("ok"):
        raise RuntimeError(data.get("error"))
    save(data.get("results") or [], seen)
    for warning in data.get("warnings") or []:
        print(f"[WARN] {warning}")
    return data


def main():
    keyword = input("Kata kunci TikTok: ").strip()
    replies = 1 if input("Ikut scan balasan? (y/N): ").strip().lower() == "y" else 0
    seen = load_seen()
    try:
        while True:
            state = {}
            try:
                while True:
                    data = request_page(keyword, replies, state, seen)
                    state = data.get("next")
                    if not state:
                        break
                    print(f"[INFO] Total tersimpan: {len(seen)}. Lanjut posisi berikutnya...")
                print(f"[INFO] Selesai satu putaran. Total tersimpan: {len(seen)}. Cek lagi {INTERVAL} detik.")
            except (requests.RequestException, RuntimeError) as e:
                print(f"[ERROR] {e}")
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        print("\nSelesai.")


if __name__ == "__main__":
    main()
