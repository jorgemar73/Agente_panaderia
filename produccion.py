"""
Módulo de producción semanal para panadero.py.
Calcula, hacia atrás desde la hora de entrega de cada pedido, cuándo refrescar el prefermento,
mezclar, fermentar, formar, enfriar en frío y hornear. También agrupa tareas por día
y genera la lista de compras de la semana.
"""
import os
import json
import math
import sqlite3
import datetime as dt

BASE = os.path.expanduser("~/agente_panaderia")
DB = os.path.join(BASE, "panaderia.db")
os.makedirs(BASE, exist_ok=True)

DIAS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
PREFERMENTOS = ("masa madre", "levain", "poolish", "biga", "prefermento", "esponja")
MERMA = 1.03  # 3 % extra de masa para recortes y pérdidas

SISTEMA_EXTRA = """
PLANIFICACIÓN SEMANAL:
- Para planear producción usa configurar_producto (una vez por receta), registrar_pedido, plan_semanal
  y lista_compras_semana. Los horarios los calcula el código; no los inventes.
- Si falta configurar un producto o guardar una receta, pídele al usuario esos datos antes de planear.
- Los tiempos por defecto son estimaciones. Pide al usuario ajustarlos según su clima, altitud y
  lo que muestre la bitácora de hornadas.
- Si el plan avisa de tareas de madrugada/noche o de cruces de horno, propón alternativas
  (más retardo en frío, menos prefermento, mover la hora de entrega).
"""


def db():
    con = sqlite3.connect(DB)
    con.execute("CREATE TABLE IF NOT EXISTS recetas (nombre TEXT PRIMARY KEY, ingredientes TEXT, metodo TEXT, notas TEXT, fecha TEXT)")
    con.execute("""CREATE TABLE IF NOT EXISTS productos (
        receta TEXT PRIMARY KEY, peso_pieza_g REAL, piezas_por_hornada INTEGER, minutos_horneado REAL,
        horas_prefermento REAL, horas_bulk REAL, horas_final REAL, horas_frio REAL, horas_enfriado REAL)""")
    con.execute("CREATE TABLE IF NOT EXISTS pedidos (id INTEGER PRIMARY KEY, cliente TEXT, receta TEXT, unidades INTEGER, entrega TEXT)")
    return con


def _fmt(t: dt.datetime) -> str:
    return f"{DIAS[t.weekday()]} {t:%d/%m}"


def _inicio(fecha_inicio: str) -> dt.date:
    return dt.date.fromisoformat(fecha_inicio) if fecha_inicio else dt.date.today()


def _pref_gramos(receta: str, masa_total: float):
    """Devuelve (gramos de prefermento, desglose de ingredientes escalados) o (None, None) si no hay receta."""
    f = db().execute("SELECT ingredientes FROM recetas WHERE nombre=?", (receta,)).fetchone()
    if not f:
        return None, None
    ing = {str(k): float(v) for k, v in json.loads(f[0]).items()}
    factor = masa_total / sum(ing.values())
    esc = {k: v * factor for k, v in ing.items()}
    pref = sum(v for k, v in esc.items() if any(p in k.lower() for p in PREFERMENTOS))
    return pref, esc


# ---------- herramientas ----------
def configurar_producto(receta: str, peso_pieza_g: float, piezas_por_hornada: int, minutos_horneado: float,
                        horas_prefermento: float = 8, horas_bulk: float = 4.5, horas_final: float = 1,
                        horas_frio: float = 12, horas_enfriado: float = 1.5) -> str:
    """Define tiempos y capacidad de un producto para poder planear. Los tiempos por defecto son estimaciones.

    Args:
        receta: nombre del producto (igual al de la receta guardada).
        peso_pieza_g: peso de cada pieza ya formada, en gramos.
        piezas_por_hornada: cuántas piezas caben por hornada en tu horno.
        minutos_horneado: minutos de una hornada.
        horas_prefermento: horas que necesita el prefermento (masa madre, biga, poolish) hasta estar listo.
        horas_bulk: horas de fermentación en bloque tras mezclar.
        horas_final: horas de fermentación final a temperatura ambiente tras formar.
        horas_frio: horas de retardo en nevera tras formar (0 si no se usa).
        horas_enfriado: horas de enfriado del pan antes de entregar.
    """
    con = db()
    con.execute("INSERT OR REPLACE INTO productos VALUES (?,?,?,?,?,?,?,?,?)",
                (receta, peso_pieza_g, piezas_por_hornada, minutos_horneado,
                 horas_prefermento, horas_bulk, horas_final, horas_frio, horas_enfriado))
    con.commit()
    return f"Producto '{receta}' configurado."


