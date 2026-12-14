#!/usr/bin/env python3
"""Asesor mecánico de campaña y medición del impacto del gasto publicitario.

Todo es aritmética explícita sobre la base SQLite de build_delta.py: no hay modelos entrenados ni texto
generado por IA. Las mismas cifras producen siempre el mismo consejo; cambian si cambian los datos, el
actor, el ámbito o los parámetros.

ACTOR: un bloque ('bloque:MORENA_ALIADOS') o un partido ('partido:MC'). Los votos de partido incluyen una
parte igual de cada combinación de coalición que lo contiene.

ASESORÍA (par base -> objetivo, p. ej. 2021 -> 2024; la proyección es para objetivo + 3)
  Distrito (la unidad que gana el escaño de mayoría relativa):
    rival            el otro actor del mismo tipo con mayor porcentaje proyectado en el distrito
                     (con alfa = 0, el más votado en el año objetivo)
    proyección       pct_objetivo + alfa * (pct_objetivo - pct_base), igual para el rival
    margen_p         proyección propia - proyección del rival
    clase            Segura (> lejano) | Favorable (> volado) | Volado (±volado) | Alcanzable (> -lejano) | Lejana
    peso             max(0, 1 - |margen_p| / ancho): 1 en un empate proyectado, 0 lejos de él
  Sección (contra el rival de su distrito):
    segmento         margen_p >= competida: Bastión, o Bastión en erosión si cae `tendencia` pp o más
                     |margen_p| < competida: Competida, Competida al alza, Competida a la baja
                     margen_p <= -competida: Bastión en erosión si hoy va adelante; si no, Avance en terreno
                     rival (sube `tendencia` pp o más) o Terreno rival
    votos_movibles   total_votos * (|cambio propio| + |cambio del rival|) / 2 / 100: el voto que ya se movió
    brecha           mediana estatal de participación - participación de la sección (pp)
    votos_gotv       si va adelante y brecha > 0: lista_nominal * brecha/100 * (pct - pct_rival)/100
                     (votos netos si la participación subiera a la mediana con nuevos votantes iguales a los actuales)
    palancas         Defender (adelante y a la baja), Persuadir (competida o avance), Movilizar (adelante y
                     brecha >= `brecha`), Mantener (bastión sin lo anterior), Sin inversión (terreno rival)
    prioridad        peso del distrito * (votos_movibles si la palanca es Persuadir o Defender
                     + votos_gotv si es Movilizar); "Mantener" y "Sin inversión" valen 0. El % sugerido de
                     presupuesto es proporcional a la prioridad dentro del ámbito

IMPACTO DEL GASTO (diferencias en diferencias con controles emparejados)
  Cada registro de gasto se reparte entre las secciones de su ámbito en proporción a la lista nominal.
  Para la elección Y del gasto y el último año base B cargado antes de Y:
    cambio_i         pct_Y - pct_B del actor en la sección i
    contrafactual_i  cambio promedio (ponderado por votos) de las secciones SIN gasto de la misma entidad con
                     pct_B a ±banda pp de la sección i
    efecto           promedio ponderado por votos de (cambio_i - contrafactual_i) en las secciones con gasto
    p_valor          prueba de placebo: se repite el cálculo con secciones sin gasto elegidas al azar
                     (mismo número por entidad); p = proporción de placebos con |efecto| >= |efecto real|
  También: efecto en participación, votos netos, costo por voto, efecto por registro y por tercil de
  intensidad (pesos por elector). Si Y aún no está cargado, el estado es "pendiente" y se reporta la línea
  base y cómo se reparte el gasto entre los segmentos de la asesoría actual.

Uso:
    python asesor.py actores
    python asesor.py consejo --actor bloque:MORENA_ALIADOS [--entidad 19] [--distrito 5] [--alfa 0.5] [--guardar]
    python asesor.py gasto agregar --actor partido:MC --anio 2027 --nivel distrito --entidad 19 --distrito 5 \\
        --monto 250000 --canal Meta --inicio 2027-04-01 --fin 2027-05-31
    python asesor.py gasto importar gasto.csv
    python asesor.py gasto listar
    python asesor.py gasto borrar 3
    python asesor.py impacto --actor partido:MC --anio 2024
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sqlite3
import sys
import threading
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))  # módulos hermanos aunque se lance con -I o desde otra carpeta
import build_delta as bd

HERE = Path(__file__).parent
PARAMS = {
    "alfa": 0.5,       # fracción de la tendencia base -> objetivo que se proyecta a la siguiente elección
    "tendencia": 3.0,  # pp de cambio que cuentan como "al alza" o "a la baja"
    "competida": 10.0,  # pp: margen proyectado de sección considerado competido
    "volado": 3.0,     # pp: margen proyectado de distrito considerado volado
    "lejano": 10.0,    # pp: margen de distrito a partir del cual es seguro o lejano
    "ancho": 15.0,     # pp: margen de distrito donde la prioridad llega a cero
    "brecha": 5.0,     # pp bajo la mediana estatal de participación que activan "Movilizar"
    "banda": 5.0,      # pp: tolerancia para emparejar secciones de control en la medición de impacto
}
LIMITES = {"alfa": (0, 1), "tendencia": (0, 50), "competida": (0.5, 100), "volado": (0, 50), "lejano": (0, 100),
           "ancho": (1, 100), "brecha": (0, 100), "banda": (0.5, 50)}
NIVELES = ("entidad", "distrito", "municipio", "seccion")
CLASES = ["Segura", "Favorable", "Volado", "Alcanzable", "Lejana"]
SEGMENTOS = ["Bastión", "Bastión en erosión", "Competida al alza", "Competida", "Competida a la baja",
             "Avance en terreno rival", "Terreno rival"]
NOMBRE_PARTIDO = {"MORENA": "Morena"}
PERMUTACIONES = 200


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def parametros(d: dict | None = None) -> dict:
    p = dict(PARAMS)
    for k, (lo, hi) in LIMITES.items():
        v = (d or {}).get(k)
        if v in (None, ""):
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{k} debe ser un número") from None
        if not (lo <= v <= hi) or math.isnan(v):
            raise ValueError(f"{k} debe estar entre {lo} y {hi}")
        p[k] = v
    if p["volado"] > p["lejano"]:
        raise ValueError("volado no puede ser mayor que lejano")
    return p


def fmt_pp(x: float) -> str:
    return "sin dato" if x is None or not np.isfinite(x) else f"{x:+.1f} pp"


def fmt_n(x: float) -> str:
    return f"{x:,.0f}"


def pl(n: int, singular: str, plural: str) -> str:
    return f"{fmt_n(n)} {singular if n == 1 else plural}"


# ---------------------------------------------------------------- años y actores
def anios(con: sqlite3.Connection) -> list[int]:
    return [r[0] for r in con.execute("SELECT anio FROM fuentes ORDER BY anio")]


def par_default(con: sqlite3.Connection) -> tuple[int, int]:
    ys = anios(con)
    if len(ys) < 2:
        raise ValueError("se necesitan al menos dos elecciones cargadas (build_delta.py)")
    return ys[-2], ys[-1]


def actores(con: sqlite3.Connection, base: int, target: int) -> list[dict]:
    out = [{"key": f"bloque:{k}", "label": et, "tipo": "bloque"} for k, et in con.execute(
        "SELECT bloque, etiqueta FROM bloques_comparables WHERE anio_base = ? AND anio_objetivo = ? AND bloque <> 'OTROS' "
        "ORDER BY orden", (base, target))]
    for partido, _ in con.execute(
            "SELECT partido, SUM(votos) FROM partidos_seccion WHERE anio = ? AND partido IN "
            "(SELECT DISTINCT partido FROM partidos_seccion WHERE anio = ?) GROUP BY partido ORDER BY 2 DESC", (target, base)):
        out.append({"key": f"partido:{partido}", "label": NOMBRE_PARTIDO.get(partido, partido), "tipo": "partido"})
    return out


def etiqueta(con: sqlite3.Connection, actor: str) -> str:
    tipo, key = actor.split(":", 1)
    if tipo == "bloque":
        r = con.execute("SELECT etiqueta FROM bloques WHERE bloque = ? ORDER BY anio DESC LIMIT 1", (key,)).fetchone()
        return r[0] if r else key
    return NOMBRE_PARTIDO.get(key, key)


def validar_actor(con: sqlite3.Connection, actor: str, base: int, target: int) -> tuple[str, str]:
    if not isinstance(actor, str) or not re.fullmatch(r"(bloque|partido):[A-Z0-9_]+", actor):
        raise ValueError("actor debe ser 'bloque:CLAVE' o 'partido:SIGLAS', p. ej. bloque:MORENA_ALIADOS o partido:MC")
    if actor not in {a["key"] for a in actores(con, base, target)}:
        raise ValueError(f"{actor} no está disponible en {base} y {target}; usa `asesor.py actores`")
    tipo, key = actor.split(":", 1)
    return tipo, key


# ---------------------------------------------------------------- datos por sección (con caché)
_CACHE: dict = {}
_LOCK = threading.Lock()


def _firma(con: sqlite3.Connection) -> tuple:
    db = con.execute("PRAGMA database_list").fetchone()[2]
    return db, con.execute("SELECT group_concat(anio || ':' || sha256, ',') FROM fuentes").fetchone()[0]


def datos(con: sqlite3.Connection, base: int, target: int, tipo: str):
    """Secciones presentes en ambos años y votos por actor del tipo pedido (bloques o partidos)."""
    key = (_firma(con), base, target, tipo)
    with _LOCK:
        if key in _CACHE:
            return _CACHE[key]
    sec = pd.read_sql_query(
        "SELECT sb.clave, sb.entidad_id, sb.distrito, sb.municipio_id, sb.seccion, sa.lista_nominal AS ln_b, "
        "sb.lista_nominal AS ln_t, sa.total_votos AS tot_b, sb.total_votos AS tot_t, sa.participacion AS part_b, "
        "sb.participacion AS part_t FROM secciones sa JOIN secciones sb ON sb.clave = sa.clave AND sb.anio = ? "
        "WHERE sa.anio = ? ORDER BY sb.clave", con, params=(target, base)).set_index("clave")
    sec["distrito"] = sec["distrito"].fillna(0).astype(int)
    if tipo == "bloque":
        keys = [r[0] for r in con.execute(
            "SELECT bloque FROM bloques_comparables WHERE anio_base = ? AND anio_objetivo = ? AND bloque <> 'OTROS' ORDER BY orden",
            (base, target))]
        v = pd.read_sql_query("SELECT anio, clave, bloque AS actor, votos FROM bloques_seccion WHERE anio IN (?, ?)",
                              con, params=(base, target))
    else:
        keys = [a["key"].split(":", 1)[1] for a in actores(con, base, target) if a["tipo"] == "partido"]
        v = pd.read_sql_query("SELECT anio, clave, partido AS actor, votos FROM partidos_seccion WHERE anio IN (?, ?)",
                              con, params=(base, target))
    v = v[v["actor"].isin(keys)]
    piv = lambda y: (v[v["anio"] == y].pivot(index="clave", columns="actor", values="votos")  # noqa: E731
                     .reindex(index=sec.index, columns=keys).fillna(0.0))
    out = (sec, piv(base), piv(target))
    with _LOCK:
        _CACHE.clear() if len(_CACHE) > 16 else None
        _CACHE[key] = out
    return out


def _pick(frame: pd.DataFrame, cols: pd.Series) -> np.ndarray:
    """frame[fila, cols[fila]] vectorizado."""
    idx = frame.columns.get_indexer(cols)
    out = np.full(len(frame), np.nan)
    ok = idx >= 0
    out[ok] = frame.to_numpy()[np.flatnonzero(ok), idx[ok]]
    return out


# ---------------------------------------------------------------- asesoría
def calcular(con: sqlite3.Connection, actor: str, base: int, target: int, p: dict) -> dict:
    """Tablas completas (todas las secciones y distritos) de la asesoría para un actor."""
    tipo, key = validar_actor(con, actor, base, target)
    sec, vb, vt = datos(con, base, target, tipo)
    if vt.shape[1] < 2:
        raise ValueError("se necesita al menos un rival del mismo tipo")
    a = p["alfa"]
    labels = {k: (etiqueta(con, f"{tipo}:{k}")) for k in vt.columns}

    gk = [sec["entidad_id"], sec["distrito"]]
    tb, tt = sec.groupby(gk)["tot_b"].sum(), sec.groupby(gk)["tot_t"].sum()
    sb = vb.groupby(gk).sum().div(tb.where(tb > 0), axis=0) * 100
    st = vt.groupby(gk).sum().div(tt.where(tt > 0), axis=0) * 100
    # Rival: el otro actor con mayor porcentaje PROYECTADO, para que el margen proyectado sea contra quien
    # iría segundo (o primero) en la siguiente elección; con alfa = 0 es el más votado hoy.
    proy_otros = (st + a * (st - sb).fillna(0)).drop(columns=key)
    D = pd.DataFrame(index=st.index)
    D["pct_b"], D["pct_t"] = sb[key], st[key]
    D["d"] = D["pct_t"] - D["pct_b"]
    D["rival"] = proy_otros.fillna(-1).idxmax(axis=1)
    D["rival_t"], D["rival_b"] = _pick(st, D["rival"]), _pick(sb, D["rival"])
    D["d_rival"] = D["rival_t"] - D["rival_b"]
    D["margen_t"] = D["pct_t"] - D["rival_t"]
    D["margen_p"] = (D["pct_t"] + a * D["d"]) - (D["rival_t"] + a * D["d_rival"])
    m = D["margen_p"]
    D["clase"] = np.select([m > p["lejano"], m > p["volado"], m >= -p["volado"], m >= -p["lejano"]], CLASES[:4], CLASES[4])
    D.loc[m.isna(), "clase"] = "Sin datos"
    D["peso"] = (1 - m.abs() / p["ancho"]).clip(lower=0).fillna(0)
    D["ln_t"] = sec.groupby(gk)["ln_t"].sum()
    D["secciones"] = sec.groupby(gk).size()
    D = D.reset_index()

    S = sec.copy()
    dkey = pd.MultiIndex.from_arrays([S["entidad_id"], S["distrito"]])
    dist = D.set_index(["entidad_id", "distrito"])
    S["rival"] = dist["rival"].reindex(dkey).to_numpy()
    S["peso"] = dist["peso"].reindex(dkey).to_numpy()
    tb_s, tt_s = S["tot_b"].where(S["tot_b"] > 0), S["tot_t"].where(S["tot_t"] > 0)
    pb_all, pt_all = vb.div(tb_s, axis=0) * 100, vt.div(tt_s, axis=0) * 100
    S["pct_b"], S["pct_t"] = pb_all[key], pt_all[key]
    S["d"] = S["pct_t"] - S["pct_b"]
    S["rival_b"], S["rival_t"] = _pick(pb_all, S["rival"]), _pick(pt_all, S["rival"])
    S["d_rival"] = S["rival_t"] - S["rival_b"]
    S["margen_t"] = S["pct_t"] - S["rival_t"]
    S["margen_p"] = (S["pct_t"] + a * S["d"]) - (S["rival_t"] + a * S["d_rival"])
    S["brecha"] = S.groupby("entidad_id")["part_t"].transform("median") - S["part_t"]
    adelante = S["margen_t"] > 0
    S["votos_movibles"] = (S["tot_t"] * (S["d"].abs() + S["d_rival"].abs()) / 2 / 100).fillna(0)
    S["votos_gotv"] = np.where(adelante & (S["brecha"] > 0),
                               S["ln_t"] * S["brecha"] / 100 * S["margen_t"] / 100, 0.0)
    S["votos_gotv"] = S["votos_gotv"].fillna(0)
    mp, d, T, C = S["margen_p"], S["d"], p["tendencia"], p["competida"]
    S["segmento"] = np.select(
        [mp >= C, mp > -C, mp <= -C],
        [np.where(d <= -T, "Bastión en erosión", "Bastión"),
         np.where(d >= T, "Competida al alza", np.where(d <= -T, "Competida a la baja", "Competida")),
         np.where(adelante, "Bastión en erosión", np.where(d >= T, "Avance en terreno rival", "Terreno rival"))], "Sin datos")
    S.loc[mp.isna() | d.isna(), "segmento"] = "Sin datos"
    comp = S["segmento"].str.startswith("Competida") | (S["segmento"] == "Avance en terreno rival")
    defend = adelante & (d <= -T)
    movil = adelante & (S["brecha"] >= p["brecha"])
    pal = []
    for df_, pe, mo, seg in zip(defend, comp, movil, S["segmento"]):
        xs = [n for n, f in (("Defender", df_), ("Persuadir", pe), ("Movilizar", mo)) if f]
        if not xs:
            xs = ["Mantener"] if seg.startswith("Bastión") else ["Sin inversión"]
        pal.append(", ".join(xs))
    S["palancas"] = pal
    # Solo cuenta el voto que la palanca indicada puede mover: persuasión o defensa sobre votos movibles,
    # movilización sobre votos de participación. "Mantener" y "Sin inversión" no reciben presupuesto.
    S["prioridad"] = (S["peso"] * (S["votos_movibles"] * (defend | comp) + S["votos_gotv"] * movil)).fillna(0.0)
    S.loc[S["segmento"] == "Sin datos", "prioridad"] = 0.0
    S = S.reset_index()
    return {"actor": actor, "tipo": tipo, "key": key, "label": labels[key], "labels": labels, "base": base,
            "target": target, "params": p, "D": D, "S": S}


def _scope(calc: dict, entidad: int | None, distrito: int | None):
    D, S = calc["D"], calc["S"]
    if entidad:
        D, S = D[D["entidad_id"] == entidad], S[S["entidad_id"] == entidad]
    if distrito:
        D, S = D[D["distrito"] == distrito], S[S["distrito"] == distrito]
    return D.copy(), S.copy()


def resumir(con: sqlite3.Connection, calc: dict, entidad: int | None = None, distrito: int | None = None,
            top_d: int = 15, top_s: int = 25) -> dict:
    """Consejos y tablas para un ámbito (nacional, entidad o distrito)."""
    p, lab, b, t = calc["params"], calc["label"], calc["base"], calc["target"]
    D, S = _scope(calc, entidad, distrito)
    ents = dict(con.execute("SELECT entidad_id, nombre FROM entidades"))
    ambito = "todo el país" if not entidad else ents.get(entidad, str(entidad)) + (f", distrito {distrito}" if distrito else "")
    if S.empty:
        return {"actor": calc["actor"], "label": lab, "ambito": ambito, "consejos": [{"tipo": "aviso", "texto": "No hay secciones en este ámbito."}],
                "distritos": [], "secciones": [], "segmentos": [], "resumen": {}, "params": p, "base": b, "target": t}
    sum_p = S["prioridad"].sum()
    S["pct_sugerido"] = S["prioridad"] / sum_p * 100 if sum_p > 0 else 0.0
    dprio = S.groupby(["entidad_id", "distrito"])[["prioridad", "votos_movibles", "votos_gotv"]].sum()
    D = D.merge(dprio, left_on=["entidad_id", "distrito"], right_index=True, how="left").fillna({"prioridad": 0, "votos_movibles": 0, "votos_gotv": 0})
    D["pct_sugerido"] = D["prioridad"] / sum_p * 100 if sum_p > 0 else 0.0
    D["entidad"] = D["entidad_id"].map(ents)
    D["rival_label"] = D["rival"].map(calc["labels"])
    S["entidad"] = S["entidad_id"].map(ents)
    S["rival_label"] = S["rival"].map(calc["labels"])
    nm = lambda r: f"{r['entidad']} {int(r['distrito'])} ({fmt_pp(r['margen_p'])})"  # noqa: E731

    w_t, w_b = S["tot_t"].where(S["pct_t"].notna(), 0), S["tot_b"].where(S["pct_b"].notna(), 0)
    pct_t = float((S["pct_t"].fillna(0) * w_t).sum() / w_t.sum()) if w_t.sum() else float("nan")
    pct_b = float((S["pct_b"].fillna(0) * w_b).sum() / w_b.sum()) if w_b.sum() else float("nan")
    cuenta = D["clase"].value_counts()
    gana = int((D["margen_p"] > 0).sum())
    resumen = {"pct_b": pct_b, "pct_t": pct_t, "d": pct_t - pct_b, "distritos": int(len(D)), "adelante_proyectado": gana,
               "clases": {c: int(cuenta.get(c, 0)) for c in CLASES}, "secciones": int(len(S)), "lista_nominal": float(S["ln_t"].sum())}

    seg = (S.groupby("segmento").agg(secciones=("clave", "size"), lista_nominal=("ln_t", "sum"),
                                     votos_movibles=("votos_movibles", "sum"), votos_gotv=("votos_gotv", "sum"),
                                     prioridad=("prioridad", "sum")).reindex(SEGMENTOS + ["Sin datos"]).dropna(how="all").reset_index())
    seg["pct_ln"] = seg["lista_nominal"] / S["ln_t"].sum() * 100
    seg["pct_sugerido"] = seg["prioridad"] / sum_p * 100 if sum_p > 0 else 0.0

    c = []
    nvol = int(cuenta.get("Volado", 0))
    c.append({"tipo": "tendencia", "texto":
              f"{lab} pasó de {pct_b:.1f}% a {pct_t:.1f}% ({fmt_pp(pct_t - pct_b)}) entre {b} y {t} en {ambito}. "
              f"Si se mantiene {p['alfa']:.0%} de esa tendencia, en {t + 3} iría adelante en {gana} de "
              f"{pl(len(D), 'distrito', 'distritos')} ({pl(nvol, 'volado', 'volados')})."})
    if calc["tipo"] == "partido":
        c.append({"tipo": "aviso", "texto":
                  "Análisis por partido: el rival de cada distrito es el otro partido con más votos, aunque sea aliado. "
                  "Si compites en coalición, usa el bloque para la disputa por el distrito."})
    Dp = D.sort_values("prioridad", ascending=False)
    vol = Dp[Dp["clase"] == "Volado"]
    if len(vol):
        c.append({"tipo": "prioridad", "texto":
                  f"Prioridad máxima: {pl(len(vol), 'distrito volado', 'distritos volados')} "
                  f"(margen proyectado dentro de ±{p['volado']:g} pp): {', '.join(nm(r) for _, r in vol.head(5).iterrows())}. "
                  f"{'Concentra' if len(vol) == 1 else 'Concentran'} {vol['pct_sugerido'].sum():.0f}% de la asignación sugerida."})
    alc = Dp[Dp["clase"] == "Alcanzable"]
    if len(alc):
        c.append({"tipo": "persuasion", "texto":
                  f"Alcanzables: {pl(len(alc), 'distrito', 'distritos')} atrás entre {p['volado']:g} y {p['lejano']:g} pp: "
                  f"{', '.join(nm(r) for _, r in alc.head(5).iterrows())}. Ahí se ganan con persuasión: "
                  f"{fmt_n(alc['votos_movibles'].sum())} votos movibles en sus secciones."})
    riesgo = Dp[(Dp["margen_t"] > 0) & (Dp["d"] <= -p["tendencia"])]
    if len(riesgo):
        c.append({"tipo": "defensa", "texto":
                  f"Defensa: {pl(len(riesgo), 'distrito que hoy ganas cae', 'distritos que hoy ganas caen')} {p['tendencia']:g} pp o más: "
                  f"{', '.join(f'{r.entidad} {int(r.distrito)} ({fmt_pp(r.d)})' for r in riesgo.head(5).itertuples())}."})
    mov = S[S["palancas"].str.contains("Movilizar")]
    if len(mov):
        c.append({"tipo": "movilizacion", "texto":
                  f"Movilización: en {pl(len(mov), 'sección', 'secciones')} vas adelante pero la participación está {p['brecha']:g} pp o más "
                  f"bajo la mediana estatal. Llevarlas a la mediana sumaría unos {fmt_n(mov['votos_gotv'].sum())} votos netos."})
    per = S[S["palancas"].str.contains("Persuadir")].sort_values(["prioridad", "votos_movibles"], ascending=False)
    if len(per):
        c.append({"tipo": "persuasion", "texto":
                  f"Persuasión: {pl(len(per), 'sección competida o en avance concentra', 'secciones competidas o en avance concentran')} {fmt_n(per['votos_movibles'].sum())} "
                  f"votos movibles. Las de mayor prioridad: {', '.join(per['clave'].head(6))}."})
    riv = S[S["segmento"] == "Terreno rival"]
    if len(riv):
        c.append({"tipo": "evitar", "texto":
                  f"Sin inversión: {pl(len(riv), 'sección', 'secciones')} en terreno rival sin tendencia a favor "
                  f"({riv['ln_t'].sum() / S['ln_t'].sum() * 100:.0f}% de la lista nominal del ámbito)."})
    if sum_p <= 0:
        c.append({"tipo": "aviso", "texto": f"Ningún distrito de {ambito} queda a menos de {p['ancho']:g} pp de margen proyectado: "
                  "con estos parámetros no se sugiere presupuesto aquí."})
    elif not len(vol) and not len(alc):
        c.append({"tipo": "aviso", "texto": f"No hay distritos volados ni alcanzables en {ambito} con estos parámetros."})

    dcols = ["entidad_id", "entidad", "distrito", "pct_b", "pct_t", "d", "rival_label", "rival_t", "margen_t", "margen_p",
             "clase", "secciones", "ln_t", "votos_movibles", "votos_gotv", "prioridad", "pct_sugerido"]
    scols = ["clave", "entidad", "distrito", "segmento", "palancas", "pct_b", "pct_t", "d", "rival_label", "rival_t",
             "margen_p", "part_t", "brecha", "ln_t", "votos_movibles", "votos_gotv", "prioridad", "pct_sugerido"]
    return {"actor": calc["actor"], "label": lab, "ambito": ambito, "base": b, "target": t, "proyeccion": t + 3, "params": p,
            "resumen": resumen, "consejos": c, "segmentos": registros(seg),
            "distritos": registros(Dp[dcols].head(top_d)),
            "secciones": registros(S.sort_values(["prioridad", "votos_movibles"], ascending=False)[scols].head(top_s))}


def asesoria(con: sqlite3.Connection, actor: str, base: int | None = None, target: int | None = None,
             params: dict | None = None, entidad: int | None = None, distrito: int | None = None, **kw) -> dict:
    if base is None or target is None:
        base, target = par_default(con)
    return resumir(con, calcular(con, actor, base, target, parametros(params)), entidad, distrito, **kw)


def guardar_asesoria(con: sqlite3.Connection, calc: dict) -> None:
    """Escribe las tablas completas en asesoria_seccion y asesoria_distrito (reemplaza actor y par de años)."""
    meta = {"actor": calc["actor"], "anio_base": calc["base"], "anio_objetivo": calc["target"],
            "parametros": json.dumps(calc["params"], sort_keys=True)}
    for name, df in (("asesoria_distrito", calc["D"]), ("asesoria_seccion", calc["S"])):
        out = df.drop(columns=[c for c in ("peso",) if c in df.columns and name == "asesoria_seccion"]).assign(**meta)
        exists = con.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone()
        with con:
            if exists:
                con.execute(f"DELETE FROM {name} WHERE actor = ? AND anio_base = ? AND anio_objetivo = ?",
                            (calc["actor"], calc["base"], calc["target"]))
        out.to_sql(name, con, if_exists="append", index=False)


def registros(df: pd.DataFrame) -> list[dict]:
    return [limpio(r) for r in df.to_dict(orient="records")]


def limpio(o):
    """Convierte NaN/inf en None y tipos numpy en nativos para JSON."""
    if isinstance(o, dict):
        return {k: limpio(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [limpio(v) for v in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating, float)):
        return float(o) if math.isfinite(o) else None
    if o is pd.NA:
        return None
    return o


# ---------------------------------------------------------------- gasto publicitario
CAMPOS_GASTO = ["actor", "anio_eleccion", "nivel", "entidad_id", "distrito", "municipio_id", "seccion", "monto",
                "canal", "inicio", "fin", "nota"]


def _int(v, campo: str, lo: int, hi: int, requerido: bool = True):
    if v in (None, ""):
        if requerido:
            raise ValueError(f"falta {campo}")
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{campo} debe ser un entero") from None
    if not f.is_integer() or not lo <= f <= hi:
        raise ValueError(f"{campo} debe ser un entero entre {lo} y {hi}")
    return int(f)


def validar_gasto(con: sqlite3.Connection, d: dict) -> dict:
    base, target = par_default(con)
    actor = str(d.get("actor", "")).strip()
    validar_actor(con, actor, base, target)
    g = {"actor": actor, "anio_eleccion": _int(d.get("anio_eleccion"), "anio_eleccion", 1991, 2100)}
    nivel = str(d.get("nivel", "")).strip().lower()
    if nivel not in NIVELES:
        raise ValueError(f"nivel debe ser uno de {', '.join(NIVELES)}")
    g["nivel"] = nivel
    g["entidad_id"] = _int(d.get("entidad_id"), "entidad_id", 1, 32)
    g["distrito"] = _int(d.get("distrito"), "distrito", 1, 99, nivel == "distrito")
    g["municipio_id"] = _int(d.get("municipio_id"), "municipio_id", 1, 999, nivel == "municipio")
    g["seccion"] = _int(d.get("seccion"), "seccion", 1, 9999, nivel == "seccion")
    for k, n in (("distrito", "distrito"), ("municipio_id", "municipio"), ("seccion", "seccion")):
        if nivel != n:
            g[k] = None
    try:
        monto = float(str(d.get("monto", "")).replace(",", "").replace("$", "").strip())
    except ValueError:
        raise ValueError("monto debe ser un número en pesos") from None
    if not math.isfinite(monto) or monto < 0:
        raise ValueError("monto debe ser un número mayor o igual a 0")
    g["monto"] = monto
    for k, n in (("canal", 60), ("nota", 500)):
        v = str(d.get(k) or "").strip()
        if len(v) > n:
            raise ValueError(f"{k} admite hasta {n} caracteres")
        g[k] = v or None
    for k in ("inicio", "fin"):
        v = str(d.get(k) or "").strip()
        if v:
            try:
                date.fromisoformat(v)
            except ValueError:
                raise ValueError(f"{k} debe tener formato AAAA-MM-DD") from None
        g[k] = v or None
    if g["inicio"] and g["fin"] and g["inicio"] > g["fin"]:
        raise ValueError("inicio no puede ser posterior a fin")
    if not _secciones_de(con, g, anio_referencia(con, g["anio_eleccion"])).size:
        raise ValueError(f"ninguna sección cargada coincide con ese {nivel} (entidad {g['entidad_id']})"
                         + (" ; los años ya cargados no traen municipio" if nivel == "municipio" else ""))
    return g


def agregar_gasto(con: sqlite3.Connection, d: dict) -> int:
    g = validar_gasto(con, d)
    g["creado_en"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    with con:
        cur = con.execute(f"INSERT INTO gasto_publicidad ({', '.join(g)}) VALUES ({', '.join('?' * len(g))})", tuple(g.values()))
    return cur.lastrowid


def importar_gasto(con: sqlite3.Connection, path: Path) -> int:
    with open(path, encoding="utf-8-sig", newline="") as f:
        filas = list(csv.DictReader(f))
    gs = []
    for i, fila in enumerate(filas, start=2):
        try:
            gs.append(validar_gasto(con, {k.strip(): v for k, v in fila.items() if k}))
        except ValueError as e:
            raise ValueError(f"{path.name}, renglón {i}: {e}") from None
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    with con:
        for g in gs:
            g["creado_en"] = now
            con.execute(f"INSERT INTO gasto_publicidad ({', '.join(g)}) VALUES ({', '.join('?' * len(g))})", tuple(g.values()))
    return len(gs)


def listar_gasto(con: sqlite3.Connection, actor: str | None = None) -> list[dict]:
    q = "SELECT * FROM gasto_publicidad" + (" WHERE actor = ?" if actor else "") + " ORDER BY anio_eleccion, actor, id"
    df = pd.read_sql_query(q, con, params=(actor,) if actor else ())
    ents = dict(con.execute("SELECT entidad_id, nombre FROM entidades"))
    df["entidad"] = df["entidad_id"].map(ents)
    df["ambito"] = [describir(r) for r in df.to_dict(orient="records")]
    df["actor_label"] = [etiqueta(con, a) for a in df["actor"]]
    return registros(df)


def borrar_gasto(con: sqlite3.Connection, gid: int) -> bool:
    with con:
        return con.execute("DELETE FROM gasto_publicidad WHERE id = ?", (gid,)).rowcount > 0


def _entero(v) -> str:
    try:
        return str(int(v))
    except (TypeError, ValueError):
        return "?"


def describir(g: dict) -> str:
    e = g.get("entidad") or f"entidad {_entero(g['entidad_id'])}"
    return {"entidad": e, "distrito": f"{e}, distrito {_entero(g.get('distrito'))}",
            "municipio": f"{e}, municipio {_entero(g.get('municipio_id'))}",
            "seccion": f"{e}, sección {_entero(g.get('seccion'))}"}[g["nivel"]]


def lectura(p_valor: float | None) -> str:
    if p_valor is None:
        return "No se pudo calcular la prueba de placebo."
    if p_valor <= 0.05:
        return f"El efecto es mayor que {100 - p_valor * 100:.0f}% de los placebos: difícilmente es ruido."
    if p_valor <= 0.15:
        return "El efecto es sugerente pero no concluyente frente a los placebos."
    return "El efecto no se distingue del ruido: secciones al azar sin gasto muestran cambios de ese tamaño."


def anio_referencia(con: sqlite3.Connection, anio: int) -> int:
    """Año cuya geografía (secciones, distritos) se usa para ubicar el gasto: la elección misma si está cargada,
    si no el último año cargado."""
    ys = anios(con)
    return anio if anio in ys else ys[-1]


def _secciones_de(con: sqlite3.Connection, g: dict, anio: int) -> pd.DataFrame:
    cond, prm = ["anio = ?", "entidad_id = ?"], [anio, g["entidad_id"]]
    for k, n in (("distrito", "distrito"), ("municipio_id", "municipio"), ("seccion", "seccion")):
        if g["nivel"] == n:
            cond.append(f"{k} = ?")
            prm.append(g[k])
    return pd.read_sql_query(f"SELECT clave, lista_nominal FROM secciones WHERE {' AND '.join(cond)}", con, params=prm)


def expandir(con: sqlite3.Connection, gastos: list[dict], anio: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Reparte cada registro entre sus secciones en proporción a la lista nominal.
    Devuelve (monto por sección, detalle registro x sección)."""
    partes = []
    for g in gastos:
        s = _secciones_de(con, g, anio)
        if s.empty:
            continue
        w = s["lista_nominal"].astype(float)
        w = w / w.sum() if w.sum() > 0 else pd.Series(1 / len(s), index=s.index)
        partes.append(pd.DataFrame({"id": g["id"], "clave": s["clave"], "monto": g["monto"] * w}))
    det = pd.concat(partes, ignore_index=True) if partes else pd.DataFrame(columns=["id", "clave", "monto"])
    return det.groupby("clave")["monto"].sum(), det


