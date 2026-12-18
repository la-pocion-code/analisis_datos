"""
Carga los datos de la hoja de MARKETING de la intranet.

    python cargar_marketing.py                       # ventana movil de 7 dias
    python cargar_marketing.py --desde 2026-01-01    # backfill
    python cargar_marketing.py --solo-trm            # solo la tasa de cambio
    python cargar_marketing.py --solo-gasto          # depurar Supermetrics
    python cargar_marketing.py --solo-shopify --seco # depurar Shopify sin escribir
    python cargar_marketing.py --seco                # no escribe, solo informa

Escribe en las tablas de aterrizaje de `sql/marts/31_marketing_dashboards.sql`
(`bi_trm_dia`, `bi_marketing_gasto_dia`, `bi_marketing_web_dia`,
`bi_marketing_atribucion_dia`). Las MV que lee la intranet se refrescan aparte,
con `refrescar_mv_dashboards.py`.

⚠⚠ ESTADO (2026-08-12): FUNCIONAN LA TRM, EL GASTO PUBLICITARIO Y SHOPIFY
`gasto_publicidad` esta **implementado y probado contra la API real** (2026-08-05):
Meta, Google Ads y TikTok por la Query API de Supermetrics. Medido ese dia, 1.296
filas desde 2026-01-01.

`web_shopify` y la mitad de Shopify de `atribucion` estan **implementados contra la
Admin API GraphQL, y SIN PROBAR contra la API real**: no habia tokens el dia que se
escribieron. ⚠⚠ No confundir «implementado» con «probado»: la distincion es
exactamente la que costo una sesion cuando «escrito» se leyo como «implementado».
Lo que falta para probarlo es una credencial por tienda (desde 2026, client ID +
secret de una app del Dev Dashboard; ver `_shopify_token`) — el runbook esta en
`marketing-contrato.md` §0 Fase A, paso A5.

GA4 y Search Console **siguen siendo esqueletos**: tienen su firma, comprueban su
credencial y devuelven vacio, pero **no hay codigo que llame a esas APIs**.

Consecuencia mientras GA4 siga asi: la hoja tendra inversion y venta, pero no
sesiones ni usuarios, y el embudo de trafico saldra `null` **con su razon**.

⚠ Dos huecos que NO son de codigo y hay que resolver fuera (medidos el 2026-08-05):
  · **RD/Meta responde HTTP 500**: esa cuenta no esta como «prioritised account»
    en la suscripcion de Supermetrics. Se arregla en hub.supermetrics.com, no aqui.
  · **EC/Meta carga 0 filas**, y es correcto: su `filtro` limita a campanas
    `OUTCOME_SALES` y en 2026 Ecuador solo ha corrido `OUTCOME_AWARENESS`. Hay
    gasto real que el filtro excluye a proposito — el artefacto hace lo mismo.

⚠ EL DIA EN CURSO NO SE CARGA. Las cuatro fuentes lo entregan incompleto y un dia
a medias hunde el promedio. Es tambien lo que hacia el artefacto de Cowork, y la
intranet cuenta con ello: su calculo del ritmo divide entre DIAS CON DATO.

⚠ VENTANA MOVIL DE 7 DIAS. Las plataformas de anuncios corrigen el gasto de dias
ya cerrados; el UPSERT por clave compuesta lo absorbe sin duplicar.

⚠ AQUI NO SE CONVIERTE MONEDA. El gasto se guarda en la moneda de la CUENTA y la
conversion la hace `mv_marketing_gasto_dia` con la TRM vigente de cada dia. El
artefacto tenia la tasa cableada a 4.000 en una casilla de texto; la real del
2026-08-03 es 3.144,14, o sea que **subestimaba la inversion de Ecuador un 21 % e
inflaba su ROAS un 27 %**. Guardando la moneda nativa, corregir la TRM corrige el
historico entero en el siguiente refresco.
"""
import argparse
import logging
import os
import sys
from datetime import date, timedelta

import pandas as pd

sys.path.insert(0, ".")
from classes.db_loader import DBLoader
from etl_dw_marts import upsert

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s - %(levelname)s - %(message)s")

SCHEMA = "marts"
DIAS_VENTANA = 7

# Serie oficial de la TRM (Banco de la Republica via datos.gov.co). Publica
# VIGENCIAS, no dias: la tasa del viernes rige hasta el domingo.
URL_TRM = "https://www.datos.gov.co/resource/32sa-8pi3.csv"


# ── Utilidades ────────────────────────────────────────────────────────────────

def _ventana(desde: str | None, hasta: str | None = None) -> tuple[date, date]:
    """
    Rango a cargar. Termina AYER: el dia en curso llega incompleto de las cuatro
    fuentes y contamina el promedio.

    `hasta` solo sirve para ACORTAR (la carga historica por tramos): nunca pasa de
    ayer, se pida lo que se pida.
    """
    ayer = date.today() - timedelta(days=1)
    fin = min(date.fromisoformat(hasta), ayer) if hasta else ayer
    if desde:
        return date.fromisoformat(desde), fin
    return fin - timedelta(days=DIAS_VENTANA - 1), fin


