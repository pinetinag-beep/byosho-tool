"""診療時間・営業時間の個別の訂正。

ふだんは医療情報ネットのオープンデータ（年2回）の時間をそのまま出す。医療機関から「変わった」と連絡があり、
その医療機関の公式サイトで確かめられた時だけ、ここに書く（連絡だけ・公式サイトで確かめられないものは書かない）。

- from の日（日本時間）より前：時間は元のデータのまま、「〇月〇日から変わる」と案内を出す
- from の日から：old と同じ時間の欄を new に置き換え、公式サイトで確かめた旨を出す
- 元のデータが新しくなって old の時間が無くなったら、何もしない（次の取込みの後に行を消してよい）
"""
import datetime as dt

JST = dt.timezone(dt.timedelta(hours=9))

HOURS_FIX = {
    # あや内科クリニック（大阪市港区）。2026-12-23 に医療機関から連絡、同日に公式サイトのお知らせで確認
    "270403029": {"from": "2027-01-01", "from_label": "2027年1月", "what": "午後の診療時間",
                  "old": "15:00-18:00", "new": "14:00-17:00", "checked": "2026-12-23"},
}


def today() -> str:
    return dt.datetime.now(JST).date().isoformat()


def apply(fid: str, groups: list) -> dict | None:
    """groups（navi_ctx の時間の表）を必要なら書き換え、画面に出す案内を返す。関係なければ None。"""
    x = HOURS_FIX.get(str(fid))
    if not x or not any(x["old"] in cells for g in groups for _, cells in g["rows"]):
        return None
    done = today() >= x["from"]
    if done:
        for g in groups:
            g["rows"] = [(lab, [x["new"] if c == x["old"] else c for c in cells]) for lab, cells in g["rows"]]
    y, m, d = (int(v) for v in x["checked"].split("-"))
    new = x["new"].replace("-", "〜")
    src = f"（医療機関の公式サイトで{y}年{m}月{d}日に確認）"
    return {"done": done, "text": (f"{x['what']}は、{x['from_label']}から{new}に変わりました{src}。" if done else
                                   f"{x['from_label']}から、{x['what']}が{new}に変わります{src}。")}
