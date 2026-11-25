"""
Pruebas EN MEMORIA del puente de cuentas clave (sin red y sin Postgres).

    python -m unittest tests.test_cclave_intranet

Lo que se prueba es lo que protege a `marts`: que una lectura incoherente de la intranet
(token rechazado, respuesta que no es JSON, una carga aplicada a mitad de lectura) NO
acabe en una recarga, y que lo leído llegue con la forma de las tablas de siempre.
"""
import os
import sys
import unittest
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cargar_cclave_intranet as M  # noqa: E402

COLS_V = ["cliente", "fecha", "codigo", "nombre_tienda", "ciudad", "canal_venta",
          "unidades", "carga_id", "archivo", "cargado_en"]
COLS_I = ["cliente", "codigo", "cod_cliente", "nombre_tienda", "inventario", "maximo",
          "carga_id", "archivo", "cargado_en"]
ENV = {M.ENV_API: "https://intranet.example", M.ENV_TOKEN: "t" * 40}


def venta(tienda, unidades="5.00", carga=7):
    return ["FARMATODO COLOMBIA SA", "2026-01-01", "PCN01", tienda, "Bogotá", "TIENDA",
            unidades, carga, "enero.xlsx", "2026-11-25T10:00:00+00:00"]


class IntranetFalsa:
    """Sustituye a `_pedir`: sirve lotes de dos filas y deja cambiar la versión a mitad."""

    def __init__(self, ventas, inventario=(), version="v1", cambia_en=None):
        self.tablas = {
            "retailers": (["cliente", "tercero_id", "pais"],
                          [["FARMATODO COLOMBIA SA", 268476, "CO"]]),
            "ventas": (COLS_V, list(ventas)),
            "inventario": (COLS_I, list(inventario)),
        }
        self.version, self.cambia_en, self.llamadas = version, cambia_en, []

    def __call__(self, sesion, base, que, desde_id):
        self.llamadas.append((que, desde_id))
        columnas, filas = self.tablas[que]
        trozo = filas[desde_id:desde_id + 2]
        hay_mas = desde_id + 2 < len(filas)
        version = self.version
        if self.cambia_en is not None and len(self.llamadas) > self.cambia_en:
            version = "v2"
        return {"que": que, "columnas": columnas, "filas": trozo, "version": version,
                "siguiente": desde_id + 2 if hay_mas else None}


class TestLeerIntranet(unittest.TestCase):

    def leer(self, falsa, env=ENV):
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(M, "_pedir", falsa):
            return M.leer_intranet()

    def test_sin_las_variables_el_puente_esta_apagado_y_no_es_un_error(self):
        for env in ({M.ENV_API: "", M.ENV_TOKEN: "x" * 40},
                    {M.ENV_API: "https://i.example", M.ENV_TOKEN: ""}):
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertIsNone(M.leer_intranet())

    def test_por_http_no_se_manda_el_token(self):
        falsa = IntranetFalsa([venta("A")])
        with self.assertRaises(M.LecturaIncompleta):
            self.leer(falsa, {M.ENV_API: "http://intranet.example", M.ENV_TOKEN: "t" * 40})
        self.assertEqual(falsa.llamadas, [])            # ni una petición salió

    def test_junta_todos_los_lotes_en_orden(self):
        falsa = IntranetFalsa([venta(f"T{n}") for n in range(5)])
        datos = self.leer(falsa)
        self.assertEqual(list(datos["ventas"]["nombre_tienda"]), [f"T{n}" for n in range(5)])
        self.assertEqual([c for c in falsa.llamadas if c[0] == "ventas"],
                         [("ventas", 0), ("ventas", 2), ("ventas", 4)])

    def test_las_cantidades_llegan_como_decimal_exacto(self):
        inv = [["FARMATODO COLOMBIA SA", "PCN01", "VPN1", "A", "3.00", None, 8, "i.xlsx", "x"]]
        datos = self.leer(IntranetFalsa([venta("A", "1234567.89")], inv))
        self.assertEqual(datos["ventas"]["unidades"][0], Decimal("1234567.89"))
        self.assertEqual(datos["inventario"]["inventario"][0], Decimal("3.00"))
        self.assertIsNone(datos["inventario"]["maximo"][0])

    def test_si_la_version_cambia_a_mitad_de_lectura_no_hay_copia(self):
        # Alguien aplicó una carga entre el primer lote y el último: dos fotos mezcladas.
        falsa = IntranetFalsa([venta(f"T{n}") for n in range(5)], cambia_en=2)
        with self.assertRaises(M.LecturaIncompleta) as cm:
            self.leer(falsa)
        self.assertIn("mientras se leía", str(cm.exception))

    def test_una_paginacion_que_no_avanza_se_corta(self):
        def atascada(sesion, base, que, desde_id):
            return {"que": que, "columnas": COLS_V, "filas": [], "version": "v1",
                    "siguiente": 1}
        with mock.patch.object(M, "MAX_LOTES", 5), self.assertRaises(M.LecturaIncompleta):
            self.leer(atascada)


