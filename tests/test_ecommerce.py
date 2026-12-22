"""
Pruebas EN MEMORIA de la carga de la conciliación e-commerce (sin red, sin Odoo y sin Postgres).

    python -m unittest tests.test_ecommerce

Lo que se prueba es lo que haría mentir al cruce de la intranet sin dar ningún error: un pedido
de Shopify guardado con la mitad de sus transacciones, una factura que vuelve a borrador y sigue
contando como publicada, un id que viaja como float, una página de Odoo que se salta la frontera,
o que un fallo de Shopify deje sin cargar Odoo.
"""
import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cargar_ecommerce as M  # noqa: E402


def nodo(pid, nombre="#1", actualizado="2026-12-18T10:00:00Z", txs=None, pasarelas=("Addi Payment",)):
    plata = lambda v: {"shopMoney": {"amount": v}}  # noqa: E731
    return {
        "id": f"gid://shopify/Order/{pid}", "legacyResourceId": str(pid), "name": nombre,
        "createdAt": "2026-12-18T09:00:00Z", "processedAt": "2026-12-18T09:00:01Z",
        "updatedAt": actualizado, "cancelledAt": None, "cancelReason": None,
        "displayFinancialStatus": "PAID", "sourceName": "web", "currencyCode": "COP",
        "paymentGatewayNames": list(pasarelas),
        "totalPriceSet": plata("158700.0"), "subtotalPriceSet": plata("146700.0"),
        "totalShippingPriceSet": plata("12000.0"), "totalDiscountsSet": plata("0.0"),
        "totalTaxSet": plata("23422.69"), "totalRefundedSet": plata("0.0"),
        "currentTotalPriceSet": plata("158700.0"),
        "transactions": txs if txs is not None else [tx(pid * 10)],
    }


def tx(tid, padre=None, pasarela="Addi Payment"):
    return {"id": f"gid://shopify/OrderTransaction/{tid}", "kind": "SALE", "status": "SUCCESS",
            "formattedGateway": pasarela, "paymentId": "r" * 25, "authorizationCode": None,
            "processedAt": "2026-12-18T09:00:00Z", "test": False,
            "amountSet": {"shopMoney": {"amount": "158700.0", "currencyCode": "COP"}},
            "parentTransaction": {"id": f"gid://shopify/OrderTransaction/{padre}"} if padre else None}


class ShopifyFalso:
    """Sustituye a la llamada GraphQL: sirve páginas fijas y la consulta de un pedido suelto."""

    def __init__(self, paginas, uno=None):
        self.paginas, self.uno, self.llamadas = paginas, uno or {}, []

    def __call__(self, consulta, variables):
        self.llamadas.append(variables)
        if "order(id:" in consulta:
            return {"order": {"transactions": self.uno[variables["id"]]}}
        i = int(variables["cursor"] or 0)
        return {"orders": {"nodes": self.paginas[i],
                           "pageInfo": {"hasNextPage": i + 1 < len(self.paginas),
                                        "endCursor": str(i + 1)}}}


