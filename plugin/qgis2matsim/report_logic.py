"""Reporte de calibración en HTML autocontenido (F5.1), sin Qt ni QGIS.

Genera un único archivo HTML con los mismos insumos que «Ver Calibración»:
``CalibrationResult`` (por link) y el ``summary`` agregado de
`matsimkit.calibration`. Todo viaja inline (CSS y gráficos SVG construidos
aquí): sin JS, sin fuentes, sin recursos externos; se abre en cualquier
navegador offline. La decisión de qué mostrar vive aquí (pura, testeable);
la capa Qt solo recolecta insumos, escribe el archivo y lo abre.

Nunca se descarta un link: la tabla completa incluye los sin volumen
simulado («sin dato») y los de conteo parcial, ordenados por GEH
descendente para que lo peor quede arriba.

Las métricas de ajuste (R² y %RMSE) y el gráfico de dispersión viven aquí
y no en `matsimkit.calibration`: ese motor solo expone GEH/cobertura y este
módulo debe importarse sin matsimkit instalado (igual que los umbrales GEH
espejo). Fórmulas estándar, sobre los pares observado/modelado comparables
(los mismos que tienen GEH diario): ``R² = 1 − SSE/SST`` con SST respecto
a la media observada, ``%RMSE = 100·RMSE/media(observado)``.
"""

from __future__ import annotations

import html
import math
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # solo para anotaciones; matsimkit se importa en la UI
    from matsimkit.calibration import CalibrationResult

#: Archivo generado junto a la salida/conteos; se sobrescribe en cada ejecución.
REPORT_FILENAME = "qgis2matsim_reporte_calibracion.html"

#: Mismo reporte en PDF, junto a la salida/conteos o donde elija el usuario.
REPORT_PDF_FILENAME = "qgis2matsim_reporte_calibracion.pdf"

#: Encabezados de las tablas del modelo PDF (texto plano tabulado; los mismos
#: títulos que usa el HTML para que ambos formatos digan lo mismo).
PDF_LINK_HEADER = ("Link", "Observado", "Modelado", "GEH", "Estado",
                   "Peor GEH/hora", "Cobertura")
PDF_WORST_LINK_HEADER = ("Link", "Observado", "Modelado", "GEH", "Estado")
PDF_FACTOR_FOOTER = ("Generado por QGIS2MATSim (plugin GPL-2.0-or-later; "
                     "núcleo matsimkit MIT). GEH = √(2·(M−C)²/(M+C)); "
                     "bien < 5, revisar 5–10, malo ≥ 10.")


#: Umbrales estándar del GEH, espejo de `matsimkit.calibration` (igual que
#: `counts_layers`: este módulo se importa sin matsimkit instalado).
GEH_GOOD = 5.0
GEH_ACCEPTABLE = 10.0

#: Peores links que se grafican (barras observado vs modelado) y horas que
#: llenan la tabla de peores horas.
CHART_LINKS = 12

#: Bines del histograma de GEH: ``(etiqueta, mínimo inclusivo)``; el último
#: bin es abierto (>= 20).
GEH_BINS = (("0–5", 0.0), ("5–10", 5.0), ("10–15", 10.0),
            ("15–20", 15.0), ("20+", 20.0))

_CLASS_COLORS = {"ok": "#2e7d32", "revisar": "#f9a825", "malo": "#c62828",
                 "sin_dato": "#9e9e9e"}
_CLASS_LABELS = {"ok": "bien (GEH &lt; 5)", "revisar": "revisar (5–10)",
                 "malo": "malo (GEH ≥ 10)", "sin_dato": "sin dato"}

_SCALE_LABELS = {"diario": "GEH diario", "horario": "GEH horario",
                 "sin_dato": "sin comparación"}


def _esc(value) -> str:
    """Texto seguro para HTML (ids de link y rutas pueden traer cualquier cosa)."""
    return html.escape(str(value), quote=True)


def _fmt_volume(value) -> str:
    """Volumen legible: entero si es entero, 1 decimal si no, «—» si falta."""
    if value is None:
        return "—"
    number = float(value)
    if number.is_integer():
        return f"{number:.0f}"
    return f"{number:.1f}"


def _fmt_geh(value) -> str:
    """GEH con 1 decimal, o «—» si no se puede comparar."""
    return "—" if value is None else f"{value:.1f}"


