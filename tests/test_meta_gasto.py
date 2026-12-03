"""
Pruebas EN MEMORIA del gasto de Meta por la Marketing API (sin red, sin Postgres).

    python -m unittest tests.test_meta_gasto

Nacen del 2026-12-03, al sacar a Meta de Supermetrics: el plan solo admitia 3 cuentas
de Facebook Ads (Rep. Dominicana llevaba meses en HTTP 500) y su cuota mensual de filas
se agoto en noviembre. Lo que se fija aqui:
  - la compra que cuenta es la del pixel web, la misma que traia Supermetrics;
  - el filtro de objetivo se aplica, y uno que no se entiende LEVANTA;
  - la moneda de la cuenta se coteja contra el catalogo;
  - el token viaja en la cabecera y nunca sale en un mensaje;
  - con token manda la via directa, Supermetrics respalda, y se dice si no cuadran.
"""
import os
import sys
import unittest
from datetime import date
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cargar_marketing as M  # noqa: E402

TOKEN = "EAAB_token_que_no_debe_salir_nunca"
D1, D2 = date(2026, 11, 1), date(2026, 11, 2)


class Resp:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload

    def json(self):
        if self._payload is None:
            raise ValueError("no es JSON")
        return self._payload


class SesionFalsa:
    def __init__(self, *respuestas):
        self.respuestas, self.gets = list(respuestas), []

    def get(self, url, params=None, timeout=None, headers=None):
        self.gets.append({"url": url, "params": params, "headers": headers or {}})
        return self.respuestas.pop(0)


def campana(dia, gasto, objetivo="OUTCOME_SALES", compras=None, valor=None,
            moneda="COP", extra=None):
    acciones = [{"action_type": "link_click", "value": "99"}]
    valores = []
    if compras is not None:
        # Literal a proposito: con `M.META_COMPRA` el test se moveria con la constante
        # y no cazaria que alguien la cambie a `purchase`.
        acciones.append({"action_type": "offsite_conversion.fb_pixel_purchase",
                         "value": str(compras)})
        acciones.append({"action_type": "purchase", "value": str(compras * 3)})
    if valor is not None:
        valores.append({"action_type": "offsite_conversion.fb_pixel_purchase",
                        "value": str(valor)})
    fila = {"campaign_id": "1", "objective": objetivo, "account_currency": moneda,
            "spend": str(gasto), "actions": acciones, "action_values": valores,
            "date_start": dia, "date_stop": dia}
    fila.update(extra or {})
    return fila


def cuenta(pais="CO", moneda="COP", filtro=None, plataforma="Meta", cuenta_id="act_1"):
    return {"pais": pais, "plataforma": plataforma, "cuenta_id": cuenta_id,
            "moneda_nativa": moneda, "ds_id": "FA", "filtro": filtro, "ajustes": None}


def catalogo(*cuentas):
    return pd.DataFrame(list(cuentas))


class TestLaTraduccionDeLasFilas(unittest.TestCase):

    def test_agrega_las_campanas_por_dia(self):
        filas = M._meta_a_gasto([campana("2026-11-01", 100, compras=2, valor=500),
                                 campana("2026-11-01", 50, compras=1, valor=300),
                                 campana("2026-11-02", 10)], cuenta(), "CO/Meta")
        self.assertEqual([(f["fecha"], f["gasto_nativo"]) for f in filas],
                         [(D1, 150.0), (D2, 10.0)])
        self.assertEqual((filas[0]["compras_auto"], filas[0]["valor_compras_auto"]),
                         (3.0, 800.0))
        self.assertAlmostEqual(filas[0]["roas_auto"], 800 / 150)

    def test_la_compra_es_la_del_pixel_web_y_no_purchase_a_secas(self):
        # `purchase` suma tambien app y tienda fisica: daria el triple en este caso.
        f = M._meta_a_gasto([campana("2026-11-01", 100, compras=2, valor=500)],
                            cuenta(), "CO/Meta")[0]
        self.assertEqual(f["compras_auto"], 2.0)

    def test_sin_compras_son_None_no_cero(self):
        f = M._meta_a_gasto([campana("2026-11-01", 100)], cuenta(), "CO/Meta")[0]
        self.assertIsNone(f["compras_auto"])
        self.assertIsNone(f["valor_compras_auto"])
        self.assertIsNone(f["roas_auto"])

    def test_el_filtro_de_objetivo_deja_fuera_las_demas_campanas(self):
        filas = M._meta_a_gasto(
            [campana("2026-11-01", 100, moneda="USD"),
             campana("2026-11-01", 900, "OUTCOME_AWARENESS", moneda="USD")],
            cuenta("RD", "USD", "campaignobjective == 'OUTCOME_SALES'"), "RD/Meta")
        self.assertEqual([f["gasto_nativo"] for f in filas], [100.0])

    def test_sin_filtro_entra_todo(self):
        filas = M._meta_a_gasto(
            [campana("2026-11-01", 100), campana("2026-11-01", 900, "OUTCOME_AWARENESS")],
            cuenta(), "CO/Meta")
        self.assertEqual(filas[0]["gasto_nativo"], 1000.0)

    def test_un_filtro_que_no_se_entiende_LEVANTA_en_vez_de_cargarlo_todo(self):
        with self.assertRaises(M.ErrorMeta):
            M._meta_a_gasto([campana("2026-11-01", 100)],
                            cuenta(filtro="campaignname =@ 'ventas'"), "CO/Meta")

    def test_un_NaN_de_pandas_en_el_filtro_es_sin_filtro(self):
        # pandas 3 da NaN (verdadero) donde pandas 2 daba None: ver `_dato`.
        self.assertIsNone(M._meta_objetivos(float("nan")))

    def test_la_moneda_de_la_cuenta_tiene_que_ser_la_del_catalogo(self):
        with self.assertRaises(M.ErrorMeta) as ctx:
            M._meta_a_gasto([campana("2026-11-01", 100, moneda="USD")],
                            cuenta(moneda="COP"), "EC/Meta")
        self.assertIn("USD", str(ctx.exception))
        self.assertIn("COP", str(ctx.exception))


