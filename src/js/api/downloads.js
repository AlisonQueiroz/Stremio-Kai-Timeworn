// Downloads no PC (tools/pc-server/kai-downloads): baixar filmes/episódios para assistir depois.
// O serviço roda no mesmo PC do servidor do Stremio, na porta 11481.
import { getJSON, postJSON } from '../lib/http.js';
import * as server from './server.js';
import * as store from '../lib/store.js';

const PORT = 11481;

export function base() {
  const m = server.baseUrl().match(/^(https?:\/\/[^/:]+)/);
  return m ? m[1].replace(/^https:/, 'http:') + ':' + PORT : '';
}

export function isAvailable() {
  const b = base();
  if (!b) return Promise.resolve(false);
  return getJSON(b + '/downloads.json', { timeout: 2500, quiet: true })
    .then(() => true)
    .catch(() => false);
}

let last = null; // última lista (para marcar fontes baixadas sem esperar a rede)

export function list() {
  const b = base();
  if (!b) return Promise.reject(new Error('Servidor do PC não configurado'));
  return getJSON(b + '/downloads.json', { timeout: 5000, quiet: true }).then((r) => (last = r));
}

export function cached() {
  return last;
}

export function add(payload) {
  return postJSON(base() + '/downloads', payload, { timeout: 10000 });
}

export function remove(key) {
  return postJSON(base() + '/downloads/' + key + '/delete', {}, { timeout: 10000 });
}

export function retry(key) {
  return postJSON(base() + '/downloads/' + key + '/retry', {}, { timeout: 10000 });
}

// ---------- Medir velocidade no PC ----------
// O navegador da TV só abre 6 conexões com o mesmo servidor; medindo pelo PC cabem quantas fontes quiser.
// Rejeita se o serviço não está instalado ou é antigo (< 1.25): aí a TV mede sozinha, com menos fontes por vez.
let lastJob = '';
export function measureStart(sources, parallel) {
  if (!base()) return Promise.reject(new Error('Servidor do PC não configurado'));
  return postJSON(base() + '/measure', { sources: sources, parallel: parallel }, { timeout: 5000, quiet: true }).then((r) => {
    if (!r || !r.id) throw new Error('Kai Downloads antigo');
    lastJob = r.id;
    return r;
  });
}

export function measureState(id) {
  return getJSON(base() + '/measure.json?id=' + encodeURIComponent(id), { timeout: 5000, quiet: true });
}

// Vai junto o torrent que o player abriu, para o PC não encerrar.
export function measureStop(id) {
  return postJSON(base() + '/measure/stop', { id: id, keep: server.playingHash() }, { timeout: 5000, quiet: true }).catch(() => {});
}

// O player vai abrir esta fonte ('' = link direto). A última medição pode ainda estar terminando no PC.
export function measurePlaying(stream) {
  server.setPlaying(server.streamKey(stream).split(':')[0]);
  if (lastJob) measureStop(lastJob);
}

export function fileUrl(item) {
  return base() + '/files/' + item.key;
}

// Download pronto de um vídeo (filme ou episódio), se houver.
export function readyFor(videoId) {
  const items = (last && last.items) || [];
  return items.find((x) => x.videoId === videoId && x.status === 'ready') || null;
}

// Preferências do pedido (lembradas por perfil).
const PREFS_KEY = 'downloadPrefs';
export function prefs() {
  return Object.assign({ audio: 'pt', quality: '1080', maxGB: 0 }, store.get(PREFS_KEY, {}) || {});
}
export function savePrefs(p) {
  store.set(PREFS_KEY, p);
}

// "1h20", "45 min"
export function fmtDuration(sec) {
  const m = Math.max(1, Math.round(sec / 60));
  if (m < 60) return m + ' min';
  const h = Math.floor(m / 60);
  const r = m % 60;
  return h + 'h' + (r ? String(r).padStart(2, '0') : '');
}

export function fmtBytes(b) {
  const gb = b / 1024 ** 3;
  if (gb >= 1) return gb.toFixed(gb >= 10 ? 0 : 1).replace('.', ',') + ' GB';
  return Math.round(b / 1024 ** 2) + ' MB';
}
