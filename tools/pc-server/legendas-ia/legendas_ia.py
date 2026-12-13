#!/usr/bin/env python3
"""Legendas PT-BR (IA no PC): addon de legendas do Stremio que traduz a legenda em inglês com modelos locais (Ollama).

Para filmes/séries sem legenda em português do Brasil. Quando o app pede legendas:
  1. busca as legendas em inglês no OpenSubtitles v3 (a mais baixada primeiro);
  2. em segundo plano, por etapas:
     a. glossário + resumo: lê a legenda inteira em partes e anota personagens (com gênero), nomes/apelidos,
        profissões usadas como nome e o tom do filme;
     b. rascunho rápido (modelo pequeno), em lotes com as falas anteriores e seguintes + glossário;
     c. revisão (modelo grande): refaz cada lote olhando o inglês, o rascunho, o contexto e o glossário —
        corrige erros, inglês que sobrou, expressões idiomáticas e trocadilhos;
     d. checagem: fala com inglês sobrando, caracteres estranhos ou igual ao original é refeita sozinha;
  3. devolve na hora uma legenda "pob" cuja URL serve o melhor que já existe (revisado > rascunho > inglês).
O app (Kai Timeworn) consulta /status e recarrega a legenda enquanto o trabalho não termina.
Traduções prontas ficam em cache (~/.cache/legendas-ia) e saem instantâneas nas próximas vezes.

Só biblioteca padrão. Configuração por variáveis de ambiente (ver CONFIG abaixo).
"""
import hashlib
import json
import os
import queue
import subprocess
import sys
import re
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG = {
    "port": int(os.environ.get("LEGENDAS_IA_PORT", "11480")),
    "ollama": os.environ.get("LEGENDAS_IA_OLLAMA", "http://127.0.0.1:11434"),
    "draft_model": os.environ.get("LEGENDAS_IA_MODEL", "gemma3:4b"),
    # Modelo grande para a revisão (vazio = sem revisão). Não cabe todo na GPU de 6 GB: parte roda na CPU, é lento.
    "refine_model": os.environ.get("LEGENDAS_IA_REFINE_MODEL", "gemma3:12b"),
    "opensubtitles": "https://opensubtitles-v3.strem.io",
    "cache": os.path.expanduser(os.environ.get("LEGENDAS_IA_CACHE", "~/.cache/legendas-ia")),
    "batch": int(os.environ.get("LEGENDAS_IA_BATCH", "10")),
    "context_before": 5,
    "context_after": 5,
    "glossary_chunk": 180,
    "num_ctx": 8192,
    # Gemini (nuvem, cota grátis do AI Studio): com chave, faz glossário + tradução final em trechos grandes.
    # Sem chave ou sem cota, o trabalho segue com os modelos locais.
    "gemini_key_file": os.path.expanduser(os.environ.get("LEGENDAS_IA_GEMINI_KEY", "~/.config/legendas-ia/gemini.key")),
    "gemini_models": [m for m in os.environ.get(
        "LEGENDAS_IA_GEMINI_MODELS", "gemini-3.8-flash,gemini-3.7-flash,gemini-3-flash-preview,gemini-flash-latest").split(",") if m],
    "cloud_batch": 80,
    "cloud_context": 15,
    # Revisão de trocadilhos pelo Gemini depois da tradução. A cota grátis é de ~20 pedidos/dia por modelo,
    # então vai o filme inteiro num pedido só (trechos de até 2500 falas).
    "puns_chunk": 1500,  # falas por pedido ao achar trocadilhos (só inglês: cabe no limite do agy)
    "puns_fix_batch": 40,  # casos por pedido ao consertar/conferir
    "puns_models": [m for m in os.environ.get(
        "LEGENDAS_IA_PUNS_MODELS", "gemini-3.8-flash,gemini-3.7-flash,gemini-3-flash-preview").split(",") if m],
    # Antigravity CLI (agy, logado na conta Google AI Pro): vai na frente da API grátis. Usa a mesma cota do
    # Antigravity interativo, então para quando sobrar menos que a reserva (em %) e deixa o resto para você.
    "agy": os.path.expanduser(os.environ.get("LEGENDAS_IA_AGY", "~/.gemini/bin/agy")),
    "agy_model": os.environ.get("LEGENDAS_IA_AGY_MODEL", "gemini-4-neon-medium"),
    "agy_reserve_weekly": int(os.environ.get("LEGENDAS_IA_AGY_RESERVE_WEEKLY", "30")),
    "agy_reserve_5h": int(os.environ.get("LEGENDAS_IA_AGY_RESERVE_5H", "25")),
    "agy_puns_model": os.environ.get("LEGENDAS_IA_AGY_PUNS_MODEL", "gemini-4-neon-high"),  # achar/consertar trocadilhos
    # Cache do servidor do Stremio: o app mostra quais fontes já estão (em parte) baixadas no PC.
    "stremio_cache": os.path.expanduser(os.environ.get("LEGENDAS_IA_STREMIO_CACHE", "~/.stremio-server/stremio-cache")),
}
VERSION = "2.3.0"
UA = "Mozilla/5.0 (legendas-ia)"
os.makedirs(CONFIG["cache"], exist_ok=True)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------- SRT ----------
TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def decode(raw):
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def parse_srt(text):
    cues = []
    for block in re.split(r"\r?\n\s*\r?\n", text.strip()):
        lines = [l for l in block.splitlines() if l.strip()]
        for i, l in enumerate(lines):
            if TIME.search(l):
                body = "\n".join(lines[i + 1:]).strip()
                if body:
                    cues.append({"time": l.strip(), "text": body})
                break
    return cues


