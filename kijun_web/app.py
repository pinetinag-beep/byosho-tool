"""施設基準届出の検索サイト（MedilenZ）。

ページをサーバー側で組み立てて返す（Googleが中身を読めるように。Streamlit版は
画面がJavaScriptで描かれるため検索エンジンにほぼ載らなかった）。データは
build_db.py が作る読み取り専用のSQLite。

起動（開発）:  uvicorn kijun_web.app:app --reload   （リポジトリ直下で）
"""
from __future__ import annotations

import csv
import io
import math
import json
import os
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import RedirectResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .build_db import OUT as DEFAULT_DB, search_key
from .sources import BASE as KOUSEIKYOKU_BASE, BUREAUS, MHLW_URLS
from .specialties import build as build_specialties
from . import yakkyoku as ymod
from . import changes as cmod
from . import columns as colmod
from . import dpc_topics
from . import hours_fix
from .kijun_req import KIJUN_REQ
from .kijun_desc import describe as kijun_describe

HERE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("KIJUN_DB", DEFAULT_DB))
SITE_URL = os.environ.get("SITE_URL", "https://medilenz.jp").rstrip("/")
PAGE_SIZE = 50
SITEMAP_CHUNK = 40_000
FTYPES = ["病院", "有床診療所", "無床診療所"]
KOUSEIKYOKU_URL = "https://kouseikyoku.mhlw.go.jp/"
PDL_URL = "https://www.digital.go.jp/resources/open_data/public_data_license_v1.0"
MHLW_TERMS_URL = "https://www.mhlw.go.jp/chosakuken/index.html"
# 広告（Google AdSense）。審査に通ってから環境変数で入れる。空なら広告のタグは一切出さない
# AdSenseのサイト運営者ID（公開される値。2026年11月、ユーザーのAdSenseアカウントのもの）
# サーバーの /etc/kijun-web.env には初期設定で「ADSENSE_CLIENT=」（空）の行があるので、空なら既定値を使う
ADSENSE_CLIENT = os.environ.get("ADSENSE_CLIENT", "").strip() or "ca-pub-9626016324824409"
ADSENSE_SLOT = os.environ.get("ADSENSE_SLOT", "").strip()       # 手動で置く広告ユニットのID（無ければ自動広告のみ）
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "").strip()     # プライバシーポリシーの問い合わせ先
# アクセス解析（Google アナリティクス 4）。Streamlit版と同じプロパティ（medilenz.jp のウェブストリーム）。
# 本番のドメインで開いた時だけ送る（IPアドレス直打ち・手元での確認は数えない）
GA_MEASUREMENT_ID = os.environ.get("GA_MEASUREMENT_ID", "G-8Y6SDBSCMQ").strip()
OPERATOR_NAME = "MedilenZ運営事務局"                              # 運営者情報に載せる名前（ユーザー判断、2026年11月）
# お問い合わせはGoogleフォームで受ける（メールアドレスをページに出さないため）。URLが決まったらここに入れる
CONTACT_FORM_URL = os.environ.get("CONTACT_FORM_URL", "https://forms.gle/3ZzbjR1PvCZbqFZi6").strip()
# 各ページの下の「このページの誤り・改善案を送る」（Googleフォーム。回答はユーザーのスプレッドシートにたまり、
# 週1回の定期実行が読んで、誤りの修正などはClaudeが行う）。entry.〜 はページのURLの質問
FEEDBACK_FORM_URL = "https://docs.google.com/forms/d/e/1FAIpQLSc45dbmdzDnYft2ccKWb60-6-kX3L3i5PA64KsxTFuNx4zhVA/viewform"
FEEDBACK_URL_ENTRY = "entry.1364693008"


def feedback_url(path_qs: str) -> str:
    return f"{FEEDBACK_FORM_URL}?usp=pp_url&{FEEDBACK_URL_ENTRY}={quote(SITE_URL + path_qs, safe='')}"


AD_PREVIEW = os.environ.get("AD_PREVIEW", "") == "1"             # 見た目の確認用: 広告枠の位置にダミーの枠を出す

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
# トップと検索結果は届出項目のチェックボックス（約1,300個）を含み350KB程度になるので圧縮して返す
app.add_middleware(GZipMiddleware, minimum_size=1000)

app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


@contextmanager
def db():
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


def _meta(con) -> dict:
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta")}


def _prefs(con) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM prefs ORDER BY code").fetchall()


def _pref_by_name(con, name: str):
    return con.execute("SELECT * FROM prefs WHERE name = ?", (name,)).fetchone()


def _url(path: str, **params) -> str:
    q = {k: v for k, v in params.items() if v not in (None, "", [])}
    return path + ("?" + urlencode(q, doseq=True) if q else "")


def kijun_url(name: str, pref_name: str | None = None) -> str:
    url = "/kijun/" + quote(name, safe="")
    return url + "/" + quote(pref_name, safe="") if pref_name else url


# 区分の名前は入院基本料の種類をまたいで重なる（７対１入院基本料など）ので、URLは /kubun/{入院基本料}/{区分}。
def kubun_url(kijun: str, name: str) -> str:
    return "/kubun/" + quote(kijun, safe="") + "/" + quote(name, safe="")


def kubun_title(kijun: str, name: str) -> str:
    """区分の名前だけで何の入院料か分かるもの（急性期病院Ａ一般入院料など）はそのまま、
    「入院料１」「１０対１入院基本料」のように種類が分からないものは入院基本料の名前を前に付ける。"""
    n = unicodedata.normalize("NFKC", name)
    if any(w in n for w in ("急性期", "地域一般", "特定機能病院")):
        return name
    return f"{kijun} {name}"


def facility_url(fid: str) -> str:
    return f"/facility/{fid}"


def city_url(pref_name: str, city: str) -> str:
    """市区町村の医療機関一覧（/city/京都府/舞鶴市）。政令市は区まで（facilities.city と同じ）。"""
    return f"/city/{quote(pref_name, safe='')}/{quote(city, safe='')}"


def area_url(pref_name: str, area: str) -> str:
    """二次医療圏の病院一覧（/area/京都府/中丹）。"""
    return f"/area/{quote(pref_name, safe='')}/{quote(area, safe='')}"


def jdate(iso: str | None) -> str:
    """「2026-06-01」→「2026年6月1日」"""
    try:
        y, m, d = (iso or "").split("-")
        return f"{int(y)}年{int(m)}月{int(d)}日"
    except ValueError:
        return ""


# 病床機能報告の区分（参考値）のうち、令和8年度改定で区分の体系が変わったもの。
KUBUN_REF_REVISED = ("急性期一般入院料１", "特定機能病院")


def kubun_ref_note(ref: str | None, start_date: str | None, ref_date: str | None) -> str:
    """区分の参考値にどの程度の注意書きを付けるか（"" / "changed" / "likely_changed"）。

    区分を公表している厚生局の届出（2026年10月時点）と照合した結果:
    算定開始日が病床機能報告の時点（7月1日）以前の届出は、参考値が99%一致した（出し直されていない）。
    それより後に出し直された届出は76%、うち急性期一般入院料１・特定機能病院は8%しか一致しなかった
    （令和8年度改定で急性期病院Ａ/Ｂ一般入院料・特定機能病院Ａ等に移ったため）。
    """
    if not ref or not start_date or not ref_date or start_date <= ref_date:
        return ""
    return "likely_changed" if any(k in ref for k in KUBUN_REF_REVISED) else "changed"


templates.env.filters["jdate"] = jdate


_CORP = ("法人", "株式会社", "有限会社", "合同会社", "合資会社")


def short_name(name: str) -> str:
    """タイトル用に、頭の法人名を外した呼び名（「医療法人社団　静山会　清川病院」→「清川病院」）。
    検索する人は法人名を付けずに打つため。外すのは空白で区切られた頭の部分だけで、空白の無い名前はそのまま。"""
    toks = [t for t in re.split(r"[\s\u3000]+", name or "") if t]
    dropped = False
    while len(toks) > 1 and (any(c in toks[0] for c in _CORP) or (dropped and toks[0].endswith("会"))):
        toks.pop(0)
        dropped = True
    rest = "\u3000".join(toks)
    return rest if dropped and len(rest) >= 2 else (name or "")


templates.env.filters["short_name"] = short_name


def num1(v) -> str:
    """常勤換算の人数など小数第1位までの数（20.0 → 20、1234.5 → 1,234.5）。"""
    try:
        x = round(float(v), 1)
    except (TypeError, ValueError):
        return ""
    return f"{int(x):,}" if x.is_integer() else f"{x:,.1f}"


templates.env.filters["num1"] = num1
templates.env.globals["WARD_SCORE_URL"] = "/method#ward-score"
# CSSを変えた時にブラウザが古いCSSを使い続けないよう、URLに更新時刻を付ける
templates.env.globals.update(y_url=ymod.y_url, y_pref_url=ymod.y_pref_url, y_city_url=ymod.y_city_url,
                             y_kijun_url=ymod.y_kijun_url, month_label=cmod.month_label)
app.include_router(cmod.router)   # 新規届出・取り下げ（/changes・/shika/changes・/yakkyoku/changes。/shika/{id} より先に）
app.include_router(colmod.router)   # 毎月の記事（/column/YYYY-MM）
app.include_router(ymod.router)   # 薬局・歯科を探す（/yakkyoku/…・/shika/…）
templates.env.globals["css_version"] = int((HERE / "static" / "style.css").stat().st_mtime)
templates.env.globals.update(
    kijun_url=kijun_url, kubun_url=kubun_url, facility_url=facility_url, city_url=city_url, area_url=area_url,
    site_url=SITE_URL, kouseikyoku_url=KOUSEIKYOKU_URL, pdl_url=PDL_URL,
    mhlw_terms_url=MHLW_TERMS_URL, ftypes=FTYPES, kubun_ref_note=kubun_ref_note,
    adsense_client=ADSENSE_CLIENT, adsense_slot=ADSENSE_SLOT, contact_email=CONTACT_EMAIL, operator_name=OPERATOR_NAME, ga_id=GA_MEASUREMENT_ID,
    contact_form_url=CONTACT_FORM_URL, ad_preview=AD_PREVIEW, columns=colmod.visible(), mhlw_urls=MHLW_URLS, feedback_url=feedback_url,
)


# Googleアナリティクスのコンテンツグループ（ページの種類）。経路データ探索で「トップ→検索結果→医療機関」のように見るため
GA_PAGE = {
    "index.html": "トップ", "search.html": "検索結果", "facility.html": "医療機関",
    "kijun_index.html": "施設基準の一覧", "kijun.html": "施設基準", "kubun.html": "入院基本料の区分", "kijun_pref.html": "施設基準×都道府県",
    "pref.html": "都道府県", "guide.html": "使い方", "guide_byosho.html": "解説", "guide_dpc.html": "解説",
    "guide_nyuin_kubun.html": "解説", "guide_changes.html": "解説",
    "howto_list.html": "使い方", "howto_columns.html": "使い方", "howto_facility.html": "使い方", "howto_changes_area.html": "使い方", "about.html": "データについて", "method.html": "データについて",
    "city.html": "市区町村", "area.html": "二次医療圏", "specialty.html": "診療科から探す",
    "404.html": "ページが見つかりません", "compare.html": "比較", "mylist.html": "マイリスト", "gone.html": "名簿から削除された医療機関", "changes.html": "新規届出・取り下げ", "changes_report.html": "新規届出・取り下げ", "y_index.html": "薬局トップ", "y_search.html": "薬局の検索結果", "y_facility.html": "薬局",
    "y_kijun.html": "薬局の施設基準", "y_pref.html": "薬局×都道府県", "y_city.html": "薬局×市区町村",
    # 歯科（/shika）も同じ y_*.html を使い、render() で「薬局」を「歯科」に置き換える
    "column_list.html": "記事の一覧", **{c["template"]: c["series"] for c in colmod.COLUMNS.values()},
}


# 広告のコード（AdSense）を入れるページ。値は、そのページの中身を見て入れてよいかを返す関数。
# Google の決まりで「自動生成されたページや、独自のコンテンツがほとんどないか、まったくないページには、広告コードを設置しない」
# （https://support.google.com/adsense/answer/81904）ため、MedilenZが文章で説明しているページと、複数の公表データを1つに
# まとめた病院のページだけにする。ここに無いページ（診療所・歯科・薬局の個別ページ、都道府県や市区町村の一覧、検索結果、
# 比較、エラー画面など）には入らない。新しいページを足した時も、ここに書くまでは入らない（2026年12月30日）
_always = lambda c: True
AD_PAGES = {
    "index.html": _always,
    "guide.html": _always, "guide_byosho.html": _always, "guide_dpc.html": _always,
    "guide_nyuin_kubun.html": _always, "guide_changes.html": _always,
    "howto_list.html": _always, "howto_columns.html": _always, "howto_facility.html": _always, "howto_changes_area.html": _always,
    "changes_report.html": _always,
    **{c["template"]: _always for c in colmod.COLUMNS.values()},                # 毎月の記事
    "changes.html": lambda c: not c.get("empty") and not c["c"].filtered,       # 絞り込みの結果には入れない
    "kijun.html": lambda c: bool(c.get("desc") or c.get("req")),                # 説明か要件を書いてある施設基準
    "kubun.html": lambda c: not c.get("thin"),
    "facility.html": lambda c: c["f"]["ftype"] == "病院" and bool(c.get("byosho")),   # 病床・職員・診療実績までまとめた病院
    "y_index.html": _always,
    "y_kijun.html": lambda c: bool(c.get("desc")),
}


def render(request: Request, template: str, status_code: int = 200, **ctx) -> HTMLResponse:
    with db() as con:
        ctx.setdefault("meta", _meta(con))
    ga = GA_PAGE.get(template, "その他")
    if template.startswith("y_") and ctx.get("K") is not None and ctx["K"].x != "y":   # 歯科も同じテンプレート
        ga = ga.replace("薬局", "歯科")
    ctx.setdefault("ga_page", ga)
    ctx["ads_ok"] = template in AD_PAGES and AD_PAGES[template](ctx)
    return templates.TemplateResponse(request, template, ctx, status_code=status_code)


# ── 検索 ────────────────────────────────────────────────────

# トップの条件表「病床・設備・実績（病院）」。hstats の列と画面の表示名
H_FUNCS = [("hk", "b_hk", "高度急性期"), ("ak", "b_ak", "急性期"), ("kf", "b_kf", "回復期"), ("mk", "b_mk", "慢性期")]
H_EQUIP = [("ct", "ct", "CT"), ("ct64", "ct64", "CT（64列以上）"), ("mri", "mri", "MRI"), ("mri3t", "mri3t", "MRI（3T以上）"),
           ("pet", "pet", "PET（PET-CT・PET-MRIを含む）"), ("angio", "angio", "血管連続撮影装置"),
           ("robot", "robot", "手術支援ロボット（ダビンチ等）"), ("imrt", "imrt", "IMRT（強度変調放射線治療）")]
# 救急の認定・告示と、特定機能病院・地域医療支援病院の承認（病床機能報告の病院票。病院の報告の「有り」）
H_ROLE = [("sanji", "r_sanji", "三次救急医療施設"), ("niji", "r_niji", "二次救急医療施設"), ("kokuji", "r_kokuji", "救急告示病院"),
          ("tokutei", "r_tokutei", "特定機能病院"), ("chiiki", "r_chiiki", "地域医療支援病院")]
H_NUMS = [  # (パラメータ, hstats の列, 表示名, 単位)。病院の規模を表す数だけ（病気・治療ごとの数は「病気・治療」の欄）
    ("amb", "amb", "救急車の受入件数", "件"), ("dpc", "dpc_total", "DPC退院患者数", "件"),
    ("ref", "referral", "紹介率", "%"),
]
MDC_LABELS = {  # 主要診断群（MDC）の名称。厚生労働省の定義どおり
    "MDC01": "神経系疾患", "MDC02": "眼科系疾患", "MDC03": "耳鼻咽喉科系疾患", "MDC04": "呼吸器系疾患",
    "MDC05": "循環器系疾患", "MDC06": "消化器系疾患、肝臓・胆道・膵臓疾患", "MDC07": "筋骨格系疾患",
    "MDC08": "皮膚・皮下組織の疾患", "MDC09": "乳房の疾患", "MDC10": "内分泌・栄養・代謝に関する疾患",
    "MDC11": "腎・尿路系疾患及び男性生殖器系疾患", "MDC12": "女性生殖器系疾患及び産褥期疾患・異常妊娠分娩",
    "MDC13": "血液・造血器・免疫臓器の疾患", "MDC14": "新生児疾患、先天性奇形", "MDC15": "小児疾患",
    "MDC16": "外傷・熱傷・中毒", "MDC17": "精神疾患", "MDC18": "その他",
}
# DPCの主要診断群（MDC）ごとの手術ありの退院患者数。トップでは「手術あり（DPC・分野ごと）」の行にまとめて出す
H_NUM_ALL = H_NUMS   # 下限で絞り込む数値の条件すべて
# 以前のURLのパラメータ → DPCの項目のキー（dx=）。手術ありの件数・分野ごとの手術あり・悪性腫瘍・PCI など
LEGACY_DPC = {"dsurg": "mall", "xcancer": "cancer", "xpci": "pci",
              **{f"dm{m[3:]}": f"m{m[3:]}" for m in MDC_LABELS}}   # xabl・xtkr は DBの meta（dpc_legacy）で引く

# 検索結果・CSVに足せる列（「列を追加する」）。(グループ, パラメータ, hstats の列, 表示名, 単位)
H_ADD = [
    ("病床", "beds", "beds", "許可病床数", "床"),
    ("病床", "b_hk", "b_hk", "高度急性期の病床数", "床"), ("病床", "b_ak", "b_ak", "急性期の病床数", "床"),
    ("病床", "b_kf", "b_kf", "回復期の病床数", "床"), ("病床", "b_mk", "b_mk", "慢性期の病床数", "床"),
    ("病床", "occ", "occ", "病床稼働率", "%"),
    ("職員", "doc", "doc", "常勤医師数", "人"), ("職員", "doc_p", "doc_p", "非常勤医師数（常勤換算）", "人"),
    ("職員", "nurse", "nurse", "常勤看護師数", "人"), ("職員", "nurse_p", "nurse_p", "非常勤看護師数（常勤換算）", "人"),
    ("職員", "pharm", "pharm", "常勤薬剤師数", "人"), ("職員", "pt", "pt", "常勤理学療法士数", "人"),
    ("職員", "ot", "ot", "常勤作業療法士数", "人"), ("職員", "st", "st", "常勤言語聴覚士数", "人"),
    ("設備", "ct", "ct", "CT", "台"), ("設備", "mri", "mri", "MRI", "台"), ("設備", "pet", "pet", "PET（PET-CT等を含む）", "台"),
    ("設備", "angio", "angio", "血管連続撮影装置", "台"), ("設備", "robot", "robot", "手術支援ロボット", "台"),
    ("設備", "imrt", "imrt", "IMRT", "台"),
    ("職員", "rt", "rt", "常勤診療放射線技師数", "人"), ("職員", "mt", "mt", "常勤臨床検査技師数", "人"),
    ("病棟の職員", "wns", "w_ns", "病棟の看護師（常勤換算）", "人"), ("病棟の職員", "wns100", "w_ns100", "病棟の看護師（100床あたり）", "人"),
    ("病棟の職員", "wjn", "w_jn", "病棟の准看護師（常勤換算）", "人"),
    ("病棟の職員", "wah", "w_ah", "病棟の看護補助者（常勤換算）", "人"), ("病棟の職員", "wah100", "w_ah100", "病棟の看護補助者（100床あたり）", "人"),
    ("病棟の職員", "wmw", "w_mw", "病棟の助産師（常勤換算）", "人"),
    ("病棟の職員", "wpt", "w_pt", "病棟の理学療法士（常勤換算）", "人"), ("病棟の職員", "wot", "w_ot", "病棟の作業療法士（常勤換算）", "人"),
    ("病棟の職員", "wst", "w_st", "病棟の言語聴覚士（常勤換算）", "人"), ("病棟の職員", "wph", "w_ph", "病棟の薬剤師（常勤換算）", "人"),
    ("病棟の職員", "wce", "w_ce", "病棟の臨床工学技士（常勤換算）", "人"), ("病棟の職員", "wrd", "w_rd", "病棟の管理栄養士（常勤換算）", "人"),
    ("実績", "amb", "amb", "救急車の受入件数", "件"), ("実績", "emerg", "emerg", "予定外の救急医療入院", "人"),
    ("実績", "stot", "surg_total", "手術の件数（様式2）", "件"), ("実績", "sga", "surg_ga", "全身麻酔の手術", "件"),
    ("実績", "srobot", "surg_robot", "ロボット支援手術", "件"), ("実績", "birth", "births", "分娩件数", "件"),
    ("実績", "dpc", "dpc_total", "DPC退院患者数", "件"),
    ("実績", "dga", "dpc_ga", "DPC全身麻酔", "件"), ("実績", "dchemo", "dpc_chemo", "DPC化学療法あり", "件"),
    ("実績", "drad", "dpc_rad", "DPC放射線療法あり", "件"), ("実績", "damb", "dpc_amb", "DPC救急車搬送あり", "件"),
    ("実績", "ref", "referral", "紹介率", "%"), ("実績", "bref", "back_ref", "逆紹介率", "%"),
] + [("救急・承認", k, col, n, "") for k, col, n in H_ROLE]   # 単位が空の列は「○」で表す
H_ADD_KEYS = {k for _, k, _, _, _ in H_ADD}
# 検索結果を並べ替えられる列（hstats の列・届出数・医療機関名）
SORT_COLS = {col for _, _, col, _, _ in H_ADD} | {"n_kijun", "name"}
H_ADD_GROUPS = [(g, [{"key": k, "label": n,   # 選ぶ欄では見出しと重なる「DPC手術あり（…）」を分野名だけにする
                       "short": n[len("DPC手術あり（"):-1] if n.startswith("DPC手術あり（") else n}
                      for gg, k, _, n, _ in H_ADD if gg == g])
                for g in dict.fromkeys(g for g, *_ in H_ADD)]


def _pos_num(v: str | None) -> float | None:
    try:
        x = float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return x if x >= 0 else None


