"""Agente de TiendaSur con LangGraph (PE4): decide, usa el RAG (PE3) y el servidor MCP, y pide aprobación
humana antes de escribir en el sistema.

    decidir -> buscar / consultar  -> vuelven a decidir        (bucle con máximo de pasos)
    decidir -> ejecutar (pausa con interrupt) -> responder
    decidir -> responder | limite                              (cierre)

Comandos (desde la raíz del repo):
    python src/agente.py ejecutar "Quiero devolver el pedido A-1043" --pedido A-1043 --thread cliente-1
    python src/agente.py aprobar  --thread cliente-1 --por tomas      # retoma la conversación pausada
    python src/agente.py rechazar --thread cliente-1 --por tomas --comentario "fuera de plazo"
    python src/agente.py estado   --thread cliente-1
    python src/agente.py diagrama                                     # Mermaid -> docs/grafo.mmd
    python src/agente.py demo                                         # los tres caminos, con el modelo real
"""
import argparse
import asyncio
import json
import operator
import os
import sys
import tempfile
from pathlib import Path
from typing import Annotated, Awaitable, Callable, Literal, Optional

from pydantic import BaseModel, Field, ValidationError
from typing_extensions import TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from motor import (LIMITE_SUPERVISOR, PRECIO_ENTRADA, PRECIO_SALIDA, RAIZ, USUARIOS, Entrada, llamar_modelo)

PROMPT_AGENTE = (RAIZ / "prompts" / "sistema_agente.txt").read_text(encoding="utf-8")
RUTA_CHECKPOINTS = RAIZ / "data" / "checkpoints.db"
RUTA_DIAGRAMA = RAIZ / "docs" / "grafo.mmd"
MAX_PASOS = int(os.getenv("MAX_PASOS") or 6)  # decisiones como máximo por consulta; configurable por entorno o por parámetro

Herramienta = Callable[[dict], Awaitable[dict]]


# ---------------------------------------------------------------- estado y decisión

class Estado(TypedDict):
    """La pizarra del grafo. Guarda resultados chicos (no documentos enteros) para que el checkpoint sea liviano."""
    consulta: str
    id_pedido: str
    canal: str
    usuario: str
    monto: Optional[float]           # si es None, se usa el monto que informa el sistema
    pasos: int                       # decisiones tomadas (contra el máximo)
    decision: Optional[dict]         # última decisión: {accion, razon, motivo_devolucion}
    docs: Optional[dict]             # resultado de buscar_documentos (RAG)
    sistema: Optional[dict]          # resultado de consultar_pedido (MCP)
    accion: Optional[str]            # None | "ejecutada" | "rechazada" | "fallida"
    resultado_accion: Optional[dict]
    respuesta: str
    historial: Annotated[list[str], operator.add]   # reducer: cada nodo agrega líneas, no pisa las anteriores
    costo_usd: Annotated[float, operator.add]       # reducer: suma el costo de las llamadas al modelo


class Decision(BaseModel):
    """Lo único que puede salir del nodo de decisión: cualquier otra cosa no valida y no entra al grafo."""
    accion: Literal["buscar", "consultar", "ejecutar", "responder"]
    razon: str = Field(min_length=3, max_length=300)
    motivo_devolucion: Optional[str] = Field(default=None, max_length=200)    # solo con "ejecutar"
    consulta_busqueda: Optional[str] = Field(default=None, max_length=300)    # solo con "buscar"


def nueva_consulta(consulta: str, id_pedido: str, usuario: str = "lucia", canal: str = "mail",
                   monto: Optional[float] = None) -> Estado:
    return {"consulta": consulta, "id_pedido": id_pedido, "canal": canal, "usuario": usuario, "monto": monto,
            "pasos": 0, "decision": None, "docs": None, "sistema": None, "accion": None,
            "resultado_accion": None, "respuesta": "", "historial": [], "costo_usd": 0.0}


# ---------------------------------------------------------------- decisor (LLM) y herramientas reales

def plata(monto: float) -> str:
    return "$" + f"{monto:,.0f}".replace(",", ".")


