"""Observed BVC sovereign yield curves: cash trades weighted by traded volume."""
from __future__ import annotations

from html import escape
from math import fsum, isfinite
import pandas as pd

FAMILIES = {
    "TFIT": "TES tasa fija COP",
    "TUVT": "TES UVR · tasa real",
    "TCO": "Títulos de corto plazo (TCO)",
}
SEGMENT = "deuda_publica_segmento_publico"
ID = "Identificador_emision"
VOL = "Volúmenes"
COLUMNS = ["Familia", ID, "Nemotecnico", "Vencimiento", "Plazo_dias",
           "Plazo_anios", "Tasa_ponderada", "Tasa_min", "Tasa_max",
           "Operaciones_contado", "Operaciones_ponderadas", "Volumen_contado",
           "Volumen_ponderado", "Volumen_listado", "Diferencia_volumen",
           "Conciliacion", "Estado"]


def _family(identifier):
    symbol = str(identifier).split("-", 1)[0].strip().upper()
    return next((family for family in FAMILIES if symbol.startswith(family)), None)


def _finite(value):
    try:
        number = float(value)
        return number if isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _sum_volume(values):
    numbers = [_finite(v) for v in values]
    if any(v is None or v < 0 for v in numbers):
        return None
    return fsum(numbers)


def _summarize(m):
    """Compute from validated listing and operation tape; keep untraded references."""
    if m["segment"] != SEGMENT:
        raise ValueError("Curvas disponibles únicamente para deuda pública, segmento público")
    day = pd.Timestamp(m["date"]).date()
    listing, tape = m["listing"], m["ops"]
    rows = []
    # The listing is aggregated by negotiation type, never join trades to each row.
    for ident in dict.fromkeys([*listing[ID], *tape[ID]]):
        family = _family(ident)
        if family is None:
            continue
        meta = listing.loc[listing[ID].eq(ident)]
        cash_listing = meta.loc[meta["_family"].eq("Contado")]
        cash = tape.loc[tape[ID].eq(ident) & tape["_family"].eq("Contado")]
        dates = set()
        for value in meta.get("Fecha de vencimiento", []):
            parsed = pd.to_datetime(value, errors="coerce")
            if not pd.isna(parsed):
                dates.add(parsed.date())
        maturity = next(iter(dates)) if len(dates) == 1 else None
        days = (maturity-day).days if maturity is not None else None
        # Treat missing/negative volume as invalid, never silently impute.
        vols = [_finite(v) for v in cash[VOL]]
        rates = [_finite(v) for v in cash.get("Tasa", pd.Series(index=cash.index, dtype=float))]
        eligible = [(r, v) for r, v in zip(rates, vols) if r is not None and v is not None and v > 0]
        weighted_vol = fsum(v for _, v in eligible)
        volume = _sum_volume(vols)
        listed = _sum_volume(cash_listing[VOL]) if not cash_listing.empty else None
        diff = volume-listed if volume is not None and listed is not None else None
        reconciliation = "Cuadra" if diff is not None and abs(diff) <= 1 else "No conciliado"
        rate = low = high = None
        if cash.empty:
            state = "Sin operaciones de contado" if listed in (None, 0) else "Sin detalle de contado"
        elif any(v is None or v < 0 for v in vols):
            state = "Volumen inválido"
        elif any(v > 0 and r is None for r, v in zip(rates, vols)):
            state = "Tasa ausente en volumen positivo"
        elif not eligible:
            state = "Sin volumen positivo con tasa"
        else:
            rate = fsum(r * (v / weighted_vol) for r, v in eligible)
            low, high = min(r for r, _ in eligible), max(r for r, _ in eligible)
            state = "Observado" if days is not None and days > 0 else "Vencimiento no utilizable"
        rows.append([family, ident, str(ident).split("-",1)[0].upper(),
                     maturity.isoformat() if maturity else None, days,
                     days / 365.25 if days is not None else None,
                     rate, low, high, len(cash), len(eligible), volume, weighted_vol,
                     listed, diff, reconciliation, state])
    result = pd.DataFrame(rows, columns=COLUMNS)
    result = result.sort_values(["Familia", "Plazo_dias", ID], kind="stable", na_position="last").reset_index(drop=True)
    result.attrs.update(fecha=m["date"], fuente="BVC lvl-2 y lvl-3",
                        cobertura_verificada=m["valid"], metodologia="Tasa ponderada por volumen de contado; ACT/365.25")
    return result


def calcular_curvas_tes(listado, operaciones, *, fecha, diagnostico=None,
                        nemotecnico=None, permitir_parcial=False):
    """Return the exact-emission observations, including references without trades.

    The published rate is in BVC's original percentage units. No zero-coupon
    fit, interpolation, official close, or financing operations are inferred.
    A reference with incomplete positive-volume rates is not plotted.
    """
    from .market_reports import analyze_market
    m = analyze_market(listado, operaciones, fecha=fecha, segmento=SEGMENT,
                       diagnostico=diagnostico, nemotecnico=nemotecnico,
                       permitir_parcial=permitir_parcial)
    return _summarize(m)


def _fmt(value, decimals=3, scale=1):
    value = _finite(value)
    return "—" if value is None else f"{value/scale:,.{decimals}f}".translate(str.maketrans({",": ".", ".": ","}))


