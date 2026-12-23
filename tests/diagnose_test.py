"""Tests fuer diagnose/hausbroker_diagnose.py (ohne Broker, ohne Raspberry Pi, ohne paho):
    python tests/diagnose_test.py
"""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "diagnose"))
import hausbroker_diagnose as hd


def fs(blocks, frei):
    return lambda _pfad: types.SimpleNamespace(f_blocks=blocks, f_bavail=frei)


class Systemwerte(unittest.TestCase):
    def test_laufzeit(self):
        self.assertEqual(hd.laufzeit_s("12345.67 890.12\n"), "12345")
        self.assertIsNone(hd.laufzeit_s(None))
        self.assertIsNone(hd.laufzeit_s("unsinn"))
        self.assertIsNone(hd.laufzeit_s(""))

    def test_last(self):
        self.assertEqual(hd.last_1min("0.52 0.41 0.30 1/234 5678\n"), "0.52")
        self.assertEqual(hd.last_1min("4 3 2"), "4.00")
        self.assertIsNone(hd.last_1min(None))

    def test_temperatur(self):
        self.assertEqual(hd.cpu_temp_c("48312\n"), "48.3")
        self.assertIsNone(hd.cpu_temp_c("999999"))     # ausserhalb -40...150 Grad: Lesefehler
        self.assertIsNone(hd.cpu_temp_c("warm"))
        self.assertIsNone(hd.cpu_temp_c(None))

    def test_ram(self):
        text = "MemTotal:  948304 kB\nMemFree:  100000 kB\nMemAvailable:   512345 kB\nBuffers: 1 kB\n"
        self.assertEqual(hd.ram_frei_mb(text), "500")
        self.assertIsNone(hd.ram_frei_mb("MemTotal: 5 kB\n"))
        self.assertIsNone(hd.ram_frei_mb(None))

    def test_unterspannung(self):
        self.assertEqual(hd.unterspannung("0\n"), "0")
        self.assertEqual(hd.unterspannung("0x0"), "0")
        self.assertEqual(hd.unterspannung("50000"), "1")      # Bit 16 (und 18): seit dem Start aufgetreten
        self.assertEqual(hd.unterspannung("0x50005"), "2")    # Bit 0: jetzt gerade
        self.assertEqual(hd.unterspannung("20000"), "0")      # nur Takt gedrosselt, keine Unterspannung
        self.assertIsNone(hd.unterspannung(None))
        self.assertIsNone(hd.unterspannung("xyz"))

    def test_frei_prozent(self):
        self.assertEqual(hd.frei_prozent("/", fs(1000, 250)), "25")
        self.assertEqual(hd.frei_prozent("/", fs(3, 1)), "33")
        self.assertIsNone(hd.frei_prozent("/", fs(0, 0)))

        def kaputt(_pfad):
            raise OSError("weg")
        self.assertIsNone(hd.frei_prozent("/", kaputt))

    def test_stick(self):
        self.assertEqual(hd.stick_frei_prozent("/mnt/x", lambda p: True, fs(1000, 900)), "90")
        # nicht eingehaengt: -1, nicht der Wert der SD-Karte darunter
        self.assertEqual(hd.stick_frei_prozent("/mnt/x", lambda p: False, fs(1000, 900)), "-1")

    def test_pi_werte_laesst_unlesbares_weg(self):
        dateien = {hd.DATEI_UPTIME: "100.5 1.0", hd.DATEI_LAST: "0.10 0 0", hd.DATEI_RAM: "MemAvailable: 2048 kB\n"}
        w = hd.pi_werte(lies_datei=dateien.get)
        self.assertEqual(w["laufzeit_s"], "100")
        self.assertEqual(w["last_1min"], "0.10")
        self.assertEqual(w["ram_frei_mb"], "2")
        self.assertNotIn("cpu_temp_c", w)          # Datei fehlt (kein Raspberry Pi): Wert wird nicht gesendet
        self.assertNotIn("unterspannung", w)
        self.assertNotIn("stick_frei_prozent", w)  # ohne DIAGNOSE_STICK
        for v in w.values():
            self.assertIsInstance(v, str)


class Brokerwerte(unittest.TestCase):
    def test_zahl_am_anfang(self):
        self.assertEqual(hd.broker_wert("laufzeit_s", b"12345 seconds"), "12345")
        self.assertEqual(hd.broker_wert("clients_verbunden", b"7"), "7")
        self.assertEqual(hd.broker_wert("clients_verbunden", "7"), "7")

    def test_unsinn(self):
        self.assertIsNone(hd.broker_wert("laufzeit_s", b""))
        self.assertIsNone(hd.broker_wert("laufzeit_s", b"seconds 5"))
        self.assertIsNone(hd.broker_wert("laufzeit_s", b"\xff\xfe"))

    def test_alle_sys_topics_haben_namen(self):
        for topic, name in hd.SYS_TOPICS.items():
            self.assertTrue(topic.startswith("$SYS/broker/"))
            self.assertRegex(name, r"^[a-z0-9_]+$")


if __name__ == "__main__":
    unittest.main()