def best_text(job, i):
    for key in ("refined", "translated"):
        arr = job.get(key) or []
        if i < len(arr) and arr[i]:
            return arr[i]
    return job["cues"][i]["text"]


def build_srt(job):
    return "\n".join(f"{i + 1}\n{c['time']}\n{best_text(job, i)}\n" for i, c in enumerate(job["cues"]))


# ---------- Ollama ----------
_perf_lock = threading.Lock()
_perf_users = 0


def perf_mode(verb):
    """Turbo do processador no Linux (unidade opcional kai-perf@ia); em outros sistemas não faz nada."""
    if os.name == "nt" or sys.platform == "darwin":
        return
    try:
        subprocess.run(["systemctl", "--user", verb, "kai-perf@ia"], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


class LocalAI:
    """Enquanto a IA local trabalha, pede desempenho ao GameMode (kai-perf@ia: liga o turbo do processador)."""

    def __enter__(self):
        global _perf_users
        with _perf_lock:
            _perf_users += 1
            if _perf_users == 1:
                perf_mode("start")

    def __exit__(self, *a):
        global _perf_users
        with _perf_lock:
            _perf_users -= 1
            if _perf_users == 0:
                perf_mode("stop")


def chat(model, system, user, max_tokens, as_json=True):
    payload = {
        "model": model,
        "stream": False,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        # num_predict: teto da resposta. Às vezes o modelo entra em loop gerando milhares de tokens;
        # com o teto o JSON vem cortado, a validação falha e o lote é dividido.
        "options": {"temperature": 0.2, "num_ctx": CONFIG["num_ctx"], "num_predict": max_tokens, "repeat_penalty": 1.15},
    }
    if as_json:
        payload["format"] = "json"
    if model.startswith("qwen3"):
        payload["think"] = False
    req = urllib.request.Request(CONFIG["ollama"] + "/api/chat", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with LocalAI(), urllib.request.urlopen(req, timeout=900) as r:
        return json.loads(r.read())["message"]["content"]


class CloudUnavailable(Exception):
    """Sem chave, sem cota ou fora do ar: o job segue com os modelos locais."""


def gemini_key():
    try:
        return open(CONFIG["gemini_key_file"], encoding="utf-8").read().strip()
    except OSError:
        return ""


_agy = {"checked": 0.0, "ok": False}
_agy_lock = threading.Lock()


def agy_ok():
    """agy instalado, logado e com cota acima da reserva (consulta 'agy usage' no máximo a cada 10 min)."""
    if not CONFIG["agy_model"] or not os.path.exists(CONFIG["agy"]):
        return False
    with _agy_lock:
        if time.time() - _agy["checked"] < 600:
            return _agy["ok"]
        left = {}
        try:
            out = subprocess.run([CONFIG["agy"], "usage"], capture_output=True, text=True, timeout=60,
                                 cwd=agy_dir()).stdout
            family = "Gemini" if CONFIG["agy_model"].startswith("gemini") else "Claude"  # cada família tem sua cota
            for line in out.splitlines():
                p = line.split("\t")
                if len(p) >= 3 and p[0].startswith(family) and p[2].strip().rstrip("%").isdigit():
                    left["semana" if "Weekly" in p[1] else "5h"] = int(p[2].strip().rstrip("%"))
        except (OSError, subprocess.SubprocessError):
            pass
        ok = (left.get("semana", -1) >= CONFIG["agy_reserve_weekly"] and left.get("5h", -1) >= CONFIG["agy_reserve_5h"])
        if ok != _agy["ok"] or not _agy["checked"]:
            log(f"agy {'disponível' if ok else 'fora'} (cota restante: {left or 'sem login/sem resposta'})")
        _agy.update(checked=time.time(), ok=ok)
        return ok


def agy_dir():
    d = os.path.join(CONFIG["cache"], "agy-work")  # pasta vazia: o agente não tem arquivos para mexer
    os.makedirs(d, exist_ok=True)
    return d


def agy_chat(system, user, as_json=True, timeout=300, model=None):
    prompt = (system + "\n\nResponda direto com o resultado pedido, sem usar ferramentas, comandos ou arquivos."
              + ("\nA resposta é só o JSON, sem ``` nem texto em volta." if as_json else "") + "\n\n" + user)
    if len(prompt.encode()) > 120_000:
        raise CloudUnavailable("prompt grande demais para o agy")
    try:
        r = subprocess.run([CONFIG["agy"], f"--print={prompt}", "--model", model or CONFIG["agy_model"], "--sandbox",
                            "--disable-slash-commands", "--output-format", "json", "--print-timeout", f"{timeout}s"],
                           capture_output=True, text=True, timeout=timeout + 60, cwd=agy_dir())
        line = next((l for l in reversed(r.stdout.splitlines()) if l.startswith("{")), "")
        data = json.loads(line) if line else {"error": r.stderr.strip()[:200]}
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        data = {"error": str(e)}
    if data.get("status") != "SUCCESS":
        with _agy_lock:  # sem login/cota/erro: fica fora até a próxima checagem de cota
            _agy.update(checked=time.time(), ok=False)
        raise CloudUnavailable(f"agy: {data.get('error') or 'falhou'}")
    text = data.get("response", "").strip()
    if as_json:
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    u = data.get("usage") or {}
    log(f"agy {model or CONFIG['agy_model']}: {u.get('input_tokens')}+{u.get('output_tokens')} tokens,"
        f" {data.get('duration_seconds', 0):.0f} s")
    return text


def cloud_available():
    return bool(gemini_key()) or agy_ok()


def gemini_chat(system, user, as_json=True, models=None, timeout=300, agy_model=None):
    if agy_ok():
        try:
            return agy_chat(system, user, as_json, timeout, agy_model)
        except CloudUnavailable as e:
            log(f"{e}; usando a API do Gemini")
    key = gemini_key()
    if not key:
        raise CloudUnavailable("sem chave")
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 32768},
    }
    if as_json:
        body["generationConfig"]["responseMimeType"] = "application/json"
    last = None
    for model in models or CONFIG["gemini_models"]:
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": key})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        except urllib.error.HTTPError as e:
            last = f"{model}: HTTP {e.code}"
            if e.code in (429, 403, 404, 500, 503):
                continue  # cota/modelo indisponível: tenta o próximo
            raise
        except (urllib.error.URLError, TimeoutError, KeyError, IndexError) as e:
            last = f"{model}: {e}"
            continue
    raise CloudUnavailable(last or "falhou")


