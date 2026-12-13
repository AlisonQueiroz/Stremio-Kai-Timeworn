// Legendas externas (SRT/VTT/ASS) desenhadas pelo próprio app, sincronizadas com o <video>.
// Falas marcadas para o topo ({\an7}/{\an8}/{\an9} ou estilo ASS com alinhamento em cima) vão para a área de cima.
import { getText } from './http.js';

function toSec(ts) {
  const m = ts.trim().replace(',', '.').match(/(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)/);
  if (!m) return NaN;
  return (parseInt(m[1] || '0', 10) * 3600) + parseInt(m[2], 10) * 60 + parseFloat(m[3]);
}

// Legenda em UTF-8 lida/convertida como Windows-1252 (ex.: "inÃºmeras", "Ã‰ um sinal"): desfaz.
// Linha por linha: volta cada caractere para o byte cp1252 e decodifica como UTF-8; linha que não
// for desse tipo (ou já certa) fica como está.
const CP1252 = { 0x20ac: 0x80, 0x201a: 0x82, 0x192: 0x83, 0x201e: 0x84, 0x2026: 0x85, 0x2020: 0x86, 0x2021: 0x87, 0x2c6: 0x88, 0x2030: 0x89, 0x160: 0x8a, 0x2039: 0x8b, 0x152: 0x8c, 0x17d: 0x8e, 0x2018: 0x91, 0x2019: 0x92, 0x201c: 0x93, 0x201d: 0x94, 0x2022: 0x95, 0x2013: 0x96, 0x2014: 0x97, 0x2dc: 0x98, 0x2122: 0x99, 0x161: 0x9a, 0x203a: 0x9b, 0x153: 0x9c, 0x17e: 0x9e, 0x178: 0x9f };
function fixMojibakeLine(line) {
  if (!/[ÂÃâ][\u0080-¿ŒœŠšŸŽžƒˆ˜–-›€™]/.test(line)) return line;
  var enc = '';
  for (var i = 0; i < line.length; i++) {
    var c = line.charCodeAt(i);
    var b = c < 256 ? c : CP1252[c];
    if (b === undefined) return line;
    enc += b < 128 ? encodeURIComponent(line.charAt(i)) : '%' + (b < 16 ? '0' : '') + b.toString(16);
  }
  try {
    return decodeURIComponent(enc);
  } catch (e) {
    return line;
  }
}
export function fixMojibake(s) {
  if (!/[ÂÃâ][\u0080-¿ŒœŠšŸŽžƒˆ˜–-›€™]/.test(s)) return s;
  return s.split('\n').map(fixMojibakeLine).join('\n');
}

const TOP_TAG = /\{[^}]*\\an[789][^}]*\}/;

// Texto de uma fala: tira códigos ASS ({\an8}, {\i1}) e restos que o ffmpeg deixa ({=8}); \N vira quebra.
function cleanBody(s) {
  return s.replace(/\{[^}]*\}/g, '').replace(/\\[Nn]/g, '\n').replace(/\\h/g, ' ').trim();
}

export function parse(text) {
  const src = fixMojibake(String(text));
  if (/^\s*\[Script Info\]/i.test(src.replace(/^\ufeff/, '')) || /\n\[Events\]/i.test(src)) return parseAss(src);
  const cues = [];
  const blocks = src
    .replace(/^﻿/, '')
    .replace(/\r\n?/g, '\n')
    .split(/\n{2,}/);
  for (let i = 0; i < blocks.length; i++) {
    const lines = blocks[i].split('\n');
    let j = 0;
    while (j < lines.length && lines[j].indexOf('-->') < 0) j++;
    if (j >= lines.length) continue;
    const parts = lines[j].split('-->');
    const start = toSec(parts[0]);
    const end = toSec(parts[1].trim().split(/\s+/)[0]);
    if (!isFinite(start) || !isFinite(end)) continue;
    const raw = lines.slice(j + 1).join('\n');
    const body = cleanBody(raw);
    // Letreiros desenhados de fansub (ASS \p1): comandos vetoriais "m 23 24 l -10 53 ...", não são texto.
    if (!body || DRAWING.test(body)) continue;
    cues.push({ start: start, end: end, text: sanitize(body), top: TOP_TAG.test(raw) });
  }
  cues.sort((a, b) => a.start - b.start);
  return mergeRepeats(dropKaraoke(cues));
}

