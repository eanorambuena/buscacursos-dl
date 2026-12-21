"""Arma extensiones .mcpb autocontenidas: traen su propio Python y todas las dependencias.

La extensión normal (scripts/build_mcpb.py) es de tipo `uv`: en la primera consulta
Claude Desktop baja Python y las dependencias desde internet, lo que tarda y puede
fallar (red de la universidad, proxy, versión de Claude Desktop sin runtime uv).
Estas no descargan nada al instalarse: se arma una por plataforma con un Python de
python-build-standalone (vía `uv python install`) y las dependencias del uv.lock ya
instaladas en su site-packages (así también las ven las recetas, que corren con `-I`).

Uso: python scripts/build_mcpb_standalone.py [windows macos linux]
Deja build/standalone/<plataforma>/ y, si hay `npx`, build/buscacursos-uc-<plataforma>.mcpb.
Requiere `uv` en el PATH y Python 3.11+.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_mcpb  # noqa: E402

ROOT = build_mcpb.ROOT
BASE = build_mcpb.OUT  # build/mcpb: paquete, server.py y uv.lock
OUT = ROOT / "build" / "standalone"
PYTHON = "3.12.13"

# plataforma -> [(carpeta del Python, clave de `uv python install`, plataforma de los wheels)]
TARGETS = {
    "windows": [("python", "windows-x86_64-none", "x86_64-pc-windows-msvc")],
    "macos": [("python-arm64", "macos-aarch64-none", "aarch64-apple-darwin"),
              ("python-x86_64", "macos-x86_64-none", "x86_64-apple-darwin")],
    "linux": [("python", "linux-x86_64-gnu", "x86_64-manylinux_2_28")],
}
PLATFORM = {"windows": "win32", "macos": "darwin", "linux": "linux"}

# Lo que la extensión nunca usa: pesa y no aporta (las recetas no tienen interfaz gráfica).
_TRIM = ("test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "pydoc_data")

# macOS y Linux: un script de sh elige el Python (arquitectura en macOS) y le devuelve el
# permiso de ejecución y quita la cuarentena, que se pueden perder al descomprimir el .mcpb.
RUN_SH = """#!/bin/sh
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
py="$dir/python"
if [ "$(uname -s)" = Darwin ]; then
  case "$(uname -m)" in arm64) py="$dir/python-arm64" ;; *) py="$dir/python-x86_64" ;; esac
  xattr -dr com.apple.quarantine "$py" 2>/dev/null
