#!/usr/bin/env python3
"""data/ から表示用ページ output/index.html を生成する。

- 段（1 起点 → 6 個別株）の順に、指標ごとのカードを縦に並べる
- カード: 最新値、前日比（▲▼と色）、直近20営業日のスパークライン、データの日付
- 取得に失敗した指標は「—（取得失敗）」とし、前回の値を最新値のように見せない
- 最新でないデータ（値が出ているはずの営業日が抜けている）は日付を目立たせる
- 連動チェック: 日次変化の相関係数を、60・120営業日で並べて出す
- JavaScript は使わず、HTML とインライン SVG だけで描く
"""

import datetime as dt
import html
import json
from zoneinfo import ZoneInfo

import pandas as pd

from common import (MARKET_CLOSE, OUTPUT_DIR, STATUS_PATH, is_session, load_targets,
                    load_yaml, read_csv)

JST = ZoneInfo("Asia/Tokyo")
SPARK_DAYS = 20
MIN_SAMPLES = 20  # これより標本が少ない相関は出さない
WEEKDAYS = "月火水木金土日"
DATE_LABEL = {"jp": "東京 終値", "us": "NY 終値", "fx": "終値（ロンドン区切り）"}
ALIGN_LABEL = {"same": "同じ日の変化どうし", "prev_us": "日本のt日 × 直前の米国営業日"}

# 財務省は当日分を何時に載せるか決まっていないので、翌日以降に出ていれば最新とみなす
MOF_READY = dt.time(23, 59)


def esc(text):
    return html.escape(str(text))


def md(date):
    return f"{date.month}/{date.day}（{WEEKDAYS[date.weekday()]}）"


def signed(value, decimals, suffix=""):
    sign = "+" if value > 0 else "−" if value < 0 else "±"
    return f"{sign}{abs(value):,.{decimals}f}{suffix}"


def direction(value):
    if value > 0:
        return "up", "▲"
    if value < 0:
        return "down", "▼"
    return "flat", "―"


# ---- データの読み込み ----

def load_status():
    if not STATUS_PATH.exists():
        return {"indicators": {}}
    return json.loads(STATUS_PATH.read_text(encoding="utf-8"))


def load_series(targets):
    """各指標の履歴を、日付を索引にした DataFrame で返す。"""
    series = {}
    for t in targets:
        df = read_csv(t["path"])
        if df is None or df.empty:
            continue
        df["date"] = pd.to_datetime(df["date"])
        series[t["id"]] = df.set_index("date").sort_index()
    for t in targets:
        ref = series.get(t.get("calendar"))
        if t["id"] in series and ref is not None:
            df = series[t["id"]]
            series[t["id"]] = df[df.index.isin(ref.index)]
    return series


# ---- データが最新かどうか ----

def expected_session(target, at):
    """at の時点で、値が出そろっているはずの最新の営業日。"""
    tz, close = MARKET_CLOSE[target["market"]]
    if target["source"] == "mof":
        close = MOF_READY
    local = at.astimezone(ZoneInfo(tz))
    day = local.date()
    if close is not None and local.time() < close:
        day -= dt.timedelta(days=1)
    while not is_session(target["market"], day):
        day -= dt.timedelta(days=1)
    return day


def sessions_behind(target, last, at):
    """last の翌日から、値が出ているはずの日までに抜けている営業日の数。"""
    expected = expected_session(target, at)
    count, day = 0, last + dt.timedelta(days=1)
    while day <= expected:
        count += is_session(target["market"], day)
        day += dt.timedelta(days=1)
    return count


# ---- カード ----

def change_on(df, date):
    """date の終値の前日比（率）。前の行がなければ None。"""
    pos = df.index.get_indexer([pd.Timestamp(date)])[0]
    if pos <= 0:
        return None
    return df["close"].iloc[pos] / df["close"].iloc[pos - 1] - 1


