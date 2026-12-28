#!/usr/bin/env python3
"""Kai Downloads: baixa filmes/episódios no PC para assistir depois na TV (Stremio Kai Timeworn).

A TV manda o pedido (o que baixar, preferências de áudio/qualidade e os addons de fontes da conta). O PC:
  1. busca as fontes nos addons e ordena pelas preferências (qualidade, idioma estimado, seeds, tamanho);
  2. testa as melhores, uma por vez, pelo servidor do Stremio: lê o áudio real do arquivo (ffprobe) e mede
     a velocidade; escolhe a mais próxima do pedido;
  3. baixa o arquivo inteiro para uma pasta própria (fora do cache do Stremio, que apaga sozinho);
     se a fonte travar, passa para a próxima;
  4. pede a legenda pt-BR ao serviço de legendas (Legendas PT-BR IA), que já prepara a tradução se precisar.
A TV assiste direto do disco (GET /files/<id>, com suporte a Range). Um download por vez, para não lotar a
tabela de conexões do roteador/operadora.

Só biblioteca padrão.
"""
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WINDOWS = os.name == "nt"
MAC = sys.platform == "darwin"


def videos_dir():
    """Pasta de vídeos do sistema: ~/Movies no Mac, ~/Videos no Windows; no Linux pelo xdg-user-dir (~/Vídeos...)."""
    if MAC:
        return os.path.expanduser("~/Movies")
    if WINDOWS:
        return os.path.join(os.environ.get("USERPROFILE") or os.path.expanduser("~"), "Videos")
    try:
        d = subprocess.run(["xdg-user-dir", "VIDEOS"], capture_output=True, text=True, timeout=5).stdout.strip()
        if d and d != os.path.expanduser("~"):
            return d
    except (OSError, subprocess.SubprocessError):
        pass
    return os.path.expanduser("~/Videos")


