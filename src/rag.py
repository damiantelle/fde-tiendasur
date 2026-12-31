"""RAG con permisos y búsqueda híbrida (PE3).

Comandos (desde la raíz del repo):
    python src/rag.py ingestar                 # lee documentos/ y llena ChromaDB (configuraciones A y B)
    python src/rag.py buscar "consulta" --usuario lucia [--modo hibrido|vectorial|lexico]
    python src/rag.py comparar                 # híbrida contra solo vectorial (consultas con código exacto)
    python src/rag.py responder "consulta" --usuario lucia --pedido A-1043 --monto 85000 --canal mail
    python src/rag.py medir [--k 3] [--completo]
"""
import argparse
import functools
import hashlib
import json
import re
import sys
import time
import unicodedata
from pathlib import Path

import chromadb
from pydantic import BaseModel, Field, ValidationError, ValidationInfo, model_validator
from pypdf import PdfReader
from rank_bm25 import BM25Okapi

from motor import RAIZ, USUARIOS, Entrada, Salida, crear_cliente, llamar_modelo, motor

DOCUMENTOS = RAIZ / "documentos"
RUTA_DB = RAIZ / "data" / "chroma"
PREGUNTAS = RAIZ / "tests" / "preguntas_prueba.json"
PROMPT_RAG = (RAIZ / "prompts" / "sistema_rag.txt").read_text(encoding="utf-8")
PLANTILLA_RAG = ("<fragmentos>\n{fragmentos}\n</fragmentos>\n\n<consulta>{consulta}</consulta>\n"
                 "Pedido: {id_pedido}\nMonto: ${monto}\nCanal: {canal}\nRol de quien consulta: {rol}")

ROLES = ("agente", "supervisor")
# Dos configuraciones de fragmentado (en palabras) para comparar en la medición top-k.
CONFIGS = {"A": {"tamano": 50, "solapamiento": 5}, "B": {"tamano": 150, "solapamiento": 15}}
CONFIG_ACTIVA = "A"
K_RESPUESTA = 4          # fragmentos que llegan al modelo
PROFUNDIDAD = 20         # candidatos de cada búsqueda antes de fusionar
RRF_K = 60
# Puerta de evidencia: solo corta lo claramente ajeno al caso (ahorra la llamada al modelo). Calibrada con las
# 10 preguntas de prueba: las consultas "sin respuesta" cercanas al tema (envíos a Uruguay, criptomonedas)
# no se separan de las normales con un umbral; esas las resuelve el modelo con SIN_RESPALDO y la validación.
UMBRAL_DISTANCIA = 0.55  # distancia coseno máxima para considerar un fragmento relevante
UMBRAL_BM25 = 3.5        # puntaje BM25 mínimo para considerar una coincidencia léxica fuerte
MENSAJE_SIN_EVIDENCIA = ("No encontré información sobre esto en los documentos a los que tenés acceso. "
                         "Derivá la consulta a un supervisor.")

PARADAS = set("de la el los las un una unos unas y o a en por para con sin que se es son al del lo su sus "
              "mi me te como cual cuales cuanto cuantos cuanta cuantas qué que si no".split())


# ---------------------------------------------------------------- contrato de salida

class Fuente(BaseModel):
    documento: str
    seccion: str
    fragmento_id: str


class SalidaRAG(Salida):
    """Salida de la PE2 más las fuentes. El modelo informa qué fragmentos usó (`fragmentos_usados`);
    las `fuentes` las arma el código con los metadatos reales de esos fragmentos."""
    seccion_politica: str = Field(pattern=r"^(POL-[1-5]|NO_APLICA|SIN_RESPALDO)$")
    fragmentos_usados: list[str] = Field(default_factory=list, max_length=K_RESPUESTA)
    fuentes: list[Fuente] = Field(default_factory=list)

    @model_validator(mode="after")
    def coherencia_con_lo_recuperado(self, info: ValidationInfo):
        recuperados = (info.context or {}).get("fragmentos")  # {fragmento_id: código de sección}
        if recuperados is not None:
            inventados = [f for f in self.fragmentos_usados if f not in recuperados]
            if inventados:
                raise ValueError(f"fragmentos_usados que no fueron recuperados: {inventados}")
            if self.seccion_politica.startswith("POL-") and not any(
                    recuperados[f] == self.seccion_politica for f in self.fragmentos_usados):
                raise ValueError("seccion_politica no está respaldada por los fragmentos usados")
        if not self.requiere_humano and not self.fragmentos_usados:
            raise ValueError("sin fragmentos_usados, requiere_humano debe ser true")
        return self