def make_card(target, df, st, at, nikkei):
    card = {"target": target}
    if st is None:
        return {**card, "failed": "未取得"}
    if not st["ok"]:
        return {**card, "failed": "取得失敗", "reason": st.get("error")}
    if df is None or df.empty:
        return {**card, "failed": "データなし"}

    closes = df["close"]
    last_date = df.index[-1].date()
    if target["kind"] == "yield":
        decimals = 3
    else:
        decimals = 0 if (closes.tail(SPARK_DAYS).round(6) % 1 == 0).all() else 2
    card.update({
        "value": closes.iloc[-1],
        "prev": closes.iloc[-2] if len(closes) >= 2 else None,
        "decimals": decimals,
        "date": last_date,
        "provisional": bool(df["provisional"].iloc[-1]),
        "behind": sessions_behind(target, last_date, at),
        "spark": closes.tail(SPARK_DAYS).tolist(),
        "substitute": st.get("substitute_label") if st.get("substitute") else None,
        "symbol": st.get("symbol"),
    })
    if target["stage"] == 6:
        own = change_on(df, last_date)
        market = change_on(nikkei, last_date) if nikkei is not None else None
        card["excess"] = (own, market)
    return card


def sparkline(values, cls):
    width, height, pad = 150, 36, 3
    n = len(values)
    if n < 2:
        return ""
    lo, hi = min(values), max(values)
    points = []
    for i, v in enumerate(values):
        x = pad + (width - 2 * pad) * i / (n - 1)
        y = height / 2 if hi == lo else pad + (height - 2 * pad) * (1 - (v - lo) / (hi - lo))
        points.append((x, y))
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
    x, y = points[-1]
    return (f'<svg class="spark" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="直近{n}営業日の推移">'
            f'<polyline points="{line}"/><circle class="{cls}" cx="{x:.1f}" cy="{y:.1f}" r="2.6"/></svg>')


def change_html(card):
    t, value, prev = card["target"], card["value"], card["prev"]
    if prev is None:
        return '<div class="chg flat">前日比 —</div>', "flat"
    diff = value - prev
    cls, arrow = direction(diff)
    if t["kind"] == "yield":
        main, sub = f"{abs(diff):.3f}pt", signed(diff * 100, 1, "bp")
    else:
        main, sub = f"{abs(diff):,.{card['decimals']}f}", signed(diff / prev * 100, 2, "%")
    return f'<div class="chg {cls}">{arrow} {main}<span class="sub">（{sub}）</span></div>', cls


def excess_html(card):
    own, market = card["excess"]
    if own is None or market is None:
        return '<div class="excess flat">対日経 —</div>'
    diff = (own - market) * 100
    cls, arrow = direction(round(diff, 2))
    return (f'<div class="excess"><span class="{cls}">対日経 {arrow} {abs(diff):.2f}pt</span>'
            f'<span class="sub">日経平均 {signed(market * 100, 2, "%")}</span></div>')


def date_html(card, fetched_at):
    t = card["target"]
    parts = [md(card["date"])]
    if card["provisional"]:
        parts.append(f"暫定（{fetched_at:%H:%M}時点）")
    else:
        parts.append("財務省" if t["source"] == "mof" else DATE_LABEL[t["market"]])
    text = " ".join(parts)
    if card["behind"]:
        text += f' <span class="stale">{card["behind"]}営業日分 未更新</span>'
    return f'<div class="date">{text}</div>'


def card_html(card, fetched_at):
    t = card["target"]
    code = card.get("symbol") if t["source"] != "mof" else None
    name = esc(t["name"]) + (f' <span class="code">{esc(code)}</span>' if code else "")
    if "failed" in card:
        reason = f'<div class="note">{esc(card["reason"])}</div>' if card.get("reason") else ""
        return (f'<div class="card failed"><div class="name">{name}</div>'
                f'<div class="value">—（{esc(card["failed"])}）</div>{reason}</div>')

    value = f"{card['value']:,.{card['decimals']}f}" + ("%" if t["kind"] == "yield" else t.get("unit", ""))
    change, cls = change_html(card)
    parts = [
        f'<div class="name">{name}</div>',
        f'<div class="value">{esc(value)}</div>',
        change,
        excess_html(card) if "excess" in card else "",
        sparkline(card["spark"], cls),
        date_html(card, fetched_at),
        f'<div class="note">{esc(card["substitute"])}</div>' if card["substitute"] else "",
    ]
    return '<div class="card">' + "".join(parts) + "</div>"


def cards_html(cards, fetched_at):
    """同じ段の中で group ごとにまとめる。group が1つだけなら見出しは出さない。"""
    groups = []
    for card in cards:
        group = card["target"].get("group")
        if not groups or groups[-1][0] != group:
            groups.append((group, []))
        groups[-1][1].append(card)
    out = []
    for group, members in groups:
        if len(groups) > 1:
            out.append(f'<div class="group">{esc(group)}</div>')
        out.append('<div class="grid">' + "".join(card_html(c, fetched_at) for c in members) + "</div>")
    return "".join(out)


