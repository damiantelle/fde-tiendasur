# fde-tiendasur

Motor LLM de TiendaSur (FDE, Pre-Entrega 2). Recibe una consulta de devolución, la envía a Claude Haiku 5.5 y devuelve un borrador de respuesta **validado**, con tokens, costo en USD y latencia en ms. La política de devoluciones del prompt es ficticia.

## Estructura

    README.md
    requirements.txt
    .env.example            # nombres de variables, sin valores
    .gitignore              # incluye .env
    prompts/sistema_clasificacion.txt # prompt de sistema (plantilla separada del código)
    src/motor.py            # contrato Pydantic, llamada al modelo, medición y errores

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

## Contrato de datos

- **Entrada**: `consulta` (5–2000 caracteres), `id_pedido` (patrón `A-NNNN`), `monto` (>= 0), `canal` (`mail` / `whatsapp`).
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

## Etiqueta de entrega

    git tag pe2 && git push origin main --tags
