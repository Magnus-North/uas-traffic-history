#!/usr/bin/env python3
"""Builds the low-level traffic history file ("UTH1") that the app
downloads to draw every aircraft trace over the UK below a chosen height
for the last few weeks.

Data: adsb.lol (ODbL). The source is adsb.lol's daily "globe_history"
archives (https://github.com/adsblol/globe_history_YYYY, one GitHub
release per day such as v2026.11.30-planes-readsb-prod-0, a tar split
into .tar.aa, .tar.ab ... parts), licensed under the Open Database
License. The output is a derived database: it is offered under the ODbL
too, and anything that shows it must say "Data: adsb.lol (ODbL)".

Python 3, standard library only. Downloads are streamed: the split tar
parts are read one after another straight into the tar reader, so the
archive never touches the disk. Run it with -I:

    python3 -I Scripts/build_traffic_history.py day 2026-11-30 --out days/
    python3 -I Scripts/build_traffic_history.py merge --days days/ --last 28 \
        --out uk-lowlevel.uth.gz

`day` keeps every trace point inside the UK box (lat 49.5..61.2,
lon -11.0..2.5) at or below --max-alt feet barometric (default 5,000;
ground positions, points without an altitude and ADS-C positions are
dropped), splits the points into runs where consecutive points are at
most --max-gap seconds apart (default 120) and both kept (a readsb
"new leg" flag also starts a new run), simplifies each run with
Douglas-Peucker (--tolerance metres across track, default 100,
and --alt-tolerance feet in altitude, default 200, so climbs and descents
keep their shape), drops runs of fewer than 3 points and writes
<out>/uth-YYYY-MM-DD.bin (an uncompressed UTH1 file).

`merge` combines the newest --last day files into one gzipped UTH1 file.

UTH1, little endian:
    magic "UTH1", u32 generated (unix seconds), u32 trackCount, then
    trackCount records:
        u32 icao (24-bit address), u8 category (A0..A7 = 0x00..0x07,
        B0..B7 = 0x10.., C0..C7 = 0x20.., D0..D7 = 0x30.., unknown 0xFF),
        u8 flags (bit 0 military, bit 1 helicopter), u16 day (days since
        2020-01-01 UTC of the first point), u16 count (>= 3),
        i32 lat0 (deg x 1e5), i32 lon0, i16 alt0 (feet / 10),
        then count - 1 x (i16 dLat, i16 dLon, i16 alt).
"""
import argparse
import datetime as dt
import gzip
import json
import math
import os
import re
import struct
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zlib

LAT_MIN, LAT_MAX = 49.5, 61.2
LON_MIN, LON_MAX = -11.0, 2.5
EPOCH_2020 = 1577836800  # 2020-01-01T00:00:00Z
MAGIC = b"UTH1"
HEADER = struct.Struct("<4sII")
RECORD = struct.Struct("<IBBHHiih")
DELTA = struct.Struct("<hhh")
I16_MIN, I16_MAX = -32768, 32767
USER_AGENT = "uas-traffic-history/1.0 (+https://github.com/adsblol)"

# Readsb trace point layout (readsb README-json.md, checked against real
# files): [seconds after "timestamp", lat, lon, altitude (ft, "ground" or
# null), ground speed, track, flags, vertical rate, aircraft dict or null,
# source ("adsb_icao", "mlat", "adsc", ...), geometric altitude, geometric
# rate, ias, roll]. Flags: 1 = no position for 20 s before this one,
# 2 = start of a new leg, 4 = vertical rate geometric, 8 = altitude
# geometric.
FLAG_NEW_LEG = 2
# ADS-C (satellite) and "other" positions are minutes apart and coarse.
SKIP_SOURCES = frozenset(("adsc", "other"))

