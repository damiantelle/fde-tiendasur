# fde-tiendasur

Motor LLM de TiendaSur (FDE, Pre-Entrega 2) con RAG con permisos y búsqueda híbrida (Pre-Entrega 3) y un agente con LangGraph, MCP y aprobación humana (Pre-Entrega 4). Recibe una consulta de devolución, la envía a Claude Haiku 5.5 y devuelve un borrador de respuesta **validado**, con tokens, costo en USD y latencia en ms. La política de devoluciones del prompt es ficticia.

## Estructura

    README.md
    requirements.txt
    .env.example                      # nombres de variables, sin valores
    .gitignore                        # incluye .env
    prompts/sistema_clasificacion.txt # prompt de sistema del motor (PE2)
    prompts/sistema_rag.txt           # prompt de sistema del RAG (PE3)
    prompts/sistema_agente.txt        # prompt del nodo que decide (PE4)
    src/motor.py                      # PE2: contrato Pydantic, llamada al modelo, medición y errores
    src/rag.py                        # PE3: ingesta, búsqueda híbrida con permisos, respuesta con fuentes, medición
    src/agente.py                     # PE4: grafo LangGraph (decidir, buscar, consultar, ejecutar, responder, límite)
    src/servidor_mcp.py               # PE4: servidor MCP con consultar_pedido (lectura) y crear_devolucion (escritura)
    src/cliente_mcp.py                # PE4: script que lista las herramientas del servidor y llama a una
    src/sistema_pedidos.py            # PE4: sistema simulado del cliente (SQLite: pedidos y devoluciones)
    docs/grafo.mmd                    # PE4: diagrama del grafo en Mermaid
    documentos/                       # documentos ficticios del caso + acl.json (quién lee qué)
    tests/                            # tests de permisos y las 10 preguntas de prueba
    scripts/generar_politica_pdf.py   # regenera el PDF de la política (opcional, requiere reportlab)

## Cómo correrlo (Python 3.10 o superior)

    git clone https://github.com/damiantelle/fde-tiendasur.git
    cd fde-tiendasur
    python -m venv .venv
    source .venv/bin/activate        # Windows: .venv\Scripts\activate
    pip install -r requirements.txt
    cp .env.example .env             # Windows: copy .env.example .env
    # completar ANTHROPIC_API_KEY en .env (ANTHROPIC_WORKSPACE_ID y MODELO son opcionales)

    python src/motor.py              # una consulta real (la de ejemplo)
    python src/motor.py --consulta "Quiero cambiar mi pedido" --pedido A-1050 --monto 120000 --canal mail
    python src/motor.py --medir      # tabla de 5 consultas, promedios y comparación con las metas de la PE1

## Pre-Entrega 3: RAG con permisos y búsqueda híbrida

    python src/rag.py ingestar                       # un solo comando: procesa documentos/ y llena ChromaDB (data/chroma)
    python src/rag.py buscar "garantía del ZAP_4812_N" --usuario lucia
    python src/rag.py comparar                       # híbrida contra solo vectorial (códigos exactos)
    python src/rag.py responder "¿Cuántos días tengo para devolver una compra?" --usuario lucia
    python src/rag.py medir                          # top-k con dos configuraciones de fragmentado (no usa la API)
    python src/rag.py medir --completo               # además responde las 10 preguntas con el modelo (usa la API)
    python -m pytest tests -q                        # tests de permisos (no usan la API)

La primera vez, ChromaDB descarga su modelo de embeddings (unos 80 MB), así que hace falta internet.

- **Documentos** (ficticios): política de devoluciones (PDF), plantillas, catálogo y guía de envíos (agente y supervisor); historial de reclamos, datos de reintegro y procedimiento de aprobación (solo supervisor). Los permisos de cada documento están en `documentos/acl.json`; un documento sin permisos definidos no se ingesta.
- **Usuarios**: `lucia` (rol agente) y `tomas` (rol supervisor), definidos en `src/motor.py`. El rol sale de esa tabla, nunca del texto de la consulta ni del modelo.
- **Ingesta**: limpia y fragmenta por sección (ventanas de palabras con solapamiento) y guarda cada fragmento con `documento`, `seccion`, `hash_documento`, `rango_palabras` y un campo `rol_<rol>` (True/False). Hay dos configuraciones: A (50 palabras, solapamiento 5) y B (150 palabras, solapamiento 15).
- **Búsqueda**: vectorial (ChromaDB, coseno) más BM25 sobre los fragmentos permitidos, fusionadas con Reciprocal Rank Fusion. El filtro por rol va dentro de la consulta a la base (`where`), antes de recuperar.
- **Respuesta**: `responder(entrada)` arma el prompt solo con lo recuperado y devuelve la `Salida` más las `fuentes`. Sin evidencia suficiente devuelve `requiere_humano=true`. El modelo solo puede citar fragmentos que le llegaron: si cita otros, la validación falla y se reintenta.

## Pre-Entrega 4: agente con LangGraph, MCP y aprobación humana

    python src/cliente_mcp.py                        # prueba del servidor MCP: lista las herramientas y llama a una
    python src/agente.py ejecutar "Quiero devolver el pedido A-1043, me quedó chico" --pedido A-1043 --thread cliente-1
    python src/agente.py estado   --thread cliente-1                      # en qué punto quedó
    python src/agente.py aprobar  --thread cliente-1 --por lucia          # retoma el thread pausado y ejecuta
    python src/agente.py rechazar --thread cliente-1 --por lucia --comentario "fuera de plazo"   # retoma y NO ejecuta
    python src/agente.py diagrama                    # imprime el grafo en Mermaid y lo guarda en docs/grafo.mmd
    python src/agente.py demo                        # los tres caminos con el modelo real (base temporal)
    python -m pytest tests -q                        # tests del agente y del servidor MCP (no usan la API)

