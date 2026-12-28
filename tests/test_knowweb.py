import threading
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

from suai import knowledge, knowweb


def test_teach_keeps_what_the_person_said_and_flags_unknown_channels(tmp_path):
    db = knowledge.open_db(tmp_path)
    seen = {}

    def fake(material):
        seen["m"] = material
        return {"reply": "Understood.", "notes": [
            {"task": "VACUUM", "item": "VAC_TUBE900N_RackStatus", "text": "The rack  was moved."},
            {"task": "VACUUM", "item": "VAC_INVENTED_X", "text": "Made up."},
            {"task": "NOT A TASK", "item": "x", "text": "dropped"}]}
    reply, notes = knowweb.teach(db, tmp_path, "VACUUM", "TUBE900N rack moved", {"VAC_TUBE900N_RackStatus", "VAC_CB_P21"}, ask=fake)
    assert reply == "Understood." and len(notes) == 2
    assert notes[0]["text"] == "The rack was moved." and not notes[0]["unknown"] and notes[1]["unknown"]
    assert "VAC_TUBE900N_RackStatus" in seen["m"] and "VAC_CB_P21" not in seen["m"]


def test_buttons_change_the_notes(tmp_path, monkeypatch):
    db = knowledge.open_db(tmp_path)
    p = knowledge.add(db, "VACUUM", "VAC_X", "proposed fact", source="thor")
    db.close()
    published = []
    monkeypatch.setattr(knowweb, "republish", lambda data: published.append(data))
    monkeypatch.setattr(knowweb, "page_url", lambda: "http://site.example/knowledge.html")
    knowweb.Handler.data = tmp_path
    from suai import people
    people.register(tmp_path, "Ada", "ada@example.org", "LOW")          # only registered people may decide
    srv = ThreadingHTTPServer(("127.0.0.1", 0), knowweb.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d" % srv.server_address[1]

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a):
            return None
    opener = urllib.request.build_opener(NoRedirect)

    def post(path, **f):
        try:
            r = opener.open(url + path, urllib.parse.urlencode(f).encode())
            return r.status, r.headers.get("Location"), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Location"), e.read().decode()
    try:
        assert post("/accept", id=str(p))[0] == 400                          # no name, nothing changes
        code, where, _ = post("/accept", id=str(p), who="Ada")
        assert code == 303 and where.endswith("#note%d" % p)
        assert post("/accept", id=str(p), who="Somebody Else")[0] == 403     # not registered: refused
        code, _, _ = post("/add", who="Ada", task="VACUUM", item="", text="A fact taught by hand.")
        assert code == 303 and len(published) == 2
        assert post("/add", who="Ada", task="NOPE", text="x")[0] == 400
    finally:
        srv.shutdown()
    db = knowledge.open_db(tmp_path)
    acc = knowledge.notes(db, "accepted")
    assert [(n["id"], n["who"]) for n in acc][0] == (p, "Ada")
    assert acc[1]["item"] == "general" and acc[1]["source"] == "person" and acc[1]["who"] == "Ada"
    assert "accepted note %d" % p in (tmp_path / "knowledge_actions.log").read_text()


def test_only_the_local_network():
    assert knowweb.private("10.1.2.3") and knowweb.private("127.0.0.1") and not knowweb.private("8.8.8.8")


def test_page_has_the_buttons(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(knowweb.ROOT / "tools"))
    import build_site
    monkeypatch.setenv("SUAI_KNOW_URL", "http://thor.example:8090")
    db = knowledge.open_db(tmp_path)
    knowledge.add(db, "VACUUM", "VAC_X", "proposed fact", source="thor")
    knowledge.add(db, "VACUUM", "VAC_Y", "known fact", who="Ada")
    assert build_site.knowledge_page(tmp_path, tmp_path, 1.8e9) == (1, 1)
    page = (tmp_path / "knowledge.html").read_text()
    assert 'formaction="http://thor.example:8090/accept"' in page and ">Withdraw<" in page and "taught by Ada" in page
    assert 'action="http://thor.example:8090/ask"' in page and 'id="note1"' in page