def _class_of(item) -> str:
    """Clase del GEH de un resultado (mismo vocabulario que la capa del mapa)."""
    return getattr(item, "geh_class", None) or "sin_dato"


def _sort_key(item):
    """Orden de la tabla completa: GEH diario descendente, luego el peor
    GEH horario, y al final los links sin volumen simulado."""
    geh_value = getattr(item, "geh", None)
    if geh_value is not None:
        return (0, -geh_value)
    hourly_max = getattr(item, "max_hourly_geh", None)
    if hourly_max is not None:
        return (1, -hourly_max)
    return (2, 0.0)


def _hourly_entries(results):
    """``(link_id, hora, geh)`` de todos los desgloses horarios."""
    for item in results:
        for hour, value in item.hourly:
            yield item.link_id, hour, value


# ------------------------------------------------------------------ gráficos


def _svg_distribution(classes: dict) -> str:
    """Barras horizontales con el reparto de links por clase de GEH."""
    rows = [(name, classes.get(name, 0)) for name in
            ("ok", "revisar", "malo", "sin_dato")]
    top = max(count for _name, count in rows) or 1
    parts = [
        '<svg class="chart" width="720" height="172" role="img"'
        ' aria-label="Distribución de links por clase de GEH">']
    y = 0
    for name, count in rows:
        bar = int(500 * count / top)
        parts.append(
            f'<text x="0" y="{y + 15}" class="label">{_CLASS_LABELS[name]}</text>'
            f'<rect x="150" y="{y + 2}" width="{bar}" height="16" rx="3"'
            f' fill="{_CLASS_COLORS[name]}"/>'
            f'<text x="{154 + bar}" y="{y + 15}" class="value">{count}</text>')
        y += 40
    parts.append('</svg>')
    return "".join(parts)


def _svg_histogram(values: list) -> str:
    """Histograma de GEH diarios en los bines `GEH_BINS`."""
    if not values:
        return ('<p class="empty">No hay GEH diarios que histogramar (¿conteo '
                'parcial con fuente horaria?).</p>')
    counts = [0] * len(GEH_BINS)
    for value in values:
        index = len(counts) - 1
        for position, (_label, low) in enumerate(GEH_BINS[:-1]):
            if value < low + 5.0:
                index = position
                break
        counts[index] += 1
    top = max(counts) or 1
    width = 118
    parts = [
        '<svg class="chart" width="720" height="200" role="img"'
        ' aria-label="Histograma de GEH">']
    for position, (label, low) in enumerate(GEH_BINS):
        height = int(140 * counts[position] / top)
        color = _CLASS_COLORS[
            "malo" if low >= GEH_ACCEPTABLE
            else "revisar" if low >= GEH_GOOD else "ok"]
        x = position * (width + 10) + 60
        parts.append(
            f'<rect x="{x}" y="{160 - height}" width="{width}"'
            f' height="{height}" fill="{color}"/>'
            f'<text x="{x + width / 2}" y="{180}" class="tick">{label}</text>'
            f'<text x="{x + width / 2}" y="{156 - height}" class="value">'
            f'{counts[position]}</text>')
    parts.append(
        '<line x1="55" y1="160" x2="690" y2="160" stroke="#b0b0b0"/>'
        '</svg>')
    return "".join(parts)


def _nice_max(value: float) -> float:
    """Máximo del eje redondeado hacia arriba a 1/2/2.5/5×10^k (legible)."""
    if value <= 0:
        return 1.0
    magnitude = 10.0 ** math.floor(math.log10(value))
    for factor in (1.0, 2.0, 2.5, 5.0, 10.0):
        if value <= factor * magnitude:
            return factor * magnitude
    return 10.0 * magnitude


def _fmt_axis(value: float) -> str:
    """Tick de eje: entero sin decimales, si no 1 decimal."""
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.1f}"


def _fmt_metric(value, digits: int) -> str:
    """Métrica con `digits` decimales, o «—» si no está definida."""
    return "—" if value is None else f"{value:.{digits}f}"


