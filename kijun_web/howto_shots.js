// 使い方（/guide/howto/…）の画面写真を撮る。番号の印（①②…）を画面に重ねてから撮る。
// 直接は使わず make_howto_shots.py から呼ぶ（PNGをここで撮り、WebPにして static/howto/ に置く）。
//   node howto_shots.js <サイトのURL> <PNGの出力先>
// 画面の形が変わったら撮り直す。番号は各ページの手順（howto_*.html の <li data-n>）と合わせること。
const { chromium } = require("playwright");

const BASE = process.argv[2] || "http://localhost:8765";
const OUT = process.argv[3] || ".";
const W = 1120, H = 1400;

// 番号の印。ring＝要素を囲む枠、n＝番号（左上に丸）。座標は画面（viewport）基準で fixed に置く
async function mark(page, marks) {
  await page.evaluate((marks) => {
    const st = document.createElement("style");
    st.id = "hw-style";
    st.textContent = `
      .hw-ring{position:fixed;z-index:99998;border:3px solid var(--ink);border-radius:8px;pointer-events:none;
        box-shadow:0 0 0 3px rgba(255,255,255,.85)}
      .hw-n{position:fixed;z-index:99999;width:30px;height:30px;border-radius:50%;background:var(--ink);color:#fff;
        font:700 17px/30px system-ui,sans-serif;text-align:center;box-shadow:0 0 0 3px #fff;pointer-events:none}`;
    document.head.appendChild(st);
    for (const m of marks) {
      const el = typeof m.sel === "string" ? document.querySelectorAll(m.sel)[m.i || 0] : null;
      if (!el) throw new Error("見つからない: " + m.sel);
      // text: true＝要素の幅ではなく中の文字の範囲を囲む（横いっぱいの段落の一部だけを示す時）
      let r = el.getBoundingClientRect();
      if (m.text) { const rg = document.createRange(); rg.selectNodeContents(el); r = rg.getBoundingClientRect(); }
      const p = m.pad ?? 5;
      const ring = document.createElement("div");
      ring.className = "hw-ring hw";
      Object.assign(ring.style, { left: r.left - p + "px", top: r.top - p + "px", width: r.width + 2 * p + "px", height: r.height + 2 * p + "px" });
      document.body.appendChild(ring);
      const b = document.createElement("div");
      b.className = "hw-n hw"; b.textContent = m.n;
      // side: l＝左上の角（既定） r＝右上の角 lo＝左の外・縦の中央 ro＝右の外・縦の中央 t＝上の外・横の中央
      const s = m.side || "l", mid = r.top + r.height / 2 - 15;
      const pos = { l: [r.left - p - 15, r.top - p - 15], r: [r.right + p - 15, r.top - p - 15],
        lo: [r.left - p - 36, mid], ro: [r.right + p + 6, mid], t: [r.left + r.width / 2 - 15, r.top - p - 36] }[s];
      Object.assign(b.style, { left: Math.max(2, pos[0]) + "px", top: Math.max(2, pos[1]) + "px" });
      document.body.appendChild(b);
    }
  }, marks);
}

async function unmark(page) {
  await page.evaluate(() => document.querySelectorAll(".hw, #hw-style").forEach((e) => e.remove()));
}

// 要素 sel の上端を画面の上から top px の位置に合わせる
async function scrollTo(page, sel, top = 90, i = 0) {
  await page.evaluate(([sel, top, i]) => {
    const el = document.querySelectorAll(sel)[i];
    if (!el) throw new Error("見つからない: " + sel);
    window.scrollTo(0, el.getBoundingClientRect().top + window.scrollY - top);
  }, [sel, top, i]);
  await page.waitForTimeout(250);
}

// 画面の y0〜y1（画面基準）を撮る。横は本文の幅
async function shot(page, name, from, to, pad = 24, padB = pad) {
  const box = await page.evaluate(([from, to, pad, padB]) => {
    const r = (s) => { const [sel, i] = Array.isArray(s) ? s : [s, 0]; const all = document.querySelectorAll(sel);
      const el = all[Math.min(i, all.length - 1)];
      if (!el) throw new Error("見つからない: " + sel); return el.getBoundingClientRect(); };
    const main = document.querySelector("main.wrap") || document.body;
    const m = main.getBoundingClientRect();
    const y0 = Math.max(0, r(from).top - pad), y1 = Math.min(window.innerHeight, r(to).bottom + padB);
    return { x: Math.max(0, m.left - 8), y: y0, width: Math.min(window.innerWidth, m.width + 16), height: y1 - y0 };
  }, [from, to, pad, padB]);
  await page.screenshot({ path: `${OUT}/${name}.png`, clip: box });
  console.log("撮影", name, Math.round(box.width), "x", Math.round(box.height));
}

