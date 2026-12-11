"""Reporte de calibración en PDF: plantilla `QgsPrintLayout` programática.

Hilo GUI únicamente (lo llama el slot «Reporte de Calibración» tras la tarea
de cálculo): `QgsPrintLayout`/`QgsLayoutExporter` no son thread-safe y el
contrato del plugin prohíbe tocar QGIS desde el worker de un `QgsTask`. Los
datos llegan ya calculados en el modelo plano de `report_logic.
build_pdf_report_model`; aquí solo se vuelcan en items del layout.

Estructura (A4 vertical, márgenes de 10 mm):

- pág. 1: título, subtítulo/insumos, resumen agregado, mapa de la red con la
  simbología actual de la capa de red (si hay) y pie;
- pág. 2: reparto por clase de GEH, histograma, métricas de ajuste y peores
  links observado vs modelado (los gráficos SVG del HTML pasan a texto
  tabulado: únicos datos que el modelo maneja);
- pág. 3: peores horas;
- págs. 4+: tabla completa de links, troceada (un `QgsLayoutItemLabel` por
  página, encabezado repetido).

El mapa no necesita `QgsMapRendererParallelJob`: el `QgsLayoutItemMap`
renderiza de forma síncrona al exportar (`QgsLayoutExporter.exportToPdf`
corre en este mismo hilo), con las capas y estilos que tenga la capa de red
en el proyecto.
"""

from __future__ import annotations

import os

from qgis.core import (QgsLayoutExporter, QgsLayoutItemLabel,
                       QgsLayoutItemMap, QgsLayoutItemPage, QgsPrintLayout,
                       QgsProject, QgsRectangle)
from qgis.PyQt.QtCore import QRectF
from qgis.PyQt.QtGui import QFont

#: Geometría de la plantilla (mm, A4 vertical: 210 × 297).
_MARGIN = 10.0
_CONTENT_W = 190.0
_MAP_H = 110.0
_FOOTER_Y = 282.0

#: Filas de la tabla completa por página (mono 8 pt ≈ 3.9 mm/línea).
_ROWS_PER_PAGE = 40


def _font(family: str, size: float, bold: bool = False) -> QFont:
    font = QFont(family)
    font.setPointSizeF(size)
    font.setBold(bold)
    return font


def _set_label_font(item: QgsLayoutItemLabel, font: QFont) -> None:
    """`setFont` (deprecated en QGIS ≥ 3.38 pero presente) o su sustituto."""
    try:
        item.setFont(font)
    except AttributeError:  # pragma: no cover - QGIS sin setFont
        from qgis.core import QgsTextFormat

        text_format = QgsTextFormat()
        text_format.setFont(font)
        item.setTextFormat(text_format)


def _table_text(header, rows) -> str:
    """Filas tabulan alineadas a la izquierda (fuente monoespaciada)."""
    widths = [len(str(cell)) for cell in header]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(str(cell)))

    def _line(cells) -> str:
        return "  ".join(str(cell).ljust(widths[index])
                         for index, cell in enumerate(cells)).rstrip()

    lines = [_line(header)] + [_line(row) for row in rows]
    return "\n".join(lines)


def _pairs_text(rows) -> str:
    """Pares etiqueta/valor alineados por la etiqueta más larga."""
    if not rows:
        return "—"
    width = max(len(label) for label, _value in rows)
    return "\n".join(f"{label.ljust(width)}  {value}"
                     for label, value in rows)


class _LayoutBuilder:
    """Coloca items sobre páginas A4 creadas bajo demanda."""

    def __init__(self, project):
        self.layout = QgsPrintLayout(project)
        self.layout.initializeDefaults()
        self.pages = self.layout.pageCollection()
        # La página por defecto puede venir en horizontal: fijar A4 vertical.
        self.pages.pages()[0].setPageSize(
            "A4", QgsLayoutItemPage.Portrait)

    def ensure_page(self, index: int) -> None:
        while self.pages.pageCount() <= index:
            self.pages.extendByNewPage()

    def _origin(self, page: int):
        self.ensure_page(page)
        return self.pages.pages()[page].pos()

    def label(self, text, page, y, *, font, x=_MARGIN, width=_CONTENT_W,
              height=10.0):
        item = QgsLayoutItemLabel(self.layout)
        item.setText(text)
        _set_label_font(item, font)
        self.layout.addLayoutItem(item)
        origin = self._origin(page)
        item.attemptSetSceneRect(
            QRectF(origin.x() + x, origin.y() + y, width, height))
        return item

    def heading(self, text, page, y):
        return self.label(text, page, y, font=_font("Sans", 13, bold=True),
                          height=8.0)

    def body(self, text, page, y, *, height=10.0):
        return self.label(text, page, y, font=_font("Sans", 10),
                          height=height)

    def table(self, text, page, y, *, height=10.0):
        return self.label(text, page, y, font=_font("Monospace", 8),
                          height=height)

    def map(self, layer, page, y, *, height=_MAP_H):
        item = QgsLayoutItemMap(self.layout)
        self.layout.addLayoutItem(item)
        origin = self._origin(page)
        item.attemptSetSceneRect(
            QRectF(origin.x() + _MARGIN, origin.y() + y,
                   _CONTENT_W, height))
        item.setLayers([layer])
        extent = layer.extent()
        if extent is not None and not extent.isEmpty():
            pad_x = max(extent.width() * 0.05, 1e-9)
            pad_y = max(extent.height() * 0.05, 1e-9)
            item.setExtent(QgsRectangle(
                extent.xMinimum() - pad_x, extent.yMinimum() - pad_y,
                extent.xMaximum() + pad_x, extent.yMaximum() + pad_y))
        item.setFrameEnabled(True)
        return item