# ICAO type designators of helicopters likely to be seen over the UK. A
# trace is also treated as a helicopter when its emitter category is A7
# or its description says so.
HELI_TYPES = frozenset("""
A109 A119 A129 A139 A149 A169 A189 AS32 AS3B AS50 AS55 AS65 B06 B06T B105
B212 B222 B230 B407 B412 B427 B429 B430 B47G B505 BK17 EC20 EC25 EC30 EC35
EC45 EC55 EC75 EH10 EN28 EN48 EXPL G2CA GAZL H160 H269 H500 H60 H64 H47
H53 H53S HUCO KMAX LYNX MI8 NH90 PUMA R22 R44 R66 S61 S76 S92 SUCO TIGR
UH1 UH1Y V22 WASP WG30 ALO2 ALO3 AS15 BSTP CABR CDUS DJ1 HELI
""".split())
HELI_DESC = re.compile(r"HELICOPTER|COPTER|ROTORCRAFT|GYRO|ROBINSON R|"
                       r"SIKORSKY|AGUSTA|EUROCOPTER|\bAW1\d\d|\bAW\d\d\d\b")

# Cheap pre-filter: the trace text must contain a latitude inside the box
# right after a time value ("[123.45,5x.xxxx,") before it is worth
# parsing the JSON.
LAT_HINT = re.compile(rb"\[\d+(?:\.\d+)?,(?:49\.[5-9]|5\d\.|60\.|61\.[01])")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- download

def http_get(url, headers=None, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               **(headers or {})})
    return urllib.request.urlopen(req, timeout=timeout)


def api_json(path):
    """GET api.github.com JSON. Uses GITHUB_TOKEN / GH_TOKEN when present
    (only ever sent to api.github.com), anonymous otherwise."""
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    with http_get("https://api.github.com" + path, headers) as r:
        return json.load(r)


def find_release(day, variant):
    """Returns (tag, [asset download urls in order]) for the day's archive.
    Tags look like v2026.11.30-planes-readsb-prod-0; the newest numbered
    suffix with assets wins."""
    repo = "adsblol/globe_history_%d" % day.year
    base = "v%04d.%02d.%02d-planes-readsb-%s-" % (day.year, day.month,
                                                  day.day, variant)
    found = None
    for n in range(0, 4):
        tag = base + str(n)
        try:
            rel = api_json("/repos/%s/releases/tags/%s" % (repo, tag))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                if found or n > 0:
                    break
                continue
            raise
        assets = sorted((a["name"], a["browser_download_url"], a["size"])
                        for a in rel.get("assets", [])
                        if re.search(r"\.tar(\.[a-z]{2})?$", a["name"]))
        if any(a.get("state") != "uploaded" for a in rel.get("assets", [])):
            raise SystemExit("%s is still uploading; try later" % tag)
        if assets:
            found = (tag, assets)
    if not found:
        raise SystemExit("no %s archive found for %s in %s"
                         % (variant, day.isoformat(), repo))
    return found


class ConcatStream:
    """File-like object reading several URLs back to back (the split tar
    parts), with ranged resume if a connection drops mid-part."""

    def __init__(self, assets, retries=5):
        self.assets = list(assets)
        self.retries = retries
        self.resp = None
        self.url = None
        self.pos = 0
        self.total = 0

    def _open(self):
        name, url, size = self.assets[0]
        headers = {"Range": "bytes=%d-" % self.pos} if self.pos else {}
        for attempt in range(self.retries + 1):
            try:
                self.resp = http_get(url, headers)
                if self.pos and self.resp.status != 206:
                    raise IOError("server ignored range request")
                return
            except (urllib.error.URLError, OSError) as e:
                if attempt == self.retries:
                    raise
                log("  retry %s at %d: %s" % (name, self.pos, e))
                time.sleep(5 * (attempt + 1))

    def read(self, n=-1):
        while self.assets:
            if self.resp is None:
                self._open()
            try:
                b = self.resp.read(n if n and n > 0 else 1 << 20)
            except (urllib.error.URLError, OSError) as e:
                log("  read error, resuming:", e)
                self.resp.close()
                self.resp = None
                continue
            if b:
                self.pos += len(b)
                self.total += len(b)
                return b
            size = self.assets[0][2]
            self.resp.close()
            self.resp = None
            if size and self.pos < size:
                log("  short part %s (%d of %d), resuming"
                    % (self.assets[0][0], self.pos, size))
                continue
            self.assets.pop(0)
            self.pos = 0
        return b""


# ---------------------------------------------------------------- tracks