CONFIG = {
    "port": int(os.environ.get("KAI_DL_PORT", "11481")),
    "dir": os.path.expanduser(os.environ.get("KAI_DL_DIR", os.path.join(videos_dir(), "Kai"))),
    "state": os.path.expanduser(os.environ.get("KAI_DL_STATE", "~/.local/share/kai-downloads/state.json")),
    "limit": int(float(os.environ.get("KAI_DL_LIMIT_GB", "200")) * 1024 ** 3),
    "stremio": os.environ.get("KAI_DL_STREMIO", "http://127.0.0.1:11470"),
    "subtitles": os.environ.get("KAI_DL_SUBTITLES", "http://127.0.0.1:11480"),
    # Addon pela internet (nginx do Oracle, caminho secreto -> este serviço com X-Kai-Public: 1). Em casa o addon
    # devolve o endereço da rede local (o vídeo não sai de casa); fora, links assinados que expiram.
    "public_base": os.environ.get("KAI_DL_PUBLIC_BASE", "").rstrip("/"),
    # Vazio = descobre sozinho o IP do PC na rede de casa (ver lan_base()).
    "lan_base": os.environ.get("KAI_DL_LAN_BASE", "").rstrip("/"),
    "sign_key": os.environ.get("KAI_DL_SIGN_KEY", ""),
    "link_ttl": int(os.environ.get("KAI_DL_LINK_TTL", str(8 * 3600))),
    # Cada teste abre um torrent novo e conecta em dezenas de peers desconhecidos (mais DHT/trackers UDP).
    # Testar 59 fontes em sequência lotou a tabela de conexões do roteador (Deco) e derrubou a internet do PC.
    "test_count": 15,       # no máximo quantas fontes testar no total (as melhores do ranking primeiro)
    "test_enough": 3,       # para antes se já achou tantas fontes boas (áudio desejado e velocidade ok)
    "test_good_bps": 250_000,  # "velocidade ok" no teste: 2 Mbps
    "test_peers": 20,       # máximo de peers por torrent durante o teste (o download usa o padrão do servidor)
    "test_gap": 20,         # pausa entre um teste e outro, para o roteador liberar as conexões do anterior
    "test_seconds": 25,     # tempo de teste por fonte
    "stall_seconds": 900,   # sem nenhum byte por esse tempo: troca de fonte
}
VERSION = "1.25.0"
UA = "Mozilla/5.0 (kai-downloads)"
DEFAULT_TRACKERS = [
    "tracker:udp://tracker.opentrackr.org:1337/announce",
    "tracker:udp://open.stealth.si:80/announce",
    "tracker:udp://tracker.torrent.eu.org:451/announce",
    "tracker:udp://explodie.org:6969/announce",
    "tracker:udp://tracker.qu.ax:6969/announce",
]
os.makedirs(CONFIG["dir"], exist_ok=True)
os.makedirs(os.path.dirname(CONFIG["state"]), exist_ok=True)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http_json(url, data=None, timeout=30):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={"User-Agent": UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw.strip() else None


# ---------- Estado ----------
lock = threading.RLock()
state = {"items": []}
wake = threading.Event()


def load_state():
    global state
    try:
        with open(CONFIG["state"], encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {"items": []}
    for it in state["items"]:
        if it["status"] in ("searching", "testing", "downloading"):
            it["status"] = "queued"  # retoma depois de reiniciar


def save_state():
    with lock:
        tmp = CONFIG["state"] + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CONFIG["state"])


def defaults():
    """Addons e preferências do último pedido da TV, para pedidos feitos pela página (fora de casa)."""
    with lock:
        d = dict(state.get("defaults") or {})
        if not d.get("addons"):
            last = max((x for x in state["items"] if x.get("addons")), key=lambda x: x.get("created") or 0, default=None)
            if last:
                d = {"addons": last["addons"], "prefs": last.get("prefs") or {}}
    return d


# ---------- Conta Stremio (para a página saber os addons sem depender da TV) ----------
# Guarda só a chave de sessão (authKey), nunca a senha; arquivo legível só pelo usuário.
ACCOUNT_FILE = os.path.join(os.path.dirname(CONFIG["state"]), "account.json")
STREMIO_API = "https://api.strem.io/api/"
_addons_cache = {"at": 0, "list": None}


def account():
    try:
        with open(ACCOUNT_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def account_login(email, password):
    r = http_json(STREMIO_API + "login", {"type": "Login", "email": email, "password": password, "facebook": False}, timeout=20) or {}
    if r.get("error") or not (r.get("result") or {}).get("authKey"):
        raise ValueError((r.get("error") or {}).get("message") or "Login recusado")
    fd = os.open(ACCOUNT_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"authKey": r["result"]["authKey"], "email": email}, f)
    _addons_cache.update(at=0, list=None)


def account_addons():
    """[{transportUrl, manifest}] da conta (cache de 30 min). [] sem login."""
    acc = account()
    if not acc.get("authKey"):
        return []
    if _addons_cache["list"] is not None and time.time() - _addons_cache["at"] < 1800:
        return _addons_cache["list"]
    try:
        r = http_json(STREMIO_API + "addonCollectionGet", {"type": "AddonCollectionGet", "authKey": acc["authKey"], "update": True}, timeout=20) or {}
        lst = [a for a in (r.get("result") or {}).get("addons") or [] if a.get("transportUrl")]
        _addons_cache.update(at=time.time(), list=lst)
        return lst
    except Exception as e:  # noqa: BLE001
        log("addons da conta falharam:", e)
        return _addons_cache["list"] or []


def has_resource(manifest, name):
    return any((r if isinstance(r, str) else (r or {}).get("name")) == name for r in (manifest or {}).get("resources") or [])


# ---------- Addon pela internet: casa x fora, links assinados ----------
_home_ip = {"ip": None, "at": 0}


def home_ip(force=False):
    """IP público da casa (o mesmo que o PC usa para sair na internet); cache de 10 min."""
    if force or not _home_ip["ip"] or time.time() - _home_ip["at"] > 600:
        try:
            req = urllib.request.Request("https://api.ipify.org", headers={"User-Agent": UA})
            _home_ip.update(ip=urllib.request.urlopen(req, timeout=5).read().decode().strip(), at=time.time())
        except Exception as e:  # noqa: BLE001
            log("IP público da casa: falhou", e)
    return _home_ip["ip"]


def local_ip():
    """IP deste PC na rede de casa: a interface que o sistema usaria para sair (UDP, sem enviar nada)."""
    sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sk.connect(("10.255.255.255", 1))
        return sk.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sk.close()


def lan_base():
    return CONFIG["lan_base"] or f"http://{local_ip()}:{CONFIG['port']}"


def client_is_home(client):
    if not client:
        return False
    if client == home_ip():
        return True
    # IP da casa pode ter mudado (operadora): confere de novo, no máximo uma vez por minuto.
    if time.time() - _home_ip["at"] > 60:
        return client == home_ip(force=True)
    return False


def sign(key, exp):
    return hmac.new(CONFIG["sign_key"].encode(), f"{key}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def signed_query(key):
    exp = int(time.time()) + CONFIG["link_ttl"]
    return f"?exp={exp}&sig={sign(key, exp)}"


def check_signed(key, query):
    q = urllib.parse.parse_qs(query)
    try:
        exp = int((q.get("exp") or ["0"])[0])
    except ValueError:
        return False
    sig = (q.get("sig") or [""])[0]
    return bool(CONFIG["sign_key"]) and exp > time.time() and hmac.compare_digest(sig, sign(key, exp))


# ---------- Liga/desliga automático ----------
# Quem ligou o PC automaticamente (página do HA ou TV) chama POST /wake logo depois do boot. Nesse caso,
# terminados os downloads e sem ninguém usando (TV tocando pelo servidor do Stremio, jogo pelo Sunshine,
# player da página, IA de legendas), o PC desliga sozinho depois de IDLE_OFF segundos. Ligado na mão: nunca.
IDLE_OFF = int(os.environ.get("KAI_DL_IDLE_OFF", "1800"))
active_streams = [0]
page_seen = [0.0]  # última vez que a página estava aberta e visível em algum aparelho
_track_cache = {}  # (arquivo, tamanho, faixa) -> legenda ASS extraída


def uptime():
    """Segundos desde que o PC ligou (1e9 se não der para saber)."""
    try:
        if WINDOWS:
            import ctypes
            f = ctypes.windll.kernel32.GetTickCount64
            f.restype = ctypes.c_uint64
            return f() / 1000.0
        if MAC:
            out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5).stdout
            return time.time() - int(re.search(r"sec = (\d+)", out).group(1))
        return float(open("/proc/uptime").read().split()[0])
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return 1e9


def power_off():
    if WINDOWS:
        cmd = ["shutdown", "/s", "/t", "60", "/c", "Kai Downloads: ligado à distância e sem uso"]
    elif MAC:
        cmd = ["sudo", "-n", "/sbin/shutdown", "-h", "now"]  # regra sem senha no sudoers (install-mac)
    else:
        cmd = ["sudo", "-n", "/usr/bin/systemctl", "poweroff"]  # regra sem senha no sudoers (install.sh)
    try:
        subprocess.run(cmd, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        log("não consegui desligar o PC:", e)


def boot_id():
    """Muda a cada vez que o PC liga (para saber se foi ligado à distância NESTE boot)."""
    if not WINDOWS and not MAC:
        try:
            return open("/proc/sys/kernel/random/boot_id").read().strip()
        except OSError:
            return ""
    u = uptime()
    return "" if u >= 1e9 else "boot-%d" % round((time.time() - u) / 60)


INPUT_IDLE = int(os.environ.get("KAI_DL_INPUT_IDLE", "600"))  # teclado/mouse usados há menos que isso = em uso
BUSY_LOAD = float(os.environ.get("KAI_DL_BUSY_LOAD", "2"))  # carga média (1 min) que conta como "em uso"


def desktop_in_use():
    """Alguém usando o próprio PC (Linux/GNOME): teclado ou mouse recentes, ou um app segurando a tela acesa
    (o Firefox faz isso enquanto toca vídeo). Vale também para controle pelo Sunshine (entrada virtual)."""
    if WINDOWS or MAC:
        return None
    env = dict(os.environ)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus")

    def call(dest, obj, method, *args):
        r = subprocess.run(["gdbus", "call", "--session", "--dest", dest, "--object-path", obj, "--method", method, *args],
                           capture_output=True, text=True, timeout=10, env=env)
        return r.stdout if r.returncode == 0 else ""
    try:
        m = re.search(r"uint64 (\d+)", call("org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core",
                                            "org.gnome.Mutter.IdleMonitor.GetIdletime"))
        if m and int(m.group(1)) < INPUT_IDLE * 1000:
            return "uso no PC (teclado/mouse)"
        if "true" in call("org.gnome.SessionManager", "/org/gnome/SessionManager",
                          "org.gnome.SessionManager.IsInhibited", "8"):
            return "uso no PC (vídeo ou app mantendo a tela acesa)"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def busy_reason():
    import subprocess
    with lock:
        if any(x["status"] in ("queued", "searching", "testing", "downloading") for x in state["items"]):
            return "downloads"
    if active_streams[0] > 0:
        return "player da página"
    if measuring[0] and not measuring[0].finished:
        return "medindo velocidade"
    if time.time() - page_seen[0] < 120:
        return "página aberta"  # alguém mexendo na página (ela só avisa quando está visível na tela)
    local = desktop_in_use()
    if local:
        return local
    # Trabalho pesado rodando sem ninguém olhando (IA gerando imagens, compilação, testes de hardware):
    # carga média de 1 min acima de BUSY_LOAD, ou a GPU NVIDIA trabalhando.
    try:
        if not WINDOWS and os.getloadavg()[0] >= BUSY_LOAD:
            return f"processador ocupado (carga {os.getloadavg()[0]:.1f})"
    except OSError:
        pass
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and max(int(x) for x in r.stdout.split()) >= 30:
            return "GPU ocupada"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    if tv_queue or tv_busy[0]:
        return "áudio para a TV"
    try:
        out = subprocess.run(["ss", "-tnH", "state", "established", "( sport = :11470 or sport = :47984 or sport = :47989 or sport = :48010 )"],
                             capture_output=True, text=True, timeout=10).stdout
        for line in out.splitlines():
            parts = line.split()
            peer = parts[-1] if parts else ""
            if not re.search(r"(^|\[|:)(127\.0\.0\.1|::1)\]?:", peer):
                return "conexão " + parts[-2].rsplit(":", 1)[-1] if len(parts) >= 2 else "conexão"
    except Exception:  # noqa: BLE001
        pass
    try:
        if (http_json("http://127.0.0.1:11434/api/ps", timeout=5) or {}).get("models"):
            return "IA de legendas"
    except Exception:  # noqa: BLE001
        pass
    return None


def power_worker():
    import subprocess
    idle_since = None
    last_why = ""
    while True:
        time.sleep(60)
        ap = state.get("auto_power") or {}
        if not ap or ap.get("boot") != boot_id():
            idle_since = None
            continue
        why = busy_reason()
        if (why or "") != last_why:  # registra só as mudanças, para entender um desligamento depois
            log("desligamento automático:", f"em uso ({why})" if why else f"sem uso, desliga em {IDLE_OFF // 60} min")
            last_why = why or ""
        if why:
            idle_since = None
            continue
        idle_since = idle_since or time.time()
        if time.time() - idle_since >= IDLE_OFF:
            log(f"ligado automaticamente e sem uso há {IDLE_OFF // 60} min: desligando o PC")
            with lock:
                state.pop("auto_power", None)
            save_state()
            power_off()
            return


def find(key):
    with lock:
        return next((x for x in state["items"] if x["key"] == key), None)


def used_bytes():
    total = 0
    for it in state["items"]:
        p = it.get("file")
        if p and os.path.exists(p):
            total += os.stat(p).st_blocks * 512
    return total


def disk_info():
    used = used_bytes()
    free_disk = shutil.disk_usage(CONFIG["dir"]).free
    return {"used": used, "limit": CONFIG["limit"], "free": max(0, min(CONFIG["limit"] - used, free_disk))}


# ---------- Fontes ----------
def parse_seeds(t):
    m = re.search(r"👤\s*(\d+)", t)
    return int(m.group(1)) if m else -1


def parse_size(t):
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(GB|MB)\b", t, re.I)
    if not m:
        return 0
    v = float(m.group(1).replace(",", "."))
    return int(v * (1024 ** 3 if m.group(2).upper() == "GB" else 1024 ** 2))


def parse_quality(t):
    if re.search(r"2160p|\b4k\b|uhd", t, re.I):
        return 2160
    for q in (1080, 720, 480):
        if f"{q}p" in t.lower():
            return q
    return 0


def audio_guess(t):
    """Estimativa pelo título: {'pt','en','other'}. Muitas bandeiras = legendas (não áudio)."""
    flags = re.findall(r"[\U0001F1E6-\U0001F1FF]{2}", t)
    subs = len(flags) >= 3
    out = set()
    br = re.search(r"starck|bludv|lapumia|comando|makingoff|torrent ?dos ?filmes|vaca ?torrent", t, re.I)
    if (not subs and re.search(r"🇧🇷|🇵🇹", t)) or re.search(r"dublad|nacional|pt-?br|portugu", t, re.I) or br \
            or (re.search(r"\bdual\b", t, re.I) and re.search(r"[ãõçâêô]", t)):
        out.add("pt")
    cyr = re.search(r"[Ѐ-ӿ]", t)
    if not subs and re.search(r"🇬🇧|🇺🇸", t) and not (cyr and not re.search(r"original|оригинал|\beng\b", t, re.I)):
        out.add("en")
    if (not flags or subs) and not cyr and "pt" not in out and not re.search(r"multi", t, re.I):
        out.add("en")
    if cyr or (not subs and any(f not in ("🇧🇷", "🇵🇹", "🇬🇧", "🇺🇸") for f in flags)):
        out.add("other")
    # "Dual"/"Dual Áudio" com português = dublagem + áudio original (na prática, quase sempre inglês).
    if "pt" in out and re.search(r"\bdual\b", t, re.I) and not cyr:
        out.add("en")
    return out


def fetch_streams(item):
    streams = []
    for base in item.get("addons") or []:
        base = re.sub(r"/manifest\.json.*$", "", base)
        try:
            data = http_json(f"{base}/stream/{item['type']}/{urllib.parse.quote(item['videoId'])}.json", timeout=40)
            streams += [s for s in (data or {}).get("streams", []) if s.get("infoHash") or str(s.get("url", "")).startswith("magnet:")]
        except Exception as e:  # noqa: BLE001
            log("addon falhou:", base[:50], e)
    return streams


def stream_hash(s):
    if s.get("infoHash"):
        return s["infoHash"].lower()
    m = re.search(r"btih:([a-fA-F0-9]{40})", s.get("url", ""))
    return m.group(1).lower() if m else ""


def rank(item, streams):
    prefs = item.get("prefs") or {}
    best = str(prefs.get("quality")) == "best"
    want_q = 0 if best else int(prefs.get("quality") or 1080)
    max_size = float(prefs.get("maxGB") or 0) * 1024 ** 3
    want_audio = prefs.get("audio", "pt")
    out = []
    for s in streams:
        text = (s.get("name", "") + " " + s.get("title", "")).replace("\n", " ")
        seeds, size, q = parse_seeds(text), parse_size(text), parse_quality(text)
        if seeds == 0 or (max_size and size and size > max_size):
            continue
        aud = audio_guess(text)
        a_score = {"pt": 3 if "pt" in aud else 1 if "en" in aud else 0,
                   "en": 3 if "en" in aud else 1 if "pt" in aud else 0,
                   "dual": 3 if {"pt", "en"} <= aud else 1 if aud & {"pt", "en"} else 0}.get(want_audio, 1)
        if best:  # "Melhor disponível": quanto maior a qualidade, melhor
            q_score = {2160: 3, 1080: 2.5, 720: 2, 480: 1}.get(q, 1.5)
        else:
            q_score = 3 if q == want_q else 2 if (q and q < want_q) else 1 if q else 1.5
        score = a_score * 10 + q_score * 3 + min(max(seeds, 0), 500) / 100
        out.append({"stream": s, "hash": stream_hash(s), "text": text, "seeds": seeds, "size": size,
                    "quality": q, "audio_guess": sorted(aud), "score": score})
    out = [x for x in out if x["hash"]]
    out.sort(key=lambda x: -x["score"])
    return out


# ---------- Servidor do Stremio ----------
def source_url(c, item):
    s = c["stream"]
    srcs = s.get("sources") or []
    if not srcs and s.get("url", "").startswith("magnet:"):
        srcs = ["tracker:" + urllib.parse.unquote(x) for x in re.findall(r"[?&]tr=([^&]+)", s["url"])]
    srcs = [x if re.match(r"^(tracker|dht):", x) else "tracker:" + x for x in srcs]
    trk = [x for x in srcs if x.startswith("tracker:")]
    if len(trk) < 3:
        trk = ["dht:" + c["hash"]] + srcs + DEFAULT_TRACKERS
    idx = s.get("fileIdx")
    if idx is None:
        peers = CONFIG["test_peers"]
        body = {"torrent": {"infoHash": c["hash"]}, "peerSearch": {"sources": trk, "min": min(15, peers), "max": peers},
                "guessFileIdx": {}}
        if item.get("season") is not None:
            body["guessFileIdx"] = {"season": item["season"], "episode": item["episode"]}
        r = http_json(f"{CONFIG['stremio']}/{c['hash']}/create", body, timeout=45)
        idx = (r or {}).get("guessedFileIdx", 0) or 0
    q = "&".join("tr=" + urllib.parse.quote(x, safe="") for x in trk)
    return f"{CONFIG['stremio']}/{c['hash']}/{idx}?{q}", idx


def stats(h):
    try:
        return http_json(f"{CONFIG['stremio']}/{h}/stats.json", timeout=8) or {}
    except Exception:  # noqa: BLE001
        return {}


def remove_engine(h):
    try:
        urllib.request.urlopen(f"{CONFIG['stremio']}/{h}/remove", timeout=8).read()
    except Exception:  # noqa: BLE001
        pass


def real_tracks(url):
    """Faixas do arquivo (ffprobe no servidor): idiomas de áudio e de legenda embutida."""
    try:
        u = urllib.parse.quote(url.split("?")[0], safe="")
        tracks = http_json(f"{CONFIG['stremio']}/tracks/{u}", timeout=60) or []
        lang = lambda t: str(t.get("lang") or "und").lower()
        return ([lang(t) for t in tracks if t.get("type") == "audio"],
                [lang(t) for t in tracks if t.get("type") == "text" and not re.search(r"PGS|VOBSUB|DVD", str(t.get("codec") or ""), re.I)])
    except Exception:  # noqa: BLE001
        return [], []


def read_range(url, start, length, timeout=60):
    req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{start + length - 1}", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return len(r.read())


def test_candidate(c, item):
    """Abre a fonte, lê o áudio real e mede a velocidade. Devolve dict com resultado (ou None se morta)."""
    try:
        url, idx = source_url(c, item)
        t0 = time.time()
        # Não entregou nem o primeiro pedaço em 25 s: morta (testando todas, as mortas não podem demorar).
        if not read_range(url, 0, 1024 * 1024, timeout=CONFIG["test_seconds"]):
            return None
        audio, subs = real_tracks(url)
        best, k = 0, 1
        while time.time() - t0 < CONFIG["test_seconds"]:
            try:
                read_range(url, k * 24 * 1024 * 1024, 512 * 1024, timeout=10)
            except Exception:  # noqa: BLE001
                pass
            k += 1
            best = max(best, stats(c["hash"]).get("downloadSpeed") or 0)
        files = stats(c["hash"]).get("files") or []
        length = files[idx]["length"] if idx < len(files) else c["size"]
        return {"url": url, "idx": idx, "audio": audio, "subs": subs, "speed": best, "length": length}
    except Exception as e:  # noqa: BLE001
        log("teste falhou:", c["text"][:60], e)
        return None
    finally:
        remove_engine(c["hash"])


def audio_ok(audio, want):
    norm = {"por": "pt", "pob": "pt", "pt": "pt", "eng": "en", "en": "en"}
    langs = {norm.get(a, a) for a in audio}
    if want == "any":
        return 2
    if want == "dual":
        # Só conta como boa (>= 2) com as duas faixas; uma só ou sem marca: serve, mas continua procurando.
        if {"pt", "en"} <= langs:
            return 3
        if len(audio) >= 2 and langs <= {"und", "pt", "en"}:
            return 2  # duas faixas, alguma sem marca: provavelmente dual
        return 1 if (langs & {"pt", "en"} or not langs or langs <= {"und"}) else 0
    if want in langs:
        return 3
    if not langs or langs <= {"und"}:
        return 1  # sem marca no arquivo: talvez
    return 0


# ---------- Medir velocidade (botão "Medir velocidade" da TV) ----------
# O navegador da TV só abre 6 conexões com o mesmo servidor: para medir muitas fontes juntas, quem lê é o PC.
# A TV manda a lista (POST /measure), pergunta o andamento a cada segundo e para quando quiser.
class Measure:
    TIME = 18            # segundos de leitura por fonte
    PART = 4 * 1024 * 1024
    CALM = 10            # até tantas juntas o resultado é confiável (28/12/2026: de 30 fontes, 10 juntas acharam 19 vivas, 20 acharam 14, 30 acharam 12)
    SLOW = 1_000_000     # bytes/s: quem deu menos que isso numa medição com muitas juntas é conferida de novo
    SILENT = 15          # sem a TV perguntar por esse tempo (app fechado): para

    def __init__(self, sources, parallel):
        self.id = secrets.token_hex(8)
        self.items = [{"src": s, "state": "queue", "speed": None, "peers": 0, "cached": False, "audio": None} for s in sources]
        self.parallel = max(1, min(int(parallel or 1), len(self.items)))
        self.cv = threading.Condition()
        self.stop = threading.Event()
        self.polled = time.monotonic()
        self.keep = ""       # torrent que a TV abriu para tocar: não encerrar
        self.active = {}     # hash -> quando começou
        self.second = self.finished = self.gone = False
        self.total, self.done, self.spent = len(self.items), 0, 0.0
        self.others = set()  # torrents que outra pessoa já tinha aberto: não são nossos para encerrar
        self.closed = {}     # hash -> quando nós encerramos
        self.old = None      # a medição anterior, enquanto ela ainda não terminou

    def start(self, old=None):
        self.old = old if old and not old.finished else None
        threading.Thread(target=self.run, daemon=True).start()
        return self

    def halt(self, id_, keep):
        """Para a medição `id_`. O filme escolhido vale também para as anteriores que ainda estão terminando."""
        m, found = self, False
        while m:
            found = found or m.id == id_
            if found:
                m.keep = keep
                m.stop.set()
            m = m.old

    def run(self):
        try:
            old, left = self.old, set()
            if old:  # espera a anterior soltar os torrents dela (um pedido que está no ar leva até 20 s, e encerrar, mais um pouco)
                old.stop.set()
                t0 = time.monotonic()
                while not old.finished and time.monotonic() - t0 < 40:
                    time.sleep(0.1)
                with old.cv:
                    left = set() if old.finished else set(old.active) - old.others - {old.keep}
                if old.finished:
                    self.old = None
            try:
                eng = http_json(f"{CONFIG['stremio']}/stats.json", timeout=5) or {}
                self.others = {h for h, e in eng.items() if isinstance(e, dict)} - left
            except Exception:  # noqa: BLE001
                self.gone = True
                return
            again = self.round(self.items, self.parallel)
            if again and not self.over():
                with self.cv:
                    self.second = True
                    self.total, self.done, self.spent = len(again), 0, 0.0
                self.round(again, self.CALM)
        finally:
            with self.cv:
                self.finished = True

    def over(self):
        if time.monotonic() - self.polled > self.SILENT:
            self.stop.set()
        return self.stop.is_set() or self.gone

    def round(self, items, parallel):
        """Mede todas, `parallel` por vez. Devolve as que merecem uma segunda medição."""
        todo, again = list(items), []
        crowd = not self.second and parallel > self.CALM

        def next_item():
            with self.cv:
                while todo and not self.over():
                    # Dois arquivos do mesmo torrent: o servidor conta os dois juntos, então nunca ao mesmo tempo.
                    it = next((x for x in todo if x["src"]["hash"] not in self.active), None)
                    if it:
                        todo.remove(it)
                        self.active[it["src"]["hash"]] = time.monotonic()
                        it["state"] = "run"
                        return it
                    self.cv.wait(0.5)

        def work():
            while True:
                it = next_item()
                if not it:
                    return
                t0 = time.monotonic()
                r = None
                try:
                    r = self.one(it["src"])
                except Exception as e:  # noqa: BLE001
                    log("medição falhou:", type(e).__name__)
                    r = {"speed": 0, "peers": 0, "cached": False, "audio": None}
                finally:
                    with self.cv:
                        self.active.pop(it["src"]["hash"], None)
                        self.cv.notify_all()
                        if r is None:  # parou no meio: não diz nada sobre a fonte
                            it["state"] = "done" if it["speed"] is not None else "none"
                        else:
                            self.done += 1
                            self.spent += time.monotonic() - t0
                            if crowd and r["speed"] < self.SLOW and not r["cached"]:
                                again.append(it)
                                it["state"] = "again"
                                it["first"] = r  # ainda não vale: a TV guardaria um número baixo demais
                            else:
                                # Na segunda vez vale a melhor das duas.
                                p = it.pop("first", None)
                                it.update(p if p and not r["cached"] and p["speed"] > r["speed"] else r)
                                it["state"] = "done"

        threads = [threading.Thread(target=work, daemon=True) for _ in range(min(parallel, len(items)))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return again

    def one(self, s):
        h, base = s["hash"], CONFIG["stremio"]
        none = {"speed": 0, "peers": 0, "cached": False, "audio": None}
        ended = threading.Event()
        served, asked, eof, samples = [0], [0.0], threading.Event(), []
        try:
            # Alguém abriu esta fonte depois que a medição começou: mede, mas não encerra.
            if time.monotonic() - self.closed.get(h, -60) > 5:
                try:
                    if http_json(f"{base}/{h}/stats.json", timeout=5):
                        self.others.add(h)
                except Exception:  # noqa: BLE001
                    pass
            idx = s.get("idx")
            if idx is None:
                guess = {} if s.get("season") is None else {"season": s["season"], "episode": s.get("episode")}
                body = {"torrent": {"infoHash": h}, "guessFileIdx": guess,
                        "peerSearch": {"sources": s["sources"], "min": 15, "max": 50}}
                try:
                    idx = (http_json(f"{base}/{h}/create", body, timeout=self.TIME) or {}).get("guessedFileIdx")
                except Exception as e:  # noqa: BLE001
                    if self.over():
                        return None
                    if not self.alive():
                        self.gone = True
                        return None
                    # Conexão recusada ou cortada: o servidor reiniciou, não é culpa da fonte.
                    return None if isinstance(getattr(e, "reason", e), ConnectionError) else none
                if idx is None:
                    return none
            with self.cv:
                if h in self.active:  # abriu: o tempo dela conta a partir daqui
                    self.active[h] = time.monotonic()
            url = f"{base}/{h}/{int(idx)}?" + "&".join("tr=" + urllib.parse.quote(x, safe="") for x in s["sources"])
            if self.over():
                return None

            def read():
                # Do começo, em pedaços seguidos, como o player: mede o que a fonte sustenta, e o começo já fica no PC.
                at = 0
                while not ended.is_set():
                    try:
                        asked[0] = time.monotonic()
                        req = urllib.request.Request(url, headers={"Range": f"bytes={at}-{at + self.PART - 1}", "User-Agent": UA})
                        with urllib.request.urlopen(req, timeout=self.TIME + 10) as r:
                            got, size = 0, int(r.headers.get("Content-Length") or self.PART)
                            while not ended.is_set():
                                b = r.read(65536)
                                if not b:
                                    break
                                got += len(b)
                                served[0] += len(b)
                        at += got
                        if got < size:
                            ended.wait(1)  # cortou no meio
                        elif size < self.PART:
                            return eof.set()  # fim do arquivo
                    except urllib.error.HTTPError as e:
                        return eof.set() if e.code == 416 else None
                    except Exception:  # noqa: BLE001
                        ended.wait(1)

            threading.Thread(target=read, daemon=True).start()
            t0, first, last, peers, lost = time.monotonic(), None, None, 0, 0
            while True:
                if self.stop.wait(1) or self.over():
                    return None
                now = time.monotonic()
                samples.append(served[0])
                try:
                    st = http_json(f"{base}/{h}/stats.json", timeout=5) or {}
                    lost = 0
                    peers = max(peers, st.get("peers") or 0)
                    if last and (st.get("downloaded") or 0) < last[1]:
                        return None  # a contagem recomeçou: o servidor reiniciou no meio
                    if st.get("downloaded"):
                        last = (time.monotonic(), st["downloaded"])
                        first = first or last
                except Exception as e:  # noqa: BLE001
                    lost += 1
                    cut = isinstance(getattr(e, "reason", e), ConnectionError)
                    if (cut or lost >= 3) and not self.alive():
                        self.gone = True
                        return None
                    if cut:
                        return None  # reiniciou no meio: o que foi medido não vale
                if now - t0 >= self.TIME:
                    break
            # Média desde os primeiros dados (não o pico): é o que o filme vai ter para tocar.
            speed = (last[1] - first[1]) / (last[0] - first[0]) if first and last[0] - first[0] >= 2 else 0
            if first and not speed and last[0] - first[0] < 2:
                speed = last[1] / (last[0] - t0)  # os primeiros dados chegaram bem no fim
            # Entregou bastante quase sem baixar, e continuava entregando: o vídeo já está no PC. Se parou, é só o
            # começo, deixado por uma medição anterior.
            flowing = eof.is_set() or served[0] - (samples[-5] if len(samples) >= 5 else 0) >= self.PART
            cached = served[0] >= 3 * self.PART and speed < 64 * 1024 and flowing
            audio = None
            if speed or cached:
                try:
                    tr = http_json(f"{base}/tracks/" + urllib.parse.quote(url, safe=""), timeout=20) or []
                    audio = [str(x.get("lang") or "und").lower() for x in tr if x.get("type") == "audio"] or None
                except Exception:  # noqa: BLE001
                    pass
            return {"speed": round(max(0, speed)), "peers": peers, "cached": cached, "audio": audio}
        finally:
            ended.set()
            self.close(h)
            if time.monotonic() - asked[0] < 1:  # um pedido que estava no ar pode ter reaberto o torrent
                time.sleep(0.5)
                self.close(h)

    def alive(self):
        for _ in range(2):
            try:
                http_json(f"{CONFIG['stremio']}/settings", timeout=5)
                return True
            except Exception:  # noqa: BLE001
                pass
        return False

    def close(self, h):
        if h != self.keep and h not in self.others:
            remove_engine(h)
            self.closed[h] = time.monotonic()

    def public(self):
        with self.cv:
            self.polled = now = time.monotonic()
            worst = self.TIME + 3
            par = self.CALM if self.second else self.parallel
            # Uma rodada inteira conta junto: poucas que falharam na hora dizem pouco sobre o resto.
            some = min(par, self.CALM)
            avg = (self.spent + worst * some) / (self.done + some)
            run = [max(1, worst - (now - t)) for t in self.active.values()]
            waiting = sum(1 for x in self.items if x["state"] == ("again" if self.second else "queue"))
            # Quem espera só começa quando uma acabar, e leva uma rodada inteira.
            turns = (min(run) if len(run) >= par else 0) + -(-waiting // par) * avg if waiting else 0
            secs = max([(waiting * avg + sum(run)) / par, turns] + run)
            return {"id": self.id, "total": self.total, "done": self.done, "second": self.second, "secs": int(secs + 0.999),
                    "finished": self.finished, "gone": self.gone,
                    "items": [{k: x[k] for k in ("state", "speed", "peers", "cached", "audio")} for x in self.items]}


measuring = [None]


def measure_sources(b):
    """O que a TV mandou, conferido: vira endereço no servidor do Stremio."""
    out = []
    for s in (b.get("sources") or [])[:1000]:
        h = str(s.get("hash") or "").lower()
        if not re.match(r"^[0-9a-f]{40}$", h):
            raise ValueError("hash inválido")
        num = lambda v: None if v is None or v == "" else int(v)
        out.append({"hash": h, "idx": num(s.get("idx")), "season": num(s.get("season")), "episode": num(s.get("episode")),
                    "sources": [str(x) for x in (s.get("sources") or []) if re.match(r"^(tracker|dht):", str(x))][:60]})
    if not out:
        raise ValueError("nenhuma fonte")
    return out


# ---------- Worker ----------
def update(item, **kw):
    with lock:
        item.update(kw)
        item["updated"] = time.time()
    save_state()


def process(item):
    # Retomada (PC/serviço reiniciou no meio): continua com a fonte já escolhida, sem testar tudo de novo.
    ch = item.get("chosen")
    if ch and item.get("file") and os.path.exists(item["file"]):
        c = {"hash": ch["hash"], "text": ch["text"], "size": ch["size"], "quality": ch["quality"], "score": 0}
        r = {"url": ch["url"], "idx": ch["idx"], "audio": ch["audio"], "speed": ch.get("speed", 0), "length": ch["length"]}
        if download(item, c, r):
            tag_audio_lang(item)
            subtitles(item)
            update(item, status="ready", message="Pronto para assistir")
            return queue_tv(item)
        if find(item["key"]) is None:
            return
        update(item, chosen=None)
    update(item, status="searching", message="Procurando fontes")
    streams = fetch_streams(item)
    cands = rank(item, streams)
    if not cands:
        return update(item, status="failed", message="Nenhuma fonte encontrada")
    tested = []
    want = (item.get("prefs") or {}).get("audio", "pt")
    pool = cands[:CONFIG["test_count"]] if CONFIG["test_count"] else cands
    t_start = time.time()
    for i, c in enumerate(pool):
        good = [r for _, r in tested if r["audio_score"] >= 2 and r["speed"] >= CONFIG["test_good_bps"]]
        if len(good) >= CONFIG["test_enough"]:
            log(f"{len(good)} fontes boas em {i} testadas: para de testar")
            break
        if i:
            time.sleep(CONFIG["test_gap"])
        if find(item["key"]) is None:
            return  # apagado durante a busca
        # Estimativa de quando os testes acabam: média real do tempo por fonte até aqui.
        eta = int((time.time() - t_start) / i * (len(pool) - i)) if i else None
        update(item, status="testing", message=f"Testando fontes ({i + 1} de {len(pool)})", test_eta=eta,
               tested_ok=len(tested))
        r = test_candidate(c, item)
        if r:
            r["audio_score"] = audio_ok(r["audio"], want)
            # Legenda em português embutida no arquivo (sincronizada e, em geral, melhor que a de addon).
            r["pt_subs"] = 1 if set(r.get("subs") or []) & {"por", "pob", "pt", "pt-br"} else 0
            tested.append((c, r))
            log(f"testada: {c['text'][:60]} | áudio {r['audio']} | leg {r.get('subs')} | {r['speed'] * 8 / 1e6:.1f} Mbps")
    if not tested:
        return update(item, status="failed", message="Nenhuma fonte respondeu. Tente mais tarde.")
    # Escolha: áudio real > legenda pt embutida > qualidade/preferências do título > velocidade medida.
    tested.sort(key=lambda cr: (-cr[1]["audio_score"], -cr[1].get("pt_subs", 0), -cr[0]["score"], -cr[1]["speed"]))
    for c, r in tested:
        if download(item, c, r):
            tag_audio_lang(item)
            subtitles(item)
            update(item, status="ready", message="Pronto para assistir")
            return queue_tv(item)
        if find(item["key"]) is None:
            return
    update(item, status="failed", message="As fontes pararam de baixar. Tente de novo mais tarde.")


def download(item, c, r):
    total = r["length"] or c["size"]
    info = disk_info()
    if total and total > info["free"] + (os.path.getsize(item["file"]) if item.get("file") and os.path.exists(item["file"]) else 0):
        update(item, status="waiting_space", message="Sem espaço: apague algum download para liberar")
        return False
    ext = ".mkv" if ".mkv" in c["text"].lower() else ".mp4"
    path = item.get("file") or os.path.join(CONFIG["dir"], item["key"] + ext)
    # Arquivo parcial de OUTRA fonte: continuar emendaria dois arquivos diferentes. Recomeça do zero.
    if os.path.exists(path) and item.get("file_hash") != c["hash"]:
        os.remove(path)
        path = os.path.join(CONFIG["dir"], item["key"] + ext)
    update(item, file_hash=c["hash"])
    # Primeira estimativa de tempo: a velocidade medida no teste desta fonte.
    update(item, status="downloading", file=path, total=total, source=c["text"][:200], audio=r["audio"],
           quality=c["quality"], message="Baixando", speed_avg=item.get("speed_avg") or r.get("speed") or 0,
           chosen={"hash": c["hash"], "text": c["text"], "size": c["size"], "quality": c["quality"], "url": r["url"],
                   "idx": r["idx"], "audio": r["audio"], "speed": r.get("speed", 0), "length": total})
    done = os.path.getsize(path) if os.path.exists(path) else 0
    last_byte = time.time()
    while total == 0 or done < total:
        if find(item["key"]) is None:
            remove_engine(c["hash"])  # apagado no meio: fecha o torrent no servidor do Stremio
            return False
        try:
            req = urllib.request.Request(r["url"], headers={"Range": f"bytes={done}-", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as resp, open(path, "ab") as f:
                if total == 0:
                    cr = resp.headers.get("Content-Range", "")
                    total = int(cr.split("/")[-1]) if "/" in cr else 0
                t_mark, b_mark = time.time(), done
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    last_byte = time.time()
                    if time.time() - t_mark > 5:
                        speed = (done - b_mark) / (time.time() - t_mark)
                        t_mark, b_mark = time.time(), done
                        # Média móvel: torrent oscila muito; a estimativa de tempo usa a média, não o instante.
                        avg = item.get("speed_avg") or speed
                        update(item, downloaded=done, total=total, speed=speed, speed_avg=0.9 * avg + 0.1 * speed)
                        if find(item["key"]) is None:
                            remove_engine(c["hash"])
                            return False
        except Exception as e:  # noqa: BLE001
            log("download interrompido:", e)
        update(item, downloaded=done, total=total)
        if total and done >= total:
            break
        if time.time() - last_byte > CONFIG["stall_seconds"]:
            log("fonte travou; tentando a próxima")
            remove_engine(c["hash"])
            return False
        time.sleep(10)
    remove_engine(c["hash"])
    return True


# País de produção (Cinemeta) -> idioma original (ISO 639-2, o que o MP4/MKV gravam na faixa).
COUNTRY_LANG = {
    "united states": "eng", "usa": "eng", "united kingdom": "eng", "uk": "eng", "australia": "eng", "canada": "eng",
    "ireland": "eng", "new zealand": "eng", "brazil": "por", "portugal": "por", "france": "fra", "belgium": "fra",
    "spain": "spa", "mexico": "spa", "argentina": "spa", "colombia": "spa", "chile": "spa", "germany": "deu",
    "austria": "deu", "italy": "ita", "japan": "jpn", "south korea": "kor", "korea": "kor", "china": "zho",
    "hong kong": "zho", "taiwan": "zho", "russia": "rus", "india": "hin", "sweden": "swe", "norway": "nor",
    "denmark": "dan", "finland": "fin", "netherlands": "nld", "poland": "pol", "turkey": "tur", "thailand": "tha",
}


def original_lang(item):
    try:
        meta = http_json(f"https://v3-cinemeta.strem.io/meta/{item['type']}/{item['metaId']}.json", timeout=20)["meta"]
        first = str(meta.get("country") or "").split(",")[0].strip().lower()
        return COUNTRY_LANG.get(first)
    except Exception:  # noqa: BLE001
        return None


def tag_audio_lang(item):
    """Faixa de áudio sem idioma ("und", comum em YTS e afins): grava o idioma no arquivo.

    Só com uma faixa: título com sinal de dublagem -> português; senão é o áudio original do filme
    (idioma do país de produção). Remux sem recodificar; troca atômica (quem estiver assistindo não cai).
    """
    path = item.get("file")
    if not path or not os.path.exists(path) or not shutil.which("ffmpeg"):
        return
    try:
        import subprocess
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream_tags=language",
                              "-of", "json", path], capture_output=True, text=True, timeout=60).stdout
        langs = [str((s.get("tags") or {}).get("language") or "und").lower() for s in json.loads(out).get("streams", [])]
        if len(langs) != 1 or langs[0] not in ("und", ""):
            if langs and langs != ["und"]:
                update(item, audio=langs)
            return
        guess = audio_guess(item.get("source") or "")
        lang = "por" if guess == {"pt"} else original_lang(item)
        if not lang:
            return
        tmp = path + ".tag" + os.path.splitext(path)[1]
        # Saída .mp4 (às vezes o conteúdo era MKV): legendas viram mov_text e anexos (fontes) ficam de fora.
        extra = ["-map", "-0:t?", "-c:s", "mov_text"] if tmp.endswith(".mp4") else []
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", path, "-map", "0", *extra, "-c:v", "copy", "-c:a", "copy",
                        "-metadata:s:a:0", f"language={lang}", tmp], check=True, timeout=1800)
        os.replace(tmp, path)
        update(item, audio=[lang], audio_inferred=True, total=os.path.getsize(path), downloaded=os.path.getsize(path))
        log(f"áudio marcado como {lang}: {item.get('title')}")
    except Exception as e:  # noqa: BLE001
        log("marcar idioma falhou:", e)
        for leftover in (path + ".tag.mp4", path + ".tag.mkv"):
            if os.path.exists(leftover):
                os.remove(leftover)


# ---------- Player da página (navegador no PC/celular) ----------
# A TV toca quase tudo; navegador não: áudio AC3/E-AC3 (DDP)/DTS/TrueHD e o contêiner MKV costumam falhar.
# Nesses casos o PC converte em tempo real só o áudio (AAC estéreo; o vídeo vai sem recodificar), em MP4
# fragmentado. Saltos: a página pede /seek (quadro-chave mais próximo antes do ponto) e recomeça o /stream dali.
WEB_AUDIO_OK = {"aac", "mp3", "opus", "vorbis", "flac"}
LANG3 = {"pt": ("por", "pob", "pt", "pt-br"), "en": ("eng", "en")}


def media_info(item):
    """Duração, codec de vídeo e a faixa de áudio preferida (cache no item, pelo tamanho do arquivo)."""
    import subprocess
    path = item.get("file")
    size = os.path.getsize(path)
    cached = item.get("media")
    if cached and cached.get("size") == size:
        return cached
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "format=duration,format_name:stream=index,codec_type,codec_name:stream_tags=language", "-of", "json", path],
                         capture_output=True, text=True, timeout=120).stdout
    j = json.loads(out)
    streams = j.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    pref = (item.get("prefs") or {}).get("audio", "pt")
    want = LANG3.get("pt" if pref == "dual" else pref, ())  # dual: começa no português
    idx = next((i for i, s in enumerate(audios) if str((s.get("tags") or {}).get("language", "")).lower() in want), 0)
    acodec = audios[idx].get("codec_name") if audios else None
    is_mp4 = "mp4" in str((j.get("format") or {}).get("format_name") or "")  # pela estrutura, não pela extensão
    direct = is_mp4 and idx == 0 and (acodec in WEB_AUDIO_OK or not audios)
    info = {"size": size, "duration": float((j.get("format") or {}).get("duration") or 0),
            "vcodec": video.get("codec_name"), "aidx": idx, "acodec": acodec, "direct": direct}
    update(item, media=info)
    return info


