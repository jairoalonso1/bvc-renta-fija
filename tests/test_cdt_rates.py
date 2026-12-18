import pandas as pd
from bvc_renta_fija.cdt_rates import conciliar_tasas_cdt

DAY = "2026-12-11"
IDENT = "CDT-X-20261211"
def frames():
    l = pd.DataFrame([
        {"Identificador_emision": IDENT, "Fecha_consulta": DAY, "Tipo_negociacion": t,
         "Tasa facial": 12.7294, "Cantidad": q, "Volúmenes": v}
        for t, q, v in [("CONTADO PRIMARIO", 100, 100), ("CONTADO SECUNDARIO", 130, 131)]])
    o = pd.DataFrame([
        {"Identificador_emision": IDENT, "Fecha": DAY, "Segmento": "deuda_corporativa",
         "Tipo_operacion": t, "Nemotecnico": "CDT-X", "Precio": p, "Tasa": r,
         "Cantidad": q, "Volúmenes": v}
        for t,p,r,q,v in [("Contado",100,None,50,50), ("Contado",100,None,50,50),
                           ("Contado",100,13.33,100,100), ("Contado",103.333,0,30,31),
                           ("Simultaneo",100,None,100,100)]])
    return l, o

def test_mixed_primary_and_secondary_at_par():
    l, o = frames()
    result = conciliar_tasas_cdt(l, o)
    pd.testing.assert_frame_equal(result[o.columns], o)
    assert result["Tasa_negociacion"].iloc[:4].tolist() == [12.7294,12.7294,13.33,0]
    assert result["Mercado_conciliado"].tolist() == ["Primario","Primario","Secundario","Secundario","No determinado"]
    assert result["Fuente_tasa"].tolist() == ["Facial (primario conciliado)"]*2 + ["BVC"]*2 + ["No publicada"]
    assert pd.isna(result["Tasa_negociacion"].iloc[-1])

def test_mismatched_primary_and_secondary_totals_fail_closed():
    l, o = frames()
    for pos in (0,1):
        for col in ("Cantidad","Volúmenes"):
            modified = l.copy()
            modified.loc[pos,col] += 1
            r = conciliar_tasas_cdt(modified,o)
            assert r["Tasa_negociacion"].isna().sum() == 3

def test_mismatched_date_coupon_or_price_fail_closed():
    l, o = frames()
    different = l.assign(Fecha_consulta="2026-12-10")
    assert conciliar_tasas_cdt(different,o)["Tasa_negociacion"].isna().sum() == 3
    invalid = l.copy(); invalid.loc[0,"Tasa facial"] = None
    assert conciliar_tasas_cdt(invalid,o)["Tasa_negociacion"].isna().sum() == 3
    changed = o.copy(); changed.loc[0,"Precio"] = 99
    assert conciliar_tasas_cdt(l,changed)["Tasa_negociacion"].isna().sum() == 3

def test_primary_only_and_secondary_only():
    l,o = frames()
    primary = conciliar_tasas_cdt(l.iloc[:1],o.iloc[:2])
    assert primary["Tasa_negociacion"].tolist() == [12.7294,12.7294]
    secondary = conciliar_tasas_cdt(l.iloc[1:],o.iloc[2:4])
    assert secondary["Tasa_negociacion"].tolist() == [13.33,0]

def test_public_and_financing_unmodified():
    l,o = frames()
    public = o.assign(Segmento="deuda_publica_segmento_publico")
    result = conciliar_tasas_cdt(l,public)
    pd.testing.assert_series_equal(result["Tasa_negociacion"],public["Tasa"],check_names=False)
    assert result["Mercado_conciliado"].eq("No determinado").all()

def test_reconciliation_in_report():
    from bvc_renta_fija.market_reports import analyze_market, _render
    l,o=frames()
    diagnostics=dict(estado="ok",fecha=DAY,segmento="deuda_corporativa",emisiones_encontradas=1,
                     emisiones_consultadas=1,consultas_fallidas=[],limitado=False,filas=len(o))
    m=analyze_market(l,o,fecha=DAY,segmento="deuda_corporativa",diagnostico=diagnostics)
    assert m["unknown_market"] == 0
    assert m["cash_count"] == 4 and m["cash_l"] == m["cash_o"] == 231
    h=_render(m,"Prueba","COP")
    assert "Tasa conciliada" in h and "Fuente tasa" in h and "Facial (primario conciliado)" in h
    assert 'data-raw="12,7294">12,7294</td>' in h
