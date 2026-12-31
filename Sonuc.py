"""Taramalarda sinyal veren islemlerin guncel durum raporu (HTML + grafikler).

Taramalar/*.html raporlarindan yeni al sinyallerini toplar, her sinyalin
kaydindaki zaman dilimi ve parametrelerle Strateji.evaluate_symbol'u taze
veri uzerinde calistirir; acik/kapanan durum, cikis nedeni ve getirileri
ozet kartlar, ayrintili istatistik tablosu ve SVG grafiklerle raporlar.
Ayrica BIST 100 (XU100) endeksinin gunluk ve saatlik ZigZag + MOST
profiline gore devam edip etmedigini sayfa basliginin yaninda gosterir.
"""
from __future__ import annotations

import argparse
import math
import re
import sys
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from Strateji import (  # noqa: E402
    DATA_PERIOD,
    SUPPORTED_TIMEFRAMES,
    TARAMALAR_DIR,
    TIMEFRAME_LABELS,
    TIMEFRAME_PARAMS,
    Constituent,
    Trade,
    _fmt_date,
    _fmt_pct,
    _fmt_price,
    _ret_class,
    evaluate_symbol,
    fetch_history,
    most_series,
    open_in_chrome,
    render_page,
    sym_link,
    tradingview_url,
)

OUTPUT_PATH = BASE_DIR / "Sonuclar.html"
REPORTS_REL_DIR = TARAMALAR_DIR.name
BIST100_INDEX = Constituent(code="XU100", yahoo="XU100.IS", name="BIST 100")

_EXTRA_CSS = """
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px;margin:4px 0 8px}
.chart{background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:14px 16px;box-shadow:var(--shadow)}
.chart h3{font-size:12px;margin:0 0 10px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;font-weight:650}
.chart svg{width:100%;height:auto;display:block}
.chart .note{color:var(--faint);font-size:12px;margin-top:6px}
.svg-text{fill:var(--text)}
.svg-muted{fill:var(--muted)}
.svg-faint{fill:var(--faint)}
.svg-line{stroke:var(--border);stroke-width:1}
.svg-zero{stroke:var(--faint);stroke-width:1;stroke-dasharray:4 4}
.fill-green{fill:var(--green)}
.fill-red{fill:var(--red)}
.fill-blue{fill:var(--blue)}
.fill-amber{fill:var(--amber)}
.fill-muted{fill:var(--faint)}
.stroke-green{stroke:var(--green);fill:none;stroke-width:2.2}
.stroke-blue{stroke:var(--blue);fill:none;stroke-width:2.2}
.stroke-red{stroke:var(--red);fill:none;stroke-width:2.2}
.stroke-amber{stroke:var(--amber);fill:none;stroke-width:2.2}
.stroke-muted{stroke:var(--faint);fill:none;stroke-width:2.2}
.legend{display:flex;flex-wrap:wrap;gap:10px 16px;margin-top:8px;font-size:12.5px;color:var(--muted)}
.legend span{display:inline-flex;align-items:center;gap:6px}
.legend i{width:10px;height:10px;border-radius:3px;display:inline-block}
.stat-table{width:100%;min-width:0}
.stat-table td:first-child{color:var(--muted)}
.stat-table td, .stat-table th{white-space:nowrap}
.src-link{color:var(--blue);text-decoration:none}
.src-link:hover,.src-link:focus-visible{text-decoration:underline}
header.top > div:first-child{flex:1 1 auto;min-width:0}
h1{display:flex;align-items:baseline;justify-content:space-between;gap:8px 16px;flex-wrap:wrap}
.idx-inline{display:inline-flex;align-items:center;gap:5px;flex-wrap:wrap;margin-left:auto;font-size:12.5px;font-weight:600;letter-spacing:0;color:var(--muted)}
.idx-inline .badge{font-size:11px;padding:2px 8px}
footer{justify-content:center;text-align:center}
.cards{margin-bottom:8px}
"""

# --- Rapor ayristirma --------------------------------------------------------
_SECTION_RE = re.compile(r"<section>(.*?)</section>", re.S)
_ROW_RE = re.compile(r'<tr data-search="[^"]*">(.*?)</tr>', re.S)
_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_CHIP_RE = re.compile(r'<span class="chip">(.*?)</span>', re.S)
_CHIP_B_RE = re.compile(r"^(.*?)<b>(.*?)</b>\s*$", re.S)
_ZIG_RE = re.compile(r"D(\d+)\s*/\s*%([\d.,]+)\s*/\s*BS(\d+)")
_MOST_RE = re.compile(r"L(\d+)\s*/\s*%([\d.,]+)")


def _text(fragment: str) -> str:
    from html import unescape
    return re.sub(r"\s+", " ", unescape(_TAG_RE.sub("", fragment))).strip()


def _parse_number(value: str) -> float | None:
    s = value.strip().replace("%", "").replace("+", "").replace(" ", "")
    if not s or s in {"—", "-"}:
        return None
    try:
        return float(s.replace(".", "").replace(",", "."))
    except ValueError:
        return None


def _parse_bar(value: str) -> pd.Timestamp | None:
    s = value.strip()
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y"):
        try:
            return pd.Timestamp(datetime.strptime(s, fmt))
        except ValueError:
            continue
    return None


def _parse_params_from_text(text: str) -> dict | None:
    z = _ZIG_RE.search(text)
    m = _MOST_RE.search(text)
    if not z or not m:
        return None
    try:
        return {
            "depth": int(z.group(1)),
            "deviation_pct": float(z.group(2).replace(",", ".")),
            "backstep": int(z.group(3)),
            "most_length": int(m.group(1)),
            "most_percent": float(m.group(2).replace(",", ".")),
        }
    except ValueError:
        return None


@dataclass
class SignalRecord:
    symbol: str
    name: str
    timeframe: str
    bar: pd.Timestamp
    entry: float
    stop: float
    params: dict
    source: str


def _parse_chips(text: str) -> dict[str, str]:
    chips: dict[str, str] = {}
    for chunk in _CHIP_RE.findall(text):
        m = _CHIP_B_RE.search(chunk)
        if m:
            chips[_text(m.group(1))] = _text(m.group(2))
    return chips


def _signal_params(chips: dict[str, str], timeframe: str) -> dict:
    both_label = chips.get("Zaman dilimi", "")
    if timeframe in ("1d", "1h"):
        key = "Günlük" if timeframe == "1d" else "Saatlik"
        if key in chips:
            parsed = _parse_params_from_text(chips[key])
            if parsed:
                return parsed
    zig = chips.get("ZigZag", "")
    most = chips.get("MOST", "")
    if zig and most:
        parsed = _parse_params_from_text(f"{zig} · {most}")
        if parsed:
            return parsed
    if both_label in ("Günlük", "1 Saatlik") and timeframe == ("1d" if both_label == "Günlük" else "1h"):
        pass
    return dict(TIMEFRAME_PARAMS[timeframe])


