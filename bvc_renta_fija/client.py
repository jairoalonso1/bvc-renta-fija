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

OP_COLUMNS = ["Hora", "Rueda", "Precio", "Tasa", "Cantidad", "Volúmenes", "Procedencia",
              "Tipo_operacion", "Nemotecnico", "Fecha", "Segmento", "Fuente_datos", "Identificador_emision"]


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

    def __init__(self, headless: bool = True, timeout: int = 30_000, cache_dir: Optional[str | Path] = None):
        self.headless = headless
        self.timeout = timeout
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
        identifier = str(nemotecnico).strip().upper()
        display_symbol = identifier.split("-", 1)[0]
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

    def get_operaciones_titulo(self, nemotecnico: str, fecha: Optional[FechaLike] = None, segmento: Optional[Segmento] = "deuda_corporativa", slug_url: Optional[str] = None) -> pd.DataFrame:
        """Consulta la API de operaciones BVC usando el mismo handshake del sitio oficial.

        La interfaz pública obtiene un token temporal en /api/handshake y envía
        los encabezados token y k a rest.bvc.com.co. Se captura k de la petición
        que genera el propio frontend para evitar codificar credenciales.
        """
        target = _parse_fecha(fecha) if fecha is not None else _hoy_bvc()
        symbol = str(nemotecnico).strip().upper()
        outcols = OP_COLUMNS
        if segmento not in SEGMENTO_LABELS:
            raise ValueError(f"Segmento inválido: {segmento}")
        if not symbol or not re.fullmatch(r"[A-Z0-9._-]+", symbol):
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

        def capture_api_headers(request):
            if "rest.bvc.com.co/market-information/rf/lvl-3/operation" in request.url:
                headers = request.headers
                if headers.get("k"):
                    captured["k"] = headers["k"]

        page.on("request", capture_api_headers)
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
            return self._normalizar_operaciones_api(result, symbol, target, segmento)[outcols]
        finally:
            page.close()

    def _get_identificadores_emision(self, fecha: FechaLike, segmento: Segmento) -> list[str]:
        """Obtiene los identificadores completos de emisión desde la respuesta JSON de BVC.

        El listado HTML muestra solo el nemotécnico corto y puede mezclar varias
        emisiones del mismo instrumento. La respuesta lvl-2 contiene `mnemonic`
        con el identificador exacto que requiere la ficha intradía.
        """
        target = _parse_fecha(fecha)
        if segmento != "deuda_corporativa":
            # Public debt uses the listing symbol; do not fabricate issuance suffixes.
            listing = self._get(segmento, fecha=target)
            if listing.empty:
                return []
            col = self._col_nemotecnico(listing)
            if col is None:
                raise BVCListingExtractionError("Listado sin nemotécnico")
            return list(dict.fromkeys(listing[col].dropna().astype(str).str.strip().str.upper()))
        self._start()
        assert self._browser is not None
        page = self._context.new_page()
        responses: list[list[dict]] = []

        def capture(response):
            if "market-information/rf/lvl-2?" not in response.url or target.isoformat() not in response.url or not response.ok:
                return
            try:
                payload = response.json()
                rows = payload.get("data", {}).get("tab")
                if isinstance(rows, list) and all(isinstance(row, dict) and "mnemonic" in row for row in rows):
                    responses.append(rows)
            except Exception:
                return

        page.on("response", capture)
        try:
            page.set_default_timeout(self.timeout)
            page.goto("https://www.bvc.com.co/mercado-local-en-linea?tab=renta-fija_deuda-corporativa", wait_until="domcontentloaded")
            page.wait_for_timeout(1800)
            self._seleccionar_segmento(page, segmento)
            self._seleccionar_fecha(page, target)
            page.wait_for_timeout(1800)
            if not responses:
                raise RuntimeError(f"BVC no devolvió el listado JSON de emisiones para {target.isoformat()}")
            # La última respuesta corresponde al estado final tras aplicar la fecha.
            rows = responses[-1]
            ids = []
            seen = set()
            for row in rows:
                value = row.get("mnemonic")
                if not isinstance(value, str) or not value.strip():
                    continue
                value = value.strip()
                if value.upper() not in seen:
                    ids.append(value)
                    seen.add(value.upper())
            return ids
        finally:
            page.close()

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
        diagnostics = {
            "fecha": target.isoformat(),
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

        try:
            identifiers = self._get_identificadores_emision(target, seg)
            identifiers = list(dict.fromkeys(str(i).strip().upper() for i in identifiers if str(i).strip()))
            if nemotecnico is not None:
                symbol = nemotecnico.strip().upper()
                identifiers = [i for i in identifiers if i == symbol or i.split("-", 1)[0] == symbol]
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
            result = pd.DataFrame(columns=outcols)
            result.attrs["diagnostics"] = dict(diagnostics)
            return result
        if not identifiers:
            diagnostics["estado"] = "sin_emisiones"
            return empty_result()

        frames = []
        root = "https://www.bvc.com.co/renta-fija-deuda-corporativa"
        for identifier in identifiers:
            diagnostics["emisiones_consultadas"] += 1
            try:
                slug_url = (
                    f"{root}/{identifier.lower()}?tab=operaciones"
                    if seg == "deuda_corporativa" else None
                )
                df = self.get_operaciones_titulo(
                    identifier, fecha=target, segmento=seg, slug_url=slug_url
                )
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
            return empty_result()

        result = pd.concat(frames, ignore_index=True)
        if "Hora" in result.columns:
            result = result.sort_values("Hora", kind="stable", na_position="last")
        result = result.reindex(columns=outcols).reset_index(drop=True)
        diagnostics["filas"] = len(result)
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
        return self.cache_dir / f"v2_{segmento}_{key}.parquet"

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
        self._start()
        assert self._browser is not None
        page = self._context.new_page()
        try:
            page.set_default_timeout(self.timeout)
            page.goto(BASE_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            self._seleccionar_segmento(page, segmento)
            if fecha is not None:
                self._seleccionar_fecha(page, fecha)
            page.wait_for_function("() => document.querySelector('table') || /no hay cifras|no hay movimientos|no tenemos movimientos/i.test(document.body.innerText)", timeout=12_000)
            page.wait_for_timeout(1200)
            html = page.content()
            if not page.locator("table").count() and _no_movimientos(page.locator("body").inner_text()):
                return pd.DataFrame()
            dfs = pd.read_html(io.StringIO(html))
            if not dfs:
                raise BVCListingExtractionError("BVC no devolvió tablas verificables")
            df = None
            for candidate in dfs:
                cols = [str(c).lower() for c in candidate.columns]
                if any("nemot" in c for c in cols):
                    df = candidate
                    break
            if df is None:
                if _no_movimientos(page.locator("body").inner_text()):
                    return pd.DataFrame()
                raise BVCListingExtractionError("BVC no devolvió una tabla con nemotécnico")
            df = self._limpiar(df)
            if path and not df.empty:
                self._save_cache(path, df)
            return df
        except (BVCDateSelectionError, BVCSegmentSelectionError):
            # Never return silently when the requested date or segment was not selected.
            raise
        except Exception as exc:
            raise BVCListingExtractionError(f"No se pudo verificar el listado {segmento} fecha={fecha}: {exc}") from exc
        finally:
            page.close()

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