def numbered(lines):
    return json.dumps({str(i + 1): l for i, l in enumerate(lines)}, ensure_ascii=False)


def parse_numbered(content, n):
    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError("resposta não é objeto")
    keys = [str(i + 1) for i in range(n)]
    if sorted(data.keys(), key=lambda k: (len(k), k)) != keys:
        raise ValueError("números não batem: " + ",".join(list(data.keys())[:12]))
    return [str(data[k]).strip() for k in keys]


# ---------- Checagem de qualidade ----------
EN_WORDS = re.compile(r"\b(the|and|you|are|is|was|what|that|this|with|have|your|don't|i'm|it's|of|to|not|for|just|but)\b", re.I)
WEIRD = re.compile(r"[^\s\w.,;:!?¿¡'\"“”‘’()\[\]<>/\\\-–—…*#%&+=@$ºª°♪~]", re.UNICODE)
NON_PT_LETTERS = re.compile(r"[^\x00-\x7FÀ-ÿ\s.,;:!?'\"“”‘’()\[\]<>/\-–—…♪]")


def looks_bad(en, pt):
    """Fala que provavelmente saiu errada: vale refazer."""
    p = re.sub(r"<[^>]+>", "", pt).strip()
    e = re.sub(r"<[^>]+>", "", en).strip()
    if not p:
        return True
    if NON_PT_LETTERS.search(p):  # ex.: "ých", caracteres de outros alfabetos
        return True
    words = re.findall(r"[A-Za-z']+", e)
    if len(words) >= 3 and p.lower() == e.lower():  # não traduziu
        return True
    if len(EN_WORDS.findall(p)) >= 2:  # sobrou inglês
        return True
    if re.search(r"\w\*{2,}", p):  # palavrão censurado com asteriscos ("f****o")
        return True
    # Palavra comum do inglês (minúscula, 4+ letras, não é nome) copiada igual na tradução: "Os *barm cakes*".
    en_common = {w for w in re.findall(r"\b[a-z][a-z']{3,}\b", e)} - PT_OVERLAP
    p_words = {w.lower() for w in re.findall(r"[A-Za-zÀ-ÿ']+", p)}
    if en_common & p_words:
        return True
    return False


# Palavras que existem igual nos dois idiomas (não contam como "inglês que sobrou").
PT_OVERLAP = {"real", "hotel", "normal", "animal", "final", "total", "local", "legal", "sinal", "metal", "cereal",
              "casual", "radio", "drama", "zero", "piano", "virus", "fatal", "rural", "moral", "festival"}


# ---------- Glossário e resumo ----------
GLOSSARY_PROMPT = (
    "Você prepara a tradução de um filme para legendas em português do Brasil. Recebe um trecho das falas em inglês. "
    "Responda SOMENTE um JSON {\"resumo\": \"2-3 frases sobre o que acontece no trecho\", \"termos\": [{\"en\": "
    "\"termo em inglês\", \"pt\": \"como traduzir\", \"nota\": \"quem/o que é; gênero (homem/mulher) se for pessoa\"}]}. "
    "Em termos, liste personagens, nomes e apelidos, profissões usadas como nome (ex.: Fisherwoman = Pescadora), "
    "lugares, objetos importantes, palavras inventadas ou de dialeto e gírias/expressões com duplo sentido "
    "(ex.: 'bun in the oven' = gravidez). No máximo 15 termos."
)
SYNOPSIS_PROMPT = (
    "Junte estes resumos parciais de um filme num resumo único de no máximo 6 frases, em português, dizendo o "
    "gênero/tom do filme, onde se passa, os personagens principais e o enredo. Responda só com o texto."
)


