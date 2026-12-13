#!/usr/bin/env python3
"""
Piosenka Tygodnia — Skrypt aktualizacji bazy utworów z playlisty Spotify.

Użycie:
  python3 ./scripts/update.py        # Pobiera nowe utwory, okładki i zapisuje do ./update/update.json
  python3 ./scripts/update.py --run  # Wdraża utwory z update.json do js/data.js oraz aktualizuje stronę
"""

import argparse
import json
import os
import re
import sys
import unicodedata
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Set, Tuple

# Wspólne helpery i mapa gatunków z build_data.py (jedno źródło prawdy dla
# nazw plików okładek i pobierania). Import jest celowo bez try/except:
# jeśli się nie powiedzie, skrypt ma się zatrzymać, a nie po cichu zgadywać gatunki.
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from build_data import (  # noqa: E402
    ARTIST_GENRE_MAP,
    PLAYLIST_ID,
    USER_AGENT,
    Image,
    download_and_optimize_image,
    slugify,
    write_text_atomic,
)

# Ścieżki bazowe
BASE_DIR = os.path.dirname(SCRIPT_DIR)
COVERS_DIR = os.path.join(BASE_DIR, "assets", "covers")
DATA_JS_PATH = os.path.join(BASE_DIR, "js", "data.js")
INDEX_HTML_PATH = os.path.join(BASE_DIR, "index.html")
UPDATE_DIR = os.path.join(BASE_DIR, "update")
UPDATE_JSON_PATH = os.path.join(UPDATE_DIR, "update.json")

DEFAULT_GENRE = "Rock"
TRACK_FIELDS = (
    "order", "artist", "primaryArtist", "artists", "title", "album", "releaseYear",
    "durationSeconds", "durationMs", "genre", "cover", "addedDate", "spotifyUrl",
)


def normalize_str(s: str) -> str:
    """Normalizuje ciąg znaków do celów porównawczych (brak polskich znaków, małe litery)."""
    if not s:
        return ""
    pl_map = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ")
    s = s.translate(pl_map)
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s.lower().strip()


def write_json(path: str, data) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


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
    """Zapisuje zaktualizowaną listę utworów do pliku js/data.js (atomowo)."""
    header = (
        f"// Piosenka Tygodnia — Spotify playlist dataset "
        f"({len(tracks)} tracks, covers, genres, durations)\n"
    )
    data_json = json.dumps(tracks, ensure_ascii=False, indent=2)
    write_text_atomic(DATA_JS_PATH, f"{header}window.PIOSENKA_DATA = {data_json};\n")


# (opis, wzorzec, zamiana) — każdy wzorzec musi coś trafić, inaczej ostrzegamy
def _index_html_replacements(total_tracks: int, max_order: int) -> List[Tuple[str, str, str]]:
    return [
        (
            "meta description",
            r'(content="Piosenka Tygodnia — katalog i statystyki wspólnej playlisty muzycznej \()\d+(\s+utwor[a-ząćęłńóśźż]*\))',
            rf"\g<1>{total_tracks} utworów)",
        ),
        (
            "meta og/twitter description",
            r'(content="Katalog i statystyki playlisty Piosenka Tygodnia — )\d+(\s+utwor[a-ząćęłńóśźż]*,)',
            rf"\g<1>{total_tracks} utworów,",
        ),
        (
            "tooltip „Od ostatnio dodanych”",
            r'title="Od ostatnio dodanych \(#\d+ → #1\)"',
            f'title="Od ostatnio dodanych (#{max_order} → #1)"',
        ),
        (
            "przycisk „Od najnowszych”",
            r'↓ Od najnowszych \(#\d+ → #1\)',
            f"↓ Od najnowszych (#{max_order} → #1)",
        ),
        (
            "tooltip „Od początku playlisty”",
            r'title="Od początku playlisty \(#1 → #\d+\)"',
            f'title="Od początku playlisty (#1 → #{max_order})"',
        ),
        (
            "przycisk „Od pierwszego”",
            r'↑ Od pierwszego \(#1 → #\d+\)',
            f"↑ Od pierwszego (#1 → #{max_order})",
        ),
    ]