class TestFilasShopify(unittest.TestCase):

    def test_pedido(self):
        f = M.fila_pedido_shopify(nodo(19311009759510, "#187158",
                                       pasarelas=("Addi Payment", "Mercado Pago Tarjetas")))
        self.assertEqual(f["pedido_id"], 19311009759510)
        self.assertIsInstance(f["pedido_id"], int)
        self.assertEqual(f["tienda"], "CO")
        self.assertEqual(f["total"], Decimal("158700.0"))
        self.assertEqual(f["impuestos"], Decimal("23422.69"))
        # Varias pasarelas, unidas como en la carga inicial ('Addi Payment | Mercado Pago …').
        self.assertEqual(f["pasarelas"], "Addi Payment | Mercado Pago Tarjetas")

    def test_pedido_sin_pasarela_es_nulo_no_cadena_vacia(self):
        self.assertIsNone(M.fila_pedido_shopify(nodo(1, pasarelas=()))["pasarelas"])

    def test_transaccion_con_padre(self):
        f = M.fila_transaccion(tx(21294612447510, padre=21294612250902), 19314211520790)
        self.assertEqual(f["transaccion_id"], 21294612447510)
        self.assertEqual(f["padre_id"], 21294612250902)
        self.assertEqual(f["pedido_id"], 19314211520790)
        self.assertEqual(f["monto"], Decimal("158700.0"))
        self.assertEqual(f["moneda"], "COP")

    def test_transaccion_sin_padre(self):
        self.assertIsNone(M.fila_transaccion(tx(5), 1)["padre_id"])

    def test_la_pasarela_es_la_formateada(self):
        """La carga inicial guardó `formattedGateway` ('A Través De Pay U: …', 'Manual')."""
        t = tx(5, pasarela="A Través De Pay U: Tarjetas Crédito Y Más")
        t["gateway"] = "payu_latam_v2"
        self.assertEqual(M.fila_transaccion(t, 1)["pasarela"],
                         "A Través De Pay U: Tarjetas Crédito Y Más")


class TestLeerShopify(unittest.TestCase):

    def test_pagina_y_junta_las_transacciones(self):
        falso = ShopifyFalso([[nodo(1), nodo(2)], [nodo(3)]])
        pedidos, txs, quedan = M.leer_shopify("f", pedir=falso)
        self.assertEqual(sorted(p["pedido_id"] for p in pedidos), [1, 2, 3])
        self.assertEqual(sorted(t["transaccion_id"] for t in txs), [10, 20, 30])
        self.assertFalse(quedan)
        self.assertEqual([v["cursor"] for v in falso.llamadas], [None, "1"])

    def test_un_pedido_que_reaparece_vale_la_ultima_vez(self):
        falso = ShopifyFalso([[nodo(1, actualizado="2026-12-18T10:00:00Z")],
                              [nodo(1, actualizado="2026-12-18T11:00:00Z")]])
        pedidos, _, _ = M.leer_shopify("f", pedir=falso)
        self.assertEqual(len(pedidos), 1)
        self.assertEqual(pedidos[0]["actualizado"], "2026-12-18T11:00:00Z")

    def test_el_tope_corta_y_avisa_que_quedan(self):
        falso = ShopifyFalso([[nodo(1), nodo(2)], [nodo(3)]])
        pedidos, _, quedan = M.leer_shopify("f", tope=2, pedir=falso)
        self.assertEqual(len(pedidos), 2)
        self.assertTrue(quedan)

    def test_pedido_en_el_tope_de_transacciones_se_pide_entero(self):
        """Con `SHOPIFY_TX` transacciones puede haber más: se vuelve a pedir ese pedido solo.
        Sin esto se guardaría a medias y el cruce no encontraría la referencia del pago bueno."""
        lleno = [tx(i) for i in range(M.SHOPIFY_TX)]
        entero = lleno + [tx(999)]
        falso = ShopifyFalso([[nodo(7, txs=lleno)]], uno={"gid://shopify/Order/7": entero})
        _, txs, _ = M.leer_shopify("f", pedir=falso)
        self.assertEqual(len(txs), M.SHOPIFY_TX + 1)
        self.assertIn(999, {t["transaccion_id"] for t in txs})

    def test_mas_transacciones_que_el_tope_alto_no_se_guarda_a_medias(self):
        lleno = [tx(i) for i in range(M.SHOPIFY_TX)]
        enorme = [tx(i) for i in range(M.SHOPIFY_TX_UNO)]
        falso = ShopifyFalso([[nodo(7, txs=lleno)]], uno={"gid://shopify/Order/7": enorme})
        with self.assertRaises(RuntimeError):
            M.leer_shopify("f", pedir=falso)

    def test_filtro_en_utc_y_sin_pedidos_de_prueba(self):
        bog = timezone(timedelta(hours=-5))
        f = M.filtro_actualizados(datetime(2026, 12, 17, 14, 12, 56, tzinfo=bog))
        self.assertEqual(f, "updated_at:>='2026-12-17T19:12:56Z' AND test:false")


