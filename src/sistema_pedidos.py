"""Sistema simulado del cliente (PE4): pedidos y devoluciones en SQLite.

Hace de "sistema de gestión" de TiendaSur. Lo usa el servidor MCP y nadie más: el agente nunca toca
esta base directamente. En la PE5 se reemplaza por un sistema legacy sin cambiar el contrato del servidor.
La ruta sale de TIENDASUR_DB (para tests) o es data/tiendasur.db. Se crea sola con datos de ejemplo."""
import os
import sqlite3
from contextlib import closing
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent

# id, cliente, monto (ARS), estado, fecha de compra, canal (datos ficticios)
PEDIDOS_SEMILLA = [
    ("A-1043", "C-0457", 85000, "entregado", "2026-12-20", "whatsapp"),
    ("A-1050", "C-0611", 120000, "entregado", "2026-12-18", "mail"),
    ("A-1061", "C-0902", 210000, "entregado", "2026-12-15", "mail"),
    ("A-1072", "C-0233", 40000, "en_camino", "2026-12-29", "whatsapp"),
    ("A-1080", "C-0788", 15000, "preparando", "2026-12-31", "whatsapp"),
]

ESQUEMA = """
CREATE TABLE IF NOT EXISTS pedidos (
    id_pedido TEXT PRIMARY KEY, id_cliente TEXT NOT NULL, monto REAL NOT NULL,
    estado TEXT NOT NULL, fecha_compra TEXT NOT NULL, canal TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devoluciones (
    id_devolucion INTEGER PRIMARY KEY AUTOINCREMENT, id_pedido TEXT NOT NULL REFERENCES pedidos(id_pedido),
    motivo TEXT NOT NULL, estado TEXT NOT NULL DEFAULT 'abierta',
    creada_en TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
"""


def ruta_db() -> Path:
    return Path(os.getenv("TIENDASUR_DB") or RAIZ / "data" / "tiendasur.db")


def conectar() -> sqlite3.Connection:
    """Abre la base (y la crea con los datos de ejemplo si no existe). Cada llamada abre su conexión:
    con MCP por stdio el servidor puede levantarse de nuevo en cada consulta, y lo guardado persiste."""
    ruta = ruta_db()
    ruta.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(ruta)
    con.row_factory = sqlite3.Row
    con.executescript(ESQUEMA)
    if con.execute("SELECT COUNT(*) FROM pedidos").fetchone()[0] == 0:
        con.executemany("INSERT INTO pedidos VALUES (?,?,?,?,?,?)", PEDIDOS_SEMILLA)
        con.commit()
    return con


def obtener_pedido(id_pedido: str) -> dict | None:
    """El pedido con sus devoluciones, o None si no existe."""
    with closing(conectar()) as con:
        fila = con.execute("SELECT * FROM pedidos WHERE id_pedido = ?", (id_pedido,)).fetchone()
        if fila is None:
            return None
        devs = con.execute("SELECT id_devolucion, motivo, estado, creada_en FROM devoluciones "
                           "WHERE id_pedido = ? ORDER BY id_devolucion", (id_pedido,)).fetchall()
        return {**dict(fila), "devoluciones": [dict(d) for d in devs]}


def crear_devolucion(id_pedido: str, motivo: str) -> dict:
    """Registra una devolución abierta. Devuelve {"ok": True, ...} o {"ok": False, "error": código}."""
    with closing(conectar()) as con:
        pedido = con.execute("SELECT estado FROM pedidos WHERE id_pedido = ?", (id_pedido,)).fetchone()
        if pedido is None:
            return {"ok": False, "error": "pedido_inexistente", "detalle": f"No existe el pedido {id_pedido}."}
        if pedido["estado"] != "entregado":
            return {"ok": False, "error": "pedido_no_entregado",
                    "detalle": f"El pedido {id_pedido} está '{pedido['estado']}': solo se devuelven pedidos entregados."}
        abierta = con.execute("SELECT id_devolucion FROM devoluciones WHERE id_pedido = ? AND estado = 'abierta'",
                              (id_pedido,)).fetchone()
        if abierta:
            return {"ok": False, "error": "devolucion_duplicada",
                    "detalle": f"El pedido {id_pedido} ya tiene la devolución abierta #{abierta['id_devolucion']}."}
        cur = con.execute("INSERT INTO devoluciones (id_pedido, motivo) VALUES (?, ?)", (id_pedido, motivo))
        con.commit()
        return {"ok": True, "id_devolucion": cur.lastrowid, "id_pedido": id_pedido, "estado": "abierta"}
