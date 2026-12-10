"""Bridge smoke test.

Stage 1 proves the Exness MT5 terminal starts and stays up on the runner.
Stage 2 logs in and reads the account, symbols and a live tick.
No credentials are printed.
"""
import glob
import os
import subprocess
import sys
import time
import datetime

import MetaTrader5 as mt5

PATH = os.environ.get("MT5_PATH") or None
SUMMARY = os.environ.get("GITHUB_STEP_SUMMARY")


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


def procs():
    try:
        out = subprocess.check_output(["tasklist"], text=True, errors="replace")
        return [l.split()[0] for l in out.splitlines() if "terminal" in l.lower()]
    except Exception as e:
        return ["tasklist failed: %s" % e]


def start_terminal():
    if not PATH:
        return
    try:
        subprocess.Popen([PATH])
        note("LAUNCH spawned %s" % PATH)
    except Exception as e:
        note("LAUNCH failed %s" % e)


def try_init(**kw):
    last = None
    for attempt in range(1, 7):
        ok = mt5.initialize(PATH, timeout=180000, **kw) if PATH else mt5.initialize(timeout=180000, **kw)
        last = mt5.last_error()
        note("INIT attempt=%d ok=%s last_error=%s procs=%s" % (attempt, ok, last, procs()))
        if ok:
            return True
        time.sleep(15)
    return False


def main():
    note("SMOKE_START %s python %s pkg %s path=%s" % (
        utc(), sys.version.split()[0], mt5.__version__, PATH))
    start_terminal()
    time.sleep(20)

    if not try_init():
        note("SMOKE_FAIL terminal did not start")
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

    if not try_init(login=int(login), password=password, server=server):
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
