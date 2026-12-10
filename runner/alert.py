"""Connection-failure alert: one ntfy message, only after every retry failed."""
import json, os, urllib.request


def cairo_day(now=None):
    import datetime
    try:
        from zoneinfo import ZoneInfo
        now = now or datetime.datetime.now(datetime.timezone.utc)
        return now.astimezone(ZoneInfo("Africa/Cairo")).strftime("%Y-%m-%d")
    except Exception:
        now = now or datetime.datetime.now(datetime.timezone.utc)
        return (now + datetime.timedelta(hours=2)).strftime("%Y-%m-%d")


def alert_text(bot_name, bot_md5, account_label, attempts, stamp_utc):
    return "\n".join([
        "تعذر اتصال الجلسة بالمنصة",
        "البوت: %s · %s" % (bot_name, str(bot_md5)[:10]),
        "الحساب: %s" % account_label,
        "المحاولات: %d كلها فشلت" % attempts,
        "الوقت: %s UTC" % stamp_utc,
        "الجلسة اللي بعدها هتبدأ تلقائياً — مفيش تدخل مطلوب.",
    ])


def send_alert(text, topic, title="فشل اتصال الجلسة", dry=False, timeout=20):
    """POST to the ntfy topic. dry=True logs the body and skips the network call."""
    if dry:
        print("ALERT DRY_RUN body:\n" + text, flush=True)
        return "dry"
    if not topic:
        print("ALERT skipped: no NTFY_TOPIC", flush=True)
        return "no-topic"
    req = urllib.request.Request(
        "https://ntfy.sh/" + topic.strip(), data=text.encode("utf-8"),
        headers={"Title": title, "Priority": "high", "Tags": "warning"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        print("ALERT sent status=%s" % r.status, flush=True)
        return str(r.status)


def alert_once_per_cairo_day(text, topic, marker_path, dry=False):
    """At most one alert per Cairo day, so a streak of failed sessions cannot spam."""
    day = cairo_day()
    try:
        last = open(marker_path, encoding="utf-8").read().strip()
    except Exception:
        last = ""
    if last == day and not dry:
        print("ALERT skipped: already sent for %s" % day, flush=True)
        return "skipped"
    status = send_alert(text, topic, dry=dry)
    if status not in ("skipped", "no-topic"):
        try:
            os.makedirs(os.path.dirname(marker_path) or ".", exist_ok=True)
            with open(marker_path, "w", encoding="utf-8") as f:
                f.write(day + "\n")
        except Exception as e:
            print("ALERT marker write failed %s" % e, flush=True)
    return status
