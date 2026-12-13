"""Stremio Kai no Windows: inicia e mantém rodando, sem janela, o servidor do Stremio (com as correções para a TV),
o kai-downloads e, se instalado, o legendas-ia. Equivale aos serviços do systemd no Linux.

Instalado pelo install-windows.ps1 em %LOCALAPPDATA%\\StremioKai e iniciado por uma tarefa agendada no logon,
com pythonw.exe (sem console). Todos os processos filhos ficam num "job" do Windows: se este iniciador for
encerrado (Agendador de Tarefas, desinstalação), o Windows encerra os filhos junto.

Pastas (dentro de %LOCALAPPDATA%\\StremioKai):
  stremio-service\\  server.js e stremio-runtime.exe do Stremio Service oficial
  server\\           pasta do servidor (APP_PATH): configurações, cache dos torrents, server-patched.js
  dados\\            estado dos downloads, conta, configurações (kai.env) - mantida ao desinstalar
  logs\\             um .log por serviço
"""
import ctypes
import ctypes.wintypes as wt
import json
import msvcrt
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "dados")
LOGS = os.path.join(BASE, "logs")
SERVER = os.path.join(BASE, "server")
CREATE_NO_WINDOW = 0x08000000
LOG_MAX = 5 * 1024 * 1024


def log(msg):
    with open(os.path.join(LOGS, "launcher.log"), "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def read_env(path):
    """KEY=VALUE por linha (mesmo formato do EnvironmentFile do systemd); # comenta."""
    env = {}
    try:
        for line in open(path, encoding="utf-8-sig"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return env


# ---------- job do Windows: filhos morrem junto com o iniciador ----------
class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]


class BASIC_LIMIT(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]


class EXTENDED_LIMIT(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", BASIC_LIMIT), ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


def make_job():
    k32 = ctypes.windll.kernel32
    k32.CreateJobObjectW.restype = wt.HANDLE
    job = k32.CreateJobObjectW(None, None)
    info = EXTENDED_LIMIT()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k32.SetInformationJobObject(wt.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))
    return job


JOB = make_job()


def python_console():
    """python.exe ao lado do pythonw.exe: os serviços rodam com um console escondido (CREATE_NO_WINDOW), e o
    ffmpeg que eles abrem herda esse console, sem abrir janela."""
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "python.exe")
    return cand if os.path.exists(cand) else exe


def find_ffmpeg(name):
    return shutil.which(name) or os.path.join(BASE, "stremio-service", name + ".exe")


def keep_running(name, make_cmd, env, cwd):
    """Roda o serviço; se parar, espera e roda de novo (como Restart=on-failure)."""
    delay = 5
    while True:
        path = os.path.join(LOGS, name + ".log")
        try:
            if os.path.getsize(path) > LOG_MAX:
                os.replace(path, path + ".old")
        except OSError:
            pass
        started = time.time()
        try:
            cmd = make_cmd()
            with open(path, "ab") as out:
                p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
                ctypes.windll.kernel32.AssignProcessToJobObject(wt.HANDLE(JOB), wt.HANDLE(int(p._handle)))
                log(f"{name}: iniciado (pid {p.pid})")
                code = p.wait()
            log(f"{name}: parou (código {code})")
        except Exception as e:  # noqa: BLE001 - qualquer falha: registra e tenta de novo
            log(f"{name}: falhou ao iniciar: {e!r}")
        delay = 5 if time.time() - started > 120 else min(delay * 2, 120)
        time.sleep(delay)


def stremio_cmd():
    sys.path.insert(0, BASE)
    import patch_server
    src = os.path.join(BASE, "stremio-service", "server.js")
    dst = os.path.join(SERVER, "server-patched.js")
    n = patch_server.patch(src, dst)
    log(f"stremio-server: {n} de {len(patch_server.PATCHES)} correções aplicadas")
    return [os.path.join(BASE, "stremio-service", "stremio-runtime.exe"), dst]


def tune_stremio():
    """Limite de 8 conexões por torrent (com o padrão, 55, o roteador lota e a internet da casa fica lenta)."""
    for _ in range(60):
        try:
            cur = json.load(urllib.request.urlopen("http://127.0.0.1:11470/settings", timeout=3))
            vals = cur.get("values") or cur
            if vals.get("btMaxConnections") != 8:
                req = urllib.request.Request("http://127.0.0.1:11470/settings", data=b'{"btMaxConnections":8}',
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=5).read()
                log("stremio-server: limite de 8 conexões por torrent aplicado")
            return
        except Exception:  # noqa: BLE001 - servidor ainda subindo
            time.sleep(2)


def main():
    for d in (DATA, LOGS, SERVER):
        os.makedirs(d, exist_ok=True)
    lock = open(os.path.join(DATA, "launcher.lock"), "w")
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return  # já tem um iniciador rodando
    log("iniciador ligado")

    base_env = dict(os.environ)
    base_env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    ff, fp = find_ffmpeg("ffmpeg"), find_ffmpeg("ffprobe")
    base_env["PATH"] = os.path.dirname(ff) + os.pathsep + base_env.get("PATH", "")
    base_env.update({
        "APP_PATH": SERVER, "FFMPEG_BIN": ff, "FFPROBE_BIN": fp,
        "KAI_DL_STATE": os.path.join(DATA, "kai-downloads", "state.json"),
        "KAI_DL_STREMIO_CACHE": os.path.join(SERVER, "stremio-cache"),
        "LEGENDAS_IA_CACHE": os.path.join(DATA, "legendas-ia-cache"),
        "LEGENDAS_IA_GEMINI_KEY": os.path.join(DATA, "gemini.key"),
        "LEGENDAS_IA_STREMIO_CACHE": os.path.join(SERVER, "stremio-cache"),
    })
    base_env.update(read_env(os.path.join(DATA, "kai.env")))
    py = python_console()

    services = [("stremio-server", stremio_cmd, SERVER)]
    dl = os.path.join(BASE, "kai-downloads", "kai_downloads.py")
    if os.path.exists(dl):
        services.append(("kai-downloads", lambda: [py, dl], os.path.dirname(dl)))
    ia = os.path.join(BASE, "legendas-ia", "legendas_ia.py")
    if os.path.exists(ia):
        services.append(("legendas-ia", lambda: [py, ia], os.path.dirname(ia)))

    for name, cmd, cwd in services:
        threading.Thread(target=keep_running, args=(name, cmd, base_env, cwd), daemon=True).start()
    threading.Thread(target=tune_stremio, daemon=True).start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        os.makedirs(LOGS, exist_ok=True)
        log(f"iniciador falhou: {e!r}")
        raise
