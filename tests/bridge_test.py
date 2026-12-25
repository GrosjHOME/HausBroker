"""Tests fuer die Reserveleistung per App in bridge/hausbroker_bridge.py (ohne Broker, ohne Netz, ohne paho):
    python tests/bridge_test.py
"""
import os
import sys
import types
import unittest
import urllib.error

# paho ist auf dem Entwicklungsrechner nicht noetig: eine leere Attrappe genuegt, die Tests rufen kein MQTT auf
for name in ("paho", "paho.mqtt", "paho.mqtt.client"):
    sys.modules.setdefault(name, types.ModuleType(name))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bridge"))
import hausbroker_bridge as hb


class Welt:
    """Gespielter Worker und Broker."""

    def __init__(self, soll="poti", rev=0):
        self.worker = {"soll": soll, "rev": rev}
        self.posts = []
        self.publiziert = []
        self.fehler = None        # Ausnahme, die hole() wirft
        self.post_status = 200
        self.jetzt = 1000.0

    def hole(self):
        if self.fehler:
            raise self.fehler
        return dict(self.worker)

    def sende(self, body):
        self.posts.append(body)
        if self.post_status != 200:
            return self.post_status, {}
        if "soll" in body:
            neu = body["soll"]
            if neu != self.worker["soll"]:
                self.worker = {"soll": neu, "rev": self.worker["rev"] + 1}
        return 200, dict(self.worker)

    def publiziere(self, text):
        self.publiziert.append(text)

    def abgleich(self):
        a = hb.ReserveAbgleich(self.hole, self.sende, self.publiziere, jetzt=lambda: self.jetzt)
        return a


class NormalisierenTest(unittest.TestCase):
    def test_werte(self):
        n = hb.reserve_normalisieren
        self.assertEqual(n(b"poti"), "poti")
        self.assertEqual(n(b"3000"), "3000")
        self.assertEqual(n(b"-2500.4"), "-2500")
        self.assertEqual(n(b" 1500 "), "1500")
        self.assertEqual(n(b"11000"), "11000")
        self.assertEqual(n(b"11001"), "poti")      # ausserhalb des Bereichs: Poti, wie an der Wallbox
        self.assertEqual(n(b"-11001"), "poti")
        self.assertEqual(n(b""), "poti")           # retained Nachricht geloescht
        self.assertEqual(n(b"abc"), "poti")
        self.assertEqual(n(b"nan"), "poti")
        self.assertEqual(n(b"\xff\xfe"), "poti")
        self.assertEqual(n("2000"), "2000")


