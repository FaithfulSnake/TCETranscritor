#!/usr/bin/env bash
# Testes de ponta a ponta SEM YouTube e SEM whisper de verdade (uns 5 minutos):
# simulam o pior da live — YouTube barrando a leitura dos dados, barrando a consulta
# da situação, dizendo "acabou" por engano no meio da sessão, barrando a captura até
# achar o jeito certo — e conferem a pauta, o painel e o TXT.
# Precisa de: python3, ffmpeg. Variáveis: PY, SAIDA_TESTES.
set -uo pipefail
RAIZ="$(cd "$(dirname "$0")/.." && pwd)"
MOTOR="$RAIZ/tce/motor.py"
PY="${PY:-python3}"
T="${SAIDA_TESTES:-$(mktemp -d)}"
mkdir -p "$T"
export TCE_SEM_ATUALIZAR=1 TCE_ABRIR_PAINEL=0 TCE_NOTIFICAR=0 TCE_AVISO_PAUTA=0
unset TCE_PAUTA TCE_COOKIES 2>/dev/null || true
: > "$T/modelo-falso.bin"
# cópias dos programas falsos apontando para este Python (no Termux não existe /usr/bin/env)
PYCAMINHO="$(command -v "$PY")"
for f in yt-dlp-falso whisper-falso; do
  { echo "#!$PYCAMINHO"; tail -n +2 "$RAIZ/testes/$f"; } > "$T/$f" && chmod +x "$T/$f"
done
ffmpeg -nostdin -loglevel error -y -f lavfi -i "sine=frequency=300:duration=90" -c:a aac "$T/audio.m4a"
URL="https://www.youtube.com/watch?v=falso123"
# imagem de teste da live, para o vídeo pelo painel (precisa do ffmpeg com libx264)
VIDEO_TS=""
if ffmpeg -nostdin -loglevel error -y -f lavfi -i "testsrc=size=320x180:rate=15" -f lavfi -i "sine=frequency=440" \
     -t 6 -c:v libx264 -preset ultrafast -g 15 -pix_fmt yuv420p -c:a aac -f mpegts "$T/live.ts" 2>/dev/null; then
  VIDEO_TS="$T/live.ts"
fi
falhas=0
checar() {  # checar "descrição" comando...
  local desc="$1"; shift
  if "$@"; then echo "  OK    $desc"; else echo "  FALHA $desc"; falhas=$((falhas + 1)); fi
}
comum() {  # comum PASTA PORTA
  echo --whisper "$T/whisper-falso" --modelo "$T/modelo-falso.bin" --ytdlp "$T/yt-dlp-falso" \
       --dados "$1/dados" --pasta-saida "$1/saida" --cookies "$T/sem-cookies.txt" --nao-abrir --porta-painel "$2"
}
segundos_pcm() { "$PY" -c 'import os,sys,glob; f=glob.glob(sys.argv[1]+"/dados/sessoes/*/audio16k.pcm"); print(int(os.path.getsize(f[0])/32000) if f else 0)' "$1"; }
sem_traceback() { ! grep -q "Traceback" "$1"; }
vigiar_painel() {  # vigiar_painel PORTA ARQUIVO_JSON SEGUNDOS: o que o painel mostrou (máximos)
  "$PY" - "$1" "$2" "$3" <<'VIGIA' &
import json, sys, time, urllib.request
porta, saida, limite = sys.argv[1], sys.argv[2], float(sys.argv[3])
ab = urllib.request.build_opener(urllib.request.ProxyHandler({}))
r = {"pars": 0, "tem": None, "palavras": {}, "alertas_palavra": 0, "rel": 0, "assuntos": 0}
fim = time.time() + limite
while time.time() < fim:
    try:
        j = json.load(ab.open(f"http://127.0.0.1:{porta}/api", timeout=5))
    except Exception:
        time.sleep(0.2)
        continue
    r["pars"] = max(r["pars"], len(j.get("pars") or []))
    r["tem"] = j.get("tem", r["tem"])
    for p in (j.get("palavras") or {}).get("lista", []):
        r["palavras"][p["texto"]] = max(r["palavras"].get(p["texto"], 0), p["n"])
    r["alertas_palavra"] = max(r["alertas_palavra"], sum(1 for a in j.get("alertas") or [] if a.get("tipo") == "palavra"))
    r["rel"] = max(r["rel"], len(((j.get("relatorias") or {}).get("lista")) or []))
    r["assuntos"] = max(r["assuntos"], len(j.get("assuntos") or []))
    json.dump(r, open(saida, "w"))
    time.sleep(0.3)
VIGIA
}
viu() {  # viu ARQUIVO_JSON 'expressão python sobre r'
  "$PY" -c 'import json,sys; r=json.load(open(sys.argv[1])); sys.exit(0 if eval(sys.argv[2]) else 1)' "$1" "$2" 2>/dev/null
}