# ---------------------------------------------------------------- impacto
def _efectos(ent: np.ndarray, x: np.ndarray, y: np.ndarray, w: np.ndarray, tratada: np.ndarray, banda: float) -> np.ndarray:
    """Para cada sección tratada: y - promedio ponderado de y en no tratadas de su entidad con x a ±banda."""
    eff = np.full(len(y), np.nan)
    for e in np.unique(ent[tratada]):
        idx = np.flatnonzero(ent == e)
        o = idx[np.argsort(x[idx], kind="stable")]
        xs, ctrl = x[o], ~tratada[o]
        P = np.concatenate([[0.0], np.cumsum(w[o] * y[o] * ctrl)])
        Q = np.concatenate([[0.0], np.cumsum(w[o] * ctrl)])
        ti = idx[tratada[idx]]
        lo = np.searchsorted(xs, x[ti] - banda, "left")
        hi = np.searchsorted(xs, x[ti] + banda, "right")
        q = Q[hi] - Q[lo]
        ok = q > 0
        eff[ti[ok]] = y[ti[ok]] - (P[hi] - P[lo])[ok] / q[ok]
    return eff


def _prom(v: np.ndarray, w: np.ndarray) -> float:
    ok = ~np.isnan(v) & (w > 0)
    return float(np.average(v[ok], weights=w[ok])) if ok.any() else float("nan")


