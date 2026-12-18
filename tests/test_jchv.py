"""Checks the Python (de)serializer against bytes produced by a real JVM / the real servlet."""
import pathlib
from suai import jchv

REF = pathlib.Path(__file__).parent / "ref"


def test_encode_matches_java():
    names = ["VAC_PCOUNTERCB_PC1_UM03", "VAC_PCOUNTERCB_PC1_UM03FLG", "NO_SUCH_CHANNEL_XYZ"]
    assert jchv.encode_names(names) == (REF / "request.bin").read_bytes()


def test_decode_servlet_reply():
    vals = jchv.decode_values((REF / "response.bin").read_bytes())
    assert vals == ["0", "0", "NOTEXIST", "1481033955"]


def test_roundtrip():
    names = ["A", "B_C", "é"]
    assert jchv.decode_values(jchv.encode_names(names)) == names


def test_one_connection_and_one_session(monkeypatch):
    """Reads reuse one connection and send back Tomcat's session cookie (else each read opens a new session)."""
    import http.server, threading
    from suai import jchv
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.client_address[1], self.headers.get("Cookie")))
            body = b"x"
            self.send_response(200)
            if not self.headers.get("Cookie"):
                self.send_header("Set-Cookie", "JSESSIONID=ABC; Path=/jchv; HttpOnly")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/jchv/jchv" % srv.server_address[1]
    for _ in range(3):
        assert jchv._post(url, b"names", 5) == b"x"
    srv.shutdown()
    assert len({port for port, _ in seen}) == 1                       # one connection
    assert [c for _, c in seen] == [None, "JSESSIONID=ABC", "JSESSIONID=ABC"]


def test_other_processes_read_the_buffers_reading(tmp_path):
    import time
    import pytest
    from suai import jchv
    p = str(tmp_path / "latest.json")
    jchv.write_latest(time.time(), 1481620224, ["A", "B"], ["1.5", "NOTEXIST"], path=p)
    assert jchv.latest(["B", "A", "C"], path=p) == (["NOTEXIST", "1.5", None], 1481620224)
    jchv.write_latest(time.time() - 60, 1481620224, ["A"], ["1"], path=p)
    with pytest.raises(OSError):
        jchv.latest(["A"], path=p)


def test_one_stall_keeps_the_session_two_drop_it():
    import http.server, threading, time
    from suai import jchv
    seen, slow = [], {"n": 0}

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(self.headers.get("Cookie"))
            if slow["n"]:
                slow["n"] -= 1
                time.sleep(0.6)
            self.send_response(200)
            if not self.headers.get("Cookie"):
                self.send_header("Set-Cookie", "JSESSIONID=S%d; Path=/" % len(seen))
            self.send_header("Content-Length", "1")
            self.end_headers()
            self.wfile.write(b"x")
        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/j" % srv.server_address[1]
    jchv._post(url, b"a", 5)
    slow["n"] = 1
    try:
        jchv._post(url, b"a", 0.2)
    except Exception:
        pass
    jchv._post(url, b"a", 5)
    assert seen[-1] == "JSESSIONID=S1"                                # one stall: same session
    slow["n"] = 2
    for _ in range(2):
        try:
            jchv._post(url, b"a", 0.2)
        except Exception:
            pass
    jchv._post(url, b"a", 5)
    srv.shutdown()
    assert seen[-1] is None                                           # two in a row: new session
