"""Tests fuer monatsbericht/monatsbericht.py mit simulierten ThingSpeak-/Worker-Antworten (kein Netzwerk).
Aufruf:  python tests/monatsbericht_test.py
"""
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "monatsbericht", pathlib.Path(__file__).resolve().parent.parent / "monatsbericht" / "monatsbericht.py")
mb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mb)


def feed(zeit, **felder):
    return {"created_at": zeit, "entry_id": hash((zeit, tuple(sorted(felder.items())))) & 0xFFFFFF, **felder}


class Hilfen(unittest.TestCase):
    def test_zahl_wie_javascript(self):
        self.assertEqual(mb.zahl(1168.4), "1'168")
        self.assertEqual(mb.zahl(1234567.891, 1), "1'234'567.9")
        self.assertEqual(mb.zahl(0.5), "1")        # halbe nach aussen wie JavaScript
        self.assertEqual(mb.zahl(2.5), "3")
        self.assertEqual(mb.zahl(6.35, 1), "6.4")
        self.assertEqual(mb.zahl(0), "0")

    def test_js_zahl(self):
        self.assertEqual(mb.js_zahl(3.0), "3")
        self.assertEqual(mb.js_zahl(2.5), "2.5")

    def test_prozent(self):
        self.assertEqual(mb.prozent(237, 403), 59)
        self.assertIsNone(mb.prozent(1, 0))

    def test_tag_beginn_sommer_winterzeit(self):
        # Winter: 00:00 Zuerich = 23:00 UTC des Vortags, Sommer: 22:00 UTC
        self.assertEqual(mb.tag_beginn("2026-11-01"), int(datetime(2026, 10, 31, 23, tzinfo=timezone.utc).timestamp() * 1000))
        self.assertEqual(mb.tag_beginn("2026-07-01"), int(datetime(2026, 6, 30, 22, tzinfo=timezone.utc).timestamp() * 1000))
        # Umstellung 25.10.2026: der Tag hat 25 Stunden
        self.assertEqual(mb.tag_beginn("2026-10-26") - mb.tag_beginn("2026-10-25"), 25 * 3600000)

    def test_plus_tage_und_lokal(self):
        self.assertEqual(mb.plus_tage("2026-02-28", 1), "2026-03-01")
        self.assertEqual(mb.plus_tage("2026-01-01", -1), "2025-12-31")
        l = mb.lokal(int(datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc).timestamp() * 1000))
        self.assertEqual((l["datum"], l["h"], l["monat"]), ("2027-01-01", 0, 0))

    def test_ts_stempel(self):
        self.assertEqual(mb.ts_stempel(int(datetime(2026, 11, 5, 7, 8, 9, tzinfo=timezone.utc).timestamp() * 1000)), "2026-11-05 07:08:09")

    def test_hgt(self):
        self.assertEqual(mb.hgt(5), 15)
        self.assertEqual(mb.hgt(12), 0)

    def test_vormonat(self):
        self.assertEqual(mb.vormonat(datetime(2027, 1, 2, 7, 10, tzinfo=timezone.utc)), (2026, 11))
        self.assertEqual(mb.vormonat(datetime(2026, 12, 15, 7, 10, tzinfo=timezone.utc)), (2026, 10))


