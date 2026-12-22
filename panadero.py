#!/usr/bin/env python3
"""
Agente local de panadería fermentada (masa madre, prefermentos) y otros fermentos (chucrut, etc.).
Corre con Ollama. Los cálculos los hace el código, no el modelo.

Formato de ingredientes (JSON, gramos):
  '{"harina de trigo": 800, "harina integral": 200, "agua": 750, "sal": 20, "masa madre@100": 200}'
  Los prefermentos llevan su hidratación después de @ (masa madre@100, biga@55, poolish@100).
"""
import os
import re
import json
import sqlite3
import datetime
import requests
import ollama
from bs4 import BeautifulSoup
from ddgs import DDGS

MODELO = os.environ.get("AGENTE_MODELO", "qwen2.5:3b")  # alternativa: qwen2.5:7b
BASE = os.path.expanduser("~/agente_panaderia")
DB = os.path.join(BASE, "panaderia.db")
os.makedirs(BASE, exist_ok=True)

PREFERMENTOS = ("masa madre", "levain", "poolish", "biga", "prefermento", "esponja")

SISTEMA = """Eres el asistente de una panadera/o en Colombia que pasa de panadería casera a un
negocio pequeño de panes fermentados con masa madre y prefermentos, y que quiere sumar otros
fermentos (chucrut, vegetales lactofermentados, kéfir, kombucha, etc.).

Reglas:
1. Responde siempre en español, claro y breve.
2. Toda cuenta (porcentajes, hidratación, escalado, temperatura del agua, costos, sal) se hace con
   las herramientas. Nunca calcules de cabeza.
3. Las recetas se expresan en porcentajes de panadero (harina total = 100 %).
4. Las recetas nuevas son puntos de partida: pide al usuario que hornee y registre el resultado
   con registrar_hornada. Usa ese historial para proponer ajustes.
5. Ten en cuenta altitud y clima del usuario (afectan fermentación y horneado) y pregúntalos si faltan.
6. Con harinas sin gluten (yuca, maíz, plátano, quinua) avisa que la estructura cambia y sugiere
   proporciones prudentes de mezcla con trigo.
7. SEGURIDAD en fermentos de vegetales: usa calcular_sal_fermento, mantén todo sumergido en salmuera,
   y no certifiques inocuidad. Si hay moho, olor putrefacto o pH > 4,6 tras la fermentación, indica descartar.
8. Para temas sanitarios o legales del negocio (INVIMA, BPM, permisos) busca fuentes oficiales con
   buscar_web y recuerda que debe confirmarlo con la autoridad sanitaria local.
9. Si no sabes o no encuentras algo, dilo. No inventes cifras.
10. Si a una herramienta le falta un dato (tipo de amasado, temperatura del prefermento, etc.), PREGUNTA al usuario ese dato.
    Nunca respondas en blanco.
11. Para pasar de levadura seca a fresca (o al revés) usa convertir_levadura (gramos) o convertir_levadura_en_receta (receta guardada); no calcules de cabeza.
12. Al presentar una receta con levadura, da siempre las dos equivalencias (seca instantánea y fresca) usando convertir_levadura. Si hay masa madre, indica de qué harina está hecha con la notación masa madre@100/harina de trigo.
"""


# ---------- base de datos ----------
def db():
    con = sqlite3.connect(DB)
    con.execute("CREATE TABLE IF NOT EXISTS recetas (nombre TEXT PRIMARY KEY, ingredientes TEXT, metodo TEXT, notas TEXT, fecha TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS precios (ingrediente TEXT PRIMARY KEY, precio_kg REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS hornadas (id INTEGER PRIMARY KEY, fecha TEXT, receta TEXT, notas TEXT, calificacion INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS lotes (id INTEGER PRIMARY KEY, fecha TEXT, producto TEXT, peso_g REAL, sal_pct REAL, ph REAL, notas TEXT)")
    return con


def _ahora():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _cargar(ingredientes_json: str) -> dict:
    d = json.loads(ingredientes_json)
    return {str(k): float(v) for k, v in d.items()}


def _separar(nombre: str):
    """'masa madre@100' -> ('masa madre', 100.0, True). Otros -> (nombre, None, False)."""
    base, _, h = nombre.partition("@")
    h = h.partition("/")[0]  # lo que va tras '/' es el tipo de harina del prefermento
    base = base.strip()
    es_pref = any(p in base.lower() for p in PREFERMENTOS)
    hid = float(h) if h.strip() else (100.0 if es_pref else None)
    return base, hid, es_pref


