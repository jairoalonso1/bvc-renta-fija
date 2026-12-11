from datetime import date
from urllib.parse import urlencode

from bvc_renta_fija.client import BVCRentaFija


def listing_url(group, day, segment=None):
    filters = {f"filters[{group}][tradeDate]": day}
    if segment:
        filters[f"filters[{group}][segment]"] = segment
    return "https://rest.bvc.com.co/market-information/rf/lvl-2?" + urlencode(filters)


def test_listing_response_must_match_exact_date_and_segment():
    match = BVCRentaFija._listing_query_matches
    day = date(2026, 10, 26)
    assert match(listing_url("marketDataRfPriv", "2026-10-26"), day, "deuda_corporativa")
    assert not match(listing_url("marketDataRfPriv", "2026-10-22"), day, "deuda_corporativa")
    assert not match(listing_url("marketDataRfPriv", "2026-10-26"), day, "deuda_publica_segmento_publico")
    assert match(listing_url("marketDataRfPub", "2026-10-26", "A2A"), day, "deuda_publica_segmento_publico")
    assert not match(listing_url("marketDataRfPub", "2026-10-26", "D2D"), day, "deuda_publica_segmento_publico")
