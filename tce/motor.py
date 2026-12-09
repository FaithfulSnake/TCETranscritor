#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TCE Transcritor - motor de transcrição.

Transforma em TXT o áudio de uma live (ao vivo), de um vídeo gravado do
YouTube ou de um arquivo do celular, usando o whisper.cpp (whisper-cli).

Como funciona:
  * o áudio vem direto do YouTube (yt-dlp) ou do arquivo (ffmpeg), já em
    16 kHz mono, sem precisar gravar o som do celular;
  * o áudio é cortado em blocos nos pontos de silêncio, para não partir
    palavras ao meio;
  * cada bloco vai para o whisper.cpp e o texto é gravado no TXT na hora,
    com a minutagem [hh:mm:ss];
  * se o celular desligar ou o processo for interrompido, o que já saiu
    está salvo, e rodar o mesmo comando de novo continua de onde parou.

Normalmente é chamado pelo comando `tce`; rode `motor.py -h` para ver tudo.
Usa só a biblioteca padrão do Python (numpy é opcional e só acelera).
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import wave
from array import array

try:  # opcional: só deixa a procura de silêncio mais rápida
    import numpy as _np
except Exception:  # pragma: no cover
    _np = None

VERSAO = "1.1.0"
WINDOWS = os.name == "nt"
# Filhos (whisper, ffmpeg, yt-dlp) não recebem o Ctrl+C do terminal: quem decide parar é o motor.
SESSAO_PROPRIA = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS
                  else {"start_new_session": True})
TAXA = 16000           # amostras por segundo
BPS = TAXA * 2         # bytes por segundo (PCM 16 bits mono)
LINHA = "=" * 72

PROMPT_PADRAO = (
    "Sessão do Tribunal de Contas do Estado do Maranhão, TCE-MA. "
    "Presidente, conselheiros, conselheiro substituto, Ministério Público de Contas, "
    "relator, voto, processo, prestação de contas, tomada de contas especial, "
    "parecer prévio, acórdão, denúncia, representação, sustentação oral."
)


# ----------------------------------------------------------------------------
# utilidades
# ----------------------------------------------------------------------------

def hms(segundos: float) -> str:
    s = max(0, int(segundos))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def duracao_humana(segundos: float) -> str:
    s = max(0, int(segundos))
    h, m = s // 3600, s % 3600 // 60
    if h:
        return f"{h}h{m:02d}min"
    if m:
        return f"{m} min"
    return f"{s} s"


def avisar(msg: str = "") -> None:
    print(msg, flush=True)


def erro(msg: str) -> None:
    print(f"\n[ERRO] {msg}", file=sys.stderr, flush=True)


def nome_arquivo(texto: str, limite: int = 100) -> str:
    """Nome de arquivo seguro para o armazenamento do Android."""
    texto = unicodedata.normalize("NFC", texto or "")
    texto = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", texto)
    texto = re.sub(r"\s+", " ", texto).strip(" .-")
    return texto[:limite].rstrip(" .-") or "transcricao"


def data_br(aaaammdd: str | None) -> str:
    if aaaammdd and re.fullmatch(r"\d{8}", aaaammdd):
        return f"{aaaammdd[6:8]}/{aaaammdd[4:6]}/{aaaammdd[0:4]}"
    return ""


def salvar_json(caminho: str, dados) -> None:
    tmp = caminho + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, caminho)


def ler_json(caminho: str, padrao=None):
    try:
        with open(caminho, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return padrao


def gravar_wav(caminho: str, pcm: bytes) -> None:
    with wave.open(caminho, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(TAXA)
        w.writeframes(pcm)


def caminho_livre(caminho: str) -> str:
    """Se o arquivo já existe, acrescenta (2), (3)..."""
    if not os.path.exists(caminho):
        return caminho
    base, ext = os.path.splitext(caminho)
    n = 2
    while os.path.exists(f"{base} ({n}){ext}"):
        n += 1
    return f"{base} ({n}){ext}"


def duracao_midia(ffprobe: str, caminho: str) -> float | None:
    if caminho.endswith(".pcm"):
        return os.path.getsize(caminho) / BPS
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", caminho],
            capture_output=True, text=True, timeout=120)
        return float(r.stdout.strip().splitlines()[0])
    except Exception:
        return None


_NOTIFICACAO_OK = True
_NOTIFICACAO_LIVRE = threading.Lock()


def notificar(ativo: bool, titulo: str, texto: str, fixa: bool = True) -> None:
    """Notificação do Android (precisa do app Termux:API). Nunca trava o motor: se o
    app não responder (não instalado), desliga as notificações até o fim."""
    if not ativo or not _NOTIFICACAO_OK or not shutil.which("termux-notification"):
        return
    cmd = ["termux-notification", "--id", "tce", "--title", titulo,
           "--content", texto, "--alert-once", "--priority", "low"]
    if fixa:
        cmd.append("--ongoing")
    # a do andamento vai em segundo plano (pula se a anterior ainda não respondeu);
    # a final ("pronto") espera, senão o programa termina antes de ela sair
    if not _NOTIFICACAO_LIVRE.acquire(timeout=0 if fixa else 10):
        return

    def enviar():
        global _NOTIFICACAO_OK
        try:
            subprocess.run(cmd, timeout=8, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            _NOTIFICACAO_OK = False
            avisar("   (notificações desligadas: o app Termux:API não respondeu)")
        except Exception:
            pass
        finally:
            _NOTIFICACAO_LIVRE.release()
    if fixa:
        threading.Thread(target=enviar, daemon=True).start()
    else:
        enviar()


def avisar_galeria(caminho: str) -> None:
    """Faz o arquivo aparecer logo nos apps de arquivos (Termux:API, opcional)."""
    if shutil.which("termux-media-scan"):
        try:
            subprocess.run(["termux-media-scan", caminho], timeout=8,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


# ----------------------------------------------------------------------------
# procura do ponto de corte (silêncio)
# ----------------------------------------------------------------------------

def ponto_de_corte(pcm, ini_s: float, fim_s: float) -> int:
    """Índice (em amostras) do trecho de 0,3 s mais silencioso entre ini_s e fim_s."""
    total = len(pcm) // 2
    a = max(0, int(ini_s * TAXA))
    b = min(total, int(fim_s * TAXA))
    if b - a < TAXA:
        return b
    quadro = 320   # 20 ms
    janela = 15    # 15 quadros = 300 ms
    n = (b - a) // quadro
    if _np is not None:
        x = _np.frombuffer(pcm, dtype="<i2", count=n * quadro, offset=a * 2).astype(_np.float32)
        energia = (x.reshape(n, quadro) ** 2).mean(axis=1)
        if n > janela:
            soma = _np.convolve(energia, _np.ones(janela, dtype=_np.float32), mode="valid")
            i = int(_np.argmin(soma)) + janela // 2
        else:
            i = int(_np.argmin(energia))
    else:
        amostras = array("h")
        amostras.frombytes(bytes(pcm[a * 2:(a + n * quadro) * 2]))
        if sys.byteorder == "big":
            amostras.byteswap()
        energia = []
        for k in range(n):
            energia.append(sum(v * v for v in amostras[k * quadro:(k + 1) * quadro:4]))
        if n > janela:
            soma = sum(energia[:janela])
            melhor, im = soma, 0
            for k in range(janela, n):
                soma += energia[k] - energia[k - janela]
                if soma < melhor:
                    melhor, im = soma, k - janela + 1
            i = im + janela // 2
        else:
            i = min(range(n), key=energia.__getitem__)
    return a + i * quadro + quadro // 2


# ----------------------------------------------------------------------------
# whisper.cpp
# ----------------------------------------------------------------------------

class Whisper:
    """Chama o whisper-cli para um arquivo WAV e devolve [(início, fim, texto)]."""

    def __init__(self, exe: str, modelo: str, vad_modelo: str | None, threads: int,
                 idioma: str = "pt", extra: list[str] | None = None):
        if not os.path.isfile(modelo):
            raise SystemExit(f"Modelo não encontrado: {modelo}\nRode: tce modelos")
        self.exe = exe
        self.modelo = modelo
        self.vad_modelo = vad_modelo if vad_modelo and os.path.isfile(vad_modelo) else None
        self.threads = max(1, int(threads))
        self.idioma = idioma
        self.extra = extra or []

    def _comando(self, wav: str, base: str, prompt: str, vad: bool) -> list[str]:
        cmd = [self.exe, "-m", self.modelo, "-f", wav, "-l", self.idioma,
               "-t", str(self.threads), "-oj", "-of", base, "-np"]
        if vad:
            cmd += ["--vad", "-vm", self.vad_modelo]
        if prompt:
            if WINDOWS:   # argv do whisper-cli no Windows não é UTF-8: tira os acentos do prompt
                prompt = "".join(c for c in unicodedata.normalize("NFKD", prompt)
                                 if not unicodedata.combining(c)).encode("ascii", "ignore").decode()
            cmd += ["--prompt", prompt]
        return cmd + self.extra

    def transcrever(self, wav: str, prompt: str = "", duracao: float = 30.0):
        base = wav[:-4]
        js = base + ".json"
        tentativas = [True, True, False] if self.vad_modelo else [False, False]
        ultimo = ""
        for vad in tentativas:
            try:
                os.remove(js)
            except FileNotFoundError:
                pass
            limite = 600 + duracao * 40
            try:
                # sessão própria: o Ctrl+C do terminal não derruba o whisper no meio do bloco
                r = subprocess.run(self._comando(wav, base, prompt, vad),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   timeout=limite, **SESSAO_PROPRIA)
            except subprocess.TimeoutExpired:
                ultimo = f"o whisper passou de {int(limite)} s sem responder"
                continue
            if r.returncode == 0:
                return self._ler_json(js)
            saida = (r.stderr or b"").decode("utf-8", "replace").strip()
            ultimo = saida[-600:] or f"código de saída {r.returncode}"
            if r.returncode in (-4, 132):
                raise RuntimeError(
                    "o whisper.cpp usou instruções que este processador não tem "
                    "(Illegal instruction). Rode: tce reparar")
            if r.returncode in (-9, 137):
                ultimo = ("o Android encerrou o whisper (provavelmente falta de memória). "
                          "Feche outros apps ou use um modelo menor.")
            time.sleep(2)
        raise RuntimeError(f"o whisper falhou: {ultimo}")

    @staticmethod
    def _ler_json(js: str):
        if not os.path.exists(js):
            return []
        with open(js, "rb") as f:
            bruto = f.read().decode("utf-8", "replace")
        try:
            dados = json.loads(bruto, strict=False)
        except ValueError:
            dados = json.loads(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", bruto), strict=False)
        segs = []
        for s in dados.get("transcription", []) or []:
            off = s.get("offsets") or {}
            tx = (s.get("text") or "").strip()
            if tx:
                segs.append((float(off.get("from", 0)) / 1000.0,
                             float(off.get("to", 0)) / 1000.0, tx))
        try:
            os.remove(js)
        except OSError:
            pass
        return segs


# ----------------------------------------------------------------------------
# limpeza do texto e montagem dos parágrafos
# ----------------------------------------------------------------------------

_ALUCINACOES = [re.compile(p, re.I) for p in (
    r"amara\.org",
    r"^\W*(legendas?|legendado|legendagem|tradução|transcrição|revisão)\b.{0,80}$",
    r"\b(inscreva-se|se inscreva|ative o sininho|deixe (seu|o) like|curta e compartilhe)\b",
    r"^\W*obrigad[oa]s? (a todos )?por (assistir|ver|acompanhar)\b.{0,40}$",
    r"^\W*(tchau[\s,.!]*)+$",
    r"^\W*[\[(]?\s*(música|music|musica)\s*[\])]?\W*$",
    r"^[\W_]*$",
)]


def eh_alucinacao(texto: str) -> bool:
    """Frases que o Whisper inventa em silêncio ou ruído (créditos de legenda etc.)."""
    t = texto.strip()
    if len(t) > 160:
        return False
    return any(p.search(t) for p in _ALUCINACOES)


def maiusculas_demais(texto: str) -> bool:
    letras = [c for c in texto if c.isalpha()]
    return len(letras) >= 25 and sum(c.isupper() for c in letras) / len(letras) > 0.8


def frase_normal(texto: str) -> str:
    """'MAS VIVES, E VIVES' -> 'Mas vives, e vives' (só muda maiúsculas/minúsculas)."""
    t = texto.lower()
    return re.sub(r"(^|[.!?…]\s+)(\w)", lambda m: m.group(1) + m.group(2).upper(), t)


def compactar_repeticoes(texto: str) -> str:
    """'não não não não não' -> 'não' (laço típico do modelo)."""
    return re.sub(r"((?:\S+\s+){1,8}?)\1{3,}", r"\1", texto + " ").strip()


class Limpeza:
    def __init__(self):
        self.ultimo = ""
        self.repeticoes = 0

    def filtrar(self, segs):
        saida = []
        for t0, t1, tx in segs:
            tx = compactar_repeticoes(re.sub(r"\s+", " ", tx).strip())
            if not tx or eh_alucinacao(tx):
                continue
            if maiusculas_demais(tx):
                tx = frase_normal(tx)
            chave = re.sub(r"\W+", "", tx.lower())
            if chave == self.ultimo:
                self.repeticoes += 1
                if self.repeticoes >= 2:      # 3ª repetição seguida: descarta
                    continue
            else:
                self.ultimo, self.repeticoes = chave, 0
            saida.append((t0, t1, tx))
        return saida


def agrupar_paragrafos(segs, pausa: float = 2.5, alvo: int = 350, maximo: int = 900):
    """Junta os segmentos em parágrafos: quebra em pausas longas ou textos longos."""
    pars = []
    atual = None   # [início, texto, fim]
    for t0, t1, tx in segs:
        if atual is None:
            atual = [t0, tx, t1]
            continue
        fim_frase = atual[1].rstrip().endswith((".", "?", "!", "…", ":"))
        if (t0 - atual[2] >= pausa or (len(atual[1]) >= alvo and fim_frase)
                or len(atual[1]) >= maximo):
            pars.append((atual[0], atual[1]))
            atual = [t0, tx, t1]
        else:
            atual[1] += " " + tx
            atual[2] = t1
    if atual:
        pars.append((atual[0], atual[1]))
    return pars


def montar_prompt(base: str, contexto: str, limite: int = 220) -> str:
    contexto = contexto.strip()
    if maiusculas_demais(contexto):      # não "contamina" o próximo bloco com caixa alta
        contexto = frase_normal(contexto)
    if len(contexto) > limite:
        corte = contexto.find(" ", len(contexto) - limite)
        contexto = contexto[corte + 1:] if corte >= 0 else contexto[-limite:]
    return (base + " " + contexto).strip()


# ----------------------------------------------------------------------------
# saída TXT e estado (para retomar)
# ----------------------------------------------------------------------------

class Escritor:
    """Grava o TXT aos poucos, garantindo que cada pedaço chegue ao disco."""

    def __init__(self, caminho: str, cabecalho: list[str] | None, bytes_validos: int | None):
        self.caminho = caminho
        os.makedirs(os.path.dirname(os.path.abspath(caminho)), exist_ok=True)
        if bytes_validos is not None and os.path.exists(caminho):
            with open(caminho, "r+b") as f:   # descarta o que veio depois do último ponto salvo
                f.truncate(bytes_validos)
            self.f = open(caminho, "a", encoding="utf-8", newline="\n")
        else:
            self.f = open(caminho, "w", encoding="utf-8", newline="\n")
            if cabecalho:
                self._gravar("\n".join(cabecalho) + "\n\n")

    def _gravar(self, texto: str) -> None:
        self.f.write(texto)
        self.f.flush()
        try:
            os.fsync(self.f.fileno())
        except OSError:
            pass

    def paragrafos(self, pars) -> None:
        if pars:
            self._gravar("".join(f"[{hms(t)}] {tx}\n" for t, tx in pars))

    def linhas(self, linhas: list[str]) -> None:
        self._gravar("\n".join(linhas) + "\n")

    def tamanho(self) -> int:
        self.f.flush()
        return os.fstat(self.f.fileno()).st_size

    def fechar(self) -> None:
        try:
            self.f.close()
        except Exception:
            pass


class Estado:
    def __init__(self, pasta: str | None):
        self.pasta = pasta
        self.caminho = os.path.join(pasta, "estado.json") if pasta else None
        self.dados = (ler_json(self.caminho, {}) if self.caminho else {}) or {}

    def get(self, chave, padrao=None):
        return self.dados.get(chave, padrao)

    def atualizar(self, **kw) -> None:
        self.dados.update(kw)
        if self.caminho:
            salvar_json(self.caminho, self.dados)


def pasta_sessao(dados: str, chave: str) -> str:
    p = os.path.join(dados, "sessoes", nome_arquivo(chave, 80).replace(" ", "_"))
    os.makedirs(p, exist_ok=True)
    return p


# ----------------------------------------------------------------------------
# fontes de áudio (todas entregam PCM 16 kHz mono)
# ----------------------------------------------------------------------------

class FonteFFmpeg:
    """Decodifica qualquer arquivo de áudio/vídeo a partir de um ponto."""

    def __init__(self, ffmpeg: str, entrada: str, inicio: float = 0.0, fim: float | None = None):
        cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error"]
        if inicio > 0:
            cmd += ["-ss", f"{inicio:.3f}"]
        cmd += ["-i", entrada]
        if fim is not None:
            cmd += ["-t", f"{max(0.0, fim - inicio):.3f}"]
        cmd += ["-vn", "-ac", "1", "-ar", str(TAXA), "-acodec", "pcm_s16le", "-f", "s16le", "pipe:1"]
        self.p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, **SESSAO_PROPRIA)
        self.acabou = False

    def ler(self, n: int) -> bytes:
        if self.acabou or n <= 0:
            return b""
        d = self.p.stdout.read(n)
        if len(d) < n:
            self.acabou = True
        return d

    def fechar(self) -> str:
        try:
            self.p.terminate()
        except Exception:
            pass
        try:   # communicate() lê o resto e fecha os canais (fechar antes quebra no Windows)
            _, err = self.p.communicate(timeout=15)
            return (err or b"").decode("utf-8", "replace").strip()
        except Exception:
            return ""


class FontePCM:
    """Lê PCM bruto de um arquivo. Com `seguir`, espera o arquivo crescer (ao vivo)."""

    def __init__(self, caminho: str, inicio: float = 0.0, fim: float | None = None, seguir=None):
        while seguir and seguir() and not os.path.exists(caminho):
            time.sleep(0.5)
        self.f = open(caminho, "rb")
        self.f.seek(int(inicio * TAXA) * 2)
        self.restante = None if fim is None else max(0, int((fim - inicio) * TAXA) * 2)
        self.seguir = seguir

    def ler(self, n: int) -> bytes:
        if self.restante is not None:
            n = min(n, self.restante)
        partes, falta = [], n
        while falta > 0:
            d = self.f.read(falta)
            if d:
                partes.append(d)
                falta -= len(d)
                continue
            if self.seguir and self.seguir():
                time.sleep(0.5)
                continue
            d = self.f.read(falta)   # o que chegou entre a última leitura e o fim da captura
            if d:
                partes.append(d)
                falta -= len(d)
                continue
            break
        dados = b"".join(partes)
        if self.restante is not None:
            self.restante -= len(dados)
        return dados

    def fechar(self) -> str:
        self.f.close()
        return ""


# ----------------------------------------------------------------------------
# YouTube (yt-dlp)
# ----------------------------------------------------------------------------

# Jeitos de pedir o vídeo ao YouTube. Quando um é barrado ("confirme que você não
# é um robô", "confirme sua idade", erro 403, formato que sumiu...), o próximo é
# tentado; o que deu certo fica guardado e passa a ser o primeiro da próxima vez.
# (Conferido com o yt-dlp 2026.12.06: o padrão usa tv_samsung + visionos; com cookies,
# tv_downgraded + web. Os apps de celular/VR não precisam do JavaScript do player, então
# funcionam mesmo quando o "desafio" do YouTube falha. Cliente desconhecido numa versão
# antiga do yt-dlp só gera um aviso e é pulado.)
ESTRATEGIAS_YT = (
    ("padrao", "do jeito padrão", ()),
    ("cookies", "com a sua conta (cookies)", ()),
    ("ipv4", "pela rede IPv4", ("--force-ipv4",)),
    ("ipv6", "pela rede IPv6", ("--force-ipv6",)),
    ("apps", "como aplicativo de celular/óculos VR",
     ("--extractor-args", "youtube:player_client=ios_producer,ios,android_vr,visionos")),
    ("embed", "como vídeo incorporado",
     ("--extractor-args", "youtube:player_client=web_embedded,mweb,tv_samsung")),
    ("tv", "como aplicativo de TV", ("--extractor-args", "youtube:player_client=tv_downgraded,tv_simply,tv")),
)

_ERROS_DEFINITIVOS = ("private video", "vídeo privado", "has been removed", "been terminated",
                      "unsupported url", "is not a valid url", "incomplete youtube id",
                      "this video is not available in your country")
_ERROS_REDE = ("failed to resolve", "temporary failure in name resolution", "no address associated",
               "network is unreachable", "timed out", "connection reset", "connection refused",
               "connection aborted", "remote end closed", "name or service not known",
               "getaddrinfo failed", "errno 7]", "errno -2]", "errno -3]", "errno 101]",
               "errno 110]", "errno 111]", "ssl: unexpected_eof", "eof occurred in violation",
               "nodename nor servname", "unable to connect")


def live_nao_comecou(texto: str) -> str:
    """'certo': a live foi anunciada e ainda não começou (só esperar); 'talvez': o canal
    não está ao vivo agora (pode ser isso ou o YouTube escondendo a live); '': outro erro."""
    t = (texto or "").lower()
    if "will begin in" in t or "premieres in" in t or "begin in a few moments" in t \
            or "live event will begin" in t:
        return "certo"
    if "not currently live" in t:
        return "talvez"
    return ""


def tipo_erro_yt(texto: str) -> str:
    """Classifica o erro do yt-dlp: 'rede' (sem internet), 'definitivo' (vídeo privado,
    removido...) ou 'bloqueio' (robô, idade, 403, desafio do YouTube: vale tentar outro jeito)."""
    t = (texto or "").lower()
    if "private video" in t or "vídeo privado" in t:
        return "definitivo"
    if "http error 4" in t or "http error 5" in t or "confirm you" in t or "sign in" in t:
        return "bloqueio"
    if any(s in t for s in _ERROS_DEFINITIVOS) and "available, try again later" not in t:
        return "definitivo"
    if any(s in t for s in _ERROS_REDE):
        return "rede"
    return "bloqueio"


def explicar_erro_ytdlp(texto: str) -> str:
    t = texto or ""
    b = t.lower()
    if "confirm your age" in b or "age-restricted" in b or "inappropriate for some users" in b:
        return ("O YouTube pediu para confirmar a idade (login) para este vídeo nesta conexão. "
                "Resolve de vez com a sua conta: tce cookies")
    if "confirm you" in b and "bot" in b:
        return ("O YouTube pediu a verificação de robô para esta conexão. Troque de rede "
                "(Wi-Fi <-> dados móveis) e tente de novo, ou resolva de vez com: tce cookies")
    if "members-only" in b or "join this channel" in b:
        return "Vídeo exclusivo para membros do canal: precisa da sua conta (tce cookies)."
    if "private video" in b or "privado" in b:
        return "O vídeo é privado."
    if "has been removed" in b or "been terminated" in b:
        return "O vídeo foi removido do YouTube."
    if "try again later" in b:
        return "O YouTube limitou os pedidos desta conexão por um tempo. Espere uns minutos ou troque de rede."
    if "downloaded file is empty" in b or "total fragments: 0" in b or "post-live" in b:
        return ("A live acabou há pouco e o YouTube ainda está processando o vídeo. Use 'tce fiel' "
                "(a gravação feita pelo celular) ou tente daqui a algumas horas; se persistir: tce atualizar")
    if "unavailable" in b:
        return "O vídeo não está disponível (removido, privado ou com restrição)."
    if tipo_erro_yt(t) == "rede":
        return "Sem internet ou o YouTube não respondeu. Confira a conexão e tente de novo."
    if "http error 403" in b:
        return "O YouTube recusou o download (erro 403). Troque de rede ou use: tce cookies"
    if "requested format is not available" in b:
        return "O YouTube não ofereceu o formato de áudio esperado. Rode: tce atualizar"
    if "n challenge" in b or "javascript" in b or "js-runtimes" in b or "js runtime" in b:
        return "O yt-dlp não conseguiu resolver o desafio do YouTube. Rode: tce atualizar"
    linhas = [l for l in t.strip().splitlines() if l.strip() and not l.startswith("[debug]")]
    return linhas[-1] if linhas else "erro desconhecido no yt-dlp"


def resumo_erro_yt(texto: str) -> str:
    """Motivo em poucas palavras, para as linhas de 'tentando outro jeito'."""
    b = (texto or "").lower()
    for chaves, resumo in (
            (("confirm your age", "age-restricted", "inappropriate"), "pediu confirmação de idade"),
            (("not a bot",), "pediu verificação de robô"),
            (("sign in",), "pediu login"),
            (("http error 403",), "erro 403"),
            (("http error 429", "try again later"), "limite de pedidos"),
            (("challenge", "javascript", "js runtime", "js-runtimes"), "desafio do YouTube"),
            (("requested format", "no video formats", "nenhum formato"), "sem formato de áudio"),
            (("downloaded file is empty", "total fragments: 0", "post-live"), "vídeo ainda em processamento")):
        if any(c in b for c in chaves):
            return resumo
    if tipo_erro_yt(texto) == "rede":
        return "sem resposta da rede"
    return explicar_erro_ytdlp(texto)[:70]


def versao_ytdlp(ytdlp: str) -> str:
    try:
        r = subprocess.run([ytdlp, "--version"], capture_output=True, text=True, timeout=90)
        return r.stdout.strip().splitlines()[0] if r.returncode == 0 and r.stdout.strip() else ""
    except Exception:
        return ""


# A versão "nightly" do yt-dlp (correções do YouTube chegam no mesmo dia). O ".dev0" no
# pedido libera versão de teste SÓ para o yt-dlp; as dependências ficam nas estáveis.
PACOTE_YTDLP = "yt-dlp[default]>=2026.12.6.dev0"


def comando_atualizar_ytdlp(ytdlp: str) -> list[str] | None:
    """Comando que atualiza este yt-dlp para a versão nightly (que recebe as correções
    para o YouTube antes). Serve para o pip do Termux, o venv do Linux/Mac (pip ou uv)
    e o yt-dlp.exe do Windows."""
    caminho = shutil.which(ytdlp) or ytdlp
    if not os.path.isfile(caminho):
        return None
    pacote = PACOTE_YTDLP
    if WINDOWS and os.path.basename(os.path.dirname(caminho)).lower() != "scripts":
        return [caminho, "--update-to", "nightly"]        # yt-dlp.exe avulso
    py = None
    try:
        with open(caminho, "rb") as f:
            primeira = f.readline().decode("utf-8", "replace").strip()
        if primeira.startswith("#!") and "python" in primeira:
            partes = primeira[2:].split()
            py = partes[-1] if os.path.basename(partes[0]) == "env" else partes[0]
            py = shutil.which(py) or py
    except OSError:
        pass
    if WINDOWS:
        py = os.path.join(os.path.dirname(os.path.dirname(caminho)), "python.exe")
    py = py if py and os.path.exists(py) else sys.executable
    try:
        tem_pip = subprocess.run([py, "-m", "pip", "--version"], capture_output=True,
                                 timeout=60).returncode == 0
    except Exception:
        tem_pip = False
    if tem_pip:
        return [py, "-m", "pip", "install", "-U", "--quiet", "--disable-pip-version-check", pacote]
    uv = shutil.which("uv")
    if uv:
        return [uv, "pip", "install", "--quiet", "--python", py, "-U",
                "--prerelease", "if-necessary-or-explicit", pacote]
    return None


def atualizar_ytdlp(ytdlp: str, dados: str, forcar: bool = False, horas: float = 20) -> bool:
    """Atualiza o yt-dlp: no máximo 1 vez a cada `horas` (ou 1 h, se `forcar` porque o
    YouTube barrou tudo). Devolve True se a versão mudou. Nunca derruba o motor."""
    if os.environ.get("TCE_SEM_ATUALIZAR") == "1":
        return False
    marca = os.path.join(dados, "ytdlp_atualizado")
    try:
        idade = time.time() - os.path.getmtime(marca)
    except OSError:
        idade = 1e12
    if idade < (3600 if forcar else horas * 3600):
        return False
    cmd = comando_atualizar_ytdlp(ytdlp)
    if not cmd:
        return False
    antes = versao_ytdlp(ytdlp)
    avisar(">> Conferindo se o yt-dlp está atualizado (o YouTube muda toda semana)...")
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=420)
        falhou = r.returncode != 0
    except Exception:
        falhou = True
    try:
        os.makedirs(dados, exist_ok=True)
        with open(marca, "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S\n"))
    except OSError:
        pass
    depois = versao_ytdlp(ytdlp)
    if depois and depois != antes:
        avisar(f"   yt-dlp atualizado: {antes or '?'} -> {depois}")
        return True
    if falhou:
        avisar("   (não consegui atualizar o yt-dlp agora; sigo com a versão instalada)")
    return False


def cookies_padrao() -> str:
    return os.environ.get("TCE_COOKIES") or os.path.join(
        os.path.expanduser("~"), ".config", "tce", "cookies.txt")


class YouTube:
    """Fala com o YouTube pelo yt-dlp, trocando de jeito quando um é barrado."""

    def __init__(self, ytdlp: str, dados: str, cookies: str = "", atualizar: bool = True):
        self.ytdlp, self.dados = ytdlp, dados
        cookies = os.path.expanduser(cookies or "")
        self.cookies_caminho = cookies
        self.cookies = cookies if cookies and os.path.isfile(cookies) else ""
        self.pode_atualizar = atualizar
        self.arquivo_preferida = os.path.join(dados, "youtube_jeito")
        self.ordem = self._ordem()
        self.i = 0
        self.atualizado_agora = False
        self.ultimo_tipo = ""          # tipo do último erro ('rede', 'definitivo', 'bloqueio')
        self.horas_atualizar = 20.0    # na live: 72 h (não atrasa o começo; o 'tce atualizar' cuida)

    def _ordem(self) -> list:
        lista = [e for e in ESTRATEGIAS_YT if e[0] != "cookies" or self.cookies]
        if self.cookies:   # quem configurou a conta quer usá-la logo depois do padrão
            lista.sort(key=lambda e: {"padrao": 0, "cookies": 1}.get(e[0], 2))
        try:
            with open(self.arquivo_preferida, encoding="utf-8") as f:
                pref = f.read().strip()
        except OSError:
            pref = ""
        lista.sort(key=lambda e: 0 if e[0] == pref else 1)
        return lista

    @property
    def nome(self) -> str:
        return self.ordem[self.i][1]

    def args(self, i: int | None = None) -> list[str]:
        chave, _, extra = self.ordem[self.i if i is None else i]
        if chave == "cookies":
            return ["--cookies", self.cookies]
        return list(extra)

    def lembrar(self) -> None:
        try:
            os.makedirs(self.dados, exist_ok=True)
            with open(self.arquivo_preferida, "w", encoding="utf-8") as f:
                f.write(self.ordem[self.i][0] + "\n")
        except OSError:
            pass

    def cookies_novos(self) -> bool:
        """A conta foi configurada ('tce cookies' em outra sessão) com a live já rodando?
        Passa a usá-la na hora."""
        if self.cookies or not self.cookies_caminho or not os.path.isfile(self.cookies_caminho):
            return False
        self.cookies = self.cookies_caminho
        self.ordem = self._ordem()
        self.i = next((k for k, e in enumerate(self.ordem) if e[0] == "cookies"), 0)
        return True

    def trocar(self) -> str:
        """Passa para o próximo jeito (em ciclo). Devolve o nome do novo."""
        self.i = (self.i + 1) % len(self.ordem)
        return self.nome

    def preparar(self) -> None:
        if self.pode_atualizar and atualizar_ytdlp(self.ytdlp, self.dados, horas=self.horas_atualizar):
            self.atualizado_agora = True

    def _json(self, url: str, i: int, limite: float = 240):
        cmd = [self.ytdlp, "--skip-download", "--no-playlist", "--ignore-no-formats-error",
               "-J", *self.args(i), url]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=limite)
        except subprocess.TimeoutExpired:
            return None, "Read timed out (o YouTube demorou demais para responder)"
        err = r.stderr.decode("utf-8", "replace")
        try:
            j = json.loads(r.stdout) if r.stdout.strip() else None
        except ValueError:
            j = None
        if j and j.get("_type") == "playlist" and j.get("entries"):
            j = j["entries"][0]
        return j, err

    def info(self, url: str, rodadas: int = 2, prazo: float | None = None) -> dict:
        """Título, canal, situação (ao vivo, gravado...) e o jeito de acesso que funciona.
        Na live, rodadas=1 e prazo curto: não fica esperando (a captura insiste sozinha,
        continuando dos jeitos que ainda não foram tentados)."""
        self.preparar()
        ultimo = ""
        inicio = time.time()
        for rodada in range(rodadas):
            for passo in range(len(self.ordem)):
                i = (self.i + passo) % len(self.ordem)
                if prazo and passo and time.time() - inicio > prazo:
                    self.i = i                 # a captura começa por aqui
                    self.ultimo_tipo = "bloqueio"
                    raise RuntimeError(explicar_erro_ytdlp(ultimo))
                for tentativa in range(3):
                    j, err = self._json(url, i, min(240, prazo + 30) if prazo else 240)
                    status = (j or {}).get("live_status")
                    if j and (j.get("formats") or status == "is_upcoming"):
                        if passo or rodada:
                            avisar(f"   (funcionou {self.ordem[i][1]})")
                        self.i = i
                        self.lembrar()
                        return info_de_json(j, url)
                    ultimo = err or "o YouTube não ofereceu nenhum formato de áudio"
                    tipo = tipo_erro_yt(ultimo)
                    if tipo == "rede" and self.ordem[i][0] in ("ipv4", "ipv6"):
                        tipo = "bloqueio"          # esta rede não tem IPv4/IPv6: outro jeito
                    if tipo == "rede" and tentativa < 2 and not (prazo and time.time() - inicio > prazo):
                        avisar("   (sem resposta do YouTube; tentando de novo em 10 s...)")
                        time.sleep(10)
                        continue
                    break
                self.ultimo_tipo = tipo
                if tipo in ("definitivo", "rede"):
                    raise RuntimeError(explicar_erro_ytdlp(ultimo))
                prox = self.ordem[(i + 1) % len(self.ordem)][1]
                if passo + 1 < len(self.ordem):
                    avisar(f"   (o YouTube recusou {self.ordem[i][1]}: {resumo_erro_yt(ultimo)};"
                           f" tentando {prox}...)")
            if rodada + 1 < rodadas and self.pode_atualizar and not self.atualizado_agora \
                    and atualizar_ytdlp(self.ytdlp, self.dados, forcar=True):
                self.atualizado_agora = True
                avisar("   (tentando de novo com o yt-dlp novo)")
                continue
            break
        self.ultimo_tipo = tipo_erro_yt(ultimo)
        msg = explicar_erro_ytdlp(ultimo)
        if not self.cookies and "tce cookies" not in msg:
            msg += " Para resolver de vez: tce cookies"
        raise RuntimeError(msg)

    def status_live(self, url: str) -> str | None:
        """Situação da live, ou None se não deu para saber com certeza (barrado, sem rede...)."""
        try:
            r = subprocess.run([self.ytdlp, "--skip-download", "--no-playlist",
                                "--ignore-no-formats-error", *self.args(), "--print", "live_status", url],
                               capture_output=True, text=True, timeout=120)
        except Exception:
            return None
        s = r.stdout.strip().splitlines()
        estado = s[-1].strip() if r.returncode == 0 and s else ""
        aviso = (r.stderr or "").lower()
        # barrado, o yt-dlp só enxerga um pedaço da página e pode achar que a live acabou
        if estado not in ("is_live", "is_upcoming", "was_live", "post_live", "not_live") or \
                "sign in" in aviso or "confirm you" in aviso or "http error 4" in aviso:
            return None
        return estado

    def baixar(self, url: str, formato: str, pasta: str) -> str:
        """Baixa o áudio de um vídeo gravado, trocando de jeito se o YouTube barrar."""
        def prontos():
            return [p for p in glob.glob(os.path.join(pasta, "audio.*"))
                    if not p.endswith((".part", ".ytdl", ".json", ".tmp")) and ".part-Frag" not in p]
        if prontos():
            return prontos()[0]
        ultimo = ""
        for rodada in range(2):
            for passo in range(len(self.ordem)):
                for tentativa in range(3):
                    cmd = [self.ytdlp, "--no-warnings", "--no-playlist", "--retries", "20",
                           "--fragment-retries", "20", "--continue", "-f", formato, *self.args(),
                           "-o", os.path.join(pasta, "audio.f%(format_id)s.%(ext)s"), url]
                    r = subprocess.run(cmd, stderr=subprocess.PIPE)
                    if r.returncode == 0 and prontos():
                        self.lembrar()
                        return prontos()[0]
                    ultimo = r.stderr.decode("utf-8", "replace")
                    if tipo_erro_yt(ultimo) == "rede" and tentativa < 2:
                        avisar("   (a internet oscilou; continuando o download em 15 s...)")
                        time.sleep(15)
                        continue
                    break
                self.ultimo_tipo = tipo_erro_yt(ultimo)
                if self.ultimo_tipo == "definitivo":
                    raise RuntimeError(explicar_erro_ytdlp(ultimo))
                novo = self.trocar()
                if passo + 1 < len(self.ordem):
                    avisar(f"   (o download foi barrado: {resumo_erro_yt(ultimo)}; tentando {novo}...)")
            if rodada == 0 and self.pode_atualizar and not self.atualizado_agora \
                    and atualizar_ytdlp(self.ytdlp, self.dados, forcar=True):
                self.atualizado_agora = True
                avisar("   (tentando de novo com o yt-dlp novo)")
                continue
            break
        msg = explicar_erro_ytdlp(ultimo)
        if not self.cookies and "tce cookies" not in msg:
            msg += " Para resolver de vez: tce cookies"
        raise RuntimeError(msg)