def _desglosar(ing: dict):
    """Devuelve harina_total, agua_total, sal, harina_prefermentada, peso_total."""
    harina = agua = sal = harina_pref = 0.0
    for nombre, g in ing.items():
        base, hid, es_pref = _separar(nombre)
        k = base.lower()
        if es_pref:
            h = g / (1 + hid / 100)
            harina += h
            harina_pref += h
            agua += g - h
        elif "harina" in k or "almidón" in k or "almidon" in k:
            harina += g
        elif k.startswith("agua"):
            agua += g
        elif k == "sal" or k.startswith("sal "):
            sal += g
    return harina, agua, sal, harina_pref, sum(ing.values())


# ---------- herramientas de panadería ----------
def _harina_defecto():
    """Harina con la que alimentas tu masa madre, si la configuraste en el módulo de masa madre."""
    try:
        f = db().execute("SELECT harina FROM starter WHERE id=1").fetchone()
        return f[0].strip().lower() if f and f[0] else None
    except sqlite3.OperationalError:
        return None


def _tipos_harina(ing: dict):
    """Gramos por tipo de harina, repartiendo la harina de cada prefermento a la harina que declara.
    Devuelve (dict tipo->gramos, notas)."""
    por_tipo, notas = {}, []
    defecto = _harina_defecto()
    for nombre, g in ing.items():
        base, hid, es_pref = _separar(nombre)
        k = base.lower()
        if not es_pref and ("harina" in k or "almidón" in k or "almidon" in k):
            por_tipo[k] = por_tipo.get(k, 0) + g
    for nombre, g in ing.items():
        base, hid, es_pref = _separar(nombre)
        if not es_pref:
            continue
        harina_pref = g / (1 + hid / 100)
        tipo = nombre.partition("@")[2].partition("/")[2].strip().lower()
        if not tipo and defecto:
            tipo = defecto
            notas.append(f"La harina de '{base}' se asignó a '{defecto}' (la de tu masa madre configurada). "
                         f"Para indicarla en la receta: {base}@{hid:g}/harina de trigo")
        if not tipo:
            tipo = f"harina de {base} (tipo no indicado)"
            notas.append(f"No sé de qué harina es '{base}'. Indícala así: {base}@{hid:g}/harina de trigo")
        destino = next((k for k in por_tipo if k == tipo or tipo in k or k in tipo), tipo)
        por_tipo[destino] = por_tipo.get(destino, 0) + harina_pref
    return por_tipo, notas


def _equivalencias_levadura(ing: dict):
    lineas = []
    for nombre, g in ing.items():
        kl = nombre.lower()
        if "levadura" in kl and not any(p in kl for p in PREFERMENTOS):
            t = _tipo_levadura(nombre)
            supuesto = ""
            if t is None:
                t, supuesto = "instantanea", " (supuse seca instantánea)"
            fresca = g * _A_FRESCA[t] / _A_FRESCA["fresca"]
            lineas.append(f"- {nombre} {g:g} g{supuesto} = fresca {fresca:.1f} g | seca instantánea {fresca / 3:.1f} g | seca activa {fresca / 2.4:.1f} g")
    return lineas


def calcular_receta(ingredientes_json: str) -> str:
    """Calcula porcentajes de panadero, hidratación total, sal y prefermentado de una receta.

    Args:
        ingredientes_json: JSON con ingredientes en gramos, p. ej. {"harina de trigo": 1000, "agua": 750, "sal": 20, "masa madre@100": 200}.
    """
    try:
        ing = _cargar(ingredientes_json)
        harina, agua, sal, h_pref, total = _desglosar(ing)
        if harina <= 0:
            return "No encuentro harina en la receta (el nombre debe contener 'harina')."
        lineas = [f"- {n}: {g:.0f} g ({g / harina * 100:.1f} %)" for n, g in ing.items()]
        lineas.append(f"\nHarina total (incluye la de prefermentos): {harina:.0f} g")
        lineas.append(f"Hidratación total: {agua / harina * 100:.1f} %")
        lineas.append(f"Sal: {sal / harina * 100:.2f} % de la harina")
        lineas.append(f"Harina prefermentada: {h_pref / harina * 100:.1f} %")
        lineas.append(f"Peso total de masa: {total:.0f} g")
        if sal and not 1.6 <= sal / harina * 100 <= 2.6:
            lineas.append("AVISO: la sal está fuera del rango habitual (1,8 a 2,2 %).")
        if not sal:
            lineas.append("AVISO: la receta no tiene sal.")
        tipos, notas = _tipos_harina(ing)
        if len(tipos) > 1 or h_pref:
            lineas.append("\nMezcla de harinas (suma 100 %, incluye la harina de la masa madre):")
            lineas += [f"- {k}: {g:.0f} g ({g / harina * 100:.1f} %)" for k, g in tipos.items()]
            lineas += [f"Nota: {n}" for n in dict.fromkeys(notas)]
        lev = _equivalencias_levadura(ing)
        if lev:
            lineas.append("\nEquivalencias de levadura:")
            lineas += lev
        return "\n".join(lineas)
    except Exception as e:
        return f"Error: {e}. Revisa el formato JSON de ingredientes."


