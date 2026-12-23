"""医療機関・歯科診療所・薬局のページの内容をPDFにする（/facility/{id}.pdf・/shika/{id}.pdf・/yakkyoku/{id}.pdf）。

右上にそのページを開くQRコードを入れる（reportlab 内蔵の QrCodeWidget。追加の依存なし）。
日本語は IPAゴシック（kijun_web/fonts/）を、使う文字だけ埋め込む。
中身はページと同じ公表データで、出典（PDL1.0：出典・加工した旨）を末尾に付ける。
"""
from __future__ import annotations

import re
import time
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from pathlib import Path

from reportlab.pdfbase.ttfonts import TTFont

# 使う文字だけを埋め込む（埋め込まないと、日本語フォントを持たない閲覧ソフトで文字が出ない）。
# IPAゴシック（IPAフォントライセンス。kijun_web/fonts/IPA_Font_License.txt）。無ければ埋め込まないCIDフォント
_FONT_FILES = [Path(__file__).resolve().parent / "fonts" / "ipag.ttf",
               Path("/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf")]
_ttf = next((p for p in _FONT_FILES if p.exists()), None)
if _ttf:
    FONT = "IPAGothic"
    pdfmetrics.registerFont(TTFont(FONT, str(_ttf)))
else:
    FONT = "HeiseiKakuGo-W5"
    pdfmetrics.registerFont(UnicodeCIDFont(FONT))

# DESIGN.md のトークンと同じ値（ブランドの緑・インク・罫線）
BRAND = colors.HexColor("#12886D")
BRAND_DARK = colors.HexColor("#0B4F40")
BRAND_SOFT = colors.HexColor("#E8F4F0")
INK = colors.HexColor("#26251F")
MUTED = colors.HexColor("#6E6A5E")
LINE = colors.HexColor("#E8E4DB")
HEAD_BG = colors.HexColor("#F3F1EC")

PAGE_W, PAGE_H = A4
MARGIN = 14 * mm
BODY_W = PAGE_W - 2 * MARGIN


def _st(size, color=INK, lead=None, **kw):
    return ParagraphStyle("s", fontName=FONT, fontSize=size, leading=lead or size * 1.45, textColor=color,
                          wordWrap="CJK", **kw)


S_TITLE = _st(17, INK, 23)
S_SUB = _st(9, MUTED)
S_H2 = _st(12, BRAND_DARK, 16, spaceBefore=10, spaceAfter=4)
S_H3 = _st(9.5, INK, 13, spaceBefore=6, spaceAfter=3)
S_P = _st(8.5)
S_SMALL = _st(7.2, MUTED)
S_CELL = _st(7.6, INK, 10.2)
S_CELL_C = _st(7.6, INK, 10.2, alignment=1)
S_HEAD = _st(7.2, MUTED, 9.5)
S_HEAD_C = _st(7.2, MUTED, 9.5, alignment=1)


def _p(text, style=S_P):
    return Paragraph(escape(str(text)).replace("\n", "<br/>") if text is not None else "", style)


def _num(v, unit=""):
    if v is None or v == "":
        return "—"
    try:
        return f"{int(v):,}{unit}"
    except (TypeError, ValueError):
        return f"{v}{unit}"


def _table(header, rows, widths, center_from=None):
    """header: 列名、rows: 文字列の行、widths: 本文幅に対する割合。center_from 以降の列は中央寄せ。"""
    cw = [BODY_W * w / sum(widths) for w in widths]

    def cell(v, i, head=False):
        c = center_from is not None and i >= center_from
        return _p(v, (S_HEAD_C if c else S_HEAD) if head else (S_CELL_C if c else S_CELL))

    data = [[cell(h, i, True) for i, h in enumerate(header)]] + [[cell(v, i) for i, v in enumerate(r)] for r in rows]
    t = Table(data, colWidths=cw, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), HEAD_BG),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, LINE),
        ("BOX", (0, 0), (-1, -1), 0.4, LINE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]))
    return t


def _facts(pairs, cols=4):
    """(見出し, 値) を枠付きの小さな箱で並べる（ページの .facts と同じ見せ方）。"""
    cells = [[_p(k, S_SMALL), Paragraph(escape(str(v)), _st(10.5, INK, 13))] for k, v in pairs]
    rows = [cells[i:i + cols] for i in range(0, len(cells), cols)]
    rows[-1] += [""] * (cols - len(rows[-1]))
    t = Table([[c if c else "" for c in r] for r in rows], colWidths=[BODY_W / cols] * cols)
    t.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.4, LINE), ("INNERGRID", (0, 0), (-1, -1), 0.4, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    return t


def _qr(url: str, size: float) -> Drawing:
    w = QrCodeWidget(url, barLevel="M")
    x0, y0, x1, y1 = w.getBounds()
    d = Drawing(size, size, transform=[size / (x1 - x0), 0, 0, size / (y1 - y0), 0, 0])
    d.add(w)
    return d


def _header(name: str, sub: str, url: str, hp: str = ""):
    qr = 26 * mm
    left = [Paragraph('<font color="#12886D">MedilenZ</font>', _st(9, BRAND, 12)), Spacer(1, 2),
            _p(name, S_TITLE), Spacer(1, 3), _p(sub, S_SUB)] + ([_p(f"ホームページ：{hp}", S_SUB)] if hp else [])
    right = [_qr(url, qr), _p("スマホで読み取ると、このページの最新の内容を開けます", _st(6.2, MUTED, 8.5, alignment=1))]
    t = Table([[left, right]], colWidths=[BODY_W - qr - 8 * mm, qr + 8 * mm])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                           ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("ALIGN", (1, 0), (1, 0), "CENTER")]))
    return [t, Spacer(1, 2), _p(url, S_SMALL),
            Table([[""]], colWidths=[BODY_W], style=[("LINEBELOW", (0, 0), (-1, -1), 1.2, BRAND)]), Spacer(1, 4)]