def calibration_metrics(pairs) -> dict:
    """R² y %RMSE de pares ``(observado, modelado)``, sin dependencias.

    ``R² = 1 − SSE/SST`` (SST respecto a la media observada) y
    ``%RMSE = 100·RMSE/media(observado)``. Devuelve ``count``, ``rmse``,
    ``mean_observed``, ``r2`` y ``rmse_pct``; los valores quedan en ``None``
    cuando no están definidos: sin pares, observado constante (SST = 0, salvo
    ajuste perfecto: R² = 1) o media observada nula (%RMSE).
    """
    values = [(float(observed), float(modelled))
              for observed, modelled in pairs]
    count = len(values)
    if not count:
        return {"count": 0, "r2": None, "rmse": None, "rmse_pct": None,
                "mean_observed": None}
    mean_observed = sum(observed for observed, _ in values) / count
    sse = sum((modelled - observed) ** 2 for observed, modelled in values)
    sst = sum((observed - mean_observed) ** 2 for observed, _ in values)
    rmse = math.sqrt(sse / count)
    if sst == 0.0:
        r2 = 1.0 if sse == 0.0 else None
    else:
        r2 = 1.0 - sse / sst
    rmse_pct = None if mean_observed == 0 else 100.0 * rmse / mean_observed
    return {"count": count, "r2": r2, "rmse": rmse, "rmse_pct": rmse_pct,
            "mean_observed": mean_observed}


def _svg_scatter(pairs) -> str:
    """Dispersión observado vs modelado con diagonal ideal ``y = x``."""
    if not pairs:
        return ('<p class="empty">Ningún link tiene observado y modelado: no '
                'hay dispersión que dibujar.</p>')
    values = [(float(observed), float(modelled))
              for observed, modelled in pairs]
    top = _nice_max(max(max(observed, modelled)
                        for observed, modelled in values))
    left, margin = 90.0, 24.0
    size = 380.0
    right = left + size
    bottom = margin + size

    def px(value):
        return left + size * value / top

    def py(value):
        return bottom - size * value / top

    parts = [
        f'<svg class="chart" width="580" height="{bottom + 56:.0f}"'
        ' role="img" aria-label="Dispersión observado vs modelado">',
        f'<line x1="{left:.0f}" y1="{bottom:.0f}" x2="{right:.0f}"'
        f' y2="{bottom:.0f}" stroke="#b0b0b0"/>',
        f'<line x1="{left:.0f}" y1="{margin:.0f}" x2="{left:.0f}"'
        f' y2="{bottom:.0f}" stroke="#b0b0b0"/>',
    ]
    for index in range(5):
        value = top * index / 4
        parts.append(
            f'<text x="{left - 8:.0f}" y="{py(value) + 4:.1f}" class="axis"'
            f' text-anchor="end">{_fmt_axis(value)}</text>'
            f'<line x1="{px(value):.1f}" y1="{bottom:.0f}"'
            f' x2="{px(value):.1f}" y2="{bottom + 5:.0f}" stroke="#b0b0b0"/>'
            f'<text x="{px(value):.1f}" y="{bottom + 20:.0f}" class="axis"'
            f' text-anchor="middle">{_fmt_axis(value)}</text>')
        if index:
            parts.append(
                f'<line x1="{left:.0f}" y1="{py(value):.1f}"'
                f' x2="{right:.0f}" y2="{py(value):.1f}" stroke="#eeeeee"/>')
    parts.append(
        f'<line x1="{px(0):.1f}" y1="{py(0):.1f}" x2="{px(top):.1f}"'
        f' y2="{py(top):.1f}" stroke="#c62828" stroke-dasharray="6 4"/>'
        f'<text x="{px(top) - 6:.1f}" y="{py(top) + 18:.1f}" class="axis"'
        ' text-anchor="end">y = x (ideal)</text>')
    for observed, modelled in values:
        parts.append(
            f'<circle cx="{px(observed):.1f}" cy="{py(modelled):.1f}"'
            ' r="3.4" fill="#1565c0" fill-opacity="0.75"/>')
    parts.append(
        f'<text x="{left + size / 2:.0f}" y="{bottom + 42:.0f}" class="axis"'
        ' text-anchor="middle">Observado (volumen diario)</text>'
        f'<text x="22" y="{margin + size / 2:.0f}" class="axis"'
        f' text-anchor="middle" transform="rotate(-90 22 '
        f'{margin + size / 2:.0f})">Modelado</text>'
        '</svg>')
    return "".join(parts)


