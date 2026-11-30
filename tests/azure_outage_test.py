"""Azure outage test (target: zero lost readings).  OWNER: Part 2

Cuts the processor off from Azure while the rest of the pipeline keeps running, then checks
that every reading still ends up in ADX `PowerRaw` exactly once.

Why turning off the internet works: the simulator, Mosquitto and the processor all run in
Docker on this machine, so MQTT keeps flowing. Only the processor's HTTPS calls to Azure fail,
so it falls back to data/buffer_PowerRaw.jsonl and resends the backlog when Azure is back.

Before running (edit .env, then `docker compose up -d --force-recreate`):
    ADX_ENABLED=true        # processor writes to Azure
    GAP_FILL=false          # don't invent readings that would hide a loss
    DROP_RATE=0             # the simulator skips a seq on purpose when it "drops" a packet
    MALFORMED_RATE=0        # malformed messages are dropped by cleaning, also a seq gap
    SPEED=1                 # reading ts must follow the real clock (the check filters on ts)
    ADX_GRAFANA_CLIENT_ID / ADX_GRAFANA_CLIENT_SECRET set (read-only account used to check)
Let it run for a minute so data is flowing, then, from the repo root:
    pip install azure-kusto-data
    python tests/azure_outage_test.py                 # you turn Wi-Fi off / on when asked
    python tests/azure_outage_test.py --outage 300    # suggested outage length in seconds

Check only (outage already done; times in UTC ISO format):
    python tests/azure_outage_test.py --check 2026-11-30T17:00:00Z 2026-11-30T17:20:00Z

PASS when: rows were buffered during the outage, the buffer emptied after it, and
PowerRaw has no missing `seq` for any device over the whole window. Duplicates are reported
separately (a retried send can duplicate rows; queries dedupe by device_id + seq).
"""
import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUFFER = ROOT / "data" / "buffer_PowerRaw.jsonl"
MARGIN = timedelta(minutes=2)          # check a little before and after the outage too
SETTLE_S = 60                          # wait for streaming ingestion after the buffer empties


def load_env(path):
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                v = v.split(" #", 1)[0].split("\t#", 1)[0]      # inline comment, like Docker
                env[k.strip()] = v.strip().strip('"').strip("'")   # last value wins, like Docker
    return env


def now():
    return datetime.now(timezone.utc)


def buffered_rows():
    try:
        with open(BUFFER) as f:
            return sum(1 for line in f if line.strip())
    except FileNotFoundError:
        return 0


def check_settings(env):
    want = {"ADX_ENABLED": "true", "GAP_FILL": "false", "DROP_RATE": "0", "MALFORMED_RATE": "0",
            "SPEED": "1"}
    bad = [f"{k}={env.get(k, '(unset)')} (need {v})" for k, v in want.items()
           if env.get(k, "").lower() not in (v, v + ".0")]
    if bad:
        print("WARNING: .env is not set up for this test:\n  " + "\n  ".join(bad))
        print("  Missing seq could then be caused by the simulator or cleaning, not the outage.")
    if os.path.exists(BUFFER) and buffered_rows():
        print(f"WARNING: {BUFFER.name} already has {buffered_rows()} rows: Azure may already be failing.")


def wait_enter(msg):
    input(f"\n>>> {msg} then press Enter ")


def run_outage(args):
    print(f"Watching {BUFFER.relative_to(ROOT)}")
    start = now()
    wait_enter("Turn OFF the internet (Wi-Fi / unplug cable),")
    outage_start = now()
    print(f"Outage started {outage_start:%H:%M:%S} UTC. Leave it off for ~{args.outage}s.")

    peak = 0
    end_at = time.time() + args.outage
    while time.time() < end_at:
        peak = max(peak, buffered_rows())
        print(f"\r  buffered rows: {buffered_rows():6d}  ({int(end_at - time.time()):4d}s left) ",
              end="", flush=True)
        time.sleep(2)
    print()
    wait_enter("Turn the internet back ON,")
    outage_end = now()
    print(f"Outage ended {outage_end:%H:%M:%S} UTC "
          f"({(outage_end - outage_start).total_seconds():.0f}s). Waiting for the buffer to empty...")

    t0 = time.time()
    while buffered_rows() and time.time() - t0 < args.drain_timeout:
        peak = max(peak, buffered_rows())
        print(f"\r  buffered rows: {buffered_rows():6d} ", end="", flush=True)
        time.sleep(1)
    print()
    drained = buffered_rows() == 0
    drain_s = time.time() - t0
    print(f"Buffer {'emptied' if drained else 'NOT emptied'} after {drain_s:.0f}s (peak {peak} rows)")

    print(f"Waiting {SETTLE_S}s for ingestion to finish...")
    time.sleep(SETTLE_S)
    # check from the start of the run (minus margin) so readings around the cut are included
    result = check_adx(min(start, outage_start - MARGIN), now())
    summarize(result, outage_end - outage_start, peak, drained, drain_s, args.markdown)
    return 0 if (peak > 0 and drained and result["ok"]) else 1


