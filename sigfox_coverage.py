"""
Cobertura Sigfox con terreno real: el método del skill radio-planning (Siting.ts) sobre el motor de terreno de
lora_coverage.

Modelo (el de Siting.ts): Copernicus DEM GLO-30 (superficie, ~30 m), espacio libre + difracción de filo de cuchillo
del obstáculo dominante (ITU-R P.526), curvatura k = 4/3, sin pérdidas por clutter. Enlace de subida (dispositivo ->
estación base) con los valores de la zona de radio (RC2: 902.2 MHz, 22 dBm de PIRE, -134 dBm), antena omnidireccional
de 5 dBi y 1 dB de cable. Zonas por margen sobre la sensibilidad: registro o pozo (30 dB de pérdida + reserva),
interior (20 dB + reserva), exterior (solo la reserva) y límite (margen positivo, sin reserva).

Búsqueda de sitios como en el skill: alrededor del punto a cubrir, solo sitios con casas (calle residencial de
OpenStreetMap a <= 150 m), con criterio de cobertura, de objetivo o de zona; vista y margen hacia el punto con antena
de 6, 12 y 20 m, altura de antena recomendada y localidad más cercana.

A servicios externos (teselas DEM, Overpass) solo van coordenadas.
"""
from __future__ import annotations

import base64
import math
import time
from collections import OrderedDict
from concurrent.futures import (FIRST_COMPLETED, ThreadPoolExecutor, TimeoutError as FuturesTimeout,
                                wait as futures_wait)

import numpy as np

import lora_coverage as lc
from lora_coverage import CoverageError

MODEL_VERSION = "sigfox-terrain-1"

RCS = {  # zonas de radio de Sigfox (valores del skill)
    "RC2": {"label": "RC2 · México, EE. UU., Canadá y Brasil (902.2 MHz)", "freq_mhz": 902.2,
            "dev_eirp_dbm": 22.0, "sens_dbm": -134.0},
    "RC4": {"label": "RC4 · resto de Latinoamérica, Australia y Asia (920.8 MHz)", "freq_mhz": 920.8,
            "dev_eirp_dbm": 22.0, "sens_dbm": -134.0},
    "RC1": {"label": "RC1 · Europa, Medio Oriente y África (868.13 MHz)", "freq_mhz": 868.13,
            "dev_eirp_dbm": 14.0, "sens_dbm": -142.0},
}
# zonas por margen: (nombre, uso del dispositivo, pérdida por ubicación en dB); el límite no lleva reserva
TIERS = (
    ("Excelente", "registro / pozo", 30.0),
    ("Buena", "interior", 20.0),
    ("Regular", "exterior", 0.0),
    ("Límite", "exterior sin reserva", None),
)
SITUATIONS = (("exterior", 0.0), ("interior", 20.0), ("registro / pozo", 30.0))

DEFAULTS = {"rc": "RC2", "freq_mhz": 902.2, "dev_eirp_dbm": 22.0, "sens_dbm": -134.0, "g_bs_dbi": 5.0,
            "l_cable_db": 1.0, "h_bs": 12.0, "h_dev": 2.0, "reserva_db": 10.0, "radius_km": 20.0}
LIMITS = {"freq_mhz": (400, 1000), "dev_eirp_dbm": (-10, 36), "sens_dbm": (-160, -100), "g_bs_dbi": (-10, 20),
          "l_cable_db": (0, 20), "h_bs": (1, 300), "h_dev": (0.5, 30), "reserva_db": (0, 30), "radius_km": (2, 40)}
EQUIPMENT = {
    "estacion": "Estación base Sigfox (sensibilidad de la zona de radio)",
    "antena": "Omnidireccional, 5 dBi",
    "cable": "Cable y conectores, 1 dB",
}
MAST_HEIGHTS = (6.0, 12.0, 20.0)   # alturas de antena que reporta el skill
MAST_MAX = 150.0
GUARD = 25.0                       # m junto a cada extremo donde no se buscan obstáculos (Siting.ts)
SEARCH_KM = {"default": 8.0, "min": 1.0, "max": 15.0}
ZONE_KM = 12.0                     # zona de interés alrededor del punto (viewshed de 12 km de Siting.ts)
MODES = {
    "cobertura": "Cubrir el punto y la mayor zona",
    "objetivos": "Solo el punto (mejor margen)",
    "zona": "La mayor zona, sin punto obligado",
}
PROFILE_KM = 10.0                  # perfiles hacia los cuatro rumbos cuando no hay búsqueda
PROFILE_LIMITS_KM = (0.5, 30.0)
MAX_PROFILE_TARGETS = 6
N_FINALISTS, N_SITES = 5, 3
STREETS_BUDGET_S = 45.0
PLACE_RANK = {"city": 0, "town": 1, "suburb": 2, "village": 3, "quarter": 4, "neighbourhood": 4, "hamlet": 5,
              "locality": 6, "isolated_dwelling": 7}
PLACE_ES = {"city": "ciudad", "town": "pueblo", "village": "localidad", "hamlet": "caserío", "suburb": "colonia",
            "neighbourhood": "colonia", "quarter": "barrio", "locality": "paraje",
            "isolated_dwelling": "vivienda aislada"}


# ─── Parámetros y presupuesto ──────────────────────────────────────────────────

def normalize(raw: dict | None) -> dict:
    p = dict(DEFAULTS)
    for k, v in (raw or {}).items():
        if k in DEFAULTS and v is not None and v != "":
            p[k] = v
    if not isinstance(p["rc"], str) or p["rc"] not in RCS:
        raise CoverageError(f"Zona de radio inválida: {p['rc']!r} (opciones: {', '.join(RCS)})")
    for k, (lo, hi) in LIMITS.items():
        try:
            x = float(p[k])
        except (TypeError, ValueError):
            raise CoverageError(f"Valor inválido para {k}: {p[k]!r}")
        if not math.isfinite(x) or not lo <= x <= hi:
            raise CoverageError(f"{k} fuera de rango ({lo} a {hi}): {p[k]}")
        p[k] = x
    return p


def _engine(p: dict) -> dict:
    """Parámetros con los nombres del motor de lora_coverage: entorno 'los' = espacio libre + difracción."""
    return {"freq_mhz": p["freq_mhz"], "env": "los", "h_gw": p["h_bs"], "h_dev": p["h_dev"],
            "dev_eirp_dbm": p["dev_eirp_dbm"], "g_gw_dbi": p["g_bs_dbi"], "l_cable_db": p["l_cable_db"],
            "dev_loc": "exterior"}


def _side(p: dict) -> float:
    """PIRE del dispositivo + antena de la estación - cable: lo que llega antes de la pérdida del trayecto."""
    return p["dev_eirp_dbm"] + p["g_bs_dbi"] - p["l_cable_db"]


def thresholds(p: dict) -> list[float]:
    """Margen mínimo (dB) de cada zona."""
    return [0.0 if loss is None else loss + p["reserva_db"] for _, _, loss in TIERS]


def assign_tiers(margin, p: dict) -> np.ndarray:
    """Índice de la mejor zona (0 = registro / pozo) o -1 sin cobertura (margen negativo)."""
    thr = thresholds(p)
    out = np.full(np.shape(margin), -1, dtype=np.int8)
    for k in reversed(range(len(thr))):
        out[np.asarray(margin) >= thr[k]] = k
    return out


def zone_of(margin: float, p: dict) -> dict | None:
    k = int(assign_tiers(np.array([margin]), p)[0])
    if k < 0:
        return None
    name, uso, _ = TIERS[k]
    return {"k": k, "name": name, "uso": uso, "margen_min_db": thresholds(p)[k], "color": lc.TIER_COLORS[k]}


def link_budget(p: dict) -> dict:
    side = _side(p)
    thr = thresholds(p)
    rows = []
    for k, (name, uso, loss) in enumerate(TIERS):
        rows.append({"k": k, "zona": name, "uso": uso, "perdida_ubicacion_db": loss or 0.0,
                     "reserva_db": 0.0 if loss is None else p["reserva_db"], "margen_min_db": thr[k],
                     "perdida_max_db": round(side - p["sens_dbm"] - thr[k], 1)})
    return {"pire_dispositivo_dbm": p["dev_eirp_dbm"], "ganancia_antena_dbi": p["g_bs_dbi"],
            "perdida_cable_db": p["l_cable_db"], "sensibilidad_dbm": p["sens_dbm"], "reserva_db": p["reserva_db"],
            "perdida_max_sin_margen_db": round(side - p["sens_dbm"], 1), "por_zona": rows}


