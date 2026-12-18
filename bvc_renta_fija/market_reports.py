"""Auditable market report from the official BVC listing and operations."""
from __future__ import annotations

from datetime import date, datetime
from html import escape
from pathlib import Path
from importlib.resources import files
from base64 import b64encode
from zoneinfo import ZoneInfo
import math
from decimal import Decimal, InvalidOperation
import re
import unicodedata

import pandas as pd

from .market_template import TEMPLATE
from .cdt_rates import conciliar_tasas_cdt
from .funding import conciliar_financiacion, curva_simultaneas
from .tes_curves import SEGMENT as TES_SEGMENT, render_curves

SEGMENTS = {"deuda_corporativa": "Deuda corporativa", "deuda_publica_segmento_publico": "Deuda pública · segmento público", "deuda_publica_segmento_privado": "Deuda pública · segmento privado"}
ID = "Identificador_emision"
VOL = "Volúmenes"
META = ["Emisor", "Fecha de vencimiento", "Indice", "Periodicidad", "Tasa facial", "Clase de título"]
BUCKETS = ["0–365 días", ">365 días–1,5 años", ">1,5–2 años", ">2–5 años", ">5–10 años", ">10 años", "Vencido", "Sin fecha"]


def _date(value):
    if value is None:
        return datetime.now(ZoneInfo("America/Bogota")).date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _txt(value):
    return "" if value is None or pd.isna(value) else str(value)


def _key(value):
    return "".join(c for c in unicodedata.normalize("NFKD", _txt(value)).upper().strip() if not unicodedata.combining(c))


