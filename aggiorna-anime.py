#!/usr/bin/env python3
"""Crea e aggiorna il file anime.json con il catalogo di AnimeUnity.

Uso:
    python3 aggiorna-anime.py                  # aggiorna anime.json nella cartella corrente
    python3 aggiorna-anime.py --tutto          # riscarica le liste degli episodi di tutti gli anime
    python3 aggiorna-anime.py --senza-episodi  # solo il catalogo, senza liste degli episodi

anime.json è una lista di anime ordinata per identificativo, con un anime per riga.
Ogni voce contiene i dati che il sito pubblica nel suo archivio (titoli, anno, tipo,
trama, generi, immagini, varianti per lingua con il numero di episodi) e in più:

    episodes          elenco degli episodi, ognuno con i video disponibili per lingua
    episodes_updated  data e ora (UTC) dell'ultimo scaricamento degli episodi

Per non ripetere ogni giorno migliaia di richieste, le liste degli episodi vengono
riscaricate solo per gli anime il cui numero di episodi è cambiato rispetto al file
del giorno prima; con --tutto si riscaricano tutte.

Il sito blocca le reti dei data center: se lo script si ferma con «HTTP 403» vuol
dire che la rete da cui gira è bloccata.

Lo script usa solo la libreria standard di Python 3.8 o successivo.
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html import unescape
from http.cookiejar import CookieJar
from pathlib import Path

BASE_PREDEFINITO = "https://animeunity.cx"
# Il sito rifiuta i client con identificativi generici: si usa quello di un browser.
# Si può cambiare con --user-agent.
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
TAG = re.compile(r"<[^>]+>")
SPAZI = re.compile(r"\s+")
CAMPI_TESTO = {"title", "title_eng", "title_ja", "title_native", "plot", "description", "synopsis", "name", "file_name"}
PASSO_EPISODI = 120
MASSIMO_EPISODI = 6000


class Errore(Exception):
    """Errore durante la lettura del sito."""


class Blocco(Errore):
    """Il sito ha rifiutato la richiesta perché la rete è bloccata."""


class NonTrovato(Errore):
    """Il sito ha risposto 404."""


def dettaglio_blocco(corpo):
    """Spiegazione breve del rifiuto, presa dalla risposta del sito."""
    try:
        dati = json.loads(corpo)
        if isinstance(dati, dict) and dati.get("detail"):
            return str(dati["detail"])
    except (ValueError, TypeError):
        pass
    match = re.search(r"<title>(.*?)</title>", corpo, re.S | re.I)
    return match.group(1).strip() if match else "accesso negato"


class Client:
    """Legge l'API del sito una richiesta alla volta, con una pausa tra l'una e l'altra."""

    def __init__(self, base, user_agent=UA, pausa=0.4):
        self.base = base.rstrip("/")
        self.pausa = pausa
        self.debug = False
        self.mostrato = False
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        self.headers = {
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Accept-Language": "it-IT,it;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
        }

    def leggi(self, path, params=None):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        ultimo = None
        for tentativo in range(4):
            try:
                richiesta = urllib.request.Request(url, headers=self.headers)
                with self.opener.open(richiesta, timeout=40) as risposta:
                    corpo = risposta.read().decode("utf-8", "replace")
                if self.pausa:
                    time.sleep(self.pausa)
                return json.loads(corpo)
            except urllib.error.HTTPError as e:
                corpo = e.read().decode("utf-8", "replace")
                if e.code == 403:
                    raise Blocco(dettaglio_blocco(corpo)) from None
                if e.code == 404:
                    raise NonTrovato(f"{url}: HTTP 404") from None
                if e.code in (429, 500, 502, 503, 504) and tentativo < 3:
                    ultimo = f"HTTP {e.code}"
                    attesa = 3 * (tentativo + 1)
                    print(f"   {ultimo}, riprovo tra {attesa} secondi…", file=sys.stderr)
                    time.sleep(attesa)
                    continue
                raise Errore(f"{url}: HTTP {e.code} {corpo[:200]}") from None
            except urllib.error.URLError as e:
                raise Errore(f"{url}: connessione fallita ({e.reason})") from None
            except json.JSONDecodeError:
                raise Errore(f"{url}: la risposta non è JSON (il sito ha mostrato una pagina di verifica?)") from None
        raise Errore(f"{url}: {ultimo} anche dopo i tentativi")


def records(dati):
    """Elenco delle voci di una pagina dell'archivio."""
    if not isinstance(dati, dict):
        return []
    data = dati.get("data")
    if isinstance(data, dict):
        data = data.get("data")
    return data if isinstance(data, list) else []


