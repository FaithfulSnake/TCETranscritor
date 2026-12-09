#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Taqui (o antigo TCE Transcritor) - comando `tce` / `taqui` para Windows (sem precisar de administrador).

Tudo fica em %LOCALAPPDATA%\\TCETranscritor: Python portátil, yt-dlp, deno, ffmpeg,
whisper.cpp e os modelos. Os TXT vão para Downloads\\TCE-Transcricoes.

    tce               menu
    tce ajuda         todos os comandos
"""
from __future__ import annotations

import getpass
import os
import signal
import subprocess
import sys
import time
import urllib.request

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)        # o Python portátil não põe a pasta do script no caminho
import motor  # noqa: E402

BASE = os.environ.get("TCE_BASE") or os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "TCETranscritor")
BIN = os.path.join(BASE, "bin")
MODELOS = os.path.join(BASE, "modelos")
DADOS = os.path.join(BASE, "dados")
CONFIG = os.path.join(BASE, "config.ini")
TOKEN = os.path.join(BASE, "token.txt")
COOKIES = os.path.join(BASE, "cookies.txt")
HF = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main"
HF_VAD = "https://huggingface.co/ggml-org/whisper-vad/resolve/main"
VAD_ARQ = "ggml-silero-v6.2.0.bin"
INSTALADOR = "https://raw.githubusercontent.com/FaithfulSnake/TCETranscritor/HEAD/instalar.ps1"

ARQ_MODELO = {
    "tiny": "ggml-tiny-q8_0.bin", "base": "ggml-base-q8_0.bin", "small": "ggml-small-q8_0.bin",
    "medium": "ggml-medium-q5_0.bin", "turbo": "ggml-large-v3-turbo-q5_0.bin",
    "turbo-q8": "ggml-large-v3-turbo-q8_0.bin", "large": "ggml-large-v3-q5_0.bin",
}

PADRAO = {
    "PASTA_SAIDA": os.path.join(os.path.expanduser("~"), "Downloads", "TCE-Transcricoes"),
    "MODELO_AOVIVO": "small",
    "MODELO_FIEL": "turbo",
    "THREADS": "",
    "FIEL_DEPOIS_DA_LIVE": "perguntar",
    "GUARDAR_AUDIO": "1",
    "PROMPT": "",
    "REPO": "FaithfulSnake/TCETranscritor",
    "MODELO_NUVEM": "turbo",
    "PARTES_NUVEM": "16",
    "PAINEL": "auto",          # auto (sempre) | sim | nao: painel no navegador
    "ABRIR_PAINEL": "1",
    "PERFIL": "tce",           # tce (pauta, processos, filtros) | geral (audiência, reunião, aula...)
    "ASSUNTOS": "auto",        # separa os assuntos (início → fim): auto (só no perfil geral) | sim | nao
}


def ler_config() -> dict:
    cfg = dict(PADRAO)
    try:
        with open(CONFIG, encoding="utf-8-sig") as f:   # o PowerShell 5.1 grava com BOM
            for linha in f:
                linha = linha.strip()
                if linha and not linha.startswith("#") and "=" in linha:
                    k, v = linha.split("=", 1)
                    cfg[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    if not cfg["THREADS"]:
        n = os.cpu_count() or 4
        cfg["THREADS"] = str(max(2, min(8, n // 2 if n >= 8 else n)))
    return cfg


CFG = ler_config()


def negrito(t: str) -> None:
    print(f"\033[1m{t}\033[0m", flush=True)


def titulo(t: str) -> None:
    print()
    negrito(f"== {t} ==")


def exe(nome: str) -> str:
    caminho = os.path.join(BIN, nome + ".exe")
    return caminho if os.path.exists(caminho) else nome


def preparar_ambiente() -> None:
    os.environ["PATH"] = BIN + os.pathsep + os.environ.get("PATH", "")
    os.environ.update({
        "TCE_DADOS": DADOS, "TCE_WHISPER": os.path.join(BASE, "whisper", "whisper-cli.exe"),
        "TCE_VAD": os.path.join(MODELOS, VAD_ARQ), "TCE_THREADS": CFG["THREADS"],
        "TCE_SAIDA": CFG["PASTA_SAIDA"], "TCE_GUARDAR_AUDIO": CFG["GUARDAR_AUDIO"],
        "TCE_YTDLP": exe("yt-dlp"), "TCE_FFMPEG": exe("ffmpeg"), "TCE_FFPROBE": exe("ffprobe"),
        "TCE_REPO": CFG["REPO"], "TCE_TOKEN": TOKEN, "TCE_MODELO_NUVEM": CFG["MODELO_NUVEM"],
        "TCE_PARTES_NUVEM": CFG["PARTES_NUVEM"], "TCE_COOKIES": COOKIES,
        "TCE_PAINEL": os.environ.get("TCE_PAINEL", CFG["PAINEL"]),
        "TCE_ABRIR_PAINEL": os.environ.get("TCE_ABRIR_PAINEL", CFG["ABRIR_PAINEL"]),
        "TCE_PERFIL": os.environ.get("TCE_PERFIL", CFG["PERFIL"]),
        "TCE_ASSUNTOS": os.environ.get("TCE_ASSUNTOS", CFG["ASSUNTOS"]),
    })
    if CFG["PROMPT"]:
        os.environ["TCE_PROMPT"] = CFG["PROMPT"]


def baixar(url: str, destino: str) -> None:
    """Baixa com retomada (se a internet cair, continua de onde parou)."""
    if os.path.exists(destino) and os.path.getsize(destino) > 0:
        return
    os.makedirs(os.path.dirname(destino), exist_ok=True)
    parcial = destino + ".part"
    print(f"Baixando {os.path.basename(destino)}...")
    for tentativa in range(1, 6):
        try:
            feito = os.path.getsize(parcial) if os.path.exists(parcial) else 0
            pedido = urllib.request.Request(url, headers={"User-Agent": "TCE-Transcritor",
                                                          **({"Range": f"bytes={feito}-"} if feito else {})})
            with urllib.request.urlopen(pedido, timeout=60) as r:
                if feito and r.status != 206:
                    feito = 0
                total = feito + int(r.headers.get("Content-Length") or 0)
                with open(parcial, "ab" if feito else "wb") as f:
                    ultimo = 0.0
                    while True:
                        bloco = r.read(1 << 20)
                        if not bloco:
                            break
                        f.write(bloco)
                        feito += len(bloco)
                        if time.time() - ultimo > 1:
                            ultimo = time.time()
                            pct = f"{100 * feito / total:5.1f}%" if total else ""
                            print(f"\r   {feito / 1e6:7.1f} MB {pct}", end="", flush=True)
            print()
            os.replace(parcial, destino)
            return
        except OSError as e:
            print(f"\n   falhou ({e}); tentando de novo ({tentativa}/5)...")
            time.sleep(3 * tentativa)
    raise SystemExit(f"Não consegui baixar {url}")


def garantir_modelo(nome: str) -> str:
    arq = ARQ_MODELO.get(nome, nome)
    destino = os.path.join(MODELOS, arq)
    baixar(f"{HF}/{arq}", destino)
    try:
        baixar(f"{HF_VAD}/{VAD_ARQ}", os.path.join(MODELOS, VAD_ARQ))
    except SystemExit:
        print("(sem o detector de voz: segue assim mesmo)")
    return destino


def motor_rodar(args: list[str]) -> int:
    try:
        rc = motor.principal(args)
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if not isinstance(e.code, int) and e.code:
            print(e.code)
    except KeyboardInterrupt:
        print("\n>> Interrompido.")
        rc = 130
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    return rc or 0


def ler_link() -> str:
    print("Copie o link do YouTube e cole aqui (botão direito do mouse ou Ctrl+V).")
    try:
        return input("Link: ").strip().strip('"')
    except EOFError:
        return ""


def comum(nome_modelo: str) -> list[str]:
    return ["--modelo", garantir_modelo(nome_modelo), "--nome-modelo", nome_modelo]


# ---------------------------------------------------------------------------

def cmd_aovivo(args):
    link = args[0] if args else ler_link()
    if not link:
        return 1
    titulo(f"AO VIVO - modelo {CFG['MODELO_AOVIVO']}")
    rc = motor_rodar(["aovivo", link] + comum(CFG["MODELO_AOVIVO"]) + args[1:])
    if rc == 3:
        if input("Fazer a transcrição integral (vídeo gravado) agora? [S/n] ").strip().lower() != "n":
            return cmd_gravada([link])
        return 0
    ultima = os.path.join(DADOS, "ultima_live")
    if rc != 0 or not os.path.exists(ultima):
        return rc
    with open(ultima, encoding="utf-8") as f:
        sessao = f.read().strip()
    escolha = CFG["FIEL_DEPOIS_DA_LIVE"]
    if escolha == "perguntar":
        print()
        negrito("A live acabou. O rascunho AO VIVO está salvo.")
        print("Fazer agora a versão FIEL (modelo grande, transcrição integral)?")
        print("  1) Neste computador")
        print("  2) Na nuvem do GitHub (precisa ter rodado 'tce nuvem-configurar')")
        print("  0) Agora não (depois: 'tce fiel')")
        try:
            escolha = input("Escolha [1]: ").strip() or "1"
        except EOFError:
            escolha = "0"
    if escolha in ("1", "celular", "pc"):
        return cmd_fiel([sessao])
    if escolha in ("2", "nuvem"):
        return cmd_nuvem([sessao])
    print("Ok. Quando quiser: tce fiel")
    return 0


def cmd_gravada(args):
    link = args[0] if args else ler_link()
    if not link:
        return 1
    titulo(f"VÍDEO GRAVADO - versão fiel (modelo {CFG['MODELO_FIEL']})")
    rc = motor_rodar(["gravada", link] + comum(CFG["MODELO_FIEL"]) + args[1:])
    if rc == 3 and input("Ela está ao vivo. Transcrever AO VIVO agora? [S/n] ").strip().lower() != "n":
        return cmd_aovivo([link])
    return rc


def cmd_rapida(args):
    link = args[0] if args else ler_link()
    titulo(f"VÍDEO GRAVADO - versão rápida (modelo {CFG['MODELO_AOVIVO']})")
    return motor_rodar(["gravada", link] + comum(CFG["MODELO_AOVIVO"]) +
                       ["--sufixo", "RÁPIDA", "--tipo", "VÍDEO GRAVADO (versão rápida)"] + args[1:])


MIDIA = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".wmv", ".3gp", ".m4a", ".mp3", ".opus",
         ".ogg", ".wav", ".aac", ".amr", ".flac", ".wma")


def escolher_arquivo() -> str:
    casa = os.path.expanduser("~")
    pastas = [os.path.join(casa, p) for p in ("Downloads", "Videos", "Music", "Desktop", "Documents")]
    achados = []
    for pasta in pastas:
        base_prof = pasta.rstrip(os.sep).count(os.sep)
        for raiz, dirs, arqs in os.walk(pasta):
            if raiz.count(os.sep) - base_prof >= 3:
                dirs[:] = []
            for a in arqs:
                if a.lower().endswith(MIDIA):
                    c = os.path.join(raiz, a)
                    try:
                        st = os.stat(c)
                    except OSError:
                        continue
                    if st.st_size > 100_000:
                        achados.append((st.st_mtime, st.st_size, c))
    achados.sort(reverse=True)
    achados = achados[:15]
    if achados:
        print("Vídeos e áudios mais recentes deste computador:")
        for i, (_, tam, c) in enumerate(achados, 1):
            print(f"  {i:2d}) {os.path.basename(c)}  ({tam / 1e6:.0f} MB)")
        op = input("Número do arquivo (Enter para colar o caminho): ").strip()
        if op.isdigit() and 1 <= int(op) <= len(achados):
            return achados[int(op) - 1][2]
    print("Dica: no Explorer, segure Shift, clique com o botão direito no arquivo > 'Copiar como caminho'.")
    return input("Caminho do arquivo: ").strip().strip('"')


def cmd_arquivo(args):
    arq = args[0] if args else escolher_arquivo()
    arq = os.path.expanduser(arq.strip('"'))
    if not os.path.isfile(arq):
        print(f"Arquivo não encontrado: {arq}")
        return 1
    titulo(f"ARQUIVO - modelo {CFG['MODELO_FIEL']}")
    return motor_rodar(["arquivo", arq] + comum(CFG["MODELO_FIEL"]) + args[1:])


def cmd_fiel(args):
    titulo(f"VERSÃO FIEL da live gravada (modelo {CFG['MODELO_FIEL']})")
    return motor_rodar(["fiel"] + args[:1] + comum(CFG["MODELO_FIEL"]) + args[1:])


def cmd_legenda(args):
    link = args[0] if args else ler_link()
    if link and "youtu" not in link:
        print("A legenda pronta só existe para vídeos do YouTube. Fazendo a transcrição RÁPIDA.")
        return cmd_rapida([link] + args[1:])
    titulo("LEGENDA DO YOUTUBE")
    return motor_rodar(["legenda", link] + args[1:])


def cmd_nuvem(args):
    if not os.path.exists(TOKEN):
        print("Primeiro configure o acesso ao GitHub (uma vez só): tce nuvem-configurar")
        return 1
    alvo = args[0] if args else ""
    if alvo in ("fiel", "live"):
        ultima = os.path.join(DADOS, "ultima_live")
        alvo = open(ultima, encoding="utf-8").read().strip() if os.path.exists(ultima) else ""
    if not alvo:
        alvo = ler_link()
    titulo(f"NUVEM - transcrição integral no GitHub Actions (modelo {CFG['MODELO_NUVEM']})")
    return motor_rodar(["nuvem", alvo, "--token-arquivo", TOKEN] + args[1:])


def cmd_nuvem_baixar(args):
    return motor_rodar(["nuvem-baixar"] + args[:1] + ["--token-arquivo", TOKEN])


def cmd_nuvem_configurar(args):
    titulo("Configurar a transcrição na nuvem (GitHub Actions, grátis)")
    print(f"""Crie uma chave de acesso (token) no navegador:
 1. Abra: https://github.com/settings/personal-access-tokens/new
 2. Token name: TCE Transcritor     Expiration: 1 year (ou o máximo)
 3. Repository access: "Only select repositories" > {CFG['REPO']}
 4. Permissions > Repository permissions:  Actions: Read and write   Contents: Read and write
 5. Generate token > copie o código (começa com github_pat_)
