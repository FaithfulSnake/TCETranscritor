#!/usr/bin/env python3
"""Testes rápidos do motor, sem YouTube e sem whisper de verdade (rodam em segundos).

Uso: python3 testes/unidade.py [tce/motor.py]
Cobre: detector de processos da pauta, filtros e relatorias (o que foi decidido em cada
processo), classificação dos erros do YouTube, troca de "jeitos" de acesso (yt-dlp falso),
situação da live barrada, e o painel no navegador.
"""
import http.client
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MOTOR = sys.argv[1] if len(sys.argv) > 1 else os.path.join(RAIZ, "tce", "motor.py")
# cópia do yt-dlp falso apontando para este Python (no Termux não existe /usr/bin/env)
FALSO = os.path.join(tempfile.mkdtemp(), "yt-dlp-falso")
with open(os.path.join(RAIZ, "testes", "yt-dlp-falso"), encoding="utf-8") as _f:
    _codigo = _f.read().split("\n", 1)[1]
with open(FALSO, "w", encoding="utf-8") as _f:
    _f.write(f"#!{sys.executable}\n{_codigo}")
os.chmod(FALSO, 0o755)
spec = importlib.util.spec_from_file_location("motor", MOTOR)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.avisar = lambda *a, **k: None          # sem barulho na saída dos testes

falhas = 0


def checar(desc, cond, detalhe=""):
    global falhas
    if cond:
        print(f"  OK    {desc}")
    else:
        falhas += 1
        print(f"  FALHA {desc}" + (f"\n        {detalhe}" if detalhe else ""))


# ---------------------------------------------------------------------------
print("== pauta: reconhecer o processo do jeito que o relator fala")
PAUTA = """INFORMATIVO DE PAUTA - SESSÃO ORDINÁRIA DO PLENO - 09/12/2026
1. Processo nº 2.345/2025-TCE/MA – Prestação de Contas Anual de Gestores da Câmara Municipal de Bacabal, exercício 2024. Responsável: Raimundo Nonato Ferreira Lima. Relator: Conselheiro João Jorge Jinkings Pavão.
2. Processo nº 4567/2024 - Tomada de Contas Especial - Prefeitura Municipal de São João dos Patos. Responsáveis: Ana Clara Souza e José Ribamar Costa. Relatora: Conselheira Substituta Maria da Silva.
3. Processo n° 10.012/2023 Denúncia. Município de Imperatriz. Relator: Conselheiro Fulano Beltrano
4. Processo nº 2346/2025 – Representação – Câmara Municipal de Caxias. Relator: Conselheiro Sicrano.
5. Processo 789/2026 – Consulta – Secretaria de Estado da Saúde. Relator: Conselheiro Beltrano.
Fundamento: Lei nº 8.666/1993; Resolução TCE nº 296/2018. Data: 18/11/2026"""
d = tempfile.mkdtemp()
p = m.Pauta(os.path.join(d, "pauta.json"))
checar("informativo vira 5 processos (lei e resolução ignoradas)", p.definir(PAUTA) == 5,
       [i["rotulo"] for i in p.itens])
CASOS = [
    (10, "Passamos agora ao próximo item da pauta.", set()),
    (40, "Processo número dois mil trezentos e quarenta e cinco barra dois mil e vinte e cinco, da Câmara de Bacabal.",
     {("2.345/2025", "forte")}),
    (70, "O relator vota pela regularidade com ressalvas.", set()),
    (400, "Item seguinte, processo 4567", {("4567/2024", "provavel")}),
    (430, "barra 2024, tomada de contas especial.", {("4567/2024", "forte")}),
    (900, "Agora o processo dez mil e doze de 2023, denúncia contra o município de Imperatriz.",
     {("10.012/2023", "forte")}),
    (1300, "O valor de R$ 2.345,00 foi devolvido em 2026.", set()),
    (2000, "Voltando à prefeitura de São João dos Patos, conforme já dito.", {("4567/2024", "talvez")}),
    (2100, "processo 4567 de 2023 não é deste ano", {("4567/2024", "provavel")}),
    (2700, "processo dois três quatro seis", {("2346/2025", "provavel")}),
    (2730, "barra vinte e cinco, câmara de caxias.", {("2346/2025", "forte")}),
    (3300, "Processo 23 45 de 2025, retorno de vista.", {("2.345/2025", "forte")}),
    (3700, "Processo 2354 barra 2025", {("2.345/2025", "provavel")}),
    (4300, "processo 2 mil 345 de 25", {("2.345/2025", "forte")}),
    (4900, "processo setecentos e oitenta e nove de dois mil e vinte e seis, consulta", {("789/2026", "forte")}),
    (5500, "a responsável Ana Clara Souza apresentou defesa", {("4567/2024", "talvez")}),
    (6100, "no dia 23 de 45 minutos", set()),
    (6700, "processo número 10.021/2023", {("10.012/2023", "provavel")}),
    (7300, "Processo 4.567-2024", {("4567/2024", "forte")}),
    (7900, "a sessão de 25 de novembro de 2025 julgou 2345 processos", set()),
]
for t, tx, esperado in CASOS:
    obtido = {(a["rotulo"], a["forca"]) for a in p.analisar([(t, tx)])}
    checar(f"t={t:<5} {tx[:60]}", obtido == esperado, f"obtido {sorted(obtido)}, esperado {sorted(esperado)}")

# repetição em seguida não gera aviso novo; marca no TXT; resumo no fim
p2 = m.Pauta(os.path.join(d, "p2.json"))
p2.definir(PAUTA)
a1 = p2.analisar([(100, "processo 789 de 2026")])
a2 = p2.analisar([(130, "processo 789 de 2026")])
checar("mesma citação 30 s depois não repete o aviso", len(a1) == 1 and not a2, (a1, a2))
pars = m.com_marcas_pauta([(100, "processo 789 de 2026")], a1)
checar("marca [PAUTA: ...] logo depois do parágrafo", len(pars) == 2 and pars[1][1].startswith("[PAUTA: processo 789/2026"),
       pars)
resumo = "\n".join(m.resumo_pauta_txt(p2))
checar("resumo no fim do TXT", "789/2026: citado em 00:01:40" in resumo and "não identificado no áudio" in resumo, resumo)
# número partido entre dois blocos
p3 = m.Pauta(os.path.join(d, "p3.json"))
p3.definir(PAUTA)
p3.analisar([(10, "vamos ao processo dois mil trezentos e quarenta e cinco")])
b = p3.analisar([(35, "barra dois mil e vinte e cinco, Bacabal")])
checar("número partido entre dois blocos ainda é reconhecido", any(x["rotulo"] == "2.345/2025" for x in b), b)
# texto colado errado não apaga a pauta boa
p4 = m.Pauta(os.path.join(d, "p4.json"))
p4.definir(PAUTA)
checar("texto sem processo não vira pauta", p4.definir("bom dia, sem pauta") == 0)
checar("e não apaga a pauta que já estava salva", len(m.Pauta(os.path.join(d, "p4.json")).itens) == 5)
# "2 mil 345" no fim do bloco anterior não esconde o processo do começo do bloco seguinte
p6 = m.Pauta(os.path.join(d, "p6.json"))
p6.definir(PAUTA)
p6.analisar([(10, "foram 2 mil 345 pessoas, 3 mil 100 e 4 mil 200")])
checar("número no começo do bloco depois de '2 mil 345'",
       any(x["rotulo"] == "4567/2024" for x in p6.analisar([(20, "4567 de 2024")])))
# a cauda de muito tempo atrás não junta com a fala nova (queda de 20 min)
p7 = m.Pauta(os.path.join(d, "p7.json"))
p7.definir(PAUTA)
p7.analisar([(10, "processo 4567")])
b7 = p7.analisar([(1210, "de 2024 em diante, outro assunto")])
checar("fala de 20 min depois não completa o número antigo", not any(x["forca"] == "forte" for x in b7), b7)
# outra transcrição (gravada) não mexe nas citações da live
viva = m.Pauta(os.path.join(d, "p8.json"))
viva.definir(PAUTA)
viva.analisar([(50, "processo 789 de 2026")])
outra = m.Pauta(os.path.join(d, "p8.json"))
outra.guardar_mencoes = False
outra.zerar_mencoes()
outra.analisar([(70, "processo 2.345/2025")])
time.sleep(0.05)
checar("a live não perde as citações quando outra transcrição roda",
       [mm["t"] for it in m.Pauta(os.path.join(d, "p8.json")).itens for mm in it["mencoes"]] == [50])
