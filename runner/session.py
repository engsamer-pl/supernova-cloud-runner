"""Cloud session runner for the newest SuperNova*.py in the private repo.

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
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sys
import time
import re
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(ROOT, os.environ.get("STATE_DIR", "state"))
def _find_bot():
    d = os.path.join(ROOT, "runner")
    cands = []
    for n in os.listdir(d):
        m = re.match(r"SuperNova(\d+)\.py$", n)
        if m:
            cands.append((int(m.group(1)), os.path.join(d, n)))
    if not cands:
        return os.path.join(d, "SuperNova82.py")
    return sorted(cands)[-1][1]

BOT_PATH = _find_bot()
MAX_MIN = float(os.environ.get("SESSION_MAX_MIN", "345"))
LOGIN = int(os.environ["MT5_LOGIN"])
PASSWORD = os.environ["MT5_PASSWORD"]
SERVER = os.environ["MT5_SERVER"]

os.makedirs(STATE_DIR, exist_ok=True)
_BOTVER = (re.search(r"SuperNova(\d+)", os.path.basename(BOT_PATH)) or [None, "82"])[1]
STATE_MAIN = os.path.join(STATE_DIR, "SuperNova%s_state.json" % _BOTVER)
STATE_BAK = STATE_MAIN + ".bak"
BURST_STATE = os.path.join(STATE_DIR, "SuperNova%s_burst.json" % _BOTVER)
RUNTIME = os.path.join(STATE_DIR, "runtime.json")
LAST_END = os.path.join(STATE_DIR, "last_session_end.txt")
GAPS = os.path.join(STATE_DIR, "gaps.csv")
SESSION_LOG = os.path.join(ROOT, "session_stdout.log")
STATUS = os.path.join(STATE_DIR, "status.json")
CONTROL = os.path.join(STATE_DIR, "control.json")
DASH_PUSH = os.environ.get("DASH_PUSH", "").strip()
DASH_PARTS = DASH_PUSH.split()
DASH_URL = DASH_PARTS[0].rstrip("/") if DASH_PARTS else ""
DASH_KEY = DASH_PARTS[1] if len(DASH_PARTS) > 1 else ""
_DASH = {"push_at": 0.0, "ctl_at": 0.0, "ctl": ""}
LOCK = os.path.join(STATE_DIR, "session.lock.json")
APPROVAL = os.path.join(STATE_DIR, "approval.json")
SESSION_ID = os.environ.get("GITHUB_RUN_ID") or str(int(time.time()))
APPROVAL_REQUIRED = os.environ.get("APPROVAL_REQUIRED", "true").lower() != "false"
READ_ONLY = os.environ.get("READ_ONLY", "true").lower() != "false"
MAGIC = 2886
_BOT = {"name": None, "md5": None, "bytes": None}
_KEY = []
_GAP = None
_PAIRS_CACHE = [None]
_GATE = {"bot": None}
_LEV = {"leverage": None, "source": None, "at": None, "last_good_at": None, "fails": 0}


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


def status_snapshot(mt5, extra=None):
    snap = {
        "session_id": SESSION_ID,
        "updated_at": stamp(),
        "state": "running",
        "read_only": READ_ONLY,
        "equity_day": getattr(sys.modules.get("supernova_bot"), "EQUITY_DAY", None),
        "bot": dict(_BOT),
        "leverage_check": dict(_LEV),
        "pairs_state": _PAIRS_CACHE[0],
    }
    try:
        ai = mt5.account_info()
        if ai:
            masked = ("*" * max(0, len(str(ai.login)) - 3)) + str(ai.login)[-3:]
            snap["account"] = {"login": str(ai.login), "login_masked": masked, "server": ai.server, "currency": ai.currency,
                               "balance": round(ai.balance, 2), "equity": round(ai.equity, 2),
                               "margin_free": round(ai.margin_free, 2), "leverage": ai.leverage}
        pos = mt5.positions_get() or []
        snap["open_positions"] = [
            {"ticket": p.ticket, "symbol": p.symbol, "type": "buy" if p.type == 0 else "sell",
             "volume": p.volume, "price_open": p.price_open, "price_current": p.price_current,
             "sl": p.sl, "tp": p.tp,
             "profit": round(p.profit, 2), "magic": p.magic} for p in pos]
        snap["open_count"] = len(pos)
        try:
            import datetime as _dt
            _now = _dt.datetime.now(_dt.timezone.utc)
            _start = _now.replace(hour=0, minute=0, second=0, microsecond=0)
            _deals = mt5.history_deals_get(_start, _now) or []
            _closed = [d for d in _deals if getattr(d, "entry", None) == 1]
            _pnl = [round(float(d.profit) + float(getattr(d, "commission", 0.0)) + float(getattr(d, "swap", 0.0)), 2) for d in _closed]
            snap["deals_today"] = {
                "count": len(_closed),
                "profit": round(sum(_pnl), 2) if _pnl else 0.0,
                "best": max(_pnl) if _pnl else None,
                "worst": min(_pnl) if _pnl else None,
                "since_utc": _start.isoformat(),
            }
        except Exception as e:
            snap["deals_today_error"] = str(e)
    except Exception as e:
        snap["account_error"] = str(e)
    try:
        lines = []
        if os.path.exists(SESSION_LOG):
            with open(SESSION_LOG, "r", encoding="utf-8", errors="replace") as f:
                lines = [l.rstrip() for l in f.readlines()[-40:]]
        snap["log_tail"] = [l[:300] for l in lines]
    except Exception:
        pass
    if extra:
        snap.update(extra)
    return snap


def dash_call(path, method="GET", payload=None):
    """Talk to the dashboard app. Never raises: returns None when it is unreachable."""
    if not DASH_URL:
        return None
    import urllib.request
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(DASH_URL + path, data=body, method=method,
                                 headers={"Content-Type": "application/json", "x-key": DASH_KEY})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def write_status(mt5, extra=None, force_push=False):
    snap = None
    try:
        snap = status_snapshot(mt5, extra)
        write_json(STATUS, snap)
    except Exception as e:
        say("STATUS WRITE FAILED %s" % e)
    if snap is None or not DASH_URL:
        return
    now = time.time()
    if not force_push and now - _DASH["push_at"] < 60:
        return
    _DASH["push_at"] = now
    try:
        dash_call("/ingest", "POST", snap)
    except Exception as e:
        say("DASH PUSH FAILED %s" % e)


def check_control():
    now = time.time()
    if DASH_URL and now - _DASH["ctl_at"] >= 20:
        _DASH["ctl_at"] = now
        try:
            c = dash_call("/control") or {}
            if c.get("updated_at"):
                d = str(c.get("desired", "")).lower()
                if d in ("run", "stop"):
                    if d != _DASH["ctl"]:
                        say("DASH CONTROL %s at %s" % (d, c.get("updated_at")))
                    _DASH["ctl"] = d
        except Exception as e:
            say("DASH CONTROL unreachable %s" % e)
    if _DASH["ctl"]:
        return _DASH["ctl"]
    c = read_json(CONTROL, {})
    return str(c.get("desired", "")).lower()


def acquire_lock():
    lock = read_json(LOCK, {})
    if lock:
        age = None
        try:
            prev = datetime.datetime.strptime(lock.get("heartbeat_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
            age = (utc() - prev).total_seconds()
        except Exception:
            pass
        if age is not None and age < 300 and lock.get("session_id") != SESSION_ID:
            say("LOCK BUSY by session %s (heartbeat %ds ago)" % (lock.get("session_id"), age))
            return False
    write_json(LOCK, {"session_id": SESSION_ID, "started_at": stamp(), "heartbeat_at": stamp()})
    return True


def heartbeat():
    try:
        write_json(LOCK, {"session_id": SESSION_ID, "started_at": stamp(), "heartbeat_at": stamp()})
    except Exception:
        pass


def foreign_activity(mt5):
    """True when the account shows positions this bot does not own."""
    try:
        pos = mt5.positions_get() or []
    except Exception:
        return False, []
    foreign = [p for p in pos if p.magic != MAGIC]
    return (len(foreign) > 0), [{"ticket": p.ticket, "symbol": p.symbol, "magic": p.magic} for p in foreign]


def refresh_leverage(mt5):
    """Read the live account leverage every cycle. On failure keep the last good value and say so."""
    try:
        ai = mt5.account_info()
        _err = "account_info returned None"
    except Exception as e:
        ai, _err = None, "account_info raised %s" % e
    if ai is not None:
        try:
            lev = int(getattr(ai, "leverage", 0) or 0)
        except Exception:
            lev = 0
        if lev > 0:
            _LEV.update({"leverage": lev, "source": "live", "at": stamp(), "last_good_at": stamp(),
                         "fails": 0,
                         "margin_used": round(float(getattr(ai, "margin", 0) or 0), 2),
                         "margin_free": round(float(getattr(ai, "margin_free", 0) or 0), 2),
                         "equity": round(float(getattr(ai, "equity", 0) or 0), 2)})
            return lev, "live"
        _err = "leverage unreadable"
    _LEV["fails"] = int(_LEV.get("fails") or 0) + 1
    _LEV["source"] = "fallback"
    _LEV["at"] = stamp()
    if _LEV["fails"] == 1 or _LEV["fails"] % 20 == 0:
        say("LEVERAGE SOURCE fallback reason=%s fails=%d using=%s last_good=%s" % (
            _err, _LEV["fails"], _LEV.get("leverage"), _LEV.get("last_good_at")))
    return _LEV.get("leverage"), "fallback"


def _pair_of_symbol(sym):
    """Map a broker symbol (EURUSDm) back to the bot's pair name (EURUSD)."""
    try:
        _bot = _GATE.get("bot")
        pairs = [str(x).upper() for x in (getattr(_bot, "PAIRS", None) or [])] if _bot is not None else []
    except Exception:
        pairs = []
    s = str(sym or "").upper()
    for p in pairs:
        if s == p or s.startswith(p):
            return p
    return s[:-1] if s.endswith("M") else s


