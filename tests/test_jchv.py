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
