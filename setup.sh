#!/usr/bin/env bash
# Einrichtung HausBroker auf dem Raspberry Pi (Raspberry Pi OS Lite 64-bit).
# Aufruf im geklonten Repo:  sudo ./setup.sh
# Kann mehrfach laufen: vorhandene Passwoerter und bridge.env bleiben erhalten.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Bitte mit sudo starten: sudo ./setup.sh"; exit 1; }
REPO="$(cd "$(dirname "$0")" && pwd)"

echo "== Pakete"
apt-get update -q
apt-get install -y -q mosquitto mosquitto-clients python3-paho-mqtt sqlite3

echo "== SD-Karte schonen: Systemjournal nur im RAM"
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/hausbroker.conf <<'EOF'
[Journal]
Storage=volatile
RuntimeMaxUse=30M
EOF
systemctl restart systemd-journald

echo "== Mosquitto"
install -m 644 "$REPO/mosquitto/hausbroker.conf" /etc/mosquitto/conf.d/hausbroker.conf
install -m 640 -o root -g mosquitto "$REPO/mosquitto/hausbroker.acl" /etc/mosquitto/hausbroker.acl

PASSWD=/etc/mosquitto/passwd
[ -f "$PASSWD" ] || { touch "$PASSWD"; }
chown root:mosquitto "$PASSWD"; chmod 640 "$PASSWD"

benutzer_anlegen() {   # $1 = Benutzer, $2 = Passwort (leer = nachfragen)
  if grep -q "^$1:" "$PASSWD"; then echo "   Benutzer $1 gibt es schon"; return; fi
  local pw="$2"
  if [ -z "$pw" ]; then read -r -s -p "   Passwort fuer MQTT-Benutzer $1: " pw; echo; fi
  mosquitto_passwd -b "$PASSWD" "$1" "$pw"
  echo "   Benutzer $1 angelegt"
}

mkdir -p /etc/hausbroker
ENVF=/etc/hausbroker/bridge.env
if [ ! -f "$ENVF" ]; then
  BRIDGE_PW="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
  sed "s/^MQTT_PASS=.*/MQTT_PASS=$BRIDGE_PW/" "$REPO/bridge/bridge.env.example" > "$ENVF"
  benutzer_anlegen bridge "$BRIDGE_PW"
else
  benutzer_anlegen bridge "$(sed -n 's/^MQTT_PASS=//p' "$ENVF")"
fi
# Logger (MQTT -> SQLite auf USB-Stick): eigener Benutzer "logger" (nur lesen) mit Zufallspasswort
LENV=/etc/hausbroker/logger.env
if [ ! -f "$LENV" ]; then
  LOGGER_PW="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
  sed "s/^MQTT_PASS=.*/MQTT_PASS=$LOGGER_PW/" "$REPO/logger/logger.env.example" > "$LENV"
  benutzer_anlegen logger "$LOGGER_PW"
else
  benutzer_anlegen logger "$(sed -n 's/^MQTT_PASS=//p' "$LENV")"
fi
# Diagnose (Zustand von Pi und Broker -> haus/pi/..., haus/broker/...): eigener Benutzer "diagnose" mit Zufallspasswort
DENV=/etc/hausbroker/diagnose.env
if [ ! -f "$DENV" ]; then
  DIAGNOSE_PW="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
  sed "s/^MQTT_PASS=.*/MQTT_PASS=$DIAGNOSE_PW/" "$REPO/diagnose/diagnose.env.example" > "$DENV"
  benutzer_anlegen diagnose "$DIAGNOSE_PW"
else
  benutzer_anlegen diagnose "$(sed -n 's/^MQTT_PASS=//p' "$DENV")"
fi
# Tibber-Poller (ID.3 -> haus/auto/...): eigener Benutzer "tibber" (nur haus/auto/# schreiben) mit Zufallspasswort.
# Die tibber.env legt man von Hand an (README); hier wird nur das MQTT-Passwort nachgetragen.
TENV=/etc/hausbroker/tibber.env
if [ -f "$TENV" ]; then
  if grep -q '^MQTT_PASS=' "$TENV"; then
    benutzer_anlegen tibber "$(sed -n 's/^MQTT_PASS=//p' "$TENV")"
  else
    TIBBER_PW="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
    # fuehrender Umbruch: falls die Datei nicht mit einem endet
    printf '\nMQTT_USER=tibber\nMQTT_PASS=%s\n' "$TIBBER_PW" >> "$TENV"
    mosquitto_passwd -b "$PASSWD" tibber "$TIBBER_PW"   # setzt das Passwort auch, falls der Benutzer schon existiert
    echo "   Benutzer tibber angelegt, MQTT_PASS in $TENV eingetragen"
  fi
else
  echo "Hinweis: $TENV fehlt noch (siehe README, ID.3-Ladezustand); danach setup.sh nochmals ausfuehren (MQTT-Benutzer tibber)."
fi
# Neue Einstellungen in eine bestehende bridge.env nachtragen (die Datei wird sonst nie ueberschrieben)
if ! grep -q '^PUMPWERK_URL=' "$ENVF"; then
  {
    echo "# Pumpwerk-Ereignisse an den Cloudflare Worker (/pumpwerk): PUMPWERK_TOKEN = Passwort wie das Worker-Secret eintragen"
    sed -n 's/^\(PUMPWERK_URL=.*\)$/\1/p;s/^\(PUMPWERK_TOKEN=.*\)$/\1/p' "$REPO/bridge/bridge.env.example"
  } >> "$ENVF"
  echo "Hinweis: PUMPWERK_TOKEN in $ENVF eintragen, sonst bleibt die Weitergabe der Pumpwerk-Ereignisse aus."
