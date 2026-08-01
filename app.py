import os
import sys
import json
import ssl
import time
import certifi
import urllib.request
import urllib.parse
import urllib.error
from pathlib import Path
from flask import Flask, render_template, request, jsonify, redirect, url_for

# Mac-Fix: Python findet System-Zertifikate nicht, certifi liefert sie
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())


# --- Config-Handling --------------------------------------------------------
# Der API-Key liegt nicht mehr in einer .env-Datei (die gibt es im gebauten
# .app-Bundle nicht zum Editieren), sondern in einer config.json im
# Application-Support-Ordner des Users. Beim ersten Start ist die Datei leer
# und die App leitet auf /setup um.

def config_pfad() -> Path:
    """Pfad zur config.json — plattformabhängig.
    Mac:     ~/Library/Application Support/Literaturpruefer/config.json
    Windows: %APPDATA%/Literaturpruefer/config.json
    Linux:   ~/.config/Literaturpruefer/config.json
    """
    if sys.platform == "darwin":
        basis = Path.home() / "Library" / "Application Support" / "Literaturpruefer"
    elif sys.platform == "win32":
        basis = Path(os.environ.get("APPDATA", Path.home())) / "Literaturpruefer"
    else:
        basis = Path.home() / ".config" / "Literaturpruefer"
    basis.mkdir(parents=True, exist_ok=True)
    return basis / "config.json"