@dataclass
class Cond:
    """検索条件。フォームの複数選択（二次医療圏・市区町村・施設の種類・届出項目）は同じ名前の
    パラメータを繰り返す（?area=中央&area=安芸）。"""
    pref: str = ""             # 都道府県が1つだけの時のコード（二次医療圏・市区町村はこの時だけ使える）
    prefs: list[str] = field(default_factory=list)   # 選んだ都道府県（複数可）
    areas: list[str] = field(default_factory=list)
    cities: list[str] = field(default_factory=list)
    ftypes: list[str] = field(default_factory=list)
    q: str = ""
    items: list[int] = field(default_factory=list)
    # 届出項目のまとまり（「診療科から探す」で区分違いを1行にまとめたもの。item=12.13.14）。
    # まとまりの中は「いずれか」、まとまりどうしは mode に従う。1つだけの項目は1つのまとまり
    groups: list[list[int]] = field(default_factory=list)
    kubuns: list[int] = field(default_factory=list)   # 入院基本料の区分（急性期一般入院料１など、kubuns.id）
    mode: str = "and"          # 届出項目・区分を「すべて」届け出ている(and) / 「いずれか」(or)
    ex_items: list[int] = field(default_factory=list)   # 届け出ていない届出項目（どれも届け出ていない施設）
    ex_kubuns: list[int] = field(default_factory=list)  # 当てはまらない区分
    sh_items: list[int] = field(default_factory=list)   # 表に列を出すだけの届出項目（絞り込まず、届け出ていれば○）
    sh_kubuns: list[int] = field(default_factory=list)  # 表に列を出すだけの区分
    k: str = ""                # 施設基準名称の一部（施設基準ページの「条件を足して検索」など、従来のリンク用）
    kx: str = ""               # 施設基準名称の完全一致（施設基準ページのCSVリンク用）
    # 病床・設備・実績（病院。病床機能報告・DPC・外来機能報告の最新年度の値で絞り込む）
    bmin: float | None = None  # 許可病床数の下限
    bmax: float | None = None  # 許可病床数の上限
    funcs: list[str] = field(default_factory=list)   # 持っている病床機能（H_FUNCS のキー。いずれも持つ）
    eqs: list[str] = field(default_factory=list)     # 持っている設備（H_EQUIP のキー。いずれも持つ）
    roles: list[str] = field(default_factory=list)   # 救急の認定・告示、承認（H_ROLE のキー）
    rmode: str = "and"         # 救急・承認を2つ以上選んだ時：すべて当てはまる(and) / いずれかに当てはまる(or)
    nums: dict = field(default_factory=dict)         # 実績の下限（H_NUMS のキー → 値）
    adds: list[str] = field(default_factory=list)    # 結果・CSVに足す列（H_ADD のキー。絞り込みには使わない）
    # DPCの病気（診断群分類の上6桁）。dx＝その病気の退院患者数の下限で絞り込む（dx=060020 または dx=060020:50）、
    # dxs＝列を出すだけ
    dx: dict = field(default_factory=dict)
    dxs: list[str] = field(default_factory=list)
    sort: str = ""             # 並べ替える列（SORT_COLS）。空なら都道府県・種類・名前の順
    order: str = "desc"        # asc / desc

    def __post_init__(self):
        if self.pref and not self.prefs:
            self.prefs = [self.pref]
        self.prefs = list(dict.fromkeys(p for p in self.prefs if p))
        self.pref = self.prefs[0] if len(self.prefs) == 1 else ""
        if not self.pref:
            self.areas, self.cities = [], []

    @classmethod
    def from_request(cls, request: Request) -> "Cond":
        qp = request.query_params
        # item=12.13.14 のように「.」でまとめた値も受け付ける（「診療科から探す」の1行＝複数の届出項目）
        groups = []
        for v in qp.getlist("item"):
            g = list(dict.fromkeys(int(x) for x in v.split(".") if x.isdigit()))
            if g and g not in groups:
                groups.append(g)
        items = [i for g in groups for i in g]
        kubuns = [int(v) for v in qp.getlist("kb") if v.isdigit()]
        ex_items = [int(x) for v in qp.getlist("nx") for x in v.split(".") if x.isdigit()]
        ex_kubuns = [int(v) for v in qp.getlist("nkb") if v.isdigit()]
        sh_items = [int(x) for v in qp.getlist("sx") for x in v.split(".") if x.isdigit()]
        sh_kubuns = [int(v) for v in qp.getlist("skb") if v.isdigit()]
        if qp.get("nxmode") == "show":  # 以前の形（届け出ていない項目を「列で見分ける」）のURLは「列を出すだけ」として読む
            sh_items, sh_kubuns, ex_items, ex_kubuns = sh_items + ex_items, sh_kubuns + ex_kubuns, [], []
        return cls(
            prefs=[v.strip() for v in qp.getlist("pref") if v.strip()],
            areas=[v for v in qp.getlist("area") if v],
            cities=[v for v in qp.getlist("city") if v],
            ftypes=[v for v in qp.getlist("ftype") if v in FTYPES],
            q=qp.get("q", "").strip(),
            items=list(dict.fromkeys(items)),
            groups=groups,
            kubuns=list(dict.fromkeys(kubuns)),
            mode="or" if qp.get("mode") == "or" else "and",
            ex_items=[i for i in dict.fromkeys(ex_items) if i not in items],
            ex_kubuns=[i for i in dict.fromkeys(ex_kubuns) if i not in kubuns],
            sh_items=[i for i in dict.fromkeys(sh_items) if i not in items and i not in ex_items],
            sh_kubuns=[i for i in dict.fromkeys(sh_kubuns) if i not in kubuns and i not in ex_kubuns],
            k=qp.get("k", "").strip(),
            kx=qp.get("kx", "").strip(),
            bmin=_pos_num(qp.get("bmin")),
            bmax=_pos_num(qp.get("bmax")),
            funcs=[v for v in dict.fromkeys(qp.getlist("fn")) if v in {k for k, _, _ in H_FUNCS}],
            eqs=[v for v in dict.fromkeys(qp.getlist("eq")) if v in {k for k, _, _ in H_EQUIP}],
            roles=[v for v in dict.fromkeys(qp.getlist("role")) if v in {k for k, _, _ in H_ROLE}],
            rmode="or" if qp.get("rmode") == "or" else "and",
            nums={k: n for k, _, _, _ in H_NUM_ALL if (n := _pos_num(qp.get(k))) is not None},
            # 前に PT・OT・ST を1列にまとめていた wreh は、3つの列として読む（古いURL）
            adds=[v for v in dict.fromkeys(x for a in qp.getlist("add") for x in (("wpt", "wot", "wst") if a == "wreh" else (a,)))
                  if v in H_ADD_KEYS],
            dx=_parse_dx(qp),
            dxs=list(dict.fromkeys([v for v in qp.getlist("dxs") if DX_KEY_RE.fullmatch(v)]
                                   + [k for a in qp.getlist("add") if (k := _legacy_dpc_key(a))])),
            sort=_legacy_sort(qp.get("sort", "")),
            order="asc" if qp.get("order") == "asc" else "desc",
        )

    def query(self, **extra) -> str:
        return urlencode(self.pairs(**extra))

    def pairs(self, add: bool = True, **extra) -> list[tuple[str, str]]:
        pairs = [("pref", p) for p in self.prefs] + [("area", a) for a in self.areas] + [("city", c) for c in self.cities]
        pairs += [("ftype", t) for t in self.ftypes] + [("q", self.q)] + [("item", ".".join(map(str, g))) for g in self._groups()]
        pairs += [("kb", i) for i in self.kubuns]
        pairs += [("nx", i) for i in self.ex_items] + [("nkb", i) for i in self.ex_kubuns]
        if add:
            pairs += [("sx", i) for i in self.sh_items] + [("skb", i) for i in self.sh_kubuns]
        if self.n_selected > 1 and self.mode == "or":
            pairs.append(("mode", "or"))
        pairs += [("k", self.k), ("kx", self.kx)]
        pairs += [("bmin", _fmt_num(self.bmin)), ("bmax", _fmt_num(self.bmax))]
        pairs += [("fn", f) for f in self.funcs] + [("eq", e) for e in self.eqs] + [("role", r) for r in self.roles]
        if len(self.roles) > 1 and self.rmode == "or":
            pairs.append(("rmode", "or"))
        pairs += [(k, _fmt_num(v)) for k, v in self.nums.items()]
        pairs += [("dx", d if v <= 1 else f"{d}:{_fmt_num(v)}") for d, v in self.dx.items()]
        if add:
            pairs += [("add", a) for a in self.adds] + [("dxs", d) for d in self.dxs if d not in self.dx]
        if self.sort and "sort" not in extra:
            pairs += [("sort", self.sort), ("order", self.order)]
        pairs += list(extra.items())
        return [(k, v) for k, v in pairs if v not in ("", None)]

    def _groups(self) -> list[list[int]]:
        """まとまり（無ければ項目1つずつ）。"""
        seen = {i for g in self.groups for i in g}
        return [g for g in self.groups if g] + [[i] for i in self.items if i not in seen]

    @property
    def n_selected(self) -> int:
        return len(self.items) + len(self.kubuns)

    @property
    def selected_keys(self) -> list[str]:
        """検索フォームのチップ（届出項目は i+id、区分は b+id）。"""
        return [f"i{i}" for i in self.items] + [f"b{i}" for i in self.kubuns]

    @property
    def eff_sort(self) -> str:
        """実際の並べ替えの列。並べ替えを選んでいなくても、病気・治療（DPC）を条件にしたらその人数の多い順"""
        return self.sort or ("dx" + next(iter(self.dx)) if self.dx else "")

    @property
    def eff_order(self) -> str:
        return self.order if self.sort else "desc"

    @property
    def has_hosp(self) -> bool:
        """病床・設備・実績の条件があるか。"""
        return bool(self.bmin is not None or self.bmax is not None or self.funcs or self.eqs or self.roles or self.nums
                    or self.dx)

    @property
    def hosp_labels(self) -> list[str]:
        """検索結果の「条件」欄に出す文言。"""
        out = []
        if self.bmin is not None or self.bmax is not None:
            lo = f"{_fmt_num(self.bmin)}床以上" if self.bmin is not None else ""
            hi = f"{_fmt_num(self.bmax)}床以下" if self.bmax is not None else ""
            out.append("許可病床数 " + "・".join(x for x in (lo, hi) if x))
        names = dict((k, n) for k, _, n in H_FUNCS)
        out += [f"{names[f]}の病床あり" for f in self.funcs]
        names = dict((k, n) for k, _, n in H_EQUIP)
        out += [f"{names[e]}あり" for e in self.eqs]
        names = dict((k, n) for k, _, n in H_ROLE)
        if len(self.roles) > 1 and self.rmode == "or":
            out.append("いずれか：" + "・".join(names[r] for r in self.roles))
        else:
            out += [names[r] for r in self.roles]
        for k, _, n, unit in H_NUM_ALL:
            if k in self.nums:
                out.append(f"{n} {_fmt_num(self.nums[k])}{unit}以上")
        names = dpc_names()
        for d, v in self.dx.items():
            out.append(f"{names.get(d, d)} {int(v):,}件以上" if v > 1 else f"{names.get(d, d)}（多い順）")
        return out

    @property
    def empty(self) -> bool:
        return not (self.prefs or self.ftypes or self.q or self.items or self.kubuns or self.k or self.kx
                    or self.has_hosp or self.ex_items or self.ex_kubuns)


def _fmt_num(v: float | None) -> str:
    if v is None:
        return ""
    return str(int(v)) if float(v).is_integer() else str(v)


DPC6_RE = re.compile(r"\d{4}[\dx]{2}")
# DPCで探せる項目のキー（dpc_item.key）：病気（上6桁）、病気の手術あり（s＋上6桁）、治療（t＋上6桁＋4桁）、
# 分野の手術あり（m01〜m18、すべての分野は mall）、まとめ（cancer・tumor・pci・cs）
DX_KEY_RE = re.compile(r"\d{4}[\dx]{2}|s\d{4}[\dx]{2}|t\d{4}[\dx]{2}[0-9a-f]{4}|m(?:0[1-9]|1[0-8]|all)|cancer|tumor|pci|cs")


def _legacy_dpc_key(param: str) -> str:
    """以前のパラメータ名（dm05・xpci・dsurg など）→ DPCの項目のキー。当てはまらなければ空"""
    if param in LEGACY_DPC:
        return LEGACY_DPC[param]
    if param in ("xabl", "xtkr"):
        return dpc_meta().get("legacy", {}).get(param[1:], "")
    return ""


def _legacy_sort(v: str) -> str:
    if v in SORT_COLS or re.fullmatch(r"[ib]\d{1,6}", v):
        return v
    if v.startswith("dx") and DX_KEY_RE.fullmatch(v[2:]):
        return v
    if (k := _legacy_dpc_key({"dpc_surg": "dsurg", "x_cancer": "xcancer", "x_pci": "xpci", "x_abl": "xabl",
                              "x_tkr": "xtkr"}.get(v, v))):
        return "dx" + k
    return ""


def _parse_dx(qp) -> dict:
    """dx=pci（公表されている＝10件以上。多い順に並べる）、dx=pci:50 または dx=pci と dxn{キー}=50（50件以上）。
    以前のURLの dm05=500・xpci=100・dsurg=1000 も読む。"""
    out = {}
    for v in qp.getlist("dx"):
        d, _, n = v.partition(":")
        if not DX_KEY_RE.fullmatch(d):
            continue
        m = _pos_num(n) if n else _pos_num(qp.get(f"dxn{d}"))
        out[d] = max(m or 1, 1)
    for param in list(LEGACY_DPC) + ["xabl", "xtkr"]:
        if (m := _pos_num(qp.get(param))) is not None and (k := _legacy_dpc_key(param)) and k not in out:
            out[k] = max(m, 1)
    return out


_DPC_META: dict = {}


def dpc_meta() -> dict:
    """DPCで探せる項目（dpc_item）。DBは月1回作り直してプロセスを再起動するので、最初に1回だけ読む。
    {"items": {キー: 行}, "legacy": {abl: キー, tkr: キー}}"""
    if not _DPC_META:
        try:
            with db() as con:
                if cmod.has_table(con, "dpc_item"):
                    _DPC_META["items"] = {r["key"]: dict(r) for r in con.execute("SELECT * FROM dpc_item")}
                    for r in _DPC_META["items"].values():   # 名前のほかに探せる病名（ICD-10の病名・ふだんの呼び方）
                        r["alt_keys"] = [(a, {search_key(v) for v in (a, re.sub(r"（[^）]*）|＜[^＞]*＞", "", a),
                                                                     re.sub(r"[（）＜＞]", "", a))})
                                         for a in (r.get("alt") or "").split("\t") if a]
                        # 候補の並べ方に使う。呼び名の無い治療は名前が手術の並びなので、病気の名前（sub）で見る
                        # （「膵がん」で、膵頭十二指腸切除術を含む胆管がんの手術が上に来ないように）
                        r["s_name"] = (search_key(r["sub"] or "") if r["kind"] == "tx" and r["name"] != r["short"]
                                       else search_key(f"{r['name']} {r['short']}"))
                        r["s_sub"] = search_key(r["sub"] or "")
                        r["s_head"] = search_key(r["short"] or "")
                    r = con.execute("SELECT value FROM meta WHERE key = 'dpc_legacy'").fetchone()
                    _DPC_META["legacy"] = dict(x.split("=", 1) for x in (r[0].split() if r else []))
        except sqlite3.OperationalError:
            pass
    return _DPC_META


def dpc_names() -> dict[str, str]:
    """DPCの項目のキー → 画面に出す短い名前"""
    return {k: r["short"] for k, r in dpc_meta().get("items", {}).items()}


def _hosp_sql(c: Cond) -> tuple[str, list]:
    """病床・設備・実績の条件（すべて満たす）。hstats に無い医療機関（病床機能報告に無い診療所など）は外れる。"""
    w, p = [], []
    if c.bmin is not None:
        w.append("beds >= ?"); p.append(c.bmin)
    if c.bmax is not None:
        w.append("beds <= ?"); p.append(c.bmax)
    cols = dict((k, col) for k, col, _ in H_FUNCS)
    w += [f"{cols[f]} > 0" for f in c.funcs]
    cols = dict((k, col) for k, col, _ in H_EQUIP)
    w += [f"{cols[e]} > 0" for e in c.eqs]
    cols = dict((k, col) for k, col, _ in H_ROLE)
    if len(c.roles) > 1 and c.rmode == "or":
        w.append("(" + " OR ".join(f"{cols[r]} = 1" for r in c.roles) + ")")
    else:
        w += [f"{cols[r]} = 1" for r in c.roles]
    cols = dict((k, col) for k, col, _, _ in H_NUM_ALL)
    for k, v in c.nums.items():
        w.append(f"{cols[k]} >= ?"); p.append(v)
    for d, v in c.dx.items():
        w.append("facility_id IN (SELECT facility_id FROM dpc_key_fac WHERE key = ? AND n >= ?)"); p += [d, v]
    return " AND ".join(w), p


def _hosp_cols(c: Cond) -> list[dict]:
    """検索結果・CSVに足す列。条件に使った値（CLAUDE.md「検索条件に使ったデータは結果とCSVに出す」）と、
    「列を追加する」で選んだ値。同じ列は1回だけ。"""
    cols = []
    if c.has_hosp:
        cols = [{"col": "beds", "label": "許可病床数", "unit": "床"}]
        cols += [{"col": col, "label": f"{n}の病床数", "unit": "床"} for k, col, n in H_FUNCS if k in c.funcs]
        cols += [{"col": col, "label": n, "unit": "台"} for k, col, n in H_EQUIP if k in c.eqs]
        cols += [{"col": col, "label": n, "unit": ""} for k, col, n in H_ROLE if k in c.roles]
        cols += [{"col": col, "label": n, "unit": unit} for k, col, n, unit in H_NUM_ALL if k in c.nums]
    have = {x["col"] for x in cols}
    for _, k, col, n, unit in H_ADD:
        if k in c.adds and col not in have:
            cols.append({"col": col, "label": n, "unit": unit})
            have.add(col)
    names = dpc_names()
    for d in list(c.dx) + c.dxs:
        if f"dx{d}" not in have:
            cols.append({"col": f"dx{d}", "label": names.get(d, d), "unit": "件", "dpc": d})
            have.add(f"dx{d}")
    return cols


DEFAULT_ORDER = "f.pref_code, CASE f.ftype WHEN '病院' THEN 0 WHEN '有床診療所' THEN 1 ELSE 2 END, f.name"


def _order_sql(c: Cond, hosp_cols: list[dict]) -> tuple[str, str]:
    """(JOIN句, ORDER BY句)。並べ替えは表に出ている列だけ。値の無い医療機関（「—」）は向きによらず最後"""
    d = "ASC" if c.order == "asc" else "DESC"
    if c.sort == "name":
        return "", f"f.name_search {d}, f.id"
    if c.sort == "n_kijun":
        return "", f"f.n_kijun {d}, {DEFAULT_ORDER}"
    sort = c.sort
    if not sort and c.dx:   # 病気・治療を選んだら、はじめはその人数の多い順（1つ目に選んだもの）
        sort, d = "dx" + next(iter(c.dx)), "DESC"
    if sort.startswith("dx") and sort in {h["col"] for h in hosp_cols}:
        return (f"LEFT JOIN dpc_key_fac dxo ON dxo.facility_id = f.id AND dxo.key = '{sort[2:]}'",   # キーは DX_KEY_RE で確かめた値
                f"(dxo.n IS NULL), dxo.n {d}, {DEFAULT_ORDER}")
    if c.sort and c.sort in {h["col"] for h in hosp_cols}:
        return ("LEFT JOIN hstats hs ON hs.facility_id = f.id",
                f"(hs.{c.sort} IS NULL), hs.{c.sort} {d}, {DEFAULT_ORDER}")
    # 届出・区分の列（○の付く列）：desc なら届け出ている医療機関を先に
    if re.fullmatch(r"[ib]\d{1,6}", c.sort or ""):
        n = int(c.sort[1:])
        if c.sort[0] == "i" and n in c.items + c.sh_items:
            return "", f"(f.id IN (SELECT facility_id FROM filings WHERE item_id = {n})) {d}, {DEFAULT_ORDER}"
        if c.sort[0] == "b" and n in c.kubuns + c.sh_kubuns:
            return "", f"(f.id IN (SELECT facility_id FROM fac_kubun WHERE kubun_id = {n})) {d}, {DEFAULT_ORDER}"
    return "", DEFAULT_ORDER


def _hosp_values(con, ids: list[str] | None, where: str = "", params: list | None = None,
                 dpc6s: list[str] | None = None) -> dict[str, dict]:
    """hstats の値（医療機関ID → {列: 値}）。dpc6s（DPCの項目のキー）があれば、その退院患者数を「dx＋キー」の列で足す。"""
    if ids is not None:
        if not ids:
            return {}
        rows = con.execute(f"SELECT * FROM hstats WHERE facility_id IN ({','.join('?' * len(ids))})", ids)
    else:
        rows = con.execute(f"SELECT h.* FROM hstats h JOIN facilities f ON f.id = h.facility_id WHERE {where}", params or [])
    out = {r["facility_id"]: dict(r) for r in rows}
    if dpc6s and cmod.has_table(con, "dpc_key_fac"):
        q = f"t.key IN ({','.join('?' * len(dpc6s))})"
        if ids is not None:
            dr = con.execute(f"SELECT t.facility_id, t.key, t.n FROM dpc_key_fac t WHERE {q} AND t.facility_id IN "
                             f"({','.join('?' * len(ids))})", dpc6s + ids)
        else:
            dr = con.execute(f"SELECT t.facility_id, t.key, t.n FROM dpc_key_fac t JOIN facilities f ON f.id = t.facility_id "
                             f"WHERE {q} AND {where}", dpc6s + (params or []))
        for r in dr:
            out.setdefault(r["facility_id"], {})[f"dx{r['key']}"] = r["n"]
    return out


def _hosp_fmt(v, unit: str) -> str:
    if v is None:
        return ""
    if unit == "":   # 救急の認定・承認などの有無
        return "○" if v else "－"
    if unit == "%":
        return f"{v:.1f}"
    return f"{int(v):,}" if float(v).is_integer() else str(v)


def _search_sql(con, c: Cond) -> tuple[str, list, str, list]:
    """(施設のWHERE句, パラメータ, 該当届出のWHERE句, パラメータ) を返す。

    q  … 医療機関名または住所の一部
    k  … 施設基準名称。既存の名称と完全に一致すれば（候補リストから選んだ場合）その1つだけ、
          そうでなければ名称の一部として、一致する施設基準のどれかを届け出ている施設を探す
    kx … 施設基準名称の完全一致（施設基準ページからのCSVリンク用）
    items … 届出項目（届出名称×受理記号）
    kubuns … 入院基本料の区分（公式の区分欄、無い地域は病床機能報告からの参考値）
             届出項目・区分は合わせて、mode が and ならすべて、or ならいずれかに当てはまる施設
    """
    k, kx = c.k, c.kx
    if k and not kx and con.execute("SELECT 1 FROM kijun WHERE name = ?", (k,)).fetchone():
        kx = k
    where, params = [], []
    if c.prefs:
        where.append(f"f.pref_code IN ({','.join('?' * len(c.prefs))})")
        params += c.prefs
    if c.pref:
        if c.areas:
            where.append(f"f.area IN ({','.join('?' * len(c.areas))})")
            params += c.areas
        if c.cities:
            where.append(f"f.city IN ({','.join('?' * len(c.cities))})")
            params += c.cities
    if c.ftypes:
        where.append(f"f.ftype IN ({','.join('?' * len(c.ftypes))})")
        params += c.ftypes
    if c.q:
        key = f"%{search_key(c.q)}%"
        where.append("(f.name_search LIKE ? OR f.address_search LIKE ?)")
        params += [key, key]
    sel, sel_params = [], []
    if c.items:
        marks = ",".join("?" * len(c.items))
        groups = c._groups()
        if c.mode == "or" or len(c.items) == 1:
            sel.append(f"f.id IN (SELECT facility_id FROM filings WHERE item_id IN ({marks}))")
            sel_params += c.items
        elif any(len(g) > 1 for g in groups):
            # まとまりの中はいずれか、まとまりどうしはすべて
            for g in groups:
                sel.append(f"f.id IN (SELECT facility_id FROM filings WHERE item_id IN ({','.join('?' * len(g))}))")
                sel_params += g
        else:
            sel.append(f"""f.id IN (SELECT facility_id FROM filings WHERE item_id IN ({marks})
                                    GROUP BY facility_id HAVING COUNT(DISTINCT item_id) = ?)""")
            sel_params += c.items + [len(c.items)]
    if c.kubuns:
        if c.mode == "or":
            sel.append(f"f.id IN (SELECT facility_id FROM fac_kubun WHERE kubun_id IN ({','.join('?' * len(c.kubuns))}))")
            sel_params += c.kubuns
        else:
            for kb in c.kubuns:
                sel.append("f.id IN (SELECT facility_id FROM fac_kubun WHERE kubun_id = ?)")
                sel_params.append(kb)
    if sel:
        where.append("(" + (" OR " if c.mode == "or" else " AND ").join(sel) + ")")
        params += sel_params
    # 届け出ていない（どれも届け出ていない）
    if c.ex_items:
        where.append(f"f.id NOT IN (SELECT facility_id FROM filings WHERE item_id IN ({','.join('?' * len(c.ex_items))}))")
        params += c.ex_items
    if c.ex_kubuns:
        where.append(f"f.id NOT IN (SELECT facility_id FROM fac_kubun WHERE kubun_id IN ({','.join('?' * len(c.ex_kubuns))}))")
        params += c.ex_kubuns
    if c.has_hosp:
        hw, hp = _hosp_sql(c)
        where.append(f"f.id IN (SELECT facility_id FROM hstats WHERE {hw})")
        params += hp
    kwhere, kparams = "", []
    if kx:
        kwhere, kparams = "x.kijun_id IN (SELECT id FROM kijun WHERE name = ?)", [kx]
    elif k:
        kwhere, kparams = "x.kijun_id IN (SELECT id FROM kijun WHERE name_search LIKE ?)", [f"%{search_key(k)}%"]
        if not con.execute("SELECT 1 FROM kijun WHERE name_search LIKE ?", kparams).fetchone():
            # 施設基準の名称に無い語でも、区分（急性期一般入院料１など）に当てはまればそちらで探す
            kb_ids = [r[0] for r in con.execute("SELECT id FROM kubuns WHERE search LIKE ?", kparams)]
            if kb_ids:
                where.append(f"f.id IN (SELECT facility_id FROM fac_kubun WHERE kubun_id IN ({','.join('?' * len(kb_ids))}))")
                params += kb_ids
                return " AND ".join(where), params, "", []
    if kwhere:
        # 「施設ごとに届出を確認する」(EXISTS)形だと、「加算」のように多くの施設基準に
        # 当てはまる語で全国9万施設を1件ずつ調べて1.6秒かかった。先に施設基準→施設の
        # 索引(ix_fil_kijun)で該当施設を集めてから絞る形にする。
        where.append(f"f.id IN (SELECT x.facility_id FROM filings x WHERE {kwhere})")
        params += kparams
    return (" AND ".join(where) or "1"), params, kwhere, kparams


def _form_ctx(con) -> dict:
    """検索フォームに要るもの。届出項目（約1,300件）はページにJSONで埋め込み、入力候補と
    「一覧から選ぶ」をブラウザ側で組み立てる（gzipで20KB程度）。"""
    items = con.execute(
        """SELECT i.id, i.symbol, i.section, kj.name AS kijun, i.n_facilities
           FROM items i JOIN kijun kj ON kj.id = i.kijun_id ORDER BY i.id"""
    ).fetchall()
    item_data = [
        {"id": r["id"], "s": r["symbol"] or "", "n": r["kijun"], "c": r["n_facilities"], "g": r["section"],
         "k": search_key(f'{r["symbol"]} {r["kijun"]}')}
        for r in items
    ]
    sections = list(dict.fromkeys(r["section"] for r in items))
    for i in item_data:
        i["id"] = f"i{i['id']}"
    # 入院基本料の区分も候補に出す（「一覧から選ぶ」には出さない。g が空）
    item_data += [
        {"id": f"b{r['id']}", "s": "区分", "n": r["name"], "p": r["kijun"], "c": r["n_facilities"], "g": "",
         "k": r["search"]}
        for r in _kubun_rows(con)
    ]
    return {"prefs": _prefs(con), "item_data": item_data, "item_sections": sections}


def _kubun_rows(con, ids: list[int] | None = None) -> list[sqlite3.Row]:
    sql = """SELECT b.id, b.name, b.search, b.n_facilities, b.n_ref, kj.name AS kijun
             FROM kubuns b JOIN kijun kj ON kj.id = b.kijun_id"""
    if ids is None:
        return con.execute(sql + " ORDER BY b.id").fetchall()
    if not ids:
        return []
    rows = con.execute(sql + f" WHERE b.id IN ({','.join('?' * len(ids))})", ids).fetchall()
    order = {i: n for n, i in enumerate(ids)}
    return sorted(rows, key=lambda r: order[r["id"]])


def _kubun_hits(con, kb_ids: list[int], where: str, params: list,
                fac_ids: list[str] | None = None) -> dict[str, dict[int, sqlite3.Row]]:
    """施設ごとに、選んだ区分のうち当てはまるもの（ref=1 なら病床機能報告からの参考値）。"""
    if not kb_ids:
        return {}
    sql = f"SELECT facility_id, kubun_id, ref, start_date FROM fac_kubun WHERE kubun_id IN ({','.join('?' * len(kb_ids))})"
    args: list = list(kb_ids)
    if fac_ids is not None:
        sql += f" AND facility_id IN ({','.join('?' * len(fac_ids))})"
        args += fac_ids
    else:
        sql += f" AND facility_id IN (SELECT f.id FROM facilities f WHERE {where})"
        args += params
    hits: dict[str, dict[int, sqlite3.Row]] = {}
    for r in con.execute(sql, args):
        hits.setdefault(r["facility_id"], {})[r["kubun_id"]] = r
    return hits


# トップの「こんな探し方ができます」。周辺ビジネス（製薬・医療機器の営業、人材紹介、コンサル）がよく
# 調べそうな組み合わせを、実際の検索URLと件数つきで出す。施設基準名は部分一致（k）、区分は名前で引く。
EXAMPLES = [
    {"label": "地域包括ケア病棟のある病院", "pref": "東京都", "k": "地域包括ケア病棟入院料", "ftype": "病院"},
    {"label": "回復期リハビリテーション病棟のある病院", "pref": "大阪府", "k": "回復期リハビリテーション病棟入院料", "ftype": "病院"},
    {"label": "急性期一般入院料１の病院", "pref": "", "kubun": "急性期一般入院料１"},
    {"label": "在宅療養支援診療所", "pref": "福岡県", "k": "在宅療養支援診療所"},
    {"label": "外来腫瘍化学療法診療料を届け出ている医療機関", "pref": "愛知県", "k": "外来腫瘍化学療法診療料"},
    {"label": "緩和ケア病棟のある病院", "pref": "", "k": "緩和ケア病棟入院料"},
]
_examples_cache: dict[str, list[dict]] = {}


def _examples(con) -> list[dict]:
    built = _meta(con).get("built_at", "")
    if built in _examples_cache:
        return _examples_cache[built]
    prefs = {r["name"]: r["code"] for r in _prefs(con)}
    out = []
    for ex in EXAMPLES:
        c = Cond(pref=prefs.get(ex["pref"], ""), k=ex.get("k", ""), ftypes=[ex["ftype"]] if ex.get("ftype") else [])
        if ex.get("kubun"):
            r = con.execute("SELECT id FROM kubuns WHERE name = ?", (ex["kubun"],)).fetchone()
            if not r:
                continue
            c.kubuns = [r["id"]]
        where, params, _, _ = _search_sql(con, c)
        n = con.execute(f"SELECT COUNT(*) FROM facilities f WHERE {where}", params).fetchone()[0]
        if n:
            out.append({"label": ex["label"], "pref": ex["pref"] or "全国", "n": n, "url": "/search?" + c.query()})
    _examples_cache.clear()
    _examples_cache[built] = out
    return out


