"""
Client HTTP per AnimeWorld con bypass Cloudflare, rate limiting,
retry con backoff e failover fra domini.

La protezione Cloudflare di AnimeWorld blocca i client "da script"
(TLS fingerprinting + challenge JS). curl_cffi impersona il fingerprint
TLS di Chrome, che in questo contesto basta per ottenere il 200; dove
serve, il client gestisce anche il cookie impostato via JavaScript e il
token CSRF presente nei meta tag della homepage.
"""

import json
import random
import re
import time
from typing import Any, Dict, List, Optional

from curl_cffi import requests as curl_requests

from config import (
    AW_BACKOFF,
    AW_DELAY,
    AW_DELAY_JITTER,
    AW_MAX_RETRIES,
    BASE_DOMAINS,
    BROWSER_IMPERSONATION,
    HTTP_TIMEOUT,
)

# ---------------------------------------------------------------------------
# Parser HTML (regex: strutture verificate su animeworld.ac a dicembre 2026)
# ---------------------------------------------------------------------------

RE_CSRF = re.compile(r'<meta[^>]+id="csrf-token"[^>]+content="([^"]+)"')
RE_JS_COOKIE = re.compile(r'document\.cookie\s*?=\s*?"(.+?)=(.+?)(\s*?;\s*?path=.+?)?"\s*?;')

# Card della griglia del filtro / az-list:
# <a href="/play/{slug}.{id}" class="poster" data-tip="api/tooltip/{aw_id}">
#   <img loading="lazy" src="{cover}" alt="{name}" />
# </a>
# <a href="/play/{slug}.{id}" data-jtitle="{jtitle}" class="name">{name}</a>
RE_CARD = re.compile(
    r'<a href="/play/([^".]+)\.([^"?]+)" class="poster" data-tip="api/tooltip/(\d+)">'
    r'\s*<img loading="lazy" src="([^"]+)" alt="([^"]*)"',
)
RE_CARD_NAME = re.compile(
    r'<a href="/play/([^".]+)\.([^"?]+)" data-jtitle="([^"]*)" class="name">([^<]+)</a>'
)
RE_DUB_BADGE = re.compile(r'<div class="dub">DUB</div>')

RE_PAGINATION_MAX = re.compile(r'window\.paginationMaxPage\s*=\s*parseInt\("(\d+)"\)')

# Blocco <dl class="meta"> della pagina /play/
RE_INFO_PAIR = re.compile(r'<dt[^>]*>([^<]+?):</dt>\s*<dd[^>]*>(.*?)</dd>', re.S)
RE_AVERAGE_VOTE = re.compile(r'<span id="average-vote">([^<]+)</span>')
RE_SEASON_LINK = re.compile(r'<a href="/filter\?season=([a-z]+)&(?:amp;)?year=(\d+)">')
RE_STATUS_LINK = re.compile(r'<a href="/filter\?status=(\d+)">([^<]+)</a>')
RE_GENRE_LINK = re.compile(r'<a href="/genre/([^"]+)">([^<]+)</a>')
RE_MAL_LINK = re.compile(r'myanimelist\.net/anime/(\d+)')
RE_ANILIST_LINK = re.compile(r'anilist\.co/anime/(\d+)')
RE_YOUTUBE = re.compile(r'(?:youtube\.com/(?:embed/|watch\?v=)|youtu\.be/)([\w-]{11})')
# Episodio: <li class="episode"><a data-episode-id="634" data-id="rUFze"
#   data-episode-num="1" ... href="/play/{slug}.{identifier}/rUFze">1</a>
# data-id e' l'identificatore dell'episodio: serve per costruire i link
# diretti /play/{slug}.{identifier}/{data-id} (player per episodio).
RE_EPISODE = re.compile(
    r'<li class="episode"><a[^>]*data-episode-id="(\d+)"[^>]*data-id="([^"]+)"'
    r'[^>]*data-episode-num="([^"]+)"[^>]*href="/play/([^"]+)"'
)
# fallback per markup senza data-episode-id
RE_EPISODE_MIN = re.compile(
    r'<li class="episode"><a[^>]*data-id="([^"]+)"[^>]*data-episode-num="([^"]+)"'
    r'[^>]*href="/play/([^"]+)"'
)
RE_H1_TITLE = re.compile(r'<h1[^>]*id="anime-title"[^>]*>(.*?)</h1>', re.S)
RE_DESC = re.compile(r'<div class="desc">(.*?)</div>', re.S)
RE_ERROR_404 = re.compile(r'Errore 404')