checar("a live não 'recarrega' a mesma pauta à toa", not viva.recarregar_se_mudou())
# troca da pauta por outro comando é percebida
p5 = m.Pauta(os.path.join(d, "p5.json"))
outro = m.Pauta(os.path.join(d, "p5.json"))
time.sleep(0.05)
outro.definir("Processo nº 1111/2026 – teste")
os.utime(os.path.join(d, "p5.json"), (time.time() + 5, time.time() + 5))
checar("pauta trocada em outra sessão é recarregada", p5.recarregar_se_mudou() and p5.itens[0]["num"] == "1111")

# ---------------------------------------------------------------------------
print("== erros do YouTube")
casos_erro = [
    ("ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies", "bloqueio"),
    ("ERROR: [youtube] x: Sign in to confirm your age. This video may be inappropriate for some users.", "bloqueio"),
    ("ERROR: unable to download video data: HTTP Error 403: Forbidden", "bloqueio"),
    ("ERROR: [youtube] x: Video unavailable. This video has been removed by the uploader", "definitivo"),
    ("ERROR: [youtube] x: Unable to download API page: <urlopen error [Errno -3] Temporary failure in name resolution>", "rede"),
    ("ERROR: [youtube] x: This live event will begin in 10 minutes.", "bloqueio"),
    ("ERROR: [youtube] x: Private video. Sign in if you've been granted access to this video", "definitivo"),
]
for texto, tipo in casos_erro:
    checar(f"{tipo:<10} <- {texto[18:70]}", m.tipo_erro_yt(texto) == tipo, m.tipo_erro_yt(texto))
checar("live anunciada que ainda não começou: só esperar",
       m.live_nao_comecou("ERROR: [youtube] x: This live event will begin in 5 minutes.") == "certo")
checar("bloqueio de robô não é confundido com espera",
       m.live_nao_comecou("ERROR: [youtube] x: Sign in to confirm you’re not a bot") == "")
exp = m.explicar_erro_ytdlp("ERROR: The downloaded file is empty")
checar("live recém-terminada explica e sugere 'tce fiel'", "fiel" in exp, exp)
checar("idade explica e sugere 'tce cookies'",
       "tce cookies" in m.explicar_erro_ytdlp("Sign in to confirm your age"))

# os jeitos de acesso só usam clientes que o yt-dlp conhece
VALIDOS = {"web", "web_safari", "web_embedded", "web_music", "web_creator", "android", "android_vr", "ios",
           "ios_producer", "visionos", "mweb", "tv", "tv_downgraded", "tv_samsung", "tv_simply"}
for chave, nome, extra in m.ESTRATEGIAS_YT:
    for arg in extra:
        mm = re.search(r"player_client=([\w,]+)", arg)
        if mm:
            desconhecidos = set(mm.group(1).split(",")) - VALIDOS
            checar(f"jeito '{chave}' só usa clientes válidos", not desconhecidos, desconhecidos)
chaves = [e[0] for e in m.ESTRATEGIAS_YT]
checar("todos os jeitos têm nomes diferentes", len(chaves) == len(set(chaves)))

# ---------------------------------------------------------------------------
print("== YouTube (yt-dlp falso): troca de jeito e situação da live")
os.environ["TCE_SEM_ATUALIZAR"] = "1"


def youtube(**amb):
    for k in [k for k in os.environ if k.startswith("FALSO_")]:
        del os.environ[k]
    pasta = tempfile.mkdtemp()
    os.environ["FALSO_ESTADO"] = os.path.join(pasta, "estado")
    os.environ.update({k: str(v) for k, v in amb.items()})
    return m.YouTube(FALSO, pasta, "", atualizar=False), pasta


yt, _ = youtube()
info = yt.info("https://www.youtube.com/watch?v=falso123")
checar("lê os dados do vídeo do jeito padrão", info["titulo"].startswith("Sessão de teste") and yt.i == 0)
yt, pasta = youtube(FALSO_EXIGE="web_embedded")
info = yt.info("https://www.youtube.com/watch?v=falso123", rodadas=1)
checar("barrado no padrão: acha sozinho o jeito que funciona", yt.ordem[yt.i][0] == "embed", yt.ordem[yt.i])
yt2 = m.YouTube(FALSO, pasta, "", atualizar=False)
checar("lembra o jeito que funcionou na próxima vez", yt2.ordem[0][0] == "embed", yt2.ordem[0])
yt, _ = youtube(FALSO_EXIGE="nenhum-jeito-funciona", FALSO_IDADE="1")
try:
    yt.info("https://www.youtube.com/watch?v=falso123", rodadas=1)
    checar("barrado em todos os jeitos dá erro claro", False)
except RuntimeError as e:
    checar("barrado em todos os jeitos dá erro claro (idade -> tce cookies)", "tce cookies" in str(e), str(e))
    checar("e não é tratado como erro definitivo (a live começa assim mesmo)", yt.ultimo_tipo != "definitivo")
yt, _ = youtube()
checar("situação: ao vivo", yt.status_live("https://www.youtube.com/watch?v=falso123") == "is_live")
yt, _ = youtube(FALSO_PRINT_BARRADO="5")
checar("situação barrada pelo YouTube = 'não sei' (não encerra a live)",
       yt.status_live("https://www.youtube.com/watch?v=falso123") is None)
yt, _ = youtube(FALSO_TRECHOS="0")
open(os.environ["FALSO_ESTADO"], "w").write("1")
checar("situação: a live terminou", yt.status_live("https://www.youtube.com/watch?v=falso123") == "was_live")
# a conta configurada com a live já rodando passa a ser usada
pasta_c = tempfile.mkdtemp()
yt = m.YouTube(FALSO, pasta_c, os.path.join(pasta_c, "cookies.txt"), atualizar=False)
checar("sem conta: não há jeito 'cookies'", "cookies" not in [e[0] for e in yt.ordem] and not yt.cookies_novos())
open(os.path.join(pasta_c, "cookies.txt"), "w").write("# Netscape HTTP Cookie File\n")
checar("conta criada no meio: passa a usar na hora", yt.cookies_novos() and yt.ordem[yt.i][0] == "cookies")
# link de canal (sem o código do vídeo) não reaproveita a sessão de outro dia
b1 = m.info_basica_youtube("https://www.youtube.com/@canal-que-nao-existe-tce/live")
checar("link de canal: a chave da sessão inclui a data", len(b1["id"]) == 11 and b1["status"] == "is_live")
# download de vídeo gravado trocando de jeito
audio = os.path.join(tempfile.mkdtemp(), "a.m4a")
open(audio, "wb").write(b"\0" * 100)
yt, _ = youtube(FALSO_EXIGE="ios_producer", FALSO_AUDIO=audio)
destino = tempfile.mkdtemp()
try:
    baixado = yt.baixar("https://www.youtube.com/watch?v=falso123", "ba", destino)
    checar("gravada: download barrado troca de jeito até baixar", os.path.exists(baixado) and yt.ordem[yt.i][0] == "apps",
           yt.ordem[yt.i])
except RuntimeError as e:
    checar("gravada: download barrado troca de jeito até baixar", False, str(e))

# ---------------------------------------------------------------------------
print("== vídeo: canal que não deixa tocar fora do YouTube (como o TCE-MA)")
import urllib.error as _ue  # noqa: E402
import urllib.request  # noqa: E402
_orig_urlopen = m.urllib.request.urlopen


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _abre_com(resultado):
    def f(req, timeout=None):
        if isinstance(resultado, Exception):
            raise resultado
        return _Resp()
    return f


try:
    m.urllib.request.urlopen = _abre_com(None)
    checar("canal que deixa: embed = sim", m.embed_youtube("wnp3vLdH2hw") is True)
    m.urllib.request.urlopen = _abre_com(_ue.HTTPError("u", 401, "Unauthorized", {}, None))
    checar("canal que não deixa (401, como o TCE-MA): embed = não", m.embed_youtube("wnp3vLdH2hw") is False)
    m.urllib.request.urlopen = _abre_com(_ue.HTTPError("u", 404, "Not Found", {}, None))
    checar("vídeo que o oEmbed não acha: não sei", m.embed_youtube("wnp3vLdH2hw") is None)
    m.urllib.request.urlopen = _abre_com(_ue.URLError("sem rede"))
    checar("sem rede: não sei (e não trava)", m.embed_youtube("wnp3vLdH2hw") is None)