def _make_record(
    cells: list[str],
    *,
    timeframe: str,
    source: str,
    chips: dict[str, str],
) -> SignalRecord | None:
    if len(cells) < 5:
        return None
    sym = cells[0].strip().upper()
    name = cells[1].strip()
    bar = _parse_bar(cells[2])
    entry = _parse_number(cells[3])
    stop = _parse_number(cells[4])
    if not sym or bar is None or entry is None or stop is None:
        return None
    return SignalRecord(
        symbol=sym,
        name=name,
        timeframe=timeframe,
        bar=bar,
        entry=entry,
        stop=stop,
        params=_signal_params(chips, timeframe),
        source=source,
    )


def parse_report(path: Path) -> list[SignalRecord]:
    text = path.read_text(encoding="utf-8")
    chips = _parse_chips(text)
    source = path.stem
    records: list[SignalRecord] = []

    for section in _SECTION_RE.findall(text):
        h2m = re.search(r"<h2>(.*?)</h2>", section, re.S)
        if not h2m:
            continue
        h2 = _text(h2m.group(1))
        tbody = re.search(r"<tbody>(.*?)</tbody>", section, re.S)
        if not tbody:
            continue
        for row_html in _ROW_RE.findall(tbody.group(1)):
            cells = [_text(td) for td in _TD_RE.findall(row_html)]
            if not cells:
                continue
            if "Devam Eden" in h2:
                # Günlükte devam eden pozisyon bağlam; yeni sinyal saatlik sütunlarda.
                if len(cells) >= 10:
                    rec = _make_record(
                        [cells[0], cells[1], cells[7], cells[8], cells[9]],
                        timeframe="1h", source=source, chips=chips,
                    )
                    if rec:
                        records.append(rec)
            elif "Birlikte" in h2:
                if len(cells) >= 8:
                    rec_d = _make_record(cells[0:5], timeframe="1d", source=source, chips=chips)
                    rec_h = _make_record(
                        [cells[0], cells[1], cells[5], cells[6], cells[7]],
                        timeframe="1h", source=source, chips=chips,
                    )
                    if rec_d:
                        records.append(rec_d)
                    if rec_h:
                        records.append(rec_h)
            elif "Sadece Saatlik" in h2:
                rec = _make_record(cells, timeframe="1h", source=source, chips=chips)
                if rec:
                    records.append(rec)
            elif "Sadece Günlük" in h2:
                rec = _make_record(cells, timeframe="1d", source=source, chips=chips)
                if rec:
                    records.append(rec)
            else:
                # Tek zaman dilimli "Yeni Al Sinyali" raporu: bar saatinden çıkar.
                bar_text = cells[2] if len(cells) > 2 else ""
                tf = "1h" if ":" in bar_text else "1d"
                rec = _make_record(cells, timeframe=tf, source=source, chips=chips)
                if rec:
                    records.append(rec)
    return records


def collect_signals(report_dir: Path) -> tuple[list[SignalRecord], int]:
    files = sorted(report_dir.glob("*.html"))
    merged: dict[tuple[str, str, pd.Timestamp], SignalRecord] = {}
    for path in files:
        try:
            records = parse_report(path)
        except Exception as exc:
            print(f"UYARI: {path.name} okunamadi: {exc}")
            continue
        for rec in records:
            # Ayni barin tekrar taramalarinda en yeni raporun kaydi tutulur.
            merged[(rec.timeframe, rec.symbol, rec.bar)] = rec
    ordered = sorted(merged.values(), key=lambda r: (r.bar, r.symbol, r.timeframe))
    return ordered, len(files)


# --- Durum hesabi ------------------------------------------------------------
@dataclass
class Outcome:
    record: SignalRecord
    status: str                      # "open" | "closed" | "nodata"
    exit_date: pd.Timestamp | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    last_date: pd.Timestamp | None = None
    last_close: float | None = None
    return_pct: float | None = None
    bars: int | None = None
    approximate: bool = False
    trade: Trade | None = field(default=None, repr=False)


def _fallback_outcome(record: SignalRecord, df: pd.DataFrame) -> Outcome:
    try:
        pos = df.index.get_loc(record.bar)
    except KeyError:
        return Outcome(record=record, status="nodata")
    if not isinstance(pos, (int, np.integer)):
        return Outcome(record=record, status="nodata")
    pos = int(pos)
    close = df["Close"].to_numpy(dtype=float)
    most = most_series(
        close, length=record.params["most_length"], percent=record.params["most_percent"]
    )
    direction = most["dir"]
    exit_idx: int | None = None
    exit_reason: str | None = None
    for i in range(pos + 1, len(close)):
        if close[i] < record.stop:
            exit_idx, exit_reason = i, "Stop-Loss"
            break
        if np.isfinite(direction[i]) and direction[i] == -1.0 and direction[i - 1] == 1.0:
            exit_idx, exit_reason = i, "MOST Aşağı Kesişim"
            break
    if exit_idx is not None:
        return Outcome(
            record=record,
            status="closed",
            exit_date=df.index[exit_idx],
            exit_price=float(close[exit_idx]),
            exit_reason=exit_reason,
            last_date=df.index[exit_idx],
            last_close=float(close[exit_idx]),
            return_pct=(float(close[exit_idx]) / record.entry - 1.0) * 100.0,
            bars=exit_idx - pos,
            approximate=True,
        )
    return Outcome(
        record=record,
        status="open",
        last_date=df.index[-1],
        last_close=float(close[-1]),
        return_pct=(float(close[-1]) / record.entry - 1.0) * 100.0,
        bars=len(close) - 1 - pos,
        approximate=True,
    )


def _drop_stale_approx_open(outcomes: list[Outcome]) -> list[Outcome]:
    """Ayni sembol/zaman diliminde daha yeni kayit varken eski yaklasik acik kaydi dusurur.

    Yarim bar doneminde kaydedilip sonradan taze taramada dogrulanamayan sinyaller
    ayni hisseyi ikinci kez acik pozisyon gibi gostermesin diye.
    """
    latest_bar: dict[tuple[str, str], pd.Timestamp] = {}
    for o in outcomes:
        key = (o.record.timeframe, o.record.symbol)
        prev = latest_bar.get(key)
        if prev is None or o.record.bar > prev:
            latest_bar[key] = o.record.bar
    kept: list[Outcome] = []
    for o in outcomes:
        key = (o.record.timeframe, o.record.symbol)
        if o.approximate and o.status == "open" and o.record.bar < latest_bar[key]:
            continue
        kept.append(o)
    return kept


