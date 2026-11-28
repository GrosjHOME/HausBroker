"""Tests fuer tibber/tibber_token_neu.py (ohne Tibber, ohne Browser).
Aufruf:  python tests/tibber_token_test.py
"""
import importlib.util
import json
import pathlib
import threading
import unittest
import urllib.parse
import urllib.request
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "tibber_token_neu", pathlib.Path(__file__).resolve().parent.parent / "tibber" / "tibber_token_neu.py")
tt = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tt)


class Adresse(unittest.TestCase):
    def test_url_enthaelt_alles(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(tt.baue_url("cid", "st")).query)
        self.assertEqual(q["client_id"], ["cid"])
        self.assertEqual(q["state"], ["st"])
        self.assertEqual(q["redirect_uri"], [tt.REDIRECT])
        self.assertIn("offline_access", q["scope"][0])

    def test_code_wird_gelesen(self):
        self.assertEqual(tt.code_aus_adresse(f"{tt.REDIRECT}?code=a%2Bb&state=st", "st"), "a+b")

    def test_falscher_state(self):
        with self.assertRaises(tt.Fehler):
            tt.code_aus_adresse(f"{tt.REDIRECT}?code=x&state=anders", "st")

    def test_kein_code_und_fehler(self):
        with self.assertRaises(tt.Fehler):
            tt.code_aus_adresse(f"{tt.REDIRECT}?state=st", "st")
        with self.assertRaises(tt.Fehler):
            tt.code_aus_adresse(f"{tt.REDIRECT}?error=access_denied", "st")


class Tausch(unittest.TestCase):
    def _antwort(self, daten):
        r = mock.MagicMock()
        r.read.return_value = json.dumps(daten).encode()
        r.__enter__.return_value = r
        return r

    def test_token_kommt_zurueck(self):
        with mock.patch.object(urllib.request, "urlopen", return_value=self._antwort({"refresh_token": "R"})):
            self.assertEqual(tt.tausche_code("c", "id", "sec"), "R")

    def test_ohne_refresh_token(self):
        with mock.patch.object(urllib.request, "urlopen", return_value=self._antwort({"access_token": "A"})):
            with self.assertRaises(tt.Fehler):
                tt.tausche_code("c", "id", "sec")


class Rueckleitung(unittest.TestCase):
    def test_lokaler_server_nimmt_code_entgegen(self):
        hole, server = tt.warte_auf_rueckleitung()
        if hole is None:
            self.skipTest("Port 8123 ist belegt")
        threading.Timer(0.3, lambda: urllib.request.urlopen(
            f"http://127.0.0.1:{tt.PORT}/callback?code=abc&state=st", timeout=5).read()).start()
        with mock.patch.object(tt, "WARTE_S", 5):
            adresse = hole()
        self.assertEqual(tt.code_aus_adresse(adresse, "st"), "abc")


if __name__ == "__main__":
    unittest.main()