def _assumptions(p: dict) -> list[str]:
    thr = thresholds(p)
    rc = RCS[p["rc"]]
    return [
        "Método del skill radio-planning (Siting.ts): terreno Copernicus DEM GLO-30, modelo de SUPERFICIE (incluye "
        "edificios y árboles grandes, promediados a ~30 m); espacio libre + difracción de filo de cuchillo del obstáculo "
        "dominante (ITU-R P.526); curvatura de la Tierra k = 4/3; sin pérdidas por edificios ni vegetación aparte.",
        f"Enlace de subida (dispositivo → estación base): PIRE {p['dev_eirp_dbm']:g} dBm, antena de la estación "
        f"{p['g_bs_dbi']:g} dBi, cable {p['l_cable_db']:g} dB, sensibilidad {p['sens_dbm']:g} dBm, {p['freq_mhz']:g} MHz "
        f"({p['rc']}; valores de referencia de la zona: {rc['dev_eirp_dbm']:g} dBm y {rc['sens_dbm']:g} dBm).",
        f"Zonas por margen sobre la sensibilidad: registro o pozo ≥ {thr[0]:g} dB (30 dB de pérdida + "
        f"{p['reserva_db']:g} de reserva), interior ≥ {thr[1]:g} dB (20 + {p['reserva_db']:g}), exterior ≥ {thr[2]:g} dB "
        f"(la reserva) y límite de 0 a {thr[2]:g} dB (exterior sin reserva). Margen ≥ 0 dB = cubierto.",
        "Contra la predicción de Sigfox, este modelo quedó 1 a 2 dB por arriba con vista directa y 14 a 21 dB por "
        "debajo con el enlace tapado por un cerro: las zonas obstruidas pueden estar mejor de lo que se ve aquí. El "
        "margen que cuenta es el del radio planning de Sigfox.",
        "Un solo sitio: no incluye las otras estaciones de la red ni cuántas respaldan cada punto (una sola = sin "
        "respaldo); eso lo mide el forecast de Sigfox.",
        "Alcance típico: mediana, entre todas las direcciones, de la distancia con cobertura continua desde la estación; "
        "el máximo incluye zonas aisladas (laderas con vista directa).",
        "La altura de antena se suma a la superficie del modelo: en un edificio grande el techo ya puede estar incluido "
        "y conviene poner solo la altura del mástil.",
    ]


# ─── Enlace punto a punto sobre un terreno cargado ─────────────────────────────

def _verdict(ratio: float) -> str:
    return ("LIBRE (línea de vista + 60 % Fresnel)" if ratio >= 0.6
            else "LÍNEA DE VISTA, Fresnel invadido" if ratio >= 0 else "OBSTRUIDO")


def _vshort(v: str) -> str:
    return "libre" if v.startswith("LIBRE") else "Fresnel invadido" if v.startswith("LÍNEA") else "obstruido"


class _Link:
    """Perfil estación -> dispositivo con despeje, difracción y margen para cualquier altura de antena."""

    def __init__(self, dem: "lc.Dem", bs_lat: float, bs_lon: float, dev_lat: float, dev_lon: float, p: dict,
                 max_pts: int = 1500):
        d = lc.distance_m(bs_lat, bs_lon, dev_lat, dev_lon)
        self.d, self.p = d, p
        self.east_u = (dev_lon - bs_lon) * lc.M_LAT * math.cos(bs_lat * lc.RAD) / d
        self.north_u = (dev_lat - bs_lat) * lc.M_LAT / d
        n = max(2, int(math.ceil(d / max(15.0, d / max_pts))))
        self.s = np.linspace(0.0, d, n + 1)
        self.lats, self.lons = lc._offset(bs_lat, bs_lon, self.east_u * self.s, self.north_u * self.s)
        self.z = dem.sample(self.lats, self.lons)
        self.lam = 299.792458 / p["freq_mhz"]
        d1 = self.s[1:-1]
        d2 = d - d1
        self.d1 = d1
        self.valid = (d1 >= GUARD) & (d2 >= GUARD)
        self.f1 = np.sqrt(np.maximum(self.lam * d1 * d2 / d, 1e-9))
        self.terr = self.z[1:-1] + d1 * d2 / (2 * lc.KRE)
        self.fspl = float(lc.fspl_db(np.array([d]), p["freq_mhz"])[0])

    def at(self, h: float) -> dict:
        zs, zp = self.z[0] + h, self.z[-1] + self.p["h_dev"]
        c = zs + (zp - zs) * self.d1 / self.d - self.terr
        q = np.where(self.valid, c / self.f1, np.inf)
        i, ratio = -1, math.inf
        if q.size and np.isfinite(q).any():
            i = int(np.argmin(q))
            ratio = float(q[i])
        j = float(lc.knife_db(np.array([-math.sqrt(2) * ratio if math.isfinite(ratio) else -1e3]))[0])
        rssi = _side(self.p) - self.fspl - j
        return {"h": h, "ratio": ratio, "i": i, "c": float(c[i]) if i >= 0 else None, "j": j, "rssi": rssi,
                "margin": rssi - self.p["sens_dbm"]}

    def mast(self, min_ratio: float) -> float | None:
        for h in np.arange(1.0, MAST_MAX + 0.25, 0.5):
            if self.at(float(h))["ratio"] >= min_ratio:
                return float(h)
        return None

    def obstacle(self, a: dict) -> dict | None:
        if a["i"] < 0 or a["ratio"] >= 0.6:
            return None
        i = a["i"]
        return {"dist_desde_gateway_m": round(float(self.d1[i])), "cota_terreno_msnm": round(float(self.z[1:-1][i]), 1),
                "despeje_linea_vista_m": round(a["c"], 1), "falta_para_60pct_fresnel_m": round(0.6 * float(self.f1[i]) - a["c"], 1),
                "lat": round(float(self.lats[1:-1][i]), 6), "lon": round(float(self.lons[1:-1][i]), 6)}

    def summary(self, h: float) -> dict:
        a = self.at(h)
        z = zone_of(a["margin"], self.p)
        return {"mastil_m": h, "veredicto": _verdict(a["ratio"]),
                "despeje_sobre_f1": round(a["ratio"], 2) if math.isfinite(a["ratio"]) else None,
                "difraccion_db": round(a["j"], 1), "rssi_dbm": round(a["rssi"], 1), "margen_db": round(a["margin"], 1),
                "zona": z["name"] if z else None, "uso": z["uso"] if z else None}

    def core(self) -> dict:
        """Resultado del enlace con la antena de los parámetros: veredicto, margen, zona, alturas y obstáculo."""
        p = self.p
        a = self.at(p["h_bs"])
        m_los, m_60 = self.mast(0.0), self.mast(0.6)
        m = a["margin"]
        return {
            "distancia_km": round(self.d / 1000, 3),
            "rumbo_deg": round((math.degrees(math.atan2(self.east_u, self.north_u)) + 360) % 360, 1),
            "veredicto": _verdict(a["ratio"]),
            "despeje_sobre_f1": round(a["ratio"], 2) if math.isfinite(a["ratio"]) else None,
            "obstaculo": self.obstacle(a),
            "rssi_previsto_dbm": round(a["rssi"], 1), "margen_db": round(m, 1), "cubierto": bool(m >= 0),
            "zona": zone_of(m, p),
            "situaciones": [{"uso": uso, "perdida_db": loss, "margen_db": round(m - loss, 1),
                             "minimo_db": p["reserva_db"], "ok": bool(m - loss >= p["reserva_db"])}
                            for uso, loss in SITUATIONS],
            "por_altura": [self.summary(h) for h in sorted({*MAST_HEIGHTS, p["h_bs"]})],
            "mastil_para_linea_vista_m": m_los, "mastil_para_60pct_fresnel_m": m_60,
            "mastil_recomendado_m": m_60 if m_60 is not None else m_los,
            "perdidas_db": {
                "espacio_libre": round(self.fspl, 1), "difraccion": round(a["j"], 1),
                "total_trayecto": round(self.fspl + a["j"], 1),
                "modelo_aplicado": "Espacio libre + difracción del obstáculo dominante (método del skill)",
                "hata": None, "exceso_difraccion": None, "rama_sin_vista": None, "rama_vista_directa": None,
                "entorno_dispositivo": 0.0, "ubicacion_dispositivo": 0.0,
            },
        }

    def profile(self) -> dict:
        p, d, s, z = self.p, self.d, self.s, self.z
        zs, zp = z[0] + p["h_bs"], z[-1] + p["h_dev"]
        idx = np.unique(np.linspace(0, len(s) - 1, min(len(s), 300)).round().astype(int))
        los = zs + (zp - zs) * s / d
        f1 = np.sqrt(np.maximum(self.lam * s * (d - s) / d, 0.0))
        bulge = s * (d - s) / (2 * lc.KRE)
        r = lambda a: [round(float(x), 1) for x in a[idx]]  # noqa: E731
        return {"dist_km": [round(float(x) / 1000, 3) for x in s[idx]], "terreno_m": r(z), "terreno_curvo_m": r(z + bulge),
                "linea_vista_m": r(los), "fresnel60_m": r(los - 0.6 * f1), "fresnel_m": r(los - f1)}


