"""
Pruebas EN MEMORIA del inventario por lote (sin Odoo, sin Postgres).

    python -m unittest tests.test_inventario_lotes

Lo que fijan:
  * la fecha de vencimiento se pide SOLO si Odoo tiene el campo (medido el 2026-12-03: no lo
    tiene, `product_expiry` está sin instalar) y nunca se deduce del nombre del lote;
  * la fecha de ingreso es el DÍA DE BOGOTÁ y, entre varios quants de la misma clave, la más
    antigua;
  * un fallo cargando los lotes NO se lleva la foto de existencias, que es irreversible.
"""
import math
import os
import sys
import unittest
from datetime import date, datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import etl_dw_marts as E  # noqa: E402

AHORA = datetime(2026, 12, 3, 10, 0, 0)


class OdooFalso:
    def __init__(self, quants, lotes, con_vencimiento=False):
        self.quants, self.lotes, self.con_vencimiento = quants, lotes, con_vencimiento
        self.campos_pedidos = None

    def _exec(self, modelo, metodo, args, kwargs=None):
        assert (modelo, metodo) == ("stock.lot", "fields_get")
        return {"expiration_date": {"type": "datetime"}} if self.con_vencimiento else {}

    def search_read(self, modelo, domain, fields, **kw):
        if modelo == "stock.warehouse":
            return [{"id": 1, "name": "Oficina", "code": "OFC", "company_id": [8, "PCN"],
                     "active": True}]
        if modelo == "stock.location":
            return [{"id": 10, "complete_name": "OFC/Existencias", "usage": "internal",
                     "warehouse_id": [1, "Oficina"], "company_id": [8, "PCN"]}]
        if modelo == "stock.quant":
            return self.quants
        return []   # stock.move.line

    def read(self, modelo, ids, fields, **kw):
        assert modelo == "stock.lot"
        self.campos_pedidos = list(fields)
        if "expiration_date" in fields and not self.con_vencimiento:
            raise AssertionError("se pidió un campo que Odoo no tiene: la lectura entera fallaría")
        return [l for l in self.lotes if l["id"] in ids]


def _quant(lote, qty, in_date, pid=7, uid=10):
    return {"id": 1, "product_id": [pid, "P"], "location_id": [uid, "U"],
            "lot_id": [lote, "L"] if lote else None, "quantity": qty,
            "reserved_quantity": 0, "company_id": [8, "PCN"], "in_date": in_date}


def _lote(i, nombre, venc=None):
    l = {"id": i, "name": nombre, "product_id": [7, "P"], "company_id": [8, "PCN"],
         "create_date": "2026-07-08 15:00:00"}
    if venc:
        l["expiration_date"] = venc
    return l


def _correr(od, upsert=None):
    cargas = {}

    def falso(loader, df, tabla, pk, **kw):
        cargas[tabla] = df.copy()
        return len(df)

    with mock.patch.object(E, "upsert", side_effect=upsert or falso), \
            mock.patch.object(E, "reloj_bogota", return_value=AHORA):
        E.cargar_inventario(od, loader=None)
    return cargas


class TestDiaDeBogota(unittest.TestCase):
    def test_la_madrugada_utc_es_el_dia_anterior_en_bogota(self):
        self.assertEqual(E._dia_bogota("2026-11-24 01:30:00"), date(2026, 11, 23))

    def test_el_mediodia_no_cambia_de_dia(self):
        self.assertEqual(E._dia_bogota("2026-11-24 15:00:00"), date(2026, 11, 24))

    def test_sin_dato_es_none(self):
        self.assertIsNone(E._dia_bogota(None))
        self.assertIsNone(E._dia_bogota("no es una fecha"))


class TestLaFechaDeIngreso(unittest.TestCase):
    def test_entre_varios_quants_de_la_misma_clave_gana_la_mas_antigua(self):
        od = OdooFalso([_quant(5, 10, "2026-11-20 15:00:00"),
                        _quant(5, 4, "2026-09-02 15:00:00")], [_lote(5, "512-26")])
        fila = _correr(od)["fact_inventario_dia"].iloc[0]
        self.assertEqual(fila["fecha_ingreso"], date(2026, 9, 2))
        self.assertEqual(fila["cantidad"], 14)

    def test_sin_in_date_queda_none_y_no_nat(self):
        od = OdooFalso([_quant(None, 10, None)], [])
        df = _correr(od)["fact_inventario_dia"]
        self.assertIsNone(df["fecha_ingreso"].iloc[0])
        self.assertEqual(df["lote_id"].iloc[0], E.SIN_DATO)


class TestElVencimientoSoloSiOdooLoTiene(unittest.TestCase):
    def test_sin_el_campo_no_se_pide_y_la_columna_queda_vacia(self):
        od = OdooFalso([_quant(5, 10, "2026-11-20 15:00:00")], [_lote(5, "26071228")])
        df = _correr(od)["dim_lote"]
        self.assertNotIn("expiration_date", od.campos_pedidos)
        v = df["fecha_vencimiento"].iloc[0]
        # ⚠ Ni se deduce del nombre («2607…» parece julio de 2026) ni llega como NaT.
        self.assertTrue(v is None or (isinstance(v, float) and math.isnan(v)))
        self.assertEqual(df["nombre"].iloc[0], "26071228")

    def test_con_el_campo_se_lee_como_dia_de_bogota(self):
        od = OdooFalso([_quant(5, 10, "2026-11-20 15:00:00")],
                       [_lote(5, "512-26", venc="2028-06-30 02:00:00")], con_vencimiento=True)
        df = _correr(od)["dim_lote"]
        self.assertIn("expiration_date", od.campos_pedidos)
        self.assertEqual(df["fecha_vencimiento"].iloc[0], date(2028, 6, 29))

    def test_el_centinela_de_sin_lote_no_se_pide_a_odoo(self):
        od = OdooFalso([_quant(None, 10, "2026-11-20 15:00:00")], [])
        self.assertNotIn("dim_lote", _correr(od))
        self.assertIsNone(od.campos_pedidos)


class TestUnFalloDeLotesNoSeLlevaLaFoto(unittest.TestCase):
    def test_la_foto_se_carga_antes_y_el_error_de_lotes_no_sube(self):
        od = OdooFalso([_quant(5, 10, "2026-11-20 15:00:00")], [_lote(5, "512-26")])
        orden = []

        def upsert(loader, df, tabla, pk, **kw):
            orden.append(tabla)
            if tabla == "dim_lote":
                raise RuntimeError("la tabla dim_lote no existe todavia")
            return len(df)

        _correr(od, upsert=upsert)   # no lanza
        self.assertLess(orden.index("fact_inventario_dia"), orden.index("dim_lote"))


if __name__ == "__main__":
    unittest.main()
