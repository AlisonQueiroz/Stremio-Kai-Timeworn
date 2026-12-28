// Detalhes: informações à esquerda; à direita, episódios (séries) ou fontes (streams).
import { h, clear, loadVisibleImages } from '../lib/dom.js';
import * as nav from '../lib/nav.js';
import * as addons from '../api/addons.js';
import * as stremio from '../api/stremio.js';
import * as server from '../api/server.js';
import * as downloads from '../api/downloads.js';
import * as wake from '../api/wake.js';
import * as hero from '../api/hero.js';
import * as store from '../lib/store.js';
import { fixSymbols } from '../lib/glyphs.js';
import { toast, spinnerLine, menu, fmtTime } from '../ui.js';
import * as router from '../router.js';
import { openPlayer } from './player.js';
import * as extras from '../api/extras.js';
import { smallThumb } from '../lib/img.js';
import { isAnime } from '../api/skip.js';
import { t } from '../lib/i18n.js';

export function openDetails(type, id, opts) {
  router.push(DetailsView(type, id, opts || {}));
}

export function sortedVideos(meta) {
  return (meta.videos || [])
    .filter((v) => v && v.id)
    .slice()
    .sort((a, b) => {
      const sa = a.season === 0 ? 9999 : a.season || 0;
      const sb = b.season === 0 ? 9999 : b.season || 0;
      return sa - sb || (a.episode || 0) - (b.episode || 0);
    });
}

// Torrents que a TV está medindo: nunca dois arquivos do mesmo ao mesmo tempo (o primeiro a acabar encerraria o
// outro), nem se a medição anterior, de uma lista já fechada, ainda está terminando.
const busy = {};