def build_outcomes(records: list[SignalRecord]) -> list[Outcome]:
    symbols = sorted({r.symbol for r in records})
    names = {r.symbol: r.name for r in records}
    constituents = [Constituent(code=s, yahoo=f"{s}.IS", name=names.get(s, "")) for s in symbols]

    history: dict[str, dict[str, pd.DataFrame]] = {}
    for tf in SUPPORTED_TIMEFRAMES:
        if any(r.timeframe == tf for r in records):
            print(f"[{tf}] fiyat verisi indiriliyor ({DATA_PERIOD}, auto_adjust)...")
            history[tf] = fetch_history(constituents, interval=tf, period=DATA_PERIOD)
            print(f"[{tf}] veri gelen sembol: {len(history[tf])}/{len(symbols)}")

    scan_cache: dict[tuple, object] = {}
    outcomes: list[Outcome] = []
    for rec in records:
        df = history.get(rec.timeframe, {}).get(f"{rec.symbol}.IS")
        if df is None or len(df) == 0:
            outcomes.append(Outcome(record=rec, status="nodata"))
            continue
        pkey = (rec.symbol, rec.timeframe, tuple(sorted(rec.params.items())))
        scan = scan_cache.get(pkey)
        if scan is None:
            try:
                scan = evaluate_symbol(
                    rec.symbol, df, name=rec.name, **rec.params
                )
            except Exception as exc:
                print(f"UYARI: {rec.symbol} ({rec.timeframe}) degerlendirilemedi: {exc}")
                scan = None
            scan_cache[pkey] = scan
        trade: Trade | None = None
        if scan is not None:
            for t in scan.trades:
                if t.entry_date == rec.bar:
                    trade = t
                    break
        if trade is None:
            outcomes.append(_fallback_outcome(rec, df))
            continue
        ref = trade.exit_price if trade.status == "closed" else trade.last_close
        ret = ((ref / rec.entry - 1.0) * 100.0) if (ref is not None and rec.entry) else None
        outcomes.append(
            Outcome(
                record=rec,
                status=trade.status,
                exit_date=trade.exit_date,
                exit_price=trade.exit_price,
                exit_reason=trade.exit_reason,
                last_date=trade.last_date,
                last_close=trade.last_close,
                return_pct=ret,
                bars=trade.bars,
                approximate=False,
                trade=trade,
            )
        )
    return _drop_stale_approx_open(outcomes)


# --- BIST 100 endeks durumu --------------------------------------------------
@dataclass
class IndexStatus:
    timeframe: str
    state: str                       # "open" | "new" | "tracking" | "flat" | "nodata"
    trade: Trade | None = None
    last_date: pd.Timestamp | None = None
    last_close: float | None = None
    tracking_stop: float | None = None
    last_closed: Trade | None = None


_INDEX_STATE_LABELS = {
    "open": ("Devam ediyor", "badge cont"),
    "new": ("Yeni Sinyal", "badge new"),
    "tracking": ("Takip", "badge reason-most"),
    "flat": ("Devam etmiyor", "badge closed"),
    "nodata": ("Veri yok", "badge closed"),
}


def build_index_statuses() -> dict[str, IndexStatus]:
    """BIST 100 (XU100) endeksinin günlük ve saatlik ZigZag + MOST durumu."""
    out: dict[str, IndexStatus] = {}
    print("[XU100] BIST 100 endeks durumu hesaplaniyor...")
    for tf in SUPPORTED_TIMEFRAMES:
        history = fetch_history([BIST100_INDEX], interval=tf, period=DATA_PERIOD)
        df = history.get(BIST100_INDEX.yahoo)
        if df is None or len(df) == 0:
            out[tf] = IndexStatus(timeframe=tf, state="nodata")
            continue
        try:
            scan = evaluate_symbol(
                BIST100_INDEX.code, df, name=BIST100_INDEX.name, **TIMEFRAME_PARAMS[tf]
            )
        except Exception as exc:
            print(f"UYARI: XU100 ({tf}) degerlendirilemedi: {exc}")
            out[tf] = IndexStatus(timeframe=tf, state="nodata")
            continue
        last_trade = scan.trades[-1] if scan.trades else None
        if last_trade is not None and last_trade.status == "open":
            out[tf] = IndexStatus(
                timeframe=tf,
                state="new" if last_trade.is_new else "open",
                trade=last_trade,
                last_date=last_trade.last_date,
                last_close=last_trade.last_close,
            )
        elif scan.state == "TRACKING":
            out[tf] = IndexStatus(
                timeframe=tf,
                state="tracking",
                last_date=scan.last_date,
                last_close=scan.last_close,
                tracking_stop=scan.tracking_stop,
                last_closed=last_trade,
            )
        else:
            out[tf] = IndexStatus(
                timeframe=tf,
                state="flat",
                last_date=scan.last_date,
                last_close=scan.last_close,
                last_closed=last_trade,
            )
    return out


# --- Istatistikler -----------------------------------------------------------
def _subset_stats(outcomes: list[Outcome]) -> dict:
    vals = [o for o in outcomes if o.return_pct is not None]
    closed = [o for o in outcomes if o.status == "closed" and o.return_pct is not None]
    open_ = [o for o in outcomes if o.status == "open"]
    wins = [o for o in closed if o.return_pct > 0]
    losses = [o for o in closed if o.return_pct < 0]
    flats = [o for o in closed if o.return_pct == 0]
    gains = sum(o.return_pct for o in wins)
    loss_abs = abs(sum(o.return_pct for o in losses))
    closed_rets = [o.return_pct for o in closed]
    bars_closed = [o.bars for o in closed if o.bars is not None]
    open_rets = [o.return_pct for o in open_ if o.return_pct is not None]
    open_pos = sum(1 for v in open_rets if v > 0)
    open_neg = sum(1 for v in open_rets if v < 0)
    open_flat = sum(1 for v in open_rets if v == 0)
    return {
        "total": len(outcomes),
        "open": len(open_),
        "closed": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "flats": len(flats),
        "win_rate": (len(wins) / len(closed) * 100.0) if closed else None,
        "avg_all": (sum(o.return_pct for o in vals) / len(vals)) if vals else None,
        "avg_closed": (sum(closed_rets) / len(closed_rets)) if closed_rets else None,
        "median_closed": float(np.median(closed_rets)) if closed_rets else None,
        "best": max(closed_rets) if closed_rets else None,
        "worst": min(closed_rets) if closed_rets else None,
        "open_rets": len(open_rets),
        "open_sum": sum(open_rets) if open_rets else None,
        "open_avg": (sum(open_rets) / len(open_rets)) if open_rets else None,
        "open_median": float(np.median(open_rets)) if open_rets else None,
        "open_best": max(open_rets) if open_rets else None,
        "open_worst": min(open_rets) if open_rets else None,
        "open_pos": open_pos,
        "open_neg": open_neg,
        "open_flat": open_flat,
        "pf": (gains / loss_abs) if (closed and loss_abs > 0) else (None if not closed else float("inf")),
        "avg_bars": (sum(bars_closed) / len(bars_closed)) if bars_closed else None,
        "most_exits": sum(1 for o in closed if o.exit_reason == "MOST Aşağı Kesişim"),
        "stop_exits": sum(1 for o in closed if o.exit_reason == "Stop-Loss"),
        "nodata": sum(1 for o in outcomes if o.status == "nodata"),
        "approx": sum(1 for o in outcomes if o.approximate),
    }


