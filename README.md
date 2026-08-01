# Literaturprüfer

Prüft Literaturverzeichnisse automatisch auf halluzinierte Quellenangaben.

Literaturverzeichnis aus dem Manuskript kopieren, einfügen, prüfen lassen — die
App zerlegt den Rohtext in strukturierte Einträge, sucht jeden Eintrag parallel
in drei bibliografischen Datenbanken und bewertet, ob das Werk real existiert,
ob Details abweichen oder ob es vermutlich erfunden ist.

Entstanden ist das Tool im Verlagsumfeld: Seit Manuskripte mit KI-Unterstützung
geschrieben werden, tauchen im Lektorat regelmäßig Literaturangaben auf, die
plausibel aussehen, aber kein reales Werk bezeichnen. Von Hand ist das nur mit
erheblichem Rechercheaufwand zu prüfen.

<!-- TODO: Demo-Video hier einfügen. Auf GitHub genügt es, die Datei beim
     Bearbeiten der README ins Textfeld zu ziehen — GitHub lädt sie hoch und
     setzt den Link selbst ein. -->

---

## Wie es funktioniert

```
Browser
    │ POST /api/pruefen  {text: "Bourdieu, Pierre (1982): …"}
    ▼
Flask-App (app.py)
    │
    ├─► LLM (Langdock) ── Parser: Rohtext → strukturierte JSON-Einträge
    │
    │   je Eintrag, parallel:
    ├─► CrossRef ──┐
    ├─► OpenAlex ──┼─ bis zu 3 Treffer pro Quelle
    ├─► DNB (SRU) ─┘
    │
    └─► LLM (Langdock) ── Bewertung: Treffer + Original → Status & Konfidenz
    │
    ▼
JSON → Browser rendert den Prüfbericht
```

Das LLM übernimmt nur die beiden Aufgaben, die es gut kann: unstrukturierten
Text in Felder zerlegen und zwei Angaben semantisch vergleichen. Die Frage, ob
ein Werk existiert, beantworten ausschließlich die Datenbanken — sonst würde man
Halluzinationen mit Halluzinationen prüfen.

### Warum drei Quellen

| Quelle | Stärke | Schwäche |
| --- | --- | --- |
| **CrossRef** | Zeitschriftenartikel mit DOI, international | Kaum deutschsprachige Monografien |
| **OpenAlex** | Breite akademische Abdeckung | Schwach bei deutschsprachigen Büchern |
| **DNB** | Verbindlich für deutschsprachige Monografien und Sammelbände | Nur deutschsprachiger Raum |

Für deutschsprachige Fachbücher ist die DNB die maßgebliche Quelle — ein Treffer
dort gilt in der Bewertung als starker Beleg, auch wenn CrossRef und OpenAlex
nichts finden. „Nichts gefunden" in allen drei Quellen ist der deutlichste
Hinweis auf eine erfundene Angabe.

### DNB-Suche im Detail

Die DNB-Anbindung (`search_dnb` in `app.py`) war der aufwendigste Teil und
arbeitet zweistufig über die SRU-Schnittstelle:

1. **Präzise Suche mit Jahresfilter** — `tit all "Haupttitel" and per="Nachname"
   and jhr=JAHR`. Das Jahr grenzt so stark ein, dass die richtige Ausgabe meist
   auf Position 1 steht. Ohne Jahresfilter liegen bei vielübersetzten Klassikern
   Dutzende Übersetzungen und Sekundärwerke davor — Luhmanns „Soziale Systeme"
   steht in der Erstauflage von 1984 sonst auf Position 37 von 38.
2. **Fallback ohne Jahr**, falls Stufe 1 leer bleibt. Dann greift ein
   clientseitiges Scoring über die MARC-Felder: übereinstimmender Verlag (+3,
   weil Übersetzungen und Sekundärliteratur bei anderen Verlagen erscheinen)
   und Autor als Hauptverfasser statt bloß Mitwirkender (+1).

---

## Installation

Voraussetzung: Python 3.10 oder neuer.

