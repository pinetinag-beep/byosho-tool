"""施設基準検索サイトの動作確認（build_db.pyで作ったDBが必要）。

    python kijun_web/build_db.py
    python -m pytest kijun_web/tests -q
"""
import re
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from kijun_web import app as appmod

if not appmod.DB_PATH.exists():
    pytest.skip("kijun.sqlite がありません（先に build_db.py を実行）", allow_module_level=True)

client = TestClient(appmod.app)
KIJUN = "地域包括ケア病棟入院料１及び地域包括ケア入院医療管理料１"


def _first_facility_id(name_like: str) -> str:
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    return con.execute("SELECT id FROM facilities WHERE name LIKE ? LIMIT 1", (f"%{name_like}%",)).fetchone()[0]


@pytest.mark.parametrize("path", [
    "/", "/kijun", "/about", "/guide", "/operator", "/contact", "/privacy", "/pref/" + quote("高知県"),
    "/kijun/" + quote(KIJUN), "/kijun/" + quote(KIJUN) + "/" + quote("高知県"),
    "/search?k=" + quote("地域包括ケア"), "/search?q=" + quote("近森"),
])
def test_pages_ok(path):
    r = client.get(path)
    assert r.status_code == 200
    assert "出典：地方厚生局・厚生労働省" in r.text  # PDL1.0の出典表示が全ページに出ていること


def test_templates_are_not_reread_while_running(monkeypatch):
    """動いている間はひな形のファイルを読まない（サーバーの更新中に、古いプログラムが新しいひな形を読んで500にならないように）。"""
    def boom(*a, **k):
        raise AssertionError("ひな形のファイルを読みに行った")
    monkeypatch.setattr(appmod.templates.env.loader, "get_source", boom)
    for path in ["/", "/guide", "/guide/dpc", "/changes", "/kijun", "/shika", "/yakkyoku", "/about", "/method", "/specialty",
                 "/search?pref=39", "/facility/" + _first_facility_id("近森病院"), "/mylist"]:
        assert client.get(path).status_code == 200, path


def test_not_found():
    assert client.get("/kijun/" + quote("存在しない施設基準")).status_code == 404
    assert client.get("/facility/000000000").status_code == 404
    assert client.get("/pref/" + quote("存在しない県")).status_code == 404


def test_facility_page_and_csv():
    fid = _first_facility_id("近森病院")
    r = client.get(f"/facility/{fid}")
    assert r.status_code == 200 and "近森病院" in r.text
    c = client.get(f"/facility/{fid}.csv")
    assert c.status_code == 200
    lines = c.content.decode("utf-8-sig").splitlines()
    assert lines[0].startswith("都道府県コード,都道府県,医療機関番号,医療機関名称")
    assert lines[1].startswith(fid[:2] + ",")   # IDの頭2桁が都道府県コード
    assert "出典" in lines[-1]


def _csv_rows(url: str, params=None) -> tuple[list[str], list[list[str]]]:
    """CSVの見出しとデータの行（末尾の空行・注記の行を除く）。"""
    import csv as _csv
    import io
    r = client.get(url, params=params)
    assert r.status_code == 200, url
    rows = list(_csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    return rows[0], [x for x in rows[1:] if len(x) == len(rows[0])]


def test_csv_has_pref_code():
    """どのCSVにも、都道府県名の前に都道府県コード（2桁、先頭の0を残す）の列がある。コードと県名の組は名簿どおり。"""
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    pref = dict(con.execute("SELECT code, name FROM prefs"))
    assert len(pref) == 47 and all(len(c) == 2 for c in pref)
    fid = _first_facility_id("近森病院")
    item = con.execute("SELECT id FROM items WHERE symbol = '一般入院'").fetchone()[0]
    checks = [   # (URL, パラメータ, 都道府県コードの列の位置)
        ("/search.csv", {"pref": "01", "item": item}, 0),             # 届出項目を選んだ（○の列）
        ("/search.csv", {"pref": "01", "kx": KIJUN}, 0),              # 施設基準名で探した（届出1行ずつ）
        ("/search.csv", {"pref": "01", "q": "札幌"}, 0),               # それ以外（医療機関1行ずつ）
        ("/search.csv", {"pref": "01", "ftype": "病院", "add": "beds"}, 0),   # 列を足した
        (f"/facility/{fid}.csv", None, 0),
        ("/changes.csv", None, 1),
    ]
    for t, base in (("d_fac", "/shika"), ("y_fac", "/yakkyoku")):
        if con.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (t,)).fetchone():
            checks.append((f"{base}/search.csv", {"pref": "01"}, 0))
            checks.append((f"{base}/changes.csv", None, 1))
    for url, params, i in checks:
        head, rows = _csv_rows(url, params)
        assert head[i:i + 2] == ["都道府県コード", "都道府県"], url
        assert rows, url
        assert all(pref.get(r[i]) == r[i + 1] for r in rows), url
        if params and params.get("pref") == "01":
            assert {r[i] for r in rows} == {"01"}, url   # 「1」にしない
    # 比較のCSV（医療機関が横に並ぶ）は行で持つ
    a, b = (r[0] for r in con.execute("SELECT id FROM facilities WHERE pref_code = '01' AND ftype = '病院' LIMIT 2"))
    head, rows = _csv_rows("/compare.csv", [("id", a), ("id", b)])
    assert rows[0] == ["都道府県コード", "01", "01"] and rows[1] == ["都道府県", "北海道", "北海道"]


def test_exact_vs_partial_kijun():
    # 部分一致：地域包括ケア系の5種類のどれか
    partial = client.get("/search?k=" + quote("地域包括ケア") + "&pref=39").text
    exact = client.get("/search?k=" + quote(KIJUN) + "&pref=39").text
    n = lambda html: int(re.search(r'<div class="count">([\d,]+) 件', html)[1].replace(",", ""))
    assert n(exact) <= n(partial)
    msg = "のいずれかを届け出ている医療機関です"   # 部分一致の時だけ出る案内（フォームの「いずれか」の選択肢と区別する）
    assert msg in partial and msg not in exact


def test_search_csv_with_kijun_has_filing_columns():
    c = client.get("/search.csv?kx=" + quote(KIJUN) + "&pref=39")
    header = c.content.decode("utf-8-sig").splitlines()[0]
    assert "受理届出名称" in header and "算定開始年月日" in header


def test_kubun_ref_fills_only_blank_kubun():
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    # 参考値は公式の区分が空の届出にだけ入る
    assert con.execute("SELECT COUNT(*) FROM filings WHERE kubun != '' AND kubun_ref != ''").fetchone()[0] == 0
    fid = con.execute(
        """SELECT x.facility_id FROM filings x JOIN facilities f ON f.id = x.facility_id
           WHERE x.kubun_ref != '' LIMIT 1"""
    ).fetchone()[0]
    r = client.get(f"/facility/{fid}")
    assert "参考" in r.text and "病床機能報告" in r.text
    header = client.get(f"/facility/{fid}.csv").content.decode("utf-8-sig").splitlines()[0]
    assert header.endswith("区分（参考：病床機能報告）")


def _item_id(symbol: str) -> int:
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    return con.execute("SELECT id FROM items WHERE symbol = ? ORDER BY n_facilities DESC", (symbol,)).fetchone()[0]


def test_item_search_and_or():
    a, b = _item_id("一般入院"), _item_id("地包ケア１")
    n = lambda url: int(re.search(r'<div class="count">([\d,]+) 件', client.get(url).text)[1].replace(",", ""))
    both = n(f"/search?pref=39&item={a}&item={b}")
    either = n(f"/search?pref=39&item={a}&item={b}&mode=or")
    only_a = n(f"/search?pref=39&item={a}")
    assert 0 < both <= only_a <= either


def test_areas_json_and_area_filter():
    areas = client.get("/areas/39.json").json()
    names = [a["name"] for a in areas]
    assert "中央" in names and all(a["cities"] for a in areas)
    kochi = next(a for a in areas if a["name"] == "中央")
    r = client.get("/search?pref=39&area=" + quote("中央"))
    total = int(re.search(r'<div class="count">([\d,]+) 件', r.text)[1].replace(",", ""))
    assert total == kochi["n"]


def test_search_csv_item_columns():
    a = _item_id("一般入院")
    lines = client.get(f"/search.csv?pref=39&item={a}").content.decode("utf-8-sig").splitlines()
    assert lines[0].endswith("一般入院（一般病棟入院基本料）") and "二次医療圏" in lines[0]
    assert lines[1].endswith(",○")


def test_items_follow_official_order():
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    first = [r[0] for r in con.execute("SELECT symbol FROM items ORDER BY id LIMIT 3")]
    assert first == ["情報通信", "機能強化", "外来感染"]   # 略称一覧（基本診療料）の先頭と同じ並び


def test_sitemaps_within_limit():
    idx = client.get("/sitemap.xml").text
    parts = re.findall(r"/sitemap-([\w-]+)\.xml", idx)
    assert "kijun" in parts and "facilities-0" in parts
    for p in parts:
        body = client.get(f"/sitemap-{p}.xml").text
        assert body.count("<url>") <= 50_000  # Googleのsitemap 1ファイルあたりの上限


def test_robots_blocks_search_and_csv():
    t = client.get("/robots.txt").text
    assert "Disallow: /search" in t and "Sitemap:" in t


def _kubun_id(kijun: str, name: str) -> int:
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    return con.execute(
        "SELECT b.id FROM kubuns b JOIN kijun k ON k.id = b.kijun_id WHERE k.name = ? AND b.name = ?", (kijun, name)
    ).fetchone()[0]


def _count(html: str) -> int:
    return int(re.search(r'class="count">\s*([\d,]+) 件', html).group(1).replace(",", ""))


def test_kubun_reference_values_use_official_wording():
    """病床機能報告の参考値（療養病棟入院料１、障害者施設等10対１入院基本料）が、
    厚生局の区分欄と同じ書き方（入院料１、１０対１入院基本料）の項目にまとまっている。"""
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    names = {r[0] for r in con.execute("SELECT name FROM kubuns")}
    assert "入院料１" in names and "１０対１入院基本料" in names
    assert not any(n.startswith(("療養病棟", "障害者施設等")) or "10" in n for n in names)
    # 区分は入院基本料の届出だけ
    assert all(k.endswith("入院基本料") for (k,) in con.execute(
        "SELECT DISTINCT k.name FROM kubuns b JOIN kijun k ON k.id = b.kijun_id"))


def test_kubun_search_official_and_reference():
    kb = _kubun_id("一般病棟入院基本料", "急性期一般入院料１")
    # 高知県（四国厚生局：区分を公表）→ 公式の○
    html = client.get("/search", params={"pref": "39", "kb": kb}).text
    assert _count(html) > 0 and '<span class="ok" title' in html and "急性期一般入院料１" in html
    # 北海道も2026年11月から届出項目別の名簿で公式の区分が入る
    html = client.get("/search", params={"pref": "01", "kb": kb}).text
    assert _count(html) > 0 and '<span class="ok" title' in html
    # 区分が公表されていない届出（参考値）→ 参考の○と注意書き
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    row = con.execute(
        """SELECT f.pref_code, k.name, x.kubun_ref, f.name FROM filings x JOIN facilities f ON f.id = x.facility_id
           JOIN kijun k ON k.id = x.kijun_id WHERE x.kubun_ref != '' LIMIT 1""").fetchone()
    from kijun_web.build_db import ref_to_kubun  # 参考値は名簿の区分の書き方にそろえて探す（療養病棟入院料１→入院料１）
    html = client.get("/search", params={"pref": row[0], "q": row[3], "kb": _kubun_id(row[1], ref_to_kubun(row[1], row[2])[0])}).text
    assert _count(html) > 0 and 'class="ok ref"' in html and "値を補ったもの" in html


def test_kubun_free_text_falls_back_to_kubun():
    """施設基準の名称に無い語（急性期一般入院料）は区分で探す（以前は0件だった）。"""
    html = client.get("/search", params={"pref": "39", "k": "急性期一般入院料"}).text
    assert _count(html) > 0 and "入院基本料の<strong>区分</strong>です" in html


def test_kubun_and_item_and_or():
    kb = _kubun_id("一般病棟入院基本料", "急性期一般入院料１")
    import sqlite3
    item = sqlite3.connect(appmod.DB_PATH).execute(
        "SELECT i.id FROM items i JOIN kijun k ON k.id = i.kijun_id WHERE k.name = ? ORDER BY i.n_facilities DESC",
        (KIJUN,)).fetchone()[0]
    base = {"kb": kb, "item": item}
    n_and = _count(client.get("/search", params=base).text)
    n_or = _count(client.get("/search", params={**base, "mode": "or"}).text)
    n_kb = _count(client.get("/search", params={"kb": kb}).text)
    assert 0 < n_and <= n_kb <= n_or


def test_search_csv_kubun_columns():
    kb = _kubun_id("一般病棟入院基本料", "急性期一般入院料１")
    text = client.get("/search.csv", params={"pref": "01", "kb": kb}).text
    header = text.splitlines()[0]
    assert "区分：急性期一般入院料１（一般病棟入院基本料）" in header
    assert "○（参考" in text and "区分の列：" in text


def test_kanto_kinki_kubun_is_official():
    """関東信越・近畿は届出項目別の名簿で公式の区分が入り、参考値はほぼ使われない。"""
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    for pref in ("08", "13", "27"):   # 茨城・東京・大阪
        total, official = con.execute(
            """SELECT COUNT(*), SUM(x.kubun != '') FROM filings x JOIN kijun k ON k.id = x.kijun_id
               JOIN facilities f ON f.id = x.facility_id
               WHERE f.pref_code = ? AND k.name IN ('一般病棟入院基本料', '療養病棟入院基本料')""", (pref,)
        ).fetchone()
        assert official / total > 0.9, pref


def test_privacy_and_ads_txt():
    assert client.get("/privacy").status_code == 200
    assert "Google AdSense" in client.get("/privacy").text
    assert "/privacy" in client.get("/").text            # フッターからリンク
    if not appmod.ADSENSE_CLIENT:
        assert client.get("/ads.txt").status_code == 404
        assert "adsbygoogle" not in client.get("/").text  # IDが無ければ広告タグは出さない


def test_ad_slot_renders_when_configured():
    g = appmod.templates.env.globals
    old = (g["adsense_client"], g["adsense_slot"])
    g["adsense_client"], g["adsense_slot"] = "ca-pub-0000000000000000", "1234567890"
    try:
        html = client.get("/kijun/" + quote(KIJUN)).text
        assert 'class="ad-slot"' in html and "ca-pub-0000000000000000" in html and "google-adsense-account" in html
    finally:
        g["adsense_client"], g["adsense_slot"] = old


def test_ad_code_only_on_pages_with_own_content(with_drafts):
    """広告のコードは、文章で説明しているページと、データをまとめた病院のページだけに入れる（AD_PAGES）。

    Google の「自動生成されたページや、独自のコンテンツがほとんどないページには広告コードを設置しない」に合わせたもの。
    """
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    one = lambda q: con.execute(q).fetchone()[0]
    g = appmod.templates.env.globals
    old = (g["adsense_client"], g["adsense_slot"])
    g["adsense_client"], g["adsense_slot"] = "ca-pub-0000000000000000", "1234567890"
    names = [r[0] for r in con.execute("SELECT name FROM kijun ORDER BY n_facilities DESC")]
    plain = next(n for n in names if not appmod.kijun_describe(n) and n not in appmod.KIJUN_REQ)
    try:
        for path in ["/", "/guide", "/guide/dpc", "/guide/howto/list", "/column/2026-12", "/changes", "/changes/report/" + one("SELECT MAX(month) FROM kdiff"),
                     "/kijun/" + quote(KIJUN), "/kubun/" + quote("一般病棟入院基本料") + "/" + quote("急性期一般入院料１"),
                     "/facility/" + _first_facility_id("近森病院"), "/shika", "/yakkyoku"]:
            r = client.get(path)
            assert r.status_code == 200, path
            assert "adsbygoogle.js" in r.text and r.text.count('class="ad-slot"') == 1, path
        clinic = one("SELECT id FROM facilities WHERE ftype = '無床診療所' LIMIT 1")
        no_byosho = one("SELECT id FROM facilities WHERE ftype = '病院' AND COALESCE(byosho_code, '') = '' LIMIT 1")
        for path in ["/facility/" + clinic, "/facility/" + no_byosho, "/shika/" + one("SELECT id FROM d_fac LIMIT 1"),
                     "/yakkyoku/" + one("SELECT id FROM y_fac LIMIT 1"), "/search?pref=39", "/shika/search?pref=39", "/kijun",
                     "/kijun/" + quote(plain, safe=""), "/kijun/" + quote(KIJUN) + "/" + quote("高知県"), "/pref/" + quote("高知県"),
                     "/city/" + quote("高知県") + "/" + quote("高知市"), "/area/" + quote("高知県") + "/" + quote("中央"),
                     "/shika/pref/" + quote("高知県"), "/changes?q=" + quote("地域包括ケア"), "/compare?id=" + clinic, "/mylist",
                     "/privacy", "/contact", "/no-such-page"]:
            html = client.get(path).text
            assert "adsbygoogle" not in html and "ca-pub-" not in html and "ad-slot" not in html, path
    finally:
        g["adsense_client"], g["adsense_slot"] = old


