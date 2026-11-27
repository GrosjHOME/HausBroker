#!/usr/bin/env python3
"""HausBroker-Logger: schreibt jede Aenderung eines MQTT-Werts unter haus/# in eine SQLite-Datenbank
(gedacht fuer einen USB-Stick am Pi, nicht fuer die SD-Karte).

- Gespeichert wird, wenn sich der Wert eines Topics aendert (gleiche Werte nacheinander gibt es nur einmal).
  Ein Wert gilt bis zur naechsten Zeile desselben Topics.
- Die Werte werden im Speicher gesammelt und alle LOG_INTERVALL_S Sekunden (Standard 600 = 10 min) in einem
  Rutsch geschrieben. Bei Stromausfall gehen hoechstens die letzten 10 Minuten verloren.
- Ist der Stick nicht eingehaengt (LOG_MOUNT) oder nicht schreibbar, wird NICHT auf die SD-Karte ausgewichen:
  die Werte bleiben im Speicher (bis MAX_PUFFER) und werden spaeter nachgeschrieben.
- Der Logger liest nur (MQTT-Benutzer "logger", ACL: read haus/#) und veroeffentlicht nichts.

Umgebungsvariablen (siehe logger/logger.env.example):
  MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASS
  LOG_DB             Datenbankdatei, z. B. /mnt/hausbroker-usb/hausbroker.sqlite
  LOG_MOUNT          Einhaengepunkt des Sticks; ist er nicht eingehaengt, wird nichts geschrieben
                     (Standard: Ordner von LOG_DB; leer = nicht pruefen)
  LOG_INTERVALL_S    Schreibtakt in Sekunden (Standard 600)
  LOG_MAX_TAGE       Eintraege aelter als so viele Tage loeschen (0 = nie, Standard)
"""

import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time

TOPIC_FILTER = "haus/#"
MAX_PUFFER = 500_000        # so viele ungeschriebene Aenderungen hoechstens im Speicher, dann fallen die aeltesten weg

_INT = re.compile(r"^-?(0|[1-9][0-9]{0,17})$")
_FLOAT = re.compile(r"^-?(0|[1-9][0-9]{0,15})\.[0-9]{1,15}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
  id   INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE
);
-- wert ohne Typ: Zahlen bleiben Zahlen (INTEGER/REAL), alles andere (Text, JSON) bleibt Text
CREATE TABLE IF NOT EXISTS werte (
  topic_id INTEGER NOT NULL REFERENCES topics(id),
  ts       INTEGER NOT NULL,   -- Empfangszeit in ms seit 1970 (UTC)
  wert,
  PRIMARY KEY (topic_id, ts)
) WITHOUT ROWID;
CREATE VIEW IF NOT EXISTS verlauf AS
  SELECT datetime(w.ts / 1000, 'unixepoch', 'localtime') AS zeit, t.name AS topic, w.wert AS wert, w.ts AS ts_ms
  FROM werte w JOIN topics t ON t.id = w.topic_id;
"""

log = logging.getLogger("hausbroker-logger")


def env(name, standard=None, pflicht=False):
    wert = os.environ.get(name, standard)
    if pflicht and not wert:
        sys.exit(f"Umgebungsvariable {name} fehlt")
    return wert


def wert_aus_nutzlast(payload):
    """Zahlen als int/float, sonst Text; Nutzlast, die kein UTF-8 ist, als Bytes."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return bytes(payload)
    if _INT.match(text):
        return int(text)
    if _FLOAT.match(text):
        return float(text)
    return text


class Datenbank:
    """SQLite-Datei auf dem Stick. Wird bei Bedarf (neu) geoeffnet; ohne Einhaengepunkt passiert nichts."""

    def __init__(self, pfad, mount=None):
        self.pfad = pfad
        self.mount = mount
        self.con = None
        self.topic_ids = {}

    def _pruefe_mount(self):
        if self.mount and not os.path.ismount(self.mount):
            raise OSError(f"{self.mount} ist nicht eingehaengt (USB-Stick fehlt?)")

    def oeffnen(self):
        self._pruefe_mount()
        con = sqlite3.connect(self.pfad, timeout=30)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.executescript(SCHEMA)
            self.topic_ids = dict(con.execute("SELECT name, id FROM topics"))
        except Exception:
            con.close()
            raise
        self.con = con

    def schliessen(self):
        if self.con is not None:
            try:
                self.con.close()
            except sqlite3.Error:
                pass
        self.con = None

    def letzte_werte(self):
        """Letzter gespeicherter Wert je Topic (damit nach einem Neustart nichts doppelt geschrieben wird)."""
        if self.con is None:
            self.oeffnen()
        out = {}
        for name, tid in self.topic_ids.items():
            zeile = self.con.execute("SELECT wert FROM werte WHERE topic_id = ? ORDER BY ts DESC LIMIT 1", (tid,)).fetchone()
            if zeile is not None:
                out[name] = zeile[0]
        return out

    def schreibe(self, paket):
        """paket: Liste (topic, ts_ms, wert). Alles in einer Transaktion."""
        self._pruefe_mount()
        if self.con is None:
            self.oeffnen()
        con = self.con
        with con:   # Transaktion: bei einem Fehler Rollback
            for topic, _ts, _w in paket:
                if topic not in self.topic_ids:
                    con.execute("INSERT OR IGNORE INTO topics (name) VALUES (?)", (topic,))
                    self.topic_ids[topic] = con.execute("SELECT id FROM topics WHERE name = ?", (topic,)).fetchone()[0]
            con.executemany("INSERT OR REPLACE INTO werte (topic_id, ts, wert) VALUES (?, ?, ?)",
                            [(self.topic_ids[t], ts, w) for t, ts, w in paket])
        con.execute("PRAGMA wal_checkpoint(PASSIVE)")

    def loesche_aelter_als(self, grenze_ms):
        self._pruefe_mount()
        if self.con is None:
            self.oeffnen()
        with self.con:
            return self.con.execute("DELETE FROM werte WHERE ts < ?", (grenze_ms,)).rowcount