# ── 診療科・診療時間（医療情報ネット） ──────────────────────────
def _hours(navi: dict, word: str) -> list:
    if not navi:
        return []
    out = [_p("営業時間" if word == "薬局" else "診療科・診療時間", S_H2)]
    if navi.get("specs"):
        out.append(_p("診療科：" + "・".join(navi["specs"]), S_P))
    if navi.get("closed") or navi.get("other"):
        out.append(_p(f"{'定休日' if word == '薬局' else '休診日'}：{navi.get('closed') or '—'}"
                      + (f"（{navi['other']}）" if navi.get("other") else ""), S_P))
    if navi.get("fix"):
        out.append(_p("お知らせ：" + navi["fix"]["text"], S_P))
    days = navi["days"]
    for g in navi["groups"]:
        block = []
        if g["specs"] and (len(navi["groups"]) > 1 or len(g["specs"]) < len(navi["specs"])):
            block.append(_p("・".join(g["specs"]), S_H3))
        rows = [[lab] + [c.replace("-", "〜") if c else "—" for c in cells] for lab, cells in g["rows"]]
        block.append(_table([""] + list(days), rows, [1.1] + [2] * len(days), center_from=1))
        block.append(Spacer(1, 4))
        out.append(KeepTogether(block))
    out.append(_p(f"{'薬局' if word == '薬局' else '医療機関'}が都道府県に報告した内容で、変わっていることがあります。"
                  f"{'行く' if word == '薬局' else '受診の'}前に確かめてください。", S_SMALL))
    out.append(_p(f"出典：「医療情報ネットのオープンデータ」（厚生労働省）（{navi['src_url']}）の"
                  f"{navi.get('as_of_label', '')}時点のデータを加工して作成", S_SMALL))
    return out


def _kijun_source(pref) -> str:
    if pref is None:
        return ""
    if pref["bureau"]:
        s = f"出典：「{pref['bureau_page']}」（{pref['bureau']}）（{pref['bureau_url']}）"
        if pref["used_on_label"]:
            s += f"（{pref['used_on_label']}に利用）"
    else:
        s = f"出典：{pref['name']}を管轄する地方厚生局「施設基準の届出受理状況」"
    return s + f"を加工して作成（{pref['as_of_label']}時点の名簿）"


def _changes(kd, month_label, head=None) -> list:
    if not kd:
        return []
    lab = {"新規": "新規", "変更": "区分の変更", "取り下げ": "取り下げ等"}
    rows = [[f"{month_label(r['prev_month'])}→{month_label(r['month'])}", lab.get(r["kind"], r["kind"]),
             (f"{r['prev_name']} → " if r["kind"] == "変更" else "") + r["kijun_name"]] for r in kd]
    return [_p("届出の動き（毎月の名簿の比較）", head or S_H2), _table(["名簿の時点", "動き", "届出"], rows, [2.2, 1.3, 6.5])]


# ── 病院・診療所（医科） ─────────────────────────────────────
def _work_env_table(work_env) -> list:
    """働く環境に関係する届出（app.WORK_ENV）。人材紹介の担当者が求職者に渡すPDFで特に使うので、ページと同じ内容を入れる。"""
    if not work_env:
        return []
    rows = [[g["group"], r["name"] + (f"（{'・'.join(r['details'])}）" if r["details"] else ""), r["desc"]]
            for g in work_env for r in g["rows"]]
    return [_p("働く環境に関係する届出", S_H3), _table(["まとまり", "届出", "どんなものか"], rows, [2.2, 3.4, 5.4]),
            _p("説明はMedilenZがまとめたもので、届出の要件そのものではありません。", S_SMALL)]