def live_platform_leverage(mt5, sym, order_type, vol, price):
    """What Exness's own server says this order needs, right now.

    order_calc_margin is answered by the broker's trade server for this exact
    symbol, volume and price, so the leverage derived from it is the platform's
    live figure, not the account setting and not a table.
    Returns (leverage, margin, error).
    """
    try:
        info = mt5.symbol_info(sym)
        if info is None:
            return None, None, "no symbol_info"
        if not price:
            t = mt5.symbol_info_tick(sym)
            price = (t.ask if t and t.ask else (t.bid if t else None))
        if not price or float(price) <= 0:
            return None, None, "no price"
        margin = mt5.order_calc_margin(order_type, sym, float(vol), float(price))
        if margin is None or float(margin) <= 0:
            return None, None, "order_calc_margin failed err=%s" % (mt5.last_error(),)
        contract = float(getattr(info, "trade_contract_size", 0) or 0)
        up = str(sym).upper()
        if up.startswith("USD"):
            notional = contract * float(vol)
        else:
            notional = contract * float(vol) * float(price)
        if notional <= 0:
            return None, float(margin), "notional unreadable"
        return float(notional) / float(margin), float(margin), ""
    except Exception as e:
        return None, None, "exception %s" % e


def _bot_leverage_required(pair):
    try:
        _bot = _GATE.get("bot")
        fn = getattr(_bot, "leverage_required", None)
        if callable(fn):
            return float(fn(pair))
    except Exception:
        pass
    return 480.0