def _metrics_line(metrics: dict) -> str:
    """Línea con R², %RMSE y número de pares del ajuste."""
    return (
        f'<p class="metrics"><strong>R²</strong> = '
        f'{_fmt_metric(metrics["r2"], 3)} · <strong>%RMSE</strong> = '
        f'{_fmt_metric(metrics["rmse_pct"], 1)} · pares comparables: '
        f'{metrics["count"]}.</p>')


def _scatter_block(pairs) -> str:
    """Gráfico de dispersión más sus métricas de ajuste."""
    return _svg_scatter(pairs) + _metrics_line(calibration_metrics(pairs))


def _svg_compare(items) -> str:
    """Barras horizontales observado vs modelado de los peores links."""
    if not items:
        return ('<p class="empty">Ningún link tiene GEH diario: no hay nada '
                'que comparar en barras.</p>')
    top = max(max(item.observed, item.modelled or 0.0) for item in items) or 1
    parts = [
        '<svg class="chart" width="720" '
        f'height="{len(items) * 44 + 20}" role="img" aria-label="'
        'Observado vs modelado por link">']
    y = 0
    for item in items:
        observed = int(500 * item.observed / top)
        modelled = int(500 * (item.modelled or 0.0) / top)
        parts.append(
            f'<text x="0" y="{y + 26}" class="label">{_esc(item.link_id)}</text>'
            f'<rect x="150" y="{y + 4}" width="{observed}" height="14"'
            ' fill="#1565c0"/>'
            f'<rect x="150" y="{y + 20}" width="{modelled}" height="14"'
            ' fill="#ef6c00"/>'
            f'<text x="{154 + max(observed, modelled)}" y="{y + 15}"'
            f' class="value">{_fmt_volume(item.observed)} / '
            f'{_fmt_volume(item.modelled)}</text>')
        y += 44
    legend_y = len(items) * 44 + 6
    parts.append(
        f'<g transform="translate(150,{legend_y})">'
        '<rect width="12" height="12" fill="#1565c0"/>'
        '<text x="18" y="11" class="tick" text-anchor="start">observado</text>'
        '<rect x="110" width="12" height="12" fill="#ef6c00"/>'
        '<text x="128" y="11" class="tick" text-anchor="start">modelado</text>'
        '</g></svg>')
    return "".join(parts)


# -------------------------------------------------------------------- tablas


def _badge(cls: str) -> str:
    return (f'<span class="badge" style="background:'
            f'{_CLASS_COLORS[cls]}">{_CLASS_LABELS[cls]}</span>')


def _full_table(results) -> str:
    """Tabla completa por link: lo peor arriba, sin descartar a nadie."""
    ordered = sorted(results, key=_sort_key)
    parts = ['<table><thead><tr><th>Link</th><th>Observado</th>'
             '<th>Modelado</th><th>GEH</th><th>Estado</th>'
             '<th>Peor GEH por hora</th><th>Cobertura</th></tr></thead><tbody>']
    for item in ordered:
        coverage = (f'{item.coverage}/24 h'
                    + (' (parcial)' if item.coverage < 24 else ''))
        parts.append(
            f'<tr><td class="mono">{_esc(item.link_id)}</td>'
            f'<td>{_fmt_volume(item.observed)}</td>'
            f'<td>{_fmt_volume(item.modelled)}</td>'
            f'<td>{_fmt_geh(item.geh)}</td>'
            f'<td>{_badge(_class_of(item))}</td>'
            f'<td>{_fmt_geh(item.max_hourly_geh)}</td>'
            f'<td>{coverage}</td></tr>')
    parts.append('</tbody></table>')
    return "".join(parts)


def _worst_hours_table(results) -> str:
    """Top `CHART_LINKS` horas con mayor GEH horario."""
    entries = sorted(_hourly_entries(results), key=lambda entry: -entry[2])
    if not entries:
        return ('<p class="empty">El desglose horario está vacío: la fuente '
                'de volúmenes es diaria o los conteos cubren todo el día.'
                '</p>')
    parts = ['<table><thead><tr><th>Link</th><th>Hora</th><th>GEH</th>'
             '</tr></thead><tbody>']
    for link_id, hour, value in entries[:CHART_LINKS]:
        parts.append(
            f'<tr><td class="mono">{_esc(link_id)}</td>'
            f'<td>{hour:02d}:00–{hour + 1:02d}:00</td>'
            f'<td>{_fmt_geh(value)}</td></tr>')
    parts.append('</tbody></table>')
    return "".join(parts)