def escalar_receta(ingredientes_json: str, peso_total_objetivo_g: float) -> str:
    """Escala una receta para obtener un peso total de masa deseado, manteniendo proporciones.

    Args:
        ingredientes_json: JSON con ingredientes en gramos.
        peso_total_objetivo_g: peso total de masa que se quiere obtener, en gramos.
    """
    try:
        ing = _cargar(ingredientes_json)
        f = peso_total_objetivo_g / sum(ing.values())
        nuevo = {n: round(g * f, 1) for n, g in ing.items()}
        return f"Factor {f:.3f}. Receta escalada:\n" + json.dumps(nuevo, ensure_ascii=False, indent=1)
    except Exception as e:
        return f"Error: {e}"


def _friccion_tipo(tipo: str):
    t = tipo.lower()
    if "mano" in t:
        return 3.0
    if any(k in t for k in ("kitchen", "bat", "planet", "pie", "domest")):
        return 10.0
    if "espiral" in t or "industrial" in t:
        return 12.0
    return None


def temperatura_agua(temp_masa_deseada: float, temp_harina: float, temp_ambiente: float,
                     friccion: float = 0, temp_prefermento: float = 0, tipo_amasado: str = "") -> str:
    """Calcula la temperatura del agua para lograr la temperatura final de masa (DDT).

    Args:
        temp_masa_deseada: temperatura final deseada de la masa en °C (lo habitual es 24 a 26).
        temp_harina: temperatura de la harina en °C.
        temp_ambiente: temperatura del ambiente en °C.
        friccion: °C que sube la masa por el amasado; 0 si no se sabe (entonces se usa tipo_amasado).
        temp_prefermento: temperatura del prefermento (masa madre, biga, poolish) en °C; 0 si no se usa.
        tipo_amasado: 'mano', 'batidora' (de pie, tipo KitchenAid) o 'espiral'; sirve si no se da la fricción.
    """
    nota_f = ""
    if not friccion:
        f = _friccion_tipo(tipo_amasado) if tipo_amasado else None
        if f is None:
            return ("Falta un dato: ¿con qué amasas (a mano, batidora de pie tipo KitchenAid, amasadora de espiral) "
                    "o cuánto sube la masa por la fricción? Sin eso no puedo calcular el agua con exactitud.")
        friccion = f
        nota_f = f" (fricción supuesta {f:g} °C para '{tipo_amasado}': es una estimación; mide y ajusta con calibrar_friccion)"
    if temp_prefermento:
        factores, suma = 4, temp_harina + temp_ambiente + temp_prefermento + friccion
    else:
        factores, suma = 3, temp_harina + temp_ambiente + friccion
    agua = temp_masa_deseada * factores - suma
    txt = f"Temperatura del agua: {agua:.1f} °C{nota_f}."
    if not temp_prefermento:
        txt += " Si usas masa madre o prefermento, dime su temperatura: cambia el resultado."
    if agua > 40:
        max_posible = (38 + suma) / factores
        txt += (f"\nAVISO: ese objetivo no es alcanzable con agua segura. Por encima de ~40 °C se dañan los fermentos. "
                f"Con agua a 38 °C la masa quedaría en ≈ {max_posible:.1f} °C. Opciones: bajar la masa objetivo a ese valor "
                "(lo habitual en panes de masa madre es 24 a 26 °C), templar la harina y el prefermento antes de mezclar, "
                "o amasar en un sitio más cálido.")
    elif agua < 2:
        txt += " Si es menor a 2 °C, usa hielo en parte del agua."
    return txt


def calibrar_friccion(temp_masa_final: float, temp_harina: float, temp_ambiente: float,
                      temp_agua_usada: float, temp_prefermento: float = 0) -> str:
    """Calcula cuánto sube realmente tu masa por la fricción de tu amasadora, a partir de una mezcla medida.

    Args:
        temp_masa_final: temperatura medida de la masa al terminar de amasar, en °C.
        temp_harina: temperatura de la harina usada, en °C.
        temp_ambiente: temperatura del ambiente, en °C.
        temp_agua_usada: temperatura del agua que usaste, en °C.
        temp_prefermento: temperatura del prefermento en °C; 0 si no se usó.
    """
    if temp_prefermento:
        f = temp_masa_final * 4 - temp_harina - temp_ambiente - temp_prefermento - temp_agua_usada
    else:
        f = temp_masa_final * 3 - temp_harina - temp_ambiente - temp_agua_usada
    return f"Tu fricción real ≈ {f:.1f} °C. Úsala como 'friccion' en temperatura_agua para esa amasadora y ese tiempo de amasado."