class AbgleichTest(unittest.TestCase):
    def test_start_ohne_stand_im_broker_setzt_worker_stand(self):
        w = Welt(soll=3000, rev=4)
        a = w.abgleich()
        self.assertTrue(a.abgleich())
        self.assertEqual(w.publiziert, ["3000"])
        self.assertEqual(w.posts, [])

    def test_start_broker_gewinnt(self):
        w = Welt(soll="poti", rev=0)
        a = w.abgleich()
        a.broker_nachricht(b"2000")                  # retained Stand am Broker
        self.assertTrue(a.abgleich())
        self.assertEqual(w.posts, [{"soll": 2000, "basisRev": 0}])
        self.assertEqual(w.publiziert, [])           # nichts an den Broker: der Stand dort gilt
        self.assertEqual(w.worker, {"soll": 2000, "rev": 1})
        self.assertEqual(a.rev, 1)

    def test_start_gleicher_stand_tut_nichts(self):
        w = Welt(soll="poti", rev=7)
        a = w.abgleich()
        a.broker_nachricht(b"poti")
        a.abgleich()
        self.assertEqual((w.posts, w.publiziert), ([], []))

    def test_neuer_wunsch_aus_der_app_geht_an_den_broker(self):
        w = Welt()
        a = w.abgleich()
        a.broker_nachricht(b"poti")
        a.abgleich()
        w.worker = {"soll": 2500, "rev": 1}          # App hat gesetzt
        a.abgleich()
        self.assertEqual(w.publiziert, ["2500"])
        a.broker_nachricht(b"2500")                  # Echo vom Broker
        a.abgleich()
        self.assertEqual(w.posts, [])                # kein Zurueckmelden des eigenen Werts
        self.assertEqual(w.publiziert, ["2500"])     # und kein zweites Publizieren

    def test_poti_impuls_an_der_wallbox_geht_an_den_worker(self):
        w = Welt(soll=2500, rev=3)
        a = w.abgleich()
        a.broker_nachricht(b"2500")
        a.abgleich()
        a.broker_nachricht(b"poti")                  # Wallbox hat "poti" geschrieben
        a.abgleich()
        self.assertEqual(w.posts, [{"soll": "poti", "basisRev": 3}])
        self.assertEqual(w.worker, {"soll": "poti", "rev": 4})
        a.abgleich()                                 # kein weiteres Melden
        self.assertEqual(len(w.posts), 1)

    def test_konflikt_neuerer_wunsch_im_worker_gewinnt(self):
        w = Welt(soll=2500, rev=3)
        a = w.abgleich()
        a.broker_nachricht(b"2500")
        a.abgleich()
        a.broker_nachricht(b"poti")                  # Impuls an der Wallbox ...
        w.worker = {"soll": 4000, "rev": 4}          # ... aber die App war gleichzeitig schneller
        a.abgleich()
        self.assertEqual(w.posts, [])                # rev geaendert: erst der Worker-Wunsch
        self.assertEqual(w.publiziert, ["4000"])

    def test_409_verwirft_den_alten_stand_des_brokers(self):
        w = Welt(soll=2500, rev=3)
        a = w.abgleich()
        a.broker_nachricht(b"2500")
        a.abgleich()
        a.broker_nachricht(b"poti")
        w.post_status = 409                          # Worker hat inzwischen einen neueren Stand
        a.abgleich()
        self.assertEqual(w.publiziert, [])
        w.post_status = 200
        w.worker = {"soll": 4000, "rev": 4}
        a.abgleich()
        self.assertEqual(w.publiziert, ["4000"])

    def test_worker_nicht_erreichbar(self):
        w = Welt()
        a = w.abgleich()
        a.broker_nachricht(b"poti")
        w.fehler = urllib.error.URLError("kein Netz")
        self.assertFalse(a.abgleich())
        self.assertTrue(a.fehler)
        w.fehler = None
        self.assertTrue(a.abgleich())
        self.assertFalse(a.fehler)

    def test_unverstaendliche_antwort(self):
        w = Welt()
        a = w.abgleich()
        a.hole = None
        a._hole = lambda: {"unsinn": 1}
        self.assertFalse(a.abgleich())

    def test_ohne_broker_wird_nichts_abgeglichen(self):
        w = Welt(soll=3000, rev=2)
        a = w.abgleich()
        a.broker_bereit = lambda: False
        self.assertFalse(a.abgleich())
        self.assertEqual((w.posts, w.publiziert), ([], []))

    def test_post_fehler_wird_wiederholt(self):
        w = Welt(soll="poti", rev=0)
        a = w.abgleich()
        a.broker_nachricht(b"1000")
        w.post_status = 500
        a.abgleich()                                 # Start: Meldung scheitert
        w.post_status = 200
        a.abgleich()                                 # gleicher rev, Broker != Worker: wiederholt
        self.assertEqual(w.worker["soll"], 1000)


