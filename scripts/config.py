"""
Configurazione centrale del progetto AnimeWorld Catalog.

Tutti i valori regolabili possono essere sovrascritti tramite variabili
d'ambiente (lette al momento dell'import). Il percorso base del progetto
viene determinato dalla posizione di questo file (scripts/../).
"""

import os
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Percorsi
# ---------------------------------------------------------------------------

# scripts/ e' la cartella di questo file; la root e' il suo genitore
SCRIPTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPTS_DIR.parent

DATA_DIR = PROJECT_ROOT / "data"
ENRICHED_DIR = DATA_DIR / "enriched"
CARDS_PATH = DATA_DIR / "cards.json"          # catalogo "grezzo" dalle card del filtro
PROGRESS_PATH = DATA_DIR / ".dump_progress.json"  # checkpoint per il dump (non committato)

# Output generati (root del progetto)
CATALOG_JSON_PATH = PROJECT_ROOT / "catalog.json"
PLAYLIST_JSON_PATH = PROJECT_ROOT / "anime_playlist.json"
PLAYLIST_M3U_PATH = PROJECT_ROOT / "catalog.m3u8"

# ---------------------------------------------------------------------------
# Rete / AnimeWorld
# ---------------------------------------------------------------------------

# Domini ufficiali provati in ordine fino a quando uno risponde.
# AnimeWorld cambia periodicamente dominio; l'elenco e' aggiornabile qui.
BASE_DOMAINS = [
    "www.animeworld.ac",
    "www.animeworld.so",
    "animeworld.cc",
    "animeworld.italy",
]

# Timeout HTTP (secondi): (connect, read)
HTTP_TIMEOUT = (10, 30)

# Impersonazione browser per bypassare la protezione Cloudflare
BROWSER_IMPERSONATION = "chrome124"

# Ritardo politesse fra le richieste verso AnimeWorld (secondi).
# NON abbassarlo troppo: Cloudflare blocchera' l'IP.
AW_DELAY = float(os.getenv("AW_DELAY", "0.4"))
AW_DELAY_JITTER = float(os.getenv("AW_DELAY_JITTER", "0.2"))

# Tentativi per richiesta e backoff esponenziale (secondi)
AW_MAX_RETRIES = int(os.getenv("AW_MAX_RETRIES", "4"))
AW_BACKOFF = [2, 8, 20, 60]

# ---------------------------------------------------------------------------
# Enrichment
# ---------------------------------------------------------------------------

# Re-arricchisce anche gli anime gia' presenti ma "in corso" (stato 0),
# per aggiornare numero episodi e stato. Con AW_FULL=1 si ri-arricchisce tutto.
RE_ENRICH_ONGOING = os.getenv("RE_ENRICH_ONGOING", "1") not in ("0", "false", "False", "no")

# Numero massimo di pagine /play/ scaricate PER OGNI RUN (0 = nessun limite).
# Spezza il primo arricchimento completo (~7000 schede) in piu' run brevi:
# ogni run resta ben sotto il limite di GitHub Actions e committa i progressi
# negli shard; la run successiva riprende da dove si era fermata.
ENRICH_BATCH = int(os.getenv("ENRICH_BATCH", "1500"))

# Quante schede salvare per shard (file data/enriched/shard_NN.json)
SHARD_SIZE = int(os.getenv("SHARD_SIZE", "1000"))

# Chiave TMDB opzionale (l'originale usava il secret SECRET_API_KEY)
TMDB_API_KEY = os.getenv("SECRET_API_KEY") or os.getenv("TMDB_API_KEY") or ""
TMDB_LANG = os.getenv("TMDB_LANG", "it-IT")
TMDB_DELAY = float(os.getenv("TMDB_DELAY", "0.25"))
# Record TMDB per run: spezza il primo pass (~6900 titoli) in 2-3 run brevi.
# Ogni run committa i propri shard e la successiva riprende dai restanti.
TMDB_BATCH = int(os.getenv("TMDB_BATCH", "2500"))

# ---------------------------------------------------------------------------
# Titoli
# ---------------------------------------------------------------------------

# Suffissi di lingua/distribuzione nei titoli AnimeWorld che falsano il match
# TMDB e sporcano il titolo mostrato: "Naruto (ITA)", "Rossana (SUB-ITA)",
# "Frieren (CR)"... La web app mostra gia' ITA / Sub ITA come badge dedicato.
TITLE_SUFFIX_RE = re.compile(
    r"\s*\((?:sub[-\s]?ita|ita|dub|eng|jap|cr|netflix|first|clean|de|es|fr)\)\s*$",
    re.IGNORECASE,
)


def clean_title(title: str) -> str:
    """Toglie i suffissi "(ITA)", "(SUB-ITA)", "(CR)"... da un titolo."""
    return TITLE_SUFFIX_RE.sub("", title or "").strip()


# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------


def die(msg: str, code: int = 1) -> None:
    """Stampa un errore ed esce."""
    print(f"[ERRORE] {msg}", file=sys.stderr)
    sys.exit(code)


def ensure_dirs() -> None:
    """Crea le cartelle di lavoro se assenti."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ENRICHED_DIR.mkdir(parents=True, exist_ok=True)
