"""Servidor MCP de TiendaSur (PE4). Expone dos herramientas sobre el sistema de pedidos:
    consultar_pedido  (lectura)   y   crear_devolucion  (escritura).

Se levanta solo desde el cliente (transporte stdio): no hace falta ejecutarlo aparte.
    python src/servidor_mcp.py          # queda esperando mensajes MCP por stdin (uso manual)

El contrato (nombres, parámetros, forma de la respuesta) es lo que la PE5 mantiene al reemplazar el
sistema simulado por uno legacy. Cada herramienta devuelve un JSON como texto: {"ok": true, ...} o
{"ok": false, "error": "<código>", "detalle": "<qué pasó>"}; los errores son datos que el agente puede leer."""
import json
import sys
from pathlib import Path
from typing import Annotated

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.fastmcp import FastMCP
from pydantic import Field, ValidationError, TypeAdapter

import sistema_pedidos

mcp = FastMCP("TiendaSur-Sistema")

IdPedido = Annotated[str, Field(pattern=r"^A-\d{4}$", description="Número de pedido, formato A-NNNN (por ejemplo A-1043)")]
Motivo = Annotated[str, Field(min_length=5, max_length=200,
                              description="Motivo de la devolución en una frase, con las palabras del cliente")]


def _json(datos: dict) -> str:
    return json.dumps(datos, ensure_ascii=False)


def _id_valido(id_pedido: str) -> str | None:
    """FastMCP ya valida los tipos; esta segunda barrera evita que un llamado directo rompa el sistema."""
    try:
        TypeAdapter(IdPedido).validate_python(id_pedido)
    except ValidationError:
        return _json({"ok": False, "error": "id_invalido", "detalle": "id_pedido debe tener el formato A-NNNN."})
    return None


@mcp.tool()
def consultar_pedido(id_pedido: IdPedido) -> str:
    """Consulta de SOLO LECTURA: devuelve el estado de un pedido de TiendaSur (cliente, monto, estado,
    fecha de compra, canal) y las devoluciones que ya tiene registradas. Usala antes de crear una devolución
    para confirmar que el pedido existe y fue entregado. No modifica nada."""
    if (e := _id_valido(id_pedido)):
        return e
    pedido = sistema_pedidos.obtener_pedido(id_pedido)
    if pedido is None:
        return _json({"ok": False, "error": "pedido_inexistente", "detalle": f"No existe el pedido {id_pedido}."})
    return _json({"ok": True, "pedido": pedido})


@mcp.tool()
def crear_devolucion(id_pedido: IdPedido, motivo: Motivo) -> str:
    """ESCRITURA: registra una devolución abierta para un pedido ENTREGADO y la deja pendiente de gestión.
    Cambia datos del sistema: usala solo cuando una persona ya aprobó la acción. Falla si el pedido no existe,
    no fue entregado o ya tiene una devolución abierta."""
    if (e := _id_valido(id_pedido)):
        return e
    return _json(sistema_pedidos.crear_devolucion(id_pedido, motivo))


if __name__ == "__main__":
    mcp.run(transport="stdio")
