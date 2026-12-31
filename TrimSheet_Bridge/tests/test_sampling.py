from pathlib import Path

import pytest

from trimsheet_bridge.core import decode, encode, process


def test_subpixel(tmp_path):
    sample = Path("tests/fixtures")
    spec = decode((sample / "edges.json").read_bytes())
    spec["boundaries"][0]["segments"][0]["gap_width_mm"] = 0.3
    target = tmp_path / "edges.json"
    target.write_bytes(encode(spec))
    assert process(sample / "layout.json", target)[1] == ["e2: gap < 1 px"]


@pytest.mark.parametrize("raw", ['{"id":1,"id":2}', "NaN", "1e999"])
def test_ambiguous_input(raw):
    with pytest.raises(ValueError):
        decode(raw)
