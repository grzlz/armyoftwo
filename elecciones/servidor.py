#!/usr/bin/env python3
"""Servidor local del tablero con asesor y registro de gasto publicitario.

Sirve el mismo tablero que make_dashboard.py, pero la página pide la asesoría a este servidor, así que
los parámetros, el partido y el ámbito (hasta distrito) se recalculan al momento, y el gasto que registras
se guarda en la base SQLite.

    python servidor.py                 # http://127.0.0.1:8000
    python servidor.py --puerto 8080 --db data/elecciones.sqlite

Solo escucha en 127.0.0.1 y rechaza peticiones con otro Host u Origin, para que ninguna página web
externa pueda leer ni escribir en tu base a través del navegador.

API (JSON)
    GET    /api/actores
    GET    /api/asesoria?actor=bloque:MORENA_ALIADOS&entidad=19&distrito=5&alfa=0.5&tendencia=3&...
    GET    /api/gasto[?actor=...]
    POST   /api/gasto            cuerpo: actor, anio_eleccion, nivel, entidad_id, distrito, municipio_id,
                                 seccion, monto, canal, inicio, fin, nota
    DELETE /api/gasto/<id>
    GET    /api/impacto[?actor=...&anio=2024&banda=5]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import traceback
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))  # módulos hermanos aunque se lance con -I o desde otra carpeta
import asesor as A
import build_delta as bd
import make_dashboard as md

MAX_CUERPO = 20_000


def _int(v):
    if v in (None, ""):
        return None
    try:
        return int(v)
    except ValueError:
        raise ValueError(f"{v!r} no es un entero") from None


class Handler(BaseHTTPRequestHandler):
    server_version = "TableroElecciones/1.0"

    def log_message(self, fmt, *args):  # una línea por petición, sin ruido de favicon
        if "favicon" not in self.path:
            sys.stderr.write(f"{self.command} {self.path} -> {args[1] if len(args) > 1 else ''}\n")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(A.limpio(obj), ensure_ascii=False, allow_nan=False).encode(), "application/json; charset=utf-8")

    def _permitido(self, escritura: bool = False) -> bool:
        if self.headers.get("Host", "") not in self.server.hosts:
            self._json(403, {"error": "Host no permitido"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in {f"http://{h}" for h in self.server.hosts}:
            self._json(403, {"error": "Origen no permitido"})
            return False
        if escritura and not self.headers.get("Content-Type", "").startswith("application/json") and self.command == "POST":
            self._json(415, {"error": "Content-Type debe ser application/json"})
            return False
        return True

    def _con(self) -> sqlite3.Connection:
        return sqlite3.connect(self.server.db, timeout=10)

    def _run(self, fn) -> None:
        try:
            fn()
        except ValueError as e:
            self._json(400, {"error": str(e)})
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"error": "Error interno; revisa la consola del servidor."})

    def do_GET(self):
        if not self._permitido():
            return
        u = urlparse(self.path)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        base, target = self.server.par

        def go():
            with closing(self._con()) as con:
                if u.path in ("/", "/index.html"):
                    html = md.render(con, base, target, servidor=True)
                    return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                if u.path == "/api/actores":
                    return self._json(200, A.actores(con, base, target))
                if u.path == "/api/asesoria":
                    return self._json(200, A.asesoria(con, q.get("actor", ""), base, target, q,
                                                      entidad=_int(q.get("entidad")), distrito=_int(q.get("distrito"))))
                if u.path == "/api/gasto":
                    return self._json(200, A.listar_gasto(con, q.get("actor") or None))
                if u.path == "/api/impacto":
                    if q.get("actor"):
                        return self._json(200, A.impacto(con, q["actor"], _int(q.get("anio")) or target + 3, q))
                    return self._json(200, [A.impacto(con, a, y, q) for a, y in A.ciclos_con_gasto(con)])
                return self._json(404, {"error": "No existe"})
        self._run(go)

    def do_POST(self):
        if not self._permitido(escritura=True):
            return
        if urlparse(self.path).path != "/api/gasto":
            return self._json(404, {"error": "No existe"})
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_CUERPO:
            return self._json(413 if n > MAX_CUERPO else 400, {"error": "Cuerpo vacío o demasiado grande"})

        def go():
            try:
                body = json.loads(self.rfile.read(n))
            except json.JSONDecodeError:
                raise ValueError("JSON inválido") from None
            if not isinstance(body, dict):
                raise ValueError("se esperaba un objeto JSON")
            with closing(self._con()) as con:
                self._json(201, {"id": A.agregar_gasto(con, body)})
        self._run(go)

    def do_DELETE(self):
        if not self._permitido(escritura=True):
            return
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) != 3 or parts[:2] != ["api", "gasto"]:
            return self._json(404, {"error": "No existe"})

        def go():
            gid = _int(parts[2])
            with closing(self._con()) as con:
                if A.borrar_gasto(con, gid):
                    return self._json(200, {"borrado": gid})
                return self._json(404, {"error": f"No existe el registro #{gid}"})
        self._run(go)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(bd.DEFAULT_DB))
    ap.add_argument("--puerto", type=int, default=8000)
    ap.add_argument("--base", type=int)
    ap.add_argument("--target", type=int)
    a = ap.parse_args()
    db = Path(a.db)
    if not db.exists():
        print(f"no existe {db}; corre build_delta.py primero", file=sys.stderr)
        return 1
    with closing(bd.connect(db)) as con:  # crea tablas nuevas y migra el esquema antes de servir
        par = (a.base, a.target) if a.base and a.target else A.par_default(con)
    srv = ThreadingHTTPServer(("127.0.0.1", a.puerto), Handler)
    srv.db, srv.par = str(db), par
    port = srv.server_address[1]
    srv.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    print(f"Tablero en http://127.0.0.1:{port}  (base {db.name}, {par[0]} -> {par[1]}). Ctrl+C para salir.", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
