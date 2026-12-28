"""Medição de velocidade do Kai Downloads, com um servidor do Stremio de mentira. Rodar: python tools/test/measure_test.py"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TMP = tempfile.mkdtemp()
os.environ.update(KAI_DL_DIR=TMP + "/v", KAI_DL_STATE=TMP + "/s/state.json")
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-server", "kai-downloads"))
import kai_downloads as K  # noqa: E402


def h(n):
    return f"{n:02x}" * 20


class Fake:
    """rate(hash, abertos) = bytes/s que chegam; disk = hashes já no disco."""

    def __init__(self, rate, disk=(), opened=(), slow=0, part=0):
        self.slow, self.part = slow, part  # segundos que /create leva; partes que existem no disco (0 = o arquivo todo)
        self.rate, self.disk, self.lock = rate, set(disk), threading.Lock()
        self.open = {x: time.monotonic() for x in opened}
        self.most, self.twice, self.removed, self.dead = 0, False, [], False
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def out(self, data, code=200):
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                if fake.dead:
                    return self.connection.close()
                time.sleep(fake.slow)
                fake.touch(self.path[1:41])
                self.out(b'{"guessedFileIdx": 3}')

            def do_GET(self):
                if fake.dead:
                    return self.connection.close()
                p = self.path
                if p == "/stats.json":
                    return self.out(json.dumps({x: {"peers": 1} for x in fake.open}).encode())
                if p == "/settings":
                    return self.out(b"{}")
                if p.startswith("/tracks/"):
                    return self.out(b'[{"type":"audio","lang":"POR"},{"type":"text"}]')
                k = p[1:41]
                if p.endswith("/remove"):
                    with fake.lock:
                        fake.open.pop(k, None)
                        fake.removed.append(k)
                    return self.out(b"{}")
                if p.endswith("/stats.json"):
                    at = fake.open.get(k)
                    if at is None:
                        return self.out(b"null")
                    got = 0 if at is None or k in fake.disk else int(fake.rate(k, len(fake.open)) * (time.monotonic() - at))
                    return self.out(json.dumps({"peers": 2 if got else 0, "downloaded": got}).encode())
                fake.touch(k)
                at = int(self.headers["Range"][6:].split("-")[0])
                if k in fake.disk and (not fake.part or at < fake.part * K.Measure.PART):
                    n = K.Measure.PART
                    self.send_response(206)
                    self.send_header("Content-Length", str(n))
                    self.end_headers()
                    return self.wfile.write(b"x" * n)
                time.sleep(5)  # ninguém envia: o pedido fica pendurado
                self.close_connection = True

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        K.CONFIG["stremio"] = f"http://127.0.0.1:{self.srv.server_port}"

    def touch(self, k):
        with self.lock:
            self.open.setdefault(k, time.monotonic())
            self.most = max(self.most, len(self.open))


def src(n, idx=0):
    return {"hash": h(n), "idx": idx, "season": None, "episode": None, "sources": ["tracker:udp://x/announce"]}


def wait(m, limit=40):
    t0 = time.monotonic()
    while not m.public()["finished"]:
        assert time.monotonic() - t0 < limit, "não terminou"
        time.sleep(0.1)
    return m.public()


class Tests(unittest.TestCase):
    def setUp(self):
        K.Measure.TIME = 4

    def test_speed_dead_cached(self):
        f = Fake(lambda k, n: 3e6 if k == h(1) else 0, disk=[h(3)])
        m = K.Measure([src(1), src(2), src(3), src(4, None)], 4).start()
        r = wait(m)["items"]
        self.assertTrue(2.5e6 < r[0]["speed"] < 3.5e6, r)
        self.assertEqual((r[0]["audio"], r[1]["speed"], r[1]["cached"], r[2]["cached"], r[3]["speed"]), (["por"], 0, False, True, 0))
        self.assertEqual((f.open, [x["state"] for x in r]), ({}, ["done"] * 4))

    def test_limit_and_same_torrent(self):
        f = Fake(lambda k, n: 3e6)
        r = wait(K.Measure([src(1, 0), src(1, 1), src(2), src(3), src(4)], 3).start())
        self.assertEqual((r["done"], r["total"], r["second"]), (5, 5, False))
        self.assertTrue(f.most <= 3)

    def test_crowd_gets_a_second_turn(self):
        # Na primeira vez, com todas juntas, a fonte 1 parece morta; na segunda ela anda. A 2 é morta mesmo.
        f = Fake(lambda k, n: 0 if k == h(2) or (k == h(1) and k not in f.removed) else 3e6)
        r = wait(K.Measure([src(n) for n in range(1, 15)], 1000).start())
        self.assertTrue(f.most == 14 and r["second"] and r["total"] == 2, r)
        self.assertTrue(r["items"][0]["speed"] > 2e6 and r["items"][1]["speed"] == 0 and f.open == {}, r)

    def test_stop_keeps_the_film_and_what_was_open_before(self):
        f = Fake(lambda k, n: 3e6, opened=[h(9)])
        m = K.Measure([src(1), src(2), src(9)], 3).start()
        time.sleep(1.5)
        m.keep = h(1)
        m.stop.set()
        self.assertTrue(all(x["speed"] is None for x in wait(m)["items"]))
        self.assertEqual(set(f.open), {h(1), h(9)})

    def test_new_one_replaces_the_old_one(self):
        f = Fake(lambda k, n: 3e6)
        a = K.Measure([src(1), src(2)], 2).start()
        time.sleep(1.5)
        r = wait(K.Measure([src(2), src(3)], 2).start(a))
        self.assertTrue(a.finished and all(x["speed"] > 2e6 for x in r["items"]) and f.open == {}, (r, f.open))

    def test_old_one_finished_long_ago_owns_nothing(self):
        f = Fake(lambda k, n: 3e6)
        a = K.Measure([src(1)], 1).start()
        wait(a)
        f.touch(h(1))  # alguém abriu a fonte para assistir
        wait(K.Measure([src(1)], 1).start(a))
        self.assertEqual(set(f.open), {h(1)})

    def test_film_chosen_after_stop(self):
        # Parou com o /create no ar, mediu de novo e escolheu a fonte: nenhuma das duas pode encerrar o filme.
        f = Fake(lambda k, n: 3e6, slow=2)
        a = K.Measure([src(1, None)], 1).start()
        time.sleep(0.5)
        a.halt(a.id, "")
        b = K.Measure([src(1, None)], 1).start(a)
        b.halt(b.id, h(1))
        wait(b)
        self.assertEqual((a.finished, b.old, set(f.open)), (True, None, {h(1)}))

    def test_server_down_says_nothing_about_the_sources(self):
        f = Fake(lambda k, n: 3e6)
        f.dead = True
        m = K.Measure([src(n, None) for n in range(1, 6)], 2)
        self.assertIsNone(m.one(src(1, None)))
        self.assertTrue(m.gone)
        f.dead, m.gone = False, False  # voltou logo: só o pedido foi cortado
        m.alive = lambda: True
        f.dead = True
        self.assertIsNone(m.one(src(1, None)))
        self.assertFalse(m.gone)

    def test_only_the_beginning_on_disk(self):
        K.Measure.TIME = 7
        Fake(lambda k, n: 0, disk=[h(1), h(2)], part=3)
        r = wait(K.Measure([src(1)], 1).start())["items"][0]
        self.assertEqual((r["cached"], r["speed"]), (False, 0))

    def test_stop_before_the_second_turn(self):
        Fake(lambda k, n: 2e5 if k == h(1) else 3e6)
        m = K.Measure([src(n) for n in range(1, 13)], 1000).start()
        while not m.public()["second"]:
            time.sleep(0.1)
        self.assertIsNone(m.public()["items"][0]["speed"])
        m.stop.set()
        self.assertEqual([x["state"] for x in wait(m)["items"]].count("none"), 1)

    def test_a_few_quick_failures_do_not_fool_the_time(self):
        m = K.Measure([src(n) for n in range(1, 101)], 10)
        m.TIME, m.done, m.spent = 18, 10, 1.0
        for x in m.items[:10]:
            x["state"] = "done"
        self.assertGreater(m.public()["secs"], 60)  # faltam 90, de 10 em 10

    def test_opened_by_somebody_else_in_the_middle(self):
        f = Fake(lambda k, n: 3e6)
        m = K.Measure([src(1), src(2)], 1).start()
        time.sleep(1)
        f.touch(h(2))
        wait(m)
        self.assertEqual(set(f.open), {h(2)})

    def test_quick_restart_is_not_a_result(self):
        f = Fake(lambda k, n: 3e6)
        m = K.Measure([src(1)], 1).start()
        time.sleep(2.5)
        f.open[h(1)] = time.monotonic()
        self.assertEqual([(x["state"], x["speed"]) for x in wait(m)["items"]], [("none", None)])

    def test_time_when_one_waits_for_a_place(self):
        m = K.Measure([src(n) for n in range(1, 12)], 10)
        m.TIME = 18
        for x in m.items[:10]:
            x["state"] = "run"
            m.active[x["src"]["hash"]] = time.monotonic() - 18
        self.assertGreaterEqual(m.public()["secs"], 23)

    def test_nobody_asks_and_pc_gone(self):
        f = Fake(lambda k, n: 3e6)
        K.Measure.SILENT = 1
        try:
            m = K.Measure([src(1)], 1).start()
            time.sleep(3)
            self.assertTrue(m.finished and f.open == {})
        finally:
            K.Measure.SILENT = 15
        f = Fake(lambda k, n: 3e6)
        m = K.Measure([src(1), src(2)], 1).start()
        time.sleep(0.5)
        f.dead = True
        r = wait(m)
        self.assertTrue(r["gone"] and all(x["speed"] is None for x in r["items"]), r)

    def test_http(self):
        Fake(lambda k, n: 3e6)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), K.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        u = f"http://127.0.0.1:{srv.server_port}"
        r = K.http_json(u + "/measure", {"sources": [{"hash": h(1).upper(), "idx": 0, "sources": ["tracker:udp://x", "file:///etc"]}], "parallel": 10})
        self.assertEqual((r["total"], K.measuring[0].items[0]["src"]["sources"]), (1, ["tracker:udp://x"]))
        self.assertEqual(K.http_json(u + "/measure.json?id=" + r["id"])["finished"], False)
        K.http_json(u + "/measure/stop", {"id": r["id"], "keep": ""})
        time.sleep(1.5)
        self.assertTrue(K.http_json(u + "/measure.json?id=" + r["id"])["finished"])
        for path, data in (("/measure", {"sources": [{"hash": "../x"}]}), ("/measure", {}), ("/measure.json?id=x", None)):
            with self.assertRaises(K.urllib.error.HTTPError) as e:
                K.http_json(u + path, data)
            self.assertIn(e.exception.code, (400, 404))


if __name__ == "__main__":
    unittest.main(verbosity=1)