class Protokollierer:
    """Sammelt Aenderungen im Speicher und schreibt sie gebuendelt in die Datenbank."""

    def __init__(self, db, max_puffer=MAX_PUFFER):
        self.db = db
        self.max_puffer = max_puffer
        self.letzte = {}
        self.puffer = []
        self.verworfen = 0
        self.lock = threading.Lock()

    def starte(self):
        """Letzte Werte aus der Datenbank holen; scheitert das (Stick fehlt), wird es beim naechsten Takt wiederholt."""
        try:
            letzte = self.db.letzte_werte()
        except (sqlite3.Error, OSError) as e:
            log.warning("Datenbank (noch) nicht verfuegbar: %s", e)
            self.db.schliessen()
            return False
        with self.lock:
            for topic, wert in letzte.items():
                self.letzte.setdefault(topic, wert)   # schon empfangene (neuere) Werte bleiben
        log.info("Datenbank offen: %d Topics bekannt", len(letzte))
        return True

    def nachricht(self, topic, payload, jetzt_ms):
        """True, wenn der Wert neu ist (Aenderung) und vorgemerkt wurde."""
        wert = wert_aus_nutzlast(payload)
        with self.lock:
            if topic in self.letzte and self.letzte[topic] == wert and type(self.letzte[topic]) is type(wert):
                return False
            self.letzte[topic] = wert
            self.puffer.append((topic, jetzt_ms, wert))
            self._kuerze()
            return True

    def _kuerze(self):
        ueber = len(self.puffer) - self.max_puffer
        if ueber > 0:
            del self.puffer[:ueber]
            self.verworfen += ueber

    def speichern(self):
        """Gibt die Anzahl geschriebener Aenderungen zurueck, -1 bei einem Fehler (Werte bleiben im Speicher)."""
        with self.lock:
            paket, self.puffer = self.puffer, []
        if not paket:
            return 0
        try:
            self.db.schreibe(paket)
        except (sqlite3.Error, OSError) as e:
            log.warning("Speichern fehlgeschlagen (%s) - %d Aenderungen bleiben im Speicher", e, len(paket))
            self.db.schliessen()
            with self.lock:
                self.puffer = paket + self.puffer
                self._kuerze()
            return -1
        if self.verworfen:
            log.warning("%d Aenderungen gingen verloren (Speicher voll, Stick lange nicht erreichbar)", self.verworfen)
            self.verworfen = 0
        return len(paket)


def neuer_client(client_id):
    import paho.mqtt.client as mqtt
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    except AttributeError:
        return mqtt.Client(client_id=client_id)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    host = env("MQTT_HOST", "localhost")
    port = int(env("MQTT_PORT", "1883"))
    pfad = env("LOG_DB", pflicht=True)
    mount = env("LOG_MOUNT", os.path.dirname(pfad)) or None
    intervall = int(env("LOG_INTERVALL_S", "600"))
    max_tage = int(env("LOG_MAX_TAGE", "0"))

    db = Datenbank(pfad, mount)
    prot = Protokollierer(db)
    bekannt = prot.starte()

    client = neuer_client("hausbroker-logger")
    if env("MQTT_USER"):
        client.username_pw_set(env("MQTT_USER"), env("MQTT_PASS", ""))

    def verbunden(c, _userdata, _flags, rc, _props=None):
        log.info("MQTT verbunden (%s)", rc)
        c.subscribe(TOPIC_FILTER, qos=1)   # nach jedem Verbinden neu (clean session); die Retained-Werte kommen sofort

    def nachricht(_c, _userdata, msg):
        prot.nachricht(msg.topic, msg.payload, time.time_ns() // 1_000_000)

    client.on_connect = verbunden
    client.on_message = nachricht
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    client.connect_async(host, port, keepalive=60)
    client.loop_start()

    stopp = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopp.set())
    signal.signal(signal.SIGINT, lambda *_: stopp.set())

    letzte_aufraeumung = 0.0
    while True:
        beendet = stopp.wait(intervall)
        if not bekannt:
            bekannt = prot.starte()   # beim Start war der Stick nicht da
        n = prot.speichern()
        if n > 0:
            log.info("%d Aenderungen gespeichert", n)
        if max_tage > 0 and n >= 0 and time.time() - letzte_aufraeumung > 86400:
            try:
                weg = db.loesche_aelter_als(int((time.time() - max_tage * 86400) * 1000))
                letzte_aufraeumung = time.time()
                log.info("Aufgeraeumt: %d Eintraege aelter als %d Tage geloescht", weg, max_tage)
            except (sqlite3.Error, OSError) as e:
                log.warning("Aufraeumen fehlgeschlagen: %s", e)
        if beendet:
            break

    client.loop_stop()
    client.disconnect()
    db.schliessen()


if __name__ == "__main__":
    main()
