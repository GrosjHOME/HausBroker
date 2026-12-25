#!/usr/bin/env python3
"""HausBroker-Bridge: holt Werte aus dem Internet (HTTPS) und stellt sie lokal per MQTT bereit.

Die Arduinos mit Ethernet-Shield koennen kein TLS. Die Bridge auf dem Raspberry Pi uebernimmt
deshalb alles, was HTTPS braucht, und die Arduinos sprechen nur noch mit dem lokalen Broker.

PoC: Asche-Prognose der Holzschnitzelheizung
  Quelle:  GET <HEIZUNG_URL> (Cloudflare Worker, Pfad /heizung) -> JSON-Feld "prognose"
  Topic:   haus/heizung/asche  (retained)  Nutzlast "<prozent>;<tage_bis_voll>"
             prozent        0..999, -1 = unbekannt
             tage_bis_voll  0 = jetzt/heute voll, 999 = ueber 120 Tage, -1 = unbekannt
           z. B. "87;2", nach einer Leerung "0;999", ohne gueltige Prognose "-1;-1"
  Topic:   haus/heizung/asche/json  (retained)  die ganze Prognose fuer Menschen und spaetere Dienste
  Topic:   haus/bridge/online  (retained)  "1" = Bridge laeuft, "0" = weg (Last Will)
  Topic:   haus/bridge/diagnose/worker_ok  (retained)  "1" = letzter Abruf beim Worker gelungen, "0" = gescheitert;
             wird bei jedem Abruf neu gesendet (alle INTERVALL_S) - bleibt der Wert alt, steht die Bridge
  Topic:   haus/bridge/diagnose/worker_fehler_folge  (retained)  gescheiterte Abrufe in Folge (0 = alles gut)

Pumpwerk-Ereignisse: Der Pumpwerk-Logger meldet jedes Ein-/Ausschalten als JSON an
  haus/pumpwerk/ereignis (nicht retained), z. B. {"typ":"start","t":1731000000,"pause_s":123.456}.
  Die Bridge sammelt sie in einer Warteschlange (auf Platte, ueberlebt Neustart und Internetausfall) und
  schickt sie gebuendelt per POST an den Cloudflare Worker (Pfad /pumpwerk); dort landet jedes Ereignis in D1 (SQLite), das
  Dashboard liest sie. Doppelte Ereignisse (Wiederholung nach einem Fehler) speichert der Worker nur einmal.
  Ohne PUMPWERK_URL/PUMPWERK_TOKEN ist das abgeschaltet. Ereignisse, die kommen, waehrend die Bridge nicht
  laeuft, gehen verloren (der Logger sendet sie ohne Zustellgarantie).
  Topic:   haus/bridge/ereignisse_offen  (retained)  Anzahl noch nicht an den Worker gesendeter Ereignisse

Reserveleistung der Wallbox per App: Das Dashboard schreibt den Wunsch an den Cloudflare Worker (Pfad /wallbox); die Bridge holt ihn
  alle RESERVE_INTERVALL_S Sekunden und setzt das Topic haus/wallbox/reserve_soll (retained: "poti" oder Watt), das die Wallbox
  liest. Aendert sich das Topic auf der Heimseite (Poti-Impuls an der Wallbox, Regler auf der Pi-Webseite), meldet die Bridge es an
  den Worker zurueck (nur wenn der Worker seit dem letzten Abgleich nichts Neueres hat: basisRev). Ausserdem meldet sie, was die
  Wallbox wirklich nutzt (haus/wallbox/reserve_leistung_w, reserve_quelle, reserve_poti_w), damit das Dashboard "uebernommen" zeigt.
  Nach einem Neustart gewinnt der Stand im Broker (die Wallbox rechnet damit), nicht der des Workers.
  Ohne WALLBOX_URL (und PUMPWERK_TOKEN) ist das abgeschaltet.

Vorrang Boiler/Auto per App: laeuft im selben Abruf mit (Feld "vorrang" der Antwort von /wallbox). Die Bridge haelt das Topic
  haus/prioritaet (retained: "boiler" oder "auto") gleich mit dem Worker, nach denselben Regeln wie bei der Reserve: ein neuer
  Wunsch aus der App geht an den Broker, eine Aenderung auf der Heimseite (Pi-Webseite) zurueck an den Worker, nach einem
  Neustart gewinnt der Broker. Fehlt das Topic, gilt "boiler". Ausserdem meldet sie, womit Boiler und Wallbox rechnen
  (haus/boiler/prioritaet, haus/wallbox/prioritaet). Kennt der Worker den Vorrang noch nicht (alte Version), passiert nichts.

Ladeziel an der Wallbox per App: ebenfalls im selben Abruf (Feld "ladeziel"). Die Bridge haelt haus/wallbox/ladeziel_soll
  (retained: "aus" oder 30..100 %) gleich mit dem Worker, nach denselben Regeln wie beim Vorrang; fehlt das Topic, gilt "aus".
  Sie meldet zurueck, womit die Wallbox rechnet (haus/wallbox/ladeziel, haus/wallbox/ladeziel_status).

Die Nutzlast wird bei jedem Abruf neu publiziert (auch unveraendert), damit die Steuerung am
Eintreffen sieht, dass die Kette Worker -> Bridge -> Broker lebt.

Konfiguration ueber Umgebungsvariablen (systemd: /etc/hausbroker/bridge.env):
  MQTT_HOST (localhost), MQTT_PORT (1883), MQTT_USER, MQTT_PASS
  HEIZUNG_URL           Web-Adresse von heizung.ts (Pflicht)
  INTERVALL_S (300)     Abrufintervall
  MAX_ALTER_MIN (120)   aeltere Prognosen gelten als unbekannt (der Waechter laeuft alle 30 min)
  PUMPWERK_URL          Web-Adresse des Workers /pumpwerk; zusammen mit PUMPWERK_TOKEN schaltet sie die
                        Weitergabe der Pumpwerk-Ereignisse ein
  PUMPWERK_TOKEN        Passwort, dasselbe wie das Secret PUMPWERK_TOKEN im Worker
  EREIGNIS_DATEI        Warteschlange auf Platte (/var/lib/hausbroker/pumpwerk_ereignisse.jsonl)
  WALLBOX_URL           Web-Adresse des Workers /wallbox; schaltet zusammen mit PUMPWERK_TOKEN die Reserve per App ein
  RESERVE_INTERVALL_S (10)  so oft fragt die Bridge den Worker nach einem neuen Wunsch
"""

