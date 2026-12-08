#!/usr/bin/env bash
# SMOKE TEST com o YouTube DE VERDADE, dentro de um Termux de verdade (aarch64, como o celular).
# Roda no GitHub (workflow "Smoke test"): instala do zero e usa os mesmos comandos do celular:
#   1) tce diagnostico           (cada jeito de acessar o YouTube, daqui)
#   2) youtube-teste num vídeo de sessão do TCE-MA
#   3) tce pauta ARQUIVO
#   4) tce aovivo LIVE_REAL      (4 min; termina com Ctrl+C, como a pessoa faria) + painel
#   5) tce gravada VIDEO_CURTO   (download + transcrição)
# Uso: bash testes/fumaca-termux.sh "LIVE1 LIVE2 ..." VIDEO_TCE
# Obs.: o GitHub é um "datacenter"; o YouTube desconfia mais dele do que de um celular.
set -uo pipefail
LIVES="$1"
VIDEO_TCE="$2"
VIDEO_CURTO="https://www.youtube.com/watch?v=jNQXAC9IVRw"
S=/saida
cd "$HOME" || exit 1
falhas=0
checar() {  # checar "descrição" comando...
  local desc="$1"; shift
  if "$@"; then echo "  OK    $desc"; else echo "  FALHA $desc"; falhas=$((falhas + 1)); fi
}
paragrafos() { local n; n="$(grep -c '^\[[0-9][0-9]:[0-9][0-9]:[0-9][0-9]\] [^[]' "$1" 2>/dev/null)"; echo "${n:-0}"; }

echo "== instalando do zero (modo teste)"
if ! TCE_TESTE=1 TCE_FONTE="$HOME/src" TCE_MODELOS="small" bash "$HOME/src/instalar.sh" > "$S/instalacao.log" 2>&1; then
  tail -40 "$S/instalacao.log"; echo "FALHA na instalação"; exit 1
fi
tail -4 "$S/instalacao.log"
cfg="$HOME/.config/tce/config"
sed -i 's/^FIEL_DEPOIS_DA_LIVE=.*/FIEL_DEPOIS_DA_LIVE="nao"/' "$cfg"
MOTOR="$HOME/.local/share/tce/app/tce/motor.py"
echo "yt-dlp $(yt-dlp --version)"

echo "== 1. tce diagnostico (YouTube de verdade, a partir do GitHub)"
timeout 900 tce diagnostico 2>&1 | tee "$S/1-diagnostico.txt" || true

echo "== 2. vídeo de uma sessão do TCE-MA: cada jeito de acesso"
timeout 900 python "$MOTOR" youtube-teste "$VIDEO_TCE" 2>&1 | tee "$S/2-video-tce.txt" || true

echo "== 3. pauta"
tce pauta "$HOME/src/testes/pauta-exemplo.txt" 2>&1 | tee "$S/3-pauta.txt"
checar "pauta salva" grep -q "4 processo" "$S/3-pauta.txt"

echo "== 4. live de verdade por 4 minutos"
LIVE=""
for u in $LIVES; do
  st="$(timeout 120 yt-dlp --no-warnings --skip-download --no-playlist --print live_status "$u" 2>/dev/null | tail -1)"
  echo "  $u -> ${st:-(não respondeu)}"
  if [ "$st" = "is_live" ]; then LIVE="$u"; break; fi
done
LIVE="${LIVE:-${LIVES%% *}}"
echo "  usando: $LIVE"
# o painel, como o navegador do celular veria (consulta a cada 10 s)
( for _ in $(seq 1 40); do
    curl -s --max-time 30 "http://127.0.0.1:8765/api" -o "$S/painel.tmp" 2>/dev/null \
      && [ -s "$S/painel.tmp" ] && mv "$S/painel.tmp" "$S/4-painel-api.json"
    sleep 10
  done ) &
vigia=$!
inicio=$(date +%s)
timeout -s INT 240 tce aovivo "$LIVE" > "$S/4-aovivo.log" 2>&1
rc=$?
kill "$vigia" 2>/dev/null; wait "$vigia" 2>/dev/null
echo "  (rodou $(( $(date +%s) - inicio )) s, saída $rc)"
cat "$S/4-aovivo.log"
pasta="$(sed -n 's/^PASTA_SAIDA="\(.*\)"/\1/p' "$cfg")"
pasta="${pasta:-$HOME/TCE-Transcricoes}"
h="$(ls -t "$pasta"/*"AO VIVO.txt" "$HOME"/TCE-Transcricoes/*"AO VIVO.txt" 2>/dev/null | head -1)"
[ -n "$h" ] && cp "$h" "$S/"
n="$(paragrafos "$h")"
api="$(python -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["pars"]))' "$S/4-painel-api.json" 2>/dev/null || echo 0)"
checar "TXT AO VIVO criado" test -s "$h"
checar "texto da live transcrito ($n parágrafos)" test "$n" -ge 2
checar "painel no navegador entregou o texto ($api parágrafos)" test "$api" -ge 1
checar "sem erro interno" bash -c "! grep -q Traceback \"$S/4-aovivo.log\""

echo "== 5. vídeo gravado curto (download + transcrição)"
timeout 1200 tce gravada "$VIDEO_CURTO" > "$S/5-gravada.log" 2>&1
rc=$?
cat "$S/5-gravada.log"
g="$(find "$pasta" "$HOME/TCE-Transcricoes" -maxdepth 1 -name '*.txt' ! -name '*AO VIVO*' \
      -newer "$S/4-aovivo.log" 2>/dev/null | head -1)"
[ -n "$g" ] && cp "$g" "$S/"
checar "gravada terminou (saída $rc)" test "$rc" -eq 0
checar "TXT da gravada com texto" test "$(paragrafos "$g")" -ge 1
checar "sem erro interno" bash -c "! grep -q Traceback \"$S/5-gravada.log\""

echo
if [ "$falhas" -gt 0 ]; then echo "SMOKE TEST: $falhas FALHA(S)"; exit 1; fi
echo "SMOKE TEST OK"