def build_glossary(job):
    cues = job["cues"]
    size = CONFIG["glossary_chunk"]
    summaries, terms = [], {}
    for start in range(0, len(cues), size):
        text = "\n".join(c["text"].replace("\n", " ") for c in cues[start:start + size])
        try:
            data = json.loads(chat(CONFIG["draft_model"], GLOSSARY_PROMPT, text, 1200))
            if data.get("resumo"):
                summaries.append(str(data["resumo"]))
            for t in data.get("termos") or []:
                en = str(t.get("en", "")).strip()
                if en and en.lower() not in terms:
                    terms[en.lower()] = {"en": en, "pt": str(t.get("pt", "")).strip(), "nota": str(t.get("nota", "")).strip()}
        except Exception as e:  # noqa: BLE001
            log("glossário: trecho falhou:", e)
    synopsis = ""
    if summaries:
        try:
            synopsis = chat(CONFIG["draft_model"], SYNOPSIS_PROMPT, "\n".join(summaries), 400, as_json=False).strip()
        except Exception as e:  # noqa: BLE001
            log("resumo falhou:", e)
            synopsis = " ".join(summaries)[:1200]
    job["synopsis"] = synopsis
    job["glossary"] = list(terms.values())[:60]
    log(f"glossário pronto: {len(job['glossary'])} termos")


def build_glossary_cloud(job):
    """Gemini lê a legenda inteira de uma vez (cabe no contexto dele) e faz resumo + glossário."""
    text = "\n".join(c["text"].replace("\n", " ") for c in job["cues"])
    prompt = GLOSSARY_PROMPT.replace("um trecho das falas", "TODAS as falas").replace("No máximo 15 termos.", "No máximo 60 termos.") \
        .replace("2-3 frases sobre o que acontece no trecho", "até 6 frases: gênero/tom, onde se passa, personagens principais e enredo")
    data = json.loads(gemini_chat(prompt, text))
    job["synopsis"] = str(data.get("resumo", "")).strip()
    job["glossary"] = [{"en": str(t.get("en", "")).strip(), "pt": str(t.get("pt", "")).strip(), "nota": str(t.get("nota", "")).strip()}
                       for t in (data.get("termos") or []) if t.get("en")][:60]
    log(f"glossário (Gemini) pronto: {len(job['glossary'])} termos")


def glossary_text(job):
    parts = []
    if job.get("synopsis"):
        parts.append("SOBRE O FILME: " + job["synopsis"])
    if job.get("glossary"):
        parts.append("GLOSSÁRIO (use sempre estas traduções):\n" + "\n".join(
            f"- {t['en']} = {t['pt']}" + (f" ({t['nota']})" if t.get("nota") else "") for t in job["glossary"]))
    return "\n\n".join(parts)


# ---------- Rascunho e revisão ----------
STYLE = (
    "Português do Brasil como legenda profissional brasileira: linguagem natural, 'você/vocês', sem exagerar em "
    "gírias (só onde o original usa), mantendo o tom de cada fala. Expressões idiomáticas, trocadilhos e piadas "
    "devem virar equivalentes que façam sentido e graça em português (adapte, não traduza ao pé da letra). "
    "Num trocadilho ou mal-entendido, a fala em português precisa permitir as DUAS leituras, como no original "
    "(ex.: 'I got buns in the oven' = pão no forno E gravidez -> 'Tô com um pãozinho no forno'); nunca escolha só "
    "um dos sentidos, senão a piada da fala seguinte perde o sentido. "
    "Não suavize nem censure palavrões, ofensas ou sexo: traduza com a mesma intensidade do original. "
    "Mantenha nomes próprios, tags como <i> e quebras de linha (\\n). Nunca deixe palavras em inglês."
)
DRAFT_PROMPT = (
    "Você traduz legendas de filmes do inglês para o português do Brasil. " + STYLE + "\n"
    "Recebe as falas a traduzir numeradas, por exemplo {\"1\": \"Hi.\", \"2\": \"Where are you going?\"}, e responde "
    "SOMENTE um JSON com os MESMOS números e cada fala traduzida no número dela, por exemplo "
    "{\"1\": \"Oi.\", \"2\": \"Aonde você vai?\"}. Nunca junte nem divida falas: uma tradução por número.\n"
    "ANTES de traduzir, procure no trecho trocadilhos, duplos sentidos, expressões idiomáticas e mal-entendidos "
    "entre personagens (muitas vezes a fala seguinte reage a um duplo sentido). Para cada um, escolha uma "
    "expressão em português que preserve o mesmo jogo de palavras, e ajuste as falas seguintes para a reação "
    "continuar fazendo sentido."
)
REFINE_PROMPT = (
    "Você é revisor de legendas em português do Brasil. Recebe falas em inglês numeradas e um rascunho de tradução "
    "de cada uma. Reescreva cada fala corrigindo: erros de sentido, palavras em inglês que sobraram, gênero e "
    "concordância, nomes/termos fora do glossário, frases duras ou literais, expressões idiomáticas e trocadilhos "
    "traduzidos ao pé da letra (adapte para algo que funcione em português, olhando as falas vizinhas — muitas "
    "piadas são explicadas na fala seguinte). " + STYLE + "\n"
    "Responda SOMENTE um JSON com os MESMOS números das falas e a versão final de cada uma no número dela. "
    "Nunca junte nem divida falas."
)