def pagine(client, max_pagine):
    """Scorre le pagine dell'archivio una dopo l'altra."""
    pagina = 1
    while pagina <= max_pagine:
        dati = client.leggi("/api/archive", {"page": pagina})
        voci = records(dati)
        yield pagina, dati, voci
        if not voci:
            return
        pager = dati.get("data") if isinstance(dati.get("data"), dict) else dati
        ultima = pager.get("last_page") if isinstance(pager, dict) else None
        if isinstance(ultima, int) and pagina >= ultima:
            return
        pagina += 1


def testo(valore):
    """Testo semplice: senza codici HTML né spazi doppi."""
    t = re.sub(r"(?i)<br\s*/?>", " ", valore)
    t = TAG.sub("", t)
    t = unescape(t).replace("\u00a0", " ")
    return SPAZI.sub(" ", t).strip()


def intero(valore):
    try:
        return int(valore)
    except (TypeError, ValueError):
        return 0


def pulisci(valore, chiave=None):
    """Ripulisce un dato del sito: testi senza HTML, niente campi vuoti."""
    if isinstance(valore, dict):
        out = {}
        for k, v in valore.items():
            if k == "imageurl" and isinstance(valore.get("images"), dict):
                continue  # vecchio campo, sostituito da images
            p = pulisci(v, k)
            if p not in (None, "", [], {}):
                out[k] = p
        return out
    if isinstance(valore, list):
        out = []
        for v in valore:
            p = pulisci(v, chiave)
            if p not in (None, "", [], {}):
                out.append(p)
        return out
    if isinstance(valore, str):
        return testo(valore) if chiave in CAMPI_TESTO else valore.strip()
    return valore


def episodi(client, anime_id):
    """Elenco degli episodi di un anime, con i video disponibili per ogni lingua."""
    out = []
    visti = set()
    inizio = 1
    while inizio <= MASSIMO_EPISODI:
        fine = inizio + PASSO_EPISODI - 1
        try:
            dati = client.leggi(f"/api/anime/{anime_id}/episodes", {"start": inizio, "end": fine})
        except NonTrovato:
            return out  # l'anime non ha episodi
        lista = dati.get("episodes") if isinstance(dati, dict) else None
        if not isinstance(lista, list) or not lista:
            break
        if client.debug and not client.mostrato:
            client.mostrato = True
            print("campione di un episodio: " + json.dumps(lista[0], ensure_ascii=False)[:1200], flush=True)
        chiave = lista[0].get("id") if isinstance(lista[0], dict) else None
        if chiave in visti:
            break  # il sito ha rimandato gli stessi episodi: ci si ferma
        visti.add(chiave)
        out.extend(pulisci(ep) for ep in lista if isinstance(ep, dict))
        if len(lista) < PASSO_EPISODI:
            break
        inizio = fine + 1
    out.sort(key=lambda e: (intero(e.get("number")) or 10 ** 9, str(e.get("number") or "")))
    return out


def carica_precedente(path):
    """Voci del file anime.json già presente, per id."""
    try:
        dati = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(dati, list):
        return {}
    return {r["id"]: r for r in dati if isinstance(r, dict) and isinstance(r.get("id"), int)}


def conteggio(record):
    """Numero di episodi per lingua: se cambia, la lista degli episodi va riscaricata."""
    return tuple(sorted(
        (str(v.get("language") or ""), intero(v.get("episodes_count")))
        for v in record.get("variants") or [] if isinstance(v, dict)
    ))


def scrivi(path, lista):
    """Scrive la lista in JSON, con un anime per riga così le differenze restano leggibili."""
    righe = [json.dumps(voce, ensure_ascii=False, separators=(",", ":")) for voce in lista]
    path.write_text("[\n" + ",\n".join(righe) + "\n]\n", encoding="utf-8")
    return path.stat().st_size