REGIONS = [("北海道・東北", 1, 7), ("関東", 8, 14), ("中部", 15, 23), ("近畿", 24, 30),
           ("中国", 31, 35), ("四国", 36, 39), ("九州・沖縄", 40, 47)]


# 入院基本料の区分の並び順：入院基本料の種類ごとにまとめ、その中は看護配置の基準が高い（手厚い）順。
KUBUN_GROUP_ORDER = ["一般病棟入院基本料", "特定機能病院入院基本料", "専門病院入院基本料", "療養病棟入院基本料",
                     "障害者施設等入院基本料", "精神病棟入院基本料", "結核病棟入院基本料",
                     "有床診療所入院基本料", "有床診療所療養病床入院基本料"]
_SPECIAL_KUBUN = ("特別入院基本料", "超過減算", "経過措置", "注11")


def kubun_sort_key(kijun: str, name: str) -> tuple:
    """区分を看護の基準が高い順に並べるキー。
    - 「N対1」はNが小さいほど上（７対１ → １０対１ → １３対１ …）
    - 一般病棟：急性期病院Ａ → 急性期病院Ｂ → 急性期一般入院料１〜６ → 地域一般入院料１〜３
    - 同じ配置なら 急性期病院Ａ → Ｂ → Ｃ → 記号なし（特定機能病院・精神病棟）
    - 番号付き（入院料１・入院基本料１など）は番号が小さいほど上
    - 特別入院基本料・夜勤時間特別入院基本料・超過減算・経過措置などの例外は最後"""
    n = unicodedata.normalize("NFKC", name)
    special = 1 if any(w in n for w in _SPECIAL_KUBUN) else 0
    m = re.search(r"(\d+)対1", n)
    ratio = int(m.group(1)) if m else 99
    letter = next((i for i, c in enumerate("ABC") if re.search(rf"(病院|特定機能病院){c}", n)), 3)
    tier = 50
    if (m2 := re.search(r"急性期一般入院料(\d+)", n)):
        tier = 10 + int(m2.group(1))
    elif (m2 := re.search(r"地域一般入院料(\d+)", n)):
        tier = 20 + int(m2.group(1))
    elif n.startswith("急性期病院"):
        tier = 0
    elif "割" in n:
        tier = 60
    num_m = re.search(r"入院(基本)?料(\d+)$", n)
    num = int(num_m.group(2)) if num_m else 40
    # 療養病棟は令和6年改定後の「入院料１・２」が今の名前。旧名の「入院基本料１・２」は後ろに
    old = 1 if kijun == "療養病棟入院基本料" and "入院基本料" in n else 0
    return (special, ratio, tier, letter, old, num, n)


def _kubun_groups(con) -> list[tuple[str, list]]:
    rows = [r for r in _kubun_rows(con) if r["n_facilities"]]
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault(r["kijun"], []).append(r)
    order = {k: i for i, k in enumerate(KUBUN_GROUP_ORDER)}
    return [(k, sorted(v, key=lambda r: kubun_sort_key(k, r["name"])))
            for k, v in sorted(groups.items(), key=lambda kv: order.get(kv[0], 99))]


def _cond_table_ctx(con) -> dict:
    """トップの条件表（都道府県・届出項目をチェックボックスで並べる）に要るもの。サーバー側で
    全部描くので、JavaScript が無くても選んで検索できる。"""
    prefs = _prefs(con)
    regions = [(name, [p for p in prefs if lo <= int(p["code"]) <= hi]) for name, lo, hi in REGIONS]
    rows = con.execute(
        """SELECT i.id, i.symbol, i.section, kj.name AS kijun, i.n_facilities
           FROM items i JOIN kijun kj ON kj.id = i.kijun_id ORDER BY i.id"""
    ).fetchall()
    sections: dict[str, list] = {}
    for r in rows:
        sections.setdefault(r["section"], []).append(r)
    return {"regions": regions, "sections": list(sections.items()), "kubun_groups": _kubun_groups(con), "ftypes": FTYPES}


def _hosp_counts(con) -> dict[str, int]:
    """条件表の病床機能・設備のチェックボックスに添える件数（その病床・設備がある病院の数）。"""
    try:
        cols = [col for _, col, _ in H_FUNCS] + [col for _, col, _ in H_EQUIP] + [col for _, col, _ in H_ROLE]
        r = con.execute("SELECT " + ", ".join(f"SUM({c} > 0) AS {c}" for c in cols) + ", COUNT(*) AS n FROM hstats").fetchone()
    except sqlite3.OperationalError:
        return {}
    return {k: r[k] or 0 for k in r.keys()}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    cond = Cond.from_request(request)   # 検索結果の「条件を変更する」から来た時は、選んだ条件を入れた状態で開く
    with db() as con:
        ctx = _cond_table_ctx(con)
        examples = _examples(con)
        type_counts = {r["ftype"]: r["n"] for r in con.execute("SELECT ftype, COUNT(*) AS n FROM facilities GROUP BY ftype")}
        hosp_counts = _hosp_counts(con)
        kd_top = con.execute("""SELECT month, SUM(kind = '新規') AS n_new, SUM(kind = '取り下げ') AS n_drop FROM kdiff
                                WHERE month = (SELECT MAX(month) FROM kdiff)""").fetchone() if _has_kdiff(con) else None
    return render(request, "index.html", cond=cond, kd_top=kd_top, examples=examples, type_counts=type_counts, hosp_counts=hosp_counts,
                  sel_items=set(cond.items), sel_kubuns=set(cond.kubuns),
                  ex_items=set(cond.ex_items), ex_kubuns=set(cond.ex_kubuns), **ctx)


@app.get("/facilities/suggest.json")
def facility_suggest(q: str = "", pref: str = ""):
    """トップの「医療機関を調べる」の入力候補（名前の一部、病院・有床診療所を先に）。"""
    key = search_key(q)
    if len(key) < 2:
        return JSONResponse([])
    sql = """SELECT id, name, pref_name, city, ftype, n_kijun FROM facilities WHERE name_search LIKE ?"""
    args: list = [f"%{key}%"]
    if pref:
        sql += " AND pref_code = ?"
        args.append(pref)
    sql += """ ORDER BY CASE WHEN name_search LIKE ? THEN 0 ELSE 1 END,
                        CASE ftype WHEN '病院' THEN 0 WHEN '有床診療所' THEN 1 ELSE 2 END, n_kijun DESC LIMIT 12"""
    args.append(f"{key}%")
    with db() as con:
        rows = con.execute(sql, args).fetchall()
    return JSONResponse([{"url": facility_url(r["id"]), "name": r["name"], "where": f'{r["pref_name"]} {r["city"] or ""}'.strip(),
                          "ftype": r["ftype"], "n": r["n_kijun"]} for r in rows])


