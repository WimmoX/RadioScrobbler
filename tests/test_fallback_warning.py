from report import parse_log

LOG = """full_sync started 2026-12-15 10:00:00
=== 10:20:59 fallback: python3 scrape.py radio2 --source onlineradiobox
radio2 via onlineradiobox: 1671 plays fetched, 270 new (1401 already known)
~~~ fallback used: radio2 via onlineradiobox (relisten kept failing)
!!! failed: scrape.py zeilsteen (after retries)
full_sync finished 2026-12-15 10:24:21
"""


def test_successful_fallback_is_a_warning_not_a_failure():
    info = parse_log(LOG)
    assert info["failed"] == ["scrape.py zeilsteen (after retries)"]
    assert any(w.startswith("radio2: relisten.nl bleef falen") for w in info["warnings"])
    assert info["scrapes"]["radio2"]["source"] == "onlineradiobox"
