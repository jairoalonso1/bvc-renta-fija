"""Funding volume reconciliation: preserve source legs, count each matched pair once."""
from decimal import Decimal
import re

import pandas as pd
from .cdt_rates import _decimal

ID = "Identificador_emision"
PUBLIC = "deuda_publica_segmento_publico"
COLUMNS = ["Tipo", "Emision", "Filas", "Operaciones", "Cantidad_listada",
           "Volumen_listado", "Volumen_salida", "Volumen_regreso", "Volumen_bruto", "Estado", "Metodo"]


def _kind(v):
    key = str(v).strip().upper()
    if key.startswith("SIMULTAN"):
        return "Simultáneas"
    if key.startswith("TTV"):
        return "TTV"
    return None


def _reference(value, segment):
    if not isinstance(value, str) or not value.strip():
        return ""
    # The public lvl-2 funding listing uses base_symbol_S0E<term><B/S>_board;
    # the lvl-3 detail uses the base symbol. Never strip other suffixes.
    if segment == PUBLIC:
        return re.sub(r"_S0E\d+[BS]_[A-Z0-9]+$", "", value, flags=re.I)
    return value


def _total(values, *, allow_zero=False):
    values = [_decimal(v) for v in values]
    if any(v is None or v < 0 or (not allow_zero and v == 0) for v in values):
        return None
    return sum(values, Decimal(0))


def _pairs(frame):
    """Pair within emission, minute, board, price, quantity and origin.

    Within a key, source ordering is retained; duplicate-looking trades are
    never dropped. No inference when a key has an odd number of rows.
    """
    fields = ["Hora", "Rueda", "Precio", "Cantidad", "Procedencia"]
    if not set(fields).issubset(frame.columns) or frame[fields].isna().any().any():
        return None
    pairs = []
    for _, g in frame.groupby(fields, sort=False, dropna=False):
        if len(g) % 2:
            return None
        amounts = [_decimal(v) for v in g["Volúmenes"]]
        if any(v is None or v <= 0 for v in amounts):
            return None
        pairs.extend(zip(amounts[::2], amounts[1::2]))
    return pairs


def _method(pairs, expected):
    # Most groups retain source order. A single reversal is observed in public
    # data; accept only an exact match, not approximations or division by two.
    first = sum((a for a, _ in pairs), Decimal(0))
    if first == expected:
        return "Pares: primera punta concilia"
    if any(first - a + b == expected for a, b in pairs):
        return "Pares: inversión conciliada"
    return None


