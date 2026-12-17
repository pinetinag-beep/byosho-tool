"""施設基準届出データ（shisetsu_kijun_cache.parquet）を検索サイト用のSQLiteに変換する。

月1回の更新の流れ:
  1. ユーザーが各地方厚生局の最新ファイルを shisetsu_raw/ に置いてpush
  2. リポジトリ直下で build_shisetsu_kijun.py --dir shisetsu_raw/ → shisetsu_kijun_cache.parquet を更新
  3. このスクリプトで kijun_web/data/kijun.sqlite を作り直す（サーバー上で実行）

    python kijun_web/build_db.py

作り直したDBは一時ファイルに書いてから置き換えるので、稼働中のサイトが
書き込み途中のDBを読むことはない。直前のDBは kijun.prev.sqlite として残す
（翌月以降「今月の新規届出・取り下げ」を出すための比較元にする予定）。
"""
from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

try:  # kijun_web.build_db として読まれる場合と、python kijun_web/build_db.py で動かす場合の両方
    from .sources import BUREAU_OF_PREF
    from . import dpc_topics, gaiji
except ImportError:
    from sources import BUREAU_OF_PREF
    import dpc_topics, gaiji

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / "shisetsu_kijun_cache.parquet"
BYOSHO = ROOT / "data_cache.parquet"
WARDS = ROOT / "ward_cache.parquet"
BYOSHO_PLAN = ROOT / "byosho_plan_cache.parquet"   # 病棟ごとの翌年の予定・休棟中・稼動0床の理由（build_byosho_plan.py）
BYOSHO_ROLE = ROOT / "byosho_role_cache.parquet"   # 病院票の救急の認定・告示、特定機能病院・地域医療支援病院の承認（build_byosho_role.py）
WARD_DETAIL = ROOT / "byosho_ward_detail_cache.parquet"   # 病棟ごとの職員数・診療科・建物・必要度・リハビリ（build_byosho_ward_detail.py）
SURGERY = ROOT / "surgery_cache.parquet"   # 病床機能報告の様式2（手術）。報告年度は病床機能報告と同じラベル
FETCHED = ROOT / "shisetsu_raw" / "fetched.json"
GAIRAI = ROOT / "gairai_form1_annual.parquet"
GAIRAI2 = ROOT / "gairai_form2.parquet"
DPC_HOSP = ROOT / "dpc_hospitals.parquet"
DPC_MATCH = ROOT / "dpc_match.parquet"
DPC_PROC = ROOT / "dpc_procedure_stats.parquet"
DPC_MDC = ROOT / "dpc_mdc_cases.parquet"
DPC_DIS = ROOT / "dpc_disease_cache.parquet"   # 疾患別手術別集計（病院×病気×手術の区分。build_dpc_disease.py）
DPC_TREE = ROOT / "dpc_tree_cache.parquet"     # 電子点数表の手術の区分とKコード（同）
DPC_ICD = ROOT / "dpc_icd_cache.parquet"       # 電子点数表の病気（上6桁）に入るICD-10の病名（同）
GAIRAI = ROOT / "gairai_form1_annual.parquet"   # 市区町村→二次医療圏の対応に使う（外来機能報告）
ABBR = HERE / "abbr_order.json"                 # 受理記号の分類と並び順（make_abbr_order.py が作る）
OUT = HERE / "data" / "kijun.sqlite"
YAKKYOKU = ROOT / "yakkyoku_cache.parquet"                  # 薬局の届出（build_yakkyoku.py が作る）
YAKKYOKU_FETCHED = ROOT / "shisetsu_raw_yakkyoku" / "fetched.json"
SHIKA = ROOT / "shika_cache.parquet"                        # 歯科の届出（build_shika.py が作る）
SHIKA_FETCHED = ROOT / "shisetsu_raw_shika" / "fetched.json"
KDIFF = ROOT / "kijun_diff.parquet"                         # 毎月の新規届出・取り下げ（build_kijun_diff.py が作る）
KDIFF_SHIKA = ROOT / "kijun_diff_shika.parquet"             # 同・歯科（build_kijun_diff.py --kind 歯科）
NAVI = ROOT / "navi_cache.parquet"                          # 診療科・診療時間（医療情報ネット。build_navi.py が作る）
KDIFF_YAKKYOKU = ROOT / "kijun_diff_yakkyoku.parquet"       # 同・薬局（build_kijun_diff.py --kind 薬局）

# 検索フォームで届出項目を並べる区分（略称一覧の見出しと同じ順）
SECTION_ORDER = ["基本診療料", "特掲診療料", "入院時食事療養", "その他の届出", "先進医療"]
AREA_UNKNOWN = "（二次医療圏不明）"

# 政令指定都市は区まで含めて市区町村とする（外来機能報告の市区町村名称と同じ単位）
_SEIREI = ("札幌市 仙台市 さいたま市 千葉市 横浜市 川崎市 相模原市 新潟市 静岡市 浜松市 名古屋市 "
           "京都市 大阪市 堺市 神戸市 岡山市 広島市 北九州市 福岡市 熊本市").split()

# 区分（急性期一般入院料１など）が公表されていない届出（関東信越・近畿・北海道が届出項目別の名簿で埋まり、
# 2026年11月時点では全国で数件）は、病床機能報告の病棟ごとの入院基本料から、届出名称ごとに参考値として補う
# （Streamlit版の病院ページと同じ対応）。
# 精神病棟・結核病棟・有床診療所は病床機能報告に無いため補えない。
KUBUN_REF_KEYWORDS = {
    "一般病棟入院基本料": ["急性期一般入院料", "地域一般入院料", "一般病棟特別入院基本料"],
    "療養病棟入院基本料": ["療養病棟入院料", "療養病棟特別入院基本料"],
    "障害者施設等入院基本料": ["障害者施設等"],
    "特定機能病院入院基本料": ["特定機能病院"],
    "専門病院入院基本料": ["専門病院"],
}

_ERAS = {"明治": 1867, "大正": 1911, "昭和": 1925, "平成": 1988, "令和": 2018}
_WAREKI = re.compile(r"(明治|大正|昭和|平成|令和)\s*(元|\d+)\s*年\s*(\d+)\s*月\s*(\d+)\s*日")

