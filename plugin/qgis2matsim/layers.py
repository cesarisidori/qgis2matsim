"""Fachada de compatibilidad de la API de capas de qgis2matsim.

La implementación vive en módulos temáticos: `session_layers` (GeoPackage de
sesión y edición de nodos/links), `results_layers` (resultados MATSim),
`symbology` (estilos de volumen y V/C) y `trips_layers` (líneas OD de
`output_trips`). Este módulo mantiene los nombres históricos para que los
imports existentes sigan funcionando sin cambios.
"""

from .results_layers import (_TEMP_FILES, _coerce_field_value,
                             _create_memory_layer_from_csv,
                             _decompress_to_temp, _infer_field_type,
                             _read_csv_with_detection, _register_temp,
                             _sample_values, _transfer_volumes_to_network,
                             _TYPE_SAMPLE_ROWS, _FLOAT_TEXT, _INT_TEXT,
                             cleanup_temp_files, load_simulation_outputs)
from .session_layers import (LAYER_TITLES, _SESSION_CONFIGURED,
                             _SESSION_SLOTS, _blank,
                             _cleanup_duplicate_links_layers, _dataset_path,
                             _JOURNAL_COMMIT, _layer_table,
                             _link_endpoint_defaults, _message_bar,
                             _meter_tolerance, _nearest_node_id, _normalized,
                             _patch_sibling_links_defaults, _prune_dead_slots,
                             _python_attrs, _pythonize, _SessionSlots,
                             _session_autofill, _session_commit_guard,
                             _sibling_session_layer, add_gpkg_layers,
                             configure_session_editing, pending_node_altas,
                             remove_gpkg_layers, set_journal_commit)
from .symbology import (_add_vc_ratio_and_los_fields, _apply_vc_ratio_symbology,
                        _apply_volume_symbology, _document_vc_fields)
from .trips_layers import (_create_trips_layer_from_rows,
                           _create_trips_layer_from_xml, _is_csv_trips,
                           _iter_trip_rows_from_xml, _new_trips_layer,
                           _set_trip_attributes, _to_float, _trip_coordinates,
                           _trip_distance, _trip_feature, _trip_field_defs,
                           _trip_geometry, _trip_row_from_xml, _TRIP_FIELDS)