def info_de_json(j: dict, url: str) -> dict:
    return {
        "id": j.get("id") or hashlib.sha1(url.encode()).hexdigest()[:11],
        "titulo": j.get("title") or j.get("fulltitle") or url,
        "canal": j.get("channel") or j.get("uploader") or "",
        "duracao": j.get("duration"),
        "status": j.get("live_status") or ("is_live" if j.get("is_live") else "not_live"),
        "data": j.get("upload_date") or j.get("release_date") or "",
        "inicio_live": j.get("release_timestamp") or j.get("timestamp"),
        "url": j.get("webpage_url") or url,
        "youtube": j.get("extractor_key", "").lower().startswith("youtube") or "youtu" in url,
    }


def info_basica_youtube(url: str) -> dict:
    """Título e canal pelo oEmbed do YouTube (não pede login nem idade). Plano B para a
    live começar mesmo quando o yt-dlp é barrado na hora de ler os dados do vídeo."""
    vid = id_youtube(url)
    link = f"https://www.youtube.com/watch?v={vid}" if vid else url
    titulo = canal = ""
    try:
        q = urllib.parse.urlencode({"url": link, "format": "json"})
        req = urllib.request.Request(f"https://www.youtube.com/oembed?{q}",
                                     headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "pt-BR"})
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        titulo, canal = str(j.get("title") or ""), str(j.get("author_name") or "")
    except Exception:
        pass
    # link de canal (…/@canal/live) sem o código do vídeo: a data entra na chave, senão a
    # live da semana seguinte cairia na sessão (já concluída) da semana anterior
    return {"id": vid or hashlib.sha1(f"{url}|{time.strftime('%Y%m%d')}".encode()).hexdigest()[:11],
            "titulo": titulo or f"Live do YouTube {time.strftime('%d-%m-%Y %Hh%M')}",
            "canal": canal, "duracao": None, "status": "is_live", "data": time.strftime("%Y%m%d"),
            "inicio_live": None, "url": link, "youtube": True}


_DICA_IDADE = [0.0]


def dica_idade() -> None:
    """Explica como resolver a confirmação de idade (no máximo a cada 10 minutos)."""
    if time.time() - _DICA_IDADE[0] < 600:
        return
    _DICA_IDADE[0] = time.time()
    outra = ("abra outra janela do Prompt de Comando" if WINDOWS else
             "abra OUTRA sessão do Termux (deslize da esquerda > NEW SESSION)")
    avisar(">> ATENÇÃO: o YouTube está pedindo confirmação de IDADE (login) para esta live.")
    avisar(f"   Sem a sua conta isso não passa. Sem parar esta gravação, {outra}")
    avisar("   e rode: tce cookies   — assim que terminar, eu uso a conta sozinho.")


def youtube_de(a) -> YouTube:
    return YouTube(a.ytdlp, a.dados, getattr(a, "cookies", "") or cookies_padrao(),
                   atualizar=not getattr(a, "sem_atualizar", False))


class Captura(threading.Thread):
    """Grava o áudio da live (yt-dlp -> ffmpeg -> PCM em disco), reconectando se cair."""

    def __init__(self, url: str, pcm: str, yt: YouTube, ffmpeg: str, formato: str,
                 log: str, eventos: str, espera_maxima: float = 1800):
        super().__init__(daemon=True)
        self.url, self.pcm, self.yt, self.ffmpeg = url, pcm, yt, ffmpeg
        self.formato, self.log, self.eventos = formato, log, eventos
        self.espera_maxima = espera_maxima
        self.parar = threading.Event()
        self.ativa = True
        self.procs: list[subprocess.Popen] = []
        self.ultimo_dado = time.time()
        self.recebendo = False
        self.erro = None
        self.lock = threading.Lock()
        self.painel = None          # o painel mostra "reconectando..." enquanto isso
        self.trocas = 0

    def _aviso_painel(self, texto: str) -> None:
        if self.painel is not None:
            try:
                self.painel.atualizar(aviso_conexao=texto)
            except Exception:
                pass

    def segundos_gravados(self) -> float:
        try:
            return os.path.getsize(self.pcm) / BPS
        except OSError:
            return 0.0

    def _evento(self, msg: str) -> None:
        with open(self.eventos, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": self.segundos_gravados(), "msg": msg,
                                "hora": time.strftime("%H:%M:%S")}, ensure_ascii=False) + "\n")

    def matar(self) -> None:
        with self.lock:
            for p in self.procs:
                try:
                    if WINDOWS:
                        raise OSError
                    os.killpg(p.pid, signal.SIGTERM)
                except Exception:
                    try:
                        p.terminate()
                    except Exception:
                        pass

    def _iniciar(self, log):
        # Sem "--wait-for-video": com ele o yt-dlp transforma o "confirme que não é um robô"
        # em simples aviso e fica esperando para sempre, sem nunca devolver o controle (a
        # captura não conseguia trocar de jeito). A espera da live que ainda não começou é
        # feita aqui fora (ver live_nao_comecou).
        self.ultimo_dado = time.time()
        self.tentando = True
        y = subprocess.Popen(
            [self.yt.ytdlp, "--no-playlist", "--no-part", "--quiet",
             "--hls-use-mpegts", "--retries", "10",
             "--fragment-retries", "10", *self.yt.args(), "-f", self.formato, "-o", "-", self.url],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
            **SESSAO_PROPRIA)
        f = subprocess.Popen(
            [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
             "-i", "pipe:0", "-vn", "-ac", "1", "-ar", str(TAXA),
             "-acodec", "pcm_s16le", "-f", "s16le", "pipe:1"],
            stdin=y.stdout, stdout=subprocess.PIPE, stderr=log, **SESSAO_PROPRIA)
        y.stdout.close()
        with self.lock:
            self.procs = [y, f]
        return f

    def _ultimo_erro_log(self) -> str:
        """A linha mais útil do que a última tentativa escreveu no log: o motivo dado pelo
        YouTube, se houver (mensagens de tentativas antigas não contam)."""
        try:
            with open(self.log, "rb") as f:
                f.seek(max(getattr(self, "_log_ini", 0), os.path.getsize(self.log) - 6000))
                linhas = [l.strip() for l in f.read().decode("utf-8", "replace").splitlines() if l.strip()]
        except OSError:
            return ""
        for l in reversed(linhas[-12:]):
            b = l.lower()
            if "sign in" in b or "confirm you" in b or "http error" in b or "try again later" in b:
                return l
        # a mensagem do yt-dlp (ERROR: ...), não a do ffmpeg que só reclama do cano vazio
        for l in reversed(linhas[-12:]):
            if l.startswith("ERROR:") or "[youtube]" in l:
                return l
        return linhas[-1] if linhas else ""

    def _mostrar_espera(self) -> None:
        agora = time.time()
        if agora - getattr(self, "_quando_espera", 0) > 300:
            self._quando_espera = agora
            avisar("   (a live ainda não começou; fico esperando e começo sozinho quando entrar no ar)")
        self._aviso_painel("a live ainda não começou: começo sozinho quando entrar no ar")

    def _mostrar_erro_log(self, linha: str) -> None:
        """Diz (no máximo 1 vez por minuto, sem alarde) que ainda está tentando conectar."""
        agora = time.time()
        if agora - getattr(self, "_quando_erro", 0) > 60:
            self._quando_erro = agora
            motivo = f" ({resumo_erro_yt(linha)})" if linha else ""
            avisar(f"   (o YouTube ainda não liberou o áudio{motivo}; continuo tentando sozinho, de vários jeitos)")
            b = (linha or "").lower()
            if not self.yt.cookies and ("confirm your age" in b or "inappropriate" in b or "age-restricted" in b):
                dica_idade()
                self._aviso_painel("o YouTube pede confirmação de idade: rode 'tce cookies' em outra sessão "
                                   "do Termux (a gravação continua tentando)")
            else:
                self._aviso_painel("conectando ao YouTube… (tentando de vários jeitos, sozinho)")

    def _vigia(self) -> None:
        """Se a live travar (sem áudio por 2 min), ou uma tentativa de conectar ficar 3 min
        sem trazer nada, derruba a conexão para tentar de novo (ou de outro jeito)."""
        while self.ativa and not self.parar.is_set():
            time.sleep(10)
            parado = time.time() - self.ultimo_dado
            if (self.recebendo and parado > 120) or (getattr(self, "tentando", False)
                                                     and not self.recebendo and parado > 180):
                self.recebendo = False
                self.matar()

    def run(self) -> None:
        threading.Thread(target=self._vigia, daemon=True).start()
        sem_audio_desde = None
        falhas = 0
        try:
            tamanho = os.path.getsize(self.pcm) if os.path.exists(self.pcm) else 0
            if tamanho % 2:
                with open(self.pcm, "r+b") as fp:
                    fp.truncate(tamanho - 1)
            with open(self.pcm, "ab") as saida, open(self.log, "ab") as log:
                while not self.parar.is_set():
                    log.flush()
                    try:
                        self._log_ini = os.path.getsize(self.log)
                    except OSError:
                        self._log_ini = 0
                    ff = self._iniciar(log)
                    recebeu = 0
                    esperando = ""
                    while True:
                        d = ff.stdout.read(BPS)
                        if not d:
                            break
                        if len(d) % 2:
                            d = d[:-1]
                        saida.write(d)
                        saida.flush()
                        if not recebeu and getattr(self, "_quando_erro", 0):
                            self._quando_erro = 0
                            avisar("   (conectado à live)")
                            self._aviso_painel("")
                        recebeu += len(d)
                        self.ultimo_dado = time.time()
                        self.recebendo = True
                    self.recebendo = False
                    self.tentando = False
                    self.matar()
                    for p in self.procs:
                        try:
                            p.wait(timeout=15)
                        except Exception:
                            pass
                    if self.parar.is_set():
                        break
                    if recebeu:
                        falhas = 0
                        self.yt.lembrar()
                    else:
                        falhas += 1
                        linha = self._ultimo_erro_log()
                        esperando = live_nao_comecou(linha)
                        if esperando:
                            self._mostrar_espera()
                        else:
                            self._mostrar_erro_log(linha)
                        if self.yt.cookies_novos():
                            avisar("   (achei a sua conta do YouTube; tentando com ela)")
                            falhas = 0
                        # barrado pelo YouTube: tenta logo outro jeito (na rede ruim, insiste no mesmo;
                        # mas "sem rede" pela IPv4/IPv6 forçada é esse jeito que não serve aqui)
                        elif esperando == "certo":
                            pass          # a live foi anunciada e ainda não começou: só esperar
                        elif (tipo_erro_yt(linha) == "bloqueio" or self.yt.ordem[self.yt.i][0] in ("ipv4", "ipv6")) \
                                and len(self.yt.ordem) > 1:
                            avisar(f"   (tentando conectar {self.yt.trocar()})")
                            falhas = 0
                            self.trocas += 1
                            # já tentou todos os jeitos: atualiza o yt-dlp (o YouTube muda e ele acompanha)
                            if self.trocas >= len(self.yt.ordem) and self.yt.pode_atualizar \
                                    and not self.yt.atualizado_agora:
                                self.yt.atualizado_agora = True
                                if atualizar_ytdlp(self.yt.ytdlp, self.yt.dados, forcar=True):
                                    avisar("   (yt-dlp atualizado; tentando de novo)")
                    estado = self.yt.status_live(self.url)
                    if estado in ("was_live", "post_live", "not_live"):
                        # confere de novo antes de encerrar: um erro do YouTube não pode
                        # derrubar a gravação no meio da sessão
                        for _ in range(2):
                            if self.parar.wait(10):
                                break
                            confirma = self.yt.status_live(self.url)
                            if confirma not in ("was_live", "post_live", "not_live"):
                                estado = confirma
                                break
                    if estado not in ("was_live", "post_live", "not_live"):
                        aguardando = not recebeu and (estado == "is_upcoming" or esperando)
                        if recebeu or aguardando:
                            sem_audio_desde = None   # esperar a live começar não conta no limite
                        elif sem_audio_desde is None:
                            sem_audio_desde = time.time()
                        if sem_audio_desde and time.time() - sem_audio_desde > self.espera_maxima:
                            minutos = int(self.espera_maxima // 60)
                            if os.path.getsize(self.pcm) > 0:
                                self.erro = (f"a live ficou {minutos} minutos sem áudio; encerrei a gravação "
                                             "(o texto até aqui está salvo)")
                            else:
                                self.erro = (f"não foi possível conectar à live por {minutos} minutos: "
                                             + explicar_erro_ytdlp(self._ultimo_erro_log()))
                            break
                        if recebeu:
                            self._evento("a conexão com a live caiu e foi retomada; pode faltar um trecho aqui")
                        self.parar.wait(30 if aguardando else 5)
                        continue
                    break   # was_live / post_live / not_live: a live terminou
        except Exception as e:  # pragma: no cover
            self.erro = str(e)
        finally:
            self.ativa = False


# ----------------------------------------------------------------------------
# pauta: avisa quando um processo da pauta é mencionado
# ----------------------------------------------------------------------------

_UNIDADES = {"zero": 0, "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5,
             "seis": 6, "sete": 7, "oito": 8, "nove": 9}
_DEZ_A_DEZENOVE = {"dez": 10, "onze": 11, "doze": 12, "treze": 13, "quatorze": 14, "catorze": 14,
                   "quinze": 15, "dezesseis": 16, "dezasseis": 16, "dezessete": 17, "dezassete": 17,
                   "dezoito": 18, "dezenove": 19, "dezanove": 19}
_DEZENAS = {"vinte": 20, "trinta": 30, "quarenta": 40, "cinquenta": 50, "cincoenta": 50,
            "sessenta": 60, "setenta": 70, "oitenta": 80, "noventa": 90}
_CENTENAS = {"cem": 100, "cento": 100, "duzentos": 200, "duzentas": 200, "trezentos": 300,
             "trezentas": 300, "quatrocentos": 400, "quatrocentas": 400, "quinhentos": 500,
             "quinhentas": 500, "seiscentos": 600, "seiscentas": 600, "setecentos": 700,
             "setecentas": 700, "oitocentos": 800, "oitocentas": 800, "novecentos": 900,
             "novecentas": 900}


def sem_acento(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto or "")
                   if not unicodedata.combining(c)).lower()