def _bot_table_leverage(pair):
    try:
        _bot = _GATE.get("bot")
        fn = getattr(_bot, "get_exness_leverage_cap", None)
        if callable(fn):
            v = float(fn(pair))
            if v > 0:
                return v
    except Exception:
        pass
    return None


def preopen_leverage_check(mt5, request):
    """Gate every opening order on the platform's live leverage. True = go, False = block."""
    sym = request.get("symbol")
    try:
        vol = float(request.get("volume") or 0)
    except Exception:
        vol = 0.0
    pair = _pair_of_symbol(sym)
    required = _bot_leverage_required(pair)
    live, margin, err = live_platform_leverage(mt5, sym, request.get("type"), vol, request.get("price"))
    acct_lev, acct_src = refresh_leverage(mt5)
    try:
        acct_lev = float(acct_lev) if acct_lev else None
    except Exception:
        acct_lev = None
    if live is not None:
        src = "server-only"
        used = min([x for x in (live, acct_lev) if x]) if acct_lev else live
    else:
        src = "fallback"
        table = _bot_table_leverage(pair)
        cands = [x for x in (acct_lev, table) if x]
        used = min(cands) if cands else None
        say("LEVERAGE SOURCE fallback pair=%s reason=%s using=%s last_good=%s" % (
            pair, err, used, _LEV.get("last_good_at")))
    status = "OK" if (used is not None and used >= required) else "BLOCK"
    _LEV.update({"exness": round(live, 1) if live is not None else None,
                 "mt5": round(acct_lev, 1) if acct_lev else None,
                 "used": round(used, 1) if used is not None else None,
                 "required": round(required, 1), "status": status, "pair": pair,
                 "order_margin": round(margin, 2) if margin is not None else None,
                 "gate_at": stamp()})
    say("PRE-OPEN LEVERAGE %s %s lot=%s server=%s mt5=%s used=%s required=%s src=%s ts=%s" % (
        status, pair, vol,
        ("%.1f" % live) if live is not None else "None",
        ("%.1f" % acct_lev) if acct_lev else "None",
        ("%.1f" % used) if used is not None else "None",
        "%.0f" % required, src, _LEV["gate_at"]))
    if status != "OK":
        say("PRE-OPEN BLOCK %s lot=%s live=%s used=%s required=%.0f - NO order_send" % (
            pair, vol, ("%.1f" % live) if live is not None else "None",
            ("%.1f" % used) if used is not None else "None", required))
        return False
    return True


