"""DPC退院患者調査の「疾患別手術別集計」（MDC01〜18）を、病院×病気（診断群分類の上6桁）×手術の区分ごとの
退院患者数にまとめる（dpc_disease_cache.parquet）。あわせて、その年度の「診断群分類（DPC）電子点数表」から、
手術の区分（診断群分類番号の9・10桁目）にどの手術（Kコード）が入るかの表（dpc_tree_cache.parquet）と、
病気（上6桁）にどのICD-10の病名が入るかの表（dpc_icd_cache.parquet。病気を病名で探すため）を作る。

使い方:
    python build_dpc_disease.py --year 2024 --dir <疾患別手術別集計_MDC*.xlsx を置いたフォルダ> --tree <電子点数表.xlsx>
    python build_dpc_disease.py --year 2024 --tree <電子点数表.xlsx> --tree-only   （電子点数表の表だけ）

- ファイルは厚生労働省「DPCの評価・検証等に係る調査「退院患者調査」の結果報告」（中央社会保険医療協議会 DPC評価分科会）の
  「（７）疾患別手術別集計_MDCxx」と、「診断群分類（DPC）電子点数表」（その年度の診療報酬改定の版）。
- 集計表の見出しは 1行目＝診断群分類の上6桁、2行目＝病気の名前、3行目＝件数／在院日数、4行目＝手術の区分
  （99＝手術なし、97＝電子点数表の定義にない手術、01〜＝電子点数表で定義された手術）。
- 「97（輸血以外の再掲）」は97の内数で、輸血（K920 輸血・K920-2 輸血管理料・K923 術中術後自己血回収術）だけの患者を
  除いた件数（集計条件について ⑦）。97の行の「件数_輸血以外」「平均在院日数_輸血以外」に入れる。厚生労働省の
  MDC別件数などは「輸血関連手技のみの症例は手術無し」と数えるので、病気の「手術あり」はこちらを使う。
- 「－」は10件未満と0件（集計条件について：「症例数が10症例未満および0件の医療機関は公表の対象外として‘－’マーク」）。
  0件と区別できないので行を作らない（件数として0とも扱わない）。97が公表され「輸血以外」が「－」の時は、その列を空にする。
- 年度の途中で統合・移転した病院は、同じ告示番号が2行ある（旧病院の行と、通番が「-」の新しい病院の行）。件数を合計し、
  平均在院日数は件数で重みを付けた平均にする。
- 同じ年度の行は入れ替える。見出しの形が想定と違ったら止まる。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import openpyxl
import pandas as pd

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "dpc_disease_cache.parquet"
TREE_OUT = ROOT / "dpc_tree_cache.parquet"
ICD_OUT = ROOT / "dpc_icd_cache.parquet"
BRANCH = re.compile(r"^\d\d$")
NON_TRANSFUSION = "97（輸血以外の再掲）"
_DUP_SHOWN: set[str] = set()


def parse_table(path: Path, year: int) -> pd.DataFrame:
    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb[wb.sheetnames[0]]
    it = ws.iter_rows(values_only=True)
    h = [next(it) for _ in range(4)]
    if h[3][0] != "告示番号" or h[3][2] != "施設名":
        raise SystemExit(f"{path.name}: 4行目の見出しが想定と違う（{h[3][:3]}）")
    cols, d6, name, kind = [], None, None, None
    for j in range(3, len(h[3])):
        if h[0][j]:
            d6, name = str(h[0][j]).strip(), str(h[1][j] or "").strip()
            if not re.fullmatch(r"\d{4}[\dx]{2}", d6):
                raise SystemExit(f"{path.name}: 診断群分類の上6桁でない見出し {d6!r}")
        if h[2][j]:
            kind = str(h[2][j]).strip()
            if kind not in ("件数", "在院日数"):
                raise SystemExit(f"{path.name}: 3行目の見出しが想定と違う（{kind!r}）")
        br = str(h[3][j]).strip() if h[3][j] is not None else ""
        if BRANCH.match(br):
            cols.append((j, d6, name, kind, br))
        elif br == NON_TRANSFUSION:
            cols.append((j, d6, name, kind, "97t"))
        else:
            raise SystemExit(f"{path.name}: 手術の区分でない見出し {br!r}")
    out, rows_of = [], {}
    for ri, r in enumerate(it):
        if not r[0]:
            continue
        kokuji = str(r[0]).strip()
        rows_of.setdefault(kokuji, []).append(str(r[2] or "").strip())
        for j, d6, name, kind, br in cols:
            v = r[j] if j < len(r) else None
            if v is None or v == "" or v == "-" or v == "－":
                continue
            if not isinstance(v, (int, float)):
                raise SystemExit(f"{path.name}: 数値でない値 {v!r}（告示番号{kokuji} {d6} {br}）")
            out.append((ri, kokuji, d6, name, kind, br, v))
    wb.close()
    dup = {k: v for k, v in rows_of.items() if len(v) > 1 and k not in _DUP_SHOWN}
    if dup:   # 年度の途中で統合・移転した病院は、同じ告示番号が2行ある（例：令和6年度の北光記念病院→カレス記念病院）
        _DUP_SHOWN.update(dup)
        print("  同じ告示番号の行を合計: " + "、".join(f"{k}（{'＋'.join(v)}）" for k, v in dup.items()))
    df = pd.DataFrame(out, columns=["ri", "告示番号", "dpc6", "疾患名", "kind", "手術", "v"])
    df = df.pivot_table(index=["ri", "告示番号", "dpc6", "疾患名", "手術"], columns="kind", values="v", aggfunc="first").reset_index()
    df = df.dropna(subset=["件数"])
    if "在院日数" not in df.columns:
        df["在院日数"] = float("nan")
    # 同じ告示番号の行は件数を足し、平均在院日数は件数で重みを付けた平均にする（1行だけの時は元の値のまま）
    df["_w"] = df["件数"].where(df["在院日数"].notna())
    df["_d"] = df["在院日数"] * df["件数"]
    g = df.groupby(["告示番号", "dpc6", "疾患名", "手術"], as_index=False).agg(
        件数=("件数", "sum"), _w=("_w", "sum"), _d=("_d", "sum"), _n=("件数", "size"), _first=("在院日数", "first"))
    g["平均在院日数"] = g["_first"].where(g["_n"] == 1, (g["_d"] / g["_w"]).where(g["_w"] > 0))
    df = g.drop(columns=["_w", "_d", "_n", "_first"])
    df["件数"] = df["件数"].astype(int)
    # 97（輸血以外の再掲）は97の行の列にする（区分として足すと二重に数える）
    key = ["告示番号", "dpc6", "手術"]
    nt = (df[df["手術"] == "97t"].assign(手術="97")[key + ["件数", "平均在院日数"]]
          .rename(columns={"件数": "件数_輸血以外", "平均在院日数": "平均在院日数_輸血以外"}))
    df = df[df["手術"] != "97t"]
    orphan = nt.merge(df[key], on=key, how="left", indicator=True)
    if (orphan["_merge"] == "left_only").any():
        raise SystemExit(f"{path.name}: 97が無いのに「{NON_TRANSFUSION}」がある行がある")
    df = df.merge(nt, on=key, how="left")
    bad = df[df["件数_輸血以外"] > df["件数"]]
    if len(bad):
        raise SystemExit(f"{path.name}: 「{NON_TRANSFUSION}」が97より多い行がある: {bad.head(3).to_dict('records')}")
    df["件数_輸血以外"] = df["件数_輸血以外"].astype("Int64")
    df.insert(0, "年度", year)
    return df[["年度", "告示番号", "dpc6", "疾患名", "手術", "件数", "平均在院日数", "件数_輸血以外", "平均在院日数_輸血以外"]]


def parse_tree(path: Path, year: int) -> pd.DataFrame:
    wb = openpyxl.load_workbook(path, read_only=True)
    names = {}
    for r in wb["２）分類名称"].iter_rows(min_row=3, values_only=True):
        if r[0]:
            names[str(r[0]) + str(r[1])] = r[2]
    sheet = next(n for n in wb.sheetnames if n.strip() == "６）手術")
    hd = next(wb[sheet].iter_rows(min_row=2, max_row=2, values_only=True))
    if hd[6] != "点数表名称" or hd[7] != "Ｋコード":
        raise SystemExit(f"{path.name}: 「６）手術」の見出しが想定と違う（{hd[:8]}）")
    rows = []
    for no, r in enumerate(wb[sheet].iter_rows(min_row=3, values_only=True), start=3):
        if not r[0]:
            continue
        d6, br = str(r[0]) + str(r[1]), str(r[5])
        # 1行が1つの決まり。手術１〜５は「すべて行った」組み合わせ（手術２以降は加算や同時に行う手術）
        for j, i in enumerate(range(6, min(len(r) - 1, 16), 2), start=1):
            if r[i] and r[i + 1]:
                rows.append((year, d6, names.get(d6, ""), br, str(r[i + 1]), str(r[i]).replace("　", " "), no, j))
    wb.close()
    return pd.DataFrame(rows, columns=["年度", "dpc6", "疾患名", "手術", "Kコード", "術式名", "行", "順"])


def parse_icd(path: Path, year: int) -> pd.DataFrame:
    """電子点数表の「４）ＩＣＤ」：病気（上6桁）ごとのICD-10の病名とコード（コードの $ は下の桁すべて）"""
    wb = openpyxl.load_workbook(path, read_only=True)
    sheet = next(n for n in wb.sheetnames if n.strip() == "４）ＩＣＤ")
    hd = next(wb[sheet].iter_rows(min_row=1, max_row=1, values_only=True))
    if [str(x or "").strip() for x in hd[:4]] != ["MDCｺｰﾄﾞ", "分類ｺｰﾄﾞ", "ICD名称", "ICDｺｰﾄﾞ"]:
        raise SystemExit(f"{path.name}: 「４）ＩＣＤ」の見出しが想定と違う（{hd[:4]}）")
    rows = [(year, str(r[0]) + str(r[1]), str(r[3]), str(r[2]).strip())
            for r in wb[sheet].iter_rows(min_row=3, values_only=True) if r[0] and r[2] and r[3]]
    wb.close()
    return pd.DataFrame(rows, columns=["年度", "dpc6", "ICDコード", "ICD名称"]).drop_duplicates()


def _replace_year(path: Path, new: pd.DataFrame, year: int) -> pd.DataFrame:
    if path.exists():
        old = pd.read_parquet(path)
        new = pd.concat([old[old["年度"] != year], new], ignore_index=True)
    for c in ("行", "順"):
        if c in new.columns and new[c].notna().all():
            new[c] = new[c].astype(int)
    return new.sort_values(list(new.columns[:4])).reset_index(drop=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--year", type=int, required=True, help="調査の年度（令和6年度なら2024）")
    ap.add_argument("--dir", type=Path)
    ap.add_argument("--tree", type=Path, required=True)
    ap.add_argument("--tree-only", action="store_true", help="電子点数表の表だけを作り直す")
    args = ap.parse_args()
    if args.tree_only:
        tree = parse_tree(args.tree, args.year)
        icd = parse_icd(args.tree, args.year)
        _replace_year(TREE_OUT, tree, args.year).to_parquet(TREE_OUT, index=False, compression="zstd")
        _replace_year(ICD_OUT, icd, args.year).to_parquet(ICD_OUT, index=False, compression="zstd")
        print(f"{args.year}年度: 電子点数表 {len(tree):,}行 → {TREE_OUT.name}、ICD {len(icd):,}行 → {ICD_OUT.name}")
        return 0
    if not args.dir:
        raise SystemExit("--dir が要る")
    files = sorted(args.dir.glob("*MDC*.xlsx"))
    if not files:
        raise SystemExit(f"{args.dir} に MDC の集計表が無い")
    parts = []
    for f in files:
        df = parse_table(f, args.year)
        print(f"{f.name}: {len(df):,}行（病院{df['告示番号'].nunique():,}・病気{df['dpc6'].nunique()}）")
        parts.append(df)
    df = pd.concat(parts, ignore_index=True)
    tree = parse_tree(args.tree, args.year)
    miss = set(map(tuple, df.loc[~df["手術"].isin(["99", "97"]), ["dpc6", "手術"]].drop_duplicates().to_numpy())) - \
        set(map(tuple, tree[["dpc6", "手術"]].to_numpy()))
    if miss:
        raise SystemExit(f"電子点数表に無い手術の区分がある（版が違う？）: {sorted(miss)[:10]}")
    _replace_year(OUT, df, args.year).to_parquet(OUT, index=False, compression="zstd")
    _replace_year(TREE_OUT, tree, args.year).to_parquet(TREE_OUT, index=False, compression="zstd")
    _replace_year(ICD_OUT, parse_icd(args.tree, args.year), args.year).to_parquet(ICD_OUT, index=False, compression="zstd")
    print(f"{args.year}年度: {len(df):,}行・{df['告示番号'].nunique():,}病院 → {OUT.name}、電子点数表 {len(tree):,}行 → {TREE_OUT.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
