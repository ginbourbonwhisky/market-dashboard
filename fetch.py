#!/usr/bin/env python3
"""各指標を取得して data/ にCSVで保存する。

- Yahoo Finance（yfinance）と財務省「国債金利情報」CSVから日次データを取る
- data/<id>.csv（個別株は data/stocks/<コード>.csv）に日付ごとに上書き・追記する。
  取り直しで消えた古い日付の行は残す
- data/status.json に今回の取得結果（成功・失敗とその理由）を書く。
  build.py はこれを見て、失敗した指標を「取得失敗」と表示する
- logs/fetch-YYYY-MM-DD.log に実行ログを残す
- 最後に、全指標の最新値を表で出す

終了コード: 0 = 全部成功 / 2 = 一部失敗 / 1 = 全部失敗
"""

import datetime as dt
import json
import logging
import re
import sys
import time
import unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yaml
import yfinance as yf

ROOT = Path(__file__).resolve().parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
STOCK_DIR = DATA_DIR / "stocks"
LOG_DIR = ROOT / "logs"
STATUS_PATH = DATA_DIR / "status.json"

# 毎回2年分を取り直す。配当落ちで Adj Close の過去分が書き換わっても、
# 連動チェックに使う期間（最大120営業日）の中では値がそろうようにするため
YAHOO_PERIOD = "2y"

MOF_CURRENT_URL = "https://www.mof.go.jp/jgbs/reference/interest_rate/jgbcm.csv"
MOF_ALL_URL = "https://www.mof.go.jp/jgbs/reference/interest_rate/data/jgbcm_all.csv"
MOF_COLUMN = "10年"

# 和暦の元年の前年（R1 = 2019 → 2018 + 1）
ERA_BASE = {"M": 1867, "T": 1911, "S": 1925, "H": 1988, "R": 2018}
WAREKI = re.compile(r"^([MTSHR])(\d+)\.(\d+)\.(\d+)$")

# 当日の足がまだ確定していない（取引中）かを判定するための、市場ごとの時間帯と確定時刻。
# 為替は24時間動いているので、Yahoo の日足の区切り（ロンドン時間）の当日分は常に暫定とする
MARKET_CLOSE = {
    "jp": ("Asia/Tokyo", dt.time(15, 45)),
    "us": ("America/New_York", dt.time(16, 20)),
    "fx": ("Europe/London", None),
}

log = logging.getLogger("fetch")


class FetchError(Exception):
    """取得に失敗した理由を、ログと画面にそのまま出せる文で持つ。"""


def setup_logging(now):
    LOG_DIR.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = logging.FileHandler(LOG_DIR / f"fetch-{now:%Y-%m-%d}.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(fmt)
    log.addHandler(file_handler)
    log.addHandler(stream_handler)
    log.setLevel(logging.INFO)
    # yfinance は取得失敗を自前で長々と出力するので黙らせ、理由はこちらで記録する
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)


def load_targets():
    """tickers.yaml と watchlist.yaml を、取得対象のリストにまとめる。"""
    tickers = yaml.safe_load((CONFIG_DIR / "tickers.yaml").read_text(encoding="utf-8"))
    targets = []
    for ind in tickers["indicators"]:
        targets.append({**ind, "path": DATA_DIR / f"{ind['id']}.csv"})

    watchlist = yaml.safe_load((CONFIG_DIR / "watchlist.yaml").read_text(encoding="utf-8")) or {}
    for stock in watchlist.get("stocks") or []:
        symbol = str(stock["symbol"])
        targets.append({
            "id": f"stock:{symbol}",
            "name": stock.get("name") or symbol,
            "stage": 6,
            "group": "個別株",
            "source": "yahoo",
            "symbol": symbol,
            "kind": "price",
            "market": "jp" if symbol.endswith(".T") else "us",
            "path": STOCK_DIR / f"{symbol}.csv",
        })
    return targets


# ---- Yahoo Finance ----