""")
    token = getpass.getpass("Cole o token aqui (não aparece na tela) e tecle Enter: ").strip()
    if not token:
        print("Nenhum token colado.")
        return 1
    os.makedirs(BASE, exist_ok=True)
    with open(TOKEN, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    print("Testando...")
    rc = motor_rodar(["nuvem-testar", "--token-arquivo", TOKEN])
    if rc == 0:
        negrito("Pronto! Agora use: tce nuvem LINK")
    return rc


def cmd_velocidade(args):
    amostra = os.path.join(BASE, "amostras", "jfk.wav")
    modelos = [f"{n}={os.path.join(MODELOS, a)}" for n, a in ARQ_MODELO.items()
               if os.path.exists(os.path.join(MODELOS, a))]
    if not modelos or not os.path.exists(amostra):
        print("Falta a amostra ou algum modelo. Rode: tce atualizar")
        return 1
    titulo("Velocidade neste computador")
    rc = motor_rodar(["velocidade", "--amostra", amostra] + modelos)
    print(f"\nAo vivo usa: {CFG['MODELO_AOVIVO']}    Versão fiel usa: {CFG['MODELO_FIEL']}")
    print(f"Para trocar, edite {CONFIG}")
    return rc


def cmd_modelos(args):
    if len(args) >= 2 and args[0] == "baixar":
        garantir_modelo(args[1])
        negrito(f"Modelo {args[1]} pronto.")
        return 0
    titulo("Modelos")
    for nome, arq in ARQ_MODELO.items():
        c = os.path.join(MODELOS, arq)
        print(f"  [{'baixado' if os.path.exists(c) else '  --   '}] {nome}")
    print("\n  small: AO VIVO · turbo: versão FIEL (recomendado) · large: o mais preciso, lento")
    print("Baixar: tce modelos baixar NOME")
    return 0


def cmd_diagnostico(args):
    titulo("Diagnóstico")
    for nome in ("yt-dlp", "deno", "ffmpeg"):
        try:
            v = subprocess.run([exe(nome), "--version" if nome != "ffmpeg" else "-version"],
                               capture_output=True, text=True, timeout=60).stdout.splitlines()[0]
        except Exception:
            v = "NÃO ENCONTRADO (rode: tce atualizar)"
        print(f"{nome:8s} {v}")
    w = os.environ["TCE_WHISPER"]
    print(f"whisper  {w if os.path.exists(w) else 'NÃO ENCONTRADO (rode: tce atualizar)'}")
    print(f"modelos  {', '.join(sorted(os.listdir(MODELOS))) if os.path.isdir(MODELOS) else '-'}")
    print(f"TXT em   {CFG['PASTA_SAIDA']}")
    print(f"conta    {'cookies do YouTube instalados' if os.path.exists(COOKIES) else 'sem cookies (opcional: tce cookies)'}")
    print("\nTestando o acesso ao YouTube (cada jeito, até um funcionar)...")
    return motor_rodar(["youtube-teste", "--rapido"])


def cmd_pauta(args):
    if args and args[0] in ("mostrar", "ver", "lista"):
        return motor_rodar(["pauta", "--mostrar"])
    if args and args[0] in ("apagar", "limpar"):
        return motor_rodar(["pauta", "--limpar"])
    if args and args[0] in ("ajuda", "help"):
        print("""PAUTA - aviso quando um processo da sessão for citado na live
  tce pauta ARQUIVO   salva a pauta (.docx, .pdf ou .txt do informativo de pauta)
  tce pauta           escolhe um documento recente de Downloads, ou cola o texto
  tce pauta mostrar   mostra a pauta salva (e onde cada processo foi citado)
  tce pauta apagar    apaga a pauta