finally:
    m.urllib.request.urlopen = _orig_urlopen
checar("código que não é do YouTube: não pergunta", m.embed_youtube("") is None and m.embed_youtube("arquivo.mp4") is None)
# a captura não usa o player embutido: mesmo com o "web_embedded" barrado, acha outro jeito
yt, _ = youtube(FALSO_SEM_EMBED="1", FALSO_EXIGE="tv_downgraded")
try:
    info = yt.info("https://www.youtube.com/watch?v=falso123", rodadas=1)
    checar("canal que bloqueia o embed: os dados do vídeo vêm por outro jeito", yt.ordem[yt.i][0] == "tv", yt.ordem[yt.i])
except RuntimeError as e:
    checar("canal que bloqueia o embed: os dados do vídeo vêm por outro jeito", False, str(e))
checar("e o bloqueio do embed não é tratado como erro definitivo", yt.ultimo_tipo != "definitivo", yt.ultimo_tipo)
# o painel descobre sozinho que o canal bloqueia e oferece a live pelo Taqui
_orig_embed = m.embed_youtube
m.embed_youtube = lambda vid: False
try:
    pv = m.Painel("Live bloqueada", "https://www.youtube.com/watch?v=falso123", "falso123", "aovivo", "", 18960)
    uv = pv.iniciar()
    fim_t = time.time() + 5
    while pv.info["embed"] is None and time.time() < fim_t:
        time.sleep(0.05)
    checar("painel descobre que o canal bloqueia o player", pv.info["embed"] is False, pv.info)
    checar("sem o vídeo pelo Taqui ligado: local = não", pv.info["local"] is False)
    ff = shutil.which("ffmpeg")
    ts = os.path.join(tempfile.mkdtemp(), "live.ts")
    x264 = bool(ff) and subprocess.run(
        [ff, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=15",
         "-f", "lavfi", "-i", "sine=frequency=440", "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-g", "15",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "mpegts", ts], capture_output=True).returncode == 0
    if not x264:
        print("  (vídeo pelo Taqui: PULADO, ffmpeg sem libx264 neste computador)")
    else:
        ytv, pastav = youtube(FALSO_VIDEO=ts)
        vv = m.VideoAoVivo(ytv, "https://www.youtube.com/watch?v=falso123", ff, os.path.join(pastav, "video.log"))
        pv.definir_video_live(vv)
        checar("com o vídeo pelo Taqui: local = sim", pv.info["local"] is True)
        ab = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        r = ab.open(uv + "video.mp4", timeout=40)
        dados, t0 = b"", time.time()
        while time.time() - t0 < 12 and len(dados) < 20000:
            b = r.read(4096)
            if not b:
                break
            dados += b
        checar("vídeo pelo Taqui: chega um MP4 (ftyp) enquanto a live passa", dados[4:8] == b"ftyp" and len(dados) > 5000,
               (len(dados), dados[4:8]))
        checar("e o ffmpeg só troca a embalagem (o yt-dlp e o ffmpeg estão ligados)", vv.ligado())
        saida_mp4 = os.path.join(pastav, "v.mp4")
        open(saida_mp4, "wb").write(dados)
        fp = shutil.which("ffprobe")
        if fp:
            cods = subprocess.run([fp, "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", saida_mp4],
                                  capture_output=True, text=True).stdout.split()
            checar("o MP4 tem imagem (h264) e som (aac)", "h264" in cods and "aac" in cods, cods)
        r.close()
        fim_t = time.time() + 10
        while vv.ligado() and time.time() < fim_t:
            time.sleep(0.2)
        checar("fechou o vídeo: o download extra para sozinho", not vv.ligado())
        try:
            ab.open(urllib.request.Request(uv + "video.mp4", headers={"Range": "bytes=500-"}), timeout=10)
            checar("pedido de pular para o meio (ao vivo não dá): recusado", False)
        except urllib.error.HTTPError as e:
            checar("pedido de pular para o meio (ao vivo não dá): recusado", e.code == 416, e.code)
        checar("e não liga o vídeo à toa", not vv.ligado())
    pv.encerrar(0)
finally:
    m.embed_youtube = _orig_embed

# ---------------------------------------------------------------------------
print("== filtros: entender o pedido escrito do jeito da pessoa")
CASOS_FILTRO = [
    ("quero que você veja todos os processos com contas anuais de governo desaprovados",
     {"naturezas": ["contas_governo"], "resultados": ["desaprovacao"], "palavras": []}),
    ("contas anuais de Câmara Municipal de gestores com contas regulares ou irregulares",
     {"naturezas": ["contas_gestao"], "entes": ["camara"], "palavras": [],
      "resultados": ["irregular", "regular", "regular_ressalvas"]}),
    ("representações procedentes com multa",
     {"naturezas": ["representacao"], "multa": True, "resultados": ["parcialmente_procedente", "procedente"]}),
    ("recursos não providos", {"naturezas": ["recurso"], "resultados": ["nao_provimento"]}),
    ("contas de governo de Caxias", {"naturezas": ["contas_governo"], "palavras": ["caxias"]}),
    ("processos que pediram vista", {"resultados": ["vista"], "palavras": []}),
    ("contas da prefeitura de 2023 irregulares", {"entes": ["prefeitura"], "exercicio": "2023",
                                                 "resultados": ["irregular"]}),
    ("processo 3858/2025", {"num": "3858", "ano": "2025"}),
]
for texto, esperado in CASOS_FILTRO:
    f = m.interpretar_filtro(texto)
    errado = {k: f[k] for k, v in esperado.items() if f[k] != v}
    checar(f"filtro: {texto[:60]}", not errado and not m.filtro_vazio(f), f"{errado} -> {m.descrever_filtro(f)}")
checar("texto sem sentido não vira filtro", m.filtro_vazio(m.interpretar_filtro("bom dia xyz")))

print("== números de processo do jeito que o Whisper escreve")
for texto, esperado in [("processo 3858 de 2025,", [("3858", "2025")]),
                        ("processo 3278-25 da", [("3278", "2025")]),
                        ("processo 3407-2025-2024 contas", [("3407", "2025")]),
                        ("processo 230, 2024 de", [("230", "2024")]),
                        ("processos 3333 de 2025 e 4444 de 2025 foram", [("3333", "2025"), ("4444", "2025")]),
                        ("processo 78 91, barra 25.", [("7891", "2025")]),
                        ("processo 69 63/2020, recurso", [("6963", "2020")]),
                        ("processo, o de numero 3923, a auditoria", [("3923", "")])]:
    i = texto.index(" ")
    lidos = [(n, a) for n, a, _ in m._ler_numeros(texto, i)]
    checar(f"'{texto}' -> {esperado}", lidos == esperado, lidos)

print("== relatorias: separar os processos do jeito que são chamados")
rf = m.Relatorias("")
with open(os.path.join(RAIZ, "testes", "falas.txt"), encoding="utf-8") as _f:
    rf.analisar([(i * 8, linha) for i, linha in enumerate(_f.read().splitlines())])
checar("'o de número 4.517 de 2025' e 'vamos agora ao processo 78 91, barra 25'",
       [x["rotulo"] for x in rf.lista] == ["2345/2025", "4517/2025", "7891/2025"], [x["rotulo"] for x in rf.lista])
checar("'O relator vota pela regularidade com ressalvas' = voto do relator",
       rf.lista and rf.lista[0]["resultado"] == "regular_ressalvas" and rf.lista[0]["res_classe"] == "relator",
       rf.lista and (rf.lista[0]["resultado"], rf.lista[0]["res_classe"]))
checar("o 2345/2025 não pega a natureza dos processos seguintes",
       rf.lista and rf.lista[0]["naturezas"] == ["contas_gestao"], rf.lista and rf.lista[0]["naturezas"])

