"""
tmdb_enrich.py - Arricchimento TMDB opzionale.

Attivo SOLO se esiste la variabile d'ambiente SECRET_API_KEY (o TMDB_API_KEY)
con una chiave API TMDB v3 (gratuita: https://www.themoviedb.org/settings/api),
esattamente come nella repo di riferimento.

Elabora TUTTO il catalogo (record arricchiti e in attesa): aggiunge a ogni
record matchato un blocco "tmdb" con:
  poster (hi-res), backdrop, voto TMDB, trailer YouTube ITA, generi, anno, id.
E' il blocco che fa passare le card e l'hero degli anime al look panoramico
usato da film e serie nella web app.

Il match avviene per titolo normalizzato + anno (ricerca TV o Movie in base
alla categoria AnimeWorld); i match incerti restano marcati con
"match": false e non sovrascrivono i metadati AnimeWorld. I record con anno
(nell'enrichment) accettano match piu' permissivi di quelli in attesa.

Ogni run processa al massimo TMDB_BATCH record (default 2500, ~50 min):
la run successiva riprende dai restanti, con gli shard gia' salvati.

Uso (dopo dump_catalog.py, in parallelo o a valle di enrich_catalog.py):
    SECRET_API_KEY=xxxx python scripts/tmdb_enrich.py
"""

import argparse
import difflib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import requests  # noqa: E402  (TMDB non blocca, requests classica basta)

from config import (  # noqa: E402
    CARDS_PATH,
    ENRICHED_DIR,
    SHARD_SIZE,
    TMDB_API_KEY,
    TMDB_BATCH,
    TMDB_DELAY,
    TMDB_LANG,
    clean_title,
)

TMDB_BASE = "https://api.themoviedb.org/3"
IMG_BASE = "https://image.tmdb.org/t/p/original"


