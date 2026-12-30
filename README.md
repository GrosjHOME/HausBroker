# HausBroker

Lokale Drehscheibe der Hausautomation auf einem **Raspberry Pi 3 Model B**:
ein MQTT-Broker (Mosquitto) im Heimnetz und eine Bridge, die alles übernimmt,
was HTTPS braucht. Die Arduino-Steuerungen mit Ethernet-Shield können kein TLS
und sprechen deshalb nur noch mit dem lokalen Broker.

```mermaid
flowchart LR
  TI["Tibber<br/>(VW ID.3)"]
  TS1[("ThingSpeak<br/>ID.3-Kanal")]
  ARD["Arduino-Steuerungen<br/>PV · Wallbox · Heizung<br/>Boiler · Pumpwerk"]
  TS2[("ThingSpeak<br/>Kanäle der Steuerungen")]
  CFW["Cloudflare Worker<br/>zuhause"]

  subgraph PI["HausBroker (Raspberry Pi, Heimnetz)"]
    direction TB
    TP["Tibber-Poller<br/>alle 5 min"]
    MQ["Mosquitto<br/>MQTT-Broker"]
    BR["Bridge"]
    LG["Logger<br/>SQLite auf USB-Stick"]
  end

  TI --> TP
  TP --> TS1
  TP -->|"haus/auto/…"| MQ
  ARD <-->|"MQTT"| MQ
  ARD -->|"Messwerte"| TS2
  MQ --> LG
  MQ <--> BR
  BR -->|"Pumpwerk-Ereignisse"| CFW
  CFW -->|"Asche-Prognose"| BR
```

Die Bridge arbeitet in beide Richtungen: Sie holt Werte vom Cloudflare Worker und stellt sie lokal bereit
(Asche-Prognose), und sie schickt Ereignisse der Steuerungen an den Worker (Pumpwerk). Der Worker ersetzt seit 12/2026 Val Town
(Repo `StefansHomeDashboard`, Ordner `cloudflare/`). Auf dem Pi laufen ausserdem der Tibber-Poller und der Monatsbericht
(Abschnitte weiter unten). Das Gesamtbild mit Dashboard, Wächter und E-Mail steht im README von `StefansHomeDashboard`, Abschnitt «Datenfluss».

Fällt das Internet aus, läuft alles Lokale weiter; nur Werte aus der Cloud
werden alt. Jede Steuerung muss auch **ohne den Pi** sinnvoll weiterlaufen
(lokale Schutzfunktionen bleiben in der Steuerung).

## Stand

**Asche-Prognose (PoC):** Die Prognose der Aschebox (Wächter im Cloudflare Worker, siehe Repo
`StefansHomeDashboard`) kommt per MQTT an die Austragungssteuerung, die sie
auf dem LCD und an der Störlampe anzeigt.

**Messwerte:** PV-Anlage, Boiler und Pumpwerk veröffentlichen ihre Werte zusätzlich zu ThingSpeak per MQTT (Tabelle unten);
der Boiler nimmt die PV-Leistung zuerst vom Broker. Die Ereignisse des Pumpwerks (exakte Pausen) gibt die Bridge an den Cloudflare Worker weiter
(Abschnitt «Pumpwerk-Ereignisse an den Cloudflare Worker»).

