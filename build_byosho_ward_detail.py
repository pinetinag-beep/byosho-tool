"""病床機能報告（病棟票）から、病棟ごとの詳細を取り出す。

これまでの取込み（build_byosho_r7.py・build_byosho_plan.py）は、機能区分・入院料・病床数・入退院の数と
翌年の予定だけを使い、病棟票の残りの列（約770列のうち大半）は捨てていた。病院ページの病棟一覧と
検索結果の「列を追加する」に出すため、次の項目を病棟ごとにまとめる（byosho_ward_detail_cache.parquet）。

  - 病棟部門の職員数（看護師・准看護師・看護補助者・助産師・理学療法士・作業療法士・言語聴覚士・
    薬剤師・臨床工学技士・管理栄養士。常勤は実人数、非常勤は常勤換算。7月1日時点）
  - 主とする診療科（5割を超える患者を診る診療科。無ければ「複数の診療科で活用」と上位3つ）
  - 建物の建築時期・構造
  - 在棟患者延べ数（1日平均の入院患者数の計算に使う）
  - 退院患者数と、退院後1か月以内の在宅医療の予定（年間）
  - 一般病棟用の重症度、医療・看護必要度の基準を満たす患者の割合（年間）と評価方法
  - リハビリテーションの状況（実施した患者の割合・平均単位数・回復期リハビリテーション病棟の
    退院患者数と重症・改善の患者数・リハビリテーション実績指数）

定義は「病床機能報告 報告様式１ 確認・記入要領」による（病棟部門の職員＝勤務時間の概ね8割以上を
その病棟で勤務する職員）。値は病院の報告のまま入れ、補正しない。

    python build_byosho_ward_detail.py --dir byosho_file_R7
    （病棟票の7地域ファイル。ファイル名は自由。病院票・様式2は列が無いので自動で読み飛ばす）

年度は「7月1日時点の機能」の列名の年で決める（ファイル名やIDは信用しない。CLAUDE.md「年度ラベルの落とし穴」）。
"""
from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from pathlib import Path

import pandas as pd

OUT = Path(__file__).resolve().parent / "byosho_ward_detail_cache.parquet"

# 病棟部門の職員数（列名の頭, 出力の列名の頭）
STAFF = [("看護師", "ns"), ("准看護師", "jn"), ("看護補助者", "ah"), ("助産師", "mw"),
         ("理学療法士", "pt"), ("作業療法士", "ot"), ("言語聴覚士", "st"), ("薬剤師", "ph"),
         ("臨床工学技士", "ce"), ("管理栄養士", "rd")]

# 重症度、医療・看護必要度の項目のまとまり（2行目の見出しに含まれる語, 出力の頭）
ND_GROUPS = [("急性期一般入院基本料", "nd1"), ("地域包括ケア病棟入院料", "nd2"), ("総合入院体制加算", "nd3")]
# まとまりの中の年間の6項目（見出しの頭。13列ごと＝年間＋12か月）
ND_ITEMS = ["Ａ得点が１点以上の患者割合", "Ａ得点が２点以上の患者割合",
            "Ａ得点が２点以上かつＢ得点が３点以上の患者割合", "Ａ得点が３点以上の患者割合",
            "Ｃ得点が１点以上の患者割合",
            "Ａ得点が２点以上かつＢ得点が３点以上またはＡ得点が３点以上またはＣ得点が１点以上の患者割合"]


def _norm(x) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(x)) if x is not None else "").strip()


