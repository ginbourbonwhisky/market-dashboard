#!/usr/bin/env python3
"""data/ から表示用ページ output/index.html を生成する。

- いちばん上に「1 起点 → 2 金利 → 3 心理・為替 → 4 指数 → 5 セクター → 6 個別株」の流れを
  1行で並べ、その日の動きをひと目で追えるようにする
- その下に各段の指標を表で並べる（名前・最新値・前日比・直近20営業日のスパークライン・日付）。
  PC では3列にして、スクロールせずに全体が見えるようにする。スマホでは1列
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
PLACE = {"jp": "東京", "us": "NY", "fx": ""}
ALIGN_LABEL = {"same": "同じ日どうし", "prev_us": "日本のt日 × 直前の米国営業日"}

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


# ---- 指標ごとの表示内容 ----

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
        "substitute": bool(st.get("substitute")),
        "symbol": st.get("symbol"),
    })
    if target["stage"] == 6:
        own = change_on(df, last_date)
        market = change_on(nikkei, last_date) if nikkei is not None else None
        card["excess"] = (own, market)
    return card


def change_parts(card):
    """前日比を (class, ▲▼付きの主表示, 補助表示, 並べ替え用の値) で返す。"""
    t, value, prev = card["target"], card["value"], card["prev"]
    if prev is None:
        return "flat", "—", "", 0.0
    diff = value - prev
    cls, arrow = direction(diff)
    if t["kind"] == "yield":
        return cls, f"{arrow}{abs(diff):.3f}pt", signed(diff * 100, 1, "bp"), diff
    pct = diff / prev * 100
    return cls, f"{arrow}{abs(pct):.2f}%", signed(diff, card["decimals"]), pct


def value_text(card):
    t = card["target"]
    unit = "%" if t["kind"] == "yield" else t.get("unit", "")
    return f"{card['value']:,.{card['decimals']}f}{unit}"


def sparkline(values, cls):
    width, height, pad = 64, 20, 2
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
            f'<polyline points="{line}"/><circle class="{cls}" cx="{x:.1f}" cy="{y:.1f}" r="2.2"/></svg>')


def detail_line(card, fetched_at):
    """名前の下の小さな行: コード・日付・暫定/代用/未更新の印。"""
    t = card["target"]
    parts = []
    symbol = card.get("symbol") or t.get("symbol")
    if t["source"] != "mof" and symbol:
        parts.append(esc(symbol) + ("（代用）" if card.get("substitute") else ""))
    if "date" in card:
        d = card["date"]
        if card["provisional"]:
            parts.append(f"{d.month}/{d.day} 暫定 {fetched_at:%H:%M}時点")
        else:
            place = "財務省" if t["source"] == "mof" else PLACE[t["market"]]
            parts.append(f"{d.month}/{d.day} {place}".strip())
    text = " · ".join(parts)
    if card.get("behind"):
        text += f' <b class="stale">{card["behind"]}営業日分 未更新</b>'
    return f'<span class="d">{text}</span>'


def failed_cells(card, colspan):
    reason = card.get("reason") or ""
    short = reason if len(reason) <= 28 else reason[:27] + "…"
    note = f'<span class="d" title="{esc(reason)}">{esc(short)}</span>' if reason else ""
    return (f'<td class="v">—</td>'
            f'<td class="c" colspan="{colspan}">{esc(card["failed"])}{note}</td>')


def indicator_row(card, fetched_at):
    name = f'<td class="nm"><span class="n">{esc(card["target"]["name"])}</span>{detail_line(card, fetched_at)}</td>'
    if "failed" in card:
        return f'<tr class="fail">{name}{failed_cells(card, 2)}</tr>'
    cls, main, sub, _ = change_parts(card)
    return (f"<tr>{name}"
            f'<td class="v">{esc(value_text(card))}</td>'
            f'<td class="c {cls}">{main}<span class="d">{sub}</span></td>'
            f'<td class="sp">{sparkline(card["spark"], cls)}</td></tr>')


def stock_row(card, fetched_at):
    name = f'<td class="nm"><span class="n">{esc(card["target"]["name"])}</span>{detail_line(card, fetched_at)}</td>'
    if "failed" in card:
        return f'<tr class="fail">{name}{failed_cells(card, 3)}</tr>'
    cls, main, sub, _ = change_parts(card)
    own, market = card["excess"]
    if own is None or market is None:
        excess = '<td class="c flat">—</td>'
    else:
        diff = (own - market) * 100
        x_cls, arrow = direction(round(diff, 2))
        excess = (f'<td class="c {x_cls}">{arrow}{abs(diff):.2f}pt'
                  f'<span class="d">日経 {signed(market * 100, 2, "%")}</span></td>')
    return (f"<tr>{name}"
            f'<td class="v">{esc(value_text(card))}</td>'
            f'<td class="c {cls}">{main}<span class="d">{sub}</span></td>{excess}'
            f'<td class="sp">{sparkline(card["spark"], cls)}</td></tr>')


def block(num, title, body, extra=""):
    badge = f'<span class="badge">{num}</span>' if num else ""
    return (f'<section class="blk s{num}"><h2>{badge}{esc(title)}{extra}</h2>{body}</section>')


def indicator_table(cards, fetched_at):
    """同じ段の中で group ごとに区切る。group が1つだけなら区切りは出さない。"""
    groups = []
    for card in cards:
        group = card["target"].get("group")
        if not groups or groups[-1][0] != group:
            groups.append((group, []))
        groups[-1][1].append(card)
    rows = []
    for group, members in groups:
        if len(groups) > 1:
            rows.append(f'<tr class="grp"><td colspan="4">{esc(group)}</td></tr>')
        rows.extend(indicator_row(c, fetched_at) for c in members)
    return f'<table>{"".join(rows)}</table>'


def stock_table(cards, fetched_at):
    if not cards:
        return '<p class="d">config/watchlist.yaml に銘柄がありません。</p>'
    head = ('<thead><tr><th></th><th>値</th><th>前日比</th><th>対日経</th><th></th></tr></thead>')
    return f'<table class="stocks">{head}{"".join(stock_row(c, fetched_at) for c in cards)}</table>'


# ---- 1 起点（経済イベント） ----

def event_schedule(events, now):
    """各イベントの次回と前回を、日本時間で返す。次回が近い順。"""
    out = []
    for ev in events:
        tz = ZoneInfo(ev.get("tz", "Asia/Tokyo"))
        at = dt.time.fromisoformat(ev["time"]) if ev.get("time") else dt.time(12, 0)
        times = sorted(dt.datetime.combine(dt.date.fromisoformat(str(d)), at, tzinfo=tz).astimezone(JST)
                       for d in ev.get("dates") or [])
        upcoming = [t for t in times if t >= now]
        past = [t for t in times if t < now]
        out.append({"ev": ev, "next": upcoming[0] if upcoming else None, "prev": past[-1] if past else None})
    out.sort(key=lambda e: (e["next"] is None, e["next"] or now))
    return out


def when_text(item):
    """日本時間の発表日時。時刻が決まっていないものは time_note を出す。"""
    nxt, ev = item["next"], item["ev"]
    time = f"{nxt:%H:%M}".lstrip("0") if ev.get("time") else ev.get("time_note", "")
    return f"{md(nxt)} {time}".strip()


def days_left(item, today):
    days = (item["next"].date() - today).days
    return "きょう" if days == 0 else f"あと<b>{days}</b>日"


def events_table(schedule, today):
    rows = []
    for item in schedule:
        ev = item["ev"]
        name = (f'<td class="nm"><span class="n">{esc(ev["name"])}</span>'
                f'<span class="d">{esc(ev.get("detail", ""))}</span></td>')
        prev = f'前回から{(today - item["prev"].date()).days}日' if item["prev"] else "前回 未登録"
        if item["next"] is None:
            rows.append(f'<tr>{name}<td class="c" colspan="2">次回 未登録<span class="d">{prev}</span></td></tr>')
            continue
        rows.append(f'<tr>{name}<td class="when">{when_text(item)}<span class="d">日本時間</span></td>'
                    f'<td class="left">{days_left(item, today)}<span class="d">{prev}</span></td></tr>')
    return f'<table class="events">{"".join(rows)}</table>'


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


def source_label(targets, status):
    yahoo = [status.get(t["id"], {}).get("symbol") or t["symbol"] for t in targets if t["source"] == "yahoo"]
    parts = [f"Yahoo {'・'.join(yahoo)}"] if yahoo else []
    if any(t["source"] == "mof" for t in targets):
        parts.append("財務省")
    return "、".join(parts)


def period_text(start, end):
    head = f"{start.month}/{start.day}" if start.year == end.year else f"{start:%Y}/{start.month}/{start.day}"
    return f"{head}〜{end.month}/{end.day}"


def corr_bar(r):
    """-1〜+1 を左右に振った小さな棒。中央が0。"""
    width, mid = 44, 22
    x = mid + min(r, 0) * mid
    w = abs(r) * mid
    return (f'<svg class="rbar" viewBox="0 0 {width} 6" aria-hidden="true">'
            f'<line class="track" x1="0" y1="3" x2="{width}" y2="3"/>'
            f'<line class="mid" x1="{mid}" y1="0" x2="{mid}" y2="6"/>'
            f'<rect x="{x:.1f}" y="1" width="{w:.1f}" height="4" rx="1"/></svg>')


def correlation_row(pair, by_id, series, status, windows):
    """1組を「名前と係数」の行と、「対応のさせ方・期間・N・出所」の小さな行で返す。"""
    a_t, b_t = by_id[pair["a"]], by_id[pair["b"]]
    span = len(windows) + 1
    notes = [ALIGN_LABEL[pair["align"]]]
    missing = [t["name"] for t in (a_t, b_t) if t["id"] not in series]
    if missing:
        cells = [f'<td class="r">—</td>' for _ in windows]
        notes.append(f'{"・".join(missing)}のデータなし')
    else:
        pairs = paired_changes(level(series[a_t["id"]], a_t["kind"]), a_t["kind"],
                               level(series[b_t["id"]], b_t["kind"]), b_t["kind"], pair["align"])
        cells = []
        for n in windows:
            window = pairs.tail(n)
            if len(window) < MIN_SAMPLES:
                cells.append('<td class="r">—</td>')
                notes.append(f"{n}日 標本不足 N={len(window)}")
                continue
            r = window["a"].corr(window["b"])
            cells.append(f'<td class="r"><span class="rv">{signed(r, 2)}</span>{corr_bar(r)}</td>')
            notes.append(f"{n}日 {period_text(window.index[0].date(), window.index[-1].date())} N={len(window)}")
    notes.append(source_label((a_t, b_t), status))
    return (f'<tr class="pair"><td class="n">{esc(pair["label"])}</td>{"".join(cells)}</tr>'
            f'<tr class="pmeta"><td colspan="{span}"><span class="d">{esc(" · ".join(notes))}</span></td></tr>')


def correlation_table(rows, windows):
    head = "".join(f"<th>{n}日</th>" for n in windows)
    return (f'<table class="corr"><thead><tr><th></th>{head}</tr></thead>{"".join(rows)}</table>'
            '<p class="d legend">日次変化（価格は変化率、金利は変化幅）の相関係数。'
            '|r| 0.2未満 ほぼなし・0.2〜0.4 弱い・0.4〜0.7 中程度・0.7以上 強い。</p>'
            '<p class="caution">相関は因果を示さない。関係の強さは時期によって変わる。</p>')


# ---- 上部の「流れ」の帯 ----

def flow_line(card, prefix=""):
    t = card["target"]
    name = (f'<i>{prefix}</i>' if prefix else "") + esc(t.get("short") or t["name"])
    if "failed" in card:
        return f'<div class="line"><span class="k">{name}</span><span class="pill flat">—</span></div>'
    cls, main, _, _ = change_parts(card)
    return f'<div class="line"><span class="k">{name}</span><span class="pill {cls}">{main}</span></div>'


def ranked(cards):
    ok = [c for c in cards if "failed" not in c and c["prev"] is not None]
    return sorted(ok, key=lambda c: change_parts(c)[3], reverse=True)


def flow_strip(stages, by_stage, card_by_id, schedule, today):
    steps = []

    nxt = next((item for item in schedule if item["next"]), None)
    if nxt:
        first = (f'<div class="line big"><span class="k">{esc(nxt["ev"]["name"])}</span>'
                 f'<span>{days_left(nxt, today)}</span></div>'
                 f'<span class="d">{when_text(nxt)}</span>')
    else:
        first = '<span class="d">予定が未登録</span>'
    steps.append((1, first))

    def lines(ids):
        return "".join(flow_line(card_by_id[i]) for i in ids if i in card_by_id)

    steps.append((2, lines(["us10y", "jp10y"])))
    steps.append((3, lines(["sp500", "vix", "usdjpy"])))
    steps.append((4, lines(["nikkei", "topix"])))

    sectors = ranked(by_stage[5])
    if len(sectors) >= 2:
        sector = flow_line(sectors[0], "強") + flow_line(sectors[-1], "弱")
    else:
        sector = "".join(flow_line(c) for c in by_stage[5])
    steps.append((5, sector))

    stocks = by_stage[6]
    if len(stocks) > 3:
        best = ranked(stocks)
        stocks = [best[0], best[-1]] if len(best) >= 2 else stocks[:3]
    steps.append((6, "".join(flow_line(c) for c in stocks) or '<span class="d">銘柄なし</span>'))

    items = "".join(
        f'<li class="s{num}"><div class="step"><span class="badge">{num}</span>{esc(stages[num])}</div>{body}</li>'
        for num, body in steps
    )
    return f'<ol class="flow">{items}</ol>'


# ---- ページ全体 ----

CSS = """
/* 配色・角丸・枠線・影は shadcn/ui（zinc テーマ）のトークンに合わせる */
:root {
  color-scheme: light dark;
  --radius: 0.625rem;
  --background: oklch(0.985 0 0);
  --card: oklch(1 0 0);
  --foreground: oklch(0.141 0.005 285.823);
  --muted: oklch(0.967 0.001 286.375);
  --muted-foreground: oklch(0.552 0.016 285.938);
  --border: oklch(0.92 0.004 286.32);
  --shadow: 0 1px 2px 0 rgb(0 0 0 / 0.05);
  /* 上昇・下落（日本の慣例に合わせて上昇=赤、下落=青） */
  --up: oklch(0.577 0.245 27.325);
  --down: oklch(0.546 0.245 262.881);
  --flat: var(--muted-foreground);
  /* 段の区別 */
  --s1: oklch(0.606 0.25 292.717); --s2: oklch(0.666 0.179 58.318); --s3: oklch(0.6 0.118 184.704);
  --s4: oklch(0.554 0.046 257.417); --s5: oklch(0.648 0.2 131.684); --s6: oklch(0.553 0.195 38.402);
  --badge-ink: oklch(1 0 0);
}
@media (prefers-color-scheme: dark) {
  :root {
    --background: oklch(0.141 0.005 285.823);
    --card: oklch(0.21 0.006 285.885);
    --foreground: oklch(0.985 0 0);
    --muted: oklch(0.274 0.006 286.033);
    --muted-foreground: oklch(0.705 0.015 286.067);
    --border: oklch(1 0 0 / 10%);
    --shadow: none;
    --up: oklch(0.704 0.191 22.216);
    --down: oklch(0.707 0.165 254.624);
    --s1: oklch(0.702 0.183 293.541); --s2: oklch(0.769 0.188 70.08); --s3: oklch(0.777 0.152 181.912);
    --s4: oklch(0.704 0.04 256.788); --s5: oklch(0.768 0.233 130.85); --s6: oklch(0.705 0.187 47.604);
    --badge-ink: oklch(0.141 0.005 285.823);
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0; background: var(--background); color: var(--foreground);
  font: 13px/1.45 "Geist", -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Hiragino Kaku Gothic ProN", "Segoe UI", sans-serif;
  font-variant-numeric: tabular-nums; -webkit-font-smoothing: antialiased;
}
main {
  max-width: 1480px; margin: 0 auto;
  padding: 16px max(16px, env(safe-area-inset-right)) calc(20px + env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
}
header { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; margin-bottom: 14px; }
h1 { font-size: 18px; font-weight: 600; letter-spacing: -0.02em; margin: 0; }
.meta { color: var(--muted-foreground); }

/* shadcn の Badge（outline） */
.pill {
  display: inline-flex; align-items: center; gap: 4px; white-space: nowrap;
  padding: 1px 7px; border: 1px solid var(--border); border-radius: calc(var(--radius) - 4px);
  font-size: 12px; font-weight: 500; line-height: 1.5;
}
.pill.alert { color: var(--up); }
.dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }

.badge {
  flex: none; width: 18px; height: 18px; border-radius: 50%;
  display: inline-grid; place-items: center; font-size: 11px; font-weight: 600; color: var(--badge-ink);
}
.s1 .badge { background: var(--s1); } .s2 .badge { background: var(--s2); }
.s3 .badge { background: var(--s3); } .s4 .badge { background: var(--s4); }
.s5 .badge { background: var(--s5); } .s6 .badge { background: var(--s6); }

/* shadcn の Card */
.flow li, .blk {
  min-width: 0; background: var(--card); border: 1px solid var(--border);
  border-radius: calc(var(--radius) + 4px); box-shadow: var(--shadow);
}
.flow {
  list-style: none; margin: 0 0 14px; padding: 0;
  display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 16px;
}
.flow li {
  position: relative; padding: 10px 12px;
  display: grid; grid-template-columns: minmax(0, 1fr); gap: 5px; align-content: start;
}
.flow li + li::before {
  content: "→"; position: absolute; left: -8px; top: 50%; transform: translate(-50%, -50%);
  color: var(--muted-foreground); font-size: 12px;
}
.step { display: flex; align-items: center; gap: 6px; color: var(--muted-foreground); font-size: 12px; font-weight: 500; }
.line { display: flex; align-items: center; justify-content: space-between; gap: 8px; white-space: nowrap; }
.line .k { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.line .pill { flex: none; }
.line i { font-style: normal; font-size: 11px; color: var(--muted-foreground); margin-right: 4px; }
.line.big .k { font-size: 15px; font-weight: 600; letter-spacing: -0.01em; }
.line b { font-size: 18px; font-weight: 600; }

.cols {
  display: grid; gap: 16px; align-items: start;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1.3fr);
}
.col { display: grid; gap: 16px; min-width: 0; }
.blk { padding: 12px 16px 6px; }
h2 { display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 600; letter-spacing: -0.01em; margin: 0 0 4px; }
h2 .sub { margin-left: auto; font-size: 12px; font-weight: 400; color: var(--muted-foreground); }

/* shadcn の Table */
table { width: 100%; border-collapse: collapse; }
td, th { padding: 5px 0; vertical-align: middle; }
td { border-bottom: 1px solid var(--border); }
tr:last-child td { border-bottom: 0; }
tr.grp td { padding: 8px 0 1px; font-size: 11px; font-weight: 500; color: var(--muted-foreground); border-bottom: 0; }
tr.pair td { padding: 7px 0 0; border-bottom: 0; }
tr.pair .n { display: table-cell; }
tr.pmeta td { padding: 1px 0 7px; }
th {
  height: 28px; padding: 0 0 0 10px; border-bottom: 1px solid var(--border);
  font-size: 11px; font-weight: 500; color: var(--muted-foreground); text-align: right;
}
.n { display: block; font-weight: 500; overflow-wrap: anywhere; }
.d { display: block; font-size: 11px; font-weight: 400; color: var(--muted-foreground); }
.v { text-align: right; white-space: nowrap; padding-left: 8px; font-size: 14px; font-weight: 600; }
.c { text-align: right; white-space: nowrap; padding-left: 10px; font-weight: 500; }
.sp { width: 72px; padding-left: 10px; }
.stocks .sp { width: 58px; padding-left: 8px; }
.stocks .spark { width: 50px; }
.up { color: var(--up); } .down { color: var(--down); } .flat { color: var(--flat); }
.fail .v, .fail .c { color: var(--muted-foreground); font-weight: 500; }
.stale {
  display: inline-block; padding: 0 5px; border-radius: calc(var(--radius) - 6px);
  background: var(--foreground); color: var(--card); font-weight: 500;
}

.spark { display: block; width: 64px; height: 20px; }
.spark polyline { fill: none; stroke: var(--muted-foreground); stroke-width: 1.3; stroke-linejoin: round; stroke-linecap: round; }
.spark circle { fill: var(--flat); }
.spark circle.up { fill: var(--up); } .spark circle.down { fill: var(--down); }

.events .when { text-align: right; white-space: nowrap; padding-left: 8px; }
.events .left { text-align: right; white-space: nowrap; padding-left: 12px; }
.events .left b { font-size: 16px; font-weight: 600; }

.corr .r { text-align: right; white-space: nowrap; padding-left: 10px; width: 1%; }
.rv { font-size: 14px; font-weight: 600; }
.rbar { display: inline-block; vertical-align: middle; width: 44px; height: 6px; margin-left: 6px; }
.rbar .track { stroke: var(--muted); stroke-width: 4; stroke-linecap: round; }
.rbar .mid { stroke: var(--muted-foreground); stroke-width: 1; }
.rbar rect { fill: var(--foreground); }
.legend { margin: 8px 0 0; }
.caution { margin: 4px 0 8px; font-size: 12px; font-weight: 500; }
footer { margin-top: 12px; font-size: 11px; color: var(--muted-foreground); }

@media (max-width: 1320px) {
  .cols { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 1180px) {
  .flow { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .flow li::before { display: none; }
}
@media (max-width: 760px) {
  body { font-size: 14px; }
  .flow { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .cols { grid-template-columns: minmax(0, 1fr); }
  .v { font-size: 15px; }
  .sp { width: 58px; }
  .spark { width: 50px; }
}
"""


def render(stages, cards, schedule, correlations, windows, fetched_at, now, failed_names):
    by_stage = {n: [c for c in cards if c["target"]["stage"] == n] for n in range(2, 7)}
    card_by_id = {c["target"]["id"]: c for c in cards}
    today = now.date()

    # PC では4列（1+2 / 3+4 / 5 / 6+連動チェック）。上から下、左から右に読むと段の順になる
    columns = [
        block(1, stages[1], events_table(schedule, today))
        + block(2, stages[2], indicator_table(by_stage[2], fetched_at)),
        block(3, stages[3], indicator_table(by_stage[3], fetched_at))
        + block(4, stages[4], indicator_table(by_stage[4], fetched_at)),
        block(5, stages[5], indicator_table(by_stage[5], fetched_at)),
        block(6, stages[6], stock_table(by_stage[6], fetched_at))
        + block("", "連動チェック", correlation_table(correlations, windows),
                '<span class="sub">直近60・120営業日</span>'),
    ]

    if failed_names:
        status = (f'<span class="pill alert"><span class="dot"></span>'
                  f"取得失敗 {len(failed_names)}件（{esc('、'.join(failed_names))}）</span>")
    else:
        status = f'<span class="pill"><span class="dot"></span>全{len(cards)}指標 取得</span>'
    return f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<meta name="apple-mobile-web-app-title" content="市場">
<title>市場ダッシュボード</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&display=swap">
<style>{CSS}</style>
</head>
<body>
<main>
<header>
<h1>市場ダッシュボード</h1>
<span class="meta">{md(fetched_at)} {fetched_at:%H:%M} 取得</span>
{status}
</header>
{flow_strip(stages, by_stage, card_by_id, schedule, today)}
<div class="cols">
{"".join(f'<div class="col">{c}</div>' for c in columns)}
</div>
<footer>出所: Yahoo Finance（非公式ライブラリ yfinance 経由）、財務省 国債金利情報、経済イベントは各公式サイトの日程を手入力。
無料データのため遅延や欠損がある。売買判断の唯一の根拠にはしない。ページ生成 {now:%Y-%m-%d %H:%M}</footer>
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
    windows = tickers["correlation_windows"]
    correlations = [correlation_row(p, by_id, series, status["indicators"], windows)
                    for p in tickers.get("correlations") or []]
    failed_names = [c["target"]["name"] for c in cards if "failed" in c]

    page = render(tickers["stages"], cards, event_schedule(events, now), correlations, windows,
                  fetched_at, now, failed_names)
    OUTPUT_DIR.mkdir(exist_ok=True)
    (OUTPUT_DIR / "index.html").write_text(page, encoding="utf-8")
    print(f"output/index.html を生成しました（指標 {len(cards)}、取得失敗 {len(failed_names)}）")


if __name__ == "__main__":
    main()