def test_column_asks_if_helpful():
    """記事の下で「役に立ったか」を聞く。記事でないページには出さない。"""
    from kijun_web import columns as cm
    for m in cm.visible():
        html = client.get(f"/column/{m}").text
        assert html.count('id="vote"') == 1 and f'data-key="{m}"' in html, m
        assert html.index('id="vote"') < html.index("col-author"), m
    for path in ["/", "/column", "/changes"]:
        assert 'id="vote"' not in client.get(path).text, path


def test_published_columns_have_no_placeholder():
    """書き足す場所の印（col-todo）が残っている記事は、下書きのまま。"""
    from pathlib import Path
    from kijun_web import columns as cm
    for m, c in cm.COLUMNS.items():
        src = (Path(cm.__file__).parent / "templates" / c["template"]).read_text(encoding="utf-8")
        assert c.get("draft") or "col-todo" not in src, m


def test_weekly_column_shokai_tesuryo(with_drafts):
    """「厚労省の発表を読む」：図の点と本文の数字が合い、新規届出のページの入口は毎月の記事のまま。"""
    from kijun_web.columns import COLUMNS, _ctx_shokai_tesuryo
    r = client.get("/column/shokai-tesuryo")
    assert r.status_code == 200
    dots = _ctx_shokai_tesuryo()["dots"]
    n = len(dots)
    # 読み取った点の平均は、資料に印刷された平均（離職率13.0%・手数料率22.4%、279か所）とほぼ同じ
    assert n == 278 and r.text.count("<i style=") == n
    assert abs(sum(x for x, _ in dots) / n - 13.0) < 0.2 and abs(sum(y for _, y in dots) / n - 22.4) < 0.4
    assert 0.73 < sum(19.95 <= y <= 25.05 for _, y in dots) / n < 0.78   # 「4つに3つ」
    assert min(x for x, _ in dots) == 0 and max(x for x, _ in dots) == 100
    body = re.sub(r"<[^>]+>", "", r.text)
    for t in ("23.4%", "12.9%", "22.6%", "4.8%", "73.5%", "60.1%", "8.0%", "およそ117万円", "278か所", "55ありました。43の病院", "説明の深さ"):
        assert t in body, t
    assert round(500 * 0.234) == 117
    for t in ("看護職員夜間配置加算", "急性期看護補助体制加算"):
        assert client.get(re.search(rf'href="([^"]+)">{t}</a>', r.text).group(1)).status_code == 200
    assert "newpage_68032.html" in r.text and "国が作成したものではありません" in body
    title = COLUMNS["shokai-tesuryo"]["title"]
    assert title in re.search(r"<title>([^<]*)", r.text).group(1) and title in re.sub(r"\s+", "", body)
    assert "/column/shokai-tesuryo" in client.get("/").text   # いちばん新しい記事
    box = re.search(r'class="col-box".*?</ul>', client.get("/changes").text, re.S).group(0)
    assert "/column/2026-12" in box and "shokai-tesuryo" not in box


def test_weekly_column_byoin_tatekae(with_drafts):
    """建て替えの補助の記事：図の割合と、本文の数字が合う。"""
    from kijun_web.columns import TATEKAE_SIZES
    r = client.get("/column/byoin-tatekae")
    assert r.status_code == 200
    body = re.sub(r"<[^>]+>", "", r.text)
    n, k = (sum(x[i] for x in TATEKAE_SIZES) for i in (1, 2))
    assert (n, k) == (4252, 983) and "4,252病院" in body and round(k / n * 100) == 23 and "全体では23%" in body
    assert [round(k / n * 100) for _, n, k in TATEKAE_SIZES] == [10, 20, 30, 38, 46]
    for t in ("370億円", "350万人", "964万人", "454", "持分のある医療法人", "zaiseia20261120", "001548611"):
        assert t in r.text, t
    assert not re.search("済生会|三田", r.text)   # 例に出した病院の名前は書かない
    # 建設費（福祉医療機構）：1割と、5年の値上がりの比べ方
    assert "約295万円" in body and "約760万円" in body and round(2944.7 - 2184.4, -1) == 760 and round(294.5 / 760, 1) == 0.4
    # 利息：1億円を30年、毎月同じ額で返す時（0.7%と3.8%）
    for rate, s in ((0.7, "約1,090万円"), (3.8, "約6,770万円")):
        m = rate / 1200
        assert round((1e4 * m / (1 - (1 + m) ** -360)) * 360 - 1e4, -1) == int(re.sub(r"\D", "", s)) and s in body
    assert "国が作成したものではありません" in body


def test_column_list(monkeypatch):
    """記事の一覧は、見せられる記事が2本以上になってから。フッターとサイトマップもそれに合わせる。"""
    from kijun_web import columns as cm
    one_article = {"2026-12": cm.COLUMNS["2026-12"]}
    monkeypatch.setattr(cm, "COLUMNS", one_article)
    monkeypatch.setitem(appmod.templates.env.globals, "columns", cm.visible())
    head = lambda: client.get("/about").text.split("</header>")[0]
    assert client.get("/column").status_code == 404 and "/column</loc>" not in client.get("/sitemap-static.xml").text
    assert 'href="/column/2026-12"' in head() and "ほかの記事" not in client.get("/column/2026-12").text
    second = {**one_article["2026-12"], "title": "2本目の見本", "date": "2027-01-20", "series": "見本", "label": "見本"}
    monkeypatch.setattr(cm, "COLUMNS", {"sample": second, **one_article})
    monkeypatch.setitem(cm.CONTEXT, "sample", cm.CONTEXT["2026-12"])
    monkeypatch.setitem(appmod.templates.env.globals, "columns", cm.visible())
    t = client.get("/column").text
    assert t.index("2本目の見本") < t.index(one_article["2026-12"]["title"]) and "2027年1月20日" in t   # 新しい順
    assert "noindex" not in t.split("</head>")[0] and 'href="https://medilenz.jp/column"' in t.replace(appmod.SITE_URL, "https://medilenz.jp")
    assert "/column</loc><lastmod>2027-01-20" in re.sub(r"\s+", "", client.get("/sitemap-static.xml").text)
    assert 'href="/column"' in head()
    more = client.get("/column/2026-12").text.split('class="col-more"')[1]
    assert "2本目の見本" in more and "/column/sample" in more


def test_column_lines():
    """記事への1行の案内：建て替えの記事は、1987年以前に建った病棟がある病院にだけ出す。"""
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    q = ("SELECT f.id FROM facilities f JOIN byosho_wdetail w ON w.code = f.byosho_code AND w.year = (SELECT MAX(year) FROM byosho_wdetail)"
         " WHERE w.built <> '' GROUP BY f.id HAVING MIN(CAST(w.built AS INT)) %s ORDER BY f.id LIMIT 1")
    old, new = (con.execute(q % c).fetchone()[0] for c in ("BETWEEN 1 AND 1987", "> 1987"))
    a, b = client.get(f"/facility/{old}").text, client.get(f"/facility/{new}").text
    assert 'data-ga-sec="column_ward"' in a and 'data-ga-sec="column_ward"' not in b
    for t in (a, b):
        assert t.count('data-ga-sec="column_staff"') == 1 and "/column/shokai-tesuryo" in t
    area = client.get("/area/高知県/中央").text
    assert area.index('data-ga-sec="area_hospitals"') < area.index('data-ga-sec="column_area"') < area.index("<h2>市区町村ごとの医療機関")
    clinic = con.execute("SELECT id FROM facilities WHERE ftype = '無床診療所' LIMIT 1").fetchone()[0]
    assert "col-line" not in client.get(f"/facility/{clinic}").text


def test_column_box_places():
    """記事の欄は、検索や絞り込みの前に置かない。施設基準のページには、その届出を扱った記事だけを出す。"""
    from kijun_web import columns as cm
    top = client.get("/").text
    assert top.index('id="ct"') < top.index('class="col-box"')
    ch = client.get("/changes").text
    assert ch.index('class="sp-opts"') < ch.index("届出ごとの動き") < ch.index('class="col-box"')
    assert 'class="col-box"' in client.get("/changes/report/2026-12").text
    assert 'class="col-box"' not in client.get("/changes?pref=39").text
    for m, c in cm.visible().items():
        for name in c.get("kijun", ()):
            r = client.get("/kijun/" + quote(name))
            assert r.status_code == 200 and f'href="/column/{m}"' in r.text.split('class="col-box"')[1], name
    assert 'class="col-box"' not in client.get("/kijun/" + quote(KIJUN)).text


def test_draft_column_is_hidden(monkeypatch):
    """下書きの記事は、ページも入口もサイトマップも出さない。公開した記事は出る。"""
    from kijun_web import columns as cm
    m = "2099-01"   # 新しい順なので、下書きは一番上に足す
    monkeypatch.setattr(cm, "COLUMNS", {m: {**cm.COLUMNS["2026-12"], "draft": True, "title": "下書きの見本"}, **cm.COLUMNS})
    monkeypatch.setitem(cm.CONTEXT, m, cm.CONTEXT["2026-12"])
    pages = lambda: (client.get("/").text, client.get("/changes").text, client.get("/sitemap-static.xml").text)
    monkeypatch.setitem(appmod.templates.env.globals, "columns", cm.visible())
    assert client.get(f"/column/{m}").status_code == 404 and client.get("/column/2026-12").status_code == 200
    assert all(f"/column/{m}" not in t and "下書きの見本" not in t for t in pages())
    # 公開した記事：トップはいちばん新しいもの、新規届出のページは毎月の記事、サイトマップは全部
    top, changes, sitemap = pages()
    assert f'href="/column/{next(iter(cm.visible()))}"' in top and 'href="/column/2026-12"' in changes
    assert cm.visible() and all(f"/column/{k}</loc>" in sitemap for k in cm.visible())
    monkeypatch.setattr(cm, "SHOW_DRAFTS", True)   # COLUMN_DRAFTS=1 と同じ
    monkeypatch.setitem(appmod.templates.env.globals, "columns", cm.visible())
    assert client.get(f"/column/{m}").status_code == 200 and "下書きの見本" in client.get("/").text


@pytest.fixture
def with_drafts(monkeypatch):
    """下書きの記事も見える状態にする（COLUMN_DRAFTS=1 と同じ）。"""
    from kijun_web import columns as cm
    monkeypatch.setattr(cm, "SHOW_DRAFTS", True)
    monkeypatch.setitem(appmod.templates.env.globals, "columns", cm.visible())


def test_monthly_column(with_drafts):
    """毎月の記事：本文の数字と一覧の数字が一致し、入口とサイトマップから辿れる。"""
    import json as _json
    import sqlite3
    from kijun_web.columns import COLUMNS, ROWS_2026_12, _ctx_2026_12
    assert client.get("/column/2020-01").status_code == 404
    r = client.get("/column/2026-12")
    assert r.status_code == 200 and "noindex" not in r.text.split("</head>")[0]
    body = re.sub(r"<[^>]+>", "", r.text)
    rows = [x for g in ROWS_2026_12.values() for x in g]
    assert [len(ROWS_2026_12[k]) for k in (1, 2, 3)] == [18, 12, 8] and len({x[0] for x in rows}) == 38
    con = sqlite3.connect(appmod.DB_PATH)   # 38病院は、名簿の比較で一般病棟入院基本料が消えた病院
    gone = {x for (x,) in con.execute("""SELECT facility_id FROM kdiff WHERE kijun_name = '一般病棟入院基本料' AND kind = '取り下げ'
                                         AND ftype = '病院' AND month BETWEEN '2026-10' AND '2026-12'""")}
    assert {x[0] for x in rows} <= gone and len(gone) == 47
    assert COLUMNS["2026-12"]["note_url"].startswith("https://note.com/medilenz/n/")   # noteの記事へのリンク
    assert f'href="{COLUMNS["2026-12"]["note_url"]}"' in r.text
    # 切り替えた月、包括期充実体制加算（地域包括医療病棟の9病院のうち8病院は同じ日から）、先に一部の病棟で始めていた5病院
    ctx = _ctx_2026_12()
    g1 = ctx["groups"][0]["rows"]
    assert {t["m"]: t["n"] for t in ctx["timing"]} == {6: 1, 7: 0, 8: 1, 9: 0, 10: 13, 11: 3}
    assert all(x["now"][0]["name"] == "地域包括医療病棟１" for x in g1)
    plus = [x for g in ctx["groups"] for x in g["rows"] if x["plus"]]
    assert (len(plus), sum(bool(x["plus"]) for x in g1), sum(x["plus"] == x["now"][0]["date"] for x in g1)) == (10, 9, 8)
    early = {x["name"]: re.search(r"(\d+年\d+月)から", x["note"]).group(1) for x in g1 if x["note"].startswith("地域包括医療病棟も")}
    assert len(early) == 5 and all(f"{n}が{d}" in body for n, d in early.items()), early
    assert sum(x[5].startswith("地域一般") for x in rows) == 14
    assert sum(bool(re.fullmatch(r"急性期一般入院料[１-５]", x[5])) for x in rows) == 21
    for t in ("18病院のうち13病院", "38病院のうち10病院", "9つ。そのうち8つ", "18病院のうち5病院", "急性期一般入院料1〜5だった21病院", "地域一般だった14病院"):
        assert t in body, t
    assert client.get(ctx["both_url"]).status_code == 200 and 'class="count"' in client.get(ctx["both_url"]).text
    assert r.text.count('<a href="/facility/') >= 35      # 名簿に残っている病院にはリンクがある
    for m in re.findall(r'<script type="application/ld\+json">(.*?)</script>', r.text, re.S):
        _json.loads(m)
    for path in ["/changes", "/changes/report/2026-12"]:   # 新規届出のページの入口は、毎月の記事
        assert 'href="/column/2026-12"' in client.get(path).text, path
    assert f'href="/column/{next(iter(COLUMNS))}"' in client.get("/").text   # トップは、いちばん新しい記事
    assert "/column/2026-12</loc>" in client.get("/sitemap-static.xml").text
    img = re.search(r'property="og:image" content="[^"]*(/static/[^"]+)"', r.text).group(1)
    assert client.get(img).status_code == 200


def test_ad_pages_are_all_indexable():
    """検索に出さない（noindex）ページに広告のコードを入れない。"""
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    ids = [r[0] for r in con.execute("SELECT id FROM facilities WHERE ftype = '病院' ORDER BY id LIMIT 40 OFFSET 1000")]
    paths = ["/facility/" + i for i in ids[::4]] + ["/changes", "/changes?pref=39", "/changes?kind=" + quote("新規"), "/shika", "/yakkyoku"]
    paths += ["/kubun/" + quote(a, safe="") + "/" + quote(b, safe="") for a, b in con.execute(
        "SELECT k.name, b.name FROM kubuns b JOIN kijun k ON k.id = b.kijun_id ORDER BY b.n_facilities LIMIT 6")]
    paths += ["/shika/kijun/" + quote(r[0], safe="") for r in con.execute("SELECT name FROM d_kijun ORDER BY n_facilities LIMIT 4")]
    if not appmod.ADSENSE_CLIENT:
        pytest.skip("ADSENSE_CLIENT がありません")
    for path in paths:
        r = client.get(path)
        assert r.status_code == 200, path
        head = r.text.split("</head>")[0]
        if "adsbygoogle.js" in head:
            assert 'name="robots" content="noindex' not in head, path


def _get(path: str) -> str:
    return client.get(path).text