class OdooFalso:
    """`search_read` por páginas de 2, mirando el `id >` que le llega."""

    def __init__(self, ids):
        self.ids, self.dominios = ids, []

    def search_read(self, modelo, dominio, campos, limit=None, offset=0, order="id asc"):
        self.dominios.append(dominio)
        desde = next(v for c, o, v in (t for t in dominio if isinstance(t, tuple)) if c == "id")
        return [{"id": i} for i in self.ids if i > desde][:limit]


class TestOdoo(unittest.TestCase):

    def test_pagina_por_clave_y_no_por_offset(self):
        od = OdooFalso([3, 8, 9, 15, 20])
        with mock.patch.object(M, "ODOO_PAGINA", 2):
            filas = M.leer_odoo(od, "sale.order", [("x", "=", 1)], ["id"])
        self.assertEqual([f["id"] for f in filas], [3, 8, 9, 15, 20])
        self.assertEqual([d[-1] for d in od.dominios],
                         [("id", ">", 0), ("id", ">", 8), ("id", ">", 15)])
        self.assertTrue(all(d[0] == ("x", "=", 1) for d in od.dominios))

    def test_el_o_de_los_pedidos_solo_abarca_instancia_y_referencia(self):
        """El `|` de Odoo es prefijo y toma los DOS términos siguientes: la fecha queda en AND."""
        d = M.dominio_pedidos()
        self.assertEqual(d[0], "|")
        self.assertEqual({d[1][0], d[2][0]}, {"shopify_instance_id", "client_order_ref"})
        self.assertEqual(d[3], ("date_order", ">=", "2025-12-01"))

    def test_las_facturas_no_filtran_estado(self):
        """El incremental tiene que VER el borrador para poder sacarlo de marts."""
        self.assertNotIn("state", {t[0] for t in M.dominio_facturas()})

    def test_fila_pedido(self):
        f = M.fila_pedido_odoo({
            "id": 216149, "name": "S216149", "shopify_order_id": "19314273386774",
            "shopify_order_number": "188981", "client_order_ref": "#188981",
            "payment_id": "p" * 25, "shopify_payment_gateway_id": [4, "Addi Payment"],
            "shopify_instance_id": [3, "PCN POCION SAS"], "company_id": [8, "LA POCION"],
            "state": "sale", "invoice_status": "invoiced", "amount_total": 154125.0,
            "date_order": "2026-12-17 21:45:48", "write_date": "2026-12-17 21:46:32"})
        self.assertEqual((f["pasarela"], f["instancia_id"], f["compania_id"]),
                         ("Addi Payment", 3, 8))
        self.assertEqual(f["total"], Decimal("154125.0"))

    def test_fila_factura_nota_credito(self):
        f = M.fila_factura({
            "id": 6255743, "name": "RINV1260", "move_type": "out_refund", "state": "posted",
            "payment_state": "paid", "ref": "Reversión de: FE85545", "invoice_origin": "S215769",
            "shopify_payment_ref": None, "payment_reference": None,
            "reversed_entry_id": [6250000, "FE85545"], "amount_total": 39900.0,
            "amount_total_signed": -39900.0, "invoice_date": "2026-12-17",
            "company_id": [8, "LA POCION"], "write_date": "2026-12-17 21:56:29"})
        self.assertEqual(f["revierte_a_id"], 6250000)
        self.assertEqual(f["total_firmado"], Decimal("-39900.0"))

    def test_borradores(self):
        guardar, borrar = M.separar_borradores([
            {"factura_id": 1, "estado": "posted"}, {"factura_id": 2, "estado": "draft"},
            {"factura_id": 3, "estado": "cancel"}])
        self.assertEqual([f["factura_id"] for f in guardar], [1, 3])
        self.assertEqual(borrar, [2])


