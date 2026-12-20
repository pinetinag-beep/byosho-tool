"""毎月の新規届出・取り下げ・区分の変更（病院・診療所 /changes、歯科 /shika/changes、薬局 /yakkyoku/changes）。

データは build_kijun_diff.py が作る kijun_diff*.parquet（前回と今回の名簿の比較）を、build_db._build_kdiff() が
kdiff・d_kdiff・y_kdiff に入れたもの。都道府県ごとに名簿の時点が変わった県だけを比べているので、月によって対象の県が
違う（月は「今回の名簿の時点」）。3種類は同じ関数・同じテンプレート（changes.html、テンプレートでは C）で出す。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

router = APIRouter()
PAGE_SIZE = 50
KINDS = ("新規", "変更", "取り下げ")
FTYPES = ("病院", "有床診療所", "無床診療所")


def _a():
    from . import app as A   # app.py がこのモジュールを読み込むので、使う時に読む
    return A


@dataclass(frozen=True)
class Cat:
    key: str          # タブ・GA用
    base: str         # URL
    word: str         # 施設の呼び名
    short: str        # タブの名前
    table: str        # 比較結果のテーブル
    fac: str          # 施設のテーブル（今の名簿にある施設）
    facility_url: Callable[[str], str]
    kijun_url: Callable[[str], str]
    city_url: Callable[[str, str], str]
    med: bool = False

    def code10(self, r) -> str:   # 10桁の医療機関コード
        return r["pref_code"] + "1" + r["facility_id"][2:] if self.med else r["facility_id"]


def cats() -> list[Cat]:
    A = _a()
    from .yakkyoku import SHIKA, YAKKYOKU
    return [Cat("med", "/changes", "病院・診療所", "病院・診療所", "kdiff", "facilities",
                A.facility_url, A.kijun_url, A.city_url, med=True)] + [
        Cat(K.x, f"{K.base}/changes", K.word, K.word, K.t("kdiff"), K.t("fac"), K.url, K.kijun_url, K.city_url)
        for K in (SHIKA, YAKKYOKU)]


def has_table(con, table: str) -> bool:
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone())


def month_label(m: str) -> str:
    try:
        return f"{int(m[:4])}年{int(m[5:7])}月"
    except (ValueError, TypeError):
        return m or ""


class DCond:
    def __init__(self, request: Request, months: list[str], pref_months: dict | None = None):
        qp = request.query_params
        m = qp.get("month", "")
        self.pref = qp.get("pref", "").strip()
        if m not in months and self.pref and pref_months and self.pref in pref_months:
            m = pref_months[self.pref]   # 県だけ選んだ時は、その県の名簿が最後に更新された月
        self.month = m if m in months else (months[0] if months else "")
        self.kind = qp.get("kind", "") if qp.get("kind", "") in KINDS else ""
        self.q = qp.get("q", "").strip()
        self.kijun = qp.get("kijun", "").strip()   # 届出名の完全一致（施設基準ページからのリンク用）
        self.ft = qp.get("ft", "") if qp.get("ft", "") in FTYPES else ""   # 施設の種類（病院・診療所のみ。月ごとのまとめからのリンク用）

    def where(self, search_key) -> tuple[str, list]:
        w, p = ["k.month = ?"], [self.month]
        if self.pref:
            w.append("k.pref_code = ?")
            p.append(self.pref)
        if self.kind:
            w.append("k.kind = ?")
            p.append(self.kind)
        if self.ft:
            w.append("k.ftype = ?")
            p.append(self.ft)
        if self.kijun:
            w.append("(k.kijun_name = ? OR k.prev_name = ?)")
            p += [self.kijun, self.kijun]
        if self.q:
            w.append("(k.kijun_name LIKE ? OR k.prev_name LIKE ? OR k.fac_name LIKE ?)")
            p += [f"%{self.q}%"] * 3
        return " WHERE " + " AND ".join(w), p

    def query(self, **extra) -> str:
        pairs = [("month", self.month), ("pref", self.pref), ("kind", self.kind), ("ft", self.ft), ("kijun", self.kijun), ("q", self.q)]
        pairs += list(extra.items())
        return urlencode([(k, v) for k, v in pairs if v not in ("", None)])

    @property
    def filtered(self) -> bool:
        return bool(self.kind or self.q or self.kijun or self.ft)


def _pref_months(con, C: Cat) -> dict:
    return dict(con.execute(f"SELECT pref_code, MAX(month) FROM {C.table} GROUP BY pref_code").fetchall())


def _months(con, C: Cat) -> list[str]:
    try:
        return [r[0] for r in con.execute(f"SELECT DISTINCT month FROM {C.table} ORDER BY month DESC")]
    except Exception:  # noqa: BLE001  （古いDB）
        return []


def _row_sql(C: Cat) -> str:
    return f"SELECT k.*, f.id AS live_id, f.city FROM {C.table} k LEFT JOIN {C.fac} f ON f.id = k.facility_id"


def _tabs(con, cur: Cat) -> list[dict]:
    """ページ上のタブ（病院・診療所／歯科診療所／薬局）。最新の月の件数つき。"""
    out = []
    for C in cats():
        n = con.execute(f"SELECT COUNT(*) FROM {C.table} WHERE month = (SELECT MAX(month) FROM {C.table})").fetchone()[0] \
            if has_table(con, C.table) else 0
        out.append({"C": C, "n": n, "cur": C.key == cur.key})
    return out


def changes(C: Cat, request: Request, page: int):
    A = _a()
    with A.db() as con:
        months = _months(con, C)
        pm = _pref_months(con, C) if months else None
        c = DCond(request, months, pm)
        tabs = _tabs(con, C)
        if not months:
            return A.render(request, "changes.html", C=C, tabs=tabs, c=c, months=[], month_label=month_label, empty=True)
        where, params = c.where(A.search_key)
        total = con.execute(f"SELECT COUNT(*) FROM {C.table} k{where}", params).fetchone()[0]
        pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(page, pages)
        rows = con.execute(f"{_row_sql(C)}{where} ORDER BY k.pref_code, f.city, k.fac_name, k.kind LIMIT ? OFFSET ?",
                           params + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        # 月全体（県で絞った時はその県）の集計
        base_w, base_p = "WHERE month = ?" + (" AND pref_code = ?" if c.pref else ""), [c.month] + ([c.pref] if c.pref else [])
        counts = dict(con.execute(f"SELECT kind, COUNT(*) FROM {C.table} {base_w} GROUP BY kind", base_p).fetchall())
        fac_events = dict(con.execute(
            f"SELECT fac_event, COUNT(DISTINCT facility_id) FROM {C.table} {base_w} AND fac_event <> '' GROUP BY fac_event",
            base_p).fetchall())
        by_kijun = con.execute(f"""
            SELECT kijun_name AS name, kijun_id,
                   SUM(kind = '新規') AS n_new, SUM(kind = '変更') AS n_chg, SUM(kind = '取り下げ') AS n_drop
            FROM {C.table} {base_w} GROUP BY kijun_name ORDER BY COUNT(*) DESC LIMIT 40""", base_p).fetchall()
        by_pref = con.execute(f"""
            SELECT pref_code, pref_name, prev_month, SUM(kind = '新規') AS n_new, SUM(kind = '変更') AS n_chg,
                   SUM(kind = '取り下げ') AS n_drop
            FROM {C.table} WHERE month = ? GROUP BY pref_code ORDER BY pref_code""", (c.month,)).fetchall()
        prefs = A._prefs(con)
    pref = next((p for p in by_pref if p["pref_code"] == c.pref), None)
    # 正規URL：県だけ（その県の最新の月）はサイトマップと同じ ?pref=、それ以外の月は月も入れる
    canon = []
    if c.month != (pm.get(c.pref) if pref else months[0]):
        canon.append(("month", c.month))
    if pref:
        canon.append(("pref", c.pref))
    canon_q = ("?" + urlencode(canon)) if canon and not c.filtered else ""
    return A.render(
        request, "changes.html", C=C, tabs=tabs, c=c, months=months, month_label=month_label, rows=rows, total=total, page=page,
        pages=pages, canon_q=canon_q, counts=counts, fac_events=fac_events, by_kijun=by_kijun, by_pref=by_pref, prefs=prefs, pref=pref,
        page_url=lambda p: f"{C.base}?" + c.query(page=p if p > 1 else ""), csv_url=f"{C.base}.csv?" + c.query())


def changes_csv(C: Cat, request: Request):
    A = _a()
    con = A.sqlite3.connect(f"file:{A.DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = A.sqlite3.Row
    months = _months(con, C)
    c = DCond(request, months, _pref_months(con, C) if months else None)
    where, params = c.where(A.search_key)
    rows = con.execute(f"{_row_sql(C)}{where} ORDER BY k.pref_code, f.city, k.fac_name, k.kind", params).fetchall()
    con.close()
    header = ["名簿の時点（前回→今回）", "都道府県コード", "都道府県", "市区町村", f"{'医療機関' if C.med else C.word}名", "所在地",
              "医療機関コード（10桁）", "施設の種類",
              "動き", "届出", "前の届出（区分の変更）", "受理記号", "受理番号", "算定開始年月日", "医療機関の動き"]

    def gen():
        for r in rows:
            yield [f"{month_label(r['prev_month'])}→{month_label(r['month'])}", r["pref_code"], r["pref_name"], r["city"] or "",
                   r["fac_name"], r["address"], C.code10(r), r["ftype"], r["kind"],
                   r["kijun_name"], r["prev_name"], r["symbol"], r["juri_no"], r["start_date"] or "", r["fac_event"]]
    name = "施設基準" if C.med else C.word
    return A._csv_response(header, gen(), f"{name}の新規届出・取り下げ_{c.month}.csv")


def _register(base: str, key: str) -> None:
    def cat() -> Cat:
        return next(C for C in cats() if C.key == key)

    @router.get(base, response_class=HTMLResponse)
    def page_(request: Request, page: int = Query(1, ge=1)):
        return changes(cat(), request, page)

    @router.get(base + ".csv")
    def csv_(request: Request):
        return changes_csv(cat(), request)


for _b, _k in (("/changes", "med"), ("/shika/changes", "d"), ("/yakkyoku/changes", "y")):
    _register(_b, _k)


# ---------- 月ごとのまとめ（病院・診療所） /changes/report/{YYYY-MM} ----------
def report(request: Request, month: str):
    A = _a()
    C = next(x for x in cats() if x.key == "med")
    with A.db() as con:
        months = _months(con, C)
        if month not in months:
            raise HTTPException(404)
        p = (month,)
        by_type = {}
        for r in con.execute(f"SELECT ftype, kind, COUNT(*) FROM {C.table} WHERE month = ? GROUP BY ftype, kind", p):
            by_type.setdefault(r[0], {})[r[1]] = r[2]

        def top(kind, ftypes, n):
            ph = ",".join("?" * len(ftypes))
            return con.execute(f"""SELECT kijun_name AS name, MAX(kijun_id) AS kijun_id, COUNT(*) AS n FROM {C.table}
                WHERE month = ? AND kind = ? AND ftype IN ({ph})
                GROUP BY kijun_name ORDER BY n DESC, kijun_name LIMIT ?""", (month, kind, *ftypes, n)).fetchall()

        hosp_new, hosp_drop = top("新規", ["病院"], 15), top("取り下げ", ["病院"], 10)
        clinic_new = top("新規", ["有床診療所", "無床診療所"], 10)
        hosp_chg = con.execute(f"""SELECT prev_name, kijun_name AS name, MAX(kijun_id) AS kijun_id, COUNT(*) AS n FROM {C.table}
            WHERE month = ? AND kind = '変更' AND ftype = '病院' GROUP BY prev_name, kijun_name
            ORDER BY n DESC, kijun_name LIMIT 10""", p).fetchall()
        hosp_most = con.execute(f"""SELECT k.facility_id, k.fac_name, k.pref_name, f.id AS live_id, f.city, COUNT(*) AS n
            FROM {C.table} k LEFT JOIN {C.fac} f ON f.id = k.facility_id
            WHERE k.month = ? AND k.kind = '新規' AND k.ftype = '病院' AND k.fac_event = ''
            GROUP BY k.facility_id ORDER BY n DESC, k.pref_code, k.fac_name LIMIT 10""", p).fetchall()
        fac_events = con.execute(f"""SELECT fac_event, ftype, COUNT(DISTINCT facility_id) AS n FROM {C.table}
            WHERE month = ? AND fac_event <> '' GROUP BY fac_event, ftype""", p).fetchall()
        hosp_events = con.execute(f"""SELECT DISTINCT k.facility_id, k.fac_name, k.pref_name, k.fac_event, f.id AS live_id
            FROM {C.table} k LEFT JOIN {C.fac} f ON f.id = k.facility_id
            WHERE k.month = ? AND k.fac_event <> '' AND k.ftype = '病院' ORDER BY k.fac_event, k.pref_code, k.fac_name""", p).fetchall()
        by_pref = con.execute(f"""SELECT pref_code, pref_name, prev_month,
                SUM(ftype = '病院' AND kind = '新規') AS h_new, SUM(ftype = '病院' AND kind = '変更') AS h_chg,
                SUM(ftype = '病院' AND kind = '取り下げ') AS h_drop, COUNT(*) AS n_all
            FROM {C.table} WHERE month = ? GROUP BY pref_code ORDER BY pref_code""", p).fetchall()
    ev = {}
    for r in fac_events:
        ev.setdefault(r["fac_event"], {})[r["ftype"]] = r["n"]
    i = months.index(month)
    nav = {"newer": months[i - 1] if i > 0 else None, "older": months[i + 1] if i + 1 < len(months) else None}
    return A.render(request, "changes_report.html", C=C, month=month, months=months, nav=nav, month_label=month_label,
                    by_type=by_type, ftypes=FTYPES, kinds=KINDS, hosp_new=hosp_new, hosp_drop=hosp_drop, hosp_chg=hosp_chg,
                    clinic_new=clinic_new, hosp_most=hosp_most, ev=ev, hosp_events=hosp_events, by_pref=by_pref,
                    link=lambda **kw: "/changes?" + urlencode([("month", month)] + [(k, v) for k, v in kw.items() if v]))


@router.get("/changes/report/{month}", response_class=HTMLResponse)
def report_(request: Request, month: str):
    return report(request, month)