import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

TOPIC_ASCHE = "haus/heizung/asche"
TOPIC_ASCHE_JSON = "haus/heizung/asche/json"
TOPIC_ONLINE = "haus/bridge/online"
TOPIC_PUMPWERK_EREIGNIS = "haus/pumpwerk/ereignis"
TOPIC_EREIGNISSE_OFFEN = "haus/bridge/ereignisse_offen"
TOPIC_WORKER_OK = "haus/bridge/diagnose/worker_ok"
TOPIC_WORKER_FEHLER = "haus/bridge/diagnose/worker_fehler_folge"
TOPIC_RESERVE_SOLL = "haus/wallbox/reserve_soll"
TOPIC_RESERVE_IST_W = "haus/wallbox/reserve_leistung_w"
TOPIC_RESERVE_QUELLE = "haus/wallbox/reserve_quelle"
TOPIC_RESERVE_POTI = "haus/wallbox/reserve_poti_w"
UNBEKANNT = "-1;-1"

TOPIC_VORRANG = "haus/prioritaet"
TOPIC_VORRANG_BOILER = "haus/boiler/prioritaet"
TOPIC_VORRANG_WALLBOX = "haus/wallbox/prioritaet"
TOPIC_LADEZIEL_SOLL = "haus/wallbox/ladeziel_soll"
TOPIC_LADEZIEL_IST = "haus/wallbox/ladeziel"
TOPIC_LADEZIEL_STATUS = "haus/wallbox/ladeziel_status"
LADEZIEL_MIN, LADEZIEL_MAX = 30, 100   # wie Config::LADEZIEL_MIN_PROZENT / LADEZIEL_MAX_PROZENT an der Wallbox
LADEZIEL_STATUS = ("aus", "offen", "erreicht", "kein_wert")
RESERVE_MAX_W = 11000           # wie Config::RESERVE_APP_MAX_W der Wallbox und MAX_W in wallbox.ts
IST_MIN_ABSTAND_S = 15          # zwischen zwei Meldungen der Wallbox-Ist-Werte an den Worker
IST_HERZSCHLAG_S = 900          # sonst alle 15 min, damit das Dashboard sieht, dass die Meldung frisch ist
IST_MIN_AENDERUNG_W = 100       # kleinere Schwankungen des Potis werden nicht gemeldet

MIN_EPOCHE = 1_700_000_000      # kleinere Zeitstempel sind Unsinn (Logger ohne Uhr) -> Empfangszeit einsetzen
MAX_PRO_POST = 200              # wie MAX_PRO_POST in pumpwerk.ts
MAX_WARTESCHLANGE = 5000        # aelteste Ereignisse fallen weg, wenn der Worker sehr lange nicht erreichbar ist
SENDE_TAKT_S = 5                # so oft wird nachgesehen, ob Ereignisse zu senden sind
MAX_WARTEZEIT_S = 300           # laengste Pause zwischen Wiederholungen nach einem Fehler

log = logging.getLogger("hausbroker")


def env(name, standard=None, pflicht=False):
    wert = os.environ.get(name, standard)
    if pflicht and not wert:
        sys.exit(f"Umgebungsvariable {name} fehlt")
    return wert


def asche_nutzlast(daten, jetzt, max_alter_min):
    """Baut aus der Antwort von heizung.ts die Nutzlast fuer die Steuerung ("prozent;tage")."""
    p = daten.get("prognose") if isinstance(daten, dict) else None
    if not isinstance(p, dict):
        return UNBEKANNT, "keine Prognose (ausserhalb der Heizsaison oder noch keine Leerung?)"
    try:
        erstellt = datetime.fromisoformat(str(p["erstellt"]).replace("Z", "+00:00"))
        alter_min = (jetzt - erstellt).total_seconds() / 60
    except (KeyError, ValueError):
        return UNBEKANNT, "Prognose ohne gueltige Zeit"
    if alter_min > max_alter_min:
        return UNBEKANNT, f"Prognose {alter_min:.0f} min alt (Waechter laeuft nicht?)"
    prozent, tage = p.get("prozent"), p.get("tageBisVoll")
    prozent = int(round(prozent)) if isinstance(prozent, (int, float)) else -1
    tage = int(tage) if isinstance(tage, (int, float)) else -1
    prozent = max(-1, min(999, prozent))
    tage = max(-1, min(999, tage))
    return f"{prozent};{tage}", f"{prozent} %, voll in {tage} Tagen ({p.get('quelle', '?')}, {alter_min:.0f} min alt)"