def write_session_approval():
    """Write the per-session approval the trade gate wants before the first order.

    Live mode only: the approval covers exactly this session id, so the next
    session has to write its own. Read-only never writes it.
    """
    if READ_ONLY:
        return
    try:
        os.makedirs(os.path.dirname(APPROVAL) or ".", exist_ok=True)
        with open(APPROVAL, "w", encoding="utf-8") as f:
            json.dump({"session_id": SESSION_ID, "allow_first_trade": True,
                       "written_at": stamp(utc()), "by": "runner"}, f)
        say("TRADE_APPROVAL WRITTEN session=%s allow_first_trade=true" % SESSION_ID)
    except Exception as e:
        say("TRADE_APPROVAL WRITE FAILED %s" % e)


def install_trade_gate(mt5):
    """Every order passes through here: approval for the first trade, then the live leverage gate."""
    real_send = mt5.order_send
    state = {"approved": not APPROVAL_REQUIRED}

    def gate(request):
        if request.get("position"):
            return real_send(request)
        if READ_ONLY:
            say("READ_ONLY BLOCK %s vol=%s - the app is in read-only mode, no order_send" % (
                request.get("symbol"), request.get("volume")))
            return None
        if not state["approved"]:
            ap = read_json(APPROVAL, {})
            if ap.get("session_id") == SESSION_ID and ap.get("allow_first_trade") is True:
                state["approved"] = True
                say("TRADE_APPROVED first trade allowed for session %s" % SESSION_ID)
            else:
                say("TRADE_BLOCKED first trade of session %s has no approval; request=%s" % (
                    SESSION_ID, {k: request.get(k) for k in ("symbol", "type", "volume")}))
                return None
        if not preopen_leverage_check(mt5, request):
            return None
        res = real_send(request)
        try:
            say("TRADE_SENT %s retcode=%s" % (request.get("symbol"), getattr(res, "retcode", "?")))
        except Exception:
            pass
        return res

    mt5.order_send = gate
    return state


def close_everything(reason):
    """The dashboard stop button closes open trades before the loop ends."""
    try:
        _bot = _GATE.get("bot")
        if _bot is None:
            return
        say("STOP CLOSE_ALL %s" % reason)
        _bot.close_all(reason=reason)
        try:
            left = len(mt5_positions_left())
        except Exception:
            left = -1
        say("STOP CLOSE_ALL done left=%s" % left)
    except Exception as e:
        say("STOP CLOSE_ALL FAILED %s" % e)


def mt5_positions_left():
    import MetaTrader5 as _m
    return _m.positions_get() or []


class SessionEnd(Exception):
    pass


class Clock:
    """Stands in for the bot module's `time` so a deadline can end the loop cleanly."""

    def __init__(self, real, deadline, mt5=None, started_at=None):
        self._real = real
        self._deadline = deadline
        self._mt5 = mt5
        self._started_at = started_at
        self._last_beat = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def sleep(self, secs):
        self._real.sleep(secs)
        now = self._real.time()
        if now - getattr(self, "_last_ctl", 0) >= 30:
            self._last_ctl = now
            if check_control() == "stop":
                close_everything("dashboard stop")
                raise SessionEnd()
        if now - getattr(self, "_last_pairs", 0) >= 60:
            self._last_pairs = now
            try:
                _b = _GATE.get("bot")
                if _b is not None:
                    _PAIRS_CACHE[0] = pairs_state(_b)
            except Exception:
                pass
        if _KEY and now - getattr(self, "_last_key", 0) >= 300:
            self._last_key = now
            for _l in _KEY:
                say("SESSION_KEY " + _l)
        if now - getattr(self, "_last_beat", 0) >= 15:
            self._last_beat = now
            try:
                heartbeat()
                if self._mt5 is not None:
                    refresh_leverage(self._mt5)
                write_status(self._mt5, {"session_started_at": self._started_at})
            except Exception:
                pass
        if now >= self._deadline:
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