class RespuestaFalsa:
    def __init__(self, status, cuerpo=None):
        self.status_code, self._cuerpo = status, cuerpo

    def json(self):
        if self._cuerpo is None:
            raise ValueError("no es JSON")
        return self._cuerpo


class TestPedir(unittest.TestCase):

    def pedir(self, respuesta):
        sesion = mock.Mock()
        sesion.get.return_value = respuesta
        return M._pedir(sesion, "https://i.example", "ventas", 0)

    def test_un_token_rechazado_dice_que_variable_revisar(self):
        for status in (401, 403):
            with self.assertRaises(M.LecturaIncompleta) as cm:
                self.pedir(RespuestaFalsa(status))
            self.assertIn(M.ENV_TOKEN, str(cm.exception))

    def test_un_200_con_html_no_es_un_lote_vacio(self):
        # La ruta no existe en ese despliegue y responde el SPA: leerlo como «cero filas»
        # dispararía la guarda de «la intranet está vacía», que apunta al sitio equivocado.
        with self.assertRaises(M.LecturaIncompleta) as cm:
            self.pedir(RespuestaFalsa(200, None))
        self.assertIn("no es JSON", str(cm.exception))

    def test_un_500_tampoco(self):
        with self.assertRaises(M.LecturaIncompleta):
            self.pedir(RespuestaFalsa(500))


class TestCargarNoTocaMarts(unittest.TestCase):

    def test_con_una_lectura_incompleta_no_se_llega_ni_a_abrir_la_base(self):
        with mock.patch.object(M, "leer_intranet", side_effect=M.LecturaIncompleta("x")), \
                mock.patch.object(M, "DBLoader") as loader:
            self.assertFalse(M.cargar())
        loader.assert_not_called()

    def test_con_el_puente_apagado_tampoco_y_termina_bien(self):
        with mock.patch.object(M, "leer_intranet", return_value=None), \
                mock.patch.object(M, "DBLoader") as loader:
            self.assertTrue(M.cargar())
        loader.assert_not_called()

    def test_con_cero_ventas_no_se_toca_marts(self):
        import pandas as pd
        vacio = {"retailers": pd.DataFrame(columns=["cliente", "tercero_id", "pais"]),
                 "ventas": pd.DataFrame(columns=COLS_V),
                 "inventario": pd.DataFrame(columns=COLS_I)}
        with mock.patch.object(M, "leer_intranet", return_value=vacio), \
                mock.patch.object(M, "DBLoader") as loader:
            self.assertFalse(M.cargar())
        loader.assert_not_called()


class TestForma(unittest.TestCase):

    def test_lo_leido_sale_con_las_columnas_de_las_tablas_de_siempre(self):
        with mock.patch.dict(os.environ, ENV, clear=False), \
                mock.patch.object(M, "_pedir", IntranetFalsa([venta(" Calle  74 ")])):
            datos = M.leer_intranet()
        v = M.construir_ventas(datos["ventas"])
        self.assertEqual(list(v.columns), M.COLS_VENTAS + M.COLS_ORIGEN)
        fila = v.iloc[0]
        self.assertEqual((fila["PRODUCTO"], fila["NOMBRE_TIENDA"], fila["UNIDADES"],
                          fila["FECHA"], fila["CARGA_ID"]),
                         ("[PCN01]", "CALLE 74", "5", "2026-01-01", "7"))


if __name__ == "__main__":
    unittest.main()
