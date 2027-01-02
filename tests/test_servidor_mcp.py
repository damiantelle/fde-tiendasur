"""Tests del servidor MCP (PE4): levantan el servidor real por stdio, listan las herramientas y las llaman.
No usan la API. La base es un SQLite temporal (se le pasa al servidor por TIENDASUR_DB)."""
import asyncio
import json

import pytest

import agente
import cliente_mcp
import sistema_pedidos
from agente import Decision, nueva_consulta


@pytest.fixture(autouse=True)
def base_temporal(tmp_path, monkeypatch):
    monkeypatch.setenv("TIENDASUR_DB", str(tmp_path / "t.db"))


def llamar(nombre, args):
    herramientas, resultado = asyncio.run(cliente_mcp.listar_y_llamar(nombre, args))
    return herramientas, resultado


def test_lista_las_dos_herramientas_con_descripciones_claras():
    herramientas, _ = llamar(None, None)
    por_nombre = {h.name: h for h in herramientas}
    assert set(por_nombre) == {"consultar_pedido", "crear_devolucion"}
    assert "SOLO LECTURA" in por_nombre["consultar_pedido"].description
    assert "ESCRITURA" in por_nombre["crear_devolucion"].description
    assert set(por_nombre["crear_devolucion"].inputSchema["required"]) == {"id_pedido", "motivo"}
    assert por_nombre["consultar_pedido"].inputSchema["properties"]["id_pedido"]["pattern"] == r"^A-\d{4}$"


def test_consultar_pedido_lee_el_sistema():
    _, r = llamar("consultar_pedido", {"id_pedido": "A-1043"})
    datos = json.loads(r.content[0].text)
    assert datos["ok"] and datos["pedido"]["estado"] == "entregado" and datos["pedido"]["monto"] == 85000


def test_crear_devolucion_escribe_y_persiste_entre_llamadas():
    """Con stdio cada llamada levanta el servidor de nuevo: lo escrito tiene que quedar en SQLite."""
    _, r = llamar("crear_devolucion", {"id_pedido": "A-1043", "motivo": "Me quedó chico"})
    assert json.loads(r.content[0].text)["id_devolucion"] == 1
    _, r = llamar("consultar_pedido", {"id_pedido": "A-1043"})
    assert json.loads(r.content[0].text)["pedido"]["devoluciones"][0]["motivo"] == "Me quedó chico"


def test_errores_de_negocio_son_datos_no_excepciones():
    _, r = llamar("consultar_pedido", {"id_pedido": "A-9999"})
    assert json.loads(r.content[0].text)["error"] == "pedido_inexistente"
    _, r = llamar("crear_devolucion", {"id_pedido": "A-1072", "motivo": "No llegó todavía"})
    assert json.loads(r.content[0].text)["error"] == "pedido_no_entregado"


def test_parametros_invalidos_los_rechaza_el_servidor():
    _, r = llamar("consultar_pedido", {"id_pedido": "1043"})
    assert r.isError
    assert sistema_pedidos.obtener_pedido("A-1043")["devoluciones"] == []


def test_el_grafo_usa_el_servidor_mcp_real_de_punta_a_punta():
    """buscar (falso) -> consultar_pedido y crear_devolucion por MCP/stdio, con la pausa en el medio."""
    docs = lambda e: ({"respuesta": "Se acepta dentro de los 30 días.", "seccion_politica": "POL-1",
                       "requiere_humano": False, "fuentes": []}, 0.0)
    pasos = iter(["buscar", "consultar", "ejecutar"])
    app = agente.construir_grafo(decisor=lambda e: Decision(accion=next(pasos), razon="guion"), buscar_docs=docs)

    async def flujo():
        r = await agente.correr(app, nueva_consulta("Quiero devolver el pedido A-1043", "A-1043"), "mcp-1")
        assert agente.pausa_de(r)["parametros"]["id_pedido"] == "A-1043"
        assert sistema_pedidos.obtener_pedido("A-1043")["devoluciones"] == []
        return await agente.retomar(app, "mcp-1", "aprobar", "lucia")

    r = asyncio.run(flujo())
    assert r["accion"] == "ejecutada"
    assert len(sistema_pedidos.obtener_pedido("A-1043")["devoluciones"]) == 1