def _link_output(lk: _Link, p: dict) -> dict:
    out = {"version": MODEL_VERSION, "tech": "sigfox",
           "gateway": {"lat": round(float(lk.lats[0]), 6), "lon": round(float(lk.lons[0]), 6),
                       "elev_msnm": round(float(lk.z[0]), 1), "h_m": p["h_bs"], "altura_efectiva_m": None},
           "dispositivo": {"lat": round(float(lk.lats[-1]), 6), "lon": round(float(lk.lons[-1]), 6),
                           "elev_msnm": round(float(lk.z[-1]), 1), "h_m": p["h_dev"]}}
    out.update(lk.core())
    out.update({"mejor_sf": None, "rssi_solo_terreno_dbm": out["rssi_previsto_dbm"], "perfil": lk.profile(),
                "params": p})
    return out


def analyze_link(bs_lat, bs_lon, dev_lat, dev_lon, raw_params: dict | None) -> dict:
    p = normalize(raw_params)
    bs_lat, bs_lon = lc.parse_point(bs_lat, bs_lon, "la estación")
    dev_lat, dev_lon = lc.parse_point(dev_lat, dev_lon, "el dispositivo")
    d = lc.distance_m(bs_lat, bs_lon, dev_lat, dev_lon)
    if d < 30:
        raise CoverageError("El punto está a menos de 30 m de la estación")
    if d > 80000:
        raise CoverageError("El enlace mide más de 80 km; acorta la distancia")
    t0 = time.time()
    dem = lc.Dem(*lc._bbox_along(bs_lat, bs_lon, [(dev_lat, dev_lon)]))
    out = _link_output(_Link(dem, bs_lat, bs_lon, dev_lat, dev_lon, p), p)
    out["supuestos"] = _assumptions(p)[:3]
    out["segundos"] = round(time.time() - t0, 1)
    return out


# ─── Cobertura alrededor de un sitio ───────────────────────────────────────────

def compute_coverage(lat, lon, raw_params: dict | None) -> dict:
    p = normalize(raw_params)
    lat, lon = lc.parse_point(lat, lon, "el sitio")
    key = lc._cache_key("sfx-cov", MODEL_VERSION, round(lat, 6), round(lon, 6), p)
    hit = lc._cache_get(key)
    if hit:
        return {**hit, "cache": True}
    with lc._compute_lock:
        hit = lc._cache_get(key)
        if hit:
            return {**hit, "cache": True}
        res = _compute_coverage(lat, lon, p)
        lc._cache_put(key, res)
    return {**res, "cache": False}


def _compute_coverage(lat: float, lon: float, p: dict) -> dict:
    t0 = time.time()
    e = _engine(p)
    R = p["radius_km"] * 1000.0
    L = max(R, lc.HAAT_BAND[1])
    step = max(30.0, R / 400.0)
    dem = lc.Dem(*lc._bbox_along(lat, lon, [lc._offset(lat, lon, L, L), lc._offset(lat, lon, -L, -L)]))
    t_dem = time.time() - t0
    pol = lc._polar_many(dem, lat, lon, e, lc.N_RAYS, step, R)
    D, theta = pol["D"], pol["theta"]
    margin = pol["rssi"][0] - p["sens_dbm"]
    ratio, hb, z0 = pol["ratio"][0], pol["hb"][0], float(pol["z0"][0])
    thr = thresholds(p)
    tier = assign_tiers(margin, p)

    edges = np.concatenate([[0.0], (D[:-1] + D[1:]) / 2, [R]])
    ring = (math.pi / lc.N_RAYS) * (edges[1:] ** 2 - edges[:-1] ** 2)
    side = _side(p)
    tiers_out = []
    for k, (name, uso, loss) in enumerate(TIERS):
        cov = (tier >= 0) & (tier <= k)
        reach_any = np.where(cov, D[None, :], 0.0).max(axis=1)
        reach_cont = lc._continuous_reach(cov, D)
        max_loss = side - p["sens_dbm"] - thr[k]
        area = float((cov * ring[None, :]).sum())
        tiers_out.append({
            "k": k, "name": name, "uso": uso, "sf_label": f"{uso} · ≥ {thr[k]:g} dB", "dr": None,
            "color": lc.TIER_COLORS[k], "margen_min_db": thr[k], "perdida_ubicacion_db": loss or 0.0,
            "perdida_max_db": round(max_loss, 1), "area_km2": round(area / 1e6, 2),
            "alcance_tipico_km": round(float(np.median(reach_cont)) / 1000, 2),
            "alcance_max_km": round(float(reach_any.max()) / 1000, 2),
            "radio_equivalente_km": round(math.sqrt(area / math.pi) / 1000, 2),
            "alcance_sin_terreno_km": round(lc.flat_reach_km(e, max_loss), 2),
        })

    # con este modelo casi todo el círculo tiene margen positivo: el alcance por rumbo y el límite se miden en
    # exterior con reserva (y en interior), que sí distinguen direcciones
    cov_all = tier >= 0
    cov_ext = (tier >= 0) & (tier <= 2)
    cov_int = (tier >= 0) & (tier <= 1)
    reach_c = lc._continuous_reach(cov_ext, D)
    reach_a = np.where(cov_ext, D[None, :], 0.0).max(axis=1)
    reach_ic = lc._continuous_reach(cov_int, D)
    reach_ia = np.where(cov_int, D[None, :], 0.0).max(axis=1)
    sector = np.floor(((np.degrees(theta) + 22.5) % 360) / 45).astype(int)
    por_rumbo = []
    for k, name in enumerate(lc.COMPASS8):
        m = sector == k
        por_rumbo.append({"rumbo": name, "alcance_tipico_km": round(float(np.median(reach_c[m])) / 1000, 2),
                          "alcance_max_km": round(float(reach_a[m].max()) / 1000, 2),
                          "area_km2": round(float((cov_ext[m] * ring[None, :]).sum()) / 1e6, 2),
                          "interior_tipico_km": round(float(np.median(reach_ic[m])) / 1000, 2),
                          "interior_max_km": round(float(reach_ia[m].max()) / 1000, 2),
                          "interior_km2": round(float((cov_int[m] * ring[None, :]).sum()) / 1e6, 2)})

    limite = None
    i_lim = int(np.argmax(reach_c))
    d_lim = float(reach_c[i_lim])
    if d_lim > 0:
        az = float(theta[i_lim])
        la, lo = lc._offset(lat, lon, math.sin(az) * d_lim, math.cos(az) * d_lim)
        limite = {"lat": round(float(la), 6), "lon": round(float(lo), 6), "dist_km": round(d_lim / 1000, 2),
                  "rumbo_deg": round(math.degrees(az) % 360, 1), "rumbo": lc._compass(math.degrees(az)),
                  "borde_del_analisis": bool(d_lim >= R - 1.5 * step), "zona": "exterior con reserva"}

    # imagen: margen interpolado en (rumbo, distancia) y clasificado por píxel
    N = int(np.clip(round(2 * R / 50.0), 300, 800))
    px = 2 * R / N
    xs = -R + (np.arange(N) + 0.5) * px
    ys = R - (np.arange(N) + 0.5) * px
    X, Y = np.meshgrid(xs, ys)
    dist = np.hypot(X, Y)
    fr_ = np.mod(np.arctan2(X, Y), 2 * math.pi) / (2 * math.pi / lc.N_RAYS)
    r0 = np.floor(fr_).astype(np.int64) % lc.N_RAYS
    r1 = (r0 + 1) % lc.N_RAYS
    wr = fr_ - np.floor(fr_)
    fk = np.interp(dist, D, np.arange(len(D), dtype=float))
    k0 = np.floor(fk).astype(np.int64)
    k1 = np.minimum(k0 + 1, len(D) - 1)
    wk = fk - k0
    v = ((margin[r0, k0] * (1 - wk) + margin[r0, k1] * wk) * (1 - wr)
         + (margin[r1, k0] * (1 - wk) + margin[r1, k1] * wk) * wr)
    tier_px = assign_tiers(v, p)
    tier_px[dist > R] = -1
    img = np.zeros((N, N, 4), dtype=np.uint8)
    for k in range(len(TIERS)):
        m = tier_px == k
        img[m, :3] = lc._hex_rgb(lc.TIER_COLORS[k])
        img[m, 3] = 255
    dlat = R / lc.M_LAT
    dlon = R / (lc.M_LAT * math.cos(lat * lc.RAD))
    covered_area = float((cov_all * ring[None, :]).sum())

    return {
        "version": MODEL_VERSION, "tech": "sigfox",
        "site": {"lat": round(lat, 6), "lon": round(lon, 6), "elev_msnm": round(z0, 1), "h_gw_m": p["h_bs"],
                 "altura_efectiva_m": {"media": round(float(hb.mean()), 1), "min": round(float(hb.min()), 1),
                                       "max": round(float(hb.max()), 1)}},
        "params": p,
        "image": {"png_base64": base64.b64encode(lc._png_rgba(img)).decode(),
                  "bounds": [[lat - dlat, lon - dlon], [lat + dlat, lon + dlon]], "size": N},
        "tiers": tiers_out,
        "por_rumbo": por_rumbo,
        "limite_cobertura": limite,
        "link_budget": link_budget(p),
        "stats": {
            "area_analizada_km2": round(math.pi * R * R / 1e6, 1),
            "area_cubierta_km2": round(covered_area / 1e6, 2),
            "area_cubierta_pct": round(covered_area / (math.pi * R * R) * 100, 1),
            "area_con_reserva_km2": tiers_out[2]["area_km2"], "area_interior_km2": tiers_out[1]["area_km2"],
            "area_registro_km2": tiers_out[0]["area_km2"],
            "area_con_linea_de_vista_pct": round(float(((ratio >= 0) * ring[None, :]).sum())
                                                 / float(ring.sum() * lc.N_RAYS) * 100, 1),
            "radiales": lc.N_RAYS, "paso_m": round(step, 1), "pixel_m": round(px, 1),
        },
        "dem": {"teselas": dem.tiles, "teselas_mar": dem.sea, "segundos_terreno": round(t_dem, 1)},
        "supuestos": _assumptions(p),
        "segundos": round(time.time() - t0, 1),
    }