# ------------------------------------------------------------------ reporte


def _cards(summary: dict) -> str:
    """Tarjetas del resumen agregado (los valores ya calculados por summary)."""
    mean = summary.get("mean_geh")
    max_geh = summary.get("max_geh")
    max_hourly = summary.get("max_hourly_geh")
    cards = [
        ("Links con conteo", summary.get("links", 0)),
        ("Con GEH diario", summary.get("evaluated", 0)),
        ("GEH &lt; 5", f"{summary.get('pct_ok', 0.0):.0f} %"),
        ("GEH medio", "—" if mean is None else f"{mean:.1f}"),
        ("GEH máximo", "—" if max_geh is None else f"{max_geh:.1f}"),
        ("Peor link", _esc(summary.get("worst_link") or "—")),
        ("GEH horario máximo", "—" if max_hourly is None
         else f"{max_hourly:.1f}"),
        ("Sin volumen simulado", summary.get("unmatched", 0)),
    ]
    cells = "".join(
        f'<div class="card"><span class="card-label">{label}</span>'
        f'<span class="card-value">{value}</span></div>'
        for label, value in cards)
    return f'<div class="cards">{cells}</div>'


def _head_summary_line(summary: dict) -> str:
    """Frase corta del tipo de comparación (diario/horario) y la muestra."""
    kind = _SCALE_LABELS.get(summary.get("scale", "sin_dato"),
                             "sin comparación")
    factor = summary.get("scale_factor", 1.0)
    try:
        factor = float(factor)
    except (TypeError, ValueError):
        factor = 1.0
    if factor > 0 and factor != 1.0:
        scale = f"muestra del {100.0 / factor:g} % (×{factor:g})"
    else:
        scale = "muestra del 100 %"
    return f"Comparación: {kind}; {scale}."


