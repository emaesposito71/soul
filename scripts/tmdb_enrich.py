"""
tmdb_enrich.py (v2) - Arricchimento TMDB con match esatto via MyAnimeList ID.

Attivo SOLO se esiste la variabile d'ambiente SECRET_API_KEY (o TMDB_API_KEY)
con una chiave API TMDB v3 (gratuita: https://www.themoviedb.org/settings/api).

Elabora il catalogo (record arricchiti e in attesa): aggiunge a ogni record
matchato un blocco "tmdb" con poster (hi-res), backdrop, voto TMDB, trailer
YouTube ITA, generi, anno, id.

STRATEGIA DI MATCH (v2), in ordine di affidabilita':
  1. malId -> TMDB /find/{malId}?external_source=mal_id : match ESATTO in
     1 richiesta, senza ricerca fuzzy (il 95% dei record senza TMDB ha malId)
  2. ricerca per titolo (name -> senza anno -> jtitle) con query HTML-unescaped
     e match per similarita' + bonus anno (come nella v1)

PERCHE' LA V2: la v1 matchava SOLO sul titolo. I titoli AnimeWorld contengono
entita' HTML pre-escape ("&#x27;" per l'apostrofo, "&quot;" per le virgolette)
che avvelenano la query TMDB, e titoli tipo "3-gatsu no Lion 2" non superano
la soglia di similarita' ("March Comes in Like a Lion" su TMDB). Quegli
stessi record venivano ritentati a ogni run con lo stesso esito negativo:
ogni run sistemava solo una manciata di titoli e il batch (2500) non si
saturava mai. Il match via MAL ID risolve alla radice: e' una mappa ufficiale
TMDB <-> MAL, senza ambiguita'.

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


def find_by_mal_id(session: requests.Session, mal_id) -> tuple | None:
    """Match esatto tramite il MyAnimeList ID del record.

    TMDB mantiene una mappa ufficiale MAL <-> TMDB (/find con external_source
    mal_id): niente similarita', niente soglie. Ritorna (item, kind) dove kind
    e' 'movie' o 'tv' in base alla lista in cui il risultato compare.
    """
    if not mal_id:
        return None
    data = tmdb_get(session, f"/find/{mal_id}", external_source="mal_id", language=TMDB_LANG)
    if not data:
        return None
    tv = data.get("tv_results") or []
    mv = data.get("movie_results") or []
    if tv:
        return tv[0], "tv"
    if mv:
        return mv[0], "movie"
    return None


def fetch_tmdb_block(session: requests.Session, rec: dict) -> dict | None:
    """Cerca l'anime su TMDB e costruisce il blocco tmdb del record."""
    is_movie = (rec.get("category") or "").strip().lower() in ("movie", "film")
    year = rec.get("year")
    name = unesc(rec.get("name"))
    jtitle = unesc(rec.get("jtitle"))

    # 1) match esatto via MAL ID (quasi tutti i record in ritardo lo hanno)
    mal_hit = find_by_mal_id(session, rec.get("malId"))
    if mal_hit is not None:
        item, kind = mal_hit
        score, exact, source = 1.0, True, "mal"
    else:
        # 2) ricerca per titolo con query pulite (senza entita' HTML)
        search_path = "/search/movie" if is_movie else "/search/tv"
        params = {"query": name or jtitle or "", "language": TMDB_LANG}
        if year:
            params["year" if is_movie else "first_air_date_year"] = year

        data = tmdb_get(session, search_path, **params)
        if not data or not data.get("results"):
            # secondo tentativo senza anno, poi con il titolo giapponese
            params.pop("year", None)
            params.pop("first_air_date_year", None)
            data = tmdb_get(session, search_path, **params)
        if (not data or not data.get("results")) and jtitle and jtitle != name:
            data = tmdb_get(session, search_path, query=jtitle, language=TMDB_LANG)
        if not data or not data.get("results"):
            return None

        match = best_match({"name": name, "jtitle": jtitle, "year": year}, data["results"])
        if not match or match["score"] < (0.45 if year else 0.62):
            # senza anno a disposizione (record in attesa di enrichment) il match
            # si basa solo sul titolo: soglia piu' severa per evitare falsi match
            return None
        item = match["item"]
        kind = "movie" if is_movie else "tv"
        score, exact, source = match["score"], False, "title"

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
        "match": exact or score >= 0.7,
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