# ─── Perfiles del terreno (orografía) ──────────────────────────────────────────

def orography(lat, lon, raw_params: dict | None, dist_km=None, targets: list | None = None) -> dict:
    """Perfiles desde el sitio hacia otros puntos (punto a cubrir, sitios propuestos, límite de la cobertura); sin
    targets, hacia N, E, S y O a dist_km (por omisión PROFILE_KM)."""
    p = normalize(raw_params)
    lat, lon = lc.parse_point(lat, lon, "el sitio")
    pts, km = [], None
    if targets:
        if not isinstance(targets, list) or len(targets) > MAX_PROFILE_TARGETS:
            raise CoverageError(f"Se aceptan hasta {MAX_PROFILE_TARGETS} puntos para los perfiles")
        for t in targets:
            if not isinstance(t, dict):
                raise CoverageError("Punto de perfil inválido")
            tlat, tlon = lc.parse_point(t.get("lat"), t.get("lon"), "un punto del perfil")
            if lc.distance_m(lat, lon, tlat, tlon) < 30:
                continue
            if lc.distance_m(lat, lon, tlat, tlon) > 80000:
                raise CoverageError("Un punto del perfil está a más de 80 km del sitio")
            label = str(t.get("etiqueta") or t.get("clave") or "Punto")[:60]
            pts.append((str(t.get("clave") or "")[:3], label, str(t.get("nombre") or label.lower())[:60],
                        str(t.get("tipo") or "punto")[:12], tlat, tlon))
        if not pts:
            raise CoverageError("Ningún punto de perfil está a más de 30 m del sitio")
        criterio = "puntos elegidos"
    else:
        if dist_km in (None, "", 0, "auto"):
            km, criterio = PROFILE_KM, "distancia de referencia para Sigfox"
        else:
            try:
                km = float(dist_km)
            except (TypeError, ValueError):
                raise CoverageError("Distancia de los perfiles inválida")
            if not (PROFILE_LIMITS_KM[0] <= km <= PROFILE_LIMITS_KM[1]):
                raise CoverageError(f"La distancia de los perfiles debe estar entre {PROFILE_LIMITS_KM[0]:g} y "
                                    f"{PROFILE_LIMITS_KM[1]:g} km")
            criterio = "distancia elegida"
        for code, name, az in lc.OROGRAPHY_DIRS:
            dlat, dlon = lc._offset(lat, lon, math.sin(az * lc.RAD) * km * 1000.0, math.cos(az * lc.RAD) * km * 1000.0)
            pts.append((code, f"{name.capitalize()} ({km:g} km)", f"el {name}", "cardinal", float(dlat), float(dlon)))
    t0 = time.time()
    dem = lc.Dem(*lc._bbox_along(lat, lon, [(x[4], x[5]) for x in pts]))
    items = []
    for clave, label, name, tipo, tlat, tlon in pts:
        a = _link_output(_Link(dem, lat, lon, tlat, tlon, p), p)
        terr, dist = a["perfil"]["terreno_m"], a["perfil"]["dist_km"]
        site_z = a["gateway"]["elev_msnm"]
        i_max = int(np.argmax(terr[1:])) + 1 if len(terr) > 1 else 0
        a.update({
            "clave": clave, "etiqueta": label, "nombre": name, "tipo": tipo, "rumbo": lc._compass(a["rumbo_deg"]),
            "relieve": {"cota_sitio_msnm": site_z, "cota_extremo_msnm": a["dispositivo"]["elev_msnm"],
                        "cota_max_msnm": round(float(terr[i_max]), 1), "cota_max_a_km": round(float(dist[i_max]), 2),
                        "cota_min_msnm": round(float(min(terr)), 1),
                        "desnivel_max_m": round(float(terr[i_max]) - site_z, 1)},
        })
        items.append(a)
    return {"version": MODEL_VERSION, "tech": "sigfox", "centro": {"lat": lat, "lon": lon}, "dist_km": km,
            "criterio": criterio, "params": p, "items": items, "segundos": round(time.time() - t0, 1)}


# ─── Localidades de OpenStreetMap ──────────────────────────────────────────────

_places_cache: "OrderedDict[tuple, list]" = OrderedDict()


def _overpass_first(query: str, budget_s: float) -> tuple[dict | None, str | None]:
    """Primera respuesta válida de los espejos públicos de Overpass, consultados en paralelo."""
    deadline = time.time() + budget_s
    errs: list[str] = []
    pool = ThreadPoolExecutor(max_workers=len(lc.OVERPASS_URLS), thread_name_prefix="overpass-sfx")
    try:
        pending = {pool.submit(lc._overpass_try, u, query, max(5.0, budget_s - 1)) for u in lc.OVERPASS_URLS}
        while pending:
            done, pending = futures_wait(pending, timeout=max(0.1, deadline - time.time()), return_when=FIRST_COMPLETED)
            if not done:
                errs.append("tiempo agotado")
                break
            for f in done:
                data, err = f.result()
                if data is not None:
                    return data, None
                errs.append(err or "sin respuesta")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return None, "servidores de Overpass " + " / ".join(dict.fromkeys(errs or ["sin respuesta"]))


def _places(lat0: float, lon0: float, radius_m: float, budget_s: float = 25.0) -> tuple[list | None, str | None]:
    """Localidades con nombre (lat, lon, nombre, tipo) en un radio. A Overpass solo va el círculo de búsqueda."""
    key = (round(lat0, 4), round(lon0, 4), int(radius_m))
    if key in _places_cache:
        _places_cache.move_to_end(key)
        return _places_cache[key], None
    types = "|".join(PLACE_ES)
    query = (f'[out:json][timeout:20];node["place"~"^({types})$"]["name"]'
             f'(around:{radius_m:.0f},{lat0:.5f},{lon0:.5f});out qt;')
    data, err = _overpass_first(query, budget_s)
    if data is None:
        return None, err
    out = []
    for el in data.get("elements", []):
        tags = el.get("tags") or {}
        if "lat" in el and "lon" in el and tags.get("name"):
            out.append((float(el["lat"]), float(el["lon"]), str(tags["name"])[:60], str(tags.get("place", ""))))
    _places_cache[key] = out
    while len(_places_cache) > 8:
        _places_cache.popitem(last=False)
    return out, None


def _nearest_place(places: list | None, lat: float, lon: float) -> dict | None:
    if not places:
        return None
    best = min(places, key=lambda x: lc.distance_m(lat, lon, x[0], x[1]))
    return {"nombre": best[2], "tipo": PLACE_ES.get(best[3], best[3]),
            "dist_m": int(round(lc.distance_m(lat, lon, best[0], best[1])))}


# ─── Búsqueda de sitios (Siting.ts) ────────────────────────────────────────────

