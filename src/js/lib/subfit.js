// A legenda está no tempo da fala? Compara com outra legenda que é certa (a de dentro do arquivo, em qualquer
// idioma). Funções puras: cues [{start, end, text}] em segundos, na ordem, como saem de subs.parse().
// tempoCerto = tempoDaLegenda * ratio + offset. Testes: tools/test/subfit.test.mjs.

// Diferenças de velocidade que existem na prática: nenhuma, 23,976<->24, 24<->25, 23,976<->25.
export const RATIOS = [1, 1001 / 1000, 1000 / 1001, 25 / 24, 24 / 25, 25025 / 24000, 24000 / 25025];
const HZ = 10; // passo de 0,1 s
const MIN_CUES = 40; // com menos falas, não julga
const SAME = 0.35; // semelhança a partir da qual é o mesmo filme
const PIECE = 300; // o filme é conferido em trechos deste tamanho (s)

// Instantes em que o texto entra e sai da tela; falas coladas ou sobrepostas viram uma.
function edges(cues, ratio) {
  const s = new Int32Array(cues.length);
  const e = new Int32Array(cues.length);
  let n = 0;
  let on = 0;
  for (let i = 0; i < cues.length; i++) {
    const a = Math.round(cues[i].start * ratio * HZ);
    let b = Math.round(cues[i].end * ratio * HZ);
    if (b - a > 100) b = a + 100; // mais de 10 s na tela não é fala
    if (b <= a) continue;
    if (n && a <= e[n - 1]) {
      if (b > e[n - 1]) e[n - 1] = b;
    } else {
      s[n] = a;
      e[n++] = b;
    }
  }
  for (let i = 0; i < n; i++) on += e[i] - s[i];
  return { s: s.subarray(0, n), e: e.subarray(0, n), on: on };
}

// Quanto há de fala antes de cada instante.
function prefix(x) {
  const len = x.e.length ? x.e[x.e.length - 1] + 1 : 1;
  const p = new Int32Array(Math.max(1, len));
  let k = 0;
  for (let t = 1; t < len; t++) {
    while (k < x.e.length && x.e[k] < t) k++;
    p[t] = p[t - 1] + (k < x.e.length && x.s[k] < t ? 1 : 0);
  }
  return p;
}

function at(p, t) {
  return t <= 0 ? 0 : t >= p.length ? p[p.length - 1] : p[t];
}

// Sobreposição das duas legendas para TODOS os deslocamentos em [center-range, center+range], sem testar um a um:
// ela é uma linha quebrada que só dobra onde duas bordas se encontram. Soma as dobras e integra duas vezes.
// Resultado exato, igual ao de uma FFT e ~100x mais rápido.
function scan(ref, P, cand, i0, i1, center, range, bend) {
  const bins = 2 * range + 1;
  const base = center - range;
  for (let i = 0; i <= bins; i++) bend[i] = 0;
  const S = ref.s;
  const E = ref.e;
  const n = S.length;
  let lo = 0;
  let on = 0;
  let v = 0;
  let v1 = 0; // sobreposição nos dois primeiros deslocamentos
  for (let i = i0; i < i1; i++) {
    const a = cand.s[i] + base;
    const b = cand.e[i] + base;
    on += b - a;
    v += at(P, b) - at(P, a);
    v1 += at(P, b + 1) - at(P, a + 1);
    while (lo < n && E[lo] <= a) lo++;
    for (let j = lo; j < n; j++) {
      const ss = S[j] - a;
      const se = S[j] - b;
      if (se >= bins) break;
      const es = E[j] - a;
      const ee = E[j] - b;
      if (ss > 0 && ss < bins) bend[ss]--;
      if (ee > 0 && ee < bins) bend[ee]--;
      if (se > 0) bend[se]++;
      if (es > 0 && es < bins) bend[es]++;
    }
  }
  const from = cand.s[i0] + base;
  const to = cand.e[i1 - 1] + base;
  const span = to - from;
  let slope = v1 - v;
  let best = -2;
  let where = 0;
  let mid = 0;
  for (let k = 0; k < bins; k++) {
    if (k) {
      if (k > 1) slope += bend[k - 1];
      v += slope;
    }
    const r = at(P, to + k) - at(P, from + k);
    const d = r * (span - r) * on * (span - on);
    const c = d > 0 ? (v * span - r * on) / Math.sqrt(d) : 0;
    if (c > best) {
      best = c;
      where = k;
    }
    if (k === range) mid = c;
  }
  return { corr: best, offset: base + where, here: mid };
}

// Reta pelos deslocamentos dos trechos; null se não seguem uma reta (erro máximo 2,2 s).
function fitLine(parts) {
  let n = 0, sx = 0, sy = 0, sxx = 0, sxy = 0;
  const p = parts.filter((x) => x.offset !== null);
  for (let i = 0; i < p.length; i++) {
    const x = (p[i].from + p[i].to) / 2;
    n++;
    sx += x;
    sy += p[i].offset;
    sxx += x * x;
    sxy += x * p[i].offset;
  }
  const d = n * sxx - sx * sx;
  if (!d) return null;
  const slope = (n * sxy - sx * sy) / d;
  const offset = (sy - slope * sx) / n;
  for (let i = 0; i < p.length; i++) {
    if (Math.abs(p[i].offset - offset - (slope * (p[i].from + p[i].to)) / 2) > 2.2) return null;
  }
  return { slope: slope, offset: offset };
}