def impacto(con: sqlite3.Connection, actor: str, anio: int, params: dict | None = None,
            permutaciones: int = PERMUTACIONES, semilla: int = 7) -> dict:
    p = parametros(params)
    gastos = [dict(r) for r in pd.read_sql_query(
        "SELECT * FROM gasto_publicidad WHERE actor = ? AND anio_eleccion = ? ORDER BY id", con, params=(actor, anio)).to_dict(orient="records")]
    ents = dict(con.execute("SELECT entidad_id, nombre FROM entidades"))
    for g in gastos:
        g["entidad"] = ents.get(g["entidad_id"])
        g["ambito"] = describir(g)
    out = {"actor": actor, "label": etiqueta(con, actor), "anio": anio, "registros": len(gastos),
           "monto_total": float(sum(g["monto"] for g in gastos)), "advertencias": []}
    if not gastos:
        return limpio(dict(out, estado="sin_gasto", mensaje=f"No hay gasto registrado de {out['label']} para {anio}."))
    ys = anios(con)

    if anio not in ys:  # elección futura: línea base y alineación con la asesoría actual
        base, target = par_default(con)
        calc = calcular(con, actor, base, target, p)
        por_sec, det = expandir(con, gastos, target)
        S = calc["S"].set_index("clave")
        m = por_sec.reindex(S.index).fillna(0)
        cubiertas = S[m > 0]
        seg_gasto = m.groupby(S["segmento"]).sum()
        seg_prior = S.groupby("segmento")["prioridad"].sum()
        tot_g, tot_p = seg_gasto.sum(), seg_prior.sum()
        alineacion = [{"segmento": s, "pct_gasto": float(seg_gasto.get(s, 0) / tot_g * 100) if tot_g else 0.0,
                       "pct_sugerido": float(seg_prior.get(s, 0) / tot_p * 100) if tot_p else 0.0} for s in SEGMENTOS]
        en_rival = next(a["pct_gasto"] for a in alineacion if a["segmento"] == "Terreno rival")
        en_bastion = sum(a["pct_gasto"] for a in alineacion if a["segmento"] == "Bastión")
        en_comp = sum(a["pct_gasto"] for a in alineacion if a["segmento"].startswith("Competida") or a["segmento"] == "Avance en terreno rival")
        sug_comp = sum(a["pct_sugerido"] for a in alineacion if a["segmento"].startswith("Competida") or a["segmento"] == "Avance en terreno rival")
        consejos = [f"{en_comp:.0f}% del gasto registrado cae en secciones competidas o en avance; la asignación sugerida pone {sug_comp:.0f}% ahí."]
        if en_rival >= 10:
            consejos.append(f"{en_rival:.0f}% del gasto va a terreno rival sin tendencia a favor; es el gasto con menor retorno esperado.")
        if en_bastion >= 25:
            consejos.append(f"{en_bastion:.0f}% del gasto va a bastiones; ahí rinde más movilizar que persuadir.")
        w = cubiertas["tot_t"]
        linea = {"secciones": int(len(cubiertas)), "lista_nominal": float(cubiertas["ln_t"].sum()),
                 "pct_t": _prom(cubiertas["pct_t"].to_numpy(), w.to_numpy()),
                 "margen_p": _prom(cubiertas["margen_p"].to_numpy(), w.to_numpy()),
                 "part_t": _prom(cubiertas["part_t"].to_numpy(), cubiertas["ln_t"].to_numpy())}
        return limpio(dict(out, estado="pendiente", base=base, objetivo=target, linea_base=linea, alineacion=alineacion,
                           consejos=consejos, mensaje=f"Los resultados de {anio} aún no están cargados. El impacto se medirá "
                           f"contra secciones similares sin gasto cuando corras build_delta.py con {anio}."))

    prev = [y for y in ys if y < anio and actor in {a["key"] for a in actores(con, y, anio)}]
    if not prev:
        return limpio(dict(out, estado="sin_base", mensaje=f"No hay una elección anterior a {anio} cargada con {out['label']} comparable."))
    base = prev[-1]
    tipo, key = actor.split(":", 1)
    sec, vb, vt = datos(con, base, anio, tipo)
    pct_b = vb[key] / sec["tot_b"].where(sec["tot_b"] > 0) * 100
    pct_t = vt[key] / sec["tot_t"].where(sec["tot_t"] > 0) * 100
    ok = pct_b.notna() & pct_t.notna() & sec["part_b"].notna() & sec["part_t"].notna()
    sec, pct_b, pct_t = sec[ok], pct_b[ok], pct_t[ok]
    por_sec, det = expandir(con, gastos, anio)
    monto = por_sec.reindex(sec.index).fillna(0.0).to_numpy()
    tratada = monto > 0
    fuera = set(por_sec.index) - set(sec.index)
    if not tratada.any():
        return limpio(dict(out, estado="sin_secciones", base=base, mensaje="Ninguna sección con gasto tiene datos en ambos años."))

    ent = sec["entidad_id"].to_numpy()
    w = sec["tot_t"].to_numpy(float)
    ln = sec["ln_t"].to_numpy(float)
    xb, dy = pct_b.to_numpy(), (pct_t - pct_b).to_numpy()
    pb, dp = sec["part_b"].to_numpy(), (sec["part_t"] - sec["part_b"]).to_numpy()
    banda = p["banda"]
    eff = _efectos(ent, xb, dy, w, tratada, banda)
    eff_p = _efectos(ent, pb, dp, ln, tratada, banda)
    sel = tratada & ~np.isnan(eff)
    att = _prom(eff[sel], w[sel])
    att_p = _prom(eff_p[tratada], ln[tratada])

    # Placebo: secciones sin gasto elegidas al azar, mismo número por entidad que las secciones medidas.
    rng = np.random.default_rng(semilla)
    U = np.flatnonzero(~tratada)
    entU, xbU, dyU, wU = ent[U], xb[U], dy[U], w[U]

    def placebo(mask: np.ndarray, valor: float) -> tuple[float | None, int]:
        if not np.isfinite(valor) or not mask.any():
            return None, 0
        n_por_ent = {e: int(mask[ent == e].sum()) for e in np.unique(ent[mask])}
        sims = []
        for _ in range(permutaciones):
            pl = np.zeros(len(U), dtype=bool)
            for e, n in n_por_ent.items():
                cand = np.flatnonzero(entU == e)
                if len(cand) > n:
                    pl[rng.choice(cand, size=n, replace=False)] = True
            if pl.any():
                ef = _efectos(entU, xbU, dyU, wU, pl, banda)
                s2 = pl & ~np.isnan(ef)
                if s2.any():
                    sims.append(_prom(ef[s2], wU[s2]))
        sims = np.array(sims)
        if not len(sims):
            return None, 0
        return float((1 + (np.abs(sims) >= abs(valor)).sum()) / (1 + len(sims))), int(len(sims))

    p_valor, n_placebos = placebo(sel, att)
    votos = float(np.nansum(w[sel] * eff[sel] / 100))
    monto_sel = float(monto[sel].sum())
    pos = pd.Series(np.arange(len(sec)), index=sec.index)
    por_registro = []
    for g in gastos:
        m_ = np.zeros(len(sec), dtype=bool)
        ii = pos.reindex(det.loc[det["id"] == g["id"], "clave"]).dropna().astype(int).to_numpy()
        m_[ii] = True
        m_ &= sel
        e_ = _prom(eff[m_], w[m_])
        v_ = float(np.nansum(w[m_] * eff[m_] / 100))
        p_ = placebo(m_, e_)[0] if len(gastos) > 1 else p_valor
        por_registro.append({"id": g["id"], "ambito": g["ambito"], "canal": g.get("canal"), "monto": g["monto"],
                             "secciones": int(m_.sum()), "efecto_pp": e_, "votos_netos": v_, "p_valor": p_,
                             "concluyente": p_ is not None and p_ <= 0.05,
                             "costo_por_voto": g["monto"] / v_ if v_ > 0 else None})

    dosis, nota_dosis = [], None
    inten = monto / np.maximum(ln, 1)
    if sel.sum() >= 9 and len(np.unique(np.round(inten[sel], 4))) >= 3:
        terc = pd.qcut(inten[sel], 3, labels=False, duplicates="drop")
        if len(np.unique(terc)) == 3:
            idx_sel = np.flatnonzero(sel)
            for k, nombre in enumerate(["baja", "media", "alta"]):
                m_ = np.zeros(len(sec), dtype=bool)
                m_[idx_sel[terc == k]] = True
                dosis.append({"intensidad": nombre, "pesos_por_elector_min": float(inten[m_].min()),
                              "pesos_por_elector_max": float(inten[m_].max()), "secciones": int(m_.sum()),
                              "efecto_pp": _prom(eff[m_], w[m_])})
    if not dosis:
        nota_dosis = ("Todas las secciones recibieron casi la misma intensidad de gasto por elector; registra montos distintos "
                      "por zona para ver si más gasto rinde más.")
    if fuera:
        out["advertencias"].insert(0, f"{len(fuera)} " + (f"sección con gasto no existe en {base} o no tiene votos; queda fuera del cálculo."
                                      if len(fuera) == 1 else f"secciones con gasto no existen en {base} o no tienen votos; quedan fuera del cálculo."))
    sin_pareja = int((tratada & np.isnan(eff)).sum())
    if sin_pareja:
        out["advertencias"].append(f"{sin_pareja} " + ("sección con gasto no tiene" if sin_pareja == 1 else "secciones con gasto no tienen")
                                   + f" secciones de control similares en su entidad (±{banda:g} pp); "
                                   + ("no entra al cálculo." if sin_pareja == 1 else "no entran al cálculo."))
    if sel.sum() < 20:
        out["advertencias"].append("Menos de 20 secciones con gasto emparejadas: el resultado es poco estable.")
    out["advertencias"].append("Es una comparación observacional: si el gasto se dirigió a donde ya se esperaba crecer, "
                               "el efecto sale inflado. Los controles de la misma entidad y nivel base similar reducen ese sesgo, "
                               "no lo eliminan. Tampoco captan el efecto que se derrama a secciones vecinas.")
    return limpio(dict(out, estado="medido", base=base, banda=banda, secciones_con_gasto=int(tratada.sum()),
                       secciones_emparejadas=int(sel.sum()), monto_emparejado=monto_sel, efecto_pp=att,
                       efecto_participacion_pp=att_p, votos_netos=votos,
                       costo_por_voto=monto_sel / votos if votos > 0 else None, p_valor=p_valor,
                       placebos=n_placebos, lectura=lectura(p_valor), por_registro=por_registro, dosis=dosis,
                       nota_dosis=nota_dosis))