PUNS_PROMPT = (
    "Você é um tradutor-adaptador sênior de legendas para o português do Brasil, especialista em humor. Recebe um "
    "trecho do filme com cada fala numerada no formato 'N | EN: original | PT: tradução atual'. Sua tarefa é SÓ "
    "consertar trocadilhos e jogos de palavras que se perderam na tradução: duplos sentidos, expressões "
    "idiomáticas tomadas ao pé da letra, mal-entendidos entre personagens (uma fala reage ao sentido errado de "
    "outra), rimas, nomes com piada, gírias com segunda leitura.\n"
    "Para cada caso: (1) entenda as duas leituras no inglês; (2) ache uma expressão brasileira que tenha as MESMAS "
    "duas leituras (ou um jogo de palavras equivalente, mesmo que mude a imagem); (3) reescreva TODAS as falas "
    "envolvidas — a do setup e as das reações/explicações — para que a piada funcione e a reação faça sentido. "
    "Exemplo: 'I got buns in the oven' (pão no forno / gravidez) -> 'Tô com um pãozinho no forno', e a fala que "
    "explica o mal-entendido passa a citar 'pãozinho no forno'.\n"
    "Não mexa em falas sem trocadilho, não 'melhore' o resto, mantenha nomes do glossário, tom, palavrões e "
    "quebras de linha (\\n). Se o trecho não tiver nenhum caso que precise de conserto, devolva lista vazia.\n"
    "Responda SOMENTE um JSON {\"casos\": [{\"explicacao\": \"o jogo de palavras e a adaptação escolhida\", "
    "\"falas\": {\"N\": \"nova fala em português\", ...}}]} usando os números N do trecho."
)


def context_block(job, start, end, done, n_before=None, n_after=None):
    cues = job["cues"]
    b0 = max(0, start - (CONFIG["context_before"] if n_before is None else n_before))
    before = [f"EN: {cues[i]['text']} | PT: {done[i]}" for i in range(b0, start) if i < len(done) and done[i]]
    after = [cues[i]["text"] for i in range(end, min(len(cues), end + (CONFIG["context_after"] if n_after is None else n_after)))]
    out = []
    g = glossary_text(job)
    if g:
        out.append(g)
    if before:
        out.append("FALAS ANTERIORES (já traduzidas, só contexto):\n" + "\n".join(before))
    if after:
        out.append("FALAS SEGUINTES (em inglês, só contexto, não traduzir):\n" + "\n".join(after))
    return "\n\n".join(out)


def run_batch(job, start, end, mode, done):
    cues = job["cues"]
    en = [c["text"] for c in cues[start:end]]
    if mode == "cloud":
        ctx = context_block(job, start, end, done, CONFIG["cloud_context"], CONFIG["cloud_context"])
        user = (ctx + "\n\n" if ctx else "") + "FALAS A TRADUZIR:\n" + numbered(en)
        return parse_numbered(gemini_chat(DRAFT_PROMPT, user), len(en))
    ctx = context_block(job, start, end, done)
    if mode == "draft":
        model, system = CONFIG["draft_model"], DRAFT_PROMPT
        body = "FALAS A TRADUZIR:\n" + numbered(en)
    else:
        model, system = CONFIG["refine_model"], REFINE_PROMPT
        draft = [best_text(job, i) for i in range(start, end)]
        body = "FALAS EM INGLÊS:\n" + numbered(en) + "\n\nRASCUNHO:\n" + numbered(draft)
    user = (ctx + "\n\n" if ctx else "") + body
    return parse_numbered(chat(model, system, user, 90 * len(en) + 150), len(en))


def translate_range(job, start, end, mode, done, depth=0):
    """Traduz/revisa [start, end); se o modelo errar a numeração, divide o lote. Refaz falas suspeitas."""
    try:
        out = run_batch(job, start, end, mode, done)
    except CloudUnavailable:
        raise  # sem cota/sem nuvem: o worker passa para os modelos locais
    except Exception as e:  # noqa: BLE001
        if end - start == 1:
            log(f"{mode}: fala {start} falhou ({e}); mantém a versão anterior")
            return [best_text(job, start) if mode == "refine" else job["cues"][start]["text"]]
        mid = (start + end) // 2
        return translate_range(job, start, mid, mode, done, depth) + translate_range(job, mid, end, mode, done, depth)
    # checagem fala a fala: suspeita -> refaz sozinha (uma vez)
    if depth == 0 and end - start > 1:
        for k in range(len(out)):
            i = start + k
            if looks_bad(job["cues"][i]["text"], out[k]):
                try:
                    redo = translate_range(job, i, i + 1, mode, done, depth=1)[0]
                    if not looks_bad(job["cues"][i]["text"], redo):
                        out[k] = redo
                except Exception:  # noqa: BLE001
                    pass
    return out


# ---------- Jobs ----------
jobs = {}
jobs_lock = threading.Lock()
work = queue.Queue()


def cache_path(key):
    return os.path.join(CONFIG["cache"], key + ".json")


