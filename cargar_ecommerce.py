"""
cargar_ecommerce.py — CONCILIACIÓN E-COMMERCE: Shopify y Odoo a `marts`, para el cruce de la
intranet (`apps/conciliacion`, pendiente 353 de la intranet).

    Shopify (Admin API GraphQL)  --este módulo-->  marts.bi_shopify_pedido
                                                   marts.bi_shopify_transaccion
    Odoo (XML-RPC)               --este módulo-->  marts.bi_ecommerce_pedido_odoo
                                                   marts.bi_ecommerce_factura_odoo

DDL: `sql/marts/41_ecommerce_conciliacion.sql`. En el cron lo llama `run_dw.py` en el tick de
cierre (una vez por hora), antes del refresco de las MV.

Uso:
    python cargar_ecommerce.py estado                     # hasta dónde llega cada tabla (solo mira)
    python cargar_ecommerce.py cargar                     # lo nuevo desde la última carga
    python cargar_ecommerce.py cargar --seco              # lee las fuentes y cuenta, no escribe
    python cargar_ecommerce.py cargar --completo          # relee todo desde DESDE (a mano)
    python cargar_ecommerce.py comparar --dia 2026-12-16  # relee un día y lo compara con marts

⚠⚠ HISTORIA (2026-12-22). Las cuatro tablas se crearon y se cargaron A MANO el 2026-12-17 desde
el equipo de Sebastián (carga inicial desde el 2025-12-01), y su cargador nunca llegó a GitHub:
la intranet cruzó cinco días contra esa foto. Este módulo se escribió de nuevo leyendo lo que hay
en producción —el esquema, las marcas de `marts.etl_control` y las filas—, así que sigue donde
la carga inicial se quedó: usa las MISMAS claves de `etl_control` y los mismos filtros, y
`comparar` es la prueba de que escribe lo mismo que ella.

Qué entra, medido contra Odoo el 2026-12-22:
- Pedidos de Odoo: los `sale.order` con `shopify_instance_id`, o con `client_order_ref` '#…'
  (5 de 2026 no tienen instancia), desde el 2025-12-01, en cualquier estado.
- Facturas: TODAS las de cliente (`out_invoice` / `out_refund`) desde el 2025-12-01, de
  e-commerce o no, SIN borradores. Una factura B2B no casa con ninguna llave del cruce, y un
  borrador sí haría daño: el cruce lo pondría en la lista de facturas de la partida como si
  fuera una anulada. Por eso, si una factura VUELVE a borrador, se BORRA de la tabla.
- Shopify: los pedidos de la tienda de Colombia (`test:false`) con sus transacciones.

Cómo es incremental: cada fuente se relee desde su última marca (`write_date` de Odoo,
`updatedAt` de Shopify) menos `MARGEN`, y se hace UPSERT por la clave. Releer de más no duplica
nada; releer de menos perdería un cambio, así que el margen va hacia atrás.

⚠ Tres fuentes, tres `try`: si Shopify no responde, Odoo se carga igual y al revés. La intranet
calcula hasta dónde llega el almacén con lo que haya, así que una fuente atrasada se ve allí como
«sin datos del almacén todavía» y no como un descuadre.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pandas as pd

import etl_dw_marts as etl
from classes.db_loader import DBLoader

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

#: Primer día de la réplica: el de la carga inicial del 2026-12-17.
DESDE = date(2025, 12, 1)
#: Cuánto se relee hacia atrás desde la última marca. Cubre relojes que no cuadran al segundo y
#: un cambio escrito mientras corría la carga anterior.
MARGEN = timedelta(hours=2)
#: La tienda de la primera versión (decisión de negocio del 2026-12-17: solo Colombia).
TIENDA = "CO"

#: Las claves de `marts.etl_control`: las mismas que escribió la carga inicial.
WM_SHOPIFY = "ecommerce_shopify_pedidos_co"
WM_PEDIDOS = "ecommerce_odoo_pedidos"
WM_FACTURAS = "ecommerce_odoo_facturas"

T_PEDIDO = "bi_shopify_pedido"
T_TX = "bi_shopify_transaccion"
T_PEDIDO_ODOO = "bi_ecommerce_pedido_odoo"
T_FACTURA = "bi_ecommerce_factura_odoo"

#: Pedidos por página. Medido el 2026-12-22: 50 pedidos con sus transacciones cuestan 23 puntos
#: de 20.000 (la tienda es Plus: repone 1.000 por segundo), así que 100 va sobrado.
SHOPIFY_PAGINA = 100
#: Transacciones por pedido en la consulta de la página. Medido: hasta 15 (p99,9 = 6). Un pedido
#: que llegue al tope se vuelve a pedir solo, con `SHOPIFY_TX_UNO`: nunca se guarda a medias.
SHOPIFY_TX = 50
SHOPIFY_TX_UNO = 250
#: Pedidos por corrida. La carga sigue en la siguiente donde se quedó (van en orden de
#: `updatedAt`), así que el tope solo acota lo que una corrida retiene al cron.
TOPE_SHOPIFY = 20_000

ODOO_PAGINA = 2000
CAMPOS_PEDIDO = ["id", "name", "shopify_order_id", "shopify_order_number", "client_order_ref",
                 "payment_id", "shopify_payment_gateway_id", "shopify_instance_id", "company_id",
                 "state", "invoice_status", "amount_total", "date_order", "write_date"]
CAMPOS_FACTURA = ["id", "name", "move_type", "state", "payment_state", "ref", "invoice_origin",
                  "shopify_payment_ref", "payment_reference", "reversed_entry_id", "amount_total",
                  "amount_total_signed", "invoice_date", "company_id", "write_date"]

COLS_PEDIDO = ["pedido_id", "tienda", "nombre", "creado", "procesado", "actualizado", "cancelado",
               "motivo_cancelacion", "estado_financiero", "origen", "moneda", "total", "subtotal",
               "envio", "descuentos", "impuestos", "reembolsado", "total_actual", "pasarelas"]
COLS_TX = ["transaccion_id", "pedido_id", "tipo", "estado", "pasarela", "monto", "moneda",
           "referencia_pago", "autorizacion", "procesada", "padre_id", "prueba"]
COLS_PEDIDO_ODOO = ["pedido_odoo_id", "nombre", "shopify_order_id", "numero_shopify",
                    "referencia_cliente", "payment_id", "pasarela", "instancia_id", "compania_id",
                    "estado", "estado_facturacion", "total", "fecha_pedido", "write_date"]
COLS_FACTURA = ["factura_id", "nombre", "tipo", "estado", "estado_pago", "referencia", "origen",
                "referencia_pago_shopify", "referencia_pago", "revierte_a_id", "total",
                "total_firmado", "fecha", "compania_id", "write_date"]


# ══ Dominios de Odoo ══════════════════════════════════════════════════════════════════════
def dominio_pedidos() -> list:
    """Los pedidos de la tienda Shopify. ⚠ El `|` de Odoo es PREFIJO y solo abarca los dos
    términos siguientes: el resto del dominio se une con AND implícito."""
    return ["|", ("shopify_instance_id", "!=", False), ("client_order_ref", "=like", "#%"),
            ("date_order", ">=", DESDE.isoformat())]


def dominio_facturas() -> list:
    """Facturas y notas crédito de cliente. SIN filtro de estado a propósito: el incremental
    tiene que VER que una factura volvió a borrador para poder sacarla (ver `separar_borradores`)."""
    return [("move_type", "in", ["out_invoice", "out_refund"]),
            ("invoice_date", ">=", DESDE.isoformat())]


# ══ De Odoo a filas ══════════════════════════════════════════════════════════════════════
def _decimal(v):
    if v is None or v is False:
        return None
    return Decimal(str(v))


def fila_pedido_odoo(r: dict) -> dict:
    return {
        "pedido_odoo_id": int(r["id"]),
        "nombre": r.get("name"),
        "shopify_order_id": r.get("shopify_order_id"),
        "numero_shopify": r.get("shopify_order_number"),
        "referencia_cliente": r.get("client_order_ref"),
        "payment_id": r.get("payment_id"),
        "pasarela": etl.m2o_nombre(r.get("shopify_payment_gateway_id")),
        "instancia_id": etl.m2o_id(r.get("shopify_instance_id")),
        "compania_id": etl.m2o_id(r.get("company_id")),
        "estado": r.get("state"),
        "estado_facturacion": r.get("invoice_status"),
        "total": _decimal(r.get("amount_total")),
        "fecha_pedido": r.get("date_order"),     # UTC sin zona, como lo guarda Odoo
        "write_date": r.get("write_date"),
    }


def fila_factura(r: dict) -> dict:
    return {
        "factura_id": int(r["id"]),
        "nombre": r.get("name"),
        "tipo": r.get("move_type"),
        "estado": r.get("state"),
        "estado_pago": r.get("payment_state"),
        "referencia": r.get("ref"),
        "origen": r.get("invoice_origin"),
        "referencia_pago_shopify": r.get("shopify_payment_ref"),
        "referencia_pago": r.get("payment_reference"),
        "revierte_a_id": etl.m2o_id(r.get("reversed_entry_id")),
        "total": _decimal(r.get("amount_total")),
        "total_firmado": _decimal(r.get("amount_total_signed")),
        "fecha": r.get("invoice_date"),
        "compania_id": etl.m2o_id(r.get("company_id")),
        "write_date": r.get("write_date"),
    }


def separar_borradores(filas: list[dict]) -> tuple[list[dict], list[int]]:
    """(facturas que se guardan, ids que se borran). Un borrador no se guarda nunca, y si ya
    estaba en la tabla es que volvió a borrador: se borra, o el cruce la seguiría dando por
    publicada."""
    guardar = [f for f in filas if f["estado"] != "draft"]
    borrar = [f["factura_id"] for f in filas if f["estado"] == "draft"]
    return guardar, borrar


def leer_odoo(od, modelo: str, dominio: list, campos: list) -> list[dict]:
    """
    Todo lo que cumple el dominio, paginando POR CLAVE (`id > el último leído`).

    ⚠ No por `offset`: sobre un conjunto que cambia mientras se lee, un registro que sale del
    filtro entre dos páginas corre todo hacia atrás y la frontera no se lee nunca, sin error
    (es lo que descuadró el balance de la empresa 8 en noviembre, ver CLAUDE.md).
    """
    filas, ultimo = [], 0
    while True:
        lote = od.search_read(modelo, dominio + [("id", ">", ultimo)], campos,
                              limit=ODOO_PAGINA, order="id asc")
        filas.extend(lote)
        if len(lote) < ODOO_PAGINA:
            return filas
        ultimo = lote[-1]["id"]


# ══ Shopify ═══════════════════════════════════════════════════════════════════════════════
_TX = """
        id kind status formattedGateway paymentId authorizationCode processedAt test
        amountSet { shopMoney { amount currencyCode } }
        parentTransaction { id }
