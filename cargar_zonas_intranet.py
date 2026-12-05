"""
cargar_zonas_intranet.py — LA ZONA DE CADA DEPARTAMENTO: de la intranet a `marts.map_zona`.

Hasta el 2026-12-05 `marts.map_zona` se cargaba a mano con `python cargar_mapeos.py`,
desde un Excel de Drive. Desde ese día la tabla se edita en la intranet (Tableros ->
Grupos de ventas -> Zonas), y este módulo copia lo vigente de allí. Nada más cambia: la
vista `marts.v_lk_tercero` (`sql/marts/24_rol_intranet.sql`) sigue leyendo `map_zona`.

    intranet (GET .../dashboards-ventas/zonas-export/, HTTPS)  -->  marts.map_zona

Uso:
    python cargar_zonas_intranet.py comparar          # solo mira: intranet vs marts
    python cargar_zonas_intranet.py cargar            # copia si algo cambió
    python cargar_zonas_intranet.py cargar --forzar   # salta la guarda de caída

En el cron lo llama `run_dw.py` en CADA tick, antes del refresco de las MV: son unas
decenas de filas y una sola petición, y así un cambio llega a los tableros en ~15 min.

Mismo puente y mismas dos variables que las cargas de cuentas clave:

    INTRANET_CCLAVE_API     la URL de la intranet (https://…, sin barra final)
    INTRANET_CCLAVE_TOKEN   el mismo valor que `CCLAVE_EXPORT_TOKEN` en la intranet

Sin las dos este módulo NO hace nada y lo dice.

Tres guardas, porque equivocarse aquí deja a TODOS los clientes sin zona y a las cuatro
regionales del mayorista sin venta, sin ningún error:

1. Si la intranet devuelve CERO filas, no se toca `marts`. Es el estado de una intranet
   recién desplegada que aún no se sembró (`manage.py sembrar_zonas_departamento`).
2. Si la intranet trae menos de la mitad de las filas que `marts` tiene hoy, no se toca
   (salvo `--forzar`). Mover o quitar unos departamentos es normal; perder la mitad es un
   borrado por error.
3. Si nada cambió, no se escribe.

La escritura es UNA transacción (borrar las filas del canal e insertar las nuevas): los
tableros leen la tabla vieja o la nueva, nunca una a medias.

⚠ Solo se tocan las filas de `categoria = 'MAYORISTA NV'`, que es la única que lee
`v_lk_tercero`. Si un día hay filas de otra categoría, este módulo no las borra.

El contrato está en la intranet: `apps/dashboards/services/zonas.py` (`exportacion()`).
"""
import logging
import os
import sys

sys.path.insert(0, ".")

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

ENV_API = "INTRANET_CCLAVE_API"
ENV_TOKEN = "INTRANET_CCLAVE_TOKEN"
RUTA = "/api/v1/dashboards-ventas/zonas-export/"
#: La categoría con la que `v_lk_tercero` lee `map_zona`. Es parte del contrato.
CATEGORIA = "MAYORISTA NV"
COLUMNAS = ["departamento", "categoria", "zona"]
#: Proporción de filas que puede perderse de una copia a la siguiente sin `--forzar`.
CAIDA_MAXIMA = 0.5


class LecturaIncompleta(RuntimeError):
    """La intranet no dio una tabla utilizable. `marts` no se toca."""


def puente_configurado() -> bool:
    """¿Están las dos variables? Lo usa `cargar_mapeos.py` para no pisar esta tabla."""
    return bool((os.getenv(ENV_API) or "").strip() and (os.getenv(ENV_TOKEN) or "").strip())


def leer_intranet():
    """
    Las filas vigentes: `[(departamento, zona), …]`. `None` si el puente no está encendido.

    Lanza `LecturaIncompleta` ante cualquier cosa que no sea un 200 con la forma esperada.
    """
    base = (os.getenv(ENV_API) or "").strip().rstrip("/")
    token = (os.getenv(ENV_TOKEN) or "").strip()
    if not base or not token:
        return None
    if not base.startswith("https://"):
        # El token viaja en una cabecera: por http iría en claro.
        raise LecturaIncompleta(f"{ENV_API} tiene que empezar por https://")

    import requests          # perezoso: sin el puente encendido no hace falta

    try:
        r = requests.get(f"{base}{RUTA}", timeout=60,
                         headers={"Authorization": f"Bearer {token}",
                                  "Accept": "application/json",
                                  "User-Agent": "etl-zonas"})
    except requests.RequestException as exc:
        # ⚠ Solo el TIPO: el mensaje de requests puede llevar la URL.
        raise LecturaIncompleta(f"no se pudo leer la intranet ({type(exc).__name__})") from exc

    if r.status_code in (401, 403):
        raise LecturaIncompleta(
            f"la intranet rechazó el token ({r.status_code}). ¿{ENV_TOKEN} es el mismo "
            "valor que CCLAVE_EXPORT_TOKEN en el servicio web de la intranet?")
    if r.status_code != 200:
        raise LecturaIncompleta(f"la intranet respondió {r.status_code}")
    try:
        datos = r.json()
    except ValueError as exc:
        # Un 200 con HTML es el SPA de la intranet: la ruta no existe en ese despliegue.
        raise LecturaIncompleta(
            "la respuesta no es JSON. ¿La intranet ya tiene desplegado el endpoint de "
            "zonas?") from exc
    return normalizar(datos)


