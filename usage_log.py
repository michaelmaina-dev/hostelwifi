"""Read-only usage logger.
  python3 usage_log.py snap                     -> saves customer bytes + the router's WAN bytes (run by cron)
  python3 usage_log.py report                   -> everything logged so far
  python3 usage_log.py report 24                -> only the last 24 hours
  python3 usage_log.py report since 2026-12-15T03:15   -> since that Kenya time
It only READS from the router and never changes billing, quotas or profiles."""
import csv, os, re, sqlite3, sys
from collections import defaultdict
from datetime import datetime, timezone, timedelta

CSV = "usage_snapshots.csv"
WAN_CSV = "wan_snapshots.csv"
WAN_IFACE = "ether1"                # the router port that goes to the Zowee
FMT = "%Y-%m-%dT%H:%M:%S"
MAX_BYTES_PER_SEC = 1.1e6          # ~8.8 Mbps, above any package speed; protects against glitches
KE = timedelta(hours=3)
GB = 1e9


def snap():
    from app.services.mikrotik import MikroTikService
    router = MikroTikService()
    wan = []
    try:
        users = router.api.get_resource("/ip/hotspot/user").get()
        active = router.api.get_resource("/ip/hotspot/active").get()
        try:
            wan = router.api.get_resource("/interface").get(name=WAN_IFACE)
        except Exception as e:
            print("could not read WAN interface:", e)
    finally:
        router.close()

    live_in, live_out = defaultdict(int), defaultdict(int)
    for a in active:
        live_in[a.get("user")] += int(a.get("bytes-in") or 0)
        live_out[a.get("user")] += int(a.get("bytes-out") or 0)

    now = datetime.now(timezone.utc).strftime(FMT)
    new_file = not os.path.exists(CSV)
    saved = 0
    with open(CSV, "a", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["ts", "user", "profile", "bytes_in", "bytes_out"])
        for u in users:
            name = u.get("name")
            b_in = int(u.get("bytes-in") or 0) + live_in.get(name, 0)
            b_out = int(u.get("bytes-out") or 0) + live_out.get(name, 0)
            if b_in + b_out == 0:
                continue
            w.writerow([now, name, u.get("profile", ""), b_in, b_out])
            saved += 1
    if wan:
        new_wan = not os.path.exists(WAN_CSV)
        with open(WAN_CSV, "a", newline="") as f:
            w = csv.writer(f)
            if new_wan:
                w.writerow(["ts", "rx_bytes", "tx_bytes"])
            w.writerow([now, int(wan[0].get("rx-byte") or 0), int(wan[0].get("tx-byte") or 0)])
    print(f"{now} saved {saved} users" + (" + WAN counters" if wan else ""))


def parse_profile(p):
    m = re.fullmatch(r"(pkg|throttled)_(\d+)", p or "")
    return (m.group(1), int(m.group(2))) if m else ((p or "?"), None)


def compute(path=CSV):
    series = defaultdict(list)
    with open(path) as f:
        for r in csv.DictReader(f):
            series[r["user"]].append((datetime.strptime(r["ts"], FMT), r["profile"], int(r["bytes_in"]) + int(r["bytes_out"])))
    events, stats = [], {"resets": 0, "dips": 0, "capped": 0, "snapshots": set()}
    for user, rows in series.items():
        rows.sort()
        hw = last = prev_total = None
        low_streak = 0
        for ts, profile, total in rows:
            stats["snapshots"].add(ts)
            if hw is None:                      # first time we see this customer: baseline only
                hw, last, prev_total = total, ts, total
                continue
            secs = max(1, (ts - last).total_seconds())
            if total >= hw:
                delta, hw, low_streak = total - hw, total, 0
            elif total < hw * 0.5:              # counters restarted (reboot / blackout)
                delta, hw, low_streak = total, total, 0
                stats["resets"] += 1
            else:                               # total is lower than before
                stats["dips"] += 1
                low_streak += 1
                if low_streak >= 2:             # still low an hour later: the drop is real, count from here
                    delta = max(0, total - prev_total)
                    hw, low_streak = total, 0
                else:                           # first low reading: likely a session ended between two reads
                    delta = 0
            cap = secs * MAX_BYTES_PER_SEC
            if delta > cap:
                delta = cap
                stats["capped"] += 1
            events.append((ts, user, profile, delta))
            last, prev_total = ts, total
    return events, stats


def wan_deltas(path=WAN_CSV):
    if not os.path.exists(path):
        return []
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            rows.append((datetime.strptime(r["ts"], FMT), int(r["rx_bytes"]), int(r["tx_bytes"])))
    rows.sort()
    out = []
    for (t0, rx0, tx0), (t1, rx1, tx1) in zip(rows, rows[1:]):
        out.append((t1, rx1 - rx0 if rx1 >= rx0 else rx1, tx1 - tx0 if tx1 >= tx0 else tx1))   # lower = router restarted
    return out


def mask(u):
    return f"{u[:6]}***{u[-3:]}" if u and len(u) > 9 else u


