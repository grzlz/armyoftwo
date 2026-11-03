#!/usr/bin/env python3
"""Lee la base SQLite de build_delta.py y escribe out/delta_secciones.html, un tablero autocontenido
(sin servidor) para explorar el delta por sección entre dos años cargados.

El archivo incluye una copia de solo lectura del asesor (parámetros por omisión, ámbito nacional y por
entidad, para cada partido y bloque) y del gasto registrado con su impacto. Para cambiar parámetros,
ver la asesoría por distrito o registrar gasto, usa servidor.py, que sirve este mismo tablero.

Uso: python make_dashboard.py [--db data/elecciones.sqlite] [--base 2021] [--target 2024] [--out out/delta_secciones.html]
"""
import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.resolve()))  # asesor y build_delta aunque se lance con -I o desde otra carpeta


def payload(con: sqlite3.Connection, base: int, target: int) -> dict:
    years = {r[0] for r in con.execute("SELECT anio FROM fuentes")}
    for y in (base, target):
        if y not in years:
            raise SystemExit(f"{y} no está cargado en la base (años: {sorted(years)}). Corre build_delta.py primero.")
    blocs = con.execute(
        "SELECT c.bloque, c.etiqueta, b.partidos FROM bloques_comparables c JOIN bloques b ON b.anio = c.anio_objetivo AND b.bloque = c.bloque "
        "WHERE c.anio_base = ? AND c.anio_objetivo = ? AND c.bloque <> 'OTROS' ORDER BY c.orden", (base, target)).fetchall()
    if not blocs:
        raise SystemExit(f"no hay bloques comparables entre {base} y {target} (las coaliciones cambiaron)")
    keys = [b[0] for b in blocs]
    votes = {}
    for y in (base, target):
        for clave, bloque, v in con.execute("SELECT clave, bloque, votos FROM bloques_seccion WHERE anio = ?", (y,)):
            votes[(y, clave, bloque)] = v
    rows = []
    for ent, dist, sec, lna, tota, lnb, totb, clave in con.execute(
            "SELECT sa.entidad_id, sb.distrito, sa.seccion, sa.lista_nominal, sa.total_votos, sb.lista_nominal, sb.total_votos, sa.clave "
            "FROM secciones sa JOIN secciones sb ON sb.anio = ? AND sb.clave = sa.clave WHERE sa.anio = ? ORDER BY sa.clave", (target, base)):
        rows.append([ent, dist or 0, sec, lna, tota, *[votes.get((base, clave, k), 0) for k in keys],
                     lnb, totb, *[votes.get((target, clave, k), 0) for k in keys]])
    only = lambda a, b: con.execute(  # noqa: E731
        "SELECT COUNT(*) FROM secciones s WHERE s.anio = ? AND NOT EXISTS (SELECT 1 FROM secciones t WHERE t.anio = ? AND t.clave = s.clave)",
        (a, b)).fetchone()[0]
    sources = {str(y): {"file": f, "preamble": p or "", "rows_in": n, "url": u or ""}
               for y, f, p, n, u in con.execute("SELECT anio, archivo, preambulo, filas_leidas, url FROM fuentes WHERE anio IN (?, ?)", (base, target))}
    return {
        "base": base, "target": target,
        "blocs": [{"key": k, "label": et, "members": p.split(",")} for k, et, p in blocs],
        "states": {str(k): v for k, v in con.execute("SELECT entidad_id, nombre FROM entidades")},
        "cols": ["ent", "dist", "sec", "ln_a", "tot_a", *[f"{k}_a" for k in keys], "ln_b", "tot_b", *[f"{k}_b" for k in keys]],
        "rows": rows, "only_base": only(base, target), "only_target": only(target, base),
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "sources": sources,
    }


def asesor_payload(con: sqlite3.Connection, base: int, target: int, servidor: bool) -> dict:
    import asesor as A
    out = {"modo": "servidor" if servidor else "estatico", "actores": A.actores(con, base, target),
           "params": A.PARAMS, "anio_siguiente": target + 3}
    if servidor:
        return out
    vistas = {}
    for a in out["actores"]:
        calc = A.calcular(con, a["key"], base, target, A.parametros())
        v = {"0": A.resumir(con, calc, top_d=15, top_s=25)}
        for e in sorted(int(x) for x in calc["S"]["entidad_id"].unique()):
            v[str(e)] = A.resumir(con, calc, e, top_d=12, top_s=15)
        vistas[a["key"]] = v
    out["vistas"] = vistas
    out["gasto"] = A.listar_gasto(con)
    out["impactos"] = [A.impacto(con, actor, anio) for actor, anio in A.ciclos_con_gasto(con)]
    return out


def render(con: sqlite3.Connection, base: int, target: int, template: Path | None = None, servidor: bool = False) -> str:
    """HTML del tablero. servidor=True deja que la página pida asesoría y gasto al API de servidor.py."""
    data = payload(con, base, target)
    data["asesor"] = asesor_payload(con, base, target, servidor)
    tpl = Path(template or HERE / "dashboard_template.html").read_text(encoding="utf-8")
    if "__DATA_JSON__" not in tpl:
        raise SystemExit("la plantilla no tiene el marcador __DATA_JSON__")
    import asesor as A
    blob = json.dumps(A.limpio(data), ensure_ascii=False, separators=(",", ":"), allow_nan=False).replace("</", "<\\/")
    return tpl.replace("__DATA_JSON__", blob)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(HERE / "data" / "elecciones.sqlite"))
    ap.add_argument("--base", type=int, default=2021)
    ap.add_argument("--target", type=int, default=2024)
    ap.add_argument("--template", default=str(HERE / "dashboard_template.html"))
    ap.add_argument("--out", default=str(HERE / "out" / "delta_secciones.html"))
    a = ap.parse_args()
    if not Path(a.db).exists():
        print(f"no existe {a.db}; corre build_delta.py primero", file=sys.stderr)
        return 1
    import build_delta as bd
    con = bd.connect(Path(a.db))  # aplica migraciones de esquema si hacen falta
    try:
        html = render(con, a.base, a.target, Path(a.template))
    finally:
        con.close()
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"escribí {out} ({out.stat().st_size / 1e6:.1f} MB)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