| Topic | Retained | Nutzlast | Wer |
|---|---|---|---|
| `haus/heizung/asche` | ja | `<prozent>;<tage_bis_voll>` z. B. `87;2` | Bridge → Austragungssteuerung |
| `haus/heizung/asche/json` | ja | ganze Prognose vom Cloudflare Worker (JSON) | Bridge |
| `haus/bridge/online` | ja | `1` / `0` (Last Will) | Bridge |
| `haus/bridge/ereignisse_offen` | ja | Anzahl Pumpwerk-Ereignisse, die noch nicht an den Worker gesendet sind (`0` = alles gesendet) | Bridge |
| `haus/bridge/diagnose/worker_ok` `…/worker_fehler_folge` | ja | `1` / `0`: letzter Abruf beim Cloudflare Worker gelungen; gescheiterte Abrufe in Folge. Bei jedem Abruf neu (alle 5 min) – wird der Wert älter, steht die Bridge | Bridge |
| `haus/pi/online` | ja | `1` / `0` (Last Will) | Diagnose-Dienst |
| `haus/pi/diagnose/…` | ja | **Zustand des Raspberry Pi**, einmal pro Minute: `laufzeit_s`, `cpu_temp_c`, `last_1min`, `ram_frei_mb`, `sd_frei_prozent`, `stick_frei_prozent`, `unterspannung`, `gedrosselt` (siehe «Diagnose von Pi und Broker») | Diagnose-Dienst |
| `haus/broker/diagnose/…` | ja | **Zustand des Brokers**, einmal pro Minute aus der Statistik von Mosquitto (`$SYS/…`): `laufzeit_s`, `clients_verbunden`, `clients_hoechstwert`, `nachrichten_verworfen` | Diagnose-Dienst |
| `haus/heizung/online` | ja | `1` / `0` (Last Will) | Austragungssteuerung |
| `haus/heizung/kessel_oben_c` `…/kessel_mitte_c` `…/temp_vor_bunker_c` `…/kessel_min_c` `…/kessel_max_c` `…/abgas_c` | ja | Temperatur in °C, eine Nachkommastelle, alle 5 s (Lesezyklus der Sensoren); Min/Max seit letztem Reset | Austragungssteuerung |
| `haus/heizung/fuellstand_prozent` | ja | Schnitzel-Füllstand Tagesbunker in %, eine Nachkommastelle, alle 5 s | Austragungssteuerung |
| `haus/heizung/austragung_status` | ja | Klartext: `aus`, `automat_bereit`, `automat_wenig`, `automat_normal`, `automat_viel`, `hand_ein`, `stoerung_zu_lange`, `stoerung_uebertemperatur` (vor dem Tagesbunker); sofort bei Änderung, sonst alle 60 s | Austragungssteuerung |
| `haus/heizung/austragung_ein` `…/austragung_automat` `…/austragung_hand` | ja | `1` / `0`: Motor läuft, Schalter Automatik, Schalter Hand; sofort bei Änderung, sonst alle 60 s | Austragungssteuerung |
| `haus/heizung/fuellmode` | ja | `WENIG` / `NORMAL` / `VIEL` (Poti), sofort bei Änderung, sonst alle 60 s | Austragungssteuerung |
| `haus/heizung/stoerung_zu_lange` `…/stoerung_wenig_schnitzel` `…/stoerung_kessel_kalt` `…/stoerung_uebertemperatur` `…/asche_leeren` | ja | `1` / `0`: Störungen bzw. Hinweis; sofort bei Änderung, sonst alle 60 s. `stoerung_uebertemperatur` = Kessel über 98 °C | Austragungssteuerung |
| `haus/heizung/stoerung_uebertemperatur_bunker` `…/stoerung_fuehler_kessel_oben` `…/stoerung_fuehler_kessel_mitte` `…/stoerung_fuehler_vor_bunker` | ja | `1` / `0`: Übertemperatur vor dem Tagesbunker (ab 40 °C, Austragung gesperrt); Temperaturfühler liefert seit 1 min keinen Wert (ohne den Fühler vor dem Bunker spricht die Übertemperatur-Abschaltung nicht an) | Austragungssteuerung |
| `haus/heizung/sd_ok` | ja | `1` / `0`: SD-Karte in Ordnung; sofort bei Änderung, sonst alle 60 s | Austragungssteuerung |
| `haus/heizung/diagnose/…` `haus/pv/diagnose/…` `haus/boiler/diagnose/…` `haus/pumpwerk/diagnose/…` `haus/wallbox/diagnose/…` | ja | **Netz-Diagnose**, bei allen fünf Arduinos dieselben zwölf Werte, sofort bei Änderung, sonst alle 60 s: `thingspeak_status` (Code des letzten ThingSpeak-Schreibens, `200` = ok), `thingspeak_fehler` (Fehler in Folge), `thingspeak_letzter_fehler` (letzter Code ungleich `200`), `thingspeak_fehler_summe` (Fehler seit dem Start), `thingspeak_neustarts` (Netz-Neustarts seit dem Start), `netz_neustart_grund` (`keiner`, `thingspeak`, `dhcp`, bei der Heizung auch `mqtt_und_thingspeak`), `mqtt_verbindungen` (MQTT-Verbindungen seit dem Start, jeder Broker-Neustart zählt mit), `mqtt_fehler` (PubSubClient-Code der letzten Trennung: `-4` Keep-Alive, `-3` Verbindung verloren, `-1` selbst getrennt), `eth_chip` (`W5100`/`W5500`), `arduino_laufzeit_s` (Sekunden seit dem Start; fällt der Wert zurück, ist der Arduino neu gestartet, sonst hing nur das Netz), `freier_ram` und `freier_ram_min` (freier Arbeitsspeicher jetzt und tiefster Stand seit dem Start, Bytes). Was ein Netz-Neustart je Gerät genau ist, steht im README des jeweiligen Repos | Austragungssteuerung, PV-Anlage, Boilersteuerung, Pumpwerk-Logger, Wallbox-Steuerung |
| `haus/prioritaet` | ja | **Vorrang Boiler/Auto**, gesetzt per Web-Ansicht oder `mosquitto_pub`: `boiler` (Standard, auch wenn das Topic fehlt) oder `auto`, siehe unten | Benutzer `stefan` → Boiler, Wallbox |
| `haus/pv/leistung` | **nein** | aktuelle PV-Leistung in W, z. B. `2400` (`0` nachts), alle 2 s | PV-Anlage → Boilersteuerung |
| `haus/pv/energie/tag` `…/monat` `…/jahr` `…/gestern` `…/letzter_monat` | ja | Energie in kWh, eine Nachkommastelle, einmal pro Minute | PV-Anlage |
| `haus/pv/online` | ja | `1` / `0` (Last Will) | PV-Anlage |
| `haus/pv/wr5/tracker1/spannung_v` … `haus/pv/wr6/tracker3/spannung_v` | ja | Spannung je MPP-Tracker in V (eine Nachkommastelle), einmal pro Minute; 6 Topics (WR 5 und 6, Tracker 1–3) | PV-Anlage |
| `haus/pv/wr5/tracker1/strom_a` … `haus/pv/wr6/tracker3/strom_a` | ja | Strom je MPP-Tracker in A (eine Nachkommastelle), einmal pro Minute; 6 Topics | PV-Anlage |
| `haus/pv/dc_spannung_mittel_v` `haus/pv/sd_ok` | ja | mittlere Tracker-Spannung beider WR in V (ThingSpeak Feld 8) bzw. `1` = SD-Karte in Ordnung (Feld 7) | PV-Anlage |
| `haus/pv/energie/gesamt` `…/letztes_jahr` | ja | Gesamtertrag seit Inbetriebnahme bzw. Ertrag letztes Jahr in kWh | PV-Anlage |
| `haus/pv/kommunikationsfehler_heute` | ja | Anzahl Kommunikationsfehler mit den Wechselrichtern heute | PV-Anlage |
| `haus/pv/tagesmittel/wr5/tracker1/strom_a` … `…/wr6/tracker3/strom_a` `haus/pv/tagesmittel/pac_w` | ja | Tages-Mittelwerte 11–13 Uhr (wie ThingSpeak Kanal 2): Strom je Tracker in A, mittlere Leistung in W; einmal pro Tag nach 13 Uhr | PV-Anlage |
| `haus/boiler/online` | ja | `1` / `0` (Last Will) | Boilersteuerung |
| `haus/boiler/temp_mitte` `…/temp_unten` | ja | Boilertemperatur in °C, eine Nachkommastelle, einmal pro Minute (bei Sensorfehler nicht gesendet) | Boilersteuerung |
| `haus/boiler/ladeleistung` | ja | aktuelle Ladestufe in W (`0` / `1000` / `1800` / `4000`) | Boilersteuerung |
| `haus/boiler/einschaltleistung` | ja | minimale PV-Leistung zum Einschalten in W | Boilersteuerung |
| `haus/boiler/pv_verwendet` | ja | PV-Wert in W, mit dem die Steuerung rechnet | Boilersteuerung |
| `haus/boiler/pv_quelle` | ja | `mqtt` oder `thingspeak` | Boilersteuerung |
| `haus/boiler/voll` | ja | `1` = Boiler voll geladen, sonst `0` | Boilersteuerung |
| `haus/boiler/sensorfehler` | ja | `1` = Temperatursensor defekt, sonst `0` | Boilersteuerung |
| `haus/boiler/prioritaet` `…/wallbox_abzug_w` | ja | `boiler` / `auto`: so hat der Boiler im letzten Zyklus gerechnet; im Modus `auto` die Wallbox-Ladeleistung in W, die er von der PV-Leistung abgezogen hat (sonst `0`) | Boilersteuerung |
| `haus/pumpwerk/betrieb` `…/stoerung` | ja | `1` = Pumpe läuft / Störung aktiv, sonst `0`; wird bei jedem Wechsel sofort gesendet | Pumpwerk-Logger |
| `haus/pumpwerk/einschaltungen_heute` `…/einschaltungen_gesamt` | ja | Anzahl Einschaltungen (ThingSpeak field2/field4) | Pumpwerk-Logger |
| `haus/pumpwerk/laufzeit_heute_s` `…/laufzeit_gesamt_s` `…/laufzeit_gesamt_h` | ja | Laufzeit in s bzw. Dezimalstunden mit 3 Stellen (field3/field5) | Pumpwerk-Logger |
| `haus/pumpwerk/stoerzeit_heute_s` `…/stoerzeit_gesamt_s` | ja | Störzeit in s (field7/field8) | Pumpwerk-Logger |
| `haus/pumpwerk/status` | ja | Klartext `Pumpe ein` / `laeuft` / `aus` / `wartet` (ThingSpeak-Status) | Pumpwerk-Logger |
| `haus/pumpwerk/pause_letzte_s` `…/pause_min_heute_s` `…/pause_min_gesamt_s` | ja | Pause zwischen zwei Einschaltungen in s, auf die Millisekunde gemessen: letzte, kürzeste heute, kürzeste seit Beginn (leer = noch keine gemessen) | Pumpwerk-Logger |
| `haus/pumpwerk/ereignis` | **nein** | JSON je Ein-/Ausschalten: `{"typ":"start","t":<UTC-Epoche>,"pause_s":123.456}` bzw. `{"typ":"stopp","t":…,"lauf_s":12.345}` | Pumpwerk-Logger |
| `haus/pumpwerk/online` | ja | `1` / `0` (Last Will) | Pumpwerk-Logger |
| `haus/wallbox/verfuegbare_leistung_w` `…/ist_leistung_w` `…/leistung_geglaettet_w` | ja | Leistung in W: verfügbar (PV − Boiler − Reserve), aktuelle Ladeleistung (alle 5 s), geglättet über ca. 7 min (ThingSpeak field3/4/7) | Wallbox-Steuerung |
| `haus/wallbox/ladestrom_vorgabe_a` `…/timeout_ms` | ja | Stromvorgabe an die Wallbox in A (eine Nachkommastelle) bzw. Timeout in ms (field6/5) | Wallbox-Steuerung |
| `haus/wallbox/fahrzeugstatus` `…/status` | ja | `65` / `66` / `67` = A / B / C (IEC 61851, field8) und Klartext `Getrennt` / `Laedt nicht` / `Laedt`; wird bei jedem Wechsel sofort gesendet | Wallbox-Steuerung |
| `haus/wallbox/phasen` `…/pv_leistung_w` `…/boiler_leistung_w` `…/reserve_leistung_w` `…/energie_ladevorgang_roh` | ja | `1` oder `3` Phasen; PV-, Boiler- und Reserveleistung in W, mit denen gerechnet wurde; Energie des Ladevorgangs unverändert aus Register 430/431 (Einheit ungeklärt) | Wallbox-Steuerung |
| `haus/wallbox/reserve_soll` | ja | **Reserveleistung per App**, gesetzt per Dashboard (über Worker und Bridge), Web-Ansicht oder `mosquitto_pub`: `poti` (Standard, auch wenn das Topic fehlt) oder Watt von −11000 bis 11000, siehe unten | Benutzer `stefan`, Bridge, Wallbox-Steuerung (bei Poti-Impuls) |
| `haus/wallbox/reserve_quelle` `…/reserve_poti_w` | ja | `poti` / `app`: woher die Reserve des letzten Regelzyklus kam; Stellung des Potis in W (auch im App-Modus) | Wallbox-Steuerung |
| `haus/wallbox/ladeziel_soll` | ja | **Ladeziel an der Wallbox**, gesetzt per Web-Ansicht Dashboard (über Worker und Bridge) oder `mosquitto_pub`: `aus` (Standard, auch wenn das Topic fehlt) oder ganze Zahl von 30 bis 100 (%), siehe unten | Benutzer `stefan`, Bridge |
| `haus/wallbox/ladeziel` `…/ladeziel_status` | ja | `aus` oder das Ziel in %, mit dem die Wallbox im letzten Regelzyklus gerechnet hat; `aus` / `offen` (Ziel nicht erreicht, Laden frei) / `erreicht` (Stromvorgabe 0 A) / `kein_wert` (kein frischer Ladezustand, lädt ohne Grenze) | Wallbox-Steuerung |
| `haus/wallbox/pv_quelle` | ja | `mqtt` oder `thingspeak`: woher die PV-Leistung des letzten Regelzyklus kam | Wallbox-Steuerung |
| `haus/wallbox/prioritaet` | ja | `boiler` / `auto`: so hat die Wallbox im letzten Regelzyklus gerechnet (bei `auto` ist `boiler_leistung_w` = `0`, nichts abgezogen) | Wallbox-Steuerung |
| `haus/wallbox/online` | ja | `1` / `0` (Last Will) | Wallbox-Steuerung |
| `haus/auto/ladezustand_prozent` `…/ziel_ladezustand_prozent` `…/reichweite_km` | ja | ID.3 über die Tibber Data API: Ladezustand und Ziel-Ladezustand in %, Reichweite in km (ThingSpeak field1/4/2); fehlt ein Wert bei Tibber, wird das Topic nicht gesendet | Tibber-Poller (Pi) |
| `haus/auto/stecker` `…/laedt` `…/restladezeit_min` | ja | `1` / `0`: Stecker steckt bzw. Fahrzeug lädt; Restladezeit in min, `0` = lädt nicht (field6/5/7) | Tibber-Poller (Pi) |
| `haus/auto/stand` | ja | Zeitpunkt der letzten erfolgreichen Abfrage (ISO 8601 mit Zeitzone); alle 5 min, so erkennt man alte Werte | Tibber-Poller (Pi) |