def resumen_estado(e: Estado) -> str:
    """Lo que ve el modelo al decidir: qué se pidió y qué ya se hizo (nunca documentos completos)."""
    lineas = [f"<consulta>{e['consulta']}</consulta>", f"Pedido: {e['id_pedido']}", f"Rol de quien consulta: {USUARIOS[e['usuario']]}"]
    d = e["docs"]
    if d is None:
        lineas.append("Documentos: todavía no buscaste.")
    elif d.get("error"):
        lineas.append(f"Documentos: la búsqueda falló ({d['error']}).")
    else:
        lineas.append(f"Documentos: ya buscaste. Sección de la política: {d['seccion_politica']}. "
                      f"Requiere persona: {d['requiere_humano']}. Resumen: {d['respuesta']}")
    s = e["sistema"]
    if s is None:
        lineas.append("Sistema de pedidos: todavía no lo consultaste.")
    elif not s.get("ok"):
        lineas.append(f"Sistema de pedidos: error {s.get('error')} ({s.get('detalle')}).")
    else:
        p = s["pedido"]
        abiertas = [x["id_devolucion"] for x in p["devoluciones"] if x["estado"] == "abierta"]
        lineas.append(f"Sistema de pedidos: estado {p['estado']}, monto {plata(p['monto'])}, "
                      f"devoluciones abiertas: {abiertas or 'ninguna'}.")
    lineas.append(f"Acción de escritura: {e['accion'] or 'todavía no se ejecutó'}.")
    return "<estado>\n" + "\n".join(lineas) + "\n</estado>"


def decisor_llm(e: Estado, llamar=llamar_modelo) -> tuple[Decision, float]:
    """Pide la decisión al modelo, la valida con Pydantic y reintenta una vez con el detalle del error.
    Si tampoco valida, cae a "responder" (deriva a una persona) en vez de romper el grafo."""
    mensajes = [{"role": "user", "content": resumen_estado(e)}]
    costo = 0.0
    for intento in (1, 2):
        texto, uso = llamar(mensajes, PROMPT_AGENTE)
        costo += (uso["entrada"] * PRECIO_ENTRADA + uso["salida"] * PRECIO_SALIDA) / 1e6
        try:
            limpio = texto.strip().removeprefix("```json").strip("`").strip()
            return Decision.model_validate_json(limpio), costo
        except ValidationError as err:
            errores = [{"campo": ".".join(map(str, x["loc"])), "problema": x["msg"]} for x in err.errors()]
            mensajes += [{"role": "assistant", "content": texto or "(vacío)"},
                         {"role": "user", "content": f"La respuesta no validó: {errores}. Devolvé solo el JSON corregido."}]
    return Decision(accion="responder", razon="El modelo no devolvió una decisión válida; se deriva a una persona."), costo


def buscar_documentos(e: Estado) -> tuple[dict, float]:
    """Herramienta de lectura sobre los documentos: el RAG de la PE3, con los permisos del usuario."""
    import rag  # se importa acá: cargar ChromaDB y los embeddings es lento y los tests del grafo no lo necesitan
    monto = e["monto"] if e["monto"] is not None else (e["sistema"]["pedido"]["monto"] if (e["sistema"] or {}).get("ok") else 0)
    # El decisor reformula el pedido como una pregunta sobre la regla (sin números de pedido ni datos del cliente):
    # el RAG recupera mucho mejor así que con el mensaje crudo.
    pregunta = ((e["decision"] or {}).get("consulta_busqueda") or e["consulta"]).strip()
    entrada = Entrada(consulta=pregunta, id_pedido=e["id_pedido"], monto=monto, canal=e["canal"], usuario=e["usuario"])
    r = rag.responder(entrada)
    if not r["ok"]:
        return {"error": r["error"]["tipo"]}, r["costo_usd"]
    s = r["salida"]
    return {"respuesta": s["respuesta_sugerida"], "seccion_politica": s["seccion_politica"],
            "requiere_humano": s["requiere_humano"],
            "fuentes": [f"{f['documento']} > {f['seccion']}" for f in s["fuentes"]]}, r["costo_usd"]


