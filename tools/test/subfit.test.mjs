// Conferência de tempo entre duas legendas. Rodar: npm test
import test from 'node:test';
import assert from 'node:assert/strict';
import { compare, verdict, retime } from '../../src/js/lib/subfit.js';

function film(seed) {
  const rnd = () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
  const out = [];
  let t = 30;
  while (t < 5400) {
    const d = 1 + 3 * rnd();
    out.push({ start: t, end: t + d, text: 'x' });
    t += d + (rnd() < 0.2 ? 5 + 20 * rnd() : 0.1 + 2 * rnd());
  }
  return out;
}
const map = (c, f) => c.map((x) => ({ start: f(x.start), end: f(x.end), text: x.text }));
const A = film(1);
const check = (c) => {
  const r = compare(A, c);
  return [r.kind, verdict(r), r];
};
// Corrigida, tem de coincidir com a certa.
const fixed = (c) => {
  const r = compare(A, c);
  assert.equal(verdict(r), 'fix');
  retime(c, r.ratio, r.offset).forEach((x, i) => assert.ok(Math.abs(x.start - A[i].start) < 0.6));
};

test('no tempo', () => assert.deepEqual(check(map(A, (t) => t + 0.1)).slice(0, 2), ['ok', 'ok']));
test('atraso de 3 s e de 12 s: corrige', () => {
  fixed(map(A, (t) => t + 3));
  fixed(map(A, (t) => t - 12));
});
test('25 quadros: corrige', () => fixed(map(A, (t) => (t * 24000) / 25025)));
test('velocidade fora da lista: corrige', () => fixed(map(A, (t) => t * 1.011)));
test('outro corte e outro filme: procura outra', () => {
  assert.deepEqual(check(map(A, (t) => (t < 2500 ? t : t + 40))).slice(0, 2), ['cut', 'bad']);
  assert.deepEqual(check(film(2)).slice(0, 2), ['different', 'bad']);
});
test('poucas falas: não julga', () => assert.equal(check(A.slice(0, 10))[1], ''));