# ---------- conversión de levadura ----------
# Equivalencias de panadería (regla general; varían un poco por marca):
# 1 g de levadura seca instantánea = 1,25 g de seca activa = 3 g de fresca (prensada).
_A_FRESCA = {"instantanea": 3.0, "activa": 2.4, "fresca": 1.0}
_NOMBRE_LEV = {"instantanea": "seca instantánea", "activa": "seca activa", "fresca": "fresca"}


def _tipo_levadura(t: str):
    t = t.lower()
    if "fresc" in t or "prens" in t:
        return "fresca"
    if "activ" in t:
        return "activa"
    if any(k in t for k in ("inst", "seca", "rapid", "rápid")):
        return "instantanea"  # 'seca' sin más se asume instantánea (la más común)
    return None


def convertir_levadura(gramos: float, de_tipo: str, a_tipo: str = "fresca") -> str:
    """Convierte una cantidad de levadura entre seca instantánea, seca activa y fresca (prensada).

    Args:
        gramos: cantidad de levadura que indica la receta, en gramos.
        de_tipo: tipo que usa la receta: 'seca' (instantánea), 'seca activa' o 'fresca'.
        a_tipo: tipo al que se quiere convertir: 'fresca', 'seca' (instantánea) o 'seca activa'.
    """
    d, a = _tipo_levadura(de_tipo), _tipo_levadura(a_tipo)
    if not d or not a:
        return "No reconozco el tipo de levadura. Usa 'seca' (instantánea), 'seca activa' o 'fresca'."
    r = gramos * _A_FRESCA[d] / _A_FRESCA[a]
    nota = " (asumí levadura seca instantánea; si es seca activa, dímelo)" if "activ" not in de_tipo.lower() and d == "instantanea" and "inst" not in de_tipo.lower() else ""
    return (f"{gramos:g} g de levadura {_NOMBRE_LEV[d]} ≈ {r:.1f} g de levadura {_NOMBRE_LEV[a]}{nota}. "
            "Equivalencia general; las marcas varían un poco.")


def convertir_levadura_en_receta(nombre_receta: str, de_tipo: str, a_tipo: str = "fresca") -> str:
    """Convierte la levadura de una receta guardada y la guarda como receta nueva (la original no se toca).

    Args:
        nombre_receta: nombre de la receta guardada (p. ej. 'baguette').
        de_tipo: tipo de levadura que usa la receta: 'seca' (instantánea), 'seca activa' o 'fresca'.
        a_tipo: tipo al que se quiere convertir: 'fresca', 'seca' (instantánea) o 'seca activa'.
    """
    d, a = _tipo_levadura(de_tipo), _tipo_levadura(a_tipo)
    if not d or not a:
        return "No reconozco el tipo de levadura. Usa 'seca' (instantánea), 'seca activa' o 'fresca'."
    if d == a:
        return "El tipo de origen y el de destino son el mismo; no hay nada que convertir."
    fila = db().execute("SELECT ingredientes, metodo, notas FROM recetas WHERE nombre=?", (nombre_receta,)).fetchone()
    if not fila:
        return f"No existe la receta '{nombre_receta}'. Usa /recetas para ver los nombres exactos, o dame los gramos de levadura para convertirlos directamente."
    ing = {str(k): float(v) for k, v in json.loads(fila[0]).items()}
    nuevo, cambios = {}, []
    for k, v in ing.items():
        kl = k.lower()
        if "levadura" in kl and not any(p in kl for p in PREFERMENTOS):
            t_ing = _tipo_levadura(k)
            if t_ing and t_ing != d:
                return (f"En la receta el ingrediente se llama '{k}' (levadura {_NOMBRE_LEV[t_ing]}), pero pediste convertir desde "
                        f"levadura {_NOMBRE_LEV[d]}. Repite indicando el tipo correcto de origen.")
            g2 = round(v * _A_FRESCA[d] / _A_FRESCA[a], 1)
            nk = f"levadura {_NOMBRE_LEV[a]}"
            nuevo[nk] = round(nuevo.get(nk, 0) + g2, 1)
            cambios.append(f"{k}: {v:g} g → {nk}: {g2:g} g")
        else:
            nuevo[k] = v
    if not cambios:
        return f"La receta '{nombre_receta}' no tiene un ingrediente que se llame 'levadura'. Revisa los ingredientes con /ver {nombre_receta}."
    harina = _desglosar(ing)[0]
    pct = f" ({sum(v for k, v in nuevo.items() if k.startswith('levadura')) / harina * 100:.2f} % de la harina)" if harina else ""
    nombre_nuevo = f"{nombre_receta} (levadura {_NOMBRE_LEV[a]})"
    nj = json.dumps(nuevo, ensure_ascii=False)
    con = db()
    con.execute("INSERT OR REPLACE INTO recetas VALUES (?,?,?,?,?)",
                (nombre_nuevo, nj, fila[1], (fila[2] or "") + f" | Convertida de levadura {_NOMBRE_LEV[d]} a {_NOMBRE_LEV[a]}.", _ahora()))
    con.commit()
    return ("Conversión:\n- " + "\n- ".join(cambios) + pct +
            f"\nGuardada como '{nombre_nuevo}' (la original no cambió).\n"
            "Consejo: desmenuza la fresca y disuélvela en parte del agua. Se conserva en nevera y dura pocas semanas. "
            "Observa la fermentación la primera vez: los tiempos pueden variar un poco.")