TAG_STRIP = re.compile(r"<[^>]+>")

# Mesi italiani per convertire "04 Luglio 2015" in data ISO
IT_MONTHS = {
    "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5, "giugno": 6,
    "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10, "novembre": 11, "dicembre": 12,
}


def strip_tags(html: str) -> str:
    """Rimuove i tag HTML e normalizza gli spazi."""
    return re.sub(r"\s+", " ", TAG_STRIP.sub(" ", html)).strip()


def parse_it_date(raw: str) -> Optional[str]:
    """
    Converte una data testuale italiana ("04 Luglio 2015") in ISO (2015-07-04).
    Ritorna None se non riconosciuta.
    """
    if not raw or raw.strip() in ("??", "?", "-"):
        return None
    m = re.match(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", raw.strip())
    if not m:
        # Solo anno (es. "2015")
        if re.match(r"^\d{4}$", raw.strip()):
            return f"{raw.strip()}-01-01"
        return None
    day, month_name, year = m.groups()
    month = IT_MONTHS.get(month_name.lower())
    if not month:
        return None
    return f"{year}-{month:02d}-{int(day):02d}"


def parse_int(raw: Any) -> Optional[int]:
    """Converte '47.541', '24 min/ep', '13' in int; None se impossibile."""
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw
    m = re.match(r"\s*([\d.,]+)", str(raw))
    if not m:
        return None
    num = m.group(1).replace(".", "").replace(",", "")
    try:
        return int(num)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class AnimeWorldClient:
    """Sessione HTTP verso AnimeWorld con gestione Cloudflare e retry."""

    def __init__(self, verbose: bool = True) -> None:
        self.verbose = verbose
        self.domain: Optional[str] = None
        self.session: Optional[curl_requests.Session] = None
        self._last_request_ts: float = 0.0
        self.request_count: int = 0

    # --- logging ----------------------------------------------------------

    def log(self, msg: str) -> None:
        if self.verbose:
            print(msg, flush=True)

    # --- infrastruttura ----------------------------------------------------

    def _polite_delay(self) -> None:
        """Ritardo di cortesia fra le richieste (rate limiting)."""
        elapsed = time.time() - self._last_request_ts
        target = AW_DELAY + random.uniform(0, AW_DELAY_JITTER)
        if elapsed < target:
            time.sleep(target - elapsed)
        self._last_request_ts = time.time()
        self.request_count += 1

    def _new_session(self, domain: str) -> curl_requests.Session:
        # l'impersonazione attiva automaticamente HTTP/2 (fingerprint Chrome)
        s = curl_requests.Session(impersonate=BROWSER_IMPERSONATION)
        s.headers.update(
            {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
            }
        )
        s.base_url = f"https://{domain}/"
        return s

    def warm_up(self) -> bool:
        """
        Prova i domini in ordine finche' uno risponde 200 e diventa il dominio
        attivo. Estrae anche eventuale cookie JS e token CSRF.
        """
        for domain in BASE_DOMAINS:
            try:
                self.log(f"[aw] Provo il dominio https://{domain}/ ...")
                s = self._new_session(domain)
                r = s.get("/", timeout=HTTP_TIMEOUT)
                if r.status_code != 200:
                    self.log(f"[aw]   -> HTTP {r.status_code}, dominio scartato")
                    continue
                self._apply_challenge(s, r.text)
                # seconda prova per validare la sessione
                r2 = s.get("/", timeout=HTTP_TIMEOUT)
                if r2.status_code == 200:
                    self.session = s
                    self.domain = domain
                    self.log(f"[aw] Dominio attivo: {domain}")
                    return True
                self.log(f"[aw]   -> sessione non valida dopo warm-up ({r2.status_code})")
            except Exception as exc:  # rete / DNS / TLS
                self.log(f"[aw]   -> {type(exc).__name__}: {exc}")
        return False

    def _apply_challenge(self, session: curl_requests.Session, body: str) -> None:
        """Applica cookie JS e token CSRF trovati nel corpo della risposta."""
        m = RE_JS_COOKIE.search(body)
        if m:
            session.cookies.update({m.group(1): m.group(2)})
        m = RE_CSRF.search(body)
        if m:
            session.headers.update({"csrf-token": m.group(1)})

    # --- richieste ---------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, str]] = None,
        **kwargs: Any,
    ) -> Optional[curl_requests.Response]:
        """
        Richiesta con rate limiting, retry e backoff esponenziale.
        Su 403 ripete il warm-up (nuovo cookie/CSRF o nuovo dominio).
        Ritorna None se tutti i tentativi falliscono.
        """
        if self.session is None:
            if not self.warm_up():
                raise ConnectionError("Nessun dominio AnimeWorld raggiungibile")

        for attempt in range(AW_MAX_RETRIES):
            self._polite_delay()
            try:
                resp = self.session.request(
                    method,
                    path,
                    params=params,
                    timeout=HTTP_TIMEOUT,
                    allow_redirects=True,
                    **kwargs,
                )
            except Exception as exc:
                self.log(f"[aw] {method} {path} errore di rete: {type(exc).__name__}")
                if attempt < AW_MAX_RETRIES - 1:
                    time.sleep(AW_BACKOFF[min(attempt, len(AW_BACKOFF) - 1)])
                    continue
                return None

            if resp.status_code == 200:
                return resp

            self.log(f"[aw] {method} {path} -> HTTP {resp.status_code} (tentativo {attempt + 1})")

            if resp.status_code in (403, 429, 503):
                # blocco Cloudflare / rate limit: refresh della sessione
                time.sleep(AW_BACKOFF[min(attempt, len(AW_BACKOFF) - 1)])
                if not self.warm_up():
                    continue
                # la sessione potrebbe aver cambiato dominio: ricomincia il ciclo
                continue

            # altri codici (404 ecc.): non serve riprovare all'infinito
            if resp.status_code in (404, 410):
                return resp
            if attempt < AW_MAX_RETRIES - 1:
                time.sleep(AW_BACKOFF[min(attempt, len(AW_BACKOFF) - 1)])

        return None

    # --- API di alto livello ------------------------------------------------

    def get_filter_page(self, page: int) -> Dict[str, Any]:
        """
        Scarica una pagina del filtro (ordine alfabetico) e ritorna:
        {"max_page": int, "cards": [{id, slug, identifier, cover, alt, jtitle, name, dub}]}
        """
        resp = self.request("GET", "/filter", params={"keyword": "", "order": "1", "page": str(page)})
        if resp is None or resp.status_code != 200:
            raise RuntimeError(f"Filter pagina {page}: richiesta fallita")

        html = resp.text
        m = RE_PAGINATION_MAX.search(html)
        max_page = int(m.group(1)) if m else page

        cards: Dict[str, Dict[str, Any]] = {}
        for slug, identifier, aw_id, cover, alt in RE_CARD.findall(html):
            cards[aw_id] = {
                "id": int(aw_id),
                "slug": slug,
                "identifier": identifier,
                "cover": cover,
                "name": alt,
                "dub": False,
            }
        # nomi mostrati + titoli giapponesi (romanizzati), chiave slug.identifier
        for slug, identifier, jtitle, name in RE_CARD_NAME.findall(html):
            key = next(
                (k for k, v in cards.items() if v["slug"] == slug and v["identifier"] == identifier),
                None,
            )
            if key:
                cards[key]["jtitle"] = jtitle
                cards[key]["name"] = name
        # badge DUB: e' dentro il blocco <a class="poster"> della card; per
        # semplicita' segmentiamo l'html per card
        segments = re.split(r'(?=<a href="/play/)', html)
        for seg in segments:
            m2 = RE_CARD.search(seg)
            if m2 and RE_DUB_BADGE.search(seg):
                cards[m2.group(3)]["dub"] = True

        return {"max_page": max_page, "cards": list(cards.values())}

    def get_play(self, slug: str, identifier: str) -> Optional[Dict[str, Any]]:
        """
        Scarica la pagina /play/{slug}.{identifier} e ne estrae i metadati.
        Ritorna None se la pagina non esiste (404).
        """
        resp = self.request("GET", f"/play/{slug}.{identifier}")
        if resp is None or resp.status_code != 200:
            return None
        html = resp.text
        if RE_ERROR_404.search(html):
            return None
        return self.parse_play_html(html)

    def parse_play_html(self, html: str) -> Dict[str, Any]:
        """Estrae tutti i metadati dal HTML di una pagina /play/."""
        # --- blocco info isolato: dalla prima <dl class="meta"> alla trama ---
        # (fuori da questo blocco ci sono sidebar/dropdown con generi, stati e
        #  stagioni di TUTTO il sito: non vanno catturati)
        dl_start = html.find('<dl class="meta')
        desc_start = html.find('<div class="desc">')
        if dl_start == -1:
            dl_start = 0
        if desc_start == -1 or desc_start < dl_start:
            desc_start = len(html)
        info_block = html[dl_start:desc_start]

        info: Dict[str, str] = {}
        for key, value in RE_INFO_PAIR.findall(info_block):
            info[key.strip()] = strip_tags(value)

        vote = None
        mv = RE_AVERAGE_VOTE.search(html)
        if mv:
            try:
                vote = float(mv.group(1).replace(",", "."))
            except ValueError:
                vote = None

        season = None
        year = None
        ms = RE_SEASON_LINK.search(info_block)
        if ms:
            season, year = ms.group(1), int(ms.group(2))

        status_code = None
        status_name = None
        mst = RE_STATUS_LINK.search(info_block)
        if mst:
            status_code = int(mst.group(1))
            status_name = mst.group(2).strip()

        genres = [{"slug": g[0], "name": g[1].strip()} for g in RE_GENRE_LINK.findall(info_block)]
        # deduplica mantenendo l'ordine
        seen = set()
        genres = [g for g in genres if not (g["slug"] in seen or seen.add(g["slug"]))]

        episodes: List[Dict[str, Any]] = []
        seen_eps = set()

        def add_episode(ep_id: str, num: str) -> None:
            if num in seen_eps:  # stesso episodio su piu' server: vale il primo
                return
            seen_eps.add(num)
            episodes.append({"n": num, "id": ep_id})

        for _ep_row_id, ep_id, num, _href in RE_EPISODE.findall(html):
            add_episode(ep_id, num)
        if not episodes:  # markup alternativo senza data-episode-id
            for ep_id, num, _href in RE_EPISODE_MIN.findall(html):
                add_episode(ep_id, num)
        episodes.sort(key=lambda e: float(e["n"]) if re.match(r"^\d+(\.\d+)?$", e["n"]) else float("inf"))

        episodes_numbers = [e["n"] for e in episodes]

        mal_id = RE_MAL_LINK.search(html)
        anilist_id = RE_ANILIST_LINK.search(html)
        yt = RE_YOUTUBE.search(html)
        h1 = RE_H1_TITLE.search(html)
        desc = RE_DESC.search(html)

        data_uscita = info.get("Data di Uscita", "")
        release_iso = parse_it_date(data_uscita)

        return {
            "name": strip_tags(h1.group(1)) if h1 else None,
            "category": info.get("Categoria"),
            "audio": info.get("Audio"),
            "releaseDateRaw": data_uscita or None,
            "releaseDate": release_iso,
            "year": year or (int(info.get("Data di Uscita", "")[-4:]) if re.match(r".*\d{4}$", info.get("Data di Uscita", "")) else None),
            "season": season,
            "studio": info.get("Studio") or None,
            "genres": genres,
            "vote": vote,
            "episodeRunTime": parse_int(info.get("Durata", "")),
            "episodesDeclared": parse_int(info.get("Episodi", "")),
            "episodes": episodes,           # [{n: "1", id: "rUFze"}, ...]
            "episodesNumbers": episodes_numbers,  # ["1", "2", ...] (compatibilita')
            "status": {"code": status_code, "name": status_name} if status_code is not None else None,
            "views": parse_int(info.get("Visualizzazioni", "")),
            "plot": strip_tags(desc.group(1)) if desc else None,
            "trailer": f"https://www.youtube.com/watch?v={yt.group(1)}" if yt else None,
            "malId": int(mal_id.group(1)) if mal_id else None,
            "anilistId": int(anilist_id.group(1)) if anilist_id else None,
        }

    def get_tooltip(self, aw_id: int) -> Optional[str]:
        """Scarica lo snippet tooltip (HTML) di un anime per id interno."""
        resp = self.request("GET", f"/api/tooltip/{aw_id}")
        if resp is None or resp.status_code != 200:
            return None
        return resp.text

    def search(self, keyword: str) -> List[Dict[str, Any]]:
        """
        API interna di ricerca (max ~5 risultati): utile per query puntuali,
        NON per l'enumerazione del catalogo.
        """
        resp = self.request("POST", "/api/search/v2/", params={"keyword": keyword})
        if resp is None or resp.status_code != 200:
            return []
        try:
            data = resp.json()
        except Exception:
            return []
        return data.get("animes", [])