class Rechnungen(unittest.TestCase):
    def test_pw_summe_ohne_reset_und_luecken(self):
        f = [feed("2026-11-10T00:00:00Z", field3="10", field2="1"),
             feed("2026-11-10T00:01:00Z", field3="25", field2="2"),
             feed("2026-11-10T00:02:00Z", field3="", field2="2"),      # Luecke: wird uebersprungen
             feed("2026-11-10T00:03:00Z", field3="40", field2="3"),
             feed("2026-11-10T00:04:00Z", field3="0", field2="0"),     # Reset um Mitternacht: zaehlt nicht
             feed("2026-11-10T00:05:00Z", field3="5", field2="1")]
        s = mb.pw_summe(f)
        self.assertEqual((s["sec"], s["starts"], s["n"]), (15 + 15 + 5, 1 + 1 + 1, 6))

    def test_halter_haelt_hoechstens_15_minuten(self):
        f = [feed("2026-11-10T10:00:00Z", field1="100")]
        h = mb.halter(f, "field1")
        t0 = mb.parse_ms("2026-11-10T10:00:00Z")
        self.assertEqual(h(t0 + 14 * 60000), 100.0)
        self.assertIsNone(h(t0 + 16 * 60000))

    def test_heizzyklus_wird_erkannt(self):
        # Kessel oben field1 = 60, Abgas field8 steigt auf 200 und faellt wieder unter Kessel + 20 K
        werte = [60, 60, 120, 180, 200, 200, 200, 190, 150, 100, 75, 70, 70]
        f = [feed(f"2026-11-10T10:{i:02d}:00Z", field1="60", field8=str(a)) for i, a in enumerate(werte)]
        ph = mb.heiz_phasen(f)
        self.assertEqual(len(ph), 1)
        self.assertTrue(ph[0]["voll"])
        self.assertGreater(ph[0]["be"], ph[0]["s"])

    def test_flackern_im_feuer_bleibt_ein_zyklus(self):
        # wie 14.12.2026 08:04: Abgas 239 -> 201 -> 234 (sauberer Fuehler), Kessel steigt dabei ohne Unterbruch
        abgas = [70, 239, 230, 225, 222, 218, 210, 201, 199, 214, 230, 234, 228, 220, 150, 100, 80]
        f = [feed(f"2026-12-14T08:{i:02d}:00Z", field1=str(62 + 1.5 * i), field8=str(a)) for i, a in enumerate(abgas)]
        ph = [p for p in mb.heiz_phasen(f) if p["voll"]]
        self.assertEqual(len(ph), 1)

    def test_neustart_bei_kaelte_ohne_abkuehlen(self):
        # Kessel steht bei 66 (Feuer aus), Abgas faellt nur auf 110 und steigt mit dem neuen Feuer wieder: zwei Zyklen
        abgas = [70, 200, 210, 210, 205, 160, 130, 115, 110, 110, 110, 110, 160, 205, 210, 210, 150, 100, 80]
        kessel = [66, 66, 67, 68, 69, 69, 68, 67, 66, 66, 66, 66, 66, 67, 68, 69, 69, 69, 69]
        f = [feed(f"2026-11-28T08:{i:02d}:00Z", field1=str(k), field8=str(a)) for i, (a, k) in enumerate(zip(abgas, kessel))]
        ph = [p for p in mb.heiz_phasen(f) if p["voll"]]
        self.assertEqual(len(ph), 2)

    def test_lesefehler_werden_ignoriert(self):
        f = [feed(f"2026-11-10T10:{i:02d}:00Z", field1="60", field8="-127") for i in range(10)]
        self.assertEqual(mb.heiz_phasen(f), [])

    def test_laden_pv_anteil(self):
        # 60 min Laden mit 5 kW (field4 in mW), PV 8 kW, Boiler 0: Ueberschuss reicht fuer alles
        wb = [feed(f"2026-11-10T{10 + i // 60:02d}:{i % 60:02d}:00Z", field4="5000000", field3="6000", field8="66") for i in range(0, 61)]
        pv = [feed("2026-11-10T10:00:00Z", field1="8000")]
        bo = [feed("2026-11-10T10:00:00Z", field3="0")]
        r = mb.laden_und_boiler(wb, pv, bo)
        self.assertAlmostEqual(r["auto"], 5.0, places=2)
        self.assertEqual(r["vorgaenge"], 1)
        self.assertLessEqual(r["autoPv"], r["auto"])
        self.assertGreater(r["autoPv"], 0)


