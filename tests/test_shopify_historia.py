"""
Pruebas EN MEMORIA de la moneda, los dias en cero y la carga historica de Shopify.

    python -m unittest tests.test_shopify_historia

Nacen del 2026-12-02, el dia que Shopify cargo por primera vez contra la API real:
  - la tienda de Rep. Dominicana vende en DOP y se publico como USD (ROAS 90): la
    moneda de la tienda tiene que viajar con la fila, y mezclar monedas aborta;
  - un dia sin pedidos no dejaba fila, asi que «dia con dato» no era «dia cargado»
    y el ritmo de una tienda pequena se dividia entre 3 dias en vez de entre 7;
  - la carga solo miraba 7 dias: la historia se rellena por tramos, y la marca solo
    avanza si el tramo se escribio.
"""
import logging
import os
import sys
import unittest
from datetime import date
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cargar_marketing as M  # noqa: E402

RD = {"pais": "RD", "moneda_reporte": "USD", "timezone": "America/Santo_Domingo"}


def pedido(creado, neta, moneda, impuesto="0.00", cancelado=None):
    return {"createdAt": creado, "test": False, "cancelledAt": cancelado,
            "currentSubtotalPriceSet": {"shopMoney": {"amount": neta,
                                                      "currencyCode": moneda}},
            "currentTotalTaxSet": {"shopMoney": {"amount": impuesto}},
            "customerJourneySummary": None}


class TestLaMonedaDeLaTienda(unittest.TestCase):

    def test_la_moneda_es_la_de_la_tienda_no_la_de_reporte(self):
        nodos = [pedido("2026-11-27T15:00:00Z", "2100.00", "DOP")]
        moneda = M._shopify_moneda(nodos, "DOP", "RD/Shopify")
        filas, _ = M._shopify_a_dias(nodos, RD, "RD/Shopify", moneda)
        self.assertEqual(moneda, "DOP")
        self.assertEqual([f["moneda"] for f in filas], ["DOP"])

    def test_sin_dato_de_la_tienda_se_toma_la_de_los_pedidos(self):
        nodos = [pedido("2026-11-27T15:00:00Z", "10.00", "USD")]
        self.assertEqual(M._shopify_moneda(nodos, None, "EC/Shopify"), "USD")

    def test_dos_monedas_abortan_en_vez_de_sumarse(self):
        nodos = [pedido("2026-11-27T15:00:00Z", "2100.00", "DOP"),
                 pedido("2026-11-27T16:00:00Z", "35.00", "USD")]
        with self.assertRaises(M.ErrorShopify) as ctx:
            M._shopify_moneda(nodos, "DOP", "RD/Shopify")
        self.assertIn("DOP", str(ctx.exception))
        self.assertIn("USD", str(ctx.exception))

    def test_un_pedido_en_otra_moneda_que_la_tienda_aborta(self):
        with self.assertRaises(M.ErrorShopify):
            M._shopify_moneda([pedido("2026-11-27T15:00:00Z", "35.00", "USD")],
                              "DOP", "RD/Shopify")

    def test_un_cancelado_en_otra_moneda_no_cuenta(self):
        nodos = [pedido("2026-11-27T15:00:00Z", "2100.00", "DOP"),
                 pedido("2026-11-27T16:00:00Z", "35.00", "USD",
                        cancelado="2026-11-27T17:00:00Z")]
        self.assertEqual(M._shopify_moneda(nodos, "DOP", "RD/Shopify"), "DOP")

    def test_la_atribucion_lleva_la_misma_moneda(self):
        nodo = pedido("2026-11-27T15:00:00Z", "2100.00", "DOP")
        nodo["customerJourneySummary"] = {"lastVisit": {
            "landingPage": "https://x/?gclid=abc", "referrerUrl": None,
            "utmParameters": None}}
        filas = M._shopify_a_canales([nodo], RD, True, "DOP")
        self.assertEqual([(f["canal"], f["moneda"]) for f in filas], [("Google", "DOP")])