def _metrics(pol: dict, p: dict, R_pol: float, R_zone: float, off_e: np.ndarray, off_n: np.ndarray) -> dict:
    """Métricas por sitio dentro de la zona de interés (círculo de radio R_zone alrededor del punto indicado), para
    comparar a todos los candidatos sobre la misma zona. Áreas por situación: registro / pozo, interior, exterior
    (con la reserva) y cualquier margen positivo. 'area' = promedio de las tres situaciones: premia la vista directa,
    como el viewshed de Siting.ts, sin dejar de contar la cobertura por difracción."""
    D, theta = pol["D"], pol["theta"]
    n_sites, n_rays, _ = pol["rssi"].shape
    tier = assign_tiers(pol["rssi"] - p["sens_dbm"], p)
    edges = np.concatenate([[0.0], (D[:-1] + D[1:]) / 2, [R_pol]])
    ring = ((math.pi / n_rays) * (edges[1:] ** 2 - edges[:-1] ** 2)).astype(np.float32)
    xe = (off_e[:, None, None] + np.sin(theta)[None, :, None] * D[None, None, :]).astype(np.float32)
    yn = (off_n[:, None, None] + np.cos(theta)[None, :, None] * D[None, None, :]).astype(np.float32)
    w = ring[None, None, :] * ((xe ** 2 + yn ** 2) <= R_zone * R_zone)
    del xe, yn
    # cada celda polar cuenta completa aunque cruce el borde de la zona: se reescala para que sume el área de la zona
    w *= np.float32(math.pi * R_zone * R_zone) / np.maximum(w.sum(axis=(1, 2), keepdims=True), np.float32(1.0))
    a = [(((tier >= 0) & (tier <= k)) * w).sum(axis=(1, 2)) / 1e6 for k in range(len(TIERS))]
    ext = (tier >= 0) & (tier <= 2)
    reach = lc._continuous_reach(ext.reshape(n_sites * n_rays, -1), D).reshape(n_sites, n_rays)
    return {
        "reg": a[0], "int": a[1], "ext": a[2], "any": a[3], "area": (a[0] + a[1] + a[2]) / 3.0,
        "los": ((pol["ratio"] >= 0) * w).sum(axis=(1, 2)) / np.maximum(w.sum(axis=(1, 2)), 1.0) * 100,
        "reach_typ": np.median(reach, axis=1) / 1000,
        "reach_max": np.where(ext, D[None, None, :], 0.0).max(axis=(1, 2)) / 1000,
        "z0": pol["z0"],
    }