function DetailsView(type, id, opts) {
  const el = h('div.view');
  const bg = h('img.details-bg', { alt: '' });
  const info = h('div.details-info', null, spinnerLine(t('Carregando...')));
  const panel = h('div.details-panel');
  el.appendChild(bg);
  el.appendChild(h('div.details-shade'));
  el.appendChild(info);
  el.appendChild(panel);

  let meta = null;
  let mode = 'none';
  let season = null;
  let streamsVideo = null;
  let stopMeasuring = null;
  let streamsToken = 0; // muda a cada lista de fontes aberta: reabrir o mesmo episódio é outra lista
  let refreshOnPc = null; // atualiza a marca "No PC" da lista de fontes aberta (ao voltar do player)
  let alive = true;
  let watchBtn = null;
  let libBtn = null;
  let tmdbInfo = null;

  const isSeries = () => meta && sortedVideos(meta).length > 0 && meta.type !== 'movie';

  function movieVideoId() {
    return (meta.behaviorHints && meta.behaviorHints.defaultVideoId) || meta.id;
  }

  function nextUpVideo() {
    const vids = sortedVideos(meta);
    const li = stremio.libraryItem(meta.id);
    if (li && li.state && li.state.video_id) {
      const i = vids.findIndex((v) => v.id === li.state.video_id);
      if (i >= 0) return vids[i];
    }
    return vids.filter((v) => v.season !== 0)[0] || vids[0];
  }

  function renderInfo() {
    clear(info);
    const logo = h('img.details-logo', { alt: '' });
    const title = h('div.details-title', { text: meta.name });
    title.style.display = 'none';
    logo.onerror = () => {
      logo.style.display = 'none';
      title.style.display = '';
    };
    logo.src = meta.logo || hero.logo(meta.id);
    const parts = [];
    if (meta.releaseInfo || meta.year) parts.push(meta.releaseInfo || meta.year);
    if (meta.runtime) parts.push(meta.runtime);
    if (isSeries()) {
      const seasons = uniqueSeasons().filter((s) => s !== 0);
      if (seasons.length) parts.push(t(seasons.length > 1 ? '{n} temporadas' : '{n} temporada', { n: seasons.length }));
    }
    const metaLine = h('div.details-meta', { text: parts.join('  ·  ') });
    const ratingsEl = h('div.ratings');
    renderRatings(ratingsEl, meta.imdbRating ? [{ cls: 'imdb', label: 'IMDb', value: String(meta.imdbRating) }] : []);
    const genres = h(
      'div.details-genres',
      null,
      (meta.genres || meta.genre || []).slice(0, 5).map((g) => h('span', { text: g }))
    );
    const desc = h('div.details-desc', { text: meta.description || '' });
    const cast = (meta.cast || []).slice(0, 5);
    const director = (meta.director || []).slice(0, 2);
    // Texto vindo do addon entra como texto, nunca como HTML (um addon malicioso não injeta código).
    const castLine = h('div.details-cast', null, [
      director.length ? h('b', { text: t('Direção: ') }) : null,
      director.length ? director.join(', ') + '   ' : null,
      cast.length ? h('b', { text: t('Elenco: ') }) : null,
      cast.length ? cast.join(', ') : null,
    ]);

    watchBtn = h('div.btn.primary', { focusable: true, 'data-autofocus': '', onSelect: onWatch });
    libBtn = h('div.btn', { focusable: true, onSelect: toggleLibrary });
    const dlBtn = server.baseUrl() ? h('div.btn', { focusable: true, html: '<span class="ico">⬇</span>' + t('Baixar para depois'), onSelect: onDownload }) : null;
    updateButtons();
    info.appendChild(logo);
    info.appendChild(title);
    info.appendChild(metaLine);
    info.appendChild(ratingsEl);
    info.appendChild(genres);
    info.appendChild(desc);
    info.appendChild(castLine);
    info.appendChild(h('div.details-buttons', { 'data-group': '' }, [watchBtn, libBtn, dlBtn]));
    loadExtras({ logo: logo, title: title, desc: desc, castLine: castLine, ratingsEl: ratingsEl });
  }

  function renderRatings(el, list) {
    clear(el);
    list.forEach((r) => el.appendChild(h('span.rating', { cls: r.cls }, [h('b', { text: r.label }), r.value])));
    el.style.display = list.length ? '' : 'none';
  }

  // Notas extras e dados em PT-BR (TMDB/MDBList opcionais, AniList sem chave).
  function loadExtras(ui) {
    extras
      .ratings(meta, isAnime(meta))
      .then((list) => alive && renderRatings(ui.ratingsEl, list))
      .catch(() => {});
    if (!extras.hasTmdb()) return;
    extras
      .localized(meta)
      .then((loc) => {
        if (!alive || !loc) return;
        tmdbInfo = loc;
        if (loc.overview) ui.desc.textContent = loc.overview;
        if (loc.title) ui.title.textContent = loc.title;
        if (loc.logo) {
          ui.logo.style.display = '';
          ui.title.style.display = 'none';
          ui.logo.src = loc.logo;
        }
        if (loc.cast.length) {
          const row = h(
            'div.cast-row',
            null,
            loc.cast.slice(0, 7).map((c) =>
              h('div.cast', null, [
                h('div.ph', null, c.photo ? h('img', { src: c.photo, alt: '' }) : null),
                h('div.nm', { text: c.name }),
                h('div.ch', { text: c.character }),
              ])
            )
          );
          ui.castLine.parentNode.replaceChild(row, ui.castLine);
        }
        if (mode === 'episodes') localizeEpisodes();
      })
      .catch(() => {});
  }

  // Troca títulos/sinopses dos episódios visíveis pelos do TMDB em PT-BR.
  function localizeEpisodes() {
    if (!tmdbInfo || tmdbInfo.tmdbType !== 'tv' || season === null) return;
    const forSeason = season;
    extras
      .seasonPt(tmdbInfo.tmdbId, season)
      .then((map) => {
        if (!alive || mode !== 'episodes' || forSeason !== season) return;
        Array.prototype.forEach.call(panel.querySelectorAll('.episode'), (row) => {
          const ep = map[row.__episode];
          if (!ep) return;
          if (ep.name) row.querySelector('.ep-title').textContent = row.__episode + '. ' + ep.name;
          if (ep.overview) row.querySelector('.ep-desc').textContent = ep.overview;
        });
      })
      .catch(() => {});
  }

  function updateButtons() {
    const li = stremio.libraryItem(meta.id);
    let label = t('Assistir');
    if (li && li.state && li.state.timeOffset > 0) {
      const ep = isSeries() ? sortedVideos(meta).find((v) => v.id === li.state.video_id) : null;
      label = t('Continuar') + (ep ? ' T' + ep.season + 'E' + ep.episode : '');
    }
    watchBtn.innerHTML = '<span class="ico">▶</span>' + label;
    libBtn.innerHTML = stremio.isInLibrary(meta.id) ? '<span class="ico">✓</span>' + t('Na biblioteca') : '<span class="ico">＋</span>' + t('Biblioteca');
  }

  function onWatch() {
    if (isSeries()) {
      const v = nextUpVideo();
      if (v) showStreams(v, true);
    } else {
      showStreams({ id: movieVideoId(), title: meta.name }, true);
    }
  }

  // ---------- Baixar para depois (no PC) ----------
  function epLabel(v) {
    return 'T' + v.season + 'E' + v.episode + (v.name || v.title ? ' · ' + (v.name || v.title) : '');
  }

  function onDownload() {
    if (!isSeries()) return downloadPrefs([{ id: movieVideoId(), title: meta.name }]);
    const vids = sortedVideos(meta);
    const next = nextUpVideo() || vids[0];
    const seasonVids = vids.filter((v) => v.season === next.season);
    menu(
      t('Baixar para depois'),
      [
        { label: t('Só um episódio'), sub: epLabel(next), value: 'one', checked: true },
        { label: t('Temporada {s} inteira', { s: next.season }), sub: t('{n} episódios', { n: seasonVids.length }), value: 'season' },
        { label: t('Série inteira'), sub: t('{n} episódios', { n: vids.length }), value: 'all' },
        { label: t('Escolher episódios...'), value: 'custom' },
      ],
      {
        center: true,
        onPick: (v) => {
          if (v === 'one') downloadPrefs([next]);
          else if (v === 'season') downloadPrefs(seasonVids);
          else if (v === 'all') downloadPrefs(vids);
          else pickSeason(next.season, {});
        },
      }
    );
  }

  function pickSeason(current, selected) {
    const seasons = uniqueSeasons();
    if (seasons.length <= 1) return pickEpisodes(current, selected);
    menu(
      t('Escolha a temporada'),
      seasons.map((sn) => ({ label: t('Temporada {s}', { s: sn }), value: sn, checked: sn === current })),
      { onPick: (sn) => pickEpisodes(sn, selected) }
    );
  }

  // Seleção múltipla: cada escolha marca/desmarca e o menu reabre; "Baixar selecionados" confirma.
  function pickEpisodes(sn, selected) {
    const vids = sortedVideos(meta).filter((v) => v.season === sn);
    const count = Object.keys(selected).length;
    const opts = [
      { label: t('Baixar selecionados ({n})', { n: count }), value: '__ok' },
      { label: t('Outra temporada...'), value: '__season' },
    ].concat(vids.map((v) => ({ label: (selected[v.id] ? '● ' : '○ ') + epLabel(v), value: v.id, checked: !!selected[v.id] })));
    menu(t('Escolher episódios'), opts, {
      onPick: (id) => {
        if (id === '__ok') {
          const all = sortedVideos(meta).filter((v) => selected[v.id]);
          if (!all.length) return toast(t('Nenhum episódio selecionado.'));
          return downloadPrefs(all);
        }
        if (id === '__season') return pickSeason(sn, selected);
        if (selected[id]) delete selected[id];
        else selected[id] = true;
        pickEpisodes(sn, selected);
      },
    });
  }

  const AUDIO_OPTS = [
    { v: 'pt', l: 'Português (dublado)' },
    { v: 'en', l: 'Inglês (original)' },
    { v: 'dual', l: 'Dual áudio (português + inglês)' },
    { v: 'any', l: 'Qualquer' },
  ];
  const QUALITY_OPTS = [
    { v: '1080', l: '1080p' },
    { v: '2160', l: '4K' },
    { v: '720', l: '720p' },
    { v: 'best', l: 'Melhor disponível' },
  ];
  const SIZE_OPTS = [0, 2, 4, 8, 15];

  function downloadPrefs(videos) {
    const p = downloads.prefs();
    const a = AUDIO_OPTS.find((x) => x.v === p.audio) || AUDIO_OPTS[0];
    const q = QUALITY_OPTS.find((x) => x.v === String(p.quality)) || QUALITY_OPTS[0];
    const sizeLabel = p.maxGB ? t('até {n} GB por arquivo', { n: p.maxGB }) : t('sem limite de tamanho');
    const what = videos.length === 1 ? videos[0].title || epLabel(videos[0]) : t('{n} episódios', { n: videos.length });
    menu(
      t('Baixar: {w}', { w: what }),
      [
        { label: t('Áudio: {x}', { x: t(a.l) }) + '  ›', sub: t('Trocar · a legenda pt-BR vem junto (se não existir, é traduzida)'), value: 'audio' },
        { label: t('Qualidade: {x}', { x: t(q.l) }) + '  ›', sub: t('Trocar · se não houver, pega a mais próxima abaixo'), value: 'quality' },
        { label: t('Tamanho: {x}', { x: sizeLabel }) + '  ›', sub: t('Trocar · limite por arquivo'), value: 'size' },
        { label: '⬇ ' + t('Baixar'), sub: t(a.l) + ' · ' + t(q.l) + ' · ' + sizeLabel, value: 'go', checked: true },
      ],
      {
        center: true,
        onPick: (v) => {
          if (v === 'go') return sendDownload(videos, p);
          const choose = (title, list, cur, key) =>
            menu(title, list.map((x) => ({ label: x.l, value: x.v, checked: x.v === cur })), {
              onPick: (val) => {
                p[key] = val;
                downloads.savePrefs(p);
                downloadPrefs(videos);
              },
            });
          if (v === 'audio') choose(t('Áudio preferido'), AUDIO_OPTS.map((x) => ({ v: x.v, l: t(x.l) })), p.audio, 'audio');
          else if (v === 'quality') choose(t('Qualidade'), QUALITY_OPTS.map((x) => ({ v: x.v, l: t(x.l) })), String(p.quality), 'quality');
          else
            choose(
              t('Tamanho máximo por arquivo'),
              SIZE_OPTS.map((n) => ({ v: n, l: n ? t('até {n} GB', { n: n }) : t('Sem limite') })),
              p.maxGB,
              'maxGB'
            );
        },
      }
    );
  }

  function sendDownload(videos, p) {
    const streamAddons = addons.withResource('stream', meta.type, videos[0].id).map((a) => a.transportUrl);
    if (!streamAddons.length) return toast(t('Nenhum addon de fontes na sua conta.'));
    downloads
      .add({
        type: meta.type,
        metaId: meta.id,
        title: meta.name,
        poster: meta.poster,
        prefs: p,
        addons: streamAddons,
        videos: videos.map((v) => ({
          videoId: v.id,
          season: isSeries() ? v.season : null,
          episode: isSeries() ? v.episode : null,
          subtitle: isSeries() ? epLabel(v) : null,
        })),
      })
      .then((r) => {
        const n = (r && r.added && r.added.length) || 0;
        toast(n ? t('{n} na fila de downloads. Acompanhe na aba Downloads.', { n: n }) : t('Já estava na fila de downloads.'), 5000);
      })
      .catch(() => toast(t('O serviço de downloads do PC não respondeu.'), 5000));
  }

  function toggleLibrary() {
    const inLib = stremio.isInLibrary(meta.id);
    stremio.setInLibrary(meta, !inLib).then(() => {
      updateButtons();
      toast(inLib ? t('Removido da biblioteca') : t('Adicionado à biblioteca'));
    });
  }

  function uniqueSeasons() {
    const out = [];
    sortedVideos(meta).forEach((v) => {
      const s = v.season || 0;
      if (out.indexOf(s) < 0) out.push(s);
    });
    return out;
  }

  // ---------- Episódios ----------
  // Saiu da lista de fontes: ninguém mais acompanha a medição.
  function leaveStreams() {
    if (stopMeasuring) stopMeasuring();
    stopMeasuring = null;
    streamsVideo = null;
    streamsToken++;
  }

  function showEpisodes(focusVideoId) {
    leaveStreams();
    mode = 'episodes';
    clear(panel);
    const seasons = uniqueSeasons();
    if (season === null) {
      const nu = nextUpVideo();
      season = nu ? nu.season || 0 : seasons[0];
    }
    panel.appendChild(h('div.panel-head', null, h('h2', { text: t('Episódios') })));
    const chips = h(
      'div.seasons',
      { 'data-scroll-x': '', 'data-group': '', 'data-pad': '60' },
      seasons.map((s) =>
        h('div.chip', {
          focusable: true,
          cls: s === season ? 'active' : '',
          text: s === 0 ? t('Especiais') : t('Temporada {n}', { n: s }),
          onSelect: () => {
            season = s;
            showEpisodes();
            const first = panel.querySelector('.episode');
            if (first) nav.focus(first);
          },
        })
      )
    );
    panel.appendChild(chips);
    const list = h('div.list', { 'data-scroll-y': '', 'data-pad-y': '120', 'data-group': '', 'data-vertical': '' });
    list.style.top = '190px';
    const li = stremio.libraryItem(meta.id);
    let focusEl = null;
    sortedVideos(meta)
      .filter((v) => (v.season || 0) === season)
      .forEach((v) => {
        const thumb = h('div.thumb');
        if (v.thumbnail) {
          const im = h('img', { alt: '' });
          im.setAttribute('data-lazy', smallThumb(v.thumbnail));
          im.onerror = () => (im.style.display = 'none');
          thumb.appendChild(im);
        }
        let sub = t('Episódio {n}', { n: v.episode || '?' });
        if (v.released) sub += ' · ' + formatDate(v.released);
        const inProgress = li && li.state && li.state.video_id === v.id && li.state.timeOffset > 0;
        if (inProgress) sub += ' · ' + t('parou em {time}', { time: fmtTime(li.state.timeOffset / 1000) });
        const row = h('div.episode', { focusable: true, onSelect: () => showStreams(v, true) }, [
          thumb,
          h('div.ep-info', null, [
            h('div.ep-title', { text: (v.episode ? v.episode + '. ' : '') + (v.name || v.title || t('Episódio')) }),
            h('div.ep-sub', { text: sub }),
            h('div.ep-desc', { text: v.overview || v.description || '' }),
          ]),
        ]);
        row.__episode = v.episode;
        if (v.id === focusVideoId || (!focusVideoId && inProgress)) focusEl = row;
        list.appendChild(row);
      });
    panel.appendChild(list);
    // Ao entrar na lista, cai no episódio em andamento (ou no primeiro), não no mais próximo.
    list.__last = focusEl || list.firstChild;
    localizeEpisodes();
    loadVisibleImages(panel, 300);
    if (focusEl && focusVideoId) setTimeout(() => nav.focus(focusEl), 0);
  }

  // ---------- Fontes (como no Kai do PC: filtro por addon, debrid primeiro) ----------
  function addonRank(a) {
    const n = (a.manifest.name || '') + ' ' + a.transportUrl;
    if (/realdebrid|alldebrid|premiumize|debridlink|torbox|easydebrid|offcloud|\bRD\b/i.test(n)) return 0;
    if (/torrentio/i.test(n)) return 1;
    return 2;
  }

  function runtimeMinutes() {
    const r = String(meta.runtime || '');
    const hMatch = r.match(/(\d+)\s*h/i);
    const mMatch = r.match(/(\d+)\s*min/i);
    const mins = (hMatch ? parseInt(hMatch[1], 10) * 60 : 0) + (mMatch ? parseInt(mMatch[1], 10) : 0);
    return mins || (isSeries() ? 45 : 110);
  }

  function streamText(s) {
    return (s.name || '') + ' ' + (s.title || s.description || '');
  }

  // Taxa estimada do arquivo (tamanho ÷ duração), em Mbps. 0 se o addon não informa o tamanho.
  function streamMbps(s) {
    const m = streamText(s).match(/(\d+(?:[.,]\d+)?)\s*(GB|MB)\b/i);
    if (!m) return 0;
    const mb = parseFloat(m[1].replace(',', '.')) * (m[2].toUpperCase() === 'GB' ? 1024 : 1);
    return (mb * 8) / (runtimeMinutes() * 60);
  }

  // Seeds informados pelo addon (Torrentio: "👤 123"). -1 se não informa.
  function streamSeeds(s) {
    const m = streamText(s).match(/👤\s*(\d+)/) || streamText(s).match(/seed(?:s|ers)?\W{0,3}(\d+)/i);
    return m ? parseInt(m[1], 10) : -1;
  }

  // Quão fluida a fonte deve tocar: links diretos primeiro; torrents por seeds ÷ taxa que o vídeo precisa
  // (muitos seeds num arquivo leve = melhor; um 4K de 20 GB precisa de muito mais gente enviando).
  function fluency(s) {
    if (!server.needsServer(s)) return Infinity;
    const seeds = streamSeeds(s);
    if (seeds < 0) return -1;
    return (seeds / Math.max(streamMbps(s) || 8, 2)) * langFactor(s);
  }

  // Idiomas de áudio pelo título da fonte. O Torrentio põe bandeiras (🇬🇧 / 🇷🇺) quando há mais de um idioma
  // ou o idioma não é inglês; sem bandeira e sem título em cirílico, o lançamento costuma ser só em inglês.
  // Retorna { pt, en, other } (booleans) ou null se não dá para saber.
  function audioLangs(s) {
    const text = streamText(s);
    const r = { pt: false, en: false, other: false };
    // Grupos brasileiros comuns que não marcam o idioma no título.
    const brGroup = /starck|bludv|lapumia|comando|makingoff|torrent ?dos ?filmes|vaca ?torrent|acesse/i.test(text);
    const flags = text.match(/(?:\uD83C[\uDDE6-\uDDFF]){2}/g) || [];
    // Muitas bandeiras (ex.: YTS com 20+) são as LEGENDAS incluídas, não o áudio: não dá para deduzir por elas.
    const flagsAreSubs = flags.length >= 3;
    const flagPt = !flagsAreSubs && /🇧🇷|🇵🇹/.test(text);
    if (flagPt || /dublad|nacional|pt-?br|portugu/i.test(text) || brGroup || (/\bdual\b/i.test(text) && /[ãõçâêô]/i.test(text))) r.pt = true;
    if ((!flagsAreSubs && /🇬🇧|🇺🇸/.test(text)) || /\benglish\b/i.test(text)) r.en = true;
    // Outras bandeiras (pares de "regional indicators") que não são BR/PT/GB/US.
    if (!flagsAreSubs && flags.some((f) => ['🇧🇷', '🇵🇹', '🇬🇧', '🇺🇸'].indexOf(f) < 0)) r.other = true;
    const cyr = /[Ѐ-ӿ]/.test(text);
    if (cyr) r.other = true;
    // Lançamento russo: a 🇬🇧 do Torrentio em geral é da legenda; só conta como áudio se o título disser.
    if (cyr && r.en && !/original|оригинал|\beng\b|английск/i.test(text)) r.en = false;
    // Sem bandeiras (ou só bandeiras de legenda) e sem cirílico: lançamento costuma ter só o áudio original em inglês.
    if ((!flags.length || flagsAreSubs) && !cyr && !r.pt && !/multi/i.test(text)) r.en = true;
    if (!r.pt && !r.en && !r.other) return null;
    return r;
  }

  // Prioridade pelo idioma: português (dublado) > inglês > só outros idiomas.
  // Segue o idioma de legenda preferido: quem usa legenda em inglês prioriza áudio em inglês.
  function prefersPt() {
    return /^(pob|por|pt)/i.test(((store.settings().subtitleLangs || [])[0] || 'pob') + '');
  }

  function langFactor(s) {
    const a = audioLangs(s);
    if (!a) return 1;
    if (a.pt) return prefersPt() ? 3 : 1.5;
    if (a.en) return prefersPt() ? 1 : 3;
    return 0.2;
  }

  function sortByFluency(streams) {
    return streams
      .map((s, i) => ({ s: s, i: i, f: fluency(s) }))
      .sort((a, b) => b.f - a.f || a.i - b.i)
      .map((x) => x.s);
  }

  // Estimativa da taxa do arquivo (tamanho ÷ duração): avisa o que pesa no Wi-Fi da TV (~34 Mbps medidos).
  function streamBadges(s) {
    const text = streamText(s);
    const out = [];
    const a = server.needsServer(s) ? audioLangs(s) : null;
    if (a) {
      if (a.pt) out.push({ t: t('Áudio PT'), ok: true, audio: true });
      if (a.en) out.push({ t: t('Áudio EN'), audio: true });
      if (!a.pt && !a.en) out.push({ t: t('Áudio em outro idioma'), warn: true, audio: true });
    }
    if (/2160p|\b4k\b|uhd/i.test(text)) out.push({ t: '4K' });
    if (/dolby.?vision|\bdovi\b|\bdv\b/i.test(text)) out.push({ t: 'Dolby Vision', warn: true });
    else if (/hdr/i.test(text)) out.push({ t: 'HDR' });
    if (/remux/i.test(text)) out.push({ t: 'REMUX', warn: true });
    const mbps = Math.round(streamMbps(s));
    if (mbps > 0) out.push({ t: '~' + mbps + ' Mbps', warn: mbps > 30 });
    return out;
  }

  function showStreams(video, focusFirst) {
    leaveStreams();
    mode = 'streams';
    streamsVideo = video;
    const token = streamsToken;
    const here = () => alive && streamsToken === token;
    clear(panel);
    const head = isSeries() ? 'T' + video.season + 'E' + video.episode + ' · ' + (video.name || video.title || '') : t('Fontes');
    const filterBtn = h('div.btn.small', { focusable: true, text: t('Todos') + ' ›', onSelect: () => filterMenu() });
    const speedBtn = h('div.btn.small', { focusable: true, text: '⚡ ' + t('Medir velocidade'), onSelect: () => measureSpeeds() });
    const sortBtn = h('div.btn.small', { focusable: true, text: '', onSelect: () => sortMenu() });
    panel.appendChild(h('div.panel-head.stacked', { 'data-group': '' }, [h('h2', { text: head }), speedBtn, sortBtn, filterBtn]));
    const sub = h('div.panel-sub');
    const barFill = h('i');
    panel.appendChild(sub);
    panel.appendChild(h('div.load-bar', null, barFill));
    const list = h('div.list', { 'data-scroll-y': '', 'data-pad-y': '120', 'data-group': '', 'data-vertical': '' });
    list.style.top = '242px';
    panel.appendChild(list);
    const srcs = addons
      .withResource('stream', meta.type, video.id)
      .map((a, i) => ({ a: a, i: i }))
      .sort((x, y) => addonRank(x.a) - addonRank(y.a) || x.i - y.i)
      .map((x) => x.a);
    if (!srcs.length) {
      list.appendChild(h('div.loading-line', { text: t('Nenhum addon de streams instalado (ex.: Torrentio). Instale pela sua conta Stremio.') }));
      return;
    }
    // Um grupo por addon, já na ordem de prioridade; os streams entram no grupo certo ao chegar.
    const groups = srcs.map((a) => {
      const el = h('div.stream-group');
      list.appendChild(el);
      return { addon: a, el: el, count: 0, done: false };
    });
    const loadingLine = spinnerLine(t('Buscando fontes nos addons...'));
    list.appendChild(loadingLine);
    let filter = 'all';
    let pendingCount = srcs.length;
    const all = [];
    let autoFocused = null;
    let serverOk = server.isAvailable();

    function status() {
      if (measuring) return; // a barra mostra o progresso da medição
      const srv = serverOk ? t('Servidor do PC conectado') : t('Servidor do PC não conectado: só links diretos');
      sub.textContent = srv + (pendingCount > 0 ? '  ·  ' + t('{n} addon(s) ainda carregando', { n: pendingCount }) : '  ·  ' + t('{n} fontes', { n: all.length }));
      barFill.style.width = Math.round(((srcs.length - pendingCount) / srcs.length) * 100) + '%';
      const g = groups.find((x) => x.addon.transportUrl === filter);
      filterBtn.textContent = (g ? g.addon.manifest.name : t('Todos')) + ' ›';
    }

    function firstVisibleItem() {
      const items = list.querySelectorAll('.stream');
      for (let i = 0; i < items.length; i++) if (items[i].offsetParent !== null && !items[i].classList.contains('disabled')) return items[i];
      return null;
    }

    function applyFilter() {
      groups.forEach((g) => (g.el.style.display = filter === 'all' || filter === g.addon.transportUrl ? '' : 'none'));
      list.scrollTop = 0;
      status();
      const first = firstVisibleItem();
      if (first) nav.focus(first);
    }

    function filterMenu() {
      const opts = [{ label: t('Todos'), sub: t('{n} fontes', { n: all.length }), value: 'all', checked: filter === 'all' }].concat(
        groups.map((g) => ({
          label: g.addon.manifest.name || g.addon.manifest.id,
          sub: g.done ? t('{n} fontes', { n: g.count }) : t('carregando...'),
          value: g.addon.transportUrl,
          checked: filter === g.addon.transportUrl,
        }))
      );
      menu(t('Mostrar fontes de'), opts, {
        onPick: (v) => {
          filter = v;
          applyFilter();
        },
      });
    }

    // ---------- Medir velocidade ----------
    // Mede a velocidade real das fontes torrent mais promissoras por ~18 s cada, várias ao mesmo tempo (Ajustes >
    // Fontes). Quem lê é o PC (Kai Downloads): o navegador da TV só abre 6 conexões com o mesmo servidor, e as
    // fontes mortas prenderiam todas. Sem esse serviço, a TV mede sozinha, TV_PARALLEL por vez.
    const TV_PARALLEL = 3;
    const setNum = (k) => Math.max(1, Number(store.settings()[k]) || 10);
    const MEASURE_MS = 18000;
    // Uma fonte boa pode levar ~10 s para achar a primeira pessoa (trackers + metadados): antes disso não é morta.
    const DEAD_MS = 18000;
    const MAX_ITEM_MS = MEASURE_MS + 3000; // pior caso de uma fonte (tempo de medir + última leitura)
    let measuring = false;
    let stopRequested = false;
    stopMeasuring = () => measuring && measureSpeeds();
    const run = { total: 0, done: 0, spent: 0, inflight: [], queue: [], parallel: 1, second: false, pcSecs: null, shownSecs: Infinity, timer: null };
    let stopOnPc = null; // medição rodando no PC: pede para parar

    // ---------- Velocidades medidas (guardadas por 3 dias, sobrevivem a reiniciar a TV) ----------
    // v3: as medições anteriores davam "sem resposta" falso (desistiam cedo ou mediam várias fontes juntas com a rede travada).
    // v5: até a v4 guardava o pico, bem acima do que a fonte sustenta.
    const SPEED_KEY = 'speedCache5';
    store.set('speedCache4', null);
    const SPEED_TTL = 3 * 24 * 3600 * 1000;

    function loadSpeeds() {
      const now = Date.now();
      const raw = store.get(SPEED_KEY, {}) || {};
      const out = {};
      Object.keys(raw).forEach((k) => {
        if (raw[k] && now - raw[k].at < SPEED_TTL) out[k] = raw[k];
      });
      return out;
    }

    function saveSpeed(s, speed, extra) {
      const key = server.streamKey(s);
      if (!key) return;
      const cache = loadSpeeds();
      cache[key] = Object.assign({ s: speed, at: Date.now() }, extra || {});
      // Limita o tamanho (localStorage da TV é pequeno): fica com as 400 mais recentes.
      const keys = Object.keys(cache).sort((a, b) => cache[b].at - cache[a].at);
      keys.slice(400).forEach((k) => delete cache[k]);
      store.set(SPEED_KEY, cache);
    }

    function ago(ms) {
      const m = Math.round(ms / 60000);
      if (m < 60) return t('há {n} min', { n: Math.max(1, m) });
      const hrs = Math.round(m / 60);
      if (hrs < 24) return t('há {n} h', { n: hrs });
      return t('há {n} d', { n: Math.round(hrs / 24) });
    }

    // Aplica as medições guardadas às fontes que acabaram de chegar e reordena.
    function applySavedSpeeds(items) {
      const cache = loadSpeeds();
      let any = false;
      items.forEach((el) => {
        const c = cache[server.streamKey(el.__stream)];
        if (!c) return;
        el.__speed = c.cached ? CACHED_SPEED : c.s;
        speedTag(el, el.__stream, { speed: c.s, cached: c.cached }, ago(Date.now() - c.at));
        if (c.audio) audioTag(el, c.audio);
        any = true;
      });
      if (any) applySort();
    }

    // Fontes que o PC já tem (em parte) no disco: tocam sem depender de achar pessoas no torrent.
    function markOnPc(items) {
      addons.pcCache().then((cache) => {
        if (!alive || streamsVideo !== video || !cache) return;
        let any = false;
        items.forEach((el) => {
          const key = server.streamKey(el.__stream);
          const bytes = key && cache[key.split(':')[0]];
          const old = el.querySelector('.s-onpc');
          if (old) old.parentNode.removeChild(old);
          if (!bytes) {
            // O servidor apagou do cache (limite de 2 GB): tira a marca.
            if (el.__onPc) any = true;
            delete el.__onPc;
            return;
          }
          el.__onPc = bytes;
          const tags = el.querySelector('.s-tags');
          const mb = bytes / (1024 * 1024);
          let label = mb >= 1024 ? (mb / 1024).toFixed(1) + ' GB' : Math.round(mb) + ' MB';
          const size = streamText(el.__stream).match(/(\d+(?:[.,]\d+)?)\s*(GB|MB)\b/i);
          if (size) {
            const total = parseFloat(size[1].replace(',', '.')) * (size[2].toUpperCase() === 'GB' ? 1024 : 1);
            if (total > 0) label += ' (' + Math.min(100, Math.round((100 * mb) / total)) + '%)';
          }
          if (tags) tags.insertBefore(h('span.s-tag.ok.s-onpc', { text: '💾 ' + t('No PC: {n}', { n: label }) }), tags.firstChild);
          any = true;
        });
        if (any) applySort();
      });
    }

    // Lê o arquivo do começo, em pedaços seguidos, como o player faz: mede o que a fonte sustenta, e o começo
    // já fica no PC para quando esta fonte for escolhida.
    const PULL_BYTES = 4 * 1024 * 1024;
    function pull(url, onBytes) {
      let offset = 0;
      let x = null;
      let stopped = false;
      const next = () => {
        if (stopped) return;
        let seen = 0;
        x = new XMLHttpRequest();
        x.onprogress = (e) => {
          onBytes(Math.max(0, e.loaded - seen));
          seen = Math.max(seen, e.loaded);
        };
        x.onload = () => {
          const n = (x.response && x.response.byteLength) || 0;
          if (n > seen) onBytes(n - seen);
          offset += PULL_BYTES;
          if (x.status === 206 && n === PULL_BYTES) next();
        };
        x.onerror = () => setTimeout(next, 1000);
        try {
          x.open('GET', url);
          x.setRequestHeader('Range', 'bytes=' + offset + '-' + (offset + PULL_BYTES - 1));
          x.responseType = 'arraybuffer';
          x.send();
        } catch (e) {
          /* ignore */
        }
      };
      next();
      return () => {
        stopped = true;
        if (x) x.abort();
      };
    }

    function measureOne(s) {
      const seriesInfo = isSeries() ? { season: video.season, episode: video.episode } : null;
      // Sem arquivo conhecido, o servidor só abre depois dos metadados: espera no máximo o tempo da medição.
      return server
        .toPlayable(s, seriesInfo, { createTimeout: MEASURE_MS })
        .then((res) => {
          const url = res.url;
          let peers = 0;
          let served = 0; // bytes que o servidor entregou (baixados agora ou já no disco do PC)
          let first = null; // primeira leitura com dados vindos de pessoas: { at, bytes }
          let last = null;
          const stop = pull(url, (n) => (served += n));
          return new Promise((resolve) => {
            const started = Date.now();
            let tick = null;
            let done = false;
            const finish = (result) => {
              if (done) return;
              done = true;
              clearInterval(tick);
              stop();
              const end = () => {
                // Encerra o torrent medido, a não ser que o player tenha acabado de abrir esta mesma fonte.
                if (server.torrentHash(url) !== server.playingHash()) server.removeTorrent(url);
                resolve(result);
              };
              if (!result || (!result.speed && !result.cached)) return end();
              // Áudio real do arquivo (ffprobe no servidor): a bandeira do addon nem sempre é o áudio.
              server
                .tracks(url)
                .then((tr) => {
                  if (tr && tr.audio && tr.audio.length) result.audio = tr.audio.map((a) => String(a.lang || 'und').toLowerCase());
                })
                .catch(() => {})
                .then(end);
            };
            const note = (hs) => {
              if (!hs) return;
              // A contagem recomeçou: o servidor reiniciou no meio, isto não é um resultado.
              if (last && hs.downloaded < last.bytes) return finish(null);
              peers = Math.max(peers, hs.peers);
              if (!hs.downloaded) return;
              last = { at: Date.now(), bytes: hs.downloaded };
              if (!first) first = last;
            };
            // Média desde os primeiros dados (não o pico): é o que o filme vai ter para tocar.
            const sustained = () => (first && last.at - first.at >= 2000 ? ((last.bytes - first.bytes) * 1000) / (last.at - first.at) : 0);
            tick = setInterval(() => {
              if (!here() || stopRequested) return finish(null);
              const elapsed = Date.now() - started;
              if (elapsed >= DEAD_MS && !peers && !first && !served) return finish({ speed: 0, peers: 0 });
              if (elapsed < MEASURE_MS) return server.torrentHealth(url).then(note);
              clearInterval(tick);
              server.torrentHealth(url).then((hs) => {
                note(hs);
                const speed = sustained();
                // Entregou bastante quase sem baixar: o vídeo já está no PC (ex.: fonte que você já assistiu).
                const cached = served >= 3 * PULL_BYTES && speed < 64 * 1024;
                finish({ speed: speed, peers: peers, cached: cached });
              });
            }, 1000);
          });
        })
        .catch(() => ({ speed: 0, peers: 0 }));
    }

    function setSpeedTag(el, text, cls) {
      const old = el.querySelector('.s-speed');
      if (old) old.parentNode.removeChild(old);
      const tags = el.querySelector('.s-tags');
      if (tags) tags.insertBefore(h('span.s-tag.s-speed', { cls: cls || '', text: '⚡ ' + text }), tags.firstChild);
    }

    const CACHED_SPEED = 1e9; // ordena "já no PC" acima de qualquer velocidade medida

    function audioTag(el, langs) {
      const short = { por: 'PT', pob: 'PT', pt: 'PT', eng: 'EN', en: 'EN', rus: 'RU', ru: 'RU', ukr: 'UK', spa: 'ES', fre: 'FR', fra: 'FR', ita: 'IT', ger: 'DE', deu: 'DE', jpn: 'JA', und: '?' };
      const uniq = langs.map((l) => short[l] || l.toUpperCase()).filter((v, i, a) => a.indexOf(v) === i);
      const has = (x) => uniq.indexOf(x) >= 0;
      const onlyUnknown = uniq.every((x) => x === '?');
      el.__audioFactor = has('PT') ? (prefersPt() ? 3 : 1.5) : has('EN') ? (prefersPt() ? 1 : 3) : onlyUnknown ? 1 : 0.2;
      Array.prototype.slice.call(el.querySelectorAll('.s-audio')).forEach((x) => x.parentNode.removeChild(x));
      const tags = el.querySelector('.s-tags');
      const cls = has('PT') || has('EN') ? 'ok' : onlyUnknown ? '' : 'warn';
      if (tags) tags.insertBefore(h('span.s-tag.s-audio', { cls: cls, text: t('Áudio: {l}', { l: uniq.join(', ') }) }), tags.children[1] || null);
    }

    function speedTag(el, s, r, when) {
      if (r.cached) return setSpeedTag(el, when ? t('já no PC') + ' · ' + when : t('já no PC'), 'ok');
      const mbpsVal = (r.speed * 8) / 1e6;
      const need = streamMbps(s);
      const ok = need ? mbpsVal >= need * 1.2 : mbpsVal >= 8;
      const label = r.speed > 0 ? mbpsVal.toFixed(1) + ' Mbps' : t('sem resposta');
      setSpeedTag(el, when ? label + ' · ' + when : label, ok ? 'ok' : 'warn');
    }

    // ---------- Ordenação da lista ----------
    // Recomendado: já no PC e medidas no topo (velocidade × idioma do áudio), o resto por seeds ÷ peso do
    // arquivo × idioma estimado. Os outros modos ordenam todas as fontes por um único critério.
    const SORTS = [
      { id: 'rec', label: t('Recomendado'), sub: t('No PC e medidas primeiro (velocidade × idioma), depois seeds') },
      { id: 'speed', label: t('Velocidade medida'), sub: t('Mais rápida primeiro; não medidas no fim') },
      { id: 'audio', label: t('Idioma do áudio'), sub: t('Português, depois inglês, depois outros') },
      { id: 'seeds', label: t('Seeds'), sub: t('Mais pessoas compartilhando primeiro') },
      { id: 'quality', label: t('Qualidade'), sub: t('4K, 1080p, 720p…') },
      { id: 'size', label: t('Tamanho'), sub: t('Arquivo menor primeiro (mais fácil de tocar)') },
    ];
    let sortMode = store.get('sourcesSort', 'rec');
    if (!SORTS.some((x) => x.id === sortMode)) sortMode = 'rec';

    function sortLabel() {
      sortBtn.textContent = t('Ordem: {m}', { m: SORTS.find((x) => x.id === sortMode).label }) + ' ›';
    }
    sortLabel();

    function sortMenu() {
      menu(
        t('Ordenar fontes'),
        SORTS.map((x) => ({ label: x.label, sub: x.sub, value: x.id, checked: x.id === sortMode })),
        {
          onPick: (v) => {
            sortMode = v;
            store.set('sourcesSort', v);
            sortLabel();
            applySort();
            list.scrollTop = 0;
            const first = firstVisibleItem();
            if (first) nav.focus(first);
          },
        }
      );
    }

    function audioRank(el) {
      const f = el.__audioFactor || langFactor(el.__stream);
      return f;
    }
    function qualityRank(el) {
      const text = streamText(el.__stream);
      if (/2160p|\b4k\b|uhd/i.test(text)) return 4;
      if (/1080p/i.test(text)) return 3;
      if (/720p/i.test(text)) return 2;
      if (/480p|sd\b/i.test(text)) return 1;
      return 0;
    }
    function measuredSpeed(el) {
      if (typeof el.__speed === 'number') return el.__speed;
      return el.__onPc ? CACHED_SPEED : -1;
    }
    const base = (el) => (typeof el.__base === 'number' ? el.__base : 9999);

    function compare(a, b) {
      switch (sortMode) {
        case 'speed':
          return measuredSpeed(b) - measuredSpeed(a) || base(a) - base(b);
        case 'audio':
          return audioRank(b) - audioRank(a) || base(a) - base(b);
        case 'seeds':
          return streamSeeds(b.__stream) - streamSeeds(a.__stream) || base(a) - base(b);
        case 'quality':
          return qualityRank(b) - qualityRank(a) || streamSeeds(b.__stream) - streamSeeds(a.__stream) || base(a) - base(b);
        case 'size': {
          const ma = streamMbps(a.__stream) || Infinity;
          const mb = streamMbps(b.__stream) || Infinity;
          return ma - mb || base(a) - base(b);
        }
        default: {
          const known = (el) => typeof el.__speed === 'number' || el.__onPc;
          const score = (el) => measuredSpeed(el) * audioRank(el);
          if (known(a) !== known(b)) return known(a) ? -1 : 1;
          if (known(a)) return score(b) - score(a);
          return base(a) - base(b);
        }
      }
    }

    function applySort() {
      groups.forEach((g) => {
        Array.prototype.slice
          .call(g.el.querySelectorAll('.stream'))
          .sort(compare)
          .forEach((el) => g.el.appendChild(el));
      });
      // A lista de fontes do player segue a ordem da tela.
      const order = Array.prototype.slice.call(list.querySelectorAll('.stream')).map((el) => el.__stream);
      all.sort((a, b) => order.indexOf(a) - order.indexOf(b));
    }

    // Tempo restante: o que falta de cada fonte em medição + as da fila (pela média das já medidas),
    // dividido pelas medições paralelas. Nunca sobe na tela (só desce), para não confundir.
    function measureProgress() {
      const now = Date.now();
      const left = run.total - run.done;
      const avg = Math.min(MAX_ITEM_MS, (run.spent + MAX_ITEM_MS * run.parallel) / (run.done + run.parallel));
      let work = run.queue.length * avg;
      run.inflight.forEach((st) => (work += Math.max(1000, MAX_ITEM_MS - (now - st))));
      // Quem espera só começa quando uma acabar, e leva uma rodada inteira.
      if (run.queue.length) work = Math.max(work, Math.ceil(run.queue.length / run.parallel) * avg * run.parallel);
      const est = run.pcSecs !== null ? run.pcSecs : Math.ceil(work / run.parallel / 1000);
      // Só sobe quando estava claramente errado (várias fontes falharam na hora e a média enganou).
      if (est < run.shownSecs || est > run.shownSecs * 1.25 + 3) run.shownSecs = est;
      const secs = left ? Math.max(1, run.shownSecs) : 0;
      sub.textContent = stopRequested
        ? t('Parando a medição...')
        : t(run.second ? 'Conferindo as lentas: {done} de {total}  ·  ~{secs} s restantes' : 'Medindo velocidade: {done} de {total}  ·  ~{secs} s restantes', { done: run.done, total: run.total, secs: secs });
      barFill.style.width = Math.round((run.done / Math.max(1, run.total)) * 100) + '%';
    }

    function measureSpeeds() {
      if (measuring) {
        if (stopRequested) return;
        stopRequested = true;
        if (stopOnPc) stopOnPc();
        speedBtn.textContent = '■ ' + t('Parando...');
        measureProgress();
        return;
      }
      if (!serverOk) return toast(t('Torrent precisa do stremio-service rodando no PC. Configure em Ajustes.'), 5000);
      const candidates = Array.prototype.slice
        .call(list.querySelectorAll('.stream'))
        .filter((el) => el.offsetParent !== null && !el.classList.contains('disabled') && el.__stream && server.torrentSource(el.__stream));
      // Fonte que o addon já diz ter 0 seeds não é medida (não tem quem envie).
      candidates.filter((el) => streamSeeds(el.__stream) === 0).forEach((el) => setSpeedTag(el, t('0 seeds'), 'warn'));
      const ranked = candidates
        .filter((el) => streamSeeds(el.__stream) !== 0)
        .map((el, i) => ({ el: el, i: i, f: fluency(el.__stream) }))
        // Fontes já no PC entram sempre e primeiro; o resto pela fluidez estimada.
        .sort((a, b) => (b.el.__onPc ? 1 : 0) - (a.el.__onPc ? 1 : 0) || b.f - a.f || a.i - b.i)
        .map((x) => x.el);
      // Pula as já medidas (nesta tela ou nos últimos 3 dias): "Medir mais 10" continua de onde parou.
      // Se tudo já foi medido, mede de novo do começo.
      const pending = ranked.filter((el) => typeof el.__speed !== 'number');
      const queue = (pending.length ? pending : ranked).slice(0, setNum('measureRound'));
      if (!queue.length) return toast(t('Nenhuma fonte torrent para medir.'));
      measuring = true;
      stopRequested = false;
      run.total = queue.length;
      run.done = 0;
      run.spent = 0;
      run.queue = queue;
      run.inflight = [];
      run.parallel = 1;
      run.second = false;
      run.pcSecs = null;
      run.shownSecs = Infinity;
      speedBtn.textContent = '■ ' + t('Parar medição');
      queue.forEach((el) => {
        delete el.__speed;
        setSpeedTag(el, t('na fila'));
      });
      measureProgress();
      run.timer = setInterval(measureProgress, 1000);

      let pcGone = false;
      const hashOf = (el) => server.torrentSource(el.__stream).hash;
      const worker = () => {
        if (!queue.length || stopRequested || pcGone || !here()) return Promise.resolve();
        const el = queue.find((x) => !busy[hashOf(x)]);
        if (!el) return new Promise((r) => setTimeout(r, 500)).then(worker);
        queue.splice(queue.indexOf(el), 1);
        busy[hashOf(el)] = true;
        setSpeedTag(el, t('medindo...'));
        const t0 = Date.now();
        run.inflight.push(t0);
        return measureOne(el.__stream)
          // Nada veio: é a fonte ou o servidor que caiu?
          .then((r) => (r && !r.speed && !r.cached ? server.check().then((s) => (s.ok ? r : ((pcGone = true), null))) : r))
          .then((r) => {
            delete busy[hashOf(el)];
            run.inflight.splice(run.inflight.indexOf(t0), 1);
            if (r) {
              run.done++;
              run.spent += Date.now() - t0;
              result(el, r);
              applySort();
            }
            return worker();
          });
      };
      const byTv = () => {
        const workers = [];
        run.parallel = Math.min(TV_PARALLEL, setNum('measureAtOnce'));
        for (let i = 0; i < run.parallel; i++) workers.push(worker());
        return Promise.all(workers).then(() => pcGone);
      };
      measureOnPc(queue.slice(), byTv).then((gone) => {
        clearInterval(run.timer);
        stopOnPc = null;
        measuring = false;
        const left = ranked.filter((el) => typeof el.__speed !== 'number').length;
        speedBtn.textContent = '⚡ ' + (left ? t('Medir mais {n}', { n: Math.min(setNum('measureRound'), left) }) : t('Medir velocidade'));
        if (!here()) return;
        // Fontes que ficaram na fila (parou no meio) perdem a etiqueta.
        Array.prototype.slice.call(list.querySelectorAll('.stream')).forEach((el) => {
          const tag = el.querySelector('.s-speed');
          if (typeof el.__speed !== 'number' && tag) tag.parentNode.removeChild(tag);
        });
        stopRequested = false;
        status();
        list.scrollTop = 0;
        const first = firstVisibleItem();
        if (first) nav.focus(first);
        if (gone === true) return toast(t('O PC parou de responder. A medição foi interrompida.'), 5000);
        const anyFast = Array.prototype.slice.call(list.querySelectorAll('.stream')).some((el) => el.__speed > 0);
        toast(anyFast ? t('Fontes reordenadas pela velocidade medida.') : t('Nenhuma das fontes medidas está baixando.'));
      });
    }

    function result(el, r) {
      el.__speed = r.cached ? CACHED_SPEED : r.speed;
      speedTag(el, el.__stream, r);
      if (r.audio) audioTag(el, r.audio);
      saveSpeed(el.__stream, r.speed, { cached: !!r.cached, audio: r.audio || null });
    }

    // Manda a lista para o PC e acompanha uma vez por segundo. Resolve true se o PC sumiu no meio.
    function measureOnPc(els, byTv) {
      const info = isSeries() ? { season: video.season, episode: video.episode } : null;
      return downloads.measureStart(els.map((el) => server.torrentSource(el.__stream, info)), setNum('measureAtOnce')).then(
        (job) =>
          new Promise((resolve) => {
            const shown = els.map(() => '');
            let misses = 0;
            let ended = false;
            const end = (gone) => {
              if (ended) return;
              ended = true;
              resolve(gone);
            };
            stopOnPc = () => {
              downloads.measureStop(job.id);
              end(false);
            };
            const show = (st) => {
              let any = false;
              st.items.forEach((it, i) => {
                const key = it.state + '|' + it.speed + '|' + it.cached;
                if (key === shown[i]) return;
                shown[i] = key;
                if (it.speed !== null) {
                  result(els[i], it);
                  any = true;
                } else setSpeedTag(els[i], it.state === 'run' ? t('medindo...') : t('na fila'));
              });
              if (st.second && !run.second) run.shownSecs = Infinity;
              run.second = st.second;
              run.total = st.total;
              run.done = st.done;
              run.pcSecs = st.secs;
              if (any) applySort();
              measureProgress();
            };
            const poll = () => {
              if (ended) return;
              if (stopRequested || !here()) return stopOnPc();
              downloads.measureState(job.id).then(
                (st) => {
                  if (ended) return;
                  if (!here()) return stopOnPc();
                  misses = 0;
                  show(st);
                  if (st.finished) return end(st.gone);
                  setTimeout(poll, 1000);
                },
                (e) => {
                  // 404: outra TV começou uma medição, ou o serviço reiniciou.
                  if (e.status === 404 || ++misses >= 3) return end(e.status !== 404);
                  setTimeout(poll, 1000);
                }
              );
            };
            show(job);
            setTimeout(poll, stopRequested ? 0 : 1000);
          }),
        () => byTv()
      );
    }

    function speedOf(s) {
      const el = Array.prototype.slice.call(list.querySelectorAll('.stream')).find((x) => x.__stream === s);
      return el && typeof el.__speed === 'number' ? el.__speed : -1;
    }

    refreshOnPc = () => markOnPc(Array.prototype.slice.call(list.querySelectorAll('.stream')));

    // Já baixado no PC: toca direto do disco (sem torrent), no topo da lista.
    downloads
      .list()
      .then(() => {
        const it = downloads.readyFor(video.id);
        if (!it || !alive || streamsVideo !== video) return;
        const tagsTxt = [it.quality ? (it.quality === 2160 ? '4K' : it.quality + 'p') : '', it.audio && it.audio.length ? t('Áudio: {l}', { l: it.audio.map((a) => (a === 'und' ? '?' : a.toUpperCase())).join(', ') }) : '']
          .filter(Boolean)
          .join(' · ');
        const s = { name: '✅ ' + t('Baixado no PC'), title: tagsTxt + '\n' + (it.source || ''), url: downloads.fileUrl(it) };
        all.unshift(s);
        const row = streamItem(s, video, serverOk, all);
        list.insertBefore(row, list.firstChild);
        if (focusFirst) nav.focus(row);
      })
      .catch(() => {});

    status();
    (serverOk ? Promise.resolve() : server.check().then((r) => {
      serverOk = r.ok;
      // PC desligado: liga pelo Home Assistant em segundo plano (as fontes da lista aparecem já).
      if (!r.ok && wake.isEnabled()) wake.ensureServer().then((ok) => { serverOk = ok; if (alive) status(); });
    }))
      .then(() => {
        status();
        return addons.fetchStreams(meta.type, video.id, (addon, streams) => {
          if (!alive || streamsVideo !== video) return;
          pendingCount--;
          const g = groups.find((x) => x.addon === addon);
          if (g) {
            g.done = true;
            g.count = streams.length;
            const added = sortByFluency(streams).map((s, k) => {
              all.push(s);
              const el = streamItem(s, video, serverOk, all);
              el.__base = k;
              g.el.appendChild(el);
              return el;
            });
            applySavedSpeeds(added);
            markOnPc(added);
            applySort();
          }
          // Mantém o foco na primeira fonte (a de maior prioridade) enquanto o usuário não mexer.
          if (focusFirst && (!autoFocused || nav.current() === autoFocused)) {
            const first = firstVisibleItem();
            if (first) {
              autoFocused = first;
              nav.focus(first);
            }
          }
          if (pendingCount <= 0) {
            if (loadingLine.parentNode) list.removeChild(loadingLine);
            if (!all.length) list.appendChild(h('div.loading-line', { text: t('Nenhuma fonte encontrada.') }));
          }
          status();
        });
      })
      .catch(() => {});
  }

  function streamItem(s, video, serverOk, all) {
    const playableType = server.isPlayableType(s);
    const needs = server.needsServer(s);
    const disabled = !playableType || (needs && !serverOk);
    const tags = [];
    if (!playableType) tags.push(h('span.s-tag.warn', { text: t('Não suportado na TV') }));
    else if (needs) tags.push(h('span.s-tag', { cls: serverOk ? '' : 'warn', text: serverOk ? t('Torrent · via PC') : t('Torrent · precisa do PC') }));
    else tags.push(h('span.s-tag.ok', { text: t('Direto') }));
    streamBadges(s).forEach((b) =>
      tags.push(h('span.s-tag', { cls: (b.warn ? 'warn' : b.ok ? 'ok' : '') + (b.audio ? ' s-audio' : ''), text: b.t }))
    );
    const item = h(
      'div.stream',
      {
        focusable: true,
        cls: disabled ? 'disabled' : '',
        onSelect: () => {
          if (!playableType) return toast(t('Esse tipo de fonte não abre na TV.'));
          if (needs && !serverOk) return toast(t('Torrent precisa do stremio-service rodando no PC. Configure em Ajustes.'), 5000);
          play(video, s, all);
        },
      },
      [
        h('div.s-addon', { text: fixSymbols(s.name || s.addon).trim() }),
        h('div.s-body', null, [h('div.s-title', { text: fixSymbols(s.title || s.description).trim() }), h('div.s-tags', null, tags)]),
      ]
    );
    item.__stream = s;
    return item;
  }

  function play(video, stream, all) {
    const li = stremio.libraryItem(meta.id);
    const resumeMs = li && li.state && li.state.video_id === video.id ? li.state.timeOffset : 0;
    const start = (ms) => {
      downloads.measurePlaying(stream);
      openPlayer({ meta: meta, video: video, stream: stream, streams: all, startTime: ms, isSeries: isSeries() });
    };
    if (resumeMs > 30000) {
      menu(
        t('Continuar de onde parou?'),
        [
          { label: t('Continuar de {time}', { time: fmtTime(resumeMs / 1000) }), value: resumeMs, checked: true },
          { label: t('Começar do início'), value: 0 },
        ],
        { center: true, onPick: (v) => start(v) }
      );
    } else start(0);
  }

  function formatDate(iso) {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return ('0' + d.getDate()).slice(-2) + '/' + ('0' + (d.getMonth() + 1)).slice(-2) + '/' + d.getFullYear();
  }

  addons
    .load()
    .then(() => addons.fetchMeta(type, id))
    .then((m) => {
      if (!alive) return;
      meta = m;
      if (!meta.type) meta.type = type;
      bg.onerror = () => (bg.style.display = 'none');
      // Fundo como imagem sob demanda: é liberado quando o player abre por cima.
      bg.setAttribute('data-lazy', meta.background || hero.background(meta.id));
      loadVisibleImages(el);
      renderInfo();
      if (isSeries()) {
        if (opts.videoId) {
          const v = sortedVideos(meta).find((x) => x.id === opts.videoId);
          if (v) season = v.season || 0;
          if (v && opts.autoStreams) {
            showStreams(v, true);
            return;
          }
        }
        showEpisodes(opts.videoId);
        if (opts.autoStreams) {
          const v = nextUpVideo();
          if (v) showStreams(v, true);
          return;
        }
      } else {
        showStreams({ id: movieVideoId(), title: meta.name }, !!opts.autoStreams);
      }
      if (!opts.autoStreams) nav.focus(watchBtn);
    })
    .catch((e) => {
      clear(info);
      info.appendChild(h('div.details-title', { text: t('Não foi possível abrir') }));
      info.appendChild(h('div.details-desc', { text: e.message }));
      info.appendChild(h('div.btn', { focusable: true, 'data-autofocus': '', text: t('Voltar'), onSelect: () => router.pop() }));
      nav.focusFirst(el);
    });

  return {
    el: el,
    // Abriu o player: medir outras fontes ao mesmo tempo disputaria a internet com o filme.
    onHide: () => stopMeasuring && stopMeasuring(),
    onShow: () => {
      if (meta && watchBtn) updateButtons();
      loadVisibleImages(panel, 300);
      // Voltou do player: o que estava tocando agora está (em parte) no PC.
      if (mode === 'streams' && refreshOnPc) refreshOnPc();
    },
    onBack: () => {
      if (mode === 'streams' && isSeries()) {
        const v = streamsVideo;
        showEpisodes(v && v.id);
        return true;
      }
      return false;
    },
    destroy: () => {
      alive = false;
    },
  };
}