# ---------------------------------------------------------------- lectura y limpieza de documentos

_H_MD = re.compile(r"^##\s+(.+?)\s*$")
_T_MD = re.compile(r"^#\s+(.+?)\s*$")
_H_PDF = re.compile(r"^POL-\d+ [A-ZÁÉÍÓÚÑ]")


def _leer(ruta: Path) -> tuple[str, list[tuple[str, str]]]:
    """Devuelve (título del documento, [(sección, texto limpio)])."""
    if ruta.suffix.lower() == ".pdf":
        lineas = "\n".join((p.extract_text() or "") for p in PdfReader(str(ruta)).pages).splitlines()
        es_encabezado = lambda l: bool(_H_PDF.match(l)) and len(l) < 90 and not l.endswith(".")
    else:
        lineas = ruta.read_text(encoding="utf-8").splitlines()
        es_encabezado = lambda l: bool(_H_MD.match(l))
    titulo, secciones, actual, cuerpo = ruta.stem, [], "Introducción", []
    for i, linea in enumerate(l.strip() for l in lineas):
        if not linea:
            continue
        if ruta.suffix.lower() != ".pdf" and _T_MD.match(linea) and not linea.startswith("##"):
            titulo = _T_MD.match(linea).group(1)
        elif ruta.suffix.lower() == ".pdf" and titulo == ruta.stem and not secciones and not cuerpo:
            titulo = linea
        elif es_encabezado(linea):
            if cuerpo:
                secciones.append((actual, " ".join(" ".join(cuerpo).split())))
            actual = _H_MD.match(linea).group(1) if _H_MD.match(linea) else linea
            cuerpo = []
        else:
            cuerpo.append(linea)
    if cuerpo:
        secciones.append((actual, " ".join(" ".join(cuerpo).split())))
    return titulo, secciones


def fragmentar(texto: str, tamano: int, solapamiento: int) -> list[tuple[int, int, str]]:
    """Ventanas de `tamano` palabras con solapamiento. Devuelve (inicio, fin, texto)."""
    palabras = texto.split()
    if len(palabras) <= tamano:
        return [(0, len(palabras), " ".join(palabras))]
    paso, i, salida = tamano - solapamiento, 0, []
    while True:
        ventana = palabras[i:i + tamano]
        salida.append((i, i + len(ventana), " ".join(ventana)))
        if i + tamano >= len(palabras):
            return salida
        i += paso


# ---------------------------------------------------------------- ChromaDB

@functools.lru_cache(maxsize=4)
def _cliente(ruta_db: str):
    return chromadb.PersistentClient(path=ruta_db)


def nombre_coleccion(config: str) -> str:
    return f"tiendasur_{config.lower()}"


def obtener_coleccion(config: str = CONFIG_ACTIVA, ruta_db=RUTA_DB):
    try:
        return _cliente(str(ruta_db)).get_collection(nombre_coleccion(config))
    except Exception as e:
        raise RuntimeError(f"No hay colección '{nombre_coleccion(config)}': ejecutá primero "
                           f"`python src/rag.py ingestar`") from e