def hole_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "HausBroker-Bridge"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def ereignis_aus_nachricht(nutzlast, jetzt_s):
    """Wandelt die MQTT-Nutzlast eines Pumpwerk-Ereignisses in das Format von pumpwerk.ts um.

    Eingabe:  {"typ":"start","t":1731000000,"pause_s":123.456} bzw. {"typ":"stopp","t":...,"lauf_s":12.345}
    Ausgabe:  {"typ":"start","t":1731000000,"t_geschaetzt":False,"dauer_s":123.456} oder None bei Unsinn.
    Fehlt "t" (Logger ohne NTP-Zeit), gilt der Empfangszeitpunkt, markiert mit t_geschaetzt.
    """
    try:
        d = json.loads(nutzlast)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(d, dict) or d.get("typ") not in ("start", "stopp"):
        return None
    t = d.get("t")
    geschaetzt = False
    if isinstance(t, bool) or not isinstance(t, (int, float)) or t < MIN_EPOCHE:
        t, geschaetzt = int(jetzt_s), True
    e = {"typ": d["typ"], "t": int(t), "t_geschaetzt": geschaetzt}
    dauer = d.get("pause_s" if d["typ"] == "start" else "lauf_s")
    if not isinstance(dauer, bool) and isinstance(dauer, (int, float)) and dauer >= 0:
        e["dauer_s"] = float(dauer)
    return e


class Warteschlange:
    """Noch nicht an den Worker gesendete Ereignisse, thread-sicher und auf Platte (eine JSON-Zeile je Ereignis).

    Die Datei wird bei jeder Aenderung komplett neu geschrieben (atomar); es sind nur wenige Ereignisse
    pro Tag. Ist die Datei nicht schreibbar, laeuft die Warteschlange nur im Speicher weiter."""

    def __init__(self, pfad=None, maximum=MAX_WARTESCHLANGE):
        self._lock = threading.Lock()
        self._pfad = pfad
        self._max = maximum
        self._eintraege = []
        self._laden()

    def _laden(self):
        if not self._pfad or not os.path.exists(self._pfad):
            return
        try:
            with open(self._pfad, encoding="utf-8") as f:
                for zeile in f:
                    zeile = zeile.strip()
                    if zeile:
                        try:
                            self._eintraege.append(json.loads(zeile))
                        except ValueError:
                            log.warning("Warteschlange: Zeile uebersprungen (kein JSON)")
            del self._eintraege[:-self._max]
            if self._eintraege:
                log.info("Warteschlange: %d Ereignisse von der letzten Sitzung geladen", len(self._eintraege))
        except OSError as e:
            log.warning("Warteschlange nicht lesbar (%s) - starte leer", e)

    def _speichern(self):
        if not self._pfad:
            return
        tmp = self._pfad + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                for e in self._eintraege:
                    f.write(json.dumps(e) + "\n")
            os.replace(tmp, self._pfad)
        except OSError as e:
            log.warning("Warteschlange nicht gespeichert (%s) - nur im Speicher", e)

    def hinzu(self, ereignis):
        with self._lock:
            self._eintraege.append(ereignis)
            del self._eintraege[:-self._max]
            self._speichern()

    def vorne(self, n):
        with self._lock:
            return list(self._eintraege[:n])

    def entferne(self, n):
        with self._lock:
            del self._eintraege[:n]
            self._speichern()

    def __len__(self):
        with self._lock:
            return len(self._eintraege)


