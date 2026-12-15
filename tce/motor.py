#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Taqui (o antigo TCE Transcritor) - motor de transcrição.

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
import math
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
TERMUX = "com.termux" in os.environ.get("PREFIX", "")
# Filhos (whisper, ffmpeg, yt-dlp) não recebem o Ctrl+C do terminal: quem decide parar é o motor.
SESSAO_PROPRIA = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS
                  else {"start_new_session": True})
TAXA = 16000           # amostras por segundo
BPS = TAXA * 2         # bytes por segundo (PCM 16 bits mono)
LINHA = "=" * 72

PROMPT_GERAL = "Transcrição em português do Brasil, com pontuação e nomes próprios com maiúscula."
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

# o que o whisper-cli imprime a cada segmento: "[00:00:01.200 --> 00:00:04.000]  texto"
_RX_SEGMENTO = re.compile(r"^\[(\d+):(\d\d):(\d\d(?:\.\d+)?) --> [^\]]*\]\s*(.*)$")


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

    def _rodar(self, cmd: list[str], limite: float, ao_segmento=None) -> tuple[int, bytes]:
        """Roda o whisper-cli. Com `ao_segmento`, lê o que ele imprime enquanto decodifica
        (cada segmento sai na hora, com o tempo) e avisa: é a prévia do vídeo gravado."""
        if ao_segmento is None:
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=limite, **SESSAO_PROPRIA)
            return r.returncode, r.stderr or b""
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, **SESSAO_PROPRIA)
        err: list[bytes] = []
        leitor = threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)
        leitor.start()
        estourou = threading.Event()

        def matar():
            estourou.set()
            try:
                p.kill()
            except Exception:
                pass
        relogio = threading.Timer(limite, matar)
        relogio.daemon = True
        relogio.start()
        try:
            for linha in iter(p.stdout.readline, b""):
                m = _RX_SEGMENTO.match(linha.decode("utf-8", "replace").strip())
                if m:
                    try:
                        ao_segmento(int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]), m[4])
                    except Exception:  # noqa: BLE001 - a prévia nunca atrapalha a transcrição
                        pass
            p.wait()
        except BaseException:
            matar()
            p.wait()
            raise
        finally:
            relogio.cancel()
            try:
                p.stdout.close()
            except Exception:
                pass
        leitor.join(10)
        try:
            p.stderr.close()
        except Exception:
            pass
        if estourou.is_set():
            raise subprocess.TimeoutExpired(cmd, limite)
        return p.returncode, b"".join(err)

    def transcrever(self, wav: str, prompt: str = "", duracao: float = 30.0, ao_segmento=None):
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
                codigo, stderr = self._rodar(self._comando(wav, base, prompt, vad), limite, ao_segmento)
            except subprocess.TimeoutExpired:
                ultimo = f"o whisper passou de {int(limite)} s sem responder"
                continue
            if codigo == 0:
                return self._ler_json(js)
            saida = (stderr or b"").decode("utf-8", "replace").strip()
            ultimo = saida[-600:] or f"código de saída {codigo}"
            if codigo in (-4, 132):
                raise RuntimeError(
                    "o whisper.cpp usou instruções que este processador não tem "
                    "(Illegal instruction). Rode: tce reparar")
            if codigo in (-9, 137):
                ultimo = ("o sistema encerrou o whisper (falta de memória"
                          + (" ou a proteção do Android que fecha programas pesados; "
                             "veja: tce celular)" if TERMUX else "; feche outros programas)"))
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