def test_multiple_prefs():
    """都道府県は複数選べる（高知＋徳島 = それぞれの合計）。2つ以上なら二次医療圏は無視する。"""
    kochi = _count(_get("/search?pref=39"))
    toku = _count(_get("/search?pref=36"))
    both = _count(_get("/search?pref=39&pref=36"))
    assert both == kochi + toku
    assert _count(_get("/search?pref=39&pref=36&area=" + quote("中央"))) == both


def test_top_condition_table_prefilled():
    """トップは条件表。検索結果の「条件を変更する」から戻ると、選んだ条件が入っている。"""
    r = client.get("/")
    assert 'name="pref" value="39"' in r.text and 'name="item"' in r.text and 'name="kb"' in r.text
    r = client.get("/?pref=39&ftype=" + quote("病院") + "&item=1")
    assert re.search(r'name="pref" value="39" checked', r.text)
    assert re.search(r'name="item" value="1" checked', r.text)
    s = client.get("/search?pref=39&item=1")
    assert 'href="/?pref=39&amp;item=1"' in s.text


def test_adsense_review_pages_linked():
    """AdSenseの審査で見られる運営者情報・お問い合わせ・プライバシーポリシーが全ページのフッターから辿れる。"""
    html = client.get("/kijun").text
    for path in ["/operator", "/contact", "/privacy", "/about", "/guide"]:
        assert f'href="{path}"' in html
    assert "MedilenZ運営事務局" in client.get("/operator").text
    sm = client.get("/sitemap-static.xml").text
    assert "/operator" in sm and "/contact" in sm and "/guide" in sm


def test_analytics_tag_only_on_production_domain():
    """GA4のタグはページにあるが、medilenz.jp で開いた時だけ読み込む（手元・IP直打ちでは送らない）。"""
    html = client.get("/").text
    assert "G-8Y6SDBSCMQ" in html and "medilenz" in html and "csv_download" in html
    assert "Google アナリティクス" in client.get("/privacy").text


def test_kubun_sorted_by_nursing_standard():
    """入院基本料の区分は、看護の基準が高い順（７対１→１０対１、急性期一般入院料１→６、特別入院基本料は最後）。"""
    k = appmod.kubun_sort_key
    ippan = ["特別入院基本料", "地域一般入院料１", "急性期一般入院料６", "急性期一般入院料１", "急性期病院Ａ一般入院料"]
    assert sorted(ippan, key=lambda n: k("一般病棟入院基本料", n)) == [
        "急性期病院Ａ一般入院料", "急性期一般入院料１", "急性期一般入院料６", "地域一般入院料１", "特別入院基本料"]
    ratio = ["１５対１入院基本料", "７対１入院基本料", "１０対１入院基本料"]
    assert sorted(ratio, key=lambda n: k("障害者施設等入院基本料", n)) == ["７対１入院基本料", "１０対１入院基本料", "１５対１入院基本料"]


def test_contact_form_linked():
    html = client.get("/contact").text
    assert "https://forms.gle/3ZzbjR1PvCZbqFZi6" in html and "準備中" not in html


def test_facility_page_shows_byosho():
    """病床機能報告と突合できた病院のページは「概要／診療実績／職員・病棟／施設基準／診療時間」のタブで、
    概要に主な数字・病棟の構成（入院料ごと）・年度ごとの推移が出る。"""
    import re
    html = client.get("/facility/390110406").text   # 近森病院（高知。病床機能報告・DPC・外来機能報告・診療時間あり）
    assert re.findall(r'data-tab="(\w+)"', html) == ["overview", "care", "staff", "kijun", "hours"]
    assert "主な数字" in html and "病棟の構成" in html and "年度ごとの推移" in html
    # 概要の数字は職員より前（はじめに開くタブ）
    assert html.index('data-panel="overview"') < html.index('data-panel="care"') < html.index('data-panel="staff"')
    assert "streamlit.app" not in html and "ﾊｲｹｱ" not in html
    # 古いURL（#beds）は概要のタブへ
    assert '"beds" ? ["overview", "care"]' in html


def test_overview_shows_current_filed_fees_first():
    """概要の最初は今の名簿の「届け出ている入院料」（時点つき）。病床機能報告（前の年の7月1日時点）の数字・病棟の構成は
    その後で、見出しに時点を書く（2026年12月、最初に出る古い入院料が今のものに見えていた）。"""
    html = _get("/facility/010116381")   # 市立札幌病院（病床機能報告は急性期一般入院料１、今の届出は急性期病院Ａ一般入院料）
    ov = html[html.index('data-panel="overview"'):html.index('data-panel="care"')]
    assert ov.index("届け出ている入院料") < ov.index("主な数字") < ov.index("病棟の構成")
    assert re.search(r"届け出ている入院料<small class=\"h-sub\">\d{4}年\d{1,2}月時点の届出", ov)
    assert re.search(r"病棟の構成<small class=\"h-sub\">\d{4}年7月1日時点", ov)
    nyuin = ov[:ov.index("主な数字")]
    assert "急性期病院Ａ一般入院料" in nyuin and "急性期一般入院料1" not in nyuin
    assert "加算" not in re.sub(r"<[^>]+>", "", nyuin)   # 入院基本料と特定入院料だけ
    # 同じ名前の届出が2行ある時だけ、末尾の括弧（令和８年６月１日以降…／上記以外の場合）を添えて見分ける
    assert "（上記以外の場合）" in nyuin
    # 「すべての届出」から施設基準のタブを開く
    assert 'data-tabgo="kijun"' in nyuin and "[data-tabgo]" in html
    with appmod.db() as con:
        rows = appmod._facility_data(con, "010116381")["nyuin"]
    one = next(r for r in rows if r["kubun"] == "急性期病院Ａ一般入院料")
    assert one["kihon"] and one["wards"] and one["beds"] and one["kubun_page"]
    # 入院料の届出が名簿に無い病院は、そう書く（前の年の病床機能報告の入院料が今のものに見えないように）
    with appmod.db() as con:
        fid = con.execute(
            """SELECT f.id FROM facilities f WHERE f.byosho_code IS NOT NULL AND f.ftype = '病院' AND NOT EXISTS (
                 SELECT 1 FROM filings x JOIN kijun kj ON kj.id = x.kijun_id JOIN items i ON i.id = x.item_id
                 WHERE x.facility_id = f.id AND i.section = '基本診療料' AND kj.name NOT LIKE '%加算%'
                   AND (kj.name LIKE '%入院基本料' OR kj.name LIKE '%入院料%' OR kj.name LIKE '%管理料%')) LIMIT 1""").fetchone()[0]
    assert "入院料（入院基本料・特定入院料）の届出が載っていません" in _get(f"/facility/{fid}")
    assert client.get("/facility/010116381.pdf").status_code == 200


def test_facility_page_shows_dpc():
    with appmod.db() as con:
        fid = con.execute(
            """SELECT f.id FROM facilities f JOIN dpc_hosp d ON d.facility_id = f.id
               WHERE d.件数_総数 > 0 AND d.year = (SELECT MAX(year) FROM dpc_hosp) AND f.id IN (SELECT facility_id FROM dpc_mdc)
               LIMIT 1""").fetchone()[0]
    html = _get(f"/facility/{fid}")
    assert "退院患者の内訳（DPC）" in html and "主要診断群" in html


def test_facility_page_shows_gairai_for_clinic():
    """病床機能報告の無い診療所は、施設基準のタブを先に、外来は「診療実績」のタブに出す。"""
    import re
    with appmod.db() as con:
        fid = con.execute(
            """SELECT f.id FROM facilities f JOIN gairai g ON g.facility_id = f.id
               WHERE f.ftype = '有床診療所' AND g.n_first > 0 LIMIT 1""").fetchone()[0]
    html = _get(f"/facility/{fid}")
    assert '<h2>外来<small class="h-sub">' in html and "紹介率" in html
    tabs = re.findall(r'data-tab="(\w+)"', html)
    assert tabs[:2] == ["kijun", "care"] and "overview" not in tabs and "staff" not in tabs


def test_facility_filing_beds_no_duplicate_unit():
    """施設基準の一覧の「病棟・病床」に単位が重ならない（名簿の値が「538床」「13棟」の時も「538床床」にしない）。"""
    assert appmod._beds_text({"byoto": "一般", "byosho_kubun": "一般", "n_byoto": "13棟", "n_byosho": "538床"}) == "一般 13病棟 538床"
    assert appmod._beds_text({"byoto": "", "byosho_kubun": "", "n_byoto": "2", "n_byosho": "1200"}) == "2病棟 1,200床"
    assert appmod._beds_text({"byoto": "療養", "byosho_kubun": "", "n_byoto": "", "n_byosho": ""}) == "療養"
    html = _get("/facility/070411497")   # いわき市医療センター
    assert "床床" not in html and "病棟病棟" not in html and "棟病棟" not in html
    # 休棟中の病棟は病棟の構成の表にも1行で出る
    assert '<tr class="idle">' in html


def test_sources_follow_bureau_citation_example():
    # 厚生局の利用規約の記載例：「ページ名」（厚生局名）（URL）（利用した日）を加工して作成
    # 各ページにはフッターの出典（データについてへのリンク）だけを出し、厚生局ごとのページ名・URL・利用した日は /about にまとめる
    html = _get(f"/pref/{quote('高知県')}")
    assert "出典：地方厚生局・厚生労働省" in html and 'href="/about#sources"' in html
    about = _get("/about")
    assert "（四国厚生支局）" in about and "kouseikyoku.mhlw.go.jp/shikoku/" in about
    assert 'id="sources"' in about and about.count("kouseikyoku.mhlw.go.jp/") >= 8 and "www.mhlw.go.jp" in about


def test_hospital_conditions_filter_and_show_values():
    # 病床・設備・実績（病床機能報告・DPC・外来機能報告）で絞り込み、使った値を結果とCSVに出す
    html = _get("/search?pref=39&bmin=200&eq=robot&amb=1000")
    assert "許可病床数 200床以上" in html and "手術支援ロボット（ダビンチ等）あり" in html and "高知赤十字病院" in html
    assert "病床・職員・実績は" in html
    csv_text = client.get("/search.csv?pref=39&bmin=200&eq=robot&amb=1000").text
    assert "許可病床数（床）" in csv_text and "救急車の受入件数（件）" in csv_text
    # トップに条件を入れた状態で戻れる
    top = _get("/?pref=39&bmin=200&eq=robot&amb=1000")
    assert 'name="bmin" min="0" step="1" inputmode="numeric" value="200"' in top and 'value="robot" checked' in top


def test_analytics_page_groups_and_events():
    # 経路データ探索で medilenz.jp での動きが分かるよう、ページの種類とサイト独自のイベントを送る
    assert 'content_group: "\\u30c8\\u30c3\\u30d7"' in _get("/")
    assert 'gtag("event", "search"' in _get("/search?pref=39")
    assert 'gtag("event", "view_facility"' in _get("/facility/390110406")
    assert 'data-ga="suggest"' in _get("/")


def test_facility_seo_title_jsonld_and_nearby():
    import json
    import re
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    # 病床機能報告とつながる病院：タイトルに病床数、構造化データは Hospital、近くの医療機関へのリンク
    fid = con.execute(
        """SELECT f.id FROM facilities f JOIN hstats h ON h.facility_id = f.id
           WHERE f.ftype = '病院' AND h.beds > 0 AND f.area NOT LIKE '（%' LIMIT 1""").fetchone()[0]
    html = client.get(f"/facility/{fid}").text
    assert re.search(r"<title>[^<]*の病床数・施設基準", html)
    ld = json.loads(re.search(r'application/ld\+json">(.*?)</script>', html, re.S).group(1))
    org, crumbs = ld["@graph"]
    assert org["@type"] == "Hospital" and org["address"]["addressRegion"]
    assert [x["position"] for x in crumbs["itemListElement"]] == [1, 2, 3, 4]   # トップ・県・市区町村・医療機関
    assert "近くの医療機関" in html and html.count('href="/facility/') > 1
    assert f'href="/facility/{fid}"' not in html.split("近くの医療機関")[1]   # 自分自身は出さない
    # 病床機能報告とも医療情報ネットとも結びつかない診療所：従来のタイトル、MedicalClinic
    cid = con.execute("""SELECT id FROM facilities WHERE ftype = '無床診療所'
                         AND id NOT IN (SELECT facility_id FROM navi WHERE sched != '') LIMIT 1""").fetchone()[0]
    html = client.get(f"/facility/{cid}").text
    assert "の施設基準届出一覧｜MedilenZ</title>" in html and '"MedicalClinic"' in html


def test_city_and_area_pages():
    import sqlite3
    from urllib.parse import quote
    con = sqlite3.connect(appmod.DB_PATH)
    pref, city, area = con.execute(
        """SELECT p.name, f.city, f.area FROM facilities f JOIN prefs p ON p.code = f.pref_code
           WHERE f.ftype = '病院' AND f.area NOT LIKE '（%' LIMIT 1""").fetchone()
    r = client.get(f"/city/{quote(pref)}/{quote(city)}")
    assert r.status_code == 200 and f"<title>{pref}{city}の病院・診療所一覧" in r.text
    assert f'href="/area/{quote(pref)}/{quote(area)}"' in r.text   # パンくずから二次医療圏へ
    r = client.get(f"/area/{quote(pref)}/{quote(area)}")
    assert r.status_code == 200 and f"{area}医療圏（{pref}）の病院" in r.text
    assert f'href="/city/{quote(pref)}/{quote(city)}"' in r.text
    assert client.get(f"/city/{quote(pref)}/{quote('存在しない市')}").status_code == 404
    assert client.get(f"/area/{quote(pref)}/{quote('（二次医療圏不明）')}").status_code == 404
    # 都道府県ページから二次医療圏・市区町村へ、サイトマップにも載る
    assert f'href="/area/{quote(pref)}/{quote(area)}"' in client.get(f"/pref/{quote(pref)}").text
    assert f"/city/{quote(pref)}/{quote(city)}<" in client.get("/sitemap-static.xml").text


def test_kijun_page_hospitals_and_related():
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    name = con.execute(
        """SELECT k.name FROM kijun k WHERE EXISTS (SELECT 1 FROM kijun_rel r WHERE r.kijun_id = k.id)
           AND EXISTS (SELECT 1 FROM filings x JOIN facilities f ON f.id = x.facility_id
                       WHERE x.kijun_id = k.id AND f.ftype = '病院')
           ORDER BY k.n_facilities DESC LIMIT 1""").fetchone()[0]
    html = client.get(appmod.kijun_url(name)).text
    assert "届け出ている主な病院（許可病床数の多い順）" in html and 'href="/facility/' in html
    assert "一緒に届け出られていることが多い施設基準" in html
    # 関連の施設基準は自分自身を含まず、上位12件まで
    assert con.execute("SELECT COUNT(*) FROM kijun_rel WHERE kijun_id = rel_id").fetchone()[0] == 0
    assert con.execute("SELECT MAX(c) FROM (SELECT COUNT(*) c FROM kijun_rel GROUP BY kijun_id)").fetchone()[0] <= 12


def test_facility_summary_sentence():
    import re
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    fid = con.execute("SELECT facility_id FROM hstats WHERE beds > 0 AND dpc_total > 0 LIMIT 1").fetchone()[0]
    m = re.search(r'<p class="summary">(.*?)</p>', client.get(f"/facility/{fid}").text, re.S)
    assert m and "許可病床数は" in m.group(1) and "種類の施設基準を届け出ています" in m.group(1) and "退院患者数は年間" in m.group(1)


def test_specialty_page_and_grouped_items():
    """診療科から探す：説明つきの届出を選んで検索。item=1.2.3 のように「.」でまとめた値も1つずつ送った時と同じ検索になる。"""
    r = client.get("/specialty")
    assert r.status_code == 200
    assert "循環器内科" in r.text and "どんなものか" in r.text and "MedilenZが作ったもの" in r.text
    vals = re.findall(r'name="item" value="([\d.]+)"', r.text)
    assert len(vals) > 250
    # 区分をまとめた行（特定集中治療室管理料１〜３など）は、区分ごとのチェックボックスも持つ
    assert 'class="sp-grp"' in r.text and 'class="sp-subs"' in r.text
    ids = [vals[0].split(".")[0], vals[1].split(".")[0]]
    grouped = ".".join(ids)
    # まとめた値と、1つずつ送った値は同じ検索になる
    a = client.get(f"/search?item={grouped}&mode=or&ftype=病院")
    b = client.get("/search?" + "&".join(f"item={i}" for i in ids) + "&mode=or&ftype=病院")
    assert a.status_code == b.status_code == 200
    count = lambda html: re.search(r"([\d,]+)\s*件（", html).group(1)
    assert count(a.text) == count(b.text)
    assert "/specialty<" in client.get("/sitemap-static.xml").text
    assert 'href="/specialty"' in client.get("/").text


