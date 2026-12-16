#!/usr/bin/env python3
"""Monatsbericht per E-Mail: PV, Laden, Boiler, Heizung, Pumpwerk des Vormonats.

Laeuft auf dem Raspberry Pi als Einzel-Lauf (systemd-Timer taeglich), ersetzt monatsbericht.ts von Val Town
(Val Town schaltet am 10.1.2027 ab; der Cloudflare Worker darf je Aufruf nur 10 ms rechnen, der Bericht braucht
einen ganzen Monat Minutendaten von fuenf Kanaelen).

Am 1. eines Monats (bis zum 5. nachgeholt, falls der Pi aus war) kommt eine Mail mit dem Vormonat:
  - PV-Ertrag (Monatszaehler der PV-Steuerung, Feld 3) gegen den gleichen Monat im Vorjahr
  - Laden: kWh ins Auto, davon PV (Ueberschuss = PV - Boiler - Reserve, Wallbox Feld 3), wie oft eingesteckt
  - Boiler: kWh fuers Warmwasser, davon PV
  - Heizung: Heizzyklen, Gluterhaltung, Brennzeit, Heizgradtage, Brennzeit und Heizzyklen je Heizgradtag,
    Asche-Leerungen und Bunker-Auffuellungen (vom Cloudflare Worker /heizung)
  - Pumpwerk: Einschaltungen, Laufzeit, Nachtstarts (0-5 Uhr), Minuten mit Stoerung (braucht PUMPWERK_READ_KEY)
Die Rechnungen sind eine 1:1-Uebertragung der TypeScript-Fassung (StefansHomeDashboard,
scripts/valtown_waechter/monatsbericht.ts und waechter.ts), die Texte sind dieselben.

Konfiguration ueber Umgebungsvariablen (EnvironmentFile /etc/hausbroker/monatsbericht.env):
  RESEND_API_KEY      API-Key von resend.com (Pflicht ausser bei --dry-run)
  MAIL_AN             Empfaenger (Pflicht ausser bei --dry-run); mit onboarding@resend.dev nur die Adresse des Resend-Kontos
  PUMPWERK_READ_KEY   Lese-Key des privaten Pumpwerk-Kanals 3484334 (ohne ihn fehlt der Pumpwerk-Abschnitt)
  HEIZUNG_URL         Adresse /heizung des Cloudflare Workers (Asche-Leerungen, Bunker); leer = ohne diese Zeile
  MONATSBERICHT_STATE_FILE  optional, Standard $STATE_DIRECTORY/monatsbericht_gesendet.json

Aufruf:
  monatsbericht.py                  Timer-Lauf: nur am 1.-5. des Monats und nur einmal je Monat senden
  monatsbericht.py --dry-run        Bericht berechnen und ausgeben, nichts senden, nichts merken
  monatsbericht.py --test-mail      Bericht senden, aber nichts merken (der Timer sendet ihn danach trotzdem noch)
  Beide Probelaeufe mit  --monat JJJJ-MM  fuer einen anderen Monat als den Vormonat.
"""
import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Europe/Zurich")
TIMEOUT_S = 60
USER_AGENT = "hausbroker-monatsbericht/1.0"
LAT, LON = 46.966, 7.742
PV_READ_KEY = "6GIAGINL9VN4CTL8"   # oeffentlicher Lese-Key des PV-Kanals (steht auch im Dashboard)
KANAL = {"PV": 172430, "WALLBOX": 172228, "BOILER": 502977, "HEIZUNG": 172428, "PUMPWERK": 3484334}
FENSTER_TAGE = 5   # je Abfrage hoechstens 5 Tage (ThingSpeak liefert hoechstens 8000 Eintraege, minuetlich ~7200)
MONAT = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"]
DASHBOARD = "https://grosjhome.github.io/StefansHomeDashboard/"
HEIZ_FEUER_AUS_K, HEIZ_NEU_FALL_K, HEIZ_NEU_STEIG_K = 15, 40, 30
# Neustart ab dem Tal nur, wenn Kessel oben im Tal hoechstens HEIZ_NEU_KESSEL_K ueber dem Wert HEIZ_NEU_KESSEL_MIN min vorher liegt
# (flackert die Flamme mitten im Feuer, steigt der Kessel weiter); Spitze und "Feuer aus" aus dem Median der letzten 3 Abgaswerte.
# Wie im Dashboard seit der Reinigung des Abgasfuehlers am 13.12.2026 (sauberer Fuehler folgt dem Flackern).
HEIZ_NEU_KESSEL_K, HEIZ_NEU_KESSEL_MIN = 0.5, 5
GLUT_SPRUNG_K, GLUT_ABKLING_K, GLUT_MAX_MIN = 30, 15, 5
STATE_NAME = "monatsbericht_gesendet.json"


