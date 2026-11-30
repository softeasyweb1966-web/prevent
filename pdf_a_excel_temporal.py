"""Convierte el resumen-facturacob.pdf de Biofile a Excel.

Uso:
    python pdf_a_excel_temporal.py entrada.pdf salida.xlsx
"""
import re
import sys
from pathlib import Path

import fitz
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment


def convertir(entrada: Path, salida: Path) -> None:
    documento = fitz.open(entrada)
    texto = "\n".join(pagina.get_text() for pagina in documento)
    periodo = ""
    match = re.search(r"Desde\s+(\d{2}/\d{2}/\d{4})\s+Hasta\s+(\d{2}/\d{2}/\d{4})", texto)
    if match:
        periodo = f"{match.group(1)} al {match.group(2)}"

    filas = []
    lineas = [linea.strip() for linea in texto.splitlines() if linea.strip()]
    ignorar = ('Desde ', 'Empresa', 'Cantidad', 'Página ', 'Impreso el ')
    i = 0
    while i < len(lineas):
        linea = lineas[i]
        if linea.startswith(ignorar):
            i += 1
            continue
        if re.fullmatch(r"\d+", linea) and filas:
            i += 1
            continue
        if i + 1 < len(lineas) and re.fullmatch(r"\d+", lineas[i + 1]):
            filas.append((linea, int(lineas[i + 1])))
            i += 2
            continue
        i += 1

    wb = Workbook()
    ws = wb.active
    ws.title = "Resumen"
    ws.append([f"Resumen facturación y cobro | Período: {periodo}"])
    ws.merge_cells("A1:B1")
    ws.append(["Empresa", "Cantidad"])
    for empresa, cantidad in sorted(filas, key=lambda fila: fila[0].casefold()):
        ws.append([empresa, cantidad])

    azul = PatternFill("solid", fgColor="1F4E78")
    for celda in ws[1]:
        celda.font = Font(color="FFFFFF", bold=True, size=13)
        celda.fill = azul
        celda.alignment = Alignment(horizontal="center")
    for celda in ws[2]:
        celda.font = Font(color="FFFFFF", bold=True)
        celda.fill = PatternFill("solid", fgColor="5B9BD5")
    ws.column_dimensions["A"].width = 85
    ws.column_dimensions["B"].width = 14
    ws.freeze_panes = "A3"
    ws.auto_filter.ref = f"A2:B{ws.max_row}"
    wb.save(salida)
    print(f"Generado: {salida}")
    print(f"Registros: {len(filas)}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Uso: python pdf_a_excel_temporal.py entrada.pdf salida.xlsx")
    convertir(Path(sys.argv[1]), Path(sys.argv[2]))