def build_calibration_report(results, summary, *, counts_path="",
                             volume_path="", mode="",
                             generated=None) -> str:
    """HTML autocontenido del reporte de calibración.

    Args:
        results: lista de `CalibrationResult` (uno por link con conteo).
        summary: diccionario de `matsimkit.calibration.summary(results)`
            (la UI ya lo calcula para sus mensajes; aquí se reutiliza tal
            cual y no se recalcula).
        counts_path / volume_path: rutas de los insumos (solo informativas).
        mode: modo de la fuente de volúmenes (``vol_car`` y similares).
        generated: marca de tiempo; ``None`` usa el momento actual. Se acepta
            como argumento para que los tests sean deterministas.

    Returns:
        Texto HTML completo (UTF-8, sin recursos externos ni JS).
    """
    timestamp = generated or datetime.now().strftime("%Y-%m-%d %H:%M")
    evaluated = [item for item in results if item.geh is not None]
    classes = {"ok": 0, "revisar": 0, "malo": 0}
    for item in evaluated:
        classes[item.geh_class] = classes.get(item.geh_class, 0) + 1
    classes["sin_dato"] = len(results) - len(evaluated)
    worst = sorted(evaluated, key=lambda item: -item.geh)[:CHART_LINKS]
    pairs = [(item.observed, item.modelled) for item in evaluated]

    insumos = []
    if counts_path:
        insumos.append(f"conteos: <span class='mono'>{_esc(counts_path)}</span>")
    if volume_path:
        insumos.append(f"volúmenes: "
                       f"<span class='mono'>{_esc(volume_path)}</span>"
                       + (f" (modo {_esc(mode)})" if mode else ""))

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<title>Reporte de calibración — QGIS2MATSim</title>
<style>
:root {{ color-scheme: light; }}
* {{ box-sizing: border-box; }}
body {{ font: 15px/1.5 system-ui, sans-serif; margin: 0 auto; max-width: 780px;
       padding: 24px 20px 40px; color: #212121; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }}
h2 {{ font-size: 17px; margin: 32px 0 8px; border-bottom: 1px solid #e0e0e0;
      padding-bottom: 4px; }}
p.meta {{ color: #616161; margin: 0 0 2px; }}
p.empty {{ color: #757575; font-style: italic; }}
.mono {{ font-family: ui-monospace, Consolas, monospace; font-size: 13px; }}
.cards {{ display: flex; flex-wrap: wrap; gap: 10px; margin: 14px 0 0; }}
.card {{ border: 1px solid #e0e0e0; border-radius: 6px; padding: 8px 12px;
         min-width: 150px; }}
.card-label {{ display: block; color: #616161; font-size: 12px; }}
.card-value {{ display: block; font-size: 20px; font-weight: 600;
               overflow-wrap: anywhere; }}
.chart {{ display: block; margin-top: 6px; }}
.chart .label {{ font-size: 12px; fill: #424242; }}
.chart .value {{ font-size: 12px; fill: #212121; }}
.chart .tick {{ font-size: 12px; fill: #616161; text-anchor: middle; }}
.chart .axis {{ font-size: 12px; fill: #616161; }}
.metrics {{ color: #424242; margin: 8px 0 0; }}
table {{ border-collapse: collapse; width: 100%; margin-top: 8px;
         font-size: 14px; }}
th, td {{ text-align: left; padding: 5px 8px; border-bottom: 1px solid #eee; }}
thead th {{ border-bottom: 2px solid #ccc; font-size: 13px; color: #616161; }}
tbody tr:nth-child(even) {{ background: #fafafa; }}
.badge {{ color: #fff; border-radius: 10px; font-size: 11px; padding: 2px 8px;
          white-space: nowrap; }}
footer {{ color: #9e9e9e; font-size: 12px; margin-top: 40px;
          border-top: 1px solid #eee; padding-top: 8px; }}
</style>
</head>
<body>
<h1>Reporte de calibración</h1>
<p class="meta">Generado el {timestamp} · {_head_summary_line(summary)}</p>
{'<p class="meta">' + ' · '.join(insumos) + '</p>' if insumos else ''}
<h2>Resumen</h2>
{_cards(summary)}
<h2>Distribución por clase de GEH</h2>
{_svg_distribution(classes)}
<h2>Histograma de GEH diario</h2>
{_svg_histogram([item.geh for item in evaluated])}
<h2>Observado vs modelado (peores {len(worst)} links)</h2>
{_svg_compare(worst)}
<h2>Dispersión observado vs modelado</h2>
{_scatter_block(pairs)}
<h2>Peores horas</h2>
{_worst_hours_table(results)}
<h2>Todos los links</h2>
{_full_table(results)}
<footer>Generado por QGIS2MATSim (plugin GPL-2.0-or-later; núcleo
matsimkit MIT). GEH = √(2·(M−C)²/(M+C)); bien &lt; 5, revisar 5–10,
malo ≥ 10. R² = 1 − SSE/SST (SST respecto a la media observada);
%RMSE = 100·RMSE/media(observado), sobre los links con GEH diario.</footer>
</body>
</html>
"""

# ------------------------------------------------------------------ PDF


def _plain_label(label: str) -> str:
    """Etiqueta de clase en texto plano (desescapa ``&lt;`` del HTML)."""
    return html.unescape(label)


def _summary_pairs(summary: dict):
    """Pares ``(etiqueta, valor)`` del resumen, en texto plano.

    Espejo de `_cards` (HTML) para el PDF: mismos valores ya calculados por
    `summary`, sin recalcular nada.
    """
    mean = summary.get("mean_geh")
    max_geh = summary.get("max_geh")
    max_hourly = summary.get("max_hourly_geh")
    return [
        ("Links con conteo", str(summary.get("links", 0))),
        ("Con GEH diario", str(summary.get("evaluated", 0))),
        ("GEH < 5", f"{summary.get('pct_ok', 0.0):.0f} %"),
        ("GEH medio", "—" if mean is None else f"{mean:.1f}"),
        ("GEH máximo", "—" if max_geh is None else f"{max_geh:.1f}"),
        ("Peor link", str(summary.get("worst_link") or "—")),
        ("GEH horario máximo", "—" if max_hourly is None
         else f"{max_hourly:.1f}"),
        ("Sin volumen simulado", str(summary.get("unmatched", 0))),
    ]


def _coverage_text(item) -> str:
    """Cobertura «n/24 h (parcial)», igual que la tabla HTML."""
    return (f"{item.coverage}/24 h"
            + (" (parcial)" if item.coverage < 24 else ""))


def build_pdf_report_model(results, summary, *, counts_path="",
                           volume_path="", mode="", generated=None) -> dict:
    """Modelo plano (sin Qt) del reporte de calibración para PDF.

    Lleva exactamente los datos que `build_calibration_report` pinta en HTML
    (resumen agregado, reparto por clase, histograma, peores links/horas,
    métricas de ajuste y tabla completa), como filas de texto tabulado: la
    capa de layout (`report_pdf_actions`) los vuelca en un `QgsPrintLayout`
    sin recalcular nada. Las filas son tuplas de strings ya formateadas con
    los mismos helpers que el HTML (`_fmt_volume`, `_fmt_geh`).

    Args:
        results: lista de `CalibrationResult` (uno por link con conteo).
        summary: diccionario de `matsimkit.calibration.summary(results)`.
        counts_path / volume_path: rutas de los insumos (solo informativas).
        mode: modo de la fuente de volúmenes.
        generated: marca de tiempo; ``None`` usa el momento actual.

    Returns:
        ``dict`` con ``title``, ``subtitle``, ``insumos``, ``footer`` y las
        secciones tabuladas ``summary_rows``, ``class_rows``,
        ``histogram_rows``, ``metrics_rows``, ``worst_link_rows``,
        ``worst_hour_rows`` y ``link_rows`` (más sus encabezados).
    """
    timestamp = generated or datetime.now().strftime("%Y-%m-%d %H:%M")
    results = list(results)
    evaluated = [item for item in results if item.geh is not None]
    classes = {"ok": 0, "revisar": 0, "malo": 0}
    for item in evaluated:
        classes[item.geh_class] = classes.get(item.geh_class, 0) + 1
    classes["sin_dato"] = len(results) - len(evaluated)
    worst = sorted(evaluated, key=lambda item: -item.geh)[:CHART_LINKS]
    pairs = [(item.observed, item.modelled) for item in evaluated]
    metrics = calibration_metrics(pairs)

    histogram = []
    edges = [minimum for _label, minimum in GEH_BINS] + [float("inf")]
    for index, (label, _minimum) in enumerate(GEH_BINS):
        count = sum(1 for item in evaluated
                    if edges[index] <= item.geh < edges[index + 1])
        histogram.append((label, str(count)))

    insumos = []
    if counts_path:
        insumos.append(f"conteos: {counts_path}")
    if volume_path:
        insumos.append(f"volúmenes: {volume_path}"
                       + (f" (modo {mode})" if mode else ""))

    worst_hours = [
        (str(link_id), f"{hour:02d}:00–{hour + 1:02d}:00", _fmt_geh(value))
        for link_id, hour, value in sorted(
            _hourly_entries(results), key=lambda entry: -entry[2])
        [:CHART_LINKS]]

    return {
        "title": "Reporte de calibración",
        "subtitle": (f"Generado el {timestamp} · "
                     f"{_head_summary_line(summary)}"),
        "insumos": insumos,
        "footer": PDF_FACTOR_FOOTER,
        "summary_rows": _summary_pairs(summary),
        "class_rows": [(_plain_label(_CLASS_LABELS[key]), str(count))
                       for key, count in classes.items()],
        "histogram_rows": histogram,
        "metrics_rows": [
            ("R²", _fmt_metric(metrics["r2"], 3)),
            ("%RMSE", _fmt_metric(metrics["rmse_pct"], 1)),
            ("Pares comparables", str(metrics["count"])),
        ],
        "worst_link_header": PDF_WORST_LINK_HEADER,
        "worst_link_rows": [
            (str(item.link_id), _fmt_volume(item.observed),
             _fmt_volume(item.modelled), _fmt_geh(item.geh),
             _plain_label(_CLASS_LABELS[_class_of(item)]))
            for item in worst],
        "worst_hour_header": ("Link", "Hora", "GEH"),
        "worst_hour_rows": worst_hours,
        "hourly_empty_note": (None if worst_hours else
                              "El desglose horario está vacío: la fuente de "
                              "volúmenes es diaria o los conteos cubren "
                              "todo el día."),
        "link_header": PDF_LINK_HEADER,
        "link_rows": [
            (str(item.link_id), _fmt_volume(item.observed),
             _fmt_volume(item.modelled), _fmt_geh(item.geh),
             _plain_label(_CLASS_LABELS[_class_of(item)]),
             _fmt_geh(item.max_hourly_geh), _coverage_text(item))
            for item in sorted(results, key=_sort_key)],
    }