# ---------- costeo ----------
def fijar_precio(ingrediente: str, precio_kg_cop: float) -> str:
    """Guarda o actualiza el precio por kilo (o litro) de un ingrediente en pesos colombianos.

    Args:
        ingrediente: nombre exacto del ingrediente, p. ej. 'harina de trigo'.
        precio_kg_cop: precio por kilo en COP.
    """
    con = db()
    con.execute("INSERT OR REPLACE INTO precios VALUES (?,?)", (ingrediente.lower(), precio_kg_cop))
    con.commit()
    return f"Precio guardado: {ingrediente} = ${precio_kg_cop:,.0f}/kg"


def costear_receta(ingredientes_json: str, unidades: int, margen_pct: float = 50,
                   otros_costos_pct: float = 25) -> str:
    """Calcula costo por unidad y precio de venta sugerido.

    Args:
        ingredientes_json: JSON con ingredientes en gramos para toda la tanda.
        unidades: cuántas piezas salen de la tanda.
        margen_pct: margen de ganancia sobre el precio de venta (por defecto 50).
        otros_costos_pct: recargo sobre ingredientes por gas, energía, empaque y mano de obra (por defecto 25).
    """
    try:
        ing = _cargar(ingredientes_json)
        con = db()
        total, faltan = 0.0, []
        for n, g in ing.items():
            base, _, _ = _separar(n)
            fila = con.execute("SELECT precio_kg FROM precios WHERE ingrediente=?", (base.lower(),)).fetchone()
            if fila:
                total += g / 1000 * fila[0]
            else:
                faltan.append(base)
        if faltan:
            return "Faltan precios de: " + ", ".join(faltan) + ". Usa fijar_precio para cada uno."
        costo_total = total * (1 + otros_costos_pct / 100)
        por_u = costo_total / unidades
        precio = por_u / (1 - margen_pct / 100)
        return (f"Ingredientes de la tanda: ${total:,.0f}\n"
                f"Con otros costos ({otros_costos_pct:.0f} %): ${costo_total:,.0f}\n"
                f"Costo por unidad: ${por_u:,.0f}\n"
                f"Precio sugerido con margen {margen_pct:.0f} %: ${precio:,.0f} por unidad\n"
                "(Revisa los 'otros costos' con tus gastos reales.)")
    except Exception as e:
        return f"Error: {e}"


# ---------- recetas y bitácora ----------
def guardar_receta(nombre: str, ingredientes_json: str, metodo: str, notas: str = "") -> str:
    """Guarda una receta con ingredientes, método y notas.

    Args:
        nombre: nombre de la receta.
        ingredientes_json: JSON con ingredientes en gramos.
        metodo: pasos (autólisis, mezclado, fermentación, formado, horneado).
        notas: observaciones opcionales.
    """
    try:
        _cargar(ingredientes_json)
    except Exception as e:
        return f"No guardé: el JSON es inválido ({e})."
    con = db()
    con.execute("INSERT OR REPLACE INTO recetas VALUES (?,?,?,?,?)", (nombre, ingredientes_json, metodo, notas, _ahora()))
    con.commit()
    return f"Receta '{nombre}' guardada."


def ver_receta(nombre: str) -> str:
    """Muestra una receta guardada.

    Args:
        nombre: nombre de la receta.
    """
    f = db().execute("SELECT ingredientes, metodo, notas FROM recetas WHERE nombre=?", (nombre,)).fetchone()
    return f"Ingredientes: {f[0]}\nMétodo: {f[1]}\nNotas: {f[2]}" if f else "No existe esa receta."


