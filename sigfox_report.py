"""
Reporte ejecutivo de cobertura Sigfox en Word (.docx) y PDF, con el método del skill radio-planning.

Usa los mismos bloques y renderizadores que el reporte LoRa (coverage_report), así que el Word y el PDF dicen
exactamente lo mismo; aquí solo cambia el contenido: margen sobre la sensibilidad por situación del dispositivo
(exterior, interior, registro o pozo), sitios con casas, vista y margen hacia el punto con antena de 6, 12 y 20 m,
localidades y las fichas para el radio planning en el backend de Sigfox.
"""
from __future__ import annotations

import re
import unicodedata
import math
from datetime import datetime

import coverage_report as cr
from coverage_report import (CW, MESES, MX_TZ, RUMBO, Blocks, ReportError, _compass, _dist_m, _image, _mast, _n,
                             _olabel, _oname, _y, view3d_profiles, view3d_section, view3d_source)

FORMATS = cr.FORMATS
MAX_LINKS = 12
MAST_REAL_M = 30.0  # arriba de esto ya no es una antena sobre un inmueble: la ficha usa la altura disponible
GENERIC_REQ = "En sitio:"  # el requisito general se dice una vez, no en cada sitio
MODO_TXT = {"cobertura": "cubrir el punto y la mayor zona", "objetivos": "solo el punto (mejor margen)",
            "zona": "la mayor zona, sin punto obligado"}


# ─── Utilidades ────────────────────────────────────────────────────────────────

def _db(x) -> str:
    return "—" if x is None else f"{float(x):+.1f} dB"


def _vshort(v) -> str:
    v = str(v or "")
    return ("libre" if v.startswith("LIBRE") else "Fresnel invadido" if v.startswith("LÍNEA")
            else "obstruido" if v.startswith("OBSTRUIDO") else v)


def _thr(p: dict) -> tuple[float, float, float]:
    """Margen mínimo (dB) para registro / pozo, interior y exterior, con la reserva."""
    r = float(p.get("reserva_db", 10.0))
    return 30.0 + r, 20.0 + r, r


def _reach_txt(m, p: dict) -> str:
    """Qué situaciones del dispositivo alcanza un margen."""
    if m is None:
        return "—"
    reg, inn, ext = _thr(p)
    m = float(m)
    return ("registro / pozo, interior y exterior" if m >= reg else "interior y exterior" if m >= inn
            else "exterior" if m >= ext else "exterior sin reserva" if m >= 0 else "sin cobertura")


def _level_margin(m: float, p: dict) -> str:
    _, inn, ext = _thr(p)
    return "ADECUADA" if m >= inn else "ACEPTABLE" if m >= ext else "LIMITADA"


def _slug(text) -> str:
    """Nombre del caso para las fichas: mayúsculas, sin acentos (como pide el skill)."""
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().upper()
    return re.sub(r"[^A-Z0-9]+", "-", s).strip("-")[:30]


def _tier(tiers: list, k: int) -> dict:
    return next((t for t in tiers if t.get("k") == k), {}) if tiers else {}


def _calles(x: dict) -> str:
    return "sin verificar" if x.get("calles_cerca") is None else ("sí" if x["calles_cerca"] else "no")


def _pob(x: dict) -> str:
    pb = x.get("poblado_cercano") or {}
    return f"{pb['nombre']} ({pb.get('tipo', '')}, {_n(pb.get('dist_m', 0) / 1000, 1)} km)" if pb.get("nombre") else "—"


def _antenna_for(x: dict, p: dict) -> str:
    """Altura de antena del estudio: la recomendada o la disponible, la mayor (skill, ficha de cada estudio). Si la
    recomendada ya no cabe sobre un inmueble, se usa la disponible y se anota lo que pediría la vista."""
    h = float(p.get("h_bs", 12.0))
    rec = x.get("mastil_recomendado_m")
    if rec is None:
        return f"{h:g} m · omnidireccional (la vista al punto no se despeja ni con 150 m)" if x.get("punto_indicado") \
            else f"{h:g} m · omnidireccional"
    if rec > MAST_REAL_M:
        return f"{h:g} m · omnidireccional (despejar la vista pediría {math.ceil(rec)} m)"
    return f"{max(h, math.ceil(rec)):g} m · omnidireccional"


def _mast_view(a: dict) -> str:
    r = a.get("despeje_sobre_f1")
    return "ya tiene vista" if r is not None and r >= 0 else _mast(a.get("mastil_para_linea_vista_m"))


# ─── Contenido ─────────────────────────────────────────────────────────────────