# ---- 1 起点（経済イベント） ----

def events_html(events, today):
    rows = []
    for ev in events:
        dates = sorted(dt.date.fromisoformat(str(d)) for d in ev.get("dates") or [])
        upcoming = [d for d in dates if d >= today]
        past = [d for d in dates if d < today]
        rows.append((upcoming[0] if upcoming else None, past[-1] if past else None, ev))
    rows.sort(key=lambda r: (r[0] is None, r[0] or today))

    out = []
    for nxt, prev, ev in rows:
        if nxt is None:
            next_text = "次回 未登録（events.yaml に追記）"
        elif nxt == today:
            next_text = f"次回 <b>{md(nxt)}</b> きょう"
        else:
            next_text = f"次回 <b>{md(nxt)}</b> あと{(nxt - today).days}日"
        prev_text = f"前回 {md(prev)}から{(today - prev).days}日" if prev else "前回 未登録"
        out.append(
            '<div class="event">'
            f'<div class="ev-name">{esc(ev["name"])} <span class="note">{esc(ev.get("detail", ""))}</span></div>'
            f'<div class="ev-next">{next_text}</div>'
            f'<div class="note">{prev_text}・{esc(ev.get("time_jst", ""))}</div>'
            "</div>"
        )
    return '<div class="card events">' + "".join(out) + "</div>"


# ---- 連動チェック ----

def level(df, kind):
    """確定した行だけの水準。価格は配当落ちの影響を除いた Adj Close を使う。"""
    confirmed = df[df["provisional"] == 0]
    return confirmed["adj_close"] if kind == "price" else confirmed["close"]


def changes(values, kind):
    return values.pct_change() if kind == "price" else values.diff()


def paired_changes(a, a_kind, b, b_kind, align):
    """a の日付を基準に、a と b の日次変化を並べる。"""
    if align == "same":
        common = a.index.intersection(b.index)
        return pd.DataFrame({
            "a": changes(a.loc[common], a_kind),
            "b": changes(b.loc[common], b_kind),
        }).dropna()

    if align == "prev_us":
        # 日本のt日に、t日より前で最も新しい米国の日付を対応させる。
        # 変化は対応させた水準どうしで取るので、日本の休日をはさんだ米国の動きは合算される
        pos = b.index.searchsorted(a.index, side="left") - 1
        keep = pos >= 0
        a, pos = a[keep], pos[keep]
        b_on = pd.Series(b.to_numpy()[pos], index=a.index)
        b_date = pd.Series(b.index.to_numpy()[pos], index=a.index)
        out = pd.DataFrame({"a": changes(a, a_kind), "b": changes(b_on, b_kind)})
        # 米国が休場で新しい終値がない日（対応する米国の日付が前日と同じ）は除く
        return out[b_date != b_date.shift()].dropna()

    raise ValueError(f"align の値が不明: {align}")


def strength(r):
    size = abs(r)
    if size < 0.2:
        return "ほぼ無相関"
    word = "弱い" if size < 0.4 else "中程度の" if size < 0.7 else "強い"
    return f"{word}{'正' if r > 0 else '負'}の相関"


def source_label(targets, status):
    yahoo = [status.get(t["id"], {}).get("symbol") or t["symbol"] for t in targets if t["source"] == "yahoo"]
    parts = [f"Yahoo Finance（{'・'.join(yahoo)}）"] if yahoo else []
    if any(t["source"] == "mof" for t in targets):
        parts.append("財務省 国債金利情報")
    return "、".join(parts)


