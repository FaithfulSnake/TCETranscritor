// Abre o painel no Chromium (tela de celular) e confere o que aparece. Chamado por testes/navegador.py.
const { chromium, devices } = require('playwright');
const urls = JSON.parse(process.argv[2]);
const telas = process.env.NAVEGADOR_TELAS || '';
let falhas = 0;
function checar(desc, cond, detalhe) {
  if (cond) console.log('  OK    ' + desc);
  else { console.log('  FALHA ' + desc + (detalhe !== undefined ? '  -> ' + JSON.stringify(detalhe) : '')); falhas++; }
}
// O YouTube de verdade fica fora do teste: a API do player é fingida (o vídeo com "bloq" no
// código dá o erro 150, como o canal do TCE-MA) e qualquer outra página dele vem em branco.
const API_FALSA = `window.YT = {Player: function (id, o) {
  const alvo = document.getElementById(id), f = document.createElement('iframe');
  f.id = id; f.src = 'about:blank'; f.dataset.falso = o.videoId; alvo.replaceWith(f);
  this.seekTo = t => { window.__seek = t; }; this.playVideo = () => {};
  if (/bloq/.test(o.videoId)) setTimeout(() => o.events.onError({ data: 150 }), 300);
}};
setTimeout(() => window.onYouTubeIframeAPIReady && window.onYouTubeIframeAPIReady(), 10);`;
async function youtubeFalso(ctx) {
  await ctx.route(/^https:\/\/www\.youtube\.com\//, r => r.request().url().includes('/iframe_api')
    ? r.fulfill({ contentType: 'text/javascript', body: API_FALSA })
    : r.fulfill({ contentType: 'text/html', body: '<p>YouTube</p>' }));
}
async function abrir(b, url) {
  const ctx = await b.newContext({ ...devices['Pixel 7'] });
  await youtubeFalso(ctx);
  const pg = await ctx.newPage();
  const erros = [];
  pg.on('pageerror', e => erros.push(String(e)));
  // "Failed to load resource" do console não diz qual arquivo: o endereço vem pelo 'response'
  pg.on('console', msg => { if (msg.type() === 'error' && !/^Failed to load resource/.test(msg.text())) erros.push(msg.text()); });
  pg.on('response', r => { if (r.status() >= 400) erros.push(r.status() + ' ' + r.url()); });
  await pg.goto(url);
  return { pg, erros };
}
// o que de fato aparece na tela (não só o atributo hidden, que o CSS pode desobedecer)
const visivel = (pg, sel) => pg.isVisible(sel).catch(() => false);
const conta = (pg, sel) => pg.$$eval(sel, els => els.length);