def medical(c: dict, url: str, jdate, month_label, src_urls: dict) -> list:
    """病院・診療所のページと同じ並び：概要 → 診療実績 → 職員・病棟 → 施設基準 → 診療時間（最後に出典）。
    病床機能報告の無い医療機関は、ページのタブと同じく 施設基準 → 診療実績（外来・DPC）→ 診療時間。"""
    f = c["f"]
    code10 = f"{f['pref_code']}1{f['code']}"
    area = f["area"] if f["area"] and not f["area"].startswith("（") else ""
    story = _header(f["name"], f"{f['ftype']}　{f['pref_name']}{f['address'] or ''}"
                    + (f"（二次医療圏：{area}）" if area else ""), url, (c["navi"] or {}).get("url", ""))
    story.append(_facts([("届け出ている施設基準", f"{f['n_kijun']} 種類"), ("医療機関コード（10桁）", code10),
                         (f"医療機関番号（{f['pref_name']}）", f["code"]), ("データ時点", c["pref"]["as_of_label"])]))
    b, d, g = c["byosho"], c["dpc"], c["gairai"]
    wd = b.get("wd") if b else None
    sg = b.get("surg") if b else None
    fl = b.get("flow") if b else None
    plan = c.get("plan")
    fmt = lambda v: "—" if v is None else ("＊" if v == "＊" else f"{v:,}")
    n1 = lambda v: "—" if v is None else (f"{int(v):,}" if float(v).is_integer() else f"{v:,.1f}")
    pct = lambda v: f"{v} %" if v is not None else "—"
    sources = []

    # ── 概要：どんな病院か ──
    if b:
        story.append(_p("概要", S_H2))
        # ページと同じく、今の名簿の入院料を先に（下の病床機能報告は前の年の7月1日時点で、改定の前の名前のことがある）
        if c.get("nyuin"):
            story.append(_p(f"届け出ている入院料（{c['pref']['as_of_label']}時点の届出）", S_H3))
            story.append(_table(["入院料", "病棟", "病床", "算定開始"], [[
                (f"{r['kubun']}\n{r['short']}" if r["kubun"]
                 else f"{r['short']}\n区分は公表されていません（参考：前の年の病床機能報告では{r['kubun_ref']}）" if r["kubun_ref"]
                 else r["short"] + (f"\n{r['variant']}" if r["variant"] else "")),
                str(r["wards"] or ""), f"{r['beds']:,}" if r["beds"] else "", jdate(r["start"]) or r["start_raw"] or ""]
                for r in c["nyuin"]], [6.2, 0.9, 1.1, 1.8], 1))
            story.append(Spacer(1, 6))
        else:
            story.append(_p(f"届け出ている入院料：{c['pref']['as_of_label']}時点の名簿には、入院料（入院基本料・特定入院料）の届出が載っていません。", S_P))
        story.append(_p(f"以下は{b['year']}年7月1日時点（{b['label']}）の病床機能報告による。", S_SMALL))
        rl = b.get("roles")
        if rl:
            story.append(_p("救急：" + ("・".join(x["name"] for x in rl["emerg"]) or "認定・告示なし")
                            + ("　承認：" + "・".join(x["name"] for x in rl["approve"]) if rl["approve"] else "")
                            + "（病院の報告）", S_P))
        st =sg["total"] if sg and sg["year"] == b["year"] else None
        story.append(_facts([("許可病床数", _num(b["total"], " 床")),
                             ("病床稼働率 ※", f"{b['occ']} %" if b["occ"] is not None else "—"),
                             ("常勤医師数", _num(b["doctors"], " 人")), ("常勤看護師数", _num(b["nurses"], " 人")),
                             ("救急車の受入（年間）", _num(b["ambulance"], " 件")),
                             ("手術（年間）", "＊" if st == "＊" else _num(st, " 件"))], cols=6))
        part = "、".join(f"非常勤{lab} {v}人" for lab, v in (("医師", b.get("doctors_p")), ("看護師", b.get("nurses_p"))) if v)
        if part:
            story.append(_p(f"{part}（常勤換算）", S_SMALL))
        if b["total"]:
            story.append(Spacer(1, 4))
            story.append(_p("病床機能の内訳：" + "　".join(f"{x['name']} {x['beds']:,}床（{x['pct']}%）" for x in b["funcs"]), S_P))
        if b.get("mix"):
            rows = [[m["fee"], str(m["n"]), f"{m['beds']:,}"] for m in b["mix"]]
            if plan and plan["n_idle"]:
                rows.append(["休棟中", str(plan["n_idle"]), f"{plan['idle_beds']:,}"])
            story.append(_p(f"病棟の構成（{b['year']}年7月1日時点の入院料ごと" + ("・令和8年度改定の前" if b["year"] < 2026 else "") + "）", S_H3))
            story.append(_table(["入院料", "病棟", "許可病床"], rows, [6.6, 1, 1.4], 1))
        mt = b.get("mix_trend")
        if mt:
            story.append(_p(f"病棟の構成の変化（{mt['years'][0]}〜{mt['years'][-1]}年の各7月1日時点・入院料ごとの許可病床数）", S_H3))
            if mt["changed"]:
                def _c(c):
                    return f"{c['beds']:,}" if c["beds"] is not None else "—"
                lab = {"new": "新たに", "gone": "なくなった"}
                rows = [[r["fee"]] + [_c(c) for c in r["cells"]]
                        + [lab.get(r["status"]) or (f"{r['diff']:+,}" if r["status"] == "chg" else "—")] for r in mt["rows"]]
                rows.append(["計"] + [f"{t:,}" for t in mt["totals"]] + [f"{mt['diff']:+,}" if mt["diff"] else "—"])
                head = ["入院料"] + [f"{y}年" + (" ※" if y in mt["missing"] else "") for y in mt["years"]] + ["増減"]
                n = len(mt["years"])
                story.append(_table(head, rows, [5.2 - 0.4 * max(n - 4, 0)] + [1] * n + [1.2], 1))
                story.append(_p(f"増減は{mt['first']}年と{mt['last']}年の比較。休棟中の病棟は含みません。診療報酬改定で名前や区分が変わった入院料は、"
                                "病院が変えていなくても別の行になります。"
                                + (f"※ {'年・'.join(map(str, mt['missing']))}年は入院料が空欄で報告された病棟が多いため、比べる対象から外しています。"
                                   if mt["missing"] else ""), S_SMALL))
            else:
                story.append(_p(f"{mt['years'][0]}〜{mt['years'][-1]}年で、入院料ごとの許可病床数は変わっていません。", S_SMALL))
        if plan:
            story.append(_p(f"休棟中の病棟・{plan['plan_year']}年の予定", S_H3))
            story.append(_table(["病棟", f"{plan['year']}年7月1日の機能", f"{plan['plan_year']}年7月1日の予定", "稼動病床が0床の理由（病院の記入）"],
                                [[f"{r['ward'] or '病棟'}（{r['beds']}床" + (f"・{r['kihon']}" if r["kihon"] else "") + "）",
                                  r["now"], r["plan"] + (f"（{r['kaigo']}）" if r["kaigo"] else ""), r["reason"] or ""]
                                 for r in plan["rows"]], [2.4, 2.2, 2.2, 3.4]))
            story.append(_p("病院が報告した内容のまま。", S_SMALL))
        if len(b["trend"]) > 1:
            story.append(_p("年度ごとの推移", S_H3))
            names = ["高度急性期", "急性期", "回復期", "慢性期"]
            head = ["報告年度", "許可病床数", "病床機能の内訳", "稼働率※", "常勤医師", "常勤看護師", "救急車受入"]
            story.append(_table(head,
                                [[t["label"], _num(t["total"]), " ".join(f"{n}{v}" for n, v in zip(names, t["beds"]) if v),
                                  f"{t['occ']}%" if t["occ"] is not None else "—", _num(t["doctors"]), _num(t["nurses"]),
                                  _num(t["ambulance"])] for t in b["trend"]],
                                [1.5, 1.2, 3.6, 1, 1, 1.1, 1.1], 1))
        story.append(_p("※ 病床稼働率＝在棟患者延べ数 ÷（許可病床数 × 365日）。病床機能報告の定義による。許可病床数は高度急性期〜慢性期の"
                        "病棟の合計（休棟中の病棟を除く）で各年度の7月1日時点、在棟患者延べ数はその前年度1年間の実績のため、期間が1年ずれています。"
                        "救急車・手術・入院と退院の件数は前年度4月〜3月の1年間の実績。", S_SMALL))
        sources.append(f"出典：「病床機能報告」（厚生労働省）（{src_urls['病床機能報告']}）の{b['years']}分を加工して作成")

    # ── 診療実績：どれだけ・どんな患者を診ているか（ページと同じく、病床機能報告が無い医療機関では施設基準の後） ──
    def care_part() -> list:
        story = []
        if (b and (sg or fl or b["equipment"] or b["ambulance"] is not None)) or d or g:
            story.append(_p("診療実績", S_H2))
            if b and (b["ambulance"] is not None or fl):
                story.append(_p(f"救急・入院と退院（{b['period']}）", S_H3))
                items = [f"救急車の受入 {b['ambulance']:,}件"] if b["ambulance"] is not None else []
                if fl:
                    items.append(f"予定外の救急医療入院 {fl['emerg']:,}人")
                    if fl["births"] or fl["births_masked"]:
                        items.append("分娩件数 " + (f"{fl['births']:,}件" + ("＋" if fl["births_masked"] else "") if fl["births"] else "＊"))
                story.append(_p("、".join(items), S_P))
                if fl and fl["dis_total"]:
                    story.append(_p(f"病棟から退院した患者の行き先（{fl['dis_total']:,}人）：" + "　".join(
                        f"{x['label']} {x['n']:,}人（{x['pct']}%）" for x in fl["dis"]), S_P))
                if wd and wd.get("home"):
                    story.append(_p(f"退院後1か月以内の在宅医療の予定（{wd['home_total']:,}人）：" + "　".join(
                        f"{x['label']} {x['n']:,}人（{x['pct']}%）" for x in wd["home"]), S_P))
                if fl:
                    story.append(_p("入院と退院は各病棟の数の合計（院内の転棟は含まない）。", S_SMALL))
            if sg:
                story.append(_p(f"手術（{sg['period']}）", S_H3))
                story.append(_p("、".join(f"{x['label']} {fmt(x['n'])}" + ("" if x["n"] == "＊" else "件") for x in sg["main"]), S_P))
                if sg["organs"]:
                    story.append(_table(["部位", "手術", "うち全身麻酔"],
                                        [[o["label"], fmt(o["n"]), fmt(o["ga"])] for o in sg["organs"]], [5, 1.6, 1.6], 1))
                if sg["has_mask"]:
                    story.append(_p("＊は年間10件以下で件数が公表されていないもの。", S_SMALL))
            if d:
                story.append(_p(f"退院患者の内訳（DPC、{d['label']}・{d['period']}の退院患者）", S_H3))
                story.append(_p(d["kind"] + (f"　DPC算定病床数 {d['beds']:,}床" if d.get("beds") else ""), S_SMALL))
                story.append(_facts([("退院患者数（年間）", _num(d["total"], " 件"))]
                                    + [(x["label"], f"{x['n']:,} 件（{x['pct']}%）" if x["n"] is not None else "—") for x in d["procs"]], cols=3))
                if d["mdc"]:
                    story.append(Spacer(1, 4))
                    story.append(_table(["疾患の分野（主要診断群）", "手術あり", "手術なし", "計"],
                                        [[m["label"], _num(m["surg"]), _num(m["nosurg"]), _num(m["known"]) + ("＋" if m["partial"] else "")]
                                         for m in d["mdc"]], [6, 1.3, 1.3, 1.3], 1))
                    story.append(_p("「—」は10件未満のため公表されていない件数（「＋」の付いた計は公表されている件数だけの合計）。", S_SMALL))
                dd = d.get("dis")
                if dd:
                    tx = dd.get("tx")
                    if tx:
                        story.append(_p(f"治療ごとの退院患者数（DPC、{tx['label']}・多い順）", S_H3))
                        tys = tx.get("years") or []
                        tps = tx.get("year_periods") or [""] * len(tys)
                        story.append(_table(["治療"] + [f"{a}\n{b}" for a, b in zip(tys, tps)]
                                            + [f"{tx['label']}\n{tx.get('period', '')}" if tys else "件数", f"{f['pref_name']}内"],
                                            [[x["name"]] + [f"{v:,}" if v is not None else "—" for v in x["past"]]
                                             + [f"{x['n']:,}", f"{x['rank']}位／{x['n_pref']}"] for x in tx["rows"][:20]],
                                            [7] + [1.6] * len(tys) + [1.6, 1.6], 1))
                        story.append(_p("電子点数表で、ほかの手術と区分が分かれている治療だけを数える（1回の入院は主な1つの区分にだけ数える）。"
                                        "「—」は10件未満か、その年度の点数表で分けられないもの。"
                                        + ("多い20の治療まで。" if len(tx["rows"]) > 20 else ""), S_SMALL))
                    story.append(_p(f"病気ごとの退院患者数（DPC、{d['label']}・疾患別手術別集計）", S_H3))
                    ys = dd.get("years") or []
                    yps = dd.get("year_periods") or [""] * len(ys)
                    story.append(_table(["病気（診断群分類）"] + [f"{a}\n{b}" for a, b in zip(ys, yps)]
                                        + [f"{dd['label']}\n{dd.get('period', '')}" if ys else "件数", "主な手術の区分"],
                                        [[x["name"] + {1: "（悪性腫瘍）", 2: "（良性を含む腫瘍）"}.get(x["cancer"], "")]
                                         + [f"{v:,}" if v is not None else "—" for v in x.get("past", [])]
                                         + [f"{x['total']:,}", "、".join(f"{s['label']} {s['n']:,}" for s in x["surg"]) or "—"]
                                         for x in dd["rows"][:30]], [5] + [1.6] * len(ys) + [1.6, 5]))
                    story.append(_p("件数は退院ごと（同じ人が何度も入院すると、その回数だけ数える）で、1回の入院は行った手術のうち"
                                    "主な1つの区分にだけ数える。10件未満の区分は公表されないため含まない。「そのほかの手術」は輸血だけの入院を除く。"
                                    "DPCの対象外の病棟との間で移った入院や、在院日数1日以下の入院は含まれない。"
                                    + ("前の年度は、診断群分類の改定で病気の名前が変わったものは「—」。" if ys else "")
                                    + ("件数の多い30の病気まで。" if len(dd["rows"]) > 30 else ""), S_SMALL))
                    sources.append(f"出典：「診断群分類（DPC）電子点数表」（厚生労働省）（{src_urls.get('DPC電子点数表', '')}）を加工して作成（手術の区分の名前）")
                sources.append(f"出典：{d['sources']}（厚生労働省）（{src_urls['DPC']}）を加工して作成")
            if g:
                story.append(_p(f"外来（{g['label']}）", S_H3))
                if g.get("owner"):
                    story.append(_p(f"設置主体：{g['owner']}", S_SMALL))
                story.append(_facts([("初診患者数（年間）", _num(g["n_first"], " 人")), ("紹介率 ※1", pct(g["referral_rate"])),
                                     ("逆紹介率 ※1", pct(g["back_rate"])), ("紹介受診重点外来（初診）※2", pct(g["focus_first"])),
                                     ("紹介受診重点外来（再診）※2", pct(g["focus_re"]))], cols=5))
                story.append(_p("※1 紹介率＝紹介患者数 ÷ 初診患者数、逆紹介率＝逆紹介患者数 ÷ 初診患者数（外来機能報告の定義）。"
                                "※2 初診（再診）の外来の患者延べ数のうち、紹介受診重点外来の患者延べ数の割合。", S_SMALL))
                sources.append(f"出典：「外来機能報告」（厚生労働省）（{src_urls['外来機能報告']}）の{g['years']}分を加工して作成")
            if b and b["equipment"]:
                story.append(_p(f"主な医療設備（{b['year']}年7月1日時点）", S_H3))
                story.append(_p("、".join(f"{e['label']} {e['n']}台" + (f"（{e['detail']}）" if e.get("detail") else "")
                                         for e in b["equipment"]), S_P))
        return story

    if b:
        story += care_part()

    # ── 職員・病棟：どんな体制で働いているか ──
    if b:
        story.append(_p("職員・病棟", S_H2))
        story.append(_p(f"職員（病院全体・常勤・{b['year']}年7月1日時点）", S_H3))
        items = []
        if b["doctors"] is not None:
            items.append(f"医師 {b['doctors']:,}人" + (f"（ほかに非常勤 {b['doctors_p']}人）" if b.get("doctors_p") else ""))
        if b["nurses"] is not None:
            items.append(f"看護師 {b['nurses']:,}人" + (f"（ほかに非常勤 {b['nurses_p']}人）" if b.get("nurses_p") else ""))
        items += [f"{lab} {n:,}人" for lab, n in b["staff"]]
        if items:
            story.append(_p("、".join(items), S_P))
            if b.get("doctors_p") or b.get("nurses_p"):
                story.append(_p("非常勤は常勤換算。", S_SMALL))
        if wd:
            story.append(_p(f"病棟の職員（常勤換算・{wd['year']}年7月1日時点）", S_H3))
            story.append(_p("、".join(f"{t['label']} {n1(t['n'])}人" + (f"（100床あたり {t['per100']}人）" if t["per100"] is not None else "")
                                     for t in wd["totals"]), S_P))
            story.append(_p("その病棟で勤務時間の概ね8割以上働く職員（常勤の人数＋非常勤の常勤換算）。"
                            f"100床あたり＝人数÷許可病床数（{wd['beds']:,}床）×100。", S_SMALL))
            story.append(_p(f"病棟ごとの職員・診療科（{len(wd['wards'])}病棟）", S_H3))
            story.append(_table(["病棟", "許可病床", "主な診療科", "1日平均入院患者"],
                                [[f"{w['ward']}（{w['func'] or '—'}・{w['fee'] or '—'}）", _num(w["beds"]), w["dept"] or "—", n1(w["daily"])]
                                 for w in wd["wards"]], [4.2, 1, 3.6, 1.4], 3))

            def staff_cell(w, k):
                if w["staff"][k] is None:
                    return "—"
                v = f"{n1(w['staff'][k])}人"
                if w["staff"][k] and w["per"][k] is not None:
                    v += f"\n100床 {w['per'][k]}"
                if w["z"][k]:
                    v += f"\n偏差値 {w['z'][k]}"
                return v
            story.append(_table(["病棟"] + [lab for _, lab in wd["cols"]],
                                [[w["ward"]] + [staff_cell(w, k) for k, _ in wd["cols"]] for w in wd["wards"]],
                                [2.6] + [1] * len(wd["cols"]), 1))
            story.append(_p(f"1日平均入院患者＝在棟患者延べ数÷365（{wd['period']}）。100床＝許可病床100床あたり。偏差値は、100床あたりの人数が"
                            "同じ入院料の全国の病棟の中でどのあたりかを、中央値と四分位範囲で表したもの（50が真ん中。報告された人数の比較で、"
                            f"医療の質の評価ではありません。計算方法：{url.rsplit('/facility/', 1)[0]}/method#ward-score）。", S_SMALL))
        elif b["wards"]:
            story.append(_p(f"病棟ごとの機能区分と入院基本料（{len(b['wards'])}病棟）", S_H3))
            story.append(_table(["機能区分", "入院基本料・特定入院料", "許可病床数"],
                                [[w["func"] or "—", w["fee"] or "—", _num(w["beds"])] for w in b["wards"]], [1.6, 6, 1.4], 2))
        story += _work_env_table(c.get("work_env"))
        if wd and wd["nd"]:
            story.append(_p("重症度、医療・看護必要度の基準を満たす患者の割合（年間）", S_H3))
            story.append(_table(["病棟"] + wd["nd_items"],
                                [[f"{x['ward']}（{x['group']}の基準" + (f"・必要度{x['method']}" if x["method"] else "") + "）"]
                                 + [f"{v}%" if v else "—" for v in x["vals"]] for x in wd["nd"]],
                                [3.6] + [1.2] * len(wd["nd_items"]), 1))
        if wd and wd["rh"]:
            story.append(_p(f"リハビリテーション（{wd['period']}）", S_H3))
            story.append(_table(["病棟", "常勤PT", "常勤OT", "常勤ST", "1日平均単位数", "リハビリを行った割合", "実績指数"],
                                [[f"{x['ward']}（{x['fee']}）" + (f" 人員の主な基準：{x['req']}" if x["req"] else ""),
                                  n1(x["pt"]), n1(x["ot"]), n1(x["st"]), n1(x["units"]) if x["units"] else "—",
                                  f"{x['rate']}%" if x["rate"] else "—",
                                  f"{n1(x['index'])}（{x['index_month']}）" if x["index"] is not None else "—"]
                                 for x in wd["rh"]], [4.6, 0.9, 0.9, 0.9, 1.2, 1.3, 1.6], 1))

    # ── 施設基準：何を届け出ているか ──
    story.append(_p(f"施設基準（{f['n_kijun']}種類）", S_H2))
    if not b:
        story += _work_env_table(c.get("work_env"))
    story += _changes(c["kd"], month_label, S_H3)
    story.append(_p("施設基準の届出一覧", S_H3))
    rows, last = [], None
    for x in c["filings"]:
        if x["section"] != last:
            rows.append([f"［{x['section']}］", "", "", "", ""])
            last = x["section"]
        kubun = x["kubun"] or (f"（参考）{x['kubun_ref']}" if x["kubun_ref"] else "")
        if x["other"]:
            kubun = (kubun + " " if kubun else "") + x["other"]
        rows.append([x["kijun"], kubun, x["beds_text"], jdate(x["start_date"]) or (x["start_raw"] or ""),
                     f"{x['symbol'] or ''}{x['juri_no'] or ''}"])
    story.append(_table(["施設基準（受理届出名称）", "区分・内訳", "病棟・病床", "算定開始日", "受理番号"], rows, [4.4, 2.5, 1.5, 1.4, 1.9]))
    if any(x["kubun_ref"] and not x["kubun"] for x in c["filings"]):
        story.append(_p("（参考）の区分は、区分が公表されていない届出に厚生労働省「病床機能報告」の病棟の入院基本料を加工して補った値で、"
                        "その後に届出を出し直した場合は変わっていることがあります。", S_SMALL))
    sources.insert(0, _kijun_source(c["pref"]))
    if not b:
        story += care_part()

    # ── 診療時間（医療情報ネット。出典はこの中に書く） ──
    story += _hours(c["navi"], "医療機関")

    story.append(_p("データの出典", S_H2))
    story += [_p(s, S_SMALL) for s in sources if s]
    return story