def test_yakkyoku_pages():
    """薬局を探す：トップ・検索・CSV・薬局・都道府県・市区町村・届出のページ。"""
    import csv as _csv
    import io
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    con.row_factory = sqlite3.Row
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'y_fac'").fetchone():
        pytest.skip("薬局のデータがありません（yakkyoku_cache.parquet）")
    assert con.execute("SELECT COUNT(DISTINCT pref_code) FROM y_fac").fetchone()[0] == 47
    f = con.execute("SELECT * FROM y_fac WHERE kihon IS NOT NULL AND chiiki IS NOT NULL AND city IS NOT NULL LIMIT 1").fetchone()
    assert len(f["id"]) == 10 and f["id"][2] == "4"       # 都道府県2桁＋薬局「4」＋医療機関番号7桁
    k1 = con.execute("SELECT id, name FROM y_kijun WHERE name = '調剤基本料１'").fetchone()
    k2 = con.execute("SELECT id, name FROM y_kijun WHERE name = '無菌製剤処理加算'").fetchone()

    r = client.get("/yakkyoku")
    assert r.status_code == 200 and "調剤基本料（薬局の基本の区分）" in r.text and "どんなものか" in r.text
    r = client.get(f"/yakkyoku/{f['id']}")
    assert r.status_code == 200 and f["name"] in r.text and '"@type": "Pharmacy"' in r.text and f["kihon"] in r.text
    assert client.get("/yakkyoku/0000000000").status_code == 404
    assert client.get("/yakkyoku/abc").status_code == 404
    assert client.get(f"/yakkyoku/pref/{quote(f['pref_name'])}").status_code == 200
    assert client.get(f"/yakkyoku/city/{quote(f['pref_name'])}/{quote(f['city'])}").status_code == 200
    r = client.get(f"/yakkyoku/kijun/{quote(k2['name'])}")
    assert r.status_code == 200 and "無菌" in r.text

    # いずれか／すべて：すべて（初期値）の方が少ない。CSVは選んだ届出ごとに○の列
    n = lambda html: int(re.search(r'class="count">([\d,]+) 件', html).group(1).replace(",", ""))
    any_ = n(client.get(f"/yakkyoku/search?pref=13&item={k1['id']}&item={k2['id']}&mode=or").text)
    all_ = n(client.get(f"/yakkyoku/search?pref=13&item={k1['id']}&item={k2['id']}").text)
    # 届け出ていない（nx）と列だけ（sx）
    only1 = n(client.get(f"/yakkyoku/search?pref=13&item={k1['id']}").text)
    assert n(client.get(f"/yakkyoku/search?pref=13&item={k1['id']}&nx={k2['id']}").text) == only1 - all_
    r = client.get(f"/yakkyoku/search?pref=13&item={k1['id']}&sx={k2['id']}")
    assert n(r.text) == only1 and 'name="sx" value="%d"' % k2["id"] in r.text
    assert client.get("/shika/items/suggest.json", params={"q": "在宅"}).json()
    db_all = con.execute("""SELECT COUNT(*) FROM (SELECT f.id FROM y_fac f JOIN y_filings fl ON fl.facility_id = f.id
                            WHERE f.pref_code = '13' AND fl.kijun_id IN (?, ?) GROUP BY f.id HAVING COUNT(DISTINCT fl.kijun_id) = 2)""",
                         (k1["id"], k2["id"])).fetchone()[0]
    assert 0 < all_ == db_all < any_
    r = client.get(f"/yakkyoku/search.csv?pref=39&item={k2['id']}")
    rows = list(_csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0][-1] == f"届出：{k2['name']}" and rows[1][:2] == ["39", "高知県"] and rows[1][-1] == "○"
    # サイトマップとヘッダーのメニュー
    # 薬局の個別ページは検索に出さない（2026年12月〜）。都道府県などの一覧はサイトマップに載せる
    assert "/sitemap-yakkyoku.xml" in client.get("/sitemap.xml").text
    sm = client.get("/sitemap-yakkyoku.xml").text
    assert f"/yakkyoku/{f['id']}<" not in sm and "/yakkyoku/pref/" in sm and "/yakkyoku/kijun/" in sm
    assert 'content="noindex,follow"' in client.get(f"/yakkyoku/{f['id']}").text
    # 市区町村のページも検索に出さない（2026年12月17日〜）。都道府県のページは出す
    assert "/yakkyoku/city/" not in sm
    assert 'content="noindex,follow"' in client.get(f"/yakkyoku/city/{quote(f['pref_name'])}/{quote(f['city'])}").text
    assert 'name="robots"' not in client.get(f"/yakkyoku/pref/{quote(f['pref_name'])}").text
    assert 'href="/yakkyoku"' in client.get("/").text


def test_shika_pages():
    """歯科診療所を探す：薬局と同じ仕組み（yakkyoku.Kind）で /shika/… のページを作る。"""
    import csv as _csv
    import io
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    con.row_factory = sqlite3.Row
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'd_fac'").fetchone():
        pytest.skip("歯科のデータがありません（shika_cache.parquet）")
    assert con.execute("SELECT COUNT(DISTINCT pref_code) FROM d_fac").fetchone()[0] == 47
    f = con.execute("SELECT * FROM d_fac WHERE kihon IS NOT NULL AND city IS NOT NULL LIMIT 1").fetchone()
    assert len(f["id"]) == 10 and f["id"][2] == "3"       # 都道府県2桁＋歯科「3」＋医療機関番号7桁
    k = con.execute("SELECT id, name FROM d_kijun WHERE name = '在宅療養支援歯科診療所１'").fetchone()

    r = client.get("/shika")
    assert r.status_code == 200 and "歯科診療所を探す" in r.text and "在宅（訪問歯科診療）" in r.text
    r = client.get(f"/shika/{f['id']}")
    assert r.status_code == 200 and f["name"] in r.text and '"@type": "Dentist"' in r.text and "口腔管理体制強化加算" in r.text
    assert client.get(f"/shika/pref/{quote(f['pref_name'])}").status_code == 200
    r = client.get(f"/shika/city/{quote(f['pref_name'])}/{quote(f['city'])}")
    assert r.status_code == 200 and "の薬局（" in r.text      # 同じ市区町村の薬局へのリンク
    assert client.get(f"/shika/kijun/{quote(k['name'])}").status_code == 200
    r = client.get(f"/shika/search.csv?pref=39&item={k['id']}")
    rows = list(_csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0][4] == "歯科診療所名" and rows[0][-1] == f"届出：{k['name']}" and rows[1][-1] == "○"
    # 薬局のページが歯科の設定に引きずられていない（同じ関数・テンプレートを使うので）
    assert '"@type": "Pharmacy"' in client.get(f"/yakkyoku/{con.execute('SELECT id FROM y_fac LIMIT 1').fetchone()[0]}").text
    assert "/sitemap-shika.xml" in client.get("/sitemap.xml").text
    sm = client.get("/sitemap-shika.xml").text
    assert f"/shika/{f['id']}<" not in sm and "/shika/pref/" in sm and "/shika/kijun/" in sm
    assert "/shika/city/" not in sm
    assert 'content="noindex,follow"' in client.get(f"/shika/city/{quote(f['pref_name'])}/{quote(f['city'])}").text
    assert 'href="/shika"' in client.get("/").text


def test_changes_pages():
    """新規届出・取り下げ（/changes）：名簿の比較の一覧・絞り込み・CSV、医療機関・施設基準ページの「動き」。"""
    import csv as _csv
    import io
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    con.row_factory = sqlite3.Row
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'kdiff'").fetchone() or \
            not con.execute("SELECT COUNT(*) FROM kdiff").fetchone()[0]:
        pytest.skip("名簿の比較のデータがありません（kijun_diff.parquet）")
    month = con.execute("SELECT MAX(month) FROM kdiff").fetchone()[0]
    n_new = con.execute("SELECT COUNT(*) FROM kdiff WHERE month = ? AND kind = '新規'", (month,)).fetchone()[0]
    n = lambda html: int(re.search(r'class="count">([\d,]+) 件', html).group(1).replace(",", ""))
    r = client.get("/changes")
    assert r.status_code == 200 and "noindex" not in r.text
    assert n(client.get(f"/changes?month={month}&kind=新規").text) == n_new
    # 県だけ選ぶと、その県の名簿が最後に更新された月になる
    p = con.execute("SELECT pref_code, MAX(month) AS m FROM kdiff GROUP BY pref_code ORDER BY m LIMIT 1").fetchone()
    r = client.get(f"/changes?pref={p['pref_code']}")
    assert n(r.text) == con.execute("SELECT COUNT(*) FROM kdiff WHERE pref_code = ? AND month = ?", (p["pref_code"], p["m"])).fetchone()[0]
    # 区分の変更は前の届出名と組になっている
    chg = con.execute("SELECT * FROM kdiff WHERE kind = '変更' LIMIT 1").fetchone()
    assert chg["prev_name"] and chg["prev_name"] != chg["kijun_name"]
    rows = list(_csv.reader(io.StringIO(client.get(f"/changes.csv?month={month}&kind=変更").content.decode("utf-8-sig"))))
    assert rows[0][8] == "動き" and rows[1][8] == "変更" and rows[1][10]
    # 医療機関ページ・施設基準ページ
    fid = con.execute("SELECT k.facility_id FROM kdiff k JOIN facilities f ON f.id = k.facility_id LIMIT 1").fetchone()[0]
    assert "届出の動き" in client.get(f"/facility/{fid}").text
    assert 'href="/changes"' in client.get("/").text


def test_changes_report():
    """月ごとのまとめ（/changes/report/{月}）：施設の種類ごとの件数が一覧（ft=で絞り込み）と一致し、サイトマップに載る。"""
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'kdiff'").fetchone() or \
            not con.execute("SELECT COUNT(*) FROM kdiff").fetchone()[0]:
        pytest.skip("名簿の比較のデータがありません")
    month = con.execute("SELECT MAX(month) FROM kdiff").fetchone()[0]
    r = client.get(f"/changes/report/{month}")
    assert r.status_code == 200 and "noindex" not in r.text
    links = re.findall(r'<a href="(/changes\?month=[^"]+)">([\d,]+)</a>', r.text)
    assert links
    for href, num in links[:6]:
        t = client.get(href.replace("&amp;", "&")).text
        assert re.search(r'class="count">([\d,]+) 件', t).group(1) == num
    n_h = con.execute("SELECT COUNT(*) FROM kdiff WHERE month = ? AND ftype = '病院' AND kind = '新規'", (month,)).fetchone()[0]
    assert f"ft=%E7%97%85%E9%99%A2&amp;kind=%E6%96%B0%E8%A6%8F\">{n_h:,}<" in r.text
    assert client.get("/changes/report/1999-01").status_code == 404
    assert f"/changes/report/{month}</loc>" in client.get("/sitemap-static.xml").text
    assert f"/changes/report/{month}" in client.get("/changes").text


def test_kijun_requirements():
    """主な施設基準ページの要件の要約（kijun_req.py）：名簿の届出名称と一致し、全国のページに出て、都道府県のページからリンクされる。"""
    import sqlite3
    from kijun_web.kijun_req import KIJUN_REQ
    con = sqlite3.connect(appmod.DB_PATH)
    names = {r[0] for r in con.execute("SELECT name FROM kijun")}
    missing = [n for n in KIJUN_REQ if n not in names]
    assert not missing, missing   # 届出名称が名簿と食い違うと、ページに出なくなる
    for n, req in KIJUN_REQ.items():
        assert req["sources"] and all(u.startswith("https://www.mhlw.go.jp/") for _, u in req["sources"])
        assert all(s in KIJUN_REQ for s in req["siblings"])
    n = "回復期リハビリテーション病棟入院料１"
    r = client.get(f"/kijun/{n}")
    assert r.status_code == 200 and 'id="req"' in r.text and "実績指数" in r.text and "施設基準の要件" in r.text
    pref = con.execute("""SELECT p.name FROM kijun_pref kp JOIN kijun k ON k.id = kp.kijun_id JOIN prefs p ON p.code = kp.pref_code
                          WHERE k.name = ? LIMIT 1""", (n,)).fetchone()[0]
    assert "#req" in client.get(f"/kijun/{n}/{pref}").text
    assert 'id="req"' not in client.get("/kijun/" + con.execute(
        "SELECT name FROM kijun WHERE name NOT IN (%s) LIMIT 1" % ",".join("?" * len(KIJUN_REQ)), list(KIJUN_REQ)).fetchone()[0]).text


def test_changes_shika_yakkyoku():
    """歯科・薬局の新規届出・取り下げ（/shika/changes・/yakkyoku/changes）：件数・CSV・施設ページの「動き」・/shika/{id}と衝突しない。"""
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    con.row_factory = sqlite3.Row
    for base, t, fac in (("/shika", "d_kdiff", "d_fac"), ("/yakkyoku", "y_kdiff", "y_fac")):
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (t,)).fetchone() or \
                not con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]:
            continue
        month = con.execute(f"SELECT MAX(month) FROM {t}").fetchone()[0]
        n_all = con.execute(f"SELECT COUNT(*) FROM {t} WHERE month = ?", (month,)).fetchone()[0]
        r = client.get(f"{base}/changes")
        assert r.status_code == 200 and 'class="cur" aria-current="page"' in r.text
        assert int(re.search(r'class="count">([\d,]+) 件', r.text).group(1).replace(",", "")) == n_all
        csv_text = client.get(f"{base}/changes.csv").content.decode("utf-8-sig")
        import csv as _csv
        import io
        assert sum(1 for r in _csv.reader(io.StringIO(csv_text)) if len(r) > 5) == n_all + 1   # 末尾の出典の行は除く
        fid = con.execute(f"SELECT k.facility_id FROM {t} k JOIN {fac} f ON f.id = k.facility_id LIMIT 1").fetchone()
        if fid:
            assert len(fid[0]) == 10 and "届出の動き" in client.get(f"{base}/{fid[0]}").text


def test_yk_index_merged_rows():
    """歯科・薬局のトップ：略称（受理記号）のチェックボックスで選び、「説明つき」の表は区分違いを1行にまとめて連動させる。"""
    for base in ("/shika", "/yakkyoku"):
        r = client.get(base)
        assert r.status_code == 200
        ids = re.findall(r'name="item" value="(\d+)" data-label=', r.text)
        assert ids and len(ids) == len(set(ids))   # 検索に送るチェックボックスは届出1つにつき1つ
        assert 'id="yk-filter"' in r.text and 'data-view="d"' in r.text
        for grp in re.findall(r'class="sp-grp" data-ids="([\d.]+)"', r.text):   # まとめた行の中身は略称の一覧にある
            assert set(grp.split(".")) <= set(ids)
        assert client.get(f"{base}/search?item={ids[0]}").status_code == 200


def test_facility_pages_show_navi_hours():
    """医療情報ネットとつながった医科・歯科・薬局のページに、診療科・診療時間・休診日と出典が出る。"""
    with appmod.db() as con:
        clinic = con.execute("""SELECT f.id FROM facilities f JOIN navi n ON n.facility_id = f.id
                                WHERE f.ftype = '無床診療所' AND n.sched != '' AND n.closed != '' LIMIT 1""").fetchone()[0]
        dent = con.execute("SELECT f.id FROM d_fac f JOIN navi n ON n.facility_id = f.id WHERE n.sched != '' LIMIT 1").fetchone()[0]
        pharm = con.execute("SELECT f.id FROM y_fac f JOIN navi n ON n.facility_id = f.id WHERE n.sched != '' LIMIT 1").fetchone()[0]
    html = _get(f"/facility/{clinic}")
    assert 'id="hours"' in html and "休診日" in html and 'class="hours"' in html
    assert "時点で医療機関が都道府県に報告した内容" in html and "の診療時間・診療科・施設基準" in html
    assert "http://https" not in html
    # 診療時間と施設基準はタブで分ける（パネルは両方HTMLに入っている）
    assert 'data-tab="hours"' in html and 'data-panel="hours"' in html and 'data-panel="kijun"' in html
    assert 'id="hours"' in _get(f"/shika/{dent}")
    p = _get(f"/yakkyoku/{pharm}")
    assert "営業時間" in p and ">営業<" in p


