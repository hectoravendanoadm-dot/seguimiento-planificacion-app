"""
Servidor MCP de Seguimiento y Planificación (SOLO LECTURA).

Permite que Claude Desktop consulte las tareas, proyectos, incidencias, pasos a
producción y documentación de la app, leyendo el mismo Excel que usa la app.
Esta versión no tiene ninguna herramienta que modifique datos.

Claude Desktop lo arranca solo (ver README, sección "Conectar con Claude
Desktop"). No hace falta tener la app abierta.

Para leer el Excel de otra carpeta (por ejemplo, el que usa el .exe en
dist\\SeguimientoPlanificacion\\data), define la variable de entorno
SEGUIMIENTO_DATA_DIR con la ruta de esa carpeta "data".
"""

import contextlib
import os
import sys
import unicodedata
from datetime import date, datetime

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

# MCP se comunica por la salida estándar: cualquier print() de app.py la
# corrompería. Por eso, al importar la app, sus mensajes se desvían a stderr
# (Claude Desktop los guarda en su log).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# Evita que app.py corra su auto-migración al importarse: este servidor es de
# solo lectura y nunca debe modificar el Excel.
os.environ["SEGUIMIENTO_SOLO_LECTURA"] = "1"
with contextlib.redirect_stdout(sys.stderr):
    import app as backend

_data_dir = os.environ.get("SEGUIMIENTO_DATA_DIR", "").strip().strip('"')
if _data_dir:
    backend.DATA_DIR = _data_dir
    backend.EXCEL_PATH = os.path.join(_data_dir, "Seguimiento_y_planificacion.xlsx")
    backend.BACKUP_PATH = os.path.join(_data_dir, "Seguimiento_y_planificacion.backup.xlsx")
    backend.DOCS_DIR = os.path.join(_data_dir, "documentos")
    backend.DIAGRAMS_DIR = os.path.join(_data_dir, "diagramas")

LIMITE_MAXIMO = 200
TEXTO_CORTO = 300
ESTADO_TAREA_COMPLETADA = "Completado"
# Estados que no cuentan como "pendiente" ni como "vencida".
ESTADOS_TAREA_CERRADA = {"Completado", "Cancelado", "Permanente"}
ESTADOS_INCIDENCIA_CERRADA = {"Resuelto", "despriorizado"}

SOLO_LECTURA = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

mcp = FastMCP(
    "seguimiento-planificacion",
    instructions=(
        "Acceso de SOLO LECTURA a la app 'Seguimiento y Planificación' de Hector "
        "(Business Analyst TI, Cencosud / Jumbo Chile). Los datos vienen de su Excel: "
        "tareas (con proyecto, responsable, estado, fechas), proyectos, incidencias, "
        "pasos a producción, documentación y qué está viendo cada dev (módulo Devs). Las fechas están en formato AAAA-MM-DD. "
        "Para identificar un registro usa su 'fila' (fila del Excel). "
        "Antes de proponer una tarea o incidencia nueva a partir de un chat o una "
        "reunión, usa 'buscar' para revisar si ya existe, y 'listar_listas' para usar "
        "los nombres de responsables y productos tal como están registrados. "
        "Esta versión no puede crear ni modificar datos: si te lo piden, explícalo "
        "y entrega la propuesta para que Hector la ingrese en la app."
    ),
)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _norm(texto):
    """Minúsculas y sin tildes, para comparar sin importar cómo se escribió."""
    s = unicodedata.normalize("NFD", str(texto or ""))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return " ".join(s.lower().split())


def _contiene(valor, buscado):
    return not buscado or _norm(buscado) in _norm(valor)


def _leer(funcion, *args):
    """Lee del Excel y traduce los errores típicos a mensajes claros."""
    try:
        return funcion(*args)
    except FileNotFoundError:
        raise RuntimeError(
            f"No se encontró el Excel en {backend.EXCEL_PATH}. Si la app usa otra carpeta "
            "data (por ejemplo la del .exe), configura SEGUIMIENTO_DATA_DIR en Claude Desktop."
        )
    except KeyError as e:
        raise RuntimeError(f"El Excel no tiene la hoja {e}. ¿Es el archivo correcto?")


def _con_fila(registro, columnas, recortar=()):
    """Renombra row_id a 'fila', deja solo las columnas pedidas y acorta textos largos."""
    out = {"fila": registro.get("row_id")}
    for col in columnas:
        v = registro.get(col)
        if col in recortar and isinstance(v, str) and len(v) > TEXTO_CORTO:
            v = v[:TEXTO_CORTO].rstrip() + "… (usa la herramienta 'ver_' para el texto completo)"
        out[col] = v
    return out


def _limitar(filas, limite):
    limite = max(1, min(int(limite or 50), LIMITE_MAXIMO))
    return {"total": len(filas), "mostrados": min(len(filas), limite), "resultados": filas[:limite]}


