"""The anomalies drawn as curves on the task pages (tools/site_plans.py)."""
import pathlib
import sys

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
import site_plans as sp  # noqa: E402

T0 = 1798000000.0


def series(n=600):
    t = T0 + 60.0 * np.arange(n)
    y = np.full(n, 100.0)
    y[300:340] = np.linspace(100, 43, 40)             # a discharge
    y[340:420] = np.linspace(43, 100, 80)
    return t, y


def spec(**more):
    t, y = series()
    return dict(dict(sev=1, t=t[300], title="UPS: battery charge", t0=t[0], t1=t[-1], unit="%", series=(t, y, y, y)), **more)


def test_curve_names_the_lowest_point_of_the_stretch():
    t, y = series()
    out = sp.curve(spec(extreme="min", spans=[(t[300], t[340], "on battery")], lines=[(40.0, "battery low mail at", "usual")]), t, y, y, y)
    assert "<svg" in out and "lowest 43 %" in out and "on battery" in out and "battery low mail at 40 %" in out
    assert "<title>" in out                              # values under the pointer
    assert "lowest 43 %, " + sp.hour_stamp(t[339]) in out    # the minute it was read, not the middle of a part of the window


def test_curve_without_reading_is_left_out():
    t, y = series()
    assert sp.curve(spec(), t, np.full(len(t), np.nan), y, y) == ""
    assert sp.curves_card([spec(series=(t, np.full(len(t), np.nan), y, y))], None, t[-1]) == ""
    assert sp.curves_card([], None, t[-1]) == ""


def test_spike_outside_the_anomaly_leaves_the_scale_and_is_named():
    t, y = series()
    y = np.full(len(t), 21.0) + 0.1 * np.sin(np.arange(len(t)) / 9.0)
    hi = y.copy()
    hi[500] = 13507.0                                    # one wrong reading
    out = sp.curve(dict(t0=t[0], t1=t[-1], unit="%RH", band=(19.0, 23.0, "setpoint")), t, y, y, hi)
    assert "off the scale: up to 13507 %RH" in out and ">10000<" not in out


def test_two_anomalies_of_one_channel_are_one_figure_and_the_page_is_capped():
    t, y = series()
    a = spec(channel="INF_X_UBCL", spans=[(t[300], t[340], "on battery")])
    b = spec(channel="INF_X_UBCL", spans=[(t[500], t[520], "on battery")], t=t[500])
    card = sp.curves_card([a, b], None, t[-1])
    assert card.count("<figure>") == 1 and "2 stretches in this window" in card
    assert card.count(">on battery<") == 1               # the word once, not on each stretch
    many = [spec(channel="INF_%d_UBCL" % i) for i in range(sp.CURVES_MAX + 3)]
    card = sp.curves_card(many, None, t[-1])
    assert card.count("<figure>") == sp.CURVES_MAX and "3 more anomalies of this kind are not drawn" in card


def test_most_serious_first_then_latest():
    t, y = series()
    low = spec(sev=3, channel="A", title="low one")
    high_old = spec(sev=1, channel="B", title="high, older", t=t[10])
    high_new = spec(sev=1, channel="C", title="high, later", t=t[400])
    card = sp.curves_card([low, high_old, high_new], None, t[-1])
    assert card.index("high, later") < card.index("high, older") < card.index("low one")
    card = sp.curves_card([low, dict(high_old, rank=57.0), dict(high_new, rank=6.0)], None, t[-1])      # the largest before the latest
    assert card.index("high, older") < card.index("high, later") < card.index("low one")


def test_axis_labels_do_not_repeat():
    t, _ = series()
    y = 20.85 + 0.03 * np.sin(np.arange(len(t)) / 20.0)
    out = sp.curve(dict(t0=t[0], t1=t[-1], unit="% O2"), t, y, y, y)
    labels = [x.split("<")[0] for x in out.split('text-anchor="end" fill="var(--muted)">')[1:]]
    ticks = [x for x in labels if x.replace(".", "").isdigit()]
    assert len(ticks) >= 2 and len(set(ticks)) == len(ticks)


def test_stretches_join_minutes_that_follow():
    assert sp.stretches([0, 60, 120, 1000, 1060], "on battery") == [(0.0, 180.0, "on battery"), (1000.0, 1120.0, "")]


def test_report_page_takes_the_curves_of_its_task_pages_by_chapter():
    import build_site as bs
    fig = lambda name, chapter="": '<figure%s><p>%s</p><svg></svg><figcaption>c <code>%s</code></figcaption></figure>' % (' data-chapter="%s"' % chapter if chapter else "", name, name)
    page = '<main><section id="curves"><h2>x</h2><div class="pair">%s%s</div><p class="small">Times in UTC. 2 more anomalies of this kind are not drawn: x.</p></section></main>' % (
        fig("VAC_CB_O2_ZONE_A"), fig("VAC_NE1_LN2_LEVEL", "NITROGEN TANKS"))
    figs, more = bs.page_curves(page, ("O2 SENSORS", "NITROGEN TANKS"))
    assert list(figs) == ["O2 SENSORS", "NITROGEN TANKS"] and more == 2 and "VAC_NE1" in figs["NITROGEN TANKS"][0]
    assert bs.page_curves("<main>no curve</main>", ("VACUUM",)) == ({}, 0)
    body = "head\n\n" + "=" * 20 + "\nTASK 3: O2 SENSORS\n" + "=" * 20 + "\n\ntext of the chapter\n" + "=" * 20 + "\nTASK 5: POWER SUPPLIES (UPS)\n" + "=" * 20 + "\nmore\n"
    out = bs.with_curves(bs.linkify(body), {"figures": figs, "more": {"O2 SENSORS": more}})
    assert out.count("<figure") == 1 and out.index("TASK 3") < out.index("<figure") < out.index("text of the chapter")
    assert "2 more anomalies of this chapter are not drawn" in out and out.count("<pre") == out.count("</pre>") == 1   # the page opens the first and closes the last
    assert bs.with_curves(bs.linkify(body), {"figures": {}, "more": {}}) == bs.linkify(body)
