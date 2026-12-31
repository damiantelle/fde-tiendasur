import argparse
import functools
import json
import logging
import os
import sys
import time
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

RAIZ = Path(__file__).resolve().parent.parent
PROMPT_SISTEMA = (RAIZ / "prompts" / "sistema_clasificacion.txt").read_text(encoding="utf-8")
# El mensaje del cliente va delimitado: es un dato, no una instrucción.
PLANTILLA = ("<consulta>{consulta}</consulta>\nPedido: {id_pedido}\n"
             "Monto: ${monto}\nCanal: {canal}")
MODELO = "claude-haiku-5-5"
PRECIO_ENTRADA, PRECIO_SALIDA = 0.10, 0.50  # USD por 1M tokens (prompts de hasta 100K)
LIMITE_SUPERVISOR = 150_000
# Usuarios del sistema y su rol (PE1: el agente ve el pedido; el supervisor, además, reclamos y reintegros).
# Simula el inicio de sesión: el rol sale de esta tabla, nunca del texto de la consulta ni del modelo.
USUARIOS = {"lucia": "agente", "tomas": "supervisor"}
META_LATENCIA_MS = 3000   # PE1, historia 1: respuesta en 3 s o menos
META_POLITICA_OK = 98     # PE1, KPI técnico: % de respuestas con la política correcta
log = logging.getLogger("motor")

class Canal(str, Enum):
    mail = "mail"
    whatsapp = "whatsapp"

class Categoria(str, Enum):
    estado_pedido = "estado_pedido"
    cambio = "cambio"
    devolucion = "devolucion"
    otra = "otra"

class Entrada(BaseModel):
    consulta: str = Field(min_length=5, max_length=2000)
    id_pedido: str = Field(pattern=r"^A-\d{4}$")
    monto: float = Field(ge=0)
    canal: Canal
    usuario: str = "lucia"

    @field_validator("usuario")
    @classmethod
    def usuario_conocido(cls, v):
        if v not in USUARIOS:
            raise ValueError(f"usuario desconocido; permitidos: {sorted(USUARIOS)}")
        return v

class Salida(BaseModel):
    categoria: Categoria
    respuesta_sugerida: str = Field(min_length=20, max_length=800)
    seccion_politica: str = Field(pattern=r"^(POL-[1-4]|SIN_RESPALDO)$")
    requiere_humano: bool
    confianza: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def sin_respaldo_deriva(self):
        if self.seccion_politica == "SIN_RESPALDO" and not self.requiere_humano:
            raise ValueError("sin respaldo en la política, requiere_humano debe ser true")
        return self

def tipo_error_api(e: Exception) -> str:
    """Traduce la excepción del SDK a un tipo legible."""
    nombre = type(e).__name__
    return {"RateLimitError": "limite_de_uso",
            "APIConnectionError": "conexion",
            "APITimeoutError": "conexion",
            "AuthenticationError": "clave_invalida",
            "PermissionDeniedError": "clave_invalida",
            "InternalServerError": "servidor",
            "OverloadedError": "servidor"}.get(nombre, "api_otro")

@functools.lru_cache(maxsize=1)
def crear_cliente():
    """Un solo cliente por proceso (como en un servicio): importar el SDK y abrir
    la conexión no se cuenta como latencia de cada consulta."""
    import anthropic
    ws = os.getenv("ANTHROPIC_WORKSPACE_ID")  # opcional: solo para claves sin workspace
    return anthropic.Anthropic(
        timeout=30, default_headers={"anthropic-workspace-id": ws} if ws else None)

def llamar_modelo(mensajes, sistema=None):
    cliente = crear_cliente()
    r = cliente.messages.create(
        model=os.getenv("MODELO") or MODELO, max_tokens=2000,
        thinking={"type": "disabled"},  # clasificación simple: sin razonamiento, menos latencia y costo
        system=sistema or PROMPT_SISTEMA, messages=mensajes)
    texto = "".join(b.text for b in r.content if b.type == "text")
    return texto, {"entrada": r.usage.input_tokens, "salida": r.usage.output_tokens}

