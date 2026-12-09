import json

from app.ratings import Ratings


def test_rate_merge_and_peer(tmp_path):
    p = tmp_path / "ratings.json"
    r = Ratings(p)
    r.rate("klon-1.7b-kunni", "browserAAAA1", 4)
    r.rate("remote-klon-1.7b-kunni", "browserBBBB2", 2)  # Freunde-Schlüssel -> gleiche Stimme
    assert r.summary("klon-1.7b-kunni", "browserAAAA1") == {"avg": 3.0, "count": 2, "mine": 4}
    r.set_peer({"klon-1.7b-kunni": {"friendCCCC3": 5}, "bad key!": {"x": 9}})
    s = r.summary("remote-klon-1.7b-kunni")
    assert s["count"] == 3 and s["avg"] == 3.67
    r.rate("klon-1.7b-kunni", "browserAAAA1", 0)  # entfernen
    assert r.summary("klon-1.7b-kunni", "browserAAAA1")["mine"] == 0
    again = Ratings(p)  # gespeichert
    assert again.summary("klon-1.7b-kunni")["count"] == 2
    assert "bad key!" not in json.loads(p.read_text())["peer"]


def test_invalid(tmp_path):
    r = Ratings(tmp_path / "r.json")
    for args in (("v", "kurz", 3), ("v", "browserAAAA1", 6)):
        try:
            r.rate(*args)
        except ValueError:
            continue
        raise AssertionError(args)