echo "== A. live com pauta; YouTube barra a consulta da situação e diz 'acabou' por engano no meio"
A="$T/a"; mkdir -p "$A"
"$PY" "$MOTOR" pauta "$RAIZ/testes/pauta-exemplo.txt" --dados "$A/dados" > "$A/pauta.log" 2>&1
checar "pauta carregada (4 processos)" grep -q "4 processo" "$A/pauta.log"
"$PY" "$MOTOR" filtro "contas da câmara regulares com ressalvas" --dados "$A/dados" > "$A/filtro.log" 2>&1
checar "filtro salvo" grep -q "Filtro salvo" "$A/filtro.log"
"$PY" "$MOTOR" palavra "Bacabal" --dados "$A/dados" > "$A/palavra.log" 2>&1
checar "palavra salva" grep -q "Bacabal" "$A/palavra.log"
# 3 conexões de 25 s; 1ª consulta da situação barrada; 2ª diz "not_live" por engano
# shellcheck disable=SC2046
FALSO_AUDIO="$T/audio.m4a" FALSO_TRECHOS="25,25,25" FALSO_ESTADO="$A/falso" \
FALSO_PRINT_BARRADO=1 FALSO_PRINT_ERRADO=2 FALSO_FALAS="$RAIZ/testes/falas.txt" FALSO_CONTADOR="$A/contador" \
FALSO_VIDEO="$VIDEO_TS" FALSO_ARGS_LOG="$A/whisper-args.log" \
timeout 400 "$PY" "$MOTOR" aovivo "$URL" $(comum "$A" 18801) > "$A/saida.log" 2>&1 &
pid=$!
api=""
vid=""
for _ in $(seq 1 240); do
  if grep -q "transcrito até" "$A/saida.log" 2>/dev/null; then
    api="$("$PY" -c 'import json,urllib.request; print(len(json.load(urllib.request.urlopen("http://127.0.0.1:18801/api", timeout=10))["pars"]))' 2>/dev/null)"
    # assiste 6 s da live pelo painel enquanto a transcrição continua
    vid="$("$PY" - <<'VIDEO'
import time, urllib.request
ab = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    r = ab.open("http://127.0.0.1:18801/video.mp4", timeout=40)
    d, t0 = b"", time.time()
    while time.time() - t0 < 6:
        b = r.read(4096)
        if not b:
            break
        d += b
    r.close()
    print(len(d), d[4:8].decode("latin-1"))
except Exception as e:
    print(0, type(e).__name__)
VIDEO
)"
    break
  fi
  sleep 1
done
wait "$pid"; rc=$?
cat "$A/saida.log"
h="$(ls "$A"/saida/*"AO VIVO.txt" 2>/dev/null | head -1)"
checar "terminou sem erro (rc=$rc)" test "$rc" -eq 0
checar "painel entregou o texto durante a live (${api:-0} parágrafos)" test "${api:-0}" -ge 1
if [ -n "$VIDEO_TS" ]; then
  checar "vídeo da live tocou pelo painel durante a transcrição ($vid)" test "${vid%% *}" -gt 10000 -a "${vid##* }" = ftyp
