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
