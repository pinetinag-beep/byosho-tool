"""病床機能報告（病棟票）から、病棟ごとの「今の機能」「翌年の予定」「休棟中」「稼動病床数が0床である理由」を取り出す。

これまでの取込み（build_byosho_r7.py）は、今の機能が高度急性期・急性期・回復期・慢性期の病棟だけを使い、
休棟中の病棟と翌年の予定・理由の欄は捨てていた。人材紹介の担当者などが病院の今後の動きを知る手がかりとして、
それらだけを小さい表（byosho_plan_cache.parquet）にまとめる。理由の欄は病院が書いた文章をそのまま入れる。

    python build_byosho_plan.py --dir byosho_file_R7
    （病棟票の7地域ファイル。ファイル名は自由。病院票・様式2は列が無いので自動で読み飛ばす）

年度は「7月1日時点の機能」の列名の年で決める（ファイル名やIDは信用しない。CLAUDE.md「年度ラベルの落とし穴」）。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import pandas as pd

OUT = Path(__file__).resolve().parent / "byosho_plan_cache.parquet"


def _col(cols, *keys):
    for c in cols:
        if all(k in str(c) for k in keys):
            return c
    return None


def read_ward_file(path: Path) -> pd.DataFrame | None:
    df = pd.read_excel(path, header=4, skiprows=[5], dtype=str)
    cols = list(df.columns)
    now = _col(cols, "7月1日時点の機能")
    plan = _col(cols, "病床機能の予定")
    code = _col(cols, "オープンデータ", "医療機関コード")
    if not (now and plan and code):
        return None   # 病院票・様式2など
    year = int(re.search(r"(20\d\d)", str(now)).group(1))
    plan_year = int(re.search(r"(20\d\d)", str(plan)).group(1))
    num = lambda c: pd.to_numeric(df[c], errors="coerce").fillna(0) if c else 0
    out = pd.DataFrame({
        "year": year, "plan_year": plan_year,
        "code": df[code].astype(str).str.strip().str.zfill(10),
        "name": df[_col(cols, "医療機関名")],
        "ward": df[_col(cols, "病棟名")],
        "now": df[now].astype(str).str.strip(),
        "plan": df[plan].astype(str).str.strip(),
        "kaigo": df[_col(cols, "介護保険施設等へ移行予定")] if _col(cols, "介護保険施設等へ移行予定") else "",
        "reason": df[_col(cols, "稼動病床数が0床である理由")] if _col(cols, "稼動病床数が0床である理由") else "",
        "beds": num(_col(cols, "一般病床", "許可病床")) + num(_col(cols, "療養病床", "許可病床")),
        "kihon": df[_col(cols, "算定する入院基本料・特定入院料")] if _col(cols, "算定する入院基本料・特定入院料") else "",
    })
    for c in ("ward", "kaigo", "reason", "kihon", "name"):
        out[c] = out[c].fillna("").astype(str).str.strip().replace({"-": "", "nan": "", "－": ""})
    out["reason"] = out["reason"].str.replace("（改行）", " ", regex=False)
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
        print(f"  {p.name}: {len(d):,}病棟（{d['year'].iloc[0]}年7月1日時点・予定は{d['plan_year'].iloc[0]}年）")
        parts.append(d)
    if not parts:
        sys.exit("病棟票が見つかりません")
    df = pd.concat(parts, ignore_index=True)
    if df["year"].nunique() != 1:
        sys.exit(f"年度が混ざっています: {sorted(df['year'].unique())}")
    df["beds"] = df["beds"].astype(int)
    df.to_parquet(a.out, index=False)
    idle = df["now"].str.startswith("休棟")
    change = (df["now"] != df["plan"]) & ~idle
    print(f"→ {a.out}: {len(df):,}病棟（休棟中 {idle.sum():,}・翌年に予定が変わる {change.sum():,}・理由の記入 {(df['reason'] != '').sum():,}）")


if __name__ == "__main__":
    main()