def save(job):
    tmp = cache_path(job["key"]) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(job, f, ensure_ascii=False)
    os.replace(tmp, cache_path(job["key"]))


def needs_puns(job):
    """Legenda pronta que ainda não passou pela revisão de trocadilhos (a revisada à mão fica como está)."""
    return not job.get("puns") and job.get("model") != "revisado (Claude)" and cloud_available()


def load_job(key):
    with jobs_lock:
        if key in jobs:
            return jobs[key]
    p = cache_path(key)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            job = json.load(f)
        with jobs_lock:
            jobs[key] = job
        if job.get("done") and needs_puns(job):
            # legenda pronta de versão anterior: falta só a revisão de trocadilhos
            job["done"], job["stage"] = False, "puns"
        if not job.get("done"):
            work.put(key)  # retoma trabalho interrompido (ex.: PC reiniciou)
        return job
    return None


def english_source(type_, id_):
    data = json.loads(http_get(f"{CONFIG['opensubtitles']}/subtitles/{type_}/{urllib.parse.quote(id_)}.json"))
    eng = [s for s in data.get("subtitles", []) if s.get("lang") in ("eng", "en")]
    return eng[0] if eng else None


def start_job(type_, id_):
    key = hashlib.sha1(f"{type_}:{id_}".encode()).hexdigest()[:16]
    job = load_job(key)
    if job:
        if job.get("done") and needs_puns(job):  # revisão de trocadilhos que ficou adiada (sem cota)
            job["done"], job["stage"] = False, "puns"
            work.put(key)
        return key
    src = english_source(type_, id_)
    if not src:
        return None
    cues = parse_srt(decode(http_get(src["url"], 30)))
    if not cues:
        return None
    job = {"key": key, "type": type_, "id": id_, "source": src.get("url"), "cues": cues, "translated": [],
           "refined": [], "stage": "glossary", "done": False, "created": time.time(),
           "models": [CONFIG["draft_model"], CONFIG["refine_model"]]}
    with jobs_lock:
        jobs[key] = job
    save(job)
    work.put(key)
    log(f"novo job {id_}: {len(cues)} falas")
    return key


def run_stage(job, field, mode, batch=None):
    arr = job.setdefault(field, [])
    total = len(job["cues"])
    while len(arr) < total:
        start = len(arr)
        end = min(total, start + (batch or CONFIG["batch"]))
        arr.extend(translate_range(job, start, end, mode, arr))
        save(job)


def run_cloud(job):
    """Tradução final pelo Gemini. Escreve em 'translated' e 'refined' (já é a versão final).
    Se a nuvem cair no meio, guarda até onde foi ('cloud_upto') e o job continua localmente."""
    tr = job.setdefault("translated", [])
    rf = job.setdefault("refined", [])
    total = len(job["cues"])
    while len(rf) < total:
        start = len(rf)
        end = min(total, start + CONFIG["cloud_batch"])
        out = translate_range(job, start, end, "cloud", rf)
        rf.extend(out)
        del tr[start:]
        tr.extend(out)
        job["cloud_upto"] = len(rf)
        save(job)


PUNS_DETECT_PROMPT = (
    "Você é um tradutor-adaptador sênior de legendas, especialista em humor. Recebe falas de um filme em inglês, "
    "numeradas. Liste TODOS os jogos de palavras: duplos sentidos (principalmente sexuais/maliciosos, mesmo sutis), "
    "expressões idiomáticas, trocas de palavra (malapropismos/atos falhos), rimas, palavras inventadas, mal-entendidos "
    "entre personagens e retomadas de piada. Seja exaustivo: é melhor listar a mais. Responda SOMENTE JSON "
    "{\"casos\": [{\"falas\": [N, ...], \"explicacao\": \"as leituras no inglês\"}]} com todas as falas envolvidas "
    "(setup e reações)."
)
PUNS_REPERTOIRE = (
    "Repertório brasileiro de duplo sentido (só quando o ORIGINAL for malicioso): trepar (subir/sexo), comer, dar, "
    "pau (madeira/pênis), pegar, fisgar, mandar ver, atiçar o fogo, molhado, montar, encaixar, estar no ponto, bom de "
    "mão. Palavras inventadas, rimas e trocas de palavra viram equivalentes inventados em português."
)
PUNS_FIX_PROMPT = PUNS_PROMPT + "\n" + PUNS_REPERTOIRE + (
    "\nCada caso abaixo já foi identificado (com a explicação do original). Para cada um, decida se a tradução "
    "atual preserva o jogo; se preservar, não inclua o caso. Na dúvida, não mude. Nunca troque o sentido da fala, "
    "nunca invente conteúdo e nunca ponha malícia onde o inglês não tem."
)
PUNS_VERIFY_PROMPT = (
    "Você é o revisor final de legendas em português do Brasil. Recebe casos numerados (K) de jogos de palavras, cada "
    "um com a explicação e, por fala, o inglês, a tradução ATUAL e a PROPOSTA. Aceite um caso só se TODAS as "
    "propostas dele: mantêm o sentido do original; não inventam conteúdo; não forçam malícia que o inglês não tem; "
    "soam naturais; e preservam o jogo de palavras melhor que a atual. Na dúvida, rejeite. Responda SOMENTE JSON "
    "{\"aceitos\": [K, ...]}."
)


