#!/usr/bin/env python3
"""Summarize benchmark-v2 artifacts into Markdown tables (stdout) and an optional per-run CSV.

Usage:
  python3 aggregate_bench.py <artifacts-dir> [--csv results.csv]

<artifacts-dir> holds one sub-directory per job (bench-<provider>-<vcpu>-r<run>), each with
meta.json, time.txt, build-exit-code, mpstat.txt, iostat.txt and psi-*-{before,after}.txt,
as written by workflows/benchmark-v2.yml. Locally: `gh run download <run-id> -p 'bench-*' -D artifacts`.
Standard library only.
"""
import argparse
import csv
import json
import re
import statistics as st
import sys
from pathlib import Path

SKIP_DEVICES = re.compile(r"^(loop|ram|zram|sr)\d*")


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_time(path):
    """GNU `time -v` output -> wall, user, sys seconds and max RSS in GiB."""
    out = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        key, _, val = line.strip().rpartition(": ")
        if key.startswith("Elapsed (wall clock)"):
            secs = 0.0
            for part in val.split(":"):  # h:mm:ss or m:ss.ss
                secs = secs * 60 + float(part)
            out["wall"] = secs
        elif key == "User time (seconds)":
            out["user"] = float(val)
        elif key == "System time (seconds)":
            out["sys"] = float(val)
        elif key == "Maximum resident set size (kbytes)":
            out["max_rss_gib"] = float(val) / 1024 / 1024
    return out


def parse_mpstat(path):
    """Mean of the 'all' CPU rows from `mpstat -P ALL 1` (LC_ALL=C, S_TIME_FORMAT=ISO)."""
    cols, rows = None, []
    if not path.exists():
        return {}
    for line in path.read_text().splitlines():
        t = line.split()
        if len(t) < 3 or t[0].startswith("Average"):
            continue
        if "%usr" in t:
            cols = t[2:]  # after time and CPU columns
        elif cols and t[1] == "all":
            rows.append(dict(zip(cols, map(num, t[2:]))))
    if not rows:
        return {}
    mean = lambda k: st.fmean(r.get(k) or 0 for r in rows)
    return {
        "cpu_busy": mean("%usr") + mean("%nice") + mean("%sys") + mean("%irq") + mean("%soft"),
        "iowait": mean("%iowait"),
        "steal": mean("%steal"),
    }


def parse_iostat(path):
    """Busiest real block device from `iostat -dxy 1`: mean/peak %util, mean read/write MB/s."""
    if not path.exists():
        return {}
    devs, cols = {}, None
    for line in path.read_text().splitlines():
        t = line.split()
        if not t:
            continue
        if t[0].startswith("Device"):
            cols = t
        elif cols and len(t) == len(cols) and not SKIP_DEVICES.match(t[0]):
            devs.setdefault(t[0], []).append(dict(zip(cols, t)))
    best = {}
    for dev, rows in devs.items():
        util = [num(r.get("%util")) or 0 for r in rows]
        if not best or st.fmean(util) > best["disk_util"]:
            best = {
                "disk": dev,
                "disk_util": st.fmean(util),
                "disk_util_peak": max(util),
                "disk_read_mbs": st.fmean((num(r.get("rkB/s")) or 0) for r in rows) / 1024,
                "disk_write_mbs": st.fmean((num(r.get("wkB/s")) or 0) for r in rows) / 1024,
            }
    return best


def psi_totals(path):
    """/proc/pressure/<resource> -> {'some': total_us, 'full': total_us}."""
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            m = re.match(r"(some|full) .*total=(\d+)", line)
            if m:
                out[m.group(1)] = int(m.group(2))
    return out


def parse_psi(d, wall):
    """% of the build's wall time that tasks stalled on cpu/io/memory (PSI 'some')."""
    out = {}
    for res in ("cpu", "io", "memory"):
        b, a = psi_totals(d / f"psi-{res}-before.txt"), psi_totals(d / f"psi-{res}-after.txt")
        if "some" in a and "some" in b and wall:
            out[f"psi_{res}"] = (a["some"] - b["some"]) / 1e6 / wall * 100
    return out


def load_run(d):
    meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
    r = {
        "job": d.name,
        "provider": meta.get("provider", "?"),
        "vcpu": meta.get("vcpu", "?"),
        "run": meta.get("run", "?"),
        "model": meta.get("model", ""),
        "nproc": int(num(meta.get("nproc")) or 0),
        "threads_per_core": meta.get("tpc", ""),
        "mem_gib": meta.get("mem_gib", ""),
        "work_fs": meta.get("work_fs", ""),
        "rustc": meta.get("rustc", ""),
    }
    rc = (d / "build-exit-code").read_text().strip() if (d / "build-exit-code").exists() else "missing"
    r["build_ok"] = rc == "0"
    t1, tn = num(meta.get("sb_t1")), num(meta.get("sb_tn"))
    r["sysbench_1t_s"] = t1
    # Same work per thread on every thread, so throughput ratio = nproc * t1 / tn.
    r["scaling"] = r["nproc"] * t1 / tn if t1 and tn else None
    tm = parse_time(d / "time.txt")
    r["build_s"] = tm.get("wall") if r["build_ok"] else None
    cpu_s = (tm.get("user") or 0) + (tm.get("sys") or 0)
    r["eff_cores"] = cpu_s / tm["wall"] if tm.get("wall") else None
    r["max_rss_gib"] = tm.get("max_rss_gib")
    r.update(parse_mpstat(d / "mpstat.txt"))
    r.update(parse_iostat(d / "iostat.txt"))
    r.update(parse_psi(d, tm.get("wall")))
    r["limiter"], r["flags"] = classify(r)
    return r


