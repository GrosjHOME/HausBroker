#!/usr/bin/env python3
"""HausBroker-Diagnose: Zustand des Raspberry Pi und des Brokers als MQTT-Werte.

Die Arduinos melden ihre Netz-Diagnose selbst (haus/<geraet>/diagnose/...). Dort sieht man aber nur ihre Seite:
"ich habe die Verbindung verloren". Ob der Broker neu gestartet hat oder der Pi am Anschlag war, zeigt dieser
Dienst. Er laeuft getrennt von der Bridge, damit er auch meldet, wenn die Bridge steht.

Raspberry Pi (alle DIAGNOSE_INTERVALL_S Sekunden, retained):
  haus/pi/online                        "1" = Dienst laeuft, "0" = weg (Last Will)
  haus/pi/diagnose/laufzeit_s           Sekunden seit dem Start des Pi (/proc/uptime)
  haus/pi/diagnose/cpu_temp_c           CPU-Temperatur in Grad, eine Nachkommastelle
  haus/pi/diagnose/last_1min            Systemlast, Mittel der letzten Minute (1.00 = ein Kern voll, der Pi 3 hat vier)
  haus/pi/diagnose/ram_frei_mb          verfuegbarer Arbeitsspeicher in MB (MemAvailable)
  haus/pi/diagnose/sd_frei_prozent      freier Platz auf der SD-Karte (Dateisystem /) in Prozent
  haus/pi/diagnose/stick_frei_prozent   freier Platz auf dem USB-Stick des Loggers; -1 = nicht eingehaengt
                                        (nur mit DIAGNOSE_STICK)
  haus/pi/diagnose/unterspannung        Meldung der Pi-Firmware: 0 = nie, 1 = seit dem Start schon aufgetreten,
                                        2 = jetzt gerade (schwaches Netzteil oder Kabel); nur auf dem Raspberry Pi
  haus/pi/diagnose/gedrosselt           0 = nie, 1 = seit dem Start schon, 2 = jetzt gerade: der Pi rechnet langsamer,
                                        weil die Spannung zu tief oder die CPU zu heiss ist
                                        Beide Werte kommen von "vcgencmd get_throttled" (der Dienst braucht dafuer die
                                        Gruppe video, siehe systemd-Datei); ohne vcgencmd aus einer Systemdatei.

Broker (aus der Statistik von Mosquitto unter $SYS/..., im selben Takt weitergegeben, retained):
  haus/broker/diagnose/laufzeit_s             Sekunden seit dem Start des Brokers - faellt der Wert, hat er neu gestartet
  haus/broker/diagnose/clients_verbunden      jetzt verbundene Clients
  haus/broker/diagnose/clients_hoechstwert    meiste gleichzeitig verbundene Clients seit dem Start
  haus/broker/diagnose/nachrichten_verworfen  Nachrichten, die der Broker nicht zustellen konnte (Warteschlange voll)

Ein Wert, der sich nicht lesen laesst, wird nicht gesendet (der alte bleibt stehen und wird auf der Webseite alt).

Konfiguration ueber Umgebungsvariablen (systemd: /etc/hausbroker/diagnose.env):
  MQTT_HOST (localhost), MQTT_PORT (1883), MQTT_USER, MQTT_PASS
  DIAGNOSE_INTERVALL_S (60)   Sendetakt
  DIAGNOSE_STICK              Einhaengepunkt des USB-Sticks (z. B. /mnt/hausbroker-usb); leer = nicht melden
"""

import logging
import os
import re
import signal
import subprocess
import sys
import threading

TOPIC_ONLINE = "haus/pi/online"
PI = "haus/pi/diagnose/"
BROKER = "haus/broker/diagnose/"

# Statistik von Mosquitto -> Name unter haus/broker/diagnose/
SYS_TOPICS = {
    "$SYS/broker/uptime": "laufzeit_s",                        # "12345 seconds"
    "$SYS/broker/clients/connected": "clients_verbunden",
    "$SYS/broker/clients/maximum": "clients_hoechstwert",
    "$SYS/broker/publish/messages/dropped": "nachrichten_verworfen",
}