"""

Q_PEDIDOS = ("""
query($cursor: String, $filtro: String!) {
  orders(first: %d, after: $cursor, query: $filtro, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id legacyResourceId name createdAt processedAt updatedAt cancelledAt cancelReason
      displayFinancialStatus sourceName currencyCode paymentGatewayNames
      totalPriceSet { shopMoney { amount } }
      subtotalPriceSet { shopMoney { amount } }
      totalShippingPriceSet { shopMoney { amount } }
      totalDiscountsSet { shopMoney { amount } }
      totalTaxSet { shopMoney { amount } }
      totalRefundedSet { shopMoney { amount } }
      currentTotalPriceSet { shopMoney { amount } }
      transactions(first: %d) { %s }
    }
  }
}""" % (SHOPIFY_PAGINA, SHOPIFY_TX, _TX)).strip()

Q_TX_DE_UN_PEDIDO = ("""
query($id: ID!) { order(id: $id) { transactions(first: %d) { %s } } }
""" % (SHOPIFY_TX_UNO, _TX)).strip()


def _instante(t: datetime) -> str:
    """Un instante para el buscador de Shopify, en UTC y con zona explícita."""
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def filtro_actualizados(desde: datetime) -> str:
    return f"updated_at:>='{_instante(desde)}' AND test:false"


def _monto(nodo: dict, campo: str):
    v = ((nodo.get(campo) or {}).get("shopMoney") or {}).get("amount")
    return None if v is None else Decimal(str(v))


def _gid(gid) -> int | None:
    """'gid://shopify/OrderTransaction/21294615363862' -> 21294615363862."""
    if not gid:
        return None
    return int(str(gid).rsplit("/", 1)[-1])


def fila_pedido_shopify(n: dict, tienda: str = TIENDA) -> dict:
    pasarelas = [p for p in (n.get("paymentGatewayNames") or []) if p]
    return {
        "pedido_id": int(n["legacyResourceId"]),
        "tienda": tienda,
        "nombre": n["name"],
        "creado": n.get("createdAt"),
        "procesado": n.get("processedAt"),
        "actualizado": n.get("updatedAt"),
        "cancelado": n.get("cancelledAt"),
        "motivo_cancelacion": n.get("cancelReason"),
        "estado_financiero": n.get("displayFinancialStatus"),
        "origen": n.get("sourceName"),
        "moneda": n.get("currencyCode"),
        "total": _monto(n, "totalPriceSet"),
        "subtotal": _monto(n, "subtotalPriceSet"),
        "envio": _monto(n, "totalShippingPriceSet"),
        "descuentos": _monto(n, "totalDiscountsSet"),
        "impuestos": _monto(n, "totalTaxSet"),
        "reembolsado": _monto(n, "totalRefundedSet"),
        "total_actual": _monto(n, "currentTotalPriceSet"),
        "pasarelas": " | ".join(pasarelas) or None,
    }


def fila_transaccion(t: dict, pedido_id: int) -> dict:
    dinero = ((t.get("amountSet") or {}).get("shopMoney") or {})
    return {
        "transaccion_id": _gid(t["id"]),
        "pedido_id": pedido_id,
        "tipo": t.get("kind"),
        "estado": t.get("status"),
        # `formattedGateway` y no `gateway`: es el nombre que se ve en el admin y el que guardó la
        # carga inicial ('A Través De Pay U: Tarjetas Crédito Y Más').
        "pasarela": t.get("formattedGateway"),
        "monto": None if dinero.get("amount") is None else Decimal(str(dinero["amount"])),
        "moneda": dinero.get("currencyCode"),
        "referencia_pago": t.get("paymentId"),
        "autorizacion": t.get("authorizationCode"),
        "procesada": t.get("processedAt"),
        "padre_id": _gid((t.get("parentTransaction") or {}).get("id")),
        "prueba": t.get("test"),
    }


def _credencial():
    """(dominio, credencial) de la tienda, o ErrorShopify diciendo qué variable falta."""
    import cargar_marketing as cm

    dominio = os.getenv(f"SHOPIFY_SHOP_{TIENDA}")
    cred = cm.CredencialShopify(token=os.getenv(f"SHOPIFY_TOKEN_{TIENDA}"),
                                client_id=os.getenv(f"SHOPIFY_CLIENT_ID_{TIENDA}"),
                                client_secret=os.getenv(f"SHOPIFY_CLIENT_SECRET_{TIENDA}"))
    if not dominio or not cred.completa:
        raise cm.ErrorShopify(
            f"Shopify {TIENDA}: faltan SHOPIFY_SHOP_{TIENDA} y SHOPIFY_CLIENT_ID_{TIENDA} + "
            f"SHOPIFY_CLIENT_SECRET_{TIENDA} (o SHOPIFY_TOKEN_{TIENDA}). Viven en el servicio "
            f"`analisis_datos` de Railway: en local, `railway run -s analisis_datos`.")
    return dominio, cred


def leer_shopify(filtro: str, tope: int = TOPE_SHOPIFY, pedir=None) -> tuple[list, list, bool]:
    """
    `(pedidos, transacciones, quedan_mas)` de los pedidos que cumplen `filtro`, en orden de
    `updatedAt`. `pedir(consulta, variables) -> data` se inyecta en las pruebas.
    """
    if pedir is None:
        import requests
        import cargar_marketing as cm

        dominio, cred = _credencial()
        sesion = requests.Session()
        token = cm._shopify_token(sesion, dominio, cred, f"Shopify {TIENDA}")

        def pedir(consulta, variables):
            return cm._shopify_pedir(sesion, dominio, token, consulta, variables,
                                     f"Shopify {TIENDA}")

    pedidos: dict[int, dict] = {}
    txs: dict[int, dict] = {}
    cursor = None
    while True:
        datos = pedir(Q_PEDIDOS, {"cursor": cursor, "filtro": filtro})
        conexion = datos.get("orders") or {}
        for n in conexion.get("nodes") or []:
            fila = fila_pedido_shopify(n)
            # Un pedido que cambia mientras se pagina reaparece más adelante: manda la última vez.
            pedidos[fila["pedido_id"]] = fila
            lista = n.get("transactions") or []
            if len(lista) >= SHOPIFY_TX:
                # En el tope puede haber más: se pide ese pedido solo, con el tope alto.
                lista = (pedir(Q_TX_DE_UN_PEDIDO, {"id": n["id"]}).get("order") or {}) \
                    .get("transactions") or []
                if len(lista) >= SHOPIFY_TX_UNO:
                    raise RuntimeError(f"El pedido {n['name']} tiene {len(lista)} transacciones o "
                                       f"más: no se guarda a medias.")
            for t in lista:
                ft = fila_transaccion(t, fila["pedido_id"])
                txs[ft["transaccion_id"]] = ft
        info = conexion.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return list(pedidos.values()), list(txs.values()), False
        if len(pedidos) >= tope:
            return list(pedidos.values()), list(txs.values()), True
        cursor = info.get("endCursor")
        if not cursor:
            raise RuntimeError("Shopify: `hasNextPage` es true y no hay cursor.")


# ══ Marcas (hasta dónde se cargó) ════════════════════════════════════════════════════════
def _a_utc(v) -> datetime | None:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    t = pd.Timestamp(v)
    if pd.isna(t):
        return None
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.to_pydatetime()


def desde_marca(marca, margen: timedelta = MARGEN) -> datetime:
    """Desde dónde releer: la marca menos el margen, nunca antes de `DESDE`."""
    piso = datetime.combine(DESDE, datetime.min.time(), tzinfo=timezone.utc)
    t = _a_utc(marca)
    return piso if t is None else max(piso, t - margen)


def marca(lo: DBLoader, clave: str, tabla: str, columna: str):
    """La marca de `etl_control`; si no la hay, la mayor de la propia tabla."""
    m = etl.get_watermark(lo, clave)
    if m:
        return m
    df = lo.consultar(f"SELECT max({columna}) AS m FROM marts.{tabla}")
    return None if df is None or df.empty else df["m"][0]


def _odoo_texto(t: datetime) -> str:
    """Un instante en el formato del dominio de Odoo: UTC y sin zona."""
    return t.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _mayor(filas: list[dict], columna: str):
    valores = [_a_utc(f[columna]) for f in filas if f.get(columna)]
    return max(valores) if valores else None


# ══ Escritura ══════════════════════════════════════════════════════════════════════════════
def _df(filas: list[dict], columnas: list[str], ahora: datetime) -> pd.DataFrame:
    """⚠ `dtype=object`: con el tipo por defecto, una columna de ids con algún None pasa a float
    y un id de Shopify (~2e13) viajaría como '21294612250902.0'. Y `_loaded_at` va EN el
    DataFrame: el UPSERT solo actualiza las columnas que trae (ver `etl.upsert`)."""
    df = pd.DataFrame([{c: f.get(c) for c in columnas} for f in filas], columns=columnas,
                      dtype=object)
    df["_loaded_at"] = ahora
    return df


def _escribir(lo: DBLoader, filas: list[dict], columnas: list[str], tabla: str, pk: str,
              ahora: datetime) -> int:
    if not filas:
        return 0
    escritas = etl.upsert(lo, _df(filas, columnas, ahora), tabla, pk)
    if escritas < len(filas):
        logging.error("  %s: %d de %d filas no entraron (ver FILA OFENSORA arriba).",
                      tabla, len(filas) - escritas, len(filas))
    return escritas


def _borrar(lo: DBLoader, tabla: str, pk: str, ids: list[int]) -> int:
    if not ids:
        return 0
    with lo.get_connection() as conn:
        cur = conn.cursor()
        cur.execute(f"DELETE FROM marts.{tabla} WHERE {pk} = ANY(%s)", (list(ids),))
        n = cur.rowcount
        conn.commit()
    return n


# ══ Las tres cargas ═══════════════════════════════════════════════════════════════════════
def cargar_shopify(lo: DBLoader, seco: bool = False, completo: bool = False) -> dict:
    desde = desde_marca(None if completo else marca(lo, WM_SHOPIFY, T_PEDIDO, "actualizado"))
    pedidos, txs, quedan = leer_shopify(filtro_actualizados(desde),
                                        tope=10**9 if completo else TOPE_SHOPIFY)
    res = {"desde": desde, "pedidos": len(pedidos), "transacciones": len(txs), "quedan": quedan}
    if not seco:
        ahora = datetime.now(timezone.utc)
        _escribir(lo, pedidos, COLS_PEDIDO, T_PEDIDO, "pedido_id", ahora)
        _escribir(lo, txs, COLS_TX, T_TX, "transaccion_id", ahora)
        etl.set_watermark(lo, WM_SHOPIFY, _mayor(pedidos, "actualizado"), len(pedidos))
    return res


def cargar_pedidos_odoo(lo: DBLoader, od, seco: bool = False, completo: bool = False) -> dict:
    desde = desde_marca(None if completo else marca(lo, WM_PEDIDOS, T_PEDIDO_ODOO, "write_date"))
    filas = [fila_pedido_odoo(r) for r in
             leer_odoo(od, "sale.order", dominio_pedidos() + [("write_date", ">=", _odoo_texto(desde))],
                       CAMPOS_PEDIDO)]
    res = {"desde": desde, "pedidos": len(filas)}
    if not seco:
        _escribir(lo, filas, COLS_PEDIDO_ODOO, T_PEDIDO_ODOO, "pedido_odoo_id",
                  datetime.now(timezone.utc))
        etl.set_watermark(lo, WM_PEDIDOS, _mayor(filas, "write_date"), len(filas))
    return res


def cargar_facturas_odoo(lo: DBLoader, od, seco: bool = False, completo: bool = False) -> dict:
    desde = desde_marca(None if completo else marca(lo, WM_FACTURAS, T_FACTURA, "write_date"))
    filas = [fila_factura(r) for r in
             leer_odoo(od, "account.move", dominio_facturas() + [("write_date", ">=", _odoo_texto(desde))],
                       CAMPOS_FACTURA)]
    guardar, borrar = separar_borradores(filas)
    res = {"desde": desde, "facturas": len(guardar), "borradores": len(borrar)}
    if not seco:
        _escribir(lo, guardar, COLS_FACTURA, T_FACTURA, "factura_id", datetime.now(timezone.utc))
        res["borradas"] = _borrar(lo, T_FACTURA, "factura_id", borrar)
        etl.set_watermark(lo, WM_FACTURAS, _mayor(filas, "write_date"), len(guardar))
    return res


def cargar(seco: bool = False, completo: bool = False) -> bool:
    """
    Las tres cargas, cada una en su `try`. Devuelve True si las tres terminaron.

    `completo` relee TODO desde `DESDE`, sin mirar la marca (a mano, nunca en el cron: son
    ~100.000 filas por fuente). Sirve para reparar, y para traer las ~4.500 facturas de cliente
    que la carga inicial del 2026-12-17 dejó fuera (de la compañía 1 casi todas, 37 con
    referencia '#…' de diciembre de 2025): el incremental solo las verá si Odoo las vuelve a tocar.
    """
    lo = DBLoader()
    ok = True
    try:
        r = cargar_shopify(lo, seco, completo)
        logging.info("Conciliación · Shopify %s desde %s: %d pedidos, %d transacciones%s",
                     TIENDA, _instante(r["desde"]), r["pedidos"], r["transacciones"],
                     " (quedan más: siguen en la próxima corrida)" if r["quedan"] else "")
    except Exception:
        ok = False
        logging.exception("Conciliación · fallo en la carga de Shopify")

    try:
        od = etl.Odoo(*etl.conectar_odoo())
    except Exception:
        logging.exception("Conciliación · no se pudo conectar a Odoo")
        return False
    try:
        r = cargar_pedidos_odoo(lo, od, seco, completo)
        logging.info("Conciliación · pedidos de Odoo desde %s: %d", _odoo_texto(r["desde"]),
                     r["pedidos"])
    except Exception:
        ok = False
        logging.exception("Conciliación · fallo en la carga de pedidos de Odoo")
    try:
        r = cargar_facturas_odoo(lo, od, seco, completo)
        logging.info("Conciliación · facturas de Odoo desde %s: %d (+%d en borrador%s)",
                     _odoo_texto(r["desde"]), r["facturas"], r["borradores"],
                     f", {r['borradas']} sacadas de marts" if r.get("borradas") else "")
    except Exception:
        ok = False
        logging.exception("Conciliación · fallo en la carga de facturas de Odoo")
    return ok


# ══ estado y comparar (solo leen) ═════════════════════════════════════════════════════════
SQL_ESTADO = """
SELECT 'bi_shopify_pedido' AS tabla, count(*) AS filas, max(creado)::text AS ultimo_dato,
       max(actualizado)::text AS ultima_marca FROM marts.bi_shopify_pedido