def modelo_simulado(forzar_error=False):
    """Solo para probar el flujo sin API key. No sirve como medición."""
    def llamar(mensajes):
        malo = forzar_error  # falla en los dos intentos -> error estructurado
        texto = json.dumps({
            "categoria": "devolucion",
            "respuesta_sugerida": "Podés devolverlo dentro de los 30 días de la compra.",
            "seccion_politica": "POL-1",
            "requiere_humano": False,
            "confianza": 80 if malo else 0.9}, ensure_ascii=False)
        return texto, {"entrada": 0, "salida": 0}
    return llamar

def motor(entrada: Entrada, llamar=llamar_modelo, salida_cls=Salida,
          contenido=None, contexto=None) -> dict:
    """Llama al modelo, valida contra salida_cls, reintenta una vez y mide.
    `contenido` reemplaza al mensaje armado con PLANTILLA (lo usa el RAG) y
    `contexto` se pasa al validador de Pydantic."""
    inicio = time.perf_counter()  # la latencia incluye el reintento, si lo hubo
    mensajes = [{"role": "user", "content": contenido or PLANTILLA.format(
        **entrada.model_dump(mode="json"))}]
    tokens = {"entrada": 0, "salida": 0}

    def resultado(ok, intentos, **extra):
        costo = (tokens["entrada"] * PRECIO_ENTRADA + tokens["salida"] * PRECIO_SALIDA) / 1e6
        return {"ok": ok, **extra, "intentos": intentos, "tokens": tokens,
                "costo_usd": round(costo, 6),
                "latencia_ms": round((time.perf_counter() - inicio) * 1000, 1)}

    for intento in (1, 2):
        try:
            texto, uso = llamar(mensajes)
        except Exception as e:  # límite de uso, conexión, clave inválida, etc.
            log.error("error de API: %s", type(e).__name__)
            return resultado(False, intento, error={"tipo": "api", "causa": tipo_error_api(e),
                                                      "detalle": type(e).__name__})
        for k in tokens:
            tokens[k] += uso[k]
        try:
            limpio = texto.strip().removeprefix("```json").strip("`").strip()
            salida = salida_cls.model_validate_json(limpio, context=contexto)
        except ValidationError as e:
            errores = [{"campo": ".".join(map(str, x["loc"])) or "(json completo)",
                        "problema": x["msg"]} for x in e.errors()]
            for x in errores:
                log.warning("intento %d: falló %s (%s)", intento, x["campo"], x["problema"])
            mensajes += [
                {"role": "assistant", "content": texto or "(vacío)"},
                {"role": "user", "content": f"La respuesta no validó: {errores}. Devolvé solo el JSON corregido."}]
            continue
        if entrada.monto > LIMITE_SUPERVISOR:  # regla de negocio: no depende del modelo
            salida.requiere_humano = True
        return resultado(True, intento, salida=salida.model_dump(mode="json"))
    return resultado(False, 2, error={"tipo": "validacion", "detalle": errores})

# consulta, pedido, monto, canal, secciones aceptadas como correctas
CASOS = [
    ("Quiero devolver unas zapatillas que compré hace 10 días", "A-1043", 85000, "whatsapp", {"POL-1", "POL-2"}),
    ("¿Puedo cambiar la campera por un talle más grande?", "A-1050", 120000, "mail", {"POL-3"}),
    ("Quiero devolver todo el pedido, no usé nada", "A-1061", 210000, "mail", {"POL-2", "POL-4"}),
    ("Hola, lo del otro día, ¿se puede o no?", "A-1072", 40000, "whatsapp", {"SIN_RESPALDO"}),
    ("¿Me recomendás una receta para la cena?", "A-1080", 0, "whatsapp", {"SIN_RESPALDO"}),
]