def config_laden() -> dict:
    pfad = config_pfad()
    if pfad.exists():
        try:
            return json.loads(pfad.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def config_speichern(daten: dict) -> None:
    config_pfad().write_text(json.dumps(daten, indent=2, ensure_ascii=False), encoding="utf-8")


def get_config():
    """Liest die Config bei jedem Aufruf neu — so wirkt das Speichern im Setup
    sofort, ohne dass die App neu gestartet werden muss."""
    cfg = config_laden()
    return (
        cfg.get("LANGDOCK_API_KEY"),
        cfg.get("LANGDOCK_AGENT_ID"),
        cfg.get("LANGDOCK_API_URL", "https://api.langdock.com/openai/eu/v1/chat/completions"),
    )


# --- Flask-Setup ------------------------------------------------------------
# PyInstaller entpackt Templates beim Start in einen temporären Ordner, den
# sys._MEIPASS liefert. Im normalen Entwicklungsbetrieb gibt es das Attribut
# nicht — dann nutzen wir den Projektordner.

def ressourcen_pfad(relativ: str) -> str:
    if getattr(sys, "frozen", False):
        return str(Path(sys._MEIPASS) / relativ)
    return str(Path(__file__).parent / relativ)


app = Flask(__name__, template_folder=ressourcen_pfad("templates"))


# --- Prompts ----------------------------------------------------------------

PARSER_SYSTEM_PROMPT = """Du bist ein Experte für wissenschaftliche Literaturangaben.
Deine Aufgabe: Extrahiere alle Literatureinträge aus dem gegebenen Text und gib sie als JSON-Array zurück.

Jeder Eintrag soll folgende Felder haben (leer lassen wenn nicht vorhanden):
{
  "autoren": "Nachname, Vorname; Nachname2, Vorname2",
  "titel": "Vollständiger Titel",
  "jahr": "2023",
  "verlag": "Verlagsname",
  "ort": "Erscheinungsort",
  "zeitschrift": "Zeitschriftenname falls Artikel",
  "band": "Band/Volume",
  "heft": "Heft/Issue",
  "seiten": "123-145",
  "doi": "10.xxxx/xxxxx",
  "isbn": "978-...",
  "url": "https://...",
  "typ": "buch|artikel|sammelband|online|sonstige"
}

Antworte NUR mit dem JSON-Array, ohne Erklärungen oder Markdown-Backticks.
Beispiel: [{"autoren": "Müller, Hans", "titel": "...", ...}, ...]"""

BEWERTUNGS_SYSTEM_PROMPT = """Du bist ein Experte für die Verifikation wissenschaftlicher Literaturangaben.
Du erhältst einen Originaleintrag und die Suchergebnisse aus drei bibliografischen Datenbanken:
- CrossRef (stark bei Zeitschriftenartikeln mit DOI, international)
- OpenAlex (breite akademische Abdeckung, international)
- DNB (Deutsche Nationalbibliothek — verbindlich für deutschsprachige Monografien und Sammelbände)

Jede Quelle liefert eine Liste von bis zu 3 Treffern unter dem Schlüssel "treffer".
Deine Aufgabe: Wähle pro Quelle den Treffer aus, der am besten zum Original passt
(oder keinen, falls keiner passt), und bewerte den Eintrag insgesamt.

Wichtig bei der Quellengewichtung:
- Für deutschsprachige Bücher und Sammelbände ist die DNB die maßgebliche Quelle.
  Wenn DNB einen passenden Treffer hat, gilt das als starker Beleg, auch wenn
  CrossRef/OpenAlex nichts finden.
- Für englischsprachige Zeitschriftenartikel sind CrossRef/OpenAlex maßgeblich.
- "Nichts gefunden" in allen drei Quellen ist ein starker Hinweis auf Halluzination,
  aber kein Beweis. Berücksichtige, ob der Titel plausibel klingt.

Antworte NUR mit einem JSON-Objekt:
{
  "status": "verifiziert|abweichung|nicht_gefunden",
  "konfidenz": 0.0-1.0,
  "gefundener_titel": "Titel des besten Treffers oder null",
  "ausgewaehlter_treffer": {"quelle": "CrossRef|OpenAlex|DNB", "index": 0} oder null,
  "abweichungen": ["Liste der gefundenen Abweichungen, falls vorhanden"],
  "hinweis": "Kurze Erklärung auf Deutsch (max. 1-2 Sätze)"
}

Status-Regeln:
- "verifiziert": Werk in mindestens einer Quelle eindeutig gefunden, Kernangaben (Autor, Titel, Jahr) stimmen
- "abweichung": Werk gefunden, aber Details weichen ab (Jahr, Verlag, Seiten etc.)
- "nicht_gefunden": Kein passendes Werk in einer der Quellen gefunden — wahrscheinlich halluziniert

Antworte NUR mit dem JSON-Objekt, ohne Erklärungen."""


# --- HTTP-Helfer ------------------------------------------------------------

def _get(url: str, params: dict = None, headers: dict = None, timeout: int = 10) -> dict:
    """Einfacher GET-Request mit urllib."""
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
        return json.loads(resp.read().decode())


def _post(url: str, payload: dict, headers: dict, timeout: int = 60) -> dict:
    """POST-Request mit urllib und Retry bei transienten 5xx-Fehlern.

    HTTP 500/502/503/504 sind klassische "vorübergehende Probleme" beim
    Server — meist reicht ein erneuter Versuch nach kurzer Wartezeit. Wir
    versuchen es bis zu 3-mal mit zunehmender Wartezeit, dann geben wir auf.
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    print(f"  [Langdock-Request: {len(data)} Bytes]", end="", flush=True)

    wartezeiten = [2, 5]  # Wartezeiten zwischen den Versuchen (Sekunden)
    versuche_total = len(wartezeiten) + 1  # 3 Versuche insgesamt

    for versuch in range(versuche_total):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", errors="replace")
            print(f"\n  [!] Langdock HTTP {e.code} (Versuch {versuch + 1}/{versuche_total}): {error_body[:300]}")
            # Bei 5xx-Fehlern retry, bei 4xx (Auth, Bad Request) sofort abbrechen
            if e.code >= 500 and versuch < len(wartezeiten):
                wartezeit = wartezeiten[versuch]
                print(f"  [Warte {wartezeit}s und versuche erneut …]", flush=True)
                time.sleep(wartezeit)
                continue
            raise
        except urllib.error.URLError as e:
            # Netzwerkprobleme (Timeout, DNS, Connection refused) — auch retry
            print(f"\n  [!] Netzwerkfehler (Versuch {versuch + 1}/{versuche_total}): {e}")
            if versuch < len(wartezeiten):
                wartezeit = wartezeiten[versuch]
                print(f"  [Warte {wartezeit}s und versuche erneut …]", flush=True)
                time.sleep(wartezeit)
                continue
            raise


def call_langdock(system_prompt: str, user_message: str) -> str:
    """Sendet eine Anfrage an den Langdock-Agenten."""
    api_key, agent_id, api_url = get_config()
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "LiteraturPruefer/1.0",
    }
    payload = {
        "model": agent_id if agent_id else "gpt-5.2",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message}
        ],
        "stream": False
    }

    data = _post(api_url, payload, headers)
    return data["choices"][0]["message"]["content"]


# --- Bibliografische APIs ---------------------------------------------------

def search_crossref(titel: str, autor: str, jahr: str) -> dict:
    """Sucht in der CrossRef-API. Gibt bis zu 3 Treffer als Liste zurück."""
    try:
        query = f"{titel} {autor}".strip()
        params = {"query": query, "rows": 3, "select": "title,author,published,DOI,publisher,container-title"}
        if jahr:
            try:
                params["filter"] = f"from-pub-date:{jahr},until-pub-date:{int(jahr)+1}"
            except ValueError:
                pass
        data = _get("https://api.crossref.org/works", params=params)
        items = data.get("message", {}).get("items", [])
        treffer = [
            {
                "titel": (item.get("title") or [""])[0],
                "autoren": "; ".join(
                    f"{a.get('family', '')}, {a.get('given', '')}"
                    for a in item.get("author", [])
                ),
                "jahr": str((item.get("published", {}).get("date-parts", [[""]]) or [[""]])[0][0]),
                "verlag": item.get("publisher", ""),
                "zeitschrift": (item.get("container-title") or [""])[0],
                "doi": item.get("DOI", ""),
            }
            for item in items[:3]
        ]
        return {"quelle": "CrossRef", "treffer": treffer}
    except Exception as e:
        return {"quelle": "CrossRef", "treffer": [], "fehler": str(e)}


def search_openalex(titel: str, autor: str) -> dict:
    """Sucht in der OpenAlex-API. Gibt bis zu 3 Treffer als Liste zurück."""
    try:
        query = f"{titel} {autor}".strip()
        params = {"search": query, "per-page": 3, "select": "title,authorships,publication_year,doi"}
        data = _get(
            "https://api.openalex.org/works",
            params=params,
            # Mit einer Kontaktadresse im User-Agent ("mailto:…") landet man in
            # OpenAlex' polite pool mit eigenen Rate-Limits; ohne läuft es über
            # das gemeinsame Kontingent — für den Einzelplatzbetrieb reicht das.
            headers={"User-Agent": "LiteraturPruefer/1.0"}
        )
        items = data.get("results", [])
        treffer = [
            {
                "titel": item.get("title") or "",
                "autoren": "; ".join(
                    a.get("author", {}).get("display_name", "")
                    for a in item.get("authorships", [])
                ),
                "jahr": str(item.get("publication_year") or ""),
                "doi": (item.get("doi") or "").replace("https://doi.org/", ""),
            }
            for item in items[:3]
        ]
        return {"quelle": "OpenAlex", "treffer": treffer}
    except Exception as e:
        return {"quelle": "OpenAlex", "treffer": [], "fehler": str(e)}


def search_dnb(titel: str, autor: str, jahr: str, verlag: str = "") -> dict:
    """Sucht in der Deutschen Nationalbibliothek über SRU.

    Strategie (zweistufig):
      1. Präzise Suche MIT Jahresfilter:
         tit all "Haupttitel" and per="Nachname" and jhr=JAHR
         Das Jahr grenzt so stark ein, dass die richtige Ausgabe meist auf
         Position 1 steht — auch bei vielübersetzten Klassikern, wo ohne
         Jahresfilter Dutzende Übersetzungen und Sekundärwerke davor liegen
         (Luhmann "Soziale Systeme": Erstauflage 1984 ist sonst Position 37
         von 38).
      2. Fallback OHNE Jahr, falls Stufe 1 nichts findet (z.B. wenn die
         zitierte Auflage in der DNB nicht unter exakt diesem Jahr geführt
         wird). Dann greift das clientseitige Verlags-Scoring über alle Jahre.

    Query-Syntax (manuell gegen das DNB-Portal verifiziert):
      - tit all "..."  → Phrasensuche im Titel (matcht MARC 245$a).
        Der "all"-Operator ist nötig; tit="..." allein greift nicht zuverlässig.
      - per="..."      → Person als Phrase (Autor/Beteiligte).
      - jhr=JAHR       → Erscheinungsjahr exakt.

    Clientseitiges Scoring (Tie-Break, v.a. relevant im Fallback ohne Jahr):
      +3  Verlag stimmt mit Originaleintrag überein — Übersetzungen erscheinen
          bei anderen Verlagen, Sekundärliteratur oft auch.
      +1  Autor als Hauptverfasser (MARC 100$a), nicht nur Mitwirkender (700).

    Wichtige MARC-Felder:
      245 = Titel ($a Haupttitel, $b Untertitel)
      100 = Hauptverfasser / 700 = weitere Beteiligte
      264 = Erscheinungsangabe (modern, RDA) — Fallback 260 (alt)
      020 = ISBN
    """
    import xml.etree.ElementTree as ET
    import re

    # --- Suchwerte vorbereiten ---
    haupttitel = ""
    if titel:
        # Auf den Haupttitel reduzieren (alles ab erstem . ! ? : abschneiden),
        # damit die Titel-Phrase gegen MARC 245$a matcht.
        haupttitel = re.split(r"[.!?:]", titel, maxsplit=1)[0].strip()
        haupttitel = haupttitel.replace('"', "").replace("=", "").strip()

    nachname = ""
    if autor:
        nachname = autor.split(";")[0].split(",")[0].strip()
        nachname = nachname.replace('"', "").replace("=", "")

    if not haupttitel and not nachname:
        return {"quelle": "DNB", "treffer": []}

    jahr_clean = jahr.strip() if jahr else ""
    if not jahr_clean.isdigit():
        jahr_clean = ""

    ns = {
        "srw": "http://www.loc.gov/zing/srw/",
        "marc": "http://www.loc.gov/MARC21/slim",
    }

    def baue_query(mit_jahr: bool) -> str:
        teile = []
        if haupttitel:
            teile.append(f'tit all "{haupttitel}"')
        if nachname:
            teile.append(f'per="{nachname}"')
        if mit_jahr and jahr_clean:
            teile.append(f"jhr={jahr_clean}")
        return " and ".join(teile)

    def verlag_normalisieren(v: str) -> str:
        """Bringt MARC-Verlagsangaben auf den Kernnamen für robusten Vergleich.
        DNB liefert oft "Suhrkamp Verlag KG", Eingaben sind kürzer."""
        if not v:
            return ""
        v = v.lower().strip().strip(",.;: ")
        for suffix in (" verlag kg", " verlag gmbh", " verlag ag",
                       " verlag", " gmbh", " kg", " ag", " & co"):
            if v.endswith(suffix):
                v = v[:-len(suffix)].strip()
        return v

    def subfield(rec, tag, code):
        el = rec.find(f'./marc:datafield[@tag="{tag}"]/marc:subfield[@code="{code}"]', ns)
        return el.text.strip() if el is not None and el.text else ""

    original_verlag_norm = verlag_normalisieren(verlag)

    def hole_und_parse(query: str) -> list:
        """Führt eine SRU-Anfrage aus und gibt eine nach Score sortierte
        Trefferliste (Top 3) zurück."""
        params = {
            "version": "1.1",
            "operation": "searchRetrieve",
            "query": query,
            "recordSchema": "MARC21-xml",
            "maximumRecords": "20",
        }
        url = "https://services.dnb.de/sru/dnb?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "LiteraturPruefer/1.0"})
        with urllib.request.urlopen(req, timeout=10, context=SSL_CONTEXT) as resp:
            xml_bytes = resp.read()

        root = ET.fromstring(xml_bytes)
        records = root.findall(".//marc:record", ns)

        treffer_mit_score = []
        for rec in records:
            haupttitel_t = subfield(rec, "245", "a")
            untertitel = subfield(rec, "245", "b")
            voller_titel = f"{haupttitel_t}: {untertitel}" if untertitel else haupttitel_t

            ort = subfield(rec, "264", "a") or subfield(rec, "260", "a")
            verlag_treffer = subfield(rec, "264", "b") or subfield(rec, "260", "b")
            jahr_treffer = subfield(rec, "264", "c") or subfield(rec, "260", "c")
            hauptautor_100 = subfield(rec, "100", "a")

            score = 0
            verlag_treffer_norm = verlag_normalisieren(verlag_treffer)
            if original_verlag_norm and verlag_treffer_norm:
                if (original_verlag_norm in verlag_treffer_norm
                        or verlag_treffer_norm in original_verlag_norm):
                    score += 3
            if hauptautor_100:
                score += 1

            treffer_mit_score.append((score, {
                "titel": voller_titel,
                "autoren": hauptautor_100,
                "jahr": jahr_treffer,
                "verlag": verlag_treffer,
                "ort": ort,
                "isbn": subfield(rec, "020", "a"),
                "_score": score,
            }))

        treffer_mit_score.sort(key=lambda x: x[0], reverse=True)
        return [t for _, t in treffer_mit_score[:3]]

    try:
        # Stufe 1: präzise Suche mit Jahr (falls Jahr vorhanden)
        if jahr_clean:
            treffer = hole_und_parse(baue_query(mit_jahr=True))
            if treffer:
                return {"quelle": "DNB", "treffer": treffer}
            # Stufe 2: Fallback ohne Jahr
            treffer = hole_und_parse(baue_query(mit_jahr=False))
            return {"quelle": "DNB", "treffer": treffer}
        else:
            # Kein Jahr im Eintrag — direkt ohne Jahresfilter suchen
            treffer = hole_und_parse(baue_query(mit_jahr=False))
            return {"quelle": "DNB", "treffer": treffer}

    except Exception as e:
        return {"quelle": "DNB", "treffer": [], "fehler": str(e)}


def pruefe_eintrag(eintrag: dict, nummer: int) -> dict:
    """Prüft einen einzelnen Literatureintrag.

    CrossRef, OpenAlex und DNB laufen parallel — sie hängen nicht voneinander ab,
    und so spart man je Eintrag rund 2/3 der Wartezeit gegenüber sequenziellem Aufruf.
    """
    from concurrent.futures import ThreadPoolExecutor

    titel = eintrag.get("titel", "")
    autor = eintrag.get("autoren", "")
    jahr = eintrag.get("jahr", "")
    verlag = eintrag.get("verlag", "")

    print(f"    [{nummer}] Suche (CrossRef + OpenAlex + DNB parallel) … ", end="", flush=True)
    with ThreadPoolExecutor(max_workers=3) as ex:
        fut_cr = ex.submit(search_crossref, titel, autor, jahr)
        fut_oa = ex.submit(search_openalex, titel, autor)
        fut_dnb = ex.submit(search_dnb, titel, autor, jahr, verlag)
        cr = fut_cr.result()
        oa = fut_oa.result()
        dnb = fut_dnb.result()

    print(
        f"→ CR:{len(cr.get('treffer', []))} "
        f"OA:{len(oa.get('treffer', []))} "
        f"DNB:{len(dnb.get('treffer', []))} Treffer"
    )

    # Diagnostik: jeweils ersten Treffer pro Quelle loggen, damit bei
    # merkwürdigen Bewertungen nachvollziehbar ist, was die APIs liefern.
    def _erster_titel(quelle: dict, mit_score: bool = False) -> str:
        if quelle.get("fehler"):
            return f"[FEHLER: {quelle['fehler'][:80]}]"
        treffer = quelle.get("treffer", [])
        if not treffer:
            return "(keine Treffer)"
        t = treffer[0]
        zeile = f"{(t.get('titel') or '')[:55]} — {(t.get('autoren') or '')[:30]} ({t.get('jahr') or ''})"
        if mit_score and "_score" in t:
            zeile = f"[Score {t['_score']}] " + zeile
        return zeile

    print(f"        CR:  {_erster_titel(cr)}")
    print(f"        OA:  {_erster_titel(oa)}")
    print(f"        DNB: {_erster_titel(dnb, mit_score=True)}")

    print(f"    [{nummer}] Bewertung … ", end="", flush=True)
    # _score-Feld ist interne Diagnostik — vor dem Versand an den LLM entfernen,
    # damit es im Prompt-Kontext nicht für Verwirrung sorgt.
    dnb_fuer_llm = dict(dnb)
    dnb_fuer_llm["treffer"] = [{k: v for k, v in t.items() if k != "_score"}
                                for t in dnb.get("treffer", [])]
    api_ergebnisse = json.dumps(
        {"original": eintrag, "crossref": cr, "openalex": oa, "dnb": dnb_fuer_llm},
        ensure_ascii=False, indent=2
    )
    bewertung_raw = call_langdock(BEWERTUNGS_SYSTEM_PROMPT, api_ergebnisse)
    print(f"→ Antwort erhalten ({len(bewertung_raw)} Zeichen)")

    try:
        bewertung = json.loads(bewertung_raw.strip())
    except json.JSONDecodeError:
        start = bewertung_raw.find("{")
        end = bewertung_raw.rfind("}") + 1
        if start >= 0 and end > start:
            bewertung = json.loads(bewertung_raw[start:end])
        else:
            bewertung = {
                "status": "fehler",
                "konfidenz": 0,
                "abweichungen": [],
                "hinweis": f"Parsing-Fehler: {bewertung_raw[:100]}"
            }

    status = bewertung.get("status", "?")
    konfidenz = int(bewertung.get("konfidenz", 0) * 100)
    print(f"    [{nummer}] Ergebnis  → {status.upper()} ({konfidenz}%)")

    return {
        **eintrag,
        **bewertung,
        "api_ergebnisse": {
            "crossref": cr,
            "openalex": oa,
            "dnb": dnb_fuer_llm,
        },
    }


# --- Routen -----------------------------------------------------------------

SETUP_HTML = """<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <title>Literaturprüfer — Einrichtung</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, sans-serif;
           max-width: 560px; margin: 60px auto; padding: 0 20px; color: #222; }
    h1 { font-size: 1.5em; }
    label { display: block; margin-top: 18px; font-weight: 600; font-size: 0.9em; }
    input { width: 100%; padding: 10px; margin-top: 6px;
            border: 1px solid #ccc; border-radius: 6px; font-size: 1em; box-sizing: border-box; }
    button { margin-top: 24px; padding: 10px 20px; font-size: 1em;
             background: #2563eb; color: white; border: none; border-radius: 6px; cursor: pointer; }
    button:hover { background: #1d4ed8; }
    .hinweis { background: #f3f4f6; padding: 12px 16px; border-radius: 6px;
               font-size: 0.9em; margin-top: 20px; line-height: 1.5; }
    .erfolg { background: #d1fae5; color: #065f46; padding: 16px; border-radius: 6px; }
  </style>
</head>
<body>
  <h1>Literaturprüfer — Einrichtung</h1>
  {nachricht}
  <form method="post">
    <label>Langdock API-Key
      <input name="api_key" value="{api_key}" placeholder="sk-langdock-..." required>
    </label>
    <label>Langdock Agent-ID (optional, sonst „gpt-5.2")
      <input name="agent_id" value="{agent_id}" placeholder="agent-...">
    </label>
    <label>API-URL (Standard belassen, wenn unklar)
      <input name="api_url" value="{api_url}">
    </label>
    <button type="submit">Speichern</button>
  </form>
  <div class="hinweis">
    Die Daten werden lokal gespeichert unter:<br>
    <code>{pfad}</code>
  </div>
  <script>
    // Heartbeat, damit die App während des Konfigurierens nicht stirbt
    setInterval(() => fetch('/api/heartbeat', { method: 'POST' }).catch(() => {}), 5000);
    fetch('/api/heartbeat', { method: 'POST' }).catch(() => {});
  </script>
</body>
</html>"""


@app.route("/setup", methods=["GET", "POST"])
def setup():
    nachricht = ""
    if request.method == "POST":
        api_key = request.form.get("api_key", "").strip()
        agent_id = request.form.get("agent_id", "").strip()
        api_url = request.form.get("api_url", "").strip() or "https://api.langdock.com/openai/eu/v1/chat/completions"
        config_speichern({
            "LANGDOCK_API_KEY": api_key,
            "LANGDOCK_AGENT_ID": agent_id,
            "LANGDOCK_API_URL": api_url,
        })
        nachricht = '<div class="erfolg">Gespeichert. <a href="/">Zur Anwendung</a></div>'

    api_key, agent_id, api_url = get_config()
    # .replace() statt .format() — CSS-Klammern im HTML würden .format() crashen
    return (SETUP_HTML
            .replace("{nachricht}", nachricht)
            .replace("{api_key}", api_key or "")
            .replace("{agent_id}", agent_id or "")
            .replace("{api_url}", api_url)
            .replace("{pfad}", str(config_pfad())))


@app.route("/")
def index():
    api_key, _, _ = get_config()
    if not api_key:
        return redirect(url_for("setup"))
    return render_template("index.html")


@app.route("/api/pruefen", methods=["POST"])
def pruefen():
    data = request.get_json()
    rohtext = data.get("text", "").strip()
    if not rohtext:
        return jsonify({"fehler": "Kein Text übergeben."}), 400

    api_key, _, _ = get_config()
    if not api_key:
        return jsonify({"fehler": "LANGDOCK_API_KEY nicht konfiguriert. Bitte /setup öffnen."}), 500

    print("\n" + "="*55)
    print("  Neue Prüfung gestartet")
    print("="*55)
    print(f"  Eingabe: {len(rohtext)} Zeichen")

    try:
        # Schritt 1: Parsen
        print("\n── Schritt 1: Parser ──────────────────────────────────")
        print("  Sende Rohtext an Langdock … ", end="", flush=True)
        parser_antwort = call_langdock(PARSER_SYSTEM_PROMPT, rohtext)
        print(f"→ Antwort erhalten ({len(parser_antwort)} Zeichen)")
        print(f"  Rohtext (erste 200 Zeichen): {parser_antwort[:200]}")

        eintraege_raw = parser_antwort.strip()
        start = eintraege_raw.find("[")
        end = eintraege_raw.rfind("]") + 1
        if start < 0 or end <= start:
            print("  [!] Kein JSON-Array in Antwort gefunden!")
            return jsonify({"fehler": "Parser konnte keine Einträge extrahieren."}), 422

        eintraege = json.loads(eintraege_raw[start:end])
        print(f"  Einträge geparst: {len(eintraege)}")
        for i, e in enumerate(eintraege, 1):
            print(f"    {i}. {e.get('autoren', '—')} ({e.get('jahr', '—')}): {e.get('titel', '—')[:60]}")

        # Schritt 2: Jeden Eintrag prüfen.
        # Fehler bei einem Eintrag (z.B. transienter Langdock-5xx) sollen den
        # Gesamtlauf nicht abreißen lassen — der Lektor will lieber 4 von 5
        # Ergebnissen sehen als gar keine. Wir fangen pro Eintrag und merken
        # uns den Fehler als Pseudo-Ergebnis.
        print(f"\n── Schritt 2: Verifikation ({len(eintraege)} Einträge) ────────────")
        ergebnisse = []
        for i, e in enumerate(eintraege, 1):
            print(f"\n  Eintrag {i}/{len(eintraege)}: {e.get('titel', '—')[:50]}")
            try:
                ergebnisse.append(pruefe_eintrag(e, i))
            except Exception as eintrag_fehler:
                import traceback
                print(f"  [!] Eintrag {i} fehlgeschlagen: {eintrag_fehler}")
                traceback.print_exc()
                ergebnisse.append({
                    **e,
                    "status": "fehler",
                    "konfidenz": 0,
                    "abweichungen": [],
                    "hinweis": f"Verifikation fehlgeschlagen: {str(eintrag_fehler)[:200]}",
                    "api_ergebnisse": {"crossref": {}, "openalex": {}, "dnb": {}},
                })
            if i < len(eintraege):
                time.sleep(0.5)  # kurze Höflichkeitspause — CrossRef/OpenAlex/DNB tolerieren mehr

        statistik = {
            "gesamt": len(ergebnisse),
            "verifiziert": sum(1 for e in ergebnisse if e.get("status") == "verifiziert"),
            "abweichung": sum(1 for e in ergebnisse if e.get("status") == "abweichung"),
            "nicht_gefunden": sum(1 for e in ergebnisse if e.get("status") == "nicht_gefunden"),
            "fehler": sum(1 for e in ergebnisse if e.get("status") == "fehler"),
        }

        print(f"\n── Zusammenfassung ────────────────────────────────────")
        print(f"  Gesamt:        {statistik['gesamt']}")
        print(f"  Verifiziert:   {statistik['verifiziert']}")
        print(f"  Abweichung:    {statistik['abweichung']}")
        print(f"  Nicht gefunden:{statistik['nicht_gefunden']}")
        if statistik["fehler"]:
            print(f"  Fehler:        {statistik['fehler']}")
        print("="*55 + "\n")

        return jsonify({"ergebnisse": ergebnisse, "statistik": statistik})

    except Exception as e:
        import traceback
        print("\n[FEHLER]")
        traceback.print_exc()
        return jsonify({"fehler": str(e)}), 500


# --- Auto-Shutdown bei geschlossenem Tab ------------------------------------
# Der Browser-Tab pingt alle 5 s den /api/heartbeat-Endpunkt. Wenn 15 s lang
# kein Ping mehr ankommt (Tab geschlossen, Browser abgestürzt, Rechner im
# Standby), beendet sich die App selbst. Eine Karenzzeit am Anfang sorgt
# dafür, dass die App nicht stirbt, bevor der erste Ping ankommen kann.

import threading

LETZTER_PING = time.time()
SHUTDOWN_TIMEOUT = 15      # Sekunden ohne Ping bis Shutdown
KARENZZEIT_START = 30      # Sekunden ab Start, in denen kein Shutdown passiert


@app.route("/api/heartbeat", methods=["POST"])
def heartbeat():
    global LETZTER_PING
    LETZTER_PING = time.time()
    return ("", 204)


def shutdown_waechter(startzeit: float):
    """Beendet die App, wenn der Browser-Tab nicht mehr pingt."""
    while True:
        time.sleep(5)
        jetzt = time.time()
        if jetzt - startzeit < KARENZZEIT_START:
            continue  # noch in der Karenzzeit
        if jetzt - LETZTER_PING > SHUTDOWN_TIMEOUT:
            print("\n[Browser-Tab geschlossen — App wird beendet]")
            os._exit(0)


# --- Start ------------------------------------------------------------------

def browser_oeffnen():
    """Öffnet localhost:5050 nach kurzer Wartezeit im Standardbrowser."""
    import webbrowser
    webbrowser.open("http://localhost:5050")


if __name__ == "__main__":
    # Browser automatisch öffnen, 1,5 s Verzögerung damit Flask schon lauscht
    threading.Timer(1.5, browser_oeffnen).start()

    # Shutdown-Wächter im Hintergrund starten
    startzeit = time.time()
    threading.Thread(target=shutdown_waechter, args=(startzeit,), daemon=True).start()

    # debug=False ist im gebauten Bundle Pflicht (sonst Doppelstart durch
    # Reloader) und macht auch im Entwicklungsbetrieb hier nichts kaputt.
    app.run(host="127.0.0.1", port=5050, debug=False)
