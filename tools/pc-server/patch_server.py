#!/usr/bin/env python3
"""Gera o server.js corrigido do servidor do Stremio, para a TV (Linux, Windows e Mac).

Uso: patch_server.py <server.js original> <server.js corrigido>

Roda a cada início do servidor (no Linux pelo patch-server.sh; no Windows pelo kai_launcher.py), então as
correções continuam valendo depois de atualizar o pacote. O kai-mojibake.js (funções auxiliares) fica na mesma
pasta deste script e vai no topo do arquivo gerado.

Correções:
 1. inatividade das conversões HLS: 120 s -> 1 h (retomar depois de uma pausa longa).
 2. master.m3u8 sem faixas de legenda: o player da TV LG (webOS 4) trava ao pular no tempo com muitas
    legendas; o Kai Timeworn busca as legendas sozinho.
 3-4. legendas (subtitles.vtt e segmentos HLS) com charset=utf-8 (acentos quebrados na TV e no PC).
 5. legendas de addon com acentos estragados de origem ("inÃºmeras", "Ã‰"): o conversor conserta.
 6. /tracks lia só os primeiros 16 KB: MKV com legendas de fansub (estilos ASS grandes) tem o bloco de
    faixas maior que isso -> faixas sumiam. Primeiro pedaço de 1 MB.
 7. códigos ASS em legendas de addon ("{\\an8}Mate-os."): somem; falas {\\an7-9} vão para o topo da tela.
 8. falas sobrepostas viram um bloco só (a fala do topo não fica subindo e descendo no Stremio do PC).
 9. mudar btMaxConnections em /settings vale na hora, também nos torrents já abertos (antes só nos novos).
"""
import os
import sys

PATCHES = [
    ("inatividade HLS = 1 h",
     "touched.getTime() < Date.now() - 12e4",
     "touched.getTime() < Date.now() - 36e5"),
    ("legendas fora do master.m3u8",
     'subtitles = streams.filter((({track: track}) => "subtitle" === track))',
     "subtitles = []"),
    ("legenda /subtitles.vtt em UTF-8",
     'isVtt && res.write("WEBVTT\\n\\n");',
     'res.setHeader("content-type", (isVtt ? "text/vtt" : "text/plain") + "; charset=utf-8"), isVtt && res.write("WEBVTT\\n\\n");'),
    ("legenda HLS em UTF-8",
     '"m4s" === req.params.ext ? "video/mp4" : "text/vtt"',
     '"m4s" === req.params.ext ? "video/mp4" : "text/vtt; charset=utf-8"'),
    ("legenda de addon com acentos estragados",
     'res.write(track.text.replace(/&/g, "&amp;") + "\\n\\n");',
     'res.write(kaiFixMojibake(track.text).replace(/&/g, "&amp;") + "\\n\\n");'),
    ("faixas embutidas (leitor MKV) - tamanho inicial",
     "i.contentLength = i.readableHighWaterMark, i.bytesRead = 0",
     "i.contentLength = 1048576, i.bytesRead = 0"),
    ("faixas embutidas (leitor MKV) - pedaco",
     "i.chunkSize = i.readableHighWaterMark, i;",
     "i.chunkSize = 1048576, i;"),
    ("legenda de addon: codigos ASS - texto",
     'res.write(kaiFixMojibake(track.text).replace(',
     'res.write(kaiCleanSub(track.text).replace('),
    ("legenda de addon: codigos ASS - fala no topo",
     'format(applOffset(track.endTime)) + "\\n"),',
     'format(applOffset(track.endTime)) + (isVtt && /\\{\\\\an[789]\\}/.test(track.text) ? " line:8%" : "") + "\\n"),'),
    ("legenda de addon: falas sobrepostas",
     'handle.tracks.forEach((function(track, i) {',
     'kaiFlatten(handle.tracks).forEach((function(track, i) {'),
    ("limite de conexoes vale na hora - funcao",
     "EngineFS.list = listEngines,",
     "EngineFS.kaiLimit = function(n) { Object.keys(engines).forEach((function(h) { var s = engines[h] && engines[h].swarm; "
     "if (s && s.connections && s.size !== n) { s.size = n; "
     "s.connections.slice().sort((function(a, b) { return !!a.connecting - !!b.connecting; })).slice(n).forEach((function(c) { c.destroy(); })); "
     "for (var i = Math.min(s.queued || 0, n - s.connections.length, 500); i > 0; i--) s._drain(); } })); }, EngineFS.list = listEngines,"),
    ("limite de conexoes vale na hora - chamada",
     "settings.extend(req.body), cache.setOptionValues(settings), settings.save(",
     "settings.extend(req.body), enginefs.kaiLimit && settings.btMaxConnections > 0 && enginefs.kaiLimit(settings.btMaxConnections), "
     "cache.setOptionValues(settings), settings.save("),
]


def patch(src, dst):
    helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kai-mojibake.js")
    code = open(src, encoding="utf-8").read()
    code = open(helper, encoding="utf-8").read() + "\n" + code
    ok = 0
    for name, old, new in PATCHES:
        if code.count(old) == 1:
            code = code.replace(old, new)
            print("server.js corrigido: " + name)
            ok += 1
        else:
            print("AVISO: padrao nao encontrado (" + name + "); correcao ignorada", file=sys.stderr)
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(code)
    os.replace(tmp, dst)
    return ok


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    patch(sys.argv[1], sys.argv[2])