@app.get("/areas/{pref}.json")
def areas_json(pref: str):
    """検索フォームで都道府県を選んだ時に出す二次医療圏と市区町村。"""
    with db() as con:
        rows = con.execute(
            "SELECT area, city, n FROM areas WHERE pref_code = ? ORDER BY area_order, area, city_order",
            (pref,),
        ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        a = out.setdefault(r["area"], {"name": r["area"], "n": 0, "cities": []})
        a["n"] += r["n"]
        a["cities"].append({"name": r["city"], "n": r["n"]})
    return JSONResponse(list(out.values()), headers={"Cache-Control": "public, max-age=3600"})


def _selected_items(con, ids: list[int]) -> list[sqlite3.Row]:
    if not ids:
        return []
    rows = con.execute(
        f"""SELECT i.id, i.symbol, i.section, kj.name AS kijun FROM items i JOIN kijun kj ON kj.id = i.kijun_id
            WHERE i.id IN ({','.join('?' * len(ids))})""",
        ids,
    ).fetchall()
    order = {i: n for n, i in enumerate(ids)}
    return sorted(rows, key=lambda r: order[r["id"]])


def _item_hits(con, item_ids: list[int], where: str, params: list, fac_ids: list[str] | None = None) -> dict[str, set]:
    """施設ごとに、選んだ届出項目のうち届け出ているもの。"""
    if not item_ids:
        return {}
    sql = f"SELECT facility_id, item_id FROM filings WHERE item_id IN ({','.join('?' * len(item_ids))})"
    args: list = list(item_ids)
    if fac_ids is not None:
        sql += f" AND facility_id IN ({','.join('?' * len(fac_ids))})"
        args += fac_ids
    else:
        sql += f" AND facility_id IN (SELECT f.id FROM facilities f WHERE {where})"
        args += params
    hits: dict[str, set] = {}
    for fid, iid in con.execute(sql, args):
        hits.setdefault(fid, set()).add(iid)
    return hits


def _sel_columns(con, c: Cond, where: str, params: list, fac_ids: list[str] | None = None):
    """選んだ届出項目・区分を結果の列にする。戻り値は (列の一覧, 施設ごとの {列key: 印})。
    印は "ok"（届け出ている／公式の区分）、"ref"（病床機能報告からの参考値）、
    "ref_changed"・"ref_likely_changed"（参考値だが、その後に届出が出し直されている）。"""
    cols = [{"key": f"i{r['id']}", "head": r["symbol"], "title": r["kijun"], "label": f"{r['symbol']}（{r['kijun']}）",
             "kubun": False} for r in _selected_items(con, c.items)]
    kbs = _kubun_rows(con, c.kubuns)
    cols += [{"key": f"b{r['id']}", "head": r["name"], "title": f"{r['kijun']}の区分",
              "label": f"区分：{r['name']}（{r['kijun']}）", "kubun": True} for r in kbs]
    marks: dict[str, dict[str, str]] = {}
    if fac_ids == []:
        return cols, marks
    # 「列を出すだけ」の項目も、届け出ていれば○を付ける
    for fid, got in _item_hits(con, c.items + c.sh_items, where, params, fac_ids).items():
        marks.setdefault(fid, {}).update({f"i{i}": "ok" for i in got})
    ref_date = _meta(con).get("kubun_ref_date")
    kb_of = {r["id"]: r for r in kbs + _kubun_rows(con, c.sh_kubuns)}
    for fid, got in _kubun_hits(con, c.kubuns + c.sh_kubuns, where, params, fac_ids).items():
        m = marks.setdefault(fid, {})
        for kid, h in got.items():
            if not h["ref"]:
                m[f"b{kid}"] = "ok"
            else:
                note = kubun_ref_note(kb_of[kid]["kijun"] + kb_of[kid]["name"], h["start_date"], ref_date)
                m[f"b{kid}"] = f"ref_{note}" if note else "ref"
    return cols, marks


def _ex_columns(con, c: Cond) -> list[dict]:
    """「届け出ていない」条件の項目（結果はどれも届け出ていないので印は付かない）と、「列を出すだけ」の
    項目（絞り込まず、届け出ていれば○）も結果の列に出す。"""
    cols = []
    for ids, kbs, flag, note_i, note_b in ((c.ex_items, c.ex_kubuns, "ex", "（届け出ていない条件）", "（当てはまらない条件）"),
                                           (c.sh_items, c.sh_kubuns, "sh", "", "")):
        cols += [{"key": f"i{r['id']}", "head": r["symbol"] or r["kijun"], "title": r["kijun"] + note_i,
                  "label": f"{r['symbol']}（{r['kijun']}）", "kubun": False, flag: True} for r in _selected_items(con, ids)]
        cols += [{"key": f"b{r['id']}", "head": r["name"], "title": f"{r['kijun']}の区分" + note_b,
                  "label": f"区分：{r['name']}（{r['kijun']}）", "kubun": True, flag: True} for r in _kubun_rows(con, kbs)]
    return cols


def _item_labels(con, items: list[int], kubuns: list[int]) -> list[dict]:
    """届出項目・区分の表示名（{key, head, title}）。key は検索のパラメータの値（i+id / b+id）。"""
    out = [{"key": f"i{r['id']}", "id": r["id"], "head": r["symbol"] or r["kijun"], "title": r["kijun"]}
           for r in _selected_items(con, items)]
    out += [{"key": f"b{r['id']}", "id": r["id"], "head": r["name"], "title": f"{r['kijun']}の区分"}
            for r in _kubun_rows(con, kubuns)]
    return out


# 名前の末尾の区分（「１」「（Ⅰ）」など）。これだけが違う届出を、区分違いの同じ届出とみなす
_FAMILY_TAIL = re.compile(r"(?:[０-９0-9]+|[（(](?:[ⅠⅡⅢⅣⅤⅥ]+|[ＩＶ]+)[）)])$")
_FAMILIES: dict[str, list[dict]] = {}
FAMILY_MAX = 6          # これより多いもの（ベースアップ評価料など）は出さない
QUICK_ADD = ("beds", "doc", "amb", "sga")   # 検索結果で1回押すだけで足せる列（H_ADD のキー）


def _quick_widen(con, c: Cond) -> list[dict]:
    """選んだ届出の区分違い（感染対策向上加算２ を選んだ時の １・３）も含めて探し直すリンク（{label, title, url}）。"""
    if not _FAMILIES:
        fam: dict[str, list[dict]] = {}
        for r in con.execute("""SELECT i.id, i.symbol, kj.name FROM items i JOIN kijun kj ON kj.id = i.kijun_id
                                WHERE i.n_facilities > 0 ORDER BY kj.name"""):
            base = _FAMILY_TAIL.sub("", r["name"])
            if base != r["name"]:
                fam.setdefault(base, []).append({"id": r["id"], "head": r["symbol"] or r["name"], "title": r["name"]})
        _FAMILIES.update({b: v for b, v in fam.items() if 2 <= len(v) <= FAMILY_MAX})
    by_id = {m["id"]: v for v in _FAMILIES.values() for m in v}
    out, groups = [], c._groups()
    for n, g in enumerate(groups):
        fam = by_id.get(g[0])
        if not fam or not set(g) <= {m["id"] for m in fam}:
            continue
        rest = [m for m in fam if m["id"] not in c.items and m["id"] not in c.ex_items]
        if not rest:
            continue
        ids = [m["id"] for m in fam if m["id"] in g or m in rest]
        new = groups[:n] + [ids] + groups[n + 1:]
        w = replace(c, groups=new, items=list(dict.fromkeys(i for x in new for i in x)),
                    sh_items=[i for i in c.sh_items if i not in ids],
                    mode="or" if len(new) == 1 and not c.kubuns else c.mode)
        out.append({"label": "・".join(m["head"] for m in rest), "title": "・".join(m["title"] for m in rest),
                    "url": "/search?" + w.query()})
    return out[:3]


def _relax(con, c: Cond) -> list[dict]:
    """0件だった時に、条件を1つだけゆるめると何件になるか（{label, n, url}。0件のままのものは出さない）。
    例：抗菌薬適正使用体制加算は診療所の届出なので、「病院」を選んでいると0件になる。"""
    tries = []
    if c.ftypes:
        tries.append((f"「{'・'.join(c.ftypes)}」だけに絞らない", replace(c, ftypes=[])))
    if c.n_selected > 1 and c.mode != "or":
        tries.append(("選んだ届出の、どれか1つでも届け出ている", replace(c, mode="or")))
    if c.areas or c.cities:
        tries.append(("県全体で探す", replace(c, areas=[], cities=[])))
    elif c.prefs:
        tries.append(("全国で探す", replace(c, prefs=[], pref="")))
    out = []
    for label, w in tries:
        where, params, _, _ = _search_sql(con, w)
        n = con.execute(f"SELECT COUNT(*) FROM facilities f WHERE {where}", params).fetchone()[0]
        if n:
            out.append({"label": label, "n": n, "url": "/search?" + w.query()})
    return out


def _quick_cols(c: Cond, hosp_cols: list[dict]) -> list[dict]:
    """まだ表に出ていない、よく使う列（病院のデータ）を足すリンク（{label, url}）。診療所だけの検索では出さない。"""
    if c.ftypes and "病院" not in c.ftypes:
        return []
    have = {h["col"] for h in hosp_cols}
    return [{"label": label, "url": "/search?" + replace(c, adds=c.adds + [k]).query()}
            for _, k, col, label, _ in H_ADD if k in QUICK_ADD and col not in have]


def _ex_labels(con, c: Cond) -> list[dict]:
    """届け出ていない条件の表示名。"""
    return _item_labels(con, c.ex_items, c.ex_kubuns)


_ITEM_SUGGEST: list[dict] = []


# 届出を名前で探す時の、現場でよく使う呼び方 → 正式名称に含まれる言葉（トップの「届出名から検索する」と「列を追加する」の候補で共通）
ITEM_ALIAS = {"icu": "特定集中治療室", "hcu": "ハイケアユニット", "scu": "脳卒中ケアユニット", "nicu": "新生児特定集中治療室",
              "picu": "小児特定集中治療室", "mficu": "総合周産期特定集中治療室", "gcu": "新生児治療回復室",
              "回リハ": "回復期リハビリテーション", "地ケア": "地域包括ケア"}
templates.env.globals["item_alias"] = ITEM_ALIAS


@app.get("/items/suggest.json")
def items_suggest(q: str = Query("", max_length=60)):
    """届出項目・区分の名前の入力候補（検索結果の「列を追加する」の届出の列で使う）。"""
    if not _ITEM_SUGGEST:
        with db() as con:
            for r in con.execute("""SELECT i.id, i.symbol, kj.name AS kijun, i.n_facilities AS n
                                    FROM items i JOIN kijun kj ON kj.id = i.kijun_id"""):
                _ITEM_SUGGEST.append({"key": f"i{r['id']}", "head": r["symbol"] or r["kijun"], "title": r["kijun"],
                                      "n": r["n"], "k": search_key(f"{r['symbol']} {r['kijun']}")})
            for r in _kubun_rows(con):
                _ITEM_SUGGEST.append({"key": f"b{r['id']}", "head": r["name"], "title": f"{r['kijun']}の区分",
                                      "n": r["n_facilities"], "k": search_key(f"{r['name']} {r['kijun']}")})
    key = search_key(q.strip())
    if not key:
        return JSONResponse([])
    alias = search_key(ITEM_ALIAS.get(key, ""))
    hits = sorted((x for x in _ITEM_SUGGEST if key in x["k"] or (alias and alias in x["k"])), key=lambda x: -(x["n"] or 0))[:20]
    return JSONResponse([{k: x[k] for k in ("key", "head", "title", "n")} for x in hits])


DPC_KIND_ORDER = {"grp": 0, "tx": 1, "dis": 2, "dsurg": 2, "mdc": 3}
DPC_KIND_LABEL = {"grp": "まとめ", "tx": "治療", "dis": "病気", "dsurg": "手術あり", "mdc": "分野"}


def _dpc_out(r: dict, via: str = "") -> dict:
    """via＝名前ではなく病名（ICD-10の病名・ふだんの呼び方）で見つかった時の、その病名"""
    sub = r["sub"] if r["kind"] in ("tx", "grp", "mdc") else (f"「{via}」を含む" if via else "")
    return {"key": r["key"], "head": r["short"], "sub": sub, "kind": DPC_KIND_LABEL[r["kind"]], "n": r["n_fac"],
            "ops": r["ops"].replace("\t", "・") if r["kind"] == "tx" and r["short"] != r["name"] else ""}


@app.get("/dpc/suggest.json")
def dpc_suggest(q: str = Query("", max_length=60)):
    """DPCで探せる項目（治療・まとめ・病気・病気の手術あり・分野）の入力候補。
    - 「胃がん」のように「がん」を含む語は、悪性腫瘍の病気（とその治療）で、残りの語を含むもの
    - PCI・TAVI・ESD などの呼び方は dpc_topics.ALIASES で手術の名前に置き換えて探す
    - 空なら、よく使われそうな項目（まとめ・全国で多い治療・分野）を出す"""
    items = list(dpc_meta().get("items", {}).values())
    if not items:
        return JSONResponse([])
    key = search_key(q.strip())
    if not key:
        top = sorted((r for r in items if r["kind"] == "tx"), key=lambda r: -r["total"])[:12]
        rows = [r for r in items if r["kind"] == "grp"] + top + \
            sorted((r for r in items if r["kind"] == "mdc"), key=lambda r: r["key"] == "mall")
        return JSONResponse([_dpc_out(r) for r in rows])
    parts = [x for x in re.split(r"がん|癌|ガン", key) if x]
    cancer = len(parts) != 1 or parts[0] != key
    frags = [search_key(f) for a, fs in dpc_topics.ALIASES.items() for f in fs
             if len(key) >= 2 and (search_key(a).startswith(key) or key.startswith(search_key(a)))]

    via: dict[str, str] = {}
    # 病名（ICD-10の病名・ふだんの呼び方）で見つかった病気。その病気の治療も候補に出す（「膵臓がん」→膵臓の腫瘍の手術）
    by_alias: dict[str, str] = {}
    for r in items:
        if r["kind"] == "dis":
            for a, ks in r.get("alt_keys", ()):
                if any(key in k for k in ks):
                    by_alias.setdefault(r["dpc6"], a)
                    break

    def rank(r) -> int | None:
        """当てはまり方：0＝名前に当てはまる・病名で見つかった、1＝説明（病気の名前）に当てはまる、
        2＝手術の名前だけに当てはまる、None＝当てはまらない"""
        if r["key"] == key or key in r["s_name"] or key in r["s_head"]:
            return 0
        if r["kind"] in ("dis", "dsurg") and r["dpc6"] in by_alias:
            via[r["key"]] = by_alias[r["dpc6"]]
            return 0
        if cancer and r["cancer"] and parts and all(x in r["s_name"] for x in parts):
            return 0
        if key in r["s_sub"] or (cancer and r["cancer"] and all(x in r["s_sub"] for x in parts)):
            return 1
        if r["kind"] in ("tx", "grp") and set(r["dpc6"].split()) & set(by_alias):
            return 1
        if key in r["search"] or (cancer and r["cancer"] and all(x in r["search"] for x in parts)):
            return 2
        return 2 if r["kind"] == "tx" and any(f in r["search"] for f in frags) else None
    hits = [(k, r) for r in items if (k := rank(r)) is not None]
    # 並び：当てはまり方→まとめ→治療→病気（その病気の手術ありを続ける）→分野。同じ種類の中は全国の件数の多い順
    dis_rank = {r["dpc6"]: -r["total"] for _, r in hits if r["kind"] == "dis"}
    hits.sort(key=lambda kr: (kr[0], DPC_KIND_ORDER[kr[1]["kind"]],
                              dis_rank.get(kr[1]["dpc6"], -kr[1]["total"]) if kr[1]["kind"] in ("dis", "dsurg")
                              else -kr[1]["total"], kr[1]["kind"] == "dsurg"))
    return JSONResponse([_dpc_out(r, via.get(r["key"], "")) for _, r in hits[:30]])


@app.get("/dpc/children.json")
def dpc_children(key: str = Query("", max_length=8)):
    """分野（m01〜m18）の手術ありの内訳：その分野の病気ごとの手術あり（s＋上6桁）と治療（t…）。全国の人数の多い順"""
    r = dpc_meta().get("items", {}).get(key)
    if not r or r["kind"] != "mdc" or not r["mdc"]:
        return JSONResponse([])
    kids = sorted((x for x in dpc_meta()["items"].values() if x["mdc"] == r["mdc"] and x["kind"] in ("dsurg", "tx")),
                  key=lambda x: -x["total"])


    def label(x: dict) -> str:   # 病気の名前に、ふだんの呼び方を1つ添える（例：黄斑、後極変性（加齢黄斑変性など））
        base = x["short"].removesuffix("（手術あり）")
        common = [a for a, _ in x.get("alt_keys", ()) if a in dpc_topics.DIS_ALIASES]
        return f"{base}（{common[0]}など）" if common else base
    return JSONResponse([dict(_dpc_out(x), label=label(x)) for x in kids])


@app.get("/search", response_class=HTMLResponse)
def search(request: Request, page: int = Query(1, ge=1)):
    c = Cond.from_request(request)
    if c.kx and not c.k:
        c.k, c.kx = c.kx, ""
    with db() as con:
        where, params, kwhere, kparams = _search_sql(con, c)
        total = con.execute(f"SELECT COUNT(*) FROM facilities f WHERE {where}", params).fetchone()[0]
        pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(page, pages)
        hosp_cols = _hosp_cols(c)
        join, order = _order_sql(c, hosp_cols)
        rows = con.execute(
            f"""SELECT f.* FROM facilities f {join} WHERE {where}
                ORDER BY {order} LIMIT ? OFFSET ?""",
            params + [PAGE_SIZE, (page - 1) * PAGE_SIZE],
        ).fetchall()
        ids = [r["id"] for r in rows]
        sel_cols, marks = _sel_columns(con, c, where, params, ids)
        ex_labels, ex_cols = _ex_labels(con, c), _ex_columns(con, c)
        sh_labels = _item_labels(con, c.sh_items, c.sh_kubuns)
        quick_widen = _quick_widen(con, c)
        relax = _relax(con, c) if not total else []
        hosp_vals = _hosp_values(con, ids, dpc6s=[h["dpc"] for h in hosp_cols if h.get("dpc")]) if hosp_cols else {}
        hits: dict[str, list[str]] = {}
        if kwhere and ids:
            for h in con.execute(
                f"""SELECT DISTINCT x.facility_id, kj.name FROM filings x JOIN kijun kj ON kj.id = x.kijun_id
                    WHERE x.facility_id IN ({','.join('?' * len(ids))}) AND {kwhere}
                    ORDER BY kj.n_facilities DESC""",
                ids + kparams,
            ):
                hits.setdefault(h["facility_id"], []).append(h["name"])
        matched_kijun = []
        exact_k = bool(c.k) and con.execute("SELECT 1 FROM kijun WHERE name = ?", (c.k,)).fetchone() is not None
        matched_kubun = []
        if c.k and not c.kx and not exact_k:
            matched_kijun = con.execute(
                "SELECT name, n_facilities FROM kijun WHERE name_search LIKE ? ORDER BY n_facilities DESC LIMIT 30",
                [f"%{search_key(c.k)}%"],
            ).fetchall()
            if not matched_kijun:
                matched_kubun = con.execute(
                    """SELECT b.id, b.name, kj.name AS kijun, b.n_facilities FROM kubuns b JOIN kijun kj ON kj.id = b.kijun_id
                       WHERE b.search LIKE ? ORDER BY b.n_facilities DESC""",
                    [f"%{search_key(c.k)}%"],
                ).fetchall()
        ctx = {"prefs": _prefs(con)}
    pref_name = "・".join(p["name"] for p in ctx["prefs"] if p["code"] in c.prefs)
    return render(
        request, "search.html",
        rows=rows, hits=hits, sel_cols=sel_cols, table_cols=sel_cols + ex_cols, marks=marks, total=total,
        hosp_cols=hosp_cols, hosp_vals=hosp_vals, hosp_fmt=_hosp_fmt, page=page, pages=pages,
        pref_name=pref_name, cond=c, matched_kijun=matched_kijun, matched_kubun=matched_kubun,
        has_kubun=any(col["kubun"] for col in sel_cols) or bool(matched_kubun),
        csv_url="/search.csv?" + c.query(),
        ex_labels=ex_labels, add_groups=H_ADD_GROUPS, relax=relax, quick_widen=quick_widen, quick_cols=_quick_cols(c, hosp_cols),
        sh_labels=sh_labels, grouped=any(len(g) > 1 for g in c._groups()), add_hidden=c.pairs(add=False), add_url=lambda: "/search?" + c.query(),
        has_occ=any(h["col"] == "occ" for h in hosp_cols),
        has_ward_staff=any(h["col"].startswith("w_") for h in hosp_cols),
        page_url=lambda p: "/search?" + c.query(page=p),
        sort_url=lambda col, first="desc": "/search?" + (c.query(
            sort=col, order=("asc" if c.eff_order == "desc" else "desc") if c.eff_sort == col else first) if col
            else c.query(sort="", order="")),
        narrow_url=lambda name: "/search?" + Cond(prefs=c.prefs, areas=c.areas, cities=c.cities, ftypes=c.ftypes,
                                                  q=c.q, k=name).query(),
        kubun_url=lambda kid: "/search?" + Cond(prefs=c.prefs, areas=c.areas, cities=c.cities, ftypes=c.ftypes,
                                                q=c.q, kubuns=[kid]).query(),
        **ctx,
    )


MYLIST_MAX = 100   # マイリストに入れられる医療機関の数（ブラウザに保存。サーバーには残さない）


def _mylist_kind(fid: str):
    """IDから医科（9桁）・歯科（10桁、3桁目が3）・薬局（10桁、3桁目が4）を見分ける。"""
    if re.fullmatch(r"\d{9}", fid):
        return "", "facilities", "kdiff", facility_url(fid)
    if re.fullmatch(r"\d{2}[34]\d{7}", fid):
        K = ymod.SHIKA if fid[2] == "3" else ymod.YAKKYOKU
        return K.word, K.t("fac"), K.t("kdiff"), K.url(fid)
    return None


@app.get("/mylist", response_class=HTMLResponse)
def mylist(request: Request):
    """マイリスト：☆を付けた医療機関と最近の検索（どちらもこのブラウザに保存したもの）。"""
    return render(request, "mylist.html")


@app.get("/mylist/rows.json")
def mylist_rows(id: list[str] = Query([], max_length=MYLIST_MAX)):
    """マイリストの医療機関の今の情報（名前・種類・所在地・届出の数・許可病床数・最新の月の届出の動き）。"""
    out = []
    with db() as con:
        hv = _hosp_values(con, [i for i in id if re.fullmatch(r"\d{9}", i)])
        for fid in dict.fromkeys(id):
            k = _mylist_kind(fid)
            if not k:
                continue
            word, ft, dt, url = k
            r = con.execute(f"SELECT * FROM {ft} WHERE id = ?", (fid,)).fetchone()
            if not r:
                out.append({"id": fid, "gone": True})
                continue
            item = {"id": fid, "url": url, "name": r["name"], "type": r["ftype"] if not word else word,
                    "pref": r["pref_name"], "city": r["city"] or "", "n_kijun": r["n_kijun"],
                    "beds": (hv.get(fid) or {}).get("beds")}
            if cmod.has_table(con, dt):
                last = con.execute(f"SELECT MAX(month) FROM {dt} WHERE pref_code = ?", (r["pref_code"],)).fetchone()[0]
                if last:
                    cnt = dict(con.execute(f"SELECT kind, COUNT(*) FROM {dt} WHERE facility_id = ? AND month = ? GROUP BY kind",
                                           (fid, last)).fetchall())
                    item["month"] = last
                    item["changes"] = {k2: cnt.get(k2, 0) for k2 in ("新規", "変更", "取り下げ")}
            out.append(item)
    return JSONResponse({"items": out}, headers={"X-Robots-Tag": "noindex"})


MAP_MAX = 3000   # 地図に出す医療機関の上限（多いと点が重なって見えず、ブラウザも重くなる）


@app.get("/search/map.json")
def search_map(request: Request):
    """検索結果を地図に出すための位置（医療情報ネットの所在地座標）。並びは検索結果と同じで、上から MAP_MAX 件まで。
    点を押した時に出す値は、検索結果に出している列（許可病床数・追加した列など）と同じ。"""
    c = Cond.from_request(request)
    if c.kx and not c.k:
        c.k, c.kx = c.kx, ""
    with db() as con:
        where, params, _, _ = _search_sql(con, c)
        hosp_cols = _hosp_cols(c)
        join, order = _order_sql(c, hosp_cols)
        total = con.execute(f"SELECT COUNT(*) FROM facilities f WHERE {where}", params).fetchone()[0]
        no_pos = con.execute(
            f"""SELECT COUNT(*) FROM facilities f WHERE {where}
                AND f.id NOT IN (SELECT facility_id FROM navi WHERE lat IS NOT NULL)""", params).fetchone()[0]
        rows = con.execute(
            f"""SELECT f.id, f.name, f.ftype, f.pref_name, f.address, n.lat, n.lng FROM facilities f {join}
                JOIN navi n ON n.facility_id = f.id AND n.lat IS NOT NULL
                WHERE {where} ORDER BY {order} LIMIT ?""", params + [MAP_MAX]).fetchall()
        ids = [r["id"] for r in rows]
        hv = _hosp_values(con, ids, dpc6s=[h["dpc"] for h in hosp_cols if h.get("dpc")]) if hosp_cols else {}
    items = []
    for r in rows:
        v = hv.get(r["id"]) or {}
        vals = [f"{h['label']} {_hosp_fmt(v[h['col']], h['unit'])}{h['unit']}" for h in hosp_cols
                if v.get(h["col"]) is not None][:4]
        items.append({"id": r["id"], "name": r["name"], "type": r["ftype"],
                      "addr": f"{r['pref_name']}{r['address'] or ''}" if not (r["address"] or "").startswith(r["pref_name"])
                      else r["address"], "lat": r["lat"], "lng": r["lng"], "url": facility_url(r["id"]), "vals": vals})
    return JSONResponse({"total": total, "no_pos": no_pos, "max": MAP_MAX, "items": items},
                        headers={"X-Robots-Tag": "noindex"})


# CSVの医療機関の列。都道府県コードは2桁（01〜47、名簿の値のまま）。FAC_SQL は同じ並びのSELECT
FACILITY_COLS = ["都道府県コード", "都道府県", "医療機関番号", "医療機関名称", "施設種別", "住所", "市区町村", "二次医療圏"]
FAC_SQL = "f.pref_code, f.pref_name, f.code, f.name, f.ftype, f.address, f.city, f.area"
FILING_COLS =["受理届出名称", "受理記号", "受理番号", "算定開始年月日", "病棟種別", "病床区分",
               "病棟数", "病床数", "区分", "内訳その他", "区分（参考：病床機能報告）"]


def _csv_response(header: list[str], rows, filename: str, hosp_years: dict | None = None,
                  notes: list[str] | None = None) -> StreamingResponse:
    def gen():
        buf = io.StringIO()
        w = csv.writer(buf)
        buf.write("﻿")  # Excelで文字化けしないようBOM付きUTF-8
        w.writerow(header)
        for r in rows:
            w.writerow(r)
            if buf.tell() > 64_000:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()
        w.writerow([])
        for n in notes or []:
            w.writerow([n])
        if "区分（参考：病床機能報告）" in header:
            w.writerow(["区分（参考：病床機能報告）：厚生局が区分を公表していない届出について、"
                        "厚生労働省「病床機能報告」（7月1日時点の病棟の入院基本料）を加工して補ったもの。"
                        "届出の時点とは異なり、診療報酬改定等で変わっている場合があります"])
        if any(h.startswith("区分：") for h in header):
            w.writerow(["区分の列：○は厚生局が公表している区分。○（参考）は区分が公表されていない一部の届出"
                        "について、厚生労働省「病床機能報告」（7月1日時点の病棟の入院基本料）を加工して補ったもの。"
                        "区分が分からない届出は結果に含まれません"])
        if hosp_years:
            by, dy, gy = (hosp_years.get(f"hstats_{k}_year", "") for k in ("byosho", "dpc", "gairai"))
            w.writerow([f"病床・職員・設備・救急車の受入件数・救急の認定・告示と承認（病院の報告）：厚生労働省「病床機能報告」（{reiwa(int(by)) if by else ''}）、"
                        f"DPC：厚生労働省「{dpc_source(int(dy)) if dy else 'DPC退院患者調査'}」"
                        + (f"（病気・治療ごとの退院患者数は{dpc_period(int(dy)) if dy else ''}の退院患者の疾患別手術別集計と「診断群分類（DPC）電子点数表」。"
                           "入院だけで、退院ごとの延べ件数（同じ人の再入院も1件ずつ）。1回の入院は主な1つの手術の区分にだけ数える。"
                           "病気の手術ありは輸血だけの入院を除く。10件未満の区分は公表されないため含まない）"
                           if any("DPC退院患者数" in h for h in header) else "") + "、"
                        f"紹介率・逆紹介率：厚生労働省「外来機能報告」（{reiwa(int(gy)) if gy else ''}）を加工して作成。"
                        "病床機能報告に載っていない医療機関（多くの診療所）は空欄で、病床・設備・実績を条件にした場合は結果に含まれません"])
            if "病床稼働率（%）" in header:
                w.writerow(["病床稼働率：病床機能報告の定義どおり在棟延べ数÷（許可病床数×365）×100。"
                            "在棟延べ数は前年度1年間の実績、許可病床数は7月1日時点"])
            if any(h.startswith("病棟の") for h in header):
                w.writerow(["病棟の職員：病床機能報告の病棟票（7月1日時点）。その病棟で勤務時間の概ね8割以上働く職員で、"
                            "常勤の人数＋非常勤の常勤換算。100床あたり＝人数÷病棟の許可病床数×100（医療施設調査・病院報告の"
                            "「100床当たり常勤換算従事者数」と同じ計算）"])
        w.writerow(["出典：各地方厚生局「施設基準の届出受理状況」を加工して作成（MedilenZ）。"
                    f"各厚生局のページのURLと利用した日は {SITE_URL}/about#sources"])
        yield buf.getvalue()

    return StreamingResponse(
        gen(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/search.csv")
def search_csv(request: Request):
    """検索結果のCSV。
    - 届出項目を選んだ場合: 医療機関を1行ずつ、選んだ項目ごとに届け出ていれば「○」の列を付ける
    - 施設基準名称（k/kx）で探した場合: 該当する届出を1行ずつ（区分・受理番号なども出す）
    - それ以外: 医療機関を1行ずつ（全届出100万行を一度に出さないため）"""
    c = Cond.from_request(request)
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    where, params, kwhere, kparams = _search_sql(con, c)
    join, order = _order_sql(c, _hosp_cols(c))
    fac_sql = f"""SELECT f.id, {FAC_SQL}, f.n_kijun
                  FROM facilities f {join} WHERE {where} ORDER BY {order}"""
    if c.items or c.kubuns or c.ex_items or c.ex_kubuns or c.sh_items or c.sh_kubuns:
        cols, marks = _sel_columns(con, c, where, params)
        cols += _ex_columns(con, c)
        header = FACILITY_COLS + [col["label"] for col in cols]
        text = {"ok": "○", "ref": "○（参考）", "ref_changed": "○（参考・出し直しあり）",
                "ref_likely_changed": "○（参考・改定で変更の可能性大）"}
        rows = ([*r][:1 + len(FACILITY_COLS)] + [text.get(marks.get(r["id"], {}).get(col["key"], ""), "") for col in cols]
                for r in con.execute(fac_sql, params))
        name = "届出項目" + "・".join(col["head"] for col in cols[:3]) + ("ほか" if len(cols) > 3 else "")
    elif kwhere:
        header = FACILITY_COLS + FILING_COLS
        rows = con.execute(
            f"""SELECT f.id, {FAC_SQL},
                       kj.name, x.symbol, x.juri_no, COALESCE(NULLIF(x.start_date, ''), x.start_raw),
                       x.byoto, x.byosho_kubun, x.n_byoto, x.n_byosho, x.kubun, x.other, x.kubun_ref
                FROM facilities f JOIN filings x ON x.facility_id = f.id JOIN kijun kj ON kj.id = x.kijun_id {join}
                WHERE {where} AND {kwhere}
                ORDER BY {order}, kj.name""",
            params + kparams,
        )
        name = c.kx or c.k
    else:
        header = FACILITY_COLS + ["届出している施設基準の数"]
        rows = con.execute(fac_sql, params)
        name = c.q or "医療機関一覧"
    # ここまでの rows は、どの形も先頭が医療機関のID
    hcols = _hosp_cols(c)
    if hcols:
        # 病床・設備・実績の列（条件に使った値と「列を追加する」で選んだ値）を足す
        hv = _hosp_values(con, None, where, params, dpc6s=[h["dpc"] for h in hcols if h.get("dpc")])
        header = header + [f"{h['label']}（DPC退院患者数・件）" if h.get("dpc") else
                           f"{h['label']}（{h['unit']}）" if h["unit"] else h["label"] for h in hcols]
        rows = ([*r[1:]] + [_csv_num(hv.get(r[0]), h["col"]) for h in hcols] for r in rows)
    else:
        rows = (r[1:] for r in rows)
    ex = _ex_labels(con, c)
    sh = _item_labels(con, c.sh_items, c.sh_kubuns)
    fmt = lambda xs: "、".join(x["title"] if x["head"] == x["title"] else f"{x['head']}（{x['title']}）" for x in xs)
    notes = ([f"条件：次のどれも届け出ていない医療機関 … {fmt(ex)}"] if ex else []) + \
            ([f"列だけ表示した届出（絞り込みには使わず、届け出ていれば○） … {fmt(sh)}"] if sh else [])
    if ex and name == "医療機関一覧":
        name = "届出なし" + "・".join(x["head"] for x in ex[:3])
    return _csv_response(header, rows, f"施設基準届出_{name}.csv", hosp_years=_hosp_years(con) if hcols else None,
                         notes=notes)


def _csv_num(r, col):
    if r is None or r.get(col) is None:
        return ""
    v = r[col]
    if col.startswith("r_"):   # 救急の認定・承認などは病院票の書き方のまま
        return "有り" if v else "無し"
    return round(v, 1) if not float(v).is_integer() else int(v)


def _hosp_years(con) -> dict[str, str]:
    m = {r[0]: r[1] for r in con.execute("SELECT key, value FROM meta WHERE key LIKE 'hstats_%'")}
    return {k: v for k, v in m.items()}


# ── 医療機関ページ ───────────────────────────────────────────

# 「/facility/{fid}」より先に定義すること（後にすると「○○.csv」がfidとして通常ページ側に吸い込まれる）
@app.get("/facility/{fid}.csv")
def facility_csv(fid: str):
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    f = con.execute("SELECT name FROM facilities WHERE id = ?", (fid,)).fetchone()
    if not f:
        raise HTTPException(404)
    rows = con.execute(
        f"""SELECT {FAC_SQL},
                  kj.name, x.symbol, x.juri_no, COALESCE(NULLIF(x.start_date, ''), x.start_raw),
                  x.byoto, x.byosho_kubun, x.n_byoto, x.n_byosho, x.kubun, x.other, x.kubun_ref
           FROM filings x JOIN facilities f ON f.id = x.facility_id JOIN kijun kj ON kj.id = x.kijun_id
           WHERE x.facility_id = ? ORDER BY kj.name""",
        (fid,),
    )
    return _csv_response(FACILITY_COLS + FILING_COLS, rows, f"施設基準届出_{f[0]}.csv")


def _gone_facility(con, fid: str) -> sqlite3.Row | None:
    """今の名簿に無く、新規届出・取り下げの記録で「名簿から削除」になっている医療機関。"""
    if con.execute("SELECT 1 FROM facilities WHERE id = ?", (fid,)).fetchone():
        return None
    try:
        return con.execute(
            """SELECT fac_name, address, pref_code, pref_name, ftype, month FROM kdiff
               WHERE facility_id = ? AND kind = '取り下げ' ORDER BY month DESC LIMIT 1""", (fid,)).fetchone()
    except sqlite3.OperationalError:
        return None


def _plan_ctx(con, byosho_code) -> dict | None:
    """病床機能報告の病棟ごとの「翌年の予定」「休棟中」「稼動病床数が0床である理由」（病院の報告のまま）。
    今と予定が同じで休棟でもなく理由も書かれていない病棟は出さない。"""
    if not byosho_code:
        return None
    try:
        rows = con.execute(
            """SELECT * FROM byosho_plan WHERE code = ?
               AND (now LIKE '休棟%' OR now <> plan OR reason <> '' OR kaigo <> '') ORDER BY rowid""",
            (str(byosho_code).zfill(10),)).fetchall()
    except sqlite3.OperationalError:   # 古いDB（byosho_plan が無い）
        return None
    if not rows:
        return None
    idle = [r for r in rows if r["now"].startswith("休棟")]
    return {"rows": rows, "year": rows[0]["year"], "plan_year": rows[0]["plan_year"],
            "n_idle": len(idle), "idle_beds": sum(_num(r["beds"]) or 0 for r in idle),
            "n_change": sum(1 for r in rows if not r["now"].startswith("休棟") and r["now"] != r["plan"])}


def _unit(v, unit: str) -> str:
    """名簿の病棟数・病床数は、県によって「3棟」「151床」と単位つきだったり「3」「151」と数字だけだったりするので、
    数字を取り出して単位をそろえる（そのまま単位を足すと「151床床」になっていた）。数字でない値はそのまま。"""
    s = str(v or "").strip()
    m = re.fullmatch(r"(\d+)\s*(?:病棟|棟|床)?", s)
    return f"{int(m.group(1)):,}{unit}" if m else s


def _beds_text(x) -> str:
    """施設基準の届出一覧の「病棟・病床」の欄。病棟種別と病床区分が同じ（「一般」「一般」など）なら1回だけ書く。"""
    parts = [x["byoto"] or ""]
    if x["byosho_kubun"] and x["byosho_kubun"] != x["byoto"]:
        parts.append(x["byosho_kubun"])
    if x["n_byoto"]:
        parts.append(_unit(x["n_byoto"], "病棟"))
    if x["n_byosho"]:
        parts.append(_unit(x["n_byosho"], "床"))
    return " ".join(p for p in parts if p)


# ── 届け出ている入院料（入院基本料・特定入院料）───────────────────────────────
# 病院ページの概要の最初に出す今の名簿の値。概要の病床機能報告（前年の7月1日時点）の入院料は、改定の前の名前のことがあり
# （令和8年度改定で急性期病院Ａ/Ｂ一般入院料などができた）、それが最初に出ると「今」に見えてしまっていた（2026年12月、ユーザー指摘）。
# 名簿のうち基本診療料の、入院基本料（KUBUN_GROUP_ORDER）と特定入院料（「…入院料」「…管理料」。加算は除く）。
_NYUIN_PAREN = re.compile(r"（(?:令和[^（）]*|上記以外の場合)）$")
# 特定入院料は名簿の病床数の欄が空で、内訳に書かれていることが多い。その治療室・病室の病床数とはっきり分かる書き方だけ使う
# （「届出病床の状況一般病床数」は病棟全体の数、ただの「病床数」は病床数の欄と食い違う届出があるので使わない）
_NYUIN_BEDS = re.compile(r"(?:当該治療室の(?:概要)?病床数|小児入院医療管理病室病床数)[:：]\s*(\d+)\s*床")


def _count_of(v) -> int | None:
    m = re.fullmatch(r"(\d+)\s*(?:病棟|棟|床)?", str(v or "").strip())
    return int(m.group(1)) if m else None


def _nyuin_now(con, filings) -> list[dict]:
    """名簿の届出のうち入院料のもの（届出一覧と同じ並び）。入院基本料は区分を主に、特定入院料は届出名を出す。
    届出名の末尾の「（令和８年６月１日以降に新たに算定する場合…）」「（上記以外の場合）」は表では外す（正式名は title と届出一覧に）。"""
    kihon = set(KUBUN_GROUP_ORDER)
    rows, seen = [], set()
    for x in filings:
        name = x["kijun"]
        if x["section"] != "基本診療料" or "加算" in name or not (name in kihon or re.search(r"入院料|管理料", name)):
            continue
        beds = _count_of(x["n_byosho"])
        if beds is None and (m := _NYUIN_BEDS.search(x["other"] or "")):
            beds = int(m.group(1))
        key = (name, x["kubun"], x["kubun_ref"], x["n_byoto"], beds, x["start_date"])
        if key in seen:
            continue
        seen.add(key)
        rows.append({"kijun": name, "short": _NYUIN_PAREN.sub("", name), "kihon": name in kihon,
                     "kubun": x["kubun"] or "", "kubun_ref": "" if x["kubun"] else (x["kubun_ref"] or ""),
                     "wards": _count_of(x["n_byoto"]), "beds": beds,
                     "start": x["start_date"], "start_raw": x["start_raw"], "kijun_id": x["kijun_id"]})
    pages = {(r[0], r[1]) for r in con.execute(
        f"SELECT kijun_id, name FROM kubuns WHERE kijun_id IN ({','.join('?' * len(rows))})",
        [r["kijun_id"] for r in rows])} if rows else set()
    # 同じ名前が2行になる（令和８年６月１日以降の届出と「上記以外の場合」の両方がある）時だけ、末尾の括弧を小さく添えて見分ける。
    # 並びは届出一覧と同じ（略称一覧の順）なので、「上記」はすぐ上の行を指す
    shown = [r["short"] for r in rows if not (r["kubun"] or r["kubun_ref"])]
    for r in rows:
        r["kubun_page"] = (r["kijun_id"], r["kubun"]) in pages
        r["variant"] = r["kijun"][len(r["short"]):] if shown.count(r["short"]) > 1 else ""
    return rows


def _facility_data(con, fid: str) -> dict:
    """医療機関ページとPDFで使う中身。"""
    f = con.execute("SELECT * FROM facilities WHERE id = ?", (fid,)).fetchone()
    if not f:
        raise HTTPException(404)
    # 厚生局の名簿と同じ順（基本診療料→特掲診療料…、各区分の中は略称一覧の順）に並べる
    filings = [dict(x, beds_text=_beds_text(x)) for x in con.execute(
        """SELECT kj.name AS kijun, COALESCE(i.section, 'その他の届出') AS section, x.*
           FROM filings x JOIN kijun kj ON kj.id = x.kijun_id LEFT JOIN items i ON i.id = x.item_id
           WHERE x.facility_id = ? ORDER BY COALESCE(i.id, 1e9), x.start_date""",
        (fid,),
    )]
    b = _byosho_ctx(con, f["byosho_code"])
    if b:
        b["roles"] = _role_ctx(con, b["code"], b["year"], f["pref_code"])
    return {"f": f, "filings": filings,
            "pref": con.execute("SELECT * FROM prefs WHERE code = ?", (f["pref_code"],)).fetchone(),
            "byosho": b, "dpc": _dpc_ctx(con, fid),
            "gairai": _gairai_ctx(con, fid), "kd": _kdiff_rows(con, "facility_id = ?", (fid,)),
            "navi": navi_ctx(con, fid), "work_env": _work_env(filings), "plan": _plan_ctx(con, f["byosho_code"]),
            "nyuin": _nyuin_now(con, filings)}


def pdf_response(story_fn, title: str, filename: str) -> Response:
    """施設ページのPDF。ファイル名は日本語のままダウンロードされるよう RFC 5987 で渡す。"""
    from . import facility_pdf
    data = facility_pdf.render(story_fn(facility_pdf), title, SITE_URL)
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}",
        "X-Robots-Tag": "noindex", "Cache-Control": "public, max-age=3600"})


# 「/facility/{fid}」より先に定義すること
@app.get("/facility/{fid}.pdf")
def facility_pdf(fid: str):
    with db() as con:
        c = _facility_data(con, fid)
    url = SITE_URL + facility_url(fid)
    return pdf_response(lambda m: m.medical(c, url, jdate, cmod.month_label, MHLW_URLS),
                        c["f"]["name"], f"{c['f']['name']}.pdf")


@app.get("/facility/{fid}/brief.pdf")
def facility_brief_pdf(fid: str):
    """訪問用の1枚（A4・1ページ）。規模・入院料・病棟の変化・主な治療・最近の届出の動き・診療科。"""
    with db() as con:
        c = _facility_data(con, fid)
    from . import facility_pdf as fp
    url = SITE_URL + facility_url(fid)
    data = fp.brief_pdf(c, url, jdate, cmod.month_label, MHLW_URLS, c["f"]["name"], SITE_URL)
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(c['f']['name'] + '（1枚）.pdf')}",
        "X-Robots-Tag": "noindex", "Cache-Control": "public, max-age=3600"})


@app.get("/facility/{fid}", response_class=HTMLResponse)
def facility(request: Request, fid: str):
    with db() as con:
        gone = _gone_facility(con, fid)
        if gone:
            # 名簿から消えた医療機関（廃止・休止など）。Googleに覚えられたURLから来た人に事情を伝え、
            # 検索結果からは外してもらう（410）
            return render(request, "gone.html", g=gone, status_code=410)
        c = _facility_data(con, fid)
        near = _nearby(con, c["f"])
        similar = _similar(con, fid)
    return render(request, "facility.html", near=near, similar=similar, sim_bases=SIMILAR_BASES, **c)


# ── 診療科・診療時間（医療情報ネットのオープンデータ。build_navi.py → navi テーブル） ─────────
NAVI_DAYS = ["月", "火", "水", "木", "金", "土", "日", "祝"]
NAVI_MAX_GROUPS = 4   # 診療科ごとの時間表は、これより多い分を「ほかの診療科」で畳む


def navi_ctx(con, fid: str) -> dict | None:
    """医療機関ページに出す診療科・診療時間・休診日・ホームページ。医療情報ネットとつながっていなければ None。"""
    try:
        r = con.execute("SELECT * FROM navi WHERE facility_id = ?", (fid,)).fetchone()
    except sqlite3.OperationalError:   # 古いDB（navi テーブルが無い）
        return None
    if not r:
        return None
    groups = []
    for g in json.loads(r["sched"]) if r["sched"] else []:
        rows = [("営業" if r["kind"] == "薬局" else "診療", x) for x in g.get("r", [])] or [("受付", x) for x in g.get("u", [])]
        if rows:
            groups.append({"specs": g.get("s", []), "rows": rows})
    hol = any(x[1][7] for g in groups for x in g["rows"] if len(x[1]) > 7)
    days = NAVI_DAYS if hol else NAVI_DAYS[:7]
    for g in groups:
        g["rows"] = [(lab, x[:len(days)]) for lab, x in g["rows"]]
    fix = hours_fix.apply(fid, groups)      # 公式サイトで確かめた時間の変更（個別の訂正）
    closed = [d for d in (r["closed"] or "").split("・") if d]
    closed_label = "・".join(("祝日" if d == "祝" else d + "曜") for d in closed)
    as_of = meta_value(con, "navi_as_of")
    url = hours_fix.homepage(fid, r["url"] or "")
    return {"specs": [x for x in (r["specs"] or "").split("｜") if x], "groups": groups, "fix": fix,
            "days": days, "closed": closed_label, "other": r["other_holiday"] or "",
            "url": url, "as_of": as_of, "as_of_label": jdate(as_of) if as_of else "",
            "src_url": MHLW_URLS.get("医療情報ネット", ""),
            "url_label": re.sub(r"^https?://", "", url).rstrip("/")}


