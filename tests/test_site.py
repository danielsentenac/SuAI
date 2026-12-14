from suai import site


def test_file_then_default_then_environment(tmp_path, monkeypatch):
    f = tmp_path / "site.conf"
    f.write_text("# comment\nSUAI_SERVLET_URL=http://a.b:1/x?y=1\n")
    monkeypatch.delenv("SUAI_SERVLET_URL", raising=False)
    monkeypatch.delenv("SUAI_LOGBOOK_URL", raising=False)
    assert site.get("SUAI_SERVLET_URL", f) == "http://a.b:1/x?y=1"
    assert site.get("SUAI_LOGBOOK_URL", f) == site.DEFAULTS["SUAI_LOGBOOK_URL"]
    monkeypatch.setenv("SUAI_SERVLET_URL", "http://env")
    assert site.get("SUAI_SERVLET_URL", f) == "http://env"