else
  echo "  (vídeo pelo painel: PULADO, ffmpeg sem libx264)"
fi
checar "não parou no 'acabou' falso: gravou as 3 conexões ($(segundos_pcm "$A") s)" test "$(segundos_pcm "$A")" -ge 70
checar "TXT ao vivo criado" test -s "$h"
checar "avisou o processo 2.345/2025 (por extenso)" grep -q ">>> PAUTA (CERTEZA ALTA): processo 2.345/2025" "$A/saida.log"
checar "avisou o processo 4517/2025" grep -q ">>> PAUTA (CERTEZA ALTA): processo 4517/2025" "$A/saida.log"
checar "marca [PAUTA] no TXT" grep -q "^\[[0-9:]*\] \[PAUTA: processo 2.345/2025 citado aqui" "$h"
checar "não confundiu R\$ 2.345,00 com processo" test "$(grep -c '>>> PAUTA.*2.345/2025' "$A/saida.log")" -eq 1
checar "resumo da pauta no fim do TXT" grep -q "PROCESSOS DA PAUTA" "$h"
checar "filtro avisou o voto do processo 2.345/2025" grep -q '>>> FILTRO "contas da câmara regulares com ressalvas": processo 2.345/2025' "$A/saida.log"
checar "processos relatados no fim do TXT" grep -q "Proc. 2.345/2025: Regular com ressalvas" "$h"
checar "marcou a queda de conexão" grep -q "conexão com a live caiu" "$h"
checar "avisou a palavra durante a live" grep -q '>>> PALAVRA "Bacabal"' "$A/saida.log"
checar "palavras procuradas no fim do TXT" grep -q '"Bacabal": [0-9]* vez' "$h"
checar "início → fim do processo no terminal" grep -q ">> #1 Proc. 2.345/2025 \[[0-9:]* → [0-9:]*" "$A/saida.log"
checar "início → fim do processo no TXT" grep -q "#1 \[[0-9:]* → [0-9:]*, .*Proc. 2.345/2025" "$h"
checar "ao vivo: decodificação rápida e sem refazer trechos (-bs 1 -nf)" \
  grep -q -- "-bs 1 -nf" "$A/whisper-args.log"
checar "sem erro interno" sem_traceback "$A/saida.log"

echo "== B. YouTube barra os dados da live e a captura até o último jeito (TV)"
B="$T/b"; mkdir -p "$B"
# shellcheck disable=SC2046
FALSO_AUDIO="$T/audio.m4a" FALSO_TRECHOS="20" FALSO_ESTADO="$B/falso" FALSO_SO_INFO=1 FALSO_EXIGE=tv_simply \
  timeout 400 "$PY" "$MOTOR" aovivo "$URL" $(comum "$B" 18802) --pauta nao > "$B/saida.log" 2>&1
rc=$?
cat "$B/saida.log"
h="$(ls "$B"/saida/*"AO VIVO.txt" 2>/dev/null | head -1)"
checar "terminou sem erro (rc=$rc)" test "$rc" -eq 0
checar "começou mesmo sem os dados da live" grep -q "Vou começar assim mesmo" "$B/saida.log"
checar "conectou depois de trocar de jeito" grep -q "(conectado à live)" "$B/saida.log"
checar "texto transcrito" grep -q "^\[00:00:[0-9][0-9]\] Senhor presidente" "$h"
checar "sem erro interno" sem_traceback "$B/saida.log"

echo "== F. live ainda não começou: espera sem trocar de jeito e começa sozinho"
F="$T/f"; mkdir -p "$F"
# shellcheck disable=SC2046
FALSO_AUDIO="$T/audio.m4a" FALSO_TRECHOS="20" FALSO_ESTADO="$F/falso" FALSO_ESPERA=2 \
  timeout 400 "$PY" "$MOTOR" aovivo "$URL" $(comum "$F" 18806) --pauta nao > "$F/saida.log" 2>&1