def listar_recetas() -> str:
    """Lista los nombres de las recetas guardadas."""
    filas = db().execute("SELECT nombre FROM recetas ORDER BY nombre").fetchall()
    return "\n".join(f[0] for f in filas) or "No hay recetas guardadas."


def registrar_hornada(receta: str, notas: str, calificacion: int) -> str:
    """Registra el resultado de una hornada para aprender y ajustar.

    Args:
        receta: nombre de la receta.
        notas: qué cambió, cómo quedó la miga, la corteza, el sabor, tiempos y temperaturas.
        calificacion: nota de 1 a 5.
    """
    con = db()
    con.execute("INSERT INTO hornadas (fecha, receta, notas, calificacion) VALUES (?,?,?,?)", (_ahora(), receta, notas, calificacion))
    con.commit()
    return "Hornada registrada."


def ver_hornadas(receta: str = "") -> str:
    """Muestra las últimas hornadas, opcionalmente de una receta.

    Args:
        receta: nombre de la receta; vacío para ver todas.
    """
    filas = db().execute("SELECT fecha, receta, calificacion, notas FROM hornadas WHERE receta LIKE ? ORDER BY id DESC LIMIT 10",
                         (f"%{receta}%",)).fetchall()
    return "\n\n".join(f"[{f}] {r} ({c}/5)\n{n}" for f, r, c, n in filas) or "Sin hornadas registradas."


# ---------- otros fermentos ----------
def calcular_sal_fermento(peso_vegetal_g: float, porcentaje_sal: float = 2.0) -> str:
    """Calcula la sal para fermentar vegetales (chucrut y similares) por porcentaje del peso.

    Args:
        peso_vegetal_g: peso del vegetal ya limpio y cortado, en gramos.
        porcentaje_sal: porcentaje de sal sobre el peso del vegetal (rango habitual 2 a 3).
    """
    sal = peso_vegetal_g * porcentaje_sal / 100
    aviso = ""
    if porcentaje_sal < 1.8:
        aviso = " AVISO: menos de 1,8 % aumenta el riesgo de organismos indeseados."
    elif porcentaje_sal > 3.5:
        aviso = " AVISO: más de 3,5 % frena demasiado la fermentación y queda muy salado."
    return (f"Sal sin yodo ni antiaglomerantes: {sal:.1f} g para {peso_vegetal_g:.0f} g de vegetal ({porcentaje_sal} %).{aviso}\n"
            "Mantén el vegetal totalmente sumergido en su salmuera, utensilios limpios y ferment entre 18 y 22 °C.")


def registrar_lote_fermento(producto: str, peso_g: float, sal_pct: float, ph: float = 0, notas: str = "") -> str:
    """Registra un lote de fermento de vegetales (chucrut, etc.) para trazabilidad.

    Args:
        producto: p. ej. 'chucrut de repollo morado'.
        peso_g: peso del vegetal en gramos.
        sal_pct: porcentaje de sal usado.
        ph: pH medido (0 si no se midió). Para consumo seguro debe ser 4,6 o menor, idealmente menor a 4,0.
        notas: olor, burbujeo, días, temperatura, etc.
    """
    con = db()
    con.execute("INSERT INTO lotes (fecha, producto, peso_g, sal_pct, ph, notas) VALUES (?,?,?,?,?,?)",
                (_ahora(), producto, peso_g, sal_pct, ph, notas))
    con.commit()
    if ph and ph > 4.6:
        return "Lote registrado. ALERTA: pH superior a 4,6. No lo consumas ni lo vendas; sigue fermentando y remide, o descártalo."
    return "Lote registrado."


def ver_lotes() -> str:
    """Muestra los últimos lotes de fermentos registrados."""
    filas = db().execute("SELECT fecha, producto, peso_g, sal_pct, ph, notas FROM lotes ORDER BY id DESC LIMIT 10").fetchall()
    return "\n".join(f"[{f}] {p} {w:.0f} g, sal {s}%, pH {h or 'sin medir'}. {n}" for f, p, w, s, h, n in filas) or "Sin lotes."


# ---------- web ----------
def buscar_web(consulta: str) -> str:
    """Busca en la web técnicas, ingredientes o normas.

    Args:
        consulta: texto a buscar.
    """
    try:
        res = DDGS().text(consulta, region="co-es", max_results=6)
        return "\n\n".join(f"{r['title']}\n{r['href']}\n{r['body']}" for r in res) or "Sin resultados."
    except Exception as e:
        return f"Error de búsqueda: {e}"