# ---------------------------------------------------------------- kleine Helfer

def env(name, pflicht=True):
    wert = (os.environ.get(name) or "").strip().strip("\"'").strip()
    if pflicht and not wert:
        raise SystemExit(f"Umgebungsvariable {name} fehlt")
    return wert


def zahl(v, d=0):
    """Wie toLocaleString('de-CH'): Tausender mit ’, Dezimalpunkt; gerundet wie JavaScript (halbe nach aussen)."""
    f = 10 ** d
    r = math.floor(abs(v) * f + 0.5) / f
    s = f"{r:,.{d}f}".replace(",", "'")
    return ("-" if v < 0 and r != 0 else "") + s


def js_zahl(v):
    """Eine Zahl wie JavaScript sie in einen Text setzt (3 statt 3.0)."""
    return str(int(v)) if v == int(v) else repr(v)


def prozent(a, b):
    return math.floor(a / b * 100 + 0.5) if b > 0 else None


def parse_ms(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def zahl_oder_none(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def ts_stempel(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def lokal(ms):
    d = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(ZONE)
    return {"datum": d.strftime("%Y-%m-%d"), "h": d.hour, "monat": d.month - 1}


def plus_tage(ymd, n):
    return (date.fromisoformat(ymd) + timedelta(days=n)).isoformat()


def tag_beginn(ymd):
    """Beginn eines Zuercher Kalendertags als UTC-Zeitpunkt in ms (Sommer-/Winterzeit beachtet)."""
    d = date.fromisoformat(ymd)
    return int(datetime(d.year, d.month, d.day, tzinfo=ZONE).timestamp() * 1000)


def hgt(t):
    return 20 - t if t < 12 else 0   # Heizgradtage 20/12


def http_json(url, kopf=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(kopf or {})})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- ThingSpeak

def feeds_bereich(kanal, von, bis, key=None):
    """Alle Eintraege eines Kanals von..bis (ms), in Fenstern, ohne doppelte an den Grenzen."""
    out, seen = [], set()
    s = von
    while s < bis:
        e = min(s + FENSTER_TAGE * 86400000, bis)
        url = (f"https://api.thingspeak.com/channels/{kanal}/feeds.json?results=8000"
               f"&start={urllib.parse.quote(ts_stempel(s))}&end={urllib.parse.quote(ts_stempel(e))}"
               + (f"&api_key={key}" if key else ""))
        try:
            d = http_json(url)
        except urllib.error.HTTPError as ex:
            raise RuntimeError(f"Kanal {kanal}: HTTP {ex.code}") from ex
        for x in d.get("feeds") or []:
            if x["entry_id"] not in seen:
                seen.add(x["entry_id"])
                out.append(x)
        s += FENSTER_TAGE * 86400000
    out.sort(key=lambda x: parse_ms(x["created_at"]))
    return out


def halter(f, feld):
    """Letzter Wert eines Feldes bis t (Stufe halten, hoechstens 15 min alt)."""
    st = {"i": 0, "last": None}

    def bei(t):
        while st["i"] < len(f) and parse_ms(f[st["i"]]["created_at"]) <= t:
            v = zahl_oder_none(f[st["i"]].get(feld))
            if v is not None:
                st["last"] = (parse_ms(f[st["i"]]["created_at"]), v)
            st["i"] += 1
        last = st["last"]
        return last[1] if last and t - last[0] < 15 * 60000 else None
    return bei


def pv_monat(jahr, m0):
    """PV-Monatsertrag: Feld 3 (Monatszaehler) des letzten Eintrags im Monat."""
    ende = tag_beginn(f"{jahr + 1 if m0 == 11 else jahr}-{1 if m0 == 11 else m0 + 2:02d}-01") - 1000
    try:
        d = http_json(f"https://api.thingspeak.com/channels/{KANAL['PV']}/feeds.json?results=1&api_key={PV_READ_KEY}"
                      f"&end={urllib.parse.quote(ts_stempel(ende))}")
    except urllib.error.URLError:
        return None
    f = d.get("feeds") or []
    v = zahl_oder_none(f[-1].get("field3")) if f else None
    return v if v is not None and v >= 1 else None   # unter 1 kWh = Zaehler nach dem Reset, kein Monatswert


# ---------------------------------------------------------------- Laden und Boiler

def laden_und_boiler(wb, pv, bo):
    """kWh und PV-Anteil (Trapez je Minute, Luecken unter 2 h), gleiche Schaetzung wie im Dashboard."""
    pv_at, bo_at = halter(pv, "field1"), halter(bo, "field3")
    auto = auto_pv = 0.0
    prev = None
    vorgaenge = 0
    angeschlossen = False
    for x in wb:
        t = parse_ms(x["created_at"])
        c0 = zahl_oder_none(x.get("field4"))
        st8 = zahl_oder_none(x.get("field8"))
        # Status 65 = ausgesteckt, 66/67 = eingesteckt. Fehlt der Status in einem Eintrag, gilt der letzte weiter
        if st8 is not None:
            an = round_js(st8) in (66, 67)
            if an and not angeschlossen:
                vorgaenge += 1
            angeschlossen = an
        if c0 is None:
            continue
        c = max(0.0, c0 / 1e6)   # kW (field4 in mW)
        f3 = zahl_oder_none(x.get("field3"))
        pv_w = pv_at(t)
        bo_w = max(0.0, bo_at(t) or 0.0)
        if pv_w is not None:
            ueb = min(f3, pv_w - bo_w) if f3 is not None else pv_w - bo_w
        else:
            ueb = f3 if f3 is not None else 0.0
        p = {"t": t, "c": c, "p": min(c, max(0.0, ueb / 1000))}
        if prev:
            dt = (t - prev["t"]) / 36e5
            if 0 < dt < 2:
                auto += (prev["c"] + p["c"]) / 2 * dt
                auto_pv += (prev["p"] + p["p"]) / 2 * dt
        prev = p
    pv_at2, wb_at = halter(pv, "field1"), halter(wb, "field3")
    boiler = boiler_pv = 0.0
    prev_b = None
    for x in bo:
        t = parse_ms(x["created_at"])
        c0 = zahl_oder_none(x.get("field3"))
        if c0 is None:
            continue
        c = max(0.0, c0) / 1000
        pv_w = pv_at2(t)
        pv_w = 0.0 if pv_w is None else pv_w
        f3 = wb_at(t)
        res = max(0.0, pv_w - c * 1000 - f3) if f3 is not None else 0.0
        p = {"t": t, "c": c, "p": min(c, max(0.0, pv_w - res) / 1000)}
        if prev_b:
            dt = (t - prev_b["t"]) / 36e5
            if 0 < dt < 2:
                boiler += (prev_b["c"] + p["c"]) / 2 * dt
                boiler_pv += (prev_b["p"] + p["p"]) / 2 * dt
        prev_b = p
    return {"auto": auto, "autoPv": auto_pv, "vorgaenge": vorgaenge, "boiler": boiler, "boilerPv": boiler_pv}


def round_js(v):
    return math.floor(v + 0.5)


# ---------------------------------------------------------------- Heizung

def heiz_phasen(ff):
    """Brennphasen v2 wie heizPhasen() im Dashboard; je Phase s/e/be in ms und voll (Heizzyklus) oder Glutstoss."""
    out, v, hist, aw = [], [], [], []
    cur = None
    last_t = None

    def kessel_vor(t):   # Kessel oben HEIZ_NEU_KESSEL_MIN min vor t (None, wenn die Werte nicht so weit zurueckreichen)
        r = None
        for ht, hk in hist:
            if ht <= t - HEIZ_NEU_KESSEL_MIN * 60000:
                r = hk
        return r

    for x in ff:
        t = parse_ms(x["created_at"])
        try:
            a, k = float(x.get("field8")), float(x.get("field1"))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(a) and math.isfinite(k)) or a > 400 or a < -100 or k <= 0 or k >= 150:
            continue   # Lesefehler (0.0, -127) und Spitzen
        v.append((t, a))
        hist.append((t, k))
        if len(hist) > 30:
            hist.pop(0)
        aw.append(a)
        if len(aw) > 3:
            aw.pop(0)
        ag = sorted(aw)[len(aw) // 2]   # geglaettet fuer Spitze und "Feuer aus"
        d = a - k
        if cur is None:
            if d > 30:
                cur = {"s": t, "max": d, "pk": ag, "aus": t, "tal": None}
        else:
            if d > cur["max"]:
                cur["max"] = d
            if cur["tal"] is None:
                if ag > cur["pk"]:
                    cur["pk"] = ag
                if ag >= cur["pk"] - HEIZ_FEUER_AUS_K:
                    cur["aus"] = t
                if a <= cur["pk"] - HEIZ_NEU_FALL_K:
                    cur["tal"] = (t, a, k, kessel_vor(t))
            elif a < cur["tal"][1]:
                cur["tal"] = (t, a, k, kessel_vor(t))
            ruhig = cur["tal"] is not None and (cur["tal"][3] is None or cur["tal"][2] - cur["tal"][3] <= HEIZ_NEU_KESSEL_K)
            if cur["tal"] and a >= cur["tal"][1] + HEIZ_NEU_STEIG_K and d > 30 and ruhig:   # neues Feuer ab dem Tal
                out.append({"s": cur["s"], "e": cur["tal"][0], "max": cur["max"], "aus": cur["aus"]})
                cur = {"s": cur["tal"][0], "max": d, "pk": ag, "aus": t, "tal": None}
            elif d < 20:
                out.append({"s": cur["s"], "e": t, "max": cur["max"], "aus": cur["aus"]})
                cur = None
        last_t = t
    if cur is not None and last_t is not None:
        out.append({"s": cur["s"], "e": last_t, "max": cur["max"], "aus": cur["aus"]})
    ph = []
    for x in out:
        if x["e"] - x["s"] >= 60000 and x["max"] >= 45:
            voll = x["e"] - x["s"] >= 300000
            ph.append({"s": x["s"], "e": x["e"], "be": max(x["s"], x["aus"]) if voll else x["e"], "voll": voll})   # Glutstoss: ganz als Brennzeit
    sperre = 0
    sprung = []
    for i in range(2, len(v)):
        pt, pa = v[i]
        if pt < sperre:
            continue
        if pt - v[i - 2][0] > 3.5 * 60000:
            continue   # Messluecke
        base = min(v[i - 1][1], v[i - 2][1])
        if pa - base < GLUT_SPRUNG_K:
            continue
        if any(o["s"] - 2 * 60000 <= pt <= o["e"] + 2 * 60000 for o in ph):
            continue   # gehoert zu einer Brennphase
        ende = None
        j = i + 1
        while j < len(v) and v[j][0] - pt <= GLUT_MAX_MIN * 60000:
            if v[j][1] <= base + GLUT_ABKLING_K:
                ende = v[j][0]
                break
            j += 1
        if ende is None:
            continue
        sprung.append({"s": pt, "e": ende, "be": ende, "voll": False})
        sperre = ende
    return ph + sprung


def temperaturen():
    """Tagesmittel der Aussentemperatur (Prognose-API mit past_days, das Archiv hinkt ~5 Tage nach)."""
    om = http_json(f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}&daily=temperature_2m_mean"
                   "&past_days=40&forecast_days=1&timezone=Europe%2FZurich")
    o = {}
    daily = (om or {}).get("daily") or {}
    for i, t in enumerate(daily.get("time") or []):
        v = (daily.get("temperature_2m_mean") or [None] * (i + 1))[i]
        if v is not None:
            o[t] = v
    return o


# ---------------------------------------------------------------- Pumpwerk

def pw_summe(f):
    """Starts und Laufsekunden aus den Tageszaehlern: nur steigende Differenzen (der Reset um Mitternacht zaehlt nicht)."""
    starts = sec = 0.0
    prev = None
    for x in f:
        try:
            a = float(x.get("field3"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(a):
            continue
        b = zahl_oder_none(x.get("field2"))
        if prev and a >= prev[0] and (b is None or prev[1] is None or b >= prev[1]):
            sec += a - prev[0]
            if b is not None and prev[1] is not None:
                starts += b - prev[1]
        prev = (a, b)
    return {"starts": starts, "sec": sec, "n": len(f)}


# ---------------------------------------------------------------- Bericht

def bericht(jahr, m0, heizung_url="", pumpwerk_key=""):
    mm = f"{m0 + 1:02d}"
    von1 = f"{jahr}-{mm}-01"
    naechst = f"{jahr + 1}-01-01" if m0 == 11 else f"{jahr}-{m0 + 2:02d}-01"
    von, bis = tag_beginn(von1), tag_beginn(naechst)
    tage = []
    y = von1
    while y < naechst:
        tage.append(y)
        y = plus_tage(y, 1)
    name = f"{MONAT[m0]} {jahr}"
    z = [f"Monatsbericht {name}", ""]
    fehler = []

    def sicher(was, f):
        try:
            return f()
        except Exception as e:   # ein Abschnitt darf ausfallen, der Rest kommt trotzdem
            fehler.append(f"{was}: {e}")
            return None

    # PV
    pv = sicher("PV", lambda: pv_monat(jahr, m0))
    pv_vj = sicher("PV Vorjahr", lambda: pv_monat(jahr - 1, m0))
    if pv is not None:
        zeile = f"☀️ PV-Anlage: {zahl(pv)} kWh"
        if pv_vj:
            zeile += f" ({MONAT[m0]} {jahr - 1}: {zahl(pv_vj)} kWh, {'+' if pv >= pv_vj else '−'}{zahl(abs(round_js((pv / pv_vj - 1) * 100)))} %)"
        z.append(zeile)

    # Laden und Boiler
    def lb_holen():
        pv_f = feeds_bereich(KANAL["PV"], von, bis, PV_READ_KEY)
        wb_f = feeds_bereich(KANAL["WALLBOX"], von, bis)
        bo_f = feeds_bereich(KANAL["BOILER"], von, bis)
        return laden_und_boiler(wb_f, pv_f, bo_f)
    lb = sicher("Laden/Boiler", lb_holen)
    if lb:
        pa, pb = prozent(lb["autoPv"], lb["auto"]), prozent(lb["boilerPv"], lb["boiler"])
        z.append(f"🚗 Laden: {zahl(lb['auto'])} kWh" + (f", davon {zahl(lb['autoPv'])} kWh aus PV ({pa} %)" if lb["auto"] >= 0.5 else "")
                 + (f" · {lb['vorgaenge']} Mal eingesteckt" if lb["vorgaenge"] else ""))
        z.append(f"💧 Boiler: {zahl(lb['boiler'])} kWh" + (f", davon {zahl(lb['boilerPv'])} kWh aus PV ({pb} %)" if lb["boiler"] >= 0.5 else "")
                 + f" · Ø {zahl(lb['boiler'] / len(tage), 1)} kWh je Tag")

    # Heizung (nur wenn im Monat gebrannt wurde)
    def hz_holen():
        f = feeds_bereich(KANAL["HEIZUNG"], von, bis)
        if not f:
            return None
        ph = heiz_phasen(f)
        try:
            temps = temperaturen()
        except Exception:
            temps = {}
        hg = zt = bt = 0.0
        je_tag = {}
        for p in ph:
            d = lokal(p["s"])["datum"]
            e = je_tag.setdefault(d, {"z": 0, "b": 0.0})
            if p["voll"]:
                e["z"] += 1
            e["b"] += (p["be"] - p["s"]) / 60000
        for d in tage:
            if temps.get(d) is not None:
                hg += hgt(temps[d])
                zt += je_tag.get(d, {}).get("z", 0)
                bt += je_tag.get(d, {}).get("b", 0.0)
        return {"zyk": sum(1 for p in ph if p["voll"]), "glut": sum(1 for p in ph if not p["voll"]),
                "brenn": sum((p["be"] - p["s"]) / 60000 for p in ph), "hg": hg, "zt": zt, "bt": bt}
    hz = sicher("Heizung", hz_holen)
    if hz and hz["brenn"] > 0:
        z.append(f"🔥 Heizung: {zahl(hz['zyk'])} Heizzyklen (Ø {zahl(hz['zyk'] / len(tage), 1)} je Tag), {zahl(hz['glut'])} Gluterhaltung, "
                 f"Brennzeit {zahl(hz['brenn'] / 60, 0)} h")
        if hz["hg"] >= 10:
            z.append(f"   {zahl(hz['hg'])} Heizgradtage · {zahl(hz['bt'] / hz['hg'], 1)} min Brennzeit und {zahl(hz['zt'] / hz['hg'], 2)} Heizzyklen je Heizgradtag")

    # Asche-Leerungen und Bunker-Auffuellungen (Cloudflare Worker /heizung)
    if heizung_url:
        hd = sicher("Heizung-Daten", lambda: http_json(heizung_url))
        if hd is not None:
            def im_monat(iso):
                try:
                    t = parse_ms(iso)
                except (TypeError, ValueError):
                    return False
                return von <= t < bis
            sd = hd.get("schnitzel") or {}
            leer = len([x for x in (hd.get("leerungen") or []) if im_monat(x)])
            auf = [x for x in (sd.get("auffuellungen") or []) if im_monat(x)]
            if leer or auf:
                zeile = f"   Asche: {leer} Leerung{'' if leer == 1 else 'en'} · Schnitzel-Bunker: {len(auf)} Auffüllung{'' if len(auf) == 1 else 'en'}"
                if auf:
                    m3 = sum(20 * (1 - (zahl_oder_none((sd.get("rest") or {}).get(x)) or 0) / 100) for x in auf)
                    zeile += f" ({zahl(m3)} m³)"
                z.append(zeile)

    # Pumpwerk
    if pumpwerk_key:
        def pw_holen():
            f = feeds_bereich(KANAL["PUMPWERK"], von, bis, pumpwerk_key)
            if not f:
                return None
            nacht = [x for x in f if lokal(parse_ms(x["created_at"]))["h"] < 5]
            # Nachtstarts je Nacht getrennt (die Zaehler springen um Mitternacht auf 0)
            ns = 0
            je_nacht = {}
            for x in nacht:
                je_nacht.setdefault(lokal(parse_ms(x["created_at"]))["datum"], []).append(x)
            for k in je_nacht:
                ns += pw_summe(je_nacht[k])["starts"]
            st = len([x for x in f if (zahl_oder_none(x.get("field6")) or 0) >= 0.5])
            return {**pw_summe(f), "nacht": ns, "stoerMin": st}
        pw = sicher("Pumpwerk", pw_holen)
        if pw:
            z.append(f"🚰 Pumpwerk: {zahl(pw['starts'])} Einschaltungen (Ø {zahl(pw['starts'] / len(tage), 1)} je Tag), {zahl(pw['sec'] / 3600, 1)} h Laufzeit"
                     + (f", Ø {zahl(pw['sec'] / pw['starts'])} s je Start" if pw["starts"] else "")
                     + f" · {js_zahl(pw['nacht'])} Nachtstarts (0–5 Uhr)"
                     + (f" · Störung {pw['stoerMin']} min" if pw["stoerMin"] else ""))
    if len(z) <= 2:
        z.append("Keine Daten für diesen Monat.")
    if fehler:
        z += ["", "Nicht berechnet:"] + ["- " + f for f in fehler]
    z += ["", f"Dashboard: {DASHBOARD}", "", "– Zuhause-Monatsbericht (Raspberry Pi)"]
    return {"subject": f"📊 Zuhause: Monatsbericht {name}", "text": "\n".join(z)}


# ---------------------------------------------------------------- Mail und Zustand

def sende_mail(betreff, text):
    """Versand ueber Resend (kostenlose Stufe, Absender onboarding@resend.dev, nur an die Adresse des Resend-Kontos)."""
    body = json.dumps({"from": "Zuhause-Monatsbericht <onboarding@resend.dev>", "to": [env("MAIL_AN")],
                       "subject": betreff, "text": text}).encode("utf-8")
    req = urllib.request.Request("https://api.resend.com/emails", data=body, method="POST", headers={
        "Authorization": f"Bearer {env('RESEND_API_KEY')}", "Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Resend: HTTP {e.code} {e.read().decode('utf-8', 'replace')[:300]}") from e


def state_datei():
    pfad = env("MONATSBERICHT_STATE_FILE", pflicht=False)
    if pfad:
        return pfad
    return os.path.join(env("STATE_DIRECTORY", pflicht=False) or ".", STATE_NAME)


def gesendet_lesen():
    try:
        with open(state_datei(), encoding="utf-8") as f:
            return json.load(f).get("monat")
    except (OSError, ValueError):
        return None


def gesendet_merken(schluessel):
    pfad = state_datei()
    tmp = pfad + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"monat": schluessel, "zeit": datetime.now(timezone.utc).isoformat()}, f)
    os.replace(tmp, pfad)


def vormonat(jetzt=None):
    h = lokal(int((jetzt or datetime.now(timezone.utc)).timestamp() * 1000))["datum"]
    j, m = int(h[:4]), int(h[5:7]) - 1
    return (j - 1, 11) if m == 0 else (j, m - 1)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="Bericht ausgeben, nichts senden, nichts merken")
    ap.add_argument("--test-mail", action="store_true", help="Bericht senden, aber nichts merken")
    ap.add_argument("--monat", help="JJJJ-MM statt des Vormonats (nur mit --dry-run/--test-mail)")
    a = ap.parse_args(argv)
    probe = a.dry_run or a.test_mail
    if a.monat and not probe:
        raise SystemExit("--monat nur zusammen mit --dry-run oder --test-mail")
    heute = lokal(int(datetime.now(timezone.utc).timestamp() * 1000))["datum"]
    if a.monat:
        j, m = int(a.monat[:4]), int(a.monat[5:7]) - 1
    else:
        j, m = vormonat()
    schluessel = f"{j}-{m + 1:02d}"
    if not probe:
        gesendet = gesendet_lesen()
        if int(heute[8:10]) > 5 or gesendet == schluessel:
            print(f"Monatsbericht {schluessel}: {'schon gesendet' if gesendet == schluessel else 'nur am 1.–5. des Monats'}")
            return 0
    b = bericht(j, m, env("HEIZUNG_URL", pflicht=False), env("PUMPWERK_READ_KEY", pflicht=False))
    if a.dry_run:
        print(b["subject"] + "\n\n" + b["text"])
        return 0
    sende_mail(b["subject"], b["text"])
    if not probe:
        gesendet_merken(schluessel)
    print(f"E-Mail gesendet: {b['subject']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
