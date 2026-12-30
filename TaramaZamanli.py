#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BIST acik gunlerde zamanlanmis tarama ve sonuc calistiricisi.

Borsa Istanbul'un o gun acik olup olmadigini denetler; aciksa sirasiyla:

1) ``python Strateji.py --acma-yok``  (1d + 1h, Taramalar/ raporu)
2) ``python Sonuc.py --acma-yok``     (Sonuclar.html)

calistirir. Cikti ``Loglar/zamanli_YYYYMMDD.log`` dosyasina yazilir.
Zamanlayici olarak GitHub Actions veya yerel gorev zamanlayici kullanilabilir.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "Loglar"
ISTANBUL_TZ = timezone(timedelta(hours=3))

KNOWN_HOLIDAY_YEARS = {2026, 2027}

# Borsa Istanbul Pay Piyasasi resmi tatil gunleri (kapali).
# Kaynak: https://www.borsaistanbul.com/resmi-tatil-gunler
BIST_CLOSED: set[date] = {
    # 2026
    date(2026, 1, 1),    # Yilbasi
    date(2026, 3, 20),   # Ramazan Bayrami
    date(2026, 3, 21),
    date(2026, 3, 22),
    date(2026, 4, 23),   # Ulusal Egemenlik ve Cocuk Bayrami
    date(2026, 5, 1),    # Emek ve Dayanisma Gunu
    date(2026, 5, 19),   # Ataturk'u Anma, Genclik ve Spor Bayrami
    date(2026, 5, 27),   # Kurban Bayrami
    date(2026, 5, 28),
    date(2026, 5, 29),
    date(2026, 5, 30),
    date(2026, 7, 15),   # Demokrasi ve Milli Birlik Gunu
    date(2026, 8, 30),   # Zafer Bayrami
    date(2026, 10, 29),  # Cumhuriyet Bayrami
    # 2027
    date(2027, 1, 1),    # Yilbasi
    date(2027, 3, 9),    # Ramazan Bayrami
    date(2027, 3, 10),
    date(2027, 3, 11),
    date(2027, 4, 23),   # Ulusal Egemenlik ve Cocuk Bayrami
    date(2027, 5, 1),    # Emek ve Dayanisma Gunu
    date(2027, 5, 15),   # Kurban Bayrami arifesi (hafta sonu)
    date(2027, 5, 16),   # Kurban Bayrami
    date(2027, 5, 17),
    date(2027, 5, 18),
    date(2027, 5, 19),   # Kurban Bayrami son gunu + 19 Mayis
    date(2027, 7, 15),   # Demokrasi ve Milli Birlik Gunu
    date(2027, 8, 30),   # Zafer Bayrami
    date(2027, 10, 29),  # Cumhuriyet Bayrami
}

# Yarim gun seans yapilan gunler (Pay Piyasasi kapanisi 13:00).
BIST_HALF_DAYS: set[date] = {
    date(2026, 3, 19),   # Ramazan Bayrami arifesi
    date(2026, 5, 26),   # Kurban Bayrami arifesi
    date(2026, 10, 28),  # Cumhuriyet Bayrami arifesi
    date(2027, 3, 8),    # Ramazan Bayrami arifesi
    date(2027, 10, 28),  # Cumhuriyet Bayrami arifesi
}

TARAMA_TIMEOUT_SEC = 45 * 60
SONUC_TIMEOUT_SEC = 10 * 60


def market_state(day: date) -> str:
    """Gunun BIST durumu: 'closed', 'half' veya 'open'."""
    if day.weekday() >= 5 or day in BIST_CLOSED:
        return "closed"
    if day in BIST_HALF_DAYS:
        return "half"
    return "open"


def should_run(now: datetime, force: bool = False) -> tuple[bool, str]:
    """Bu calistirmada tarama yapilmali mi? (karar, gerekce) dondurur."""
    if force:
        return True, "zorla calistirma (--force)"
    day = now.date()
    state = market_state(day)
    if state == "closed":
        reason = "hafta sonu" if day.weekday() >= 5 else "resmi tatil"
        return False, f"BIST kapali ({reason})"
    if state == "half":
        hm = (now.hour, now.minute)
        # Yarim gunde ogleden sonra seans yok; 18:30'daki kapanis sonrasi
        # calistirma gunluk barin kesinlesmesi icin yine yapilir.
        if (13, 0) <= hm < (18, 15):
            return False, "BIST yarim gun; ogleden sonra seans kapali"
    if day.year not in KNOWN_HOLIDAY_YEARS:
        return True, f"BIST acik (uyari: {day.year} tatil takvimi tanimli degil)"
    return True, "BIST yarim gun" if state == "half" else "BIST acik"


