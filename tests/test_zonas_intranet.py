"""
Pruebas EN MEMORIA del puente de zonas (sin red y sin Postgres).

    python -m unittest tests.test_zonas_intranet

Lo que se prueba es lo que protege a `marts.map_zona`: que una respuesta vacía, recortada
o con otra forma NO acabe reemplazando la tabla. Vaciarla dejaría a todos los clientes sin
zona, sin ningún error.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cargar_zonas_intranet as M  # noqa: E402

ENV = {M.ENV_API: "https://intranet.example", M.ENV_TOKEN: "t" * 40}
ACTUALES = [("Antioquia (CO)", "ANTIOQUIA"), ("Caldas (CO)", "OCCIDENTE"),
            ("Quindío (CO)", "OCCIDENTE"), ("Risaralda (CO)", "OCCIDENTE")]


def respuesta(filas):
    return {"columnas": M.COLUMNAS, "total": len(filas), "version": "v1",
            "filas": [[d, M.CATEGORIA, z] for d, z in filas]}


class TestNormalizar(unittest.TestCase):
    def test_devuelve_pares_ordenados(self):
        filas = M.normalizar(respuesta([("Quindío (CO)", "CENTRO"), ("Antioquia (CO)", "ANTIOQUIA")]))
        self.assertEqual(filas, [("Antioquia (CO)", "ANTIOQUIA"), ("Quindío (CO)", "CENTRO")])

    def test_columnas_en_otro_orden_no_se_copian(self):
        datos = respuesta(ACTUALES)
        datos["columnas"] = ["zona", "categoria", "departamento"]
        with self.assertRaises(M.LecturaIncompleta):
            M.normalizar(datos)

    def test_total_que_no_cuadra_es_una_lectura_incompleta(self):
        datos = respuesta(ACTUALES)
        datos["total"] = 99
        with self.assertRaises(M.LecturaIncompleta):
            M.normalizar(datos)

    def test_otra_categoria_o_una_zona_vacia_se_rechazan(self):
        datos = respuesta(ACTUALES)
        datos["filas"][0][1] = "FARMACIA"
        with self.assertRaises(M.LecturaIncompleta):
            M.normalizar(datos)
        with self.assertRaises(M.LecturaIncompleta):
            M.normalizar(respuesta([("Antioquia (CO)", "")]))

    def test_el_mismo_departamento_con_otra_caja_se_rechaza(self):
        """La vista casa por upper(): dos grafías duplicarían a cada cliente."""
        with self.assertRaises(M.LecturaIncompleta):
            M.normalizar(respuesta([("Antioquia (CO)", "ANTIOQUIA"), ("ANTIOQUIA (CO)", "CENTRO")]))


class TestDecidir(unittest.TestCase):
    def test_cero_filas_NUNCA_vacia_la_tabla_ni_forzando(self):
        self.assertEqual(M.decidir([], ACTUALES)[0], "abortar")
        self.assertEqual(M.decidir([], ACTUALES, forzar=True)[0], "abortar")

    def test_sin_cambios_no_escribe(self):
        self.assertEqual(M.decidir(list(reversed(ACTUALES)), ACTUALES)[0], "nada")

    def test_mover_un_departamento_se_carga(self):
        nuevas = [("Quindío (CO)", "CENTRO") if d.startswith("Quind") else (d, z)
                  for d, z in ACTUALES]
        self.assertEqual(M.decidir(nuevas, ACTUALES)[0], "cargar")

    def test_perder_mas_de_la_mitad_aborta_salvo_forzando(self):
        nuevas = ACTUALES[:1]
        self.assertEqual(M.decidir(nuevas, ACTUALES)[0], "abortar")
        self.assertEqual(M.decidir(nuevas, ACTUALES, forzar=True)[0], "cargar")

    def test_CONTROL_quitar_uno_de_cuatro_es_una_edicion_normal(self):
        self.assertEqual(M.decidir(ACTUALES[:3], ACTUALES)[0], "cargar")

    def test_la_primera_carga_sobre_una_tabla_vacia_entra(self):
        self.assertEqual(M.decidir(ACTUALES, [])[0], "cargar")


class TestDiferencias(unittest.TestCase):
    def test_dice_que_cambia_que_entra_y_que_sale(self):
        nuevas = [("Antioquia (CO)", "ANTIOQUIA"), ("Quindío (CO)", "CENTRO"),
                  ("Nariño (CO)", "OCCIDENTE")]
        self.assertEqual(M.diferencias(nuevas, ACTUALES), [
            "Caldas (CO): OCCIDENTE -> (sin zona)",
            "Nariño (CO): (nuevo) -> OCCIDENTE",
            "Quindío (CO): OCCIDENTE -> CENTRO",
            "Risaralda (CO): OCCIDENTE -> (sin zona)",
        ])


class TestLeerIntranet(unittest.TestCase):
    def test_sin_las_variables_no_hace_nada(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(M.leer_intranet())
            self.assertFalse(M.puente_configurado())

    def test_por_http_no_se_manda_el_token(self):
        with mock.patch.dict(os.environ, {**ENV, M.ENV_API: "http://intranet.example"}):
            with self.assertRaises(M.LecturaIncompleta):
                M.leer_intranet()

    def _con(self, status, json=None, lanza=None):
        r = mock.Mock(status_code=status)
        r.json.side_effect = lanza
        r.json.return_value = json
        return mock.patch("requests.get", return_value=r)

    def test_token_rechazado_y_html_son_lecturas_incompletas(self):
        with mock.patch.dict(os.environ, ENV):
            with self._con(403), self.assertRaises(M.LecturaIncompleta):
                M.leer_intranet()
            with self._con(200, lanza=ValueError("html")), self.assertRaises(M.LecturaIncompleta):
                M.leer_intranet()

    def test_una_respuesta_buena_llega_normalizada(self):
        with mock.patch.dict(os.environ, ENV), self._con(200, json=respuesta(ACTUALES)):
            self.assertEqual(M.leer_intranet(), sorted(ACTUALES))

    def test_cargar_con_una_lectura_incompleta_no_abre_la_base(self):
        with mock.patch.dict(os.environ, ENV), self._con(500), \
             mock.patch.dict(sys.modules, {"classes.db_loader": None}):
            self.assertFalse(M.cargar())


if __name__ == "__main__":
    unittest.main()
