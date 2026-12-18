"""Read-only client for the jchv servlet (same service the Vacuum Supervisor GUI uses).

The servlet takes a Java-serialized Vector<String> of channel names and returns a
Vector<String> of values in the same order, followed by one extra element: the GPS
time of the data. Only this read endpoint is used; the command servlet (jcmd) is
never contacted.
"""
import http.client
import json
import os
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import site

DEFAULT_URL = site.get("SUAI_SERVLET_URL")

_MAGIC = b"\xac\xed\x00\x05"
# TC_OBJECT, class java.util.Vector (serialVersionUID, SC_SERIALIZABLE|SC_WRITE_METHOD, 3 fields)
_VECTOR_DESC = (
    b"\x73\x72\x00\x10java.util.Vector\xd9\x97\x7d\x5b\x80\x3b\xaf\x01\x03\x00\x03"
    b"I\x00\x11capacityIncrement"
    b"I\x00\x0celementCount"
    b"[\x00\x0belementData\x74\x00\x13[Ljava/lang/Object;"
    b"\x78\x70"
)
_OBJARRAY_DESC = b"\x75\x72\x00\x13[Ljava.lang.Object;\x90\xce\x58\x9f\x10\x73\x29\x6c\x02\x00\x00\x78\x70"

TC_NULL, TC_REFERENCE, TC_CLASSDESC, TC_OBJECT, TC_STRING, TC_ARRAY = 0x70, 0x71, 0x72, 0x73, 0x74, 0x75
TC_ENDBLOCKDATA, TC_LONGSTRING = 0x78, 0x7C
_BASE_HANDLE = 0x7E0000


def encode_names(names):
    """Serialize a list of str as a java.util.Vector<String>."""
    out = [_MAGIC, _VECTOR_DESC, struct.pack(">ii", 0, len(names)), _OBJARRAY_DESC, struct.pack(">i", len(names))]
    for n in names:
        b = n.encode("utf-8")
        if len(b) > 0xFFFF:
            raise ValueError("channel name too long")
        out.append(b"\x74" + struct.pack(">H", len(b)) + b)
    out.append(b"\x78")
    return b"".join(out)


class _Reader:
    def __init__(self, data):
        self.d, self.p, self.handles = data, 0, []

    def take(self, n):
        if self.p + n > len(self.d):
            raise ValueError("truncated servlet reply")
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def u1(self):
        return self.take(1)[0]

    def u2(self):
        return struct.unpack(">H", self.take(2))[0]

    def i4(self):
        return struct.unpack(">i", self.take(4))[0]

    def utf(self):
        return self.take(self.u2()).decode("utf-8", "replace")

    def string_or_ref(self):
        """Read one array element / class-name object: str, or None for null."""
        tc = self.u1()
        if tc == TC_NULL:
            return None
        if tc == TC_STRING:
            s = self.utf()
            self.handles.append(s)
            return s
        if tc == TC_LONGSTRING:
            s = self.take(struct.unpack(">q", self.take(8))[0]).decode("utf-8", "replace")
            self.handles.append(s)
            return s
        if tc == TC_REFERENCE:
            return self.handles[self.i4() - _BASE_HANDLE]
        raise ValueError("unexpected type code 0x%02x in servlet reply" % tc)

    def classdesc(self):
        tc = self.u1()
        if tc == TC_NULL:
            return None
        if tc == TC_REFERENCE:
            return self.handles[self.i4() - _BASE_HANDLE]
        if tc != TC_CLASSDESC:
            raise ValueError("expected class descriptor, got 0x%02x" % tc)
        name = self.utf()
        self.take(8)  # serialVersionUID
        desc = {"name": name, "flags": None, "fields": []}
        self.handles.append(desc)
        desc["flags"] = self.u1()
        for _ in range(self.u2()):
            typ = chr(self.u1())
            fname = self.utf()
            if typ in "[L":
                self.string_or_ref()
            desc["fields"].append((typ, fname))
        if self.u1() != TC_ENDBLOCKDATA:
            raise ValueError("class annotations are not supported")
        self.classdesc()  # superclass
        return desc


def decode_values(data):
    """Parse a serialized java.util.Vector<String>; returns a list of str (None for null)."""
    r = _Reader(data)
    if r.take(4) != _MAGIC:
        raise ValueError("not a Java serialization stream")
    if r.u1() != TC_OBJECT:
        raise ValueError("servlet reply is not an object")
    desc = r.classdesc()
    if not desc or desc["name"] != "java.util.Vector":
        raise ValueError("servlet reply is not a Vector")
    r.handles.append(None)  # the Vector itself
    r.i4()  # capacityIncrement
    count = r.i4()
    if r.u1() != TC_ARRAY:
        raise ValueError("Vector.elementData is not an array")
    r.classdesc()
    r.handles.append(None)  # the array
    length = r.i4()
    if not 0 <= count <= length:
        raise ValueError("inconsistent Vector size")
    return [r.string_or_ref() for _ in range(length)][:count]