def category_code(cat):
    if not isinstance(cat, str) or len(cat) != 2:
        return 0xFF
    letter, digit = cat[0].upper(), cat[1]
    if letter not in "ABCD" or not digit.isdigit() or int(digit) > 7:
        return 0xFF
    return ((ord(letter) - ord("A")) << 4) | int(digit)


def is_helicopter(cat_code, type_code, desc):
    if cat_code == 0x07:
        return True
    if isinstance(type_code, str) and type_code.upper() in HELI_TYPES:
        return True
    return isinstance(desc, str) and bool(HELI_DESC.search(desc.upper()))


def simplify(pts, tol_m, tol_alt):
    """Douglas-Peucker over (t, lat, lon, alt) points. A point is kept when
    it is more than tol_m metres off the chord or its altitude is more
    than tol_alt feet off the linearly interpolated altitude. Chords whose
    end-to-end delta would not fit an i16 are always split, so the output
    never needs to break a run for that reason when the input doesn't."""
    n = len(pts)
    if n < 3:
        return pts
    lat_c = math.cos(math.radians(pts[0][1]))
    my = 111132.0
    mx = 111320.0 * lat_c
    xs = [p[2] * mx for p in pts]
    ys = [p[1] * my for p in pts]
    keep = bytearray(n)
    keep[0] = keep[-1] = 1
    stack = [(0, n - 1)]
    tol2 = tol_m * tol_m
    lim = I16_MAX / 1e5
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        ax, ay, bx, by = xs[a], ys[a], xs[b], ys[b]
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy
        alt_a, alt_b = pts[a][3], pts[b][3]
        best, best_i = -1.0, -1
        force = (abs(pts[b][1] - pts[a][1]) > lim * 0.98
                 or abs(pts[b][2] - pts[a][2]) > lim * 0.98)
        for i in range(a + 1, b):
            px, py = xs[i] - ax, ys[i] - ay
            if L2 > 0:
                cr = px * dy - py * dx
                d2 = cr * cr / L2
                u = (px * dx + py * dy) / L2
            else:
                d2 = px * px + py * py
                u = 0.0
            alt_err = abs(pts[i][3] - (alt_a + (alt_b - alt_a) * u))
            # Normalise both errors to "tolerances exceeded".
            score = max(d2 / tol2, (alt_err / tol_alt) ** 2)
            if score > best:
                best, best_i = score, i
        if best > 1.0 or force:
            if best <= 1.0:
                best_i = (a + b) // 2  # only too long: halve it
            keep[best_i] = 1
            stack.append((a, best_i))
            stack.append((best_i, b))
    return [p for p, k in zip(pts, keep) if k]