def test_the_answer_is_shown_while_the_model_writes_it(tmp_path, monkeypatch):
    from suai import llm

    def fake_chat(system, text, schema, timeout=0, ctx=0, on_text=None, think=None):
        assert think is False
        for p in ['{"reply": "Noted', ' <the> venting flow.", ', '"notes": [{"task": "VACUUM", "item": "VAC_CB2_TODET_AIRFLOW", "text": "Above 0.3 L/s the tower is vented."}]}']:
            on_text(p)
        return {"reply": "Noted the venting flow.", "notes": [{"task": "VACUUM", "item": "VAC_CB2_TODET_AIRFLOW", "text": "Above 0.3 L/s the tower is vented."}]}
    monkeypatch.setattr(llm, "available", lambda: "m")
    monkeypatch.setattr(llm, "chat", fake_chat)
    knowweb.Handler.data = tmp_path
    from suai import people
    people.register(tmp_path, "Ada", "ada@example.org", "LOW")          # only registered people may decide
    srv = ThreadingHTTPServer(("127.0.0.1", 0), knowweb.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = urllib.request.urlopen("http://127.0.0.1:%d/ask" % srv.server_address[1],
                                   urllib.parse.urlencode({"who": "Ada", "task": "VACUUM", "text": "DET venting flow"}).encode())
        page = r.read().decode()
    finally:
        srv.shutdown()
    assert page.index("reading your message") < page.index("Noted &lt;the&gt; venting") < page.index("Save this note")
    assert page.count("<pre") == page.count("</pre>") and page.rstrip().endswith("</html>")
    assert "VAC_CB2_TODET_AIRFLOW" in page


def test_streamed_answer_is_put_together(monkeypatch):
    import io
    from suai import llm

    lines = [b'{"message": {"content": "{\\"reply\\": "}}\n', b'\n', b'{"message": {"content": "\\"ok\\", \\"notes\\": []}"}, "done": true}\n']
    seen, sent = [], []

    class R(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(llm.urllib.request, "urlopen", lambda req, timeout=0: sent.append(req.data) or R(b"".join(lines)))
    assert llm.chat("s", "t", {}, on_text=seen.append) == {"reply": "ok", "notes": []}
    assert "".join(seen) == '{"reply": "ok", "notes": []}' and b'"keep_alive": "24h"' in sent[0] and b'"stream": true' in sent[0]


def test_one_note_for_a_group_of_channels(tmp_path):
    from suai import llm
    chans = {"VAC_CB1_TOWI_AIRFLOW", "VAC_CB2_TODET_AIRFLOW", "VAC_CB2_TODET_HUMIDITY"}
    assert set(knowledge.matches("VAC_CB*_TO*_AIRFLOW", chans)) == {"VAC_CB1_TOWI_AIRFLOW", "VAC_CB2_TODET_AIRFLOW"}
    db = knowledge.open_db(tmp_path)
    fake = lambda m: {"reply": "ok", "notes": [{"task": "VACUUM", "item": "VAC_CB*_TO*_AIRFLOW", "text": "Venting flow of each CB tower."},
                                              {"task": "VACUUM", "item": "VAC_NOPE_*", "text": "x"}]}
    _, notes = knowweb.teach(db, tmp_path, "VACUUM", "venting flows", chans, ask=fake)
    assert [n["unknown"] for n in notes] == [False, True]
    report = "  Flow  WI  VAC_CB1_TOWI_AIRFLOW = 2.1\n  Hum  DET  VAC_CB2_TODET_HUMIDITY = 60"
    i = knowledge.add(db, "VACUUM", "VAC_CB*_TO*_AIRFLOW", "Venting flow of each CB tower.", who="Ada")
    out = knowledge.annotate(report, knowledge.notes(db, "accepted")).split("\n")
    assert out[0].endswith("[known: note %d]" % i) and "known" not in out[1]
    props = [{"task": "VACUUM", "item": "VAC_CB*_TO*_AIRFLOW", "text": "flow 2.1 L/s on 18 Dec", "basis": ""}]
    assert llm.checked(props, report, "", absent=[]) == props


def test_a_note_and_a_decision_always_hold_the_name_of_a_person(tmp_path):
    import pytest
    db = knowledge.open_db(tmp_path)
    with pytest.raises(ValueError):
        knowledge.add(db, "VACUUM", "VAC_X", "a fact without a name")
    i = knowledge.add(db, "VACUUM", "VAC_X", "a fact from the model", source="thor")
    with pytest.raises(ValueError):
        knowledge.decide(db, [i], "accepted")
    assert knowledge.decide(db, [i], "accepted", who="Ada") == 1 and knowledge.notes(db)[0]["who"] == "Ada"


def test_material_quotes_the_configuration_and_keeps_the_notes_closest_to_the_message(tmp_path):
    """A question that names a channel is given the lines of SuAI's configuration about it; when the notes no longer
    fit, those that share words with the message are kept and the others left out."""
    db = knowledge.open_db(tmp_path)
    for i in range(60):
        knowledge.add(db, "VACUUM", "filler %d" % i, "the cooling water of bench number %d is checked on Thursdays " % i * 4,
                      source="person", who="A Person")
    knowledge.add(db, "VACUUM", "turbo standby", "a turbo pump in standby turns at its standby speed, which is normal",
                  source="person", who="A Person")
    m = knowweb.material(db, tmp_path, "VACUUM", "Is VAC_TOWERBS_P51BERR normal at 0, and what of a turbo in standby?", set())
    assert "standby speed, which is normal" in m and m.count("cooling water of bench number") < 60 * 4
    assert "TurboBox,TOWERBS P51,VAC_TOWERBS_P51BERR,ne0," in m and "any value but 0" in m
    few = knowweb.chosen([{"id": 1, "item": "a", "text": "x"}, {"id": 2, "item": "b", "text": "y"}], "nothing in common")
    assert [n["id"] for n in few] == [1, 2]
    assert knowweb.facts("what is a golden state?") == ""


def test_reference_notes_reach_the_model_but_not_the_reports(tmp_path):
    """A reference note (a rule of SuAI itself) holds a name, is given to the model with a question and is left out of
    what the reports and the weekly reading use."""
    db = knowledge.open_db(tmp_path)
    knowledge.add(db, "VACUUM", "SuAI rule", "the weekly report is sent on Monday at 07:00", source="reference", who="A Person")
    assert knowledge.notes(db, "accepted") == [] and "Monday at 07:00" not in knowledge.chapter(db)
    assert [n["source"] for n in knowledge.notes(db, "accepted", reference=True)] == ["reference"]
    assert "Monday at 07:00" in knowweb.material(db, tmp_path, "VACUUM", "when is the weekly report sent?", set())
    try:
        knowledge.add(db, "VACUUM", "x", "no name", source="reference")
        assert False
    except ValueError:
        pass