rc=$?
cat "$F/saida.log"
h="$(ls "$F"/saida/*"AO VIVO.txt" 2>/dev/null | head -1)"
checar "terminou sem erro (rc=$rc)" test "$rc" -eq 0
checar "avisou que a live ainda não começou" grep -q "a live ainda não começou" "$F/saida.log"
checar "não ficou trocando de jeito à toa" bash -c "! grep -q 'tentando conectar' \"$F/saida.log\""
checar "começou sozinho quando entrou no ar" grep -q "^\[00:00:[0-9][0-9]\] Senhor presidente" "$h"
checar "sem erro interno" sem_traceback "$F/saida.log"

echo "== C. bloqueio total por idade, sem conta: desiste com calma e explica (espera curta)"
C="$T/c"; mkdir -p "$C"
# shellcheck disable=SC2046
FALSO_AUDIO="$T/audio.m4a" FALSO_ESTADO="$C/falso" FALSO_EXIGE=--cookies FALSO_IDADE=1 \
  timeout 300 "$PY" "$MOTOR" aovivo "$URL" $(comum "$C" 18803) --pauta nao --espera-live 60 > "$C/saida.log" 2>&1
cat "$C/saida.log"
checar "explica e indica 'tce cookies'" grep -q "tce cookies" "$C/saida.log"
checar "sem erro interno" sem_traceback "$C/saida.log"

echo "== E. live com idade: a conta é configurada no meio (outra sessão) e a captura usa sozinha"
E="$T/e"; mkdir -p "$E"
# shellcheck disable=SC2046
FALSO_AUDIO="$T/audio.m4a" FALSO_TRECHOS="20" FALSO_ESTADO="$E/falso" FALSO_EXIGE=--cookies FALSO_IDADE=1 \
  timeout 400 "$PY" "$MOTOR" aovivo "$URL" $(comum "$E" 18805) --pauta nao --cookies "$E/cookies.txt" \
  > "$E/saida.log" 2>&1 &
pid=$!
for _ in $(seq 1 120); do
  grep -q "confirmação de IDADE" "$E/saida.log" 2>/dev/null && break
  sleep 1
done
sleep 5
printf '# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2000000000\tSID\tteste\n' > "$E/cookies.txt"
wait "$pid"; rc=$?
cat "$E/saida.log"
h="$(ls "$E"/saida/*"AO VIVO.txt" 2>/dev/null | head -1)"
checar "terminou sem erro (rc=$rc)" test "$rc" -eq 0
checar "explicou o problema da idade" grep -q "confirmação de IDADE" "$E/saida.log"
checar "pegou a conta sem parar a gravação" grep -q "achei a sua conta do YouTube" "$E/saida.log"
checar "texto transcrito" grep -q "^\[00:00:[0-9][0-9]\] Senhor presidente" "$h"
checar "sem erro interno" sem_traceback "$E/saida.log"

echo "== G. vídeo gravado: PROCESSOS (legenda do YouTube) com filtro e painel"
G="$T/g"; mkdir -p "$G"
"$PY" "$MOTOR" filtro "contas da câmara regulares com ressalvas" --dados "$G/dados" > /dev/null 2>&1
"$PY" "$MOTOR" palavra "João Carlos Pereira" --dados "$G/dados" > /dev/null 2>&1
vigiar_painel 18807 "$G/painel.json" 100
# shellcheck disable=SC2046
FALSO_ESTADO="$G/falso" FALSO_STATUS=was_live FALSO_FALAS_LEGENDA="$RAIZ/testes/falas.txt" \
  timeout 120 "$PY" "$MOTOR" legenda "$URL" $(comum "$G" 18807) --painel sim > "$G/saida.log" 2>&1