def launch_terminal_with_algo(path):
    """Start the terminal with Algo Trading enabled, so order_send is not refused."""
    if not path or os.name != "nt":
        return None
    import subprocess
    tmp = os.environ.get("RUNNER_TEMP") or os.environ.get("TEMP") or "/tmp"
    ini = os.path.join(tmp, "sn_start.ini")
    try:
        with open(ini, "w", encoding="utf-8") as f:
            f.write("[Common]\nLogin=%d\nPassword=%s\nServer=%s\n[Experts]\nEnabled=1\nAllowLiveTrading=1\nAllowDllImport=1\n"
                    % (LOGIN, PASSWORD, SERVER))
        exe = path if path.lower().endswith("terminal64.exe") else os.path.join(path, "terminal64.exe")
        if READ_ONLY:
            # read-only never sends an order, so skip the portable trading config: the plain
            # launch is the one that reliably attaches (same method the account probe uses)
            subprocess.Popen([exe], close_fds=True)
            say("TERMINAL LAUNCHED plain (read-only, no trading config)")
        else:
            subprocess.Popen([exe, "/portable", "/config:" + ini], close_fds=True)
            say("TERMINAL LAUNCHED with algo trading config")
        time.sleep(25)
    except Exception as e:
        say("TERMINAL LAUNCH FAILED %s" % e)
    finally:
        try:
            os.remove(ini)
        except Exception:
            pass
    return ini


def apply_symbol_suffix(mt5, bot):
    """Exness accounts name symbols EURUSDm / XAUUSDm. Map the bot pairs to the real names."""
    try:
        names = [x.name for x in (mt5.symbols_get() or [])]
    except Exception as e:
        say("SYMBOL MAP skipped (%s)" % e)
        return
    if not names:
        say("SYMBOL MAP skipped (no symbols)")
        return
    mapping = {}
    for pair in list(getattr(bot, "PAIRS", [])):
        if pair in names:
            mapping[pair] = pair
            continue
        hits = [n for n in names if n.upper().startswith(pair.upper()) and len(n) - len(pair) <= 2]
        if hits:
            mapping[pair] = sorted(hits, key=len)[0]
    changed = {k: v for k, v in mapping.items() if k != v}
    say("SYMBOL MAP %d/%d pairs resolved, %d need a suffix" % (len(mapping), len(getattr(bot, "PAIRS", [])), len(changed)))
    if changed:
        say("SYMBOL SUFFIX SAMPLE %s" % list(changed.items())[:5])
    missing = [p for p in getattr(bot, "PAIRS", []) if p not in mapping]
    if missing:
        say("SYMBOL MISSING %s" % missing)
    # remember broker symbol -> bot-table name before PAIRS is rewritten, so the
    # pairs card can still find the window table by base name
    global _BASE_OF
    _BASE_OF = {v: k for k, v in mapping.items() if k != v}
    if os.environ.get("SYMBOL_SUFFIX_MAP", "true").lower() == "true" and changed:
        bot.PAIRS = [mapping.get(p, p) for p in bot.PAIRS]
        if hasattr(bot, "BURST_PAIRS"):
            try:
                bot.BURST_PAIRS = [mapping.get(p, p) for p in bot.BURST_PAIRS]
            except Exception:
                pass
        say("SYMBOL MAP applied to bot.PAIRS")


