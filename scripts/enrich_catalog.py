"""
enrich_catalog.py - Fase 2: arricchimento incrementale del catalogo.

Per ogni anime nuovo (o "in corso" da aggiornare, o tutto con --full)
scarica la pagina /play/ e ne estrae i metadati completi: trama, studio,
generi, voto, durata, episodi, stato, visualizzazioni, trailer, malId,
anilistId, data di uscita e stagione.

I record sono salvati in shard su disco (data/enriched/shard_NN.json,
chiave = id AnimeWorld) cosi' il catalogo arricchito e' "state" committabile
nella repo e le run successive toccano solo i file modificati.

Il primo arricchimento completo NON avviene in una sola run: il parametro
--batch (default da ENRICH_BATCH, 1500) limita quante pagine /play/ scaricare
per volta, cosi' ogni run resta corta (importante su GitHub Actions) e committa
i progressi negli shard; la run successiva riprende da dove si era fermata.

Uso:
    python scripts/enrich_catalog.py               # nuovo + in corso, max batch
    python scripts/enrich_catalog.py --full        # ri-arricchisce tutto
    python scripts/enrich_catalog.py --limit 20    # testa solo 20 anime
    python scripts/enrich_catalog.py --batch 100   # max 100 schede questa run
    python scripts/enrich_catalog.py --batch 0     # nessun limite (sconsigliato su CI)
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import (  # noqa: E402
    CARDS_PATH,
    ENRICH_BATCH,
    ENRICHED_DIR,
    RE_ENRICH_ONGOING,
    SHARD_SIZE,
    ensure_dirs,
)
from aw_client import AnimeWorldClient  # noqa: E402

SHARD_PREFIX = "shard_"


# ---------------------------------------------------------------------------
# Gestione shard su disco
# ---------------------------------------------------------------------------


def shard_path(aw_id: int) -> Path:
    return ENRICHED_DIR / f"{SHARD_PREFIX}{aw_id // SHARD_SIZE:04d}.json"


def load_all_enriched() -> dict:
    """Carica tutti gli shard: ritorna {id_stringa: record}."""
    enriched: dict = {}
    for path in sorted(ENRICHED_DIR.glob(f"{SHARD_PREFIX}*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                enriched.update(data)
        except Exception as exc:
            print(f"[enrich] ATTENZIONE: shard corrotto {path.name}: {exc}", file=sys.stderr)
    return enriched


class ShardWriter:
    """Scrive gli shard a blocchi, solo quelli effettivamente modificati."""

    def __init__(self) -> None:
        self._dirty: set = set()

    def mark(self, aw_id: int) -> None:
        self._dirty.add(aw_id // SHARD_SIZE)

    def flush(self, enriched: dict) -> None:
        for shard_idx in sorted(self._dirty):
            path = ENRICHED_DIR / f"{SHARD_PREFIX}{shard_idx:04d}.json"
            subset = {
                k: v for k, v in enriched.items()
                if int(k) // SHARD_SIZE == shard_idx
            }
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(subset, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
            print(f"[enrich] Salvato {path.name} ({len(subset)} record)")
        self._dirty.clear()


# ---------------------------------------------------------------------------
# Logica di selezione e arricchimento
# ---------------------------------------------------------------------------


def record_is_ongoing(record: dict) -> bool:
    """True se l'anime e' in corso (stato 0) o non e' stato ancora classificato."""
    status = record.get("status") or {}
    return status.get("code") == 0 or status.get("code") is None


