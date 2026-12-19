#!/bin/bash
# Gespeicherte Werte (retained) einzelner Topics im Broker loeschen, z. B. nach dem Umbenennen eines Topics:
# Das alte Topic bleibt sonst mit seinem letzten Wert im Broker (und in der Web-Ansicht) stehen.
#
# Aufruf auf dem Pi (fragt nach dem sudo-Passwort, das Broker-Passwort der Bridge steht in
# /etc/hausbroker/bridge.env und wird nirgends ausgegeben):
#   sudo ./mosquitto/retained-loeschen.sh haus/heizung/laufzeit_s haus/wallbox/thingspeak_status
#
# Geloescht wird mit einer leeren, retained Nachricht im Namen des Benutzers "bridge" (darf unter haus/# schreiben).
# Die Werte in der Datenbank des Loggers bleiben erhalten (der Logger speichert eine leere Nachricht als leeren Wert).
set -eu

if [ "$#" -eq 0 ]; then
  echo "Aufruf: sudo $0 <topic> [<topic> ...]" >&2
  exit 1
fi
if [ "$(id -u)" -ne 0 ]; then
  echo "Bitte mit sudo starten (die Zugangsdaten in /etc/hausbroker/bridge.env sind nur fuer root lesbar)." >&2
  exit 1
fi

# shellcheck disable=SC1091
. /etc/hausbroker/bridge.env

for topic in "$@"; do
  case "$topic" in
    haus/*) ;;
    *) echo "uebersprungen (kein Topic unter haus/): $topic" >&2; continue ;;
  esac
  mosquitto_pub -h "${MQTT_HOST:-localhost}" -p "${MQTT_PORT:-1883}" -u "$MQTT_USER" -P "$MQTT_PASS" \
    -t "$topic" -r -n
  echo "geloescht: $topic"
done