def _iso(fecha):
    """Fecha en AAAA-MM-DD. Algunas filas antiguas del Excel tienen la fecha
    guardada como texto (ej. "30.06.2026"); también se interpretan."""
    if not fecha:
        return None
    s = str(fecha).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def _en_rango(fecha, desde, hasta):
    if not (desde or hasta):
        return True
    fecha = _iso(fecha)
    if not fecha:
        return False
    return (not desde or fecha >= desde) and (not hasta or fecha <= hasta)


def _hoy():
    return date.today().strftime("%Y-%m-%d")


TAREA_COLS_LISTA = ["ID", "Proyecto", "Tarea", "Subtarea", "Responsable", "Estado", "Prioridad",
                    "% Avance", "Fecha Inicio", "Fecha Fin", "Clave", "Notas"]
INCIDENCIA_COLS_LISTA = ["Fecha de reporte", "Cantidad", "Producto", "Título", "Tipo de incidencia",
                         "Severidad", "Prioridad", "Estado", "Responsable (seguimiento)",
                         "Responsable (desarrollo)", "Ticket Jira", "Fecha de resolución", "Descripción"]


def _tarea_vencida(t):
    return bool(t.get("Fecha Fin")) and str(t["Fecha Fin"]) < _hoy() and t.get("Estado") not in ESTADOS_TAREA_CERRADA


# ---------------------------------------------------------------------------
# Herramientas (todas de solo lectura)
# ---------------------------------------------------------------------------

@mcp.tool(annotations=SOLO_LECTURA)
def resumen_general() -> dict:
    """Panorama rápido: tareas por estado, tareas vencidas, incidencias abiertas
    por estado, pasos a producción de los últimos 30 días y proyectos activos.
    Buen punto de partida para preguntas generales ("¿cómo estoy?")."""
    tareas = _leer(backend.read_tareas)
    incidencias = _leer(backend.read_incidencias)
    pasos = _leer(backend.read_pasos_prod)
    proyectos = _leer(backend.read_proyectos)

    def contar(filas, campo):
        conteo = {}
        for f in filas:
            k = f.get(campo) or "(sin valor)"
            conteo[k] = conteo.get(k, 0) + 1
        return dict(sorted(conteo.items(), key=lambda kv: -kv[1]))

    hace_30 = date.fromordinal(date.today().toordinal() - 30).strftime("%Y-%m-%d")
    abiertas = [i for i in incidencias if i.get("Estado") not in ESTADOS_INCIDENCIA_CERRADA]
    vencidas = [t for t in tareas if _tarea_vencida(t)]
    return {
        "fecha_de_hoy": _hoy(),
        "tareas": {"total": len(tareas), "por_estado": contar(tareas, "Estado"),
                   "vencidas": len(vencidas), "claves": sum(1 for t in tareas if t.get("Clave"))},
        "incidencias": {"total": len(incidencias), "abiertas": len(abiertas),
                        "abiertas_por_estado": contar(abiertas, "Estado")},
        "pasos_a_prod_ultimos_30_dias": sum(1 for p in pasos if (_iso(p.get("Fecha")) or "") >= hace_30),
        "proyectos": [p.get("Nombre") for p in proyectos if p.get("Nombre")],
    }


@mcp.tool(annotations=SOLO_LECTURA)
def listar_tareas(
    proyecto: str = "",
    estado: str = "",
    responsable: str = "",
    prioridad: str = "",
    texto: str = "",
    solo_clave: bool = False,
    solo_vencidas: bool = False,
    excluir_completadas: bool = False,  # también excluye Cancelado y Permanente
    limite: int = 50,
) -> dict:
    """Lista tareas con filtros opcionales (todos sin distinguir mayúsculas ni
    tildes, y por coincidencia parcial). 'texto' busca en Tarea, Subtarea y Notas.
    'solo_vencidas' = Fecha Fin anterior a hoy y Estado distinto de Completado,
    Cancelado o Permanente.
    Las Notas se muestran recortadas; usa ver_tarea para el detalle y el historial."""
    filas = []
    for t in _leer(backend.read_tareas):
        if not (_contiene(t.get("Proyecto"), proyecto) and _contiene(t.get("Estado"), estado)
                and _contiene(t.get("Responsable"), responsable) and _contiene(t.get("Prioridad"), prioridad)):
            continue
        if texto and not any(_contiene(t.get(c), texto) for c in ("Tarea", "Subtarea", "Notas")):
            continue
        if solo_clave and not t.get("Clave"):
            continue
        if solo_vencidas and not _tarea_vencida(t):
            continue
        if excluir_completadas and t.get("Estado") in ESTADOS_TAREA_CERRADA:
            continue
        filas.append(_con_fila(t, TAREA_COLS_LISTA, recortar=("Notas",)))
    return _limitar(filas, limite)


