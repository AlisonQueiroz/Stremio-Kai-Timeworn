#!/usr/bin/env bash
# Instala (ou atualiza) a parte do PC do Stremio Kai Timeworn num PC Linux com systemd:
#   - stremio-server: servidor do Stremio sem janela, sempre ligado, com as correções para a TV;
#   - kai-downloads: baixa filmes/séries no PC para ver depois (página, addon do Stremio, conversões para a TV);
#   - kai-net-guard: se a internet cair com torrent rodando, desce o limite de conexões (precisa de sudo e nftables);
#   - legendas-ia (opcional): addon de legendas traduzidas por IA (precisa do Ollama).
# Pode rodar de novo para atualizar: arquivos que mudaram ganham uma cópia .bak-<data> antes de serem trocados.
#
# Uso: tools/pc-server/install.sh [--sem-downloads] [--com-legendas | --sem-legendas] [--sem-sudo]
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
DEST="$HOME/.stremio-server"
UNITS="$HOME/.config/systemd/user"
STREMIO_JS=/usr/share/stremio-service/server.js
STAMP=$(date +%Y-%m-%d-%H%M%S)
WITH_DL=1
WITH_IA=auto
WITH_SUDO=1
GUARD=0

for a in "$@"; do
  case "$a" in
    --sem-downloads) WITH_DL=0 ;;
    --com-legendas) WITH_IA=1 ;;
    --sem-legendas) WITH_IA=0 ;;
    --sem-sudo) WITH_SUDO=0 ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Opção desconhecida: $a (use --help)" >&2; exit 2 ;;
  esac
done

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf '\nERRO: %s\n' "$*" >&2; exit 1; }

# Copia src -> dst (modo $3). Se já existir diferente, guarda a versão antiga como .bak-<data>.
put() {
  local src=$1 dst=$2 mode=$3
  mkdir -p "$(dirname "$dst")"
  if [ -f "$dst" ] && ! cmp -s "$src" "$dst"; then
    cp -p "$dst" "$dst.bak-$STAMP"
    echo "  atualizado: $dst (anterior em $(basename "$dst").bak-$STAMP)"
  elif [ ! -f "$dst" ]; then
    echo "  instalado:  $dst"
  fi
  install -m "$mode" "$src" "$dst"
}