def leer_pagina(url: str) -> str:
    """Descarga una página y devuelve su texto recortado.

    Args:
        url: dirección que empieza por http o https.
    """
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        soup = BeautifulSoup(r.text, "html.parser")
        for t in soup(["script", "style", "nav", "footer"]):
            t.decompose()
        return re.sub(r"\s+", " ", soup.get_text(" "))[:6000]
    except Exception as e:
        return f"Error al leer la página: {e}"


HERRAMIENTAS = [calcular_receta, escalar_receta, temperatura_agua, calibrar_friccion,
                convertir_levadura, convertir_levadura_en_receta, fijar_precio, costear_receta,
                guardar_receta, ver_receta, listar_recetas, registrar_hornada, ver_hornadas,
                calcular_sal_fermento, registrar_lote_fermento, ver_lotes, buscar_web, leer_pagina]
# Perfiles de herramientas. Con muchas herramientas un modelo pequeño se confunde (y se enlentece),
# así que se carga solo lo necesario. Se cambia en pleno uso con /modo, o al abrir con AGENTE_MODULOS.
BASE_HERRAMIENTAS = list(HERRAMIENTAS)
SISTEMA_BASE = SISTEMA
PERFILES = ("base", "produccion", "masamadre", "biblioteca", "todo")
MODO = "base"


def activar_modo(modo):
    """Reconstruye HERRAMIENTAS, MAPA y SISTEMA según el perfil. Devuelve un texto de estado."""
    global HERRAMIENTAS, MAPA, SISTEMA, MODO
    if modo not in PERFILES:
        return f"Modo desconocido. Opciones: {', '.join(PERFILES)}"
    h, sis = list(BASE_HERRAMIENTAS), SISTEMA_BASE
    try:
        if modo in ("produccion", "todo"):
            import produccion
            h += produccion.HERRAMIENTAS
            sis += produccion.SISTEMA_EXTRA
        if modo in ("masamadre", "todo"):
            import masamadre
            h += masamadre.HERRAMIENTAS
            sis += masamadre.SISTEMA_EXTRA
        if modo in ("biblioteca", "todo"):
            import biblioteca  # requiere: pip install numpy pypdf
            h += biblioteca.HERRAMIENTAS
            sis += biblioteca.SISTEMA_EXTRA
    except ImportError as e:
        return f"No pude cargar el modo '{modo}': {e}"
    HERRAMIENTAS, SISTEMA, MODO = h, sis, modo
    MAPA = {f.__name__: f for f in HERRAMIENTAS}
    return f"Modo '{modo}' activo: {len(HERRAMIENTAS)} herramientas."


HERRAMIENTAS = list(BASE_HERRAMIENTAS)
MAPA = {f.__name__: f for f in HERRAMIENTAS}
# AGENTE_MODULOS (opcional) admite un perfil: base, produccion, masamadre, biblioteca o todo
_inicial = os.environ.get("AGENTE_MODULOS", "base").split(",")[0].strip()
_aviso_inicio = activar_modo(_inicial if _inicial in PERFILES else "base")

# Ventana de contexto: el valor por defecto de Ollama es pequeño y recorta las herramientas.
OPCIONES = {"num_ctx": int(os.environ.get("AGENTE_CTX", "12288"))}
MANTENER_CARGADO = "30m"  # evita recargar el modelo en cada pausa


def recortar(mensajes, turnos=6):
    """Conserva el mensaje de sistema y los últimos 'turnos' mensajes del usuario con sus respuestas."""
    idx = [i for i, m in enumerate(mensajes) if (m["role"] if isinstance(m, dict) else m.role) == "user"]
    if len(idx) > turnos:
        return [mensajes[0]] + mensajes[idx[-turnos]:]
    return mensajes


# ---------- bucle del agente ----------
def responder(mensajes):
    vistas = set()
    reintentado = False
    for _ in range(8):
        r = ollama.chat(model=MODELO, messages=mensajes, tools=HERRAMIENTAS, options=OPCIONES, keep_alive=MANTENER_CARGADO)
        m = r.message
        mensajes.append(m)
        if not m.tool_calls:
            if (m.content or "").strip():
                return m.content
            if reintentado:
                return ("El modelo devolvió una respuesta vacía dos veces. Prueba reformular la pregunta con todos los datos, "
                        "o abre el agente con AGENTE_MODELO=qwen2.5:7b.")
            reintentado = True
            mensajes.pop()  # quita la respuesta vacía
            mensajes.append({"role": "user", "content": "Tu respuesta anterior llegó vacía. Responde ahora en español: "
                             "usa la herramienta adecuada o pregunta el dato que falte."})
            continue
        for c in m.tool_calls:
            nombre, args = c.function.name, c.function.arguments
            clave = (nombre, json.dumps(args, sort_keys=True, default=str))
            print(f"  → {nombre}({str(args)[:100]})")
            if nombre not in MAPA:
                salida = f"La herramienta {nombre} no existe. Herramientas válidas: {', '.join(MAPA)}"
            elif clave in vistas:
                salida = "Ya hiciste exactamente esta llamada. No la repitas: usa el resultado anterior o responde al usuario."
            else:
                vistas.add(clave)
                try:
                    salida = MAPA[nombre](**args)
                except Exception as e:
                    salida = f"Error: {e}"
                print(f"    ← {str(salida)[:150]}")
            mensajes.append({"role": "tool", "tool_name": nombre, "content": str(salida)})
    mensajes.append({"role": "user", "content": "Detente. Resume en español qué lograste y qué falta, sin usar herramientas."})
    r = ollama.chat(model=MODELO, messages=mensajes, options=OPCIONES, keep_alive=MANTENER_CARGADO)
    mensajes.append(r.message)
    return r.message.content


