"""Cloud session runner for SuperNova80.

One session = one GitHub Actions job (GitHub caps a job at 6 hours). The bot's own
loop runs unchanged. This wrapper only:
  * logs the MT5 terminal in with the demo credentials,
  * restores the bot state and the runtime state from state/ before the first tick,
  * stops the loop cleanly at the deadline and saves everything back,
  * measures the gap since the previous session ended and records it.

Nothing here changes a trading rule.
"""
import datetime
import importlib.util
import json
import os
import sys
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(ROOT, os.environ.get("STATE_DIR", "state"))
BOT_PATH = os.path.join(ROOT, "runner", "SuperNova80.py")
MAX_MIN = float(os.environ.get("SESSION_MAX_MIN", "345"))
LOGIN = int(os.environ["MT5_LOGIN"])
PASSWORD = os.environ["MT5_PASSWORD"]
SERVER = os.environ["MT5_SERVER"]

os.makedirs(STATE_DIR, exist_ok=True)
STATE_MAIN = os.path.join(STATE_DIR, "SuperNova80_state.json")
STATE_BAK = STATE_MAIN + ".bak"
BURST_STATE = os.path.join(STATE_DIR, "SuperNova80_burst.json")
RUNTIME = os.path.join(STATE_DIR, "runtime.json")
LAST_END = os.path.join(STATE_DIR, "last_session_end.txt")
GAPS = os.path.join(STATE_DIR, "gaps.csv")
SESSION_LOG = os.path.join(ROOT, "session_stdout.log")


def utc():
    return datetime.datetime.now(datetime.timezone.utc)


def stamp(dt=None):
    return (dt or utc()).strftime("%Y-%m-%dT%H:%M:%SZ")


def say(msg):
    line = "[%s] SESSION %s" % (stamp(), msg)
    print(line, flush=True)
    try:
        with open(SESSION_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


class SessionEnd(Exception):
    pass


class Clock:
    """Stands in for the bot module's `time` so a deadline can end the loop cleanly."""

    def __init__(self, real, deadline):
        self._real = real
        self._deadline = deadline

    def __getattr__(self, name):
        return getattr(self._real, name)

    def sleep(self, secs):
        self._real.sleep(secs)
        if self._real.time() >= self._deadline:
            raise SessionEnd()


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(tmp, path)
    except Exception as e:
        say("WRITE_JSON replace failed (%s); writing in place" % e)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        try:
            os.remove(tmp)
        except Exception:
            pass


def measure_gap(start):
    if not os.path.exists(LAST_END):
        say("GAP_SECONDS none (first session)")
        return None
    try:
        prev = datetime.datetime.strptime(open(LAST_END).read().strip(), "%Y-%m-%dT%H:%M:%SZ")
        prev = prev.replace(tzinfo=datetime.timezone.utc)
        gap = (start - prev).total_seconds()
        say("GAP_SECONDS %.0f (previous session ended %s)" % (gap, stamp(prev)))
        with open(GAPS, "a", encoding="utf-8") as f:
            f.write("%s,%.0f\n" % (stamp(start), gap))
        return gap
    except Exception as e:
        say("GAP_SECONDS unreadable: %s" % e)
        return None


def login_mt5():
    import MetaTrader5 as mt5
    path = os.environ.get("MT5_PATH") or None
    for attempt in range(1, 9):
        ok = mt5.initialize(path, login=LOGIN, password=PASSWORD, server=SERVER, timeout=30000) if path else \
            mt5.initialize(login=LOGIN, password=PASSWORD, server=SERVER, timeout=30000)
        say("MT5 initialize attempt %d -> %s (last_error %s)" % (attempt, ok, mt5.last_error()))
        if ok:
            for _ in range(30):
                info = mt5.account_info()
                if info is not None:
                    say("MT5 CONNECTED login=%s server=%s balance=%.2f equity=%.2f currency=%s" % (
                        info.login, info.server, info.balance, info.equity, info.currency))
                    return mt5, info
                time.sleep(2)
        time.sleep(15)
    raise SystemExit("MT5 could not log in after 5 attempts")


def main():
    started = utc()
    say("SESSION_START %s max_min=%s" % (stamp(started), MAX_MIN))
    measure_gap(started)

    mt5, info = login_mt5()
    deadline = time.time() + MAX_MIN * 60

    spec = importlib.util.spec_from_file_location("supernova80", BOT_PATH)
    bot = importlib.util.module_from_spec(spec)
    sys.modules["supernova80"] = bot
    spec.loader.exec_module(bot)

    # keep the bot's own files inside the repo's state folder
    bot.STATE_FILE = STATE_MAIN
    bot.STATE_BAK = STATE_BAK
    bot.BURST_STATE_FILE = BURST_STATE
    bot.LOG_FILE = os.path.join(ROOT, "bot_stdout.log")

    runtime = read_json(RUNTIME, {})
    if not runtime:
        runtime = read_json(RUNTIME + ".tmp", {})
        if runtime:
            say("RUNTIME recovered from .tmp")
    ed = runtime.get("equity_day") or {}
    bot.EQUITY_DAY = {"start": ed.get("start"), "tripped": bool(ed.get("tripped"))}
    bot.FAILED_OPEN = set(tuple(x) for x in runtime.get("failed_open", []))
    bot.LAST_ANALYSIS = runtime.get("last_analysis", {})
    say("RUNTIME RESTORED equity_day=%s failed_open=%d last_analysis=%d" % (
        bot.EQUITY_DAY, len(bot.FAILED_OPEN), len(bot.LAST_ANALYSIS)))
    say("STATE FILES present: state=%s bak=%s burst=%s" % (
        os.path.exists(STATE_MAIN), os.path.exists(STATE_BAK), os.path.exists(BURST_STATE)))

    bot.time = Clock(time, deadline)
    exit_reason = "unknown"
    try:
        bot.main()
        exit_reason = "main returned"
    except SessionEnd:
        exit_reason = "deadline reached"
    except SystemExit as e:
        exit_reason = "system exit %s" % e
    except Exception:
        exit_reason = "exception"
        say("BOT EXCEPTION\n%s" % traceback.format_exc())
    finally:
        bot.time = time
        try:
            bot.save_trade_state()
            say("STATE SAVED to %s" % STATE_MAIN)
        except Exception:
            say("STATE SAVE FAILED\n%s" % traceback.format_exc())
        try:
            fa = []
            for item in bot.FAILED_OPEN:
                fa.append(list(item))
            write_json(RUNTIME, {
                "equity_day": bot.EQUITY_DAY,
                "failed_open": fa,
                "last_analysis": {str(k): v for k, v in list(bot.LAST_ANALYSIS.items())[:500]},
                "saved_at": stamp(),
            })
            say("RUNTIME SAVED equity_day=%s" % bot.EQUITY_DAY)
        except Exception:
            say("RUNTIME SAVE FAILED\n%s" % traceback.format_exc())
        try:
            mt5.shutdown()
        except Exception:
            pass
        with open(LAST_END, "w", encoding="utf-8") as f:
            f.write(stamp() + "\n")
        say("SESSION_END %s reason=%s uptime_min=%.1f" % (
            stamp(), exit_reason, (utc() - started).total_seconds() / 60.0))


if __name__ == "__main__":
    main()