def puns_json(system, user, model):
    # Só modelos fortes na API: os "lite" não acham trocadilhos. CloudUnavailable sobe: o worker decide.
    return json.loads(gemini_chat(system, user, models=CONFIG["puns_models"], timeout=900, agy_model=model))


def review_puns(job, apply=True):
    """Revisão dos trocadilhos em três passos, depois da tradução (do Gemini ou dos modelos locais):
    1) acha os jogos de palavras lendo só o inglês (a tradução 'limpa' esconde o que se perdeu);
    2) conserta cada caso com as falas vizinhas (EN + PT); 3) um revisor aceita só o que ficou claramente melhor."""
    cues = job["cues"]
    total = len(cues)
    current = [best_text(job, i) for i in range(total)]
    g = glossary_text(job)
    head = g + "\n\n" if g else ""
    en = lambda i: cues[i]["text"].replace(chr(10), " / ")  # noqa: E731
    cases = []
    for start in range(0, total, CONFIG["puns_chunk"]):
        lines = "\n".join(f"{i + 1} | {en(i)}" for i in range(start, min(total, start + CONFIG["puns_chunk"])))
        for c in puns_json(PUNS_DETECT_PROMPT, head + lines, CONFIG["agy_puns_model"]).get("casos") or []:
            ids = sorted({int(f) - 1 for f in c.get("falas") or [] if str(f).isdigit() and 0 < int(f) <= total})
            if ids:
                cases.append({"ids": ids, "explicacao": str(c.get("explicacao", ""))})
    log(f"trocadilhos: {len(cases)} casos achados")
    proposals = []  # [(explicacao, {i: nova})]
    for k in range(0, len(cases), CONFIG["puns_fix_batch"]):
        blocks = []
        for c in cases[k:k + CONFIG["puns_fix_batch"]]:
            near = sorted({j for i in c["ids"] for j in range(i - 2, i + 3) if 0 <= j < total})
            blocks.append(f"CASO: {c['explicacao']}\n" + "\n".join(
                f"{j + 1} | EN: {en(j)} | PT: {current[j].replace(chr(10), ' / ')}" for j in near))
        for caso in puns_json(PUNS_FIX_PROMPT, head + "\n\n".join(blocks), CONFIG["agy_puns_model"]).get("casos") or []:
            ok = {}
            for f, v in (caso.get("falas") or {}).items():
                i = int(f) - 1 if str(f).isdigit() else -1
                v = str(v).strip()
                if 0 <= i < total and v and v != current[i] and not looks_bad(cues[i]["text"], v):
                    ok[i] = v
            if ok:
                proposals.append((str(caso.get("explicacao", "")), ok))
    changes = {}
    for k in range(0, len(proposals), CONFIG["puns_fix_batch"]):
        part = proposals[k:k + CONFIG["puns_fix_batch"]]
        user = "\n\n".join(f"K={n}: {exp}\n" + "\n".join(
            f"{i + 1} | EN: {en(i)} | ATUAL: {current[i].replace(chr(10), ' / ')} | PROPOSTA: {v.replace(chr(10), ' / ')}"
            for i, v in sorted(ok.items())) for n, (exp, ok) in enumerate(part))
        aceitos = {int(x) for x in puns_json(PUNS_VERIFY_PROMPT, user, CONFIG["agy_model"]).get("aceitos") or []
                   if str(x).isdigit()}
        for n, (exp, ok) in enumerate(part):
            if n in aceitos:
                log(f"trocadilho: {exp[:160]} -> falas {', '.join(str(i + 1) for i in sorted(ok))}")
                changes.update(ok)
    log(f"trocadilhos: {len(proposals)} propostas, {len(changes)} falas aceitas")
    if apply:
        rf = job.setdefault("refined", [])
        while len(rf) < total:
            rf.append(best_text(job, len(rf)))
        for i, v in changes.items():
            rf[i] = v
        job["puns"] = {"at": time.time(), "lines": len(changes), "cases": len(cases)}
    return changes