// ASS (legenda embutida extraída do arquivo, formato original): usa o alinhamento do estilo e do {\anN}.
function parseAss(src) {
  const lines = src.replace(/\r\n?/g, '\n').split('\n');
  const styleTop = {};
  let styleFmt = null;
  let evFmt = null;
  const cues = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const m = line.match(/^(Format|Style|Dialogue):\s*(.*)$/);
    if (!m) continue;
    if (m[1] === 'Format') {
      const f = m[2].split(',').map((x) => x.trim().toLowerCase());
      if (f.indexOf('fontname') >= 0) styleFmt = f;
      else if (f.indexOf('start') >= 0) evFmt = f;
    } else if (m[1] === 'Style' && styleFmt) {
      const v = m[2].split(',');
      const a = parseInt(v[styleFmt.indexOf('alignment')], 10);
      styleTop[(v[styleFmt.indexOf('name')] || '').trim()] = a >= 7 && a <= 9;
    } else if (m[1] === 'Dialogue' && evFmt) {
      const n = evFmt.length;
      const parts = m[2].split(',');
      const v = parts.slice(0, n - 1).concat([parts.slice(n - 1).join(',')]);
      const raw = v[evFmt.indexOf('text')] || '';
      if (/\\p[1-9]/.test(raw)) continue; // desenho vetorial (letreiro)
      const body = cleanBody(raw);
      if (!body || DRAWING.test(body)) continue;
      const start = toSec(v[evFmt.indexOf('start')] || '');
      const end = toSec(v[evFmt.indexOf('end')] || '');
      if (!isFinite(start) || !isFinite(end)) continue;
      const style = (v[evFmt.indexOf('style')] || '').trim();
      const an = raw.match(/\\an([1-9])/);
      const top = an ? +an[1] >= 7 : !!styleTop[style];
      const it = /\\i1/.test(raw);
      cues.push({ start: start, end: end, text: sanitize(it ? '<i>' + body + '</i>' : body), top: top });
    }
  }
  cues.sort((a, b) => a.start - b.start);
  return mergeRepeats(dropKaraoke(cues));
}

// Karaokê/letreiro de fansub: cada letra ou sílaba ("C", "o", "ma") é uma fala separada, começando quase
// junto das vizinhas. Pedaço de até 4 letras com outro pedaço curto começando a menos de 0,3 s = karaokê.
function dropKaraoke(cues) {
  const short = (c) => c.text.replace(/<[^>]+>/g, '').trim().length <= 4;
  return cues.filter((c, i) => {
    if (!short(c)) return true;
    for (let k = i - 1; k >= 0 && c.start - cues[k].start < 0.3; k--) if (short(cues[k])) return false;
    for (let k = i + 1; k < cues.length && cues[k].start - c.start < 0.3; k++) if (short(cues[k])) return false;
    return true;
  });
}

const DRAWING = /^\s*m\s+-?\d+(?:\.\d+)?\s+-?\d+(?:\.\d+)?\s+[lbm]\s/i;

// Fansub com efeitos repete a mesma frase em vários pedaços sobrepostos (karaokê, letreiro animado):
// junta repetições coladas/sobrepostas numa fala só, para não aparecer a mesma frase várias vezes.
function mergeRepeats(cues) {
  const out = [];
  const lastByText = {};
  for (let i = 0; i < cues.length; i++) {
    const c = cues[i];
    const k = (c.top ? 'T|' : 'B|') + c.text;
    const prev = lastByText[k];
    if (prev && c.start <= prev.end + 0.1) {
      if (c.end > prev.end) prev.end = c.end;
      continue;
    }
    lastByText[k] = c;
    out.push(c);
  }
  return out;
}

// Mantém só <i>, <b>, <u>; o resto vira texto.
function sanitize(s) {
  const esc = s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  return esc.replace(/&lt;(\/?)(i|b|u)&gt;/gi, '<$1$2>').replace(/&lt;\/?[^&]*&gt;/g, '');
}

export function load(url, fallbackUrl) {
  return getText(url, { timeout: 20000 })
    .catch((e) => {
      // subtitles.vtt do servidor do Stremio já converte para UTF-8, mas não diz no cabeçalho.
      if (fallbackUrl) return getText(fallbackUrl, { timeout: 20000, utf8: true });
      throw e;
    })
    .then(parse);
}

// Renderizador: chame update(tempoEmSegundos) a cada timeupdate/intervalo.
export function Renderer(el, topEl) {
  let cues = [];
  let offset = 0;
  let lastHtml = '';
  let lastTop = '';
  let idx = 0;

  function find(t) {
    // Busca a partir do último índice (o vídeo quase sempre avança).
    if (idx >= cues.length || (cues[idx] && cues[idx].start > t)) idx = 0;
    while (idx < cues.length && cues[idx].end < t) idx++;
    const out = [];
    const top = [];
    for (let k = idx; k < cues.length && cues[k].start <= t; k++) {
      if (cues[k].end >= t) (cues[k].top && topEl ? top : out).push(cues[k].text);
    }
    return { bottom: out.join('\n'), top: top.join('\n') };
  }
  const clearTop = () => {
    lastTop = '';
    if (topEl) topEl.innerHTML = '';
  };

  return {
    set: (c) => {
      cues = c || [];
      idx = 0;
      lastHtml = '';
      el.innerHTML = '';
      clearTop();
    },
    clear: () => {
      cues = [];
      lastHtml = '';
      el.innerHTML = '';
      clearTop();
    },
    active: () => cues.length > 0,
    setOffset: (sec) => (offset = sec),
    offset: () => offset,
    update: (t) => {
      if (!cues.length) return;
      const r = find(t - offset);
      if (r.bottom !== lastHtml) {
        lastHtml = r.bottom;
        el.innerHTML = r.bottom ? '<span>' + r.bottom + '</span>' : '';
      }
      if (topEl && r.top !== lastTop) {
        lastTop = r.top;
        topEl.innerHTML = r.top ? '<span>' + r.top + '</span>' : '';
      }
    },
  };
}