def _zone_cells(R_zone: float) -> tuple[np.ndarray, np.ndarray, float]:
    gz = max(150.0, R_zone / 50.0)
    k = int(R_zone // gz)
    E, N = np.meshgrid(np.arange(-k, k + 1) * gz, np.arange(-k, k + 1) * gz)
    m = E ** 2 + N ** 2 <= R_zone ** 2
    return E[m].ravel(), N[m].ravel(), gz


def _zone_cover(pol: dict, p: dict, off_e, off_n, ze: np.ndarray, zn: np.ndarray) -> np.ndarray:
    """Nivel de cobertura de cada celda de la zona desde cada sitio (radial y punto de control más cercanos de su
    malla polar): cuántas situaciones cubre, 3 = registro / pozo, interior y exterior; 2 = interior y exterior;
    1 = solo exterior con reserva; 0 = ninguna."""
    D, theta = pol["D"], pol["theta"]
    n_rays = len(theta)
    tier = assign_tiers(pol["rssi"] - p["sens_dbm"], p)
    level = np.where((tier >= 0) & (tier <= 2), 3 - tier, 0).astype(np.uint8)
    out = np.zeros((len(off_e), len(ze)), dtype=np.uint8)
    lim = D[-1] + pol["step"] * 2
    for i in range(len(off_e)):
        de, dn = ze - off_e[i], zn - off_n[i]
        d = np.hypot(de, dn)
        ri = np.round(np.mod(np.arctan2(de, dn), 2 * math.pi) / (2 * math.pi / n_rays)).astype(np.int64) % n_rays
        ki = np.clip(np.searchsorted(D, d), 0, len(D) - 1)
        out[i] = np.where(d <= lim, level[i, ri, ki], 0)
    return out


def _zone_pct(level: np.ndarray, weight: np.ndarray) -> dict:
    """Porcentaje de la zona (ponderada) cubierto en cada situación, y el promedio de las tres."""
    tot = float(weight.sum()) or 1.0
    o = {k: round(float(((level >= n) * weight).sum()) / tot * 100, 1)
         for k, n in (("exterior", 1), ("interior", 2), ("registro", 3))}
    o["promedio"] = round(float((level * weight).sum()) / (3 * tot) * 100, 1)
    return o


def _polar_margin(pol: dict, p: dict, off_e, off_n, pe: np.ndarray, pn: np.ndarray) -> np.ndarray:
    """Margen previsto (dB) en puntos sueltos desde cada sitio: radial y punto de control más cercanos de su malla
    polar (NaN fuera del radio calculado)."""
    D, theta = pol["D"], pol["theta"]
    n_rays = len(theta)
    out = np.full((len(off_e), len(pe)), np.nan)
    lim = D[-1] + pol["step"] * 2
    for i in range(len(off_e)):
        de, dn = pe - off_e[i], pn - off_n[i]
        d = np.hypot(de, dn)
        ri = np.round(np.mod(np.arctan2(de, dn), 2 * math.pi) / (2 * math.pi / n_rays)).astype(np.int64) % n_rays
        ki = np.clip(np.searchsorted(D, d), 0, len(D) - 1)
        out[i] = np.where(d <= lim, pol["rssi"][i, ri, ki] - p["sens_dbm"], np.nan)
    return out


def _links_to(dem, lats, lons, lat0: float, lon0: float, p: dict) -> dict:
    """Margen y despeje de cada candidato hacia el punto indicado (NaN en el propio punto)."""
    n = len(lats)
    margin, ratio, dist = np.full(n, np.nan), np.full(n, np.nan), np.zeros(n)
    for i in range(n):
        d = lc.distance_m(float(lats[i]), float(lons[i]), lat0, lon0)
        dist[i] = d
        if d < 30:
            continue
        a = _Link(dem, float(lats[i]), float(lons[i]), lat0, lon0, p, max_pts=400).at(p["h_bs"])
        margin[i], ratio[i] = a["margin"], a["ratio"]
    return {"margin": margin, "ratio": ratio, "dist": dist}


def _score(modo: str, met: dict, lk: dict | None) -> np.ndarray:
    """Puntaje de Siting.ts. cobertura: zona cubierta x calidad de la vista al punto x penalización por distancia;
    objetivos: margen en el punto; zona: zona cubierta (la selección final es voraz, ver _greedy)."""
    area = met["area"]
    if modo == "zona" or lk is None:
        return area.copy()
    q = np.where(np.isnan(lk["ratio"]), np.inf, lk["ratio"])
    j = lc.knife_db(-math.sqrt(2) * np.where(np.isfinite(q), q, 1e3))
    linkq = np.where(q >= 0.6, 1.0, np.where(q >= 0, 0.85, np.maximum(0.0, 0.5 - j / 50.0)))
    far = np.clip(1.0 - 0.15 * np.maximum(0.0, lk["dist"] / 1000.0 - 5.0), 0.0, 1.0)
    if modo == "cobertura":
        return area * linkq * far
    return np.where(np.isnan(lk["margin"]), -np.inf, lk["margin"]) + 1e-4 * area


def _greedy(cover: np.ndarray, weight: np.ndarray, eligible: np.ndarray, ce, cn, sep: float, n: int) -> list:
    """Modo zona (Siting.ts): cada sitio elegido es el que más zona NUEVA cubre, dado lo ya cubierto (cuenta cada
    situación que mejora: una celda que ya tenía exterior y ahora gana interior suma)."""
    covered = np.zeros(cover.shape[1], dtype=np.int16)
    out: list[int] = []
    for _ in range(n):
        gain = (np.maximum(cover.astype(np.int16) - covered[None, :], 0) * weight[None, :]).sum(axis=1)
        ok = eligible.copy()
        for j in out:
            ok &= np.hypot(ce - ce[j], cn - cn[j]) >= sep
        if not ok.any():
            break
        i = int(np.argmax(np.where(ok, gain, -1.0)))
        if gain[i] <= 0:
            break
        out.append(i)
        covered = np.maximum(covered, cover[i])
    return out


def validate_search(lat, lon, raw_params: dict | None, search_km, modo="cobertura"):
    p = normalize(raw_params)
    lat, lon = lc.parse_point(lat, lon, "el punto a cubrir")
    try:
        km = float(search_km)
    except (TypeError, ValueError):
        raise CoverageError("Radio de búsqueda inválido")
    if not (math.isfinite(km) and SEARCH_KM["min"] <= km <= SEARCH_KM["max"]):
        raise CoverageError(f"El radio de búsqueda debe estar entre {SEARCH_KM['min']:g} y {SEARCH_KM['max']:g} km")
    if modo not in MODES:
        raise CoverageError(f"Criterio de búsqueda inválido: {modo!r} (opciones: {', '.join(MODES)})")
    return lat, lon, p, km, modo


def search_sites(lat, lon, raw_params: dict | None, search_km=SEARCH_KM["default"], modo="cobertura",
                 progress=None) -> dict:
    """Los tres mejores sitios con casas para la estación base alrededor del punto a cubrir (Siting.ts)."""
    lat, lon, p, km, modo = validate_search(lat, lon, raw_params, search_km, modo)
    prog = progress or (lambda stage, frac: None)
    key = lc._cache_key("sfx-search", MODEL_VERSION, round(lat, 6), round(lon, 6), p, km, modo)
    hit = lc._cache_get(key)
    if hit:
        return {**hit, "cache": True}
    prog("En espera de otro cálculo en curso…", 0.0)
    with lc._compute_lock:
        hit = lc._cache_get(key)
        if hit:
            return {**hit, "cache": True}
        res = _search(lat, lon, p, km * 1000.0, modo, prog)
        if res["calles"]["verificado"]:  # si Overpass falló, la siguiente búsqueda lo reintenta
            lc._cache_put(key, res)
    return {**res, "cache": False}


def _requirements(x: dict, p: dict, is_origin: bool, modo: str) -> list[str]:
    """Qué se requiere en el sitio (skill: altura de antena, obstáculo dominante y lo que confirma la cuadrilla)."""
    req = []
    pi = x.get("punto_indicado")
    h = p["h_bs"]
    if pi:
        r = pi.get("despeje_sobre_f1")
        rec = pi.get("mastil_recomendado_m")
        if r is not None and r >= 0.6:
            req.append(f"Con la antena a {h:g} m ya despeja el 60 % de Fresnel hacia el punto a cubrir.")
        elif rec is not None:
            what = "el 60 % de Fresnel" if pi.get("mastil_para_60pct_fresnel_m") is not None else "la línea de vista"
            req.append(f"Antena a {rec:g} m o más para despejar {what} hacia el punto a cubrir (con {h:g} m: "
                       f"{_vshort(pi['veredicto'])}, {pi['margen_db']:+.1f} dB).")
        else:
            req.append(f"Ni con {MAST_MAX:g} m de antena se despeja la vista al punto a cubrir: el enlace depende de la "
                       f"difracción ({pi['margen_db']:+.1f} dB previstos con {h:g} m).")
        ob = pi.get("obstaculo")
        if ob:
            req.append(f"Obstáculo dominante a {ob['dist_desde_gateway_m'] / 1000:.2f} km del sitio (cota "
                       f"{ob['cota_terreno_msnm']:,.0f} m s.n.m.).")
        if pi["veredicto"].startswith("OBSTRUIDO") and pi["margen_db"] >= 25:
            req.append("Obstruido pero con 25 dB o más previstos: no se descarta, va a radio planning (con la vista "
                       "tapada Sigfox suele prever más margen que este modelo).")
    if not is_origin:
        if x.get("calles_cerca") is None:
            req.append("Calles sin verificar (OpenStreetMap no respondió): revisar en la imagen satelital que haya un "
                       "inmueble con energía.")
        elif x.get("calles_cerca") is False:
            req.append("Sin calles residenciales mapeadas a 150 m: confirmar en la imagen satelital que haya un "
                       "inmueble con energía.")
    req.append("En sitio: energía, acceso, estructura para la antena y permiso del dueño; antes, mirar la imagen "
               "satelital del enlace de Maps. Un sitio de torres es el último recurso (rentar ahí es más difícil y caro).")
    return req


def _search(lat0: float, lon0: float, p: dict, Rs: float, modo: str, prog) -> dict:
    t0 = time.time()
    e = _engine(p)
    R_zone = Rs if modo == "zona" else ZONE_KM * 1000.0  # zona de interés alrededor del punto
    R_pol = min(R_zone + Rs, 30000.0)                     # cada candidato se calcula hasta cubrir toda la zona
    g = max(100.0, Rs / 12.0)                              # paso de la malla de candidatos
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sfx-osm")
    streets_job = pool.submit(lc._streets, lat0, lon0, Rs + lc.STREET_R + 2 * g, STREETS_BUDGET_S)
    places_job = pool.submit(_places, lat0, lon0, Rs + 3000.0)
    pool.shutdown(wait=False)
    ext = Rs + max(R_pol, lc.HAAT_BAND[1])
    prog("Cargando el terreno de la zona…", 0.03)
    dem = lc.Dem(*lc._bbox_along(lat0, lon0, [lc._offset(lat0, lon0, ext, ext), lc._offset(lat0, lon0, -ext, -ext)]))
    t_dem = time.time() - t0

    k = int(math.floor(Rs / g + 1e-9))
    E, N = np.meshgrid(np.arange(-k, k + 1) * g, np.arange(-k, k + 1) * g)
    keep = E ** 2 + N ** 2 <= Rs ** 2 + 1e-6
    ce, cn = E[keep].ravel(), N[keep].ravel()
    order = np.argsort(np.hypot(ce, cn), kind="stable")
    ce, cn = ce[order], cn[order]
    n_c = len(ce)
    clat, clon = lc._offset(lat0, lon0, ce, cn)

    stage = f"Evaluando {n_c} puntos candidatos con el terreno…"
    prog(stage, 0.12)
    step_c = max(60.0, R_pol / 125.0)
    pol_c = lc._polar_many(dem, clat, clon, e, lc.COARSE_RAYS, step_c, R_pol,
                           on_chunk=lambda f: prog(stage, 0.12 + 0.46 * f))
    met = _metrics(pol_c, p, R_pol, R_zone, ce, cn)
    lk = None
    if modo != "zona":
        prog("Revisando la vista de cada candidato hacia el punto…", 0.59)
        lk = _links_to(dem, clat, clon, lat0, lon0, p)
    score = _score(modo, met, lk)

    prog("Revisando calles con casas y localidades (OpenStreetMap)…", 0.65)
    try:
        pts, street_err = streets_job.result(timeout=max(1.0, STREETS_BUDGET_S - (time.time() - t0)))
    except FuturesTimeout:
        pts, street_err = None, "servidores de Overpass sin respuesta a tiempo"
    try:
        places, places_err = places_job.result(timeout=max(1.0, 30.0 - (time.time() - t0)))
    except FuturesTimeout:
        places, places_err = None, "sin respuesta a tiempo"
    casas = lc._near(pts, ce, cn, lc.STREET_R)
    use_casas = casas is not None and bool(casas[1:].any())

    notes = []
    eligible = np.isfinite(score)
    eligible[0] = False  # el punto indicado se reporta aparte
    if casas is None:
        notes.append(f"No se pudo consultar OpenStreetMap ({street_err}): los sitios no tienen verificadas las calles "
                     "con casas; revisa la imagen satelital antes de proponerlos.")
    elif use_casas:
        eligible &= casas
    else:
        notes.append("No hay calles residenciales mapeadas cerca de los candidatos: se proponen puntos sin verificar "
                     "caserío (revisa la imagen satelital).")
    if places is None:
        notes.append(f"No se pudieron consultar las localidades de OpenStreetMap ({places_err}): los sitios van sin la "
                     "localidad más cercana.")

    sep = max(2 * g, Rs / 4.0)
    ze, zn, gz = _zone_cells(R_zone)
    zone_w = np.ones(len(ze))
    zona_calles = False
    if modo == "zona":
        # Siting.ts cuenta las calles residenciales de la zona; sin calles mapeadas, toda la zona pesa igual
        if pts is not None and len(pts):
            near = lc._near(pts, ze, zn, gz * 0.75)
            if near is not None and near.sum() >= 20:
                zone_w, zona_calles = near.astype(float), True
        prog("Eligiendo sitios que se complementan…", 0.72)
        chosen = _greedy(_zone_cover(pol_c, p, ce, cn, ze, zn), zone_w, eligible, ce, cn, sep, N_SITES)
        refined = [(float(ce[i]), float(cn[i]), None if casas is None else bool(casas[i])) for i in chosen]
        finalists = chosen
        offs = []
    else:
        finalists = []
        for i in np.argsort(-np.where(np.isfinite(score), score, -1e18), kind="stable"):
            if eligible[i] and all(math.hypot(ce[i] - ce[j], cn[i] - cn[j]) >= sep for j in finalists):
                finalists.append(int(i))
                if len(finalists) == N_FINALISTS:
                    break
        prog("Afinando los mejores puntos…", 0.72)
        refined = [(float(ce[i]), float(cn[i]), None if casas is None else bool(casas[i]), float(score[i]))
                   for i in finalists]
        offs = []
        for h in (g / 2.0, g / 4.0):  # dos rondas: vecinos a g/2 y luego a g/4 del mejor
            o = [(dx, dy) for dx in (-h, 0.0, h) for dy in (-h, 0.0, h) if dx or dy]
            offs += o
            if not refined:
                break
            ne = np.array([r[0] + dx for r in refined for dx, _ in o])
            nn = np.array([r[1] + dy for r in refined for _, dy in o])
            nlat, nlon = lc._offset(lat0, lon0, ne, nn)
            nmet = _metrics(lc._polar_many(dem, nlat, nlon, e, lc.COARSE_RAYS, step_c, R_pol), p, R_pol, R_zone, ne, nn)
            nscore = _score(modo, nmet, _links_to(dem, nlat, nlon, lat0, lon0, p))
            ncasas = lc._near(pts, ne, nn, lc.STREET_R)
            for f in range(len(refined)):
                for j in sorted(range(f * len(o), (f + 1) * len(o)), key=lambda j: -nscore[j]):
                    if not nscore[j] > refined[f][3]:
                        break
                    if ne[j] ** 2 + nn[j] ** 2 > Rs ** 2 or (use_casas and not ncasas[j]):
                        continue
                    refined[f] = (float(ne[j]), float(nn[j]), None if ncasas is None else bool(ncasas[j]),
                                  float(nscore[j]))
                    break
        refined = [r[:3] for r in refined]

    # referencia: lo mejor que permite el relieve sin casas cerca (no se propone para instalar)
    ref_i = None
    if modo != "zona" and use_casas and finalists:
        mask = ~casas & np.isfinite(score)
        mask[0] = False
        if mask.any():
            j = int(np.argmax(np.where(mask, score, -np.inf)))
            top = max(score[i] for i in finalists)
            if (score[j] > top + 3.0) if modo == "objetivos" else (score[j] > 1.1 * top):
                ref_i = j

    prog("Calculando con más detalle los mejores sitios…", 0.8)
    step_f = max(40.0, R_pol / 250.0)
    fe = np.array([0.0] + [r[0] for r in refined] + ([float(ce[ref_i])] if ref_i is not None else []))
    fn = np.array([0.0] + [r[1] for r in refined] + ([float(cn[ref_i])] if ref_i is not None else []))
    flat, flon = lc._offset(lat0, lon0, fe, fn)
    pol_f = lc._polar_many(dem, flat, flon, e, lc.FINE_RAYS, step_f, R_pol)
    fm = _metrics(pol_f, p, R_pol, R_zone, fe, fn)
    fscore = _score(modo, fm, _links_to(dem, flat, flon, lat0, lon0, p) if modo != "zona" else None)
    zcov = _zone_cover(pol_f, p, fe, fn, ze, zn)
    zone_km2 = math.pi * R_zone * R_zone / 1e6
    thr = thresholds(p)
    loc = None  # localidades de OpenStreetMap dentro de la zona y su margen desde cada sitio (reporte del skill)
    if places:
        kx = lc.M_LAT * math.cos(lat0 * lc.RAD)
        pe_ = np.array([(x[1] - lon0) * kx for x in places])
        pn_ = np.array([(x[0] - lat0) * lc.M_LAT for x in places])
        idx = np.nonzero(pe_ ** 2 + pn_ ** 2 <= R_zone ** 2)[0]
        if len(idx):
            loc = {"idx": idx, "m": _polar_margin(pol_f, p, fe, fn, pe_[idx], pn_[idx])}

    prog("Cobertura con antena de 6, 12 y 20 m…", 0.88)
    by_h = {}
    for hh in MAST_HEIGHTS:
        if abs(hh - p["h_bs"]) < 1e-9:
            by_h[hh] = fm
        else:
            ph = {**p, "h_bs": hh}
            by_h[hh] = _metrics(lc._polar_many(dem, flat, flon, _engine(ph), lc.FINE_RAYS, step_f, R_pol), ph,
                                R_pol, R_zone, fe, fn)

    prog("Revisando la vista de los sitios al punto con antena de 6, 12 y 20 m…", 0.94)
    base = float(fm["area"][0])

    def site(j: int, calles, sid: int | None = None) -> dict:
        e_, n_ = float(fe[j]), float(fn[j])
        la, lo = float(flat[j]), float(flon[j])
        d = math.hypot(e_, n_)
        a = float(fm["area"][j])
        brg = (math.degrees(math.atan2(e_, n_)) + 360) % 360
        o = {
            "lat": round(la, 6), "lon": round(lo, 6), "elev_msnm": round(float(fm["z0"][j]), 1),
            "dist_m": int(round(d)), "rumbo_deg": int(round(brg)) % 360 if d >= 1 else None,
            "rumbo": lc._compass(brg) if d >= 1 else None,
            "area_km2": round(a, 2), "area_pct": round(a / zone_km2 * 100, 1),
            "exterior_km2": round(float(fm["ext"][j]), 2), "interior_km2": round(float(fm["int"][j]), 2),
            "registro_km2": round(float(fm["reg"][j]), 2), "cubierta_km2": round(float(fm["any"][j]), 2),
            "exterior_pct": round(float(fm["ext"][j]) / zone_km2 * 100, 1),
            "zona_pct": _zone_pct(zcov[j], zone_w),
            "alcance_tipico_km": round(float(fm["reach_typ"][j]), 2),
            "alcance_max_km": round(float(fm["reach_max"][j]), 2),
            "vista_directa_pct": round(float(fm["los"][j]), 1),
            "calles_cerca": calles,
            "poblado_cercano": _nearest_place(places, la, lo),
            "localidades": None if loc is None else {
                "en_zona": int(len(loc["idx"])),
                "exterior": int(np.sum(loc["m"][j] >= thr[2])), "interior": int(np.sum(loc["m"][j] >= thr[1])),
                "registro": int(np.sum(loc["m"][j] >= thr[0]))},
            "cobertura_por_altura": [{"mastil_m": hh, "exterior_km2": round(float(by_h[hh]["ext"][j]), 2),
                                      "interior_km2": round(float(by_h[hh]["int"][j]), 2),
                                      "registro_km2": round(float(by_h[hh]["reg"][j]), 2),
                                      "vista_directa_pct": round(float(by_h[hh]["los"][j]), 1)}
                                     for hh in MAST_HEIGHTS],
            "maps_url": f"https://www.google.com/maps/search/?api=1&query={la:.6f},{lo:.6f}",
        }
        if sid is not None:
            o["id"] = sid
        if j > 0:
            o["ganancia_km2"] = round(a - base, 2)
            o["ganancia_pct"] = round((a - base) / base * 100, 1) if base >= 0.05 else None
            if modo != "zona" and d >= 30:
                c = _Link(dem, la, lo, lat0, lon0, p).core()
                o["punto_indicado"] = {k_: c[k_] for k_ in (
                    "distancia_km", "veredicto", "despeje_sobre_f1", "obstaculo", "rssi_previsto_dbm", "margen_db",
                    "cubierto", "zona", "por_altura", "mastil_para_linea_vista_m", "mastil_para_60pct_fresnel_m",
                    "mastil_recomendado_m")}
                o["mastil_recomendado_m"] = c["mastil_recomendado_m"]
        o["requiere"] = _requirements(o, p, j == 0, modo)
        return o

    if modo == "zona":
        ranked = list(range(1, 1 + len(refined)))  # orden de la selección voraz
    else:
        ranked = sorted(range(1, 1 + len(refined)), key=lambda j: -fscore[j])[:N_SITES]
    sites = [site(j, refined[j - 1][2], k + 1) for k, j in enumerate(ranked)]
    if modo == "zona":
        covered = np.zeros(len(ze), dtype=np.uint8)
        for s_, j in zip(sites, ranked):
            before = _zone_pct(covered, zone_w)["promedio"]
            covered = np.maximum(covered, zcov[j])
            s_["zona_acumulado"] = _zone_pct(covered, zone_w)
            s_["zona_anade_pct"] = round(s_["zona_acumulado"]["promedio"] - before, 1)
    if loc is not None and len(ranked) > 1:
        mm = loc["m"][ranked]
        for k_, s_ in enumerate(sites):
            others = np.nanmax(np.delete(mm, k_, axis=0), axis=0)
            adv = mm[k_] - others
            ok = np.nonzero((adv >= 10) & (mm[k_] >= thr[2]))[0]
            ok = sorted(ok, key=lambda q: (PLACE_RANK.get(places[loc["idx"][q]][3], 9), -adv[q]))
            s_["localidades_gana"] = [{"nombre": places[loc["idx"][q]][2],
                                       "tipo": PLACE_ES.get(places[loc["idx"][q]][3], places[loc["idx"][q]][3]),
                                       "ventaja_db": round(float(adv[q]), 1), "margen_db": round(float(mm[k_][q]), 1)}
                                      for q in ok[:8]]
            s_["localidades_gana_total"] = len(ok)
    ref = None
    if ref_i is not None and fscore[-1] > max([fscore[j] for j in ranked] or [-np.inf]):
        ref = site(len(fe) - 1, False)
    original = site(0, None if casas is None else bool(casas[0]))

    hb_txt = f"{p['h_bs']:g} m"
    criterios = None
    if not sites:
        concl = "No se encontraron candidatos que cumplan los criterios dentro del radio de búsqueda."
    else:
        b = sites[0]
        pob = b.get("poblado_cercano")
        where = (f"a {b['dist_m']:,} m al {b['rumbo']} ({b['elev_msnm']:,.0f} m s.n.m."
                 + (f", cerca de {pob['nombre']}" if pob else "") + ")")
        pi = b.get("punto_indicado")
        mtxt = (f"llega al punto a cubrir con {pi['margen_db']:+.1f} dB ({_vshort(pi['veredicto'])}, antena a {hb_txt})"
                if pi else "")
        if modo == "objetivos":
            concl = f"El sitio 1, {where}, {mtxt}."
        elif modo == "zona":
            zp = b["zona_pct"]
            de = " de las calles residenciales" if zona_calles else ""
            concl = (f"El sitio 1, {where}, cubre{de} de la zona el {zp['exterior']:.0f} % en exterior, el "
                     f"{zp['interior']:.0f} % en interior y el {zp['registro']:.0f} % en registro.")
            if len(sites) > 1:
                za = sites[-1]["zona_acumulado"]
                concl += (f" Con los {len(sites)} sitios juntos: {za['exterior']:.0f} % en exterior, "
                          f"{za['interior']:.0f} % en interior y {za['registro']:.0f} % en registro ("
                          + "; ".join(f"el sitio {s_['id']} añade {s_['zona_anade_pct']:.0f} puntos" for s_ in sites[1:])
                          + ", en el promedio de las tres situaciones).")
            elif len(sites) == 1:
                concl += " Otro sitio ya no añade cobertura a la zona según el modelo."
        else:
            concl = (f"El sitio 1, {where}, cubre {b['exterior_km2']:.1f} km² en exterior con reserva, "
                     f"{b['interior_km2']:.1f} km² en interior y {b['registro_km2']:.1f} km² en registro dentro de "
                     f"{R_zone / 1000:g} km del punto, y {mtxt}.")
        with_pi = [x for x in sites if x.get("punto_indicado")]
        if modo != "zona" and len(with_pi) > 1:
            by_m = max(with_pi, key=lambda x: x["punto_indicado"]["margen_db"])
            by_a = max(sites, key=lambda x: x["area_km2"])
            criterios = {"margen": by_m["id"], "zona": by_a["id"]}
            if by_m["id"] != by_a["id"]:
                concl += (f" Para el punto conviene el sitio {by_m['id']} ({by_m['punto_indicado']['margen_db']:+.1f} dB); "
                          f"para la mayor zona, el sitio {by_a['id']} ({by_a['interior_km2']:.1f} km² en interior).")
        if modo != "zona" and with_pi and not any((x["punto_indicado"].get("despeje_sobre_f1") or -1) >= 0
                                                    for x in with_pi):
            notes.append(f"Ningún sitio con casas tiene vista directa al punto con la antena a {hb_txt}: son los de mayor "
                         "puntaje previsto. Considera también instalar en el propio punto (suele tener energía, "
                         "estructura y permiso).")

    crit = {
        "cobertura": f"Puntaje del skill (modo cobertura): área cubierta dentro de {R_zone / 1000:g} km del punto "
                     "(promedio de exterior, interior y registro / pozo) × calidad de la vista al punto (libre 1; "
                     "Fresnel invadido 0.85; obstruido, de 0.5 a 0 según la difracción) × penalización por distancia "
                     "(−15 % por km arriba de 5 km).",
        "objetivos": f"Modo objetivos: se ordena por el margen previsto en el punto indicado, con la antena a {hb_txt}.",
        "zona": f"Modo zona: selección voraz como en el skill; cada sitio es el que más zona NUEVA cubre dentro de "
                f"{R_zone / 1000:g} km del centro, dado lo que ya cubren los anteriores; cuenta cada situación que "
                "mejora (exterior con reserva, interior y registro / pozo)"
                + (" y solo las celdas con calles residenciales." if zona_calles else
                   "; sin calles mapeadas suficientes, cuenta toda la zona."),
    }[modo]
    metodo = [
        f"Malla de {n_c} puntos cada {g:.0f} m dentro de {Rs / 1000:g} km del punto indicado, evaluados con el modelo "
        f"del skill (espacio libre + difracción del obstáculo dominante) a resolución reducida ({lc.COARSE_RAYS} "
        f"radiales hasta {R_pol / 1000:g} km, muestra cada {step_c:.0f} m).",
        crit,
        (f"Los {len(finalists)} mejores, separados al menos {sep:.0f} m, se afinaron con sus vecinos a {g / 2:.0f} m y "
         f"{g / 4:.0f} m y se recalcularon con {lc.FINE_RAYS} radiales cada {step_f:.0f} m." if modo != "zona" else
         f"Los sitios elegidos, separados al menos {sep:.0f} m, se recalcularon con {lc.FINE_RAYS} radiales cada "
         f"{step_f:.0f} m (sin afinar: la casa exacta se decide en campo, como en el skill)."),
        f"Solo sitios con casas: calle residencial de OpenStreetMap a {lc.STREET_R:.0f} m o menos (la antena va sobre "
        "infraestructura existente, no en un cerro pelado). R = lo mejor que permite el relieve sin casas cerca, solo "
        "como referencia.",
        "Vista y margen hacia el punto y cobertura con antena de 6, 12 y 20 m; antena recomendada = la que despeja el "
        "60 % de la zona de Fresnel hacia el punto (o la línea de vista si eso no alcanza).",
        "Cifras del modelo de terreno: con vista libre suele quedar 1–2 dB arriba de la predicción de Sigfox; con la "
        "vista tapada por un cerro, 14–21 dB abajo. El margen que cuenta es el del radio planning de Sigfox.",
        "Antes de decidir: imagen satelital del enlace de Maps y visita de la cuadrilla (energía, acceso, estructura, "
        "dueño).",
    ]
    malla_val = "margen_db" if modo == "objetivos" else "area_km2"
    vals = lk["margin"] if modo == "objetivos" else met["area"]
    malla = [[round(float(clat[i]), 6), round(float(clon[i]), 6), round(float(vals[i]), 1),
              None if casas is None else bool(casas[i])]
             for i in range(n_c) if math.isfinite(float(vals[i]))]

    return {
        "version": MODEL_VERSION, "tech": "sigfox", "modo": modo, "modo_label": MODES[modo],
        "centro": {"lat": round(lat0, 6), "lon": round(lon0, 6)},
        "radio_busqueda_km": Rs / 1000, "zona_km": R_zone / 1000, "zona_km2": round(zone_km2, 1),
        "zona_calles": zona_calles,
        "malla_m": int(round(g)), "separacion_m": int(round(sep)),
        "candidatos_evaluados": int(n_c + len(finalists) * len(offs)),
        "calles": {"verificado": casas is not None, "radio_m": lc.STREET_R, "error": street_err,
                   "con_calles": None if casas is None else int(casas.sum()),
                   "fuente": "OpenStreetMap (calles residenciales)"},
        "localidades": {"verificado": places is not None, "error": places_err,
                        "total": None if places is None else len(places)},
        "original": original, "sitios": sites, "referencia": ref, "criterios": criterios,
        "malla": malla, "malla_valor": malla_val,
        "conclusion": concl, "notas": notes, "metodo": metodo, "params": p,
        "resolucion": {"criba": {"radiales": lc.COARSE_RAYS, "paso_m": round(step_c, 1)},
                       "afinado": {"radiales": lc.FINE_RAYS, "paso_m": round(step_f, 1)}},
        "dem": {"teselas": dem.tiles, "teselas_mar": dem.sea, "segundos_terreno": round(t_dem, 1)},
        "segundos": round(time.time() - t0, 1),
    }


def options() -> dict:
    return {
        "tech": "sigfox", "version": MODEL_VERSION, "defaults": DEFAULTS, "limits": LIMITS, "equipo": EQUIPMENT,
        "zonas_radio": {k: v["label"] for k, v in RCS.items()},
        "rc_presets": {k: {f: v[f] for f in ("freq_mhz", "dev_eirp_dbm", "sens_dbm")} for k, v in RCS.items()},
        "zonas": [{"name": n, "uso": u, "perdida_db": l} for n, u, l in TIERS],
        "busqueda": {"radios_km": [2, 4, 8, 12], "default_km": SEARCH_KM["default"], "min_km": SEARCH_KM["min"],
                     "max_km": SEARCH_KM["max"], "modos": MODES, "modo_default": "cobertura"},
        "orografia": {"dist_default_km": PROFILE_KM, "min_km": PROFILE_LIMITS_KM[0], "max_km": PROFILE_LIMITS_KM[1]},
        "alturas_mastil_m": list(MAST_HEIGHTS),
        "disponible": lc.rasterio is not None, "error": lc.RASTERIO_ERROR,
    }