def test_homepage_link_under_name():
    """ホームページ（医療情報ネット）は医療機関名のすぐ下に出す。"""
    with appmod.db() as con:
        fid = con.execute("SELECT f.id FROM facilities f JOIN navi n ON n.facility_id = f.id WHERE n.url != '' LIMIT 1").fetchone()[0]
    html = _get(f"/facility/{fid}")
    assert html.index('class="hp-link"') < html.index('class="summary"')


def test_facility_pdf_with_qr():
    """医科・歯科・薬局のページをPDFで出せる（ページへのリンクボタンがあり、robots.txtで巡回させない）。"""
    with appmod.db() as con:
        fid = con.execute("SELECT id FROM facilities WHERE byosho_code IS NOT NULL LIMIT 1").fetchone()[0]
        dent = con.execute("SELECT id FROM d_fac LIMIT 1").fetchone()[0]
        pharm = con.execute("SELECT id FROM y_fac LIMIT 1").fetchone()[0]
    for path in (f"/facility/{fid}.pdf", f"/shika/{dent}.pdf", f"/yakkyoku/{pharm}.pdf"):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"] == "application/pdf", path
        assert r.content.startswith(b"%PDF") and b"/FontFile2" in r.content   # 日本語フォントを埋め込んでいる
    assert f'href="/facility/{fid}.pdf"' in client.get(f"/facility/{fid}").text
    assert client.get("/facility/000000000.pdf").status_code == 404
    assert "Disallow: /*.pdf" in client.get("/robots.txt").text


def test_favicon_and_site_name():
    """ファビコン（直下とstatic）と、トップのサイト名の構造化データ。"""
    assert client.get("/favicon.ico").headers["content-type"] == "image/x-icon"
    assert client.get("/apple-touch-icon.png").status_code == 200
    assert client.get("/static/favicon.svg").status_code == 200
    assert client.get("/site.webmanifest").json()["name"] == "MedilenZ"
    top = client.get("/").text
    assert 'rel="icon" href="/favicon.ico"' in top and '"@type": "WebSite"' in top and '"name": "MedilenZ"' in top
    assert '"@type": "WebSite"' not in client.get("/about").text   # サイト名の構造化データはトップだけ



def test_search_add_columns():
    """検索結果に「列を追加する」で病床数・稼働率・医師数などを足せ、CSVにも同じ列が入る。"""
    q = [("pref", "39"), ("ftype", "病院"), ("add", "beds"), ("add", "occ"), ("add", "doc")]
    r = client.get("/search", params=q)
    assert r.status_code == 200
    assert "列を追加する" in r.text and "病床稼働率" in r.text and "常勤医師数" in r.text
    assert 'name="add" value="occ" checked' in r.text
    t = client.get("/search.csv", params=q).text
    head = t.lstrip("﻿").splitlines()[0]
    assert head.endswith("許可病床数（床）,病床稼働率（%）,常勤医師数（人）")
    assert "在棟延べ数÷（許可病床数×365）" in t
    # 施設基準名で探した「届出1行ずつ」のCSVにも足せる
    t = client.get("/search.csv", params=[("pref", "39"), ("kx", "急性期看護補助体制加算"), ("add", "beds")]).text
    assert t.lstrip("﻿").splitlines()[0].endswith("許可病床数（床）")


def test_search_exclude_items():
    """「これがあって、あれがない」：item で届け出ている、nx で届け出ていない項目を指定できる。"""
    import sqlite3
    con = sqlite3.connect(str(appmod.DB_PATH))
    a, b = [r[0] for r in con.execute("SELECT id FROM items ORDER BY n_facilities DESC LIMIT 2")]
    base = [("pref", "13"), ("ftype", "病院")]

    def n(q):
        return int(re.search(r"([\d,]+) 件", client.get("/search", params=q).text).group(1).replace(",", ""))

    has_a, has_ab = n(base + [("item", a)]), n(base + [("item", a), ("item", b)])
    assert n(base + [("item", a), ("nx", b)]) == has_a - has_ab
    assert n(base) - n(base + [("nx", a)]) == has_a
    r = client.get("/search", params=base + [("item", a), ("nx", b)])
    assert "届け出ていない" in r.text
    assert "どれも届け出ていない" in client.get("/search.csv", params=base + [("nx", b)]).text
    assert f'name="nx" value="{b}" checked' in client.get("/", params=base + [("nx", b)]).text


def test_search_show_only_columns():
    """「列を追加する」の届出の列（sx）：絞り込まず、届け出ている施設に○。古い nxmode=show のURLも同じ意味で読む。"""
    import sqlite3
    con = sqlite3.connect(str(appmod.DB_PATH))
    a, b = [r[0] for r in con.execute("SELECT id FROM items ORDER BY n_facilities DESC LIMIT 2")]
    base = [("pref", "13"), ("ftype", "病院"), ("item", a)]

    def n(q):
        return int(re.search(r"([\d,]+) 件", client.get("/search", params=q).text).group(1).replace(",", ""))

    assert n(base + [("sx", b)]) == n(base) == n(base + [("nx", b), ("nxmode", "show")])
    t = client.get("/search.csv", params=base + [("sx", b)]).text.lstrip("\ufeff").splitlines()
    assert any(line.endswith(",○,○") for line in t) and any(line.endswith(",○,") for line in t)
    assert "列だけ表示した届出" in "\n".join(t)
    r = client.get("/search", params=base + [("sx", b)])
    assert 'name="sx" value="%d"' % b in r.text
    j = client.get("/items/suggest.json", params={"q": "地域包括"}).json()
    assert j and all(x["key"][0] in "ib" for x in j)


