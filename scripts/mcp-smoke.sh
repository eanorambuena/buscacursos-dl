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
for t in listar_periodos buscar_secciones buscar_en_catalogo obtener_requisitos obtener_programa obtener_vacantes; do
  [[ $tools == *"\"$t\""* ]] || fail "falta la herramienta $t"
done
echo "OK  tools/list: 6 herramientas"

send '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"listar_periodos","arguments":{}}}'
periods=$(read_id 3) || fail "sin respuesta a listar_periodos"
[[ $periods == *'"isError":false'* && $periods == *periodo* ]] || fail "listar_periodos falló: ${periods:0:300}"
echo "OK  listar_periodos consultó la UC en vivo"

send '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"obtener_requisitos","arguments":{"sigla":"IIC2233"}}}'
req=$(read_id 4) || fail "sin respuesta a obtener_requisitos"
[[ $req == *IIC1103* ]] || fail "obtener_requisitos falló: ${req:0:300}"
echo "OK  obtener_requisitos(IIC2233) consultó Catálogo UC en vivo"

# UTF-8 de ida y vuelta por stdin/stdout (en Windows la consola usa cp1252).
send '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"buscar_en_catalogo","arguments":{"nombre":"programación avanzada","limite":3}}}'
cat=$(read_id 5) || fail "sin respuesta a buscar_en_catalogo"
# Catálogo guarda los nombres sin tildes: si "ó" llegara corrupto, no habría resultados.
[[ $cat =~ \\\"total\\\":\ [1-9] ]] || fail "buscar_en_catalogo con tildes falló: ${cat:0:300}"
echo "OK  buscar_en_catalogo('programación avanzada') con tildes"

pid=$SRV_PID
exec {SRV[1]}>&-   # cerrar stdin: el servidor debe terminar limpio
wait "$pid"; rc=$?
(( rc == 0 )) || fail "el servidor terminó con código $rc al cerrar stdin"
grep -E "^ *(Installed [0-9]+ package|Using CPython|Installed Python)" "$LOG" | sed 's/^/uv: /'   # qué Python y paquetes instaló uv
echo "LISTO: el servidor MCP funciona en esta máquina"