rc=$?
cat "$G/saida.log"
g="$(ls "$G"/saida/*LEGENDA*.txt 2>/dev/null | head -1)"
checar "terminou sem erro (rc=$rc)" test "$rc" -eq 0
checar "abriu o painel também no vídeo gravado" grep -q "Acompanhe no navegador" "$G/saida.log"
checar "processos relatados e voto no TXT" grep -q "Proc. 2345/2025: Regular com ressalvas" "$g"
checar "o filtro bateu com o processo" grep -q "2345/2025 \[[0-9:]*\] Regular com ressalvas" "$g"
checar "início → fim de cada processo no TXT" grep -q "#2 \[[0-9:]* → [0-9:]*, .*Proc. 4517/2025" "$g"
checar "palavra achada no vídeo gravado" grep -q '"João Carlos Pereira": 1 vez' "$g"
wait
checar "painel mostrou a palavra e o aviso" viu "$G/painel.json" 'r["palavras"].get("João Carlos Pereira",0)>=1 and r["alertas_palavra"]>=1'
checar "sem erro interno" sem_traceback "$G/saida.log"

echo "== D. vídeo gravado: download barrado troca de jeito"
D="$T/d"; mkdir -p "$D"
# shellcheck disable=SC2046
FALSO_AUDIO="$T/audio.m4a" FALSO_ESTADO="$D/falso" FALSO_EXIGE=web_embedded FALSO_STATUS=was_live \
  timeout 300 "$PY" "$MOTOR" gravada "$URL" $(comum "$D" 18804) --pauta nao > "$D/saida.log" 2>&1
rc=$?
cat "$D/saida.log"
g="$(ls "$D"/saida/*.txt 2>/dev/null | head -1)"
checar "terminou sem erro (rc=$rc)" test "$rc" -eq 0
checar "TXT da gravada com texto" grep -q "^\[00:0[0-9]:[0-9][0-9]\] Senhor presidente" "$g"
checar "sem erro interno" sem_traceback "$D/saida.log"

echo "== H. áudio gravado de uma AUDIÊNCIA de 6 min (perfil geral): palavras, nome parecido, assuntos e painel"
H="$T/h"; mkdir -p "$H"
for p in "licitação" "Joaquim Souza" "1234/2025" "propina"; do
  "$PY" "$MOTOR" palavra "$p" --dados "$H/dados" >> "$H/palavra.log" 2>&1
done
checar "4 palavras salvas" test "$("$PY" "$MOTOR" palavra --dados "$H/dados" 2>&1 | grep -c '^ *[0-9]')" -ge 4
ffmpeg -nostdin -loglevel error -y -f lavfi -i "sine=frequency=300:duration=360" -c:a aac "$H/audiencia gravada.m4a"
vigiar_painel 18808 "$H/painel.json" 100
# shellcheck disable=SC2046
FALSO_FALAS="$RAIZ/testes/audiencia.txt" FALSO_CONTADOR="$H/contador" \
  timeout 300 "$PY" "$MOTOR" arquivo "$H/audiencia gravada.m4a" $(comum "$H" 18808) --perfil geral --painel sim \
  > "$H/saida.log" 2>&1