def embed_youtube(video: str) -> bool | None:
    """O canal deixa este vídeo tocar dentro de outra página (o player do painel)?
    Pergunta ao oEmbed do YouTube: 401/403 = o dono não deixa (o canal do TCE-MA é assim).
    None = não deu para saber (sem rede, vídeo que não é do YouTube...)."""
    if not video or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        return None
    q = urllib.parse.urlencode({"url": f"https://www.youtube.com/watch?v={video}", "format": "json"})
    req = urllib.request.Request(f"https://www.youtube.com/oembed?{q}",
                                 headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "pt-BR"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        return False if e.code in (401, 403) else None
    except Exception:
        return None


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
            municipio = re.search(r"(?:[Pp]refeitura(?: [Mm]unicipal)?|C[âa]mara(?: [Mm]unicipal)?|[Mm]unic[íi]pio|"
                                  r"[Ff]undo [Mm]unicipal [^.;,]{0,40}?)\s+de\s+([A-ZÁ-Ú][\wÀ-ú'-]+"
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


def _ano_max() -> int:
    return time.localtime().tm_year + 1


def _ano_de_tres(a: str) -> str | None:
    """'219' -> '2019', '220' -> '2020' (a legenda escreve assim 'dois mil e dezenove')."""
    return "20" + a[1:] if len(a) == 3 and a[0] == "2" and int(a[1:]) <= _ano_max() % 100 else None


def _separar_colado(dig: str) -> tuple[str, str] | None:
    """Número de processo com o ano grudado (legenda automática, Whisper):
    '30912025' -> ('3091', '2025'); '5734219' -> ('5734', '2019'); '625125' -> ('6251', '2025').
    Número de processo do TCE tem até 5 algarismos: 6 ou mais é número + ano."""
    n = len(dig)
    if n < 6 or not dig.isdigit() or dig[0] == "0":
        return None
    if n >= 7 and 1990 <= int(dig[-4:]) <= _ano_max() and 3 <= n - 4 <= 5:
        return dig[:-4], dig[-4:]
    if n == 7 and _ano_de_tres(dig[-3:]):
        return dig[:-3], _ano_de_tres(dig[-3:])
    if n in (6, 7) and 10 <= int(dig[-2:]) <= _ano_max() % 100:
        return dig[:-2], "20" + dig[-2:]
    return None


def _ano_depois(norm: str, fim: int) -> tuple[str | None, int]:
    """Ano dito logo depois do número ('/2025', 'barra 25', 'de 2025'). Devolve (ano, onde acaba)."""
    depois = norm[fim:fim + 40]
    m = re.match(r"\s*(?:/|barra|bar|-|traco|,)?\s*(?:(?:do|de) )?(?:ano (?:de )?)?(\d{4}|\d{2})(?!\d)(?![.,]\d)", depois)
    if not m:
        m = re.match(r"\s*(?:/|barra|bar)\s*(2\d\d)(?!\d)(?![.,]\d)", depois)    # '5734/219'
        a = _ano_de_tres(m.group(1)) if m else None
        return (a, fim + m.end()) if a else (None, fim)
    a = m.group(1)
    if len(a) == 2:
        resto = depois[m.end():]
        barra = re.match(r"\s*(/|barra|bar|-|traco)", depois)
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
                    if not ano and perto and not moeda and _separar_colado(valor):
                        valor, ano = _separar_colado(valor)     # '30912025': número e ano grudados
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
            return [{**{k: it.get(k) for k in ("num", "ano", "rotulo", "desc", "relator", "municipio", "nomes")},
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
    if chave in ("nao", "0", "no", "off", "desligar") or (perfil_geral(a) and chave == "auto"):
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
# relatorias: o que foi decidido em cada processo relatado, e filtros do usuário
# ----------------------------------------------------------------------------
# No TCE-MA cada relator lê os seus processos ("Processo 3858 de 2025, prestação de
# contas anual de governo, município de ...") e diz o voto ("voto propondo ao plenário
# emitir parecer prévio pela desaprovação..."); o presidente depois aprova o lote
# ("considerando todos aprovados na forma relatada"). Então o resultado é o voto do
# relator. O parecer do Ministério Público e da unidade técnica contam só como indício.

NATUREZAS = {
    "contas_governo": "Contas de governo",
    "contas_gestao": "Contas de gestão",
    "tomada_contas": "Tomada de contas especial",
    "representacao": "Representação",
    "denuncia": "Denúncia",
    "recurso": "Recurso",
    "embargos": "Embargos de declaração",
    "auditoria": "Auditoria/fiscalização",
    "consulta": "Consulta",
    "pessoal": "Admissão/aposentadoria/pensão",
    "gestao_fiscal": "Gestão fiscal",
}
_NATUREZA_RE = [(k, re.compile(p)) for k, p in (
    # o Whisper escreve "conta no áudio de governo", "conta no ar de governo" etc.
    ("contas_governo", r"\bcontas?\W+(?:\w+\W+){0,2}?de governo\b|\bcontas?\W+(?:\w+\W+){0,2}?do "
                       r"(?:prefeito|governador)\b"),
    ("contas_gestao", r"\bcontas?\W+(?:\w+\W+){0,3}?de gest(?:ores|ao|or)\b|\bcontas? (?:anua(?:l|is) )?(?:dos|de) "
                      r"ordenadores"),
    ("tomada_contas", r"\btomadas? de contas?\b"),
    ("representacao", r"\brepresentac(?:ao|oes)\b"),
    ("denuncia", r"\bdenuncia\b"),
    ("recurso", r"\brecursos? (?:de |do )?(?:reconsideracao|revisao|ordinario)|\bpedido de reconsideracao|"
                r"\breconsideracao\b"),
    ("embargos", r"\bembargos?\b"),
    ("auditoria", r"\bauditorias?\b|\bfiscalizac(?:ao|oes) ordenad|\blevantamento\b|\binspec(?:ao|oes)\b|"
                  r"\bmonitoramento\b"),
    ("consulta", r"\bconsulta\b"),
    ("pessoal", r"\baposentadorias?\b|\bpens(?:ao|oes)\b|\badmiss(?:ao|oes)\b|\batos? de pessoal\b"),
    ("gestao_fiscal", r"\bgestao fiscal\b|\brgf\b"),
)]
_NATUREZA_QUALQUER = re.compile("|".join(rx.pattern for _, rx in _NATUREZA_RE))
# o que o relator costuma dizer logo depois do número, quando começa um processo
_DEPOIS_DO_INICIO = re.compile(r"\bprest\w* de contas?\b|\bcamara municipal\b|\bprefeitura\b|\bmunicipio de\b|"
                               r"\bexercicio\b|\bresponsave(?:l|is)\b|\btrata(?:-se)?\b|\bcuida-se\b|"
                               r"\binteressad[oa]\b|\bde relatoria\b")

ENTES = {"camara": "Câmara Municipal", "prefeitura": "Prefeitura/Município", "estado": "Órgão do Estado",
         "fundo": "Fundo", "previdencia": "Previdência"}
_ENTE_RE = [(k, re.compile(p)) for k, p in (
    ("camara", r"\bcamara (?:municipal|de vereadores)\b|\bpresidente da camara\b|\bcamara de (?!contas)[a-z]"),
    ("fundo", r"\bfundo (?:municipal|estadual)\b"),
    ("previdencia", r"\binstituto (?:municipal )?de previdencia|\bregime proprio de previdencia"),
    ("estado", r"\bsecretaria (?:de estado|estadual)|\bgoverno do estado\b|\bassembleia legislativa\b|"
               r"\bsecretari[oa] de estado\b|\bpoder executivo estadual"),
    ("prefeitura", r"\bprefeitura\b|\bprefeit[oa]s?\b|\bmunicipio de\b|\bpoder executivo municipal"),
)]

RESULTADOS = {
    "aprovacao": "Aprovação", "aprovacao_ressalvas": "Aprovação com ressalvas", "desaprovacao": "Desaprovação",
    "regular": "Regular", "regular_ressalvas": "Regular com ressalvas", "irregular": "Irregular",
    "procedente": "Procedente", "parcialmente_procedente": "Parcialmente procedente",
    "improcedente": "Improcedente",
    "provimento": "Recurso provido", "provimento_parcial": "Provimento parcial",
    "nao_provimento": "Recurso não provido",
    "vista": "Pedido de vista", "retirado": "Retirado de pauta",
    "conversao_tce": "Convertido em tomada de contas especial", "arquivamento": "Arquivamento",
}
_FAMILIA = {"aprovacao": "governo", "aprovacao_ressalvas": "governo", "desaprovacao": "governo",
            "regular": "gestao", "regular_ressalvas": "gestao", "irregular": "gestao",
            "procedente": "procedencia", "parcialmente_procedente": "procedencia", "improcedente": "procedencia",
            "provimento": "provimento", "provimento_parcial": "provimento", "nao_provimento": "provimento"}
_TOM = {"desaprovacao": "ruim", "irregular": "ruim", "procedente": "ruim", "parcialmente_procedente": "ruim",
        "aprovacao": "bom", "regular": "bom", "improcedente": "bom",
        "aprovacao_ressalvas": "ressalva", "regular_ressalvas": "ressalva"}
# a família de resultado que interessa para cada tipo de processo
_FAMILIA_DA_NATUREZA = {"contas_governo": "governo", "contas_gestao": "gestao", "tomada_contas": "gestao",
                        "representacao": "procedencia", "denuncia": "procedencia", "recurso": "provimento",
                        "embargos": "provimento"}

_RESSALVA = re.compile(r"[ ,]*(?:\w+[ ,]+){0,3}?(?:com|c/) (?:a |as )?(?:res+al\w*|resal\w*|salv\w*)")
_APROV_RE = re.compile(r"\b(desaprova\w*|reprova(?:cao|r|d[ao]s?)|rejeic\w*|aprova(?:cao|coes|r|d[ao]s?))\b")
_REGULAR_RE = re.compile(r"\b(?:julg\w*|consider\w*|declar\w*|pelas?|pelos?)(?:-?\s*(?:as|la|las|lo|los)\b)?\s+"
                         r"(?:\w+\s+){0,2}?(irregular|e regular|regular)(es|idade)?\b")
_PROCED_RE = re.compile(r"\b(parcialmente\s+)?(im)?procedente(s)?\b(\s+em\s+parte)?|\b(im)?procedencia\b(\s+parcial)?")
_PROVIM_RE = re.compile(r"\b(im|des|a)?provimento\b")
_VISTA_RE = re.compile(r"\b(?:peco|pedir|pediu|pedido de|pede|requer\w*|solicit\w*|concedo|conceder|concedida)\s+"
                       r"(?:a\s+|o\s+|um\s+|uma\s+)?vistas?\b(?!\s+(?:a|ao|aos|as)\b)")
_RETIRADA_RE = re.compile(r"\bretir(?:ad[ao]s?|ar|o|amos|ada|e)\s+(?:de\s+|da\s+)pauta\b|\bretirada (?:de|da) pauta\b")
_CONVERSAO_RE = re.compile(r"\bconver(?:ter|ta|te|tendo|sao|tido|tida|to)\b[^.]{0,80}?\btomadas? de contas?")
_ARQUIVA_RE = re.compile(r"\barquivamento\b|\barquivar\b|\barquive-se\b")
_MULTA_RE = re.compile(r"\b(?:aplicar|aplico|aplicando|aplicacao de|imputar|imputacao de|cominar|cominacao de|"
                       r"com)\s+(?:\w+\s+){0,4}?multas?\b|\bmultas? (?:individua\w+ )?(?:no valor|de r\$|no montante)")
_DEBITO_RE = re.compile(r"\bimput\w*\s+(?:de\s+|do\s+|o\s+)?debito|\bcondenar\b[^.]{0,80}?\bdebito|"
                        r"\bdebito (?:no valor|de r\$|historico|atualizado)|\bressarcimento\b|\brestituir\b")
_PROCLAMACAO_RE = re.compile(r"\bconsideran?do\s+(?:todos\s+)?(?:os\s+)?(?:processos\s+)?(?:relatados\s+)?"
                             r"(?:por\s+\S+\s+(?:\S+\s+)?)?aprovad|\bconsidero (?:todos )?(?:os processos )?aprovad|"
                             r"\bdeclaro aprovad|\bproclam\w* o resultado|\bdeclaro encerrada")

_CTX = [(k, re.compile(p)) for k, p in (
    ("relator", r"\bvot(?:o|a|ando|amos|ei)\b|\bpropon\w*|\bpropondo\b|\bdecid[ae]\b|\bdecidir\b|"
                r"\bsentido (?:deste|desse|do) tribunal|\bemitir\b|\bacompanho\b|\bacompanhando\b|\bconcluo\b|"
                r"\bdivirjo\b|\bdivergindo\b|\bacolhendo\b|\bacolho\b|\bmanifesto minha\b|\bdispositivo\b"),
    ("mp", r"\bministerio publico\b|\bparecer ministerial\b|\bprocurador\w*|\bparquet\b|\bmpc\b|\bopin\w+|"
           r"\bmanifestou\b|\bmanifestou-se\b"),
    ("ut", r"\bunidade tecnica\b|\brelatorio (?:de instrucao|conclusivo|tecnico)|\binstrucao\b|\bcorpo tecnico\b|"
           r"\bpropos\b|\bsugeriu\b|\bsugestao\b|\bnucleo\b"),
    ("defesa", r"\bdefesa\b|\badvogad\w*|\brequer\w*|\bpede\b|\bpedimos\b|\bpeco\b|\bpleite\w*|\bmemoriais\b|"
               r"\bsustentac\w*|\bexcelencias\b|\balega\w*"),
    ("passado", r"\bdecidiu\b|\bproferiu\b|\bjulgou\b|\bjulgaram\b|\bforam\b|\bfoi\b|\brecorrid[ao]\b|"
                r"\bacordao\b|\bpltce\b|\bhavia\b|\banteriormente\b|\bja apreciou\b"),
)]
_PESO_CTX = {"relator": 3, "neutro": 2, "mp": 1, "ut": 1, "defesa": 0, "passado": 0}
_FONTE_CTX = {"relator": "voto do relator", "neutro": "fala na sessão", "mp": "parecer do Ministério Público",
              "ut": "unidade técnica", "defesa": "defesa", "passado": "decisão anterior"}


def _peso_contexto(base: str, s: int, e: int) -> tuple[int, str]:
    """Quem disse? O voto do relator vale 3; fala sem pista 2; MP/unidade técnica 1;
    defesa ou decisão anterior (recurso) 0. Olha a pista mais perto antes do trecho."""
    if re.search(r"\b(?:e|eh) (?:como|o meu|o nosso|o) voto\b|\bcomo voto\b", base[e:e + 70]):
        return 3, "relator"
    if re.match(r"julgou|julgaram|decidiu", base[s:s + 9]):
        return 0, "passado"
    antes = base[max(0, s - 200):s]
    melhor, classe = -1, "neutro"
    for k, rx in _CTX:
        fim = -1
        for m in rx.finditer(antes):
            fim = m.end()
        if fim > melhor:
            melhor, classe = fim, k
    return _PESO_CTX[classe], classe


def _decisoes(base: str) -> list[dict]:
    """Trechos de decisão no texto (já sem acento), com o peso de quem falou."""
    out = []

    def add(tag, s, e):
        peso, classe = _peso_contexto(base, s, e)
        out.append({"tag": tag, "peso": peso, "classe": classe, "pos": s, "fim": e})

    for m in _APROV_RE.finditer(base):
        s, e, palavra = m.start(), m.end(), m.group(1)
        antes, depois = base[max(0, s - 45):s], base[e:e + 50]
        if palavra.startswith("rejei") and not re.match(r"\s+(?:d?as|de)\s+contas", depois):
            continue
        if palavra.startswith("aprovad") and re.search(
                r"\b(?:considero|considerando|consideramos|declaro|proclam\w*|todos|foi|foram|sendo|seja|sejam)\b"
                r"[^.]{0,40}$", antes):
            continue      # "considerando todos aprovados" é a votação, não o resultado das contas
        if not (re.search(r"(?:\bpelas?|\bpelos?|\bpor|\bsua|\ba|\bda|\bde|\bparecer (?:previo|breve)|\bemitir|\bvoto|"
                          r"\bvotar|\bopin\w+)\s*,?\s*$", antes)
                or re.match(r"[ ,]*(?:\w+[ ,]+){0,4}?(?:d?as|de|nas) (?:presentes |referidas |suas )?contas", depois)
                or re.search(r"\bcontas\s+(?:\w+\s+){0,3}$", antes)):
            continue
        if palavra.startswith(("desaprov", "reprov", "rejei")):
            add("desaprovacao", s, e)
        else:
            add("aprovacao_ressalvas" if _RESSALVA.match(depois) else "aprovacao", s, e)
    for m in _REGULAR_RE.finditer(base):
        s, e = m.start(), m.end()
        depois = base[e:e + 50]
        if m.group(2) == "idade" and not re.match(r"\s+(?:d?as|da|com)\b", depois):
            continue      # "responsável pela irregularidade apontada" não é o julgamento
        if m.group(1) in ("irregular", "e regular"):     # o Whisper ouve "julgar irregular" como "julgar e regular"
            add("irregular", s, e)
        else:
            add("regular_ressalvas" if _RESSALVA.match(depois) else "regular", s, e)
    for m in _PROCED_RE.finditer(base):
        s, e = m.start(), m.end()
        antes, depois = base[max(0, s - 40):s], base[e:e + 30]
        if not (re.search(r"(?:\bconsider\w*(?:-?\s*(?:a|la|o|lo))?|\bjulg\w*(?:-?\s*(?:a|la|o|lo))?|\bdeclar\w*|"
                          r"\bpela|\bpelo|\bsua|\bmerito|\bseja|\bsejam|\bopin\w+)\s*,?\s*$", antes)
                or re.match(r"\s+(?:a|o)\s+(?:representacao|denuncia|pedido)", depois)):
            continue
        parcial = bool(m.group(1) or m.group(4) or m.group(6))
        if m.group(2) or m.group(5):
            add("improcedente", s, e)
        else:
            add("parcialmente_procedente" if parcial else "procedente", s, e)
    for m in _PROVIM_RE.finditer(base):
        s, e = m.start(), m.end()
        negado = m.group(1) in ("im", "des") or re.search(
            r"\b(?:negar|nego|negou|negando|negado|nao|sem)\s+(?:o\s+|lhe\s+|dar\s+|de\s+)?$", base[max(0, s - 20):s])
        if negado:
            add("nao_provimento", s, e)
        else:
            add("provimento_parcial" if "parcial" in base[max(0, s - 14):e + 14] else "provimento", s, e)
    for rx, tag in ((_VISTA_RE, "vista"), (_RETIRADA_RE, "retirado")):
        for m in rx.finditer(base):      # vale quem quer que peça (conselheiro ou procurador)
            out.append({"tag": tag, "peso": 3, "classe": "neutro", "pos": m.start(), "fim": m.end()})
    for rx, tag in ((_CONVERSAO_RE, "conversao_tce"), (_ARQUIVA_RE, "arquivamento")):
        for m in rx.finditer(base):
            add(tag, m.start(), m.end())
    for rx, tag in ((_MULTA_RE, "multa"), (_DEBITO_RE, "debito")):
        for m in rx.finditer(base):
            if re.search(r"\b(?:afastar|afasto|afastando|excluir|excluindo|sem|nao|cancelar)\s+(?:a\s+|de\s+|o\s+)?"
                         r"(?:aplicacao de\s+)?$", base[max(0, m.start() - 25):m.start()]):
                continue
            add(tag, m.start(), m.end())
    out.sort(key=lambda d: d["pos"])
    return out


_MUNICIPIO_RE = re.compile(
    r"(?:[Mm]unic[íi]pio|[Pp]refeitura|C[âa]mara)(?:\s+[Mm]unicipal)?(?:\s+de\s+[Vv]ereadores)?(?:\s+(?:de|do|da))?\s+"
    r"(?:(?:de\s+|do\s+)?[Mm]unic[íi]pio\s+(?:de|do|da)\s+)?"
    r"([A-ZÁÂÃÉÊÍÓÔÕÚÇ][\wÀ-ÿ'’-]+(?:\s+(?:d[aeo]s?\s+)?[A-ZÁÂÃÉÊÍÓÔÕÚÇ][\wÀ-ÿ'’-]+){0,3})")
_NAO_MUNICIPIO = {"responsavel", "responsaveis", "exercicio", "relator", "relatora", "interessado", "prefeito",
                  "prefeita", "presidente", "senhor", "senhora", "sr", "sra", "dr", "dra", "municipal", "estado",
                  "processo", "contas", "conta"}
_EXERCICIO_RE = re.compile(r"\b(?:exercicios?|ex-? ?financ\w*)\s+(?:financeiros?\s+)?(?:de\s+|do\s+ano\s+de\s+)?"
                           r"((?:19|20)\d\d)\b|\bcontas[^.]{0,50}?\bde ((?:19|20)\d\d)\b")


def _municipio(texto: str) -> str:
    for m in _MUNICIPIO_RE.finditer(texto):
        palavras = []
        for p in m.group(1).split():
            if sem_acento(p).strip(".,") in _NAO_MUNICIPIO:
                break
            palavras.append(p)
        while palavras and sem_acento(palavras[-1]) in _PARTICULAS:
            palavras.pop()
        if palavras:
            return " ".join(palavras).strip(" .,;'’-")
    return ""


def _ler_numeros(norm: str, i: int) -> list[tuple[str, str, int]]:
    """Números de processo logo depois de 'processo(s)': '3858 de 2025', '2665-2025',
    '3.3.13.2025' (o Whisper põe pontos no meio), listas '88.54 de 2018, 3.000 de 2022 e ...'.
    Devolve [(número, ano, onde acaba)]."""
    s = norm[i:i + 220]
    m = re.match(r"[\s,]*(?:(?:seguinte|proximo|em pauta|em julgamento)\s+)?(?:(?:e o de|e o|o de|e de|de|e|o)\s+)?"
                 r"(?:n[º°o]\.?\s*|numero\s+|num\.\s*|n\.\s*)?[:,]?\s*", s)
    j = m.end() if m else 0
    out = []
    while len(out) < 12:
        m = re.match(r"(\d{1,2}[ ,]\d{2}(?=\s*,?\s*(?:barra|bar|/)\s*\d|\s*,?\s*(?:de\s+)?(?:19|20)\d\d\b)"
                     r"|\d+(?:[.\-/]\d+)*)"                    # '78 91 barra 25', '33 13 2025', '32,95 de 2025'
                     r"(?:(?:\s*,?\s*(?:de|do ano de|barra|bar|/|-)\s*|\s*,\s*|\s+)((?:19|20)\d\d)\b"
                     r"(?!\s*(?:mil|reais|por cento|%))"         # '5717 2025' (sem barra) também é o ano
                     r"|\s*,?\s*(?:barra|bar|/)\s*(2\d\d|\d\d)\b(?!\s*(?:mil|reais|por cento|%)))?", s[j:])
        if not m:
            break
        bruto = m.group(1)
        grupos = [g for g in re.split(r"[.\-/ ,]", bruto) if g]
        ano = m.group(2) or ""
        g3 = m.group(3)
        ano3 = (_ano_de_tres(g3) if len(g3) == 3 else ("20" + g3 if 10 <= int(g3) <= _ano_max() % 100 else None)) \
            if g3 else None
        if ano3:
            ano = ano3                           # 'barra vinte e cinco', 'barra 219' (legenda)
        elif g3:
            m = re.match(r"\d+(?:[.\-/]\d+)*", s[j:])
            bruto = m.group(0)
            grupos = [g for g in re.split(r"[.\-/]", bruto) if g]
        if not ano:
            k = next((k for k in range(1, len(grupos)) if re.fullmatch(r"(?:19|20)\d\d", grupos[k])), None)
            if k is not None:          # '3407-2025-2024': o primeiro ano depois do número
                ano, grupos = grupos[k], grupos[:k]
            elif len(grupos) > 1 and len(grupos[-1]) == 2 and len("".join(grupos[:-1])) >= 3 \
                    and 10 <= int(grupos[-1]) <= _ano_max() % 100:
                ano, grupos = "20" + grupos[-1], grupos[:-1]      # '3278-25'
            elif len(grupos) > 1 and re.search(r"/2\d\d$", bruto) and len("".join(grupos[:-1])) >= 3 \
                    and _ano_de_tres(grupos[-1]):
                ano, grupos = _ano_de_tres(grupos[-1]), grupos[:-1]   # '5734/219' (legenda)
        num = numero_limpo("".join(grupos))
        if not ano and _separar_colado(num):
            num, ano = _separar_colado(num)      # '30912025' -> 3091/2025
        out.append((num, ano, i + j + m.end()))
        j += m.end()
        sep = re.match(r"\s*(?:,|e)\s*(?:o\s+|os\s+)?(?=\d)", s[j:])
        if not sep:
            break
        j += sep.end()
    for k in range(len(out) - 2, -1, -1):        # 'processos 3000 e 3006 de 2025': o ano vale para os dois
        if not out[k][1] and out[k + 1][1] and len(out[k][0]) >= 3:
            out[k] = (out[k][0], out[k + 1][1], out[k][2])
    return out


_NAO_INICIO_FORTE = re.compile(r"\b(?:apens\w*|no|nos|referente\w*|conforme|vinculad\w*|juntad\w*|anex\w*|"
                               r"relativ\w*|relacao|acompanhamento)(?:\s+(?:ao|aos|a|o))?\s*$|"
                               # "ao processo" só abre um processo novo depois de "passamos/vamos agora"
                               r"(?<!passamos )(?<!passo )(?<!vamos )(?<!agora )(?<!seguimos )(?<!partimos )"
                               r"(?<!chamo )(?<!chamamos )(?<!seguida )(?<!proximo )\baos?\s*$")
_APENSADOS = re.compile(r"\b(?:apens\w*|a pensar|anexad\w*|juntad\w*)\b")
_NAO_INICIO_FRACO = re.compile(r"\b(?:do|dos|mesmo|outro|outros|neste|nesse|deste|desse|esse|este|cujo|e|"
                               r"citado|mencionado|o seu|um)\s*$")


def _item_da_pauta(num: str, ano: str, itens, trecho: str = "") -> dict | None:
    for it in itens or ():
        if it["num"] == num and (not ano or not it.get("ano") or it["ano"] == ano):
            return it
    if len(num) >= 4:
        for it in itens or ():
            if len(it["num"]) >= 4 and ano and it.get("ano") == ano and _parecido(num, it["num"]):
                return it
    if trecho and len(num) >= 3:
        # número com um algarismo errado e sem o ano (ou o ano mal ouvido), mas logo depois vem o
        # município ou o responsável de um item da pauta: é ele (se for um só)
        achados = [it for it in itens or () if len(it["num"]) >= 4 and _parecido(num, it["num"])
                   and (not ano or not it.get("ano") or it["ano"] == ano or it["num"] == num)
                   and _cita_nomes(trecho, it)]
        if len(achados) == 1:
            return achados[0]
    return None


# ---- filtros escritos pelo usuário ("contas de governo desaprovadas") ----

_FILTRO_RESULTADOS = [(re.compile(p), set(tags)) for p, tags in (
    (r"\b(?:desaprova\w*|reprova\w*|rejeitad\w*|rejeic\w*)", ("desaprovacao",)),
    (r"\baprova(?:d[ao]s?|cao|coes)\b\s+(?:\w+\s+){0,2}?com ressalv\w*", ("aprovacao_ressalvas",)),
    (r"\baprova(?:d[ao]s?|cao|coes)\b\s+sem ressalv\w*", ("aprovacao",)),
    (r"\baprova(?:d[ao]s?|cao|coes)\b", ("aprovacao", "aprovacao_ressalvas")),
    (r"\birregular\w*", ("irregular",)),
    (r"\bregular(?:es|idade)?\b\s+(?:\w+\s+){0,2}?com ressalv\w*", ("regular_ressalvas",)),
    (r"\bregular(?:es|idade)?\b\s+sem ressalv\w*", ("regular",)),
    (r"\bregular(?:es|idade)?\b", ("regular", "regular_ressalvas")),
    (r"\bparcialmente procedente\w*|\bprocedencia parcial", ("parcialmente_procedente",)),
    (r"\bimprocedente\w*|\bimprocedencia\b", ("improcedente",)),
    (r"\bprocedente\w*|\bprocedencia\b", ("procedente", "parcialmente_procedente")),
    (r"\b(?:nao provid\w*|negad\w* provimento|negar provimento|improvid\w*|desprovid\w*|improvimento|"
     r"desprovimento|sem provimento)", ("nao_provimento",)),
    (r"\bprovimento parcial|\bparcialmente provid\w*", ("provimento_parcial",)),
    (r"\bprovid[oa]s?\b|\bprovimento\b", ("provimento", "provimento_parcial")),
    (r"\bvistas?\b", ("vista",)),
    (r"\bretirad\w*|\badiad\w*", ("retirado",)),
    (r"\bconvertid\w*|\bconversao\b", ("conversao_tce",)),
    (r"\barquivad\w*|\barquivamento\b", ("arquivamento",)),
    (r"\bcom ressalv\w*|\bressalv\w*", ("aprovacao_ressalvas", "regular_ressalvas")),
)]
_FILTRO_NATUREZAS = [(re.compile(p), k) for p, k in (
    (r"\bgestao fiscal\b", "gestao_fiscal"),
    (r"\bgoverno\b|\bparecer previo\b", "contas_governo"),
    (r"\bgest(?:ao|ores|or)\b|\bordenador\w*", "contas_gestao"),
    (r"\btomadas? de contas?\b|\btce especial\b", "tomada_contas"),
    (r"\brepresenta\w*", "representacao"),
    (r"\bdenuncia\w*", "denuncia"),
    (r"\brecurs\w*|\breconsidera\w*", "recurso"),
    (r"\bembargo\w*", "embargos"),
    (r"\bauditori\w*|\bfiscaliza\w*|\blevantamento\b", "auditoria"),
    (r"\bconsultas?\b", "consulta"),
    (r"\baposentadori\w*|\bpens(?:ao|oes)\b|\badmiss(?:ao|oes)\b|\bpessoal\b", "pessoal"),
)]
_FILTRO_ENTES = [(re.compile(p), k) for p, k in (
    (r"\bcamaras?\b|\bvereador\w*|\blegislativo municipal\b", "camara"),
    (r"\bprefeituras?\b|\bprefeit[oa]s?\b|\bexecutivo municipal\b", "prefeitura"),
    (r"\bestad(?:o|ual|uais)\b|\bsecretarias? de estado\b|\bassembleia\b", "estado"),
    (r"\bfundos?\b", "fundo"),
    (r"\bprevidencia\w*|\binstitutos?\b", "previdencia"),
)]
_FILTRO_VAZIAS = set("""a o as os e ou de da do das dos que com sem para pra por pelo pela pelos pelas me mim eu
quero queria gostaria ver veja vejo mostra mostre mostrar listar lista liste identifique identificar identifica
procure procurar procura encontre encontrar achar ache busque buscar busca quais qual quando onde todos todas
todo toda processo processos contas conta anual anuais prestacao prestacoes municipal municipais municipio
municipios sessao sessoes durante hoje foram foi forem sejam seja sendo ser julgado julgada julgados julgadas
julgamento julgamentos relatado relatada relatados relatadas relatoria relatorias caso casos tipo tipos categoria
categorias se nesta nessa desta dessa na no nas nos em um uma uns umas tribunal tce plenario pleno aqui ai la
isso isto esse essa esses essas este esta estes estas tambem ainda so apenas favor porfavor tenham tiveram tiver
teve tem ter houve resultado resultados decisao decisoes voto votos relator relatores sobre acerca exercicio ano
ressalva ressalvas nas anuais pediram pediu pedido pedidos pedir pede pedem pedindo pauta especial especiais
ficaram ficou receberam recebeu deram julgou julgaram votou votaram relatou relataram aconteceu aconteceram
saber listagem mande manda mandar informe informar diga dizer tenha voce voces gente cada""".split())


def interpretar_filtro(texto: str) -> dict:
    """'contas anuais de governo desaprovadas' -> natureza contas_governo, resultado desaprovação.
    Palavras que sobram (ex.: um município) precisam aparecer no texto do processo."""
    q = " " + re.sub(r"[^\w/ ]+", " ", sem_acento(texto)) + " "
    f = {"texto": re.sub(r"\s+", " ", texto or "").strip()[:200], "naturezas": [], "entes": [],
         "resultados": [], "multa": False, "debito": False, "exercicio": "", "num": "", "ano": "",
         "palavras": []}

    def tira(m):
        return " " * (m.end() - m.start())

    m = re.search(r"\b(\d{1,3}(?:\.\d{3})+|\d{2,7})\s*/\s*((?:19|20)\d\d)\b", q)
    if m:
        f["num"], f["ano"] = numero_limpo(m.group(1)), m.group(2)
        q = q[:m.start()] + tira(m) + q[m.end():]
    m = re.search(r"\b(?:exercicio|ano)s?\s+(?:de\s+)?((?:19|20)\d\d)\b", q) or re.search(r"\b((?:19|20)\d\d)\b", q)
    if m:
        f["exercicio"] = m.group(1)
        q = q[:m.start()] + tira(m) + q[m.end():]
    resultados: set[str] = set()
    for rx, tags in _FILTRO_RESULTADOS:
        for m in list(rx.finditer(q)):
            resultados |= tags
        q = rx.sub(tira, q)
    for rx, k in _FILTRO_NATUREZAS:
        if rx.search(q) and k not in f["naturezas"]:
            f["naturezas"].append(k)
        q = rx.sub(tira, q)
    for rx, k in _FILTRO_ENTES:
        if rx.search(q) and k not in f["entes"]:
            f["entes"].append(k)
        q = rx.sub(tira, q)
    if re.search(r"\bmulta\w*", q):
        f["multa"] = True
        q = re.sub(r"\bmulta\w*", tira, q)
    if re.search(r"\bdebito\w*|\bressarci\w*|\bdevolu\w*|\bimputa\w*", q):
        f["debito"] = True
        q = re.sub(r"\bdebito\w*|\bressarci\w*|\bdevolu\w*|\bimputa\w*", tira, q)
    f["resultados"] = sorted(resultados)
    f["palavras"] = [p for p in q.split() if len(p) >= 4 and p not in _FILTRO_VAZIAS and not p.isdigit()][:6]
    f["id"] = hashlib.sha1(json.dumps([f[k] for k in ("naturezas", "entes", "resultados", "multa", "debito",
                                                      "exercicio", "num", "palavras")]).encode()).hexdigest()[:8]
    return f


def filtro_vazio(f: dict) -> bool:
    return not any(f.get(k) for k in ("naturezas", "entes", "resultados", "multa", "debito", "exercicio", "num",
                                      "palavras"))


def descrever_filtro(f: dict) -> str:
    partes = []
    if f.get("num"):
        partes.append(f"processo {f['num']}/{f['ano']}")
    if f.get("naturezas"):
        partes.append(" ou ".join(NATUREZAS[k] for k in f["naturezas"]))
    if f.get("entes"):
        partes.append(" ou ".join(ENTES[k] for k in f["entes"]))
    if f.get("exercicio"):
        partes.append(f"exercício {f['exercicio']}")
    if f.get("resultados"):
        partes.append("resultado: " + " ou ".join(RESULTADOS[k] for k in f["resultados"]))
    if f.get("multa"):
        partes.append("com multa")
    if f.get("debito"):
        partes.append("com débito")
    if f.get("palavras"):
        partes.append("citando " + ", ".join(f'"{p}"' for p in f["palavras"]))
    return " · ".join(partes) or "(nada reconhecido)"


def arquivo_filtros(dados: str) -> str:
    return os.path.join(dados, "filtros.json")


class Filtros:
    """Os filtros salvos (dados/filtros.json); valem para todas as transcrições."""

    def __init__(self, arquivo: str):
        self.arquivo = arquivo
        self.lista: list[dict] = []
        self.temporarios: list[dict] = []     # 'tce relatorias --filtro': só nesta execução
        self._mtime = 0.0
        self._carregar()

    def _carregar(self) -> None:
        dados = ler_json(self.arquivo, None) if self.arquivo else None
        lista = dados.get("filtros") if isinstance(dados, dict) else None
        self.lista = []
        for f in lista or []:
            if isinstance(f, dict) and f.get("texto"):
                novo = interpretar_filtro(f["texto"])     # reinterpreta: melhorias valem para os salvos
                if not filtro_vazio(novo):
                    self.lista.append(novo)
        try:
            self._mtime = os.path.getmtime(self.arquivo) if self.arquivo else 0.0
        except OSError:
            self._mtime = 0.0

    def recarregar_se_mudou(self) -> bool:
        try:
            mtime = os.path.getmtime(self.arquivo) if self.arquivo else 0.0
        except OSError:
            mtime = 0.0
        if mtime == self._mtime:
            return False
        antes = [f["id"] for f in self.lista]
        self._carregar()
        return [f["id"] for f in self.lista] != antes

    def todos(self) -> list[dict]:
        return self.lista + [f for f in self.temporarios if f["id"] not in {x["id"] for x in self.lista}]

    def _salvar(self) -> None:
        if not self.arquivo:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.arquivo)), exist_ok=True)
        salvar_json(self.arquivo, {"filtros": [{"texto": f["texto"]} for f in self.lista]})
        self._mtime = os.path.getmtime(self.arquivo)

    def adicionar(self, texto: str, salvar: bool = True) -> dict | None:
        f = interpretar_filtro(texto)
        if filtro_vazio(f):
            return None
        destino = self.lista if salvar else self.temporarios
        if not any(x["id"] == f["id"] for x in destino):
            destino.append(f)
            if salvar:
                self._salvar()
        return f

    def remover(self, chave: str) -> int:
        """Remove pelo id, pela posição (1, 2...) ou 'tudo'. Devolve quantos saíram."""
        antes = len(self.lista)
        if chave in ("tudo", "todos", "all", "*"):
            self.lista = []
        elif chave.isdigit() and 1 <= int(chave) <= len(self.lista):
            del self.lista[int(chave) - 1]
        else:
            self.lista = [f for f in self.lista if f["id"] != chave]
        if len(self.lista) != antes:
            self._salvar()
        return antes - len(self.lista)


def _nivel_filtro(f: dict, r: dict) -> int:
    """0 = não bate; 1 = começou um processo do tipo pedido (falta o voto); 2 = bate só pelo
    parecer do MP/unidade técnica (indício); 3 = bate pelo voto/fala da sessão."""
    for sit in ("retirado", "vista"):
        if r.get("situacao") == sit and f["resultados"] and sit not in f["resultados"]:
            return 0
    if f.get("num") and not (r["num"] == f["num"] and (not r["ano"] or r["ano"] == f["ano"])):
        return 0
    if f["naturezas"] and not set(f["naturezas"]) & set(r["naturezas"]):
        return 0
    if f["entes"] and r["ente"] not in f["entes"]:
        return 0
    if f.get("exercicio") and r["exercicio"] and r["exercicio"] != f["exercicio"]:
        return 0
    if f["palavras"]:
        texto = r["_base"][:200000] + " " + sem_acento(r.get("municipio", "") + " " + r.get("pauta_desc", ""))
        if not all(re.search(r"\b" + re.escape(p), texto) for p in f["palavras"]):
            return 0
    if f.get("exercicio") and not r["exercicio"]:
        return 1 if r.get("situacao") == "em andamento" else 0
    niveis = []
    if f["resultados"]:
        peso = max((r["tags"].get(t, 0) for t in f["resultados"]), default=0)
        niveis.append(3 if peso >= 2 else 2 if peso >= 1 else 0)
    for chave in ("multa", "debito"):
        if f.get(chave):
            peso = r["tags"].get(chave, 0)
            niveis.append(3 if peso >= 2 else 2 if peso >= 1 else 0)
    if not niveis:
        return 3
    nivel = min(niveis)
    if nivel == 0 and r.get("situacao") == "em andamento":
        return 1
    return nivel


class Relatorias:
    """Acompanha a fala, separa os processos relatados e diz o que foi decidido em cada um."""

    LIMITE_TEXTO = 150_000

    def __init__(self, arquivo_filtros: str = ""):
        self.lista: list[dict] = []
        self.atual: dict | None = None
        self.filtros = Filtros(arquivo_filtros)
        self.avisados: dict[tuple[str, int], int] = {}
        self.lock = threading.Lock()
        self.versao = 0
        self._proclamado_ate = 0
        self._fim_pendente: list[dict] = []     # proclamado: termina onde começa o próximo parágrafo
        self.encerrados: list[dict] = []        # para avisar "terminou o processo X" (ao vivo)

    # ---- separar os processos ----
    def _nova(self, num: str, ano: str, t: float, origem: str, item: dict | None) -> dict:
        for r in list(self.lista):  # só anunciado (ou retirado) antes e relatado agora: fica o novo
            if r["num"] == num and (not ano or not r["ano"] or r["ano"] == ano) and r is not self.atual \
                    and r["situacao"] in ("em andamento", "retirado") and len(r["_base"]) < 4000:
                self.lista.remove(r)
        rotulo = (item or {}).get("rotulo") or (f"{num}/{ano}" if ano else num)
        self._ultimo_id = getattr(self, "_ultimo_id", 0) + 1
        r = {"id": self._ultimo_id,
             "num": num, "ano": ano or (item or {}).get("ano", ""), "rotulo": rotulo, "t": t, "t_fim": t,
             "origem": origem, "pauta_desc": (item or {}).get("desc", ""),
             "municipio": (item or {}).get("municipio", ""), "relator": (item or {}).get("relator", ""),
             "_base": "", "_orig": "", "_offs": [], "naturezas": [], "ente": "", "exercicio": "",
             "resultado": "", "res_peso": 0, "res_classe": "", "res_t": None, "trecho": "",
             "situacao": "em andamento", "tags": {}, "multa_valor": "", "proclamado": False, "votacao": "",
             "fim": None}
        self.lista.append(r)
        return r

    def _anexar(self, r: dict, base: str, orig: str, t: float) -> None:
        if not base.strip():
            return
        r["_offs"].append((len(r["_base"]) + 1, t))
        r["_base"] += " " + base
        r["_orig"] += " " + orig
        r["t_fim"] = t
        if len(r["_base"]) > self.LIMITE_TEXTO:     # processo longo demais: guarda o começo e o fim
            corte_ini, corte_fim = 8000, len(r["_base"]) - (self.LIMITE_TEXTO - 20000)
            t_meio = next((tt for p, tt in reversed(r["_offs"]) if p <= corte_fim), t)
            r["_base"] = r["_base"][:corte_ini] + " … " + r["_base"][corte_fim:]
            r["_orig"] = r["_orig"][:corte_ini] + " … " + r["_orig"][corte_fim:]
            desloc = corte_fim - corte_ini - 3
            r["_offs"] = ([(p, tt) for p, tt in r["_offs"] if p < corte_ini] + [(corte_ini, t_meio)]
                          + [(p - desloc, tt) for p, tt in r["_offs"] if p > corte_fim])

    def _t_em(self, r: dict, pos: int) -> float:
        t = r["t"]
        for p, tt in r["_offs"]:
            if p > pos:
                break
            t = tt
        return t

    def _retiradas(self, norm: str, t: float) -> None:
        nums = []
        for m in _RETIRADA_RE.finditer(norm):     # "retirada de pauta dos processos 3333 e 4444"
            for mp in re.finditer(r"\bprocess(?:o|os)\b", norm[m.end():m.end() + 300]):
                nums += _ler_numeros(norm, m.end() + mp.end())
        for mp in re.finditer(r"\bprocessos\b", norm):   # "os processos 3333 e 4444 foram retirados de pauta"
            lidos = _ler_numeros(norm, mp.end())
            if lidos and re.match(r"[\s,]*(?:\w+\s+){0,3}?retirad\w*\s+(?:de|da)\s+pauta\b", norm[lidos[-1][2]:]):
                nums += lidos
        for num, ano, _ in nums:
            if len(num) < 2:
                continue
            if self.atual is not None and self.atual["num"] == num:
                continue      # a classificação do próprio processo pega a retirada
            if not any(r["num"] == num for r in self.lista):
                r = self._nova(num, ano, t, "fala", None)
                r["situacao"], r["resultado"] = "retirado", "retirado"
                r["tags"] = {"retirado": 3}

    def _inicios(self, base: str, norm: str, avs, itens) -> list[tuple[int, str, str, str, dict | None]]:
        res = []
        nas_bases = [m.start() for m in re.finditer(r"\bprocess(?:o|os)\b", base)]
        for k, m in enumerate(re.finditer(r"\bprocess(o|os)\b", norm)):
            if k >= len(nas_bases):
                break
            nums = _ler_numeros(norm, m.end())
            if not nums or m.group(1) == "os":
                continue
            num, ano, fim = nums[0]
            if len(num) < 2:
                continue
            antes = norm[max(0, m.start() - 45):m.start()]
            if _RETIRADA_RE.search(antes + " ") or re.search(r"\bvista\b[^.]{0,20}$", antes):
                continue
            ate = min(nas_bases[k + 1] if k + 1 < len(nas_bases) else len(base), nas_bases[k] + 350)
            item = _item_da_pauta(num, ano, itens, base[nas_bases[k]:ate])   # só até o próximo "processo"
            if item:
                num, ano = item["num"], item.get("ano") or ano      # a pauta corrige o número mal ouvido
            atual = res[-1][1:3] if res else ((self.atual["num"], self.atual["ano"]) if self.atual else None)
            if atual and num == atual[0] and (not ano or not atual[1] or ano == atual[1]):
                continue
            if any(r["num"] == num and (not ano or not r["ano"] or r["ano"] == ano)
                   and r["situacao"] in ("julgado", "indicio") for r in self.lista):
                continue      # já relatado nesta sessão: é só uma citação
            if res and nas_bases[k] - res[-1][0] < 90:
                continue      # "processo X, apensado o processo Y": o primeiro é o relatado
            if _NAO_INICIO_FORTE.search(antes) or (not item and _NAO_INICIO_FRACO.search(antes)):
                continue
            natureza = bool(_NATUREZA_QUALQUER.search(norm[fim:fim + 260])
                            or _DEPOIS_DO_INICIO.search(norm[fim:fim + 160]))
            deixa = bool(re.search(r"(?:^|[.!?:;])\s*(?:\w+\s+){0,2}$|\b(?:proximo|seguinte|inici\w*|passo|"
                                   r"passamos|relat\w*|item \d+|agora|primeiro|ultimo)\b[^.]{0,25}$|"
                                   r"\b(?:como voto|e o voto|e o meu voto|e a proposta|e o relatorio|em seguida)\b"
                                   r"[^.]{0,30}$", antes))
            if not deixa and _APENSADOS.search(norm[max(0, m.start() - 220):m.start()]):
                continue      # "estão apensados os processos X e o processo Y": vão junto com o relatado
            if item or (ano and (natureza or deixa)) or (natureza and deixa):
                res.append((nas_bases[k], num, ano or (item or {}).get("ano", ""), "pauta" if item else "fala", item))
        for av in avs or ():      # a pauta reconheceu o processo sem a palavra "processo" antes
            if av.get("forca") != "forte" or any(x[1] == av["num"] for x in res):
                continue
            if self.atual is not None and self.atual["num"] == av["num"]:
                continue
            item = _item_da_pauta(av["num"], av["ano"], itens) or av
            res.append((0, av["num"], av["ano"], "pauta", item))
        res.sort(key=lambda x: x[0])
        return res

    # ---- o que foi decidido ----
    def _classificar(self, r: dict) -> None:
        base, orig = r["_base"], r["_orig"]
        intro = base[:900] + " " + sem_acento(r.get("pauta_desc", ""))
        nat = sorted((m.start(), k) for k, rx in _NATUREZA_RE for m in [rx.search(intro)] if m)
        r["naturezas"] = [k for _, k in nat]
        entes = sorted((m.start(), k) for k, rx in _ENTE_RE for m in [rx.search(intro)] if m)
        r["ente"] = entes[0][1] if entes else ""
        if not r.get("municipio"):
            r["municipio"] = _municipio(orig[:900]) or _municipio(r.get("pauta_desc", ""))
        m = _EXERCICIO_RE.search(intro)
        r["exercicio"] = (m.group(1) or m.group(2)) if m else ""
        decisoes = [d for d in _decisoes(base) if d["peso"] > 0]
        if "contas_governo" not in r["naturezas"] and re.search(r"\bparecer (?:previo|breve)\b", base) and any(
                _FAMILIA.get(d["tag"]) == "governo" and d["peso"] >= 2 for d in decisoes):
            r["naturezas"].append("contas_governo")
        if r["ente"] == "camara" and not {"contas_governo", "contas_gestao"} & set(r["naturezas"]) \
                and re.search(r"\bcontas?\b", base[:900]):
            r["naturezas"].append("contas_gestao")
        if {"recurso", "embargos"} & set(r["naturezas"]):
            for d in decisoes:     # "recurso contra o parecer pela desaprovação": decisão anterior
                if _FAMILIA.get(d["tag"]) not in (None, "provimento") and d["peso"] == 2:
                    d["peso"], d["classe"] = 1, "passado"
        por_familia: dict[str, dict] = {}
        tags: dict[str, int] = {}
        ultimo = {}
        for d in decisoes:
            fam = _FAMILIA.get(d["tag"])
            if fam:
                atual = por_familia.get(fam)
                if atual is None or d["peso"] >= atual["peso"]:
                    por_familia[fam] = d
            else:
                tags[d["tag"]] = max(tags.get(d["tag"], 0), d["peso"])
                ultimo[d["tag"]] = d
        principal = None
        ordem = sorted(r["naturezas"], key=lambda k: k not in ("recurso", "embargos"))
        for k in ordem:
            fam = _FAMILIA_DA_NATUREZA.get(k)
            if fam in por_familia:
                principal = por_familia[fam]
                break
        if principal is None and por_familia:
            principal = max(por_familia.values(), key=lambda d: (d["peso"], d["pos"]))
        for d in por_familia.values():
            if d is principal or d["peso"] >= 3:     # a decisão anterior de um recurso não conta
                tags[d["tag"]] = d["peso"]
        if principal is not None and principal["peso"] >= 2 and not any(
                _FAMILIA_DA_NATUREZA.get(k) for k in r["naturezas"]):
            fam = _FAMILIA.get(principal["tag"])     # "aprovação/desaprovação" só existe em contas de governo
            if fam == "governo":
                r["naturezas"].append("contas_governo")
            elif fam == "gestao" and (r["ente"] == "camara" or re.search(r"\bcontas?\b", base[:900])):
                r["naturezas"].append("contas_gestao")
        situacao = "em andamento"
        if principal is not None:
            situacao = "julgado" if principal["peso"] >= 2 else "indicio"
        for tag in ("vista", "retirado"):
            d = ultimo.get(tag)
            if d is not None and (principal is None or d["pos"] > principal["pos"] or principal["peso"] < 2):
                situacao, principal = tag, d
        if principal is None:
            for tag in ("conversao_tce", "arquivamento"):
                d = ultimo.get(tag)
                if d is not None and d["peso"] >= 2:
                    principal, situacao = d, "julgado"
                    break
        r["situacao"] = situacao
        r["tags"] = tags
        if principal is not None:
            r["resultado"] = principal["tag"]
            r["res_peso"], r["res_classe"] = principal["peso"], principal["classe"]
            r["res_t"] = self._t_em(r, principal["pos"])
            a = orig.rfind(" ", 0, max(0, principal["pos"] - 110)) + 1
            b = orig.find(" ", min(len(orig), principal["fim"] + 70))
            r["trecho"] = ("…" if a > 1 else "") + orig[a:b if b > 0 else len(orig)].strip() + ("…" if b > 0 else "")
        else:
            r["resultado"], r["res_peso"], r["res_classe"], r["res_t"], r["trecho"] = "", 0, "", None, ""
        r["multa_valor"] = ""
        d = ultimo.get("multa")
        if d is not None:
            m = re.search(r"r\$\s?(\d[\d.]*(?:,\d\d)?)(\s*mil\b)?|\b(\d+(?:[.,]\d+)?)\s*mil reais",
                          base[d["pos"]:d["fim"] + 90])
            if m:
                r["multa_valor"] = (f"R$ {m.group(1)}{' mil' if m.group(2) else ''}" if m.group(1)
                                    else f"R$ {m.group(3)} mil")
        depois = base[principal["pos"]:] if principal is not None else ""
        r["votacao"] = ("unanimidade" if re.search(r"\bpor unanimidade\b|\bunanimemente\b", depois)
                        else "maioria" if re.search(r"\bpor maioria\b|\bvencid[oa]s?\b", depois) else "")

    # ---- entrada principal ----
    def analisar(self, pars, avisos_pauta=(), pauta=None, silencioso: bool = False) -> list[dict]:
        """Recebe os parágrafos novos [(t, texto)] e devolve os avisos de filtro novos."""
        itens = pauta.resumo() if pauta is not None and pauta.itens else []
        por_t: dict[float, list] = {}
        for av in avisos_pauta or ():
            por_t.setdefault(av["t"], []).append(av)
        with self.lock:
            self.filtros.recarregar_se_mudou()
            mudou = set()
            for t, tx in pars:
                if not tx or tx.startswith("["):
                    continue
                for r in self._fim_pendente:
                    self._terminar(r, t)
                self._fim_pendente = []
                orig = unicodedata.normalize("NFC", tx)
                base = sem_acento(orig)
                if len(base) != len(orig):
                    orig = base       # (raro) as posições não batem: usa o texto sem acento
                norm = juntar_milhares(extenso_para_digitos(base))
                self._retiradas(norm, t)
                pos = 0
                for p, num, ano, origem, item in self._inicios(base, norm, por_t.get(t), itens):
                    if self.atual is not None:
                        if p > pos:
                            self._anexar(self.atual, base[pos:p], orig[pos:p], t)
                        self._classificar(self.atual)     # fechado: já sabe se foi julgado
                        self._terminar(self.atual, t)
                        mudou.add(self.atual["id"])
                    self.atual = self._nova(num, ano, t, origem, item)
                    mudou.add(self.atual["id"])
                    pos = p
                fim = len(base)
                proc = _PROCLAMACAO_RE.search(base, pos)
                if proc:
                    fim = proc.end()
                if self.atual is not None:
                    self._anexar(self.atual, base[pos:fim], orig[pos:fim], t)
                    mudou.add(self.atual["id"])
                    if proc:
                        self._classificar(self.atual)
                if proc:
                    for r in self.lista[self._proclamado_ate:]:
                        if r["situacao"] not in ("vista", "retirado"):
                            r["proclamado"] = True
                            mudou.add(r["id"])
                    self._proclamado_ate = len(self.lista)
                    if self.atual is not None:
                        self._fim_pendente.append(self.atual)
                    self.atual = None
            for r in self.lista:
                if r["id"] in mudou:
                    self._classificar(r)
            if mudou:
                self.versao += 1
            if silencioso:
                self.encerrados = []
            return self._avaliar(silencioso)

    def _na_lista(self, r: dict) -> bool:
        return any(x is r for x in self.lista)

    def _terminar(self, r: dict, t: float) -> None:
        if r.get("fim") is None and self._na_lista(r):
            r["fim"] = max(float(t), r["t"])
            self.encerrados.append(r)

    def encerrar(self, t_final: float | None = None) -> None:
        """Fim da transcrição: o processo em andamento (e o recém-proclamado) termina aqui."""
        with self.lock:
            for r in self._fim_pendente + ([self.atual] if self.atual is not None else []):
                fim = t_final if t_final is not None else r["t_fim"]
                if r.get("fim") is None and self._na_lista(r):
                    r["fim"] = max(float(fim), r["t_fim"], r["t"])
            self._fim_pendente = []
            self.versao += 1

    def terminados(self) -> list[dict]:
        """Processos que acabaram de terminar (para avisar o início, o fim e a decisão)."""
        with self.lock:
            lista, self.encerrados = [r for r in self.encerrados if self._na_lista(r) and r["_base"]], []
            return lista

    def _evento(self, f: dict, r: dict, nivel: int, antigo: bool) -> dict:
        t = r["res_t"] if nivel >= 2 and r.get("res_t") is not None else r["t"]
        return {"tipo": "filtro", "filtro": f["texto"], "filtro_id": f["id"], "filtro_desc": descrever_filtro(f),
                "nivel": nivel, "forca": "forte" if nivel == 3 else "talvez", "antigo": antigo,
                "rotulo": r["rotulo"], "num": r["num"], "ano": r["ano"], "t": t, "h": hms(t),
                "desc": resumo_relatoria(r), "curta": resumo_relatoria(r), "trecho": r.get("trecho", ""),
                "relator": r.get("relator", ""), "municipio": r.get("municipio", ""),
                "resultado": RESULTADOS.get(r["resultado"], ""), "fonte": _FONTE_CTX.get(r["res_classe"], "")}

    def _avaliar(self, silencioso: bool = False, antigos: bool = False) -> list[dict]:
        eventos = []
        for f in self.filtros.todos():
            for r in self.lista:
                nivel = _nivel_filtro(f, r)
                chave = (f["id"], r["id"])
                if nivel <= self.avisados.get(chave, 0):
                    continue
                self.avisados[chave] = nivel
                if not silencioso:
                    eventos.append(self._evento(f, r, nivel, antigos or r is not self.atual and nivel == 1))
        return eventos

    def adicionar_filtro(self, texto: str, salvar: bool = True) -> tuple[dict | None, list[dict]]:
        """Filtro novo no meio da transcrição: devolve (filtro, processos já relatados que batem)."""
        with self.lock:
            f = self.filtros.adicionar(texto, salvar)
            if f is None:
                return None, []
            self.versao += 1
            return f, self._avaliar(antigos=True)

    def remover_filtro(self, chave: str) -> int:
        with self.lock:
            n = self.filtros.remover(chave)
            if n:
                self.versao += 1
            return n

    def achados(self, f: dict) -> list[tuple[dict, int]]:
        return [(r, n) for r in self.lista for n in [_nivel_filtro(f, r)] if n >= 2 or (n == 1 and r is self.atual)]

    def resumo(self) -> dict:
        with self.lock:
            itens = [{"id": r["id"], "rotulo": r["rotulo"], "num": r["num"], "ano": r["ano"],
                      "t": round(r["t"], 2), "h": hms(r["t"]),
                      "natureza": " / ".join(NATUREZAS[k] for k in r["naturezas"][:2]),
                      "ente": ENTES.get(r["ente"], ""), "municipio": r["municipio"], "exercicio": r["exercicio"],
                      "resultado": RESULTADOS.get(r["resultado"], ""), "tom": _TOM.get(r["resultado"], "neutro"),
                      "fonte": _FONTE_CTX.get(r["res_classe"], ""), "peso": r["res_peso"],
                      "res_t": r["res_t"], "res_h": hms(r["res_t"]) if r["res_t"] is not None else "",
                      "trecho": r["trecho"], "situacao": r["situacao"], "proclamado": r["proclamado"],
                      "multa": r["tags"].get("multa", 0) >= 2, "multa_valor": r["multa_valor"],
                      "debito": r["tags"].get("debito", 0) >= 2, "votacao": r["votacao"],
                      "origem": r["origem"], "atual": r is self.atual,
                      "fim": round(r["fim"], 2) if r.get("fim") is not None else None,
                      "fim_h": hms(r["fim"]) if r.get("fim") is not None else "",
                      "dur": duracao_curta(r["fim"] - r["t"]) if r.get("fim") is not None else "",
                      "falado": bool(r["_base"])} for r in self.lista]
            filtros = [{"id": f["id"], "texto": f["texto"], "desc": descrever_filtro(f),
                        "salvo": any(x["id"] == f["id"] for x in self.filtros.lista),
                        "achados": [{"id": r["id"], "rotulo": r["rotulo"], "nivel": n,
                                     "t": r["res_t"] if n >= 2 and r["res_t"] is not None else r["t"],
                                     "resultado": _resultado_do_filtro(f, r)}
                                    for r, n in self.achados(f)]} for f in self.filtros.todos()]
            return {"v": self.versao, "itens": itens, "filtros": filtros}


def _resultado_do_filtro(f: dict, r: dict) -> str:
    """O resultado que fez o processo entrar no filtro (num recurso: 'Desaprovação', não 'Provimento')."""
    tags = [t for t in f.get("resultados") or () if r["tags"].get(t, 0) >= 1]
    if tags:
        return RESULTADOS[max(tags, key=lambda t: r["tags"][t])]
    return RESULTADOS.get(r["resultado"], "")


def resumo_relatoria(r: dict) -> str:
    """'Desaprovação (voto do relator) — Contas de governo · Altamira do Maranhão · exercício 2024'."""
    partes = [" / ".join(NATUREZAS[k] for k in r["naturezas"][:2]) or "Processo"]
    if r.get("ente") and r["ente"] != "prefeitura":
        partes.append(ENTES[r["ente"]])
    if r.get("municipio"):
        partes.append(r["municipio"])
    if r.get("exercicio"):
        partes.append(f"exercício {r['exercicio']}")
    onde = " · ".join(partes)
    if r.get("situacao") == "retirado":
        return f"Retirado de pauta — {onde}"
    if not r.get("resultado"):
        return f"{onde} (aguardando o voto)"
    res = RESULTADOS[r["resultado"]]
    outros = [t for t, p in r["tags"].items() if p >= 3 and t in _FAMILIA and t != r["resultado"]
              and _FAMILIA[t] != _FAMILIA.get(r["resultado"])]
    if outros:
        res += "; " + "; ".join(RESULTADOS[t].lower() for t in outros[:2])
    fonte = _FONTE_CTX.get(r.get("res_classe"), "")
    if r.get("res_peso", 0) < 2:
        fonte = f"indício: {fonte}" if fonte else "indício"
    extra = ""
    if r["tags"].get("multa", 0) >= 2:
        extra += f", com multa{(' de ' + r['multa_valor']) if r.get('multa_valor') else ''}"
    if r["tags"].get("debito", 0) >= 2:
        extra += ", com débito"
    return f"{res}{extra} ({fonte}) — {onde}"


def duracao_curta(segundos: float) -> str:
    """'12 min 05 s', '45 s', '1 h 02 min'."""
    s = int(round(max(0.0, segundos)))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60:02d} s"
    return f"{s // 3600} h {(s % 3600) // 60:02d} min"