def _fmt_pf(value: float | None) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and not np.isfinite(value):
        return "∞"
    return f"{value:.2f}".replace(".", ",")


# --- SVG grafikler -----------------------------------------------------------
def _svg_donut(parts: list[tuple[str, int, str]]) -> str:
    total = sum(n for _, n, _ in parts)
    cx = cy = 76
    r = 52
    circ = 2 * math.pi * r
    segs = []
    offset = 0.0
    for _, count, color in parts:
        if count <= 0 or total == 0:
            continue
        length = circ * count / total
        segs.append(
            f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke-width="18" '
            f'style="stroke:{color}" stroke-dasharray="{length:.2f} {circ - length:.2f}" '
            f'stroke-dashoffset="{-offset:.2f}" transform="rotate(-90 {cx} {cy})"/>'
        )
        offset += length
    legend = []
    for label, count, color in parts:
        pct = (count / total * 100.0) if total else 0.0
        legend.append(
            f'<span><i style="background:{color}"></i>{escape(label)} <b>{count}</b> ({pct:.0f}%)</span>'
        )
    if total == 0:
        svg_body = f'<text x="{cx}" y="{cy + 4}" text-anchor="middle" class="svg-muted" font-size="12">Sinyal yok</text>'
    else:
        svg_body = "".join(segs) + (
            f'<text x="{cx}" y="{cy - 2}" text-anchor="middle" class="svg-text" font-size="22" font-weight="700">{total}</text>'
            f'<text x="{cx}" y="{cy + 15}" text-anchor="middle" class="svg-muted" font-size="10">sinyal</text>'
        )
    return (
        '<div style="display:flex;align-items:center;gap:18px;flex-wrap:wrap">'
        f'<svg viewBox="0 0 152 152" style="width:152px;flex:0 0 auto">{svg_body}</svg>'
        f'<div class="legend" style="flex-direction:column;align-items:flex-start;gap:6px">{"".join(legend)}</div>'
        "</div>"
    )


def _svg_cumulative(outcomes: list[Outcome]) -> str:
    closed = [o for o in outcomes if o.status == "closed" and o.return_pct is not None and o.exit_date is not None]
    closed.sort(key=lambda o: (o.exit_date, o.record.bar))
    if not closed:
        return '<div class="note">Kapanan işlem yok — kümülatif getiri eğrisi boş.</div>'
    xs = list(range(len(closed)))
    cum: list[float] = []
    acc = 0.0
    for o in closed:
        acc += o.return_pct
        cum.append(acc)
    W, H = 560, 240
    L, R, T, B = 50, 18, 18, 34
    lo, hi = min(0.0, min(cum)), max(0.0, max(cum))
    span = max(hi - lo, 1e-6)
    lo -= span * 0.12
    hi += span * 0.12

    def y(v: float) -> float:
        return T + (hi - v) / (hi - lo) * (H - T - B)

    def x(i: int) -> float:
        if len(xs) == 1:
            return L + (W - L - R) / 2
        return L + i / (len(xs) - 1) * (W - L - R)

    grid = []
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        yy = y(v)
        grid.append(f'<line x1="{L}" y1="{yy:.1f}" x2="{W - R}" y2="{yy:.1f}" class="svg-line"/>')
        grid.append(
            f'<text x="{L - 6}" y="{yy + 3:.1f}" text-anchor="end" class="svg-faint" font-size="10">'
            f'{v:+.1f}%</text>'
        )
    zero_y = y(0.0)
    pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in zip(xs, cum))
    cls = "stroke-green" if cum[-1] >= 0 else "stroke-red"
    first_date = _fmt_date(closed[0].exit_date)
    last_date = _fmt_date(closed[-1].exit_date)
    dots = "".join(
        f'<circle cx="{x(i):.1f}" cy="{y(v):.1f}" r="3" class="{"fill-green" if v >= 0 else "fill-red"}"/>'
        for i, v in zip(xs, cum)
    )
    return (
        f'<svg viewBox="0 0 {W} {H}" style="max-height:260px">'
        + "".join(grid)
        + f'<line x1="{L}" y1="{zero_y:.1f}" x2="{W - R}" y2="{zero_y:.1f}" class="svg-zero"/>'
        + f'<polyline points="{pts}" class="{cls}"/>'
        + dots
        + f'<text x="{L}" y="{H - 10}" class="svg-faint" font-size="10">{escape(first_date)}</text>'
        + f'<text x="{W - R}" y="{H - 10}" text-anchor="end" class="svg-faint" font-size="10">{escape(last_date)}</text>'
        + f'<text x="{W - R}" y="{T + 12}" text-anchor="end" class="{"fill-green" if cum[-1] >= 0 else "fill-red"}" font-size="12" font-weight="700">{cum[-1]:+.2f}%</text>'
        + "</svg>"
        + f'<div class="note">Kapanan {len(closed)} işlem · eşit ağırlık, basit toplam getiri · çıkış tarihine göre</div>'
    )