def _valor_palavra(p: str):
    """(valor, casa): casa 100 = centena, 10 = dezena, 1 = unidade/10-19, 1000 = mil."""
    if p in _CENTENAS:
        return _CENTENAS[p], 100
    if p in _DEZENAS:
        return _DEZENAS[p], 10
    if p in _DEZ_A_DEZENOVE:
        return _DEZ_A_DEZENOVE[p], 1
    if p in _UNIDADES:
        return _UNIDADES[p], 1
    if p == "mil":
        return 1000, 1000
    return None


def extenso_para_digitos(texto: str) -> str:
    """'dois mil trezentos e quarenta e cinco barra dois mil e vinte e cinco' ->
    '2345 barra 2025'. Espera texto já sem acento e minúsculo. Números ditos
    algarismo por algarismo ('dois três quatro') viram '2 3 4' (emendados depois)."""
    tokens = re.findall(r"[a-z]+|\d+|[^a-z\d]", texto)
    n = len(tokens)

    def proximo_numero(k):
        """Índice da próxima palavra de número depois de ' ' ou ' e ', ou None."""
        if k + 1 < n and tokens[k] == " " and _valor_palavra(tokens[k + 1]) is not None:
            return k + 1
        if k + 3 < n and tokens[k] == " " and tokens[k + 1] == "e" and tokens[k + 2] == " " \
                and _valor_palavra(tokens[k + 3]) is not None:
            return k + 3
        return None

    saida: list[str] = []
    i = 0
    while i < n:
        if _valor_palavra(tokens[i]) is None or (
                tokens[i] in ("um", "uma") and proximo_numero(i + 1) is None):  # "um processo"
            saida.append(tokens[i])
            i += 1
            continue
        total = grupo = 0
        casa_ant = 10 ** 6
        if tokens[i] == "mil" and len(saida) >= 2 and saida[-1] == " " and saida[-2].isdigit() \
                and len(saida[-2]) <= 3:      # "2 mil" (o Whisper mistura algarismo e extenso)
            grupo = int(saida[-2])
            del saida[-2:]
        j, fim = i, i
        while True:
            valor, casa = _valor_palavra(tokens[j])
            if casa == 1000:
                if total:
                    break
                total, grupo, casa_ant = (grupo or 1) * 1000, 0, 1000
            elif casa < casa_ant:
                grupo += valor
                casa_ant = casa
            else:
                break
            fim = j + 1
            prox = proximo_numero(j + 1)
            if prox is None:
                break
            j = prox
        saida.append(str(total + grupo))
        i = fim
    return "".join(saida)


def numero_limpo(s: str) -> str:
    s = re.sub(r"\D", "", s or "").lstrip("0")
    return s or "0"


_ATOS_NORMATIVOS = re.compile(r"\b(lei|leis|decreto|resolu\w*|portaria|instru\w* normativa|in|emenda|"
                              r"lc|acordao|acord\w+|parecer|sumula|of[ií]cio|edital|contrato|convenio)\b")


def extrair_pauta(texto: str) -> list[dict]:
    """Acha os processos (número/ano) num texto de pauta, com a descrição de cada um."""
    itens: dict[str, dict] = {}
    linhas = [l.strip() for l in re.split(r"\n\s*\n|\r?\n", texto or "")]
    for n, linha in enumerate(linhas):
        if not linha:
            continue
        base = sem_acento(linha)
        for m in re.finditer(r"(?<![\d/.,])(\d{1,3}(?:\.\d{3})+|\d{1,7})\s*/\s*((?:19|20)\d{2})(?!\d)", linha):
            antes = base[max(0, m.start() - 40):m.start()]
            if "proc" not in antes and _ATOS_NORMATIVOS.search(base[max(0, m.start() - 25):m.start()]):
                continue
            num, ano = numero_limpo(m.group(1)), m.group(2)
            if len(num) < 2:
                continue
            chave = f"{num}/{ano}"
            # descrição: a linha do processo e, se for curta, a seguinte
            desc = linha
            if len(desc) < 60 and n + 1 < len(linhas) and linhas[n + 1] and not re.search(r"\d+\s*/\s*\d{4}", linhas[n + 1]):
                desc += " " + linhas[n + 1]
            desc = re.sub(r"\s+", " ", desc).strip()
            relator = re.search(r"\bRelator[a]?\s*:?\s*(?:o |a )?(?:Conselheir[oa](?:[- ]Substitut[oa])?\s+)?"
                                r"([A-ZÁ-Ú][\wÀ-ú.]*(?:\s+(?:d[aeo]s?\s+)?[A-ZÁ-Ú][\wÀ-ú.]*){0,5})", desc)
            municipio = re.search(r"(?:Prefeitura(?: Municipal)?|C[âa]mara(?: Municipal)?|Munic[íi]pio|"
                                  r"Fundo Municipal [^.;,]{0,40}?)\s+de\s+([A-ZÁ-Ú][\wÀ-ú'-]+"
                                  r"(?:\s+(?:d[aeo]s?\s+)?[A-ZÁ-Ú][\wÀ-ú'-]+){0,3})", desc)
            nomes = []
            for r in re.finditer(r"(?:Respons[áa]ve(?:l|is)|Interessad[oa]s?|Recorrentes?|Denunciantes?|"
                                 r"Denunciad[oa]s?|Representad[oa]s?|Gestor(?:a|es)?|Ordenador(?:a)? de despesas?)"
                                 r"\s*:\s*([^.;\n(]+)", desc):
                for nome in re.split(r",|\s+e\s+", r.group(1)):
                    nome = nome.strip(" -–")
                    if len(nome.split()) >= 2 and nome[:1].isupper():
                        nomes.append(nome[:60])
            if chave not in itens:
                itens[chave] = {"num": num, "ano": ano, "rotulo": f"{m.group(1)}/{ano}", "nomes": nomes[:6],
                                "desc": desc[:260], "relator": relator.group(1).strip(" .") if relator else "",
                                "municipio": municipio.group(1).strip() if municipio else "",
                                "mencoes": []}
    return list(itens.values())


def _candidatos_numero(norm: str):
    """Números do texto (já com extenso convertido): corridas de dígitos e emendas de
    corridas vizinhas ('23 45' -> 2345, '2.345' -> 2345). Devolve (valor, início, fim)."""
    corridas = [(m.group(), m.start(), m.end()) for m in re.finditer(r"\d+", norm)]
    for a in range(len(corridas)):
        valor, ini, fim = corridas[a][0], corridas[a][1], corridas[a][2]
        yield numero_limpo(valor), ini, fim
        for b in range(a + 1, min(a + 6, len(corridas))):
            entre = norm[corridas[b - 1][2]:corridas[b][1]]
            if not re.fullmatch(r"[ .\-]{1,2}", entre):
                break
            valor += corridas[b][0]
            fim = corridas[b][2]
            yield numero_limpo(valor), ini, fim


def _ano_depois(norm: str, fim: int) -> tuple[str | None, int]:
    """Ano dito logo depois do número ('/2025', 'barra 25', 'de 2025'). Devolve (ano, onde acaba)."""
    depois = norm[fim:fim + 40]
    m = re.match(r"\s*(?:/|barra|-|traco|,)?\s*(?:(?:do|de) )?(?:ano (?:de )?)?(\d{4}|\d{2})(?!\d)(?![.,]\d)", depois)
    if not m:
        return None, fim
    a = m.group(1)
    if len(a) == 2:
        resto = depois[m.end():]
        barra = re.match(r"\s*(/|barra|-|traco)", depois)
        data = re.match(r"\s*(de|/)\s*(janeiro|fevereiro|marco|abril|maio|junho|julho|agosto|setembro|"
                        r"outubro|novembro|dezembro|\d)", resto)
        if data or not (barra or 10 <= int(a) <= (time.localtime().tm_year % 100) + 1):
            return None, fim      # "2345 de 25 de novembro" é data, não ano
        a = "20" + a
    return (a, fim + m.end()) if a.startswith(("19", "20")) else (None, fim)


_ORDEM_FORCA = {"talvez": 1, "provavel": 2, "forte": 3}
_PARTICULAS = {"de", "da", "do", "das", "dos", "e"}


