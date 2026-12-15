"""薬局を探す（/yakkyoku/…）・歯科診療所を探す（/shika/…）。各地方厚生局「届出受理医療機関名簿（薬局）（歯科）」を加工したもの。

データは build_db._build_yakkyoku() が作る y_* と、_build_shika() が作る d_* のテーブル。医科のページ（app.py）とは
別のテーブル・URLにしている（医療機関番号の体系が医科と別で、届出の種類も別のため）。
薬局と歯科はページの形が同じなので、違うところ（テーブル・URL・呼び名・一覧に出す列・届出の説明）を Kind にまとめ、
同じ関数・テンプレート（y_*.html）で両方のページを作る。テンプレートでは K が Kind。
"""
from __future__ import annotations

import sqlite3
import math
import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from dataclasses import dataclass
from types import ModuleType

from . import shika_kijun, yakkyoku_kijun

router = APIRouter()
PAGE_SIZE = 50


@dataclass(frozen=True)
class Kind:
    x: str            # テーブル名の頭（y_fac など）
    base: str         # URL
    word: str         # 施設の呼び名（「薬局」「歯科診療所」）
    roster: str       # 名簿の種類（出典に書く）
    col1: str         # 一覧に出す1つ目の届出の見出し（_fac.kihon）
    col2: str         # 2つ目（_fac.chiiki）
    col2_strip: str   # 2つ目の届出名から、一覧で省く頭の部分（省いて何も残らなければ「あり」と出す）
    mod: ModuleType   # 届出のまとまりと説明
    schema: str       # 構造化データの種類
    ga_event: str
    topics: str       # タイトル・説明文に入れる主な届出
    placeholder: str
    pref_facts: tuple  # 都道府県のページで件数を出す届出（1つ目の列の値）
    col1_strip: str = ""   # 1つ目の届出名から、一覧で省く部分

    def v1(self, v) -> str:   # 一覧に出す値
        return (v.replace(self.col1_strip, "") or "あり") if v else "—"

    def v2(self, v) -> str:
        return (v.replace(self.col2_strip, "") or "あり") if v else "—"

    def url(self, fid: str) -> str:
        return f"{self.base}/{fid}"

    def pref_url(self, pref_name: str) -> str:
        return f"{self.base}/pref/{quote(pref_name, safe='')}"

    def city_url(self, pref_name: str, city: str) -> str:
        return f"{self.base}/city/{quote(pref_name, safe='')}/{quote(city, safe='')}"

    def kijun_url(self, name: str) -> str:
        return f"{self.base}/kijun/{quote(name, safe='')}"

    def t(self, name: str) -> str:   # テーブル名
        return f"{self.x}_{name}"


YAKKYOKU = Kind(
    x="y", base="/yakkyoku", word="薬局", roster="薬局",
    col1="調剤基本料", col2="地域支援・医薬品供給対応体制加算", col2_strip="地域支援・医薬品供給対応体制",
    mod=yakkyoku_kijun, schema="Pharmacy", ga_event="view_pharmacy",
    topics="調剤基本料・地域支援・在宅・無菌製剤処理など", placeholder="例：さくら薬局、横浜市港北区",
    pref_facts=("調剤基本料１", "調剤基本料２", "調剤基本料３イ", "調剤基本料３ロ", "調剤基本料３ハ", "特別調剤基本料Ａ"))
SHIKA = Kind(
    x="d", base="/shika", word="歯科診療所", roster="歯科",
    col1="口腔管理体制強化加算", col2="歯科外来診療医療安全対策加算", col2_strip="歯科外来診療医療安全対策",
    mod=shika_kijun, schema="Dentist", ga_event="view_dentist",
    topics="口腔管理体制強化加算・在宅療養支援歯科診療所・歯科外来診療の安全対策・CAD/CAMなど",
    placeholder="例：さくら歯科、横浜市港北区", pref_facts=(),
    col1_strip="小児口腔機能管理料の注５に規定する口腔管理体制強化加算")