# ---------- comandos directos (no usan el modelo) ----------
AYUDA = """Comandos directos (no usan el modelo, son exactos):
  /receta            graba una receta paso a paso
  /recetas           lista las recetas guardadas
  /ver NOMBRE        muestra una receta y sus porcentajes
  /modo [NOMBRE]     cambia las herramientas activas: base, produccion, masamadre, biblioteca, todo
  /ayuda             muestra esta ayuda
Cualquier otra cosa se la escribes al agente en lenguaje normal. 'salir' para terminar."""


def comando_receta():
    print("Grabar receta. Deja el nombre vacío para cancelar.")
    nombre = input("Nombre de la receta: ").strip()
    if not nombre:
        return "Cancelado."
    print("Ingredientes uno por línea, en gramos: nombre y cantidad (ej: harina de trigo 800).")
    print("Prefermentos con hidratación: masa madre@100 200. Línea vacía para terminar.")
    ing = {}
    while True:
        linea = input("  ingrediente: ").strip()
        if not linea:
            break
        m = re.match(r"^(.*?)[\s:=-]+(\d+(?:[.,]\d+)?)\s*(?:g|gr|gramos)?$", linea, re.I)
        if not m:
            print("  No entendí. Formato: nombre cantidad (ej: agua 750)")
            continue
        ing[m.group(1).strip()] = float(m.group(2).replace(",", "."))
    if not ing:
        return "No ingresaste ingredientes; no se guardó nada."
    metodo = input("Método (una línea, opcional): ").strip()
    notas = input("Notas (opcional): ").strip()
    ij = json.dumps(ing, ensure_ascii=False)
    print("\n" + calcular_receta(ij))
    if input("\n¿Guardar? (s/n): ").strip().lower() != "s":
        return "No se guardó."
    return guardar_receta(nombre, ij, metodo, notas)


def comando_directo(q):
    """Devuelve texto si q es un comando '/...', o None si no lo es."""
    if not q.startswith("/"):
        return None
    cmd, _, arg = q[1:].partition(" ")
    cmd = cmd.lower()
    if cmd == "receta":
        return comando_receta()
    if cmd == "modo":
        if not arg.strip():
            return f"Modo actual: {MODO} ({len(HERRAMIENTAS)} herramientas). Opciones: {', '.join(PERFILES)}"
        return activar_modo(arg.strip().lower())
    if cmd == "recetas":
        return listar_recetas()
    if cmd == "ver":
        if not arg.strip():
            return "Uso: /ver NOMBRE"
        txt = ver_receta(arg.strip())
        f = db().execute("SELECT ingredientes FROM recetas WHERE nombre=?", (arg.strip(),)).fetchone()
        return txt + ("\n\n" + calcular_receta(f[0]) if f else "")
    return AYUDA


def main():
    print(f"Agente de panadería (modelo: {MODELO}). {_aviso_inicio}")
    print("Escribe 'salir' para terminar, '/ayuda' para ver comandos, '/modo' para cambiar de herramientas.\n")
    mensajes = [{"role": "system", "content": SISTEMA}]
    while True:
        try:
            q = input("Tú: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if q.lower() in ("salir", "exit"):
            break
        if not q:
            continue
        modo_antes = MODO
        directo = comando_directo(q)
        if directo is not None:
            print("\n" + directo + "\n")
            if MODO != modo_antes:  # cambió el modo: nueva conversación con las instrucciones del modo
                mensajes = [{"role": "system", "content": SISTEMA}]
            continue
        mensajes = recortar(mensajes)
        mensajes.append({"role": "user", "content": q})
        print("\nAgente:", responder(mensajes), "\n")


if __name__ == "__main__":
    main()