def update_index_html(total_tracks: int, max_order: int) -> List[str]:
    """Aktualizuje statyczne liczniki w index.html. Zwraca listę elementów, których nie znaleziono."""
    if not os.path.exists(INDEX_HTML_PATH):
        return ["index.html (brak pliku)"]

    with open(INDEX_HTML_PATH, "r", encoding="utf-8") as f:
        html = f.read()

    missing = []
    for label, pattern, repl in _index_html_replacements(total_tracks, max_order):
        html, n = re.subn(pattern, repl, html)
        if n == 0:
            missing.append(label)

    write_text_atomic(INDEX_HTML_PATH, html)
    return missing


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


def track_key(track: Dict) -> Tuple[str, str]:
    """Klucz (wykonawca, tytuł) do wykrywania duplikatów niezależnie od ID utworu."""
    artist = normalize_str(track.get("primaryArtist", "") or track.get("artist", ""))
    title = normalize_str(track.get("title", ""))
    return artist, title


def build_existing_indexes(existing_tracks: List[Dict]) -> Tuple[Set[str], Set[Tuple[str, str]]]:
    """Buduje zbiory identyfikatorów i kluczy dla istniejących utworów."""
    ids: Set[str] = set()
    artist_title_keys: Set[Tuple[str, str]] = set()

    for t in existing_tracks:
        tid = extract_track_id(t.get("spotifyUrl", ""))
        if tid:
            ids.add(tid)
        artist, title = track_key(t)
        if artist and title:
            artist_title_keys.add((artist, title))

    return ids, artist_title_keys


def build_artist_genres(existing_tracks: List[Dict]) -> Dict[str, str]:
    """Najczęstszy gatunek każdego wykonawcy w obecnej bazie (z uwzględnieniem ręcznych poprawek)."""
    counters: Dict[str, Counter] = {}
    for t in existing_tracks:
        artist = normalize_str(t.get("primaryArtist", ""))
        genre = t.get("genre")
        if artist and genre:
            counters.setdefault(artist, Counter())[genre] += 1
    return {artist: c.most_common(1)[0][0] for artist, c in counters.items()}


def resolve_genre(primary_artist: str, artist_genres: Dict[str, str]) -> Tuple[str, bool]:
    """Zwraca (gatunek, czy_zgadnięty). Kolejność: obecna baza → ARTIST_GENRE_MAP → domyślny."""
    known = artist_genres.get(normalize_str(primary_artist))
    if known:
        return known, False
    mapped = ARTIST_GENRE_MAP.get(primary_artist)
    if mapped:
        return mapped, False
    return DEFAULT_GENRE, True


def parse_playlist_item(item: Dict) -> Optional[Dict]:
    """Zamienia pozycję z playlisty na rekord utworu (bez numeru i gatunku).

    Zwraca None dla pozycji, które nie są zwykłymi utworami Spotify (pliki lokalne,
    odcinki podcastów, niedostępne utwory bez tytułu) — inaczej byłyby
    dodawane jako "nowe" przy każdym uruchomieniu.
    """
    it = item.get("itemV2", {}).get("data", {}) or {}
    track_uri = it.get("uri", "") or ""
    title = (it.get("name") or "").strip()
    if not track_uri.startswith("spotify:track:") or not title:
        return None
    track_id = extract_track_id(track_uri)

    artist_items = (it.get("artists") or {}).get("items", [])
    artists_list = [a["profile"]["name"] for a in artist_items if a.get("profile", {}).get("name")]
    primary_artist = artists_list[0] if artists_list else "Nieznany wykonawca"
    artist_display = ", ".join(artists_list) if artists_list else primary_artist

    album_obj = it.get("albumOfTrack", {}) or {}
    album_name = (album_obj.get("name") or "").strip()

    iso_date = (album_obj.get("date") or {}).get("isoString") or ""
    release_year = iso_date[:4] if len(iso_date) >= 4 else ""

    dur_ms = (it.get("trackDuration") or {}).get("totalMilliseconds") or 0
    dur_sec = int(round(dur_ms / 1000.0))

    added_at = (item.get("addedAt") or {}).get("isoString") or ""
    added_date = added_at[:10] if len(added_at) >= 10 else ""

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

    return {
        "artist": artist_display,
        "primaryArtist": primary_artist,
        "artists": artists_list,
        "title": title,
        "album": album_name,
        "releaseYear": release_year,
        "durationSeconds": dur_sec,
        "durationMs": dur_ms,
        "cover": f"assets/covers/{slug}.jpg",
        "addedDate": added_date,
        "spotifyUrl": f"https://open.spotify.com/track/{track_id}",
        "_coverUrl": cover_url,
    }


