# Taqui (TCE Transcritor)

Transcrição **integral** de lives e vídeos do YouTube (por exemplo, as sessões do
TCE-MA no canal [TCEMA.OFICIAL](https://www.youtube.com/@TCEMAOFICIAL)), de vídeos de
outros sites e de áudios/vídeos gravados (audiências, reuniões) **direto no
celular Android**, com o TXT salvo na pasta **Download**. O comando é `tce` ou `taqui`
(os dois fazem o mesmo). Também roda no computador,
sem administrador: [Windows](#no-computador-com-windows-sem-administrador) e
[Mac](#no-mac-sem-administrador). Tudo grátis e de código aberto, sem assinatura.

| O que você quer | O que usar | Resultado |
|---|---|---|
| Acompanhar uma live **agora** | **AO VIVO** | texto aparece na hora (a cada ~25 s) e vai sendo salvo no TXT |
| Transcrição integral de uma sessão gravada | **FIEL** (no celular) | TXT com o modelo grande (Whisper large-v3-turbo) |
| A mesma coisa, rápido e sem esquentar o celular | **NUVEM** (GitHub Actions) | TXT pronto em ~30 min, grátis |
| Só uma ideia rápida do que foi dito | **LEGENDA** | legenda automática do próprio YouTube em segundos |
| Um áudio/vídeo que já está no celular | **ARQUIVO** | TXT do arquivo |
| Aviso quando falarem um nome, palavra ou número | **PALAVRAS** (`tce palavra`) | aviso na hora, no painel e no fim do TXT |
| Usar para audiências e outros vídeos (sem as coisas do TCE) | **PERFIL geral** (`tce perfil geral`) | o texto, as palavras e os assuntos (início → fim) |

O áudio vem **direto do YouTube** (não é gravado pelo alto-falante): dá para apagar a
tela, usar o WhatsApp e ouvir outras coisas sem atrapalhar a transcrição.

## Instalação (uma vez, uns 30 minutos, use Wi-Fi)

> Página com o passo a passo de cada aparelho (Android, Windows, Mac) e botão de copiar o
> comando: baixe o [`instalar.html`](instalar.html) (no GitHub: abra o arquivo > botão
> **Download raw file**) e abra no navegador.

1. Instale o **Termux** pelo F-Droid: <https://f-droid.org/packages/com.termux/>
   (ou pelo GitHub: <https://github.com/termux/termux-app/releases>, arquivo
   `...arm64-v8a.apk`). **Não use a versão da Play Store.**
2. Abra o Termux, cole a linha abaixo e tecle Enter:

   ```
   curl -fsSL https://raw.githubusercontent.com/FaithfulSnake/TCETranscritor/HEAD/instalar.sh | bash
   ```

3. Quando o Android pedir acesso aos arquivos, toque em **Permitir**.
4. Espere aparecer **Tudo pronto!** O instalador baixa o yt-dlp, compila o whisper.cpp
   no próprio celular, baixa os modelos (~850 MB), mede a velocidade do aparelho e
   testa o acesso ao YouTube. Precisa de uns **3 GB livres**.

Opcionais (também do F-Droid): **Termux:API** (recomendado: notificação com o texto
ao vivo e o **aviso de processo da pauta por cima do YouTube**; liga sozinho quando
está instalado) e **Termux:Widget** (atalho na tela inicial).

Antes de sessões longas: Configurações do Android > Apps > Termux > Bateria >
**Sem restrições**, e deixe o celular na tomada.

## No computador com Windows (sem administrador)

Também roda no PC, e lá fica mais rápido que no celular. Não precisa de administrador:
tudo fica na sua pasta de usuário (`%LOCALAPPDATA%\TCETranscritor`).

1. Abra o **Prompt de Comando** (tecla Windows, digite `cmd`, Enter).
2. Cole a linha abaixo (botão direito do mouse cola) e tecle Enter:

   ```
   powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=3072; irm https://raw.githubusercontent.com/FaithfulSnake/TCETranscritor/HEAD/instalar.ps1 | iex"
   ```

3. Espere aparecer **Tudo pronto!** (baixa ~1 GB na primeira vez).
4. Abra um **cmd novo** (ou o atalho **TCE Transcritor** que aparece na área de trabalho)
   e digite `tce`. Os comandos são os mesmos do celular (`tce aovivo LINK`,
   `tce gravada LINK`, `tce arquivo`...). Os TXT ficam em **Downloads\TCE-Transcricoes**.

Para parar qualquer coisa: **Ctrl+C**. Para atualizar: `tce atualizar`.

## No Mac (sem administrador)

Funciona em Mac com chip Apple (M1, M2, M3...) e Intel, sem senha de administrador,
sem Xcode e sem Homebrew. No chip Apple, o whisper.cpp usa a placa de vídeo do Mac
e fica bem rápido.

1. Abra o **Terminal** (Cmd+Espaço, digite `Terminal`, Enter).
2. Cole a linha abaixo (Cmd+V) e tecle Enter:

   ```
   curl -fsSL https://raw.githubusercontent.com/FaithfulSnake/TCETranscritor/HEAD/instalar.sh | bash
   ```

3. Espere aparecer **Tudo pronto!** (baixa ~1 GB na primeira vez).
4. Abra uma **janela nova** do Terminal (ou dê dois cliques em **TCE Transcritor** na Mesa)
   e digite `tce`. Os TXT ficam em **Downloads/TCE-Transcricoes**.

No Mac:

- **Link do YouTube:** copie o link (Cmd+C) e escolha a opção no menu; o `tce` pergunta se
  pode usar o link copiado.
- **Vídeo ou áudio no Mac:** opção 5 (ARQUIVO) mostra os mais recentes de Downloads, Filmes,
  Música, Mesa e Documentos; ou arraste o arquivo do Finder para a janela do Terminal.
- Se o Mac perguntar se o Terminal pode acessar a pasta Downloads ou a Mesa, clique em **OK**.
- Durante uma live, deixe o Mac na tomada e com a tampa aberta (o `tce` impede o Mac de
  dormir enquanto trabalha).

## Como usar

### Live acontecendo agora
No app do YouTube, abra a live > **Compartilhar** > **Termux** > opção **1 (AO VIVO)**.

- O texto aparece na tela e vai para `Download/TCE-Transcricoes/<título> - AO VIVO.txt`
  a cada bloco. Se o celular desligar no meio, o que já saiu está salvo.
- Pode iniciar antes da sessão começar: ele espera a live entrar no ar.
- Se a internet cair, ele reconecta sozinho e marca no TXT onde pode faltar um trecho.
- Para parar: **Ctrl+C** (tecla CTRL na barra de cima do Termux, depois C). Ele termina
  de transcrever o que já foi gravado.
- Quando a live acaba, ele pergunta se você quer a **versão FIEL** (no celular ou na nuvem).
- Se o YouTube pedir "confirme que não é um robô" ou "confirme sua idade", ele **não
  para**: tenta sozinho outros jeitos de acesso (app de TV, vídeo incorporado, IPv4/IPv6),
  atualiza o yt-dlp se precisar e continua insistindo por até 30 minutos. Para resolver
  de vez, configure a sua conta uma vez: [Conta do YouTube](#conta-do-youtube-robô-e-idade).

### Painel: o texto e os avisos no navegador
Em **qualquer** transcrição (AO VIVO, FIEL, RÁPIDA, arquivo, PROCESSOS/legenda e
`tce relatorias`), o navegador do celular abre sozinho em `http://127.0.0.1:8765`
(se fechar, `tce painel` abre de novo). É uma página que roda **só no seu celular**:

- o texto chegando a cada ~25 s, com o horário, a busca (**Buscar**) e o tamanho da letra;
- o vídeo em cima (botão **Vídeo** liga/desliga; veja abaixo);
- a faixa **Em julgamento agora** no alto: o processo que está sendo relatado (número, tipo,
  município, desde quando e, assim que sai, o voto). Fica amarela quando é um processo da sua
  pauta; toque nela para ir ao começo do relato no texto;
- o aviso grande de **processo da pauta sendo relatado** (veja abaixo), com som e vibração;
- **Pauta**: cada processo da sua pauta com a situação (*aguardando*, *em julgamento agora*,
  *julgado* com o voto, *pedido de vista*, *retirado de pauta*) e o horário do relato e da decisão;
- **Filtros**: os processos relatados até agora, com o voto, e os que bateram com os seus filtros;
- **⋯** > Copiar todo o texto / Baixar o TXT.

**Vídeo no painel.** O canal do TCE-MA não deixa os vídeos tocarem fora do YouTube, então
o player do YouTube não funciona dentro do painel. Na live, o painel mostra **▶ Assistir a
live aqui**: o próprio Taqui baixa a imagem da live (360p, uns 300 MB por hora; melhor no
Wi-Fi) por um caminho **separado** da captura do áudio, com prioridade baixa no celular, e
ela toca no painel. Se esse vídeo cair, só ele para: a transcrição continua igual. O botão
**⧉ janela flutuante** solta o vídeo numa janelinha por cima, e o texto fica livre para rolar.
Em canal que deixa (outras lives), aparece o player do YouTube normal. Em vídeo gravado de
canal que bloqueia, toque no horário de um trecho para abrir o vídeo nesse ponto no YouTube.

Também dá para usar a **tela dividida** do Android com o app do YouTube (botão dos apps
recentes > ícone do app > Tela dividida). A tela fica acesa enquanto o
painel está aberto. Para não abrir o navegador sozinho: `ABRIR_PAINEL=0` na configuração;
para desligar o painel: `PAINEL=nao`.

### Pauta: aviso quando um processo é relatado
Mande o **informativo de pauta** da sessão para o TCE antes (ou durante) a live, de
qualquer um destes jeitos:

- no painel, botão **Pauta** > cole o texto (do jeito que estiver, ou só os números) ou
  escolha o arquivo (.docx, .pdf, .txt);
- no app de arquivos/WhatsApp: o documento > **Compartilhar** > **Termux**;
- `tce pauta` (mostra os documentos recentes da pasta Download para escolher, ou cole o texto).

Durante a live, quando o número de um processo da pauta for falado, aparece
**"Processo 2.345/2025 sendo relatado agora"** no painel (com som), uma notificação por cima
do YouTube (com o Termux:API) e a marca `[PAUTA: processo ... citado aqui]` no TXT. No fim
do TXT sai a lista de cada processo da pauta e onde ele foi citado (ou "não identificado").

O detector entende o número dito de vários jeitos: "dois mil trezentos e quarenta e cinco
barra dois mil e vinte e cinco", "processo 2.345 de 2025", "vinte e três quarenta e cinco
barra vinte e cinco", algarismo por algarismo, e aceita **um algarismo trocado, faltando ou
sobrando** (relator enrolado ou erro da transcrição), usando o ano, a palavra "processo" e o
nome do município/responsável da pauta como confirmação. Também entende os jeitos tortos
das legendas e do Whisper: "5717 2025" (sem barra), "30912025" (ano grudado), "5734/219"
(= 2019), "32,95 de 2025" (= 3295/2025), "bar 2017" e "processos 3000 e 3006 de 2025".
Quando o número sai com um algarismo errado e sem o ano, mas logo depois é dito o município
ou o responsável de **um** processo da pauta, o Taqui usa o número da pauta. Processos
apensados citados no meio de um relato ficam dentro dele. Valores em reais e "julgou 2.345
processos" não disparam aviso. Cada aviso diz a força da pista: **certeza alta**,
**provável** ou **talvez** (discreto, sem som). A pauta salva vale por 7 dias.

### Palavras: aviso quando alguém falar um nome, palavra ou número
Vale para **qualquer** transcrição (live, gravada, arquivo, audiência, sessão do TCE):

- no painel, botão **Filtros** > **Palavras** > escreva e toque em Adicionar (vale na hora,
  e ele procura também no que já foi transcrito);
- ou `tce palavra "licitação"`, `tce palavra "Fulano de Tal"`, `tce palavra "1234/2025"`.

Ele acha sem acento e sem maiúscula, no plural ("licitação" acha "licitações"), número
falado por extenso ("mil duzentos e trinta e quatro barra dois mil e vinte e cinco" =
1234/2025) e nome um pouco diferente ("Joaquim Souza" acha "Joaquim Sousa", marcado como
**parecido**). Com `*` no fim procura o começo da palavra (`licit*`). Quando alguém fala:
aviso no painel (com som), a palavra grifada no texto, `>>> PALAVRA` no Termux e, no fim do
TXT, **PALAVRAS PROCURADAS** com cada horário e o trecho. `tce palavra` mostra as salvas;
`tce palavra apagar 2` (ou `apagar tudo`) apaga.

### Audiências e outros vídeos (perfil geral)
`tce perfil geral` deixa o Taqui para qualquer coisa: some a pauta, os filtros e os processos
do TCE, e ficam o texto, o painel e as palavras. Funciona com link do YouTube, link de
outro site (o yt-dlp aceita milhares) e áudio/vídeo do celular (`tce arquivo`).
Para voltar: `tce perfil tce`. Para um TXT já pronto: `tce analisar ARQUIVO.txt`.

No perfil geral, no fim de cada transcrição (de 5 min ou mais) sai também **ASSUNTOS**: os
trechos em que se falou da mesma coisa, com **início → fim** e as palavras que marcam cada um,
por exemplo `A2 [00:01:54 → 00:04:00, 2 min 06 s] caminhão, rodovia, acidente, moto`. No painel,
cada assunto vira um marcador no texto e uma lista (botão Filtros) para pular até o trecho.
É separação automática pelas palavras faladas (sem internet): serve para achar o trecho, não
para citar. Testada nas sessões do TCE já transcritas, os cortes caíram perto do início real
dos processos. Para ligar também no perfil tce: `ASSUNTOS=sim` na configuração (`nao` desliga).

### Filtros: aviso por tipo de processo e resultado
Escreva do seu jeito o que você quer acompanhar, antes ou durante a live:

- no painel, botão **Filtros** > escreva e toque em Adicionar;
- ou `tce filtro "contas de governo desaprovadas"`.

Exemplos que ele entende: "contas anuais de governo desaprovadas", "contas de gestão da
câmara municipal regulares ou irregulares", "representações procedentes com multa",
"recursos não providos", "contas de governo de Caxias", "processos que pediram vista".

Durante a sessão o TCE separa cada processo relatado (número, tipo, câmara/prefeitura,
município, exercício) e o que aconteceu: o parecer do Ministério Público e da unidade
técnica aparecem como **indício**, o voto do relator ("é como voto") como **resultado**, e
"todos aprovados na forma relatada" marca **aprovado pelo plenário**. Vista e retirada de
pauta também entram. Quando um processo se encaixa num filtro: aviso no painel (com som
quando é o voto), notificação no Termux:API e, no fim do TXT, a lista **PROCESSOS
RELATADOS** e o que bateu com cada filtro, com o horário para conferir no vídeo.

Cada processo relatado ganha um número (#1, #2...) e o **início → fim** da relatoria
(hh:mm:ss), do momento em que o processo é chamado até o próximo ou a proclamação do
resultado. No painel cada processo vira uma faixa colorida no texto, com o número, o
horário e a decisão (verde = regular/aprovado, laranja = com ressalvas, vermelho =
irregular/desaprovado). No Termux, quando um termina: `>> #3 Proc. 3858/2025 [00:48:47 →
01:11:26, 22 min 39 s]: Regular com ressalvas`. No fim do TXT, a mesma lista.

Para uma sessão que já foi transcrita: `tce relatorias` (o TXT mais recente) ou
`tce relatorias ARQUIVO.txt --filtro "contas de governo desaprovadas"`. `tce filtro`
mostra os filtros salvos; `tce filtro apagar 2` (ou `apagar tudo`) apaga. É leitura
automática do que foi falado: confira no vídeo antes de citar.

### Sessão gravada (live que já terminou ou qualquer vídeo)
Compartilhar > Termux > **2 (FIEL)** no celular, ou **3 (NUVEM)** para ficar pronto mais rápido.

No celular (FIEL), vale para vídeo gravado, arquivo e `tce fiel`:
- **Acha onde começa a fala:** antes de transcrever, o Taqui ouve uma amostra de 20 s por
  minuto com o modelo pequeno e pula a vinheta, a música ou a espera do começo. Ele começa
  1 minuto antes da primeira fala, para não cortar nada, e anota no TXT o trecho pulado
  (`[sem fala até 00:04:00 ...]`). Na dúvida, transcreve desde o começo. Para não procurar:
  `tce gravada LINK --do-inicio`.
- **Texto desde o primeiro minuto:** os primeiros trechos são curtos (30 s, 1 min, 2 min) e o
  que o Whisper vai entendendo aparece na hora no Termux e no painel (em cinza, "transcrevendo
  de ... a ..."), sem esperar o trecho inteiro terminar.

Para saber **em ~1 minuto** o que aconteceu (processos relatados, votos, o que bateu com a
pauta e os filtros): Compartilhar > Termux > **5 (PROCESSOS)**. Usa a legenda automática do
YouTube e abre o painel com tudo; o painel fica aberto até você apertar Enter no Termux.
(Se escolher AO VIVO num vídeo que já terminou, o TCE oferece essa opção.)

O resultado fica em `Download/TCE-Transcricoes/<título> - FIEL.txt`, assim:

```
TRANSCRIÇÃO AUTOMÁTICA - VÍDEO GRAVADO (versão fiel)

Título: 32ª SESSÃO ORDINÁRIA DO PLENO - 04/11/2026
Canal:  TCEMA.OFICIAL
Link:   https://www.youtube.com/watch?v=...
...
========================================================================

[00:00:12] Bom dia a todos. Havendo número legal, declaro aberta a sessão...
[00:01:05] Passamos à apreciação do processo...
```

### Comandos (se preferir digitar)

| Comando | Faz |
|---|---|
| `tce` | menu |
| `tce aovivo LINK` | live em tempo real |
| `tce gravada LINK` | transcrição integral fiel no celular |
| `tce rapida LINK` | integral com o modelo rápido (bem mais veloz, menos preciso) |
| `tce nuvem LINK` | integral na nuvem do GitHub |
| `tce nuvem fiel` | manda a última live gravada para a nuvem |
| `tce fiel` | versão fiel da última live gravada, no celular |
| `tce legenda LINK` | legenda do YouTube em TXT |
| `tce arquivo` | vídeo ou áudio que já está no celular: mostra os mais recentes para escolher pelo número (ou: arquivo > Compartilhar > Termux > EDIT) |
| `tce pauta [ARQUIVO]` | salva a pauta da sessão (aviso quando cada processo for citado); `tce pauta mostrar` / `apagar` |
| `tce filtro "TEXTO"` | aviso quando um processo relatado se encaixar (ex.: "contas de governo desaprovadas"); `tce filtro` mostra / `tce filtro apagar N` |
| `tce relatorias [TXT]` | processos relatados (início → fim) e voto do relator de um TXT pronto (`--filtro "..."`) |
| `tce palavra "TEXTO"` | aviso quando falarem uma palavra, nome ou número; `tce palavra` mostra / `tce palavra apagar N` |
| `tce perfil geral` / `tce perfil tce` | geral: audiências e qualquer vídeo (sem pauta/processos); tce: sessões do TCE |
| `tce analisar [TXT]` | procura as palavras (e no perfil tce, os processos) num TXT pronto e abre o painel |
| `tce painel` | abre de novo o texto ao vivo no navegador |
| `tce cookies` | usa a sua conta do YouTube (resolve "não é um robô" e "confirme sua idade") |
| `tce diagnostico` | testa cada jeito de acesso ao YouTube neste celular |
| `tce velocidade` | mede quanto tempo cada modelo leva neste celular e grava o número de núcleos mais rápido |
| `tce celular` | passo a passo (uma vez) para o Android não fechar o Termux no meio da sessão |
| `tce continuar` | a transcrição parou no meio (Android fechou, bateria, queda)? segue de onde parou |
| `tce atualizar` | atualiza (rode se o YouTube começar a dar erro) |
| `tce ajuda` | todos os comandos |

Interrompeu no meio (Ctrl+C, bateria, Android fechou)? Rode `tce continuar` (ou **o mesmo
comando de novo**): ele continua de onde parou, sem repetir texto. Se o Android fechou o
Termux sem avisar, na próxima vez que você abrir o `tce` ele avisa o horário em que parou e
oferece **C) CONTINUAR** no menu.

**Para o Android não fechar o Termux** (`[Process completed (signal 9)]`): rode `tce celular`
uma vez. Ele mostra o passo certo para a versão do seu Android (no 14 ou mais novo, uma chave
nas Opções do desenvolvedor; no 12 e 13, um comando pela depuração sem fio, que ele mesmo
roda) e abre a tela da bateria para deixar o Termux **sem restrições**. Se o Android ainda
assim derrubar o Whisper no meio, o Taqui tenta de novo sozinho com menos núcleos, sem
perder o que já foi transcrito.

## Quanto tempo leva

Depende do celular; rode `tce velocidade` para ver os números do seu. Referência:

- **LEGENDA**: segundos. As sessões do canal do TCE-MA têm legenda automática em
  português (com pontuação razoável); é o jeito mais rápido de ter o texto inteiro.
- **AO VIVO** (modelo `small`): no teste automático dentro do Termux (processador ARM
  de 4 núcleos) rodou a 3x o tempo real, ou seja, sobra folga para acompanhar a live.
  Se o seu celular não der conta, o instalador troca sozinho para o `base`; e se durante a
  live o atraso passar de 2,5 minutos em dois blocos seguidos, o Taqui passa sozinho para o
  modelo `base` (mais rápido) e anota no TXT a partir de quando. O áudio continua gravado
  inteiro para a versão fiel.
- **Núcleos**: `tce velocidade` testa 2, 4, 6 e 8 núcleos e grava o mais rápido (em celular,
  usar todos os núcleos às vezes é mais lento, porque os núcleos econômicos atrasam os rápidos).
- **FIEL no celular** (modelo `turbo`): bem mais pesado que o `small`; em celular
  intermediário, algo entre 1x e 3x a duração da sessão (4 h de sessão podem levar a
  noite). Deixe na tomada, ou use a **NUVEM**, ou a opção **RÁPIDA** (`small`, que no
  teste ficou bom em português e roda ~2,5x mais rápido que o tempo real).
- **Mac**: no chip Apple o whisper.cpp pode usar a GPU (Metal); o instalador mede a GPU e o
  processador e fica com o mais rápido. No teste automático num Mac virtual do GitHub (chip
  M1 com só 3 núcleos), 3 min de áudio com o modelo `small` ficaram prontos em 34 s (5x o
  tempo real). Rode `tce velocidade` para ver os números do seu Mac.
- **NUVEM**: a sessão é dividida em até 16 partes transcritas ao mesmo tempo com o
  modelo grande. No teste, 30 min de áudio em 3 partes ficaram prontos em 22 min
  (já contando a primeira compilação); cada máquina faz ~0,6x o tempo real, então
  4 h de sessão em 16 partes devem ficar prontas em cerca de 30 minutos.
- **Avisos e painel não pesam**: medido na 35ª sessão (532 blocos), pauta, filtros,
  palavras e assuntos gastam milésimos de segundo por bloco; quem demora é o Whisper.
  O painel com as 4 h de texto, num celular simulado 4x mais lento, abre em ~1 s, cada
  trecho novo entra em menos de 0,2 s e a busca responde em menos de 0,5 s.
- **Por que whisper.cpp**: nos testes publicados ele é mais rápido que o faster-whisper
  em processador ARM, e roda no Termux (o faster-whisper não tem versão para ele). Ele é
  compilado no próprio aparelho (usa as instruções do seu processador), com modelos comprimidos (q8_0/q5_0),
  detector de voz para pular o silêncio e, ao vivo, decodificação rápida (`-bs 1`) em
  blocos de até 28 s (uma passada do modelo por bloco).

## Nuvem do GitHub (opcional, uma vez só)

O YouTube bloqueia downloads feitos pelos servidores do GitHub, então o celular baixa
o áudio (leve, ~60 MB para 4 h), manda para o GitHub, as máquinas do GitHub Actions
transcrevem e o TXT volta sozinho para a pasta Download.

1. Pelo navegador do celular, crie um token em
   <https://github.com/settings/personal-access-tokens/new>:
   - *Repository access*: **Only select repositories** > `TCETranscritor`
   - *Permissions*: **Actions: Read and write** e **Contents: Read and write**
2. No Termux: `tce nuvem-configurar` e cole o token.

Grátis e sem limite de minutos porque o repositório é **público**, o que também
significa que os TXT gerados pela nuvem (pasta `transcricoes/`) ficam visíveis
para quem abrir o repositório. As sessões do TCE já são públicas. Para algo
sigiloso, use a transcrição no celular, que não sai do aparelho.

Também dá para rodar pela aba **Actions** > **Transcrever na nuvem** > *Run workflow*,
colando um link direto de arquivo de áudio.

## Conta do YouTube (robô e idade)

Sem conta, às vezes o YouTube responde "Sign in to confirm you're not a bot" (desconfia
da conexão) ou "Sign in to confirm your age". O TCE já tenta sozinho outros jeitos de acesso
e atualiza o yt-dlp, mas o que resolve **de vez** é usar uma conta (uma vez só):

1. Instale o **Firefox** no celular e, nele, a extensão **cookies.txt**
   (menu > Extensões). Nas configurações da extensão, permita usar em **abas privativas**.
2. Abra uma **aba privativa**, entre em youtube.com e faça login com uma conta **maior de
   18 anos** (de preferência uma conta secundária, só para isto).
3. Toque na extensão > **Export** > *Current site*: o `cookies.txt` vai para a pasta Download.
4. **Feche a aba privativa** (assim o YouTube não troca os cookies) e rode `tce cookies`.

O TCE guarda **só os cookies do YouTube**, num arquivo que só você lê
(`~/.config/tce/cookies.txt`), oferece apagar o arquivo exportado (ele tem os cookies de
todos os sites) e testa o acesso na hora. No computador é igual, numa janela anônima, com a
extensão *Get cookies.txt LOCALLY*. Se um dia o erro voltar, exporte de novo. Para tirar:
`tce cookies apagar`.

**Live já rodando e o YouTube pediu idade?** Não pare nada: abra outra sessão do Termux
(deslize da esquerda > *NEW SESSION*) e rode `tce cookies`. A gravação que está tentando
conectar passa a usar a conta sozinha, na próxima tentativa.

## Limites reais

- É transcrição automática: pode errar nomes próprios, números de processo e termos
  raros. **Confira no vídeo os trechos que for citar.** Não identifica quem está
  falando. Dá para melhorar nomes colocando-os em `PROMPT=` na configuração.
- Se você começar o AO VIVO depois que a sessão já começou, o início fica de fora.
  Para a sessão inteira, use `tce gravada LINK` depois que a live terminar.
- Logo depois que uma live termina, o YouTube passa algumas horas processando o vídeo
  e o download pode vir incompleto. Nesse intervalo, use `tce fiel` (a gravação feita
  pelo celular) ou espere.
- O YouTube muda com frequência; se começar a dar erro, `tce atualizar`.

## Solução de problemas

| Problema | Solução |
|---|---|
| `Sign in to confirm you're not a bot` ou `confirm your age` | o TCE já insiste sozinho; para resolver de vez, `tce cookies` ([Conta do YouTube](#conta-do-youtube-robô-e-idade)). Também ajuda trocar Wi-Fi/dados móveis |
| O painel não abriu | `tce painel` (ou digite `127.0.0.1:8765` no navegador) |
| O aviso da pauta não apareceu | `tce pauta mostrar` confere se a pauta está salva e se os números foram reconhecidos (formato `1234/2025`) |
| O filtro não avisou | `tce filtro` mostra como ele foi entendido; `tce relatorias` mostra o que foi identificado em cada processo do TXT |
| `Illegal instruction` ou erro estranho do whisper | `tce reparar` |
| `[Process completed (signal 9)]` ou o Termux fechou sozinho | `tce celular` (uma vez): desliga a trava do Android que fecha programas pesados e deixa a bateria do Termux **sem restrições**. Depois, `tce continuar`: segue de onde parou |
| Número de processo saiu errado | com a pauta salva (`tce pauta`), o Taqui corrige pelo número da pauta quando o ano ou o município confirmam; sem pauta, confira no vídeo |
| Não acho o TXT | `tce pasta` mostra onde está (normalmente Download/TCE-Transcricoes) |
| Qualquer outra coisa | `tce diagnostico` confere yt-dlp, YouTube, whisper e modelos (e se ajusta sozinho quando dá) |
| Celular fraco demais para o AO VIVO | na configuração (`~/.config/tce/config`) ponha `MODELO_AOVIVO="base"` |
| Mac: `zsh: command not found: tce` | abra uma janela **nova** do Terminal (ou rode `source ~/.zshrc`) |
| Mac: `Operation not permitted` ao salvar | Ajustes do Sistema > Privacidade e Segurança > Arquivos e Pastas > Terminal > ligue **Pasta Downloads** |

## Como funciona

`yt-dlp` (com `deno` para os desafios do YouTube) puxa só o áudio → `ffmpeg` converte
para 16 kHz mono → o áudio é cortado em blocos **nos pontos de silêncio** (não parte
palavras) → [whisper.cpp](https://github.com/ggml-org/whisper.cpp) v1.9.5 com detector
de voz Silero (evita texto inventado no silêncio) → o TXT é gravado e sincronizado no
disco a cada bloco, com um arquivo de estado para retomar.

Peças: Termux (GPLv3), yt-dlp (Unlicense), ffmpeg (LGPL/GPL), whisper.cpp e modelos
Whisper (MIT). O código deste repositório está em `tce/motor.py` (motor), `tce/tce`
(comando e menu) e `instalar.sh`; os testes rodam a cada mudança em
`.github/workflows/teste.yml`, inclusive dentro de um Termux aarch64.