KINDS = (YAKKYOKU, SHIKA)


# 医科のページから薬局へのリンクに使う
y_url, y_pref_url, y_city_url, y_kijun_url = YAKKYOKU.url, YAKKYOKU.pref_url, YAKKYOKU.city_url, YAKKYOKU.kijun_url


def _a():
    from . import app as A   # app.py がこのモジュールを読み込むので、使う時に読む
    return A


OTHER_MIN = 30   # トップの一覧の「その他」には、これ以上の施設が届け出ているものだけを出す


def _kijun_groups(K: Kind, con, all_other: bool = True) -> list[dict]:
    """届出をまとまりごとに（フォームとトップの一覧用）。
    歯科の名簿には病院の歯科が届け出ている医科の届出（入院基本料など）がまばらに載っていて数百種類になるので、
    トップの一覧（all_other=False）の「その他」は届け出ている施設が多いものだけにする。"""
    m = K.mod
    rows = con.execute(f"SELECT id, name, symbol, n_facilities FROM {K.t('kijun')}").fetchall()
    out = {k: {"key": k, "label": lab, "items": []} for k, lab, _ in m.GROUPS}
    out[m.OTHER[0]] = {"key": m.OTHER[0], "label": m.OTHER[1], "items": []}
    for r in sorted(rows, key=lambda r: m.order_key(r["name"])):
        out[m.group_of(r["name"])]["items"].append({**dict(r), "desc": m.DESC.get(r["name"], "")})
    if not all_other:
        o = out[m.OTHER[0]]
        o["n_hidden"] = sum(1 for k in o["items"] if k["n_facilities"] < OTHER_MIN)
        o["items"] = [k for k in o["items"] if k["n_facilities"] >= OTHER_MIN]
    return [g for g in out.values() if g["items"]]


_FAM = re.compile(r"[０-９0-9]+[イロハ]?(?=$|の注|（)")
_ZEN = str.maketrans("０１２３４５６７８９イロハ", "0123456789abc")   # 「３イ・３ロ・３ハ」はいろは順


