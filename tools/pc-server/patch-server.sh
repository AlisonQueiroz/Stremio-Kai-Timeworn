#!/bin/sh
# Gera ~/.stremio-server/server-patched.js a partir do server.js do pacote stremio-service (Linux).
# Roda a cada inicio do servico (ExecStartPre), entao sobrevive a atualizacoes do pacote.
# As correcoes em si estao no patch_server.py (o mesmo usado no Windows), na mesma pasta deste script.
DIR=$(dirname "$0")
exec python3 "$DIR/patch_server.py" "${STREMIO_SERVER_JS:-/usr/share/stremio-service/server.js}" "$HOME/.stremio-server/server-patched.js"
