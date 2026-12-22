"""
Módulo de masa madre para panadero.py.
- Calcula refrescos (semilla : harina : agua) para cubrir lo que pide el plan semanal más una reserva.
- Lleva un registro de refrescos y aprende cuánto tarda TU masa madre en llegar a su punto.
- Recuerda cuándo toca mantenerla.
Depende de produccion.py (mismo directorio).
"""
import datetime as dt
import produccion
from produccion import _fmt

SISTEMA_EXTRA = """
MASA MADRE:
- Usa calcular_refresco, registrar_refresco, estimar_tiempo_refresco, estado_masa_madre y
  plan_masa_madre_semana. No calcules gramos ni horas de cabeza.
- Anima al usuario a registrar cada refresco con registrar_refresco (temperatura y horas hasta el pico):
  con esos datos las estimaciones mejoran. Sin datos propios, las estimaciones son solo orientativas.
- Si el usuario describe una masa madre débil, muy ácida, con líquido gris o con moho, recomienda
  ajustar proporción y frecuencia, y descartar si hay moho (manchas de color o felpa).
"""

# Horas aproximadas hasta el pico a 24 °C según proporción harina:semilla (guía general, no medición).
_TABLA_24C = [(1, 6.0), (2, 8.0), (5, 10.0), (10, 14.0)]


def db():
    con = produccion.db()
    con.execute("CREATE TABLE IF NOT EXISTS starter (id INTEGER PRIMARY KEY, nombre TEXT, hidratacion REAL, almacenamiento TEXT, harina TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS refrescos (id INTEGER PRIMARY KEY, fecha TEXT, semilla_g REAL, harina_g REAL, agua_g REAL, temp_c REAL, horas_pico REAL, notas TEXT)")
    return con


def _reparto(total: float, ph: float, pa: float):
    semilla = total / (1 + ph + pa)
    return semilla, semilla * ph, semilla * pa


def _horas_regla(ratio: float, temp: float) -> float:
    pts = _TABLA_24C
    if ratio <= pts[0][0]:
        h = pts[0][1]
    elif ratio >= pts[-1][0]:
        h = pts[-1][1]
    else:
        for (r1, h1), (r2, h2) in zip(pts, pts[1:]):
            if r1 <= ratio <= r2:
                h = h1 + (h2 - h1) * (ratio - r1) / (r2 - r1)
                break
    return h * 2 ** ((24 - temp) / 8)  # más calor, menos horas (aproximación)


# ---------- herramientas ----------
def configurar_masa_madre(nombre: str, hidratacion_pct: float = 100, almacenamiento: str = "nevera",
                          harina: str = "harina de trigo") -> str:
    """Registra tu masa madre y cómo la guardas.

    Args:
        nombre: nombre de tu masa madre (p. ej. 'Matilda').
        hidratacion_pct: hidratación de mantenimiento (100 = partes iguales de harina y agua).
        almacenamiento: 'nevera' o 'ambiente'.
        harina: harina con la que la alimentas.
    """
    if almacenamiento not in ("nevera", "ambiente"):
        return "El almacenamiento debe ser 'nevera' o 'ambiente'."
    con = db()
    con.execute("INSERT OR REPLACE INTO starter VALUES (1,?,?,?,?)", (nombre, hidratacion_pct, almacenamiento, harina))
    con.commit()
    return f"Masa madre '{nombre}' configurada ({hidratacion_pct:.0f} % hidratación, en {almacenamiento})."