def meta_value(con, key: str) -> str:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else ""




def _nearby(con, f) -> dict:
    """医療機関ページの下に出す「同じ市区町村の医療機関」「同じ二次医療圏の病院」。
    見る人が近くの医療機関へ進めるようにし、検索エンジンが13万ページをたどれるようにする（内部リンク）。
    病院を先に、その中は許可病床数（病床機能報告）の多い順。"""
    cols = """f.id, f.name, f.ftype, f.n_kijun, h.beds FROM facilities f
              LEFT JOIN hstats h ON h.facility_id = f.id"""
    order = "ORDER BY (f.ftype = '病院') DESC, COALESCE(h.beds, 0) DESC, f.n_kijun DESC, f.id"
    city, area = f["city"], f["area"]
    out = {"city": city, "area": area if area and not area.startswith("（") else None,
           "city_rows": [], "city_n": 0, "area_rows": [], "area_n": 0}
    if city:
        args = (f["pref_code"], city, f["id"])
        out["city_rows"] = con.execute(
            f"SELECT {cols} WHERE f.pref_code = ? AND f.city = ? AND f.id <> ? {order} LIMIT 20", args).fetchall()
        out["city_n"] = con.execute(
            "SELECT COUNT(*) FROM facilities WHERE pref_code = ? AND city = ? AND id <> ?", args).fetchone()[0]
    if out["area"]:
        args = (f["pref_code"], area, city or "", f["id"])
        where = "WHERE f.pref_code = ? AND f.area = ? AND f.city <> ? AND f.id <> ? AND f.ftype = '病院'"
        out["area_rows"] = con.execute(f"SELECT {cols} {where} {order} LIMIT 15", args).fetchall()
        out["area_n"] = con.execute(
            "SELECT COUNT(*) FROM facilities f " + where, args).fetchone()[0]
    return out


# 医療機関ページの「働く環境に関係する届出」。人材紹介の担当者などが、病院の今の体制を求職者に
# 出典つきで説明できるように、職員の負担軽減・賃上げに関わる届出をまとめて出す。
# 評価はせず「この体制を届け出ている」という事実だけ。説明はMedilenZが厚労省の資料をもとにまとめたもの。
# (グループ, 届出名の正規表現, 表示名（Noneなら届出名のまま）, 説明)
WORK_ENV = [
    ("看護職員の負担を軽くする体制", [
        (r"^急性期看護補助体制加算$", None,
         "急性期の病棟で、看護業務を補助する職員（看護補助者）を基準以上配置し、看護職員の負担軽減に取り組む体制。"),
        (r"^看護補助加算$", None, "看護補助者を基準以上配置し、看護職員の負担軽減に取り組む体制（急性期以外の病棟など）。"),
        (r"^看護職員夜間配置加算$", None, "夜間に看護職員を基準より多く配置する体制。"),
    ]),
    ("医師の負担を軽くする体制", [
        (r"^医師事務作業補助体制加算[１２]$", "医師事務作業補助体制加算",
         "医師の事務作業（診断書などの文書作成の補助など）を担う職員を配置し、勤務医の負担軽減に取り組む体制。"),
        (r"^地域医療体制確保加算[１２]$", "地域医療体制確保加算",
         "救急医療などを担う病院で、医師の労働時間を短くするための計画を作り、取り組む体制。"),
        (r"^医科点数表第２章第(?:10部手術|９部処置)の通則の\d+に掲げる(?:手術|処置)の(?:休日|時間外|深夜)加算１$",
         "手術・処置の休日・時間外・深夜加算１",
         "交代勤務制やチーム制など、休日・夜間に手術や処置を行う医師の負担を軽くする体制をとる病院が届け出る。"),
        (r"^病棟薬剤業務実施加算[１２３]$", "病棟薬剤業務実施加算", "薬剤師が病棟で薬に関する業務を行い、医師・看護職員と業務を分担する体制。"),
    ]),
    ("職員の賃上げ", [
        (r"^看護職員処遇改善評価料\d+$", "看護職員処遇改善評価料",
         "地域で一定の救急医療を担う病院が、看護職員などの賃金を引き上げるための評価料。"),
        (r"^入院ベースアップ評価料\d+$", "入院ベースアップ評価料", "医療従事者の賃金の引き上げ（ベースアップ）のための評価料（入院）。"),
        (r"^外来・在宅ベースアップ評価料", "外来・在宅ベースアップ評価料", "医療従事者の賃金の引き上げ（ベースアップ）のための評価料（外来・在宅）。"),
    ]),
]
_WORK_ENV_RX = [(g, [(re.compile(rx), label, desc) for rx, label, desc in items]) for g, items in WORK_ENV]
# 急性期看護補助体制加算などの内訳（名簿の「その他」欄）から出す項目
_WORK_ENV_DETAIL = re.compile(r"(看護補助体制充実加算[１２]|夜間看護体制加算の有無:有|急性期看護補助体制加算の届出区分:([^；]+)|"
                              r"夜間急性期看護補助体制加算の届出区分:([^；]+))")


def _work_env(filings) -> list[dict]:
    """届出の一覧から「働く環境に関係する届出」をグループごとに。該当が無いグループは出さない。"""
    out = []
    for group, items in _WORK_ENV_RX:
        rows = []
        for rx, label, desc in items:
            hit = [x for x in filings if rx.search(x["kijun"])]
            if not hit:
                continue
            details = []
            for x in hit:
                for m in _WORK_ENV_DETAIL.finditer(x["other"] or ""):
                    t = m.group(1)
                    d = ("夜間看護体制加算あり" if t.startswith("夜間看護体制加算") else
                         f"看護補助者の配置 {m.group(2)}" if m.group(2) else
                         f"夜間の看護補助者の配置 {m.group(3)}" if m.group(3) else t)
                    if d not in details:
                        details.append(d)
                if x["kubun"] and x["kubun"] not in details:
                    details.append(x["kubun"])
            if label and re.search(r"[１２３]\]\$$", rx.pattern):   # 加算１・２などをまとめた名前は、どれを届け出ているか
                details = [n.replace(label, "") for n in sorted({x["kijun"] for x in hit})] + details
            rows.append({"name": label or hit[0]["kijun"], "kijun": hit[0]["kijun"], "desc": desc, "details": details,
                         "names": sorted({x["kijun"] for x in hit}) if label else []})
        if rows:
            out.append({"group": group, "rows": rows})
    return out


SIMILAR_BASES = [  # (basis, タブの名前, 何で比べたかの説明)
    ("kijun", "届出", "届け出ている施設基準の重なりが大きい順です。"),
    ("beds", "病棟の構成", "病棟の入院料の区分（急性期一般入院料１・地域包括ケア病棟入院料１など）ごとの許可病床数が近い順です。"),
    ("dpc", "診療実績", "疾患の分野（18分野）ごとの退院患者数が近い順です。"),
]


def _similar(con, fid: str) -> dict:
    """「似ている医療機関」（build_db._build_similar）。basis（届出・病床機能・診療実績）ごとに area / wide の一覧。"""
    out = {b: {"area": [], "wide": []} for b, _, _ in SIMILAR_BASES}
    try:
        rows = con.execute(
            """SELECT s.basis, s.scope, s.n_common, f.id, f.name, f.pref_name, f.city, f.area, f.ftype, f.n_kijun,
                      h.beds, h.b_hk, h.b_ak, h.b_kf, h.b_mk, h.dpc_total
               FROM similar s JOIN facilities f ON f.id = s.other_id LEFT JOIN hstats h ON h.facility_id = f.id
               WHERE s.facility_id = ? ORDER BY s.basis, s.scope, s.rk""", (fid,)).fetchall()
    except sqlite3.OperationalError:  # 古いDB（basis の列が無い）
        return out
    wards = _ward_kubun(con, [r["id"] for r in rows if r["basis"] == "beds"] + [fid])
    for r in rows:
        if r["basis"] in out:
            r = dict(r)
            r["kubun"] = wards.get(r["id"], [])
            out[r["basis"]][r["scope"]].append(r)
    out["self_kubun"] = wards.get(fid, [])
    return out


def _ward_kubun(con, ids: list[str]) -> dict[str, list[tuple[str, int]]]:
    """医療機関ごとの、病床機能報告（最新年度）の入院料の区分と許可病床数（病床数の多い順）。"""
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    out: dict[str, list] = {}
    for fid, k, n in con.execute(
            f"""SELECT f.id, w.入院基本料, SUM(w.許可病床数) FROM facilities f
                JOIN byosho_ward w ON w.code = substr('0000000000' || f.byosho_code, -10)
                WHERE f.id IN ({q}) AND w.year = (SELECT MAX(year) FROM byosho_ward v WHERE v.code = w.code)
                  AND COALESCE(w.入院基本料, '-') NOT IN ('-', '')
                GROUP BY f.id, w.入院基本料 ORDER BY f.id, 3 DESC""", ids):
        out.setdefault(fid, []).append((unicodedata.normalize("NFKC", k), int(n or 0)))
    return out


# ── 比較（2〜5の医療機関を並べる） ─────────────────────────────
COMPARE_MAX = 5
COMPARE_ROWS = [  # (hstats の列, 表示名, 単位)
    ("beds", "許可病床数", "床"), ("b_hk", "高度急性期", "床"), ("b_ak", "急性期", "床"), ("b_kf", "回復期", "床"),
    ("b_mk", "慢性期", "床"), ("occ", "病床稼働率", "%"), ("doc", "常勤医師数", "人"), ("nurse", "常勤看護師数", "人"),
    ("amb", "救急車の受入件数", "件"), ("dpc_total", "DPC退院患者数", "件"), ("dpc_surg", "DPC手術あり", "件"),
    ("referral", "紹介率", "%"),
]


def _compare_data(con, ids: list[str]) -> dict:
    ids = list(dict.fromkeys(i for i in ids if i))[:COMPARE_MAX]
    facs = []
    for i in ids:
        f = con.execute("SELECT * FROM facilities WHERE id = ?", (i,)).fetchone()
        if f:
            facs.append(f)
    if not facs:
        raise HTTPException(404)
    ids = [f["id"] for f in facs]
    marks = ",".join("?" * len(ids))
    hs = {r["facility_id"]: r for r in con.execute(f"SELECT * FROM hstats WHERE facility_id IN ({marks})", ids)}
    have: dict[int, set] = {}
    for fid, kid in con.execute(f"SELECT DISTINCT facility_id, kijun_id FROM filings WHERE facility_id IN ({marks})", ids):
        have.setdefault(kid, set()).add(fid)
    kids = list(have)
    kj = []
    if kids:
        kj = con.execute(
            f"""SELECT kj.id, kj.name, MIN(COALESCE(i.id, 1e9)) AS o, COALESCE(MIN(i.section), 'その他の届出') AS section,
                       MIN(i.symbol) AS symbol
                FROM kijun kj LEFT JOIN items i ON i.kijun_id = kj.id
                WHERE kj.id IN ({','.join('?' * len(kids))}) GROUP BY kj.id ORDER BY o, kj.name""", kids).fetchall()
    rows = [{"name": k["name"], "symbol": k["symbol"] or "", "section": k["section"],
             "has": [f["id"] in have[k["id"]] for f in facs]} for k in kj]
    for r in rows:
        r["diff"] = len(set(r["has"])) > 1
    stats = [{"label": lab, "unit": unit, "vals": [hs[f["id"]][col] if f["id"] in hs else None for f in facs]}
             for col, lab, unit in COMPARE_ROWS]
    stats = [s for s in stats if any(v is not None for v in s["vals"])]
    return {"facs": facs, "stats": stats, "rows": rows, "n_diff": sum(r["diff"] for r in rows),
            "n_common": sum(all(r["has"]) for r in rows)}


@app.get("/compare", response_class=HTMLResponse)
def compare(request: Request):
    ids = request.query_params.getlist("id")
    with db() as con:
        d = _compare_data(con, ids)
    q = urlencode([("id", f["id"]) for f in d["facs"]])
    return render(request, "compare.html", csv_url="/compare.csv?" + q, hosp_fmt=_hosp_fmt, **d)


@app.get("/compare.csv")
def compare_csv(request: Request):
    ids = request.query_params.getlist("id")
    with db() as con:
        d = _compare_data(con, ids)
        years = _hosp_years(con) if d["stats"] else None
    names = [f["name"] for f in d["facs"]]
    rows = [["都道府県コード"] + [f["pref_code"] for f in d["facs"]],
            ["都道府県"] + [f["pref_name"] for f in d["facs"]], ["所在地"] + [f["address"] or "" for f in d["facs"]],
            ["種類"] + [f["ftype"] for f in d["facs"]], ["届出の数"] + [f["n_kijun"] for f in d["facs"]]]
    rows += [[f"{s['label']}（{s['unit']}）"] + ["" if v is None else _hosp_fmt(v, s["unit"]) for v in s["vals"]] for s in d["stats"]]
    rows += [[f"届出：{r['name']}"] + ["○" if h else "" for h in r["has"]] for r in d["rows"]]
    return _csv_response(["項目"] + names, iter(rows), "医療機関の比較.csv", hosp_years=years)


# ── 病床機能報告（厚生労働省）。病院ページに出す ─────────────────────
BED_FUNCS = [("高度急性期", "#0B4F40"), ("急性期", "#12886D"), ("回復期", "#3FA587"), ("慢性期", "#79C2AA")]
EQUIPMENT = [  # (列, 表示名)。台数が1以上のものだけ出す
    ("CT台数", "CT"), ("MRI台数", "MRI"), ("血管連続撮影装置台数", "血管連続撮影装置"), ("SPECT台数", "SPECT"),
    ("PET台数", "PET"), ("PETCT台数", "PET-CT"), ("PETMRI台数", "PET-MRI"), ("マンモグラフィ台数", "マンモグラフィ"),
    ("IMRT台数", "IMRT（強度変調放射線治療）"), ("ガンマナイフ台数", "ガンマナイフ"), ("サイバーナイフ台数", "サイバーナイフ"),
    ("内視鏡手術支援機器台数", "内視鏡手術支援機器（ダビンチ等）"),
]
EQUIP_DETAIL = {"CT台数": [("CT_64列以上", "64列以上"), ("CT_16〜64列", "16〜64列"), ("CT_16列未満", "16列未満")],
                "MRI台数": [("MRI_3T以上", "3T以上"), ("MRI_1.5〜3T", "1.5〜3T"), ("MRI_1.5T未満", "1.5T未満")]}


# 様式2（手術）。(列, 表示名)
SURG_MAIN = [("手術総数", "手術の件数（総数）"), ("全身麻酔手術数", "うち全身麻酔"), ("ロボット支援手術数", "ロボット支援手術"),
             ("腹腔鏡下手術数", "腹腔鏡下手術"), ("胸腔鏡下手術数", "胸腔鏡下手術"), ("悪性腫瘍手術数", "悪性腫瘍手術"),
             ("人工心肺手術数", "人工心肺を用いた手術"), ("脳血管内手術数", "脳血管内手術")]
SURG_ORGANS = ["皮膚・皮下組織", "筋骨格系・四肢・体幹", "神経系・頭蓋", "眼", "耳鼻咽喉", "顔面・口腔・頸部", "胸部",
               "心・脈管", "腹部", "尿路系・副腎", "性器", "歯科"]
# 病棟から退院した患者の行き先（病床機能報告の病棟票の項目。施設は4種類の施設への入所の合計）
DISCHARGE = [("家庭退院数", "家庭へ退院"), ("他院転院数", "他の病院・診療所へ転院"),
             ("施設入所数", "介護施設・福祉施設などへ入所"), ("死亡退院数", "死亡退院など")]


def reiwa(year: int) -> str:
    return f"令和{year - 2018}年度"


def jperiod(year: int) -> str:
    """病床機能報告（報告年度 year）の実績の期間＝前年度の4月〜3月。"""
    return f"令和{year - 2019}年4月〜令和{year - 2018}年3月"


def _col(r, c):
    try:
        return r[c]
    except (IndexError, KeyError):
        return None


def _dec(v):
    """非常勤（常勤換算）など小数のある人数。"""
    try:
        return None if v is None else round(float(v), 1)
    except (TypeError, ValueError):
        return None


def _masked(v):
    """様式2・分娩件数の値。-1（年間10件以下で＊と公表）は "＊"、0・欠損は None。"""
    n = _num(v)
    if n is None or n == 0:
        return None
    return "＊" if n < 0 else n


def _surg_ctx(con, code: str, year: int) -> dict | None:
    try:
        # 2022・2023の行は、年度の表し方が違う（報告年度ではなく実績の年度のファイル）ので使わない
        rows = con.execute("SELECT * FROM byosho_surg WHERE code = ? AND year >= 2024 ORDER BY year", (code,)).fetchall()
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    r = next((x for x in rows if x["year"] == year), rows[-1])
    main = [{"label": lab, "n": _masked(_col(r, c))} for c, lab in SURG_MAIN]
    main = [x for x in main if x["n"] is not None]
    organs = []
    for o in SURG_ORGANS:
        a, g = _masked(_col(r, f"手術_{o}")), _masked(_col(r, f"全麻_{o}"))
        if a is not None or g is not None:
            organs.append({"label": o, "n": a, "ga": g})
    if not main and not organs:
        return None
    return {"year": r["year"], "label": reiwa(r["year"]), "period": jperiod(r["year"]), "main": main, "organs": organs,
            "total": _masked(_col(r, "手術総数")),
            "has_mask": any(x["n"] == "＊" for x in main) or any("＊" in (x["n"], x["ga"]) for x in organs)}


def _flow_ctx(con, code: str, year: int) -> dict | None:
    """病棟票の患者の出入りを病院単位で合計する（救急での入院・退院先・分娩件数）。"""
    try:
        r = con.execute("""SELECT SUM(救急入院患者数) AS emerg, SUM(家庭退院数) AS 家庭退院数, SUM(他院転院数) AS 他院転院数,
                                  SUM(施設入所数) AS 施設入所数, SUM(死亡退院数) AS 死亡退院数,
                                  SUM(CASE WHEN 分娩件数 > 0 THEN 分娩件数 ELSE 0 END) AS births,
                                  MAX(CASE WHEN 分娩件数 < 0 THEN 1 ELSE 0 END) AS births_masked
                           FROM byosho_ward WHERE code = ? AND year = ?""", (code, year)).fetchone()
    except sqlite3.OperationalError:   # 患者の出入りの列が無い古いDB
        return None
    if not r or r["emerg"] is None:
        return None
    dis = [{"label": lab, "n": _num(r[c]) or 0} for c, lab in DISCHARGE]
    tot = sum(x["n"] for x in dis)
    for x in dis:
        x["pct"] = round(x["n"] / tot * 100, 1) if tot else 0
    births = _num(r["births"]) or 0
    if not tot and not _num(r["emerg"]) and not births and not r["births_masked"]:
        return None
    return {"period": jperiod(year), "emerg": _num(r["emerg"]) or 0, "dis": dis, "dis_total": tot,
            "births": births, "births_masked": bool(r["births_masked"])}


def _num(v):
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None


def _occupancy(r) -> float | None:
    """病床稼働率（%）＝在棟延べ数 ÷（許可病床数 × 365）× 100。病床機能報告の定義どおりで、
    在棟延べ数は報告年度の前年度1年間の実績、許可病床数は7月1日時点（期間が違うことを注記する）。
    100%を超える値も補正しない（Streamlit版と同じ方針）。"""
    beds, days = _num(r["合計_許可病床数"]), _num(r["合計_在棟延べ数"])
    if not beds or not days:
        return None
    return round(days / (beds * 365) * 100, 1)


# ── 病棟ごとの詳細（病床機能報告の病棟票）─────────────────────────────
ND_GROUP_LABELS = {"nd1": "急性期一般入院基本料など", "nd2": "地域包括ケア病棟入院料など", "nd3": "総合入院体制加算"}
ND_ITEM_LABELS = ["A1点以上", "A2点以上", "A2点以上かつB3点以上", "A3点以上", "C1点以上",
                  "A2点以上かつB3点以上／A3点以上／C1点以上のいずれか"]
WARD_STAFF = [("ns", "看護師"), ("jn", "准看護師"), ("ah", "看護補助者"), ("mw", "助産師"),
              ("pt", "理学療法士"), ("ot", "作業療法士"), ("st", "言語聴覚士"), ("ph", "薬剤師"),
              ("ce", "臨床工学技士"), ("rd", "管理栄養士")]
HOME_PLAN = [("dis_nohome", "在宅医療を必要としない（死亡退院を含む）"), ("dis_self", "自院が在宅医療を提供する予定"),
             ("dis_other", "他の施設が在宅医療を提供する予定"), ("dis_unknown", "在宅医療の予定が不明")]


def _rehab_staff_req(fee: str) -> str | None:
    """病棟に置くリハビリ職の主な基準（kijun_req.py に書いた告示・通知の内容。令和8年度改定後）。"""
    m = re.match(r"回復期リハビリテーション病棟入院料(\d)", fee or "")
    if m:
        return "専従の常勤の理学療法士3・作業療法士2・言語聴覚士1以上" if m.group(1) in "12" else "専従の常勤の理学療法士2・作業療法士1以上"
    if (fee or "").startswith("地域包括ケア"):
        return "専従の常勤の理学療法士・作業療法士・言語聴覚士のいずれか1以上"
    return None


def zlabel(v) -> str | None:
    """病棟の職員の偏差値の表示。極端な値は「80以上」「20以下」で止める（計算方法は /method#ward-score）。"""
    if v is None:
        return None
    x = int(round(float(v)))
    return "80以上" if x >= 80 else "20以下" if x <= 20 else str(x)


def _per100(n, beds):
    """許可病床100床あたりの人数（医療施設調査・病院報告の「100床当たり常勤換算従事者数」と同じ計算）。"""
    return round(n * 100 / beds, 1) if beds and n is not None else None


def _ward_detail_ctx(con, code: str, year: int) -> dict | None:
    try:
        rows = con.execute("SELECT * FROM byosho_wdetail WHERE code = ? AND year = ?", (code, year)).fetchall()
    except sqlite3.OperationalError:   # 病棟票の詳細を入れていない古いDB
        return None
    if not rows:
        return None
    order = {"高度急性期": 0, "急性期": 1, "回復期": 2, "慢性期": 3}

    def fte(r, k):
        f, p = r[f"{k}_f"], r[f"{k}_p"]
        return None if f is None and p is None else round((f or 0) + (p or 0), 1)

    try:
        cmp_n = {r["fee"]: r["n"] for r in con.execute(
            "SELECT fee, MAX(n) AS n FROM ward_stats WHERE fee IN (SELECT fee FROM byosho_wdetail WHERE code = ?) GROUP BY fee", (code,))}
    except sqlite3.OperationalError:   # 偏差値を入れていない古いDB
        cmp_n = {}
    wards, nd, rh = [], [], []
    tot = {k: 0.0 for k, _ in WARD_STAFF}
    beds_all = 0
    for r in sorted(rows, key=lambda r: (order.get(r["func"], 4), -(r["beds"] or 0))):
        beds = int(r["beds"] or 0)
        beds_all += beds
        st = {k: fte(r, k) for k, _ in WARD_STAFF}
        for k in tot:
            tot[k] += st[k] or 0
        dept = r["dept"] or ""
        if dept == "複数の診療科で活用":
            top = [r[f"dept{i}"] for i in (1, 2, 3) if r[f"dept{i}"]]
            dept = ("・".join(top) + "（複数の診療科）") if top else "複数の診療科"
        days = r["days"]
        w = {
            "ward": r["ward"] or "病棟", "func": r["func"], "fee": r["fee"], "beds": beds, "dept": dept,
            "built": r["built"], "structure": r["structure"], "staff": st,
            "ns100": _per100(st["ns"], beds), "per": {k: _per100(st[k], beds) for k, _ in WARD_STAFF},
            "daily": round(days / 365, 1) if days else None,
            "z": {k: zlabel(_col(r, f"z_{k}")) for k, _ in WARD_STAFF},
            "n_cmp": cmp_n.get(r["fee"]) if any(_col(r, f"z_{k}") is not None for k, _ in WARD_STAFF) else None,
        }
        wards.append(w)
        for g, glab in ND_GROUP_LABELS.items():
            vals = [r[f"{g}_{i}"] for i in range(1, 7)]
            if any((v or 0) > 0 for v in vals):
                nd.append({"ward": w["ward"], "fee": w["fee"], "group": glab, "method": r["nd_method"], "vals": vals})
        if r["rh_index"] is not None or (r["rh_units"] or 0) > 0 or (r["fee"] or "").startswith("回復期リハビリテーション"):
            rh.append({"ward": w["ward"], "fee": w["fee"], "beds": beds,
                       "pt": r["pt_f"], "ot": r["ot_f"], "st": r["st_f"],
                       "pt_p": r["pt_p"], "ot_p": r["ot_p"], "st_p": r["st_p"],
                       "req": _rehab_staff_req(r["fee"]), "rate": r["rh_rate"], "units": r["rh_units"],
                       "dis": r["rh_dis"], "severe": r["rh_severe"], "improved": r["rh_improved"],
                       "index": r["rh_index"], "index_n": r["rh_index_n"], "index_month": r["rh_index_month"],
                       "kaifuku": (r["fee"] or "").startswith("回復期リハビリテーション")})
    home = [{"label": lab, "n": int(sum(r[c] or 0 for r in rows))} for c, lab in HOME_PLAN]
    home_tot = sum(x["n"] for x in home)
    for x in home:
        x["pct"] = round(x["n"] / home_tot * 100, 1) if home_tot else 0
    totals = [{"label": lab, "n": round(tot[k], 1), "per100": _per100(tot[k], beds_all)}
              for k, lab in WARD_STAFF if tot[k]]
    # 病棟ごとの表の職種の列：この病院のどこかの病棟にいる職種だけ（職種はまとめない）
    cols = [(k, lab) for k, lab in WARD_STAFF if tot[k]]
    # 看護必要度は、この病院のどの病棟にも値が無い項目（例：令和6年度改定でB得点を使わなくなった基準）の列を出さない
    nd_cols = [i for i in range(6) if any((x["vals"][i] or 0) > 0 for x in nd)]
    for x in nd:
        x["vals"] = [x["vals"][i] for i in nd_cols]
    return {"year": year, "period": jperiod(year), "wards": wards, "totals": totals, "beds": beds_all, "cols": cols,
            "nd": nd, "nd_items": [ND_ITEM_LABELS[i] for i in nd_cols], "rh": rh,
            "home": home if home_tot else None, "home_total": home_tot}


def _ward_mix(wards) -> list[dict]:
    """病棟の構成：入院料ごとの病棟数と許可病床数（病床の多い順）。「似ている医療機関」の「病棟の構成」と同じ切り口。"""
    mix: dict[str, dict] = {}
    for w in wards:
        fee = w["fee"] if w["fee"] and w["fee"] not in ("-", "－") else "入院料の記載なし"
        m = mix.setdefault(fee, {"fee": fee, "n": 0, "beds": 0})
        m["n"] += 1
        m["beds"] += _num(w["beds"]) or 0
    return sorted(mix.values(), key=lambda m: (-m["beds"], m["fee"]))


