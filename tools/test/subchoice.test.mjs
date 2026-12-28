// Regras da escolha de legenda. Rodar: npm test
import test from 'node:test';
import assert from 'node:assert/strict';
import * as C from '../../src/js/lib/subchoice.js';

const file = (name, info) => C.videoRelease({ behaviorHints: { filename: name } }, info);
let id = 0;
const sub = (name, more) => Object.assign({ id: String(++id), lang: 'pob', addon: 'OpenSubtitles v3', movieReleaseName: name, subtitleFileName: name + '.srt' }, more);
const ia = () => ({ id: 'ia', lang: 'pob', addon: 'IA', url: 'http://pc/sub/x.srt' });
const isAi = (s) => s.addon === 'IA';
const cues = (n, step, text) => Array.from({ length: n }, (_, i) => ({ start: i * step, end: i * step + 2, text: text || 'Olá.' }));

const VIDEO = file('Some.Movie.2010.1080p.BluRay.x264-SPARKS.mkv');

test('lê as marcas do nome', () => {
  const p = C.parseRelease('Show.Name.S02E05.Title.1080p.AMZN.WEB-DL.DDP5.1.H.264-NTb.pt-BR.srt');
  assert.deepEqual([p.sources, p.group, p.service, p.res, p.episode], [['web'], 'NTb', 'Amazon', 1080, { season: 2, from: 5, to: 5 }]);
  assert.equal(C.parseRelease('Movie.2010.1080p.WEB-DL.H.264-playWEB').group, 'playWEB');
  assert.equal(C.parseRelease('Movie 1986 1080p BluRay x264-[YTS.AM]').group, 'YTS');
  assert.equal(C.parseRelease('Movie (1986) Criterion (1080p BluRay x265 10bit Tigole)').group, 'Tigole');
  assert.equal(C.parseRelease('Movie.2025.1080p.WEB.H264-AccomplishedYak_ptBR.srt').group, 'AccomplishedYak');
});

test('palavra do título não vira marca', () => {
  assert.deepEqual(C.parseRelease("Charlotte's Web 2006 DVDRip XviD-DoNE").sources, ['dvd']);
  assert.equal(C.parseRelease('Spider-Man').group, '');
  assert.equal(C.parseRelease('Movie.2010.WEB-DL').group, '');
  assert.equal(C.parseRelease('Uncut.Gems.2019.1080p.BluRay').edition, '');
  assert.equal(C.parseRelease('Mad.Max.1979.1080p.BluRay').service, '');
  assert.equal(C.parseRelease('The.Force.Awakens.2015').forced, false);
  assert.deepEqual(C.parseRelease('Show.S01E33.HDTV-.AnimesTelecine').sources, ['hdtv']);
});

test('episódio: formatos e faixa', () => {
  assert.deepEqual(C.episodeOf('Os Simpsons - T35E5 A Casa'), { season: 35, from: 5, to: 5 });
  assert.deepEqual(C.episodeOf('Gumball - 1x02 - The Assistant'), { season: 1, from: 2, to: 2 });
  assert.deepEqual(C.episodeOf('Show.S09E01-E20.DVDRip'), { season: 9, from: 1, to: 20 });
  assert.deepEqual(C.episodeOf('Show.S01E05.720p'), { season: 1, from: 5, to: 5 });
  assert.equal(C.episodeOf('Movie.1920x1080.x264'), null);
});

test('ordem: mesmo grupo, mesmo tipo, sem informação, outro tipo, gravação', () => {
  const list = [sub('Some.Movie.2010.TS.XviD-ABC'), sub('Some.Movie.2010.WEB-DL.x264-FGT'), sub('Some Movie'), sub('Some.Movie.2010.720p.BRRip.x264-YIFY'), sub('Some.Movie.2010.720p.BluRay.x264-SPARKS')];
  const r = C.rank(list, VIDEO);
  assert.deepEqual(r.map((x) => list.indexOf(x.sub)), [4, 3, 2, 1, 0]);
  assert.deepEqual(r.map((x) => x.fit), ['good', 'good', 'unknown', 'weak', 'no']);
});

test('uma legenda para vários grupos', () => {
  const r = C.rank([sub('BluRay.x264-OTHER / SPARKS')], VIDEO)[0];
  assert.equal(r.group, true);
  assert.equal(C.describe(r, VIDEO), 'BluRay · SPARKS');
});

