// Legenda em UTF-8 lida/convertida como Windows-1252 (ex.: "inÃºmeras", "Ã‰ um sinal"): desfaz.
// Linha por linha: volta cada caractere para o byte cp1252 e decodifica como UTF-8; linha que não
// for desse tipo (ou já certa) fica como está.
var KAI_CP1252 = { 0x20ac: 0x80, 0x201a: 0x82, 0x192: 0x83, 0x201e: 0x84, 0x2026: 0x85, 0x2020: 0x86, 0x2021: 0x87, 0x2c6: 0x88, 0x2030: 0x89, 0x160: 0x8a, 0x2039: 0x8b, 0x152: 0x8c, 0x17d: 0x8e, 0x2018: 0x91, 0x2019: 0x92, 0x201c: 0x93, 0x201d: 0x94, 0x2022: 0x95, 0x2013: 0x96, 0x2014: 0x97, 0x2dc: 0x98, 0x2122: 0x99, 0x161: 0x9a, 0x203a: 0x9b, 0x153: 0x9c, 0x17e: 0x9e, 0x178: 0x9f };
function kaiFixMojibakeLine(line) {
  if (!/[ÂÃâ][\u0080-¿ŒœŠšŸŽžƒˆ˜–-›€™]/.test(line)) return line;
  var enc = '';
  for (var i = 0; i < line.length; i++) {
    var c = line.charCodeAt(i);
    var b = c < 256 ? c : KAI_CP1252[c];
    if (b === undefined) return line;
    enc += b < 128 ? encodeURIComponent(line.charAt(i)) : '%' + (b < 16 ? '0' : '') + b.toString(16);
  }
  try {
    return decodeURIComponent(enc);
  } catch (e) {
    return line;
  }
}
function kaiFixMojibake(s) {
  if (!/[ÂÃâ][\u0080-¿ŒœŠšŸŽžƒˆ˜–-›€™]/.test(s)) return s;
  return s.split('\n').map(kaiFixMojibakeLine).join('\n');
}

// Legenda de addon (SRT) com codigos ASS dentro: {\an8} = fala no topo; o resto ({\i1}, {\pos(..)}) some.
function kaiCleanSub(s) {
  return kaiFixMojibake(s).replace(/\{\\[^}]*\}/g, "").replace(/\\N/g, "\n").replace(/\\h/g, " ");
}

// Falas sobrepostas: players que empilham (Stremio do PC) reordenam a pilha a cada fala que entra/sai e as
// falas "do topo" ({\an8}) ficam subindo e descendo. Aqui cada trecho de tempo vira UM bloco, com as falas
// do topo sempre primeiro e as demais na ordem em que comecaram.
function kaiFlatten(tracks) {
  if (!tracks || tracks.length > 5000) return tracks;
  var cues = tracks.map(function (t, i) {
    return { s: +new Date(t.startTime), e: +new Date(t.endTime), top: /\{\\an[789]\}/.test(t.text || ""), i: i, text: kaiCleanSub(String(t.text || "")).trim() };
  }).filter(function (c) { return c.text && c.e > c.s; });
  var pts = [];
  cues.forEach(function (c) { pts.push(c.s, c.e); });
  pts.sort(function (a, b) { return a - b; });
  pts = pts.filter(function (v, i, a) { return i === 0 || v !== a[i - 1]; });
  var out = [], prev = null;
  for (var k = 0; k < pts.length - 1; k++) {
    var a = pts[k], b = pts[k + 1];
    var act = cues.filter(function (c) { return c.s <= a && c.e >= b; });
    if (!act.length) { prev = null; continue; }
    act.sort(function (x, y) { return (y.top - x.top) || (x.s - y.s) || (x.i - y.i); });
    var text = act.map(function (c) { return c.text; }).join("\n");
    if (prev && prev.text === text && prev.endTime === a) { prev.endTime = b; continue; }
    prev = { startTime: a, endTime: b, text: text };
    out.push(prev);
  }
  return out;
}
