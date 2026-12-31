"""BIST tüm paylar — ZigZag (HH) + MOST long-only tarama ve HTML sinyal raporu.

Kurallar
--------
1) ZigZag'de yeni tepe (HH) onceki onayli tepenin uzerinde olmali.
   Pivot ancak Depth bar sonra onaylanir; onaysiz tepe/dip dikkate alinmaz.
2) HH onaylaninca takip baslar. Stop-loss = HH'yi yapan yukselisin cikis
   noktasi olan onceki onayli ZigZag dibi. Takip suresince kapanis bu
   stop-loss seviyesinin altina inmemelidir (inerse takip iptal).
3) Giris: takip sirasinda kapanisin MOST cizgisini yukari kesmesi
   (kesisim barinin kapanisi). HH onay bari ile ayni bar dahil.
4) Cikis: MOST'un asagi donmesi (EMA'nin MOST'u asagi kesmesi, kapanis
   onayli) veya kapanisin stop-loss seviyesinin altina inmesi (kapanis
   fiyatindan).
5) Tek pozisyon, sadece long. Cikistan sonra yeni HH kurulumu gerekir.
"""
from __future__ import annotations

import argparse
import io
import os
import shutil
import subprocess
import warnings
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

# --- Ayarlar -----------------------------------------------------------------
ZIGZAG_DEPTH = 7
ZIGZAG_DEVIATION_PCT = 2.0
ZIGZAG_BACKSTEP = 1
MOST_LENGTH = 3
MOST_PERCENT = 2.0

BIST100_CSV_URL = "https://borsaistanbul.com/datum/hisse_endeks_ds.csv"
MARKET_TZ = ZoneInfo("Europe/Istanbul")
DAILY_BAR_CLOSE_HOUR = 18
TIMEFRAME = "1d"
TIMEFRAME_LABELS = {"1d": "Günlük", "1h": "1 Saatlik"}
SUPPORTED_TIMEFRAMES = tuple(TIMEFRAME_LABELS)
SCAN_MODE = "ikisi"
SCAN_MODES = ("1d", "1h", "ikisi")
# Zaman dilimine gore dogrulanmis varsayilan parametreler:
# 1d = 5y gunluk grid + gunluk devam baglami secimi, 1h = gunluk devam filtreli 1h grid + 2026 OOS secimi.
TIMEFRAME_PARAMS = {
    "1d": {
        "depth": ZIGZAG_DEPTH,
        "deviation_pct": ZIGZAG_DEVIATION_PCT,
        "backstep": ZIGZAG_BACKSTEP,
        "most_length": MOST_LENGTH,
        "most_percent": MOST_PERCENT,
    },
    "1h": {
        "depth": 5,
        "deviation_pct": 2.0,
        "backstep": 1,
        "most_length": 8,
        "most_percent": 1.0,
    },
}
PARAM_KEYS = ("depth", "deviation_pct", "backstep", "most_length", "most_percent")


def resolve_params(interval: str = TIMEFRAME, **overrides) -> dict:
    """Zaman dilimi profilini dondurur; verilen dolu override'lari uygular."""
    if interval not in TIMEFRAME_LABELS:
        raise ValueError(f"desteklenmeyen zaman dilimi: {interval!r}")
    unknown = set(overrides) - set(PARAM_KEYS)
    if unknown:
        raise ValueError(f"bilinmeyen parametre: {sorted(unknown)}")
    params = dict(TIMEFRAME_PARAMS[interval])
    for key, value in overrides.items():
        if value is not None:
            params[key] = value
    return params


DATA_PERIOD = "2y"            # isinma (warm-up) dahil veri penceresi
HISTORY_WINDOW_DAYS = 365     # HTML gecmis islem tablosunun kapsadigi gun
MIN_BARS = 60
BASE_DIR = Path(__file__).resolve().parent
TARAMALAR_DIR = BASE_DIR / "Taramalar"

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}


# --- ZigZag gostergesi (TradingView semantigi) -------------------------------
PivotKind = Literal["high", "low"]
DEFAULT_DEPTH = ZIGZAG_DEPTH
DEFAULT_DEVIATION_PCT = ZIGZAG_DEVIATION_PCT
DEFAULT_BACKSTEP = ZIGZAG_BACKSTEP


@dataclass(frozen=True)
class Pivot:
    index: int          # 0-based row position in the input
    time: object        # df.index[index]
    price: float
    kind: PivotKind


def find_raw_pivots(
    high: np.ndarray | pd.Series,
    low: np.ndarray | pd.Series,
    depth: int = DEFAULT_DEPTH,
) -> list[tuple[int, float, PivotKind]]:
    """Raw pivots before deviation/backstep filtering (sorted chronologically).

    Pivot at bar i is confirmable at bar i + depth.
    """
    high_arr = np.asarray(high, dtype=float)
    low_arr = np.asarray(low, dtype=float)
    n = len(high_arr)
    if depth < 1 or n < 2 * depth + 1:
        return []
    out: list[tuple[int, float, PivotKind]] = []
    for i in range(depth, n - depth):
        h = high_arr[i]
        l = low_arr[i]
        # Pivot high: strictly above the left window, >= right window
        # (plateaus resolve to their first bar).
        if h > high_arr[i - depth : i].max() and h >= high_arr[i + 1 : i + depth + 1].max():
            out.append((i, float(h), "high"))
        # Pivot low: strictly below the left window, <= right window.
        if l < low_arr[i - depth : i].min() and l <= low_arr[i + 1 : i + depth + 1].min():
            out.append((i, float(l), "low"))
    out.sort(key=lambda t: (t[0], 0 if t[2] == "low" else 1))
    return out


def zigzag_pivots(
    high: np.ndarray | pd.Series,
    low: np.ndarray | pd.Series,
    index: pd.Index | None = None,
    depth: int = DEFAULT_DEPTH,
    deviation_pct: float = DEFAULT_DEVIATION_PCT,
    backstep: int = DEFAULT_BACKSTEP,
) -> list[Pivot]:
    high_arr = np.asarray(high, dtype=float)
    low_arr = np.asarray(low, dtype=float)
    if high_arr.shape != low_arr.shape:
        raise ValueError("high and low must have the same length")
    if index is None:
        index = pd.RangeIndex(len(high_arr))

    accepted: list[Pivot] = []
    for i, price, kind in find_raw_pivots(high_arr, low_arr, depth):
        t = index[i]
        if not accepted:
            accepted.append(Pivot(i, t, price, kind))
            continue
        last = accepted[-1]

        if kind == last.kind:
            # Same leg: keep the more extreme pivot.
            more_extreme = (kind == "high" and price > last.price) or (
                kind == "low" and price < last.price
            )
            if more_extreme:
                accepted[-1] = Pivot(i, t, price, kind)
            continue

        # Opposite pivot: deviation filter, then backstep.
        if deviation_pct > 0 and last.price != 0:
            move_pct = abs(price - last.price) / abs(last.price) * 100.0
            if move_pct < deviation_pct:
                continue
        if backstep > 0 and (i - last.index) < backstep:
            continue
        accepted.append(Pivot(i, t, price, kind))
    return accepted


# --- MOST gostergesi (Anil Ozeksi) --------------------------------------------
DEFAULT_LENGTH = 5
DEFAULT_PERCENT = 1.0


