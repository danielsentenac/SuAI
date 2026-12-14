"""Draws the simplified Central Building plan (level 1) into reports/cb_cleanrooms/index.html.
Positions are read off EGO-DWG-INF-AdV-016 (plan image 1500 px wide) and scaled."""
import argparse
import calendar
import pathlib
import sys
import time

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from suai import cleanwatch  # noqa: E402
from suai.store import Store  # noqa: E402

ap = argparse.ArgumentParser(description="Clean-room plan with the pressures and particle counts of one period (default: the last 7 full days).")
ap.add_argument("--data", default="/var/lib/suai", help="store with the per-minute values")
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
rect(588, 388, 735, 430, C); text(596, 404, "DETECTION LAB", 12, True)
rect(672, 430, 735, 505, C); text(703, 452, "DET SAS", 11, True, anchor="middle")
door(672, 482, False, "var(--panel)"); door(703, 430, True)
# laser lab
rect(365, 612, 395, 662, C); text(380, 640, "SAS", 11, True, anchor="middle")
rect(395, 612, 545, 662, C); text(405, 630, "LASER LAB (INJ)", 12, True); text(405, 630, "class 100,000", 10.5, op=.75, dy=14)
door(380, 612, True, "var(--panel)", 6); door(395, 650, False, w=6)
# clean-room block
rect(548, 518, 605, 625, C);
# stairs down to the Base Room: treads, and an arrow in the direction of descent
o.append('<rect x="%d" y="%d" width="%d" height="%d" fill="var(--panel)" stroke="currentColor" stroke-width="1.2"/>' % (X(553), Y(523), X(600) - X(553), Y(541) - Y(523)))
for k in range(1, 8):
    o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="currentColor" stroke-width="1"/>' % (X(553 + 47 * k / 8), Y(523), X(553 + 47 * k / 8), Y(541)))
o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="currentColor" stroke-width="1.5" marker-end="url(#ref)"/>' % (X(597), Y(532), X(557), Y(532)))
text(554, 553, "stairs down", 10.5, op=.85); text(554, 553, "to Base Room", 10.5, op=.85, dy=13)
rect(605, 518, 664, 560, C); text(610, 531, "PERSONNEL SAS", 10, True); text(610, 531, "10,000", 10.5, op=.75, dy=13)
rect(605, 560, 664, 585, C); text(610, 573, "ASSEMBLY SAS", 10, True); text(610, 573, "1,000", 10.5, op=.75, dy=12)
rect(605, 585, 664, 662, C); text(611, 603, "PAYLOAD", 11.5, True); text(611, 603, "ASSEMBLY", 11.5, True, dy=13); text(611, 603, "class 100", 10.5, op=.75, dy=26)
rect(548, 625, 605, 662, C); text(554, 640, "MIRROR LAB", 11.5, True); text(554, 640, "10,000", 10.5, op=.75, dy=13)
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
P = (("PC1", 470, 648), ("PC2", 528, 460), ("PC3", 703, 487), ("PC4", 440, 400), ("PC5", 715, 410), ("PC6", 652, 546), ("PC7", 645, 645), ("PC8", 593, 651))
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
o.append('<text x="%d" y="%d" font-size="11" opacity=".75">mean particle counts</text><text x="%d" y="%d" font-size="11" opacity=".75" text-anchor="end">\u2265 0.3 \u00b5m</text><text x="%d" y="%d" font-size="11" opacity=".75" text-anchor="end">\u2265 0.5 \u00b5m</text>'
         % (lx - 10, y0, lx + 160, y0 + 18, lx + 215, y0 + 18))
for k, r in enumerate(rooms):
    y = y0 + 38 + 19 * k
    a03, a05 = count(k + 1, "UM03"), count(k + 1, "UM05")
    o.append('<text x="%d" y="%d" fill="var(--pc)" font-family="var(--mono)">PC%d</text><text x="%d" y="%d">%s</text>' % (lx - 10, y, k + 1, lx + 22, y, r))
    if a03 in ("no flow", "no data"):
        o.append('<text x="%d" y="%d" text-anchor="end" opacity=".75">%s</text>' % (lx + 215, y, a03))
    else:
        o.append('<text x="%d" y="%d" text-anchor="end">%s</text><text x="%d" y="%d" text-anchor="end">%s</text>' % (lx + 160, y, a03, lx + 215, y, a05))
o.append('</g>')
svg = ('<svg viewBox="0 0 1140 800" role="img" aria-label="Plan of the Central Building at tower level. The Main Hall holds the seven towers and is the pressure reference. '
       'Under the path of the towers, one level below, lies the Base Room clean room. South-east of the towers is the clean-room block: Central Zone with the stairs down, Personnel SAS, Assembly SAS, Payload Assembly Lab and Mirror Lab. The Laser Lab is south-west, '
       'the Detection Lab north-east. Five differential-pressure sensors and eight particle counters are marked.">\n      ' + "\n      ".join(o) + "\n    </svg>")
p = pathlib.Path(args.out)
s = p.read_text()
a, b = s.index("<svg"), s.index("</svg>") + 6
s = s[:a] + svg + s[b:]

# ---- anomalies of the period, sorted, in place of the notes under the tables
import html
import sqlite3
store = Store(args.data)
rooms_cfg = cleanwatch.load_rooms(pathlib.Path(__file__).resolve().parent.parent / "config/cleanrooms.csv")
events = cleanwatch.analyse(store, rooms_cfg, t0, t1, TRAINED)
db = pathlib.Path(args.data) / "cleanroom.sqlite"
if db.exists():                                               # logbook entries already fetched by the watch
    con = cleanwatch.open_db(db)
    cleanwatch.cross_check(events, rooms_cfg, cleanwatch.logbook_items(con, t0, t1))
found = cleanwatch.anomalies(events, cleanwatch.hall_from_store(store, t0, t1), cleanwatch.room_levels(store, rooms_cfg, t0 - 86400, t1), rooms_cfg)   # one day more, to see a change on the first day
for i in range(1, 9):
    if count(i, "UM03") == "no flow":
        found.append((2, t0, "PC%d has no flow: it counted nothing in this period." % i))
found.sort(key=lambda x: (x[0], x[1]))
label = {1: ("crit", "High"), 2: ("warn", "Medium"), 3: ("note", "Low")}
rows = "".join('      <li><span class="sev %s">%s</span><span>%s</span></li>\n' % (label[sev][0], label[sev][1], html.escape(text)) for sev, _, text in found)
block = ('<section class="card" id="anomalies">\n    <h2>Anomalies, %s</h2>\n' % period
         + ('    <ul class="anomalies">\n%s    </ul>\n' % rows if found else '    <p>None found in this period.</p>\n') + '  </section>')
if 'id="anomalies"' in s:
    a = s.index('<section class="card" id="anomalies">')
else:
    a = s.rindex('<section class="card">', 0, s.index("<h2>What is assumed in this drawing</h2>"))
b = s.index("</section>", a) + len("</section>")
s = s[:a] + block + s[b:]
print(len(found), "anomalies listed")
a, b = s.index("Pressures a"), s.index("</figcaption>")
s = s[:a] + "Pressures and particle counts are means over %s; a counter is only counted while it has flow. A dip is a downward excursion of the pressure from its level of the hour before, as a door opening makes; a peak is an upward one. Only those larger than the size trained for each sensor are counted." % period + s[b:]
p.write_text(s)
print("plan written for", period)