`prozent` und `tage_bis_voll`: `-1` = unbekannt (keine Prognose, ausserhalb
der Heizsaison oder Prognose älter als 120 min), `tage_bis_voll` `0` = jetzt
bzw. heute voll, `999` = über 120 Tage (z. B. direkt nach einer Leerung).
Die Bridge publiziert alle 5 min neu, auch unverändert: Kommt bei der
Steuerung 45 min nichts, gilt der Wert als veraltet.

### PV-Leistung für den Boiler

Die PV-Anlage veröffentlicht die Werte von ThingSpeak (Felder 1–6): die Leistung
alle 2 s, die Energiewerte einmal pro Minute. `haus/pv/leistung` ist bewusst **nicht retained**: Jede
Nachricht, die ankommt, ist frisch. Eine retained Nachricht hätte kein Alter,
der Boiler könnte einen gestrigen Wert nicht erkennen.

Die Boilersteuerung nimmt die PV-Leistung **zuerst vom Broker**. Sie gilt, wenn
die letzte Nachricht höchstens 30 s alt ist und `haus/pv/online` nicht `0`
ist. Sonst (Broker weg, PV-Steuerung weg, Netz gestört) liest sie den Wert
wie bisher von **ThingSpeak** (Kanal 172430, Feld 1). Beide Wege sind
unabhängig: Fällt der Pi aus, ändert sich für den Boiler nichts ausser der
Quelle; sie steht im ThingSpeak-Status des Boiler-Kanals.

Die Wallbox-Steuerung macht es genauso, für **PV- und Boilerleistung**: zuerst vom Broker
(`haus/pv/leistung`, höchstens 30 s alt; `haus/boiler/ladeleistung`, höchstens 150 s alt; jeweils nur, wenn
`…/online` nicht `0` ist), sonst Rückfall auf ThingSpeak. Die Quelle der PV-Leistung steht in
`haus/wallbox/pv_quelle`. Dafür darf der Benutzer `wallbox` in der ACL diese vier Topics lesen.

### Vorrang Boiler/Auto

Beide Steuerungen teilen sich die PV-Leistung. Wer zuerst nimmt, entscheidet `haus/prioritaet`
(retained, Werte `boiler` oder `auto`). Der Vorrang zieht nur in **eine** Richtung ab, damit sich die
Regler nicht gegenseitig aufschaukeln:

