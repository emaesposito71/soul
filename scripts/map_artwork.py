"""Arricchisce le immagini tramite MAL -> Kometa -> TVDB -> TMDB.

La mappa TVDB identifica la SERIE che contiene una stagione/special: viene
usata solo per immagini, mai per sovrascrivere episodi o trama dell'anime.
Richiede SECRET_API_KEY/TMDB_API_KEY. Non serve una chiave TVDB.
"""
import argparse
import collections
import json
import sys
import time
from pathlib import Path

import requests
sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import DATA_DIR, TMDB_API_KEY, TMDB_LANG, TMDB_DELAY, TMDB_BATCH
from tmdb_enrich import load_enriched, flush_dirty, SHARD_SIZE

MAP_URL = 'https://raw.githubusercontent.com/Kometa-Team/Anime-IDs/master/anime_ids.json'
TMDB = 'https://api.themoviedb.org/3'
IMAGE = 'https://image.tmdb.org/t/p/original'
REPORT = DATA_DIR / 'artwork_report.json'
VERSION = 1


def identifiers(value):
    return {s.strip() for s in str(value or '').split(',') if s.strip().isdigit() and int(s.strip()) > 0}


def make_index(data):
    index = collections.defaultdict(set)
    for row in data.values():
        if not isinstance(row, dict):
            continue
        # La stessa MAL ID che punta a piu' serie e' ambigua: non indovinare.
        for mal in identifiers(row.get('mal_id')):
            for tvdb in identifiers(row.get('tvdb_id')):
                index[mal].add(tvdb)
    return index


def tmdb_get(session, path, **params):
    params['api_key'] = TMDB_API_KEY
    response = session.get(TMDB + path, params=params, timeout=25)
    response.raise_for_status()  # errori/rete non equivalgono a un "non trovato"
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError('Risposta TMDB non valida')
    if TMDB_DELAY:
        time.sleep(TMDB_DELAY)
    return data


def lookup_artwork(session, tvdb):
    data = tmdb_get(session, f'/find/{tvdb}', external_source='tvdb_id', language=TMDB_LANG)
    results = data.get('tv_results') or []
    if len(results) != 1 or not results[0].get('id'):
        return {'status': 'not_found' if not results else 'ambiguous'}
    tid = results[0]['id']
    detail = tmdb_get(session, f'/tv/{tid}', language=TMDB_LANG,
                      append_to_response='images', include_image_language='null,en,it')
    path = detail.get('backdrop_path')
    if not path:
        images = (detail.get('images') or {}).get('backdrops') or []
        suitable = [i for i in images if i.get('file_path') and i.get('width', 0) > i.get('height', 0)]
        if suitable:
            path = suitable[0]['file_path']
    return {'status': 'ok' if path else 'no_backdrop', 'tmdbId': tid,
            'backdrop': IMAGE + path if path else None}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--limit', type=int, default=TMDB_BATCH, help='Numero max di record da verificare; 0 = tutti')
    p.add_argument('--retry-days', type=float, default=14)
    p.add_argument('--force', action='store_true', help='Ricontrolla anche i record gia verificati')
    p.add_argument('--mapping-file', help='JSON Kometa locale, utile per test offline')
    p.add_argument('--report-only', action='store_true', help='Solo statistiche, non contatta TMDB ne modifica gli shard')
    args = p.parse_args()
    session = requests.Session()
    session.headers['Accept'] = 'application/json'
    if args.mapping_file:
        mapping = json.loads(Path(args.mapping_file).read_text(encoding='utf-8'))
    else:
        response = session.get(MAP_URL, timeout=45)
        response.raise_for_status()
        mapping = response.json()
    if not isinstance(mapping, dict) or len(mapping) < 1000:
        raise ValueError('Mappa esterna vuota o incompleta: interrotto senza modifiche')
    index = make_index(mapping)
    records = load_enriched()
    targets, counts = [], collections.Counter()
    now = int(time.time())
    for key, rec in records.items():
        ids = index.get(str(rec.get('malId')), set())
        if not ids:
            counts['no_mapping'] += 1
            continue
        if len(ids) != 1:
            counts['ambiguous_mapping'] += 1
            continue
        tvdb = next(iter(ids))
        counts['unique_tvdb_mapping'] += 1
        old = rec.get('artworkMapping') or {}
        if not args.force and old.get('version') == VERSION and old.get('tvdbId') == tvdb:
            if old.get('status') == 'ok':
                counts['already_resolved'] += 1
                continue
            if now - old.get('checkedAt', 0) < args.retry_days * 86400:
                counts['retry_later'] += 1
                continue
        targets.append((key, rec, tvdb))
    # Prima correggere match potenzialmente sbagliati, poi nuovi titoli.
    targets.sort(key=lambda x: (0 if isinstance(x[1].get('tmdb'), dict) else 1, int(x[0])))
    counts['eligible'] = len(targets)
    if not args.report_only:
        if not TMDB_API_KEY:
            raise SystemExit('Impostare SECRET_API_KEY o TMDB_API_KEY; nessuna modifica effettuata.')
        if args.limit > 0:
            targets = targets[:args.limit]
        dirty, cache = set(), {}
        try:
            for pos, (key, rec, tvdb) in enumerate(targets, 1):
                if tvdb not in cache:
                    cache[tvdb] = lookup_artwork(session, tvdb)
                result = cache[tvdb]
                rec['artworkMapping'] = {'version': VERSION, 'tvdbId': tvdb,
                                         'checkedAt': now, **result}
                if result['status'] == 'ok':
                    # Solo immagini della serie correlata; mantiene MAL, trama,
                    # poster AW, episodi e altri metadati del record originale.
                    previous = rec.get('tmdb') or {}
                    if previous.get('tmdbId') == result['tmdbId'] and previous.get('type') == 'tv' and previous.get('match') is True:
                        # Non buttare via dati gia' presenti se l'ID coincide.
                        rec['tmdb'] = {**previous, 'backdrop': result['backdrop'],
                                       'mappingSource': 'kometa_tvdb'}
                    else:
                        rec['tmdb'] = {'tmdbId': result['tmdbId'], 'type': 'tv',
                                       'source': 'kometa_tvdb_related_series',
                                       'backdrop': result['backdrop']}
                counts['run_' + result['status']] += 1
                dirty.add(int(key) // SHARD_SIZE)
                if pos % 50 == 0:
                    flush_dirty(records, dirty)
                    print(f'[mapping] {pos}/{len(targets)}: {dict(counts)}', flush=True)
        finally:
            flush_dirty(records, dirty)
    report = {'source': MAP_URL, 'generatedAt': now, 'total': len(records), 'counts': dict(counts),
              'warning': 'Le mappature sono comunitarie; un match serie non identifica necessariamente la stagione o lo special.'}
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))

if __name__ == '__main__':
    main()