def _fee_name(fee) -> str:
    """病床機能報告の入院料の名前を表示用にそろえる（半角カナ→全角、空欄・「-」は記載なし）。"""
    if not fee or fee in ("-", "－"):
        return "入院料の記載なし"
    return unicodedata.normalize("NFKC", fee)


def _ward_mix_trend(con, code: str) -> dict | None:
    """病棟の構成の年度ごとの変化：入院料ごとの許可病床数を報告年度ごとに並べる（病床機能報告の値のまま。休棟中の病棟は含まない）。"""
    rows = con.execute(
        """SELECT year, 入院基本料 AS fee, COUNT(*) AS n, SUM(許可病床数) AS beds FROM byosho_ward
           WHERE code = ? GROUP BY year, 入院基本料""", (code,)).fetchall()
    years = sorted({r["year"] for r in rows})
    if len(years) < 2:
        return None
    cell: dict[str, dict[int, dict]] = {}
    for r in rows:
        c = cell.setdefault(_fee_name(r["fee"]), {}).setdefault(r["year"], {"n": 0, "beds": 0})
        c["n"] += r["n"]
        c["beds"] += _num(r["beds"]) or 0
    # 病棟の半分以上（病床数で）の入院料が空欄の年は、入院料ごとの比較に使わない（その年は「記載なし」と出す）
    tot = {y: sum((cell[f].get(y) or {}).get("beds", 0) for f in cell) for y in years}
    nashi = cell.get("入院料の記載なし", {})
    missing = [y for y in years if tot[y] and (nashi.get(y) or {}).get("beds", 0) * 2 >= tot[y]]
    valid = [y for y in years if y not in missing]
    if len(valid) < 2:
        return None
    first, last = valid[0], valid[-1]
    out = []
    for fee, by in cell.items():
        cells, prev, seen = [], None, False
        for y in years:
            c = by.get(y)
            cur = c["beds"] if c else None
            if y in missing:
                cells.append({"beds": cur, "n": c["n"] if c else 0, "changed": False, "missing": True})
                continue
            cells.append({"beds": cur, "n": c["n"] if c else 0, "changed": seen and cur != prev})
            prev, seen = cur, True
        b0, b1 = (by.get(first) or {}).get("beds", 0), (by.get(last) or {}).get("beds", 0)
        status = ("other" if first not in by and last not in by else "new" if first not in by
                  else "gone" if last not in by else "same" if b0 == b1 else "chg")
        out.append({"fee": fee, "cells": cells, "diff": b1 - b0, "status": status,
                    "changed": any(c["changed"] for c in cells)})
    out.sort(key=lambda x: (x["status"] == "gone", -((cell[x["fee"]].get(last) or {}).get("beds") or 0),
                            -((cell[x["fee"]].get(first) or {}).get("beds") or 0), x["fee"]))
    totals = [tot[y] for y in years]
    return {"years": years, "rows": out, "totals": totals, "changed": any(r["changed"] for r in out),
            "missing": missing, "first": first, "last": last, "diff": tot[last] - tot[first]}


def _byosho_ctx(con, code: str | None) -> dict | None:
    if not code:
        return None
    code = str(code).zfill(10)
    rows = con.execute("SELECT * FROM byosho_hosp WHERE code = ? ORDER BY year", (code,)).fetchall()
    if not rows:
        return None
    r = rows[-1]
    total = _num(r["合計_許可病床数"]) or 0
    funcs = [{"name": n, "color": c, "beds": _num(r[f"{n}_許可病床数"]) or 0} for n, c in BED_FUNCS]
    for x in funcs:
        x["pct"] = round(x["beds"] / total * 100, 1) if total else 0
    equipment = []
    for col, label in EQUIPMENT:
        n = _num(r[col])
        if n:
            detail = [f"{lab} {_num(r[c])}台" for c, lab in EQUIP_DETAIL.get(col, []) if _num(r[c])]
            equipment.append({"label": label, "n": n, "detail": "・".join(detail)})
    wards_raw = con.execute(
        """SELECT 機能区分 AS func, 入院基本料 AS fee, 許可病床数 AS beds FROM byosho_ward
           WHERE code = ? AND year = ? ORDER BY
             CASE 機能区分 WHEN '高度急性期' THEN 0 WHEN '急性期' THEN 1 WHEN '回復期' THEN 2 WHEN '慢性期' THEN 3 ELSE 4 END,
             許可病床数 DESC""",
        (code, r["year"]),
    ).fetchall()
    # 病床機能報告は病院の自己申告で、半角カナ（ﾊｲｹｱﾕﾆｯﾄ）などが混じるので表示用にそろえる
    wards = [{"func": w["func"], "fee": unicodedata.normalize("NFKC", w["fee"]) if w["fee"] else w["fee"], "beds": w["beds"]}
             for w in wards_raw]
    surg = _surg_ctx(con, code, r["year"])
    trend = [{
        "year": x["year"], "label": reiwa(x["year"]),
        "beds": [_num(x[f"{n}_許可病床数"]) or 0 for n, _ in BED_FUNCS], "total": _num(x["合計_許可病床数"]) or 0,
        "occ": _occupancy(x), "doctors": _num(x["常勤医師数"]), "nurses": _num(x["常勤看護師数"]),
        "ambulance": _num(x["救急搬送件数"]),
    } for x in rows]
    return {
        "code": code, "year": r["year"], "label": reiwa(r["year"]), "period": jperiod(r["year"]), "name": r["name"], "total": total,
        "funcs": funcs, "occ": _occupancy(r), "doctors": _num(r["常勤医師数"]), "nurses": _num(r["常勤看護師数"]),
        "ambulance": _num(r["救急搬送件数"]), "equipment": equipment, "wards": wards, "mix": _ward_mix(wards), "trend": trend,
        "mix_trend": _ward_mix_trend(con, code),
        "years": f"{reiwa(rows[0]['year'])}〜{reiwa(r['year'])}" if len(rows) > 1 else reiwa(r["year"]),
        "staff": [(lab, _num(_col(r, c))) for c, lab in [
            ("常勤薬剤師数", "薬剤師"), ("常勤理学療法士数", "理学療法士"), ("常勤作業療法士数", "作業療法士"),
            ("常勤言語聴覚士数", "言語聴覚士"), ("常勤診療放射線技師数", "診療放射線技師"),
            ("常勤臨床検査技師数", "臨床検査技師")] if _num(_col(r, c))],
        "doctors_p": _dec(_col(r, "非常勤医師数")), "nurses_p": _dec(_col(r, "非常勤看護師数")),
        "surg": surg, "flow": _flow_ctx(con, code, r["year"]), "wd": _ward_detail_ctx(con, code, r["year"]),
    }


def _role_ctx(con, code: str, year: int, pref_code: str) -> dict | None:
    """救急の認定・告示と、特定機能病院・地域医療支援病院の承認（病床機能報告の病院票。病院の報告のまま）。
    当てはまるものごとに、同じ都道府県で同じく当てはまる病院の数（検索結果へのリンクに添える）。"""
    try:
        r = con.execute("SELECT * FROM byosho_role WHERE code = ? AND year = ?", (code, year)).fetchone()
    except sqlite3.OperationalError:   # 病院票を入れていない古いDB
        return None
    if not r:
        return None
    by = con.execute("SELECT value FROM meta WHERE key = 'hstats_byosho_year'").fetchone()
    same_year = by and str(by[0]) == str(year)   # 件数は hstats（最新年度）で数えるので、年度が同じ時だけ
    out = {"emerg": [], "approve": []}
    for k, col, name in H_ROLE:
        if not r[k]:
            continue
        n = None
        if same_year:
            n = con.execute(f"""SELECT COUNT(*) FROM hstats h JOIN facilities f ON f.id = h.facility_id
                                WHERE f.pref_code = ? AND h.{col} = 1""", (pref_code,)).fetchone()[0]
        x = {"key": k, "name": name, "n": n, "href": "/search?" + urlencode([("pref", pref_code), ("role", k)])}
        out["emerg" if k in ("sanji", "niji", "kokuji") else "approve"].append(x)
    return out


# ── 外来機能報告（厚生労働省）。病院・診療所のページに出す ─────────────
def _gairai_ctx(con, facility_id: str) -> dict | None:
    try:
        rows = con.execute("SELECT * FROM gairai WHERE facility_id = ? ORDER BY year", (facility_id,)).fetchall()
    except sqlite3.OperationalError:  # 外来機能報告を入れていない古いDB
        return None
    if not rows:
        return None

    def rec(x):
        # 初診患者数が0の年は報告されていないもの（令和4年度は全件0）として、紹介率などを出さない
        has = bool(_num(x["n_first"]))
        return {
            "year": x["year"], "label": reiwa(x["year"]),
            "n_first": _num(x["n_first"]) if has else None, "n_referred": _num(x["n_referred"]) if has else None,
            "n_back": _num(x["n_back"]) if has else None,
            "referral_rate": x["referral_rate"] if has else None, "back_rate": x["back_rate"] if has else None,
            "focus_first": x["focus_first"], "focus_re": x["focus_re"],
        }
    recs = [rec(x) for x in rows]
    shown = [r for r in recs if r["n_first"] is not None or r["focus_first"] is not None]
    if not shown:
        return None
    last = shown[-1]
    focus_ok = (last["focus_first"] is not None and last["focus_re"] is not None
                and last["focus_first"] >= 40 and last["focus_re"] >= 25)
    return {
        **last, "owner": rows[-1]["owner"], "kind": rows[-1]["kind"], "trend": shown, "focus_ok": focus_ok,
        "years": f"{shown[0]['label']}〜{last['label']}" if len(shown) > 1 else last["label"],
    }


# ── DPC（厚生労働省のDPC退院患者調査）。病院ページに出す ───────────────
DPC_ITEMS = [("件数_手術有", "手術あり"), ("件数_全身麻酔", "全身麻酔"), ("件数_化学療法有", "化学療法あり"),
             ("件数_放射線療法有", "放射線療法あり"), ("件数_救急車搬送有", "救急車による搬送")]


def dpc_source(year: int) -> str:
    """調査名は令和6年度から「DPCの評価・検証等に係る調査」に変わった（公表資料の名称どおりに書く）。"""
    name = "DPCの評価・検証等に係る調査" if year >= 2024 else "DPC導入の影響評価に係る調査"
    return f"{reiwa(year)}{name}「退院患者調査」"


def dpc_period(year: int) -> str:
    """DPCの退院患者調査の集計期間。令和6年度は診療報酬改定が6月施行になったため6月〜翌5月
    （令和6年度「集計条件について」：「1年度は6月から翌5月のことをいう」）。令和5年度までは4月〜翌3月。"""
    if year >= 2024:
        return f"{year}年6月〜{year + 1}年5月"
    return f"{year}年4月〜{year + 1}年3月"


def dpc_period_short(year: int) -> str:
    """表の見出しに添える短い期間（「24年6月〜25年5月」）。年度で期間の始まりが違うので、前の年度と並べる時に出す"""
    s, e = (6, 5) if year >= 2024 else (4, 3)
    return f"{year % 100}年{s}月〜{(year + 1) % 100}年{e}月"


templates.env.globals.update(dpc_item=lambda k: dpc_meta().get("items", {}).get(k), mhlw_urls=MHLW_URLS, reiwa=reiwa, dpc_source=dpc_source, dpc_period=dpc_period, dpc_period_short=dpc_period_short, dpc_names=dpc_names, fmt_num=_fmt_num, h_funcs=H_FUNCS, h_equip=H_EQUIP, h_nums=H_NUMS, h_role=H_ROLE)


def _dpc_kind(t: str | None) -> str:
    t = t or ""
    if "DPC参加" in t:
        return "DPC対象病院"
    if "準備" in t:
        return "DPC準備病院"
    if "出来高" in t:
        return "出来高算定病院（DPCのデータ提出のみ）"
    return t


def _branch_label(ops: list[str], branch: str) -> str:
    """手術の区分の名前。電子点数表のその区分に入る手術の名前（細目の前まで）を2つまで並べる。"""
    if branch == "99":
        return "手術なし"
    if branch == "97":
        return "そのほかの手術"
    base = list(dict.fromkeys(o.split(" ")[0] for o in ops if o))
    return "・".join(base[:2]) + ("など" if len(base) > 2 else "") if base else f"手術の区分{branch}"


def _dpc_dis_ctx(con, fid: str, year: int) -> dict | None:
    """DPCの疾患別手術別集計：その医療機関の病気（診断群分類の上6桁）ごとの退院患者数と、主な手術の区分。"""
    if not cmod.has_table(con, "dpc_dis"):
        return None
    has_nt = "n_nt" in {c[1] for c in con.execute("PRAGMA table_info(dpc_dis)")}
    rows = con.execute(f"SELECT dpc6, branch, n, {'n_nt' if has_nt else 'n AS n_nt'} FROM dpc_dis "
                       "WHERE facility_id = ? AND year = ?", (fid, year)).fetchall()
    if not rows:
        return None
    names = {r["dpc6"]: r for r in con.execute(
        f"SELECT dpc6, name, cancer FROM dpc_disname WHERE dpc6 IN ({','.join('?' * len({x['dpc6'] for x in rows}))})",
        list({x["dpc6"] for x in rows}))}
    ops = {}
    # 加算や一緒に行う手術（2つ目以降の組）は区分の名前に使わない
    pos = " AND pos = 1" if "pos" in {c[1] for c in con.execute("PRAGMA table_info(dpc_tree)")} else ""
    for t in con.execute(f"""SELECT dpc6, branch, op FROM dpc_tree WHERE year = ? AND dpc6 IN ({','.join('?' * len(names))}){pos}
                             ORDER BY rowid""", [year] + list(names)):
        ops.setdefault((t["dpc6"], t["branch"]), []).append(t["op"])
    # 名前を付けた治療（「治療ごと」の表と同じ名前）がある区分はその名前にする。電子点数表の1つ目の手術の名前だけだと、
    # 胆管結石のERCPの区分が「限局性腹腔膿瘍手術…」になるなど、区分の中身と合わないことがあるため。
    # 治療の区分は最新の電子点数表のものなので、最新の年度の表にだけ使う
    txl = {}
    if cmod.has_table(con, "dpc_item") and year == con.execute("SELECT MAX(year) FROM dpc_tree").fetchone()[0]:
        for t in con.execute("SELECT short, branches FROM dpc_item WHERE kind = 'tx' AND name = short"):
            for part in (t["branches"] or "").split():
                d, _, bs = part.partition("-")
                for b in bs.split("+"):
                    txl[(d, b)] = t["short"]
    by = {}
    for x in rows:
        by.setdefault(x["dpc6"], []).append((x["branch"], x["n"], x["n_nt"]))
    out = []
    for d6, brs in by.items():
        nm = names.get(d6)
        tot = sum(n for _, n, _nt in brs)
        # 主な手術の区分：区分97（定義テーブルにない手術）は輸血だけの入院を除いた件数（「－」なら出さない）
        surg = [(b, nt) for b, _n, nt in brs if b != "99" and nt]
        surg.sort(key=lambda t: -t[1])
        out.append({"dpc6": d6, "name": nm["name"] if nm else d6, "cancer": int(nm["cancer"] or 0) if nm else 0,
                    "total": tot,
                    "surg": [{"label": txl.get((d6, b)) or _branch_label(ops.get((d6, b), []), b), "n": n}
                             for b, n in surg[:3]]})
    out.sort(key=lambda x: -x["total"])
    # 前の年度の同じ病気の退院患者数。電子点数表の改定で名前（＝含む範囲）が変わった病気は比べない
    years = [r[0] for r in con.execute(
        "SELECT DISTINCT year FROM dpc_dis WHERE facility_id = ? AND year < ? ORDER BY year", (fid, year))]
    if years:
        past = {}
        for x in con.execute(f"""SELECT year, dpc6, SUM(n) AS n FROM dpc_dis WHERE facility_id = ? AND year IN
                                 ({','.join('?' * len(years))}) GROUP BY year, dpc6""", [fid] + years):
            past[(x["year"], x["dpc6"])] = x["n"]
        same = _dpc_same_name(con, years)
        for x in out:
            x["past"] = [past.get((yy, x["dpc6"])) if x["dpc6"] in same.get(yy, ()) else None for yy in years]
    return {"rows": out, "tx": _dpc_tx_ctx(con, fid, year),
            "n_cancer": sum(x["total"] for x in out if x["cancer"] == 1),
            "n_tumor": sum(x["total"] for x in out if x["cancer"] == 2),
            "years": [reiwa(yy) for yy in years], "year_periods": [dpc_period_short(yy) for yy in years],
            "label": reiwa(year), "period": dpc_period_short(year)}


def _dpc_tx_ctx(con, fid: str, year: int) -> dict | None:
    """その病院の治療ごとの退院患者数（電子点数表で分けられる治療と、まとめた治療）の多い順。
    県内の順位（同じ都道府県で、この病院より人数の多い病院の数＋1）と、その治療で探した検索結果へのリンクを付ける。"""
    if not cmod.has_table(con, "dpc_key_fac"):
        return None
    pref = con.execute("SELECT pref_code FROM facilities WHERE id = ?", (fid,)).fetchone()
    pref = pref[0] if pref else None
    rows = con.execute("""SELECT i.key, i.kind, i.short, i.sub, i.ops, k.n,
                            (SELECT COUNT(*) FROM dpc_key_fac k2 JOIN facilities f2 ON f2.id = k2.facility_id
                              WHERE k2.key = k.key AND f2.pref_code = ? AND k2.n > k.n) + 1 AS rank,
                            (SELECT COUNT(*) FROM dpc_key_fac k3 JOIN facilities f3 ON f3.id = k3.facility_id
                              WHERE k3.key = k.key AND f3.pref_code = ?) AS n_pref
                          FROM dpc_key_fac k JOIN dpc_item i ON i.key = k.key
                          WHERE k.facility_id = ? AND i.kind IN ('tx', 'grp') AND i.key NOT IN ('cancer', 'tumor')
                          ORDER BY k.n DESC, i.short""", (pref, pref, fid)).fetchall()
    if not rows:
        return None
    years = [r[0] for r in con.execute(
        "SELECT DISTINCT year FROM dpc_key_y WHERE facility_id = ? AND year < ? ORDER BY year", (fid, year))] \
        if cmod.has_table(con, "dpc_key_y") else []
    past = {}
    if years:
        for x in con.execute(f"SELECT year, key, n FROM dpc_key_y WHERE facility_id = ? AND year IN ({','.join('?' * len(years))})",
                             [fid] + years):
            past[(x["year"], x["key"])] = x["n"]
        # まとめた治療（PCI）は年度ごとの集計（dpc_topic_y）から。その年度の電子点数表で分けられない年は空
        if cmod.has_table(con, "dpc_topic_y"):
            for x in con.execute("SELECT year, x_pci FROM dpc_topic_y WHERE facility_id = ?", (fid,)):
                if x["x_pci"]:
                    past[(x["year"], "pci")] = int(x["x_pci"])
    out = []
    for r in rows:
        out.append({"key": r["key"], "kind": r["kind"], "name": r["short"], "sub": r["sub"],
                    "ops": (r["ops"] or "").split("\t")[:6] if r["kind"] == "tx" else [], "n": r["n"],
                    "rank": r["rank"], "n_pref": r["n_pref"],
                    "past": [past.get((yy, r["key"])) for yy in years],
                    "href": "/search?" + urlencode([("pref", pref), ("ftype", "病院"), ("dx", r["key"])])})
    return {"rows": out, "years": [reiwa(yy) for yy in years], "year_periods": [dpc_period_short(yy) for yy in years],
            "label": reiwa(year), "period": dpc_period_short(year)}


def _dpc_same_name(con, years: list[int]) -> dict[int, set[str]]:
    """前の年度で、最新年度と病気の名前が同じ診断群分類（上6桁）。"""
    if not cmod.has_table(con, "dpc_dname_y"):
        return {}
    out = {}
    for r in con.execute(f"""SELECT a.year, a.dpc6 FROM dpc_dname_y a JOIN dpc_disname b ON a.dpc6 = b.dpc6 AND a.name = b.name
                            WHERE a.year IN ({','.join('?' * len(years))})""", years):
        out.setdefault(r["year"], set()).add(r["dpc6"])
    return out


def _dpc_ctx(con, fid: str | None) -> dict | None:
    if not fid:
        return None
    try:
        rows = con.execute("SELECT * FROM dpc_hosp WHERE facility_id = ? ORDER BY year", (fid,)).fetchall()
    except sqlite3.OperationalError:  # DPCを入れていない古いDB
        return None
    rows = [r for r in rows if _num(r["件数_総数"])]
    if not rows:
        return None
    r = rows[-1]
    total = _num(r["件数_総数"])
    items = []
    for col, label in DPC_ITEMS:
        n = _num(r[col])
        items.append({"label": label, "n": n, "pct": round(n / total * 100, 1) if n is not None and total else None})
    mdc = []
    for m in con.execute("SELECT mdc, n_surg, n_nosurg FROM dpc_mdc WHERE facility_id = ? AND year = ?", (fid, r["year"])):
        s, ns = _num(m["n_surg"]), _num(m["n_nosurg"])
        known = (s or 0) + (ns or 0)
        mdc.append({"code": m["mdc"], "label": MDC_LABELS.get(m["mdc"], m["mdc"]), "surg": s, "nosurg": ns,
                    "known": known, "partial": s is None or ns is None})
    mdc.sort(key=lambda x: -x["known"])
    top = max((x["known"] for x in mdc), default=0)
    for x in mdc:
        x["w"] = round(x["known"] / top * 100, 1) if top else 0
        x["pct"] = round(x["known"] / total * 100, 1) if total else None
    trend = [{"label": reiwa(x["year"]), "total": _num(x["件数_総数"]),
              **{col: _num(x[col]) for col, _ in DPC_ITEMS}} for x in rows]
    return {
        "dis": _dpc_dis_ctx(con, fid, r["year"]),
        "year": r["year"], "label": reiwa(r["year"]), "period": dpc_period(r["year"]),
        "name": r["dpc_name"], "kind": _dpc_kind(r["dpc_type"]),
        "beds": _num(r["dpc_beds"]), "total": total, "procs": items, "mdc": mdc, "trend": trend,
        "sources": "、".join(dpc_source(x["year"]) for x in rows),
        "years": f"{reiwa(rows[0]['year'])}〜{reiwa(r['year'])}" if len(rows) > 1 else reiwa(r["year"]),
    }


# ── 施設基準ページ ───────────────────────────────────────────

@app.get("/kijun", response_class=HTMLResponse)
def kijun_index(request: Request):
    with db() as con:
        rows = con.execute("SELECT name, symbol, n_facilities FROM kijun ORDER BY n_facilities DESC, name").fetchall()
    return render(request, "kijun_index.html", rows=rows)


CLINICS = ("有床診療所", "無床診療所")


def _kijun_item_ids(con, kid: int) -> str:
    """施設基準の届出項目のID（検索条件の item=。受理記号が2つある届出は「.」でつなぐ）。"""
    return ".".join(str(i) for (i,) in con.execute("SELECT id FROM items WHERE kijun_id = ? ORDER BY id", (kid,)))


def _refine_url(item_ids: str, pref: str = "", anchor: str = "ct") -> str:
    """施設基準のページから、その届出（と県）を選んだ状態でトップの条件の表を開くURL。
    item を先頭に置く（robots.txt の /?item= で巡回させない。ページの数だけ同じトップのURLが増えるため）。"""
    q = [("item", i) for i in item_ids.split(".") if i]
    if len(q) > 1:
        q.append(("mode", "or"))
    return "/?" + urlencode(q + ([("pref", pref)] if pref else [])) + "#" + anchor


@app.get("/kijun/{name}", response_class=HTMLResponse)
def kijun_detail(request: Request, name: str):
    with db() as con:
        kj = con.execute("SELECT * FROM kijun WHERE name = ?", (name,)).fetchone()
        if not kj:
            raise HTTPException(404)
        by_pref = con.execute(
            """SELECT p.code, p.name, COALESCE(kp.n, 0) AS n, p.n_facilities FROM prefs p
               LEFT JOIN kijun_pref kp ON kp.pref_code = p.code AND kp.kijun_id = ?
               ORDER BY p.code""",
            (kj["id"],),
        ).fetchall()
        by_type = con.execute(
            """SELECT f.ftype, COUNT(DISTINCT f.id) AS n FROM filings x JOIN facilities f ON f.id = x.facility_id
               WHERE x.kijun_id = ? GROUP BY f.ftype""",
            (kj["id"],),
        ).fetchall()
        kubun = con.execute(
            """SELECT x.kubun, COUNT(DISTINCT x.facility_id) AS n FROM filings x
               WHERE x.kijun_id = ? AND x.kubun != '' GROUP BY x.kubun ORDER BY n DESC LIMIT 20""",
            (kj["id"],),
        ).fetchall()
        # 届け出ている病院（許可病床数の多い順）。医療機関ページへのリンクを兼ねる
        hosp = con.execute(
            """SELECT f.id, f.name, f.city, f.n_kijun, p.name AS pref_name, h.beds, h.dpc_total
               FROM facilities f JOIN prefs p ON p.code = f.pref_code
               LEFT JOIN hstats h ON h.facility_id = f.id
               WHERE f.ftype = '病院' AND f.id IN (SELECT facility_id FROM filings WHERE kijun_id = ?)
               ORDER BY COALESCE(h.beds, 0) DESC, f.n_kijun DESC LIMIT 30""",
            (kj["id"],)).fetchall()
        type_counts = {r["ftype"]: r["n"] for r in by_type}
        n_clinic = sum(type_counts.get(t, 0) for t in CLINICS)
        # 診療所のほうが多い届出（不妊治療・在宅など）は、診療所の一覧も出す（施設基準の届出の多い順）
        clinics = con.execute(
            """SELECT f.id, f.name, f.ftype, f.city, f.n_kijun, p.name AS pref_name
               FROM facilities f JOIN prefs p ON p.code = f.pref_code
               WHERE f.ftype <> '病院' AND f.id IN (SELECT facility_id FROM filings WHERE kijun_id = ?)
               ORDER BY f.n_kijun DESC, f.pref_code, f.name LIMIT 30""",
            (kj["id"],)).fetchall() if n_clinic > type_counts.get("病院", 0) else []
        item_ids = _kijun_item_ids(con, kj["id"])
        rel = con.execute(
            """SELECT k.name, r.n, k.n_facilities FROM kijun_rel r JOIN kijun k ON k.id = r.rel_id
               WHERE r.kijun_id = ? ORDER BY r.rk""", (kj["id"],)).fetchall()
        kd = _kdiff_summary(con, kj["name"])
        kubun_pages = {r[0] for r in con.execute("SELECT name FROM kubuns WHERE kijun_id = ?", (kj["id"],))}
    return render(request, "kijun.html", kj=kj, kd=kd, clinics=clinics, n_clinic=n_clinic, item_ids=item_ids,
                  refine_url=_refine_url(item_ids), by_pref=by_pref, type_counts=type_counts, kubun=kubun,
                  kubun_pages=kubun_pages,
                  hosp=hosp, rel=rel, desc=kijun_describe(kj["name"]), csv_url=_url("/search.csv", kx=name),
                  req=KIJUN_REQ.get(kj["name"]))