def anunciar_terminados(rel: Relatorias | None) -> None:
    """'>> #3 Proc. 1234/2026 [00:12:34 → 00:25:10, 12 min 36 s]: Desaprovação (voto do relator) — ...'"""
    if rel is None:
        return
    for r in rel.terminados():
        if r["fim"] - r["t"] < 15:
            continue
        k = next((i for i, x in enumerate(rel.lista, 1) if x is r), 0)
        avisar(f">> #{k} Proc. {r['rotulo']} [{hms(r['t'])} → {hms(r['fim'])}, "
               f"{duracao_curta(r['fim'] - r['t'])}]: {resumo_relatoria(r)}")


def linhas_relatorias(rel: Relatorias) -> list[str]:
    """Bloco do fim do TXT: os processos relatados e o que bateu com cada filtro."""
    with rel.lock:
        lista = list(rel.lista)
        filtros = rel.filtros.todos()
    if not lista:
        return []
    linhas = ["", LINHA, "PROCESSOS RELATADOS (identificação automática pelo áudio; confira no vídeo):", ""]
    for k, r in enumerate(lista, 1):
        if r["_base"] and r.get("fim") is not None and r["fim"] - r["t"] >= 15:
            quando = f"[{hms(r['t'])} → {hms(r['fim'])}, {duracao_curta(r['fim'] - r['t'])}]"
        elif r["_base"] and r.get("fim") is not None:
            quando = f"[{hms(r['t'])}, só citado]"
        elif r["_base"] or r["situacao"] != "retirado":
            quando = f"[{hms(r['t'])} → em andamento]" if r["_base"] else f"[{hms(r['t'])}]"
        else:
            quando = "[pauta]"
        linhas.append(f"  #{k} {quando} Proc. {r['rotulo']}: {resumo_relatoria(r)}")
        if r.get("res_t") is not None and r["situacao"] in ("julgado", "indicio", "vista"):
            linhas.append(f"      decisão ouvida em {hms(r['res_t'])}"
                          + (" · aprovado pelo plenário" if r.get("proclamado") and r["situacao"] == "julgado" else ""))
    if filtros:
        linhas += ["", "FILTROS:"]
        for f in filtros:
            achados = [(r, n) for r in lista for n in [_nivel_filtro(f, r)] if n >= 2]
            linhas.append(f'  "{f["texto"]}" ({descrever_filtro(f)}): '
                          + (f"{len(achados)} processo(s)" if achados else "nenhum processo"))
            for r, n in achados:
                linhas.append(f"      {r['rotulo']} [{hms(r['res_t'] if r.get('res_t') is not None else r['t'])}] "
                              f"{_resultado_do_filtro(f, r)}" + ("" if n == 3 else " (indício)"))
    return linhas


def notificar_filtro(ativo: bool, ev: dict, url_painel: str = "") -> None:
    if not ativo or not _NOTIFICACAO_OK or not shutil.which("termux-notification"):
        return
    titulo = f"Filtro: {ev['filtro'][:50]}"
    texto = f"Processo {ev['rotulo']}: {ev['desc']}"[:300]
    cmd = ["termux-notification", "--id", f"tce-filtro-{ev['filtro_id']}-{ev['num']}", "--title", titulo,
           "--content", texto, "--priority", "high", "--vibrate", "300,150,300", "--sound", "--group", "tce-filtro"]
    if url_painel:
        cmd += ["--action", f"termux-open-url {url_painel}"]

    def enviar():
        try:
            subprocess.run(cmd, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    threading.Thread(target=enviar, daemon=True).start()


def anunciar_filtros(eventos, notif: bool = False, url_painel: str = "") -> None:
    for ev in eventos:
        if ev.get("antigo"):
            continue
        if ev["nivel"] == 3:
            avisar(f'\a\n>>> FILTRO "{ev["filtro"]}": processo {ev["rotulo"]} [{ev["h"]}]')
            avisar(f"    {ev['desc']}\n")
            notificar_filtro(notif, ev, url_painel)
        elif ev["nivel"] == 2:
            avisar(f'   (filtro "{ev["filtro"]}": indício no processo {ev["rotulo"]}: {ev["desc"]})')
        else:
            avisar(f'   (filtro "{ev["filtro"]}": começou o processo {ev["rotulo"]}; aviso quando sair o voto)')


def preparar_relatorias(a) -> Relatorias | None:
    if sem_acento(str(getattr(a, "relatorias", "auto") or "auto")) in ("nao", "0", "no", "off") \
            or perfil_geral(a):
        return None
    try:
        rel = Relatorias(arquivo_filtros(a.dados))
    except Exception as e:  # noqa: BLE001 - nunca impede a transcrição
        avisar(f"   (identificador de relatorias desligado: {e})")
        return None
    if rel.filtros.lista:
        avisar(f">> Filtros: {len(rel.filtros.lista)} ativo(s). Aviso quando um processo relatado se encaixar:")
        for f in rel.filtros.lista:
            avisar(f'     "{f["texto"]}" -> {descrever_filtro(f)}')
    return rel


# ----------------------------------------------------------------------------
# palavras: avisa quando alguém fala um nome, número ou assunto escolhido
# (vale para qualquer vídeo ou áudio: sessão, audiência, reunião, aula...)
# ----------------------------------------------------------------------------

def perfil_geral(a) -> bool:
    """Perfil 'geral': qualquer vídeo/áudio, sem pauta, processos e vocabulário do TCE."""
    return sem_acento(str(getattr(a, "perfil", "tce") or "tce")).strip() in ("geral", "outro", "outros", "g")


def norm_busca(texto: str, curinga: bool = False) -> str:
    """Do jeito que a busca de palavras compara: sem acento, minúsculo, sem pontuação e com os
    números em algarismos ('dois mil e vinte e cinco' -> 2025, '1.234' -> 1234, '12 barra 25' -> 12/25)."""
    n = sem_acento(unicodedata.normalize("NFKC", texto or ""))
    n = re.sub(r"(?<=\d)\.(?=\d{3}(?!\d))", "", n)                  # 1.234 -> 1234
    n = re.sub(r"[^\w/*]+" if curinga else r"[^\w/]+", " ", n).replace("_", " ")
    n = juntar_milhares(extenso_para_digitos(" ".join(n.split())))
    n = re.sub(r"(\d)\s*(?:/|\bbarra\b)\s*(\d)", r"\1/\2", n)
    n = re.sub(r"(?<!\d)/|/(?!\d)", " ", n)                           # barra solta ('e/ou')
    return " ".join(n.split())


# palavras de ligação que podem aparecer no meio ("Adriana de Matos", "processo número 1234")
_PAL_LIGA = r"(?:\s+(?:de|da|do|das|dos|e|numero|n|no|nr))?\s+"
_PAL_GENERICAS = {"processo", "processos", "proc", "autos", "numero", "num", "nr", "n", "no", "o", "a", "de"}


def _pal_numero(num: str) -> str:
    # número dito algarismo por algarismo ou em pedaços ('12 34') também vale
    return r"(?<!\d)" + (r"\s?".join(num) if len(num) >= 3 else num) + r"(?!\d)"


def _pal_token(t: str) -> str:
    if t.endswith("*"):
        return re.escape(t.rstrip("*")) + r"\w*"
    if "/" in t:
        num, _, ano = t.partition("/")
        if not num.isdigit():
            return re.escape(t)
        p = _pal_numero(num)
        if ano.isdigit() and len(ano) in (2, 4):
            pa = rf"(?:19|20)?{ano[-2:]}" if len(ano) == 2 or ano[:2] in ("19", "20") else ano
            # com o ano certo, ou sem ano nenhum (não com outro ano)
            return p + rf"(?:(?:\s?/\s?|\s+de\s+){pa}(?!\d)|(?!\s?/\s?\d|\s+de\s+\d))"
        return p
    if t.isdigit():
        return _pal_numero(t)
    if len(t) >= 3 and t.isalpha():    # plural: multa/multas, licitação/licitações, papel/papéis
        if t.endswith("ao"):
            return re.escape(t[:-2]) + r"(?:ao|oes|aos|aes)"
        if t.endswith("l"):
            return re.escape(t[:-1]) + r"(?:l|is)"
        if t.endswith("m"):
            return re.escape(t[:-1]) + r"(?:m|ns)"
        return re.escape(t) + r"(?:s|es)?"
    return re.escape(t)


def interpretar_palavra(texto: str) -> dict | None:
    """'Licitação' / 'Adriana Matos' / '1234/2025' / 'licit*' -> o que procurar na fala."""
    bruto = re.sub(r"\s+", " ", texto or "").strip().strip("\"'“”")[:120]
    toks = [t for t in norm_busca(bruto, curinga=True).split() if t.strip("*")]
    if any(c.isdigit() for t in toks for c in t):
        toks = [t for t in toks if t not in _PAL_GENERICAS] or toks
    junto = "".join(toks).replace("*", "")
    if not toks or (len(junto) < 3 and not junto.isdigit()) or (junto.isdigit() and len(junto) < 2):
        return None
    toks = toks[:8]
    rx = re.compile(r"(?<![\w/])" + _PAL_LIGA.join(_pal_token(t) for t in toks) + r"(?!\w)")
    so_letras = all(t.rstrip("*").isalpha() for t in toks)
    return {"id": hashlib.sha1(" ".join(toks).encode()).hexdigest()[:8], "texto": bruto, "toks": toks,
            "rx": rx, "inteiras": [re.compile(_pal_token(t) + r"$") for t in toks],
            "parecida": so_letras and any(len(t) >= 5 and not t.endswith("*") for t in toks)}


def _tok_parecido(p: str, w: str, rigor: float) -> bool:
    """Nome/palavra escrita um pouco diferente pelo Whisper (Mattos/Matos, Sousa/Souza)."""
    if p.endswith("*") or len(p) < 5 or w[:1] != p[:1] or abs(len(w) - len(p)) > 2 or not w.isalpha():
        return False
    import difflib
    return difflib.SequenceMatcher(None, p, w).ratio() >= rigor


_PAL_CONECTIVOS = {"de", "da", "do", "das", "dos", "e"}


def _pos_no_original(texto: str, pos_norm: int) -> int:
    """Posição no texto original de um ponto do texto normalizado (números por extenso
    encolhem: 'mil duzentos e trinta e quatro' vira '1234')."""
    ini, fim = 0, len(texto)
    while ini < fim:
        meio = (ini + fim) // 2
        if len(norm_busca(texto[:meio])) < pos_norm:
            ini = meio + 1
        else:
            fim = meio
    return ini


def _trecho_perto(texto: str, i: int, antes: int = 70, depois: int = 170) -> str:
    i = max(0, min(len(texto), i))
    ini, fim = max(0, i - antes), min(len(texto), i + depois)
    if ini > 0:
        ini = texto.find(" ", ini) + 1 or ini
    if fim < len(texto):
        fim = texto.rfind(" ", i, fim) if texto.rfind(" ", i, fim) > i else fim
    return ("…" if ini > 0 else "") + texto[ini:fim].strip() + ("…" if fim < len(texto) else "")


def arquivo_palavras(dados: str) -> str:
    return os.path.join(dados, "palavras.json")


class Palavras:
    """As palavras salvas (dados/palavras.json) e onde cada uma foi falada nesta transcrição."""

    LIMITE_HIST = 3_000_000       # ~4 h de fala guardadas para procurar uma palavra nova
    INTERVALO_AVISO = 60.0        # a mesma palavra de novo em menos de 1 min: entra na lista, sem alarde

    def __init__(self, arquivo: str):
        self.arquivo = arquivo
        self.lista: list[dict] = []
        self.temporarias: list[dict] = []
        self.achados: dict[str, list[dict]] = {}
        self.ultimo_aviso: dict[str, float] = {}
        self.hist: list[tuple[float, str, str]] = []
        self._tam_hist = 0
        self.lock = threading.RLock()
        self.versao = 0
        self._mtime = 0.0
        self._carregar()

    # ---- lista salva ----
    def _carregar(self) -> None:
        dados = ler_json(self.arquivo, None) if self.arquivo else None
        lista = dados.get("palavras") if isinstance(dados, dict) else None
        self.lista = []
        for p in lista or []:
            novo = interpretar_palavra(p.get("texto", "")) if isinstance(p, dict) else None
            if novo and not any(x["id"] == novo["id"] for x in self.lista):
                self.lista.append(novo)
        try:
            self._mtime = os.path.getmtime(self.arquivo) if self.arquivo else 0.0
        except OSError:
            self._mtime = 0.0

    def _salvar(self) -> None:
        if not self.arquivo:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.arquivo)), exist_ok=True)
        salvar_json(self.arquivo, {"palavras": [{"texto": p["texto"]} for p in self.lista]})
        self._mtime = os.path.getmtime(self.arquivo)

    def todas(self) -> list[dict]:
        ids = {p["id"] for p in self.lista}
        return self.lista + [p for p in self.temporarias if p["id"] not in ids]

    def recarregar_se_mudou(self) -> list[dict]:
        """O 'tce palavra' (em outra tela) mudou a lista: devolve as palavras novas."""
        try:
            mtime = os.path.getmtime(self.arquivo) if self.arquivo else 0.0
        except OSError:
            mtime = 0.0
        if mtime == self._mtime:
            return []
        with self.lock:
            antes = {p["id"] for p in self.todas()}
            self._carregar()
            self.versao += 1
            return [p for p in self.todas() if p["id"] not in antes]

    def adicionar(self, texto: str, salvar: bool = True) -> tuple[dict | None, list[dict]]:
        """Salva a palavra e procura no que já foi transcrito (sem alarde)."""
        p = interpretar_palavra(texto)
        if p is None:
            return None, []
        with self.lock:
            destino = self.lista if salvar else self.temporarias
            if not any(x["id"] == p["id"] for x in self.todas()):
                destino.append(p)
                if salvar:
                    self._salvar()
            p = next(x for x in self.todas() if x["id"] == p["id"])
            eventos = self._procurar(self.hist, [p], quieto=True)
            self.versao += 1
            return p, eventos

    def remover(self, chave: str) -> int:
        with self.lock:
            antes = len(self.lista)
            if chave in ("tudo", "todas", "todos", "all", "*"):
                self.lista = []
            elif chave.isdigit() and 1 <= int(chave) <= len(self.lista):
                del self.lista[int(chave) - 1]
            else:
                self.lista = [p for p in self.lista if p["id"] != chave]
            if len(self.lista) != antes:
                self._salvar()
                ids = {p["id"] for p in self.todas()}
                self.achados = {k: v for k, v in self.achados.items() if k in ids}
                self.versao += 1
            return antes - len(self.lista)

    # ---- procurar na fala ----
    def _guardar(self, textos) -> None:
        self.hist.extend(textos)
        self._tam_hist += sum(len(x[1]) for x in textos)
        while self._tam_hist > self.LIMITE_HIST and len(self.hist) > 1:
            self._tam_hist -= len(self.hist.pop(0)[1])

    def _parecida(self, p: dict, toks: list[str]) -> tuple[str, float] | None:
        """Todas as partes iguais ou bem parecidas, ignorando 'de/da/dos' no meio. Com mais de
        uma parte, pelo menos uma tem de ser igual; palavra sozinha, só muito parecida."""
        ks = [k for k, t in enumerate(p["toks"]) if t not in _PAL_CONECTIVOS] or list(range(len(p["toks"])))
        pos = [i for i, w in enumerate(toks) if w not in _PAL_CONECTIVOS]
        n = len(ks)
        rigor = 0.88 if n == 1 else 0.8       # prefeito ≠ perfeito; Joaquim Souza = Joaquim Sousa
        for j in range(len(pos) - n + 1):
            janela = [toks[pos[j + x]] for x in range(n)]
            iguais = [bool(p["inteiras"][k].match(w)) for k, w in zip(ks, janela)]
            if (n == 1 or any(iguais)) and all(ig or _tok_parecido(p["toks"][k], w, rigor)
                                               for ig, k, w in zip(iguais, ks, janela)):
                return " ".join(toks[pos[j]:pos[j + n - 1] + 1]), len(" ".join(toks[:pos[j]])) + (1 if pos[j] else 0)
        return None

    def _procurar(self, textos, entradas, quieto: bool = False) -> list[dict]:
        eventos = []
        for t, tx, nb in textos:
            toks = None
            for p in entradas:
                m = p["rx"].search(nb)
                if m:
                    exato, achado, pos = True, m.group(0), m.start()
                elif p["parecida"]:
                    toks = toks if toks is not None else nb.split()
                    r = self._parecida(p, toks)
                    if not r:
                        continue
                    exato, (achado, pos) = False, r
                else:
                    continue
                lst = self.achados.setdefault(p["id"], [])
                tt = round(float(t), 2)
                if any(o["t"] == tt for o in lst[-50:]):
                    continue
                o = {"t": tt, "h": hms(t), "trecho": _trecho_perto(tx, _pos_no_original(tx, pos)), "exato": exato,
                     "achado": achado}
                lst.append(o)
                del lst[:-500]
                ultimo = self.ultimo_aviso.get(p["id"])
                calado = quieto or (ultimo is not None and 0 <= t - ultimo < self.INTERVALO_AVISO)
                if not quieto:
                    self.ultimo_aviso[p["id"]] = t
                eventos.append({"tipo": "palavra", "palavra": p["texto"], "palavra_id": p["id"], "rotulo": p["texto"],
                                "forca": "forte" if exato else "talvez", "antigo": calado, **o})
        return eventos

    def analisar(self, pars, silencioso: bool = False) -> list[dict]:
        """Procura as palavras nos parágrafos novos. Devolve os avisos (antigo=True: sem alarde)."""
        with self.lock:
            eventos = []
            novas = self.recarregar_se_mudou()
            if novas:
                eventos += self._procurar(self.hist, novas, quieto=True)
            textos = [(t, tx, norm_busca(tx)) for t, tx in pars or () if tx and not tx.startswith("[")]
            self._guardar(textos)
            if self.todas():
                eventos += self._procurar(textos, self.todas(), quieto=silencioso)
            if eventos:
                self.versao += 1
            return eventos

    def resumo(self) -> dict:
        with self.lock:
            return {"v": self.versao, "lista": [
                {"id": p["id"], "texto": p["texto"], "n": len(self.achados.get(p["id"], [])),
                 "exatas": sum(1 for o in self.achados.get(p["id"], []) if o["exato"]),
                 "ocorrencias": self.achados.get(p["id"], [])[-200:]} for p in self.todas()]}


