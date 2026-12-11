from datetime import date
import pandas as pd
import pytest
from bvc_renta_fija.market_reports import analyze_market, ReportBuilder


def frames():
    ident='CDT-X'
    l=pd.DataFrame([{'Identificador_emision':ident,'Tipo_negociacion':k,'Volúmenes':v,'Fecha_consulta':'2026-10-26','Emisor':'<script>alert(1)</script>','Indice':'FS','Fecha de vencimiento':'2027/10/26'} for k,v in [('CONTADO PRIMARIO',50),('CONTADO SECUNDARIO',50),('SIMULTANEAS',20)]])
    o=pd.DataFrame([{'Identificador_emision':ident,'Tipo_operacion':k,'Volúmenes':v,'Fecha':'2026-10-26','Segmento':'deuda_corporativa','Nemotecnico':'CDT','Tasa':None,'Cantidad':v,'Hora':'10:00'} for k,v in [('Contado',50),('Contado',50),('Simultaneo',40)]])
    d=dict(estado='ok',fecha='2026-10-26',segmento='deuda_corporativa',emisiones_encontradas=1,emisiones_consultadas=1,consultas_fallidas=[],limitado=False,filas=3)
    return l,o,d


def test_no_many_to_many_join_or_financing_double_count():
    l,o,d=frames(); m=analyze_market(l,o,fecha=date(2026,10,26),segmento='deuda_corporativa',diagnostico=d)
    assert len(m['ops'])==3 and m['cash_l']==100 and m['cash_o']==100
    assert m['market']=={'Primario':50,'Secundario':50}
    assert m['unknown_market']==2 and m['reconciliation'][1][-1]=='No conciliado'


def test_fail_closed_and_date_scope():
    l,o,d=frames()
    with pytest.raises(ValueError,match='Cobertura'):
        analyze_market(l,o,fecha='2026-10-26',segmento='deuda_corporativa')
    o.loc[0,'Fecha']='2026-10-25'
    with pytest.raises(ValueError,match='fechas'):
        analyze_market(l,o,fecha='2026-10-26',segmento='deuda_corporativa',diagnostico=d)


def test_html_escaping_and_offline(tmp_path):
    l,o,d=frames(); p=ReportBuilder().operaciones_diarias(l,o,fecha='2026-10-26',segmento='deuda_corporativa',diagnostico=d,output_html=tmp_path/'r.html')
    h=p.read_text(); assert '&lt;script&gt;alert(1)&lt;/script&gt;' in h
    assert '<script>alert(1)</script>' not in h and 'src="http' not in h
    assert 'No determinado' in h and 'No conciliado' in h and '@@' not in h


def test_missing_volume_is_not_zero():
    l,o,d=frames(); o.loc[0,'Volúmenes']=None
    m=analyze_market(l,o,fecha='2026-10-26',segmento='deuda_corporativa',diagnostico=d)
    assert m['cash_o'] is None and m['reconciliation'][0][-1]=='No conciliado'


def test_exact_nemo_scope_and_zero_trades():
    l,o,d=frames(); m=analyze_market(l,o,fecha='2026-10-26',segmento='deuda_corporativa',diagnostico=d,nemotecnico='CDT-X')
    assert len(m['ops'])==3
    empty=o.iloc[:0]; d.update(estado='sin_operaciones',filas=0)
    assert analyze_market(l,empty,fecha='2026-10-26',segmento='deuda_corporativa',diagnostico=d)['cash_count']==0


def test_official_brand_lockup_is_packaged(tmp_path):
    from importlib.resources import files
    import hashlib, base64, re
    l,o,d=frames()
    p=ReportBuilder().operaciones_diarias(l,o,fecha="2026-10-26",segmento="deuda_corporativa",diagnostico=d,output_html=tmp_path/"r.html")
    h=p.read_text()
    embedded=base64.b64decode(re.search(r"data:image/png;base64,([A-Za-z0-9+/=]+)",h).group(1))
    assert embedded == files("bvc_renta_fija").joinpath("assets/lockup_frontera_eficiente.png").read_bytes()
    assert hashlib.sha256(embedded).hexdigest() == "e42c3d88da039bbd730a4c08fbc8a305e70d37dbd6c62257fb7ed4bac4f8461d"
    assert "#0B1F3B" in h and "Un producto de Frontera Eficiente" in h


def test_colombian_number_format_and_csv_raw_values(tmp_path):
    from bvc_renta_fija.market_reports import _raw
    from decimal import Decimal
    assert _raw(1250000000.5) == "1.250.000.000,5"
    assert _raw(Decimal("12345678901234567890.123456")) == "12.345.678.901.234.567.890,123456"
    assert _raw(-0.025) == "-0,025"
    assert _raw(1e-7) == "0,0000001"
    assert _raw(None) == "—"
    assert _raw(float("nan")) == "—"
    l,o,d=frames()
    o.loc[0,"Cantidad"]=1250000000
    o["Volúmenes"] = o["Volúmenes"].astype(float)
    o.loc[0,"Volúmenes"]=1250000000.5
    o.loc[0,"Tasa"]=13.1234
    path=ReportBuilder().operaciones_diarias(l,o,fecha="2026-10-26",segmento="deuda_corporativa",diagnostico=d,output_html=tmp_path/"r.html")
    h=path.read_text()
    assert 'data-raw="1250000000,5">1.250.000.000,5</td>' in h
    assert 'data-raw="1250000000">1.250.000.000</td>' in h
    assert 'data-raw="13,1234">13,1234</td>' in h
    assert 'cell(c.dataset.raw??c.textContent)' in h