Também dá para colar a pauta no painel (botão Pauta) durante a live.""")
        return 0
    if args:
        return motor_rodar(["pauta", os.path.expanduser(args[0].strip('"'))])
    titulo("PAUTA da sessão")
    pasta = os.path.join(os.path.expanduser("~"), "Downloads")
    docs = []
    if os.path.isdir(pasta):
        for nome in os.listdir(pasta):
            c = os.path.join(pasta, nome)
            baixo = nome.lower()
            if baixo.endswith((".docx", ".pdf", ".txt")) and "cookie" not in baixo and os.path.isfile(c):
                docs.append((os.path.getmtime(c), c))
    docs = [c for _, c in sorted(docs, reverse=True)[:8]]
    if docs:
        print("Documentos mais recentes de Downloads:")
        for i, c in enumerate(docs, 1):
            print(f"  {i}) {os.path.basename(c)}")
    print("  C) Colar o texto da pauta aqui")
    print("  0) Cancelar")
    op = input("Escolha: ").strip().lower()
    if op == "c":
        return motor_rodar(["pauta"])
    if op.isdigit() and 1 <= int(op) <= len(docs):
        return motor_rodar(["pauta", docs[int(op) - 1]])
    print("Cancelado.")
    return 0


def cmd_filtro(args):
    if args and args[0] in ("mostrar", "ver", "lista"):
        return motor_rodar(["filtro"])
    if args and args[0] in ("apagar", "limpar", "remover", "tirar"):
        return motor_rodar(["filtro", "--apagar", args[1] if len(args) > 1 else "tudo"])
    if args and args[0] in ("ajuda", "help"):
        print("""FILTROS - aviso quando um processo relatado se encaixar no que você pedir
  tce filtro "contas de governo desaprovadas"   salva um filtro (escreva do seu jeito)
  tce filtro                                    mostra os filtros e pede um novo
  tce filtro apagar 2                           apaga o filtro 2 (ou: tce filtro apagar tudo)
  tce relatorias [TXT]                          processos relatados e votos de um TXT pronto