def classify(r):
    """Sanity checks (Systems Performance 12.3.8) and the most likely limiter of the build."""
    flags = []
    n = r["nproc"] or 1
    if not r["build_ok"]:
        flags.append("build failed")
    if r.get("scaling") and r["scaling"] > n * 1.05:
        flags.append("scaling > nproc")
    if r.get("eff_cores") and r["eff_cores"] > n * 1.05:
        flags.append("CPU time > nproc x wall")
    if (r.get("steal") or 0) > 5:
        flags.append("steal > 5%")
    if not r.get("cpu_busy") and r.get("cpu_busy") != 0:
        flags.append("no mpstat data")
    if not r["build_ok"]:
        return "FAILED", flags
    if (r.get("psi_memory") or 0) > 10:
        return "memory", flags
    if (r.get("disk_util") or 0) > 80 or (r.get("psi_io") or 0) > 20 or (r.get("iowait") or 0) > 10:
        return "disk", flags
    if (r.get("cpu_busy") or 0) >= 85:
        return "CPU", flags
    return "serial/other", flags  # e.g. single-threaded link step, waiting on one crate


def fmt(x, digits=1):
    return "–" if x is None else f"{x:.{digits}f}"


def med(vals):
    vals = [v for v in vals if v is not None]
    return st.median(vals) if vals else None


def summarize(runs):
    groups = {}
    for r in runs:
        groups.setdefault((r["provider"], str(r["vcpu"])), []).append(r)
    order = lambda k: (int(k[1]) if k[1].isdigit() else 0, k[0])
    lines = [
        "## Benchmark summary (median across fresh VMs)",
        "",
        "| Provider | vCPU | Runs ok/total | Build median (s) | Min–max (s) | CV % | Scaling, median (min–max) "
        "| Effective cores | CPU busy % | Steal % | Disk util % | Limiter | Flags |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for key in sorted(groups, key=order):
        g = groups[key]
        builds = [r["build_s"] for r in g if r["build_s"] is not None]
        cv = st.stdev(builds) / st.fmean(builds) * 100 if len(builds) > 1 else None
        sc = [r["scaling"] for r in g if r.get("scaling")]
        limiters = {}
        for r in g:
            limiters[r["limiter"]] = limiters.get(r["limiter"], 0) + 1
        flags = sorted({f for r in g for f in r["flags"]})
        lines.append(
            f"| {key[0]} | {key[1]} | {len(builds)}/{len(g)} | {fmt(med(builds))} "
            f"| {fmt(min(builds)) if builds else '–'}–{fmt(max(builds)) if builds else '–'} | {fmt(cv)} "
            f"| {fmt(med(sc), 2)} ({fmt(min(sc), 2) if sc else '–'}–{fmt(max(sc), 2) if sc else '–'}) "
            f"| {fmt(med([r['eff_cores'] for r in g]), 2)} | {fmt(med([r.get('cpu_busy') for r in g]))} "
            f"| {fmt(med([r.get('steal') for r in g]))} | {fmt(med([r.get('disk_util') for r in g]))} "
            f"| {', '.join(f'{k} x{v}' for k, v in sorted(limiters.items()))} | {'; '.join(flags) or '–'} |"
        )
    lines += [
        "",
        "Scaling = all-threads throughput / one-thread throughput (fixed-work sysbench). "
        "About nproc means every vCPU has its own core; about nproc/2 means two vCPUs share a core.",
        "Effective cores = (user + sys CPU seconds) / wall seconds of the build. CV = standard deviation / mean.",
        "",
        "<details><summary>Per-run detail</summary>",
        "",
        "| Job | CPU | Threads/core | Mem GiB | Build (s) | Scaling | Eff. cores | Busy % | iowait % | Steal % "
        "| Disk (util %, peak) | PSI cpu/io/mem % | Max RSS GiB | Limiter |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in sorted(runs, key=lambda r: (order((r["provider"], str(r["vcpu"]))), str(r["run"]))):
        lines.append(
            f"| {r['job']} | {r['model']} | {r['threads_per_core']} | {r['mem_gib']} | {fmt(r['build_s'])} "
            f"| {fmt(r.get('scaling'), 2)} | {fmt(r.get('eff_cores'), 2)} | {fmt(r.get('cpu_busy'))} "
            f"| {fmt(r.get('iowait'))} | {fmt(r.get('steal'))} "
            f"| {r.get('disk', '–')} ({fmt(r.get('disk_util'))}, {fmt(r.get('disk_util_peak'))}) "
            f"| {fmt(r.get('psi_cpu'))}/{fmt(r.get('psi_io'))}/{fmt(r.get('psi_memory'))} "
            f"| {fmt(r.get('max_rss_gib'), 2)} | {r['limiter']} |"
        )
    lines += ["", "</details>"]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("artifacts")
    ap.add_argument("--csv", help="also write one row per run to this CSV file")
    args = ap.parse_args()
    dirs = sorted(p for p in Path(args.artifacts).iterdir() if p.is_dir())
    runs = [load_run(d) for d in dirs]
    if not runs:
        sys.exit(f"no run directories found in {args.artifacts}")
    print(summarize(runs))
    if args.csv:
        fields = sorted({k for r in runs for k in r})
        with open(args.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in runs:
                w.writerow({**r, "flags": "; ".join(r["flags"])})


if __name__ == "__main__":
    main()