class TestElImpuestoNoSeCuentaDosVeces(unittest.TestCase):
    """
    Con «los precios incluyen impuestos» el subtotal de Shopify YA lleva el
    impuesto. Guardarlo como neto y sumarle el impuesto encima lo contaba dos
    veces: +3,6 % en Colombia en agosto de 2026, +10,4 % en noviembre.
    """
    CO = {"pais": "CO", "moneda_reporte": "COP", "timezone": "America/Bogota"}

    def _dia(self, incluido):
        n = pedido("2026-08-10T15:00:00Z", "119000.00", "COP", impuesto="19000.00")
        n["taxesIncluded"] = incluido
        filas, _ = M._shopify_a_dias([n], self.CO, "CO/Shopify", "COP")
        return filas[0]

    def test_con_precios_que_incluyen_impuestos_el_neto_es_el_subtotal_menos_el_impuesto(self):
        f = self._dia(True)
        self.assertEqual((f["venta_neta"], f["impuestos"]), (100000.0, 19000.0))
        # Lo que publica la MV (neta + impuestos) es lo que pago el cliente.
        self.assertEqual(f["venta_neta"] + f["impuestos"], 119000.0)

    def test_con_precios_sin_impuestos_el_subtotal_ya_es_el_neto(self):
        f = self._dia(False)
        self.assertEqual((f["venta_neta"], f["impuestos"]), (119000.0, 19000.0))

    def test_la_atribucion_usa_la_misma_regla(self):
        n = pedido("2026-08-10T15:00:00Z", "119000.00", "COP", impuesto="19000.00")
        n["taxesIncluded"] = True
        n["customerJourneySummary"] = {"lastVisit": {
            "landingPage": "https://x/?gclid=abc", "referrerUrl": None,
            "utmParameters": None}}
        filas = M._shopify_a_canales([n], self.CO, True, "COP")
        self.assertEqual(filas[0]["venta_atribuida"], 119000.0)

    def test_la_consulta_pide_el_campo(self):
        self.assertIn("taxesIncluded", M.Q_SHOPIFY_PEDIDOS)


class TestLosDiasEnCero(unittest.TestCase):
    HOY = date(2026, 12, 2)

    def _rellenar(self, filas, desde, hasta, toda):
        return M._shopify_rellenar_ceros(filas, RD, "DOP", desde, hasta, toda,
                                         hoy=self.HOY)

    def test_un_dia_sin_pedidos_de_la_ventana_queda_en_cero(self):
        con = [{"fecha": date(2026, 11, 27), "pais": "RD", "venta_neta": 5.0,
                "impuestos": 0.0, "pedidos": 1, "moneda": "DOP"}]
        filas = self._rellenar(con, date(2026, 11, 25), date(2026, 12, 1), False)
        self.assertEqual(len(filas), 7)
        self.assertEqual([f["fecha"] for f in filas],
                         sorted(f["fecha"] for f in filas))
        ceros = [f for f in filas if f["pedidos"] == 0]
        self.assertEqual(len(ceros), 6)
        self.assertTrue(all(f["venta_neta"] == 0.0 and f["moneda"] == "DOP"
                            for f in ceros))
        # El dia que SI vendio no se pisa.
        self.assertEqual([f["venta_neta"] for f in filas if f["pedidos"]], [5.0])

    def test_sin_read_all_orders_no_se_fabrican_ceros_viejos(self):
        """Mas alla de ~60 dias Shopify devuelve vacio sin error: ahi no se sabe."""
        filas = self._rellenar([], date(2026, 9, 1), date(2026, 9, 30), False)
        self.assertEqual(filas, [])

    def test_con_read_all_orders_un_mes_viejo_sin_venta_si_es_cero(self):
        filas = self._rellenar([], date(2026, 9, 1), date(2026, 9, 30), True)
        self.assertEqual(len(filas), 30)

    def test_el_corte_parte_un_tramo_a_caballo(self):
        corte = self.HOY - M.timedelta(days=M.SHOPIFY_DIAS_SIN_HISTORIA)
        filas = self._rellenar([], corte - M.timedelta(days=3),
                               corte + M.timedelta(days=2), False)
        self.assertEqual([f["fecha"] for f in filas],
                         [corte + M.timedelta(days=i) for i in range(3)])


