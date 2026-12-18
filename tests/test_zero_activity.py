from datetime import date
import pandas as pd
import pytest
from bvc_renta_fija.client import BVCRentaFija, BVCOperationsExtractionError, OP_COLUMNS
from bvc_renta_fija.market_reports import analyze_market

DAY = "2026-12-17"
SEG = "deuda_publica_segmento_privado"


def listing(rows):
    return pd.DataFrame(rows, columns=["Identificador_emision", "Cantidad", "Volúmenes"]).assign(
        Fecha_consulta=DAY, Tipo_negociacion="CONTADO")


def install(client, monkeypatch, frame):
    ids = frame.Identificador_emision.unique().tolist()
    monkeypatch.setattr(client, "_read_listing", lambda *a: (frame, ids))


def test_all_explicit_zero_no_detail_and_report_valid(monkeypatch):
    frame = listing([("A", 0, 0), ("B", "0.00", 0), ("B", 0, "0")])
    c = BVCRentaFija()
    install(c, monkeypatch, frame)
    def unexpected(*args, **kwargs):
        pytest.fail("detail queried for verified zero")
    monkeypatch.setattr(c, "get_operaciones_titulo", unexpected)
    out = c.get_operaciones_dia(DAY, SEG)
    d = out.attrs["diagnostics"]
    assert out.empty and list(out.columns) == OP_COLUMNS
    assert d["estado"] == "sin_operaciones"
    assert d["emisiones_omitidas_cero"] == 2 and d["emisiones_red"] == 0
    assert d["emisiones_encontradas"] == d["emisiones_consultadas"] == 2
    assert analyze_market(frame, out, fecha=DAY, segmento=SEG, diagnostico=d)["valid"]
    altered = frame.copy()
    altered.loc[0, "Volúmenes"] = 999
    with pytest.raises(ValueError, match="sin negociación"):
        analyze_market(altered, out, fecha=DAY, segmento=SEG, diagnostico=d)


def test_missing_mixed_and_nonzero_still_query(monkeypatch):
    frame = listing([("A", 0, 0), ("B", 0, 0), ("B", 0, 7),
        ("C", None, 0), ("D", 0, ""), ("E", 8, 0), ("F", -1, 0), ("G", False, 0)])
    c = BVCRentaFija()
    install(c, monkeypatch, frame)
    queried = []
    def query(symbol, **kwargs):
        queried.append(symbol)
        return pd.DataFrame(columns=OP_COLUMNS)
    monkeypatch.setattr(c, "get_operaciones_titulo", query)
    out = c.get_operaciones_dia(DAY, SEG)
    assert queried == ["B", "C", "D", "E", "F", "G"]
    assert out.attrs["diagnostics"]["identificadores_cero_verificado"] == ["A"]


def test_error_for_uncertain_emission_is_not_zero(monkeypatch):
    c = BVCRentaFija()
    install(c, monkeypatch, listing([("A", 0, 0), ("B", None, 0)]))
    def fail(*a, **kw):
        raise RuntimeError("unverified")
    monkeypatch.setattr(c, "get_operaciones_titulo", fail)
    with pytest.raises(BVCOperationsExtractionError):
        c.get_operaciones_dia(DAY, SEG)
    assert c.last_operations_diagnostics["estado"] == "error"
    assert c.last_operations_diagnostics["emisiones_omitidas_cero"] == 1


def test_timeout_preserves_public_segment_coverage():
    default = BVCRentaFija()
    assert default._funding_wait_budget("deuda_corporativa") == 8000
    assert default._funding_wait_budget("deuda_publica_segmento_publico") == 30000
    assert default._funding_wait_budget("deuda_publica_segmento_privado") == 30000
    assert BVCRentaFija(funding_timeout=9000)._funding_wait_budget(SEG) == 9000
    assert BVCRentaFija(timeout=5000)._funding_wait_budget(SEG) == 5000