print("== relatorias: o que aconteceu em cada processo (sessão falada de exemplo)")
SESSAO = [
    (10, "Bom dia a todos. Declaro aberta a sessão ordinária do pleno."),
    (60, "Processo número 2345 de 2025, prestação de contas anual de governo do município de Bacabal, "
         "exercício 2024. Relator conselheiro João Jorge."),
    (90, "O Ministério Público de Contas opinou pela desaprovação das contas."),
    (120, "Diante do exposto, voto propondo ao plenário emitir parecer prévio pela desaprovação das contas. "
          "É como voto."),
    (180, "Próximo processo. Processo 4567 de 2024, prestação de contas anual de gestores da Câmara Municipal "
          "de Caxias, exercício 2023."),
    (210, "Voto no sentido de julgar irregulares as contas, aplicando multa de 5 mil reais ao responsável. "
          "É como voto."),
    (260, "Processo 1111 de 2025, representação contra a prefeitura de Imperatriz."),
    (280, "Senhor presidente, peço vista do processo."),
    (330, "Considerando todos aprovados na forma relatada."),
    (360, "Os processos 3333 de 2025 e 4444 de 2025 foram retirados de pauta."),
    (400, "Processo 5555 de 2025, recurso de reconsideração interposto contra o parecer prévio que recomendou "
          "a desaprovação das contas de governo de Codó, exercício 2021."),
    (430, "Voto pelo conhecimento e não provimento do recurso, mantendo-se a decisão recorrida. É como voto."),
    (470, "Processo 6666 de 2025, prestação de contas anual de governo do município de Pinheiro, exercício 2023."),
    (500, "O relator vota pela aprovação com ressalvas das contas. É o voto."),
    (530, "Considerando todos aprovados na forma relatada."),
]
rel = m.Relatorias(os.path.join(d, "filtros.json"))
fg, _ = rel.adicionar_filtro("contas de governo desaprovadas")
fc, _ = rel.adicionar_filtro("contas de gestão da câmara regulares ou irregulares")
eventos = []
for par in SESSAO:
    eventos += [(par[0], ev) for ev in rel.analisar([par])]
por_num = {r["num"]: r for r in rel.lista}
checar("separa os 7 processos (inclusive os 2 retirados de pauta)",
       sorted(por_num) == ["1111", "2345", "3333", "4444", "4567", "5555", "6666"], sorted(por_num))
r = por_num.get("2345", {})
checar("2345/2025: contas de governo, Bacabal, exercício 2024",
       r.get("naturezas") == ["contas_governo"] and r.get("municipio") == "Bacabal" and r.get("exercicio") == "2024",
       r and (r["naturezas"], r["municipio"], r["exercicio"]))
checar("2345/2025: desaprovação pelo voto do relator, aprovado pelo plenário",
       r.get("resultado") == "desaprovacao" and r.get("res_classe") == "relator" and r.get("proclamado"),
       r and (r["resultado"], r["res_classe"], r["proclamado"]))
niveis = [(t, ev["nivel"]) for t, ev in eventos if ev["num"] == "2345"]
checar("aviso cresce: começou (1) -> parecer do MP (2) -> voto (3)", niveis == [(60, 1), (90, 2), (120, 3)], niveis)
r = por_num.get("4567", {})
checar("4567/2024: câmara, irregular, multa de R$ 5 mil",
       r.get("ente") == "camara" and r.get("resultado") == "irregular" and r.get("multa_valor") == "R$ 5 mil",
       r and (r["ente"], r["resultado"], r["multa_valor"]))
checar("1111/2025: pedido de vista (não conta como aprovado)",
       por_num.get("1111", {}).get("situacao") == "vista" and not por_num["1111"]["proclamado"])
checar("3333 e 4444: retirados de pauta", all(por_num.get(n, {}).get("situacao") == "retirado" for n in ("3333", "4444")))
r = por_num.get("5555", {})
checar("recurso: o resultado é o do recurso (não provido), não a decisão recorrida",
       r.get("resultado") == "nao_provimento" and "recurso" in r.get("naturezas", []), r and r["resultado"])
checar("recurso: a decisão recorrida não dispara aviso de voto de desaprovação",
       not any(ev["num"] == "5555" and ev["nivel"] == 3 for _, ev in eventos))
r = por_num.get("6666", {})
checar("6666/2025: aprovação com ressalvas", r.get("resultado") == "aprovacao_ressalvas", r and r["resultado"])
checar("filtro de governo desaprovadas acha só o 2345", [x["rotulo"] for x, n in rel.achados(fg) if n == 3] == ["2345/2025"],
       [(x["rotulo"], n) for x, n in rel.achados(fg)])
checar("filtro da câmara acha só o 4567", [x["rotulo"] for x, n in rel.achados(fc) if n == 3] == ["4567/2024"],
       [(x["rotulo"], n) for x, n in rel.achados(fc)])
linhas = "\n".join(m.linhas_relatorias(rel))
checar("lista no fim do TXT", "PROCESSOS RELATADOS" in linhas and "Proc. 2345/2025: Desaprovação" in linhas
       and "FILTROS:" in linhas and "4567/2024 [00:03:30] Irregular" in linhas, linhas[-600:])
# filtro posto depois: acha o que já foi relatado
f3, antigos = rel.adicionar_filtro("contas de governo aprovadas com ressalvas")
checar("filtro novo no meio da live acha o que já foi relatado",
       [ev["rotulo"] for ev in antigos if ev["nivel"] == 3] == ["6666/2025"], [(e["rotulo"], e["nivel"]) for e in antigos])
checar("os filtros ficam salvos", len(m.Filtros(os.path.join(d, "filtros.json")).lista) == 3)
checar("apagar filtro pelo número", rel.remover_filtro("3") == 1 and len(rel.filtros.lista) == 2)

# sessão real (35ª do Pleno, 02/12/2026): os votos que conferimos ouvindo o vídeo
real = [c for c in os.listdir(os.path.join(RAIZ, "transcricoes")) if c.startswith("35")] \
    if os.path.isdir(os.path.join(RAIZ, "transcricoes")) else []
if real:
    rr = m.Relatorias("")
    rr.analisar(m.paragrafos_txt(os.path.join(RAIZ, "transcricoes", real[0])), silencioso=True)
    pn = {x["rotulo"]: x for x in rr.lista}
    for rot, res in [("3858/2025", "aprovacao_ressalvas"), ("3313/2025", "irregular"), ("2478/2021", "vista")]:
        checar(f"sessão real: {rot} = {res}", pn.get(rot, {}).get("resultado") == res, pn.get(rot, {}).get("resultado"))
    checar("sessão real: mais de 80 processos separados", len(rr.lista) > 80, len(rr.lista))
else:
    print("  (sem as transcrições reais: pulei a sessão de verdade)")

print("== painel em todos os modos (gravada, fiel, legenda, relatorias), não só ao vivo")
import argparse  # noqa: E402
_gh = os.environ.pop("GITHUB_ACTIONS", None)
checar("PAINEL=auto abre no vídeo gravado", m.quer_painel(argparse.Namespace(painel="auto"), False))
checar("PAINEL=auto abre ao vivo", m.quer_painel(argparse.Namespace(painel="auto"), True))
checar("PAINEL=nao desliga", not m.quer_painel(argparse.Namespace(painel="não"), True))
os.environ["GITHUB_ACTIONS"] = "true"
checar("na nuvem do GitHub (ninguém olhando) só ao vivo", not m.quer_painel(argparse.Namespace(painel="auto"), False))
if _gh is None:
    os.environ.pop("GITHUB_ACTIONS", None)
else:
    os.environ["GITHUB_ACTIONS"] = _gh
visto = {}


def _olhar(painel, segundos=0):   # no lugar do "Enter para fechar": olha o que a página receberia
    c = http.client.HTTPConnection("127.0.0.1", int(painel.url.rsplit(":", 1)[1].strip("/")), timeout=10)
    c.request("GET", "/api?desde=0&rv=-1")
    visto.update(json.loads(c.getresponse().read()))
    c.close()


_segurar, m.segurar_painel = m.segurar_painel, _olhar
relg = m.Relatorias("")
relg.filtros.adicionar("contas de governo desaprovadas", salvar=False)
relg.analisar(SESSAO, (), None, silencioso=True)
m.painel_pronto(argparse.Namespace(painel="sim", porta_painel=18780, abrir_painel=False, dados=d),
                "Sessão gravada", "https://www.youtube.com/watch?v=falso123", os.path.join(d, "x.txt"),
                SESSAO, None, relg)
m.segurar_painel = _segurar
checar("sessão pronta: o painel recebe o texto inteiro", len(visto.get("pars", [])) == len(SESSAO), len(visto.get("pars", [])))
checar("sessão pronta: 'concluído' sem parar de atualizar (dá para pôr filtro)",
       visto.get("situacao", {}).get("pronto") and not visto.get("situacao", {}).get("fim"), visto.get("situacao"))