def run_inspect() -> None:
    """Tryb domyślny: pobiera nowe utwory, okładki, zapisuje do update.json i wyświetla podsumowanie."""
    os.makedirs(COVERS_DIR, exist_ok=True)
    os.makedirs(UPDATE_DIR, exist_ok=True)

    print("=" * 80)
    print("PIOSENKA TYGODNIA — SPRAWDZANIE NOWYCH UTWORÓW W PLAYLIŚCIE SPOTIFY")
    print("=" * 80)

    if Image is None:
        print("[Uwaga] Brak biblioteki Pillow — okładki zostaną zapisane bez zmniejszania.")
        print("        Zainstaluj ją poleceniem: pip install pillow\n")

    # 1. Wczytanie obecnej bazy
    existing_tracks = load_existing_tracks()
    existing_ids, existing_keys = build_existing_indexes(existing_tracks)
    artist_genres = build_artist_genres(existing_tracks)
    max_order = max([t.get("order", 0) for t in existing_tracks] or [0])
    print(f"Obecny stan bazy: {len(existing_tracks)} utworów (najwyższy numer: #{max_order}).")

    # 2. Pobranie playlisty ze Spotify
    playlist_items = fetch_live_spotify_playlist()
    print(f"Liczba utworów w playliście Spotify: {len(playlist_items)}.")

    # 3. Wykrycie nowych utworów z zachowaniem kolejności
    new_tracks: List[Dict] = []
    guessed_genres: List[Tuple[int, str]] = []
    download_tasks: Dict[str, str] = {}
    skipped_non_tracks = 0

    for item in playlist_items:
        track = parse_playlist_item(item)
        if track is None:
            skipped_non_tracks += 1
            continue

        track_id = extract_track_id(track["spotifyUrl"])
        key = track_key(track)
        if track_id in existing_ids or key in existing_keys:
            continue
        # Dopisujemy od razu, by ten sam utwór występujący dwa razy wśród nowych nie został dodany podwójnie
        existing_ids.add(track_id)
        existing_keys.add(key)

        order_num = max_order + len(new_tracks) + 1
        genre, guessed = resolve_genre(track["primaryArtist"], artist_genres)
        if guessed:
            guessed_genres.append((order_num, track["primaryArtist"]))

        cover_url = track.pop("_coverUrl")
        if cover_url:
            download_tasks[os.path.join(BASE_DIR, track["cover"])] = cover_url

        track["order"] = order_num
        track["genre"] = genre
        new_tracks.append({k: track[k] for k in TRACK_FIELDS})  # kolejność pól jak w data.js

    if skipped_non_tracks:
        print(f"Pominięto {skipped_non_tracks} pozycji, które nie są utworami Spotify (pliki lokalne, niedostępne itp.).")

    if not new_tracks:
        write_json(UPDATE_JSON_PATH, [])
        print("\nBrak nowych utworów. Twoja baza danych jest w 100% aktualna!")
        return

    print(f"\nZnaleziono {len(new_tracks)} nowych utworów do dodania!")

    # 4. Pobieranie okładek
    failed_covers = []
    if download_tasks:
        print(f"\nPobieranie i optymalizowanie okładek ({len(download_tasks)} plików)...")
        with ThreadPoolExecutor(max_workers=8) as ex:
            futures = {
                ex.submit(download_and_optimize_image, url, dest): dest
                for dest, url in download_tasks.items()
            }
            for fut in as_completed(futures):
                if not fut.result():
                    failed_covers.append(os.path.relpath(futures[fut], BASE_DIR))

    write_json(UPDATE_JSON_PATH, new_tracks)

    # 5. Wyświetlenie informacji na ekranie
    guessed_orders = {order for order, _ in guessed_genres}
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
        gen = (t['genre'] + (" (?)" if t['order'] in guessed_orders else ""))[:16]
        dur = format_duration(t['durationSeconds'])
        print(
            f"{order_str:<6} | {art:<22} | {tit:<24} | "
            f"{alb:<24} | {yr:<5} | {gen:<16} | {dur}"
        )

    print("-" * separator_len)
    print(f"\n[OK] Zapisano {len(new_tracks)} utworów do: {os.path.relpath(UPDATE_JSON_PATH, BASE_DIR)}")
    print(f"[OK] Okładki pobrane do: {os.path.relpath(COVERS_DIR, BASE_DIR)}")

    if failed_covers:
        print(f"\n[Ostrzeżenie] Nie udało się pobrać {len(failed_covers)} okładek:")
        for path in sorted(failed_covers):
            print(f"    - {path}")
        print("    Uruchom skrypt ponownie, aby spróbować jeszcze raz.")

    if guessed_genres:
        print(f"\n[Do sprawdzenia] Nieznani wykonawcy — gatunek ustawiony domyślnie na „{DEFAULT_GENRE}” (oznaczone „(?)”):")
        for order, artist in guessed_genres:
            print(f"    #{order}  {artist}")
        print("    Popraw gatunek w update.json, a na stałe dopisz wykonawcę do ARTIST_GENRE_MAP w scripts/build_data.py.")

    print("\nJeśli wszystko się zgadza (możesz też zmodyfikować gatunek/dane w update.json),")
    print("uruchom poniższe polecenie, aby zaktualizować stronę:")
    print("\n    python3 ./scripts/update.py --run\n")


