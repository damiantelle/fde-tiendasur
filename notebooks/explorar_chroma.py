"""Exploración (solo lectura) de la base ChromaDB del RAG de TiendaSur.

Se puede usar de dos formas:
  - como script completo:      python notebooks/explorar_chroma.py [A|B]
  - celda por celda en VS Code: cada bloque `# %%` se ejecuta con "Run Cell" (Python Interactive)

No modifica la base. Antes hay que correr una vez:  python src/rag.py ingestar
"""
# %% Configuración
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "src"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import rag  # noqa: E402  (usa la misma lógica de búsqueda que el proyecto)

CONFIG = sys.argv[1].upper() if len(sys.argv) > 1 and sys.argv[1].upper() in rag.CONFIGS else "A"
col = rag.obtener_coleccion(CONFIG)
print(f"Base: {rag.RUTA_DB}\nColección: {col.name}   (configuración {CONFIG}: {rag.CONFIGS[CONFIG]})")


# %% 1. Resumen general
todo = col.get(include=["documents", "metadatas"])
n = len(todo["ids"])
print(f"\nFragmentos en la colección: {n}")
palabras = [len(t.split()) for t in todo["documents"]]
print(f"Palabras por fragmento: mín {min(palabras)}, máx {max(palabras)}, promedio {sum(palabras) / n:.1f}")
print("Metadatos de cada fragmento:", sorted(todo["metadatas"][0]))


# %% 2. Fragmentos por documento y roles que pueden leerlo
por_doc = defaultdict(lambda: {"fragmentos": 0, "secciones": set(), "agente": None, "supervisor": None})
for meta in todo["metadatas"]:
    d = por_doc[meta["documento"]]
    d["fragmentos"] += 1
    d["secciones"].add(meta["codigo_seccion"])
    d["agente"], d["supervisor"] = meta["rol_agente"], meta["rol_supervisor"]
print(f"\n{'documento':32} {'fragm.':>6} {'secciones':>9}  agente  supervisor")
for nombre, d in sorted(por_doc.items()):
    print(f"{nombre:32} {d['fragmentos']:>6} {len(d['secciones']):>9}  {str(d['agente']):6}  {d['supervisor']}")


# %% 3. Qué ve cada rol (lo que filtra el `where` de la búsqueda)
print()
for rol in rag.ROLES:
    visibles = col.get(where={f"rol_{rol}": True}, include=["metadatas"])
    docs = Counter(m["documento"] for m in visibles["metadatas"])
    print(f"Rol {rol}: ve {len(visibles['ids'])} de {n} fragmentos, de {len(docs)} documentos")


# %% 4. Listado de fragmentos (id, sección, primeras palabras)
def listar(documento=None, rol=None, largo=70):
    """Lista fragmentos; filtrá por nombre de documento y/o rol ('agente' o 'supervisor')."""
    donde = [{"documento": documento}] if documento else []
    if rol:
        donde.append({f"rol_{rol}": True})
    kw = {"where": donde[0] if len(donde) == 1 else {"$and": donde}} if donde else {}
    r = col.get(include=["documents", "metadatas"], **kw)
    for fid, texto, m in zip(r["ids"], r["documents"], r["metadatas"]):
        cuerpo = texto.split("\n", 1)[-1].replace("\n", " ")
        print(f"{fid:55} [{m['rango_palabras']:>7}]  {cuerpo[:largo]}")
    print(f"({len(r['ids'])} fragmentos)")


print()
listar(documento="politica_devoluciones.pdf")


# %% 5. Ver un fragmento completo con todos sus metadatos
def ver(fragmento_id):
    r = col.get(ids=[fragmento_id], include=["documents", "metadatas", "embeddings"])
    if not r["ids"]:
        print("No existe ese id. Usá listar() para ver los ids.")
        return
    print(f"id: {r['ids'][0]}")
    print("metadatos:", json.dumps(r["metadatas"][0], ensure_ascii=False, indent=2))
    emb = r["embeddings"][0]
    print(f"embedding: {len(emb)} dimensiones, primeros 6 valores: {[round(float(x), 4) for x in emb[:6]]}")
    print("texto:\n" + r["documents"][0])


print()
ver("politica_devoluciones.pdf#POL-5#0")


# %% 6. Buscar como lo haría un usuario (vectorial, léxica o híbrida) y ver los puntajes
def probar(consulta, usuario="lucia", k=5, modo="hibrido"):
    """modo: 'hibrido', 'vectorial' o 'lexico'. usuario: 'lucia' (agente) o 'tomas' (supervisor)."""
    res = rag.buscar(consulta, usuario, k=k, config=CONFIG, modo=modo)
    print(f"\n[{modo}] «{consulta}» como {usuario} ({rag.rol_de(usuario)}): {len(res)} resultados")
    print(f"  {'#':>2} {'RRF':>8} {'dist.coseno':>11} {'BM25':>6} {'pos.vec':>7} {'pos.léx':>7}  fragmento")
    for i, f in enumerate(res, 1):
        dist = f"{f['distancia']:.3f}" if f["distancia"] is not None else "-"
        bm25 = f"{f['bm25']:.2f}" if f["bm25"] is not None else "-"
        print(f"  {i:>2} {f['puntaje']:>8.5f} {dist:>11} {bm25:>6} {str(f['pos_vectorial'] or '-'):>7} "
              f"{str(f['pos_lexica'] or '-'):>7}  {f['fragmento_id']}")
    print("  ¿pasa la puerta de evidencia?", rag.evidencia_suficiente(res))


probar("¿Cuál es la garantía del ZAP_4812_N?", modo="vectorial")
probar("¿Cuál es la garantía del ZAP_4812_N?", modo="hibrido")


# %% 7. Prueba de permisos: la misma consulta con cada rol
for usuario in ("lucia", "tomas"):
    probar("¿Cuántos reclamos acumula el cliente C-0457?", usuario=usuario, k=3)


# %% 8. Para jugar: cambiá la consulta, el usuario o el modo y ejecutá solo esta celda
probar("¿Qué dice la RES_DEV_073?", usuario="lucia", k=5, modo="hibrido")