| Modus | Boiler rechnet mit | Wallbox rechnet mit |
|---|---|---|
| `boiler` (Standard, wie bisher) | PV | PV − Boiler − Reserve |
| `auto` | PV − Ist-Leistung der Wallbox (`haus/wallbox/ist_leistung_w`, höchstens 60 s alt) | PV − Reserve |

- **Umschalten:** in der Web-Ansicht (Knöpfe «Boiler zuerst» / «Auto zuerst», Anmeldung als `stefan`),
  im Dashboard (Tab Wallbox, Kachel «Vorrang PV-Strom», auch von unterwegs),
  oder auf dem Pi: `mosquitto_pub -u stefan -P <Passwort> -r -t haus/prioritaet -m auto`.
- **Von unterwegs:** Die Bridge gleicht `haus/prioritaet` mit dem Cloudflare Worker ab, im selben Abruf wie die Reserveleistung
  (Pfad `/wallbox`, Feld `vorrang`; `WALLBOX_URL`, `PUMPWERK_TOKEN`). Ein neuer Wunsch aus dem Dashboard geht an den Broker, eine
  Änderung in der Web-Ansicht zurück an den Worker; nach einem Neustart der Bridge gilt der Stand im Broker. Die Bridge meldet
  ausserdem, womit Boiler und Wallbox rechnen (`haus/boiler/prioritaet`, `haus/wallbox/prioritaet`), damit das Dashboard
  «übernommen» zeigt.
  Beide Steuerungen lesen den Modus beim Verbinden (retained) und bei jeder Änderung; gerechnet wird beim
  nächsten Zyklus (≤ 1 min). In der Übergangszeit kann kurz doppelt oder gar nicht abgezogen werden.
- **Sicherer Standard:** Fehlt das Topic oder ist es etwas anderes als `auto`, gilt `boiler`. Die Wallbox
  rechnet im Modus `auto` nur bei bestehender Broker-Verbindung ohne Boiler-Abzug; der Boiler zieht nichts ab,
  wenn die Wallbox-Leistung nicht frisch ist oder die Wallbox `offline` meldet. Fällt der Broker aus, rechnen
  beide wie im Modus `boiler`.
- **Ohne Auto:** Ist kein Fahrzeug angesteckt (Status A) oder lädt es nicht, ist die Wallbox-Leistung 0, der Boiler
  bekommt also auch im Modus `auto` die ganze PV-Leistung.
- **Schalter «50 Grad laden»** am Boiler bleibt eine Netz-Zwangsladung mit 4 kW (bei PV unter 6 kW) und
  wird im Modus `auto` von der Wallbox **nicht** berücksichtigt: das Auto bekommt dann PV − Reserve, der Boiler
  zieht zusätzlich Netzstrom.
- Der gewählte Modus steht in `haus/boiler/prioritaet` bzw. `haus/wallbox/prioritaet`, so wie dort gerechnet wurde.
- Die Retained-Nachricht überlebt einen Neustart des Brokers; nach einem Absturz kann sie bis zu 30 min
  alt sein (`autosave_interval`), dann gilt wieder der zuletzt gespeicherte Modus.

### Ladeziel an der Wallbox

Das Ziel im Auto lässt sich von hier aus nicht setzen (VW hat den Zugang für fremde Programme gesperrt, Stand 25.12.2026). Stattdessen
beendet die **Wallbox** das Laden: Hat das Auto den Stand aus `haus/wallbox/ladeziel_soll` erreicht, gibt sie 0 A vor.

- **Wert:** `aus` oder eine ganze Zahl von 30 bis 100 (%). Alles andere oder eine gelöschte Nachricht heisst `aus`.
- **Setzen:** auf der Web-Seite des Pi (Karte «Ladeziel an der Wallbox»: Schieber, 50 / 80 / 100 %, Aus; Benutzer `stefan`) oder
  `mosquitto_pub -u stefan -P <Passwort> -r -t haus/wallbox/ladeziel_soll -m 70` bzw. `-m aus`, oder im Dashboard (Wallbox-Tab, auch von unterwegs).
- **Von unterwegs:** Die Bridge gleicht `ladeziel_soll` mit dem Cloudflare Worker ab (Feld `ladeziel` von `/wallbox`, im selben Abruf wie
  Reserve und Vorrang, gleiche Regeln: App-Wunsch geht an den Broker, Änderung auf der Pi-Seite zurück an den Worker, nach einem Neustart
  gewinnt der Broker) und meldet `ladeziel` und `ladeziel_status` der Wallbox zurück.
- **Ladezustand:** `haus/auto/ladezustand_prozent` vom Tibber-Poller (alle 5 min). Die Wallbox verwendet nur Werte, die sie selbst live
  empfangen hat und die höchstens 20 min alt sind. Fehlt ein solcher Wert (Poller steht, Broker weg, Wallbox gerade neu gestartet), gilt das
  Ladeziel **nicht** und sie lädt ohne Grenze (`ladeziel_status` = `kein_wert`).
- **Ziel 100 %:** Die Wallbox begrenzt nicht (Status immer `offen`), das Auto beendet das Laden selbst. So laufen die letzte Ladephase und
  der Zellenausgleich fertig, und für die Standklimatisierung bleibt Strom.
- **Wieder laden:** erst wenn der Ladezustand 3 Prozentpunkte unter dem Ziel liegt, oder wenn das Ziel erhöht oder ausgeschaltet wird.
- **Grenzen:** wirkt nur an dieser Wallbox; das Ziel im Auto muss höher stehen; wegen des 5-Minuten-Takts endet das Laden etwas über dem Ziel
  (bei 11 kW rund 1,5 %). Gilt immer, auch beim Laden mit Netzstrom (negative Reserve).
- **ACL:** `wallbox` liest `haus/wallbox/ladeziel_soll` und `haus/auto/ladezustand_prozent`, `stefan` schreibt `ladeziel_soll`.
- **Einrichtung:** `git pull`, `sudo ./setup.sh`; die Wallbox-Firmware muss neu aufgespielt werden (USB).

### Reserveleistung der Wallbox per App

Die Wallbox lädt mit PV − Boiler − Reserve. Die Reserve kommt standardmässig vom **Poti** an der Wallbox (A0, ±11,25 kW);
`haus/wallbox/reserve_soll` (retained) ersetzt es durch einen **App-Wert**.

- **Wert:** `poti` oder Watt (−11000 … 11000, ganze Zahl). Alles andere, ausserhalb des Bereichs oder eine gelöschte Nachricht heisst `poti`.
- **Setzen:** im Dashboard (Wallbox-Tab, auch von unterwegs), auf der Web-Seite des Pi (Karte «Reserveleistung Wallbox», Benutzer `stefan`) oder
  `mosquitto_pub -u stefan -P <Passwort> -r -t haus/wallbox/reserve_soll -m 2500` bzw. `-m poti`.
- **Zurück auf Poti:** per Knopf, oder am Poti selbst: wird es in höchstens 5 s von über +10 kW auf unter −10 kW gewischt (ein Impuls), schreibt die
  Wallbox selbst `poti` (retained) zurück. Fällt der Broker aus oder ist die Wallbox nicht verbunden, gilt ebenfalls das Poti. Kein automatischer Ablauf.