Antes hay que tener la base de ChromaDB (`python src/rag.py ingestar`) y `ANTHROPIC_API_KEY` en `.env`. `--max-pasos N` (o la variable `MAX_PASOS`, por defecto 6) limita las decisiones por consulta.

El diagrama Mermaid está en `docs/grafo.mmd` (pegalo en mermaid.live):

    START -> decidir -.-> buscar | consultar    -> decidir   (bucle)
                     -.-> ejecutar -> responder -> END       (pausa con interrupt antes de escribir)
                     -.-> responder -> END
                     -.-> limite -> END                      (máximo de pasos)

- **Decidir**: el modelo (Haiku 5.5, sin razonamiento) elige `buscar`, `consultar`, `ejecutar` o `responder` y su salida se valida con Pydantic (`Decision`); si no valida, se reintenta una vez y después se deriva a una persona. Si `buscar`, formula además la pregunta que recibe el RAG. El código, no el modelo, controla lo que importa: `ejecutar` sin haber consultado el pedido pasa antes por `consultar`, un pedido no entregado no pide aprobación, y nunca se escribe dos veces.
- **Buscar**: `buscar_documentos` es el RAG de la PE3, con los permisos del usuario. **Consultar / ejecutar**: herramientas del servidor MCP (`langchain-mcp-adapters`, transporte stdio).
- **Bucle con límite**: `decidir` cuenta los pasos; al llegar al máximo corta sin llamar al modelo y responde "No pude resolverlo en N pasos. Lo derivo a una persona."
- **Estado persistente**: `AsyncSqliteSaver` (`data/checkpoints.db`) guarda el estado tras cada nodo. Un thread se interrumpe y se retoma con el mismo `--thread`, incluso desde otro proceso. El estado guarda resultados chicos, no documentos enteros; `historial` y `costo_usd` usan reducers.
- **Aprobación humana**: `ejecutar` llama a `interrupt()` con la acción y sus parámetros (pedido, motivo, monto) y la escritura solo sigue si la persona aprueba. Si el monto supera $150.000 solo aprueba un supervisor (`tomas`); si `lucia` lo intenta, no se escribe.
- **Servidor MCP**: `consultar_pedido(id_pedido)` (solo lectura) y `crear_devolucion(id_pedido, motivo)` (escritura), con parámetros tipados, descripciones claras y errores de negocio devueltos como datos (`{"ok": false, "error": ..., "detalle": ...}`). El sistema simulado es SQLite (`data/tiendasur.db`, se crea sola) porque con stdio el servidor se levanta de nuevo en cada llamada y lo escrito tiene que persistir. En la PE5 se reemplaza por un sistema legacy sin cambiar este contrato.

### Evidencia (corrida real de `python src/agente.py demo`)

**Rechazada** (no escribe): se pausa con `{"accion": "crear_devolucion", "parametros": {"id_pedido": "A-1043", "motivo": "Me quedó chico"}, "monto": 85000.0, ...}`, una persona rechaza y el agente responde: *"No creé la devolución del pedido A-1043 porque no fue aprobada por lucia (fuera de lo acordado)."*

**Aprobada** (ejecuta): mismo recorrido (`buscar_documentos: POL-1` -> `consultar_pedido(A-1043): entregado` -> `ejecutar`), una persona aprueba y el agente responde: *"Listo: creé la devolución #1 del pedido A-1043 (queda abierta para su gestión)."*

**Límite** (`max_pasos=2`): `buscar` -> `consultar` -> "No pude resolverlo en 2 pasos. Lo derivo a una persona."

El costo de una consulta completa (3 decisiones más el RAG) ronda USD 0,0009 con Haiku 5.5.

## Contrato de datos

- **Entrada**: `consulta` (5–2000 caracteres), `id_pedido` (patrón `A-NNNN`), `monto` (>= 0), `canal` (`mail` / `whatsapp`), `usuario` (`lucia` o `tomas`; por defecto `lucia`).
- **Salida**: `categoria` (`estado_pedido` / `cambio` / `devolucion` / `otra`), `respuesta_sugerida` (20–800 caracteres), `seccion_politica` (`POL-1`..`POL-4` o `SIN_RESPALDO`), `requiere_humano`, `confianza` (0 a 1). Si la sección es `SIN_RESPALDO`, `requiere_humano` debe ser `true`.
- Regla de negocio fuera del modelo: si `monto` > $150.000, `requiere_humano` se fuerza a `true`.

## Manejo de errores

- Respuesta inválida: se registra el campo que falló, se reintenta una vez con el detalle del error y, si vuelve a fallar, devuelve `{"ok": false, "error": {"tipo": "validacion", "detalle": [{"campo": ..., "problema": ...}]}}`.
- Error de API: `{"tipo": "api", "causa": "limite_de_uso" | "conexion" | "clave_invalida" | "servidor" | "api_otro"}`.
- Entrada inválida: `{"tipo": "entrada", ...}` con el campo que falló.

## Medición

Tokens del campo `usage` de la API; costo con los precios publicados de Haiku 5.5 (USD 0,10 entrada / 0,50 salida por 1M de tokens, prompts de hasta 100K). La latencia incluye el reintento si lo hubo.

## Probar sin API key (no sirve como medición)

    python src/motor.py --simular         # respuesta simulada válida
    python src/motor.py --forzar-error    # la validación falla dos veces -> error estructurado

## Etiquetas de entrega

    git tag pe2   # Pre-Entrega 2
    git tag pe3   # Pre-Entrega 3
    git tag pe4   # Pre-Entrega 4
    git push origin main --tags