@mcp.tool(annotations=SOLO_LECTURA)
def ver_tarea(fila: int) -> dict:
    """Detalle completo de una tarea (incluye Notas completas, horas e historial
    de cambios 'Log'). 'fila' es el número que devuelve listar_tareas."""
    for t in _leer(backend.read_tareas):
        if t.get("row_id") == fila:
            return _con_fila(t, backend.COLUMNS)
    raise RuntimeError(f"No existe una tarea en la fila {fila}.")


@mcp.tool(annotations=SOLO_LECTURA)
def listar_proyectos() -> list:
    """Proyectos con sus fechas, y cuántas tareas tiene cada uno (total y no completadas)."""
    tareas = _leer(backend.read_tareas)
    out = []
    for p in _leer(backend.read_proyectos):
        nombre = p.get("Nombre")
        suyas = [t for t in tareas if t.get("Proyecto") == nombre]
        out.append({
            "fila": p.get("row_id"), "Nombre": nombre,
            "Fecha Inicio": p.get("Fecha Inicio"), "Fecha Fin": p.get("Fecha Fin"),
            "Mostrar en Roadmap": p.get("Mostrar en Roadmap"),
            "tareas_total": len(suyas),
            "tareas_pendientes": sum(1 for t in suyas if t.get("Estado") not in ESTADOS_TAREA_CERRADA),
        })
    return out


@mcp.tool(annotations=SOLO_LECTURA)
def listar_incidencias(
    estado: str = "",
    producto: str = "",
    responsable: str = "",
    texto: str = "",
    desde: str = "",
    hasta: str = "",
    solo_abiertas: bool = False,
    limite: int = 50,
) -> dict:
    """Lista incidencias con filtros opcionales. 'responsable' busca en ambos
    responsables (seguimiento y desarrollo). 'texto' busca en Título, Descripción
    y Solución aplicada. 'desde'/'hasta' filtran por Fecha de reporte (AAAA-MM-DD).
    'solo_abiertas' excluye Resuelto y despriorizado."""
    filas = []
    for i in _leer(backend.read_incidencias):
        if not (_contiene(i.get("Estado"), estado) and _contiene(i.get("Producto"), producto)):
            continue
        if responsable and not any(_contiene(i.get(c), responsable)
                                   for c in ("Responsable (seguimiento)", "Responsable (desarrollo)")):
            continue
        if texto and not any(_contiene(i.get(c), texto) for c in ("Título", "Descripción", "Solución aplicada")):
            continue
        if not _en_rango(i.get("Fecha de reporte"), desde, hasta):
            continue
        if solo_abiertas and i.get("Estado") in ESTADOS_INCIDENCIA_CERRADA:
            continue
        filas.append(_con_fila(i, INCIDENCIA_COLS_LISTA, recortar=("Descripción",)))
    return _limitar(filas, limite)


@mcp.tool(annotations=SOLO_LECTURA)
def ver_incidencia(fila: int) -> dict:
    """Detalle completo de una incidencia (descripción, solución e historial)."""
    for i in _leer(backend.read_incidencias):
        if i.get("row_id") == fila:
            return _con_fila(i, backend.INCIDENCIAS_COLUMNS)
    raise RuntimeError(f"No existe una incidencia en la fila {fila}.")


@mcp.tool(annotations=SOLO_LECTURA)
def listar_pasos_prod(desde: str = "", hasta: str = "", texto: str = "", limite: int = 100) -> dict:
    """Pasos a producción, del más reciente al más antiguo. 'desde'/'hasta'
    filtran por Fecha (AAAA-MM-DD); 'texto' busca en Tema, Producto, OTC y Ticket Jira."""
    filas = []
    for p in _leer(backend.read_pasos_prod):
        if not _en_rango(p.get("Fecha"), desde, hasta):
            continue
        if texto and not any(_contiene(p.get(c), texto) for c in backend.PASOS_PROD_COLUMNS):
            continue
        fila = _con_fila(p, backend.PASOS_PROD_COLUMNS)
        fila["Fecha"] = _iso(p.get("Fecha")) or p.get("Fecha")
        filas.append(fila)
    filas.sort(key=lambda f: _iso(f.get("Fecha")) or "", reverse=True)
    return _limitar(filas, limite)