DATEI_UPTIME = "/proc/uptime"
DATEI_LAST = "/proc/loadavg"
DATEI_RAM = "/proc/meminfo"
DATEI_TEMP = "/sys/class/thermal/thermal_zone0/temp"
# Raspberry-Pi-Firmware, Antwort hexadezimal: Bit 0 = Unterspannung jetzt, Bit 16 = seit dem Start aufgetreten;
# Bit 1/2/3 = Takt begrenzt / gedrosselt / Temperaturgrenze jetzt, Bit 17/18/19 = dasselbe seit dem Start.
# Die Datei gibt es nicht auf jedem System (auf dem HausBroker-Pi fehlt sie), darum zuerst vcgencmd.
DATEI_DROSSEL = "/sys/devices/platform/soc/soc:firmware/get_throttled"
VCGENCMD = ("vcgencmd", "get_throttled")   # Antwort: "throttled=0x50005"

log = logging.getLogger("hausbroker-diagnose")


def env(name, standard=None):
    return os.environ.get(name, standard)


def lies(datei):
    """Inhalt einer kleinen Systemdatei, None wenn es sie nicht gibt oder sie nicht lesbar ist."""
    try:
        with open(datei, "r", encoding="ascii", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def laufzeit_s(text):
    """/proc/uptime: "12345.67 890.12" -> "12345"."""
    try:
        return str(int(float(text.split()[0])))
    except (AttributeError, IndexError, ValueError):
        return None


def last_1min(text):
    """/proc/loadavg: "0.52 0.41 0.30 1/234 5678" -> "0.52"."""
    try:
        return f"{float(text.split()[0]):.2f}"
    except (AttributeError, IndexError, ValueError):
        return None


def cpu_temp_c(text):
    """thermal_zone0/temp: Tausendstel Grad, "48312" -> "48.3"."""
    try:
        grad = int(text.strip()) / 1000.0
    except (AttributeError, ValueError):
        return None
    return f"{grad:.1f}" if -40.0 <= grad <= 150.0 else None


def ram_frei_mb(text):
    """/proc/meminfo: Zeile "MemAvailable:   512345 kB" -> "500"."""
    m = re.search(r"^MemAvailable:\s+(\d+)\s*kB", text or "", re.MULTILINE)
    return str(int(m.group(1)) // 1024) if m else None


def drossel_wert(text):
    """get_throttled als Zahl: "throttled=0x50005", "0x50005" oder "50005" (hexadezimal); None bei Unsinn."""
    try:
        return int(text.strip().split("=")[-1], 16)
    except (AttributeError, ValueError):
        return None


def unterspannung(text):
    """2 = Unterspannung jetzt, 1 = seit dem Start aufgetreten, 0 = nie."""
    wert = drossel_wert(text)
    if wert is None:
        return None
    if wert & 0x1:
        return "2"
    return "1" if wert & 0x10000 else "0"


def gedrosselt(text):
    """2 = der Pi ist jetzt gebremst (Takt begrenzt, gedrosselt oder Temperaturgrenze), 1 = seit dem Start schon, 0 = nie."""
    wert = drossel_wert(text)
    if wert is None:
        return None
    if wert & 0xE:
        return "2"
    return "1" if wert & 0xE0000 else "0"


def lies_drossel(lies_datei=lies, starte=subprocess.run):
    """Antwort der Firmware als Text: zuerst vcgencmd, sonst die Systemdatei; None, wenn beides nicht geht."""
    try:
        r = starte(VCGENCMD, capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and drossel_wert(r.stdout) is not None:
            return r.stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return lies_datei(DATEI_DROSSEL)


def frei_prozent(pfad, statvfs=None):
    """Freier Platz des Dateisystems in Prozent (fuer normale Benutzer nutzbarer Teil), None bei Fehler."""
    try:
        s = (statvfs or os.statvfs)(pfad)   # os.statvfs gibt es nur unter Linux, deshalb erst hier nachsehen
    except (OSError, AttributeError):
        return None
    if s.f_blocks <= 0:
        return None
    return str(int(round(100.0 * s.f_bavail / s.f_blocks)))


def stick_frei_prozent(pfad, ismount=os.path.ismount, statvfs=None):
    """Wie frei_prozent, aber "-1", wenn der Stick nicht eingehaengt ist (sonst kaeme der Wert der SD-Karte)."""
    if not ismount(pfad):
        return "-1"
    return frei_prozent(pfad, statvfs)


def broker_wert(name, nutzlast):
    """Wert aus $SYS als ganze Zahl ("12345 seconds" -> "12345"); None, wenn keine Zahl am Anfang steht."""
    try:
        text = nutzlast.decode("ascii", "replace") if isinstance(nutzlast, (bytes, bytearray)) else str(nutzlast)
    except Exception:   # pragma: no cover - decode mit "replace" wirft nicht
        return None
    m = re.match(r"\s*(\d+)", text)
    return m.group(1) if m else None


def pi_werte(stick=None, lies_datei=lies, drossel=None):
    """Alle lesbaren Werte des Pi als {name: text}. drossel = Antwort von get_throttled (None = selbst lesen)."""
    if drossel is None:
        drossel = lies_drossel(lies_datei)
    werte = {
        "laufzeit_s": laufzeit_s(lies_datei(DATEI_UPTIME)),
        "cpu_temp_c": cpu_temp_c(lies_datei(DATEI_TEMP)),
        "last_1min": last_1min(lies_datei(DATEI_LAST)),
        "ram_frei_mb": ram_frei_mb(lies_datei(DATEI_RAM)),
        "sd_frei_prozent": frei_prozent("/"),
        "unterspannung": unterspannung(drossel),
        "gedrosselt": gedrosselt(drossel),
    }
    if stick:
        werte["stick_frei_prozent"] = stick_frei_prozent(stick)
    return {k: v for k, v in werte.items() if v is not None}


def neuer_client(mqtt, client_id):
    # paho-mqtt 2.x verlangt die Callback-API-Version, 1.x kennt sie nicht
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    except AttributeError:
        return mqtt.Client(client_id=client_id)


def main():
    import paho.mqtt.client as mqtt

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    host = env("MQTT_HOST", "localhost")
    port = int(env("MQTT_PORT", "1883"))
    intervall = max(10, int(env("DIAGNOSE_INTERVALL_S", "60")))
    stick = env("DIAGNOSE_STICK") or None

    client = neuer_client(mqtt, "hausbroker-diagnose")
    if env("MQTT_USER"):
        client.username_pw_set(env("MQTT_USER"), env("MQTT_PASS", ""))
    client.will_set(TOPIC_ONLINE, "0", qos=1, retain=True)

    broker = {}                    # name -> letzter Wert aus $SYS
    sperre = threading.Lock()

    def verbunden(c, _userdata, _flags, rc, _props=None):
        log.info("MQTT verbunden (%s)", rc)
        c.publish(TOPIC_ONLINE, "1", qos=1, retain=True)
        with sperre:
            broker.clear()         # nach einem Broker-Neustart keine Werte von vorher weitergeben
        for t in SYS_TOPICS:
            c.subscribe(t, qos=0)

    def nachricht(_c, _userdata, msg):
        name = SYS_TOPICS.get(msg.topic)
        wert = broker_wert(name, msg.payload) if name else None
        if wert is not None:
            with sperre:
                broker[name] = wert

    client.on_connect = verbunden
    client.on_message = nachricht
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    client.connect_async(host, port, keepalive=60)
    client.loop_start()

    stopp = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopp.set())
    signal.signal(signal.SIGINT, lambda *_: stopp.set())

    stopp.wait(5)                  # dem Broker Zeit fuer die erste Statistik geben
    while not stopp.is_set():
        if client.is_connected():
            for name, wert in pi_werte(stick).items():
                client.publish(PI + name, wert, qos=0, retain=True)
            with sperre:
                kopie = dict(broker)
            for name, wert in kopie.items():
                client.publish(BROKER + name, wert, qos=0, retain=True)
        stopp.wait(intervall)

    if client.is_connected():
        try:
            client.publish(TOPIC_ONLINE, "0", qos=1, retain=True).wait_for_publish(5)
        except (RuntimeError, ValueError):
            pass   # sonst setzt der Broker "0" ueber den Last Will
    client.loop_stop()
    client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
