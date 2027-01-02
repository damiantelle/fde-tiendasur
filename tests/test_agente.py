"""Tests del agente (PE4). No usan la API ni los documentos: el decisor es un guion fijo, la búsqueda en
documentos es falsa y las herramientas MCP son el sistema simulado real (SQLite temporal) sin pasar por stdio."""
import asyncio
import json

import pytest

import agente
import sistema_pedidos
from agente import Decision, nueva_consulta


@pytest.fixture(autouse=True)
def base_temporal(tmp_path, monkeypatch):
    monkeypatch.setenv("TIENDASUR_DB", str(tmp_path / "t.db"))


def herramientas_falsas():
    """Mismas funciones que expone el servidor MCP, llamadas directo."""
    async def consultar(a):
        p = sistema_pedidos.obtener_pedido(a["id_pedido"])
        return {"ok": True, "pedido": p} if p else {"ok": False, "error": "pedido_inexistente", "detalle": "no existe"}

    async def crear(a):
        return sistema_pedidos.crear_devolucion(a["id_pedido"], a["motivo"])
    return {"consultar_pedido": consultar, "crear_devolucion": crear}


def docs_falsos(e):
    return {"respuesta": "Las devoluciones se aceptan dentro de los 30 días.", "seccion_politica": "POL-1",
            "requiere_humano": False, "fuentes": ["politica_devoluciones.pdf > POL-1"]}, 0.0


def guion(*acciones):
    """Decisor que devuelve las acciones en orden; si se acaban, repite la última (bucle sin fin a propósito)."""
    it = iter(acciones)
    ultima = {}

    def decisor(e):
        ultima["a"] = next(it, ultima.get("a", acciones[-1]))
        return Decision(accion=ultima["a"], razon="guion de prueba", motivo_devolucion="me quedó chico")
    return decisor


def armar(decisor, **kw):
    return agente.construir_grafo(decisor=decisor, herramientas=herramientas_falsas(), buscar_docs=docs_falsos, **kw)


def correr(app, consulta="Quiero devolver el pedido A-1043", pedido="A-1043", thread="t1", **kw):
    return asyncio.run(agente.correr(app, nueva_consulta(consulta, pedido, **kw), thread))


def retomar(app, thread="t1", decision="aprobar", por="lucia"):
    return asyncio.run(agente.retomar(app, thread, decision, por))


CAMINO_COMPLETO = ("buscar", "consultar", "ejecutar")


def test_pausa_antes_de_escribir_y_muestra_parametros():
    app = armar(guion(*CAMINO_COMPLETO))
    r = correr(app)
    pausa = agente.pausa_de(r)
    assert pausa["accion"] == "crear_devolucion"
    assert pausa["parametros"] == {"id_pedido": "A-1043", "motivo": "me quedó chico"}
    assert sistema_pedidos.obtener_pedido("A-1043")["devoluciones"] == []  # todavía no se escribió nada


def test_aprobada_ejecuta_y_lo_cuenta():
    app = armar(guion(*CAMINO_COMPLETO))
    correr(app)
    r = retomar(app, decision="aprobar")
    assert agente.pausa_de(r) is None
    assert r["accion"] == "ejecutada"
    assert "creé la devolución #1" in r["respuesta"]
    assert len(sistema_pedidos.obtener_pedido("A-1043")["devoluciones"]) == 1


def test_rechazada_no_ejecuta_y_se_lo_cuenta_al_usuario():
    app = armar(guion(*CAMINO_COMPLETO))
    correr(app)
    r = retomar(app, decision="rechazar")
    assert r["accion"] == "rechazada"
    assert "No creé la devolución" in r["respuesta"]
    assert sistema_pedidos.obtener_pedido("A-1043")["devoluciones"] == []


def test_monto_alto_solo_lo_aprueba_un_supervisor():
    app = armar(guion(*CAMINO_COMPLETO))
    correr(app, pedido="A-1061", consulta="Quiero devolver todo el pedido A-1061")
    r = retomar(app, decision="aprobar", por="lucia")  # agente: no puede
    assert r["accion"] == "rechazada" and "supervisor" in r["respuesta"]
    assert sistema_pedidos.obtener_pedido("A-1061")["devoluciones"] == []
    app2 = armar(guion(*CAMINO_COMPLETO))
    correr(app2, pedido="A-1061", consulta="Quiero devolver todo el pedido A-1061", thread="t2")
    assert retomar(app2, thread="t2", decision="aprobar", por="tomas")["accion"] == "ejecutada"


def test_se_retoma_con_el_mismo_thread_y_los_threads_son_independientes():
    app = armar(guion(*CAMINO_COMPLETO))
    correr(app, thread="cliente-1")
    assert app.get_state({"configurable": {"thread_id": "cliente-1"}}).next == ("ejecutar",)
    assert app.get_state({"configurable": {"thread_id": "otro"}}).next == ()  # otro thread: sin historia
    # un thread nuevo recorre su propio camino sin tocar al pausado
    app2 = armar(guion("responder"))
    r = correr(app2, consulta="¿Cuál es el estado de mi pedido?", thread="cliente-2")
    assert agente.pausa_de(r) is None
    assert app.get_state({"configurable": {"thread_id": "cliente-1"}}).next == ("ejecutar",)
    assert retomar(app, thread="cliente-1")["accion"] == "ejecutada"