def ciclos_con_gasto(con: sqlite3.Connection) -> list[tuple[str, int]]:
    return [tuple(r) for r in con.execute("SELECT DISTINCT actor, anio_eleccion FROM gasto_publicidad ORDER BY anio_eleccion DESC, actor")]


# ---------------------------------------------------------------- CLI
def _print_asesoria(r: dict) -> None:
    print(f"\n{r['label']} · {r['ambito']} · {r['base']} -> {r['target']} (proyección {r.get('proyeccion', '')})")
    for c in r["consejos"]:
        print(f"  - {c['texto']}")
    if r["distritos"]:
        print(f"\n  {'distrito':<28}{'actual':>9}{'cambio':>10}{'rival':>22}{'margen proy.':>14}  {'clase':<11}{'% sugerido':>11}")
        for d in r["distritos"]:
            print(f"  {d['entidad'] + ' ' + str(d['distrito']):<28}{d['pct_t'] or 0:8.1f}%{fmt_pp(d['d']):>10}{d['rival_label']:>22}"
                  f"{fmt_pp(d['margen_p']):>14}  {d['clase']:<11}{d['pct_sugerido'] or 0:10.1f}%")
    if r["secciones"]:
        print(f"\n  {'sección':<9}{'segmento':<26}{'palancas':<30}{'actual':>8}{'cambio':>10}{'movibles':>10}{'gotv':>8}{'% sug.':>8}")
        for s in r["secciones"][:15]:
            print(f"  {s['clave']:<9}{s['segmento']:<26}{s['palancas']:<30}{s['pct_t'] or 0:7.1f}%{fmt_pp(s['d']):>10}"
                  f"{fmt_n(s['votos_movibles']):>10}{fmt_n(s['votos_gotv']):>8}{s['pct_sugerido'] or 0:7.1f}%")


