"""
Cliente Playwright para extraer datos de renta fija de la BVC.

Soporta:
- Los tres segmentos (público, privado, corporativa)
- Fecha única o rango de fechas
- Búsqueda por nemotécnico
- Historial de un nemotécnico en un rango
- Cache local opcional en Parquet
"""
from __future__ import annotations

import io
import logging
import re
import unicodedata
from time import monotonic
from collections import OrderedDict
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlparse, urlencode
from zoneinfo import ZoneInfo
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal, Optional, Union

import pandas as pd
from playwright.sync_api import (
    sync_playwright,
    Page,
    Browser,
    BrowserContext,
    TimeoutError as PlaywrightTimeout,
)

logger = logging.getLogger(__name__)


class BVCDateSelectionError(RuntimeError):
    """Raised when BVC cannot confirm the requested date in the UI."""


class BVCSegmentSelectionError(RuntimeError):
    """Raised when BVC cannot confirm selection of the requested segment."""


class BVCListingExtractionError(RuntimeError):
    """The source listing could not be verified."""


class BVCOperationsExtractionError(RuntimeError):
    """Raised when all BVC operation queries fail, rather than implying no trades."""


BASE_URL = "https://www.bvc.com.co/mercado-local-en-linea?tab=renta-fija"

Segmento = Literal[
    "deuda_publica_segmento_publico",
    "deuda_publica_segmento_privado",
    "deuda_corporativa",
]

SEGMENTO_LABELS = {
    "deuda_publica_segmento_publico": "Deuda pública segmento público",
    "deuda_publica_segmento_privado": "Deuda pública segmento privado",
    "deuda_corporativa": "Deuda corporativa",
}

FechaLike = Union[str, date]

from .funding_fields import FIELDS as FUNDING_FIELDS, reconcile_visible_funding

OP_COLUMNS = ["Hora", "Rueda", "Precio", "Tasa", "Cantidad", "Volúmenes", "Procedencia",
              "Tipo_operacion", "Nemotecnico", "Fecha", "Segmento", "Fuente_datos", "Identificador_emision", *FUNDING_FIELDS]


def _hoy_bvc() -> date:
    return datetime.now(ZoneInfo("America/Bogota")).date()


def _no_movimientos(text: str) -> bool:
    return any(s in text.casefold() for s in ("no hay cifras", "no hay movimientos", "no tenemos movimientos"))


