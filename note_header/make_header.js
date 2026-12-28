// note の毎月の記事のヘッダー画像（1280×670px）を作る。
//   準備: npm i @fontsource/zen-kaku-gothic-new （どこか別のフォルダで）
//   実行: node make_header.js 2026-12.json 出力.png <node_modules のあるフォルダ>
// 下の列は1マス＝1医療機関。num が総数、hit が白くする数（cap で説明する）。100を超える時はマスを出さない。
const {chromium} = require('playwright'), fs = require('fs'), path = require('path');
(async () => {
  const [json, out, fontRoot] = process.argv.slice(2);
  const d = JSON.parse(fs.readFileSync(json, 'utf8'));
  if (!(d.hit >= 0 && d.hit <= d.num)) throw new Error('hit は 0〜num にする');
  if (!Number.isInteger(d.no)) throw new Error('no（連載の回）を書く');
  const b = await chromium.launch();
  const p = await b.newPage({viewport: {width: 1280, height: 670}, deviceScaleFactor: 1});
  await p.goto('file://' + path.join(__dirname, 'header.html'));
  for (const w of [700, 900])
    await p.evaluate(h => new Promise((ok, ng) => { const l = document.createElement('link');
      l.rel = 'stylesheet'; l.href = h; l.onload = ok; l.onerror = () => ng(new Error('書体が見つからない: ' + h)); document.head.append(l); }),
      'file://' + path.resolve(fontRoot, 'node_modules/@fontsource/zen-kaku-gothic-new', w + '.css'));
  const over = await p.evaluate(async d => {
    const $ = id => document.getElementById(id);
    $('no').textContent = `連載 第${d.no}回`;
    for (const k of ['series', 'period', 'num', 'cap']) $(k).textContent = d[k];
    d.msg.forEach((t, i) => { if (i) $('msg').append(document.createElement('br')); $('msg').append(t); });
    if (d.num <= 100) for (let i = 0; i < d.num; i++) { const c = document.createElement('i'); if (i < d.hit) c.className = 'on'; $('cells').append(c); }
    await document.fonts.ready;
    return $('msg').getBoundingClientRect().right > 1208 || document.documentElement.scrollHeight > 670;
  }, d);
  if (over) console.warn('文字が枠からはみ出している。msg を短くする');
  await p.screenshot({path: out});
  await b.close();
})().catch(e => { console.error(e.message); process.exit(1); });