def kusto_client(env):
    from azure.kusto.data import KustoClient, KustoConnectionStringBuilder
    need = ["ADX_CLUSTER_URI", "ADX_GRAFANA_CLIENT_ID", "ADX_GRAFANA_CLIENT_SECRET", "AZURE_TENANT_ID"]
    missing = [k for k in need if not env.get(k)]
    if missing:
        sys.exit(f"Missing in .env: {', '.join(missing)}")
    kcsb = KustoConnectionStringBuilder.with_aad_application_key_authentication(
        env["ADX_CLUSTER_URI"], env["ADX_GRAFANA_CLIENT_ID"],
        env["ADX_GRAFANA_CLIENT_SECRET"], env["AZURE_TENANT_ID"])
    return KustoClient(kcsb)


def check_adx(t_from, t_to):
    env = load_env(ROOT / ".env")
    db = env.get("ADX_DATABASE", "SmartHomeEnergy")
    # Exact counts (count() by seq, not dcount, which is approximate).
    query = f"""
PowerRaw
| where ts between (datetime({t_from:%Y-%m-%dT%H:%M:%SZ}) .. datetime({t_to:%Y-%m-%dT%H:%M:%SZ}))
| summarize n = count() by device_id, appliance, seq
| summarize total_rows = sum(n), unique_seq = count(), dup_seq = sum(n - 1),
            first_seq = min(seq), last_seq = max(seq) by device_id, appliance
| extend expected_seq = last_seq - first_seq + 1
| extend missing_seq = expected_seq - unique_seq
| order by appliance asc
"""
    print(f"Querying PowerRaw {t_from:%H:%M:%S} – {t_to:%H:%M:%S} UTC ...")
    table = kusto_client(env).execute(db, query).primary_results[0]
    devices = [dict(zip([c.column_name for c in table.columns], row)) for row in table.rows]
    ok = bool(devices) and all(d["missing_seq"] == 0 for d in devices)   # target: zero lost
    return {"devices": devices, "ok": ok, "from": t_from, "to": t_to}


def summarize(result, outage, peak, drained, drain_s, markdown):
    devs = result["devices"]
    print()
    print(f"{'appliance':<17} {'first':>7} {'last':>7} {'expected':>9} {'in ADX':>7} {'missing':>8} {'dup':>5}")
    for d in devs:
        print(f"{d['appliance']:<17} {d['first_seq']:>7} {d['last_seq']:>7} {d['expected_seq']:>9} "
              f"{d['unique_seq']:>7} {d['missing_seq']:>8} {d['dup_seq']:>5}")
    if not devs:
        print("No rows found in PowerRaw for this window. Is ADX_ENABLED=true and the processor running?")
    total_missing = sum(d["missing_seq"] for d in devs)
    total_dup = sum(d["dup_seq"] for d in devs)
    total = sum(d["expected_seq"] for d in devs)
    print(f"\nTotal: {total} readings expected, {total_missing} missing, {total_dup} duplicates")
    if outage is not None:
        print(f"Outage {outage.total_seconds():.0f}s, peak buffer {peak} rows, "
              f"buffer {'emptied' if drained else 'NOT emptied'} after {drain_s:.0f}s")
    passed = result["ok"] and (outage is None or (peak > 0 and drained))
    print("PASS" if passed else "FAIL")
    if total_dup:
        print(f"Note: {total_dup} duplicate rows (a send that reached Azure but timed out, then resent). "
              "Not a loss; dedupe by (device_id, seq) in queries.")

    if markdown:
        print("\nMarkdown for docs/test_results.md §3:\n")
        if outage is not None:
            print("| Outage length | Rows buffered on disk (peak) | Buffer emptied after | Missing `seq` in ADX | Duplicate `seq` in ADX |")
            print("|---|---|---|---|---|")
            print(f"| {outage.total_seconds() / 60:.1f} min | {peak} | {drain_s:.0f} s | {total_missing} | {total_dup} |")
            print()
        print("| Device | Expected | In ADX | Missing | Duplicates |")
        print("|---|---|---|---|---|")
        for d in devs:
            print(f"| {d['appliance']} | {d['expected_seq']} | {d['unique_seq']} | {d['missing_seq']} | {d['dup_seq']} |")


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--outage", type=int, default=300, help="suggested outage length in seconds")
    ap.add_argument("--drain-timeout", type=int, default=300, help="max seconds to wait for the buffer to empty")
    ap.add_argument("--check", nargs=2, metavar=("FROM", "TO"), help="only query ADX for this UTC window")
    ap.add_argument("--markdown", action="store_true", help="print tables for docs/test_results.md")
    args = ap.parse_args()

    if args.check:
        result = check_adx(parse_time(args.check[0]), parse_time(args.check[1]))
        summarize(result, None, 0, True, 0, args.markdown)
        return 0 if result["ok"] else 1
    check_settings(load_env(ROOT / ".env"))
    return run_outage(args)


if __name__ == "__main__":
    sys.exit(main())