fi
chmod +x "$py/bin/python3.12" 2>/dev/null
exec "$py/bin/python3.12" -s "$dir/server.py" "$@"
"""


def _install_python(key: str, dest: Path) -> None:
    cache = ROOT / "build" / "pythons" / key
    if not any(cache.glob("cpython-*")):
        subprocess.run(["uv", "python", "install", f"cpython-{PYTHON}-{key}", "--no-bin"],
                       env={**os.environ, "UV_PYTHON_INSTALL_DIR": str(cache)}, check=True)
    src = next(p for p in cache.glob(f"cpython-{PYTHON}-*") if p.is_dir() and not p.is_symlink())
    shutil.copytree(src, dest, symlinks=True)
    lib = _stdlib(dest)
    for name in _TRIM:
        shutil.rmtree(lib / name, ignore_errors=True)
    for name in ("include", "share", "tcl"):
        shutil.rmtree(dest / name, ignore_errors=True)
    for path in list(dest.rglob("__pycache__")):
        shutil.rmtree(path, ignore_errors=True)
    for pattern in ("_tkinter*", "tcl*", "tk*", "libtcl*", "libtk*"):
        for path in list((dest / "DLLs").glob(pattern)) + list((dest / "lib").glob(pattern)):
            shutil.rmtree(path, ignore_errors=True) if path.is_dir() else path.unlink()
    for name in ("libs", "Scripts"):  # Windows: bibliotecas para compilar y pip, que no se usan
        shutil.rmtree(dest / name, ignore_errors=True)
    # Los enlaces simbólicos (python3 -> python3.12, ...) no sobreviven igual en el .mcpb:
    # run.sh llama a python3.12 directo, así que se quitan todos.
    for path in [p for p in dest.rglob("*") if p.is_symlink()]:
        path.unlink()
    (lib / "EXTERNALLY-MANAGED").unlink(missing_ok=True)


def _stdlib(python_dir: Path) -> Path:
    # Se distingue por python.exe y no por si existe "Lib": en macOS el disco no distingue
    # mayúsculas, "Lib" calza con "lib" y las dependencias iban a parar fuera del sys.path.
    if (python_dir / "python.exe").is_file():
        return python_dir / "Lib"
    return python_dir / "lib" / "python3.12"


def _site_packages(python_dir: Path) -> Path:
    return _stdlib(python_dir) / "site-packages"


def build(target: str, requirements: Path) -> Path:
    out = OUT / target
    shutil.rmtree(out, ignore_errors=True)
    shutil.copytree(BASE, out, ignore=shutil.ignore_patterns("pyproject.toml", "uv.lock", ".python-version"))
    for folder, key, wheels in TARGETS[target]:
        _install_python(key, out / folder)
        common = ["uv", "pip", "install", "--quiet", "--only-binary", ":all:", "--python-platform", wheels,
                  "--python-version", "3.12", "--target", str(_site_packages(out / folder))]
        # Primero las versiones exactas del uv.lock. Si alguna ya no publica wheels para esta
        # plataforma (cryptography dejó los Mac Intel), se resuelve de nuevo solo para ella.
        if subprocess.run([*common, "--no-deps", "-r", str(requirements)]).returncode:
            print(f"{target}/{folder}: el uv.lock no tiene wheels para {wheels}; se resuelve de nuevo")
            subprocess.run([*common, *build_mcpb.project_dependencies()], check=True)
        if not (_site_packages(out / folder) / "mcp").is_dir():
            sys.exit(f"{target}/{folder}: las dependencias no quedaron en {_site_packages(out / folder)}")

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    config = manifest["server"]["mcp_config"]
    if target == "windows":
        command, args = "${__dirname}/python/python.exe", ["-s", "${__dirname}/server.py"]
    else:
        (out / "run.sh").write_text(RUN_SH, encoding="utf-8", newline="\n")
        command, args = "/bin/sh", ["${__dirname}/run.sh"]
    manifest["server"] = {"type": "binary", "entry_point": "server.py",
                          "mcp_config": {"command": command, "args": args, "env": config.get("env", {})}}
    manifest["compatibility"] = {**manifest.get("compatibility", {}), "platforms": [PLATFORM[target]]}
    manifest["compatibility"].pop("runtimes", None)
    manifest["long_description"] = manifest["long_description"].replace(
        "Claude Desktop instala Python y las dependencias por su cuenta (runtime uv), así que no hay que instalar nada más.",
        "Trae su propio Python y todas las dependencias: no descarga nada al instalarse ni hay que instalar nada más.")
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                       encoding="utf-8", newline="\n")
    return out


def main() -> None:
    targets = sys.argv[1:] or list(TARGETS)
    unknown = set(targets) - set(TARGETS)
    if unknown:
        sys.exit(f"Plataformas desconocidas: {', '.join(sorted(unknown))}. Opciones: {', '.join(TARGETS)}")
    build_mcpb.main()
    requirements = ROOT / "build" / "requirements-standalone.txt"
    subprocess.run(["uv", "export", "--directory", str(BASE), "--frozen", "--no-hashes", "--no-header",
                    "--no-emit-project", "--output-file", str(requirements)], check=True, stdout=subprocess.DEVNULL)
    npx = shutil.which("npx")
    for target in targets:
        out = build(target, requirements)
        if npx:
            bundle = ROOT / "build" / f"buscacursos-uc-{target}.mcpb"
            subprocess.run([npx, "-y", "@anthropic-ai/mcpb@2", "validate", str(out / "manifest.json")], check=True)
            subprocess.run([npx, "-y", "@anthropic-ai/mcpb@2", "pack", str(out), str(bundle)], check=True)
            print(bundle)
        else:
            print(out)


if __name__ == "__main__":
    main()