def calcular_refresco(masa_necesaria_g: float, reserva_g: float = 50,
                      proporcion_harina: float = 5, proporcion_agua: float = 5) -> str:
    """Calcula semilla, harina y agua para un refresco que cubra la masa necesaria más una reserva.

    Args:
        masa_necesaria_g: gramos de masa madre que piden las recetas.
        reserva_g: gramos que guardas para el siguiente refresco (por defecto 50).
        proporcion_harina: partes de harina por 1 de semilla (5 equivale a 1:5:5 con agua igual).
        proporcion_agua: partes de agua por 1 de semilla.
    """
    total = masa_necesaria_g + reserva_g
    s, h, a = _reparto(total, proporcion_harina, proporcion_agua)
    hid = proporcion_agua / proporcion_harina * 100
    return (f"Refresco 1:{proporcion_harina:g}:{proporcion_agua:g} (hidratación {hid:.0f} %)\n"
            f"- Semilla (de tu masa madre guardada): {s:.0f} g\n"
            f"- Harina: {h:.0f} g\n- Agua: {a:.0f} g\n"
            f"Total: {total:.0f} g → usas {masa_necesaria_g:.0f} g y guardas {reserva_g:.0f} g de reserva.")


def registrar_refresco(semilla_g: float, harina_g: float, agua_g: float, temp_c: float,
                       horas_hasta_pico: float, notas: str = "") -> str:
    """Registra un refresco y cuánto tardó en llegar al pico, para afinar las estimaciones.

    Args:
        semilla_g: gramos de masa madre usados como semilla.
        harina_g: gramos de harina añadidos.
        agua_g: gramos de agua añadidos.
        temp_c: temperatura ambiente en °C durante la fermentación.
        horas_hasta_pico: horas que tardó en llegar a su punto máximo (0 si no lo mediste).
        notas: aroma, burbujas, cúpula, acidez, etc.
    """
    con = db()
    con.execute("INSERT INTO refrescos (fecha, semilla_g, harina_g, agua_g, temp_c, horas_pico, notas) VALUES (?,?,?,?,?,?,?)",
                (dt.datetime.now().isoformat(timespec="minutes"), semilla_g, harina_g, agua_g, temp_c, horas_hasta_pico, notas))
    con.commit()
    return f"Refresco registrado (1:{harina_g / semilla_g:.1f}:{agua_g / semilla_g:.1f}, {temp_c:g} °C)."


def estimar_tiempo_refresco(proporcion_harina: float, temp_c: float) -> str:
    """Estima cuántas horas tarda un refresco en llegar al pico, usando tu historial o una guía general.

    Args:
        proporcion_harina: partes de harina por 1 de semilla (5 para 1:5:5).
        temp_c: temperatura ambiente en °C.
    """
    filas = db().execute("SELECT semilla_g, harina_g, temp_c, horas_pico FROM refrescos WHERE horas_pico>0").fetchall()
    cercanos = [f[3] for f in filas
                if abs(f[1] / f[0] - proporcion_harina) <= 0.3 * proporcion_harina and abs(f[2] - temp_c) <= 3]
    if len(cercanos) >= 3:
        media = sum(cercanos) / len(cercanos)
        return f"≈ {media:.1f} h (promedio de {len(cercanos)} refrescos tuyos con proporción y temperatura similares)."
    guia = _horas_regla(proporcion_harina, temp_c)
    return (f"≈ {guia:.1f} h (guía general, margen ±30 %; tengo {len(cercanos)} registros tuyos comparables, "
            "con 3 o más usaré tus datos). Observa el pico y regístralo.")


def estado_masa_madre() -> str:
    """Dice cuánto hace del último refresco y cuándo toca mantener la masa madre."""
    con = db()
    s = con.execute("SELECT nombre, hidratacion, almacenamiento FROM starter WHERE id=1").fetchone()
    if not s:
        return "Aún no configuras tu masa madre. Usa configurar_masa_madre."
    ult = con.execute("SELECT fecha FROM refrescos ORDER BY id DESC LIMIT 1").fetchone()
    if not ult:
        return f"'{s[0]}' ({s[2]}). No hay refrescos registrados todavía."
    dias = (dt.datetime.now() - dt.datetime.fromisoformat(ult[0])).total_seconds() / 86400
    regla = 7 if s[2] == "nevera" else 1
    txt = f"'{s[0]}' ({s[2]}): último refresco hace {dias:.1f} días."
    if dias >= regla:
        txt += (f" Toca refrescarla (regla general: cada {regla} día{'s' if regla > 1 else ''} guardada en {s[2]}). "
                "Si estuvo mucho tiempo en nevera, dale 2 o 3 refrescos seguidos antes de hornear.")
    else:
        txt += " Está al día."
    return txt