- **Von unterwegs:** Die Bridge gleicht `reserve_soll` mit dem Cloudflare Worker (Pfad `/wallbox`, `WALLBOX_URL`, Passwort `PUMPWERK_TOKEN`) ab:
  alle `RESERVE_INTERVALL_S` (10) Sekunden holt sie einen neuen Wunsch und setzt das Topic; ändert sich das Topic auf der Heimseite, meldet sie es zurück
  (Schutz gegen Überschreiben: der Worker lehnt mit 409 ab, wenn inzwischen ein neuerer Wunsch kam; dann gewinnt dieser). Nach einem Neustart gilt der Stand im Broker.
  Dazu meldet sie, womit die Wallbox rechnet (`reserve_leistung_w`, `reserve_quelle`, `reserve_poti_w`; gedrosselt: höchstens alle 15 s, nur bei Änderung ab 100 W, sonst alle 15 min).
  Ohne `WALLBOX_URL` ist das aus; die Wallbox rechnet dann mit dem Topic bzw. dem Poti, aber das Dashboard erreicht sie nicht.
- **ACL:** `wallbox` liest und schreibt `haus/wallbox/reserve_soll`, `stefan` schreibt es.
- **Einrichtung:** `git pull`, `sudo ./setup.sh` (ACL und `WALLBOX_URL` in `bridge.env`; `PUMPWERK_TOKEN` ist schon gesetzt), danach `sudo systemctl restart hausbroker-bridge`.
  Im Worker braucht es keine neuen Secrets, aber ein `npx wrangler deploy` (neuer Pfad `/wallbox`). Die Wallbox-Firmware muss neu aufgespielt werden (USB).
- Tests ohne Broker: `python tests/bridge_test.py`.

### Pumpwerk-Ereignisse an den Cloudflare Worker

Der Pumpwerk-Logger misst jede Pause zwischen zwei Einschaltungen auf die Millisekunde und
meldet jedes Ein-/Ausschalten als JSON an `haus/pumpwerk/ereignis` (nicht retained). Die Bridge
abonniert das Topic, legt jedes Ereignis in eine Warteschlange und schickt sie gebündelt
(höchstens 200 je Aufruf, alle paar Sekunden) per HTTPS-POST an den Cloudflare Worker `zuhause`
(Pfad `/pumpwerk`, `PUMPWERK_URL`). Dort steht jedes Ereignis als Zeile in D1 (SQLite), das
Dashboard liest sie von da. ThingSpeak läuft unabhängig davon unverändert weiter.

- **Ausfallsicher:** Die Warteschlange liegt auf der SD-Karte (`/var/lib/hausbroker/pumpwerk_ereignisse.jsonl`)
  und übersteht Neustart und Internetausfall. Bei Fehlern wird mit wachsender Pause (bis 5 min)
  wiederholt. Dasselbe Ereignis speichert der Worker nur einmal. Wie viele Ereignisse noch
  warten, steht in `haus/bridge/ereignisse_offen` (0 = alles gesendet).
- **Grenze:** Ereignisse, die kommen, während die Bridge nicht läuft (z. B. beim Neustart des Pi),
  gehen verloren. Der Logger sendet sie ohne Zustellgarantie. Die Pausen-Topics
  `haus/pumpwerk/pause_*` bleiben davon unberührt.
- **Einrichten (einmalig, die Passwörter trägst du selbst ein):**
  1. Ein langes Zufallspasswort erzeugen, z. B. `openssl rand -hex 24`.
  2. Im Worker das Secret `PUMPWERK_TOKEN` mit diesem Wert setzen: `npx wrangler secret put PUMPWERK_TOKEN` im Ordner
     `cloudflare/` des Repos `StefansHomeDashboard` (der Wert wird abgefragt).
  3. Auf dem Pi in `/etc/hausbroker/bridge.env` bei `PUMPWERK_TOKEN=` denselben Wert eintragen
     (`PUMPWERK_URL` steht schon da; `sudo ./setup.sh` trägt beide Zeilen in eine bestehende
     Datei nach). Danach `sudo systemctl restart hausbroker-bridge`.
  4. Prüfen: `journalctl -u hausbroker-bridge -f` zeigt bei jedem Ein-/Ausschalten
     «Pumpwerk: Ereignis …» und kurz danach «… an den Worker gesendet». Meldet das Log HTTP 503,
     fehlt das Secret `PUMPWERK_TOKEN` im Worker, bei HTTP 401 stimmen die Passwörter nicht überein.
- **Ohne Token ist die Weitergabe aus** (die Bridge macht dann nur, was sie vorher auch tat).

### Diagnose von Pi und Broker

Die Arduinos melden ihre Netz-Diagnose selbst (`haus/<gerät>/diagnose/…`). Dort sieht man aber nur ihre Seite: «ich habe die
Verbindung verloren». Ob der Broker neu gestartet hat oder der Pi am Anschlag war, zeigt der Dienst `hausbroker-diagnose`
(`diagnose/hausbroker_diagnose.py`). Er läuft getrennt von der Bridge, damit er auch meldet, wenn die Bridge steht, und sendet
einmal pro Minute (`DIAGNOSE_INTERVALL_S` in `/etc/hausbroker/diagnose.env`). Auf der Webseite erscheinen dafür von selbst die
Karten `pi` und `broker`.

| Topic | Bedeutung | Auffällig, wenn |
|---|---|---|
| `haus/pi/online` | `1` = Dienst läuft, `0` = weg (Last Will) | `0` |
| `haus/pi/diagnose/laufzeit_s` | Sekunden seit dem Start des Pi | der Wert klein ist, ohne dass du neu gestartet hast (Stromausfall, Absturz) |
| `haus/pi/diagnose/cpu_temp_c` | CPU-Temperatur in °C | über rund 75 °C (ab 80 °C drosselt der Pi) |
| `haus/pi/diagnose/last_1min` | Systemlast der letzten Minute (1.00 = ein Kern voll, der Pi 3 hat vier) | dauernd über 2 |
| `haus/pi/diagnose/ram_frei_mb` | verfügbarer Arbeitsspeicher in MB | unter rund 100 MB |
| `haus/pi/diagnose/sd_frei_prozent` | freier Platz auf der SD-Karte in % | unter 10 % |
| `haus/pi/diagnose/stick_frei_prozent` | freier Platz auf dem USB-Stick des Loggers in % (`DIAGNOSE_STICK`) | `-1` = Stick nicht eingehängt (der Logger puffert dann nur im Speicher) |
| `haus/pi/diagnose/unterspannung` | Meldung der Pi-Firmware: `0` = nie, `1` = seit dem Start schon aufgetreten, `2` = jetzt gerade | nicht `0`: Netzteil oder Kabel zu schwach – eine häufige Ursache für unerklärliche Aussetzer |
| `haus/pi/diagnose/gedrosselt` | `0` = nie, `1` = seit dem Start schon, `2` = jetzt gerade: der Pi rechnet langsamer, weil die Spannung zu tief oder die CPU zu heiss ist | nicht `0` |
| `haus/broker/diagnose/laufzeit_s` | Sekunden seit dem Start von Mosquitto | der Wert fällt: der Broker hat neu gestartet (dann zählt bei allen Arduinos `mqtt_verbindungen` hoch) |
| `haus/broker/diagnose/clients_verbunden` | jetzt verbundene Clients | weniger als sonst (fünf Arduinos, Bridge, Logger, Diagnose, dazu offene Webseiten) |
| `haus/broker/diagnose/clients_hoechstwert` | meiste gleichzeitig verbundene Clients seit dem Start | – |
| `haus/broker/diagnose/nachrichten_verworfen` | Nachrichten, die der Broker nicht zustellen konnte | der Wert steigt |
| `haus/bridge/diagnose/worker_ok` | `1` = letzter Abruf der Bridge beim Cloudflare Worker gelungen | `0`, oder der Wert ist älter als rund 6 min (die Bridge ruft nicht mehr ab) |
| `haus/bridge/diagnose/worker_fehler_folge` | gescheiterte Abrufe in Folge | grösser als 0 über längere Zeit (Internet oder Worker gestört) |

