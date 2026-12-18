"""
Pruebas EN MEMORIA del gasto de Pinterest por su API v5 (sin red, sin Postgres).

    python -m unittest tests.test_pinterest_gasto

Nacen del 2026-12-18, al traer Pinterest a la hoja de Marketing (el tracker de marketing
lo cargaba a mano en un navegador). Lo que se fija aqui:
  - el token sale de «client credentials» con el ID y el secreto de la app, y el
    secreto no aparece nunca en un mensaje;
  - se piden las compras WEB y su valor, por dia y en la zona de la cuenta;
  - los importes vienen en micro-unidades y una columna ausente es None, no 0;
  - la moneda de la cuenta se coteja contra el catalogo;
  - la API no da mas de 90 dias: se recorta y la historia no baja de ahi;
  - Pinterest nunca va a Supermetrics, y sin credencial una cuenta activa es un error;
  - una cuenta inactiva se sondea sin escribir nada.
"""
import os
import sys
import unittest
from datetime import date, timedelta
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cargar_marketing as M  # noqa: E402

SECRETO = "pinterest_secreto_que_no_debe_salir"
TOKEN = "pinc_token_que_no_debe_salir"
HOY = date(2026, 12, 18)
CREDENCIAL = {"PINTEREST_APP_ID": "1234", "PINTEREST_APP_SECRET": SECRETO}


class Resp:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload
        import json
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        if self._payload is None:
            raise ValueError("no es JSON")
        return self._payload


class SesionFalsa:
    """`requests.Session` que entiende el canje y las dos lecturas."""

    def __init__(self, canje=None, cuenta=None, filas=None, por_ruta=None):
        self.canje = canje or Resp(200, {"access_token": TOKEN, "scope": "ads:read",
                                         "token_type": "bearer", "expires_in": 2592000})
        self.cuenta = cuenta or Resp(200, {"id": "549770889596", "name": "La Pocion",
                                           "currency": "COP"})
        self.filas = filas if filas is not None else Resp(200, [])
        self.por_ruta = por_ruta or {}
        self.posts, self.gets = [], []

    def post(self, url, auth=None, data=None, headers=None, timeout=None):
        self.posts.append({"url": url, "auth": auth, "data": data})
        return self.canje

    def get(self, url, params=None, headers=None, timeout=None):
        self.gets.append({"url": url, "params": params, "headers": headers or {}})
        for trozo, resp in self.por_ruta.items():
            if trozo in url:
                return resp
        return self.filas if url.endswith("/analytics") else self.cuenta


def cuenta(pais="CO", moneda="COP", cuenta_id="549770889596"):
    return pd.Series({"pais": pais, "plataforma": "Pinterest", "cuenta_id": cuenta_id,
                      "moneda_nativa": moneda})


def catalogo(*cuentas):
    return pd.DataFrame([dict(c) for c in cuentas])


def entorno(**variables):
    limpio = {k: v for k, v in os.environ.items()
              if not k.startswith(("PINTEREST_", "META_"))}
    limpio.update(variables)
    return mock.patch.dict(os.environ, limpio, clear=True)


def dia(fecha, gasto=None, compras=None, valor=None):
    fila = {"AD_ACCOUNT_ID": "549770889596", "DATE": fecha}
    if gasto is not None:
        fila["SPEND_IN_MICRO_DOLLAR"] = gasto
    if compras is not None:
        fila["TOTAL_WEB_CHECKOUT"] = compras
    if valor is not None:
        fila["TOTAL_WEB_CHECKOUT_VALUE_IN_MICRO_DOLLAR"] = valor
    return fila


class Base(unittest.TestCase):
    def setUp(self):
        M._PINTEREST_TOKEN.clear()


class TestElToken(Base):

    def test_client_credentials_con_basic_y_ads_read(self):
        s = SesionFalsa()
        with entorno(**CREDENCIAL):
            self.assertEqual(M._pinterest_token(s), TOKEN)
        p = s.posts[0]
        self.assertTrue(p["url"].endswith("/v5/oauth/token"))
        self.assertEqual(p["auth"], ("1234", SECRETO))
        self.assertEqual(p["data"], {"grant_type": "client_credentials", "scope": "ads:read"})

    def test_se_canjea_una_vez_por_proceso(self):
        s = SesionFalsa()
        with entorno(**CREDENCIAL):
            M._pinterest_token(s)
            M._pinterest_token(s)
        self.assertEqual(len(s.posts), 1)

    def test_un_canje_fallido_levanta_sin_el_secreto_y_con_la_pista(self):
        s = SesionFalsa(canje=Resp(401, {"message": f"bad client {SECRETO}"}))
        with entorno(**CREDENCIAL), self.assertRaises(M.ErrorPinterest) as ctx:
            M._pinterest_token(s)
        self.assertNotIn(SECRETO, str(ctx.exception))
        self.assertIn("dos pasos", str(ctx.exception))

    def test_un_token_sin_ads_read_levanta(self):
        s = SesionFalsa(canje=Resp(200, {"access_token": TOKEN, "scope": "pins:read"}))
        with entorno(**CREDENCIAL), self.assertRaises(M.ErrorPinterest):
            M._pinterest_token(s)