class TestMarca(unittest.TestCase):

    def test_sin_marca_empieza_en_desde(self):
        self.assertEqual(M.desde_marca(None), datetime(2025, 12, 1, tzinfo=timezone.utc))

    def test_resta_el_margen(self):
        """La marca de `etl_control` llega como texto con zona ('…+00:00')."""
        self.assertEqual(M.desde_marca("2026-12-17 21:12:56+00:00"),
                         datetime(2026, 12, 17, 19, 12, 56, tzinfo=timezone.utc))

    def test_una_marca_sin_zona_es_utc(self):
        """`write_date` de Odoo es UTC sin zona; leerla como hora local correría el corte."""
        self.assertEqual(M.desde_marca("2026-12-17 21:53:41"),
                         datetime(2026, 12, 17, 19, 53, 41, tzinfo=timezone.utc))

    def test_nunca_antes_de_desde(self):
        self.assertEqual(M.desde_marca("2025-12-01 01:00:00"),
                         datetime(2025, 12, 1, tzinfo=timezone.utc))

    def test_formato_odoo(self):
        self.assertEqual(M._odoo_texto(datetime(2026, 12, 17, 19, 53, 41, tzinfo=timezone.utc)),
                         "2026-12-17 19:53:41")


class TestEscritura(unittest.TestCase):

    def test_los_ids_no_pasan_a_float(self):
        """Con el dtype por defecto, una columna de ids con algún None pasa a float64."""
        ahora = datetime(2026, 12, 22, tzinfo=timezone.utc)
        df = M._df([{"transaccion_id": 21294612447510, "padre_id": 21294612250902},
                    {"transaccion_id": 21294612250902, "padre_id": None}],
                   ["transaccion_id", "padre_id"], ahora)
        self.assertIsInstance(df["padre_id"][0], int)
        self.assertEqual(df["padre_id"][0], 21294612250902)
        self.assertEqual(list(df["_loaded_at"]), [ahora, ahora])

    def test_facturas_borra_los_borradores_y_no_los_guarda(self):
        leidas = [{"id": 1, "state": "posted", "write_date": "2026-12-20 10:00:00"},
                  {"id": 2, "state": "draft", "write_date": "2026-12-21 10:00:00"}]
        with mock.patch.object(M, "marca", return_value=None), \
                mock.patch.object(M, "leer_odoo", return_value=leidas), \
                mock.patch.object(M.etl, "upsert", side_effect=lambda lo, df, *a, **k: len(df)) as up, \
                mock.patch.object(M, "_borrar", return_value=1) as borrar, \
                mock.patch.object(M.etl, "set_watermark") as wm:
            r = M.cargar_facturas_odoo(mock.Mock(), mock.Mock())
        self.assertEqual(list(up.call_args.args[1]["factura_id"]), [1])
        borrar.assert_called_once_with(mock.ANY, M.T_FACTURA, "factura_id", [2])
        self.assertEqual(r["borradas"], 1)
        # La marca avanza con TODO lo leído, borrador incluido: ya se procesó.
        self.assertEqual(wm.call_args.args[1:3],
                         (M.WM_FACTURAS, datetime(2026, 12, 21, 10, tzinfo=timezone.utc)))

    def test_en_seco_no_escribe(self):
        with mock.patch.object(M, "marca", return_value=None), \
                mock.patch.object(M, "leer_odoo", return_value=[{"id": 1, "state": "sale"}]), \
                mock.patch.object(M.etl, "upsert") as up, \
                mock.patch.object(M.etl, "set_watermark") as wm:
            r = M.cargar_pedidos_odoo(mock.Mock(), mock.Mock(), seco=True)
        self.assertEqual(r["pedidos"], 1)
        up.assert_not_called()
        wm.assert_not_called()

    def test_completo_no_mira_la_marca(self):
        with mock.patch.object(M, "marca", return_value="2026-12-17 21:53:41") as marca, \
                mock.patch.object(M, "leer_odoo", return_value=[]) as leer:
            r = M.cargar_pedidos_odoo(mock.Mock(), mock.Mock(), seco=True, completo=True)
        marca.assert_not_called()
        self.assertEqual(r["desde"], datetime(2025, 12, 1, tzinfo=timezone.utc))
        self.assertIn(("write_date", ">=", "2025-12-01 00:00:00"), leer.call_args.args[2])

    def test_un_fallo_de_shopify_no_deja_sin_cargar_odoo(self):
        with mock.patch.object(M, "DBLoader"), \
                mock.patch.object(M, "cargar_shopify", side_effect=RuntimeError("401")), \
                mock.patch.object(M.etl, "Odoo"), \
                mock.patch.object(M.etl, "conectar_odoo", return_value=(1, 2, 3, 4)), \
                mock.patch.object(M, "cargar_pedidos_odoo",
                                  return_value={"desde": M.desde_marca(None), "pedidos": 0}) as p, \
                mock.patch.object(M, "cargar_facturas_odoo",
                                  return_value={"desde": M.desde_marca(None), "facturas": 0,
                                                "borradores": 0}) as f, \
                self.assertLogs(level="ERROR"):
            ok = M.cargar()
        self.assertFalse(ok)
        p.assert_called_once()
        f.assert_called_once()