def keyframe_before(path, t):
    """Tempo do último quadro-chave em ou antes de t (o corte sem recodificar só pode começar num deles)."""
    import subprocess
    if t <= 0:
        return 0.0
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
                          "-read_intervals", f"{max(0, t - 15):.3f}%{t + 0.05:.3f}", "-show_entries", "frame=pts_time",
                          "-of", "csv=p=0", path], capture_output=True, text=True, timeout=60).stdout
    ks = [float(x) for x in out.split() if x.strip().replace(".", "", 1).isdigit() and float(x) <= t + 0.05]
    return max(ks) if ks else max(0.0, t - 10)


def subtitles(item):
    try:
        http_json(f"{CONFIG['subtitles']}/subtitles/{item['type']}/{urllib.parse.quote(item['videoId'])}.json", timeout=60)
    except Exception:  # noqa: BLE001
        pass


# ---------- Áudio que a TV toca ----------
# A TV LG (webOS) não decodifica Opus/DTS/TrueHD/FLAC/Vorbis: sem isso o vídeo só toca convertido pelo PC (HLS),
# que demora ~10 s para começar. Aqui o PC acrescenta ao próprio arquivo uma cópia em AAC dessas faixas, como
# primeiras e padrão (vídeo e faixas originais intactos, sem recodificar o vídeo): a TV passa a tocar direto.
TV_AUDIO_OK = {"aac", "ac3", "eac3", "mp3", "mp2"}
TV_VIDEO_OK = {"h264", "hevc", "mpeg4", "mpeg2video"}
tv_queue = []
tv_busy = [False]
tv_wake = threading.Event()


