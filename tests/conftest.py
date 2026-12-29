import pytest


@pytest.fixture(autouse=True)
def no_logbook_reading(monkeypatch):
    """No test reads the real logbook: an alert mail asks for the listing of the day (suai.logcross.live)."""
    from suai import logbuffer
    monkeypatch.setattr(logbuffer, "_reader", lambda timeout: (lambda day: []))