def _content(pl: dict, labels: dict) -> tuple[dict, Blocks]:
    res = pl.get("result")
    if not isinstance(res, dict) or res.get("tech") != "sigfox":
        raise ReportError("Falta el resultado de cobertura Sigfox; vuelve a calcularla.")
    p, s, st, tiers = res.get("params") or {}, res.get("site") or {}, res.get("stats") or {}, res.get("tiers") or []
    if not (p and s and st and len(tiers) >= 4 and "lat" in s and "lon" in s):
        raise ReportError("El resultado de cobertura está incompleto; vuelve a calcularla.")
    links = [a for a in (pl.get("links") or []) if isinstance(a, dict) and a.get("perdidas_db")
             and a.get("tech") == "sigfox"][:MAX_LINKS]
    profiles = list(pl.get("profiles") or [])[:MAX_LINKS]
    search = pl.get("search")
    if not (isinstance(search, dict) and search.get("original") and search.get("tech") == "sigfox"):
        search = None
    gw = pl.get("gateway") if isinstance(pl.get("gateway"), dict) else None
    caso = _slug(pl.get("caso")) or "CASO"
    eq = labels.get("equipo") or {}
    rc_label = (labels.get("zonas_radio") or {}).get(p.get("rc"), p.get("rc", ""))
    reg_t, int_t, ext_t, lim_t = _tier(tiers, 0), _tier(tiers, 1), _tier(tiers, 2), _tier(tiers, 3)
    thr_reg, thr_int, thr_ext = _thr(p)

    lat, lon = float(s["lat"]), float(s["lon"])
    R = float(p.get("radius_km", 20))
    oro = pl.get("orography") if isinstance(pl.get("orography"), dict) else {}
    oro_items = [a for a in (oro.get("items") or []) if isinstance(a, dict) and a.get("perdidas_db")
                 and isinstance(a.get("gateway"), dict) and isinstance(a.get("dispositivo"), dict)][:6]
    if oro_items and _dist_m(lat, lon, oro_items[0]["gateway"]["lat"], oro_items[0]["gateway"]["lon"]) > 40:
        oro_items = []  # perfiles de otro sitio: no corresponden a esta cobertura
    oro_profiles = list(pl.get("orography_profiles") or [])[:6]
    oro_lim = next((a for a in oro_items if a.get("tipo") == "limite"), None)
    now = datetime.now(MX_TZ)
    fecha = f"{now.day} de {MESES[now.month - 1]} de {now.year}, {now:%H:%M} h (hora del centro de México)"

    # qué es este sitio respecto a la búsqueda (punto indicado, sitio propuesto N o ninguno)
    role = None
    if search:
        c = search["original"]
        if _dist_m(lat, lon, c["lat"], c["lon"]) < 40:
            role = ("original", c)
        for x in search.get("sitios") or []:
            if _dist_m(lat, lon, x["lat"], x["lon"]) < 40:
                role = ("alt", x)
    modo = (search or {}).get("modo")
    if gw:
        site_name = gw.get("site_name") or gw.get("name") or "Sitio"
        sub0 = f"Sitio {site_name}"
        file_base = site_name
    elif role and role[0] == "alt":
        site_name = f"Sitio propuesto {role[1]['id']}"
        sub0 = (f"Sitio propuesto {role[1]['id']} de la búsqueda alrededor de {search['centro']['lat']:.5f}, "
                f"{search['centro']['lon']:.5f}")
        file_base = f"sitio{role[1]['id']}_{lat:.5f}_{lon:.5f}"
    elif role:
        site_name = "Punto indicado"
        sub0 = "Estación en el propio punto indicado de la búsqueda"
        file_base = f"{lat:.5f}_{lon:.5f}"
    else:
        site_name = "Sitio calculado"
        sub0 = "Estación base en la coordenada indicada"
        file_base = f"{lat:.5f}_{lon:.5f}"
    if pl.get("caso"):
        sub0 += f" · caso {caso}"
        file_base = f"{caso}_{file_base}"
    meta = {"title": "Reporte ejecutivo de cobertura Sigfox", "site": site_name, "file_base": file_base,
            "subject": f"Cobertura Sigfox prevista en {lat:.6f}, {lon:.6f}",
            "keywords": "Sigfox, cobertura, radio planning, estación base"}

    B = Blocks()
    B.title("Reporte ejecutivo de cobertura Sigfox", [
        sub0,
        f"Coordenadas {lat:.6f}, {lon:.6f} · terreno {_n(s.get('elev_msnm'))} m s.n.m. · antena a "
        f"{_n(s.get('h_gw_m'), 0)} m · {p.get('rc', '')} {_n(p.get('freq_mhz'), 1)} MHz",
        f"Generado el {fecha}",
    ])

    # ── Resumen ejecutivo ──
    target = None  # (margen, veredicto, descripción, enlace)
    if role and role[0] == "alt" and role[1].get("punto_indicado"):
        pi = role[1]["punto_indicado"]
        target = (float(pi["margen_db"]), pi.get("veredicto"), "el punto a cubrir", pi)
    elif links:
        i_w, worst = min(enumerate(links, 1), key=lambda t: float(t[1].get("margen_db", 0)))
        desc = "el punto analizado" if len(links) == 1 else f"el punto {i_w}, el peor de los {len(links)} analizados"
        target = (float(worst.get("margen_db", 0)), worst.get("veredicto"), desc, worst)
    B.h1("Resumen ejecutivo")
    if target:
        m, ver, desc, a_ = target
        level = _level_margin(m, p)
        vtext = (f"Desde este sitio, {desc} queda con **{m:+.1f} dB** de margen previsto ({_vshort(ver)}, antena a "
                 f"{_n(p.get('h_bs'), 0)} m): alcanza para dispositivos en {_reach_txt(m, p)}.")
        if str(ver or "").startswith("OBSTRUIDO") and m >= 25:
            vtext += (" Está obstruido, pero con 25 dB o más no se descarta: con la vista tapada Sigfox suele prever "
                      "más margen que este modelo.")
        B.verdict(f"COBERTURA {level} EN EL PUNTO", vtext, level)
    else:
        typ_int = float(int_t.get("alcance_tipico_km") or 0)
        level = "ADECUADA" if typ_int >= 3 else "ACEPTABLE" if typ_int >= 1.5 else "LIMITADA"
        B.verdict(f"COBERTURA {level} EN INTERIOR",
                  f"Alcance típico continuo en interior de {typ_int:.1f} km (exterior con reserva: "
                  f"{_n(ext_t.get('alcance_tipico_km'))} km). Sin punto a cubrir, el sitio se califica por su alcance "
                  "en interior.", level)
    B.kpis([
        (f"{_n(ext_t.get('area_km2'))} km²", f"exterior con reserva "
                                             f"({_n(float(ext_t.get('area_km2') or 0) / float(st.get('area_analizada_km2') or 1) * 100, 0)} % "
                                             f"del círculo de {R:g} km)"),
        (f"{_n(int_t.get('area_km2'))} km²", f"interior (≥ {thr_int:g} dB)"),
        (f"{_n(reg_t.get('area_km2'))} km²", f"registro / pozo (≥ {thr_reg:g} dB)"),
        (f"{target[0]:+.1f} dB", "margen en " + ("el punto" if "punto a cubrir" in target[2] or len(links) <= 1
                                                 else "el peor punto"))
        if target else (f"{_n(st.get('area_con_linea_de_vista_pct'))} %", "del área con vista directa"),
    ])

    finds = [
        f"Con la antena a {_n(p.get('h_bs'), 0)} m cubriría **{_n(ext_t.get('area_km2'))} km²** en exterior con reserva, "
        f"**{_n(int_t.get('area_km2'))} km²** en interior y **{_n(reg_t.get('area_km2'))} km²** en registro o pozo, "
        f"dentro de un círculo de {R:g} km, para dispositivos de {_n(p.get('dev_eirp_dbm'), 0)} dBm a "
        f"{_n(p.get('h_dev'), 1)} m. Con cualquier margen positivo (exterior sin reserva): "
        f"{_n(st.get('area_cubierta_pct'), 0)} % del círculo.",
        f"Alcance típico continuo de **{_n(ext_t.get('alcance_tipico_km'))} km** en exterior con reserva y "
        f"**{_n(int_t.get('alcance_tipico_km'))} km** en interior; zonas aisladas hasta "
        f"{_n(ext_t.get('alcance_max_km'))} km."
        + (f" La cobertura en exterior llega al borde del radio analizado ({R:g} km): el alcance real puede ser mayor."
           if (res.get("limite_cobertura") or {}).get("borde_del_analisis") else ""),
    ]
    pr = [r for r in (res.get("por_rumbo") or []) if r.get("rumbo") in RUMBO]
    if len(pr) >= 3:
        key = "interior_tipico_km" if any(r.get("interior_tipico_km") for r in pr) else "alcance_tipico_km"
        best = max(pr, key=lambda r: r.get(key) or 0)
        w1, w2 = sorted(pr, key=lambda r: r.get(key) or 0)[:2]
        finds.append(f"En interior, mejor alcance hacia el **{RUMBO[best['rumbo']]}** ({_n(best.get(key))} km típicos); "
                     f"más limitado hacia el {RUMBO[w1['rumbo']]} y el {RUMBO[w2['rumbo']]} "
                     f"({_n(w1.get(key))} y {_n(w2.get(key))} km).")
    los = float(st.get("area_con_linea_de_vista_pct") or 0)
    finds.append(f"El relieve bloquea la vista directa en casi toda la zona: solo {los:.1f} % del área la tiene. El resto "
                 "se cubre por difracción sobre el terreno, donde el modelo es menos preciso." if los < 5 else
                 f"Vista directa en {los:.1f} % del área; el resto se cubre por difracción sobre el terreno.")
    if oro_items:
        vis = [_oname(a) for a in oro_items if (a.get("despeje_sobre_f1") or -1) >= 0]
        blk = [_oname(a) for a in oro_items if (a.get("despeje_sobre_f1") or -1) < 0]
        finds.append("Perfiles del terreno: "
                     + ("vista directa hacia todos los puntos analizados" if not blk else
                        "el relieve obstruye la vista directa hacia todos los puntos analizados" if not vis else
                        f"vista directa hacia {_y(vis)}; obstruida hacia {_y(blk)}") + ".")
    if links:
        ok = [a for a in links if float(a.get("margen_db", -99)) >= thr_ext]
        parts = [f"punto {i}: {_db(a.get('margen_db'))} ({_reach_txt(a.get('margen_db'), p)})"
                 for i, a in enumerate(links, 1)]
        finds.append(f"Puntos analizados: {len(ok)} de {len(links)} con cobertura en exterior con reserva — "
                     + "; ".join(parts) + ".")
    if search:
        finds.append(f"Búsqueda de sitios en {search.get('radio_busqueda_km', 0):g} km ({MODO_TXT.get(modo, modo)}): "
                     f"{search.get('conclusion', '')}")
    finds.append("Contra la predicción de Sigfox, este modelo quedó 1 a 2 dB por arriba con vista libre y 14 a 21 dB por "
                 "debajo con el enlace tapado por un cerro. El margen definitivo es el del radio planning de Sigfox.")
    B.h2("Hallazgos clave")
    B.bullets(finds)

    recs = []
    sitios = list((search or {}).get("sitios") or [])
    if sitios:
        b = sitios[0]
        crit = search.get("criterios") or {}
        pib = b.get("punto_indicado") or {}
        why = (f"llega al punto con {_db(pib.get('margen_db'))} ({_vshort(pib.get('veredicto'))})" if pib else "")
        if modo == "zona":
            zp = b.get("zona_pct") or {}
            why = (f"cubre el {_n(zp.get('interior'), 0)} % de la zona en interior y el {_n(zp.get('registro'), 0)} % "
                   "en registro")
        elif modo == "cobertura" and pib:
            why = f"{why} y cubre {_n(b.get('interior_km2'))} km² en interior"
        if role and role[0] == "alt" and role[1].get("id") == 1:
            recs.append(f"Este es el **sitio 1** de la búsqueda: {why}.")
        else:
            recs.append(f"Proponer primero el **sitio 1** ({b['lat']:.5f}, {b['lon']:.5f}; {b['dist_m']:,} m al "
                        f"{RUMBO.get(b.get('rumbo'), b.get('rumbo') or '')}"
                        + (f", cerca de {b['poblado_cercano']['nombre']}" if b.get("poblado_cercano") else "")
                        + f"): {why}.")
        if crit and crit.get("margen") != crit.get("zona"):
            xm = next((x for x in sitios if x.get("id") == crit.get("margen")), None)
            xz = next((x for x in sitios if x.get("id") == crit.get("zona")), None)
            if xm and xz:
                recs.append(f"Los dos criterios no coinciden: para el punto conviene el **sitio {xm['id']}** "
                            f"({_db((xm.get('punto_indicado') or {}).get('margen_db'))}); para la mayor zona, el "
                            f"**sitio {xz['id']}** ({_n(xz.get('interior_km2'))} km² en interior). El orden lo decide "
                            "el responsable del caso.")
        obst = [x for x in sitios if str((x.get("punto_indicado") or {}).get("veredicto", "")).startswith("OBSTRUIDO")
                and float((x.get("punto_indicado") or {}).get("margen_db", 0)) >= 25]
        if obst:
            recs.append(f"{'Los sitios' if len(obst) > 1 else 'El sitio'} {_y([str(x['id']) for x in obst])} "
                        f"{'están obstruidos' if len(obst) > 1 else 'está obstruido'} hacia el punto pero con 25 dB o "
                        "más previstos: no se descarta" + ("n" if len(obst) > 1 else "") + "; va" + ("n" if len(obst) > 1
                                                                                                    else "")
                        + " a radio planning.")
        recs.append("Antes de mandar a la cuadrilla, mirar la imagen satelital de cada sitio (enlace de Maps): «con casas» "
                    "no garantiza un inmueble útil. Un sitio de torres es el último recurso.")
    elif target:
        m, ver, desc, a_ = target
        rec = a_.get("mastil_recomendado_m") or a_.get("mastil_para_60pct_fresnel_m") or a_.get("mastil_para_linea_vista_m")
        if m >= thr_int:
            recs.append(f"El sitio sirve para {desc} incluso con dispositivos en interior: avanzar al radio planning de "
                        "Sigfox y a la visita técnica.")
        elif rec is not None and rec <= 40:
            recs.append(f"Subir la antena a ~{_n(rec, 0)} m mejora la vista hacia {desc}; o buscar un sitio con vista "
                        "directa con la búsqueda de sitios (modo «solo el punto»).")
        else:
            recs.append(f"Buscar otro sitio con vista hacia {desc}: usa la búsqueda de sitios (modo «solo el punto»), que "
                        "propone sitios con casas.")
    else:
        recs.append("Para elegir dónde instalar, usa la búsqueda de sitios: propone los tres mejores sitios con casas "
                    "alrededor del punto, con los dos criterios (el punto y la mayor zona).")
    B.h2("Recomendación")
    B.bullets(recs)

    req = list((sitios[0].get("requiere") if sitios else None) or [])
    if not req and target:
        a_ = target[3]
        r_ = a_.get("despeje_sobre_f1")
        if r_ is not None and r_ >= 0.6:
            req.append(f"Con la antena a {_n(p.get('h_bs'), 0)} m ya despeja el 60 % de Fresnel hacia {target[2]}.")
        else:
            req.append(f"Antena para línea de vista hacia {target[2]}: {_mast(a_.get('mastil_para_linea_vista_m'))}; "
                       f"para el 60 % de Fresnel: {_mast(a_.get('mastil_para_60pct_fresnel_m'))}.")
        req.append("En sitio: energía, acceso, estructura para la antena y permiso del dueño.")
    if req:
        B.h2("Qué se requiere" + (" en el sitio 1" if sitios else ""))
        B.bullets(req)

    names = [f"{caso}-S{x['id']}" for x in sitios] or [f"{caso}-{_slug(site_name) or 'SITIO'}"]
    B.h2("Próximos pasos")
    B.bullets([
        f"Radio planning en el backend de Sigfox: un estudio por sitio ({', '.join(names)}), con las fichas de este "
        "reporte; LAUNCH y marcar Forecast. Crear el estudio, cambiar spots y lanzar cambian datos del operador: lo "
        "confirma o lo hace el responsable.",
        "Medir cada forecast (margen en el punto y en las localidades; km² en exterior, interior y registro): ese margen "
        "es el que cuenta para decidir, no el de este modelo.",
        "Visita de la cuadrilla en el orden propuesto: energía, acceso, estructura para la antena y permiso del dueño.",
        "Ya instalada la estación, validar con mensajes reales de dispositivos en los puntos críticos.",
    ])

    # ── Mapa y zonas ──
    B.h1("Mapa de cobertura", new_page=True)
    img = _image(pl.get("map_jpeg"), "el mapa")
    zonas = ", ".join(f"{t.get('name')} ({t.get('uso')}, ≥ {_n(t.get('margen_min_db'), 0)} dB)" for t in tiers)
    cap = (f"Cobertura Sigfox prevista del enlace de subida (dispositivo → estación base) con el terreno real. Zonas por "
           f"margen sobre la sensibilidad: {zonas}. Punto morado: sitio calculado"
           + ("; círculos numerados: puntos analizados" if links else "")
           + ("; líneas delgadas: perfiles del terreno" if oro_items else "")
           + ("; marcadores O, 1, 2, 3: punto indicado y sitios propuestos" if search else "") + ".")
    if pl.get("map_recorte"):
        cap += " El mapa se encuadra en la mancha principal: algunas zonas aisladas pueden quedar fuera del recuadro."
    if not pl.get("basemap", True):
        cap += " No se pudo cargar el mapa base: solo se ve la cobertura."
    if img:
        B.image(img, CW, cap)
    else:
        B.p("No se incluyó la imagen del mapa.", "note")

    B.h2("Zonas de cobertura por situación del dispositivo")
    rows, sw = [], {}
    for i, t in enumerate(tiers):
        sw[i] = str(t.get("color", "#888888")).lstrip("#")
        rows.append(["", str(t.get("name")), str(t.get("uso")), f"≥ {_n(t.get('margen_min_db'), 0)}",
                     _n(t.get("perdida_max_db")), _n(t.get("area_km2")), _n(t.get("alcance_tipico_km"), 2),
                     _n(t.get("alcance_max_km"), 2), _n(t.get("alcance_sin_terreno_km"), 2)])
    B.table(["", "Zona", "Uso del dispositivo", "Margen (dB)", "Pérdida máx. (dB)", "Área (km²)", "Alcance típico (km)",
             "Alcance máx. (km)", "Sin terreno (km)"], rows, [0.22, 0.75, 1.25, 0.65, 0.75, 0.7, 0.8, 0.75, 0.75],
            swatch=sw, align=[None, None, None, "c", "c", "c", "c", "c", "c"])
    B.p(f"Margen = potencia prevista − sensibilidad de la estación ({_n(p.get('sens_dbm'))} dBm). Interior resta unos "
        f"20 dB y registro o pozo unos 30 dB, más {_n(p.get('reserva_db'), 0)} dB de reserva. Las áreas son acumuladas "
        "(la zona exterior incluye la interior). Alcance típico: mediana, entre todas las direcciones, de la distancia "
        "con cobertura continua; sin terreno: lo que daría el mismo presupuesto sobre terreno plano (hasta el horizonte "
        "de radio).", "note")

    if pr:
        B.h2("Alcance por dirección")
        bi = max(range(len(pr)), key=lambda i: pr[i].get("interior_tipico_km") or 0)
        B.table(["Rumbo", "Exterior típico (km)", "Exterior máx. (km)", "Interior típico (km)", "Interior máx. (km)",
                 "Área interior (km²)"],
                [[f"{r['rumbo']} — {RUMBO[r['rumbo']]}", _n(r.get("alcance_tipico_km"), 2),
                  _n(r.get("alcance_max_km"), 2), _n(r.get("interior_tipico_km"), 2), _n(r.get("interior_max_km"), 2),
                  _n(r.get("interior_km2"), 2)] for r in pr],
                [1.5, 1.05, 1.05, 1.05, 1.05, 1.1], bold={bi}, align=[None, "c", "c", "c", "c", "c"])

    view3d_section(B, pl, "estación")

    # ── Sitios propuestos (Siting.ts) ──
    if search:
        o = search["original"]
        entries = [("O", o)] + [(str(x["id"]), x) for x in sitios]
        if search.get("referencia"):
            entries.append(("R", search["referencia"]))
        B.h1("Sitios propuestos", new_page=True)
        B.p(f"**{search.get('conclusion', '')}**", keep=True)
        simg = _image(pl.get("search_map_jpeg"), "el mapa de la búsqueda")
        verified = (search.get("calles") or {}).get("verificado")
        color_txt = ("el margen que tendría hacia el punto" if search.get("malla_valor") == "margen_db"
                     else "la zona que cubriría")
        B.image(simg, CW * 0.9,
                f"Zona de búsqueda: círculo de {search.get('radio_busqueda_km', 0):g} km alrededor del punto indicado "
                f"(criterio: {MODO_TXT.get(modo, modo)}). Cada punto es un candidato evaluado con el mismo equipo; el "
                f"color indica {color_txt} (azul: menos, amarillo: más)"
                + ("; los pálidos no tienen calles con casas cerca" if verified else "")
                + ". O = punto indicado; 1, 2, 3 = sitios propuestos" + ("; R = referencia" if search.get("referencia")
                                                                           else "") + ".")
        B.table(["", "Coordenadas", "Ubicación", "Localidad más cercana", "Terreno (m)", "Calles ≤150 m"],
                [[k, f"{x['lat']:.5f}, {x['lon']:.5f}",
                  "punto indicado" if k == "O" else f"{x['dist_m']:,} m al {x.get('rumbo') or ''}", _pob(x),
                  _n(x.get("elev_msnm"), 0), _calles(x)] for k, x in entries],
                [0.3, 1.35, 1.15, 2.2, 0.75, 0.85], bold={1} if len(entries) > 1 else set(),
                align=[None, None, None, None, "c", "c"])
        if modo == "zona":
            zrows = []
            for k, x in entries:
                zp, za = x.get("zona_pct") or {}, x.get("zona_acumulado") or {}
                zrows.append([k, _n(zp.get("exterior"), 0), _n(zp.get("interior"), 0), _n(zp.get("registro"), 0),
                              "—" if x.get("zona_anade_pct") is None else f"+{_n(x['zona_anade_pct'], 0)}",
                              "—" if not za else f"{_n(za.get('exterior'), 0)} / {_n(za.get('interior'), 0)} / "
                                                 f"{_n(za.get('registro'), 0)}"])
            B.table(["", "Exterior (% zona)", "Interior (% zona)", "Registro (% zona)", "Añade (puntos)",
                     "Acumulado ext. / int. / reg. (%)"], zrows, [0.3, 1.1, 1.1, 1.1, 1.0, 2.0],
                    bold={1} if len(entries) > 1 else set(), align=[None, "c", "c", "c", "c", "c"])
            B.p(f"Zona: círculo de {search.get('zona_km', 0):g} km alrededor del centro"
                + (", contando solo las celdas con calles residenciales" if search.get("zona_calles") else "")
                + ". «Añade»: cuánto sube el promedio de las tres situaciones al sumar ese sitio a los anteriores "
                "(selección voraz del skill: cada sitio es el que más zona nueva cubre).", "note")
        else:
            crows = []
            for k, x in entries:
                pi = x.get("punto_indicado") or {}
                crows.append([k, _n(x.get("exterior_km2")), _n(x.get("interior_km2")), _n(x.get("registro_km2")),
                              _n(x.get("vista_directa_pct"), 0),
                              "en el punto" if k == "O" else _db(pi.get("margen_db")),
                              "—" if k == "O" else _vshort(pi.get("veredicto")),
                              "—" if k == "O" else _mast(x.get("mastil_recomendado_m"))])
            B.table(["", "Exterior (km²)", "Interior (km²)", "Registro (km²)", "Vista directa (%)", "Margen al punto",
                     "Vista al punto", "Antena recomendada"], crows, [0.3, 0.85, 0.85, 0.85, 0.8, 0.95, 1.1, 0.95],
                    bold={1} if len(entries) > 1 else set(), align=[None, "c", "c", "c", "c", "c", None, "c"])
            B.p(f"Áreas dentro de la misma zona de interés: círculo de {search.get('zona_km', 0):g} km alrededor del punto "
                f"({_n(search.get('zona_km2'))} km²), con la antena a {_n(p.get('h_bs'), 0)} m. Antena recomendada: la que "
                "despeja el 60 % de la zona de Fresnel hacia el punto (o la línea de vista si eso no alcanza).", "note")
        if any(x.get("localidades") for _, x in entries):
            lrows = []
            for k, x in entries:
                lo_ = x.get("localidades") or {}
                if lo_:
                    lrows.append([k, str(lo_.get("en_zona", "—")), str(lo_.get("exterior", "—")),
                                  str(lo_.get("interior", "—")), str(lo_.get("registro", "—"))])
            B.table(["", "Localidades en la zona", "Con exterior (≥ " + f"{thr_ext:g} dB)",
                     f"Con interior (≥ {thr_int:g} dB)", f"Con registro (≥ {thr_reg:g} dB)"], lrows,
                    [0.3, 1.6, 1.6, 1.6, 1.6], align=[None, "c", "c", "c", "c"])
            gana = [x for _, x in entries if x.get("localidades_gana")]
            if gana:
                B.bullets([f"**Sitio {x['id']}** gana por 10 dB o más en {x.get('localidades_gana_total', 0)} "
                           f"localidad{'es' if x.get('localidades_gana_total', 0) != 1 else ''}: "
                           + ", ".join(f"{g['nombre']} ({g['tipo']}, {g['ventaja_db']:+.0f} dB)"
                                       for g in x["localidades_gana"][:6]) + "." for x in gana], "note")
        hrows, hdim = [], set()
        for k, x in entries[1:]:
            ph = {r.get("mastil_m"): r for r in ((x.get("punto_indicado") or {}).get("por_altura") or [])}
            for r in x.get("cobertura_por_altura") or []:
                a_ = ph.get(r.get("mastil_m")) or {}
                hrows.append([f"Sitio {k}" if k != "R" else "Referencia", f"{_n(r.get('mastil_m'), 0)} m",
                              _db(a_.get("margen_db")) if a_ else "—", _vshort(a_.get("veredicto")) if a_ else "—",
                              _n(r.get("exterior_km2")), _n(r.get("interior_km2")), _n(r.get("registro_km2"))])
                if abs(float(r.get("mastil_m") or 0) - float(p.get("h_bs") or 0)) > 1e-6:
                    hdim.add(len(hrows) - 1)
        if hrows:
            B.h2("Con antena de 6, 12 y 20 m")
            B.table(["Sitio", "Antena", "Margen al punto", "Vista al punto", "Exterior (km²)", "Interior (km²)",
                     "Registro (km²)"], hrows, [1.0, 0.65, 1.05, 1.2, 0.95, 0.95, 0.95], dim=hdim,
                    align=[None, "c", "c", None, "c", "c", "c"])
        B.h2("Qué se requiere en cada sitio")
        det = []
        for k, x in entries[1:]:
            if k == "R":
                continue
            det.append(f"**Sitio {k}** ({_pob(x)}): "
                       + " ".join(r_ for r_ in (x.get("requiere") or []) if not r_.startswith(GENERIC_REQ))
                       + f" [Ver en Google Maps]({x['maps_url']})")
        if search.get("referencia"):
            rr = search["referencia"]
            det.append(f"**R** (referencia, sin casas cerca: no se propone para instalar): {rr['lat']:.5f}, "
                       f"{rr['lon']:.5f}. [Ver en Google Maps]({rr['maps_url']})")
        det.append("En todos: energía, acceso, estructura para la antena y permiso del dueño; antes, mirar la imagen "
                   "satelital del enlace de Maps. Un sitio de torres es el último recurso (rentar ahí es más difícil y caro).")
        B.bullets(det, "note")
        for n_ in search.get("notas") or []:
            B.p(f"Aviso: {n_}", "note")
        sp_ = search.get("params") or {}
        if any(k in p and sp_[k] != p[k] for k in sp_):
            B.p("Aviso: la búsqueda se hizo con parámetros distintos a los de esta cobertura (antena, dispositivo o zona "
                "de radio); repítela para comparar en igualdad de condiciones.", "note")

        # ── Fichas para el radio planning (Workflows/Backend.md del skill) ──
        B.h1("Fichas para el radio planning en el backend de Sigfox")
        B.p("Un estudio por sitio: así cada forecast queda fijo y los tres se miden sin relanzar nada. La API de Sigfox "
            "no crea radio plannings; se hacen en el backend web. Crear el estudio, cambiar spots y presionar LAUNCH "
            "cambian datos del operador: lo confirma antes el responsable del caso, o lo hace él.", "note", keep=True)
        frows = []
        for k, x in entries[1:]:
            if k == "R":
                continue
            frows.append([f"{caso}-S{k}", f"{x['lat']:.6f}, {x['lon']:.6f}", _antenna_for(x, p),
                          "solo en este spot", "las mismas en todos"])
        B.table(["Estudio", "Spot nuevo (lat, lon)", "Antena", "Display coverage", "Estaciones existentes"], frows,
                [1.75, 1.55, 1.75, 0.9, 0.95], align=[None, None, None, None, None])
        B.bullets([
            "Nombre del estudio en mayúsculas y sin acentos, como en la tabla, para hallarlo después en la lista de "
            "forecasts.",
            "Altura de antena: la recomendada para despejar la vista al punto o la disponible en el inmueble, la mayor.",
            "Estaciones existentes: las mismas en los tres estudios (duplicar un estudio previo de la zona es lo más "
            "rápido).",
            "LAUNCH, esperar a que termine y marcar la casilla Forecast. Si el forecast da 0 dB en su propio sitio, el "
            "LAUNCH no terminó o «Display coverage» quedó apagado.",
            "El área «cubierta» de cada forecast incluye la red existente: para ver el aporte del sitio nuevo, compara "
            "sitio contra sitio o contra la red actual.",
        ], "note")

    # ── Perfiles del terreno ──
    if oro_items:
        tipos = {a.get("tipo") for a in oro_items}
        B.h1("Perfiles del terreno", new_page=True)
        hacia = ("los sitios propuestos y el punto indicado" if tipos & {"propuesto", "indicado"} else
                 f"los cuatro puntos cardinales a {float(oro.get('dist_km') or 0):g} km" if "cardinal" in tipos
                 else "los puntos elegidos")
        if oro_lim:
            hacia += (f" y hacia el límite de la cobertura en exterior ({_n(oro_lim.get('distancia_km'), 1)} km al "
                      f"{RUMBO.get(oro_lim.get('rumbo'), '')})")
        B.p(f"Perfiles desde el sitio hacia {hacia}: relieve con la curvatura terrestre (k = 4/3), línea de vista desde "
            f"la antena ({_n(p.get('h_bs'), 0)} m) hasta un dispositivo a {_n(p.get('h_dev'), 1)} m y la zona de Fresnel.",
            "note", keep=True)
        orows = []
        for a in oro_items:
            rv, dv = a.get("relieve") or {}, a.get("dispositivo") or {}
            d_ = rv.get("desnivel_max_m")
            orows.append([_olabel(a), f"{float(dv.get('lat', 0)):.5f}, {float(dv.get('lon', 0)):.5f}",
                          f"{_n(a.get('distancia_km'), 2)} km · {a.get('rumbo') or ''}",
                          f"{_n(rv.get('cota_max_msnm'), 0)} a {_n(rv.get('cota_max_a_km'), 1)} km"
                          + (f" ({d_:+.0f} m)" if d_ is not None else ""),
                          _vshort(a.get("veredicto")).capitalize(), _db(a.get("margen_db")),
                          _reach_txt(a.get("margen_db"), p), _mast_view(a)])
        B.table(["Perfil", "Destino (lat, lon)", "Distancia · rumbo", "Cota máx. (vs. sitio)", "Línea de vista",
                 "Margen", "Alcanza para", "Antena p/ vista"], orows, [1.0, 1.1, 0.8, 1.05, 0.85, 0.7, 1.0, 0.6],
                align=[None, None, "c", "c", None, "c", None, "c"])
        def oro_cap(a):
            return (f"{_olabel(a)} · {_n(a.get('distancia_km'), 2)} km al {RUMBO.get(a.get('rumbo'), '')} · "
                    f"{_vshort(a.get('veredicto'))} · {_db(a.get('margen_db'))}")
        B.grid([(_image(oro_profiles[i] if i < len(oro_profiles) else None, "un perfil del terreno"), oro_cap(a))
                for i, a in enumerate(oro_items)])
        view3d_profiles(B, pl, oro_items, oro_cap, "estación")

    # ── Puntos analizados ──
    if links:
        B.h1("Puntos analizados")
        B.p("Cada enlace se calcula del dispositivo en el punto marcado a la estación base (subida), con el perfil real "
            "del terreno.", "note", keep=True)
        for i, a in enumerate(links, 1):
            dv, g_ = a.get("dispositivo") or {}, a.get("gateway") or {}
            pdb = a.get("perdidas_db") or {}
            B.h2(f"Punto {i}: {float(dv.get('lat', 0)):.5f}, {float(dv.get('lon', 0)):.5f}")
            ob = a.get("obstaculo")
            if ob:
                rel_ = (f"sobresale {_n(-ob['despeje_linea_vista_m'])} m sobre la línea de vista"
                        if ob["despeje_linea_vista_m"] < 0 else
                        f"queda {_n(ob['despeje_linea_vista_m'])} m debajo de la línea de vista")
                obs = (f"A {_n(ob['dist_desde_gateway_m'] / 1000, 2)} km de la estación (cota "
                       f"{_n(ob['cota_terreno_msnm'])} m): {rel_}; le faltan {_n(ob['falta_para_60pct_fresnel_m'])} m "
                       "para despejar el 60 % de Fresnel.")
            else:
                obs = "Ninguno relevante (el trayecto despeja el 60 % de la zona de Fresnel)."
            rb = a.get("rumbo_deg")
            B.kv([
                ("Veredicto", str(a.get("veredicto", ""))),
                ("Distancia y rumbo", f"{_n(a.get('distancia_km'), 3)} km · {_n(rb, 0)}°"
                                      + (f" ({_compass(float(rb))})" if rb is not None else "")),
                ("Margen previsto", f"{_db(a.get('margen_db'))} ({_n(a.get('rssi_previsto_dbm'))} dBm contra "
                                    f"{_n(p.get('sens_dbm'))} dBm) → alcanza para {_reach_txt(a.get('margen_db'), p)}"),
                ("Obstáculo dominante", obs),
                ("Antena para línea de vista", f"{_mast(a.get('mastil_para_linea_vista_m'))} · para 60 % de Fresnel: "
                                               f"{_mast(a.get('mastil_para_60pct_fresnel_m'))}"),
                ("Extremos", f"Estación: terreno {_n(g_.get('elev_msnm'))} m + {_n(g_.get('h_m'), 1)} m · dispositivo: "
                             f"terreno {_n(dv.get('elev_msnm'))} m + {_n(dv.get('h_m'), 1)} m"),
            ])
            prof = _image(profiles[i - 1] if i - 1 < len(profiles) else None, "un perfil")
            B.image(prof, 5.6, "Perfil con curvatura terrestre (k = 4/3), en m s.n.m.: terreno (café), línea de vista "
                               "(color del veredicto), 60 % de Fresnel (morado) y 1.ª zona de Fresnel (azul).")
            srows = [[str(x_.get("uso", "")).capitalize(), f"{_n(x_.get('perdida_db'), 0)} dB", _db(x_.get("margen_db")),
                      "sí" if x_.get("ok") else "no"] for x_ in a.get("situaciones") or []]
            if srows:
                B.table(["Situación del dispositivo", "Pérdida por ubicación", "Margen que queda",
                         f"¿Deja la reserva de {_n(p.get('reserva_db'), 0)} dB?"], srows, [2.2, 1.5, 1.5, 1.7],
                        align=[None, "c", "c", "c"])
            hrows = [[f"{_n(x_.get('mastil_m'), 0)} m", _vshort(x_.get("veredicto")), _n(x_.get("difraccion_db")),
                      _n(x_.get("rssi_dbm")), _db(x_.get("margen_db")), str(x_.get("zona") or "sin cobertura")]
                     for x_ in a.get("por_altura") or []]
            if hrows:
                B.table(["Antena", "Vista", "Difracción (dB)", "Potencia (dBm)", "Margen", "Zona"], hrows,
                        [0.8, 1.4, 1.1, 1.1, 1.1, 1.4], align=["c", None, "c", "c", "c", None])
            B.table(["Pérdidas del trayecto", "dB"],
                     [["Espacio libre", _n(pdb.get("espacio_libre"))],
                      ["Difracción del terreno (filo de cuchillo)", _n(pdb.get("difraccion"))],
                      ["Total", _n(pdb.get("total_trayecto"))]], [5.4, 1.5], bold={2}, align=[None, "c"])

    # ── Datos del sitio y del equipo ──
    B.h1("Datos del sitio y del equipo")
    lim = res.get("limite_cobertura") or {}
    B.h2("Sitio")
    B.kv([
        ("Coordenadas", f"{lat:.6f}, {lon:.6f}"),
        ("Terreno (superficie)", f"{_n(s.get('elev_msnm'))} m s.n.m."),
        ("Altura de antena", f"{_n(s.get('h_gw_m'), 1)} m"),
        ("Radio analizado", f"{R:g} km · {st.get('radiales')} radiales · muestra cada {_n(st.get('paso_m'))} m"),
        ("Límite en exterior", f"{_n(lim.get('dist_km'))} km al {RUMBO.get(lim.get('rumbo'), lim.get('rumbo') or '')}"
                               + (" (borde del radio analizado)" if lim.get("borde_del_analisis") else "")) if lim else None,
    ])
    B.h2("Equipo y parámetros")
    B.kv([
        ("Zona de radio", str(rc_label)),
        ("Frecuencia", f"{_n(p.get('freq_mhz'), 2)} MHz"),
        ("Dispositivo", f"PIRE {_n(p.get('dev_eirp_dbm'))} dBm · a {_n(p.get('h_dev'))} m del suelo"),
        ("Estación base", f"{eq.get('estacion', 'Estación base Sigfox')} · usada: {_n(p.get('sens_dbm'))} dBm"),
        ("Antena", f"{eq.get('antena', '')} · usada: {_n(p.get('g_bs_dbi'))} dBi"),
        ("Cable", f"{eq.get('cable', '')} · usado: {_n(p.get('l_cable_db'))} dB"),
        ("Reserva", f"{_n(p.get('reserva_db'))} dB"),
    ])
    lb = res.get("link_budget") or {}
    if lb.get("por_zona"):
        B.h2("Presupuesto de enlace (subida: dispositivo → estación base)")
        B.p(f"PIRE del dispositivo {_n(lb.get('pire_dispositivo_dbm'))} dBm + antena {_n(lb.get('ganancia_antena_dbi'))} "
            f"dBi − cable {_n(lb.get('perdida_cable_db'))} dB − sensibilidad ({_n(lb.get('sensibilidad_dbm'))} dBm) = "
            f"{_n(lb.get('perdida_max_sin_margen_db'))} dB de pérdida de trayecto máxima, sin margen. Cada situación "
            "descuenta su pérdida y la reserva.", "note", keep=True)
        B.table(["Zona", "Uso", "Pérdida por ubicación (dB)", "Reserva (dB)", "Margen mín. (dB)",
                 "Pérdida de trayecto máx. (dB)"],
                [[str(r.get("zona")), str(r.get("uso")), _n(r.get("perdida_ubicacion_db"), 0), _n(r.get("reserva_db"), 0),
                  _n(r.get("margen_min_db"), 0), _n(r.get("perdida_max_db"))] for r in lb["por_zona"]],
                [0.9, 1.6, 1.2, 0.9, 1.0, 1.3], align=[None, None, "c", "c", "c", "c"])

    # ── Metodología ──
    B.h1("Metodología y supuestos")
    B.bullets(list(res.get("supuestos") or []) + [
        f"Calificación: con punto a cubrir, por el margen previsto en él (≥ {thr_int:g} dB, interior con reserva: "
        f"adecuada; ≥ {thr_ext:g} dB, exterior con reserva: aceptable; menos: limitada). Sin punto, por el alcance típico "
        "en interior (3 km o más: adecuada; 1.5 a 3 km: aceptable; menos: limitada), criterio de este reporte.",
    ], "note")
    if search:
        B.h2("Búsqueda de sitios (método del skill radio-planning)")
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
    B.p("Fuentes: terreno Copernicus DEM GLO-30 (© DLR / Airbus, distribuido por la ESA); mapa base, calles y "
        "localidades © OpenStreetMap contributors" + (f"; {src3d}" if src3d else "") + "; método de búsqueda del "
        "skill radio-planning (Siting.ts). Es una predicción: el margen definitivo es el del radio planning de Sigfox y "
        "se valida con mensajes reales.", "note")
    return meta, B


# ─── Entrada ───────────────────────────────────────────────────────────────────

def build(payload: dict, fmt: str, labels: dict | None = None) -> tuple[bytes, str]:
    """(bytes del archivo, nombre sugerido) del reporte ejecutivo Sigfox en el formato pedido."""
    if fmt not in FORMATS:
        raise ReportError("Formato de reporte inválido (docx o pdf)")
    meta, blocks = _content(payload or {}, labels or {})
    data = cr._render_docx(meta, blocks) if fmt == "docx" else cr._render_pdf(meta, blocks)
    base = unicodedata.normalize("NFKD", meta["file_base"]).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9.-]+", "_", base).strip("_.")[:60] or "sitio"
    return data, f"Reporte_cobertura_Sigfox_{base}_{datetime.now(MX_TZ):%Y%m%d_%H%M}.{fmt}"