class IstTest(unittest.TestCase):
    def neu(self):
        w = Welt()
        a = w.abgleich()
        return w, a

    def setze(self, a, w_, quelle="app", poti=-120):
        a.ist_nachricht(hb.TOPIC_RESERVE_IST_W, str(w_).encode())
        a.ist_nachricht(hb.TOPIC_RESERVE_QUELLE, quelle.encode())
        a.ist_nachricht(hb.TOPIC_RESERVE_POTI, str(poti).encode())

    def test_ohne_werte_nichts(self):
        w, a = self.neu()
        self.assertFalse(a.ist_melden())
        a.ist_nachricht(hb.TOPIC_RESERVE_IST_W, b"3000")
        self.assertFalse(a.ist_melden())             # Quelle fehlt noch

    def test_erste_meldung_und_drosselung(self):
        w, a = self.neu()
        self.setze(a, 3000)
        self.assertTrue(a.ist_melden())
        self.assertEqual(w.posts[-1], {"ist": {"w": 3000.0, "quelle": "app", "poti_w": -120.0}})
        w.jetzt += 60
        self.assertFalse(a.ist_melden())             # unveraendert: nichts
        self.setze(a, 3040)
        w.jetzt += 60
        self.assertFalse(a.ist_melden())             # unter 100 W Aenderung
        self.setze(a, 3200)
        self.assertTrue(a.ist_melden())              # ueber 100 W und lange genug her
        self.setze(a, 4000)
        w.jetzt += 1
        self.assertFalse(a.ist_melden())             # zu frueh nach der letzten Meldung (Mindestabstand)
        w.jetzt += 20
        self.assertTrue(a.ist_melden())

    def test_quellenwechsel_wird_gemeldet(self):
        w, a = self.neu()
        self.setze(a, 3000)
        a.ist_melden()
        self.setze(a, 3000, quelle="poti")
        w.jetzt += 20
        self.assertTrue(a.ist_melden())

    def test_herzschlag(self):
        w, a = self.neu()
        self.setze(a, 3000)
        a.ist_melden()
        w.jetzt += hb.IST_HERZSCHLAG_S + 1
        self.assertTrue(a.ist_melden())

    def test_muell_wird_ignoriert(self):
        w, a = self.neu()
        a.ist_nachricht(hb.TOPIC_RESERVE_IST_W, b"abc")
        a.ist_nachricht(hb.TOPIC_RESERVE_IST_W, b"nan")
        a.ist_nachricht(hb.TOPIC_RESERVE_QUELLE, b"irgendwas")
        self.assertEqual(a.ist, {})


class VorrangWelt:
    """Gespielter Worker (nur der Teil "vorrang") und Broker."""

    def __init__(self, soll="boiler", rev=0):
        self.worker = {"soll": soll, "rev": rev}
        self.posts = []
        self.publiziert = []
        self.post_status = 200
        self.jetzt = 1000.0

    def antwort(self):
        return {"soll": "poti", "rev": 0, "vorrang": dict(self.worker)}

    def sende(self, body):
        self.posts.append(body)
        if self.post_status != 200:
            return self.post_status, {}
        if "vorrang" in body and body["vorrang"] != self.worker["soll"]:
            self.worker = {"soll": body["vorrang"], "rev": self.worker["rev"] + 1}
        return 200, self.antwort()

    def abgleich(self):
        return hb.VorrangAbgleich(self.sende, self.publiziert.append, jetzt=lambda: self.jetzt)