def sende_ereignisse(url, token, ereignisse, timeout=20):
    """POST an pumpwerk.ts; gibt die Antwort ({neu, doppelt, ungueltig}) zurueck."""
    daten = json.dumps({"ereignisse": ereignisse}).encode("utf-8")
    req = urllib.request.Request(url, data=daten, method="POST", headers={
        "Content-Type": "application/json",
        "X-Pumpwerk-Token": token,
        "User-Agent": "HausBroker-Bridge",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def sender_schleife(warteschlange, url, token, stopp, melde_offen=None, takt_s=SENDE_TAKT_S):
    """Schickt die Warteschlange in Paketen an den Worker. Bei Fehlern (Internet weg, Token falsch,
    Worker gestoert) bleiben die Ereignisse liegen und es wird mit wachsender Pause wiederholt."""
    pause = takt_s
    zuletzt_offen = None
    while not stopp.is_set():
        paket = warteschlange.vorne(MAX_PRO_POST)
        if paket:
            try:
                antwort = sende_ereignisse(url, token, paket)
                warteschlange.entferne(len(paket))
                log.info("Pumpwerk: %d Ereignisse an den Worker gesendet (%s)", len(paket), antwort)
                pause = takt_s
                if len(warteschlange) > 0:
                    continue          # weitere Pakete sofort
            except urllib.error.HTTPError as e:
                if e.code == 400:
                    # Der Worker versteht das Paket nicht: nicht ewig wiederholen, sonst blockiert es alle folgenden
                    log.error("Pumpwerk: Worker lehnt das Paket ab (HTTP 400) - %d Ereignisse verworfen", len(paket))
                    warteschlange.entferne(len(paket))
                else:
                    log.warning("Pumpwerk: Worker antwortet HTTP %s (Token? Secret PUMPWERK_TOKEN im Worker gesetzt?)", e.code)
                    pause = min(max(pause * 2, takt_s), MAX_WARTEZEIT_S)
            except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
                log.warning("Pumpwerk: Worker nicht erreichbar: %s (%d Ereignisse warten)", e, len(warteschlange))
                pause = min(max(pause * 2, takt_s), MAX_WARTEZEIT_S)
        offen = len(warteschlange)
        if melde_offen and offen != zuletzt_offen:
            melde_offen(offen)
            zuletzt_offen = offen
        stopp.wait(pause)


# --- Reserveleistung der Wallbox per App -------------------------------------------------------------------

def reserve_normalisieren(roh):
    """Nutzlast von haus/wallbox/reserve_soll -> "poti" oder ganze Zahl als Text. Wie die Wallbox: Ungueltiges, Leeres
    (geloeschte retained Nachricht) und Werte ausserhalb von +-RESERVE_MAX_W bedeuten "poti"."""
    if isinstance(roh, (bytes, bytearray)):
        try:
            roh = roh.decode("utf-8")
        except UnicodeDecodeError:
            return "poti"
    text = str(roh).strip()
    try:
        w = float(text)
    except ValueError:
        return "poti"
    if w != w or abs(w) > RESERVE_MAX_W:   # NaN oder zu gross
        return "poti"
    return str(int(round(w)))


def worker_post(url, token, body, timeout=20):
    """POST an wallbox.ts mit dem Bridge-Token; gibt (Status, Antwort) zurueck, auch bei 4xx (z. B. 409)."""
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST", headers={
        "Content-Type": "application/json",
        "X-Pumpwerk-Token": token,
        "User-Agent": "HausBroker-Bridge",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except (ValueError, OSError):
            return e.code, {}


class ReserveAbgleich:
    """Haelt reserve_soll zwischen Worker (App) und Broker (Wallbox) gleich.

    hole()        -> Antwort von GET /wallbox (dict) oder wirft einen Fehler
    sende(body)   -> (Status, dict) von POST /wallbox
    publiziere(t) -> setzt haus/wallbox/reserve_soll (retained) auf den Text t
    Alles laeuft in einem Thread (abgleich()); nur broker_nachricht()/ist_nachricht() werden aus dem MQTT-Thread gerufen
    und setzen nur einfache Werte."""

    def __init__(self, hole, sende, publiziere, jetzt=time.monotonic):
        self._hole, self._sende, self._publiziere, self._jetzt = hole, sende, publiziere, jetzt
        self.rev = None             # rev des Workers beim letzten Abgleich
        self.worker_soll = None     # soll des Workers beim letzten Abgleich (Text)
        self.broker_soll = None     # zuletzt am Broker gesehen (Text), None = noch keine Nachricht
        self.ist = {}               # "w", "quelle", "poti_w" aus den Wallbox-Topics
        self._ist_gesendet = None   # (quelle, w) der letzten Meldung
        self._ist_zeit = None
        self.fehler = False         # fuer das Protokoll: nur Aenderungen melden
        self.antwort = None         # letzte Antwort des Workers (der VorrangAbgleich liest daraus mit)
        self.broker_bereit = lambda: True   # main(): client.is_connected - ohne Broker nichts abgleichen

    # --- MQTT-Seite
    def broker_nachricht(self, roh):
        self.broker_soll = reserve_normalisieren(roh)

    def ist_nachricht(self, topic, roh):
        try:
            text = roh.decode("utf-8").strip() if isinstance(roh, (bytes, bytearray)) else str(roh).strip()
        except UnicodeDecodeError:
            return
        if topic == TOPIC_RESERVE_QUELLE:
            if text in ("poti", "app"):
                self.ist["quelle"] = text
            return
        try:
            w = float(text)
        except ValueError:
            return
        if w == w and abs(w) <= 100000:
            self.ist["w" if topic == TOPIC_RESERVE_IST_W else "poti_w"] = w

    # --- Worker-Seite
    def abgleich(self):
        """Ein Durchlauf: Worker lesen und mit dem Broker abgleichen. Gibt True zurueck, wenn der Worker erreichbar war."""
        if not self.broker_bereit():
            return False   # erst verbunden sein: sonst fehlt der retained Stand des Brokers und der Worker wuerde ihn ueberschreiben
        try:
            d = self._hole()
            self.antwort = d
            soll = d["soll"]
            soll_text = "poti" if soll == "poti" else str(int(round(float(soll))))
            rev = int(d["rev"])
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError, OSError) as e:
            self._fehler("Wallbox-Reserve: Worker nicht erreichbar oder unverstaendlich (%s)" % e)
            return False
        self._ok()

        if self.rev is None:
            # Erster Abgleich nach dem Start: der Stand im Broker gilt (die Wallbox rechnet damit)
            self.rev, self.worker_soll = rev, soll_text
            if self.broker_soll is None:
                self._publiziere(soll_text)
                self.broker_soll = soll_text
                log.info("Wallbox-Reserve: Broker hatte nichts, Worker-Stand %s gesetzt", soll_text)
            elif self.broker_soll != soll_text:
                self._an_worker(self.broker_soll)
            return True

        if rev != self.rev:
            # neuer Wunsch im Worker (App): er gewinnt und geht an den Broker
            self.rev, self.worker_soll = rev, soll_text
            if self.broker_soll != soll_text:
                self._publiziere(soll_text)
                self.broker_soll = soll_text
                log.info("Wallbox-Reserve: neuer Wunsch aus der App: %s", soll_text)
        elif self.broker_soll is not None and self.broker_soll != self.worker_soll:
            # Aenderung auf der Heimseite (Poti-Impuls, Pi-Webseite): zurueck an den Worker
            self._an_worker(self.broker_soll)
        return True

    def _an_worker(self, text):
        status, d = self._sende({"soll": "poti" if text == "poti" else int(text), "basisRev": self.rev})
        if status == 200:
            self.rev, self.worker_soll = int(d["rev"]), text
            log.info("Wallbox-Reserve: Aenderung am Broker an den Worker gemeldet: %s", text)
        elif status == 409:
            log.info("Wallbox-Reserve: Worker hat einen neueren Wunsch, der Stand vom Broker wird verworfen")
            # beim naechsten Abgleich ist rev anders -> der Wunsch des Workers geht an den Broker
        else:
            log.warning("Wallbox-Reserve: Worker lehnt die Meldung ab (HTTP %s)", status)

    def ist_melden(self):
        """Meldet, was die Wallbox nutzt, nur bei Aenderung (oder alle IST_HERZSCHLAG_S). Gibt True zurueck, wenn gesendet."""
        w, q = self.ist.get("w"), self.ist.get("quelle")
        if w is None or q is None:
            return False
        jetzt = self._jetzt()
        if self._ist_zeit is not None and jetzt - self._ist_zeit < IST_MIN_ABSTAND_S:
            return False
        if self._ist_gesendet is not None:
            alte_q, altes_w = self._ist_gesendet
            if q == alte_q and abs(w - altes_w) < IST_MIN_AENDERUNG_W and jetzt - self._ist_zeit < IST_HERZSCHLAG_S:
                return False
        body = {"ist": {"w": w, "quelle": q}}
        if "poti_w" in self.ist:
            body["ist"]["poti_w"] = self.ist["poti_w"]
        try:
            status, _ = self._sende(body)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            self._fehler("Wallbox-Reserve: Ist-Meldung fehlgeschlagen (%s)" % e)
            return False
        if status != 200:
            log.warning("Wallbox-Reserve: Worker lehnt die Ist-Meldung ab (HTTP %s)", status)
            self._ist_zeit = jetzt   # nicht im Sekundentakt wiederholen
            return False
        self._ist_gesendet, self._ist_zeit = (q, w), jetzt
        return True

    def _fehler(self, text):
        if not self.fehler:
            log.warning(text)
        self.fehler = True

    def _ok(self):
        if self.fehler:
            log.info("Wallbox-Reserve: Worker wieder erreichbar")
        self.fehler = False


def vorrang_normalisieren(roh):
    """Nutzlast von haus/prioritaet -> "auto" oder "boiler". Wie Boiler und Wallbox: nur genau "auto" schaltet um,
    alles andere (auch leer = geloeschte retained Nachricht) bedeutet "boiler"."""
    if isinstance(roh, (bytes, bytearray)):
        try:
            roh = roh.decode("utf-8")
        except UnicodeDecodeError:
            return "boiler"
    return "auto" if str(roh).strip() == "auto" else "boiler"


class VorrangAbgleich:
    """Haelt haus/prioritaet zwischen Worker (App) und Broker gleich. Bekommt die Antwort des Workers vom
    ReserveAbgleich (ein Abruf fuer beides).

    sende(body)   -> (Status, dict) von POST /wallbox
    publiziere(t) -> setzt haus/prioritaet (retained) auf "boiler" oder "auto"
    """

    def __init__(self, sende, publiziere, jetzt=time.monotonic):
        self._sende, self._publiziere, self._jetzt = sende, publiziere, jetzt
        self.rev = None             # rev des Workers beim letzten Abgleich
        self.worker_soll = None
        self.broker_soll = None     # zuletzt am Broker gesehen, None = noch keine Nachricht (Topic fehlt)
        self.ist = {}               # "boiler" / "wallbox" -> "boiler" | "auto"
        self._ist_gesendet = None
        self._ist_zeit = None

    # --- MQTT-Seite
    def broker_nachricht(self, roh):
        self.broker_soll = vorrang_normalisieren(roh)

    def ist_nachricht(self, topic, roh):
        try:
            text = roh.decode("utf-8").strip() if isinstance(roh, (bytes, bytearray)) else str(roh).strip()
        except UnicodeDecodeError:
            return
        if text in ("boiler", "auto"):
            self.ist["boiler" if topic == TOPIC_VORRANG_BOILER else "wallbox"] = text

    # --- Worker-Seite
    def abgleich(self, antwort):
        """antwort = Antwort von GET /wallbox. Gibt True zurueck, wenn sie den Vorrang enthielt."""
        try:
            v = antwort["vorrang"]
            soll = v["soll"]
            rev = int(v["rev"])
        except (KeyError, TypeError, ValueError):
            return False   # Worker kennt den Vorrang (noch) nicht
        if soll not in ("boiler", "auto"):
            return False

        if self.rev is None:
            # Erster Abgleich nach dem Start: der Stand im Broker gilt (Boiler und Wallbox rechnen damit)
            self.rev, self.worker_soll = rev, soll
            if self.broker_soll is None:
                # Topic fehlt = "boiler". Nur setzen, wenn der Worker etwas anderes will.
                if soll != "boiler":
                    self._publiziere(soll)
                    log.info("Vorrang: Broker hatte nichts, Worker-Stand %s gesetzt", soll)
                self.broker_soll = soll
            elif self.broker_soll != soll:
                self._an_worker(self.broker_soll)
            return True

        if rev != self.rev:
            # neuer Wunsch im Worker (App): er gewinnt und geht an den Broker
            self.rev, self.worker_soll = rev, soll
            if self.broker_soll != soll:
                self._publiziere(soll)
                self.broker_soll = soll
                log.info("Vorrang: neuer Wunsch aus der App: %s zuerst", soll)
        elif self.broker_soll is not None and self.broker_soll != self.worker_soll:
            # Aenderung auf der Heimseite (Pi-Webseite): zurueck an den Worker
            self._an_worker(self.broker_soll)
        return True

    def _an_worker(self, text):
        status, d = self._sende({"vorrang": text, "vorrangBasisRev": self.rev})
        if status == 200:
            try:
                self.rev = int(d["vorrang"]["rev"])
            except (KeyError, TypeError, ValueError):
                log.warning("Vorrang: Antwort des Workers ohne rev")
                return
            self.worker_soll = text
            log.info("Vorrang: Aenderung am Broker an den Worker gemeldet: %s zuerst", text)
        elif status == 409:
            log.info("Vorrang: Worker hat einen neueren Wunsch, der Stand vom Broker wird verworfen")
        else:
            log.warning("Vorrang: Worker lehnt die Meldung ab (HTTP %s)", status)

    def ist_melden(self):
        """Meldet, womit Boiler und Wallbox rechnen: bei Aenderung, sonst alle IST_HERZSCHLAG_S."""
        if not self.ist:
            return False
        jetzt = self._jetzt()
        if self._ist_zeit is not None and jetzt - self._ist_zeit < IST_MIN_ABSTAND_S:
            return False
        aktuell = dict(self.ist)
        if aktuell == self._ist_gesendet and jetzt - self._ist_zeit < IST_HERZSCHLAG_S:
            return False
        status, _ = self._sende({"vorrangIst": aktuell})
        self._ist_zeit = jetzt   # auch nach einer Ablehnung nicht im Sekundentakt wiederholen
        if status != 200:
            log.warning("Vorrang: Worker lehnt die Ist-Meldung ab (HTTP %s)", status)
            return False
        self._ist_gesendet = aktuell
        return True


def ladeziel_normalisieren(roh):
    """Nutzlast von haus/wallbox/ladeziel_soll (oder Wert des Workers) -> "aus" oder ganze Zahl 30..100 als Text.
    Wie die Wallbox: alles andere (auch leer, "80.5", ausserhalb des Bereichs) bedeutet "aus"."""
    if isinstance(roh, bool):
        return "aus"
    if isinstance(roh, (bytes, bytearray)):
        try:
            roh = roh.decode("utf-8")
        except UnicodeDecodeError:
            return "aus"
    if isinstance(roh, float):
        if roh != int(roh):
            return "aus"
        roh = int(roh)
    text = str(roh).strip()
    if not text.isdigit() or len(text) > 3:
        return "aus"
    return str(int(text)) if LADEZIEL_MIN <= int(text) <= LADEZIEL_MAX else "aus"


def ladeziel_fuer_worker(text):
    return "aus" if text == "aus" else int(text)


class LadezielAbgleich:
    """Haelt haus/wallbox/ladeziel_soll zwischen Worker (App) und Broker gleich, wie der VorrangAbgleich
    (die Antwort des Workers kommt vom ReserveAbgleich).

    sende(body)   -> (Status, dict) von POST /wallbox
    publiziere(t) -> setzt haus/wallbox/ladeziel_soll (retained) auf "aus" oder die Zahl als Text
    """

    def __init__(self, sende, publiziere, jetzt=time.monotonic):
        self._sende, self._publiziere, self._jetzt = sende, publiziere, jetzt
        self.rev = None
        self.worker_soll = None
        self.broker_soll = None     # None = noch keine Nachricht (Topic fehlt = "aus")
        self.ist = {}               # "ziel" -> "aus" | Zahl als Text, "status" -> einer aus LADEZIEL_STATUS
        self._ist_gesendet = None
        self._ist_zeit = None

    # --- MQTT-Seite
    def broker_nachricht(self, roh):
        self.broker_soll = ladeziel_normalisieren(roh)

    def ist_nachricht(self, topic, roh):
        try:
            text = roh.decode("utf-8").strip() if isinstance(roh, (bytes, bytearray)) else str(roh).strip()
        except UnicodeDecodeError:
            return
        if topic == TOPIC_LADEZIEL_STATUS:
            if text in LADEZIEL_STATUS:
                self.ist["status"] = text
        elif text == "aus" or ladeziel_normalisieren(text) != "aus":
            self.ist["ziel"] = ladeziel_normalisieren(text)

    # --- Worker-Seite
    def abgleich(self, antwort):
        """antwort = Antwort von GET /wallbox. Gibt True zurueck, wenn sie das Ladeziel enthielt."""
        try:
            z = antwort["ladeziel"]
            roh = z["soll"]
            rev = int(z["rev"])
        except (KeyError, TypeError, ValueError):
            return False   # Worker kennt das Ladeziel (noch) nicht
        soll = ladeziel_normalisieren(roh)
        if soll == "aus" and roh != "aus":
            return False   # ungueltiger Wert im Worker: nichts anfassen

        if self.rev is None:
            # Erster Abgleich nach dem Start: der Stand im Broker gilt (die Wallbox rechnet damit)
            self.rev, self.worker_soll = rev, soll
            if self.broker_soll is None:
                if soll != "aus":
                    self._publiziere(soll)
                    log.info("Ladeziel: Broker hatte nichts, Worker-Stand %s gesetzt", soll)
                self.broker_soll = soll
            elif self.broker_soll != soll:
                self._an_worker(self.broker_soll)
            return True

        if rev != self.rev:
            # neuer Wunsch im Worker (App): er gewinnt und geht an den Broker
            self.rev, self.worker_soll = rev, soll
            if self.broker_soll != soll:
                self._publiziere(soll)
                self.broker_soll = soll
                log.info("Ladeziel: neuer Wunsch aus der App: %s", soll)
        elif self.broker_soll is not None and self.broker_soll != self.worker_soll:
            # Aenderung auf der Heimseite (Pi-Webseite): zurueck an den Worker
            self._an_worker(self.broker_soll)
        return True

    def _an_worker(self, text):
        status, d = self._sende({"ladeziel": ladeziel_fuer_worker(text), "ladezielBasisRev": self.rev})
        if status == 200:
            try:
                self.rev = int(d["ladeziel"]["rev"])
            except (KeyError, TypeError, ValueError):
                log.warning("Ladeziel: Antwort des Workers ohne rev")
                return
            self.worker_soll = text
            log.info("Ladeziel: Aenderung am Broker an den Worker gemeldet: %s", text)
        elif status == 409:
            log.info("Ladeziel: Worker hat einen neueren Wunsch, der Stand vom Broker wird verworfen")
        else:
            log.warning("Ladeziel: Worker lehnt die Meldung ab (HTTP %s)", status)

    def ist_melden(self):
        """Meldet, womit die Wallbox rechnet: bei Aenderung, sonst alle IST_HERZSCHLAG_S."""
        if "ziel" not in self.ist or "status" not in self.ist:
            return False
        jetzt = self._jetzt()
        if self._ist_zeit is not None and jetzt - self._ist_zeit < IST_MIN_ABSTAND_S:
            return False
        aktuell = dict(self.ist)
        if aktuell == self._ist_gesendet and jetzt - self._ist_zeit < IST_HERZSCHLAG_S:
            return False
        status, _ = self._sende({"ladezielIst": {"ziel": ladeziel_fuer_worker(aktuell["ziel"]), "status": aktuell["status"]}})
        self._ist_zeit = jetzt   # auch nach einer Ablehnung nicht im Sekundentakt wiederholen
        if status != 200:
            log.warning("Ladeziel: Worker lehnt die Ist-Meldung ab (HTTP %s)", status)
            return False
        self._ist_gesendet = aktuell
        return True


def reserve_schleife(abgleich, stopp, intervall_s, vorrang=None, ladeziel=None):
    """Fragt alle intervall_s Sekunden den Worker und meldet die Ist-Werte der Wallbox; mit vorrang auch den Vorrang
    Boiler/Auto, mit ladeziel das Ladeziel an der Wallbox (aus derselben Antwort)."""
    erster = True
    while not stopp.is_set():
        if erster:
            stopp.wait(3)   # der Broker liefert den retained Stand gleich nach dem Verbinden
            erster = False
        try:
            if abgleich.abgleich():
                abgleich.ist_melden()
                if vorrang is not None and vorrang.abgleich(abgleich.antwort):
                    vorrang.ist_melden()
                if ladeziel is not None and ladeziel.abgleich(abgleich.antwort):
                    ladeziel.ist_melden()
        except Exception:   # noqa: BLE001 - die Schleife darf nie sterben
            log.exception("Wallbox-Reserve: unerwarteter Fehler")
        stopp.wait(intervall_s)


def neuer_client(client_id):
    # paho-mqtt 2.x verlangt die Callback-API-Version, 1.x kennt sie nicht
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    except AttributeError:
        return mqtt.Client(client_id=client_id)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    host = env("MQTT_HOST", "localhost")
    port = int(env("MQTT_PORT", "1883"))
    url = env("HEIZUNG_URL", pflicht=True)
    intervall = int(env("INTERVALL_S", "300"))
    max_alter = int(env("MAX_ALTER_MIN", "120"))

    client = neuer_client("hausbroker-bridge")
    if env("MQTT_USER"):
        client.username_pw_set(env("MQTT_USER"), env("MQTT_PASS", ""))
    client.will_set(TOPIC_ONLINE, "0", qos=1, retain=True)

    # Pumpwerk-Ereignisse an den Worker weitergeben (nur mit PUMPWERK_URL und PUMPWERK_TOKEN)
    pumpwerk_url, pumpwerk_token = env("PUMPWERK_URL"), env("PUMPWERK_TOKEN")
    warteschlange = None
    if pumpwerk_url and pumpwerk_token:
        warteschlange = Warteschlange(env("EREIGNIS_DATEI", "/var/lib/hausbroker/pumpwerk_ereignisse.jsonl"))
    elif pumpwerk_url or pumpwerk_token:
        log.warning("Pumpwerk-Ereignisse AUS: PUMPWERK_URL und PUMPWERK_TOKEN muessen beide gesetzt sein")

    # Reserveleistung der Wallbox per App (nur mit WALLBOX_URL und PUMPWERK_TOKEN)
    wallbox_url = env("WALLBOX_URL")
    reserve = None
    vorrang = None
    ladeziel = None
    if wallbox_url and pumpwerk_token:
        def reserve_hole():
            return hole_json(wallbox_url)

        def reserve_sende(body):
            return worker_post(wallbox_url, pumpwerk_token, body)

        def reserve_publiziere(text):
            client.publish(TOPIC_RESERVE_SOLL, text, qos=1, retain=True)

        reserve = ReserveAbgleich(reserve_hole, reserve_sende, reserve_publiziere)
        reserve.broker_bereit = client.is_connected
        vorrang = VorrangAbgleich(reserve_sende, lambda text: client.publish(TOPIC_VORRANG, text, qos=1, retain=True))
        ladeziel = LadezielAbgleich(reserve_sende, lambda text: client.publish(TOPIC_LADEZIEL_SOLL, text, qos=1, retain=True))
    elif wallbox_url or env("RESERVE_INTERVALL_S"):
        log.warning("Wallbox-Reserve AUS: WALLBOX_URL und PUMPWERK_TOKEN muessen beide gesetzt sein")

    def verbunden(c, _userdata, _flags, rc, _props=None):
        log.info("MQTT verbunden (%s)", rc)
        c.publish(TOPIC_ONLINE, "1", qos=1, retain=True)
        if warteschlange is not None:
            c.subscribe(TOPIC_PUMPWERK_EREIGNIS, qos=1)   # nach jedem Verbinden neu (clean session)
        if reserve is not None:
            for t in (TOPIC_RESERVE_SOLL, TOPIC_RESERVE_IST_W, TOPIC_RESERVE_QUELLE, TOPIC_RESERVE_POTI,
                      TOPIC_VORRANG, TOPIC_VORRANG_BOILER, TOPIC_VORRANG_WALLBOX,
                      TOPIC_LADEZIEL_SOLL, TOPIC_LADEZIEL_IST, TOPIC_LADEZIEL_STATUS):
                c.subscribe(t, qos=1)

    def nachricht(_c, _userdata, msg):
        if reserve is not None:
            if msg.topic == TOPIC_RESERVE_SOLL:
                reserve.broker_nachricht(msg.payload)
                return
            if msg.topic in (TOPIC_RESERVE_IST_W, TOPIC_RESERVE_QUELLE, TOPIC_RESERVE_POTI):
                reserve.ist_nachricht(msg.topic, msg.payload)
                return
            if msg.topic == TOPIC_VORRANG:
                vorrang.broker_nachricht(msg.payload)
                return
            if msg.topic in (TOPIC_VORRANG_BOILER, TOPIC_VORRANG_WALLBOX):
                vorrang.ist_nachricht(msg.topic, msg.payload)
                return
            if msg.topic == TOPIC_LADEZIEL_SOLL:
                ladeziel.broker_nachricht(msg.payload)
                return
            if msg.topic in (TOPIC_LADEZIEL_IST, TOPIC_LADEZIEL_STATUS):
                ladeziel.ist_nachricht(msg.topic, msg.payload)
                return
        if warteschlange is None or msg.topic != TOPIC_PUMPWERK_EREIGNIS:
            return
        e = ereignis_aus_nachricht(msg.payload, time.time())
        if e is None:
            log.warning("Pumpwerk: Nachricht ignoriert (kein gueltiges Ereignis): %r", msg.payload[:100])
            return
        warteschlange.hinzu(e)
        log.info("Pumpwerk: Ereignis %s%s (Warteschlange: %d)", e["typ"],
                 f" {e['dauer_s']:.3f} s" if "dauer_s" in e else "", len(warteschlange))

    client.on_connect = verbunden
    client.on_message = nachricht
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    client.connect_async(host, port, keepalive=60)
    client.loop_start()

    stopp = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopp.set())
    signal.signal(signal.SIGINT, lambda *_: stopp.set())

    if warteschlange is not None:
        def melde_offen(n):
            client.publish(TOPIC_EREIGNISSE_OFFEN, str(n), qos=1, retain=True)
        threading.Thread(target=sender_schleife, name="pumpwerk-sender", daemon=True,
                         args=(warteschlange, pumpwerk_url, pumpwerk_token, stopp, melde_offen)).start()
        log.info("Pumpwerk-Ereignisse werden an den Worker weitergegeben")

    if reserve is not None:
        threading.Thread(target=reserve_schleife, name="wallbox-reserve", daemon=True,
                         args=(reserve, stopp, int(env("RESERVE_INTERVALL_S", "10")), vorrang, ladeziel)).start()
        log.info("Wallbox-Reserve und Vorrang Boiler/Auto per App eingeschaltet (%s)", wallbox_url)

    worker_fehler = 0   # gescheiterte Abrufe in Folge (Diagnose)
    while not stopp.is_set():
        try:
            daten = hole_json(url)
            nutzlast, text = asche_nutzlast(daten, datetime.now(timezone.utc), max_alter)
            client.publish(TOPIC_ASCHE_JSON, json.dumps(daten.get("prognose")), qos=1, retain=True)
            worker_fehler = 0
        except (urllib.error.URLError, TimeoutError, ValueError, OSError, AttributeError) as e:
            # Internet weg oder Worker gestoert: Steuerung merkt das am Alter (kein neuer Wert)
            log.warning("Worker nicht erreichbar: %s", e)
            nutzlast, text = None, None
            worker_fehler = min(worker_fehler + 1, 9999)
        # Diagnose: bei jedem Abruf neu, damit man am Alter des Werts sieht, dass die Bridge noch abruft
        client.publish(TOPIC_WORKER_OK, "1" if worker_fehler == 0 else "0", qos=1, retain=True)
        client.publish(TOPIC_WORKER_FEHLER, str(worker_fehler), qos=1, retain=True)
        if nutzlast is not None:
            client.publish(TOPIC_ASCHE, nutzlast, qos=1, retain=True)
            log.info("Asche: %s -> %s", text, nutzlast)
        stopp.wait(intervall)

    if client.is_connected():
        try:
            client.publish(TOPIC_ONLINE, "0", qos=1, retain=True).wait_for_publish(5)
        except (RuntimeError, ValueError):
            pass   # sonst setzt der Broker "0" ueber den Last Will
    client.loop_stop()
    client.disconnect()


if __name__ == "__main__":
    main()
