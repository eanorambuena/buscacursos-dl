#!/usr/bin/env bash
# Habla MCP por stdio con el comando recibido como argumentos, usando solo bash
# (sin Python ni jq), para poder correrlo en un sistema vacío.
# Uso: mcp-smoke.sh <comando> [args...]
set -u
(( BASH_VERSINFO[0] >= 4 )) || { echo "requiere bash 4+ (coproc)"; exit 2; }
LOG="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/mcp-server-stderr.log"
coproc SRV { exec "$@" 2>"$LOG"; }

send() { printf '%s\n' "$1" >&"${SRV[1]}"; }
read_id() { # espera la respuesta con ese id (la primera ejecución instala todo: hasta 10 min)
  local line
  while IFS= read -r -t 600 line <&"${SRV[0]}"; do
    if [[ $line =~ \"id\":\ ?$1[,}] ]]; then printf '%s\n' "$line"; return 0; fi
  done
  return 1
}
fail() {
  echo "FALLA: $1"; echo "--- stderr del servidor (últimas líneas) ---"; tail -n 15 "$LOG"
  [[ -n ${SRV_PID:-} ]] && kill "$SRV_PID" 2>/dev/null; exit 1
}

start=$SECONDS
send '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}'
init=$(read_id 1) || fail "el servidor no respondió a initialize"
echo "OK  initialize ($((SECONDS - start)) s, incluye la instalación)"
[[ $init == *buscacursos-uc* ]] || fail "initialize no identifica al servidor buscacursos-uc"

send '{"jsonrpc":"2.0","method":"notifications/initialized"}'
send '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
tools=$(read_id 2) || fail "sin respuesta a tools/list"
TOOLS="listar_periodos buscar_secciones buscar_en_catalogo obtener_requisitos consultar_catalogo
  actualizar_catalogo listar_recetas guardar_receta ejecutar_receta actualizar_extension obtener_programa
  obtener_vacantes"
for t in $TOOLS; do
  [[ $tools == *"\"$t\""* ]] || fail "falta la herramienta $t"
done
echo "OK  tools/list: $(wc -w <<<"$TOOLS") herramientas"

send '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"listar_periodos","arguments":{}}}'
periods=$(read_id 3) || fail "sin respuesta a listar_periodos"
if [[ $periods == *'"isError":true'* && $periods == *"verificación anti-bots"* ]]; then
  # Buscacursos a veces pide su verificación anti-bots a las máquinas de CI: no depende del
  # servidor, que igual la explica en vez de devolver datos vacíos.
  echo "SALTADO  listar_periodos: buscacursos.uc.cl pidió su verificación anti-bots (el servidor lo explica)"
  [[ -n ${GITHUB_ACTIONS:-} ]] && echo "::warning::listar_periodos saltado: buscacursos.uc.cl pidió su verificación anti-bots"
else
  # Los guardados vienen con "actual": false, así que uno actual solo puede venir de la UC.
  [[ $periods == *'"isError":false'* && $periods =~ actual\\\":\ ?true ]] || fail "listar_periodos falló: ${periods:0:300}"
  echo "OK  listar_periodos consultó la UC en vivo"
fi

send '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"obtener_requisitos","arguments":{"sigla":"IIC2233"}}}'
req=$(read_id 4) || fail "sin respuesta a obtener_requisitos"
[[ $req == *IIC1103* ]] || fail "obtener_requisitos falló: ${req:0:300}"
echo "OK  obtener_requisitos(IIC2233) consultó Catálogo UC en vivo"

# UTF-8 de ida y vuelta por stdin/stdout (en Windows la consola usa cp1252).
send '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"buscar_en_catalogo","arguments":{"nombre":"programación avanzada","limite":3}}}'
cat=$(read_id 5) || fail "sin respuesta a buscar_en_catalogo"
# Catálogo guarda los nombres sin tildes: si "ó" llegara corrupto, no habría resultados.
[[ $cat =~ \\\"total\\\":\ ?[1-9] ]] || fail "buscar_en_catalogo con tildes falló: ${cat:0:300}"
echo "OK  buscar_en_catalogo('programación avanzada') con tildes"

# La pregunta inversa sale de la foto del catálogo que viene en el paquete.
send '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"consultar_catalogo","arguments":{"sql":"SELECT COUNT(*) FROM requisitos WHERE requiere = '"'"'MAT1610'"'"'"}}}'
inv=$(read_id 6) || fail "sin respuesta a consultar_catalogo"
count='filas\\":(\\n| )*\[(\\n| )*\[(\\n| )*[1-9]'   # con o sin sangría (mcp 2.3 sangra; 2.4 no)
[[ $inv =~ $count ]] || fail "consultar_catalogo no encontró ramos que piden MAT1610: ${inv:0:300}"
echo "OK  consultar_catalogo: ramos que piden MAT1610, sin consultar a la UC"

# El programa sale de Catálogo UC en vivo o, si no se puede leer, del caché local (la foto del
# paquete o lo que guardó una corrida anterior que comparte la carpeta del caché).
send '{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"obtener_programa","arguments":{"sigla":"IIC2233"}}}'
prog=$(read_id 8) || fail "sin respuesta a obtener_programa"
[[ $prog == *'"isError":false'* && $prog == *"PROGRAMACION AVANZADA"* ]] || fail "obtener_programa falló: ${prog:0:300}"
if [[ $prog == *"Catálogo UC (en vivo)"* ]]; then
  echo "OK  obtener_programa(IIC2233) leyó Catálogo UC en vivo"
else
  echo "OK  obtener_programa(IIC2233) desde el caché local: no se pudo leer en Catálogo UC"
  [[ -n ${GITHUB_ACTIONS:-} ]] && echo "::warning::obtener_programa no leyó Catálogo UC en vivo; respondió el caché local"
fi

# Una receta corre aislada en otro proceso: puede consultar la UC, no otros sitios.
code='import requests\nprint(requests.get(\"https://catalogo.uc.cl/\", timeout=30).status_code)\ntry:\n    requests.get(\"https://example.com/\", timeout=10)\n    print(\"FUERA\")\nexcept Exception:\n    print(\"bloqueado\")'
send '{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"ejecutar_receta","arguments":{"codigo":"'"$code"'","segundos":90}}}'
rec=$(read_id 7) || fail "sin respuesta a ejecutar_receta"
[[ $rec == *bloqueado* && $rec != *FUERA* && $rec =~ codigo_salida\\\":\ ?0 ]] || fail "ejecutar_receta falló: ${rec:0:500}"
echo "OK  ejecutar_receta: consulta la UC y no puede salir a otros sitios"

send '{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"buscar_secciones","arguments":{"sigla":"IIC2233","periodo":"2024-1"}}}'
old=$(read_id 9) || fail "sin respuesta a buscar_secciones de un periodo antiguo"
[[ $old == *10760* && $old == *"foto guardada"* ]] || fail "los datos guardados no responden: ${old:0:500}"
echo "OK  buscar_secciones: un periodo antiguo sale de la foto incluida"

send '{"jsonrpc":"2.0","id":10,"method":"tools/call","params":{"name":"buscar_secciones","arguments":{"sigla":"IIC","periodo":"2020-1"}}}'
sem=$(read_id 10) || fail "sin respuesta a buscar_secciones de un periodo de data/periodos"
[[ $sem == *IIC* && $sem == *"CupoSmart"* && $sem != *'isError\":true'* ]] || fail "las fotos por semestre no responden: ${sem:0:500}"
echo "OK  buscar_secciones: la foto por semestre viene en la instalación"

pid=$SRV_PID
exec {SRV[1]}>&-   # cerrar stdin: el servidor debe terminar limpio
wait "$pid"; rc=$?
(( rc == 0 )) || fail "el servidor terminó con código $rc al cerrar stdin"
grep -E "^ *(Installed [0-9]+ package|Using CPython|Installed Python|Downloaded cpython)" "$LOG" | sed 's/^/uv: /'   # qué Python y paquetes instaló uv
echo "LISTO: el servidor MCP funciona en esta máquina"
