"""Bridge smoke test for the Exness MT5 build.

Stage 1 tries a small matrix of ways to attach to the terminal and prints what
the terminal window and process look like at each step, so a failure says why.
Stage 2 logs in and reads the account, symbols and a live tick.
"""
import glob
import os
import shutil
import subprocess
import sys
import time
import datetime

import MetaTrader5 as mt5

PATH = os.environ.get("MT5_PATH") or None
SUMMARY = os.environ.get("GITHUB_STEP_SUMMARY")
ALT = r"C:\Program Files\MetaTrader 5"


def utc():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def note(line):
    print(line, flush=True)
    if SUMMARY:
        try:
            with open(SUMMARY, "a", encoding="utf-8") as f:
                f.write(str(line).replace("\n", " ") + "\n")
        except Exception:
            pass


def ps(cmd):
    try:
        return subprocess.check_output(["powershell", "-NoProfile", "-Command", cmd],
                                       text=True, errors="replace", timeout=60).strip()
    except Exception as e:
        return "ps error %s" % e


def window_info():
    return ps("Get-Process terminal64 -ErrorAction SilentlyContinue | "
              "Select-Object Id,MainWindowTitle,Path | Format-List | Out-String")


def kill_terminal():
    ps("Get-Process terminal64 -ErrorAction SilentlyContinue | Stop-Process -Force")
    time.sleep(5)


def attempt(label, **kw):
    ok = False
    try:
        ok = mt5.initialize(PATH, timeout=60000, **kw) if PATH else mt5.initialize(timeout=60000, **kw)
    except Exception as e:
        note("ATTEMPT %s raised %s" % (label, e))
        return False
    note("ATTEMPT %s ok=%s last_error=%s" % (label, ok, mt5.last_error()))
    if not ok:
        note("WINDOW %s :: %s" % (label, window_info().replace("\n", " | ")[:400]))
        time.sleep(8)
    return ok


def main():
    note("SMOKE_START %s python %s pkg %s path=%s" % (
        utc(), sys.version.split()[0], mt5.__version__, PATH))
    if PATH and os.path.exists(PATH):
        note("EXE %s version=%s" % (PATH, ps("(Get-Item '%s').VersionInfo.FileVersion" % PATH)))

    ok = attempt("A_plain_path")
    if not ok:
        ok = attempt("B_portable", portable=True)
    if not ok:
        kill_terminal()
        ok = attempt("C_launch_portable_then_plain")
        if not ok:
            note("WINDOW_AFTER_LAUNCH :: %s" % window_info().replace("\n", " | ")[:400])
    if not ok and PATH:
        # last resort: mirror the install where the package expects it
        try:
            if not os.path.exists(ALT):
                shutil.copytree(os.path.dirname(PATH), ALT, dirs_exist_ok=True)
                note("COPIED install to %s" % ALT)
            kill_terminal()
            ok = attempt("D_copy_default_path")
        except Exception as e:
            note("COPY failed %s" % e)

    if not ok:
        note("SMOKE_FAIL terminal did not attach")
        for d in glob.glob(os.path.join(os.environ.get("APPDATA", ""), "MetaQuotes", "Terminal", "*")):
            note("APPDATA_DIR %s" % d)
        return 1

    ti = mt5.terminal_info()
    if ti:
        note("TERMINAL company=%s name=%s build=%s path=%s" % (ti.company, ti.name, ti.build, ti.path))
        note("TERMINAL data_path=%s connected=%s trade_allowed=%s" % (ti.data_path, ti.connected, ti.trade_allowed))
        note("CONFIG servers.dat present=%s" % bool(glob.glob(os.path.join(ti.data_path, "config", "servers.dat"))))
    mt5.shutdown()

    login = os.environ.get("MT5_LOGIN")
    password = os.environ.get("MT5_PASSWORD")
    server = os.environ.get("MT5_SERVER")
    if not (login and password and server):
        note("STAGE2_SKIPPED no credentials in secrets")
        return 0

    ok = False
    for attempt_no in range(1, 6):
        ok = mt5.initialize(PATH, login=int(login), password=password, server=server, timeout=60000) if PATH else \
            mt5.initialize(login=int(login), password=password, server=server, timeout=60000)
        note("STAGE2_INIT attempt=%d ok=%s last_error=%s" % (attempt_no, ok, mt5.last_error()))
        if ok:
            break
        time.sleep(10)
    if not ok:
        note("STAGE2_FAIL login rejected or server unknown")
        return 1

    ai = None
    for _ in range(45):
        ai = mt5.account_info()
        if ai:
            break
        time.sleep(2)
    if not ai:
        note("STAGE2_FAIL no account_info")
        mt5.shutdown()
        return 1
    note("ACCOUNT login=%s server=%s balance=%.2f equity=%.2f currency=%s leverage=1:%d" % (
        ai.login, ai.server, ai.balance, ai.equity, ai.currency, ai.leverage))
    note("SYMBOL_TOTAL %s" % mt5.symbols_total())
    for s in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "BTCUSD", "UKOIL"):
        si = mt5.symbol_info(s)
        note("SYM %s %s" % (s, "ok digits=%s" % si.digits if si else "missing"))
    t = mt5.symbol_info_tick("EURUSD")
    note("TICK_EURUSD %s" % ("bid=%s ask=%s" % (t.bid, t.ask) if t else "missing"))
    r = mt5.copy_rates_from_pos("EURUSD", mt5.TIMEFRAME_M5, 0, 3)
    note("RATES_M5 rows=%s" % (0 if r is None else len(r)))
    mt5.shutdown()
    note("SMOKE_END %s" % utc())
    return 0


if __name__ == "__main__":
    sys.exit(main())