def ema(values: np.ndarray, length: int) -> np.ndarray:
    """Pine-style EMA: seeded with SMA of the first `length` values.
    Values before the seed are NaN."""
    values = np.asarray(values, dtype=float)
    n = len(values)
    out = np.full(n, np.nan, dtype=float)
    if length < 1 or n < length:
        return out
    alpha = 2.0 / (length + 1.0)
    seed = values[:length].mean()
    out[length - 1] = seed
    for i in range(length, n):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def most_series(
    close: np.ndarray | pd.Series,
    length: int = DEFAULT_LENGTH,
    percent: float = DEFAULT_PERCENT,
) -> dict[str, np.ndarray]:
    """Compute MOST. Returns dict of arrays: ma, most, dir, long_stop, short_stop, signal."""
    close_arr = np.asarray(close, dtype=float)
    if length < 1:
        raise ValueError("length must be >= 1")
    if percent < 0:
        raise ValueError("percent must be >= 0")
    if not np.all(np.isfinite(close_arr)):
        raise ValueError("close contains NaN/inf values")

    n = len(close_arr)
    ma = ema(close_arr, length)
    most = np.full(n, np.nan, dtype=float)
    direction = np.full(n, np.nan, dtype=float)
    long_stop = np.full(n, np.nan, dtype=float)
    short_stop = np.full(n, np.nan, dtype=float)
    signal = np.zeros(n, dtype=float)

    long_prev = np.nan
    short_prev = np.nan
    dir_prev = 1.0

    for i in range(length - 1, n):
        ex_mov = ma[i]
        if not np.isfinite(ex_mov):
            continue
        fark = ex_mov * percent * 0.01
        ls = ex_mov - fark
        ss = ex_mov + fark

        ls_prev = ls if not np.isfinite(long_prev) else long_prev
        ss_prev = ss if not np.isfinite(short_prev) else short_prev

        if ex_mov > ls_prev:
            ls = max(ls, ls_prev)
        if ex_mov < ss_prev:
            ss = min(ss, ss_prev)

        dir_now = dir_prev
        if dir_prev == -1.0 and ex_mov > ss_prev:
            dir_now = 1.0
        elif dir_prev == 1.0 and ex_mov < ls_prev:
            dir_now = -1.0

        if dir_now != dir_prev:
            signal[i] = 1.0 if dir_now == 1.0 else -1.0

        long_stop[i] = ls
        short_stop[i] = ss
        direction[i] = dir_now
        most[i] = ls if dir_now == 1.0 else ss

        long_prev = ls
        short_prev = ss
        dir_prev = dir_now

    return {
        "ma": ma,
        "most": most,
        "dir": direction,
        "long_stop": long_stop,
        "short_stop": short_stop,
        "signal": signal,
    }


# --- Veri modelleri ----------------------------------------------------------
@dataclass(frozen=True)
class Constituent:
    code: str      # BIST kodu, orn. THYAO
    yahoo: str     # yfinance sembolu, orn. THYAO.IS
    name: str      # unvan


@dataclass
class Trade:
    symbol: str
    name: str
    status: str                    # "open" | "closed"
    entry_idx: int
    entry_date: pd.Timestamp
    entry_price: float
    stop: float
    hh_idx: int
    hh_date: pd.Timestamp
    hh_price: float
    hh_confirm_idx: int
    hh_confirm_date: pd.Timestamp
    low_idx: int
    low_date: pd.Timestamp
    low_price: float
    exit_idx: int | None = None
    exit_date: pd.Timestamp | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    last_idx: int | None = None
    last_date: pd.Timestamp | None = None
    last_close: float | None = None

    @property
    def return_pct(self) -> float | None:
        ref = self.exit_price if self.status == "closed" else self.last_close
        if ref is None or not self.entry_price:
            return None
        return (ref / self.entry_price - 1.0) * 100.0

    @property
    def is_new(self) -> bool:
        return self.status == "open" and self.entry_idx == self.last_idx

    @property
    def bars(self) -> int | None:
        end = self.exit_idx if self.status == "closed" else self.last_idx
        if end is None:
            return None
        return end - self.entry_idx


@dataclass
class SymbolScan:
    symbol: str
    name: str
    last_idx: int
    last_date: pd.Timestamp
    last_close: float
    trades: list[Trade] = field(default_factory=list)
    state: str = "FLAT"            # son bardaki durum: FLAT | TRACKING | IN_POSITION
    tracking_stop: float | None = None


@dataclass
class _Setup:
    stop: float
    low_idx: int
    low_price: float
    hh_idx: int
    hh_price: float
    hh_confirm_idx: int


# --- BIST bilesenleri --------------------------------------------------------
def _fetch_index_constituents(index_code: str, label: str, timeout: int = 30) -> list[Constituent]:
    """Borsa Istanbul'un bilesen CSV'sinden guncel endeks listesini ceker."""
    resp = requests.get(BIST100_CSV_URL, headers=_HTTP_HEADERS, timeout=timeout)
    resp.raise_for_status()
    raw = resp.content
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1254")

    df = pd.read_csv(io.StringIO(text), sep=";")
    required = {"BILESEN KODU", "BULTEN_ADI", "ENDEKS KODU"}
    missing = required - set(df.columns)
    if missing:
        raise RuntimeError(f"BIST {label} CSV beklenen kolonlari icermiyor: {sorted(missing)}")

    rows = df[df["ENDEKS KODU"].astype(str).str.strip() == index_code].copy()
    date_col = next((c for c in rows.columns if str(c).startswith("TARIH")), None)
    if date_col is not None:
        d = pd.to_datetime(rows[date_col], format="%d/%m/%Y", errors="coerce")
        if d.notna().any():
            rows = rows[d == d.max()]
    rows = rows.drop_duplicates("BILESEN KODU")

    out: list[Constituent] = []
    for _, row in rows.iterrows():
        raw_code = str(row["BILESEN KODU"]).strip().upper()
        base = raw_code[:-2] if raw_code.endswith(".E") else raw_code
        if not base:
            continue
        name = str(row["BULTEN_ADI"]).strip()
        out.append(Constituent(code=base, yahoo=f"{base}.IS", name=name))
    if not out:
        raise RuntimeError(f"BIST {label} listesi bos dondü")
    return out


def fetch_bist100(timeout: int = 30) -> list[Constituent]:
    """Guncel XU100 (BIST 100) bilesenleri."""
    return _fetch_index_constituents("XU100", "100", timeout=timeout)


def fetch_bist_all(timeout: int = 30) -> list[Constituent]:
    """Guncel XUTUM (BIST tum paylar) bilesenleri."""
    return _fetch_index_constituents("XUTUM", "tum paylar", timeout=timeout)


# --- Fiyat verisi ------------------------------------------------------------
def _clean_ohlc(sub: pd.DataFrame) -> pd.DataFrame | None:
    cols = {str(c).strip().lower(): c for c in sub.columns}
    needed = ("open", "high", "low", "close")
    if any(k not in cols for k in needed):
        return None
    out = pd.DataFrame(
        {k.capitalize(): pd.to_numeric(sub[cols[k]], errors="coerce") for k in needed},
        index=sub.index,
    )
    out = out.dropna(subset=["Open", "High", "Low", "Close"])
    out = out[~out.index.duplicated(keep="last")].sort_index()
    if getattr(out.index, "tz", None) is not None:
        out.index = out.index.tz_localize(None)
    return out if len(out) else None