checar("sessão pronta: lista dos processos relatados no painel",
       len((visto.get("relatorias") or {}).get("itens", [])) == 7, visto.get("relatorias"))
checar("sessão pronta: aviso do filtro no painel",
       any(a.get("tipo") == "filtro" and a["rotulo"] == "2345/2025" for a in visto.get("alertas", [])),
       visto.get("alertas"))

# ---------------------------------------------------------------------------
print("== painel no navegador")
pp = m.Pauta(os.path.join(d, "painel.json"))
relp = m.Relatorias(os.path.join(d, "filtros-painel.json"))
painel = m.Painel("Sessão teste", "https://www.youtube.com/watch?v=falso123", "falso123", "aovivo", "", 18765, pp,
                  relp)
url = painel.iniciar()
checar("painel abriu", url.startswith("http://127.0.0.1:"), url)
porta = int(url.rsplit(":", 1)[1].strip("/"))


def pedir(metodo, caminho, corpo=None, cab=None):
    c = http.client.HTTPConnection("127.0.0.1", porta, timeout=10)
    c.request(metodo, caminho, body=corpo, headers=cab or {})
    r = c.getresponse()
    dados = r.read()
    c.close()
    return r.status, dados


st, html = pedir("GET", "/")
checar("página carrega", st == 200 and b"<script>" in html)
# o Chrome de verdade pede o ícone da aba: não pode dar "não encontrado" (vira erro no console)
checar("página traz o ícone da aba", b'rel="icon" href="data:image/svg+xml' in html)
checar("pedido do ícone da aba não dá 404", pedir("GET", "/favicon.ico")[0] == 204)
painel.adicionar([(5, "Bom dia, aberta a sessão."), (30, "Processo setecentos e oitenta e nove de 2026.")])
st, corpo = pedir("GET", "/api?desde=0")
j = json.loads(corpo)
checar("API entrega os parágrafos", st == 200 and len(j["pars"]) == 2 and j["pars"][1]["h"] == "00:00:30")
st, _ = pedir("POST", "/pauta?nome=p.txt", PAUTA.encode())
checar("enviar pauta sem o cabeçalho do painel é recusado", st == 403)
st, _ = pedir("POST", "/pauta?nome=p.txt", PAUTA.encode(), {"X-TCE": "1", "Origin": "http://site-malicioso.com"})
checar("enviar pauta de outro site é recusado", st == 403)
st, _ = pedir("GET", "/api", cab={"Host": "malicioso.com"})
checar("pedido com outro endereço (DNS rebinding) é recusado", st == 403)
st, corpo = pedir("POST", "/pauta?nome=p.txt", PAUTA.encode(), {"X-TCE": "1", "Origin": url.rstrip("/")})
checar("pauta enviada pelo painel", st == 200 and json.loads(corpo).get("n") == 5, corpo)
j = json.loads(pedir("GET", "/api?desde=0")[1])
checar("pauta nova procura no que já foi falado e avisa",
       any(a["rotulo"] == "789/2026" and a["forca"] == "forte" for a in j["alertas"]), j["alertas"])
checar("a pauta aparece no painel", j["pauta"] and len(j["pauta"]["itens"]) == 5)
relp.analisar(SESSAO[:4])
painel.atualizar()
st, _ = pedir("POST", "/filtro", "contas de governo desaprovadas".encode())
checar("filtro sem o cabeçalho do painel é recusado", st == 403)
st, corpo = pedir("POST", "/filtro", "contas de governo desaprovadas".encode(), {"X-TCE": "1", "Origin": url.rstrip("/")})
jf = json.loads(corpo) if st == 200 else {}
checar("filtro enviado pelo painel acha o processo já votado", jf.get("ok") and jf.get("achados") == 1, corpo)
st, corpo = pedir("POST", "/filtro", "bom dia xyz".encode(), {"X-TCE": "1", "Origin": url.rstrip("/")})
checar("filtro que não dá para entender volta explicação",
       st == 400 and "entendi" in json.loads(corpo).get("erro", ""), (st, corpo))
j = json.loads(pedir("GET", "/api?desde=0&rv=-1")[1])
rj = j.get("relatorias") or {}
checar("o painel recebe os processos relatados e os filtros",
       [x["rotulo"] for x in rj.get("itens", [])] == ["2345/2025"] and len(rj.get("filtros", [])) == 1
       and rj["filtros"][0]["achados"][0]["nivel"] == 3, rj)
checar("aviso do filtro aparece no painel",
       any(a.get("tipo") == "filtro" and a["rotulo"] == "2345/2025" and a["nivel"] == 3 for a in j["alertas"]), j["alertas"])
j2 = json.loads(pedir("GET", f"/api?desde=0&rv={rj.get('v')}")[1])
checar("sem mudança, o painel não recebe a lista de novo", "relatorias" not in j2)
fid = rj["filtros"][0]["id"] if rj.get("filtros") else ""
st, corpo = pedir("POST", f"/filtro/apagar?id={fid}", b"", {"X-TCE": "1", "Origin": url.rstrip("/")})
j = json.loads(pedir("GET", "/api?desde=0&rv=-1")[1])
checar("apagar o filtro pelo painel tira o filtro e o aviso",
       st == 200 and not j["relatorias"]["filtros"] and not any(a.get("tipo") == "filtro" for a in j["alertas"]), corpo)
painel.encerrar(espera=0)

# ---------------------------------------------------------------------------
print("== relatorias: início e fim de cada processo (faixa no painel e no TXT)")
rr2 = m.Relatorias("")
rr2.analisar(SESSAO, silencioso=True)
rr2.encerrar(560)
pt = {x["num"]: x for x in rr2.lista}
checar("2345/2025 começa onde foi chamado e termina onde começa o próximo",
       pt["2345"]["t"] == 60 and pt["2345"]["fim"] == pt["4567"]["t"], (pt["2345"]["t"], pt["2345"]["fim"]))
falados = [x for x in rr2.lista if x["_base"]]
checar("todo processo falado tem início e fim, e o fim não vem antes do início",
       all(x["fim"] is not None and x["fim"] >= x["t"] for x in falados),
       [(x["rotulo"], x["t"], x["fim"]) for x in falados])
checar("faixas em ordem e sem sobrepor",
       all(a["fim"] <= b["t"] + 0.01 for a, b in zip(falados, falados[1:])),
       [(x["rotulo"], x["t"], x["fim"]) for x in falados])
checar("o último processo termina no fim da transcrição", falados[-1]["fim"] == 560, falados[-1]["fim"])
linhas = "\n".join(m.linhas_relatorias(rr2))
checar("TXT: '#n [início → fim, duração] Proc.'",
       re.search(r"#\d+ \[00:01:00 → 00:\d\d:\d\d, \d+ min \d\d s\] Proc\. 2345/2025", linhas) is not None, linhas[:900])
itens = rr2.resumo()["itens"]
checar("painel recebe início, fim e duração de cada processo",
       all(("fim" in it and "fim_h" in it and "dur" in it) for it in itens)
       and any(it["fim_h"] and it["dur"] for it in itens), itens[:2])
ao_vivo = m.Relatorias("")
for par in SESSAO[:6]:
    ao_vivo.analisar([par])
checar("ao vivo: o processo em julgamento fica 'em andamento' (sem fim)",
       ao_vivo.atual is not None and ao_vivo.atual["fim"] is None, ao_vivo.atual and ao_vivo.atual["rotulo"])
term = ao_vivo.terminados()
checar("ao vivo: avisa quando um processo termina (início, fim e decisão)",
       any(x["num"] == "2345" for x in term) and all(x["fim"] is not None for x in term), [x["rotulo"] for x in term])
if real:
    rr3 = m.Relatorias("")
    pars35 = m.paragrafos_txt(os.path.join(RAIZ, "transcricoes", real[0]))
    rr3.analisar(pars35, silencioso=True)
    rr3.encerrar(m.fim_estimado(pars35))
    fal = [x for x in rr3.lista if x["_base"]]
    checar("sessão real: todos os processos falados com início e fim",
           all(x["fim"] is not None and x["fim"] >= x["t"] for x in fal), len(fal))
    checar("sessão real: faixas em ordem e sem sobrepor",
           all(a["fim"] <= b["t"] + 0.01 for a, b in zip(fal, fal[1:])),
           [(a["rotulo"], a["fim"], b["rotulo"], b["t"]) for a, b in zip(fal, fal[1:]) if a["fim"] > b["t"] + 0.01][:3])
    x = {r["rotulo"]: r for r in fal}.get("3254/2025")
    checar("sessão real: 3254/2025 de 00:48:47 a 01:11:26", x and m.hms(x["t"]) == "00:48:47"
           and m.hms(x["fim"]) == "01:11:26", x and (m.hms(x["t"]), m.hms(x["fim"])))

