"""Bridge smoke test: proves the Exness MT5 terminal runs on the runner and,
when credentials are supplied, that the account is reachable and quotes flow.

Stage 1 needs no credentials: it only starts the terminal and reports what build
it is. Stage 2 logs in and reads the account, symbols and a live tick.
"""
import os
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
                f.write(line.replace("\n", " ") + "\n")
        except Exception:
            pass


def main():
    note("SMOKE_START %s python %s pkg %s path=%s" % (
        utc(), sys.version.split()[0], mt5.__version__, PATH))

    # ---- stage 1: terminal only, no credentials ----
    ok = mt5.initialize(PATH) if PATH else mt5.initialize()
    note("STAGE1_INIT %s last_error=%s" % (ok, mt5.last_error()))
    if not ok:
        note("SMOKE_FAIL terminal did not start")
        return 1
    ti = mt5.terminal_info()
    if ti:
        note("TERMINAL company=%s name=%s build=%s path=%s data_path=%s" % (
            ti.company, ti.name, ti.build, ti.path, ti.data_path))
        note("TERMINAL connected=%s trade_allowed=%s" % (ti.connected, ti.trade_allowed))
        for f in ("servers.dat",):
            try:
                import glob
                hits = glob.glob(os.path.join(ti.data_path, "config", f))
                note("CONFIG %s present=%s" % (f, bool(hits)))
            except Exception as e:
                note("CONFIG check error %s" % e)
    mt5.shutdown()

    # ---- stage 2: login ----
    login = os.environ.get("MT5_LOGIN")
    password = os.environ.get("MT5_PASSWORD")
    server = os.environ.get("MT5_SERVER")
    if not (login and password and server):
        note("STAGE2_SKIPPED no credentials in secrets")
        return 0

    ok = mt5.initialize(PATH, login=int(login), password=password,
                        server=server, timeout=180000) if PATH else \
        mt5.initialize(login=int(login), password=password, server=server, timeout=180000)
    note("STAGE2_INIT %s last_error=%s" % (ok, mt5.last_error()))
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
    note("ACCOUNT login=%s server=%s company=%s balance=%.2f equity=%.2f currency=%s leverage=1:%d" % (
        ai.login, ai.server, getattr(ai, "company", "?"), ai.balance, ai.equity,
        ai.currency, ai.leverage))
    note("SYMBOL_TOTAL %s" % mt5.symbols_total())
    for s in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "BTCUSD", "UKOIL"):
        si = mt5.symbol_info(s)
        note("SYM %s %s" % (s, "ok digits=%s" % si.digits if si else "missing"))
    t = mt5.symbol_info_tick("EURUSD")
    if t:
        note("TICK_EURUSD bid=%s ask=%s time=%s" % (t.bid, t.ask, t.time))
    else:
        note("TICK_EURUSD missing last_error=%s" % (mt5.last_error(),))
    r = mt5.copy_rates_from_pos("EURUSD", mt5.TIMEFRAME_M5, 0, 3)
    note("RATES_M5 rows=%s" % (0 if r is None else len(r)))
    mt5.shutdown()
    note("SMOKE_END %s" % utc())
    return 0


if __name__ == "__main__":
    sys.exit(main())
