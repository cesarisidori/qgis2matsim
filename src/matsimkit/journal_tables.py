"""Reescritura de las tablas espaciales del journal de matsimkit.

`sync_links_table`/`sync_nodes_table` dejan ``mk_links``/``mk_nodes``
EXACTAMENTE igual al árbol en vivo tras undo/redo o un corte (que mutan el
árbol sin pasar por la base). `JournalTablesMixin` se compone en
`JournalMixin` (matsimkit.journal); el contrato del huésped está documentado
allí. Sin qgis/PyQt.
"""

from __future__ import annotations

from . import storage
from .io.readers import _coord, network_rows, facilities_rows
from .model import TypedDoc, parse_epsg


class JournalTablesMixin:
    """Reescritura de ``mk_links``/``mk_nodes``/``mk_facilities`` desde el árbol."""

    def sync_facilities_table(self) -> int:
        """Reescribe ``mk_facilities`` (y ``mk_facility_links``) desde el doc.

        Espejo de `sync_links_table` para facilities: undo/redo y bajas/altas
        de facilities mutan el árbol sin pasar por el buffer de QGIS, así que
        la tabla solo llega al estado vivo reescribiéndola entera (DELETE +
        un insert, misma decisión de Hito 2.2). ``mk_facility_links`` se
        reconstruye de las facilities vivas: una baja desaparece también de
        ahí; un alta sin ``linkId`` no deja fila. Geometría POINT con el CRS
        confirmado de la sesión. No hace commit (el caller decide). Devuelve
        el número de facilities reescritas.
        """
        fac = self.docs.get("facilities")
        if self.conn is None or not (isinstance(fac, TypedDoc)
                                     and fac.format == "facilities"):
            return 0
        srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
        self.conn.execute("DELETE FROM mk_facilities")
        self.conn.execute("DELETE FROM mk_facility_links")
        links: dict[str, str] = {}
        for kind, row in facilities_rows(fac):
            if kind == "facility_link":
                links[row["facility_id"]] = row["link_id"]
        rows: list[dict] = []
        geoms: list[bytes | None] = []
        for kind, row in facilities_rows(fac):
            if kind != "facility":
                continue
            facility_row = {key: row[key] for key in
                            ("id", "x", "y", "attrs_json")}
            facility_row["link_id"] = links.get(row["id"], "")
            rows.append(facility_row)
            geoms.append(storage.point_blob(row["x"], row["y"], srs_id)
                         if srs_id else None)
            link_id = links.get(row["id"])
            if link_id:
                self.conn.execute(
                    "INSERT OR IGNORE INTO mk_facility_links"
                    "(facility_id, link_id) VALUES (?,?)",
                    (row["id"], link_id))
        return storage.insert_features(self.conn, "mk_facilities", rows, geoms)

    def sync_links_table(self) -> int:
        """Reescribe ``mk_links`` del GPKG de sesión desde la red cargada.

        El registro de ediciones sincroniza vía `commitChanges` de QGIS; undo/
        redo no pasan por el buffer, así que la tabla se reescribe aquí (mismo
        camino que `_fill_gpkg`: filas de `network_rows` + geometría de
        nodos). Devuelve el número de links reescritos.

        DECISIÓN (Hito 2.2): reescritura completa con UN `executemany`, no
        actualización incremental por ids. `sync_*_table` es la red de
        seguridad de undo/redo y del corte: ahí no se conoce la lista de
        entidades afectadas y una fila puede cambiar de geometría, aparecer o
        desaparecer. Propagar ids desde cada mutación duplicaría estado y
        abriría la puerta a tablas desincronizadas; el DELETE + `executemany`
        deja la tabla EXACTAMENTE igual al árbol (misma invariante que
        `_fill_gpkg`) y para 10k links queda muy por debajo de 0.5 s.
        """
        net = self.docs.get("network")
        if self.conn is None or not (isinstance(net, TypedDoc)
                                     and net.format == "network"):
            return 0
        srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
        self.conn.execute("DELETE FROM mk_links")
        rows: list[dict] = []
        geoms: list[bytes | None] = []
        for kind, row in network_rows(net):
            if kind != "link":
                continue
            coords = None
            if srs_id:
                a = net.nodes.get(row["from_id"])
                b = net.nodes.get(row["to_id"])
                if a and b:
                    # Misma convención que el import (`readers._coord`): una
                    # coordenada basura da NaN y la fila se escribe igual, en
                    # vez de reventar el sync y dejar el journal a medias.
                    coords = [(_coord(a.node.get("x")), _coord(a.node.get("y"))),
                              (_coord(b.node.get("x")), _coord(b.node.get("y")))]
            rows.append(row)
            geoms.append(storage.line_blob(coords, srs_id) if coords else None)
        return storage.insert_features(self.conn, "mk_links", rows, geoms)

    def sync_nodes_table(self) -> int:
        """Reescribe ``mk_nodes`` del GPKG de sesión desde la red cargada.

        Espejo de `sync_links_table` para el otro lado del corte: undo/redo y
        `split_link` mutan el árbol sin pasar por el buffer de QGIS, así que la
        fila del nodo nuevo (o la que desaparece al deshacer) solo llega al
        GPKG reescribiendo la tabla. La geometría es el point del nodo, con el
        MISMO srs_id que usan los links (`meta.crs` confirmado; sin CRS no hay
        capa espacial). No hace commit: el caller decide, igual que en
        `sync_links_table`. Devuelve el número de nodos reescritos.
        """
        net = self.docs.get("network")
        if self.conn is None or not (isinstance(net, TypedDoc)
                                     and net.format == "network"):
            return 0
        srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
        self.conn.execute("DELETE FROM mk_nodes")
        rows: list[dict] = []
        geoms: list[bytes | None] = []
        for kind, row in network_rows(net):
            if kind != "node":
                continue
            rows.append({key: row[key] for key in
                         ("id", "x", "y", "attrs_json")})
            geoms.append(storage.point_blob(row["x"], row["y"], srs_id)
                         if srs_id else None)
        return storage.insert_features(self.conn, "mk_nodes", rows, geoms)