def probe_streams(path):
    import subprocess
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "format=format_name:stream=index,codec_type,codec_name,channels:stream_disposition=default:stream_tags=language,title",
                          "-of", "json", path], capture_output=True, text=True, timeout=120).stdout
    return json.loads(out)


def tv_check(item):
    """O que impede a TV de tocar o arquivo direto: áudio principal em formato que ela não decodifica e/ou
    fontes anexadas no MKV (fansub: o player da TV recusa MKV com anexos)."""
    j = probe_streams(item["file"])
    streams = j.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    fmt = str((j.get("format") or {}).get("format_name") or "")
    default = next((i for i, s in enumerate(audios) if (s.get("disposition") or {}).get("default")), 0)
    bad_audio = bool(audios) and audios[default].get("codec_name") not in TV_AUDIO_OK
    attachments = any(s.get("codec_type") == "attachment" for s in streams)
    ok_video = video.get("codec_name") in TV_VIDEO_OK and ("matroska" in fmt or "mp4" in fmt)
    return {"direct": ok_video and not bad_audio and not attachments, "fixable": ok_video,
            "bad_audio": bad_audio, "default": default, "audios": audios, "attachments": attachments, "mkv": "matroska" in fmt}


def tv_fix(item):
    import subprocess
    path = item.get("file")
    if not path or not os.path.exists(path) or not shutil.which("ffmpeg"):
        return
    tmp = None
    try:
        c = tv_check(item)
        if c["direct"] or not c["fixable"]:
            update(item, tv_direct=bool(c["direct"]), tv_rule=2)
            return
        tmp = path + ".tv" + (".mkv" if c["mkv"] else os.path.splitext(path)[1])
        cmd = ([] if WINDOWS else ["nice", "-n", "19"]) + ["ffmpeg", "-v", "error", "-y", "-i", path, "-map", "0:v"]
        if c["bad_audio"]:
            cmd += ["-map", f"0:a:{c['default']}"]  # cópia AAC do áudio principal, como 1ª faixa e padrão
        cmd += ["-map", "0:a", "-map", "0:s?", "-c", "copy"]  # sem os anexos (fontes): a TV recusa MKV com eles
        if c["bad_audio"]:
            s0 = c["audios"][c["default"]]
            ch = int(s0.get("channels") or 2)
            tags = s0.get("tags") or {}
            title = re.sub(r"(?i)\b(opus|dts(-hd)?( ma)?|truehd|flac|vorbis)\b", "AAC", tags.get("title") or (tags.get("language") or "").upper())
            cmd += ["-c:a:0", "aac", "-b:a:0", "384k" if ch > 2 else "192k", "-metadata:s:a:0", f"title={title.strip()} (TV)",
                    "-disposition:a", "0", "-disposition:a:0", "default"]
        cmd.append(tmp)
        log(f"ajustando para a TV ({'áudio AAC' if c['bad_audio'] else ''}{' + ' if c['bad_audio'] and c['attachments'] else ''}{'sem anexos' if c['attachments'] else ''}): {item.get('title')} {item.get('subtitle') or ''}")
        subprocess.run(cmd, check=True, timeout=3600)
        if find(item["key"]) is None:
            os.remove(tmp)
            return
        os.replace(tmp, path)
        size = os.path.getsize(path)
        c2 = tv_check(item)
        update(item, tv_fixed=True, tv_direct=bool(c2["direct"]), tv_rule=2, total=size, downloaded=size)
    except Exception as e:  # noqa: BLE001
        log("ajuste para a TV falhou:", e)
        if tmp and os.path.exists(tmp):
            os.remove(tmp)