def linhas_palavras(pal: Palavras | None) -> list[str]:
    """Bloco do fim do TXT: onde cada palavra procurada foi falada."""
    if pal is None:
        return []
    lista = pal.resumo()["lista"]
    if not lista:
        return []
    linhas = ["", LINHA, "PALAVRAS PROCURADAS (busca automática no texto; confira no vídeo/áudio):", ""]
    for p in lista:
        ocs = pal.achados.get(p["id"], [])
        if not ocs:
            linhas.append(f'  "{p["texto"]}": não foi falada')
            continue
        exatas = sum(1 for o in ocs if o["exato"])
        resumo = f"{exatas} vez(es)" if exatas else "nenhuma vez exata"
        if len(ocs) > exatas:
            resumo += f" + {len(ocs) - exatas} parecida(s)"
        linhas.append(f'  "{p["texto"]}": {resumo}')
        for o in ocs[:60]:
            extra = "" if o["exato"] else f'(parecido: "{o["achado"]}") '
            linhas.append(f"      [{o['h']}] {extra}{o['trecho']}")
        if len(ocs) > 60:
            linhas.append(f"      ... e mais {len(ocs) - 60}")
    return linhas


# ----------------------------------------------------------------------------
# assuntos: trechos em que se falou da mesma coisa (aproximado)
# ----------------------------------------------------------------------------
# Para audiências, reuniões e qualquer fala longa: separa o texto onde o vocabulário muda
# (TextTiling: compara as palavras dos minutos antes e depois de cada ponto) e dá a cada trecho
# as palavras que mais o distinguem dos outros. Não usa internet nem modelo: é estatística das
# palavras, então é aproximado — serve para achar no vídeo/áudio, não para citar.

_ASS_PARADAS = set("""
a o e as os um uma uns umas de da do das dos em no na nos nas ao aos à às por pelo pela pelos
pelas para pra pro com sem que se nao sim ja foi ser sao era eram ha isso isto esse essa este
esta esses essas estes estas aquele aquela aquilo ele ela eles elas eu nos voce voces lhe lhes
me te mim meu minha meus minhas seu sua seus suas nosso nossa dele dela deles delas senhor
senhora senhores senhoras excelencia vossa doutor doutora tambem entao aqui ali la muito muita
muitos muitas bem mal mais menos mas ou porque quando onde qual quais quem como entre sobre
ate depois antes ainda tem ter tinha tenho temos tinham vai vou vamos fazer feito faz fez
num numa coisa coisas agora hoje dia todos todas todo toda tudo nada algum alguma alguns
algumas outro outra outros outras mesmo mesma mesmos mesmas cada aqui so apenas porem pois
assim tal tais esta estao estava estavam estamos fica ficou pode podem poderia deve devem
disse diz dizer falar fala falou certo certa entendeu entendi acho achar olha veja ver vem
vez vezes sendo sido seria serao sera sejam seja houve haver havia aquelas aqueles
primeiro primeira segundo segunda ponto parte questao forma momento caso casos sentido
obrigado obrigada bom boa dias tarde noite gente ne ai ta tao tanto tanta tantos tantas
tendo possa possam cuida cuidam cuidando dentre votando voto votos voto entendo propondo propoe
acompanho acompanha manifestou manifesta tiveram terminou vossas nobre excelentissimo excelentissima
relato relator relatora relatoria conselheiro conselheira conselheiros processo processos numero
sessao declaro respectivo respectiva instruida instruido devidamente varias varios visando inclusive
atual diferentes salva prestar totais quero queria gostaria pedir peco digo dizendo falando chama
chamado chamada pessoa pessoas senhoria presidente presidenta exatamente realmente justamente
inclusive sobretudo portanto contudo todavia enquanto embora conforme segundo durante desde apos
""".split())


def _ass_raiz(w: str) -> str:
    """Junta singular/plural e algumas variações (licitacao/licitacoes, contrato/contratos)."""
    for suf, novo in (("coes", "cao"), ("soes", "sao"), ("oes", "ao"), ("aes", "ao"), ("ais", "al"),
                      ("eis", "el"), ("is", "il"), ("ns", "m"), ("res", "r"), ("zes", "z"), ("s", "")):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: len(w) - len(suf)] + novo
    return w


def _ass_palavras(texto: str) -> list[tuple[str, str]]:
    """(raiz, forma original) das palavras que contam para o assunto."""
    out = []
    for orig in re.findall(r"[^\W\d_]{4,}", texto or ""):
        w = sem_acento(orig.lower())
        if w in _ASS_PARADAS:
            continue
        out.append((_ass_raiz(w), orig.lower()))
    return out


LIMIAR_JUNTAR = 0.3


def assuntos(pars, fim: float | None = None, minimo: float | None = None) -> list[dict]:
    """[{t, fim, h, fim_h, chaves: [palavras], trecho}] — vazio se a fala for curta demais."""
    pars = [(float(t), tx) for t, tx in pars or () if tx and not tx.startswith("[")]
    if len(pars) < 6:
        return []
    ini = pars[0][0]
    fim = float(fim) if fim is not None else pars[-1][0] + min(120.0, len(pars[-1][1]) / 15.0)
    dur = fim - ini
    if dur < 300:                                    # menos de 5 min: não vale separar
        return []
    minimo = minimo or max(90.0, min(600.0, dur / 25))   # trecho mínimo: 1,5 a 10 min
    janela = max(90.0, minimo)                           # segundos comparados antes/depois
    # unidades de ~20 s (parágrafo longo da versão fiel é dividido pelo tamanho)
    unidades = []
    for k, (t, tx) in enumerate(pars):
        t2 = pars[k + 1][0] if k + 1 < len(pars) else fim
        frases = [f for f in re.split(r"(?<=[.!?])\s+", tx) if f.strip()] or [tx]
        passo = max(0.0, t2 - t) / len(frases)
        for j, f in enumerate(frases):
            unidades.append((t + j * passo, f))
    pal = [_ass_palavras(f) for _, f in unidades]
    tempos = [t for t, _ in unidades]
    n = len(unidades)

    def contagem(a: int, b: int) -> dict:
        c = {}
        for k in range(max(0, a), min(n, b)):
            for r, _ in pal[k]:
                c[r] = c.get(r, 0) + 1
        return c

    def cosseno(x: dict, y: dict) -> float:
        if not x or not y:
            return 0.0
        num = sum(v * y.get(k, 0) for k, v in x.items())
        den = math.sqrt(sum(v * v for v in x.values()) * sum(v * v for v in y.values()))
        return num / den if den else 0.0

    # semelhança entre os ~'janela' segundos antes e depois de cada ponto
    sims = []
    a = b = 0
    for k in range(1, n):
        t = tempos[k]
        while a < k and tempos[a] < t - janela:
            a += 1
        b = max(b, k)
        while b < n and tempos[b] < t + janela:
            b += 1
        sims.append((k, cosseno(contagem(a, k), contagem(k, b))))
    if not sims:
        return []
    vals = [s for _, s in sims]
    # suaviza um pouco (média de 3) e mede a profundidade de cada vale
    suav = [sum(vals[max(0, i - 1):i + 2]) / len(vals[max(0, i - 1):i + 2]) for i in range(len(vals))]
    prof = []
    for i, s in enumerate(suav):
        # o pico mais próximo de cada lado (como no TextTiling)
        j = i
        while j > 0 and suav[j - 1] >= suav[j]:
            j -= 1
        esq = suav[j]
        j = i
        while j < len(suav) - 1 and suav[j + 1] >= suav[j]:
            j += 1
        dir_ = suav[j]
        prof.append((esq - s) + (dir_ - s))
    media = sum(prof) / len(prof)
    desvio = math.sqrt(sum((p - media) ** 2 for p in prof) / len(prof))
    corte = media + desvio * 0.5
    candidatos = sorted(((prof[i], sims[i][0]) for i in range(len(prof)) if prof[i] > corte and prof[i] > 0.05),
                        reverse=True)
    cortes = []
    for p, k in candidatos:                           # os vales mais fundos primeiro, longe uns dos outros
        t = tempos[k]
        if t - ini < minimo or fim - t < minimo:
            continue
        # o ponto exato: onde o antes e o depois menos se parecem, perto do vale
        perto = [(vals[i], sims[i][0]) for i in range(len(sims)) if abs(tempos[sims[i][0]] - t) <= janela / 2]
        k2 = min(perto)[1] if perto else k
        if tempos[k2] - ini >= minimo and fim - tempos[k2] >= minimo:
            k, t = k2, tempos[k2]
        if all(abs(t - tempos[c]) >= minimo for c in cortes):
            cortes.append(k)
    cortes.sort()
    # trechos vizinhos que falam da mesma coisa viram um só
    # (palavras que aparecem na fala toda — "contas", "município" — quase não pesam)
    lim = [0] + cortes + [n]
    cs = [contagem(x, y) for x, y in zip(lim, lim[1:])]
    df_ini = {}
    for c in cs:
        for r in c:
            df_ini[r] = df_ini.get(r, 0) + 1
    idf = {r: math.log((len(cs) + 1) / v) for r, v in df_ini.items()}

    def pesado(c: dict) -> dict:
        return {r: v * idf.get(r, 0.0) for r, v in c.items()}
    while cortes:
        lim = [0] + cortes + [n]
        cs = [pesado(contagem(x, y)) for x, y in zip(lim, lim[1:])]
        par = max(range(len(cortes)), key=lambda i: cosseno(cs[i], cs[i + 1]))
        if cosseno(cs[par], cs[par + 1]) < LIMIAR_JUNTAR:
            break
        del cortes[par]
    limites = [0] + cortes + [n]
    segs = []
    for x, y in zip(limites, limites[1:]):
        c = contagem(x, y)
        formas = {}
        for k in range(x, y):
            for r, o in pal[k]:
                formas.setdefault(r, {})
                formas[r][o] = formas[r].get(o, 0) + 1
        segs.append({"ini": x, "fim": y, "c": c, "formas": formas})
    nseg = len(segs)
    df = {}
    for s in segs:
        for r in s["c"]:
            df[r] = df.get(r, 0) + 1
    total = sum(sum(s["c"].values()) for s in segs) or 1
    geral = {}
    for s in segs:
        for r, v in s["c"].items():
            geral[r] = geral.get(r, 0) + v
    out = []
    for i, s in enumerate(segs):
        tam = sum(s["c"].values()) or 1
        notas = []
        for r, v in s["c"].items():
            if v < 2:
                continue
            # frequente aqui, rara no resto da fala
            nota = (v / tam) * math.log((nseg + 1) / df[r]) if nseg > 1 else v / tam
            nota *= math.log(1 + v) * (v / tam) / max(geral[r] / total, 1e-9) ** 0.5
            notas.append((nota, r))
        notas.sort(reverse=True)
        chaves = []
        for _, r in notas:
            forma = max(s["formas"][r].items(), key=lambda kv: kv[1])[0]
            if forma not in chaves:
                chaves.append(forma)
            if len(chaves) >= 5:
                break
        t0 = ini if i == 0 else tempos[s["ini"]]
        t1 = fim if i == nseg - 1 else tempos[s["fim"]]
        out.append({"n": i + 1, "t": round(t0, 2), "fim": round(t1, 2), "h": hms(t0), "fim_h": hms(t1),
                    "dur": round(t1 - t0, 2), "dur_txt": duracao_curta(t1 - t0), "chaves": chaves,
                    "trecho": unidades[s["ini"]][1][:160]})
    return out if len(out) >= 2 else []


def linhas_assuntos(lista) -> list[str]:
    if not lista:
        return []
    linhas = ["", LINHA, "ASSUNTOS (separação automática e aproximada pelas palavras faladas; confira no vídeo/áudio):",
              ""]
    for a in lista:
        linhas.append(f"  A{a['n']} [{a['h']} → {a['fim_h']}, {duracao_curta(a['dur'])}] "
                      f"{', '.join(a['chaves']) or '(sem palavras marcantes)'}")
        linhas.append(f"       começa com: \"{a['trecho']}\"")
    return linhas


def quer_assuntos(a) -> bool:
    v = str(getattr(a, "assuntos", "auto") or "auto").lower()
    if v in ("sim", "s", "1", "yes"):
        return True
    if v in ("nao", "não", "n", "0", "no"):
        return False
    return perfil_geral(a)


def assuntos_de_pars(a, pars, fim=None, escrever=None) -> list[dict]:
    """Separa os assuntos (perfil geral, ou --assuntos sim), mostra e (se der) põe no TXT."""
    if not quer_assuntos(a):
        return []
    try:
        lst = assuntos(pars, fim)
        linhas = linhas_assuntos(lst)
        for linha in linhas[2:]:
            avisar(linha)
        if escrever is not None and linhas:
            escrever(linhas)
        return lst
    except Exception as e:  # noqa: BLE001 - extra: nunca atrapalha o TXT
        avisar(f"   (erro ao separar os assuntos: {e})")
        return []


def notificar_palavra(ativo: bool, ev: dict, url_painel: str = "") -> None:
    if not ativo or not _NOTIFICACAO_OK or not shutil.which("termux-notification"):
        return
    cmd = ["termux-notification", "--id", f"tce-palavra-{ev['palavra_id']}", "--title",
           f"Falaram: {ev['palavra'][:50]} ({ev['h']})", "--content", ev["trecho"][:300], "--priority", "high",
           "--vibrate", "300,150,300", "--sound", "--group", "tce-palavra"]
    if url_painel:
        cmd += ["--action", f"termux-open-url {url_painel}"]

    def enviar():
        try:
            subprocess.run(cmd, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    threading.Thread(target=enviar, daemon=True).start()


def anunciar_palavras(eventos, notif: bool = False, url_painel: str = "") -> None:
    for ev in eventos:
        if ev.get("antigo"):
            continue
        if ev["forca"] == "forte":
            avisar(f'\a\n>>> PALAVRA "{ev["palavra"]}" [{ev["h"]}]: {ev["trecho"]}\n')
            notificar_palavra(notif, ev, url_painel)
        else:
            avisar(f'   (parecido com "{ev["palavra"]}" [{ev["h"]}]: "{ev["achado"]}")')


def preparar_palavras(a) -> Palavras | None:
    if sem_acento(str(getattr(a, "palavras", "auto") or "auto")) in ("nao", "0", "no", "off"):
        return None
    try:
        pal = Palavras(arquivo_palavras(a.dados))
    except Exception as e:  # noqa: BLE001 - nunca impede a transcrição
        avisar(f"   (busca de palavras desligada: {e})")
        return None
    if pal.lista:
        avisar(">> Palavras: aviso quando alguém falar " + ", ".join(f'"{p["texto"]}"' for p in pal.lista[:12])
               + (" ..." if len(pal.lista) > 12 else ""))
    return pal


def cmd_palavra(a) -> int:
    pal = Palavras(arquivo_palavras(a.dados))
    textos = [t.strip() for t in (a.texto or []) if t.strip()]
    if a.apagar is not None:
        n = pal.remover(str(a.apagar).strip() or "tudo")
        avisar(f">> {n} palavra(s) apagada(s)." if n else ">> Nenhuma palavra com esse número.")
    for texto in textos:
        p, _ = pal.adicionar(texto)
        if p is None:
            avisar(f'>> "{texto}" é curto demais para procurar (use 3 letras ou mais).')
            continue
        avisar(f'>> Palavra salva: "{p["texto"]}"')
    if textos:
        avisar("   Na próxima transcrição (e na que está rodando) aviso quando alguém falar.\n"
               "   Vale sem acento e maiúscula, no plural, número por extenso ('mil e vinte' = 1020)\n"
               "   e nome um pouco diferente (marcado como parecido).")
    if not pal.lista:
        avisar('Nenhuma palavra salva. Exemplos: tce palavra "licitação"   tce palavra "Fulano de Tal"\n'
               '                               tce palavra "1234/2025"     tce palavra "licit*" (começo da palavra)')
        return 0 if not textos else 1
    if not textos or a.apagar is not None:
        avisar("Palavras salvas:")
        for i, p in enumerate(pal.lista, 1):
            avisar(f'  {i}. "{p["texto"]}"')
        avisar("Para apagar: tce palavra apagar NÚMERO (ou: tce palavra apagar tudo)")
    return 0


def paragrafos_txt(caminho: str, limite: int | None = None) -> list[tuple[float, str]]:
    """Os parágrafos [hh:mm:ss] de um TXT do TCE Transcritor (ou de outro com esse formato)."""
    try:
        with open(caminho, "rb") as f:
            bruto = f.read(limite) if limite else f.read()
    except OSError:
        return []
    pars = []
    for m in re.finditer(r"^\[(\d\d):(\d\d):(\d\d)\] (.+?)(?=\n\n|\n\[|\Z)", bruto.decode("utf-8", "replace"),
                         re.M | re.S):
        pars.append((int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)),
                     re.sub(r"\s*\n\s*", " ", m.group(4).strip())))
    return pars


def cmd_filtro(a) -> int:
    filtros = Filtros(arquivo_filtros(a.dados))
    texto = " ".join(a.texto or []).strip()
    if a.apagar is not None:
        n = filtros.remover(str(a.apagar).strip() or "tudo")
        avisar(f">> {n} filtro(s) apagado(s)." if n else ">> Nenhum filtro com esse número.")
    elif texto:
        f = filtros.adicionar(texto)
        if f is None:
            avisar(">> Não entendi esse filtro. Exemplos:\n"
                   '     tce filtro "contas de governo desaprovadas"\n'
                   '     tce filtro "contas de gestão da câmara regulares ou irregulares"\n'
                   '     tce filtro "representações procedentes com multa"')
            return 1
        avisar(f'>> Filtro salvo: "{f["texto"]}"\n   Entendi: {descrever_filtro(f)}')
        avisar("   Na próxima live (e na que está rodando) o TCE avisa quando um processo relatado se encaixar.")
    if not filtros.lista:
        avisar("Nenhum filtro salvo. Exemplo: tce filtro \"contas de governo desaprovadas\"")
        return 0
    if not texto or a.apagar is not None:
        avisar("Filtros salvos:")
        for i, f in enumerate(filtros.lista, 1):
            avisar(f'  {i}. "{f["texto"]}"\n       -> {descrever_filtro(f)}')
        avisar("Para apagar: tce filtro apagar NÚMERO (ou: tce filtro apagar tudo)")
    return 0


def painel_pronto(a, titulo: str, link: str, txt: str, pars, pauta, rel, pal: Palavras | None = None,
                  ass=None) -> None:
    """Abre o painel com uma transcrição inteira já pronta: o texto, os avisos da pauta e
    dos filtros, e a lista de processos relatados. Fica aberto até Enter no Termux."""
    if not quer_painel(a, False) or not pars:
        return
    try:
        painel = abrir_painel(a, titulo, link, id_youtube(link), False, txt, None, pauta, rel, pal)
    except Exception as e:  # noqa: BLE001 - o painel nunca impede o resultado no TXT
        avisar(f"   (não consegui abrir o painel: {e})")
        return
    if painel is None:
        return
    try:
        avisos = pauta.analisar(pars) if pauta is not None and pauta.itens else []
        painel.adicionar(com_marcas_pauta(pars, avisos) if avisos else pars)
        painel.alertar(avisos)
        if rel is not None:
            with rel.lock:
                eventos = [rel._evento(f, r, n, True) for f in rel.filtros.todos()
                           for r, n in rel.achados(f) if n >= 2]
            painel.alertar(eventos)
        try:
            if pal is not None:     # a 1ª vez (exata, se houver) que cada palavra foi falada
                with pal.lock:
                    prim = []
                    for p in pal.todas():
                        ocs = pal.achados.get(p["id"], [])
                        o = next((x for x in ocs if x["exato"]), ocs[0] if ocs else None)
                        if o:
                            prim.append({"tipo": "palavra", "palavra": p["texto"], "palavra_id": p["id"],
                                         "rotulo": p["texto"], "forca": "forte" if o["exato"] else "talvez", **o})
                painel.alertar(sorted(prim, key=lambda e: e["t"]))
            if ass:
                painel.definir_assuntos(ass)
        except Exception as e:  # noqa: BLE001 - o TXT já está pronto; o painel é extra
            avisar(f"   (aviso: {e})")
        painel.atualizar(transcrito=hms(pars[-1][0]), pronto=True)
        segurar_painel(painel)
    finally:
        painel.encerrar(0.5)


def fim_estimado(pars) -> float | None:
    """Onde termina a fala de um texto pronto: o último parágrafo e o tempo de falá-lo (~15 letras/s)."""
    if not pars:
        return None
    t, tx = pars[-1]
    return float(t) + min(120.0, len(tx) / 15.0)


def palavras_de_pars(a, pars, escrever=None) -> Palavras | None:
    """Texto que chegou pronto: procura as palavras salvas, mostra e (se der) põe no TXT."""
    pal = preparar_palavras(a)
    if pal is None or not pal.lista:
        return pal
    try:
        pal.analisar(pars, silencioso=True)
        linhas = linhas_palavras(pal)
        for linha in linhas[2:]:
            avisar(linha)
        if escrever is not None and linhas:
            escrever(linhas)
    except Exception as e:  # noqa: BLE001 - o TXT já está salvo; isto é só um extra
        avisar(f"   (erro na busca de palavras: {e})")
    return pal


