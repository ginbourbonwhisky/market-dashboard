"""fetch.py と build.py で共通に使う置き場所・設定・関数。"""

import datetime as dt
from pathlib import Path

import holidays
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
STOCK_DIR = DATA_DIR / "stocks"
LOG_DIR = ROOT / "logs"
OUTPUT_DIR = ROOT / "output"
STATUS_PATH = DATA_DIR / "status.json"

# 当日の足が確定する時刻（取引所の現地時間）。これより前の当日分は取引中（暫定）とみなす。
# 為替は24時間動いているので、Yahoo の日足の区切り（ロンドン時間）の当日分は常に暫定とする
MARKET_CLOSE = {
    "jp": ("Asia/Tokyo", dt.time(15, 45)),
    "us": ("America/New_York", dt.time(16, 20)),
    "fx": ("Europe/London", None),
}

_NYSE_HOLIDAYS = holidays.financial_holidays("NYSE")
_JP_HOLIDAYS = holidays.Japan()


def is_session(market, date):
    """その日に市場が開いているか（土日・祝日・東証の年末年始休みを除く）。"""
    if date.weekday() >= 5:
        return False
    if market == "us":
        return date not in _NYSE_HOLIDAYS
    if market == "jp":
        year_end = (date.month == 12 and date.day == 31) or (date.month == 1 and date.day <= 3)
        return date not in _JP_HOLIDAYS and not year_end
    return True


def load_yaml(name):
    return yaml.safe_load((CONFIG_DIR / name).read_text(encoding="utf-8")) or {}


def load_targets():
    """tickers.yaml と watchlist.yaml を、取得・表示の対象のリストにまとめる。"""
    targets = [{**ind, "path": DATA_DIR / f"{ind['id']}.csv"}
               for ind in load_yaml("tickers.yaml")["indicators"]]

    for stock in load_yaml("watchlist.yaml").get("stocks") or []:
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


def read_csv(path):
    if not path.exists():
        return None
    return pd.read_csv(path, dtype={"date": str})