Exemplos: "contas de gestão da câmara regulares ou irregulares",
"representações procedentes com multa", "recursos não providos".
Durante a live o TCE separa cada processo relatado e o voto do relator; quando um
se encaixar: aviso no painel (botão Filtros) e, no fim do TXT, a lista do que bateu.""")
        return 0
    if args:
        return motor_rodar(["filtro"] + args)
    titulo("FILTROS")
    motor_rodar(["filtro"])
    try:
        texto = input("Filtro novo (Enter para sair): ").strip()
    except EOFError:
        texto = ""
    if texto:
        return motor_rodar(["filtro", texto])
    return 0


def cmd_palavra(args):
    if args and args[0] in ("mostrar", "ver", "lista"):
        return motor_rodar(["palavra"])
    if args and args[0] in ("apagar", "limpar", "remover", "tirar"):
        return motor_rodar(["palavra", "--apagar", args[1] if len(args) > 1 else "tudo"])
    if args and args[0] in ("ajuda", "help"):
        print("""PALAVRAS - aviso quando alguém falar um nome, número ou assunto (qualquer vídeo ou áudio)
  tce palavra "licitação"        salva uma palavra (pode pôr várias de uma vez)
  tce palavra "Fulano de Tal"    nome (escrito um pouco diferente aparece como parecido)
  tce palavra "1234/2025"        número (vale falado por extenso)
  tce palavra "licit*"           tudo que começa com "licit"
  tce palavra apagar 2           apaga a palavra 2 (ou: tce palavra apagar tudo)
  tce analisar [TXT]             procura as palavras (e os processos) num TXT pronto