def relatorias_de_txt(a, caminho: str, anexar: bool = False) -> None:
    """TXT que chegou pronto (nuvem): lista os processos relatados e os filtros, põe a lista
    no fim do TXT e abre o painel com tudo."""
    try:
        pars = paragrafos_txt(caminho)
        if not pars:
            return
        pauta = preparar_pauta(a, nova=True, ao_vivo=False)
        rel = preparar_relatorias(a)

        def anexar_linhas(linhas):
            if anexar:
                with open(caminho, "a", encoding="utf-8") as f:
                    f.write("\n".join(linhas) + "\n")
        if rel is not None:
            rel.analisar(pars, (), pauta, silencioso=True)
            rel.encerrar(fim_estimado(pars))
            linhas = linhas_relatorias(rel)
            if linhas:
                for linha in linhas[2:]:
                    avisar(linha)
                anexar_linhas(linhas)
        pal = palavras_de_pars(a, pars, anexar_linhas)
        ass = assuntos_de_pars(a, pars, fim_estimado(pars), anexar_linhas)
        titulo, link = titulo_do_txt(caminho)
        painel_pronto(a, titulo, link, caminho, pars, pauta, rel, pal, ass)
    except Exception as e:  # noqa: BLE001 - o TXT já está salvo; isto é só um extra
        avisar(f"   (não consegui montar a lista de processos: {e})")


def titulo_do_txt(caminho: str) -> tuple[str, str]:
    """(título, link) do cabeçalho de um TXT do TCE Transcritor."""
    titulo, link = "", ""
    try:
        with open(caminho, encoding="utf-8", errors="replace") as f:
            for _, linha in zip(range(20), f):
                if linha.startswith("Título:") and not titulo:
                    titulo = linha.split(":", 1)[1].strip()
                elif linha.startswith("Link:") and not link:
                    link = linha.split(":", 1)[1].strip()
    except OSError:
        pass
    return titulo or os.path.splitext(os.path.basename(caminho))[0], link