class VorrangTest(unittest.TestCase):
    def test_normalisieren(self):
        n = hb.vorrang_normalisieren
        self.assertEqual(n(b"auto"), "auto")
        self.assertEqual(n(" auto\n"), "auto")
        self.assertEqual(n(b"boiler"), "boiler")
        self.assertEqual(n(b""), "boiler")          # geloeschte retained Nachricht
        self.assertEqual(n(b"Auto"), "boiler")      # wie die Arduinos: nur genau "auto"
        self.assertEqual(n(b"\xff"), "boiler")

    def test_alter_worker_ohne_vorrang_tut_nichts(self):
        w = VorrangWelt()
        a = w.abgleich()
        self.assertFalse(a.abgleich({"soll": "poti", "rev": 3}))
        self.assertFalse(a.abgleich({"soll": "poti", "rev": 3, "vorrang": {"soll": "unsinn", "rev": 1}}))
        self.assertFalse(a.abgleich(None))
        self.assertEqual((w.posts, w.publiziert), ([], []))

    def test_start_topic_fehlt_und_worker_boiler_setzt_nichts(self):
        w = VorrangWelt("boiler", 4)
        a = w.abgleich()
        self.assertTrue(a.abgleich(w.antwort()))
        self.assertEqual((w.posts, w.publiziert), ([], []))

    def test_start_topic_fehlt_und_worker_auto_setzt_auto(self):
        w = VorrangWelt("auto", 4)
        a = w.abgleich()
        a.abgleich(w.antwort())
        self.assertEqual(w.publiziert, ["auto"])
        self.assertEqual(w.posts, [])

    def test_start_broker_gewinnt(self):
        w = VorrangWelt("boiler", 4)
        a = w.abgleich()
        a.broker_nachricht(b"auto")
        a.abgleich(w.antwort())
        self.assertEqual(w.posts, [{"vorrang": "auto", "vorrangBasisRev": 4}])
        self.assertEqual(w.publiziert, [])
        self.assertEqual((a.rev, a.worker_soll), (5, "auto"))
        a.abgleich(w.antwort())                      # danach Ruhe
        self.assertEqual(len(w.posts), 1)

    def test_wunsch_aus_der_app_geht_an_den_broker(self):
        w = VorrangWelt("boiler", 1)
        a = w.abgleich()
        a.broker_nachricht(b"boiler")
        a.abgleich(w.antwort())
        w.worker = {"soll": "auto", "rev": 2}        # App schaltet um
        a.abgleich(w.antwort())
        self.assertEqual(w.publiziert, ["auto"])
        a.broker_nachricht(b"auto")                  # Echo des Brokers
        a.abgleich(w.antwort())
        self.assertEqual((w.publiziert, w.posts), (["auto"], []))

    def test_pi_webseite_geht_an_den_worker(self):
        w = VorrangWelt("boiler", 1)
        a = w.abgleich()
        a.broker_nachricht(b"boiler")
        a.abgleich(w.antwort())
        a.broker_nachricht(b"auto")                  # Schalter auf der Pi-Seite
        a.abgleich(w.antwort())
        self.assertEqual(w.posts, [{"vorrang": "auto", "vorrangBasisRev": 1}])
        self.assertEqual(w.worker["soll"], "auto")
        self.assertEqual(w.publiziert, [])

    def test_gleichzeitig_gewinnt_die_app(self):
        w = VorrangWelt("boiler", 1)
        a = w.abgleich()
        a.broker_nachricht(b"auto")
        a.abgleich(w.antwort())                      # Broker gewinnt beim Start -> Worker auto, rev 2
        a.broker_nachricht(b"boiler")                # Pi-Seite stellt zurueck ...
        w.worker = {"soll": "auto", "rev": 3}        # ... aber die App hat inzwischen neu gesetzt (rev anders)
        a.abgleich(w.antwort())
        self.assertEqual(w.publiziert, ["auto"])
        self.assertEqual(len(w.posts), 1)

    def test_409_und_fehler_aendern_den_stand_nicht(self):
        w = VorrangWelt("boiler", 1)
        a = w.abgleich()
        a.broker_nachricht(b"boiler")
        a.abgleich(w.antwort())
        a.broker_nachricht(b"auto")
        for status in (409, 500):
            w.post_status = status
            a.abgleich(w.antwort())
            self.assertEqual((a.rev, a.worker_soll), (1, "boiler"))
        w.post_status = 200                          # naechster Versuch klappt
        a.abgleich(w.antwort())
        self.assertEqual(a.worker_soll, "auto")

    def test_ist_meldung(self):
        w = VorrangWelt()
        a = w.abgleich()
        self.assertFalse(a.ist_melden())             # noch nichts bekannt
        a.ist_nachricht(hb.TOPIC_VORRANG_BOILER, b"auto")
        a.ist_nachricht(hb.TOPIC_VORRANG_WALLBOX, b"unsinn")
        self.assertTrue(a.ist_melden())
        self.assertEqual(w.posts[-1], {"vorrangIst": {"boiler": "auto"}})
        w.jetzt += hb.IST_MIN_ABSTAND_S + 1
        self.assertFalse(a.ist_melden())             # unveraendert
        a.ist_nachricht(hb.TOPIC_VORRANG_WALLBOX, b"auto")
        self.assertFalse(w.jetzt - 1000 < hb.IST_MIN_ABSTAND_S)
        self.assertTrue(a.ist_melden())
        self.assertEqual(w.posts[-1], {"vorrangIst": {"boiler": "auto", "wallbox": "auto"}})
        a.ist_nachricht(hb.TOPIC_VORRANG_WALLBOX, b"boiler")
        self.assertFalse(a.ist_melden())             # zu frueh nach der letzten Meldung
        w.jetzt += hb.IST_MIN_ABSTAND_S + 1
        self.assertTrue(a.ist_melden())
        w.jetzt += hb.IST_HERZSCHLAG_S + 1
        self.assertTrue(a.ist_melden())              # Herzschlag

    def test_reserve_abgleich_reicht_die_antwort_weiter(self):
        w = Welt("poti", 0)
        a = w.abgleich()
        a.abgleich()
        self.assertEqual(a.antwort, {"soll": "poti", "rev": 0})


