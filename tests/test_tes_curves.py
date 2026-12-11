from datetime import date
import pandas as pd
import pytest
from bvc_renta_fija import calcular_curvas_tes
from bvc_renta_fija.market_reports import ReportBuilder, generar_reporte_cierres_tes

SEG = "deuda_publica_segmento_publico"
DAY = "2026-10-26"


def frames():
    identifiers = ["TFIT-A", "TUVT-B", "TCO-C", "TFIT-D", "TFIT-E"]
    l = pd.DataFrame([dict(Identificador_emision=i, Tipo_negociacion="CONTADO",
                           Volúmenes=v, Fecha_consulta=DAY, **{"Fecha de vencimiento": "2027/10/26"})
                      for i,v in zip(identifiers,[400,20,80,0,10])] +
                     [dict(Identificador_emision="TFIT-A", Tipo_negociacion="SIMULTANEA",
                           Volúmenes=900, Fecha_consulta=DAY, **{"Fecha de vencimiento":"2027/10/26"})])
    o = pd.DataFrame([dict(Identificador_emision=i, Tipo_operacion=k,
                          Volúmenes=v, Tasa=r, Fecha=DAY, Segmento=SEG, Hora="10:00",
                          Nemotecnico=i.split("-")[0])
                      for i,k,v,r in [("TFIT-A","Contado",100,10),("TFIT-A","Contado",300,14),
                                      ("TFIT-A","Simultaneo",900,99),("TUVT-B","Contado",20,5),
                                      ("TCO-C","Contado",80,12),("TFIT-E","Contado",10,None)]])
    d=dict(estado="ok",fecha=DAY,segmento=SEG,emisiones_encontradas=5,emisiones_consultadas=5,
           consultas_fallidas=[],limitado=False,filas=len(o))
    return l,o,d


def test_weighting_exact_emission_and_financing_exclusion():
    l,o,d=frames()
    result=calcular_curvas_tes(l,o,fecha=DAY,diagnostico=d).set_index("Identificador_emision")
    assert result.loc["TFIT-A","Tasa_ponderada"] == pytest.approx(13)
    assert result.loc["TFIT-A","Operaciones_contado"] == 2
    assert result.loc["TFIT-A","Volumen_contado"] == 400
    assert result.loc["TFIT-A","Conciliacion"] == "Cuadra"
    assert result.loc["TFIT-A","Plazo_anios"] == pytest.approx(365/365.25)
    assert result.loc["TUVT-B","Tasa_ponderada"] == 5
    assert result.loc["TCO-C","Tasa_ponderada"] == 12
    assert pd.isna(result.loc["TFIT-D","Tasa_ponderada"])
    assert pd.isna(result.loc["TFIT-E","Tasa_ponderada"])
    assert result.loc["TFIT-E","Estado"] == "Tasa ausente en volumen positivo"


def test_negative_volume_invalidates_reference_and_mismatch_visible():
    l,o,d=frames()
    o.loc[0,"Volúmenes"]=-100
    result=calcular_curvas_tes(l,o,fecha=DAY,diagnostico=d).set_index("Identificador_emision")
    assert result.loc["TFIT-A","Estado"] == "Volumen inválido"
    assert result.loc["TFIT-A","Conciliacion"] == "No conciliado"
    assert pd.isna(result.loc["TFIT-A","Tasa_ponderada"])


def test_conflicting_maturity_not_plotted():
    l,o,d=frames()
    l.loc[l.Tipo_negociacion.eq("SIMULTANEA"),"Fecha de vencimiento"]="2028/10/26"
    result=calcular_curvas_tes(l,o,fecha=DAY,diagnostico=d).set_index("Identificador_emision")
    assert result.loc["TFIT-A","Estado"] == "Vencimiento no utilizable"


def test_report_three_panels_and_single_points(tmp_path):
    l,o,d=frames()
    path=ReportBuilder().operaciones_diarias(l,o,fecha=DAY,segmento=SEG,diagnostico=d,
                                            output_html=tmp_path/"curves.html")
    h=path.read_text()
    assert h.count('class="panel tes-family"') == 3
    assert h.count('class="tes-plot"') == 3
    assert "<polyline" not in h
    assert "13,000%" in h and "Tasa ausente en volumen positivo" in h
    assert "Solo un punto" in h and "@@" not in h
    assert "data:image/png;base64," in h


def test_empty_session_and_partial_scope(tmp_path):
    l,o,d=frames()
    l["Volúmenes"]=0
    o=o.iloc[:0]
    d.update(estado="sin_operaciones",filas=0)
    result=calcular_curvas_tes(l,o,fecha=DAY,diagnostico=d)
    assert result["Tasa_ponderada"].isna().all()
    path=ReportBuilder().operaciones_diarias(l,o,fecha=DAY,segmento=SEG,diagnostico=d,output_html=tmp_path/"empty.html")
    assert path.read_text().count("Sin observaciones válidas") == 3
    with pytest.raises(ValueError,match="Cobertura"):
        calcular_curvas_tes(l,o,fecha=DAY,diagnostico=None)


def test_convenience_method_uses_public_segment(tmp_path):
    l,o,d=frames()
    class Client:
        last_operations_diagnostics=d
        def get_deuda_publica_segmento_publico(self,fecha):
            assert fecha == date.fromisoformat(DAY)
            return l
        def get_operaciones_dia(self,fecha,segmento,nemotecnico):
            assert segmento == SEG and fecha == date.fromisoformat(DAY)
            return o
    path=generar_reporte_cierres_tes(Client(),fecha=DAY,output_html=tmp_path/"report.html")
    assert path.exists()
