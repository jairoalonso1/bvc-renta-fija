import argparse
from bvc_renta_fija import BVCRentaFija
from bvc_renta_fija.market_reports import generar_reporte_operaciones_dia

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Informe de operaciones Frontera Eficiente')
    parser.add_argument('--fecha', help='YYYY-MM-DD; por defecto hoy en Colombia')
    parser.add_argument('--segmento', default='deuda_corporativa')
    parser.add_argument('--nemo')
    parser.add_argument('--salida')
    parser.add_argument('--unidad-volumen', default='Unidad BVC')
    args = parser.parse_args()
    with BVCRentaFija() as client:
        print(generar_reporte_operaciones_dia(client, fecha=args.fecha, segmento=args.segmento,
              nemotecnico=args.nemo, output_html=args.salida, unidad_volumen=args.unidad_volumen))