def _parecido(a: str, b: str) -> bool:
    """Números que diferem em 1 algarismo (trocado, faltando, sobrando) ou com 2 vizinhos invertidos."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        dif = [i for i in range(len(a)) if a[i] != b[i]]
        return len(dif) == 1 or (len(dif) == 2 and dif[1] == dif[0] + 1
                                 and a[dif[0]] == b[dif[1]] and a[dif[1]] == b[dif[0]])
    curto, longo = (a, b) if len(a) < len(b) else (b, a)
    return any(longo[:i] + longo[i + 1:] == curto for i in range(len(longo)))


def juntar_milhares(norm: str) -> str:
    """'2 mil 345' / '2000 345' / '2 mil e 25' -> '2345' / '2025' (jeitos do Whisper escrever)."""
    norm = re.sub(r"(?<![\d.])(\d{1,3}) mil(?: e)? (\d{1,3})(?![\d.])",
                  lambda m: str(int(m.group(1)) * 1000 + int(m.group(2))), norm)
    norm = re.sub(r"(?<![\d.])(\d{1,3}) mil(?![\w])", lambda m: str(int(m.group(1)) * 1000), norm)
    return re.sub(r"(?<![\d.])(\d{1,3})000(?: e)? (\d{1,3})(?![\d.])",
                  lambda m: str(int(m.group(1)) * 1000 + int(m.group(2))), norm)


def _cita_nomes(base: str, it: dict) -> bool:
    """O trecho cita o município ou o responsável deste item da pauta?"""
    for nome in [it.get("municipio", "")] + list(it.get("nomes") or []):
        partes = [p for p in sem_acento(nome).split() if p not in _PARTICULAS]
        if not partes or (len(partes) == 1 and len(partes[0]) < 5):
            continue
        if len(partes) == 1:
            padrao = r"\b" + re.escape(partes[0]) + r"\b"
        else:   # duas palavras seguidas do nome (as primeiras ou as últimas)
            liga = r"(?:\s+(?:de|da|do|das|dos|e))?\s+"
            padrao = "|".join(r"\b" + re.escape(x) + liga + re.escape(y) + r"\b"
                              for x, y in {(partes[0], partes[1]), (partes[-2], partes[-1])})
        if re.search(padrao, base):
            return True
    return False


class Pauta:
    """Lista de processos da sessão e as menções a cada um durante a transcrição."""

    def __init__(self, arquivo: str):
        self.arquivo = arquivo
        self.itens: list[dict] = []
        self.salva_em = 0.0
        self.lock = threading.Lock()
        self.cauda = ""            # fim do texto anterior (número partido entre dois blocos)
        self.cauda_t = 0.0
        self._mtime = 0.0
        # só a live grava no arquivo onde cada processo foi citado; as outras transcrições
        # guardam isso só na memória (não apagam nem misturam as citações da live)
        self.guardar_mencoes = True
        self._carregar()

    def _carregar(self) -> None:
        dados = ler_json(self.arquivo, None) if self.arquivo else None
        if isinstance(dados, dict):
            self.itens = [it for it in (dados.get("itens") or []) if isinstance(it, dict) and it.get("num")]
            for it in self.itens:
                it.setdefault("mencoes", [])
                it.setdefault("ano", "")
                it.setdefault("rotulo", f"{it['num']}/{it['ano']}")
                it.setdefault("desc", it["rotulo"])
            self.salva_em = float(dados.get("salva_em") or 0)
        try:
            self._mtime = os.path.getmtime(self.arquivo) if self.arquivo else 0.0
        except OSError:
            self._mtime = 0.0

    def recarregar_se_mudou(self) -> bool:
        """A pauta foi trocada por outro comando (ex.: 'tce pauta' em outra sessão do Termux)?"""
        try:
            mtime = os.path.getmtime(self.arquivo) if self.arquivo else 0.0
        except OSError:
            return False
        if not mtime or mtime == self._mtime:
            return False
        dados = ler_json(self.arquivo, None)
        novos = [(str(it.get("num")), str(it.get("ano", ""))) for it in (dados or {}).get("itens") or []
                 if isinstance(it, dict) and it.get("num")] if isinstance(dados, dict) else None
        with self.lock:
            if novos is not None and novos == [(it["num"], it["ano"]) for it in self.itens]:
                self._mtime = mtime   # a mesma pauta (só anotaram citações): mantém as daqui
                return False
            self.itens = []
            self._carregar()
            self.cauda = ""
        return True

    def recente(self, dias: float = 7) -> bool:
        return bool(self.itens) and time.time() - self.salva_em < dias * 86400

    def definir(self, texto: str) -> int:
        """Troca a pauta. Texto sem nenhum processo não apaga a pauta que já estava salva."""
        novos = extrair_pauta(texto)
        if not novos:
            return 0
        with self.lock:
            self.itens = novos
            self.salva_em = time.time()
            self.cauda = ""
            self._salvar()
            return len(self.itens)

    def limpar(self) -> None:
        with self.lock:
            self.itens = []
            self.salva_em = time.time()
            self._salvar()

    def zerar_mencoes(self) -> None:
        with self.lock:
            for it in self.itens:
                it["mencoes"] = []
            self.cauda = ""
            if self.itens and self.guardar_mencoes:
                self._salvar()

    def _salvar(self) -> None:
        if self.arquivo:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self.arquivo)), exist_ok=True)
                itens = self.itens if self.guardar_mencoes else [{**it, "mencoes": []} for it in self.itens]
                salvar_json(self.arquivo, {"itens": itens, "salva_em": self.salva_em})
                self._mtime = os.path.getmtime(self.arquivo)
            except OSError as e:
                avisar(f"   (não consegui salvar a pauta em {self.arquivo}: {e})")

    def analisar(self, pars) -> list[dict]:
        """Procura os processos da pauta nos parágrafos [(t, texto)]. Devolve os avisos novos.

        Pensado para fala enrolada e erro de transcrição: aceita o número com um
        algarismo trocado/faltando/sobrando (ou dois vizinhos invertidos), dito em
        pedaços ('vinte e três quarenta e cinco'), por extenso ou com o ano de vários
        jeitos ('/2025', 'barra 25', 'de 2025'); o nome do município e do responsável
        reforçam a pista."""
        avisos = []
        with self.lock:
            if not self.itens:
                return avisos
            for t, tx in pars:
                if tx.startswith("["):
                    continue
                if self.cauda and t - self.cauda_t > 240:
                    self.cauda = ""   # muito tempo depois (queda, pausa): não junta com a fala nova
                junto = (self.cauda + " " + tx) if self.cauda else tx
                fronteira = (len(juntar_milhares(extenso_para_digitos(sem_acento(self.cauda))))
                             if self.cauda else 0)
                norm = juntar_milhares(extenso_para_digitos(sem_acento(junto)))
                pontos: dict[int, tuple[int, str]] = {}     # id(item) -> (pontos, tipo)
                encontrados = []                            # (item, pontos, tipo, início, fim)
                for valor, ini, fim in _candidatos_numero(norm):
                    ano, fim_trecho = _ano_depois(norm, fim)
                    if fim_trecho <= fronteira + 1:
                        continue          # inteiro no bloco anterior: já analisado
                    perto = "process" in norm[max(0, ini - 70):ini] or "item" in norm[max(0, ini - 25):ini]
                    moeda = bool(re.search(r"r\$\s*$", norm[max(0, ini - 6):ini])
                                 or re.match(r"\s*(,\d\d\b|reais|mil reais|por cento|%)", norm[fim:fim + 14]))
                    tem_exato = any(valor == it["num"] for it in self.itens)
                    if re.match(r"\s*processos\b", norm[fim:fim + 12]):
                        continue          # "julgou 2345 processos" é contagem
                    for it in self.itens:
                        num = it["num"]
                        if valor == num:
                            tipo = "exato"
                        elif not tem_exato and len(num) >= 4 and len(valor) >= 3 and _parecido(valor, num):
                            tipo = "parecido"
                        else:
                            continue
                        if ano == it["ano"]:
                            p = 3 if tipo == "exato" else 2
                        elif moeda:
                            p = 0
                        elif not ano:
                            if tipo == "exato":
                                p = 2 if perto else (1 if len(num) >= 4 else 0)
                            else:
                                p = 1 if perto else 0
                        else:             # ano diferente: pode ser o ano mal ouvido
                            p = (2 if perto else 1) if tipo == "exato" and len(num) >= 4 else 0
                        if p:
                            encontrados.append((it, p, tipo, ini, fim))
                # um número que bate exato com um item da pauta não serve de "parecido" para outro
                exatos = [(a, b) for _, _, tipo, a, b in encontrados if tipo == "exato"]
                for it, p, tipo, a, b in encontrados:
                    if tipo == "parecido" and any(a < y and x < b for x, y in exatos):
                        continue
                    if p > pontos.get(id(it), (0, ""))[0]:
                        pontos[id(it)] = (p, tipo)
                base = sem_acento(tx)
                por_id = {id(it): it for it in self.itens}
                for it in self.itens:
                    if _cita_nomes(base, it):
                        p, tipo = pontos.get(id(it), (0, "nome"))
                        pontos[id(it)] = (min(3, p + 1) if p else 1, tipo)
                for chave, (p, _) in pontos.items():
                    it = por_id[chave]
                    forca = {3: "forte", 2: "provavel", 1: "talvez"}[p]
                    ultima = it["mencoes"][-1] if it["mencoes"] else None
                    janela = 600 if forca == "talvez" else 300
                    if ultima and t - ultima["t"] < janela and _ORDEM_FORCA[ultima["forca"]] >= _ORDEM_FORCA[forca]:
                        continue
                    trecho = tx if len(tx) <= 240 else tx[:240] + "…"
                    m = {"t": t, "h": hms(t), "forca": forca, "trecho": trecho}
                    it["mencoes"].append(m)
                    avisos.append({**m, "rotulo": it["rotulo"], "num": it["num"], "ano": it["ano"],
                                   "desc": it["desc"], "curta": _desc_curta(it["desc"], 160),
                                   "relator": it.get("relator", ""),
                                   "municipio": it.get("municipio", "")})
                self.cauda = tx[-70:]
                self.cauda_t = t
            if avisos and self.guardar_mencoes:
                self._salvar()
        avisos.sort(key=lambda a: -_ORDEM_FORCA[a["forca"]])
        return avisos

    def resumo(self) -> list[dict]:
        with self.lock:
            return [{**{k: it.get(k) for k in ("num", "ano", "rotulo", "desc", "relator", "municipio")},
                     "curta": _desc_curta(it.get("desc", ""), 260),
                     "mencoes": [dict(m) for m in it.get("mencoes") or []]} for it in self.itens]


def texto_de_arquivo(caminho: str) -> str:
    """Lê o texto de uma pauta em .txt, .docx, .pdf (com pdftotext) ou .html."""
    ext = os.path.splitext(caminho)[1].lower()
    if ext == ".docx":
        import zipfile
        from html import unescape
        with zipfile.ZipFile(caminho) as z:
            xml = z.read("word/document.xml").decode("utf-8", "replace")
        xml = re.sub(r"</w:p>|<w:br[^>]*/>|<w:tab/>", "\n", xml)
        return unescape(re.sub(r"<[^>]+>", "", xml))
    if ext == ".pdf":
        exe = shutil.which("pdftotext")
        if not exe:
            raise RuntimeError("para ler PDF instale o pdftotext (Termux: pkg install poppler) "
                               "ou cole o texto da pauta no painel")
        r = subprocess.run([exe, "-layout", caminho, "-"], capture_output=True, timeout=120)
        return r.stdout.decode("utf-8", "replace")
    with open(caminho, "rb") as f:
        bruto = f.read().decode("utf-8", "replace")
    if ext in (".html", ".htm"):
        from html import unescape
        bruto = unescape(re.sub(r"<[^>]+>", "\n", bruto))
    return bruto


def arquivo_pauta(dados: str) -> str:
    return os.path.join(dados, "pauta.json")


FORCA_PAUTA = {"forte": "certeza alta", "provavel": "provável", "talvez": "talvez"}


def _desc_curta(desc: str, limite: int = 120) -> str:
    """A descrição do item sem o número do processo no começo."""
    d = re.sub(r"^\W*(?:\d+\s*[-.)]\s*)?(?:proc(?:esso)?\.?\s*(?:n[º°o.]*\s*)?)?[\d./]+\s*[-–—:,]*\s*", "",
               desc or "", flags=re.I)
    return d if len(d) <= limite else d[:limite].rsplit(" ", 1)[0] + "…"


def marca_pauta(av: dict) -> str:
    desc = _desc_curta(av.get("desc", ""))
    return (f"[PAUTA: processo {av['rotulo']} citado aqui ({FORCA_PAUTA[av['forca']]})"
            + (f" — {desc}" if desc else "") + "]")


def com_marcas_pauta(pars, avisos):
    """Põe a marca '[PAUTA: ...]' logo depois do parágrafo em que o processo foi citado."""
    marcas: dict[float, list[str]] = {}
    for av in avisos:
        if av["forca"] != "talvez":
            marcas.setdefault(av["t"], []).append(marca_pauta(av))
    if not marcas:
        return pars
    saida = []
    for t, tx in pars:
        saida.append((t, tx))
        saida.extend((t, m) for m in marcas.pop(t, []))
    return saida


def notificar_pauta(ativo: bool, av: dict, url_painel: str = "") -> None:
    """Notificação que aparece por cima do YouTube (precisa do app Termux:API)."""
    if not ativo or not _NOTIFICACAO_OK or not shutil.which("termux-notification"):
        return
    titulo = f"Processo {av['rotulo']} citado agora" + (" (provável)" if av["forca"] == "provavel" else "")
    texto = _desc_curta(av.get("desc", ""), 200) + (f"\nRelator(a): {av['relator']}" if av.get("relator") else "")
    cmd = ["termux-notification", "--id", f"tce-pauta-{av['num']}-{av['ano']}", "--title", titulo,
           "--content", texto or "Processo da pauta", "--priority", "high", "--vibrate", "400,200,400",
           "--sound", "--group", "tce-pauta"]
    if url_painel:
        cmd += ["--action", f"termux-open-url {url_painel}"]

    def enviar():
        try:
            subprocess.run(cmd, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    threading.Thread(target=enviar, daemon=True).start()


def anunciar_pauta(avisos, notif: bool = False, url_painel: str = "") -> None:
    for av in avisos:
        if av["forca"] == "talvez":
            avisar(f"   (pauta: talvez o processo {av['rotulo']} em {av['h']}; pista fraca)")
            continue
        forca = "CERTEZA ALTA" if av["forca"] == "forte" else "PROVÁVEL"
        avisar(f"\a\n>>> PAUTA ({forca}): processo {av['rotulo']} citado agora [{av['h']}]")
        desc = _desc_curta(av.get("desc", ""), 160)
        if desc:
            avisar(f"    {desc}")
        if av.get("relator"):
            avisar(f"    Relator(a): {av['relator']}")
        avisar("")
        notificar_pauta(notif, av, url_painel)


def resumo_pauta_txt(pauta) -> list[str]:
    """Lista, no fim do TXT, onde cada processo da pauta foi citado."""
    linhas = ["", LINHA, "PROCESSOS DA PAUTA (identificação automática pelo áudio; confira no vídeo):", ""]
    for it in pauta.resumo():
        ms = [m for m in it["mencoes"] if m["forca"] != "talvez"]
        fracas = [m for m in it["mencoes"] if m["forca"] == "talvez"]
        if ms:
            onde = "citado em " + ", ".join(f"{m['h']} ({FORCA_PAUTA[m['forca']]})" for m in ms[:10])
        elif fracas:
            onde = "talvez em " + ", ".join(m["h"] for m in fracas[:6]) + " (pista fraca)"
        else:
            onde = "não identificado no áudio"
        desc = _desc_curta(it.get("desc", ""), 90)
        linhas.append(f"  {it['rotulo']}: {onde}" + (f"\n      {desc}" if desc else ""))
    return linhas


def preparar_pauta(a, nova: bool, ao_vivo: bool = True) -> Pauta | None:
    """Carrega a pauta para esta transcrição. --pauta: auto (a salva, se recente),
    nao, ou um arquivo (.docx/.pdf/.txt) que vira a pauta salva."""
    opcao = str(getattr(a, "pauta", "auto") or "auto").strip()
    chave = sem_acento(opcao)
    if chave in ("nao", "0", "no", "off", "desligar"):
        return None
    pauta = Pauta(arquivo_pauta(a.dados))
    pauta.guardar_mencoes = ao_vivo
    if chave not in ("auto", "sim", "1", "s", "yes", "on"):
        caminho = os.path.abspath(os.path.expanduser(opcao))
        try:
            if not pauta.definir(texto_de_arquivo(caminho)):
                avisar(f"   (não achei números de processo em {caminho})")
        except Exception as e:  # noqa: BLE001 - um arquivo ruim não pode parar a live
            avisar(f"   (não consegui ler a pauta {caminho}: {e})")
    elif pauta.itens and chave == "auto" and not pauta.recente(7):
        quando = time.strftime("%d/%m", time.localtime(pauta.salva_em))
        avisar(f">> A pauta salva é de {quando} (antiga); não vou usar. Mande a de hoje pelo painel "
               "(botão Pauta) ou: tce pauta ARQUIVO")
        pauta.itens = []          # só nesta execução; o arquivo fica como está
    if pauta.itens:
        if nova:
            pauta.zerar_mencoes()
        quando = time.strftime("%d/%m às %H:%M", time.localtime(pauta.salva_em))
        avisar(f">> Pauta: {len(pauta.itens)} processo(s) (salva em {quando}). Aviso quando cada um for citado.")
    return pauta


def cmd_pauta(a) -> int:
    pauta = Pauta(arquivo_pauta(a.dados))
    if a.limpar:
        pauta.limpar()
        avisar(">> Pauta apagada.")
        return 0
    if a.arquivo or not a.mostrar:
        if a.arquivo == "-" or (not a.arquivo and not sys.stdin.isatty()):
            texto = sys.stdin.read()
        elif a.arquivo:
            caminho = os.path.abspath(os.path.expanduser(a.arquivo))
            if not os.path.isfile(caminho):
                erro(f"arquivo não encontrado: {caminho}")
                return 1
            try:
                texto = texto_de_arquivo(caminho)
            except (RuntimeError, OSError, KeyError, ValueError) as e:
                erro(f"não consegui ler a pauta: {e}")
                return 1
        else:
            avisar("Cole o texto da pauta (ou só os números, ex.: 2345/2025) e, no fim, uma linha só com FIM:")
            partes = []
            for linha in sys.stdin:
                if linha.strip().upper() == "FIM":
                    break
                partes.append(linha)
            texto = "".join(partes)
        texto = re.split(r"(?im)^\s*FIM\s*$", texto, maxsplit=1)[0]   # a linha FIM encerra a colagem
        n = pauta.definir(texto)
        if not n:
            avisar(">> Não achei nenhum número de processo (formato 1234/2026) nesse texto.")
            return 1
        avisar(f">> Pauta salva: {n} processo(s). Na próxima live o TCE avisa quando cada um for citado.")
    if not pauta.itens:
        avisar("Nenhuma pauta salva. Para salvar: tce pauta ARQUIVO (docx, pdf ou txt), ou cole no painel.")
        return 0
    for it in pauta.itens:
        extra = f" · Relator: {it['relator']}" if it.get("relator") else ""
        mencoes = ", ".join(m["h"] for m in it.get("mencoes", []))
        avisar(f"  {it['rotulo']:>14}  {it['desc'][:90]}{extra}" + (f"  [citado: {mencoes}]" if mencoes else ""))
    return 0


# ----------------------------------------------------------------------------
# painel no navegador (acompanhar a transcrição ao vivo)
# ----------------------------------------------------------------------------

PAINEL_HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>TCE Transcritor</title>
<style>
:root{--fundo:#f6f7f9;--cartao:#fff;--texto:#14181f;--suave:#5b6472;--linha:#e3e6eb;--marca:#0b5cad;
--vivo:#d92d20;--ok:#11823b;--atencao:#b54708;--destaque:#fff3c4;--alerta:#fff7e0;--alerta-borda:#f5b400;
--tam:19px;--barra:#ffffffee;--sombra:0 6px 24px #0003}
@media (prefers-color-scheme:dark){:root{--fundo:#0f141b;--cartao:#161c25;--texto:#e8ecf2;--suave:#98a2b3;
--linha:#273142;--marca:#6cb2ff;--vivo:#ff5a4f;--ok:#4cc38a;--atencao:#f5a524;--destaque:#4a3f10;
--alerta:#2b2410;--alerta-borda:#d9a400;--barra:#161c25ee;--sombra:0 6px 24px #0008}}
*{box-sizing:border-box}
html,body{margin:0;background:var(--fundo);color:var(--texto);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans",sans-serif;-webkit-text-size-adjust:100%}
button{font:inherit;cursor:pointer}
header{position:sticky;top:0;z-index:5;background:var(--barra);backdrop-filter:blur(8px);
border-bottom:1px solid var(--linha);padding:10px 16px 8px}
.linha1{display:flex;align-items:center;gap:10px;min-width:0}
.selo{flex:none;font-size:12px;font-weight:700;letter-spacing:.04em;padding:3px 8px;border-radius:999px;
background:var(--suave);color:#fff;text-transform:uppercase}
.selo.vivo{background:var(--vivo)}.selo.ok{background:var(--ok)}
.selo.vivo::before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:#fff;
margin-right:6px;vertical-align:1px;animation:pulsa 1.4s infinite}
@keyframes pulsa{50%{opacity:.25}}
h1{font-size:15px;font-weight:600;margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1;min-width:0}
#situacao{font-size:13px;color:var(--suave);margin-top:4px;min-height:1.2em}
#situacao b{color:var(--texto);font-variant-numeric:tabular-nums}
#alerta{display:none;margin:8px -4px 0;padding:10px 12px;border-radius:12px;background:var(--alerta);
border:2px solid var(--alerta-borda);box-shadow:var(--sombra)}
#alerta.pisca{animation:pisca 1s ease-in-out 3}
#alerta.fraco{border-style:dashed;box-shadow:none;background:var(--cartao)}
#alerta.compacto{padding:6px 10px;cursor:pointer}
#alerta.compacto .desc,#alerta.compacto .meta,#alerta.compacto .acoes{display:none}
#alerta.compacto .num{font-size:16px;margin:0}
#alerta.compacto .rotulo{font-size:11px}
@keyframes pisca{50%{transform:scale(1.02);border-color:var(--vivo)}}
#alerta .topo{display:flex;align-items:center;gap:8px}
#alerta .rotulo{font-size:12px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--atencao);flex:1}
#alerta .num{font-size:22px;font-weight:800;font-variant-numeric:tabular-nums;margin:2px 0}
#alerta .desc{font-size:14px;line-height:1.35;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
#alerta .meta{font-size:12.5px;color:var(--suave);margin-top:4px}
#alerta .acoes{display:flex;gap:8px;margin-top:8px}
#alerta .acoes button{border:1px solid var(--alerta-borda);background:transparent;color:var(--texto);
border-radius:8px;padding:6px 10px;font-size:14px}
#alerta .fecha{border:0;background:none;color:var(--suave);font-size:20px;line-height:1;padding:2px 6px}
#video{background:#000;position:sticky;top:var(--alt-cab,64px);z-index:4}
#video .caixa{position:relative;width:100%;max-width:900px;margin:0 auto;aspect-ratio:16/9;max-height:34vh}
#video iframe{position:absolute;inset:0;width:100%;height:100%;border:0}
#video .links{max-width:900px;margin:0 auto;display:flex;justify-content:flex-end;padding:2px 8px}
#video .links a{color:#bcd;font-size:12px}
main{max-width:900px;margin:0 auto;padding:12px 16px 120px}
.par{display:flex;gap:10px;padding:9px 0;border-bottom:1px solid var(--linha);font-size:var(--tam);line-height:1.55}
.par time{flex:none;font:12px/1 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--suave);
padding-top:calc(var(--tam)*.42);min-width:58px}
.par p{margin:0;overflow-wrap:anywhere}
.par.aviso p{color:var(--suave);font-style:italic;font-size:.85em}
.par.marca p{font-style:normal;font-weight:700;color:var(--atencao);font-size:.9em}
.par.citado{border-left:4px solid var(--alerta-borda);padding-left:8px;background:var(--alerta)}
.par.novo{animation:entra 2.4s ease-out}
.par.foco{animation:foco 2s ease-out}
@keyframes entra{from{background:var(--destaque)}}
@keyframes foco{from{background:var(--alerta-borda)}}
mark{background:var(--destaque);color:inherit;border-radius:3px;padding:0 1px}
#vazio{color:var(--suave);text-align:center;padding:48px 8px;font-size:16px;line-height:1.6}
#novos{position:fixed;left:50%;transform:translateX(-50%);bottom:78px;z-index:6;display:none;
background:var(--marca);color:#fff;border:0;border-radius:999px;padding:10px 16px;font-size:15px;box-shadow:var(--sombra)}
nav{position:fixed;left:0;right:0;bottom:0;z-index:5;background:var(--barra);backdrop-filter:blur(8px);
border-top:1px solid var(--linha);padding:8px 10px calc(8px + env(safe-area-inset-bottom))}
nav .dentro{max-width:900px;margin:0 auto;display:flex;gap:6px;align-items:center}
nav input{flex:1 1 60px;min-width:0;font-size:16px;padding:9px 10px;border-radius:10px;border:1px solid var(--linha);
background:var(--cartao);color:var(--texto)}
nav button,nav a.botao{flex:none;font-size:15px;min-width:40px;height:40px;padding:0 10px;border-radius:10px;
border:1px solid var(--linha);background:var(--cartao);color:var(--texto);text-decoration:none;
display:inline-flex;align-items:center;justify-content:center;gap:4px}
nav button[aria-pressed=true]{background:var(--marca);color:#fff;border-color:var(--marca)}
#btPauta .n{font-size:12px;background:var(--alerta-borda);color:#000;border-radius:999px;padding:0 6px;min-width:18px}
.fundo-folha{position:fixed;inset:0;background:#0007;z-index:20;display:none}
.folha{position:fixed;left:0;right:0;bottom:0;z-index:21;background:var(--cartao);border-radius:16px 16px 0 0;
max-height:88vh;overflow:auto;padding:14px 16px calc(16px + env(safe-area-inset-bottom));display:none;
box-shadow:var(--sombra);max-width:900px;margin:0 auto}
.folha h2{font-size:18px;margin:0 0 4px;display:flex;align-items:center;gap:8px}
.folha h2 .x{margin-left:auto;border:0;background:none;color:var(--suave);font-size:24px}
.folha p.nota{font-size:13px;color:var(--suave);margin:4px 0 10px;line-height:1.45}
.folha textarea{width:100%;min-height:150px;font-size:15px;padding:10px;border-radius:10px;border:1px solid var(--linha);
background:var(--fundo);color:var(--texto);font-family:inherit}
.folha .botoes{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}
.folha .botoes button,.folha .botoes label{border:1px solid var(--linha);background:var(--fundo);color:var(--texto);
border-radius:10px;padding:9px 12px;font-size:15px}
.folha .botoes .principal{background:var(--marca);border-color:var(--marca);color:#fff}
.folha .botoes .perigo{color:var(--vivo)}
.item{border:1px solid var(--linha);border-radius:12px;padding:10px 12px;margin:8px 0}
.item .cab{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.item .num{font-weight:800;font-size:17px;font-variant-numeric:tabular-nums}
.item .desc{font-size:13.5px;line-height:1.4;margin-top:3px;color:var(--texto)}
.item .rel{font-size:12.5px;color:var(--suave);margin-top:3px}
.chip{display:inline-block;font-size:12px;font-weight:600;border-radius:999px;padding:2px 8px;border:1px solid var(--linha);
background:none;color:var(--suave)}
.chip.forte{background:var(--ok);border-color:var(--ok);color:#fff}
.chip.provavel{background:var(--alerta-borda);border-color:var(--alerta-borda);color:#000}
.chip.talvez{border-style:dashed}
.mencoes{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.mais{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.mais button,.mais a{border:1px solid var(--linha);background:var(--fundo);color:var(--texto);border-radius:10px;
padding:12px;font-size:15px;text-align:center;text-decoration:none}
label.troca{display:flex;align-items:center;gap:8px;font-size:14px;margin:8px 0}
.toast{position:fixed;left:50%;transform:translateX(-50%);bottom:130px;background:#000c;color:#fff;
padding:8px 14px;border-radius:8px;font-size:14px;z-index:30}
</style>
</head>
<body>
<header id="cab">
  <div class="linha1"><span id="selo" class="selo">…</span><h1 id="titulo">TCE Transcritor</h1></div>
  <div id="situacao">Conectando…</div>
  <div id="alerta" role="alert" aria-live="assertive">
    <div class="topo"><span class="rotulo" id="alRotulo">Processo da pauta citado</span>
      <button class="fecha" id="alFecha" aria-label="Fechar aviso">×</button></div>
    <div class="num" id="alNum"></div>
    <div class="desc" id="alDesc"></div>
    <div class="meta" id="alMeta"></div>
    <div class="acoes"><button id="alVer">Ver no texto</button><button id="alPauta">Pauta</button></div>
  </div>
</header>
<div id="video" hidden><div class="caixa" id="caixa"></div>
  <div class="links"><a id="abrirYT" href="#" target="_blank" rel="noopener">abrir no app do YouTube</a></div></div>
<main id="lista"><div id="vazio">O texto aparece aqui assim que o primeiro trecho for transcrito
(cerca de 30 segundos depois do começo da fala).<br><br>Toque em <b>Pauta</b> para colar os processos da sessão:
o TCE avisa quando cada um for citado.</div></main>
<button id="novos">↓ texto novo</button>
<nav><div class="dentro">
  <input id="busca" type="search" placeholder="Buscar" autocomplete="off" aria-label="Buscar no texto">
  <button id="btPauta" aria-label="Pauta da sessão">Pauta <span class="n" id="nPauta" hidden></span></button>
  <button id="btVideo" aria-pressed="false" hidden>Vídeo</button>
  <button id="btMais" aria-label="Mais opções">⋯</button>
</div></nav>

<div class="fundo-folha" id="fundo"></div>
<section class="folha" id="folhaPauta" aria-label="Pauta">
  <h2>Pauta da sessão <span class="chip" id="pautaQtd"></span><button class="x" data-fecha>×</button></h2>
  <div id="pautaEditar">
    <p class="nota">Cole o texto do <b>informativo de pauta</b> (do jeito que estiver) ou só os números,
    um por linha (ex.: <b>2345/2025</b>). Também dá para escolher o arquivo (.docx, .pdf ou .txt).
    Durante a live, quando um desses processos for falado, aparece um aviso aqui em cima.</p>
    <textarea id="pautaTexto" placeholder="Ex.: Processo nº 2.345/2025 – Prestação de contas da Câmara Municipal de ... Relator: ..."></textarea>
    <div class="botoes">
      <button class="principal" id="pautaSalvar">Salvar pauta</button>
      <label>Escolher arquivo<input type="file" id="pautaArquivo" accept=".txt,.docx,.pdf,.html,.htm,text/plain" hidden></label>
      <button id="pautaCancelar" hidden>Cancelar</button>
    </div>
  </div>
  <div id="pautaLista"></div>
  <div class="botoes" id="pautaAcoes" hidden>
    <button id="pautaTrocar">Trocar pauta</button>
    <button class="perigo" id="pautaApagar">Apagar pauta</button>
  </div>
  <label class="troca"><input type="checkbox" id="somAviso"> Som e vibração nos avisos</label>
</section>
<section class="folha" id="folhaMais" aria-label="Mais opções">
  <h2>Opções<button class="x" data-fecha>×</button></h2>
  <div class="mais">
    <button id="menor">Letra menor (A−)</button><button id="maior">Letra maior (A+)</button>
    <button id="copiar">Copiar todo o texto</button><a id="baixar" href="/txt" download>Baixar o TXT</a>
  </div>
  <p class="nota">Para ver o vídeo no app do YouTube e o texto aqui ao mesmo tempo, use a <b>tela dividida</b>
  do Android (botão dos apps recentes &gt; ícone do app &gt; Tela dividida). Os avisos de processo também
  aparecem como notificação, por cima do YouTube, se o app Termux:API estiver instalado.</p>
</section>

<script>
"use strict";
const $ = s => document.querySelector(s);
const guarda = {get(k, p){try{const v = localStorage.getItem("tce." + k); return v === null ? p : v}catch(e){return p}},
  set(k, v){try{localStorage.setItem("tce." + k, v)}catch(e){}}};
let pars = [], versao = -1, fim = false, info = {}, seguir = true, termo = "", falhas = 0, sessao = null;
let pauta = null, ultimoAlerta = -1, alertaAtual = null, audio = null;
const lista = $("#lista"), vazio = $("#vazio");

function semAcento(s){return (s || "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase()}
function toast(t){const d = document.createElement("div"); d.className = "toast"; d.textContent = t;
  document.body.appendChild(d); setTimeout(() => d.remove(), 2200)}
function noFim(){return innerHeight + scrollY >= document.documentElement.scrollHeight - 80}
function ajustaCab(){document.documentElement.style.setProperty("--alt-cab", $("#cab").offsetHeight + "px")}
function el(tag, cls, txt){const e = document.createElement(tag); if(cls) e.className = cls; if(txt != null) e.textContent = txt; return e}
const FORCA = {forte: "certeza alta", provavel: "provável", talvez: "talvez"};

function realcar(alvo, texto){
  alvo.textContent = "";
  if(!termo){alvo.textContent = texto; return}
  const base = semAcento(texto), t = semAcento(termo); let i = 0, j;
  while((j = base.indexOf(t, i)) >= 0){
    alvo.append(texto.slice(i, j)); const m = el("mark", "", texto.slice(j, j + t.length)); alvo.append(m); i = j + t.length;
  }
  alvo.append(texto.slice(i));
}
function desenha(p, novo){
  const marca = /^\[PAUTA/.test(p.tx);
  const d = el("div", "par" + (p.aviso ? " aviso" : "") + (marca ? " marca" : "") + (novo ? " novo" : ""));
  d.append(el("time", "", p.h)); const tx = el("p"); realcar(tx, p.tx); d.append(tx);
  d.dataset.t = p.t; d.dataset.busca = semAcento(p.tx);
  if(termo && !d.dataset.busca.includes(semAcento(termo))) d.hidden = true;
  return d;
}
function refazLista(){
  lista.textContent = "";
  if(!pars.length){lista.append(vazio); return}
  const f = document.createDocumentFragment(); pars.forEach(p => f.append(desenha(p, false))); lista.append(f);
  marcaCitados();
}
function paragrafoEm(t){   // o parágrafo de fala (não as marcas) que começa em t ou logo antes
  let melhor = null;
  for(const d of lista.querySelectorAll(".par")){
    if(parseFloat(d.dataset.t) > t + 0.5) break;
    if(!d.classList.contains("aviso")) melhor = d;
  }
  return melhor || lista.querySelector(".par");
}
function irPara(t){
  const d = paragrafoEm(t); if(!d) return;
  seguir = false; d.hidden = false; d.scrollIntoView({block: "center", behavior: "smooth"});
  d.classList.remove("foco"); void d.offsetWidth; d.classList.add("foco");
}
function marcaCitados(){
  document.querySelectorAll(".par.citado").forEach(d => d.classList.remove("citado"));
  if(alertaAtual && !(pauta && pauta.itens.some(it => it.rotulo === alertaAtual.rotulo))){
    $("#alerta").style.display = "none"; alertaAtual = null; ajustaCab();   // pauta trocada/apagada
  }
  if(!pauta) return;
  for(const it of pauta.itens) for(const m of it.mencoes || []){
    if(m.forca === "talvez") continue;
    const d = paragrafoEm(m.t); if(d) d.classList.add("citado");
  }
}

function mostraSituacao(s){
  const selo = $("#selo"), sit = $("#situacao");
  if(s.fim){selo.className = "selo ok"; selo.textContent = "concluído"}
  else if(s.modo === "aovivo" && s.gravando){selo.className = "selo vivo"; selo.textContent = "ao vivo"}
  else if(s.modo === "aovivo"){selo.className = "selo"; selo.textContent = "terminando"}
  else {selo.className = "selo"; selo.textContent = (s.pct != null ? s.pct + "%" : "transcrevendo")}
  const partes = [];
  if(s.transcrito) partes.push("transcrito até <b>" + s.transcrito + "</b>");
  if(s.atraso && !s.fim) partes.push("atraso <b>" + s.atraso + "</b>");
  if(s.falta && !s.fim) partes.push("faltam <b>" + s.falta + "</b>");
  if(pauta && pauta.itens.length){
    const n = pauta.itens.filter(it => (it.mencoes || []).some(m => m.forca !== "talvez")).length;
    partes.push("pauta: <b>" + n + "/" + pauta.itens.length + "</b> citados");
  }
  if(s.fim) partes.push("TXT salvo (⋯ &gt; Baixar o TXT)");
  sit.innerHTML = partes.join(" · ") || "Esperando o primeiro trecho…";
  for(const t of [s.aviso_conexao, s.aviso]) if(t){const a = el("div", "", t); a.style.color = "var(--atencao)"; sit.append(a)}
  ajustaCab();
}
function configuraVideo(){
  if(!info.video){$("#btVideo").hidden = true; return}
  $("#btVideo").hidden = false;
  $("#abrirYT").href = info.link || ("https://www.youtube.com/watch?v=" + info.video);
  ligaVideo(guarda.get("video", "1") === "1");
}
function ligaVideo(ligar){
  $("#btVideo").setAttribute("aria-pressed", String(ligar)); $("#video").hidden = !ligar; guarda.set("video", ligar ? "1" : "0");
  const caixa = $("#caixa");
  if(ligar && !caixa.firstChild){
    const f = document.createElement("iframe");
    f.src = "https://www.youtube.com/embed/" + encodeURIComponent(info.video) + "?playsinline=1&rel=0";
    f.allow = "autoplay; encrypted-media; picture-in-picture; fullscreen"; f.allowFullscreen = true;
    f.referrerPolicy = "strict-origin-when-cross-origin"; f.title = "Vídeo do YouTube";
    caixa.append(f);
  }
  if(!ligar) caixa.textContent = "";
  setTimeout(ajustaCab, 50);
}

// ---- pauta e avisos ----
function desenhaPauta(){
  const n = pauta ? pauta.itens.length : 0;
  $("#nPauta").hidden = !n; $("#nPauta").textContent = n;
  $("#pautaQtd").textContent = n ? n + " processos" : "vazia";
  const caixa = $("#pautaLista"); caixa.textContent = "";
  $("#pautaAcoes").hidden = !n; $("#pautaEditar").hidden = !!n && !editando;
  $("#pautaCancelar").hidden = !n;
  if(!n) return;
  if(pauta.salva_em){const d = new Date(pauta.salva_em * 1000);
    caixa.append(el("p", "nota", "Salva em " + d.toLocaleDateString("pt-BR") + " às " +
      d.toLocaleTimeString("pt-BR", {hour: "2-digit", minute: "2-digit"}) + ". Toque num horário para ver o trecho."))}
  for(const it of pauta.itens){
    const c = el("div", "item"), cab = el("div", "cab");
    cab.append(el("span", "num", "Proc. " + it.rotulo));
    const ms = (it.mencoes || []);
    const melhor = ms.reduce((a, m) => !a || ({talvez:1, provavel:2, forte:3}[m.forca] > {talvez:1, provavel:2, forte:3}[a.forca]) ? m : a, null);
    cab.append(el("span", "chip " + (melhor ? melhor.forca : ""), melhor ? "citado" + (melhor.forca === "talvez" ? "?" : "") : "ainda não citado"));
    c.append(cab, el("div", "desc", it.curta || it.desc));
    if(it.relator) c.append(el("div", "rel", "Relator(a): " + it.relator));
    if(ms.length){const m = el("div", "mencoes");
      ms.forEach(x => {const b = el("button", "chip " + x.forca, x.h + " · " + FORCA[x.forca]); b.onclick = () => {fechaFolhas(); irPara(x.t)}; m.append(b)});
      c.append(m)}
    caixa.append(c);
  }
}
let editando = false;
function mostraAlerta(a, chamar){
  alertaAtual = a;
  $("#alRotulo").textContent = a.forca === "forte" ? "Processo da pauta sendo relatado agora"
    : a.forca === "provavel" ? "Acho que este processo está sendo relatado" : "Talvez este processo (pista fraca)";
  $("#alNum").textContent = "Processo " + a.rotulo;
  $("#alDesc").textContent = a.curta || a.desc || "";
  $("#alMeta").textContent = [a.relator ? "Relator(a): " + a.relator : "", "ouvido às " + a.h].filter(Boolean).join(" · ") +
    (a.trecho ? " — “" + a.trecho.slice(0, 90) + (a.trecho.length > 90 ? "…" : "") + "”" : "");
  const box = $("#alerta"); box.style.display = "block"; box.classList.toggle("fraco", a.forca === "talvez");
  box.classList.remove("compacto"); clearTimeout(mostraAlerta.timer);
  // depois de 1 minuto o aviso encolhe (toque nele para abrir de novo) e devolve espaço ao texto
  mostraAlerta.timer = setTimeout(() => {box.classList.add("compacto"); ajustaCab()}, chamar ? 60000 : 8000);
  if(chamar){box.classList.remove("pisca"); void box.offsetWidth; box.classList.add("pisca"); chama()}
  ajustaCab();
}
function chama(){
  if(guarda.get("som", "1") !== "1") return;
  try{navigator.vibrate && navigator.vibrate([350, 150, 350])}catch(e){}
  try{
    audio = audio || new (window.AudioContext || window.webkitAudioContext)();
    const t0 = audio.currentTime;
    [0, 0.25].forEach(d => {const o = audio.createOscillator(), g = audio.createGain();
      o.frequency.value = 880; o.connect(g); g.connect(audio.destination);
      g.gain.setValueAtTime(0.0001, t0 + d); g.gain.exponentialRampToValueAtTime(0.3, t0 + d + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + d + 0.18); o.start(t0 + d); o.stop(t0 + d + 0.2)});
  }catch(e){}
}
const PESO = {talvez: 1, provavel: 2, forte: 3};
function trataAlertas(alertas){
  const maior = alertas.reduce((m, a) => Math.max(m, a.n || 0), 0);
  if(ultimoAlerta < 0){   // página aberta agora: mostra o último, sem chamar atenção
    const ult = alertas.filter(a => a.forca !== "talvez" && !a.antigo).pop(); if(ult) mostraAlerta(ult, false);
    ultimoAlerta = maior; return;
  }
  const novos = alertas.filter(a => a.n > ultimoAlerta && !a.antigo);
  ultimoAlerta = Math.max(ultimoAlerta, maior);
  if(!novos.length) return;
  novos.sort((a, b) => PESO[b.forca] - PESO[a.forca]);
  const a = novos[0];
  if(a.forca !== "talvez") return mostraAlerta(a, true);
  // pista fraca: mostra discreto, sem som, se não estiver mostrando um aviso forte recente
  const aberto = $("#alerta").style.display === "block";
  if(!aberto || !alertaAtual || alertaAtual.forca === "talvez" || a.t - alertaAtual.t > 180) mostraAlerta(a, false);
}
async function enviaPauta(corpo, nome){
  try{
    const r = await fetch("/pauta" + (nome ? "?nome=" + encodeURIComponent(nome) : ""),
      {method: "POST", headers: {"X-TCE": "1", "Content-Type": "application/octet-stream"}, body: corpo});
    const j = await r.json();
    if(!r.ok || !j.ok){toast(j.erro || "Não consegui salvar a pauta"); return}
    toast(j.n + " processo(s) na pauta"); editando = false; $("#pautaTexto").value = ""; versao = -2;
  }catch(e){toast("O TCE Transcritor não respondeu")}
}

async function puxa(){
  while(!fim){
    try{
      const r = await fetch("/api?desde=" + pars.length + "&v=" + versao + "&esperar=1", {cache: "no-store"});
      if(!r.ok) throw new Error(r.status);
      const j = await r.json(); falhas = 0;
      if(j.id !== sessao || j.inicio !== pars.length){   // outra transcrição, ou o motor recomeçou
        const mudou = j.id !== sessao; sessao = j.id; pars = []; versao = -1; refazLista();
        if(mudou){info = j.info; $("#titulo").textContent = info.titulo || "TCE Transcritor"; ultimoAlerta = -1;
          document.title = (info.titulo || "TCE") + " · TCE Transcritor"; $("#caixa").textContent = ""; configuraVideo()}
        if(j.inicio !== 0) continue;
      }
      versao = j.v;
      const estavaNoFim = noFim();
      if(j.pars.length){
        if(!pars.length) lista.textContent = "";
        const f = document.createDocumentFragment();
        j.pars.forEach(p => {pars.push(p); f.append(desenha(p, true))}); lista.append(f);
        if(seguir && estavaNoFim && !termo) scrollTo({top: document.documentElement.scrollHeight, behavior: "smooth"});
        else if(!termo) $("#novos").style.display = "block";
      }
      const pautaAntes = JSON.stringify(pauta);
      pauta = j.pauta; if(JSON.stringify(pauta) !== pautaAntes){desenhaPauta(); marcaCitados()}
      trataAlertas(j.alertas || []);
      mostraSituacao(j.situacao); fim = !!j.situacao.fim;
    }catch(e){
      falhas++;
      if(falhas > 2){$("#selo").className = "selo"; $("#selo").textContent = "desligado";
        $("#situacao").textContent = "O TCE Transcritor não está respondendo (foi fechado?). O texto acima continua aqui."}
      await new Promise(ok => setTimeout(ok, Math.min(15000, 1500 * falhas)));
    }
  }
}

// ---- botões ----
function abreFolha(id){$("#fundo").style.display = "block"; $(id).style.display = "block"}
function fechaFolhas(){$("#fundo").style.display = "none"; document.querySelectorAll(".folha").forEach(f => f.style.display = "none")}
document.querySelectorAll("[data-fecha]").forEach(b => b.onclick = fechaFolhas); $("#fundo").onclick = fechaFolhas;
$("#btPauta").onclick = () => {desenhaPauta(); abreFolha("#folhaPauta")};
$("#alPauta").onclick = $("#btPauta").onclick;
$("#btMais").onclick = () => abreFolha("#folhaMais");
$("#pautaSalvar").onclick = () => {const t = $("#pautaTexto").value.trim(); if(!t){toast("Cole o texto da pauta"); return}
  enviaPauta(new TextEncoder().encode(t), "pauta.txt")};
$("#pautaArquivo").onchange = e => {const f = e.target.files[0]; if(f) enviaPauta(f, f.name); e.target.value = ""};
$("#pautaTrocar").onclick = () => {editando = true; desenhaPauta()};
$("#pautaCancelar").onclick = () => {editando = false; desenhaPauta()};
$("#pautaApagar").onclick = async () => {if(!confirm("Apagar a pauta?")) return;
  try{await fetch("/pauta/apagar", {method: "POST", headers: {"X-TCE": "1"}}); versao = -2; toast("Pauta apagada")}catch(e){}};
$("#somAviso").checked = guarda.get("som", "1") === "1";
$("#somAviso").onchange = e => {guarda.set("som", e.target.checked ? "1" : "0"); if(e.target.checked) chama()};
$("#alFecha").onclick = e => {e.stopPropagation(); $("#alerta").style.display = "none"; ajustaCab()};
$("#alerta").addEventListener("click", e => {const box = $("#alerta");
  if(box.classList.contains("compacto") && !e.target.closest(".fecha")){e.stopPropagation(); box.classList.remove("compacto"); ajustaCab();
    clearTimeout(mostraAlerta.timer); mostraAlerta.timer = setTimeout(() => {box.classList.add("compacto"); ajustaCab()}, 30000)}}, true);
$("#alVer").onclick = () => alertaAtual && irPara(alertaAtual.t);
addEventListener("scroll", () => {if(noFim()){$("#novos").style.display = "none"; seguir = true}}, {passive: true});
$("#novos").onclick = () => {seguir = true; $("#novos").style.display = "none";
  scrollTo({top: document.documentElement.scrollHeight, behavior: "smooth"})};
$("#busca").addEventListener("input", e => {termo = e.target.value.trim(); refazLista();
  if(!termo) scrollTo({top: document.documentElement.scrollHeight})});
function tamanho(d){const t = Math.max(14, Math.min(34, parseInt(guarda.get("tam", "19")) + d));
  guarda.set("tam", t); document.documentElement.style.setProperty("--tam", t + "px")}
$("#menor").onclick = () => tamanho(-2); $("#maior").onclick = () => tamanho(2); tamanho(0);
$("#btVideo").onclick = () => ligaVideo($("#video").hidden);
$("#copiar").onclick = async () => {
  const txt = pars.map(p => "[" + p.h + "] " + p.tx).join("\n\n");
  try{await navigator.clipboard.writeText(txt); toast("Texto copiado (" + pars.length + " parágrafos)")}
  catch(e){toast("Não consegui copiar; use Baixar o TXT")}
};
// o navegador só libera som depois de um toque na página
addEventListener("pointerdown", () => {try{audio = audio || new (window.AudioContext || window.webkitAudioContext)(); audio.resume()}catch(e){}}, {once: true});
async function telaAcesa(){try{if("wakeLock" in navigator && document.visibilityState === "visible" && !fim)
  await navigator.wakeLock.request("screen")}catch(e){}}
document.addEventListener("visibilitychange", telaAcesa); telaAcesa();
addEventListener("resize", ajustaCab); ajustaCab();
puxa();
</script>
</body>
</html>
"""


