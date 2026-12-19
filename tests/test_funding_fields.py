from datetime import date
import pandas as pd
import pytest
from bvc_renta_fija.client import BVCRentaFija
from bvc_renta_fija.funding_fields import reconcile_visible_funding
from bvc_renta_fija.funding import conciliar_financiacion, curva_simultaneas
from test_funding import frames, DAY, CORP

# Observed source headings and rows, TFIT16300632, 2026-12-11.
HEADER = ["Hora","Punta","Fecha de cumplimiento","Nemotécnico","Rueda","Precio","Tasa de interés","Cantidad","Volúmenes","Plazo en días","Procedencia"]
ROWS = [HEADER,
    ["11:09","Salida","2026-12-11","TFIT16300632","ASCR","76.586","12","10,000,000,000.00","7,973,120,000.00","10","Transaccional"],
    ["11:09","Regreso","2026-12-21","TFIT16300632","ASCR","76.586","12","10,000,000,000.00","7,997,914,176.00","10","Transaccional"]]

def sample():
    payload = {"data":{"tab":{"simultaneo":[dict(time="11:09", board="ASCR", price=76.586, quantity=10000000000, volume=v, origin={"es":"Transaccional"}) for v in (7997914176,7973120000)]}}}
    return BVCRentaFija._normalizar_operaciones_api(payload,"TFIT16300632",date.fromisoformat(DAY),"deuda_publica_segmento_publico")

def test_explicit_fields_match_independent_of_order():
    out = reconcile_visible_funding(sample(), ROWS, fecha=date.fromisoformat(DAY), symbol="TFIT16300632")
    assert list(out.Punta)==["Regreso","Salida"]
    assert list(out.Tasa_interes)==[12,12]
    assert list(out.Plazo_dias)==[10,10]
    assert out.Tasa.isna().all()
    from bvc_renta_fija.cdt_rates import conciliar_tasas_cdt
    enriched = conciliar_tasas_cdt(pd.DataFrame(),out)
    assert list(enriched.Tasa_negociacion)==[12,12]

def test_source_mismatch_fails_closed():
    with pytest.raises(ValueError, match="no concilian"):
        reconcile_visible_funding(sample(), ROWS[:2], fecha=date.fromisoformat(DAY), symbol="TFIT16300632")

def test_curve_respects_explicit_exit_and_weight():
    l,o=frames()
    o["Punta"]=["Salida","Regreso","Salida","Regreso"]
    o["Tasa_interes"]=[11,11,13,13]
    o["Plazo_dias"]=[3,3,3,3]
    o["Volúmenes"]=[80,82,100,102]
    f=conciliar_financiacion(l,o,fecha=DAY,segmento=CORP)
    assert f.iloc[0].Metodo=="Puntas explícitas BVC"
    c=curva_simultaneas(o,f).iloc[0]
    assert c.Operaciones==2 and c.Volumen_salida==180
    assert float(c.Tasa_ponderada)==pytest.approx((80*11+100*13)/180)
    o.loc[0,"Tasa_interes"]=None
    assert curva_simultaneas(o,f).empty


def test_corporate_null_price_matches_visible_dash_without_imputing_price():
    day = date(2026, 12, 17)
    symbol = "CDTBGAS0V-2025011620320116Qr11.7244"
    payload = {"data": {"tab": {"simultaneo": [
        dict(time="09:01", board="STDP", price=None, quantity=1052500000,
             volume=v, origin={"es": "Transaccional"}) for v in (1046317615, 1050178593)
    ]}}}
    frame = BVCRentaFija._normalizar_operaciones_api(payload, symbol, day, CORP)
    rows = [HEADER,
        ["09:01","Salida","2026-12-17","CDTBGAS0V","STDP","-","13","1,052,500,000.00","1,046,317,615.00","11","Transaccional"],
        ["09:01","Regreso","2026-12-28","CDTBGAS0V","STDP","-","13","1,052,500,000.00","1,050,178,593.00","11","Transaccional"]]
    out = reconcile_visible_funding(frame, rows, fecha=day, symbol=symbol)
    assert list(out.Punta) == ["Salida", "Regreso"]
    assert list(out.Tasa_interes) == [13, 13]
    assert list(out.Plazo_dias) == [11, 11]
    assert out.Precio.isna().all()
    frame.loc[0, "Precio"] = 0
    with pytest.raises(ValueError, match="no concilian"):
        reconcile_visible_funding(frame, rows, fecha=day, symbol=symbol)
    frame.loc[0, "Precio"] = None
    frame.loc[0, "Cantidad"] = None
    with pytest.raises(Exception):
        reconcile_visible_funding(frame, rows, fecha=day, symbol=symbol)


@pytest.mark.parametrize("settlements", [
    ("Dec 18, 2026 12:00:00 AM", "Dec 21, 2026 12:00:00 AM"),
    ("2026-12-18", "Dec 21, 2026 12:00:00 PM"),
])
def test_friday_funding_accepts_bvc_english_and_iso_dates(settlements):
    rows = [HEADER, ROWS[1].copy(), ROWS[2].copy()]
    for row, value in zip(rows[1:], settlements):
        row[2] = value
    frame = sample()
    frame["Fecha"] = "2026-12-18"
    out = reconcile_visible_funding(frame, rows, fecha=date(2026, 12, 18), symbol="TFIT16300632")
    assert list(out.Fecha_cumplimiento) == ["2026-12-21", "2026-12-18"]
    assert list(out.Punta) == ["Regreso", "Salida"]
    assert list(out.Tasa_interes) == [12, 12]
    assert list(out.Plazo_dias) == [10, 10]
    pd.testing.assert_series_equal(out["Volúmenes"], frame["Volúmenes"])


@pytest.mark.parametrize("bad_date", [
    "Feb 30, 2027 12:00:00 AM",
    "Dec 18, 2026 00:00:00 AM",
    "18/12/2026",
    "Dec 18, 2026 12:00:00 AM extra",
])
def test_invalid_funding_dates_do_not_enrich(bad_date):
    rows = [HEADER, ROWS[1].copy(), ROWS[2]]
    rows[1][2] = bad_date
    with pytest.raises(ValueError, match="Fecha de cumplimiento BVC inválida"):
        reconcile_visible_funding(sample(), rows, fecha=date(2026, 12, 11), symbol="TFIT16300632")


def test_valid_english_funding_date_before_trade_is_rejected():
    rows = [HEADER, ROWS[1].copy(), ROWS[2]]
    rows[1][2] = "Dec 10, 2026 12:00:00 AM"
    with pytest.raises(ValueError, match="anterior a la jornada"):
        reconcile_visible_funding(sample(), rows, fecha=date(2026, 12, 11), symbol="TFIT16300632")
