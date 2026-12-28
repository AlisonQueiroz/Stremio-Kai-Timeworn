// Downloads no PC: o que está na fila, baixando e pronto para assistir (do disco do PC, sem torrent).
import { h, clear } from '../lib/dom.js';
import * as nav from '../lib/nav.js';
import * as downloads from '../api/downloads.js';
import { topbar, menu, toast, spinnerLine, timeHM } from '../ui.js';
import * as router from '../router.js';
import { openDetails } from './details.js';
import { t } from '../lib/i18n.js';

const REFRESH_MS = 5000;

const STATUS = {
  queued: { ico: '⏳', label: 'Na fila' },
  searching: { ico: '🔎', label: 'Procurando fontes' },
  testing: { ico: '🔎', label: 'Testando fontes' },
  downloading: { ico: '⬇', label: 'Baixando' },
  ready: { ico: '✅', label: 'Pronto' },
  failed: { ico: '⚠', label: 'Não deu certo' },
  waiting_space: { ico: '💾', label: 'Sem espaço' },
};

export function DownloadsView() {
  const el = h('div.view');
  const scroller = h('div.scroll-y', { 'data-scroll-y': '' });
  const bar = topbar('downloads', router.goTab);
  const head = h('div.panel-sub.dl-disk');
  const listEl = h('div.dl-list', { 'data-group': '', 'data-vertical': '' });
  scroller.appendChild(bar);
  scroller.appendChild(h('div.dl-wrap', null, [h('h2.dl-title', { text: t('Downloads no PC') }), head, listEl]));
  el.appendChild(scroller);

  let timer = null;
  let data = null;

  function etaText(it) {
    if (!it.eta) return '';
    const at = new Date(Date.now() + it.eta * 1000);
    return t('~{d} · pronto por volta de {h}', { d: downloads.fmtDuration(it.eta), h: timeHM(at) });
  }

  // Seções por situação; dentro delas, episódios da mesma série ficam num grupo que abre e fecha.
  const SECTIONS = [
    { id: 'active', title: 'Baixando agora', st: ['downloading', 'testing', 'searching'], open: true },
    { id: 'ready', title: 'Prontos para assistir', st: ['ready'] },
    { id: 'queued', title: 'Na fila', st: ['queued'] },
    { id: 'problem', title: 'Com problema', st: ['failed', 'waiting_space'] },
  ];
  const expanded = {}; // 'secao:metaId' -> true/false (escolha do usuário)

  function epCode(it) {
    return it.season != null && it.episode != null ? 'T' + it.season + 'E' + it.episode : '';
  }

  function row(it, asEpisode) {
    const st = STATUS[it.status] || { ico: '•', label: it.status };
    const pct = it.total ? Math.floor((100 * (it.downloaded || 0)) / it.total) : 0;
    const tags = [];
    if (it.status === 'testing') {
      if (it.tested_ok) tags.push(h('span.s-tag.ok', { text: t('{n} respondendo', { n: it.tested_ok }) }));
      if (it.eta) tags.push(h('span.s-tag', { text: t('testes terminam em ~{d}', { d: downloads.fmtDuration(it.eta) }) }));
    }
    if (it.status === 'downloading') {
      tags.push(h('span.s-tag.ok', { text: pct + '%' }));
      const eta = etaText(it);
      if (eta) tags.push(h('span.s-tag', { text: eta }));
      if (it.speed) tags.push(h('span.s-tag', { text: ((it.speed * 8) / 1e6).toFixed(1) + ' Mbps' }));
    }
    if (it.quality) tags.push(h('span.s-tag', { text: it.quality === 2160 ? '4K' : it.quality + 'p' }));
    if (it.audio && it.audio.length) tags.push(h('span.s-tag', { text: t('Áudio: {l}', { l: it.audio.map((a) => (a === 'und' ? '?' : a.toUpperCase())).join(', ') }) }));
    if (it.size_on_disk && it.status === 'ready') tags.push(h('span.s-tag', { text: downloads.fmtBytes(it.size_on_disk) }));
    const title = asEpisode ? it.subtitle || epCode(it) || it.title : (it.title || '') + (it.subtitle ? ' · ' + it.subtitle : '');
    const quiet = it.status === 'downloading' || it.status === 'ready' || it.status === 'queued';
    const msg = quiet ? '' : it.message ? t(it.message) : '';
    const r = h('div.stream' + (asEpisode ? '.dl-ep' : ''), { focusable: true, onSelect: () => actions(it) }, [
      h('div.s-addon', { text: st.ico + ' ' + t(st.label) }),
      h('div.s-body', null, [h('div.s-title', { text: title + (msg ? '  —  ' + msg : '') }), tags.length ? h('div.s-tags', null, tags) : null]),
    ]);
    r.__key = it.key;
    return r;
  }

  function groupRow(sec, g, isOpen) {
    const eps = g.items;
    const codes = eps.map(epCode).filter(Boolean);
    const size = eps.reduce((n, x) => n + (x.size_on_disk || 0), 0);
    const tags = [h('span.s-tag', { text: t('{n} episódios', { n: eps.length }) })];
    if (codes.length) tags.push(h('span.s-tag', { text: codes.length > 1 ? codes[0] + ' a ' + codes[codes.length - 1] : codes[0] }));
    if (size && sec.id === 'ready') tags.push(h('span.s-tag', { text: downloads.fmtBytes(size) }));
    const r = h('div.stream.dl-group', { focusable: true, onSelect: () => groupActions(sec, g, isOpen) }, [
      h('div.s-addon', { text: (isOpen ? '▼ ' : '► ') + t(isOpen ? 'Esconder' : 'Ver episódios') }),
      h('div.s-body', null, [h('div.s-title', { text: g.title }), h('div.s-tags', null, tags)]),
    ]);
    r.__key = 'g:' + sec.id + ':' + g.id;
    return r;
  }

  function groupActions(sec, g, isOpen) {
    const k = sec.id + ':' + g.id;
    const keys = g.items.map((x) => x.key);
    const size = g.items.reduce((n, x) => n + (x.size_on_disk || 0), 0);
    const opts = [{ label: isOpen ? t('Esconder episódios') : t('Ver episódios ({n})', { n: keys.length }), value: 'toggle', checked: true }];
    if (sec.id === 'ready') opts.push({ label: t('Apagar todos do PC'), sub: t('Libera {x}', { x: downloads.fmtBytes(size) }), value: 'delete' });
    if (sec.id === 'queued') opts.push({ label: t('Cancelar todos da fila ({n})', { n: keys.length }), value: 'delete' });
    if (sec.id === 'problem') opts.push({ label: t('Tentar todos de novo'), value: 'retry' }, { label: t('Apagar todos'), value: 'delete' });
    opts.push({ label: t('Voltar'), value: 'back' });
    menu(g.title, opts, {
      center: true,
      onPick: (v) => {
        if (v === 'toggle') {
          expanded[k] = !isOpen;
          render();
        } else if (v === 'delete' || v === 'retry') {
          const fn = v === 'delete' ? downloads.remove : downloads.retry;
          keys.reduce((p, key) => p.then(() => fn(key).catch(() => null)), Promise.resolve()).then(() => {
            if (v === 'delete') toast(t('{n} removidos', { n: keys.length }));
            refresh();
          });
        }
      },
    });
  }

  function render() {
    const keep = nav.current();
    const keepKey = keep && keep.__key;
    clear(listEl);
    if (!data) return;
    const d = data.disk;
    head.textContent = t('Espaço para downloads: {u} usados de {l} · {f} livres', {
      u: downloads.fmtBytes(d.used),
      l: downloads.fmtBytes(d.limit),
      f: downloads.fmtBytes(d.free),
    });
    if (!data.items.length) {
      listEl.appendChild(h('div.loading-line', { text: t('Nada aqui ainda. Na página de um filme ou série, use "Baixar para depois".') }));
      return;
    }
    let refocus = null;
    const add = (el) => {
      listEl.appendChild(el);
      if (keepKey && el.__key === keepKey) refocus = el;
    };
    SECTIONS.forEach((sec) => {
      const items = data.items.filter((x) => sec.st.indexOf(x.status) >= 0);
      if (!items.length) return;
      listEl.appendChild(h('div.dl-section', { text: t(sec.title) + '  ·  ' + items.length }));
      // Agrupa por título (filme sozinho ou série com vários episódios), mais recente primeiro.
      const groups = [];
      const byId = {};
      items
        .slice()
        .sort((a, b) => (b.updated || 0) - (a.updated || 0))
        .forEach((it) => {
          const id = it.metaId || it.title || it.key;
          if (!byId[id]) groups.push((byId[id] = { id: id, title: it.title || '', items: [] }));
          byId[id].items.push(it);
        });
      groups.forEach((g) => {
        const sk = (x) => (x.season ? x.season : x.season === 0 ? 1e6 : 0); // especiais (temporada 0) no fim
        g.items.sort((a, b) => sk(a) - sk(b) || (a.episode || 0) - (b.episode || 0));
        if (g.items.length === 1) return add(row(g.items[0], false));
        const k = sec.id + ':' + g.id;
        const isOpen = expanded[k] !== undefined ? expanded[k] : !!sec.open;
        add(groupRow(sec, g, isOpen));
        if (isOpen) g.items.forEach((it) => add(row(it, true)));
      });
    });
    if (refocus) nav.focus(refocus, { noScroll: true });
  }

  function refresh() {
    return downloads
      .list()
      .then((r) => {
        data = r;
        render();
      })
      .catch(() => {
        clear(listEl);
        head.textContent = '';
        listEl.appendChild(h('div.loading-line', { text: t('O serviço de downloads do PC não respondeu. Confira se o PC está ligado.') }));
      });
  }

  function actions(it) {
    const freeAfter = data ? data.disk.free + (it.size_on_disk || 0) : 0;
    const opts = [];
    if (it.status === 'ready') opts.push({ label: t('Assistir'), value: 'play', checked: true });
    if (it.status === 'failed' || it.status === 'waiting_space') opts.push({ label: t('Tentar de novo'), value: 'retry', checked: true });
    opts.push({
      label: it.status === 'ready' ? t('Apagar do PC') : t('Cancelar e apagar'),
      sub: it.size_on_disk
        ? t('Libera {x} · ficam {f} livres', { x: downloads.fmtBytes(it.size_on_disk), f: downloads.fmtBytes(freeAfter) })
        : t('Nada baixado ainda'),
      value: 'delete',
    });
    opts.push({ label: t('Voltar'), value: 'back' });
    menu((it.title || '') + (it.subtitle ? ' · ' + it.subtitle : ''), opts, {
      center: true,
      onPick: (v) => {
        if (v === 'play') openDetails(it.type, it.metaId, { videoId: it.videoId, autoStreams: true });
        else if (v === 'retry') downloads.retry(it.key).then(refresh);
        else if (v === 'delete')
          downloads.remove(it.key).then(() => {
            toast(t('Apagado do PC'));
            refresh();
          });
      },
    });
  }

  return {
    el: el,
    onShow: () => {
      clear(listEl);
      listEl.appendChild(spinnerLine(t('Carregando...')));
      refresh().then(() => {
        const first = listEl.querySelector('.stream');
        // Vindo da barra de abas, o foco continua na aba.
        if (first && !bar.contains(nav.current())) nav.focus(first);
      });
      clearInterval(timer);
      timer = setInterval(refresh, REFRESH_MS);
    },
    onHide: () => clearInterval(timer),
    destroy: () => {
      clearInterval(timer);
      if (bar.__destroy) bar.__destroy();
    },
  };
}