async def herramientas_mcp() -> dict[str, Herramienta]:
    """Conecta con el servidor MCP (stdio) y devuelve cada herramienta como función async -> dict."""
    from langchain_mcp_adapters.client import MultiServerMCPClient
    from cliente_mcp import parametros_servidor
    p = parametros_servidor()
    cliente = MultiServerMCPClient({"tiendasur": {"transport": "stdio", "command": p.command, "args": p.args, "env": p.env}})

    def envolver(herramienta) -> Herramienta:
        async def llamar(argumentos: dict) -> dict:
            try:
                r = await herramienta.ainvoke(argumentos)
            except Exception as err:  # el servidor caído o un error de protocolo no deben romper el grafo
                return {"ok": False, "error": "herramienta", "detalle": f"{type(err).__name__}: {err}"[:200]}
            texto = "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in r) if isinstance(r, list) else str(r)
            try:
                return json.loads(texto)
            except json.JSONDecodeError:  # p. ej. el servidor rechazó los argumentos
                return {"ok": False, "error": "herramienta", "detalle": texto[:200]}
        return llamar

    return {h.name: envolver(h) for h in await cliente.get_tools()}


# ---------------------------------------------------------------- el grafo

def _texto_aprobacion(r) -> dict:
    """La persona responde 'aprobar'/'rechazar' o un dict {decision, aprobador, comentario}."""
    return r if isinstance(r, dict) else {"decision": r}