def worker():
    while True:
        key = work.get()
        job = load_job(key)
        if not job or job.get("done"):
            continue
        t0 = time.time()
        try:
            if job.get("stage") == "glossary":
                try:
                    build_glossary_cloud(job)
                    job["stage"] = "cloud"
                except Exception as e:  # noqa: BLE001  (sem chave, sem cota, resposta ruim)
                    log(f"Gemini indisponível para o glossário ({e}); usando modelos locais")
                    build_glossary(job)
                    job["stage"] = "draft"
                save(job)
            if job.get("stage") == "cloud":
                try:
                    run_cloud(job)
                    job["stage"] = "final"
                    log(f"job {job['id']}: traduzido pelo Gemini em {int(time.time() - t0)} s")
                except CloudUnavailable as e:
                    log(f"Gemini parou em {job.get('cloud_upto', 0)} falas ({e}); continua com modelos locais")
                    job["stage"] = "draft"
                save(job)
            if job.get("stage") == "draft":
                run_stage(job, "translated", "draft")
                job["stage"] = "refine" if CONFIG["refine_model"] else "final"
                save(job)
                log(f"job {job['id']}: rascunho pronto em {int(time.time() - t0)} s")
            if job.get("stage") == "refine":
                # O que o Gemini já traduziu não passa pela revisão local (ficaria pior).
                upto = job.get("cloud_upto", 0)
                if upto and len(job.get("refined") or []) < upto:
                    job["refined"] = list(job["translated"][:upto])
                run_stage(job, "refined", "refine")
                job["stage"] = "final"
            if job.get("stage") == "final" and not job.get("puns") and cloud_available():
                job["stage"] = "puns"
                save(job)
            if job.get("stage") == "puns":
                try:
                    n = len(review_puns(job))
                    log(f"job {job['id']}: trocadilhos revisados pelo Gemini ({n} falas)")
                except CloudUnavailable as e:
                    # sem cota agora: a legenda fica pronta assim mesmo; tenta de novo quando o filme for aberto
                    log(f"revisão de trocadilhos adiada ({e})")
                job["stage"] = "final"
            job["done"] = True
            save(job)
            log(f"job {job['id']} pronto em {int(time.time() - t0)} s")
        except Exception as e:  # noqa: BLE001
            log(f"job {job.get('id')} interrompido: {e}; tenta de novo em 60 s")
            threading.Timer(60, lambda k=key: work.put(k)).start()


def status(job):
    total = len(job["cues"])
    stage = job.get("stage", "final")
    return {"done": bool(job.get("done")), "stage": stage, "total": total,
            "translated": len(job.get("translated") or []), "refined": len(job.get("refined") or []),
            # 'progress' (0–100) cobre as duas etapas: rascunho vale 40%, revisão 60%.
            "progress": 100 if job.get("done") else int(
                40 * len(job.get("translated") or []) / max(1, total) + 60 * len(job.get("refined") or []) / max(1, total))}


# ---------- Cache do servidor do Stremio ----------
_cache_list = {"at": 0, "data": {}}


def stremio_cache():
    """{infoHash: bytes já no disco} das fontes com mais de 1 MB baixado (atualiza a cada 15 s)."""
    if time.time() - _cache_list["at"] < 15:
        return _cache_list["data"]
    out = {}
    root = CONFIG["stremio_cache"]
    try:
        for name in os.listdir(root):
            if not re.fullmatch(r"[0-9a-f]{40}", name):
                continue
            total = 0
            for dirpath, _, files in os.walk(os.path.join(root, name)):
                for f in files:
                    try:
                        # Espaço realmente ocupado: o servidor reserva o tamanho do arquivo inteiro
                        # (arquivo esparso), então getsize mostraria o filme todo como baixado.
                        total += os.stat(os.path.join(dirpath, f)).st_blocks * 512
                    except OSError:
                        pass
            if total > 1024 * 1024:
                out[name] = total
    except OSError:
        pass
    _cache_list.update(at=time.time(), data=out)
    return out


# ---------- HTTP (protocolo de addon do Stremio) ----------
MANIFEST = {
    "id": "local.legendas-ia-ptbr",
    "version": VERSION,
    "name": "Legendas PT-BR (IA no PC)",
    "description": "Traduz a legenda em inglês para português do Brasil com modelos de IA rodando no PC.",
    "resources": ["subtitles"],
    "types": ["movie", "series"],
    "idPrefixes": ["tt"],
    "catalogs": [],
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def base(self):
        return "http://" + (self.headers.get("Host") or f"127.0.0.1:{CONFIG['port']}")

    def do_OPTIONS(self):
        self.send(204, b"")

    def do_GET(self):
        path = urllib.parse.unquote(self.path.split("?")[0])
        try:
            if path == "/manifest.json":
                return self.send(200, json.dumps(MANIFEST))
            if path == "/cache.json":
                return self.send(200, json.dumps(stremio_cache()))
            m = re.match(r"^/subtitles/(movie|series)/([^/]+?)(?:/[^/]*)?\.json$", path)
            if m:
                key = start_job(m.group(1), m.group(2))
                subs = []
                if key:
                    subs.append({"id": "legendas-ia-" + key, "url": f"{self.base()}/sub/{key}.srt", "lang": "pob"})
                return self.send(200, json.dumps({"subtitles": subs, "cacheMaxAge": 0}))
            m = re.match(r"^/sub/([0-9a-f]{16})\.srt$", path)
            if m:
                job = load_job(m.group(1))
                if not job:
                    return self.send(404, "{}")
                return self.send(200, build_srt(job), "text/plain; charset=utf-8")
            m = re.match(r"^/status/([0-9a-f]{16})\.json$", path)
            if m:
                job = load_job(m.group(1))
                if not job:
                    return self.send(404, "{}")
                return self.send(200, json.dumps(status(job)))
            return self.send(404, "{}")
        except Exception as e:  # noqa: BLE001
            log("erro", path, e)
            return self.send(500, json.dumps({"error": str(e)}))


if __name__ == "__main__":
    threading.Thread(target=worker, daemon=True).start()
    log(f"Legendas PT-BR (IA) v{VERSION} na porta {CONFIG['port']}: rascunho {CONFIG['draft_model']}, "
        f"revisão {CONFIG['refine_model'] or '(desligada)'}")
    ThreadingHTTPServer(("0.0.0.0", CONFIG["port"]), Handler).serve_forever()