def _num(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _money(value, scale=1e6, digits=1):
    if value is None or not math.isfinite(float(value)):
        return "—"
    return f"{value/scale:,.{digits}f}".translate(str.maketrans({",": ".", ".": ","}))


def _raw(value):
    """Format source numbers as es-CO without changing their numeric value."""
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return "—"
    if not number.is_finite():
        return "—"
    fixed = format(number, "f")
    whole, _, frac = fixed.partition(".")
    frac = frac.rstrip("0")
    grouped = f"{int(whole):,}".replace(",", ".")
    if whole.startswith("-") and int(whole) == 0 and frac:
        grouped = "-" + grouped
    return grouped + ("," + frac if frac else "")


def _rate(value):
    return _raw(value)


def _index(value):
    k = _key(value)
    if k in ("FS", "TASA FIJA"):
        return "Tasa fija (FS)"
    if k in ("IB1", "IBR"):
        return "IBR / IB1"
    return k if k not in ("", "-", "NAN", "NONE", "SIN INDICE") else "Sin índice"


def _family(value):
    k = _key(value)
    if k.startswith("CONTADO"):
        return "Contado"
    if k.startswith("SIMULTAN"):
        return "Simultáneas"
    if k.startswith("REPO"):
        return "Repo"
    if k.startswith("TTV"):
        return "TTV"
    return _txt(value) or "Sin clasificar"


def _market(value):
    k = _key(value)
    return {"CONTADO PRIMARIO": "Primario", "CONTADO SECUNDARIO": "Secundario"}.get(k, "No determinado")


def _bucket(value, fecha):
    try:
        dt = pd.to_datetime(value, errors="coerce")
        if pd.isna(dt):
            return "Sin fecha"
        d = (dt.date() - fecha).days
    except (TypeError, ValueError):
        return "Sin fecha"
    if d < 0:
        return "Vencido"
    return next((label for cutoff, label in zip([365, 365.25*1.5, 365.25*2, 365.25*5, 365.25*10], BUCKETS) if d <= cutoff), ">10 años")


def _total(frame):
    return float(frame["_vol"].sum()) if not frame["_vol"].isna().any() else None


def _group(frame, col):
    return {str(k): _total(g) for k, g in frame.groupby(col, dropna=False, sort=False)}


def _one(group, col):
    values = {_txt(v).strip() for v in group[col] if _txt(v).strip()}
    return next(iter(values)) if len(values) == 1 else ""


def analyze_market(listado, operaciones, *, fecha, segmento, diagnostico=None, nemotecnico=None, permitir_parcial=False):
    """One row per source operation; exact issuance metadata, no invented trades."""
    day = _date(fecha)
    if segmento not in SEGMENTS:
        raise ValueError("Segmento no reconocido")
    l, o = listado.copy(), operaciones.copy()
    lrequired = {ID, "Tipo_negociacion", VOL, "Fecha_consulta"}
    orequired = {ID, "Tipo_operacion", VOL, "Fecha", "Segmento"}
    if l.empty and not set(l.columns):
        l = pd.DataFrame(columns=sorted(lrequired))
    if o.empty and not set(o.columns):
        o = pd.DataFrame(columns=sorted(orequired))
    for f, required, col in [(l, lrequired, "Fecha_consulta"), (o, orequired, "Fecha")]:
        if not required.issubset(f.columns):
            raise ValueError(f"Faltan campos: {sorted(required-set(f.columns))}")
        if not f[col].map(_txt).eq(day.isoformat()).all():
            raise ValueError("El conjunto contiene fechas ajenas a la sesión")
        if not f[ID].map(_txt).str.strip().ne("").all():
            raise ValueError("Identificador de emisión ausente")
        if not f.empty and "Segmento" in f and not f["Segmento"].eq(segmento).all():
            raise ValueError("El conjunto contiene segmentos ajenos al solicitado")
        f["_vol"] = f[VOL].map(_num).astype(float)
    if nemotecnico:
        symbol = nemotecnico.strip().upper()
        if not symbol:
            raise ValueError("NEMO vacío")
        def matches(v):
            s = str(v).upper()
            return s == symbol or s.split("-", 1)[0] == symbol
        l, o = l[l[ID].map(matches)].copy(), o[o[ID].map(matches)].copy()
    d = dict(diagnostico or operaciones.attrs.get("diagnostics", {}))
    # get_operaciones_dia diagnostics are single-segment, not all-market totals.
    found, attempted = d.get("emisiones_encontradas"), d.get("emisiones_consultadas")
    state = d.get("estado", "no_verificado")
    valid = (state in {"ok", "sin_operaciones", "sin_emisiones"} and found == attempted == l[ID].nunique()
             and d.get("fecha") == day.isoformat() and d.get("segmento") == segmento
             and not d.get("consultas_fallidas") and not d.get("limitado")
             and d.get("filas") == len(o) and set(o[ID]).issubset(set(l[ID]))
             and (state == "ok" if len(o) else state in {"sin_operaciones", "sin_emisiones"}))
    if not valid and not permitir_parcial:
        raise ValueError("Cobertura no verificada; usar permitir_parcial=True solo para un borrador")
    # Listing-only verification is valid only when every omitted identifier is
    # explicitly zero in both amount fields; never trust diagnostics alone.
    omitted = d.get("identificadores_cero_verificado", [])
    if omitted or d.get("emisiones_omitidas_cero", 0):
        from .client import BVCRentaFija
        zeros = BVCRentaFija._emisiones_cero_verificado(l)
        valid = (valid and len(set(omitted)) == d.get("emisiones_omitidas_cero")
                 and set(omitted).issubset(zeros) and not set(omitted).intersection(o[ID]))
        if not valid and not permitir_parcial:
            raise ValueError("Cobertura de emisiones sin negociación no verificada")
    for col in META:
        if col not in l:
            l[col] = ""
    l["_family"] = l["Tipo_negociacion"].map(_family)
    l["_market"] = l["Tipo_negociacion"].map(_market)
    l["_index"] = l["Indice"].map(_index)
    l["_bucket"] = l["Fecha de vencimiento"].map(lambda v: _bucket(v, day))
    o["_family"] = o["Tipo_operacion"].map(_family)
    warnings = []
    if omitted:
        warnings.append(f"{len(omitted)} emisiones se verificaron sin negociación mediante cantidad y volumen explícitamente cero en el listado BVC; no se consultó su detalle lvl-3.")
    if segmento != "deuda_corporativa":
        warnings.append("Confirme la homogeneidad de la unidad de volumen en deuda pública, especialmente UVR y bonos externos; no se agregan cantidades nominales.")
    metadata = {}
    ambiguous = 0
    for ident, g in l.groupby(ID, sort=False):
        meta = {col: _one(g, col) for col in META}
        if any(len({_txt(v).strip() for v in g[col] if _txt(v).strip()}) > 1 for col in META):
            ambiguous += 1
        markets = set(g.loc[g["_family"].eq("Contado"), "_market"])
        meta["_market"] = next(iter(markets)) if len(markets) == 1 else "No determinado"
        metadata[ident] = meta
    if ambiguous:
        warnings.append(f"{ambiguous} emisiones tienen metadatos discordantes; se omiten los atributos en conflicto.")
    for col in META:
        o[col] = o[ID].map(lambda v: metadata.get(v, {}).get(col, ""))
    o["_market"] = [metadata.get(v, {}).get("_market", "No determinado") if k == "Contado" else "No aplica" for v,k in zip(o[ID],o["_family"])]
    # Preserve raw BVC rate; reconcile only exact corporate CDT issues.
    o = conciliar_tasas_cdt(l, o)
    resolved = o["Mercado_conciliado"].ne("No determinado")
    o.loc[resolved, "_market"] = o.loc[resolved, "Mercado_conciliado"]
    inferred = int(o["Fuente_tasa"].eq("Facial (primario conciliado)").sum())
    if inferred:
        warnings.append(f"{inferred} tasas de CDT de primario se obtuvieron de la tasa facial tras conciliar cantidad y volumen por emisión y mercado; no son tasas publicadas de negociación.")
    o["_index"] = o["Indice"].map(_index)
    o["_bucket"] = o["Fecha de vencimiento"].map(lambda v: _bucket(v, day))
    lc, oc = l[l["_family"].eq("Contado")], o[o["_family"].eq("Contado")]
    totals_l, totals_o = _group(l,"_family"), _group(o,"_family")
    funding = conciliar_financiacion(l, o, fecha=day.isoformat(), segmento=segmento)
    curve = curva_simultaneas(o, funding)
    simultaneous = o.loc[o["_family"].eq("Simultáneas")]
    if not simultaneous.empty and curve.empty:
        warnings.append("Simultáneas: no hay curva de financiación verificable; faltan campos publicados o conciliación de puntas.")
    reconciliation = []
    for k in dict.fromkeys(["Contado", *totals_l, *totals_o]):
        a, b = totals_l.get(k,0), totals_o.get(k,0)
        fg = funding.loc[funding["Tipo"].eq(k)]
        if not fg.empty:
            b = float(fg["Volumen_salida"].sum()) if fg["Estado"].eq("Cuadra").all() else None
        diff = b-a if a is not None and b is not None else None
        reconciliation.append((k,a,b,diff,"Cuadra" if diff is not None and abs(diff)<=1 else "No conciliado"))
    for kind, g in funding.groupby("Tipo"):
        if g["Estado"].eq("Cuadra").all():
            warnings.append(f"{kind}: {int(g['Filas'].sum())} puntas BVC, {int(g['Operaciones'].sum())} pares conciliados; salida {_raw(g['Volumen_salida'].sum())}, regreso {_raw(g['Volumen_regreso'].sum())}. Se contabiliza solo la salida.")
        else:
            warnings.append(f"{kind}: no se pudo conciliar la salida de todas las referencias; se conservan las puntas originales, sin imputar tasas ni dividir volúmenes por dos.")
    if any(row[-1] != "Cuadra" for row in reconciliation):
        warnings.append("Diferencias entre listado y detalle: no se corrigen por factores ni se suman operaciones de financiación al contado.")
    if (l["_vol"].isna().any() or o["_vol"].isna().any()):
        warnings.append("Volúmenes ausentes o inválidos: los agregados afectados se presentan sin cifra.")
    primary = lc[lc["_market"].eq("Primario")]
    result = {"date": day.isoformat(), "segment": segmento, "nemo":nemotecnico, "valid":valid, "state":state,
              "diagnostic":d, "listing":l, "ops":o, "cash_l":_total(lc), "cash_o":_total(oc),
              "cash_count":len(oc), "reconciliation":reconciliation,"funding":funding,"funding_curve":curve,"warnings":warnings,
              "index":_group(lc,"_index"), "market":_group(lc,"_market"),
              "primary":_group(primary,"Emisor"), "issuer":_group(lc,"Emisor"),
              "unknown_market":int(oc["_market"].eq("No determinado").sum()),
              "bucket":{b:_group(lc[lc["_bucket"].eq(b)],"_market") for b in BUCKETS},
              "index_market":{k:_group(g,"_market") for k,g in lc.groupby("_index")},
              "intraday":_group(oc.assign(_hour=oc.get("Hora",pd.Series(index=oc.index,dtype=str)).map(lambda v: _txt(v)[:2]+":00" if re.match(r"^\d{2}:\d{2}",_txt(v)) else "Sin hora")),"_hour")}
    return result


def _bars(values, unit, limit=10, chronological=False):
    pairs = (sorted(values.items()) if chronological else sorted(values.items(), key=lambda p: p[1] if p[1] is not None else -math.inf, reverse=True))[:limit]
    top = max([v for _,v in pairs if v is not None and v>0]+[1])
    return "".join(f'<div class="barrow"><span>{escape(k or "Sin dato")}</span><div class="track"><i style="width:{max(0, min(100,(v or 0)/top*100)):.2f}%"></i></div><b>{_money(v)}</b></div>' for k,v in pairs) or '<p class="muted">Sin datos</p>'


def _table(headers, rows, *, table_id="", cls="", numeric_columns=()):
    h = "".join(f"<th scope='col'>{escape(str(x))}</th>" for x in headers)
    def cell(index, value):
        display = _txt(value)
        if index in numeric_columns:
            # Preserve numeric CSV values: decimal comma, no thousands marks.
            raw = "" if display == "—" else display.replace(".", "")
            return f'<td class="numeric" data-raw="{escape(raw, quote=True)}">{escape(display)}</td>'
        return f"<td>{escape(display)}</td>"
    body = "".join("<tr>"+"".join(cell(i,x) for i,x in enumerate(row))+"</tr>" for row in rows)
    return f'<div class="tablewrap"><table id="{escape(table_id)}" class="{escape(cls)}"><thead><tr>{h}</tr></thead><tbody>{body}</tbody></table></div>'


def _render(m, brand, unidad):
    o = m["ops"]
    def card(label,value,sub):
        return f'<div class="kpi"><div class="eyebrow">{escape(label)}</div><strong>{escape(value)}</strong><small>{escape(sub)}</small></div>'
    cards = "".join([card("Contado · listado",_money(m["cash_l"]),f"Millones · {unidad}"),card("Contado · detalle",_money(m["cash_o"]),f"Millones · {unidad}"),card("Operaciones de contado",f'{m["cash_count"]:,}'.replace(",","."),"Filas lvl-3"),card("Emisiones verificadas",f'{m["diagnostic"].get("emisiones_consultadas","—")} / {m["diagnostic"].get("emisiones_encontradas","—")}',"Cobertura técnica")])
    rec = _table(["Tipo", "Listado · MM", "Detalle · MM", "Diferencia · MM", "Estado"],[(k,_money(a),_money(b),_money(diff),s) for k,a,b,diff,s in m["reconciliation"]])
    bucket = _table(["Plazo remanente", "Primario", "Secundario", "No determinado"],[(k,*[_money(v.get(x,0)) for x in ("Primario","Secundario","No determinado")]) for k,v in m["bucket"].items()])
    index_matrix = _table(["Índice", "Primario", "Secundario", "No determinado"],[(k,*[_money(v.get(x,0)) for x in ("Primario","Secundario","No determinado")]) for k,v in m["index_market"].items()])
    curve = m["funding_curve"]
    funding_curve = _table(["Plazo (días)", "Operaciones", "Salida · MM", "Tasa mínima", "Tasa máxima", "Tasa ponderada"],
        [(_raw(r.Plazo_dias), _raw(r.Operaciones), _money(float(r.Volumen_salida)), _rate(r.Tasa_min), _rate(r.Tasa_max), _rate(r.Tasa_ponderada)) for r in curve.itertuples()])
    if curve.empty:
        funding_curve = '<p class="note">Sin curva verificable: requiere puntas, tasas y plazos publicados y volúmenes conciliados.</p>'
    detail=[]
    for _, row in o.iterrows():
        get=lambda col: _txt(row.get(col))
        detail.append([get("Fecha"),get("Hora"),get("_family"),get("_market"),get("Nemotecnico"),get(ID),get("Emisor"),get("Fecha de vencimiento"),get("_index"),get("Periodicidad"),_rate(row.get("Tasa facial")),_rate(row.get("Tasa")),_rate(row.get("Tasa_negociacion")),_rate(row.get("Precio")),_raw(row.get("Cantidad")),_raw(row.get(VOL)),get("Rueda"),get("Procedencia"),get("Fuente_tasa"),get("Punta"),get("Fecha_cumplimiento"),_rate(row.get("Tasa_interes")),_raw(row.get("Plazo_dias"))])
    details=_table(["Fecha","Hora","Tipo","Mercado","NEMO","Emisión exacta","Emisor","Vencimiento","Índice","Periodicidad","Tasa facial¹","Tasa BVC¹","Tasa conciliada¹","Precio¹","Cantidad BVC","Volumen BVC","Rueda","Procedencia","Fuente tasa","Punta","Fecha cumplimiento","Tasa interés financiación¹","Plazo días"],detail,table_id="trades",cls="trades",numeric_columns=(10,11,12,13,14,15,21,22))
    types="".join(f'<option>{escape(k)}</option>' for k in sorted(set(o["_family"])))
    status="Cobertura técnica verificada" if m["valid"] else "BORRADOR · cobertura no verificada"
    notes=[f'{len(o)} filas de operaciones; {len(m["listing"])} filas de listado. {m["unknown_market"]} operaciones de contado sin clasificación primaria/secundaria inequívoca.', *m["warnings"]]
    brand_lockup = escape(brand)
    if brand == "Frontera Eficiente":
        raw = files("bvc_renta_fija").joinpath("assets/lockup_frontera_eficiente.png").read_bytes()
        brand_lockup = f'<img class="brand-logo" src="data:image/png;base64,{b64encode(raw).decode("ascii")}" alt="Frontera Eficiente — Inteligencia Financiera en Acción">'
    replacements={"TES_CURVES":render_curves(m,unidad) if m["segment"] == TES_SEGMENT else "", "BRAND_LOCKUP":brand_lockup,"BRAND":escape(brand),"DATE":m["date"],"SEGMENT":escape(SEGMENTS[m["segment"]]),"SCOPE":escape(m["nemo"] or "Todas las emisiones"),"STATUS":status,"STATUS_CLASS":"good" if m["valid"] else "warn","UNIT":escape(unidad),"CARDS":cards,"RECON":rec,"FUNDING_CURVE":funding_curve,"INDEX":_bars(m["index"],unidad),"MARKET":_bars(m["market"],unidad),"ISSUER":_bars(m["issuer"],unidad,8),"PRIMARY":_bars(m["primary"],unidad,5),"BUCKET":bucket,"INDEX_MATRIX":index_matrix,"INTRADAY":_bars(m["intraday"],unidad,24,chronological=True),"SESSION":"Intradiario · sujeto a actualización" if m["date"]==_date(None).isoformat() else "Sesión histórica · no equivale a cierre oficial","NOTES":"".join(f"<li>{escape(x)}</li>" for x in notes),"DETAIL":details,"OPTIONS":types,"GENERATED":datetime.now(ZoneInfo("America/Bogota")).strftime("%Y-%m-%d %H:%M COT"),"COUNT":_raw(len(o))}
    return re.sub(r"@@([A-Z_]+)@@",lambda x: replacements[x.group(1)],TEMPLATE)


class ReportBuilder:
    def __init__(self, brand="Frontera Eficiente"):
        self.brand=brand

    def operaciones_diarias(self, listado, operaciones, *, fecha, segmento, output_html, diagnostico=None, nemotecnico=None, permitir_parcial=False, unidad_volumen="Unidad BVC"):
        m=analyze_market(listado,operaciones,fecha=fecha,segmento=segmento,diagnostico=diagnostico,nemotecnico=nemotecnico,permitir_parcial=permitir_parcial)
        path=Path(output_html)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(_render(m,self.brand,unidad_volumen),encoding="utf-8")
        return path


def generar_reporte_operaciones_dia(cliente, *, fecha=None, segmento="deuda_corporativa", nemotecnico=None, output_html=None, permitir_parcial=False, unidad_volumen="Unidad BVC"):
    day=_date(fecha)
    if segmento not in SEGMENTS:
        raise ValueError("Segmento no reconocido")
    listado=getattr(cliente,"get_"+segmento)(fecha=day)
    operaciones=cliente.get_operaciones_dia(fecha=day,segmento=segmento,nemotecnico=nemotecnico)
    return ReportBuilder().operaciones_diarias(listado,operaciones,fecha=day,segmento=segmento,nemotecnico=nemotecnico,diagnostico=cliente.last_operations_diagnostics,output_html=output_html or f"frontera_{segmento}_{day.isoformat()}.html",permitir_parcial=permitir_parcial,unidad_volumen=unidad_volumen)


def generar_reporte_cierres_tes(cliente, *, fecha=None, output_html=None,
                                 nemotecnico=None, permitir_parcial=False,
                                 unidad_volumen="Unidad BVC"):
    """Generate the public debt report including TFIT, TUVT and TCO observed curves."""
    day = _date(fecha)
    return generar_reporte_operaciones_dia(
        cliente, fecha=day, segmento=TES_SEGMENT, nemotecnico=nemotecnico,
        output_html=output_html or f"frontera_curvas_tes_{day.isoformat()}.html",
        permitir_parcial=permitir_parcial, unidad_volumen=unidad_volumen)

