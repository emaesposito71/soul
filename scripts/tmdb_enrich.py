"""
tmdb_enrich.py (v2) - Arricchimento TMDB con ricerca prudente per titolo.

Attivo SOLO se esiste la variabile d'ambiente SECRET_API_KEY (o TMDB_API_KEY)
con una chiave API TMDB v3 (gratuita: https://www.themoviedb.org/settings/api).

Elabora il catalogo (record arricchiti e in attesa): aggiunge a ogni record
matchato un blocco "tmdb" con poster (hi-res), backdrop, voto TMDB, trailer
YouTube ITA, generi, anno, id.

La ricerca usa i titoli: TMDB /find non supporta mal_id. I match incerti
vengono scartati; stagioni e special possono richiedere una mappatura manuale.

GESTIONE DEI FALLITI: i record che restano senza match vengono marcati con
"tmdbAt" (data del tentativo) e ritentati solo dopo TMDB_RETRY_DAYS giorni
(default 3). Cosi' il batch va ai record mai provati (nuovi arrivi) invece di
bruciarsi sempre sugli stessi titoli introvabili.

Uso (dopo dump_catalog.py, in parallelo o a valle di enrich_catalog.py):
    SECRET_API_KEY=xxxx python scripts/tmdb_enrich.py
Variabili d'ambiente opzionali:
    TMDB_BATCH=2500       record max per run (0 = illimitato)
    TMDB_DELAY=0.25       pausa fra le richieste TMDB (secondi)
    TMDB_LANG=it-IT       lingua dei metadati richiesti
    TMDB_RETRY_DAYS=3     giorni prima di ritentare un record fallito (0 = sempre)
"""

import argparse
import difflib
import html as html_lib
import json
import os
import sys
import time
from datetime import datetime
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

# Giorni di attesa prima di ritentare un record che non ha trovato match
TMDB_RETRY_DAYS = float(os.getenv("TMDB_RETRY_DAYS", "3"))

# Flush degli shard ogni N record processati (checkpoint su disco)
FLUSH_EVERY = 50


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


def flush_dirty(enriched: dict, dirty: set) -> None:
    """Salva solo gli shard con record modificati (checkpoint economico)."""
    for shard_idx in sorted(dirty):
        path = ENRICHED_DIR / f"shard_{shard_idx:04d}.json"
        subset = {k: v for k, v in enriched.items() if int(k) // SHARD_SIZE == shard_idx}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(subset, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
        print(f"[tmdb] Salvato {path.name} ({len(subset)} record)")
    dirty.clear()


def parse_stamp(value) -> float | None:
    """Da '2026-12-11T15:33:41+0000' a timestamp epoch (None se invalido)."""
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except ValueError:
        return None


def unesc(text) -> str:
    """Rimuove le entita' HTML pre-escape: '&quot;Torture,&quot;' -> '"Torture,"'.

    Il catalogo AnimeWorld salva i titoli con le entita' gia' escaped: mandarle
    cosi' a TMDB rende la ricerca inutile (nessun risultato o match spurio).
    """
    return html_lib.unescape(text or "").strip()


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
    name = clean_title(unesc(rec.get("name")))
    jtitle = clean_title(unesc(rec.get("jtitle")))

    # Ricerca senza restringere all'anno: TMDB assegna alle stagioni
    # l'anno di inizio della serie, non quello della singola stagione.
    search_path = "/search/movie" if is_movie else "/search/tv"
    candidates = {}
    for query in dict.fromkeys(q for q in (name, jtitle) if q):
        data = tmdb_get(session, search_path, query=query, language=TMDB_LANG)
        if data is None:
            return None
        for item in data.get("results") or []:
            if item.get("id"):
                candidates[item["id"]] = item
    # Titoli identici, senza bonus anno. Un titolo simile come "One Room"
    # non basta per "One Room 2": scarta anche eventuali omonimi.
    def normalized(text):
        return " ".join(unesc(text).casefold().split())

    titles = {normalized(t) for t in (name, jtitle) if t}
    ranked = [item for item in candidates.values() if titles & {
        normalized(item.get(field)) for field in
        ("name", "title", "original_name", "original_title") if item.get(field)
    }]
    if len(ranked) != 1:
        return None
    item = ranked[0]
    kind = "movie" if is_movie else "tv"
    source = "title"

    tmdb_id = item.get("id")
    detail = tmdb_get(session, f"/{kind}/{tmdb_id}",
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
        "type": kind,
        "match": True,
        "source": source,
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

    # i record tentati di recente senza successo (tmdbAt) ritentano solo dopo
    # TMDB_RETRY_DAYS giorni: il batch va ai record mai provati
    if TMDB_RETRY_DAYS > 0 and not args.force:
        cutoff = time.time() - TMDB_RETRY_DAYS * 86400
        kept, postponed = [], 0
        for kr in targets:
            ts = parse_stamp(kr[1].get("tmdbAt"))
            if ts is not None and ts >= cutoff:
                postponed += 1
            else:
                kept.append(kr)
        if postponed:
            print(f"[tmdb] {postponed} record senza match tentati meno di "
                  f"{TMDB_RETRY_DAYS:g} giorni fa: saltati (ritentano dopo)")
        targets = kept

    # prima i record arricchiti (match piu' affidabile: anno + trama), poi
    # quelli in attesa: cosi' le prime run coprono il grosso del catalogo
    targets.sort(key=lambda kr: 0 if kr[1].get("enriched") else 1)
    if args.limit > 0:
        targets = targets[: args.limit]
    n_mal = sum(1 for _, rec in targets if rec.get("malId"))
    pending = sum(1 for _, rec in targets if not rec.get("enriched"))
    print(f"[tmdb] Da cercare su TMDB: {len(targets)} "
          f"({len(targets) - pending} arricchiti, {pending} in attesa) | "
          f"via malId: {n_mal} | solo titolo: {len(targets) - n_mal}")

    done = mal_done = failed = 0
    dirty: set = set()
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
            rec.pop("tmdbAt", None)
            dirty.add(int(key) // SHARD_SIZE)
            done += 1
            if block.get("source") == "mal":
                mal_done += 1
        else:
            rec["tmdbAt"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            dirty.add(int(key) // SHARD_SIZE)
            failed += 1

        time.sleep(TMDB_DELAY)
        if idx % FLUSH_EVERY == 0:
            flush_dirty(enriched, dirty)
        if not args.quiet and (idx % 50 == 0 or idx == len(targets)):
            print(f"[tmdb] {idx}/{len(targets)} ({done} match, {failed} senza)")

    flush_dirty(enriched, dirty)

    print(f"[tmdb] Completato: {done}/{len(targets)} con blocco TMDB "
          f"({mal_done} via malId, {done - mal_done} via titolo), {failed} senza match")
    if failed:
        print(f"[tmdb] I record senza match ritentano tra {TMDB_RETRY_DAYS:g} giorni "
              f"(TMDB_RETRY_DAYS) o subito con --force")


if __name__ == "__main__":
    main()
