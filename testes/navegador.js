// Abre o painel no Chromium (tela de celular) e confere o que aparece. Chamado por testes/navegador.py.
const { chromium, devices } = require('playwright');
const urls = JSON.parse(process.argv[2]);
const telas = process.env.NAVEGADOR_TELAS || '';
let falhas = 0;
function checar(desc, cond, detalhe) {
  if (cond) console.log('  OK    ' + desc);
  else { console.log('  FALHA ' + desc + (detalhe !== undefined ? '  -> ' + JSON.stringify(detalhe) : '')); falhas++; }
}
async function abrir(b, url) {
  const ctx = await b.newContext({ ...devices['Pixel 7'] });
  const pg = await ctx.newPage();
  const erros = [];
  pg.on('pageerror', e => erros.push(String(e)));
  pg.on('console', msg => { if (msg.type() === 'error') erros.push(msg.text()); });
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
  pg.on('console', msg => { if (msg.type() === 'error') erros.push(msg.text()); });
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

(async () => {
  const b = await chromium.launch();
  try {
    console.log('== painel de live do TCE: a página abre vazia e o texto vai chegando');
    const { pg, erros } = await abrir(b, urls.live);
    await pg.waitForTimeout(1500);
    checar('abre vazia, esperando o primeiro trecho', await visivel(pg, '#vazio'));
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
  } catch (e) {
    console.log('  FALHA erro no teste: ' + e);
    falhas++;
  }
  await b.close();
  console.log(falhas ? 'FALHAS NO NAVEGADOR: ' + falhas : 'PAINEL NO NAVEGADOR: TUDO OK');
  process.exit(falhas ? 1 : 0);
})();
