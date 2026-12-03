"""
Pruebas EN MEMORIA de GA4 y Search Console (sin red, sin Postgres, sin google-auth).

    python -m unittest tests.test_google_web

Nacen del 2026-12-03, al escribir los dos conectores que llevaban meses de esqueleto.
Lo que se fija aqui:
  - un dia que la fuente no devuelve queda SIN fila (NULL), nunca en cero;
  - el identificador sale del catalogo y, si esta vacio, de la variable de entorno
    que ya estaba puesta en Railway y nadie leia;
  - un pais que falla no tumba a los demas, pero si fallan todos se levanta;
  - una credencial que es una RUTA y no el JSON se dice con esas palabras;
  - al conectar una fuente nueva la historia se recarga sola.
"""
import os
import sys
import unittest
from datetime import date
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cargar_marketing as M  # noqa: E402

D1, D2 = date(2026, 11, 1), date(2026, 11, 3)


class Resp:
    def __init__(self, status, payload, text=""):
        self.status_code, self._payload, self.text = status, payload, text

    def json(self):
        if self._payload is None:
            raise ValueError("no es JSON")
        return self._payload


class SesionFalsa:
    def __init__(self, por_url):
        self.por_url, self.posts = por_url, []

    def post(self, url, json=None, timeout=None):
        self.posts.append({"url": url, "json": json})
        for trozo, resp in self.por_url.items():
            if trozo in url:
                return resp
        return Resp(404, None, "no encontrado")


def paises(**ids):
    """`paises(CO={"ga4_property_id": "111"}, EC={})`."""
    return pd.DataFrame([{"pais": p, "ga4_property_id": v.get("ga4_property_id"),
                          "gsc_site_url": v.get("gsc_site_url")}
                         for p, v in ids.items()])


def entorno(**variables):
    limpio = {k: v for k, v in os.environ.items()
              if not k.startswith(("GA4_", "GSC_", "SHOPIFY_"))}
    limpio.update(variables)
    return mock.patch.dict(os.environ, limpio, clear=True)


def ga4(*dias):
    return Resp(200, {"rows": [{"dimensionValues": [{"value": d}],
                                "metricValues": [{"value": str(s)}, {"value": str(u)}]}
                               for d, s, u in dias]})