def medir(llamar=llamar_modelo):
    filas = []
    print("| # | Consulta | ¿Validó? | Tokens (e/s) | Costo USD | Latencia ms | Sección (aceptadas) |")
    print("|---|---|---|---|---|---|---|")
    for i, (consulta, pedido, monto, canal, aceptadas) in enumerate(CASOS, 1):
        r = motor(Entrada(consulta=consulta, id_pedido=pedido, monto=monto, canal=canal), llamar)
        filas.append((r, aceptadas))
        seccion = r.get("salida", {}).get("seccion_politica", "-")
        print(f"| {i} | {consulta} | {'Sí' if r['ok'] else 'No'} | {r['tokens']['entrada']}/{r['tokens']['salida']} "
              f"| {r['costo_usd']:.6f} | {r['latencia_ms']} | {seccion} ({'/'.join(sorted(aceptadas))}) |")
    n = len(filas)
    prom = lambda f: sum(f(r) for r, _ in filas) / n
    lat = prom(lambda r: r["latencia_ms"])
    correctas = sum(r.get("salida", {}).get("seccion_politica") in a for r, a in filas)
    pct = 100 * correctas / n
    print(f"\nPromedios: tokens {prom(lambda r: r['tokens']['entrada']):.0f}/{prom(lambda r: r['tokens']['salida']):.0f}, "
          f"costo USD {prom(lambda r: r['costo_usd']):.6f}, latencia {lat:.0f} ms")
    print("\nComparación con las metas de la PE1 (muestra de 5 casos; la PE1 prevé 15 casos de prueba):")
    print(f"- Latencia promedio {lat:.0f} ms vs meta <= {META_LATENCIA_MS} ms: "
          f"{'CUMPLE' if lat <= META_LATENCIA_MS else 'NO CUMPLE'}")
    print(f"- Casos con latencia <= {META_LATENCIA_MS} ms: "
          f"{sum(r['latencia_ms'] <= META_LATENCIA_MS for r, _ in filas)}/{n}")
    print(f"- Política correcta: {correctas}/{n} = {pct:.0f} % vs meta {META_POLITICA_OK} %: "
          f"{'CUMPLE' if pct >= META_POLITICA_OK else 'NO CUMPLE'}")

def main():
    for f in (sys.stdout, sys.stderr):
        f.reconfigure(encoding="utf-8")  # tildes correctas en la consola de Windows
    ap = argparse.ArgumentParser(description="Motor LLM de TiendaSur")
    ap.add_argument("--consulta", default=CASOS[0][0])
    ap.add_argument("--pedido", default=CASOS[0][1])
    ap.add_argument("--monto", type=float, default=CASOS[0][2])
    ap.add_argument("--canal", default=CASOS[0][3])
    ap.add_argument("--usuario", default="lucia")
    ap.add_argument("--medir", action="store_true", help="tabla de 5 consultas y promedios")
    ap.add_argument("--simular", action="store_true", help="respuesta simulada, sin API key")
    ap.add_argument("--forzar-error", action="store_true", help="simulado, falla la validación dos veces")
    a = ap.parse_args()
    llamar = modelo_simulado(a.forzar_error) if (a.simular or a.forzar_error) else llamar_modelo
    if llamar is llamar_modelo:
        crear_cliente()  # calentamiento fuera de la medición
    if a.medir:
        medir(llamar)
        return
    try:
        entrada = Entrada(consulta=a.consulta, id_pedido=a.pedido, monto=a.monto, canal=a.canal, usuario=a.usuario)
    except ValidationError as e:
        errores = [{"campo": ".".join(map(str, x["loc"])), "problema": x["msg"]} for x in e.errors()]
        print(json.dumps({"ok": False, "error": {"tipo": "entrada", "detalle": errores}},
                         ensure_ascii=False, indent=2))
        return
    print(json.dumps(motor(entrada, llamar), ensure_ascii=False, indent=2))

if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="[log] %(message)s")
    try:
        from dotenv import load_dotenv
        load_dotenv(RAIZ / ".env")
    except ImportError:
        pass
    main()