def tv_worker():
    with lock:
        tv_queue.extend(x["key"] for x in state["items"] if x["status"] == "ready" and x.get("tv_rule") != 2)
    while True:
        if not tv_queue:
            tv_wake.wait(60)
            tv_wake.clear()
            continue
        it = find(tv_queue.pop(0))
        if it and it.get("status") == "ready":
            tv_busy[0] = True
            try:
                tv_fix(it)
            finally:
                tv_busy[0] = False


def queue_tv(item):
    tv_queue.append(item["key"])
    tv_wake.set()


def worker():
    # Downloads prontos de versões anteriores com áudio sem idioma: marca uma vez.
    for it in [x for x in state["items"] if x["status"] == "ready" and (x.get("audio") or ["und"]) == ["und"]]:
        tag_audio_lang(it)
    while True:
        nxt = None
        with lock:
            nxt = next((x for x in state["items"] if x["status"] in ("queued", "waiting_space")), None)
        if not nxt:
            wake.wait(30)
            wake.clear()
            continue
        try:
            process(nxt)
        except Exception as e:  # noqa: BLE001
            log("erro no download:", e)
            if find(nxt["key"]):
                update(nxt, status="failed", message=f"Erro: {e}")
        time.sleep(2)


# ---------- Gerenciar pelo addon (Stremio do celular/PC) ----------
# O addon lista, junto das fontes, "fontes" que só abrem um link no navegador (externalUrl): baixar, cancelar,
# tentar de novo, apagar. Os links são assinados (HMAC) para ninguém montar um pedido por fora.
ACT_AUDIO = {"dual": "Dual áudio (português + inglês)", "pt": "Português (dublado)", "en": "Inglês (original)"}
ACT_LABEL = {"add": "Baixar no PC", "delete": "Apagar do PC", "cancel": "Cancelar o download", "retry": "Tentar de novo"}


def act_sig(a, typ, vid, au, exp):
    return hmac.new(CONFIG["sign_key"].encode(), f"act|{a}|{typ}|{vid}|{au}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def act_url(base, a, typ, vid, au=""):
    exp = int(time.time()) + CONFIG["link_ttl"]
    q = urllib.parse.urlencode({"a": a, "t": typ, "id": vid, "au": au, "exp": exp, "sig": act_sig(a, typ, vid, au, exp)})
    return f"{base}/act?{q}"


def act_check(q):
    g = lambda k: (q.get(k) or [""])[0]  # noqa: E731
    try:
        exp = int(g("exp"))
    except ValueError:
        return False
    return (bool(CONFIG["sign_key"]) and exp > time.time()
            and hmac.compare_digest(g("sig"), act_sig(g("a"), g("t"), g("id"), g("au"), exp)))


def queue_from_addon(typ, vid, audio):
    """Pedido de download feito pelo addon: título e capa do Cinemeta, addons e preferências como na página."""
    meta_id = vid.split(":")[0] if typ == "series" and vid.startswith("tt") else vid
    season = episode = None
    sub = None
    if typ == "series":
        p = vid.rsplit(":", 2)
        if len(p) == 3 and p[1].isdigit() and p[2].isdigit():
            meta_id, season, episode = p[0], int(p[1]), int(p[2])
            sub = f"T{season}E{episode}"
    title, poster = meta_id, None
    try:
        meta = http_json(f"https://v3-cinemeta.strem.io/meta/{typ}/{meta_id}.json", timeout=20)["meta"]
        title, poster = meta.get("name") or title, meta.get("poster")
        if season is not None:
            ep = next((v for v in meta.get("videos") or [] if v.get("season") == season and v.get("episode") == episode), None)
            if ep and (ep.get("name") or ep.get("title")):
                sub += " · " + (ep.get("name") or ep.get("title"))
    except Exception:  # noqa: BLE001
        pass
    d = defaults()
    acc = [a["transportUrl"] for a in account_addons() if has_resource(a.get("manifest"), "stream")
           and not re.search(r"//(127\.|localhost)", a["transportUrl"])]
    addons = acc or d.get("addons")
    if not addons:
        raise ValueError("O PC ainda não conhece seus addons de fontes: entre na conta Stremio na página do Kai Downloads.")
    with lock:
        last = max(state["items"], key=lambda x: x.get("created") or 0, default=None)
    prefs = {**(d.get("prefs") or (last or {}).get("prefs") or {}), "audio": audio}
    key = hashlib.sha1(f"{typ}:{vid}".encode()).hexdigest()[:16]
    if find(key):
        return key
    item = {"key": key, "type": typ, "metaId": meta_id, "videoId": vid, "title": title, "subtitle": sub, "poster": poster,
            "season": season, "episode": episode, "prefs": prefs, "addons": addons, "status": "queued",
            "message": "Na fila", "created": time.time(), "updated": time.time()}
    with lock:
        state["items"].append(item)
    save_state()
    wake.set()
    log("pedido pelo addon:", title, sub or "", audio)
    return key


def remove_item(it):
    with lock:
        state["items"] = [x for x in state["items"] if x["key"] != it["key"]]
    if it.get("file") and os.path.exists(it["file"]):
        os.remove(it["file"])
    save_state()


def addon_actions(typ, vid, base):
    """Entradas de gerenciamento para a lista de fontes do Stremio."""
    if not CONFIG["sign_key"]:
        return []
    key = hashlib.sha1(f"{typ}:{vid}".encode()).hexdigest()[:16]
    it = find(key)
    out = []
    if not it:
        for au in ("dual", "pt", "en"):
            out.append({"name": "⬇ Baixar\nno PC", "description": ACT_AUDIO[au], "externalUrl": act_url(base, "add", typ, vid, au)})
        return out
    st = it.get("status")
    if st == "failed":
        out.append({"name": "↻ Tentar\nde novo", "description": "O download falhou: " + str(it.get("message") or ""),
                    "externalUrl": act_url(base, "retry", typ, vid)})
        out.append({"name": "🗑 Remover\nda lista", "description": "Tira o pedido que falhou",
                    "externalUrl": act_url(base, "delete", typ, vid)})
    elif st == "ready":
        size = (it.get("total") or 0) / 1024 ** 3
        out.append({"name": "🗑 Apagar\ndo PC", "description": f"Libera {size:.1f} GB. Depois dá para baixar de novo (ex.: com outro áudio).",
                    "externalUrl": act_url(base, "delete", typ, vid)})
    else:
        tot, got = it.get("total") or 0, it.get("downloaded") or 0
        pct = f" {got * 100 // tot}%" if st == "downloading" and tot else ""
        msg = {"queued": "Na fila", "testing": "Testando fontes", "downloading": "Baixando"}.get(st, str(st))
        out.append({"name": f"⏳ {msg}{pct}", "description": "Toque para cancelar o download",
                    "externalUrl": act_url(base, "cancel", typ, vid)})
    return out


def act_page(title, body, button=None):
    btn = f'<a class="b" href="{html.escape(button[1])}">{html.escape(button[0])}</a>' if button else ""
    return (f'<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Kai Downloads</title><style>body{{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:28px 20px;'
            f'text-align:center}}h1{{font-size:1.3em}}p{{color:#bbb;line-height:1.5}}.b{{display:inline-block;margin-top:18px;padding:14px 26px;'
            f'border-radius:10px;background:#7b5cff;color:#fff;text-decoration:none;font-size:1.1em}}</style>'
            f'<h1>{html.escape(title)}</h1><p>{body}</p>{btn}</html>').encode()


def nice_filename(it, ext):
    """Nome legível do arquivo: "Frieren T1E01 - The Journey's End.mkv" / "The Matrix.mkv"."""
    name = it.get("title") or it["key"]
    if it.get("season") is not None and it.get("episode") is not None:
        name += f" T{it['season']}E{int(it['episode']):02d}"
        ep = (it.get("subtitle") or "").split(" · ", 1)
        if len(ep) == 2 and ep[1].strip():
            name += " - " + ep[1].strip()
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name).strip().rstrip(".")
    return (name[:150] or it["key"]) + ext


# ---------- HTTP ----------
def public(it):
    keys = ("key", "type", "metaId", "videoId", "title", "subtitle", "poster", "season", "episode", "status",
            "message", "downloaded", "total", "speed", "audio", "quality", "source", "created", "updated", "tv_direct")
    out = {k: it.get(k) for k in keys}
    p = it.get("file")
    out["filename"] = nice_filename(it, ".mkv")  # nome ao salvar no celular (a versão para o celular é sempre MKV)
    out["size_on_disk"] = os.stat(p).st_blocks * 512 if p and os.path.exists(p) else 0
    # Tempo restante (s) pela média de velocidade real do download; None quando não dá para estimar.
    avg = it.get("speed_avg") or 0
    left = (it.get("total") or 0) - (it.get("downloaded") or 0)
    out["eta"] = int(left / avg) if it.get("status") == "downloading" and avg > 10 * 1024 and left > 0 else None
    if it.get("status") == "testing":
        out["eta"] = it.get("test_eta")  # quando os testes de fonte acabam (o download começa depois)
        out["tested_ok"] = it.get("tested_ok", 0)
    return out



# ---------- Legenda ASS enxuta para a TV ----------
# Fansub com letreiros animados chega a 55 mil linhas (24 MB): a TV travava baixando e lendo tudo. Aqui sobram
# só as falas com texto: sem desenhos vetoriais (\p1), sem códigos de animação, sem repetições; mantém a
# posição de topo ({\an7-9}) e o itálico, que é o que o app da TV usa.
_SLIM_TAG = re.compile(r"\{[^}]*\}")


def slim_ass(data):
    text = data.decode("utf-8", "replace")
    out, fmt, seen = [], None, set()
    for line in text.splitlines():
        if line.startswith("Format:") and "Text" in line and "Start" in line:
            fmt = [x.strip().lower() for x in line[7:].split(",")]
            out.append(line)
            continue
        if not line.startswith("Dialogue:") or not fmt:
            if not line.startswith("Comment:"):
                out.append(line)
            continue
        parts = line[9:].split(",", len(fmt) - 1)
        if len(parts) < len(fmt):
            continue
        raw = parts[-1]
        if re.search(r"\\p[1-9]", raw):
            continue  # desenho vetorial (letreiro)
        body = _SLIM_TAG.sub("", raw).replace("\\h", " ").strip()
        if not body or re.match(r"^m\s+-?\d", body):
            continue
        if len(body) <= 4 and re.search(r"\\(pos|move|org|clip|t\(|k|K|kf|ko)", raw):
            continue  # sílaba de karaokê / efeito animado (cada letra vira uma "fala")
        an = re.search(r"\\an([1-9])", raw)
        pre = ("{\\an%s}" % an.group(1) if an else "") + ("{\\i1}" if "\\i1" in raw else "")
        st, en = parts[fmt.index("start")].strip(), parts[fmt.index("end")].strip()
        k = (st, en, parts[fmt.index("style")].strip(), body)
        if k in seen:
            continue
        seen.add(k)
        parts[-1] = pre + body
        out.append("Dialogue:" + ",".join(parts))
    return ("\n".join(out) + "\n").encode("utf-8")


def ia_srt(it):
    """Legenda do serviço Legendas PT-BR IA (SRT) ou None."""
    r = http_json(f"{CONFIG['subtitles']}/subtitles/{it['type']}/{urllib.parse.quote(it['videoId'])}.json", timeout=20) or {}
    subs = r.get("subtitles") or []
    if not subs:
        return None
    u = re.sub(r"^https?://[^/]+", CONFIG["subtitles"], subs[0]["url"])
    req = urllib.request.Request(u, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")


# ---------- Legenda em português que já vem no arquivo ----------
# Feita para aquele vídeo (tempo certo) e por pessoas: vem antes da tradução por IA.
_file_subs = {}  # (arquivo, tamanho) -> trava e falas [(início, fim, texto, no topo)] ou None
_PT_TITLE = re.compile(r"portugu|brasil|brazil|\bpt[-_ ]?br\b|\bptbr\b", re.I)
_NOT_FULL = re.compile(r"forced|for[çc]ad|signs?\b|songs?\b|letreiro|karaok|comment|coment", re.I)
_PORTUGAL = re.compile(r"\bpt[-_ ]?pt\b|portugal|european|europeu", re.I)


def pt_tracks(p):
    """Legendas de texto em português no arquivo: [(ordem entre as legendas, é de Portugal)]. Lê só o cabeçalho."""
    pr = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries",
                                    "stream=index,codec_name:stream_tags=language,title:stream_disposition=forced",
                                    "-of", "json", p], capture_output=True, text=True, timeout=30).stdout or "{}")
    out = []
    for n, t in enumerate(pr.get("streams") or []):
        tags = t.get("tags") or {}
        lang, title = (tags.get("language") or "und").lower(), tags.get("title") or ""
        pt = lang in ("por", "pob", "pt", "pt-br", "pt-pt") or (lang == "und" and _PT_TITLE.search(title))
        if (pt and t.get("codec_name") in ("ass", "ssa", "subrip", "mov_text", "webvtt", "text")
                and not (t.get("disposition") or {}).get("forced") and not _NOT_FULL.search(title)):
            out.append((n, lang == "pt-pt" or bool(_PORTUGAL.search(title))))
    return out