test('campos do addon completam o nome', () => {
  const r = C.rank([sub('Some Movie', { releaseFormat: 'BluRay', releaseGroup: 'SPARKS' })], VIDEO)[0];
  assert.equal(r.fit, 'good');
});

test('quadros por segundo: 25 contra 23,976 é outra versão', () => {
  const v = file('Some.Movie.2010.1080p.BluRay.x264-SPARKS.mkv', { fps: 23.976 });
  const r = C.rank([sub('Some.Movie.2010.BluRay-A', { fpsMilli: 25000 }), sub('Some.Movie.2010.BluRay-B', { fpsMilli: 23976 })], v);
  assert.deepEqual(r.map((x) => [x.rel.fps, x.fit]), [[23.976, 'good'], [25, 'weak']]);
});

test('versão estendida não combina com a normal', () => {
  assert.notEqual(C.rank([sub('Some.Movie.2010.EXTENDED.1080p.BluRay.x264-SPARKS')], VIDEO)[0].fit, 'good');
});

test('nunca sozinhas: outro episódio, forçada, gravação', () => {
  const v = file('Show.S01E05.720p.WEB-DL-NTb.mkv', { season: 1, episode: 5 });
  const why = (n) => C.rank([sub(n)], v)[0].why;
  assert.equal(why('Show.S01E06.720p.WEB-DL-NTb'), 'episode');
  assert.equal(why('Show.S01E05.WEB-DL.pt-BR.forced'), 'forced');
  assert.equal(why('Show.S01E05.HDCAM'), 'cam');
  assert.equal(why('Show.S01E05.WEB-DL'), '');
});

test('anime: vale o número do arquivo ou o pedido', () => {
  const v = file('Show.S02E09.1080p.WEB-DL.mkv', { season: 1, episode: 33 });
  assert.equal(C.rank([sub('Show.S01E33.WEB-DL')], v)[0].why, '');
  assert.equal(C.rank([sub('Show.S02E09.WEB-DL')], v)[0].why, '');
});

test('nome do arquivo vale mais que o do pacote', () => {
  const v = C.videoRelease({ name: 'Addon\n1080p', title: 'Show.S01.COMPLETE.BluRay-PACK\nShow.S01E02.WEB-DL.x264-NTb.mkv\n10 GB', behaviorHints: { filename: 'Show.S01E02.WEB-DL.x264-NTb.mkv' } });
  assert.deepEqual([v.sources, v.group], [['web'], 'NTb']);
});

test('escolha: espera os lentos, menos quando já combina', () => {
  const good = C.rank([sub('Some.Movie.2010.BluRay-X')], VIDEO);
  const unknown = C.rank([sub('Some Movie')], VIDEO);
  assert.ok(C.pick(good, ['pob'], {}));
  assert.equal(C.pick(unknown, ['pob'], {}), null);
  assert.ok(C.pick(unknown, ['pob'], { waited: true }));
});

test('escolha: pessoas antes da IA só se não for de outra versão', () => {
  const o = { isAi };
  const done = { done: true };
  assert.equal(C.pick(C.rank([ia(), sub('Some Movie')], VIDEO, o), ['pob'], done).ai, false);
  assert.equal(C.pick(C.rank([ia(), sub('Some.Movie.2010.WEB-DL')], VIDEO, o), ['pob'], done).ai, true);
  assert.equal(C.pick(C.rank([ia(), sub('Some.Movie.2010.WEB-DL')], VIDEO, o), ['pob'], { waited: true }), null);
  assert.equal(C.pick(C.rank([sub('Some.Movie.2010.WEB-DL')], VIDEO, o), ['pob'], done).fit, 'weak');
});

test('escolha: o idioma preferido continua na frente', () => {
  const r = C.rank([sub('Some.Movie.2010.1080p.BluRay.x264-SPARKS', { lang: 'por' }), sub('Some Movie')], VIDEO);
  assert.equal(C.pick(r, ['pob', 'por'], { done: true }).sub.lang, 'pob');
  assert.equal(C.pick(C.rank([sub('Some.Movie.forced')], VIDEO), ['pob'], { done: true }), null);
});