class TestLaTraduccion(Base):

    def test_micro_unidades_a_unidades_y_roas(self):
        filas = M._pinterest_a_gasto(
            [dia("2026-12-01", 1_500_000_000, 3, 4_500_000_000)], cuenta(), "CO/Pinterest")
        f = filas[0]
        self.assertEqual((f["fecha"], f["gasto_nativo"], f["compras_auto"],
                          f["valor_compras_auto"]), (date(2026, 12, 1), 1500.0, 3.0, 4500.0))
        self.assertEqual(f["roas_auto"], 3.0)
        self.assertEqual((f["plataforma"], f["moneda_nativa"]), ("Pinterest", "COP"))

    def test_una_columna_ausente_es_None_no_cero(self):
        f = M._pinterest_a_gasto([dia("2026-12-01", 2_000_000)], cuenta(), "x")[0]
        self.assertEqual(f["gasto_nativo"], 2.0)
        self.assertIsNone(f["compras_auto"])
        self.assertIsNone(f["valor_compras_auto"])
        self.assertIsNone(f["roas_auto"])

    def test_una_fila_sin_fecha_levanta(self):
        with self.assertRaises(M.ErrorPinterest):
            M._pinterest_a_gasto([{"SPEND_IN_MICRO_DOLLAR": 1}], cuenta(), "x")

    def test_una_respuesta_que_no_es_lista_levanta(self):
        with self.assertRaises(M.ErrorPinterest):
            M._pinterest_a_gasto({"items": []}, cuenta(), "x")


