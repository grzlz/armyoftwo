#!/usr/bin/env python3
"""Pruebas del asesor, del registro de gasto y de la medición de impacto, sin red y con datos SINTÉTICOS.

  * coherencia de segmentos, palancas y presupuesto sugerido para cada partido y bloque
  * validación de parámetros y de registros de gasto
  * el estimador recupera un efecto inyectado (+8 pp en dos distritos) y da p <= 0.05;
    un gasto sin efecto da un efecto chico y p > 0.05
  * gasto para una elección futura: estado pendiente y alineación que suma 100 %
  * gasto por municipio
  * API de servidor.py: lectura, alta, baja y rechazo de Host ajeno

Uso: python tests/test_asesor.py
"""
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

T = Path(__file__).resolve().parent
ROOT = T.parent
sys.path.insert(0, str(ROOT))
import asesor as A  # noqa: E402
import build_delta as bd  # noqa: E402


def run(*args):
    r = subprocess.run([sys.executable, "-I", *map(str, args)], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"FALLÓ {args}\n{r.stdout}\n{r.stderr}")
    return r.stderr + r.stdout


def falla(fn, texto):
    try:
        fn()
    except ValueError as e:
        assert texto in str(e), f"esperaba {texto!r}, salió {e!r}"
        return
    raise AssertionError(f"no falló: esperaba {texto!r}")


def inyectar(con, entidad, distritos, pp):
    """Mueve pp puntos del total de votos de PAN+PRI+PRD a Morena+PT+PVEM en 2024 (simula un efecto conocido)."""
    for clave, tot in con.execute(f"SELECT clave, total_votos FROM secciones WHERE anio = 2024 AND entidad_id = ? "
                                  f"AND distrito IN ({','.join('?' * len(distritos))})", (entidad, *distritos)).fetchall():
        pan = con.execute("SELECT votos FROM bloques_seccion WHERE anio = 2024 AND clave = ? AND bloque = 'PAN_PRI_PRD'", (clave,)).fetchone()[0]
        mv = min(round(pp / 100 * tot), pan)
        con.execute("UPDATE bloques_seccion SET votos = votos + ? WHERE anio = 2024 AND clave = ? AND bloque = 'MORENA_ALIADOS'", (mv, clave))
        con.execute("UPDATE bloques_seccion SET votos = votos - ? WHERE anio = 2024 AND clave = ? AND bloque = 'PAN_PRI_PRD'", (mv, clave))
    con.commit()
    A._CACHE.clear()