def registrar_pedido(cliente: str, receta: str, unidades: int, fecha_entrega: str, hora_entrega: str = "07:00") -> str:
    """Registra un pedido para incluirlo en el plan.

    Args:
        cliente: nombre del cliente o 'mostrador'.
        receta: nombre del producto configurado.
        unidades: cantidad de piezas.
        fecha_entrega: fecha en formato AAAA-MM-DD.
        hora_entrega: hora en formato HH:MM.
    """
    try:
        t = dt.datetime.fromisoformat(f"{fecha_entrega} {hora_entrega}")
    except ValueError:
        return "Fecha u hora inválida. Usa AAAA-MM-DD y HH:MM."
    con = db()
    if not con.execute("SELECT 1 FROM productos WHERE receta=?", (receta,)).fetchone():
        return f"Primero configura '{receta}' con configurar_producto."
    cur = con.execute("INSERT INTO pedidos (cliente, receta, unidades, entrega) VALUES (?,?,?,?)",
                      (cliente, receta, unidades, t.isoformat(timespec="minutes")))
    con.commit()
    return f"Pedido #{cur.lastrowid} registrado: {unidades} x {receta} para {_fmt(t)} {t:%H:%M}."


def ver_pedidos(fecha_inicio: str = "", dias: int = 7) -> str:
    """Lista los pedidos de un rango de días.

    Args:
        fecha_inicio: AAAA-MM-DD; vacío para hoy.
        dias: cantidad de días a mostrar.
    """
    ini = dt.datetime.combine(_inicio(fecha_inicio), dt.time.min)
    fin = ini + dt.timedelta(days=dias)
    filas = db().execute("SELECT id, cliente, receta, unidades, entrega FROM pedidos WHERE entrega>=? AND entrega<? ORDER BY entrega",
                         (ini.isoformat(timespec="minutes"), fin.isoformat(timespec="minutes"))).fetchall()
    out = []
    for i, c, r, u, e in filas:
        t = dt.datetime.fromisoformat(e)
        out.append(f"#{i} {_fmt(t)} {t:%H:%M} — {u} x {r} ({c})")
    return "\n".join(out) or "No hay pedidos en ese rango."


def borrar_pedido(id_pedido: int) -> str:
    """Elimina un pedido por su número.

    Args:
        id_pedido: número del pedido.
    """
    con = db()
    con.execute("DELETE FROM pedidos WHERE id=?", (id_pedido,))
    con.commit()
    return f"Pedido #{id_pedido} eliminado (si existía)."