class TestLaCarga(Base):

    def _gasto(self, sesion, cuentas=None, desde=date(2026, 12, 11), hasta=date(2026, 12, 17),
               **variables):
        variables = variables or CREDENCIAL
        with entorno(**variables), mock.patch("requests.Session", return_value=sesion):
            return M._gasto_pinterest(cuentas if cuentas is not None else catalogo(cuenta()),
                                      desde, hasta, hoy=HOY)

    def test_pide_lo_que_toca_y_el_token_va_en_la_cabecera(self):
        s = SesionFalsa(filas=Resp(200, [dia("2026-12-11", 1_000_000)]))
        filas, errores = self._gasto(s)
        self.assertEqual((len(filas), errores), (1, []))
        analiticas = [g for g in s.gets if g["url"].endswith("/analytics")][0]
        p = analiticas["params"]
        self.assertIn("/ad_accounts/549770889596/analytics", analiticas["url"])
        self.assertEqual(p["columns"].split(","), ["SPEND_IN_MICRO_DOLLAR", "TOTAL_WEB_CHECKOUT",
                                                   "TOTAL_WEB_CHECKOUT_VALUE_IN_MICRO_DOLLAR"])
        self.assertEqual((p["granularity"], p["reporting_timezone"]), ("DAY", "AD_ACCOUNT_TIME_ZONE"))
        self.assertEqual((p["start_date"], p["end_date"]), ("2026-12-11", "2026-12-17"))
        self.assertEqual(analiticas["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertNotIn(TOKEN, analiticas["url"])

    def test_la_moneda_tiene_que_ser_la_del_catalogo(self):
        s = SesionFalsa(cuenta=Resp(200, {"currency": "USD"}),
                        filas=Resp(200, [dia("2026-12-11", 1_000_000)]))
        filas, errores = self._gasto(s)
        self.assertEqual(filas, [])
        self.assertIn("USD", errores[0])
        self.assertTrue(errores[0].startswith("CO/Pinterest:"))

    def test_mas_alla_de_90_dias_se_recorta(self):
        s = SesionFalsa()
        self._gasto(s, desde=date(2026, 1, 1), hasta=date(2026, 12, 17))
        p = [g for g in s.gets if g["url"].endswith("/analytics")][0]["params"]
        self.assertEqual(p["start_date"], (HOY - timedelta(days=89)).isoformat())

    def test_un_tramo_entero_fuera_de_los_90_dias_no_llama(self):
        s = SesionFalsa()
        filas, errores = self._gasto(s, desde=date(2026, 3, 1), hasta=date(2026, 3, 31))
        self.assertEqual((filas, errores, s.gets), ([], [], []))

    def test_sin_credencial_una_cuenta_activa_es_un_error_no_un_vacio(self):
        filas, errores = self._gasto(SesionFalsa(), PINTEREST_APP_ID="")
        self.assertEqual(filas, [])
        self.assertIn("PINTEREST_APP_ID", errores[0])

    def test_un_error_de_la_api_no_lleva_el_token(self):
        s = SesionFalsa(filas=Resp(403, {"code": 29, "message": f"no access {TOKEN}"}))
        _, errores = self._gasto(s)
        self.assertNotIn(TOKEN, errores[0])
        self.assertIn("403", errores[0])


class TestElEnrutado(Base):
    """Pinterest nunca va a Supermetrics y se suma a lo demas."""

    def test_pinterest_va_directo_y_no_a_supermetrics(self):
        cuentas = pd.DataFrame([
            {"pais": "CO", "plataforma": "Google", "cuenta_id": "1", "moneda_nativa": "COP"},
            dict(cuenta())])
        pin = {"fecha": date(2026, 12, 11), "pais": "CO", "plataforma": "Pinterest",
               "gasto_nativo": 5.0, "moneda_nativa": "COP", "compras_auto": None,
               "valor_compras_auto": None, "roas_auto": None}
        goo = dict(pin, plataforma="Google", gasto_nativo=7.0)
        with entorno(), \
                mock.patch.object(M, "_gasto_supermetrics", return_value=([goo], [])) as gs, \
                mock.patch.object(M, "_gasto_pinterest", return_value=([pin], [])) as gp:
            df = M.gasto_publicidad(cuentas, date(2026, 12, 11), date(2026, 12, 17))
        self.assertEqual(gs.call_args[0][0]["plataforma"].tolist(), ["Google"])
        self.assertEqual(gp.call_args[0][0]["plataforma"].tolist(), ["Pinterest"])
        self.assertEqual(sorted(df["plataforma"]), ["Google", "Pinterest"])


class TestElSondeo(Base):

    class Loader:
        def __init__(self, filas):
            self.filas = filas

        def consultar(self, sql, params=None):
            assert "NOT activo" in sql and "Pinterest" in sql, sql
            return pd.DataFrame(self.filas)

    def _sondear(self, sesion, **variables):
        variables = variables or CREDENCIAL
        with entorno(**variables), mock.patch("requests.Session", return_value=sesion), \
                self.assertLogs(level="INFO") as logs:
            M.logging.info("inicio")
            r = M._pinterest_sondear_inactivas(self.Loader([dict(cuenta())]))
        return r, " | ".join(logs.output)

    def test_con_credencial_dice_la_moneda_y_el_gasto_sin_escribir(self):
        s = SesionFalsa(filas=Resp(200, [dia("2026-12-11", 3_000_000)]))
        r, log = self._sondear(s)
        self.assertEqual((r[0]["moneda"], r[0]["gasto"]), ("COP", 3.0))
        self.assertIn("la credencial funciona", log)
        self.assertNotIn(SECRETO, log)
        self.assertNotIn(TOKEN, log)

    def test_si_no_lee_las_analiticas_avisa_y_no_levanta(self):
        s = SesionFalsa(filas=Resp(403, {"code": 29, "message": "trial cannot read"}))
        r, log = self._sondear(s)
        self.assertEqual(r, [])
        self.assertIn("NO hay que activarla", log)

    def test_sin_credencial_no_consulta_nada(self):
        s = SesionFalsa()
        with entorno(), mock.patch("requests.Session", return_value=s):
            self.assertEqual(M._pinterest_sondear_inactivas(self.Loader([dict(cuenta())])), [])
        self.assertEqual((s.posts, s.gets), ([], []))


class TestLaHistoria(Base):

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

    def _correr(self, marca=None):
        loader = self.Loader(marca)
        with entorno(**CREDENCIAL), \
                mock.patch.object(M, "_gasto_pinterest", return_value=([], [])) as gp, \
                mock.patch.object(M, "upsert", return_value=0):
            r = M._rellenar_historia_pinterest(loader, catalogo(cuenta()), HOY)
        return r, loader, gp

    def test_no_baja_de_los_90_dias(self):
        piso = HOY - timedelta(days=89)
        r, _, _ = self._correr(marca=piso + timedelta(days=10))
        self.assertEqual(r[0], piso)
        r, _, gp = self._correr(marca=piso)
        self.assertIsNone(r)
        gp.assert_not_called()

    def test_la_marca_es_propia_de_pinterest(self):
        _, loader, _ = self._correr()
        self.assertTrue(loader.marcas[0][0].startswith("marketing_pinterest_historia:"))


class TestLaAtribucion(unittest.TestCase):

    def test_un_utm_de_pago_de_pinterest_es_pinterest(self):
        visita = {"utmParameters": {"source": "pinterest", "medium": "paid_social"}}
        self.assertEqual(M._shopify_canal_pagado(visita), "Pinterest")

    def test_el_organico_de_pinterest_no_se_atribuye(self):
        visita = {"source": "pinterest", "referrerUrl": "https://pinterest.com/pin/1?epik=x"}
        self.assertIsNone(M._shopify_canal_pagado(visita))


if __name__ == "__main__":
    unittest.main()
