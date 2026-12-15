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

MODEL_VERSION = "lora-terrain-2"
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


def _compute_coverage(lat: float, lon: float, p: dict) -> dict:
    t0 = time.time()
    R = p["radius_km"] * 1000.0
    lam = 299.792458 / p["freq_mhz"]
    L = max(R, HAAT_BAND[1])
    step = max(30.0, R / 400.0)
    s_full = np.arange(0.0, L + step * 0.5, step)
    s = s_full[s_full <= R + 1e-6]
    ck = np.arange(2, len(s), 2)
    D = s[ck]
    theta = np.arange(N_RAYS) * (2 * math.pi / N_RAYS)
    north = np.cos(theta)[:, None] * s_full[None, :]
    east = np.sin(theta)[:, None] * s_full[None, :]
    lats, lons = _offset(lat, lon, east, north)

    south_b, west_b, north_b, east_b = _bbox_along(lat, lon, [_offset(lat, lon, L, L), _offset(lat, lon, -L, -L)])
    dem = Dem(south_b, west_b, north_b, east_b)
    t_dem = time.time() - t0
    Zf = dem.sample(lats, lons)
    z0 = float(dem.sample(np.array([lat]), np.array([lon]))[0])
    Zf[:, 0] = z0
    band = (s_full >= HAAT_BAND[0]) & (s_full <= HAAT_BAND[1])
    hb = _hb_eff(z0, p, Zf[:, band])
    Z = Zf[:, :len(s)]

    # geometría común a todos los radiales: dispositivo en cada punto de control, obstáculos en cada muestra
    g_gw, g_dev = guards(p)
    d1 = s[None, :]
    d2 = D[:, None] - d1
    valid = (d1 >= g_gw) & (d2 >= g_dev)
    frac = d1 / D[:, None]
    bulge = d1 * d2 / (2 * KRE)
    inv_f1 = np.where(valid, 1.0 / np.sqrt(np.where(valid, lam * d1 * d2 / D[:, None], 1.0)), 0.0)
    zs = z0 + p["h_gw"]
    ratio = np.empty((N_RAYS, len(D)))
    for r in range(N_RAYS):
        zr = Z[r]
        zp = zr[ck] + p["h_dev"]
        clear = zs + (zp - zs)[:, None] * frac - (zr[None, :] + bulge)
        q = np.where(valid, clear * inv_f1, np.inf)
        ratio[r] = q.min(axis=1)

    pl = path_loss(D[None, :], ratio, hb[:, None], p)
    rssi = device_side_db(p) - pl["total"]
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


def options() -> dict:
    return {
        "defaults": DEFAULTS, "limits": LIMITS, "equipo": EQUIPMENT,
        "regiones": {k: v["label"] for k, v in REGIONS.items()},
        "entornos": ENVIRONMENTS, "ubicaciones": DEVICE_LOCATION_LABELS,
        "disponible": rasterio is not None, "error": RASTERIO_ERROR,
    }