def load_enriched() -> dict:
    enriched: dict = {}
    for path in sorted(ENRICHED_DIR.glob("shard_*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        enriched.update(data)
    return enriched


def save_shard(aw_id: int, enriched: dict) -> None:
    shard_idx = aw_id // SHARD_SIZE
    path = ENRICHED_DIR / f"shard_{shard_idx:04d}.json"
    subset = {k: v for k, v in enriched.items() if int(k) // SHARD_SIZE == shard_idx}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(subset, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def tmdb_get(session: requests.Session, path: str, **params) -> dict | None:
    params["api_key"] = TMDB_API_KEY
    try:
        r = session.get(f"{TMDB_BASE}{path}", params=params, timeout=20)
        if r.status_code == 200:
            return r.json()
        print(f"[tmdb] {path} -> HTTP {r.status_code}")
    except Exception as exc:
        print(f"[tmdb] {path} errore: {type(exc).__name__}")
    return None


def similarity(a: str, b: str) -> float:
    # NB: SequenceMatcher(None, "", "").ratio() restituisce 1.0: due campi
    # vuoti NON devono contare come match perfetto (record senza jtitle)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


# Suffissi di lingua/distribuzione nei titoli AnimeWorld che falsano il
# match TMDB: "Naruto (ITA)", "Rossana (ITA)", "X (SUB-ITA)", "Y (CR)"...
# (la funzione clean_title vive in config.py, condivisa con export_pwa)


def best_match(rec: dict, results: list) -> dict | None:
    """Scelta del match migliore: similarita' del titolo, bonus se l'anno combacia."""
    name = clean_title(rec.get("name") or "")
    jtitle = clean_title(rec.get("jtitle") or "")
    year = rec.get("year")
    best = None
    best_score = 0.0
    for item in results:
        title_field = clean_title(item.get("name") or item.get("title") or "")
        orig_field = clean_title(item.get("original_name") or item.get("original_title") or "")
        score = max(
            similarity(name, title_field),
            similarity(jtitle, title_field),
            similarity(name, orig_field) * 0.95,
            similarity(jtitle, orig_field) * 0.95,
        )
        if year:
            date_field = item.get("first_air_date") or item.get("release_date") or ""
            if date_field[:4] == str(year):
                score += 0.25
        if score > best_score:
            best_score = score
            best = item
    if best is None:
        return None
    return {"item": best, "score": best_score}


def fetch_tmdb_block(session: requests.Session, rec: dict) -> dict | None:
    """Cerca l'anime su TMDB e costruisce il blocco tmdb del record."""
    is_movie = (rec.get("category") or "").strip().lower() in ("movie", "film")
    year = rec.get("year")
    search_path = "/search/movie" if is_movie else "/search/tv"
    params = {"query": rec.get("name") or rec.get("jtitle") or "", "language": TMDB_LANG}
    if year:
        params["year" if is_movie else "first_air_date_year"] = year

    data = tmdb_get(session, search_path, **params)
    if not data or not data.get("results"):
        # secondo tentativo senza anno, poi con il titolo giapponese
        params.pop("year", None)
        params.pop("first_air_date_year", None)
        data = tmdb_get(session, search_path, **params)
    if not data or not data.get("results"):
        if rec.get("jtitle") and rec["jtitle"] != rec.get("name"):
            data = tmdb_get(session, search_path, query=rec["jtitle"], language=TMDB_LANG)
    if not data or not data.get("results"):
        return None

    match = best_match(rec, data["results"])
    if not match or match["score"] < (0.45 if year else 0.62):
        # senza anno a disposizione (record in attesa di enrichment) il match
        # si basa solo sul titolo: soglia piu' severa per evitare falsi match
        return None
    item = match["item"]
    tmdb_id = item.get("id")
    detail = tmdb_get(session, f"/{'movie' if is_movie else 'tv'}/{tmdb_id}",
                      language=TMDB_LANG, append_to_response="videos")
    if not detail:
        return None

    trailer = ""
    videos = (detail.get("videos") or {}).get("results") or []
    for video in videos:
        if video.get("site") == "YouTube" and video.get("type") == "Trailer":
            trailer = f"https://www.youtube.com/watch?v={video['key']}"
            break
    if not trailer:
        for video in videos:
            if video.get("site") == "YouTube":
                trailer = f"https://www.youtube.com/watch?v={video['key']}"
                break

    genres = [g.get("name") for g in (detail.get("genres") or []) if g.get("name")]
    air = detail.get("first_air_date") or detail.get("release_date") or ""
    tmdb_year = int(air[:4]) if len(air) >= 4 and air[:4].isdigit() else None

    return {
        "tmdbId": tmdb_id,
        "type": "movie" if is_movie else "tv",
        "match": match["score"] >= 0.7,
        "poster": IMG_BASE + detail["poster_path"] if detail.get("poster_path") else None,
        "backdrop": IMG_BASE + detail["backdrop_path"] if detail.get("backdrop_path") else None,
        "vote": detail.get("vote_average"),
        "overview": detail.get("overview") or None,
        "genres": genres,
        "year": tmdb_year,
        "trailer": trailer,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Arricchimento TMDB (opzionale)")
    parser.add_argument("--force", action="store_true",
                        help="Ri-cerca su TMDB anche i record gia' arricchiti")
    parser.add_argument("--limit", type=int, default=TMDB_BATCH,
                        help=f"Numero massimo di record per run (default {TMDB_BATCH}, 0 = illimitato)")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    if not TMDB_API_KEY:
        print("[tmdb] SECRET_API_KEY/TMDB_API_KEY non impostata: arricchimento TMDB saltato.")
        print("[tmdb] Per attivarlo: Settings -> Actions secrets -> SECRET_API_KEY=<chiave TMDB v3>")
        return

    if not CARDS_PATH.exists():
        print("[ERRORE] data/cards.json non esiste: lancia prima dump_catalog.py", file=sys.stderr)
        sys.exit(1)

    cards = {str(c["id"]): c for c in json.loads(CARDS_PATH.read_text(encoding="utf-8"))}
    enriched = load_enriched()
    print(f"[tmdb] Record nel catalogo: {len(enriched)}")

    session = requests.Session()
    session.headers.update({"Accept": "application/json"})

    targets = []
    for key, rec in enriched.items():
        if args.force or not isinstance(rec.get("tmdb"), dict):
            targets.append((key, rec))
    # prima i record arricchiti (match piu' affidabile: anno + trama), poi
    # quelli in attesa: cosi' le prime run coprono il grosso del catalogo
    targets.sort(key=lambda kr: 0 if kr[1].get("enriched") else 1)
    if args.limit > 0:
        targets = targets[: args.limit]
    pending = sum(1 for _, rec in targets if not rec.get("enriched"))
    print(f"[tmdb] Da cercare su TMDB: {len(targets)} ({len(targets) - pending} arricchiti, {pending} in attesa)")

    done = 0
    for idx, (key, rec) in enumerate(targets, 1):
        card = cards.get(key) or {}
        # ripristina i campi card necessari al match (le card non hanno anno:
        # i record in attesa di enrichment matchano solo sul titolo, con
        # soglia piu' severa gestita dentro fetch_tmdb_block)
        for field in ("name", "jtitle"):
            rec.setdefault(field, card.get(field))

        block = fetch_tmdb_block(session, rec)
        if block:
            rec["tmdb"] = block
            save_shard(int(key), enriched)
            done += 1
        time.sleep(TMDB_DELAY)
        if not args.quiet and (idx % 50 == 0 or idx == len(targets)):
            print(f"[tmdb] {idx}/{len(targets)} ({done} match)")

    print(f"[tmdb] Completato: {done}/{len(targets)} record con blocco TMDB")


if __name__ == "__main__":
    main()