class BerichtUndLauf(unittest.TestCase):
    def test_bericht_ohne_daten(self):
        with mock.patch.object(mb, "pv_monat", return_value=None), \
                mock.patch.object(mb, "feeds_bereich", side_effect=RuntimeError("HTTP 500")):
            b = mb.bericht(2026, 10)
        self.assertEqual(b["subject"], "📊 Zuhause: Monatsbericht November 2026")
        self.assertIn("Keine Daten für diesen Monat.", b["text"])
        self.assertIn("Nicht berechnet:", b["text"])
        self.assertTrue(b["text"].endswith("– Zuhause-Monatsbericht (Raspberry Pi)"))

    def test_abschnitt_faellt_aus_rest_kommt(self):
        def feeds(kanal, *a, **k):
            if kanal == mb.KANAL["HEIZUNG"]:
                raise RuntimeError("Kanal 172428: HTTP 500")
            return []
        with mock.patch.object(mb, "pv_monat", side_effect=[1168.0, 1826.0]), mock.patch.object(mb, "feeds_bereich", side_effect=feeds):
            b = mb.bericht(2026, 10)
        self.assertIn("☀️ PV-Anlage: 1'168 kWh (November 2025: 1'826 kWh, −36 %)", b["text"])
        self.assertIn("Nicht berechnet:\n- Heizung: Kanal 172428: HTTP 500", b["text"])

    def test_asche_und_bunker(self):
        hd = {"leerungen": ["2026-11-12T19:51:00.000Z", "2026-12-01T10:00:00.000Z"],
              "schnitzel": {"auffuellungen": ["2026-11-20T08:00:00.000Z"], "rest": {"2026-11-20T08:00:00.000Z": 30}}}
        with mock.patch.object(mb, "pv_monat", return_value=None), mock.patch.object(mb, "feeds_bereich", return_value=[]), \
                mock.patch.object(mb, "http_json", return_value=hd):
            b = mb.bericht(2026, 10, heizung_url="https://x/heizung")
        self.assertIn("   Asche: 1 Leerung · Schnitzel-Bunker: 1 Auffüllung (14 m³)", b["text"])

    def test_pumpwerk_nur_mit_key(self):
        f = [feed("2026-11-10T00:00:00Z", field3="10", field2="1", field6="0"),
             feed("2026-11-10T00:01:00Z", field3="70", field2="2", field6="1")]
        with mock.patch.object(mb, "pv_monat", return_value=None), \
                mock.patch.object(mb, "feeds_bereich", side_effect=lambda k, *a, **kw: f if k == mb.KANAL["PUMPWERK"] else []):
            ohne = mb.bericht(2026, 10)
            mit = mb.bericht(2026, 10, pumpwerk_key="KEY")
        self.assertNotIn("Pumpwerk", ohne["text"])
        self.assertIn("🚰 Pumpwerk: 1 Einschaltungen", mit["text"])
        self.assertIn("1 Nachtstarts (0–5 Uhr) · Störung 1 min", mit["text"])


class Lauf(unittest.TestCase):
    def setUp(self):
        self.verz = tempfile.TemporaryDirectory()
        self.addCleanup(self.verz.cleanup)
        self.state = os.path.join(self.verz.name, "gesendet.json")
        p = mock.patch.dict(os.environ, {"MONATSBERICHT_STATE_FILE": self.state, "RESEND_API_KEY": "k", "MAIL_AN": "a@b.ch"}, clear=False)
        p.start()
        self.addCleanup(p.stop)
        self.bericht = {"subject": "S", "text": "T"}

    def lauf(self, heute, args):
        jetzt = datetime.fromisoformat(heute).replace(tzinfo=timezone.utc)
        ms = int(jetzt.timestamp() * 1000)
        with mock.patch.object(mb, "bericht", return_value=self.bericht) as b, mock.patch.object(mb, "sende_mail") as m, \
                mock.patch.object(mb, "vormonat", return_value=(2026, 10)), \
                mock.patch.object(mb, "lokal", side_effect=lambda x, _l=mb.lokal: _l(ms if x > ms - 10 else x)):
            rc = mb.main(args)
        return rc, b, m

    def test_sendet_am_ersten_einmal(self):
        rc, b, m = self.lauf("2026-12-01T06:10:00", [])
        m.assert_called_once_with("S", "T")
        self.assertEqual(json.load(open(self.state, encoding="utf-8"))["monat"], "2026-11")
        rc, b, m = self.lauf("2026-12-02T06:10:00", [])
        m.assert_not_called()   # schon gesendet

    def test_nach_dem_fuenften_nicht(self):
        rc, b, m = self.lauf("2026-12-06T06:10:00", [])
        m.assert_not_called()
        self.assertFalse(os.path.exists(self.state))

    def test_nachholen_bis_zum_fuenften(self):
        rc, b, m = self.lauf("2026-12-05T06:10:00", [])
        m.assert_called_once()

    def test_dry_run_sendet_und_merkt_nichts(self):
        rc, b, m = self.lauf("2026-12-15T06:10:00", ["--dry-run"])
        m.assert_not_called()
        self.assertFalse(os.path.exists(self.state))

    def test_test_mail_sendet_aber_merkt_nichts(self):
        rc, b, m = self.lauf("2026-12-15T06:10:00", ["--test-mail"])
        m.assert_called_once()
        self.assertFalse(os.path.exists(self.state))

    def test_monat_nur_mit_probelauf(self):
        with self.assertRaises(SystemExit):
            mb.main(["--monat", "2026-10"])


if __name__ == "__main__":
    unittest.main()