def construir_grafo(decisor=None, herramientas: Optional[dict[str, Herramienta]] = None, buscar_docs=None,
                    max_pasos: Optional[int] = None, checkpointer=None):
    """Arma y compila el grafo. Todo lo externo se inyecta (decisor, herramientas MCP, búsqueda en documentos),
    así los tests corren sin API. Sin checkpointer usa MemorySaver."""
    decisor = decisor or decisor_llm
    buscar_docs = buscar_docs or buscar_documentos
    limite = MAX_PASOS if max_pasos is None else max_pasos
    cache = {"herramientas": herramientas}

    async def herramienta(nombre: str) -> Herramienta:
        if cache["herramientas"] is None:
            cache["herramientas"] = await herramientas_mcp()
        return cache["herramientas"][nombre]

    # --- nodos: reciben el estado y devuelven solo lo que cambia

    def decidir(e: Estado):
        if e["pasos"] >= limite:  # se corta acá: no se gasta otra llamada al modelo
            return {"decision": {"accion": "limite", "razon": "máximo de pasos alcanzado"},
                    "historial": [f"decidir: límite de {limite} pasos"]}
        try:
            r = decisor(e)
        except Exception as err:  # falla de API, etc.: el grafo sigue por un camino seguro
            r = (Decision(accion="responder", razon=f"No se pudo decidir ({type(err).__name__}); se deriva."), 0.0)
        d, costo = r if isinstance(r, tuple) else (r, 0.0)
        n = e["pasos"] + 1
        return {"pasos": n, "decision": d.model_dump(), "costo_usd": costo,
                "historial": [f"decidir (paso {n}): {d.accion} - {d.razon}"]}

    def buscar(e: Estado):
        docs, costo = buscar_docs(e)
        return {"docs": docs, "costo_usd": costo,
                "historial": [f"buscar_documentos: {'error ' + docs['error'] if docs.get('error') else docs['seccion_politica']}"]}

    async def consultar(e: Estado):
        r = await (await herramienta("consultar_pedido"))({"id_pedido": e["id_pedido"]})
        return {"sistema": r, "historial": [f"consultar_pedido({e['id_pedido']}): "
                                            f"{r['pedido']['estado'] if r.get('ok') else r.get('error')}"]}

    async def ejecutar(e: Estado):
        pedido = e["sistema"]["pedido"]
        params = {"id_pedido": e["id_pedido"],
                  "motivo": ((e["decision"] or {}).get("motivo_devolucion") or e["consulta"])[:200]}
        # Acá se pausa: el grafo queda guardado en el checkpointer hasta que una persona responda.
        # Todo lo que está antes de interrupt() se vuelve a ejecutar al retomar, por eso no escribe nada.
        resp = _texto_aprobacion(interrupt({
            "accion": "crear_devolucion", "parametros": params, "monto": pedido["monto"],
            "requiere_supervisor": pedido["monto"] > LIMITE_SUPERVISOR,
            "pregunta": "¿Aprobás esta acción en el sistema? Respondé 'aprobar' o 'rechazar'."}))
        aprobador = resp.get("aprobador") or e["usuario"]
        if resp.get("decision") != "aprobar":
            return {"accion": "rechazada", "resultado_accion": {"comentario": resp.get("comentario"), "aprobador": aprobador},
                    "historial": [f"ejecutar: rechazada por {aprobador}; no se escribió nada"]}
        if pedido["monto"] > LIMITE_SUPERVISOR and USUARIOS.get(aprobador) != "supervisor":
            return {"accion": "rechazada",
                    "resultado_accion": {"comentario": "el monto supera $150.000 y solo un supervisor puede aprobarlo",
                                         "aprobador": aprobador},
                    "historial": [f"ejecutar: {aprobador} no puede aprobar un monto de {plata(pedido['monto'])}; no se escribió nada"]}
        r = await (await herramienta("crear_devolucion"))(params)
        if r.get("ok"):
            return {"accion": "ejecutada", "resultado_accion": r,
                    "historial": [f"ejecutar: aprobada por {aprobador}; devolución #{r['id_devolucion']} creada"]}
        return {"accion": "fallida", "resultado_accion": r,
                "historial": [f"ejecutar: aprobada por {aprobador} pero el sistema respondió {r.get('error')}"]}

    def responder(e: Estado):
        partes = []
        s, d, r = e["sistema"], e["docs"], e["resultado_accion"] or {}
        if e["accion"] == "ejecutada":
            partes.append(f"Listo: creé la devolución #{r['id_devolucion']} del pedido {e['id_pedido']} (queda abierta para su gestión).")
        elif e["accion"] == "rechazada":
            motivo = f" ({r['comentario']})" if r.get("comentario") else ""
            partes.append(f"No creé la devolución del pedido {e['id_pedido']} porque no fue aprobada por {r.get('aprobador', 'una persona')}{motivo}.")
        elif e["accion"] == "fallida":
            partes.append(f"No pude crear la devolución: {r.get('detalle', r.get('error'))} Lo derivo a una persona.")
        elif s and s.get("ok") and s["pedido"]["estado"] != "entregado" and "devol" in e["consulta"].lower():
            partes.append(f"El pedido {e['id_pedido']} está '{s['pedido']['estado']}': todavía no se puede devolver.")
        if s and s.get("ok") and not e["accion"]:
            p = s["pedido"]
            partes.append(f"Pedido {p['id_pedido']}: {p['estado']}, {plata(p['monto'])}, comprado el {p['fecha_compra']}.")
            abiertas = [f"#{x['id_devolucion']}" for x in p["devoluciones"] if x["estado"] == "abierta"]
            if abiertas:
                partes.append(f"Ya tiene una devolución abierta ({', '.join(abiertas)}): no se crea otra.")
        if s and not s.get("ok") and not e["accion"]:
            partes.append(f"No pude consultar el pedido: {s.get('detalle', s.get('error'))}")
        if not e["accion"] and d and not d.get("error") and d["seccion_politica"] != "SIN_RESPALDO":
            partes.append(d["respuesta"])
        if not partes:
            partes.append("No encontré información suficiente para resolverlo. Lo derivo a una persona.")
        return {"respuesta": " ".join(partes), "historial": ["responder"]}

    def limite_alcanzado(e: Estado):
        return {"respuesta": f"No pude resolverlo en {limite} pasos. Lo derivo a una persona.",
                "historial": ["límite alcanzado"]}

    # --- arista condicional: la decisión del modelo pasa por reglas de código antes de seguir

    def elegir_camino(e: Estado) -> str:
        accion = (e["decision"] or {}).get("accion")
        if accion == "limite":
            return "limite"
        if accion == "ejecutar":
            if e["accion"]:                       # nunca se escribe dos veces
                return "responder"
            s = e["sistema"]
            if s is None:                         # no se actúa sin mirar el pedido
                return "consultar"
            if not s.get("ok") or s["pedido"]["estado"] != "entregado":
                return "responder"                # no hay nada que aprobar: se explica por qué
            return "ejecutar"
        return accion if accion in ("buscar", "consultar") else "responder"

    g = StateGraph(Estado)
    g.add_node("decidir", decidir)
    g.add_node("buscar", buscar)
    g.add_node("consultar", consultar)
    g.add_node("ejecutar", ejecutar)
    g.add_node("responder", responder)
    g.add_node("limite", limite_alcanzado)
    g.add_edge(START, "decidir")
    g.add_conditional_edges("decidir", elegir_camino, ["buscar", "consultar", "ejecutar", "responder", "limite"])
    g.add_edge("buscar", "decidir")
    g.add_edge("consultar", "decidir")
    g.add_edge("ejecutar", "responder")   # la escritura es el último paso: se cuenta lo que pasó
    g.add_edge("responder", END)
    g.add_edge("limite", END)
    return g.compile(checkpointer=checkpointer or MemorySaver())


