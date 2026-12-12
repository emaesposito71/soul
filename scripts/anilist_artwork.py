"""Fallback immagini AniList per anime senza backdrop affidabile."""
import argparse
import time
from pathlib import Path
import sys
import requests
sys.path.insert(0, str(Path(__file__).resolve().parent))
from tmdb_enrich import load_enriched, flush_dirty, SHARD_SIZE

URL = 'https://graphql.anilist.co'
QUERY = 'query ($id:Int,$mal:Int){Media(id:$id,idMal:$mal,type:ANIME){id idMal bannerImage}}'


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--limit', type=int, default=300, help='Record max per run (0 = illimitato)')
    p.add_argument('--delay', type=float, default=1.1, help='Secondi fra richieste')
    p.add_argument('--retry-days', type=float, default=30)
    args = p.parse_args()
    records = load_enriched()
    now = int(time.time())
    targets = []
    for key, rec in records.items():
        tmdb = rec.get('tmdb') or {}
        if tmdb.get('backdrop') and tmdb.get('match') is not False:
            continue
        old = rec.get('anilistArtwork') or {}
        if old.get('banner'):
            continue
        if now - old.get('checkedAt', 0) < args.retry_days * 86400:
            continue
        aid, mal = rec.get('anilistId'), rec.get('malId')
        if not (str(aid or '').isdigit() and int(aid) > 0) and not (str(mal or '').isdigit() and int(mal) > 0):
            continue
        targets.append((key, rec))
    targets.sort(key=lambda x: (0 if (x[1].get('tmdb') or {}).get('match') is False else 1, int(x[0])))
    if args.limit > 0:
        targets = targets[:args.limit]
    session, cache, dirty = requests.Session(), {}, set()
    try:
        for n, (key, rec) in enumerate(targets, 1):
            aid, mal = rec.get('anilistId'), rec.get('malId')
            variables = {'id': int(aid)} if str(aid or '').isdigit() and int(aid) > 0 else {'mal': int(mal)}
            ck = tuple(variables.items())
            if ck not in cache:
                response = session.post(URL, json={'query': QUERY, 'variables': variables}, timeout=25)
                if response.status_code == 429:
                    print('[anilist] Limite richieste raggiunto: checkpoint e ripresa al prossimo run.', flush=True)
                    break
                if response.status_code == 404:
                    cache[ck] = None
                else:
                    response.raise_for_status()
                    result = response.json()
                    if result.get('errors'):
                        raise RuntimeError('AniList GraphQL error; interrotto senza marcare il record come assente')
                    cache[ck] = (result.get('data') or {}).get('Media')
                if args.delay:
                    time.sleep(args.delay)
            media = cache[ck] or {}
            # Se entrambi gli ID sono disponibili, rifiuta una risposta incoerente.
            if mal and media.get('idMal') and str(media['idMal']) != str(mal):
                print(f'[anilist] ID incoerente per {key}; saltato', flush=True)
                continue
            banner = media.get('bannerImage')
            if banner and not banner.startswith('https://s4.anilist.co/'):
                banner = None
            rec['anilistArtwork'] = {'anilistId': media.get('id'), 'banner': banner, 'checkedAt': now}
            dirty.add(int(key) // SHARD_SIZE)
            if n % 50 == 0:
                flush_dirty(records, dirty)
                print(f'[anilist] {n}/{len(targets)}', flush=True)
    finally:
        flush_dirty(records, dirty)
    print('[anilist] Checkpoint completato')

if __name__ == '__main__':
    main()