def read_ward_file(path: Path) -> pd.DataFrame | None:
    raw = pd.read_excel(path, header=None, dtype=str)
    head = [_norm(x) if pd.notna(x) else "" for x in raw.iloc[4]]
    grp = [_norm(x) if pd.notna(x) else "" for x in raw.iloc[1]]
    data = raw.iloc[6:].reset_index(drop=True)

    def first(pred, after: int = 0) -> int | None:
        for j in range(after, len(head)):
            if pred(head[j]):
                return j
        return None

    now = first(lambda h: "7月1日時点の機能" in h)
    code = first(lambda h: "オープンデータ" in h and "医療機関コード" in h)
    if now is None or code is None:
        return None   # 病院票・様式2など
    year = int(re.search(r"(20\d\d)", head[now]).group(1))

    def col(j):
        return data.iloc[:, j] if j is not None else pd.Series([None] * len(data))

    def num(j):
        return pd.to_numeric(col(j), errors="coerce")

    def text(j):
        return col(j).fillna("").astype(str).map(lambda s: unicodedata.normalize("NFKC", s).strip()).replace(
            {"-": "", "nan": "", "－": ""})

    out = pd.DataFrame({
        "year": year,
        "code": col(code).astype(str).str.strip().str.zfill(10),
        "wcode": text(first(lambda h: h.startswith("病棟コード"))),
        "ward": text(first(lambda h: h == "病棟名")),
        "func": text(now),
        "fee": text(first(lambda h: h == "算定する入院基本料・特定入院料")),
        "built": text(first(lambda h: h == "建築時期")),
        "structure": text(first(lambda h: h == "構造")),
        "dept": text(first(lambda h: h == "主とする診療科")),
    })
    out["beds"] = (num(first(lambda h: h == "一般病床_許可病床")).fillna(0)
                   + num(first(lambda h: h == "療養病床_許可病床")).fillna(0))
    for k in (1, 2, 3):
        out[f"dept{k}"] = text(first(lambda h, k=k: h == f"複数ある場合、上位3つ_{k}位"))
    for lab, key in STAFF:
        out[f"{key}_f"] = num(first(lambda h, lab=lab: h == f"{lab}_常勤"))
        out[f"{key}_p"] = num(first(lambda h, lab=lab: h == f"{lab}_非常勤"))
    out["days"] = num(first(lambda h: h.startswith("在棟患者延べ数") and "年間" in h)
                      or first(lambda h: h.startswith("在棟患者延べ数")))
    dis = first(lambda h: h == "退院患者数(年間)")
    out["dis_total"] = num(dis)
    for key, head_s in [("dis_nohome", "退院後1か月以内に在宅医療を必要としない"),
                        ("dis_self", "退院後1か月以内に自院が在宅医療を提供する"),
                        ("dis_other", "退院後1か月以内に他施設が在宅医療を提供する"),
                        ("dis_unknown", "退院後1か月以内に在宅医療の実施予定が不明")]:
        out[key] = num(first(lambda h, s=head_s: h.startswith(s), after=dis or 0))

    # 重症度、医療・看護必要度：評価方法（月別。最後に書かれた月の方法）と、まとまりごとの年間の割合
    methods = [j for j, h in enumerate(head) if "重症度、医療・看護必要度の評価方法" in h]
    if methods:
        m = data.iloc[:, methods].apply(lambda s: s.map(lambda v: _norm(v) if pd.notna(v) and _norm(v) not in ("", "-", "0") else None))
        out["nd_method"] = m.apply(lambda r: next((v for v in reversed(list(r)) if v), ""), axis=1)
        out["nd_method"] = out["nd_method"].str.extract(r"(Ⅰ|Ⅱ|I{1,2})$", expand=False).fillna("").replace(
            {"I": "Ⅰ", "II": "Ⅱ"})
    else:
        out["nd_method"] = ""
    for word, key in ND_GROUPS:
        g = next((j for j, s in enumerate(grp) if word in s), None)
        if g is None:
            sys.exit(f"{path.name}: 必要度のまとまり「{word}」が見つかりません")
        for i, item in enumerate(ND_ITEMS):
            j = g + 13 * i
            if not head[j].startswith(_norm(item)):
                sys.exit(f"{path.name}: 必要度の列の並びが想定と違います（{j}列目: {head[j]} / 期待: {item}）")
            out[f"{key}_{i + 1}"] = num(j)

    out["rh_rate"] = num(first(lambda h: h == "リハビリテーションを実施した患者の割合"))
    out["rh_units"] = num(first(lambda h: h.startswith("平均リハビリテーション単位数")))
    out["rh_dis"] = num(first(lambda h: h == "過去1年間の総退院患者数"))
    out["rh_severe"] = num(first(lambda h: h.startswith("うち入院時の日常生活機能評価が10点以上")))
    out["rh_improved"] = num(first(lambda h: h.startswith("うち入院時に比較して退院時の日常生活機能評価")))
    idx = [j for j, h in enumerate(head) if h.startswith("リハビリテーション実績指数 ")]
    tgt = [j for j, h in enumerate(head) if h.startswith("うち、リハビリテーション実績指数の計算対象とした患者数 ")]
    if len(idx) != len(tgt) or not idx:
        sys.exit(f"{path.name}: リハビリテーション実績指数の列が想定と違います")
    # 報告された月（3か月ごと）のうち、最後に値（計算対象の患者がいる）がある月の実績指数
    months = [head[j].split(" ", 1)[1] for j in idx]
    vals = pd.DataFrame({m: num(j) for m, j in zip(months, idx)})
    ns = pd.DataFrame({m: num(j) for m, j in zip(months, tgt)})
    last_m = [next((m for m in reversed(months) if (ns.at[i, m] or 0) > 0), "") for i in range(len(data))]
    out["rh_index_month"] = last_m
    out["rh_index"] = [vals.at[i, m] if m else None for i, m in enumerate(last_m)]
    out["rh_index_n"] = [ns.at[i, m] if m else None for i, m in enumerate(last_m)]
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--out", default=str(OUT))
    a = ap.parse_args()
    parts = []
    for p in sorted(Path(a.dir).glob("*.xlsx")):
        d = read_ward_file(p)
        if d is None:
            print(f"  スキップ（病棟票ではない）: {p.name}")
            continue
        print(f"  {p.name}: {len(d):,}病棟（{d['year'].iloc[0]}年7月1日時点）")
        parts.append(d)
    if not parts:
        sys.exit("病棟票が見つかりません")
    df = pd.concat(parts, ignore_index=True)
    if df["year"].nunique() != 1:
        sys.exit(f"年度が混ざっています: {sorted(df['year'].unique())}")
    for c in df.columns:
        if df[c].dtype == object and c not in ("code", "wcode"):
            df[c] = df[c].astype("category") if df[c].nunique() < len(df) * 0.3 else df[c]
    df.to_parquet(a.out, index=False, compression="zstd")
    nurse = (df["ns_f"].fillna(0) + df["ns_p"].fillna(0))
    print(f"→ {a.out}: {len(df):,}病棟・{df['code'].nunique():,}病院"
          f"（看護師の報告あり {int((nurse > 0).sum()):,}・必要度あり {int((df['nd1_6'].fillna(0) > 0).sum()):,}"
          f"・実績指数あり {int(df['rh_index'].notna().sum()):,}）")


if __name__ == "__main__":
    main()
