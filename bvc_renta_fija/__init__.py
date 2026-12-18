"""
bvc_renta_fija — Scraper y reportes de renta fija de la Bolsa de Valores de Colombia.
"""

from .client import BVCRentaFija, BVCOperationsExtractionError
from .report import generar_reporte_html, enriquecer, generar_reporte_corporativa

from .market_reports import generar_reporte_operaciones_dia, generar_reporte_cierres_tes
from .tes_curves import calcular_curvas_tes
from .cdt_rates import conciliar_tasas_cdt
from .funding import conciliar_financiacion, curva_simultaneas

__version__ = "0.3.9"
__all__ = ["BVCRentaFija", "BVCOperationsExtractionError", "generar_reporte_html", "enriquecer", "generar_reporte_corporativa", "generar_reporte_operaciones_dia", "generar_reporte_cierres_tes", "calcular_curvas_tes", "conciliar_tasas_cdt", "conciliar_financiacion", "curva_simultaneas"]

