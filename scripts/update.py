#!/usr/bin/env python3
"""
Piosenka Tygodnia — Skrypt aktualizacji bazy utworów z playlisty Spotify.

Użycie:
  python3 ./scripts/update.py        # Pobiera nowe utwory, okładki i zapisuje do ./update/update.json
  python3 ./scripts/update.py --run  # Wdraża utwory z update.json do js/data.js oraz aktualizuje stronę
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Set, Tuple

try:
    from PIL import Image
except ImportError:
    Image = None

# Ścieżki bazowe
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(SCRIPT_DIR)
COVERS_DIR = os.path.join(BASE_DIR, "assets", "covers")
DATA_JS_PATH = os.path.join(BASE_DIR, "js", "data.js")
INDEX_HTML_PATH = os.path.join(BASE_DIR, "index.html")
UPDATE_DIR = os.path.join(BASE_DIR, "update")
UPDATE_JSON_PATH = os.path.join(UPDATE_DIR, "update.json")
UPDATE_JS_PATH = os.path.join(UPDATE_DIR, "update.js")

PLAYLIST_ID = "0FrlCdqFAI5kqSDjKh1oJ5"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
TARGET_MIN_SIDE = 200
JPEG_QUALITY = 85

# Import mapy gatunków i funkcji pomocniczych z build_data.py
try:
    sys.path.insert(0, SCRIPT_DIR)
    from build_data import ARTIST_GENRE_MAP as IMPORTED_GENRE_MAP
except Exception:
    IMPORTED_GENRE_MAP = {}

ARTIST_GENRE_MAP = IMPORTED_GENRE_MAP


def normalize_str(s: str) -> str:
    """Normalizuje ciąg znaków do celów porównawczych (brak polskich znaków, małe litery)."""
    if not s:
        return ""
    pl_map = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ")
    s = s.translate(pl_map)
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s.lower().strip()


def slugify(artist: str, album: str) -> str:
    """Generuje unikalny slug dla pliku okładki (zgodny z build_data.py)."""
    raw = f"{artist}-{album}".lower()
    pl_map = str.maketrans("ąćęłńóśźż", "acelnoszz")
    raw = raw.translate(pl_map)
    raw = unicodedata.normalize("NFD", raw)
    raw = "".join(ch for ch in raw if unicodedata.category(ch) != "Mn")
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    h = hashlib.md5(f"{artist}|{album}".encode("utf-8")).hexdigest()[:8]
    return f"{slug[:55]}-{h}"


def download_and_optimize_image(url: str, dest: str) -> bool:
    """Pobiera i optymalizuje okładkę do formatu JPEG (min. 200px, LANCZOS, jakość 85%)."""
    if os.path.exists(dest) and os.path.getsize(dest) > 1500:
        return True
    if not url:
        return False
    try:
        subprocess.run(
            ["curl", "-sL", "-A", USER_AGENT, "-o", dest, url],
            check=True,
            timeout=20,
        )
        if not os.path.exists(dest) or os.path.getsize(dest) <= 500:
            return False

        if Image is not None:
            with Image.open(dest) as img:
                w, h = img.size
                if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (25, 28, 36))
                    bg.paste(rgba, mask=rgba.split()[3])
                    img = bg
                elif img.mode != "RGB":
                    img = img.convert("RGB")

                short_side = min(w, h)
                if short_side > TARGET_MIN_SIDE:
                    scale = TARGET_MIN_SIDE / float(short_side)
                    new_w = max(TARGET_MIN_SIDE, int(round(w * scale)))
                    new_h = max(TARGET_MIN_SIDE, int(round(h * scale)))
                    img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

                tmp_path = dest + ".tmp.jpg"
                img.save(tmp_path, format="JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
            os.replace(tmp_path, dest)
        return True
    except Exception as e:
        print(f"  [!] Błąd pobierania okładki ({url} -> {dest}): {e}")
        return False


def load_existing_tracks() -> List[Dict]:
    """Wczytuje listę utworów z pliku js/data.js."""
    if not os.path.exists(DATA_JS_PATH):
        raise FileNotFoundError(f"Nie znaleziono pliku bazy: {DATA_JS_PATH}")
    with open(DATA_JS_PATH, "r", encoding="utf-8") as f:
        content = f.read()

    m = re.search(r"window\.PIOSENKA_DATA\s*=\s*(\[[\s\S]*?\])\s*;\s*$", content)
    if not m:
        raise ValueError(f"Nie udało się sparsować window.PIOSENKA_DATA w {DATA_JS_PATH}")
    return json.loads(m.group(1))


def save_tracks_to_data_js(tracks: List[Dict]) -> None:
    """Zapisuje zaktualizowaną listę utworów do pliku js/data.js."""
    header = (
        f"// Piosenka Tygodnia — Spotify playlist dataset "
        f"({len(tracks)} tracks, covers, genres, durations)\n"
    )
    data_json = json.dumps(tracks, ensure_ascii=False, indent=2)
    with open(DATA_JS_PATH, "w", encoding="utf-8") as f:
        f.write(f"{header}window.PIOSENKA_DATA = {data_json};\n")


def update_index_html(total_tracks: int, max_order: int) -> None:
    """Aktualizuje statyczne liczniki w index.html."""
    if not os.path.exists(INDEX_HTML_PATH):
        return

    with open(INDEX_HTML_PATH, "r", encoding="utf-8") as f:
        html = f.read()

    # Aktualizacja opisu meta
    html = re.sub(
        r'(content="Piosenka Tygodnia — katalog i statystyki wspólnej playlisty muzycznej \()\d+(\s+utwor[a-ząćęłńóśźż]*\))',
        rf"\g<1>{total_tracks} utworów)",
        html,
    )
    html = re.sub(
        r'(content="Katalog i statystyki playlisty Piosenka Tygodnia — )\d+(\s+utwor[a-ząćęłńóśźż]*,)',
        rf"\g<1>{total_tracks} utworów,",
        html,
    )

    # Aktualizacja przycisków sortowania
    html = re.sub(
        r'title="Od ostatnio dodanych \(#\d+ → #1\)"',
        f'title="Od ostatnio dodanych (#{max_order} → #1)"',
        html,
    )
    html = re.sub(
        r'↓ Od najnowszych \(#\d+ → #1\)',
        f"↓ Od najnowszych (#{max_order} → #1)",
        html,
    )
    html = re.sub(
        r'title="Od początku playlisty \(#1 → #\d+\)"',
        f'title="Od początku playlisty (#1 → #{max_order})"',
        html,
    )
    html = re.sub(
        r'↑ Od pierwszego \(#1 → #\d+\)',
        f"↑ Od pierwszego (#1 → #{max_order})",
        html,
    )

    with open(INDEX_HTML_PATH, "w", encoding="utf-8") as f:
        f.write(html)


def fetch_live_spotify_playlist() -> List[Dict]:
    """Pobiera aktualną playlistę na żywo z endpointu Spotify GraphQL/Pathfinder."""
    embed_url = f"https://open.spotify.com/embed/playlist/{PLAYLIST_ID}"
    req = urllib.request.Request(embed_url, headers={"User-Agent": USER_AGENT})
    try:
        html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="replace")
    except Exception as e:
        raise RuntimeError(f"Błąd łączenia ze Spotify Embed ({embed_url}): {e}")

    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html)
    if not m:
        raise RuntimeError("Nie znaleziono danych sesji (__NEXT_DATA__) na stronie Spotify.")

    data = json.loads(m.group(1))
    token = data["props"]["pageProps"]["state"]["settings"]["session"]["accessToken"]

    items = []
    print("Łączenie ze Spotify API i pobieranie utworów...")
    for offset in range(0, 5000, 100):
        payload = json.dumps({
            "variables": {
                "uri": f"spotify:playlist:{PLAYLIST_ID}",
                "offset": offset,
                "limit": 100,
                "enableWatchFeedEntrypoint": False,
            },
            "operationName": "fetchPlaylist",
            "extensions": {
                "persistedQuery": {
                    "version": 1,
                    "sha256Hash": "21ea11a6ac75a5f3e01fd365d29c18e0a4a8b7dc09f89bbb5d73910190c6acaf",
                }
            },
        }).encode("utf-8")

        req_q = urllib.request.Request(
            "https://api-partner.spotify.com/pathfinder/v2/query",
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json;charset=UTF-8",
                "User-Agent": USER_AGENT,
            },
        )

        try:
            resp = json.loads(urllib.request.urlopen(req_q, timeout=15).read().decode("utf-8"))
        except Exception as e:
            raise RuntimeError(f"Błąd zapytania do Spotify Pathfinder API (offset={offset}): {e}")

        content = resp.get("data", {}).get("playlistV2", {}).get("content", {})
        batch = content.get("items", [])
        if not batch:
            break
        items.extend(batch)
        total_count = content.get("totalCount", 0)
        print(f"  Pobrano {len(items)} / {total_count} utworów...")
        if len(items) >= total_count:
            break

    return items


def format_duration(seconds: int) -> str:
    """Formatuje sekundy do postaci mm:ss."""
    m = seconds // 60
    s = seconds % 60
    return f"{m}:{s:02d}"


def extract_track_id(url_or_uri: str) -> str:
    """Wyciąga czyste ID utworu ze Spotify URL lub URI."""
    if not url_or_uri:
        return ""
    clean = url_or_uri.split("?")[0].rstrip("/")
    return clean.split("/")[-1].split(":")[-1]


def build_existing_indexes(existing_tracks: List[Dict]) -> Tuple[Set[str], Set[Tuple[str, str]]]:
    """Buduje zbiory identyfikatorów i kluczy dla istniejących utworów."""
    ids: Set[str] = set()
    artist_title_keys: Set[Tuple[str, str]] = set()

    for t in existing_tracks:
        tid = extract_track_id(t.get("spotifyUrl", ""))
        if tid:
            ids.add(tid)
        artist = normalize_str(t.get("primaryArtist", "") or t.get("artist", ""))
        title = normalize_str(t.get("title", ""))
        if artist and title:
            artist_title_keys.add((artist, title))

    return ids, artist_title_keys


def run_inspect() -> None:
    """Tryb domyślny: pobiera nowe utwory, okładki, zapisuje do update.json i wyświetla podsumowanie."""
    os.makedirs(COVERS_DIR, exist_ok=True)
    os.makedirs(UPDATE_DIR, exist_ok=True)

    print("=" * 80)
    print("PIOSENKA TYGODNIA — SPRAWDZANIE NOWYCH UTWORÓW W PLAYLIŚCIE SPOTIFY")
    print("=" * 80)

    # 1. Wczytanie obecnej bazy
    existing_tracks = load_existing_tracks()
    existing_ids, existing_keys = build_existing_indexes(existing_tracks)
    max_order = max([t.get("order", 0) for t in existing_tracks] or [0])
    print(f"Obecny stan bazy: {len(existing_tracks)} utworów (najwyższy numer: #{max_order}).")

    # 2. Pobranie playlisty ze Spotify
    playlist_items = fetch_live_spotify_playlist()
    print(f"Liczba utworów w playliście Spotify: {len(playlist_items)}.")

    # 3. Wykrycie nowych utworów z zachowaniem kolejności
    new_items = []
    for item in playlist_items:
        it = item.get("itemV2", {}).get("data", {})
        track_uri = it.get("uri", "")
        track_id = extract_track_id(track_uri)

        artist_items = it.get("artists", {}).get("items", [])
        artists_list = [a["profile"]["name"] for a in artist_items if a.get("profile", {}).get("name")]
        primary_artist = artists_list[0] if artists_list else "Nieznany wykonawca"
        title = it.get("name", "").strip()

        # Sprawdzenie czy utwór już jest w bazie
        if track_id and track_id in existing_ids:
            continue
        norm_key = (normalize_str(primary_artist), normalize_str(title))
        if norm_key in existing_keys:
            continue

        new_items.append(item)

    if not new_items:
        print("\nBrak nowych utworów. Twoja baza danych jest w 100% aktualna!")
        return

    print(f"\nZnaleziono {len(new_items)} nowych utworów do dodania!")

    # 4. Przetworzenie nowych utworów i pobranie okładek
    new_tracks = []
    download_tasks = {}

    for idx, item in enumerate(new_items):
        order_num = max_order + idx + 1
        it = item.get("itemV2", {}).get("data", {})

        artist_items = it.get("artists", {}).get("items", [])
        artists_list = [a["profile"]["name"] for a in artist_items if a.get("profile", {}).get("name")]
        primary_artist = artists_list[0] if artists_list else "Nieznany wykonawca"
        artist_display = ", ".join(artists_list) if artists_list else primary_artist

        title = it.get("name", "").strip()
        album_obj = it.get("albumOfTrack", {}) or {}
        album_name = album_obj.get("name", "").strip()

        iso_date = (album_obj.get("date") or {}).get("isoString") or ""
        release_year = iso_date[:4] if len(iso_date) >= 4 else ""

        dur_ms = (it.get("trackDuration") or {}).get("totalMilliseconds") or 0
        dur_sec = int(round(dur_ms / 1000.0))

        added_at = (item.get("addedAt") or {}).get("isoString") or ""
        added_date = added_at[:10] if len(added_at) >= 10 else ""

        track_uri = it.get("uri", "")
        track_id = extract_track_id(track_uri)
        spotify_url = f"https://open.spotify.com/track/{track_id}" if track_id else ""

        # Wybór okładki (preferowane ~300px)
        sources = (album_obj.get("coverArt") or {}).get("sources") or []
        cover_url = ""
        for s in sources:
            if s.get("width") == 300:
                cover_url = s.get("url")
                break
        if not cover_url and sources:
            cover_url = sources[0].get("url", "")

        slug = slugify(primary_artist, album_name or title)
        rel_cover = f"assets/covers/{slug}.jpg"
        full_cover = os.path.join(BASE_DIR, rel_cover)
        if cover_url:
            download_tasks[full_cover] = (cover_url, rel_cover)

        genre = ARTIST_GENRE_MAP.get(primary_artist, "Rock")

        new_tracks.append({
            "order": order_num,
            "artist": artist_display,
            "primaryArtist": primary_artist,
            "artists": artists_list,
            "title": title,
            "album": album_name,
            "releaseYear": release_year,
            "durationSeconds": dur_sec,
            "durationMs": dur_ms,
            "genre": genre,
            "cover": rel_cover,
            "addedDate": added_date,
            "spotifyUrl": spotify_url,
        })

    # Pobieranie okładek
    if download_tasks:
        print(f"\nPobieranie i optymalizowanie okładek ({len(download_tasks)} plików)...")
        with ThreadPoolExecutor(max_workers=8) as ex:
            futures = {
                ex.submit(download_and_optimize_image, url, dest): dest
                for dest, (url, _) in download_tasks.items()
            }
            for fut in as_completed(futures):
                fut.result()

    # Zapis do update.json (oraz opcjonalnie update.js jako fallback)
    with open(UPDATE_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(new_tracks, f, ensure_ascii=False, indent=2)

    # 5. Wyświetlenie informacji na ekranie
    separator_len = 110
    print("\n" + "=" * separator_len)
    print("NOWE UTWORY GOTOWE DO DODANIA:")
    print("=" * separator_len)
    header = (
        f"{'NR':<6} | {'WYKONAWCA':<22} | {'TYTUŁ':<24} | "
        f"{'ALBUM':<24} | {'ROK':<5} | {'GATUNEK':<16} | {'CZAS'}"
    )
    print(header)
    print("-" * separator_len)
    for t in new_tracks:
        order_str = f"#{t['order']}"
        art = t['artist'][:22]
        tit = t['title'][:24]
        alb = (t.get('album') or '-')[:24]
        yr = t['releaseYear'] or "----"
        gen = t['genre'][:16]
        dur = format_duration(t['durationSeconds'])
        print(
            f"{order_str:<6} | {art:<22} | {tit:<24} | "
            f"{alb:<24} | {yr:<5} | {gen:<16} | {dur}"
        )

    print("-" * separator_len)
    print(f"\n[OK] Zapisano {len(new_tracks)} utworów do: {os.path.relpath(UPDATE_JSON_PATH, BASE_DIR)}")
    print(f"[OK] Okładki pobrane do: {os.path.relpath(COVERS_DIR, BASE_DIR)}")
    print("\nJeśli wszystko się zgadza (możesz też zmodyfikować gatunek/dane w update.json),")
    print("uruchom poniższe polecenie, aby zaktualizować stronę:")
    print("\n    python3 ./scripts/update.py --run\n")


def run_apply() -> None:
    """Tryb wdrożenia (--run): czyta update.json, aktualizuje js/data.js i index.html."""
    print("=" * 80)
    print("PIOSENKA TYGODNIA — AKTUALIZACJA BAZY DANYCH (--run)")
    print("=" * 80)

    # Sprawdzenie obecności pliku update.json (lub update.js)
    target_file = None
    if os.path.exists(UPDATE_JSON_PATH):
        target_file = UPDATE_JSON_PATH
    elif os.path.exists(UPDATE_JS_PATH):
        target_file = UPDATE_JS_PATH

    if not target_file:
        print(f"[BŁĄD] Nie znaleziono pliku: {UPDATE_JSON_PATH}")
        print("Najpierw uruchom `python3 ./scripts/update.py` aby pobrać nowe utwory.")
        sys.exit(1)

    with open(target_file, "r", encoding="utf-8") as f:
        raw_text = f.read().strip()

    # Obsługa czystego JSON lub ewentualnego formatu JS
    if raw_text.startswith("window.") or "=" in raw_text[:50]:
        m = re.search(r"=\s*(\[[\s\S]*?\])\s*;?\s*$", raw_text)
        if m:
            raw_text = m.group(1)

    try:
        data_to_add = json.loads(raw_text)
    except json.JSONDecodeError as e:
        print(f"[BŁĄD] Nieprawidłowy format JSON w {target_file}: {e}")
        sys.exit(1)

    if isinstance(data_to_add, dict) and "tracks" in data_to_add:
        data_to_add = data_to_add["tracks"]

    if not isinstance(data_to_add, list) or len(data_to_add) == 0:
        print("[INFO] Plik aktualizacji jest pusty. Brak utworów do dodania.")
        return

    # Wczytanie obecnej bazy
    existing_tracks = load_existing_tracks()
    existing_ids, existing_keys = build_existing_indexes(existing_tracks)
    current_max_order = max([t.get("order", 0) for t in existing_tracks] or [0])

    # Weryfikacja i ponowne ponumerowanie, aby uniknąć przerw lub duplikatów
    verified_to_add = []
    skipped_count = 0

    for idx, t in enumerate(data_to_add):
        tid = extract_track_id(t.get("spotifyUrl", ""))
        artist = normalize_str(t.get("primaryArtist", "") or t.get("artist", ""))
        title = normalize_str(t.get("title", ""))

        if (tid and tid in existing_ids) or ((artist, title) in existing_keys):
            print(f"  [Pominięto duplikat]: {t.get('artist')} - {t.get('title')}")
            skipped_count += 1
            continue

        new_order = current_max_order + len(verified_to_add) + 1
        t["order"] = new_order
        verified_to_add.append(t)

        # Sprawdzenie czy okładka istnieje
        cover_rel = t.get("cover", "")
        if cover_rel:
            cover_full = os.path.join(BASE_DIR, cover_rel)
            if not os.path.exists(cover_full):
                print(f"  [Ostrzeżenie] Brak pliku okładki: {cover_rel}")

    if not verified_to_add:
        print("[INFO] Wszystkie utwory z pliku aktualizacji znajdują się już w bazie danych.")
        return

    # Dołączenie nowych utworów
    updated_dataset = existing_tracks + verified_to_add
    new_total = len(updated_dataset)
    new_max_order = current_max_order + len(verified_to_add)

    # Zapis do js/data.js
    save_tracks_to_data_js(updated_dataset)
    print(f"\n[OK] Zaktualizowano {os.path.relpath(DATA_JS_PATH, BASE_DIR)}")
    print(f"     Dodano: {len(verified_to_add)} utworów (od #{current_max_order + 1} do #{new_max_order})")
    print(f"     Łącznie w bazie: {new_total} utworów")

    # Aktualizacja index.html
    update_index_html(new_total, new_max_order)
    print(f"[OK] Zaktualizowano liczniki w {os.path.relpath(INDEX_HTML_PATH, BASE_DIR)}")

    # Czyszczenie update.json (zostawiamy pustą tablicę po wdrożeniu)
    with open(UPDATE_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump([], f, ensure_ascii=False, indent=2)

    print("\n" + "=" * 80)
    print("SUKCES! Baza danych i strona zostały zaktualizowane.")
    print("Możesz teraz otworzyć stronę w przeglądarce i sprawdzić nowe utwory!")
    print("=" * 80)


def main():
    parser = argparse.ArgumentParser(
        description="Aktualizacja bazy utworów z playlisty Spotify dla strony Piosenka Tygodnia."
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Wdraża nowe utwory z pliku update/update.json do bazy js/data.js i aktualizuje stronę.",
    )
    args = parser.parse_args()

    if args.run:
        run_apply()
    else:
        run_inspect()


if __name__ == "__main__":
    main()