def create_report_layout(model, network_layer=None, project=None):
    """`QgsPrintLayout` con el reporte volcado desde `model` (dict plano).

    Sin capa de red (o con extensión vacía) la página 1 lleva una nota en
    lugar del mapa y el resto del reporte se genera igual.
    """
    project = project or QgsProject.instance()
    builder = _LayoutBuilder(project)

    # --- página 1: título, resumen y mapa -------------------------------
    builder.label(model["title"], 0, 10.0,
                  font=_font("Sans", 20, bold=True), height=12.0)
    meta = [model.get("subtitle", "")]
    meta.extend(model.get("insumos") or [])
    builder.body("\n".join(line for line in meta if line), 0, 26.0,
                 height=6.0 * max(len(meta), 1))

    y = 26.0 + 6.0 * max(len(meta), 1) + 4.0
    builder.heading("Resumen", 0, y)
    summary_rows = model.get("summary_rows") or []
    builder.body(_pairs_text(summary_rows), 0, y + 10.0,
                 height=5.0 * max(len(summary_rows), 1))

    map_y = y + 10.0 + 5.0 * max(len(summary_rows), 1) + 6.0
    builder.heading("Mapa de la red", 0, map_y)
    extent = network_layer.extent() if network_layer is not None else None
    if network_layer is not None and extent is not None \
            and not extent.isEmpty():
        builder.map(network_layer, 0, map_y + 10.0)
    else:
        builder.body(
            "Sin capa de red en el proyecto en el momento de generar el "
            "reporte: el mapa no se incluye.", 0, map_y + 10.0, height=10.0)
    builder.label(model.get("footer", ""), 0, _FOOTER_Y,
                  font=_font("Sans", 8), height=10.0)

    # --- página 2: clases, histograma, métricas y peores links ----------
    builder.heading("Distribución por clase de GEH", 1, 10.0)
    class_rows = model.get("class_rows") or []
    builder.body(_pairs_text(class_rows), 1, 20.0,
                 height=5.0 * max(len(class_rows), 1))

    y = 20.0 + 5.0 * max(len(class_rows), 1) + 6.0
    builder.heading("Histograma de GEH diario", 1, y)
    hist_rows = model.get("histogram_rows") or []
    builder.body(_pairs_text(hist_rows), 1, y + 10.0,
                 height=5.0 * max(len(hist_rows), 1))

    y += 10.0 + 5.0 * max(len(hist_rows), 1) + 6.0
    builder.heading("Métricas de ajuste (observado vs modelado)", 1, y)
    metrics_rows = model.get("metrics_rows") or []
    builder.body(_pairs_text(metrics_rows), 1, y + 10.0,
                 height=5.0 * max(len(metrics_rows), 1))

    y += 10.0 + 5.0 * max(len(metrics_rows), 1) + 6.0
    worst_rows = model.get("worst_link_rows") or []
    builder.heading(
        f"Observado vs modelado (peores {len(worst_rows)} links)", 1, y)
    builder.table(
        _table_text(model.get("worst_link_header") or (), worst_rows),
        1, y + 10.0, height=4.0 * (len(worst_rows) + 1))

    # --- página 3: peores horas -----------------------------------------
    builder.heading("Peores horas", 2, 10.0)
    if model.get("hourly_empty_note"):
        builder.body(model["hourly_empty_note"], 2, 20.0, height=10.0)
    else:
        hour_rows = model.get("worst_hour_rows") or []
        builder.table(
            _table_text(model.get("worst_hour_header") or (), hour_rows),
            2, 20.0, height=4.0 * (len(hour_rows) + 1))

    # --- páginas 4+: tabla completa troceada ----------------------------
    link_rows = model.get("link_rows") or []
    header = model.get("link_header") or ()
    chunks = [link_rows[i:i + _ROWS_PER_PAGE]
              for i in range(0, len(link_rows), _ROWS_PER_PAGE)] or [[]]
    for index, chunk in enumerate(chunks):
        page = 3 + index
        builder.heading("Todos los links", page, 10.0)
        builder.table(_table_text(header, chunk), page, 20.0,
                      height=4.0 * (len(chunk) + 1))

    return builder.layout


def export_report_pdf(model, output_path, network_layer=None,
                      project=None) -> str:
    """Escribe el PDF de `model` en `output_path` y devuelve la ruta.

    Debe correr en el hilo GUI: construye el layout y llama a
    `QgsLayoutExporter.exportToPdf`, que renderiza el mapa de forma síncrona
    (sin `QgsMapRendererParallelJob` explícito). Lanza `RuntimeError` con el
    código del exporter si la escritura falla (p. ej. ruta sin permisos).
    """
    directory = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(directory, exist_ok=True)
    layout = create_report_layout(model, network_layer=network_layer,
                                  project=project)
    settings = QgsLayoutExporter.PdfExportSettings()
    result = QgsLayoutExporter(layout).exportToPdf(output_path, settings)
    if result != QgsLayoutExporter.Success:
        raise RuntimeError(
            f"QgsLayoutExporter devolvió {int(result)} al escribir "
            f"'{output_path}'")
    return output_path
