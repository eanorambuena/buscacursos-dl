# buscacursos-dl como servidor MCP

Análisis de cómo simplificar el uso de la herramienta y del diseño elegido: un servidor MCP que expone el scraper a Claude con cambios mínimos y sin duplicar lógica.

## 1. Punto de partida

Hasta ahora, para obtener datos había que:

1. Clonar el repo e instalar `requests` a mano (no había `pyproject.toml` ni `requirements.txt`).
2. Copiar cookies del navegador a un archivo `.cred`. `main.py` además las imprime en el log.
3. Correr `python3 main.py 2026-1 > stdout.txt 2> stderr.txt` y esperar horas.
4. Limpiar `stdout.txt`, que mezcla líneas `course[...]`/`section[...]` con el JSON final. Por eso existen `get-json.py`, `merge.py` y `make-universal.py`.
5. Buscar en un JSON de cientos de MB lo que de verdad se quería saber (un ramo, un horario, un requisito).

Problemas encontrados al probar en vivo (diciembre 2026):

| Problema | Efecto | Estado |
|---|---|---|
| El endpoint de vacantes (`informacionVacReserva.ajax.php`) responde con una página "Verificación de Seguridad" | Antes: 10 reintentos inútiles y la página guardada en `.requestcache` como si fueran datos | Se detecta con `BotChallengeError`: falla al primer intento y no se cachea |
| `requests` sin `timeout` | Un socket colgado bloqueaba el scraper para siempre | `timeout=30` |
| `log.log("retrying...")` sin nivel | `TypeError` dentro del manejador de errores | `log.info` |
| Periodos antiguos (p. ej. `2024-1`) devuelven 0 resultados sin error | Parece que el ramo no existe | `bc_periods()` lee los periodos vigentes del selector de Buscacursos y el MCP los informa |
| Sigla inexistente en Catálogo devuelve "No tiene" ×4 | Parece un ramo sin requisitos | El MCP confirma contra el catálogo antes de responder |
| Construcción de curso/sección escrita inline en `CollectCourses` | Una segunda interfaz tendría que copiarla | `build_course` / `build_section` compartidos |
| El texto de algunos programas trae `?` en vez de `ñ`/tildes | Viene así desde catalogo.uc.cl (el HTML ya trae el `?`) | Sin arreglo posible desde aquí |

## 2. Alternativas evaluadas

| Opción | Esfuerzo | A quién sirve | Contras |
|---|---|---|---|
| **A. Pulir la CLI** (argparse, `--out`, cookies por env, `pip install`) | Bajo | Quien ya programa | Sigue siendo un scrape masivo de horas para responder preguntas puntuales |
| **B. Servidor MCP local (stdio)** | Bajo: un archivo adaptador + `pyproject.toml` | Usuarios de Claude Code y Claude Desktop | Necesita uv o Python en la máquina |
| **C. Paquete MCPB** (`.mcpb`, instalación con doble clic en Claude Desktop) | Medio | Usuarios sin terminal | El soporte de `server.type: "uv"` (manifest 0.4) es reciente; empaquetar Python con dependencias compiladas es frágil. El directorio de Anthropic ya no acepta envíos MCPB |
| **D. Conector remoto** (Streamable HTTP público) | Medio/alto: hosting, HTTPS, límites | claude.ai web y móvil, sin instalar nada | Hay que operar un servicio; la IP del servidor puede caer en la verificación anti-bots; límites de ~150 mil caracteres y 240 s por llamada |

**Recomendación: B ahora; D cuando haya hosting; C opcional.** B entrega casi todo el valor (preguntas en lenguaje natural, datos en vivo) con un archivo nuevo. El mismo código ya soporta D (`--http`), así que llegar ahí es un tema de despliegue y no de código.

## 3. Arquitectura

```
          adaptadores (entrada)                     núcleo
 ┌──────────────────────────────┐   ┌──────────────────────────────────┐
 │ main.py          (CLI, JSON) │──▶│ bc_scraper/actions               │
 │ bc_scraper/mcp_server.py     │──▶│   build_course / build_section   │
 │   (MCP: stdio o HTTP)        │   │   process_schedule, Collect*     │
 └──────────────────────────────┘   ├──────────────────────────────────┤
                                    │ bc_scraper/scraper (infra)       │
                                    │   bc_search, bc_periods,         │
                                    │   catalogo_search, requirements, │
                                    │   programs, banner_quota         │
                                    │   request: caché, reintentos,    │
                                    │   timeout, BotChallengeError     │
                                    └──────────────────────────────────┘
```

