"""Script cliente para probar el servidor MCP (PE4, "Servidor MCP probado").
Arranca el servidor por stdio, abre una sesión, lista las herramientas y llama a una.

    python src/cliente_mcp.py                              # lista las herramientas y consulta A-1043
    python src/cliente_mcp.py --pedido A-1061
    python src/cliente_mcp.py --devolver A-1043 --motivo "No me gustó el talle"   # llama a la herramienta de escritura
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVIDOR = Path(__file__).resolve().parent / "servidor_mcp.py"


def parametros_servidor() -> StdioServerParameters:
    """Cómo se levanta el servidor. La base de datos se pasa por entorno (tests usan una temporal)."""
    env = {k: os.environ[k] for k in ("TIENDASUR_DB",) if k in os.environ}
    return StdioServerParameters(command=sys.executable, args=[str(SERVIDOR)], env=env)


async def listar_y_llamar(nombre: str | None, argumentos: dict | None):
    async with stdio_client(parametros_servidor()) as (lee, escribe):
        async with ClientSession(lee, escribe) as sesion:
            await sesion.initialize()
            herramientas = (await sesion.list_tools()).tools
            resultado = await sesion.call_tool(nombre, argumentos) if nombre else None
            return herramientas, resultado


async def main():
    for f in (sys.stdout, sys.stderr):
        f.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Cliente de prueba del servidor MCP de TiendaSur")
    ap.add_argument("--pedido", default="A-1043", help="pedido a consultar (herramienta de lectura)")
    ap.add_argument("--devolver", help="pedido para el que se crea una devolución (herramienta de escritura)")
    ap.add_argument("--motivo", default="Prueba desde el cliente MCP")
    a = ap.parse_args()

    if a.devolver:
        nombre, args = "crear_devolucion", {"id_pedido": a.devolver, "motivo": a.motivo}
    else:
        nombre, args = "consultar_pedido", {"id_pedido": a.pedido}
    herramientas, resultado = await listar_y_llamar(nombre, args)

    print(f"Herramientas del servidor ({len(herramientas)}):")
    for h in herramientas:
        parametros = ", ".join(f"{k}: {v.get('type', '?')}" for k, v in h.inputSchema.get("properties", {}).items())
        print(f"- {h.name}({parametros})\n    {' '.join(h.description.split())}")
    print(f"\nLlamada: {nombre}({json.dumps(args, ensure_ascii=False)})")
    if resultado.isError:
        print("El servidor devolvió un error de protocolo:", resultado.content[0].text)
    else:
        print(json.dumps(json.loads(resultado.content[0].text), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