```bash
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Die App öffnet den Browser automatisch auf <http://localhost:5050>. Beim ersten
Start wird auf `/setup` umgeleitet, um die Langdock-Zugangsdaten zu hinterlegen.

Solange der Browser-Tab offen ist, sendet er alle 5 Sekunden einen Heartbeat.
Bleibt er 15 Sekunden aus, beendet sich der Server selbst — so bleibt beim
Schließen des Tabs kein Prozess zurück.

## Konfiguration

Die Zugangsdaten werden über die Weboberfläche unter `/setup` eingetragen und
landen in einer `config.json` im Benutzerverzeichnis — **nicht** im Projekt:

| System | Pfad |
| --- | --- |
| macOS | `~/Library/Application Support/Literaturpruefer/config.json` |
| Windows | `%APPDATA%\Literaturpruefer\config.json` |
| Linux | `~/.config/Literaturpruefer/config.json` |

```json
{
  "LANGDOCK_API_KEY": "sk-langdock-…",
  "LANGDOCK_AGENT_ID": "agent-…",
  "LANGDOCK_API_URL": "https://api.langdock.com/openai/eu/v1/chat/completions"
}
```

`LANGDOCK_AGENT_ID` ist optional; ohne Angabe wird das Standardmodell verwendet.
Die Systemprompts stehen als `PARSER_SYSTEM_PROMPT` und
`BEWERTUNGS_SYSTEM_PROMPT` direkt in `app.py` und lassen sich dort anpassen,
ohne den Agenten zu rekonfigurieren.

> Der Aufruf folgt dem OpenAI-Chat-Completions-Format. Für einen anderen
> Anbieter genügt es, `LANGDOCK_API_URL` und `LANGDOCK_AGENT_ID` (als Modellname)
> zu ändern — `call_langdock` selbst bleibt unverändert.

## Tests

```bash
python test_komponenten.py
```

Prüft die drei Bibliografie-APIs live, die Parser-Struktur gegen eine
Mock-Antwort und die Flask-Routen. Ein Langdock-Schlüssel ist dafür nicht nötig
— Test 5 wird ohne Konfiguration übersprungen.

```
  ✓  CrossRef API
  ✓  OpenAlex API
  ✓  DNB (SRU)
  ✓  Parser (Mock)
  ✓  Langdock (Live)     ← übersprungen ohne Konfiguration
  ✓  Flask-Routen
```

Für einen Test der ganzen Kette: App starten, „Beispiel laden" klicken, prüfen
lassen. Das Beispiel enthält zwei reale Werke, einen Eintrag mit falscher DOI,
einen plausibel klingenden Fake und einen offensichtlich erfundenen Titel.

## Als Desktop-App bauen

```bash
pip install -r requirements-dev.txt
pyinstaller literaturpruefer.spec
```

Ergebnis ist ein eigenständiges Bundle unter `dist/` — Python-Installation beim
Endnutzer nicht erforderlich. Das erzeugte macOS-Bundle ist nicht signiert und
muss beim ersten Start über „Öffnen" im Kontextmenü freigegeben werden.

Das App-Icon liegt als `icon.svg` bei; `icon.icns` wird daraus erzeugt:

```bash
qlmanage -t -s 1024 -o . icon.svg          # SVG → icon.svg.png
mkdir icon.iconset
for px in 16 32 128 256 512; do
  sips -z $px       $px       icon.svg.png --out "icon.iconset/icon_${px}x${px}.png"
  sips -z $((px*2)) $((px*2)) icon.svg.png --out "icon.iconset/icon_${px}x${px}@2x.png"
done
iconutil -c icns icon.iconset -o icon.icns
rm -r icon.iconset icon.svg.png
```

## Grenzen

- Eine Quelle, die in keiner der drei Datenbanken steht, ist nicht automatisch
  erfunden — graue Literatur, sehr neue oder sehr alte Titel fehlen dort
  regelmäßig. Das Ergebnis ist eine Priorisierung für die manuelle Prüfung,
  kein Urteil.
- Die Bewertung stammt von einem LLM und ist damit selbst nicht deterministisch.
  Belastbar ist die Trefferliste der Datenbanken, die im Bericht zu jedem
  Eintrag aufklappbar ist.
- Geprüft wird die Existenz einer Angabe, nicht ob sie den Inhalt an der
  zitierten Stelle korrekt wiedergibt.

## Lizenz

MIT — siehe [LICENSE](LICENSE).