def encode_runs(icao, cat, flags, pts):
    """Encodes one simplified run into UTH1 records, starting a new record
    when a delta doesn't fit an i16 or the count would pass 65535."""
    out = []
    q = [(int(round(p[1] * 1e5)), int(round(p[2] * 1e5)),
          max(I16_MIN, min(I16_MAX, int(round(p[3] / 10.0)))), p[0])
         for p in pts]
    start = 0
    while start < len(q):
        end = start + 1
        while end < len(q) and end - start < 65535:
            dla = q[end][0] - q[end - 1][0]
            dlo = q[end][1] - q[end - 1][1]
            if not (I16_MIN <= dla <= I16_MAX and I16_MIN <= dlo <= I16_MAX):
                break
            end += 1
        seg = q[start:end]
        if len(seg) >= 3:
            day = int((seg[0][3] - EPOCH_2020) // 86400)
            if 0 <= day <= 0xFFFF:
                buf = bytearray(RECORD.pack(icao, cat, flags, day, len(seg),
                                            seg[0][0], seg[0][1], seg[0][2]))
                for k in range(1, len(seg)):
                    buf += DELTA.pack(seg[k][0] - seg[k - 1][0],
                                      seg[k][1] - seg[k - 1][1], seg[k][2])
                out.append((bytes(buf), len(seg)))
        start = end
    return out


def process_trace(doc, opts):
    """Returns a list of (record bytes, point count) for one trace file."""
    try:
        icao_s = doc["icao"]
        if not isinstance(icao_s, str) or icao_s.startswith("~"):
            return []  # "~" = non-ICAO (TIS-B / anonymous) address
        icao = int(icao_s, 16) & 0xFFFFFF
        t0 = float(doc["timestamp"])
        trace = doc["trace"]
    except (KeyError, TypeError, ValueError):
        return []
    db = doc.get("dbFlags") or 0
    military = bool(db & 1) if isinstance(db, int) else False
    cat_code = 0xFF
    for p in trace:
        if len(p) > 8 and isinstance(p[8], dict) and p[8].get("category"):
            cat_code = category_code(p[8]["category"])
            if cat_code != 0xFF:
                break
    flags = (1 if military else 0)
    if is_helicopter(cat_code, doc.get("t"), doc.get("desc")):
        flags |= 2

    max_alt, max_gap = opts.max_alt, opts.max_gap
    runs = []
    cur = []
    last_t = None
    for p in trace:
        try:
            t = t0 + p[0]
            lat, lon, alt = p[1], p[2], p[3]
            pflags = p[6] if len(p) > 6 and isinstance(p[6], int) else 0
            src = p[9] if len(p) > 9 else None
        except (IndexError, TypeError):
            continue
        ok = (isinstance(alt, (int, float)) and not isinstance(alt, bool)
              and alt <= max_alt and isinstance(lat, (int, float))
              and isinstance(lon, (int, float))
              and LAT_MIN <= lat <= LAT_MAX and LON_MIN <= lon <= LON_MAX
              and src not in SKIP_SOURCES)
        if ok and cur and (t - last_t > max_gap or t < last_t
                           or pflags & FLAG_NEW_LEG):
            runs.append(cur)
            cur = []
        if ok:
            cur.append((t, lat, lon, float(alt)))
            last_t = t
        elif cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)

    out = []
    for run in runs:
        if len(run) < 3:
            continue
        s = simplify(run, opts.tolerance, opts.alt_tolerance)
        if len(s) >= 3:
            out.extend(encode_runs(icao, cat_code, flags, s))
    return out


TRACE_NAME = re.compile(r"(?:^|/)traces/[0-9a-f]{2}/trace_full_(~?[0-9a-f]{6})\.json$")


def write_uth(path, records, generated=None):
    tmp = path + ".tmp"
    opener = gzip.open if path.endswith(".gz") else open
    with opener(tmp, "wb") as f:
        f.write(HEADER.pack(MAGIC, int(generated or time.time()),
                            len(records)))
        for r in records:
            f.write(r)
    os.replace(tmp, path)


def cmd_day(args):
    day = dt.date.fromisoformat(args.date)
    os.makedirs(args.out, exist_ok=True)
    out_path = os.path.join(args.out, "uth-%s.bin" % day.isoformat())
    if args.tar:
        tag = "local"
        stream = open(args.tar, "rb")
        log("reading", args.tar)
    else:
        tag, assets = find_release(day, args.variant)
        log("release %s: %s" % (tag, ", ".join("%s (%.2f GB)"
                                              % (a[0], a[2] / 1e9)
                                              for a in assets)))
        stream = ConcatStream(assets)
    t_start = time.time()
    tf = tarfile.open(fileobj=stream, mode="r|")
    records = []
    stats = dict(members=0, traces=0, parsed=0, uk=0, points=0,
                 raw_bytes=0, bad=0)
    stop_at = args.limit_bytes or 0
    for m in tf:
        stats["members"] += 1
        if not m.isfile():
            continue
        mt = TRACE_NAME.search(m.name)
        if not mt:
            continue
        stats["traces"] += 1
        data = tf.extractfile(m).read()
        if data[:2] == b"\x1f\x8b":
            try:
                data = zlib.decompress(data, 47)
            except zlib.error:
                stats["bad"] += 1
                continue
        stats["raw_bytes"] += len(data)
        if not LAT_HINT.search(data):
            continue
        try:
            doc = json.loads(data)
        except ValueError:
            stats["bad"] += 1
            continue
        stats["parsed"] += 1
        recs = process_trace(doc, args)
        if recs:
            stats["uk"] += 1
            for b, n in recs:
                records.append(b)
                stats["points"] += n
        if stats["traces"] % 20000 == 0:
            log("  %d traces, %d uk aircraft, %d runs, %.1f GB read, %.0fs"
                % (stats["traces"], stats["uk"], len(records),
                   getattr(stream, "total", 0) / 1e9, time.time() - t_start))
        if stop_at and getattr(stream, "total", 0) >= stop_at:
            log("  stopping early at --limit-bytes (partial day)")
            break
    if stats["traces"] == 0:
        raise SystemExit("archive held no trace files; layout changed?")
    write_uth(out_path, records,
              generated=dt.datetime(day.year, day.month, day.day,
                                    tzinfo=dt.timezone.utc).timestamp() + 86400)
    log("%s: %s" % (out_path, json.dumps(dict(
        stats, runs=len(records), bytes=os.path.getsize(out_path),
        seconds=round(time.time() - t_start), release=tag))))