@mcp.tool(annotations=SOLO_LECTURA)
def listar_listas() -> dict:
    """Valores oficiales de la app: responsables, productos, tipos de incidencia,
    proyectos, y los estados en uso. Úsalo para escribir los nombres exactamente
    como están registrados (ej. "Fabi" en una reunión puede ser "Fabiola (Dev)")."""
    listas = _leer(backend.read_listas)
    tareas = _leer(backend.read_tareas)
    listas["Proyectos"] = [p.get("Nombre") for p in _leer(backend.read_proyectos) if p.get("Nombre")]
    listas["Estados de tarea (en uso)"] = sorted({t.get("Estado") for t in tareas if t.get("Estado")})
    listas["Prioridades de tarea (en uso)"] = sorted({t.get("Prioridad") for t in tareas if t.get("Prioridad")})
    listas["Estados de incidencia"] = list(backend.INCIDENCIA_ESTADOS)
    return listas


@mcp.tool(annotations=SOLO_LECTURA)
def listar_documentacion(tipo: str = "documentos", texto: str = "", limite: int = 50) -> dict:
    """Registros del módulo Documentación. 'tipo' puede ser "links", "documentos"
    o "diagramas". Devuelve los datos de cada registro (nombre, comentario, autor,
    fecha), no el contenido de los archivos."""
    t = _norm(tipo)
    if t.startswith("link"):
        filas, cols = _leer(backend.read_links), backend.LINKS_COLUMNS
    elif t.startswith("diagram"):
        filas, cols = _leer(backend.read_file_records, backend.DIAGRAMAS_SHEET, backend.DIAGRAMAS_COLUMNS), backend.DIAGRAMAS_COLUMNS
    elif t.startswith("document"):
        filas, cols = _leer(backend.read_file_records, backend.DOCUMENTOS_SHEET, backend.DOCUMENTOS_COLUMNS), backend.DOCUMENTOS_COLUMNS
    else:
        raise RuntimeError('tipo debe ser "links", "documentos" o "diagramas".')
    out = [_con_fila(f, cols) for f in filas if not texto or any(_contiene(f.get(c), texto) for c in cols)]
    return _limitar(out, limite)


@mcp.tool(annotations=SOLO_LECTURA)
def buscar(texto: str, limite_por_tipo: int = 15) -> dict:
    """Busca un texto en tareas, incidencias y pasos a producción a la vez.
    Útil para revisar si algo mencionado en un chat o reunión ya está registrado."""
    if not str(texto).strip():
        raise RuntimeError("Indica un texto para buscar.")
    tareas = [_con_fila(t, ["Proyecto", "Tarea", "Subtarea", "Responsable", "Estado", "Fecha Fin"])
              for t in _leer(backend.read_tareas)
              if any(_contiene(t.get(c), texto) for c in ("Proyecto", "Tarea", "Subtarea", "Notas"))]
    incidencias = [_con_fila(i, ["Fecha de reporte", "Título", "Estado", "Producto", "Ticket Jira"])
                   for i in _leer(backend.read_incidencias)
                   if any(_contiene(i.get(c), texto) for c in ("Título", "Descripción", "Solución aplicada", "Ticket Jira"))]
    pasos = [_con_fila(p, backend.PASOS_PROD_COLUMNS) for p in _leer(backend.read_pasos_prod)
             if any(_contiene(p.get(c), texto) for c in backend.PASOS_PROD_COLUMNS)]
    return {
        "tareas": _limitar(tareas, limite_por_tipo),
        "incidencias": _limitar(incidencias, limite_por_tipo),
        "pasos_a_prod": _limitar(pasos, limite_por_tipo),
    }


@mcp.tool(annotations=SOLO_LECTURA)
def listar_devs(dev: str = "", incluir_terminados: bool = False, limite: int = 100) -> dict:
    """Qué está viendo cada desarrollador (módulo Devs), del más reciente al
    más antiguo. Cada registro trae la tarea enlazada (si tiene) y su ticket
    de Jira. 'dev' filtra por nombre, sin distinguir mayúsculas ni tildes."""
    try:
        registros = _leer(backend.read_devs)
    except RuntimeError:
        registros = []
    tareas = {t.get("ID"): t for t in _leer(backend.read_tareas) if t.get("ID") is not None}
    filas = []
    for r in registros:
        if not _contiene(r.get("Dev"), dev):
            continue
        if not incluir_terminados and r.get("Estado") == "Terminado":
            continue
        t = tareas.get(r.get("ID Tarea"))
        fila = _con_fila(r, backend.DEVS_COLUMNS)
        fila["Tarea enlazada"] = (
            " › ".join(x for x in (t.get("Proyecto"), t.get("Tarea"), t.get("Subtarea")) if x) if t
            else ("(tarea eliminada)" if r.get("ID Tarea") is not None else None)
        )
        filas.append(fila)
    filas.sort(key=lambda f: str(f.get("Desde") or ""), reverse=True)
    return _limitar(filas, limite)


if __name__ == "__main__":
    print(f"[seguimiento-mcp] leyendo {backend.EXCEL_PATH}", file=sys.stderr)
    mcp.run()  # transporte stdio: así lo arranca Claude Desktop