test('lembrada: a mesma; no outro episódio, o mesmo grupo', () => {
  const list = [sub('Some.Movie.2010.1080p.BluRay.x264-SPARKS'), sub('Some.Movie.2010.WEB-DL-FGT')];
  const saved = C.memory(C.rank(list, VIDEO)[1], 'tt1');
  const r = C.recall(C.rank(list, VIDEO), saved, 'tt1', {});
  assert.equal(r.exact, true);
  assert.equal(r.item.sub, list[1]);
  assert.equal(C.recall(C.rank([list[0]], VIDEO), saved, 'tt1', {}), null); // ainda pode chegar
  assert.equal(C.recall(C.rank([list[0]], VIDEO), saved, 'tt1', { done: true }).exact, false);
  const v = file('Show.S01E02.WEB-DL.mkv');
  const next = [sub('Show.S01E02.WEB-DL-NTb'), sub('Show.S01E02.WEB-DL-FLUX')];
  const mem = { kind: 'addon', lang: 'pob', ia: false, addon: 'OpenSubtitles v3', id: 'x', video: 'tt1:1:1', group: 'FLUX' };
  assert.equal(C.recall(C.rank(next, v, { remembered: mem }), mem, 'tt1:1:2', {}).item.sub, next[1]);
});

test('lembrada no formato antigo (só idioma, tipo e addon)', () => {
  const list = [sub('Some.Movie.2010.WEB-DL'), sub('Some.Movie.2010.BluRay')];
  assert.equal(C.recall(C.rank(list, VIDEO), { kind: 'addon', lang: 'pob', ia: false, addon: 'OpenSubtitles v3' }, 'tt1', {}).item.sub, list[1]);
});

test('junta as de mesmo tempo ("g") e as de mesmo nome; "g" vazio não junta', () => {
  const list = [sub('A.BluRay-X', { g: '1' }), sub('B.BluRay-Y', { g: '1' }), sub('C.BluRay-Z', { g: '' }), sub('D.BluRay-W', { g: '' }), sub('C.BluRay-Z', { g: '7' })];
  const j = C.join(C.rank(list, VIDEO));
  assert.equal(j.length, 3);
  assert.equal(j.reduce((n, r) => n + 1 + r.more.length, 0), 5);
  assert.ok(C.join(C.rank(list, VIDEO), (r) => r.sub === list[1]).some((r) => r.sub === list[1] && r.more.length === 1));
});

test('lista curta: poucas linhas, a ligada sempre aparece', () => {
  const list = [];
  for (let i = 0; i < 20; i++) list.push(sub('Some Movie versao ' + i + 'a'));
  for (let i = 0; i < 9; i++) list.push(sub('Some.Movie.WEB-DL.' + i + 'a'));
  for (let i = 0; i < 9; i++) list.push(sub('Filme ' + i + 'x', { lang: 'eng' }));
  list.push(sub('Some.Movie.2010.BluRay-X'), sub('Filme PT', { lang: 'por' }), ia());
  const r = C.rank(list, VIDEO, { isAi });
  const s = C.shortList(r, ['pob', 'por']);
  assert.equal(s.length, 6); // 4 pt-BR + IA + 1 pt-PT
  assert.equal(s[0].fit, 'good');
  assert.ok(C.shortList(r, ['pob', 'por'], (x) => x.sub === list[25]).some((x) => x.sub === list[25]));
});

test('arquivo baixado: poucas falas, passa do fim, acaba cedo, letras trocadas, sons', () => {
  assert.equal(C.checkFile(cues(30, 200), 7000).problem, 'forced');
  assert.equal(C.checkFile(cues(1000, 7), 5400).problem, 'longer');
  assert.equal(C.checkFile(cues(500, 7), 7000).problem, 'partial');
  assert.equal(C.checkFile(cues(1000, 7, 'n\ufffdo'), 7100).problem, 'broken');
  assert.deepEqual(C.checkFile(cues(1000, 7), 7100), { problem: '', hi: false });
  assert.equal(C.checkFile(cues(1000, 7, '[porta bate]'), 0).hi, true);
  assert.equal(C.checkFile([], 0).problem, 'broken');
});

test('o que se descobriu do arquivo muda a ordem', () => {
  const list = [sub('Some.Movie.2010.1080p.BluRay.x264-SPARKS'), sub('Some Movie')];
  const facts = {};
  facts[list[0].id] = { timing: 'bad' };
  facts[list[1].id] = { timing: 'ok' };
  assert.deepEqual(C.rank(list, VIDEO, { facts }).map((r) => [r.sub, r.fit]), [[list[1], 'good'], [list[0], 'weak']]);
});

test('addon que não informa nada não quebra', () => {
  const r = C.rank([{ id: 'x', lang: 'pob', url: 'http://a/x.srt' }], C.videoRelease(null))[0];
  assert.equal(r.fit, 'unknown');
  assert.equal(C.describe(r, C.videoRelease(null)), '');
});
