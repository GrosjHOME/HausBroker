#!/usr/bin/env python3
"""VW ID.3 Ladezustand via Tibber Data API -> ThingSpeak-Kanal 3514838 (E-Auto).

Laeuft auf dem Raspberry Pi als Einzel-Lauf (systemd-Timer alle 5 min), ersetzt den
Val-Town-Poller id3.ts (Val Town liefert von Tibber nur noch 403 und schaltet 2027 ab).
Dieselben ThingSpeak-Felder wie bisher, das Dashboard braucht keine Aenderung:
  field1 SoC %, field2 Reichweite km, field4 Ziel-SoC %, field5 Laden (1/0),
  field6 Stecker (1/0), field7 Restladezeit in min (0 = laedt nicht)

Tibber-Refresh-Tokens sind EINMAL-Tokens: jeder Refresh liefert einen neuen, der alte stirbt.
Der neue Token wird deshalb SOFORT und atomar in die Statusdatei geschrieben, bevor irgendetwas
anderes passiert. TIBBER_REFRESH_TOKEN aus der Env-Datei dient nur dem Start bzw. Neustart:
wird der gespeicherte Token abgelehnt, wird er versucht.

Konfiguration ueber Umgebungsvariablen (EnvironmentFile /etc/hausbroker/tibber.env):
  TIBBER_CLIENT_ID, TIBBER_CLIENT_SECRET, TIBBER_REFRESH_TOKEN, TS_WRITE_KEY
  TIBBER_STATE_FILE  optional, Standard $STATE_DIRECTORY/tibber_token.json
  MQTT_PASS          Passwort des Broker-Benutzers "tibber" (setup.sh traegt es ein); fehlt es, wird MQTT uebersprungen
  MQTT_HOST/MQTT_PORT/MQTT_USER  optional (localhost / 1883 / tibber)

Dieselben Werte gehen zusaetzlich retained an den lokalen MQTT-Broker (haus/auto/..., siehe baue_mqtt);
dort sammelt sie der Logger, und die Wallbox kann sie spaeter lesen. ThingSpeak und MQTT werden
unabhaengig voneinander versucht.
Aufruf:  tibber_poller.py [--dry-run]   (--dry-run schreibt nichts nach ThingSpeak)
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://thewall.tibber.com/connect/token"
BASE = "https://data-api.tibber.com/v1"
THINGSPEAK_URL = "https://api.thingspeak.com/update"
TIMEOUT_S = 30
USER_AGENT = "hausbroker-tibber/1.0"
ACCESS_PUFFER_S = 120   # Access-Token so viel frueher als abgelaufen behandeln
MQTT_PRAEFIX = "haus/auto"
MQTT_TIMEOUT_S = 10


class Fehler(Exception):
    pass


def env(name, pflicht=True):
    wert = (os.environ.get(name) or "").strip().strip("\"'").strip()
    if pflicht and not wert:
        raise Fehler(f"Umgebungsvariable {name} fehlt")
    return wert


def statusdatei():
    pfad = env("TIBBER_STATE_FILE", pflicht=False)
    if pfad:
        return pfad
    verz = os.environ.get("STATE_DIRECTORY", "/var/lib/hausbroker-tibber").split(":")[0]
    return os.path.join(verz, "tibber_token.json")


def lade_status(pfad):
    try:
        with open(pfad, encoding="utf-8") as f:
            daten = json.load(f)
        return daten if isinstance(daten, dict) else {}
    except (OSError, ValueError):
        return {}


def speichere_status(pfad, daten):
    """Atomar und mit fsync schreiben: ein Stromausfall darf die Token-Kette nicht zerreissen."""
    tmp = pfad + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(daten, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, pfad)


def http(url, daten=None, header=None):
    req = urllib.request.Request(url, data=daten, headers={"User-Agent": USER_AGENT, **(header or {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")[:200].replace("\n", " ")
        raise Fehler(f"HTTP {e.code} von {urllib.parse.urlsplit(url).netloc}: {text}") from None
    except (urllib.error.URLError, OSError) as e:
        raise Fehler(f"Netzwerkfehler bei {urllib.parse.urlsplit(url).netloc}: {e}") from None


def refresh(refresh_token):
    daten = urllib.parse.urlencode({
        "grant_type": "refresh_token", "refresh_token": refresh_token,
        "client_id": env("TIBBER_CLIENT_ID"), "client_secret": env("TIBBER_CLIENT_SECRET"),
    }).encode()
    antwort = http(TOKEN_URL, daten, {"Content-Type": "application/x-www-form-urlencoded"})
    try:
        return json.loads(antwort)
    except ValueError:
        raise Fehler("Token-Antwort ist kein JSON") from None


def hole_access_token(pfad):
    """Gueltigen Access-Token liefern: aus dem Zwischenspeicher, sonst per Refresh."""
    status = lade_status(pfad)
    if status.get("access_token") and status.get("access_bis", 0) > time.time():
        print("Access-Token aus dem Zwischenspeicher")
        return status["access_token"]

    kandidaten = []
    for quelle, token in (("gespeicherter Token", status.get("refresh_token")),
                          ("Token aus TIBBER_REFRESH_TOKEN", env("TIBBER_REFRESH_TOKEN", pflicht=False))):
        if token and token not in [t for _, t in kandidaten]:
            kandidaten.append((quelle, token))
    if not kandidaten:
        raise Fehler("Kein Refresh-Token: TIBBER_REFRESH_TOKEN eintragen")

    letzter = None
    for quelle, token in kandidaten:
        print(f"Versuche {quelle}, Laenge {len(token)} Zeichen")
        try:
            tok = refresh(token)
        except Fehler as e:
            letzter = e
            print(f"{quelle} abgelehnt: {e}")
            continue
        access = tok.get("access_token")
        if not access:
            letzter = Fehler("Token-Antwort ohne access_token")
            continue
        neu = tok.get("refresh_token")
        if not neu:
            print("WARN: Tibber hat keinen neuen Refresh-Token geliefert")
        # SOFORT sichern, bevor irgendetwas anderes passiert
        gueltig = tok.get("expires_in")
        speichere_status(pfad, {
            "refresh_token": neu or token,
            "access_token": access if isinstance(gueltig, (int, float)) and gueltig > ACCESS_PUFFER_S else None,
            "access_bis": time.time() + gueltig - ACCESS_PUFFER_S if isinstance(gueltig, (int, float)) else 0,
            "gespeichert": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        })
        print(f"OK mit {quelle}")
        return access
    raise Fehler("Kein gueltiger Refresh-Token mehr. Neu erzeugen und als TIBBER_REFRESH_TOKEN eintragen "
                 "(Statusdatei loeschen). Letzter Fehler: " + str(letzter))


def tibber(access, pfad):
    antwort = http(BASE + pfad, header={"Authorization": "Bearer " + access, "Accept": "application/json"})
    try:
        return json.loads(antwort)
    except ValueError:
        raise Fehler(f"Tibber {pfad}: Antwort ist kein JSON") from None


def liste(x, schluessel):
    return (x if isinstance(x, list) else (x or {}).get(schluessel)) or []


def finde_fahrzeug(access):
    """Fahrzeug = das Geraet mit Ladezustand (storage.stateOfCharge)."""
    for h in liste(tibber(access, "/homes"), "homes"):
        for d in liste(tibber(access, f"/homes/{h['id']}/devices"), "devices"):
            det = tibber(access, f"/homes/{h['id']}/devices/{d['id']}")
            caps = {c.get("id"): c.get("value") for c in det.get("capabilities", [])}
            if "storage.stateOfCharge" in caps:
                return caps
    return None


def baue_felder(v):
    reichweite_m = v.get("range.remaining")
    zeit_h = v.get("charging.timeToFullyCharged")
    laedt = v.get("charging.status") == "charging"
    return {
        "field1": v.get("storage.stateOfCharge"),
        "field2": round(reichweite_m / 1000) if isinstance(reichweite_m, (int, float)) else None,
        "field4": v.get("storage.targetStateOfCharge"),
        "field5": 1 if laedt else 0,
        "field6": 1 if v.get("connector.status") == "connected" else 0,
        # Restladezeit nur waehrend des Ladens sinnvoll, sonst 0 (kein alter Wert im Dashboard)
        "field7": round(zeit_h * 60) if laedt and isinstance(zeit_h, (int, float)) else 0,
    }


def thingspeak(felder):
    params = {"api_key": env("TS_WRITE_KEY")}
    params.update({k: v for k, v in felder.items() if v is not None})
    antwort = http(THINGSPEAK_URL + "?" + urllib.parse.urlencode(params)).strip()
    if antwort == "0":
        raise Fehler('ThingSpeak hat den Eintrag abgelehnt (Antwort "0", Limit 15 s oder falscher Key)')
    return antwort


def baue_mqtt(felder, jetzt=None):
    """Messwerte als (Topic, Nutzlast) fuer den lokalen Broker; fehlende Werte (None) werden ausgelassen.
    Dieselben Zahlen wie die ThingSpeak-Felder, Namen nach der Konvention der anderen Steuerungen."""
    zuordnung = (
        ("ladezustand_prozent", felder["field1"]),
        ("ziel_ladezustand_prozent", felder["field4"]),
        ("reichweite_km", felder["field2"]),
        ("stecker", felder["field6"]),
        ("laedt", felder["field5"]),
        ("restladezeit_min", felder["field7"]),
    )
    # stand = Zeitpunkt der letzten erfolgreichen Tibber-Abfrage (retained Werte haben sonst kein Alter)
    stand = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(jetzt))
    return [(f"{MQTT_PRAEFIX}/{name}", str(wert)) for name, wert in zuordnung if wert is not None] \
        + [(f"{MQTT_PRAEFIX}/stand", stand)]


def neuer_client(client_id):
    import paho.mqtt.client as mqtt
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    except AttributeError:
        return mqtt.Client(client_id=client_id)


def mqtt_senden(nachrichten):
    """Kurz mit dem Broker verbinden, alles retained (QoS 1) senden, trennen.
    Ohne MQTT_PASS ist MQTT nicht eingerichtet: nichts senden (None). Sonst Anzahl gesendeter Nachrichten."""
    benutzer = env("MQTT_USER", pflicht=False) or "tibber"
    passwort = env("MQTT_PASS", pflicht=False)
    if not passwort:
        return None
    host = env("MQTT_HOST", pflicht=False) or "localhost"
    port = int(env("MQTT_PORT", pflicht=False) or 1883)
    client = neuer_client("hausbroker-tibber")
    client.username_pw_set(benutzer, passwort)
    try:
        client.connect(host, port, keepalive=30)
    except OSError as e:
        raise Fehler(f"MQTT: Broker {host}:{port} nicht erreichbar: {e}") from None
    client.loop_start()
    try:
        infos = [client.publish(topic, nutzlast, qos=1, retain=True) for topic, nutzlast in nachrichten]
        for info in infos:
            info.wait_for_publish(timeout=MQTT_TIMEOUT_S)
        offen = [i for i in infos if not i.is_published()]
        if offen:
            raise Fehler(f"MQTT: {len(offen)} von {len(infos)} Nachrichten nicht bestaetigt "
                         f"(Benutzer {benutzer}, Passwort oder ACL pruefen)")
        return len(infos)
    finally:
        client.loop_stop()
        client.disconnect()


def main(argv):
    trocken = "--dry-run" in argv
    pfad = statusdatei()
    access = hole_access_token(pfad)
    fahrzeug = finde_fahrzeug(access)
    if not fahrzeug:
        raise Fehler("Kein Fahrzeug mit Ladezustand gefunden (ID.3 in der Tibber-App verbunden?)")
    felder = baue_felder(fahrzeug)
    nachrichten = baue_mqtt(felder)
    print(f"SoC={felder['field1']}% Ziel={felder['field4']}% {felder['field2']} km "
          f"Laden={fahrzeug.get('charging.status')} Stecker={fahrzeug.get('connector.status')} "
          f"Restzeit={felder['field7']} min")
    if trocken:
        print("--dry-run: nichts nach ThingSpeak und MQTT geschrieben")
        return 0
    # Beide Ziele einzeln versuchen: faellt eines aus, bekommt das andere trotzdem seinen Wert.
    fehler = []
    for name, senden in (("ThingSpeak", lambda: "Eintrag " + thingspeak(felder)),
                         ("MQTT", lambda: mqtt_senden(nachrichten))):
        try:
            ergebnis = senden()
        except Fehler as e:
            fehler.append(e)
            print(f"FEHLER {name}: {e}", file=sys.stderr)
            continue
        if ergebnis is None:
            print("MQTT nicht eingerichtet (MQTT_PASS fehlt): uebersprungen")
        elif name == "MQTT":
            print(f"MQTT: {ergebnis} Werte retained nach {MQTT_PRAEFIX}/ gesendet")
        else:
            print(f"{name}-{ergebnis}")
    if fehler:
        raise Fehler("; ".join(str(e) for e in fehler))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Fehler as e:
        print("FEHLER:", e, file=sys.stderr)
        sys.exit(1)