# ---------------------------------------------------------------------------
print("== palavras: aviso quando alguém falar um nome, número ou assunto")
CASOS_PALAVRA = [
    ("licitação", "Abertas as licitações do município.", True),
    ("licitação", "a LICITACAO foi anulada", True),
    ("Adriana Matos", "a advogada Adriana de Matos pediu a palavra", True),
    ("1234/2025", "processo número mil duzentos e trinta e quatro barra dois mil e vinte e cinco", True),
    ("1234/2025", "processo 1.234/2025", True),
    ("1234/2025", "processo 1234 de 2025", True),
    ("1234/2025", "o processo 1234, relator conselheiro", True),
    ("1234/2025", "processo 1234/2024", False),
    ("1234/2025", "processo 11234/2025", False),
    ("processo 1234/2025", "processo nº 1234/2025", True),
    ("licit*", "o licitante vencedor", True),
    ("multa", "aplicação de multas", True),
    ("multa", "muita gente aqui", False),
    ("papel", "os papéis do processo", True),
    ("8.666", "a lei oito mil seiscentos e sessenta e seis", True),
    ("TCE", "o tce do maranhão", True),
    ("Caxias", "município de Caxias do Maranhão", True),
    ("Caxias", "falou caxiense", False),
]
for pal, txt, esperado in CASOS_PALAVRA:
    p = m.interpretar_palavra(pal)
    achou = bool(p and p["rx"].search(m.norm_busca(txt)))
    checar(f'"{pal}" em "{txt[:40]}": {"acha" if esperado else "não acha"}', achou == esperado,
           m.norm_busca(txt))
checar("palavra curta demais não é aceita", m.interpretar_palavra("ab") is None and m.interpretar_palavra("  ") is None)
PARECIDOS = [("Adriana Matos", "Adriana de Mattos pediu", True), ("Joaquim Sousa", "senhor Joaquim Souza", True),
             ("Adriana Matos", "Adriano Mattos", False), ("prefeito", "ficou perfeito", False),
             ("multa", "muita", False), ("contrato", "contrario", False)]
for pal, txt, esperado in PARECIDOS:
    p = m.interpretar_palavra(pal)
    nb = m.norm_busca(txt)
    par = (not p["rx"].search(nb)) and p["parecida"] and m.Palavras("")._parecida(p, nb.split())
    checar(f'"{pal}" ~ "{txt}": {"parecido" if esperado else "não"}', bool(par) == esperado, par)
pd = os.path.join(d, "palavras.json")
pal = m.Palavras(pd)
p1, _ = pal.adicionar("licitação")
pal.adicionar("Adriana Matos")
checar("palavras ficam salvas", [x["texto"] for x in m.Palavras(pd).lista] == ["licitação", "Adriana Matos"])
FALAS = [(10, "Bom dia. Vamos tratar da licitação da merenda."), (40, "A licitação foi questionada."),
         (130, "Com a palavra a advogada Adriana de Mattos."), (200, "Nova licitação em 2026."),
         (210, "[a conexão caiu]")]
evs = pal.analisar(FALAS)
lic = [e for e in evs if e["palavra"] == "licitação"]
checar("acha a palavra em cada parágrafo, com horário e trecho",
       [e["h"] for e in lic] == ["00:00:10", "00:00:40", "00:03:20"] and "merenda" in lic[0]["trecho"],
       [(e["h"], e["trecho"]) for e in lic])
checar("a mesma palavra de novo em menos de 1 minuto entra na lista sem alarde",
       [e["antigo"] for e in lic] == [False, True, False], [e["antigo"] for e in lic])
adr = [e for e in evs if e["palavra"] == "Adriana Matos"]
checar("nome escrito diferente vira aviso de 'parecido'",
       len(adr) == 1 and not adr[0]["exato"] and adr[0]["forca"] == "talvez", adr)
_, antigos = pal.adicionar("merenda")
checar("palavra nova no meio acha o que já foi falado (sem alarde)",
       len(antigos) == 1 and antigos[0]["antigo"] and antigos[0]["h"] == "00:00:10", antigos)
open(pd + ".tmp", "w").write(json.dumps({"palavras": [{"texto": "licitação"}, {"texto": "Adriana Matos"},
                                                      {"texto": "merenda"}, {"texto": "questionada"}]}))
time.sleep(0.05)
os.replace(pd + ".tmp", pd)
os.utime(pd, (time.time() + 5, time.time() + 5))
evs2 = pal.analisar([(300, "Nada de novo.")])
checar("palavra posta pelo 'tce palavra' em outra tela vale na hora (e procura no que já foi falado)",
       any(e["palavra"] == "questionada" and e["h"] == "00:00:40" for e in evs2), evs2)
linhas = "\n".join(m.linhas_palavras(pal))
checar("lista de palavras no fim do TXT", "PALAVRAS PROCURADAS" in linhas and '"licitação": 3 vez(es)' in linhas
       and "[00:00:40]" in linhas and "parecido" in linhas, linhas)
checar("apagar palavra pelo número", pal.remover("4") == 1 and len(m.Palavras(pd).lista) == 3)
args_g = argparse.Namespace(perfil="geral", pauta="auto", relatorias="auto", palavras="auto", dados=d)
checar("perfil geral: sem pauta e sem processos do TCE",
       m.preparar_pauta(args_g, nova=True) is None and m.preparar_relatorias(args_g) is None)
checar("perfil geral: as palavras continuam valendo", m.preparar_palavras(args_g) is not None)
checar("perfil tce continua com processos", m.preparar_relatorias(argparse.Namespace(
    perfil="tce", relatorias="auto", dados=d)) is not None)

print("== palavras no painel")
pal2 = m.Palavras(os.path.join(d, "palavras-painel.json"))
painel = m.Painel("Audiência teste", "", "", "arquivo", "", 18790, None, None, pal2)
url = painel.iniciar()
porta = int(url.rsplit(":", 1)[1].strip("/"))
painel.adicionar([(5, "Aberta a audiência."), (65, "O réu Fulano de Tal está presente.")])
pal2.analisar([(5, "Aberta a audiência."), (65, "O réu Fulano de Tal está presente.")])
j = json.loads(pedir("GET", "/api?desde=0")[1])
checar("sem pauta e sem processos (audiência): o painel sabe o que esconder",
       j.get("tem") == {"pauta": False, "filtros": False, "palavras": True}, j.get("tem"))
st, _ = pedir("POST", "/palavra", "Fulano de Tal".encode())
checar("palavra sem o cabeçalho do painel é recusada", st == 403)
st, corpo = pedir("POST", "/palavra", "ab".encode(), {"X-TCE": "1", "Origin": url.rstrip("/")})
checar("palavra curta demais volta explicação", st == 400 and "curto" in json.loads(corpo).get("erro", ""), corpo)
st, corpo = pedir("POST", "/palavra", "Fulano de Tal".encode(), {"X-TCE": "1", "Origin": url.rstrip("/")})
checar("palavra posta pelo painel acha o que já foi falado", st == 200 and json.loads(corpo).get("achados") == 1, corpo)
j = json.loads(pedir("GET", "/api?desde=0&pv=-1")[1])
pj = (j.get("palavras") or {}).get("lista", [])
checar("o painel recebe as palavras e onde foram faladas",
       len(pj) == 1 and pj[0]["n"] == 1 and pj[0]["ocorrencias"][0]["h"] == "00:01:05", pj)
j2 = json.loads(pedir("GET", f"/api?desde=0&pv={j['palavras']['v']}")[1])
checar("sem mudança, o painel não recebe as palavras de novo", "palavras" not in j2)
evs = pal2.analisar([(130, "Fulano de Tal pediu a palavra.")])
painel.alertar([e for e in evs if not e["antigo"]])
j = json.loads(pedir("GET", "/api?desde=0")[1])
checar("aviso da palavra aparece no painel",
       any(a.get("tipo") == "palavra" and a["h"] == "00:02:10" for a in j["alertas"]), j["alertas"])