- **Lässt sich ein Wert nicht lesen**, wird er nicht gesendet; der alte bleibt stehen und wird auf der Webseite alt.
- **`unterspannung` und `gedrosselt`** kommen von `vcgencmd get_throttled` (der Dienst läuft dafür zusätzlich in der Gruppe
  `video`). Von Hand: `vcgencmd get_throttled` – `throttled=0x0` ist der gute Fall, `0x50005` heisst Unterspannung und
  Drosselung jetzt und seit dem Start. Abhilfe: ein Netzteil mit 5,1 V / 2,5 A und ein kurzes, dickes Kabel.
- **Rechte:** eigener MQTT-Benutzer `diagnose` (schreibt `haus/pi/#` und `haus/broker/#`, liest `$SYS/#`), Passwort erzeugt
  `setup.sh` selbst.
- **Wer wann verbunden oder getrennt wurde**, steht nicht in MQTT, sondern im Log des Brokers: `journalctl -u mosquitto`.
- **Logger:** Die Werte liegen unter `haus/#` und landen damit auch in der SQLite-Datenbank; so lässt sich nach einem Aussetzer
  nachsehen, wie es dem Pi zu der Zeit ging.

## Einrichtung

### 1. SD-Karte vorbereiten

Mit dem **Raspberry Pi Imager**: *Raspberry Pi OS Lite (64-bit)*, in den
Einstellungen (Zahnrad bzw. «Einstellungen bearbeiten»):

- Hostname `hausbroker`
- Benutzer `stefan` mit Passwort
- SSH aktivieren, am besten mit öffentlichem Schlüssel
- Zeitzone `Europe/Zurich`, Tastatur `ch`
- kein WLAN (der Pi hängt am Kabel)

Im Router eine **DHCP-Reservation** (feste IP) für den Pi anlegen. Diese IP
kommt in `Config.h` der Austragungssteuerung (`MQTT_BROKER_IP`).

### 2. Installieren

```bash
ssh stefan@hausbroker.local
sudo apt-get install -y git
git clone https://github.com/GrosjHOME/HausBroker.git
cd HausBroker
sudo ./setup.sh
```

`setup.sh` installiert Mosquitto, die Bridge, den Logger und die Weboberfläche, legt die MQTT-Benutzer an
(`bridge` und `logger` mit Zufallspasswort, `tibber` ebenso, sobald `/etc/hausbroker/tibber.env` existiert; `heizung`, `pv`, `boiler`, `pumpwerk`, `wallbox` und `stefan` fragt es
nach; bereits vorhandene Benutzer bleiben unverändert) und startet die Dienste. Den Tibber-Poller und den
Monatsbericht richtet man danach mit ihren eigenen Konfig-Dateien ein (Abschnitte weiter unten); `setup.sh` schaltet den
Monatsbericht-Timer ein, sobald `/etc/hausbroker/monatsbericht.env` existiert. Es darf mehrfach laufen. Jedes Passwort kommt in die
`Secrets.h` der jeweiligen Steuerung.

Die Adressen des Cloudflare Workers stehen schon in `/etc/hausbroker/bridge.env` (`HEIZUNG_URL` = Pfad `/heizung`, gleich wie `ASCHE.URL`
im Dashboard, und `PUMPWERK_URL` = Pfad `/pumpwerk`).

### 3. Prüfen

```bash
systemctl status mosquitto hausbroker-bridge hausbroker-diagnose
journalctl -u hausbroker-bridge -f      # alle 5 min: "Asche: 87 %, voll in 2 Tagen ..."
mosquitto_sub -h localhost -u stefan -P <passwort> -t 'haus/#' -v
```

Vom PC aus geht dasselbe mit `mosquitto_sub -h <ip-des-pi> …` oder einem
MQTT-Programm wie MQTT Explorer.

Im Browser: **<http://hausbroker.local:8080/>** (oder `http://192.168.0.50:8080/`)
öffnen, Benutzer und Passwort eingeben. Die Seite durchsucht den MQTT-Baum unter
`haus/#` und zeigt pro Gruppe (`heizung`, `pv`, `boiler`, `bridge`, …) eine Karte
mit allen Werten und ihrem Alter; neue Topics erscheinen von selbst. In der Karte stehen
zusammengehörende Topics unter einer kleinen Titelzeile: Gruppe ist der Teil vor dem ersten `/`
(`diagnose/…`), sonst vor dem ersten `_` (`stoerung_…`, `kessel_…`); einzelne Werte stehen
ohne Titel zuoberst. Die Seite liefert
der Dienst `hausbroker-web` (Python, Port 8080); sie verbindet sich per WebSocket
(`ws://…:9001/mqtt`) mit dem Broker.
Fremde Web-Clients über HTTPS (z. B. MQTTX Web) funktionieren nicht, weil sie kein
unverschlüsseltes `ws://` öffnen dürfen.

**Historie:** Der Logger speichert jede Änderung aller MQTT-Werte in SQLite auf einem USB-Stick (Abschnitt «Logger»).

Updates: `cd HausBroker && git pull && sudo ./setup.sh`.

**Altes Topic aus dem Broker entfernen:** Wird ein Topic umbenannt, bleibt das alte mit seinem letzten Wert gespeichert (retained)
und steht weiter in der Web-Ansicht. Löschen mit `sudo ./mosquitto/retained-loeschen.sh haus/heizung/altes_topic …`
(sendet eine leere retained Nachricht als Benutzer `bridge`, das Passwort aus `/etc/hausbroker/bridge.env` wird nicht ausgegeben).
Die Werte in der Datenbank des Loggers bleiben erhalten.

## Logger: alle MQTT-Werte in SQLite auf dem USB-Stick