def conciliar_financiacion(listado, operaciones, *, fecha, segmento):
    """Aggregate simultaneous/TTV funding without altering source rows.

    Match exact date and reference (public funding suffix normalized narrowly).
    Require two legs per key, twice the listed nominal, and an exact sum of
    one leg per pair equal to the listed volume. Return no inferred initial
    or return amount for unmatched references. Pairing is an aggregate
    reconciliation, not a claim about unique transaction identifiers or
    financing rates. No repo inference: not validated on observed data.
    """
    required_l = {ID, "Fecha_consulta", "Tipo_negociacion", "Cantidad", "Volúmenes"}
    required_o = {ID, "Fecha", "Segmento", "Tipo_operacion", "Cantidad", "Volúmenes"}
    if not required_l.issubset(listado) or not required_o.issubset(operaciones):
        return pd.DataFrame(columns=COLUMNS)
    l, o = listado.copy().reset_index(drop=True), operaciones.copy().reset_index(drop=True)
    l = l.loc[l["Fecha_consulta"].eq(str(fecha))]
    if "Segmento" in l:
        l = l.loc[l["Segmento"].eq(segmento)]
    o = o.loc[o["Fecha"].eq(str(fecha)) & o["Segmento"].eq(segmento)]
    l["_kind"], o["_kind"] = l["Tipo_negociacion"].map(_kind), o["Tipo_operacion"].map(_kind)
    l["_ref"], o["_ref"] = l[ID].map(lambda v: _reference(v, segmento)), o[ID].map(lambda v: _reference(v, segmento))
    # If every funding row explicitly encodes its board, match that board.
    if segmento == PUBLIC and "Rueda" in o:
        rows = l.loc[l["_kind"].notna()]
        for (kind, ref), g in rows.groupby(["_kind", "_ref"], sort=False):
            suffixes = g[ID].map(lambda x: re.fullmatch(r".+_S0E\d+[BS]_([A-Z0-9]+)", str(x), flags=re.I))
            if not suffixes.notna().all():
                continue
            l.loc[g.index, "_ref"] = suffixes.map(lambda x: ref + "|" + x.group(1).upper())
            mask = o["_kind"].eq(kind) & o["_ref"].eq(ref)
            o.loc[mask, "_ref"] = ref + "|" + o.loc[mask, "Rueda"].map(lambda v: str(v).upper())
    keys = set(zip(l["_kind"], l["_ref"])) | set(zip(o["_kind"], o["_ref"]))
    rows = []
    for kind, ref in sorted((k, r) for k, r in keys if pd.notna(k)):
        a = l.loc[l["_kind"].eq(kind) & l["_ref"].eq(ref)]
        b = o.loc[o["_kind"].eq(kind) & o["_ref"].eq(ref)]
        # Zero-volume placeholders in public lvl-2 carry no nominal.
        a = a.loc[~(a["Volúmenes"].map(_decimal).eq(0) & (a["Cantidad"].isna() | a["Cantidad"].map(_decimal).eq(0)))]
        q, v = _total(a["Cantidad"]), _total(a["Volúmenes"])
        gross = _total(b["Volúmenes"])
        qty = _total(b["Cantidad"])
        pairs = _pairs(b) if len(b) else []
        method = None
        if ref and not a.empty and not b.empty and q is not None and v is not None and gross is not None and qty == 2*q and pairs:
            if "Punta" in b and b["Punta"].notna().any():
                # For new data prefer explicit BVC legs; mixed or conflicting
                # labels fail closed rather than reverting to row order.
                initial = b.loc[b["Punta"].eq("Salida")]
                final = b.loc[b["Punta"].eq("Regreso")]
                if (len(initial) == len(final) == len(pairs) and
                        _total(initial["Volúmenes"]) == v and
                        _total(initial["Cantidad"]) == _total(final["Cantidad"]) == q):
                    method = "Puntas explícitas BVC"
            else:
                method = _method(pairs, v)
        if a.empty and b.empty:
            method = "Sin movimientos"
        valid = method is not None
        rows.append([kind, ref, len(b), len(pairs) if valid else None, q, v,
                     v if valid else None, gross-v if valid else None, gross,
                     "Cuadra" if valid else "No conciliado", method or "Sin evidencia suficiente"])
    return pd.DataFrame(rows, columns=COLUMNS)



def curva_simultaneas(operaciones, financiacion):
    """Observed funding rates by exact term, weighted only by verified exits.

    Suppress the curve if any simultaneous reference failed volume
    reconciliation or any leg lacks a verified explicit side. Terms with
    missing rates/terms are excluded, and coverage is returned separately.
    """
    columns = ["Plazo_dias", "Operaciones", "Volumen_salida", "Tasa_min", "Tasa_max", "Tasa_ponderada"]
    empty = pd.DataFrame(columns=columns)
    sim = operaciones.loc[operaciones["Tipo_operacion"].map(_kind).eq("Simultáneas")]
    f = financiacion.loc[financiacion["Tipo"].eq("Simultáneas")]
    if sim.empty or f.empty or not f["Estado"].eq("Cuadra").all():
        return empty
    if not {"Punta", "Tasa_interes", "Plazo_dias"}.issubset(sim.columns):
        return empty
    if not sim["Punta"].isin(["Salida","Regreso"]).all():
        return empty
    exits = sim.loc[sim["Punta"].eq("Salida")].copy()
    if _total(exits["Volúmenes"]) != sum(f["Volumen_salida"], Decimal(0)):
        return empty
    exits["_rate"] = exits["Tasa_interes"].map(_decimal)
    exits["_days"] = exits["Plazo_dias"].map(_decimal)
    if exits["_rate"].isna().any() or exits["_days"].isna().any():
        return empty
    if any(day <= 0 or day != int(day) for day in exits["_days"]):
        return empty
    rows = []
    for day, g in exits.groupby("_days", sort=True):
        rates = list(g["_rate"])
        volume = [_decimal(v) for v in g["Volúmenes"]]
        total = sum(volume, Decimal(0))
        weighted = sum((r*v for r,v in zip(rates,volume)), Decimal(0))/total
        rows.append([int(day),len(g),total,min(rates),max(rates),weighted])
    return pd.DataFrame(rows, columns=columns)