def main():
    parser = argparse.ArgumentParser(description="Aggiorna anime.json con il catalogo di AnimeUnity.")
    parser.add_argument("--file", default="anime.json", help="percorso del file da aggiornare")
    parser.add_argument("--base", default=BASE_PREDEFINITO, help="indirizzo del sito")
    parser.add_argument("--tutto", action="store_true", help="riscarica le liste degli episodi di tutti gli anime")
    parser.add_argument("--senza-episodi", action="store_true", help="salva solo il catalogo, senza liste degli episodi")
    parser.add_argument("--debug", action="store_true", help="stampa un campione dei dati grezzi del sito")
    parser.add_argument("--pagine", type=int, default=5000, help="numero massimo di pagine dell'archivio")
    parser.add_argument("--pausa", type=float, default=0.4, help="secondi di attesa tra una richiesta e l'altra")
    parser.add_argument("--user-agent", default=UA, help="identificativo del client inviato al sito")
    args = parser.parse_args()

    client = Client(args.base, args.user_agent, args.pausa)
    client.debug = args.debug
    percorso = Path(args.file)
    precedente = carica_precedente(percorso)

    # 1) il catalogo
    catalogo = []
    try:
        precedente_id = None
        for pagina, dati, voci in pagine(client, args.pagine):
            if not voci:
                break
            primo = voci[0].get("id") if isinstance(voci[0], dict) else None
            if primo is not None and primo == precedente_id:
                print(f"   pagina {pagina}: uguale alla precedente, mi fermo", file=sys.stderr)
                break
            precedente_id = primo
            if args.debug and pagina == 1:
                print("campione di un anime: " + json.dumps(voci[0], ensure_ascii=False)[:1500], flush=True)
            for voce in voci:
                if not isinstance(voce, dict) or not intero(voce.get("id")):
                    continue
                pulita = pulisci(voce)
                pulita["id"] = intero(voce.get("id"))
                if isinstance(pulita.get("type"), str):
                    pulita["type"] = pulita["type"].lower()
                catalogo.append(pulita)
            pager = dati.get("data") if isinstance(dati.get("data"), dict) else dati
            totale = pager.get("last_page") if isinstance(pager, dict) else None
            print(f"pagina {pagina}: {len(voci)} anime (totale {len(catalogo)}" + (f" di {totale} pagine)" if totale else ")"), flush=True)
        if not catalogo:
            raise Errore("l'archivio non ha restituito nessun anime")
    except Blocco as e:
        print("ERRORE: AnimeUnity ha rifiutato la richiesta (HTTP 403).", file=sys.stderr)
        print(f"       Dettaglio del sito: {e}", file=sys.stderr)
        print("       La rete da cui gira lo script è bloccata: va lanciato da una connessione domestica.", file=sys.stderr)
        raise SystemExit(2)
    except Errore as e:
        print(f"ERRORE: {e}", file=sys.stderr)
        raise SystemExit(1)

    # 2) gli episodi: solo quelli da aggiornare
    if not args.senza_episodi:
        adesso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        da_scaricare = []
        for voce in catalogo:
            vecchia = precedente.get(voce["id"])
            if (not args.tutto and vecchia and vecchia.get("episodes_updated")
                    and isinstance(vecchia.get("episodes"), list) and conteggio(vecchia) == conteggio(voce)):
                voce["episodes"] = vecchia["episodes"]
                voce["episodes_updated"] = vecchia["episodes_updated"]
            else:
                da_scaricare.append(voce)
        print(f"episodi da scaricare: {len(da_scaricare)} su {len(catalogo)} anime", flush=True)
        avvisi = 0
        for i, voce in enumerate(da_scaricare, 1):
            try:
                voce["episodes"] = episodi(client, voce["id"])
                voce["episodes_updated"] = adesso
            except Blocco as e:
                print(f"ATTENZIONE: il sito ha bloccato le richieste agli episodi ({e}).", file=sys.stderr)
                print("           Mi fermo: gli episodi degli altri anime restano quelli del file precedente.", file=sys.stderr)
                avvisi += 1
                break
            except Errore as e:
                print(f"   episodi dell'anime {voce['id']}: {e}", file=sys.stderr)
                avvisi += 1
            if i % 100 == 0 or i == len(da_scaricare):
                print(f"episodi: {i}/{len(da_scaricare)}", flush=True)
        # chi non ha episodi aggiornati tiene quelli del file precedente, se c'erano
        for voce in catalogo:
            if "episodes" in voce:
                continue
            vecchia = precedente.get(voce["id"])
            if vecchia and isinstance(vecchia.get("episodes"), list):
                voce["episodes"] = vecchia["episodes"]
                voce["episodes_updated"] = vecchia.get("episodes_updated") or ""
            else:
                voce["episodes"] = []
                voce["episodes_updated"] = ""
        if avvisi:
            print(f"ATTENZIONE: {avvisi} anime con episodi non aggiornati.", file=sys.stderr)

    # 3) un anime per id, in ordine di id
    visti = set()
    unici = []
    for voce in sorted(catalogo, key=lambda v: v["id"]):
        if voce["id"] in visti:
            continue
        visti.add(voce["id"])
        unici.append(voce)

    dimensione = scrivi(percorso, unici)
    con_episodi = sum(1 for v in unici if v.get("episodes"))
    print(f"{percorso}: {len(unici)} anime, {dimensione / 1e6:.2f} MB" + (f", {con_episodi} con episodi" if not args.senza_episodi else ""))


if __name__ == "__main__":
    main()