class TestGA4(unittest.TestCase):

    def _cargar(self, sesion, df, **variables):
        variables.setdefault("GA4_CREDENTIALS_JSON", "{}")
        with entorno(**variables), \
                mock.patch.object(M, "_google_sesion", return_value=sesion):
            return M.web_ga4(df, D1, D2)

    def test_traduce_las_filas_y_pide_lo_que_toca(self):
        s = SesionFalsa({"properties/111": ga4(("20261101", 500, 400),
                                               ("20261103", 30, 25))})
        df = self._cargar(s, paises(CO={"ga4_property_id": "111"}))
        self.assertEqual(df["fecha"].tolist(), [date(2026, 11, 1), date(2026, 11, 3)])
        self.assertEqual(df["sesiones"].tolist(), [500, 30])
        self.assertEqual(df["usuarios"].tolist(), [400, 25])
        cuerpo = s.posts[0]["json"]
        self.assertEqual(cuerpo["dateRanges"],
                         [{"startDate": "2026-11-01", "endDate": "2026-11-03"}])
        self.assertEqual([m["name"] for m in cuerpo["metrics"]], ["sessions", "totalUsers"])

    def test_el_dia_que_GA4_no_devuelve_no_se_rellena_con_cero(self):
        # El 2 de noviembre no viene: queda sin fila, o sea NULL en la tabla.
        s = SesionFalsa({"properties/111": ga4(("20261101", 500, 400),
                                               ("20261103", 30, 25))})
        df = self._cargar(s, paises(CO={"ga4_property_id": "111"}))
        self.assertNotIn(date(2026, 11, 2), df["fecha"].tolist())

    def test_sin_id_en_el_catalogo_usa_la_variable_de_entorno(self):
        s = SesionFalsa({"properties/999": ga4(("20261101", 7, 5))})
        df = self._cargar(s, paises(PE={}), GA4_PROPERTY_ID_PE="999")
        self.assertEqual(df["pais"].tolist(), ["PE"])

    def test_el_catalogo_manda_sobre_la_variable(self):
        s = SesionFalsa({"properties/111": ga4(("20261101", 7, 5))})
        self._cargar(s, paises(CO={"ga4_property_id": "111"}), GA4_PROPERTY_ID_CO="999")
        self.assertIn("properties/111", s.posts[0]["url"])

    def test_un_pais_que_falla_no_tumba_a_los_demas(self):
        s = SesionFalsa({"properties/111": ga4(("20261101", 7, 5)),
                         "properties/222": Resp(403, None, "PERMISSION_DENIED")})
        df = self._cargar(s, paises(CO={"ga4_property_id": "111"},
                                    EC={"ga4_property_id": "222"}))
        self.assertEqual(df["pais"].tolist(), ["CO"])

    def test_la_misma_propiedad_en_dos_paises_aborta_en_vez_de_contar_doble(self):
        # Estado real del 2026-12-03: cuatro variables en Railway y UNA propiedad.
        s = SesionFalsa({"properties/111": ga4(("20261101", 7, 5))})
        with self.assertRaises(M.ErrorGoogle) as ctx:
            self._cargar(s, paises(CO={"ga4_property_id": "111"}, EC={}),
                         GA4_PROPERTY_ID_EC="111")
        self.assertIn("CO, EC", str(ctx.exception))
        self.assertEqual(s.posts, [])     # no llega a pedir nada

    def test_si_fallan_todos_levanta_y_dice_el_motivo(self):
        s = SesionFalsa({"properties/111": Resp(403, None, "PERMISSION_DENIED")})
        with self.assertRaises(M.ErrorGoogle) as ctx:
            self._cargar(s, paises(CO={"ga4_property_id": "111"}))
        self.assertIn("PERMISSION_DENIED", str(ctx.exception))

    def test_sin_credencial_o_sin_ids_avisa_y_no_llama_a_nadie(self):
        s = SesionFalsa({})
        with entorno(), mock.patch.object(M, "_google_sesion", return_value=s) as g:
            self.assertTrue(M.web_ga4(paises(CO={"ga4_property_id": "111"}), D1, D2).empty)
        g.assert_not_called()
        self.assertTrue(self._cargar(s, paises(CO={})).empty)
        self.assertEqual(s.posts, [])

    def test_una_ruta_en_vez_del_json_se_dice_con_esas_palabras(self):
        with entorno(GA4_CREDENTIALS_JSON="./secrets/ga4-service-account.json"):
            with self.assertRaises(M.ErrorGoogle) as ctx:
                M._google_sesion(M.GOOGLE_SCOPE_GA4)
        self.assertIn("ruta", str(ctx.exception))


class TestSearchConsole(unittest.TestCase):

    def test_traduce_las_filas_y_codifica_el_sitio(self):
        s = SesionFalsa({"searchAnalytics/query": Resp(200, {"rows": [
            {"keys": ["2026-11-01"], "clicks": 12, "impressions": 340, "position": 7.25}]})})
        with entorno(GSC_CREDENTIALS_JSON="{}"), \
                mock.patch.object(M, "_google_sesion", return_value=s):
            df = M.web_search_console(
                paises(CO={"gsc_site_url": "https://lapocion.com/"}), D1, D2)
        self.assertEqual((df["impresiones"][0], df["clics"][0], df["posicion_media"][0]),
                         (340, 12, 7.25))
        self.assertIn("sites/https%3A%2F%2Flapocion.com%2F/searchAnalytics", s.posts[0]["url"])
        self.assertEqual(s.posts[0]["json"]["dimensions"], ["date"])

    def test_los_dias_que_aun_no_entrega_quedan_sin_fila(self):
        s = SesionFalsa({"searchAnalytics/query": Resp(200, {})})
        with entorno(GA4_CREDENTIALS_JSON="{}"), \
                mock.patch.object(M, "_google_sesion", return_value=s):
            df = M.web_search_console(paises(CO={"gsc_site_url": "sc-domain:x.com"}), D1, D2)
        self.assertTrue(df.empty)