class TestElTramoDeLaHistoria(unittest.TestCase):
    HOY = date(2026, 12, 2)

    def test_sin_marca_arranca_justo_antes_de_la_ventana_normal(self):
        # La ventana normal del 2-dic es 25-nov..1-dic: falta de ahi hacia atras.
        self.assertEqual(M._tramo_historia(None, self.HOY),
                         (date(2026, 11, 1), date(2026, 11, 24)))

    def test_cada_corrida_baja_un_mes_entero(self):
        self.assertEqual(M._tramo_historia(date(2026, 11, 1), self.HOY),
                         (date(2026, 10, 1), date(2026, 10, 31)))

    def test_no_baja_del_objetivo(self):
        self.assertEqual(M._tramo_historia(date(2026, 2, 1), self.HOY),
                         (date(2026, 1, 1), date(2026, 1, 31)))
        self.assertIsNone(M._tramo_historia(M.HISTORIA_DESDE, self.HOY))

    def test_los_tramos_encadenados_cubren_todo_sin_huecos_ni_solapes(self):
        dias, marca = [], None
        for _ in range(40):
            tramo = M._tramo_historia(marca, self.HOY)
            if tramo is None:
                break
            desde, hasta = tramo
            dias += [desde + M.timedelta(days=i) for i in range((hasta - desde).days + 1)]
            marca = desde
        self.assertEqual(len(dias), len(set(dias)))
        self.assertEqual(min(dias), M.HISTORIA_DESDE)
        self.assertEqual(max(dias), date(2026, 11, 24))
        self.assertEqual(len(dias), (date(2026, 11, 24) - M.HISTORIA_DESDE).days + 1)


class TestLaMarcaSoloAvanzaSiSeEscribio(unittest.TestCase):

    class Loader:
        def __init__(self, marca=None):
            self.marca, self.escrito = marca, []

        def consultar(self, sql, params=None):
            if "etl_control" in sql:
                return pd.DataFrame([{"marca": self.marca}] if self.marca else [])
            return pd.DataFrame()

        def get_connection(self):
            loader = self

            class Con:
                def __enter__(self_):
                    return self_

                def __exit__(self_, *a):
                    return False

                def cursor(self_):
                    return self_

                def execute(self_, sql, params=None):
                    loader.escrito.append(params)

                def commit(self_):
                    pass
            return Con()

    def _correr(self, estado, marca=None, con_credencial=True):
        loader = self.Loader(marca)
        paises = pd.DataFrame([{"pais": "CO"}])
        cred = ([("p", "d", "c")], []) if con_credencial else ([], ["CO"])
        with mock.patch.object(M, "DBLoader", return_value=loader), \
                mock.patch.object(M, "_config", return_value=(paises, pd.DataFrame())), \
                mock.patch.object(M, "_shopify_credenciales", return_value=cred), \
                mock.patch.object(M, "cargar", return_value=[
                    ("bi_marketing_web_dia", 0, estado)]) as cargar:
            resultado = M.rellenar_historia(hoy=date(2026, 12, 2))
        return resultado, loader, cargar

    def test_un_tramo_escrito_avanza_la_marca_a_su_primer_dia(self):
        resultado, loader, cargar = self._correr("OK")
        self.assertEqual(resultado, (date(2026, 11, 1), date(2026, 11, 24)))
        self.assertEqual(loader.escrito,
                         [(M._modelo_historia(["shopify"], ["CO"]), date(2026, 11, 1))])
        self.assertEqual(cargar.call_args.kwargs,
                         {"desde": "2026-11-01", "hasta": "2026-11-24",
                          "solo_shopify": True, "seco": False})

    def test_un_tramo_vacio_NO_avanza(self):
        """Vacio es lo que devuelve Shopify, sin error, si falta `read_all_orders`."""
        resultado, loader, _ = self._correr("sin datos")
        self.assertIsNone(resultado)
        self.assertEqual(loader.escrito, [])

    def test_un_tramo_con_error_NO_avanza(self):
        resultado, loader, _ = self._correr("ERROR boom")
        self.assertIsNone(resultado)
        self.assertEqual(loader.escrito, [])

    def test_con_la_historia_completa_no_llama_a_nadie(self):
        resultado, loader, cargar = self._correr("OK", marca=M.HISTORIA_DESDE)
        self.assertIsNone(resultado)
        cargar.assert_not_called()

    def test_sin_credenciales_no_hace_nada(self):
        resultado, _, cargar = self._correr("OK", con_credencial=False)
        self.assertIsNone(resultado)
        cargar.assert_not_called()