@app.get("/kijun/{name}/{pref_name}", response_class=HTMLResponse)
def kijun_pref(request: Request, name: str, pref_name: str, page: int = Query(1, ge=1)):
    with db() as con:
        kj = con.execute("SELECT * FROM kijun WHERE name = ?", (name,)).fetchone()
        pref = _pref_by_name(con, pref_name)
        if not kj or not pref:
            raise HTTPException(404)
        total = con.execute(
            """SELECT COUNT(DISTINCT x.facility_id) FROM filings x JOIN facilities f ON f.id = x.facility_id
               WHERE x.kijun_id = ? AND f.pref_code = ?""",
            (kj["id"], pref["code"]),
        ).fetchone()[0]
        size = 100
        pages = max(1, math.ceil(total / size))
        page = min(page, pages)
        rows = con.execute(
            """SELECT f.id, f.name, f.ftype, f.address, h.beds,
                      MIN(NULLIF(x.start_date, '')) AS start_date,
                      GROUP_CONCAT(DISTINCT NULLIF(x.kubun, '')) AS kubun,
                      GROUP_CONCAT(DISTINCT NULLIF(x.kubun_ref, '')) AS kubun_ref
               FROM filings x JOIN facilities f ON f.id = x.facility_id
               LEFT JOIN hstats h ON h.facility_id = f.id
               WHERE x.kijun_id = ? AND f.pref_code = ?
               GROUP BY f.id
               ORDER BY CASE f.ftype WHEN '病院' THEN 0 WHEN '有床診療所' THEN 1 ELSE 2 END,
                        CASE f.ftype WHEN '病院' THEN COALESCE(h.beds, 0) ELSE 0 END DESC, f.name
               LIMIT ? OFFSET ?""",
            (kj["id"], pref["code"], size, (page - 1) * size),
        ).fetchall()
        ex = _kijun_pref_extra(con, kj, pref) if page == 1 else None
        n_hosp = con.execute(
            """SELECT COUNT(DISTINCT f.id) FROM filings x JOIN facilities f ON f.id = x.facility_id
               WHERE x.kijun_id = ? AND f.pref_code = ? AND f.ftype = '病院'""", (kj["id"], pref["code"])).fetchone()[0]
        # 病院が多い届出は病床・設備・実績の条件の所を、診療所が多い届出は条件の表の頭を開く
        refine_url = _refine_url(_kijun_item_ids(con, kj["id"]), pref["code"], "ct-beds" if n_hosp * 2 >= total else "ct")
    return render(
        request, "kijun_pref.html", kj=kj, pref=pref, rows=rows, total=total, page=page, pages=pages,
        refine_url=refine_url, has_beds=any(r["beds"] for r in rows), has_kubun=any(r["kubun"] or r["kubun_ref"] for r in rows),
        desc=kijun_describe(kj["name"]), ex=ex, req=KIJUN_REQ.get(kj["name"]),
        csv_url=_url("/search.csv", kx=name, pref=pref["code"]),
        page_url=lambda p: kijun_url(name, pref_name) + (f"?page={p}" if p > 1 else ""),
    )


# ── 入院基本料の区分（急性期病院Ａ一般入院料など）のページ ─────────────────────────
_kubun_cofiled_cache: dict[tuple, list] = {}


def _kubun_cofiled(con, kb, n_k: int) -> list[dict]:
    """この区分を届け出ている医療機関（K）と、親の入院基本料を届け出ている医療機関全体（B）で、
    それぞれ何割が届け出ているかを比べ、Kでの割合がBより高い施設基準を差の大きい順に。
    差は並べ方にだけ使い、画面には両方の割合と件数を出す。"""
    key = (_meta(con).get("built_at", ""), kb["id"])
    if key in _kubun_cofiled_cache:
        return _kubun_cofiled_cache[key]
    n_b = con.execute("SELECT COUNT(DISTINCT facility_id) FROM filings WHERE kijun_id = ?",
                      (kb["kijun_id"],)).fetchone()[0]
    rows = con.execute(
        """WITH b AS (SELECT DISTINCT facility_id FROM filings WHERE kijun_id = :pk),
                k AS (SELECT DISTINCT facility_id FROM fac_kubun WHERE kubun_id = :kb),
                fx AS (SELECT DISTINCT x.facility_id, x.kijun_id FROM filings x
                       WHERE x.facility_id IN (SELECT facility_id FROM b))
           SELECT fx.kijun_id, kj.name, COUNT(*) AS n_b,
                  SUM(fx.facility_id IN (SELECT facility_id FROM k)) AS n_k
           FROM fx JOIN kijun kj ON kj.id = fx.kijun_id
           WHERE fx.kijun_id <> :pk GROUP BY fx.kijun_id""",
        {"pk": kb["kijun_id"], "kb": kb["id"]}).fetchall()
    out = []
    for r in rows:
        if r["n_k"] < 3 or _LOCAL_SKIP.search(r["name"]) or not n_b or not n_k:
            continue
        sk, sb = r["n_k"] / n_k, r["n_b"] / n_b
        if sk - sb > 0:
            out.append({"kijun_id": r["kijun_id"], "name": r["name"], "n_k": r["n_k"], "pk": sk * 100, "pb": sb * 100,
                        "d": sk - sb})
    out.sort(key=lambda d: -d["d"])
    out = out[:15]
    for d in out:
        ids = [i for (i,) in con.execute("SELECT id FROM items WHERE kijun_id = ? ORDER BY sort_key, id", (d["kijun_id"],))]
        d["href"] = "/search?" + Cond(kubuns=[kb["id"]], items=ids, groups=[ids]).query() if ids else ""
    _kubun_cofiled_cache.clear()
    _kubun_cofiled_cache[key] = out
    return out


@app.get("/kubun/{kijun_name}/{name}", response_class=HTMLResponse)
def kubun_page(request: Request, kijun_name: str, name: str):
    from .kubun_req import KUBUN_REQ
    with db() as con:
        kb = con.execute(
            """SELECT b.*, kj.name AS kijun, kj.n_facilities AS kijun_n FROM kubuns b JOIN kijun kj ON kj.id = b.kijun_id
               WHERE kj.name = ? AND b.name = ?""", (kijun_name, name)).fetchone()
        if not kb:
            raise HTTPException(404)
        n_k = con.execute("SELECT COUNT(DISTINCT facility_id) FROM fac_kubun WHERE kubun_id = ?", (kb["id"],)).fetchone()[0]
        by_pref = con.execute(
            """SELECT p.code, p.name, COUNT(DISTINCT fk.facility_id) AS n FROM prefs p
               LEFT JOIN facilities f ON f.pref_code = p.code
               LEFT JOIN fac_kubun fk ON fk.facility_id = f.id AND fk.kubun_id = ?
               GROUP BY p.code ORDER BY p.code""", (kb["id"],)).fetchall()
        types = {r["ftype"]: r["n"] for r in con.execute(
            """SELECT f.ftype, COUNT(*) AS n FROM facilities f
               WHERE f.id IN (SELECT facility_id FROM fac_kubun WHERE kubun_id = ?) GROUP BY f.ftype""", (kb["id"],))}
        hosp = con.execute(
            """SELECT f.id, f.name, f.city, p.name AS pref_name, h.beds, h.amb, h.surg_ga, h.dpc_total,
                      MAX(fk.ref) AS ref
               FROM fac_kubun fk JOIN facilities f ON f.id = fk.facility_id JOIN prefs p ON p.code = f.pref_code
               LEFT JOIN hstats h ON h.facility_id = f.id
               WHERE fk.kubun_id = ? GROUP BY f.id
               ORDER BY COALESCE(h.beds, 0) DESC, f.n_kijun DESC LIMIT 30""", (kb["id"],)).fetchall()
        siblings = con.execute(
            "SELECT name, n_facilities FROM kubuns WHERE kijun_id = ? AND n_facilities >= ? ORDER BY id",
            (kb["kijun_id"], THIN_LIST_MIN)).fetchall()
        cof = _kubun_cofiled(con, kb, n_k)
    siblings = sorted(siblings, key=lambda r: kubun_sort_key(kb["kijun"], r["name"]))
    req = KUBUN_REQ.get((kb["kijun"], kb["name"]))
    return render(request, "kubun.html", kb=kb, title=kubun_title(kb["kijun"], kb["name"]), n_k=n_k, by_pref=by_pref,
                  types=types, hosp=hosp, cof=cof, req=req, siblings=siblings,
                  thin=n_k < THIN_LIST_MIN, list_url=_url("/search", kb=kb["id"]),
                  csv_url=_url("/search.csv", kb=kb["id"]))


# ── 都道府県・その他 ─────────────────────────────────────────

@app.get("/pref/{pref_name}", response_class=HTMLResponse)
def pref_page(request: Request, pref_name: str):
    with db() as con:
        pref = _pref_by_name(con, pref_name)
        if not pref:
            raise HTTPException(404)
        types = con.execute(
            "SELECT ftype, COUNT(*) AS n FROM facilities WHERE pref_code = ? GROUP BY ftype", (pref["code"],)
        ).fetchall()
        top = con.execute(
            """SELECT kj.name, kp.n FROM kijun_pref kp JOIN kijun kj ON kj.id = kp.kijun_id
               WHERE kp.pref_code = ? ORDER BY kp.n DESC LIMIT 60""",
            (pref["code"],),
        ).fetchall()
        hospitals = con.execute(
            "SELECT id, name, n_kijun FROM facilities WHERE pref_code = ? AND ftype = '病院' ORDER BY name",
            (pref["code"],),
        ).fetchall()
        areas = _pref_areas(con, pref["code"])
    return render(request, "pref.html", pref=pref, types={r["ftype"]: r["n"] for r in types}, top=top,
                  hospitals=hospitals, areas=areas)


# ── 市区町村・二次医療圏の一覧（「〇〇市 病院」「〇〇医療圏 病院」の検索に答えるページ）──
_HOSP_COLS = """f.id, f.name, f.ftype, f.city, f.area, f.n_kijun,
                h.beds, h.b_hk, h.b_ak, h.b_kf, h.b_mk, h.dpc_total
                FROM facilities f LEFT JOIN hstats h ON h.facility_id = f.id"""


def _valid_area(area: str | None) -> bool:
    return bool(area) and not area.startswith("（")


@app.get("/city/{pref_name}/{city}", response_class=HTMLResponse)
def city_page(request: Request, pref_name: str, city: str):
    with db() as con:
        pref = _pref_by_name(con, pref_name)
        if not pref:
            raise HTTPException(404)
        rows = con.execute(
            f"""SELECT {_HOSP_COLS} WHERE f.pref_code = ? AND f.city = ?
                ORDER BY (f.ftype = '病院') DESC, COALESCE(h.beds, 0) DESC, f.n_kijun DESC, f.name""",
            (pref["code"], city)).fetchall()
        if not rows:
            raise HTTPException(404)
        areas = sorted({r["area"] for r in rows if _valid_area(r["area"])})
        # 同じ二次医療圏のほかの市区町村（一覧へのリンク）
        others = con.execute(
            """SELECT city, SUM(n) AS n FROM areas WHERE pref_code = ? AND area IN ({}) AND city <> ?
               GROUP BY city ORDER BY MIN(city_order)""".format(",".join("?" * len(areas))),
            (pref["code"], *areas, city)).fetchall() if areas else []
        # 同じ市区町村の歯科診療所・薬局の数（それぞれのページへのリンク）
        sib = []
        for K in ymod.KINDS:
            if ymod._count(con, K):
                n = con.execute(f"SELECT COUNT(*) FROM {K.t('fac')} WHERE pref_code = ? AND city = ?",
                                (pref["code"], city)).fetchone()[0]
                if n:
                    sib.append((K, n))
        ex = _local_extra(con, "f.pref_code = ? AND f.city = ?", (pref["code"], city), len(rows))
    hosp = [r for r in rows if r["ftype"] == "病院"]
    clinics = [r for r in rows if r["ftype"] != "病院"]
    return render(request, "city.html", pref=pref, city=city, hosp=hosp, clinics=clinics, areas=areas, others=others,
                  sib=sib, ex=ex)



# ── 施設基準×都道府県・市区町村・二次医療圏のページに足す集計（公表データをそのまま数えたもの） ─────────
def _kijun_pref_extra(con, kj, pref) -> dict:
    """施設基準×都道府県のページ：全国での順位、病院・診療所の内訳と県内での割合、二次医療圏ごとの数、区分ごとの数。"""
    kid, pc = kj["id"], pref["code"]
    ns = [r[0] for r in con.execute("SELECT n FROM kijun_pref WHERE kijun_id = ?", (kid,))]
    mine = next((r[0] for r in con.execute("SELECT n FROM kijun_pref WHERE kijun_id = ? AND pref_code = ?", (kid, pc))), 0)
    rank = 1 + sum(1 for n in ns if n > mine)
    types = {r[0]: r[1] for r in con.execute(
        """SELECT f.ftype, COUNT(DISTINCT f.id) FROM filings x JOIN facilities f ON f.id = x.facility_id
           WHERE x.kijun_id = ? AND f.pref_code = ? GROUP BY f.ftype""", (kid, pc))}
    have = {r[0]: r[1] for r in con.execute(
        """SELECT f.area, COUNT(DISTINCT f.id) FROM filings x JOIN facilities f ON f.id = x.facility_id
           WHERE x.kijun_id = ? AND f.pref_code = ? GROUP BY f.area""", (kid, pc))}
    areas = [{"area": r[0], "n": have.get(r[0], 0), "n_all": r[1]} for r in con.execute(
        """SELECT area, SUM(n) FROM areas WHERE pref_code = ? GROUP BY area ORDER BY MIN(area_order)""", (pc,))
        if _valid_area(r[0])]
    kubun = con.execute(
        """SELECT x.kubun, COUNT(DISTINCT x.facility_id) AS n, b.id AS kb FROM filings x
           JOIN facilities f ON f.id = x.facility_id LEFT JOIN kubuns b ON b.kijun_id = x.kijun_id AND b.name = x.kubun
           WHERE x.kijun_id = ? AND f.pref_code = ? AND x.kubun <> '' GROUP BY x.kubun ORDER BY n DESC, x.kubun""",
        (kid, pc)).fetchall()
    item_ids = _kijun_item_ids(con, kid)
    n_type = {r[0]: r[1] for r in con.execute(
        "SELECT ftype, COUNT(*) FROM facilities WHERE pref_code = ? GROUP BY ftype", (pc,))}
    return {"rank": rank, "n_prefs": len(ns), "n_nation": kj["n_facilities"], "types": types, "n_type": n_type,
            "areas": areas if len(areas) >= 2 else [], "kubun": kubun, "item_ids": item_ids}


_LOCAL_SKIP = re.compile(r"ベースアップ評価料|ベースアップ支援料|処遇改善評価料|酸素の購入単価|継続的に賃上げ|入院時食事療養")


def _local_extra(con, where: str, params: tuple, n_total: int, spec_hosp_only: bool = False) -> dict:
    """市区町村・二次医療圏のページ：病床機能ごとの許可病床数の合計（病床機能報告）、診療科ごとの医療機関数
    （医療情報ネット）、全国と比べて届け出ている割合が高い施設基準。where は facilities f への条件。"""
    from collections import Counter
    b = con.execute(
        f"""SELECT COUNT(*), SUM(h.beds), SUM(h.b_hk), SUM(h.b_ak), SUM(h.b_kf), SUM(h.b_mk)
            FROM facilities f JOIN hstats h ON h.facility_id = f.id WHERE {where} AND h.beds > 0""", params).fetchone()
    beds = None
    if b[0]:
        beds = {"n_hosp": b[0], "total": b[1] or 0,
                "funcs": [("hk", "高度急性期", b[2] or 0), ("ak", "急性期", b[3] or 0), ("kf", "回復期", b[4] or 0),
                          ("mk", "慢性期", b[5] or 0)]}
    # 診療科（医療情報ネット）。tags は一覧の行に付ける絞り込み用の札（押すとその診療科・病床機能の医療機関だけを出す）
    specs, n_navi, tags = Counter(), 0, {}
    sw = where + (" AND f.ftype = '病院'" if spec_hosp_only else "")
    try:
        for fid, sp in con.execute(
                f"SELECT f.id, n.specs FROM navi n JOIN facilities f ON f.id = n.facility_id WHERE {sw}", params):
            n_navi += 1
            ss = set(x for x in (sp or "").split("｜") if x)
            specs.update(ss)
            tags[fid] = ["sp:" + x for x in sorted(ss)]
    except sqlite3.OperationalError:   # 古いDB（navi が無い）
        pass
    for fid, *fns in con.execute(
            f"""SELECT f.id, h.b_hk, h.b_ak, h.b_kf, h.b_mk FROM facilities f JOIN hstats h ON h.facility_id = f.id
                WHERE {where} AND h.beds > 0""", params):
        tags.setdefault(fid, []).extend(f"fn:{k}" for k, v in zip(("hk", "ak", "kf", "mk"), fns) if v)
    kijun = []
    n_nation = int(_meta(con).get("n_facilities") or 0)
    if n_total >= 10 and n_nation:
        rows = con.execute(
            f"""SELECT k.id, k.name, k.n_facilities AS kn, COUNT(DISTINCT x.facility_id) AS n
                FROM filings x JOIN facilities f ON f.id = x.facility_id JOIN kijun k ON k.id = x.kijun_id
                WHERE {where} GROUP BY x.kijun_id HAVING n >= 3""", params).fetchall()
        # 並べ方：地域の医療機関のうち届け出ている割合と全国の割合の差（大きい順）。画面には割合そのものを出す。
        # 比（÷）で並べると件数の少ない細かい区分ばかり上に来たので差にした。事務的な届出は地域の特徴にならないので外す
        scored = [(r["n"] / n_total, r["kn"] / n_nation, r) for r in rows
                  if r["kn"] and not _LOCAL_SKIP.search(r["name"])]
        scored = [t for t in scored if t[0] > t[1]]
        scored.sort(key=lambda t: (-(t[0] - t[1]), -t[2]["n"]))
        kijun = [{"name": r["name"], "n": r["n"], "local": loc * 100, "nation": nat * 100,
                  "item_ids": ".".join(str(i) for (i,) in con.execute(
                      "SELECT id FROM items WHERE kijun_id = ? ORDER BY id", (r["id"],)))}
                 for loc, nat, r in scored[:10]]
    return {"beds": beds, "specs": specs.most_common(20), "n_navi": n_navi, "kijun": kijun, "n_total": n_total,
            "tags": tags, "spec_hosp_only": spec_hosp_only}

# 2026年11月21日に作ってすぐ消した「地域医療構想」のページ（/vision/…）は、一時サイトマップに載って
# Googleに覚えられているので、二次医療圏のページへ転送する
@app.get("/vision")
def vision_gone():
    return RedirectResponse("/", status_code=301)


@app.get("/vision/{pref_name}/{area}")
def vision_area_gone(pref_name: str, area: str):
    return RedirectResponse(f"/area/{quote(pref_name)}/{quote(area)}", status_code=301)


@app.get("/area/{pref_name}/{area}", response_class=HTMLResponse)
def area_page(request: Request, pref_name: str, area: str):
    with db() as con:
        pref = _pref_by_name(con, pref_name)
        if not pref or not _valid_area(area):
            raise HTTPException(404)
        cities = con.execute(
            """SELECT f.city, COUNT(*) AS n, SUM(f.ftype = '病院') AS n_hosp FROM facilities f
               JOIN (SELECT city, MIN(city_order) AS o FROM areas WHERE pref_code = ? AND area = ? GROUP BY city) a
                 ON a.city = f.city
               WHERE f.pref_code = ? AND f.area = ? GROUP BY f.city ORDER BY MIN(a.o)""",
            (pref["code"], area, pref["code"], area)).fetchall()
        if not cities:
            raise HTTPException(404)
        hosp = con.execute(
            f"""SELECT {_HOSP_COLS} WHERE f.pref_code = ? AND f.area = ? AND f.ftype = '病院'
                ORDER BY COALESCE(h.beds, 0) DESC, f.n_kijun DESC, f.name""",
            (pref["code"], area)).fetchall()
        n_all = sum(c["n"] for c in cities)
        ex = _local_extra(con, "f.pref_code = ? AND f.area = ?", (pref["code"], area), n_all, spec_hosp_only=True)
    return render(request, "area.html", pref=pref, area=area, cities=cities, hosp=hosp, n_all=n_all, ex=ex)


def _pref_areas(con, pref_code: str) -> list[dict]:
    """都道府県ページの「二次医療圏・市区町村から探す」。二次医療圏ごとに市区町村と医療機関数。"""
    out: dict[str, dict] = {}
    for r in con.execute(
        """SELECT area, city, SUM(n) AS n FROM areas WHERE pref_code = ?
           GROUP BY area, city ORDER BY MIN(area_order), MIN(city_order)""", (pref_code,)):
        if not _valid_area(r["area"]):
            continue
        out.setdefault(r["area"], {"area": r["area"], "cities": []})["cities"].append({"city": r["city"], "n": r["n"]})
    return list(out.values())


_SPEC_CACHE: dict = {}


def _specialties(con) -> list[dict]:
    """診療科ごとの届出（specialties.py）。DBはビルドのたびに置き換わりサイトも再起動するので、プロセス内で1回だけ作る。"""
    key = DB_PATH.stat().st_mtime if DB_PATH.exists() else 0
    if _SPEC_CACHE.get("key") != key:
        _SPEC_CACHE.update(key=key, data=build_specialties(con))
    return _SPEC_CACHE["data"]


@app.on_event("startup")
def _warm_specialties():
    """「診療科から探す」の表（作るのに数秒かかる）を、起動直後に裏で作っておく。"""
    import threading

    def run():
        try:
            with db() as con:
                _specialties(con)
        except Exception:
            pass
    if DB_PATH.exists():
        threading.Thread(target=run, daemon=True).start()


@app.get("/specialty", response_class=HTMLResponse)
def specialty(request: Request):
    """診療科から探す：診療科ごとの届出を説明つきで並べ、チェックした届出を「いずれか」で検索する。"""
    with db() as con:
        specs = _specialties(con)
        prefs = _prefs(con)
    return render(request, "specialty.html", specs=specs, prefs=prefs)


@app.get("/about", response_class=HTMLResponse)
def about(request: Request):
    with db() as con:
        prefs = _prefs(con)
    # 出典の一覧：厚生局ごとに、名簿のページ（URL）・管轄の都道府県・利用した日（名簿を取った日）
    used = {}
    for p in prefs:
        if p["bureau"] and p["used_on_label"]:
            used.setdefault(p["bureau"], set()).add((p["used_on"], p["used_on_label"]))
    bureaus = [{"name": b, "page": title, "url": KOUSEIKYOKU_BASE + path, "prefs": "・".join(ps),
                "used_on": "、".join(lab for _, lab in sorted(used.get(b, [])))}
               for b, title, path, ps in BUREAUS]
    return render(request, "about.html", prefs=prefs, bureaus=bureaus)