def _config(loader) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Los paises activos y sus cuentas de publicidad, desde la propia base."""
    paises = loader.consultar(
        "SELECT pais, nombre, moneda_reporte, timezone, shopify_shop, "
        "       ga4_property_id, gsc_site_url "
        "FROM marts.bi_marketing_pais WHERE activo ORDER BY orden")
    cuentas = loader.consultar(
        "SELECT pais, plataforma, cuenta_id, moneda_nativa, ds_id, filtro, ajustes "
        "FROM marts.bi_marketing_cuenta WHERE activo ORDER BY pais, plataforma")
    return (paises if paises is not None else pd.DataFrame(),
            cuentas if cuentas is not None else pd.DataFrame())


def _dato(valor):
    """El valor de una celda opcional de la semilla, o None si viene vacia.

    ⚠⚠ Un NULL NO llega siempre como None. Con pandas 2.x (el de local) una columna de
    texto con huecos queda `object` y el hueco es None; con pandas 3 (el que instala
    Railway, porque requirements.txt pide `pandas>=2.0.0` sin tope) se infiere `str` y el
    hueco es NaN — que es VERDADERO. El 2026-10-21 eso tumbaba 7 de 8 cuentas sin que el
    cron fallara: a TikTok se le mandaba `filter="nan"` (HTTP 400 FILTER_STRING_INVALID) y
    `json.loads(NaN)` saltaba la cuenta por «ajustes no es JSON valido». En local no se
    reproducia. Por eso se comprueba con `pd.isna` y no con la verdad del valor."""
    if valor is None or isinstance(valor, (dict, list)):
        return valor
    if pd.isna(valor):
        return None
    if isinstance(valor, str) and not valor.strip():
        return None
    return valor


def _falta(*variables) -> list:
    """Cuales de estas variables de entorno no estan puestas."""
    return [v for v in variables if not os.getenv(v)]


# ── TRM — la unica fuente que funciona hoy ────────────────────────────────────

def trm(desde: date, hasta: date) -> pd.DataFrame:
    """
    La TRM diaria, con las vigencias ya expandidas a un registro por dia.

    ⚠ La expansion no es cosmetica: la serie publica «del viernes al domingo» en
    una sola fila, y la MV hace un join por fecha. Sin expandir, el gasto del
    sabado se quedaria sin tasa.

    Se pide con margen hacia atras porque la vigencia que cubre `desde` puede
    haber empezado dias antes.
    """
    import requests

    margen = (desde - timedelta(days=10)).isoformat()
    url = (f"{URL_TRM}?$limit=50000&$where=vigenciahasta%20%3E=%20'{margen}'"
           f"&$order=vigenciadesde")
    r = requests.get(url, timeout=60)
    r.raise_for_status()

    import io
    df = pd.read_csv(io.StringIO(r.text))
    if df.empty:
        return pd.DataFrame()

    df["vigenciadesde"] = pd.to_datetime(df["vigenciadesde"]).dt.date
    df["vigenciahasta"] = pd.to_datetime(df["vigenciahasta"]).dt.date

    filas = []
    for _, v in df.iterrows():
        d = max(v["vigenciadesde"], desde - timedelta(days=10))
        fin = min(v["vigenciahasta"], hasta)
        while d <= fin:
            filas.append({
                "fecha": d,
                # ⚠ Sentido: cuantos COP vale UN USD. La MV divide o multiplica
                # segun de que moneda a cual convierta.
                "moneda_origen": "USD",
                "moneda_destino": "COP",
                "tasa": float(v["valor"]),
                "fuente": "datos.gov.co/32sa-8pi3",
            })
            d += timedelta(days=1)
    return pd.DataFrame(filas)


# ── Gasto publicitario, via la Query API de Supermetrics ──────────────────────

#: La API de Supermetrics. ⚠ Es la de plan **Enterprise**: con una clave de otro
#: nivel responde 401/403, y eso se propaga como error en vez de como «no hubo
#: gasto» (ver `ErrorSupermetrics`).
SM_BASE = "https://api.supermetrics.com/enterprise/v2/query"
#: Cada cuanto se le pide el gasto. La carga corre cada hora, pero el gasto de
#: ayer no cambia de hora en hora, y Supermetrics cobra por FILA: pedir la ventana
#: de 7 dias de 8 cuentas 24 veces al dia agoto la cuota mensual en noviembre de
#: 2026 (HTTP 429 API_ROW_QUOTA_EXCEEDED) y dejo la hoja sin inversion una semana.
SM_CADA_HORAS = 6
MODELO_SM = "marketing_gasto_supermetrics"
SM_ESPERA_S = 5          # entre sondeos
SM_MAX_SONDEOS = 60      # 5 min por cuenta; una consulta de 7 dias tarda segundos

#: Los campos que pide cada plataforma, EN ORDEN: fecha, gasto, compras, valor,
#: roas. Salen del artefacto de Cowork, que es lo que produce las cifras que
#: marketing usa hoy.
#:
#: ⚠⚠ LA RESPUESTA NO VIENE CON ESTAS CLAVES, VIENE CON ETIQUETAS HUMANAS. Se pide
#: `cost` y vuelve `Cost`; se pide `date` y vuelve `Date`; se pide
#: `ConversionValue` y vuelve `Total conversion value`. Por eso el mapeo es
#: **POSICIONAL** y no por nombre — ver `_filas_a_gasto`. Mapear por nombre es lo
#: que tuvo esta carga en cero: con `date` en minuscula ninguna fila de Google ni
#: de TikTok casaba y se descartaban todas, y en Meta la fecha coincidia de
#: casualidad pero `cost` no, asi que el gasto entraba en NULL. Medido el
#: 2026-08-05.
#:
#: Etiquetas que devolvio la API ese dia, por si hay que depurar:
#:   FA  -> Date · Cost · Website purchases · Website purchases conversion value ·
#:          Website purchase ROAS (return on advertising spend)
#:   AW  -> Date · Cost · Conversions · Total conversion value ·
#:          Return on ad spend (ROAS)
#:   TIK -> Date · Cost · Complete payment events · Total complete payment value ·
#:          Complete payment ROAS
#:
#: ⚠ `total_complete_payment_rate` de TikTok **no es una tasa** pese al nombre:
#: devuelve «Total complete payment value», el importe. Comprobado, no suponer.
CAMPOS_GASTO = {
    "FA": ["Date", "cost", "offsite_conversions_fb_pixel_purchase",
           "offsite_conversion_value_fb_pixel_purchase", "website_purchase_roas"],
    "AW": ["date", "cost", "Conversions", "ConversionValue", "ROAS"],
    "TIK": ["date", "cost", "complete_payment", "total_complete_payment_rate",
            "complete_payment_roas"],
}


class ErrorGasto(RuntimeError):
    """Fallo al traer el gasto publicitario, venga de la fuente que venga."""


class ErrorSupermetrics(ErrorGasto):
    """
    Fallo de la API, distinto de «esa cuenta no gasto nada esos dias».

    ⚠⚠ Existe porque confundir las dos cosas es justo lo que dejo esta carga
    muerta y en verde: el esqueleto devolvia un DataFrame vacio ante cualquier
    problema, asi que un 401 por plan equivocado se veia igual que un dia sin
    inversion. Un vacio legitimo se informa; un error se levanta.
    """


def _sm_pedir(sesion, ruta: str, params: dict) -> dict:
    """Una llamada a la API. Traduce cualquier problema a `ErrorSupermetrics`."""
    r = sesion.get(f"{SM_BASE}/{ruta}", params=params, timeout=120)
    if r.status_code >= 400:
        # El cuerpo lleva el motivo real (clave invalida, cuenta sin permiso,
        # campo inexistente). Sin el, depurar esto a ciegas es imposible.
        raise ErrorSupermetrics(
            f"{ruta}: HTTP {r.status_code} - {r.text[:400]}")
    try:
        return r.json()
    except ValueError as exc:
        raise ErrorSupermetrics(f"{ruta}: respuesta no es JSON - {r.text[:200]}") from exc


def _sm_filas(payload: dict) -> list[dict]:
    """
    Las filas de una respuesta, venga como lista de listas o de diccionarios.

    Supermetrics devuelve `data` como matriz con la PRIMERA FILA de encabezados.
    Se admiten las dos formas porque el formato depende de ajustes de la cuenta y
    equivocarse aqui daria cero filas sin ningun error.
    """
    datos = (payload or {}).get("data")
    if not datos:
        return []
    if isinstance(datos, dict):                       # {"data": {"rows": [...]}}
        datos = datos.get("rows") or []
    if not datos:
        return []
    if isinstance(datos[0], dict):
        return datos
    cabecera = [str(c) for c in datos[0]]
    return [dict(zip(cabecera, fila)) for fila in datos[1:]]


def _sm_consultar(sesion, api_key: str, params: dict) -> list[dict]:
    """
    Envia una consulta y devuelve sus filas, sondeando si va en asincrono.

    Se pide en **sincrono** primero (`sync_timeout` alto): una ventana de 7 dias
    de una cuenta tarda segundos, y el ida y vuelta asincrono solo anade puntos
    de fallo. Si la API decide encolarla igualmente (202 + `schedule_id`), se
    sondea `status` hasta que termine.
    """
    import time

    payload = _sm_pedir(sesion, "data/json", {**params, "api_key": api_key})

    meta = payload.get("meta") or {}
    schedule_id = meta.get("schedule_id") or payload.get("schedule_id")
    estado = str(meta.get("status_code") or payload.get("status_code") or "").upper()

    # Ya vinieron los datos: nada que sondear.
    if not schedule_id or _sm_filas(payload):
        return _sm_filas(payload)

    for _ in range(SM_MAX_SONDEOS):
        if estado in ("SUCCESS", "COMPLETED", "DONE"):
            break
        if estado in ("FAILURE", "FAILED", "ERROR", "CANCELLED"):
            raise ErrorSupermetrics(f"la consulta termino en {estado}: "
                                    f"{str(payload)[:400]}")
        time.sleep(SM_ESPERA_S)
        payload = _sm_pedir(sesion, "status",
                            {"api_key": api_key, "schedule_id": schedule_id})
        meta = payload.get("meta") or {}
        estado = str(meta.get("status_code") or payload.get("status_code") or "").upper()
        if _sm_filas(payload):
            return _sm_filas(payload)
    else:
        raise ErrorSupermetrics(
            f"la consulta sigue en {estado or 'estado desconocido'} tras "
            f"{SM_MAX_SONDEOS * SM_ESPERA_S}s (schedule_id={schedule_id})")

    return _sm_filas(_sm_pedir(sesion, "results",
                               {"api_key": api_key, "schedule_id": schedule_id}))


def _num(valor):
    """Un numero, o None. Nunca 0 por defecto: un cero inventado es un dato falso."""
    if valor in (None, "", "-"):
        return None
    try:
        return float(str(valor).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _filas_a_gasto(crudas: list[dict], cuenta, etiqueta: str) -> list[dict]:
    """
    Traduce las filas de la API a las columnas de `bi_marketing_gasto_dia`.

    ⚠⚠ POR POSICION, no por nombre: la API responde con etiquetas humanas
    (`Cost`, `Total conversion value`…) y no con los codigos que se le piden.
    Se pide UNA dimension (la fecha) y CUATRO metricas, y Supermetrics devuelve
    las dimensiones primero y luego las metricas en el orden pedido, asi que la
    posicion es estable.

    ⚠ Y por eso hay guardian: si la respuesta no trae exactamente 5 columnas o la
    primera no es una fecha, se levanta en vez de rellenar con None. Un mapeo
    silenciosamente desalineado produciria gasto en la columna de compras — un
    numero creible y falso, que es peor que no cargar nada.
    """
    filas = []
    for r in crudas:
        valores = list(r.values())
        if len(valores) != 5:
            raise ErrorSupermetrics(
                f"{etiqueta}: se pidieron 5 campos y la respuesta trae "
                f"{len(valores)} ({list(r.keys())}). El mapeo posicional no es "
                f"fiable asi: revisa `CAMPOS_GASTO`.")
        try:
            fecha = pd.to_datetime(valores[0]).date()
        except (TypeError, ValueError) as exc:
            raise ErrorSupermetrics(
                f"{etiqueta}: la primera columna deberia ser la fecha y vino "
                f"{valores[0]!r} (claves: {list(r.keys())}).") from exc

        filas.append({
            "fecha": fecha,
            "pais": cuenta["pais"],
            "plataforma": cuenta["plataforma"],
            "gasto_nativo": _num(valores[1]),
            "moneda_nativa": cuenta["moneda_nativa"],
            "compras_auto": _num(valores[2]),
            "valor_compras_auto": _num(valores[3]),
            "roas_auto": _num(valores[4]),
        })
    return filas


def _gasto_supermetrics(cuentas: pd.DataFrame, desde: date,
                        hasta: date) -> tuple[list, list]:
    """
    Gasto, compras y ROAS auto-reportado via la Query API de Supermetrics.
    Devuelve `(filas, errores)`; quien decide que hacer con los errores es
    `gasto_publicidad`.

    Una consulta por cuenta. Se hacen por separado y no en una sola porque cada
    `ds_id` tiene su propio juego de campos y su propio filtro.

    ⚠ `filtro` y `ajustes` de `bi_marketing_cuenta` se pasan TAL CUAL. Sin ellos
    las cifras no cuadran con las que marketing usa hoy: Colombia limita Google a
    Search y Performance Max, y Ecuador y Rep. Dominicana limitan Meta a las
    campanas de conversion.

    ⚠⚠ El gasto se guarda en `moneda_nativa`, SIN convertir (ver la cabecera del
    modulo). La conversion la hace `mv_marketing_gasto_dia` con la TRM del dia, y
    es lo que evita repetir el error de la tasa cableada a 4.000.

    ⚠ Un fallo de UNA cuenta no tumba las demas: se registra y se sigue. Pero si
    fallan TODAS se levanta, porque eso no es «no hubo gasto», es que la API o la
    credencial no sirven — y devolver vacio ahi es como nacio este problema.
    """
    if cuentas.empty:
        return [], []
    faltan = _falta("SUPERMETRICS_API_KEY")
    if faltan:
        logging.warning(
            "  [aviso] gasto publicitario: falta %s. Se omiten las %d cuentas de "
            "Supermetrics; el resto de la carga sigue.", ", ".join(faltan),
            len(cuentas))
        return [], []

    import json

    import requests

    api_key = os.getenv("SUPERMETRICS_API_KEY")
    team_id = os.getenv("SUPERMETRICS_TEAM_ID")
    sesion = requests.Session()

    filas, errores = [], []
    for _, c in cuentas.iterrows():
        etiqueta = f"{c['pais']}/{c['plataforma']}"
        campos = CAMPOS_GASTO.get(c["ds_id"])
        if not campos:
            errores.append(f"{etiqueta}: ds_id '{c['ds_id']}' sin mapa de campos")
            continue

        params = {
            "ds_id": c["ds_id"],
            "ds_accounts": c["cuenta_id"],
            "start_date": desde.isoformat(),
            "end_date": hasta.isoformat(),
            # ⚠ EL ORDEN ES EL CONTRATO: la fecha primero y las cuatro metricas
            # despues, porque el mapeo de la respuesta es posicional.
            "fields": ",".join(campos),
            "max_rows": 100000,
            # Sincrono: una ventana de 7 dias tarda segundos.
            "sync_timeout": 300,
        }
        if team_id:
            params["team_id"] = team_id
        filtro, ajustes = _dato(c.get("filtro")), _dato(c.get("ajustes"))
        if filtro is not None:
            params["filter"] = filtro
        if ajustes is not None:
            # `ajustes` es JSON en la semilla (`asset_level`, `report_type`) y sus
            # claves son parametros de la API: se expanden, no se mandan como blob.
            try:
                extra = ajustes if isinstance(ajustes, dict) else json.loads(ajustes)
                params.update(extra)
            except (TypeError, ValueError):
                errores.append(f"{etiqueta}: `ajustes` no es JSON valido")
                continue

        try:
            nuevas = _filas_a_gasto(_sm_consultar(sesion, api_key, params),
                                    c, etiqueta)
        except ErrorSupermetrics as exc:
            logging.error("  [ERROR] %s: %s", etiqueta, exc)
            errores.append(f"{etiqueta}: {exc}")
            continue

        filas.extend(nuevas)
        # El conteo y el gasto por cuenta son lo unico que delata un `filtro` que
        # dejo una cuenta en cero sin que la API se queje — le paso justo a
        # EC/Meta, cuyo filtro de campanas de conversion excluye TODO su gasto.
        total = sum(f["gasto_nativo"] or 0 for f in nuevas)
        logging.info("  %-12s %4d filas  %15.2f %s", etiqueta, len(nuevas),
                     total, c["moneda_nativa"])
        if nuevas and not total:
            logging.warning("      [aviso] %s trae filas pero gasto 0. Si tiene "
                            "`filtro`, puede estar excluyendo todo.", etiqueta)

    return filas, errores


# ── Gasto de Meta, DIRECTO por la Marketing API ───────────────────────────────

#: Version de la Marketing API. PINEADA: Meta retira cada version al cabo de ~1
#: ano, y una retirada rompe la carga sin que nadie haya tocado nada. v25.0 salio
#: el 2026-02-18 (confirmado en el changelog el 2026-12-03). Se puede subir sin
#: desplegar con `META_API_VERSION`.
META_API_VERSION = "v25.0"
META_BASE = "https://graph.facebook.com"

#: La compra que cuenta. Es la MISMA que se le pedia a Supermetrics
#: (`offsite_conversions_fb_pixel_purchase` -> «Website purchases»): las compras
#: del pixel en la web. `purchase` a secas suma ademas las de la app y las de
#: tienda fisica, y daria otro numero con el mismo nombre.
META_COMPRA = "offsite_conversion.fb_pixel_purchase"

META_PAGINA = 500
META_MAX_PAGINAS = 200


class ErrorMeta(ErrorGasto):
    """Fallo de la Marketing API. Su mensaje nunca lleva el token."""


def _meta_objetivos(filtro) -> set | None:
    """
    Los objetivos de campana que deja pasar el `filtro` del catalogo, o None si la
    cuenta no filtra.

    El catalogo guarda el filtro en la sintaxis de Supermetrics
    (`campaignobjective == 'OUTCOME_SALES'`), que es la unica forma que se usa hoy.
    ⚠⚠ Un filtro que NO se entiende LEVANTA: ignorarlo cargaria toda la inversion de
    la cuenta bajo el rotulo de «solo campanas de venta», un numero mas grande y
    perfectamente creible.
    """
    import re

    filtro = _dato(filtro)
    if filtro is None:
        return None
    partes = [p.strip() for p in re.split(r"\s+OR\s+|\|\|", str(filtro))]
    objetivos = set()
    for parte in partes:
        m = re.fullmatch(r"campaignobjective\s*==\s*'([A-Z_]+)'", parte)
        if not m:
            raise ErrorMeta(f"no se entiende el filtro {filtro!r}: solo se sabe "
                            f"traducir `campaignobjective == '...'`.")
        objetivos.add(m.group(1))
    return objetivos


def _meta_pedir(sesion, url: str, params: dict | None, token: str) -> dict:
    """
    Una llamada a la Graph API.

    ⚠⚠ El token va en la CABECERA y no en la URL: asi los enlaces `paging.next` que
    devuelve la API no lo llevan dentro, y un log o un traceback no pueden
    volcarlo. (Con `access_token=` en la consulta, Meta lo repite en cada `next`.)
    """
    r = sesion.get(url, params=params, timeout=120,
                   headers={"Authorization": f"Bearer {token}"})
    try:
        cuerpo = r.json()
    except ValueError:
        raise ErrorMeta(f"HTTP {r.status_code}: la respuesta no es JSON") from None
    error = cuerpo.get("error") if isinstance(cuerpo, dict) else None
    if r.status_code >= 400 or error:
        error = error or {}
        # `message` lo escribe Meta y dice el motivo real (token caducado, sin
        # permiso sobre la cuenta, campo retirado). Se tapa el token por si acaso.
        mensaje = str(error.get("message") or "")[:300].replace(token, "***")
        raise ErrorMeta(f"HTTP {r.status_code} (codigo {error.get('code')}, "
                        f"{error.get('type')}): {mensaje}")
    return cuerpo


def _meta_insights(sesion, token: str, cuenta_id: str, desde: date,
                   hasta: date) -> list[dict]:
    """
    Las filas diarias de una cuenta, **a nivel de campana**.

    ⚠ A nivel de campana y no de cuenta para poder filtrar por objetivo en Python
    (`_meta_objetivos`): asi el filtro es el mismo codigo con o sin el, y no depende
    de que la API acepte filtrar por un campo que su documentacion no garantiza.
    """
    import json

    version = os.getenv("META_API_VERSION") or META_API_VERSION
    url = f"{META_BASE}/{version}/{cuenta_id}/insights"
    params = {
        "level": "campaign",
        "time_increment": 1,
        "time_range": json.dumps({"since": desde.isoformat(),
                                  "until": hasta.isoformat()}),
        "fields": "campaign_id,objective,account_currency,spend,actions,action_values",
        "limit": META_PAGINA,
    }
    filas = []
    for _ in range(META_MAX_PAGINAS):
        cuerpo = _meta_pedir(sesion, url, params, token)
        filas.extend(cuerpo.get("data") or [])
        siguiente = (cuerpo.get("paging") or {}).get("next")
        if not siguiente:
            return filas
        url, params = siguiente, None       # `next` ya trae toda la consulta
    raise ErrorMeta(f"{cuenta_id}: mas de {META_MAX_PAGINAS} paginas; algo va mal.")


def _meta_accion(lista, tipo: str = META_COMPRA):
    """El valor de una accion concreta dentro de `actions`/`action_values`."""
    for a in lista or []:
        if a.get("action_type") == tipo:
            return _num(a.get("value"))
    return None


def _meta_a_gasto(crudas: list[dict], cuenta, etiqueta: str) -> list[dict]:
    """
    Agrega las filas de campana a un registro por dia, con las columnas de
    `bi_marketing_gasto_dia`.

    ⚠⚠ **La moneda se coteja contra el catalogo.** `spend` viene en la moneda de la
    cuenta, y el catalogo dice cual es para poder convertirla. Si no coinciden, el
    gasto se convertiria con la tasa equivocada (o no se convertiria) sin ningun
    error — la misma trampa que la tienda de Rep. Dominicana en DOP. Se aborta.
    """
    objetivos = _meta_objetivos(cuenta.get("filtro"))
    monedas = {r.get("account_currency") for r in crudas} - {None}
    if monedas and monedas != {cuenta["moneda_nativa"]}:
        raise ErrorMeta(
            f"{etiqueta}: la cuenta factura en {', '.join(sorted(monedas))} y el "
            f"catalogo (bi_marketing_cuenta.moneda_nativa) dice "
            f"{cuenta['moneda_nativa']}. Corrige el catalogo antes de cargar.")

    por_dia = {}
    for r in crudas:
        if objetivos is not None and r.get("objective") not in objetivos:
            continue
        fecha = pd.to_datetime(r.get("date_start")).date()
        acc = por_dia.setdefault(fecha, {"gasto": 0.0, "compras": None, "valor": None})
        acc["gasto"] += _num(r.get("spend")) or 0.0
        for clave, campo in (("compras", "actions"), ("valor", "action_values")):
            v = _meta_accion(r.get(campo))
            if v is not None:
                acc[clave] = (acc[clave] or 0.0) + v

    return [{
        "fecha": fecha,
        "pais": cuenta["pais"],
        "plataforma": cuenta["plataforma"],
        "gasto_nativo": v["gasto"],
        "moneda_nativa": cuenta["moneda_nativa"],
        "compras_auto": v["compras"],
        "valor_compras_auto": v["valor"],
        "roas_auto": (v["valor"] / v["gasto"]
                      if v["valor"] is not None and v["gasto"] else None),
    } for fecha, v in sorted(por_dia.items())]


def _gasto_meta(cuentas: pd.DataFrame, desde: date, hasta: date) -> tuple[list, list]:
    """
    El gasto de las cuentas de Meta, directo por la Marketing API. Devuelve
    `(filas, errores)`, igual que `_gasto_supermetrics`.

    Existe porque por Supermetrics Meta tenia dos techos que no eran de Meta: el
    plan solo admite 3 cuentas de Facebook Ads «priorizadas» (Rep. Dominicana
    llevaba meses en HTTP 500) y una cuota mensual de filas que en noviembre de
    2026 se agoto y dejo a las ocho cuentas sin cargar.

    ⚠ Hace falta un token de **usuario de sistema** con `ads_read` (`META_TOKEN`).
    Uno personal caduca a los 60 dias y la carga moriria sola.
    """
    if cuentas.empty:
        return [], []
    import requests

    token = os.getenv("META_TOKEN")
    sesion = requests.Session()
    filas, errores = [], []
    for _, c in cuentas.iterrows():
        etiqueta = f"{c['pais']}/{c['plataforma']}"
        try:
            crudas = _meta_insights(sesion, token, c["cuenta_id"], desde, hasta)
            nuevas = _meta_a_gasto(crudas, c, etiqueta)
        except ErrorMeta as exc:
            logging.error("  [ERROR] %s (directo): %s", etiqueta, exc)
            errores.append(f"{etiqueta}: {exc}")
            continue
        filas.extend(nuevas)
        total = sum(f["gasto_nativo"] or 0 for f in nuevas)
        logging.info("  %-12s %4d dias  %15.2f %s  (Marketing API, %d filas de "
                     "campana)", etiqueta, len(nuevas), total, c["moneda_nativa"],
                     len(crudas))
        if crudas and not nuevas:
            logging.warning("      [aviso] %s: la cuenta tiene gasto pero su "
                            "`filtro` de objetivo lo excluye todo.", etiqueta)
    return filas, errores


def _meta_paridad(directas: list, supermetrics: list) -> list[str]:
    """
    Compara, cuenta a cuenta, lo que dijo la Marketing API con lo que dijo
    Supermetrics de los MISMOS dias. Devuelve las diferencias de mas del 1 %.

    Es el control que autoriza a apagar Supermetrics para Meta: mientras este modo
    este activo, las dos fuentes se piden en la misma corrida y el log dice si
    cuadran. Solo compara lo que las dos traen; una cuenta que Supermetrics no
    puede servir no tiene con que compararse.
    """
    def _por_cuenta(filas):
        salida = {}
        for f in filas:
            acc = salida.setdefault((f["pais"], f["plataforma"]), {"gasto": 0.0, "compras": 0.0})
            acc["gasto"] += f["gasto_nativo"] or 0.0
            acc["compras"] += f["compras_auto"] or 0.0
        return salida

    a, b = _por_cuenta(directas), _por_cuenta(supermetrics)
    diferencias = []
    for clave in sorted(set(a) & set(b)):
        for medida in ("gasto", "compras"):
            x, y = a[clave][medida], b[clave][medida]
            if max(abs(x), abs(y)) and abs(x - y) / max(abs(x), abs(y)) > 0.01:
                diferencias.append(f"{clave[0]}/{clave[1]} {medida}: directo "
                                   f"{x:.2f} vs Supermetrics {y:.2f}")
        logging.info("  paridad %s/%s: gasto %.2f (directo) vs %.2f (Supermetrics); "
                     "compras %.0f vs %.0f", clave[0], clave[1],
                     a[clave]["gasto"], b[clave]["gasto"],
                     a[clave]["compras"], b[clave]["compras"])
    return diferencias


# ── Gasto de Pinterest, DIRECTO por su API v5 ────────────────────────────────

PINTEREST_BASE = "https://api.pinterest.com/v5"

#: Las tres columnas que se piden. Son las mismas que el tracker de marketing le
#: pedia a Supermetrics (`cost`, `total_web_checkout`, `total_web_checkout_value`):
#: el gasto y los checkouts WEB del tag de Pinterest en la tienda, con su valor.
#: Nombres del enum `ReportingColumnSync` de la especificacion OpenAPI oficial
#: (pinterest/api-description, leida el 2026-12-18).
#: ⚠ «MICRO_DOLLAR» NO quiere decir dolares: la especificacion dice que vienen en
#: micro-unidades de la moneda del anunciante. Por eso se coteja la moneda.
PINTEREST_COL_GASTO = "SPEND_IN_MICRO_DOLLAR"
PINTEREST_COL_COMPRAS = "TOTAL_WEB_CHECKOUT"
PINTEREST_COL_VALOR = "TOTAL_WEB_CHECKOUT_VALUE_IN_MICRO_DOLLAR"

#: El endpoint sincrono de analiticas no da mas de 90 dias hacia atras (en UTC).
#: Se deja un dia de margen. Lo anterior solo sale por los informes asincronos.
PINTEREST_DIAS_ATRAS = 89

_PINTEREST_TOKEN: dict = {}


class ErrorPinterest(ErrorGasto):
    """Fallo de la API de Pinterest. Su mensaje nunca lleva el secreto ni el token."""


def _pinterest_credencial() -> tuple:
    return os.getenv("PINTEREST_APP_ID"), os.getenv("PINTEREST_APP_SECRET")


def _pinterest_token(sesion) -> str:
    """
    Un token de la app por «client credentials», cacheado en el proceso.

    ⚠⚠ **No hay OAuth con persona ni refresh token, y es a proposito.** El flujo
    normal de Pinterest da un refresh token que caduca a los 60 dias y se renueva en
    cada uso: no podria vivir en una variable de Railway. «Client credentials» da un
    token de 30 dias a partir del ID y el secreto de la app, como el canje de
    Shopify, y la especificacion lo admite en las dos operaciones que se usan aqui
    (`ad_accounts/get` y `ad_account/analytics`, scope `ads:read`). Condicion de
    Pinterest: la cuenta dueña de la app tiene que tener verificacion en dos pasos.
    """
    app_id, secreto = _pinterest_credencial()
    if _PINTEREST_TOKEN.get("app_id") == app_id and _PINTEREST_TOKEN.get("token"):
        return _PINTEREST_TOKEN["token"]
    r = sesion.post(f"{PINTEREST_BASE}/oauth/token", auth=(app_id, secreto),
                    data={"grant_type": "client_credentials", "scope": "ads:read"},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=60)
    # Primero se tapa y luego se recorta: al reves, medio secreto quedaria en el log.
    texto = (r.text or "").replace(secreto, "***")[:300]
    if r.status_code >= 400:
        pista = (" Pinterest exige verificacion en dos pasos en la cuenta dueña de la "
                 "app para este tipo de acceso." if r.status_code in (400, 401, 403)
                 else "")
        raise ErrorPinterest(f"canje del token: HTTP {r.status_code} - {texto}.{pista}")
    try:
        datos = r.json()
    except ValueError:
        raise ErrorPinterest(f"canje del token: la respuesta no es JSON: {texto}") from None
    token = datos.get("access_token")
    if not token:
        raise ErrorPinterest(f"canje del token: respondio sin `access_token`: {texto}")
    alcance = str(datos.get("scope") or "")
    if alcance and "ads:read" not in alcance:
        raise ErrorPinterest(f"el token no trae `ads:read` (trae: {alcance}). La app "
                             f"necesita acceso de lectura de anuncios.")
    _PINTEREST_TOKEN.update(app_id=app_id, token=token)
    logging.info("  Pinterest: token canjeado (client credentials).")
    return token


def _pinterest_pedir(sesion, token: str, ruta: str, params: dict | None = None):
    """Una llamada GET a la API. El token va en la cabecera, nunca en la URL."""
    r = sesion.get(f"{PINTEREST_BASE}{ruta}", params=params, timeout=120,
                   headers={"Authorization": f"Bearer {token}"})
    try:
        cuerpo = r.json()
    except ValueError:
        raise ErrorPinterest(f"{ruta}: HTTP {r.status_code}, la respuesta no es JSON") from None
    if r.status_code >= 400:
        cuerpo = cuerpo if isinstance(cuerpo, dict) else {}
        mensaje = str(cuerpo.get("message") or "")[:300].replace(token, "***")
        raise ErrorPinterest(f"{ruta}: HTTP {r.status_code} (codigo {cuerpo.get('code')}): "
                             f"{mensaje}")
    return cuerpo


def _micro(valor):
    """Micro-unidades a unidades, o None. Nunca 0 por defecto."""
    n = _num(valor)
    return None if n is None else n / 1_000_000


def _pinterest_a_gasto(crudas, cuenta, etiqueta: str) -> list[dict]:
    """
    Las filas diarias de la API a las columnas de `bi_marketing_gasto_dia`.

    ⚠ «Si una columna no tiene valor, puede no venir» (especificacion): una columna
    ausente es None, no 0 — un dia sin el dato no es un dia sin gasto.
    ⚠ Una fila sin `DATE` levanta: con `granularity=DAY` siempre viene, y sin ella el
    importe no se puede poner en ningun dia (sumarlo a otro inventaria un pico).
    """
    if not isinstance(crudas, list):
        raise ErrorPinterest(f"{etiqueta}: las analiticas no vinieron como lista "
                             f"({type(crudas).__name__}).")
    por_dia = {}
    for r in crudas:
        if not r.get("DATE"):
            raise ErrorPinterest(f"{etiqueta}: una fila de analiticas sin DATE "
                                 f"({sorted(r)[:6]}).")
        fecha = pd.to_datetime(r["DATE"]).date()
        acc = por_dia.setdefault(fecha, {"gasto": None, "compras": None, "valor": None})
        for clave, valor in (("gasto", _micro(r.get(PINTEREST_COL_GASTO))),
                             ("compras", _num(r.get(PINTEREST_COL_COMPRAS))),
                             ("valor", _micro(r.get(PINTEREST_COL_VALOR)))):
            if valor is not None:
                acc[clave] = (acc[clave] or 0.0) + valor
    return [{
        "fecha": fecha,
        "pais": cuenta["pais"],
        "plataforma": cuenta["plataforma"],
        "gasto_nativo": v["gasto"],
        "moneda_nativa": cuenta["moneda_nativa"],
        "compras_auto": v["compras"],
        "valor_compras_auto": v["valor"],
        "roas_auto": (v["valor"] / v["gasto"]
                      if v["valor"] is not None and v["gasto"] else None),
    } for fecha, v in sorted(por_dia.items())]


def _pinterest_moneda(sesion, token: str, cuenta, etiqueta: str) -> str | None:
    """La moneda de la cuenta publicitaria, cotejada contra el catalogo."""
    info = _pinterest_pedir(sesion, token, f"/ad_accounts/{cuenta['cuenta_id']}") or {}
    moneda = info.get("currency")
    if moneda and moneda != cuenta["moneda_nativa"]:
        raise ErrorPinterest(
            f"{etiqueta}: la cuenta factura en {moneda} y el catalogo "
            f"(bi_marketing_cuenta.moneda_nativa) dice {cuenta['moneda_nativa']}. "
            f"Corrige el catalogo antes de cargar.")
    return moneda


def _pinterest_analiticas(sesion, token: str, cuenta_id: str, desde: date,
                          hasta: date):
    return _pinterest_pedir(sesion, token, f"/ad_accounts/{cuenta_id}/analytics", {
        "start_date": desde.isoformat(),
        "end_date": hasta.isoformat(),
        "columns": ",".join([PINTEREST_COL_GASTO, PINTEREST_COL_COMPRAS,
                             PINTEREST_COL_VALOR]),
        "granularity": "DAY",
        # Los dias de la cuenta (Bogota), no los de UTC, que es el defecto: si no,
        # el gasto de la noche cae en el dia siguiente y los dias no cuadran.
        "reporting_timezone": "AD_ACCOUNT_TIME_ZONE",
    })


def _gasto_pinterest(cuentas: pd.DataFrame, desde: date, hasta: date,
                     hoy: date | None = None) -> tuple[list, list]:
    """
    El gasto de las cuentas de Pinterest, directo por su API. Devuelve `(filas,
    errores)`, igual que `_gasto_meta`.

    Hasta el 2026-12-18 Pinterest no estaba en el cargador: el tracker de marketing
    lo cargaba a mano en el navegador de quien lo usaba, y la hoja no lo tenia.

    ⚠ Sin credencial, cada cuenta ACTIVA cuenta como error, no como vacio: una
    plataforma activa sin filas se lee como «no se invirtio», que es falso.
    ⚠ El endpoint no da mas de 90 dias hacia atras: un `desde` anterior se recorta
    y se dice.
    """
    if cuentas.empty:
        return [], []
    app_id, secreto = _pinterest_credencial()
    if not (app_id and secreto):
        return [], [f"{c['pais']}/{c['plataforma']}: faltan PINTEREST_APP_ID y "
                    f"PINTEREST_APP_SECRET en el entorno" for _, c in cuentas.iterrows()]
    piso = (hoy or date.today()) - timedelta(days=PINTEREST_DIAS_ATRAS)
    if desde < piso:
        logging.info("  Pinterest: la API no da mas de 90 dias; se pide desde %s en "
                     "vez de %s.", piso, desde)
        desde = piso
    if desde > hasta:
        return [], []

    import requests

    sesion = requests.Session()
    try:
        token = _pinterest_token(sesion)
    except ErrorPinterest as exc:
        logging.error("  [ERROR] Pinterest: %s", exc)
        return [], [f"{c['pais']}/{c['plataforma']}: {exc}" for _, c in cuentas.iterrows()]

    filas, errores = [], []
    for _, c in cuentas.iterrows():
        etiqueta = f"{c['pais']}/{c['plataforma']}"
        try:
            _pinterest_moneda(sesion, token, c, etiqueta)
            nuevas = _pinterest_a_gasto(
                _pinterest_analiticas(sesion, token, c["cuenta_id"], desde, hasta),
                c, etiqueta)
        except ErrorPinterest as exc:
            logging.error("  [ERROR] %s: %s", etiqueta, exc)
            errores.append(f"{etiqueta}: {exc}")
            continue
        filas.extend(nuevas)
        total = sum(f["gasto_nativo"] or 0 for f in nuevas)
        logging.info("  %-12s %4d dias  %15.2f %s  (API de Pinterest)", etiqueta,
                     len(nuevas), total, c["moneda_nativa"])
    return filas, errores


def _pinterest_sondear_inactivas(loader) -> list[dict]:
    """
    Prueba la credencial contra las cuentas de Pinterest INACTIVAS y dice en el log
    si se pueden activar. No escribe nada.

    Mismo motivo que `_shopify_sondear_inactivos`: activar una cuenta cuya
    credencial no sirve la deja en la hoja como «sin inversion». Esto comprueba las
    dos cosas que pueden fallar sin que se vea en la pantalla de Pinterest: que el
    acceso Trial lea las analiticas de una cuenta real, y la moneda.
    """
    if not all(_pinterest_credencial()):
        return []
    df = loader.consultar(
        "SELECT pais, plataforma, cuenta_id, moneda_nativa "
        "FROM marts.bi_marketing_cuenta WHERE plataforma = 'Pinterest' AND NOT activo")
    if df is None or df.empty:
        return []

    import requests

    sesion = requests.Session()
    ayer = date.today() - timedelta(days=1)
    salida = []
    for _, c in df.iterrows():
        etiqueta = f"{c['pais']}/Pinterest (inactiva)"
        try:
            token = _pinterest_token(sesion)
            info = _pinterest_pedir(sesion, token, f"/ad_accounts/{c['cuenta_id']}") or {}
            filas = _pinterest_a_gasto(
                _pinterest_analiticas(sesion, token, c["cuenta_id"],
                                      ayer - timedelta(days=6), ayer), c, etiqueta)
        except ErrorPinterest as exc:
            logging.warning("  [aviso] %s: la credencial NO sirve todavia, asi que NO "
                            "hay que activarla: %s", etiqueta, exc)
            continue
        moneda = info.get("currency")
        gasto = sum(f["gasto_nativo"] or 0 for f in filas)
        salida.append({"pais": c["pais"], "cuenta_id": c["cuenta_id"],
                       "moneda": moneda, "dias": len(filas), "gasto": gasto})
        logging.info("  %s: la credencial funciona. Cuenta «%s», moneda %s (catalogo "
                     "%s); ultimos 7 dias: %d dias con fila, gasto %.2f.%s", etiqueta,
                     info.get("name"), moneda, c["moneda_nativa"], len(filas), gasto,
                     "" if moneda in (None, c["moneda_nativa"])
                     else " -> CORREGIR moneda_nativa antes de activarla")
    return salida


def gasto_publicidad(cuentas: pd.DataFrame, desde: date, hasta: date,
                     con_supermetrics: bool = True) -> pd.DataFrame:
    """
    Gasto, compras y ROAS auto-reportado de todas las cuentas del catalogo.

    Meta va DIRECTO por la Marketing API cuando hay `META_TOKEN`; el resto (Google
    Ads y TikTok), por Supermetrics. Tres modos, segun el entorno:

    · sin `META_TOKEN`             todo por Supermetrics, como hasta el 2026-12-03.
    · con `META_TOKEN`             Meta SOLO por la Marketing API: a Supermetrics
                                   ya no se le pide Meta.
    · con `META_COMPARAR=1` ademas a Supermetrics se le vuelve a pedir Meta para
                                   que el log diga si las dos vias cuadran
                                   (`_meta_paridad`) y como respaldo de la cuenta
                                   que falle directa.

    La paridad se vio el 2026-12-03 y fue EXACTA en Colombia (55.801.507 COP y 2.844
    compras por las dos vias). En Ecuador Supermetrics no traia nada y la via directa
    3.073.775 COP: el conector interactivo de Supermetrics, preguntado por campana,
    da exactamente esa suma en las campanas de venta. O sea que la consulta del
    cargador a Supermetrics, con su filtro de objetivo, devolvia vacio — y Ecuador
    salio sin inversion de Meta todo 2026. Por eso la comparacion ya no es el defecto.

    ⚠ Para volver atras basta quitar `META_TOKEN`: todo regresa a Supermetrics.

    `con_supermetrics=False` salta Supermetrics en esta corrida (se pide cada 6 h,
    no cada hora: ver `cargar`).

    ⚠ Un fallo de UNA cuenta no tumba las demas: se registra y se sigue. Pero si
    fallan TODAS se levanta, porque eso no es «no hubo gasto», es que la API o la
    credencial no sirven — y devolver vacio ahi es como nacio este problema.
    """
    if cuentas.empty:
        logging.warning("  [aviso] gasto publicitario: no hay cuentas activas en "
                        "marts.bi_marketing_cuenta.")
        return pd.DataFrame()

    es_meta = cuentas["plataforma"] == "Meta"
    # Pinterest va SIEMPRE directo: nunca se le pide a Supermetrics (su `ds_id`
    # no tiene mapa de campos y daria error en cada corrida).
    es_pinterest = cuentas["plataforma"] == "Pinterest"
    con_token = bool(os.getenv("META_TOKEN"))
    solo_directo = con_token and os.getenv("META_COMPARAR") != "1"
    if not con_token:
        # Solo se mira si EXISTE, nunca se imprime. El 2026-12-03 el token se puso y
        # la via directa no corrio: sin esta linea, el log no decia por que.
        otro = [v for v in ("META_ACCESS_TOKEN",) if os.getenv(v)]
        logging.info("  Meta: no hay META_TOKEN en el entorno de este servicio; Meta "
                     "va por Supermetrics.%s",
                     f" Hay {otro[0]}, pero el cargador NO la lee: tiene que "
                     f"llamarse META_TOKEN." if otro else "")

    directas, err_meta = ([], [])
    if con_token:
        directas, err_meta = _gasto_meta(cuentas[es_meta], desde, hasta)

    por_sm = cuentas[~es_meta & ~es_pinterest] if solo_directo else cuentas[~es_pinterest]
    if con_supermetrics:
        filas_sm, err_sm = _gasto_supermetrics(por_sm, desde, hasta)
    else:
        filas_sm, err_sm = [], []
        logging.info("  Supermetrics: ya se pidio hace menos de %d h; se salta.",
                     SM_CADA_HORAS)

    def _cuenta(f):
        return f["pais"], f["plataforma"]

    if not con_token:
        filas, errores = filas_sm, err_sm
    else:
        sm_meta = [f for f in filas_sm if f["plataforma"] == "Meta"]
        for d in _meta_paridad(directas, sm_meta):
            logging.warning("  [aviso] Meta NO cuadra entre las dos vias -> %s", d)
        # Manda la directa. De Supermetrics se queda lo que NO es Meta, y de Meta
        # solo la cuenta que la directa no pudo traer (respaldo).
        con_directa = {_cuenta(f) for f in directas}
        filas = directas + [f for f in filas_sm if _cuenta(f) not in con_directa]
        # Un error solo cuenta si la cuenta se quedo sin fila por NINGUNA via: que
        # Supermetrics no sirva a Rep. Dominicana deja de ser noticia el dia que
        # la directa la trae.
        con_fila = {_cuenta(f) for f in filas}
        errores = [e for e in err_meta + err_sm
                   if tuple(e.split(":")[0].split("/")) not in con_fila]

    filas_pin, err_pin = _gasto_pinterest(cuentas[es_pinterest], desde, hasta)
    filas = list(filas) + filas_pin
    errores = list(errores) + err_pin

    if errores and not filas:
        raise ErrorGasto(
            f"fallaron las {len(errores)} cuentas y no se trajo ni una fila. "
            f"Primer motivo -> {errores[0]}")
    if errores:
        logging.warning("  [aviso] %d de %d cuentas fallaron: %s",
                        len(errores), len(cuentas), "; ".join(errores[:3]))

    if not filas:
        if not con_token and not con_supermetrics and not es_pinterest.any():
            # No se le pregunto a nadie: no es un vacio, es que no tocaba.
            logging.info("  gasto publicitario: en esta corrida no se pidio nada "
                         "(Supermetrics va cada %d h y no hay META_TOKEN).",
                         SM_CADA_HORAS)
        else:
            logging.warning("  [aviso] gasto publicitario: la API respondio bien pero "
                            "no hay ni una fila en la ventana. Es un vacio legitimo.")
        return pd.DataFrame()

    df = pd.DataFrame(filas)
    # Una cuenta puede devolver el mismo dia partido en varias filas (moneda o
    # campana); la clave de la tabla es (fecha, pais, plataforma), asi que se
    # agrega aqui. Sin esto el UPSERT se quedaria con una fila arbitraria.
    df = (df.groupby(["fecha", "pais", "plataforma", "moneda_nativa"], as_index=False)
            .agg({"gasto_nativo": "sum", "compras_auto": "sum",
                  "valor_compras_auto": "sum", "roas_auto": "mean"}))
    return df


# ── Venta web, via la Admin API de Shopify ────────────────────────────────────

#: Version de la Admin API. ⚠ Va PINEADA a proposito: `latest` cambia solo cada
#: trimestre y un campo retirado rompe la carga sin que nadie haya tocado nada.
#: Shopify sostiene cada version 12 meses, asi que hay que subirla una vez al ano
#: — y la fecha limite de esta esta en el contrato, no aqui.
SHOPIFY_API_VERSION = "2026-07"

#: Tope de la conexion `orders`. 250 es el maximo que admite Shopify.
SHOPIFY_PAGINA = 250

#: Un pedido son pocos campos, pero un backfill de un ano son muchas paginas.
SHOPIFY_TIMEOUT = 120

#: Shopify limita por coste con un cubo que se rellena solo, asi que un
#: `THROTTLED` es lo NORMAL en un backfill y no un fallo: se espera y se repite.
SHOPIFY_MAX_ESPERAS = 8
SHOPIFY_ESPERA_S = 4


class ErrorShopify(RuntimeError):
    """
    Fallo de la Admin API, distinto de «esa tienda no vendio nada esos dias».

    La distincion es el motivo de que exista esta clase: devolver un DataFrame
    vacio ante un token invalido es como nacio el problema de esta hoja — un cron
    en verde, `ok=true` y cero filas.
    """


def _shopify_host(dominio: str) -> str:
    """El `*.myshopify.com` de una tienda, venga con o sin esquema y barra final."""
    return dominio.strip().replace("https://", "").replace("http://", "").strip("/")


def _shopify_url(dominio: str) -> str:
    """El endpoint GraphQL de una tienda. Acepta el dominio con o sin esquema."""
    return f"https://{_shopify_host(dominio)}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"


# ── Credenciales: token fijo (app vieja) o client credentials (Dev Dashboard) ──
#
# ⚠⚠ Desde el 1-ene-2026 Shopify NO deja crear apps propias desde el admin de la
# tienda («Desarrollar apps» → token fijo). Las que existian siguen valiendo, y por
# eso `SHOPIFY_TOKEN_{PAIS}` se sigue aceptando. Las nuevas se crean en el Dev
# Dashboard y NO dan un token: dan un client ID y un secret que se canjean por un
# token que CADUCA A LAS 24 H (`expires_in` = 86399, fijo). Pegar ese token en
# `SHOPIFY_TOKEN_*` funcionaria un dia y al siguiente daria 401 — y este cargador
# va envuelto en un try/except que solo escribe en el log, asi que NADIE se
# enteraria. Por eso aqui se canjea en CADA corrida y el token nunca se guarda en
# ningun sitio fuera de la memoria del proceso.
# Docs: shopify.dev/docs/apps/build/dev-dashboard/get-api-access-tokens

#: Un token canjeado se reutiliza dentro de la corrida (`web_shopify` y
#: `atribucion` recorren las mismas tiendas) y se renueva con este margen antes de
#: caducar. El proceso muere en cada tick, asi que en la practica es uno por tienda.
SHOPIFY_TOKEN_MARGEN_S = 300
_SHOPIFY_TOKENS: dict = {}
#: Los scopes que la TIENDA concedio en el canje, por la misma clave que el token.
#: Solo se usa para saber si hay `read_all_orders` (ver `_shopify_ve_toda_la_historia`).
_SHOPIFY_SCOPES: dict = {}

#: Sin `read_all_orders` Shopify solo devuelve los pedidos de los ultimos 60 dias, y
#: lo hace SIN error. Se deja margen: el corte es por instante, no por dia.
SHOPIFY_DIAS_SIN_HISTORIA = 58


class CredencialShopify:
    """Lo que hay en el entorno para una tienda. Nunca se imprime entera."""

    def __init__(self, token=None, client_id=None, client_secret=None):
        self.token = token or None
        self.client_id = client_id or None
        self.client_secret = client_secret or None

    @property
    def canjeable(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def completa(self) -> bool:
        return bool(self.token) or self.canjeable

    def __repr__(self):   # que un log o un traceback nunca vuelque el secreto
        return ("CredencialShopify(client_credentials)" if self.canjeable
                else "CredencialShopify(token_fijo)" if self.token
                else "CredencialShopify(vacia)")


def _shopify_token(sesion, dominio: str, cred: CredencialShopify, etiqueta: str) -> str:
    """
    El token con el que se llama a la Admin API.

    Con client ID + secret se canjea (y manda sobre un token fijo, si estan los dos:
    el canjeado no caduca a medias). Con solo el token fijo se usa tal cual.

    ⚠⚠ Un canje fallido LEVANTA `ErrorShopify`, no devuelve vacio: es el mismo
    criterio de toda esta fuente (un cron en verde con cero filas es el fallo que
    hay que hacer imposible). Y el mensaje nunca lleva el secreto.
    """
    import time as _time

    if not cred.canjeable:
        return cred.token

    host = _shopify_host(dominio)
    clave = (host, cred.client_id)
    guardado = _SHOPIFY_TOKENS.get(clave)
    if guardado and guardado[1] - SHOPIFY_TOKEN_MARGEN_S > _time.monotonic():
        return guardado[0]

    r = sesion.post(f"https://{host}/admin/oauth/access_token",
                    data={"grant_type": "client_credentials",
                          "client_id": cred.client_id,
                          "client_secret": cred.client_secret},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=SHOPIFY_TIMEOUT)
    # Primero se tapa y luego se recorta: al reves, un secreto partido por el
    # corte dejaria su mitad en el log.
    texto = (r.text or "").replace(cred.client_secret, "***")[:300]
    if r.status_code >= 400:
        if "shop_not_permitted" in texto:
            raise ErrorShopify(
                f"{etiqueta}: shop_not_permitted. La app del Dev Dashboard y la tienda "
                f"{host} no estan en la MISMA organizacion de Shopify: hay que crear la "
                f"app desde el admin de esa tienda (Configuracion > Apps > Desarrollar "
                f"apps > Build apps in Dev Dashboard).")
        raise ErrorShopify(
            f"{etiqueta}: el canje del client ID por un token dio HTTP "
            f"{r.status_code} - {texto}")

    try:
        datos = r.json()
    except ValueError:
        raise ErrorShopify(f"{etiqueta}: el canje no devolvio JSON: {texto}") from None
    token = datos.get("access_token")
    if not token:
        raise ErrorShopify(f"{etiqueta}: el canje respondio sin `access_token`: {texto}")

    # El `scope` es lo que la TIENDA concedio, no lo que la app pidio: si falta
    # `read_orders` la consulta de pedidos fallaria mas tarde con un mensaje que
    # parece de atribucion. Mejor decirlo aqui, con su nombre.
    concedidos = {s.strip() for s in (datos.get("scope") or "").split(",") if s.strip()}
    if concedidos and "read_orders" not in concedidos:
        raise ErrorShopify(
            f"{etiqueta}: la app no tiene `read_orders` (concedidos: "
            f"{', '.join(sorted(concedidos))}). Anadelo en una version nueva de la app "
            f"y vuelve a instalarla en la tienda.")

    vida = datos.get("expires_in") or 86399
    _SHOPIFY_TOKENS[clave] = (token, _time.monotonic() + float(vida))
    _SHOPIFY_SCOPES[clave] = concedidos
    logging.info("  %s: token canjeado (client credentials, %s s de vida).",
                 etiqueta, int(float(vida)))
    return token


def _shopify_ve_toda_la_historia(dominio: str, cred: CredencialShopify) -> bool:
    """
    ¿Esta credencial puede leer pedidos de hace mas de 60 dias?

    Solo se puede AFIRMAR con una credencial canjeada, porque el canje devuelve los
    scopes concedidos. Con un token fijo no hay forma de saberlo sin otra llamada,
    y en la duda se responde que no: la consecuencia es no rellenar con ceros un
    tramo viejo, que es el lado seguro (ver `_shopify_rellenar_ceros`).
    """
    if not cred.canjeable:
        return False
    return "read_all_orders" in _SHOPIFY_SCOPES.get(
        (_shopify_host(dominio), cred.client_id), set())


def _shopify_pedir(sesion, dominio: str, token: str, consulta: str,
                   variables: dict, etiqueta: str) -> dict:
    """
    Una llamada GraphQL, con espera y reintento SOLO ante `THROTTLED`.

    ⚠⚠ GraphQL devuelve **200 con `errors` dentro**: un token sin el scope que
    hace falta no es un HTTP 403, es un 200 con el campo en null. Sin mirar
    `errors` la carga seguiria como si todo hubiera ido bien y escribiria ceros.
    """
    import time as _time

    for intento in range(SHOPIFY_MAX_ESPERAS):
        r = sesion.post(_shopify_url(dominio),
                        json={"query": consulta, "variables": variables},
                        headers={"X-Shopify-Access-Token": token,
                                 "Content-Type": "application/json"},
                        timeout=SHOPIFY_TIMEOUT)
        if r.status_code == 401:
            raise ErrorShopify(f"{etiqueta}: 401. El token no vale para {dominio}.")
        if r.status_code >= 400:
            raise ErrorShopify(
                f"{etiqueta}: HTTP {r.status_code} - {r.text[:400]}")

        payload = r.json()
        errores = payload.get("errors") or []
        if errores:
            codigos = {(e.get("extensions") or {}).get("code") for e in errores}
            if "THROTTLED" in codigos and intento < SHOPIFY_MAX_ESPERAS - 1:
                _time.sleep(SHOPIFY_ESPERA_S * (intento + 1))
                continue
            raise ErrorShopify(
                f"{etiqueta}: {'; '.join(str(e.get('message')) for e in errores)[:400]}")

        datos = payload.get("data")
        if datos is None:
            raise ErrorShopify(f"{etiqueta}: respuesta sin `data`: {r.text[:300]}")
        return datos

    raise ErrorShopify(f"{etiqueta}: sigue limitado tras {SHOPIFY_MAX_ESPERAS} esperas.")


#: Identidad de la tienda. Se pide ANTES de los pedidos para poder cotejar que el
#: token es de la tienda que dice el catalogo (ver `_shopify_cotejar`).
Q_SHOPIFY_TIENDA = """
query { shop { id myshopifyDomain currencyCode ianaTimezone } }
"""

#: Los pedidos de la ventana. `sortKey: CREATED_AT` para que el cursor sea estable.
#: ⚠ `customerJourneySummary` va en la MISMA consulta porque recorrer los pedidos
#: dos veces cuesta el doble de cuota; si el token no lo permite se repite sin el.
Q_SHOPIFY_PEDIDOS = """
query($cursor: String, $filtro: String!) {
  orders(first: %d, after: $cursor, query: $filtro, sortKey: CREATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {
      createdAt
      test
      cancelledAt
      taxesIncluded
      currentSubtotalPriceSet { shopMoney { amount currencyCode } }
      currentTotalTaxSet      { shopMoney { amount } }
      %s
    }
  }
}
""".strip()

_BLOQUE_JOURNEY = """
      customerJourneySummary {
        lastVisit {
          sourceType
          source
          referrerUrl
          landingPage
          utmParameters { source medium campaign }
        }
      }
