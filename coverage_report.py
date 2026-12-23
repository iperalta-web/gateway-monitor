"""
Reporte ejecutivo de cobertura LoRaWAN en Word (.docx) y PDF.

El navegador manda lo que ya calculó (cobertura, enlaces analizados, búsqueda de sitios) más la foto del mapa y
las gráficas de perfil. Aquí se arma un solo contenido (bloques) y se dibuja en los dos formatos, para que el
Word y el PDF digan exactamente lo mismo.
"""
from __future__ import annotations

import base64
import io
import math
import re
import unicodedata
from datetime import datetime
from xml.sax.saxutils import escape as _xml
from zoneinfo import ZoneInfo

FORMATS = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}
MX_TZ = ZoneInfo("America/Mexico_City")
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
         "noviembre", "diciembre"]
# Radio de planeación por gateway (regla de dimensionamiento): contra él se califica el alcance típico
REF_RADIUS_KM = {"urbano": 2.0, "suburbano": 5.0, "rural": 12.0, "los": 12.0}
ENV_SHORT = {"urbano": "urbano", "suburbano": "suburbano", "rural": "rural", "los": "de solo terreno"}
DEV_PHRASE = {"exterior": "en exterior", "interior": "en interior de edificio", "registro": "en registro o pozo"}
RUMBO = {"N": "norte", "NE": "noreste", "E": "este", "SE": "sureste", "S": "sur", "SO": "suroeste", "O": "oeste",
         "NO": "noroeste"}
COMPASS8 = ["N", "NE", "E", "SE", "S", "SO", "O", "NO"]

BRAND, INK, MUTED, LINE, HEAD_BG, SOFT_BG, LINK = "0B3D91", "1F2328", "57606A", "D0D7DE", "E8EEF7", "F6F8FA", "0969DA"
LEVELS = {"ADECUADA": ("1A7F37", "DAFBE1"), "ACEPTABLE": ("9A6700", "FFF8C5"), "LIMITADA": ("CF222E", "FFEBE9")}
MARGIN_IN = 0.8
CW = 8.5 - 2 * MARGIN_IN  # ancho útil en pulgadas (hoja carta)
MAX_IMG_BYTES = 8 * 1024 * 1024
MAX_LINKS = 12
KEEP_ROWS = 14  # tablas de hasta estas filas no se parten entre páginas


class ReportError(ValueError):
    """Datos del reporte inválidos; el mensaje se muestra al usuario."""


# ─── Utilidades ────────────────────────────────────────────────────────────────

def _n(x, d: int = 1) -> str:
    if x is None:
        return "—"
    try:
        return f"{float(x):,.{d}f}"
    except (TypeError, ValueError):
        return str(x)


def _sf(sf, dr=None) -> str:
    return f"SF{sf}" + (f" ({dr})" if dr else "") if sf else "sin cobertura"


def _mast(v) -> str:
    return f"{_n(v, 1)} m" if v is not None else "más de 150 m"