# build_gakkai_nintei.py の _normalize と同じ考え方（法人格プレフィックス除去＋正規化）。
# あちらはPDF解析用ライブラリを読み込むため、サーバーで動かすこのスクリプトには写して持つ。
_LEGAL_PREFIXES = [
    "独立行政法人国立病院機構", "国家公務員共済組合連合会", "地方独立行政法人",
    "社会医療法人財団", "社会医療法人", "国立大学法人", "公立大学法人",
    "医療法人社団", "医療法人財団", "公益財団法人", "一般財団法人",
    "公益社団法人", "一般社団法人", "社会福祉法人", "特定医療法人", "医療法人",
    "学校法人", "宗教法人",
]

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE prefs (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, as_of TEXT, as_of_label TEXT,
    n_facilities INTEGER, n_filings INTEGER,
    bureau TEXT, bureau_page TEXT, bureau_url TEXT,  -- 出典（管轄の厚生局・名簿のページの名前・URL）
    used_on TEXT, used_on_label TEXT                  -- 出典の「利用した日」（名簿を取った日）
);
CREATE TABLE facilities (
    id TEXT PRIMARY KEY,          -- 都道府県コード(2桁)+医療機関番号(7桁)
    pref_code TEXT NOT NULL, pref_name TEXT NOT NULL, code TEXT NOT NULL,
    name TEXT NOT NULL, name_search TEXT NOT NULL,
    address TEXT, address_search TEXT,
    ftype TEXT, n_kijun INTEGER,
    byosho_name TEXT,             -- 病床機能報告側の医療機関名（Streamlit版へのリンク用、突合できた場合のみ）
    byosho_code TEXT,             -- 病床機能報告の医療機関コード（同上）
    city TEXT,                    -- 住所から取った市区町村（政令市は区まで）
    area TEXT                     -- 二次医療圏（外来機能報告の市区町村との対応から）
);
CREATE TABLE areas (              -- 検索フォームの 都道府県→二次医療圏→市区町村
    pref_code TEXT NOT NULL, area TEXT NOT NULL, area_order INTEGER, city TEXT NOT NULL,
    city_order TEXT, n INTEGER
);
CREATE TABLE items (              -- 検索フォームの届出項目（届出名称×受理記号。同じ名称で記号が違う＝外来/入院など）
    id INTEGER PRIMARY KEY, kijun_id INTEGER NOT NULL, symbol TEXT NOT NULL,
    section TEXT NOT NULL, sort_key REAL NOT NULL, n_facilities INTEGER
);
CREATE TABLE kijun (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, name_search TEXT NOT NULL,
    symbol TEXT, n_facilities INTEGER
);
CREATE TABLE filings (
    facility_id TEXT NOT NULL, kijun_id INTEGER NOT NULL,
    symbol TEXT, juri_no TEXT, start_date TEXT, start_raw TEXT,
    byoto TEXT, byosho_kubun TEXT, n_byoto TEXT, n_byosho TEXT, kubun TEXT, other TEXT,
    kubun_ref TEXT,               -- kubun が空のときだけ入る、病床機能報告からの参考値
    item_id INTEGER
);
CREATE TABLE kijun_pref (kijun_id INTEGER NOT NULL, pref_code TEXT NOT NULL, n INTEGER NOT NULL);
CREATE TABLE kubuns (             -- 入院基本料の区分（急性期一般入院料１など）。検索フォームで届出項目と同じように選べる
    id INTEGER PRIMARY KEY, kijun_id INTEGER NOT NULL, name TEXT NOT NULL, search TEXT NOT NULL,
    n_facilities INTEGER, n_ref INTEGER
);
CREATE TABLE fac_kubun (          -- 医療機関×区分。ref=1 は病床機能報告からの参考値だけで分かったもの
    facility_id TEXT NOT NULL, kubun_id INTEGER NOT NULL, ref INTEGER NOT NULL,
    start_date TEXT               -- 参考値のもとになった届出の算定開始日（出し直されたかの注意書き用）
);
"""

INDEXES = """
CREATE INDEX ix_fac_pref ON facilities(pref_code, ftype);
CREATE INDEX ix_fil_fac ON filings(facility_id);
CREATE INDEX ix_fil_kijun ON filings(kijun_id, facility_id);
CREATE INDEX ix_fil_item ON filings(item_id, facility_id);
CREATE INDEX ix_fac_area ON facilities(pref_code, area, city);
CREATE INDEX ix_areas ON areas(pref_code);
CREATE INDEX ix_kp ON kijun_pref(kijun_id, pref_code);
CREATE INDEX ix_fk ON fac_kubun(kubun_id, facility_id);
CREATE INDEX ix_fk_fac ON fac_kubun(facility_id);
"""


def _fix_gaiji(fac: pd.DataFrame, label: str) -> None:
    """名簿の名前・住所の外字（私用領域の文字）を漢字に置き換える（kijun_web/gaiji.py）。対応の分からない外字は〓にして、一覧を出す。"""
    unk = gaiji.unknown_in(fac["name"]) | gaiji.unknown_in(fac["address"])
    for c in ("name", "address"):
        fac[c] = fac[c].astype(str).map(gaiji.fix)
    if unk:
        print(f"  {label}：確かめられていない外字 {len(unk)}字（〓で表示）：" + " ".join(f"U+{ord(ch):04X}" for ch in sorted(unk)))


def search_key(s) -> str:
    """検索用の正規化（全角半角・ローマ数字Ⅰ/Ｉ等の表記ゆれを吸収し、空白を除いて小文字化）。
    app.py の検索語にも同じ関数を使うこと。"""
    if not isinstance(s, str):
        return ""
    return re.sub(r"[\s　]", "", unicodedata.normalize("NFKC", s)).lower()


def wareki_to_iso(s) -> str:
    """「令和 8年 6月 1日」→「2026-06-01」。読めなければ空文字。"""
    if not isinstance(s, str):
        return ""
    m = _WAREKI.search(unicodedata.normalize("NFKC", s))
    if not m:
        return ""
    era, y, mo, d = m.groups()
    year = _ERAS[era] + (1 if y == "元" else int(y))
    return f"{year:04d}-{int(mo):02d}-{int(d):02d}"


def as_of_key(s: str) -> tuple[str, str]:
    """データの時点（年月列）を (並べ替え用キー, 表示用ラベル) にする。

    全件スナップショット由来は「2026-05」、差分PDFで更新した県は
    「令和8年6月29日」（差分の公表日）という別の書式で入っている。
    """
    s = str(s or "").strip()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", s)
    if m:
        return f"{m[1]}-{int(m[2]):02d}", f"{m[1]}年{int(m[2])}月"
    iso = wareki_to_iso(s)
    if iso:
        y, mo, d = iso.split("-")
        return iso, f"{y}年{int(mo)}月{int(d)}日"
    return "", s


def _normalize_hospital(name) -> str:
    if not isinstance(name, str):
        return ""
    name = unicodedata.normalize("NFKC", name).strip()
    for prefix in _LEGAL_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return re.sub(r"[\s　]", "", name).lower()


def _byosho_link(fac: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """病院・有床診療所を病床機能報告に突合し、(医療機関コード, 最新年度の医療機関名) を返す
    （Streamlit版の病院ページへのリンクと、区分の参考値に使う）。

    完全一致 → 同一都道府県内のサフィックス一致（4文字以上同士）の順。
    学会認定施設の突合（build_gakkai_nintei.py）と同じ方式。
    """
    if not BYOSHO.exists():
        none = pd.Series([None] * len(fac), index=fac.index)
        return none, none
    bd = pd.read_parquet(BYOSHO, columns=["都道府県名", "医療機関名", "医療機関コード", "報告年度"])
    bd["医療機関コード"] = bd["医療機関コード"].astype(str)
    bd = bd.sort_values("報告年度")
    latest_name = bd.groupby("医療機関コード")["医療機関名"].last()
    exact, by_pref = {}, {}
    for pref, name, code in bd[["都道府県名", "医療機関名", "医療機関コード"]].drop_duplicates().itertuples(index=False):
        norm = _normalize_hospital(name)
        exact[(pref, norm)] = code
        by_pref.setdefault(pref, []).append((norm, code))

    def match(pref, name, ftype):
        if ftype not in ("病院", "有床診療所"):
            return None
        norm = _normalize_hospital(name)
        code = exact.get((pref, norm))
        if code is None and len(norm) >= 4:
            for cand, c in by_pref.get(pref, []):
                if len(cand) >= 4 and (cand.endswith(norm) or norm.endswith(cand)):
                    code = c
                    break
        return code

    # 外来機能報告には厚生局の医療機関コード（医科、10桁＝都道府県2桁＋「1」＋医療機関番号7桁）と
    # 病床機能報告と同じオープンデータの医療機関コードが両方載っているので、まずそれでつなぐ
    # （名前の突合だと「宇都宮病院」同士など別の病院につながることがあった。2026年11月に31件見つかった）
    by_code = {k: v for k, v in _gairai_codes().items() if v in latest_name.index}
    # つなぎ方の確かさの順（コード → 名前の完全一致 → 名前の後ろの一致）。名前によるつなぎは、
    # 確かさが上のつなぎで使われたコードや、同じ確かさで複数の医療機関が取り合うコードには使わない
    # （「南埼玉病院」が「国立病院機構埼玉病院」に、同じ県の別の「佐藤病院」同士がつながるなど、2026年11月に21件あった）
    tiers = [{}, {}, {}]
    for idx, fid, p, n, t in fac[["facility_id", "pref_name", "name", "ftype"]].itertuples(name=None):
        if fid in by_code:
            tiers[0][idx] = by_code[fid]
        elif t in ("病院", "有床診療所") and (c := exact.get((p, _normalize_hospital(n)))):
            tiers[1][idx] = c
        elif (c := match(p, n, t)):
            tiers[2][idx] = c
    firm = dict(tiers[0])
    for tier in tiers[1:]:
        taken = set(firm.values())
        cnt = pd.Series(list(tier.values())).value_counts() if tier else pd.Series(dtype=int)
        firm.update({i: c for i, c in tier.items() if c not in taken and cnt.get(c, 0) == 1})
    codes = pd.Series([firm.get(i) for i in fac.index], index=fac.index, dtype=object)
    return codes, codes.map(latest_name)


def _gairai_codes() -> dict[str, str]:
    """外来機能報告の (厚生局の医療機関番号から作る facility_id) → オープンデータの医療機関コード（病床機能報告の形）。"""
    if not GAIRAI.exists():
        return {}
    a = pd.read_parquet(GAIRAI, columns=["報告年度", "医療機関コード（医科）", "オープンデータ\n医療機関コード"])
    a = a.dropna().sort_values("報告年度")
    ika = a["医療機関コード（医科）"].astype(str)
    a = a[ika.str.len() == 10]
    ika = a["医療機関コード（医科）"].astype(str)
    fid = ika.str[:2] + ika.str[3:]
    od = a["オープンデータ\n医療機関コード"].astype(str).str.zfill(10).str.lstrip("0")
    return dict(zip(fid, od))


def _kubun_ref() -> tuple[dict[tuple[str, str], str], int | None]:
    """病床機能報告（最新年度）の病棟ごとの入院基本料から、(医療機関コード, 受理届出名称) → 区分 の参考値を作る。
    病棟によって区分が違う病院は「・」で連結する。2つ目の戻り値は報告年度。"""
    if not WARDS.exists():
        return {}, None
    w = pd.read_parquet(WARDS, columns=["医療機関コード", "入院基本料", "報告年度"])
    year = int(w["報告年度"].max())
    w = w[w["報告年度"] == year]
    ref: dict[tuple[str, str], str] = {}
    for code, g in w.groupby(w["医療機関コード"].astype(str)):
        vals = {str(v) for v in g["入院基本料"].dropna().unique()}
        for kijun, kws in KUBUN_REF_KEYWORDS.items():
            hit = sorted(v for v in vals if any(k in v for k in kws))
            if hit:
                ref[(code, kijun)] = "・".join(hit)
    # 病床機能報告は各年度7月1日時点の病棟の状況を報告するもの
    return ref, year


def kubun_prefix(kijun: str) -> str:
    """病床機能報告の入院基本料名に付いている、届出名称由来の頭の部分（「療養病棟」「障害者施設等」など）。"""
    return kijun.removesuffix("入院基本料")


_ZEN_DIGITS = str.maketrans("0123456789", "０１２３４５６７８９")


def ref_to_kubun(kijun: str, ref: str) -> list[str]:
    """病床機能報告の入院基本料名（参考値）を、厚生局の「区分」欄と同じ書き方にそろえる。
    例: 療養病棟入院料１ → 入院料１、障害者施設等10対１入院基本料 → １０対１入院基本料、
        一般病棟特別入院基本料 → 特別入院基本料。病棟ごとに違う病院は「・」で連結されているので分ける。"""
    pre = kubun_prefix(kijun)
    out = []
    for v in ref.split("・"):
        v = v.strip()
        if pre and v.startswith(pre) and len(v) > len(pre):
            v = v[len(pre):]
        if v:
            out.append(v.translate(_ZEN_DIGITS))
    return out


def _build_kubuns(con) -> int:
    """届出の区分（公式の kubun と、参考値の kubun_ref）から、検索用の区分一覧と 医療機関×区分 を作る。
    公式と参考の両方で分かる施設は公式（ref=0）を優先する。"""
    names = dict(con.execute("SELECT id, name FROM kijun"))
    # 区分欄は入院基本料の届出にだけ意味がある（ごく一部、加算の届出に入院基本料の区分が紛れ込んでいる）
    names = {k: v for k, v in names.items() if v.endswith("入院基本料")}
    fk: dict[tuple[str, int, str], list] = {}   # (facility, kijun, 区分) → [ref, start_date]
    for fid, kid, kb, kref, sd in con.execute(
        "SELECT facility_id, kijun_id, kubun, kubun_ref, start_date FROM filings WHERE kubun != '' OR kubun_ref != ''"
    ):
        if kid not in names:
            continue
        if kb:
            fk[(fid, kid, kb.strip().translate(_ZEN_DIGITS))] = [0, None]
        else:
            for v in ref_to_kubun(names[kid], kref):
                cur = fk.get((fid, kid, v))
                if cur is None:
                    fk[(fid, kid, v)] = [1, sd or ""]
                elif cur[0] == 1 and (sd or "") > cur[1]:
                    cur[1] = sd or ""
    keys = sorted({(kid, v) for _, kid, v in fk}, key=lambda x: (x[0], x[1]))
    kb_id = {k: i + 1 for i, k in enumerate(keys)}
    n_fac: dict[int, int] = {}
    n_ref: dict[int, int] = {}
    rows = []
    for (fid, kid, v), (ref, sd) in fk.items():
        i = kb_id[(kid, v)]
        n_fac[i] = n_fac.get(i, 0) + 1
        n_ref[i] = n_ref.get(i, 0) + ref
        rows.append((fid, i, ref, sd))
    con.executemany(
        "INSERT INTO kubuns VALUES (?,?,?,?,?,?)",
        [(i, kid, v, search_key(f"{names[kid]} {v} {kubun_prefix(names[kid])}{v}"), n_fac[i], n_ref[i])
         for (kid, v), i in kb_id.items()],
    )
    con.executemany("INSERT INTO fac_kubun VALUES (?,?,?,?)", rows)
    return len(keys)


def _place_key(s) -> str:
    """住所・市区町村名の照合用（全角半角・空白・「ヶ/ケ」の表記ゆれを吸収）。"""
    return re.sub(r"\s", "", unicodedata.normalize("NFKC", str(s))).replace("ヶ", "ケ")


def _city_from_address(addr: str) -> str | None:
    """外来機能報告に無い（＝報告対象の施設が無い）町村などは、住所の先頭から市区町村名を取り出す。"""
    for c in _SEIREI:
        if addr.startswith(c):
            m = re.match(re.escape(c) + r".+?区", addr)
            return m.group(0) if m else c
    m = re.match(r"(.+?郡)(.+?[町村])", addr)
    if m and not re.search(r"[市区]", m.group(2)):   # 「大和郡山市…」を郡と取り違えない
        return m.group(0)
    for c in ("四日市市", "廿日市市", "野々市市"):     # 名前の途中に「市」がある市
        if addr.startswith(c):
            return c
    m = re.match(r".+?[市区町村]", addr)
    return m.group(0) if m else None


def _city_area(fac: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
    """医療機関の住所から市区町村と二次医療圏を決める。

    二次医療圏は外来機能報告（最新年度）の「市区町村名称→二次医療圏名」の対応を使う（2026年10月で
    医療機関の98.8%が一致）。そこに無い町村は住所から市区町村名を取り出し、同じ郡の町村がすべて
    同じ二次医療圏なら郡から決める。決まらないものは「二次医療圏不明」にする。
    3つ目の戻り値は検索フォーム用の 都道府県×二次医療圏×市区町村 の一覧（並び順つき）。"""
    if GAIRAI.exists():
        g = pd.read_parquet(GAIRAI, columns=["都道府県コード", "二次医療圏コード", "二次医療圏名",
                                             "市区町村コード", "市区町村名称", "報告年度"])
        g = g[g["報告年度"] == g["報告年度"].max()].astype(str)
        g["pref"] = g["都道府県コード"].str.zfill(2)
        mode = lambda s: s.value_counts().index[0]
        tbl = (g.groupby(["pref", "市区町村名称"])
                .agg(area=("二次医療圏名", mode), area_code=("二次医療圏コード", mode), city_code=("市区町村コード", "min"))
                .reset_index())
    else:
        tbl = pd.DataFrame(columns=["pref", "市区町村名称", "area", "area_code", "city_code"])
    info = {(r.pref, r.市区町村名称): (r.area, r.area_code, r.city_code) for r in tbl.itertuples(index=False)}
    names: dict[str, list[tuple[str, str]]] = {}
    for p, c in zip(tbl["pref"], tbl["市区町村名称"]):
        names.setdefault(p, []).append((_place_key(c), c))
    for p in names:
        names[p].sort(key=lambda x: len(x[0]), reverse=True)
    area_code_of = {(p, a): ac for (p, _), (a, ac, _) in info.items()}

    def find(pref: str, addr: str) -> str | None:
        cands = names.get(pref, [])
        for key, name in cands:
            if addr.startswith(key) or ("郡" in key and addr.startswith(key.split("郡", 1)[1])):
                return name
        if "郡" in addr[:10]:   # 住所には郡があり、市区町村名称には郡が無い
            rest = addr.split("郡", 1)[1]
            for key, name in cands:
                if "郡" not in key and rest.startswith(key):
                    return name
        return None

    # 1巡目: 外来機能報告の市区町村名称と照合。外来機能報告の名称には郡が付かないので、
    # 照合できた施設の住所から「郡→二次医療圏」の対応も集めておく
    cities, areas, gun_areas = [], [], {}
    for pref, pname, address in fac[["pref_code", "pref_name", "address"]].itertuples(index=False):
        addr = _place_key(address or "")
        if addr.startswith(pname):        # 住所に都道府県名から書いてある施設がある
            addr = addr[len(pname):]
        city = find(pref, addr)
        if city:
            area = info[(pref, city)][0]
            if "郡" in addr[:10]:
                gun_areas.setdefault((pref, addr.split("郡", 1)[0] + "郡"), set()).add(area)
        else:
            city = _city_from_address(addr) or "（市区町村不明）"
            area = None
        cities.append(city)
        areas.append(area)
    # 2巡目: 照合できなかった町村は、同じ郡の町村がすべて同じ二次医療圏ならそれを使う
    for i, (pref, city) in enumerate(zip(fac["pref_code"], cities)):
        if areas[i] is None:
            same = gun_areas.get((pref, city.split("郡", 1)[0] + "郡"), set()) if "郡" in city else set()
            areas[i] = next(iter(same)) if len(same) == 1 else AREA_UNKNOWN
            if "郡" in city:   # 外来機能報告の書き方（郡を付けない）にそろえる
                cities[i] = city.split("郡", 1)[1]
    city_s = pd.Series(cities, index=fac.index)
    area_s = pd.Series(areas, index=fac.index)

    a = pd.DataFrame({"pref_code": fac["pref_code"], "area": area_s, "city": city_s})
    a = a.groupby(["pref_code", "area", "city"]).size().reset_index(name="n")
    a["area_order"] = [int(area_code_of.get((p, ar), 999999)) if str(area_code_of.get((p, ar), "")).isdigit()
                       else 999999 for p, ar in zip(a["pref_code"], a["area"])]
    a["city_order"] = [str(info.get((p, c), (None, None, "99999"))[2]) + c for p, c in zip(a["pref_code"], a["city"])]
    return city_s, area_s, a


def _items(head: pd.DataFrame) -> pd.DataFrame:
    """検索フォームの届出項目（届出名称×受理記号）を、略称一覧の分類・並び順で返す。

    略称一覧（abbr_order.json）に無い記号は、各医療機関の届出の並び順から位置を推定する。
    地方厚生局の名簿は1医療機関の届出を略称一覧と同じ順（基本診療料→特掲診療料…）で載せているので、
    直前に載っている「一覧にある記号」の位置＋0.5（無ければ直後の記号の位置−0.5）の中央値を使う。"""
    abbr = json.loads(ABBR.read_text(encoding="utf-8")) if ABBR.exists() else []
    known: dict[str, tuple[int, str]] = {}
    for i, a in enumerate(abbr):
        known.setdefault(_place_key(a["symbol"]), (i, a["section"]))
    sym = head["受理記号"]
    sym_cats = list(sym.cat.categories)
    cat_order = np.array([known.get(_place_key(s), (np.nan, None))[0] for s in sym_cats] + [np.nan], dtype=float)
    codes = sym.cat.codes.to_numpy()
    order = pd.Series(cat_order[codes])            # code -1（記号なし）は末尾の NaN を指す
    fid = head["facility_id"].cat.codes.to_numpy()
    prev = order.groupby(fid).ffill().groupby(fid).shift(1)
    nxt = order.groupby(fid).bfill().groupby(fid).shift(-1)
    est = order.fillna(prev + 0.5).fillna(nxt - 0.5)

    df = pd.DataFrame({"k": head["受理届出名称"].cat.codes.to_numpy(), "s": codes, "fid": fid, "est": est})
    it = df.groupby(["k", "s"]).agg(sort_key=("est", "median"), n_facilities=("fid", "nunique")).reset_index()
    k_cats = list(head["受理届出名称"].cat.categories)
    it["kijun"] = [k_cats[k] for k in it["k"]]
    it["symbol"] = [sym_cats[s] if s >= 0 else "" for s in it["s"]]

    anchors = sorted((o, sec) for o, sec in known.values())
    anchor_pos = [o for o, _ in anchors]

    def section_of(symbol: str, key: float) -> str:
        if _place_key(symbol) in known:
            return known[_place_key(symbol)][1]
        if pd.isna(key) or not anchors:
            return "その他の届出"
        i = bisect.bisect_right(anchor_pos, key) - 1
        return anchors[max(i, 0)][1]

    it["section"] = [section_of(s, k) for s, k in zip(it["symbol"], it["sort_key"])]
    it["sort_key"] = it["sort_key"].fillna(1e9)
    it["sec_order"] = it["section"].map({s: i for i, s in enumerate(SECTION_ORDER)}).fillna(len(SECTION_ORDER))
    it = it.sort_values(["sec_order", "sort_key", "symbol"]).reset_index(drop=True)
    it["id"] = it.index + 1
    # 品質確認用: 一覧にある記号同士で、名簿の並びが一覧の順と合っている割合
    known_rows = order.notna()
    it.attrs["order_agreement"] = float(((order >= prev) | prev.isna())[known_rows].mean()) if known_rows.any() else 0.0
    return it[["id", "kijun", "symbol", "section", "sort_key", "n_facilities"]]


# 病院ページに出す病床機能報告（厚生労働省）。医療機関コードは10桁にそろえる（元データは9桁・10桁が混在）
BYOSHO_HOSP_COLS = [
    "報告年度", "医療機関コード", "医療機関名",
    "高度急性期_許可病床数", "急性期_許可病床数", "回復期_許可病床数", "慢性期_許可病床数", "合計_許可病床数",
    "合計_在棟延べ数",
    "常勤医師数", "非常勤医師数", "常勤看護師数", "非常勤看護師数",
    "常勤理学療法士数", "常勤作業療法士数", "常勤言語聴覚士数", "常勤薬剤師数",
    "常勤診療放射線技師数", "常勤臨床検査技師数",
    "CT台数", "CT_64列以上", "CT_16〜64列", "CT_16列未満", "MRI台数", "MRI_3T以上", "MRI_1.5〜3T", "MRI_1.5T未満",
    "血管連続撮影装置台数", "SPECT台数", "マンモグラフィ台数", "PET台数", "PETCT台数", "PETMRI台数",
    "ガンマナイフ台数", "サイバーナイフ台数", "IMRT台数", "内視鏡手術支援機器台数", "救急搬送件数",
]
BYOSHO_WARD_COLS = ["報告年度", "医療機関コード", "機能区分", "入院基本料", "許可病床数", "在棟延べ数",
                    "救急入院患者数", "家庭退院数", "他院転院数", "施設入所数", "死亡退院数", "分娩件数"]
# 様式2（手術）。-1 は年間10件以下で「＊」と公表されたもの
SURG_COLS = ["手術総数", "全身麻酔手術数", "人工心肺手術数", "胸腔鏡下手術数", "腹腔鏡下手術数", "悪性腫瘍手術数",
             "脳血管内手術数", "ロボット支援手術数"]
SURG_ORGANS = ["皮膚・皮下組織", "筋骨格系・四肢・体幹", "神経系・頭蓋", "眼", "耳鼻咽喉", "顔面・口腔・頸部", "胸部",
               "心・脈管", "腹部", "尿路系・副腎", "性器", "歯科"]


# 病棟の職員の偏差値（同じ入院料の全国の病棟と比べた位置）。計算方法は /method#ward-score に書いている
WARD_PROFS = ["ns", "jn", "ah", "mw", "pt", "ot", "st", "ph", "ce", "rd"]
WARD_SCORE_MIN_N = 30   # 比べる病棟がこれより少ない入院料は出さない


def _ward_scores(wd: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """病棟の職員（常勤＋非常勤の常勤換算）の許可病床100床あたりを、同じ入院料の病棟の中で偏差値にする。
    外れ値（誤記らしい値や、救急外来の職員を含めた小さい病棟）に引っ張られないよう、平均・標準偏差の代わりに
    中央値と四分位範囲（÷1.349で正規分布の標準偏差にそろえる）を使う：偏差値＝50＋10×（値−中央値）÷（四分位範囲÷1.349）。
    比べる病棟は、休棟中・許可病床0床・入院料が空欄・看護師と准看護師が0人・在棟患者延べ数が0の病棟を除いたもの。
    中央値が0、または四分位範囲が0の職種（病棟に置かないことが多い職種）は出さない。"""
    yr = wd["year"].max()
    ok = ((wd["year"] == yr) & (wd["beds"] > 0) & ~wd["func"].astype(str).str.startswith("休棟")
          & (wd["fee"].astype(str) != "")
          & ((wd["ns_f"].fillna(0) + wd["ns_p"].fillna(0) + wd["jn_f"].fillna(0) + wd["jn_p"].fillna(0)) > 0)
          & (wd["days"].fillna(0) > 0))
    stats = []
    for k in WARD_PROFS:
        wd[f"z_{k}"] = None
    for fee, idx in wd[ok].groupby("fee").groups.items():
        if len(idx) < WARD_SCORE_MIN_N:
            continue
        x = wd.loc[idx]
        for k in WARD_PROFS:
            per = (x[f"{k}_f"].fillna(0) + x[f"{k}_p"].fillna(0)) / x["beds"] * 100
            q1, med, q3 = per.quantile([0.25, 0.5, 0.75])
            scale = (q3 - q1) / 1.349
            if med <= 0 or scale <= 0:
                continue
            wd.loc[idx, f"z_{k}"] = (50 + 10 * (per - med) / scale).round(1)
            stats.append({"fee": fee, "prof": k, "n": len(idx), "median": round(med, 1),
                          "q1": round(q1, 1), "q3": round(q3, 1)})
    for k in WARD_PROFS:
        wd[f"z_{k}"] = pd.to_numeric(wd[f"z_{k}"])
    return wd, pd.DataFrame(stats, columns=["fee", "prof", "n", "median", "q1", "q3"])


def _build_byosho(con) -> int:
    """病床機能報告（病院単位・病棟単位）を医療機関コード10桁で引けるようにして入れる。"""
    if not BYOSHO.exists():
        return 0
    cols = [c for c in BYOSHO_HOSP_COLS if c in pq.read_schema(BYOSHO).names]
    h = pd.read_parquet(BYOSHO, columns=cols)
    h["code"] = h["医療機関コード"].astype(str).str.zfill(10)
    h = h.drop(columns=["医療機関コード"]).rename(columns={"報告年度": "year", "医療機関名": "name"})
    h.to_sql("byosho_hosp", con, index=False)
    if WARDS.exists():
        w = pd.read_parquet(WARDS, columns=BYOSHO_WARD_COLS)
        w["code"] = w["医療機関コード"].astype(str).str.zfill(10)
        w = w.drop(columns=["医療機関コード"]).rename(columns={"報告年度": "year"})
        w.to_sql("byosho_ward", con, index=False)
        con.execute("CREATE INDEX ix_bw ON byosho_ward(code, year)")
    if BYOSHO_PLAN.exists():
        bp = pd.read_parquet(BYOSHO_PLAN)
        bp.to_sql("byosho_plan", con, index=False)
        con.execute("CREATE INDEX ix_bp ON byosho_plan(code)")
    if BYOSHO_ROLE.exists():
        pd.read_parquet(BYOSHO_ROLE).to_sql("byosho_role", con, index=False)
        con.execute("CREATE INDEX ix_br ON byosho_role(code, year)")
    if WARD_DETAIL.exists():
        wd = pd.read_parquet(WARD_DETAIL)
        for c in wd.columns:
            if isinstance(wd[c].dtype, pd.CategoricalDtype):
                wd[c] = wd[c].astype(str)
        wd, ws = _ward_scores(wd)
        wd.to_sql("byosho_wdetail", con, index=False)
        con.execute("CREATE INDEX ix_bwd ON byosho_wdetail(code, year)")
        ws.to_sql("ward_stats", con, index=False)
        con.execute("CREATE INDEX ix_ws ON ward_stats(fee, prof)")
    if SURGERY.exists():
        names = pq.read_schema(SURGERY).names
        cols = [c for c in SURG_COLS + [f"{k}_{o}" for o in SURG_ORGANS for k in ("手術", "全麻")] if c in names]
        sg = pd.read_parquet(SURGERY, columns=["報告年度", "医療機関コード"] + cols)
        sg["code"] = sg["医療機関コード"].astype(str).str.zfill(10)
        sg = sg.drop(columns=["医療機関コード"]).rename(columns={"報告年度": "year"})
        sg = sg.drop_duplicates(["code", "year"], keep=False)   # 同じ年度に同じコードが2行あるものは取り違えを避けて入れない
        sg.to_sql("byosho_surg", con, index=False)
        con.execute("CREATE INDEX ix_bs ON byosho_surg(code, year)")
    con.execute("CREATE INDEX ix_bh ON byosho_hosp(code, year)")
    return len(h)


GAIRAI_COLS = {  # 外来機能報告（様式1・年間）の列 → DBの列
    "設置主体": "owner", "病診区分": "kind",
    "初診患者数（年間）": "n_first", "紹介患者数（年間）": "n_referred", "逆紹介患者数（年間）": "n_back",
    "紹介率（年間）": "referral_rate", "逆紹介率（年間）": "back_rate", "救急車の受入件数（年間）": "ambulance",
}


def _build_gairai(con) -> int:
    """外来機能報告を、厚生局の医療機関コード（医科）から作る facility_id で引けるようにして入れる
    （病院だけでなく診療所も対象。名前の突合は使わない）。"""
    if not GAIRAI.exists():
        return 0
    a = pd.read_parquet(GAIRAI, columns=["報告年度", "医療機関コード（医科）"] + list(GAIRAI_COLS))
    a = a.dropna(subset=["医療機関コード（医科）"])
    ika = a["医療機関コード（医科）"].astype(str)
    a = a[ika.str.len() == 10].copy()
    ika = a["医療機関コード（医科）"].astype(str)
    a["facility_id"] = ika.str[:2] + ika.str[3:]
    a["ika"] = ika
    a = a.rename(columns={"報告年度": "year", **GAIRAI_COLS}).drop(columns=["医療機関コード（医科）"])
    for c in ["n_first", "n_referred", "n_back", "referral_rate", "back_rate", "ambulance"]:
        a[c] = pd.to_numeric(a[c], errors="coerce")  # 「*」（10件以下で非公表）は空にする
    if GAIRAI2.exists():
        # 紹介受診重点外来（令和4年度は「医療資源を重点的に活用する外来」という名前）の患者割合。報告月0が年間
        cols = ["紹介受診重点外来の患者割合", "紹介受診重点外来の患者割合__1",
                "医療資源を重点的に活用する患者割合", "医療資源を重点的に活用する患者割合__1"]
        b = pd.read_parquet(GAIRAI2, columns=["報告年度", "医療機関コード（医科）", "報告月"] + cols)
        b = b[b["報告月"].astype(str) == "0"].copy()
        num = {c: pd.to_numeric(b[c], errors="coerce") for c in cols}
        b["focus_first"] = num[cols[0]].fillna(num[cols[2]])
        b["focus_re"] = num[cols[1]].fillna(num[cols[3]])
        b = b.rename(columns={"報告年度": "year", "医療機関コード（医科）": "ika"})[["year", "ika", "focus_first", "focus_re"]]
        b["ika"] = b["ika"].astype(str)
        a = a.merge(b.drop_duplicates(["year", "ika"]), on=["year", "ika"], how="left")
    a = a.drop(columns=["ika"]).drop_duplicates(["facility_id", "year"])
    a.to_sql("gairai", con, index=False)
    con.execute("CREATE INDEX ix_ga ON gairai(facility_id, year)")
    return len(a)


def _build_hstats(con) -> int:
    """トップの条件表の「病床・設備・実績」で絞り込むための、医療機関ごとの最新の数字。
    病床機能報告・DPC・外来機能報告それぞれの最新年度の値だけを持つ（年度は meta に残し、画面に書く）。"""
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "byosho_hosp" not in have:
        return 0
    by = con.execute("SELECT MAX(year) FROM byosho_hosp").fetchone()[0]
    dy = con.execute("SELECT MAX(year) FROM dpc_hosp").fetchone()[0] if "dpc_hosp" in have else None
    gy = con.execute("SELECT MAX(year) FROM gairai WHERE n_first > 0").fetchone()[0] if "gairai" in have else None
    # 病棟部門の職員（病棟票。常勤＋非常勤の常勤換算）の病院ごとの合計と、許可病床100床あたりの数
    # （医療施設調査・病院報告の「100床当たり常勤換算従事者数」と同じ計算：常勤換算の人数÷病床数×100）
    # 職種はそれぞれ役割が違うので、まとめずに1職種1列にする
    wprofs = ["ns", "jn", "ah", "mw", "pt", "ot", "st", "ph", "ce", "rd"]
    wcols = ", ".join(f"wd.w_{k}" for k in wprofs) + ", wd.w_ns100, wd.w_ah100"
    wdet = (("(SELECT code, year, " + ", ".join(f"ROUND(SUM({k}_f + {k}_p), 1) AS w_{k}" for k in wprofs) + """,
                       CASE WHEN SUM(beds) > 0 THEN ROUND(SUM(ns_f + ns_p) * 100.0 / SUM(beds), 1) END AS w_ns100,
                       CASE WHEN SUM(beds) > 0 THEN ROUND(SUM(ah_f + ah_p) * 100.0 / SUM(beds), 1) END AS w_ah100
                FROM byosho_wdetail GROUP BY code, year)""") if "byosho_wdetail" in have else
            "(SELECT NULL AS code, NULL AS year, " + ", ".join(f"NULL AS w_{k}" for k in wprofs) + ", NULL AS w_ns100, NULL AS w_ah100)")
    role = ("byosho_role" if "byosho_role" in have else
            "(SELECT NULL AS code, NULL AS year, NULL AS sanji, NULL AS niji, NULL AS kokuji, NULL AS tokutei, NULL AS chiiki)")
    surg = ("byosho_surg" if "byosho_surg" in have else
            "(SELECT NULL AS code, NULL AS year, NULL AS 手術総数, NULL AS 全身麻酔手術数, NULL AS ロボット支援手術数)")
    # DPCの主要診断群（MDC01〜18）ごとの手術ありの退院患者数（dm01〜dm18）。
    # 「－」（10件未満または0件）は値なしのまま（0にしない）
    dms = [f"{i:02d}" for i in range(1, 19)]
    mdc_cols = ", ".join(f"m.dm{i} AS dm{i}" for i in dms)
    mdc = (("(SELECT facility_id, " + ", ".join(f"MAX(CASE WHEN mdc = 'MDC{i}' THEN n_surg END) AS dm{i}" for i in dms)
            + f" FROM dpc_mdc WHERE year = {int(dy)} GROUP BY facility_id)") if "dpc_mdc" in have and dy else
           "(SELECT NULL AS facility_id, " + ", ".join(f"NULL AS dm{i}" for i in dms) + ")")
    tcols = [col for _, col, _, _ in dpc_topics.TOPIC_COLS]
    topic_cols = ", ".join(f"t.{c} AS {c}" for c in tcols)
    topic = ("dpc_topic" if "dpc_topic" in have else
             "(SELECT NULL AS facility_id, " + ", ".join(f"NULL AS {c}" for c in tcols) + ")")
    dpch = ("dpc_hosp" if "dpc_hosp" in have else
            "(SELECT NULL AS facility_id, NULL AS year, " + ", ".join(f'NULL AS "{c}"' for c in DPC_PROC_COLS) + ")")
    con.execute(f"""
        CREATE TABLE hstats AS
        SELECT f.id AS facility_id,
               b."合計_許可病床数" AS beds,
               b."高度急性期_許可病床数" AS b_hk, b."急性期_許可病床数" AS b_ak,
               b."回復期_許可病床数" AS b_kf, b."慢性期_許可病床数" AS b_mk,
               b."CT台数" AS ct, b."CT_64列以上" AS ct64, b."MRI台数" AS mri, b."MRI_3T以上" AS mri3t,
               COALESCE(b."PET台数", 0) + COALESCE(b."PETCT台数", 0) + COALESCE(b."PETMRI台数", 0) AS pet,
               b."血管連続撮影装置台数" AS angio, b."内視鏡手術支援機器台数" AS robot, b."IMRT台数" AS imrt,
               b."救急搬送件数" AS amb,
               CASE WHEN b."合計_許可病床数" > 0 AND b."合計_在棟延べ数" > 0
                    THEN ROUND(b."合計_在棟延べ数" * 100.0 / (b."合計_許可病床数" * 365), 1) END AS occ,
               b."常勤医師数" AS doc, b."非常勤医師数" AS doc_p, b."常勤看護師数" AS nurse, b."非常勤看護師数" AS nurse_p,
               b."常勤診療放射線技師数" AS rt, b."常勤臨床検査技師数" AS mt,
               b."常勤薬剤師数" AS pharm, b."常勤理学療法士数" AS pt, b."常勤作業療法士数" AS ot, b."常勤言語聴覚士数" AS st,
               CASE WHEN s."手術総数" >= 0 THEN s."手術総数" END AS surg_total,
               CASE WHEN s."全身麻酔手術数" >= 0 THEN s."全身麻酔手術数" END AS surg_ga,
               CASE WHEN s."ロボット支援手術数" >= 0 THEN s."ロボット支援手術数" END AS surg_robot,
               {mdc_cols},
               w.births AS births, w.emerg AS emerg,
               {wcols},
               r.sanji AS r_sanji, r.niji AS r_niji, r.kokuji AS r_kokuji, r.tokutei AS r_tokutei, r.chiiki AS r_chiiki,
               d."件数_総数" AS dpc_total, d."件数_手術有" AS dpc_surg,
               d."件数_化学療法有" AS dpc_chemo, d."件数_放射線療法有" AS dpc_rad,
               d."件数_救急車搬送有" AS dpc_amb, d."件数_全身麻酔" AS dpc_ga,
               g.referral_rate AS referral, g.back_rate AS back_ref,
               {topic_cols}
        FROM facilities f
        LEFT JOIN byosho_hosp b ON b.code = substr('0000000000' || f.byosho_code, -10) AND b.year = ?
        LEFT JOIN {surg} s ON s.code = b.code AND s.year = b.year
        LEFT JOIN (SELECT code, year, SUM(救急入院患者数) AS emerg,
                          SUM(CASE WHEN 分娩件数 > 0 THEN 分娩件数 END) AS births
                   FROM byosho_ward GROUP BY code, year) w ON w.code = b.code AND w.year = b.year
        LEFT JOIN {wdet} wd ON wd.code = b.code AND wd.year = b.year
        LEFT JOIN {role} r ON r.code = b.code AND r.year = b.year
        LEFT JOIN {dpch} d ON d.facility_id = f.id AND d.year = ?
        LEFT JOIN gairai g ON g.facility_id = f.id AND g.year = ? AND g.n_first > 0
        LEFT JOIN {topic} t ON t.facility_id = f.id
        LEFT JOIN {mdc} m ON m.facility_id = f.id
        WHERE b.code IS NOT NULL OR d.facility_id IS NOT NULL""", (by, dy, gy))
    con.execute("CREATE UNIQUE INDEX ix_hs ON hstats(facility_id)")
    con.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)",
                    [("hstats_byosho_year", str(by or "")), ("hstats_dpc_year", str(dy or "")),
                     ("hstats_gairai_year", str(gy or ""))])
    return con.execute("SELECT COUNT(*) FROM hstats").fetchone()[0]


def _short_disease(name: str) -> str:
    """病気の名前の括弧書きを外した短い名前（「急性心筋梗塞（続発性合併症を含む。）、再発性心筋梗塞」→「急性心筋梗塞、再発性心筋梗塞」）"""
    t = re.sub(r"（[^）]*）", "", name or "").replace("\u3000", " ").strip()
    return re.sub(r"\s+", " ", t) or (name or "")


def _dpc_alt_names(year: int) -> dict[str, list[str]]:
    """病気（上6桁）→ 名前のほかに探せる病名：電子点数表のICD-10の病名と、dpc_topics.DIS_ALIASES のふだんの呼び方。
    その年度の電子点数表が無ければ、それより前で一番新しい版を使う"""
    if not DPC_ICD.exists():
        return {}
    icd = pd.read_parquet(DPC_ICD)
    ys = sorted(v for v in icd["年度"].unique() if v <= year) or sorted(icd["年度"].unique())
    icd = icd[icd["年度"] == ys[-1]]
    out: dict[str, list[str]] = {}
    for d6, nm in icd[["dpc6", "ICD名称"]].itertuples(index=False):
        if nm not in out.setdefault(d6, []):
            out[d6].append(nm)
    for alias, codes in dpc_topics.DIS_ALIASES.items():
        d6s = set()
        for code in [codes] if isinstance(codes, str) else codes:
            hit = {d6 for d6, c in icd[["dpc6", "ICDコード"]].itertuples(index=False)
                   if c.rstrip("$").startswith(code) or code.startswith(c.rstrip("$"))}
            if not hit:
                raise SystemExit(f"DIS_ALIASES：{alias}（{code}）が電子点数表のICDに無い")
            d6s |= hit
        for d6 in sorted(d6s):
            if alias not in out.setdefault(d6, []):
                out[d6].append(alias)
    return out


def _build_dpc_keys(con) -> int:
    """DPCで探せる項目（病気・治療・分野・まとめ）と、医療機関ごとの最新年度の退院患者数を1つの形で入れる。

    dpc_item     … 項目：key（URLの dx= の値）、kind（tx＝治療、grp＝まとめ、dis＝病気、mdc＝分野の手術あり）、
                   名前・短い名前・説明・手術の名前・検索用の文字・公表のある医療機関数・全国の合計
    dpc_key_fac  … 医療機関×項目の退院患者数（公表された区分だけを足す。値の無い医療機関は行が無い＝0とはしない）
    dpc_key_y    … 治療の年度ごとの退院患者数（その年度の電子点数表で、同じ手術の組が数えられる年度だけ）
    治療（tx）は、電子点数表で手術の組だけが入る区分の件数の合計（dpc_topics.components）。
    """
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"dpc_dis", "dpc_tree", "dpc_disname", "hstats"} <= have:
        return 0
    y = int(con.execute("SELECT value FROM meta WHERE key = 'dpc_dis_year'").fetchone()[0])
    tree = pd.read_sql("SELECT year, dpc6, branch, op, row, pos FROM dpc_tree", con)
    dis = pd.read_sql("SELECT facility_id, year, dpc6, branch, n, n_nt FROM dpc_dis", con)
    dn = pd.read_sql("SELECT dpc6, name, mdc, cancer, n_fac, total FROM dpc_disname", con).set_index("dpc6")
    rows_y = {int(yy): list(t[["dpc6", "branch", "op", "row", "pos"]].itertuples(index=False, name=None))
              for yy, t in tree.groupby("year")}
    items, vals, yvals, legacy = [], [], [], {}
    last = dis[dis["year"] == y]
    by_branch = {k: g for k, g in last.groupby(["dpc6", "branch"])}
    by_ydb = {k: g for k, g in dis.groupby(["year", "dpc6", "branch"])}
    # 治療。同じ手術の組が複数の病気で数えられる時は1つにまとめる（例：腹腔鏡下胆嚢摘出術は「胆嚢炎等」と「胆嚢疾患」）
    bstems, _ = dpc_topics._branch_stems(rows_y[y])
    nat = last.groupby(["dpc6", "branch"])["n"].sum().to_dict()
    groups, used_labels, tx_groups = {}, set(), {}
    for d6, stems, brs in dpc_topics.components(rows_y[y]):
        if d6 in dn.index and any((d6, b) in by_branch for b in brs):
            groups.setdefault(stems, []).append((d6, brs))
    for stems, parts in groups.items():
        parts.sort()
        d6s = [d for d, _ in parts]
        # 手術の並び：全国の件数のおおよその多さ（区分の件数を、その区分に入る手術の数で割って足す。並べ方だけに使う）
        weight = {x: 0.0 for x in stems}
        for d6, brs in parts:
            for b in brs:
                ss = bstems.get((d6, b), set())
                for x in ss:
                    weight[x] += nat.get((d6, b), 0) / len(ss)
        ordered_units = sorted(stems, key=lambda x: (-weight[x], x))
        all_units = {dpc_topics.op_unit(op) for dd, _b, op, _r, _p in rows_y[y] if dd in d6s}
        ordered = dpc_topics.op_groups(ordered_units, all_units)
        v = pd.concat([by_branch[(d6, b)] for d6, brs in parts for b in brs if (d6, b) in by_branch]
                      ).groupby("facility_id")["n"].sum()
        key = dpc_topics.tx_key(d6s[0], list(stems) + d6s)
        dnames = [dn.at[d, "name"] for d in d6s]
        disease = "、".join(_short_disease(x) for x in dnames)
        label = dpc_topics.TX_LABELS.get(key)
        used_labels.add(key)
        items.append({"key": key, "kind": "tx", "name": label or dpc_topics.tx_name(ordered),
                      "short": label or (ordered[0] + ("など" if len(ordered) > 1 else "") + f"（{disease}）"),
                      "sub": "／".join(dnames), "ops": "\t".join(ordered), "dpc6": " ".join(d6s),
                      "branches": " ".join(f"{d}-{'+'.join(b)}" for d, b in parts), "mdc": dn.at[d6s[0], "mdc"]})
        vals.append(pd.DataFrame({"key": key, "facility_id": v.index, "n": v.values}))
        for gk, *_r, gstems in dpc_topics.TX_GROUPS:
            if set(gstems) & {dpc_topics.op_stem(u) for u in stems}:
                tx_groups.setdefault(gk, []).append((key, v, dnames))
        if "050070" in d6s and "経皮的カテーテル心筋焼灼術" in ordered:
            legacy["abl"] = key
        if "070230" in d6s and "人工関節置換術" in ordered:
            legacy["tkr"] = key
        # 年度ごと（同じ手術の組が、その年度の電子点数表でも、どの病気でも数えられる年度だけ）
        for yy, rows in rows_y.items():
            b2 = {d: dpc_topics.branches_for(rows, d, stems) for d in d6s}
            if not all(b2.values()):
                continue
            dy = [by_ydb[(yy, d, x)] for d, bb in b2.items() for x in bb if (yy, d, x) in by_ydb]
            if dy:
                g = pd.concat(dy).groupby("facility_id")["n"].sum()
                yvals.append(pd.DataFrame({"facility_id": g.index, "year": yy, "key": key, "n": g.values}))
    miss = set(dpc_topics.TX_LABELS) - used_labels
    if miss:
        print(f"  ※ 治療の呼び名のうち、今の電子点数表の手術の組に無いもの（呼び名を見直す）: {sorted(miss)}")
    # 病気をまたいだ治療のまとめ（帝王切開術など）
    for gk, gname, gsub, _st in dpc_topics.TX_GROUPS:
        parts = tx_groups.get(gk, [])
        if not parts:
            continue
        v = pd.concat([pv for _k, pv, _d in parts]).groupby(level=0).sum()
        dl = "、".join(dict.fromkeys(_short_disease(x) for _k, _v, ds in parts for x in ds))
        items.append({"key": gk, "kind": "grp", "name": gname, "short": gname, "sub": f"{gsub}（{dl}）",
                      "ops": "", "dpc6": " ".join(sorted({d for k2, _v, _d in parts for d in k2[1:7].split()})),
                      "branches": "", "mdc": "12"})
        vals.append(pd.DataFrame({"key": gk, "facility_id": v.index, "n": v.values}))
    # 病気ごとの手術あり（区分99＝手術なし 以外の合計）。区分97（定義テーブルにない手術）は輸血だけの入院を除いた件数
    # （n_nt。それが「－」なら足さない）。厚生労働省のMDC別の集計と同じく、輸血だけの入院は手術なしと数える
    sv = (last[last["branch"] != "99"].dropna(subset=["n_nt"])
          .groupby(["dpc6", "facility_id"], as_index=False)["n_nt"].sum().rename(columns={"n_nt": "n"}))
    for d6, r in dn.iterrows():
        items.append({"key": f"s{d6}", "kind": "dsurg", "name": f"{r['name']}（手術あり）",
                      "short": f"{_short_disease(r['name'])}（手術あり）", "sub": r["name"], "ops": "", "dpc6": d6,
                      "branches": "", "mdc": r["mdc"]})
    vals.append(pd.DataFrame({"key": "s" + sv["dpc6"], "facility_id": sv["facility_id"], "n": sv["n"]}))
    # まとめ：悪性腫瘍の病気・良性も含む腫瘍の病気の合計（病気の退院の件数を足す）、PCI（hstats の値）
    tot = pd.read_sql("SELECT facility_id, dpc6, n FROM dpc_dis_tot", con)
    hs = pd.read_sql("SELECT facility_id, x_pci, dpc_surg, " +
                     ", ".join(f"dm{i:02d}" for i in range(1, 19)) + " FROM hstats", con)
    cset = set(dn.index[dn["cancer"] == 1])
    tset = set(dn.index[dn["cancer"] == 2])
    tnames = "・".join(_short_disease(dn.at[d, "name"]) for d in sorted(tset, key=lambda d: -dn.at[d, "total"]))
    grp = [("cancer", cset, "悪性腫瘍（がん）の病気（合計）", "悪性腫瘍（がん）の病気（合計）",
            "名前に「悪性」が付く病気と、白血病・リンパ腫・黒色腫などの合計（手術をしなかった入院を含む）。"
            "膵臓・膀胱・腎臓・脳などの腫瘍は、良性も含む分類のため入らない"),
           ("tumor", tset, "良性も含む腫瘍の病気（合計）", "良性も含む腫瘍の病気（合計）",
            f"がんと良性の腫瘍をまとめた分類の合計（手術をしなかった入院を含む）：{tnames}"),
           ("pci", None, "PCI（経皮的冠動脈インターベンション）", "PCI",
            "急性心筋梗塞、狭心症・慢性虚血性心疾患で、経皮的冠動脈形成術・ステント留置術などの区分の退院")]
    for key, d6s, name, short, sub in grp:
        items.append({"key": key, "kind": "grp", "name": name, "short": short, "sub": sub, "ops": "",
                      "dpc6": " ".join(sorted(d6s)) if d6s else "", "branches": "", "mdc": "05" if key == "pci" else ""})
        if d6s is None:
            v = hs[["facility_id", "x_pci"]].dropna().rename(columns={"x_pci": "n"})
        else:
            v = tot[tot["dpc6"].isin(d6s)].groupby("facility_id", as_index=False)["n"].sum()
        vals.append(pd.DataFrame({"key": key, "facility_id": v["facility_id"], "n": v["n"]}))
    # 分野（主要診断群）ごとの手術あり、すべての分野の手術あり
    mdc_name = {"01": "神経系疾患", "02": "眼科系疾患", "03": "耳鼻咽喉科系疾患", "04": "呼吸器系疾患", "05": "循環器系疾患",
                "06": "消化器系疾患、肝臓・胆道・膵臓疾患", "07": "筋骨格系疾患", "08": "皮膚・皮下組織の疾患", "09": "乳房の疾患",
                "10": "内分泌・栄養・代謝に関する疾患", "11": "腎・尿路系疾患及び男性生殖器系疾患",
                "12": "女性生殖器系疾患及び産褥期疾患・異常妊娠分娩", "13": "血液・造血器・免疫臓器の疾患",
                "14": "新生児疾患、先天性奇形", "15": "小児疾患", "16": "外傷・熱傷・中毒", "17": "精神疾患", "18": "その他"}
    for m, plain in dpc_topics.MDC_PLAIN.items():
        key = f"m{m}"
        items.append({"key": key, "kind": "mdc", "name": f"{plain}の手術あり", "short": f"{plain}の手術あり",
                      "sub": f"{mdc_name[m]}（MDC{m}）", "ops": "", "dpc6": "", "branches": "", "mdc": m})
        v = hs[["facility_id", f"dm{m}"]].dropna()
        vals.append(pd.DataFrame({"key": key, "facility_id": v["facility_id"], "n": v[f"dm{m}"]}))
    items.append({"key": "mall", "kind": "mdc", "name": "手術あり（すべての分野）", "short": "手術あり（すべての分野）",
                  "sub": "DPCの退院患者のうち手術をした患者", "ops": "", "dpc6": "", "branches": "", "mdc": ""})
    v = hs[["facility_id", "dpc_surg"]].dropna()
    vals.append(pd.DataFrame({"key": "mall", "facility_id": v["facility_id"], "n": v["dpc_surg"]}))
    # 病気
    for d6, r in dn.iterrows():
        items.append({"key": d6, "kind": "dis", "name": r["name"], "short": _short_disease(r["name"]),
                      "sub": "", "ops": "", "dpc6": d6, "branches": "", "mdc": r["mdc"]})
    vals.append(tot.rename(columns={"dpc6": "key"})[["key", "facility_id", "n"]])
    val = pd.concat(vals, ignore_index=True)
    val = val[val["n"] > 0]   # 公表値が0（分野の手術あり0件など）は「無し」と同じに扱わず、そのまま除く（－は元から行が無い）
    val["n"] = val["n"].astype(int)
    agg = val.groupby("key").agg(n_fac=("facility_id", "nunique"), total=("n", "sum"))
    it = pd.DataFrame(items).set_index("key").join(agg, how="inner").reset_index()
    it["n_fac"] = it["n_fac"].astype(int)
    it["total"] = it["total"].astype(int)
    # cancer：1＝悪性腫瘍の病気（とその治療）、2＝良性も含む腫瘍の病気（とその治療）、0＝それ以外
    def ckind(k: str, d6: str) -> int:
        if k in ("cancer", "tumor"):
            return 1 if k == "cancer" else 2
        ds = set(str(d6).split())
        return 1 if ds & cset else 2 if ds & tset else 0
    it["cancer"] = [ckind(k, d6) for k, d6 in it[["key", "dpc6"]].itertuples(index=False)]
    it["search"] = [search_key(" ".join(x)) for x in
                    it[["name", "sub", "ops"]].astype(str).itertuples(index=False, name=None)]
    alt = _dpc_alt_names(y)
    it["alt"] = ["\t".join(alt.get(d6, [])) if k in ("dis", "dsurg") else ""
                 for k, d6 in it[["kind", "dpc6"]].itertuples(index=False)]
    it.to_sql("dpc_item", con, index=False)
    con.execute("CREATE UNIQUE INDEX ix_di ON dpc_item(key)")
    val[val["key"].isin(set(it["key"]))].to_sql("dpc_key_fac", con, index=False)
    con.execute("CREATE INDEX ix_dkf ON dpc_key_fac(key, n)")
    con.execute("CREATE INDEX ix_dkf2 ON dpc_key_fac(facility_id)")
    yv = pd.concat(yvals, ignore_index=True) if yvals else pd.DataFrame(columns=["facility_id", "year", "key", "n"])
    yv.to_sql("dpc_key_y", con, index=False)
    con.execute("CREATE INDEX ix_dky ON dpc_key_y(facility_id, year)")
    con.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)",
                    [("dpc_legacy", " ".join(f"{k}={v}" for k, v in legacy.items()))])
    return len(it)


_JIS_PREFS = (
    "北海道 青森県 岩手県 宮城県 秋田県 山形県 福島県 茨城県 栃木県 群馬県 埼玉県 千葉県 東京都 神奈川県 "
    "新潟県 富山県 石川県 福井県 山梨県 長野県 岐阜県 静岡県 愛知県 三重県 滋賀県 京都府 大阪府 兵庫県 "
    "奈良県 和歌山県 鳥取県 島根県 岡山県 広島県 山口県 徳島県 香川県 愛媛県 高知県 福岡県 佐賀県 長崎県 "
    "熊本県 大分県 宮崎県 鹿児島県 沖縄県"
).split()
DPC_PROC_COLS = ["件数_総数", "件数_手術有", "件数_化学療法有", "件数_放射線療法有", "件数_救急車搬送有", "件数_全身麻酔"]


_KE = str.maketrans({"ヶ": "ケ", "ヵ": "カ", "ｹ": "ケ"})   # 茅ケ崎・茅ヶ崎など、名簿によって書き方が違う


def _dpc_direct_link(con, h: pd.DataFrame) -> pd.Series:
    """病床機能報告を通してつながらなかったDPCの病院を、施設基準の医療機関（病院・有床診療所）に名前で直接つなぐ。

    同じ都道府県で、法人名を外した名前が完全一致 → 後ろの一致（4文字以上同士）の順。候補が複数なら
    DPCの市町村番号（全国地方公共団体コードの上5桁）と医療機関の市区町村が同じものに絞り、1件に決まる時だけつなぐ。
    同じ医療機関を複数のDPCの病院が取り合う場合はつながない（取り違えを避けるため）。
    戻り値は h と同じ並びの facility_id（つながらなければ None）。"""
    fac = pd.read_sql("""SELECT f.id, f.pref_name, f.name, f.city, a.city_order FROM facilities f
                         LEFT JOIN (SELECT DISTINCT pref_code, city, city_order FROM areas) a
                                ON a.pref_code = f.pref_code AND a.city = f.city
                         WHERE f.ftype IN ('病院', '有床診療所')""", con)
    def full(n):   # 法人名を外さない形（「国立病院機構宇都宮病院」と「宇都宮病院」を分けるため）
        return re.sub(r"[\s　]", "", unicodedata.normalize("NFKC", n or "")).lower().translate(_KE)

    def tail(n):   # 空白で区切られた最後のまとまり（「大阪府済生会　中津病院」の「中津病院」）
        parts = unicodedata.normalize("NFKC", n or "").split()
        return parts[-1].lower().translate(_KE) if len(parts) > 1 else ""

    fac["full"] = fac["name"].map(full)
    fac["norm"] = fac["name"].map(lambda n: _normalize_hospital(n).translate(_KE))
    fac["muni"] = fac["city_order"].astype(str).str[:5]
    by_full, exact, by_pref = {}, {}, {}
    for fid, pref, fl, norm, muni in fac[["id", "pref_name", "full", "norm", "muni"]].itertuples(index=False):
        by_full.setdefault((pref, fl), []).append((fid, muni))
        exact.setdefault((pref, norm), []).append((fid, muni))
        by_pref.setdefault(pref, []).append((norm, fid, muni))

    def pick(cands, muni):
        if len(cands) > 1:
            cands = [c for c in cands if c[1] == muni]
        return cands[0][0] if len(cands) == 1 else None

    found = {}
    for name, pref, muni in h[["施設名", "pref", "muni"]].drop_duplicates().itertuples(index=False):
        norm = _normalize_hospital(name).translate(_KE)
        fid = pick(by_full.get((pref, full(name)), []), muni) or pick(exact.get((pref, norm), []), muni)
        if fid is None and len(norm) >= 4:
            fid = pick([(f, m) for n, f, m in by_pref.get(pref, [])
                        if len(n) >= 4 and (n.endswith(norm) or norm.endswith(n))], muni)
        if fid is None and len(t := tail(name)) >= 4:
            fid = pick([(f, m) for n, f, m in by_pref.get(pref, []) if n.endswith(t) and m == muni], muni)
        if fid:
            found[(name, pref, muni)] = fid
    # 名前が年度で変わった病院は別の組として同じ医療機関につながる。同じ年度の取り合いは _build_dpc で外す
    return pd.Series([found.get(k) for k in h[["施設名", "pref", "muni"]].itertuples(index=False, name=None)],
                     index=h.index, dtype=object)


def _build_dpc(con) -> int:
    """DPC（退院患者調査）を施設基準の医療機関（facility_id）と病床機能報告の医療機関コード10桁で引けるようにして入れる。

    1. 告示番号 → (施設名, 都道府県) → dpc_match の病床報告施設名 → 病床機能報告の医療機関コード → その医療機関
    2. 1でつながらない病院（病床機能報告とつながらない出来高算定病院など）は、施設基準の医療機関に名前で直接つなぐ（_dpc_direct_link）
    同じ施設名・都道府県の組が対応表に複数ある、または同じ年度に1つの医療機関へ
    複数の告示番号がつながるものは、取り違えを避けるため入れない。
    """
    if not (DPC_HOSP.exists() and DPC_MATCH.exists() and BYOSHO.exists()):
        return 0
    bd = pd.read_parquet(BYOSHO, columns=["都道府県名", "医療機関名", "医療機関コード"]).drop_duplicates()
    key = {(p, n): str(c).zfill(10) for p, n, c in bd.itertuples(index=False)}
    m = pd.read_parquet(DPC_MATCH)
    m = m[m["マッチ状態"].astype(str) != "未結合"].drop_duplicates(["DPC施設名", "都道府県"], keep=False)
    m["code"] = [key.get((p, n)) for p, n in m[["都道府県", "病床報告施設名"]].itertuples(index=False)]
    h = pd.read_parquet(DPC_HOSP, columns=["年度", "告示番号", "施設名", "市町村番号", "病院類型", "DPC算定病床数"])
    h["pref"] = h["市町村番号"].map(lambda x: _JIS_PREFS[int(x) // 1000 - 1] if pd.notna(x) else None)
    h["muni"] = h["市町村番号"].map(lambda x: f"{int(x):05d}" if pd.notna(x) else "")
    h = h.merge(m[["DPC施設名", "都道府県", "code"]], left_on=["施設名", "pref"],
                right_on=["DPC施設名", "都道府県"], how="left")
    by_code = dict(con.execute("SELECT byosho_code, id FROM facilities WHERE byosho_code IS NOT NULL").fetchall())
    h["facility_id"] = h["code"].map(by_code)
    h["tier"] = h["facility_id"].notna().map({True: 1, False: 2})
    rest = h["facility_id"].isna()
    h.loc[rest, "facility_id"] = _dpc_direct_link(con, h[rest])
    h = h.dropna(subset=["facility_id"])
    # 施設概要表に同じ告示番号の病院が2行ある年度がある（令和6年度の大阪警察病院：DPC算定病床数が525と609）。
    # 同じ医療機関なので1行にし、食い違う病床数は出さない
    nbeds = h.groupby(["年度", "告示番号", "facility_id"])["DPC算定病床数"].transform("nunique")
    h.loc[nbeds > 1, "DPC算定病床数"] = None
    h = h.drop_duplicates(["年度", "告示番号", "facility_id"])
    # 同じ年度に1つの医療機関へ複数の告示番号がつながったら、確かな方（病床機能報告を通したつなぎ）が1つだけならそれを残し、
    # 決められなければどれも入れない
    h = h.sort_values("tier")
    best = h.groupby(["年度", "facility_id"])["tier"].transform("min")
    h = h[h["tier"] == best]
    h = h[~h.duplicated(["年度", "facility_id"], keep=False)]
    h = h[~h.duplicated(["年度", "告示番号"], keep=False)]
    h = h.rename(columns={"年度": "year", "告示番号": "kokuji", "施設名": "dpc_name",
                          "病院類型": "dpc_type", "DPC算定病床数": "dpc_beds"})
    h = h[["facility_id", "code", "year", "kokuji", "dpc_name", "dpc_type", "dpc_beds"]]
    # 年度の途中で合併・移転した病院は、同じ告示番号が2行ある（合併の前の月の行と後の月の行。施設概要表の
    # 「合併分割医療機関の取扱い」）。足すとその告示番号の1年分になるので、件数は合計する（病気ごとの件数と同じ。
    # 「－」は公表された方だけの合計）
    if DPC_PROC.exists():
        p = pd.read_parquet(DPC_PROC, columns=["年度", "告示番号"] + DPC_PROC_COLS)
        p = p.groupby(["年度", "告示番号"], as_index=False)[DPC_PROC_COLS].sum(min_count=1)
        p = p.rename(columns={"年度": "year", "告示番号": "kokuji"})
        h = h.merge(p, on=["year", "kokuji"], how="left")
    h.to_sql("dpc_hosp", con, index=False)
    con.execute("CREATE INDEX ix_dh ON dpc_hosp(facility_id, year)")
    con.execute("CREATE INDEX ix_dh2 ON dpc_hosp(year, kokuji)")
    if DPC_MDC.exists():
        c = pd.read_parquet(DPC_MDC)
        c = c[c["手術有無"].isin(["有り", "無し"])]
        mdcs = [f"MDC{i:02d}" for i in range(1, 19)]
        c = c.groupby(["年度", "告示番号", "手術有無"], as_index=False)[mdcs].sum(min_count=1)
        c = c.melt(id_vars=["年度", "告示番号", "手術有無"], value_vars=mdcs, var_name="mdc", value_name="n")
        c = c.pivot_table(index=["年度", "告示番号", "mdc"], columns="手術有無", values="n",
                          aggfunc="first", dropna=False).reset_index()
        c = c.rename(columns={"年度": "year", "告示番号": "kokuji", "有り": "n_surg", "無し": "n_nosurg"})
        c = c.merge(h[["year", "kokuji", "facility_id"]], on=["year", "kokuji"], how="inner")
        c = c.dropna(subset=["n_surg", "n_nosurg"], how="all")
        c[["facility_id", "year", "mdc", "n_surg", "n_nosurg"]].to_sql("dpc_mdc", con, index=False)
        con.execute("CREATE INDEX ix_dm ON dpc_mdc(facility_id, year)")
    return len(h)


def _build_dpc_disease(con) -> int:
    """DPCの疾患別手術別集計を、医療機関（dpc_hosp の facility_id）ごとに入れる。

    dpc_dis      … 医療機関×年度×病気（診断群分類の上6桁）×手術の区分の退院患者数（公表された区分だけ。10件未満・0件は行が無い）
    dpc_dis_tot  … 最新年度の、医療機関×病気の退院患者数（公表された区分の合計。検索の条件・列に使う）
    dpc_disname  … 病気の名前と、公表のある医療機関数・全国の合計（検索の候補）
    dpc_tree     … 電子点数表の手術の区分に入る手術（Kコード・名前）
    dpc_topic    … 最新年度の、悪性腫瘍の合計と主な手術（dpc_topics.PROCS）の件数（hstats に入れる）
    """
    if not (DPC_DIS.exists() and DPC_TREE.exists()):
        return 0
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "dpc_hosp" not in have:
        return 0
    d = pd.read_parquet(DPC_DIS)
    d["告示番号"] = d["告示番号"].astype(int)   # dpc_hospitals.parquet の告示番号は数値（先頭の0は無い）
    link = pd.read_sql("SELECT year, kokuji, facility_id FROM dpc_hosp", con)
    d = d.merge(link, left_on=["年度", "告示番号"], right_on=["year", "kokuji"], how="inner")
    d = d.rename(columns={"手術": "branch", "件数": "n", "平均在院日数": "los"})
    # n_nt：「手術あり」に数える件数。区分97（定義テーブルにない手術）は、輸血（K920・K920-2・K923）だけの入院を除いた
    # 「97（輸血以外の再掲）」にする（厚生労働省のMDC別の集計と同じ数え方）。それが「－」（10件未満・0件）なら空
    d["n_nt"] = d["n"].astype("Int64")
    if "件数_輸血以外" in d.columns:
        m97 = d["branch"] == "97"
        d.loc[m97, "n_nt"] = d.loc[m97, "件数_輸血以外"]
    d[["facility_id", "year", "dpc6", "branch", "n", "n_nt", "los"]].to_sql("dpc_dis", con, index=False)
    con.execute("CREATE INDEX ix_dd ON dpc_dis(facility_id, year)")
    tree = pd.read_parquet(DPC_TREE).rename(columns={"年度": "year", "手術": "branch", "Kコード": "kcode", "術式名": "op",
                                                     "行": "row", "順": "pos"})
    tree[["year", "dpc6", "branch", "kcode", "op", "row", "pos"]].to_sql("dpc_tree", con, index=False)
    con.execute("CREATE INDEX ix_dt ON dpc_tree(year, dpc6, branch)")
    y = int(d["year"].max())
    last = d[d["year"] == y]
    names = (pd.read_parquet(DPC_DIS, columns=["年度", "dpc6", "疾患名"]).sort_values("年度")
             .drop_duplicates("dpc6", keep="last").set_index("dpc6")["疾患名"])
    tot = last.groupby(["facility_id", "dpc6"], as_index=False)["n"].sum()
    tot.to_sql("dpc_dis_tot", con, index=False)
    con.execute("CREATE INDEX ix_ddt ON dpc_dis_tot(dpc6, n)")
    con.execute("CREATE INDEX ix_ddt2 ON dpc_dis_tot(facility_id)")
    dn = tot.groupby("dpc6").agg(n_fac=("facility_id", "nunique"), total=("n", "sum")).reset_index()
    dn["name"] = dn["dpc6"].map(names)
    dn["mdc"] = dn["dpc6"].str[:2]
    # cancer：1＝悪性腫瘍の分類、2＝良性も含む腫瘍の分類（膵臓、脾臓の腫瘍など。電子点数表の傷病名に悪性新生物を含む）、0＝それ以外
    icd = {}
    if DPC_ICD.exists():
        ic = pd.read_parquet(DPC_ICD)
        ys = sorted(v for v in ic["年度"].unique() if v <= y) or sorted(ic["年度"].unique())
        for d6, c in ic.loc[ic["年度"] == ys[-1], ["dpc6", "ICDコード"]].itertuples(index=False):
            icd.setdefault(d6, []).append(c)
    dn["cancer"] = [1 if dpc_topics.is_cancer(a, b) else 2 if dpc_topics.is_mixed_tumor(a, b, icd.get(a, ())) else 0
                    for a, b in dn[["dpc6", "name"]].itertuples(index=False)]
    dn["name_search"] = dn["name"].map(search_key)
    dn[["dpc6", "name", "name_search", "mdc", "cancer", "n_fac", "total"]].to_sql("dpc_disname", con, index=False)
    # 悪性腫瘍の合計と主な手術
    cancer = set(dn.loc[dn["cancer"] == 1, "dpc6"])
    topic = last[last["dpc6"].isin(cancer)].groupby("facility_id")["n"].sum().rename("x_cancer").to_frame()
    tr = tree[tree["year"] == y]
    tree_rows = list(tr[["dpc6", "branch", "kcode"]].itertuples(index=False, name=None))
    used = []
    for key, label, dpc6s, prefixes, _ in dpc_topics.PROCS:
        brs = dpc_topics.proc_branches(tree_rows, set(dpc6s), prefixes)
        if not brs:
            raise SystemExit(f"{label}: {y}年度の電子点数表に、{prefixes}だけの手術の区分が無い（電子点数表の版が変わった？）")
        used.append(f"{key}=" + "+".join(f"{a}-{b}" for a, b in brs))
        sel = last[[(a, b) in set(brs) for a, b in last[["dpc6", "branch"]].itertuples(index=False)]]
        topic = topic.join(sel.groupby("facility_id")["n"].sum().rename(f"x_{key}"), how="outer")
    topic = topic.reset_index()
    topic.to_sql("dpc_topic", con, index=False)
    con.execute("CREATE UNIQUE INDEX ix_dtp ON dpc_topic(facility_id)")
    # 年度ごとの推移：それぞれの年度の電子点数表で数える。対象のどの病気にもその手術だけの区分がある年度だけ
    # （令和4・5年度＝2022年改定版は、急性心筋梗塞のPCIがほかの手術と同じ区分に入っていて分けられない）
    ynames = (pd.read_parquet(DPC_DIS, columns=["年度", "dpc6", "疾患名"]).drop_duplicates(["年度", "dpc6"])
              .rename(columns={"年度": "year"}))
    ynames["cancer"] = [dpc_topics.is_cancer(a, b) for a, b in ynames[["dpc6", "疾患名"]].itertuples(index=False)]
    ynames.rename(columns={"疾患名": "name"})[["year", "dpc6", "name"]].to_sql("dpc_dname_y", con, index=False)
    tys, used_y = [], []
    for yy in sorted(d["year"].unique()):
        dy = d[d["year"] == yy]
        cy = set(ynames.loc[(ynames["year"] == yy) & ynames["cancer"], "dpc6"])
        ty = dy[dy["dpc6"].isin(cy)].groupby("facility_id")["n"].sum().rename("x_cancer").to_frame()
        rows_y = list(tree.loc[tree["year"] == yy, ["dpc6", "branch", "kcode"]].itertuples(index=False, name=None))
        for key, label, dpc6s, prefixes, _ in dpc_topics.PROCS:
            brs = dpc_topics.proc_branches(rows_y, set(dpc6s), prefixes)
            if {a for a, _ in brs} != set(dpc6s):
                ty[f"x_{key}"] = None
                continue
            used_y.append(f"{yy}:{key}=" + "+".join(f"{a}-{b}" for a, b in brs))
            sel = dy[[(a, b) in set(brs) for a, b in dy[["dpc6", "branch"]].itertuples(index=False)]]
            ty = ty.join(sel.groupby("facility_id")["n"].sum().rename(f"x_{key}"), how="outer")
        ty["year"] = int(yy)
        tys.append(ty.reset_index())
    pd.concat(tys, ignore_index=True).to_sql("dpc_topic_y", con, index=False)
    con.execute("CREATE INDEX ix_dtpy ON dpc_topic_y(facility_id, year)")
    con.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)",
                    [("dpc_dis_year", str(y)), ("dpc_topic_branches", " ".join(used)),
                     ("dpc_topic_branches_y", " ".join(used_y))])
    return len(d)


def _build_kijun_rel(con, top: int = 12) -> int:
    """施設基準ページの「一緒に届け出られていることが多い施設基準」。施設基準Aを届け出ている医療機関のうち、
    施設基準Bも届け出ている医療機関の数（両方を届け出ている数）を数え、
    両方の届出数で割った値（n / √(Aの数×Bの数)）の大きい順に上位を残す。どの医療機関も届け出る
    ベースアップ評価料のような項目ばかりが並ばないようにするため（並べ方だけに使い、画面には件数を出す。
    SQLiteに平方根が無い環境もあるので、同じ順になる n² / (Aの数×Bの数) で並べる）。"""
    con.execute("CREATE TEMP TABLE fk AS SELECT DISTINCT facility_id, kijun_id FROM filings")
    con.execute("CREATE INDEX t_fk ON fk(facility_id, kijun_id)")
    con.execute(
        """CREATE TEMP TABLE pairs AS
           SELECT a.kijun_id AS k, b.kijun_id AS r, COUNT(*) AS n FROM fk a
           JOIN fk b ON a.facility_id = b.facility_id AND a.kijun_id <> b.kijun_id GROUP BY 1, 2""")
    con.execute(
        f"""CREATE TABLE kijun_rel AS
            SELECT k AS kijun_id, r AS rel_id, n, rk FROM (
              SELECT p.k, p.r, p.n, ROW_NUMBER() OVER (
                PARTITION BY p.k ORDER BY p.n * p.n * 1.0 / (ka.n_facilities * kb.n_facilities) DESC, p.n DESC) AS rk
              FROM pairs p JOIN kijun ka ON ka.id = p.k JOIN kijun kb ON kb.id = p.r
              WHERE p.n >= 3)
            WHERE rk <= {top}""")
    con.execute("CREATE INDEX ix_kr ON kijun_rel(kijun_id)")
    con.execute("DROP TABLE pairs")
    con.execute("DROP TABLE fk")
    return con.execute("SELECT COUNT(*) FROM kijun_rel").fetchone()[0]


def _area_keys(prefs, areas):
    """「同じ二次医療圏」の判定に使う値。医療圏の名前は県をまたいで重なる（西部・中部・南部など）ので県と組にする"""
    import numpy as np
    return np.array([AREA_UNKNOWN if (a is None or a != a or a == AREA_UNKNOWN or str(a).startswith("（")) else f"{p}|{a}"
                     for p, a in zip(prefs, areas)], dtype=object)


def _pick_top(ids, areas, i, score, valid, top, rows, basis, extra):
    """score の大きい順に、同じ二次医療圏（area）とそれ以外（wide）から top 件ずつ rows に足す。"""
    import numpy as np
    order = np.argsort(-score, kind="stable")
    same = areas == areas[i] if areas[i] != AREA_UNKNOWN else np.zeros(len(areas), dtype=bool)
    ok = valid[order]
    for scope, mask in (("area", same), ("wide", ~same)):
        picked = order[ok & mask[order]][:top]
        for rk, o in enumerate(picked, 1):
            rows.append((ids[i], basis, scope, rk, ids[o], extra(o)))


def _build_similar_vec(con, rows: list, basis: str, top: int = 5) -> None:
    """病床の区分（basis='beds'：病床機能報告の病棟ごとの入院料の区分ごとの許可病床数）・診療実績（basis='dpc'：DPCの18分野ごとの退院患者数）が
    似ている病院。ブレイ・カーティスの非類似度（Σ|a−b| ÷ Σ(a+b)。規模と内訳の両方が近いほど小さい）の小さい順。
    この値は並べ方だけに使い、画面には元の数字（病床数・退院患者数）を出す（独自の指標は出さない）。"""
    import numpy as np
    if basis == "beds":
        # 病床機能報告（その病院の最新年度）で病棟ごとに報告された入院料の区分ごとの許可病床数
        bw = pd.read_sql("""SELECT f.id, f.pref_code, f.area, w.入院基本料 AS k, w.許可病床数 AS n
                            FROM byosho_ward w JOIN facilities f ON substr('0000000000' || f.byosho_code, -10) = w.code
                            WHERE w.year = (SELECT MAX(year) FROM byosho_ward v WHERE v.code = w.code)
                              AND COALESCE(w.入院基本料, '-') NOT IN ('-', '')""", con)
        if bw.empty:
            return
        w = bw.pivot_table(index=["id", "pref_code", "area"], columns="k", values="n", aggfunc="sum", fill_value=0)
        w = w[w.sum(1) >= 20]
        d = w.index.to_frame(index=False)
        m = w.to_numpy(np.float32)
    else:
        mdc = pd.read_sql("""SELECT f.id, f.pref_code, f.area, x.mdc, COALESCE(x.n_surg, 0) + COALESCE(x.n_nosurg, 0) AS n
                             FROM dpc_mdc x JOIN facilities f ON f.id = x.facility_id
                             WHERE x.year = (SELECT MAX(year) FROM dpc_mdc y WHERE y.facility_id = x.facility_id)""", con)
        if mdc.empty:
            return
        w = mdc.pivot_table(index=["id", "pref_code", "area"], columns="mdc", values="n", aggfunc="sum", fill_value=0)
        w = w[w.sum(1) > 0]
        d = w.index.to_frame(index=False)
        m = w.to_numpy(np.float32)
    if len(d) < 2:
        return
    ids, areas = d["id"].to_numpy(), _area_keys(d["pref_code"].to_numpy(), d["area"].to_numpy())
    tot = m.sum(1)
    step = max(1, int(4e7 // max(1, len(d) * m.shape[1])))   # 一度に作る配列を約160MBまでに抑える（サーバーは2GB）
    for s0 in range(0, len(d), step):
        blk = m[s0:s0 + step]
        dist = np.abs(blk[:, None, :] - m[None, :, :]).sum(-1) / np.maximum(tot[s0:s0 + step, None] + tot[None, :], 1)
        for r in range(len(blk)):
            i = s0 + r
            score = -dist[r]
            valid = dist[r] < 1   # 1は共通する区分・分野が1つも無い
            valid[i] = False
            _pick_top(ids, areas, i, score, valid, top, rows, basis, lambda o: None)


def _build_similar(con, top: int = 5, min_kijun: int = 5) -> int:
    """医療機関ページの「似ている医療機関」（basis='kijun'：届出、'beds'：病床機能、'dpc'：診療実績）。
    以下は届出（kijun）の作り方。届け出ている施設基準（受理届出名称）が重なる割合
    （共通する届出の数 ÷ どちらかが届け出ている届出の数）の大きい順に、同じ種類（病院／有床診療所／無床診療所）
    から選ぶ。この割合は並べ方だけに使い、画面には共通する届出の数を出す（独自の指標は出さない）。
      scope='area' … 同じ二次医療圏から top 件
      scope='wide' … それ以外（病院・有床診療所は全国、無床診療所は同じ都道府県）から top 件
    届出が min_kijun 件未満の医療機関は、似ている相手が決めにくいので作らない。"""
    import numpy as np
    fac = pd.read_sql("SELECT id, pref_code, area, ftype FROM facilities", con)
    fk = pd.read_sql("SELECT DISTINCT facility_id, kijun_id FROM filings", con)
    fk = fk[fk["facility_id"].isin(fac["id"])]
    cnt = fk.groupby("facility_id").size()
    fac = fac[fac["id"].map(cnt).fillna(0) >= min_kijun].reset_index(drop=True)
    kid = {k: i for i, k in enumerate(sorted(fk["kijun_id"].unique()))}
    rows = []
    groups = [(t, fac[fac["ftype"] == t]) for t in ("病院", "有床診療所")]
    nos = fac[fac["ftype"] == "無床診療所"]
    groups += [("無床診療所", g) for _, g in nos.groupby("pref_code")]
    for _, g in groups:
        g = g.reset_index(drop=True)
        if len(g) < 2:
            continue
        idx = {f: i for i, f in enumerate(g["id"])}
        sub = fk[fk["facility_id"].isin(idx)]
        m = np.zeros((len(g), len(kid)), dtype=np.float32)
        m[sub["facility_id"].map(idx).to_numpy(), sub["kijun_id"].map(kid).to_numpy()] = 1
        size = m.sum(1)
        ids, areas = g["id"].to_numpy(), _area_keys(g["pref_code"].to_numpy(), g["area"].to_numpy())
        for s0 in range(0, len(g), 1000):
            blk = m[s0:s0 + 1000]
            inter = blk @ m.T
            jac = inter / (size[s0:s0 + 1000, None] + size[None, :] - inter)
            for r in range(len(blk)):
                i = s0 + r
                j = jac[r].copy()
                j[i] = -1
                j[inter[r] < 3] = -1
                _pick_top(ids, areas, i, j, j > 0, top, rows, "kijun", lambda o, r=r: int(inter[r, o]))
    _build_similar_vec(con, rows, "beds", top)
    _build_similar_vec(con, rows, "dpc", top)
    con.execute("CREATE TABLE similar (facility_id TEXT, basis TEXT, scope TEXT, rk INTEGER, other_id TEXT, n_common INTEGER)")
    con.executemany("INSERT INTO similar VALUES (?,?,?,?,?,?)", rows)
    con.execute("CREATE INDEX ix_sim ON similar(facility_id, basis, scope, rk)")
    return len(rows)


def _jlabel(iso: str) -> str:
    try:
        return f"{int(iso[:4])}年{int(iso[5:7])}月{int(iso[8:10])}日"
    except (ValueError, TypeError):
        return ""


def _build_kdiff(con, table: str = "kdiff", path: Path = KDIFF, kijun_table: str = "kijun", digit: str = "") -> int:
    """毎月の新規届出・取り下げ・区分の変更（kijun_diff*.parquet）を入れる（/changes・/shika/changes・/yakkyoku/changes 用）。
    医科は kdiff（facility_id は都道府県コード2桁＋医療機関番号7桁）、歯科は d_kdiff・薬局は y_kdiff（間に「3」「4」を挟む10桁。
    d_fac・y_fac の id と同じ）。名簿から無くなった医療機関は施設のテーブルに無い。"""
    con.executescript(f"""
        CREATE TABLE {table} (month TEXT, prev_month TEXT, pref_code TEXT, pref_name TEXT, facility_id TEXT, fac_name TEXT,
                            address TEXT, ftype TEXT, kind TEXT, kijun_name TEXT, prev_name TEXT, kijun_id INTEGER,
                            symbol TEXT, juri_no TEXT, start_date TEXT, fac_event TEXT);
    """)
    if not path.exists():
        return 0
    d = pd.read_parquet(path).fillna("")
    d["facility_id"] = d["都道府県コード"].str.zfill(2) + digit + d["医療機関番号"].str.zfill(7)
    kid = dict(con.execute(f"SELECT name, id FROM {kijun_table}").fetchall())
    d["kijun_id"] = d["受理届出名称"].map(kid).astype("Int64")
    d["start_date"] = d["算定開始年月日"].map(wareki_to_iso)
    for c in ("医療機関名称", "住所"):   # 外字を漢字に（医療機関のページと同じ名前にする）
        d[c] = d[c].map(gaiji.fix)
    con.executemany(
        f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        d[["新年月", "旧年月", "都道府県コード", "都道府県名", "facility_id", "医療機関名称", "住所", "施設種別", "種類",
           "受理届出名称", "前の届出名称", "kijun_id", "受理記号", "受理番号", "start_date", "医療機関の動き"]]
        .astype(object).where(d.notna(), None).itertuples(index=False, name=None))
    con.executescript(f"""
        CREATE INDEX ix_{table}_month ON {table}(month, pref_code);
        CREATE INDEX ix_{table}_fac ON {table}(facility_id);
        CREATE INDEX ix_{table}_kijun ON {table}(kijun_id, month);
    """)
    return len(d)


def _build_navi(con) -> tuple[int, str]:
    """医療情報ネットの診療科・診療時間・休診日・ホームページ（医科・歯科・薬局。facility_id は各ページのIDと同じ）。"""
    con.execute("""CREATE TABLE navi (facility_id TEXT PRIMARY KEY, kind TEXT, url TEXT, specs TEXT, sched TEXT,
                   closed TEXT, other_holiday TEXT, lat REAL, lng REAL)""")
    if not NAVI.exists():
        return 0, ""
    cols = ["facility_id", "kind", "url", "specs", "sched", "closed", "other_holiday"]
    names = pq.read_schema(NAVI).names
    n = pd.read_parquet(NAVI, columns=cols + ["as_of"] + [c for c in ("lat", "lng") if c in names])
    txt = n[cols].astype(str)
    # 所在地座標（地図の表示用）。無ければ NULL
    lat = n["lat"].astype(object).where(n["lat"].notna(), None) if "lat" in n else [None] * len(n)
    lng = n["lng"].astype(object).where(n["lng"].notna(), None) if "lng" in n else [None] * len(n)
    con.executemany("INSERT OR REPLACE INTO navi VALUES (?,?,?,?,?,?,?,?,?)",
                    [(*t, a, b) for t, a, b in zip(txt.itertuples(index=False, name=None), lat, lng)])
    return len(n), str(n["as_of"].astype(str).max())


def _build_yakkyoku(con) -> int:
    """薬局の届出（yakkyoku_cache.parquet）を y_* のテーブルに入れる（/yakkyoku/… のページ用）。"""
    return _build_other(con, "y", YAKKYOKU, YAKKYOKU_FETCHED, "4", r"(特別)?調剤基本料", r"地域支援")


def _build_shika(con) -> int:
    """歯科の届出（shika_cache.parquet）を d_* のテーブルに入れる（/shika/… のページ用）。
    一覧の列には、歯科の診療所の体制が分かる「口腔管理体制強化加算」（旧かかりつけ歯科医機能強化型。名簿の届出名は
    「小児口腔機能管理料の注５に規定する口腔管理体制強化加算」）と
    「歯科外来診療医療安全対策加算」を出す。"""
    return _build_other(con, "d", SHIKA, SHIKA_FETCHED, "3", r".*口腔管理体制強化加算",
                        r"歯科外来診療医療安全対策加算")


def _build_other(con, x: str, path: Path, fetched: Path, digit: str, pat1: str, pat2: str) -> int:
    """薬局・歯科の届出を {x}_* のテーブルに入れる。

    薬局・歯科の医療機関番号は医科と同じ7桁の体系で別の施設に重なることがあるので、IDは
    都道府県コード2桁＋種類を表す1桁（歯科「3」・薬局「4」。10桁の医療機関コードと同じ）＋医療機関番号7桁の
    10桁にする（医科は9桁なので重ならない）。一覧の列 kihon・chiiki には、pat1・pat2 に当てはまる届出名を入れる。"""
    if not path.exists():
        return 0
    # 使う列だけを読み、繰り返しの多い列は辞書エンコード（category）のままにしてメモリを抑える（歯科は70万行ある）
    cols = ["都道府県コード", "都道府県名", "医療機関番号", "医療機関名称", "住所", "受理届出名称", "受理記号",
            "受理番号", "算定開始年月日", "時点"]
    dict_cols = ["都道府県コード", "都道府県名", "受理届出名称", "受理記号", "算定開始年月日"]
    d = pq.read_table(path, columns=cols, read_dictionary=dict_cols).to_pandas()
    for c in dict_cols:
        d[c] = d[c].cat.add_categories([""]).fillna("") if "" not in d[c].cat.categories else d[c].fillna("")
        d[c] = d[c].cat.reorder_categories(sorted(d[c].cat.categories))   # 並べ替えを文字列順にする
    for c in ("医療機関番号", "医療機関名称", "住所", "受理番号", "時点"):
        d[c] = d[c].fillna("")
    d["facility_id"] = (d["都道府県コード"].astype(str).str.zfill(2) + digit + d["医療機関番号"].str.zfill(7))
    d["start_date"] = d["算定開始年月日"].map(wareki_to_iso).astype(str)
    con.executescript(f"""
        CREATE TABLE {x}_prefs (code TEXT PRIMARY KEY, name TEXT, as_of TEXT, as_of_label TEXT, n_facilities INTEGER,
                              bureau TEXT, bureau_page TEXT, bureau_url TEXT, used_on TEXT, used_on_label TEXT);
        CREATE TABLE {x}_fac (id TEXT PRIMARY KEY, pref_code TEXT, pref_name TEXT, code TEXT, name TEXT, name_search TEXT,
                            address TEXT, address_search TEXT, city TEXT, area TEXT, n_kijun INTEGER,
                            kihon TEXT, chiiki TEXT);
        CREATE TABLE {x}_kijun (id INTEGER PRIMARY KEY, name TEXT UNIQUE, symbol TEXT, n_facilities INTEGER);
        CREATE TABLE {x}_filings (facility_id TEXT, kijun_id INTEGER, symbol TEXT, juri_no TEXT, start_date TEXT);
        CREATE TABLE {x}_kijun_pref (kijun_id INTEGER, pref_code TEXT, n INTEGER);
        CREATE TABLE {x}_areas (pref_code TEXT, area TEXT, area_order INTEGER, city TEXT, city_order TEXT, n INTEGER);
    """)
    p = (d.groupby(["都道府県コード", "都道府県名"], observed=True)
          .agg(as_of=("時点", "max"), n_facilities=("facility_id", "nunique")).reset_index())
    p = _with_sources(p, fetched)
    p["as_of_label"] = p["as_of"].map(_jlabel)
    con.executemany(f"INSERT INTO {x}_prefs VALUES (?,?,?,?,?,?,?,?,?,?)",
                    p[["都道府県コード", "都道府県名", "as_of", "as_of_label", "n_facilities",
                       "bureau", "bureau_page", "bureau_url", "used_on", "used_on_label"]].astype(object).itertuples(index=False, name=None))
    # 施設ごとの主な届出（一覧の列に出す）
    first = lambda pat: (d[d["受理届出名称"].str.match(pat)].sort_values("受理届出名称")
                         .groupby("facility_id", observed=True)["受理届出名称"].first().astype(str))
    fac = (d.groupby("facility_id", observed=True)
            .agg(pref_code=("都道府県コード", "first"), pref_name=("都道府県名", "first"), code=("医療機関番号", "first"),
                 name=("医療機関名称", "first"), address=("住所", "first"), n_kijun=("受理届出名称", "nunique"))
            .reset_index())
    _fix_gaiji(fac, {"y": "薬局", "d": "歯科"}.get(x, x))
    fac["kihon"] = fac["facility_id"].map(first(pat1))
    fac["chiiki"] = fac["facility_id"].map(first(pat2))
    fac["name_search"] = fac["name"].map(search_key)
    fac["address_search"] = fac["address"].map(search_key)
    fac["city"], fac["area"], areas = _city_area(fac)
    con.executemany(f"INSERT INTO {x}_fac VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    fac[["facility_id", "pref_code", "pref_name", "code", "name", "name_search", "address",
                         "address_search", "city", "area", "n_kijun", "kihon", "chiiki"]]
                    .astype(object).where(fac.notna(), None).itertuples(index=False, name=None))
    con.executemany(f"INSERT INTO {x}_areas VALUES (?,?,?,?,?,?)",
                    areas[["pref_code", "area", "area_order", "city", "city_order", "n"]].astype(object).itertuples(index=False, name=None))
    kj = d.groupby("受理届出名称", observed=True).agg(n=("facility_id", "nunique")).reset_index()
    sym = (d.groupby(["受理届出名称", "受理記号"], observed=True).size().reset_index(name="c").sort_values("c", ascending=False)
            .drop_duplicates("受理届出名称").set_index("受理届出名称")["受理記号"])
    kj = kj.sort_values(["n", "受理届出名称"], ascending=[False, True]).reset_index(drop=True)
    kj["id"] = kj.index + 1
    kj["symbol"] = kj["受理届出名称"].map(sym)
    con.executemany(f"INSERT INTO {x}_kijun VALUES (?,?,?,?)",
                    kj[["id", "受理届出名称", "symbol", "n"]].astype(object).itertuples(index=False, name=None))
    d["kijun_id"] = d["受理届出名称"].astype(str).map(dict(zip(kj["受理届出名称"], kj["id"])))
    con.executemany(f"INSERT INTO {x}_filings VALUES (?,?,?,?,?)",
                    d[["facility_id", "kijun_id", "受理記号", "受理番号", "start_date"]].drop_duplicates()
                    .astype(object).itertuples(index=False, name=None))
    kp = d.groupby(["kijun_id", "都道府県コード"], observed=True)["facility_id"].nunique().reset_index(name="n")
    con.executemany(f"INSERT INTO {x}_kijun_pref VALUES (?,?,?)", kp.astype(object).itertuples(index=False, name=None))
    con.executescript(f"""
        CREATE INDEX ix_{x}f_pref ON {x}_fac(pref_code, city);
        CREATE INDEX ix_{x}f_area ON {x}_fac(pref_code, area);
        CREATE INDEX ix_{x}fl_fac ON {x}_filings(facility_id);
        CREATE INDEX ix_{x}fl_kijun ON {x}_filings(kijun_id, facility_id);
        CREATE INDEX ix_{x}kp ON {x}_kijun_pref(kijun_id, pref_code);
        CREATE INDEX ix_{x}a ON {x}_areas(pref_code);
    """)
    return len(fac)


def _with_sources(prefs: pd.DataFrame, fetched_path: Path = FETCHED) -> pd.DataFrame:
    """都道府県ごとに、出典に書く厚生局・名簿のページ・URL・利用した日（名簿を取った日）を付ける。"""
    fetched = json.loads(fetched_path.read_text(encoding="utf-8")) if fetched_path.exists() else {}
    p = prefs.copy()
    names = p["都道府県名"].astype(str)
    p["bureau"] = names.map(lambda n: BUREAU_OF_PREF.get(n, ("", "", ""))[0])
    p["bureau_page"] = names.map(lambda n: BUREAU_OF_PREF.get(n, ("", "", ""))[1])
    p["bureau_url"] = names.map(lambda n: BUREAU_OF_PREF.get(n, ("", "", ""))[2])
    p["used_on"] = names.map(lambda n: fetched.get(n, ""))
    p["used_on_label"] = p["used_on"].map(
        lambda d: f"{int(d[:4])}年{int(d[5:7])}月{int(d[8:10])}日" if d else "")
    return p


def build(src: Path = SRC, out: Path = OUT) -> dict:
    """メモリを抑えるため、集計用の列だけを辞書エンコード（category）のまま読み、
    届出行はparquetから10万行ずつ読んでDBに流し込む（全列を一度に文字列で
    展開する素直な実装ではピーク1.3GBになり、1GBのサーバーで動かなかった）。"""
    t0 = time.time()
    head_cols = ["都道府県コード", "都道府県名", "医療機関番号", "医療機関名称", "住所",
                 "受理届出名称", "受理記号", "施設種別", "年月"]
    head = pq.read_table(src, columns=head_cols, read_dictionary=head_cols).to_pandas()
    head["facility_id"] = (
        head["都道府県コード"].astype(str).str.zfill(2) + head["医療機関番号"].astype(str)
    ).astype("category")

    # ── 都道府県 ──
    ym = pd.DataFrame({"年月": head["年月"].cat.categories})
    ym["key"], ym["label"] = zip(*ym["年月"].map(as_of_key))
    head["_as_of"] = head["年月"].map(dict(zip(ym["年月"], ym["key"]))).astype(str)
    label_of = dict(zip(ym["key"], ym["label"]))
    prefs = (
        head.groupby(["都道府県コード", "都道府県名"], observed=True)
        .agg(as_of=("_as_of", "max"), n_facilities=("facility_id", "nunique"), n_filings=("facility_id", "size"))
        .reset_index()
    )
    prefs["as_of_label"] = prefs["as_of"].map(label_of)

    # ── 医療機関 ──
    fac = (
        head.groupby("facility_id", observed=True)
        .agg(pref_code=("都道府県コード", "first"), pref_name=("都道府県名", "first"),
             code=("医療機関番号", "first"), name=("医療機関名称", "first"),
             address=("住所", "first"), ftype=("施設種別", "first"),
             n_kijun=("受理届出名称", "nunique"))
        .reset_index()
    )
    for c in fac.columns:
        if isinstance(fac[c].dtype, pd.CategoricalDtype):
            fac[c] = fac[c].astype(str)
    _fix_gaiji(fac, "医科")
    fac["name_search"] = fac["name"].map(search_key)
    fac["address_search"] = fac["address"].map(search_key)
    fac["byosho_code"], fac["byosho_name"] = _byosho_link(fac)
    code_of = fac.set_index("facility_id")["byosho_code"].dropna().to_dict()   # 区分の参考値は病床機能報告の元のコードで引く
    # DBには10桁にそろえて入れる（病床機能報告の元のコードは先頭の0が落ちて9桁のものがあり、
    # 都道府県コード01〜09の病院でDPCの分野ごとの件数とつながらず「診療実績が似ている」が出ていなかった。2026年12月）
    fac["byosho_code"] = fac["byosho_code"].map(lambda c: str(c).zfill(10) if c else None)
    kubun_ref, kubun_ref_year = _kubun_ref()
    fac["city"], fac["area"], areas = _city_area(fac)

    # ── 施設基準 ──
    kj = (
        head.groupby("受理届出名称", observed=True)
        .agg(n_facilities=("facility_id", "nunique"))
        .reset_index()
    )
    sym = (
        head.groupby(["受理届出名称", "受理記号"], observed=True).size()
        .reset_index(name="n").sort_values("n", ascending=False)
        .drop_duplicates("受理届出名称").set_index("受理届出名称")["受理記号"]
    )
    kj["受理届出名称"] = kj["受理届出名称"].astype(str)
    kj["symbol"] = kj["受理届出名称"].map(sym.rename(index=str)).astype(str)
    kj = kj.sort_values(["n_facilities", "受理届出名称"], ascending=[False, True]).reset_index(drop=True)
    kj["id"] = kj.index + 1
    kj["name_search"] = kj["受理届出名称"].map(search_key)
    kid = dict(zip(kj["受理届出名称"], kj["id"]))

    head["kijun_id"] = head["受理届出名称"].astype(str).map(kid)
    kp = (
        head.groupby(["kijun_id", "都道府県コード"], observed=True)["facility_id"].nunique()
        .reset_index(name="n")
    )
    kp["都道府県コード"] = kp["都道府県コード"].astype(str)
    items = _items(head)
    items["kijun_id"] = items["kijun"].map(kid)
    item_of = {(k, s): i for i, k, s in items[["id", "kijun", "symbol"]].itertuples(index=False)}
    del head

    # ── 書き出し ──
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    con.execute("CREATE TEMP TABLE filings_raw AS SELECT * FROM filings WHERE 0")
    con.executemany(
        "INSERT INTO prefs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        _with_sources(prefs)[["都道府県コード", "都道府県名", "as_of", "as_of_label", "n_facilities", "n_filings",
                              "bureau", "bureau_page", "bureau_url", "used_on", "used_on_label"]]
        .astype(object).itertuples(index=False, name=None),
    )
    con.executemany(
        "INSERT INTO facilities VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        fac[["facility_id", "pref_code", "pref_name", "code", "name", "name_search",
             "address", "address_search", "ftype", "n_kijun", "byosho_name", "byosho_code", "city", "area"]]
        .astype(object).where(fac.notna(), None).itertuples(index=False, name=None),
    )
    con.executemany(
        "INSERT INTO areas VALUES (?,?,?,?,?,?)",
        areas[["pref_code", "area", "area_order", "city", "city_order", "n"]].astype(object).itertuples(index=False, name=None),
    )
    con.executemany(
        "INSERT INTO items VALUES (?,?,?,?,?,?)",
        items[["id", "kijun_id", "symbol", "section", "sort_key", "n_facilities"]].astype(object).itertuples(index=False, name=None),
    )
    con.executemany(
        "INSERT INTO kijun VALUES (?,?,?,?,?)",
        kj[["id", "受理届出名称", "name_search", "symbol", "n_facilities"]]
        .astype(object).itertuples(index=False, name=None),
    )
    cols = ["都道府県コード", "医療機関番号", "受理届出名称", "受理記号", "受理番号", "算定開始年月日",
            "病棟種別", "病床区分", "病棟数", "病床数", "区分", "内訳その他"]
    for batch in pq.ParquetFile(src).iter_batches(batch_size=100_000, columns=cols):
        b = batch.to_pandas()
        for c in b.columns:
            b[c] = b[c].astype(object).where(b[c].notna(), "").astype(str)
        b["facility_id"] = b["都道府県コード"].str.zfill(2) + b["医療機関番号"]
        b["kijun_id"] = b["受理届出名称"].map(kid)
        b["start_date"] = b["算定開始年月日"].map(wareki_to_iso)
        b["kubun_ref"] = [
            kubun_ref.get((code_of.get(fid), kj), "") if not kb and kj in KUBUN_REF_KEYWORDS else ""
            for fid, kj, kb in b[["facility_id", "受理届出名称", "区分"]].itertuples(index=False)
        ]
        b["item_id"] = [item_of.get(key) for key in zip(b["受理届出名称"], b["受理記号"])]
        con.executemany(
            "INSERT INTO filings_raw VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            b[["facility_id", "kijun_id", "受理記号", "受理番号", "start_date", "算定開始年月日",
               "病棟種別", "病床区分", "病棟数", "病床数", "区分", "内訳その他", "kubun_ref", "item_id"]]
            .astype(object).itertuples(index=False, name=None),
        )
    # 元データには完全に同一の行が数百件あるので、ここで重複を除く
    con.execute("INSERT INTO filings SELECT DISTINCT * FROM filings_raw")
    con.execute("DROP TABLE filings_raw")
    n_filings = con.execute("SELECT COUNT(*) FROM filings").fetchone()[0]
    n_kubuns = _build_kubuns(con)
    n_byosho_rows = _build_byosho(con)
    n_dpc_rows = _build_dpc(con)
    n_dpc_dis_rows = _build_dpc_disease(con)
    n_gairai_rows = _build_gairai(con)
    n_hstats = _build_hstats(con)
    n_dpc_items = _build_dpc_keys(con)
    n_kijun_rel = _build_kijun_rel(con)
    n_similar = _build_similar(con)
    n_yakkyoku = _build_yakkyoku(con)
    n_shika = _build_shika(con)
    n_kdiff = _build_kdiff(con)
    n_navi, navi_as_of = _build_navi(con)
    n_kdiff_shika = _build_kdiff(con, "d_kdiff", KDIFF_SHIKA, "d_kijun", "3")
    n_kdiff_yakkyoku = _build_kdiff(con, "y_kdiff", KDIFF_YAKKYOKU, "y_kijun", "4")
    con.executemany(
        "INSERT INTO kijun_pref VALUES (?,?,?)",
        kp[["kijun_id", "都道府県コード", "n"]].astype(object).itertuples(index=False, name=None),
    )
    stats = {
        "built_at": time.strftime("%Y-%m-%d %H:%M"),
        "n_facilities": str(len(fac)),
        "n_filings": str(n_filings),
        "n_kijun": str(len(kj)),
        "n_byosho_linked": str(int(fac["byosho_name"].notna().sum())),
        "n_kubun_ref": str(con.execute("SELECT COUNT(*) FROM filings WHERE kubun_ref != ''").fetchone()[0]),
        "n_items": str(len(items)),
        "n_kubuns": str(n_kubuns),
        "n_byosho_rows": str(n_byosho_rows),
        "n_dpc_rows": str(n_dpc_rows),
        "n_dpc_dis_rows": str(n_dpc_dis_rows),
        "n_gairai_rows": str(n_gairai_rows),
        "n_hstats": str(n_hstats),
        "n_dpc_items": str(n_dpc_items),
        "n_kijun_rel": str(n_kijun_rel),
        "n_similar": str(n_similar),
        "n_yakkyoku": str(n_yakkyoku),
        "n_shika": str(n_shika),
        "n_kdiff": str(n_kdiff),
        "n_navi": str(n_navi),
        "navi_as_of": navi_as_of,
        "n_kdiff_shika": str(n_kdiff_shika),
        "n_kdiff_yakkyoku": str(n_kdiff_yakkyoku),
        "items_in_abbr": f"{items['symbol'].map(_place_key).isin({_place_key(a['symbol']) for a in json.loads(ABBR.read_text(encoding='utf-8'))}).mean():.3f}" if ABBR.exists() else "0",
        "item_order_agreement": f"{items.attrs.get('order_agreement', 0):.3f}",
        "area_unknown_facilities": str(int((fac["area"] == AREA_UNKNOWN).sum())),
        "kubun_ref_date": f"{kubun_ref_year}-07-01" if kubun_ref_year else "",
        "kubun_ref_label": f"{kubun_ref_year}年7月1日時点" if kubun_ref_year else "",
        "as_of_min": prefs["as_of"].min(),
        "as_of_max": prefs["as_of"].max(),
        "as_of_max_label": label_of.get(prefs["as_of"].max(), ""),
    }
    con.executemany("INSERT INTO meta VALUES (?,?)", stats.items())
    con.executescript(INDEXES)
    con.commit()
    con.execute("VACUUM")
    con.close()

    if out.exists():
        os.replace(out, out.with_name("kijun.prev.sqlite"))
    os.replace(tmp, out)
    stats["seconds"] = f"{time.time() - t0:.1f}"
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", type=Path, default=SRC)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()
    stats = build(args.src, args.out)
    for k, v in stats.items():
        print(f"{k}: {v}")
    print(f"→ {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