def plan_masa_madre_semana(fecha_inicio: str = "", reserva_g: float = 50,
                           proporcion_harina: float = 5, proporcion_agua: float = 5,
                           temp_ambiente_c: float = 24) -> str:
    """Planifica los refrescos de la semana según los pedidos: cuándo, cuánta semilla, harina y agua.

    Args:
        fecha_inicio: AAAA-MM-DD del primer día; vacío para hoy.
        reserva_g: gramos que guardas de reserva en cada refresco.
        proporcion_harina: partes de harina por 1 de semilla.
        proporcion_agua: partes de agua por 1 de semilla.
        temp_ambiente_c: temperatura ambiente típica en °C.
    """
    prefs = produccion.prefermentos_semana(fecha_inicio)
    if not prefs:
        return "No hay pedidos con prefermento esa semana. " + estado_masa_madre()
    grupos = []
    for item in prefs:  # agrupa pedidos cuyo prefermento debe estar listo con ≤ 4 h de diferencia
        if grupos and (item[1] - grupos[-1][0][1]) <= dt.timedelta(hours=4):
            grupos[-1].append(item)
        else:
            grupos.append([item])
    est = estimar_tiempo_refresco(proporcion_harina, temp_ambiente_c)
    horas_est = _horas_regla(proporcion_harina, temp_ambiente_c)
    lineas = ["PLAN DE MASA MADRE"]
    avisos = []
    for g in grupos:
        inicio = min(i[0] for i in g)
        listo = min(i[1] for i in g)
        conocidos = [i[3] for i in g if i[3]]
        sin_receta = [i for i in g if not i[3]]
        for i in sin_receta:
            avisos.append(f"Pedido #{i[4]} ({i[2]}): sin receta guardada, no puedo calcular su masa madre. Guarda la receta con guardar_receta.")
        if not conocidos:
            continue
        need = sum(conocidos)
        s, h, a = _reparto(need + reserva_g, proporcion_harina, proporcion_agua)
        pedidos = ", ".join(f"#{i[4]} {i[2]}" for i in g)
        lineas.append(f"\n{_fmt(inicio)} {inicio:%H:%M} — Refresco 1:{proporcion_harina:g}:{proporcion_agua:g}")
        lineas.append(f"  Semilla {s:.0f} g + harina {h:.0f} g + agua {a:.0f} g = {need + reserva_g:.0f} g")
        lineas.append(f"  Listo para {_fmt(listo)} {listo:%H:%M}. Cubre: {pedidos}. Guardas {reserva_g:.0f} g de reserva.")
        planeado = (listo - inicio).total_seconds() / 3600
        if abs(planeado - horas_est) > 2:
            avisos.append(f"El plan da {planeado:.0f} h para el prefermento, pero con 1:{proporcion_harina:g}:{proporcion_agua:g} "
                          f"a {temp_ambiente_c:g} °C estimo ~{horas_est:.0f} h. Cambia la proporción o ajusta horas_prefermento del producto.")
    lineas.append(f"\nEstimación del tiempo al pico: {est}")
    if avisos:
        lineas.append("\nAVISOS:")
        lineas += [f"- {x}" for x in dict.fromkeys(avisos)]
    lineas.append("\n" + estado_masa_madre())
    return "\n".join(lineas)


HERRAMIENTAS = [configurar_masa_madre, calcular_refresco, registrar_refresco,
                estimar_tiempo_refresco, estado_masa_madre, plan_masa_madre_semana]
