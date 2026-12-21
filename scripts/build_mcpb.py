"""Arma la carpeta de la extensión .mcpb en build/mcpb (luego: `mcpb pack build/mcpb`).

Copia el manifiesto, el punto de entrada, el .python-version y el paquete bc_scraper, y escribe un
pyproject.toml mínimo con las mismas dependencias del proyecto, para que el
runtime uv de Claude Desktop instale solo eso (sin construir el paquete), y su
uv.lock, para que todas las instalaciones de una versión usen las mismas
dependencias. Requiere `uv` en el PATH.
"""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "build" / "mcpb"
# .python-version fija el Python que uv baja: el uv.lock trae wheels (pywin32 solo eso) para versiones conocidas.
FILES = ("manifest.json", "server.py", ".python-version")
_VERSION = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.M)


def project_dependencies() -> list:
    import tomllib

    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]


def main() -> None:
    import tomllib  # Python 3.11+ (solo para armar el paquete, no en runtime)

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = _VERSION.search((ROOT / "bc_scraper" / "__init__.py").read_text(encoding="utf-8")).group(1)
    manifest = json.loads((ROOT / "mcpb" / "manifest.json").read_text(encoding="utf-8"))
    if manifest["version"] != version:
        sys.exit(f"mcpb/manifest.json dice {manifest['version']} y bc_scraper/__init__.py {version}")

    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    for name in FILES:
        shutil.copy2(ROOT / "mcpb" / name, OUT / name)
    shutil.copy2(ROOT / "LICENSE", OUT / "LICENSE")
    # Solo lo versionado en git: un archivo suelto en la carpeta no entra al paquete.
    tracked = subprocess.run(["git", "ls-files", "-z", "bc_scraper"], cwd=ROOT, check=True,
                             capture_output=True).stdout.decode("utf-8").split("\0")
    for rel in filter(None, tracked):
        (OUT / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, OUT / rel)

    deps = ",\n".join(f"    {json.dumps(d)}" for d in project["dependencies"])
    (OUT / "pyproject.toml").write_text(
        f'[project]\nname = "{manifest["name"]}"\nversion = "{version}"\n'
        f'requires-python = "{project["requires-python"]}"\ndependencies = [\n{deps},\n]\n\n'
        "[tool.uv]\npackage = false\n",
        encoding="utf-8", newline="\n",
    )
    subprocess.run(["uv", "lock", "--directory", str(OUT)], check=True)
    print(OUT)


if __name__ == "__main__":
    main()