def fetch_yahoo_symbol(symbol):
    """1つのコードの日足を取る。通信エラーは1回だけやり直す。"""
    for attempt in (1, 2):
        try:
            hist = yf.Ticker(symbol).history(period=YAHOO_PERIOD, auto_adjust=False)
            break
        except Exception as e:  # yfinance は失敗時に様々な例外を投げる
            if attempt == 2:
                raise FetchError(f"Yahoo への接続に失敗（{type(e).__name__}: {e}）") from e
            time.sleep(5)

    if hist.empty:
        raise FetchError(f"{symbol} のデータが返ってこない（コードが無効か、Yahoo で配信されていない）")

    df = pd.DataFrame({
        # 日付は取引所の現地時間での日付（yfinance が取引所の時間帯で返す）
        "date": [ts.date().isoformat() for ts in hist.index],
        "close": hist["Close"].to_numpy(),
        "adj_close": hist["Adj Close"].to_numpy(),
    }).dropna(subset=["close"])
    if df.empty:
        raise FetchError(f"{symbol} の終値がすべて空")
    return df


def fetch_yahoo(target):
    """fallback があれば、symbol で取れなかったときにそちらを使う。"""
    try:
        return fetch_yahoo_symbol(target["symbol"]), target["symbol"], False
    except FetchError as e:
        if not target.get("fallback"):
            raise
        log.warning("%s: %s → 代用コード %s を使う", target["id"], e, target["fallback"])
        return fetch_yahoo_symbol(target["fallback"]), target["fallback"], True


# ---- 財務省 国債金利情報 ----

def parse_wareki(text):
    m = WAREKI.match(text.strip())
    if not m:
        return None
    era, year, month, day = m.groups()
    return dt.date(ERA_BASE[era] + int(year), int(month), int(day))


def parse_mof_csv(raw):
    """財務省のCSV（Shift_JIS、日付は和暦）から10年の行を取り出す。"""
    text = raw.decode("cp932")
    column = None
    rows = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.split(",")]
        if cells[0] == "基準日":
            if MOF_COLUMN not in cells:
                raise FetchError(f"財務省CSVの見出しに「{MOF_COLUMN}」の列がない（形式が変わった可能性）")
            column = cells.index(MOF_COLUMN)
            continue
        date = parse_wareki(cells[0])
        if date is None or column is None:
            continue  # 表題・注記・空行
        value = cells[column] if column < len(cells) else ""
        if value in ("", "-"):
            continue
        rows.append((date.isoformat(), float(value)))
    if column is None:
        raise FetchError("財務省CSVに見出し行（基準日,…）が見つからない（形式が変わった可能性）")
    return pd.DataFrame(rows, columns=["date", "close"])


def download_mof(url):
    try:
        res = requests.get(url, timeout=30, headers={
            "User-Agent": "market-dashboard (personal use)",
            # 財務省のページに「最新が取れなければキャッシュを消して」とあるため
            "Cache-Control": "no-cache",
        })
        res.raise_for_status()
    except requests.RequestException as e:
        raise FetchError(f"財務省CSVの取得に失敗（{e}）") from e
    return parse_mof_csv(res.content)


def fetch_mof(target):
    """当月分（jgbcm.csv）を取る。初回や取りこぼしがありそうなときは過去分（jgbcm_all.csv）も取る。"""
    current = download_mof(MOF_CURRENT_URL)
    if current.empty:
        raise FetchError("財務省CSV（当月分）にデータ行がない")

    existing = read_csv(target["path"])
    need_all = existing is None or (
        dt.date.fromisoformat(current["date"].min())
        - dt.date.fromisoformat(existing["date"].max())
    ).days > 5
    frames = [download_mof(MOF_ALL_URL), current] if need_all else [current]

    df = pd.concat(frames).drop_duplicates("date", keep="last")
    df["adj_close"] = df["close"]
    return df, "財務省 国債金利情報", False


# ---- 保存 ----

def read_csv(path):
    if not path.exists():
        return None
    return pd.read_csv(path, dtype={"date": str})


def mark_provisional(df, market, now):
    """最終行が取引中（未確定）の足なら provisional=1 にする。"""
    df = df.sort_values("date").reset_index(drop=True)
    df["provisional"] = 0
    tz, close = MARKET_CLOSE[market]
    local = now.astimezone(ZoneInfo(tz))
    if df["date"].iloc[-1] == local.date().isoformat() and (close is None or local.time() < close):
        df.loc[df.index[-1], "provisional"] = 1
    return df