def test_pausa_y_retoma_sobrevive_a_un_checkpointer_en_disco(tmp_path):
    """Como en la línea de comandos: dos 'procesos' distintos (dos grafos) comparten el thread por el archivo."""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    ruta = str(tmp_path / "cp.db")

    async def paso1():
        async with AsyncSqliteSaver.from_conn_string(ruta) as cp:
            return await agente.correr(armar(guion(*CAMINO_COMPLETO), checkpointer=cp),
                                       nueva_consulta("Quiero devolver el pedido A-1043", "A-1043"), "persistente")

    async def paso2():
        async with AsyncSqliteSaver.from_conn_string(ruta) as cp:
            return await agente.retomar(armar(guion("responder"), checkpointer=cp), "persistente", "aprobar", "lucia")

    assert agente.pausa_de(asyncio.run(paso1()))
    assert asyncio.run(paso2())["accion"] == "ejecutada"


@pytest.mark.parametrize("maximo", [1, 3, 5])
def test_el_bucle_termina_en_el_maximo_con_mensaje_claro(maximo):
    app = armar(guion("buscar"), max_pasos=maximo)  # el decisor nunca termina solo
    r = correr(app, consulta="¿Hacen envíos a Marte?")
    assert r["pasos"] == maximo
    assert r["respuesta"] == f"No pude resolverlo en {maximo} pasos. Lo derivo a una persona."
    assert r["historial"][-1] == "límite alcanzado"


def test_sin_aprobar_nunca_se_escribe_aunque_el_decisor_insista():
    app = armar(guion("consultar", "ejecutar", "ejecutar", "ejecutar"), max_pasos=6)
    r = correr(app)
    assert agente.pausa_de(r)
    assert sistema_pedidos.obtener_pedido("A-1043")["devoluciones"] == []


def test_no_escribe_dos_veces():
    app = armar(guion("consultar", "ejecutar", "ejecutar"))
    correr(app)
    r = retomar(app, decision="aprobar")
    assert r["accion"] == "ejecutada"
    assert len(sistema_pedidos.obtener_pedido("A-1043")["devoluciones"]) == 1


def test_ejecutar_sin_consultar_antes_pasa_por_el_sistema():
    r = correr(armar(guion("ejecutar", "ejecutar")))
    assert r["historial"][1].startswith("consultar_pedido")
    assert agente.pausa_de(r)


def test_pedido_no_entregado_no_pide_aprobacion():
    r = correr(armar(guion("consultar", "ejecutar")), pedido="A-1072", consulta="Quiero devolver el pedido A-1072")
    assert agente.pausa_de(r) is None
    assert "todavía no se puede devolver" in r["respuesta"]


def test_pedido_inexistente_se_explica_y_no_rompe():
    r = correr(armar(guion("consultar", "responder")), pedido="A-9999")
    assert "No pude consultar el pedido" in r["respuesta"]


def test_error_del_sistema_tras_aprobar_se_informa():
    app = armar(guion(*CAMINO_COMPLETO))
    correr(app)
    sistema_pedidos.crear_devolucion("A-1043", "otra persona la abrió mientras esperaba")  # cambió mientras estaba pausado
    r = retomar(app)
    assert r["accion"] == "fallida" and "ya tiene la devolución abierta" in r["respuesta"]


def test_decision_invalida_del_modelo_deriva_sin_romper_el_grafo():
    respuestas = iter(["no es json", '{"accion": "borrar_todo", "razon": "x"}'])
    llamar = lambda mensajes, sistema: (next(respuestas), {"entrada": 10, "salida": 5})
    decisor = lambda e: agente.decisor_llm(e, llamar)
    r = correr(armar(decisor))
    assert r["pasos"] == 1
    assert "derivo a una persona" in r["respuesta"]


def test_decision_se_corrige_con_el_reintento():
    respuestas = iter(["no es json", json.dumps({"accion": "responder", "razon": "consulta ajena a la tienda"})])
    llamar = lambda mensajes, sistema: (next(respuestas), {"entrada": 10, "salida": 5})
    d, costo = agente.decisor_llm(nueva_consulta("¿Me recomendás una receta?", "A-1080"), llamar)
    assert d.accion == "responder" and costo > 0


def test_falla_de_la_api_en_el_decisor_deriva():
    def roto(e):
        raise ConnectionError("sin red")
    r = correr(armar(roto))
    assert "derivo a una persona" in r["respuesta"]


def test_diagrama_mermaid_tiene_todos_los_nodos():
    texto = agente.diagrama_mermaid()
    for nodo in ("decidir", "buscar", "consultar", "ejecutar", "responder", "limite"):
        assert nodo in texto
    assert "-.->" in texto  # aristas condicionales


def test_pedido_con_devolucion_abierta_lo_informa():
    sistema_pedidos.crear_devolucion("A-1043", "ya la pidió antes")
    r = correr(armar(guion("consultar", "responder")))
    assert "Ya tiene una devolución abierta (#1)" in r["respuesta"]