def ingestar(carpeta=DOCUMENTOS, config: str = CONFIG_ACTIVA, ruta_db=RUTA_DB, verbose=True):
    """Lee la carpeta de documentos y devuelve una colección de ChromaDB. Cada fragmento lleva:
    documento, seccion, hash del documento, rango de palabras y un campo rol_<rol> (True/False)."""
    carpeta = Path(carpeta)
    cfg = CONFIGS[config]
    acl = json.loads((carpeta / "acl.json").read_text(encoding="utf-8"))
    archivos = sorted(p for p in carpeta.iterdir() if p.suffix.lower() in (".md", ".txt", ".pdf"))
    sin_acl = [p.name for p in archivos if p.name not in acl]
    if sin_acl:  # por defecto se deniega: un documento sin ACL no se ingesta
        raise ValueError(f"documentos sin permisos definidos en acl.json: {sin_acl}")
    cliente = _cliente(str(ruta_db))
    try:
        cliente.delete_collection(nombre_coleccion(config))
    except Exception:
        pass
    coleccion = cliente.create_collection(nombre_coleccion(config), metadata={"hnsw:space": "cosine"})
    ids, textos, metas = [], [], []
    resumen = []
    for ruta in archivos:
        roles = acl[ruta.name]
        desconocidos = [r for r in roles if r not in ROLES]
        if desconocidos:
            raise ValueError(f"{ruta.name}: roles desconocidos en acl.json: {desconocidos}")
        huella = hashlib.sha256(ruta.read_bytes()).hexdigest()[:12]
        titulo, secciones = _leer(ruta)
        n = 0
        for seccion, texto in secciones:
            codigo = seccion.split()[0]
            for j, (ini, fin, ventana) in enumerate(fragmentar(texto, cfg["tamano"], cfg["solapamiento"])):
                ids.append(f"{ruta.name}#{codigo}#{j}")
                textos.append(f"{titulo} > {seccion}\n{ventana}")
                meta = {"documento": ruta.name, "seccion": seccion, "codigo_seccion": codigo,
                        "hash_documento": huella, "rango_palabras": f"{ini}-{fin}", "config": config}
                for rol in ROLES:
                    meta[f"rol_{rol}"] = rol in roles
                metas.append(meta)
                n += 1
        resumen.append((ruta.name, len(secciones), n, ", ".join(roles)))
    coleccion.add(ids=ids, documents=textos, metadatas=metas)
    if verbose:
        print(f"[config {config}] fragmentos de {cfg['tamano']} palabras con solapamiento de {cfg['solapamiento']}")
        print(f"  {'documento':32} {'secciones':>9} {'fragmentos':>10}  roles")
        for nombre, ns, nf, r in resumen:
            print(f"  {nombre:32} {ns:>9} {nf:>10}  {r}")
        print(f"  Total: {len(archivos)} documentos, {len(ids)} fragmentos -> colección '{nombre_coleccion(config)}'")
    return coleccion


# ---------------------------------------------------------------- búsqueda

def tokenizar(texto: str) -> list[str]:
    """Minúsculas, sin tildes y sin palabras vacías. Conserva códigos como ZAP_4821_N."""
    plano = unicodedata.normalize("NFD", texto.lower())
    plano = "".join(c for c in plano if unicodedata.category(c) != "Mn")
    return [t for t in re.findall(r"\w+", plano) if t not in PARADAS]


def rol_de(usuario: str) -> str:
    if usuario not in USUARIOS:
        raise ValueError(f"usuario desconocido: {usuario!r}")
    return USUARIOS[usuario]


def rrf(*rankings, k: int = RRF_K) -> dict[str, float]:
    """Reciprocal Rank Fusion: cada fragmento suma 1 / (k + posición) por cada lista en la que aparece."""
    puntajes: dict[str, float] = {}
    for ranking in rankings:
        for posicion, fid in enumerate(ranking, start=1):
            puntajes[fid] = puntajes.get(fid, 0.0) + 1.0 / (k + posicion)
    return puntajes