def normalizar(datos) -> list:
    """
    Del JSON de la intranet a `[(departamento, zona), …]`, ordenado y sin repetidos.

    ⚠ Se comprueba la FORMA antes de usarla: columnas en otro orden o una categoría
    distinta de la esperada significan que el contrato cambió, y copiar a ciegas pondría
    zonas en la columna equivocada sin dar ningún error.
    """
    if not isinstance(datos, dict) or datos.get("columnas") != COLUMNAS:
        raise LecturaIncompleta(
            f"la intranet no devolvió las columnas esperadas {COLUMNAS}: "
            f"{datos.get('columnas') if isinstance(datos, dict) else type(datos).__name__}")
    filas = datos.get("filas")
    if not isinstance(filas, list) or len(filas) != datos.get("total"):
        raise LecturaIncompleta("el número de filas no coincide con `total`")

    por_llave = {}
    for fila in filas:
        if not isinstance(fila, list) or len(fila) != 3:
            raise LecturaIncompleta(f"fila con forma inesperada: {fila!r}")
        departamento, categoria, zona = (str(x or "").strip() for x in fila)
        if categoria != CATEGORIA:
            raise LecturaIncompleta(f"categoría inesperada: {categoria!r}")
        if not departamento or not zona:
            raise LecturaIncompleta(f"fila sin departamento o sin zona: {fila!r}")
        llave = departamento.upper()
        if llave in por_llave:
            # La vista casa por btrim(upper()): dos grafías duplicarían a cada cliente.
            raise LecturaIncompleta(f"el departamento {departamento!r} viene dos veces")
        por_llave[llave] = (departamento, zona)
    return sorted(por_llave.values())


def decidir(nuevas: list, actuales: list, forzar: bool = False) -> tuple:
    """
    `(accion, motivo)` con `accion` en `'cargar' | 'nada' | 'abortar'`. Función pura: es
    lo que protege a `marts` y lo que prueban los tests.
    """
    if not nuevas:
        return "abortar", ("la intranet devolvió cero filas (¿está sin sembrar?). Vaciar "
                           "map_zona dejaría a todos los clientes sin zona.")
    if sorted(nuevas) == sorted(actuales):
        return "nada", "sin cambios"
    if actuales and len(nuevas) < len(actuales) * (1 - CAIDA_MAXIMA) and not forzar:
        return "abortar", (f"la intranet trae {len(nuevas)} filas y marts tiene "
                           f"{len(actuales)}: perder más de la mitad no es una edición "
                           "normal. Revisar y, si es correcto, repetir con --forzar.")
    return "cargar", f"{len(actuales)} -> {len(nuevas)} filas"


def diferencias(nuevas: list, actuales: list) -> list:
    """Qué cambia, en líneas legibles: `Quindío (CO): OCCIDENTE -> CENTRO`."""
    antes = {d.upper(): (d, z) for d, z in actuales}
    ahora = {d.upper(): (d, z) for d, z in nuevas}
    lineas = []
    for k in sorted(set(antes) | set(ahora)):
        a, n = antes.get(k), ahora.get(k)
        if a and n and a[1] != n[1]:
            lineas.append(f"{n[0]}: {a[1]} -> {n[1]}")
        elif n and not a:
            lineas.append(f"{n[0]}: (nuevo) -> {n[1]}")
        elif a and not n:
            lineas.append(f"{a[0]}: {a[1]} -> (sin zona)")
    return lineas


def leer_marts(conn) -> list:
    with conn.cursor() as cur:
        cur.execute("SELECT btrim(departamento), btrim(zona) FROM marts.map_zona "
                    "WHERE btrim(upper(categoria)) = %s AND zona IS NOT NULL", (CATEGORIA,))
        return sorted((d, z) for d, z in cur.fetchall())


def escribir(conn, nuevas: list) -> None:
    """Borra las filas del canal e inserta las nuevas, en UNA transacción."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM marts.map_zona WHERE btrim(upper(categoria)) = %s",
                    (CATEGORIA,))
        cur.executemany(
            "INSERT INTO marts.map_zona (departamento, categoria, zona) VALUES (%s, %s, %s)",
            [(d, CATEGORIA, z) for d, z in nuevas])
    conn.commit()


def cargar(forzar: bool = False, solo_comparar: bool = False) -> bool:
    """Copia a `marts.map_zona` lo vigente de la intranet. `False` si abortó."""
    try:
        nuevas = leer_intranet()
    except LecturaIncompleta as exc:
        logging.error(f"zonas: {exc}. No se toca marts.")
        return False
    if nuevas is None:
        logging.info(f"zonas: faltan {ENV_API} y/o {ENV_TOKEN}; el puente con la intranet "
                     "no está encendido y no se toca nada.")
        return True

    from classes.db_loader import DBLoader   # perezoso: los tests no necesitan Postgres

    with DBLoader().get_connection() as conn:
        actuales = leer_marts(conn)
        accion, motivo = decidir(nuevas, actuales, forzar=forzar)
        for linea in diferencias(nuevas, actuales):
            logging.info(f"zonas: {linea}")
        if accion == "abortar":
            logging.error(f"zonas: {motivo} No se toca marts.")
            return False
        if accion == "nada" or solo_comparar:
            logging.info(f"zonas: {motivo}" + (" (solo comparar)" if solo_comparar else ""))
            return True
        escribir(conn, nuevas)
        logging.info(f"zonas: map_zona actualizada ({motivo}).")
    return True


def main() -> None:
    args = sys.argv[1:]
    if not args or args[0] not in ("comparar", "cargar"):
        print(__doc__)
        sys.exit(2)
    ok = cargar(forzar="--forzar" in args, solo_comparar=args[0] == "comparar")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