def diagrama_mermaid(app=None) -> str:
    return (app or construir_grafo(decisor=lambda e: None, herramientas={})).get_graph().draw_mermaid()


# ---------------------------------------------------------------- ejecución: correr, pausar y retomar

def _config(thread: str) -> dict:
    return {"configurable": {"thread_id": thread}}


def pausa_de(resultado: dict) -> Optional[dict]:
    """Lo que el grafo le muestra a la persona si quedó pausado (None si terminó)."""
    pausas = resultado.get("__interrupt__")
    return pausas[0].value if pausas else None


async def correr(app, estado: Estado, thread: str) -> dict:
    return await app.ainvoke(estado, _config(thread))


async def retomar(app, thread: str, decision: str, aprobador: Optional[str] = None, comentario: Optional[str] = None) -> dict:
    """Retoma la conversación pausada con el mismo thread_id."""
    valor = {"decision": decision, "aprobador": aprobador, "comentario": comentario}
    return await app.ainvoke(Command(resume=valor), _config(thread))


def mostrar(resultado: dict):
    pausa = pausa_de(resultado)
    print("Historial:")
    for linea in resultado["historial"]:
        print(f"  - {linea}")
    if pausa:
        print("\nPAUSA: el agente espera aprobación humana.")
        print(json.dumps(pausa, ensure_ascii=False, indent=2))
        print("\nRetomá con:  aprobar --thread <id> --por <usuario>   o   rechazar --thread <id>")
    else:
        print(f"\nRespuesta: {resultado['respuesta']}")
    print(f"\nPasos: {resultado['pasos']}   Costo USD: {resultado['costo_usd']:.6f}")


async def demo():
    """Los tres caminos con el modelo real, sobre una base temporal (no toca data/tiendasur.db)."""
    os.environ["TIENDASUR_DB"] = str(Path(tempfile.mkdtemp()) / "demo.db")
    app = construir_grafo()
    consulta = "Quiero devolver el pedido A-1043, me quedó chico"
    # Primero la rechazada: no escribe nada. Después la aprobada (un pedido con devolución abierta ya no se devuelve de nuevo).
    for titulo, thread, decision, extra in [("RECHAZADA", "demo-rechazada", "rechazar", {"aprobador": "lucia", "comentario": "fuera de lo acordado"}),
                                            ("APROBADA", "demo-aprobada", "aprobar", {"aprobador": "lucia"})]:
        print(f"\n===== {titulo} ({thread}) =====")
        r = await correr(app, nueva_consulta(consulta, "A-1043"), thread)
        print("Pausó con:", json.dumps(pausa_de(r), ensure_ascii=False))
        mostrar(await retomar(app, thread, decision, **extra))
    print("\n===== LÍMITE DE PASOS (max_pasos=2) =====")
    corto = construir_grafo(max_pasos=2, herramientas=None)
    mostrar(await correr(corto, nueva_consulta(consulta, "A-1043"), "demo-limite"))


