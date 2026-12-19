"""Reconcile explicit funding fields from BVC's rendered operations table."""
from collections import defaultdict, Counter
from datetime import date
from decimal import Decimal
import re
import unicodedata

import pandas as pd

FIELDS = ["Punta", "Fecha_cumplimiento", "Tasa_interes", "Plazo_dias"]
HEADERS = ["hora", "punta", "fecha de cumplimiento", "nemotecnico", "rueda",
           "precio", "tasa de interes", "cantidad", "volumenes", "plazo en dias", "procedencia"]


_MONTHS_EN = {name: month for month, name in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1
)}
_SETTLEMENT_EN = re.compile(
    r"(?P<month>[A-Za-z]{3}) (?P<day>[0-9]{1,2}), (?P<year>[0-9]{4}) "
    r"(?:0?[1-9]|1[0-2]):[0-5][0-9]:[0-5][0-9] (?:AM|PM)"
)


def _settlement_date(value: str) -> date:
    """Accept the existing ISO dates and BVC's visible English timestamps."""
    value = value.strip()
    try:
        return date.fromisoformat(value)
    except ValueError:
        pass
    match = _SETTLEMENT_EN.fullmatch(value)
    if match is not None:
        month = _MONTHS_EN.get(match["month"])
        if month is not None:
            try:
                return date(int(match["year"]), month, int(match["day"]))
            except ValueError as exc:
                raise ValueError("Fecha de cumplimiento BVC inválida") from exc
    raise ValueError("Fecha de cumplimiento BVC inválida")


def _label(value):
    return "".join(c for c in unicodedata.normalize("NFKD", str(value).strip().casefold())
                   if not unicodedata.combining(c))


def _number(value):
    # BVC's visible format uses decimal dot and thousands comma.
    v = Decimal(str(value).strip().replace(",", ""))
    if not v.is_finite():
        raise ValueError("Non-finite numeric value")
    return v


def _price(value):
    # Corporate funding: the official API returns null and the UI shows "-".
    # Only this optional field may be absent; quantity and volume stay exact.
    if pd.isna(value) or str(value).strip() in {"", "-"}:
        return None
    return _number(value)


def _key(values):
    visit = list(values)
    return (str(visit[0]).strip(), str(visit[1]).strip().upper(),
            _price(visit[2]), _number(visit[3]), _number(visit[4]), _label(visit[5]))


def reconcile_visible_funding(frame, rows, *, fecha, symbol):
    """Exact multiset match; never assign conflicting data to identical API rows.

    The source UI determines rates, terms and legs; never infer a rate or side
    from price or row ordering. A failed reconciliation leaves data missing.
    """
    out = frame.copy()
    for field in FIELDS:
        if field not in out:
            out[field] = None
        out[field] = out[field].astype(object)
    subset = out.loc[out["Tipo_operacion"].astype(str).str.upper().str.startswith("SIMULTAN")]
    if subset.empty:
        return out
    if not rows or [_label(v) for v in rows[0]] != HEADERS:
        raise ValueError("Encabezados de simultáneas BVC no verificados")
    api, ui = defaultdict(list), defaultdict(list)
    for idx, r in subset.iterrows():
        api[_key([r["Hora"],r["Rueda"],r["Precio"],r["Cantidad"],r["Volúmenes"],r["Procedencia"]])].append(idx)
    for row in rows[1:]:
        if len(row) != len(HEADERS):
            raise ValueError("Fila BVC de simultáneas incompleta")
        h, side, settlement, nemo, board, price, rate, qty, volume, term, origin = row
        if nemo.strip().upper() != symbol.split("-", 1)[0].upper():
            raise ValueError("Nemotécnico BVC diferente")
        day = _settlement_date(settlement)
        rate, term = _number(rate), _number(term)
        side = side.strip().title()
        if side not in {"Salida", "Regreso"} or term <= 0 or term != int(term):
            raise ValueError("Punta o plazo de BVC inválido")
        if day < fecha:
            raise ValueError("Fecha de cumplimiento anterior a la jornada")
        ui[_key([h,board,price,qty,volume,origin])].append((side,day.isoformat(),float(rate),int(term)))
    if Counter({k:len(v) for k,v in api.items()}) != Counter({k:len(v) for k,v in ui.items()}):
        raise ValueError("La tabla visible y la API no concilian exactamente")
    for key, indices in api.items():
        values = ui[key]
        if len(set(values)) != 1:
            raise ValueError("Puntas indistinguibles en API con datos visibles distintos")
        for idx in indices:
            out.loc[idx,FIELDS] = list(values[0])
    return out