def _print_impacto(r: dict) -> None:
    print(f"\n{r['label']} · gasto para {r['anio']}: {pl(r['registros'], 'registro', 'registros')}, ${fmt_n(r['monto_total'])}")
    print(f"  {r.get('mensaje', '')}".rstrip())
    if r["estado"] == "medido":
        print(f"  Efecto en % de votos: {fmt_pp(r['efecto_pp'])} contra secciones similares sin gasto ({r['base']} -> {r['anio']})")
        print(f"  Efecto en participación: {fmt_pp(r['efecto_participacion_pp'])}")
        print(f"  Votos netos atribuibles: {fmt_n(r['votos_netos'])}"
              + (f" · costo por voto ${r['costo_por_voto']:,.0f}" if r.get("costo_por_voto") else ""))
        print(f"  p-valor de placebo: {r['p_valor']:.3f} ({r['placebos']} placebos). {r['lectura']}")
        print(f"  Secciones con gasto: {r['secciones_con_gasto']} · emparejadas: {r['secciones_emparejadas']}")
        for g in r["por_registro"]:
            print(f"    #{g['id']} {g['ambito']} [{g.get('canal') or '-'}] ${fmt_n(g['monto'])}: {fmt_pp(g['efecto_pp'])}, "
                  f"{fmt_n(g['votos_netos'])} votos" + (f", ${g['costo_por_voto']:,.0f}/voto" if g.get("costo_por_voto") else "")
                  + (f", p={g['p_valor']:.2f}" if g.get("p_valor") is not None else "")
                  + ("" if g.get("concluyente") else " (no concluyente)"))
        if r.get("nota_dosis"):
            print(f"    {r['nota_dosis']}")
        for d in r["dosis"]:
            print(f"    intensidad {d['intensidad']}: {d['pesos_por_elector_min']:.2f}-{d['pesos_por_elector_max']:.2f} $/elector, "
                  f"{d['secciones']} secciones, {fmt_pp(d['efecto_pp'])}")
    if r["estado"] == "pendiente":
        lb = r["linea_base"]
        print(f"  Línea base ({r['objetivo']}): {lb['secciones']} secciones, {fmt_n(lb['lista_nominal'])} electores, "
              f"{lb['pct_t']:.1f}% actual, margen proyectado {fmt_pp(lb['margen_p'])}")
        for c in r["consejos"]:
            print(f"  - {c}")
        for a in r["alineacion"]:
            print(f"    {a['segmento']:<26} gasto {a['pct_gasto']:5.1f}%   sugerido {a['pct_sugerido']:5.1f}%")
    for a in r.get("advertencias", []):
        print(f"  ! {a}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(bd.DEFAULT_DB))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("actores", help="bloques y partidos disponibles")
    c = sub.add_parser("consejo", help="asesoría mecánica para un actor")
    c.add_argument("--actor", required=True)
    c.add_argument("--entidad", type=int)
    c.add_argument("--distrito", type=int)
    c.add_argument("--base", type=int)
    c.add_argument("--target", type=int)
    for k, v in PARAMS.items():
        c.add_argument(f"--{k}", type=float, default=v)
    c.add_argument("--guardar", action="store_true", help="escribe asesoria_seccion y asesoria_distrito en la base")
    c.add_argument("--json", action="store_true")
    g = sub.add_parser("gasto", help="registra, importa, lista o borra gasto publicitario")
    gs = g.add_subparsers(dest="accion", required=True)
    ga = gs.add_parser("agregar")
    ga.add_argument("--actor", required=True)
    ga.add_argument("--anio", type=int, required=True, help="elección a la que apunta el gasto")
    ga.add_argument("--nivel", choices=NIVELES, required=True)
    ga.add_argument("--entidad", type=int, required=True)
    ga.add_argument("--distrito", type=int)
    ga.add_argument("--municipio", type=int)
    ga.add_argument("--seccion", type=int)
    ga.add_argument("--monto", required=True)
    ga.add_argument("--canal")
    ga.add_argument("--inicio")
    ga.add_argument("--fin")
    ga.add_argument("--nota")
    gi = gs.add_parser("importar", help=f"CSV con columnas {', '.join(CAMPOS_GASTO)}")
    gi.add_argument("archivo")
    gl = gs.add_parser("listar")
    gl.add_argument("--actor")
    gb = gs.add_parser("borrar")
    gb.add_argument("id", type=int)
    i = sub.add_parser("impacto", help="mide el impacto del gasto registrado")
    i.add_argument("--actor", required=True)
    i.add_argument("--anio", type=int, required=True)
    i.add_argument("--banda", type=float, default=PARAMS["banda"])
    i.add_argument("--json", action="store_true")
    a = ap.parse_args()

    if not Path(a.db).exists():
        log(f"no existe {a.db}; corre build_delta.py primero")
        return 1
    con = bd.connect(Path(a.db))
    try:
        if a.cmd == "actores":
            base, target = par_default(con)
            for x in actores(con, base, target):
                print(f"{x['key']:<26} {x['label']}")
        elif a.cmd == "consejo":
            base, target = (a.base, a.target) if a.base and a.target else par_default(con)
            calc = calcular(con, a.actor, base, target, parametros({k: getattr(a, k) for k in PARAMS}))
            r = resumir(con, calc, a.entidad, a.distrito)
            print(json.dumps(r, ensure_ascii=False, indent=1)) if a.json else _print_asesoria(r)
            if a.guardar:
                guardar_asesoria(con, calc)
                log(f"guardé asesoria_seccion y asesoria_distrito para {a.actor} {base}->{target}")
        elif a.cmd == "gasto":
            if a.accion == "agregar":
                gid = agregar_gasto(con, {"actor": a.actor, "anio_eleccion": a.anio, "nivel": a.nivel, "entidad_id": a.entidad,
                                          "distrito": a.distrito, "municipio_id": a.municipio, "seccion": a.seccion,
                                          "monto": a.monto, "canal": a.canal, "inicio": a.inicio, "fin": a.fin, "nota": a.nota})
                print(f"registro #{gid} guardado")
            elif a.accion == "importar":
                print(f"importé {importar_gasto(con, Path(a.archivo))} registros")
            elif a.accion == "listar":
                for r in listar_gasto(con, a.actor):
                    print(f"#{r['id']:<4} {r['anio_eleccion']} {r['actor_label']:<20} {r['ambito']:<40} ${fmt_n(r['monto']):>12} "
                          f"{r.get('canal') or '':<14} {r.get('inicio') or ''} {r.get('fin') or ''}")
            elif a.accion == "borrar":
                print("borrado" if borrar_gasto(con, a.id) else f"no existe el registro #{a.id}")
        elif a.cmd == "impacto":
            r = impacto(con, a.actor, a.anio, {"banda": a.banda})
            print(json.dumps(r, ensure_ascii=False, indent=1)) if a.json else _print_impacto(r)
    except ValueError as e:
        log(f"error: {e}")
        return 2
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