# ---------------------------------------------------------------- línea de comandos

async def main():
    for f in (sys.stdout, sys.stderr):
        f.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Agente de TiendaSur (LangGraph + MCP)")
    sub = ap.add_subparsers(dest="comando", required=True)
    p = sub.add_parser("ejecutar", help="corre el agente con una consulta; se pausa antes de escribir")
    p.add_argument("consulta")
    p.add_argument("--pedido", default="A-1043")
    p.add_argument("--usuario", default="lucia", choices=sorted(USUARIOS))
    p.add_argument("--canal", default="mail", choices=["mail", "whatsapp"])
    p.add_argument("--monto", type=float, default=None, help="por defecto, el del sistema")
    p.add_argument("--thread", default="cliente-1")
    p.add_argument("--max-pasos", type=int, default=None)
    for nombre in ("aprobar", "rechazar"):
        p = sub.add_parser(nombre, help=f"{nombre} la acción pendiente del thread")
        p.add_argument("--thread", required=True)
        p.add_argument("--por", required=True, choices=sorted(USUARIOS), help="quién decide")
        p.add_argument("--comentario")
        p.add_argument("--max-pasos", type=int, default=None)
    p = sub.add_parser("estado", help="muestra en qué punto quedó un thread")
    p.add_argument("--thread", required=True)
    sub.add_parser("diagrama", help="imprime el grafo en Mermaid y lo guarda en docs/grafo.mmd")
    sub.add_parser("demo", help="los tres caminos (aprobada, rechazada, límite) con el modelo real")
    a = ap.parse_args()

    if a.comando == "diagrama":
        texto = diagrama_mermaid()
        RUTA_DIAGRAMA.parent.mkdir(exist_ok=True)
        RUTA_DIAGRAMA.write_text(texto, encoding="utf-8")
        print(texto)
        return
    if a.comando == "demo":
        return await demo()

    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    RUTA_CHECKPOINTS.parent.mkdir(exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(RUTA_CHECKPOINTS)) as guardado:  # persiste entre procesos
        app = construir_grafo(checkpointer=guardado, max_pasos=getattr(a, "max_pasos", None))
        if a.comando == "ejecutar":
            try:
                Entrada(consulta=a.consulta, id_pedido=a.pedido, monto=a.monto or 0, canal=a.canal, usuario=a.usuario)
            except ValidationError as err:
                print(json.dumps({"ok": False, "error": {"tipo": "entrada", "detalle": [
                    {"campo": ".".join(map(str, x["loc"])), "problema": x["msg"]} for x in err.errors()]}},
                    ensure_ascii=False, indent=2))
                return
            mostrar(await correr(app, nueva_consulta(a.consulta, a.pedido, a.usuario, a.canal, a.monto), a.thread))
        elif a.comando in ("aprobar", "rechazar"):
            pendiente = (await app.aget_state(_config(a.thread))).next
            if pendiente != ("ejecutar",):
                print(f"El thread '{a.thread}' no está esperando aprobación (próximo nodo: {pendiente or 'ninguno'}).")
                return
            mostrar(await retomar(app, a.thread, a.comando, a.por, a.comentario))
        elif a.comando == "estado":
            s = await app.aget_state(_config(a.thread))
            if not s.values:
                print(f"No hay nada guardado para el thread '{a.thread}'.")
                return
            print(f"Thread {a.thread}: próximo nodo = {s.next or 'terminado'}, pasos = {s.values['pasos']}")
            print("Historial:", *[f"  - {x}" for x in s.values["historial"]], sep="\n")


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.WARNING, format="[log] %(message)s")
    try:
        from dotenv import load_dotenv
        load_dotenv(RAIZ / ".env")
    except ImportError:
        pass
    asyncio.run(main())