def _chart(frame, family):
    points = frame.loc[frame["Estado"].eq("Observado")].sort_values("Plazo_anios")
    if points.empty:
        return '<div class="curve-empty">Sin observaciones válidas de contado para esta sesión.</div>'
    xvals = points["Plazo_anios"].tolist()
    yvals = points["Tasa_ponderada"].tolist()
    x_max = max(max(xvals)*1.08, 0.05)
    ymin, ymax = min(yvals), max(yvals)
    pad = max((ymax-ymin)*0.12, 0.05)
    ymin, ymax = ymin-pad, ymax+pad
    left, top, width, height = 74, 20, 650, 190
    def sx(v): return left + v/x_max*width
    def sy(v): return top + (ymax-v)/(ymax-ymin)*height
    parts = [f'<svg class="tes-plot" viewBox="0 0 760 262" role="img" aria-label="{escape(FAMILIES[family])}: tasa promedio ponderada por volumen frente a años al vencimiento"><title>{escape(FAMILIES[family])}</title>']
    for i in range(5):
        y = ymin+(ymax-ymin)*i/4
        py = sy(y)
        parts.append(f'<line x1="{left}" x2="{left+width}" y1="{py:.2f}" y2="{py:.2f}" stroke="#E2E8F0"/><text x="{left-9}" y="{py+4:.2f}" text-anchor="end">{_fmt(y,2)}%</text>')
        x = x_max*i/4
        px = sx(x)
        parts.append(f'<line x1="{px:.2f}" x2="{px:.2f}" y1="{top}" y2="{top+height}" stroke="#E2E8F0"/><text x="{px:.2f}" y="{top+height+19}" text-anchor="middle">{_fmt(x,2)}</text>')
    # Lines are visual guides between observations only, not estimated rates.
    # If multiple securities have the same maturity, retain all points, no line.
    if len(points) > 1 and points["Plazo_anios"].is_unique:
        coords = " ".join(f"{sx(x):.2f},{sy(y):.2f}" for x,y in zip(xvals,yvals))
        parts.append(f'<polyline points="{coords}" fill="none" stroke="#1D63ED" stroke-width="1.6" stroke-dasharray="5 4"/>')
    for _, row in points.iterrows():
        x, y = sx(row["Plazo_anios"]), sy(row["Tasa_ponderada"])
        label = (f'{row["Nemotecnico"]} · {_fmt(row["Plazo_anios"],3)} años · '
                 f'{_fmt(row["Tasa_ponderada"])}% · {_fmt(row["Volumen_ponderado"],1,1e6)} MM unidad BVC · '
                 f'{row["Operaciones_ponderadas"]} operaciones')
        parts.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4.8" fill="#1D63ED" stroke="#FFFFFF" stroke-width="1.5"><title>{escape(label)}</title></circle>')
    parts.append(f'<text x="{left+width/2}" y="253" text-anchor="middle">Años al vencimiento · ACT/365,25</text></svg>')
    return "".join(parts)


def render_curves(m, unit):
    data = _summarize(m)
    def row(values):
        return "<tr>"+"".join(f"<td>{escape(str(v))}</td>" for v in values)+"</tr>"
    sections = ['<section class="tes-curves"><div class="sectiontitle"><h2>Curvas de deuda pública · tasas negociadas</h2><small>Fuente: BVC · contado</small></div>',
                '<p class="note">Tasa ponderada = Σ(tasa × volumen) / Σ(volumen). Cada punto representa una emisión exacta; plazo ACT/365,25. Se excluyen repos, simultáneas y TTV. Las tasas UVR son reales, no nominales. No son curvas cero cupón ni cierres oficiales. Las líneas discontinuas solo conectan observaciones, sin estimación ni extrapolación.</p>']
    if not m["valid"]:
        sections.append('<p class="warning">BORRADOR: cobertura incompleta; las observaciones no representan necesariamente toda la negociación.</p>')
    for family, label in FAMILIES.items():
        f = data.loc[data["Familia"].eq(family)]
        plotted = f.loc[f["Estado"].eq("Observado")]
        vol = _sum_volume(f["Volumen_contado"])
        note = f'{len(plotted)} de {len(f)} referencias observadas · {int(f["Operaciones_contado"].sum())} operaciones contado · {_fmt(vol,1,1e6)} MM {unit}.'
        if len(plotted) == 1:
            note += " Solo un punto: no se construye una línea."
        if not f.empty and f["Conciliacion"].ne("Cuadra").any():
            note += " Revisar diferencias entre listado y detalle."
        sections.append(f'<section class="panel tes-family"><h3>{escape(label)}</h3><p class="note">{escape(note)}</p>{_chart(f,family)}')
        headers = ["Referencia", "Vencimiento", "Años", "Tasa pond. %", "Mín. %", "Máx. %",
                   "Ops válidas/contado", f"Vol. detalle MM {unit}", "Vol. ponderado MM",
                   "Vol. listado MM", "Estado / conciliación"]
        table = '<div class="tablewrap"><table class="tes-table"><thead><tr>'+ "".join(f'<th scope="col">{escape(h)}</th>' for h in headers)+'</tr></thead><tbody>'
        for _, r in f.iterrows():
            table += row([r[ID], r["Vencimiento"] or "—", _fmt(r["Plazo_anios"],3),
                          _fmt(r["Tasa_ponderada"]), _fmt(r["Tasa_min"]), _fmt(r["Tasa_max"]),
                          f'{r["Operaciones_ponderadas"]}/{r["Operaciones_contado"]}',
                          _fmt(r["Volumen_contado"],1,1e6), _fmt(r["Volumen_ponderado"],1,1e6),
                          _fmt(r["Volumen_listado"],1,1e6), f'{r["Estado"]} · {r["Conciliacion"]}'])
        sections.append(table+'</tbody></table></div></section>')
    sections.append('</section>')
    return "".join(sections)
