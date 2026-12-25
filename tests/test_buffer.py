

def test_watchdog_mails_once_when_frozen_and_once_when_back():
    from suai.buffer import Watchdog
    sent = []
    d = Watchdog("http://servlet", lambda s, b: sent.append((s, b)), stale=300, now=0)
    d.ok(0, 1481620224)
    for t in range(1, 300, 10):
        d.problem(t, "it answers, but always with the same data")
    assert not sent
    for t in range(300, 1200, 10):
        d.problem(t, "it answers, but always with the same data")
    assert len(sent) == 1 and "frozen: no new data for 5 min" in sent[0][0] and "09:10:06 UTC" in sent[0][1]
    d.ok(1200, 1481621400)
    d.ok(1201, 1481621401)
    assert len(sent) == 2 and sent[1][0] == "[SuAI] Channel servlet back" and "20 min" in sent[1][1]


def test_without_network_one_mail_when_back_and_no_frozen_mail():
    """22 Dec 2026: SuAI's network went down in the 1500N cuts; five "servlet frozen" mails failed, five "back" mails told
    nothing of the cause. Now: no frozen mail, one mail when the network is back."""
    from suai.buffer import Watchdog, offline
    sent = []
    d = Watchdog("http://servlet", lambda s, b: sent.append((s, b)), stale=300, now=0)
    d.ok(0, 1000)
    d.problem(10, "read failed: timed out")
    d.problem(40, "read failed: <urlopen error [Errno 113] No route to host>")
    for t in range(100, 2600, 90):
        d.problem(t, "read failed: <urlopen error [Errno -3] Temporary failure in name resolution>")
    assert sent == []
    d.ok(2620, 3620)
    assert len(sent) == 1 and sent[0][0] == "[SuAI] SuAI was without network for 44 min" and "follow, marked as late" in sent[0][1]
    d.problem(2700, "read failed: Network is unreachable")                 # a short loss: no mail
    d.ok(2760, 3760)
    assert len(sent) == 1 and offline("[Errno -3] Temporary failure in name resolution") and not offline("timed out")


def test_mails_kept_without_network_are_sent_late(tmp_path, monkeypatch):
    import socket
    from suai import mailer
    cfg = {"host": "x", "from": "suai@example.org", "to": "base@example.org", "data": str(tmp_path)}
    out, down = [], [True]

    def deliver(c, msg):
        if down[0]:
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        out.append((str(msg["Subject"]), msg.get_content()))
        return {}
    monkeypatch.setattr(mailer, "_deliver", deliver)
    assert mailer.send(cfg, "[SuAI] UPS on battery: N1500_UPS1", "on battery\n", alert=False, to="a@example.org") == {}
    assert [s for _, s in mailer.pending(str(tmp_path))] == ["[SuAI] UPS on battery: N1500_UPS1"] and out == []
    down[0] = False
    mailer.send(cfg, "[SuAI] SuAI was without network for 44 min", "back\n", alert=False, to="a@example.org")
    assert [s for s, _ in out] == ["[SuAI] SuAI was without network for 44 min", "[SuAI] UPS on battery: N1500_UPS1"]
    assert out[1][1].startswith("(Sent late: due at ") and "on battery" in out[1][1] and mailer.pending(str(tmp_path)) == []
