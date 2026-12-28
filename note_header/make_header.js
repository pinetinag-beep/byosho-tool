// note の連載「病院の届出の変化」のヘッダー画像（1280×670px）を作る。毎月同じ画像（header.png）を使う。
//   準備: npm i @fontsource/zen-kaku-gothic-new （どこか別のフォルダで）
//   実行: node make_header.js <node_modules のあるフォルダ>
const {chromium} = require('playwright'), path = require('path');
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({viewport: {width: 1280, height: 670}, deviceScaleFactor: 1});
  await p.goto('file://' + path.join(__dirname, 'header.html'));
  for (const w of [700, 900])
    await p.evaluate(h => new Promise((ok, ng) => { const l = document.createElement('link');
      l.rel = 'stylesheet'; l.href = h; l.onload = ok; l.onerror = () => ng(new Error('書体が見つからない: ' + h)); document.head.append(l); }),
      'file://' + path.resolve(process.argv[2], 'node_modules/@fontsource/zen-kaku-gothic-new', w + '.css'));
  await p.evaluate(() => document.fonts.ready);
  await p.screenshot({path: path.join(__dirname, 'header.png')});
  await b.close();
})().catch(e => { console.error(e.message); process.exit(1); });