class TestNoSeBorraConNullLoQueYaHabia(unittest.TestCase):
    """Las tres fuentes comparten fila: un hueco de GA4 no puede borrar su dato viejo."""

    def test_las_columnas_de_google_van_con_coalesce_y_la_venta_no(self):
        df = pd.DataFrame([{"fecha": D1, "pais": "CO", "venta_neta": 1.0, "sesiones": None}])
        with mock.patch.object(M, "upsert", return_value=1) as up:
            M._escribir(object(), df, "bi_marketing_web_dia", ["fecha", "pais"], [], False,
                        coalesce=M.COLUMNAS_QUE_NO_SE_BORRAN)
        self.assertEqual(up.call_args.kwargs["coalesce"], ["sesiones"])
        self.assertNotIn("venta_neta", M.COLUMNAS_QUE_NO_SE_BORRAN)
        self.assertNotIn("pedidos", M.COLUMNAS_QUE_NO_SE_BORRAN)

    def test_cargar_lo_pide_para_la_tabla_web(self):
        import inspect
        self.assertIn("coalesce=COLUMNAS_QUE_NO_SE_BORRAN", inspect.getsource(M.cargar))


class TestLaHistoriaSeRecargaAlConectarUnaFuente(unittest.TestCase):

    PAISES = ["CO", "EC", "RD"]

    def test_con_otra_fuente_la_marca_es_otra(self):
        base = M._modelo_historia(["shopify"], self.PAISES)
        con_ga4 = M._modelo_historia(["shopify", "ga4"], self.PAISES)
        self.assertNotEqual(con_ga4, base)
        self.assertNotEqual(con_ga4, M._modelo_historia(["shopify", "ga4", "gsc"], self.PAISES))
        # El orden en que se detectan no cambia la clave.
        self.assertEqual(con_ga4, M._modelo_historia(["ga4", "shopify"], self.PAISES))

    def test_con_un_pais_nuevo_la_marca_es_otra(self):
        # Sin esto, Peru se habria quedado con los 7 dias de la ventana y la marca
        # diciendo «historia completa».
        self.assertNotEqual(M._modelo_historia(["shopify"], self.PAISES),
                            M._modelo_historia(["shopify"], self.PAISES + ["PE"]))
        self.assertEqual(M._modelo_historia(["shopify"], ["RD", "CO", "EC"]),
                         M._modelo_historia(["shopify"], self.PAISES))

    def test_las_fuentes_salen_de_lo_que_hay_configurado(self):
        df = paises(CO={"ga4_property_id": "111"})
        with entorno(GA4_CREDENTIALS_JSON='{"client_email": "x@y.iam"}'), \
                mock.patch.object(M, "_shopify_credenciales", return_value=(["x"], [])):
            self.assertEqual(M._fuentes_web(df), ["shopify", "ga4"])

    def test_una_credencial_que_es_una_ruta_NO_cuenta_como_fuente(self):
        # Es el estado real de Railway el 2026-12-03. Darla por buena recargaria toda
        # la historia sin GA4 y gastaria la unica recarga automatica.
        df = paises(CO={"ga4_property_id": "111"})
        with entorno(GA4_CREDENTIALS_JSON="./secrets/ga4-service-account.json"), \
                mock.patch.object(M, "_shopify_credenciales", return_value=(["x"], [])):
            self.assertEqual(M._fuentes_web(df), ["shopify"])
        with entorno(), \
                mock.patch.object(M, "_shopify_credenciales", return_value=(["x"], [])):
            self.assertEqual(M._fuentes_web(df), ["shopify"])


if __name__ == "__main__":
    unittest.main()