# ---------- 1. Pré-requisitos ----------
say "1/6 Verificando o que o PC precisa"
missing=()
command -v systemctl >/dev/null || die "este instalador precisa de systemd."
systemctl --user show-environment >/dev/null 2>&1 || die "systemctl --user não responde. Rode numa sessão normal do seu usuário (não como root)."
[ "$(id -u)" -ne 0 ] || die "rode com o seu usuário, não como root (o sudo é pedido só onde precisa)."
command -v python3 >/dev/null || missing+=("python3")
command -v ffmpeg >/dev/null || missing+=("ffmpeg")
command -v ffprobe >/dev/null || missing+=("ffprobe (vem junto com o ffmpeg)")
command -v curl >/dev/null || missing+=("curl")
[ -f "$STREMIO_JS" ] || missing+=("stremio-service (pacote do servidor do Stremio, em https://www.stremio.com/downloads)")
if [ ${#missing[@]} -gt 0 ]; then
  printf '  falta instalar:\n'; printf '   - %s\n' "${missing[@]}"
  die "instale o que falta e rode de novo."
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || die "precisa do Python 3.8 ou mais novo."
FFMPEG=$(command -v ffmpeg)
FFPROBE=$(command -v ffprobe)
if [ "$WITH_IA" = auto ]; then
  if command -v ollama >/dev/null; then WITH_IA=1; else WITH_IA=0; fi
fi
echo "  ok: python3, ffmpeg, curl e stremio-service encontrados"
[ "$WITH_DL" = 1 ] && echo "  vai instalar: servidor do Stremio + downloads" || echo "  vai instalar: servidor do Stremio"
[ "$WITH_IA" = 1 ] && echo "  + legendas por IA (Ollama encontrado)" || echo "  sem legendas por IA (precisa do Ollama; depois rode com --com-legendas)"

# ---------- 2. Arquivos ----------
say "2/6 Copiando arquivos para $DEST"
put "$HERE/patch-server.sh" "$DEST/patch-server.sh" 755
put "$HERE/kai-mojibake.js" "$DEST/kai-mojibake.js" 644
put "$HERE/patch_server.py" "$DEST/patch_server.py" 644
if [ "$WITH_DL" = 1 ]; then
  put "$HERE/kai-downloads/kai_downloads.py" "$DEST/kai-downloads/kai_downloads.py" 644
  put "$HERE/kai-downloads/page.html" "$DEST/kai-downloads/page.html" 644
  ENVF="$HOME/.config/kai-downloads.env"
  if [ ! -f "$ENVF" ]; then
    mkdir -p "$(dirname "$ENVF")"
    (umask 077; cat > "$ENVF" <<'ENV'
# Configuração local do kai-downloads (fica fora do repositório; pode ter segredos).
# Tudo é opcional. Depois de mudar: systemctl --user restart kai-downloads
#
# Pasta dos vídeos (padrão: <sua pasta de Vídeos>/Kai)
#KAI_DL_DIR=
# Espaço máximo usado pelos downloads, em GB
#KAI_DL_LIMIT_GB=200
# Endereço do PC na rede de casa (padrão: descoberto sozinho)
#KAI_DL_LAN_BASE=http://192.168.0.10:11481
# Addon pela internet (avançado: precisa de um proxy HTTPS público apontando para este serviço)
#KAI_DL_PUBLIC_BASE=
#KAI_DL_SIGN_KEY=
ENV
    )
    echo "  criado:     $ENVF (configurações opcionais)"
  fi
fi
if [ "$WITH_IA" = 1 ]; then
  put "$HERE/legendas-ia/legendas_ia.py" "$DEST/legendas-ia/legendas_ia.py" 644
fi

# ---------- 3. Serviços do systemd ----------
say "3/6 Configurando os serviços (systemd do usuário)"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed -e "s#/usr/bin/ffmpeg#$FFMPEG#" -e "s#/usr/bin/ffprobe#$FFPROBE#" "$HERE/stremio-server.service" > "$tmp/stremio-server.service"
put "$tmp/stremio-server.service" "$UNITS/stremio-server.service" 644
services=(stremio-server)
if [ "$WITH_DL" = 1 ]; then
  put "$HERE/kai-downloads/kai-downloads.service" "$UNITS/kai-downloads.service" 644
  services+=(kai-downloads)
fi
if [ "$WITH_IA" = 1 ]; then
  put "$HERE/legendas-ia/legendas-ia.service" "$UNITS/legendas-ia.service" 644
  services+=(legendas-ia)
fi
systemctl --user daemon-reload
systemctl --user enable "${services[@]}" >/dev/null 2>&1
systemctl --user restart "${services[@]}"
echo "  ativos e ligando junto com o PC: ${services[*]}"
if loginctl enable-linger "$USER" 2>/dev/null; then
  echo "  continuam rodando mesmo sem ninguém logado no PC"
else
  echo "  AVISO: não consegui ligar o 'linger'. Os serviços só rodam com você logado. Tente: sudo loginctl enable-linger $USER"
fi

# ---------- 4. Partes que precisam de sudo ----------
say "4/6 Ajustes do sistema (pede a senha do sudo)"
if [ "$WITH_SUDO" = 0 ]; then
  echo "  pulado (--sem-sudo). Sem isso: torrent limitado a 8 conexões (filme demora mais para começar) e o PC não se desliga sozinho."
elif ! command -v sudo >/dev/null; then
  echo "  pulado: sudo não encontrado."
else
  rules=()
  if command -v nft >/dev/null; then
    sudo install -m 755 "$HERE/stremio-conn-limit" /usr/local/sbin/stremio-conn-limit
    rules+=("/usr/local/sbin/stremio-conn-limit")
    GUARD=1
    echo "  filtro de conexões do torrent instalado (usado só se a internet cair)"
  else
    echo "  sem nftables: sem a proteção automática; o torrent fica limitado a 8 conexões"
  fi
  if [ "$WITH_DL" = 1 ]; then
    rules+=("$(command -v systemctl) poweroff")
    echo "  permissão para o PC se desligar sozinho (só quando foi ligado à distância e ficou sem uso)"
  fi
  if [ ${#rules[@]} -gt 0 ]; then
    line="$USER ALL=(root) NOPASSWD: $(IFS=,; echo "${rules[*]}" | sed 's/,/, /g')"
    printf '# Stremio Kai Timeworn (tools/pc-server/install.sh)\n%s\n' "$line" > "$tmp/sudoers"
    if sudo visudo -cf "$tmp/sudoers" >/dev/null; then
      sudo install -m 440 "$tmp/sudoers" /etc/sudoers.d/kai-stremio
    else
      echo "  AVISO: regra do sudo inválida; não instalada"
    fi
  fi
  ports=(11470/tcp)
  [ "$WITH_DL" = 1 ] && ports+=(11481/tcp)
  [ "$WITH_IA" = 1 ] && ports+=(11480/tcp)
  if command -v firewall-cmd >/dev/null && sudo firewall-cmd --state >/dev/null 2>&1; then
    for p in "${ports[@]}"; do sudo firewall-cmd -q --permanent --add-port="$p"; done
    sudo firewall-cmd -q --reload
    echo "  firewall (firewalld) liberado para a TV: ${ports[*]}"
  elif command -v ufw >/dev/null && sudo ufw status 2>/dev/null | grep -q "Status: active"; then
    for p in "${ports[@]}"; do sudo ufw allow "$p" >/dev/null; done
    echo "  firewall (ufw) liberado para a TV: ${ports[*]}"
  fi
  # O limitador entra a cada início do servidor; reinicia para já valer.
  systemctl --user restart stremio-server
fi

# ---------- 5. Configuração do servidor do Stremio ----------
say "5/6 Esperando o servidor do Stremio responder"
if curl -fs --retry 30 --retry-delay 1 --retry-connrefused -o /dev/null http://127.0.0.1:11470/settings; then
  # O filtro precisa funcionar sem pedir senha (é a proteção que usa); se não funcionar, fica o limite baixo.
  if [ "$GUARD" = 1 ] && ! sudo -k -n /usr/local/sbin/stremio-conn-limit on 2>/dev/null; then
    GUARD=0
    echo "  AVISO: o filtro de conexões não funciona neste PC; sem a proteção automática"
  fi
  if [ "$GUARD" = 0 ] && systemctl --user is-active -q kai-net-guard; then
    echo "  proteção automática da internet já instalada; mantida como está"
  elif [ "$GUARD" = 1 ]; then
    # Sem limite, com a proteção: o filme começa bem antes, e o limite só desce se a internet da casa cair.
    put "$HERE/net-guard/net_guard.py" "$DEST/net-guard/net_guard.py" 644
    put "$HERE/net-guard/kai-net-guard.service" "$UNITS/kai-net-guard.service" 644
    systemctl --user daemon-reload
    systemctl --user enable kai-net-guard >/dev/null 2>&1
    systemctl --user restart kai-net-guard
    echo "  ok; torrent sem limite de conexões, com proteção automática se a internet cair"
  else
    # Sem a proteção, fica o limite baixo: muitas conexões podem lotar a tabela do roteador e travar a internet da casa.
    curl -fsS -X POST -H 'Content-Type: application/json' -d '{"btMaxConnections":8}' \
      -o /dev/null http://127.0.0.1:11470/settings && echo "  ok; limite de 8 conexões por torrent aplicado"
  fi
else
  echo "  AVISO: o servidor não respondeu. Veja o log: journalctl --user -u stremio-server -n 50"
fi
if [ "$WITH_DL" = 1 ]; then
  curl -fs --retry 15 --retry-delay 1 --retry-connrefused -o /dev/null http://127.0.0.1:11481/ \
    && echo "  ok; serviço de downloads respondendo" \
    || echo "  AVISO: downloads não respondeu. Veja: journalctl --user -u kai-downloads -n 50"
fi

# ---------- 6. Resumo ----------
IP=$(python3 -c 'import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("10.255.255.255", 1)); print(s.getsockname()[0])' 2>/dev/null || echo "IP-DO-PC")
say "6/6 Pronto"
cat <<FIM
  No app da TV (Ajustes > Servidor de streaming), use: $IP
FIM
if [ "$WITH_DL" = 1 ]; then
  cat <<FIM
  Página de downloads (celular/PC na rede de casa):   http://$IP:11481/
  Addon "Baixados no PC" para o Stremio do PC/celular: http://$IP:11481/manifest.json
FIM
fi
[ "$WITH_IA" = 1 ] && echo "  Addon de legendas por IA:                          http://$IP:11480/manifest.json"
cat <<FIM

  Dica: reserve esse IP para o PC no roteador (DHCP fixo), para o endereço não mudar.
  Logs: journalctl --user -u stremio-server -u kai-downloads -f
FIM