def step_summary(lines):
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if not p:
        return
    try:
        with open(p, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


def wait_quotes(mt5, bot, timeout=120):
    """Select every pair and wait for live quotes, so the bot's leverage gate sees real prices."""
    names = sorted(set([x for x in getattr(bot, "PAIRS", [])] +
                       [x for x in getattr(bot, "BURST_PAIRS", [])]))
    for n in names:
        try:
            mt5.symbol_select(n, True)
        except Exception:
            pass
    t0 = time.time()
    ready = []
    while time.time() - t0 < timeout:
        ready = []
        for n in names:
            try:
                t = mt5.symbol_info_tick(n)
                if t and (t.ask or t.bid):
                    ready.append(n)
            except Exception:
                pass
        if len(ready) == len(names):
            break
        time.sleep(3)
    say("QUOTES READY %d/%d after %.0fs" % (len(ready), len(names), time.time() - t0))
    missing = [n for n in names if n not in ready]
    if missing:
        say("QUOTES MISSING %s" % missing[:8])
    return len(ready), len(names)


# suffix -> base pair, filled by apply_symbol_suffix. The broker names symbols
# EURUSDc / EURUSDm / XAUUSDc; the bot's tables are keyed by the base name.
_BASE_OF = {}


def _base_pair(bot, pair):
    """The bot-table name for a broker symbol, whatever suffix this account uses."""
    table = getattr(bot, "FOREX_SESSIONS_UTC", {}) or {}
    if pair in table:
        return pair
    if pair in _BASE_OF and _BASE_OF[pair] in table:
        return _BASE_OF[pair]
    # generic: strip trailing letters until a table key matches (works for m, c, .pro, -5 ...)
    p = str(pair)
    while len(p) > 3 and p not in table and p[-1].isalpha():
        p = p[:-1]
        if p in table:
            return p
    return None


def _pair_window(bot, pair, day_utc):
    """One pair's window for that UTC day, taken from the bot's own table and DST rule."""
    base = _base_pair(bot, pair)
    if not base:
        return None
    sess = (getattr(bot, "FOREX_SESSIONS_UTC", {}) or {}).get(base)
    if not sess:
        return None
    noon = day_utc.replace(hour=12, minute=0, second=0, microsecond=0)
    try:
        summer = bool(bot.session_is_summer(base, noon))
    except Exception:
        summer = False
    o, c = (sess[2], sess[3]) if summer else (sess[0], sess[1])
    cut = int(getattr(bot, "FOREX_SESSION_CUTOFF_MIN", 0) or 0)
    return int(o), int(c), cut, summer


def pairs_state(bot, now=None):
    """Per-pair active state and next open/close, read from the bot itself (never re-declared here)."""
    now = now or utc()
    rows = []
    try:
        pairs = list(getattr(bot, "PAIRS", []))
    except Exception:
        pairs = []
    base = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for pair in pairs:
        row = {"pair": pair, "state": "closed", "reason": "", "window": None,
               "next_open": None, "next_close": None, "zone": None}
        try:
            w = _pair_window(bot, pair, now)
            if not w:
                # never render a failed lookup as a confident "closed"
                row["state"] = "unknown"
                row["reason"] = "no window in the bot table"
                rows.append(row)
                continue
            o, c, cut, summer = w
            close_min = c - cut
            row["zone"] = "summer" if summer else "winter"
            row["window"] = {"open": "%02d:%02d" % (o // 60, o % 60),
                             "close": "%02d:%02d" % ((close_min % 1440) // 60, close_min % 60),
                             "close_raw": "%02d:%02d" % (c // 60, c % 60),
                             "over_midnight": bool(close_min < o or close_min >= 1440),
                             "cutoff_min": cut}
            for d in range(0, 8):
                day = base + datetime.timedelta(days=d)
                wd = _pair_window(bot, pair, day)
                if not wd:
                    break
                o2, c2, cut2, _s2 = wd
                open_dt = day + datetime.timedelta(minutes=o2)
                close_dt = day + datetime.timedelta(minutes=c2 - cut2)
                if row["state"] != "active" and open_dt <= now < close_dt:
                    row["state"] = "active"
                if open_dt > now and row["next_open"] is None:
                    row["next_open"] = stamp(open_dt)
                if close_dt > now and row["next_close"] is None:
                    row["next_close"] = stamp(close_dt)
            if row["state"] == "active":
                try:
                    why = bot.pair_day_block_reason(pair)
                except Exception:
                    why = None
                if why:
                    row["state"] = "closed"
                    row["reason"] = str(why)
                else:
                    try:
                        hmp, hmp_note = bot.is_high_margin_period()
                    except Exception:
                        hmp, hmp_note = False, ""
                    if hmp:
                        row["reason"] = str(hmp_note)
        except Exception as e:
            row["reason"] = "read failed: %s" % e
        rows.append(row)
    return rows


def res_line():
    """Real memory/CPU of this python process, from the OS."""
    try:
        import psutil
        p = psutil.Process()
        mi = p.memory_info()
        peak = getattr(mi, "peak_wset", None) or getattr(mi, "rss", 0)
        cpu = p.cpu_times()
        return "RES mem_mb=%.1f peak_mb=%.1f cpu_s=%.1f" % (
            mi.rss / 1048576.0, float(peak) / 1048576.0, float(cpu.user + cpu.system))
    except Exception as e:
        return "RES unreadable (%s)" % e


def _cairo_src(bot):
    """Which Cairo offset path the bot itself will use on this host."""
    try:
        return str(bot.cairo_dst_source())
    except Exception as e:
        return "unreadable (%s)" % e


def login_mt5():
    import MetaTrader5 as mt5
    path = os.environ.get("MT5_PATH") or None
    if not READ_ONLY:
        launch_terminal_with_algo(path)
        time.sleep(20)
    else:
        say("TERMINAL LAUNCH deferred to MetaTrader5.initialize (read-only probe path)")
    for attempt in range(1, 5):
        ok = mt5.initialize(path, login=LOGIN, password=PASSWORD, server=SERVER, timeout=180000) if path else \
            mt5.initialize(login=LOGIN, password=PASSWORD, server=SERVER, timeout=180000)
        say("MT5 initialize attempt %d -> %s (last_error %s)" % (attempt, ok, mt5.last_error()))
        if ok:
            for _ in range(30):
                info = mt5.account_info()
                if info is not None:
                    say("MT5 CONNECTED login=%s server=%s balance=%.2f equity=%.2f currency=%s" % (
                        info.login, info.server, info.balance, info.equity, info.currency))
                    try:
                        ti = mt5.terminal_info()
                        say("MT5 ALGO_TRADING trade_allowed=%s connected=%s" % (ti.trade_allowed, ti.connected))
                    except Exception as e:
                        say("MT5 terminal_info failed %s" % e)
                    return mt5, info
                time.sleep(2)
        time.sleep(20)
    raise SystemExit("MT5 could not log in after 4 attempts")


def main():
    started = utc()
    say("SESSION_START %s max_min=%s" % (stamp(started), MAX_MIN))

    if not acquire_lock():
        write_status(None, {"state": "blocked", "reason": "another session holds the lock"})
        say("SESSION_REFUSED another session holds the lock")
        return

    global _GAP
    _GAP = measure_gap(started)

    try:
        mt5, info = login_mt5()
    except SystemExit as e:
        say("SESSION FAILED to connect: %s" % e)
        try:
            write_status(None, {"state": "blocked", "reason": "MT5 could not log in", "failed_at": stamp(utc())})
        except Exception as ee:
            say("FAILED STATUS PUSH failed %s" % ee)
        try:
            import alert as _alert
            _txt = _alert.alert_text(
                _BOT.get("name") or "SuperNova", _BOT.get("md5") or "-",
                os.environ.get("ACCOUNT_LABEL") or os.environ.get("SUPERNOVA_ACCOUNT") or "unknown",
                4, stamp(utc()))
            _st = _alert.alert_once_per_cairo_day(
                _txt, os.environ.get("NTFY_TOPIC", ""),
                os.path.join(STATE_DIR, "alert_last_day.txt"),
                dry=os.environ.get("ALERT_DRY_RUN") == "1")
            say("CONNECT ALERT %s" % _st)
        except Exception as ae:
            say("CONNECT ALERT failed %s" % ae)
        raise
    deadline = time.time() + MAX_MIN * 60

    foreign, foreign_list = foreign_activity(mt5)
    if foreign:
        say("FOREIGN_ACTIVITY positions not opened by this bot: %s" % foreign_list)
        write_status(mt5, {"state": "blocked", "reason": "another copy is trading on this account",
                           "foreign": foreign_list})
        try:
            mt5.shutdown()
        except Exception:
            pass
        return

    write_session_approval()
    install_trade_gate(mt5)
    say("MODE read_only=%s approval_required=%s - every order_send goes through the gate" % (READ_ONLY, APPROVAL_REQUIRED))
    say("TRADE_GATE installed approval_required=%s" % APPROVAL_REQUIRED)
    write_status(mt5, {"state": "starting", "session_started_at": stamp(started)})

    try:
        import hashlib
        _raw = open(BOT_PATH, "rb").read()
        _BOT["md5"] = hashlib.md5(_raw).hexdigest()
        _BOT["bytes"] = len(_raw)
        say("BOT_MD5 %s bytes=%d path=%s" % (_BOT["md5"], _BOT["bytes"], BOT_PATH))
    except Exception as e:
        say("BOT_MD5 FAILED %s" % e)

    spec = importlib.util.spec_from_file_location("supernova_bot", BOT_PATH)
    bot = importlib.util.module_from_spec(spec)
    sys.modules["supernova_bot"] = bot
    spec.loader.exec_module(bot)

    # keep the bot's own files inside the repo's state folder
    def _newest_other(kind):
        best = None
        for n in os.listdir(STATE_DIR):
            m = re.match(r"SuperNova(\d+)_%s\.json$" % kind, n)
            if m and m.group(1) != _BOTVER:
                best = (int(m.group(1)), os.path.join(STATE_DIR, n))
        return best[1] if best else None

    if not os.path.exists(STATE_MAIN):
        _legacy = _newest_other("state")
        if _legacy:
            try:
                import shutil
                shutil.copyfile(_legacy, STATE_MAIN)
                say("STATE MIGRATED from %s (%d bytes)" % (os.path.basename(_legacy), os.path.getsize(STATE_MAIN)))
            except Exception as e:
                say("STATE MIGRATION FAILED %s" % e)
    if not os.path.exists(BURST_STATE):
        _legacyb = _newest_other("burst")
        if _legacyb:
            try:
                import shutil
                shutil.copyfile(_legacyb, BURST_STATE)
                say("BURST STATE MIGRATED from %s" % os.path.basename(_legacyb))
            except Exception as e:
                say("BURST STATE MIGRATION FAILED %s" % e)

    bot.STATE_FILE = STATE_MAIN
    bot.STATE_BAK = STATE_BAK
    bot.BURST_STATE_FILE = BURST_STATE
    bot.LOG_FILE = os.path.join(STATE_DIR, "SuperNova%s_log.txt" % _BOTVER)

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

    apply_symbol_suffix(mt5, bot)
    _t_q = time.time()
    _qr, _qn = wait_quotes(mt5, bot)
    _q_s = time.time() - _t_q

    _GATE["bot"] = bot
    _BOT["name"] = getattr(bot, "BOT_NAME", None)
    say("BOT_LOADED name=%s md5=%s" % (_BOT["name"], _BOT["md5"]))
    key = [
        "BOT_NAME %s" % _BOT["name"],
        "BOT_MD5 %s" % _BOT["md5"],
        "QUOTES_READY %d/%d after %.0fs" % (_qr, _qn, _q_s),
        "CAIRO_DST %s" % _cairo_src(bot),
        res_line(),
        "SETUP_SECONDS %.0f" % (time.time() - started.timestamp()),
        "MODE read_only=%s approval_required=%s" % (READ_ONLY, os.environ.get("APPROVAL_REQUIRED", "true")),
        "ACCOUNT login=%s server=%s currency=%s balance=%.2f equity=%.2f leverage=%s" % (
            info.login, info.server, info.currency, info.balance, info.equity, info.leverage),
        "SESSION_START %s max_min=%s gap_seconds=%s" % (stamp(started), MAX_MIN, _GAP),
    ]
    try:
        _PAIRS_CACHE[0] = pairs_state(bot)
        _ps = _PAIRS_CACHE[0]
        say("PAIRS STATE rows=%d active=%d unknown=%s" % (
            len(_ps), sum(1 for r in _ps if r.get("state") == "active"),
            [r["pair"] for r in _ps if r.get("state") == "unknown"]))
    except Exception as e:
        say("PAIRS STATE failed %s" % e)
    _KEY[:] = key
    for line in key:
        say("SESSION_KEY " + line)
    step_summary(["### SESSION_KEY"] + ["- `%s`" % x for x in key])
    write_status(mt5, {"session_started_at": stamp(started)}, force_push=True)

    bot.time = Clock(time, deadline, mt5, stamp(started))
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
        write_status(None, {"state": "stopped", "exit_reason": exit_reason}, force_push=True)
        try:
            write_json(LOCK, {})
        except Exception:
            pass


if __name__ == "__main__":
    main()