UNION ALL SELECT 'bi_shopify_transaccion', count(*), max(procesada)::text, NULL
       FROM marts.bi_shopify_transaccion
UNION ALL SELECT 'bi_ecommerce_pedido_odoo', count(*), max(fecha_pedido)::text,
       max(write_date)::text FROM marts.bi_ecommerce_pedido_odoo
UNION ALL SELECT 'bi_ecommerce_factura_odoo', count(*), max(fecha)::text,
       max(write_date)::text FROM marts.bi_ecommerce_factura_odoo
"""


def estado() -> None:
    lo = DBLoader()
    print(lo.consultar(SQL_ESTADO).to_string(index=False))
    claves = [WM_SHOPIFY, WM_PEDIDOS, WM_FACTURAS]
    print(lo.consultar("SELECT modelo, ultimo_write::text, filas, actualizado::text "
                       "FROM marts.etl_control WHERE modelo = ANY(%s) ORDER BY 1",
                       [claves]).to_string(index=False))


def _norma(v):
    """Un valor comparable entre la fuente y `marts`: instantes en UTC, importes a centavos."""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    if isinstance(v, (Decimal, float, int)) and not isinstance(v, bool):
        return Decimal(str(v)).quantize(Decimal("0.01"))
    if isinstance(v, (datetime, pd.Timestamp)):
        return _a_utc(v)
    if isinstance(v, date):
        return v.isoformat()
    texto = str(v)
    if len(texto) >= 19 and texto[4] == "-" and texto[10] in "T ":
        return _a_utc(texto)
    return texto


def diferencias(fuente: list[dict], marts: list[dict], pk: str, columnas: list[str]) -> dict:
    """Qué falta, qué sobra y, columna a columna, cuántas filas no coinciden (con 3 ejemplos)."""
    a = {f[pk]: f for f in fuente}
    b = {int(f[pk]): f for f in marts}
    comunes = sorted(set(a) & set(b))
    por_columna = {}
    for c in columnas:
        if c == pk:
            continue
        malas = [(k, a[k].get(c), b[k].get(c)) for k in comunes
                 if _norma(a[k].get(c)) != _norma(b[k].get(c))]
        if malas:
            por_columna[c] = {"n": len(malas), "ejemplos": malas[:3]}
    return {"fuente": len(a), "marts": len(b), "faltan": sorted(set(a) - set(b))[:10],
            "n_faltan": len(set(a) - set(b)), "sobran": sorted(set(b) - set(a))[:10],
            "n_sobran": len(set(b) - set(a)), "columnas": por_columna}


def _imprimir_diferencias(nombre: str, d: dict) -> None:
    print(f"\n== {nombre}: {d['fuente']} en la fuente, {d['marts']} en marts · "
          f"faltan {d['n_faltan']} {d['faltan']} · sobran {d['n_sobran']} {d['sobran']}")
    if not d["columnas"]:
        print("   todas las columnas coinciden")
    for c, info in d["columnas"].items():
        print(f"   {c}: {info['n']} distintas · ej. {info['ejemplos']}")


def comparar(dia: date) -> None:
    """
    Relee de las fuentes lo de un día y lo compara con `marts`, columna a columna. Es la prueba
    de que este módulo escribe lo mismo que la carga inicial. ⚠ Una fila que cambió en la fuente
    después de cargarse sale distinta y es correcto: mirar `actualizado` / `write_date`.
    """
    from zoneinfo import ZoneInfo

    lo = DBLoader()
    bog = ZoneInfo("America/Bogota")
    ini = datetime.combine(dia, datetime.min.time(), tzinfo=bog)
    fin = ini + timedelta(days=1)

    pedidos, txs, _ = leer_shopify(f"created_at:>='{_instante(ini)}' AND created_at:<'{_instante(fin)}'"
                                   f" AND test:false", tope=10**9)
    ids = [p["pedido_id"] for p in pedidos]
    m_ped = lo.consultar(f"SELECT {', '.join(COLS_PEDIDO)} FROM marts.{T_PEDIDO} "
                         f"WHERE pedido_id = ANY(%s) OR (creado >= %s AND creado < %s)",
                         [ids, ini, fin])
    _imprimir_diferencias("pedidos de Shopify", diferencias(
        pedidos, m_ped.to_dict("records"), "pedido_id", COLS_PEDIDO))
    m_tx = lo.consultar(f"SELECT {', '.join(COLS_TX)} FROM marts.{T_TX} WHERE pedido_id = ANY(%s)",
                        [ids])
    _imprimir_diferencias("transacciones de Shopify", diferencias(
        txs, m_tx.to_dict("records"), "transaccion_id", COLS_TX))

    od = etl.Odoo(*etl.conectar_odoo())
    u_ini, u_fin = _odoo_texto(ini), _odoo_texto(fin)
    filas = [fila_pedido_odoo(r) for r in leer_odoo(
        od, "sale.order", dominio_pedidos() + [("date_order", ">=", u_ini), ("date_order", "<", u_fin)],
        CAMPOS_PEDIDO)]
    m = lo.consultar(f"SELECT {', '.join(COLS_PEDIDO_ODOO)} FROM marts.{T_PEDIDO_ODOO} "
                     f"WHERE fecha_pedido >= %s AND fecha_pedido < %s", [u_ini, u_fin])
    _imprimir_diferencias("pedidos de Odoo", diferencias(
        filas, m.to_dict("records"), "pedido_odoo_id", COLS_PEDIDO_ODOO))

    filas, _ = separar_borradores([fila_factura(r) for r in leer_odoo(
        od, "account.move", dominio_facturas() + [("invoice_date", "=", dia.isoformat())],
        CAMPOS_FACTURA)])
    m = lo.consultar(f"SELECT {', '.join(COLS_FACTURA)} FROM marts.{T_FACTURA} WHERE fecha = %s",
                     [dia])
    _imprimir_diferencias("facturas de Odoo", diferencias(
        filas, m.to_dict("records"), "factura_id", COLS_FACTURA))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="orden", required=True)
    sub.add_parser("estado", help="hasta dónde llega cada tabla (solo mira)")
    c = sub.add_parser("cargar", help="lo nuevo desde la última carga")
    c.add_argument("--seco", action="store_true", help="lee las fuentes y cuenta, no escribe")
    c.add_argument("--completo", action="store_true",
                   help=f"relee todo desde {DESDE}, sin mirar la marca (a mano)")
    k = sub.add_parser("comparar", help="relee un día de las fuentes y lo compara con marts")
    k.add_argument("--dia", type=date.fromisoformat, default=date(2026, 12, 16))
    a = p.parse_args(argv)
    if a.orden == "estado":
        estado()
        return 0
    if a.orden == "comparar":
        comparar(a.dia)
        return 0
    return 0 if cargar(seco=a.seco, completo=a.completo) else 1


if __name__ == "__main__":
    sys.exit(main())