// sessão de 4 h no celular: abre rápido, cada trecho novo entra sem travar, a busca responde
async function sessaoLonga(b) {
  console.log('== sessão de ~4 h de verdade (35ª) num celular 4x mais lento');
  const ctx = await b.newContext({ ...devices['Pixel 7'] });
  await youtubeFalso(ctx);
  const pg = await ctx.newPage();
  const cdp = await ctx.newCDPSession(pg);
  await cdp.send('Emulation.setCPUThrottlingRate', { rate: 4 });
  await pg.addInitScript(() => {
    window.__lt = [];
    try { new PerformanceObserver(l => l.getEntries().forEach(e => window.__lt.push(Math.round(e.duration))))
      .observe({ type: 'longtask', buffered: true }); } catch (e) {}
  });
  const erros = [];
  pg.on('pageerror', e => erros.push(String(e)));
  pg.on('console', msg => { if (msg.type() === 'error' && !/^Failed to load resource/.test(msg.text())) erros.push(msg.text()); });
  pg.on('response', r => { if (r.status() >= 400) erros.push(r.status() + ' ' + r.url()); });
  const qtd = () => pg.$$eval('.par:not(.aviso)', els => els.length);
  const t0 = Date.now();
  await pg.goto(urls.longa);
  await pg.waitForFunction(n => document.querySelectorAll('.par:not(.aviso)').length >= n, urls.n0, { timeout: 60000 }).catch(() => {});
  const carga = Date.now() - t0;
  checar(`abre as ${urls.n0} falas já transcritas em menos de 6 s (levou ${(carga / 1000).toFixed(1)} s)`, carga < 6000 && await qtd() >= urls.n0, await qtd());
  await pg.waitForTimeout(1500);
  const procs = await pg.$$eval('.procIni', els => els.length);
  checar(`faixas dos processos desenhadas (${procs})`, procs >= 10, procs);
  await pg.evaluate(() => { window.__lt = []; });
  require('fs').writeFileSync(urls.sinal, '1');
  const t1 = Date.now();
  await pg.waitForFunction(n => document.querySelectorAll('.par:not(.aviso)').length >= n, urls.total, { timeout: 90000 }).catch(() => {});
  await pg.waitForTimeout(1500);
  const lt = await pg.evaluate(() => window.__lt);
  const pior = lt.length ? Math.max(...lt) : 0;
  checar(`os ${urls.total - urls.n0} trechos novos chegaram (${((Date.now() - t1) / 1000).toFixed(0)} s)`, await qtd() === urls.total, await qtd());
  // limite folgado para as máquinas do GitHub; um erro de lentidão de verdade dá vários segundos
  checar(`cada trecho novo entra sem travar a tela (pior travada: ${pior} ms; limite 800)`, pior < 800, lt);
  const t2 = Date.now();
  await pg.fill('#busca', 'multa');
  await pg.waitForFunction(() => [...document.querySelectorAll('.par:not(.aviso)')].some(e => e.hidden), null, { timeout: 10000 }).catch(() => {});
  const busca = Date.now() - t2;
  checar(`busca em 4 h de texto responde em menos de 1,5 s (levou ${busca} ms)`, busca < 1500, busca);
  await pg.fill('#busca', '');
  await pg.waitForTimeout(800);
  checar('sem erro de JavaScript', erros.length === 0, erros);
  if (telas) await pg.screenshot({ path: telas + '/painel-sessao-longa.png' });
  await ctx.close();
}

