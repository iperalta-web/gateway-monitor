"""
ChirpStack Gateway Monitor — Backend
Connects to ChirpStack via gRPC-web and serves a REST API for the dashboard.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import struct
import threading
import time
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import requests as http_requests
from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from typing import Optional
from urllib.parse import quote

try:  # cobertura LoRa con terreno; si faltan numpy/rasterio el monitor sigue funcionando
    import lora_coverage
    COVERAGE_IMPORT_ERROR = None
except Exception as _e:
    lora_coverage = None
    COVERAGE_IMPORT_ERROR = str(_e)

try:  # reporte ejecutivo en Word / PDF (python-docx, reportlab)
    import coverage_report
    REPORT_IMPORT_ERROR = None
except Exception as _e:
    coverage_report = None
    REPORT_IMPORT_ERROR = str(_e)

try:  # cobertura Sigfox (método del skill radio-planning) sobre el mismo motor de terreno
    import sigfox_coverage
    SIGFOX_IMPORT_ERROR = None
except Exception as _e:
    sigfox_coverage = None
    SIGFOX_IMPORT_ERROR = str(_e)

try:  # reporte ejecutivo Sigfox (usa los mismos renderizadores de Word / PDF)
    import sigfox_report
    SIGFOX_REPORT_ERROR = None
except Exception as _e:
    sigfox_report = None
    SIGFOX_REPORT_ERROR = str(_e)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("gw-monitor")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CHIRPSTACK_URL   = "https://chripstack.0giotsolutions.com"
TENANT_ID        = "4bafa68e-9663-4fc9-931e-6356266d0efe"
CHIRPSTACK_KEY   = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJhdWQiOiJjaGlycHN0YWNrIiwiaXNzIjoiY2hpcnBzdGFjayIsInN1YiI6Ijg1M2E0ZTFjLTY1OGEtNDRhNy04MGI4LWJhNjJhZGVhYzJkOCIsInR5cCI6ImtleSJ9.QBJ1ew9RY3syb-jHS2DbzEUXjLu6sHdoLnfulH4EFn8"
POLL_INTERVAL    = 30
TOKEN_SECRET     = os.environ.get("TOKEN_SECRET", secrets.token_hex(32))
SESSION_HOURS    = 8

# ─── Email config ──────────────────────────────────────────────────────────────
EMAIL_FROM    = os.environ.get("EMAIL_FROM", "")
EMAIL_TO      = os.environ.get("EMAIL_TO", "")
SMTP_HOST     = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT     = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER     = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")

# ─── User store (in-memory, seeded from env) ──────────────────────────────────
# users = { username: { "password_hash": str, "role": "admin"|"viewer", "name": str } }
ADMIN_USER     = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")

def _hash(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()

users_db: dict = {
    ADMIN_USER: {
        "password_hash": _hash(ADMIN_PASSWORD),
        "role": "admin",
        "name": "Administrador",
    }
}

# active sessions: { token: { "username": str, "expires": datetime } }
sessions: dict = {}
_sessions_lock = threading.Lock()

def create_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)
    with _sessions_lock:
        sessions[token] = {"username": username, "expires": expires}
    return token

def get_session_user(token: str) -> dict | None:
    with _sessions_lock:
        s = sessions.get(token)
        if not s:
            return None
        if datetime.now(timezone.utc) > s["expires"]:
            del sessions[token]
            return None
        return {"username": s["username"], **users_db.get(s["username"], {})}

security = HTTPBearer(auto_error=False)

def require_auth(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if not credentials:
        raise HTTPException(401, "No autenticado")
    user = get_session_user(credentials.credentials)
    if not user:
        raise HTTPException(401, "Sesión expirada o inválida")
    return user

def require_admin(user=Depends(require_auth)):
    if user.get("role") != "admin":
        raise HTTPException(403, "Se requiere rol de administrador")
    return user

# ─── Proto / gRPC-web helpers ─────────────────────────────────────────────────

def _vi_enc(n: int) -> bytes:
    out = b""
    while n > 127:
        out += bytes([0x80 | (n & 0x7F)]); n >>= 7
    return out + bytes([n])

def _vi_dec(data: bytes, pos: int):
    r, s = 0, 0
    while pos < len(data):
        b = data[pos]; pos += 1
        r |= (b & 0x7F) << s
        if not (b & 0x80): break
        s += 7
    return r, pos

def _sf(f: int, v: str) -> bytes:
    enc = v.encode()
    return _vi_enc((f << 3) | 2) + _vi_enc(len(enc)) + enc

def _intf(f: int, v: int) -> bytes:
    return _vi_enc((f << 3) | 0) + _vi_enc(v)

def _grpc_frame(body: bytes) -> bytes:
    return bytes([0]) + struct.pack(">I", len(body)) + body

def decode_proto(data: bytes) -> dict:
    result: dict = {}
    pos = 0
    while pos < len(data):
        tag, pos = _vi_dec(data, pos)
        field = tag >> 3; wire = tag & 0x7
        if wire == 2:
            length, pos = _vi_dec(data, pos)
            val = data[pos:pos + length]; pos += length
            try: decoded = val.decode("utf-8")
            except Exception: decoded = val
            if field in result:
                if not isinstance(result[field], list): result[field] = [result[field]]
                result[field].append(decoded)
            else: result[field] = decoded
        elif wire == 0:
            v, pos = _vi_dec(data, pos); result[field] = v
        elif wire == 1:
            result[field] = struct.unpack("<d", data[pos:pos+8])[0]; pos += 8
        elif wire == 5:
            result[field] = struct.unpack("<f", data[pos:pos+4])[0]; pos += 4
        else:
            break
    return result

def _grpc_post(path: str, proto_body: bytes, token: str) -> bytes:
    r = http_requests.post(
        f"{CHIRPSTACK_URL}{path}",
        data=_grpc_frame(proto_body),
        headers={
            "Content-Type": "application/grpc-web+proto",
            "X-Grpc-Web": "1",
            "Accept": "application/grpc-web+proto",
            "Authorization": f"Bearer {token}",
        },
        timeout=10,
    )
    grpc_status = r.headers.get("Grpc-Status", "0")
    grpc_msg    = r.headers.get("Grpc-Message", "")
    if grpc_status not in ("", "0"):
        raise RuntimeError(f"gRPC {grpc_status}: {grpc_msg}")
    if len(r.content) < 5:
        return b""
    length = struct.unpack(">I", r.content[1:5])[0]
    return r.content[5:5 + length]

# ─── Helpers extra: timestamp & float packing ────────────────────────────────

def _msgf(f: int, b: bytes) -> bytes:
    return _vi_enc((f << 3) | 2) + _vi_enc(len(b)) + b

def _ts_bytes(unix_ts: int) -> bytes:
    return _intf(1, unix_ts)

def _decode_floats(data: bytes) -> list:
    """Decode packed repeated float32."""
    return [struct.unpack("<f", data[i:i+4])[0] for i in range(0, len(data) - 3, 4)]

# ─── ChirpStack: gateway metrics ─────────────────────────────────────────────

def get_gateway_metrics(gateway_id: str, days: int = 7) -> dict:
    """Returns rx/tx counts per day for the last N days."""
    now   = int(datetime.now(timezone.utc).timestamp())
    start = now - days * 86400
    body  = (_sf(1, gateway_id) +
             _msgf(2, _ts_bytes(start)) +
             _msgf(3, _ts_bytes(now)) +
             _intf(4, 1))   # aggregation DAY=1
    try:
        payload = _grpc_post("/api.GatewayService/GetMetrics", body, CHIRPSTACK_KEY)
    except Exception as e:
        return {"error": str(e), "rx_per_day": [], "tx_per_day": [], "timestamps": [], "canales": None}

    resp = decode_proto(payload)
    # RX por frecuencia (campo 4): en qué canales recibe el gateway
    rx_per_freq = _metric_totals(_proto_raw(payload).get(4, [b""])[0])

    def _parse_metric(raw) -> dict:
        if not raw: return {"name": "", "datasets": {}, "timestamps": []}
        if isinstance(raw, str): raw = raw.encode("latin-1")
        m = decode_proto(raw)
        name = m.get(1, "")
        # timestamps at field 2 (repeated Timestamp bytes)
        ts_raw = m.get(2, [])
        if not isinstance(ts_raw, list): ts_raw = [ts_raw]
        timestamps = []
        for t in ts_raw:
            if isinstance(t, str): t = t.encode("latin-1")
            if isinstance(t, bytes):
                tfields = decode_proto(t)
                sec = tfields.get(1, 0)
                timestamps.append(datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%d/%m"))
        # datasets at field 3 (repeated MetricDataset bytes)
        ds_raw = m.get(3, [])
        if not isinstance(ds_raw, list): ds_raw = [ds_raw]
        datasets = {}
        for d in ds_raw:
            if isinstance(d, str): d = d.encode("latin-1")
            if isinstance(d, bytes):
                df = decode_proto(d)
                label = df.get(1, "")
                data_raw = df.get(2, b"")
                if isinstance(data_raw, str): data_raw = data_raw.encode("latin-1")
                if isinstance(data_raw, bytes):
                    floats = _decode_floats(data_raw)
                    datasets[label] = [int(v) for v in floats]
        return {"name": name, "datasets": datasets, "timestamps": timestamps}

    rx = _parse_metric(resp.get(1))
    tx = _parse_metric(resp.get(2))
    rx_per_dr = _parse_metric(resp.get(6))

    # Sum all datasets for total per day
    def _sum_datasets(metric: dict) -> list:
        if not metric["datasets"]: return []
        all_vals = list(metric["datasets"].values())
        if not all_vals: return []
        length = max(len(v) for v in all_vals)
        return [int(sum(v[i] for v in all_vals if i < len(v))) for i in range(length)]

    return {
        "gateway_id": gateway_id,
        "days": days,
        "timestamps": rx.get("timestamps", []),
        "rx_per_day": _sum_datasets(rx),
        "tx_per_day": _sum_datasets(tx),
        "rx_per_dr":  rx_per_dr.get("datasets", {}),
        "total_rx_7d": sum(_sum_datasets(rx)),
        "total_tx_7d": sum(_sum_datasets(tx)),
        "rx_per_freq": rx_per_freq,
        "canales":     channel_usage(rx_per_freq),
    }

# ─── Canales LoRaWAN (US915 / AU915) ─────────────────────────────────────────

def _proto_raw(data: bytes) -> dict:
    """Campos protobuf {número: [valores]}; los de longitud quedan en bytes (sin adivinar si son texto)."""
    out: dict = {}
    pos = 0
    while pos < len(data):
        tag, pos = _vi_dec(data, pos)
        field, wire = tag >> 3, tag & 0x7
        if wire == 2:
            n, pos = _vi_dec(data, pos)
            val = data[pos:pos + n]; pos += n
        elif wire == 0:
            val, pos = _vi_dec(data, pos)
        elif wire == 1:
            val = data[pos:pos + 8]; pos += 8
        elif wire == 5:
            val = data[pos:pos + 4]; pos += 4
        else:
            break
        out.setdefault(field, []).append(val)
    return out

def _metric_totals(raw: bytes) -> dict:
    """Métrica de ChirpStack → {etiqueta: total del periodo} (p. ej. {"904300000": 44})."""
    totals = {}
    for ds in _proto_raw(raw if isinstance(raw, bytes) else b"").get(3, []):
        d = _proto_raw(ds)
        label = d.get(1, [b""])[0]
        label = label.decode("utf-8", "replace") if isinstance(label, bytes) else str(label)
        vals = []
        for blob in d.get(2, []):   # floats empaquetados (o uno por uno, 4 bytes cada uno)
            if isinstance(blob, bytes):
                vals += _decode_floats(blob)
        totals[label] = totals.get(label, 0) + int(round(sum(vals)))
    return totals

# Canales de subida: 64 de 125 kHz cada 200 kHz y 8 de 500 kHz cada 1.6 MHz; la sub-banda k agrupa
# los canales 8(k-1)…8k-1 de 125 kHz y el 64+(k-1) de 500 kHz.
_LORA_PLANS = (("US915", 902_300_000, 903_000_000), ("AU915", 915_200_000, 915_900_000))

def _lora_channel(freq_hz: int) -> dict | None:
    """Canal de subida (US915 o AU915) de una frecuencia; None si no cae en la rejilla."""
    for plan, base125, base500 in _LORA_PLANS:
        n, r = divmod(freq_hz - base125, 200_000)
        if r == 0 and 0 <= n < 64:
            return {"plan": plan, "canal": n, "sub_banda": n // 8 + 1, "ancho_khz": 125}
        n, r = divmod(freq_hz - base500, 1_600_000)
        if r == 0 and 0 <= n < 8:
            return {"plan": plan, "canal": 64 + n, "sub_banda": n + 1, "ancho_khz": 500}
    return None

def _ch_ranges(chs: list) -> str:
    """[8, 9, 10, 11, 65] → "8–11, 65"."""
    out, run = [], []
    for c in sorted(set(chs)):
        if run and c == run[-1] + 1:
            run.append(c)
        else:
            if run: out.append(run)
            run = [c]
    if run: out.append(run)
    return ", ".join(f"{r[0]}–{r[-1]}" if len(r) > 2 else ", ".join(map(str, r)) for r in out)

def channel_usage(per_freq: dict) -> dict:
    """{frecuencia en Hz: mensajes} → canales, sub-bandas y canales callados, para el panel."""
    rows, fuera = {}, []
    for label, n in (per_freq or {}).items():
        try:
            f = int(round(float(label)))
        except (TypeError, ValueError):
            continue
        if n <= 0:
            continue
        ch = _lora_channel(f)
        if ch is None:
            fuera.append({"mhz": round(f / 1e6, 4), "rx": n})
            continue
        row = rows.setdefault((ch["plan"], ch["canal"]), {**ch, "mhz": round(f / 1e6, 4), "rx": 0})
        row["rx"] += n
    total = sum(r["rx"] for r in rows.values()) + sum(x["rx"] for x in fuera)
    activas = sorted({(r["plan"], r["sub_banda"]) for r in rows.values()})
    # Los 8 canales de 125 kHz de cada sub-banda con tráfico aparecen aunque estén en cero: uno callado es una pista
    for plan, sb in activas:
        base = dict((p, b) for p, b, _ in _LORA_PLANS)[plan]
        for n in range(8 * (sb - 1), 8 * sb):
            rows.setdefault((plan, n), {"plan": plan, "canal": n, "sub_banda": sb, "ancho_khz": 125,
                                        "mhz": round((base + n * 200_000) / 1e6, 4), "rx": 0})
    canales = sorted(rows.values(), key=lambda r: (r["plan"], r["canal"]))
    for r in canales:
        r["pct"] = round(100 * r["rx"] / total, 1) if total else 0.0
    sub_bandas, callados = [], []
    for plan, sb in activas:
        en_sb = [r for r in canales if r["plan"] == plan and r["sub_banda"] == sb]
        de125 = [r for r in en_sb if r["ancho_khz"] == 125]
        rx_sb = sum(r["rx"] for r in en_sb)
        sub_bandas.append({
            "plan": plan, "sub_banda": sb, "rx": rx_sb,
            "pct": round(100 * rx_sb / total, 1) if total else 0.0,
            "canales": _ch_ranges([r["canal"] for r in en_sb if r["rx"] > 0 or r["ancho_khz"] == 125]),
            "mhz_min": min(r["mhz"] for r in de125), "mhz_max": max(r["mhz"] for r in de125),
        })
        # Con 40 mensajes o más en la sub-banda, a cada canal le tocarían unos 5: un cero ya no es casualidad
        if sum(r["rx"] for r in de125) >= 40:
            callados += [{"plan": plan, "canal": r["canal"], "mhz": r["mhz"]} for r in de125 if r["rx"] == 0]
    return {"total": total, "sub_bandas": sub_bandas, "canales": canales, "callados": callados,
            "fuera_de_plan": sorted(fuera, key=lambda x: -x["rx"])}

# Canales por dispositivo (métricas de enlace de ChirpStack: suma de todos los gateways que lo oyeron)
_dev_ch_cache: dict = {}
_dev_ch_lock = threading.Lock()
_DEV_CH_TTL = 300   # s

def get_device_channels(dev_eui: str, days: int = 7) -> dict:
    key = (dev_eui.lower(), days)
    with _dev_ch_lock:
        hit = _dev_ch_cache.get(key)
    if hit and time.time() - hit[0] < _DEV_CH_TTL:
        return hit[1]
    now = int(datetime.now(timezone.utc).timestamp())
    body = (_sf(1, dev_eui) + _msgf(2, _ts_bytes(now - days * 86400)) + _msgf(3, _ts_bytes(now)) +
            _intf(4, 1))   # aggregation DAY=1
    payload = _grpc_post("/api.DeviceService/GetLinkMetrics", body, CHIRPSTACK_KEY)
    use = channel_usage(_metric_totals(_proto_raw(payload).get(4, [b""])[0]))
    data = {
        "rx": use["total"],
        "canales": _ch_ranges([r["canal"] for r in use["canales"] if r["rx"] > 0]),
        "sub_bandas": [{"plan": s["plan"], "sub_banda": s["sub_banda"]} for s in use["sub_bandas"]],
        "fuera_de_plan": [x["mhz"] for x in use["fuera_de_plan"]],
    }
    with _dev_ch_lock:
        if len(_dev_ch_cache) > 5000:
            _dev_ch_cache.clear()
        _dev_ch_cache[key] = (time.time(), data)
    return data

# ─── ChirpStack: all devices ──────────────────────────────────────────────────

def get_all_devices() -> list:
    """List all devices across all applications in the tenant."""
    # Step 1: get all applications
    apps_body = _intf(1, 1000) + _sf(4, TENANT_ID)
    apps_payload = _grpc_post("/api.ApplicationService/List", apps_body, CHIRPSTACK_KEY)
    apps_resp = decode_proto(apps_payload)
    app_items = apps_resp.get(2, [])
    if not isinstance(app_items, list): app_items = [app_items]

    applications = []
    for item in app_items:
        if isinstance(item, str): item = item.encode("latin-1")
        if isinstance(item, bytes):
            a = decode_proto(item)
            app_id   = a.get(1, "")
            app_name = a.get(4, "")
            if isinstance(app_id, bytes):
                try: app_id = app_id.decode("utf-8")
                except: app_id = ""
            applications.append({"id": app_id, "name": app_name})

    # Step 2: get devices per application
    # DeviceListItem: dev_eui=1, created_at=2, updated_at=3, last_seen_at=4, name=5
    all_devices = []
    for app in applications:
        if not app["id"]: continue
        try:
            dev_body = _intf(1, 1000) + _sf(4, app["id"])
            dev_payload = _grpc_post("/api.DeviceService/List", dev_body, CHIRPSTACK_KEY)
            dev_resp = decode_proto(dev_payload)
            total = dev_resp.get(1, 0)
            ditems = dev_resp.get(2, [])
            if not isinstance(ditems, list): ditems = [ditems]
            for ditem in ditems:
                if isinstance(ditem, str): ditem = ditem.encode("latin-1")
                if isinstance(ditem, bytes):
                    d = decode_proto(ditem)
                    dev_eui = d.get(1, "")
                    name    = d.get(5, dev_eui)
                    last_seen = _parse_ts_raw(d.get(4))
                    all_devices.append({
                        "dev_eui":         dev_eui,
                        "name":            name,
                        "application_id":  app["id"],
                        "application_name":app["name"],
                        "last_seen_at":    last_seen,
                        "device_profile_name": d.get(8, ""),
                    })
        except Exception as e:
            log.warning(f"Error getting devices for app {app['id']}: {e}")

    # Sort: most recently seen first
    def _sort_key(d):
        ls = d.get("last_seen_at") or ""
        return ls
    all_devices.sort(key=_sort_key, reverse=True)
    return all_devices

def _parse_ts_raw(raw) -> str | None:
    if not raw: return None
    try:
        if isinstance(raw, str): raw = raw.encode("latin-1")
        if isinstance(raw, bytes):
            ts = decode_proto(raw)
            sec = ts.get(1, 0)
            if sec: return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()
    except Exception: pass
    return None

# ─── Site overrides (custom location + metadata per gateway) ─────────────────

SITES_FILE = os.environ.get("SITES_FILE", os.path.join(BASE_DIR, "sites.json"))
_sites_lock = threading.Lock()

def _load_sites() -> dict:
    try:
        if os.path.exists(SITES_FILE):
            with open(SITES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        log.warning(f"Could not load sites.json: {e}")
    return {}

def _save_sites(sites: dict):
    try:
        with open(SITES_FILE, "w", encoding="utf-8") as f:
            json.dump(sites, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.error(f"Could not save sites.json: {e}")

gateway_sites: dict = _load_sites()

# ─── Gateway state ────────────────────────────────────────────────────────────

state = {
    "gateways": [],
    "alerts": [],
    "last_poll": None,
    "error": None,
}
_lock = threading.Lock()

# ─── Parse helpers ─────────────────────────────────────────────────────────────

def _parse_timestamp(raw) -> str | None:
    if not raw: return None
    try:
        if isinstance(raw, str): raw = raw.encode("latin-1")
        ts = decode_proto(raw)
        seconds = ts.get(1, 0)
        if seconds:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
    except Exception: pass
    return None

def _parse_location(raw) -> tuple:
    if not raw: return 0.0, 0.0, 0.0
    try:
        if isinstance(raw, str): raw = raw.encode("latin-1")
        loc = decode_proto(raw)
        return (float(loc.get(1, 0.0) or 0.0),
                float(loc.get(2, 0.0) or 0.0),
                float(loc.get(3, 0.0) or 0.0))
    except Exception: return 0.0, 0.0, 0.0

def _parse_gateway_item(raw_bytes: bytes) -> dict:
    gw = decode_proto(raw_bytes)
    state_map = {0: "NEVER_SEEN", 1: "ONLINE", 2: "OFFLINE"}
    lat, lng, alt = _parse_location(gw.get(5))
    return {
        "gateway_id":   gw.get(2, ""),
        "name":         gw.get(3, gw.get(2, "unknown")),
        "description":  gw.get(4, ""),
        "state":        state_map.get(int(gw.get(10, 0)), "NEVER_SEEN"),
        "last_seen_at": _parse_timestamp(gw.get(9)),
        "created_at":   _parse_timestamp(gw.get(7)),
        "latitude":     round(lat, 7),
        "longitude":    round(lng, 7),
        "altitude":     round(alt, 1),
    }

def get_gateways() -> list:
    body    = _intf(1, 1000) + _sf(4, TENANT_ID)
    payload = _grpc_post("/api.GatewayService/List", body, CHIRPSTACK_KEY)
    resp    = decode_proto(payload)
    items   = resp.get(2, [])
    if not isinstance(items, list): items = [items]
    result  = []
    for item in items:
        if isinstance(item, str): item = item.encode("latin-1")
        if isinstance(item, bytes): result.append(_parse_gateway_item(item))
    return result

# ─── Email alerts ──────────────────────────────────────────────────────────────

def send_email_alert(alert: dict):
    if not all([EMAIL_FROM, EMAIL_TO, SMTP_USER, SMTP_PASSWORD]):
        return
    try:
        is_offline = alert["type"] == "OFFLINE"
        subject = f"{'🔴 Gateway DESCONECTADO' if is_offline else '🟢 Gateway RECONECTADO'}: {alert['name']}"
        ts = datetime.fromisoformat(alert["time"]).strftime("%d/%m/%Y %H:%M:%S UTC")
        color = "#f85149" if is_offline else "#56d364"
        bg    = "#1f0d0d" if is_offline else "#0d1f0d"
        bc    = "#da3633" if is_offline else "#238636"
        label = "OFFLINE" if is_offline else "ONLINE"
        tip   = ("Este gateway dejó de reportar. Verifica la conexión física y de red."
                 if is_offline else
                 "El gateway ha vuelto a estar en línea y reportando correctamente.")
        html = f"""<html><body style="font-family:sans-serif;background:#0f1117;color:#e1e4e8;padding:24px">
          <div style="max-width:500px;margin:auto;background:#161b22;border:1px solid #30363d;border-radius:10px;overflow:hidden">
            <div style="background:{bg};border-bottom:1px solid {bc};padding:16px 24px">
              <h2 style="margin:0;color:{color}">{'🔴 Gateway Desconectado' if is_offline else '🟢 Gateway Reconectado'}</h2>
            </div>
            <div style="padding:24px">
              <table style="width:100%;border-collapse:collapse">
                <tr><td style="color:#8b949e;padding:6px 0;width:130px">Gateway</td><td style="font-weight:600">{alert['name']}</td></tr>
                <tr><td style="color:#8b949e;padding:6px 0">ID</td><td style="font-family:monospace;font-size:.9em">{alert['gateway_id']}</td></tr>
                <tr><td style="color:#8b949e;padding:6px 0">Estado</td><td style="color:{color};font-weight:700">{label}</td></tr>
                <tr><td style="color:#8b949e;padding:6px 0">Hora</td><td>{ts}</td></tr>
              </table>
              <div style="margin-top:20px;padding:12px;background:#0d1117;border-radius:6px;font-size:.85em;color:#8b949e">{tip}</div>
            </div>
          </div></body></html>"""
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"]    = EMAIL_FROM
        msg["To"]      = EMAIL_TO
        msg.attach(MIMEText(alert["message"], "plain"))
        msg.attach(MIMEText(html, "html"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp:
            smtp.ehlo(); smtp.starttls()
            smtp.login(SMTP_USER, SMTP_PASSWORD)
            smtp.sendmail(EMAIL_FROM, EMAIL_TO.split(","), msg.as_string())
        log.info(f"Email enviado: {subject}")
    except Exception as e:
        log.error(f"Error enviando email: {e}")

# ─── Status report (scheduled + manual) ───────────────────────────────────────

MX_TZ = ZoneInfo("America/Mexico_City")
REPORT_TIMES = [(7, 0), (16, 30)]   # 7:00 am y 4:30 pm hora CDMX
_last_report_sent: dict = {}        # { "07:00": "2026-11-10", ... }
_report_lock = threading.Lock()

def generate_status_report() -> dict:
    with _lock:
        gws = [dict(g) for g in state["gateways"]]

    with _sites_lock:
        for g in gws:
            site = gateway_sites.get(g["gateway_id"])
            if site: g["site_name"] = site.get("site_name", "")

    total   = len(gws)
    online  = sum(1 for g in gws if g["state"] == "ONLINE")
    offline = sum(1 for g in gws if g["state"] == "OFFLINE")
    never   = sum(1 for g in gws if g["state"] == "NEVER_SEEN")
    offline_list = [g for g in gws if g["state"] == "OFFLINE"]

    try:
        devices = get_all_devices()
    except Exception as e:
        log.warning(f"Reporte: no se pudieron obtener dispositivos: {e}")
        devices = []

    now = datetime.now(timezone.utc)
    by_project: dict = {}
    for d in devices:
        proj = d.get("application_name") or "Sin proyecto"
        p = by_project.setdefault(proj, {"total": 0, "active_24h": 0})
        p["total"] += 1
        ls = d.get("last_seen_at")
        if ls:
            try:
                if (now - datetime.fromisoformat(ls)).total_seconds() < 86400:
                    p["active_24h"] += 1
            except Exception:
                pass

    return {
        "generated_at": now.isoformat(),
        "gateways": {"total": total, "online": online, "offline": offline,
                     "never_seen": never, "offline_list": offline_list},
        "devices": {"total": len(devices), "by_project": by_project},
    }

def _report_html(report: dict) -> str:
    gw = report["gateways"]; dv = report["devices"]
    now_mx = datetime.now(MX_TZ).strftime("%d/%m/%Y %H:%M")
    offline_rows = "".join(
        f"<tr><td style='padding:5px 8px;color:#f85149'>🔴 {g['name']}</td>"
        f"<td style='padding:5px 8px;color:#8b949e;font-family:monospace;font-size:.85em'>{g['gateway_id']}</td>"
        f"<td style='padding:5px 8px;color:#8b949e'>{g.get('site_name') or '—'}</td></tr>"
        for g in gw["offline_list"]
    ) or "<tr><td style='padding:6px 8px;color:#56d364' colspan='3'>✓ Todos los gateways en línea</td></tr>"

    project_rows = "".join(
        f"<tr><td style='padding:5px 8px'>{proj}</td>"
        f"<td style='padding:5px 8px;text-align:center'>{p['active_24h']}</td>"
        f"<td style='padding:5px 8px;text-align:center;color:#8b949e'>{p['total']}</td></tr>"
        for proj, p in sorted(dv["by_project"].items(), key=lambda x: -x[1]["active_24h"])
    ) or "<tr><td style='padding:6px 8px;color:#8b949e' colspan='3'>Sin dispositivos registrados</td></tr>"

    return f"""<html><body style="font-family:sans-serif;background:#0f1117;color:#e1e4e8;padding:24px">
      <div style="max-width:560px;margin:auto;background:#161b22;border:1px solid #30363d;border-radius:10px;overflow:hidden">
        <div style="background:#0d1f3c;border-bottom:1px solid #1f6feb;padding:16px 24px">
          <h2 style="margin:0;color:#58a6ff">📊 Reporte de Estatus — Gateway Monitor</h2>
          <div style="font-size:.85em;color:#8b949e;margin-top:4px">{now_mx} (hora CDMX)</div>
        </div>
        <div style="padding:22px 24px">
          <div style="display:flex;gap:10px;margin-bottom:18px">
            <div style="flex:1;background:#0d1117;border:1px solid #30363d;border-radius:7px;padding:10px;text-align:center">
              <div style="font-size:1.4em;font-weight:700;color:#58a6ff">{gw['total']}</div><div style="font-size:.75em;color:#8b949e">Gateways</div></div>
            <div style="flex:1;background:#0d1117;border:1px solid #30363d;border-radius:7px;padding:10px;text-align:center">
              <div style="font-size:1.4em;font-weight:700;color:#56d364">{gw['online']}</div><div style="font-size:.75em;color:#8b949e">En línea</div></div>
            <div style="flex:1;background:#0d1117;border:1px solid #30363d;border-radius:7px;padding:10px;text-align:center">
              <div style="font-size:1.4em;font-weight:700;color:#f85149">{gw['offline']}</div><div style="font-size:.75em;color:#8b949e">Offline</div></div>
            <div style="flex:1;background:#0d1117;border:1px solid #30363d;border-radius:7px;padding:10px;text-align:center">
              <div style="font-size:1.4em;font-weight:700;color:#6e7681">{gw['never_seen']}</div><div style="font-size:.75em;color:#8b949e">Sin datos</div></div>
          </div>

          <h3 style="font-size:.95em;color:#8b949e;margin:0 0 8px">Gateways desconectados</h3>
          <table style="width:100%;border-collapse:collapse;margin-bottom:20px;font-size:.9em">{offline_rows}</table>

          <h3 style="font-size:.95em;color:#8b949e;margin:0 0 8px">Dispositivos activos por proyecto (últimas 24h)</h3>
          <table style="width:100%;border-collapse:collapse;font-size:.9em">
            <tr style="border-bottom:1px solid #30363d"><th style="text-align:left;padding:5px 8px;color:#6e7681;font-size:.8em">Proyecto</th>
              <th style="padding:5px 8px;color:#6e7681;font-size:.8em">Activos 24h</th><th style="padding:5px 8px;color:#6e7681;font-size:.8em">Total</th></tr>
            {project_rows}
          </table>
          <div style="margin-top:16px;padding:10px 12px;background:#0d1117;border-radius:6px;font-size:.8em;color:#8b949e">
            Total dispositivos registrados en el tenant: <strong style="color:#e1e4e8">{dv['total']}</strong>
          </div>
        </div>
      </div></body></html>"""

def send_status_report_email():
    if not all([EMAIL_FROM, EMAIL_TO, SMTP_USER, SMTP_PASSWORD]):
        log.warning("Reporte programado: email no configurado, se omite el envío")
        return
    try:
        report = generate_status_report()
        gw = report["gateways"]
        subject = f"📊 Reporte Gateway Monitor — {gw['online']}/{gw['total']} en línea — {datetime.now(MX_TZ).strftime('%H:%M')}"
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = EMAIL_FROM
        msg["To"]   = EMAIL_TO
        plain = (f"Gateways: {gw['online']}/{gw['total']} en línea, {gw['offline']} offline, {gw['never_seen']} sin datos.\n"
                 f"Dispositivos totales: {report['devices']['total']}")
        msg.attach(MIMEText(plain, "plain"))
        msg.attach(MIMEText(_report_html(report), "html"))
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp:
            smtp.ehlo(); smtp.starttls()
            smtp.login(SMTP_USER, SMTP_PASSWORD)
            smtp.sendmail(EMAIL_FROM, EMAIL_TO.split(","), msg.as_string())
        log.info(f"Reporte de estatus enviado: {subject}")
    except Exception as e:
        log.error(f"Error enviando reporte de estatus: {e}")

def report_scheduler():
    while True:
        try:
            now_mx = datetime.now(MX_TZ)
            today = now_mx.strftime("%Y-%m-%d")
            for h, m in REPORT_TIMES:
                key = f"{h:02d}:{m:02d}"
                with _report_lock:
                    already_sent = _last_report_sent.get(key) == today
                if now_mx.hour == h and now_mx.minute == m and not already_sent:
                    with _report_lock:
                        _last_report_sent[key] = today
                    send_status_report_email()
        except Exception as e:
            log.error(f"Report scheduler error: {e}")
        time.sleep(20)

# ─── Polling loop ──────────────────────────────────────────────────────────────

def poll():
    while True:
        try:
            gws = get_gateways()
            with _lock:
                prev = {g["gateway_id"]: g["state"] for g in state["gateways"]}
                state["gateways"] = gws
                state["last_poll"] = datetime.now(timezone.utc).isoformat()
                state["error"] = None
                for gw in gws:
                    gid    = gw["gateway_id"]
                    prev_s = prev.get(gid)
                    curr_s = gw["state"]
                    if prev_s == "ONLINE" and curr_s == "OFFLINE":
                        alert = {"type":"OFFLINE","gateway_id":gid,"name":gw["name"],
                                 "time":datetime.now(timezone.utc).isoformat(),
                                 "message":f"Gateway '{gw['name']}' ({gid}) se DESCONECTÓ"}
                        state["alerts"].insert(0, alert)
                        state["alerts"] = state["alerts"][:100]
                        log.warning(f"🔴 {alert['message']}")
                        threading.Thread(target=send_email_alert, args=(alert,), daemon=True).start()
                    elif prev_s == "OFFLINE" and curr_s == "ONLINE":
                        alert = {"type":"ONLINE","gateway_id":gid,"name":gw["name"],
                                 "time":datetime.now(timezone.utc).isoformat(),
                                 "message":f"Gateway '{gw['name']}' ({gid}) volvió en LÍNEA"}
                        state["alerts"].insert(0, alert)
                        state["alerts"] = state["alerts"][:100]
                        log.info(f"🟢 {alert['message']}")
                        threading.Thread(target=send_email_alert, args=(alert,), daemon=True).start()
        except Exception as e:
            log.error(f"Poll error: {e}")
            with _lock: state["error"] = str(e)
        time.sleep(POLL_INTERVAL)

# ─── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    t = threading.Thread(target=poll, daemon=True)
    t.start()
    log.info("Polling thread started")
    r = threading.Thread(target=report_scheduler, daemon=True)
    r.start()
    log.info("Report scheduler started (07:00 y 16:30 hora CDMX)")
    log.info(f"Admin user: {ADMIN_USER}")
    yield

app = FastAPI(title="Gateway Monitor", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# ─── Auth endpoints ────────────────────────────────────────────────────────────

class LoginBody(BaseModel):
    username: str
    password: str

@app.post("/auth/login")
def api_login(body: LoginBody):
    user = users_db.get(body.username)
    if not user or user["password_hash"] != _hash(body.password):
        raise HTTPException(401, "Usuario o contraseña incorrectos")
    token = create_session(body.username)
    return {"token": token, "role": user["role"], "name": user["name"]}

@app.post("/auth/logout")
def api_logout(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if credentials:
        with _sessions_lock:
            sessions.pop(credentials.credentials, None)
    return {"ok": True}

@app.get("/auth/me")
def api_me(user=Depends(require_auth)):
    return {"username": user["username"], "role": user["role"], "name": user["name"]}

# ─── User management (admin only) ─────────────────────────────────────────────

class UserBody(BaseModel):
    username: str
    password: str
    name: str = ""
    role: str = "viewer"

class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str

@app.get("/admin/users")
def api_list_users(user=Depends(require_admin)):
    return [
        {"username": u, "name": d["name"], "role": d["role"]}
        for u, d in users_db.items()
    ]

@app.post("/admin/users")
def api_create_user(body: UserBody, user=Depends(require_admin)):
    if body.username in users_db:
        raise HTTPException(400, f"El usuario '{body.username}' ya existe")
    if body.role not in ("admin", "viewer"):
        raise HTTPException(400, "Rol inválido. Usa 'admin' o 'viewer'")
    if len(body.password) < 6:
        raise HTTPException(400, "La contraseña debe tener al menos 6 caracteres")
    users_db[body.username] = {
        "password_hash": _hash(body.password),
        "role": body.role,
        "name": body.name or body.username,
    }
    log.info(f"Usuario creado: {body.username} ({body.role}) por {user['username']}")
    return {"ok": True, "message": f"Usuario '{body.username}' creado"}

@app.delete("/admin/users/{username}")
def api_delete_user(username: str, user=Depends(require_admin)):
    if username == ADMIN_USER:
        raise HTTPException(400, "No se puede eliminar el administrador principal")
    if username not in users_db:
        raise HTTPException(404, "Usuario no encontrado")
    users_db.pop(username)
    # invalidate sessions
    with _sessions_lock:
        to_remove = [t for t, s in sessions.items() if s["username"] == username]
        for t in to_remove: del sessions[t]
    return {"ok": True}

@app.put("/admin/users/{username}/password")
def api_reset_password(username: str, body: dict, user=Depends(require_admin)):
    if username not in users_db:
        raise HTTPException(404, "Usuario no encontrado")
    new_pwd = body.get("password", "")
    if len(new_pwd) < 6:
        raise HTTPException(400, "Mínimo 6 caracteres")
    users_db[username]["password_hash"] = _hash(new_pwd)
    return {"ok": True}

# ─── Gateway data (protected) ─────────────────────────────────────────────────

@app.get("/gateways")
def api_gateways(user=Depends(require_auth)):
    with _lock:
        gws = state["gateways"]
    # Merge site overrides (custom lat/lng and metadata)
    with _sites_lock:
        merged = []
        for gw in gws:
            gw = dict(gw)
            site = gateway_sites.get(gw["gateway_id"])
            if site:
                if site.get("lat") is not None: gw["latitude"]  = site["lat"]
                if site.get("lng") is not None: gw["longitude"] = site["lng"]
                gw["site"] = site
            merged.append(gw)
    with _lock:
        return {"gateways": merged, "last_poll": state["last_poll"], "error": state["error"]}

@app.get("/alerts")
def api_alerts(user=Depends(require_auth)):
    with _lock: return {"alerts": state["alerts"]}

@app.delete("/alerts")
def api_clear_alerts(user=Depends(require_admin)):
    with _lock: state["alerts"] = []
    return {"ok": True}

@app.get("/status")
def api_status():
    with _lock:
        total   = len(state["gateways"])
        online  = sum(1 for g in state["gateways"] if g["state"] == "ONLINE")
        offline = sum(1 for g in state["gateways"] if g["state"] == "OFFLINE")
        never   = sum(1 for g in state["gateways"] if g["state"] == "NEVER_SEEN")
        return {"total": total, "online": online, "offline": offline, "never_seen": never,
                "last_poll": state["last_poll"], "error": state["error"]}

# ─── Email config (admin only) ────────────────────────────────────────────────

class EmailConfigBody(BaseModel):
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str
    smtp_password: str
    email_from: str
    email_to: str

@app.post("/email/config")
def api_email_config(body: EmailConfigBody, user=Depends(require_admin)):
    global EMAIL_FROM, EMAIL_TO, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD
    SMTP_HOST = body.smtp_host; SMTP_PORT = body.smtp_port
    SMTP_USER = body.smtp_user; SMTP_PASSWORD = body.smtp_password
    EMAIL_FROM = body.email_from; EMAIL_TO = body.email_to
    return {"ok": True}

@app.get("/email/config")
def api_get_email_config(user=Depends(require_admin)):
    return {"configured": bool(SMTP_USER and SMTP_PASSWORD and EMAIL_TO),
            "smtp_host": SMTP_HOST, "smtp_port": SMTP_PORT,
            "smtp_user": SMTP_USER, "email_from": EMAIL_FROM,
            "email_to": EMAIL_TO, "smtp_password": "***" if SMTP_PASSWORD else ""}

@app.post("/email/test")
def api_test_email(user=Depends(require_admin)):
    if not all([EMAIL_FROM, EMAIL_TO, SMTP_USER, SMTP_PASSWORD]):
        raise HTTPException(400, "Email no configurado")
    test_alert = {"type":"OFFLINE","gateway_id":"test-000","name":"Gateway de Prueba",
                  "time": datetime.now(timezone.utc).isoformat(),
                  "message": "Correo de prueba del Gateway Monitor"}
    try:
        send_email_alert(test_alert)
        return {"ok": True, "message": f"Email enviado a {EMAIL_TO}"}
    except Exception as e:
        raise HTTPException(500, str(e))

# ─── Status reports (scheduled 07:00 / 16:30 CDMX) ────────────────────────────

@app.get("/reports/status")
def api_report_preview(user=Depends(require_auth)):
    return generate_status_report()

@app.post("/reports/test")
def api_report_test(user=Depends(require_admin)):
    if not all([EMAIL_FROM, EMAIL_TO, SMTP_USER, SMTP_PASSWORD]):
        raise HTTPException(400, "Email no configurado")
    try:
        send_status_report_email()
        return {"ok": True, "message": f"Reporte enviado a {EMAIL_TO}"}
    except Exception as e:
        raise HTTPException(500, str(e))

@app.get("/reports/schedule")
def api_report_schedule(user=Depends(require_auth)):
    with _report_lock:
        sent = dict(_last_report_sent)
    return {"times": [f"{h:02d}:{m:02d}" for h, m in REPORT_TIMES],
            "timezone": "America/Mexico_City", "last_sent": sent}

# ─── Stats endpoints ─────────────────────────────────────────────────────────

@app.get("/gateways/{gateway_id}/metrics")
def api_gateway_metrics(gateway_id: str, days: int = 7, user=Depends(require_auth)):
    return get_gateway_metrics(gateway_id, days)

@app.get("/devices/all")
def api_all_devices(user=Depends(require_auth)):
    try:
        devices = get_all_devices()
        now = datetime.now(timezone.utc)
        # Mark active (seen in last 24h)
        for d in devices:
            ls = d.get("last_seen_at")
            if ls:
                try:
                    last = datetime.fromisoformat(ls)
                    diff = (now - last).total_seconds()
                    d["active_24h"] = diff < 86400
                    d["active_7d"]  = diff < 7 * 86400
                except Exception:
                    d["active_24h"] = False
                    d["active_7d"]  = False
            else:
                d["active_24h"] = False
                d["active_7d"]  = False
        total    = len(devices)
        active24 = sum(1 for d in devices if d["active_24h"])
        active7d = sum(1 for d in devices if d["active_7d"])
        return {"total": total, "active_24h": active24, "active_7d": active7d, "devices": devices}
    except Exception as e:
        raise HTTPException(500, str(e))

class DeviceChannelsBody(BaseModel):
    dev_euis: list[str] = []
    days: int = 7

@app.post("/devices/channels")
def api_device_channels(body: DeviceChannelsBody, user=Depends(require_auth)):
    """Canales en los que se recibieron los dispositivos indicados (hasta 60 por llamada)."""
    euis = []
    for e in body.dev_euis[:60]:
        e = (e or "").strip()
        if re.fullmatch(r"[0-9a-fA-F]{16}", e) and e not in euis:
            euis.append(e)
    days = min(max(int(body.days or 7), 1), 30)
    out = {}
    if euis:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for eui, fut in [(e, ex.submit(get_device_channels, e, days)) for e in euis]:
                try:
                    out[eui] = fut.result()
                except Exception as err:
                    out[eui] = {"error": str(err)}
    return {"days": days, "devices": out}

# ─── Gateway sites ────────────────────────────────────────────────────────────

class SiteBody(BaseModel):
    site_name:    str = ""
    address:      str = ""
    description:  str = ""
    notes:        str = ""
    contact:      str = ""
    install_date: str = ""
    lat:          float | None = None
    lng:          float | None = None

@app.get("/gateways/{gateway_id}/site")
def api_get_site(gateway_id: str, user=Depends(require_auth)):
    with _sites_lock:
        return gateway_sites.get(gateway_id, {})

@app.post("/gateways/{gateway_id}/site")
def api_save_site(gateway_id: str, body: SiteBody, user=Depends(require_admin)):
    data = body.model_dump(exclude_none=True)
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    data["updated_by"] = user["username"]
    with _sites_lock:
        gateway_sites[gateway_id] = data
        _save_sites(gateway_sites)
    log.info(f"Site saved for {gateway_id} by {user['username']}")
    return {"ok": True, "site": data}

@app.delete("/gateways/{gateway_id}/site")
def api_delete_site(gateway_id: str, user=Depends(require_admin)):
    with _sites_lock:
        gateway_sites.pop(gateway_id, None)
        _save_sites(gateway_sites)
    return {"ok": True}

# ─── Cobertura LoRa con terreno ───────────────────────────────────────────────

class CoverageBody(BaseModel):
    lat: float
    lon: float
    params: dict = {}

class LinkBody(BaseModel):
    gw_lat:  float
    gw_lon:  float
    dev_lat: float
    dev_lon: float
    params:  dict = {}

def _coverage_module():
    if lora_coverage is None:
        raise HTTPException(503, f"El módulo de cobertura no está disponible en el servidor: {COVERAGE_IMPORT_ERROR}")
    return lora_coverage

def _coverage_call(what: str, fn, *args):
    lc = _coverage_module()
    try:
        return fn(*args)
    except lc.CoverageError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception(f"Falló el cálculo de {what}")
        raise HTTPException(502, f"No se pudo calcular {what}: {e}")

@app.get("/coverage/options")
def api_coverage_options(user=Depends(require_auth)):
    return _coverage_module().options()

@app.post("/coverage/calc")
def api_coverage_calc(body: CoverageBody, user=Depends(require_auth)):
    lc = _coverage_module()
    res = _coverage_call("la cobertura", lc.compute_coverage, body.lat, body.lon, body.params)
    log.info(f"Cobertura LoRa calculada por {user['username']}: {res.get('segundos')} s, caché={res.get('cache')}")
    return res

@app.post("/coverage/link")
def api_coverage_link(body: LinkBody, user=Depends(require_auth)):
    lc = _coverage_module()
    return _coverage_call("el enlace", lc.analyze_link, body.gw_lat, body.gw_lon, body.dev_lat, body.dev_lon, body.params)

# Orografía: perfiles de terreno y línea de vista desde el sitio hacia los puntos dados (sitios propuestos, punto
# fuera de cobertura…); sin puntos, hacia N, E, S y O a dist_km (vacío = radio de planeación del entorno)
class OrographyBody(BaseModel):
    lat: float
    lon: float
    params: dict = {}
    dist_km: Optional[float] = None
    targets: Optional[list] = None

@app.post("/coverage/orography")
def api_coverage_orography(body: OrographyBody, user=Depends(require_auth)):
    lc = _coverage_module()
    return _coverage_call("los perfiles del terreno", lc.orography, body.lat, body.lon, body.params, body.dist_km,
                          body.targets)

# Relieve para la vista 3D: cotas del mismo modelo de elevación del cálculo en una malla sobre la caja pedida
class TerrainBody(BaseModel):
    south: float
    west: float
    north: float
    east: float
    n: int = 320

@app.post("/coverage/terrain")
def api_coverage_terrain(body: TerrainBody, user=Depends(require_auth)):
    lc = _coverage_module()
    return _coverage_call("el relieve", lc.terrain_grid, body.south, body.west, body.north, body.east, body.n)

# Búsqueda del mejor sitio: tarea en segundo plano (en el plan gratis de Render puede tardar más de un minuto)
class SearchBody(BaseModel):
    lat: float
    lon: float
    params: dict = {}
    search_km: float = 2.0
    must_cover: bool = False

_search_jobs: dict = {}
_search_jobs_lock = threading.Lock()

def _launch_search(user, what: str, fn) -> dict:
    """Corre fn(progress) en segundo plano; el navegador consulta el avance con el id de la tarea."""
    job = {"id": secrets.token_urlsafe(9), "state": "running", "stage": "En cola…", "progress": 0.0,
           "result": None, "error": None, "t0": time.time()}
    with _search_jobs_lock:
        for k in [k for k, j in _search_jobs.items() if time.time() - j["t0"] > 1800]:
            _search_jobs.pop(k, None)
        _search_jobs[job["id"]] = job

    def progress(stage, frac):
        job["stage"], job["progress"] = stage, round(float(frac), 2)

    def run():
        try:
            job["result"] = fn(progress)
            job["state"] = "done"
            log.info(f"{what} por {user['username']}: {job['result'].get('segundos')} s, "
                     f"caché={job['result'].get('cache')}")
        except getattr(lora_coverage, "CoverageError", ValueError) as e:
            job["error"], job["state"] = str(e), "error"
        except Exception as e:
            log.exception(f"Falló: {what}")
            job["error"], job["state"] = f"No se pudo completar la búsqueda: {e}", "error"

    threading.Thread(target=run, daemon=True, name="coverage-search").start()
    return {"job": job["id"]}

@app.post("/coverage/search")
def api_coverage_search(body: SearchBody, user=Depends(require_auth)):
    lc = _coverage_module()
    _coverage_call("la búsqueda", lc.validate_search, body.lat, body.lon, body.params, body.search_km)
    return _launch_search(user, "Búsqueda de sitio", lambda progress: lc.search_sites(
        body.lat, body.lon, body.params, body.search_km, body.must_cover, progress))

@app.get("/coverage/search/{job_id}")
def api_coverage_search_status(job_id: str, user=Depends(require_auth)):
    job = _search_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "La búsqueda ya no existe (el servidor se reinició o expiró); vuelve a lanzarla")
    out = {k: job[k] for k in ("state", "stage", "progress", "error")}
    out["segundos"] = round(time.time() - job["t0"], 1)
    if job["state"] == "done":
        out["result"] = job["result"]
    return out

# Reporte ejecutivo (Word / PDF) con lo que el navegador ya tiene calculado más la imagen del mapa
class ReportBody(BaseModel):
    format: str = "pdf"
    result: dict
    links: list = []
    search: Optional[dict] = None
    gateway: Optional[dict] = None
    map_jpeg: Optional[str] = None
    basemap: bool = True
    map_recorte: bool = False
    profiles: list = []
    orography: Optional[dict] = None
    orography_profiles: list = []
    search_map_jpeg: Optional[str] = None
    tech: str = "lora"
    caso: Optional[str] = None   # nombre del caso para las fichas del radio planning de Sigfox
    view3d: Optional[dict] = None   # vista 3D: {overview, profiles: [...], imagen, exag} (JPEG en base64)

@app.post("/coverage/report")
def api_coverage_report(body: ReportBody, user=Depends(require_auth)):
    if coverage_report is None:
        raise HTTPException(503, f"El generador de reportes no está disponible en el servidor: {REPORT_IMPORT_ERROR}")
    fmt = (body.format or "").lower()
    if fmt not in coverage_report.FORMATS:
        raise HTTPException(400, "Formato de reporte inválido (docx o pdf)")
    payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    labels = lora_coverage.options() if lora_coverage else {}
    try:
        data, filename = coverage_report.build(payload, fmt, labels)
    except coverage_report.ReportError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("Falló el reporte de cobertura")
        raise HTTPException(500, f"No se pudo generar el reporte: {e}")
    log.info(f"Reporte de cobertura {fmt} generado por {user['username']}: {len(data) // 1024} KB")
    return Response(content=data, media_type=coverage_report.FORMATS[fmt], headers={
        "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store"})

# ─── Cobertura Sigfox (método del skill radio-planning) ───────────────────────
# Mismo terreno y mismas rutas que la de LoRa: cobertura, enlace, perfiles, búsqueda de sitios con casas y reporte.

def _sigfox_module():
    if sigfox_coverage is None:
        raise HTTPException(503, f"El módulo Sigfox no está disponible en el servidor: {SIGFOX_IMPORT_ERROR}")
    return sigfox_coverage

@app.get("/sigfox/options")
def api_sigfox_options(user=Depends(require_auth)):
    return _sigfox_module().options()

@app.post("/sigfox/calc")
def api_sigfox_calc(body: CoverageBody, user=Depends(require_auth)):
    sc = _sigfox_module()
    res = _coverage_call("la cobertura Sigfox", sc.compute_coverage, body.lat, body.lon, body.params)
    log.info(f"Cobertura Sigfox calculada por {user['username']}: {res.get('segundos')} s, caché={res.get('cache')}")
    return res

@app.post("/sigfox/link")
def api_sigfox_link(body: LinkBody, user=Depends(require_auth)):
    sc = _sigfox_module()
    return _coverage_call("el enlace", sc.analyze_link, body.gw_lat, body.gw_lon, body.dev_lat, body.dev_lon,
                          body.params)

@app.post("/sigfox/orography")
def api_sigfox_orography(body: OrographyBody, user=Depends(require_auth)):
    sc = _sigfox_module()
    return _coverage_call("los perfiles del terreno", sc.orography, body.lat, body.lon, body.params, body.dist_km,
                          body.targets)

class SigfoxSearchBody(BaseModel):
    lat: float
    lon: float
    params: dict = {}
    search_km: float = 8.0
    modo: str = "cobertura"   # cobertura | objetivos | zona (como el skill)

@app.post("/sigfox/search")
def api_sigfox_search(body: SigfoxSearchBody, user=Depends(require_auth)):
    sc = _sigfox_module()
    _coverage_call("la búsqueda", sc.validate_search, body.lat, body.lon, body.params, body.search_km, body.modo)
    return _launch_search(user, "Búsqueda de sitio Sigfox", lambda progress: sc.search_sites(
        body.lat, body.lon, body.params, body.search_km, body.modo, progress))

@app.get("/sigfox/search/{job_id}")
def api_sigfox_search_status(job_id: str, user=Depends(require_auth)):
    return api_coverage_search_status(job_id, user)

@app.post("/sigfox/report")
def api_sigfox_report(body: ReportBody, user=Depends(require_auth)):
    if sigfox_report is None:
        raise HTTPException(503, f"El reporte Sigfox no está disponible en el servidor: {SIGFOX_REPORT_ERROR}")
    fmt = (body.format or "").lower()
    if fmt not in sigfox_report.FORMATS:
        raise HTTPException(400, "Formato de reporte inválido (docx o pdf)")
    payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    labels = sigfox_coverage.options() if sigfox_coverage else {}
    try:
        data, filename = sigfox_report.build(payload, fmt, labels)
    except sigfox_report.ReportError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.exception("Falló el reporte Sigfox")
        raise HTTPException(500, f"No se pudo generar el reporte: {e}")
    log.info(f"Reporte Sigfox {fmt} generado por {user['username']}: {len(data) // 1024} KB")
    return Response(content=data, media_type=sigfox_report.FORMATS[fmt], headers={
        "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store"})

# ─── Static ────────────────────────────────────────────────────────────────────

@app.get("/")
def root():
    return FileResponse(os.path.join(BASE_DIR, "index.html"))

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 7070))
    uvicorn.run(app, host="0.0.0.0", port=port, reload=False)
