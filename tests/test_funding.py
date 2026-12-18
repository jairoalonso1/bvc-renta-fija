import pandas as pd
from bvc_renta_fija.funding import conciliar_financiacion

DAY = "2026-12-11"
CORP = "deuda_corporativa"
PUB = "deuda_publica_segmento_publico"
ID = "Identificador_emision"

def frames(kind="Simultaneo", segment=CORP, reference="CDT-X", listing_id=None):
    l = pd.DataFrame([{ID: listing_id or reference, "Fecha_consulta": DAY,
                       "Tipo_negociacion": "TTV" if kind=="TTV" else "SIMULTANEAS",
                       "Cantidad": 200, "Volúmenes": 180}])
    o = pd.DataFrame([{ID: reference, "Fecha": DAY, "Segmento": segment,
                         "Tipo_operacion": kind, "Cantidad": 100, "Volúmenes": v,
                         "Hora": "11:00", "Precio": 90, "Rueda": "ASCR", "Procedencia": "Registro", "Tasa": None}
                        for v in [90, 92, 90, 92]])
    return l, o

def reconcile(l,o,segment=CORP):
    return conciliar_financiacion(l,o,fecha=DAY,segmento=segment).iloc[0]

def test_repeated_trades_and_legs_preserved():
    l,o=frames()
    before=o.copy(deep=True)
    r=reconcile(l,o)
    assert r.Estado=="Cuadra" and r.Filas==4 and r.Operaciones==2
    assert r.Volumen_salida==180 and r.Volumen_regreso==184 and r.Volumen_bruto==364
    pd.testing.assert_frame_equal(o,before)

def test_reversed_leg_and_lower_return():
    l,o=frames()
    o["Volúmenes"]=[92,90,90,89]
    r=reconcile(l,o)
    assert r.Estado=="Cuadra" and r.Volumen_salida==180 and r.Volumen_regreso==181
    assert r.Metodo=="Pares: inversión conciliada"

def test_no_dividing_by_two_or_fake_match():
    l,o=frames()
    l.loc[0,"Volúmenes"]=181
    r=reconcile(l,o)
    assert r.Estado=="No conciliado" and pd.isna(r.Volumen_salida)
    l.loc[0,"Volúmenes"]=180
    assert reconcile(l,o.iloc[:3]).Estado=="No conciliado"
    l.loc[0,"Cantidad"]=199
    assert reconcile(l,o).Estado=="No conciliado"

def test_public_suffix_and_board_are_scoped():
    l,o=frames(segment=PUB,reference="TFIT123",listing_id="TFIT123_S0E3B_ASCR")
    assert reconcile(l,o,PUB).Estado=="Cuadra"
    o["Rueda"]="ASIM"
    assert conciliar_financiacion(l,o,fecha=DAY,segmento=PUB).Estado.eq("No conciliado").all()

def test_ttv_and_zero_placeholder():
    l,o=frames(kind="TTV",segment=PUB,reference="TUVT123",listing_id="TUVT123_S0E3S_ASCR")
    assert reconcile(l,o,PUB).Tipo=="TTV"
    placeholder=l.copy(); placeholder["Cantidad"]=None; placeholder["Volúmenes"]=0
    r=reconcile(placeholder,o.iloc[:0],PUB)
    assert r.Estado=="Cuadra" and r.Volumen_salida==0 and r.Operaciones==0

def test_report_counts_only_initial_volume():
    from bvc_renta_fija.market_reports import analyze_market
    l,o=frames()
    d=dict(estado="ok",fecha=DAY,segmento=CORP,emisiones_encontradas=1,
           emisiones_consultadas=1,consultas_fallidas=[],limitado=False,filas=len(o))
    m=analyze_market(l,o,fecha=DAY,segmento=CORP,diagnostico=d)
    assert m["reconciliation"][1]==("Simultáneas",180,180,0,"Cuadra")
    assert len(m["ops"])==4 and m["ops"]["Volúmenes"].sum()==364
    assert m["ops"]["Tasa_negociacion"].isna().all()