class Painel:
    """Página local (http://127.0.0.1:8765) que mostra a transcrição chegando, com o vídeo
    do YouTube junto, a pauta e os avisos de processo citado. Só aceita conexões do
    próprio aparelho."""

    def __init__(self, titulo: str, link: str = "", video: str = "", modo: str = "aovivo",
                 txt: str = "", porta: int = 8765, pauta: Pauta | None = None):
        self.info = {"titulo": titulo, "link": link, "video": video}
        self.modo, self.txt, self.porta, self.pauta = modo, txt, porta, pauta
        self.pars: list[dict] = []
        self.alertas: list[dict] = []
        self.serie = 0
        self.situacao = {"modo": modo, "gravando": modo == "aovivo"}
        self.versao = 0
        self.cond = threading.Condition()
        self.servidor = None
        self.url = ""
        self.id = hashlib.sha1(f"{titulo}|{time.time()}".encode()).hexdigest()[:10]

    @staticmethod
    def _par(t: float, tx: str) -> dict:
        return {"t": round(t, 2), "h": hms(t), "tx": tx, "aviso": tx.startswith("[")}

    def carregar_txt(self, caminho: str, limite: int | None = None) -> None:
        """Ao retomar, mostra o que já estava no TXT."""
        try:
            with open(caminho, "rb") as f:
                bruto = f.read(limite) if limite else f.read()
        except OSError:
            return
        for m in re.finditer(r"^\[(\d\d):(\d\d):(\d\d)\] (.+?)(?=\n\n|\n\[|\Z)",
                             bruto.decode("utf-8", "replace"), re.M | re.S):
            t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            self.pars.append(self._par(t, m.group(4).strip()))

    def adicionar(self, pars) -> None:
        with self.cond:
            self.pars.extend(self._par(t, tx) for t, tx in pars)
            self.versao += 1
            self.cond.notify_all()

    def alertar(self, avisos, antigos: bool = False) -> None:
        if not avisos:
            return
        with self.cond:
            for av in avisos:
                self.serie += 1
                self.alertas.append({**av, "n": self.serie, "antigo": antigos})
            del self.alertas[:-300]
            self.versao += 1
            self.cond.notify_all()

    def atualizar(self, **kw) -> None:
        with self.cond:
            self.situacao.update(kw)
            self.versao += 1
            self.cond.notify_all()

    def reanalisar(self) -> None:
        """Pauta nova (ou trocada) no meio da live: procura também no que já foi transcrito."""
        if self.pauta is None:
            return
        self.pauta.zerar_mencoes()
        with self.cond:
            textos = [(p["t"], p["tx"]) for p in self.pars if not p["aviso"]]
        avisos = self.pauta.analisar(textos)
        ultimo = textos[-1][0] if textos else 0.0
        with self.cond:
            self.alertas = []
        # o que foi citado nos últimos 2 minutos ainda pode estar sendo relatado: avisa
        self.alertar([av for av in avisos if av["t"] < ultimo - 120], antigos=True)
        self.alertar([av for av in avisos if av["t"] >= ultimo - 120])
        self.atualizar()

    def _resposta(self, desde: int, versao: int, esperar: bool) -> dict:
        with self.cond:
            if esperar and versao == self.versao and not self.situacao.get("fim"):
                self.cond.wait(timeout=25)
            desde = max(0, min(desde, len(self.pars)))
            return {"id": self.id, "v": self.versao, "inicio": desde, "pars": self.pars[desde:],
                    "situacao": dict(self.situacao), "info": self.info, "alertas": list(self.alertas),
                    "pauta": ({"itens": self.pauta.resumo(), "salva_em": self.pauta.salva_em}
                              if self.pauta is not None else None)}

    def receber_pauta(self, corpo: bytes, nome: str) -> dict:
        if self.pauta is None:
            return {"ok": False, "erro": "pauta indisponível neste modo"}
        ext = os.path.splitext(nome or "")[1].lower()
        if ext in (".docx", ".pdf", ".htm", ".html"):
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                tmp.write(corpo)
            try:
                texto = texto_de_arquivo(tmp.name)
            except Exception as e:  # noqa: BLE001 - qualquer arquivo estranho vira mensagem
                return {"ok": False, "erro": f"não consegui ler o arquivo: {e}"}
            finally:
                os.remove(tmp.name)
        else:
            texto = corpo.decode("utf-8", "replace")
        n = self.pauta.definir(texto)
        if not n:
            return {"ok": False, "erro": "não achei número de processo (formato 1234/2026) nesse texto"}
        avisar(f">> Pauta recebida pelo painel: {n} processo(s).")
        self.reanalisar()
        return {"ok": True, "n": n}

    def iniciar(self) -> str:
        import http.server
        painel = self

        class Pedido(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _enviar(self, codigo, corpo: bytes, tipo: str, extra=None):
                self.send_response(codigo)
                self.send_header("Content-Type", tipo)
                self.send_header("Content-Length", str(len(corpo)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(corpo)
                except OSError:
                    pass

            def _json(self, codigo, dados):
                return self._enviar(codigo, json.dumps(dados, ensure_ascii=False).encode(),
                                    "application/json; charset=utf-8")

            def _local(self) -> bool:
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
                return host in ("127.0.0.1", "localhost", "[::1]")   # evita "DNS rebinding"

            def do_GET(self):
                if not self._local():
                    return self._enviar(403, b"proibido", "text/plain")
                partes = urllib.parse.urlsplit(self.path)
                q = urllib.parse.parse_qs(partes.query)
                if partes.path == "/":
                    return self._enviar(200, PAINEL_HTML.encode(), "text/html; charset=utf-8",
                                        {"Referrer-Policy": "strict-origin-when-cross-origin"})
                if partes.path == "/api":
                    try:
                        desde = int(q.get("desde", ["0"])[0])
                        versao = int(q.get("v", ["-1"])[0])
                    except ValueError:
                        desde, versao = 0, -1
                    return self._json(200, painel._resposta(desde, versao, "esperar" in q))
                if partes.path == "/txt" and painel.txt and os.path.exists(painel.txt):
                    with open(painel.txt, "rb") as f:
                        corpo = f.read()
                    nome = urllib.parse.quote(os.path.basename(painel.txt))
                    return self._enviar(200, corpo, "text/plain; charset=utf-8",
                                        {"Content-Disposition": f"attachment; filename*=UTF-8''{nome}"})
                return self._enviar(404, b"nao encontrado", "text/plain")

            def do_POST(self):
                # só a própria página: o cabeçalho X-TCE obriga o navegador a pedir licença
                # (CORS) para qualquer outro site, e o painel não dá essa licença
                origem = self.headers.get("Origin")
                if not self._local() or self.headers.get("X-TCE") != "1" or (
                        origem and urllib.parse.urlsplit(origem).hostname not in ("127.0.0.1", "localhost")):
                    return self._json(403, {"ok": False, "erro": "proibido"})
                try:
                    tamanho = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    tamanho = 0
                if tamanho > 15 * 1024 * 1024:
                    return self._json(413, {"ok": False, "erro": "arquivo grande demais"})
                corpo = self.rfile.read(tamanho) if tamanho else b""
                partes = urllib.parse.urlsplit(self.path)
                if partes.path == "/pauta":
                    nome = urllib.parse.parse_qs(partes.query).get("nome", [""])[0]
                    r = painel.receber_pauta(corpo, nome)
                    return self._json(200 if r.get("ok") else 400, r)
                if partes.path == "/pauta/apagar" and painel.pauta is not None:
                    painel.pauta.limpar()
                    with painel.cond:
                        painel.alertas = []
                    painel.atualizar()
                    avisar(">> Pauta apagada pelo painel.")
                    return self._json(200, {"ok": True})
                return self._json(404, {"ok": False, "erro": "não encontrado"})

        class Servidor(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = not WINDOWS

        for porta in range(self.porta, self.porta + 20):
            try:
                self.servidor = Servidor(("127.0.0.1", porta), Pedido)
                break
            except OSError:
                continue
        if not self.servidor:
            return ""
        threading.Thread(target=self.servidor.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.servidor.server_address[1]}/"
        return self.url

    def encerrar(self, espera: float = 3.0) -> None:
        """Avisa a página que acabou e dá tempo de ela receber o aviso."""
        self.atualizar(fim=True, gravando=False)
        if self.servidor:
            time.sleep(espera)
            try:
                self.servidor.shutdown()
            except Exception:
                pass


def abrir_navegador(url: str) -> bool:
    """Abre a página no navegador do aparelho (Termux: termux-open-url; Mac: open)."""
    try:
        if shutil.which("termux-open-url"):
            subprocess.Popen(["termux-open-url", url], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif WINDOWS:
            os.startfile(url)  # type: ignore[attr-defined]
        elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            import webbrowser
            webbrowser.open(url)
        else:
            return False
        return True
    except Exception:
        return False


def id_youtube(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/|/embed/)([0-9A-Za-z_-]{11})", url or "")
    return m.group(1) if m else ""


# ----------------------------------------------------------------------------
# laço principal de transcrição
# ----------------------------------------------------------------------------

class Parada:
    """Controla o Ctrl+C: na live, o 1º para a captura e termina o que já foi gravado."""

    def __init__(self, ao_parar_captura=None):
        self.vezes = 0
        self.ao_parar_captura = ao_parar_captura

    def instalar(self) -> None:
        if self.ao_parar_captura:
            signal.signal(signal.SIGINT, self._tratar)

    def _tratar(self, sig, frame):
        self.vezes += 1
        if self.vezes == 1 and self.ao_parar_captura:
            avisar("\n>> Parando a captura. Vou terminar de transcrever o que já foi gravado.")
            avisar(">> (Ctrl+C de novo para sair agora; dá para continuar depois.)")
            self.ao_parar_captura()
        else:
            raise KeyboardInterrupt


def transcrever(fonte, whisper: Whisper, escritor: Escritor, estado: Estado, *,
                sessao: str, inicio: float = 0.0, total: float | None = None,
                bloco: float = 300.0, prompt_base: str = "", ao_vivo: bool = False,
                captura: Captura | None = None, eventos: str | None = None,
                notif: bool = False, titulo_notif: str = "TCE Transcritor",
                mostrar_texto: bool = True, painel: Painel | None = None,
                pauta: Pauta | None = None, notif_pauta: bool = False) -> float:
    """Lê o áudio em blocos, corta no silêncio, transcreve e grava. Devolve a posição final."""
    if ao_vivo:
        bloco = min(bloco, 28.0)
        ini_corte = max(5.0, bloco - 8.0)
        fim_corte = min(29.5, bloco + 3.0)
    else:
        ini_corte = bloco - min(30.0, 0.3 * bloco)
        fim_corte = bloco + min(30.0, 0.15 * bloco)
    buf = bytearray()
    pos = inicio                    # tempo (s) do primeiro byte de `buf`
    limpeza = Limpeza()
    contexto = estado.get("contexto", "")
    eventos_feitos = int(estado.get("eventos_feitos", 0))
    t_inicio = time.time()
    processado_agora = 0.0
    wav = os.path.join(sessao, "bloco.wav")

    while True:
        falta = int(fim_corte * TAXA) * 2 - len(buf)
        acabou = False
        if falta > 0:
            d = fonte.ler(falta)
            buf += d
            acabou = len(d) < falta
        if len(buf) % 2:
            del buf[-1:]
        dur = len(buf) / BPS
        if dur < 0.3:
            if acabou:
                break
            continue
        corte = len(buf) // 2 if acabou else ponto_de_corte(buf, ini_corte, fim_corte)
        pcm = bytes(buf[:corte * 2])
        del buf[:corte * 2]
        dur_bloco = corte / TAXA
        fim_bloco = pos + dur_bloco

        segs = []
        falhou = None
        if dur_bloco >= 0.3:
            gravar_wav(wav, pcm)
            try:
                brutos = whisper.transcrever(wav, montar_prompt(prompt_base, contexto), dur_bloco)
            except RuntimeError as e:
                # ao vivo, um bloco com erro não pode parar a captura: marca e segue
                if not ao_vivo or "Illegal instruction" in str(e):
                    raise
                falhou = str(e)
                brutos = []
            segs = limpeza.filtrar([(pos + a, pos + b, tx) for a, b, tx in brutos])
        pars = agrupar_paragrafos(segs)
        if falhou:
            avisar(f"   (erro ao transcrever este trecho: {falhou[-200:]})")
            pars.append((pos, "[trecho não transcrito ao vivo por erro; o áudio foi gravado "
                              "e entra na versão fiel]"))

        # marcadores de queda de conexão (ao vivo)
        if eventos and os.path.exists(eventos):
            with open(eventos, encoding="utf-8") as f:
                todos = [json.loads(l) for l in f if l.strip()]
            for ev in todos[eventos_feitos:]:
                if ev["t"] <= fim_bloco:
                    pars.append((ev["t"], f"[{ev['msg']} ({ev['hora']})]"))
                    eventos_feitos += 1
            pars.sort(key=lambda p: p[0])

        avisos_pauta = []
        if pauta is not None and pauta.recarregar_se_mudou():
            avisar(f">> Pauta nova carregada: {len(pauta.itens)} processo(s).")
            if painel is not None:
                painel.reanalisar()
        if pauta is not None and pauta.itens and pars:
            try:
                avisos_pauta = pauta.analisar(pars)
            except Exception as e:  # noqa: BLE001 - a pauta nunca pode parar a transcrição
                avisar(f"   (erro no detector de processos: {e})")
            pars = com_marcas_pauta(pars, avisos_pauta)
        escritor.paragrafos(pars)
        if painel is not None:
            painel.adicionar(pars)
            painel.alertar(avisos_pauta)
        if segs:
            contexto = (contexto + " " + " ".join(tx for _, _, tx in segs))[-600:]
        processado_agora += dur_bloco
        pos = fim_bloco
        estado.atualizar(processado=pos, txt_bytes=escritor.tamanho(),
                         contexto=contexto[-300:], eventos_feitos=eventos_feitos)

        if mostrar_texto:
            for t, tx in pars:
                if not tx.startswith("[PAUTA"):
                    avisar(f"[{hms(t)}] {tx}")
        if avisos_pauta:
            anunciar_pauta(avisos_pauta, (notif or notif_pauta) and ao_vivo,
                           painel.url if painel is not None else "")
        decorrido = max(0.001, time.time() - t_inicio)
        vel = processado_agora / decorrido
        if ao_vivo and captura is not None:
            atraso = max(0.0, captura.segundos_gravados() - pos)
            situacao = "gravando" if captura.ativa else "captura encerrada"
            linha = f"   -- ao vivo ({situacao}): transcrito até {hms(pos)}, atraso {hms(atraso)}"
            if atraso > 300 and captura.ativa:
                linha += "  (o celular não está dando conta: use um modelo menor, veja 'tce velocidade')"
            avisar(linha)
            ultimo_texto = next((tx for _, tx in reversed(pars) if not tx.startswith("[")), "")
            notificar(notif, titulo_notif,
                      (f"{ultimo_texto[-220:]}\n" if ultimo_texto else "")
                      + f"(transcrito até {hms(pos)} · atraso {hms(atraso)})")
            if painel is not None:
                painel.atualizar(transcrito=hms(pos), atraso=hms(atraso), gravando=captura.ativa,
                                 aviso=("o celular não está dando conta: use um modelo menor"
                                        if atraso > 300 and captura.ativa else ""))
        elif total:
            pct = min(100.0, 100.0 * pos / total)
            resto = max(0.0, total - pos) / max(vel, 0.01)
            avisar(f"   -- {hms(pos)} de {hms(total)} ({pct:.0f}%) · velocidade {vel:.1f}x "
                   f"· faltam ~{duracao_humana(resto)}")
            notificar(notif, titulo_notif, f"{pct:.0f}% · faltam ~{duracao_humana(resto)}")
            if painel is not None:
                painel.atualizar(transcrito=hms(pos), pct=int(pct), falta=f"~{duracao_humana(resto)}")
        else:
            avisar(f"   -- transcrito até {hms(pos)} · velocidade {vel:.1f}x")
            if painel is not None:
                painel.atualizar(transcrito=hms(pos))
        if acabou and not buf:
            break
    try:
        os.remove(wav)
    except OSError:
        pass
    return pos


def cabecalho(tipo: str, titulo: str, canal: str = "", link: str = "", data: str = "",
              modelo: str = "", extras: list[str] | None = None,
              nota_tempo: str = "Os tempos [hh:mm:ss] indicam a posição no vídeo/áudio.") -> list[str]:
    linhas = [f"TRANSCRIÇÃO AUTOMÁTICA - {tipo}", "", f"Título: {titulo}"]
    if canal:
        linhas.append(f"Canal:  {canal}")
    if link:
        linhas.append(f"Link:   {link}")
    if data:
        linhas.append(f"Data:   {data}")
    linhas += extras or []
    linhas += [
        f"Gerado em {dt.datetime.now():%d/%m/%Y %H:%M} pelo TCE Transcritor "
        f"(whisper.cpp, modelo {modelo}).",
        "Texto gerado por computador, sem revisão humana: confira no vídeo/áudio os trechos citados.",
    ]
    if nota_tempo:
        linhas.append(nota_tempo)
    linhas.append(LINHA)
    return linhas


def rodape(pos: float, segundos_gastos: float, completo: bool = True) -> list[str]:
    if completo:
        return ["", LINHA,
                f"Fim. {hms(pos)} de áudio transcritos em {duracao_humana(segundos_gastos)} "
                f"({dt.datetime.now():%d/%m/%Y %H:%M})."]
    return ["", f"[Transcrição interrompida em {hms(pos)}. Para continuar, rode o mesmo comando de novo.]"]


# ----------------------------------------------------------------------------
# execução de uma transcrição completa (com retomada)
# ----------------------------------------------------------------------------

def preparar_saida(a, estado: Estado, titulo: str, sufixo: str) -> tuple[str, int | None, float]:
    """Decide o TXT de saída e se é para retomar. Devolve (caminho, bytes_validos, inicio)."""
    txt = estado.get("txt")
    if (not getattr(a, "refazer", False) and txt and os.path.exists(txt)
            and estado.get("txt_bytes") is not None and not estado.get("concluido")):
        avisar(f">> Continuando de onde parou ({hms(estado.get('processado', 0))}).")
        return txt, int(estado.get("txt_bytes")), float(estado.get("processado", 0))
    pasta = os.path.expanduser(a.pasta_saida)
    os.makedirs(pasta, exist_ok=True)
    txt = caminho_livre(os.path.join(pasta, f"{nome_arquivo(titulo)} - {sufixo}.txt"))
    for chave in ("txt_bytes",):           # zera só o progresso; mantém título, link etc.
        estado.dados.pop(chave, None)
    estado.atualizar(txt=txt, processado=0.0, concluido=False, contexto="", eventos_feitos=0)
    return txt, None, 0.0


def quer_painel(a, ao_vivo: bool) -> bool:
    opcao = str(getattr(a, "painel", "auto") or "auto").lower()
    return opcao in ("1", "sim", "s", "yes") or (opcao == "auto" and ao_vivo)


def abrir_painel(a, titulo: str, link: str, video: str, ao_vivo: bool, txt: str,
                 bytes_validos: int | None, pauta: Pauta | None = None) -> Painel | None:
    painel = Painel(titulo, link, video, "aovivo" if ao_vivo else "arquivo", txt,
                    int(getattr(a, "porta_painel", 8765) or 8765), pauta)
    if bytes_validos:
        painel.carregar_txt(txt, bytes_validos)
    url = painel.iniciar()
    if not url:
        avisar("   (não consegui abrir o painel no navegador; o texto continua aparecendo aqui)")
        return None
    avisar(f">> Acompanhe no navegador: {url}")
    try:   # para o 'tce painel' reabrir a página depois
        with open(os.path.join(a.dados, "painel_url"), "w", encoding="utf-8") as f:
            f.write(url + "\n")
    except OSError:
        pass
    if getattr(a, "abrir_painel", True) and abrir_navegador(url):
        avisar("   (abri no navegador; se não abriu, copie o endereço acima)")
    return painel


def executar(a, fonte_fabrica, *, estado: Estado, sessao: str, titulo: str, sufixo: str,
             cab: list[str], total: float | None, ao_vivo=False, captura=None,
             eventos=None, link: str = "", video: str = "") -> str:
    feito = estado.get("txt")
    if (estado.get("concluido") and not getattr(a, "refazer", False)
            and feito and os.path.exists(feito)):
        avisar(f">> Isto já foi transcrito antes:\n   {feito}\n   (para fazer de novo, acrescente --refazer)")
        return feito
    txt, bytes_validos, inicio = preparar_saida(a, estado, titulo, sufixo)
    whisper = Whisper(a.whisper, a.modelo, a.vad_modelo, a.threads, a.idioma,
                      shlex.split(a.whisper_extra or ""))
    escritor = Escritor(txt, cab, bytes_validos)
    if bytes_validos is None:
        estado.atualizar(txt_bytes=escritor.tamanho())
    avisar(f">> Salvando em: {txt}")
    pauta = preparar_pauta(a, nova=bytes_validos is None or not ao_vivo, ao_vivo=ao_vivo)
    painel = (abrir_painel(a, titulo, link, video, ao_vivo, txt, bytes_validos, pauta)
              if quer_painel(a, ao_vivo) else None)
    if captura is not None:
        captura.painel = painel
    if ao_vivo and pauta is not None and not pauta.itens:
        avisar(">> Sem pauta. Para ser avisado quando cada processo for citado, toque em Pauta no painel"
               + (" " if painel else "\n   ") + "(ou rode antes: tce pauta ARQUIVO).")
    fonte = fonte_fabrica(inicio)
    t0 = time.time()
    completo = False
    pos = inicio
    try:
        pos = transcrever(fonte, whisper, escritor, estado, sessao=sessao, inicio=inicio,
                          total=total, bloco=a.bloco, prompt_base=a.prompt, ao_vivo=ao_vivo,
                          captura=captura, eventos=eventos, notif=a.notificar,
                          titulo_notif=f"TCE: {titulo[:40]}", painel=painel, pauta=pauta,
                          notif_pauta=getattr(a, "aviso_pauta", False))
        completo = True
    except KeyboardInterrupt:
        avisar("\n>> Interrompido. O que já foi transcrito está salvo.")
    except RuntimeError as e:
        erro(str(e))
    finally:
        msg = fonte.fechar()
        if msg and not completo and "Broken pipe" not in msg:
            avisar(f"(ffmpeg: {msg[-300:]})")
        pos = float(estado.get("processado", pos))
        if pauta is not None and pauta.itens and (ao_vivo or any(it["mencoes"] for it in pauta.itens)):
            try:
                escritor.linhas(resumo_pauta_txt(pauta))
            except Exception:
                pass
        if completo:
            escritor.linhas(rodape(pos, time.time() - t0, True))
            estado.atualizar(concluido=True, txt_bytes=escritor.tamanho())
        else:
            escritor.linhas(rodape(pos, 0, False))   # não conta em txt_bytes: some ao retomar
        escritor.fechar()
        avisar_galeria(txt)
        if painel is not None:
            painel.atualizar(aviso="" if completo else "transcrição interrompida; dá para continuar depois")
            painel.encerrar(3.0 if completo else 1.0)
    if not completo:
        notificar(a.notificar, "TCE Transcritor", f"Interrompido em {hms(pos)}", fixa=False)
        raise SystemExit(2)
    notificar(a.notificar, "TCE Transcritor: pronto", os.path.basename(txt), fixa=False)
    avisar(f"\n>> Pronto! TXT salvo em:\n   {txt}")
    return txt


# ----------------------------------------------------------------------------
# comandos
# ----------------------------------------------------------------------------

def cmd_info(a) -> int:
    yt = youtube_de(a)
    if getattr(a, "rapido", False):     # 'Compartilhar > Termux': só para sugerir a opção
        yt.horas_atualizar = float("inf")
        i = yt.info(a.url, rodadas=1, prazo=45)
    else:
        i = yt.info(a.url)
    for k, v in i.items():
        print(f"{k.upper()}={shlex.quote(str(v if v is not None else ''))}")
    return 0


def cmd_arquivo(a) -> int:
    entrada = os.path.abspath(os.path.expanduser(a.entrada))
    if not os.path.isfile(entrada):
        raise SystemExit(f"Arquivo não encontrado: {entrada}")
    titulo = a.titulo or os.path.splitext(os.path.basename(entrada))[0]
    total_arquivo = duracao_midia(a.ffprobe, entrada)
    ini_corte = a.inicio or 0.0
    fim_corte = a.fim
    if a.fragmento:   # modo nuvem: só os parágrafos de um trecho, sem cabeçalho
        sessao = a.sessao or pasta_sessao(a.dados, f"frag-{os.getpid()}")
        os.makedirs(sessao, exist_ok=True)
        estado = Estado(None)
        whisper = Whisper(a.whisper, a.modelo, a.vad_modelo, a.threads, a.idioma,
                          shlex.split(a.whisper_extra or ""))
        escritor = Escritor(a.fragmento, None, None)
        fonte = (FontePCM(entrada, ini_corte, fim_corte) if entrada.endswith(".pcm")
                 else FonteFFmpeg(a.ffmpeg, entrada, ini_corte, fim_corte))
        fim_total = fim_corte if fim_corte is not None else total_arquivo
        transcrever(fonte, whisper, escritor, estado, sessao=sessao, inicio=ini_corte,
                    total=fim_total, bloco=a.bloco, prompt_base=a.prompt,
                    mostrar_texto=not a.silencioso)
        msg = fonte.fechar()
        escritor.fechar()
        if msg:
            avisar(f"(ffmpeg: {msg[-300:]})")
        return 0

    st = os.stat(entrada)
    chave = "arq-" + hashlib.sha1(f"{entrada}|{st.st_size}".encode()).hexdigest()[:10] + "-" + a.nome_modelo
    sessao = a.sessao or pasta_sessao(a.dados, chave)
    estado = Estado(sessao)
    cab = cabecalho(a.tipo or "ARQUIVO DE ÁUDIO", titulo, link=a.link or "",
                    data=a.data or "", modelo=a.nome_modelo,
                    extras=[f"Arquivo: {os.path.basename(entrada)}"] if not a.link else None)

    def fabrica(inicio):
        if entrada.endswith(".pcm"):
            return FontePCM(entrada, inicio, fim_corte)
        return FonteFFmpeg(a.ffmpeg, entrada, inicio, fim_corte)

    executar(a, fabrica, estado=estado, sessao=sessao, titulo=titulo,
             sufixo=a.sufixo or "TRANSCRIÇÃO", cab=cab, total=total_arquivo)
    return 0


def baixar_audio(a, yt: YouTube, url: str, pasta: str) -> str:
    avisar(">> Baixando o áudio do YouTube (só o áudio, para gastar pouca internet)...")
    return yt.baixar(url, a.formato_gravada, pasta)


def cmd_gravada(a) -> int:
    yt = youtube_de(a)
    try:
        info = yt.info(a.url)
    except RuntimeError as e:
        erro(str(e))
        return 1
    avisar(f">> {info['titulo']}")
    if info["status"] in ("is_live", "is_upcoming"):
        avisar(">> Esta live ainda está no ar (ou vai começar). Use a opção AO VIVO: tce aovivo LINK")
        return 3
    if info["status"] == "post_live":
        avisar(">> ATENÇÃO: a live acabou há pouco e o YouTube ainda está processando o vídeo.\n"
               "   O download pode vir incompleto (às vezes só as últimas 2 horas).\n"
               "   Se você gravou a live com o TCE Transcritor, use: tce fiel\n"
               "   Ou tente de novo daqui a algumas horas.")
    sessao = a.sessao or pasta_sessao(a.dados, f"{info['id']}-{a.nome_modelo}")
    estado = Estado(sessao)
    if estado.get("concluido") and not a.refazer and estado.get("txt") and os.path.exists(estado.get("txt")):
        avisar(f">> Este vídeo já foi transcrito com este modelo:\n   {estado.get('txt')}\n"
               "   (para fazer de novo: tce gravada LINK --refazer)")
        return 0
    try:
        audio = baixar_audio(a, yt, info["url"], sessao)
    except RuntimeError as e:
        erro(str(e))
        return 1
    total = duracao_midia(a.ffprobe, audio) or info.get("duracao")
    cab = cabecalho(a.tipo or "VÍDEO GRAVADO (versão fiel)", info["titulo"], info["canal"],
                    info["url"], data_br(info["data"]), a.nome_modelo,
                    extras=[f"Duração: {hms(total)}"] if total else None)
    executar(a, lambda ini: FonteFFmpeg(a.ffmpeg, audio, ini), estado=estado, sessao=sessao,
             titulo=info["titulo"], sufixo=a.sufixo or "FIEL", cab=cab, total=total,
             link=info["url"], video=id_youtube(info["url"]))
    if not a.manter_audio:
        try:
            os.remove(audio)
        except OSError:
            pass
    return 0


def cmd_aovivo(a) -> int:
    yt = youtube_de(a)
    yt.horas_atualizar = float("inf")   # não atrasa o começo da live; se o YouTube barrar tudo,
    try:                                # a captura atualiza o yt-dlp sozinha
        info = yt.info(a.url, rodadas=1, prazo=60)
    except RuntimeError as e:
        if yt.ultimo_tipo == "definitivo":
            erro(str(e))
            return 1
        # barrado (robô, idade, login) ou internet oscilando: começa assim mesmo; a captura
        # continua tentando sozinha, trocando de jeito, até o YouTube liberar o áudio
        info = info_basica_youtube(a.url)
        info["provisorio"] = True
        avisar(">> O YouTube não quis mostrar os dados da live agora. Vou começar assim mesmo")
        avisar("   e insistir sozinho, de vários jeitos, até conectar (não precisa fazer nada).")
        if "idade" in str(e) and not yt.cookies:
            dica_idade()
    avisar(f">> {info['titulo']}")
    if info["status"] in ("was_live", "not_live", "post_live") and not a.forcar:
        avisar(">> Este vídeo não está ao vivo agora. Para vídeos gravados use: tce gravada LINK")
        return 3
    if info["status"] == "is_upcoming":
        avisar(">> A live ainda não começou. Vou esperar e começar sozinho quando entrar no ar.")
    sessao = a.sessao or pasta_sessao(a.dados, f"{info['id']}-aovivo")
    estado = Estado(sessao)
    pcm = os.path.join(sessao, "audio16k.pcm")
    eventos = os.path.join(sessao, "eventos.jsonl")
    if estado.get("concluido") and not a.refazer:
        avisar(">> Esta live já foi transcrita ao vivo. Para a versão fiel: tce fiel")
        return 0
    if info.get("provisorio") and estado.get("titulo"):   # retomada: mantém o título de verdade
        for k in ("titulo", "canal", "data"):
            info[k] = estado.get(k) or info[k]
    if estado.get("processado") and os.path.exists(pcm):
        with open(eventos, "a", encoding="utf-8") as f:   # retomada depois de uma queda
            f.write(json.dumps({"t": os.path.getsize(pcm) / BPS,
                                "msg": "a gravação foi interrompida e retomada; pode faltar um trecho aqui",
                                "hora": time.strftime("%H:%M:%S")}, ensure_ascii=False) + "\n")
    estado.atualizar(tipo="aovivo", url=info["url"], titulo=info["titulo"], canal=info["canal"],
                     data=info["data"], pcm=pcm, id=info["id"])
    captura = Captura(info["url"], pcm, yt, a.ffmpeg, a.formato_aovivo,
                      os.path.join(sessao, "captura.log"), eventos,
                      espera_maxima=float(getattr(a, "espera_live", 1800) or 1800))
    inicio_cap = dt.datetime.now()
    extras = [f"Gravação pelo celular iniciada em {inicio_cap:%d/%m/%Y às %H:%M:%S}."]
    if info.get("inicio_live"):
        try:
            ini_live = dt.datetime.fromtimestamp(int(info["inicio_live"]))
            if ini_live <= inicio_cap:
                extras.append(f"A live começou às {ini_live:%H:%M:%S}.")
        except Exception:
            pass
    cab = cabecalho("AO VIVO (rascunho em tempo real)", info["titulo"], info["canal"],
                    info["url"], data_br(info["data"]) or f"{inicio_cap:%d/%m/%Y}",
                    a.nome_modelo, extras,
                    nota_tempo="Os tempos [hh:mm:ss] contam a partir do início da gravação pelo celular.")
    if "-bs" not in (a.whisper_extra or "") and "--beam-size" not in (a.whisper_extra or ""):
        a.whisper_extra = ("-bs 1 " + (a.whisper_extra or "")).strip()   # rascunho: decodificação rápida
    parada = Parada(lambda: (captura.parar.set(), captura.matar()))
    parada.instalar()
    captura.start()
    avisar(">> Captando o áudio da live. O texto aparece aqui a cada ~25 segundos.")
    avisar(">> Pode apagar a tela. Para parar: Ctrl+C (o Termux tem a tecla CTRL na barra de cima).")
    try:
        executar(a, lambda ini: FontePCM(pcm, ini, seguir=lambda: captura.ativa),
                 estado=estado, sessao=sessao, titulo=info["titulo"], sufixo="AO VIVO",
                 cab=cab, total=None, ao_vivo=True, captura=captura, eventos=eventos,
                 link=info["url"], video=id_youtube(info["url"]) or id_youtube(a.url))
    finally:
        captura.parar.set()
        captura.matar()
    if captura.erro:
        avisar(f">> Aviso da captura: {captura.erro}")
    with open(os.path.join(a.dados, "ultima_live"), "w", encoding="utf-8") as f:
        f.write(sessao + "\n")
    return 0


def sessoes_aovivo(dados: str) -> list[str]:
    pastas = glob.glob(os.path.join(dados, "sessoes", "*-aovivo"))
    pastas = [p for p in pastas if os.path.exists(os.path.join(p, "audio16k.pcm"))]
    return sorted(pastas, key=lambda p: os.path.getmtime(os.path.join(p, "audio16k.pcm")), reverse=True)


def comprimir_audio(ffmpeg: str, pcm: str, destino: str) -> bool:
    r = subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "s16le", "-ar", str(TAXA), "-ac", "1", "-i", pcm,
                        "-c:a", "aac", "-b:a", "48k", destino])
    return r.returncode == 0 and os.path.exists(destino) and os.path.getsize(destino) > 0


def cmd_fiel(a) -> int:
    if a.sessao_aovivo:
        origem = os.path.abspath(os.path.expanduser(a.sessao_aovivo))
    else:
        lista = sessoes_aovivo(a.dados)
        if not lista:
            avisar("Nenhuma live gravada encontrada. Para um vídeo do YouTube use: tce gravada LINK")
            return 1
        origem = lista[0]
    info = ler_json(os.path.join(origem, "estado.json"), {}) or {}
    pcm = os.path.join(origem, "audio16k.pcm")
    if not os.path.exists(pcm):
        avisar(f"Áudio da live não encontrado em {origem}")
        return 1
    titulo = info.get("titulo") or os.path.basename(origem)
    avisar(f">> Versão fiel de: {titulo}")
    sessao = pasta_sessao(a.dados, os.path.basename(origem).replace("-aovivo", "") + f"-fiel-{a.nome_modelo}")
    estado = Estado(sessao)
    total = os.path.getsize(pcm) / BPS
    cab = cabecalho("LIVE GRAVADA PELO CELULAR (versão fiel)", titulo, info.get("canal", ""),
                    info.get("url", ""), data_br(info.get("data")), a.nome_modelo,
                    extras=[f"Duração gravada: {hms(total)}."],
                    nota_tempo="Os tempos [hh:mm:ss] contam a partir do início da gravação pelo celular.")
    txt = executar(a, lambda ini: FontePCM(pcm, ini), estado=estado, sessao=sessao,
                   titulo=titulo, sufixo="FIEL", cab=cab, total=total)
    if a.guardar_audio:
        destino = caminho_livre(os.path.splitext(txt)[0].replace(" - FIEL", "") + " - AUDIO.m4a")
        avisar(">> Guardando o áudio da sessão (m4a) junto do TXT...")
        if comprimir_audio(a.ffmpeg, pcm, destino):
            avisar(f"   {destino}")
            avisar_galeria(destino)
            if not a.manter_audio:
                os.remove(pcm)
    return 0


# ---- legenda automática do YouTube -----------------------------------------

def paragrafos_legenda(palavras):
    """Agrupa pedaços de legenda [(início, texto, fim)] em parágrafos.

    A legenda automática do YouTube marca troca de quem fala com '>>':
    cada '>>' abre um parágrafo novo, iniciado por travessão. Fora isso,
    quebra em pausas de mais de 2,5 s ou em textos longos (no fim da frase).
    """
    pars, atual, t_atual, fim_ant = [], "", None, None

    def fechar():
        texto = re.sub(r"\s+", " ", atual).strip()
        if texto and texto != "—":
            pars.append((t_atual, texto))

    for t, u, fim in palavras:
        u = re.sub(r"\[[^\]]{1,40}\]", " ", u)    # marcas de som: [aplausos], [limpando a garganta]...
        for k, pedaco in enumerate(u.split(">>")):
            troca = k > 0
            if atual and (troca or t - fim_ant > 2.5 or len(atual) > 900
                          or (len(atual) > 450 and atual.rstrip().endswith((".", "?", "!")))):
                fechar()
                atual, t_atual = "", None
            if t_atual is None:
                t_atual = t
                if troca:
                    atual = "— "
            atual += pedaco if not troca else " " + pedaco.lstrip()
        fim_ant = max(fim, fim_ant or 0.0)
    if atual.strip():
        fechar()
    return pars


def json3_paragrafos(caminho: str):
    with open(caminho, encoding="utf-8") as f:
        j = json.load(f)
    palavras = []
    for ev in j.get("events", []):
        segs = ev.get("segs")
        if not segs:
            continue
        t0 = ev.get("tStartMs", 0) / 1000.0
        primeiro = True
        for s in segs:
            u = (s.get("utf8") or "").replace("\n", " ")
            if not u.strip():
                continue
            if primeiro and not u.startswith(" "):
                u = " " + u
            primeiro = False
            t = t0 + s.get("tOffsetMs", 0) / 1000.0
            palavras.append((t, u, t))
    return paragrafos_legenda(palavras)


def escolher_legenda(arquivos: list[str]) -> str | None:
    def idioma(p):
        partes = os.path.basename(p).split(".")
        return partes[-2] if len(partes) >= 3 else ""
    ordem = ["pt-BR", "pt", "pt-orig", "pt-PT"]
    por_idioma = {idioma(p): p for p in arquivos}
    for lang in ordem:
        if lang in por_idioma:
            return por_idioma[lang]
    return arquivos[0] if arquivos else None


def cmd_legenda(a) -> int:
    yt = youtube_de(a)
    try:
        info = yt.info(a.url)
    except RuntimeError as e:
        erro(str(e))
        return 1
    avisar(f">> {info['titulo']}")
    sessao = a.sessao or pasta_sessao(a.dados, f"{info['id']}-legenda")
    for p in glob.glob(os.path.join(sessao, "legenda.*")):
        os.remove(p)
    r = None
    for _ in range(len(yt.ordem)):
        cmd = [a.ytdlp, "--no-warnings", "--no-playlist", "--skip-download", "--write-subs",
               "--write-auto-subs", "--sub-langs", "pt.*,pt", "--sub-format", "json3", *yt.args(),
               "-o", os.path.join(sessao, "legenda.%(ext)s"), info["url"]]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if glob.glob(os.path.join(sessao, "legenda.*.json3")) or r.returncode == 0 \
                or tipo_erro_yt(r.stderr) != "bloqueio":
            break
        avisar(f"   (o YouTube recusou a legenda; tentando {yt.trocar()})")
    arquivos = glob.glob(os.path.join(sessao, "legenda.*.json3"))
    if not arquivos:
        if r.returncode != 0:
            erro(explicar_erro_ytdlp(r.stderr))
        else:
            avisar(">> O YouTube não tem legenda em português para este vídeo "
                   "(ainda não gerou, ou o canal desativou). Use: tce gravada LINK")
        return 1
    escolhida = escolher_legenda(arquivos)
    pars = json3_paragrafos(escolhida)
    pasta = os.path.expanduser(a.pasta_saida)
    os.makedirs(pasta, exist_ok=True)
    txt = caminho_livre(os.path.join(pasta, f"{nome_arquivo(info['titulo'])} - LEGENDA YOUTUBE.txt"))
    cab = [f"LEGENDA DO YOUTUBE (rápida, qualidade menor que a versão fiel)", "",
           f"Título: {info['titulo']}", f"Canal:  {info['canal']}", f"Link:   {info['url']}",
           f"Data:   {data_br(info['data'])}",
           f"Gerado em {dt.datetime.now():%d/%m/%Y %H:%M} a partir da legenda "
           f"({os.path.basename(escolhida).split('.')[-2]}) do próprio YouTube.",
           "A legenda automática do YouTube costuma vir sem pontuação; use a versão fiel para citar.",
           LINHA, ""]
    esc = Escritor(txt, cab, None)
    esc.paragrafos(pars)
    esc.linhas(["", LINHA, f"Fim. {len(pars)} parágrafos."])
    esc.fechar()
    avisar_galeria(txt)
    avisar(f"\n>> Pronto! TXT salvo em:\n   {txt}")
    return 0


# ---- acesso ao YouTube: teste e cookies ------------------------------------

def cmd_youtube_teste(a) -> int:
    """Testa cada jeito de acesso ao YouTube e mostra qual funciona nesta conexão."""
    yt = youtube_de(a)
    yt.preparar()
    avisar(f"yt-dlp {versao_ytdlp(a.ytdlp) or '?'} · conta (cookies): "
           f"{'configurada' if yt.cookies else 'não configurada'}")
    avisar(f"Vídeo de teste: {a.url}")
    funcionou = []
    so = getattr(a, "jeito", None)
    if so and so not in [e[0] for e in yt.ordem]:
        avisar(f">> O jeito '{so}' não está disponível" + (" (conta não configurada)" if so == "cookies" else ""))
        return 1
    for i, (chave, nome, _) in enumerate(yt.ordem):
        if so and chave != so:
            continue
        t0 = time.time()
        j, err = yt._json(a.url, i)
        ok = bool(j and (j.get("formats") or j.get("live_status") == "is_upcoming"))
        if ok and chave == "cookies" and "no longer valid" in (err or "").lower():
            avisar(f"  FALHOU {nome}: os cookies expiraram (o YouTube trocou). Exporte de novo, numa aba "
                   "privativa que você fecha logo depois, e rode: tce cookies")
            continue
        if ok:
            avisar(f"  OK     {nome} ({time.time() - t0:.0f} s, {len(j.get('formats') or [])} formatos)")
            funcionou.append(i)
            if a.rapido:
                break
        else:
            avisar(f"  FALHOU {nome} ({time.time() - t0:.0f} s): {explicar_erro_ytdlp(err)[:160]}")
    if funcionou:
        yt.i = funcionou[0]
        if not so:
            yt.lembrar()
        avisar(">> YouTube OK" + (" com a sua conta." if so == "cookies" else f". Vou usar primeiro: {yt.nome}."))
        return 0
    avisar(">> Nenhum jeito funcionou nesta conexão agora.")
    avisar("   1) Troque de rede (Wi-Fi <-> dados móveis) e rode de novo: tce diagnostico")
    if not yt.cookies:
        avisar("   2) Use a sua conta do YouTube: tce cookies   (resolve a verificação de robô e de idade)")
    else:
        avisar("   2) Os cookies podem ter expirado: exporte de novo e rode: tce cookies")
    return 1


PASTAS_DOWNLOAD = ("~/storage/downloads", "~/storage/shared/Download", "~/Downloads", "~/downloads",
                   "~/Desktop", "~/Área de Trabalho")


def achar_cookies_exportados() -> str | None:
    achados = []
    for pasta in PASTAS_DOWNLOAD:
        pasta = os.path.expanduser(pasta)
        if not os.path.isdir(pasta):
            continue
        try:
            for nome in os.listdir(pasta):
                if "cookie" in nome.lower() and nome.lower().endswith(".txt"):
                    caminho = os.path.join(pasta, nome)
                    achados.append((os.path.getmtime(caminho), caminho))
        except OSError:
            continue
    return max(achados)[1] if achados else None


def filtrar_cookies(texto: str) -> tuple[list[str], bool]:
    """Fica só com os cookies do YouTube (formato Netscape). Devolve (linhas, logado)."""
    linhas, logado = [], False
    for linha in texto.splitlines():
        campos = linha.rstrip("\r").split("\t")
        if len(campos) != 7:
            continue
        dominio = campos[0].replace("#HttpOnly_", "").lstrip(".").lower()
        if dominio == "youtube.com" or dominio.endswith(".youtube.com"):
            linhas.append("\t".join(campos))
            if campos[5] in ("SAPISID", "__Secure-3PAPISID", "__Secure-1PSID", "LOGIN_INFO", "SID"):
                logado = True
    return linhas, logado


def cmd_cookies(a) -> int:
    destino = os.path.expanduser(a.destino or cookies_padrao())
    if a.apagar:
        try:
            os.remove(destino)
            avisar(f">> Cookies apagados ({destino}). O TCE volta a acessar o YouTube sem conta.")
        except FileNotFoundError:
            avisar(">> Não havia cookies configurados.")
        return 0
    origem = os.path.expanduser(a.arquivo) if a.arquivo else achar_cookies_exportados()
    if not origem or not os.path.isfile(origem):
        avisar("Não achei o arquivo de cookies (cookies.txt) na pasta Download.")
        avisar("Exporte primeiro (veja: tce cookies ajuda) ou informe o caminho: tce cookies CAMINHO")
        return 1
    with open(origem, "rb") as f:
        texto = f.read().decode("utf-8", "replace")
    linhas, logado = filtrar_cookies(texto)
    if not linhas:
        avisar(f"O arquivo {origem} não tem cookies do YouTube (ou não está no formato cookies.txt).")
        avisar("Na exportação, abra youtube.com logado e exporte em formato 'Netscape'/cookies.txt.")
        return 1
    os.makedirs(os.path.dirname(destino), exist_ok=True)
    antigo = os.umask(0o077)
    try:
        with open(destino, "w", encoding="utf-8", newline="\n") as f:
            f.write("# Netscape HTTP Cookie File\n# Só os cookies do YouTube (TCE Transcritor)\n\n")
            f.write("\n".join(linhas) + "\n")
    finally:
        os.umask(antigo)
    try:
        os.chmod(destino, 0o600)
    except OSError:
        pass
    avisar(f">> Cookies do YouTube instalados: {len(linhas)} (de {origem})")
    if not logado:
        avisar("   ATENÇÃO: não parece haver login nesses cookies. Para a verificação de idade/robô,")
        avisar("   entre na sua conta no youtube.com antes de exportar.")
    apagar = a.apagar_original
    if apagar is None and sys.stdin.isatty():
        try:
            r = input("Apagar o arquivo exportado da pasta Download? Ele tem os cookies de TODOS os sites "
                      "(recomendado) [S/n] ").strip().lower()
            apagar = r not in ("n", "nao", "não")
        except EOFError:
            apagar = False
    if apagar:
        try:
            os.remove(origem)
            avisar("   Arquivo exportado apagado.")
        except OSError as e:
            avisar(f"   (não consegui apagar {origem}: {e})")
    return 0


# ---- arquivos recentes do aparelho -----------------------------------------

EXTENSOES_MIDIA = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".wmv", ".3gp", ".m4a", ".mp3",
                   ".opus", ".ogg", ".wav", ".aac", ".amr", ".flac", ".wma", ".m4v")


def arquivos_recentes(pastas, limite: int = 15, profundidade: int = 4):
    achados = []
    for pasta in pastas:
        pasta = os.path.expanduser(pasta)
        if not os.path.isdir(pasta):
            continue
        base = pasta.rstrip(os.sep).count(os.sep)
        for raiz, dirs, arqs in os.walk(pasta):
            if raiz.count(os.sep) - base >= profundidade:
                dirs[:] = []
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for a in arqs:
                if a.lower().endswith(EXTENSOES_MIDIA):
                    c = os.path.join(raiz, a)
                    try:
                        st = os.stat(c)
                    except OSError:
                        continue
                    if st.st_size > 100_000:
                        achados.append((st.st_mtime, c, (st.st_dev, st.st_ino)))
    vistos, lista = set(), []
    for _, c, chave in sorted(achados, reverse=True):
        # o mesmo arquivo por dois caminhos (no Mac, ~/downloads é a própria ~/Downloads)
        if chave not in vistos:
            vistos.add(chave)
            lista.append(c)
    return lista[:limite]


def cmd_recentes(a) -> int:
    for c in arquivos_recentes(a.pastas, a.limite):
        print(c)
    return 0


# ---- teste de velocidade ----------------------------------------------------

def cmd_velocidade(a) -> int:
    with wave.open(a.amostra, "rb") as w:
        pcm = w.readframes(w.getnframes())
        taxa = w.getframerate()
    if taxa != TAXA:
        raise SystemExit("a amostra precisa ser WAV 16 kHz mono")
    while len(pcm) / BPS < 20:          # ~20 s de fala, como um bloco ao vivo
        pcm += pcm
    pcm = pcm[: int(25 * BPS)]
    dur = len(pcm) / BPS
    pasta = os.path.join(a.dados, "teste")
    os.makedirs(pasta, exist_ok=True)
    wav = os.path.join(pasta, "amostra.wav")
    gravar_wav(wav, pcm)
    base_extra = shlex.split(a.whisper_extra or "")
    # com o VAD, como na transcrição de verdade (ele também custa tempo)
    vad = a.vad_modelo if a.vad_modelo and os.path.isfile(a.vad_modelo) else None
    sem_gpu = " (sem GPU)" if ("-ng" in base_extra or "--no-gpu" in base_extra) else ""
    avisar(f"Teste com {dur:.0f} s de fala, {a.threads} threads{sem_gpu}:\n")
    for item in a.modelos:
        nome, _, caminho = item.partition("=")
        if not os.path.isfile(caminho):
            continue
        fatores = []
        for extra in (["-bs", "1"], []):          # ao vivo (rápido) e fiel (beam search)
            w = Whisper(a.whisper, caminho, vad, a.threads, "en", base_extra + extra)
            t = time.time()
            try:
                w.transcrever(wav, "", dur)
            except RuntimeError as e:
                avisar(f"  {nome:8s} falhou: {e}")
                break
            fatores.append(dur / (time.time() - t))
        if len(fatores) < 2:
            continue
        rapido, fiel = fatores
        uso = "serve para AO VIVO" if rapido >= 1.6 else "lento para ao vivo"
        avisar(f"  {nome:8s} ao vivo {rapido:4.1f}x ({uso}) · versão fiel {fiel:4.1f}x: "
               f"sessão de 4h em ~{duracao_humana(4 * 3600 / fiel)}")
        print(f"RESULTADO {nome} {rapido:.2f} {fiel:.2f}", flush=True)
    avisar("\n(1x = o tempo da própria sessão; 2x = metade do tempo)")
    return 0


# ---- nuvem (GitHub Actions) -------------------------------------------------

def dividir_partes(ffmpeg: str, ffprobe: str, entrada: str, partes: int,
                   minimo: float = 600.0) -> list[dict]:
    total = duracao_midia(ffprobe, entrada) or 0.0
    partes = max(1, min(int(partes), int(round(total / minimo)) or 1))
    limites = [0.0]
    for i in range(1, partes):
        alvo = total * i / partes
        ini = max(limites[-1] + 60, alvo - 30)
        fonte = FonteFFmpeg(ffmpeg, entrada, ini, ini + 60)
        pcm = fonte.ler(60 * BPS)
        fonte.fechar()
        corte = ini + ponto_de_corte(pcm, 0, len(pcm) / BPS) / TAXA if pcm else alvo
        limites.append(round(corte, 3))
    lista = []
    for i in range(partes):
        lista.append({"parte": i, "inicio": limites[i],
                      "fim": limites[i + 1] if i + 1 < partes else None})
    return lista


def cmd_dividir(a) -> int:
    print(json.dumps(dividir_partes(a.ffmpeg, a.ffprobe, a.entrada, a.partes, a.min_parte)))
    return 0


def cmd_juntar(a) -> int:
    extras = []
    if a.duracao:
        extras.append(f"Duração: {hms(a.duracao)}")
    partes = json.loads(a.partes_json)
    cab = cabecalho(a.tipo, a.titulo, a.canal or "", a.link or "", a.data or "",
                    a.nome_modelo, extras)
    faltando = 0
    os.makedirs(os.path.dirname(os.path.abspath(a.saida)), exist_ok=True)
    with open(a.saida, "w", encoding="utf-8", newline="\n") as out:
        out.write("\n".join(cab) + "\n\n")
        for p in partes:
            frag = os.path.join(a.pasta, f"parte-{int(p['parte']):03d}.txt")
            if os.path.exists(frag):
                with open(frag, encoding="utf-8") as f:
                    out.write(f.read())
            else:
                faltando += 1
                fim = hms(p["fim"]) if p.get("fim") is not None else "o fim"
                out.write(f"[{hms(p['inicio'])}] [ATENÇÃO: o trecho de {hms(p['inicio'])} até {fim} "
                          f"não foi transcrito (falha na nuvem). Rode de novo ou use o celular.]\n")
        out.write("\n" + LINHA + "\n")
        out.write(f"Fim. Transcrição feita na nuvem (GitHub Actions) em {len(partes)} partes em paralelo "
                  f"({dt.datetime.now():%d/%m/%Y %H:%M} UTC).\n")
    if faltando:
        erro(f"{faltando} parte(s) não foram transcritas; o TXT marca os trechos.")
    return 0


class GitHub:
    def __init__(self, repo: str, token: str):
        self.repo = repo
        self.token = token

    def req(self, metodo: str, url: str, dados=None, cabecalhos=None, bruto=False, timeout=60):
        if not url.startswith("http"):
            url = "https://api.github.com" + url
        h = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
             "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "TCE-Transcritor"}
        h.update(cabecalhos or {})
        corpo = dados
        if isinstance(dados, (dict, list)):
            corpo = json.dumps(dados).encode()
            h["Content-Type"] = "application/json"
        # GET pode repetir sem risco: a internet do celular oscila (DNS, troca Wi-Fi/dados)
        tentativas = 8 if metodo == "GET" else 1
        for n in range(tentativas):
            pedido = urllib.request.Request(url, data=corpo, method=metodo, headers=h)
            try:
                return self._abrir(pedido, metodo, bruto, timeout)
            except urllib.error.HTTPError:
                raise
            except (urllib.error.URLError, OSError) as e:
                if n + 1 >= tentativas:
                    raise RuntimeError(f"sem conexão com o GitHub ({getattr(e, 'reason', e)})")
                time.sleep(min(60, 10 * (n + 1)))
        raise RuntimeError("sem conexão com o GitHub")

    def _abrir(self, pedido, metodo, bruto, timeout):
        try:
            with urllib.request.urlopen(pedido, timeout=timeout) as r:
                conteudo = r.read()
        except urllib.error.HTTPError as e:
            texto = e.read().decode("utf-8", "replace")[:500]
            if e.code == 401:
                raise RuntimeError("o token do GitHub foi recusado (expirou ou foi digitado errado). "
                                   "Rode: tce nuvem-configurar")
            if e.code == 403 or e.code == 404 and "Not Found" in texto and metodo != "GET":
                raise RuntimeError(f"o token não tem permissão para isso ({e.code}). Ele precisa de "
                                   "'Contents: Read and write' e 'Actions: Read and write'. Rode: tce nuvem-configurar")
            raise RuntimeError(f"GitHub respondeu {e.code}: {texto}")
        if bruto:
            return conteudo
        return json.loads(conteudo) if conteudo else None


class _LeitorProgresso:
    def __init__(self, f, total: int):
        self.f, self.total, self.lido, self.ultimo = f, total, 0, 0.0

    def read(self, n=-1):
        d = self.f.read(65536 if n is None or n < 0 else n)
        self.lido += len(d)
        if time.time() - self.ultimo > 2 or self.lido >= self.total:
            self.ultimo = time.time()
            print(f"\r   enviando: {100 * self.lido / max(1, self.total):5.1f}% "
                  f"({self.lido / 1e6:.1f} de {self.total / 1e6:.1f} MB)", end="", flush=True)
        return d

    def __len__(self):
        return self.total


def ler_token(a) -> str | None:
    token_arq = os.path.expanduser(a.token_arquivo)
    if not os.path.exists(token_arq):
        avisar("Falta configurar o acesso ao GitHub. Rode: tce nuvem-configurar")
        return None
    with open(token_arq, encoding="utf-8") as f:
        return f.read().strip()


def cmd_nuvem_testar(a) -> int:
    token = ler_token(a)
    if not token:
        return 1
    gh = GitHub(a.repo, token)
    try:
        repo = gh.req("GET", f"/repos/{a.repo}")
        gh.req("GET", f"/repos/{a.repo}/actions/workflows/transcrever.yml")
    except RuntimeError as e:
        erro(str(e))
        if "404" in str(e):
            avisar("O repositório ou o arquivo .github/workflows/transcrever.yml não foi encontrado "
                   f"no ramo principal de {a.repo}.")
        return 1
    avisar(f"Acesso OK ao repositório {repo['full_name']} (ramo {repo['default_branch']}).")
    if repo.get("private"):
        avisar("Atenção: repositório privado usa os minutos gratuitos do GitHub (2.000/mês). "
               "Em repositório público é ilimitado.")
    else:
        avisar("Repositório público: a nuvem é gratuita e sem limite de minutos, "
               "mas os TXT ficam visíveis para quem abrir o repositório.")
    return 0


def cmd_nuvem_baixar(a) -> int:
    """Baixa um TXT pronto da nuvem (pasta transcricoes/ do repositório): o mais recente,
    ou o que tiver TRECHO no nome. Serve para quando o celular parou de esperar."""
    token = ler_token(a)
    if not token:
        return 1
    gh = GitHub(a.repo, token)
    try:
        ramo = gh.req("GET", f"/repos/{a.repo}")["default_branch"]
        itens = gh.req("GET", f"/repos/{a.repo}/contents/transcricoes?ref={ramo}") or []
        nomes = [i["name"] for i in itens if i.get("name", "").endswith(".txt")]
        if a.trecho:
            t = a.trecho.lower()
            nomes = [n for n in nomes if t in n.lower()]
        else:   # o mais recente: o do último commit que mexeu na pasta
            commits = gh.req("GET", f"/repos/{a.repo}/commits?sha={ramo}&path=transcricoes&per_page=5") or []
            recentes = []
            for c in commits:
                det = gh.req("GET", f"/repos/{a.repo}/commits/{c['sha']}")
                for f in det.get("files", []):
                    n = os.path.basename(f["filename"])
                    if f["filename"].startswith("transcricoes/") and n in nomes and n not in recentes:
                        recentes.append(n)
                if recentes:
                    break
            nomes = recentes[:1]
        if not nomes:
            erro("Nenhuma transcrição encontrada na nuvem" + (f" com '{a.trecho}'" if a.trecho else "") + ".")
            return 1
        destino_pasta = os.path.expanduser(a.pasta_saida)
        os.makedirs(destino_pasta, exist_ok=True)
        for nome in nomes[:5]:
            conteudo = gh.req("GET", f"/repos/{a.repo}/contents/transcricoes/"
                                     f"{urllib.parse.quote(nome)}?ref={ramo}",
                              cabecalhos={"Accept": "application/vnd.github.raw"},
                              bruto=True, timeout=180)
            destino = caminho_livre(os.path.join(destino_pasta, nome))
            with open(destino, "wb") as f:
                f.write(conteudo)
            avisar_galeria(destino)
            avisar(f">> TXT salvo em:\n   {destino}")
        return 0
    except RuntimeError as e:
        erro(str(e))
        return 1


def cmd_nuvem(a) -> int:
    token = ler_token(a)
    if not token:
        return 1
    gh = GitHub(a.repo, token)
    alvo = a.entrada
    titulo, link, canal, data = a.titulo, a.link or "", "", ""
    try:
        if re.match(r"^(https?://|www\.|youtu)", alvo):
            yt = youtube_de(a)
            info = yt.info(alvo)
            avisar(f">> {info['titulo']}")
            if info["status"] in ("is_live", "is_upcoming"):
                avisar(">> Esta live ainda está no ar. Use AO VIVO agora e mande para a nuvem quando acabar "
                       "(tce nuvem fiel).")
                return 3
            pasta_audio = pasta_sessao(a.dados, f"{info['id']}-nuvem")
            entrada = baixar_audio(a, yt, info["url"], pasta_audio)
            titulo = titulo or info["titulo"]
            link, canal, data = info["url"], info["canal"], data_br(info["data"])
        elif os.path.isdir(os.path.expanduser(alvo)):
            pasta_live = os.path.abspath(os.path.expanduser(alvo))
            est = ler_json(os.path.join(pasta_live, "estado.json"), {}) or {}
            entrada = os.path.join(pasta_live, "audio16k.pcm")
            if not os.path.exists(entrada):
                raise RuntimeError(f"não achei o áudio da live em {pasta_live}")
            titulo = titulo or est.get("titulo") or os.path.basename(pasta_live)
            link, canal, data = est.get("url", ""), est.get("canal", ""), data_br(est.get("data"))
        else:
            entrada = os.path.abspath(os.path.expanduser(alvo))
            if not os.path.isfile(entrada):
                raise RuntimeError(f"arquivo não encontrado: {entrada}")
            titulo = titulo or os.path.splitext(os.path.basename(entrada))[0]
    except RuntimeError as e:
        erro(str(e))
        return 1

    ident = time.strftime("%Y%m%d%H%M%S") + hashlib.sha1(entrada.encode()).hexdigest()[:4]
    pasta = pasta_sessao(a.dados, f"envio-{ident}")
    try:
        repo = gh.req("GET", f"/repos/{a.repo}")
        ramo = repo["default_branch"]

        avisar(">> 1/4 Compactando o áudio para enviar...")
        base_cmd = [a.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
        if entrada.endswith(".pcm"):
            base_cmd += ["-f", "s16le", "-ar", str(TAXA), "-ac", "1"]
        base_cmd += ["-i", entrada, "-vn", "-ac", "1", "-ar", "16000"]
        opus = os.path.join(pasta, f"{ident}.ogg")
        tipo = "application/ogg"
        if subprocess.run(base_cmd + ["-c:a", "libopus", "-b:a", "32k", "-application", "voip", opus],
                          stderr=subprocess.DEVNULL).returncode != 0:
            opus = os.path.join(pasta, f"{ident}.m4a")      # ffmpeg sem libopus: AAC
            tipo = "audio/mp4"
            if subprocess.run(base_cmd + ["-c:a", "aac", "-b:a", "48k", opus]).returncode != 0:
                raise RuntimeError("não consegui compactar o áudio com o ffmpeg")
        tamanho = os.path.getsize(opus)

        avisar(f">> 2/4 Enviando {tamanho / 1e6:.0f} MB para o GitHub...")
        try:
            rel = gh.req("GET", f"/repos/{a.repo}/releases/tags/audios")
        except RuntimeError:
            rel = gh.req("POST", f"/repos/{a.repo}/releases", {
                "tag_name": "audios", "target_commitish": ramo, "prerelease": True,
                "name": "Áudios temporários (TCE Transcritor)",
                "body": "Áudios enviados pelo comando `tce nuvem` para transcrição. "
                        "Cada um é apagado automaticamente quando a transcrição termina."})
        with open(opus, "rb") as f:
            asset = gh.req("POST", f"https://uploads.github.com/repos/{a.repo}/releases/{rel['id']}"
                           f"/assets?name={urllib.parse.quote(os.path.basename(opus))}",
                           _LeitorProgresso(f, tamanho),
                           {"Content-Type": tipo, "Content-Length": str(tamanho)},
                           timeout=900)
        print()

        avisar(">> 3/4 Pedindo a transcrição na nuvem...")
        nome_txt = f"{nome_arquivo(titulo)} - {a.sufixo}.txt"
        gh.req("POST", f"/repos/{a.repo}/actions/workflows/transcrever.yml/dispatches", {
            "ref": ramo, "inputs": {
                "audio": asset["browser_download_url"], "titulo": titulo[:200],
                "arquivo": nome_txt, "modelo": a.modelo_nuvem, "partes": str(a.partes),
                "link": link[:300], "canal": canal[:100], "data": data, "id": ident}})
        run = None
        for _ in range(50):
            time.sleep(6)
            runs = gh.req("GET", f"/repos/{a.repo}/actions/workflows/transcrever.yml/runs"
                                 f"?event=workflow_dispatch&per_page=20")
            for r_ in runs.get("workflow_runs", []):
                if ident in (r_.get("display_title") or ""):
                    run = r_
                    break
            if run:
                break
        if not run:
            raise RuntimeError("a nuvem não iniciou a transcrição (veja a aba Actions do repositório)")
        avisar(f"   Acompanhe também pelo navegador: {run['html_url']}")

        avisar(">> 4/4 Transcrevendo na nuvem (pode deixar o celular de lado)...")
        avisar("   (se a espera parar, a nuvem continua; depois rode: tce nuvem-baixar)")
        inicio = time.time()
        while True:
            time.sleep(30)
            try:
                r_ = gh.req("GET", f"/repos/{a.repo}/actions/runs/{run['id']}")
            except RuntimeError as e:   # internet do celular oscilou: tenta de novo
                avisar(f"   (sem resposta do GitHub: {e}; tentando de novo)")
                time.sleep(30)
                continue
            try:
                jobs = gh.req("GET", f"/repos/{a.repo}/actions/runs/{run['id']}/jobs?per_page=50")["jobs"]
                partes = [j for j in jobs if j["name"].startswith("transcrever")]
                feitas = sum(1 for j in partes if j["status"] == "completed")
                detalhe = f"partes prontas: {feitas} de {len(partes)}" if partes else "preparando o áudio"
            except Exception:
                detalhe = r_.get("status", "")
            avisar(f"   {duracao_humana(time.time() - inicio)} · {detalhe}")
            notificar(a.notificar, "TCE: transcrevendo na nuvem", detalhe)
            if r_["status"] == "completed":
                break
        try:
            conteudo = gh.req("GET", f"/repos/{a.repo}/contents/transcricoes/"
                                     f"{urllib.parse.quote(nome_txt)}?ref={ramo}",
                              cabecalhos={"Accept": "application/vnd.github.raw"},
                              bruto=True, timeout=180)
        except RuntimeError:
            conteudo = None
        if conteudo is None:
            raise RuntimeError(f"a transcrição na nuvem falhou ({r_['conclusion']}). "
                               f"Detalhes: {r_['html_url']}")
        if r_["conclusion"] != "success":
            avisar(">> ATENÇÃO: parte da transcrição falhou; os trechos faltantes estão marcados no TXT.")
        destino_pasta = os.path.expanduser(a.pasta_saida)
        os.makedirs(destino_pasta, exist_ok=True)
        destino = caminho_livre(os.path.join(destino_pasta, nome_txt))
        with open(destino, "wb") as f:
            f.write(conteudo)
        avisar_galeria(destino)
        notificar(a.notificar, "TCE Transcritor: pronto", nome_txt, fixa=False)
        avisar(f"\n>> Pronto! TXT salvo em:\n   {destino}")
        shutil.rmtree(pasta, ignore_errors=True)
        return 0
    except RuntimeError as e:
        erro(str(e))
        return 1


# ----------------------------------------------------------------------------
# linha de comando
# ----------------------------------------------------------------------------

def pasta_saida_padrao() -> str:
    for base in ("~/storage/downloads", "~/Downloads"):
        if os.path.isdir(os.path.expanduser(base)):
            return os.path.join(os.path.expanduser(base), "TCE-Transcricoes")
    return os.path.expanduser("~/TCE-Transcricoes")


def threads_padrao() -> int:
    try:
        return max(1, min(4, os.cpu_count() or 4))
    except Exception:
        return 4


def opcoes_youtube(p: argparse.ArgumentParser, com_ytdlp: bool = True) -> None:
    if com_ytdlp:
        p.add_argument("--ytdlp", default=os.environ.get("TCE_YTDLP", "yt-dlp"))
        p.add_argument("--dados", default=os.environ.get("TCE_DADOS", os.path.expanduser("~/.local/share/tce")))
    p.add_argument("--cookies", default=cookies_padrao(),
                   help="cookies.txt da sua conta do YouTube (instale com: tce cookies)")
    p.add_argument("--sem-atualizar", action="store_true",
                   default=os.environ.get("TCE_SEM_ATUALIZAR") == "1",
                   help="não atualiza o yt-dlp sozinho")


def opcoes_comuns(p: argparse.ArgumentParser) -> None:
    dados = os.environ.get("TCE_DADOS", os.path.expanduser("~/.local/share/tce"))
    p.add_argument("--whisper", default=os.environ.get("TCE_WHISPER", "whisper-cli"))
    p.add_argument("--modelo", default=os.environ.get("TCE_MODELO", ""))
    p.add_argument("--nome-modelo", default=os.environ.get("TCE_NOME_MODELO", ""))
    p.add_argument("--vad-modelo", default=os.environ.get("TCE_VAD", ""))
    p.add_argument("--threads", type=int, default=int(os.environ.get("TCE_THREADS", threads_padrao())))
    p.add_argument("--idioma", default=os.environ.get("TCE_IDIOMA", "pt"))
    p.add_argument("--prompt", default=os.environ.get("TCE_PROMPT", PROMPT_PADRAO))
    p.add_argument("--whisper-extra", default=os.environ.get("TCE_WHISPER_EXTRA", ""))
    p.add_argument("--bloco", type=float, default=None,
                   help="segundos por bloco (ao vivo ~25, arquivos ~300)")
    p.add_argument("--pasta-saida", default=os.environ.get("TCE_SAIDA", pasta_saida_padrao()))
    p.add_argument("--dados", default=dados)
    p.add_argument("--sessao", default=None)
    p.add_argument("--ffmpeg", default=os.environ.get("TCE_FFMPEG", "ffmpeg"))
    p.add_argument("--ffprobe", default=os.environ.get("TCE_FFPROBE", "ffprobe"))
    p.add_argument("--ytdlp", default=os.environ.get("TCE_YTDLP", "yt-dlp"))
    opcoes_youtube(p, com_ytdlp=False)
    p.add_argument("--painel", default=os.environ.get("TCE_PAINEL", "auto"),
                   help="página no navegador com o texto ao vivo: auto (só ao vivo), sim, nao")
    p.add_argument("--porta-painel", type=int, default=int(os.environ.get("TCE_PORTA_PAINEL", "8765")))
    p.add_argument("--nao-abrir", dest="abrir_painel", action="store_false",
                   default=os.environ.get("TCE_ABRIR_PAINEL", "1") != "0",
                   help="não abre o navegador sozinho (o endereço aparece na tela)")
    p.add_argument("--pauta", default=os.environ.get("TCE_PAUTA", "auto"),
                   help="processos para avisar quando citados: auto (a pauta salva, se recente), nao, ou um arquivo")
    p.add_argument("--aviso-pauta", action="store_true", default=os.environ.get("TCE_AVISO_PAUTA") == "1",
                   help="notificação do Android quando um processo da pauta for citado")
    p.add_argument("--espera-live", type=float, default=float(os.environ.get("TCE_ESPERA_LIVE", "1800")),
                   help="segundos tentando (re)conectar à live antes de desistir")
    p.add_argument("--formato-aovivo", default=os.environ.get("TCE_FORMATO_AOVIVO", "ba/91/92/93/94/w"))
    p.add_argument("--formato-gravada", default=os.environ.get("TCE_FORMATO_GRAVADA", "ba[abr<=?96]/ba/b"))
    p.add_argument("--notificar", action="store_true", default=os.environ.get("TCE_NOTIFICAR") == "1")
    p.add_argument("--refazer", action="store_true", help="ignora o que já foi feito e começa do zero")
    p.add_argument("--manter-audio", action="store_true", default=os.environ.get("TCE_MANTER_AUDIO") == "1")
    p.add_argument("--guardar-audio", action="store_true", default=os.environ.get("TCE_GUARDAR_AUDIO", "1") == "1")
    p.add_argument("--tipo", default=None)
    p.add_argument("--sufixo", default=None)


def principal(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="motor.py", description="TCE Transcritor - motor")
    ap.add_argument("--versao", action="version", version=VERSAO)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("info", help="mostra título e situação de um link")
    p.add_argument("url")
    p.add_argument("--rapido", action="store_true", help="no máximo ~1 min e sem atualizar o yt-dlp")
    opcoes_youtube(p)

    p = sub.add_parser("youtube-teste", help="testa cada jeito de acessar o YouTube")
    p.add_argument("url", nargs="?", default="https://www.youtube.com/watch?v=jNQXAC9IVRw")
    p.add_argument("--rapido", action="store_true", help="para no primeiro que funcionar")
    p.add_argument("--jeito", default=None, help="testa só este jeito (ex.: cookies)")
    opcoes_youtube(p)

    p = sub.add_parser("cookies", help="instala o cookies.txt da sua conta do YouTube")
    p.add_argument("arquivo", nargs="?", default=None, help="cookies.txt exportado (padrão: o mais recente do Download)")
    p.add_argument("--destino", default=None)
    p.add_argument("--apagar", action="store_true", help="remove os cookies instalados")
    p.add_argument("--apagar-original", action="store_true", default=None)
    p.add_argument("--manter-original", dest="apagar_original", action="store_false")

    p = sub.add_parser("pauta", help="salva a pauta da sessão (avisa quando cada processo for citado)")
    p.add_argument("arquivo", nargs="?", default=None, help=".docx, .pdf, .txt ou - (texto colado)")
    p.add_argument("--limpar", action="store_true", help="apaga a pauta salva")
    p.add_argument("--mostrar", action="store_true", help="só mostra a pauta salva")
    p.add_argument("--dados", default=os.environ.get("TCE_DADOS", os.path.expanduser("~/.local/share/tce")))

    p = sub.add_parser("aovivo", help="transcreve uma live em tempo real")
    p.add_argument("url")
    p.add_argument("--forcar", action="store_true")
    opcoes_comuns(p)

    p = sub.add_parser("gravada", help="baixa o áudio de um vídeo e faz a transcrição completa")
    p.add_argument("url")
    opcoes_comuns(p)

    p = sub.add_parser("arquivo", help="transcreve um arquivo de áudio/vídeo do celular")
    p.add_argument("entrada")
    p.add_argument("--titulo", default=None)
    p.add_argument("--link", default=None)
    p.add_argument("--data", default=None)
    p.add_argument("--inicio", type=float, default=None)
    p.add_argument("--fim", type=float, default=None)
    p.add_argument("--fragmento", default=None, help="(nuvem) grava só os parágrafos neste arquivo")
    p.add_argument("--silencioso", action="store_true")
    opcoes_comuns(p)

    p = sub.add_parser("fiel", help="refaz uma live gravada pelo celular com o modelo grande")
    p.add_argument("sessao_aovivo", nargs="?", default=None)
    opcoes_comuns(p)

    p = sub.add_parser("legenda", help="baixa a legenda automática do YouTube como TXT")
    p.add_argument("url")
    opcoes_comuns(p)

    p = sub.add_parser("recentes", help="lista os vídeos/áudios mais recentes destas pastas")
    p.add_argument("pastas", nargs="+")
    p.add_argument("--limite", type=int, default=15)

    p = sub.add_parser("velocidade", help="mede a velocidade dos modelos neste aparelho")
    p.add_argument("--amostra", required=True)
    p.add_argument("modelos", nargs="+", help="nome=caminho")
    opcoes_comuns(p)

    p = sub.add_parser("dividir", help="(nuvem) acha pontos de corte para dividir o áudio")
    p.add_argument("entrada")
    p.add_argument("--partes", type=int, default=8)
    p.add_argument("--min-parte", type=float, default=600.0, help="segundos mínimos por parte")
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--ffprobe", default="ffprobe")

    p = sub.add_parser("juntar", help="(nuvem) junta os pedaços num TXT só")
    p.add_argument("--pasta", required=True, help="pasta com parte-000.txt, parte-001.txt...")
    p.add_argument("--partes-json", required=True)
    p.add_argument("--saida", required=True)
    p.add_argument("--titulo", required=True)
    p.add_argument("--tipo", default="TRANSCRIÇÃO NA NUVEM (versão fiel)")
    p.add_argument("--canal", default="")
    p.add_argument("--link", default="")
    p.add_argument("--data", default="")
    p.add_argument("--nome-modelo", default="")
    p.add_argument("--duracao", type=float, default=None)

    p = sub.add_parser("nuvem-testar", help="confere o acesso ao GitHub")
    p.add_argument("--repo", default=os.environ.get("TCE_REPO", "FaithfulSnake/TCETranscritor"))
    p.add_argument("--token-arquivo", default=os.environ.get("TCE_TOKEN", "~/.config/tce/token"))

    p = sub.add_parser("nuvem-baixar", help="baixa um TXT já pronto na nuvem (o mais recente)")
    p.add_argument("trecho", nargs="?", default="", help="parte do nome do TXT (opcional)")
    p.add_argument("--repo", default=os.environ.get("TCE_REPO", "FaithfulSnake/TCETranscritor"))
    p.add_argument("--token-arquivo", default=os.environ.get("TCE_TOKEN", "~/.config/tce/token"))
    p.add_argument("--pasta-saida", default=os.environ.get("TCE_SAIDA", pasta_saida_padrao()))

    p = sub.add_parser("nuvem", help="transcreve no GitHub Actions (link, arquivo ou live gravada)")
    p.add_argument("entrada", help="link do YouTube, arquivo de áudio ou pasta de uma live gravada")
    p.add_argument("--titulo", default=None)
    p.add_argument("--link", default=None)
    p.add_argument("--repo", default=os.environ.get("TCE_REPO", "FaithfulSnake/TCETranscritor"))
    p.add_argument("--token-arquivo", default=os.environ.get("TCE_TOKEN", "~/.config/tce/token"))
    p.add_argument("--modelo-nuvem", default=os.environ.get("TCE_MODELO_NUVEM", "turbo"))
    p.add_argument("--partes", type=int, default=int(os.environ.get("TCE_PARTES_NUVEM", "16")))
    opcoes_comuns(p)

    a = ap.parse_args(argv)
    if getattr(a, "bloco", 0) is None:
        a.bloco = 25.0 if a.cmd == "aovivo" else 300.0
    if hasattr(a, "nome_modelo") and not a.nome_modelo and getattr(a, "modelo", ""):
        a.nome_modelo = os.path.basename(a.modelo).replace("ggml-", "").replace(".bin", "")
    if a.cmd in ("aovivo", "gravada", "arquivo", "fiel") and not a.modelo:
        raise SystemExit("Informe o modelo (--modelo) - normalmente o comando 'tce' faz isso.")
    if hasattr(a, "sufixo") and a.cmd == "nuvem" and not a.sufixo:
        a.sufixo = "FIEL (nuvem)"
    funcoes = {"info": cmd_info, "aovivo": cmd_aovivo, "gravada": cmd_gravada,
               "arquivo": cmd_arquivo, "fiel": cmd_fiel, "legenda": cmd_legenda,
               "velocidade": cmd_velocidade, "dividir": cmd_dividir, "juntar": cmd_juntar,
               "nuvem": cmd_nuvem, "nuvem-testar": cmd_nuvem_testar, "recentes": cmd_recentes,
               "nuvem-baixar": cmd_nuvem_baixar, "youtube-teste": cmd_youtube_teste,
               "cookies": cmd_cookies, "pauta": cmd_pauta}
    return funcoes[a.cmd](a)


def _sigterm(sig, frame):
    """O Android/`kill` pedem para encerrar: trata como Ctrl+C (o progresso já está salvo)."""
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _sigterm)
    try:
        sys.exit(principal())
    except KeyboardInterrupt:
        avisar("\n>> Interrompido.")
        sys.exit(130)
