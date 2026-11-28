"""Tests fuer tibber/tibber_poller.py mit simulierten Tibber-Antworten (kein Netzwerk).
Aufruf:  python tests/tibber_test.py
"""
import importlib.util
import json
import os
import pathlib
import tempfile
import time
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "tibber_poller", pathlib.Path(__file__).resolve().parent.parent / "tibber" / "tibber_poller.py")
tp = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tp)

ENV = {"TIBBER_CLIENT_ID": "cid", "TIBBER_CLIENT_SECRET": "sec",
       "TIBBER_REFRESH_TOKEN": "env-token", "TS_WRITE_KEY": "key"}


class TokenKette(unittest.TestCase):
    def setUp(self):
        self.verz = tempfile.TemporaryDirectory()
        self.pfad = os.path.join(self.verz.name, "tibber_token.json")
        p = mock.patch.dict(os.environ, ENV, clear=False)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.verz.cleanup)

    def test_neuer_token_wird_sofort_gespeichert(self):
        with mock.patch.object(tp, "refresh", return_value={"access_token": "A1", "refresh_token": "neu1"}):
            self.assertEqual(tp.hole_access_token(self.pfad), "A1")
        self.assertEqual(tp.lade_status(self.pfad)["refresh_token"], "neu1")
        self.assertEqual(oct(os.stat(self.pfad).st_mode & 0o777), "0o600")

    def test_gespeicherter_token_zuerst_dann_env(self):
        tp.speichere_status(self.pfad, {"refresh_token": "alt"})
        versuche = []

        def fake(token):
            versuche.append(token)
            if token == "alt":
                raise tp.Fehler("HTTP 400")
            return {"access_token": "A2", "refresh_token": "neu2"}
        with mock.patch.object(tp, "refresh", side_effect=fake):
            self.assertEqual(tp.hole_access_token(self.pfad), "A2")
        self.assertEqual(versuche, ["alt", "env-token"])
        self.assertEqual(tp.lade_status(self.pfad)["refresh_token"], "neu2")

    def test_alle_token_abgelehnt(self):
        with mock.patch.object(tp, "refresh", side_effect=tp.Fehler("HTTP 403")):
            with self.assertRaises(tp.Fehler):
                tp.hole_access_token(self.pfad)
        self.assertEqual(tp.lade_status(self.pfad), {})   # nichts Kaputtes gespeichert

    def test_access_token_aus_zwischenspeicher(self):
        tp.speichere_status(self.pfad, {"refresh_token": "r", "access_token": "A3",
                                        "access_bis": time.time() + 600})
        with mock.patch.object(tp, "refresh", side_effect=AssertionError("kein Refresh noetig")):
            self.assertEqual(tp.hole_access_token(self.pfad), "A3")

    def test_abgelaufener_zwischenspeicher_refresht(self):
        tp.speichere_status(self.pfad, {"refresh_token": "r", "access_token": "A3",
                                        "access_bis": time.time() - 5})
        with mock.patch.object(tp, "refresh", return_value={"access_token": "A4", "refresh_token": "r2",
                                                            "expires_in": 3600}):
            self.assertEqual(tp.hole_access_token(self.pfad), "A4")
        st = tp.lade_status(self.pfad)
        self.assertEqual((st["refresh_token"], st["access_token"]), ("r2", "A4"))

    def test_kein_token_ueberhaupt(self):
        with mock.patch.dict(os.environ, {"TIBBER_REFRESH_TOKEN": ""}):
            with self.assertRaises(tp.Fehler):
                tp.hole_access_token(self.pfad)


class Felder(unittest.TestCase):
    def test_laedt(self):
        f = tp.baue_felder({"storage.stateOfCharge": 55, "storage.targetStateOfCharge": 80,
                            "range.remaining": 212345, "charging.status": "charging",
                            "connector.status": "connected", "charging.timeToFullyCharged": 1.5})
        self.assertEqual(f, {"field1": 55, "field2": 212, "field4": 80, "field5": 1, "field6": 1, "field7": 90})

    def test_laedt_nicht_restzeit_null(self):
        f = tp.baue_felder({"storage.stateOfCharge": 55, "charging.status": "notCharging",
                            "connector.status": "disconnected", "charging.timeToFullyCharged": 2})
        self.assertEqual((f["field5"], f["field6"], f["field7"], f["field2"]), (0, 0, 0, None))


class Ablauf(unittest.TestCase):
    def test_dry_run_schreibt_nicht_nach_thingspeak(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.dict(os.environ, {**ENV, "TIBBER_STATE_FILE": os.path.join(d, "s.json")}), \
             mock.patch.object(tp, "refresh", return_value={"access_token": "A", "refresh_token": "n"}), \
             mock.patch.object(tp, "finde_fahrzeug", return_value={"storage.stateOfCharge": 40}), \
             mock.patch.object(tp, "thingspeak", side_effect=AssertionError("darf nicht schreiben")):
            self.assertEqual(tp.main(["--dry-run"]), 0)

    def test_kein_fahrzeug(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.dict(os.environ, {**ENV, "TIBBER_STATE_FILE": os.path.join(d, "s.json")}), \
             mock.patch.object(tp, "refresh", return_value={"access_token": "A", "refresh_token": "n"}), \
             mock.patch.object(tp, "finde_fahrzeug", return_value=None):
            with self.assertRaises(tp.Fehler):
                tp.main([])


if __name__ == "__main__":
    unittest.main()