def _compass(deg: float) -> str:
    return COMPASS8[int(((deg + 22.5) % 360) // 45)]


def _dist_m(lat1, lon1, lat2, lon2) -> float:
    k = 6371000.0 * math.pi / 180
    return math.hypot((lat2 - lat1) * k, (lon2 - lon1) * k * math.cos((lat1 + lat2) / 2 * math.pi / 180))


def _image(b64, what: str):
    """(bytes, ancho, alto) de una imagen JPEG/PNG en base64, o None si no sirve."""
    if not b64 or not isinstance(b64, str):
        return None
    if b64.startswith("data:"):
        b64 = b64.split(",", 1)[-1]
    if len(b64) > MAX_IMG_BYTES * 4 // 3 + 16:
        raise ReportError(f"La imagen de {what} es demasiado grande")
    try:
        data = base64.b64decode(b64)
        from PIL import Image as PILImage
        with PILImage.open(io.BytesIO(data)) as im:
            im.verify()
        with PILImage.open(io.BytesIO(data)) as im:
            fmt, (w, h) = im.format, im.size
    except Exception:
        return None
    if fmt not in ("JPEG", "PNG") or not (0 < w * h <= 20_000_000):
        return None
    return data, w, h


_SEG = re.compile(r"\*\*(.+?)\*\*|\[([^\]]+)\]\((https?://[^)\s]+)\)")


def _segments(text: str) -> list[tuple[str, str, str | None]]:
    """Texto con **negritas** y [enlaces](url) -> [(tipo, texto, url)], tipo t/b/a."""
    text = str(text)
    out, pos = [], 0
    for m in _SEG.finditer(text):
        if m.start() > pos:
            out.append(("t", text[pos:m.start()], None))
        out.append(("b", m.group(1), None) if m.group(1) is not None else ("a", m.group(2), m.group(3)))
        pos = m.end()
    if pos < len(text):
        out.append(("t", text[pos:], None))
    return out


def _plain(text: str) -> str:
    return "".join(t for _, t, _ in _segments(text))


def _y(names: list[str]) -> str:
    """'norte', 'norte y sur', 'norte, este y sur'."""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " y " + names[-1]


def _los(a: dict) -> bool:
    """Hay línea de vista (aunque invada la zona de Fresnel)."""
    r = a.get("despeje_sobre_f1")
    return r is not None and r >= 0


def _olabel(a: dict) -> str:
    """Nombre del destino de un perfil para tablas y pies ("Sitio propuesto 1", "Norte (5 km)")."""
    return str(a.get("etiqueta") or RUMBO.get(a.get("rumbo"), "punto")).strip()


def _oname(a: dict) -> str:
    """Nombre del destino dentro de una frase ("el sitio propuesto 1", "el norte")."""
    return str(a.get("nombre") or _olabel(a).lower()).strip()


def _verdict_short(a: dict) -> str:
    v = str(a.get("veredicto", ""))
    return ("Libre" if v.startswith("LIBRE") else "Vista directa, Fresnel invadido" if v.startswith("LÍNEA")
            else "Obstruido" if v.startswith("OBSTRUIDO") else v)


# ─── Vista 3D (imágenes que dibuja el navegador con el mismo relieve del cálculo) ───────────

IMG3D = {"sat": ("la imagen satelital", "imagen satelital de la vista 3D © Esri, Maxar, Earthstar Geographics"),
         "map": ("el mapa de OpenStreetMap", ""),
         "rel": ("el relieve coloreado por altura", "")}


def _view3d(pl: dict) -> dict:
    v = pl.get("view3d")
    return v if isinstance(v, dict) else {}


def _img3d(v: dict) -> tuple:
    """(cómo se describe la imagen base, su crédito) según la que usó la vista 3D."""
    k = v.get("imagen")
    return IMG3D.get(k if isinstance(k, str) else "rel", IMG3D["rel"])


def _exag(v: dict, key: str = "exag") -> str:
    try:
        return f"{float(v.get(key)):g}"
    except (TypeError, ValueError):
        return "1.5" if key == "exag" else "3"


def view3d_section(B: "Blocks", pl: dict, site: str) -> None:
    """Sección «Vista 3D del terreno» con la vista general, si el navegador la mandó. site: 'gateway' / 'estación'."""
    v = _view3d(pl)
    img = _image(v.get("overview"), "la vista 3D")
    if not img:
        return
    base = _img3d(v)[0]
    art = "la" if site == "estación" else "el"
    B.h1("Vista 3D del terreno", new_page=True)
    B.image(img, CW, f"Relieve Copernicus GLO-30 con {base} y la mancha de cobertura (exageración vertical {_exag(v)}×; "
                     "la brújula marca el norte). Desde la antena salen las líneas de vista a cada perfil, en el color "
                     "del veredicto: verde, libre; amarillo, Fresnel invadido; rojo, obstruida (punteadas donde las tapa "
                     "el terreno). En amarillo, el corte del terreno; en café, el terreno que tapa la línea de vista.")
    B.p(f"La vista usa el mismo modelo de terreno que el cálculo y curva la Tierra con k = 4/3 vista desde {art} "
        f"{site}: una línea que choca con un cerro en la imagen es la misma obstrucción que muestra su perfil. La "
        "exageración vertical solo ayuda a leer el relieve; las cotas y distancias reales están en las tablas.", "note")


def view3d_profiles(B: "Blocks", pl: dict, items: list, caption, site: str) -> None:
    """Los perfiles vistos de lado en 3D, de dos en dos, en el mismo orden que sus gráficas 2D."""
    v = _view3d(pl)
    imgs = v.get("profiles")
    imgs = imgs[:len(items)] if isinstance(imgs, list) else []
    cells = [(_image(imgs[i] if i < len(imgs) else None, "un perfil en 3D"), caption(a)) for i, a in enumerate(items)]
    if not any(img for img, _ in cells):
        return
    art = "la" if site == "estación" else "el"
    base = _img3d(v)[0]
    B.h2("Los mismos perfiles en 3D")
    B.p(f"Cada perfil visto de lado sobre {base}, sin la mancha de cobertura y con exageración vertical "
        f"{_exag(v, 'exag_perfiles')}× para que se lea el relieve del trayecto; {art} {site} queda a la izquierda, como "
        "en la gráfica. Línea de vista en el color del veredicto, corte del terreno en amarillo, terreno que tapa la "
        "línea en café y la 1.ª zona de Fresnel en azul.", "note", keep=True)
    B.grid(cells)


def view3d_source(pl: dict) -> str:
    """Crédito de la imagen satelital para el párrafo de fuentes (vacío si la vista 3D no la usó)."""
    v = _view3d(pl)
    return _img3d(v)[1] if v.get("overview") else ""


# ─── Contenido ─────────────────────────────────────────────────────────────────

class Blocks(list):
    def title(self, text, subs): self.append({"t": "title", "text": text, "subs": subs})
    def h1(self, text, new_page=False): self.append({"t": "h1", "text": text, "new_page": new_page})
    def h2(self, text): self.append({"t": "h2", "text": text})
    def p(self, text, style="body", keep=False):  # keep: no separarlo de lo que sigue
        self.append({"t": "p", "text": text, "style": style, "keep": keep})
    def bullets(self, items, style="body"): self.append({"t": "bullets", "items": [i for i in items if i], "style": style})
    def kpis(self, items): self.append({"t": "kpis", "items": items})
    def verdict(self, label, text, level): self.append({"t": "verdict", "label": label, "text": text, "level": level})
    def kv(self, rows, key_w=1.75): self.append({"t": "kv", "rows": [r for r in rows if r], "widths": [key_w, CW - key_w]})
    def image(self, img, width_in, caption=None):
        if img:
            self.append({"t": "image", "data": img[0], "w": img[1], "h": img[2], "width_in": width_in, "caption": caption})

    def grid(self, cells):  # imágenes de 2 en 2: [(img o None, pie de imagen)]
        cells = [(img, cap) for img, cap in cells if img]
        if cells:
            self.append({"t": "grid", "cells": [{"data": i[0], "w": i[1], "h": i[2], "caption": c} for i, c in cells]})

    def table(self, head, rows, widths, swatch=None, dim=(), bold=(), align=None):
        scale = CW / sum(widths) if sum(widths) > CW else 1.0
        self.append({"t": "table", "head": head, "rows": rows, "widths": [w * scale for w in widths],
                     "swatch": swatch or {}, "dim": set(dim), "bold": set(bold), "align": align or [None] * len(widths)})


def _content(pl: dict, labels: dict) -> tuple[dict, Blocks]:
    res = pl.get("result")
    if not isinstance(res, dict):
        raise ReportError("Falta el resultado de cobertura; vuelve a calcularla.")
    p, s, st, tiers = res.get("params") or {}, res.get("site") or {}, res.get("stats") or {}, res.get("tiers") or []
    if not (p and s and st and tiers and "lat" in s and "lon" in s):
        raise ReportError("El resultado de cobertura está incompleto; vuelve a calcularla.")
    links = [a for a in (pl.get("links") or []) if isinstance(a, dict) and a.get("perdidas_db")][:MAX_LINKS]
    profiles = list(pl.get("profiles") or [])[:MAX_LINKS]
    search = pl.get("search") if isinstance(pl.get("search"), dict) and pl["search"].get("original") else None
    gw = pl.get("gateway") if isinstance(pl.get("gateway"), dict) else None
    eq = labels.get("equipo") or {}
    lab = lambda key, k: (labels.get(key) or {}).get(k, k)  # noqa: E731

    lat, lon = float(s["lat"]), float(s["lon"])
    oro = pl.get("orography") if isinstance(pl.get("orography"), dict) else {}
    oro_items = [a for a in (oro.get("items") or []) if isinstance(a, dict) and a.get("perdidas_db")
                 and isinstance(a.get("gateway"), dict) and isinstance(a.get("dispositivo"), dict)][:6]
    if oro_items and _dist_m(lat, lon, oro_items[0]["gateway"]["lat"], oro_items[0]["gateway"]["lon"]) > 40:
        oro_items = []  # perfiles de otro sitio: no corresponden a esta cobertura
    oro_profiles = list(pl.get("orography_profiles") or [])[:6]
    oro_lim = next((a for a in oro_items if a.get("tipo") == "limite"), None)  # punto más lejano con cobertura
    oro_pick = next((a for a in oro_items if a.get("tipo") == "elegido"), None)  # punto L elegido a mano en el mapa
    last, first = tiers[-1], tiers[0]
    env = p.get("env", "suburbano")
    now = datetime.now(MX_TZ)
    fecha = f"{now.day} de {MESES[now.month - 1]} de {now.year}, {now:%H:%M} h (hora del centro de México)"

    # qué es este sitio respecto a la búsqueda (punto indicado, alternativa N o ninguno)
    role = None
    if search:
        c = search["original"]
        if _dist_m(lat, lon, c["lat"], c["lon"]) < 40:
            role = ("original", None)
        for x in search.get("sitios") or []:
            if _dist_m(lat, lon, x["lat"], x["lon"]) < 40:
                role = ("alt", x)
    if gw:
        site_name = gw.get("site_name") or gw.get("name") or "Gateway"
        sub0 = f"Gateway {gw.get('name') or ''} · {gw.get('id') or ''}".strip(" ·")
        file_base = site_name
    elif role and role[0] == "alt":
        site_name = f"Sitio alternativo {role[1]['id']}"
        sub0 = f"Sitio alternativo {role[1]['id']} de la búsqueda alrededor de {search['centro']['lat']:.5f}, {search['centro']['lon']:.5f}"
        file_base = f"alternativa{role[1]['id']}_{lat:.5f}_{lon:.5f}"
    else:
        site_name = "Sitio propuesto"
        sub0 = "Sitio propuesto (coordenada indicada)"
        file_base = f"{lat:.5f}_{lon:.5f}"
    he = s.get("altura_efectiva_m") or {}
    meta = {"title": "Reporte ejecutivo de cobertura LoRaWAN", "site": site_name, "file_base": file_base,
            "subject": f"Cobertura LoRaWAN prevista en {lat:.6f}, {lon:.6f}"}

    B = Blocks()
    B.title("Reporte ejecutivo de cobertura LoRaWAN", [
        sub0,
        f"Coordenadas {lat:.6f}, {lon:.6f} · terreno {_n(s.get('elev_msnm'))} m s.n.m. · antena a {_n(s.get('h_gw_m'), 0)} m",
        f"Generado el {fecha}",
    ])

    # ── Resumen ejecutivo ──
    ref = REF_RADIUS_KM.get(env, 5.0)
    reach = float(last.get("alcance_tipico_km") or 0)
    ratio = reach / ref if ref else 0.0
    level = "ADECUADA" if ratio >= 0.9 else "ACEPTABLE" if ratio >= 0.6 else "LIMITADA"
    env_s = ENV_SHORT.get(env, env)
    vtext = {
        "ADECUADA": f"El alcance típico ({reach:.1f} km) cumple el radio de planeación de ~{ref:g} km por gateway "
                    f"para un entorno {env_s}.",
        "ACEPTABLE": f"El alcance típico ({reach:.1f} km) queda algo por debajo del radio de planeación de ~{ref:g} km "
                     f"por gateway para un entorno {env_s}: habrá zonas débiles.",
        "LIMITADA": f"El alcance típico ({reach:.1f} km) es apenas {ratio * 100:.0f} % del radio de planeación de "
                    f"~{ref:g} km por gateway para un entorno {env_s}.",
    }[level]
    B.h1("Resumen ejecutivo")
    B.verdict(f"COBERTURA {level}", vtext, level)
    B.kpis([
        (f"{_n(st.get('area_cubierta_km2'))} km²", f"con cobertura ({_n(st.get('area_cubierta_pct'))} % de "
                                                    f"{_n(st.get('area_analizada_km2'), 0)} km²)"),
        (f"{reach:.1f} km", f"alcance típico continuo ({last.get('sf_label')})"),
        (f"{_n(first.get('area_km2'))} km²", f"zona {str(first.get('name', '')).lower()} ({first.get('sf_label')})"),
        (f"{_n(st.get('area_con_linea_de_vista_pct'))} %", "del área con vista directa"),
    ])

    finds = [
        f"Cubriría **{_n(st.get('area_cubierta_km2'))} km²** ({_n(st.get('area_cubierta_pct'))} % de un círculo de "
        f"{p.get('radius_km', 0):g} km) para dispositivos {DEV_PHRASE.get(p.get('dev_loc'), '')} de "
        f"{p.get('dev_eirp_dbm', 0):g} dBm, ya con {p.get('fade_margin_db', 0):g} dB de margen de reserva.",
        f"Cobertura continua típica de **{reach:.1f} km** ({last.get('sf_label')}, la zona más amplia) y zonas "
        f"aisladas hasta {_n(last.get('alcance_max_km'))} km.",
    ]
    if len(tiers) > 1:
        finds.append(f"La zona {str(first.get('name', '')).lower()} ({first.get('sf_label')}: mayor tasa de datos y menor "
                     f"consumo de batería) abarca {_n(first.get('area_km2'))} km², con alcance típico de "
                     f"{_n(first.get('alcance_tipico_km'))} km.")
    pr = [r for r in (res.get("por_rumbo") or []) if r.get("rumbo") in RUMBO]
    if len(pr) >= 3:
        best = max(pr, key=lambda r: r["alcance_tipico_km"])
        w1, w2 = sorted(pr, key=lambda r: r["alcance_tipico_km"])[:2]
        finds.append(f"Mejor alcance hacia el **{RUMBO[best['rumbo']]}** ({_n(best['alcance_tipico_km'])} km típicos); "
                     f"más limitado hacia el {RUMBO[w1['rumbo']]} y el {RUMBO[w2['rumbo']]} "
                     f"({_n(w1['alcance_tipico_km'])} y {_n(w2['alcance_tipico_km'])} km).")
    los = float(st.get("area_con_linea_de_vista_pct") or 0)
    rel = (f"El relieve bloquea la vista directa en casi toda la zona: solo {los:.1f} % del área la tiene despejada."
           if los < 5 else
           f"Vista directa despejada en {los:.1f} % del área; el resto depende de la difracción sobre el terreno."
           if los < 20 else f"Buena visibilidad: {los:.1f} % del área tiene vista directa despejada.")
    if he:
        rel += (f" Altura efectiva media de la antena: {_n(he.get('media'), 0)} m sobre el terreno promedio "
                f"({_n(he.get('min'), 0)}–{_n(he.get('max'), 0)} m según la dirección).")
    finds.append(rel)
    if oro_items:
        vis = [_oname(a) for a in oro_items if _los(a)]
        blk = [_oname(a) for a in oro_items if not _los(a)]
        txt = ("Perfiles del terreno: "
               + ("vista directa hacia todos los puntos analizados" if not blk else
                  "el relieve obstruye la vista directa hacia todos los puntos analizados" if not vis else
                  f"vista directa hacia {_y(vis)}; obstruida hacia {_y(blk)}") + ".")
        if oro_lim:
            lim = res.get("limite_cobertura") or {}
            txt += (f" La cobertura continua llega hasta {_n(oro_lim.get('distancia_km'), 1)} km al "
                    f"{RUMBO.get(oro_lim.get('rumbo'), '')}" + (" (borde del radio analizado)" if lim.get("borde_del_analisis")
                                                                else "")
                    + f", con {_n(oro_lim.get('rssi_previsto_dbm'))} dBm ({_sf(oro_lim.get('mejor_sf'))}) en ese límite.")
        finds.append(txt)
    if links:
        ok = [a for a in links if a.get("mejor_sf")]
        parts = [f"punto {i}: {_sf(a.get('mejor_sf'))} ({_n(a.get('rssi_previsto_dbm'))} dBm)"
                 for i, a in enumerate(links, 1)]
        finds.append(f"Enlaces analizados: {len(ok)} de {len(links)} con cobertura — " + "; ".join(parts) + ".")
    if search:
        finds.append(f"Búsqueda de sitio en {search.get('radio_busqueda_km', 0):g} km: {search.get('conclusion', '')}")
    B.h2("Hallazgos clave")
    B.bullets(finds)

    recs = []
    if search and search.get("sitios"):
        b = search["sitios"][0]
        gp = b.get("ganancia_pct")
        if role and role[0] == "alt" and role[1].get("id") == 1:
            recs.append(f"Este es el mejor sitio encontrado en {search['radio_busqueda_km']:g} km alrededor del punto "
                        "indicado" + (f" ({gp:+.0f} % de área frente a él)" if gp is not None else "")
                        + ". Confirmar en sitio energía, acceso, estructura para el mástil y permiso del propietario.")
        elif gp is None or gp >= 10:
            recs.append(f"Evaluar el **sitio alternativo 1** ({b['lat']:.5f}, {b['lon']:.5f}; {b['dist_m']} m al "
                        f"{RUMBO.get(b.get('rumbo'), b.get('rumbo'))}): cubriría {_n(b['area_km2'])} km²"
                        + (f" ({gp:+.0f} % frente al punto indicado)." if gp is not None else "."))
        else:
            recs.append("La búsqueda no encontró un sitio cercano claramente mejor: conviene ganar altura (mástil más alto "
                        "o un edificio más alto) en el mismo punto.")
    elif level != "ADECUADA":
        recs.append("Buscar un punto más alto en las inmediaciones o subir la antena; la búsqueda automática de sitios "
                    "del módulo propone alternativas con calles cercanas.")
    else:
        recs.append("El sitio es adecuado para el entorno: se puede avanzar con la instalación después de validarlo en campo.")
    blocked = [(i, a) for i, a in enumerate(links, 1) if not a.get("mejor_sf")][:3]
    for i, a in blocked:
        m = a.get("mastil_para_linea_vista_m")
        recs.append(f"Para cubrir el punto {i} desde aquí, la antena tendría que estar a ~{_n(m, 0)} m sobre el terreno "
                    "para tener vista directa." if m is not None and m <= 60 else
                    f"El punto {i} no se cubre desde este sitio ni con un mástil razonable: requiere otro gateway o un "
                    "sitio con vista hacia él.")
    B.h2("Recomendación")
    B.bullets(recs)
    B.h2("Próximos pasos")
    B.bullets([
        "Visita técnica al sitio: energía, acceso, estructura para el mástil y permiso del propietario.",
        "Prueba de campo con un dispositivo LoRaWAN en los puntos críticos; con el RSSI y SNR medidos en ChirpStack, "
        "ajustar entorno y margen del modelo antes de dimensionar más gateways.",
    ])

    # ── Mapa y zonas ──
    B.h1("Mapa de cobertura", new_page=True)
    img = _image(pl.get("map_jpeg"), "el mapa")
    zonas = ", ".join(f"{t.get('name')} {t.get('sf_label')}" for t in tiers)
    cap = (f"Cobertura prevista del enlace de subida (dispositivo → gateway) con el terreno real. Zonas: {zonas}. "
           "Punto morado: sitio calculado"
           + ("; círculos numerados: puntos de enlace analizados" if links else "")
           + ("; líneas delgadas: perfiles del terreno" + ("; L: límite de la cobertura" if oro_lim else
                                                            "; L: punto elegido" if oro_pick else "")
              if oro_items else "")
           + ("; marcadores O, 1, 2, 3: punto indicado y sitios propuestos" if search else "") + ".")
    if pl.get("map_recorte"):
        cap += (" El mapa se encuadra en la mancha principal: algunas zonas aisladas y lejanas quedan fuera del recuadro "
                "(ver «Alcance máx.» en la tabla).")
    if not pl.get("basemap", True):
        cap += " No se pudo cargar el mapa base: solo se ve la cobertura."
    if img:
        B.image(img, CW, cap)
    else:
        B.p("No se incluyó la imagen del mapa.", "note")

    B.h2("Zonas de cobertura por factor de dispersión")
    rows, sw = [], {}
    for i, t in enumerate(tiers):
        sw[i] = str(t.get("color", "#888888")).lstrip("#")
        rows.append(["", str(t.get("name")), f"{t.get('sf_label')}" + (f" · {t['dr']}" if t.get("dr") else ""),
                     _n(t.get("sens_dbm")), _n(t.get("perdida_max_db")), _n(t.get("area_km2")),
                     _n(t.get("alcance_tipico_km"), 2), _n(t.get("alcance_max_km"), 2), _n(t.get("alcance_sin_terreno_km"), 2)])
    B.table(["", "Zona", "SF · DR", "Sensibilidad (dBm)", "Pérdida máx. (dB)", "Área (km²)", "Alcance típico (km)",
             "Alcance máx. (km)", "Sin terreno (km)"], rows, [0.22, 0.8, 0.95, 0.85, 0.8, 0.7, 0.85, 0.8, 0.8],
            swatch=sw, align=[None, None, None, "c", "c", "c", "c", "c", "c"])
    B.p("Alcance típico: mediana, entre todas las direcciones, de la distancia con cobertura continua desde el gateway. "
        "Alcance máximo: incluye zonas aisladas (laderas con vista directa). Sin terreno: lo que daría el mismo "
        "presupuesto sobre terreno plano.", "note")

    def alcance_por_rumbo():
        B.h2(f"Alcance por dirección ({last.get('sf_label')})")
        bi = max(range(len(pr)), key=lambda i: pr[i]["alcance_tipico_km"])
        B.table(["Rumbo", "Alcance típico (km)", "Alcance máx. (km)", "Área con cobertura (km²)"],
                [[f"{r['rumbo']} — {RUMBO[r['rumbo']]}", _n(r["alcance_tipico_km"], 2), _n(r["alcance_max_km"], 2),
                  _n(r["area_km2"], 2)] for r in pr], [1.9, 1.65, 1.65, 1.7], bold={bi}, align=[None, "c", "c", "c"])

    if pr and not oro_items:
        alcance_por_rumbo()

    view3d_section(B, pl, "gateway")

    # ── Sitios propuestos (búsqueda del mejor sitio cercano) ──
    if search:
        B.h1("Sitios propuestos", new_page=True)
        B.p(f"**{search.get('conclusion', '')}**", keep=True)
        simg = _image(pl.get("search_map_jpeg"), "el mapa de la búsqueda")
        verified = (search.get("calles") or {}).get("verificado")
        B.image(simg, CW * 0.9,
                f"Zona de búsqueda: círculo de {search.get('radio_busqueda_km', 0):g} km alrededor del punto indicado. "
                "Cada punto es un candidato evaluado con el mismo equipo; el color indica el área que cubriría (azul: "
                "menos, amarillo: más)" + ("; los pálidos no tienen calles con casas cerca" if verified else "")
                + ". O = punto indicado; 1, 2, 3 = sitios propuestos" + ("; R = referencia" if search.get("referencia")
                                                                           else "") + ".")
        o = search["original"]
        srows, badge = [], {}
        entries = [("O", o)] + [(str(x["id"]), x) for x in search.get("sitios") or []]
        if search.get("referencia"):
            entries.append(("R", search["referencia"]))
        calles = lambda x: "sin verificar" if x.get("calles_cerca") is None else ("sí" if x["calles_cerca"] else "no")  # noqa: E731
        for i, (k, x) in enumerate(entries):
            gain = "—" if k == "O" else ("n/d" if x.get("ganancia_pct") is None else f"{x['ganancia_pct']:+.0f} %")
            where = "punto indicado" if k == "O" else f"{x['dist_m']} m al {x.get('rumbo') or ''}"
            srows.append([k, f"{x['lat']:.5f}, {x['lon']:.5f}", where, _n(x.get("elev_msnm"), 0), _n(x.get("area_km2")),
                          gain, _n(x.get("alcance_tipico_km"), 2), _n(x.get("vista_directa_pct")), calles(x)])
            if k == "1":
                badge[i] = True
        B.table(["", "Coordenadas", "Ubicación", "Terreno (m)", "Área (km²)", "vs. punto", "Alcance típ. (km)",
                 "Vista directa (%)", "Calles ≤150 m"], srows, [0.3, 1.35, 1.0, 0.65, 0.65, 0.65, 0.75, 0.7, 0.75],
                bold=set(badge), align=[None, None, None, "c", "c", "c", "c", "c", "c"])
        B.p(f"Áreas dentro de la misma zona de interés: círculo de {search.get('zona_km', 0):g} km alrededor del punto "
            f"indicado ({_n(search.get('zona_km2'))} km²). O = punto indicado; R = lo mejor que permite el relieve "
            "aunque no tenga calles cerca (solo como referencia). Cifras de la búsqueda (resolución media): el "
            "cálculo completo de cada sitio puede variar unos puntos porcentuales.", "note")
        det = []
        for k, x in entries[1:]:
            pi = x.get("punto_indicado")
            cov_pt = ("" if not pi else
                      f"; al punto indicado llegaría con {_sf(pi.get('mejor_sf'))} ({_n(pi.get('rssi_dbm'))} dBm)")
            det.append(f"Sitio {k}: altura efectiva {_n(x.get('altura_efectiva_m'), 0)} m, alcance máximo "
                       f"{_n(x.get('alcance_max_km'))} km{cov_pt}. [Ver en Google Maps]({x['maps_url']})")
        B.bullets(det, "note")
        for n_ in search.get("notas") or []:
            B.p(f"Aviso: {n_}", "note")
        sp_ = search.get("params") or {}
        if any(k in p and sp_[k] != p[k] for k in sp_):
            B.p("Aviso: la búsqueda se hizo con parámetros distintos a los de esta cobertura (antena, dispositivo o "
                "entorno); repítela para comparar en igualdad de condiciones.", "note")

    # ── Perfiles del terreno (orografía) ──
    if oro_items:
        tipos = {a.get("tipo") for a in oro_items}
        to_sites = bool(tipos & {"propuesto", "indicado"})
        B.h1("Perfiles del terreno hacia los sitios propuestos" if to_sites else "Orografía alrededor del sitio",
             new_page=True)
        hacia = ("los sitios propuestos por la búsqueda" if "propuesto" in tipos else
                 "el punto indicado y los otros sitios propuestos" if to_sites else
                 f"los cuatro puntos cardinales a {float(oro.get('dist_km') or 0):g} km ({oro.get('criterio') or ''})"
                 if "cardinal" in tipos else "los puntos elegidos")
        if oro_lim:
            hacia += (f" y hacia el límite de la cobertura: el punto más lejano con cobertura continua "
                      f"({_n(oro_lim.get('distancia_km'), 1)} km al {RUMBO.get(oro_lim.get('rumbo'), '')})")
        elif oro_pick and tipos != {"elegido"}:
            hacia += (f" y hacia el punto elegido en el mapa (L, {_n(oro_pick.get('distancia_km'), 1)} km al "
                      f"{RUMBO.get(oro_pick.get('rumbo'), '')})")
        B.p(f"Perfiles del terreno desde el sitio calculado hacia {hacia}. Cada uno muestra el relieve con la curvatura "
            f"terrestre (k = 4/3), la línea de vista desde la antena ({_n(p.get('h_gw'), 0)} m) hasta un dispositivo a "
            f"{_n(p.get('h_dev'), 1)} m y la zona de Fresnel.", "note", keep=True)
        orows = []
        for a in oro_items:
            rv, dv = a.get("relieve") or {}, a.get("dispositivo") or {}
            d_ = rv.get("desnivel_max_m")
            orows.append([
                _olabel(a), f"{float(dv.get('lat', 0)):.5f}, {float(dv.get('lon', 0)):.5f}",
                f"{_n(a.get('distancia_km'), 2)} km · {a.get('rumbo') or ''}",
                f"{_n(rv.get('cota_sitio_msnm'), 0)} / {_n(rv.get('cota_extremo_msnm'), 0)}",
                f"{_n(rv.get('cota_max_msnm'), 0)} a {_n(rv.get('cota_max_a_km'), 1)} km"
                + (f" ({d_:+.0f} m)" if d_ is not None else ""),
                _verdict_short(a), f"{_n(a.get('rssi_previsto_dbm'))} dBm · {_sf(a.get('mejor_sf'))}",
                _mast(a.get("mastil_para_linea_vista_m"))])
        B.table(["Perfil", "Destino (lat, lon)", "Distancia · rumbo", "Cotas sitio / destino (m)",
                 "Cota máx. del trayecto (vs. sitio)", "Línea de vista", "Potencia prevista", "Antena p/ vista directa"],
                orows, [1.0, 1.1, 0.75, 0.8, 1.05, 0.85, 0.8, 0.55],
                align=[None, None, "c", "c", "c", None, "c", "c"])
        def oro_cap(a):
            return (f"{_olabel(a)} · {_n(a.get('distancia_km'), 2)} km al {RUMBO.get(a.get('rumbo'), '')} · "
                    f"{_verdict_short(a).lower()} · {_n(a.get('rssi_previsto_dbm'))} dBm ({_sf(a.get('mejor_sf'))})")
        B.grid([(_image(oro_profiles[i] if i < len(oro_profiles) else None, "un perfil del terreno"), oro_cap(a))
                for i, a in enumerate(oro_items)])
        obs = []
        for a in oro_items:
            ob = a.get("obstaculo")
            if ob:
                rel_ = (f"sobresale {_n(-ob['despeje_linea_vista_m'])} m sobre la línea de vista"
                        if ob["despeje_linea_vista_m"] < 0 else
                        f"queda {_n(ob['despeje_linea_vista_m'])} m debajo de la línea de vista, dentro de la zona de Fresnel")
                obs.append(f"**{_olabel(a)}:** obstáculo a {_n(ob['dist_desde_gateway_m'] / 1000, 2)} km del sitio "
                           f"(cota {_n(ob['cota_terreno_msnm'], 0)} m) que {rel_}.")
            else:
                obs.append(f"**{_olabel(a)}:** trayecto despejado (libra el 60 % de la zona de Fresnel).")
        B.bullets(obs, "note")
        view3d_profiles(B, pl, oro_items, oro_cap, "gateway")
        if pr:
            alcance_por_rumbo()

    # ── Enlaces analizados ──
    if links:
        B.h1("Enlaces analizados")
        B.p("Cada enlace se calcula del gateway al punto marcado (enlace de subida), con el perfil real del terreno.", "note",
            keep=True)
        for i, a in enumerate(links, 1):
            dv, g_ = a.get("dispositivo") or {}, a.get("gateway") or {}
            pdb = a.get("perdidas_db") or {}
            B.h2(f"Enlace {i}: punto {float(dv.get('lat', 0)):.5f}, {float(dv.get('lon', 0)):.5f}")
            ob = a.get("obstaculo")
            if ob:
                rel_ = (f"sobresale {_n(-ob['despeje_linea_vista_m'])} m sobre la línea de vista"
                        if ob["despeje_linea_vista_m"] < 0 else
                        f"queda {_n(ob['despeje_linea_vista_m'])} m debajo de la línea de vista")
                obs = (f"A {_n(ob['dist_desde_gateway_m'] / 1000, 2)} km del gateway (cota {_n(ob['cota_terreno_msnm'])} m): "
                       f"{rel_}; le faltan {_n(ob['falta_para_60pct_fresnel_m'])} m para despejar el 60 % de Fresnel.")
            else:
                obs = "Ninguno relevante (el trayecto despeja el 60 % de la zona de Fresnel)."
            rb = a.get("rumbo_deg")
            B.kv([
                ("Veredicto", str(a.get("veredicto", ""))),
                ("Distancia y rumbo", f"{_n(a.get('distancia_km'), 3)} km · {_n(rb, 0)}°"
                                      + (f" ({_compass(float(rb))})" if rb is not None else "")),
                ("Potencia prevista", f"{_n(a.get('rssi_previsto_dbm'))} dBm → {_sf(a.get('mejor_sf'), a.get('mejor_dr'))}"),
                ("Solo terreno (optimista)", f"{_n(a.get('rssi_solo_terreno_dbm'))} dBm → {_sf(a.get('mejor_sf_solo_terreno'))}"),
                ("Obstáculo dominante", obs),
                ("Antena para línea de vista", f"{_mast(a.get('mastil_para_linea_vista_m'))} · para 60 % de Fresnel: "
                                               f"{_mast(a.get('mastil_para_60pct_fresnel_m'))}"),
                ("Modelo aplicado", str(pdb.get("modelo_aplicado", ""))),
                ("Extremos", f"Gateway: terreno {_n(g_.get('elev_msnm'))} m + {_n(g_.get('h_m'), 1)} m (altura efectiva "
                             f"{_n(g_.get('altura_efectiva_m'))} m) · dispositivo: terreno {_n(dv.get('elev_msnm'))} m + "
                             f"{_n(dv.get('h_m'), 1)} m"),
            ])
            prof = _image(profiles[i - 1] if i - 1 < len(profiles) else None, "un perfil")
            B.image(prof, 5.6, "Perfil con curvatura terrestre (k = 4/3), en m s.n.m.: terreno (café), línea de "
                                        "vista (color del veredicto), 60 % de Fresnel (morado) y 1.ª zona de Fresnel (azul).")
            lrows = [["Espacio libre", _n(pdb.get("espacio_libre"))],
                     ["Difracción del terreno (filo de cuchillo)", _n(pdb.get("difraccion"))]]
            if pdb.get("rama_sin_vista") is not None:
                lrows.append([f"Okumura-Hata {(a.get('params') or {}).get('env', '')} + exceso de difracción "
                              f"({_n(pdb.get('exceso_difraccion'))})", _n(pdb.get("rama_sin_vista"))])
            if pdb.get("rama_vista_directa") is not None and pdb.get("rama_sin_vista") is not None:
                lrows.append([f"Vista directa: espacio libre + difracción + entorno ({_n(pdb.get('entorno_dispositivo'), 0)})",
                              _n(pdb.get("rama_vista_directa"))])
            lrows.append(["Total aplicado", _n(pdb.get("total_trayecto"))])
            lrows.append(["Ubicación del dispositivo (aparte)", _n(pdb.get("ubicacion_dispositivo"), 0)])
            B.table(["Pérdidas del trayecto", "dB"], lrows, [5.4, 1.5], bold={len(lrows) - 2}, align=[None, "c"])
            mg = a.get("margenes") or []
            B.table(["SF · DR", "Sensibilidad (dBm)", "Margen (dB, ya con reserva)"],
                    [[f"SF{m['sf']}" + (f" · {m['dr']}" if m.get("dr") else "") + ("" if m.get("permitido") else " (no en subida)"),
                      _n(m.get("sens_dbm")), f"{m['margen_db']:+.1f}"] for m in mg],
                    [2.6, 2.1, 2.2], dim={j for j, m in enumerate(mg) if not m.get("permitido")}, align=[None, "c", "c"])

    # ── Datos del sitio y del equipo ──
    B.h1("Datos del sitio y del equipo")
    site_rows = [("Coordenadas", f"{lat:.6f}, {lon:.6f}")]
    if gw:
        site_rows.append(("Gateway", f"{gw.get('name') or ''} · {gw.get('id') or ''}"))
        if gw.get("site_name"):
            site_rows.append(("Sitio", str(gw["site_name"])))
        if gw.get("address"):
            site_rows.append(("Dirección", str(gw["address"])))
    site_rows += [
        ("Terreno (superficie)", f"{_n(s.get('elev_msnm'))} m s.n.m."),
        ("Altura de antena", f"{_n(s.get('h_gw_m'), 1)} m"),
        ("Altura efectiva", f"{_n(he.get('media'))} m (de {_n(he.get('min'))} a {_n(he.get('max'))} m según la dirección)"),
        ("Radio analizado", f"{p.get('radius_km', 0):g} km · {st.get('radiales')} radiales · muestra cada {_n(st.get('paso_m'))} m"),
    ]
    B.h2("Sitio")
    B.kv(site_rows)
    B.h2("Equipo y parámetros")
    B.kv([
        ("Gateway", f"{eq.get('gateway', 'Kerlink exterior')} · usada: {_n(p.get('sens_sf12_dbm'))} dBm a SF12"),
        ("Antena", f"{eq.get('antena', '')} · usada: {_n(p.get('g_gw_dbi'))} dBi"),
        ("Cable", f"{eq.get('cable', '')} · usado: {_n(p.get('l_cable_db'))} dB"),
        ("Frecuencia y plan", f"{_n(p.get('freq_mhz'), 0)} MHz · {lab('regiones', p.get('region'))}"),
        ("Dispositivo", f"PIRE {_n(p.get('dev_eirp_dbm'))} dBm · a {_n(p.get('h_dev'))} m · "
                        f"{lab('ubicaciones', p.get('dev_loc'))}"),
        ("Entorno", str(lab("entornos", env))),
        ("Margen de reserva", f"{_n(p.get('fade_margin_db'))} dB"),
    ])

    lb = res.get("link_budget") or {}
    if lb.get("por_sf"):
        B.h2("Presupuesto de enlace (subida: dispositivo → gateway)")
        B.p(f"PIRE del dispositivo {_n(lb.get('pire_dispositivo_dbm'))} dBm + antena del gateway "
            f"{_n(lb.get('ganancia_antena_gw_dbi'))} dBi − cable {_n(lb.get('perdida_cable_db'))} dB − ubicación "
            f"{_n(lb.get('perdida_ubicacion_db'))} dB − reserva {_n(lb.get('margen_reserva_db'))} dB − sensibilidad = "
            "pérdida de trayecto máxima.", "note", keep=True)
        rows_ = lb["por_sf"]
        B.table(["SF · DR", "SNR mínimo (dB)", "Sensibilidad (dBm)", "Pérdida máx. (dB)"],
                [[f"SF{r['sf']}" + (f" · {r['dr']}" if r.get("dr") else "") + ("" if r.get("permitido") else " (no en subida)"),
                  _n(r.get("snr_min_db")), _n(r.get("sens_dbm")), _n(r.get("perdida_max_db"))] for r in rows_],
                [2.4, 1.5, 1.5, 1.5], dim={j for j, r in enumerate(rows_) if not r.get("permitido")},
                align=[None, "c", "c", "c"])

    # ── Metodología ──
    B.h1("Metodología y supuestos")
    B.bullets(list(res.get("supuestos") or []) + [
        "Calificación del sitio: alcance típico frente al radio de planeación por gateway (urbano 2 km, suburbano 5 km, "
        "rural 12 km): 90 % o más, adecuada; 60–90 %, aceptable; menos de 60 %, limitada.",
        "Orografía: perfil del modelo de terreno (muestra cada ~15 m) desde el sitio hacia el norte, este, sur y oeste, "
        "con curvatura k = 4/3; la potencia prevista de cada extremo usa el mismo modelo de enlace que el mapa."
        if oro_items else None,
    ], "note")
    if search:
        B.h2("Búsqueda de sitios")
        B.bullets(search.get("metodo") or [], "note")
    B.h2("Detalles técnicos del cálculo")
    dem = res.get("dem") or {}
    tech = [
        ("Modelo", str(res.get("version", ""))),
        ("Resolución", f"{st.get('radiales')} radiales · muestra cada {_n(st.get('paso_m'))} m · píxel de "
                       f"{_n(st.get('pixel_m'))} m"),
        ("Terreno", ", ".join(dem.get("teselas") or []) or "—"),
        ("Tiempo de cálculo", f"{_n(res.get('segundos'))} s" + (" (resultado guardado)" if res.get("cache") else "")),
    ]
    if search:
        tech.append(("Búsqueda", f"{search.get('candidatos_evaluados')} puntos evaluados · malla de "
                                 f"{search.get('malla_m')} m · {_n(search.get('segundos'))} s"))
    B.kv(tech)
    src3d = view3d_source(pl)
    B.p("Fuentes: terreno Copernicus DEM GLO-30 (© DLR / Airbus, distribuido por la ESA); mapa base y calles © "
        "OpenStreetMap contributors" + (f"; {src3d}" if src3d else "") + ". Es una predicción: valídala con "
        "mediciones reales antes de comprometer cobertura con un cliente.", "note")
    return meta, B


# ─── Word ──────────────────────────────────────────────────────────────────────

def _render_docx(meta: dict, blocks: Blocks) -> bytes:
    from docx import Document
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Inches(8.5), Inches(11)
    sec.left_margin = sec.right_margin = Inches(MARGIN_IN)
    sec.top_margin = sec.bottom_margin = Inches(0.75)
    sec.header_distance = sec.footer_distance = Inches(0.35)

    def rgb(h):
        return RGBColor.from_string(h)

    def style_font(st, name, size, bold=None, color=None):
        st.font.name = name
        st.font.size = Pt(size)
        if bold is not None:
            st.font.bold = bold
        if color:
            st.font.color.rgb = rgb(color)
        rf = st.element.get_or_add_rPr().find(qn("w:rFonts"))
        for a in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
            rf.set(qn(a), name)
        for a in ("w:asciiTheme", "w:hAnsiTheme", "w:cstheme", "w:eastAsiaTheme"):
            rf.attrib.pop(qn(a), None)

    normal = doc.styles["Normal"]
    style_font(normal, "Calibri", 10.5, color=INK)
    normal.paragraph_format.space_after = Pt(4)
    normal.paragraph_format.line_spacing = 1.08
    for name, size, color, before, after in (("Heading 1", 15, BRAND, 16, 6), ("Heading 2", 12, INK, 12, 4)):
        st = doc.styles[name]
        style_font(st, "Calibri", size, bold=True, color=color)
        st.font.italic = False
        pf = st.paragraph_format
        pf.space_before, pf.space_after, pf.keep_with_next = Pt(before), Pt(after), True
    lb = doc.styles["List Bullet"]
    lb.paragraph_format.space_after = Pt(3)

    P_AFTER_PBDR = ("w:shd", "w:tabs", "w:suppressAutoHyphens", "w:kinsoku", "w:wordWrap", "w:overflowPunct",
                    "w:topLinePunct", "w:autoSpaceDE", "w:autoSpaceDN", "w:bidi", "w:adjustRightInd", "w:snapToGrid",
                    "w:spacing", "w:ind", "w:contextualSpacing", "w:mirrorIndents", "w:suppressOverlap", "w:jc",
                    "w:textDirection", "w:textAlignment", "w:textboxTightWrap", "w:outlineLvl", "w:divId",
                    "w:cnfStyle", "w:rPr", "w:sectPr", "w:pPrChange")
    TC_AFTER_SHD = ("w:noWrap", "w:tcMar", "w:textDirection", "w:tcFitText", "w:vAlign", "w:hideMark", "w:headers",
                    "w:cellIns", "w:cellDel", "w:cellMerge", "w:tcPrChange")
    TBL_AFTER_BORDERS = ("w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook", "w:tblCaption", "w:tblDescription",
                         "w:tblPrChange")

    def border_el(tag, specs):
        el = OxmlElement(tag)
        for side, (val, sz, color) in specs.items():
            b = OxmlElement(f"w:{side}")
            b.set(qn("w:val"), val)
            b.set(qn("w:sz"), str(sz))
            b.set(qn("w:space"), "0")
            b.set(qn("w:color"), color)
            el.append(b)
        return el

    def shade(cell, fill):
        tcPr = cell._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), fill)
        tcPr.insert_element_before(shd, *TC_AFTER_SHD)

    def cell_borders(cell, specs):
        cell._tc.get_or_add_tcPr().insert_element_before(border_el("w:tcBorders", specs), "w:shd", *TC_AFTER_SHD)

    def add_runs(par, text, size=None, color=None, bold=False, italic=False):
        for kind, t, url in _segments(text):
            if kind == "a":
                r_id = par.part.relate_to(url, RT.HYPERLINK, is_external=True)
                h = OxmlElement("w:hyperlink")
                h.set(qn("r:id"), r_id)
                r = OxmlElement("w:r")
                rpr = OxmlElement("w:rPr")
                c = OxmlElement("w:color")
                c.set(qn("w:val"), LINK)
                u = OxmlElement("w:u")
                u.set(qn("w:val"), "single")
                rpr.append(c)
                if size:
                    sz = OxmlElement("w:sz")
                    sz.set(qn("w:val"), str(int(size * 2)))
                    rpr.append(sz)
                rpr.append(u)
                r.append(rpr)
                wt = OxmlElement("w:t")
                wt.text = t
                wt.set(qn("xml:space"), "preserve")
                r.append(wt)
                h.append(r)
                par._p.append(h)
                continue
            run = par.add_run(t)
            run.bold = bold or kind == "b"
            run.italic = italic or None
            if size:
                run.font.size = Pt(size)
            if color:
                run.font.color.rgb = rgb(color)

    def tight(par, after=0):
        par.paragraph_format.space_before = Pt(0)
        par.paragraph_format.space_after = Pt(after)

    def new_table(n_rows, widths, borders=True):
        t = doc.add_table(rows=n_rows, cols=len(widths))
        t.alignment = WD_TABLE_ALIGNMENT.LEFT
        t.autofit = False  # <w:tblLayout w:type="fixed"/>
        tblPr = t._tbl.tblPr
        if borders:
            ln = ("single", 4, LINE)
            tblPr.insert_element_before(border_el("w:tblBorders", {s_: ln for s_ in (
                "top", "left", "bottom", "right", "insideH", "insideV")}), *TBL_AFTER_BORDERS)
        mar = OxmlElement("w:tblCellMar")
        for side, v in (("top", 35), ("left", 90), ("bottom", 35), ("right", 90)):
            e = OxmlElement(f"w:{side}")
            e.set(qn("w:w"), str(v))
            e.set(qn("w:type"), "dxa")
            mar.append(e)
        tblPr.insert_element_before(mar, "w:tblLook", "w:tblCaption", "w:tblDescription", "w:tblPrChange")
        tblW = tblPr.find(qn("w:tblW"))  # ancho total explícito (python-docx lo deja en "auto")
        if tblW is not None:
            tblW.set(qn("w:type"), "dxa")
            tblW.set(qn("w:w"), str(sum(int(round(w * 1440)) for w in widths)))
        for i, w in enumerate(widths):
            t.columns[i].width = Inches(w)
        for row in t.rows:
            trPr = row._tr.get_or_add_trPr()
            trPr.append(OxmlElement("w:cantSplit"))
            for i, cell in enumerate(row.cells):
                cell.width = Inches(widths[i])
        return t

    def put(cell, text, size=9, bold=False, color=INK, align=None, fill=None):
        if fill:
            shade(cell, fill)
        par = cell.paragraphs[0]
        tight(par)
        add_runs(par, text, size=size, color=color, bold=bold)
        if align == "c":
            par.alignment = WD_ALIGN_PARAGRAPH.CENTER
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER

    def keep_rows(tb):
        """Tablas cortas en una sola página: "conservar con el siguiente" en todas las filas menos la última."""
        if len(tb.rows) <= KEEP_ROWS:
            for row in tb.rows[:-1]:
                for cell in row.cells:
                    for par in cell.paragraphs:
                        par.paragraph_format.keep_with_next = True

    first_h1 = True
    for b in blocks:
        t = b["t"]
        if t == "title":
            par = doc.add_paragraph()
            tight(par, 4)
            add_runs(par, b["text"], size=22, color=BRAND, bold=True)
            for i, line in enumerate(b["subs"]):
                sp = doc.add_paragraph()
                tight(sp, 1)
                add_runs(sp, line, size=9.5, color=MUTED, bold=(i == 0))
            rule = doc.add_paragraph()
            tight(rule, 6)
            rule._p.get_or_add_pPr().insert_element_before(border_el("w:pBdr", {"bottom": ("single", 8, LINE)}),
                                                           *P_AFTER_PBDR)
        elif t == "h1":
            par = doc.add_heading(level=1)
            add_runs(par, b["text"])
            if b.get("new_page") and not first_h1:
                par.paragraph_format.page_break_before = True
            first_h1 = False
        elif t == "h2":
            add_runs(doc.add_heading(level=2), b["text"])
        elif t == "p":
            par = doc.add_paragraph()
            note = b["style"] == "note"
            add_runs(par, b["text"], size=9 if note else None, color=MUTED if note else None)
            if b.get("keep"):
                par.paragraph_format.keep_with_next = True
        elif t == "bullets":
            note = b["style"] == "note"
            for item in b["items"]:
                par = doc.add_paragraph(style="List Bullet")
                add_runs(par, item, size=9 if note else None, color=MUTED if note else None)
        elif t == "verdict":
            fg, bg = LEVELS[b["level"]]
            tb = new_table(1, [CW], borders=False)
            cell = tb.cell(0, 0)
            shade(cell, bg)
            cell_borders(cell, {"left": ("single", 36, fg)})
            par = cell.paragraphs[0]
            tight(par, 2)
            add_runs(par, b["label"], size=12, color=fg, bold=True)
            p2 = cell.add_paragraph()
            tight(p2, 2)
            add_runs(p2, b["text"], size=10.5)
            doc.add_paragraph().paragraph_format.space_after = Pt(2)
        elif t == "kpis":
            n = len(b["items"])
            tb = new_table(1, [CW / n] * n)
            for i, (val, label) in enumerate(b["items"]):
                cell = tb.cell(0, i)
                shade(cell, SOFT_BG)
                pv = cell.paragraphs[0]
                tight(pv, 1)
                pv.alignment = WD_ALIGN_PARAGRAPH.CENTER
                add_runs(pv, val, size=17, color=BRAND, bold=True)
                pl_ = cell.add_paragraph()
                tight(pl_, 3)
                pl_.alignment = WD_ALIGN_PARAGRAPH.CENTER
                add_runs(pl_, label, size=8.5, color=MUTED)
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            doc.add_paragraph().paragraph_format.space_after = Pt(2)
        elif t == "kv":
            tb = new_table(len(b["rows"]), b["widths"])
            for i, (k, v) in enumerate(b["rows"]):
                put(tb.cell(i, 0), k, bold=True, fill=SOFT_BG)
                put(tb.cell(i, 1), v)
            keep_rows(tb)
            doc.add_paragraph().paragraph_format.space_after = Pt(2)
        elif t == "table":
            head, rows, widths = b["head"], b["rows"], b["widths"]
            tb = new_table(len(rows) + (1 if head else 0), widths)
            r0 = 0
            if head:
                tb.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
                for i, h in enumerate(head):
                    put(tb.cell(0, i), h, size=8.5, bold=True, fill=HEAD_BG, align=b["align"][i])
                r0 = 1
            for ri, row in enumerate(rows):
                fill = b["swatch"].get(ri)
                for ci, val in enumerate(row):
                    put(tb.cell(r0 + ri, ci), val, size=9, bold=ri in b["bold"],
                        color=MUTED if ri in b["dim"] else INK, align=b["align"][ci],
                        fill=fill if (fill and ci == 0) else None)
            keep_rows(tb)
            doc.add_paragraph().paragraph_format.space_after = Pt(2)
        elif t == "grid":
            colw = CW / 2
            tb = new_table((len(b["cells"]) + 1) // 2, [colw, colw], borders=False)
            for k, c in enumerate(b["cells"]):
                cell = tb.cell(k // 2, k % 2)
                par = cell.paragraphs[0]
                tight(par, 1)
                par.alignment = WD_ALIGN_PARAGRAPH.CENTER
                par.add_run().add_picture(io.BytesIO(c["data"]), width=Inches(colw - 0.16))
                cp = cell.add_paragraph()
                tight(cp, 6)
                add_runs(cp, c["caption"], size=8, color=MUTED, italic=True)
            keep_rows(tb)
            doc.add_paragraph().paragraph_format.space_after = Pt(2)
        elif t == "image":
            par = doc.add_paragraph()
            tight(par, 2)
            par.alignment = WD_ALIGN_PARAGRAPH.CENTER
            par.paragraph_format.keep_with_next = bool(b.get("caption"))
            par.add_run().add_picture(io.BytesIO(b["data"]), width=Inches(b["width_in"]))
            if b.get("caption"):
                cp = doc.add_paragraph()
                tight(cp, 8)
                add_runs(cp, b["caption"], size=8.5, color=MUTED, italic=True)

    # encabezado y pie: título del reporte, sitio y "Página X de Y"
    def field(par, instr, size):
        fld = OxmlElement("w:fldSimple")
        fld.set(qn("w:instr"), instr)
        r = OxmlElement("w:r")
        rpr = OxmlElement("w:rPr")
        c = OxmlElement("w:color")
        c.set(qn("w:val"), MUTED)
        sz = OxmlElement("w:sz")
        sz.set(qn("w:val"), str(int(size * 2)))
        rpr.append(c)
        rpr.append(sz)
        r.append(rpr)
        wt = OxmlElement("w:t")
        wt.text = "1"
        r.append(wt)
        fld.append(r)
        par._p.append(fld)

    hp = sec.header.paragraphs[0]
    hp.paragraph_format.tab_stops.add_tab_stop(Inches(CW), WD_TAB_ALIGNMENT.RIGHT)
    add_runs(hp, f"{meta['title']}\t{meta['site']}", size=8, color=MUTED)
    fp = sec.footer.paragraphs[0]
    fp.paragraph_format.tab_stops.add_tab_stop(Inches(CW), WD_TAB_ALIGNMENT.RIGHT)
    add_runs(fp, "Gateway Monitor · IotNet — predicción con terreno real; validar en campo\tPágina ", size=8, color=MUTED)
    field(fp, "PAGE", 8)
    add_runs(fp, " de ", size=8, color=MUTED)
    field(fp, "NUMPAGES", 8)

    cp = doc.core_properties
    cp.title, cp.subject, cp.author = meta["title"], meta["subject"], "Gateway Monitor · IotNet"
    cp.keywords = meta.get("keywords") or "LoRaWAN, cobertura, gateway"
    zoom = doc.settings.element.find(qn("w:zoom"))  # la plantilla de python-docx lo trae sin w:percent (obligatorio)
    if zoom is not None and zoom.get(qn("w:percent")) is None:
        zoom.set(qn("w:percent"), "100")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


# ─── PDF ───────────────────────────────────────────────────────────────────────

_PDF_MAP = str.maketrans({"→": "->", "←": "<-", "≈": "~", "≥": ">=", "≤": "<=", "−": "-", "‑": "-", " ": " ",
                          " ": " ", " ": " ", "✓": "sí", "✗": "no", "Δ": "dif. "})


def _pdf_text(text: str) -> str:
    """Fuentes estándar de PDF (WinAnsi): lo que no entra se sustituye para no dibujar cuadros negros."""
    return str(text).translate(_PDF_MAP).encode("cp1252", "replace").decode("cp1252")


def _pdf_markup(text: str, bold=False) -> str:
    out = []
    for kind, t, url in _segments(text):
        t = _xml(_pdf_text(t))
        if kind == "b":
            out.append(f"<b>{t}</b>")
        elif kind == "a":
            out.append(f'<a href="{_xml(url, {chr(34): "&quot;"})}" color="#{LINK}"><u>{t}</u></a>')
        else:
            out.append(t)
    s = "".join(out)
    return f"<b>{s}</b>" if bold else s


def _render_pdf(meta: dict, blocks: Blocks) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import (HRFlowable, Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    def C(h):
        return colors.HexColor("#" + h)

    base = ParagraphStyle("base", fontName="Helvetica", fontSize=9.8, leading=13.2, textColor=C(INK), spaceAfter=4)
    S = {
        "title": ParagraphStyle("title", parent=base, fontName="Helvetica-Bold", fontSize=20, leading=24,
                                textColor=C(BRAND), spaceAfter=5),
        "sub0": ParagraphStyle("sub0", parent=base, fontName="Helvetica-Bold", fontSize=9.3, leading=12,
                               textColor=C(MUTED), spaceAfter=1),
        "sub": ParagraphStyle("sub", parent=base, fontSize=9.3, leading=12, textColor=C(MUTED), spaceAfter=1),
        "h1": ParagraphStyle("h1", parent=base, fontName="Helvetica-Bold", fontSize=14, leading=18, textColor=C(BRAND),
                             spaceBefore=12, spaceAfter=6, keepWithNext=1),
        "h2": ParagraphStyle("h2", parent=base, fontName="Helvetica-Bold", fontSize=11, leading=14, spaceBefore=10,
                             spaceAfter=4, keepWithNext=1),
        "body": base,
        "note": ParagraphStyle("note", parent=base, fontSize=8.6, leading=11.4, textColor=C(MUTED)),
        "caption": ParagraphStyle("caption", parent=base, fontName="Helvetica-Oblique", fontSize=8.3, leading=11,
                                  textColor=C(MUTED), spaceBefore=3, spaceAfter=8),
        "cell": ParagraphStyle("cell", parent=base, fontSize=8.5, leading=10.6, spaceAfter=0),
        "cellc": ParagraphStyle("cellc", parent=base, fontSize=8.5, leading=10.6, spaceAfter=0, alignment=TA_CENTER),
        "kpiv": ParagraphStyle("kpiv", parent=base, fontName="Helvetica-Bold", fontSize=16, leading=19,
                               alignment=TA_CENTER, textColor=C(BRAND), spaceAfter=1),
        "kpil": ParagraphStyle("kpil", parent=base, fontSize=7.8, leading=9.6, alignment=TA_CENTER,
                               textColor=C(MUTED), spaceAfter=0),
        "vlabel": ParagraphStyle("vlabel", parent=base, fontName="Helvetica-Bold", fontSize=11.5, leading=14,
                                 spaceAfter=2),
    }
    for key, parent in (("bbody", "body"), ("bnote", "note")):
        S[key] = ParagraphStyle(key, parent=S[parent], leftIndent=14, bulletIndent=3, bulletFontName="Helvetica",
                                bulletFontSize=S[parent].fontSize * 0.85, spaceAfter=3)

    def para(text, style, bold=False, color=None, align=None):
        st = S[style]
        if color or align:
            st = ParagraphStyle(f"{style}_{color}_{align}", parent=st, textColor=C(color) if color else st.textColor,
                                alignment=TA_CENTER if align == "c" else st.alignment)
        return Paragraph(_pdf_markup(text, bold), st)

    def whole(tb, n_rows):
        """Tabla corta: si no cabe, pasa completa a la página siguiente (sin KeepTogether, que corta la cadena
        de keepWithNext de los títulos anteriores)."""
        if n_rows <= KEEP_ROWS:
            tb.split = lambda *a, **k: []
        return tb

    grid = [("GRID", (0, 0), (-1, -1), 0.5, C(LINE)), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5)]
    story = []
    first_h1 = True
    for b in blocks:
        t = b["t"]
        if t == "title":
            story.append(para(b["text"], "title"))
            for i, line in enumerate(b["subs"]):
                story.append(para(line, "sub0" if i == 0 else "sub"))
            story.append(HRFlowable(width="100%", thickness=0.8, color=C(LINE), spaceBefore=6, spaceAfter=4))
        elif t == "h1":
            if b.get("new_page") and not first_h1:
                story.append(PageBreak())
            first_h1 = False
            story.append(para(b["text"], "h1"))
        elif t == "h2":
            story.append(para(b["text"], "h2"))
        elif t == "p":
            pp = para(b["text"], b["style"])
            if b.get("keep"):
                pp.keepWithNext = 1
            story.append(pp)
        elif t == "bullets":  # párrafos con viñeta (un ListFlowable cortaría la cadena keepWithNext del título)
            st = S["bnote" if b["style"] == "note" else "bbody"]
            story += [Paragraph(_pdf_markup(x), st, bulletText="•") for x in b["items"]]
            story.append(Spacer(1, 3))
        elif t == "verdict":
            fg, bg = LEVELS[b["level"]]
            tb = Table([[[para(b["label"], "vlabel", color=fg), para(b["text"], "body")]]], colWidths=[CW * inch])
            tb.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), C(bg)), ("LINEBEFORE", (0, 0), (0, 0), 4, C(fg)),
                                    ("LEFTPADDING", (0, 0), (-1, -1), 11), ("TOPPADDING", (0, 0), (-1, -1), 7),
                                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
            story += [tb, Spacer(1, 8)]
        elif t == "kpis":
            n = len(b["items"])
            tb = Table([[[para(v, "kpiv"), para(lbl, "kpil")] for v, lbl in b["items"]]], colWidths=[CW / n * inch] * n)
            tb.setStyle(TableStyle(grid + [("BACKGROUND", (0, 0), (-1, -1), C(SOFT_BG)),
                                           ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
            story += [tb, Spacer(1, 6)]
        elif t == "kv":
            tb = Table([[para(k, "cell", bold=True), para(v, "cell")] for k, v in b["rows"]],
                       colWidths=[w * inch for w in b["widths"]])
            tb.setStyle(TableStyle(grid + [("BACKGROUND", (0, 0), (0, -1), C(SOFT_BG))]))
            story += [whole(tb, len(b["rows"])), Spacer(1, 8)]
        elif t == "table":
            data, cmds = [], list(grid)
            r0 = 0
            if b["head"]:
                data.append([para(h, "cell", bold=True, align=b["align"][i]) for i, h in enumerate(b["head"])])
                cmds.append(("BACKGROUND", (0, 0), (-1, 0), C(HEAD_BG)))
                r0 = 1
            for ri, row in enumerate(b["rows"]):
                data.append([para(v, "cell", bold=ri in b["bold"], color=MUTED if ri in b["dim"] else None,
                                  align=b["align"][ci]) for ci, v in enumerate(row)])
                if ri % 2 == 1:
                    cmds.append(("BACKGROUND", (0, r0 + ri), (-1, r0 + ri), C("FAFBFC")))
                if ri in b["swatch"]:
                    cmds.append(("BACKGROUND", (0, r0 + ri), (0, r0 + ri), C(b["swatch"][ri])))
            tb = Table(data, colWidths=[w * inch for w in b["widths"]], repeatRows=r0)
            tb.setStyle(TableStyle(cmds))
            story += [whole(tb, len(data)), Spacer(1, 6)]
        elif t == "grid":
            colw = CW / 2 * inch
            data, row = [], []
            for c in b["cells"]:
                w_ = colw - 8
                row.append([Image(io.BytesIO(c["data"]), width=w_, height=w_ * c["h"] / c["w"]),
                            para(c["caption"], "caption")])
                if len(row) == 2:
                    data.append(row)
                    row = []
            if row:
                data.append(row + [""])
            tb = Table(data, colWidths=[colw, colw])
            tb.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 4),
                                    ("RIGHTPADDING", (0, 0), (-1, -1), 4), ("TOPPADDING", (0, 0), (-1, -1), 2),
                                    ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
            story += [whole(tb, len(data)), Spacer(1, 4)]
        elif t == "image":
            w_in = b["width_in"]
            h_in = w_in * b["h"] / b["w"]
            img = Image(io.BytesIO(b["data"]), width=w_in * inch, height=h_in * inch)
            img.hAlign = "CENTER"
            parts = [img] + ([para(b["caption"], "caption")] if b.get("caption") else [Spacer(1, 6)])
            story.append(KeepTogether(parts))

    title, site = _pdf_text(meta["title"]), _pdf_text(meta["site"])

    class NumberedCanvas(rl_canvas.Canvas):
        """Dibuja encabezado y pie al final, cuando ya se sabe el total de páginas."""

        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for state in self._pages:
                self.__dict__.update(state)
                self._decorate(total)
                super().showPage()
            super().save()

        def _decorate(self, total):
            w, h = letter
            m = MARGIN_IN * inch
            self.saveState()
            self.setStrokeColor(C(LINE))
            self.setLineWidth(0.5)
            self.line(m, h - 0.52 * inch, w - m, h - 0.52 * inch)
            self.line(m, 0.58 * inch, w - m, 0.58 * inch)
            self.setFillColor(C(MUTED))
            self.setFont("Helvetica", 7.8)
            self.drawString(m, h - 0.45 * inch, title)
            self.drawRightString(w - m, h - 0.45 * inch, site)
            self.drawString(m, 0.42 * inch, _pdf_text("Gateway Monitor · IotNet — predicción con terreno real; "
                                                      "validar en campo"))
            self.drawRightString(w - m, 0.42 * inch, f"Página {self.getPageNumber()} de {total}")
            self.restoreState()

    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=letter, leftMargin=MARGIN_IN * inch, rightMargin=MARGIN_IN * inch,
                            topMargin=0.8 * inch, bottomMargin=0.8 * inch, title=_pdf_text(meta["title"]),
                            author="Gateway Monitor · IotNet", subject=_pdf_text(meta["subject"]),
                            creator="Gateway Monitor · IotNet")
    doc.build(story, canvasmaker=NumberedCanvas)
    return out.getvalue()


# ─── Entrada ───────────────────────────────────────────────────────────────────

def build(payload: dict, fmt: str, labels: dict | None = None) -> tuple[bytes, str]:
    """(bytes del archivo, nombre sugerido) del reporte ejecutivo en el formato pedido."""
    if fmt not in FORMATS:
        raise ReportError("Formato de reporte inválido (docx o pdf)")
    meta, blocks = _content(payload or {}, labels or {})
    data = _render_docx(meta, blocks) if fmt == "docx" else _render_pdf(meta, blocks)
    base = unicodedata.normalize("NFKD", meta["file_base"]).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9.-]+", "_", base).strip("_.")[:60] or "sitio"
    return data, f"Reporte_cobertura_{base}_{datetime.now(MX_TZ):%Y%m%d_%H%M}.{fmt}"