def _svg_returns(outcomes: list[Outcome]) -> str:
    items = [o for o in outcomes if o.return_pct is not None]
    items.sort(key=lambda o: (o.record.bar, o.record.symbol))
    if not items:
        return '<div class="note">Getiri verisi olan sinyal yok.</div>'
    n = len(items)
    W = max(560, 110 + n * 42)
    H = 260
    L, R, T, B = 50, 16, 22, 44
    plot_h = H - T - B
    vals = [o.return_pct for o in items]
    max_abs = max(max(abs(v) for v in vals), 1.0) * 1.15
    zero = T + plot_h / 2

    def y(v: float) -> float:
        return zero - (v / max_abs) * (plot_h / 2)

    step = (W - L - R) / n
    bar_w = min(24.0, step * 0.62)
    parts = [
        f'<line x1="{L}" y1="{zero:.1f}" x2="{W - R}" y2="{zero:.1f}" class="svg-zero"/>',
        f'<line x1="{L}" y1="{T}" x2="{W - R}" y2="{T}" class="svg-line"/>',
        f'<line x1="{L}" y1="{H - B}" x2="{W - R}" y2="{H - B}" class="svg-line"/>',
        f'<text x="{L - 6}" y="{T + 4}" text-anchor="end" class="svg-faint" font-size="9">+{max_abs:.0f}%</text>',
        f'<text x="{L - 6}" y="{H - B}" text-anchor="end" class="svg-faint" font-size="9">-{max_abs:.0f}%</text>',
    ]
    for i, o in enumerate(items):
        cx = L + step * (i + 0.5)
        v = o.return_pct
        top = min(y(v), zero)
        h = abs(y(v) - zero)
        if v > 0:
            cls = "fill-green"
        elif v < 0:
            cls = "fill-red"
        else:
            cls = "fill-muted"
        h = max(h, 1.0)
        parts.append(f'<rect x="{cx - bar_w / 2:.1f}" y="{top:.1f}" width="{bar_w:.1f}" height="{h:.1f}" rx="2" class="{cls}"/>')
        ty = top - 4 if v >= 0 else top + h + 10
        parts.append(f'<text x="{cx:.1f}" y="{ty:.1f}" text-anchor="middle" class="svg-text" font-size="9">{v:+.1f}%</text>')
        tv_href = escape(tradingview_url(o.record.symbol))
        parts.append(
            f'<a href="{tv_href}" target="_blank" rel="noopener noreferrer">'
            f'<text x="{cx:.1f}" y="{H - 10}" text-anchor="middle" class="svg-muted" font-size="9">{escape(o.record.symbol)}</text>'
            "</a>"
        )
    return (
        f'<svg viewBox="0 0 {W} {H}" style="max-height:280px">'
        + "".join(parts)
        + "</svg>"
        + f'<div class="note">Kapanan işlemler çıkış getirisi, açık pozisyonlar anlık getiri · giriş sırasına göre</div>'
    )


def _svg_exit_reasons(outcomes: list[Outcome]) -> str:
    closed = [o for o in outcomes if o.status == "closed"]
    most = sum(1 for o in closed if o.exit_reason == "MOST Aşağı Kesişim")
    stop = sum(1 for o in closed if o.exit_reason == "Stop-Loss")
    rows = [("MOST Aşağı Kesişim", most, "fill-amber"), ("Stop-Loss", stop, "fill-red")]
    total = max(most + stop, 1)
    W, H = 560, 120
    bars = []
    for i, (label, count, cls) in enumerate(rows):
        yy = 22 + i * 42
        w = (count / total) * (W - 230) if count else 0.0
        bars.append(
            f'<text x="0" y="{yy + 14}" class="svg-muted" font-size="12">{escape(label)}</text>'
            f'<rect x="150" y="{yy}" width="{max(w, 0):.1f}" height="20" rx="4" class="{cls}"/>'
            f'<text x="{156 + max(w, 0):.1f}" y="{yy + 14}" class="svg-text" font-size="12" font-weight="700">{count}</text>'
        )
    if not closed:
        bars.append(f'<text x="0" y="30" class="svg-muted" font-size="12">Henüz kapanan işlem yok.</text>')
    return f'<svg viewBox="0 0 {W} {H}">{"".join(bars)}</svg>'


# --- HTML --------------------------------------------------------------------
def _badge_for(o: Outcome) -> str:
    if o.status == "open":
        html = '<span class="badge open">Açık</span>'
    elif o.status == "closed":
        if o.exit_reason == "Stop-Loss":
            html = '<span class="badge reason-stop">Stop-Loss</span>'
        elif o.exit_reason == "MOST Aşağı Kesişim":
            html = '<span class="badge reason-most">MOST Aşağı Kesişim</span>'
        else:
            html = f'<span class="badge closed">{escape(o.exit_reason or "Kapanan")}</span>'
    else:
        html = '<span class="badge closed">Veri yok</span>'
    if o.approximate:
        html += ' <span class="badge closed" title="Kayıtlı parametrelerle işlem birebir eşleşmedi; bar bazlı yaklaşık hesap">Yaklaşık</span>'
    return html


def _trade_tip(o: Outcome) -> str:
    t = o.trade
    if t is None:
        return ""
    return escape(
        f"HH: {_fmt_date(t.hh_date)} ({_fmt_price(t.hh_price)}) · "
        f"HH onayı: {_fmt_date(t.hh_confirm_date)} · "
        f"Stop dip: {_fmt_date(t.low_date)} ({_fmt_price(t.low_price)})"
    )


def _report_link(source: str) -> str:
    href = f"{REPORTS_REL_DIR}/{quote(source, safe='')}.html"
    return (
        f'<a class="src-link" href="{escape(href)}" target="_blank" '
        f'rel="noopener noreferrer">{escape(source)}</a>'
    )


def _open_rows(outcomes: list[Outcome]) -> str:
    rows = []
    for o in sorted(outcomes, key=lambda x: (x.record.bar, x.record.symbol), reverse=True):
        r = o.record
        tf_label = TIMEFRAME_LABELS[r.timeframe]
        ret = o.return_pct
        rows.append(
            f'<tr data-search="{escape(f"{r.symbol} {r.name} {tf_label}".lower())}">'
            f'<td class="sym">{sym_link(r.symbol)}</td>'
            f'<td class="name" title="{escape(r.name)}">{escape(r.name)}</td>'
            f'<td>{tf_label}</td>'
            f'<td class="num">{_fmt_date(r.bar)}</td>'
            f'<td class="num">{_fmt_price(r.entry)}</td>'
            f'<td class="num">{_fmt_price(r.stop)}</td>'
            f'<td class="num">{_fmt_price(o.last_close)}</td>'
            f'<td class="{_ret_class(ret)}">{_fmt_pct(ret)}</td>'
            f'<td class="num">{o.bars if o.bars is not None else "—"}</td>'
            f'<td class="num" title="Kaynak rapor">{_report_link(r.source)}</td>'
            "</tr>"
        )
    return "\n".join(rows)


def _closed_rows(outcomes: list[Outcome]) -> str:
    rows = []
    for o in sorted(outcomes, key=lambda x: (x.exit_date or x.record.bar, x.record.symbol), reverse=True):
        r = o.record
        tf_label = TIMEFRAME_LABELS[r.timeframe]
        ret = o.return_pct
        rows.append(
            f'<tr data-search="{escape(f"{r.symbol} {r.name} {tf_label}".lower())}">'
            f'<td class="sym">{sym_link(r.symbol)}</td>'
            f'<td class="name" title="{escape(r.name)}">{escape(r.name)}</td>'
            f'<td>{tf_label}</td>'
            f'<td class="num" title="{_trade_tip(o)}">{_fmt_date(r.bar)}</td>'
            f'<td class="num">{_fmt_price(r.entry)}</td>'
            f'<td class="num">{_fmt_price(r.stop)}</td>'
            f'<td>{_badge_for(o)}</td>'
            f'<td class="num">{_fmt_date(o.exit_date)}</td>'
            f'<td class="num">{_fmt_price(o.exit_price)}</td>'
            f'<td class="{_ret_class(ret)}">{_fmt_pct(ret)}</td>'
            f'<td class="num">{o.bars if o.bars is not None else "—"}</td>'
            f'<td class="num" title="Kaynak rapor">{_report_link(r.source)}</td>'
            "</tr>"
        )
    return "\n".join(rows)


