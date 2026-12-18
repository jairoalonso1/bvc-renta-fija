from datetime import date
import pandas as pd
from bvc_renta_fija.client import BVCRentaFija, _hoy_bvc

SEG = "deuda_corporativa"
DAY = date(2026, 12, 17)

def test_listing_history_copy_and_current_no_cache(monkeypatch):
    client = BVCRentaFija()
    calls = []
    def read(seg, day):
        calls.append((seg, day))
        return pd.DataFrame({"Identificador_emision": ["CDT-A"]}), ["CDT-A"]
    monkeypatch.setattr(client, "_read_listing_live", read)
    f, ids = client._read_listing(SEG, DAY)
    f.iloc[0, 0] = "modified"
    ids.clear()
    f, ids = client._read_listing(SEG, DAY)
    assert list(f.Identificador_emision) == ids == ["CDT-A"]
    assert len(calls) == 1
    client._read_listing(SEG, _hoy_bvc())
    client._read_listing(SEG, _hoy_bvc())
    assert len(calls) == 3
    client.close()
    client._read_listing(SEG, DAY)
    assert len(calls) == 4

def test_ops_cache_only_complete_and_opt_out(monkeypatch):
    client = BVCRentaFija()
    monkeypatch.setattr(client, "_get_identificadores_emision", lambda *a: ["CDT-A", "CDT-B"])
    calls = []
    def query(symbol, fecha, segmento, **kw):
        calls.append(symbol)
        family = "contado" if symbol == "CDT-A" else "simultaneo"
        return client._normalizar_operaciones_api({"data":{"tab":{family:[
            dict(time="09:01", board="STDP", quantity=123, volume=124, origin="Registro")
        ]}}}, symbol, fecha, segmento)
    monkeypatch.setattr(client, "get_operaciones_titulo", query)
    a = client.get_operaciones_dia(DAY, SEG)
    a.loc[:, "Volúmenes"] = 0
    b = client.get_operaciones_dia(DAY, SEG)
    assert calls == ["CDT-A", "CDT-B", "CDT-B"]
    assert list(b["Volúmenes"]) == [124, 124]
    assert b.attrs["diagnostics"]["emisiones_cache"] == 1
    assert b.attrs["diagnostics"]["estado_financiacion"] == "incompleta"
    client.reuse_historical = False
    client.get_operaciones_dia(DAY, SEG)
    assert calls[-2:] == ["CDT-A", "CDT-B"]
