# Datos incluidos en el paquete

- `catalogo.jsonl.gz` y `programas.jsonl.gz`: foto del Catálogo UC.
- `historico-2021-2024.json.xz`: secciones de 2021-1 a 2024-1 (sin 2023-3), que Buscacursos ya
  no ofrece. Copia sin cambios de `coursedata.json.xz` del release
  [universal-5](https://github.com/kovaxis/buscacursos-dl/releases/tag/universal-5) de
  kovaxis/buscacursos-dl, el proyecto original (licencia MIT, ver `LICENSE`), guardada aquí para
  que siga disponible si ese repositorio desaparece.
  El archivo del release tiene fecha del 30 de diciembre de 2023: 2023-2 y 2024-1 son
  preliminares y vienen sin salas, 2023-2 además está incompleto (faltan secciones en siglas como
  RII, DER o DNO), y 2021 no trae vacantes. Algunos textos de profesores vienen con las palabras
  rotadas ("Fijar Por"); se corrigen al cargar, sin tocar el archivo.
  SHA-256: `84a7fdcd68e4c22ec245fba074214a7cc17fab889d553f2f522a1dd5b9e2cee9`.

## `periodos/`: una foto por semestre

Mismo formato que `historico-2021-2024.json.xz`, convertidas con `scripts/build_periods.py`
desde estas fuentes (no son oficiales de la UC; no hay datos de 2020-3, 2023-3, 2024-2, 2024-3 ni 2026-3):

| Periodos | Fuente (commit o release) | Licencia | Limitaciones |
|---|---|---|---|
| 2020-1, 2020-2 | [diegocostares/CupoSmart](https://github.com/diegocostares/CupoSmart) `c9b89ea`, `backend/data/sections.csv` | GPL-3.0 | fecha desconocida |
| 2025-2, 2026-1 | [jj-sm/buscacursos-dl](https://github.com/jj-sm/buscacursos-dl), release `2026-1`, `20252_20261.zip` | MIT, © 2021 Nicolás Mc Intyre | foto de marzo de 2026 |
| 2025-1, 2025-3 | [JVeloz19/Horario](https://github.com/JVeloz19/Horario) `2cc41e4`, `planner/terms/202520.json` y `202524.json` | sin licencia | foto de diciembre de 2026 |
| 2026-2, 2027-1 | [Keidiex/combinatoriauc](https://github.com/Keidiex/combinatoriauc) `1b63331`, `data/2026-2.json` y `data/2027-1.json` | sin licencia | fotos del 1 y del 23 de diciembre de 2026 (según sus `.meta.json`), sin vacantes por escuela, área ni categoría; 2027-1 viene sin formato (la escuela que falta se completa con la de otros semestres) |

Al convertir, los profesores quedan como "Nombre Apellido" y la escuela que falta se toma de
otros semestres. 2025-1 está incompleto (faltan ramos o secciones en unidades como MUC, FIM o ADU). 2025-1 y
2025-3 no traen categoría y sus profesores vienen con nombre completo, a diferencia de los demás
periodos.

SHA-256 de los archivos originales:

- `sections.csv`: `4251e6de242d750daf02d1d473f9d4ad646d9dbba7d97bad9f66dba3d5f0a5a5`
- `20252_20261.zip`: `395b58d3826c9edf5ef681079ba269b50cb0c83bc7ebc6ec8d51fa9be29661ff`
- `202520.json`: `efb27457e66837cca6762757a21c7a2f0696e562cd822c3edc5f15b490169d70`
- `202524.json`: `088e816062f7bace230eb1c2c292cef62fc9a78a485a6ffa43372b6e8a07a28b`
- `2026-2.json`: `24fc7d02f17d69bcde30a0b07075b949de412cdd9a850ae8da7e757f0f2d20b0`
- `2027-1.json`: `4137c66ce71d89718f327770ef68060bc4e8b8fe049675f748ccf827c2601794`