Acento, maiúscula e plural não fazem diferença. Quando alguém falar: aviso no painel
(botão Filtros) com o trecho e o horário e, no fim do TXT, a lista de onde apareceu.""")
        return 0
    if args:
        return motor_rodar(["palavra"] + args)
    titulo("PALAVRAS")
    motor_rodar(["palavra"])
    try:
        texto = input("Palavra nova (nome, número ou assunto; Enter para sair): ").strip()
    except EOFError:
        texto = ""
    if texto:
        return motor_rodar(["palavra", texto])
    return 0


def cmd_perfil(args):
    novo = args[0].lower() if args else ""
    atual = os.environ.get("TCE_PERFIL", "tce")
    if not novo:
        print(f"Perfil atual: {atual}")
        print("  tce   - sessões do TCE: pauta, processos relatados (início, fim e decisão) e filtros")
        print("  geral - qualquer vídeo ou áudio (audiência, reunião, aula): o texto, as palavras e os assuntos")
        try:
            novo = input("Trocar para [tce/geral, Enter mantém]: ").strip().lower()
        except EOFError:
            novo = ""
        if not novo:
            return 0
    if novo in ("geral", "outro", "outros", "g"):
        novo = "geral"
    elif novo != "tce":
        print(f"Perfil desconhecido: {novo} (use: tce perfil tce  ou  tce perfil geral)")
        return 1
    linhas = []
    try:
        with open(CONFIG, encoding="utf-8-sig") as f:
            linhas = [l.rstrip("\n") for l in f if not l.strip().startswith("PERFIL=")]
    except OSError:
        pass
    linhas.append(f"PERFIL={novo}")
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    with open(CONFIG, "w", encoding="utf-8") as f:
        f.write("\n".join(linhas) + "\n")
    CFG["PERFIL"] = novo
    os.environ["TCE_PERFIL"] = novo
    negrito(f"Perfil: {novo}")
    return 0


def cmd_relatorias(args):
    if args and not args[0].startswith("-"):
        arq = os.path.expanduser(args[0].strip('"'))
        if not os.path.isfile(arq):
            print(f"Arquivo não encontrado: {arq}")
            return 1
        return motor_rodar(["relatorias", arq] + args[1:])
    return motor_rodar(["relatorias"] + args)


def cmd_painel(args):
    url = "http://127.0.0.1:8765/"
    try:
        with open(os.path.join(DADOS, "painel_url"), encoding="utf-8") as f:
            url = f.read().strip() or url
    except OSError:
        pass
    print(f"Painel: {url}\n(funciona enquanto uma transcrição estiver rodando)")
    motor.abrir_navegador(url)
    return 0


def cmd_cookies(args):
    if args and args[0] in ("apagar", "remover"):
        return motor_rodar(["cookies", "--apagar", "--destino", COOKIES])
    if args and args[0] not in ("ajuda", "help", "como"):
        rc = motor_rodar(["cookies", args[0].strip('"'), "--destino", COOKIES])
        return rc or motor_rodar(["youtube-teste", "--jeito", "cookies"])
    print("""CONTA DO YOUTUBE (cookies) - resolve de vez "confirme que não é um robô" e "confirme sua idade"