def ass_cues(data):
    """Falas de um ASS já enxuto: (início, fim, texto, no topo), em ordem."""
    fmt, out = None, []

    def sec(t):
        h, m, x = t.split(":")
        return int(h) * 3600 + int(m) * 60 + float(x)

    for line in data.decode("utf-8", "replace").splitlines():
        if line.startswith("Format:") and "Text" in line and "Start" in line:
            fmt = [x.strip().lower() for x in line[7:].split(",")]
        elif line.startswith("Dialogue:") and fmt:
            f = dict(zip(fmt, line[9:].split(",", len(fmt) - 1)))
            text = f.get("text", "")
            body = re.sub(r"\s*\\[Nn]\s*", "\n", _SLIM_TAG.sub("", text)).replace("\\h", " ").strip()
            body = body.replace("&", "&amp;").replace("<", "&lt;")
            try:
                a, b = sec(f["start"]), sec(f["end"])
            except (KeyError, ValueError):
                continue
            if body and b > a:
                out.append((a, b, f"<i>{body}</i>" if "{\\i1}" in text else body, bool(re.search(r"\\an[789]", text))))
    return sorted(set(out))


def file_sub(it):
    """Falas da melhor legenda completa em português do arquivo, ou None. A primeira vez lê o arquivo todo (~1 s)."""
    p = it.get("file")
    if not p or not os.path.exists(p):
        return None
    with lock:
        if len(_file_subs) > 40:
            _file_subs.clear()
        e = _file_subs.setdefault((p, os.path.getsize(p)), {"lock": threading.Lock()})
    with e["lock"]:
        if "cues" not in e:
            tracks, best = pt_tracks(p), None
            if tracks:
                tmp = tempfile.mkdtemp(prefix="kai-sub-")
                try:
                    args = [x for n, _ in tracks for x in ("-map", f"0:s:{n}", "-c:s", "ass", "-f", "ass", os.path.join(tmp, f"{n}.ass"))]
                    subprocess.run(["ffmpeg", "-v", "error", "-i", p, *args], capture_output=True, timeout=300, check=True)
                    full = []
                    for n, portugal in tracks:
                        with open(os.path.join(tmp, f"{n}.ass"), "rb") as fh:
                            raw = fh.read()
                        cues = ass_cues(slim_ass(raw))
                        # Karaokê e letreiros animados multiplicam as linhas: sobram restos deles mesmo na versão enxuta.
                        full.append((portugal, raw.count(b"\nDialogue:") > 3000, n, cues))
                    most = max(len({c[2] for c in f[3]}) for f in full)
                    # Só letreiros não serve: tem de ter falas até perto do fim e não muito menos que as outras.
                    full = [f for f in full if len(f[3]) >= 40 and f[3][-1][1] - f[3][0][0] > 0.5 * ((it.get("media") or {}).get("duration") or 0)
                            and (len(full) == 1 or len({c[2] for c in f[3]}) >= 0.3 * most)]
                    if full:
                        best = min(full, key=lambda f: (f[0], f[1], -len(f[3])))
                        log("legenda do arquivo:", it.get("title"), it.get("subtitle") or "", f"faixa {best[2]}, {len(best[3])} falas")
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
            e["cues"] = best and best[3]
        return e["cues"]


# ---------- Versão para o celular (download pela página) ----------
# O arquivo original vai para a TV/PC. Para assistir offline no celular (VLC), o download pela página leva uma
# cópia montada na hora (sem recodificar): mesmo vídeo e áudios, todas as legendas do arquivo (as de fansub com
# letreiros animados limpas como as da TV e com estilo legível) e a legenda PT-BR IA como mais uma faixa.
MOBILE_VER = "1"
MOBILE_DIR = os.path.join(CONFIG["dir"], ".celular")
_mobile_locks = {}


def ass_heavy(text):
    n = text.count("\nDialogue:")
    return n > 3000 or re.search(r"\\(p[1-9]|blur|be\d|t\(|move|clip)", text) is not None


def phone_ass(data):
    """Limpa como para a TV e troca os estilos por texto branco com contorno escuro (letreiros sem contorno
    ficavam ilegíveis sobre fundos claros depois de perder os efeitos)."""
    text = slim_ass(data).decode("utf-8")
    m = re.search(r"^PlayResY:\s*(\d+)", text, re.M)
    res_y = int(m.group(1)) if m else 288
    out, fmt = [], None
    for line in text.splitlines():
        if line.startswith("Format:") and "Fontname" in line:
            fmt = [x.strip().lower() for x in line[7:].split(",")]
        elif line.startswith("Style:") and fmt:
            p = [x.strip() for x in line[6:].split(",")]
            if len(p) == len(fmt):
                f = dict(zip(fmt, p))
                f.update(primarycolour="&H00FFFFFF", outlinecolour="&H00000000", backcolour="&H80000000",
                         borderstyle="1", outline=f"{res_y / 1080 * 3.5:.1f}", shadow=f"{res_y / 1080 * 1.5:.1f}",
                         scalex="100", scaley="100", spacing="0", angle="0")
                line = "Style: " + ",".join(f[k] for k in fmt)
        out.append(line)
    return ("\n".join(out) + "\n").encode("utf-8")


def build_mobile(it):
    """Caminho da versão para o celular (gera se faltar ou se o original mudou)."""
    src = it["file"]
    out = os.path.join(MOBILE_DIR, f"{it['key']}.v{MOBILE_VER}.mkv")
    with lock:
        lk = _mobile_locks.setdefault(it["key"], threading.Lock())
    with lk:
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
            return out
        os.makedirs(MOBILE_DIR, exist_ok=True)
        # limpa versões antigas (mais de 3 dias ou de versões anteriores)
        for f in os.listdir(MOBILE_DIR):
            fp = os.path.join(MOBILE_DIR, f)
            if not f.endswith(f".v{MOBILE_VER}.mkv") or time.time() - os.path.getmtime(fp) > 3 * 86400:
                try:
                    os.remove(fp)
                except OSError:
                    pass
        pr = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries",
                                        "stream=index,codec_name:stream_tags=language,title:stream_disposition=default",
                                        "-of", "json", src], capture_output=True, text=True, timeout=60).stdout or "{}")
        subs = pr.get("streams") or []
        tmp = os.path.join(MOBILE_DIR, f".tmp-{it['key']}")
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        try:
            inputs, maps, meta = ["-i", src], ["-map", "0:v", "-map", "0:a?"], []
            n_in, default_k = 1, None
            for k, s in enumerate(subs):
                tags = s.get("tags") or {}
                lang, title = tags.get("language") or "und", tags.get("title") or ""
                if s.get("codec_name") == "ass":
                    data = subprocess.run(["ffmpeg", "-v", "error", "-i", src, "-map", f"0:s:{k}", "-f", "ass", "pipe:1"],
                                          capture_output=True, timeout=300).stdout
                    if data and ass_heavy(data.decode("utf-8", "replace")):
                        fp = os.path.join(tmp, f"{k}.ass")
                        open(fp, "wb").write(phone_ass(data))
                        inputs += ["-i", fp]
                        maps += ["-map", f"{n_in}:0"]
                        n_in += 1
                        title = (title + " (limpa)").strip()
                    else:
                        maps += ["-map", f"0:s:{k}"]
                else:
                    maps += ["-map", f"0:s:{k}"]
                meta += [f"-metadata:s:s:{k}", f"language={lang}", f"-metadata:s:s:{k}", f"title={title}"]
                if default_k is None and (s.get("disposition") or {}).get("default"):
                    default_k = k
            k = len(subs)
            try:
                srt = ia_srt(it)
            except Exception as e:  # noqa: BLE001
                log("legenda IA para o celular falhou:", e)
                srt = None
            if srt:
                fp = os.path.join(tmp, "ia.srt")
                open(fp, "w", encoding="utf-8").write(srt)
                inputs += ["-i", fp]
                maps += ["-map", f"{n_in}:0"]
                meta += [f"-metadata:s:s:{k}", "language=por", f"-metadata:s:s:{k}", "title=PT-BR (IA)",
                         f"-c:s:{k}", "srt"]
                if default_k is None:
                    default_k = k
                k += 1
            disp = []
            for i in range(k):
                disp += [f"-disposition:s:{i}", "default" if i == default_k else "0"]
            part = os.path.join(tmp, "out.mkv")
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, *maps, "-map", "0:t?", "-c", "copy", *meta, *disp,
                                "-max_interleave_delta", "0", part], capture_output=True, text=True, timeout=1800)
            if r.returncode != 0:
                raise RuntimeError(r.stderr[-300:])
            os.replace(part, out)
            log("versão para o celular pronta:", it.get("title"), it.get("subtitle") or "", f"{k} legendas")
            return out
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------- o que o player da TV recebe de um MKV ----------
# O player da LG processa todas as faixas de legenda, mesmo com a legenda desligada. Num anime com karaokê são mais
# de 1000 falas por segundo na abertura, e o primeiro salto levava 3 a 5 s. O Kai pega as legendas por /track, então o
# player recebe o mesmo arquivo com essas faixas marcadas como espaço vazio (Void) e com um índice só do vídeo.
# Nada muda no disco nem no tamanho; os outros programas (Kai, ffmpeg, celular) recebem o arquivo original.
_tv_patches = {}


def _vint(b, i, keep=False):
    n, m = 1, 0x80
    while m and not b[i] & m:
        m >>= 1
        n += 1
    if not m:
        raise ValueError("número inválido")
    v = b[i] if keep else b[i] & (m - 1)
    for k in range(1, n):
        v = v << 8 | b[i + k]
    return v, i + n


def _ebml(b, i, end):
    """(id, início, início do conteúdo, fim) de cada elemento."""
    while i < end:
        a = i
        d, i = _vint(b, i, True)
        s, i = _vint(b, i)
        if i + s > end:
            raise ValueError("tamanho inválido")
        yield d, a, i, i + s
        i += s


def _slim_cues(old, x, video):
    """Índice (Cues) só com as entradas do vídeo; o resto do espaço vira Void. None se não compensa."""
    out, total, kept = [], 0, 0
    for d, _, a, b in _ebml(old, x, len(old)):
        if d != 0xBB:
            continue
        when = keep = b""
        for d2, a2, x2, y2 in _ebml(old, a, b):
            if d2 == 0xB3:
                when = old[a2:y2]
            elif d2 == 0xB7:
                total += 1
                if any(e[0] == 0xF7 and int.from_bytes(old[e[2]:e[3]], "big") == video for e in _ebml(old, x2, y2)):
                    keep += old[a2:y2]
                    kept += 1
        if keep:
            body = when + keep
            out.append(b"\xBB" + (1 << 28 | len(body)).to_bytes(4, "big") + body)
    new = b"".join(out)
    new = b"\x1C\x53\xBB\x6B" + (1 << 56 | len(new)).to_bytes(8, "big") + new
    rest = len(old) - len(new) - 9
    if not kept or total - kept < 2000 or rest < 0:
        return None
    return new + b"\xEC" + (1 << 56 | rest).to_bytes(8, "big")


