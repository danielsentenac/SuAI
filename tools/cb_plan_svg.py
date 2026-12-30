"""Draws the simplified Central Building plan (level 1) into reports/cb_cleanrooms/index.html.
Positions are read off EGO-DWG-INF-AdV-016 (plan image 1500 px wide) and scaled."""
import argparse
import calendar
import pathlib
import sys
import re
import time

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from suai import cleanwatch, site, statuswatch  # noqa: E402
from suai.store import Store  # noqa: E402

ap = argparse.ArgumentParser(description="Clean-room plan with the pressures and particle counts of one period (default: the last 7 full days).")
ap.add_argument("--data", default="/var/lib/suai", help="store with the per-minute values")
ap.add_argument("--status-data", help="store holding the status and acquisition-setting channels, if not the same")
ap.add_argument("--weather-data", help="store holding the weather channels (taken from the archive), if not the same")
ap.add_argument("--end", help="first day after the period, YYYY-MM-DD (default: today, UTC)")
ap.add_argument("--status-archive", help="trend files holding the differential-pressure status channels, when the store does not have the period")
ap.add_argument("--counter-archive", help="trend files holding the counter status and programme channels, when the store does not have the period")
ap.add_argument("--end-time", type=float, help="end of the period, Unix time (instead of --end): the last days up to that moment")
ap.add_argument("--days", type=int, default=7)
ap.add_argument("--out", default=str(pathlib.Path(__file__).resolve().parent.parent / "reports/cb_cleanrooms/index.html"))
args = ap.parse_args()
t1 = (args.end_time if args.end_time else calendar.timegm(time.strptime(args.end, "%Y-%m-%d")) if args.end
      else time.time() // 86400 * 86400)
t0 = t1 - args.days * 86400
day = lambda t: time.strftime("%d %b %Y", time.gmtime(t)).lstrip("0")
if t1 % 86400:                                                   # up to a moment: as the other task pages
    period = "%s to %s" % (time.strftime("%d %b", time.gmtime(t0)).lstrip("0"), day(t1))
else:                                                            # whole days
    period = "%s to %s" % (day(t0), day(t1 - 86400))
names = ["VAC_DELTAP%d_PRESSURE" % i for i in range(1, 6)] + ["VAC_PCOUNTERCB_PC%d_%s" % (i, c) for i in range(1, 9) for c in ("UM03", "UM05", "FLOW")]
m = Store(args.data).read_minutes(names, t0 - 3600, t1)       # one hour more, for the level before the first peak
tm = np.asarray(m["t"], float)
week = tm >= t0
col = lambda n: m["mean"][:, names.index(n)] if len(m["t"]) else np.array([])


TRAINED = cleanwatch.load_thresholds(pathlib.Path(__file__).resolve().parent.parent / "config/cleanroom_thresholds.csv")


def pressure(i):
    """Mean over the period, and the numbers of significant dips and peaks (trained sizes, see config/cleanroom_thresholds.csv)."""
    k = names.index("VAC_DELTAP%d_PRESSURE" % i)
    if not len(tm) or not np.isfinite(m["mean"][week, k]).any():
        return "no data", "", ""
    v = round(float(np.nanmean(m["mean"][week, k] * 1000)))
    dip, peak = TRAINED.get(names[k], (None, None))
    found = [x for x in cleanwatch.peaks(tm, m["mean"][:, k] * 1000, m["min"][:, k] * 1000, m["max"][:, k] * 1000, dip, peak) if x["start"] >= t0]
    return (("0 Pa" if v == 0 else ("%+d Pa" % v).replace("-", "\u2212")),
            str(sum(x["kind"] == "dip" for x in found)), str(sum(x["kind"] == "peak" for x in found)))


def pressure_now(i):
    """The last reading of the period (the build time for the current page), if not older than 10 minutes."""
    k = names.index("VAC_DELTAP%d_PRESSURE" % i)
    if not len(tm):
        return "\u2014"
    ok = np.flatnonzero(np.isfinite(m["mean"][:, k]))
    if not len(ok) or tm[ok[-1]] < t1 - 600:
        return "\u2014"
    v = round(float(m["mean"][ok[-1], k] * 1000))
    return "0 Pa" if v == 0 else ("%+d Pa" % v).replace("-", "\u2212")


def count(i, size):
    """Mean count over the period, only while the counter had flow."""
    y, flow = col("VAC_PCOUNTERCB_PC%d_%s" % (i, size))[week], col("VAC_PCOUNTERCB_PC%d_FLOW" % i)[week]
    if not len(y) or not np.isfinite(y).any():
        return "no data"
    ok = np.isfinite(y) & (flow > 1000)
    if not ok.any():
        return "no flow"
    v = float(y[ok].mean())
    return "%.1f" % v if v < 10 else "{:,.0f}".format(v).replace(",", "\u202f")



X = lambda x: round((x - 330) * 1.75 + 110)
Y = lambda y: round((y - 300) * 1.75 + 100)
o = []
def rect(x0, y0, x1, y1, fill="none", sw=2, dash=""):
    o.append('<rect x="%d" y="%d" width="%d" height="%d" fill="%s" stroke="currentColor" stroke-width="%s"%s/>' % (
        X(x0), Y(y0), X(x1) - X(x0), Y(y1) - Y(y0), fill, sw, ' stroke-dasharray="%s"' % dash if dash else ""))
def text(x, y, s, size=11.5, bold=False, anchor="start", op=1, dy=0):
    o.append('<text x="%d" y="%d" font-size="%s"%s%s%s fill="currentColor">%s</text>' % (
        X(x), Y(y) + dy, size, ' font-weight="600"' if bold else "", ' text-anchor="%s"' % anchor if anchor != "start" else "",
        ' opacity="%s"' % op if op != 1 else "", s))
def door(x, y, horizontal, fill="var(--clean)", w=9):
    a, b = (X(x - w), X(x + w)) if horizontal else (Y(y - w), Y(y + w))
    if horizontal:
        o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="%s" stroke-width="5"/>' % (a, Y(y), b, Y(y), fill))
        o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="currentColor" stroke-width="1.5"/>' % (a, Y(y), a + 12, Y(y) - 14))
    else:
        o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="%s" stroke-width="5"/>' % (X(x), a, X(x), b, fill))
        o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="currentColor" stroke-width="1.5"/>' % (X(x), a, X(x) + 14, a + 12))
C = "var(--clean)"
o.append('<defs><marker id="ref" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0 L8 4 L0 8 z" fill="currentColor"/></marker></defs>')
# galleries
rect(440, 262, 562, 312, sw=1.5); text(501, 285, "NORTH GALLERY", 11, anchor="middle", op=.7)
rect(292, 399, 342, 521, sw=1.5)
o.append('<text x="%d" y="%d" font-size="11" text-anchor="middle" opacity=".7" fill="currentColor" transform="rotate(-90 %d %d)">WEST GALLERY</text>' % (X(312), Y(460), X(312), Y(460)))
rect(292, 572, 342, 622, sw=1.5); text(317, 597, "MC GALLERY", 10.5, anchor="middle", op=.7, dy=-6); text(317, 597, "mode cleaner", 10, anchor="middle", op=.7, dy=16)
text(300, 290, "OUTSIDE THE BUILDING", 12, True, op=.7)
# building
o.append('<rect x="%d" y="%d" width="%d" height="%d" rx="14" fill="none" stroke="currentColor" stroke-width="3"/>' % (X(342), Y(312), X(760) - X(342), Y(690) - Y(312)))
text(352, 494, "MAIN HALL", 14, True)
# Base Room clean room: one level below, under the path of the towers (tower internals are reached from below)
cross = [(470, 366), (510, 366), (510, 441), (648, 441), (648, 479), (510, 479), (510, 618), (470, 618), (470, 479), (399, 479), (399, 441), (470, 441)]
o.append('<polygon points="%s" fill="var(--clean)" fill-opacity=".55" stroke="currentColor" stroke-width="1.5" stroke-dasharray="6 4"/>' % " ".join("%d,%d" % (X(x), Y(y)) for x, y in cross))
text(517, 340, "BASE ROOM", 11.5, True)
# beam lines and towers
for a, b, c, d in ((490, 312, 490, 597), (342, 460, 627, 460), (342, 597, 490, 597)):
    o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="currentColor" stroke-width="1.2"/>' % (X(a), Y(b), X(c), Y(d)))
for n, x, y in (("NI", 490, 388), ("WI", 420, 460), ("BS", 490, 460), ("SR", 565, 460), ("DT", 627, 460), ("PR", 490, 537), ("IB", 490, 597)):
    o.append('<rect x="%d" y="%d" width="38" height="38" fill="var(--panel)" stroke="currentColor" stroke-width="1.5"/>' % (X(x) - 19, Y(y) - 19))
    text(x, y, n, 11, anchor="middle", dy=4)
# plain rooms
rect(365, 522, 432, 588, sw=1.2); text(398, 558, "EE room", 10.5, anchor="middle", op=.7)
# detection lab + its entrance
rect(588, 388, 735, 430, C); text(596, 404, "DETECTION LAB", 12, True); text(596, 404, "ISO 7", 10.5, op=.75, dy=14)
rect(672, 430, 735, 505, C); text(703, 452, "DET SAS", 11, True, anchor="middle")
door(672, 482, False, "var(--panel)"); door(703, 430, True)
# laser lab
rect(365, 612, 395, 662, C); text(380, 640, "SAS", 11, True, anchor="middle")
rect(395, 612, 545, 662, C); text(405, 630, "LASER LAB (INJ)", 12, True); text(405, 630, "ISO 7", 10.5, op=.75, dy=14)
door(380, 612, True, "var(--panel)", 6); door(395, 650, False, w=6)
# clean-room block
rect(548, 518, 605, 625, C);
# stairs down to the Base Room: treads, and an arrow in the direction of descent
o.append('<rect x="%d" y="%d" width="%d" height="%d" fill="var(--panel)" stroke="currentColor" stroke-width="1.2"/>' % (X(553), Y(523), X(600) - X(553), Y(541) - Y(523)))
for k in range(1, 8):
    o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="currentColor" stroke-width="1"/>' % (X(553 + 47 * k / 8), Y(523), X(553 + 47 * k / 8), Y(541)))
o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="currentColor" stroke-width="1.5" marker-end="url(#ref)"/>' % (X(597), Y(532), X(557), Y(532)))
text(554, 553, "stairs down", 10.5, op=.85); text(554, 553, "to Base Room", 10.5, op=.85, dy=13)
rect(605, 518, 664, 560, C); text(610, 531, "PERSONNEL SAS", 10, True); text(610, 531, "ISO 7", 10.5, op=.75, dy=13)
rect(605, 560, 664, 585, C); text(610, 573, "ASSEMBLY SAS", 10, True); text(610, 573, "ISO 6", 10.5, op=.75, dy=12)
rect(605, 585, 664, 662, C); text(611, 603, "PAYLOAD", 11.5, True); text(611, 603, "ASSEMBLY", 11.5, True, dy=13); text(611, 603, "ISO 7", 10.5, op=.75, dy=26)
# the hood in the centre of the room: the only ISO 5 zone
rect(613, 624, 641, 652, "var(--panel)", 1.5); text(627, 640, "ISO 5", 10.5, True, anchor="middle"); text(627, 640, "hood", 10, op=.75, anchor="middle", dy=12)
rect(548, 625, 605, 662, C); text(554, 640, "MIRROR LAB", 11.5, True); text(554, 640, "ISO 5", 10.5, op=.75, dy=13)
door(664, 540, False, "var(--panel)"); door(605, 540, False); door(652, 560, True, w=6); door(652, 585, True, w=6)
door(605, 607, False, w=7); door(577, 625, True, w=7)
# sensors
D = (("P1", 395, 312, "var(--dp)"), ("P2", 630, 430, "var(--dp)"), ("P3", 648, 512, "var(--dp)"), ("P4", 668, 600, "var(--dp)"), ("P5", 528, 612, "var(--dp)"))
o.append('<g font-family="var(--mono)" font-size="11" font-weight="500" text-anchor="middle">')
for n, x, y, c in D:
    o.append('<path d="M%d %d l15 15 l-15 15 l-15 -15 z" fill="var(--panel)" stroke="%s" stroke-width="2"/><text x="%d" y="%d" fill="%s">%s</text>' % (X(x), Y(y) - 15, c, X(x), Y(y) + 4, c, n))
# access chains: the SAS counter first, then the counters of the rooms entered through it
import math
o.append('</g><defs><marker id="chain" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0 L8 4 L0 8 z" fill="var(--pc)"/></marker></defs>')
def chain(*pts):
    q = [(X(x), Y(y)) for x, y in pts]
    def pull(a, b, r):                                        # point at distance r from a towards b
        d = math.hypot(b[0] - a[0], b[1] - a[1])
        return (a[0] + (b[0] - a[0]) * r / d, a[1] + (b[1] - a[1]) * r / d)
    q[0], q[-1] = pull(q[0], q[1], 15), pull(q[-1], q[-2], 16)
    o.append('<polyline points="%s" fill="none" stroke="var(--pc)" stroke-width="1.6" stroke-dasharray="5 3" marker-end="url(#chain)"/>'
             % " ".join("%.0f,%.0f" % a for a in q))
o.append('<g font-family="var(--mono)" font-size="11" font-weight="500" text-anchor="middle">')
P = (("PC1", 470, 648), ("PC2", 528, 460), ("PC3", 703, 487), ("PC4", 440, 400), ("PC5", 715, 410), ("PC6", 652, 546), ("PC7", 653, 638), ("PC8", 593, 651))
for n, x, y in P:
    o.append('<circle cx="%d" cy="%d" r="13" fill="var(--panel)" stroke="var(--pc)" stroke-width="2"/><text x="%d" y="%d" font-size="10" fill="var(--pc)">%s</text>' % (X(x), Y(y), X(x), Y(y) + 4, n))
o.append('</g>')
o.append('<g font-size="11" fill="var(--dp)">')
for x, y, s in ():
    if s: o.append('<text x="%d" y="%d">%s</text>' % (X(x), Y(y), s))
o.append('</g>')
# legend
lx = 900
o.append('<g font-size="12" fill="currentColor">'
         '<path d="M%d 60 l11 11 l-11 11 l-11 -11 z" fill="var(--panel)" stroke="var(--dp)" stroke-width="2"/><text x="%d" y="75">differential pressure</text><text x="%d" y="90" opacity=".75" font-size="11">room against Main Hall</text>'
         '<circle cx="%d" cy="118" r="10" fill="var(--panel)" stroke="var(--pc)" stroke-width="2"/><text x="%d" y="122">particle counter</text>'
         '<rect x="%d" y="142" width="20" height="16" fill="var(--clean)" stroke="currentColor" stroke-width="1.5"/><text x="%d" y="155">clean room</text>'
         '<line x1="%d" y1="176" x2="%d" y2="196" stroke="currentColor" stroke-width="1.5"/><line x1="%d" y1="176" x2="%d" y2="186" stroke="currentColor" stroke-width="1.5"/><text x="%d" y="191">door</text>'
         '<rect x="%d" y="208" width="20" height="16" fill="var(--clean)" fill-opacity=".55" stroke="currentColor" stroke-width="1.5" stroke-dasharray="4 3"/><text x="%d" y="221">clean room, level below</text></g>'
         % (lx, lx + 20, lx + 20, lx, lx + 20, lx - 10, lx + 20, lx - 6, lx - 6, lx - 6, lx + 11, lx + 20, lx - 10, lx + 20))
rows = (("P1", "outside"), ("P2", "DET Lab"), ("P3", "SAS"), ("P4", "Payload"), ("P5", "Laser Lab"))
o.append('<g font-size="12" fill="currentColor"><text x="%d" y="262" font-weight="600">%s</text><text x="%d" y="280" font-size="11" opacity=".75">against Main Hall</text><text x="%d" y="280" font-size="11" opacity=".75" text-anchor="end">mean</text><text x="%d" y="280" font-size="11" opacity=".75" text-anchor="end">%s</text><text x="%d" y="280" font-size="11" opacity=".75" text-anchor="end">dips</text><text x="%d" y="280" font-size="11" opacity=".75" text-anchor="end">peaks</text>' % (lx - 10, period, lx - 10, lx + 125, lx + 182, "now" if args.end_time else "at end", lx + 220, lx + 262))
for k, (n, r) in enumerate(rows):
    mean_pa, n_dips, n_peaks = pressure(k + 1)
    yy = 300 + 19 * k
    o.append('<text x="%d" y="%d" fill="var(--dp)" font-family="var(--mono)">%s</text><text x="%d" y="%d">%s</text><text x="%d" y="%d" text-anchor="end">%s</text><text x="%d" y="%d" text-anchor="end">%s</text><text x="%d" y="%d" text-anchor="end">%s</text><text x="%d" y="%d" text-anchor="end">%s</text>' % (
        lx - 10, yy, n, lx + 18, yy, r, lx + 125, yy, mean_pa, lx + 182, yy, pressure_now(k + 1), lx + 220, yy, n_dips, lx + 262, yy, n_peaks))
rooms = ("Laser Lab", "Base Room", "DET SAS", "Main Hall", "DET Lab", "SAS", "Payload", "Mirror Lab")
y0 = 420
o.append('<text x="%d" y="%d" font-size="11" opacity=".75">mean particle counts, per size channel</text><text x="%d" y="%d" font-size="11" opacity=".75" text-anchor="end">0.3 \u00b5m</text><text x="%d" y="%d" font-size="11" opacity=".75" text-anchor="end">0.5 \u00b5m</text>'
         % (lx - 10, y0, lx + 160, y0 + 18, lx + 215, y0 + 18))
for k, r in enumerate(rooms):
    y = y0 + 38 + 19 * k
    a03, a05 = count(k + 1, "UM03"), count(k + 1, "UM05")
    o.append('<text x="%d" y="%d" fill="var(--pc)" font-family="var(--mono)">PC%d</text><text x="%d" y="%d">%s</text>' % (lx - 10, y, k + 1, lx + 22, y, r))
    if a03 in ("no flow", "no data"):
        o.append('<text x="%d" y="%d" text-anchor="end" opacity=".75">%s</text>' % (lx + 215, y, a03))
    else:
        o.append('<text x="%d" y="%d" text-anchor="end">%s</text><text x="%d" y="%d" text-anchor="end">%s</text>' % (lx + 160, y, a03, lx + 215, y, a05))
# mobile counters: used or not in the period, and their counts while in use
mob_cfg = cleanwatch.load_mobile(pathlib.Path(__file__).resolve().parent.parent / "config/mobile_counters.csv")
mobile = cleanwatch.mobile_status(Store(args.status_data or args.data), mob_cfg, t0, t1)
y0 = 620
o.append('<text x="%d" y="%d" font-size="11" opacity=".75">mobile counters (tower or hood)</text><text x="%d" y="%d" font-size="11" opacity=".75" text-anchor="end">0.3 \u00b5m</text><text x="%d" y="%d" font-size="11" opacity=".75" text-anchor="end">0.5 \u00b5m</text>'
         % (lx - 10, y0, lx + 160, y0 + 18, lx + 215, y0 + 18))
fmt = lambda v: "\u2013" if v is None else ("%.1f" % v if v < 10 else "{:,.0f}".format(v).replace(",", "\u2009"))
for k, d in enumerate(mobile):
    y = y0 + 38 + 19 * k
    o.append('<text x="%d" y="%d" fill="var(--pc)" font-family="var(--mono)">%s</text><text x="%d" y="%d"%s>%s</text><text x="%d" y="%d" text-anchor="end">%s</text><text x="%d" y="%d" text-anchor="end">%s</text>'
             % (lx - 10, y, d["name"], lx + 30, y, "" if d["used"] else ' opacity=".75"', "used" if d["used"] else "not used" if d["seen"] else "no data",
                lx + 160, y, fmt(d["um03"]), lx + 215, y, fmt(d["um05"])))
o.append('</g>')
svg = ('<svg viewBox="0 0 1175 800" role="img" aria-label="Plan of the Central Building at tower level. The Main Hall holds the seven towers and is the pressure reference. '
       'Under the path of the towers, one level below, lies the Base Room clean room. South-east of the towers is the clean-room block: Central Zone with the stairs down, Personnel SAS, Assembly SAS, Payload Assembly Lab and Mirror Lab. The Laser Lab is south-west, '
       'the Detection Lab north-east. Five differential-pressure sensors and eight particle counters are marked.">\n      ' + "\n      ".join(o) + "\n    </svg>")
p = pathlib.Path(args.out)
s = p.read_text()
a, b = s.index("<svg"), s.index("</svg>") + 6
s = s[:a] + svg + s[b:]

# ---- anomalies of the period, sorted, in place of the notes under the tables
stamp = lambda x: time.strftime("%d %b %H:%M", time.gmtime(x)).lstrip("0")
# minutes when all eight counters read no flow together: a common cause, not one counter failing
all_flow = np.array([col("VAC_PCOUNTERCB_PC%d_FLOW" % j)[week] for j in range(1, 9)]) if len(tm) else np.zeros((8, 0))
together = (all_flow <= 1000).all(axis=0)
import html
import sqlite3
store = Store(args.data)
rooms_cfg = cleanwatch.load_rooms(pathlib.Path(__file__).resolve().parent.parent / "config/cleanrooms.csv")
events = cleanwatch.analyse(store, rooms_cfg, t0, t1, TRAINED)
db = pathlib.Path(args.data) / "cleanroom.sqlite"
if db.exists():                                               # logbook entries already fetched by the watch
    con = cleanwatch.open_db(db)
    cleanwatch.fetch_logbook(con, t0, t1 + cleanwatch.LATER * 86400)   # also the days after: work is often reported later
    cleanwatch.cross_check(events, rooms_cfg, cleanwatch.logbook_items(con, t0, t1))
wx = cleanwatch.weather(Store(args.weather_data or args.data), t0, t1)
cleanwatch.attach_wind(events, wx)
found = cleanwatch.anomalies(events, cleanwatch.hall_from_store(store, t0, t1), cleanwatch.room_levels(store, rooms_cfg, t0 - 86400, t1), rooms_cfg)   # one day more, to see a change on the first day
if together.sum() > 30:
    k = np.flatnonzero(together)
    runs = 1 + int((np.diff(k) > 1).sum())
    found.append((2, float(tm[week][k[0]]), "All eight particle counters read no air flow together for %d min in %d periods, the first on %s UTC. A common cause (rack, readout), not the counters one by one."
                  % (together.sum(), runs, time.strftime("%d %b %H:%M", time.gmtime(tm[week][k[0]])).lstrip("0"))))
for i in range(1, 9):
    if count(i, "UM03") == "no flow":
        found.append((2, t0, "PC%d has no flow: it counted nothing in this period." % i))
# mobile counters against the logbook: the experts report there where they put them
items_all = cleanwatch.logbook_items(con, t0, t1) if db.exists() else []
mentions = cleanwatch.mobile_mentions(items_all, t0, t1)
for d in mobile:
    if d["used"]:
        span = "%s to %s UTC" % (stamp(d["first"]), stamp(d["last"]))
        found.append((3, d["first"], "%s in use, %s (%d min connected). Logbook: %s" % (d["name"], span, d["minutes"], " | ".join(mentions[:3]) + "\u2026")) if mentions
                     else (2, d["first"], "%s in use, %s (%d min connected), but no logbook entry of the period says where it was placed." % (d["name"], span, d["minutes"])))
named = cleanwatch.mobile_mentions(items_all, t0, t1, cleanwatch.MOBILE_ONLY)     # a fixed counter named in an entry is not one
if named and not any(d["used"] for d in mobile):
    found.append((3, t1, "The logbook speaks of a mobile particle counter while none was connected in the period: %s\u2026" % " | ".join(named[:3])))
# fixed counters in instrument error now (flow, laser...): they do not count properly
_end = t1 if (args.end or args.end_time) else time.time()
for d in cleanwatch.counter_states(Store(args.status_data or args.data),
                                   cleanwatch.load_counters(pathlib.Path(__file__).resolve().parent.parent / "config/particle_counters.csv"), t0, _end):
    if d["state"] in ("OK", "no data", "not connected"):
        continue
    first = d["since"] <= max(t0, cleanwatch.STATUS_FROM) + 120
    found.append((2, d["since"], "%s, %s (VAC_PCOUNTER%s_INSTRST): %s, %s %s UTC; it does not count properly.%s" % (
        d["location"], d["name"], d["name"].replace(" ", "_"), d["state"], "already when SuAI started watching it," if first else "since",
        time.strftime("%d %b %H:%M", time.gmtime(d["since"])).lstrip("0"),
        " A flow error usually means the pumping path to the instrument is broken." if "Flow" in d["state"] else "")))
found.sort(key=lambda x: (x[0], x[1]))
label = {1: ("crit", "High"), 2: ("warn", "Medium"), 3: ("note", "Low")}
def topic(text):
    if "door opening" in text:
        return "Doors"
    if "particle rise" in text:
        return "Particle rises without a door opening"
    if any(k in text for k in ("overpressure", "outside pressure", "Main Hall")) and "counters" not in text:
        return "Pressures"
    return "Particle counters"
def li(cls, word, text, tt):
    """One anomaly: severity, its date in its own column (UTC), the text without it (as on the other task pages)."""
    when, text = site.split_when(text, tt if isinstance(tt, (int, float)) else None, t1)
    return '<li style="grid-template-columns:68px 128px 1fr"><span class="sev %s">%s</span><span class="small" style="white-space:nowrap">%s</span><span>%s</span></li>' % (
        cls, word, "<br>".join(html.escape(w) for w in when) or "&ndash;", site.linked(html.escape(text)))
rows = ""
for name in ("Pressures", "Doors", "Particle rises without a door opening", "Particle counters"):
    mine = [f for f in found if topic(f[2]) == name]
    rows += '    <h3>%s <span class="count">%s</span></h3>\n    <ul class="anomalies">\n%s    </ul>\n' % (name, len(mine) or "none", "".join(
        '      %s\n' % li(label[sev][0], label[sev][1], text, tt) for sev, tt, text in mine)
        or '      <li style="grid-template-columns:68px 128px 1fr"><span class="sev note">None</span><span></span><span>Nothing to report.</span></li>\n')
block = '<section class="card" id="anomalies">\n    <h2>Anomalies, %s</h2>\n%s    <p class="small">Dates in UTC: when it happened, "last" for the last time, "since" for a state still present.</p>\n  </section>' % (period, rows)
if 'id="anomalies"' in s:
    a = s.index('<section class="card" id="anomalies">')
else:
    a = s.rindex('<section class="card">', 0, s.index("<h2>What is assumed in this drawing</h2>"))
b = s.index("</section>", a) + len("</section>")
s = s[:a] + block + s[b:]
print(len(found), "anomalies listed")

# ---- the anomalies that are about a reading, as curves (the drawing code of the other task pages)
import site_plans  # noqa: E402
room_of = {r["room"]: r for r in rooms_cfg}
room_name = lambda room: room.split(" (PC6")[0]
size_code = {label: code for code, label in cleanwatch.SIZES}
levels_all = cleanwatch.room_levels(store, rooms_cfg, t0 - 86400, t1)
curves = []
if any(h["negative"] > 0.5 for h in cleanwatch.hall_from_store(store, t0, t1)):
    curves.append(dict(sev=1, t=t1, channel=cleanwatch.HALL, title="Main Hall: pressure against the outside", t0=t0, t1=t1, unit="Pa", scale=cleanwatch.KPA,
                       lines=[(0.0, "outside pressure", "limit")], caption="The hall should stay above the outside pressure."))
latest = {}
for d_, room, v in sorted(levels_all):
    latest[room] = v
for r in rooms_cfg:
    if r["deltap"] != cleanwatch.HALL and latest.get(r["room"], cleanwatch.MIN_LEVEL) < cleanwatch.MIN_LEVEL:
        curves.append(dict(sev=1, t=t1, channel=r["deltap"], title="%s: overpressure against the Main Hall" % room_name(r["room"]), t0=t0 - 86400, t1=t1, unit="Pa", scale=cleanwatch.KPA,
                           lines=[(cleanwatch.MIN_LEVEL, "a clean room is above", "limit")], caption="No overpressure on the last day (daily median %+.0f Pa)." % latest[r["room"]]))
for d_, room, before, after in cleanwatch.level_changes(levels_all):
    if room in room_of:
        curves.append(dict(sev=1, t=d_ * 86400.0, channel=room_of[room]["deltap"], title="%s: overpressure against the Main Hall" % room_name(room), t0=t0 - 86400, t1=t1, unit="Pa", scale=cleanwatch.KPA,
                           spans=[(d_ * 86400.0, (d_ + 1) * 86400.0, "day of the change")], lines=[(before, "day before", "usual"), (after, "that day", "usual")],
                           caption="Daily median from %+.0f to %+.0f Pa on %s." % (before, after, time.strftime("%d %b", time.gmtime(d_ * 86400)).lstrip("0"))))
alone = {}
for e in events:
    r, on = room_of.get(e["room"]), time.strftime("%d %b", time.gmtime(e["start"])).lstrip("0")
    if r is None:
        continue
    if e["kind"] == "particles alone":
        alone.setdefault(e["room"], []).append(e)
        continue
    if e["kind"] == "loss of overpressure":
        pad = max(1800.0, e["end"] - e["start"])
        curves.append(dict(sev=1 if e["particles"] else 2, t=e["start"], key="%s %d" % (r["deltap"], e["start"] // 86400), channel=r["deltap"], title="%s: overpressure lost, %s" % (room_name(e["room"]), on),
                           t0=e["start"] - pad, t1=e["end"] + pad, unit="Pa", scale=cleanwatch.KPA, extreme="min", spans=[(e["start"], e["end"], "lost")], lines=[(e["level"], "hour before", "usual")],
                           caption="Overpressure from %+.0f to %+.0f Pa for %.0f min%s." % (e["level"], e["lowest"], e["seconds"] / 60.0, "; particles rose" if e["particles"] else ", no particle rise")))
    if e["particles"]:                                           # the count that rose, with the dip of the pressure as the shaded stretch
        pc, sizes = next(iter(e["particles"].items()))
        size = "0.5" if "0.5" in sizes else next(iter(sizes))
        ch = "VAC_PCOUNTERCB_%s_%s" % (pc, size_code[size])
        curves.append(dict(sev=1 if e["kind"] == "loss of overpressure" else 2, t=e["start"], key="%s %d" % (ch, e["start"] // 86400), channel=ch,
                           title="%s: particles of %s \u00b5m at %s, %s" % (room_name(e["room"]), size, pc, on), t0=e["start"] - 3600, t1=e["end"] + 3600, unit="counts", extreme="max", after=cleanwatch.AFTER,
                           spans=[(e["start"], max(e["end"], e["start"] + 60), "pressure dip")], lines=[(sizes[size][0], "hour before", "usual")],
                           caption="From %d to %s counts after the %s." % (sizes[size][0], "{:,.0f}".format(sizes[size][1]), "loss of overpressure" if e["kind"] == "loss of overpressure" else "door opening")))
for room, ev in alone.items():                                   # rises with no pressure dip: the largest of each room
    top = max(ev, key=lambda e: max(v[1] for sizes in e["particles"].values() for v in sizes.values()))
    pc, sizes = next(iter(top["particles"].items()))
    size = "0.5" if "0.5" in sizes else next(iter(sizes))
    ch = "VAC_PCOUNTERCB_%s_%s" % (pc, size_code[size])
    curves.append(dict(sev=3, t=top["start"], key=ch + " alone", channel=ch, title="%s: largest particle rise with no pressure dip, %s \u00b5m at %s" % (room_name(room), size, pc),
                       t0=top["start"] - 3600, t1=top["end"] + 3600, unit="counts", extreme="max", spans=[(top["start"], max(top["end"], top["start"] + 60), "rise")],
                       lines=[(sizes[size][0], "hour before", "usual")], caption="From %d to %s counts; %d rises of this kind in the room in the period." % (sizes[size][0], "{:,.0f}".format(sizes[size][1]), len(ev))))
CURVES_CSS = ("<style>:root { --s1:#257de0; --vol:#e9eef3; } :root[data-theme=\"dark\"] { --s1:#338ced; --vol:#223040; } "
              "@media (prefers-color-scheme: dark) { :root:not([data-theme=\"light\"]) { --s1:#338ced; --vol:#223040; } } "
              "#curves .pair { display:grid; grid-template-columns:1fr 1fr; gap:24px; } @media (max-width:820px) { #curves .pair { grid-template-columns:1fr; } }</style>")
card = site_plans.curves_card(curves, lambda chans, a_, b_: site_plans.Data(store, chans, b_, (b_ - a_) / 86400.0), t1 if (args.end or args.end_time) else time.time())
if '<section id="curves">' in s:                                 # the one of the last drawing
    a = s.index('<section id="curves">')
    s = s[:a] + s[s.index("</section>", a) + len("</section>"):]
if card:
    a = s.index("</section>", s.index('<section class="card" id="anomalies">')) + len("</section>")
    s = s[:a] + "\n  " + card.replace('<section id="curves">', '<section id="curves">' + CURVES_CSS, 1) + s[a:]
print(len(curves), "anomalies with a curve")

# ---- status tables: sensors OK or not, counters running or not, acquisition settings and their changes
st_names = (["VAC_DELTAP%d_ST" % i for i in range(1, 6)]
            + ["VAC_PCOUNTERCB_PC%d_%s" % (i, c) for i in range(1, 9) for c in ("COMST", "FLOW", "SAMPLING", "HOLDING")])
sm = Store(args.status_data or args.data).read_minutes(st_names, t0, t1)
st_t = np.asarray(sm["t"], float)
scol = lambda n, key="mean": sm[key][:, st_names.index(n)] if len(st_t) else np.array([])
if args.status_archive:                                       # the days before the supervisor followed these channels
    from suai import leakwatch as _lw
    _t, _n, _mean, _lo, _hi = _lw.load_archive(args.status_archive)
    _k = (_t >= t0) & (_t < t1)
    _cols = {"mean": _mean, "min": _lo, "max": _hi}
    _own = scol
    def scol(n, key="mean"):
        y = _own(n, key)
        if n in _n and not np.isfinite(y).any():
            global st_t
            st_t = _t[_k]
            return _cols[key][_k, _n.index(n)]
        return y
pill = lambda kind, text: '<span class="sev %s wide">%s</span>' % (kind, text)


def sensor_status(i):
    """OK when the sensor reported its OK flag (status 1) for the whole period."""
    y = scol("VAC_DELTAP%d_ST" % i, "min")
    hi = scol("VAC_DELTAP%d_ST" % i, "max")
    ok = np.isfinite(y)
    if not ok.any():
        return pill("note", "no data"), ""
    bad = ok & ((y != 1) | (hi != 1))
    if not bad.any():
        return pill("good", "OK"), ""
    return pill("crit", "not OK"), "status other than OK for %d min, first on %s UTC" % (bad.sum(), stamp(st_t[bad][0]))


# ---- particle counters, rack by rack. The rack (control module M3) starts all its counters together for ACQTIME s
# every ACQTIME + TIMEINTER s and overrides the settings of the single counters: the acquisitions are planned at the
# level of the rack, and each counter is judged on the cycles the rack actually ran (suai.cleanwatch.rack_state).
STATIONS = (("CB", "Central Building", range(1, 9)), ("NE", "North End", (3, 4)), ("WE", "West End", (3, 4)), ("1500W", "1500 W building", (1, 2, 3, 4)))
PC_ROOM = {(r.split(";")[0], int(r.split(";")[1])): r.split(";")[2].strip() for r in
           (pathlib.Path(__file__).resolve().parent.parent / "config/particle_counters.csv").read_text().splitlines()[2:] if r.strip()}
pc_names = [n for st, _, pcs in STATIONS for n in
            ["VAC_PCOUNTER%s_PC%d_%s" % (st, i, x) for i in pcs for x in ("ST", "INSTRST", "COMST")] +
            ["VAC_PCOUNTER%s_%s" % (st, x) for x in ("M3_ACQTIME", "M3_TIMEINTER", "M3_PUMPST", "M3_COMST", "RackStatus")]]
if args.counter_archive:
    from suai import leakwatch  # noqa: E402
    at, an, amean, alo, ahi = leakwatch.load_archive(args.counter_archive)
    keep = (at >= t0) & (at < t1)
    pc_t = at[keep]
    pick = lambda arr: np.column_stack([arr[keep, an.index(n)] if n in an else np.full(keep.sum(), np.nan) for n in pc_names])
    pc_m = {"mean": pick(amean), "min": pick(alo), "max": pick(ahi)}
else:
    got = Store(args.status_data or args.data).read_minutes(pc_names, t0, t1)
    pc_t, pc_m = np.asarray(got["t"], float), got
pcc = lambda n, key="mean": pc_m[key][:, pc_names.index(n)] if len(pc_t) else np.array([])


def rack(st, pcs):
    """Programme, planned and run acquisitions of the rack, how each counter followed them, interruptions."""
    acq, inter = pcc("VAC_PCOUNTER%s_M3_ACQTIME" % st, "max"), pcc("VAC_PCOUNTER%s_M3_TIMEINTER" % st, "max")
    pmin, pmax = pcc("VAC_PCOUNTER%s_M3_PUMPST" % st, "min"), pcc("VAC_PCOUNTER%s_M3_PUMPST" % st, "max")
    if not len(pc_t) or not np.isfinite(pmax).any():
        return None
    cycles = cleanwatch.rack_cycles(pc_t, pmin, pmax)
    values = cleanwatch.programme_values(acq, inter)
    with np.errstate(invalid="ignore"):
        silent = np.isfinite(pmax) & (pmax >= cleanwatch.NOT_ANSWERING)
    r = {"programme": values[0] if values else None, "values": values, "cycles": cycles,
         "planned": cleanwatch.planned_cycles(acq, inter, np.isfinite(pmax)), "silent": int(silent.sum()),
         "silent_from": float(pc_t[silent][0]) if silent.any() else None, "counters": {}}
    for i in pcs:
        stc = pcc("VAC_PCOUNTER%s_PC%d_ST" % (st, i), "max")
        r["counters"][i] = cleanwatch.counter_cycles(cycles, pc_t, stc, pcc("VAC_PCOUNTER%s_PC%d_INSTRST" % (st, i), "min")) if np.isfinite(stc).any() else None
    rk = pcc("VAC_PCOUNTER%s_RackStatus" % st)
    r["rack_ok"] = 100.0 * (np.abs(rk[np.isfinite(rk)]) < 0.5).mean() if np.isfinite(rk).any() else float("nan")
    m3 = pcc("VAC_PCOUNTER%s_M3_COMST" % st)
    r["m3_ok"] = 100.0 * (m3[np.isfinite(m3)] < 0.5).mean() if np.isfinite(m3).any() else float("nan")
    return r


def judge(done, planned):
    if planned < 1:
        return "–", pill("note", "no programme")
    pct = min(100.0, 100.0 * done / planned)
    return "%.0f %%" % pct, pill("good", "as planned") if pct >= 95 else pill("warn", "partly") if pct >= 50 else pill("crit", "not as planned")


def rack_row(label, r, n):
    """The row of the rack: its programme, acquisitions planned by it and run."""
    if r is None:
        return '<tr class="rack"><th>%s</th><td>rack, %d counters</td><td>%s</td><td class="num">–</td><td class="num">–</td><td></td><td class="small">no data from the control module</td></tr>\n' % (label, n, pill("note", "no data"))
    share, state = judge(len(r["cycles"]), r["planned"])
    notes = []
    if r["silent"]:
        notes.append("control module not answering for %d min, from %s UTC" % (r["silent"], stamp(r["silent_from"])))
    if r["rack_ok"] < 99:
        notes.append("rack status normal %.1f %% of the period" % r["rack_ok"])
    if r["m3_ok"] < 99:
        notes.append("control module communication normal %.0f %% of the period" % r["m3_ok"])
    if len(r["values"]) > 1:
        notes.append("programme changed in the period (%s)" % ", ".join(cleanwatch.every(v) for v in r["values"][:3]))
    prog = cleanwatch.every(r["programme"]) if r["programme"] else "no programme"
    return ('<tr class="rack"><th>%s</th><td>rack, %d counters: <b>%s</b></td><td class="num">%.0f</td><td class="num">%d</td><td>%s <span class="small" style="display:block">%s</span></td><td class="small">%s</td></tr>\n'
            % (label, n, prog, r["planned"], len(r["cycles"]), state, share, "; ".join(notes)))


_PC_STATE = {}


def pc_state(st, i):
    """The instrument status of a counter at the end of the period: (error text or None, since)."""
    if not _PC_STATE:
        cfg = cleanwatch.load_counters(pathlib.Path(__file__).resolve().parent.parent / "config/particle_counters.csv")
        end = t1 if (args.end or args.end_time) else time.time()   # the state at the end of the period
        for d in cleanwatch.counter_states(Store(args.status_data or args.data), cfg, t0, end):   # since: start of the present state
            _PC_STATE[d["name"]] = d
    d = _PC_STATE.get("%s PC%d" % (st, i))
    if not d or d["state"] in ("OK", "no data", "not connected"):
        return None, None
    return d["state"], d["since"]


def counter_row(st, i, r):
    """A counter: the cycles of its rack it followed without an instrument error."""
    c = r["counters"].get(i) if r else None
    head = '<tr><td><span class="tag pc">PC%d</span></td><td>%s</td>' % (i, PC_ROOM.get((st, i), ""))
    if c is None:
        return head + '<td class="num">–</td><td class="num">–</td><td>%s</td><td class="small">no data in this period</td></tr>\n' % pill("note", "no data")
    good, bad, missed, extra = c
    run = len(r["cycles"])
    share, state = judge(good, run)
    notes = []
    com = pcc("VAC_PCOUNTER%s_PC%d_COMST" % (st, i), "max")
    if np.isfinite(com).any() and (com[np.isfinite(com)] == 0).mean() < 0.99:
        notes.append("connected %.0f %% of the period" % (100.0 * (com[np.isfinite(com)] == 0).mean()))
    err, since = pc_state(st, i)
    if err:                                                     # the counter does not count properly: a warning
        state = pill("crit", err)
        notes.insert(0, "<b>%s %s %s UTC</b>%s" % (err, "already when SuAI started watching it," if since <= max(t0, cleanwatch.STATUS_FROM) + 120
                                                    else "since", stamp(since), ": the pumping path to the instrument is probably broken"
                                                       if "Flow" in err else ""))
    if bad:
        notes.append("%d cycle%s with an instrument error" % (bad, "s" if bad > 1 else ""))
    if missed:
        notes.append("not sampling in %d cycle%s of the rack" % (missed, "s" if missed > 1 else ""))
    if extra > 30:
        notes.append("in sampling %d min outside the cycles of the rack: it does not stop with the rack" % extra)
    return head + '<td class="num">%d</td><td class="num">%d</td><td>%s <span class="small" style="display:block">%s</span></td><td class="small">%s</td></tr>\n' % (run, good, state, share, "; ".join(notes))


dp_rooms = ("outside the building", "Detection Lab", "Personnel SAS, clean-room entry", "Payload Assembly Lab", "Laser Lab (injection)")
pc_rooms = ("Laser Lab (injection)", "Base Room, under the towers", "Detection SAS", "Main Hall", "Detection Lab", "SAS", "Payload Assembly Lab", "Mirror Lab")
dp_rows = "".join('          <tr><td><span class="tag dp">P%d</span></td><td>%s</td><td>%s</td><td class="small">%s</td></tr>\n'
                  % ((i, dp_rooms[i - 1]) + sensor_status(i)) for i in range(1, 6))
pc_rows = ""
for st, label, pcs in STATIONS:
    r = rack(st, pcs)
    pc_rows += rack_row(label, r, len(pcs)) + "".join(counter_row(st, i, r) for i in pcs)


def lone_counter(st, label, where):
    """The row of a counter that has no rack programme (1500 N clean room: one counter read alone): how long its
    link was normal in the period, from its rack status. It is mailed when it stops communicating, so it has its row."""
    got = Store(args.status_data or args.data).read_minutes(["VAC_PCOUNTER%s_RackStatus" % st], t0, t1)
    rk = np.asarray(got["mean"], float)[:, 0] if len(got["t"]) else np.array([])
    seen = np.isfinite(rk)
    if not seen.any():
        return '<tr class="rack"><th>%s</th><td>%s</td><td class="num">–</td><td class="num">–</td><td>%s</td><td class="small">no data from the counter</td></tr>\n' % (label, where, pill("note", "no data"))
    bad = seen & (np.abs(rk) >= 0.5)
    total = max(1.0, (t1 - t0) / 60.0)                           # a minute without any reading is not a normal one
    good = float((seen & ~bad).sum())
    ok = min(100.0, 100.0 * good / total)
    tt = np.asarray(got["t"], float)
    note = "not communicating or without data for %s%s" % (statuswatch._dur(60.0 * (total - good)),
                                                           ", first on %s UTC" % stamp(tt[bad][0]) if bad.any() else "") if ok < 99 else ""
    return '<tr class="rack"><th>%s</th><td>%s</td><td class="num">–</td><td class="num">–</td><td>%s <span class="small" style="display:block">link normal %.0f %%</span></td><td class="small">%s</td></tr>\n' % (
        label, where, pill("good", "communicating") if ok >= 99 else pill("warn", "partly") if ok >= 50 else pill("crit", "not communicating"), ok, note)


pc_rows += lone_counter("1500N", "1500 N building", "one counter, 1500 N clean room: read alone, no rack programme")
tables = '''<div class="tables">
    <section class="card">
      <h2>Differential-pressure sensors</h2>
      <div class="scroll">
      <table>
        <thead><tr><th>Sensor</th><th>Main Hall against</th><th>Status</th><th></th></tr></thead>
        <tbody>
%s        </tbody>
      </table>
      </div>
    </section>

    <section class="card" style="grid-column:1/-1">
      <h2>Particle counters, rack by rack</h2>
      <p class="small">The rack of each building starts all its counters together for a set time, then waits: its programme overrides the settings of the single counters. A rack row compares the acquisitions its programme plans in the period with those it ran; each counter row, the cycles the rack ran with those in which the counter sampled without an instrument error.</p>
      <div class="scroll">
      <table>
        <thead><tr><th>Rack / counter</th><th>Programme / location</th><th class="num">Planned</th><th class="num">Done</th><th>Result</th><th></th></tr></thead>
        <tbody>
%s        </tbody>
      </table>
      </div>
    </section>
  </div>

  ''' % (dp_rows, pc_rows)
# weather of the period and what it did to the hall pressure
if wx is not None:
    k1 = names.index("VAC_DELTAP1_PRESSURE")
    by_speed, by_dir = cleanwatch.hall_by_wind(tm[week], m["mean"][week, k1] * 1000, m["min"][week, k1] * 1000, m["max"][week, k1] * 1000, wx)
    pa = lambda v: "0 Pa" if abs(v) < 0.5 else ("%+.0f Pa" % v).replace("-", "\u2212")
    row = lambda r: "          <tr><td>%s</td><td class=\"num\">%d</td><td class=\"num\">%s</td><td class=\"num\">%.0f Pa</td></tr>\n" % (r[0], r[1], pa(r[2]), r[3])
    strong = int((wx["wind"] >= cleanwatch.WIND_STRONG).sum() / 60)
    head = "Temperature %.0f to %.0f \u00b0C (mean %.0f). Wind: mean %.0f km/h, strongest gust %.0f km/h, %d h at %d km/h or more." % (
        round(np.nanmin(wx["temp"])) + 0.0, round(np.nanmax(wx["temp"])) + 0.0, np.nanmean(wx["temp"]), np.nanmean(wx["wind"]), np.nanmax(wx["gust"]), strong, cleanwatch.WIND_STRONG)
    if np.isfinite(wx["hum"]).any():
        lo5, hi95 = np.nanpercentile(wx["hum"], [5, 95])          # the sensor has dropouts: not the extremes
        head += " Humidity mostly %.0f to %.0f %% (median %.0f, %s)." % (lo5, hi95, np.nanmedian(wx["hum"]), wx["hum_source"])
    weather_card = '''<section class="card" id="weather">
    <h2>Outside weather and the Main Hall pressure, %s</h2>
    <p>%s</p>
    <div class="tables">
      <div class="scroll"><table>
        <thead><tr><th>Wind speed</th><th class="num">Hours</th><th class="num">P1, hall \u2212 outside</th><th class="num">P1 swing in a minute</th></tr></thead>
        <tbody>
%s        </tbody>
      </table></div>
      <div class="scroll"><table>
        <thead><tr><th>Wind from (10 km/h and more)</th><th class="num">Hours</th><th class="num">P1, hall \u2212 outside</th><th class="num">P1 swing in a minute</th></tr></thead>
        <tbody>
%s        </tbody>
      </table></div>
    </div>
    <p class="small">Medians of hourly values. The swing is the difference between the highest and the lowest reading within a minute. Weather from the central station, taken from the archive.</p>
  </section>

  ''' % (period, head, "".join(row(r) for r in by_speed), "".join(row(r) for r in by_dir))
else:
    weather_card = ""
a, b = s.index('<div class="tables">'), s.index('<section class="card" id="anomalies">')
if 'id="weather"' in s:
    b = s.index('<section class="card" id="weather">')
    b2 = s.index('<section class="card" id="anomalies">')
    s = s[:b] + s[b2:]
    b = s.index('<section class="card" id="anomalies">')
s = s[:a] + tables + weather_card + s[b:]
a, b = s.index("Pressures a"), s.index("</figcaption>")
s = s[:a] + "Pressures and particle counts are means over %s; a counter is only counted while it has flow. Particle counts are per size channel, not cumulative: the 0.3 \u00b5m figure does not include the larger particles. A dip is a downward excursion of the pressure from its level of the hour before, as a door opening makes; a peak is an upward one. Only those larger than the size trained for each sensor are counted." % period + s[b:]
# title of the card on the landing page, and the state time and period first in the lead, as on the other task pages
s = re.sub(r"<title>[^<]*</title>", "<title>Clean rooms</title>", s, count=1)
s = re.sub(r"<h1>[^<]*</h1>", "<h1>Clean rooms</h1>", s, count=1)
s = re.sub(r'<p class="lead">(?:State on [^.]*\. )?', '<p class="lead">State on %s UTC; anomalies of the period %s. ' % (
    time.strftime("%d %b %H:%M", time.gmtime(t1)).lstrip("0"), period), s, count=1)
p.write_text(s)
print("plan written for", period)
