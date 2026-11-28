#!/usr/bin/env python3
"""Neuen Tibber-Refresh-Token erzeugen (Ersatz fuer StefansHomeDashboard/scripts/tibber_token_neu.ps1).

Auf einem Rechner MIT Browser ausfuehren (Notebook), nicht auf dem Pi:
    python3 tibber/tibber_token_neu.py

Ablauf: Client-ID und Client-Secret eingeben (das Secret wird nicht angezeigt). Der Browser
oeffnet die Tibber-Anmeldung; nach dem Zustimmen leitet Tibber auf http://localhost:8123/callback
um. Dort wartet dieses Skript und nimmt den Code selbst entgegen. Geht das nicht (Port belegt,
anderer Rechner), die komplette Adresse aus der Adresszeile hier einfuegen.

Der Refresh-Token kommt in die Zwischenablage (xclip, xsel oder wl-copy) und wird NICHT angezeigt.
Gibt es kein Zwischenablage-Programm, wird er nach einer Warnung ausgegeben (nicht abfotografieren,
nicht im Chat zeigen). Er gehoert in /etc/hausbroker/tibber.env auf dem Pi (TIBBER_REFRESH_TOKEN).
Er ist ein Einmal-Token: nur dort verwenden, nicht gleichzeitig noch in Val Town.

Umgebungsvariablen TIBBER_CLIENT_ID / TIBBER_CLIENT_SECRET ersparen die Eingabe.
"""
import getpass
import http.server
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

AUTHORIZE_URL = "https://thewall.tibber.com/connect/authorize"
TOKEN_URL = "https://thewall.tibber.com/connect/token"
PORT = 8123
REDIRECT = f"http://localhost:{PORT}/callback"
SCOPE = "openid profile email offline_access data-api-user-read data-api-homes-read data-api-vehicles-read"
WARTE_S = 300
USER_AGENT = "hausbroker-tibber/1.0"


class Fehler(Exception):
    pass


def baue_url(client_id, state):
    q = urllib.parse.urlencode({"response_type": "code", "client_id": client_id,
                                "redirect_uri": REDIRECT, "scope": SCOPE, "state": state})
    return AUTHORIZE_URL + "?" + q


def code_aus_adresse(adresse, state):
    """Code aus der Rueckleitungs-Adresse holen und den state pruefen."""
    teile = urllib.parse.urlsplit(adresse.strip())
    q = urllib.parse.parse_qs(teile.query)
    if "error" in q:
        raise Fehler("Tibber meldet: " + q["error"][0])
    if not q.get("code"):
        raise Fehler('Kein "code" in der Adresse gefunden - bitte nochmal starten.')
    if q.get("state") and q["state"][0] != state:
        raise Fehler('"state" passt nicht - bitte nochmal starten.')
    return q["code"][0]


def tausche_code(code, client_id, client_secret):
    daten = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": client_id, "client_secret": client_secret}).encode()
    req = urllib.request.Request(TOKEN_URL, data=daten, headers={
        "Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            tok = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise Fehler(f"Tibber lehnt den Tausch ab: HTTP {e.code} {e.read().decode('utf-8', 'replace')[:200]}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Fehler(f"Tausch fehlgeschlagen: {e}") from None
    if not tok.get("refresh_token"):
        raise Fehler("Kein refresh_token erhalten (Scope offline_access fehlt?).")
    return tok["refresh_token"]


def warte_auf_rueckleitung():
    """Kleiner lokaler Server nimmt die Weiterleitung des Browsers entgegen. None, wenn das nicht geht."""
    ergebnis = {}
    fertig = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if urllib.parse.urlsplit(self.path).path != "/callback":
                self.send_error(404)
                return
            ergebnis["adresse"] = REDIRECT + "?" + urllib.parse.urlsplit(self.path).query
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<h3>Fertig.</h3>Sie koennen dieses Fenster schliessen.".encode("utf-8"))
            fertig.set()

        def log_message(self, *_):
            pass

    try:
        server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        return None, None
    server.timeout = 1

    def lauf():
        while not fertig.is_set():
            server.handle_request()
    t = threading.Thread(target=lauf, daemon=True)
    t.start()

    def hole():
        fertig.wait(WARTE_S)
        server.server_close()
        return ergebnis.get("adresse")
    return hole, server


def in_zwischenablage(text):
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode(), check=True, timeout=10)
                return True
            except (subprocess.SubprocessError, OSError):
                continue
    return False


def main():
    client_id = (os.environ.get("TIBBER_CLIENT_ID") or input("Tibber Client-ID: ")).strip()
    client_secret = (os.environ.get("TIBBER_CLIENT_SECRET") or getpass.getpass("Tibber Client-Secret: ")).strip()
    if not client_id or not client_secret:
        raise Fehler("Client-ID und Client-Secret werden gebraucht.")

    state = secrets.token_hex(16)
    hole, _server = warte_auf_rueckleitung()
    url = baue_url(client_id, state)
    print("\nDer Browser oeffnet sich: bei Tibber anmelden und zustimmen.")
    if not webbrowser.open(url):
        print("Browser liess sich nicht oeffnen. Diese Adresse von Hand oeffnen:\n" + url)
    adresse = hole() if hole else None
    if not adresse:
        print("\nAutomatische Rueckleitung nicht moeglich oder abgelaufen.")
        print('Nach dem Zustimmen zeigt der Browser "localhost - nicht erreichbar" (das ist richtig).')
        adresse = input("Die KOMPLETTE Adresse aus der Adresszeile hier einfuegen: ")
    code = code_aus_adresse(adresse, state)
    token = tausche_code(code, client_id, client_secret)

    print(f"\nOK: neuer Refresh-Token erhalten ({len(token)} Zeichen).")
    if in_zwischenablage(token):
        print("Er ist in der Zwischenablage (wird nicht angezeigt).")
    else:
        print("WARNUNG: kein Zwischenablage-Programm (wl-copy, xclip, xsel) gefunden. Der Token steht gleich")
        print("auf dem Bildschirm: nicht abfotografieren, nicht im Chat zeigen.\n")
        print(token)
    print("\nEintragen auf dem Pi:  sudo nano /etc/hausbroker/tibber.env  (TIBBER_REFRESH_TOKEN=...)")
    print("Danach die Statusdatei loeschen, falls es sie gibt: sudo rm -f /var/lib/hausbroker-tibber/tibber_token.json")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Fehler as e:
        print("FEHLER:", e, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        sys.exit(130)