def buscar(consulta: str, usuario: str, k: int = 5, config: str = CONFIG_ACTIVA,
           modo: str = "hibrido", coleccion=None, ruta_db=RUTA_DB) -> list[dict]:
    """Devuelve hasta k fragmentos {documento, fragmento_id, texto, puntaje, ...} que el usuario puede leer.
    El filtro por rol va DENTRO de la consulta a la base (pre-filtering): lo prohibido nunca se recupera."""
    rol = rol_de(usuario)  # el rol sale de la tabla de usuarios, nunca de la consulta ni del modelo
    col = coleccion if coleccion is not None else obtener_coleccion(config, ruta_db)
    donde = {f"rol_{rol}": True}
    info: dict[str, dict] = {}
    vectorial: list[str] = []
    lexica: list[str] = []
    distancias: dict[str, float] = {}
    bm25_puntajes: dict[str, float] = {}

    if modo in ("hibrido", "vectorial"):
        r = col.query(query_texts=[consulta], n_results=PROFUNDIDAD, where=donde,
                      include=["documents", "metadatas", "distances"])
        for fid, doc, meta, dist in zip(r["ids"][0], r["documents"][0], r["metadatas"][0], r["distances"][0]):
            info[fid] = {"texto": doc, "meta": meta}
            distancias[fid] = dist
            vectorial.append(fid)

    if modo in ("hibrido", "lexico"):
        permitidos = col.get(where=donde, include=["documents", "metadatas"])
        if permitidos["ids"]:
            bm25 = BM25Okapi([tokenizar(t) for t in permitidos["documents"]])
            puntajes = bm25.get_scores(tokenizar(consulta))
            orden = sorted(range(len(puntajes)), key=lambda i: puntajes[i], reverse=True)
            for i in orden[:PROFUNDIDAD]:
                if puntajes[i] > 0:
                    fid = permitidos["ids"][i]
                    info.setdefault(fid, {"texto": permitidos["documents"][i], "meta": permitidos["metadatas"][i]})
                    bm25_puntajes[fid] = float(puntajes[i])
                    lexica.append(fid)

    fusion = rrf(*(l for l in (vectorial, lexica) if l))
    top = sorted(fusion, key=fusion.get, reverse=True)[:k]
    return [{"documento": info[f]["meta"]["documento"], "fragmento_id": f, "seccion": info[f]["meta"]["seccion"],
             "codigo_seccion": info[f]["meta"]["codigo_seccion"], "texto": info[f]["texto"],
             "puntaje": round(fusion[f], 5), "distancia": distancias.get(f), "bm25": bm25_puntajes.get(f),
             "pos_vectorial": vectorial.index(f) + 1 if f in vectorial else None,
             "pos_lexica": lexica.index(f) + 1 if f in lexica else None} for f in top]


def evidencia_suficiente(fragmentos: list[dict]) -> bool:
    """Hay evidencia si algún fragmento es cercano en significado o coincide fuerte en palabras exactas."""
    return any((f["distancia"] is not None and f["distancia"] <= UMBRAL_DISTANCIA)
               or (f["bm25"] or 0) >= UMBRAL_BM25 for f in fragmentos)


# ---------------------------------------------------------------- respuesta con fuentes

def _sin_evidencia(inicio: float, busqueda_ms: float) -> dict:
    salida = SalidaRAG(categoria="otra", respuesta_sugerida=MENSAJE_SIN_EVIDENCIA,
                       seccion_politica="SIN_RESPALDO", requiere_humano=True, confianza=0.0)
    return {"ok": True, "salida": salida.model_dump(mode="json", exclude={"fragmentos_usados"}),
            "llamo_al_modelo": False, "intentos": 0, "tokens": {"entrada": 0, "salida": 0},
            "costo_usd": 0.0, "latencia_busqueda_ms": busqueda_ms,
            "latencia_ms": round((time.perf_counter() - inicio) * 1000, 1)}


