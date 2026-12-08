#!/usr/bin/env python3
"""Testes rápidos do motor, sem YouTube e sem whisper de verdade (rodam em segundos).

Uso: python3 testes/unidade.py [tce/motor.py]
Cobre: detector de processos da pauta, classificação dos erros do YouTube, troca de
"jeitos" de acesso (yt-dlp falso), situação da live barrada, e o painel no navegador.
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
FALSO = os.path.join(RAIZ, "testes", "yt-dlp-falso")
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
# texto colado com FIM e pauta vazia
checar("texto sem processo não vira pauta", m.Pauta(os.path.join(d, "p4.json")).definir("bom dia, sem pauta") == 0)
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
]
for texto, tipo in casos_erro:
    checar(f"{tipo:<10} <- {texto[18:70]}", m.tipo_erro_yt(texto) == tipo, m.tipo_erro_yt(texto))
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
print("== painel no navegador")
pp = m.Pauta(os.path.join(d, "painel.json"))
painel = m.Painel("Sessão teste", "https://www.youtube.com/watch?v=falso123", "falso123", "aovivo", "", 18765, pp)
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
painel.encerrar(espera=0)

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