class TestLaVentanaAcotada(unittest.TestCase):

    def test_hasta_acorta_pero_nunca_pasa_de_ayer(self):
        ayer = date.today() - M.timedelta(days=1)
        self.assertEqual(M._ventana("2026-01-01", "2026-01-31"),
                         (date(2026, 1, 1), date(2026, 1, 31)))
        self.assertEqual(M._ventana("2026-01-01", "2999-01-01")[1], ayer)
        self.assertEqual(M._ventana(None)[1], ayer)



class TestElSondeoDeTiendasInactivas(unittest.TestCase):
    """
    Un pais se siembra inactivo hasta tener credencial. Activarlo con una que no
    funciona aborta la venta web de TODOS (regla de «todas o ninguna»), asi que
    antes se prueba, sin cargar nada.
    """
    PE = {"pais": "PE", "nombre": "Peru", "moneda_reporte": "PEN",
          "timezone": "America/Lima", "shopify_shop": None}

    class Loader:
        def __init__(self, filas):
            self.filas = filas

        def consultar(self, sql, params=None):
            assert "NOT activo" in sql, sql
            return pd.DataFrame(self.filas)

    def setUp(self):
        M._SHOPIFY_TOKENS.clear()
        M._SHOPIFY_SCOPES.clear()

    def _sondear(self, sesion, **variables):
        from tests import test_shopify_credenciales as C
        with C.entorno(**variables), mock.patch("requests.Session", return_value=sesion):
            with self.assertLogs(level="INFO") as logs:
                logging.info("inicio")
                r = M._shopify_sondear_inactivos(self.Loader([self.PE]))
        return r, " | ".join(logs.output)

    def _credencial(self):
        from tests import test_shopify_credenciales as C
        return {"SHOPIFY_SHOP_PE": "lapocionperu.myshopify.com",
                "SHOPIFY_CLIENT_ID_PE": "id", "SHOPIFY_CLIENT_SECRET_PE": C.SECRETO}

    def test_con_credencial_dice_lo_que_hay_que_escribir_y_no_pide_pedidos(self):
        from tests import test_shopify_credenciales as C
        s = C.SesionFalsa(gid="gid://shopify/Shop/77")
        r, log = self._sondear(s, **self._credencial())
        self.assertEqual(r[0]["gid"], "gid://shopify/Shop/77")
        self.assertIn("gid://shopify/Shop/77", log)
        self.assertNotIn(C.SECRETO, log)
        self.assertTrue(all("orders(" not in p["json"]["query"] for p in s.graphql()))

    def test_una_credencial_que_falla_avisa_y_no_levanta(self):
        from tests import test_shopify_credenciales as C
        s = C.SesionFalsa(canje=C.Resp(400, {"error": "shop_not_permitted"}))
        r, log = self._sondear(s, **self._credencial())
        self.assertEqual(r, [])
        self.assertIn("NO hay que activarlo", log)

    def test_sin_credencial_no_llama_a_nadie(self):
        from tests import test_shopify_credenciales as C
        s = C.SesionFalsa()
        r, _ = self._sondear(s)
        self.assertEqual((r, s.posts), ([], []))


if __name__ == "__main__":
    unittest.main()