// o vídeo junto com o texto, também quando o canal não deixa tocar fora do YouTube
async function testaVideo(b) {
  console.log('== vídeo: player do YouTube quando o canal deixa');
  const l = await abrir(b, urls.live);
  await l.pg.waitForTimeout(1500);
  checar('live comum: player do YouTube no alto', await conta(l.pg, '#caixa iframe[data-falso="falso123"]') === 1);
  await l.pg.context().close();

  if (urls.vtaqui) {
    console.log('== vídeo: canal que não deixa tocar fora do YouTube (como o TCE-MA) -> a live pelo Taqui');
    const { pg, erros } = await abrir(b, urls.vtaqui);
    await pg.waitForSelector('#vAssistir', { timeout: 15000 }).catch(() => {});
    checar('em vez da tela preta: aviso curto e botão "Assistir a live aqui"', await visivel(pg, '#vAssistir'),
      await pg.textContent('#caixa'));
    checar('o aviso diz que o canal bloqueia e que o Taqui mostra a live', /não deixa.*Taqui mostra a live/.test(await pg.textContent('#caixa')));
    checar('e o link para o app do YouTube', await pg.getAttribute('#caixa a.vLink', 'href') === 'https://www.youtube.com/watch?v=bloq0000001');
    if (telas) await pg.screenshot({ path: telas + '/video-bloqueado.png' });
    const h264 = await pg.evaluate(() => document.createElement('video').canPlayType('video/mp4; codecs="avc1.42E01E, mp4a.40.2"'));
    if (!h264) {
      console.log('  (tocar o vídeo: PULADO, este Chromium não toca H.264; no celular o Chrome toca)');
      await pg.context().close();
      return testaVideoErros(b);
    }
    await pg.click('#vAssistir');
    const tocou = await pg.waitForFunction(() => { const v = document.querySelector('#vTaqui'); return v && v.currentTime > 1.5; },
      null, { timeout: 45000 }).then(() => true).catch(() => false);
    checar('a live toca no painel (vídeo pelo Taqui)', tocou, await pg.$eval('#vTaqui', v => ({ t: v.currentTime, rs: v.readyState, err: v.error && v.error.code })).catch(e => String(e)));
    checar('com imagem de verdade (320x180)', await pg.$eval('#vTaqui', v => v.videoWidth).catch(() => 0) === 320);
    checar('e o texto continua aparecendo embaixo', await conta(pg, '.par:not(.aviso)') === 1);
    if (telas) await pg.screenshot({ path: telas + '/video-pelo-taqui.png' });
    checar('botão "janela flutuante" aparece', await visivel(pg, '#vPip'));
    await pg.click('#vPip'); await pg.waitForTimeout(1000);
    checar('janela flutuante: o vídeo sai do painel e flutua', await pg.evaluate(() => document.pictureInPictureElement
      && document.pictureInPictureElement.id === 'vTaqui'));
    const altPip = await pg.$eval('#video', d => d.getBoundingClientRect().height);
    checar('e o espaço do vídeo no painel encolhe (sobra tela para o texto)', altPip < 80, altPip);
    if (telas) await pg.screenshot({ path: telas + '/video-flutuando.png' });
    await pg.click('#vPip'); await pg.waitForTimeout(800);
    checar('"trazer de volta" devolve o vídeo ao painel', await pg.evaluate(() => !document.pictureInPictureElement));
    await pg.click('#btVideo'); await pg.waitForTimeout(500);
    checar('botão Vídeo esconde e desliga o vídeo', !(await visivel(pg, '#video')) && await conta(pg, '#vTaqui') === 0);
    checar('sem erro de JavaScript', erros.length === 0, erros);
    await pg.context().close();
  }

  if (urls.vlivre) {
    console.log('== vídeo: canal que deixa -> player do YouTube, e o botão "ver pelo Taqui" também');
    const { pg, erros } = await abrir(b, urls.vlivre);
    await pg.waitForSelector('#caixa iframe[data-falso="livre000001"]', { timeout: 15000 }).catch(() => {});
    checar('player do YouTube no alto', await conta(pg, '#caixa iframe[data-falso="livre000001"]') === 1);
    checar('botão "ver pelo Taqui" aparece', await visivel(pg, '#vOutro'));
    await pg.click('#vOutro');
    const tocou = await pg.waitForFunction(() => { const v = document.querySelector('#vTaqui'); return v && v.currentTime > 1; },
      null, { timeout: 45000 }).then(() => true).catch(() => false);
    checar('troca para o vídeo pelo Taqui e toca', tocou && await conta(pg, '#caixa iframe') === 0);
    checar('sem erro de JavaScript', erros.length === 0, erros);
    await pg.context().close();
  }
  return testaVideoErros(b);
}

async function testaVideoErros(b) {
  console.log('== vídeo: player do YouTube dá erro -> cartão com "Abrir no YouTube"');
  const e = await abrir(b, urls.verro);
  await e.pg.waitForSelector('.vAviso', { timeout: 15000 }).catch(() => {});
  checar('erro do player vira aviso curto (não fica a tela preta)', /não deixa este vídeo tocar fora do YouTube/.test(await e.pg.textContent('#caixa')),
    await e.pg.textContent('#caixa'));
  checar('botão Abrir no YouTube', await e.pg.getAttribute('#caixa a.vBotao', 'href') === 'https://www.youtube.com/watch?v=bloq0000002');
  const alt = await e.pg.$eval('#video', d => d.getBoundingClientRect().height);
  checar('o aviso ocupa pouco espaço (menos de 1/4 da tela)', alt < 230, alt);
  checar('sem erro de JavaScript', e.erros.length === 0, e.erros);
  await e.pg.context().close();

  console.log('== vídeo gravado de canal que bloqueia: tocar no horário abre o vídeo naquele ponto');
  const g = await abrir(b, urls.vgravada);
  await g.pg.waitForSelector('.vAviso', { timeout: 15000 }).catch(() => {});
  checar('aviso explica que dá para tocar no horário', /horário de um trecho/.test(await g.pg.textContent('#caixa')), await g.pg.textContent('#caixa'));
  // aba nova pelo contexto: com "noopener" o Chrome de verdade não a liga à página como 'popup'
  const [aba] = await Promise.all([g.pg.context().waitForEvent('page', { timeout: 10000 }).catch(() => null),
    g.pg.click('.par:nth-of-type(2) > time')]);
  if (aba) await aba.waitForURL(/youtube\.com/, { timeout: 10000 }).catch(() => {});
  const end = aba ? aba.url() : '';
  checar('tocar em 00:01:00 abre o YouTube em 60 s', /watch\?v=gravad00001&t=60s/.test(end), end);
  checar('sem erro de JavaScript', g.erros.length === 0, g.erros);
  await g.pg.context().close();
  return testaPrevia(b);
}