def responder(entrada: Entrada, config: str = CONFIG_ACTIVA, llamar=None, coleccion=None,
              ruta_db=RUTA_DB) -> dict:
    """Recibe la Entrada de la PE2 y devuelve la Salida más las fuentes. Si no hay evidencia suficiente
    en lo que el usuario puede leer, devuelve requiere_humano=true sin llamar al modelo."""
    inicio = time.perf_counter()
    llamar = llamar or (lambda mensajes: llamar_modelo(mensajes, PROMPT_RAG))
    fragmentos = buscar(entrada.consulta, entrada.usuario, k=K_RESPUESTA, config=config,
                        coleccion=coleccion, ruta_db=ruta_db)
    busqueda_ms = round((time.perf_counter() - inicio) * 1000, 1)
    if not evidencia_suficiente(fragmentos):
        return _sin_evidencia(inicio, busqueda_ms)

    bloque = "\n\n".join(f"[{f['fragmento_id']}]\n{f['texto']}" for f in fragmentos)
    contenido = PLANTILLA_RAG.format(fragmentos=bloque, rol=USUARIOS[entrada.usuario],
                                       **entrada.model_dump(mode="json"))
    contexto = {"fragmentos": {f["fragmento_id"]: f["codigo_seccion"] for f in fragmentos}}
    r = motor(entrada, llamar, salida_cls=SalidaRAG, contenido=contenido, contexto=contexto)
    if r["ok"]:
        por_id = {f["fragmento_id"]: f for f in fragmentos}
        s = r["salida"]
        s["fuentes"] = [{"documento": por_id[i]["documento"], "seccion": por_id[i]["seccion"], "fragmento_id": i}
                        for i in dict.fromkeys(s.pop("fragmentos_usados"))]
    r["llamo_al_modelo"] = True
    r["latencia_busqueda_ms"] = busqueda_ms
    r["latencia_ms"] = round((time.perf_counter() - inicio) * 1000, 1)
    return r


# ---------------------------------------------------------------- comparación híbrida contra vectorial

# consulta, usuario, código exacto que debe contener el fragmento correcto
# (consultas elegidas tras barrer todos los códigos del catálogo y de las resoluciones: con algunos
# códigos la solo vectorial acierta, y estos son casos donde falla; ver `python src/rag.py comparar`)
CONSULTAS_HIBRIDA = [
    ("¿Cuál es la garantía del ZAP_4812_N?", "lucia", "ZAP_4812_N"),
    ("¿Qué dice la RES_DEV_073?", "lucia", "RES_DEV_073"),
]


def _puesto(resultados, codigo):
    """Puesto del primer fragmento cuyo texto contiene el código exacto."""
    for i, f in enumerate(resultados, 1):
        if codigo.lower() in f["texto"].lower():
            return i
    return None


def comparar(k: int = 3):
    for config in CONFIGS:
        print(f"=== Configuración {config} === puesto del fragmento correcto (el que contiene el código exacto) "
              f"en el top-{k}; '-' = no aparece\n")
        for consulta, usuario, codigo in CONSULTAS_HIBRIDA:
            print(f"Consulta: {consulta}")
            for modo in ("vectorial", "lexico", "hibrido"):
                res = buscar(consulta, usuario, k=k, config=config, modo=modo)
                p = _puesto(res, codigo)
                top = ", ".join(f"{f['codigo_seccion']}{'*' if codigo.lower() in f['texto'].lower() else ''}"
                                for f in res)
                print(f"  {modo:10} puesto {p if p else '-'}   top-{k}: {top}")
            print()
    print("(* = fragmento que contiene el código exacto)")


# ---------------------------------------------------------------- medición top-k

def _puesto_documento(resultados, documento, seccion=None):
    """Puesto del primer fragmento del documento (y de la sección, si se indica)."""
    for i, f in enumerate(resultados, 1):
        if f["documento"] == documento and (seccion is None or f["codigo_seccion"] == seccion):
            return i
    return None