def read_uth(path):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rb") as f:
        data = f.read()
    magic, gen, count = HEADER.unpack_from(data, 0)
    if magic != MAGIC:
        raise SystemExit("%s is not a UTH1 file" % path)
    off = HEADER.size
    recs = []
    for _ in range(count):
        n = struct.unpack_from("<H", data, off + 8)[0]
        size = RECORD.size + (n - 1) * DELTA.size
        recs.append(data[off:off + size])
        off += size
    if off != len(data):
        raise SystemExit("%s: trailing or missing bytes" % path)
    return gen, recs


def cmd_merge(args):
    files = sorted(f for f in os.listdir(args.days)
                   if re.fullmatch(r"uth-\d{4}-\d{2}-\d{2}\.bin", f))
    files = files[-args.last:] if args.last > 0 else files
    if not files:
        raise SystemExit("no day files in %s" % args.days)
    records = []
    points = 0
    for f in files:
        _, recs = read_uth(os.path.join(args.days, f))
        records.extend(recs)
        points += sum(struct.unpack_from("<H", r, 8)[0] for r in recs)
    write_uth(args.out, records)
    log("%s: %d days (%s .. %s), %d tracks, %d points, %d bytes"
        % (args.out, len(files), files[0][4:14], files[-1][4:14],
           len(records), points, os.path.getsize(args.out)))


def cmd_stats(args):
    gen, recs = read_uth(args.file)
    pts = sum(struct.unpack_from("<H", r, 8)[0] for r in recs)
    heli = sum(1 for r in recs if r[5] & 2)
    mil = sum(1 for r in recs if r[5] & 1)
    days = sorted({struct.unpack_from("<H", r, 6)[0] for r in recs})
    print(json.dumps(dict(generated=gen, tracks=len(recs), points=pts,
                          helicopter_tracks=heli, military_tracks=mil,
                          days=[str(dt.date(2020, 1, 1)
                                    + dt.timedelta(days=d)) for d in days])))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("day", help="build one day file from adsb.lol")
    d.add_argument("date", help="YYYY-MM-DD (UTC)")
    d.add_argument("--out", required=True, help="directory for day files")
    d.add_argument("--max-alt", type=float, default=5000.0,
                   help="feet barometric (default 5000)")
    d.add_argument("--tolerance", type=float, default=100.0,
                   help="simplification, metres (default 100)")
    d.add_argument("--alt-tolerance", type=float, default=200.0,
                   help="simplification, feet (default 200)")
    d.add_argument("--max-gap", type=float, default=120.0,
                   help="seconds between points in one run (default 120)")
    d.add_argument("--variant", default="prod",
                   help="release variant: prod (default) or staging")
    d.add_argument("--tar", help="read a local tar instead of downloading")
    d.add_argument("--limit-bytes", type=float, default=0,
                   help="stop after this many archive bytes (testing)")
    d.set_defaults(func=cmd_day)
    m = sub.add_parser("merge", help="combine the newest day files")
    m.add_argument("--days", required=True)
    m.add_argument("--last", type=int, default=28)
    m.add_argument("--out", required=True)
    m.set_defaults(func=cmd_merge)
    s = sub.add_parser("stats", help="summarise a UTH1 file")
    s.add_argument("file")
    s.set_defaults(func=cmd_stats)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