def _nat(s: str) -> tuple:
    """「２」より「１０」が後になるように（区分の並び）。"""
    return tuple((0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.findall(r"\d+|\D+", s.translate(_ZEN)))


def _common_prefix(names: list[str]) -> str:
    p = names[0]
    for n in names[1:]:
        while not n.startswith(p):
            p = p[:-1]
    return p


def _merge_rows(K: Kind, con, items: list[dict]) -> list[dict]:
    """区分の数字だけが違う届出（歯科外来診療感染対策加算１〜４、調剤基本料１・２・３イ…など）を1行にまとめる。
    1行のチェックで中の区分をすべて、区分ごとのチェックで1つずつ選べる（「診療科から探す」と同じ形）。"""
    fams: dict[str, list[dict]] = {}
    for k in items:
        fams.setdefault(_FAM.sub("", k["name"]), []).append(k)
    rows = []
    for key, ks in fams.items():
        if len(ks) == 1:
            k = ks[0]
            rows.append({**k, "subs": [], "ids": [k["id"]]})
            continue
        names = [k["name"] for k in ks]
        pre = _common_prefix(names)
        suf = _common_prefix([n[len(pre):][::-1] for n in names])[::-1]
        ks = sorted(ks, key=lambda k: _nat(k["name"][len(pre):len(k["name"]) - len(suf)]))
        ids = [k["id"] for k in ks]
        n = con.execute(f"SELECT COUNT(DISTINCT facility_id) FROM {K.t('filings')} WHERE kijun_id IN ({','.join('?' * len(ids))})",
                        ids).fetchone()[0]
        main = max(ks, key=lambda k: k["n_facilities"])
        rows.append({"name": (pre + suf).rstrip("・（"), "id": ids[0], "ids": ids, "n_facilities": n,
                     "desc": main["desc"] or next((k["desc"] for k in ks if k["desc"]), ""),
                     "subs": [{**k, "label": k["name"][len(pre):len(k["name"]) - len(suf)] or "通常"} for k in ks]})
    return rows


def _prefs(K: Kind, con):
    return con.execute(f"SELECT * FROM {K.t('prefs')} ORDER BY code").fetchall()


class YCond:
    def __init__(self, request: Request, K: Kind = YAKKYOKU):
        qp = request.query_params
        self.K = K
        self.pref = qp.get("pref", "").strip()
        self.city = qp.get("city", "").strip() if self.pref else ""
        self.q = qp.get("q", "").strip()
        ids = lambda key: list(dict.fromkeys(int(x) for v in qp.getlist(key) for x in v.split(".") if x.isdigit()))
        self.items = ids("item")
        self.ex_items = [i for i in ids("nx") if i not in self.items]               # 届け出ていない（条件）
        self.sh_items = [i for i in ids("sx") if i not in self.items and i not in self.ex_items]  # 列を出すだけ
        # 初期値は「すべて」（医科・診療科と同じ）。mode=or のときだけ「いずれか」
        self.mode = "or" if qp.get("mode") == "or" else "and"

    def where(self, search_key) -> tuple[str, list]:
        w, p = [], []
        if self.pref:
            w.append("f.pref_code = ?")
            p.append(self.pref)
        if self.city:
            w.append("f.city = ?")
            p.append(self.city)
        if self.q:
            k = f"%{search_key(self.q)}%"
            w.append("(f.name_search LIKE ? OR f.address_search LIKE ?)")
            p += [k, k]
        if self.items:
            q = ",".join("?" * len(self.items))
            fl = self.K.t("filings")
            if self.mode == "and" and len(self.items) > 1:
                w.append(f"""f.id IN (SELECT facility_id FROM {fl} WHERE kijun_id IN ({q})
                             GROUP BY facility_id HAVING COUNT(DISTINCT kijun_id) = {len(self.items)})""")
            else:
                w.append(f"f.id IN (SELECT facility_id FROM {fl} WHERE kijun_id IN ({q}))")
            p += self.items
        if self.ex_items:
            w.append(f"f.id NOT IN (SELECT facility_id FROM {self.K.t('filings')} "
                     f"WHERE kijun_id IN ({','.join('?' * len(self.ex_items))}))")
            p += self.ex_items
        return (" WHERE " + " AND ".join(w)) if w else "", p

    def query(self, **extra) -> str:
        from urllib.parse import urlencode
        pairs = [("pref", self.pref), ("city", self.city), ("q", self.q)] + [("item", i) for i in self.items]
        if len(self.items) > 1 and self.mode == "or":
            pairs.append(("mode", "or"))
        pairs += [("nx", i) for i in self.ex_items] + [("sx", i) for i in self.sh_items]
        pairs += list(extra.items())
        return urlencode([(k, v) for k, v in pairs if v not in ("", None)])


def _kijun_rows(K: Kind, con, ids: list[int]) -> list[dict]:
    """届出（id・名前・略称・届け出ている数）を、渡した順で。"""
    if not ids:
        return []
    got = {r["id"]: dict(r) for r in con.execute(
        f"SELECT id, name, symbol, n_facilities FROM {K.t('kijun')} WHERE id IN ({','.join('?' * len(ids))})", ids)}
    return [got[i] for i in ids if i in got]


def k_items_suggest(K: Kind, q: str):
    """届出の名前の入力候補（検索結果の「列を追加する」）。"""
    A = _a()
    key = A.search_key(q.strip())
    if not key:
        return A.JSONResponse([])
    with A.db() as con:
        rows = con.execute(f"SELECT id, name, symbol, n_facilities FROM {K.t('kijun')}").fetchall()
    hits = sorted((r for r in rows if key in A.search_key(f"{r['symbol'] or ''} {r['name']}")),
                  key=lambda r: -(r["n_facilities"] or 0))[:20]
    return A.JSONResponse([{"key": f"i{r['id']}", "head": r["symbol"] or r["name"], "title": r["name"],
                            "n": r["n_facilities"]} for r in hits])


def _hits(K: Kind, con, fids: list[str], items: list[int]) -> dict[str, list[str]]:
    if not fids or not items:
        return {}
    out: dict[str, list[str]] = {}
    for fid, name in con.execute(
            f"""SELECT fl.facility_id, k.name FROM {K.t('filings')} fl JOIN {K.t('kijun')} k ON k.id = fl.kijun_id
                WHERE fl.facility_id IN ({','.join('?' * len(fids))}) AND fl.kijun_id IN ({','.join('?' * len(items))})""",
            fids + items):
        out.setdefault(fid, []).append(name)
    return out


def k_index(K: Kind, request: Request):
    A = _a()
    c = YCond(request, K)   # 検索結果の「条件を変更する」から戻った時は条件を入れた状態で出す
    with A.db() as con:
        groups = _kijun_groups(K, con, all_other=False)
        for g in groups:
            g["rows"] = _merge_rows(K, con, g["items"])
        prefs = _prefs(K, con)
        n = con.execute(f"SELECT COUNT(*) FROM {K.t('fac')}").fetchone()[0]
        as_of = con.execute(f"SELECT MIN(as_of_label), MAX(as_of_label) FROM {K.t('prefs')}").fetchone()
        kd_top = _kd_top(con, K)
    return A.render(request, "y_index.html", K=K, groups=groups, prefs=prefs, n_total=n, c=c, as_of=as_of, kd_top=kd_top)


def _has_kd(con, K: Kind) -> bool:
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (K.t("kdiff"),)).fetchone())