- **Regla de dependencia:** el servidor MCP depende del núcleo y el núcleo no sabe que existe MCP. `main.py` no cambió.
- **Un solo esquema:** `build_course`/`build_section` producen el mismo formato que documenta el README. El MCP solo quita campos pesados (`req`, `program`, …) que se piden aparte.
- **El servidor no hace scraping:** cada herramienta son unas 5–15 líneas que validan la entrada, llaman al scraper vía `_scrape()` y traducen las fallas a `ToolError` con un mensaje accionable.
- **Caché:** el catálogo, los requisitos y los programas se cachean en memoria por proceso; las secciones, vacantes y periodos siempre se consultan frescos. No se escribe `.requestcache` desde el MCP.
- **stdout limpio:** en stdio, stdout es el canal del protocolo; todo el logging va a stderr.

## 4. Diseño de las herramientas

Basado en [Writing effective tools for agents](https://www.anthropic.com/engineering/writing-tools-for-agents) y en la [especificación MCP de tools](https://modelcontextprotocol.io/specification/2025-06-18/server/tools):

| Principio | Cómo se aplica |
|---|---|
| Pocas herramientas, alineadas con tareas reales | 6 herramientas que responden preguntas de estudiantes, en vez de exponer los 5 endpoints crudos |
| Nombres sin ambigüedad, en el idioma del dominio | `buscar_secciones`, `obtener_requisitos`; parámetros `sigla`, `nrc`, `periodo` |
| Valores por defecto sensatos | `periodo` omitido = periodo actual (leído de Buscacursos, no hardcodeado) |
| Respuestas acotadas | `limite` (30 por defecto, máx. 200) con `truncado: true`; requisitos y programa van por separado para no inflar cada búsqueda (Claude Code avisa sobre 10 mil tokens) |
| Errores accionables | "Buscacursos ya no ofrece el periodo 2024-1. Periodos disponibles: 2026-3, 2026-2, 2026-1."; "La sigla ZZZ9999 no existe en Catálogo UC; búscala con `buscar_en_catalogo`." |
| Contexto del dominio una sola vez | Las `instructions` del servidor explican siglas, periodos (3 = TAV) y el formato de horario `l3` |
| Anotaciones | Todas con `readOnlyHint: true` y `openWorldHint: true`, así el cliente sabe que son seguras |
| Salida estructurada | Los tipos de retorno generan `outputSchema`; el cliente recibe JSON validado además del texto |
| Latencia | Las herramientas reintentan como máximo 3 veces (la CLI sigue con 10), para no superar los tiempos de espera de los clientes |

## 5. Verificación realizada

Con un cliente MCP real (`mcp.client.stdio`) contra `uv run buscacursos-mcp`:

- `initialize` y `list_tools`: 6 herramientas, todas con `outputSchema` y anotaciones.
- `listar_periodos` → `2026-3` (actual), `2026-2`, `2026-1`.
- `buscar_secciones(sigla="IIC")` → secciones con el horario ya decodificado; `sigla="iic2233"` se normaliza.
- `buscar_secciones(periodo="2024-1")` → error que lista los periodos válidos.
- `buscar_en_catalogo`, `obtener_requisitos("IIC2233")` (`IIC1103 o IIC1102`, equivalencia `(IIC1222)`) y `obtener_programa` → OK.
- `obtener_requisitos("ZZZ9999")` → error "no existe en Catálogo UC".
- `obtener_vacantes` sin cookies → error que explica cómo configurar `BC_COOKIES`.
- Regresión de la CLI: `python main.py --test --skip-quota --skip-program 2026-3` produce el mismo formato de antes.
- `python -m unittest discover tests`: pruebas sin red del horario, los constructores, los periodos y la detección anti-bots.

## 6. Pasos siguientes (en orden de valor/esfuerzo)

1. **Publicar en PyPI** (`uv build && uv publish`). La instalación queda en `uvx buscacursos-mcp` y, si se quiere, se puede registrar en el [MCP Registry](https://github.com/modelcontextprotocol/registry).
2. **CLI como entry point** (`buscacursos-dl = ...`) leyendo `BC_COOKIES` además de `.cred`, sin imprimir las cookies en el log y con argparse. Es un cambio aislado en `main.py`.
3. **Unificar los dos bucles de "drill-down"** de `CollectCourses` (por sigla y por NRC), que hoy repiten la misma lógica.
4. **Conector remoto para claude.ai**:
   ```bash
   buscacursos-mcp --http --host 0.0.0.0 --port 8000 --allowed-host mcp.ejemplo.cl
   ```
   Pon HTTPS delante (Cloudflare Tunnel, Fly.io, Railway, …) y agrega `https://mcp.ejemplo.cl/mcp` en Settings → Connectors → Add custom connector. Sin autenticación, cualquiera con la URL puede usarlo; como solo lee datos públicos el riesgo es bajo, pero conviene limitar la tasa de llamadas.
5. **Paquete MCPB** para Claude Desktop con doble clic (`mcpb init`, `mcpb pack`), una vez que el soporte de `uv` en el manifest esté estable.
