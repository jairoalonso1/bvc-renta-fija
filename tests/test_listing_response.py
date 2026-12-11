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


def test_normaliza_listado_api_preserva_emision_y_tipo_negociacion():
    row = {"titleClass": "CERT DEPOSITO TERMINO BANCARIO", "issuer": "BANCO BANCOLOMBIA",
           "couponRate": "9.097", "mnemonic": "CDTBCBS0V-2026090720261217P9.0970",
           "expirationDate": "2026-12-17T05:00:00.000Z", "index": "FS",
           "quantity": 40000000, "volume": 40292400, "frequency": "P",
           "tradeType": "CONTADO SECUNDARIO"}
    df = BVCRentaFija._normalizar_listado_api([row, {**row, "tradeType": "OTRO"}])
    assert len(df) == 2
    assert df["Identificador_emision"].nunique() == 1
    assert df.iloc[0]["Nemotécnico"] == "CDTBCBS0V"
    assert df.iloc[0]["Fecha de vencimiento"] == "2026/12/17"
    assert df.iloc[0]["Volúmenes"] == 40292400
    assert df.iloc[1]["Tipo_negociacion"] == "OTRO"


def test_listado_api_preserva_codigo_emision_exactamente():
    identifier = "CDTCLPS0V-2025032620270326Qr9.8316"
    df = BVCRentaFija._normalizar_listado_api([{"mnemonic": identifier, "quantity": 1, "volume": 2}])
    assert df.iloc[0]["Identificador_emision"] == identifier


def test_preserva_campos_publicos_de_mercado():
    row = {"mnemonic": "TIDISDVL-2026102120271021P0.0000", "quantity": 9667120526,
           "volume": 9600811600, "tradeType": "CONTADO", "lastPrice": 99.6,
           "percentageVariation": "-0.02", "lastYield": None, "pbsVariation": 0}
    df = BVCRentaFija._normalizar_listado_api([row])
    assert df.iloc[0]["Último precio"] == 99.6
    assert df.iloc[0]["Variación porcentual"] == "-0.02"
    assert df.iloc[0]["Variación pbs"] == 0