# 更新履歴（データの更新・誤りの訂正・ページの追加）。新しいものを上に足す
UPDATES = [
    ("2026-12-31", "記事「病棟を足してきた病院は、築40年の補助をどう使うか」を公開しました。病院の建て替えを助ける国の補助の条件と、1床あたりの建設費・借りる時の金利の移り変わりをまとめています。"),
    ("2026-12-30", "厚生労働省の発表を1つ選んで、病院のデータとあわせて読む記事「厚労省の発表を読む」を始めました。1本目は、人材紹介の手数料率と離職率の資料です。記事の一覧のページも追加しました。"),
    ("2026-12-30", "毎月の記事「病院の届出の変化」を始めました。第1回のつづきとして、2026年の秋に一般病棟の届出がなくなった38病院の一覧と、切り替えの日に重なった3つの決まりをまとめています。"),
    ("2026-12-30", "「包括期充実体制加算」（令和8年度改定で新設）に、説明と主な施設基準を足しました。"),
    ("2026-12-27", "サイトの呼び名を「施設基準届出データベース」から「医療機関データブック」に変えました。施設基準の届出のほかに、病床数・職員・設備・手術や治療の件数でも探せるようになったためです。載せているデータとページのURLは変わりません。"),
    ("2026-12-26", "施設基準の都道府県ごとのページに、許可病床数の列と「条件を足して検索する」（その県・その届出を選んだまま、病床数や診療実績などの条件を足せる）を付けました。診療所の届出のほうが多い施設基準のページには、届け出ている診療所の一覧も出すようにしました。「看護・多職種協働加算」に説明と主な施設基準を足しました。"),
    ("2026-12-23", "連絡のあった歯科診療所1件（岩手県遠野市）のホームページのリンクを、Facebookから今のホームページに直しました。午前の診療時間も、そのホームページに合わせて直しました。"),
    ("2026-12-23", "医療機関から診療時間が変わったと連絡があり、その医療機関の公式サイトで確かめられた時は、次のデータの更新を待たずにページの診療時間を直し、確認した日を添えるようにしました（1件：大阪市港区の診療所の2027年1月からの午後の診療時間）。"),
    ("2026-12-22", "【訂正】病院のページの「年度ごとの推移」から手術の件数の列を外しました（PDFも同じ）。令和4・5年度の行に1年後の期間の件数が入っていたことと、令和6年度の報告までは病棟ごとに伏せ字（＊）が多く、伏せ字の無い令和7年度の報告と並べると、実際より大きく増えて見えるためです。最新の年度の手術の件数は今までどおりです。"),
    ("2026-12-17", "トップの都道府県で、「関東」「九州・沖縄」などの地方の名前にチェックを入れると、その地方の都道府県をまとめて選べるようにしました。"),
    ("2026-12-17", "検索結果を地図で見られるようにしました（表の上の「地図で見る」。位置は医療情報ネットのオープンデータの所在地座標、地図は国土地理院の地理院タイル）。医療機関のページの「☆ マイリストに入れる」と、マイリストのページ（☆を付けた医療機関の今の情報と最新の月の届出の動き・最近の検索。このブラウザにだけ保存）を加えました。病院・診療所のページに「訪問用の1枚（PDF）」（規模・入院料・病棟の変化・主な治療・最近の届出の動き・診療科をA4の1枚に）を加えました。"),
    ("2026-12-17", "病院のページの「概要」に「病棟の構成の変化」を足しました。病床機能報告の2022〜2025年の各7月1日時点の入院料ごとの許可病床数を年ごとに並べ、新たにできた・なくなった入院料と増減が分かります（入院料が空欄で報告された病棟が多い年は比べる対象から外しています）。PDFにも入れました。"),
    ("2026-12-15", "施設基準の届出（医科・歯科・薬局）を最新の名簿に更新しました（北海道・東海北陸・近畿・四国・九州は2026年12月1日時点、東北・関東信越・中国は11月1日時点）。新規届出・取り下げのページに今月の動きを加えました。"),
    ("2026-12-15", "ダウンロードするCSV（検索結果・医療機関ごと・比較・新規届出、歯科・薬局も）に、都道府県名の前に都道府県コード（01〜47の2桁）の列を足しました。"),
    ("2026-12-15", "病院のページの「概要」の最初に、今の名簿で届け出ている入院料（入院基本料の区分と特定入院料、病棟数・病床数・算定開始日）を出すようにしました。その下の主な数字・病棟の構成は前の年の7月1日時点の病床機能報告で、見出しに時点を書いています（病棟の構成の入院料は令和8年度改定の前の名前です）。PDFも同じ並びです。"),
    ("2026-12-14", "【訂正】年度の途中で合併・移転した病院（7件）のDPCの退院患者数と分野ごとの件数も、病気ごとの件数と同じく2行の合計に直しました（大阪警察病院の令和6年度は8,461件→15,943件。合併前の7か月分だけになっていました）。「データについて」のDPCの出典のリンク先を、令和3年度以降の結果が載っている中央社会保険医療協議会のDPC評価分科会のページに直しました。"),
    ("2026-12-14", "【訂正】DPCの病気ごとの「手術あり」の件数に、輸血だけを行った入院を含めていたのを、厚生労働省のMDC別の集計と同じく除きました（急性白血病・貧血・骨髄異形成症候群・心不全などで多く含まれていました）。年度の途中で統合・移転した病院（7件）の件数を、片方の行だけで数えていたのを合計に直しました。あわせて、悪性腫瘍の合計に黒色腫を加え、膵臓・膀胱・腎臓・脳などの「良性も含む腫瘍」の合計を別に出し、「膵臓がん」「肝臓がん」「メラノーマ」などの呼び方でも探せるようにしました。DPCの件数の単位は、同じ人の再入院も1件ずつ数える延べなので「人」から「件」に改め、集計の対象にならない入院（回復期リハビリテーション病棟などとの間で移った入院など）を「DPCデータの見方」に載せました。治療の名前が中身より狭かったもの（「TAVI」にマイトラクリップやバルーンでの弁の拡張も入っていたなど8件）を改め、選んだ治療に含まれる手術を検索結果の表の上に出し、病院のページでは年度ごとの集計期間（令和6年度は2024年6月〜2025年5月）を表の見出しに出しました。"),
    ("2026-12-14", "「病気・治療」で分野（目の手術ありなど）を選ぶと、その下に分野の中の病気・治療（白内障・緑内障・黄斑、後極変性・眼瞼下垂など）が並び、1つずつ選べるようにしました。病気は、電子点数表のICD-10の病名（糖尿病（性）網膜症など）と、ふだんの呼び方（加齢黄斑変性・網膜静脈閉塞症など）でも探せます。"),
    ("2026-12-13", "使い方のページ「条件で医療機関のリストを作る」に病気・治療の患者数で探す手順を、「医療機関を調べて、似ている医療機関と比べる」に治療ごとの退院患者数の見方を足し、画面の写真を撮り直しました。トップの画面の案内も5ステップにしました。"),
    ("2026-12-13", "トップの検索条件の「病気・治療」を1つの欄にまとめました。PCI・胃がん・白内障などの名前で、治療（電子点数表で区分が分かれている手術254種類）・病気・病気の手術あり・分野の手術ありから選べ、選ぶとその退院患者数の多い順に病院が並びます（人数を入れると、それ以上の病院に絞り込みます）。病院のページには、その病院の治療ごとの退院患者数と都道府県内の順位を出しました。以前の「手術あり（DPC・分野ごと）」などのURLもそのまま使えます。"),
    ("2026-12-12", "【訂正】「〓」で表示していた外字17字のうち11字を、医療情報ネット・外来機能報告・医療機関の公開情報の名前・住所と突き合わせて漢字に直しました（例：柗本内科クリニック、鈴木形成外科、医療法人社団泰陽会 近藤医院）。確かめられなかった6字は引き続き「〓」で表示しています。"),
    ("2026-12-12", "【訂正】厚生局の名簿で外字（標準の漢字ではない独自の文字）になっていた医療機関名・住所が「□」で表示され、名前で検索しても見つからなかった（例：榊原記念病院）のを、漢字に直しました（医科・歯科・薬局の約400件）。漢字が確かめられなかった字は「〓」で表示しています。あわせて、同じ名前の別の医療機関の診療時間を出していた2件を直しました。"),
    ("2026-12-12", "トップの検索条件に「手術あり（DPC・分野ごと）」を加えました。神経系・循環器系・消化器系など18の主要診断群（MDC）ごとに、DPCの手術ありの退院患者数が何件以上の病院かで絞り込めます。検索結果の「列を追加する」でも分野ごとの件数を出せ、並べ替え・CSVにも入ります。"),
    ("2026-12-12", "病院のページの「病気・手術ごとの退院患者数」に令和4・5年度を加え、病気ごとの前の年度の数と、悪性腫瘍・PCI・カテーテルアブレーション・膝の人工関節の年度ごとの推移を出すようにしました。令和4・5年度は診断群分類が今と違い、急性心筋梗塞のPCIがほかの手術と同じ区分に入っているため、PCIは令和6年度だけです。"),
    ("2026-12-12", "病院のページの診療実績に「病気・手術ごとの退院患者数」（DPC調査の疾患別手術別集計、令和6年度）を追加しました。悪性腫瘍の退院患者数と、PCI・カテーテルアブレーション・膝の人工関節の退院患者数も出します。トップの条件（病気（DPC）と実績）と検索結果の「列を追加する」でも使え、並べ替え・CSVにも入ります。数え方は「DPCデータの見方」に載せています。"),
    ("2026-12-12", "DPC調査の病院を、病床機能報告を通さず施設基準の名簿の医療機関に直接つなぐようにしました。令和6年度のDPC調査の病院のうち、医療機関のページにつながる病院が5,973から6,253になりました。"),
    ("2026-12-12", "【訂正】北海道から福島県まで（都道府県コード01〜09）の病院で、「診療実績が似ている医療機関」が出ていなかった誤りを直しました。"),
    ("2026-12-12", "【訂正】令和6年度のDPC調査の期間を「4月〜3月」と表示していましたが、正しくは2024年6月〜2025年5月の退院患者でした（令和6年度の調査から6月〜翌年5月に変わっています）。表示を直しました。"),
    ("2026-12-11", "使い方のページ（リストを作る・列を足して並べ替える・医療機関を調べて比べる・新規届出と地域で見る）を、画面の写真と番号つきの手順で追加しました。トップに、はじめての方向けの画面の案内（4ステップ）を置きました。"),
    ("2026-12-09", "病院のページの概要に、救急の認定・告示（三次救急医療施設・二次救急医療施設・救急告示病院）と承認（特定機能病院・地域医療支援病院）を追加しました（病床機能報告の病院票の、病院の報告のまま）。押すと同じ都道府県の一覧に移り、トップの条件と検索結果の「列を追加する」でも使えます。"),
    ("2026-12-09", "スマホで見た時の施設基準の届出一覧を、1つの届出ずつ詰めた形にしました（いわき市医療センターで画面の長さが約半分に）。"),
    ("2026-12-09", "病院のページを、知りたいことごとのタブ（概要・診療実績・職員・病棟・施設基準・診療時間）に組み直しました。概要に主な数字と病棟の構成（入院料ごとの病棟数・許可病床数）を、データの下に「似ている医療機関」への案内を置きました。PDFも同じ並びです。"),
    ("2026-12-09", "【訂正】施設基準の届出一覧の「病棟・病床」で、名簿に単位付きで載っている値に単位を重ねて「538床床」「13棟病棟」のように表示していた誤りを直しました（約1万7千件の届出）。"),
    ("2026-12-09", "病院のページの病棟ごとの職員に、同じ入院料の全国の病棟と比べた100床あたりの人数の位置（偏差値。中央値と四分位範囲で計算）を追加しました。計算方法は「データの作り方と精度」に載せています。"),
    ("2026-12-09", "病院のページに病棟ごとの職員（看護師・看護補助者・理学療法士・薬剤師などの職種ごとの常勤換算と100床あたり）・主な診療科・建物、リハビリテーションの実績、重症度、医療・看護必要度、退院後の在宅医療の予定を追加しました（病床機能報告の病棟票）。検索結果の「列を追加する」にも病棟の職員を足せます。"),
    ("2026-12-07", "主な施設基準（地域包括ケア病棟・回復期リハビリテーション病棟・地域包括医療病棟・緩和ケア病棟の入院料、急性期看護補助体制・医師事務作業補助体制・地域医療体制確保・感染対策向上の加算）のページに、告示・通知から主な要件をまとめて載せました。"),
    ("2026-12-07", "新規届出・取り下げの月ごとのまとめ（病院で新規が多かった届出・区分の変更・新規の届出が多かった病院など）を追加しました。"),
    ("2026-12-07", "検索結果に出すページを、病院・施設基準・地域のページに絞りました。診療所・歯科・薬局の個別ページは、これまでどおりサイト内の検索から使えます。"),
    ("2026-12-06", "病院のページに手術の実績・入院と退院の内訳を、入院基本料の区分ごとのページ（主な施設基準と届け出ている医療機関）を追加しました。"),
    ("2026-12-05", "病院のページに休棟中の病棟・翌年の予定と、働く環境に関係する届出を追加しました。"),
    ("2026-12-01", "【訂正】「似ている医療機関」の同じ二次医療圏に、他の県の同じ名前の医療圏（西部・中部など）の医療機関が含まれていた誤りを直しました（10,342件）。"),
    ("2026-11-28", "【訂正】病院と病床機能報告のつなぎ方で、名前の後ろの部分の一致により、1つの病床機能報告に2つの医療機関がつながっていた16件を直しました（確かめられないものはつながない形にしました）。"),
    ("2026-11-23", "医療情報ネット（2026年6月1日時点）の診療科・診療時間・休診日を追加しました。"),
    ("2026-11-21", "歯科診療所・薬局の届出と、毎月の新規届出・取り下げを追加しました。全国の名簿を取り直し、届出の件数が元のファイルと一致することを確かめました。"),
    ("2026-11-16", "全国47都道府県の名簿を最新の時点（2026年10月1日〜11月1日）に更新しました。北海道の届出項目別の名簿を取り込み、入院基本料の区分をほぼすべて公式の値にしました。"),
    ("2026-11-12", "サイトを公開しました。"),
]


@app.get("/method", response_class=HTMLResponse)
def method(request: Request):
    """データの作り方と精度・既知の限界・誤りの訂正方針・更新履歴。"""
    with db() as con:
        prefs = _prefs(con)
        st = {"by_type": con.execute(
            """SELECT ftype, COUNT(*) AS n, SUM(id IN (SELECT facility_id FROM navi)) AS n_navi
               FROM facilities GROUP BY ftype ORDER BY CASE ftype WHEN '病院' THEN 0 WHEN '有床診療所' THEN 1 ELSE 2 END""").fetchall(),
              "n_hosp": con.execute("SELECT COUNT(*) FROM facilities WHERE ftype = '病院'").fetchone()[0],
              "n_byosho": con.execute("SELECT COUNT(*) FROM facilities WHERE ftype = '病院' AND COALESCE(byosho_code, '') <> ''").fetchone()[0],
              "n_dpc": con.execute("""SELECT COUNT(*) FROM facilities WHERE ftype = '病院'
                                      AND id IN (SELECT facility_id FROM dpc_hosp)""").fetchone()[0]
              if cmod.has_table(con, "dpc_hosp") else 0,
              "n_gairai": con.execute("SELECT COUNT(DISTINCT facility_id) FROM gairai").fetchone()[0]
              if cmod.has_table(con, "gairai") else 0,
              "other": [(K.word, ymod._count(con, K), con.execute(
                  f"SELECT COUNT(*) FROM {K.t('fac')} WHERE id IN (SELECT facility_id FROM navi)").fetchone()[0])
                  for K in ymod.KINDS if ymod._count(con, K)]}
        ward_ref = _ward_ref(con)
    n_bureaus = len(BUREAUS)
    return render(request, "method.html", prefs=prefs, st=st, n_bureaus=n_bureaus, updates=UPDATES, ward_ref=ward_ref)


def _ward_ref(con) -> dict | None:
    """/method#ward-score の、入院料ごとの比べる病棟の数と職種ごとの中央値・四分位。"""
    try:
        rows = con.execute("SELECT * FROM ward_stats ORDER BY n DESC, fee").fetchall()
        year = con.execute("SELECT MAX(year) FROM byosho_wdetail").fetchone()[0]
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    labels = dict(WARD_STAFF)
    fees: dict[str, dict] = {}
    for r in rows:
        f = fees.setdefault(r["fee"], {"fee": r["fee"], "n": r["n"], "profs": {}})
        f["profs"][r["prof"]] = r
    have = {r["prof"] for r in rows}
    cols = [(k, labels[k]) for k, _ in WARD_STAFF if k in have]
    return {"fees": list(fees.values()), "cols": cols, "year": year, "min_n": 30}


@app.get("/privacy", response_class=HTMLResponse)
def privacy(request: Request):
    return render(request, "privacy.html")


@app.get("/operator", response_class=HTMLResponse)
def operator(request: Request):
    return render(request, "operator.html")


@app.get("/contact", response_class=HTMLResponse)
def contact(request: Request):
    return render(request, "contact.html")


@app.get("/guide", response_class=HTMLResponse)
def guide(request: Request):
    with db() as con:
        examples = _examples(con)
    return render(request, "guide.html", examples=examples, articles=GUIDES, howtos=HOWTOS)


# 解説ページ（スラッグ → テンプレート・一覧に出す題名）
GUIDES = {
    "byosho": ("guide_byosho.html", "病床機能報告の見方（許可病床数・病床機能・病床稼働率）"),
    "dpc": ("guide_dpc.html", "DPCデータの見方（退院患者数・手術などの件数）"),
    "nyuin-kubun": ("guide_nyuin_kubun.html", "入院基本料の区分の見方（急性期一般入院料１〜６など）"),
    "changes": ("guide_changes.html", "新規届出・取り下げの見方"),
}


# やりたいこと別の使い方（画面写真つき）。写真は make_howto_shots.py で撮り直す
HOWTOS = {
    "list": ("howto_list.html", "条件で医療機関のリストを作る",
             "地域・病床数・届出の「あり／なし」で絞り込み、CSVで保存する"),
    "columns": ("howto_columns.html", "リストに列を足して並べ替える",
                "病床数・職員数・ほかの届出の○を列に足し、多い順に並べる"),
    "facility": ("howto_facility.html", "医療機関を調べて、似ている医療機関と比べる",
                 "医療機関のページのタブの見方、PDFでの保存、似ている医療機関との比較"),
    "changes-area": ("howto_changes_area.html", "新規届出と、地域ごとの医療機関を見る",
                     "毎月の新規届出・取り下げ、市区町村のページでの絞り込み、歯科・薬局"),
}
_HOWTO_SHOTS: dict | None = None


def _howto_shots() -> dict:
    """static/howto/shots.json（写真の名前 → 画面に出す幅・高さ）"""
    global _HOWTO_SHOTS
    if _HOWTO_SHOTS is None:
        try:
            _HOWTO_SHOTS = json.loads((HERE / "static" / "howto" / "shots.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _HOWTO_SHOTS = {}
    return _HOWTO_SHOTS


@app.get("/guide/howto/{slug}", response_class=HTMLResponse)
def guide_howto(request: Request, slug: str):
    if slug not in HOWTOS:
        raise HTTPException(404)
    return render(request, HOWTOS[slug][0], slug=slug, howtos=HOWTOS, shots=_howto_shots())


@app.get("/guide/{slug}", response_class=HTMLResponse)
def guide_article(request: Request, slug: str):
    if slug not in GUIDES:
        raise HTTPException(404)
    return render(request, GUIDES[slug][0])


@app.get("/ads.txt", response_class=PlainTextResponse)
def ads_txt():
    """Google AdSense の販売者確認用。ADSENSE_CLIENT（ca-pub-…）が無ければ置かない。"""
    if not ADSENSE_CLIENT:
        raise HTTPException(404)
    pub = ADSENSE_CLIENT.removeprefix("ca-")
    return f"google.com, {pub}, DIRECT, f08c47fec0942fa0\n"


# ファビコン（検索結果の左の丸いアイコン・ブラウザのタブ・スマホのホーム画面）。
# Google やブラウザはサイト直下の /favicon.ico・/apple-touch-icon.png も見に行くので、直下でも返す
_STATIC = HERE / "static"


@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    return Response((_STATIC / "favicon.ico").read_bytes(), media_type="image/x-icon",
                    headers={"Cache-Control": "public, max-age=604800"})


@app.get("/apple-touch-icon.png", include_in_schema=False)
def apple_touch_icon():
    return Response((_STATIC / "apple-touch-icon.png").read_bytes(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=604800"})


@app.get("/site.webmanifest", include_in_schema=False)
def webmanifest():
    return JSONResponse({"name": "MedilenZ", "short_name": "MedilenZ", "start_url": "/", "display": "browser",
                         "theme_color": "#0B4F40", "background_color": "#F7F6F2",
                         "icons": [{"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                                   {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"}]},
                        media_type="application/manifest+json")


# IndexNow（Bing・Yandexなどに更新したURLを知らせる仕組み）の鍵。公開して使う値で秘密ではない
# （サイトに置いた鍵のファイルで、このサイトの持ち主が送ったことを確かめる）。送るのは indexnow.py
INDEXNOW_KEY = "57746887bc24f9b2f1042efd59bef0bf"


@app.get(f"/{INDEXNOW_KEY}.txt", response_class=PlainTextResponse, include_in_schema=False)
def indexnow_key():
    return INDEXNOW_KEY


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return (
        "User-agent: *\n"
        "Disallow: /search\n"
        "Disallow: /?item=\n"
        "Disallow: /*.csv\n"
        "Disallow: /compare\n"
        "Disallow: /*.pdf\n"
        f"Sitemap: {SITE_URL}/sitemap.xml\n"
    )


def _xml(body: str) -> Response:
    return Response('<?xml version="1.0" encoding="UTF-8"?>\n' + body, media_type="application/xml")


def _has_kdiff(con) -> bool:
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE name = 'kdiff'").fetchone())


def _kdiff_rows(con, where: str, params: tuple) -> list:
    """医療機関ページの「届出の動き」（毎月の名簿の比較。新しい月から）。"""
    if not _has_kdiff(con):
        return []
    return con.execute(f"SELECT * FROM kdiff WHERE {where} ORDER BY month DESC, kind, kijun_name", params).fetchall()


def _kdiff_summary(con, name: str):
    """施設基準ページの「最近の名簿での動き」（最新の月の件数）。"""
    if not _has_kdiff(con):
        return None
    r = con.execute("""SELECT month, SUM(kind = '新規') AS n_new, SUM(kind = '変更') AS n_chg, SUM(kind = '取り下げ') AS n_drop
                       FROM kdiff WHERE (kijun_name = ? OR prev_name = ?) AND month = (SELECT MAX(month) FROM kdiff)""",
                    (name, name)).fetchone()
    return r if r and r["month"] else None


def _loc(path: str, lastmod: str | None = None) -> str:
    lm = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
    return f"<url><loc>{SITE_URL}{path}</loc>{lm}</url>"


# 載っている医療機関が1〜2件だけの一覧ページ（市区町村・歯科の届出・区分）は、同じ形の薄いページとして
# noindex にしてサイトマップからも外す（2026年11月のコアアップデートの後、検索の表示がほぼ0になったため）
THIN_LIST_MIN = 3
# 施設基準×都道府県のページは、載っている医療機関が10件以上のものだけを検索に出す（2026年12月7日。
# ひな形から大量に作ったページを減らし、ここにしかない情報のあるページに評価を集めるため）
INDEX_KIJUN_PREF_MIN = 10

# 中身の薄い医療機関ページ（届出3種類以下で、病床機能報告・診療時間も無い）。noindex にしてサイトマップからも外す
THIN_SQL = ("f.n_kijun <= 3 AND {byosho} NOT EXISTS (SELECT 1 FROM navi n WHERE n.facility_id = f.id)")
# 検索に出す医療機関ページは病院だけ（2026年12月7日、ユーザー判断）。診療所・歯科・薬局の個別ページは、
# 名簿と医療情報ネットの内容で他のサイトにもある情報のため noindex（ページは残し、サイト内からは使える）
INDEX_FAC_SQL = ("f.ftype = '病院' AND NOT (" + THIN_SQL.format(byosho="COALESCE(f.byosho_code, '') = '' AND") + ")")

templates.env.globals.update(index_kijun_pref_min=INDEX_KIJUN_PREF_MIN)


def _lastmods(con, table: str = "prefs") -> tuple[dict, str]:
    """サイトマップの lastmod：都道府県ごとに名簿を取り込んだ日（prefs.used_on）と、その最も新しい日。"""
    try:
        m = {r[0]: r[1] for r in con.execute(f"SELECT code, used_on FROM {table}") if r[1]}
    except sqlite3.Error:
        m = {}
    return m, max(m.values(), default="")


@app.get("/sitemap.xml")
def sitemap_index():
    with db() as con:
        n_fac = con.execute(f"SELECT COUNT(*) FROM facilities f WHERE {INDEX_FAC_SQL}").fetchone()[0]
        others = [K.base[1:] for K in ymod.KINDS if ymod._count(con, K)]
    names = ["static", "kijun"] + [f"facilities-{i}" for i in range(math.ceil(n_fac / SITEMAP_CHUNK))] + others
    items = "".join(f"<sitemap><loc>{SITE_URL}/sitemap-{n}.xml</loc></sitemap>" for n in names)
    return _xml(f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</sitemapindex>')


def _other_kind(part: str):
    """サイトマップの名前（yakkyoku・shika）から薬局・歯科の Kind を返す。個別のページは検索に出さないので載せない。"""
    for K in ymod.KINDS:
        if part == K.base[1:]:
            return K
    return None


@app.get("/sitemap-{part}.xml")
def sitemap_part(part: str):
    with db() as con:
        lm, lm_max = _lastmods(con)
        if part == "static":
            urls = [(p, None) for p in ["/guide"] + [f"/guide/{k}" for k in GUIDES] + [f"/guide/howto/{k}" for k in HOWTOS] + ["/method", "/about", "/operator", "/contact", "/privacy"]]
            cols = [(f"/column/{m}", c.get("updated") or c["date"]) for m, c in colmod.visible().items()]
            urls += cols + ([("/column", max(d for _, d in cols))] if len(cols) > 1 else [])   # 一覧は2本以上になってから
            urls += [(p, lm_max) for p in ["/", "/kijun", "/specialty", "/changes"]]
            for base, t in (("/changes", "kdiff"), ("/shika/changes", "d_kdiff"), ("/yakkyoku/changes", "y_kdiff")):
                if not cmod.has_table(con, t):
                    continue
                if base != "/changes":
                    urls.append((base, lm_max))
                else:   # 月ごとのまとめ（その月に比べた県の名簿の日付のうち最も新しいもの）
                    for m, codes in con.execute(f"SELECT month, GROUP_CONCAT(DISTINCT pref_code) FROM {t} GROUP BY month"):
                        urls.append((f"/changes/report/{m}", max((lm.get(c) or "" for c in codes.split(",")), default="") or None))
                for r in con.execute(f"SELECT DISTINCT pref_code FROM {t} ORDER BY pref_code"):
                    urls.append((f"{base}?pref={r[0]}", lm.get(r[0])))
            urls += [(f"/pref/{quote(p['name'])}", lm.get(p["code"])) for p in _prefs(con)]
            for r in con.execute(
                """SELECT p.code, p.name AS pref, f.city FROM facilities f JOIN prefs p ON p.code = f.pref_code
                   WHERE f.city IS NOT NULL GROUP BY f.pref_code, f.city HAVING COUNT(*) >= ?
                   ORDER BY f.pref_code, f.city""", (THIN_LIST_MIN,)):
                if r["city"]:
                    urls.append((city_url(r["pref"], r["city"]), lm.get(r["code"])))
            for r in con.execute(
                """SELECT DISTINCT p.code, p.name AS pref, f.area FROM facilities f
                   JOIN prefs p ON p.code = f.pref_code ORDER BY f.pref_code, f.area"""):
                if _valid_area(r["area"]):
                    urls.append((area_url(r["pref"], r["area"]), lm.get(r["code"])))
        elif part == "kijun":
            urls = [(kijun_url(r["name"]), lm_max) for r in con.execute("SELECT name FROM kijun")]
            urls += [
                (kijun_url(r["kname"], r["pname"]), lm.get(r["code"]))
                for r in con.execute(
                    """SELECT kj.name AS kname, p.name AS pname, p.code FROM kijun_pref kp
                       JOIN kijun kj ON kj.id = kp.kijun_id JOIN prefs p ON p.code = kp.pref_code
                       WHERE kp.n >= ?""", (INDEX_KIJUN_PREF_MIN,)
                )
            ]
            urls += [(kubun_url(r["kijun"], r["name"]), lm_max) for r in con.execute(
                """SELECT kj.name AS kijun, b.name FROM kubuns b JOIN kijun kj ON kj.id = b.kijun_id
                   WHERE b.n_facilities >= ?""", (THIN_LIST_MIN,))]
        elif (K := _other_kind(part)) is not None:
            klm, klm_max = _lastmods(con, K.t("prefs"))
            urls = [(K.base, klm_max)]
            urls += [(K.pref_url(r["name"]), klm.get(r["code"])) for r in con.execute(f"SELECT code, name FROM {K.t('prefs')} ORDER BY code")]
            # 市区町村のページは載せない（2026年12月17日から noindex。templates/y_city.html の注記）
            kmin = THIN_LIST_MIN if K.x == "d" else 0   # 歯科の名簿にまばらに載る医科の届出
            urls += [(K.kijun_url(r["name"]), klm_max) for r in con.execute(
                f"SELECT name FROM {K.t('kijun')} WHERE n_facilities >= ?", (kmin,))]
        elif part.startswith("facilities-") and part[11:].isdigit():
            i = int(part[11:])
            urls = [
                (facility_url(r["id"]), lm.get(r["pref_code"]))
                for r in con.execute(
                    f"""SELECT f.id, f.pref_code FROM facilities f WHERE {INDEX_FAC_SQL}
                        ORDER BY f.id LIMIT ? OFFSET ?""", (SITEMAP_CHUNK, i * SITEMAP_CHUNK))
            ]
            if not urls:
                raise HTTPException(404)
        else:
            raise HTTPException(404)
    body = "".join(_loc(p, d) for p, d in urls)
    return _xml(f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>')


@app.exception_handler(404)
def not_found(request: Request, exc):
    return render(request, "404.html", status_code=404)


# ページのひな形は起動時に全部読み込み、動いている間は読み直さない（手元で直した時は再起動する）。
# サーバーの更新（deploy/update.sh）は、ファイルを新しくする → データを作り直す（数分） → 再起動、の順に進む。その間に古いプログラムが
# 新しいひな形を読むと、知らない変数でエラーになる（2026年12月30日、トップと新規届出のページが数分間500になった）
templates.env.auto_reload = False
for _name in templates.env.list_templates(extensions=["html"]):
    templates.env.get_template(_name)
from . import facility_pdf as _pdf, kubun_req as _kreq  # noqa: E402,F401  使う時に読むプログラムも、同じ理由で先に読んでおく
