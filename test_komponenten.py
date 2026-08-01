"""
Testskript für den Literaturprüfer.
Testet alle Komponenten einzeln — auch ohne Langdock-API-Key.

Die Tests 1–3 gehen live gegen die öffentlichen Bibliografie-APIs; sie
brauchen eine Internetverbindung, aber keinen Schlüssel. Test 5 wird
übersprungen, solange keine Langdock-Konfiguration hinterlegt ist.
"""

import json
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _erster_treffer(ergebnis: dict) -> dict:
    treffer = ergebnis.get("treffer", [])
    return treffer[0] if treffer else {}


# ── Test 1: CrossRef API ──────────────────────────────────────────────────────
def test_crossref():
    print("\n[1] CrossRef API testen …")
    from app import search_crossref
    r = search_crossref(titel="Social Systems", autor="Luhmann", jahr="1995")
    if r.get("fehler"):
        print(f"    FEHLER:  {r['fehler']}")
        return False

    t = _erster_treffer(r)
    print(f"    Treffer: {len(r.get('treffer', []))}")
    print(f"    Titel:   {t.get('titel', '—')}")
    print(f"    Autoren: {t.get('autoren', '—')}")
    print(f"    Jahr:    {t.get('jahr', '—')}")
    ok = bool(t.get("titel"))
    print(f"    Status:  {'OK' if ok else 'FEHLGESCHLAGEN'}")
    return ok


# ── Test 2: OpenAlex API ──────────────────────────────────────────────────────
def test_openalex():
    print("\n[2] OpenAlex API testen …")
    from app import search_openalex
    r = search_openalex(titel="Die feinen Unterschiede", autor="Bourdieu")
    if r.get("fehler"):
        print(f"    FEHLER:  {r['fehler']}")
        return False

    t = _erster_treffer(r)
    print(f"    Treffer: {len(r.get('treffer', []))}")
    print(f"    Titel:   {t.get('titel', '—')}")
    print(f"    Jahr:    {t.get('jahr', '—')}")
    # OpenAlex hat schwache Abdeckung bei deutschsprachigen Monografien —
    # ein leeres Ergebnis ist hier kein harter Fehler, ein API-Fehler schon.
    print(f"    Status:  {'OK' if t.get('titel') else 'Kein Treffer (bei DE-Titeln normal)'}")
    return True


# ── Test 3: DNB (SRU) ─────────────────────────────────────────────────────────
def test_dnb():
    print("\n[3] DNB-SRU-Schnittstelle testen …")
    from app import search_dnb
    r = search_dnb(titel="Soziale Systeme", autor="Luhmann", jahr="1984", verlag="Suhrkamp")
    if r.get("fehler"):
        print(f"    FEHLER:  {r['fehler']}")
        return False

    t = _erster_treffer(r)
    print(f"    Treffer: {len(r.get('treffer', []))}")
    print(f"    Titel:   {t.get('titel', '—')}")
    print(f"    Verlag:  {t.get('verlag', '—')}")
    print(f"    Jahr:    {t.get('jahr', '—')}")
    ok = bool(t.get("titel"))
    print(f"    Status:  {'OK' if ok else 'FEHLGESCHLAGEN'}")
    return ok


# ── Test 4: Parser-Prompt (Mock) ──────────────────────────────────────────────
def test_parser_mock():
    print("\n[4] Parser-Prompt testen (mit Mock-Antwort) …")
    ERWARTETE_FELDER = ["autoren", "titel", "jahr", "verlag"]

    MOCK_ANTWORT = json.dumps([
        {"autoren": "Bourdieu, Pierre", "titel": "Die feinen Unterschiede", "jahr": "1982",
         "verlag": "Suhrkamp", "ort": "Frankfurt am Main", "typ": "buch"},
        {"autoren": "Luhmann, Niklas; Schorr, Karl Eberhard", "titel": "Reflexionsprobleme im Erziehungssystem",
         "jahr": "1988", "verlag": "Suhrkamp", "ort": "Frankfurt", "typ": "buch"}
    ])

    try:
        eintraege = json.loads(MOCK_ANTWORT)
        ok = all(all(f in e for f in ERWARTETE_FELDER) for e in eintraege)
        print(f"    Einträge geparst: {len(eintraege)}")
        for e in eintraege:
            print(f"      → {e['autoren']} ({e['jahr']}): {e['titel']}")
        print(f"    Status: {'OK' if ok else 'FEHLGESCHLAGEN'}")
        return ok
    except Exception as ex:
        print(f"    FEHLER: {ex}")
        return False


# ── Test 5: Langdock-Verbindung (nur wenn konfiguriert) ──────────────────────
def test_langdock_live():
    from app import get_config
    api_key, _, _ = get_config()
    if not api_key:
        print("\n[5] Langdock Live-Test … ÜBERSPRUNGEN (keine Konfiguration, siehe /setup)")
        return True

    print("\n[5] Langdock Live-Verbindung testen …")
    from app import call_langdock
    try:
        antwort = call_langdock(
            system_prompt="Antworte nur mit dem Wort: VERBUNDEN",
            user_message="Verbindungstest"
        )
        ok = len(antwort) > 0
        print(f"    Antwort: {antwort[:80]}")
        print(f"    Status:  {'OK' if ok else 'FEHLGESCHLAGEN'}")
        return ok
    except Exception as ex:
        print(f"    FEHLER: {ex}")
        return False


# ── Test 6: Flask-Endpunkte ──────────────────────────────────────────────────
def test_flask_route():
    print("\n[6] Flask-App und Routen testen …")
    import app as app_modul

    # Konfiguration überschreiben, damit der Test unabhängig davon läuft,
    # ob auf dieser Maschine ein Schlüssel hinterlegt ist.
    original = app_modul.get_config
    app_modul.get_config = lambda: ("test-key", "", "https://example.invalid")
    try:
        with app_modul.app.test_client() as client:
            r = client.get("/")
            ok_get = r.status_code == 200
            print(f"    GET /                  → {r.status_code} {'OK' if ok_get else 'FEHLER'}")

            r2 = client.post("/api/pruefen", json={"text": ""})
            ok_empty = r2.status_code == 400
            print(f"    POST /api/pruefen ('')  → {r2.status_code} "
                  f"{'OK (erwarteter 400)' if ok_empty else 'UNERWARTETER STATUS'}")

            r3 = client.post("/api/heartbeat")
            ok_hb = r3.status_code == 204
            print(f"    POST /api/heartbeat    → {r3.status_code} {'OK' if ok_hb else 'FEHLER'}")
    finally:
        app_modul.get_config = original

    return ok_get and ok_empty and ok_hb


# ── Hauptprogramm ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 55)
    print("  Literaturprüfer — Komponenten-Tests")
    print("=" * 55)

    ergebnisse = {
        "CrossRef API":    test_crossref(),
        "OpenAlex API":    test_openalex(),
        "DNB (SRU)":       test_dnb(),
        "Parser (Mock)":   test_parser_mock(),
        "Langdock (Live)": test_langdock_live(),
        "Flask-Routen":    test_flask_route(),
    }

    print("\n" + "=" * 55)
    print("  Zusammenfassung")
    print("=" * 55)
    alle_ok = True
    for name, ok in ergebnisse.items():
        symbol = "✓" if ok else "✗"
        print(f"  {symbol}  {name}")
        if not ok:
            alle_ok = False

    print()
    if alle_ok:
        print("  Alle Tests bestanden. App kann gestartet werden.")
    else:
        print("  Einige Tests fehlgeschlagen. Siehe Ausgabe oben.")
    print("=" * 55)
    sys.exit(0 if alle_ok else 1)
