"""Opt-in real BVC acceptance test; never collected as a mocked unit test."""
import json
import os
from pathlib import Path

import pandas as pd

from bvc_renta_fija.client import BVCRentaFija, OP_COLUMNS, SEGMENTO_LABELS
from bvc_renta_fija import conciliar_tasas_cdt, conciliar_financiacion


def main():
    fecha = os.environ.get("BVC_DATE", "2026-10-26")
    segmento = os.environ["BVC_SEGMENT"]
    if segmento not in SEGMENTO_LABELS:
        raise ValueError("Invalid segment")
    output = Path("bvc-acceptance")
    output.mkdir(exist_ok=True)
    evidence = {"fecha": fecha, "segmento": segmento, "resultado": "iniciando"}
    try:
        with BVCRentaFija(headless=True, timeout=30000, cache_dir=None) as client:
            print("Consultando listado de BVC:", fecha, segmento, flush=True)
            listado = client._get(segmento, fecha=fecha)
            evidence["filas_listado"] = len(listado)
            assert not listado.empty, "Historical trading case returned an empty listing"
            listado.to_csv(output / "listado.csv", index=False)
            evidence["emisiones_listado"] = int(listado["Identificador_emision"].nunique())
            evidence["tipos_negociacion"] = listado["Tipo_negociacion"].fillna("Sin clasificar").value_counts().to_dict()
            print(json.dumps(evidence, ensure_ascii=False, default=str), flush=True)
            print("Filas listado:", len(listado), flush=True)
            print("Consultando todas las emisiones, sin límite", flush=True)
            try:
                ops = client.get_operaciones_dia(fecha, segmento=segmento)
            finally:
                evidence["diagnostico"] = client.last_operations_diagnostics
            print(json.dumps(evidence["diagnostico"], ensure_ascii=False, default=str), flush=True)
            ops.to_csv(output / "operaciones.csv", index=False)
            d = evidence["diagnostico"]
            assert d["estado"] in {"ok", "sin_operaciones"}, d
            assert d["emisiones_encontradas"] > 0, d
            assert d["emisiones_encontradas"] == evidence["emisiones_listado"], d
            assert set(ops["Identificador_emision"]).issubset(set(listado["Identificador_emision"])), d
            assert d["emisiones_encontradas"] == d["emisiones_planificadas"] == d["emisiones_consultadas"], d
            assert not d["consultas_fallidas"] and not d["limitado"], d
            assert d["emisiones_con_datos"] + d["emisiones_sin_datos"] == d["emisiones_consultadas"], d
            assert d["emisiones_red"] + d["emisiones_cache"] + d["emisiones_omitidas_cero"] == d["emisiones_consultadas"], d
            assert set(d["identificadores_cero_verificado"]).issubset(client._emisiones_cero_verificado(listado)), d
            assert list(ops.columns) == OP_COLUMNS
            assert d["filas"] == len(ops)
            has_activity = any(pd.to_numeric(listado[col], errors="coerce").fillna(0).ne(0).any()
                               for col in ("Cantidad", "Volúmenes"))
            if has_activity:
                assert not ops.empty, "BVC listed trading activity but no operations were extracted"
            if ops.empty:
                assert d["estado"] == "sin_operaciones"
                evidence["resultado"] = "ok"
                evidence["sesion_sin_operaciones"] = True
                print("LIVE_BVC_VERIFIED_NO_OPERATIONS", flush=True)
                return
            assert ops["Fecha"].eq(fecha).all()
            assert ops["Segmento"].eq(segmento).all()
            assert ops["Identificador_emision"].notna().all()
            assert ops["Tipo_operacion"].notna().all()
            assert ops["Fuente_datos"].eq("BVC").all()
            enriched = conciliar_tasas_cdt(listado, ops)
            assert len(enriched) == len(ops)
            pd.testing.assert_series_equal(enriched["Tasa"], ops["Tasa"])
            enriched.to_csv(output / "operaciones_conciliadas.csv", index=False)
            funding = conciliar_financiacion(listado, ops, fecha=fecha, segmento=segmento)
            funding.to_csv(output / "reconciliacion_financiacion.csv", index=False)
            evidence["fuentes_tasa"] = enriched["Fuente_tasa"].value_counts().to_dict()
            evidence["conciliacion_financiacion"] = funding["Estado"].value_counts().to_dict()
            counts = ops.groupby("Tipo_operacion", dropna=False).size().to_dict()
            evidence["operaciones_por_tipo"] = counts
            symbol = str(ops.iloc[0]["Nemotecnico"])
            print("Validando consulta NEMO sin reutilizar caché:", symbol, flush=True)
            client.reuse_historical = False
            subset = client.get_operaciones_nemotecnico(symbol, fecha, segmento=segmento)
            expected = ops.loc[ops["Nemotecnico"] == symbol]
            # Compare multisets of complete rows, preserving distinct trades even if equal.
            def rows(frame):
                return sorted(json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
                              for row in frame.astype(object).where(pd.notna(frame), None).to_dict("records"))
            assert rows(subset) == rows(expected), "Exact NEMO lookup differs from full-day extraction"
            evidence["nemo_verificado"] = symbol
            evidence["filas_nemo"] = len(subset)
            evidence["resultado"] = "ok"
            print("LIVE_BVC_FULL_MARKET_OK", flush=True)
    except Exception as exc:
        evidence["resultado"] = "error"
        evidence["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        (output / "diagnostico.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        print(json.dumps(evidence, ensure_ascii=False, default=str), flush=True)


if __name__ == "__main__":
    main()