Só precisa fazer uma vez (e de novo se um dia o erro voltar):
  1) No Chrome/Edge/Firefox, instale a extensão "Get cookies.txt LOCALLY".
  2) Permita a extensão na janela anônima/InPrivate (detalhes da extensão).
  3) Abra uma janela ANÔNIMA, entre em youtube.com e faça login com uma conta
     maior de 18 anos (de preferência uma conta secundária, só para isto).
  4) Clique na extensão > Export (formato Netscape). O arquivo vai para Downloads.
  5) FECHE a janela anônima (assim o YouTube não troca os cookies) e rode: tce cookies

O TCE guarda só os cookies do YouTube e oferece apagar o arquivo exportado.
Para tirar: tce cookies apagar""")
    try:
        r = input("\nJá exportou o cookies.txt? Instalar agora? [S/n] ").strip().lower()
    except EOFError:
        return 0
    if r in ("n", "nao", "não"):
        return 0
    rc = motor_rodar(["cookies", "--destino", COOKIES])
    return rc or motor_rodar(["youtube-teste", "--jeito", "cookies"])


def cmd_atualizar(args):
    titulo("Atualizando")
    return subprocess.call(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                            f"[Net.ServicePointManager]::SecurityProtocol=3072; irm {INSTALADOR} | iex"])


def cmd_pasta(args):
    os.makedirs(CFG["PASTA_SAIDA"], exist_ok=True)
    print(CFG["PASTA_SAIDA"])
    try:
        os.startfile(CFG["PASTA_SAIDA"])  # abre no Explorer
    except Exception:
        pass
    return 0


def cmd_ajuda(args):
    print(f"""Taqui - transcrição de lives, vídeos e áudios (grátis, roda no seu computador)