def save(path, new):
    """日付が同じ行は新しい値で上書きし、それ以外の既存行は残す。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = read_csv(path)
    merged = new if existing is None else pd.concat([existing, new])
    merged = merged.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)
    merged["close"] = merged["close"].round(6)
    merged["adj_close"] = merged["adj_close"].round(6)
    merged["provisional"] = merged["provisional"].fillna(0).astype(int)
    merged[["date", "close", "adj_close", "provisional"]].to_csv(path, index=False)
    return merged


# ---- 表示 ----

def display_width(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pad(text, width, right=False):
    space = " " * max(0, width - display_width(text))
    return space + text if right else text + space


def format_change(df, kind):
    if len(df) < 2:
        return "—"
    last, prev = df["close"].iloc[-1], df["close"].iloc[-2]
    if kind == "yield":
        return f"{last - prev:+.3f}pt"
    return f"{last - prev:+,.2f} ({(last / prev - 1) * 100:+.2f}%)"


def print_table(targets, results):
    header = ["段", "指標", "コード", "日付", "最新値", "前日比", "件数", "状態"]
    lines = []
    for t in targets:
        r = results[t["id"]]
        if r["ok"]:
            df = r["df"]
            state = []
            if r["substitute"]:
                state.append("代用")
            if df["provisional"].iloc[-1]:
                state.append("暫定")
            lines.append([
                str(t["stage"]), t["name"], r["symbol"], df["date"].iloc[-1],
                f"{df['close'].iloc[-1]:,.4f}".rstrip("0").rstrip("."),
                format_change(df, t["kind"]), str(len(df)), "・".join(state) or "OK",
            ])
        else:
            lines.append([str(t["stage"]), t["name"], t.get("symbol", "財務省"), "—", "—", "—", "—",
                          f"失敗: {r['error']}"])

    widths = [max(display_width(row[i]) for row in [header] + lines) for i in range(len(header))]
    right = {4, 5, 6}
    for row in [header] + lines:
        print("  ".join(pad(cell, widths[i], i in right) if i < len(header) - 1 else cell
                        for i, cell in enumerate(row)))


def main():
    now = dt.datetime.now(dt.timezone.utc)
    setup_logging(now.astimezone(ZoneInfo("Asia/Tokyo")))
    log.info("取得開始")

    targets = load_targets()
    results = {}
    for t in targets:
        try:
            if t["source"] == "mof":
                df, symbol, substitute = fetch_mof(t)
            else:
                df, symbol, substitute = fetch_yahoo(t)
            df = mark_provisional(df, t["market"], now)
            merged = save(t["path"], df)
            results[t["id"]] = {"ok": True, "df": merged, "symbol": symbol, "substitute": substitute}
            log.info("%s (%s): OK %s 件、最新 %s = %s%s", t["id"], symbol, len(merged),
                     merged["date"].iloc[-1], merged["close"].iloc[-1],
                     "（暫定）" if merged["provisional"].iloc[-1] else "")
        except Exception as e:
            reason = str(e) if isinstance(e, FetchError) else f"{type(e).__name__}: {e}"
            results[t["id"]] = {"ok": False, "error": reason}
            log.error("%s: 失敗 %s", t["id"], reason)

    status = {
        "fetched_at": now.isoformat(timespec="seconds"),
        "indicators": {
            t["id"]: {
                "ok": r["ok"],
                "symbol": r.get("symbol"),
                "substitute": r.get("substitute", False),
                "substitute_label": t.get("fallback_name") if r.get("substitute") else None,
                "last_date": r["df"]["date"].iloc[-1] if r["ok"] else None,
                "error": r.get("error"),
            }
            for t in targets
            for r in [results[t["id"]]]
        },
    }
    STATUS_PATH.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    failed = [t["id"] for t in targets if not results[t["id"]]["ok"]]
    log.info("取得終了: 成功 %d / 失敗 %d%s", len(targets) - len(failed), len(failed),
             f"（{', '.join(failed)}）" if failed else "")
    print()
    print_table(targets, results)

    if not failed:
        return 0
    return 1 if len(failed) == len(targets) else 2


if __name__ == "__main__":
    sys.exit(main())