def _completed_bars_only(
    df: pd.DataFrame,
    interval: str,
    now: datetime | None = None,
) -> pd.DataFrame:
    """Henuz kapanmamis son bari atar; sinyal yalnizca kapanmis bar kapanisiyla olusur."""
    if len(df) <= 1:
        return df
    ref_now = now if now is not None else datetime.now(MARKET_TZ).replace(tzinfo=None)
    if ref_now.tzinfo is not None:
        ref_now = ref_now.astimezone(MARKET_TZ).replace(tzinfo=None)
    last = pd.Timestamp(df.index[-1])
    if last.tzinfo is not None:
        last = last.tz_convert(MARKET_TZ).tz_localize(None)
    if interval == "1h":
        closes_at = last + pd.Timedelta(hours=1)
    elif interval == "1d":
        closes_at = last.normalize() + pd.Timedelta(hours=DAILY_BAR_CLOSE_HOUR)
    else:
        return df
    return df.iloc[:-1] if ref_now < closes_at else df


def fetch_history(
    constituents: list[Constituent],
    *,
    interval: str = TIMEFRAME,
    period: str = DATA_PERIOD,
    start: str | pd.Timestamp | None = None,
    end: str | pd.Timestamp | None = None,
) -> dict[str, pd.DataFrame]:
    """yfinance ile temettu/bolunme duzeltilmeli (auto_adjust) OHLC indirir."""
    if interval not in TIMEFRAME_LABELS:
        raise ValueError(f"desteklenmeyen zaman dilimi: {interval!r} (desteklenen: {', '.join(SUPPORTED_TIMEFRAMES)})")
    tickers = [c.yahoo for c in constituents]
    if not tickers:
        return {}
    kwargs: dict = {
        "interval": interval,
        "auto_adjust": True,
        "group_by": "ticker",
        "threads": True,
        "progress": False,
    }
    if start is not None:
        kwargs["start"] = pd.Timestamp(start)
        if end is not None:
            kwargs["end"] = pd.Timestamp(end) + pd.Timedelta(days=1)
    else:
        kwargs["period"] = period
        if end is not None:
            kwargs["end"] = pd.Timestamp(end) + pd.Timedelta(days=1)

    data = yf.download(tickers, **kwargs)
    if data is None or len(data) == 0:
        return {}

    multi = isinstance(data.columns, pd.MultiIndex)
    level0 = set(data.columns.get_level_values(0)) if multi else set()
    level1 = set(data.columns.get_level_values(1)) if multi else set()

    out: dict[str, pd.DataFrame] = {}
    for ticker in tickers:
        sub: pd.DataFrame | None = None
        if multi:
            if ticker in level0:
                sub = data[ticker]
            elif ticker in level1:
                sub = data.xs(ticker, axis=1, level=1)
        elif len(tickers) == 1:
            sub = data
        if sub is None:
            continue
        clean = _clean_ohlc(sub)
        if clean is not None:
            clean = _completed_bars_only(clean, interval)
        if clean is not None and len(clean) >= MIN_BARS:
            out[ticker] = clean
    return out