def test_gone_and_old_urls():
    """消したページ（/vision）は転送、名簿から消えた医療機関は410で事情を出す、ほかの404はGAに記録。"""
    import sqlite3
    r = client.get("/vision/高知県/中央", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"].startswith("/area/")
    con = sqlite3.connect(str(appmod.DB_PATH))
    row = con.execute("""SELECT facility_id FROM kdiff WHERE kind = '取り下げ'
                         AND facility_id NOT IN (SELECT id FROM facilities) LIMIT 1""").fetchone()
    if row:
        r = client.get(f"/facility/{row[0]}")
        assert r.status_code == 410 and "名簿から削除されました" in r.text
    r = client.get("/no-such-page")
    assert r.status_code == 404 and "page_not_found" in r.text


def test_grouped_items_any_within_group():
    """診療科から探すのまとめた行（item=12.13.14）は、行の中はいずれか、行どうしはすべて。"""
    import sqlite3
    con = sqlite3.connect(str(appmod.DB_PATH))
    ids = [r[0] for r in con.execute(
        """SELECT i.id FROM items i JOIN kijun kj ON kj.id = i.kijun_id
           WHERE kj.name LIKE '脳血管疾患等リハビリテーション料%' ORDER BY i.id""")]
    assert len(ids) >= 2
    g = ".".join(map(str, ids))

    def n(q):
        return int(re.search(r"([\d,]+) 件", client.get("/search", params=q).text).group(1).replace(",", ""))

    base = [("pref", "13"), ("ftype", "病院"), ("mode", "and")]
    assert n(base + [("item", g)]) == n(base + [("item", g), ("mode", "or")]) > 0
    assert n(base + [("item", str(i)) for i in ids]) < n(base + [("item", g)])
    assert f"item={g.replace('.', '.')}" in client.get("/search", params=base + [("item", g)]).text.replace("%2E", ".")


def test_ga_events_have_no_raw_template_code():
    """GAのイベントのJSに、Jinjaの式が{{ }}の外でそのまま出ていない（歯科・薬局の検索で一度あった）。"""
    for u in ["/shika/search?pref=39", "/yakkyoku/search?pref=13", "/search?pref=39"]:
        t = client.get(u).text
        assert "K.word ~" not in t and "content_group: K." not in t


def test_similar_and_compare():
    """医療機関ページの「似ている医療機関」と、比較ページ（表・CSV）。"""
    import sqlite3
    con = sqlite3.connect(str(appmod.DB_PATH))
    row = con.execute("""SELECT s.facility_id, s.other_id FROM similar s JOIN facilities f ON f.id = s.facility_id
                         WHERE f.ftype = '病院' AND s.basis = 'kijun' AND s.scope = 'area' AND s.rk = 1
                         AND EXISTS (SELECT 1 FROM similar t WHERE t.facility_id = s.facility_id AND t.basis = 'dpc')
                         LIMIT 1""").fetchone()
    assert row
    a, b = row
    r = client.get(f"/facility/{a}")
    assert "似ている医療機関" in r.text and f'name="id" value="{b}"' in r.text
    for label in ("届出が似ている", "病棟の構成が似ている", "診療実績が似ている"):
        assert label in r.text
    # 似ている医療機関への案内は、比べる元のデータ（病棟の構成・DPC・施設基準の一覧）のすぐ下に置く
    for basis in ("beds", "dpc", "kijun"):
        assert f'data-simgo="{basis}"' in r.text
    assert 'data-ga-sec="facility_similar_inline"' in r.text
    # 病床機能報告の医療機関コードは、1つの医療機関にだけつながる
    assert not con.execute("""SELECT byosho_code FROM facilities WHERE COALESCE(byosho_code, '') <> ''
                              GROUP BY byosho_code HAVING COUNT(*) > 1""").fetchall()
    r = client.get("/compare", params=[("id", a), ("id", b)])
    assert r.status_code == 200 and "医療機関を比べる" in r.text and "noindex" in r.text
    t = client.get("/compare.csv", params=[("id", a), ("id", b)]).text.lstrip("﻿").splitlines()
    assert t[0].startswith("項目,") and any(line.startswith("届出：") for line in t)
    assert client.get("/compare", params={"id": "000000000"}).status_code == 404
    assert "Disallow: /compare" in client.get("/robots.txt").text


def test_guide_articles_and_kijun_desc():
    for slug in appmod.GUIDES:
        r = client.get(f"/guide/{slug}")
        assert r.status_code == 200 and "<h1>" in r.text
        assert f"/guide/{slug}" in client.get("/sitemap-static.xml").text
    assert client.get("/guide/nothing").status_code == 404
    from kijun_web.kijun_desc import describe
    assert describe("外来感染対策向上加算") and describe("電子的診療情報連携体制整備加算２")
    r = client.get("/kijun/" + "外来感染対策向上加算")
    assert "class=\"summary\"" in r.text and "MedilenZがまとめた" in r.text


def test_howto_pages_and_top_tour():
    """使い方（写真つき）のページ：写真のファイルがあり、手順の番号が写真の印と合う。トップに画面の案内"""
    import json
    from pathlib import Path
    shots_dir = Path(appmod.HERE) / "static" / "howto"
    sizes = json.loads((shots_dir / "shots.json").read_text(encoding="utf-8"))
    sm = client.get("/sitemap-static.xml").text
    used = set()
    for slug in appmod.HOWTOS:
        r = client.get(f"/guide/howto/{slug}")
        assert r.status_code == 200 and "<h1>" in r.text
        names = re.findall(r'src="/static/howto/([\w-]+)\.webp"', r.text)
        assert names
        for n in names:
            assert (shots_dir / f"{n}.webp").exists() and n in sizes
            assert client.get(f"/static/howto/{n}.webp").status_code == 200
        used.update(names)
        # 手順の番号は 1 から途切れずに続く
        nums = [int(x) for x in re.findall(r'<span class="hw-num" aria-hidden="true">(\d+)</span>', r.text)]
        assert nums == list(range(1, len(nums) + 1))
        assert f"/guide/howto/{slug}" in sm and f"/guide/howto/{slug}" in client.get("/guide").text
    assert used == set(sizes)   # 撮った写真はどれかのページで使う
    assert client.get("/guide/howto/nothing").status_code == 404
    top = client.get("/").text
    assert 'id="tour-start"' in top and "tour_start" in top and "/guide/howto/list" in top
    assert "window.mlTourOn" in top and "window.mlTourOn" in client.get("/guide").text   # 案内の間はアンケートを出さない
    assert "/guide/howto/columns" in client.get("/search", params={"pref": "39", "ftype": "病院"}).text


def test_thin_facility_pages_noindex_and_out_of_sitemap():
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    thin = con.execute(
        """SELECT f.id FROM facilities f WHERE f.n_kijun <= 3 AND COALESCE(f.byosho_code, '') = ''
           AND NOT EXISTS (SELECT 1 FROM navi n WHERE n.facility_id = f.id) ORDER BY f.id LIMIT 1""").fetchone()[0]
    rich = con.execute("SELECT id FROM facilities WHERE n_kijun > 20 ORDER BY id LIMIT 1").fetchone()[0]
    assert 'content="noindex' in client.get(f"/facility/{thin}").text
    assert 'content="noindex' not in client.get(f"/facility/{rich}").text
    sm = client.get("/sitemap-facilities-0.xml").text
    assert "<url>" in sm and f"/facility/{thin}<" not in sm and f"/facility/{rich}<" in sm
    assert "<lastmod>" in sm


def test_only_hospital_pages_indexed():
    """検索に出す医療機関ページは病院だけ（2026年12月〜）。診療所は noindex でサイトマップにも無い。"""
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    sm = "".join(client.get(f"/sitemap-{p}.xml").text
                 for p in re.findall(r"/sitemap-(facilities-\d+)\.xml", client.get("/sitemap.xml").text))
    for ft in ("有床診療所", "無床診療所"):
        fid = con.execute("SELECT id FROM facilities WHERE ftype = ? AND n_kijun > 10 LIMIT 1", (ft,)).fetchone()[0]
        assert 'content="noindex,follow"' in client.get(f"/facility/{fid}").text
        assert f"/facility/{fid}<" not in sm
    n_hosp = con.execute(f"SELECT COUNT(*) FROM facilities f WHERE {appmod.INDEX_FAC_SQL}").fetchone()[0]
    assert sm.count("<url>") == n_hosp


def test_thin_list_pages_noindex_and_out_of_sitemap():
    """少ししか載らない一覧（施設基準×都道府県は10件未満、市区町村は1〜2件）は noindex で、サイトマップに無い。"""
    import sqlite3
    from urllib.parse import quote
    con = sqlite3.connect(appmod.DB_PATH)
    k, p = con.execute("""SELECT kj.name, pr.name FROM kijun_pref kp JOIN kijun kj ON kj.id = kp.kijun_id
                          JOIN prefs pr ON pr.code = kp.pref_code WHERE kp.n = 5 LIMIT 1""").fetchone()
    k2, p2 = con.execute("""SELECT kj.name, pr.name FROM kijun_pref kp JOIN kijun kj ON kj.id = kp.kijun_id
                            JOIN prefs pr ON pr.code = kp.pref_code WHERE kp.n >= 10 LIMIT 1""").fetchone()
    assert 'content="noindex' in client.get(appmod.kijun_url(k, p)).text
    assert 'content="noindex' not in client.get(appmod.kijun_url(k2, p2)).text
    sm = client.get("/sitemap-kijun.xml").text
    assert appmod.kijun_url(k, p) not in sm and appmod.kijun_url(k2, p2) in sm
    pc, c = con.execute("""SELECT p.name, f.city FROM facilities f JOIN prefs p ON p.code = f.pref_code
                           WHERE f.city IS NOT NULL GROUP BY f.pref_code, f.city HAVING COUNT(*) = 1 LIMIT 1""").fetchone()
    assert 'content="noindex' in client.get(appmod.city_url(pc, c)).text
    st = client.get("/sitemap-static.xml").text
    assert appmod.city_url(pc, c) not in st and appmod.city_url("高知県", "高知市") in st
    assert "/area/" in st


def test_local_and_kijun_pref_aggregates():
    """施設基準×都道府県・市区町村・二次医療圏のページに、そのページだけの集計が出る（1ページ目のみ）。"""
    r = client.get(appmod.kijun_url("一般病棟入院基本料", "高知県"))
    assert "都道府県別の順位" in r.text and "二次医療圏ごとの届出医療機関数" in r.text
    assert "都道府県別の順位" not in client.get(appmod.kijun_url("外来感染対策向上加算", "東京都") + "?page=2").text
    r = client.get(appmod.city_url("高知県", "高知市"))
    assert "<p class=\"loc-label\">許可病床数</p>" in r.text and "診療科で絞り込む" in r.text and "割合が高い施設基準" in r.text and "data-tags=\"sp:" in r.text and "件の一覧" in r.text
    assert "酸素の購入単価" not in r.text.split("割合が高い施設基準")[1].split("</table>")[0]
    r = client.get(appmod.area_url("高知県", "中央"))
    assert "<p class=\"loc-label\">許可病床数</p>" in r.text and "割合が高い施設基準" in r.text


def test_shika_yakkyoku_city_aggregates():
    """歯科・薬局の市区町村のページ：曜日・診療科で一覧を絞り込め、割合が高い届出から検索結果（同じ件数）へ移れる。"""
    import re
    from kijun_web import yakkyoku as ymod
    for K in ymod.KINDS:
        r = client.get(K.city_url("高知県", "高知市"))
        assert r.status_code == 200
        assert "開いている曜日で絞り込む" in r.text and 'data-flt="day:土"' in r.text and "data-tags=\"day:" in r.text
        links = re.findall(r'<a href="([^"]+)">(\d+)件の一覧', r.text)
        assert links
        href, n = links[0]
        assert f"{K.base}/search?" in href
        t = re.sub(r"<[^>]+>", " ", client.get(href.replace("&amp;", "&")).text)
        assert re.search(rf"(?<!\d){n}\s*件", t.replace(",", ""))


def test_search_sort():
    """検索結果は見出しで並べ替えられ、ページ送り・CSVも同じ並び。値の無い医療機関は向きによらず最後。"""
    import re
    base = "/search?pref=01&ftype=病院&add=amb"
    vals = lambda h: [int(x.replace(",", "")) for x in re.findall(r'<td class="num">([\d,]+)<small class="muted">件', h)]
    d = vals(client.get(base + "&sort=amb&order=desc").text)
    a = vals(client.get(base + "&sort=amb&order=asc").text)
    assert d == sorted(d, reverse=True) and a == sorted(a) and d[0] > a[0]
    h = client.get(base + "&sort=amb&order=desc").text
    assert "sort=amb&amp;order=desc&amp;page=2" in h and "並び順：救急車の受入件数の多い順" in h
    rows = client.get("/search.csv?pref=01&ftype=病院&add=amb&sort=amb&order=desc").text.splitlines()[1:6]
    nums = [int(r.rsplit(",", 1)[1]) for r in rows]
    assert nums == sorted(nums, reverse=True)
    assert client.get(base + "&sort=bogus").status_code == 200   # 知らない列は無視


def test_similar_same_area_is_same_prefecture():
    """「同じ二次医療圏」の似ている医療機関は、同じ県の同じ医療圏だけ（西部・中部などの名前は県をまたいで重なる）。"""
    con = appmod.sqlite3.connect(appmod.DB_PATH)
    bad = con.execute("""SELECT COUNT(*) FROM similar s JOIN facilities a ON a.id = s.facility_id
                         JOIN facilities o ON o.id = s.other_id
                         WHERE s.scope = 'area' AND (a.pref_code <> o.pref_code OR a.area <> o.area)""").fetchone()[0]
    assert bad == 0


def test_facility_work_env():
    """医療機関ページの「働く環境に関係する届出」：負担軽減・賃上げの届出を抜き出し、内訳（看護補助の配置など）も出す。"""
    h = client.get("/facility/070411489").text   # 福島労災病院
    box = h.split('<div class="work-env"')[1].split("</div>")[0]
    assert "看護職員の負担を軽くする体制" in box and "急性期看護補助体制加算" in box and "医師事務作業補助体制加算" in box
    assert "夜間100対１" in box
    assert '<div class="work-env"' not in client.get("/facility/471110843").text   # 該当する届出の無い診療所には出さない


def test_facility_idle_wards_and_plan():
    """病床機能報告の休棟中の病棟・翌年の予定・稼動0床の理由（病院の記入）を医療機関ページに出す。"""
    h = client.get("/facility/080110478").text   # 総合病院水戸協同病院
    assert "休棟中の病棟・" in h and "看護師不足で配置できない為" in h and "廃止予定" in h


def test_feedback_link():
    """各ページの下に「このページの誤り・改善案を送る」（Googleフォーム、ページのURLを事前入力）。"""
    h = client.get("/facility/070411489").text
    assert "このページの誤り・改善案を送る" in h
    assert "entry.1364693008=https%3A%2F%2Fmedilenz.jp%2Ffacility%2F070411489" in h


def test_facility_surgery_and_patient_flow():
    """病院ページに様式2の手術の実績・病棟の患者の出入り（救急医療入院・退院先・分娩）・非常勤（常勤換算）を出す。"""
    h = client.get("/facility/390110406").text   # 近森病院（高知）
    assert '<h2>手術<small class="h-sub">令和6年4月〜令和7年3月' in h and "6,816件" in h and "部位ごとの手術の件数" in h
    assert '<h2>救急・入院と退院<small class="h-sub">令和6年4月〜令和7年3月' in h and "家庭へ退院" in h and "予定外の救急医療入院" in h
    assert "非常勤 8.6人（常勤換算）" in h and '<h2>職員<small class="h-sub">病院全体・常勤' in h and "診療放射線技師" in h
    # 概要の「主な数字」に手術の件数（同じ報告年度の分だけ）
    assert "手術（年間）" in h
    assert client.get("/facility/390110406.pdf").status_code == 200


def test_search_add_surgery_columns():
    """検索結果に手術・分娩の件数を列として足し、並べ替えられる。"""
    h = client.get("/search?pref=39&add=stot&add=birth&sort=surg_total").text
    assert "手術の件数（様式2）" in h and "分娩件数" in h and "6,816" in h


def test_kubun_page_requirements_list_and_cofiled():
    """入院基本料の区分のページ：主な施設基準（一次資料の要約）・届け出ている病院・一緒に届け出られていることが多い施設基準。
    件数のリンク先（検索結果）の件数が表の数字と同じ。"""
    kb = client.get("/kubun/" + quote("一般病棟入院基本料") + "/" + quote("急性期病院Ｂ一般入院料"))
    assert kb.status_code == 200
    h = kb.text
    assert "1日1,643点" in h and "21日以内" in h and "001776040.pdf" in h and "要件のすべてではありません" in h
    kb_id = _kubun_id("一般病棟入院基本料", "急性期病院Ｂ一般入院料")  # IDは名簿の区分の顔ぶれで変わるので名前から引く
    assert f"/search?kb={kb_id}" in h and "急性期病院Ａ一般入院料" in h and "noindex" not in h
    n_k = int(re.search(r"届け出ている医療機関（全国）</div><div class=\"v\">([\d,]+)", h).group(1).replace(",", ""))
    assert client.get(f"/search?kb={kb_id}").text.count(f"{n_k:,} 件") >= 1
    m = re.search(r'<a class="cof-list" href="(/search\?[^"]*kb=' + str(kb_id) + r'[^"]*)">両方を届け出ている([\d,]+)件の一覧</a>', h)
    assert m
    assert f"{m.group(2)} 件" in client.get(m.group(1).replace("&amp;", "&")).text
    # 施設基準のページの区分の内訳から区分のページへ
    assert "/kubun/" in client.get("/kijun/" + quote("一般病棟入院基本料")).text
    assert "/kubun/" in client.get("/sitemap-kijun.xml").text
    assert client.get("/kubun/" + quote("一般病棟入院基本料") + "/" + quote("存在しない区分")).status_code == 404


def test_kubun_requirements_for_every_inpatient_type():
    """急性期病院Ａ/Ｂ以外の入院基本料の区分にも、告示・点数表から確かめた主な施設基準を出す。
    区分の名前は入院基本料をまたいで重なるので（７対１入院基本料など）、入院基本料ごとに別の内容になる。"""
    def page(kj, name):
        r = client.get("/kubun/" + quote(kj) + "/" + quote(name))
        assert r.status_code == 200
        return r.text
    h = page("一般病棟入院基本料", "急性期一般入院料１")
    assert "1日1,874点" in h and "16日以内" in h and "001675854.pdf" in h and "001686842.pdf" in h
    assert "1日1,901" not in h and "001776040.pdf" not in h
    assert "1日901〜2,035点" in page("療養病棟入院基本料", "入院料１")
    assert "医療区分2・3の患者が8割以上" in page("療養病棟入院基本料", "入院料１")
    assert "1日1,836点" in page("結核病棟入院基本料", "７対１入院基本料")
    assert "1日1,749点" in page("障害者施設等入院基本料", "７対１入院基本料")
    assert "1日1,904点" in page("専門病院入院基本料", "７対１入院基本料")
    assert "1日1,519点" in page("精神病棟入院基本料", "急性期病院Ａ精神病棟１０対１入院基本料")
    assert "一般病棟 2,146点" in page("特定機能病院入院基本料", "特定機能病院Ａ７対１入院基本料")
    yu = page("有床診療所入院基本料", "入院基本料１")
    assert "14日以内1,027点" in yu and "7人以上" in yu
    # 意味を確かめられない区分（旧い書き方など）には要件を出さない
    assert "主な施設基準" not in page("有床診療所療養病床入院基本料", "８割以上")


def test_indexnow_key_file():
    """IndexNow の鍵のファイルがサイト直下にあり、中身が鍵そのもの。"""
    r = client.get(f"/{appmod.INDEXNOW_KEY}.txt")
    assert r.status_code == 200 and r.text == appmod.INDEXNOW_KEY


def test_method_page():
    """データの作り方と精度：つなぎ方の件数・訂正の方針・更新履歴があり、サイトマップとフッターから辿れる。"""
    r = client.get("/method")
    assert r.status_code == 200
    for s in ("ほかのデータとのつなぎ方", "誤りの訂正", "更新履歴", "【訂正】", "外来機能報告", "医療情報ネット"):
        assert s in r.text
    assert "/method<" in client.get("/sitemap-static.xml").text
    assert 'href="/method"' in client.get("/").text


def test_facility_ward_detail():
    """病棟票の詳細：病棟の職員（常勤換算・100床あたり）、病棟ごとの診療科・建物、リハビリ、看護必要度、退院後の在宅医療。"""
    h = client.get("/facility/390110406").text   # 近森病院（高知）
    assert "病棟の職員" in h and "100床あたり 85.3人" in h and "本館5C階病棟" in h and "循環器内科" in h
    assert "そのほかの職種" not in h and ">薬剤師</th>" in h and ">臨床工学技士</th>" in h   # 職種はまとめず1職種1列
    assert "重症度、医療・看護必要度の基準を満たす患者の割合" in h and "40.3%" in h
    assert "A2点以上かつB3点以上" not in h   # この病院のどの病棟にも値の無い項目の列は出さない
    assert "退院後1か月以内の在宅医療の予定" in h
    h = client.get("/facility/390113756").text   # 高知西病院（回復期リハビリテーション病棟入院料1）
    assert "リハビリテーション" in h and "44.1" in h and "専従の常勤の理学療法士3・作業療法士2・言語聴覚士1以上" in h
    assert "1975年" in h and "鉄筋コンクリート造" in h
    assert client.get("/facility/390113756.pdf").status_code == 200


def test_ward_score():
    """病棟の職員の偏差値：同じ入院料の全国の病棟と比べた位置。数字から計算方法（/method#ward-score）へリンク。"""
    h = client.get("/facility/390113756").text
    assert 'class="zval" href="/method#ward-score">' in h and "病棟と比較" in h and 'data-wm="z"' in h
    assert 'data-mode="n"' in h and '<span data-m="p">' in h   # 人数／100床あたり／偏差値を切り替え、1セル1つの数字
    m = client.get("/method").text
    assert 'id="ward-score"' in m and "四分位範囲÷1.349" in m and "急性期一般入院料1" in m
    assert "医療の内容や質を評価するものではありません" in m


def test_search_add_ward_staff_columns():
    """検索結果の「列を追加する」に病棟の職員（常勤換算・100床あたり）。CSVにも列と注記。"""
    q = "pref=39&add=wns&add=wns100&add=wah&sort=w_ns100"
    h = client.get("/search?" + q).text
    assert "病棟の看護師（100床あたり）" in h and "病棟の職員は7月1日時点" in h
    csv = client.get("/search.csv?" + q).content.decode("utf-8-sig")
    assert "病棟の看護師（常勤換算）" in csv and "100床当たり常勤換算従事者数" in csv
    # 職種はまとめない。前にPT・OT・STを1列にしていた add=wreh は3つの列になる
    h = client.get("/search?pref=39&add=wreh").text
    assert "病棟の理学療法士（常勤換算）" in h and "病棟の作業療法士（常勤換算）" in h and "病棟の言語聴覚士（常勤換算）" in h
    assert "理学療法士・作業療法士・言語聴覚士" not in h


def test_facility_roles_and_search():
    """概要に救急の認定・告示と承認（病床機能報告の病院票、病院の報告）を出し、押すと同じ県の一覧へ。
    ページに書いた件数と、検索結果の件数が一致する。"""
    html = client.get("/facility/390110406").text   # 近森病院
    ov = html[html.index('data-panel="overview"'):html.index('data-panel="care"')]
    m = re.search(r'<a class="role" href="/search\?pref=39&amp;role=sanji"[^>]*>三次救急医療施設<small>高知県内 (\d+)件', ov)
    assert m, "三次救急の表示がない"
    assert "地域医療支援病院" in ov
    res = client.get("/search?pref=39&role=sanji").text
    assert f'<div class="count">{m.group(1)} 件' in res
    assert "三次救急医療施設" in res and "○" in res
    # 条件表にも出る
    assert 'name="role" value="sanji"' in client.get("/").text
    # CSVは病院票の書き方（有り／無し）
    csv = client.get("/search.csv?pref=39&role=sanji").text
    assert "三次救急医療施設" in csv.splitlines()[0] and ",有り" in csv
    # 救急の認定・告示が無い病院は「認定・告示なし」
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    fid = con.execute("""SELECT facility_id FROM hstats WHERE r_sanji = 0 AND r_niji = 0 AND r_kokuji = 0 LIMIT 1""").fetchone()[0]
    assert "認定・告示なし" in client.get(f"/facility/{fid}").text


def test_role_any_mode():
    """救急・承認を2つ以上選んだ時、「いずれかに当てはまる」（rmode=or）も選べる。初期値は「すべて」。"""
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    both, either = con.execute("""SELECT SUM(r_sanji = 1 AND r_niji = 1), SUM(r_sanji = 1 OR r_niji = 1)
        FROM hstats h JOIN facilities f ON f.id = h.facility_id WHERE f.pref_code = '13'""").fetchone()
    assert either > both
    res = client.get("/search?pref=13&role=sanji&role=niji").text
    assert f'<div class="count">{both:,} 件' in res
    res = client.get("/search?pref=13&role=sanji&role=niji&rmode=or").text
    assert f'<div class="count">{either:,} 件' in res
    assert "いずれか：三次救急医療施設・二次救急医療施設" in res
    csv = client.get("/search.csv?pref=13&role=sanji&role=niji&rmode=or").text
    assert sum(1 for l in csv.splitlines() if l.startswith("13,")) == either
    # 条件を変更して戻ると、条件表の切り替えが「いずれか」のまま
    top = client.get("/?pref=13&role=sanji&role=niji&rmode=or").text
    box = top[top.index('id="ct-rmode"'):top.index("</div>", top.index('id="ct-rmode"'))]
    assert 'value="or" checked' in box and "hidden" not in box.split(">")[0]
    # 1つだけなら rmode は無視し、条件表の切り替えも隠す
    assert 'id="ct-rmode" hidden' in client.get("/?role=niji&rmode=or").text


def test_facility_kijun_list_mobile_compact_css():
    """スマホでは施設基準の届出一覧を1つの届出ずつ詰める（見出し行を隠し、行をflexにする）。"""
    from pathlib import Path
    css = (Path(appmod.__file__).parent / "static" / "style.css").read_text()
    assert "table.kj-list thead { display: none; }" in css
    assert 'class="kj-list"' in client.get("/facility/390110406").text


def test_index_item_filter_marks_and_aliases():
    """トップの「届出を探す」：合った文字に印を付け、件数を出し、ICUなどの呼び方でも探せる。Enterで送信しない。"""
    h = client.get("/").text
    assert "window.mlMark" in h and 'id="ct-fcount"' in h
    assert "const ALIAS = {" in h and "icu" in h
    # 検索結果の「列を追加する」の候補も同じ呼び方で出る
    heads = [x["title"] for x in client.get("/items/suggest.json", params={"q": "ICU"}).json()]
    assert heads and all("集中治療室" in t for t in heads)
    assert 'ffilter.addEventListener("keydown"' in h


def test_shika_yakkyoku_specialty_filter_marks():
    """歯科・薬局・診療科から探すの「届出を探す」も医科のトップと同じく、印と件数を出す。"""
    for path, fid in (("/shika", "yk-fcount"), ("/yakkyoku", "yk-fcount"), ("/specialty", "sp-fcount")):
        h = client.get(path).text
        assert f'id="{fid}"' in h and "mlMark(" in h, path
        assert '<span class="nm">' in h, path
    h = client.get("/shika").text
    assert '<span class="d">' in h and 'list.classList.toggle("finding"' in h


def test_search_sort_by_added_kijun_column():
    """「列を追加する」で足した届出の列を押すと、届け出ている医療機関を先に並べる（CSVも同じ並び）。
    列を足した後も「列を追加する」の一覧は閉じたままで、足した列の名前を見出しに出す。"""
    import re as _re
    base = "/search?pref=39&ftype=%E7%97%85%E9%99%A2&sx=78&add=beds"
    h = client.get(base).text
    assert "sort=i78" in h
    assert '<details class="add-cols">' in h and "add-cols-cur" in h
    h = client.get(base + "&sort=i78&order=desc").text
    assert "届け出ている医療機関を先" in h
    rows = h.split("<tbody>")[1].split("</tbody>")[0].split("<tr>")[1:]
    marks = ['class="ok"' in r for r in rows]
    n = sum(marks)
    assert n > 0 and all(marks[:n]) and not any(marks[n:])
    csv_rows = client.get("/search.csv?pref=39&ftype=%E7%97%85%E9%99%A2&sx=78&sort=i78&order=desc").text.splitlines()[1:]
    flags = [r.endswith(",○") for r in csv_rows if _re.match(r"^39,高知県,", r)]
    k = sum(flags)
    assert k == n or k >= n   # 1ページ目に収まらない場合もCSVは全件で○が先
    assert all(flags[:k]) and not any(flags[k:])
    # 選んでいない届出の列では並べ替えない（元の並び）
    assert client.get(base + "&sort=i99999").status_code == 200


def _db():
    import sqlite3
    con = sqlite3.connect(appmod.DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def test_dpc_linked_by_facility_and_similar_for_low_pref_codes():
    """DPCは施設基準の医療機関（facility_id）でつなぐ。都道府県コード01〜09の病院にも「診療実績が似ている」がある
    （病床機能報告のコードの先頭の0が落ちて、つながっていなかった。2026年12月）。"""
    con = _db()
    assert con.execute("SELECT COUNT(*) FROM similar WHERE basis = 'dpc' AND facility_id < '100000000'").fetchone()[0] > 1000
    # 1つの医療機関に同じ年度の告示番号は1つだけ、1つの告示番号に医療機関は1つだけ
    assert con.execute("SELECT COUNT(*) FROM (SELECT 1 FROM dpc_hosp GROUP BY year, facility_id HAVING COUNT(*) > 1)").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM (SELECT 1 FROM dpc_hosp GROUP BY year, kokuji HAVING COUNT(*) > 1)").fetchone()[0] == 0
    # 病床機能報告とつながらないが、DPCを名前で直接つないだ病院
    fid = con.execute("SELECT facility_id FROM dpc_hosp WHERE code IS NULL AND year = (SELECT MAX(year) FROM dpc_hosp) LIMIT 1").fetchone()[0]
    r = client.get(f"/facility/{fid}")
    assert r.status_code == 200 and "退院患者の内訳（DPC）" in r.text


def test_dpc_period_label():
    assert appmod.dpc_period(2024) == "2024年6月〜2025年5月"   # 令和6年度の集計条件：「1年度は6月から翌5月」
    assert appmod.dpc_period(2023) == "2023年4月〜2024年3月"


def test_gaiji_replaced():
    """名簿の外字（私用領域の文字）は漢字か〓に置き換わり、名前で探せる（例：榊原記念病院）。"""
    import re
    from kijun_web import gaiji
    con = _db()
    pua = re.compile("[-]")
    for t in ("facilities", "d_fac", "y_fac"):
        assert not any(pua.search(n or "") or pua.search(a or "")
                       for n, a in con.execute(f"SELECT name, address FROM {t}")), t
    assert gaiji.fix("原記念病院") == "榊原記念病院" and gaiji.fix("") == "〓"
    assert gaiji.fix("つるぎ町半田中") == "つるぎ町半田中藪"
    r = client.get("/facilities/suggest.json?q=榊原記念病院").json()
    assert any("榊原記念病院" in x["name"] for x in r)
    r = client.get("/facilities/suggest.json?q=柗本内科").json()
    assert any("柗本内科クリニック" in x["name"] for x in r)


def test_dpc_area_condition_and_old_urls():
    """分野ごとの手術ありの退院患者数で絞り込める。以前のURL（dm05=500）も同じ条件として読む。"""
    con = _db()
    n = con.execute("""SELECT COUNT(*) FROM dpc_key_fac k JOIN facilities f ON f.id = k.facility_id
                       WHERE f.pref_code = '13' AND k.key = 'm05' AND k.n >= 500""").fetchone()[0]
    assert n > 0
    for url in ("/search?pref=13&dm05=500", "/search?pref=13&dx=m05:500", "/search?pref=13&dx=m05&dxnm05=500"):
        html = _get(url)
        assert "心臓・血管の手術あり 500件以上" in html and f"{n:,} 件" in html, url
    csv_text = client.get("/search.csv?pref=13&dm05=500").text
    assert "心臓・血管の手術あり（DPC退院患者数・件）" in csv_text and len(csv_text.strip().splitlines()) >= n + 1
    top = _get("/?pref=13&dm05=500")
    assert 'name="dxnm05" min="1" step="1" inputmode="numeric" value="500"' in top
    # 近森病院の値はDPCの最新年度の「循環器系疾患・手術あり」の退院患者数と同じ
    dy = int(con.execute("SELECT value FROM meta WHERE key = 'hstats_dpc_year'").fetchone()[0])
    v = con.execute("SELECT n_surg FROM dpc_mdc WHERE facility_id = '390110406' AND year = ? AND mdc = 'MDC05'", (dy,)).fetchone()[0]
    assert v and con.execute("SELECT n FROM dpc_key_fac WHERE facility_id = '390110406' AND key = 'm05'").fetchone()[0] == v
    # 「－」（10件未満または0件）は0にしない
    assert con.execute("SELECT COUNT(*) FROM dpc_key_fac WHERE n <= 0").fetchone()[0] == 0


def test_dpc_old_params_map_to_new_keys():
    """以前の条件・列・並べ替えのURL（xpci・dsurg・add=xpci・sort=x_pci・xabl）が新しいキーで動く。"""
    con = _db()
    legacy = dict(x.split("=", 1) for x in con.execute("SELECT value FROM meta WHERE key = 'dpc_legacy'").fetchone()[0].split())
    assert set(legacy) == {"abl", "tkr"}
    assert all(con.execute("SELECT 1 FROM dpc_item WHERE key = ?", (k,)).fetchone() for k in legacy.values())
    assert "PCI 100件以上" in _get("/search?pref=13&xpci=100")
    assert "手術あり（すべての分野） 1,000件以上" in _get("/search?pref=13&dsurg=1000")
    r = client.get("/search?pref=39&add=xpci&sort=x_pci&order=desc").text
    top = con.execute("""SELECT f.name FROM dpc_key_fac k JOIN facilities f ON f.id = k.facility_id
                         WHERE k.key = 'pci' AND f.pref_code = '39' ORDER BY k.n DESC LIMIT 1""").fetchone()[0]
    assert re.search(r'<td><a href="/facility/\d+">([^<]+)</a>', r).group(1) == top
    assert "カテーテルアブレーション" in _get("/search?pref=13&xabl=50")


def test_dpc_suggest_kinds_and_aliases():
    """病気・治療の候補：まとめ・治療・病気・手術あり・分野の種類つき。略称（PCI・TAVI）や「がん」でも探せる。"""
    r = client.get("/dpc/suggest.json").json()
    assert r and {"key", "head", "kind", "n"} <= set(r[0]) and r[0]["kind"] == "まとめ"
    assert any(x["kind"] == "治療" for x in r) and any(x["kind"] == "分野" for x in r)
    pci = client.get("/dpc/suggest.json?q=PCI").json()
    assert pci[0]["key"] == "pci" and any(x["kind"] == "治療" and x["key"].startswith("t05") for x in pci)
    assert any("TAVI" in x["head"] for x in client.get("/dpc/suggest.json?q=tavi").json())
    gan = client.get("/dpc/suggest.json?q=" + quote("胃がん")).json()
    assert any(x["key"] == "060020" for x in gan) and any(x["kind"] == "治療" for x in gan)
    cat = client.get("/dpc/suggest.json?q=" + quote("白内障")).json()
    assert any(x["key"] == "s020110" and x["kind"] == "手術あり" for x in cat)
    # ICD-10の病名（電子点数表）とふだんの呼び方でも病気が見つかり、どの病名で見つかったかを出す
    amd = client.get("/dpc/suggest.json?q=" + quote("加齢黄斑変性")).json()
    assert {x["key"] for x in amd} >= {"020200", "s020200"} and "加齢黄斑変性" in amd[0]["sub"]
    dr = client.get("/dpc/suggest.json?q=" + quote("糖尿病網膜症")).json()
    assert any(x["key"] == "s020180" for x in dr)


def test_dpc_area_children():
    """分野（目の手術ありなど）の内訳：その分野の病気の手術ありと治療を、全国の人数の多い順に返す"""
    kids = client.get("/dpc/children.json?key=m02").json()
    keys = [x["key"] for x in kids]
    assert {"s020110", "s020220", "s020200", "s020230"} <= set(keys) and keys[0] == "s020110"
    assert all(k.startswith(("s02", "t02")) for k in keys) and any(k.startswith("t") for k in keys)
    assert any(x["label"] == "黄斑、後極変性（黄斑円孔など）" for x in kids)
    assert client.get("/dpc/children.json?key=020110").json() == []
    assert client.get("/dpc/children.json?key=mall").json() == []


def test_dpc_treatment_items_are_isolable():
    """治療の項目は、電子点数表で手術の区分が分けられるものだけ（区分97・99を含まない）。
    名前を付けた治療（TX_LABELS）はどれもDBにある。"""
    from kijun_web import dpc_topics
    con = _db()
    keys = {r[0] for r in con.execute("SELECT key FROM dpc_item WHERE kind = 'tx'")}
    assert len(keys) > 200 and set(dpc_topics.TX_LABELS) <= keys
    for key, brs in con.execute("SELECT key, branches FROM dpc_item WHERE kind = 'tx'"):
        assert "-97" not in brs and "-99" not in brs, (key, brs)
    # TUR-BT（膀胱腫瘍の経尿道的切除）は膀胱を取る手術と別の項目
    ops = con.execute("SELECT ops FROM dpc_item WHERE key = 't110070c05a'").fetchone()[0]
    assert "経尿道的手術" in ops and "全摘" not in ops
    # 近森病院のPCI（急性心筋梗塞＋狭心症）は2つの治療の合計
    n = dict(con.execute("""SELECT key, n FROM dpc_key_fac WHERE facility_id = '390110406'
                            AND key IN ('pci', 't0500302440', 't05005078c0')""").fetchall())
    assert n["pci"] == n["t0500302440"] + n["t05005078c0"]


def test_dpc_search_sorts_by_chosen_item_and_csv():
    con = _db()
    n = con.execute("""SELECT COUNT(*) FROM dpc_key_fac k JOIN facilities f ON f.id = k.facility_id
                       WHERE k.key = '060020' AND k.n >= 100 AND f.pref_code = '13'""").fetchone()[0]
    r = client.get("/search?pref=13&dx=060020:100")
    assert r.status_code == 200 and f"{n:,} 件" in r.text and "胃の悪性腫瘍 100件以上" in r.text
    # 条件で選ぶと、何もしなくてもその人数の多い順に並ぶ
    r = client.get("/search?pref=39&ftype=" + quote("病院") + "&dx=050030")
    top = con.execute("""SELECT f.name FROM dpc_key_fac k JOIN facilities f ON f.id = k.facility_id
                         WHERE k.key = '050030' AND f.pref_code = '39' ORDER BY k.n DESC LIMIT 1""").fetchone()[0]
    assert re.search(r'<td><a href="/facility/\d+">([^<]+)</a>', r.text).group(1) == top
    # 選んだ治療に入る手術（電子点数表）を結果の表の上に出す
    r = client.get("/search?pref=13&dx=t0500702f93").text
    assert "電子点数表で次の手術だけが入る区分の合計" in r and "経皮的カテーテル心筋焼灼術" in r
    assert r.index('class="dpc-def') < r.index('<table class="results"')
    csv = client.get("/search.csv?pref=13&dx=060020:100&dxs=pci").text
    assert "胃の悪性腫瘍（DPC退院患者数・件）" in csv and "PCI（DPC退院患者数・件）" in csv
    assert "診断群分類（DPC）電子点数表" in csv


def test_dpc_treatments_on_facility_page():
    """病院ページに、その病院の治療ごとの退院患者数（多い順）と県内の順位。順位はその治療で並べた検索結果へ。"""
    con = _db()
    r = client.get("/facility/390110406").text
    assert "治療ごとの退院患者数" in r and "カテーテルアブレーション" in r and "病気ごとの退院患者数" in r
    n = con.execute("SELECT n FROM dpc_key_fac WHERE facility_id = '390110406' AND key = 't0500702f93'").fetchone()[0]
    rank = 1 + con.execute("""SELECT COUNT(*) FROM dpc_key_fac k JOIN facilities f ON f.id = k.facility_id
                              WHERE k.key = 't0500702f93' AND f.pref_code = '39' AND k.n > ?""", (n,)).fetchone()[0]
    assert f'dx=t0500702f93">{rank}位' in r or f'dx=t0500702f93" title' in r
    assert "悪性腫瘍・主な手術の年度ごとの推移" not in r
    assert client.get("/facility/390110406.pdf").status_code == 200


def test_dpc_disease_parquet_has_no_duplicates_and_transfusion_column():
    """疾患別手術別集計：同じ年度・告示番号・病気・手術の区分は1行（年度の途中で合併・移転した病院は合計）。
    「97（輸血以外の再掲）」は区分97の内数なので97の件数を超えない。"""
    import pandas as pd
    from pathlib import Path
    d = pd.read_parquet(Path(__file__).resolve().parents[2] / "dpc_disease_cache.parquet")
    assert not d.duplicated(["年度", "告示番号", "dpc6", "手術"]).any()
    nt = d[d["件数_輸血以外"].notna()]
    assert (nt["手術"] == "97").all() and (nt["件数_輸血以外"] <= nt["件数"]).all()


def test_dpc_merged_hospitals_add_up():
    """年度の途中で合併・移転した病院は同じ告示番号が2行ある（合併の前の月と後の月）。退院患者数・分野ごとの件数も
    病気ごとの件数と同じく合計するので、どの病院・年度でも病気ごと・分野ごとの合計が退院患者数を超えない。"""
    import pandas as pd
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    p = pd.read_parquet(root / "dpc_procedure_stats.parquet", columns=["年度", "告示番号", "件数_総数"])
    dup = p[p.duplicated(["年度", "告示番号"], keep=False)]
    assert len(dup) >= 2   # 令和6年度の大阪警察病院・北光記念病院→カレス記念病院など
    con = _db()
    want = dup.groupby(["年度", "告示番号"])["件数_総数"].sum()
    got = {(y, k): n for y, k, n in con.execute("SELECT year, kokuji, 件数_総数 FROM dpc_hosp")}
    checked = [(y, k) for (y, k) in want.index if (y, k) in got]
    assert checked
    for y, k in checked:
        assert got[(y, k)] == want[(y, k)], (y, k)
    over = con.execute("""SELECT COUNT(*) FROM dpc_hosp h JOIN (SELECT facility_id, year, SUM(n) s FROM dpc_dis GROUP BY 1, 2) d
                          USING (facility_id, year) WHERE d.s > h.件数_総数""").fetchone()[0]
    assert over == 0
    over = con.execute("""SELECT COUNT(*) FROM dpc_hosp h JOIN (SELECT facility_id, year,
                          SUM(COALESCE(n_surg, 0) + COALESCE(n_nosurg, 0)) s FROM dpc_mdc GROUP BY 1, 2) m
                          USING (facility_id, year) WHERE m.s > h.件数_総数""").fetchone()[0]
    assert over == 0


def test_dpc_surgery_excludes_transfusion_only():
    """病気の「手術あり」は区分01〜と区分97のうち輸血以外の件数の合計（輸血だけの入院は手術なし。①⑧の定義）。"""
    con = _db()
    dy = con.execute("SELECT MAX(year) FROM dpc_dis").fetchone()[0]
    for d6 in ("130010", "050130", "060020"):
        rows = con.execute("""SELECT facility_id, SUM(n_nt) FROM dpc_dis WHERE year = ? AND dpc6 = ? AND branch != '99'
                              AND n_nt IS NOT NULL GROUP BY facility_id HAVING SUM(n_nt) > 0""", (dy, d6)).fetchall()
        assert rows
        got = dict(con.execute("SELECT facility_id, n FROM dpc_key_fac WHERE key = ?", ("s" + d6,)).fetchall())
        assert {f: n for f, n in rows} == got, d6
    # 白血病は輸血の多い病気：輸血だけの入院を含めると手術ありが何倍にもなる
    s = con.execute("SELECT SUM(n) FROM dpc_dis WHERE year = ? AND dpc6 = '130010' AND branch = '97'", (dy,)).fetchone()[0]
    nt = con.execute("SELECT SUM(n_nt) FROM dpc_dis WHERE year = ? AND dpc6 = '130010' AND branch = '97'", (dy,)).fetchone()[0] or 0
    assert s > 5 * nt


def test_dpc_cancer_and_tumor_totals():
    """悪性腫瘍（がん）の合計に黒色腫を含め、良性も含む腫瘍（膵臓・腎・膀胱・脳など）は別の合計にする。"""
    con = _db()
    cancer = dict(con.execute("SELECT dpc6, cancer FROM dpc_disname").fetchall())
    assert cancer["080005"] == 1 and cancer["060020"] == 1
    assert {cancer[d] for d in ("010010", "06007x", "11001x", "110070")} == {2}
    assert cancer.get("050130") == 0
    items = {r[0]: r[1] for r in con.execute("SELECT key, dpc6 FROM dpc_item WHERE kind = 'grp'")}
    assert "080005" in items["cancer"].split() and "06007x" in items["tumor"].split()
    assert not set(items["cancer"].split()) & set(items["tumor"].split())
    r = client.get("/facility/390110406").text
    assert "悪性腫瘍 計" in r and "良性も含む腫瘍 計" in r and "良性を含む腫瘍</span>" in r


def test_dpc_suggest_common_cancer_names():
    """ふだんの呼び方（膵臓がん・すい臓がん・肝臓がん・腎臓がん・メラノーマ・大腸がん）でも病気が見つかる。"""
    def keys(q):
        return [x["key"] for x in client.get("/dpc/suggest.json?q=" + quote(q)).json()]
    for q, d6 in (("膵臓がん", "06007x"), ("すい臓がん", "06007x"), ("肝臓がん", "060050"),
                  ("腎臓がん", "11001x"), ("メラノーマ", "080005"), ("大腸がん", "060035")):
        k = keys(q)
        assert d6 in k, (q, k[:8])
    # がん全体の合計は「がん」で一番上に出る
    assert keys("がん")[0] == "cancer"


def test_dpc_facility_tables_show_period_and_treatment_names():
    """病院ページの病気・治療の表：年度の見出しに集計期間（令和6年度は6月〜翌5月）、単位は件。
    病気ごとの表の手術の区分は、治療ごとの表と同じ名前（電子点数表の1つ目の手術の名前ではない）。"""
    r = client.get("/facility/390110406").text
    dis = r[r.index('id="dpc-dis"'):]
    dis = dis[:dis.index("</table>")]
    assert "24年6月〜" in dis and "23年4月〜" in dis
    assert "胆管結石・胆管炎の内視鏡治療" in dis and "限局性腹腔膿瘍手術" not in dis
    assert "1回の入院" in r and "輸血だけの入院を除いた" in r


def test_ward_mix_trend():
    """概要の「病棟の構成の変化」：入院料ごとの許可病床数を年度ごとに並べ、各年の合計は病床機能報告の病棟の合計と一致する。
    入院料が空欄の病棟が多い年は比べる対象から外す（2026年12月）。"""
    html = _get("/facility/390110406")   # 近森病院：地域包括ケア病棟・脳卒中ケアユニットを2024年に閉じた
    ov = html[html.index('data-panel="overview"'):html.index('data-panel="care"')]
    assert ov.index("病棟の構成<small") < ov.index("病棟の構成の変化") < ov.index("年度ごとの推移")
    mt = ov[ov.index("病棟の構成の変化"):ov.index("年度ごとの推移")]
    assert "地域包括ケア病棟入院料2" in mt and "なくなった" in mt and "2022年" in mt
    # 土浦協同病院：2024年はすべての病棟の入院料が空欄で報告されている → ※を付けて比べない（2025年を「変わった」にしない）
    html = _get("/facility/080312363")
    mt = html[html.index("病棟の構成の変化"):]
    mt = mt[:mt.index("</table>")]
    assert "2024年 ※" in mt
    row = mt[mt.index("<td>小児入院医療管理料1</td>"):]
    row = row[:row.index("</tr>")]
    assert "chg" not in row


def test_ward_mix_trend_totals_match_wards():
    with appmod.db() as con:
        for code in [r[0] for r in con.execute(
                "SELECT DISTINCT code FROM byosho_ward ORDER BY code LIMIT 300")]:
            mt = appmod._ward_mix_trend(con, code)
            if not mt:
                continue
            for i, y in enumerate(mt["years"]):
                s = con.execute("SELECT COALESCE(SUM(許可病床数),0) FROM byosho_ward WHERE code=? AND year=?", (code, y)).fetchone()[0]
                assert mt["totals"][i] == s
                assert sum(r["cells"][i]["beds"] or 0 for r in mt["rows"]) == s


def test_search_map_json():
    """検索結果の地図：並びは検索結果と同じ、位置は医療情報ネットの所在地座標。位置の無い医療機関の数も返す（2026年12月）。"""
    import json
    d = json.loads(_get("/search/map.json?pref=39&ftype=病院&add=beds"))
    html = _get("/search?pref=39&ftype=病院&add=beds")
    assert d["total"] == int(re.search(r'<div class="count">([\d,]+) 件', html).group(1).replace(",", ""))
    assert len(d["items"]) == d["total"] - d["no_pos"] > 0
    it = d["items"][0]
    assert 24 < it["lat"] < 46 and 122 < it["lng"] < 154 and it["url"].startswith("/facility/")
    assert any(v.startswith("許可病床数") for v in it["vals"])
    # 検索結果のページに切り替えのボタンと地図の読み込み先
    assert 'data-view="map"' in html and "/search/map.json?" in html and "/static/leaflet/leaflet.js" in html


def test_mylist():
    """マイリスト：ページは検索に載せない。☆の医療機関の今の情報（医科・歯科・薬局）を返す。"""
    import json
    assert 'noindex' in _get("/mylist")
    with _db() as con:
        sid = con.execute("SELECT id FROM d_fac LIMIT 1").fetchone()[0]
        yid = con.execute("SELECT id FROM y_fac LIMIT 1").fetchone()[0]
    d = json.loads(_get(f"/mylist/rows.json?id=390110406&id={sid}&id={yid}&id=999999999&id=abc"))
    by = {x["id"]: x for x in d["items"]}
    assert by["390110406"]["type"] == "病院" and by["390110406"]["beds"] and by["390110406"]["url"] == "/facility/390110406"
    assert by[sid]["type"] == "歯科診療所" and by[sid]["url"].startswith("/shika/")
    assert by[yid]["type"] == "薬局" and by[yid]["url"].startswith("/yakkyoku/")
    assert by["999999999"].get("gone") and "abc" not in by
    # 医療機関のページに☆のボタン（歯科・薬局も）
    assert 'class="star-btn"' in _get("/facility/390110406") and 'class="star-btn"' in _get(f"/shika/{sid}")


def test_brief_pdf_one_page():
    """訪問用の1枚は、大きい病院でもA4の1ページに収まる。"""
    with _db() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM facilities WHERE ftype='病院' ORDER BY n_kijun DESC LIMIT 5")]
        ids += [con.execute("SELECT id FROM facilities WHERE ftype='無床診療所' LIMIT 1").fetchone()[0]]
    for i in ids + ["390110406"]:
        r = client.get(f"/facility/{i}/brief.pdf")
        assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
        assert len(re.findall(rb"/Type\s*/Page\b(?!s)", r.content)) == 1, i
    assert "/facility/390110406/brief.pdf" in _get("/facility/390110406")


def test_trend_has_no_surgery_column():
    """手術の件数は年度によって期間の表し方・伏せ字の有無が違い、並べて比べられないので推移の表に出さない。"""
    html = client.get("/facility/390110406").text
    i = html.index("<th>報告年度</th>")
    head = html[i:html.index("</thead>", i)]
    assert "救急車受入" in head and "手術" not in head
    assert "6,816" in html      # 最新の年度の件数は残る


def test_hours_fix_switches_on_the_day(monkeypatch):
    """公式サイトで確かめた診療時間の変更：変わる日より前は案内だけ、その日から時間を置き換える（2026年12月）。"""
    from kijun_web import hours_fix
    fid = "270403029"
    monkeypatch.setattr(hours_fix, "today", lambda: "2026-12-31")
    h = _get(f"/facility/{fid}")
    assert "2027年1月から、午後の診療時間が14:00〜17:00に変わります" in h
    assert "15:00<wbr>〜18:00" in h and "14:00<wbr>〜17:00" not in h
    monkeypatch.setattr(hours_fix, "today", lambda: "2027-01-01")
    h = _get(f"/facility/{fid}")
    assert "午後の診療時間は、2027年1月から14:00〜17:00に変わりました" in h
    assert h.count("14:00<wbr>〜17:00") == 4 and "15:00<wbr>〜18:00" not in h
    assert h.count("9:30<wbr>〜12:30") == 5
    assert client.get(f"/facility/{fid}.pdf").status_code == 200
    # 元のデータが新しくなって前の時間が無くなったら何もしない
    assert hours_fix.apply(fid, [{"specs": [], "rows": [("診療", ["14:00-17:00"])]}]) is None
    assert "navi-fix" not in _get(f"/facility/{_first_facility_id('近森病院')}")


def test_homepage_fix():
    """ホームページのリンクの差し替え。元のデータが新しくなったら何もしない（2026年12月）。"""
    from kijun_web import hours_fix
    for fid, x in hours_fix.URL_FIX.items():
        assert hours_fix.homepage(fid, "https://example.jp/") == "https://example.jp/"
        assert hours_fix.homepage(fid, x["old"]) == x["new"]
    h = _get("/shika/0330830175")
    assert 'href="https://uchikoshi-dental-preview.cocoa-bloom-5512.chatgpt.site/"' in h and "facebook.com/Uchikoshi" not in h
    assert client.get("/shika/0330830175.pdf").status_code == 200


def test_hours_fix_without_start_date():
    """変わった日が公式サイトに無い時は、確認した日だけを書いて時間を置き換える（2026年12月）。"""
    h = _get("/shika/0330830175")
    assert "午前の診療時間は、医療機関の公式サイトに合わせて9:00〜12:30にしています（2026年12月23日に確認）" in h
    assert h.count("9:00<wbr>〜12:30") == 6 and "9:00<wbr>〜12:00" not in h and h.count("14:30<wbr>〜17:30") == 6


def test_kijun_pages_lead_to_search():
    """施設基準のページから、その届出（と県）を選んだまま条件を足せる。診療所が多い届出は診療所の一覧も出す（2026年12月）。"""
    import re as _re
    from html import unescape
    pm = "/kijun/" + quote("ペースメーカー移植術及びペースメーカー交換術") + "/" + quote("大阪府")
    h = _get(pm)
    url = unescape(_re.search(r'href="(/\?item=[^"]+)"', h).group(1))
    assert "pref=27" in url and url.endswith("#ct-beds") and "許可病床数</th>" in h
    top = client.get(url.split("#")[0]).text
    iid = _re.search(r"item=(\d+)", url).group(1)
    assert _re.search(rf'name="item" value="{iid}"[^>]*checked', top) and 'id="ct-beds"' in top
    # 行の並び：病院は許可病床数の多い順
    beds = [int(x.replace(",", "")) for x in _re.findall(r'<td class="num nowrap">([\d,]+)床</td>', h)]
    assert len(beds) > 50 and beds == sorted(beds, reverse=True)
    # 件数がページと検索結果で一致する
    total = _re.search(r"医療機関は <b>([\d,]+) 件", h).group(1)
    assert f"{total} 件" in client.get(f"/search?item={iid}&pref=27").text
    # 診療所が多い届出だけに診療所の一覧
    n = _get("/kijun/" + quote("二段階胚移植術"))
    m = _re.search(r'href="(/search\?item=[^"]+)"[^>]*>届け出ている診療所([\d,]+)件をすべて見る', n)
    assert m and f"{m.group(2)} 件" in client.get(unescape(m.group(1))).text
    assert "届け出ている主な診療所" not in _get("/kijun/" + quote("看護・多職種協働加算"))
    # 受理記号が2つある届出は「いずれか」で開く
    two = _get("/kijun/" + quote("電子的診療情報連携体制整備加算１"))
    assert "mode=or" in _re.search(r'href="(/\?item=[^"]+)"', two).group(1)
    assert "Disallow: /?item=" in client.get("/robots.txt").text


def test_quick_widen_and_cols():
    """検索結果：区分違いも含めて探し直すリンクと、よく使う列を1回で足すリンク。"""
    import html as _h
    from urllib.parse import parse_qs, urlsplit
    with appmod.db() as con:
        ids = {r["name"][-1]: r["id"] for r in con.execute(
            "SELECT i.id, kj.name FROM items i JOIN kijun kj ON kj.id = i.kijun_id WHERE kj.name GLOB '感染対策向上加算[１２３]'")}
    assert len(ids) == 3
    def links(t, sec):
        m = re.search(rf'<p data-ga-sec="{sec}">(.*?)</p>', t, re.S)
        return [_h.unescape(x) for x in re.findall(r'href="([^"]+)"', m.group(1))] if m else []
    base = f"/search?pref=11&ftype=病院&item={ids['２']}"
    t = client.get(base).text
    (w,) = links(t, "quick_widen")
    q = parse_qs(urlsplit(w).query)
    assert sorted(q["item"][0].split(".")) == sorted(str(v) for v in ids.values()) and q["mode"] == ["or"] and q["pref"] == ["11"]
    n = lambda u: int(re.search(r'class="count">([\d,]+) 件', client.get(u).text).group(1).replace(",", ""))
    each = sum(n(f"/search?pref=11&ftype=病院&item={v}") for v in ids.values())
    assert n(base) < n(w) <= each
    assert not links(client.get(w).text, "quick_widen")          # もう全部入っている
    # もう1つの届出との「すべて」は保つ（区分違いの行の中だけ、いずれか）
    with appmod.db() as con:
        other = con.execute("SELECT i.id FROM items i JOIN kijun kj ON kj.id = i.kijun_id WHERE kj.name = 'データ提出加算'").fetchone()[0]
    (w2,) = links(client.get(base + f"&item={other}").text, "quick_widen")
    assert str(other) in parse_qs(urlsplit(w2).query)["item"] and "mode" not in parse_qs(urlsplit(w2).query)
    # 列
    cols = links(t, "quick_add")
    assert len(cols) == 4
    t2 = client.get(cols[0]).text
    assert "許可病床数" in re.search(r"<thead>.*?</thead>", t2, re.S).group(0) and len(links(t2, "quick_add")) == 3
    assert n(cols[0]) == n(base)
    assert not links(client.get("/search?pref=11&ftype=無床診療所").text, "quick_add")


def test_zero_results_show_relaxed_conditions():
    """0件の時は、条件を1つゆるめた件数とリンクを出す（診療所だけの届出を「病院」で探した時など）。"""
    import html as _h
    with appmod.db() as con:
        kid = con.execute("SELECT i.id FROM items i JOIN kijun kj ON kj.id = i.kijun_id WHERE kj.name = '抗菌薬適正使用体制加算'").fetchone()[0]
    t = client.get(f"/search?pref=11&ftype=病院&item={kid}").text
    li = re.findall(r'<li><a href="([^"]+)" rel="nofollow">([^<]+)</a>（([\d,]+)件）</li>', t)
    assert li and "「病院」だけに絞らない" in li[0][1]
    for url, _, n in li:
        assert f'class="count">{n} 件' in client.get(_h.unescape(url)).text