def _tareas(pid, receta, unidades, entrega, p):
    (peso, por_h, min_h, h_pref, h_bulk, h_fin, h_frio, h_enf) = p
    h = lambda x: dt.timedelta(hours=x)
    masa = unidades * peso * MERMA
    n_h = math.ceil(unidades / por_h)
    pref, _ = _pref_gramos(receta, masa)
    tag = f"[#{pid} {receta}]"
    t = []

    hornada_ini = entrega - h(h_enf) - dt.timedelta(minutes=min_h * n_h)
    for k in range(n_h):
        ini = hornada_ini + dt.timedelta(minutes=min_h * k)
        t.append((ini, f"{tag} Hornear hornada {k + 1} de {n_h} ({min_h:.0f} min)", ("horno", ini, ini + dt.timedelta(minutes=min_h))))
    t.append((entrega - h(h_enf), f"{tag} Sacar y enfriar ({h_enf} h) antes de entregar", None))

    fin_frio = hornada_ini
    if h_frio > 0:
        t.append((fin_frio - h(h_frio), f"{tag} Pasar a nevera (retardo en frío {h_frio} h)", None))
    inicio_final = fin_frio - h(h_frio) - h(h_fin)
    t.append((inicio_final, f"{tag} Formar {unidades} piezas de {peso:.0f} g" +
              (f" y fermentación final {h_fin} h" if h_fin else ""), None))
    fin_bulk = inicio_final - h(0.5)
    t.append((fin_bulk, f"{tag} Preformar y dejar reposar 30 min", None))
    mezcla = fin_bulk - h(h_bulk)
    t.append((mezcla, f"{tag} Mezclar y comenzar fermentación en bloque ({h_bulk} h, con pliegues). Masa total ≈ {masa:,.0f} g", None))
    autolisis = mezcla - h(0.5)
    t.append((autolisis, f"{tag} Autólisis: harina y agua, 30 min", None))
    texto_pref = f"{pref:,.0f} g de prefermento" if pref else "el prefermento (receta sin guardar: no puedo calcular la cantidad)"
    t.append((autolisis - h(h_pref), f"{tag} Preparar {texto_pref}; debe estar listo en {h_pref} h", ("pref", pref)))
    return t


def plan_semanal(fecha_inicio: str = "") -> str:
    """Genera el plan de tareas de 7 días, ordenado por día y hora, calculado desde las entregas.

    Args:
        fecha_inicio: AAAA-MM-DD del primer día; vacío para hoy.
    """
    ini = dt.datetime.combine(_inicio(fecha_inicio), dt.time.min)
    fin = ini + dt.timedelta(days=7)
    con = db()
    pedidos = con.execute("SELECT id, receta, unidades, entrega FROM pedidos WHERE entrega>=? AND entrega<? ORDER BY entrega",
                          (ini.isoformat(timespec="minutes"), fin.isoformat(timespec="minutes"))).fetchall()
    if not pedidos:
        return "No hay pedidos en esa semana. Registra pedidos con registrar_pedido."
    tareas, hornos, avisos, masa_dia = [], [], [], {}
    for pid, receta, unidades, e in pedidos:
        p = con.execute("SELECT peso_pieza_g, piezas_por_hornada, minutos_horneado, horas_prefermento, horas_bulk, horas_final, horas_frio, horas_enfriado "
                        "FROM productos WHERE receta=?", (receta,)).fetchone()
        if not p:
            avisos.append(f"Pedido #{pid}: falta configurar '{receta}'.")
            continue
        entrega = dt.datetime.fromisoformat(e)
        masa_dia.setdefault((entrega.date(), receta), 0)
        masa_dia[(entrega.date(), receta)] += unidades * p[0] * MERMA
        for hora, texto, horno in _tareas(pid, receta, unidades, entrega, p):
            tareas.append((hora, texto))
            if horno and horno[0] == "horno":
                hornos.append((horno[1], horno[2], pid))
    tareas.sort()
    hornos.sort()
    vistos = set()
    for a, b in zip(hornos, hornos[1:]):
        par = (min(a[2], b[2]), max(a[2], b[2]), b[0].date())
        if b[0] < a[1] and a[2] != b[2] and par not in vistos:
            vistos.add(par)
            avisos.append(f"Cruce de horno: pedidos #{par[0]} y #{par[1]} se solapan el {_fmt(b[0])} desde las {b[0]:%H:%M}. Mueve la hora de uno de ellos.")
    for hora, texto in tareas:
        if (hora.hour >= 22 or hora.hour < 4) and "Hornear" not in texto:
            avisos.append(f"Tarea fuera de horario ({_fmt(hora)} {hora:%H:%M}): {texto}")

    lineas = [f"PLAN SEMANAL: {_fmt(ini)} al {_fmt(fin - dt.timedelta(days=1))}"]
    dia = None
    for hora, texto in tareas:
        if hora.date() != dia:
            dia = hora.date()
            nota = " (antes del inicio de la semana)" if hora < ini else ""
            lineas.append(f"\n== {_fmt(hora)}{nota} ==")
        lineas.append(f"{hora:%H:%M}  {texto}")
    lineas.append("\nMASA POR ENTREGA:")
    for (d, r), g in sorted(masa_dia.items()):
        lineas.append(f"- {DIAS[d.weekday()]} {d:%d/%m}: {r} ≈ {g:,.0f} g de masa")
    if avisos:
        lineas.append("\nAVISOS:")
        lineas += [f"- {a}" for a in avisos]
    lineas.append("\nLos tiempos son estimaciones; ajústalos con tu clima y tu bitácora.")
    return "\n".join(lineas)