def correlation_html(pair, by_id, series, status, windows):
    a_t, b_t = by_id[pair["a"]], by_id[pair["b"]]
    kinds = "の変化率", "の変化幅"
    what = (f"{a_t['name']}{kinds[a_t['kind'] == 'yield']} × "
            f"{b_t['name']}{kinds[b_t['kind'] == 'yield']}")
    head = (f'<div class="corr-title">{esc(pair["label"])}</div>'
            f'<div class="note">{esc(what)}。{esc(ALIGN_LABEL[pair["align"]])}</div>')

    missing = [t["name"] for t in (a_t, b_t) if t["id"] not in series]
    if missing:
        return f'<div class="card corr">{head}<div class="value">—（{esc("・".join(missing))}のデータなし）</div></div>'

    pairs = paired_changes(level(series[a_t["id"]], a_t["kind"]), a_t["kind"],
                           level(series[b_t["id"]], b_t["kind"]), b_t["kind"], pair["align"])
    rows = []
    for n in windows:
        window = pairs.tail(n)
        if len(window) < MIN_SAMPLES:
            rows.append(f'<div class="corr-row"><span class="win">{n}日</span>'
                        f'<span class="r">—</span><span class="note">標本不足（N={len(window)}）</span></div>')
            continue
        r = window["a"].corr(window["b"])
        start, end = window.index[0].date(), window.index[-1].date()
        rows.append(
            f'<div class="corr-row"><span class="win">{n}日</span>'
            f'<span class="r">{signed(r, 2)}</span><span>{strength(r)}</span></div>'
            f'<div class="corr-meta">{start:%Y-%m-%d}〜{end:%Y-%m-%d}・N={len(window)}</div>'
        )
    source = f'<div class="note">出所: {esc(source_label((a_t, b_t), status))}</div>'
    return f'<div class="card corr">{head}{"".join(rows)}{source}</div>'


# ---- ページ全体 ----

CSS = """
:root {
  color-scheme: light dark;
  --bg: #f4f4f1; --surface: #ffffff; --ink: #1c1c1e; --muted: #6b6b70; --line: #e2e2dd;
  /* 上昇・下落（日本の慣例に合わせて上昇=赤、下落=青） */
  --up: #cc2a2a; --down: #1f5fd1; --flat: #6b6b70;
  /* 段の区別 */
  --s1: #7b5ea7; --s2: #a86f12; --s3: #167a72; --s4: #4f5b6b; --s5: #5a7a1c; --s6: #8c5a3c;
  --badge-ink: #ffffff;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f0f11; --surface: #1b1b1e; --ink: #f2f2f3; --muted: #9c9ca3; --line: #2d2d32;
    --up: #ff6b63; --down: #6aa5ff; --flat: #9c9ca3;
    --s1: #a68bd0; --s2: #d49a3a; --s3: #3db3a8; --s4: #8a96a8; --s5: #93b852; --s6: #c48a66;
    --badge-ink: #0f0f11;
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Hiragino Kaku Gothic ProN", sans-serif;
}
main {
  max-width: 960px; margin: 0 auto;
  padding: 20px max(16px, env(safe-area-inset-right)) calc(40px + env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
}
h1 { font-size: 21px; margin: 0; }
h2 { font-size: 17px; margin: 0; }
.meta { color: var(--muted); font-size: 13px; margin: 4px 0 0; }
.meta strong { color: var(--ink); }
section { margin-top: 28px; }
.stage-head { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
.badge {
  flex: none; width: 26px; height: 26px; border-radius: 50%;
  display: grid; place-items: center; font-size: 14px; font-weight: 700; color: var(--badge-ink);
}
.s1 .badge { background: var(--s1); } .s2 .badge { background: var(--s2); }
.s3 .badge { background: var(--s3); } .s4 .badge { background: var(--s4); }
.s5 .badge { background: var(--s5); } .s6 .badge { background: var(--s6); }
.group { font-size: 13px; color: var(--muted); margin: 14px 0 6px; }
.group:first-of-type { margin-top: 0; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(156px, 1fr)); gap: 10px; }
.card {
  min-width: 0; background: var(--surface); border: 1px solid var(--line);
  border-radius: 12px; padding: 12px;
}
.name { font-size: 13px; color: var(--muted); overflow-wrap: anywhere; }
.code { font-size: 11px; }
.value {
  font-size: 22px; font-weight: 650; line-height: 1.3; letter-spacing: -0.01em;
  font-variant-numeric: tabular-nums; overflow-wrap: anywhere;
}
.failed .value { font-size: 16px; font-weight: 600; color: var(--muted); margin-top: 4px; }
.chg, .excess { font-size: 13px; font-variant-numeric: tabular-nums; }
.sub { color: var(--muted); }
.excess .sub { display: block; font-size: 12px; }
.up { color: var(--up); } .down { color: var(--down); } .flat { color: var(--flat); }
.spark { display: block; width: 100%; height: auto; margin: 8px 0 4px; }
.spark polyline {
  fill: none; stroke: var(--muted); stroke-width: 1.5;
  stroke-linejoin: round; stroke-linecap: round;
}
.spark circle { fill: var(--flat); }
.spark circle.up { fill: var(--up); } .spark circle.down { fill: var(--down); }
.date, .note { font-size: 12px; color: var(--muted); }
.stale {
  display: inline-block; margin-top: 2px; padding: 0 6px; border-radius: 4px;
  background: var(--ink); color: var(--surface); font-weight: 700;
}
.events { display: grid; gap: 12px; }
.ev-name { font-weight: 600; }
.ev-next { font-variant-numeric: tabular-nums; }
.stack { display: grid; gap: 10px; }
.corr-title { font-weight: 600; }
.corr-row {
  display: grid; grid-template-columns: 3.2em 4.4em 1fr; align-items: baseline;
  margin-top: 8px; font-variant-numeric: tabular-nums;
}
.corr-row .win { color: var(--muted); font-size: 13px; }
.corr-row .r { font-size: 18px; font-weight: 650; }
.corr-meta { padding-left: 3.2em; font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
.corr .note:last-child { margin-top: 8px; }
.caution { font-size: 13px; margin: 10px 0 0; }
footer { margin-top: 32px; font-size: 12px; color: var(--muted); }
footer p { margin: 4px 0; }
"""