# --- Strateji ----------------------------------------------------------------
def price_crosses(close: np.ndarray, line: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Kapanisin cizgiyi yukari/asagi kestigi barlar (kapanis onayli)."""
    n = len(close)
    up = np.zeros(n, dtype=bool)
    down = np.zeros(n, dtype=bool)
    for i in range(1, n):
        if np.isfinite(line[i]) and np.isfinite(line[i - 1]):
            up[i] = close[i] > line[i] and close[i - 1] <= line[i - 1]
            down[i] = close[i] < line[i] and close[i - 1] >= line[i - 1]
    return up, down


def evaluate_symbol(
    symbol: str,
    df: pd.DataFrame,
    name: str = "",
    *,
    depth: int = ZIGZAG_DEPTH,
    deviation_pct: float = ZIGZAG_DEVIATION_PCT,
    backstep: int = ZIGZAG_BACKSTEP,
    most_length: int = MOST_LENGTH,
    most_percent: float = MOST_PERCENT,
    entry_allowed: Callable[[int, pd.Timestamp], bool] | None = None,
) -> SymbolScan:
    idx = df.index
    high = df["High"].to_numpy(dtype=float)
    low = df["Low"].to_numpy(dtype=float)
    close = df["Close"].to_numpy(dtype=float)
    n = len(df)

    pivots: list[Pivot] = zigzag_pivots(
        high, low, idx, depth=depth, deviation_pct=deviation_pct, backstep=backstep
    )
    most_res = most_series(close, length=most_length, percent=most_percent)
    most = most_res["most"]
    direction = most_res["dir"]
    up_cross, _ = price_crosses(close, most)

    # Pivotlar onay barlarina (pivot_index + depth) gore zamanlanir.
    events: dict[int, list[tuple[int, Pivot]]] = {}
    for k, p in enumerate(pivots):
        confirm_idx = p.index + depth
        if confirm_idx < n:
            events.setdefault(confirm_idx, []).append((k, p))

    trades: list[Trade] = []
    state = "FLAT"                     # FLAT | TRACKING | IN_POSITION
    setup: _Setup | None = None
    open_trade: Trade | None = None

    for i in range(n):
        exited_this_bar = False

        # 1) Acik pozisyonun cikis kontrolu (kapanis fiyatindan)
        if state == "IN_POSITION" and open_trade is not None:
            exit_reason: str | None = None
            if close[i] < open_trade.stop:
                exit_reason = "Stop-Loss"
            elif (
                i > 0
                and direction[i] == -1.0
                and direction[i - 1] == 1.0
            ):
                # MOST yon degisimi: EMA'nin MOST'u asagi kesmesi (kapanis onayli).
                # Ornek: THYAO 16.01 giris -> 18.02 cikis (27.01'deki stop cizgisi
                # alti kapanis tek basina cikis degildir; MOST yonu hala yukari).
                exit_reason = "MOST Aşağı Kesişim"
            if exit_reason is not None:
                open_trade.status = "closed"
                open_trade.exit_idx = i
                open_trade.exit_date = idx[i]
                open_trade.exit_price = float(close[i])
                open_trade.exit_reason = exit_reason
                open_trade.last_idx = i
                open_trade.last_date = idx[i]
                open_trade.last_close = float(close[i])
                trades.append(open_trade)
                open_trade = None
                setup = None
                state = "FLAT"
                exited_this_bar = True

        # 2) Bu barda onaylanan pivotlar: HH ise takip kurulumu olustur/guncelle
        for k, p in events.get(i, []):
            if p.kind != "high" or state not in ("FLAT", "TRACKING"):
                continue
            if k < 2:
                continue
            prev_high = pivots[k - 2]
            leg_low = pivots[k - 1]
            if prev_high.kind != "high" or leg_low.kind != "low":
                continue
            if p.price <= prev_high.price:
                continue
            setup = _Setup(
                stop=float(leg_low.price),
                low_idx=leg_low.index,
                low_price=float(leg_low.price),
                hh_idx=p.index,
                hh_price=float(p.price),
                hh_confirm_idx=i,
            )
            state = "TRACKING"

        # 3) Takip: stop-loss altinda kapanis iptal eder, MOST yukari kesisimi giris
        if state == "TRACKING" and setup is not None:
            if close[i] < setup.stop:
                setup = None
                state = "FLAT"
            elif (
                up_cross[i]
                and not exited_this_bar
                and (entry_allowed is None or entry_allowed(i, idx[i]))
            ):
                open_trade = Trade(
                    symbol=symbol,
                    name=name,
                    status="open",
                    entry_idx=i,
                    entry_date=idx[i],
                    entry_price=float(close[i]),
                    stop=setup.stop,
                    hh_idx=setup.hh_idx,
                    hh_date=idx[setup.hh_idx],
                    hh_price=setup.hh_price,
                    hh_confirm_idx=setup.hh_confirm_idx,
                    hh_confirm_date=idx[setup.hh_confirm_idx],
                    low_idx=setup.low_idx,
                    low_date=idx[setup.low_idx],
                    low_price=setup.low_price,
                    last_idx=n - 1,
                    last_date=idx[-1],
                    last_close=float(close[-1]),
                )
                setup = None
                state = "IN_POSITION"

    if open_trade is not None:
        open_trade.last_idx = n - 1
        open_trade.last_date = idx[-1]
        open_trade.last_close = float(close[-1])
        trades.append(open_trade)

    return SymbolScan(
        symbol=symbol,
        name=name,
        last_idx=n - 1,
        last_date=idx[-1],
        last_close=float(close[-1]),
        trades=trades,
        state=state,
        tracking_stop=float(setup.stop) if state == "TRACKING" and setup is not None else None,
    )


def scan_market(
    constituents: list[Constituent],
    history: dict[str, pd.DataFrame],
    *,
    interval: str | None = None,
    **params,
) -> list[SymbolScan]:
    active = resolve_params(interval or TIMEFRAME, **params)
    scans: list[SymbolScan] = []
    for c in constituents:
        df = history.get(c.yahoo)
        if df is None or len(df) < MIN_BARS:
            continue
        try:
            scans.append(evaluate_symbol(c.code, df, name=c.name, **active))
        except Exception as exc:  # tek sembol hatasi taramayi durdurmaz
            print(f"UYARI: {c.code} degerlendirilemedi: {exc}")
    return scans


# --- Bicimlendirme -----------------------------------------------------------
def _fmt_price(value: float | None, decimals: int = 2) -> str:
    if value is None or not np.isfinite(value):
        return "—"
    s = f"{value:,.{decimals}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def _fmt_pct(value: float | None) -> str:
    if value is None or not np.isfinite(value):
        return "—"
    return f"{value:+.2f}%".replace(".", ",")


def _fmt_date(ts: pd.Timestamp | None) -> str:
    if ts is None:
        return "—"
    value = pd.Timestamp(ts)
    if value.hour or value.minute or value.second:
        return value.strftime("%d.%m.%Y %H:%M")
    return value.strftime("%d.%m.%Y")


def _ret_class(value: float | None) -> str:
    if value is None or not np.isfinite(value):
        return "num"
    if value > 0:
        return "num pos"
    if value < 0:
        return "num neg"
    return "num"


# --- HTML --------------------------------------------------------------------
_CSS = """
:root{
  color-scheme: dark;
  --bg:#0a0f15; --bg-soft:#0d141c; --panel:#111a24; --panel-2:#16222f;
  --border:#223042; --border-soft:#1a2736; --row-hover:#162332;
  --text:#e8eef5; --muted:#8ea0b3; --faint:#5f7185;
  --green:#3fb950; --green-bg:rgba(63,185,80,.13);
  --red:#f85149; --red-bg:rgba(248,81,73,.13);
  --blue:#58a6ff; --blue-bg:rgba(88,166,255,.12);
  --amber:#d29922; --amber-bg:rgba(210,153,34,.14);
  --shadow:0 12px 32px rgba(0,0,0,.35);
}
[data-theme="light"]{
  color-scheme: light;
  --bg:#f2f5f8; --bg-soft:#e9eef3; --panel:#ffffff; --panel-2:#f6f8fa;
  --border:#d5dde6; --border-soft:#e6ecf2; --row-hover:#f2f6fa;
  --text:#1c2430; --muted:#5a6978; --faint:#7c8b9a;
  --green:#1a7f37; --green-bg:rgba(26,127,55,.12);
  --red:#cf222e; --red-bg:rgba(207,34,46,.10);
  --blue:#0969da; --blue-bg:rgba(9,105,218,.10);
  --amber:#9a6700; --amber-bg:rgba(154,103,0,.12);
  --shadow:0 12px 32px rgba(15,23,42,.08);
}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{
  background:var(--bg);
  color:var(--text);
  font-family:"Segoe UI",system-ui,-apple-system,"Helvetica Neue",Arial,sans-serif;
  font-size:14px;
  line-height:1.5;
  -webkit-font-smoothing:antialiased;
  transition:background .2s ease,color .2s ease;
}
.wrap{max-width:1280px;margin:0 auto;padding:28px 22px 48px}
header.top{display:flex;justify-content:space-between;align-items:flex-start;gap:18px;flex-wrap:wrap;margin-bottom:22px}
h1{font-size:24px;line-height:1.2;margin:0 0 6px;letter-spacing:-.01em;font-weight:650}
.sub{color:var(--muted);margin:0;font-size:13.5px}
.meta{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.chip{
  display:inline-flex;align-items:center;gap:6px;
  padding:4px 10px;border:1px solid var(--border);border-radius:999px;
  background:var(--bg-soft);color:var(--muted);font-size:12px;white-space:nowrap;
}
.chip b{color:var(--text);font-weight:600}
button.theme{
  flex:0 0 auto;cursor:pointer;
  background:var(--panel);color:var(--text);
  border:1px solid var(--border);border-radius:10px;
  padding:9px 14px;font-size:13px;font-weight:600;
  display:inline-flex;align-items:center;gap:8px;
  transition:border-color .15s ease,background .15s ease;
}
button.theme:hover{border-color:var(--blue);background:var(--panel-2)}
button.theme .dot{width:10px;height:10px;border-radius:50%;background:var(--amber);box-shadow:0 0 0 3px var(--amber-bg)}
[data-theme="light"] button.theme .dot{background:var(--blue);box-shadow:0 0 0 3px var(--blue-bg)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-bottom:24px}
.card{
  background:var(--panel);border:1px solid var(--border);border-radius:14px;
  padding:15px 16px;box-shadow:var(--shadow);
}
.card .k{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.05em;font-weight:600}
.card .v{font-size:27px;font-weight:700;margin-top:4px;font-variant-numeric:tabular-nums;line-height:1.15}
.card .n{color:var(--faint);font-size:12px;margin-top:4px}
.card.green .v{color:var(--green)}
.card.amber .v{color:var(--amber)}
.card.blue .v{color:var(--blue)}
section{margin-top:28px}
.sec-head{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;flex-wrap:wrap;margin-bottom:10px}
.sec-head h2{font-size:17px;margin:0;font-weight:650;letter-spacing:-.005em}
.sec-head p{margin:2px 0 0;color:var(--muted);font-size:12.5px}
.search{
  background:var(--panel);color:var(--text);
  border:1px solid var(--border);border-radius:10px;
  padding:8px 12px;font-size:13px;min-width:220px;outline:none;
}
.search:focus{border-color:var(--blue);box-shadow:0 0 0 3px var(--blue-bg)}
.search::placeholder{color:var(--faint)}
.table-wrap{
  background:var(--panel);border:1px solid var(--border);border-radius:14px;
  box-shadow:var(--shadow);overflow:auto;
}
table{width:100%;border-collapse:collapse;min-width:860px}
th,td{padding:10px 12px;text-align:left;border-bottom:1px solid var(--border-soft);white-space:nowrap}
th{
  color:var(--muted);font-size:11.5px;text-transform:uppercase;letter-spacing:.05em;
  font-weight:650;background:var(--panel-2);position:sticky;top:0;z-index:1;
}
tbody tr:last-child td{border-bottom:none}
tbody tr:hover{background:var(--row-hover)}
td.sym{font-weight:700;letter-spacing:.01em}
td.sym a{color:inherit;text-decoration:none;border-bottom:1px dashed var(--faint)}
td.sym a:hover,td.sym a:focus-visible{color:var(--blue);border-color:var(--blue);outline:none}
svg a text{transition:fill .15s ease}
svg a:hover text,svg a:focus-visible text{fill:var(--blue)}
td.name{color:var(--muted);max-width:260px;overflow:hidden;text-overflow:ellipsis}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td.pos{color:var(--green);font-weight:650}
td.neg{color:var(--red);font-weight:650}
td.empty{text-align:center;color:var(--muted);padding:28px 12px;white-space:normal}
.badge{
  display:inline-block;padding:2px 9px;border-radius:999px;
  font-size:11.5px;font-weight:650;border:1px solid transparent;line-height:1.6;
}
.badge.new{color:var(--green);background:var(--green-bg);border-color:var(--green)}
.badge.cont{color:var(--blue);background:var(--blue-bg);border-color:var(--blue)}
.badge.closed{color:var(--muted);background:var(--panel-2);border-color:var(--border)}
.badge.open{color:var(--green);background:var(--green-bg);border-color:var(--green)}
.badge.reason-most{color:var(--amber);background:var(--amber-bg);border-color:var(--amber)}
.badge.reason-stop{color:var(--red);background:var(--red-bg);border-color:var(--red)}
footer{
  margin-top:34px;padding-top:16px;border-top:1px solid var(--border);
  color:var(--faint);font-size:12px;display:flex;justify-content:space-between;
  gap:12px;flex-wrap:wrap;
}
code{
  font-family:"Cascadia Mono",Consolas,"Courier New",monospace;
  background:var(--bg-soft);border:1px solid var(--border-soft);
  border-radius:5px;padding:1px 5px;font-size:11.5px;color:var(--muted);
}
@media (max-width:640px){
  .wrap{padding:18px 14px 36px}
  h1{font-size:20px}
  .card .v{font-size:23px}
}
"""

_JS_HEAD = """
(function(){
  try{
    var t = localStorage.getItem('zzmost-theme');
    if(t === 'light'){ document.documentElement.setAttribute('data-theme','light'); }
  }catch(e){}
})();
"""

_JS_BODY = """
(function(){
  var root = document.documentElement;
  var btn = document.getElementById('themeToggle');
  function sync(){
    var light = root.getAttribute('data-theme') === 'light';
    if(btn){
      btn.setAttribute('aria-pressed', light ? 'true' : 'false');
      btn.querySelector('.lbl').textContent = light ? 'Karanlık Tema' : 'Aydınlık Tema';
    }
  }
  if(btn){
    btn.addEventListener('click', function(){
      var light = root.getAttribute('data-theme') === 'light';
      if(light){ root.removeAttribute('data-theme'); }
      else{ root.setAttribute('data-theme','light'); }
      try{ localStorage.setItem('zzmost-theme', light ? 'dark' : 'light'); }catch(e){}
      sync();
    });
  }
  sync();

  var q = document.getElementById('q');
  if(q){
    q.addEventListener('input', function(){
      var term = q.value.trim().toLowerCase();
      document.querySelectorAll('table.filterable tbody tr').forEach(function(tr){
        if(tr.classList.contains('empty-row')){ return; }
        var hay = (tr.getAttribute('data-search') || tr.textContent || '').toLowerCase();
        tr.style.display = (!term || hay.indexOf(term) !== -1) ? '' : 'none';
      });
    });
  }
})();
"""


TRADINGVIEW_CHART_URL = "https://tr.tradingview.com/chart/?symbol=BIST%3A"


def tradingview_url(symbol: str) -> str:
    return TRADINGVIEW_CHART_URL + quote(symbol.strip().upper(), safe="")


def sym_link(symbol: str) -> str:
    return (
        f'<a class="sym-link" href="{escape(tradingview_url(symbol))}" '
        f'target="_blank" rel="noopener noreferrer">{escape(symbol)}</a>'
    )


def render_page(title: str, body: str, extra_css: str = "", extra_js: str = "") -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="tr" data-theme="dark">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{escape(title)}</title>\n"
        f"<script>{_JS_HEAD}</script>\n"
        f"<style>{_CSS}{extra_css}</style>\n"
        "</head>\n<body>\n"
        f"{body}\n"
        f"<script>{_JS_BODY}{extra_js}</script>\n"
        "</body>\n</html>\n"
    )


def open_in_chrome(path: Path) -> None:
    """Raporu Chrome ile acar; Chrome bulunamazsa varsayilan tarayiciya duser."""
    target = Path(path).resolve()
    if not target.exists():
        print(f"UYARI: rapor dosyasi bulunamadi: {target}")
        return
    candidates: list[str] = []
    found = shutil.which("chrome") or shutil.which("chrome.exe") or shutil.which("google-chrome")
    if found:
        candidates.append(found)
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
    candidates.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    chrome = next((c for c in candidates if os.path.isfile(c)), None)
    try:
        if chrome:
            subprocess.Popen(
                [chrome, str(target)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            print(f"Chrome ile acildi: {target}")
        else:
            webbrowser.open(target.as_uri())
            print(f"Varsayilan tarayicida acildi: {target}")
    except Exception as exc:
        print(f"UYARI: rapor tarayicida acilamadi: {exc}")


def build_html(
    scans: list[SymbolScan],
    *,
    constituent_count: int,
    interval: str = TIMEFRAME,
    params: dict | None = None,
    generated_at: datetime | None = None,
) -> str:
    generated_at = generated_at or datetime.now()
    if interval not in TIMEFRAME_LABELS:
        raise ValueError(f"desteklenmeyen zaman dilimi: {interval!r}")
    timeframe_label = TIMEFRAME_LABELS[interval]
    p = params or TIMEFRAME_PARAMS[interval]
    all_trades = [t for s in scans for t in s.trades]
    new_trades = sorted(
        [t for t in all_trades if t.status == "open" and t.is_new],
        key=lambda t: t.symbol,
    )
    missing = max(0, constituent_count - len(scans))
    data_asof = max((s.last_date for s in scans), default=None)

    meta = []
    meta.append(f'<span class="chip">Zaman dilimi <b>{timeframe_label}</b></span>')
    meta.append(
        f'<span class="chip">ZigZag <b>D{p["depth"]} / %{p["deviation_pct"]:g} / BS{p["backstep"]}</b></span>'
    )
    meta.append(
        f'<span class="chip">MOST <b>L{p["most_length"]} / %{p["most_percent"]:g}</b></span>'
    )
    if data_asof is not None:
        meta.append(f'<span class="chip">Veri tarihi <b>{_fmt_date(data_asof)}</b></span>')
    meta.append(f'<span class="chip">Taranan <b>{len(scans)}</b>{"/" + str(constituent_count) if missing else ""}</span>')
    if missing:
        meta.append(f'<span class="chip">Veri yok <b>{missing}</b></span>')
    meta.append(f'<span class="chip">Rapor <b>{generated_at.strftime("%d.%m.%Y %H:%M")}</b></span>')
    meta_html = "".join(meta)

    cards = (
        '<div class="cards">'
        f'<div class="card"><div class="k">Taranan Hisse</div><div class="v">{len(scans)}</div>'
        f'<div class="n">{f"{missing} sembolde yeterli veri yok" if missing else "BIST tüm paylar (XUTUM)"}</div></div>'
        f'<div class="card green"><div class="k">Yeni Al Sinyali</div><div class="v">{len(new_trades)}</div>'
        '<div class="n">Son veri barında oluşan giriş sinyali</div></div>'
        '</div>'
    )

    if new_trades:
        rows = []
        for t in new_trades:
            ret = t.return_pct
            tip = escape(
                f"HH: {_fmt_date(t.hh_date)} ({_fmt_price(t.hh_price)}) · "
                f"HH onayı: {_fmt_date(t.hh_confirm_date)} · "
                f"Stop dip: {_fmt_date(t.low_date)} ({_fmt_price(t.low_price)})"
            )
            search = escape(f"{t.symbol} {t.name}".lower())
            rows.append(
                f'<tr data-search="{search}">'
                f'<td class="sym">{sym_link(t.symbol)}</td>'
                f'<td class="name" title="{escape(t.name)}">{escape(t.name)}</td>'
                f'<td class="num" title="{tip}">{_fmt_date(t.entry_date)}</td>'
                f'<td class="num">{_fmt_price(t.entry_price)}</td>'
                f'<td class="num">{_fmt_price(t.stop)}</td>'
                f'<td class="num">{_fmt_price(t.last_close)}</td>'
                f'<td class="{_ret_class(ret)}">{_fmt_pct(ret)}</td>'
                "</tr>"
            )
        tbody = "\n".join(rows)
    else:
        tbody = (
            '<tr class="empty-row"><td class="empty" colspan="7">'
            "Son veri barında yeni al sinyali veren hisse bulunmuyor."
            "</td></tr>"
        )

    body = f"""<div class="wrap">
<header class="top">
  <div>
    <h1>BIST Tüm Paylar — ZigZag + MOST Taraması · {escape(timeframe_label)}</h1>
    <p class="sub">ZigZag HH onayı → takip (stop-loss altında kapanış yok) → MOST yukarı kesişimi · long-only · {escape(timeframe_label.lower())} mumlar</p>
    <div class="meta">{meta_html}</div>
  </div>
  <button class="theme" id="themeToggle" type="button" aria-label="Tema değiştir">
    <span class="dot" aria-hidden="true"></span><span class="lbl">Aydınlık Tema</span>
  </button>
</header>
{cards}
<section>
  <div class="sec-head">
    <div>
      <h2>Yeni Al Sinyali Veren Hisseler</h2>
      <p>Yalnızca son veri barında tetiklenen giriş sinyalleri · geçmiş ve devam eden pozisyonlar gösterilmez</p>
    </div>
    <input class="search" id="q" type="search" placeholder="Hisse ara (kod veya şirket)…" autocomplete="off">
  </div>
  <div class="table-wrap">
    <table class="filterable">
      <thead>
        <tr>
          <th>Sembol</th><th>Şirket</th><th class="num">Giriş Tarihi</th><th class="num">Giriş Fiyatı</th>
          <th class="num">Stop-Loss</th><th class="num">Son Fiyat</th><th class="num">Getiri</th>
        </tr>
      </thead>
      <tbody>
{tbody}
      </tbody>
    </table>
  </div>
</section>
<footer>
  <span>ZigZag: Depth {p['depth']} · Deviation %{p['deviation_pct']:g} · Backstep {p['backstep']} &nbsp;|&nbsp; MOST: Uzunluk {p['most_length']} · Stop %{p['most_percent']:g}</span>
  <span>Giriş: kapanış MOST'u yukarı keser · Çıkış: MOST aşağı döner (EMA&lt;MOST) veya stop-loss altı kapanış</span>
  <span>Giriş/çıkış: sinyal barı kapanışı · Temettü/bölünme düzeltmeli {escape(timeframe_label.lower())} veri (yfinance, auto_adjust)</span>
</footer>
</div>"""
    return render_page(f"BIST Tüm Paylar — ZigZag + MOST Yeni Sinyaller ({timeframe_label})", body)


def _new_signal_map(scans: list[SymbolScan]) -> dict[str, Trade]:
    out: dict[str, Trade] = {}
    for scan in scans:
        for t in scan.trades:
            if t.status == "open" and t.is_new:
                out[t.symbol] = t
    return out


def _open_position_map(scans: list[SymbolScan]) -> dict[str, Trade]:
    """Acik ve devam eden (giris bari son bardan once olan) pozisyonlar."""
    out: dict[str, Trade] = {}
    for scan in scans:
        for t in scan.trades:
            if t.status == "open" and not t.is_new:
                out[t.symbol] = t
    return out


def _trade_tip(t: Trade) -> str:
    return escape(
        f"HH: {_fmt_date(t.hh_date)} ({_fmt_price(t.hh_price)}) · "
        f"HH onayı: {_fmt_date(t.hh_confirm_date)} · "
        f"Stop dip: {_fmt_date(t.low_date)} ({_fmt_price(t.low_price)})"
    )


def _simple_signal_rows(symbols: list[str], trades: dict[str, Trade], empty_text: str) -> str:
    if not symbols:
        return f'<tr class="empty-row"><td class="empty" colspan="5">{empty_text}</td></tr>'
    rows = []
    for sym in symbols:
        t = trades[sym]
        search = escape(f"{sym} {t.name}".lower())
        rows.append(
            f'<tr data-search="{search}">'
            f'<td class="sym">{sym_link(sym)}</td>'
            f'<td class="name" title="{escape(t.name)}">{escape(t.name)}</td>'
            f'<td class="num" title="{_trade_tip(t)}">{_fmt_date(t.entry_date)}</td>'
            f'<td class="num">{_fmt_price(t.entry_price)}</td>'
            f'<td class="num">{_fmt_price(t.stop)}</td>'
            "</tr>"
        )
    return "\n".join(rows)


def _continuation_signal_rows(
    symbols: list[str],
    daily_positions: dict[str, Trade],
    hourly_new: dict[str, Trade],
    empty_text: str,
) -> str:
    if not symbols:
        return f'<tr class="empty-row"><td class="empty" colspan="10">{empty_text}</td></tr>'
    rows = []
    for sym in symbols:
        d = daily_positions[sym]
        h = hourly_new[sym]
        search = escape(f"{sym} {d.name}".lower())
        rows.append(
            f'<tr data-search="{search}">'
            f'<td class="sym">{sym_link(sym)}</td>'
            f'<td class="name" title="{escape(d.name)}">{escape(d.name)}</td>'
            f'<td class="num" title="{_trade_tip(d)}">{_fmt_date(d.entry_date)}</td>'
            f'<td class="num">{_fmt_price(d.entry_price)}</td>'
            f'<td class="num">{_fmt_price(d.stop)}</td>'
            f'<td class="num">{_fmt_price(d.last_close)}</td>'
            f'<td class="{_ret_class(d.return_pct)}">{_fmt_pct(d.return_pct)}</td>'
            f'<td class="num" title="{_trade_tip(h)}">{_fmt_date(h.entry_date)}</td>'
            f'<td class="num">{_fmt_price(h.entry_price)}</td>'
            f'<td class="num">{_fmt_price(h.stop)}</td>'
            "</tr>"
        )
    return "\n".join(rows)


def build_both_html(
    daily_scans: list[SymbolScan],
    hourly_scans: list[SymbolScan],
    *,
    constituent_count: int,
    params_daily: dict | None = None,
    params_hourly: dict | None = None,
    generated_at: datetime | None = None,
) -> str:
    generated_at = generated_at or datetime.now()
    pdaily = params_daily or TIMEFRAME_PARAMS["1d"]
    phourly = params_hourly or TIMEFRAME_PARAMS["1h"]
    daily_new = _new_signal_map(daily_scans)
    hourly_new = _new_signal_map(hourly_scans)
    daily_cont = _open_position_map(daily_scans)
    continuation = sorted(set(daily_cont) & set(hourly_new))
    daily_only = sorted(set(daily_new) - set(hourly_new))
    hourly_only = sorted(set(hourly_new) - set(daily_new) - set(daily_cont))

    meta = [
        '<span class="chip">Zaman dilimi <b>Günlük + Saatlik</b></span>',
        f'<span class="chip">Günlük <b>D{pdaily["depth"]} / %{pdaily["deviation_pct"]:g} / BS{pdaily["backstep"]} · MOST L{pdaily["most_length"]} / %{pdaily["most_percent"]:g}</b></span>',
        f'<span class="chip">Saatlik <b>D{phourly["depth"]} / %{phourly["deviation_pct"]:g} / BS{phourly["backstep"]} · MOST L{phourly["most_length"]} / %{phourly["most_percent"]:g}</b></span>',
    ]
    data_asof_d = max((s.last_date for s in daily_scans), default=None)
    data_asof_h = max((s.last_date for s in hourly_scans), default=None)
    if data_asof_d is not None:
        meta.append(f'<span class="chip">Günlük veri <b>{_fmt_date(data_asof_d)}</b></span>')
    if data_asof_h is not None:
        meta.append(f'<span class="chip">Saatlik veri <b>{_fmt_date(data_asof_h)}</b></span>')
    meta.append(
        f'<span class="chip">Taranan <b>{len(daily_scans)} günlük / {len(hourly_scans)} saatlik</b></span>'
    )
    meta.append(f'<span class="chip">Rapor <b>{generated_at.strftime("%d.%m.%Y %H:%M")}</b></span>')
    meta_html = "".join(meta)

    cards = (
        '<div class="cards">'
        f'<div class="card"><div class="k">Taranan Hisse</div><div class="v">{max(len(daily_scans), len(hourly_scans))}</div>'
        '<div class="n">BIST tüm paylar (XUTUM)</div></div>'
        f'<div class="card blue"><div class="k">Günlük Devam + Saatlik Yeni</div><div class="v">{len(continuation)}</div>'
        '<div class="n">Günlükte açık pozisyon, saatlikte yeni sinyal</div></div>'
        f'<div class="card green"><div class="k">Sadece Saatlik Sinyal</div><div class="v">{len(hourly_only)}</div>'
        '<div class="n">Son saatlik barda tetiklenen</div></div>'
        f'<div class="card amber"><div class="k">Sadece Günlük Sinyal</div><div class="v">{len(daily_only)}</div>'
        '<div class="n">Son günlük barda tetiklenen</div></div>'
        '</div>'
    )

    continuation_tbody = _continuation_signal_rows(
        continuation,
        daily_cont,
        hourly_new,
        "Günlükte devam eden + saatlikte yeni sinyal veren hisse bulunmuyor.",
    )
    daily_tbody = _simple_signal_rows(
        daily_only, daily_new, "Sadece günlük yeni al sinyali veren hisse bulunmuyor."
    )
    hourly_tbody = _simple_signal_rows(
        hourly_only, hourly_new, "Sadece saatlik yeni al sinyali veren hisse bulunmuyor."
    )

    body = f"""<div class="wrap">
<header class="top">
  <div>
    <h1>BIST Tüm Paylar — ZigZag + MOST Taraması · Günlük + Saatlik</h1>
    <p class="sub">Günlük ve saatlik tarama · yeni sinyaller ve günlükte devam eden + saatlikte yeni sinyal kesişimi · long-only</p>
    <div class="meta">{meta_html}</div>
  </div>
  <button class="theme" id="themeToggle" type="button" aria-label="Tema değiştir">
    <span class="dot" aria-hidden="true"></span><span class="lbl">Aydınlık Tema</span>
  </button>
</header>
{cards}

<section>
  <div class="sec-head">
    <div>
      <h2>Günlükte Devam Eden + Saatlikte Yeni Sinyal Veren Hisseler</h2>
      <p>Günlükte açık ve devam eden pozisyon var, saatlikte yeni al sinyali tetiklendi · {len(continuation)} hisse</p>
    </div>
    <input class="search" id="q" type="search" placeholder="Hisse ara (kod veya şirket)…" autocomplete="off">
  </div>
  <div class="table-wrap">
    <table class="filterable">
      <thead>
        <tr>
          <th rowspan="2">Sembol</th><th rowspan="2">Şirket</th>
          <th colspan="5" style="text-align:center">Günlük Devam Eden Pozisyon</th>
          <th colspan="3" style="text-align:center">Saatlik Yeni Sinyal</th>
        </tr>
        <tr>
          <th class="num">Giriş Barı</th><th class="num">Giriş</th><th class="num">Stop-Loss</th><th class="num">Son</th><th class="num">Getiri</th>
          <th class="num">Bar</th><th class="num">Giriş</th><th class="num">Stop-Loss</th>
        </tr>
      </thead>
      <tbody>
{continuation_tbody}
      </tbody>
    </table>
  </div>
</section>

<section>
  <div class="sec-head">
    <div>
      <h2>Sadece Saatlik Sinyal Veren Hisseler</h2>
      <p>Saatlikte yeni al sinyali var, günlükte açık pozisyon ya da yeni al sinyali yok · {len(hourly_only)} hisse</p>
    </div>
  </div>
  <div class="table-wrap">
    <table class="filterable">
      <thead>
        <tr><th>Sembol</th><th>Şirket</th><th class="num">Saatlik Bar</th><th class="num">Giriş</th><th class="num">Stop-Loss</th></tr>
      </thead>
      <tbody>
{hourly_tbody}
      </tbody>
    </table>
  </div>
</section>

<section>
  <div class="sec-head">
    <div>
      <h2>Sadece Günlük Sinyal Veren Hisseler</h2>
      <p>Günlükte yeni al sinyali var, saatlikte yeni al sinyali yok · {len(daily_only)} hisse</p>
    </div>
  </div>
  <div class="table-wrap">
    <table class="filterable">
      <thead>
        <tr><th>Sembol</th><th>Şirket</th><th class="num">Günlük Bar</th><th class="num">Giriş</th><th class="num">Stop-Loss</th></tr>
      </thead>
      <tbody>
{daily_tbody}
      </tbody>
    </table>
  </div>
</section>

<footer>
  <span>Günlük: D{pdaily['depth']} / %{pdaily['deviation_pct']:g} / BS{pdaily['backstep']} · MOST L{pdaily['most_length']} / %{pdaily['most_percent']:g} &nbsp;|&nbsp; Saatlik: D{phourly['depth']} / %{phourly['deviation_pct']:g} / BS{phourly['backstep']} · MOST L{phourly['most_length']} / %{phourly['most_percent']:g}</span>
  <span>Günlük devam: açık pozisyon, giriş barı son bardan önce · saatlik yeni: son saatlik barda tetiklenen · her iki zaman diliminde birden yeni sinyal verenler listelenmez</span>
  <span>Giriş/çıkış: sinyal barı kapanışı · Temettü/bölünme düzeltmeli veri (yfinance, auto_adjust)</span>
</footer>
</div>"""
    return render_page("BIST Tüm Paylar — ZigZag + MOST Yeni Sinyaller (Günlük + Saatlik)", body)


# --- Ana akis -----------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BIST tüm paylar ZigZag + MOST sinyal taraması (long-only)")
    parser.add_argument(
        "--zaman-dilimi",
        choices=SCAN_MODES,
        default=SCAN_MODE,
        help=f"Tarama modu: 1d, 1h veya ikisi (varsayılan: {SCAN_MODE})",
    )
    parser.add_argument("--derinlik", type=int, default=None, help="ZigZag Depth (varsayılan: zaman dilimi profili)")
    parser.add_argument("--sapma", type=float, default=None, help="ZigZag Deviation %% (varsayılan: zaman dilimi profili)")
    parser.add_argument("--backstep", type=int, default=None, help="ZigZag Backstep (varsayılan: zaman dilimi profili)")
    parser.add_argument("--most-uzunluk", type=int, default=None, help="MOST uzunluğu (varsayılan: zaman dilimi profili)")
    parser.add_argument("--most-yuzde", type=float, default=None, help="MOST stop yüzdesi (varsayılan: zaman dilimi profili)")
    parser.add_argument("--acma-yok", action="store_true", help="Raporu tarayıcıda açmadan üret")
    return parser.parse_args(argv)


def run_scan(interval: str = TIMEFRAME, params: dict | None = None) -> tuple[list[SymbolScan], int]:
    if interval not in TIMEFRAME_LABELS:
        raise ValueError(f"desteklenmeyen zaman dilimi: {interval!r}")
    active = params or resolve_params(interval)
    constituents = fetch_bist_all()
    print(f"BIST tum paylar: {len(constituents)} sembol")
    print(
        f"Parametreler: ZigZag Depth {active['depth']} | Deviation %{active['deviation_pct']:g}"
        f" | Backstep {active['backstep']} | MOST Uzunluk {active['most_length']}"
        f" | Stop %{active['most_percent']:g}"
    )
    print(f"Fiyat verisi indiriliyor ({DATA_PERIOD}, {interval}, auto_adjust)...")
    history = fetch_history(constituents, interval=interval)
    print(f"Veri gelen sembol: {len(history)}/{len(constituents)}")
    scans = scan_market(constituents, history, interval=interval, **active)
    return scans, len(constituents)


def run_both_scan(
    params_daily: dict | None = None,
    params_hourly: dict | None = None,
) -> tuple[list[SymbolScan], list[SymbolScan], int]:
    constituents = fetch_bist_all()
    print(f"BIST tum paylar: {len(constituents)} sembol")
    results: dict[str, list[SymbolScan]] = {}
    for interval, active in (
        ("1d", params_daily or resolve_params("1d")),
        ("1h", params_hourly or resolve_params("1h")),
    ):
        print(
            f"[{interval}] Parametreler: ZigZag Depth {active['depth']} | Deviation %{active['deviation_pct']:g}"
            f" | Backstep {active['backstep']} | MOST Uzunluk {active['most_length']}"
            f" | Stop %{active['most_percent']:g}"
        )
        print(f"[{interval}] Fiyat verisi indiriliyor ({DATA_PERIOD}, {interval}, auto_adjust)...")
        history = fetch_history(constituents, interval=interval)
        print(f"[{interval}] Veri gelen sembol: {len(history)}/{len(constituents)}")
        results[interval] = scan_market(constituents, history, interval=interval, **active)
    return results["1d"], results["1h"], len(constituents)


def main(argv: list[str] | None = None) -> None:
    warnings.filterwarnings("ignore")
    args = parse_args(argv)
    mode = args.zaman_dilimi
    overrides = dict(
        depth=args.derinlik,
        deviation_pct=args.sapma,
        backstep=args.backstep,
        most_length=args.most_uzunluk,
        most_percent=args.most_yuzde,
    )
    TARAMALAR_DIR.mkdir(parents=True, exist_ok=True)

    if mode == "ikisi":
        if any(v is not None for v in overrides.values()):
            raise SystemExit(
                "--zaman-dilimi ikisi ile parametre override kullanilamaz; 1d veya 1h secin"
            )
        daily_scans, hourly_scans, total = run_both_scan()
        html = build_both_html(daily_scans, hourly_scans, constituent_count=total)
        out_path = TARAMALAR_DIR / f"{datetime.now():%Y%m%d_%H%M}.html"
        out_path.write_text(html, encoding="utf-8")

        daily_new = _new_signal_map(daily_scans)
        hourly_new = _new_signal_map(hourly_scans)
        daily_cont = _open_position_map(daily_scans)
        continuation = sorted(set(daily_cont) & set(hourly_new))
        daily_only = sorted(set(daily_new) - set(hourly_new))
        hourly_only = sorted(set(hourly_new) - set(daily_new) - set(daily_cont))
        print(
            f"Taranan: {len(daily_scans)} gunluk / {len(hourly_scans)} saatlik | "
            f"devam+saatlik: {len(continuation)} | saatlik yeni: {len(hourly_only)} | gunluk yeni: {len(daily_only)}"
        )
        for sym in continuation:
            d = daily_cont[sym]
            h = hourly_new[sym]
            print(
                f"  [DEVAM+SAATLIK] {sym:<6} gunluk giris {_fmt_date(d.entry_date)} @ {_fmt_price(d.entry_price)}"
                f" | stop {_fmt_price(d.stop)} | son {_fmt_price(d.last_close)} | {_fmt_pct(d.return_pct)}"
                f" || saatlik giris {_fmt_date(h.entry_date)} @ {_fmt_price(h.entry_price)}"
                f" | stop {_fmt_price(h.stop)}"
            )
        for tag, symbols, bucket in (
            ("SAATLIK", hourly_only, hourly_new),
            ("GUNLUK", daily_only, daily_new),
        ):
            for sym in symbols:
                t = bucket[sym]
                print(
                    f"  [{tag}] {sym:<6} giris {_fmt_date(t.entry_date)} @ {_fmt_price(t.entry_price)}"
                    f" | stop {_fmt_price(t.stop)} | son {_fmt_price(t.last_close)} | {_fmt_pct(t.return_pct)}"
                )
        print(f"HTML yazildi: {out_path.resolve()}")
        if not args.acma_yok:
            open_in_chrome(out_path)
        return

    params = resolve_params(mode, **overrides)
    scans, total = run_scan(interval=mode, params=params)
    html = build_html(scans, constituent_count=total, interval=mode, params=params)
    out_path = TARAMALAR_DIR / f"{datetime.now():%Y%m%d_%H%M}.html"
    out_path.write_text(html, encoding="utf-8")

    new_trades = sorted(_new_signal_map(scans).values(), key=lambda t: t.symbol)
    print(f"Taranan: {len(scans)} | zaman dilimi: {mode} | yeni al sinyali: {len(new_trades)}")
    for t in new_trades:
        print(
            f"  [YENI] {t.symbol:<6} giris {_fmt_date(t.entry_date)} @ {_fmt_price(t.entry_price)}"
            f" | stop {_fmt_price(t.stop)} | son {_fmt_price(t.last_close)} | {_fmt_pct(t.return_pct)}"
        )
    print(f"HTML yazildi: {out_path.resolve()}")
    if not args.acma_yok:
        open_in_chrome(out_path)


if __name__ == "__main__":
    main()