def _log_path(now: datetime) -> Path:
    return LOG_DIR / f"zamanli_{now:%Y%m%d}.log"


def _write_log(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text)
        if not text.endswith("\n"):
            fh.write("\n")


def _child_python() -> str:
    """Strateji/Sonuc icin python.exe yolunu dondurur (pythonw altindan cagrilsa bile)."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        candidate = exe.with_name("python.exe")
        if candidate.is_file():
            return str(candidate)
    return str(exe)


def _run_step(
    python_exe: str,
    args: list[str],
    log_path: Path,
    label: str,
    timeout: int,
) -> bool:
    _write_log(log_path, f"[{label}] basliyor: {python_exe} {' '.join(args)}")
    started = time.monotonic()
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [python_exe, *args],
            cwd=str(HERE),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            creationflags=creationflags,
        )
        output = proc.stdout.decode("utf-8", errors="replace")
        output = output.replace("\r\n", "\n").replace("\r", "\n").rstrip()
        elapsed = time.monotonic() - started
        if output:
            _write_log(log_path, output)
        _write_log(log_path, f"[{label}] bitti: cikis={proc.returncode} sure={elapsed:.1f}s")
        return proc.returncode == 0
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or b"").decode("utf-8", errors="replace")
        output = output.replace("\r\n", "\n").replace("\r", "\n").rstrip()
        elapsed = time.monotonic() - started
        if output:
            _write_log(log_path, output)
        _write_log(log_path, f"[{label}] ZAMAN ASIMI ({timeout}s) sure={elapsed:.1f}s")
        return False
    except OSError as exc:
        _write_log(log_path, f"[{label}] baslatma hatasi: {exc}")
        return False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="BIST acik gunlerde zamanlanmis Tarama + Sonuc calistiricisi")
    p.add_argument("--force", action="store_true", help="Hafta sonu/tatil kontrolunu atla (test icin).")
    p.add_argument("--dry-run", action="store_true", help="Tarama calistirmadan karari yazdir/logla.")
    return p.parse_args(argv)


def _safe_print(text: str) -> None:
    if sys.stdout is not None:
        try:
            print(text)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now = datetime.now(ISTANBUL_TZ)
    log_path = _log_path(now)
    run, reason = should_run(now, force=args.force)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S %z")
    _write_log(log_path, f"\n===== {stamp} | {reason} =====")

    if not run:
        _safe_print(f"{stamp} | atlandi: {reason}")
        return 0

    if args.dry_run:
        _write_log(log_path, "dry-run: Strateji.py ve Sonuc.py calistirilmayacak.")
        _safe_print(f"{stamp} | calistirilir: {reason} (dry-run)")
        return 0

    python_exe = _child_python()
    _write_log(log_path, f"Python: {python_exe}")
    total_started = time.monotonic()

    if not _run_step(
        python_exe,
        ["Strateji.py", "--acma-yok"],
        log_path,
        "1/2 Strateji.py",
        TARAMA_TIMEOUT_SEC,
    ):
        _write_log(log_path, "Strateji.py basarisiz; Sonuc.py calistirilmadi.")
        _safe_print(f"{stamp} | Strateji.py basarisiz (ayrinti: {log_path})")
        return 1

    if not _run_step(
        python_exe,
        ["Sonuc.py", "--acma-yok"],
        log_path,
        "2/2 Sonuc.py",
        SONUC_TIMEOUT_SEC,
    ):
        _write_log(log_path, "Sonuc.py basarisiz.")
        _safe_print(f"{stamp} | Sonuc.py basarisiz (ayrinti: {log_path})")
        return 1

    _write_log(log_path, f"tamamlandi: toplam {time.monotonic() - total_started:.1f}s")
    _safe_print(f"{stamp} | tamamlandi")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