# ── 訪問用の1枚（病院・診療所） ─────────────────────────────
def _two(left: list, right: list):
    """2列に並べる（左右それぞれ flowable のリスト）。"""
    gap = 5 * mm
    w = (BODY_W - gap) / 2
    t = Table([[left or "", "", right or ""]], colWidths=[w, gap, w])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                           ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0)]))
    return t


def _mini(header, rows, widths, center_from=None):
    """2列の中に入れる小さい表（幅は列の幅に合わせる）。"""
    w = (BODY_W - 5 * mm) / 2
    cw = [w * x / sum(widths) for x in widths]

    def cell(v, i, head=False):
        c = center_from is not None and i >= center_from
        return _p(v, (S_HEAD_C if c else S_HEAD) if head else (S_CELL_C if c else S_CELL))
    t = Table([[cell(h, i, True) for i, h in enumerate(header)]] + [[cell(v, i) for i, v in enumerate(r)] for r in rows],
              colWidths=cw, repeatRows=1)
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), HEAD_BG), ("LINEBELOW", (0, 0), (-1, -1), 0.4, LINE),
                           ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 2.5),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5), ("LEFTPADDING", (0, 0), (-1, -1), 3),
                           ("RIGHTPADDING", (0, 0), (-1, -1), 3)]))
    return t