def report(hours=None, since=None):
    events, stats = compute()
    if not events:
        print("Not enough data yet (need at least 2 snapshots).")
        return
    snaps = sorted(stats["snapshots"])
    if since is not None:
        cutoff = since
    elif hours is not None:
        cutoff = snaps[-1] - timedelta(hours=hours)
    else:
        cutoff = None
    if cutoff is not None:
        events = [e for e in events if e[0] > cutoff]
        snaps = [s for s in snaps if s >= cutoff]
        if not events:
            print("No data in that window.")
            return
    names = {}
    try:
        c = sqlite3.connect("file:hostel_wifi.db?mode=ro", uri=True)
        names = dict(c.execute("select id, name from packages"))
    except Exception:
        pass

    span = (snaps[-1] - snaps[0]).total_seconds() / 3600 if len(snaps) > 1 else 0.01
    span = max(span, 0.01)
    total = sum(e[3] for e in events)
    print(f"Window: {(snaps[0]+KE):%d %b %H:%M} -> {(snaps[-1]+KE):%d %b %H:%M} Kenya time ({span:.1f} h, {len(snaps)} snapshots)")
    print(f"Total used by customers: {total/GB:.1f} GB   = {total/GB/span*24:.1f} GB/day pace")
    wd = [d for d in wan_deltas() if (cutoff is None or d[0] > cutoff)]
    if wd:
        wd_rx, wd_tx = sum(d[1] for d in wd), sum(d[2] for d in wd)
        print(f"Router WAN port (what the Zowee carries): {wd_rx/GB:.1f} GB down + {wd_tx/GB:.1f} GB up = {(wd_rx+wd_tx)/GB:.1f} GB "
              f"(logged for {len(wd)/2:.0f} h)  -> customers counted = {100*total/max(1,(wd_rx+wd_tx)):.0f}% of it")
    print(f"Counter dips seen: {stats['dips']} | resets: {stats['resets']} | capped: {stats['capped']}\n")

    by_prof = defaultdict(lambda: {"normal": 0, "throttled": 0, "users": set()})
    by_user = defaultdict(lambda: {"total": 0, "throttled": 0, "pk": defaultdict(int)})
    by_hour, by_day = defaultdict(int), defaultdict(int)
    for ts, user, profile, d in events:
        kind, pid = parse_profile(profile)
        key = pid if pid is not None else kind
        slot = "throttled" if kind == "throttled" else "normal"
        by_prof[key][slot] += d
        if d > 0:
            by_prof[key]["users"].add(user)
        u = by_user[user]
        u["total"] += d
        u["pk"][key] += d
        if slot == "throttled":
            u["throttled"] += d
        by_hour[(ts + KE).hour] += d
        by_day[(ts + KE).date()] += d

    print("BY DAY, Kenya time (customers counted | router WAN down+up | hours logged)")
    cover, wan_day = defaultdict(float), defaultdict(int)
    for a, b in zip(snaps, snaps[1:]):
        cover[(b + KE).date()] += (b - a).total_seconds() / 3600
    for t, rx, tx in wd:
        wan_day[(t + KE).date()] += rx + tx
    for day in sorted(by_day):
        h = cover.get(day, 0)
        w = f"  WAN {wan_day[day]/GB:6.1f} GB" if wan_day else ""
        pace = f"  (~{by_day[day]/GB/h*24:5.1f} GB per 24 h)" if h else ""
        print(f"  {day:%a %d %b}  {by_day[day]/GB:6.1f} GB{w}  {h:4.1f} h{pace}")

    print("\nBY PACKAGE (profile the customer was on)")
    print(f"  {'package':32} {'custs':>5} {'GB':>7} {'GB/cust':>8} {'share':>6} {'normal GB':>10} {'throttled GB':>13}")
    for key, v in sorted(by_prof.items(), key=lambda kv: -(kv[1]["normal"] + kv[1]["throttled"])):
        t = v["normal"] + v["throttled"]
        n = len(v["users"])
        label = f"{key} {names.get(key, '')}".strip() if isinstance(key, int) else str(key)
        print(f"  {label[:32]:32} {n:>5} {t/GB:>7.1f} {t/GB/max(n,1):>8.2f} {100*t/max(total,1):>5.0f}% {v['normal']/GB:>10.1f} {v['throttled']/GB:>13.1f}")
    th = sum(v["throttled"] for v in by_prof.values())
    print(f"\nShare of ALL data used while on a throttled profile: {100*th/max(total,1):.0f}%")

    ranked = sorted(by_user.items(), key=lambda kv: -kv[1]["total"])
    top10 = sum(v["total"] for _, v in ranked[:10])
    print(f"Top 10 customers used {100*top10/max(total,1):.0f}% of all data. Top 15:")
    for user, v in ranked[:15]:
        pk = max(v["pk"].items(), key=lambda kv: kv[1])[0]
        pk_label = f"{pk} {names.get(pk, '')}".strip() if isinstance(pk, int) else str(pk)
        print(f"  {mask(user)}  {v['total']/GB:6.2f} GB   (throttled part {v['throttled']/GB:5.2f} GB)   {pk_label}")

    print("\nBY HOUR OF DAY, Kenya time (GB)")
    print("  " + "  ".join(f"{h:02d}:{by_hour[h]/GB:4.1f}" for h in range(24)))


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "snap":
        snap()
    elif mode == "report":
        arg = sys.argv[2:] 
        if arg and arg[0] == "since" and len(arg) > 1:
            report(since=datetime.strptime(arg[1], "%Y-%m-%dT%H:%M") - KE)
        elif arg:
            report(hours=float(arg[0]))
        else:
            report()
    else:
        print(__doc__)