Perfil: {os.environ.get('TCE_PERFIL', 'tce')}   (o comando taqui faz o mesmo que o tce)

  tce                     menu
  tce aovivo LINK         live em tempo real (texto aparece na hora)
  tce gravada LINK        vídeo gravado: transcrição integral fiel (modelo {CFG['MODELO_FIEL']})
  tce rapida LINK         vídeo gravado com o modelo rápido ({CFG['MODELO_AOVIVO']})
  tce legenda LINK        legenda do próprio YouTube em TXT (segundos)
  tce arquivo [CAMINHO]   vídeo/áudio que já está no computador (sem caminho: mostra a lista)
  tce fiel                refaz a última live gravada com o modelo grande
  tce nuvem LINK          transcrição integral no GitHub Actions
  tce nuvem-configurar    liga a nuvem (uma vez só)
  tce nuvem-baixar        baixa o TXT mais recente que a nuvem terminou
  tce pauta [ARQUIVO]     salva a pauta: aviso quando cada processo for citado na live
  tce filtro "TEXTO"      aviso quando um processo relatado se encaixar (ex.: "contas de governo desaprovadas")
  tce relatorias [TXT]    processos relatados (início, fim, decisão) de um TXT pronto
  tce palavra "TEXTO"     aviso quando alguém falar um nome, número ou assunto (qualquer vídeo)
  tce analisar [TXT]      procura as palavras, os processos e os assuntos num TXT pronto (abre o painel)
  tce perfil [tce|geral]  tce: sessões do TCE · geral: audiência, reunião, aula, qualquer áudio
  tce painel              abre de novo o texto ao vivo no navegador
  tce cookies             usa a sua conta do YouTube (resolve robô/idade de vez)
  tce velocidade          mede a velocidade dos modelos neste computador
  tce modelos [baixar N]  lista/baixa modelos (base, small, turbo, large)
  tce diagnostico         confere yt-dlp, YouTube, whisper e modelos
  tce atualizar           atualiza tudo
  tce pasta               abre a pasta dos TXT