rc=$?
wait
cat "$H/saida.log"
h="$(ls "$H"/saida/*.txt 2>/dev/null | head -1)"
checar "terminou sem erro (rc=$rc)" test "$rc" -eq 0
checar "TXT com o texto da audiência" grep -q "audiência de instrução" "$h"
checar "avisou 'licitação'" grep -q '>>> PALAVRA "licitação"' "$H/saida.log"
checar "achou o plural 'licitações'" grep -q "licitações no mesmo ano" "$h"
checar "achou o número falado por extenso" grep -q '"1234/2025": 1 vez' "$h"
checar "achou 'Joaquim Sousa' para 'Joaquim Souza' (parecido)" grep -q 'parecido: "joaquim sousa"' "$h"
checar "palavra não falada aparece como não falada" grep -q '"propina": não foi falada' "$h"
checar "perfil geral: sem pauta e sem processos do TCE" bash -c "! grep -q 'PROCESSOS RELATADOS\|PROCESSOS DA PAUTA\|>>> PAUTA' \"$h\" \"$H/saida.log\""
checar "painel abriu" grep -q "Acompanhe no navegador" "$H/saida.log"
checar "painel: só palavras (sem pauta/filtros do TCE)" viu "$H/painel.json" 'r["tem"]=={"pauta":False,"filtros":False,"palavras":True}'
checar "painel mostrou as palavras achadas" viu "$H/painel.json" 'r["palavras"].get("licitação",0)>=2 and r["pars"]>=2'
checar "assuntos separados no fim do TXT" grep -q "^ASSUNTOS (" "$h"
checar "assunto 1: a licitação da merenda (do início)" grep -q "^  A1 \[00:00:00 → 00:0[12]:[0-9][0-9].*\(merenda\|licitação\)" "$h"
checar "assunto 2: o acidente (começa perto de 1:54)" grep -q "^  A2 \[00:0[12]:[0-9][0-9] → .*\(caminhão\|rodovia\|acidente\)" "$h"
checar "assunto 3: o laudo médico (começa perto de 4:00)" grep -q "^  A3 \[00:0[34]:[0-9][0-9] → .*\(laudo\|perícia\|perito\|fratura\)" "$h"
checar "assuntos também no terminal" grep -q "^  A2 \[" "$H/saida.log"
checar "painel recebeu os assuntos" viu "$H/painel.json" 'r["assuntos"]>=3'
checar "sem erro interno" sem_traceback "$H/saida.log"

echo "== I. vídeo gravado de OUTRO SITE (não é YouTube), baixado pelo yt-dlp de verdade"
I="$T/i"; mkdir -p "$I/site"
if command -v yt-dlp > /dev/null 2>&1; then
  ffmpeg -nostdin -loglevel error -y -f lavfi -i "color=c=gray:s=320x240:d=60" -f lavfi -i "sine=frequency=300:duration=60" \
    -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest "$I/site/audiencia.mp4" 2>/dev/null \
    || ffmpeg -nostdin -loglevel error -y -f lavfi -i "color=c=gray:s=320x240:d=60" -f lavfi -i "sine=frequency=300:duration=60" \
         -c:v mpeg4 -c:a aac -shortest "$I/site/audiencia.mp4"
  (cd "$I/site" && exec "$PY" -m http.server 18810 --bind 127.0.0.1 > "$I/site.log" 2>&1) &
  srv=$!
  sleep 2
  "$PY" "$MOTOR" palavra "licitação" --dados "$I/dados" > /dev/null 2>&1
  # shellcheck disable=SC2046
  NO_PROXY="127.0.0.1,localhost" no_proxy="127.0.0.1,localhost" \
  FALSO_FALAS="$RAIZ/testes/audiencia.txt" FALSO_CONTADOR="$I/contador" \
    timeout 400 "$PY" "$MOTOR" gravada "http://127.0.0.1:18810/audiencia.mp4" $(comum "$I" 18809) \
    --ytdlp "$(command -v yt-dlp)" --perfil geral > "$I/saida.log" 2>&1
  rc=$?
  kill "$srv" 2>/dev/null; wait "$srv" 2>/dev/null
  cat "$I/saida.log"
  i="$(ls "$I"/saida/*.txt 2>/dev/null | head -1)"
  checar "terminou sem erro (rc=$rc)" test "$rc" -eq 0
  checar "baixou e transcreveu o vídeo do outro site" grep -q "audiência de instrução" "$i"
  checar "não falou em YouTube para um link de outro site" bash -c "! grep -qi 'do youtube' \"$I/saida.log\""
  checar "avisou a palavra" grep -q '>>> PALAVRA "licitação"' "$I/saida.log"
  checar "sem erro interno" sem_traceback "$I/saida.log"
else
  echo "  (PULADO: yt-dlp não instalado neste computador)"
fi

echo
if [ "$falhas" -gt 0 ]; then echo "FALHAS: $falhas"; exit 1; fi
echo "TODOS OS TESTES DE PONTA A PONTA (SIMULADOS) PASSARAM"