def prefermentos_semana(fecha_inicio: str = ""):
    """Uso interno: devuelve [(inicio, listo, receta, gramos_o_None, id_pedido)] de la semana."""
    ini = dt.datetime.combine(_inicio(fecha_inicio), dt.time.min)
    fin = ini + dt.timedelta(days=7)
    con = db()
    pedidos = con.execute("SELECT id, receta, unidades, entrega FROM pedidos WHERE entrega>=? AND entrega<? ORDER BY entrega",
                          (ini.isoformat(timespec="minutes"), fin.isoformat(timespec="minutes"))).fetchall()
    out = []
    for pid, receta, unidades, e in pedidos:
        p = con.execute("SELECT peso_pieza_g, piezas_por_hornada, minutos_horneado, horas_prefermento, horas_bulk, horas_final, horas_frio, horas_enfriado "
                        "FROM productos WHERE receta=?", (receta,)).fetchone()
        if not p:
            continue
        for hora, _, extra in _tareas(pid, receta, unidades, dt.datetime.fromisoformat(e), p):
            if extra and extra[0] == "pref":
                out.append((hora, hora + dt.timedelta(hours=p[3]), receta, extra[1], pid))
    return sorted(out)


def lista_compras_semana(fecha_inicio: str = "") -> str:
    """Suma los ingredientes de todos los pedidos de la semana. Los prefermentos se desglosan en harina y agua.

    Args:
        fecha_inicio: AAAA-MM-DD del primer día; vacío para hoy.
    """
    ini = dt.datetime.combine(_inicio(fecha_inicio), dt.time.min)
    fin = ini + dt.timedelta(days=7)
    con = db()
    pedidos = con.execute("SELECT receta, unidades FROM pedidos WHERE entrega>=? AND entrega<?",
                          (ini.isoformat(timespec="minutes"), fin.isoformat(timespec="minutes"))).fetchall()
    if not pedidos:
        return "No hay pedidos en esa semana."
    total, faltan = {}, set()
    for receta, unidades in pedidos:
        prod = con.execute("SELECT peso_pieza_g FROM productos WHERE receta=?", (receta,)).fetchone()
        if not prod:
            faltan.add(receta)
            continue
        _, esc = _pref_gramos(receta, unidades * prod[0] * MERMA)
        if esc is None:
            faltan.add(receta)
            continue
        for nombre, g in esc.items():
            base, _, h = nombre.partition("@")
            base = base.strip().lower()
            h, _, tipo = h.partition("/")
            if any(p in base for p in PREFERMENTOS):
                hid = float(h) if h.strip() else 100.0
                harina = g / (1 + hid / 100)
                clave = tipo.strip().lower() or "harina (para prefermentos)"
                total[clave] = total.get(clave, 0) + harina
                total["agua"] = total.get("agua", 0) + g - harina
            else:
                total[base] = total.get(base, 0) + g
    lineas = ["LISTA DE COMPRAS (g, incluye 3 % de margen):"]
    lineas += [f"- {n}: {g:,.0f} g" for n, g in sorted(total.items())]
    if faltan:
        lineas.append("\nSin receta guardada o sin configurar (no incluidas): " + ", ".join(sorted(faltan)))
    return "\n".join(lineas)


HERRAMIENTAS = [configurar_producto, registrar_pedido, ver_pedidos, borrar_pedido, plan_semanal, lista_compras_semana]
