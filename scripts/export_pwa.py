"""
export_pwa.py - Fase 5 (opzionale): genera anime.json nel formato "compatto"
consumato dalla web app stile "Film & Serie" (film-serie-attuale).

Lo schema e' lo stesso di data/film.json e data/serie.json di quella app:

    {id, title, year, date, genre, poster, backdrop, plot,
     cast, director, trailer, rating, seasons}

con le estensioni necessarie agli anime:

    - "episodes": [{n: "1", id: "rUFze"}, ...]
      (id = identificatore episodio su AnimeWorld: il player per episodio
       si costruisce come /play/{slug}.{identifier}/{id})
    - "kind": "anime", "language": "ita"|"sub-ita", "url": pagina AnimeWorld,
      "runtime": durata episodio, "studio", "status", "season" (stagione TV),
      "malId", "anilistId", "slug", "identifier"

Nomi campo replicati 1:1 dall'app per farla funzionare senza modifiche:
trailer contiene SOLO la chiave YouTube (l'app la incapsula in
youtube-nocookie.com/embed/{chiave}), poster/backdrop sono URL completi
(l'app accetta sia percorsi TMDB sia URL http).

Uso (dopo build_outputs.py):
    python scripts/export_pwa.py
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import CATALOG_JSON_PATH, PROJECT_ROOT, clean_title  # noqa: E402

OUTPUT_PATH = PROJECT_ROOT / "anime.json"


def yt_key(trailer: str | None) -> str:
    """Da 'https://www.youtube.com/watch?v=XXXX' alla chiave 'XXXX'."""
    if not trailer:
        return ""
    for sep in ("watch?v=", "embed/", "youtu.be/"):
        if sep in trailer:
            return trailer.split(sep, 1)[1][:11]
    return ""


def compact_entry(anime: dict) -> dict:
    """Proiezione compatta di un record di catalog.json."""
    release = anime.get("releaseDate") or ""
    date_ts = 0
    if release:
        try:
            date_ts = int(datetime.fromisoformat(release).timestamp())
        except ValueError:
            date_ts = 0

    tmdb = anime.get("tmdb") or {}
    poster = tmdb.get("poster") or anime.get("cover") or ""
    # il backdrop passa alla web app SOLO quando e' un vero pannello TMDB:
    # la regola della web app (backdrop == poster -> card verticale) degrada
    # in automatico alle copertine AnimeWorld per gli anime non matchati
    backdrop = tmdb.get("backdrop") or poster
    trailer_key = yt_key(tmdb.get("trailer") or anime.get("trailer"))
    # voto su scala TMDB come film e serie: cosi' "Piu' votati" e i badge sono
    # coerenti fra le sezioni; AnimeWorld resta il fallback per i non matchati
    rating = tmdb.get("vote") or anime.get("vote") or 0
    plot = anime.get("plot") or tmdb.get("overview") or ""
    year = anime.get("year") or tmdb.get("year") or 0
    genres = [g for g in (anime.get("genres") or []) if g] or [g for g in (tmdb.get("genres") or []) if g]
    if not date_ts and year:
        # record in attesa di enrichment: l'anno TMDB basta per l'ordinamento
        # "Piu' recenti" e la riga "Novita'"
        try:
            date_ts = int(datetime(int(year), 1, 1).timestamp())
        except (ValueError, TypeError):
            date_ts = 0

    # pseudo-stagione unica: gli anime su AnimeWorld non hanno stagioni interne
    episodes = anime.get("episodes") or []
    seasons = []
    if episodes:
        seasons = [{"n": 1, "count": len(episodes), "name": ""}]

    return {
        "id": anime.get("id"),
        "kind": "anime",
        # titolo senza suffissi "(ITA)"/"(CR)": la web app mostra gia' il
        # badge ITA / Sub ITA dedicato
        "title": clean_title(anime.get("name") or anime.get("jtitle") or "N/D"),
        "jtitle": anime.get("jtitle") or "",
        "year": year,
        "date": date_ts,
        "genre": genres[0] if genres else "Anime",
        "genres": genres,
        "poster": poster,
        "backdrop": backdrop,
        "plot": plot,
        "cast": "",
        "director": anime.get("studio") or "",
        "studio": anime.get("studio") or "",
        "trailer": trailer_key,
        "rating": rating,
        "runtime": anime.get("episodeRunTime") or 0,
        "status": (anime.get("status") or {}).get("name") or "",
        "dub": bool(anime.get("dub")),
        "language": "ita" if anime.get("dub") else "sub-ita",
        "season": anime.get("season") or "",
        "seasons": seasons,
        "episodes": episodes,
        "malId": anime.get("malId") or 0,
        "anilistId": anime.get("anilistId") or 0,
        "url": anime.get("url") or "",
        "slug": anime.get("slug") or "",
        "identifier": anime.get("identifier") or "",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Export compatto per web app 'Film & Serie'")
    parser.add_argument("--quiet", action="store_true", help="Output ridotto")
    args = parser.parse_args()

    if not CATALOG_JSON_PATH.exists():
        print("[ERRORE] catalog.json non esiste: lancia prima build_outputs.py", file=sys.stderr)
        sys.exit(1)

    catalog = json.loads(CATALOG_JSON_PATH.read_text(encoding="utf-8"))
    animes = catalog.get("animes", [])
    entries = [compact_entry(a) for a in animes if a.get("available") is not False]

    # L'app "Film & Serie" fa `if (!Array.isArray(raw)) throw` : il file
    # deve essere un ARRAY puro, senza wrapper {meta, items}.
    tmp = OUTPUT_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(OUTPUT_PATH)

    n_eps = sum(len(e["episodes"]) for e in entries)
    if not args.quiet:
        print(f"[export] Scritto {OUTPUT_PATH.name} "
              f"({OUTPUT_PATH.stat().st_size / 1024:.0f} KB, {len(entries)} anime, "
              f"{n_eps} episodi totali)")


if __name__ == "__main__":
    main()