def cmd_relatorias(a) -> int:
    """Lê um TXT já pronto (live, fiel, gravada) e lista os processos relatados e os filtros."""
    caminho = a.arquivo
    if not caminho:
        pasta = os.path.expanduser(a.pasta_saida)
        txts = sorted(glob.glob(os.path.join(pasta, "*.txt")), key=os.path.getmtime, reverse=True)
        if not txts:
            erro(f"nenhum TXT em {pasta}; diga qual: tce relatorias ARQUIVO.txt")
            return 1
        caminho = txts[0]
    caminho = os.path.abspath(os.path.expanduser(caminho))
    pars = paragrafos_txt(caminho)
    if not pars:
        erro(f"não achei parágrafos [hh:mm:ss] em {caminho}")
        return 1
    avisar(f">> {os.path.basename(caminho)}")
    rel = pauta = None
    if not perfil_geral(a):
        rel = Relatorias(arquivo_filtros(a.dados))
        for texto in a.filtro or []:
            if rel.filtros.adicionar(texto, salvar=False) is None:
                avisar(f'>> Não entendi o filtro "{texto}" (ignorado).')
        pauta = Pauta(arquivo_pauta(a.dados)) if getattr(a, "com_pauta", False) else None
        rel.analisar(pars, (), pauta, silencioso=True)
        rel.encerrar(fim_estimado(pars))
        linhas = linhas_relatorias(rel)
        if not linhas:
            avisar(">> Não identifiquei processos relatados nesse texto.")
        for linha in linhas[2:]:
            avisar(linha)
        if pauta is None or not pauta.itens:
            pauta = Pauta(arquivo_pauta(a.dados))
    pal = preparar_palavras(a)
    if pal is not None:
        for texto in getattr(a, "palavra", None) or []:
            if pal.adicionar(texto, salvar=False)[0] is None:
                avisar(f'>> "{texto}" é curto demais para procurar (ignorado).')
        if pal.todas():
            pal.analisar(pars, silencioso=True)
            for linha in linhas_palavras(pal)[2:]:
                avisar(linha)
        elif perfil_geral(a):
            avisar('>> Nenhuma palavra salva. Exemplo: tce palavra "licitação"')
    ass = assuntos_de_pars(a, pars, fim_estimado(pars))
    titulo, link = titulo_do_txt(caminho)
    painel_pronto(a, titulo, link, caminho, pars, pauta, rel, pal, ass)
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
<title>Taqui</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%231a5fb4'/%3E%3Ctext x='16' y='23' font-size='20' font-family='sans-serif' font-weight='bold' text-anchor='middle' fill='white'%3ET%3C/text%3E%3C/svg%3E">
<style>
[hidden]{display:none!important}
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
#video iframe,#video video{position:absolute;inset:0;width:100%;height:100%;border:0;background:#000}
#video.compacto .caixa{aspect-ratio:auto;max-height:none}
#video.compacto .links{display:none}
.vAviso{padding:10px 14px;color:#e8ecf2;font-size:15px;line-height:1.35}
.vAviso .vTit{font-weight:600}.vAviso .fraco{color:#aab4c3;font-size:13px;margin:2px 0 8px}
.vBotao{display:inline-block;padding:9px 16px;border-radius:10px;border:0;background:#d92d20;color:#fff;
font-weight:600;font-size:15px;text-decoration:none;cursor:pointer}
.vLink{color:#bcd;font-size:13px}
#vSit{flex:1;color:#aab4c3;font-size:12px}
#vPip,#vOutro{background:#2b3442;color:#fff;border:0;border-radius:8px;padding:6px 10px;font-size:13px;cursor:pointer}
#video.flutuando .caixa{aspect-ratio:auto;height:1px;overflow:hidden}
body.tempoLink .par>time{cursor:pointer;text-decoration:underline dotted;text-underline-offset:3px}
#video .links{max-width:900px;margin:0 auto;display:flex;justify-content:flex-end;align-items:center;gap:8px;padding:2px 8px}
#video .links a{color:#bcd;font-size:12px}
main{max-width:900px;margin:0 auto;padding:12px 16px 120px}
body.comPrevia main{padding-bottom:0}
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
.procIni{margin:16px 0 2px;padding:8px 10px;border-radius:10px;background:var(--cartao);border:1px solid var(--linha);
border-left:6px solid var(--marca);font-size:14px;line-height:1.45}
.procIni .t1{font-weight:800;font-size:15.5px}.procIni b{font-variant-numeric:tabular-nums}
.procIni .t3{color:var(--suave);font-size:13px}
.assIni{margin:18px 0 4px;padding:6px 10px;border-left:4px solid var(--marca);background:var(--cartao);
border-radius:0 8px 8px 0;font-size:14px;color:var(--suave)}.assIni b{color:var(--texto)}
.procFim{margin:2px 0 16px;padding:6px 10px;border-radius:10px;font-size:13px;color:var(--suave);
border:1px dashed var(--linha);border-left:6px solid var(--marca)}
.par.emproc{border-left:6px solid var(--marca);padding-left:8px}
.tom-ruim{border-left-color:var(--vivo)!important}.tom-bom{border-left-color:var(--ok)!important}
.tom-ressalva{border-left-color:var(--alerta-borda)!important}
mark.pal{background:none;color:inherit;border-bottom:3px solid var(--marca);border-radius:0;font-weight:600}
.filtro.pal{border-left-color:var(--alerta-borda)}
.filtro .ult{font-size:12.5px;color:var(--suave);font-style:italic;margin-top:4px;line-height:1.35}
#vazio{color:var(--suave);text-align:center;padding:48px 8px;font-size:16px;line-height:1.6}
#previa{max-width:900px;margin:0 auto;padding:4px 16px 120px;color:var(--suave)}
#etapa{font-size:13px;padding:8px 0 4px;display:flex;gap:8px;align-items:center}
#etapa:not(:empty)::before{content:"";flex:none;width:10px;height:10px;border-radius:50%;
  border:2px solid var(--suave);border-top-color:transparent;animation:gira 1s linear infinite}
@keyframes gira{to{transform:rotate(360deg)}}
.pv{display:flex;gap:10px;padding:5px 0;font-size:var(--tam);line-height:1.5;font-style:italic;opacity:.8}
.pv time{flex:none;font:12px/1.9 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-style:normal}
.pv p{margin:0;overflow-wrap:anywhere}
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
#btFiltros .n{font-size:12px;background:var(--vivo);color:#fff;border-radius:999px;padding:0 6px;min-width:18px}
.folha h3{font-size:16px;margin:16px 0 4px;display:flex;align-items:center;gap:8px}
.linhaFiltro{display:flex;gap:8px;margin:6px 0 4px}
.linhaFiltro input{flex:1;min-width:0;font-size:16px;padding:9px 10px;border-radius:10px;border:1px solid var(--linha);
background:var(--fundo);color:var(--texto)}
.linhaFiltro button{flex:none;border:1px solid var(--marca);background:var(--marca);color:#fff;border-radius:10px;
padding:9px 12px;font-size:15px}
.exemplos{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0 8px}
.exemplos button{font-size:12.5px;border:1px dashed var(--linha);background:none;color:var(--suave);border-radius:999px;
padding:4px 10px}
.filtro{border:1px solid var(--linha);border-left:4px solid var(--marca);border-radius:12px;padding:8px 10px;margin:8px 0}
.filtro .cab{display:flex;gap:8px;align-items:flex-start}
.filtro .txt{font-weight:700;flex:1;font-size:15px}
.filtro .int{font-size:12.5px;color:var(--suave);margin-top:2px}
.filtro .x{border:0;background:none;color:var(--suave);font-size:20px;line-height:1;padding:0 4px}
.chip.ruim{background:var(--vivo);border-color:var(--vivo);color:#fff}
.chip.bom{background:var(--ok);border-color:var(--ok);color:#fff}
.chip.ressalva{background:var(--alerta-borda);border-color:var(--alerta-borda);color:#000}
.chip.n2{border-style:dashed}
.chip.agora{background:var(--marca);border-color:var(--marca);color:#fff}
#agora{margin:6px 0 0;padding:6px 10px;border-radius:10px;border:1px solid var(--marca);background:var(--cartao);
display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 8px;cursor:pointer}
#agora[hidden]{display:none}
#agora .rot{font-size:11px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--marca)}
#agora .num{font-weight:800;font-size:16px;font-variant-numeric:tabular-nums}
#agora .desc{flex-basis:100%;font-size:12.5px;color:var(--suave);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#agora.pauta{border-width:2px;background:var(--alerta);border-color:var(--alerta-borda)}
.resumoPauta{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 2px}
.item.agora{border-color:var(--marca);box-shadow:0 0 0 1px var(--marca)}
.item .tre{font-size:12.5px;color:var(--suave);font-style:italic;margin-top:4px;line-height:1.35}
.toast{position:fixed;left:50%;transform:translateX(-50%);bottom:130px;background:#000c;color:#fff;
padding:8px 14px;border-radius:8px;font-size:14px;z-index:30}
</style>
</head>
<body>
<header id="cab">
  <div class="linha1"><span id="selo" class="selo">…</span><h1 id="titulo">Taqui</h1></div>
  <div id="situacao">Conectando…</div>
  <div id="agora" hidden role="status" title="Toque para ver o começo no texto"><span class="rot" id="agRot">Em julgamento agora</span>
    <span class="num" id="agNum"></span><span class="chip" id="agRes" hidden></span><div class="desc" id="agDesc"></div></div>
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
  <div class="links"><span id="vSit"></span><button id="vPip" hidden>⧉ janela flutuante</button><button id="vOutro" hidden>ver pelo Taqui</button><a id="abrirYT" href="#" target="_blank" rel="noopener">abrir no app do YouTube</a></div></div>
<main id="lista"><div id="vazio">O texto aparece aqui assim que o primeiro trecho for transcrito
(cerca de 30 segundos depois do começo da fala).<br><br>Toque em <b>Filtros</b> para escolher palavras
(um nome, um número, um assunto): aviso quando alguém falar.<span id="vazioPauta"><br>Em <b>Pauta</b>, cole os
processos da sessão: aviso quando cada um for citado.</span></div></main>
<section id="previa" hidden><div id="etapa"></div><div id="pvLinhas"></div></section>
<button id="novos">↓ texto novo</button>
<nav><div class="dentro">
  <input id="busca" type="search" placeholder="Buscar" autocomplete="off" aria-label="Buscar no texto">
  <button id="btPauta" aria-label="Pauta da sessão">Pauta <span class="n" id="nPauta" hidden></span></button>
  <button id="btFiltros" aria-label="Palavras, filtros e processos relatados">Filtros <span class="n" id="nFiltros" hidden></span></button>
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
<section class="folha" id="folhaFiltros" aria-label="Palavras, filtros e processos relatados">
  <h2>Filtros<button class="x" data-fecha>×</button></h2>
  <div id="secaoPalavras">
  <h3>Palavras <span class="chip" id="palQtd"></span></h3>
  <p class="nota">Um nome, um número ou um assunto. Quando alguém falar, aparece um aviso aqui em cima (e
  notificação, se ligada). Vale sem acento, no plural e com número falado por extenso; nome um pouco
  diferente aparece como <i>parecido</i>. <b>licit*</b> = tudo que começa com “licit”.</p>
  <div class="linhaFiltro"><input id="palavraTexto" type="text" enterkeyhint="done" autocomplete="off"
    placeholder="Ex.: licitação, Fulano de Tal, 1234/2025"><button id="palavraAdd">Adicionar</button></div>
  <div class="exemplos" id="palExemplos"></div>
  <div id="palavrasLista"></div>
  </div>
  <div id="secaoAssuntos" hidden>
  <h3>Assuntos <span class="chip" id="assQtd"></span></h3>
  <p class="nota">Separação automática e aproximada: trechos em que se falou da mesma coisa, com as palavras que
  mais aparecem neles. Toque no horário para ir até o trecho; confira no vídeo/áudio.</p>
  <div id="assLista"></div>
  </div>
  <div id="secaoTCE">
  <h3>Filtros de processo (TCE)</h3>
  <p class="nota">Escreva do seu jeito o que procura. Quando um processo relatado se encaixar, aparece um aviso
  aqui em cima (e notificação, se ligada). Vale para esta live e para as próximas.</p>
  <div class="linhaFiltro"><input id="filtroTexto" type="text" enterkeyhint="done" autocomplete="off"
    placeholder="Ex.: contas de governo desaprovadas"><button id="filtroAdd">Adicionar</button></div>
  <div class="exemplos" id="exemplos"></div>
  <div id="filtrosLista"></div>
  <h3>Processos relatados <span class="chip" id="relQtd"></span></h3>
  <p class="nota">Identificação automática pelo áudio: número, tipo, município e o voto do relator
  (o parecer do Ministério Público/unidade técnica aparece como indício). Confira no vídeo.</p>
  <div id="relLista"></div>
  </div>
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
let pauta = null, ultimoAlerta = -1, alertaAtual = null, audio = null, rel = null, relV = -1;
let assuntos = [], assChave = "";
let palavras = null, palV = -1, palRx = null, palChave = "", tem = {pauta: true, filtros: true, palavras: true};
const lista = $("#lista"), vazio = $("#vazio");

function semAcento(s){return (s || "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase()}
function toast(t){const d = document.createElement("div"); d.className = "toast"; d.textContent = t;
  document.body.appendChild(d); setTimeout(() => d.remove(), 2200)}
function noFim(){return innerHeight + scrollY >= document.documentElement.scrollHeight - 80}
function ajustaCab(){document.documentElement.style.setProperty("--alt-cab", $("#cab").offsetHeight + "px")}
function el(tag, cls, txt){const e = document.createElement(tag); if(cls) e.className = cls; if(txt != null) e.textContent = txt; return e}
const FORCA = {forte: "certeza alta", provavel: "provável", talvez: "talvez"};

// sem acento letra a letra: as posições batem com as do texto original
function baseLetra(s){return s.split("").map(c => (c.normalize("NFD")[0] || c).toLowerCase()).join("")}
function rxPalavra(texto){   // o mesmo jeito de procurar do motor (sem acento, plural, "de" no meio)
  const toks = semAcento(texto).replace(/(\d)\.(?=\d{3})/g, "$1").split(/[^a-z0-9*\/]+/).filter(t => t.replace(/[*\/]/g, ""));
  const esc = t => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const partes = toks.filter(t => !/^(processo|processos|proc|numero|n|no|nr)$/.test(t) || !toks.some(x => /\d/.test(x))).map(t => {
    if(t.endsWith("*")) return esc(t.replace(/\*+$/, "")) + "[\\p{L}\\d]*";
    if(/^\d+(\/\d+)?$/.test(t)){const [n, a] = t.split("/");
      return n.split("").join("\\.?") + (a ? "(?:\\s*(?:\\/|barra|de)\\s*(?:(?:19|20)?" + a.slice(-2) + "))?" : "")}
    if(/^[a-z]{3,}$/.test(t)){
      if(t.endsWith("ao")) return esc(t.slice(0, -2)) + "(?:ao|oes|aos|aes)";
      if(t.endsWith("l")) return esc(t.slice(0, -1)) + "(?:l|is)";
      if(t.endsWith("m")) return esc(t.slice(0, -1)) + "(?:m|ns)";
      return esc(t) + "(?:s|es)?";
    }
    return esc(t);
  });
  if(!partes.length) return "";
  return "(?<![\\p{L}\\d])" + partes.join("[\\s,.;:!?\"'()\\-]+(?:(?:de|da|do|das|dos|e|numero|n[ºo]?)[\\s.]+)?") + "(?![\\p{L}\\d])";
}
function montaPalRx(){
  const textos = palavras ? palavras.lista.map(p => p.texto) : [], chave = textos.join("\n");
  if(chave === palChave) return false;
  palChave = chave;
  const fontes = textos.map(rxPalavra).filter(Boolean);
  try{palRx = fontes.length ? new RegExp(fontes.join("|"), "gu") : null}catch(e){palRx = null}
  return true;
}
function realcar(alvo, texto){
  alvo.textContent = "";
  const base = baseLetra(texto), faixas = [];
  if(termo){const t = baseLetra(termo); let i = 0, j;
    while(t && (j = base.indexOf(t, i)) >= 0){faixas.push([j, j + t.length, ""]); i = j + t.length}}
  if(palRx){palRx.lastIndex = 0; let m;
    while((m = palRx.exec(base))){if(!m[0]){palRx.lastIndex++; continue}
      faixas.push([m.index, m.index + m[0].length, "pal"])}}
  if(!faixas.length){alvo.textContent = texto; return}
  faixas.sort((a, b) => a[0] - b[0]); let i = 0;
  for(const [a, b, cls] of faixas){
    if(a < i) continue;
    alvo.append(texto.slice(i, a)); alvo.append(el("mark", cls, texto.slice(a, b))); i = b;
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
  marcaCitados(); marcaProcessos(); marcaAssuntos();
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
// faixa de cada processo relatado no texto: início, fim, duração e a decisão
function marcaProcessos(){
  lista.querySelectorAll(".procIni,.procFim").forEach(d => d.remove());
  lista.querySelectorAll(".par.emproc").forEach(d => d.classList.remove("emproc", "tom-ruim", "tom-bom", "tom-ressalva", "tom-neutro"));
  if(!rel || termo || !rel.itens.length) return;
  const ps = [...lista.querySelectorAll(".par:not(.aviso)")];
  rel.itens.forEach((it, k) => {
    if(!it.falado || (it.fim != null && it.fim - it.t < 15)) return;
    const dentro = ps.filter(d => {const t = parseFloat(d.dataset.t); return t >= it.t - 0.5 && (it.fim == null || t < it.fim - 0.5)});
    if(!dentro.length) return;
    const tom = "tom-" + (it.situacao === "julgado" ? it.tom : "neutro");
    dentro.forEach(d => d.classList.add("emproc", tom));
    const ini = el("div", "procIni " + tom);
    ini.append(el("div", "t1", "#" + (k + 1) + " · Processo " + it.rotulo));
    const t2 = el("div"); t2.append("início ", el("b", "", it.h), " → ",
      it.fim != null ? el("b", "", it.fim_h) : el("b", "", "em andamento"), it.fim != null ? " (" + it.dur + ")" : "");
    ini.append(t2);
    const res = it.resultado ? it.resultado + (it.fonte ? " (" + (it.peso < 2 ? "indício: " : "") + it.fonte + ")" : "")
      : (it.atual ? "em julgamento" : "sem voto identificado");
    ini.append(el("div", "", "Decisão: " + res + (it.multa ? " · multa" + (it.multa_valor ? " " + it.multa_valor : "") : "")));
    const desc = [it.natureza, it.municipio, it.exercicio ? "exercício " + it.exercicio : ""].filter(Boolean).join(" · ");
    if(desc) ini.append(el("div", "t3", desc));
    dentro[0].before(ini);
    if(it.fim != null){
      const fim = el("div", "procFim " + tom, "■ fim do #" + (k + 1) + " · Processo " + it.rotulo + " às " + it.fim_h + " (" + it.dur + ")"
        + (it.resultado ? " · " + it.resultado : ""));
      dentro[dentro.length - 1].after(fim);
    }
  });
}
function marcaAssuntos(){
  lista.querySelectorAll(".assIni").forEach(d => d.remove());
  if(!assuntos.length || termo) return;
  const ps = [...lista.querySelectorAll(".par:not(.aviso)")];
  assuntos.forEach(a => {
    const d = ps.find(x => parseFloat(x.dataset.t) >= a.t - 0.5);
    if(!d) return;
    const m = el("div", "assIni");
    m.append("Assunto A" + a.n + " · ", el("b", "", a.h), " → ", el("b", "", a.fim_h),
      " · " + (a.chaves.length ? a.chaves.join(", ") : "sem palavras marcantes"));
    (d.previousElementSibling && d.previousElementSibling.classList.contains("procIni") ? d.previousElementSibling : d).before(m);
  });
}
function desenhaAssuntos(){
  $("#secaoAssuntos").hidden = !assuntos.length;
  $("#assQtd").textContent = assuntos.length + "";
  const caixa = $("#assLista"); caixa.textContent = "";
  for(const a of assuntos){
    const c = el("div", "filtro"), cab = el("div", "cab");
    cab.append(el("div", "txt", "A" + a.n + " · " + (a.chaves.length ? a.chaves.join(", ") : "sem palavras marcantes")));
    c.append(cab);
    const m = el("div", "mencoes");
    m.append(botaoTempo(a.h + " → " + a.fim_h, a.t, "forte"), el("span", "nota", " " + a.dur_txt));
    c.append(m, el("div", "ult", "Começa com: “" + a.trecho + "”"));
    caixa.append(c);
  }
}
function marcaCitados(){
  document.querySelectorAll(".par.citado").forEach(d => d.classList.remove("citado"));
  if(alertaAtual && !alertaAtual.tipo && !(pauta && pauta.itens.some(it => it.rotulo === alertaAtual.rotulo))){
    $("#alerta").style.display = "none"; alertaAtual = null; ajustaCab();   // pauta trocada/apagada
  }
  if(!pauta) return;
  for(const it of pauta.itens) for(const m of it.mencoes || []){
    if(m.forca === "talvez") continue;
    const d = paragrafoEm(m.t); if(d) d.classList.add("citado");
  }
}

let modoSessao = "aovivo";
function mostraSituacao(s){
  const selo = $("#selo"), sit = $("#situacao");
  modoSessao = s.modo || "aovivo";
  document.body.classList.toggle("tempoLink", !!info.video && modoSessao !== "aovivo");
  if(s.fim || s.pronto){selo.className = "selo ok"; selo.textContent = "concluído"}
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
  if(s.fim || s.pronto) partes.push("TXT salvo (⋯ &gt; Baixar o TXT)");
  if(s.pronto && !s.fim && rel && rel.itens.length) partes.push("<b>" + rel.itens.length + "</b> processos relatados (botão Filtros)");
  if(palavras){const n = palavras.lista.reduce((t, p) => t + p.exatas, 0); if(n) partes.push("palavras: <b>" + n + "</b> vez(es)")}
  sit.textContent = "";
  if(partes.length) sit.innerHTML = partes.join(" · ");
  else sit.textContent = (s.previa && s.previa.length) ? "Transcrevendo o primeiro trecho (o texto em cinza ainda pode mudar)…"
    : (s.etapa && !s.fim && !s.pronto) ? s.etapa.replace(/…$/, "") + "…" : "Esperando o primeiro trecho…";
  for(const t of [s.aviso_conexao, s.aviso]) if(t){const a = el("div", "", t); a.style.color = "var(--atencao)"; sit.append(a)}
  mostraPrevia(s);
  ajustaCab();
}
// vídeo gravado: o que está acontecendo agora e o texto que o whisper vai soltando
// (cinza, em itálico) antes de o trecho inteiro terminar
let previaChave = "";
function mostraPrevia(s){
  const linhas = (s.fim || s.pronto) ? [] : (s.previa || []), etapa = (s.fim || s.pronto) ? "" : (s.etapa || "");
  const chave = etapa + "|" + linhas.length + "|" + (linhas.length ? linhas[linhas.length - 1].t : "");
  if(chave === previaChave) return;
  previaChave = chave;
  const estavaNoFim = noFim();
  $("#etapa").textContent = etapa;
  const caixa = $("#pvLinhas"); caixa.textContent = "";
  const f = document.createDocumentFragment();
  for(const l of linhas){const d = el("div", "pv"); d.append(el("time", "", l.h), el("p", "", l.tx)); f.append(d)}
  caixa.append(f);
  $("#previa").hidden = !etapa && !linhas.length;
  document.body.classList.toggle("comPrevia", !$("#previa").hidden);
  vazio.hidden = !pars.length && (!!etapa || linhas.length > 0);
  if(seguir && estavaNoFim && !termo && linhas.length) scrollTo({top: document.documentElement.scrollHeight});
}
// ---- vídeo ----
// O canal do TCE-MA não deixa o player do YouTube tocar fora do site. Então: se o canal
// deixa, o player do YouTube; senão, na live, o vídeo pelo próprio Taqui (/video.mp4, um
// caminho separado da captura do áudio); e sempre o botão de abrir no app do YouTube.
let ytPlayer = null, ytErro = 0, apiYT = null, jeitoAtual = "", vigiaVideo = 0;
function linkYT(t){
  if(!info.video) return info.link || "";
  let u = "https://www.youtube.com/watch?v=" + encodeURIComponent(info.video);
  if(t != null && modoSessao !== "aovivo") u += "&t=" + Math.max(0, Math.floor(t)) + "s";
  return u;
}
function jeitoVideo(){
  if(info.video && info.embed === true && !ytErro) return "youtube";
  if(info.local && modoSessao === "aovivo") return "taqui";
  if(info.video && info.embed == null && !ytErro) return "youtube";
  return "link";
}
function configuraVideo(){
  const tem = !!(info.video || info.local);
  $("#btVideo").hidden = !tem;
  document.body.classList.toggle("tempoLink", !!info.video && modoSessao !== "aovivo");
  if(!tem){paraVideo(); $("#video").hidden = true; return}
  $("#abrirYT").href = linkYT();
  ligaVideo(guarda.get("video", "1") === "1", true);
}
function paraVideo(){
  clearInterval(vigiaVideo); vigiaVideo = 0;
  const v = $("#vTaqui"); if(v){try{v.pause(); v.removeAttribute("src"); v.load()}catch(e){}}
  if(document.pictureInPictureElement){try{document.exitPictureInPicture()}catch(e){}}
  $("#caixa").textContent = ""; $("#vSit").textContent = ""; $("#vPip").hidden = true; $("#vOutro").hidden = true;
  $("#video").classList.remove("flutuando"); ytPlayer = null; jeitoAtual = "";
}
$("#vOutro").onclick = () => tocaTaqui();
// janela flutuante (o "pop-up" do Android): o vídeo fica por cima e o texto fica livre
$("#vPip").onclick = async () => {
  const v = $("#vTaqui"); if(!v) return;
  try{
    if(document.pictureInPictureElement) await document.exitPictureInPicture();
    else{if(v.paused) await v.play(); await v.requestPictureInPicture()}
  }catch(e){toast("O navegador não deixou abrir a janela flutuante")}
};
function ligaVideo(ligar, refazer){
  $("#btVideo").setAttribute("aria-pressed", String(ligar)); $("#video").hidden = !ligar; guarda.set("video", ligar ? "1" : "0");
  const jeito = jeitoVideo();
  if(!ligar || refazer || jeito !== jeitoAtual) paraVideo();
  if(ligar && !$("#caixa").firstChild){
    jeitoAtual = jeito;
    if(jeito === "youtube") criaYoutube(); else if(jeito === "taqui") criaTaqui(); else criaLink();
  }
  setTimeout(ajustaCab, 50);
}
function cartaoVideo(titulo, fraco){
  $("#caixa").textContent = ""; $("#video").classList.add("compacto");
  const d = el("div", "vAviso"); d.append(el("div", "vTit", titulo));
  if(fraco) d.append(el("div", "fraco", fraco));
  $("#caixa").append(d); return d;
}
function botaoYT(classe, texto){
  const a = el("a", classe, texto); a.href = linkYT(); a.target = "_blank"; a.rel = "noopener"; return a;
}
function criaLink(){
  const d = cartaoVideo(info.embed === false || ytErro === 101 || ytErro === 150
      ? "O canal não deixa este vídeo tocar fora do YouTube." : "O vídeo não abriu aqui.",
    "A transcrição não é afetada." + (info.video && modoSessao !== "aovivo"
      ? " Toque no horário de um trecho para abrir o vídeo nesse ponto." : ""));
  if(info.video) d.append(botaoYT("vBotao", "▶ Abrir no YouTube"));
}
function criaTaqui(){
  const d = cartaoVideo(info.embed === false ? "O canal não deixa o player do YouTube tocar aqui, mas o Taqui mostra a live."
      : "Assista à live aqui, junto com o texto.",
    "Gasta internet como o YouTube (uns 300 MB por hora; melhor no Wi-Fi). Se a internet estiver fraca, feche o vídeo: a transcrição vem primeiro.");
  const b = el("button", "vBotao", "▶ Assistir a live aqui"); b.id = "vAssistir"; b.onclick = tocaTaqui;
  d.append(b);
  if(info.video) d.append(" ", botaoYT("vLink", "ou abrir no app do YouTube"));
}
function tocaTaqui(){
  paraVideo(); jeitoAtual = "taqui"; $("#video").classList.remove("compacto");
  const v = document.createElement("video");
  v.id = "vTaqui"; v.controls = true; v.playsInline = true; v.autoplay = true; v.preload = "auto";
  v.src = "/video.mp4?n=" + Date.now();
  $("#vSit").textContent = "ligando o vídeo da live (leva uns 20 segundos)...";
  v.addEventListener("playing", () => {$("#vSit").textContent = "vídeo pelo Taqui";
    $("#vPip").hidden = !(document.pictureInPictureEnabled && v.requestPictureInPicture)});
  v.addEventListener("enterpictureinpicture", () => {$("#video").classList.add("flutuando");
    $("#vSit").textContent = "o vídeo está na janela flutuante"; $("#vPip").textContent = "trazer de volta"; setTimeout(ajustaCab, 50)});
  v.addEventListener("leavepictureinpicture", () => {$("#video").classList.remove("flutuando");
    $("#vSit").textContent = "vídeo pelo Taqui"; $("#vPip").textContent = "⧉ janela flutuante"; setTimeout(ajustaCab, 50)});
  v.addEventListener("error", () => falhaTaqui());
  v.addEventListener("ended", () => falhaTaqui("A live parou de chegar."));
  $("#caixa").append(v);
  v.play().catch(() => {});
  let ultimo = -1, parado = 0;
  vigiaVideo = setInterval(() => {      // travou por muito tempo: liga de novo
    if(!$("#vTaqui")){clearInterval(vigiaVideo); return}
    if(v.paused){parado = 0; return}
    if(v.currentTime !== ultimo){ultimo = v.currentTime; parado = 0; return}
    parado += 5;
    if(parado >= 60) falhaTaqui("O vídeo travou; toque de novo em Assistir.");
  }, 5000);
  setTimeout(ajustaCab, 50);
}
function falhaTaqui(msg){
  if(!$("#vTaqui")) return;
  paraVideo(); jeitoAtual = "taqui"; criaTaqui();
  toast(msg || "O vídeo não carregou agora; toque de novo em Assistir");
}
function carregaApiYT(){
  if(window.YT && window.YT.Player) return Promise.resolve(window.YT);
  if(apiYT) return apiYT;
  apiYT = new Promise((ok, falha) => {
    const antes = window.onYouTubeIframeAPIReady;
    window.onYouTubeIframeAPIReady = () => {try{if(antes) antes()}catch(e){} ok(window.YT)};
    const sc = document.createElement("script"); sc.src = "https://www.youtube.com/iframe_api"; sc.async = true;
    sc.onerror = () => falha(new Error("sem a API do YouTube")); document.head.append(sc);
    setTimeout(() => falha(new Error("a API do YouTube demorou")), 15000);
  });
  apiYT.catch(() => {apiYT = null});
  return apiYT;
}
function criaYoutube(){
  $("#video").classList.remove("compacto");
  $("#vOutro").hidden = !(info.local && modoSessao === "aovivo");   // o player do YouTube ou o do Taqui
  const alvo = el("div"); alvo.id = "ytAlvo"; $("#caixa").append(alvo);
  const simples = () => {      // sem a API do YouTube (rede barrou): o player comum
    const a = document.getElementById("ytAlvo"); if(!a) return;
    const f = document.createElement("iframe");
    f.src = "https://www.youtube.com/embed/" + encodeURIComponent(info.video) + "?playsinline=1&rel=0";
    f.allow = "autoplay; encrypted-media; picture-in-picture; fullscreen"; f.allowFullscreen = true;
    f.referrerPolicy = "strict-origin-when-cross-origin"; f.title = "Vídeo do YouTube";
    a.replaceWith(f);
  };
  carregaApiYT().then(YT => {
    if(!document.getElementById("ytAlvo")) return;
    ytPlayer = new YT.Player("ytAlvo", {videoId: info.video, playerVars: {playsinline: 1, rel: 0},
      events: {onError: e => {ytErro = (e && e.data) || 1; paraVideo(); ligaVideo(true)}}});
  }).catch(simples);
}
// vídeo gravado: tocar no horário de um trecho leva o vídeo para esse ponto
lista.addEventListener("click", e => {
  const tm = e.target.closest(".par > time");
  if(!tm || !info.video || modoSessao === "aovivo") return;
  const t = parseFloat(tm.parentElement.dataset.t);
  if(ytPlayer && ytPlayer.seekTo && jeitoAtual === "youtube" && !$("#video").hidden){
    try{ytPlayer.seekTo(t, true); ytPlayer.playVideo(); return}catch(x){}
  }
  window.open(linkYT(t), "_blank", "noopener");
});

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
  const conta = {julgado: 0, agora: 0, vista: 0, retirado: 0, aguardando: 0};
  const cards = [];
  for(const it of pauta.itens){
    const c = el("div", "item"), cab = el("div", "cab");
    cab.append(el("span", "num", "Proc. " + it.rotulo));
    const ms = (it.mencoes || []);
    const melhor = ms.reduce((a, m) => !a || ({talvez:1, provavel:2, forte:3}[m.forca] > {talvez:1, provavel:2, forte:3}[a.forca]) ? m : a, null);
    const r = relDaPauta(it), st = situacaoPauta(r, melhor);
    conta[st.grupo]++;
    if(r && r.atual) c.classList.add("agora");
    cab.append(el("span", "chip " + st.cls, st.txt));
    c.append(cab, el("div", "desc", it.curta || it.desc));
    if(it.relator) c.append(el("div", "rel", "Relator(a): " + it.relator));
    const m = el("div", "mencoes");
    if(r && r.falado){m.append(botaoTempo("relatado " + r.h, r.t, "forte"));
      if(r.res_h) m.append(botaoTempo("decisão " + r.res_h, r.res_t))}
    ms.forEach(x => {if(r && r.falado && Math.abs(x.t - r.t) < 60) return;
      const b = el("button", "chip " + x.forca, x.h + " · " + FORCA[x.forca]); b.onclick = () => {fechaFolhas(); irPara(x.t)}; m.append(b)});
    if(m.childNodes.length) c.append(m);
    cards.push(c);
  }
  const rs = el("div", "resumoPauta");
  [["agora", "em julgamento", "agora"], ["julgado", "julgado(s)", "forte"], ["vista", "com vista", ""],
   ["retirado", "retirado(s)", ""], ["aguardando", "aguardando", "n2"]].forEach(([k, txt, cls]) => {
    if(conta[k]) rs.append(el("span", "chip " + cls, conta[k] + " " + txt))});
  caixa.append(rs, ...cards);
}
function mesmoProc(it, r){return r.num === it.num && (!r.ano || !it.ano || r.ano === it.ano)}
function relDaPauta(it){   // o relato mais recente deste processo da pauta
  let achado = null;
  if(rel) for(const r of rel.itens) if(mesmoProc(it, r) && (r.falado || r.situacao === "retirado")) achado = r;
  return achado;
}
function situacaoPauta(r, melhor){
  if(r && r.atual && !fim) return {grupo: "agora", cls: "agora", txt: modoSessao === "aovivo" ? "em julgamento agora" : "sendo relatado"};
  if(r && r.situacao === "julgado") return {grupo: "julgado", cls: (r.tom || "") + (r.peso < 2 ? " n2" : ""), txt: r.resultado || "julgado"};
  if(r && r.situacao === "vista") return {grupo: "vista", cls: "provavel", txt: "pedido de vista"};
  if(r && r.situacao === "retirado") return {grupo: "retirado", cls: "", txt: "retirado de pauta"};
  if(r && r.situacao === "indicio") return {grupo: "julgado", cls: "n2", txt: (r.resultado || "?") + " (indício)"};
  if(r) return {grupo: "julgado", cls: "n2", txt: "relatado, voto não identificado"};
  if(melhor) return {grupo: "aguardando", cls: melhor.forca, txt: "citado" + (melhor.forca === "talvez" ? "?" : "") + ", aguardando"};
  return {grupo: "aguardando", cls: "", txt: "aguardando"};
}
function mostraAgora(){
  const box = $("#agora"), r = rel && rel.itens.find(x => x.atual && x.falado);
  if(!r || fim){box.hidden = true; return}
  const naPauta = !!(pauta && pauta.itens.some(it => mesmoProc(it, r)));
  box.hidden = false; box.classList.toggle("pauta", naPauta);
  $("#agRot").textContent = (modoSessao === "aovivo" ? "Em julgamento agora" : "Processo sendo relatado") + (naPauta ? " · da sua pauta" : "");
  $("#agNum").textContent = "Proc. " + r.rotulo;
  const res = r.situacao !== "em andamento" && r.resultado ? r.resultado + (r.peso < 2 ? " (indício)" : "") : "";
  $("#agRes").hidden = !res; $("#agRes").textContent = res;
  $("#agRes").className = "chip " + (r.situacao === "julgado" ? r.tom : "") + (r.peso < 2 ? " n2" : "");
  $("#agDesc").textContent = [r.natureza, r.municipio, "desde " + r.h].filter(Boolean).join(" · ");
  box.onclick = () => irPara(r.t);
}
const EXEMPLOS = ["contas de governo desaprovadas", "contas de gestão da câmara regulares ou irregulares",
  "representações procedentes com multa", "recursos não providos", "pedidos de vista"];
function botaoTempo(rotulo, t, cls){const b = el("button", "chip " + (cls || ""), rotulo);
  b.onclick = () => {fechaFolhas(); irPara(t)}; return b}
function desenhaFiltros(){
  const fs = rel ? rel.filtros : [], itens = rel ? rel.itens : [];
  const achados = new Set(); fs.forEach(f => f.achados.forEach(x => {if(x.nivel === 3) achados.add(x.id)}));
  contaFiltros(achados.size);
  const ex = $("#exemplos"); ex.textContent = "";
  if(!fs.length) EXEMPLOS.forEach(t => {const b = el("button", "", t); b.onclick = () => {$("#filtroTexto").value = t; $("#filtroTexto").focus()}; ex.append(b)});
  const caixa = $("#filtrosLista"); caixa.textContent = "";
  for(const f of fs){
    const c = el("div", "filtro"), cab = el("div", "cab");
    cab.append(el("div", "txt", "“" + f.texto + "”"));
    const x = el("button", "x", "×"); x.setAttribute("aria-label", "Apagar filtro"); x.onclick = () => apagaFiltro(f.id, f.texto);
    cab.append(x); c.append(cab, el("div", "int", "Entendi: " + f.desc));
    const m = el("div", "mencoes");
    if(!f.achados.length) m.append(el("span", "nota", "nenhum processo ainda"));
    f.achados.forEach(a => m.append(botaoTempo(a.rotulo + (a.nivel === 3 ? " · " + a.resultado : a.nivel === 2 ? " · indício" : " · em julgamento"),
      a.t, a.nivel === 3 ? "forte" : "n2")));
    c.append(m); caixa.append(c);
  }
  $("#relQtd").textContent = itens.length ? itens.length + "" : "nenhum ainda";
  const lst = $("#relLista"); lst.textContent = "";
  itens.forEach((it, k) => it.k = k + 1);
  for(const it of itens.slice().reverse()){
    const c = el("div", "item" + (it.atual ? " agora" : "")), cab = el("div", "cab");
    cab.append(el("span", "num", "#" + it.k + " · Proc. " + it.rotulo));
    const res = it.situacao === "em andamento" ? (it.atual ? "em julgamento" : "sem voto identificado") : it.resultado;
    cab.append(el("span", "chip " + (it.situacao === "julgado" ? it.tom : "") + (it.peso < 2 && it.resultado ? " n2" : ""), res || "?"));
    c.append(cab);
    const desc = [it.natureza, it.ente && it.ente !== "Prefeitura/Município" ? it.ente : "", it.municipio,
      it.exercicio ? "exercício " + it.exercicio : ""].filter(Boolean).join(" · ");
    if(desc) c.append(el("div", "desc", desc));
    const info = [it.fonte && it.resultado ? (it.peso < 2 ? "indício: " : "") + it.fonte : "",
      it.multa ? "multa" + (it.multa_valor ? " " + it.multa_valor : "") : "", it.debito ? "débito" : "",
      it.votacao, it.proclamado && it.situacao === "julgado" ? "aprovado pelo plenário" : ""].filter(Boolean).join(" · ");
    if(info) c.append(el("div", "rel", info));
    if(it.trecho) c.append(el("div", "tre", "“" + it.trecho + "”"));
    if(it.falado) c.append(el("div", "rel", it.fim != null && it.fim - it.t >= 15 ? "início " + it.h + " → fim " + it.fim_h + " (" + it.dur + ")"
      : it.fim == null ? "início " + it.h + " → em andamento" : "só citado às " + it.h));
    const m = el("div", "mencoes"); m.append(botaoTempo("início " + it.h, it.t));
    if(it.res_h) m.append(botaoTempo("decisão " + it.res_h, it.res_t));
    if(it.fim != null && it.fim - it.t >= 15) m.append(botaoTempo("fim " + it.fim_h, Math.max(it.t, it.fim - 1)));
    c.append(m);
    lst.append(c);
  }
}
let nProcAchados = 0;
function contaFiltros(nProc){
  if(nProc != null) nProcAchados = nProc;
  const n = nProcAchados + (palavras ? palavras.lista.filter(p => p.exatas).length : 0);
  $("#nFiltros").hidden = !n; $("#nFiltros").textContent = n;
}
const EXEMPLOS_PAL = ["licitação", "multa", "Fulano de Tal", "1234/2025", "licit*"];
function desenhaPalavras(){
  const lst = palavras ? palavras.lista : [];
  contaFiltros();
  $("#palQtd").textContent = lst.length ? lst.length + "" : "nenhuma";
  const ex = $("#palExemplos"); ex.textContent = "";
  if(!lst.length) EXEMPLOS_PAL.forEach(t => {const b = el("button", "", t); b.onclick = () => {$("#palavraTexto").value = t; $("#palavraTexto").focus()}; ex.append(b)});
  const caixa = $("#palavrasLista"); caixa.textContent = "";
  for(const p of lst){
    const c = el("div", "filtro pal"), cab = el("div", "cab");
    cab.append(el("div", "txt", "“" + p.texto + "”"));
    const x = el("button", "x", "×"); x.setAttribute("aria-label", "Apagar palavra"); x.onclick = () => apagaPalavra(p.id, p.texto);
    cab.append(x); c.append(cab);
    const parecidas = p.n - p.exatas;
    c.append(el("div", "int", p.n ? p.exatas + " vez(es)" + (parecidas ? " + " + parecidas + " parecida(s)" : "") : "ainda não falada"));
    const ocs = p.ocorrencias || [];
    if(ocs.length){
      const m = el("div", "mencoes");
      ocs.slice(-40).forEach(o => {const b = botaoTempo(o.h + (o.exato ? "" : " · parecido"), o.t, o.exato ? "forte" : "talvez");
        if(!o.exato) b.title = "ouvido: " + o.achado; m.append(b)});
      if(ocs.length > 40) m.prepend(el("span", "nota", "(+" + (ocs.length - 40) + " antes) "));
      c.append(m, el("div", "ult", "Última: “" + ocs[ocs.length - 1].trecho + "”"));
    }
    caixa.append(c);
  }
}
async function enviaPalavra(){
  const t = $("#palavraTexto").value.trim(); if(!t){toast("Escreva a palavra"); return}
  try{
    const r = await fetch("/palavra", {method: "POST", headers: {"X-TCE": "1", "Content-Type": "text/plain;charset=utf-8"}, body: t});
    const j = await r.json();
    if(!r.ok || !j.ok){toast(j.erro || "Não deu para salvar"); return}
    $("#palavraTexto").value = ""; palV = -2; versao = -2;
    toast("Aviso quando falarem “" + j.texto + "”" + (j.achados ? " (já falada " + j.achados + " vez(es))" : ""));
  }catch(e){toast("O Taqui não respondeu")}
}
async function apagaPalavra(id, texto){
  if(!confirm("Apagar a palavra “" + texto + "”?")) return;
  try{await fetch("/palavra/apagar?id=" + encodeURIComponent(id), {method: "POST", headers: {"X-TCE": "1"}});
    palV = -2; versao = -2; toast("Palavra apagada")}catch(e){}
}
async function enviaFiltro(){
  const t = $("#filtroTexto").value.trim(); if(!t){toast("Escreva o filtro"); return}
  try{
    const r = await fetch("/filtro", {method: "POST", headers: {"X-TCE": "1", "Content-Type": "text/plain;charset=utf-8"}, body: t});
    const j = await r.json();
    if(!r.ok || !j.ok){toast(j.erro || "Não entendi o filtro"); return}
    $("#filtroTexto").value = ""; relV = -2; versao = -2;
    toast("Entendi: " + j.desc + (j.achados ? " (" + j.achados + " já relatado" + (j.achados > 1 ? "s" : "") + ")" : ""));
  }catch(e){toast("O Taqui não respondeu")}
}
async function apagaFiltro(id, texto){
  if(!confirm("Apagar o filtro “" + texto + "”?")) return;
  try{await fetch("/filtro/apagar?id=" + encodeURIComponent(id), {method: "POST", headers: {"X-TCE": "1"}});
    relV = -2; versao = -2; toast("Filtro apagado")}catch(e){}
}
let editando = false;
function mostraAlerta(a, chamar){
  alertaAtual = a;
  if(a.tipo === "palavra"){
    $("#alRotulo").textContent = a.exato ? "Falaram a palavra" : "Parecido com a palavra (confira)";
    $("#alPauta").textContent = "Filtros";
    $("#alNum").textContent = "“" + a.palavra + "”";
    $("#alDesc").textContent = a.trecho || "";
    $("#alMeta").textContent = "ouvido às " + a.h + (a.exato ? "" : " · escrito: “" + a.achado + "”");
  } else if(a.tipo === "filtro"){
    $("#alRotulo").textContent = (a.nivel === 3 ? "Filtro: " : a.nivel === 2 ? "Indício para o filtro: "
      : "Começou um processo do filtro: ") + "“" + a.filtro + "”";
    $("#alPauta").textContent = "Filtros";
  } else {
    $("#alRotulo").textContent = a.forca === "forte" ? (modoSessao === "aovivo" ? "Processo da pauta sendo relatado agora" : "Processo da pauta relatado nesta sessão")
      : a.forca === "provavel" ? "Acho que este processo está sendo relatado" : "Talvez este processo (pista fraca)";
    $("#alPauta").textContent = "Pauta";
  }
  if(a.tipo !== "palavra"){
    $("#alNum").textContent = "Processo " + a.rotulo;
    $("#alDesc").textContent = a.curta || a.desc || "";
    $("#alMeta").textContent = [a.relator ? "Relator(a): " + a.relator : "", "ouvido às " + a.h].filter(Boolean).join(" · ") +
      (a.trecho ? " — “" + a.trecho.slice(0, 90) + (a.trecho.length > 90 ? "…" : "") + "”" : "");
  }
  const box = $("#alerta"); box.style.display = "block"; box.classList.toggle("fraco", a.forca === "talvez");
  box.classList.remove("compacto"); clearTimeout(mostraAlerta.timer);
  // depois de 1 minuto o aviso encolhe (toque nele para abrir de novo) e devolve espaço ao texto
  mostraAlerta.timer = setTimeout(() => {box.classList.add("compacto"); ajustaCab()}, chamar ? 60000 : 8000);
  if(chamar){box.classList.remove("pisca"); void box.offsetWidth; box.classList.add("pisca"); chama()}
  ajustaCab();
}
function chama(){
  if(guarda.get("som", "1") !== "1") return;
  // o navegador só deixa vibrar depois que a pessoa tocou na página (senão reclama no console)
  try{if(navigator.vibrate && (!navigator.userActivation || navigator.userActivation.hasBeenActive))
    navigator.vibrate([350, 150, 350])}catch(e){}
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
  }catch(e){toast("O Taqui não respondeu")}
}

async function puxa(){
  while(!fim){
    try{
      const r = await fetch("/api?desde=" + pars.length + "&v=" + versao + "&rv=" + relV + "&pv=" + palV + "&esperar=1", {cache: "no-store"});
      if(!r.ok) throw new Error(r.status);
      const j = await r.json(); falhas = 0;
      if(j.id !== sessao || j.inicio !== pars.length){   // outra transcrição, ou o motor recomeçou
        const mudou = j.id !== sessao; sessao = j.id; pars = []; versao = -1; refazLista();
        if(mudou){info = j.info; $("#titulo").textContent = info.titulo || "Taqui"; ultimoAlerta = -1; relV = -1; palV = -1;
          document.title = (info.titulo || "Transcrição") + " · Taqui"; $("#caixa").textContent = "";
          modoSessao = (j.situacao && j.situacao.modo) || "aovivo"; configuraVideo()}
        if(j.inicio !== 0) continue;
      }
      versao = j.v;
      if(j.info && (j.info.embed !== info.embed || j.info.local !== info.local)){
        info = j.info; $("#btVideo").hidden = !(info.video || info.local); $("#abrirYT").href = linkYT();
        if(!$("#video").hidden && !$("#vTaqui") && jeitoVideo() !== jeitoAtual) ligaVideo(true, true);
      }
      const estavaNoFim = noFim();
      if(j.pars.length){
        if(!pars.length) lista.textContent = "";
        const f = document.createDocumentFragment();
        j.pars.forEach(p => {pars.push(p); f.append(desenha(p, true))}); lista.append(f);
        if(rel && !j.relatorias) marcaProcessos();
        if(seguir && estavaNoFim && !termo) scrollTo({top: document.documentElement.scrollHeight, behavior: "smooth"});
        else if(!termo) $("#novos").style.display = "block";
      }
      const pautaAntes = JSON.stringify(pauta);
      pauta = j.pauta; if(JSON.stringify(pauta) !== pautaAntes){desenhaPauta(); marcaCitados(); mostraAgora()}
      if(j.tem){tem = j.tem; $("#btPauta").hidden = !tem.pauta; vazio.querySelector("#vazioPauta").hidden = !tem.pauta;
        $("#secaoTCE").hidden = !tem.filtros; $("#secaoPalavras").hidden = !tem.palavras;
        $("#btFiltros").hidden = !tem.filtros && !tem.palavras}
      if(j.relatorias){rel = j.relatorias; relV = rel.v; desenhaFiltros(); marcaProcessos(); desenhaPauta(); mostraAgora()}
      if(j.palavras){palavras = j.palavras; palV = palavras.v; desenhaPalavras(); if(montaPalRx()) refazLista()}
      if(j.assuntos){const ch = JSON.stringify(j.assuntos);
        if(ch !== assChave){assChave = ch; assuntos = j.assuntos; desenhaAssuntos(); marcaAssuntos()}}
      trataAlertas(j.alertas || []);
      mostraSituacao(j.situacao); if(!fim && j.situacao.fim){fim = true; mostraAgora()} fim = !!j.situacao.fim;
    }catch(e){
      falhas++;
      if(falhas > 2){$("#selo").className = "selo"; $("#selo").textContent = "desligado";
        $("#situacao").textContent = "O Taqui não está respondendo (foi fechado?). O texto acima continua aqui."}
      await new Promise(ok => setTimeout(ok, Math.min(15000, 1500 * falhas)));
    }
  }
}

// ---- botões ----
function abreFolha(id){$("#fundo").style.display = "block"; $(id).style.display = "block"}
function fechaFolhas(){$("#fundo").style.display = "none"; document.querySelectorAll(".folha").forEach(f => f.style.display = "none")}
document.querySelectorAll("[data-fecha]").forEach(b => b.onclick = fechaFolhas); $("#fundo").onclick = fechaFolhas;
$("#btPauta").onclick = () => {desenhaPauta(); abreFolha("#folhaPauta")};
$("#btFiltros").onclick = () => {desenhaFiltros(); desenhaPalavras(); abreFolha("#folhaFiltros")};
$("#alPauta").onclick = () => (alertaAtual && alertaAtual.tipo ? $("#btFiltros") : $("#btPauta")).onclick();
$("#palavraAdd").onclick = enviaPalavra;
$("#palavraTexto").addEventListener("keydown", e => {if(e.key === "Enter"){e.preventDefault(); enviaPalavra()}});
$("#filtroAdd").onclick = enviaFiltro;
$("#filtroTexto").addEventListener("keydown", e => {if(e.key === "Enter"){e.preventDefault(); enviaFiltro()}});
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
$("#btVideo").onclick = () => ligaVideo($("#video").hidden, false);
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


class VideoAoVivo:
    """O vídeo da live tocando no próprio painel, sem o player do YouTube (o canal do TCE-MA
    não deixa o vídeo tocar fora do site). É um caminho SEPARADO da captura do áudio:
    outro yt-dlp (com o mesmo jeito e a mesma conta que a captura está usando) e um ffmpeg
    que só troca a embalagem para MP4 (não recodifica), os dois com prioridade baixa.
    Só liga quando a pessoa toca em "Assistir aqui"; se falhar, só o vídeo some: a
    transcrição não depende dele."""
    FORMATO = "93/92/91/94/95/b[height<=480]/w"     # 360p primeiro: leve para a rede e o celular

    def __init__(self, yt, url: str, ffmpeg: str = "ffmpeg", log: str = ""):
        self.yt, self.url, self.ffmpeg, self.log = yt, url, ffmpeg, log
        self.lock = threading.Lock()
        self.procs: list = []
        self.vezes = 0

    def abrir(self):
        """Liga yt-dlp | ffmpeg e devolve o processo do ffmpeg (stdout = MP4 fragmentado)."""
        self.fechar()
        # prioridade baixa: a transcrição vem primeiro (nice no Termux, Linux e Mac)
        nice = ["nice", "-n", "10"] if not WINDOWS and shutil.which("nice") else []
        try:
            log = open(self.log, "ab") if self.log else subprocess.DEVNULL
        except OSError:
            log = subprocess.DEVNULL
        try:
            y = subprocess.Popen(
                [*nice, self.yt.ytdlp, "--no-playlist", "--no-part", "--quiet", "--hls-use-mpegts",
                 "--retries", "5", "--fragment-retries", "5", *self.yt.args(),
                 "-f", self.FORMATO, "-o", "-", self.url],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log, **SESSAO_PROPRIA)
            f = subprocess.Popen(
                [*nice, self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
                 "-c", "copy", "-bsf:a", "aac_adtstoasc", "-flush_packets", "1", "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                 "pipe:1"],
                stdin=y.stdout, stdout=subprocess.PIPE, stderr=log, **SESSAO_PROPRIA)
            y.stdout.close()
        except Exception:  # noqa: BLE001
            self.fechar()
            return None
        finally:
            if log is not subprocess.DEVNULL:
                log.close()
        with self.lock:
            self.procs = [y, f]
            self.vezes += 1
        return f

    def fechar(self, f=None) -> None:
        """Desliga o vídeo (todo, ou só se ainda for o mesmo que `f` abriu)."""
        with self.lock:
            if f is not None and f not in self.procs:
                return
            procs, self.procs = self.procs, []
        for p in procs:
            try:
                if WINDOWS:
                    p.kill()
                else:
                    os.killpg(p.pid, signal.SIGKILL)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        for p in procs:
            try:
                p.wait(timeout=5)
            except Exception:
                pass

    def ligado(self) -> bool:
        with self.lock:
            return any(p.poll() is None for p in self.procs)


class Painel:
    """Página local (http://127.0.0.1:8765) que mostra a transcrição chegando, com o vídeo
    do YouTube junto, a pauta e os avisos de processo citado. Só aceita conexões do
    próprio aparelho."""

    def __init__(self, titulo: str, link: str = "", video: str = "", modo: str = "aovivo",
                 txt: str = "", porta: int = 8765, pauta: Pauta | None = None,
                 relatorias: Relatorias | None = None, palavras: Palavras | None = None):
        # embed: o canal deixa o vídeo tocar no painel (None = ainda não sei);
        # local: dá para ver a live pelo próprio Taqui (VideoAoVivo)
        self.info = {"titulo": titulo, "link": link, "video": video, "embed": None, "local": False}
        self.video_live: VideoAoVivo | None = None
        self.modo, self.txt, self.porta, self.pauta = modo, txt, porta, pauta
        self.relatorias, self.palavras = relatorias, palavras
        self.assuntos = []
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
        self.pars.extend(self._par(t, tx) for t, tx in paragrafos_txt(caminho, limite))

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

    def definir_assuntos(self, lista) -> None:
        with self.cond:
            self.assuntos = list(lista or [])
            self.versao += 1
            self.cond.notify_all()

    def atualizar(self, **kw) -> None:
        with self.cond:
            self.situacao.update(kw)
            self.versao += 1
            self.cond.notify_all()

    def definir_video_live(self, v: "VideoAoVivo | None") -> None:
        self.video_live = v
        with self.cond:
            self.info = {**self.info, "local": v is not None}
        self.atualizar()

    def _checar_embed(self) -> None:
        r = embed_youtube(self.info.get("video") or "")
        if r is not None:
            with self.cond:
                self.info = {**self.info, "embed": r}
            self.atualizar()

    def _mandar_video(self, pedido) -> None:
        """GET /video.mp4: a live em MP4, saindo do ffmpeg direto para o navegador."""
        v = self.video_live
        f = v.abrir() if v is not None else None
        if f is None:
            return pedido._json(503, {"ok": False, "erro": "não consegui ligar o vídeo"})
        try:
            pedido.send_response(200)
            pedido.send_header("Content-Type", "video/mp4")
            pedido.send_header("Cache-Control", "no-store")
            pedido.send_header("X-Content-Type-Options", "nosniff")
            pedido.end_headers()
            while True:
                b = f.stdout.read1(65536)     # manda o que chegou, sem esperar juntar
                if not b:
                    break
                pedido.wfile.write(b)
        except Exception:   # a pessoa fechou o vídeo ou a página
            pass
        finally:
            v.fechar(f)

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

    def _resposta(self, desde: int, versao: int, esperar: bool, rv: int = -1, pv: int = -1) -> dict:
        with self.cond:
            if esperar and versao == self.versao and not self.situacao.get("fim"):
                self.cond.wait(timeout=25)
            desde = max(0, min(desde, len(self.pars)))
            resp = {"id": self.id, "v": self.versao, "inicio": desde, "pars": self.pars[desde:],
                    "situacao": dict(self.situacao), "info": self.info, "alertas": list(self.alertas),
                    "pauta": ({"itens": self.pauta.resumo(), "salva_em": self.pauta.salva_em}
                              if self.pauta is not None else None),
                    "tem": {"pauta": self.pauta is not None, "filtros": self.relatorias is not None,
                            "palavras": self.palavras is not None}}
            if self.assuntos:
                resp["assuntos"] = self.assuntos
        pal = self.palavras
        if pal is not None and pv != pal.versao:    # idem para as palavras
            try:
                resp["palavras"] = pal.resumo()
            except Exception:  # noqa: BLE001
                pass
        rel = self.relatorias
        if rel is not None and rv != rel.versao:   # a lista de processos só vai quando muda
            try:
                resp["relatorias"] = rel.resumo()
            except Exception:  # noqa: BLE001
                pass
        return resp

    def receber_filtro(self, texto: str) -> dict:
        if self.relatorias is None:
            return {"ok": False, "erro": "filtros indisponíveis neste modo"}
        f, eventos = self.relatorias.adicionar_filtro(texto)
        if f is None:
            return {"ok": False, "erro": "não entendi o filtro; ex.: contas de governo desaprovadas"}
        avisar(f'>> Filtro novo pelo painel: "{f["texto"]}" -> {descrever_filtro(f)}')
        antigos = [ev for ev in eventos if ev["nivel"] >= 2]
        for ev in antigos:
            avisar(f"     já relatado: processo {ev['rotulo']} [{ev['h']}] {ev['desc']}")
        self.alertar(eventos, antigos=True)
        self.atualizar()
        return {"ok": True, "desc": descrever_filtro(f), "achados": len(antigos)}

    def receber_palavra(self, texto: str) -> dict:
        if self.palavras is None:
            return {"ok": False, "erro": "busca de palavras desligada"}
        p, eventos = self.palavras.adicionar(texto)
        if p is None:
            return {"ok": False, "erro": "curto demais: use 3 letras ou mais (ou um número)"}
        avisar(f'>> Palavra nova pelo painel: "{p["texto"]}"'
               + (f" (já falada {len(eventos)} vez(es) antes)" if eventos else ""))
        self.atualizar()
        return {"ok": True, "texto": p["texto"], "achados": len(self.palavras.achados.get(p["id"], []))}

    def apagar_palavra(self, chave: str) -> dict:
        if self.palavras is None:
            return {"ok": False, "erro": "busca de palavras desligada"}
        n = self.palavras.remover(chave or "tudo")
        ids = {p["id"] for p in self.palavras.todas()}
        with self.cond:
            self.alertas = [av for av in self.alertas if av.get("tipo") != "palavra" or av.get("palavra_id") in ids]
        self.atualizar()
        return {"ok": True, "n": n}

    def apagar_filtro(self, chave: str) -> dict:
        if self.relatorias is None:
            return {"ok": False, "erro": "filtros indisponíveis neste modo"}
        n = self.relatorias.remover_filtro(chave or "tudo")
        with self.cond:
            self.alertas = [av for av in self.alertas if av.get("tipo") != "filtro"
                            or any(f["id"] == av.get("filtro_id") for f in self.relatorias.filtros.todos())]
        self.atualizar()
        return {"ok": True, "n": n}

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
                if urllib.parse.urlsplit(self.path).path == "/video.mp4" and self._local():
                    rng = (self.headers.get("Range") or "bytes=0-").replace(" ", "")
                    if not rng.startswith("bytes=0-"):   # é ao vivo: não dá para pular
                        return self._enviar(416, b"", "text/plain")
                    return painel._mandar_video(self)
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
                        rv = int(q.get("rv", ["-1"])[0])
                        pv = int(q.get("pv", ["-1"])[0])
                    except ValueError:
                        desde, versao, rv, pv = 0, -1, -1, -1
                    return self._json(200, painel._resposta(desde, versao, "esperar" in q, rv, pv))
                if partes.path == "/favicon.ico":   # o ícone já vai na página; isto só evita o "não encontrado"
                    return self._enviar(204, b"", "image/x-icon")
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
                if partes.path == "/filtro":
                    r = painel.receber_filtro(corpo.decode("utf-8", "replace")[:300])
                    return self._json(200 if r.get("ok") else 400, r)
                if partes.path == "/filtro/apagar":
                    chave = urllib.parse.parse_qs(partes.query).get("id", ["tudo"])[0]
                    return self._json(200, painel.apagar_filtro(chave))
                if partes.path == "/palavra":
                    r = painel.receber_palavra(corpo.decode("utf-8", "replace")[:200])
                    return self._json(200 if r.get("ok") else 400, r)
                if partes.path == "/palavra/apagar":
                    chave = urllib.parse.parse_qs(partes.query).get("id", ["tudo"])[0]
                    return self._json(200, painel.apagar_palavra(chave))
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
        if self.info.get("video") and self.info.get("embed") is None:
            threading.Thread(target=self._checar_embed, daemon=True).start()
        return self.url

    def encerrar(self, espera: float = 3.0) -> None:
        """Avisa a página que acabou e dá tempo de ela receber o aviso."""
        self.atualizar(fim=True, gravando=False)
        if self.video_live is not None:
            self.video_live.fechar()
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


ATRASO_TROCA = float(os.environ.get("TCE_ATRASO_TROCA", "150"))   # s de atraso da live -> modelo menor


def aliviar_whisper(whisper: Whisper) -> bool:
    """O sistema matou o whisper de novo: usa metade dos núcleos (menos calor e menos chance de
    o Android ver o Taqui como 'programa pesado')."""
    if whisper.threads <= 1:
        return False
    whisper.threads = max(1, whisper.threads // 2)
    avisar(f"   (usando {whisper.threads} núcleo(s) a partir de agora, para aliviar o "
           f"{'celular' if TERMUX else 'computador'})")
    return True


def repetir_bloco(whisper: Whisper, erro_inicial: RuntimeError, fazer):
    """Vídeo gravado ou arquivo: um trecho falhou (normalmente o sistema matou o whisper).
    Espera, tenta de novo com menos núcleos e só desiste depois de mais duas rodadas."""
    e = erro_inicial
    esperas = [float(x) for x in os.environ.get("TCE_ESPERA_REPETIR", "15 45").split()]
    for espera in esperas:
        avisar(f"   (o whisper parou neste trecho: {str(e)[-200:]})")
        aliviar_whisper(whisper)
        avisar(f"   (tentando este trecho de novo em {espera:.0f} s...)")
        time.sleep(espera)
        try:
            return fazer()
        except RuntimeError as e2:
            if "Illegal instruction" in str(e2):
                raise
            e = e2
    dica = "\n   O que já foi transcrito está salvo. Para continuar de onde parou: tce continuar"
    if TERMUX:
        dica += "\n   Se o Android estiver fechando o Termux ou o whisper: tce celular"
    raise RuntimeError(f"{e}{dica}")


def transcrever(fonte, whisper: Whisper, escritor: Escritor, estado: Estado, *,
                sessao: str, inicio: float = 0.0, total: float | None = None,
                bloco: float = 300.0, prompt_base: str = "", ao_vivo: bool = False,
                captura: Captura | None = None, eventos: str | None = None,
                notif: bool = False, titulo_notif: str = "Taqui",
                mostrar_texto: bool = True, painel: Painel | None = None,
                pauta: Pauta | None = None, notif_pauta: bool = False,
                relatorias: Relatorias | None = None, palavras: Palavras | None = None,
                previa: bool = False) -> float:
    """Lê o áudio em blocos, corta no silêncio, transcreve e grava. Devolve a posição final.

    `previa` (vídeo gravado, arquivo): os primeiros blocos são curtos (30 s, 1 min, 2 min) para
    o texto aparecer logo, e o que o whisper vai decodificando aparece na hora (terminal e
    painel), antes de o bloco inteiro terminar."""
    def cortes(b: float) -> tuple[float, float]:
        if ao_vivo:
            return max(5.0, b - 8.0), min(29.5, b + 3.0)
        return b - min(30.0, 0.3 * b), b + min(30.0, 0.15 * b)
    if ao_vivo:
        bloco = min(bloco, 28.0)
    rampa = [r for r in (30.0, 60.0, 120.0) if r < bloco] if previa and not ao_vivo else []
    ini_corte, fim_corte = cortes(rampa[0] if rampa else bloco)
    n_bloco = 0
    vistos: list[tuple[float, str]] = []     # prévia do bloco em andamento

    def ao_segmento(t: float, tx: str) -> None:
        tx = compactar_repeticoes(re.sub(r"\s+", " ", tx).strip())
        if not tx or eh_alucinacao(tx):
            return
        vistos.append((pos + t, tx))
        if mostrar_texto:
            avisar(f"[{hms(pos + t)}] {tx}")
        if painel is not None:
            painel.atualizar(previa=[{"h": hms(a), "t": round(a, 2), "tx": b} for a, b in vistos[-40:]])
    buf = bytearray()
    pos = inicio                    # tempo (s) do primeiro byte de `buf`
    limpeza = Limpeza()
    contexto = estado.get("contexto", "")
    eventos_feitos = int(estado.get("eventos_feitos", 0))
    t_inicio = time.time()
    processado_agora = 0.0
    falhas_seguidas = 0
    atrasos: list[float] = []
    t_troca = 0.0
    wav = os.path.join(sessao, "bloco.wav")

    while True:
        ini_corte, fim_corte = cortes(rampa[n_bloco] if n_bloco < len(rampa) else bloco)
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
        n_bloco += 1
        vistos.clear()
        if dur_bloco >= 0.3:
            gravar_wav(wav, pcm)
            if previa and painel is not None:
                painel.atualizar(etapa=f"transcrevendo de {hms(pos)} a {hms(fim_bloco)}…", previa=[])
            def fazer():
                return whisper.transcrever(wav, montar_prompt(prompt_base, contexto), dur_bloco,
                                           ao_segmento if previa else None)
            try:
                brutos = fazer()
                falhas_seguidas = 0
            except RuntimeError as e:
                if "Illegal instruction" in str(e):
                    raise
                if ao_vivo:
                    # ao vivo, um bloco com erro não pode parar a captura: marca e segue
                    falhou = str(e)
                    brutos = []
                    falhas_seguidas += 1
                    if falhas_seguidas >= 2:
                        aliviar_whisper(whisper)
                else:
                    brutos = repetir_bloco(whisper, e, fazer)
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
        eventos_filtro = []
        if relatorias is not None and pars:
            try:
                eventos_filtro = relatorias.analisar(pars, avisos_pauta, pauta)
            except Exception as e:  # noqa: BLE001 - o identificador nunca pode parar a transcrição
                avisar(f"   (erro no identificador de relatorias: {e})")
        eventos_palavra = []
        if palavras is not None and pars:
            try:
                eventos_palavra = palavras.analisar(pars)
            except Exception as e:  # noqa: BLE001 - a busca nunca pode parar a transcrição
                avisar(f"   (erro na busca de palavras: {e})")
        escritor.paragrafos(pars)
        if painel is not None:
            painel.adicionar(pars)
            painel.alertar(avisos_pauta)
            painel.alertar(eventos_filtro)
            painel.alertar([ev for ev in eventos_palavra if not ev["antigo"]])
        if segs:
            contexto = (contexto + " " + " ".join(tx for _, _, tx in segs))[-600:]
        processado_agora += dur_bloco
        pos = fim_bloco
        estado.atualizar(processado=pos, txt_bytes=escritor.tamanho(),
                         contexto=contexto[-300:], eventos_feitos=eventos_feitos)
        andamento_atualizar(pos=round(pos, 1))

        if mostrar_texto:
            for t, tx in pars:
                # com a prévia, o texto já apareceu enquanto o whisper trabalhava
                if not tx.startswith("[PAUTA") and not (previa and vistos and not tx.startswith("[")):
                    avisar(f"[{hms(t)}] {tx}")
        if previa and painel is not None:
            painel.atualizar(previa=[], etapa="")
        if avisos_pauta:
            anunciar_pauta(avisos_pauta, (notif or notif_pauta) and ao_vivo,
                           painel.url if painel is not None else "")
        anunciar_terminados(relatorias)
        if eventos_filtro:
            anunciar_filtros(eventos_filtro, (notif or notif_pauta) and ao_vivo,
                             painel.url if painel is not None else "")
        if eventos_palavra:
            anunciar_palavras(eventos_palavra, (notif or notif_pauta) and ao_vivo,
                              painel.url if painel is not None else "")
        decorrido = max(0.001, time.time() - t_inicio)
        vel = processado_agora / decorrido
        if ao_vivo and captura is not None:
            atraso = max(0.0, captura.segundos_gravados() - pos)
            atrasos = (atrasos + [atraso])[-2:]
            if (captura.ativa and len(atrasos) == 2 and min(atrasos) > ATRASO_TROCA
                    and time.time() - t_troca > 600):
                menor = modelo_menor(whisper.modelo)
                if menor:
                    whisper.modelo = menor
                    t_troca = time.time()
                    nome_m = os.path.basename(menor).replace("ggml-", "").replace(".bin", "")
                    nota = (f"[o aparelho estava atrasando {hms(atraso)}: daqui em diante o Taqui usa o "
                            f"modelo {nome_m}, mais rápido; o áudio está gravado inteiro para a versão fiel]")
                    escritor.paragrafos([(pos, nota)])
                    if painel is not None:
                        painel.adicionar([(pos, nota)])
                    avisar(f">> O aparelho estava atrasando {hms(atraso)}: passei para o modelo {nome_m}, "
                           "mais rápido, para alcançar a live.")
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


def _nivel_modelo(nome: str) -> int | None:
    n = os.path.basename(nome).lower().replace("ggml-", "")
    for i, pref in enumerate(("large-v3-turbo", "large", "medium", "small", "base", "tiny")):
        if n.startswith(pref):
            return i
    return None


def modelo_menor(caminho: str) -> str | None:
    """Ao vivo, se o aparelho não dá conta: o próximo modelo mais leve que já está baixado
    (até o base; o tiny erra demais em português)."""
    atual = _nivel_modelo(caminho)
    if atual is None or atual >= 4:
        return None
    pasta = os.path.dirname(os.path.abspath(caminho))
    opcoes = (["ggml-small-q8_0.bin", "ggml-small.bin"] if atual < 3 else []) + ["ggml-base-q8_0.bin", "ggml-base.bin"]
    for nome in opcoes:
        c = os.path.join(pasta, nome)
        if os.path.isfile(c) and os.path.getsize(c) > 10_000_000:
            return c
    return None


def modelo_rapido(a) -> str:
    """O modelo pequeno (o da live), para ouvir amostras depressa; sem ele, o próprio modelo."""
    pasta = os.path.dirname(os.path.abspath(a.modelo))
    for nome in ("ggml-small-q8_0.bin", "ggml-base-q8_0.bin", "ggml-small.bin", "ggml-base.bin",
                 "ggml-tiny-q8_0.bin"):
        c = os.path.join(pasta, nome)
        if os.path.isfile(c) and os.path.getsize(c) > 10_000_000:
            return c
    return a.modelo


def palavras_faladas(segs) -> int:
    """Quantas palavras de verdade (fora de [Música], (risos) etc.)."""
    n = 0
    for *_, tx in segs:
        tx = re.sub(r"[\[(][^\])]*[\])]", " ", tx)
        n += len(re.findall(r"[^\W\d_]{2,}", tx))
    return n


def procurar_inicio_fala(a, trecho, total: float | None, sessao: str, painel=None,
                         passo: float = 60.0, amostra: float = 20.0, ate: float = 5400.0,
                         minimo: int = 5) -> float:
    """Vídeo gravado que começa com vinheta, música ou espera: ouve uma amostra curta por
    minuto (modelo pequeno, decodificação rápida) até achar fala, e devolve de onde começar.
    Nunca corta fala: começa um minuto antes da primeira amostra com fala; e, na dúvida
    (erro, nada achado), começa do zero."""
    if not total or total < 3 * passo:
        return 0.0
    w = Whisper(a.whisper, modelo_rapido(a), a.vad_modelo, a.threads, a.idioma, ["-bs", "1", "-nf"])
    wav = os.path.join(sessao, "amostra.wav")
    avisar(">> Procurando onde começa a fala (para pular vinheta, música ou espera do começo)...")
    t, anterior = 0.0, 0.0
    try:
        while t < min(total - 5.0, ate):
            if painel is not None:
                painel.atualizar(etapa=f"procurando onde começa a fala… ouvindo {hms(t)}")
            f = trecho(t, min(total, t + amostra))
            try:
                pcm = f.ler(int(amostra * TAXA) * 2)
            finally:
                f.fechar()
            if len(pcm) < TAXA:
                break
            gravar_wav(wav, pcm)
            n = palavras_faladas(Limpeza().filtrar(w.transcrever(wav, "", len(pcm) / BPS)))
            if n >= minimo:
                inicio = 0.0 if t <= passo else anterior
                if inicio > 0:
                    avisar(f"   fala a partir de ~{hms(t)}: começo em {hms(inicio)} "
                           f"(pulei {hms(inicio)} sem fala)")
                else:
                    avisar("   tem fala logo no começo: transcrevo desde o início")
                return inicio
            avisar(f"   {hms(t)}: sem fala")
            anterior, t = t, t + passo
    except KeyboardInterrupt:
        raise
    except Exception as e:  # noqa: BLE001 - na dúvida, transcreve tudo
        avisar(f"   (não consegui procurar o início da fala: {str(e)[-200:]}; começo do zero)")
        return 0.0
    finally:
        try:
            os.remove(wav)
        except OSError:
            pass
        if painel is not None:
            painel.atualizar(etapa="")
    avisar("   (não achei fala nas amostras; transcrevo desde o começo)")
    return 0.0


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
        f"Gerado em {dt.datetime.now():%d/%m/%Y %H:%M} pelo Taqui "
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
    return ["", f"[Transcrição interrompida em {hms(pos)}. Para continuar de onde parou: tce continuar "
                "(ou rode o mesmo comando de novo).]"]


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
    """auto: abre o painel em tudo (ao vivo, gravada, arquivo, legenda, relatorias);
    só não abre fora do ao vivo quando roda na nuvem do GitHub (não há ninguém olhando)."""
    opcao = sem_acento(str(getattr(a, "painel", "auto") or "auto").lower())
    if opcao in ("0", "nao", "n", "no", "off"):
        return False
    if opcao in ("1", "sim", "s", "yes", "on"):
        return True
    return ao_vivo or not os.environ.get("GITHUB_ACTIONS")


def esperar_enter(segundos: float) -> None:
    """Espera Enter (ou Ctrl+C) no terminal por até `segundos`. Sem terminal, não espera."""
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return
    except (AttributeError, ValueError, OSError):
        return
    fim = time.time() + segundos
    try:
        if WINDOWS:
            import msvcrt
            while time.time() < fim:
                if msvcrt.kbhit() and msvcrt.getwch() in "\r\n":   # type: ignore[attr-defined]
                    return
                time.sleep(0.2)
        else:
            import select
            while time.time() < fim:
                pronto, _, _ = select.select([sys.stdin], [], [], 1.0)
                if pronto:
                    sys.stdin.readline()
                    return
    except (KeyboardInterrupt, EOFError, OSError, ValueError):
        return


def segurar_painel(painel, segundos: float = 3 * 3600) -> None:
    """Transcrição pronta: o painel fica aberto (dá para ver os processos, pôr filtros)
    até a pessoa apertar Enter no Termux."""
    if painel is None:
        return
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return
    except (AttributeError, ValueError, OSError):
        return
    avisar(f"\n>> O painel continua aberto no navegador: {painel.url}")
    avisar("   (processos relatados e filtros: botão Filtros). Para fechar o painel: Enter.")
    esperar_enter(segundos)


def abrir_painel(a, titulo: str, link: str, video: str, ao_vivo: bool, txt: str,
                 bytes_validos: int | None, pauta: Pauta | None = None,
                 relatorias: Relatorias | None = None, palavras: Palavras | None = None) -> Painel | None:
    painel = Painel(titulo, link, video, "aovivo" if ao_vivo else "arquivo", txt,
                    int(getattr(a, "porta_painel", 8765) or 8765), pauta, relatorias, palavras)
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
             eventos=None, link: str = "", video: str = "", trecho=None) -> str:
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
    andamento_atualizar(titulo=titulo, txt=txt, tipo=sufixo, pos=round(inicio, 1))
    avisar(f">> Salvando em: {txt}")
    pauta = preparar_pauta(a, nova=bytes_validos is None or not ao_vivo, ao_vivo=ao_vivo)
    relatorias = preparar_relatorias(a)
    palavras = preparar_palavras(a)
    if bytes_validos and (relatorias is not None or palavras is not None):
        try:      # retomando: refaz as listas com o que já estava no TXT (sem avisar de novo)
            ja = paragrafos_txt(txt, bytes_validos)
            if relatorias is not None:
                relatorias.analisar(ja, (), pauta, silencioso=True)
            if palavras is not None:
                palavras.analisar(ja, silencioso=True)
        except Exception as e:  # noqa: BLE001
            avisar(f"   (não consegui reler o que já estava transcrito: {e})")
    painel = (abrir_painel(a, titulo, link, video, ao_vivo, txt, bytes_validos, pauta, relatorias, palavras)
              if quer_painel(a, ao_vivo) else None)
    if captura is not None:
        captura.painel = painel
        if painel is not None and getattr(captura, "yt", None) is not None:
            painel.definir_video_live(VideoAoVivo(captura.yt, captura.url, captura.ffmpeg,
                                                  os.path.join(sessao, "video.log")))
    if ao_vivo and pauta is not None and not pauta.itens:
        avisar(">> Sem pauta. Para ser avisado quando cada processo for citado, toque em Pauta no painel"
               + (" " if painel else "\n   ") + "(ou rode antes: tce pauta ARQUIVO).")
    fonte = None
    t0 = time.time()
    completo = False
    pos = inicio
    try:
        # gravado do zero: acha onde começa a fala e pula a vinheta/espera (trecho = amostras)
        if (trecho is not None and not ao_vivo and bytes_validos is None and inicio == 0
                and not getattr(a, "do_inicio", False)):
            pular = procurar_inicio_fala(a, trecho, total, sessao, painel)
            if pular > 0:
                nota = (f"[sem fala até {hms(pular)} (vinheta, música ou espera): o Taqui pulou "
                        "este trecho. Para transcrever desde o começo: --do-inicio]")
                escritor.paragrafos([(0.0, nota)])
                if painel is not None:
                    painel.adicionar([(0.0, nota)])
                inicio = pos = pular
                estado.atualizar(processado=pular, txt_bytes=escritor.tamanho(), pulou_ate=pular)
        fonte = fonte_fabrica(inicio)
        pos = transcrever(fonte, whisper, escritor, estado, sessao=sessao, inicio=inicio,
                          total=total, bloco=a.bloco, prompt_base=a.prompt, ao_vivo=ao_vivo,
                          captura=captura, eventos=eventos, notif=a.notificar,
                          titulo_notif=f"Taqui: {titulo[:40]}", painel=painel, pauta=pauta,
                          notif_pauta=getattr(a, "aviso_pauta", False), relatorias=relatorias,
                          palavras=palavras, previa=not ao_vivo)
        completo = True
    except KeyboardInterrupt:
        avisar("\n>> Interrompido. O que já foi transcrito está salvo.")
    except RuntimeError as e:
        erro(str(e))
    finally:
        msg = fonte.fechar() if fonte is not None else ""
        if msg and not completo and "Broken pipe" not in msg:
            avisar(f"(ffmpeg: {msg[-300:]})")
        pos = float(estado.get("processado", pos))
        if pauta is not None and pauta.itens and (ao_vivo or any(it["mencoes"] for it in pauta.itens)):
            try:
                escritor.linhas(resumo_pauta_txt(pauta))
            except Exception:
                pass
        if relatorias is not None:
            try:
                relatorias.encerrar(pos)
                linhas = linhas_relatorias(relatorias)
                if linhas:
                    escritor.linhas(linhas)
            except Exception:
                pass
        try:
            linhas = linhas_palavras(palavras)
            if linhas:
                escritor.linhas(linhas)
        except Exception:
            pass
        if quer_assuntos(a):
            try:
                escritor.tamanho()        # grava o que falta antes de reler
                lst_ass = assuntos_de_pars(a, paragrafos_txt(txt), pos, escritor.linhas)
                if painel is not None and lst_ass:
                    painel.definir_assuntos(lst_ass)
            except Exception:
                pass
        if completo:
            escritor.linhas(rodape(pos, time.time() - t0, True))
            estado.atualizar(concluido=True, txt_bytes=escritor.tamanho())
        else:
            escritor.linhas(rodape(pos, 0, False))   # não conta em txt_bytes: some ao retomar
        escritor.fechar()
        avisar_galeria(txt)
        segurar = painel is not None and completo and not ao_vivo
        if painel is not None:
            painel.atualizar(aviso="" if completo else "transcrição interrompida; dá para continuar depois",
                             pronto=completo)
            if not segurar:
                painel.encerrar(3.0 if completo else 1.0)
    if not completo:
        notificar(a.notificar, "Taqui", f"Interrompido em {hms(pos)}", fixa=False)
        raise SystemExit(2)
    notificar(a.notificar, "Taqui: pronto", os.path.basename(txt), fixa=False)
    avisar(f"\n>> Pronto! TXT salvo em:\n   {txt}")
    if segurar:
        segurar_painel(painel)
        painel.encerrar(1.0)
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

    def trecho(ini, fim):
        if entrada.endswith(".pcm"):
            return FontePCM(entrada, ini, fim)
        return FonteFFmpeg(a.ffmpeg, entrada, ini, fim)

    executar(a, fabrica, estado=estado, sessao=sessao, titulo=titulo,
             sufixo=a.sufixo or "TRANSCRIÇÃO", cab=cab, total=total_arquivo,
             trecho=trecho if not ini_corte else None)
    return 0


def baixar_audio(a, yt: YouTube, url: str, pasta: str) -> str:
    avisar(">> Baixando o áudio" + (" do YouTube" if "youtu" in url else "") + " (só o áudio, para gastar pouca internet)...")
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
               "   Se você gravou a live com o Taqui, use: tce fiel\n"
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
             link=info["url"], video=id_youtube(info["url"]),
             trecho=lambda ini, fim: FonteFFmpeg(a.ffmpeg, audio, ini, fim))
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
    if "-nf" not in (a.whisper_extra or "").split() and "--no-fallback" not in (a.whisper_extra or ""):
        # sem refazer o trecho difícil com outra "temperatura" (até 5 vezes): cada bloco leva
        # sempre mais ou menos o mesmo tempo e a live não acumula atraso
        a.whisper_extra = ((a.whisper_extra or "") + " -nf").strip()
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
                   titulo=titulo, sufixo="FIEL", cab=cab, total=total,
                   trecho=lambda ini, fim: FontePCM(pcm, ini, fim))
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
    cab = ["LEGENDA DO YOUTUBE (rápida, qualidade menor que a versão fiel)", "",
           f"Título: {info['titulo']}", f"Canal:  {info['canal']}", f"Link:   {info['url']}",
           f"Data:   {data_br(info['data'])}",
           f"Gerado em {dt.datetime.now():%d/%m/%Y %H:%M} a partir da legenda "
           f"({os.path.basename(escolhida).split('.')[-2]}) do próprio YouTube.",
           "A legenda automática do YouTube costuma vir sem pontuação; use a versão fiel para citar.",
           LINHA, ""]
    esc = Escritor(txt, cab, None)
    esc.paragrafos(pars)
    esc.linhas(["", LINHA, f"Fim. {len(pars)} parágrafos."])
    pauta = preparar_pauta(a, nova=True, ao_vivo=False)
    rel = preparar_relatorias(a)
    if rel is not None:
        try:
            rel.analisar(pars, (), pauta, silencioso=True)
            rel.encerrar(fim_estimado(pars))
            linhas = linhas_relatorias(rel)
            if linhas:
                esc.linhas(linhas)
                for linha in linhas[2:]:
                    avisar(linha)
        except Exception as e:  # noqa: BLE001 - o TXT da legenda sai de qualquer jeito
            avisar(f"   (erro no identificador de relatorias: {e})")
    pal = palavras_de_pars(a, pars, esc.linhas)
    ass = assuntos_de_pars(a, pars, fim_estimado(pars), esc.linhas)
    esc.fechar()
    avisar_galeria(txt)
    avisar(f"\n>> Pronto! TXT salvo em:\n   {txt}")
    painel_pronto(a, info["titulo"], info["url"], txt, pars, pauta, rel, pal, ass)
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
    nucleos = sorted({int(x) for x in (a.nucleos or "").replace(",", " ").split() if x.isdigit() and int(x) > 0})
    if nucleos and a.modelos:
        nome, _, caminho = a.modelos[0].partition("=")
        if os.path.isfile(caminho):
            avisar(f"Quantos núcleos deixam o {nome} (o da live) mais rápido neste aparelho:")
            ao_vivo = base_extra + ["-bs", "1", "-nf"]
            try:
                Whisper(a.whisper, caminho, vad, max(nucleos), "en", ao_vivo).transcrever(wav, "", dur)  # aquece
            except RuntimeError:
                pass
            medidas = []
            for n in nucleos:
                t = time.time()
                try:
                    Whisper(a.whisper, caminho, vad, n, "en", ao_vivo).transcrever(wav, "", dur)
                except RuntimeError as e:
                    avisar(f"  {n} núcleos: falhou ({str(e)[-120:]})")
                    continue
                fator = dur / max(0.001, time.time() - t)
                medidas.append((fator, n))
                avisar(f"  {n} núcleos: {fator:4.1f}x")
                print(f"NUCLEOS {n} {fator:.2f}", flush=True)
            if medidas:
                melhor_fator, melhor = max(medidas)
                # empate técnico (5%): fica com menos núcleos (menos calor, menos bateria)
                melhor = min(n for f, n in medidas if f >= 0.95 * melhor_fator)
                avisar(f"  -> melhor: {melhor} núcleos\n")
                print(f"MELHOR_NUCLEOS {melhor}", flush=True)
                a.threads = melhor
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
        baixados = []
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
            baixados.append(destino)
        if baixados:
            relatorias_de_txt(a, baixados[0], anexar=True)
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
        notificar(a.notificar, "Taqui: pronto", nome_txt, fixa=False)
        avisar(f"\n>> Pronto! TXT salvo em:\n   {destino}")
        relatorias_de_txt(a, destino, anexar=True)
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


def opcoes_painel(p: argparse.ArgumentParser) -> None:
    """Para comandos que só leem um TXT pronto (relatorias, nuvem-baixar)."""
    p.add_argument("--painel", default=os.environ.get("TCE_PAINEL", "auto"), help="abre o painel: auto, sim, nao")
    p.add_argument("--porta-painel", type=int, default=int(os.environ.get("TCE_PORTA_PAINEL", "8765")))
    p.add_argument("--nao-abrir", dest="abrir_painel", action="store_false",
                   default=os.environ.get("TCE_ABRIR_PAINEL", "1") != "0")
    p.add_argument("--pauta", default=os.environ.get("TCE_PAUTA", "auto"))
    p.add_argument("--relatorias", default=os.environ.get("TCE_RELATORIAS", "auto"))
    opcoes_perfil(p)


def opcoes_perfil(p: argparse.ArgumentParser) -> None:
    p.add_argument("--perfil", default=os.environ.get("TCE_PERFIL", "tce"),
                   help="tce (sessões do TCE: pauta, processos, filtros) ou geral (qualquer vídeo/áudio)")
    p.add_argument("--palavras", default=os.environ.get("TCE_PALAVRAS", "auto"),
                   help="avisa quando falarem as palavras salvas (tce palavra): auto, nao")
    p.add_argument("--assuntos", default=os.environ.get("TCE_ASSUNTOS", "auto"),
                   help="separa os assuntos falados (início → fim): auto (só no perfil geral), sim, nao")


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
    p.add_argument("--do-inicio", action="store_true", default=os.environ.get("TCE_DO_INICIO") == "1",
                   help="vídeo gravado: transcreve desde o começo, sem procurar onde começa a fala")
    p.add_argument("--pasta-saida", default=os.environ.get("TCE_SAIDA", pasta_saida_padrao()))
    p.add_argument("--dados", default=dados)
    p.add_argument("--sessao", default=None)
    p.add_argument("--ffmpeg", default=os.environ.get("TCE_FFMPEG", "ffmpeg"))
    p.add_argument("--ffprobe", default=os.environ.get("TCE_FFPROBE", "ffprobe"))
    p.add_argument("--ytdlp", default=os.environ.get("TCE_YTDLP", "yt-dlp"))
    opcoes_youtube(p, com_ytdlp=False)
    p.add_argument("--painel", default=os.environ.get("TCE_PAINEL", "auto"),
                   help="página no navegador com o texto e os avisos: auto (sempre), sim, nao")
    p.add_argument("--porta-painel", type=int, default=int(os.environ.get("TCE_PORTA_PAINEL", "8765")))
    p.add_argument("--nao-abrir", dest="abrir_painel", action="store_false",
                   default=os.environ.get("TCE_ABRIR_PAINEL", "1") != "0",
                   help="não abre o navegador sozinho (o endereço aparece na tela)")
    p.add_argument("--pauta", default=os.environ.get("TCE_PAUTA", "auto"),
                   help="processos para avisar quando citados: auto (a pauta salva, se recente), nao, ou um arquivo")
    p.add_argument("--aviso-pauta", action="store_true", default=os.environ.get("TCE_AVISO_PAUTA") == "1",
                   help="notificação do Android quando um processo da pauta for citado")
    p.add_argument("--relatorias", default=os.environ.get("TCE_RELATORIAS", "auto"),
                   help="identifica os processos relatados e o voto, e avisa pelos filtros: auto, nao")
    opcoes_perfil(p)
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


# ----------------------------------------------------------------------------
# transcrição em andamento: se o Android fechar o Termux no meio, a próxima vez avisa
# ----------------------------------------------------------------------------

LONGOS = ("aovivo", "gravada", "arquivo", "fiel")
_ANDAMENTO: dict = {}
_SINAL_FIM = ""        # o motivo, quando o terminal some no meio (SIGHUP)


def _pasta_andamento(dados: str) -> str:
    return os.path.join(dados, "andamento")


def _hora_boot() -> float | None:
    """Quando o aparelho ligou (para saber se ele desligou ou reiniciou no meio)."""
    try:
        with open("/proc/uptime", encoding="ascii") as f:
            return time.time() - float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _processo_vivo(pid: int) -> bool:
    if WINDOWS or pid <= 0 or pid == os.getpid():
        return False      # (no Windows, os.kill(pid, 0) encerraria o processo)
    if os.path.isdir("/proc/self"):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return b"motor.py" in f.read()
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _gravar_andamento() -> None:
    c = _ANDAMENTO.get("caminho")
    if c:
        try:
            salvar_json(c, {k: v for k, v in _ANDAMENTO.items() if k != "caminho"})
        except Exception:  # noqa: BLE001 - o registro nunca atrapalha a transcrição
            pass


def andamento_iniciar(a) -> None:
    if WINDOWS:
        return
    try:
        pasta = _pasta_andamento(a.dados)
        os.makedirs(pasta, exist_ok=True)
    except OSError:
        return
    entrada = getattr(a, "url", None) or getattr(a, "entrada", None) or getattr(a, "sessao_aovivo", None)
    _ANDAMENTO.clear()
    _ANDAMENTO.update(caminho=os.path.join(pasta, f"{os.getpid()}.json"), pid=os.getpid(),
                      cmd=a.cmd, entrada=entrada or "", inicio=time.time(), batida=time.time(),
                      boot=_hora_boot())
    _gravar_andamento()

    def bater():          # marca a hora a cada minuto (blocos longos levam vários minutos)
        while _ANDAMENTO.get("caminho"):
            time.sleep(60)
            if _ANDAMENTO.get("caminho"):
                _ANDAMENTO["batida"] = time.time()
                _gravar_andamento()
    threading.Thread(target=bater, daemon=True).start()


def andamento_atualizar(**kw) -> None:
    if not _ANDAMENTO.get("caminho"):
        return
    _ANDAMENTO.update(kw)
    _ANDAMENTO["batida"] = time.time()
    _gravar_andamento()


def andamento_fim() -> None:
    c = _ANDAMENTO.get("caminho")
    if not c:
        return
    if _SINAL_FIM:          # o terminal sumiu: fica registrado para avisar na próxima vez
        andamento_atualizar(fim=time.time(), motivo=_SINAL_FIM)
    else:
        try:
            os.remove(c)
        except OSError:
            pass
    _ANDAMENTO.clear()


_NOME_CMD = {"aovivo": "AO VIVO", "gravada": "vídeo gravado", "arquivo": "arquivo", "fiel": "versão fiel"}


def checar_queda(dados: str, mostrar: bool = True) -> list[dict]:
    """Transcrições que pararam de repente (o Android fechou o Termux, o aparelho desligou ou o
    terminal foi fechado). Avisa uma vez só e guarda no histórico (quedas.log)."""
    achadas = []
    for c in sorted(glob.glob(os.path.join(_pasta_andamento(dados), "*.json"))):
        d = ler_json(c, None)
        if isinstance(d, dict) and not d.get("motivo") and _processo_vivo(int(d.get("pid") or 0)):
            continue                      # ainda rodando (em outra janela)
        try:
            os.remove(c)
        except OSError:
            pass
        if not isinstance(d, dict):
            continue
        if not d.get("motivo"):
            boot, agora = d.get("boot"), _hora_boot()
            if boot and agora and abs(agora - boot) > 120:
                d["motivo"] = "o aparelho desligou ou reiniciou"
            elif TERMUX:
                d["motivo"] = "o Android fechou o Termux (ou o Taqui) sem avisar"
            else:
                d["motivo"] = "o programa foi fechado de repente"
        achadas.append(d)
    if not achadas:
        return achadas
    try:
        with open(os.path.join(dados, "quedas.log"), "a", encoding="utf-8") as f:
            for d in achadas:
                ini = dt.datetime.fromtimestamp(float(d.get("inicio") or time.time()))
                parou = dt.datetime.fromtimestamp(float(d.get("fim") or d.get("batida") or time.time()))
                f.write(f"{ini:%d/%m/%Y} | {ini:%H:%M} até {parou:%H:%M} | "
                        f"{_NOME_CMD.get(d.get('cmd'), d.get('cmd'))} | "
                        f"{(d.get('titulo') or d.get('entrada') or '')[:80]} | {d['motivo']}\n")
    except (OSError, ValueError):
        pass
    if mostrar:
        for d in achadas:
            try:
                ini = float(d.get("inicio") or 0)
                parou = float(d.get("fim") or d.get("batida") or ini)
                quando = dt.datetime.fromtimestamp(parou)
                dur = duracao_humana(parou - ini) if parou > ini else ""
            except (TypeError, ValueError, OverflowError, OSError):
                quando, dur = dt.datetime.now(), ""
            nome = d.get("titulo") or d.get("entrada") or ""
            avisar("")
            avisar(f">> ATENÇÃO: a transcrição anterior ({_NOME_CMD.get(d.get('cmd'), d.get('cmd'))}"
                   + (f": {nome[:60]}" if nome else "") + ")")
            avisar(f"   parou de repente às {quando:%H:%M} do dia {quando:%d/%m}"
                   + (f", depois de {dur}" if dur else "") + f": {d['motivo']}.")
            if d.get("pos"):
                avisar(f"   Ela tinha transcrito até {hms(float(d['pos']))} e isso está salvo.")
            avisar("   Para continuar de onde parou: tce continuar")
            if TERMUX:
                avisar("   Para o Android não fechar mais (uma vez só, ~2 minutos): tce celular")
        avisar("")
    return achadas


def registrar_erro(e: BaseException) -> str:
    """Erro inesperado: guarda o detalhe num arquivo para o suporte (o texto já está salvo)."""
    import traceback
    dados = os.environ.get("TCE_DADOS", os.path.expanduser("~/.local/share/tce"))
    caminho = os.path.join(dados, "erros.log")
    try:
        os.makedirs(dados, exist_ok=True)
        if os.path.exists(caminho) and os.path.getsize(caminho) > 300_000:
            os.replace(caminho, caminho + ".antigo")
        with open(caminho, "a", encoding="utf-8") as f:
            f.write(f"\n==== {dt.datetime.now():%d/%m/%Y %H:%M:%S} · Taqui {VERSAO} · "
                    f"Python {sys.version.split()[0]} · {sys.platform}\n")
            f.write("comando: " + " ".join(shlex.quote(x) for x in sys.argv[1:]) + "\n")
            f.write("".join(traceback.format_exception(type(e), e, e.__traceback__)))
        return caminho
    except OSError:
        return ""


def principal(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="motor.py", description="Taqui (TCE Transcritor) - motor")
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

    p = sub.add_parser("queda", help="avisa se a última transcrição parou de repente")
    p.add_argument("--dados", default=os.environ.get("TCE_DADOS", os.path.expanduser("~/.local/share/tce")))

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

    p = sub.add_parser("filtro", help="salva um filtro: avisa quando um processo relatado se encaixar")
    p.add_argument("texto", nargs="*", help='ex.: "contas de governo desaprovadas"')
    p.add_argument("--apagar", nargs="?", const="tudo", default=None, help="número do filtro ou 'tudo'")
    p.add_argument("--mostrar", action="store_true")
    p.add_argument("--dados", default=os.environ.get("TCE_DADOS", os.path.expanduser("~/.local/share/tce")))

    p = sub.add_parser("relatorias", aliases=["analisar"],
                       help="lê um TXT pronto: processos relatados, filtros e palavras (abre o painel)")
    p.add_argument("arquivo", nargs="?", default=None, help="TXT da transcrição (padrão: o mais recente)")
    p.add_argument("--filtro", action="append", default=[], help="filtro só para esta consulta (repetível)")
    p.add_argument("--com-pauta", action="store_true", help="usa também a pauta salva")
    p.add_argument("--palavra", action="append", default=[], help="palavra só para esta consulta (repetível)")
    p.add_argument("--pasta-saida", default=os.environ.get("TCE_SAIDA", pasta_saida_padrao()))
    p.add_argument("--dados", default=os.environ.get("TCE_DADOS", os.path.expanduser("~/.local/share/tce")))
    opcoes_painel(p)

    p = sub.add_parser("palavra", help="salva uma palavra/nome/número: avisa quando alguém falar")
    p.add_argument("texto", nargs="*", help='ex.: "licitação" "Fulano de Tal" "1234/2025" "licit*"')
    p.add_argument("--apagar", nargs="?", const="tudo", default=None, help="número da palavra ou 'tudo'")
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
    p.add_argument("--nucleos", default="", help='testa estes números de núcleos no 1º modelo (ex.: "2 4 6 8")')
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
    p.add_argument("--dados", default=os.environ.get("TCE_DADOS", os.path.expanduser("~/.local/share/tce")))
    opcoes_painel(p)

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
    if getattr(a, "prompt", None) == PROMPT_PADRAO and perfil_geral(a):
        a.prompt = PROMPT_GERAL
    funcoes = {"info": cmd_info, "aovivo": cmd_aovivo, "gravada": cmd_gravada,
               "arquivo": cmd_arquivo, "fiel": cmd_fiel, "legenda": cmd_legenda,
               "velocidade": cmd_velocidade, "dividir": cmd_dividir, "juntar": cmd_juntar,
               "nuvem": cmd_nuvem, "nuvem-testar": cmd_nuvem_testar, "recentes": cmd_recentes,
               "nuvem-baixar": cmd_nuvem_baixar, "youtube-teste": cmd_youtube_teste,
               "cookies": cmd_cookies, "pauta": cmd_pauta, "filtro": cmd_filtro,
               "relatorias": cmd_relatorias, "analisar": cmd_relatorias, "palavra": cmd_palavra}
    if a.cmd in LONGOS or a.cmd == "queda":
        try:
            checar_queda(a.dados)
        except Exception:  # noqa: BLE001 - o aviso nunca impede de começar
            pass
    if a.cmd == "queda":
        return 0
    if a.cmd in LONGOS:
        andamento_iniciar(a)
    try:
        return funcoes[a.cmd](a)
    finally:
        if a.cmd in LONGOS:
            andamento_fim()


def _sigterm(sig, frame):
    """O Android/`kill` pedem para encerrar: trata como Ctrl+C (o progresso já está salvo)."""
    raise KeyboardInterrupt


def _sighup(sig, frame):
    """O terminal sumiu (o Termux foi fechado ou o Android matou o bash): salva e encerra sem
    escrever na tela, que não existe mais. Na próxima vez o Taqui avisa e 'tce continuar' segue."""
    global _SINAL_FIM
    _SINAL_FIM = "o Termux (ou o terminal) foi fechado no meio"
    try:
        nulo = os.open(os.devnull, os.O_WRONLY)
        os.dup2(nulo, 1)
        os.dup2(nulo, 2)
    except OSError:
        pass
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _sigterm)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _sighup)
    try:
        sys.exit(principal())
    except KeyboardInterrupt:
        avisar("\n>> Interrompido.")
        sys.exit(130)
    except Exception as e:  # noqa: BLE001 - erro inesperado: guarda o detalhe e explica
        caminho = registrar_erro(e)
        try:
            erro(f"Erro inesperado no Taqui: {e}")
            avisar("   O que já foi transcrito está salvo. Para continuar de onde parou: tce continuar")
            if caminho:
                avisar(f"   O detalhe do erro ficou em: {caminho}")
        except Exception:  # noqa: BLE001
            pass
        sys.exit(1)