def _stat_row(label: str, daily: str, hourly: str, total: str) -> str:
    return (
        f"<tr><td>{escape(label)}</td>"
        f'<td class="num">{daily}</td>'
        f'<td class="num">{hourly}</td>'
        f'<td class="num">{total}</td></tr>'
    )


_INDEX_TF_SHORT = {"1d": "Günlük", "1h": "Saatlik"}


def _index_status_tip(status: IndexStatus) -> str:
    if status.state in ("open", "new") and status.trade is not None:
        t = status.trade
        return (
            f"Giriş {_fmt_date(t.entry_date)} @ {_fmt_price(t.entry_price)} · "
            f"Stop {_fmt_price(t.stop)} · Son {_fmt_price(status.last_close)} ({_fmt_date(status.last_date)}) · "
            f"Getiri {_fmt_pct(t.return_pct)} · Tutma {t.bars if t.bars is not None else '—'} bar"
        )
    if status.state == "tracking":
        return (
            f"HH onaylı takip aktif · Stop {_fmt_price(status.tracking_stop)} · "
            f"MOST yukarı kesişimi bekleniyor · Son {_fmt_price(status.last_close)} ({_fmt_date(status.last_date)})"
        )
    if status.state == "flat":
        t = status.last_closed
        if t is not None and t.status == "closed":
            return (
                f"Devam eden pozisyon yok · Son işlem {_fmt_date(t.exit_date)} "
                f"{t.exit_reason or 'kapanış'} · {_fmt_pct(t.return_pct)}"
            )
        return "Devam eden pozisyon ya da takip kurulumu yok."
    return "XU100 verisi alınamadı."


def _index_status_inline(statuses: dict[str, IndexStatus]) -> str:
    parts = []
    for tf in ("1h", "1d"):
        st = statuses.get(tf)
        if st is None:
            continue
        label, badge_cls = _INDEX_STATE_LABELS.get(st.state, _INDEX_STATE_LABELS["nodata"])
        parts.append(
            f'<span class="{badge_cls}" title="{escape(_index_status_tip(st))}">'
            f'{escape(_INDEX_TF_SHORT[tf])} {escape(label)}</span>'
        )
    if not parts:
        return ""
    return '<span class="idx-inline">BIST100: ' + " / ".join(parts) + "</span>"


