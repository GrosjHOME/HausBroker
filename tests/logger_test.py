"""Tests fuer logger/hausbroker_logger.py (ohne MQTT-Broker und ohne paho):
    python tests/logger_test.py
"""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "logger"))
import hausbroker_logger as hl


class WertTest(unittest.TestCase):
    def test_zahlen_und_text(self):
        self.assertEqual(hl.wert_aus_nutzlast(b"42"), 42)
        self.assertIsInstance(hl.wert_aus_nutzlast(b"42"), int)
        self.assertEqual(hl.wert_aus_nutzlast(b"-3"), -3)
        self.assertEqual(hl.wert_aus_nutzlast(b"61.5"), 61.5)
        self.assertEqual(hl.wert_aus_nutzlast(b"0"), 0)
        self.assertEqual(hl.wert_aus_nutzlast(b"87;2"), "87;2")        # Asche-Prognose bleibt Text
        self.assertEqual(hl.wert_aus_nutzlast(b"automat_viel"), "automat_viel")
        self.assertEqual(hl.wert_aus_nutzlast(b"007"), "007")          # keine Zahl in Normalform: Text
        self.assertEqual(hl.wert_aus_nutzlast(b"nan"), "nan")
        self.assertEqual(hl.wert_aus_nutzlast(b""), "")
        self.assertEqual(hl.wert_aus_nutzlast(b'{"typ":"ein","t":1}'), '{"typ":"ein","t":1}')
        self.assertEqual(hl.wert_aus_nutzlast(b"\xff\xfe"), b"\xff\xfe")
        self.assertEqual(hl.wert_aus_nutzlast(b"123456789012345678901234"), "123456789012345678901234")   # zu lang fuer INTEGER


class LoggerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pfad = os.path.join(self.tmp.name, "test.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def neu(self, **kw):
        db = hl.Datenbank(self.pfad)
        p = hl.Protokollierer(db, **kw)
        p.starte()
        return db, p

    def zeilen(self):
        con = sqlite3.connect(self.pfad)
        try:
            return con.execute("SELECT topic, wert, ts_ms FROM verlauf ORDER BY ts_ms, topic").fetchall()
        finally:
            con.close()

    def test_nur_aenderungen_werden_gespeichert(self):
        db, p = self.neu()
        self.assertTrue(p.nachricht("haus/heizung/kessel_oben_c", b"61.5", 1000))
        self.assertFalse(p.nachricht("haus/heizung/kessel_oben_c", b"61.5", 6000))   # gleich: nichts
        self.assertTrue(p.nachricht("haus/heizung/kessel_oben_c", b"62.0", 11000))
        self.assertTrue(p.nachricht("haus/heizung/austragung_status", b"aus", 11000))
        self.assertEqual(p.speichern(), 3)
        self.assertEqual([(t, w, ts) for t, w, ts in self.zeilen()],
                         [("haus/heizung/kessel_oben_c", 61.5, 1000), ("haus/heizung/austragung_status", "aus", 11000),
                          ("haus/heizung/kessel_oben_c", 62.0, 11000)])
        self.assertEqual(p.speichern(), 0)   # nichts Neues
        db.schliessen()

    def test_zahlen_bleiben_zahlen_in_der_datenbank(self):
        db, p = self.neu()
        p.nachricht("haus/pv/leistung", b"2400", 1)
        p.nachricht("haus/pv/energie/tag", b"12.3", 2)
        p.nachricht("haus/pv/online", b"1", 3)
        p.speichern()
        con = sqlite3.connect(self.pfad)
        typen = dict(con.execute("SELECT t.name, typeof(w.wert) FROM werte w JOIN topics t ON t.id = w.topic_id"))
        con.close()
        self.assertEqual(typen, {"haus/pv/leistung": "integer", "haus/pv/energie/tag": "real", "haus/pv/online": "integer"})
        db.schliessen()

    def test_neustart_schreibt_unveraenderte_werte_nicht_doppelt(self):
        db, p = self.neu()
        p.nachricht("haus/boiler/temp_mitte", b"55", 1)
        p.speichern()
        db.schliessen()
        db2, p2 = self.neu()                                  # Neustart: Retained-Wert kommt sofort wieder
        self.assertFalse(p2.nachricht("haus/boiler/temp_mitte", b"55", 99))
        self.assertTrue(p2.nachricht("haus/boiler/temp_mitte", b"56", 100))
        self.assertEqual(p2.speichern(), 1)
        self.assertEqual(len(self.zeilen()), 2)
        db2.schliessen()

    def test_stick_fehlt_werte_bleiben_im_speicher(self):
        db = hl.Datenbank(self.pfad, mount=os.path.join(self.tmp.name, "nicht-eingehaengt"))
        p = hl.Protokollierer(db)
        self.assertFalse(p.starte())
        p.nachricht("haus/pv/leistung", b"100", 1)
        self.assertEqual(p.speichern(), -1)
        self.assertEqual(len(p.puffer), 1)
        self.assertFalse(os.path.exists(self.pfad))          # nichts auf die SD-Karte geschrieben
        db.mount = None                                      # Stick ist wieder da
        self.assertTrue(p.starte())
        p.nachricht("haus/pv/leistung", b"200", 2)
        self.assertEqual(p.speichern(), 2)                   # beide, in der richtigen Reihenfolge
        self.assertEqual([w for _t, w, _ts in self.zeilen()], [100, 200])
        db.schliessen()

    def test_puffer_ist_begrenzt(self):
        db, p = self.neu(max_puffer=3)
        for i in range(10):
            p.nachricht("haus/pv/leistung", str(i).encode(), i)
        self.assertEqual(len(p.puffer), 3)
        self.assertEqual([w for _t, _ts, w in p.puffer], [7, 8, 9])
        self.assertEqual(p.verworfen, 7)
        db.schliessen()

    def test_aufraeumen(self):
        db, p = self.neu()
        p.nachricht("haus/pv/leistung", b"1", 1000)
        p.nachricht("haus/pv/leistung", b"2", 5000)
        p.speichern()
        self.assertEqual(db.loesche_aelter_als(3000), 1)
        self.assertEqual([w for _t, w, _ts in self.zeilen()], [2])
        db.schliessen()


if __name__ == "__main__":
    unittest.main(verbosity=2)