def tv_patches(path):
    """[(posição, bytes)] a trocar no arquivo servido ao player da TV; vazio se não há o que trocar."""
    st = os.stat(path)
    ck = (path, st.st_size, st.st_mtime_ns)
    if ck in _tv_patches:
        return _tv_patches[ck]
    res = []
    try:
        with open(path, "rb") as f:
            b = f.read(1 << 20)
            d, i = _vint(b, 0, True)
            s, i = _vint(b, i)
            if d != 0x1A45DFA3:
                raise ValueError("não é MKV")
            d, i = _vint(b, i + s, True)
            s, base = _vint(b, i)
            if d != 0x18538067:
                raise ValueError("sem segmento")
            num = lambda e: int.from_bytes(b[e[2]:e[3]], "big")  # noqa: E731
            cues_at = video = None
            tracks = False
            p = base
            while p < len(b) - 16 and not tracks:
                d, x = _vint(b, p, True)
                s, x = _vint(b, x)
                if x + s > len(b):
                    break
                if d == 0x114D9B74:  # SeekHead: onde fica o índice
                    for e in _ebml(b, x, x + s):
                        if e[0] == 0x4DBB:
                            q = {k[0]: num(k) for k in _ebml(b, e[2], e[3])}
                            if q.get(0x53AB) == 0x1C53BB6B:
                                cues_at = base + q[0x53AC]
                elif d == 0x1654AE6B:  # Tracks
                    tracks = True
                    for e in _ebml(b, x, x + s):
                        if e[0] == 0xBF:
                            res.append((e[1], b"\xEC"))  # a soma de verificação não valeria mais
                        elif e[0] == 0xAE:
                            q = {k[0]: num(k) for k in _ebml(b, e[2], e[3]) if k[0] in (0xD7, 0x83)}
                            if q.get(0x83) == 17:
                                res.append((e[1], b"\xEC"))
                            elif q.get(0x83) == 1 and video is None:
                                video = q.get(0xD7)
                p = x + s
            if not any(b[a] == 0xAE for a, _ in res):
                res = []  # sem faixas de legenda
            elif cues_at and video is not None:
                f.seek(cues_at)
                h = f.read(16)
                d, x = _vint(h, 0, True)
                s, x = _vint(h, x)
                if d == 0x1C53BB6B and x + s <= 64 << 20:
                    f.seek(cues_at)
                    old = f.read(x + s)
                    new = _slim_cues(old, x, video) if len(old) == x + s else None
                    if new:
                        res.append((cues_at, new))
    except Exception as e:  # noqa: BLE001
        log("arquivo vai inteiro para a TV:", e)
        res = []
    if len(_tv_patches) > 50:
        _tv_patches.clear()
    _tv_patches[ck] = res
    return res