def build_record(card: dict, play_data: dict | None) -> dict:
    """Costruisce il record finale unendo card (sempre) e metadati /play/."""
    record = {
        "id": card["id"],
        "slug": card["slug"],
        "identifier": card["identifier"],
        "name": card.get("name"),
        "jtitle": card.get("jtitle"),
        "cover": card.get("cover"),
        "dub": bool(card.get("dub")),
        "awUrl": f"https://www.animeworld.ac/play/{card['slug']}.{card['identifier']}",
        "enriched": False,
        "enrichedAt": None,
    }
    if play_data is None:
        record["available"] = False
        return record
    record.update(play_data)
    # il badge DUB della card e' piu' affidabile dell'etichetta Audio:
    # la voce "Audio: Italiano" compare anche per gli ITA ex sub? no, ma
    # teniamo entrambe le fonti e le combiniamo.
    audio_ita = (play_data.get("audio") or "").strip().lower() == "italiano"
    record["dub"] = bool(card.get("dub")) or audio_ita
    record["available"] = True
    record["enriched"] = True
    record["enrichedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description="Arricchimento incrementale del catalogo")
    parser.add_argument("--full", action="store_true",
                        help="Ri-arricchisce tutti gli anime, anche gia' presenti")
    parser.add_argument("--limit", type=int, default=0,
                        help="Elabora al massimo N anime (0 = nessun limite)")
    parser.add_argument("--batch", type=int, default=ENRICH_BATCH,
                        help="Max pagine /play/ per questa run (default da "
                             "ENRICH_BATCH, 0 = nessun limite)")
    parser.add_argument("--quiet", action="store_true", help="Output ridotto")
    args = parser.parse_args()

    ensure_dirs()

    if not CARDS_PATH.exists():
        print("[ERRORE] data/cards.json non esiste: lancia prima dump_catalog.py",
              file=sys.stderr)
        sys.exit(1)

    cards = json.loads(CARDS_PATH.read_text(encoding="utf-8"))
    enriched = load_all_enriched()
    print(f"[enrich] Card totali: {len(cards)} | gia' arricchite: {len(enriched)}")

    # --- selezione dei target ---------------------------------------------
    # Due code separate: prima i NUOVI (riempiono il catalogo), poi gli "in
    # corso" da aggiornare (meno urgenti). Il batch limita il totale di questa
    # run per non superare il limite di tempo di GitHub Actions.
    new_targets: list = []
    refresh_targets: list = []
    skipped_done = 0
    for card in cards:
        aw_id = card["id"]
        key = str(aw_id)
        existing = enriched.get(key)
        if existing is not None and not args.full:
            if existing.get("available") is False:
                # pagina assente in passato: non riproviamo (solo con --full)
                skipped_done += 1
            elif RE_ENRICH_ONGOING and record_is_ongoing(existing):
                refresh_targets.append((card, existing))
            else:
                skipped_done += 1
            continue
        new_targets.append((card, existing))

    targets = new_targets + refresh_targets

    if args.limit > 0:
        targets = targets[: args.limit]
    capped = False
    if args.batch > 0 and len(targets) > args.batch:
        targets = targets[: args.batch]
        capped = True

    to_fetch = [t for t in targets if t[1] is None or not t[1].get("enriched")]
    to_refresh = [t for t in targets if t[1] is not None and t[1].get("enriched")]
    print(f"[enrich] Da scaricare: {len(to_fetch)} | da aggiornare (in corso): "
          f"{len(to_refresh)} | invariati: {skipped_done}")
    if capped:
        rimasti = len(new_targets) + len(refresh_targets) - len(targets)
        print(f"[enrich] Limite batch ({args.batch}): questa run si ferma qui, "
              f"~{rimasti} schede restano per le prossime run.")

    if not targets:
        print("[enrich] Nulla da fare.")
        return

    client = AnimeWorldClient(verbose=not args.quiet)
    if not client.warm_up():
        print("[ERRORE] Impossibile raggiungere AnimeWorld", file=sys.stderr)
        sys.exit(2)

    writer = ShardWriter()
    ok = failed = unavailable = 0
    started = time.time()
    total = len(targets)

    for idx, (card, existing) in enumerate(targets, 1):
        aw_id = card["id"]
        play_data = client.get_play(card["slug"], card["identifier"])
        if play_data is None:
            # pagina assente: se esisteva un record lo conservo, altrimenti
            # marco non disponibile per non riprovare a ogni run
            if existing is not None and existing.get("enriched"):
                enriched[str(aw_id)] = existing
                skipped_done += 1
            else:
                enriched[str(aw_id)] = build_record(card, None)
                unavailable += 1
            failed += 1
        else:
            record = build_record(card, play_data)
            # conserva campi extra eventualmente aggiunti in precedenza (es. tmdb)
            if existing:
                for field in ("tmdb", "tmdbAt", "artworkMapping", "anilistArtwork"):
                    if field in existing:
                        record[field] = existing[field]
            enriched[str(aw_id)] = record
            ok += 1
        writer.mark(aw_id)

        if not args.quiet and (idx % 25 == 0 or idx == total):
            rate = idx / max(time.time() - started, 1)
            eta = (total - idx) / max(rate, 0.01) / 60
            print(f"[enrich] {idx}/{total} ({rate:.1f} req/s, ETA ~{eta:.0f} min, "
                  f"ok={ok}, fail={failed})")

        # flush periodico: checkpoint ogni 250 schede
        if idx % 250 == 0:
            writer.flush(enriched)

    writer.flush(enriched)

    print()
    print(f"[enrich] Completato: {ok} arricchiti, {unavailable} non disponibili, "
          f"{failed} pagine assenti, {skipped_done} invariati")
    print(f"[enrich] Totale record su disco: {len(enriched)}")
    if capped:
        print("[enrich] Ferma per limite di batch: rilancia il comando (o aspetta "
              "la prossima run) per continuare da qui.")


if __name__ == "__main__":
    main()