def _variant(v) -> str:
    """同じ名前の入院料が2行ある時の見分け（名簿の届出名の末尾の括弧）を短くする。"""
    if not v:
        return ""
    if "新たに" in v:
        return "（令和8年6月以降に新たに算定）"
    if "上記以外" in v:
        return "（上記以外）"
    return v


def brief(c: dict, url: str, jdate, month_label, src_urls: dict, n: int = 9) -> list:
    """訪問用の1枚：どんな医療機関か（規模・入院料・病棟の変化・主な治療・最近の届出の動き・診療科）をA4の1枚にまとめる。
    数字はページと同じ値。全部はQRコードからページで見る。"""
    f = c["f"]
    b, d, navi = c["byosho"], c["dpc"], c["navi"]
    area = f["area"] if f["area"] and not f["area"].startswith("（") else ""
    story = _header(f["name"], f"{f['ftype']}　{f['pref_name']}{f['address'] or ''}" + (f"（二次医療圏：{area}）" if area else ""),
                    url, (navi or {}).get("url", ""))
    sg = b.get("surg") if b else None
    st_ = sg["total"] if sg and sg["year"] == b["year"] else None
    facts = []
    if b:
        facts += [("許可病床数", _num(b["total"], " 床")), ("病床稼働率 ※", f"{b['occ']} %" if b["occ"] is not None else "—"),
                  ("常勤医師数", _num(b["doctors"], " 人")), ("常勤看護師数", _num(b["nurses"], " 人")),
                  ("救急車の受入（年間）", _num(b["ambulance"], " 件")), ("手術（年間）", "＊" if st_ == "＊" else _num(st_, " 件"))]
    if d:
        facts.append(("退院患者数（DPC・年間）", _num(d["total"], " 件")))
    facts.append(("届け出ている施設基準", f"{f['n_kijun']} 種類"))
    story.append(_facts(facts, cols=4))
    notes = []
    if b:
        notes.append(f"病床・職員・救急は{b['year']}年7月1日時点（{b['label']}の病床機能報告。件数は前年度の実績）")
    if d:
        notes.append(f"退院患者数はDPC（{d['label']}）")
    rl = b.get("roles") if b else None
    if rl:
        story.append(Spacer(1, 4))
        story.append(_p("救急：" + ("・".join(x["name"] for x in rl["emerg"]) or "認定・告示なし")
                        + ("　承認：" + "・".join(x["name"] for x in rl["approve"]) if rl["approve"] else ""), S_P))
    story.append(Spacer(1, 2))

    # 入院料（今の名簿）｜ 病棟の構成の変化（病床機能報告）
    left, right = [], []
    ny = c.get("nyuin") or []
    if ny:
        left.append(_p(f"届け出ている入院料（{c['pref']['as_of_label']}時点）", S_H3))
        left.append(_mini(["入院料", "病床"], [[(r["kubun"] or r["short"]) + _variant(r.get("variant")),
                                                f"{r['beds']:,}" if r["beds"] else ""]
                                               for r in ny[:n]], [5, 1], 1))
        if len(ny) > n:
            left.append(_p(f"ほか{len(ny) - n}件（すべてはページで）", S_SMALL))
    mt = b.get("mix_trend") if b else None
    if b and b.get("funcs") and b["total"]:
        right.append(_p(f"病床機能（{b['year']}年7月1日時点）", S_H3))
        right.append(_p("　".join(f"{x['name']} {x['beds']:,}床" for x in b["funcs"] if x["beds"]), S_P))
    if mt and mt["changed"]:
        ch = [r for r in mt["rows"] if r["status"] in ("new", "gone", "chg") and r["fee"] != "入院料の記載なし"]
        if ch:
            right.append(_p(f"病棟の構成の変化（{mt['first']}→{mt['last']}年・許可病床数）", S_H3))
            lab = lambda r: "新たに" if r["status"] == "new" else "なくなった" if r["status"] == "gone" else f"{r['diff']:+,}床"
            right.append(_mini(["入院料", "変化"], [[r["fee"], lab(r)] for r in ch[:n - 2]], [4.6, 1.4], 1))
            if len(ch) > n - 2:
                right.append(_p(f"ほか{len(ch) - n + 2}件", S_SMALL))
    if left or right:
        story.append(_two(left, right))

    # 主な治療（DPC）｜ 最近の届出の動き
    left, right = [], []
    tx = ((d or {}).get("dis") or {}).get("tx") if d else None
    if tx and tx.get("rows"):
        left.append(_p(f"主な治療（DPC・{tx['label']}の退院患者数）", S_H3))
        left.append(_mini(["治療", "件数", f"{f['pref_name']}内"],
                          [[x["name"], f"{x['n']:,}", f"{x['rank']}位"] for x in tx["rows"][:n - 2]], [4.2, 1, 1], 1))
    kd = c.get("kd") or []
    if kd:
        labk = {"新規": "新規", "変更": "区分の変更", "取り下げ": "取り下げ等"}
        right.append(_p("最近の届出の動き（毎月の名簿の比較）", S_H3))
        right.append(_mini(["名簿", "動き", "届出"], [[month_label(r["month"]), labk.get(r["kind"], r["kind"]),
                                                     (f"{r['prev_name']} → " if r["kind"] == "変更" else "") + r["kijun_name"]]
                                                    for r in kd[:n - 1]], [1.3, 1.2, 4]))
        if len(kd) > n - 1:
            right.append(_p(f"ほか{len(kd) - n + 1}件", S_SMALL))
    if left or right:
        story.append(_two(left, right))

    if navi and navi.get("specs"):
        sp = navi["specs"]
        story.append(_p("診療科", S_H3))
        story.append(_p("・".join(sp[:24]) + (f" ほか{len(sp) - 24}科" if len(sp) > 24 else "")
                        + (f"　（休診日：{navi['closed']}）" if navi.get("closed") else ""), S_P))
    story.append(Spacer(1, 6))
    story.append(_p("すべての届出・診療実績・職員・診療時間は、右上のQRコードからページで見られます。"
                    + ("　※ 病床稼働率＝在棟患者延べ数÷（許可病床数×365日）。" if b else "")
                    + "　".join([""] + notes), S_SMALL))
    src = [_kijun_source(c["pref"])]
    if b:
        src.append(f"厚生労働省「病床機能報告」（{src_urls.get('病床機能報告', '')}）")
    if d:
        src.append(f"厚生労働省「DPC」（{src_urls.get('DPC', '')}）")
    if navi:
        src.append(f"厚生労働省「医療情報ネット」オープンデータ（{navi.get('src_url', '')}）")
    story.append(_p("　".join(s for s in src if s) + "を加工して作成。", S_SMALL))
    return story