st, corpo = pedir("POST", f"/palavra/apagar?id={pj[0]['id'] if pj else ''}", b"", {"X-TCE": "1", "Origin": url.rstrip("/")})
j = json.loads(pedir("GET", "/api?desde=0&pv=-1")[1])
checar("apagar a palavra pelo painel tira a palavra e o aviso",
       st == 200 and not j["palavras"]["lista"] and not any(a.get("tipo") == "palavra" for a in j["alertas"]), corpo)
painel.encerrar(espera=0)

print("== assuntos: trechos em que se falou da mesma coisa (audiência, reunião)")
import random as _rnd
_rnd.seed(7)
temas = [
    ["A licitação da merenda escolar foi feita às pressas.", "O contrato da merenda foi assinado sem pesquisa de preço.",
     "A empresa vencedora da licitação entregou a merenda atrasada.", "Os fiscais do contrato não conferiram a merenda."],
    ["A testemunha viu o acidente na rodovia.", "O caminhão bateu na moto perto do posto da rodovia.",
     "O motorista do caminhão fugiu depois do acidente.", "A ambulância demorou para chegar ao acidente na rodovia."],
    ["O laudo médico mostra a fratura na perna.", "O médico do hospital fez a cirurgia na perna.",
     "A perícia confirmou o laudo do hospital.", "A recuperação da fratura levou seis meses de fisioterapia."]]
comum = ["Então, senhor, como o senhor disse, isso foi assim mesmo.", "Certo, entendi, pode continuar.",
         "A defesa pergunta mais uma coisa."]
aud, t = [], 0.0
for tema in temas:
    for _ in range(18):                     # 18 x 20 s = 6 min de cada assunto
        aud.append((t, _rnd.choice(tema) + " " + _rnd.choice(comum)))
        t += 20
la = m.assuntos(aud)
checar("audiência com 3 assuntos: acha os 3", len(la) == 3, [(a["h"], a["chaves"]) for a in la])
if len(la) == 3:
    checar("cada assunto começa perto de onde mudou de verdade (6 e 12 min, ±40 s)",
           abs(la[1]["t"] - 360) <= 40 and abs(la[2]["t"] - 720) <= 40, [a["h"] for a in la])
    checar("as palavras de cada assunto dizem do que se falou",
           "merenda" in la[0]["chaves"][:3] and ({"rodovia", "acidente"} & set(la[1]["chaves"][:3]))
           and ({"laudo", "fratura", "perna", "hospital"} & set(la[2]["chaves"][:3])), [a["chaves"] for a in la])
    checar("um assunto termina onde começa o seguinte (sem buraco nem sobra)",
           all(abs(x["fim"] - y["t"]) < 0.01 for x, y in zip(la, la[1:])) and la[0]["t"] == 0, la)
    linhas = m.linhas_assuntos(la)
    checar("lista no fim do TXT com início → fim", any(l.startswith("  A2 [00:0") and "→" in l for l in linhas), linhas)
checar("fala curta (menos de 5 min) não é separada", m.assuntos(aud[:12]) == [])
checar("texto vazio ou só marcas não quebra", m.assuntos([]) == [] and m.assuntos([(0, "")] * 30) == []
       and m.assuntos([(k * 20, "[PAUTA: marca]") for k in range(40)]) == [])
mesmo = [(k * 20.0, _rnd.choice(temas[0]) + " " + _rnd.choice(comum)) for k in range(40)]
checar("um assunto só (13 min da mesma coisa) não é picado", len(m.assuntos(mesmo)) <= 1, m.assuntos(mesmo))


class _A:
    pass


aa = _A()
aa.perfil, aa.assuntos = "tce", "auto"
q1 = m.quer_assuntos(aa)
aa.perfil = "geral"
q2 = m.quer_assuntos(aa)
aa.perfil, aa.assuntos = "tce", "sim"
q3 = m.quer_assuntos(aa)
aa.perfil, aa.assuntos = "geral", "nao"
q4 = m.quer_assuntos(aa)
checar("assuntos: automático só no perfil geral; sim/nao mandam", (q1, q2, q3, q4) == (False, True, True, False),
       (q1, q2, q3, q4))
if real:
    pr = m.paragrafos_txt(os.path.join(RAIZ, "transcricoes", real[0]))
    t0 = time.time()
    lr = m.assuntos(pr)
    dt_ass = time.time() - t0
    checar(f"sessão real de ~5 h separada rápido ({dt_ass:.2f} s)", dt_ass < 5)
    inis = [x["t"] for x in rr.lista if x["_base"]]
    cortes = [a["t"] for a in lr[1:]]
    perto = sum(1 for c in cortes if any(abs(c - i) <= 90 for i in inis))
    checar(f"sessão real: os cortes de assunto caem no início de processos ({perto}/{len(cortes)})",
           len(cortes) >= 8 and perto >= 0.7 * len(cortes), [a["h"] for a in lr])
    checar("sessão real: trechos em ordem, sem sobrepor", all(x["fim"] <= y["t"] + 0.01 and x["t"] < x["fim"]
                                                           for x, y in zip(lr, lr[1:])))
    porA = {a["h"]: a["chaves"] for a in lr}
    checar("sessão real: o assunto dos catadores/resíduos aparece",
           any({"resíduos", "catadores", "recicláveis"} & set(c) for c in porA.values()), porA)

pa = m.Painel("Audiência", "", "", "arquivo", "", 18791, None, None, None)
url = pa.iniciar()
porta = int(url.rsplit(":", 1)[1].strip("/"))
j0 = json.loads(pedir("GET", "/api?desde=0")[1])
pa.definir_assuntos(la)
j1 = json.loads(pedir("GET", "/api?desde=0")[1])
checar("painel recebe os assuntos quando ficam prontos", "assuntos" not in j0 and len(j1.get("assuntos", [])) == len(la),
       j1.get("assuntos"))
pa.encerrar(espera=0)

node = shutil.which("node")
if node:
    # o realce da palavra no texto do painel (JavaScript) acha o mesmo que o motor
    fontes = re.search(r"(function semAcento.*?\n)function toast", m.PAINEL_HTML, re.S).group(1)
    fontes += re.search(r"(function baseLetra.*?)\nfunction montaPalRx", m.PAINEL_HTML, re.S).group(1)
    casos_js = [["licitação", "Abertas as Licitações do município.", "Licitações"],
                ["Adriana Matos", "a advogada Adriana de Matos pediu", "Adriana de Matos"],
                ["1234/2025", "Processo 1.234/2025 da Câmara", "1.234/2025"],
                ["licit*", "o licitante", "licitante"], ["multa", "muita gente", ""]]
    teste_js = fontes + "\nconst casos = " + json.dumps(casos_js, ensure_ascii=False) + """;
let ruins = [];
for (const [p, t, esp] of casos) {
  const rx = new RegExp(rxPalavra(p), "gu"); const base = baseLetra(t); const m = rx.exec(base);
  const achou = m ? t.slice(m.index, m.index + m[0].length) : "";
  if (achou !== esp) ruins.push(p + " -> " + achou);
}
console.log(ruins.length ? "RUIM " + ruins.join("; ") : "OK");
"""
    arq = os.path.join(d, "realce.js")
    open(arq, "w", encoding="utf-8").write(teste_js)
    r = subprocess.run([node, arq], capture_output=True, text=True)
    checar("painel sublinha as palavras no texto (sem acento, plural, número com ponto)",
           r.stdout.strip() == "OK", (r.stdout + r.stderr)[-400:])

# ---------------------------------------------------------------------------
print("== vídeo gravado: acha onde começa a fala e mostra o texto enquanto transcreve")
ffmpeg = shutil.which("ffmpeg")
if not ffmpeg:
    print("  (sem ffmpeg: pulei)")