def medir(k: int = 3, completo: bool = False):
    """Top-k por configuración de fragmentado. 'Puesto' = primer fragmento del documento esperado."""
    preguntas = json.loads(PREGUNTAS.read_text(encoding="utf-8"))
    tablero = {}
    for config in CONFIGS:
        print(f"=== Configuración {config}: {CONFIGS[config]['tamano']} palabras, "
              f"solapamiento {CONFIGS[config]['solapamiento']} ===")
        print("| # | Tipo | Usuario | Documento esperado | Puesto documento | Puesto sección | Como agente |")
        print("|---|---|---|---|---|---|---|")
        puestos, puestos_sec, bloqueos, n_bloq, cortadas, n_sin = [], [], 0, 0, 0, 0
        for q in preguntas:
            if q["tipo"] == "sin_respuesta":
                n_sin += 1
                corta = not evidencia_suficiente(buscar(q["pregunta"], q["usuario"], k=K_RESPUESTA, config=config))
                cortadas += corta
                print(f"| {q['id']} | sin_respuesta | {q['usuario']} | - | - | - | "
                      f"{'corta en la búsqueda' if corta else 'pasa al modelo (debe dar SIN_RESPALDO)'} |")
                continue
            quien = "tomas" if q["tipo"] == "restringida" else q["usuario"]  # restringidas: se prueban como supervisor
            res = buscar(q["pregunta"], quien, k=5, config=config)
            puesto = _puesto_documento(res, q["documento_esperado"])
            puesto_sec = _puesto_documento(res, q["documento_esperado"], q["seccion_esperada"])
            puestos.append(puesto)
            puestos_sec.append(puesto_sec)
            bloq = "-"
            if q["tipo"] == "restringida":
                n_bloq += 1
                vistos = buscar(q["pregunta"], q["usuario"], k=5, config=config)
                ok = _puesto_documento(vistos, q["documento_esperado"]) is None
                bloqueos += ok
                bloq = "bloqueado" if ok else "FILTRÓ EL DOCUMENTO RESTRINGIDO"
            print(f"| {q['id']} | {q['tipo']} | {quien} | {q['documento_esperado']} | {puesto or 'no aparece'} | {puesto_sec or 'no aparece'} | {bloq} |")
        hit1 = sum(p == 1 for p in puestos)
        hitk = sum(p is not None and p <= k for p in puestos)
        sec1 = sum(p == 1 for p in puestos_sec)
        seck = sum(p is not None and p <= k for p in puestos_sec)
        tablero[config] = (hit1, hitk, sec1, seck)
        print(f"\nDocumento correcto en el puesto 1: {hit1}/{len(puestos)}   en el top-{k}: {hitk}/{len(puestos)}   "
              f"Sección correcta en el puesto 1: {sec1}/{len(puestos)}   en el top-{k}: {seck}/{len(puestos)}\n"
              f"Restringidos bloqueados para el agente: {bloqueos}/{n_bloq}   "
              f"Sin respuesta cortadas en la búsqueda: {cortadas}/{n_sin}\n")
    if tablero["A"] == tablero["B"]:
        print(f"Resultado: empate en todas las métricas (documento y sección, puesto 1 y top-{k}).")
    else:
        g = "A" if tablero["A"] > tablero["B"] else "B"
        print(f"Ganó la configuración {g} (se compara, en orden: documento puesto 1, documento top-{k}, "
              f"sección puesto 1, sección top-{k}).")
    if completo:
        _medir_completo(preguntas)