"""


def _shopify_cotejar(datos_tienda: dict, pais: dict, etiqueta: str) -> None:
    """
    Que el token sea de la tienda que el catalogo dice, no de otra.

    ⚠⚠ Es el guardian que hace imposible el fallo mas caro de esta integracion:
    seis tiendas y seis tokens copiados a mano, y un par cruzado atribuye la venta
    de un pais a otro **sin ningun error y con una cifra creible**. El catalogo ya
    guarda el GID verificado de cada tienda (`bi_marketing_pais.shopify_shop`), asi
    que la comprobacion es gratis: se compara con el `shop.id` que responde la API.
    """
    esperado = (_dato(pais.get("shopify_shop")) or "").strip()   # NaN: ver _dato
    real = ((datos_tienda.get("shop") or {}).get("id") or "").strip()
    if esperado and real and esperado != real:
        raise ErrorShopify(
            f"{etiqueta}: el token responde por {real} y el catalogo dice "
            f"{esperado}. Es un token pegado en el pais equivocado: se aborta "
            f"antes de atribuir su venta a {pais['pais']}.")
    if esperado and not real:
        raise ErrorShopify(
            f"{etiqueta}: la API no devolvio `shop.id`; sin eso no se puede "
            f"cotejar que el token sea de la tienda del catalogo.")


def _shopify_credenciales(paises: pd.DataFrame) -> tuple[list, list]:
    """
    Reparte los paises del catalogo en (los que tienen credencial, los que no).

    ⚠ No devuelve solo los configurados: quien llama TIENE que ver los que faltan,
    porque cargar 5 de 6 tiendas y presentarlo como el total es el fallo silencioso
    que esta integracion tiene que hacer imposible.

    Una tienda tiene credencial con su `SHOPIFY_SHOP_{PAIS}` y, ademas, O BIEN el
    par `SHOPIFY_CLIENT_ID_{PAIS}` + `SHOPIFY_CLIENT_SECRET_{PAIS}` (app del Dev
    Dashboard) O BIEN `SHOPIFY_TOKEN_{PAIS}` (app creada en el admin antes de 2026).
    ⚠ Medio par (el ID sin el secreto) NO cuenta: se da por «sin credencial» y la
    regla de todas-o-ninguna lo hace visible en vez de fallar mas tarde.
    """
    con, sin = [], []
    for _, p in paises.iterrows():
        dominio = os.getenv(f"SHOPIFY_SHOP_{p['pais']}")
        cred = CredencialShopify(
            token=os.getenv(f"SHOPIFY_TOKEN_{p['pais']}"),
            client_id=os.getenv(f"SHOPIFY_CLIENT_ID_{p['pais']}"),
            client_secret=os.getenv(f"SHOPIFY_CLIENT_SECRET_{p['pais']}"))
        if dominio and cred.completa:
            con.append((p, dominio, cred))
        else:
            sin.append(p["pais"])
    return con, sin


def _shopify_filtro(pais, desde: date, hasta: date) -> str:
    """
    El filtro de busqueda, en INSTANTES con el desplazamiento de la tienda.

    ⚠⚠ La ventana la da `_ventana()` en FECHAS, y la Admin API filtra por
    instantes. Sin convertir con la zona de la tienda, «ayer» en Railway (que corre
    en UTC) se come 5 horas de la madrugada de Bogota y las mete en el dia
    anterior: el total del mes cuadra y **los dias sueltos no**, que es el error
    mas dificil de ver de los tres.
    """
    from datetime import datetime, time as _time
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(pais["timezone"])
    ini = datetime.combine(desde, _time.min, tzinfo=tz).isoformat()
    fin = datetime.combine(hasta, _time.max, tzinfo=tz).isoformat()
    # `test:false` en el propio filtro: los pedidos de prueba no son venta y
    # descartarlos aqui ahorra cuota en vez de traerlos para tirarlos.
    return f"created_at:>='{ini}' AND created_at:<='{fin}' AND test:false"


def _shopify_pedidos(sesion, dominio, token, filtro, etiqueta) -> tuple[list, bool]:
    """
    Todos los pedidos de la ventana, paginando por cursor.

    Devuelve `(nodos, con_journey)`: si el token no puede leer el recorrido del
    cliente, se repite la consulta SIN ese bloque y se avisa — perder la
    atribucion es aceptable, perder la venta no.
    """
    consulta = Q_SHOPIFY_PEDIDOS % (SHOPIFY_PAGINA, _BLOQUE_JOURNEY)
    con_journey = True
    nodos, cursor = [], None

    while True:
        try:
            datos = _shopify_pedir(sesion, dominio, token, consulta,
                                   {"cursor": cursor, "filtro": filtro}, etiqueta)
        except ErrorShopify as exc:
            texto = str(exc).lower()
            reintentable = con_journey and not nodos and (
                "customerjourney" in texto or "access denied" in texto
                or "scope" in texto)
            if not reintentable:
                raise
            logging.warning("  [aviso] %s: el token no puede leer "
                            "`customerJourneySummary` (%s). Se carga la venta sin "
                            "atribucion por referrer.", etiqueta, exc)
            consulta = Q_SHOPIFY_PEDIDOS % (SHOPIFY_PAGINA, "")
            con_journey = False
            continue

        conexion = datos.get("orders") or {}
        nodos.extend(conexion.get("nodes") or [])
        info = conexion.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return nodos, con_journey
        cursor = info.get("endCursor")
        if not cursor:
            raise ErrorShopify(f"{etiqueta}: `hasNextPage` es true y no hay cursor.")


def _shopify_importes(n: dict) -> tuple[float, float]:
    """
    `(venta sin impuestos, impuestos)` de un pedido.

    ⚠⚠ **`currentSubtotalPriceSet` YA INCLUYE el impuesto cuando la tienda tiene
    «los precios incluyen impuestos»** (`taxesIncluded`), y las tres tiendas lo
    tienen. Hasta el 2026-12-03 se guardaba el subtotal como «venta neta» y la MV
    le sumaba el impuesto encima: **el impuesto contado dos veces**. Lo delato la
    primera carga historica — el impuesto de Rep. Dominicana salia el 15,25 % del
    «neto» todos los meses, que es exactamente 18/118: un ITBIS del 18 % que ya
    estaba dentro. En Colombia inflaba agosto de 983,4 M a 1.018,7 M (+3,6 %) y
    noviembre un 10,4 %.

    Con precios que incluyen impuestos el neto es el subtotal MENOS el impuesto, y
    asi `neta + impuestos` (la «venta» de la hoja) vuelve a ser el subtotal, que es
    lo que el cliente pago por los productos. Con precios sin impuestos el subtotal
    ya es el neto y no se toca.

    ⚠ `currentTotalTaxSet` incluye el impuesto del ENVIO y el subtotal no lleva
    envio: en una tienda que cobre flete gravado, el neto queda corto en ese
    impuesto. La suma de los dos —lo que se publica— sigue siendo exacta.
    """
    subtotal = _num((((n.get("currentSubtotalPriceSet") or {})
                      .get("shopMoney") or {}).get("amount"))) or 0.0
    impuesto = _num((((n.get("currentTotalTaxSet") or {})
                      .get("shopMoney") or {}).get("amount"))) or 0.0
    if n.get("taxesIncluded"):
        return subtotal - impuesto, impuesto
    return subtotal, impuesto


def _shopify_moneda(nodos: list, moneda_tienda: str | None, etiqueta: str) -> str | None:
    """
    La moneda en la que vienen los importes, comprobada pedido a pedido.

    ⚠⚠ **La moneda de la tienda NO es siempre la de reporte del pais.** El
    2026-12-02, en la primera carga real, la tienda de Rep. Dominicana resulto
    vender en DOP y el catalogo la reporta en USD: se publicaron 17.557 pesos como
    17.557 dolares (ROAS 90, ticket 2.529). Nada fallo, porque esta funcion no
    existia y el importe se etiquetaba con `moneda_reporte`. Ahora la moneda viaja
    con la fila y la convierte la MV, igual que el gasto.

    `shopMoney` es por definicion la moneda de la tienda, asi que un pedido en otra
    es una respuesta que no entendemos: se aborta la tienda en vez de sumar peras
    con manzanas.
    """
    vistas = {(((n.get("currentSubtotalPriceSet") or {}).get("shopMoney") or {})
               .get("currencyCode")) for n in nodos if not n.get("cancelledAt")}
    vistas.discard(None)
    if moneda_tienda:
        vistas.add(moneda_tienda)
    if len(vistas) > 1:
        raise ErrorShopify(
            f"{etiqueta}: los importes vienen en mas de una moneda "
            f"({', '.join(sorted(vistas))}). No se suman monedas distintas.")
    return next(iter(vistas), None)


def _shopify_rellenar_ceros(filas: list, pais, moneda, desde: date, hasta: date,
                            toda_la_historia: bool, hoy: date | None = None) -> list:
    """
    Un registro en CERO por cada dia de la ventana en el que la tienda no vendio.

    ⚠⚠ **Sin esto, «dia sin fila» significaba dos cosas a la vez**: «no se ha
    cargado» y «se cargo y no hubo pedidos». La intranet cuenta los dias con fila
    para el ritmo y la proyeccion, asi que una tienda pequena (Rep. Dominicana: 3
    dias con pedidos de 7) proyectaba el mes dividiendo entre 3 en vez de entre 7.
    Con el cero explicito, «dia con dato» pasa a ser «dia cargado».

    ⚠⚠ **Y el cero solo se escribe donde se puede afirmar.** Sin `read_all_orders`
    Shopify devuelve vacio todo lo anterior a ~60 dias SIN error: rellenar ahi
    seria fabricar meses enteros de «no se vendio nada». Esos dias se dejan sin
    fila, que es la verdad: no se sabe.
    """
    hoy = hoy or date.today()
    corte = hoy - timedelta(days=SHOPIFY_DIAS_SIN_HISTORIA)
    con_fila = {f["fecha"] for f in filas}
    nuevas, d = [], desde
    while d <= hasta:
        if d not in con_fila and (toda_la_historia or d >= corte):
            nuevas.append({"fecha": d, "pais": pais["pais"], "venta_neta": 0.0,
                           "impuestos": 0.0, "pedidos": 0, "moneda": moneda})
        d += timedelta(days=1)
    return sorted(filas + nuevas, key=lambda f: f["fecha"])


def _shopify_a_dias(nodos: list, pais, etiqueta: str,
                    moneda: str | None = None) -> tuple[list, int]:
    """
    Agrega los pedidos a un registro por dia LOCAL de la tienda.

    ⚠ El dia es el local, no el UTC: es el unico que cuadra con lo que el
    comerciante ve en Shopify Analytics, que es contra lo que se valida esto.

    ⚠⚠ Los cancelados se cuentan y se RESTAN de los pedidos, pero su importe ya
    viene descontado en los campos `current*`. Se devuelve su numero para poder
    decirlo en el log: una tienda con muchas cancelaciones explica una caida que
    de otro modo parece un fallo de carga.

    `moneda` es la de la tienda (ver `_shopify_moneda`) y viaja en cada fila.
    """
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(pais["timezone"])
    por_dia, cancelados = {}, 0

    for n in nodos:
        creado = n.get("createdAt")
        if not creado:
            continue
        dia = pd.Timestamp(creado).tz_convert(tz).date()
        if n.get("cancelledAt"):
            cancelados += 1
            continue

        neta, impuesto = _shopify_importes(n)

        acc = por_dia.setdefault(dia, {"venta_neta": 0.0, "impuestos": 0.0,
                                       "pedidos": 0})
        acc["venta_neta"] += neta or 0.0
        acc["impuestos"] += impuesto or 0.0
        acc["pedidos"] += 1

    filas = [{"fecha": d, "pais": pais["pais"], **v, "moneda": moneda}
             for d, v in sorted(por_dia.items())]
    return filas, cancelados


#: Los pedidos ya traidos en esta corrida, por ventana. `web_shopify` y
#: `atribucion` consumen LOS MISMOS pedidos: sin esto, una carga de 6 tiendas
#: recorreria la API dos veces y gastaria el doble de cuota para nada.
#: ⚠ Se limpia solo porque el proceso muere en cada corrida del cron; no es una
#: cache con vencimiento y no debe usarse como tal.
_SHOPIFY_MEMO: dict = {}


def _shopify_traer(paises: pd.DataFrame, desde: date, hasta: date) -> list:
    """
    Los pedidos de la ventana de TODAS las tiendas, con la politica de errores.

    Devuelve `[(pais, nodos, con_journey, info), ...]`, o `[]` si no hay nada
    configurado todavia (que no es un fallo). `info` lleva la `moneda` de la
    tienda y si la credencial ve `toda_la_historia` (mas de 60 dias).

    ⚠⚠ **Que sobren tokens no pasa nada; que falte UNO, si.** Si el catalogo tiene
    seis paises activos y solo cinco tienen credencial, esto LEVANTA en vez de
    cargar cinco: la suma de cinco tiendas presentada como el total es un numero
    creible y falso. Para dar de alta un pais antes de tener su token, se siembra
    con `activo = FALSE` y se enciende despues.

    ⚠⚠ Y lo mismo si una tienda **falla** habiendo cargado las demas: se aborta la
    fuente entera. Aqui no vale el «un fallo de una cuenta no tumba las demas» del
    gasto publicitario, porque el gasto se escribe por `(fecha, pais, plataforma)`
    —una cuenta que falta deja su fila vacia y se ve— mientras la venta web se
    escribe por `(fecha, pais)` y **un pais que falta es indistinguible de un pais
    que no vendio**.
    """
    if paises.empty:
        logging.warning("  [aviso] Shopify: no hay paises activos en "
                        "marts.bi_marketing_pais.")
        return []

    clave = (desde, hasta, tuple(paises["pais"]))
    if clave in _SHOPIFY_MEMO:
        return _SHOPIFY_MEMO[clave]

    con, sin = _shopify_credenciales(paises)
    if not con:
        # Nada configurado todavia. La hoja ya sabe decir «sin dato», y
        # `check_marts §7m` lo delata aparte.
        logging.warning("  [aviso] Shopify: ninguna tienda tiene credenciales "
                        "(faltan SHOPIFY_SHOP_ y SHOPIFY_CLIENT_ID_/SHOPIFY_CLIENT_"
                        "SECRET_ -o SHOPIFY_TOKEN_- de %s). Sin venta ni pedidos.",
                        ", ".join(sin))
        _SHOPIFY_MEMO[clave] = []
        return []
    if sin:
        raise ErrorShopify(
            f"{len(con)} de {len(con) + len(sin)} tiendas tienen credencial y "
            f"faltan las de {', '.join(sin)}. Se aborta a proposito: cargar solo "
            f"las que hay dejaria un total incompleto con pinta de completo. Pon "
            f"su SHOPIFY_SHOP_ y su SHOPIFY_CLIENT_ID_/SHOPIFY_CLIENT_SECRET_ (o "
            f"SHOPIFY_TOKEN_), o marca esos paises `activo = FALSE` en "
            f"marts.bi_marketing_pais.")

    import requests

    sesion = requests.Session()
    traidas, errores = [], []

    for pais, dominio, cred in con:
        etiqueta = f"{pais['pais']}/Shopify"
        try:
            # Va DENTRO del try: un canje fallido de una tienda es un error de esa
            # tienda, y la politica de abajo aborta la fuente entera.
            token = _shopify_token(sesion, dominio, cred, etiqueta)
            tienda = _shopify_pedir(sesion, dominio, token, Q_SHOPIFY_TIENDA, {},
                                    etiqueta)
            _shopify_cotejar(tienda, pais, etiqueta)
            nodos, con_journey = _shopify_pedidos(
                sesion, dominio, token, _shopify_filtro(pais, desde, hasta),
                etiqueta)
            # Va dentro del try: una moneda mezclada es un fallo de ESA tienda y
            # aborta la fuente, igual que un canje fallido.
            info = {
                "moneda": _shopify_moneda(
                    nodos, (tienda.get("shop") or {}).get("currencyCode"), etiqueta),
                "toda_la_historia": _shopify_ve_toda_la_historia(dominio, cred),
            }
        except ErrorShopify as exc:
            logging.error("  [ERROR] %s: %s", etiqueta, exc)
            errores.append(f"{etiqueta}: {exc}")
            continue
        traidas.append((pais, nodos, con_journey, info))

    if errores:
        raise ErrorShopify(
            f"{len(errores)} de {len(con)} tiendas fallaron. Se aborta la fuente "
            f"entera para no escribir un total incompleto con pinta de completo: "
            f"{'; '.join(errores[:3])}")

    sin_journey = [p["pais"] for p, _, cj, _ in traidas if not cj]
    if sin_journey:
        logging.warning("  [aviso] sin atribucion por referrer en: %s",
                        ", ".join(sin_journey))

    _SHOPIFY_MEMO[clave] = traidas
    return traidas


def _shopify_sondear_inactivos(loader) -> list[dict]:
    """
    Prueba la credencial de las tiendas de los paises INACTIVOS y dice en el log lo
    que hace falta para activarlos. No carga ni una fila.

    ⚠⚠ **Existe por la regla de «todas o ninguna».** Un pais se siembra con
    `activo = FALSE` hasta tener su credencial; activarlo con una credencial que no
    funciona aborta la venta web de TODOS los paises, y la hoja se queda sin
    actualizar. Esto deja ver antes, sin riesgo, si la tienda responde y con que
    identificador, moneda y zona horaria — que es justo lo que hay que escribir en el
    catalogo al activarla, en vez de copiarlo a mano de la pantalla de Shopify.
    """
    df = loader.consultar(
        "SELECT pais, nombre, moneda_reporte, timezone, shopify_shop "
        "FROM marts.bi_marketing_pais WHERE NOT activo ORDER BY orden")
    if df is None or df.empty:
        return []
    con, _ = _shopify_credenciales(df)
    if not con:
        return []

    import requests

    sesion = requests.Session()
    salida = []
    for pais, dominio, cred in con:
        etiqueta = f"{pais['pais']}/Shopify (inactivo)"
        try:
            token = _shopify_token(sesion, dominio, cred, etiqueta)
            shop = _shopify_pedir(sesion, dominio, token, Q_SHOPIFY_TIENDA, {},
                                  etiqueta).get("shop") or {}
        except ErrorShopify as exc:
            logging.warning("  [aviso] %s: la credencial NO funciona todavia, asi que "
                            "NO hay que activarlo: %s", etiqueta, exc)
            continue
        info = {"pais": pais["pais"], "gid": shop.get("id"),
                "moneda": shop.get("currencyCode"), "zona": shop.get("ianaTimezone")}
        salida.append(info)
        logging.info("  %s: la credencial funciona. Para activarlo: shopify_shop=%s, "
                     "timezone=%s. La tienda vende en %s y el catalogo reporta en %s%s.",
                     etiqueta, info["gid"], info["zona"], info["moneda"],
                     pais["moneda_reporte"],
                     "" if info["moneda"] == pais["moneda_reporte"]
                     else " -> hace falta su fila en marts.bi_tasa_manual")
        if info["zona"] and info["zona"] != pais["timezone"]:
            logging.warning("      [aviso] %s: la zona del catalogo (%s) no es la de la "
                            "tienda (%s): los dias se partirian por otra hora.",
                            etiqueta, pais["timezone"], info["zona"])
    return salida


def web_shopify(paises: pd.DataFrame, desde: date, hasta: date) -> pd.DataFrame:
    """
    Venta neta, impuestos y pedidos por dia y pais, via la Admin API de Shopify.

    Una tienda por pais, con su propio `SHOPIFY_SHOP_{PAIS}` y su credencial
    (client ID + secret del Dev Dashboard, o el token fijo de una app de antes de
    2026; ver `_shopify_token`): Shopify no emite un token que sirva para varias
    tiendas, ni siquiera dentro de la misma organizacion. La traida y su politica
    de errores viven en `_shopify_traer`, que comparte con `atribucion`.

    ⚠⚠ **`venta_neta` es una APROXIMACION a la «venta neta» de Shopify Analytics
    y hay que validarla tienda por tienda contra un dia CERRADO.** Se usa
    `currentSubtotalPriceSet` (lineas de pedido, ya con descuentos y devoluciones
    aplicadas, sin envio ni impuestos) y `currentTotalTaxSet`. Si un dia no cuadra,
    el orden en que se prueban las alternativas es: `subtotalPriceSet` (antes de
    devoluciones), y luego `currentTotalPriceSet` menos envio. **No se ajusta a
    ojo:** la definicion elegida se escribe en el contrato.

    ⚠ Mas de 60 dias de historico exige que Shopify apruebe `read_all_orders`. Sin
    ese scope un backfill largo devuelve MENOS pedidos **sin ningun error**, asi que
    el log dice siempre el rango real que trajo cada tienda: si el primer dia con
    pedidos es sospechosamente reciente, es esto y no una tienda sin ventas.
    """
    traidas = _shopify_traer(paises, desde, hasta)
    if not traidas:
        return pd.DataFrame()

    filas = []
    for pais, nodos, _, info in traidas:
        etiqueta = f"{pais['pais']}/Shopify"
        moneda = info.get("moneda")
        con_pedidos, cancelados = _shopify_a_dias(nodos, pais, etiqueta, moneda)
        nuevas = _shopify_rellenar_ceros(con_pedidos, pais, moneda, desde, hasta,
                                         info.get("toda_la_historia", False))
        filas.extend(nuevas)

        total = sum(f["venta_neta"] for f in con_pedidos)
        pedidos = sum(f["pedidos"] for f in con_pedidos)
        rango = (f"{con_pedidos[0]['fecha']}..{con_pedidos[-1]['fecha']}"
                 if con_pedidos else "-")
        # La moneda que se imprime es la REAL de la tienda, no la de reporte: es
        # justo la diferencia que el 2026-12-02 nadie vio en este mismo renglon.
        logging.info("  %-12s %4d dias con pedidos de %d cargados  %6d pedidos  "
                     "%15.2f %s  [%s]", etiqueta, len(con_pedidos), len(nuevas),
                     pedidos, total, moneda or "moneda?", rango)
        if moneda and moneda != pais["moneda_reporte"]:
            logging.info("      la tienda vende en %s y el pais reporta en %s: la "
                         "convierte la MV con marts.bi_tasa_manual.",
                         moneda, pais["moneda_reporte"])
        if cancelados:
            logging.info("      %d pedidos cancelados, no contados", cancelados)
        sin_fila = (hasta - desde).days + 1 - len(nuevas)
        if sin_fila:
            logging.warning("      [aviso] %s: %d dia(s) de %s..%s quedan SIN fila. "
                            "Son anteriores a ~60 dias y la credencial no trae "
                            "`read_all_orders`: no se puede afirmar que no hubo "
                            "venta.", etiqueta, sin_fila, desde, hasta)

    if not filas:
        logging.warning("  [aviso] Shopify: no se pudo afirmar nada de la ventana "
                        "(ni un pedido, y es anterior a lo que la credencial ve).")
        return pd.DataFrame()

    df = pd.DataFrame(filas)
    df["pedidos"] = df["pedidos"].astype(int)
    return df[["fecha", "pais", "venta_neta", "impuestos", "pedidos", "moneda"]]


class ErrorGoogle(RuntimeError):
    """Fallo de GA4 o de Search Console, distinto de «ese dia no hubo visitas»."""


#: Los dos permisos, de solo lectura. Una misma cuenta de servicio sirve para los dos.
GOOGLE_SCOPE_GA4 = "https://www.googleapis.com/auth/analytics.readonly"
GOOGLE_SCOPE_GSC = "https://www.googleapis.com/auth/webmasters.readonly"


def _google_credencial() -> str | None:
    """El JSON de la cuenta de servicio. Una sola credencial vale para las dos APIs."""
    return os.getenv("GA4_CREDENTIALS_JSON") or os.getenv("GSC_CREDENTIALS_JSON")


def _google_credencial_usable() -> bool:
    """¿La credencial es el JSON de una cuenta de servicio, y no una ruta u otra cosa?"""
    import json

    try:
        info = json.loads((_google_credencial() or "").strip())
    except ValueError:
        return False
    return isinstance(info, dict) and bool(info.get("client_email"))


def _google_sesion(scope: str):
    """
    Una sesion HTTP autenticada con la cuenta de servicio.

    ⚠⚠ La variable lleva el JSON ENTERO, no una ruta. En Railway estuvo meses con
    `./secrets/ga4-service-account.json` —un fichero que no existe en el
    contenedor— y eso no daba ningun error porque el conector no estaba escrito.
    Ahora se dice con esas palabras.
    """
    import json

    crudo = (_google_credencial() or "").strip()
    try:
        info = json.loads(crudo)
    except ValueError:
        raise ErrorGoogle(
            "la credencial de Google no es JSON. Tiene que ser el contenido ENTERO "
            "del fichero de la cuenta de servicio, no su ruta.") from None
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account

    return AuthorizedSession(
        service_account.Credentials.from_service_account_info(info, scopes=[scope]))


def _google_id(pais, columna: str, variable: str) -> str | None:
    """
    El identificador de un pais: el del catalogo, y si esta vacio, el de la variable
    de entorno `{variable}_{PAIS}`.

    El catalogo manda. La variable existe porque `GA4_PROPERTY_ID_*` y
    `GSC_SITE_URL_*` llevaban meses puestas en Railway sin que nadie las leyera: el
    codigo solo miraba la tabla, que se sembro con NULL.
    """
    valor = _dato(pais.get(columna))
    if valor is None:
        valor = _dato(os.getenv(f"{variable}_{pais['pais']}"))
    return str(valor).strip() if valor is not None else None


def _google_pedir(sesion, url: str, cuerpo: dict, etiqueta: str) -> dict:
    r = sesion.post(url, json=cuerpo, timeout=120)
    if r.status_code >= 400:
        # 403 = la cuenta de servicio no tiene acceso a esa propiedad o sitio;
        # el cuerpo lo dice y sin el no hay forma de saber a cual.
        raise ErrorGoogle(f"{etiqueta}: HTTP {r.status_code} - {(r.text or '')[:300]}")
    try:
        return r.json()
    except ValueError:
        raise ErrorGoogle(f"{etiqueta}: la respuesta no es JSON") from None


def _google_por_pais(paises, columna, variable, nombre, traer) -> pd.DataFrame:
    """
    Recorre los paises que tienen identificador y junta sus filas.

    ⚠ Un pais que falla NO tumba a los demas, al reves que Shopify: aqui un pais sin
    dato deja sus columnas en NULL, que la hoja ya sabe leer como «la fuente no lo
    entrega». Pero si fallan TODOS se levanta, porque eso es la credencial.
    """
    # ⚠⚠ Un mismo identificador en dos paises contaria el MISMO trafico dos veces,
    # una por pais, sin ningun error. No es teorico: el 2026-12-03 habia cuatro
    # `GA4_PROPERTY_ID_*` en Railway y la cuenta de Analytics tenia UNA sola
    # propiedad. Se aborta la fuente y se dice que paises chocan.
    por_ident = {}
    for _, p in paises.iterrows():
        ident = _google_id(p, columna, variable)
        if ident:
            por_ident.setdefault(ident, []).append(p["pais"])
    repetidos = {i: ps for i, ps in por_ident.items() if len(ps) > 1}
    if repetidos:
        raise ErrorGoogle(
            f"{nombre}: el mismo identificador esta puesto en varios paises ("
            + "; ".join(f"{i} en {', '.join(ps)}" for i, ps in sorted(repetidos.items()))
            + "). Su trafico se contaria una vez por pais. Deja cada identificador "
            f"en UN solo pais (columna `{columna}` o variable `{variable}_<PAIS>`).")

    filas, errores, pedidos = [], [], 0
    for _, p in paises.iterrows():
        ident = _google_id(p, columna, variable)
        if not ident:
            continue
        pedidos += 1
        etiqueta = f"{p['pais']}/{nombre}"
        try:
            nuevas = traer(p, ident, etiqueta)
        except ErrorGoogle as exc:
            logging.error("  [ERROR] %s", exc)
            errores.append(str(exc))
            continue
        filas.extend(nuevas)
        logging.info("  %-12s %4d dias", etiqueta, len(nuevas))
    if errores and len(errores) == pedidos:
        raise ErrorGoogle(f"{nombre}: fallaron los {pedidos} paises. Primer motivo "
                          f"-> {errores[0]}")
    return pd.DataFrame(filas)


def web_ga4(paises: pd.DataFrame, desde: date, hasta: date) -> pd.DataFrame:
    """
    Sesiones y usuarios por dia, via la Data API de GA4.

    Requiere la credencial y, por pais, `ga4_property_id` en `bi_marketing_pais` o
    `GA4_PROPERTY_ID_{PAIS}` en el entorno (ver `_google_id`).

    ⚠ Lo que no haya recogido GA4 antes de que se concediera el acceso al service
    account NO EXISTE y no se puede reconstruir. Esos dias tienen que quedar en
    NULL, jamas en 0: la hoja distingue «no hubo visitas» de «no tenemos el dato»,
    y el artefacto de Cowork mostraba «0 sesiones sobre una meta de 18.000» —
    semaforo rojo permanente sobre un dato inexistente. Por eso aqui NO se rellenan
    con cero los dias que GA4 no devuelve.

    ⚠ El dia es el de la zona horaria de la PROPIEDAD de GA4, que deberia ser la de
    la tienda. Si no lo es, las sesiones de madrugada caen en el dia vecino.
    """
    con_id = [] if paises.empty else [
        p["pais"] for _, p in paises.iterrows()
        if _google_id(p, "ga4_property_id", "GA4_PROPERTY_ID")]
    if not _google_credencial() or not con_id:
        logging.warning(
            "  [aviso] GA4: %s. Las sesiones quedaran en NULL (que NO es cero).",
            "falta GA4_CREDENTIALS_JSON" if not _google_credencial()
            else "ningun pais tiene ga4_property_id ni GA4_PROPERTY_ID_<PAIS>")
        return pd.DataFrame()

    sesion = _google_sesion(GOOGLE_SCOPE_GA4)

    def traer(pais, propiedad, etiqueta):
        datos = _google_pedir(
            sesion,
            f"https://analyticsdata.googleapis.com/v1beta/properties/{propiedad}:runReport",
            {"dateRanges": [{"startDate": desde.isoformat(),
                             "endDate": hasta.isoformat()}],
             "dimensions": [{"name": "date"}],
             "metrics": [{"name": "sessions"}, {"name": "totalUsers"}],
             "limit": 100000},
            etiqueta)
        filas = []
        for r in datos.get("rows") or []:
            dia = pd.to_datetime(r["dimensionValues"][0]["value"], format="%Y%m%d").date()
            sesiones, usuarios = (_num(m.get("value")) for m in r["metricValues"][:2])
            filas.append({"fecha": dia, "pais": pais["pais"],
                          "sesiones": None if sesiones is None else int(sesiones),
                          "usuarios": None if usuarios is None else int(usuarios)})
        return filas

    return _google_por_pais(paises, "ga4_property_id", "GA4_PROPERTY_ID", "GA4", traer)


def web_search_console(paises: pd.DataFrame, desde: date, hasta: date) -> pd.DataFrame:
    """
    Impresiones, clics y posicion media por dia, via la API de Search Console.

    Requiere la credencial y, por pais, `gsc_site_url` en `bi_marketing_pais` o
    `GSC_SITE_URL_{PAIS}` en el entorno.

    ⚠ Search Console entrega con 2-3 dias de retraso: los dias mas recientes de la
    ventana vienen sin fila, y eso es NULL, no cero. Entran solos en las corridas
    siguientes, porque la ventana movil es de 7 dias.
    """
    from urllib.parse import quote

    con_id = [] if paises.empty else [
        p["pais"] for _, p in paises.iterrows()
        if _google_id(p, "gsc_site_url", "GSC_SITE_URL")]
    if not _google_credencial() or not con_id:
        logging.warning(
            "  [aviso] Search Console: %s. Impresiones y clics en NULL.",
            "sin credenciales" if not _google_credencial()
            else "ningun pais tiene gsc_site_url ni GSC_SITE_URL_<PAIS>")
        return pd.DataFrame()

    sesion = _google_sesion(GOOGLE_SCOPE_GSC)

    def traer(pais, sitio, etiqueta):
        datos = _google_pedir(
            sesion,
            "https://www.googleapis.com/webmasters/v3/sites/"
            f"{quote(sitio, safe='')}/searchAnalytics/query",
            {"startDate": desde.isoformat(), "endDate": hasta.isoformat(),
             "dimensions": ["date"], "rowLimit": 25000},
            etiqueta)
        return [{"fecha": pd.to_datetime(r["keys"][0]).date(), "pais": pais["pais"],
                 "impresiones": int(r.get("impressions") or 0),
                 "clics": int(r.get("clicks") or 0),
                 "posicion_media": _num(r.get("position"))}
                for r in datos.get("rows") or []]

    return _google_por_pais(paises, "gsc_site_url", "GSC_SITE_URL",
                            "Search Console", traer)


#: De la fuente que reporta Shopify al `plataforma` de `bi_marketing_cuenta`.
#: ⚠⚠ Los nombres de la derecha son un CONTRATO con la intranet, que cruza por
#: igualdad de cadena: un `facebook` aqui contra un `Meta` alli deja el ROAS
#: last-click en null sin que nada lo delate.
SHOPIFY_CANAL = {
    "facebook": "Meta", "facebook_ads": "Meta", "fb": "Meta", "meta": "Meta",
    "meta_ads": "Meta", "instagram": "Meta", "ig": "Meta",
    "google": "Google", "google_ads": "Google", "googleads": "Google",
    "adwords": "Google",
    "tiktok": "TikTok", "tiktok_ads": "TikTok", "tiktokads": "TikTok",
    # ⚠ Solo por UTM de pago: el `epik` que Pinterest pone en los enlaces NO entra en
    # CLICK_IDS_PAGO porque no se pudo confirmar que solo lo lleven los anuncios
    # (mismo criterio que `fbclid`).
    "pinterest": "Pinterest", "pinterest_ads": "Pinterest", "pinterestads": "Pinterest",
}

#: Un `utm_medium` que significa «esto lo trajo un anuncio».
UTM_PAGO = ("cpc", "ppc", "paid", "paidsocial", "paid_social", "paid-social",
            "cpm", "display", "ads", "retargeting", "remarketing")

#: Parametros de clic que SOLO pone la plataforma al servir un anuncio, asi que
#: valen como prueba de pago aunque falte el UTM.
#: ⚠⚠ `fbclid` NO esta aqui a proposito: Facebook lo anade a **todos** los enlaces
#: salientes, tambien a los organicos, asi que tratarlo como prueba de pago
#: inflaria el ROAS de Meta con visitas que ningun anuncio pago.
CLICK_IDS_PAGO = {"gclid": "Google", "wbraid": "Google", "gbraid": "Google",
                  "ttclid": "TikTok"}


def _shopify_canal_pagado(visita: dict) -> str | None:
    """
    El canal de pago que trajo la visita, o `None` si no se puede afirmar que lo
    trajera un anuncio.

    ⚠⚠ **Devolver `None` en la duda no es pereza, es lo que evita inflar el ROAS.**
    La tentacion es mapear `source = 'google'` a `Google` y ya, pero ese `source`
    incluye la busqueda ORGANICA: atribuirla a Google Ads le regala venta que no
    pago, y el ROAS resultante es creible y falso. Solo cuenta lo que lleva un
    `utm_medium` de pago o un identificador de clic de la propia plataforma.
    """
    if not visita:
        return None

    urls = " ".join(str(visita.get(c) or "") for c in ("landingPage", "referrerUrl"))
    for parametro, canal in CLICK_IDS_PAGO.items():
        if f"{parametro}=" in urls:
            return canal

    utm = visita.get("utmParameters") or {}
    medio = (utm.get("medium") or "").strip().lower()
    if medio in UTM_PAGO:
        fuente = (utm.get("source") or visita.get("source") or "").strip().lower()
        return SHOPIFY_CANAL.get(fuente)
    return None


def _shopify_a_canales(nodos: list, pais, con_journey: bool,
                       moneda: str | None = None) -> list[dict]:
    """Agrega los pedidos a `(fecha, pais, canal)` con `fuente='shopify_referrer'`.

    `moneda` es la de la tienda: la venta atribuida viaja en la misma que la venta
    total, o los dos ROAS dejarian de ser comparables al convertir solo uno."""
    if not con_journey:
        return []

    from zoneinfo import ZoneInfo

    tz = ZoneInfo(pais["timezone"])
    acumulado = {}

    for n in nodos:
        if n.get("cancelledAt") or not n.get("createdAt"):
            continue
        visita = ((n.get("customerJourneySummary") or {}).get("lastVisit")) or {}
        canal = _shopify_canal_pagado(visita)
        if not canal:
            continue

        dia = pd.Timestamp(n["createdAt"]).tz_convert(tz).date()
        neta, impuesto = _shopify_importes(n)

        acc = acumulado.setdefault((dia, canal),
                                   {"venta_atribuida": 0.0, "pedidos_atribuidos": 0})
        # Misma definicion que `venta` en mv_marketing_web_dia (neta + impuestos),
        # o el ROAS last-click y el ROAS del Resumen no serian comparables.
        acc["venta_atribuida"] += neta + impuesto
        acc["pedidos_atribuidos"] += 1

    return [{"fecha": d, "pais": pais["pais"], "canal": c,
             "fuente": "shopify_referrer", **v, "moneda": moneda}
            for (d, c), v in sorted(acumulado.items())]


def atribucion(paises: pd.DataFrame, desde: date, hasta: date) -> pd.DataFrame:
    """
    Venta atribuida por canal (Shopify `lastVisit`; GA4 cuando se implemente).

    Reutiliza los pedidos que ya trajo `web_shopify` en esta misma corrida
    (`_shopify_traer` memoiza), asi que no cuesta ni una llamada extra.

    ⚠ Solo cuenta la venta que se puede afirmar que trajo un ANUNCIO — ver
    `_shopify_canal_pagado`. Lo demas no aparece, que es lo correcto: no es venta
    atribuible a inversion.

    ⚠ GA4 sigue sin implementar, asi que hoy la unica `fuente` que se escribe es
    `shopify_referrer`. La columna existe justo para poder tener las dos y
    compararlas sin que una pise a la otra.
    """
    traidas = _shopify_traer(paises, desde, hasta)
    if not traidas:
        if _falta("GA4_CREDENTIALS_JSON"):
            logging.warning("  [aviso] atribucion por canal: sin credenciales de "
                            "GA4 ni de Shopify. El ROAS last-click no se podra "
                            "calcular.")
        return pd.DataFrame()

    filas = []
    for pais, nodos, con_journey, info in traidas:
        nuevas = _shopify_a_canales(nodos, pais, con_journey, info.get("moneda"))
        filas.extend(nuevas)
        if nuevas:
            por_canal = {}
            for f in nuevas:
                por_canal[f["canal"]] = por_canal.get(f["canal"], 0) + f["pedidos_atribuidos"]
            logging.info("  %-12s %s", f"{pais['pais']}/referrer",
                         "  ".join(f"{c}:{n}" for c, n in sorted(por_canal.items())))

    if not filas:
        logging.warning("  [aviso] atribucion: ningun pedido de la ventana llega con "
                        "un `utm_medium` de pago ni un identificador de clic. Si hay "
                        "inversion en el mismo periodo, revisa que los anuncios "
                        "lleven UTM.")
        return pd.DataFrame()

    df = pd.DataFrame(filas)
    df["pedidos_atribuidos"] = df["pedidos_atribuidos"].astype(int)
    return df[["fecha", "pais", "canal", "fuente", "venta_atribuida",
               "pedidos_atribuidos", "moneda"]]


# ── Orquestacion ──────────────────────────────────────────────────────────────

#: Las tres fuentes web comparten fila (fecha, pais) y se escriben juntas. Si un dia
#: GA4 falla para UN pais, o Search Console aun no entrega los ultimos dias, sus
#: columnas llegan vacias en esa fila — y un UPSERT a secas borraria con NULL lo que
#: una corrida anterior si habia traido. Estas columnas solo se sobrescriben con un
#: valor; nunca con un hueco. (La venta de Shopify NO esta aqui: Shopify siempre
#: trae todos los dias de la ventana, ceros incluidos.)
COLUMNAS_QUE_NO_SE_BORRAN = ["sesiones", "usuarios", "impresiones", "clics",
                             "posicion_media"]


def _sm_reciente(loader) -> bool:
    """¿Se le pidio el gasto a Supermetrics hace menos de `SM_CADA_HORAS`?

    Con el reloj de la BASE, no el del contenedor. Ante cualquier duda (sin marca,
    consulta fallida) responde que no: pedir de mas cuesta filas, no pedir deja la
    hoja sin inversion."""
    try:
        df = loader.consultar(
            "SELECT actualizado > now() - make_interval(hours => %s) AS reciente "
            "FROM marts.etl_control WHERE modelo = %s", [SM_CADA_HORAS, MODELO_SM])
    except Exception:                                       # noqa: BLE001
        return False
    return bool(df is not None and not df.empty and df["reciente"].iloc[0])


def _sm_marcar(loader) -> None:
    with loader.get_connection() as conn:
        conn.cursor().execute(
            "INSERT INTO marts.etl_control (modelo, actualizado) VALUES (%s, now()) "
            "ON CONFLICT (modelo) DO UPDATE SET actualizado = now()", (MODELO_SM,))
        conn.commit()


def _escribir(loader, df, tabla, pk, resumen, seco, coalesce=None):
    """Escribe una tabla de aterrizaje. Un fallo no aborta las demas.

    `coalesce`: columnas que NO se pisan con NULL (ver `COLUMNAS_QUE_NO_SE_BORRAN`)."""
    if df is None or df.empty:
        resumen.append((tabla, 0, "sin datos"))
        return
    if seco:
        resumen.append((tabla, len(df), "(seco) no escrito"))
        return
    try:
        n = upsert(loader, df, tabla, pk=pk, schema=SCHEMA,
                   coalesce=[c for c in (coalesce or []) if c in df.columns])
        resumen.append((tabla, n, "OK"))
    except Exception as exc:                                # noqa: BLE001
        logging.error("%s: %s", tabla, exc)
        resumen.append((tabla, 0, f"ERROR {exc}"))


def cargar(desde: str | None = None, solo_trm: bool = False,
           seco: bool = False, solo_gasto: bool = False,
           solo_shopify: bool = False, hasta: str | None = None) -> list:
    """Carga todo lo que se pueda. Devuelve el resumen para imprimir."""
    d0, d1 = _ventana(desde, hasta)
    logging.info("Ventana: %s -> %s (el dia en curso NO se carga)", d0, d1)

    loader = DBLoader()
    resumen = []

    # 1) TRM. Va PRIMERO porque la MV del gasto la necesita para convertir: sin
    #    tasa del dia, el gasto convertido saldria NULL.
    #    ⚠ Con `--solo-gasto` se salta, y por eso ese modo es para DEPURAR el
    #    conector, no para dejar el almacen al dia.
    if not (solo_gasto or solo_shopify):
        try:
            _escribir(loader, trm(d0, d1), "bi_trm_dia",
                      pk=["fecha", "moneda_origen", "moneda_destino"], resumen=resumen,
                      seco=seco)
        except Exception as exc:                            # noqa: BLE001
            logging.error("TRM: %s", exc)
            resumen.append(("bi_trm_dia", 0, f"ERROR {exc}"))

    if solo_trm:
        return resumen

    paises, cuentas = _config(loader)
    if paises.empty:
        logging.error("marts.bi_marketing_pais esta vacia: aplicar antes "
                      "sql/marts/31_marketing_dashboards.sql.")
        return resumen
    logging.info("Config: %d paises activos, %d cuentas de publicidad",
                 len(paises), len(cuentas))

    # 2) Gasto publicitario. Supermetrics solo cada `SM_CADA_HORAS` en la corrida
    #    normal; un backfill (`desde`) lo pide siempre.
    if not solo_shopify:
        con_sm = bool(desde) or not _sm_reciente(loader)
        try:
            _escribir(loader, gasto_publicidad(cuentas, d0, d1, con_supermetrics=con_sm),
                      "bi_marketing_gasto_dia",
                      pk=["fecha", "pais", "plataforma"], resumen=resumen, seco=seco)
            if con_sm and not seco and resumen[-1][2] == "OK":
                _sm_marcar(loader)
        except Exception as exc:                            # noqa: BLE001
            logging.error("gasto: %s", exc)
            resumen.append(("bi_marketing_gasto_dia", 0, f"ERROR {exc}"))

    if solo_gasto:
        return resumen

    # 3) Web: las tres fuentes se combinan en una fila por (fecha, pais). Van
    #    juntas a proposito — comparten clave, y escribirlas por separado con
    #    UPSERT haria que la segunda pisara con NULL lo que puso la primera.
    partes = []
    for nombre, fn in (("Shopify", web_shopify), ("GA4", web_ga4),
                       ("Search Console", web_search_console)):
        try:
            p = fn(paises, d0, d1)
            if p is not None and not p.empty:
                partes.append(p.set_index(["fecha", "pais"]))
        except Exception as exc:                            # noqa: BLE001
            logging.error("%s: %s", nombre, exc)
    web = pd.concat(partes, axis=1).reset_index() if partes else pd.DataFrame()
    _escribir(loader, web, "bi_marketing_web_dia",
              pk=["fecha", "pais"], resumen=resumen, seco=seco,
              coalesce=COLUMNAS_QUE_NO_SE_BORRAN)

    # 3b) Las tiendas de paises que aun no estan activos: solo se prueba que su
    #     credencial funcione. No carga nada. Solo en la corrida normal.
    if not desde:
        try:
            _shopify_sondear_inactivos(loader)
        except Exception as exc:                            # noqa: BLE001
            logging.error("sondeo de tiendas inactivas: %s", exc)
        try:
            _pinterest_sondear_inactivas(loader)
        except Exception as exc:                            # noqa: BLE001
            logging.error("sondeo de Pinterest: %s", exc)

    # 4) Atribucion por canal.
    try:
        _escribir(loader, atribucion(paises, d0, d1),
                  "bi_marketing_atribucion_dia",
                  pk=["fecha", "pais", "canal", "fuente"], resumen=resumen, seco=seco)
    except Exception as exc:                                # noqa: BLE001
        logging.error("atribucion: %s", exc)
        resumen.append(("bi_marketing_atribucion_dia", 0, f"ERROR {exc}"))

    return resumen


# ── Carga historica de Shopify, por tramos ────────────────────────────────────

#: Desde cuando tiene que haber venta web. Es el mismo arranque que el gasto
#: publicitario: un mes con inversion y sin venta da un ROAS que no existe.
HISTORIA_DESDE = date(2026, 1, 1)

#: Clave en `marts.etl_control`. Su `ultimo_write` es el PRIMER dia ya cargado: la
#: venta web esta completa de ese dia en adelante.
MODELO_HISTORIA = "marketing_shopify_historia"


def _tramo_historia(marca: date | None, hoy: date,
                    piso: date | None = None) -> tuple[date, date] | None:
    """
    El siguiente tramo que falta, hacia atras, o `None` si ya esta todo.

    Un mes de calendario por corrida. Sin marca, se parte del arranque de la
    ventana normal (`hoy - DIAS_VENTANA`), que es lo que `cargar()` ya mantiene.
    `piso` es hasta donde se puede bajar: `HISTORIA_DESDE`, salvo una fuente que no
    da mas atras (Pinterest, 90 dias).
    """
    piso = piso or HISTORIA_DESDE
    if marca is None:
        marca = hoy - timedelta(days=DIAS_VENTANA)
    if marca <= piso:
        return None
    hasta = marca - timedelta(days=1)
    return max(piso, hasta.replace(day=1)), hasta


def _fuentes_web(paises: pd.DataFrame) -> list[str]:
    """Las fuentes web que hoy tienen con que cargar, en orden estable."""
    fuentes = []
    if _shopify_credenciales(paises)[0]:
        fuentes.append("shopify")
    # ⚠ Solo cuenta una credencial que SE PUEDE USAR. En Railway la variable estuvo
    # meses con una ruta de fichero: darla por buena cambiaria la clave de la marca,
    # recargaria toda la historia SIN GA4, y el dia que la credencial se arreglara
    # ya no quedaria nada por recargar.
    if _google_credencial_usable():
        for nombre, columna, variable in (("ga4", "ga4_property_id", "GA4_PROPERTY_ID"),
                                          ("gsc", "gsc_site_url", "GSC_SITE_URL")):
            if any(_google_id(p, columna, variable) for _, p in paises.iterrows()):
                fuentes.append(nombre)
    return fuentes


def _modelo_historia(fuentes: list[str], paises: list[str]) -> str:
    """
    La clave de la marca de la historia, que DEPENDE de las fuentes conectadas y de
    los paises activos.

    ⚠ Asi, el dia que se conecta GA4 o Search Console, o que se activa un pais (Peru,
    2026-12-03), la clave cambia, no hay marca para ella, y la historia se recarga
    sola con lo nuevo dentro — sin que nadie tenga que acordarse de borrar nada.
    Hasta ese dia la clave solo miraba las fuentes: un pais nuevo se habria quedado
    con los 7 dias de la ventana y la marca diciendo «historia completa».

    Recargar lo que ya estaba no hace dano: es un UPSERT de las mismas cifras.
    """
    return ("marketing_web_historia:" + "+".join(sorted(fuentes))
            + ":" + ",".join(sorted(paises)))


def _marca(loader, modelo: str) -> date | None:
    """El primer dia ya cargado de una historia, o None si no se ha empezado."""
    df = loader.consultar(
        "SELECT ultimo_write::date AS marca FROM marts.etl_control WHERE modelo = %s",
        [modelo])
    if df is not None and not df.empty and not pd.isna(df["marca"].iloc[0]):
        return pd.Timestamp(df["marca"].iloc[0]).date()
    return None


def _marcar(loader, modelo: str, desde: date) -> None:
    with loader.get_connection() as conn:
        conn.cursor().execute(
            "INSERT INTO marts.etl_control (modelo, ultimo_write, actualizado) "
            "VALUES (%s, %s, now()) "
            "ON CONFLICT (modelo) DO UPDATE "
            "SET ultimo_write = EXCLUDED.ultimo_write, actualizado = now()",
            (modelo, desde))
        conn.commit()


#: Prefijo de la marca de la historia del gasto de Meta por la via directa.
MODELO_HISTORIA_META = "marketing_meta_historia"


def _rellenar_historia_meta(loader, cuentas: pd.DataFrame, hoy: date,
                            seco: bool = False) -> tuple | None:
    """
    Carga UN mes hacia atras del gasto de Meta por la Marketing API.

    ⚠⚠ **Existe porque Ecuador y Rep. Dominicana no tenian ni una fila de Meta en
    2026**: Ecuador porque la consulta a Supermetrics con su filtro de objetivo
    devolvia vacio, y Rep. Dominicana porque el plan no la admitia. La carga normal
    solo mira 7 dias, asi que sin esto tendrian inversion de Meta desde el dia que
    se puso el token y cero hacia atras: un ROAS de enero a noviembre inflado.

    Escribe solo Meta (no toca Google ni TikTok) y por la misma clave que la carga
    normal, asi que en Colombia reescribe lo que ya habia con las mismas cifras
    (la paridad fue exacta). La marca depende de las cuentas: al dar de alta una
    cuenta de Meta nueva, su historia se carga sola.

    La marca solo avanza si NINGUNA cuenta fallo. Un mes sin gasto es legitimo.
    """
    if not os.getenv("META_TOKEN"):
        return None
    return _rellenar_historia_gasto(loader, cuentas, hoy, seco, plataforma="Meta",
                                    traer=_gasto_meta, prefijo=MODELO_HISTORIA_META)


#: Prefijo de la marca de la historia del gasto de Pinterest.
MODELO_HISTORIA_PINTEREST = "marketing_pinterest_historia"


def _rellenar_historia_pinterest(loader, cuentas: pd.DataFrame, hoy: date,
                                 seco: bool = False) -> tuple | None:
    """
    Un mes hacia atras del gasto de Pinterest, hasta donde su API deja (90 dias).
    Lo anterior necesita los informes asincronos, que no estan escritos.
    """
    if not all(_pinterest_credencial()):
        return None
    piso = max(HISTORIA_DESDE, hoy - timedelta(days=PINTEREST_DIAS_ATRAS))
    return _rellenar_historia_gasto(
        loader, cuentas, hoy, seco, plataforma="Pinterest", prefijo=MODELO_HISTORIA_PINTEREST,
        traer=lambda c, d, h: _gasto_pinterest(c, d, h, hoy=hoy), piso=piso)


def _rellenar_historia_gasto(loader, cuentas: pd.DataFrame, hoy: date, seco: bool, *,
                             plataforma: str, traer, prefijo: str,
                             piso: date | None = None) -> tuple | None:
    """
    Un tramo de la historia del gasto de UNA plataforma que va directa (sin
    Supermetrics). Escribe solo esa plataforma y por la misma clave que la carga
    normal. La marca depende de las cuentas, asi que una cuenta nueva trae su
    historia sola, y solo avanza si NINGUNA cuenta fallo. Un mes sin gasto es
    legitimo.
    """
    if cuentas.empty:
        return None
    sub = cuentas[cuentas["plataforma"] == plataforma]
    if sub.empty:
        return None
    modelo = prefijo + ":" + ",".join(sorted(sub["cuenta_id"].astype(str)))
    tramo = _tramo_historia(_marca(loader, modelo), hoy, piso)
    if tramo is None:
        return None
    desde, hasta = tramo
    logging.info("Historia de %s (directo): falta desde %s; se carga %s -> %s.",
                 plataforma, piso or HISTORIA_DESDE, desde, hasta)

    filas, errores = traer(sub, desde, hasta)
    if errores:
        logging.warning("  [aviso] historia de %s: el tramo %s -> %s tuvo errores "
                        "(%s). La marca no avanza y se reintenta en la proxima "
                        "corrida.", plataforma, desde, hasta, "; ".join(errores[:3]))
        return None
    if seco:
        return desde, hasta
    if filas:
        upsert(loader, pd.DataFrame(filas), "bi_marketing_gasto_dia",
               pk=["fecha", "pais", "plataforma"], schema=SCHEMA)
    _marcar(loader, modelo, desde)
    logging.info("  historia de %s: %d filas, cargado hasta %s%s.", plataforma,
                 len(filas), desde,
                 " — COMPLETA" if desde <= (piso or HISTORIA_DESDE) else "")
    return desde, hasta


def rellenar_historia(seco: bool = False, hoy: date | None = None) -> tuple | None:
    """
    Carga UN tramo de la historia de Shopify que todavia falta, y avanza la marca.
    (Y, antes, un tramo de la historia de Meta: `_rellenar_historia_meta`.)

    ⚠⚠ **Existe porque la carga normal solo mira 7 dias.** El dia que se conecto
    Shopify (2026-12-02) la hoja tenia la inversion desde enero y la venta de la
    ultima semana: noviembre salia con 6 dias de venta contra 30 de inversion. Y el
    `--desde` solo se puede lanzar entrando al contenedor.

    Se llama desde `run_dw.py` en cada corrida completa. Cada vez carga un mes
    hacia atras, SOLO Shopify (no vuelve a pedir el gasto a Supermetrics), y cuando
    llega a `HISTORIA_DESDE` no hace nada mas: son unas 11 corridas y se apaga solo.

    ⚠⚠ **La marca solo avanza si el tramo se ESCRIBIO.** Un tramo que falla, o que
    vuelve vacio, se reintenta la hora siguiente. Vacio es justo lo que devuelve
    Shopify, sin error, cuando falta `read_all_orders`: avanzar ahi marcaria como
    cargados meses que nadie cargo.
    """
    loader = DBLoader()
    paises, cuentas = _config(loader)
    hoy = hoy or date.today()
    # En su propio try: que un tramo de Meta falle no puede parar la venta web.
    try:
        _rellenar_historia_meta(loader, cuentas, hoy, seco)
    except Exception as exc:                                # noqa: BLE001
        logging.error("historia de Meta: %s", exc)
    try:
        _rellenar_historia_pinterest(loader, cuentas, hoy, seco)
    except Exception as exc:                                # noqa: BLE001
        logging.error("historia de Pinterest: %s", exc)

    fuentes = [] if paises.empty else _fuentes_web(paises)
    if not fuentes:
        return None      # sin credenciales no hay nada que rellenar; `cargar()` ya avisa
    modelo = _modelo_historia(fuentes, list(paises["pais"]))

    tramo = _tramo_historia(_marca(loader, modelo), hoy)
    if tramo is None:
        return None
    desde, hasta = tramo
    logging.info("Historia web (%s): falta desde %s; se carga %s -> %s.",
                 "+".join(fuentes), HISTORIA_DESDE, desde, hasta)

    resumen = cargar(desde=desde.isoformat(), hasta=hasta.isoformat(),
                     solo_shopify=True, seco=seco)
    estado = {tabla: est for tabla, _, est in resumen}.get("bi_marketing_web_dia")
    if estado != "OK":
        logging.warning("  [aviso] historia de Shopify: el tramo %s -> %s NO se "
                        "escribio (%s). La marca no avanza y se reintenta en la "
                        "proxima corrida. Si se repite con «sin datos», falta el "
                        "scope `read_all_orders` en las apps.", desde, hasta, estado)
        return None

    _marcar(loader, modelo, desde)
    logging.info("  historia de Shopify: cargado hasta %s%s.", desde,
                 " — COMPLETA" if desde <= HISTORIA_DESDE else "")
    return desde, hasta


def main():
    ap = argparse.ArgumentParser(description="Carga los datos de la hoja de Marketing.")
    ap.add_argument("--desde", help="Fecha inicial AAAA-MM-DD (backfill).")
    ap.add_argument("--hasta", help="Fecha final AAAA-MM-DD (nunca pasa de ayer).")
    ap.add_argument("--solo-trm", action="store_true",
                    help="Solo la tasa de cambio (no necesita credenciales).")
    ap.add_argument("--solo-gasto", action="store_true",
                    help="Solo el gasto publicitario, para depurar el conector de "
                         "Supermetrics. NO carga la TRM: no deja el almacen al dia.")
    ap.add_argument("--solo-shopify", action="store_true",
                    help="Solo la venta web y la atribucion, para depurar el "
                         "conector de Shopify. NO carga la TRM ni el gasto: no deja "
                         "el almacen al dia.")
    ap.add_argument("--seco", action="store_true", help="No escribe, solo informa.")
    args = ap.parse_args()

    resumen = cargar(desde=args.desde, solo_trm=args.solo_trm, seco=args.seco,
                     solo_gasto=args.solo_gasto, solo_shopify=args.solo_shopify,
                     hasta=args.hasta)

    print("\n" + "=" * 70)
    print(f"RESUMEN - marketing{'  (SECO)' if args.seco else ''}")
    print("=" * 70)
    print(f"{'tabla':<32}{'filas':>10}   estado")
    for tabla, filas, estado in resumen:
        print(f"{tabla:<32}{filas:>10}   {estado}")

    vacias = [t for t, n, _ in resumen if n == 0 and t != "bi_trm_dia"]
    if vacias:
        print("\nLas fuentes sin datos esperan credenciales. Lo que hace falta esta "
              "en marketing-contrato.md, seccion 0 (Fase A).")
    if not args.seco:
        print("\nDespues hay que refrescar las MV:")
        print("  python refrescar_mv_dashboards.py --mv mv_marketing_gasto_dia "
              "--mv mv_marketing_web_dia --mv mv_marketing_atribucion_dia")


if __name__ == "__main__":
    main()