def patched(chunk, at, patches):
    """O trecho do arquivo que começa em `at`, com as trocas que caem nele."""
    out = None
    for a, new in patches:
        lo, hi = max(a, at), min(a + len(new), at + len(chunk))
        if lo < hi:
            if out is None:
                out = bytearray(chunk)
            out[lo - at:hi - at] = new[lo - a:hi - a]
    return chunk if out is None else out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def headers_common(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def send_json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.headers_common()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.headers_common()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def body(self):
        return json.loads(self.raw or b"{}")

    def do_GET(self):
        path = urllib.parse.unquote(self.path.split("?")[0])
        if path in ("/", "/index.html"):
            # Página para acompanhar no próprio PC (atalho "Kai Downloads" no menu de aplicativos).
            try:
                data = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html"), "rb").read()
            except OSError:
                return self.send_json(404, {})
            self.send_response(200)
            self.headers_common()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        if path == "/stremio.json":
            # O que o servidor do Stremio tem aberto agora (filme tocando na TV, medição, testes de fonte).
            try:
                eng = http_json(f"{CONFIG['stremio']}/stats.json", timeout=5) or {}
            except Exception:  # noqa: BLE001
                eng = {}
            cache_dir = os.path.expanduser(os.environ.get("KAI_DL_STREMIO_CACHE", "~/.stremio-server/stremio-cache"))
            out = []
            for h, e in eng.items():
                if not isinstance(e, dict):
                    continue
                disk = 0
                for dirpath, _, files in os.walk(os.path.join(cache_dir, h)):
                    for f in files:
                        try:
                            disk += os.stat(os.path.join(dirpath, f)).st_blocks * 512
                        except OSError:
                            pass
                out.append({"infoHash": h, "name": e.get("name"), "peers": e.get("peers"),
                            "downloadSpeed": e.get("downloadSpeed"), "downloaded": e.get("downloaded"),
                            "files": [{"name": f.get("name"), "length": f.get("length")} for f in e.get("files") or []],
                            "onDisk": disk})
            return self.send_json(200, out)
        # ---- Addon do Stremio (Stremio do PC): o que já está baixado vira uma fonte que toca do disco ----
        if path == "/manifest.json":
            return self.send_json(200, {
                "id": "kai.downloads", "version": VERSION, "name": "Baixados no PC (Kai)",
                "description": "Filmes e episódios já baixados pelo Kai Downloads: tocam direto do disco, com legenda pt-BR.",
                "resources": ["stream", "catalog"], "types": ["movie", "series"], "idPrefixes": ["tt", "kitsu:", "mal:", "anilist:"],
                "catalogs": [{"type": "movie", "id": "kai-baixados", "name": "Baixados no PC"},
                             {"type": "series", "id": "kai-baixados", "name": "Baixados no PC"}],
                "behaviorHints": {"configurable": False}})
        m = re.match(r"^/stream/(movie|series)/(.+)\.json$", path)
        if m:
            base = "http://" + (self.headers.get("Host") or f"127.0.0.1:{CONFIG['port']}")
            sq = lambda k: ""  # noqa: E731
            where = ""
            if self.is_public():
                if client_is_home(self.headers.get("X-Real-IP")):
                    base, where = lan_base(), "🏠 rede de casa"  # vídeo direto, sem sair de casa
                else:
                    base, sq, where = CONFIG["public_base"], signed_query, "🌐 pela internet"
            with lock:
                its = [x for x in state["items"] if x["status"] == "ready" and x.get("videoId") == m.group(2)]
            streams = []
            for it in its:
                q = it.get("quality")
                try:
                    own = bool(pt_tracks(it["file"]))
                except Exception:  # noqa: BLE001
                    own = False
                if own:  # já vai lendo a legenda, para ela estar pronta quando o vídeo abrir
                    threading.Thread(target=self.warm_sub, args=(it,), daemon=True).start()
                aud = ", ".join(a.upper() for a in it.get("audio") or [] if a != "und")
                streams.append({
                    "name": "💾 Baixado\nno PC",
                    # Só "description": o Stremio 5 trata "title" como o mesmo campo e descarta a fonte se vierem os dois.
                    "description": "\n".join(y for y in [where, " · ".join(x for x in [("4K" if q == 2160 else f"{q}p") if q else "",
                                                     ("Áudio " + aud) if aud else "", f"{(it.get('total') or 0) / 1024 ** 3:.1f} GB"] if x)] if y),
                    "url": f"{base}/files/{it['key']}{sq(it['key'])}",
                    "subtitles": [{"id": "kai-ptbr-" + it["key"], "url": f"{base}/subs/{it['key']}.vtt{sq(it['key'])}", "lang": "pob" if own else "por"}],
                    # notWebReady: o Stremio Web converte pelo servidor (MKV/HEVC); o app do PC (mpv) toca direto.
                    "behaviorHints": {"bingeGroup": "kai-baixados", "notWebReady": True}})
            # Gerenciar o download (abre no navegador do aparelho): em casa, direto no PC; fora, pelo endereço público.
            act_base = "http://" + (self.headers.get("Host") or f"127.0.0.1:{CONFIG['port']}")
            if self.is_public():
                act_base = lan_base() if where.startswith("🏠") else CONFIG["public_base"] or act_base
            streams += addon_actions(m.group(1), m.group(2), act_base)
            streams = [{k: v for k, v in x.items() if v is not None} for x in streams]
            return self.send_json(200, {"streams": streams, "cacheMaxAge": 0})
        if path == "/act":
            return self.addon_act()
        m = re.match(r"^/catalog/(movie|series)/kai-baixados(?:/[^/]*)?\.json$", path)
        if m:
            with lock:
                its = sorted((x for x in state["items"] if x["status"] == "ready" and x.get("type") == m.group(1)),
                             key=lambda x: -(x.get("updated") or 0))
            metas, seen = [], set()
            for it in its:
                mid = it.get("metaId") or it.get("videoId")
                if mid in seen:
                    continue
                seen.add(mid)
                metas.append({"id": mid, "type": it["type"], "name": it.get("title"), "poster": it.get("poster")})
            return self.send_json(200, {"metas": metas, "cacheMaxAge": 0})
        if path == "/defaults.json":
            d = defaults()
            acc = account_addons()
            cats = ([a["transportUrl"] for a in acc] or d.get("all")
                    or ["https://v3-cinemeta.strem.io/manifest.json"] + list(d.get("addons") or []))
            n_stream = len([a for a in acc if has_resource(a.get("manifest"), "stream")]) or len(d.get("addons") or [])
            ap = state.get("auto_power") or {}
            return self.send_json(200, {"prefs": d.get("prefs") or {}, "addons": n_stream,
                                        "account": account().get("email"),
                                        "autoPower": bool(ap and ap.get("boot") == boot_id()),
                                        # addons locais (127.0.0.1) não abrem no navegador de outro aparelho
                                        "catalogAddons": [u if "manifest.json" in u else u.rstrip("/") + "/manifest.json"
                                                          for u in cats if not re.search(r"//(127\.|localhost)", u)]})
        if path == "/downloads.json":
            if "visible=1" in urllib.parse.urlparse(self.path).query.split("&"):
                page_seen[0] = time.time()
            with lock:
                items = [public(x) for x in state["items"]]
            return self.send_json(200, {"items": items, "disk": disk_info(), "version": VERSION})
        m = re.match(r"^/files/([0-9a-f]{16})(?:\.\w+|/[^/]+)?$", path)
        if m:
            if self.is_public() and not check_signed(m.group(1), urllib.parse.urlparse(self.path).query):
                return self.send_json(403, {"error": "link expirado"})
            return self.serve_file(m.group(1))
        m = re.match(r"^/(info|seek|stream)/([0-9a-f]{16})$", path)
        if m:
            return self.player_api(m.group(1), m.group(2))
        m = re.match(r"^/subs/([0-9a-f]{16})\.vtt$", path)
        if m:
            if self.is_public() and not check_signed(m.group(1), urllib.parse.urlparse(self.path).query):
                return self.send_json(403, {"error": "link expirado"})
            return self.serve_vtt(m.group(1))
        m = re.match(r"^/track/([0-9a-f]{16})/(\d+)\.ass$", path)
        if m and not self.is_public():
            return self.serve_track(m.group(1), int(m.group(2)))
        if path == "/measure.json" and not self.is_public():
            m = measuring[0]
            if not m or m.id != urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("id", [""])[0]:
                return self.send_json(404, {})
            return self.send_json(200, m.public())
        if path == "/track-seg.ass" and not self.is_public():
            return self.serve_track_segment()
        return self.send_json(404, {})

    def serve_track_segment(self):
        """Trecho (t..t+d s) da legenda embutida n de um vídeo do servidor do Stremio (torrent), em ASS com os
        horários originais. Só lê os trechos perto do ponto que está tocando (os mesmos que o torrent já está
        baixando para o vídeo), então não disputa banda com a reprodução."""
        import subprocess
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        u = (q.get("u") or [""])[0]
        try:
            n, t, d = int((q.get("n") or ["0"])[0]), float((q.get("t") or ["0"])[0]), float((q.get("d") or ["10"])[0])
        except ValueError:
            return self.send_json(400, {})
        # Só vídeos do próprio PC (servidor do Stremio / Kai Downloads): nada de buscar URLs de fora.
        # O endereço é sempre trocado por 127.0.0.1 abaixo: o IP que vier (o do PC, visto pela TV) não importa.
        ports = {urllib.parse.urlparse(CONFIG["stremio"]).port or 11470, CONFIG["port"]}
        mm = re.match(r"^http://[^/:]+:(\d+)(/.*)$", u)
        if not mm or int(mm.group(1)) not in ports or d <= 0 or d > 60:
            return self.send_json(400, {})
        u = f"http://127.0.0.1:{mm.group(1)}{mm.group(2)}"
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", u, "-copyts", "-to", f"{t + d:.3f}",
                            "-map", f"0:s:{n}", "-f", "ass", "pipe:1"], capture_output=True, timeout=120)
        if r.returncode != 0 or not r.stdout:
            return self.send_json(404, {"error": r.stderr.decode("utf-8", "replace")[:200]})
        self.send_response(200)
        self.headers_common()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        body = slim_ass(r.stdout)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve_track(self, key, n):
        """Legenda embutida n (ordem entre as legendas do arquivo) no formato original ASS: o app da TV usa
        a posição ({\\an8} = topo) e o estilo de cada fala, que se perdem na conversão para VTT."""
        import subprocess
        it = find(key)
        p = it and it.get("file")
        if not p or not os.path.exists(p):
            return self.send_json(404, {})
        ck = (p, os.path.getsize(p), n)
        data = _track_cache.get(ck)
        if data is None:
            r = subprocess.run(["ffmpeg", "-v", "error", "-i", p, "-map", f"0:s:{n}", "-f", "ass", "pipe:1"],
                               capture_output=True, timeout=300)
            if r.returncode != 0 or not r.stdout:
                return self.send_json(404, {"error": r.stderr.decode("utf-8", "replace")[:200]})
            data = slim_ass(r.stdout)
            if len(_track_cache) > 20:
                _track_cache.clear()
            _track_cache[ck] = data
        self.send_response(200)
        self.headers_common()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_page(self, data, code=200):
        self.send_response(code)
        self.headers_common()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def addon_act(self):
        """Link aberto pelo addon: primeiro mostra o que vai fazer; só age no toque em "Confirmar" (ok=1)."""
        qs = urllib.parse.urlparse(self.path).query
        q = urllib.parse.parse_qs(qs)
        if not act_check(q):
            return self.send_page(act_page("Link expirado", "Abra o filme de novo no Stremio e toque na opção outra vez."), 403)
        g = lambda k: (q.get(k) or [""])[0]  # noqa: E731
        a, typ, vid, au = g("a"), g("t"), g("id"), g("au")
        if a not in ACT_LABEL or typ not in ("movie", "series") or (a == "add" and au not in ACT_AUDIO):
            return self.send_page(act_page("Pedido inválido", ""), 400)
        key = hashlib.sha1(f"{typ}:{vid}".encode()).hexdigest()[:16]
        it = find(key)
        title, sub = (it or {}).get("title"), (it or {}).get("subtitle")
        if not title and vid.startswith("tt"):
            try:
                p = vid.split(":")
                title = http_json(f"https://v3-cinemeta.strem.io/meta/{typ}/{p[0]}.json", timeout=10)["meta"].get("name")
                sub = f"T{p[1]}E{p[2]}" if len(p) == 3 else None
            except Exception:  # noqa: BLE001
                pass
        name = html.escape(" · ".join(x for x in [title or vid, sub] if x))
        what = ACT_LABEL[a] + (f": {ACT_AUDIO[au].lower()}" if a == "add" else "")
        if g("ok") != "1":
            return self.send_page(act_page(what + "?", name, ("Confirmar", f"act?{qs}&ok=1")))
        try:
            if a == "add":
                if it:
                    return self.send_page(act_page("Já está no PC", f"{name}: {html.escape(str(it.get('message') or it.get('status')))}"))
                queue_from_addon(typ, vid, au)
                msg = "Pedido feito. O PC começa a baixar em instantes; ao reabrir o filme no Stremio aparece o andamento."
            elif not it:
                return self.send_page(act_page("Não está mais no PC", name))
            elif a == "retry":
                update(it, status="queued", message="Na fila")
                wake.set()
                msg = "Voltou para a fila."
            else:  # delete / cancel
                remove_item(it)
                msg = "Pronto. " + ("Download cancelado." if a == "cancel" else "Apagado do PC.") + \
                      " Ao reabrir o filme no Stremio aparecem as opções para baixar de novo."
        except Exception as e:  # noqa: BLE001
            log("erro /act", a, vid, e)
            return self.send_page(act_page("Não deu certo", html.escape(str(e))), 500)
        log("addon:", a, vid, au)
        return self.send_page(act_page("Feito ✔", f"{name}<br><br>{msg}<br><br>Pode voltar ao Stremio."))

    def is_public(self):
        """Pedido que veio pela internet (o nginx do Oracle marca X-Kai-Public: 1)."""
        return self.headers.get("X-Kai-Public") == "1"

    def warm_sub(self, it):
        try:
            file_sub(it)
        except Exception as e:  # noqa: BLE001
            log("legenda do arquivo falhou:", e)

    def serve_vtt(self, key):
        """Legenda pt-BR em WebVTT, para o player da página e o Stremio: a do arquivo ou, sem ela, a da IA."""
        it = find(key)
        if not it:
            return self.send_json(404, {})
        own = None
        try:
            own = file_sub(it)
        except Exception as e:  # noqa: BLE001
            log("legenda do arquivo falhou:", e)
        try:
            srt = None if own else ia_srt(it)
            if not own and srt is None:
                return self.send_json(404, {})
        except Exception as e:  # noqa: BLE001
            log("legenda vtt falhou:", e)
            return self.send_json(404, {})
        # ?offset=S: o vídeo convertido em tempo real começa em S (salto); a legenda anda junto.
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        off = float((q.get("offset") or ["0"])[0] or 0)

        def ts(sec):
            ms = int(round(sec * 1000))
            return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"

        def sec(h, m, s, ms):
            return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

        cues = [f"{ts(max(0, a - off))} --> {ts(b - off)}{' line:5%' if top else ''}\n{text}"
                for a, b, text, top in own or [] if b > off]
        for block in [] if own else re.split(r"\n\s*\n", srt.replace("\r\n", "\n").lstrip("﻿").strip()):
            m = re.search(r"(\d+):(\d\d):(\d\d)[,.](\d\d\d)\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d\d\d)", block)
            if not m:
                continue
            a, b = sec(*m.groups()[:4]) - off, sec(*m.groups()[4:]) - off
            if b <= 0:
                continue
            text = block[m.end():].strip("\n")
            cues.append(f"{ts(max(0, a))} --> {ts(b)}\n{text}")
        vtt = "WEBVTT\n\n" + "\n\n".join(cues) + "\n"
        data = vtt.encode("utf-8")
        self.send_response(200)
        self.headers_common()
        self.send_header("Content-Type", "text/vtt; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_HEAD(self):
        m = re.match(r"^/files/([0-9a-f]{16})(?:\.\w+|/[^/]+)?$", urllib.parse.unquote(self.path.split("?")[0]))
        if m:
            if self.is_public() and not check_signed(m.group(1), urllib.parse.urlparse(self.path).query):
                return self.send_json(403, {})
            return self.serve_file(m.group(1), head=True)
        self.send_json(404, {})

    def player_api(self, kind, key):
        it = find(key)
        if not it or it.get("status") != "ready" or not it.get("file") or not os.path.exists(it["file"]):
            return self.send_json(404, {})
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        t = float((q.get("t") or ["0"])[0] or 0)
        try:
            if kind == "info":
                mi = media_info(it)
                return self.send_json(200, {"duration": mi["duration"], "direct": mi["direct"]})
            if kind == "seek":
                return self.send_json(200, {"start": keyframe_before(it["file"], t)})
            return self.stream(it, t)
        except Exception as e:  # noqa: BLE001
            log("player:", e)
            return self.send_json(500, {"error": str(e)})

    def stream(self, it, t):
        """MP4 fragmentado a partir de t (um quadro-chave): vídeo copiado, áudio AAC estéreo."""
        import subprocess
        mi = media_info(it)
        cmd = ["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", it["file"], "-map", "0:v:0", "-map", f"0:a:{mi['aidx']}?",
               "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "192k"]
        if mi.get("vcodec") == "hevc":
            cmd += ["-tag:v", "hvc1"]
        cmd += ["-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        active_streams[0] += 1
        try:
            self.send_response(200)
            self.headers_common()
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                chunk = proc.stdout.read(256 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # o navegador fechou (saltou para outro ponto ou parou)
        finally:
            active_streams[0] -= 1
            proc.kill()
            proc.wait()

    def serve_file(self, key, head=False):
        it = find(key)
        p = it and it.get("file")
        if not p or not os.path.exists(p):
            return self.send_json(404, {})
        fname = nice_filename(it, os.path.splitext(p)[1])
        # ?dl=1 (botão "Salvar" da página): versão para o celular, com as legendas limpas + PT-BR IA.
        dl = "dl=1" in urllib.parse.urlparse(self.path).query.split("&")
        if dl:
            try:
                p = build_mobile(it)
                fname = os.path.splitext(fname)[0] + ".mkv"
            except Exception as e:  # noqa: BLE001
                log("versão para o celular falhou, vai o original:", e)
        size = os.path.getsize(p)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m:
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            elif m.group(2):
                start = max(0, size - int(m.group(2)))
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        self.send_response(206 if m else 200)
        self.headers_common()
        self.send_header("Content-Type", "video/x-matroska" if p.endswith(".mkv") else "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        # Nome ao salvar (botão "Salvar" da página, download pelo navegador): "Série T1E01 - Episódio.mkv".
        # "inline" mantém o vídeo tocando normalmente nos players.
        ascii_name = unicodedata.normalize("NFKD", fname).encode("ascii", "ignore").decode().replace('"', "")
        if dl:
            # Só o formato simples: o app do Home Assistant (Android, URLUtil.guessFileName) só reconhece
            # 'attachment; filename="..."' no fim do cabeçalho; com filename* junto, caía no nome do link.
            self.send_header("Content-Disposition", f'attachment; filename="{ascii_name}"')
        else:
            self.send_header("Content-Disposition", f"inline; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(fname)}")
        self.send_header("Content-Length", str(end - start + 1))
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head:
            return
        # O player da LG se apresenta como "GStreamer ... LG NetCast.TV" ou, no app web, com o nome do navegador ("Web0S").
        patches = tv_patches(p) if p.endswith(".mkv") and not dl and re.search("LG NetCast|Web0S", self.headers.get("User-Agent") or "") else []
        active_streams[0] += 1
        with open(p, "rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(1024 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(patched(chunk, end + 1 - left, patches) if patches else chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                active_streams[0] -= 1

    def do_POST(self):
        # Lê sempre o corpo: o que sobra na conexão estraga o próximo pedido ("Unsupported method ('{}GET')").
        self.raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = urllib.parse.unquote(self.path.split("?")[0])
        try:
            if path == "/downloads":
                b = self.body()
                if b.get("addons"):
                    # Pedido da TV: lembra os addons (e as preferências) para os pedidos feitos pela página.
                    with lock:
                        old = state.get("defaults") or {}
                        state["defaults"] = {"addons": b["addons"], "prefs": b.get("prefs") or {},
                                             # todos os addons da conta (catálogos da tela inicial da TV)
                                             "all": b.get("allAddons") or old.get("all") or []}
                else:
                    d = defaults()
                    # Pedido da página: addons de fontes da conta (se logada); senão os do último pedido da TV.
                    acc = [a["transportUrl"] for a in account_addons() if has_resource(a.get("manifest"), "stream")
                           and not re.search(r"//(127\.|localhost)", a["transportUrl"])]
                    b["addons"] = acc or d.get("addons")
                    if not b["addons"]:
                        return self.send_json(400, {"error": "Entre na sua conta Stremio aqui na página (ou faça um pedido pela TV) para o PC conhecer os addons de fontes."})
                    b["prefs"] = {**(d.get("prefs") or {}), **(b.get("prefs") or {})}
                added = []
                for v in b.get("videos") or []:
                    vid = v.get("videoId") or b.get("metaId")
                    key = hashlib.sha1(f"{b.get('type')}:{vid}".encode()).hexdigest()[:16]
                    if find(key):
                        continue
                    item = {"key": key, "type": b.get("type"), "metaId": b.get("metaId"), "videoId": vid,
                            "title": b.get("title"), "subtitle": v.get("subtitle"), "poster": b.get("poster"),
                            "season": v.get("season"), "episode": v.get("episode"), "prefs": b.get("prefs") or {},
                            "addons": b.get("addons") or [], "status": "queued", "message": "Na fila",
                            "created": time.time(), "updated": time.time()}
                    with lock:
                        state["items"].append(item)
                    added.append(key)
                save_state()
                wake.set()
                return self.send_json(200, {"added": added})
            if path == "/measure" and not self.is_public():
                b = self.body()
                try:
                    new = Measure(measure_sources(b), b.get("parallel"))
                except (ValueError, TypeError, AttributeError) as e:
                    return self.send_json(400, {"error": str(e)})
                with lock:
                    old, measuring[0] = measuring[0], new
                return self.send_json(200, new.start(old).public())
            if path == "/measure/stop" and not self.is_public():
                b = self.body()
                if measuring[0]:
                    measuring[0].halt(b.get("id"), str(b.get("keep") or "").lower())
                return self.send_json(200, {"ok": True})
            if path == "/account/login":
                b = self.body()
                try:
                    account_login(str(b.get("email") or "").strip(), str(b.get("password") or ""))
                except Exception as e:  # noqa: BLE001
                    return self.send_json(401, {"error": str(e)})
                return self.send_json(200, {"ok": True, "account": account().get("email"), "addons": len(account_addons())})
            if path == "/account/logout":
                if os.path.exists(ACCOUNT_FILE):
                    os.remove(ACCOUNT_FILE)
                _addons_cache.update(at=0, list=None)
                return self.send_json(200, {"ok": True})
            if path == "/wake":
                # Chamado por quem ligou o PC automaticamente. Só vale logo depois do boot (senão alguém já
                # estava usando o PC e ele não deve desligar sozinho).
                if uptime() < 900:
                    with lock:
                        state["auto_power"] = {"boot": boot_id(), "at": time.time()}
                    save_state()
                    log("PC ligado automaticamente: desliga sozinho quando ficar sem uso")
                    return self.send_json(200, {"autoPower": True})
                return self.send_json(200, {"autoPower": False})
            m = re.match(r"^/downloads/([0-9a-f]{16})/(delete|retry)$", path)
            if m:
                it = find(m.group(1))
                if not it:
                    return self.send_json(404, {})
                if m.group(2) == "delete":
                    remove_item(it)
                else:
                    update(it, status="queued", message="Na fila")
                    wake.set()
                return self.send_json(200, {"ok": True, "disk": disk_info()})
            return self.send_json(404, {})
        except Exception as e:  # noqa: BLE001
            log("erro POST", path, e)
            return self.send_json(500, {"error": str(e)})


if __name__ == "__main__":
    load_state()
    save_state()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=power_worker, daemon=True).start()
    threading.Thread(target=tv_worker, daemon=True).start()
    log(f"Kai Downloads v{VERSION} na porta {CONFIG['port']}, pasta {CONFIG['dir']}, limite {CONFIG['limit'] / 1024 ** 3:.0f} GB")
    ThreadingHTTPServer(("0.0.0.0", CONFIG["port"]), Handler).serve_forever()