def _parse_fecha(fecha: FechaLike) -> date:
    if isinstance(fecha, datetime):
        return fecha.date()
    if isinstance(fecha, date):
        return fecha
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(fecha, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Formato de fecha no reconocido: {fecha}")


def _daterange(inicio: date, fin: date):
    """Genera días hábiles aproximados (lunes-viernes)."""
    cur = inicio
    while cur <= fin:
        if cur.weekday() < 5:
            yield cur
        cur += timedelta(days=1)


class BVCRentaFija:
    """Cliente de alto nivel para consultar renta fija BVC."""

    def __init__(self, headless: bool = True, timeout: int = 30_000, cache_dir: Optional[str | Path] = None, *, funding_timeout: Optional[int] = None, reuse_historical: bool = True):
        self.headless = headless
        self.timeout = timeout
        if funding_timeout is not None and (not isinstance(funding_timeout, int) or isinstance(funding_timeout, bool) or funding_timeout <= 0):
            raise ValueError("funding_timeout debe ser un entero positivo en milisegundos")
        self._funding_timeout_explicit = funding_timeout is not None
        self.funding_timeout = min(timeout, funding_timeout if funding_timeout is not None else 8000)
        self.reuse_historical = reuse_historical
        # Per-client snapshots only; close() clears them. Set False for independent validation.
        self._listing_snapshots = OrderedDict()
        self._operation_snapshots = OrderedDict()
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._playwright = None
        self.last_operations_diagnostics: dict = {}

    def __enter__(self):
        self._start()
        return self

    def __exit__(self, *args):
        self.close()

    def _start(self):
        if self._context is not None:
            return
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(
            headless=self.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._context = self._browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="es-CO",
            timezone_id="America/Bogota",
            viewport={"width": 1440, "height": 900},
        )
        # Keep the browser context that successfully loads the official BVC site.
        self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

    def close(self):
        self._listing_snapshots.clear()
        self._operation_snapshots.clear()
        if self._context:
            self._context.close()
            self._context = None
        if self._browser:
            self._browser.close()
            self._browser = None
        if self._playwright:
            self._playwright.stop()
            self._playwright = None

    @staticmethod
    def _col_nemotecnico(df: pd.DataFrame) -> Optional[str]:
        if df is None:
            return None
        for column in df.columns:
            label = unicodedata.normalize("NFKD", str(column))
            key = re.sub(r"[^a-z0-9]", "", label.casefold())
            if "nemotecnico" in key:
                return column
        return None

    @staticmethod
    def _limpiar(df: pd.DataFrame) -> pd.DataFrame:
        """Preserva los valores numéricos y normaliza encabezados y texto."""
        if df is None:
            return pd.DataFrame()
        out = df.copy()
        def clean(value):
            if not isinstance(value, str):
                return value
            return re.sub(r"\s+", " ", value.replace("\xa0", " ").replace("\u200b", "")).strip() or pd.NA
        names, used = [], set()
        for i, column in enumerate(out.columns):
            parts = column if isinstance(column, tuple) else (column,)
            labels = []
            for part in parts:
                label = clean(str(part))
                if isinstance(label, str) and not label.casefold().startswith("unnamed:") and label not in labels:
                    labels.append(label)
            base = " ".join(labels) or f"columna_{i + 1}"
            label, suffix = base, 1
            while label in used:
                label = f"{base}_{suffix}"
                suffix += 1
            names.append(label)
            used.add(label)
        out.columns = names
        for col in out.columns:
            if pd.api.types.is_object_dtype(out[col]) or pd.api.types.is_string_dtype(out[col]):
                out[col] = out[col].map(clean)
        out = out.dropna(how="all")
        nemo = BVCRentaFija._col_nemotecnico(out)
        if nemo is not None:
            values = out[nemo].astype("string").fillna("")
            repeated = values.str.casefold().isin({"nemotecnico", "nemotécnico"})
            out = out.loc[~(values.map(_no_movimientos) | repeated | values.eq(""))]
        return out.reset_index(drop=True)

    # ------------------------------------------------------------------
    # API pública — segmentos
    # ------------------------------------------------------------------
    def get_deuda_publica_segmento_publico(self, fecha: Optional[FechaLike] = None, fecha_inicio: Optional[FechaLike] = None, fecha_fin: Optional[FechaLike] = None) -> pd.DataFrame:
        return self._get("deuda_publica_segmento_publico", fecha=fecha, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin)

    def get_deuda_publica_segmento_privado(self, fecha: Optional[FechaLike] = None, fecha_inicio: Optional[FechaLike] = None, fecha_fin: Optional[FechaLike] = None) -> pd.DataFrame:
        return self._get("deuda_publica_segmento_privado", fecha=fecha, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin)

    def get_deuda_corporativa(self, fecha: Optional[FechaLike] = None, fecha_inicio: Optional[FechaLike] = None, fecha_fin: Optional[FechaLike] = None) -> pd.DataFrame:
        return self._get("deuda_corporativa", fecha=fecha, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin)

    def get_todo(self, fecha: Optional[FechaLike] = None, fecha_inicio: Optional[FechaLike] = None, fecha_fin: Optional[FechaLike] = None) -> pd.DataFrame:
        """Concatena los tres segmentos."""
        frames = []
        for seg in SEGMENTO_LABELS:
            df = self._get(seg, fecha=fecha, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin)
            if not df.empty:
                df = df.copy()
                df["Segmento"] = SEGMENTO_LABELS[seg]
                frames.append(df)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    # ------------------------------------------------------------------
    # API pública — búsqueda
    # ------------------------------------------------------------------
    def buscar(self, nemotecnico: str, fecha: Optional[FechaLike] = None, fecha_inicio: Optional[FechaLike] = None, fecha_fin: Optional[FechaLike] = None, segmento: Optional[Segmento] = None) -> pd.DataFrame:
        """Filtra por nemotécnico en uno o todos los segmentos."""
        segmentos = [segmento] if segmento else list(SEGMENTO_LABELS.keys())
        frames = []
        for seg in segmentos:
            df = self._get(seg, fecha=fecha, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin)
            if df.empty:
                continue
            col = self._col_nemotecnico(df)
            if col is None:
                continue
            filtered = df.loc[df[col].astype(str).str.upper() == nemotecnico.upper()].copy()
            if not filtered.empty:
                filtered["Segmento"] = SEGMENTO_LABELS[seg]
                frames.append(filtered)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def get_historial_nemotecnico(self, nemotecnico: str, fecha_inicio: FechaLike, fecha_fin: FechaLike, segmento: Optional[Segmento] = None) -> pd.DataFrame:
        """Recorre un rango de días hábiles y devuelve las filas del nemotécnico."""
        return self.buscar(nemotecnico=nemotecnico, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin, segmento=segmento)

    # ------------------------------------------------------------------
    # API pública — ficha facial y operaciones intradía
    # ------------------------------------------------------------------
    def get_detalle_titulo(self, nemotecnico: str, segmento: Optional[Segmento] = "deuda_corporativa", slug_url: Optional[str] = None) -> dict:
        """Lee los pares etiqueta/valor de la ficha visible de una emisión BVC.

        Si un nemotécnico aparece en varias emisiones, pase `slug_url` con la URL
        del vencimiento concreto para evitar seleccionar una emisión arbitraria.
        """
        self._start()
        assert self._browser is not None
        symbol = str(nemotecnico).strip().upper()
        page = self._context.new_page()
        try:
            page.set_default_timeout(self.timeout)
            page.goto(slug_url or self._detalle_url(segmento, symbol, "resumen"), wait_until="domcontentloaded")
            page.wait_for_timeout(900)
            h1 = page.locator("h1").first
            title = h1.inner_text().strip() if h1.count() else ""
            pairs = {}
            rows = page.locator("tr")
            for i in range(rows.count()):
                cells = rows.nth(i).locator("th, td")
                if cells.count() >= 2:
                    key, value = cells.nth(0).inner_text().strip().rstrip(":"), cells.nth(1).inner_text().strip()
                    if key and value:
                        pairs[key] = value
            if not pairs:
                labels = page.locator("[class*='Detail'], [class*='detail'], [class*='Row']")
                for i in range(min(labels.count(), 100)):
                    text = labels.nth(i).inner_text().strip()
                    if ":" in text:
                        key, value = text.split(":", 1)
                        if key.strip() and value.strip():
                            pairs[key.strip()] = value.strip()
            return {"Nemotecnico": title.upper() or symbol, "Segmento": segmento, "URL": page.url, "Fuente_datos": "BVC" if pairs else None, "Estado": "OK" if pairs else "No verificado: BVC no devolvió una ficha legible", "Detalle": pairs}
        finally:
            page.close()

    @staticmethod
    def _detalle_url(segmento: Optional[Segmento], nemotecnico: str, tab: str) -> str:
        roots = {
            "deuda_corporativa": "https://www.bvc.com.co/renta-fija-deuda-corporativa",
            "deuda_publica_segmento_publico": "https://www.bvc.com.co/renta-fija-deuda-publica-segmento-publico",
            "deuda_publica_segmento_privado": "https://www.bvc.com.co/renta-fija-deuda-publica-segmento-privado",
        }
        root = roots.get(segmento or "deuda_corporativa", roots["deuda_corporativa"])
        return f"{root}/{nemotecnico.lower()}?tab={tab}"

    @staticmethod
    def _normalizar_operaciones_api(payload: dict, nemotecnico: str, fecha: date, segmento: Optional[Segmento]) -> pd.DataFrame:
        """Normaliza las categorías de operaciones que devuelve la API oficial de BVC.

        El frontend actual usa contado, repo y ttv; se mantiene compatibilidad
        con la clave histórica simultaneo.
        """
        data = payload.get("data") if isinstance(payload, dict) else None
        tab = data.get("tab") if isinstance(data, dict) else None
        if not isinstance(tab, dict):
            raise BVCOperationsExtractionError("Respuesta de operaciones BVC sin data.tab válido")
        labels = {"contado": "Contado", "simultaneo": "Simultaneo",
                  "simultaneas": "Simultaneas", "repo": "Repo", "ttv": "TTV"}
        normalized = []
        identifier = str(nemotecnico).strip()
        display_symbol = identifier.split("-", 1)[0].upper()
        fields = {"time", "board", "price", "rate", "quantity", "volume", "origin"}
        for key in list(labels) + [key for key in tab if key not in labels]:
            if key not in tab:
                continue
            rows = tab[key]
            known = key in labels
            if not isinstance(rows, list):
                if known:
                    raise BVCOperationsExtractionError(f"Tabla de operaciones inválida: {key}")
                continue
            if not known and not any(isinstance(row, dict) and "time" in row and fields.intersection(row) - {"time"} for row in rows):
                continue
            for item in rows:
                if not isinstance(item, dict) or not fields.intersection(item):
                    raise BVCOperationsExtractionError(f"Fila de operaciones inválida: {key}")
                origin = item.get("origin")
                if isinstance(origin, dict):
                    origin = origin.get("es") or origin.get("en")
                normalized.append({
                    "Hora": item.get("time"), "Rueda": item.get("board"),
                    "Precio": item.get("price"), "Tasa": item.get("rate"),
                    "Cantidad": item.get("quantity"), "Volúmenes": item.get("volume"),
                    "Procedencia": origin, "Tipo_operacion": labels.get(key, key),
                    "Nemotecnico": display_symbol, "Fecha": fecha.isoformat(),
                    "Segmento": segmento, "Fuente_datos": "BVC",
                    "Identificador_emision": identifier,
                })
        return pd.DataFrame(normalized, columns=OP_COLUMNS)

    def _funding_wait_budget(self, segmento):
        # The live TES page sometimes needs more time to hydrate. The savings
        # in corporate debt must not reduce coverage in this smaller segment.
        if not self._funding_timeout_explicit and segmento in (
                "deuda_publica_segmento_publico", "deuda_publica_segmento_privado"):
            return min(self.timeout, 30000)
        return self.funding_timeout

    def _enriquecer_simultaneas(self, page, frame, target, symbol):
        if not frame["Tipo_operacion"].astype(str).str.upper().str.startswith("SIMULTAN").any():
            return frame
        started = monotonic()
        stage = "fecha"
        try:
            self._seleccionar_fecha(page, target)
            deadline = monotonic() + self._funding_wait_budget(frame["Segmento"].iloc[0]) / 1000
            def remaining():
                return max(1, int((deadline - monotonic()) * 1000))
            stage = "tabla/encabezado"
            table = page.locator("table:visible").filter(has_text="Plazo en días").filter(has_text="Tasa de interés")
            # On some emissions the accordion label/ID differs in singular/plural.
            # If the correct table is already visible we need no click.
            heading = page.locator('[id^="accordion__heading-Simult"]:visible').or_(
                page.get_by_text(re.compile(r"^Simultáneas?$", re.IGNORECASE))).first
            if not table.is_visible():
                heading.wait_for(state="visible", timeout=remaining())
                if not table.is_visible() and heading.get_attribute("aria-expanded", timeout=remaining()) != "true":
                    heading.click(timeout=remaining())
            stage = "tabla"
            table.wait_for(state="visible", timeout=remaining())
            if table.count() != 1:
                raise ValueError("Tabla de simultáneas no inequívoca")
            stage = "conciliación"
            rows = table.locator("tr").evaluate_all(
                "(rows) => rows.map(r => Array.from(r.querySelectorAll('th,td')).map(c => c.innerText.trim()))")
            return reconcile_visible_funding(frame, rows, fecha=target, symbol=symbol)
        except Exception as exc:
            # Keep exact API amounts; never invent missing fields.
            logger.warning("Campos de simultáneas no conciliados para %s %s etapa=%s: %s",
                           symbol, target, stage, exc)
            return frame
        finally:
            logger.info("Enriquecimiento simultáneas %s: %.2fs", symbol, monotonic() - started)

    @staticmethod
    def _consulta_privada_frontend(url: str, target: date, symbol: str) -> str:
        """Reutiliza los filtros reales D2D del frontend; no deduce operaciones de otro segmento."""
        parsed = urlparse(url)
        if parsed.hostname != "rest.bvc.com.co" or parsed.path.rstrip("/") != "/market-information/rf/lvl-3/operation":
            raise BVCOperationsExtractionError("URL de operaciones D2D no verificable")
        params = parse_qs(parsed.query, keep_blank_values=True)
        scoped = {k: v for k, v in params.items() if "marketdatarfpub" in k.casefold()}
        segments = [v for k, v in scoped.items() if "segment" in k.casefold()]
        dates = [k for k in scoped if "date" in k.casefold()]
        symbols = [k for k in scoped if "symbol" in k.casefold() or "mnemonic" in k.casefold()]
        if segments != [["D2D"]] or len(dates) != 1 or len(symbols) != 1:
            raise BVCOperationsExtractionError(f"Frontend D2D sin filtros explícitos verificables: {sorted(scoped)}; segmento={segments}")
        if len(params[symbols[0]]) != 1 or params[symbols[0]][0].casefold() != symbol.casefold():
            raise BVCOperationsExtractionError("Frontend D2D solicitó un identificador diferente")
        params[dates[0]] = [target.isoformat()]
        return urlencode(params, doseq=True)

    def get_operaciones_titulo(self, nemotecnico: str, fecha: Optional[FechaLike] = None, segmento: Optional[Segmento] = "deuda_corporativa", slug_url: Optional[str] = None) -> pd.DataFrame:
        """Consulta la API de operaciones BVC usando el mismo handshake del sitio oficial.

        La interfaz pública obtiene un token temporal en /api/handshake y envía
        los encabezados token y k a rest.bvc.com.co. Se captura k de la petición
        que genera el propio frontend para evitar codificar credenciales.
        """
        target = _parse_fecha(fecha) if fecha is not None else _hoy_bvc()
        symbol = str(nemotecnico).strip()
        if '-' not in symbol:
            symbol = symbol.upper()
        outcols = OP_COLUMNS
        if segmento not in SEGMENTO_LABELS:
            raise ValueError(f"Segmento inválido: {segmento}")
        if not symbol or not re.fullmatch(r"[A-Za-z0-9._+-]+", symbol):
            raise ValueError("Identificador de emisión inválido")
        if segmento == "deuda_publica_segmento_publico":
            filter_key, segment_filter = "marketDataRfPub", "&filters[marketDataRfPub][segment]=A2A"
        elif segmento == "deuda_publica_segmento_privado":
            filter_key, segment_filter = "marketDataRfPub", "&filters[marketDataRfPub][segment]=D2D"
        else:
            filter_key, segment_filter = "marketDataRfPriv", ""

        self._start()
        assert self._browser is not None
        page = self._context.new_page()
        captured = {}
        private_responses = []

        def capture_private_response(response):
            if segmento != "deuda_publica_segmento_privado":
                return
            parsed = urlparse(response.url)
            if parsed.hostname != "rest.bvc.com.co" or parsed.path.rstrip("/") != "/market-information/rf/lvl-3/operation":
                return
            try:
                actual = parse_qs(parsed.query, keep_blank_values=True)
                expected = parse_qs(self._consulta_privada_frontend(response.url, target, symbol), keep_blank_values=True)
                if actual == expected:
                    private_responses.append(response)
            except BVCOperationsExtractionError:
                return

        def capture_api_headers(request):
            if "rest.bvc.com.co/market-information/rf/lvl-3/operation" in request.url:
                headers = request.headers
                if headers.get("k"):
                    captured["k"] = headers["k"]
                    captured["url"] = request.url

        page.on("request", capture_api_headers)
        page.on("response", capture_private_response)
        try:
            page.set_default_timeout(self.timeout)
            url = slug_url or self._detalle_url(segmento, symbol, "operaciones")
            if "?" in url:
                url = re.sub(r"([?&])tab=[^&]*", r"\1tab=operaciones", url)
                if "tab=" not in url:
                    url += "&tab=operaciones"
            else:
                url += "?tab=operaciones"
            page.goto(url, wait_until="domcontentloaded")
            try:
                page.wait_for_function("() => performance.getEntriesByType('resource').some(e => e.name.includes('/market-information/rf/lvl-3/operation'))",
                                       timeout=min(self.timeout, 12000))
            except PlaywrightTimeout:
                pass
            if not captured.get("k"):
                raise RuntimeError(
                    "BVC no generó la petición inicial de operaciones; no fue posible "
                    f"capturar el encabezado k. URL={page.url!r}; título={page.title()!r}"
                )

            if segmento == "deuda_publica_segmento_privado":
                # Prefer the response generated by the source UI itself for the exact date.
                try:
                    self._seleccionar_fecha(page, target)
                    for _ in range(40):
                        if private_responses:
                            break
                        page.wait_for_timeout(250)
                except BVCDateSelectionError as exc:
                    logger.warning("No se confirmó el calendario D2D: %s", exc)
                if private_responses:
                    response = private_responses[-1]
                    if not response.ok:
                        try:
                            body = response.json()
                            code = body.get("code", "") if isinstance(body, dict) else ""
                        except Exception:
                            code = ""
                        raise BVCOperationsExtractionError(
                            f"BVC frontend D2D HTTP {response.status} {code}: "
                            f"detalle no verificable para {symbol} {target.isoformat()}"
                        )
                    result = response.json()
                    return self._enriquecer_simultaneas(page, self._normalizar_operaciones_api(result, symbol, target, segmento), target, symbol)[outcols]
                # If the picker does not generate a request, preserve its verified filters.
                query = self._consulta_privada_frontend(captured.get("url", ""), target, symbol)
                logger.info("Filtros D2D verificados: %s", sorted(parse_qs(query)))
            else:
                query = urlencode({f"filters[{filter_key}][tradeDate]": target.isoformat(),
                                   f"filters[{filter_key}][symbol]": symbol}) + segment_filter
            result = page.evaluate(
                """async ({query, k}) => {
                    const handshakeUrl = '/api/handshake?ts=' + Date.now() + '&r=' + crypto.randomUUID();
                    const handshake = await fetch(handshakeUrl, {credentials: 'include'});
                    if (!handshake.ok) throw new Error('BVC handshake HTTP ' + handshake.status);
                    const auth = await handshake.json();
                    if (!auth || !auth.token) throw new Error('BVC handshake did not return a token');
                    const response = await fetch('https://rest.bvc.com.co/market-information/rf/lvl-3/operation?' + query, {
                        method: 'GET',
                        headers: { token: auth.token, k, origin: location.origin }
                    });
                    const text = await response.text();
                    let body;
                    try { body = JSON.parse(text); } catch { body = {message: text.slice(0, 500)}; }
                    if (!response.ok) {
                        throw new Error('BVC operations API HTTP ' + response.status + ': ' + JSON.stringify(body).slice(0, 500));
                    }
                    return body;
                }""",
                {"query": query, "k": captured["k"]},
            )
            return self._enriquecer_simultaneas(page, self._normalizar_operaciones_api(result, symbol, target, segmento), target, symbol)[outcols]
        finally:
            page.close()

    @staticmethod
    def _listing_query_matches(url: str, target: date, segmento: Segmento) -> bool:
        """Verify the actual request, not just the selected tab or date control."""
        parsed = urlparse(url)
        if parsed.hostname != "rest.bvc.com.co" or parsed.path.rstrip("/") != "/market-information/rf/lvl-2":
            return False
        params = parse_qs(parsed.query)
        key = "marketdatarfpriv" if segmento == "deuda_corporativa" else "marketdatarfpub"
        scoped = {k.casefold(): values for k, values in params.items() if key in k.casefold()}
        if not scoped:
            return False
        if not any(str(v).startswith(target.isoformat()) for k, values in scoped.items()
                   if "date" in k for v in values):
            return False
        if segmento != "deuda_corporativa":
            expected = "A2A" if segmento == "deuda_publica_segmento_publico" else "D2D"
            if not any(str(v).upper() == expected for k, values in scoped.items()
                       if "segment" in k for v in values):
                return False
        return True

    @staticmethod
    def _normalizar_listado_api(rows: list[dict]) -> pd.DataFrame:
        """Normalize the verified lvl-2 response without dropping trade categories."""
        mapping = {"titleClass": "Clase de título", "issuer": "Emisor",
                   "couponRate": "Tasa facial", "expirationDate": "Fecha de vencimiento",
                   "index": "Indice", "quantity": "Cantidad", "volume": "Volúmenes",
                   "frequency": "Periodicidad", "tradeType": "Tipo_negociacion",
                   "lastPrice": "Último precio", "percentageVariation": "Variación porcentual",
                   "lastYield": "Último rendimiento", "pbsVariation": "Variación pbs"}
        columns = ["Nemotécnico", "Emisor", "Clase de título", "Fecha de vencimiento",
                   "Periodicidad", "Tasa facial", "Indice", "Cantidad", "Volúmenes",
                   "Tipo_negociacion", "Identificador_emision", "Último precio",
                   "Variación porcentual", "Último rendimiento", "Variación pbs"]
        normalized = []
        for row in rows:
            if not isinstance(row, dict):
                raise BVCListingExtractionError("Registro inválido en listado JSON BVC")
            ident = row.get("mnemonic") or row.get("symbol")
            if not isinstance(ident, str) or not ident.strip():
                raise BVCListingExtractionError(f"Listado JSON sin identificador; campos={sorted(row)}")
            if not {"quantity", "volume"}.issubset(row):
                raise BVCListingExtractionError(f"Listado JSON sin cantidad/volumen; campos={sorted(row)}")
            entry = {target: row.get(key) for key, target in mapping.items()}
            ident = ident.strip()
            entry["Nemotécnico"] = ident.split("-", 1)[0].upper()
            entry["Identificador_emision"] = ident
            expiration = entry["Fecha de vencimiento"]
            if isinstance(expiration, str):
                entry["Fecha de vencimiento"] = expiration[:10].replace("-", "/")
            normalized.append(entry)
        result = pd.DataFrame(normalized, columns=columns)
        result.attrs["fuente"] = "BVC lvl-2"
        return result

    def _historical_key(self, segmento, fecha):
        return (segmento, fecha) if self.reuse_historical and fecha is not None and fecha < _hoy_bvc() else None

    @staticmethod
    def _remember(cache, key, value, capacity):
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > capacity:
            cache.popitem(last=False)

    def _read_listing(self, segmento: Segmento, fecha: Optional[date]) -> tuple[pd.DataFrame, list[str]]:
        key = self._historical_key(segmento, fecha)
        if key is not None and key in self._listing_snapshots:
            self._listing_snapshots.move_to_end(key)
            listing, identifiers = self._listing_snapshots[key]
            logger.info("Listado histórico reutilizado: %s %s", segmento, fecha)
            return listing.copy(deep=True), list(identifiers)
        listing, identifiers = self._read_listing_live(segmento, fecha)
        if key is not None and not listing.empty:
            self._remember(self._listing_snapshots, key, (listing.copy(deep=True), tuple(identifiers)), 16)
        return listing, identifiers

    def _read_listing_live(self, segmento: Segmento, fecha: Optional[date]) -> tuple[pd.DataFrame, list[str]]:
        """Use the complete verified JSON listing rather than the rendered table subset."""
        self._start()
        page = self._context.new_page()
        received = []
        def capture(response):
            parsed = urlparse(response.url)
            if parsed.hostname != "rest.bvc.com.co" or parsed.path.rstrip("/") != "/market-information/rf/lvl-2":
                return
            try:
                body = response.json() if response.ok else None
                data = body.get("data") if isinstance(body, dict) else None
                rows = data.get("tab") if isinstance(data, dict) else None
                received.append((response.url, response.status, rows))
            except Exception:
                received.append((response.url, response.status, None))

        page.on("response", capture)
        try:
            page.set_default_timeout(self.timeout)
            page.goto(BASE_URL, wait_until="domcontentloaded")
            page.get_by_text(SEGMENTO_LABELS[segmento], exact=True).first.wait_for(state="visible", timeout=self.timeout)
            self._seleccionar_segmento(page, segmento)
            if fecha is not None:
                self._seleccionar_fecha(page, fecha)
                target = fecha
            else:
                selector = page.locator('input[name="date"][type="date"]').first
                if not selector.count():
                    raise BVCDateSelectionError("BVC no confirmó la fecha del listado")
                target = _parse_fecha(selector.input_value())

            # Do not mistake the previous session's loading/empty placeholder for
            # the requested date. The matching API response must be available.
            matches = []
            for _ in range(max(1, self.timeout // 250)):
                matches = [(status, rows) for url, status, rows in received
                           if self._listing_query_matches(url, target, segmento)]
                if matches and isinstance(matches[-1][1], list):
                    break
                page.wait_for_timeout(250)
            else:
                # Expose only filter names/values, never authentication headers.
                observed = [{"filters": {k: v for k, v in parse_qs(urlparse(url).query).items()
                                         if "filters[" in k and ("date" in k.casefold() or "segment" in k.casefold())},
                             "status": status, "rows": len(rows) if isinstance(rows, list) else None,
                             "fields": sorted(rows[0]) if isinstance(rows, list) and rows and isinstance(rows[0], dict) else []}
                            for url, status, rows in received[-8:]]
                raise BVCListingExtractionError(
                    f"BVC no confirmó la respuesta de listado para {segmento} {target}; respuestas={observed}"
                )
            status, rows = matches[-1]
            if not rows:
                logger.info("Listado BVC verificado sin movimientos: %s %s", segmento, target)
                return pd.DataFrame(), []
            listing = self._normalizar_listado_api(rows)
            identifiers = list(dict.fromkeys(listing["Identificador_emision"].tolist()))
            logger.info("Listado JSON BVC: %d filas, %d emisiones, categorías=%s",
                        len(listing), len(identifiers),
                        listing["Tipo_negociacion"].value_counts(dropna=False).to_dict())
            return listing, identifiers
        finally:
            page.close()

    @staticmethod
    def _emisiones_cero_verificado(listado: pd.DataFrame) -> set[str]:
        """Identify only emissions with explicit zero quantity AND volume in every row."""
        required = {"Identificador_emision", "Cantidad", "Volúmenes"}
        if not required.issubset(listado.columns):
            return set()

        def explicit_zero(value):
            if value is None or isinstance(value, bool):
                return False
            try:
                number = Decimal(str(value).strip())
                return number.is_finite() and number == 0
            except (InvalidOperation, TypeError, ValueError):
                return False

        amounts = listado["Cantidad"].map(explicit_zero) & listado["Volúmenes"].map(explicit_zero)
        return {str(ident) for ident, flags in amounts.groupby(listado["Identificador_emision"], sort=False)
                if flags.all() and len(flags) > 0}

    def _get_identificadores_emision(self, fecha: FechaLike, segmento: Segmento) -> list[str]:
        """Return the source emission identifiers for the verified date and segment."""
        listado, identifiers = self._read_listing(segmento, _parse_fecha(fecha))
        self._zero_activity_ids = self._emisiones_cero_verificado(listado)
        return identifiers

    def get_operaciones_dia(self, fecha: Optional[FechaLike] = None, segmento: Optional[Segmento] = "deuda_corporativa", max_titulos: Optional[int] = None, *, nemotecnico: Optional[str] = None) -> pd.DataFrame:
        """Consolida operaciones intradía y deja diagnóstico de las consultas.

        Si fallan todas las consultas por errores técnicos, lanza
        BVCOperationsExtractionError. Una respuesta válida sin filas se
        conserva como sin operaciones, pero no se confunde con un fallo de
        extracción.
        """
        outcols = OP_COLUMNS
        seg = segmento or "deuda_corporativa"
        target = _hoy_bvc() if fecha is None else _parse_fecha(fecha)
        if seg not in SEGMENTO_LABELS:
            raise ValueError(f"Segmento inválido: {seg}")
        if max_titulos is not None and (isinstance(max_titulos, bool) or not isinstance(max_titulos, int) or max_titulos <= 0):
            raise ValueError("max_titulos debe ser entero positivo o None")
        if nemotecnico is not None and not nemotecnico.strip():
            raise ValueError("nemotecnico vacío")
        started = monotonic()
        diagnostics = {
            "fecha": target.isoformat(),
            "emisiones_cache": 0,
            "emisiones_red": 0,
            "emisiones_omitidas_cero": 0,
            "identificadores_cero_verificado": [],
            "segmento": seg,
            "emisiones_encontradas": 0,
            "emisiones_consultadas": 0,
            "emisiones_con_datos": 0,
            "emisiones_sin_datos": 0,
            "consultas_fallidas": [],
            "filas": 0,
            "estado": "iniciando",
        }
        self.last_operations_diagnostics = diagnostics

        self._zero_activity_ids = set()
        try:
            identifiers = self._get_identificadores_emision(target, seg)
            identifiers = list(dict.fromkeys(str(i).strip() for i in identifiers if str(i).strip()))
            if nemotecnico is not None:
                symbol = nemotecnico.strip().upper()
                identifiers = [i for i in identifiers if i.upper() == symbol or i.split("-", 1)[0].upper() == symbol]
        except Exception as exc:
            diagnostics["estado"] = "error_listado"
            diagnostics["error"] = str(exc)[:1000]
            raise

        diagnostics["emisiones_encontradas"] = len(identifiers)
        if max_titulos is not None:
            identifiers = identifiers[:max_titulos]
        diagnostics["emisiones_planificadas"] = len(identifiers)
        diagnostics["limitado"] = len(identifiers) < diagnostics["emisiones_encontradas"]
        def empty_result():
            diagnostics["segundos"] = round(monotonic() - started, 3)
            result = pd.DataFrame(columns=outcols)
            result.attrs["diagnostics"] = dict(diagnostics)
            return result
        if not identifiers:
            diagnostics["estado"] = "sin_emisiones"
            return empty_result()

        frames = []
        root = "https://www.bvc.com.co/renta-fija-deuda-corporativa"
        for identifier in identifiers:
            # Coverage includes emissions verified directly in the exact-date listing.
            # Actual detail requests are counted separately in emisiones_red.
            diagnostics["emisiones_consultadas"] += 1
            if identifier in self._zero_activity_ids:
                diagnostics["emisiones_omitidas_cero"] += 1
                diagnostics["identificadores_cero_verificado"].append(identifier)
                diagnostics["emisiones_sin_datos"] += 1
                continue
            try:
                slug_url = (
                    f"{root}/{identifier.lower()}?tab=operaciones"
                    if seg == "deuda_corporativa" else None
                )
                historical = self._historical_key(seg, target)
                cache_key = (*historical, identifier) if historical is not None else None
                if cache_key is not None and cache_key in self._operation_snapshots:
                    self._operation_snapshots.move_to_end(cache_key)
                    df = self._operation_snapshots[cache_key].copy(deep=True)
                    diagnostics["emisiones_cache"] += 1
                else:
                    diagnostics["emisiones_red"] += 1
                    df = self.get_operaciones_titulo(
                        identifier, fecha=target, segmento=seg, slug_url=slug_url
                    )
                    if cache_key is not None and not df.empty:
                        sim = df.loc[df["Tipo_operacion"].astype(str).str.upper().str.startswith("SIMULTAN")]
                        essential = ["Hora", "Rueda", "Cantidad", "Volúmenes", "Procedencia"]
                        if df[essential].notna().all().all() and sim[FUNDING_FIELDS].notna().all().all():
                            self._remember(self._operation_snapshots, cache_key, df.copy(deep=True), 512)
                if not df.empty:
                    frames.append(df)
                    diagnostics["emisiones_con_datos"] += 1
                else:
                    diagnostics["emisiones_sin_datos"] += 1
            except Exception as exc:
                diagnostics["consultas_fallidas"].append({
                    "identificador": identifier,
                    "error": str(exc)[:500],
                })
                logger.warning(
                    "No se pudo extraer operaciones de emisión %s (fecha=%s): %s",
                    identifier, target, exc
                )

        if not frames:
            if diagnostics["consultas_fallidas"]:
                diagnostics["estado"] = "error"
                examples = "; ".join(
                    f"{x['identificador']}: {x['error']}"
                    for x in diagnostics["consultas_fallidas"][:3]
                )
                raise BVCOperationsExtractionError(
                    f"Fallaron las consultas de las {len(diagnostics['consultas_fallidas'])} "
                    f"emisiones intentadas para {target.isoformat()}; no se pudo verificar "
                    f"si hubo operaciones. Detalles: {examples}"
                )
            diagnostics["estado"] = "limitado" if diagnostics["limitado"] else "sin_operaciones"
            diagnostics["estado_financiacion"] = "sin_simultaneas"
            diagnostics["filas_simultaneas"] = 0
            diagnostics["filas_simultaneas_campos_verificados"] = 0
            return empty_result()

        result = pd.concat(frames, ignore_index=True)
        if "Hora" in result.columns:
            result = result.sort_values("Hora", kind="stable", na_position="last")
        result = result.reindex(columns=outcols).reset_index(drop=True)
        diagnostics["filas"] = len(result)
        sim = result.loc[result["Tipo_operacion"].astype(str).str.upper().str.startswith("SIMULTAN")]
        diagnostics["filas_simultaneas"] = len(sim)
        diagnostics["filas_simultaneas_campos_verificados"] = int(sim[FUNDING_FIELDS].notna().all(axis=1).sum())
        diagnostics["estado_financiacion"] = ("sin_simultaneas" if sim.empty else
            "verificada" if diagnostics["filas_simultaneas_campos_verificados"] == len(sim) else "incompleta")
        diagnostics["segundos"] = round(monotonic() - started, 3)
        diagnostics["estado"] = "parcial" if diagnostics["consultas_fallidas"] else ("limitado" if diagnostics["limitado"] else "ok")
        result.attrs["diagnostics"] = dict(diagnostics)
        self.last_operations_diagnostics = diagnostics
        return result

    def get_operaciones(self, fecha: Optional[FechaLike] = None, *,
                        nemotecnico: Optional[str] = None, segmento: Optional[Segmento] = None,
                        tipo_operacion: Optional[str] = None, max_titulos: Optional[int] = None,
                        permitir_parcial: bool = False) -> pd.DataFrame:
        """Consulta un día, todos los segmentos por defecto, sin límite de emisiones.
        
        Un límite explícito aplica por segmento. Fallos parciales requieren
        permitir_parcial=True; el diagnóstico siempre acompaña al resultado.
        """
        if segmento is not None and segmento not in SEGMENTO_LABELS:
            raise ValueError(f"Segmento inválido: {segmento}")
        if max_titulos is not None and (isinstance(max_titulos, bool) or not isinstance(max_titulos, int) or max_titulos <= 0):
            raise ValueError("max_titulos debe ser entero positivo o None")
        if nemotecnico is not None and not nemotecnico.strip():
            raise ValueError("nemotecnico vacío")
        target = _parse_fecha(fecha) if fecha is not None else _hoy_bvc()
        frames, coverage, failures = [], {}, []
        for seg in ([segmento] if segmento else SEGMENTO_LABELS):
            try:
                frame = self.get_operaciones_dia(target, seg, max_titulos, nemotecnico=nemotecnico)
                coverage[seg] = dict(self.last_operations_diagnostics)
                if coverage[seg].get("consultas_fallidas"):
                    failures.append(seg)
                if not frame.empty:
                    frames.append(frame)
            except Exception as exc:
                coverage[seg] = {**self.last_operations_diagnostics, "estado": "error", "error": str(exc)}
                failures.append(seg)
        result = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=OP_COLUMNS)
        if tipo_operacion is not None:
            def key(value):
                return "".join(c for c in unicodedata.normalize("NFKD", str(value)).casefold() if not unicodedata.combining(c))
            result = result.loc[result["Tipo_operacion"].map(key).eq(key(tipo_operacion))]
        result = result.sort_values("Hora", kind="stable", na_position="last").reset_index(drop=True)
        state = "parcial" if failures and frames else ("error" if failures else ("limitado" if any(d.get("limitado") for d in coverage.values()) else ("sin_operaciones" if result.empty else "ok")))
        diagnostics = {"fecha": target.isoformat(), "estado": state, "segmentos": coverage,
                       "segmentos_fallidos": failures, "filas": len(result),
                       "nemotecnico": nemotecnico, "tipo_operacion": tipo_operacion}
        self.last_operations_diagnostics = diagnostics
        result.attrs["diagnostics"] = diagnostics
        if failures and (not permitir_parcial or not frames):
            raise BVCOperationsExtractionError(f"Extracción no verificable: {', '.join(failures)}; consulte last_operations_diagnostics")
        return result

    def get_operaciones_nemotecnico(self, nemotecnico: str, fecha: Optional[FechaLike] = None,
                                   segmento: Optional[Segmento] = None, **kwargs) -> pd.DataFrame:
        return self.get_operaciones(fecha, nemotecnico=nemotecnico, segmento=segmento, **kwargs)

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------
    def _get(self, segmento: Segmento, fecha: Optional[FechaLike] = None, fecha_inicio: Optional[FechaLike] = None, fecha_fin: Optional[FechaLike] = None) -> pd.DataFrame:
        if fecha is not None:
            fechas = [_parse_fecha(fecha)]
        elif fecha_inicio is not None and fecha_fin is not None:
            ini = _parse_fecha(fecha_inicio)
            fin = _parse_fecha(fecha_fin)
            if ini > fin:
                ini, fin = fin, ini
            fechas = list(_daterange(ini, fin))
        else:
            fechas = [None]
        frames = []
        for f in fechas:
            df = self._fetch_one(segmento, f)
            if df is not None and not df.empty:
                if f is not None:
                    df = df.copy()
                    df["Fecha_consulta"] = f.isoformat()
                frames.append(df)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def _cache_path(self, segmento: Segmento, fecha: Optional[date]) -> Optional[Path]:
        if not self.cache_dir:
            return None
        if fecha is None or fecha >= _hoy_bvc():
            return None  # Never freeze the live trading session.
        key = fecha.isoformat()
        return self.cache_dir / f"v4_{segmento}_{key}.parquet"

    def _save_cache(self, path: Path, df: pd.DataFrame) -> None:
        """Escritura atómica de parquet (tmp + rename) para evitar archivos de 0 bytes."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            df.to_parquet(tmp, index=False)
            if tmp.stat().st_size == 0:
                tmp.unlink(missing_ok=True)
                logger.warning("Cache vacío no guardado: %s", path.name)
                return
            tmp.replace(path)
            logger.info("Cache saved: %s (%d bytes)", path.name, path.stat().st_size)
        except Exception as exc:
            logger.warning("No se pudo guardar cache %s: %s", path.name, exc)

    @staticmethod
    def _pestana_confirmada(page: Page, tab) -> bool:
        """Prefer semantic state; only use an unambiguous active style as fallback."""
        state = tab.get_attribute("aria-selected") or tab.get_attribute("aria-current")
        if state is not None:
            return state in ("true", "page")
        def token(value):
            return tuple(t for t in str(value or "").split()
                         if not t.startswith(("subtab-", "Tabstyled__")))
        styles = [token(v) for v in page.eval_on_selector_all(
            'h3[class*="Tabstyled__StyledTitle"]', "els => els.map(e => e.className)"
        )]
        selected = token(tab.get_attribute("class"))
        # Requires at least three siblings and exactly one exceptional style.
        return bool(selected and len(styles) >= 3 and styles.count(selected) == 1
                    and len(set(styles)) == 2
                    and max(styles.count(s) for s in styles) == len(styles) - 1)

    @staticmethod
    def _seleccionar_segmento(page: Page, segmento: Segmento) -> None:
        label = SEGMENTO_LABELS[segmento]
        try:
            tab = page.get_by_text(label, exact=True).first
            if not tab.count():
                raise BVCSegmentSelectionError(f"No se encontró la pestaña BVC {label!r}; se cancela la extracción.")
            if not BVCRentaFija._pestana_confirmada(page, tab):
                tab.click(timeout=8000)
                for _ in range(20):
                    if BVCRentaFija._pestana_confirmada(page, tab):
                        break
                    page.wait_for_timeout(400)
                else:
                    raise BVCSegmentSelectionError(f"La pestaña BVC {label!r} no quedó activa; se cancela la extracción.")
            page.wait_for_timeout(1200)
        except BVCSegmentSelectionError:
            raise
        except Exception as exc:
            raise BVCSegmentSelectionError(f"No se pudo seleccionar la pestaña BVC {label!r}; se cancela la extracción para evitar mezclar segmentos.") from exc

    def _fetch_one(self, segmento: Segmento, fecha: Optional[date]) -> pd.DataFrame:
        path = self._cache_path(segmento, fecha)
        if path and path.exists() and path.stat().st_size > 0:
            try:
                logger.info("Cache hit: %s", path.name)
                return pd.read_parquet(path)
            except Exception as exc:
                logger.warning("Cache inválido %s: %s", path.name, exc)
        try:
            df, _ = self._read_listing(segmento, fecha)
            if path and not df.empty:
                self._save_cache(path, df)
            return df
        except (BVCDateSelectionError, BVCSegmentSelectionError, BVCListingExtractionError):
            raise
        except Exception as exc:
            raise BVCListingExtractionError(f"No se pudo verificar el listado {segmento} fecha={fecha}: {exc}") from exc

    def _seleccionar_fecha(self, page: Page, target: date) -> None:
        """Selecciona y verifica una fecha en el date-picker de BVC.

        BVC renderiza campos visibles separados para año, mes y día y un input
        ISO oculto. Espera a que React hidrate el selector y solo usa el calendario
        como alternativa si los campos separados no están disponibles.
        """
        meses = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
        date_selector = 'input[name="date"][type="date"]'
        year_selector = 'input[name="year"]'
        month_selector = 'input[name="month"]'
        day_selector = 'input[name="day"]'

        # La página puede devolver DOMContentLoaded antes de que React monte el picker.
        try:
            page.wait_for_function(
                """() => document.querySelector('input[name="year"]') ||
                         document.querySelector('input[name="date"][type="date"]') ||
                         document.querySelector('[class*="date-picker"]')""",
                timeout=min(self.timeout, 15000),
            )
        except PlaywrightTimeout:
            title = page.title()
            excerpt = re.sub(r"\s+", " ", page.locator("body").inner_text() if page.locator("body").count() else "")[:300]
            raise BVCDateSelectionError(
                f"BVC no renderizó el selector de fecha para {target.isoformat()}. "
                f"URL={page.url!r}; título={title!r}; contenido={excerpt!r}"
            )

        date_input = page.locator(date_selector).first
        if date_input.count() and date_input.input_value() == target.isoformat():
            return

        year_input = page.locator(year_selector).first
        month_input = page.locator(month_selector).first
        day_input = page.locator(day_selector).first
        calendar_selectors = [
            "button.react-date-picker__calendar-button",
            "button[class*='calendar-button']",
            "[class*='date-picker'] button[aria-expanded]",
            "[class*='date-picker'] button",
        ]
        calendar_button = None
        for selector in calendar_selectors:
            candidate = page.locator(selector).first
            if candidate.count():
                calendar_button = candidate
                break
        if calendar_button is None:
            if year_input.count() and month_input.count() and day_input.count():
                year_input.fill(str(target.year))
                month_input.fill(f"{target.month:02d}")
                day_input.fill(f"{target.day:02d}")
                day_input.press("Tab")
                page.wait_for_timeout(500)
                if date_input.count() and date_input.input_value() == target.isoformat():
                    return
                actual_value = date_input.input_value() if date_input.count() else None
                raise BVCDateSelectionError(
                    f"BVC no confirmó la fecha {target.isoformat()} tras editar año/mes/día; "
                    f"valor actual={actual_value!r}; URL={page.url!r}"
                )
            title = page.title()
            excerpt = re.sub(r"\s+", " ", page.locator("body").inner_text() if page.locator("body").count() else "")[:300]
            raise BVCDateSelectionError(
                f"No se encontró el botón del calendario de BVC para {target.isoformat()}. "
                f"URL={page.url!r}; título={title!r}; contenido={excerpt!r}"
            )

        calendar_button.click()
        page.wait_for_timeout(300)
        nav_label = page.locator("button.react-calendar__navigation__label").first
        if not nav_label.count():
            raise BVCDateSelectionError(
                f"BVC abrió el date-picker pero no mostró el selector del mes. URL={page.url!r}"
            )
        for _ in range(180):
            label = nav_label.inner_text().strip().lower()
            month_found = next((i + 1 for i, name in enumerate(meses) if name in label), None)
            year_match = re.search(r"\b(20\d{2})\b", label)
            if month_found is None or year_match is None:
                raise BVCDateSelectionError(f"No se pudo interpretar el mes/año del calendario: {label!r}")
            current_year = int(year_match.group(1))
            current_month = month_found
            if (current_year, current_month) == (target.year, target.month):
                break
            prev_month = page.locator("button.react-calendar__navigation__prev-button").first
            next_month = page.locator("button.react-calendar__navigation__next-button").first
            if (current_year, current_month) > (target.year, target.month):
                if not prev_month.count() or prev_month.is_disabled():
                    raise BVCDateSelectionError(f"La BVC no permite navegar hasta la fecha {target.isoformat()}")
                prev_month.click()
            else:
                if not next_month.count() or next_month.is_disabled():
                    raise BVCDateSelectionError(f"La BVC no permite navegar hasta la fecha {target.isoformat()}")
                next_month.click()
            page.wait_for_timeout(100)
        else:
            raise BVCDateSelectionError(f"No se alcanzó el mes de la fecha solicitada {target.isoformat()}")
        aria = f"{target.day} de {meses[target.month - 1]} de {target.year}"
        tile = page.locator(f'button.react-calendar__tile:has(abbr[aria-label="{aria}"])').first
        if not tile.count() or tile.is_disabled():
            raise BVCDateSelectionError(f"La BVC no ofrece un día seleccionable para {target.isoformat()}")
        tile.click()
        page.wait_for_timeout(300)
        if not date_input.count() or date_input.input_value() != target.isoformat():
            raise BVCDateSelectionError(f"BVC no confirmó la fecha seleccionada {target.isoformat()}")

