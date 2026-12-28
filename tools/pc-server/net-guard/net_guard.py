#!/usr/bin/env python3
"""Proteção da internet de casa contra excesso de conexões de torrent.

O servidor do Stremio roda sem limite de conexões. Se a internet falhar por uns 20 s com torrent rodando, este
serviço segura as conexões novas do torrent até a internet voltar e desce um degrau:
  0 sem limite | 1: 55 por torrent | 2: 24 | 3: 24 + filtro | 4: 8 + filtro
Se a internet não voltar em 4 min mesmo com o torrent parado, a causa era outra e o degrau volta ao que era.
Depois de 24 h sem queda sobe um degrau. Registro: guarda.log. Estado: guarda.json (os dois na pasta deste script).
Para fixar um degrau à mão: pare o serviço, edite "level" no guarda.json e inicie de novo.
"""
import json, os, socket, subprocess, sys, threading, time, urllib.request

LEVELS = [("sem limite", 100000, False), ("55 por torrent", 55, False), ("24 por torrent", 24, False),
          ("24 por torrent + filtro", 24, True), ("8 por torrent + filtro", 8, True)]
E = os.environ.get
API = "http://127.0.0.1:11470"
DIR = os.path.dirname(os.path.abspath(__file__))
STATE, LOG = os.path.join(DIR, "guarda.json"), os.path.join(DIR, "guarda.log")
MODEM = E("GUARD_MODEM", "")  # opcional: IP do modem, quando há um roteador próprio atrás dele
TARGETS = [("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443)]
STEP, DOWN_S, OTHER_S, UP_S = 3, float(E("GUARD_DOWN", 20)), float(E("GUARD_OTHER", 240)), float(E("GUARD_UP", 86400))


def log(*a):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(map(str, a))
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def http(path, data=None, t=4):
    d = None if data is None else json.dumps(data).encode()
    return urllib.request.urlopen(urllib.request.Request(API + path, data=d, headers={"Content-Type": "application/json"}), timeout=t).read()


def engines():
    """Torrents abertos, ou None se o servidor não responde."""
    try:
        return [v for v in json.loads(http("/stats.json")).values() if isinstance(v, dict)]
    except Exception:
        return None


def connects(a):
    try:
        socket.create_connection(a, 3).close()
        return True
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def online():
    """A internet responde? Falha só quando pelo menos 2 dos 3 endereços falham."""
    r = []
    th = [threading.Thread(target=lambda a=a: r.append(connects(a)), daemon=True) for a in TARGETS]
    [x.start() for x in th]
    [x.join(4) for x in th]
    return sum(r) >= 2


def ping(ip):
    return subprocess.run(["ping", "-c1", "-W1", ip], capture_output=True).returncode == 0


def router():
    out = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True).stdout.split()
    return out[out.index("via") + 1] if "via" in out else ""


def filt(mode):
    """on = 8 conexões novas/s; off = sem filtro; block = nenhuma conexão nova."""
    rc = subprocess.run(["sudo", "-n", "/usr/local/sbin/stremio-conn-limit", mode], capture_output=True, text=True)
    if rc.returncode:
        log("ERRO no filtro", mode, rc.stderr.strip()[:200])
    return rc.returncode == 0


def server_pid():
    return subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", "stremio-server"], capture_output=True, text=True).stdout.strip()


def load():
    try:
        s = json.load(open(STATE))
        return {"level": min(max(int(s["level"]), 0), len(LEVELS) - 1), "since": float(s["since"])}
    except Exception:
        return {"level": 0, "since": time.time()}


def save(s):
    with open(STATE + ".tmp", "w") as f:
        json.dump(s, f)
    os.replace(STATE + ".tmp", STATE)


def apply(level):
    name, n, flt = LEVELS[level]
    try:
        http("/settings", {"btMaxConnections": n})
    except Exception as e:
        log("servidor não aceitou o limite:", repr(e))
        return False
    return filt("on" if flt else "off")


def main():
    s, pid, bad, was = load(), None, None, 0
    log("início, degrau", s["level"], LEVELS[s["level"]][0])
    while True:
        t = time.time()
        now = server_pid()
        en = engines() if now not in ("", "0") else None
        if en is not None and now != pid:  # servidor (re)iniciado: o cgroup mudou, aplica de novo
            if apply(s["level"]):
                pid = now
                save(s)
                log("aplicado:", LEVELS[s["level"]][0])
        if en:
            was = t
        if online():
            bad = None
            if s["level"] and t - s["since"] > UP_S:
                s = {"level": s["level"] - 1, "since": t}
                save(s)
                log("sem quedas há tempo suficiente, sobe para:", LEVELS[s["level"]][0])
                apply(s["level"])
        else:
            bad = bad or t
            if t - bad >= DOWN_S and t - was < 60 and pid:
                outage(s, bad, en or [])
                bad = None
        time.sleep(max(0.5, STEP - (time.time() - t)))


def outage(s, since, en):
    old = s["level"]
    new = min(old + 1, len(LEVELS) - 1)
    ss = subprocess.run("ss -Htan state syn-sent | wc -l; ss -Htan state established | wc -l; cat /proc/sys/net/netfilter/nf_conntrack_count",
                        shell=True, capture_output=True, text=True).stdout.split()
    log("INTERNET CAIU desde", time.strftime("%H:%M:%S", time.localtime(since)), "| degrau:", LEVELS[old][0], "| torrents", len(en),
        "pessoas", sum(e.get("peers") or 0 for e in en), "tentativas", sum(e.get("connectionTries") or 0 for e in en),
        "| abrindo/abertas/tabela", "/".join(ss), *sum([["|", n, "ok" if ping(ip) else "FALHA"] for n, ip in (("roteador", router()), ("modem", MODEM)) if ip], []))
    filt("block")
    try:
        http("/settings", {"btMaxConnections": LEVELS[new][1]})
    except Exception as e:
        log("servidor não respondeu:", repr(e))
    t0, good, other = time.time(), 0, False
    while good < 2:
        time.sleep(STEP)
        good = good + 1 if online() else 0
        if not other and time.time() - t0 > OTHER_S:
            other = True
            log("continua sem internet com o torrent parado: a causa não parece ser o torrent")
    log("internet voltou, ficou fora por", round(time.time() - since), "s")
    s["level"], s["since"] = (old if other else new), time.time()
    save(s)
    apply(s["level"])
    log("agora:", LEVELS[s["level"]][0])


if __name__ == "__main__":
    if sys.argv[1:] == ["parado"]:  # ExecStopPost: sem a proteção rodando, vale a configuração segura
        ok = apply(3)
        log("proteção parada, limite seguro (24 + filtro)", "aplicado" if ok else "NÃO aplicado")
        sys.exit(0)
    main()
