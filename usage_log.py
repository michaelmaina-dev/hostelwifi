"""Read-only usage logger.
  python3 usage_log.py snap     -> saves every customer's total bytes to usage_snapshots.csv (run by cron)
  python3 usage_log.py report   -> shows who/what uses the data
It only READS from the router and never changes billing, quotas or profiles."""
import csv, os, re, sqlite3, sys
from collections import defaultdict
from datetime import datetime, timezone, timedelta

CSV = "usage_snapshots.csv"
FMT = "%Y-%m-%dT%H:%M:%S"
MAX_BYTES_PER_SEC = 1.1e6          # ~8.8 Mbps, above any package speed; protects against glitches


def snap():
    from app.services.mikrotik import MikroTikService
    router = MikroTikService()
    try:
        users = router.api.get_resource("/ip/hotspot/user").get()
        active = router.api.get_resource("/ip/hotspot/active").get()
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
    print(f"{now} saved {saved} users")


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
        hw = last = None
        for ts, profile, total in rows:
            stats["snapshots"].add(ts)
            if hw is None:                      # first time we see this customer: baseline only
                hw, last = total, ts
                continue
            secs = max(1, (ts - last).total_seconds())
            if total >= hw:
                delta, hw = total - hw, total
            elif total < hw * 0.5:              # counters restarted (reboot / blackout)
                delta, hw = total, total
                stats["resets"] += 1
            else:                               # small dip: a session ended between two reads
                delta = 0
                stats["dips"] += 1
            cap = secs * MAX_BYTES_PER_SEC
            if delta > cap:
                delta = cap
                stats["capped"] += 1
            events.append((ts, user, profile, delta))
            last = ts
    return events, stats


def mask(u):
    return f"{u[:6]}***{u[-3:]}" if u and len(u) > 9 else u


def report():
    events, stats = compute()
    if not events:
        print("Not enough data yet (need at least 2 snapshots).")
        return
    names = {}
    try:
        c = sqlite3.connect("file:hostel_wifi.db?mode=ro", uri=True)
        names = dict(c.execute("select id, name from packages"))
    except Exception:
        pass
    GB = 1e9
    snaps = sorted(stats["snapshots"])
    hours = max(0.01, (snaps[-1] - snaps[0]).total_seconds() / 3600)
    total = sum(e[3] for e in events)
    print(f"Window: {(snaps[0]+timedelta(hours=3)):%d %b %H:%M} -> {(snaps[-1]+timedelta(hours=3)):%d %b %H:%M} Kenya time "
          f"({hours:.1f} h, {len(snaps)} snapshots)")
    print(f"Total used by customers: {total/GB:.1f} GB   = {total/GB/hours*24:.1f} GB/day pace")
    print(f"Glitches handled: {stats['dips']} small dips ignored, {stats['resets']} counter resets, {stats['capped']} capped readings\n")

    by_prof = defaultdict(lambda: {"normal": 0, "throttled": 0, "users": set()})
    by_user = defaultdict(lambda: {"total": 0, "throttled": 0, "pk": defaultdict(int)})
    by_hour = defaultdict(int)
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
        by_hour[(ts + timedelta(hours=3)).hour] += d

    print("BY PACKAGE (profile the customer was on)")
    print(f"  {'package':32} {'custs':>5} {'GB':>7} {'GB/cust':>8} {'share':>6} {'normal GB':>10} {'throttled GB':>13}")
    for key, v in sorted(by_prof.items(), key=lambda kv: -(kv[1]["normal"] + kv[1]["throttled"])):
        t = v["normal"] + v["throttled"]
        n = len(v["users"])
        label = f"{key} {names.get(key, '')}".strip() if isinstance(key, int) else str(key)
        print(f"  {label[:32]:32} {n:>5} {t/GB:>7.1f} {t/GB/max(n,1):>8.2f} {100*t/total:>5.0f}% {v['normal']/GB:>10.1f} {v['throttled']/GB:>13.1f}")

    th = sum(v["throttled"] for v in by_prof.values())
    print(f"\nShare of ALL data used while on a throttled profile: {100*th/total:.0f}%")

    ranked = sorted(by_user.items(), key=lambda kv: -kv[1]["total"])
    top10 = sum(v["total"] for _, v in ranked[:10])
    print(f"Top 10 customers used {100*top10/total:.0f}% of all data. Top 15:")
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
        report()
    else:
        print(__doc__)