async function testaPrevia(b) {
  console.log('== vídeo gravado transcrevendo: o que está acontecendo e o texto saindo antes do trecho terminar');
  const { pg, erros } = await abrir(b, urls.vprevia);
  await pg.waitForSelector('#etapa:not(:empty)', { timeout: 15000 }).catch(() => {});
  checar('mostra que está procurando onde começa a fala', /procurando onde começa a fala/.test(await pg.textContent('#etapa')),
    await pg.textContent('#etapa'));
  checar('e não a mensagem de "o texto aparece aqui"', !(await visivel(pg, '#vazio')));
  require('fs').writeFileSync(urls.sinal_previa, '1');
  await pg.waitForFunction(() => document.querySelectorAll('#pvLinhas .pv').length === 2, null, { timeout: 15000 }).catch(() => {});
  checar('prévia: as falas aparecem enquanto o trecho é transcrito', await conta(pg, '#pvLinhas .pv') === 2);
  checar('com o horário e o texto', /00:04:12/.test(await pg.textContent('#pvLinhas')) && /aberta a sessão/.test(await pg.textContent('#pvLinhas')));
  checar('e o trecho pulado anotado no texto', /sem fala até 00:04:00/.test(await pg.textContent('#lista')));
  checar('etapa: transcrevendo de ... a ...', /transcrevendo de 00:04:00 a 00:04:30/.test(await pg.textContent('#etapa')));
  checar('e o alto da tela diz que está transcrevendo (não "esperando")', /Transcrevendo o primeiro trecho/.test(await pg.textContent('#situacao')),
    await pg.textContent('#situacao'));
  if (process.env.NAVEGADOR_TELAS) await pg.screenshot({ path: process.env.NAVEGADOR_TELAS + '/previa-andamento.png' }).catch(() => {});
  await pg.waitForFunction(() => document.querySelector('#previa').hidden, null, { timeout: 15000 }).catch(() => {});
  checar('quando o trecho termina, a prévia some e o texto final fica', await visivel(pg, '#previa') === false
    && await conta(pg, '.par:not(.aviso)') === 1);
  checar('selo mostra o andamento', /5%/.test(await pg.textContent('#selo')), await pg.textContent('#selo'));
  if (process.env.NAVEGADOR_TELAS) await pg.screenshot({ path: process.env.NAVEGADOR_TELAS + '/previa.png' }).catch(() => {});
  checar('sem erro de JavaScript', erros.length === 0, erros);
  await pg.context().close();
}