(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: W, height: H }, deviceScaleFactor: 1.5 });
  await ctx.addInitScript(() => { try { localStorage.setItem("ml_survey_v1", "closed"); localStorage.removeItem("yk-view"); } catch (e) {} });
  await ctx.route(/googlesyndication|googletagmanager|google-analytics/, (r) => r.abort());
  const page = await ctx.newPage();
  const go = async (path) => { await page.goto(BASE + path, { waitUntil: "networkidle" }); await page.waitForTimeout(300); };

  // ── 1. 条件でリストを作る（高知県・病院・地包ケア１あり・回１なし） ──
  await go("/");
  await page.check('input[name=pref][value="39"]');
  await page.waitForSelector("#area-box label");
  await page.check('input[name=ftype][value="病院"]');
  await scrollTo(page, "table.ct", 70);
  await mark(page, [
    { sel: 'label:has(> input[name=pref][value="39"])', n: 1 },
    { sel: "#area-box", n: 2, pad: 6 },
    { sel: 'label:has(> input[name=ftype][value="病院"])', n: 3 },
  ]);
  await shot(page, "list-1-area", "table.ct", 'label:has(> input[name=ftype][value="病院"])', 3, 16);
  await unmark(page);

  await scrollTo(page, "#ct-hosp", 140);
  await mark(page, [{ sel: "#ct-hosp tr", n: 4, i: 0 }, { sel: "#ct-hosp tr", n: 5, i: 3 }]);
  await shot(page, "list-2-hosp", ["h2.ct-h", 0], "#ct-hosp", 20);
  await unmark(page);

  await page.fill("#ct-filter", "地域包括");
  await page.waitForTimeout(200);
  await page.check('input[name=item][value="170"]');
  await scrollTo(page, ".ct-tools", 110);
  await mark(page, [{ sel: "#ct-filter", n: 11, side: "r" }, { sel: 'label:has(> input[value="170"])', n: 12, pad: 4, side: "r" }]);
  await shot(page, "list-3-find", ["h2.ct-h", 1], ["#ct-items tr[data-sec]:not([hidden])", 0], 20);
  await unmark(page);

  await page.fill("#ct-filter", "回復期リハ");
  await page.waitForTimeout(200);
  await page.check('input[name=item][value="165"]');
  await page.fill("#ct-filter", "");
  await page.dispatchEvent("#ct-filter", "input");
  await page.locator("#ct-chips .chip2", { hasText: "回１" }).locator('button[data-v="ex"]').click();
  const exI = await page.evaluate(() => [...document.querySelectorAll("#ct-chips .chip2")].findIndex((c) => c.textContent.includes("回１")));
  await page.waitForTimeout(200);
  await page.evaluate(() => window.scrollTo(0, document.querySelector("#ct-items").getBoundingClientRect().top + scrollY - 200));
  await page.waitForTimeout(200);
  await mark(page, [
    { sel: "#ct-chips .chip2", n: 13, i: exI },
    { sel: '#ct-bar button[type="submit"]', n: 14 },
  ]);
  await shot(page, "list-4-bar", "#ct-bar", "#ct-bar", 30);
  await unmark(page);

  await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('#ct-bar button[type="submit"]')]);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.waitForTimeout(200);
  await mark(page, [{ sel: ".cond-summary", n: 15, pad: 4 }, { sel: ".result-head .btn", n: 16 }]);
  await shot(page, "list-5-result", "h1", ["table.results tbody tr", 4], 20);
  await unmark(page);
  const listUrl = page.url().replace(BASE, "");

  // ── 1b. 病気・治療で探す（高知県・病院・PCIの多い順） ──
  await go("/");
  await page.check('input[name=pref][value="39"]');
  await page.waitForSelector("#area-box label");
  await page.check('input[name=ftype][value="病院"]');
  const dRow = "#ct-hosp tr:has(.add-dpc)", dq = "#ct-hosp .add-dpc-q", dSug = "#ct-hosp .add-dpc-sug li a";
  await scrollTo(page, dRow, 160);
  await page.fill(dq, "PCI");
  await page.waitForSelector(dSug);
  await page.waitForTimeout(300);
  await mark(page, [{ sel: dq, n: 6, side: "r" }, { sel: dSug, n: 7, pad: 2, side: "lo" }]);
  await shot(page, "list-dpc-1", dRow, "#ct-hosp .add-dpc-sug", 16);
  await unmark(page);

  await page.locator(dSug).first().dispatchEvent("mousedown");
  await page.waitForSelector("#ct-hosp .dpc-min");
  await page.evaluate(() => document.activeElement && document.activeElement.blur());
  await page.waitForTimeout(300);
  await scrollTo(page, dRow, 160);
  await mark(page, [{ sel: "#ct-hosp .add-dpc-chips .chip", n: 8, pad: 3 }]);
  await shot(page, "list-dpc-2", dRow, dRow, 16);
  await unmark(page);

  await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click('#ct-bar button[type="submit"]')]);
  await scrollTo(page, ".result-head", 90);
  const pciTh = await page.evaluate(() => [...document.querySelectorAll("table.results thead th")].findIndex((t) => t.textContent.includes("PCI")));
  await mark(page, [{ sel: ".sort-note", n: 9, pad: 7, text: true, side: "ro" }, { sel: "table.results thead th", n: 10, pad: 2, i: pciTh, side: "r" }]);
  await shot(page, "list-dpc-3", ".result-head", ["table.results tbody tr", 5], 8, 20);
  await unmark(page);

  // ── 2. 列を足す・並べ替える ──
  await go(listUrl);
  await page.click("details.add-cols > summary");
  await page.fill("#add-kijun-q", "緩和ケア病棟");
  await page.waitForSelector("#add-kijun-sug li a");
  await page.click("#add-kijun-sug li a");
  await page.waitForSelector("#add-kijun-chips .chip");
  for (const k of ["beds", "occ", "nurse"]) await page.check(`details.add-cols input[name=add][value="${k}"]`);
  await scrollTo(page, "details.add-cols", 120);
  await mark(page, [
    { sel: "fieldset.add-kijun", n: 1, pad: 3, side: "r" },
    { sel: "details.add-cols fieldset:not(.add-kijun)", n: 2, pad: 3, side: "r" },
    { sel: "p.add-cols-foot .btn", n: 3, pad: 2, side: "lo" },
  ]);
  await shot(page, "cols-1-add", "details.add-cols", "details.add-cols", 26);
  await unmark(page);

  await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click("p.add-cols-foot .btn")]);
  const th = page.locator("table.results thead a.sort", { hasText: "許可病床数" }).first();
  await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), th.click()]);
  await scrollTo(page, ".result-head", 90);
  await mark(page, [
    { sel: "table.results thead th[aria-sort]", n: 4, pad: 2 },
    { sel: "table.results thead th:last-child", n: 5, pad: 2, side: "r" },
    { sel: ".sort-note", n: 6, pad: 7, text: true, side: "ro" },
  ]);
  await shot(page, "cols-2-sort", ".result-head", ["table.results tbody tr", 7], 20);
  await unmark(page);

  // ── 3. 病院を調べる・比べる（近森病院） ──
  await go("/");
  await page.fill("#ct-q", "近森病院");
  await page.waitForSelector("#ct-sug li");
  await scrollTo(page, "#ct-q", 260);
  await mark(page, [{ sel: "#ct-q", n: 1 }, { sel: "#ct-sug li", n: 2, pad: 2 }]);
  await shot(page, "fac-1-find", ["table.ct tr", 3], "#ct-sug", 20);
  await unmark(page);

  await go("/facility/390110406");
  await page.evaluate(() => window.scrollTo(0, 0));
  await mark(page, [
    { sel: ".f-about", n: 3, pad: 4 },
    { sel: ".f-side .pdf-link", n: 4, pad: 3, side: "lo" },
    { sel: "nav.ftabs", n: 5, pad: 4 },
  ]);
  await shot(page, "fac-2-top", "h1", "nav.ftabs", 20);
  await unmark(page);

  await scrollTo(page, 'section[data-panel="overview"]', 60);
  await mark(page, [{ sel: "table.nyuin", n: 6, pad: 4, side: "r" }, { sel: ".facts", n: 7, pad: 4 },
    { sel: "dl.roles", n: 8, pad: 4, side: "r" }]);
  await shot(page, "fac-3-overview", 'section[data-panel="overview"]', ".facts", 16);
  await unmark(page);

  await page.click('nav.ftabs button[data-tab="care"]');
  await page.waitForTimeout(300);
  await scrollTo(page, "#dpc-tx", 80);
  await mark(page, [{ sel: "table.dpc-tx tbody tr", n: 9, pad: 2, side: "t" },
    { sel: "table.dpc-tx thead th:last-child", n: 10, pad: 0, side: "t" }]);
  await shot(page, "fac-dpc", "#dpc-tx", ["table.dpc-tx tbody tr", 5], 20);
  await unmark(page);

  await page.click('nav.ftabs button[data-tab="staff"]');
  await page.waitForTimeout(300);
  await scrollTo(page, ".wmode", 160);
  await mark(page, [{ sel: ".wmode", n: 11, pad: 4 }]);
  await shot(page, "fac-4-staff", ".wmode", ['section[data-panel="staff"] table[data-mode] tbody tr', 3], 70);
  await unmark(page);

  await scrollTo(page, "#similar", 80);
  await mark(page, [{ sel: "[data-simtab]", n: 12, pad: 3 },
    { sel: ".sim-panel:not([hidden]) input[type=checkbox]:checked", n: 13, pad: 3, side: "lo" }]);
  await shot(page, "fac-5-similar", "#similar", [".sim-panel:not([hidden]) table tbody tr", 3], 20);
  await unmark(page);

  await Promise.all([page.waitForNavigation({ waitUntil: "networkidle" }), page.click(".sim-act .btn")]);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.waitForTimeout(200);
  await shot(page, "fac-6-compare", "h1", ["table tbody tr", 8], 20);

  // ── 4. 新規届出・地域で見る ──
  await go("/changes");
  await mark(page, [{ sel: "form.sp-opts", n: 1, pad: 4 }, { sel: 'p:has(> a[href^="/changes/report/"])', n: 2, pad: 3, side: "ro", text: true }]);
  await shot(page, "chg-1-changes", "h1", ["h2", 0], 10);
  await unmark(page);

  await go("/city/" + encodeURIComponent("高知県") + "/" + encodeURIComponent("高知市"));
  await scrollTo(page, ".loc-filters", 120);
  await page.click('.loc-specs button[data-flt="sp:皮膚科"]');
  await page.waitForTimeout(300);
  await scrollTo(page, ".loc-filters", 120);
  await mark(page, [
    { sel: ".loc-beds button.flt", n: 3, pad: 3, side: "lo" },
    { sel: '.loc-specs button[data-flt="sp:皮膚科"]', n: 4, pad: 3, side: "t" },
    { sel: "#flt-status", n: 5, pad: 3 },
  ]);
  await shot(page, "area-1-filter", ".loc-beds", "#flt-status", 40, 20);
  await unmark(page);

  const relH2 = await page.evaluate(() => [...document.querySelectorAll("h2")].findIndex((h) => h.textContent.includes("全国と比べて")));
  await scrollTo(page, "h2", 80, relH2);
  await mark(page, [{ sel: 'a[href*="item="]', n: 6, pad: 3, side: "lo",
    i: await page.evaluate((i) => { const h = document.querySelectorAll("h2")[i]; const all = [...document.querySelectorAll('a[href*="item="]')];
      return all.findIndex((a) => a.compareDocumentPosition(h) & Node.DOCUMENT_POSITION_PRECEDING); }, relH2) }]);
  await shot(page, "area-2-rel", ["h2", relH2], ["h2", relH2 + 1], 16, -30);
  await unmark(page);

  await go("/");
  await mark(page, [{ sel: "nav.kind-tabs", n: 7, pad: 4 }]);
  await shot(page, "kind-tabs", "nav.kind-tabs", "nav.kind-tabs", 24);

  await browser.close();
  console.log("LIST_URL", listUrl);
})().catch((e) => { console.error(e); process.exit(1); });
