"""
build_outputs.py - Fase 3: genera i file finali del catalogo.

Output (nella root del progetto):
  - catalog.json        catalogo completo e ricco (metadati AnimeWorld + TMDB se presente)
  - anime_playlist.json playlist in stile Xtream Codes (compatibile con i player IPTV)
  - catalog.m3u8        playlist M3U8 con gruppi "Anime ITA" / "Anime Sub ITA"

Uso:
    python scripts/build_outputs.py
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import (  # noqa: E402
    CATALOG_JSON_PATH,
    CARDS_PATH,
    ENRICHED_DIR,
    PLAYLIST_JSON_PATH,
    PLAYLIST_M3U_PATH,
    DATA_DIR,
)

ENRICHED_DIR_GLOB = ENRICHED_DIR / "shard_*.json"


# ---------------------------------------------------------------------------
# Caricamento dati
# ---------------------------------------------------------------------------


def load_records() -> dict:
    """Carica card + shard arricchiti e li unisce per id."""
    cards = []
    if CARDS_PATH.exists():
        cards = json.loads(CARDS_PATH.read_text(encoding="utf-8"))

    enriched: dict = {}
    for path in sorted(ENRICHED_DIR.glob("shard_*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                enriched.update(data)
        except Exception as exc:
            print(f"[build] ATTENZIONE shard corrotto {path.name}: {exc}", file=sys.stderr)

    overrides_path = DATA_DIR / "artwork_overrides.json"
    overrides = json.loads(overrides_path.read_text(encoding="utf-8")) if overrides_path.exists() else {}
    records: dict = {}
    for card in cards:
        key = str(card["id"])
        rec = dict(enriched.get(key) or {})
        # i campi della card fanno sempre da fallback (dump piu' recente del sito)
        for field in ("name", "jtitle", "cover", "slug", "identifier", "dub"):
            if not rec.get(field) and card.get(field):
                rec[field] = card[field]
        if "id" not in rec:
            rec["id"] = card["id"]
        rec.setdefault("awUrl", f"https://www.animeworld.ac/play/{rec['slug']}.{rec['identifier']}")
        # Banner AniList solo come fallback, senza applicare i metadati della
        # serie TMDB quando quel match era stato marcato incerto.
        fallback = rec.get("anilistArtwork") or {}
        existing_tmdb = rec.get("tmdb") or {}
        if existing_tmdb.get("match") is False:
            # L'estrattore precedente esportava persino i match dichiarati dubbi.
            rec.pop("tmdb", None)
        if fallback.get("banner") and (not existing_tmdb.get("backdrop") or existing_tmdb.get("match") is False):
            rec["tmdb"] = {"backdrop": fallback["banner"], "source": "anilist_banner"}
        override = overrides.get(key)
        # L'ID MAL impedisce di applicare la correzione a una scheda diversa
        # se AnimeWorld dovesse mai riutilizzare un ID.
        if override and str(rec.get("malId")) == str(override.get("malId")):
            # Non riutilizzare i metadati del match errato o della serie madre.
            rec["tmdb"] = {"backdrop": override["backdrop"], "source": "manual_artwork",
                           "artworkSource": override["source"]}
        elif override:
            print(f"[build] Override {key} ignorato: malId non corrisponde", file=sys.stderr)
        records[key] = rec
    return records


# ---------------------------------------------------------------------------
# Normalizzazione
# ---------------------------------------------------------------------------


def norm_name(rec: dict) -> str:
    return (rec.get("name") or rec.get("jtitle") or "N/D").strip()


def norm_year(rec: dict):
    return rec.get("year")


def norm_release(rec: dict):
    return rec.get("releaseDate") or None


def norm_genres(rec: dict) -> list:
    genres = [g["name"] for g in (rec.get("genres") or []) if g.get("name")]
    if genres:
        return genres
    return []


def to_timestamp(rec: dict):
    iso = rec.get("releaseDate")
    if not iso:
        return 0
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except Exception:
        return 0


def catalog_entry(rec: dict) -> dict:
    """Record ricco per catalog.json."""
    entry = {
        "id": rec.get("id"),
        "name": norm_name(rec),
        "jtitle": rec.get("jtitle"),
        "slug": rec.get("slug"),
        "identifier": rec.get("identifier"),
        "url": rec.get("awUrl"),
        "cover": rec.get("cover"),
        "dub": bool(rec.get("dub")),
        "available": rec.get("available", True),
        "category": rec.get("category"),
        "audio": rec.get("audio"),
        "status": rec.get("status"),
        "year": norm_year(rec),
        "season": rec.get("season"),
        "releaseDate": norm_release(rec),
        "releaseDateRaw": rec.get("releaseDateRaw"),
        "studio": rec.get("studio"),
        "genres": norm_genres(rec),
        "vote": rec.get("vote"),
        "episodeRunTime": rec.get("episodeRunTime"),
        "episodesDeclared": rec.get("episodesDeclared"),
        "episodesNumbers": rec.get("episodesNumbers") or [],
        "episodes": rec.get("episodes") or [],
        "views": rec.get("views"),
        "plot": rec.get("plot"),
        "trailer": rec.get("trailer"),
        "malId": rec.get("malId"),
        "anilistId": rec.get("anilistId"),
        "enriched": bool(rec.get("enriched")),
        "enrichedAt": rec.get("enrichedAt"),
    }
    if rec.get("tmdb"):
        entry["tmdb"] = rec["tmdb"]
    return entry


def playlist_entry(num: int, rec: dict) -> dict:
    """
    Record in stile Xtream Codes (stesso schema di tv_playlist.json della
    repo di riferimento).
    """
    name = norm_name(rec)
    year = norm_year(rec)
    genres = norm_genres(rec)
    vote = rec.get("vote") or 0
    backdrop = None
    if isinstance(rec.get("tmdb"), dict):
        backdrop = rec["tmdb"].get("backdrop")
    return {
        "num": num,
        "name": f"{name} ({year})" if year else name,
        "series_id": rec.get("id"),
        "cover": rec.get("cover"),
        "plot": rec.get("plot") or "",
        "cast": "",
        "director": rec.get("studio") or "",
        "genre": ", ".join(genres) if genres else "Anime",
        "releaseDate": norm_release(rec) or "",
        "last_modified": to_timestamp(rec),
        "rating": vote,
        "rating_5based": round(vote / 2, 2) if vote else 0,
        "backdrop_path": [backdrop] if backdrop else [],
        "youtube_trailer": rec.get("trailer") or "",
        "episode_run_time": rec.get("episodeRunTime") or "",
        "category_id": "ita" if rec.get("dub") else "sub-ita",
        "seasons": [],
        "url": rec.get("awUrl"),
    }


def m3u_entry(rec: dict) -> tuple:
    """(group_title, name, cover, url) per la playlist M3U8."""
    group = "Anime ITA" if rec.get("dub") else "Anime Sub ITA"
    name = norm_name(rec)
    year = norm_year(rec)
    label = f"{name} ({year})" if year else name
    return group, label, rec.get("cover") or "", rec.get("awUrl")


# ---------------------------------------------------------------------------
# Scrittura output
# ---------------------------------------------------------------------------


def write_json(path: Path, payload) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    print(f"[build] Scritto {path.name} ({path.stat().st_size / 1024:.0f} KB)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Genera i file finali del catalogo")
    parser.add_argument("--quiet", action="store_true", help="Output ridotto")
    args = parser.parse_args()

    records = load_records()
    if not records:
        print("[ERRORE] Nessun record trovato: lancia prima dump_catalog.py", file=sys.stderr)
        sys.exit(1)

    usable = [r for r in records.values() if r.get("available") is not False]
    # ordine alfabetico naturale (per i gruppi e la numerazione stabile)
    usable.sort(key=lambda r: norm_name(r).lower())

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # --- catalog.json -------------------------------------------------------
    n_dub = sum(1 for r in usable if r.get("dub"))
    n_enriched = sum(1 for r in usable if r.get("enriched"))
    n_tmdb = sum(1 for r in usable if isinstance(r.get("tmdb"), dict))

    catalog = {
        "meta": {
            "generatedAt": now,
            "source": "AnimeWorld",
            "sourceUrl": "https://www.animeworld.ac/",
            "tool": "animeworld-catalog",
            "totalAnimes": len(usable),
            "totalIta": n_dub,
            "totalSubIta": len(usable) - n_dub,
            "enriched": n_enriched,
            "tmdbEnriched": n_tmdb,
        },
        "animes": [catalog_entry(r) for r in usable],
    }
    write_json(CATALOG_JSON_PATH, catalog)

    # --- anime_playlist.json (Xtream) ---------------------------------------
    playlist = [playlist_entry(i + 1, r) for i, r in enumerate(usable)]
    write_json(PLAYLIST_JSON_PATH, playlist)

    # --- catalog.m3u8 ---------------------------------------------------------
    lines = ["#EXTM3U"]
    for r in usable:
        group, label, cover, url = m3u_entry(r)
        lines.append(
            f'#EXTINF:-1 group-title="{group}" tvg-logo="{cover}",{label}'
        )
        lines.append(url)
    tmp = PLAYLIST_M3U_PATH.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(PLAYLIST_M3U_PATH)
    print(f"[build] Scritto {PLAYLIST_M3U_PATH.name} "
          f"({PLAYLIST_M3U_PATH.stat().st_size / 1024:.0f} KB)")

    print()
    print(f"[build] Completato: {len(usable)} anime "
          f"({n_dub} ITA / {len(usable) - n_dub} Sub ITA, "
          f"{n_enriched} arricchiti, {n_tmdb} con TMDB)")


if __name__ == "__main__":
    main()