else:
    import types
    g = tempfile.mkdtemp()
    wf = os.path.join(g, "whisper-falso")
    with open(os.path.join(RAIZ, "testes", "whisper-falso"), encoding="utf-8") as _f:
        _cod = _f.read().split("\n", 1)[1]
    with open(wf, "w", encoding="utf-8") as _f:
        _f.write(f"#!{sys.executable}\n{_cod}")
    os.chmod(wf, 0o755)
    modelo = os.path.join(g, "ggml-large-v3-turbo-q5_0.bin")
    open(modelo, "wb").write(b"0")

    def gera(nome, partes):   # partes: [("silencio"|"fala", segundos)]
        cmd, filtro = [ffmpeg, "-nostdin", "-loglevel", "error", "-y"], ""
        for i, (tipo, seg) in enumerate(partes):
            fonte = "anullsrc=r=16000:cl=mono" if tipo == "silencio" else "sine=frequency=300:sample_rate=16000"
            cmd += ["-f", "lavfi", "-t", str(seg), "-i", fonte]
            filtro += f"[{i}:a]"
        saida = os.path.join(g, nome)
        cmd += ["-filter_complex", f"{filtro}concat=n={len(partes)}:v=0:a=1", "-c:a", "aac", saida]
        subprocess.run(cmd, check=True)
        return saida
    sessao_audio = gera("sessao.m4a", [("silencio", 300), ("fala", 120)])
    fala_cedo = gera("cedo.m4a", [("fala", 240)])
    a = types.SimpleNamespace(whisper=wf, modelo=modelo, vad_modelo="", threads=2, idioma="pt", ffmpeg=ffmpeg)
    os.environ["FALSO_VAD"] = "1"
    log = os.path.join(g, "chamadas.log")
    os.environ["FALSO_LOG"] = log

    def trecho_de(arq):
        return lambda i, f: m.FonteFFmpeg(ffmpeg, arq, i, f)
    t0 = time.time()
    ini = m.procurar_inicio_fala(a, trecho_de(sessao_audio), 420.0, g)
    checar("5 min de vinheta/silêncio: começa 1 min antes da primeira fala (00:04:00)", ini == 240.0, ini)
    chamadas = open(log).read().split()
    checar("ouviu só amostras curtas (6 de 20 s), não o vídeo inteiro",
           chamadas.count("amostra.wav") == 6 and all(float(x) <= 20.5 for x in chamadas[1::2]), chamadas)
    checar("e foi rápido", time.time() - t0 < 30, round(time.time() - t0, 1))
    checar("fala logo no começo: não pula nada", m.procurar_inicio_fala(a, trecho_de(fala_cedo), 240.0, g) == 0.0)
    checar("vídeo curto (menos de 3 min): nem procura", m.procurar_inicio_fala(a, trecho_de(fala_cedo), 150.0, g) == 0.0)
    a_ruim = types.SimpleNamespace(**{**vars(a), "whisper": os.path.join(g, "nao-existe")})
    checar("erro na busca: transcreve desde o começo (nunca perde fala)",
           m.procurar_inicio_fala(a_ruim, trecho_de(sessao_audio), 420.0, g) == 0.0)
    pequeno = os.path.join(g, "ggml-small-q8_0.bin")
    with open(pequeno, "wb") as f:
        f.truncate(11_000_000)
    checar("as amostras usam o modelo pequeno (o da live), se ele estiver baixado", m.modelo_rapido(a) == pequeno)
    os.remove(pequeno)
    checar("sem o modelo pequeno, usa o próprio modelo", m.modelo_rapido(a) == modelo)

    # prévia: o que o whisper imprime enquanto trabalha chega antes do fim
    w = m.Whisper(wf, modelo, None, 2, "pt")
    wav = os.path.join(g, "bloco.wav")
    f = m.FonteFFmpeg(ffmpeg, fala_cedo, 0, 60)
    m.gravar_wav(wav, f.ler(60 * m.TAXA * 2))
    f.fechar()
    vistos = []
    segs = w.transcrever(wav, "", 60.0, lambda t, tx: vistos.append((t, tx)))
    checar("prévia: cada trecho aparece na hora, com o tempo certo",
           len(vistos) == len(segs) == 10 and [round(t) for t, _ in vistos] == [round(x[0]) for x in segs],
           (vistos[:2], segs[:2]))
    vistos = []
    t0 = time.time()
    try:
        w._rodar([sys.executable, "-c", "import time; print('[00:00:02.500 --> 00:00:04.000]  oi', flush=True); "
                  "time.sleep(30)"], 1.5, lambda t, tx: vistos.append((t, tx)))
        estourou = False
    except subprocess.TimeoutExpired:
        estourou = True
    checar("whisper travado: desiste no prazo (e o que saiu antes já apareceu)",
           estourou and time.time() - t0 < 8 and vistos == [(2.5, "oi")], (estourou, vistos))

    # o laço de transcrição: blocos curtos no começo e a prévia no painel antes do texto final
    class Espiao:
        url = ""

        def __init__(self):
            self.ordem = []

        def atualizar(self, **kw):
            if kw.get("previa"):
                self.ordem.append("previa")
            if kw.get("etapa"):
                self.ordem.append("etapa")

        def adicionar(self, pars):
            self.ordem.append("texto")

        def alertar(self, *x, **k):
            pass
    esp = Espiao()
    open(log, "w").close()
    txt = os.path.join(g, "laco.txt")
    esc = m.Escritor(txt, ["CAB"], None)
    m.transcrever(m.FonteFFmpeg(ffmpeg, fala_cedo, 0), w, esc, m.Estado(None), sessao=g, total=240.0,
                  bloco=300.0, painel=esp, previa=True, mostrar_texto=False)
    esc.fechar()
    durs = [float(x) for x in open(log).read().split()[1::2]]
    checar("primeiros blocos curtos (30 s, 1 min, 2 min) para o texto aparecer logo",
           len(durs) >= 3 and 21 <= durs[0] <= 35 and 42 <= durs[1] <= 70 and 84 <= durs[2] <= 139, durs)
    checar("no painel, a prévia chega antes do texto final de cada trecho",
           "previa" in esp.ordem and esp.ordem.index("previa") < esp.ordem.index("texto")
           and esp.ordem[0] == "etapa", esp.ordem[:6])
    texto = open(txt, encoding="utf-8").read()
    n_seg = texto.count("Senhor presidente")
    checar("e o TXT sai completo (240 s em 6 s por trecho: uns 40 trechos, sem buraco)", 39 <= n_seg <= 43, n_seg)

    # de ponta a ponta: tce arquivo com vinheta no começo
    def roda(*extra):
        dados = tempfile.mkdtemp()
        r = subprocess.run([sys.executable, MOTOR, "arquivo", sessao_audio, "--whisper", wf, "--modelo", modelo,
                            "--dados", dados, "--pasta-saida", os.path.join(dados, "saida"), "--painel", "nao",
                            "--titulo", "Sessão com vinheta", *extra],
                           capture_output=True, text=True, timeout=300,
                           env={**os.environ, "TCE_NOTIFICAR": "0", "TCE_SEM_ATUALIZAR": "1"})
        saida = glob.glob(os.path.join(dados, "saida", "*.txt"))
        return r, (open(saida[0], encoding="utf-8").read() if saida else "")
    import glob
    r, texto = roda()
    tempos = re.findall(r"^\[(\d\d:\d\d:\d\d)\] Senhor", texto, re.M)
    checar("tce arquivo: anota no TXT o trecho pulado", "[sem fala até 00:04:00 (vinheta" in texto, texto[:600])
    checar("e o texto começa onde a fala começa (~00:05:00)", tempos[:1] and "00:04:50" <= tempos[0] <= "00:05:00", tempos[:3])
    checar("e o Termux mostra a busca e o texto enquanto transcreve",
           "Procurando onde começa a fala" in r.stderr + r.stdout
           and re.search(r"\[00:0[45]:\d\d\] Senhor", r.stderr + r.stdout) and r.returncode == 0,
           (r.stdout + r.stderr)[-800:])
    r, texto = roda("--do-inicio")
    checar("--do-inicio: transcreve desde o começo, sem procurar",
           r.returncode == 0 and "[sem fala" not in texto and "Procurando" not in r.stderr + r.stdout, texto[:400])
    os.environ.pop("FALSO_VAD", None)
    os.environ.pop("FALSO_LOG", None)

# o JavaScript do painel não tem erro de sintaxe
script = re.search(r"<script>(.*?)</script>", m.PAINEL_HTML, re.S)
node = shutil.which("node")
if script and node:
    arq = os.path.join(d, "painel.js")
    open(arq, "w", encoding="utf-8").write(script.group(1))
    r = subprocess.run([node, "--check", arq], capture_output=True, text=True)
    checar("JavaScript do painel sem erro de sintaxe", r.returncode == 0, r.stderr[-400:])
else:
    print("  (node não instalado: pulei a checagem do JavaScript)")

print()
if falhas:
    print(f"FALHAS: {falhas}")
    sys.exit(1)
print("TODOS OS TESTES RÁPIDOS PASSARAM")