_CONNS = threading.local()


def _post(url, body, timeout):
    """POST on a connection kept open between reads (HTTP keep-alive, one per thread and server), so that a poll every
    second does not leave a closed connection behind on the servlet's host each time, and in one Tomcat session (its
    cookie is kept and sent back). Reconnects once if the server closed it meanwhile."""
    u = urllib.parse.urlsplit(url)
    key = (u.scheme, u.netloc)
    conns = _CONNS.__dict__.setdefault("c", {})
    jar = _CONNS.__dict__.setdefault("cookies", {}).setdefault(key, {})
    path = u.path + ("?" + u.query if u.query else "")
    for attempt in (0, 1):
        con = conns.get(key)
        if con is None:
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            con = conns[key] = cls(u.netloc, timeout=timeout)
        con.timeout = timeout
        if con.sock is not None:
            con.sock.settimeout(timeout)
        try:
            headers = {"Content-Type": "application/octet-stream"}
            if jar:                       # send Tomcat's session cookie back, as the Vacuum Supervisor does: without it
                headers["Cookie"] = "; ".join("%s=%s" % kv for kv in jar.items())   # each read opens a new session
            con.request("POST", path, body=body, headers=headers)
            resp = con.getresponse()
            data = resp.read()
            for c in resp.headers.get_all("Set-Cookie") or []:
                name, _, value = c.split(";", 1)[0].strip().partition("=")
                if name:
                    jar[name] = value
            if resp.status != 200:
                raise urllib.error.HTTPError(url, resp.status, resp.reason, resp.headers, None)
            _CONNS.__dict__.setdefault("fails", {})[key] = 0
            if resp.will_close:
                con.close()
                conns.pop(key, None)
            return data
        except (http.client.RemoteDisconnected, http.client.CannotSendRequest, ConnectionResetError,
                BrokenPipeError, http.client.BadStatusLine) as exc:
            con.close()
            conns.pop(key, None)
            if attempt:
                raise exc
        except Exception:
            con.close()
            conns.pop(key, None)
            fails = _CONNS.__dict__.setdefault("fails", {})
            fails[key] = fails.get(key, 0) + 1
            if fails[key] >= 2:       # failing again: start a new session, never queue behind a hung one; a single
                jar.clear()           # short stall of the servlet keeps the session (one session for SuAI)
            raise


LATEST = os.environ.get("SUAI_LATEST", "/dev/shm/suai-latest.json")
MAX_AGE = 30.0


def write_latest(t, gps, names, raw, path=LATEST):
    """The buffer's last reading, for the other SuAI processes: only the buffer talks to the servlet (one session)."""
    tmp = "%s.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump({"t": t, "gps": gps, "values": dict(zip(names, raw))}, f, separators=(",", ":"))
    os.replace(tmp, path)


def latest(names, max_age=MAX_AGE, path=LATEST, **_):
    """Like fetch, from the buffer's last reading: (values, gps), None for a name the buffer does not read.
    Raises OSError when the buffer has not read for `max_age` seconds (stopped, or the servlet does not answer)."""
    try:
        with open(path) as f:
            snap = json.load(f)
    except (OSError, ValueError) as exc:
        raise OSError("no reading from the buffer (%s)" % exc)
    age = time.time() - snap["t"]
    if age > max_age:
        raise OSError("the buffer's last reading is %.0f s old" % age)
    v = snap["values"]
    return [v.get(n) for n in names], snap["gps"]


def fetch(names, url=DEFAULT_URL, timeout=8.0):
    """One read: returns (values, gps). values has one str per name; gps is int or None."""
    vals = decode_values(_post(url, encode_names(names), timeout))
    gps = None
    if len(vals) == len(names) + 1:
        try:
            gps = int(float(vals[-1]))
        except (TypeError, ValueError):
            gps = None
        vals = vals[:-1]
    if len(vals) != len(names):
        raise ValueError("servlet returned %d values for %d names" % (len(vals), len(names)))
    return vals, gps


def to_float(v):
    """Numeric value of a servlet string, or NaN (NOTEXIST, TIMOUT, text, null)."""
    if v is None:
        return float("nan")
    try:
        return float(v.replace(" ", "").replace(",", "."))
    except ValueError:
        return float("nan")


if __name__ == "__main__":
    import sys
    names = sys.argv[1:]
    values, gps = fetch(names)
    print("gps", gps)
    for n, v in zip(names, values):
        print(n, "=", v)