class TestLaLlamada(unittest.TestCase):

    def test_pide_por_campana_dia_a_dia_y_sigue_la_paginacion(self):
        s = SesionFalsa(
            Resp(200, {"data": [campana("2026-11-01", 1)],
                       "paging": {"next": "https://graph.facebook.com/siguiente"}}),
            Resp(200, {"data": [campana("2026-11-02", 2)]}))
        filas = M._meta_insights(s, TOKEN, "act_1", D1, D2)
        self.assertEqual(len(filas), 2)
        p = s.gets[0]["params"]
        self.assertIn("/act_1/insights", s.gets[0]["url"])
        self.assertEqual((p["level"], p["time_increment"]), ("campaign", 1))
        self.assertIn('"since": "2026-11-01"', p["time_range"])
        self.assertIn('"until": "2026-11-02"', p["time_range"])
        self.assertEqual(s.gets[1]["url"], "https://graph.facebook.com/siguiente")
        self.assertIsNone(s.gets[1]["params"])

    def test_el_token_va_en_la_cabecera_y_no_en_la_url(self):
        s = SesionFalsa(Resp(200, {"data": []}))
        M._meta_insights(s, TOKEN, "act_1", D1, D2)
        self.assertEqual(s.gets[0]["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertNotIn(TOKEN, s.gets[0]["url"])
        self.assertNotIn(TOKEN, str(s.gets[0]["params"]))

    def test_un_error_de_la_api_levanta_con_su_motivo_y_sin_el_token(self):
        s = SesionFalsa(Resp(400, {"error": {
            "message": f"Error validating access token {TOKEN}: expired",
            "type": "OAuthException", "code": 190}}))
        with self.assertRaises(M.ErrorMeta) as ctx:
            M._meta_insights(s, TOKEN, "act_1", D1, D2)
        self.assertIn("190", str(ctx.exception))
        self.assertIn("expired", str(ctx.exception))
        self.assertNotIn(TOKEN, str(ctx.exception))

    def test_un_error_con_HTTP_200_tambien_levanta(self):
        s = SesionFalsa(Resp(200, {"error": {"message": "x", "code": 1}}))
        with self.assertRaises(M.ErrorMeta):
            M._meta_insights(s, TOKEN, "act_1", D1, D2)


def fila(pais, plataforma, gasto, compras=1.0):
    return {"fecha": D1, "pais": pais, "plataforma": plataforma, "gasto_nativo": gasto,
            "moneda_nativa": "COP", "compras_auto": compras,
            "valor_compras_auto": 10.0, "roas_auto": 1.0}


class TestElEnrutado(unittest.TestCase):
    CUENTAS = catalogo(cuenta("CO"), cuenta("RD", "USD"),
                       cuenta("CO", plataforma="Google"))

    def _gasto(self, directas=(), err_meta=(), sm=(), err_sm=(), con_sm=True, **entorno):
        limpio = {k: v for k, v in os.environ.items() if not k.startswith("META_")}
        limpio.update(entorno)
        with mock.patch.dict(os.environ, limpio, clear=True), \
                mock.patch.object(M, "_gasto_meta",
                                  return_value=(list(directas), list(err_meta))) as gm, \
                mock.patch.object(M, "_gasto_supermetrics",
                                  return_value=(list(sm), list(err_sm))) as gs:
            df = M.gasto_publicidad(self.CUENTAS, D1, D2, con_supermetrics=con_sm)
        return df, gm, gs

    def _de(self, df, pais, plataforma):
        return df[(df["pais"] == pais) & (df["plataforma"] == plataforma)][
            "gasto_nativo"].tolist()

    def test_sin_token_todo_va_por_supermetrics(self):
        df, gm, gs = self._gasto(sm=[fila("CO", "Meta", 100), fila("CO", "Google", 7)])
        gm.assert_not_called()
        self.assertEqual(len(gs.call_args[0][0]), 3)
        self.assertEqual(self._de(df, "CO", "Meta"), [100.0])

    def test_con_token_manda_la_directa(self):
        df, _, _ = self._gasto(directas=[fila("CO", "Meta", 101), fila("RD", "Meta", 5)],
                               sm=[fila("CO", "Meta", 100), fila("CO", "Google", 7)],
                               META_TOKEN=TOKEN)
        self.assertEqual(self._de(df, "CO", "Meta"), [101.0])
        self.assertEqual(self._de(df, "RD", "Meta"), [5.0])     # la que SM no servia
        self.assertEqual(self._de(df, "CO", "Google"), [7.0])

    def test_con_META_COMPARAR_si_la_directa_falla_respalda_supermetrics(self):
        df, _, gs = self._gasto(directas=[], err_meta=["CO/Meta: token caducado"],
                                sm=[fila("CO", "Meta", 100), fila("CO", "Google", 7)],
                                META_TOKEN=TOKEN, META_COMPARAR="1")
        self.assertIn("Meta", gs.call_args[0][0]["plataforma"].tolist())
        self.assertEqual(self._de(df, "CO", "Meta"), [100.0])

    def test_con_token_a_supermetrics_no_se_le_pide_meta(self):
        # Desde el 2026-12-03 es el defecto: la paridad salio exacta.
        _, _, gs = self._gasto(directas=[fila("CO", "Meta", 101)],
                               sm=[fila("CO", "Google", 7)], META_TOKEN=TOKEN)
        self.assertEqual(gs.call_args[0][0]["plataforma"].tolist(), ["Google"])

    def test_cuando_no_toca_supermetrics_no_se_le_llama(self):
        df, _, gs = self._gasto(directas=[fila("CO", "Meta", 101)], con_sm=False,
                                META_TOKEN=TOKEN)
        gs.assert_not_called()
        self.assertEqual(self._de(df, "CO", "Meta"), [101.0])

    def test_sin_token_lo_dice_y_avisa_si_esta_con_otro_nombre(self):
        with self.assertLogs(level="INFO") as logs:
            self._gasto(sm=[fila("CO", "Google", 7)], META_ACCESS_TOKEN=TOKEN)
        texto = " | ".join(logs.output)
        self.assertIn("no hay META_TOKEN", texto)
        self.assertIn("META_ACCESS_TOKEN", texto)
        self.assertNotIn(TOKEN, texto)

    def test_si_no_tocaba_pedir_nada_no_dice_que_la_api_respondio(self):
        with self.assertLogs(level="INFO") as logs:
            df, _, _ = self._gasto(con_sm=False)
        texto = " | ".join(logs.output)
        self.assertTrue(df.empty)
        self.assertIn("no se pidio nada", texto)
        self.assertNotIn("la API respondio bien", texto)

    def test_si_fallan_todas_levanta(self):
        with self.assertRaises(M.ErrorGasto):
            self._gasto(err_meta=["CO/Meta: x", "RD/Meta: x"],
                        err_sm=["CO/Google: x"], META_TOKEN=TOKEN)


class TestLaHistoriaDeMeta(unittest.TestCase):
    """Ecuador y Rep. Dominicana no tenian ni una fila de Meta en 2026."""
    HOY = date(2026, 12, 3)
    CUENTAS = catalogo(cuenta("CO"), cuenta("EC", cuenta_id="act_2"),
                       cuenta("CO", plataforma="Google"))

    class Loader:
        def __init__(self, marca=None):
            self.marca, self.marcas = marca, []

        def consultar(self, sql, params=None):
            return pd.DataFrame([{"marca": self.marca}] if self.marca else [])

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
                    loader.marcas.append(params)

                def commit(self_):
                    pass
            return Con()

    def _correr(self, filas=(), errores=(), marca=None, **entorno):
        limpio = {k: v for k, v in os.environ.items() if not k.startswith("META_")}
        limpio.update(entorno)
        loader = self.Loader(marca)
        with mock.patch.dict(os.environ, limpio, clear=True), \
                mock.patch.object(M, "_gasto_meta",
                                  return_value=(list(filas), list(errores))) as gm, \
                mock.patch.object(M, "upsert", return_value=len(filas)) as up:
            r = M._rellenar_historia_meta(loader, self.CUENTAS, self.HOY)
        return r, loader, gm, up

    def test_carga_un_mes_hacia_atras_solo_de_las_cuentas_de_meta(self):
        r, loader, gm, up = self._correr(filas=[fila("EC", "Meta", 9)], META_TOKEN=TOKEN)
        self.assertEqual(r, (date(2026, 11, 1), date(2026, 11, 25)))
        self.assertEqual(sorted(gm.call_args[0][0]["cuenta_id"]), ["act_1", "act_2"])
        self.assertEqual(up.call_args[0][2], "bi_marketing_gasto_dia")
        self.assertEqual(loader.marcas[0][1], date(2026, 11, 1))

    def test_con_errores_la_marca_no_avanza_y_no_escribe(self):
        r, loader, _, up = self._correr(errores=["EC/Meta: x"], META_TOKEN=TOKEN)
        self.assertIsNone(r)
        self.assertEqual(loader.marcas, [])
        up.assert_not_called()

    def test_un_mes_sin_gasto_avanza(self):
        r, loader, _, up = self._correr(META_TOKEN=TOKEN)
        self.assertIsNotNone(r)
        up.assert_not_called()
        self.assertEqual(len(loader.marcas), 1)

    def test_sin_token_no_hace_nada(self):
        r, _, gm, _ = self._correr()
        self.assertIsNone(r)
        gm.assert_not_called()

    def test_con_la_historia_completa_no_llama_a_nadie(self):
        r, _, gm, _ = self._correr(marca=M.HISTORIA_DESDE, META_TOKEN=TOKEN)
        self.assertIsNone(r)
        gm.assert_not_called()

    def test_la_marca_depende_de_las_cuentas(self):
        _, loader, _, _ = self._correr(META_TOKEN=TOKEN)
        self.assertEqual(loader.marcas[0][0],
                         M.MODELO_HISTORIA_META + ":act_1,act_2")


class TestLaParidad(unittest.TestCase):

    def test_dentro_del_uno_por_ciento_no_dice_nada(self):
        self.assertEqual(M._meta_paridad([fila("CO", "Meta", 1000.0, 10)],
                                         [fila("CO", "Meta", 1005.0, 10)]), [])

    def test_fuera_del_uno_por_ciento_lo_nombra(self):
        d = M._meta_paridad([fila("CO", "Meta", 1000.0, 10)],
                            [fila("CO", "Meta", 1200.0, 14)])
        self.assertEqual(len(d), 2)
        self.assertIn("CO/Meta gasto", d[0])
        self.assertIn("compras", d[1])

    def test_solo_compara_lo_que_traen_las_dos(self):
        # Rep. Dominicana no llega por Supermetrics: no hay con que compararla.
        self.assertEqual(M._meta_paridad([fila("RD", "Meta", 50.0)], []), [])


class TestLaCadenciaDeSupermetrics(unittest.TestCase):

    class Loader:
        def __init__(self, reciente):
            self.reciente = reciente

        def consultar(self, sql, params=None):
            if self.reciente is None:
                return pd.DataFrame()
            if isinstance(self.reciente, Exception):
                raise self.reciente
            return pd.DataFrame([{"reciente": self.reciente}])

    def test_con_marca_reciente_se_salta(self):
        self.assertTrue(M._sm_reciente(self.Loader(True)))

    def test_con_marca_vieja_se_pide(self):
        self.assertFalse(M._sm_reciente(self.Loader(False)))

    def test_sin_marca_se_pide(self):
        self.assertFalse(M._sm_reciente(self.Loader(None)))

    def test_si_la_consulta_falla_se_pide(self):
        # En la duda se pide: pedir de mas cuesta filas, no pedir deja la hoja vacia.
        self.assertFalse(M._sm_reciente(self.Loader(RuntimeError("bd caida"))))


if __name__ == "__main__":
    unittest.main()