def main() -> int:
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        run(T / "make_fixture.py", d / "computos")
        run(T / "make_sicee_fixture.py", d / "computos", d / "server")
        for y in (2021, 2024):
            (d / "raw" / str(y)).mkdir(parents=True)
            shutil.copy(d / "server" / f"FEDERALES_{y}" / f"DIPUTACIONES_FED_MR_{y}.zip", d / "raw" / str(y))
        db = d / "e.sqlite"
        run(ROOT / "build_delta.py", "--raw", d / "raw", "--db", db)
        con = bd.connect(db)

        # 1. coherencia de la asesoría
        acts = A.actores(con, 2021, 2024)
        assert {a["key"] for a in acts} >= {"bloque:MORENA_ALIADOS", "bloque:PAN_PRI_PRD", "bloque:MC", "partido:MC", "partido:MORENA"}
        for a in acts:
            c = A.calcular(con, a["key"], 2021, 2024, A.parametros())
            S = c["S"]
            assert ((S["segmento"] != "Terreno rival") | (S["palancas"] == "Sin inversión")).all(), a
            assert (S.loc[S["palancas"].isin(["Mantener", "Sin inversión"]), "prioridad"] == 0).all(), a
            assert S["segmento"].isin(A.SEGMENTOS + ["Sin datos"]).all(), a
            r = A.resumir(con, c, 19)
            if r["resumen"] and sum(s["prioridad"] for s in r["segmentos"]) > 0:
                assert abs(sum(s["pct_sugerido"] for s in r["segmentos"]) - 100) < 1e-6, a
            json.dumps(r, allow_nan=False)
        r = A.asesoria(con, "bloque:MORENA_ALIADOS", params={"alfa": 0})
        assert r["consejos"][0]["tipo"] == "tendencia" and "2027" in r["consejos"][0]["texto"]
        r1 = A.asesoria(con, "bloque:MC", params={"alfa": 1}, entidad=19)
        r0 = A.asesoria(con, "bloque:MC", params={"alfa": 0}, entidad=19)
        assert r1["distritos"] != r0["distritos"], "alfa debe cambiar la proyección"
        falla(lambda: A.parametros({"alfa": 2}), "alfa debe estar entre 0 y 1")
        falla(lambda: A.parametros({"volado": 20, "lejano": 10}), "volado no puede ser mayor")
        falla(lambda: A.asesoria(con, "partido:XYZ"), "no está disponible")

        # 2. validación de gasto
        ok = {"actor": "bloque:MORENA_ALIADOS", "anio_eleccion": 2024, "nivel": "distrito", "entidad_id": 19, "distrito": 3, "monto": "250,000"}
        falla(lambda: A.agregar_gasto(con, {**ok, "distrito": None}), "falta distrito")
        falla(lambda: A.agregar_gasto(con, {**ok, "monto": -1}), "mayor o igual a 0")
        falla(lambda: A.agregar_gasto(con, {**ok, "nivel": "colonia"}), "nivel debe ser")
        falla(lambda: A.agregar_gasto(con, {**ok, "entidad_id": 40}), "entidad_id debe ser")
        falla(lambda: A.agregar_gasto(con, {**ok, "inicio": "2024-05-01", "fin": "2024-04-01"}), "inicio no puede ser posterior")
        falla(lambda: A.agregar_gasto(con, {**ok, "distrito": 98}), "ninguna sección cargada coincide")

        # 3. efecto conocido y efecto nulo
        inyectar(con, 19, (3, 5), 8.0)
        A.agregar_gasto(con, ok)
        A.agregar_gasto(con, {**ok, "distrito": 5, "monto": 400000})
        sec3 = con.execute("SELECT seccion FROM secciones WHERE anio = 2024 AND entidad_id = 19 AND distrito = 3 ORDER BY seccion LIMIT 1").fetchone()[0]
        A.agregar_gasto(con, {**ok, "nivel": "seccion", "seccion": sec3, "monto": 50000})  # tercera intensidad para dosis-respuesta
        im = A.impacto(con, "bloque:MORENA_ALIADOS", 2024)
        assert im["estado"] == "medido" and abs(im["efecto_pp"] - 8) < 3 and im["p_valor"] <= 0.05, im
        grandes = [g for g in im["por_registro"] if g["secciones"] >= 20]
        assert len(grandes) == 2 and all(g["efecto_pp"] > 4 and g["concluyente"] for g in grandes), im["por_registro"]
        assert not next(g for g in im["por_registro"] if g["secciones"] == 1)["concluyente"], "una sola sección no debe ser concluyente"
        assert im["dosis"] and im["costo_por_voto"] > 0
        A.agregar_gasto(con, {**ok, "actor": "bloque:MC", "entidad_id": 9, "distrito": 5, "monto": 300000})
        nulo = A.impacto(con, "bloque:MC", 2024)
        assert abs(nulo["efecto_pp"]) < 3 and nulo["p_valor"] > 0.05, nulo

        # 4. elección futura y 5. municipio
        mun = con.execute("SELECT municipio_id, COUNT(*) FROM secciones WHERE anio = 2024 AND entidad_id = 19 GROUP BY 1 ORDER BY 2 DESC").fetchone()
        assert mun[0] is not None, "el fixture SICEE debe traer municipio"
        A.agregar_gasto(con, {"actor": "partido:MC", "anio_eleccion": 2027, "nivel": "municipio", "entidad_id": 19,
                              "municipio_id": mun[0], "monto": 100000, "canal": "Espectaculares"})
        A.agregar_gasto(con, {"actor": "partido:MC", "anio_eleccion": 2027, "nivel": "seccion", "entidad_id": 19, "seccion": 20, "monto": 5000})
        pen = A.impacto(con, "partido:MC", 2027)
        esperadas = con.execute(
            "SELECT COUNT(*) FROM secciones b WHERE b.anio = 2024 AND b.entidad_id = 19 AND (b.municipio_id = ? OR b.seccion = 20) "
            "AND EXISTS (SELECT 1 FROM secciones a WHERE a.anio = 2021 AND a.clave = b.clave)", (mun[0],)).fetchone()[0]
        assert pen["estado"] == "pendiente" and pen["linea_base"]["secciones"] == esperadas, (pen["linea_base"], esperadas)
        assert abs(sum(x["pct_gasto"] for x in pen["alineacion"]) - 100) < 1e-6
        assert A.impacto(con, "partido:PAN", 2027)["estado"] == "sin_gasto"
        lst = A.listar_gasto(con)
        assert len(lst) == 6 and "Nuevo León, distrito 3" in {g["ambito"] for g in lst}, [g["ambito"] for g in lst]
        assert [g["anio_eleccion"] for g in lst] == sorted(g["anio_eleccion"] for g in lst)
        con.close()

        # 6. servidor
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
        srv = subprocess.Popen([sys.executable, "-I", ROOT / "servidor.py", "--db", db, "--puerto", str(port)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=ROOT)
        try:
            def call(method, path, body=None, headers=None):
                h = {"Content-Type": "application/json"} if body is not None else {}
                h.update(headers or {})
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers=h,
                                             data=json.dumps(body).encode() if body is not None else None)
                try:
                    with urllib.request.urlopen(req, timeout=60) as r:
                        return r.status, r.read()
                except urllib.error.HTTPError as e:
                    return e.code, e.read()
            for _ in range(100):
                try:
                    if call("GET", "/api/actores")[0] == 200:
                        break
                except urllib.error.URLError:
                    if srv.poll() is not None:
                        sys.exit("servidor.py terminó:\n" + srv.stderr.read().decode())
                    time.sleep(0.1)
            st, body = call("GET", "/api/asesoria?actor=partido:MC&entidad=19&distrito=1&alfa=0.2")
            assert st == 200 and json.loads(body)["params"]["alfa"] == 0.2
            assert call("GET", "/api/asesoria?actor=partido:MC&alfa=9")[0] == 400
            st, body = call("POST", "/api/gasto", {**ok, "actor": "partido:MC", "anio_eleccion": 2027})
            assert st == 201, body
            gid = json.loads(body)["id"]
            assert call("POST", "/api/gasto", {**ok}, {"Origin": "https://otro.example"})[0] == 403
            assert call("GET", "/api/gasto", None, {"Host": "otro.example"})[0] == 403
            assert call("DELETE", f"/api/gasto/{gid}")[0] == 200 and call("DELETE", f"/api/gasto/{gid}")[0] == 404
            st, html = call("GET", "/")
            assert st == 200 and b'"modo":"servidor"' in html
        finally:
            srv.terminate()
            srv.wait(10)
        run(ROOT / "make_dashboard.py", "--db", db, "--out", d / "t.html")
        assert '"modo":"estatico"' in (d / "t.html").read_text(encoding="utf-8")
    print("OK: asesor coherente, validación de gasto, efecto inyectado recuperado, efecto nulo, ciclo pendiente, municipio y API")
    return 0


if __name__ == "__main__":
    sys.exit(main())