fi
# Reserveleistung der Wallbox per App (Worker /wallbox): Adresse und Intervall nachtragen, das Passwort ist PUMPWERK_TOKEN (schon oben)
if ! grep -q '^WALLBOX_URL=' "$ENVF"; then
  {
    echo "# Reserveleistung der Wallbox per App (Worker /wallbox); braucht PUMPWERK_TOKEN"
    sed -n 's/^\(WALLBOX_URL=.*\)$/\1/p;s/^\(RESERVE_INTERVALL_S=.*\)$/\1/p' "$REPO/bridge/bridge.env.example"
  } >> "$ENVF"
  echo "Hinweis: WALLBOX_URL in $ENVF eingetragen; die Reserve per App laeuft, sobald PUMPWERK_TOKEN gesetzt ist."
fi
benutzer_anlegen heizung ""   # dieses Passwort kommt in Secrets.h der Austragungssteuerung
benutzer_anlegen pv ""        # dieses Passwort kommt in Secrets.h der PV-Anlage
benutzer_anlegen boiler ""    # dieses Passwort kommt in Secrets.h der Boilersteuerung
benutzer_anlegen pumpwerk ""  # dieses Passwort kommt in Secrets.h des Pumpwerk-Loggers
benutzer_anlegen wallbox ""   # dieses Passwort kommt in Secrets.h der Wallbox-Steuerung
benutzer_anlegen stefan ""    # zum Mitlesen
chmod 640 "$PASSWD"

systemctl enable mosquitto
systemctl restart mosquitto

echo "== Bridge"
id hausbroker >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin hausbroker
install -d /opt/hausbroker/bridge
install -m 755 "$REPO/bridge/hausbroker_bridge.py" /opt/hausbroker/bridge/
chown root:hausbroker "$ENVF"; chmod 640 "$ENVF"
install -m 644 "$REPO/systemd/hausbroker-bridge.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable hausbroker-bridge
systemctl restart hausbroker-bridge

echo "== Logger (SQLite auf USB-Stick)"
install -d /opt/hausbroker/logger
install -m 755 "$REPO/logger/hausbroker_logger.py" /opt/hausbroker/logger/
chown root:hausbroker "$LENV"; chmod 640 "$LENV"
install -m 644 "$REPO/systemd/hausbroker-logger.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable hausbroker-logger
systemctl restart hausbroker-logger
LOG_MOUNT="$(sed -n 's/^LOG_MOUNT=//p' "$LENV")"
if [ -n "$LOG_MOUNT" ] && ! mountpoint -q "$LOG_MOUNT"; then
  echo "Hinweis: $LOG_MOUNT ist nicht eingehaengt - der Logger puffert nur im Speicher. USB-Stick einrichten: README, Abschnitt Logger."
fi

echo "== Diagnose (Pi und Broker)"
install -d /opt/hausbroker/diagnose
install -m 755 "$REPO/diagnose/hausbroker_diagnose.py" /opt/hausbroker/diagnose/
chown root:hausbroker "$DENV"; chmod 640 "$DENV"
install -m 644 "$REPO/systemd/hausbroker-diagnose.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable hausbroker-diagnose
systemctl restart hausbroker-diagnose

# Tibber-Poller: nur aktualisieren, wenn er schon von Hand eingerichtet wurde (README, ID.3-Ladezustand) - Skript und
# Dienstdateien aus dem Repo nachziehen und den Timer neu laden, damit Aenderungen am Timer auch ankommen.
if [ -f "$TENV" ] && [ -f /etc/systemd/system/hausbroker-tibber.timer ]; then
  echo "== Tibber-Poller (ID.3) aktualisieren"
  install -d /opt/hausbroker/tibber
  install -m 755 "$REPO/tibber/tibber_poller.py" /opt/hausbroker/tibber/
  install -m 644 "$REPO/systemd/hausbroker-tibber.service" "$REPO/systemd/hausbroker-tibber.timer" /etc/systemd/system/
  systemctl daemon-reload
  if systemctl is-enabled --quiet hausbroker-tibber.timer; then
    systemctl restart hausbroker-tibber.timer
  fi
fi

echo "== Monatsbericht (Mail am 1. des Monats)"
MENV=/etc/hausbroker/monatsbericht.env
install -d /opt/hausbroker/monatsbericht
install -m 755 "$REPO/monatsbericht/monatsbericht.py" /opt/hausbroker/monatsbericht/
install -m 644 "$REPO/systemd/hausbroker-monatsbericht.service" "$REPO/systemd/hausbroker-monatsbericht.timer" /etc/systemd/system/
systemctl daemon-reload
if [ -f "$MENV" ]; then
  chown root:hausbroker "$MENV"; chmod 640 "$MENV"
  systemctl enable --now hausbroker-monatsbericht.timer
else
  echo "Hinweis: $MENV fehlt noch (Vorlage: monatsbericht/monatsbericht.env.example, siehe README, Monatsbericht); danach setup.sh nochmals ausfuehren."
fi

echo "== Weboberflaeche (Port 8080)"
install -d -m 755 /opt/hausbroker/web
install -m 644 "$REPO/web/index.html" /opt/hausbroker/web/index.html
install -m 644 "$REPO/systemd/hausbroker-web.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable hausbroker-web
systemctl restart hausbroker-web

echo
echo "Fertig. Pruefen:"
echo "  systemctl status mosquitto hausbroker-bridge hausbroker-logger hausbroker-diagnose hausbroker-web"
echo "  systemctl list-timers hausbroker-tibber.timer hausbroker-monatsbericht.timer"
echo "  Browser: http://hausbroker.local:8080/"
echo "  journalctl -u hausbroker-bridge -f"
echo "  mosquitto_sub -h localhost -u stefan -P <passwort> -t 'haus/#' -v"
