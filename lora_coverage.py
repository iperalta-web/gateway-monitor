"""
Cobertura LoRaWAN con terreno real — adaptación a LoRa del motor de radio planning (Siting.ts).

Terreno: Copernicus DEM GLO-30 (DSM, 1 arcseg ~30 m), leído por bloques desde el bucket público de AWS.
Propagación (enlace de subida, dispositivo -> gateway, que es el que limita en LoRaWAN):
  - pérdida base: máx(espacio libre, Okumura-Hata del entorno) con altura efectiva del gateway sobre
    el terreno promedio (HAAT 3-15 km por radial, como en radiodifusión)
  - difracción de filo de cuchillo (ITU-R P.526) del obstáculo dominante, curvatura k = 4/3
  - zonas por factor de dispersión: la sensibilidad de cada SF sale de la del datasheet (SF12) y el SNR
    mínimo de LoRa por SF
A servicios externos solo van nombres de tesela (derivados de coordenadas).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import struct
import threading
import time
import zlib
from collections import OrderedDict
from concurrent.futures import (FIRST_COMPLETED, ThreadPoolExecutor, TimeoutError as FuturesTimeout,
                                wait as futures_wait)

import numpy as np
import requests

try:
    import rasterio
    from rasterio.windows import Window
    RASTERIO_ERROR = None
except Exception as e:  # sin rasterio el resto del monitor sigue funcionando
    rasterio = None
    RASTERIO_ERROR = str(e)

log = logging.getLogger("gw-monitor.coverage")

MODEL_VERSION = "lora-terrain-4"
RE = 6371000.0
KRE = (4.0 / 3.0) * RE
RAD = math.pi / 180.0
M_LAT = RE * RAD  # metros por grado de latitud
ARCSEC = 3600
DEM_URL = "https://copernicus-dem-30m.s3.amazonaws.com/{n}/{n}.tif"
UA = "terrain-tool/1.0"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEM_CACHE_DIR = os.environ.get("DEM_CACHE_DIR", os.path.join(BASE_DIR, "dem_cache"))
COVERAGE_CACHE_DIR = os.environ.get("COVERAGE_CACHE_DIR", os.path.join(BASE_DIR, "coverage_cache"))

# SNR mínimo demodulable por SF (Semtech, BW 125 kHz)
SNR_LIMIT = {7: -7.5, 8: -10.0, 9: -12.5, 10: -15.0, 11: -17.5, 12: -20.0}
REGIONS = {
    "US915": {"label": "US915 — México (subida SF7–SF10)", "tiers": [7, 8, 9, 10],
              "dr": {7: "DR3", 8: "DR2", 9: "DR1", 10: "DR0"}},
    "AU915": {"label": "AU915 (subida SF7–SF12)", "tiers": [9, 10, 11, 12],
              "dr": {7: "DR5", 8: "DR4", 9: "DR3", 10: "DR2", 11: "DR1", 12: "DR0"}},
}
TIER_COLORS = ["#00dd44", "#1144ff", "#9922ee", "#ff2200"]
TIER_NAMES = ["Excelente", "Buena", "Regular", "Límite"]
ENVIRONMENTS = {
    "rural": "Rural / campo abierto (Hata área abierta)",
    "suburbano": "Suburbano (Hata suburbano)",
    "urbano": "Urbano (Hata ciudad mediana)",
    "los": "Solo terreno, espacio libre (optimista)",
}
DEVICE_LOCATIONS = {"exterior": 0.0, "interior": 20.0, "registro": 30.0}
DEVICE_LOCATION_LABELS = {
    "exterior": "Exterior (0 dB)",
    "interior": "Interior de edificio (+20 dB)",
    "registro": "Registro / pozo / subterráneo (+30 dB)",
}

DEFAULTS = {
    "h_gw": 15.0, "h_dev": 1.5, "freq_mhz": 915.0, "region": "US915",
    "dev_eirp_dbm": 20.0, "g_gw_dbi": 5.0, "l_cable_db": 0.5, "sens_sf12_dbm": -141.0,
    "env": "suburbano", "dev_loc": "exterior", "fade_margin_db": 10.0, "radius_km": 15.0,
}
LIMITS = {
    "h_gw": (1, 300), "h_dev": (0.5, 30), "freq_mhz": (400, 1000), "dev_eirp_dbm": (-10, 36),
    "g_gw_dbi": (-10, 20), "l_cable_db": (0, 20), "sens_sf12_dbm": (-150, -100),
    "fade_margin_db": (0, 40), "radius_km": (1, 40),
}
EQUIPMENT = {
    "gateway": "Kerlink exterior IP67, filtros SAW (datasheet: -141 dBm a SF12/125 kHz)",
    "antena": "Omnidireccional 860–930 MHz, 5 dBi (5.5 dBi máx. a 950 MHz), IP67",
    "cable": "LMR195 1 m, < 0.5 dB",
}

HAAT_BAND = (3000.0, 15000.0)
N_RAYS = 180
COMPASS8 = ["N", "NE", "E", "SE", "S", "SO", "O", "NO"]

# Búsqueda del mejor sitio cercano
SEARCH_KM = {"default": 2.0, "min": 0.5, "max": 5.0}
COARSE_RAYS, FINE_RAYS = 24, 72   # resolución de la criba y del afinado (el cálculo completo usa N_RAYS)
N_FINALISTS, N_SITES = 5, 3
STREET_R = 150.0                  # "con casas": calle residencial de OpenStreetMap a <= 150 m (como Siting.ts)
STREETS_BUDGET_S = 30.0           # espera máxima a Overpass, contada desde que empieza la búsqueda
OVERPASS_URLS = ("https://overpass-api.de/api/interpreter",          # servidores públicos: se consultan en
                 "https://maps.mail.ru/osm/tools/overpass/api/interpreter",  # paralelo porque se saturan seguido
                 "https://overpass.kumi.systems/api/interpreter",
                 "https://overpass.private.coffee/api/interpreter")


class CoverageError(ValueError):
    """Error de entrada o de datos que se muestra tal cual al usuario."""


# ─── Parámetros ────────────────────────────────────────────────────────────────

def normalize(raw: dict | None) -> dict:
    p = dict(DEFAULTS)
    for k, v in (raw or {}).items():
        if k in DEFAULTS and v is not None and v != "":
            p[k] = v
    for k, (lo, hi) in LIMITS.items():
        try:
            x = float(p[k])
        except (TypeError, ValueError):
            raise CoverageError(f"Valor inválido para {k}: {p[k]!r}")
        if not math.isfinite(x) or not lo <= x <= hi:
            raise CoverageError(f"{k} fuera de rango ({lo} a {hi}): {p[k]}")
        p[k] = x
    for k, allowed in (("region", REGIONS), ("env", ENVIRONMENTS), ("dev_loc", DEVICE_LOCATIONS)):
        if not isinstance(p[k], str) or p[k] not in allowed:
            raise CoverageError(f"{k} inválido: {p[k]!r} (opciones: {', '.join(allowed)})")
    return p


def parse_point(lat, lon, what: str) -> tuple[float, float]:
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise CoverageError(f"Coordenadas inválidas para {what}")
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise CoverageError(f"Coordenadas fuera de rango para {what}: {lat}, {lon}")
    if abs(lat) >= 50:
        raise CoverageError("El terreno a 1 arcseg solo cubre entre 50°S y 50°N")
    return lat, lon


def sensitivities(p: dict) -> dict[int, float]:
    return {sf: p["sens_sf12_dbm"] + (SNR_LIMIT[sf] - SNR_LIMIT[12]) for sf in SNR_LIMIT}


def device_side_db(p: dict) -> float:
    """Lo que queda del presupuesto antes de la pérdida de trayecto: PIRE + antena - cable - ubicación."""
    return p["dev_eirp_dbm"] + p["g_gw_dbi"] - p["l_cable_db"] - DEVICE_LOCATIONS[p["dev_loc"]]


def link_budget(p: dict) -> dict:
    sens = sensitivities(p)
    side = device_side_db(p)
    tiers = REGIONS[p["region"]]["tiers"]
    rows = []
    for sf in range(7, 13):
        rows.append({
            "sf": sf, "dr": REGIONS[p["region"]]["dr"].get(sf), "permitido": sf <= tiers[-1],
            "snr_min_db": SNR_LIMIT[sf], "sens_dbm": round(sens[sf], 1),
            "perdida_max_db": round(side - p["fade_margin_db"] - sens[sf], 1),
        })
    return {
        "pire_dispositivo_dbm": p["dev_eirp_dbm"], "ganancia_antena_gw_dbi": p["g_gw_dbi"],
        "perdida_cable_db": p["l_cable_db"], "perdida_ubicacion_db": DEVICE_LOCATIONS[p["dev_loc"]],
        "margen_reserva_db": p["fade_margin_db"], "por_sf": rows,
    }


# ─── Modelo de propagación ─────────────────────────────────────────────────────

def fspl_db(d_m, f_mhz: float):
    return 32.45 + 20 * math.log10(f_mhz) + 20 * np.log10(np.maximum(d_m, 1.0) / 1000.0)


def hata_db(d_m, f_mhz: float, hb, hm: float, env: str):
    d_km = np.maximum(d_m, 50.0) / 1000.0
    lf = math.log10(f_mhz)
    lhb = np.log10(hb)
    a_hm = (1.1 * lf - 0.7) * hm - (1.56 * lf - 0.8)
    lu = 69.55 + 26.16 * lf - 13.82 * lhb - a_hm + (44.9 - 6.55 * lhb) * np.log10(d_km)
    if env == "urbano":
        return lu
    if env == "suburbano":
        return lu - 2 * math.log10(f_mhz / 28) ** 2 - 5.4
    return lu - 4.78 * lf ** 2 + 18.33 * lf - 40.94


def knife_db(v):
    """ITU-R P.526 §4.1, aproximación J(v) de filo de cuchillo (igual que Siting.ts)."""
    v = np.asarray(v, dtype=float)
    out = np.zeros_like(v)
    m = v > -0.78
    vm = v[m]
    out[m] = 6.9 + 20 * np.log10(np.sqrt((vm - 0.1) ** 2 + 1) + vm - 0.1)
    return out


J_GRAZING = float(knife_db(np.array([0.0]))[0])  # ~6 dB con el obstáculo rasante

# Pérdida del entorno inmediato de un dispositivo a nivel de calle cuando el rayo directo sí libra
# el modelo de superficie (~ difracción techo-calle de Walfisch-Ikegami a 900 MHz)
CLUTTER_DB = {"urbano": 22.0, "suburbano": 15.0, "rural": 6.0, "los": 0.0}
LOS_CLEAR_RATIO = 0.6  # despeje de Fresnel a partir del cual se usa por completo el régimen de vista directa


def path_loss(d_m, ratio, hb, p: dict) -> dict:
    """ratio = despeje mínimo / radio de la 1a zona de Fresnel (negativo = sin línea de vista).

    Dos regímenes, como los modelos LOS/NLOS de 3GPP:
      - vista directa despejada (ratio >= 0.6): espacio libre + difracción + entorno cercano al
        dispositivo, o Hata si sale menor. Evita castigar a un dispositivo en ladera que ve al gateway.
      - sin vista directa (ratio < 0): Okumura-Hata + lo que la difracción del terreno pase de rasante.
      - vista rasante (0 <= ratio < 0.6, típico de ciudad plana sobre los techos): transición lineal.
    """
    fs = fspl_db(d_m, p["freq_mhz"])
    ratio = np.asarray(ratio, dtype=float)
    j = knife_db(-math.sqrt(2) * ratio)
    is_los = ratio >= 0
    if p["env"] == "los":
        total = fs + j
        return {"total": total, "fspl": fs, "hata": None, "j": j, "j_eff": j, "nlos": None,
                "los_branch": total, "is_los": is_los, "clutter": 0.0, "w_los": np.ones_like(total)}
    h = hata_db(d_m, p["freq_mhz"], hb, p["h_dev"], p["env"])
    j_eff = np.maximum(0.0, j - J_GRAZING)  # Hata ya incluye la pérdida típica del entorno
    nlos = np.maximum(fs, h) + j_eff
    los_branch = fs + j + CLUTTER_DB[p["env"]]
    w = np.clip(ratio / LOS_CLEAR_RATIO, 0.0, 1.0)
    total = nlos + (np.minimum(nlos, los_branch) - nlos) * w
    return {"total": total, "fspl": fs, "hata": h, "j": j, "j_eff": j_eff, "nlos": nlos,
            "los_branch": los_branch, "is_los": is_los, "clutter": CLUTTER_DB[p["env"]], "w_los": w}


def guards(p: dict) -> tuple[float, float]:
    """Distancias junto al gateway y junto al dispositivo donde no se buscan obstáculos."""
    return (25.0, 25.0) if p["env"] == "los" else (60.0, 120.0)


def flat_reach_km(p: dict, max_loss_db: float) -> float:
    """Alcance sin terreno (tierra plana, sin difracción) para una pérdida máxima dada."""
    lf = math.log10(p["freq_mhz"])
    if p["env"] == "los":
        horizon_km = (math.sqrt(2 * KRE * p["h_gw"]) + math.sqrt(2 * KRE * p["h_dev"])) / 1000
        return min(10 ** ((max_loss_db - 32.45 - 20 * lf) / 20), horizon_km)
    hb = p["h_gw"]
    lhb = math.log10(hb)
    a_hm = (1.1 * lf - 0.7) * p["h_dev"] - (1.56 * lf - 0.8)
    base = 69.55 + 26.16 * lf - 13.82 * lhb - a_hm
    if p["env"] == "suburbano":
        base -= 2 * math.log10(p["freq_mhz"] / 28) ** 2 + 5.4
    elif p["env"] == "rural":
        base += -4.78 * lf ** 2 + 18.33 * lf - 40.94
    return 10 ** ((max_loss_db - base) / (44.9 - 6.55 * lhb))


# ─── Terreno (Copernicus GLO-30 por bloques) ───────────────────────────────────
# Los centros de píxel caen en arcosegundos enteros: lat = I/3600, lon = J/3600.
# La tesela (ilat, ilon) tiene I en (ilat*3600, (ilat+1)*3600] y J en [ilon*3600, (ilon+1)*3600).

BLOCK = 600  # píxeles por lado de bloque (~18 km)
_MAX_BLOCKS_MEM = 48
_dem_lock = threading.Lock()
_tile_exists: dict[str, bool] = {}
_blocks: "OrderedDict[tuple, np.ndarray]" = OrderedDict()
_GDAL_ENV = dict(
    GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif",
    GDAL_HTTP_MAX_RETRY="3", GDAL_HTTP_RETRY_DELAY="1", GDAL_HTTP_USERAGENT=UA,
    CPL_VSIL_CURL_CACHE_SIZE=str(64 * 1024 * 1024),
)


def _tile_name(ilat: int, ilon: int) -> str:
    return (f"Copernicus_DSM_COG_10_{'N' if ilat >= 0 else 'S'}{abs(ilat):02d}_00_"
            f"{'E' if ilon >= 0 else 'W'}{abs(ilon):03d}_00_DEM")


def _exists(name: str) -> bool:
    if name not in _tile_exists:
        r = requests.head(DEM_URL.format(n=name), headers={"User-Agent": UA}, timeout=20)
        if r.status_code in (403, 404):
            _tile_exists[name] = False  # tesela de puro mar: no existe
        elif r.ok:
            _tile_exists[name] = True
        else:
            raise CoverageError(f"No se pudo consultar el terreno ({name}): HTTP {r.status_code}")
    return _tile_exists[name]


def _block_path(name: str, br: int, bc: int) -> str:
    return os.path.join(DEM_CACHE_DIR, f"{name}_{br}_{bc}.npy")


def _load_blocks(name: str, needed: list[tuple[int, int]]) -> dict[tuple[int, int], np.ndarray]:
    """Bloques de una tesela: memoria -> disco -> una sola lectura remota para los que falten."""
    out, missing = {}, []
    for br, bc in needed:
        key = (name, br, bc)
        if key in _blocks:
            _blocks.move_to_end(key)
            out[(br, bc)] = _blocks[key]
            continue
        path = _block_path(name, br, bc)
        if os.path.exists(path):
            try:
                out[(br, bc)] = np.load(path)
                continue
            except Exception:
                pass
        missing.append((br, bc))
    if missing:
        r0, r1 = min(b[0] for b in missing), max(b[0] for b in missing)
        c0, c1 = min(b[1] for b in missing), max(b[1] for b in missing)
        with rasterio.Env(**_GDAL_ENV), rasterio.open(DEM_URL.format(n=name)) as src:
            h = min(src.height, (r1 + 1) * BLOCK) - r0 * BLOCK
            w = min(src.width, (c1 + 1) * BLOCK) - c0 * BLOCK
            arr = src.read(1, window=Window(c0 * BLOCK, r0 * BLOCK, w, h)).astype(np.float32)
        arr = np.nan_to_num(arr, nan=0.0)
        os.makedirs(DEM_CACHE_DIR, exist_ok=True)
        for br, bc in missing:
            blk = np.ascontiguousarray(arr[(br - r0) * BLOCK:(br - r0 + 1) * BLOCK,
                                           (bc - c0) * BLOCK:(bc - c0 + 1) * BLOCK])
            out[(br, bc)] = blk
            try:
                np.save(_block_path(name, br, bc), blk)
            except Exception as e:
                log.warning(f"No se pudo guardar bloque DEM en disco: {e}")
    for (br, bc), blk in out.items():
        _blocks[(name, br, bc)] = blk
        _blocks.move_to_end((name, br, bc))
    while len(_blocks) > _MAX_BLOCKS_MEM:
        _blocks.popitem(last=False)
    return out


class Dem:
    """Mosaico de elevación (m s.n.m., superficie) sobre la caja pedida, con muestreo bilineal."""

    def __init__(self, south: float, west: float, north: float, east: float):
        if rasterio is None:
            raise CoverageError(f"El cálculo de terreno no está disponible en el servidor: {RASTERIO_ERROR}")
        self.imin = math.floor(south * ARCSEC) - 2
        self.imax = math.ceil(north * ARCSEC) + 2
        self.jmin = math.floor(west * ARCSEC) - 2
        self.jmax = math.ceil(east * ARCSEC) + 2
        self.grid = np.zeros((self.imax - self.imin + 1, self.jmax - self.jmin + 1), dtype=np.float32)
        self.tiles, self.sea = [], []
        with _dem_lock:
            for ilat in range(math.ceil(self.imin / ARCSEC) - 1, math.ceil(self.imax / ARCSEC)):
                for ilon in range(math.floor(self.jmin / ARCSEC), math.floor(self.jmax / ARCSEC) + 1):
                    self._fill_tile(ilat, ilon)

    def _fill_tile(self, ilat: int, ilon: int):
        name = _tile_name(ilat, ilon)
        # rango de I y J de esta tesela que cae en el mosaico
        i_lo, i_hi = max(self.imin, ilat * ARCSEC + 1), min(self.imax, (ilat + 1) * ARCSEC)
        j_lo, j_hi = max(self.jmin, ilon * ARCSEC), min(self.jmax, (ilon + 1) * ARCSEC - 1)
        if i_lo > i_hi or j_lo > j_hi:
            return
        if not _exists(name):
            self.sea.append(name)  # mar: cota 0, el mosaico ya está en ceros
            return
        self.tiles.append(name)
        top = (ilat + 1) * ARCSEC  # I de la fila 0 de la tesela
        row_lo, row_hi = top - i_hi, top - i_lo
        col_lo, col_hi = j_lo - ilon * ARCSEC, j_hi - ilon * ARCSEC
        needed = [(br, bc) for br in range(row_lo // BLOCK, row_hi // BLOCK + 1)
                  for bc in range(col_lo // BLOCK, col_hi // BLOCK + 1)]
        blocks = _load_blocks(name, needed)
        for (br, bc), blk in blocks.items():
            r_a, r_b = max(row_lo, br * BLOCK), min(row_hi, br * BLOCK + blk.shape[0] - 1)
            c_a, c_b = max(col_lo, bc * BLOCK), min(col_hi, bc * BLOCK + blk.shape[1] - 1)
            if r_a > r_b or c_a > c_b:
                continue
            src = blk[r_a - br * BLOCK:r_b - br * BLOCK + 1, c_a - bc * BLOCK:c_b - bc * BLOCK + 1]
            # fila del mosaico = imax - I, con I = top - fila_tesela
            g_r = self.imax - (top - r_a)
            g_c = (ilon * ARCSEC + c_a) - self.jmin
            self.grid[g_r:g_r + src.shape[0], g_c:g_c + src.shape[1]] = src

    def sample(self, lat, lon) -> np.ndarray:
        lat = np.asarray(lat, dtype=float)
        lon = np.asarray(lon, dtype=float)
        h, w = self.grid.shape
        row = np.clip(self.imax - lat * ARCSEC, 0, h - 1.000001)
        col = np.clip(lon * ARCSEC - self.jmin, 0, w - 1.000001)
        r0, c0 = np.floor(row).astype(np.int64), np.floor(col).astype(np.int64)
        fr, fc = row - r0, col - c0
        g = self.grid
        top = g[r0, c0] * (1 - fc) + g[r0, c0 + 1] * fc
        bot = g[r0 + 1, c0] * (1 - fc) + g[r0 + 1, c0 + 1] * fc
        return top * (1 - fr) + bot * fr


def _bbox_along(lat0: float, lon0: float, pts: list[tuple[float, float]], pad_m: float = 1500.0):
    lats = [lat0] + [a for a, _ in pts]
    lons = [lon0] + [b for _, b in pts]
    dlat = pad_m / M_LAT
    dlon = pad_m / (M_LAT * math.cos(lat0 * RAD))
    return min(lats) - dlat, min(lons) - dlon, max(lats) + dlat, max(lons) + dlon


def _offset(lat0: float, lon0: float, east_m, north_m):
    """Aproximación local (la misma de Siting.ts): error < 0.5 % a 25 km."""
    return lat0 + north_m / M_LAT, lon0 + east_m / (M_LAT * math.cos(lat0 * RAD))


def distance_m(lat0: float, lon0: float, lat1: float, lon1: float) -> float:
    return math.hypot((lat1 - lat0) * M_LAT, (lon1 - lon0) * M_LAT * math.cos((lat0 + lat1) / 2 * RAD))


def _hb_eff(z_site: float, p: dict, z_band: np.ndarray) -> np.ndarray:
    """Altura efectiva sobre el terreno promedio a 3-15 km; nunca menor que el mástil real."""
    haat = (z_site + p["h_gw"]) - z_band.mean(axis=-1)
    return np.clip(np.maximum(haat, p["h_gw"]), p["h_gw"], 300.0)


# ─── Caché de resultados ───────────────────────────────────────────────────────

_compute_lock = threading.Lock()
_results_lock = threading.Lock()
_results: "OrderedDict[str, dict]" = OrderedDict()
_MAX_RESULTS = 24


def _cache_key(kind: str, *parts) -> str:
    blob = json.dumps([MODEL_VERSION, kind, *parts], sort_keys=True, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()


def _cache_get(key: str) -> dict | None:
    with _results_lock:
        if key in _results:
            _results.move_to_end(key)
            return _results[key]
    path = os.path.join(COVERAGE_CACHE_DIR, f"{key}.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                res = json.load(f)
            _cache_put(key, res, to_disk=False)
            return res
        except Exception:
            pass
    return None


def _cache_put(key: str, res: dict, to_disk: bool = True):
    with _results_lock:
        _results[key] = res
        _results.move_to_end(key)
        while len(_results) > _MAX_RESULTS:
            _results.popitem(last=False)
    if to_disk:
        try:
            os.makedirs(COVERAGE_CACHE_DIR, exist_ok=True)
            with open(os.path.join(COVERAGE_CACHE_DIR, f"{key}.json"), "w", encoding="utf-8") as f:
                json.dump(res, f)
        except Exception as e:
            log.warning(f"No se pudo guardar la cobertura en disco: {e}")


# ─── PNG (sin dependencias) ────────────────────────────────────────────────────

def _png_rgba(img: np.ndarray) -> bytes:
    h, w, _ = img.shape
    raw = np.concatenate([np.zeros((h, 1), np.uint8), img.reshape(h, w * 4)], axis=1).tobytes()

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _hex_rgb(c: str) -> tuple[int, int, int]:
    return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)


def _continuous_reach(cov: np.ndarray, D: np.ndarray, gap: int = 3) -> np.ndarray:
    """Por radial, distancia hasta donde la cobertura es continua desde el gateway
    (tolera huecos de menos de `gap` puntos de control)."""
    n_rays, n = cov.shape
    miss = np.concatenate([~cov, np.ones((n_rays, gap - 1), dtype=bool)], axis=1)
    cs = np.concatenate([np.zeros((n_rays, 1), dtype=np.int64), np.cumsum(miss, axis=1)], axis=1)
    run = (cs[:, gap:] - cs[:, :-gap]) == gap          # run[:, i]: sin cobertura de i a i+gap-1
    first = np.where(run.any(axis=1), run.argmax(axis=1), n)
    return np.where(first > 0, D[np.maximum(first - 1, 0)], 0.0)


def _assign_tiers(rssi, p: dict, sens: dict) -> np.ndarray:
    """Índice de la mejor zona alcanzable (0 = mejor SF) o -1 sin cobertura."""
    tiers = REGIONS[p["region"]]["tiers"]
    need = rssi - p["fade_margin_db"]
    out = np.full(np.shape(rssi), -1, dtype=np.int8)
    for k in reversed(range(len(tiers))):
        out[need >= sens[tiers[k]]] = k
    return out


# ─── Cobertura alrededor de un sitio ───────────────────────────────────────────

def compute_coverage(lat, lon, raw_params: dict | None) -> dict:
    p = normalize(raw_params)
    lat, lon = parse_point(lat, lon, "el sitio")
    key = _cache_key("cov", round(lat, 6), round(lon, 6), p)
    hit = _cache_get(key)
    if hit:
        return {**hit, "cache": True}
    with _compute_lock:
        hit = _cache_get(key)
        if hit:
            return {**hit, "cache": True}
        res = _compute_coverage(lat, lon, p)
        _cache_put(key, res)
    return {**res, "cache": False}


def _clearance(Z: np.ndarray, zs: np.ndarray, s: np.ndarray, ck: np.ndarray, p: dict, lam: float) -> np.ndarray:
    """Despeje mínimo / radio de la 1a zona de Fresnel, por radial y punto de control.

    Z: (radiales, n) cota del terreno a lo largo de cada radial (columna 0 = sitio).
    zs: (radiales,) cota de la antena del gateway. El dispositivo va en cada punto de control s[ck].
    """
    D = s[ck]
    g_gw, g_dev = guards(p)
    d1 = s[None, :]
    d2 = D[:, None] - d1
    valid = (d1 >= g_gw) & (d2 >= g_dev)
    frac = (d1 / D[:, None]).astype(np.float32)
    bulge = (d1 * d2 / (2 * KRE)).astype(np.float32)
    inv_f1 = np.where(valid, 1.0 / np.sqrt(np.where(valid, lam * d1 * d2 / D[:, None], 1.0)), 0.0).astype(np.float32)
    m, n = valid.shape
    z32 = np.asarray(Z, dtype=np.float32)
    zs32 = np.asarray(zs, dtype=np.float32)
    zp_all = z32[:, ck] + np.float32(p["h_dev"])
    out = np.empty((z32.shape[0], m))
    chunk = max(1, int(3_000_000 // (m * n)))  # radiales por bloque: acota la memoria (Render: 512 MB)
    for a in range(0, z32.shape[0], chunk):
        b = min(z32.shape[0], a + chunk)
        zsr = zs32[a:b, None, None]
        clear = zsr + (zp_all[a:b, :, None] - zsr) * frac[None] - (z32[a:b, None, :] + bulge[None])
        out[a:b] = np.where(valid[None], clear * inv_f1[None], np.inf).min(axis=2)
    return out


def _polar_many(dem: "Dem", lat_s, lon_s, p: dict, n_rays: int, step: float, R: float, on_chunk=None) -> dict:
    """Potencia recibida en una malla polar (radiales x puntos de control) alrededor de uno o varios sitios."""
    lat_s = np.atleast_1d(np.asarray(lat_s, dtype=float))
    lon_s = np.atleast_1d(np.asarray(lon_s, dtype=float))
    lam = 299.792458 / p["freq_mhz"]
    L = max(R, HAAT_BAND[1])
    s_full = np.arange(0.0, L + step * 0.5, step)
    s = s_full[s_full <= R + 1e-6]
    ck = np.arange(2, len(s), 2)
    D = s[ck]
    theta = np.arange(n_rays) * (2 * math.pi / n_rays)
    north = np.cos(theta)[:, None] * s_full[None, :]
    east = np.sin(theta)[:, None] * s_full[None, :]
    band = (s_full >= HAAT_BAND[0]) & (s_full <= HAAT_BAND[1])
    n_sites = len(lat_s)
    z0 = dem.sample(lat_s, lon_s)
    rssi = np.empty((n_sites, n_rays, len(D)))
    ratio = np.empty((n_sites, n_rays, len(D)))
    hb = np.empty((n_sites, n_rays))
    side = device_side_db(p)
    per = max(1, int(150_000 // (n_rays * len(s_full))))  # sitios por bloque
    for a in range(0, n_sites, per):
        b = min(n_sites, a + per)
        c = b - a
        la = lat_s[a:b, None, None] + north[None] / M_LAT
        lo = lon_s[a:b, None, None] + east[None] / (M_LAT * np.cos(lat_s[a:b] * RAD))[:, None, None]
        Zf = dem.sample(la, lo)
        Zf[:, :, 0] = z0[a:b, None]
        hb_c = _hb_eff(z0[a:b, None], p, Zf[:, :, band])
        rat = _clearance(Zf[:, :, :len(s)].reshape(c * n_rays, len(s)), np.repeat(z0[a:b] + p["h_gw"], n_rays),
                         s, ck, p, lam).reshape(c, n_rays, len(D))
        pl = path_loss(D[None, None, :], rat, hb_c[:, :, None], p)
        rssi[a:b] = side - pl["total"]
        ratio[a:b] = rat
        hb[a:b] = hb_c
        if on_chunk:
            on_chunk(b / n_sites)
    return {"D": D, "theta": theta, "rssi": rssi, "ratio": ratio, "hb": hb, "z0": z0, "step": step}


def _compute_coverage(lat: float, lon: float, p: dict) -> dict:
    t0 = time.time()
    R = p["radius_km"] * 1000.0
    L = max(R, HAAT_BAND[1])
    step = max(30.0, R / 400.0)
    dem = Dem(*_bbox_along(lat, lon, [_offset(lat, lon, L, L), _offset(lat, lon, -L, -L)]))
    t_dem = time.time() - t0
    pol = _polar_many(dem, lat, lon, p, N_RAYS, step, R)
    D, theta = pol["D"], pol["theta"]
    rssi, ratio, hb, z0 = pol["rssi"][0], pol["ratio"][0], pol["hb"][0], float(pol["z0"][0])
    sens = sensitivities(p)
    tier = _assign_tiers(rssi, p, sens)

    # áreas y alcances (cada punto de control representa un anillo)
    edges = np.concatenate([[0.0], (D[:-1] + D[1:]) / 2, [R]])
    ring = (math.pi / N_RAYS) * (edges[1:] ** 2 - edges[:-1] ** 2)
    region = REGIONS[p["region"]]
    lb = link_budget(p)
    tiers_out = []
    for k, sf in enumerate(region["tiers"]):
        cov = (tier >= 0) & (tier <= k)
        reach_any = np.where(cov, D[None, :], 0.0).max(axis=1)
        reach_cont = _continuous_reach(cov, D)
        max_loss = device_side_db(p) - p["fade_margin_db"] - sens[sf]
        fr = flat_reach_km(p, max_loss)
        area = float((cov * ring[None, :]).sum())
        label_sf = f"SF{sf}" if k > 0 or sf == 7 else f"SF7–SF{sf}"
        tiers_out.append({
            "k": k, "sf": sf, "sf_label": label_sf, "dr": region["dr"].get(sf), "name": TIER_NAMES[k],
            "color": TIER_COLORS[k], "sens_dbm": round(sens[sf], 1), "perdida_max_db": round(max_loss, 1),
            "area_km2": round(area / 1e6, 2),
            "alcance_tipico_km": round(float(np.median(reach_cont)) / 1000, 2),
            "alcance_max_km": round(float(reach_any.max()) / 1000, 2),
            "radio_equivalente_km": round(math.sqrt(area / math.pi) / 1000, 2),
            "alcance_sin_terreno_km": round(fr, 2),
        })

    # alcance de la zona más amplia por rumbo (8 sectores de 45°)
    cov_all = tier >= 0
    reach_c = _continuous_reach(cov_all, D)
    reach_a = np.where(cov_all, D[None, :], 0.0).max(axis=1)
    sector = np.floor(((np.degrees(theta) + 22.5) % 360) / 45).astype(int)
    por_rumbo = []
    for k, name in enumerate(COMPASS8):
        m = sector == k
        por_rumbo.append({
            "rumbo": name,
            "alcance_tipico_km": round(float(np.median(reach_c[m])) / 1000, 2),
            "alcance_max_km": round(float(reach_a[m].max()) / 1000, 2),
            "area_km2": round(float((cov_all[m] * ring[None, :]).sum()) / 1e6, 2),
        })

    # límite de la cobertura: el punto más lejano de la cobertura continua (radial de mayor alcance)
    limite = None
    i_lim = int(np.argmax(reach_c))
    d_lim = float(reach_c[i_lim])
    if d_lim > 0:
        az = float(theta[i_lim])
        la, lo = _offset(lat, lon, math.sin(az) * d_lim, math.cos(az) * d_lim)
        limite = {"lat": round(float(la), 6), "lon": round(float(lo), 6), "dist_km": round(d_lim / 1000, 2),
                  "rumbo_deg": round(math.degrees(az) % 360, 1), "rumbo": _compass(math.degrees(az)),
                  "borde_del_analisis": bool(d_lim >= R - 1.5 * step)}

    # imagen: se interpola la potencia recibida en (rumbo, distancia) y se clasifica por píxel
    N = int(np.clip(round(2 * R / 50.0), 300, 800))
    px = 2 * R / N
    xs = -R + (np.arange(N) + 0.5) * px
    ys = R - (np.arange(N) + 0.5) * px
    X, Y = np.meshgrid(xs, ys)
    dist = np.hypot(X, Y)
    fr_ = np.mod(np.arctan2(X, Y), 2 * math.pi) / (2 * math.pi / N_RAYS)
    r0 = np.floor(fr_).astype(np.int64) % N_RAYS
    r1 = (r0 + 1) % N_RAYS
    wr = fr_ - np.floor(fr_)
    fk = np.interp(dist, D, np.arange(len(D), dtype=float))
    k0 = np.floor(fk).astype(np.int64)
    k1 = np.minimum(k0 + 1, len(D) - 1)
    wk = fk - k0
    v = ((rssi[r0, k0] * (1 - wk) + rssi[r0, k1] * wk) * (1 - wr)
         + (rssi[r1, k0] * (1 - wk) + rssi[r1, k1] * wk) * wr)
    tier_px = _assign_tiers(v, p, sens)
    tier_px[dist > R] = -1
    img = np.zeros((N, N, 4), dtype=np.uint8)
    for k in range(len(region["tiers"])):
        m = tier_px == k
        img[m, :3] = _hex_rgb(TIER_COLORS[k])
        img[m, 3] = 255
    dlat = R / M_LAT
    dlon = R / (M_LAT * math.cos(lat * RAD))
    covered = tier >= 0

    return {
        "version": MODEL_VERSION,
        "site": {
            "lat": round(lat, 6), "lon": round(lon, 6), "elev_msnm": round(z0, 1), "h_gw_m": p["h_gw"],
            "altura_efectiva_m": {"media": round(float(hb.mean()), 1), "min": round(float(hb.min()), 1),
                                  "max": round(float(hb.max()), 1)},
        },
        "params": p,
        "image": {
            "png_base64": base64.b64encode(_png_rgba(img)).decode(),
            "bounds": [[lat - dlat, lon - dlon], [lat + dlat, lon + dlon]], "size": N,
        },
        "tiers": tiers_out,
        "por_rumbo": por_rumbo,
        "limite_cobertura": limite,
        "link_budget": lb,
        "stats": {
            "area_analizada_km2": round(math.pi * R * R / 1e6, 1),
            "area_cubierta_km2": round(float((covered * ring[None, :]).sum()) / 1e6, 2),
            "area_cubierta_pct": round(float((covered * ring[None, :]).sum()) / (math.pi * R * R) * 100, 1),
            "area_con_linea_de_vista_pct": round(float(((ratio >= 0) * ring[None, :]).sum())
                                                 / float(ring.sum() * N_RAYS) * 100, 1),
            "radiales": N_RAYS, "paso_m": round(step, 1), "pixel_m": round(px, 1),
        },
        "dem": {"teselas": dem.tiles, "teselas_mar": dem.sea, "segundos_terreno": round(t_dem, 1)},
        "supuestos": _assumptions(p),
        "segundos": round(time.time() - t0, 1),
    }


def _assumptions(p: dict) -> list[str]:
    tiers = REGIONS[p["region"]]["tiers"]
    out = [
        "Terreno: Copernicus DEM GLO-30, modelo de SUPERFICIE (incluye edificios y árboles grandes, "
        "promediados a ~30 m).",
        "Enlace de subida (dispositivo → gateway), que es el que limita el alcance en LoRaWAN.",
        f"Sensibilidad por SF derivada de {p['sens_sf12_dbm']} dBm a SF12 con el SNR mínimo de LoRa "
        "(+2.5 dB por cada SF menor).",
        f"Región {p['region']}: la subida usa SF{tiers[0] if p['region'] == 'US915' else 7}–SF{tiers[-1]}"
        + (" (en US915 no hay SF11/SF12 de subida, por eso el límite es SF10)." if p["region"] == "US915" else "."),
        f"Margen de reserva de {p['fade_margin_db']:g} dB descontado en todas las zonas.",
        "Curvatura de la Tierra k = 4/3; difracción del obstáculo dominante (filo de cuchillo, ITU-R P.526).",
    ]
    if p["env"] == "los":
        out.append("Entorno 'solo terreno': espacio libre + difracción. Es optimista (no incluye reflexión "
                   "en el suelo ni pérdidas por edificios o vegetación).")
    else:
        out.append(f"Sin vista directa: Okumura-Hata {p['env']} con la altura efectiva del gateway sobre el "
                   "terreno promedio a 3–15 km de cada radial, más la difracción del terreno que excede la "
                   "rasante (~6 dB), porque Hata ya incluye la del entorno.")
        out.append(f"Con vista directa despejada (60 % de Fresnel libre sobre el modelo de superficie): espacio "
                   f"libre + difracción + {CLUTTER_DB[p['env']]:g} dB del entorno inmediato del dispositivo (o Hata, "
                   "si sale menor). Así un dispositivo en una ladera que ve al gateway no queda castigado como si "
                   "estuviera tras los cerros. Con vista rasante (0–60 % de Fresnel) se pasa gradualmente a Hata.")
        out.append("Alcance típico: mediana, entre todas las direcciones, de la distancia con cobertura continua "
                   "desde el gateway; el máximo incluye zonas aisladas (laderas con vista directa).")
    out.append("La altura de antena se suma a la superficie del modelo: si el gateway está sobre un edificio "
               "grande, el techo ya puede estar incluido y conviene poner solo la altura del mástil.")
    if DEVICE_LOCATIONS[p["dev_loc"]]:
        out.append(f"Dispositivo en {p['dev_loc']}: +{DEVICE_LOCATIONS[p['dev_loc']]:g} dB de pérdida.")
    out.append("Es una predicción: valídala con mediciones reales (RSSI/SNR en ChirpStack) antes de comprometer "
               "cobertura con un cliente.")
    return out


# ─── Enlace punto a punto (gateway -> dispositivo) ─────────────────────────────

def analyze_link(gw_lat, gw_lon, dev_lat, dev_lon, raw_params: dict | None) -> dict:
    p = normalize(raw_params)
    gw_lat, gw_lon = parse_point(gw_lat, gw_lon, "el gateway")
    dev_lat, dev_lon = parse_point(dev_lat, dev_lon, "el dispositivo")
    d = distance_m(gw_lat, gw_lon, dev_lat, dev_lon)
    if d < 30:
        raise CoverageError("El dispositivo está a menos de 30 m del gateway")
    if d > 80000:
        raise CoverageError("El enlace mide más de 80 km; acorta la distancia")
    t0 = time.time()
    lam = 299.792458 / p["freq_mhz"]
    east_u = (dev_lon - gw_lon) * M_LAT * math.cos(gw_lat * RAD) / d
    north_u = (dev_lat - gw_lat) * M_LAT / d
    L = max(d, HAAT_BAND[1])
    far = _offset(gw_lat, gw_lon, east_u * L, north_u * L)
    dem = Dem(*_bbox_along(gw_lat, gw_lon, [far, (dev_lat, dev_lon)]))
    step = max(15.0, d / 1500.0)
    n = int(math.ceil(d / step))
    s = np.linspace(0.0, d, n + 1)
    lats, lons = _offset(gw_lat, gw_lon, east_u * s, north_u * s)
    z = dem.sample(lats, lons)
    sh = np.arange(HAAT_BAND[0], HAAT_BAND[1] + 1, 100.0)
    hb = float(_hb_eff(float(z[0]), p, dem.sample(*_offset(gw_lat, gw_lon, east_u * sh, north_u * sh))))

    g_gw, g_dev = guards(p)
    d1 = s[1:-1]
    d2 = d - d1
    valid = (d1 >= g_gw) & (d2 >= g_dev)
    f1 = np.sqrt(lam * d1 * d2 / d)
    bulge = d1 * d2 / (2 * KRE)
    terrain_eff = z[1:-1] + bulge

    def clearance_ratio(h_site: float) -> tuple[float, int]:
        zs, zp = z[0] + h_site, z[-1] + p["h_dev"]
        c = zs + (zp - zs) * d1 / d - terrain_eff
        q = np.where(valid, c / f1, np.inf)
        i = int(np.argmin(q))
        return float(q[i]), i

    ratio, iob = clearance_ratio(p["h_gw"])
    pl = path_loss(np.array([d]), np.array([ratio]), np.array([hb]), p)
    total = float(pl["total"][0])
    is_los = bool(pl["is_los"][0])
    nlos = None if pl["nlos"] is None else float(pl["nlos"][0])
    los_branch = float(pl["los_branch"][0])
    w_los = float(pl["w_los"][0])
    if p["env"] == "los":
        regime = "Solo terreno: espacio libre + difracción"
    elif not is_los:
        regime = "Sin vista directa: Okumura-Hata + exceso de difracción"
    elif los_branch >= nlos:
        regime = "Vista directa: Okumura-Hata (menor que espacio libre + entorno)"
    elif w_los >= 1:
        regime = f"Vista directa despejada: espacio libre + difracción + entorno del dispositivo ({pl['clutter']:g} dB)"
    else:
        regime = (f"Vista directa rasante: {round(w_los * 100)} % espacio libre + entorno, "
                  f"{round((1 - w_los) * 100)} % Okumura-Hata")
    rssi = device_side_db(p) - total
    sens = sensitivities(p)
    region = REGIONS[p["region"]]
    margins = []
    for sf in range(7, 13):
        m = rssi - p["fade_margin_db"] - sens[sf]
        margins.append({"sf": sf, "dr": region["dr"].get(sf), "permitido": sf <= region["tiers"][-1],
                        "sens_dbm": round(sens[sf], 1), "margen_db": round(m, 1)})

    def best_sf(r: float) -> int | None:
        for sf in range(7, region["tiers"][-1] + 1):
            if r - p["fade_margin_db"] >= sens[sf]:
                return sf
        return None

    best = best_sf(rssi)
    # cota optimista: espacio libre + difracción completa (sin pérdidas del entorno)
    rssi_los = device_side_db(p) - float(path_loss(np.array([d]), np.array([ratio]), np.array([hb]),
                                                   {**p, "env": "los"})["total"][0])

    def mast_needed(min_ratio: float) -> float | None:
        for h in np.arange(1.0, 150.5, 0.5):
            if clearance_ratio(float(h))[0] >= min_ratio:
                return float(h)
        return None

    zs, zp = z[0] + p["h_gw"], z[-1] + p["h_dev"]
    ob = None
    if math.isfinite(ratio) and ratio < 0.6:
        c = zs + (zp - zs) * d1[iob] / d - terrain_eff[iob]
        ob = {
            "dist_desde_gateway_m": round(float(d1[iob])), "cota_terreno_msnm": round(float(z[1:-1][iob]), 1),
            "despeje_linea_vista_m": round(float(c), 1),
            "falta_para_60pct_fresnel_m": round(float(0.6 * f1[iob] - c), 1),
            "lat": round(float(lats[1:-1][iob]), 6), "lon": round(float(lons[1:-1][iob]), 6),
        }

    # perfil reducido para la gráfica
    idx = np.unique(np.linspace(0, n, min(n + 1, 300)).round().astype(int))
    los = zs + (zp - zs) * s / d
    with np.errstate(invalid="ignore"):
        f1_full = np.sqrt(np.maximum(lam * s * (d - s) / d, 0.0))
    bulge_full = s * (d - s) / (2 * KRE)
    profile = {
        "dist_km": [round(float(x) / 1000, 3) for x in s[idx]],
        "terreno_m": [round(float(x), 1) for x in z[idx]],
        "terreno_curvo_m": [round(float(x), 1) for x in (z + bulge_full)[idx]],
        "linea_vista_m": [round(float(x), 1) for x in los[idx]],
        "fresnel60_m": [round(float(x), 1) for x in (los - 0.6 * f1_full)[idx]],
        "fresnel_m": [round(float(x), 1) for x in (los - f1_full)[idx]],
    }
    verdict = ("LIBRE (línea de vista + 60 % Fresnel)" if ratio >= 0.6
               else "LÍNEA DE VISTA, Fresnel invadido" if ratio >= 0 else "OBSTRUIDO")
    bearing = (math.degrees(math.atan2(east_u, north_u)) + 360) % 360
    return {
        "version": MODEL_VERSION,
        "gateway": {"lat": gw_lat, "lon": gw_lon, "elev_msnm": round(float(z[0]), 1), "h_m": p["h_gw"],
                    "altura_efectiva_m": round(hb, 1)},
        "dispositivo": {"lat": dev_lat, "lon": dev_lon, "elev_msnm": round(float(z[-1]), 1), "h_m": p["h_dev"]},
        "distancia_km": round(d / 1000, 3), "rumbo_deg": round(bearing, 1),
        "veredicto": verdict, "despeje_sobre_f1": None if not math.isfinite(ratio) else round(ratio, 2),
        "obstaculo": ob,
        "perdidas_db": {
            "espacio_libre": round(float(pl["fspl"][0]), 1),
            "hata": None if pl["hata"] is None else round(float(pl["hata"][0]), 1),
            "difraccion": round(float(pl["j"][0]), 1), "exceso_difraccion": round(float(pl["j_eff"][0]), 1),
            "rama_sin_vista": None if nlos is None else round(nlos, 1),
            "rama_vista_directa": round(los_branch, 1) if is_los else None,
            "entorno_dispositivo": pl["clutter"],
            "ubicacion_dispositivo": DEVICE_LOCATIONS[p["dev_loc"]], "total_trayecto": round(total, 1),
            "modelo_aplicado": regime,
        },
        "rssi_previsto_dbm": round(rssi, 1),
        "margenes": margins, "mejor_sf": best,
        "mejor_dr": region["dr"].get(best) if best else None,
        "rssi_solo_terreno_dbm": round(rssi_los, 1), "mejor_sf_solo_terreno": best_sf(rssi_los),
        "mastil_para_linea_vista_m": mast_needed(0.0),
        "mastil_para_60pct_fresnel_m": mast_needed(0.6),
        "perfil": profile,
        "params": p,
        "supuestos": _assumptions(p),
        "segundos": round(time.time() - t0, 1),
    }


# ─── Búsqueda del mejor sitio cercano ──────────────────────────────────────────

def _compass(deg: float) -> str:
    return COMPASS8[int(((deg + 22.5) % 360) // 45)]


def _best_sf(rssi: float, p: dict) -> int | None:
    sens = sensitivities(p)
    for sf in range(7, REGIONS[p["region"]]["tiers"][-1] + 1):
        if rssi - p["fade_margin_db"] >= sens[sf]:
            return sf
    return None


def _quick_link(dem: "Dem", gw_lat: float, gw_lon: float, dev_lat: float, dev_lon: float,
                p: dict) -> tuple[float, float] | None:
    """RSSI previsto (dBm) y despeje/F1 de un enlace: el núcleo de analyze_link, sobre un terreno ya cargado."""
    d = distance_m(gw_lat, gw_lon, dev_lat, dev_lon)
    if d < 30:
        return None
    lam = 299.792458 / p["freq_mhz"]
    east_u = (dev_lon - gw_lon) * M_LAT * math.cos(gw_lat * RAD) / d
    north_u = (dev_lat - gw_lat) * M_LAT / d
    s = np.linspace(0.0, d, int(math.ceil(d / max(15.0, d / 1500.0))) + 1)
    z = dem.sample(*_offset(gw_lat, gw_lon, east_u * s, north_u * s))
    sh = np.arange(HAAT_BAND[0], HAAT_BAND[1] + 1, 100.0)
    hb = float(_hb_eff(float(z[0]), p, dem.sample(*_offset(gw_lat, gw_lon, east_u * sh, north_u * sh))))
    g_gw, g_dev = guards(p)
    d1 = s[1:-1]
    d2 = d - d1
    valid = (d1 >= g_gw) & (d2 >= g_dev)
    zs, zp = z[0] + p["h_gw"], z[-1] + p["h_dev"]
    c = zs + (zp - zs) * d1 / d - (z[1:-1] + d1 * d2 / (2 * KRE))
    q = np.where(valid, c / np.sqrt(np.maximum(lam * d1 * d2 / d, 1e-9)), np.inf)
    ratio = float(q.min()) if q.size else math.inf
    pl = path_loss(np.array([d]), np.array([ratio]), np.array([hb]), p)
    return device_side_db(p) - float(pl["total"][0]), ratio


_streets_cache: "OrderedDict[tuple, np.ndarray]" = OrderedDict()


def _overpass_try(url: str, query: str, timeout_s: float) -> tuple[dict | None, str | None]:
    """Una consulta a un servidor Overpass: (datos, None) o (None, motivo del fallo)."""
    try:
        r = requests.post(url, data={"data": query}, headers={"User-Agent": UA, "Accept": "application/json"},
                          timeout=(6, max(5.0, timeout_s)))
    except requests.Timeout:
        return None, "tiempo agotado"
    except requests.RequestException:
        return None, "sin conexión"
    if r.status_code in (429, 502, 503, 504):
        return None, "saturados"
    if r.status_code != 200 or "json" not in r.headers.get("Content-Type", ""):
        return None, "con fallas"  # algunos espejos devuelven 200 con una página de error
    try:
        data = r.json()
    except ValueError:
        return None, "con fallas"
    if "error" in str(data.get("remark", "")).lower():
        return None, "tiempo agotado"
    return data, None


def _streets(lat0: float, lon0: float, radius_m: float, budget_s: float = 35.0) -> tuple[np.ndarray | None, str | None]:
    """Puntos (m al este, m al norte del origen) cada ~25 m sobre las calles residenciales de OpenStreetMap.
    A Overpass solo va la caja de coordenadas. Los servidores públicos se saturan seguido: se consulta a todos en
    paralelo y gana la primera respuesta válida; si fallan rápido se reintenta una vez, sin pasar de budget_s
    segundos. Si nadie responde, la búsqueda sigue sin este filtro."""
    key = (round(lat0, 4), round(lon0, 4), int(radius_m))
    if key in _streets_cache:
        _streets_cache.move_to_end(key)
        return _streets_cache[key], None
    kx = M_LAT * math.cos(lat0 * RAD)
    dlat, dlon = radius_m / M_LAT, radius_m / kx
    query = (f'[out:json][timeout:25];way["highway"~"^(residential|living_street)$"]'
             f'({lat0 - dlat:.5f},{lon0 - dlon:.5f},{lat0 + dlat:.5f},{lon0 + dlon:.5f});out skel geom qt;')
    deadline = time.time() + budget_s
    errs: list[str] = []
    data = None
    pool = ThreadPoolExecutor(max_workers=len(OVERPASS_URLS), thread_name_prefix="overpass")
    try:
        for attempt in range(2):
            left = deadline - time.time()
            if left < 8:
                break
            if attempt:
                time.sleep(3.0)
                left -= 3.0
            pending = {pool.submit(_overpass_try, u, query, min(25.0, left - 1)) for u in OVERPASS_URLS}
            while pending and data is None:
                done, pending = futures_wait(pending, timeout=max(0.1, deadline - time.time()),
                                             return_when=FIRST_COMPLETED)
                if not done:  # se acabó el tiempo
                    errs.append("tiempo agotado")
                    break
                for f in done:
                    d, err = f.result()
                    if d is not None and data is None:
                        data = d
                    elif err:
                        errs.append(err)
            if data is not None or time.time() >= deadline:
                break
    finally:
        pool.shutdown(wait=False, cancel_futures=True)  # las consultas que sigan en curso se descartan
    if data is None:
        return None, "servidores de Overpass " + " / ".join(dict.fromkeys(errs or ["sin respuesta"]))
    pts = []
    for el in data.get("elements", []):
        geom = [g for g in (el.get("geometry") or []) if g and "lat" in g and "lon" in g]
        if not geom:
            continue
        xy = np.array([[(g["lon"] - lon0) * kx, (g["lat"] - lat0) * M_LAT] for g in geom])
        pts.append(xy[:1])
        if len(xy) > 1:  # densifica cada tramo a ~25 m
            seg = np.diff(xy, axis=0)
            nsub = np.maximum(1, np.ceil(np.hypot(seg[:, 0], seg[:, 1]) / 25.0).astype(int))
            idx = np.repeat(np.arange(len(seg)), nsub)
            t = (np.arange(nsub.sum()) - np.repeat(np.cumsum(nsub) - nsub, nsub) + 1) / np.repeat(nsub, nsub)
            pts.append(xy[idx] + seg[idx] * t[:, None])
    arr = np.concatenate(pts) if pts else np.zeros((0, 2))
    _streets_cache[key] = arr
    while len(_streets_cache) > 8:
        _streets_cache.popitem(last=False)
    return arr, None


def _near(points: np.ndarray | None, e: np.ndarray, n: np.ndarray, r: float, cell: float = 25.0) -> np.ndarray | None:
    """Qué puntos (e, n) tienen algún punto de calle a <= r metros (rejilla dilatada, sin matrices enormes)."""
    if points is None:
        return None
    if len(points) == 0 or len(e) == 0:
        return np.zeros(len(e), dtype=bool)
    x0, y0 = e.min() - r - cell, n.min() - r - cell
    W = int((e.max() + r + cell - x0) // cell) + 1
    H = int((n.max() + r + cell - y0) // cell) + 1
    occ = np.zeros((H, W), dtype=bool)
    ix = np.floor((points[:, 0] - x0) / cell).astype(int)
    iy = np.floor((points[:, 1] - y0) / cell).astype(int)
    ok = (ix >= 0) & (ix < W) & (iy >= 0) & (iy < H)
    occ[iy[ok], ix[ok]] = True
    near = np.zeros_like(occ)
    k = int(math.ceil(r / cell))
    for dy in range(-k, k + 1):
        for dx in range(-k, k + 1):
            if (dx * dx + dy * dy) * cell * cell > r * r:
                continue
            near[max(0, dy):H + min(0, dy), max(0, dx):W + min(0, dx)] |= \
                occ[max(0, -dy):H + min(0, -dy), max(0, -dx):W + min(0, -dx)]
    return near[np.floor((n - y0) / cell).astype(int), np.floor((e - x0) / cell).astype(int)]


def _site_metrics(pol: dict, p: dict, R: float, off_e: np.ndarray, off_n: np.ndarray) -> dict:
    """Métricas por sitio; las áreas se miden dentro de la zona de interés (radio R alrededor del origen),
    para comparar a todos los candidatos sobre la misma zona."""
    D, theta = pol["D"], pol["theta"]
    n_sites, n_rays, _ = pol["rssi"].shape
    tier = _assign_tiers(pol["rssi"], p, sensitivities(p))
    edges = np.concatenate([[0.0], (D[:-1] + D[1:]) / 2, [R]])
    ring = (math.pi / n_rays) * (edges[1:] ** 2 - edges[:-1] ** 2)
    xe = off_e[:, None, None] + np.sin(theta)[None, :, None] * D[None, None, :]
    yn = off_n[:, None, None] + np.cos(theta)[None, :, None] * D[None, None, :]
    w = ring[None, None, :] * ((xe ** 2 + yn ** 2) <= R * R)
    cov = tier >= 0
    reach = _continuous_reach(cov.reshape(n_sites * n_rays, -1), D).reshape(n_sites, n_rays)
    return {
        "area": (cov * w).sum(axis=(1, 2)) / 1e6,
        "best": ((tier == 0) * w).sum(axis=(1, 2)) / 1e6,
        "los": ((pol["ratio"] >= 0) * w).sum(axis=(1, 2)) / np.maximum(w.sum(axis=(1, 2)), 1.0) * 100,
        "reach_typ": np.median(reach, axis=1) / 1000,
        "reach_max": np.where(cov, D[None, None, :], 0.0).max(axis=(1, 2)) / 1000,
        "hb": pol["hb"].mean(axis=1),
        "z0": pol["z0"],
    }


def validate_search(lat, lon, raw_params: dict | None, search_km) -> tuple[float, float, dict, float]:
    p = normalize(raw_params)
    lat, lon = parse_point(lat, lon, "el punto de búsqueda")
    try:
        km = float(search_km)
    except (TypeError, ValueError):
        raise CoverageError("Radio de búsqueda inválido")
    if not (math.isfinite(km) and SEARCH_KM["min"] <= km <= SEARCH_KM["max"]):
        raise CoverageError(f"El radio de búsqueda debe estar entre {SEARCH_KM['min']:g} y {SEARCH_KM['max']:g} km")
    return lat, lon, p, km


def search_sites(lat, lon, raw_params: dict | None, search_km=SEARCH_KM["default"], must_cover: bool = False,
                 progress=None) -> dict:
    """Mejores sitios para el gateway alrededor de un punto. progress(etapa, fracción) informa el avance."""
    lat, lon, p, km = validate_search(lat, lon, raw_params, search_km)
    prog = progress or (lambda stage, frac: None)
    key = _cache_key("search", round(lat, 6), round(lon, 6), p, km, bool(must_cover))
    hit = _cache_get(key)
    if hit:
        return {**hit, "cache": True}
    prog("En espera de otro cálculo en curso…", 0.0)
    with _compute_lock:
        hit = _cache_get(key)
        if hit:
            return {**hit, "cache": True}
        res = _search(lat, lon, p, km * 1000.0, bool(must_cover), prog)
        if res["calles"]["verificado"]:  # si Overpass falló, la siguiente búsqueda lo reintenta
            _cache_put(key, res)
    return {**res, "cache": False}


def _search(lat0: float, lon0: float, p: dict, Rs: float, must_cover: bool, prog) -> dict:
    t0 = time.time()
    R = p["radius_km"] * 1000.0
    g = max(100.0, Rs / 12.0)  # paso de la malla de candidatos
    # las calles se piden en paralelo mientras se carga el terreno y se evalúa la malla
    pool = ThreadPoolExecutor(max_workers=1)
    streets_job = pool.submit(_streets, lat0, lon0, Rs + STREET_R + 2 * g)
    pool.shutdown(wait=False)
    ext = Rs + max(R, HAAT_BAND[1])
    prog("Cargando el terreno de la zona…", 0.03)
    dem = Dem(*_bbox_along(lat0, lon0, [_offset(lat0, lon0, ext, ext), _offset(lat0, lon0, -ext, -ext)]))
    t_dem = time.time() - t0

    # malla de candidatos en m al este / norte del punto indicado; el primero es el propio punto
    k = int(math.floor(Rs / g + 1e-9))
    E, N = np.meshgrid(np.arange(-k, k + 1) * g, np.arange(-k, k + 1) * g)
    keep = E ** 2 + N ** 2 <= Rs ** 2 + 1e-6
    ce, cn = E[keep].ravel(), N[keep].ravel()
    order = np.argsort(np.hypot(ce, cn), kind="stable")
    ce, cn = ce[order], cn[order]
    n_c = len(ce)
    clat, clon = _offset(lat0, lon0, ce, cn)

    stage = f"Evaluando {n_c} puntos candidatos con el terreno…"
    prog(stage, 0.15)
    step_c = max(60.0, R / 125.0)
    met = _site_metrics(_polar_many(dem, clat, clon, p, COARSE_RAYS, step_c, R,
                                    on_chunk=lambda f: prog(stage, 0.15 + 0.5 * f)), p, R, ce, cn)
    score = met["area"] + 1e-3 * met["best"]

    prog("Revisando calles residenciales cercanas (OpenStreetMap)…", 0.66)
    try:
        pts, street_err = streets_job.result(timeout=max(1.0, STREETS_BUDGET_S - (time.time() - t0)))
    except FuturesTimeout:
        pts, street_err = None, "servidores de Overpass sin respuesta a tiempo"
    casas = _near(pts, ce, cn, STREET_R)
    use_casas = casas is not None and bool(casas[1:].any())

    def covers_origin(e: float, n: float) -> bool:
        la, lo = _offset(lat0, lon0, e, n)
        q = _quick_link(dem, la, lo, lat0, lon0, p)
        return q is None or _best_sf(q[0], p) is not None

    notes = []
    eligible = np.ones(n_c, dtype=bool)
    eligible[0] = False  # el punto indicado se reporta aparte
    if casas is None:
        notes.append(f"No se pudo consultar OpenStreetMap ({street_err}): los sitios no tienen verificadas las "
                     "calles cercanas; revisa la imagen satelital antes de proponerlos.")
    elif use_casas:
        eligible &= casas
    else:
        notes.append("No hay calles residenciales mapeadas cerca de los candidatos: se proponen puntos sin "
                     "verificar caserío (revisa la imagen satelital).")
    covers = None
    if must_cover:
        prog("Revisando qué candidatos dan cobertura al punto indicado…", 0.71)
        covers = np.array([covers_origin(ce[i], cn[i]) for i in range(n_c)])
        if (eligible & covers).any():
            eligible &= covers
        else:
            notes.append("Ningún candidato daría cobertura al punto indicado con estos parámetros; "
                         "se ordenan solo por área.")
            covers = None

    # finalistas separados entre sí, afinados con sus 8 vecinos a media malla
    sep = max(2 * g, Rs / 4.0)
    finalists: list[int] = []
    for i in np.argsort(-score, kind="stable"):
        if eligible[i] and all(math.hypot(ce[i] - ce[j], cn[i] - cn[j]) >= sep for j in finalists):
            finalists.append(int(i))
            if len(finalists) == N_FINALISTS:
                break
    prog("Afinando los mejores puntos…", 0.75)
    h = g / 2.0
    offs = [(dx, dy) for dx in (-h, 0.0, h) for dy in (-h, 0.0, h) if dx or dy]
    refined = [(float(ce[i]), float(cn[i]), None if casas is None else bool(casas[i])) for i in finalists]
    if finalists:
        ne = np.array([ce[i] + dx for i in finalists for dx, _ in offs])
        nn = np.array([cn[i] + dy for i in finalists for _, dy in offs])
        nlat, nlon = _offset(lat0, lon0, ne, nn)
        nmet = _site_metrics(_polar_many(dem, nlat, nlon, p, COARSE_RAYS, step_c, R), p, R, ne, nn)
        nscore = nmet["area"] + 1e-3 * nmet["best"]
        ncasas = _near(pts, ne, nn, STREET_R)
        for f, i in enumerate(finalists):
            block = range(f * len(offs), (f + 1) * len(offs))
            for j in sorted(block, key=lambda j: -nscore[j]):
                if nscore[j] <= score[i]:
                    break
                if ne[j] ** 2 + nn[j] ** 2 > Rs ** 2 or (use_casas and not ncasas[j]):
                    continue
                if covers is not None and not covers_origin(ne[j], nn[j]):
                    continue
                refined[f] = (float(ne[j]), float(nn[j]), None if ncasas is None else bool(ncasas[j]))
                break

    # referencia: lo mejor que permite el relieve aunque no haya calles cerca (no se propone para instalar)
    ref_i = None
    if use_casas:
        mask = ~casas
        mask[0] = False
        if covers is not None:
            mask &= covers
        if mask.any():
            j = int(np.argmax(np.where(mask, score, -np.inf)))
            if score[j] > 1.1 * max([score[i] for i in finalists] or [0.0]):
                ref_i = j

    prog("Calculando con más detalle los mejores sitios…", 0.82)
    step_f = max(40.0, R / 250.0)
    fe = np.array([0.0] + [r[0] for r in refined] + ([float(ce[ref_i])] if ref_i is not None else []))
    fn = np.array([0.0] + [r[1] for r in refined] + ([float(cn[ref_i])] if ref_i is not None else []))
    flat, flon = _offset(lat0, lon0, fe, fn)
    fm = _site_metrics(_polar_many(dem, flat, flon, p, FINE_RAYS, step_f, R), p, R, fe, fn)
    zone_km2 = math.pi * R * R / 1e6
    base = float(fm["area"][0])

    def site(j: int, calles, sid: int | None = None) -> dict:
        e, n = float(fe[j]), float(fn[j])
        la, lo = float(flat[j]), float(flon[j])
        d = math.hypot(e, n)
        a = float(fm["area"][j])
        brg = (math.degrees(math.atan2(e, n)) + 360) % 360
        o = {
            "lat": round(la, 6), "lon": round(lo, 6), "elev_msnm": round(float(fm["z0"][j]), 1),
            "dist_m": int(round(d)), "rumbo_deg": int(round(brg)) % 360 if d >= 1 else None,
            "rumbo": _compass(brg) if d >= 1 else None,
            "area_km2": round(a, 2), "area_pct": round(a / zone_km2 * 100, 1),
            "mejor_zona_km2": round(float(fm["best"][j]), 2),
            "alcance_tipico_km": round(float(fm["reach_typ"][j]), 2),
            "alcance_max_km": round(float(fm["reach_max"][j]), 2),
            "vista_directa_pct": round(float(fm["los"][j]), 1),
            "altura_efectiva_m": round(float(fm["hb"][j]), 1),
            "calles_cerca": calles,
            "maps_url": f"https://www.google.com/maps/search/?api=1&query={la:.6f},{lo:.6f}",
        }
        if sid is not None:
            o["id"] = sid
        if j > 0:
            o["ganancia_km2"] = round(a - base, 2)
            o["ganancia_pct"] = round((a - base) / base * 100, 1) if base >= 0.05 else None
            q = _quick_link(dem, la, lo, lat0, lon0, p)
            if q is not None:
                sf = _best_sf(q[0], p)
                o["punto_indicado"] = {"rssi_dbm": round(q[0], 1), "mejor_sf": sf, "cubierto": sf is not None}
        return o

    ranked = sorted(range(1, 1 + len(refined)), key=lambda j: -(fm["area"][j] + 1e-3 * fm["best"][j]))
    sites = [site(j, refined[j - 1][2], k + 1) for k, j in enumerate(ranked[:N_SITES])]
    ref = None
    if ref_i is not None and fm["area"][-1] > 1.05 * max([s["area_km2"] for s in sites] or [0.0]):
        ref = site(len(fe) - 1, False)

    if not sites:
        concl = "No se encontraron candidatos que cumplan los criterios dentro del radio de búsqueda."
    else:
        b = sites[0]
        gp = b.get("ganancia_pct")
        where = f"a {b['dist_m']} m al {b['rumbo']} ({b['elev_msnm']:,.0f} m s.n.m.)"
        if gp is None or gp >= 10:
            concl = (f"El sitio 1, {where}, cubriría {b['area_km2']:.1f} km²"
                     + (f": {gp:+.0f} % frente al punto indicado ({base:.1f} km²)." if gp is not None
                        else f", frente a {base:.1f} km² del punto indicado."))
        else:
            concl = (f"Ningún candidato{' con calles cercanas' if use_casas else ''} mejora el punto indicado en más "
                     f"de 10 % (el mejor, {where}, cambia {gp:+.0f} %): el punto ya está entre los mejores de la zona.")

    metodo = [
        f"Malla de {n_c} puntos cada {g:.0f} m dentro de {Rs / 1000:g} km del punto indicado, evaluados con el mismo "
        f"modelo de cobertura a resolución reducida ({COARSE_RAYS} radiales, muestra cada {step_c:.0f} m).",
        f"Los {len(finalists)} mejores, separados al menos {sep:.0f} m, se afinaron con sus vecinos a {h:.0f} m y se "
        f"recalcularon con {FINE_RAYS} radiales cada {step_f:.0f} m; el cálculo completo de un sitio "
        f"({N_RAYS} radiales) puede variar unos puntos porcentuales.",
        f"Todas las áreas se miden sobre la misma zona de interés: círculo de {R / 1000:g} km alrededor del punto "
        "indicado.",
        f"Misma antena en todos los candidatos: {p['h_gw']:g} m sobre la superficie del modelo (en edificios altos "
        "el techo ya está incluido).",
    ]
    if casas is not None:
        metodo.append(f"Instalable = con una calle residencial de OpenStreetMap a {STREET_R:.0f} m o menos (indicio de "
                      "casas o edificios con energía). En zonas mal mapeadas puede faltar caserío real.")
    if must_cover:
        metodo.append("Solo se consideran candidatos que, con estos parámetros, darían cobertura al punto indicado.")
    metodo.append("Antes de decidir, confirma en sitio energía, acceso, estructura para el mástil y permiso del "
                  "propietario.")

    return {
        "version": MODEL_VERSION,
        "centro": {"lat": round(lat0, 6), "lon": round(lon0, 6)},
        "radio_busqueda_km": Rs / 1000, "zona_km": R / 1000, "zona_km2": round(zone_km2, 1),
        "cubrir_punto": must_cover, "malla_m": int(round(g)), "separacion_m": int(round(sep)),
        "candidatos_evaluados": int(n_c + len(finalists) * len(offs)),
        "calles": {"verificado": casas is not None, "radio_m": STREET_R, "error": street_err,
                   "con_calles": None if casas is None else int(casas.sum()),
                   "fuente": "OpenStreetMap (calles residenciales)"},
        "original": site(0, None if casas is None else bool(casas[0])),
        "sitios": sites,
        "referencia": ref,
        "malla": [[round(float(a), 6), round(float(b), 6), round(float(x), 1),
                   None if casas is None else bool(casas[i])]
                  for i, (a, b, x) in enumerate(zip(clat, clon, met["area"]))],
        "conclusion": concl,
        "notas": notes,
        "metodo": metodo,
        "params": p,
        "resolucion": {"criba": {"radiales": COARSE_RAYS, "paso_m": round(step_c, 1)},
                       "afinado": {"radiales": FINE_RAYS, "paso_m": round(step_f, 1)}},
        "dem": {"teselas": dem.tiles, "teselas_mar": dem.sea, "segundos_terreno": round(t_dem, 1)},
        "segundos": round(time.time() - t0, 1),
    }


# ─── Orografía: perfiles hacia los 4 puntos cardinales ─────────────────────────

PLAN_RADIUS_KM = {"urbano": 2.0, "suburbano": 5.0, "rural": 12.0, "los": 12.0}  # radio de planeación por gateway
OROGRAPHY_DIRS = (("N", "norte", 0.0), ("E", "este", 90.0), ("S", "sur", 180.0), ("O", "oeste", 270.0))
OROGRAPHY_KM = {"min": 0.5, "max": 20.0}


MAX_PROFILE_TARGETS = 6


def orography(lat, lon, raw_params: dict | None, dist_km=None, targets: list | None = None) -> dict:
    """Perfiles de terreno y línea de vista desde el sitio hacia otros puntos, para ver el relieve que lo rodea.
    targets: [{lat, lon, clave, etiqueta, nombre, tipo}] (sitios propuestos, punto fuera de cobertura…); sin
    targets se usan N, E, S y O a dist_km (por omisión, el radio de planeación del entorno)."""
    p = normalize(raw_params)
    lat, lon = parse_point(lat, lon, "el sitio")
    pts = []
    km = None
    if targets:
        if not isinstance(targets, list) or len(targets) > MAX_PROFILE_TARGETS:
            raise CoverageError(f"Se aceptan hasta {MAX_PROFILE_TARGETS} puntos para los perfiles")
        for t in targets:
            if not isinstance(t, dict):
                raise CoverageError("Punto de perfil inválido")
            tlat, tlon = parse_point(t.get("lat"), t.get("lon"), "un punto del perfil")
            if distance_m(lat, lon, tlat, tlon) < 30:
                continue  # es el propio sitio
            label = str(t.get("etiqueta") or t.get("clave") or "Punto")[:60]
            pts.append((str(t.get("clave") or "")[:3], label, str(t.get("nombre") or label.lower())[:60],
                        str(t.get("tipo") or "punto")[:12], tlat, tlon))
        if not pts:
            raise CoverageError("Ningún punto de perfil está a más de 30 m del sitio")
        criterio = "puntos elegidos"
    else:
        if dist_km in (None, "", 0, "auto"):
            km = PLAN_RADIUS_KM.get(p["env"], 5.0)
            criterio = f"radio de planeación para entorno {p['env'] if p['env'] != 'los' else 'de solo terreno'}"
        else:
            try:
                km = float(dist_km)
            except (TypeError, ValueError):
                raise CoverageError("Distancia de los perfiles inválida")
            if not (OROGRAPHY_KM["min"] <= km <= OROGRAPHY_KM["max"]):
                raise CoverageError(f"La distancia de los perfiles debe estar entre {OROGRAPHY_KM['min']:g} y "
                                    f"{OROGRAPHY_KM['max']:g} km")
            criterio = "distancia elegida"
        for code, name, az in OROGRAPHY_DIRS:
            dlat, dlon = _offset(lat, lon, math.sin(az * RAD) * km * 1000.0, math.cos(az * RAD) * km * 1000.0)
            pts.append((code, f"{name.capitalize()} ({km:g} km)", f"el {name}", "cardinal", float(dlat), float(dlon)))
    t0 = time.time()
    items = []
    for clave, label, name, tipo, tlat, tlon in pts:
        a = analyze_link(lat, lon, tlat, tlon, raw_params)
        terr, dist = a["perfil"]["terreno_m"], a["perfil"]["dist_km"]
        site_z = a["gateway"]["elev_msnm"]
        i_max = int(np.argmax(terr[1:])) + 1 if len(terr) > 1 else 0
        a.update({
            "clave": clave, "etiqueta": label, "nombre": name, "tipo": tipo, "rumbo": _compass(a["rumbo_deg"]),
            "relieve": {"cota_sitio_msnm": site_z, "cota_extremo_msnm": a["dispositivo"]["elev_msnm"],
                        "cota_max_msnm": round(float(terr[i_max]), 1), "cota_max_a_km": round(float(dist[i_max]), 2),
                        "cota_min_msnm": round(float(min(terr)), 1),
                        "desnivel_max_m": round(float(terr[i_max]) - site_z, 1)},
        })
        items.append(a)
    return {"version": MODEL_VERSION, "centro": {"lat": lat, "lon": lon}, "dist_km": km, "criterio": criterio,
            "params": p, "items": items, "segundos": round(time.time() - t0, 1)}


# ─── Relieve para la vista 3D ──────────────────────────────────────────────────

TERRAIN_N = {"min": 32, "max": 512, "default": 320}   # puntos en el lado mayor de la malla
TERRAIN_SPAN_KM = {"min": 0.3, "max": 90.0}


def terrain_grid(south, west, north, east, n=None) -> dict:
    """Cotas del terreno (m s.n.m., el mismo modelo de superficie del cálculo) en una malla regular en grados sobre la
    caja, para dibujar el relieve en 3D. Por filas de norte a sur y columnas de oeste a este, cota = z_min + q * escala_m;
    cada fila va como diferencias sucesivas de q (módulo 65536, uint16 little-endian), comprimida con zlib y en
    base64, que comprime mejor que las cotas tal cual."""
    try:
        s, w, nn, e = (float(v) for v in (south, west, north, east))
    except (TypeError, ValueError):
        raise CoverageError("Caja del relieve inválida")
    if not all(math.isfinite(v) for v in (s, w, nn, e)) or not (-85 <= s < nn <= 85 and -180 <= w < e <= 180):
        raise CoverageError("Caja del relieve inválida")
    h_km = (nn - s) * M_LAT / 1000
    w_km = (e - w) * M_LAT * math.cos((s + nn) / 2 * RAD) / 1000
    if max(h_km, w_km) > TERRAIN_SPAN_KM["max"] or min(h_km, w_km) < TERRAIN_SPAN_KM["min"]:
        raise CoverageError(f"La caja del relieve debe medir entre {TERRAIN_SPAN_KM['min']:g} y "
                            f"{TERRAIN_SPAN_KM['max']:g} km por lado")
    try:
        n = TERRAIN_N["default"] if n in (None, "") else int(n)
    except (TypeError, ValueError):
        raise CoverageError("Resolución del relieve inválida")
    n = int(np.clip(n, TERRAIN_N["min"], TERRAIN_N["max"]))
    nx, ny = (n, max(16, round(n * h_km / w_km))) if w_km >= h_km else (max(16, round(n * w_km / h_km)), n)
    t0 = time.time()
    dem = Dem(s, w, nn, e)
    z = dem.sample(np.linspace(nn, s, ny)[:, None], np.linspace(w, e, nx)[None, :])
    z_min, z_max = float(z.min()), float(z.max())
    esc = max((z_max - z_min) / 65535.0, 0.1)
    q = np.clip(np.round((z - z_min) / esc), 0, 65535).astype(np.int64)
    dq = (np.diff(q, axis=1, prepend=0) & 0xFFFF).astype("<u2")
    return {
        "version": MODEL_VERSION,
        "bounds": [[s, w], [nn, e]], "nx": nx, "ny": ny,
        "z_min": z_min, "z_max": z_max, "escala_m": esc,
        "alturas": base64.b64encode(zlib.compress(dq.tobytes(), 6)).decode(),
        "codificacion": "por fila, diferencias sucesivas de q en uint16 little-endian (módulo 65536) + zlib + base64; "
                        "cota = z_min + q * escala_m; filas de norte a sur, columnas de oeste a este",
        "paso_m": {"x": round(w_km * 1000 / (nx - 1), 1), "y": round(h_km * 1000 / (ny - 1), 1)},
        "dem": {"teselas": dem.tiles, "teselas_mar": dem.sea},
        "segundos": round(time.time() - t0, 2),
    }


def options() -> dict:
    return {
        "defaults": DEFAULTS, "limits": LIMITS, "equipo": EQUIPMENT,
        "regiones": {k: v["label"] for k, v in REGIONS.items()},
        "entornos": ENVIRONMENTS, "ubicaciones": DEVICE_LOCATION_LABELS,
        "busqueda": {"radios_km": [1, 2, 3, 5], "default_km": SEARCH_KM["default"],
                     "min_km": SEARCH_KM["min"], "max_km": SEARCH_KM["max"]},
        "orografia": {"radio_planeacion_km": PLAN_RADIUS_KM, "distancias_km": [1, 2, 3, 5, 10],
                      "min_km": OROGRAPHY_KM["min"], "max_km": OROGRAPHY_KM["max"]},
        "disponible": rasterio is not None, "error": RASTERIO_ERROR,
    }