def stage_html(num, title, body):
    return (f'<section class="s{num}"><div class="stage-head"><span class="badge">{num}</span>'
            f"<h2>{esc(title)}</h2></div>{body}</section>")


def render(stages, cards, events, correlations, fetched_at, now, failed_names):
    sections = [stage_html(1, stages[1], events_html(events, now.date()))]
    for num in range(2, 7):
        members = [c for c in cards if c["target"]["stage"] == num]
        if num == 6 and not members:
            body = '<p class="note">config/watchlist.yaml に銘柄がありません。</p>'
        else:
            body = cards_html(members, fetched_at)
        sections.append(stage_html(num, stages[num], body))

    if failed_names:
        failure = f"・<strong>取得失敗 {len(failed_names)}件（{esc('、'.join(failed_names))}）</strong>"
    else:
        failure = "・全指標取得"
    return f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<meta name="apple-mobile-web-app-title" content="市場">
<title>市場ダッシュボード</title>
<style>{CSS}</style>
</head>
<body>
<main>
<header>
<h1>市場ダッシュボード</h1>
<p class="meta">データ取得 {md(fetched_at)} {fetched_at:%H:%M}{failure}</p>
</header>
{"".join(sections)}
<section>
<h2>連動チェック</h2>
<p class="note">日次変化の相関係数。過去60・120営業日で並べて、期間による違いを見る。</p>
<div class="stack">{"".join(correlations)}</div>
<p class="caution">相関は因果を示さない。関係の強さは時期によって変わる。</p>
</section>
<footer>
<p>出所: Yahoo Finance（非公式ライブラリ yfinance 経由）、財務省 国債金利情報。経済イベントは各公式サイトの日程を手入力。</p>
<p>無料データのため遅延や欠損がある。売買判断の唯一の根拠にはしない。</p>
<p>ページ生成 {now:%Y-%m-%d %H:%M}（日本時間）</p>
</footer>
</main>
</body>
</html>
"""


def main():
    now = dt.datetime.now(JST)
    tickers = load_yaml("tickers.yaml")
    events = load_yaml("events.yaml").get("events") or []
    targets = load_targets()
    by_id = {t["id"]: t for t in targets}
    status = load_status()
    fetched_at = (dt.datetime.fromisoformat(status["fetched_at"]).astimezone(JST)
                  if status.get("fetched_at") else now)

    series = load_series(targets)
    cards = [make_card(t, series.get(t["id"]), status["indicators"].get(t["id"]), fetched_at,
                       series.get("nikkei"))
             for t in targets]
    correlations = [correlation_html(p, by_id, series, status["indicators"], tickers["correlation_windows"])
                    for p in tickers.get("correlations") or []]
    failed_names = [c["target"]["name"] for c in cards if "failed" in c]

    page = render(tickers["stages"], cards, events, correlations, fetched_at, now, failed_names)
    OUTPUT_DIR.mkdir(exist_ok=True)
    (OUTPUT_DIR / "index.html").write_text(page, encoding="utf-8")
    print(f"output/index.html を生成しました（指標 {len(cards)}、取得失敗 {len(failed_names)}）")


if __name__ == "__main__":
    main()
