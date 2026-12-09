#!/usr/bin/env python3
"""Painel aberto num navegador DE VERDADE (Chromium, tela de celular), como a pessoa vê:
pega erro de JavaScript que só aparece com a página rodando (o --check do node não pega).

  1. live do TCE: a página abre vazia e o texto vai chegando (pauta, processos, filtro, palavra)
  2. audiência pronta (perfil geral): palavras, assuntos e nada do TCE na tela
  3. palavra nova posta pelo próprio painel (botão Filtros > Palavras)
  4. sessão de ~4 h de verdade (35ª) num celular 4x mais lento: abre rápido e não trava
  5. vídeo: canal que não deixa tocar fora do YouTube (como o TCE-MA) -> a live toca pelo
     próprio Taqui; player do YouTube com erro -> cartão com "Abrir no YouTube"; vídeo
     gravado -> tocar no horário abre o vídeo naquele ponto

Precisa de node com o pacote playwright e o Chromium; sem eles, avisa e não falha.
Uso: python3 testes/navegador.py [tce/motor.py]
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MOTOR = sys.argv[1] if len(sys.argv) > 1 else os.path.join(RAIZ, "tce", "motor.py")
spec = importlib.util.spec_from_file_location("motor", MOTOR)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

node = shutil.which("node")
tem_pw = node and subprocess.run([node, "-e", "require('playwright')"], capture_output=True).returncode == 0
if not tem_pw:
    print("  (PULADO: node com playwright não instalado neste computador)")
    sys.exit(0)

# vídeo: o "YouTube" de verdade não entra no teste (o navegador.js também finge a API do player)
m.embed_youtube = lambda vid: {"bloq0000001": False, "gravad00001": False, "livre000001": True}.get(vid)

# o erro que a página engolir (try/catch do 'puxa') vai para o console, e o teste vê
m.PAINEL_HTML = m.PAINEL_HTML.replace("      falhas++;", "      falhas++; console.error('ERRO puxa: ' + e + ' ' + e.stack);", 1)

d = tempfile.mkdtemp()
SESSAO = [
    (10, "Bom dia a todos. Declaro aberta a sessão ordinária do pleno."),
    (60, "Processo número dois mil trezentos e quarenta e cinco barra dois mil e vinte e cinco, prestação de contas "
         "anual de governo do município de Bacabal, exercício 2024."),
    (90, "O Ministério Público de Contas opinou pela desaprovação das contas."),
    (120, "Diante do exposto, voto propondo ao plenário emitir parecer prévio pela desaprovação das contas. "
          "É como voto."),
    (180, "Próximo processo. Processo 4517 de 2025, tomada de contas especial da Prefeitura de São José de Ribamar."),
    (210, "Voto no sentido de julgar irregulares as contas, aplicando multa de 5 mil reais ao responsável. "
          "É como voto."),
    (260, "Considerando todos aprovados na forma relatada."),
]

# 1. live do TCE
pauta = m.Pauta(os.path.join(d, "pauta.json"))
pauta.definir(open(os.path.join(RAIZ, "testes", "pauta-exemplo.txt"), encoding="utf-8").read())
rel = m.Relatorias(os.path.join(d, "filtros.json"))
rel.adicionar_filtro("contas de governo desaprovadas")
pal = m.Palavras(os.path.join(d, "palavras.json"))
pal.adicionar("Bacabal")
p1 = m.Painel("32ª Sessão Ordinária do Pleno", "https://www.youtube.com/watch?v=falso123", "falso123", "aovivo", "",
              18911, pauta, rel, pal)
u1 = p1.iniciar()


sinal_live = os.path.join(d, "live_aberta")


def alimentar():
    fim = time.time() + 120  # a página abre vazia ("aguardando o primeiro trecho"); o texto
    while not os.path.exists(sinal_live) and time.time() < fim:   # só vem depois que ela abriu
        time.sleep(0.2)
    for t, tx in SESSAO:
        pars = [(t, tx)]
        av = pauta.analisar(pars)
        pars = m.com_marcas_pauta(pars, av) if av else pars
        evf = rel.analisar(pars, av, pauta)
        evp = pal.analisar(pars)
        p1.adicionar(pars)
        p1.alertar(av)
        p1.alertar(evf)
        p1.alertar([e for e in evp if not e["antigo"]])
        p1.atualizar(transcrito=m.hms(t), atraso="00:00:20", gravando=True)
        time.sleep(0.4)


threading.Thread(target=alimentar, daemon=True).start()

# 2 e 3. audiência pronta (perfil geral)
linhas = [x.strip() for x in open(os.path.join(RAIZ, "testes", "audiencia.txt"), encoding="utf-8") if x.strip()]
aud = [(k * 18.0, " ".join(linhas[k * 3:(k + 1) * 3])) for k in range(20)]
pal2 = m.Palavras(os.path.join(d, "palavras2.json"))
for x in ("licitação", "Joaquim Souza"):
    pal2.adicionar(x)
pal2.analisar(aud, silencioso=True)
p2 = m.Painel("Audiência de instrução", "", "", "arquivo", "", 18912, None, None, pal2)
u2 = p2.iniciar()
p2.adicionar(aud)
p2.definir_assuntos(m.assuntos(aud, fim=360))
p2.atualizar(transcrito=m.hms(aud[-1][0]), pronto=True)

# 4. sessão longa de verdade (35ª, ~4 h): o painel não pode ficar lento no celular
urls = {"live": u1, "audiencia": u2, "sinal_live": sinal_live}
p3 = None
real = sorted(x for x in os.listdir(os.path.join(RAIZ, "transcricoes")) if x.startswith("35"))
if real:
    longa = m.paragrafos_txt(os.path.join(RAIZ, "transcricoes", real[0]))
    n0 = len(longa) - 40
    rel3 = m.Relatorias(os.path.join(d, "filtros3.json"))
    rel3.adicionar_filtro("contas de governo desaprovadas")
    pal3 = m.Palavras(os.path.join(d, "palavras3.json"))
    for x in ("Bacabal", "multa", "Imperatriz"):
        pal3.adicionar(x)
    rel3.analisar(longa[:n0], silencioso=True)
    pal3.analisar(longa[:n0], silencioso=True)
    p3 = m.Painel(real[0][:-4], "https://www.youtube.com/watch?v=falso456", "falso456", "aovivo", "", 18913,
                  None, rel3, pal3)
    sinal = os.path.join(d, "comecar")
    urls.update(longa=p3.iniciar(), n0=n0, total=len(longa), sinal=sinal)
    p3.adicionar(longa[:n0])
    p3.atualizar(transcrito=m.hms(longa[n0 - 1][0]), atraso="00:00:20", gravando=True)

    def alimentar_longa():
        while not os.path.exists(sinal):      # espera a página carregar o que já foi transcrito
            time.sleep(0.2)
        for par in longa[n0:]:
            pars = [par]
            evf = rel3.analisar(pars)
            evp = pal3.analisar(pars)
            p3.adicionar(pars)
            p3.alertar(evf)
            p3.alertar([e for e in evp if not e["antigo"]])
            p3.atualizar(transcrito=m.hms(par[0]), atraso="00:00:20", gravando=True)
            time.sleep(0.35)

    threading.Thread(target=alimentar_longa, daemon=True).start()

# 5. vídeo
tem_x264 = False
ff = shutil.which("ffmpeg")
if ff:
    ts = os.path.join(d, "live.ts")
    tem_x264 = subprocess.run([ff, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                               "testsrc=size=320x180:rate=15", "-f", "lavfi", "-i", "sine=frequency=440",
                               "-t", "6", "-c:v", "libx264", "-preset", "ultrafast", "-g", "15", "-pix_fmt",
                               "yuv420p", "-c:a", "aac", "-f", "mpegts", ts], capture_output=True).returncode == 0
video_live = None
paineis_video = []
if tem_x264:
    os.environ.update(FALSO_VIDEO=ts, FALSO_ESTADO=os.path.join(d, "yt.estado"), TCE_SEM_ATUALIZAR="1")
    yt = m.YouTube(os.path.join(RAIZ, "testes", "yt-dlp-falso"), d, "", atualizar=False)
    video_live = m.VideoAoVivo(yt, "https://www.youtube.com/watch?v=bloq0000001", ff, os.path.join(d, "video.log"))
    pv = m.Painel("Live com o vídeo bloqueado pelo canal", "https://www.youtube.com/watch?v=bloq0000001",
                  "bloq0000001", "aovivo", "", 18914)
    urls["vtaqui"] = pv.iniciar()
    pv.definir_video_live(video_live)
    pv.adicionar([(10, "Bom dia. Declaro aberta a sessão.")])
    pv.atualizar(transcrito="00:00:10", atraso="00:00:20", gravando=True)
    paineis_video.append(pv)
    # canal que deixa: o player do YouTube, e também dá para ver pelo Taqui
    pl = m.Painel("Live de canal que deixa", "https://www.youtube.com/watch?v=livre000001", "livre000001",
                  "aovivo", "", 18917)
    urls["vlivre"] = pl.iniciar()
    pl.definir_video_live(m.VideoAoVivo(yt, "https://www.youtube.com/watch?v=livre000001", ff,
                                        os.path.join(d, "video2.log")))
    pl.adicionar([(10, "Bom dia.")])
    pl.atualizar(transcrito="00:00:10", gravando=True)
    paineis_video.append(pl)
else:
    print("  (vídeo pelo Taqui: PULADO, ffmpeg sem libx264 neste computador)")
pe = m.Painel("Live: player do YouTube dá erro", "https://www.youtube.com/watch?v=bloq0000002",
              "bloq0000002", "aovivo", "", 18915)
urls["verro"] = pe.iniciar()
pe.adicionar([(10, "Bom dia.")])
pe.atualizar(transcrito="00:00:10", gravando=True)
pg8 = m.Painel("Sessão gravada", "https://www.youtube.com/watch?v=gravad00001", "gravad00001", "arquivo", "", 18916)
urls["vgravada"] = pg8.iniciar()
pg8.adicionar([(0, "Abertura da sessão."), (60, "Primeiro processo da pauta."), (125, "Segundo processo.")])
pg8.atualizar(transcrito="00:02:05", pronto=True)
paineis_video += [pe, pg8]

# 6. vídeo gravado transcrevendo: a busca do início da fala e a prévia do trecho em andamento
pg9 = m.Painel("Sessão gravada (transcrevendo)", "", "", "arquivo", "", 18918)
urls["vprevia"] = pg9.iniciar()
urls["sinal_previa"] = os.path.join(d, "previa_aberta")
pg9.atualizar(etapa="procurando onde começa a fala… ouvindo 00:03:00")


def alimentar_previa():
    fim = time.time() + 200
    while not os.path.exists(urls["sinal_previa"]) and time.time() < fim:
        time.sleep(0.2)
    pg9.adicionar([(0.0, "[sem fala até 00:04:00 (vinheta, música ou espera): o Taqui pulou este trecho. "
                         "Para transcrever desde o começo: --do-inicio]")])
    pg9.atualizar(etapa="transcrevendo de 00:04:00 a 00:04:30…", previa=[
        {"h": "00:04:12", "t": 252.0, "tx": "Bom dia a todos, declaro aberta a sessão."},
        {"h": "00:04:18", "t": 258.0, "tx": "Passamos ao primeiro processo da pauta."}])
    time.sleep(4)
    pg9.adicionar([(252.0, "Bom dia a todos, declaro aberta a sessão. Passamos ao primeiro processo da pauta.")])
    pg9.atualizar(previa=[], etapa="", transcrito="00:04:30", pct=5, falta="~2 h")


threading.Thread(target=alimentar_previa, daemon=True).start()
paineis_video.append(pg9)

r = subprocess.run([node, os.path.join(RAIZ, "testes", "navegador.js"), json.dumps(urls)],
                   capture_output=True, text=True, timeout=300,
                   env={**os.environ, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
print(r.stdout, end="")
if r.stderr.strip():
    print(r.stderr[-2000:])
falhas_py = 0
if video_live is not None and "vtaqui" in urls and video_live.vezes == 0:
    print("  (download extra do vídeo: PULADO, o navegador não tocou o vídeo)")
elif video_live is not None and "vtaqui" in urls:
    fim = time.time() + 15
    while video_live.ligado() and time.time() < fim:   # fechou o vídeo: o download extra para
        time.sleep(0.5)
    ok = video_live.vezes >= 1 and not video_live.ligado()
    print(("  OK    " if ok else "  FALHA ") + "vídeo fechado no painel: o download extra parou sozinho"
          + ("" if ok else f"  -> vezes={video_live.vezes} ligado={video_live.ligado()}"))
    falhas_py += 0 if ok else 1
for pv in paineis_video:
    pv.encerrar(0)
p1.encerrar(0)
p2.encerrar(0)
if p3 is not None:
    p3.encerrar(0)
sys.exit(r.returncode or (1 if falhas_py else 0))