Der Dienst `hausbroker-logger` (`logger/hausbroker_logger.py`) abonniert `haus/#` und schreibt **jede
Änderung** eines Werts mit Zeitstempel in eine SQLite-Datenbank auf einem USB-Stick. Mosquitto selbst
behält nur den letzten Wert je Topic; diese Historie gibt es sonst nirgends (ThingSpeak hat nur die
dort gesendeten Felder, die SD-Karten der Arduinos nur ihre eigenen Werte).

- **Nur Änderungen:** Gleiche Werte nacheinander gibt es nur einmal (zum Beispiel `haus/pv/leistung` nachts
  `0`, oder eine unveränderte Temperatur, die alle 5 s neu gesendet wird). Ein Wert gilt bis zur nächsten
  Zeile desselben Topics. Alles andere wird gespeichert, auch Texte, JSON (Pumpwerk-Ereignisse) und
  Online-/Offline-Wechsel.
- **Alle 10 Minuten:** Die Änderungen werden im Speicher gesammelt und alle `LOG_INTERVALL_S` (600 s) in einem
  Rutsch geschrieben. Das schont den Stick. Bei einem Stromausfall gehen höchstens die letzten 10 Minuten
  verloren.
- **Der Stick wird nie umgangen:** Fehlt der Stick (oder ist er nicht schreibbar), schreibt der Logger
  **nicht** auf die SD-Karte, sondern puffert im Speicher (höchstens 500'000 Änderungen) und holt es beim
  nächsten Takt nach.
- **Lesen, nicht schreiben:** MQTT-Benutzer `logger` mit `topic read haus/#`. `setup.sh` legt ihn mit
  Zufallspasswort an (Datei `/etc/hausbroker/logger.env`).
- **Zeitstempel:** Empfangszeit auf dem Pi in ms (UTC). Beim Start des Loggers kommen die Retained-Werte sofort;
  unterscheiden sie sich vom letzten gespeicherten Wert, werden sie mit der Startzeit gespeichert.
- **Menge:** Je nachdem, wie oft sich Werte ändern (PV-Leistung alle 2 s, Heizungs-Temperaturen alle 5 s), ist
  mit grob 10–30 MB pro Tag zu rechnen, also einige GB pro Jahr. `LOG_MAX_TAGE` löscht ältere Einträge
  (Standard `0` = nie).

### USB-Stick einrichten (einmalig)

SQLite läuft direkt auf dem Stick. Er sollte **ext4** haben (FAT/exFAT hat keine Dateirechte und taugt für
SQLite schlecht). **Achtung: `mkfs` löscht alles auf dem Stick.**

```bash
lsblk                                         # Stick finden, z. B. /dev/sda (den richtigen Namen prüfen!)
sudo mkfs.ext4 -L hausbroker /dev/sda1        # nur wenn der Stick leer sein darf
sudo mkdir -p /mnt/hausbroker-usb
sudo blkid /dev/sda1                          # UUID notieren
echo 'UUID=<uuid> /mnt/hausbroker-usb ext4 defaults,nofail,noatime 0 2' | sudo tee -a /etc/fstab
sudo mount /mnt/hausbroker-usb
sudo chown hausbroker:hausbroker /mnt/hausbroker-usb
sudo systemctl restart hausbroker-logger
```

`nofail` sorgt dafür, dass der Pi auch ohne Stick bootet. Danach prüfen:

```bash
systemctl status hausbroker-logger
journalctl -u hausbroker-logger -f            # nach 10 min: "123 Aenderungen gespeichert"
```

### Daten ansehen

```bash
sqlite3 -header -column /mnt/hausbroker-usb/hausbroker.sqlite \
  "SELECT zeit, wert FROM verlauf WHERE topic = 'haus/heizung/kessel_oben_c' ORDER BY ts_ms DESC LIMIT 20;"
sqlite3 /mnt/hausbroker-usb/hausbroker.sqlite \
  "SELECT topic, COUNT(*) FROM verlauf GROUP BY topic ORDER BY 2 DESC;"
```

Die Tabelle `werte` (`topic_id`, `ts` in ms, `wert`) ist die Rohdaten-Tabelle, `topics` übersetzt die Namen,
die Sicht `verlauf` zeigt beides lesbar mit Ortszeit. Zahlen sind als Zahl gespeichert (auswertbar mit `AVG`,
`MAX`), Texte als Text.

### Sicherung

Die Datenbank sollte zusätzlich kopiert werden, denn auch ein Stick kann ausfallen und ein Stromausfall kann
die Datei beschädigen. Eine konsistente Kopie im laufenden Betrieb (nicht die Datei einfach kopieren, es gibt
daneben `-wal`/`-shm`):

```bash
sqlite3 /mnt/hausbroker-usb/hausbroker.sqlite ".backup '/tmp/hausbroker-sicherung.sqlite'"
```

Die Kopie kann dann zum Beispiel mit `scp` auf den PC geholt werden.

Tests ohne Broker: `python tests/logger_test.py` (Reserve-Abgleich der Bridge: `python tests/bridge_test.py`).

## SD-Karte

Für den PoC läuft der Pi von der SD-Karte. Damit sie lange hält:

- das Systemjournal liegt nur im RAM (`setup.sh`, nach einem Neustart weg)
- Mosquitto schreibt die retained Werte nur alle 30 min auf die Karte
- eine Markenkarte (A1/A2, «High Endurance») verwenden

Später, wenn alles läuft, eine der beiden Varianten:

- **Read-only-Overlay:** `sudo raspi-config` → *Performance Options* →
  *Overlay File System*. Für Änderungen wieder ausschalten.
- **USB-SSD:** Der Pi 3 **Model B** (nicht B+) bootet erst von USB, wenn
  einmalig das OTP-Bit gesetzt ist: `program_usb_boot_mode=1` in
  `/boot/firmware/config.txt`, neu starten, prüfen mit
  `vcgencmd otp_dump | grep 17:` (→ `17:3020000a`), Zeile wieder entfernen.
  Das ist endgültig, der Pi bootet danach aber weiterhin auch von SD.

## ID.3-Ladezustand von Tibber (Pi-Poller)

`tibber/tibber_poller.py` liest den Ladezustand des VW ID.3 über die Tibber Data API und schreibt ihn in
ThingSpeak-Kanal 3514838, mit denselben Feldern wie bisher (das Dashboard bleibt unverändert). Es ersetzt den
Val-Town-Poller `id3.ts`: Val Town bekommt von Tibber seit kurzem nur noch `403 Forbidden`, und Val Town
schaltet 2027 ab. Der Poller braucht Python 3 und für MQTT `python3-paho-mqtt` (installiert `setup.sh`). Ein Lauf
alle 5 Minuten über `systemd/hausbroker-tibber.timer` (nach der Uhr, Minute 3, 8, 13 …; ist der Poller einmal eingerichtet,
zieht `setup.sh` Skript und Dienstdateien bei jedem Lauf nach).

**MQTT:** Dieselben Werte gehen bei jedem Lauf zusätzlich retained an den lokalen Broker (`haus/auto/…`, Tabelle
oben). Der Logger sammelt sie dadurch mit, und die Wallbox könnte sie später lesen. ThingSpeak und MQTT werden
unabhängig voneinander versucht: Fällt eines aus, bekommt das andere trotzdem seinen Wert, der Lauf meldet dann
aber einen Fehler (`systemctl status hausbroker-tibber`). Der Broker-Benutzer `tibber` darf nur `haus/auto/#`
schreiben. `setup.sh` legt ihn an und trägt `MQTT_PASS` in `/etc/hausbroker/tibber.env` ein, sobald diese Datei
existiert. Ohne `MQTT_PASS` wird MQTT einfach übersprungen.

Tibber-Refresh-Tokens sind Einmal-Tokens: Jeder Refresh liefert einen neuen, der alte stirbt. Der neue Token
wird deshalb sofort und atomar nach `/var/lib/hausbroker-tibber/tibber_token.json` geschrieben (Rechte 600).
`TIBBER_REFRESH_TOKEN` aus der Env-Datei dient nur für Start bzw. Neustart. Ein gültiger Access-Token wird
zwischengespeichert und nicht bei jedem Lauf neu geholt.

**Einrichten** (einmalig, auf dem Pi, im geklonten Repo; ersetzt `setup.sh` nicht):

```bash
sudo install -d /opt/hausbroker/tibber
sudo install -m 755 tibber/tibber_poller.py /opt/hausbroker/tibber/
sudo install -m 640 -o root -g hausbroker tibber/tibber.env.example /etc/hausbroker/tibber.env
sudo nano /etc/hausbroker/tibber.env      # Client-ID, Secret, frischer Refresh-Token, ThingSpeak-Key
sudo install -d -o hausbroker -g hausbroker -m 700 /var/lib/hausbroker-tibber
sudo install -m 644 systemd/hausbroker-tibber.service systemd/hausbroker-tibber.timer /etc/systemd/system/
sudo systemctl daemon-reload
```

**Erst testen, dann einschalten:** Der Probelauf mit `--dry-run` liest von Tibber (und rotiert dabei den Token,
der neue wird gespeichert), schreibt aber nichts nach ThingSpeak.

```bash
sudo -u hausbroker bash -c 'set -a; . /etc/hausbroker/tibber.env; set +a; STATE_DIRECTORY=/var/lib/hausbroker-tibber python3 /opt/hausbroker/tibber/tibber_poller.py --dry-run'
```

Zeigt die Ausgabe `OK mit …` und `SoC=…`, den Timer einschalten (der erste echte Lauf schreibt nach ThingSpeak):

```bash
sudo systemctl enable --now hausbroker-tibber.timer
```

**MQTT nachträglich einschalten** (Poller lief schon): neue Version einspielen, `setup.sh` ausführen (legt den
Benutzer an, trägt das Passwort ein, lädt die ACL), dann prüfen:

```bash
git pull
sudo install -m 755 tibber/tibber_poller.py /opt/hausbroker/tibber/
sudo ./setup.sh
sudo systemctl start hausbroker-tibber.service
mosquitto_sub -h localhost -u stefan -P '<Passwort>' -t 'haus/auto/#' -v -W 5
```

Der Val-Town-Poller `id3.ts` kann dort nicht mehr abgeschaltet werden (Val Town ist schreibgeschützt), bekommt von Tibber aber nur noch
`403` und schreibt deshalb nichts mehr; so gibt es nur noch den Pi als Schreiber auf den Kanal.
Schlägt der Token fehl: neuen mit `StefansHomeDashboard/scripts/tibber_token_neu.ps1` erzeugen, in
`tibber.env` eintragen und die Statusdatei löschen (`sudo rm /var/lib/hausbroker-tibber/tibber_token.json`).
Tests: `python tests/tibber_test.py`.

## Monatsbericht per E-Mail (Pi-Skript)

`monatsbericht/monatsbericht.py` schickt am **1. jedes Monats** (fällt der Lauf aus, bis zum 5. nachgeholt) eine Mail mit dem
Vormonat: PV-Ertrag gegen den Vorjahresmonat, Laden und Boiler mit PV-Anteil, Heizung (Heizzyklen, Brennzeit, Heizgradtage,
Asche-Leerungen, Bunker-Auffüllungen) und Pumpwerk (Einschaltungen, Laufzeit, Nachtstarts, Störung). Es ersetzt
`monatsbericht.ts` von Val Town (Val Town schaltet am 10.1.2027 ab). Auf dem Cloudflare Worker geht der Bericht nicht: Die kostenlose
Stufe erlaubt dort 10 ms Rechenzeit pro Aufruf, der Bericht wertet aber einen Monat Minutendaten von fünf Kanälen aus.

Die Rechnungen sind eine 1:1-Übertragung der TypeScript-Fassung; für Oktober und November 2026 liefern beide denselben Text.
Der Versand läuft über Resend (kostenlos, Absender `onboarding@resend.dev`, nur an die Adresse des Resend-Kontos). Ein Timer
(`systemd/hausbroker-monatsbericht.timer`) startet das Skript täglich um 07:10, gesendet wird nur am 1.–5. und einmal je Monat
(gemerkt in `/var/lib/hausbroker-monatsbericht/`).

**Einrichten** (einmalig, auf dem Pi):
```bash
git pull
sudo cp monatsbericht/monatsbericht.env.example /etc/hausbroker/monatsbericht.env
sudo nano /etc/hausbroker/monatsbericht.env       # RESEND_API_KEY, MAIL_AN, PUMPWERK_READ_KEY eintragen
sudo ./setup.sh                                   # installiert Skript, Service und Timer, schaltet den Timer ein
```

**Probelauf** (nichts wird gesendet oder gemerkt; `--monat 2026-11` für einen anderen Monat als den Vormonat). Die Konfig-Datei darf nur
`root` und die Gruppe `hausbroker` lesen, deshalb als Dienst-Benutzer starten:
```bash
sudo -u hausbroker bash -c 'set -a; . /etc/hausbroker/monatsbericht.env; set +a; python3 /opt/hausbroker/monatsbericht/monatsbericht.py --dry-run'
```
Mit `--test-mail` statt `--dry-run` kommt der Bericht als Mail (auch das merkt sich nichts; der Timer sendet ihn danach
trotzdem noch am 1.). Ein Lauf dauert gut eine Minute. Ein echter Lauf zum Ausprobieren: `sudo systemctl start hausbroker-monatsbericht.service`
(sendet nur am 1.–5. des Monats). Log: `journalctl -u hausbroker-monatsbericht`. Tests: `python tests/monatsbericht_test.py`.

## Nächste Schritte

1. Weitere Steuerungen publizieren ihre Messwerte zusätzlich per MQTT
   (PV-Anlage, Boiler, Pumpwerk, Wallbox: erledigt).
2. Steuerungen, die heute über ThingSpeak Werte anderer Steuerungen holen,
   abonnieren sie lokal, ThingSpeak als Rückfall (Boiler: PV-Leistung,
   erledigt; Wallbox: PV- und Boilerleistung, erledigt).
3. Die Bridge schreibt an ThingSpeak, die Arduinos nicht mehr. Damit gibt es
   je Kanal nur noch einen Schreiber (kein Zeitlimit-Konflikt), und die Bridge
   kann bei Internet-Ausfall puffern und nachliefern.
