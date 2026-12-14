"""Draws the simplified Central Building plan (level 1) into reports/cb_cleanrooms/index.html.
Positions are read off EGO-DWG-INF-AdV-016 (plan image 1500 px wide) and scaled."""
import argparse
import calendar
import pathlib
import sys
import time

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from suai import cleanwatch, site  # noqa: E402
from suai.store import Store  # noqa: E402

ap = argparse.ArgumentParser(description="Clean-room plan with the pressures and particle counts of one period (default: the last 7 full days).")
ap.add_argument("--data", default="/var/lib/suai", help="store with the per-minute values")
ap.add_argument("--status-data", help="store holding the status and acquisition-setting channels, if not the same")
ap.add_argument("--weather-data", help="store holding the weather channels (taken from the archive), if not the same")
ap.add_argument("--end", help="first day after the period, YYYY-MM-DD (default: today, UTC)")
ap.add_argument("--days", type=int, default=7)
ap.add_argument("--out", default=str(pathlib.Path(__file__).resolve().parent.parent / "reports/cb_cleanrooms/index.html"))
args = ap.parse_args()
t1 = calendar.timegm(time.strptime(args.end, "%Y-%m-%d")) if args.end else time.time() // 86400 * 86400
t0 = t1 - args.days * 86400
day = lambda t: time.strftime("%d %b %Y", time.gmtime(t)).lstrip("0")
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
o.append('<g font-size="12" fill="currentColor"><text x="%d" y="262" font-weight="600">%s</text><text x="%d" y="280" font-size="11" opacity=".75">against Main Hall</text><text x="%d" y="280" font-size="11" opacity=".75" text-anchor="end">mean</text><text x="%d" y="280" font-size="11" opacity=".75" text-anchor="end">dips</text><text x="%d" y="280" font-size="11" opacity=".75" text-anchor="end">peaks</text>' % (lx - 10, period, lx - 10, lx + 140, lx + 178, lx + 218))
for k, (n, r) in enumerate(rows):
    mean_pa, n_dips, n_peaks = pressure(k + 1)
    yy = 300 + 19 * k
    o.append('<text x="%d" y="%d" fill="var(--dp)" font-family="var(--mono)">%s</text><text x="%d" y="%d">%s</text><text x="%d" y="%d" text-anchor="end">%s</text><text x="%d" y="%d" text-anchor="end">%s</text><text x="%d" y="%d" text-anchor="end">%s</text>' % (
        lx - 10, yy, n, lx + 18, yy, r, lx + 140, yy, mean_pa, lx + 178, yy, n_dips, lx + 218, yy, n_peaks))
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
svg = ('<svg viewBox="0 0 1140 800" role="img" aria-label="Plan of the Central Building at tower level. The Main Hall holds the seven towers and is the pressure reference. '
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
if mentions and not any(d["used"] for d in mobile):
    found.append((3, t0, "The logbook speaks of a particle counter while no mobile counter was connected: %s\u2026" % " | ".join(mentions[:3])))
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
rows = ""
for name in ("Pressures", "Doors", "Particle rises without a door opening", "Particle counters"):
    mine = [f for f in found if topic(f[2]) == name]
    rows += '    <h3>%s <span class="count">%s</span></h3>\n    <ul class="anomalies">\n%s    </ul>\n' % (name, len(mine) or "none", "".join(
        '      <li><span class="sev %s">%s</span><span>%s</span></li>\n' % (label[sev][0], label[sev][1], site.linked(html.escape(text))) for sev, _, text in mine)
        or '      <li><span class="sev note">None</span><span>Nothing to report.</span></li>\n')
block = '<section class="card" id="anomalies">\n    <h2>Anomalies, %s</h2>\n%s  </section>' % (period, rows)
if 'id="anomalies"' in s:
    a = s.index('<section class="card" id="anomalies">')
else:
    a = s.rindex('<section class="card">', 0, s.index("<h2>What is assumed in this drawing</h2>"))
b = s.index("</section>", a) + len("</section>")
s = s[:a] + block + s[b:]
print(len(found), "anomalies listed")

# ---- status tables: sensors OK or not, counters running or not, acquisition settings and their changes
st_names = (["VAC_DELTAP%d_ST" % i for i in range(1, 6)]
            + ["VAC_PCOUNTERCB_PC%d_%s" % (i, c) for i in range(1, 9) for c in ("COMST", "FLOW", "SAMPLING", "HOLDING")])
sm = Store(args.status_data or args.data).read_minutes(st_names, t0, t1)
st_t = np.asarray(sm["t"], float)
scol = lambda n, key="mean": sm[key][:, st_names.index(n)] if len(st_t) else np.array([])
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


def counter_status(i):
    """Connected = communication status 0; running = air flow present (above 1000 in the counter's unit)."""
    com = scol("VAC_PCOUNTERCB_PC%d_COMST" % i, "max")
    flow = col("VAC_PCOUNTERCB_PC%d_FLOW" % i)[week] if len(tm) else np.array([])
    seen, flowing = np.isfinite(com), np.isfinite(flow)
    if not seen.any() and not flowing.any():
        return pill("crit", "not connected"), "no data in this period"
    connected = 100.0 * (com[seen] == 0).mean() if seen.any() else 100.0
    if connected < 50:
        return pill("crit", "not connected"), "connected %.0f %% of the period" % connected
    if not flowing.any():
        return pill("warn", "not running"), "no flow reading in this period"
    share = 100.0 * (flow[flowing] > 1000).mean()
    if share >= 99:
        return pill("good", "normal running"), ""
    if share < 50:
        return pill("warn", "not running"), "air flow present %.0f %% of the period" % share   # most of the time stopped
    stopped = flowing & (flow <= 1000)
    alone = (stopped & ~together).sum()
    return pill("warn", "running %.0f %%" % share), ("no air flow for %d min, all counters together" % stopped.sum() if alone <= 5      # a minute at the edges is not "alone"
                                                     else "no air flow for %d min, %d of them alone" % (stopped.sum(), alone))


def settings(i):
    """Sampling and holding time (s) at the end of the period, and every change during it."""
    out, changes = [], []
    for label, c in (("sampling", "SAMPLING"), ("holding", "HOLDING")):
        y = scol("VAC_PCOUNTERCB_PC%d_%s" % (i, c), "max")
        ok = np.isfinite(y)
        if not ok.any():
            out.append("%s no data" % label)
            continue
        v, tt = y[ok], st_t[ok]
        out.append("%s %d s" % (label, v[-1]))
        for k in np.flatnonzero(np.diff(v) != 0):
            changes.append((tt[k + 1], "%s %d \u2192 %d s on %s UTC" % (label, v[k], v[k + 1], stamp(tt[k + 1]))))
    return ", ".join(out), "; ".join(text for _, text in sorted(changes)) or "no change"


dp_rooms = ("outside the building", "Detection Lab", "Personnel SAS, clean-room entry", "Payload Assembly Lab", "Laser Lab (injection)")
pc_rooms = ("Laser Lab (injection)", "Base Room, under the towers", "Detection SAS", "Main Hall", "Detection Lab", "SAS", "Payload Assembly Lab", "Mirror Lab")
dp_rows = "".join('          <tr><td><span class="tag dp">P%d</span></td><td>%s</td><td>%s</td><td class="small">%s</td></tr>\n'
                  % ((i, dp_rooms[i - 1]) + sensor_status(i)) for i in range(1, 6))
pc_rows = "".join('          <tr><td><span class="tag pc">PC%d</span></td><td>%s</td><td>%s<div class="small">%s</div></td><td>%s</td><td class="small">%s</td></tr>\n'
                  % ((i, pc_rooms[i - 1]) + counter_status(i) + settings(i)) for i in range(1, 9))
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

    <section class="card">
      <h2>Particle counters</h2>
      <div class="scroll">
      <table>
        <thead><tr><th>Counter</th><th>Location</th><th>Status</th><th>Acquisition</th><th>Changes in the period</th></tr></thead>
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
    pa = lambda v: ("%+.0f Pa" % v).replace("-", "\u2212")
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
p.write_text(s)
print("plan written for", period)