def _kd_top(con, K: Kind):
    """最新の月の新規届出・取り下げの件数（トップの案内用）。"""
    if not _has_kd(con, K):
        return None
    t = K.t("kdiff")
    return con.execute(f"""SELECT month, SUM(kind = '新規') AS n_new, SUM(kind = '取り下げ') AS n_drop FROM {t}
                           WHERE month = (SELECT MAX(month) FROM {t})""").fetchone()


def _count(con, K: Kind) -> int:
    try:
        return con.execute(f"SELECT COUNT(*) FROM {K.t('fac')}").fetchone()[0]
    except Exception:  # noqa: BLE001  （テーブルがまだ無い古いDB）
        return 0


def k_search(K: Kind, request: Request, page: int):
    A = _a()
    c = YCond(request, K)
    with A.db() as con:
        where, params = c.where(A.search_key)
        total = con.execute(f"SELECT COUNT(*) FROM {K.t('fac')} f{where}", params).fetchone()[0]
        pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(page, pages)
        rows = con.execute(
            f"""SELECT f.* FROM {K.t('fac')} f{where} ORDER BY f.pref_code, f.city, f.name LIMIT ? OFFSET ?""",
            params + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        fids, kids = [r["id"] for r in rows], c.items + c.sh_items
        hits: dict[str, set[int]] = {}
        if fids and kids:
            for fid, kid in con.execute(
                    f"""SELECT facility_id, kijun_id FROM {K.t('filings')}
                        WHERE facility_id IN ({','.join('?' * len(fids))}) AND kijun_id IN ({','.join('?' * len(kids))})""",
                    fids + kids):
                hits.setdefault(fid, set()).add(kid)
        sel, ex, sh = (_kijun_rows(K, con, ids) for ids in (c.items, c.ex_items, c.sh_items))
        pref = con.execute(f"SELECT * FROM {K.t('prefs')} WHERE code = ?", (c.pref,)).fetchone() if c.pref else None
        cities = con.execute(
            f"SELECT city, SUM(n) AS n FROM {K.t('areas')} WHERE pref_code = ? GROUP BY city ORDER BY MIN(city_order)",
            (c.pref,)).fetchall() if c.pref else []
    sh_chips = [{"key": f"i{x['id']}", "id": x["id"], "head": x["symbol"] or x["name"], "title": x["name"]} for x in sh]
    cols = [dict(x, role="in") for x in sel] + [dict(x, role="ex") for x in ex] + [dict(x, role="sh") for x in sh]
    return A.render(request, "y_search.html", K=K, c=c, rows=rows, hits=hits, sel=sel, ex=ex, sh=sh, sh_chips=sh_chips, cols=cols,
                    total=total, page=page,
                    pages=pages, pref=pref, cities=cities,
                    page_url=lambda p: f"{K.base}/search?" + c.query(page=p if p > 1 else ""),
                    csv_url=f"{K.base}/search.csv?" + c.query())


def k_search_csv(K: Kind, request: Request):
    """検索結果のCSV。施設を1行ずつ、選んだ届出ごとに届け出ていれば「○」の列を付ける。"""
    A = _a()
    c = YCond(request, K)
    con = A.sqlite3.connect(f"file:{A.DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = A.sqlite3.Row
    where, params = c.where(A.search_key)
    sel = _kijun_rows(K, con, c.items + c.ex_items + c.sh_items)
    ex_names = [s["name"] for s in _kijun_rows(K, con, c.ex_items)]
    sh_names = [s["name"] for s in _kijun_rows(K, con, c.sh_items)]
    rows = con.execute(f"SELECT f.* FROM {K.t('fac')} f{where} ORDER BY f.pref_code, f.city, f.name", params).fetchall()
    have: dict[str, set[int]] = {}
    if sel:
        ids = [s["id"] for s in sel]
        for fid, kid in con.execute(
                f"SELECT facility_id, kijun_id FROM {K.t('filings')} WHERE kijun_id IN ({','.join('?' * len(ids))})", ids):
            have.setdefault(fid, set()).add(kid)
    con.close()
    header = ["都道府県コード", "都道府県", "市区町村", "二次医療圏", f"{K.word}名", "所在地", "医療機関コード（10桁）",
              K.col1, K.col2, "届出の数"] + [f"届出：{s['name']}" for s in sel]

    def gen():
        for r in rows:
            yield [r["pref_code"], r["pref_name"], r["city"] or "", r["area"] or "", r["name"], r["address"] or "", r["id"],
                   r["kihon"] or "", r["chiiki"] or "", r["n_kijun"]] + \
                  ["○" if s["id"] in have.get(r["id"], ()) else "" for s in sel]
    notes = ([f"条件：次のどれも届け出ていない{K.word} … " + "、".join(ex_names)] if ex_names else []) + \
            ([f"列だけ表示した届出（絞り込みには使わず、届け出ていれば○） … " + "、".join(sh_names)] if sh_names else [])
    return A._csv_response(header, gen(), f"{K.word}の届出.csv", notes=notes or None)


def k_kijun(K: Kind, request: Request, name: str):
    A = _a()
    with A.db() as con:
        kj = con.execute(f"SELECT * FROM {K.t('kijun')} WHERE name = ?", (name,)).fetchone()
        if not kj:
            raise HTTPException(404)
        by_pref = con.execute(
            f"""SELECT p.code, p.name, p.n_facilities AS n_all, COALESCE(kp.n, 0) AS n FROM {K.t('prefs')} p
               LEFT JOIN {K.t('kijun_pref')} kp ON kp.pref_code = p.code AND kp.kijun_id = ? ORDER BY p.code""",
            (kj["id"],)).fetchall()
        n_total = con.execute(f"SELECT COUNT(*) FROM {K.t('fac')}").fetchone()[0]
        groups = _kijun_groups(K, con, all_other=False)
        kd = None
        if _has_kd(con, K):
            t = K.t("kdiff")
            kd = con.execute(f"""SELECT month, SUM(kind = '新規') AS n_new, SUM(kind = '変更') AS n_chg,
                                    SUM(kind = '取り下げ') AS n_drop FROM {t}
                                 WHERE (kijun_name = ? OR prev_name = ?) AND month = (SELECT MAX(month) FROM {t})""",
                             (kj["name"], kj["name"])).fetchone()
            kd = kd if kd and kd["month"] else None
    return A.render(request, "y_kijun.html", K=K, kj=kj, desc=K.mod.DESC.get(kj["name"], ""), by_pref=by_pref,
                    n_total=n_total, groups=groups, kd=kd)


def k_pref(K: Kind, request: Request, pref_name: str):
    A = _a()
    with A.db() as con:
        pref = con.execute(f"SELECT * FROM {K.t('prefs')} WHERE name = ?", (pref_name,)).fetchone()
        if not pref:
            raise HTTPException(404)
        areas: dict[str, dict] = {}
        for r in con.execute(f"""SELECT area, city, SUM(n) AS n FROM {K.t('areas')} WHERE pref_code = ?
                                GROUP BY area, city ORDER BY MIN(area_order), MIN(city_order)""", (pref["code"],)):
            areas.setdefault(r["area"], {"area": r["area"], "cities": []})["cities"].append(dict(r))
        kijun = con.execute(
            f"""SELECT k.id, k.name, kp.n FROM {K.t('kijun_pref')} kp JOIN {K.t('kijun')} k ON k.id = kp.kijun_id
               WHERE kp.pref_code = ?""", (pref["code"],)).fetchall()
        kihon = con.execute(f"SELECT kihon, COUNT(*) AS n FROM {K.t('fac')} WHERE pref_code = ? GROUP BY kihon",
                            (pref["code"],)).fetchall()
    kijun = sorted(kijun, key=lambda r: K.mod.order_key(r["name"]))
    return A.render(request, "y_pref.html", K=K, pref=pref, areas=list(areas.values()), kijun=kijun,
                    kihon={r["kihon"]: r["n"] for r in kihon})


def k_city(K: Kind, request: Request, pref_name: str, city: str):
    A = _a()
    with A.db() as con:
        pref = con.execute(f"SELECT * FROM {K.t('prefs')} WHERE name = ?", (pref_name,)).fetchone()
        if not pref:
            raise HTTPException(404)
        rows = con.execute(f"SELECT * FROM {K.t('fac')} WHERE pref_code = ? AND city = ? ORDER BY name",
                           (pref["code"], city)).fetchall()
        if not rows:
            raise HTTPException(404)
        n_hosp = con.execute("SELECT COUNT(*) FROM facilities WHERE pref_code = ? AND city = ?",
                             (pref["code"], city)).fetchone()[0]
        others = con.execute(
            f"""SELECT city, SUM(n) AS n FROM {K.t('areas')} WHERE pref_code = ? AND area = ? AND city <> ?
               GROUP BY city ORDER BY MIN(city_order)""", (pref["code"], rows[0]["area"], city)).fetchall()
        # 同じ市区町村の、もう一方（薬局なら歯科、歯科なら薬局）の数
        sib = [(k, con.execute(f"SELECT COUNT(*) FROM {k.t('fac')} WHERE pref_code = ? AND city = ?",
                               (pref["code"], city)).fetchone()[0]) for k in KINDS if k is not K and _count(con, k)]
        ex = _k_local_extra(K, con, pref["code"], city, len(rows))
    return A.render(request, "y_city.html", K=K, pref=pref, city=city, rows=rows, n_med=n_hosp, others=others,
                    area=rows[0]["area"], sib=[(k, n) for k, n in sib if n], ex=ex)


DAYS = ("月", "火", "水", "木", "金", "土", "日", "祝")


def _k_local_extra(K: Kind, con, pref_code: str, city: str, n_total: int) -> dict:
    """歯科・薬局の市区町村のページ：曜日ごとに開いている数と診療科（医療情報ネット）、全国と比べて届け出ている
    割合が高い届出。どの数字も、押すと下の一覧を絞り込むか、検索結果（リスト・CSV）に移る。"""
    import json
    from collections import Counter
    A = _a()
    days, specs, tags, n_navi = Counter(), Counter(), {}, 0
    try:
        for fid, sp, sched in con.execute(
                f"""SELECT f.id, n.specs, n.sched FROM navi n JOIN {K.t('fac')} f ON f.id = n.facility_id
                    WHERE f.pref_code = ? AND f.city = ?""", (pref_code, city)):
            try:
                groups = json.loads(sched or "[]")
            except ValueError:
                groups = []
            open_ = {DAYS[i] for g in groups for row in (g.get("r") or []) + (g.get("u") or [])
                     for i, v in enumerate(row[:8]) if v}
            ss = {x for x in (sp or "").split("｜") if x}
            if not open_ and not ss:
                continue
            n_navi += 1
            days.update(open_)
            specs.update(ss)
            tags[fid] = [f"day:{d}" for d in DAYS if d in open_] + [f"sp:{x}" for x in sorted(ss)]
    except sqlite3.OperationalError:   # 古いDB（navi が無い）
        pass
    kijun = []
    n_nation = _count(con, K)
    if n_total >= 10 and n_nation:
        rows = con.execute(
            f"""SELECT k.id, k.name, k.n_facilities AS kn, COUNT(DISTINCT x.facility_id) AS n
                FROM {K.t('filings')} x JOIN {K.t('fac')} f ON f.id = x.facility_id JOIN {K.t('kijun')} k ON k.id = x.kijun_id
                WHERE f.pref_code = ? AND f.city = ? GROUP BY x.kijun_id HAVING n >= 3""", (pref_code, city)).fetchall()
        # 並べ方は医科と同じ（地域の割合と全国の割合の差の大きい順。画面には割合そのものを出す）
        scored = [(r["n"] / n_total, r["kn"] / n_nation, r) for r in rows
                  if r["kn"] and not A._LOCAL_SKIP.search(r["name"])]
        scored = [t for t in scored if t[0] > t[1]]
        scored.sort(key=lambda t: (-(t[0] - t[1]), -t[2]["n"]))
        q = f"{K.base}/search?pref={pref_code}&city={quote(city, safe='')}&item="
        kijun = [{"name": r["name"], "n": r["n"], "local": loc * 100, "nation": nat * 100,
                  "href": K.kijun_url(r["name"]), "list_href": q + str(r["id"])} for loc, nat, r in scored[:10]]
    return {"days": [(d, days[d]) for d in DAYS] if n_navi else [], "n_navi": n_navi,
            "specs": specs.most_common(20) if len(specs) > 1 else [], "tags": tags, "kijun": kijun,
            "n_total": n_total, "unit": K.word, "beds": None}


def _k_data(K: Kind, con, fid: str) -> dict:
    """歯科・薬局のページとPDFで使う中身。"""
    if not (len(fid) == 10 and fid.isdigit()):
        raise HTTPException(404)
    m = K.mod
    f = con.execute(f"SELECT * FROM {K.t('fac')} WHERE id = ?", (fid,)).fetchone()
    if not f:
        raise HTTPException(404)
    filings = con.execute(
        f"""SELECT k.name, fl.symbol, fl.juri_no, fl.start_date FROM {K.t('filings')} fl
           JOIN {K.t('kijun')} k ON k.id = fl.kijun_id WHERE fl.facility_id = ?""", (fid,)).fetchall()
    filings = sorted(filings, key=lambda r: m.order_key(r["name"]))
    groups = []
    for key, label, _names in m.GROUPS + [(m.OTHER[0], m.OTHER[1], [])]:
        g = [dict(r, desc=m.DESC.get(r["name"], "")) for r in filings if m.group_of(r["name"]) == key]
        if g:
            groups.append({"label": label, "rows": g})
    return {"K": K, "f": f, "groups": groups, "n_filings": len(filings),
            "pref": con.execute(f"SELECT * FROM {K.t('prefs')} WHERE code = ?", (f["pref_code"],)).fetchone(),
            "kd": con.execute(f"SELECT * FROM {K.t('kdiff')} WHERE facility_id = ? ORDER BY month DESC, kind, kijun_name",
                              (fid,)).fetchall() if _has_kd(con, K) else [],
            "navi": _a().navi_ctx(con, fid)}


def k_facility_pdf(K: Kind, fid: str):
    A = _a()
    with A.db() as con:
        c = _k_data(K, con, fid)
    url = A.SITE_URL + K.url(fid)
    return A.pdf_response(lambda pm: pm.other(c, url, A.jdate, A.cmod.month_label), c["f"]["name"], f"{c['f']['name']}.pdf")


def k_facility(K: Kind, request: Request, fid: str):
    A = _a()
    with A.db() as con:
        c = _k_data(K, con, fid)
        f = c["f"]
        near = con.execute(
            f"SELECT id, name, kihon, n_kijun FROM {K.t('fac')} WHERE pref_code = ? AND city = ? AND id <> ? ORDER BY name LIMIT 20",
            (f["pref_code"], f["city"], fid)).fetchall() if f["city"] else []
        n_near = con.execute(f"SELECT COUNT(*) FROM {K.t('fac')} WHERE pref_code = ? AND city = ?",
                             (f["pref_code"], f["city"])).fetchone()[0] if f["city"] else 0
        hosp = con.execute(
            """SELECT f.id, f.name, h.beds FROM facilities f LEFT JOIN hstats h ON h.facility_id = f.id
               WHERE f.pref_code = ? AND f.city = ? AND f.ftype = '病院'
               ORDER BY COALESCE(h.beds, 0) DESC, f.name LIMIT 10""",
            (f["pref_code"], f["city"])).fetchall() if f["city"] else []
    return A.render(request, "y_facility.html", near=near, n_near=n_near, hosp=hosp, **c)


def _register(K: Kind) -> None:
    b = K.base

    def index(request: Request):
        return k_index(K, request)

    def search(request: Request, page: int = Query(1, ge=1)):
        return k_search(K, request, page)

    def search_csv(request: Request):
        return k_search_csv(K, request)

    def kijun(request: Request, name: str):
        return k_kijun(K, request, name)

    def pref(request: Request, pref_name: str):
        return k_pref(K, request, pref_name)

    def city(request: Request, pref_name: str, city: str):
        return k_city(K, request, pref_name, city)

    def facility(request: Request, fid: str):
        return k_facility(K, request, fid)

    def items_suggest(q: str = Query("", max_length=60)):
        return k_items_suggest(K, q)

    html = {"methods": ["GET"], "response_class": HTMLResponse}
    router.add_api_route(f"{b}/items/suggest.json", items_suggest, methods=["GET"])
    router.add_api_route(b, index, **html)
    router.add_api_route(f"{b}/search", search, **html)
    router.add_api_route(f"{b}/search.csv", search_csv, methods=["GET"])
    router.add_api_route(f"{b}/kijun/{{name}}", kijun, **html)
    router.add_api_route(f"{b}/pref/{{pref_name}}", pref, **html)
    router.add_api_route(f"{b}/city/{{pref_name}}/{{city}}", city, **html)
    def facility_pdf(fid: str):
        return k_facility_pdf(K, fid)

    router.add_api_route(f"{b}/{{fid}}.pdf", facility_pdf, methods=["GET"])   # 「{fid}」より先に
    router.add_api_route(f"{b}/{{fid}}", facility, **html)


for _K in KINDS:
    _register(_K)