def run_apply() -> None:
    """Tryb wdrożenia (--run): czyta update.json, aktualizuje js/data.js i index.html."""
    print("=" * 80)
    print("PIOSENKA TYGODNIA — AKTUALIZACJA BAZY DANYCH (--run)")
    print("=" * 80)

    if not os.path.exists(UPDATE_JSON_PATH):
        print(f"[BŁĄD] Nie znaleziono pliku: {UPDATE_JSON_PATH}")
        print("Najpierw uruchom `python3 ./scripts/update.py` aby pobrać nowe utwory.")
        sys.exit(1)

    try:
        with open(UPDATE_JSON_PATH, "r", encoding="utf-8") as f:
            data_to_add = json.load(f)
    except json.JSONDecodeError as e:
        print(f"[BŁĄD] Nieprawidłowy format JSON w {UPDATE_JSON_PATH}: {e}")
        sys.exit(1)

    if not isinstance(data_to_add, list):
        print(f"[BŁĄD] {UPDATE_JSON_PATH} powinien zawierać listę utworów.")
        sys.exit(1)

    if not data_to_add:
        print("[INFO] Plik aktualizacji jest pusty. Brak utworów do dodania.")
        return

    # Wczytanie obecnej bazy
    existing_tracks = load_existing_tracks()
    existing_ids, existing_keys = build_existing_indexes(existing_tracks)
    current_max_order = max([t.get("order", 0) for t in existing_tracks] or [0])

    # Weryfikacja i ponowne ponumerowanie, aby uniknąć przerw lub duplikatów
    verified_to_add = []

    for t in data_to_add:
        tid = extract_track_id(t.get("spotifyUrl", ""))
        key = track_key(t)

        if (tid and tid in existing_ids) or key in existing_keys:
            print(f"  [Pominięto duplikat]: {t.get('artist')} - {t.get('title')}")
            continue
        if tid:
            existing_ids.add(tid)
        existing_keys.add(key)

        t["order"] = current_max_order + len(verified_to_add) + 1
        verified_to_add.append(t)

        # Sprawdzenie czy okładka istnieje
        cover_rel = t.get("cover", "")
        if cover_rel and not os.path.exists(os.path.join(BASE_DIR, cover_rel)):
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
    missing = update_index_html(new_total, new_max_order)
    print(f"[OK] Zaktualizowano liczniki w {os.path.relpath(INDEX_HTML_PATH, BASE_DIR)}")
    if missing:
        print("  [Ostrzeżenie] Nie znaleziono w index.html (te liczniki NIE zostały zaktualizowane):")
        for label in missing:
            print(f"    - {label}")
        print("  Prawdopodobnie zmienił się tekst strony — popraw wzorce w update_index_html().")

    # Czyszczenie update.json (zostawiamy pustą tablicę po wdrożeniu)
    write_json(UPDATE_JSON_PATH, [])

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