Os TXT ficam em: {CFG['PASTA_SAIDA']}
Configuração:    {CONFIG}
Ctrl+C para parar (dá para continuar depois rodando o mesmo comando).""")
    return 0


def cmd_menu(args):
    opcoes = [("AO VIVO   - transcrever uma live agora", cmd_aovivo),
              ("GRAVADA   - transcrição integral de um vídeo (fiel)", cmd_gravada),
              ("RÁPIDA    - transcrição integral com o modelo rápido", cmd_rapida),
              ("ARQUIVO   - vídeo/áudio que está no computador", cmd_arquivo),
              ("PROCESSOS - legenda do YouTube (~1 min) + processos e votos no painel", cmd_legenda),
              ("NUVEM     - transcrição integral no GitHub", cmd_nuvem),
              ("FIEL      - refazer a última live gravada", cmd_fiel),
              ("PAUTA     - processos da sessão (aviso quando cada um for citado)", cmd_pauta),
              ("FILTROS   - aviso por tipo/resultado (ex.: contas de governo desaprovadas)", cmd_filtro),
              ("RELATORIAS - processos relatados (início, fim, decisão) de um TXT pronto", cmd_relatorias),
              ("PALAVRAS  - aviso quando alguém falar um nome, número ou assunto", cmd_palavra),
              ("PERFIL    - trocar entre TCE e geral (audiência, reunião, aula...)", cmd_perfil),
              ("CONTA     - resolver 'não é um robô' / 'confirme sua idade' do YouTube", cmd_cookies),
              ("Diagnóstico (testa o YouTube neste computador)", cmd_diagnostico),
              ("Abrir a pasta dos TXT", cmd_pasta),
              ("Testar a velocidade deste computador", cmd_velocidade),
              ("Atualizar", cmd_atualizar),
              ("Ajuda", cmd_ajuda)]
    while True:
        print()
        negrito("==============================================")
        negrito("  Taqui  (perfil: " + ("geral" if os.environ.get("TCE_PERFIL") == "geral" else "TCE") + ")")
        negrito("==============================================")
        for i, (texto, _) in enumerate(opcoes, 1):
            print(f"  {i:2d}) {texto}")
        print("   0) Sair")
        try:
            op = input("Escolha: ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if op in ("0", "q", "sair"):
            return 0
        if op.isdigit() and 1 <= int(op) <= len(opcoes):
            try:
                opcoes[int(op) - 1][1]([])
            except KeyboardInterrupt:
                print("\n>> Interrompido.")
        else:
            print("Opção inválida.")


COMANDOS = {
    "menu": cmd_menu, "aovivo": cmd_aovivo, "ao-vivo": cmd_aovivo, "live": cmd_aovivo,
    "gravada": cmd_gravada, "video": cmd_gravada, "rapida": cmd_rapida, "rápida": cmd_rapida,
    "legenda": cmd_legenda, "arquivo": cmd_arquivo, "fiel": cmd_fiel, "nuvem": cmd_nuvem,
    "nuvem-configurar": cmd_nuvem_configurar, "nuvem-baixar": cmd_nuvem_baixar,
    "baixar": cmd_nuvem_baixar, "velocidade": cmd_velocidade,
    "teste": cmd_velocidade, "modelos": cmd_modelos, "diagnostico": cmd_diagnostico,
    "diagnóstico": cmd_diagnostico, "atualizar": cmd_atualizar, "pasta": cmd_pasta,
    "pauta": cmd_pauta, "filtro": cmd_filtro, "filtros": cmd_filtro,
    "relatorias": cmd_relatorias, "relatoria": cmd_relatorias, "processos": cmd_relatorias,
    "analisar": cmd_relatorias, "palavra": cmd_palavra, "palavras": cmd_palavra, "perfil": cmd_perfil,
    "painel": cmd_painel, "cookies": cmd_cookies, "conta": cmd_cookies,
    "ajuda": cmd_ajuda, "help": cmd_ajuda, "-h": cmd_ajuda, "--help": cmd_ajuda,
}


def main(argv: list[str]) -> int:
    if os.name == "nt":
        os.system("")   # liga as cores no cmd
    preparar_ambiente()
    if not argv:
        return cmd_menu([])
    cmd, resto = argv[0].lower(), argv[1:]
    if cmd in COMANDOS:
        return COMANDOS[cmd](resto) or 0
    if cmd.startswith(("http://", "https://", "www.", "youtu")):
        return cmd_gravada(argv)
    if os.path.isfile(argv[0]):
        return cmd_arquivo(argv)
    print(f"Comando desconhecido: {argv[0]}")
    return cmd_ajuda([]) or 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