def brief_pdf(c: dict, url: str, jdate, month_label, src_urls: dict, title: str, site_url: str) -> bytes:
    """訪問用の1枚を作る。1ページに収まらなければ、表の行数を減らして作り直す。"""
    for n in (9, 7, 5, 4, 3):
        data = render(brief(c, url, jdate, month_label, src_urls, n), title, site_url)
        if len(re.findall(rb"/Type\s*/Page\b(?!s)", data)) <= 1:
            return data
    return data


# ── 歯科診療所・薬局 ───────────────────────────────────────
def other(c: dict, url: str, jdate, month_label) -> list:
    K, f = c["K"], c["f"]
    story = _header(f["name"], f"{K.word}　{f['pref_name']}{f['address'] or ''}", url, (c["navi"] or {}).get("url", ""))
    story.append(_facts([(K.col1, K.v1(f["kihon"]) if f["kihon"] else "届出なし"),
                         (K.col2, K.v2(f["chiiki"]) if f["chiiki"] else "届出なし"),
                         ("医療機関コード（10桁）", f["id"]),
                         ("データ時点", c["pref"]["as_of_label"] if c["pref"] else "—")]))
    story += _hours(c["navi"], K.word)
    story.append(_p(f"届け出ている施設基準（{c['n_filings']}種類）", S_H2))
    for g in c["groups"]:
        story.append(_p(g["label"], S_H3))
        story.append(_table(["届出", "どんなものか", "受理番号", "算定開始"],
                            [[r["name"] + (f"（{r['symbol']}）" if r.get("symbol") else ""), r.get("desc", ""),
                              r.get("juri_no") or "", jdate(r.get("start_date"))] for r in g["rows"]], [3.6, 5, 1.3, 1.5]))
    story.append(_p("説明はMedilenZがまとめたもので、届出の要件そのものではありません。", S_SMALL))
    story.append(_p(_kijun_source(c["pref"]), S_SMALL))
    story += _changes(c["kd"], month_label)
    return story


def render(story: list, title: str, site_url: str) -> bytes:
    made = time.strftime("%Y年%-m月%-d日")
    foot = (f"MedilenZ（{site_url.replace('https://', '')}）が公表データを編集・加工して作成。"
            f"厚生労働省・地方厚生局が作成したものではありません。　{made}作成")

    def on_page(canvas, doc):
        canvas.saveState()
        canvas.setFont(FONT, 6.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 8 * mm, foot)
        canvas.drawRightString(PAGE_W - MARGIN, 8 * mm, f"{doc.page}")
        canvas.restoreState()

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=12 * mm,
                            bottomMargin=14 * mm, title=title, author="MedilenZ", subject=title)
    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    return buf.getvalue()