class TestComparar(unittest.TestCase):

    def test_iguales_aunque_vengan_en_otro_tipo(self):
        import pandas as pd
        fuente = [{"pedido_id": 1, "creado": "2026-12-16T17:00:28Z", "total": Decimal("158700.0"),
                   "prueba": False, "fecha": "2026-12-16"}]
        marts = [{"pedido_id": 1.0, "creado": pd.Timestamp("2026-12-16 17:00:28", tz="UTC"),
                  "total": 158700.0, "prueba": False, "fecha": date(2026, 12, 16)}]
        d = M.diferencias(fuente, marts, "pedido_id", ["pedido_id", "creado", "total", "prueba",
                                                        "fecha"])
        self.assertEqual(d["columnas"], {})
        self.assertEqual((d["n_faltan"], d["n_sobran"]), (0, 0))

    def test_cuenta_lo_distinto_lo_que_falta_y_lo_que_sobra(self):
        fuente = [{"id": 1, "estado": "PAID"}, {"id": 2, "estado": "PAID"}]
        marts = [{"id": 1, "estado": "PENDING"}, {"id": 3, "estado": "PAID"}]
        d = M.diferencias(fuente, marts, "id", ["id", "estado"])
        self.assertEqual(d["columnas"]["estado"]["n"], 1)
        self.assertEqual((d["faltan"], d["sobran"]), ([2], [3]))


class TestRunDw(unittest.TestCase):
    """El gancho de `run_dw.py`: solo en el tick de cierre, y un fallo no tumba el resto."""

    def correr(self, completa, falla=False):
        import run_dw
        conn = mock.MagicMock()
        conn.cursor.return_value.fetchone.return_value = (completa,)
        ecommerce = mock.Mock()
        if falla:
            ecommerce.cargar.side_effect = RuntimeError("Shopify caído")
        modulos = {"cargar_ecommerce": ecommerce, "cargar_marketing": mock.Mock(),
                   "cargar_cclave_intranet": mock.Mock()}
        with mock.patch.dict(sys.modules, modulos), \
                mock.patch.object(run_dw.etl, "main"), \
                mock.patch.object(run_dw.mvd, "refrescar") as refrescar:
            run_dw.main(conn)
        return ecommerce, refrescar

    def test_en_el_cierre_carga(self):
        ecommerce, refrescar = self.correr(completa=True)
        ecommerce.cargar.assert_called_once_with()
        refrescar.assert_called_once()

    def test_en_un_tick_ligero_no(self):
        ecommerce, _ = self.correr(completa=False)
        ecommerce.cargar.assert_not_called()

    def test_un_fallo_no_impide_el_refresco(self):
        with self.assertLogs(level="ERROR"):
            _, refrescar = self.correr(completa=True, falla=True)
        refrescar.assert_called_once()


if __name__ == "__main__":
    unittest.main()
