// Liga o PC do servidor quando ele não responde: chama um webhook do Home Assistant (só da rede local),
// que manda o Wake-on-LAN. Quando o servidor volta, avisa o Kai Downloads (POST /wake) que o PC foi ligado
// automaticamente; ele então desliga sozinho depois de terminar os downloads e ficar sem uso.
// O endereço vem do build (KAI_WAKE_URL); sem ele, nada disso acontece.
import * as server from './server.js';
import * as downloads from './downloads.js';
import { toast } from '../ui.js';
import { log } from '../lib/log.js';
import { t } from '../lib/i18n.js';

const WAKE_URL = typeof __KAI_WAKE_URL__ !== 'undefined' ? __KAI_WAKE_URL__ : '';
const WAIT_MS = 4 * 60 * 1000; // boot do PC + serviços
let waking = null;

export function isEnabled() {
  return !!WAKE_URL && !!server.baseUrl();
}

function post(url) {
  // text/plain: pedido "simples" (sem preflight de CORS); a resposta não importa.
  return new Promise((resolve) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url, true);
    xhr.timeout = 8000;
    xhr.setRequestHeader('Content-Type', 'text/plain');
    xhr.onload = xhr.onerror = xhr.ontimeout = () => resolve();
    xhr.send('{}');
  });
}

// Garante o servidor: se não responde, liga o PC e espera. Resolve true quando o servidor responde.
export function ensureServer() {
  if (server.isAvailable()) return Promise.resolve(true);
  if (!isEnabled()) return Promise.resolve(false);
  if (waking) return waking;
  waking = server.check().then((st) => {
    if (st.ok) return true;
    log.info('Servidor do PC não responde: ligando pelo Home Assistant');
    toast(t('Ligando o Desktop… (cerca de 1 minuto)'), 8000);
    const started = Date.now();
    return post(WAKE_URL).then(function poll() {
      return new Promise((r) => setTimeout(r, 5000))
        .then(() => server.check())
        .then((s) => {
          if (s.ok) {
            toast(t('Desktop ligado.'), 3000);
            post(downloads.base() + '/wake');
            return true;
          }
          if (Date.now() - started > WAIT_MS) {
            toast(t('O Desktop não respondeu. Verifique se ele está ligado na tomada e na rede.'), 6000);
            return false;
          }
          if ((Date.now() - started) % 30000 < 5000) toast(t('Ligando o Desktop… (cerca de 1 minuto)'), 6000);
          return poll();
        });
    });
  });
  waking.then(
    () => (waking = null),
    () => (waking = null)
  );
  return waking;
}