(async () => {
  // NAVEGADOR_CANAL=chrome: o Google Chrome instalado (toca H.264, como o do celular);
  // se não abrir, fica com o Chromium do Playwright
  let b = null;
  if (process.env.NAVEGADOR_CANAL) {
    b = await chromium.launch({ channel: process.env.NAVEGADOR_CANAL, headless: !process.env.NAVEGADOR_JANELA }).catch(e => {
      console.log('  (' + process.env.NAVEGADOR_CANAL + ' não abriu; uso o Chromium do Playwright)'); return null; });
  }
  if (!b) b = await chromium.launch();
  console.log('  navegador: ' + b.version());
  try {
    console.log('== painel de live do TCE: a página abre vazia e o texto vai chegando');
    const { pg, erros } = await abrir(b, urls.live);
    await pg.waitForTimeout(1500);
    checar('abre vazia, esperando o primeiro trecho', await visivel(pg, '#vazio'));
    require('fs').writeFileSync(urls.sinal_live, '1');   // agora o texto pode começar a chegar
    // enquanto o 2345/2025 é relatado, a faixa "em julgamento agora" fica no alto
    const agora = await pg.waitForFunction(() => {const a = document.querySelector('#agora');
      return a && !a.hidden && a.checkVisibility() && /2\.?345\/2025/.test(a.textContent) ? a.textContent : false},
      null, { timeout: 30000 }).then(h => h.jsonValue()).catch(() => '');
    checar('faixa "Em julgamento agora" com o processo da pauta', /Em julgamento agora · da sua pauta/.test(agora) && /desde 00:01:00/.test(agora), agora);
    if (telas && agora) await pg.screenshot({ path: telas + '/painel-live-agora.png' });
    await pg.waitForFunction(() => document.querySelectorAll('.par:not(.aviso)').length >= 7, null, { timeout: 30000 }).catch(() => {});
    await pg.waitForTimeout(2500);
    checar('os 7 trechos chegaram sozinhos', await conta(pg, '.par:not(.aviso)') === 7, await conta(pg, '.par:not(.aviso)'));
    checar('sem erro de JavaScript', erros.length === 0, erros);
    checar('selo de ao vivo (não ficou em "Conectando")', !/Conectando/.test(await pg.textContent('#situacao')), await pg.textContent('#situacao'));
    checar('botão Pauta aparece (sessão do TCE)', await visivel(pg, '#btPauta'));
    checar('aviso grande no alto', await visivel(pg, '#alerta'), await pg.textContent('#alerta'));
    const faixas = await pg.$$eval('.procIni', els => els.map(e => e.textContent));
    checar('faixa de início de cada processo (#1 e #2)', faixas.length >= 2 && /#1/.test(faixas[0]) && /2\.?345\/2025/.test(faixas[0]), faixas);
    checar('faixa com a decisão', faixas.some(f => /Decisão: .*(desaprova|irregular)/i.test(f)), faixas);
    checar('fim do processo marcado no texto', await conta(pg, '.procFim') >= 1);
    checar('palavra "Bacabal" grifada no texto', await conta(pg, 'mark.pal') >= 1);
    checar('número de achados no botão Filtros', await visivel(pg, '#nFiltros'));
    checar('faixa "em julgamento" some depois da proclamação', !(await visivel(pg, '#agora')), await pg.textContent('#agora'));
    await pg.click('#btPauta'); await pg.waitForTimeout(600);
    const pautaTxt = await pg.textContent('#pautaLista');
    checar('Pauta: situação de cada processo (julgado com o voto, aguardando)',
      /2\.?345\/2025\s*Desaprova/.test(pautaTxt) && /4\.?517\/2025\s*Irregular/i.test(pautaTxt) && /9\.?999\/2025\s*aguardando/.test(pautaTxt), pautaTxt);
    checar('Pauta: resumo no alto (2 julgados, 2 aguardando)', /2 julgado\(s\)/.test(pautaTxt) && /2 aguardando/.test(pautaTxt), pautaTxt.slice(0, 200));
    if (telas) await pg.screenshot({ path: telas + '/painel-live-pauta.png' });
    await pg.click('#folhaPauta [data-fecha]'); await pg.waitForTimeout(300);
    await pg.click('#btFiltros'); await pg.waitForTimeout(600);
    checar('Filtros: processos relatados listados', await conta(pg, '#relLista > *') >= 2, await conta(pg, '#relLista > *'));
    checar('Filtros: a palavra e onde foi falada', /1 vez/.test(await pg.textContent('#palavrasLista')), await pg.textContent('#palavrasLista'));
    checar('Filtros: seção do TCE visível', await visivel(pg, '#secaoTCE'));
    if (telas) await pg.screenshot({ path: telas + '/painel-live-filtros.png' });
    await pg.click('#folhaFiltros [data-fecha]'); await pg.waitForTimeout(300);
    if (telas) await pg.screenshot({ path: telas + '/painel-live.png' });
    checar('ainda sem erro de JavaScript', erros.length === 0, erros);

    console.log('== painel de audiência pronta (perfil geral): palavras e assuntos');
    const a = await abrir(b, urls.audiencia);
    await a.pg.waitForTimeout(2500);
    const p2 = a.pg;
    checar('o texto inteiro aparece (20 trechos)', await conta(p2, '.par:not(.aviso)') === 20, await conta(p2, '.par:not(.aviso)'));
    checar('sem erro de JavaScript', a.erros.length === 0, a.erros);
    checar('selo "concluído"', /conclu/i.test(await p2.textContent('#selo')), await p2.textContent('#selo'));
    checar('sem botão Pauta (não é sessão do TCE)', !(await visivel(p2, '#btPauta')));
    checar('sem botão Vídeo (arquivo sem vídeo)', !(await visivel(p2, '#btVideo')));
    checar('3 marcadores de assunto no texto', await conta(p2, '.assIni') === 3, await p2.$$eval('.assIni', els => els.map(e => e.textContent)));
    checar('marcador com início → fim e palavras', /A2 · 00:0[12]:\d\d → 00:0[34]:\d\d · .*(caminhão|rodovia|acidente)/.test((await p2.$$eval('.assIni', els => els.map(e => e.textContent)))[1] || ''),
      (await p2.$$eval('.assIni', els => els.map(e => e.textContent)))[1]);
    const grifos = await conta(p2, 'mark.pal');
    checar('palavras grifadas (licitação, Joaquim Sousa)', grifos >= 3, grifos);
    await p2.click('#btFiltros'); await p2.waitForTimeout(600);
    checar('Filtros: sem a parte do TCE', !(await visivel(p2, '#secaoTCE')));
    checar('Filtros: lista de assuntos com 3', await visivel(p2, '#secaoAssuntos') && await conta(p2, '#assLista .filtro') === 3);
    await p2.fill('#palavraTexto', 'perícia'); await p2.click('#palavraAdd');
    await p2.waitForFunction(() => document.querySelectorAll('#palavrasLista .filtro.pal').length === 3, null, { timeout: 30000 }).catch(() => {});
    await p2.waitForTimeout(800);
    checar('palavra nova pelo painel entra na lista', await conta(p2, '#palavrasLista .filtro.pal') === 3, await p2.textContent('#palavrasLista'));
    checar('e já acha no que foi falado', /perícia[\s\S]*vez/.test(await p2.textContent('#palavrasLista')), await p2.textContent('#palavrasLista'));
    if (telas) await p2.screenshot({ path: telas + '/painel-audiencia-filtros.png' });
    await p2.click('#folhaFiltros [data-fecha]'); await p2.waitForTimeout(400);
    checar('e fica grifada no texto', await conta(p2, 'mark.pal') > grifos, await conta(p2, 'mark.pal'));
    await p2.fill('#busca', 'rodovia'); await p2.waitForTimeout(500);
    const vis = await p2.$$eval('.par:not(.aviso)', els => els.filter(e => e.checkVisibility()).length);
    checar('busca mostra só os trechos com a palavra', vis > 0 && vis < 20, vis);
    await p2.fill('#busca', ''); await p2.waitForTimeout(400);
    checar('limpar a busca volta tudo e os marcadores de assunto', await conta(p2, '.assIni') === 3);
    if (telas) await p2.screenshot({ path: telas + '/painel-audiencia.png' });
    checar('ainda sem erro de JavaScript', a.erros.length === 0, a.erros);
    if (urls.longa) await sessaoLonga(b);
    await testaVideo(b);
  } catch (e) {
    console.log('  FALHA erro no teste: ' + e);
    falhas++;
  }
  await b.close();
  console.log(falhas ? 'FALHAS NO NAVEGADOR: ' + falhas : 'PAINEL NO NAVEGADOR: TUDO OK');
  process.exit(falhas ? 1 : 0);
})();