def build_html(
    outcomes: list[Outcome],
    *,
    report_count: int,
    index_statuses: dict[str, IndexStatus] | None = None,
    generated_at: datetime | None = None,
) -> str:
    generated_at = generated_at or datetime.now()
    daily = [o for o in outcomes if o.record.timeframe == "1d"]
    hourly = [o for o in outcomes if o.record.timeframe == "1h"]
    st_all = _subset_stats(outcomes)
    st_d = _subset_stats(daily)
    st_h = _subset_stats(hourly)

    open_outcomes = [o for o in outcomes if o.status == "open"]
    closed_outcomes = [o for o in outcomes if o.status == "closed"]
    nodata_outcomes = [o for o in outcomes if o.status == "nodata"]

    latest = max(
        (o.last_date for o in outcomes if o.last_date is not None),
        default=None,
    )
    bars_seen = sorted({o.record.bar for o in outcomes})
    first_bar = bars_seen[0] if bars_seen else None

    meta = [
        f'<span class="chip">Kaynak rapor <b>{report_count}</b></span>',
        f'<span class="chip">Sinyal <b>{len(outcomes)}</b></span>',
        f'<span class="chip">Günlük <b>{len(daily)}</b> · Saatlik <b>{len(hourly)}</b></span>',
    ]
    if first_bar is not None:
        meta.append(f'<span class="chip">İlk sinyal <b>{_fmt_date(first_bar)}</b></span>')
    if latest is not None:
        meta.append(f'<span class="chip">Son veri <b>{_fmt_date(latest)}</b></span>')
    meta.append(f'<span class="chip">Rapor <b>{generated_at.strftime("%d.%m.%Y %H:%M")}</b></span>')
    meta_html = "".join(meta)

    def cards_html(st: dict) -> str:
        win_rate = f"{st['win_rate']:.1f}%".replace(".", ",") if st["win_rate"] is not None else "—"
        return (
            '<div class="cards">'
            f'<div class="card"><div class="k">Toplam Sinyal</div><div class="v">{st["total"]}</div>'
            '<div class="n">Tüm tarama raporları, tekilleştirilmiş</div></div>'
            f'<div class="card blue"><div class="k">Açık Pozisyon</div><div class="v">{st["open"]}</div>'
            '<div class="n">Hâlâ devam eden sinyaller</div></div>'
            f'<div class="card"><div class="k">Kapanan İşlem</div><div class="v">{st["closed"]}</div>'
            f'<div class="n">MOST {st["most_exits"]} · Stop {st["stop_exits"]}</div></div>'
            f'<div class="card green"><div class="k">Kazanma Oranı</div>'
            f'<div class="v">{win_rate}</div>'
            f'<div class="n">{st["wins"]} kazanan / {st["losses"]} kaybeden</div></div>'
            f'<div class="card {"green" if (st["avg_closed"] or 0) >= 0 else "amber"}"><div class="k">Ort. Getiri (Kapanan)</div>'
            f'<div class="v">{_fmt_pct(st["avg_closed"])}</div>'
            f'<div class="n">Medyan {_fmt_pct(st["median_closed"])}</div></div>'
            f'<div class="card"><div class="k">Profit Factor</div><div class="v">{_fmt_pf(st["pf"])}</div>'
            f'<div class="n">En iyi {_fmt_pct(st["best"])} · En kötü {_fmt_pct(st["worst"])}</div></div>'
            f'<div class="card {"green" if (st["open_sum"] or 0) >= 0 else "amber"}"><div class="k">Toplam Getiri (Açık)</div>'
            f'<div class="v">{_fmt_pct(st["open_sum"])}</div>'
            f'<div class="n">Eşit ağırlık, basit toplam · {st["open_rets"]} açık</div></div>'
            f'<div class="card {"green" if (st["open_avg"] or 0) >= 0 else "amber"}"><div class="k">Ort. Getiri (Açık)</div>'
            f'<div class="v">{_fmt_pct(st["open_avg"])}</div>'
            f'<div class="n">Medyan {_fmt_pct(st["open_median"])} · {st["open_rets"]} açık</div></div>'
            f'<div class="card"><div class="k">Kârda / Zararda (AÇIK)</div>'
            f'<div class="v">{st["open_pos"]} / {st["open_neg"]}</div>'
            f'<div class="n">En iyi {_fmt_pct(st["open_best"])} · En kötü {_fmt_pct(st["open_worst"])}</div></div>'
            "</div>"
        )

    def charts_html(subset: list[Outcome], st: dict) -> str:
        donut_parts = [
            ("Açık", st["open"], "var(--blue)"),
            ("Kazanan", st["wins"], "var(--green)"),
            ("Kaybeden", st["losses"], "var(--red)"),
            ("Başabaş", st["flats"], "var(--amber)"),
        ]
        nd = sum(1 for o in subset if o.status == "nodata")
        if nd:
            donut_parts.append(("Veri yok", nd, "var(--faint)"))
        donut_html = _svg_donut(donut_parts)
        return (
            '<div class="charts">'
            f'<div class="chart"><h3>Durum Dağılımı</h3>{donut_html}</div>'
            f'<div class="chart"><h3>Kümülatif Getiri Eğrisi</h3>{_svg_cumulative(subset)}</div>'
            f'<div class="chart"><h3>İşlem Getirileri</h3>{_svg_returns(subset)}</div>'
            f'<div class="chart"><h3>Çıkış Nedenleri</h3>{_svg_exit_reasons(subset)}</div>'
            "</div>"
        )

    cards = cards_html(st_all)
    charts = (
        '<section>'
        '<div class="sec-head"><div><h2>Grafikler</h2>'
        '<p>Sinyal durumu, kümülatif getiri, işlem bazlı getiri ve çıkış nedenleri</p></div></div>'
        f'{charts_html(outcomes, st_all)}</section>'
    )

    daily_section = (
        '<section>'
        '<div class="sec-head"><div><h2>Günlük (1d)</h2>'
        f'<p>Günlük zaman dilimi sinyalleri · {len(daily)} işlem</p></div></div>'
        f'{cards_html(st_d)}{charts_html(daily, st_d)}</section>'
    )
    hourly_section = (
        '<section>'
        '<div class="sec-head"><div><h2>Saatlik (1h)</h2>'
        f'<p>Saatlik zaman dilimi sinyalleri · {len(hourly)} işlem</p></div></div>'
        f'{cards_html(st_h)}{charts_html(hourly, st_h)}</section>'
    )

    def pct_cell(v):
        return f'<span class="{_ret_class(v)}">{_fmt_pct(v)}</span>'

    stat_rows = [
        _stat_row("Toplam sinyal", str(st_d["total"]), str(st_h["total"]), str(st_all["total"])),
        _stat_row("Açık", str(st_d["open"]), str(st_h["open"]), str(st_all["open"])),
        _stat_row("Kapanan", str(st_d["closed"]), str(st_h["closed"]), str(st_all["closed"])),
        _stat_row("Kazanan / Kaybeden", f'{st_d["wins"]} / {st_d["losses"]}', f'{st_h["wins"]} / {st_h["losses"]}', f'{st_all["wins"]} / {st_all["losses"]}'),
        _stat_row(
            "Kazanma oranı",
            f'{st_d["win_rate"]:.1f}%'.replace(".", ",") if st_d["win_rate"] is not None else "—",
            f'{st_h["win_rate"]:.1f}%'.replace(".", ",") if st_h["win_rate"] is not None else "—",
            f'{st_all["win_rate"]:.1f}%'.replace(".", ",") if st_all["win_rate"] is not None else "—",
        ),
        _stat_row(
            "Ortalama getiri (kapanan)",
            _fmt_pct(st_d["avg_closed"]), _fmt_pct(st_h["avg_closed"]), _fmt_pct(st_all["avg_closed"]),
        ),
        _stat_row(
            "Medyan getiri (kapanan)",
            _fmt_pct(st_d["median_closed"]), _fmt_pct(st_h["median_closed"]), _fmt_pct(st_all["median_closed"]),
        ),
        _stat_row(
            "En iyi / En kötü",
            f'{_fmt_pct(st_d["best"])} / {_fmt_pct(st_d["worst"])}',
            f'{_fmt_pct(st_h["best"])} / {_fmt_pct(st_h["worst"])}',
            f'{_fmt_pct(st_all["best"])} / {_fmt_pct(st_all["worst"])}',
        ),
        _stat_row(
            "Açık kârda / zararda",
            f'{st_d["open_pos"]} / {st_d["open_neg"]}',
            f'{st_h["open_pos"]} / {st_h["open_neg"]}',
            f'{st_all["open_pos"]} / {st_all["open_neg"]}',
        ),
        _stat_row(
            "Toplam getiri (açık)",
            _fmt_pct(st_d["open_sum"]), _fmt_pct(st_h["open_sum"]), _fmt_pct(st_all["open_sum"]),
        ),
        _stat_row(
            "Ortalama getiri (açık)",
            _fmt_pct(st_d["open_avg"]), _fmt_pct(st_h["open_avg"]), _fmt_pct(st_all["open_avg"]),
        ),
        _stat_row(
            "Medyan getiri (açık)",
            _fmt_pct(st_d["open_median"]), _fmt_pct(st_h["open_median"]), _fmt_pct(st_all["open_median"]),
        ),
        _stat_row(
            "En iyi / En kötü (açık)",
            f'{_fmt_pct(st_d["open_best"])} / {_fmt_pct(st_d["open_worst"])}',
            f'{_fmt_pct(st_h["open_best"])} / {_fmt_pct(st_h["open_worst"])}',
            f'{_fmt_pct(st_all["open_best"])} / {_fmt_pct(st_all["open_worst"])}',
        ),
        _stat_row(
            "Profit factor",
            _fmt_pf(st_d["pf"]), _fmt_pf(st_h["pf"]), _fmt_pf(st_all["pf"]),
        ),
        _stat_row(
            "Ort. tutma (bar)",
            f'{st_d["avg_bars"]:.1f}'.replace(".", ",") if st_d["avg_bars"] is not None else "—",
            f'{st_h["avg_bars"]:.1f}'.replace(".", ",") if st_h["avg_bars"] is not None else "—",
            f'{st_all["avg_bars"]:.1f}'.replace(".", ",") if st_all["avg_bars"] is not None else "—",
        ),
        _stat_row("MOST aşağı kesişim", str(st_d["most_exits"]), str(st_h["most_exits"]), str(st_all["most_exits"])),
        _stat_row("Stop-Loss", str(st_d["stop_exits"]), str(st_h["stop_exits"]), str(st_all["stop_exits"])),
    ]

    stats_section = (
        '<section>'
        '<div class="sec-head"><div><h2>Ayrıntılı İstatistikler</h2>'
        '<p>Zaman dilimi ve toplam kırılımı · kapanan işlemler üzerinden kazanma oranı ve profit factor</p></div></div>'
        '<div class="table-wrap" style="padding:4px 8px">'
        '<table class="stat-table">'
        '<thead><tr><th>Metrik</th><th class="num">Günlük (1d)</th><th class="num">Saatlik (1h)</th><th class="num">Toplam</th></tr></thead>'
        f'<tbody>{"".join(stat_rows)}</tbody></table></div></section>'
    )

    if open_outcomes:
        open_tbody = _open_rows(open_outcomes)
    else:
        open_tbody = '<tr class="empty-row"><td class="empty" colspan="10">Açık pozisyon bulunmuyor.</td></tr>'

    if closed_outcomes:
        closed_tbody = _closed_rows(closed_outcomes)
    else:
        closed_tbody = '<tr class="empty-row"><td class="empty" colspan="12">Kapanan işlem bulunmuyor.</td></tr>'

    nodata_note = ""
    if nodata_outcomes:
        syms = ", ".join(sorted({o.record.symbol for o in nodata_outcomes}))
        nodata_note = f'<p class="sub" style="margin-top:8px">Veri bulunamayan sinyaller: {escape(syms)}</p>'

    open_section = (
        '<section>'
        '<div class="sec-head"><div>'
        f'<h2>Açık Pozisyonlar</h2>'
        f'<p>Hâlâ devam eden sinyaller · {len(open_outcomes)} işlem</p></div>'
        '<input class="search" id="q" type="search" placeholder="Hisse ara (kod veya şirket)…" autocomplete="off">'
        '</div>'
        '<div class="table-wrap"><table class="filterable">'
        '<thead><tr><th>Sembol</th><th>Şirket</th><th>Zaman Dilimi</th>'
        '<th class="num">Sinyal Barı</th><th class="num">Giriş</th><th class="num">Stop-Loss</th>'
        '<th class="num">Son Fiyat</th><th class="num">Getiri</th><th class="num">Tutma (bar)</th>'
        '<th class="num">Kaynak</th></tr></thead>'
        f'<tbody>{open_tbody}</tbody></table></div></section>'
    )

    closed_section = (
        '<section>'
        '<div class="sec-head"><div>'
        f'<h2>Kapanan İşlemler</h2>'
        f'<p>Çıkış kurallarına göre kapanmış sinyaller · {len(closed_outcomes)} işlem</p></div>'
        '</div>'
        '<div class="table-wrap"><table class="filterable">'
        '<thead><tr><th>Sembol</th><th>Şirket</th><th>Zaman Dilimi</th>'
        '<th class="num">Sinyal Barı</th><th class="num">Giriş</th><th class="num">Stop-Loss</th>'
        '<th>Çıkış Nedeni</th><th class="num">Çıkış Barı</th><th class="num">Çıkış Fiyatı</th>'
        '<th class="num">Getiri</th><th class="num">Tutma (bar)</th><th class="num">Kaynak</th></tr></thead>'
        f'<tbody>{closed_tbody}</tbody></table></div></section>'
    )

    index_inline = (
        _index_status_inline(index_statuses) if index_statuses else ""
    )

    body = f"""<div class="wrap">
<header class="top">
  <div>
    <h1>BIST Tüm Paylar — Sinyal Sonuç Raporu{index_inline}</h1>
    <div class="meta">{meta_html}</div>
  </div>
  <button class="theme" id="themeToggle" type="button" aria-label="Tema değiştir">
    <span class="dot" aria-hidden="true"></span><span class="lbl">Aydınlık Tema</span>
  </button>
</header>
{cards}
{charts}
{daily_section}
{hourly_section}
{stats_section}
{open_section}
{closed_section}
{nodata_note}
<footer>
  <span>lazboz</span>
</footer>
</div>"""
    return render_page("BIST Tüm Paylar — Sinyal Sonuç Raporu", body, extra_css=_EXTRA_CSS)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Tarama sinyallerinin durum raporu (HTML)")
    parser.add_argument("--dizin", default=str(TARAMALAR_DIR), help="Tarama HTML raporlarının dizini")
    parser.add_argument("--acma-yok", action="store_true", help="Raporu tarayıcıda açma")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    warnings.filterwarnings("ignore")
    args = parse_args(argv)
    report_dir = Path(args.dizin)
    records, report_count = collect_signals(report_dir)
    print(f"Rapor sayisi: {report_count} | benzersiz sinyal: {len(records)}")
    if not records:
        print("Sinyal bulunamadi; BIST 100 durum bolumu ile rapor uretiliyor.")
    outcomes = build_outcomes(records)
    index_statuses = build_index_statuses()
    for tf in SUPPORTED_TIMEFRAMES:
        s = index_statuses.get(tf)
        if s is not None:
            label, _ = _INDEX_STATE_LABELS.get(s.state, _INDEX_STATE_LABELS["nodata"])
            print(f"  [BIST 100 {TIMEFRAME_LABELS[tf]}] {label}")
    st = _subset_stats(outcomes)
    print(
        f"Durum: acik {st['open']} | kapanan {st['closed']} | kazanan {st['wins']} | kaybeden {st['losses']}"
        f" | ort getiri (kapanan) {_fmt_pct(st['avg_closed'])} | PF {_fmt_pf(st['pf'])}"
    )
    for o in outcomes:
        r = o.record
        tf_label = TIMEFRAME_LABELS[r.timeframe]
        if o.status == "open":
            print(
                f"  [ACIK]    {r.symbol:<6} {tf_label:<10} giris {_fmt_date(r.bar)} @ {_fmt_price(r.entry)}"
                f" | son {_fmt_price(o.last_close)} | {_fmt_pct(o.return_pct)}"
            )
        elif o.status == "closed":
            print(
                f"  [KAPANAN] {r.symbol:<6} {tf_label:<10} giris {_fmt_date(r.bar)} @ {_fmt_price(r.entry)}"
                f" | {o.exit_reason} {_fmt_date(o.exit_date)} @ {_fmt_price(o.exit_price)} | {_fmt_pct(o.return_pct)}"
            )
        else:
            print(f"  [VERI YOK] {r.symbol} {tf_label} giris {_fmt_date(r.bar)}")

    html = build_html(outcomes, report_count=report_count, index_statuses=index_statuses)
    out_path = OUTPUT_PATH
    out_path.write_text(html, encoding="utf-8")
    print(f"HTML yazildi: {out_path.resolve()}")
    if not args.acma_yok:
        open_in_chrome(out_path)


if __name__ == "__main__":
    main()
