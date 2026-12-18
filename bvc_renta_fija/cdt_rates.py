"""Auditable reconciliation of CDT primary allocations with BVC's exact-issue listing."""
from decimal import Decimal, InvalidOperation

import pandas as pd

ID = "Identificador_emision"
PRIMARY = "CONTADO PRIMARIO"
SECONDARY = "CONTADO SECUNDARIO"
AMOUNTS = ("Cantidad", "Volúmenes")


def _decimal(value):
    try:
        x = Decimal(str(value))
        return x if x.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _key(value):
    return str(value).strip().upper()


def _amounts(frame):
    totals = []
    for col in AMOUNTS:
        values = [_decimal(v) for v in frame[col]]
        if any(v is None or v <= 0 for v in values):
            return None
        totals.append(sum(values, Decimal(0)))
    return tuple(totals)


def _at_par(row):
    q, v = (_decimal(row[c]) for c in AMOUNTS)
    return q is not None and q > 0 and q == v and _decimal(row["Precio"]) == 100


def conciliar_tasas_cdt(listado: pd.DataFrame, operaciones: pd.DataFrame) -> pd.DataFrame:
    """Return a copy, preserving raw Tasa and all original operations.

    For corporate CDT cash trades, a missing rate at par is a primary
    *candidate*. Only infer its facial rate if both categories reconcile
    exactly in quantity and volume against the BVC listing for that exact
    issue and date. Published rates, including zero, are never overwritten.
    The effective field uses the original facial convention, not an EA/TIR
    conversion. Financing and unsupported/ambiguous rows remain untouched.
    """
    out = operaciones.copy().reset_index(drop=True)
    raw = out.get("Tasa", pd.Series(index=out.index, dtype=float))
    out["Tasa_negociacion"] = raw.copy()
    out["Fuente_tasa"] = ["BVC" if _decimal(v) is not None else "No publicada" for v in raw]
    out["Mercado_conciliado"] = "No determinado"
    if {"Tipo_operacion", "Tasa_interes"}.issubset(out.columns):
        mask = out["Tipo_operacion"].map(_key).str.startswith("SIMULTAN")
        # Never interpret a facial rate or generic yield as financing.
        out.loc[mask, "Tasa_negociacion"] = float("nan")
        out.loc[mask, "Fuente_tasa"] = "No publicada"
        direct = mask & out["Tasa_interes"].map(lambda v: _decimal(v) is not None)
        out.loc[direct, "Tasa_negociacion"] = out.loc[direct, "Tasa_interes"].map(float)
        out.loc[direct, "Fuente_tasa"] = "BVC (tasa de interés de simultánea)"
    required_l = {ID, "Fecha_consulta", "Tipo_negociacion", "Tasa facial", *AMOUNTS}
    required_o = {ID, "Fecha", "Segmento", "Tipo_operacion", "Nemotecnico", "Tasa", "Precio", *AMOUNTS}
    if not required_l.issubset(listado.columns) or not required_o.issubset(out.columns):
        return out
    cash = out.loc[out["Segmento"].eq("deuda_corporativa") &
                   out["Tipo_operacion"].map(_key).eq("CONTADO") &
                   out["Nemotecnico"].map(_key).str.startswith("CDT")]
    for (day, ident), trades in cash.groupby(["Fecha", ID], dropna=True, sort=False):
        if not isinstance(ident, str) or not ident.strip():
            continue
        listing = listado.loc[listado["Fecha_consulta"].eq(day) & listado[ID].eq(ident)]
        if "Segmento" in listing and not listing["Segmento"].eq("deuda_corporativa").all():
            continue
        types = listing["Tipo_negociacion"].map(_key)
        if any(t.startswith("CONTADO") and t not in (PRIMARY, SECONDARY) for t in types):
            continue
        primary, secondary = listing.loc[types.eq(PRIMARY)], listing.loc[types.eq(SECONDARY)]
        if primary.empty:
            continue
        candidate = trades["Tasa"].isna() & trades.apply(_at_par, axis=1)
        a, b = trades.loc[candidate], trades.loc[~candidate]
        if a.empty or any(_decimal(v) is None for v in b["Tasa"]):
            continue
        a_tot, b_tot = _amounts(a), _amounts(b)
        if a_tot is None or b_tot is None or a_tot != _amounts(primary) or b_tot != _amounts(secondary):
            continue
        coupons = {_decimal(v) for v in primary["Tasa facial"]}
        if len(coupons) != 1 or None in coupons:
            continue
        coupon = next(iter(coupons))
        out.loc[a.index, "Tasa_negociacion"] = float(coupon)
        out.loc[a.index, "Fuente_tasa"] = "Facial (primario conciliado)"
        out.loc[a.index, "Mercado_conciliado"] = "Primario"
        out.loc[b.index, "Mercado_conciliado"] = "Secundario"
    out.index = operaciones.index
    out.attrs = dict(operaciones.attrs)
    return out