// Parte das falas que aparece sem ninguém falando na referência (folga de 0,5 s).
function silentShare(ref, cand, offset) {
  let j = 0;
  let bad = 0;
  for (let i = 0; i < cand.s.length; i++) {
    while (j < ref.e.length && ref.e[j] < cand.s[i] + offset - 5) j++;
    if (j >= ref.e.length || ref.s[j] > cand.e[i] + offset + 5) bad++;
  }
  return cand.s.length ? bad / cand.s.length : 0;
}

/**
 * kind: 'ok' | 'shift' (atraso constante) | 'speed' (outra velocidade) | 'cut' (cada trecho com um atraso: outro
 *       corte do filme) | 'different' (outro filme, ou sem conserto) | 'unknown' (poucas falas)
 * score  semelhança (0 a 1) depois da correção; asIs: sem correção.
 * good   parte dos trechos que já está certa como o arquivo veio.
 * silent parte das falas que aparece sem ninguém falando (depois da correção).
 * parts  [{from, to, offset, corr}] por trecho; offset null = não deu para saber.
 */
export function compare(refCues, candCues, opt) {
  const range = Math.round(((opt && opt.maxOffset) || 120) * HZ);
  const res = { kind: 'unknown', score: 0, asIs: 0, offset: 0, ratio: 1, good: 0, silent: 0, parts: [] };
  if (refCues.length < MIN_CUES || candCues.length < MIN_CUES) return res;
  const ref = edges(refCues, 1);
  const P = prefix(ref);
  const near = Math.min(range, 60 * HZ);
  const wide = opt && opt.inner ? near : 300 * HZ; // uma cena cortada desloca o resto em minutos
  const bend = new Int32Array(2 * Math.max(range, wide) + 2);
  let best = null;
  let cand = null;
  // Primeiro o caso comum (mesma velocidade); as outras só se ele não estiver claramente certo.
  for (let r = 0; r < RATIOS.length; r++) {
    const c = edges(candCues, RATIOS[r]);
    const v = scan(ref, P, c, 0, c.s.length, 0, range, bend);
    v.ratio = RATIOS[r];
    if (!r) {
      res.asIs = v.here;
    }
    if (!best || v.corr > best.corr + (best.ratio === 1 ? 0.05 : 0)) {
      best = v;
      cand = c;
    }
    if (!r && v.corr > 0.65) break;
  }

  // Cada trecho sozinho: salto no atraso entre eles = outro corte do filme.
  const n = cand.s.length;
  let i = 0;
  let right = 0;
  let known = 0;
  let moved = 0;
  let lost = 0;
  while (i < n) {
    let k = i + 1;
    const stop = cand.s[i] + PIECE * HZ;
    while (k < n && cand.s[k] < stop) k++;
    if (cand.s[n - 1] - (k < n ? cand.s[k] : 0) < (PIECE * HZ) / 2) k = n;
    let v = scan(ref, P, cand, i, k, best.offset, near, bend);
    if (v.corr < 0.55 && v.here < 0.35 && wide > near) {
      const far = scan(ref, P, cand, i, k, best.offset, wide, bend);
      if (far.corr > 0.6) v = far;
    }
    if (k - i >= 12 && v.here < 0.2) lost++;
    const clear = k - i >= 12 && v.corr > 0.55;
    if (clear) {
      known++;
      const mid = (cand.s[i] + cand.e[k - 1]) / 2;
      const seen = v.offset + mid - mid / best.ratio; // atraso que se nota com o arquivo como veio
      if (Math.abs(seen) <= 7) right++;
      if (Math.abs(v.offset - best.offset) > 10 && v.corr - v.here > 0.2) moved++;
    }
    res.parts.push({
      from: cand.s[i] / best.ratio / HZ, to: cand.e[k - 1] / best.ratio / HZ,
      offset: clear ? v.offset / HZ : null, corr: v.corr,
    });
    i = k;
  }
  // Atrasos em linha reta = velocidade fora da lista.
  const line = moved && known >= 5 && !(opt && opt.inner) ? fitLine(res.parts) : null;
  if (line) {
    const ratio = best.ratio + line.slope;
    const fixed = candCues.map((c) => ({ start: c.start * ratio + line.offset, end: c.end * ratio + line.offset }));
    const again = compare(refCues, fixed, { maxOffset: 10, inner: true });
    if (again.ratio === 1 && again.score > best.corr + 0.1) {
      again.kind = 'speed';
      again.ratio = ratio;
      again.offset += line.offset;
      again.asIs = res.asIs;
      again.good = right / res.parts.length;
      again.parts = res.parts;
      return again;
    }
  }
  res.score = best.corr;
  res.offset = best.offset / HZ;
  res.ratio = best.ratio;
  res.good = known ? right / res.parts.length : 0;
  res.silent = silentShare(ref, cand, best.offset);
  if (moved && known >= 3 && known >= res.parts.length / 2) res.kind = 'cut';
  else if (best.corr < SAME || lost > res.parts.length / 3) res.kind = 'different';
  else if (best.ratio !== 1) res.kind = 'speed';
  else res.kind = Math.abs(best.offset) > 5 ? 'shift' : 'ok';
  return res;
}

/**
 * O que fazer com a legenda: 'ok' | 'fix' (corrigir com retime) | 'bad' (procurar outra) | '' (não deu para saber).
 * Até 0,8 s é diferença normal entre duas legendas boas.
 */
export function verdict(c) {
  if (c.kind === 'unknown') return '';
  if (c.kind === 'cut' || c.kind === 'different' || c.score < 0.4) return 'bad';
  return c.kind === 'speed' || Math.abs(c.offset) > 0.8 ? 'fix' : 'ok';
}

export function retime(cues, ratio, offset) {
  return cues.map((c) => Object.assign({}, c, { start: c.start * ratio + offset, end: c.end * ratio + offset }));
}
