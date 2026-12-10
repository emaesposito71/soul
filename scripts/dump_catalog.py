"""
dump_catalog.py - Fase 1: enumerazione completa del catalogo AnimeWorld.

Scarica tutte le pagine del filtro (ordine alfabetico), estrae le card
(id interno, slug, titolo, jtitle, copertina, badge DUB) e salva il
catalogo "grezzo" in data/cards.json.

Uso:
    python scripts/dump_catalog.py                  # dump completo
    python scripts/dump_catalog.py --pages-limit 3  # solo prime 3 pagine (test)
    python scripts/dump_catalog.py --resume         # riprende da checkpoint locale
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import CARDS_PATH, PROGRESS_PATH, ensure_dirs  # noqa: E402
from aw_client import AnimeWorldClient  # noqa: E402


def load_progress() -> dict:
    """Carica il checkpoint del dump (pagine completate + cards parziali)."""
    if PROGRESS_PATH.exists():
        try:
            with open(PROGRESS_PATH, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            pass
    return {"done_pages": [], "cards": []}


def save_progress(state: dict) -> None:
    tmp = PROGRESS_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    tmp.replace(PROGRESS_PATH)


def merge_cards(current: dict, new_cards: list) -> int:
    """Unisce le nuove card nel dict id->card; ritorna il numero di aggiunte."""
    added = 0
    for card in new_cards:
        key = str(card["id"])
        if key not in current:
            current[key] = card
            added += 1
        else:
            # aggiorna i campi leggeri (badge dub, titoli) senza perdere dati
            current[key].update({k: v for k, v in card.items() if v is not None})
    return added


def main() -> None:
    parser = argparse.ArgumentParser(description="Dump del catalogo AnimeWorld (card del filtro)")
    parser.add_argument("--pages-limit", type=int, default=0,
                        help="Elabora solo le prime N pagine (0 = tutte; per test)")
    parser.add_argument("--resume", action="store_true",
                        help="Riprende dal checkpoint data/.dump_progress.json se presente")
    parser.add_argument("--fresh", action="store_true",
                        help="Ignora il catalogo esistente e riparte da zero")
    parser.add_argument("--quiet", action="store_true", help="Output ridotto")
    args = parser.parse_args()

    ensure_dirs()
    client = AnimeWorldClient(verbose=not args.quiet)

    if not client.warm_up():
        print("[ERRORE] Impossibile raggiungere AnimeWorld (Cloudflare / domini)", file=sys.stderr)
        sys.exit(2)

    progress = load_progress() if args.resume else {"done_pages": [], "cards": []}
    cards_by_id: dict = {} if args.fresh else {str(c["id"]): c for c in progress["cards"]}
    done_pages: set = set(progress["done_pages"]) if args.resume else set()

    # Pagina 1: determina il numero totale di pagine (window.paginationMaxPage)
    print("[dump] Scarico la pagina 1 per determinare il totale delle pagine...")
    first = client.get_filter_page(1)
    max_page = first["max_page"]
    if args.pages_limit > 0:
        max_page = min(max_page, args.pages_limit)
    print(f"[dump] Pagine totali rilevate: {max_page}")

    if not args.fresh and not args.resume and CARDS_PATH.exists():
        # arricchisce il dump di oggi con le card gia' note (utile se il sito
        # ha problemi temporanei su qualche pagina)
        try:
            known = json.loads(CARDS_PATH.read_text(encoding="utf-8"))
            merge_cards(cards_by_id, known)
            print(f"[dump] Caricate {len(known)} card note da {CARDS_PATH.name}")
        except Exception:
            pass

    added_total = merge_cards(cards_by_id, first["cards"])
    done_pages.add(1)
    print(f"[dump] Pagina 1/{max_page}: +{len(first['cards'])} card "
          f"(totale note: {len(cards_by_id)})")

    checkpoint_every = 10
    failed_pages: list = []

    for page in range(2, max_page + 1):
        if page in done_pages:
            continue
        try:
            result = client.get_filter_page(page)
        except RuntimeError as exc:
            print(f"[dump] Pagina {page}: fallita ({exc})", file=sys.stderr)
            failed_pages.append(page)
            continue
        added = merge_cards(cards_by_id, result["cards"])
        added_total += added
        done_pages.add(page)
        if args.quiet:
            if page % 20 == 0 or page == max_page:
                print(f"[dump] {page}/{max_page} pagine, {len(cards_by_id)} card")
        else:
            print(f"[dump] Pagina {page}/{max_page}: +{added} card (totale: {len(cards_by_id)})")

        if page % checkpoint_every == 0:
            save_progress({"done_pages": sorted(done_pages), "cards": list(cards_by_id.values())})

    # ritento finale delle pagine fallite
    for page in list(failed_pages):
        try:
            result = client.get_filter_page(page)
            added = merge_cards(cards_by_id, result["cards"])
            done_pages.add(page)
            failed_pages.remove(page)
            print(f"[dump] Ritento pagina {page}: +{added} card")
            time.sleep(1)
        except RuntimeError:
            pass

    # salva il catalogo grezzo
    cards = sorted(cards_by_id.values(), key=lambda c: c["id"])
    CARDS_PATH.write_text(
        json.dumps(cards, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    if PROGRESS_PATH.exists():
        PROGRESS_PATH.unlink()  # dump completato: checkpoint non piu' necessario

    n_dub = sum(1 for c in cards if c.get("dub"))
    print()
    print(f"[dump] Completato: {len(cards)} anime unici "
          f"({n_dub} DUB / {len(cards) - n_dub} sub ITA)")
    if failed_pages:
        print(f"[dump] ATTENZIONE: {len(failed_pages)} pagine non recuperate: {failed_pages}",
              file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