class LadezielWelt:
    """Gespielter Worker (nur der Teil "ladeziel") und Broker."""

    def __init__(self, soll="aus", rev=0):
        self.worker = {"soll": soll, "rev": rev}
        self.posts = []
        self.publiziert = []
        self.post_status = 200
        self.jetzt = 1000.0

    def antwort(self):
        return {"soll": "poti", "rev": 0, "ladeziel": dict(self.worker)}

    def sende(self, body):
        self.posts.append(body)
        if self.post_status != 200:
            return self.post_status, {}
        if "ladeziel" in body and body["ladeziel"] != self.worker["soll"]:
            self.worker = {"soll": body["ladeziel"], "rev": self.worker["rev"] + 1}
        return 200, self.antwort()

    def abgleich(self):
        return hb.LadezielAbgleich(self.sende, self.publiziert.append, jetzt=lambda: self.jetzt)


class LadezielTest(unittest.TestCase):
    def test_normalisieren(self):
        n = hb.ladeziel_normalisieren
        for roh, soll in ((b"80", "80"), ("30", "30"), (100, "100"), (80.0, "80"), (" 50 ", "50"), (b"aus", "aus"),
                          (b"", "aus"), (b"29", "aus"), (b"101", "aus"), (b"80.5", "aus"), (80.5, "aus"), (b"-80", "aus"),
                          (b"\xff", "aus"), (True, "aus"), (None, "aus"), (b"0080", "aus")):
            self.assertEqual(n(roh), soll, roh)

    def test_alter_worker_ohne_ladeziel_tut_nichts(self):
        w = LadezielWelt()
        a = w.abgleich()
        a.broker_nachricht(b"80")
        self.assertFalse(a.abgleich({"soll": "poti", "rev": 3}))
        self.assertFalse(a.abgleich({"ladeziel": {"soll": 250, "rev": 1}}))   # ungueltiger Wert im Worker
        self.assertEqual((w.posts, w.publiziert), ([], []))

    def test_start_topic_fehlt(self):
        w = LadezielWelt("aus", 0)
        a = w.abgleich()
        self.assertTrue(a.abgleich(w.antwort()))
        self.assertEqual((w.posts, w.publiziert), ([], []))
        w2 = LadezielWelt(70, 4)
        a2 = w2.abgleich()
        a2.abgleich(w2.antwort())
        self.assertEqual((w2.posts, w2.publiziert), ([], ["70"]))

    def test_start_broker_gewinnt(self):
        w = LadezielWelt("aus", 5)
        a = w.abgleich()
        a.broker_nachricht(b"80")
        a.abgleich(w.antwort())
        self.assertEqual(w.posts, [{"ladeziel": 80, "ladezielBasisRev": 5}])
        self.assertEqual(w.publiziert, [])
        self.assertEqual((a.rev, a.worker_soll), (6, "80"))
        a.abgleich(w.antwort())
        self.assertEqual(len(w.posts), 1)

    def test_wunsch_aus_der_app_geht_an_den_broker(self):
        w = LadezielWelt(80, 1)
        a = w.abgleich()
        a.broker_nachricht(b"80")
        a.abgleich(w.antwort())
        w.worker = {"soll": 55, "rev": 2}
        a.abgleich(w.antwort())
        self.assertEqual(w.publiziert, ["55"])
        a.broker_nachricht(b"55")
        a.abgleich(w.antwort())
        w.worker = {"soll": "aus", "rev": 3}
        a.abgleich(w.antwort())
        self.assertEqual((w.publiziert, w.posts), (["55", "aus"], []))

    def test_pi_webseite_geht_an_den_worker(self):
        w = LadezielWelt(80, 1)
        a = w.abgleich()
        a.broker_nachricht(b"80")
        a.abgleich(w.antwort())
        a.broker_nachricht(b"aus")
        a.abgleich(w.antwort())
        self.assertEqual(w.posts, [{"ladeziel": "aus", "ladezielBasisRev": 1}])
        self.assertEqual((w.worker["soll"], w.publiziert), ("aus", []))

    def test_gleichzeitig_gewinnt_die_app_und_409(self):
        w = LadezielWelt(80, 1)
        a = w.abgleich()
        a.broker_nachricht(b"80")
        a.abgleich(w.antwort())
        a.broker_nachricht(b"60")                    # Pi-Seite ...
        w.worker = {"soll": 100, "rev": 2}           # ... und gleichzeitig die App
        a.abgleich(w.antwort())
        self.assertEqual((w.publiziert, w.posts), (["100"], []))
        a.broker_nachricht(b"100")
        a.abgleich(w.antwort())
        a.broker_nachricht(b"40")
        w.post_status = 409
        a.abgleich(w.antwort())
        self.assertEqual((a.rev, a.worker_soll), (2, "100"))

    def test_ist_meldung(self):
        w = LadezielWelt(80, 1)
        a = w.abgleich()
        self.assertFalse(a.ist_melden())
        a.ist_nachricht(hb.TOPIC_LADEZIEL_IST, b"80")
        self.assertFalse(a.ist_melden())             # Status fehlt noch
        a.ist_nachricht(hb.TOPIC_LADEZIEL_STATUS, b"offen")
        self.assertTrue(a.ist_melden())
        self.assertEqual(w.posts, [{"ladezielIst": {"ziel": 80, "status": "offen"}}])
        w.jetzt += hb.IST_MIN_ABSTAND_S + 1
        self.assertFalse(a.ist_melden())             # unveraendert
        a.ist_nachricht(hb.TOPIC_LADEZIEL_STATUS, b"quatsch")
        a.ist_nachricht(hb.TOPIC_LADEZIEL_IST, b"250")
        self.assertFalse(a.ist_melden())
        a.ist_nachricht(hb.TOPIC_LADEZIEL_STATUS, b"erreicht")
        self.assertTrue(a.ist_melden())
        a.ist_nachricht(hb.TOPIC_LADEZIEL_IST, b"aus")
        a.ist_nachricht(hb.TOPIC_LADEZIEL_STATUS, b"aus")
        w.jetzt += hb.IST_MIN_ABSTAND_S + 1
        self.assertTrue(a.ist_melden())
        self.assertEqual(w.posts[-1], {"ladezielIst": {"ziel": "aus", "status": "aus"}})
        w.jetzt += hb.IST_HERZSCHLAG_S + 1
        self.assertTrue(a.ist_melden())              # Herzschlag


if __name__ == "__main__":
    unittest.main()
