"""診療時間・営業時間とホームページのリンクの個別の訂正。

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
    # 打越歯科医院（岩手県遠野市）。2026-12-15 に連絡、公式サイトで確認。いつ変わったかは書かれていないので from_label なし
    "0330830175": {"from": "2026-12-23", "from_label": "", "what": "午前の診療時間",
                   "old": "9:00-12:00", "new": "9:00-12:30", "checked": "2026-12-23"},
}

# ホームページのリンクの差し替え（運営者が認めたものだけ）。元のデータの値が old と違ったら（＝元のデータが
# 新しくなったら）何もしない
URL_FIX = {
    # 打越歯科医院（岩手県遠野市）。2026-12-15 に改善案のフォームで連絡、2026-12-23 に運営者が差し替えを判断。
    # リンク先の住所が名簿と一致し、元のデータのFacebookと同じページへのリンクがあることを確認
    "0330830175": {"old": "https://www.facebook.com/UchikoshiDentalOffice",
                   "new": "https://uchikoshi-dental-preview.cocoa-bloom-5512.chatgpt.site/"},
}


def homepage(fid: str, url: str) -> str:
    x = URL_FIX.get(str(fid))
    return x["new"] if x and url == x["old"] else url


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
    if done and not x["from_label"]:        # 変わった日が公式サイトに書かれていない
        return {"done": True, "text": f"{x['what']}は、医療機関の公式サイトに合わせて{new}にしています（{y}年{m}月{d}日に確認）。"}
    return {"done": done, "text": (f"{x['what']}は、{x['from_label']}から{new}に変わりました{src}。" if done else
                                   f"{x['from_label']}から、{x['what']}が{new}に変わります{src}。")}