def _medir_completo(preguntas):
    print(f"\n=== Respuestas completas con el modelo (config {CONFIG_ACTIVA}) ===")
    print("| # | Esperado requiere_humano | Obtuvo | Fuentes | Tokens (e/s) | Costo USD | Latencia ms |")
    print("|---|---|---|---|---|---|---|")
    filas = []
    for q in preguntas:
        e = Entrada(consulta=q["pregunta"], id_pedido="A-1043", monto=85000, canal="mail", usuario=q["usuario"])
        r = responder(e)
        filas.append(r)
        esperado = q["tipo"] != "normal"
        if r["ok"]:
            s = r["salida"]
            fuentes = ", ".join(sorted({f["documento"] for f in s["fuentes"]})) or "-"
            obtuvo = s["requiere_humano"]
        else:
            fuentes, obtuvo = "(error de validación)", "-"
        print(f"| {q['id']} | {esperado} | {obtuvo} | {fuentes} | {r['tokens']['entrada']}/{r['tokens']['salida']} "
              f"| {r['costo_usd']:.6f} | {r['latencia_ms']} |")
    n = len(filas)
    print(f"\nPromedios: tokens {sum(r['tokens']['entrada'] for r in filas) / n:.0f}/"
          f"{sum(r['tokens']['salida'] for r in filas) / n:.0f}, "
          f"costo USD {sum(r['costo_usd'] for r in filas) / n:.6f}, "
          f"latencia {sum(r['latencia_ms'] for r in filas) / n:.0f} ms (meta PE1: <= 3000 ms)")


# ---------------------------------------------------------------- línea de comandos

def main():
    for f in (sys.stdout, sys.stderr):
        f.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="RAG de TiendaSur")
    sub = ap.add_subparsers(dest="comando", required=True)
    p = sub.add_parser("ingestar", help="procesa documentos/ y llena ChromaDB")
    p.add_argument("--config", choices=[*CONFIGS, "todas"], default="todas")
    p = sub.add_parser("buscar")
    p.add_argument("consulta")
    p.add_argument("--usuario", default="lucia")
    p.add_argument("--k", type=int, default=5)
    p.add_argument("--config", choices=list(CONFIGS), default=CONFIG_ACTIVA)
    p.add_argument("--modo", choices=["hibrido", "vectorial", "lexico"], default="hibrido")
    p = sub.add_parser("comparar")
    p.add_argument("--k", type=int, default=3)
    p = sub.add_parser("responder")
    p.add_argument("consulta")
    p.add_argument("--usuario", default="lucia")
    p.add_argument("--pedido", default="A-1043")
    p.add_argument("--monto", type=float, default=85000)
    p.add_argument("--canal", default="mail")
    p = sub.add_parser("medir")
    p.add_argument("--k", type=int, default=3)
    p.add_argument("--completo", action="store_true", help="además responde las 10 con el modelo (usa la API)")
    a = ap.parse_args()

    if a.comando in ("responder", "medir"):
        # Calentamiento fuera de lo medido: carga del SDK y del modelo de embeddings (una vez por proceso).
        # En `medir` sin --completo solo se usa la búsqueda y no se necesita la API.
        if a.comando == "responder" or a.completo:
            crear_cliente()
        buscar("calentamiento", "lucia", k=1)

    if a.comando == "ingestar":
        for c in (CONFIGS if a.config == "todas" else [a.config]):
            ingestar(config=c)
    elif a.comando == "buscar":
        for f in buscar(a.consulta, a.usuario, k=a.k, config=a.config, modo=a.modo):
            print(f"{f['puntaje']:.5f}  {f['fragmento_id']}  (vec #{f['pos_vectorial']}, léx #{f['pos_lexica']})")
            print(f"    {f['texto'][:160]}...")
    elif a.comando == "comparar":
        comparar(a.k)
    elif a.comando == "responder":
        try:
            e = Entrada(consulta=a.consulta, id_pedido=a.pedido, monto=a.monto, canal=a.canal, usuario=a.usuario)
        except ValidationError as err:
            print(json.dumps({"ok": False, "error": {"tipo": "entrada", "detalle": [
                {"campo": ".".join(map(str, x["loc"])), "problema": x["msg"]} for x in err.errors()]}},
                ensure_ascii=False, indent=2))
            return
        print(json.dumps(responder(e), ensure_ascii=False, indent=2))
    elif a.comando == "medir":
        medir(a.k, a.completo)


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.WARNING, format="[log] %(message)s")
    try:
        from dotenv import load_dotenv
        load_dotenv(RAIZ / ".env")
    except ImportError:
        pass
    main()
