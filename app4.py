# app.py
# 🚁 Helicopter Flyability Planner — full app with time-valid G-AIRMET + Shapely PIP
# Requirements:
#   pip install streamlit requests pandas numpy pytz pydeck reportlab altair shapely

import os
import io
import gzip
import json
import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytz
import requests
import streamlit as st
import pydeck as pdk
import altair as alt
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas

# Try Shapely (recommended); fall back gracefully if missing
try:
    from shapely.geometry import shape, Point
    from shapely.prepared import prep
    _SHAPELY = True
except Exception:
    _SHAPELY = False

# ----------------------------
# Constants (Open-Meteo + AWC + AVWX)
# ----------------------------
OPENMETEO_GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
OPENMETEO_FORECAST = "https://api.open-meteo.com/v1/forecast"

AWC_DATA_BASE = "https://aviationweather.gov/api/data"
AWC_STATION_CACHE = "https://aviationweather.gov/data/cache/stations.cache.json.gz"
AWC_AIRSIGMET_GEOJSON = f"{AWC_DATA_BASE}/airsigmet?format=geojson"
AWC_PIREP_GEOJSON = f"{AWC_DATA_BASE}/pirep?format=geojson"

AVWX_BASE = "https://avwx.rest/api"  # optional for NOTAMs

PROFILE_FILE = "profiles.json"

# ----------------------------
# Vectorized math helpers
# ----------------------------
def hpa_to_inhg(hpa): return hpa * 0.0295299830714
def pressure_altitude_ft(elev_ft, qnh_inhg): return elev_ft + (29.92 - qnh_inhg) * 1000.0

def density_altitude_ft(elev_m, temp_c, slp_hpa):
    elev_ft = elev_m * 3.28084
    qnh_in = hpa_to_inhg(slp_hpa) if pd.notna(slp_hpa) else 29.92
    p_alt = pressure_altitude_ft(elev_ft, qnh_in)
    isa_temp_c = 15.0 - 2.0 * (p_alt / 1000.0)
    return p_alt + 120.0 * (temp_c - isa_temp_c)

def crosswind_components(wind_dir_deg, wind_kn, runway_heading_deg):
    if pd.isna(wind_dir_deg) or pd.isna(wind_kn): return np.nan, np.nan
    ang = math.radians((wind_dir_deg - runway_heading_deg) % 360)
    return wind_kn * math.cos(ang), abs(wind_kn * math.sin(ang))

def classify_score(s):
    if s >= 80: return "Good"
    if s >= 60: return "Marginal"
    return "Poor"

def haversine_km(lat1, lon1, lat2, lon2):
    """Vectorized haversine: works with scalars or arrays/Series."""
    R = 6371.0
    lat1 = np.radians(lat1); lat2 = np.radians(lat2)
    dlat = np.radians(lat2 - lat1)
    dlon = np.radians(lon2 - lon1)
    a = np.sin(dlat/2.0)**2 + np.cos(lat1) * np.cos(lat2) * np.sin(dlon/2.0)**2
    return 2 * R * np.arcsin(np.sqrt(a))

# ----------------------------
# PDF helper (uses session payload)
# ----------------------------
def build_pdf(payload: dict) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=LETTER)
    w, h = LETTER

    def line(y, txt, bold=False):
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10)
        c.drawString(40, y, txt)
        return y - 14

    geo = payload["geo"]
    elev_m = payload["elev_m"]
    user_tz = payload["user_tz"]
    nearest = payload["nearest"]
    best = payload["best_rows"]
    day_rows = payload["day_rows"]

    y = h - 40
    y = line(y, "Helicopter Flyability Briefing", bold=True)
    y = line(y, f"Location: {geo['name']}, {geo['country']}  ({geo['lat']:.4f}, {geo['lon']:.4f})")
    y = line(y, f"Elevation: {elev_m:.0f} m   Display TZ: {user_tz}")
    if nearest["icao"]:
        y = line(y, f"Nearest station: {nearest['icao']} ({nearest['dist_km']:.1f} km)")
    y = line(y, " ")

    c.setFont("Helvetica-Bold", 10); c.drawString(40, y, "Best windows (local)"); y -= 16
    c.setFont("Helvetica", 9)
    if isinstance(best, pd.DataFrame):
        for _, r in best.head(12).iterrows():
            row = f"{r['time_local'].strftime('%a %b %d %H:%M')}  —  Score {int(r['score'])} | Wind {r['wind_kn']}kt (G{r['gust_kn'] or '-'}) | Vis {r['visibility_sm'] or '-'}SM | Ceil {int(r['ceiling_ft']) if pd.notna(r['ceiling_ft']) else '-'} ft"
            c.drawString(40, y, row); y -= 12
            if y < 80: c.showPage(); y = h - 40

    if y < 120: c.showPage(); y = h - 40
    c.setFont("Helvetica-Bold", 10); c.drawString(40, y, "Day-by-day"); y -= 16
    c.setFont("Helvetica", 9)
    for row in day_rows:
        c.drawString(40, y, f"{row['Date']}: Good {row['Good']}, Marg {row['Marginal']}, Poor {row['Poor']} — Best {row['Best (local)']} (Score {row['Score']})")
        y -= 12
        if y < 80: c.showPage(); y = h - 40

    c.showPage(); c.save()
    buf.seek(0)
    return buf.getvalue()

# ----------------------------
# Geocoding & forecast
# ----------------------------
def geocode_place(place: str):
    """Geocode free-text OR 4-letter ICAO via AWC stations cache."""
    place = (place or "").strip()
    if not place:
        return None

    # ICAO fast path
    if len(place) == 4 and place.isalpha():
        try:
            stations = load_station_cache()
            hit = stations[stations["icao"].str.upper() == place.upper()]
            if not hit.empty:
                r = hit.iloc[0]
                return {
                    "name": r["icao"],
                    "country": r.get("country") or "",
                    "lat": float(r["lat"]),
                    "lon": float(r["lon"]),
                    "elevation": float((r.get("elev_ft") or 0) / 3.28084),
                    "timezone": "UTC",
                }
        except Exception:
            pass

    # Open-Meteo geocoding fallback
    try:
        params = {"name": place, "count": 1}
        r = requests.get(OPENMETEO_GEOCODE, params=params, timeout=30)
        try:
            js = r.json()
        except Exception:
            return None
        results = js.get("results") or []
        if not results:
            return None
        hit = results[0]
        return {
            "name": hit.get("name") or place,
            "country": hit.get("country") or "",
            "lat": float(hit["latitude"]),
            "lon": float(hit["longitude"]),
            "elevation": float(hit.get("elevation") or 0.0),
            "timezone": hit.get("timezone") or "UTC",
        }
    except Exception:
        return None

def fetch_forecast(lat, lon, tz, days=7):
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": ",".join([
            "temperature_2m", "wind_speed_10m", "wind_gusts_10m", "wind_direction_10m",
            "precipitation", "precipitation_probability", "cloud_cover", "surface_pressure",
        ]),
        "timezone": tz,
        "forecast_days": days,
        "windspeed_unit": "kn",
        "precipitation_unit": "mm",
    }
    r = requests.get(OPENMETEO_FORECAST, params=params, timeout=30)
    r.raise_for_status()
    h = r.json()["hourly"]
    return pd.DataFrame({
        "time": pd.to_datetime(h["time"]),
        "temp_c": h["temperature_2m"],
        "wind_kn": h["wind_speed_10m"],
        "gust_kn": h["wind_gusts_10m"],
        "wind_dir_deg": h["wind_direction_10m"],
        "precip_mm": h["precipitation"],
        "precip_prob": h["precipitation_probability"],
        "cloud_pct": h["cloud_cover"],
        "slp_hpa": h["surface_pressure"],
    })

# ----------------------------
# Stations + METAR/TAF (AWC)
# ----------------------------
def load_station_cache():
    r = requests.get(AWC_STATION_CACHE, timeout=30); r.raise_for_status()
    buf = gzip.decompress(r.content)
    stations = json.loads(buf.decode("utf-8"))
    rows = []
    for s in stations:
        icao = s.get("icaoId") or s.get("icao")
        lat = s.get("latitude") or s.get("lat")
        lon = s.get("longitude") or s.get("lon")
        if not icao or lat is None or lon is None: continue
        rows.append({
            "icao": icao,
            "name": s.get("site"),
            "lat": float(lat),
            "lon": float(lon),
            "country": s.get("country"),
            "elev_ft": float(s.get("elevation", 0) or 0) * 3.28084 if s.get("elevation") else np.nan,
        })
    return pd.DataFrame(rows)

def nearest_stations(lat, lon, n=10):
    df = load_station_cache()
    if df.empty: return df
    df["dist_km"] = haversine_km(lat, lon, df["lat"], df["lon"])
    return df.sort_values("dist_km").head(n).reset_index(drop=True)

def awc_fetch_raw(endpoint: str, ids: list[str]) -> dict[str, str]:
    if not ids: return {}
    url = f"{AWC_DATA_BASE}/{endpoint}"
    params = {"ids": ",".join(ids), "format": "raw"}
    r = requests.get(url, params=params, timeout=30); r.raise_for_status()
    lines = [ln.strip() for ln in r.text.strip().splitlines() if ln.strip()]
    out = {}
    for ln in lines:
        icao = None
        for t in ln.split()[:6]:
            if len(t) == 4 and t.isalpha():
                icao = t.upper(); break
        if icao: out[icao] = ln
    return out

def _parse_fraction_sm(tok: str) -> float | None:
    t = tok.upper()
    if "SM" not in t: return None
    v = t.replace("SM", "")
    if v.startswith("P"):
        try: return float(v[1:])
        except: return 10.0
    if v.startswith("M"): v = v[1:]
    v = v.strip()
    if " " in v:
        a, b = v.split(" ", 1)
        try: whole = float(a); num, den = b.split("/"); return whole + float(num)/float(den)
        except: pass
    if "/" in v:
        try: num, den = v.split("/"); return float(num)/float(den)
        except: return None
    try: return float(v)
    except: return None

def parse_metar_raw(raw: str) -> dict:
    res = {"obs_time": None,"visibility_sm": None,"ceiling_ft": None,"wind_dir": None,"wind_kt": None,"gust_kt": None,"phenomena": []}
    toks = raw.split()
    for t in toks:
        if t.endswith("Z") and len(t) in (7,8) and t[:-1].isdigit():
            now = datetime.now(timezone.utc)
            res["obs_time"] = datetime(now.year, now.month, int(t[:2]), int(t[2:4]), int(t[4:6]), tzinfo=timezone.utc); break
    for t in toks:
        if t.endswith("KT") and (len(t) >= 7) and (t[:3].isdigit() or t.startswith("VRB")):
            try:
                dd = t[:3]; sp = None; gu = None
                if "G" in t:
                    left, right = t.split("G", 1)
                    sp = int(left[3:5] if left[3:5].isdigit() else left[3:6]); gu = int(right[:2] if right[:2].isdigit() else right[:3])
                else:
                    sp = int(t[3:5] if t[3:5].isdigit() else t[3:6])
                res["wind_dir"] = None if dd == "VRB" else int(dd); res["wind_kt"] = sp; res["gust_kt"] = gu; break
            except: pass
    vis = None
    for i, t in enumerate(toks):
        if t.upper().endswith("SM"):
            vis = _parse_fraction_sm(t)
            if vis is None and i+1 < len(toks) and toks[i+1].upper().endswith("SM"):
                vis = _parse_fraction_sm(t + " " + toks[i+1])
            if vis is not None: res["visibility_sm"] = float(vis); break
    if res["visibility_sm"] is None and "CAVOK" in raw: res["visibility_sm"] = 10.0
    ceil = None
    for t in toks:
        up = t.upper()
        if up.startswith(("OVC","BKN","VV")) and len(up) >= 5 and up[3:6].isdigit():
            base = int(up[3:6]) * 100
            ceil = base if ceil is None else min(ceil, base)
    res["ceiling_ft"] = ceil
    for code in ("TS","RA","SN","BR","FG","DZ","SG","PL","GR","GS"):
        if code in raw: res["phenomena"].append(code)
    return res

def parse_taf_segments(raw: str) -> list[dict]:
    """
    Returns segments with fields:
      type ('FM'|'TEMPO'|'PROB30'|'PROB40'), start (UTC), end (UTC), vis_sm, ceiling_ft, text
    """
    now = datetime.now(timezone.utc)
    toks = raw.replace("=", " ").split()
    issue_dt = None
    for t in toks:
        if t.endswith("Z") and len(t) in (7, 8) and t[:-1].isdigit():
            issue_dt = datetime(now.year, now.month, int(t[:2]), int(t[2:4]), int(t[4:6]), tzinfo=timezone.utc)
            break
    if issue_dt is None: issue_dt = now

    def parse_period(token):
        if "/" not in token: return None, None
        a, b = token.split("/", 1)
        def _mk(s):
            d = int(s[:2]); hh = int(s[2:4]); mm = int(s[4:6]) if len(s) >= 6 else 0
            dt = datetime(issue_dt.year, issue_dt.month, d, hh, mm, tzinfo=timezone.utc)
            if dt < issue_dt - timedelta(days=5): dt += timedelta(days=30)
            return dt
        try: return _mk(a), _mk(b)
        except: return None, None

    text = raw.replace("=", " ")
    segs = []
    parts = text.split(" FM")
    base_segments = []
    if len(parts) > 1:
        for chunk in parts[1:]:
            hhmm = chunk[:4]
            if not hhmm.isdigit(): continue
            hh, mm = int(hhmm[:2]), int(hhmm[2:])
            start = datetime(issue_dt.year, issue_dt.month, issue_dt.day, hh, mm, tzinfo=timezone.utc)
            if start < issue_dt - timedelta(hours=6): start += timedelta(days=1)
            base_segments.append({"type":"FM","start":start,"raw":chunk})
        base_segments.sort(key=lambda x: x["start"])
        for i in range(len(base_segments)-1): base_segments[i]["end"] = base_segments[i+1]["start"]
        if base_segments: base_segments[-1]["end"] = base_segments[-1]["start"] + timedelta(hours=30)

    tokens = text.split()
    for i, tok in enumerate(tokens):
        up = tok.upper()
        if up == "TEMPO" and i+1 < len(tokens):
            s, e = parse_period(tokens[i+1])
            if s and e: segs.append({"type":"TEMPO","start":s,"end":e,"raw":" ".join(tokens[i+2:i+14])})
        if up in ("PROB30","PROB40") and i+1 < len(tokens):
            s, e = parse_period(tokens[i+1])
            if s and e: segs.append({"type":up,"start":s,"end":e,"raw":" ".join(tokens[i+2:i+14])})

    segs.extend(base_segments)

    for seg in segs:
        chunk = seg.get("raw","")
        vis = None
        for t in chunk.split():
            T = t.upper()
            if T.endswith("SM"):
                v = _parse_fraction_sm(T)
                if v is not None: vis = v
        seg["vis_sm"] = vis
        ceil = None
        for t in chunk.split():
            T = t.upper()
            if T.startswith(("OVC","BKN","VV")) and len(T) >= 5 and T[3:6].isdigit():
                base = int(T[3:6]) * 100
                ceil = base if ceil is None else min(ceil, base)
        seg["ceiling_ft"] = ceil
        seg["text"] = chunk.strip()
    segs.sort(key=lambda x: x["start"])
    return segs

def apply_metar_taf_overrides(fore_df, tz, metar_info, taf_segs):
    df = fore_df.copy()
    # Ensure we have UTC timestamps for later time-valid overlays
    df["time_utc"] = df["time"].dt.tz_localize(tz).dt.tz_convert("UTC")
    df["visibility_sm"] = np.nan
    df["ceiling_ft"] = np.nan
    df["taf_flag_TS"] = False
    df["taf_flag_RA"] = False
    df["taf_flag_IFR"] = False
    df["taf_temporal"] = ""

    for seg in taf_segs:
        mask = (df["time_utc"] >= seg["start"]) & (df["time_utc"] < seg["end"])
        if seg.get("vis_sm") is not None: df.loc[mask, "visibility_sm"] = float(seg["vis_sm"])
        if seg.get("ceiling_ft") is not None: df.loc[mask, "ceiling_ft"] = float(seg["ceiling_ft"])
        label = seg["type"]
        df.loc[mask, "taf_temporal"] = np.where(df.loc[mask, "taf_temporal"] == "", label, df.loc[mask, "taf_temporal"] + f"+{label}")
        txt = (seg.get("text","") or "").upper()
        if "TS" in txt: df.loc[mask, "taf_flag_TS"] = True
        if "RA" in txt: df.loc[mask, "taf_flag_RA"] = True
        if (seg.get("vis_sm") is not None and seg["vis_sm"] < 3.0) or (seg.get("ceiling_ft") is not None and seg["ceiling_ft"] < 1000):
            df.loc[mask, "taf_flag_IFR"] = True

    if metar_info and metar_info.get("obs_time"):
        t0 = metar_info["obs_time"]
        hstart = t0.replace(minute=0, second=0, microsecond=0)
        mask = (df["time_utc"] >= hstart) & (df["time_utc"] < hstart + timedelta(hours=1))
        if metar_info.get("visibility_sm") is not None: df.loc[mask, "visibility_sm"] = float(metar_info["visibility_sm"])
        if metar_info.get("ceiling_ft") is not None: df.loc[mask, "ceiling_ft"] = float(metar_info["ceiling_ft"])
    return df

# ----------------------------
# G-AIRMET & PIREPs
# ----------------------------
def fetch_gairmet_geojson(hazards=("IFR","ICE","TURB","MT_OBSC")):
    out = {}
    for hz in hazards:
        try:
            gj = requests.get(AWC_AIRSIGMET_GEOJSON, params={"hazard": hz.lower()}, timeout=30).json()
            out[hz] = gj
        except Exception:
            out[hz] = None
    return out

def fetch_pireps_geojson(lat, lon, radius_km=300):
    dlat = radius_km / 111.0
    dlon = radius_km / (111.0 * max(0.3, math.cos(math.radians(lat))))
    bbox = f"{lon-dlon},{lat-dlat},{lon+dlon},{lat+dlat}"
    try:
        return requests.get(AWC_PIREP_GEOJSON, params={"bbox": bbox}, timeout=30).json()
    except Exception:
        return None

# ---------- Time-valid + Shapely point-in-polygon ----------
def _parse_iso_utc(val: str):
    if not val: return None
    try:
        ts = pd.to_datetime(val, utc=True, errors="coerce")
        return None if pd.isna(ts) else ts.to_pydatetime()
    except Exception:
        return None

def _extract_valid_window(props: dict):
    # Common keys seen in AWC feeds
    start = _parse_iso_utc(props.get("validTimeFrom") or props.get("from") or props.get("startTime") or props.get("valid_from") or props.get("begin") or props.get("issueTime"))
    end   = _parse_iso_utc(props.get("validTimeTo")   or props.get("to")   or props.get("endTime")   or props.get("valid_to")   or props.get("end")   or props.get("expireTime"))
    if (start and end): return start, end
    # Sometimes provided as a single string "start to end"
    val = props.get("validTime") or props.get("valid_time")
    if isinstance(val, str):
        for sep in [" to ", " - ", "/"]:
            if sep in val:
                a, b = val.split(sep, 1)
                s, e = _parse_iso_utc(a.strip()), _parse_iso_utc(b.strip())
                if s and e: return s, e
    return None, None

def build_gairmet_index(gj_map: dict):
    """
    Convert G-AIRMET GeoJSON into an index:
      { 'IFR': [ {'geom': shapely, 'prep': prepared, 'start': dt, 'end': dt}, ...], ... }
    If Shapely is missing, returns empty dict to signal fallback.
    """
    if not _SHAPELY:
        return {}
    out = {}
    for hz, gj in gj_map.items():
        feats = []
        if not gj or not gj.get("features"): 
            out[hz] = feats
            continue
        for f in gj["features"]:
            try:
                geom = f.get("geometry")
                if not geom: continue
                gobj = shape(geom)
                if not gobj.is_valid:
                    gobj = gobj.buffer(0)  # fix simple self-intersections
                props = f.get("properties", {})
                start, end = _extract_valid_window(props)
                if not (start and end): 
                    continue
                feats.append({"geom": gobj, "prep": prep(gobj), "start": start, "end": end})
            except Exception:
                continue
        out[hz] = feats
    return out

def gairmet_time_spatial_flags(df_with_utc: pd.DataFrame, features_by_hz: dict, lat: float, lon: float):
    """
    For each hour, set flags when (time within feature window) AND (point inside polygon).
    Falls back to conservative radius if Shapely isn't available.
    """
    flags = pd.DataFrame(index=df_with_utc.index)
    # Ensure UTC column exists
    if "time_utc" not in df_with_utc.columns:
        raise RuntimeError("DataFrame missing 'time_utc' column required for time-valid overlays.")

    if _SHAPELY and features_by_hz:
        pt = Point(lon, lat)
        for hz in ("IFR","ICE","TURB"):
            col = f"gairmet_{hz}"
            arr = np.zeros(len(df_with_utc), dtype=bool)
            feats = features_by_hz.get(hz, [])
            if feats:
                for feat in feats:
                    # quick spatial test
                    try:
                        inside = feat["prep"].contains(pt)
                    except Exception:
                        inside = feat["geom"].contains(pt)
                    if not inside:
                        continue
                    # apply only during validity window
                    mask_time = (df_with_utc["time_utc"] >= feat["start"]) & (df_with_utc["time_utc"] < feat["end"])
                    if mask_time.any():
                        arr |= mask_time.values
            flags[col] = arr
    else:
        # Fallback: conservative vertex-radius check (no time filtering)
        st.warning("Shapely not available — using conservative radius-based G-AIRMET flags without time filtering. Install shapely>=2 for precise penalties.")
        gj_map = fetch_gairmet_geojson(("IFR","ICE","TURB","MT_OBSC"))
        for hz in ("IFR","ICE","TURB"):
            col = f"gairmet_{hz}"
            flags[col] = False
            gj = gj_map.get(hz)
            if not gj or not gj.get("features"): continue
            for f in gj["features"]:
                if point_near_polygon_vertices(lat, lon, f, radius_km=150.0):
                    flags[col] = True

    return flags

# Conservative fallback proximity (used only if Shapely missing)
def point_near_polygon_vertices(lat, lon, feature, radius_km=150.0):
    try:
        geom = feature.get("geometry", {})
        coords = geom.get("coordinates", [])
        if geom.get("type") == "Polygon" and coords:
            for ring in coords:
                for lon2, lat2 in ring:
                    if haversine_km(lat, lon, float(lat2), float(lon2)) <= radius_km:
                        return True
        elif geom.get("type") == "MultiPolygon":
            for poly in coords:
                for ring in poly:
                    for lon2, lat2 in ring:
                        if haversine_km(lat, lon, float(lat2), float(lon2)) <= radius_km:
                            return True
    except Exception:
        return False
    return False

# ----------------------------
# AVWX NOTAMs (optional)
# ----------------------------
def avwx_notams(icao: str, token: str, max_items=20):
    if not token or not icao: return []
    url = f"{AVWX_BASE}/notam/{icao}"
    r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code != 200: return []
    js = r.json()
    items = []
    for it in js[:max_items]:
        items.append({
            "id": it.get("id"), "type": it.get("type"), "icao": it.get("icao"),
            "issued": it.get("issued"), "start_time": it.get("start_time"),
            "end_time": it.get("end_time"), "text": it.get("text"),
        })
    return items

# ----------------------------
# Profiles (persist + auto-apply)
# ----------------------------
def load_profiles():
    if not os.path.exists(PROFILE_FILE): return {}
    try:
        with open(PROFILE_FILE, "r") as f: return json.load(f)
    except Exception: return {}

def save_profile(name, data):
    profiles = load_profiles(); profiles[name] = data
    with open(PROFILE_FILE, "w") as f: json.dump(profiles, f, indent=2)

def apply_profile_to_state(profile: dict):
    for k, v in profile.items():
        st.session_state[k] = v

# ----------------------------
# Scoring (includes time-valid G-AIRMET penalties when available)
# ----------------------------
def score_hour(row, limits, runway_heading=None):
    score = 100.0; notes = []

    if row["wind_kn"] > limits["max_wind_kn"]:
        score -= min(60.0, (row["wind_kn"] - limits["max_wind_kn"]) * 2.0); notes.append("High wind")
    if pd.notna(row["gust_kn"]) and row["gust_kn"] > limits["max_gust_kn"]:
        score -= min(40.0, (row["gust_kn"] - limits["max_gust_kn"]) * 1.5); notes.append("High gusts")
    if runway_heading is not None and pd.notna(row["wind_dir_deg"]):
        head, cross = crosswind_components(row["wind_dir_deg"], row["wind_kn"], runway_heading)
        row["headwind_kn"], row["crosswind_kn"] = head, cross
        if pd.notna(cross) and cross > limits["max_crosswind_kn"]:
            score -= min(60.0, (cross - limits["max_crosswind_kn"]) * 2.0); notes.append("Crosswind")

    if row["precip_mm"] > limits["max_precip_mm"]:
        score -= min(50.0, (row["precip_mm"] - limits["max_precip_mm"]) * 5.0); notes.append("Precip")

    ceil = row.get("ceiling_ft", np.nan); vis = row.get("visibility_sm", np.nan)
    if pd.notna(ceil) and ceil < limits["min_ceiling_ft"]:
        score -= min(60.0, (limits["min_ceiling_ft"] - ceil) / 30.0); notes.append("Low ceiling")
    elif pd.isna(ceil) and row["cloud_pct"] > limits["max_cloud_pct"]:
        score -= min(40.0, (row["cloud_pct"] - limits["max_cloud_pct"]) * 0.5); notes.append("Clouds")
    if pd.notna(vis) and vis < limits["min_visibility_sm"]:
        score -= min(60.0, (limits["min_visibility_sm"] - vis) * 10.0); notes.append("Low vis")

    if row["temp_c"] <= limits["icing_temp_c"] and row["precip_mm"] > 0.0:
        score -= 50.0; notes.append("Icing risk")

    if "density_alt_ft" in row and pd.notna(row["density_alt_ft"]) and row["density_alt_ft"] > limits["warn_density_alt_ft"]:
        score -= min(30.0, (row["density_alt_ft"] - limits["warn_density_alt_ft"]) / 200.0)

    # Time-valid G-AIRMET penalties (computed per-hour via flags)
    if row.get("gairmet_IFR", False):   score -= limits["penalty_ifr"];   notes.append("GAIRMET IFR (time/area)")
    if row.get("gairmet_ICE", False):   score -= limits["penalty_icing"]; notes.append("GAIRMET icing (time/area)")
    if row.get("gairmet_TURB", False):  score -= limits["penalty_turb"];  notes.append("GAIRMET turbulence (time/area)")

    return max(0.0, min(100.0, score)), "; ".join(notes)

# ----------------------------
# Streamlit UI
# ----------------------------
st.set_page_config(page_title="HeliFly Planner", page_icon="🚁", layout="wide")
st.title("🚁 Helicopter Flyability Planner")
st.caption("Planning aid. Verify with official sources (METAR/TAF/NOTAMs), G-AIRMET/SIGMET/PIREPs, company SOPs, and PIC judgment.")

# Profiles dropdown (auto-apply before widgets)
_profiles = load_profiles()
profile_names = ["— Manual —"] + sorted(_profiles.keys())
selected_profile = st.sidebar.selectbox("Aircraft profile", profile_names, index=0)
if selected_profile != "— Manual —":
    apply_profile_to_state(_profiles[selected_profile])

with st.sidebar:
    st.header("Location")
    place = st.text_input("Place (city/airport/helipad)", value=st.session_state.get("place", "Edison"), key="place")
    days = st.slider("Forecast days", 1, 7, st.session_state.get("days", 7), key="days")

    st.header("Minima / Limits")
    colA, colB = st.columns(2)
    with colA:
        max_wind_kn = st.number_input("Max sustained wind (kt)", 0.0, 60.0, st.session_state.get("max_wind_kn", 25.0), 1.0, key="max_wind_kn")
        max_gust_kn = st.number_input("Max gust (kt)", 0.0, 80.0, st.session_state.get("max_gust_kn", 35.0), 1.0, key="max_gust_kn")
        max_crosswind_kn = st.number_input("Max crosswind (kt)", 0.0, 40.0, st.session_state.get("max_crosswind_kn", 15.0), 1.0, key="max_crosswind_kn")
    with colB:
        min_visibility_sm = st.number_input("Min visibility (SM)", 0.5, 10.0, st.session_state.get("min_visibility_sm", 3.0), 0.5, key="min_visibility_sm")
        min_ceiling_ft = st.number_input("Min ceiling (ft)", 100, 5000, st.session_state.get("min_ceiling_ft", 1000), 100, key="min_ceiling_ft")
    max_precip_mm = st.number_input("Max precip (mm/hr)", 0.0, 10.0, st.session_state.get("max_precip_mm", 0.2), 0.1, key="max_precip_mm")
    max_cloud_pct = st.slider("Max cloud cover (%) if no ceiling data", 0, 100, st.session_state.get("max_cloud_pct", 80), key="max_cloud_pct")
    icing_temp_c = st.number_input("Icing risk temp ≤ (°C)", -30.0, 10.0, st.session_state.get("icing_temp_c", 0.0), 0.5, key="icing_temp_c")
    warn_density_alt_ft = st.number_input("Warn if density altitude > (ft)", 0, 12000, st.session_state.get("warn_density_alt_ft", 7000), 500, key="warn_density_alt_ft")

    st.subheader("G-AIRMET penalties")
    penalty_ifr = st.slider("Penalty if IFR nearby", 0, 60, st.session_state.get("penalty_ifr", 20), key="penalty_ifr")
    penalty_icing = st.slider("Penalty if icing nearby", 0, 60, st.session_state.get("penalty_icing", 25), key="penalty_icing")
    penalty_turb = st.slider("Penalty if turbulence nearby", 0, 60, st.session_state.get("penalty_turb", 15), key="penalty_turb")

    st.header("Runway/Approach (optional)")
    use_runway = st.toggle("Use runway/approach heading", value=st.session_state.get("use_runway", False), key="use_runway")
    runway_heading = st.number_input("Heading (° true)", 0, 359, st.session_state.get("runway_heading", 180), 1, key="runway_heading") if use_runway else None

    st.header("Data options")
    use_metar_taf = st.checkbox("Use nearest METAR/TAF to replace proxies", st.session_state.get("use_metar_taf", True), key="use_metar_taf")
    show_station_winds = st.checkbox("Show nearby stations & winds on map", st.session_state.get("show_station_winds", True), key="show_station_winds")
    show_convective_sigmet = st.checkbox("Show Convective SIGMET polygons", st.session_state.get("show_convective_sigmet", True), key="show_convective_sigmet")
    show_gairmet = st.checkbox("Show G-AIRMET overlays (IFR/ICE/TURB/MT_OBSC)", st.session_state.get("show_gairmet", True), key="show_gairmet")
    show_pireps = st.checkbox("Show PIREPs", st.session_state.get("show_pireps", True), key="show_pireps")

    avwx_token = st.text_input("AVWX Token (optional for NOTAMs)", type="password", key="avwx_token")
    fetch_notams = st.checkbox("Fetch NOTAMs (requires AVWX token)", st.session_state.get("fetch_notams", False), key="fetch_notams")

    user_tz = st.selectbox(
        "Display timezone", options=pytz.all_timezones,
        index=pytz.all_timezones.index(st.session_state.get("user_tz", "America/New_York")), key="user_tz"
    )

    st.header("Profiles")
    new_name = st.text_input("Save/update as (aircraft profile)", value=selected_profile if selected_profile != "— Manual —" else "My-R44-DayVFR")
    colP1, colP2 = st.columns(2)
    with colP1:
        if st.button("💾 Save/Update"):
            data = {
                "place": place, "days": days,
                "max_wind_kn": max_wind_kn, "max_gust_kn": max_gust_kn, "max_crosswind_kn": max_crosswind_kn,
                "min_visibility_sm": min_visibility_sm, "min_ceiling_ft": min_ceiling_ft,
                "max_precip_mm": max_precip_mm, "max_cloud_pct": max_cloud_pct,
                "icing_temp_c": icing_temp_c, "warn_density_alt_ft": warn_density_alt_ft,
                "penalty_ifr": penalty_ifr, "penalty_icing": penalty_icing, "penalty_turb": penalty_turb,
                "use_runway": use_runway, "runway_heading": runway_heading,
                "use_metar_taf": use_metar_taf, "show_station_winds": show_station_winds,
                "show_convective_sigmet": show_convective_sigmet, "show_gairmet": show_gairmet, "show_pireps": show_pireps,
                "fetch_notams": fetch_notams, "user_tz": user_tz
            }
            save_profile(new_name, data); st.success(f"Saved profile '{new_name}'")
    with colP2:
        if st.button("↩️ Apply selected"):
            if selected_profile != "— Manual —":
                apply_profile_to_state(_profiles[selected_profile])
                st.experimental_rerun()

if not _SHAPELY:
    st.warning("For precise, time-valid G-AIRMET penalties, install **shapely>=2**. Falling back to a conservative radius method if not installed.", icon="⚠️")

st.info("Use ‘Get Forecast & Build Briefing’ to compute; then export the PDF below. Toggle filters and overlays as desired.")

# ----------------------------
# Main compute button
# ----------------------------
if st.button("Get Forecast & Build Briefing"):
    # 1) Geocode & forecast
    with st.status("Geocoding…") as s:
        geo = geocode_place(place)
        if not geo:
            s.update(label="Could not geocode that place. Try a city like 'Edison, NJ' or an ICAO like 'KEWR'.", state="error")
            st.stop()
        s.update(label=f"Found {geo['name']}, {geo['country']} ({geo['lat']:.4f}, {geo['lon']:.4f}), elev {geo['elevation']} m", state="complete")

    with st.status("Pulling model forecast…") as s:
        df = fetch_forecast(geo["lat"], geo["lon"], geo["timezone"], days)
        if df.empty:
            s.update(label="No forecast data.", state="error"); st.stop()
        s.update(label="Forecast retrieved.", state="complete")

    # 2) Derived fields (ensure UTC column exists for overlays)
    elev_m = geo["elevation"] or 0.0
    df["density_alt_ft"] = df.apply(lambda r: density_altitude_ft(elev_m, r["temp_c"], r["slp_hpa"]), axis=1)
    if use_runway:
        xs = df.apply(lambda r: crosswind_components(r["wind_dir_deg"], r["wind_kn"], runway_heading), axis=1, result_type="expand")
        df["headwind_kn"], df["crosswind_kn"] = xs[0], xs[1]
    else:
        df["headwind_kn"], df["crosswind_kn"] = np.nan, np.nan
    # Always compute UTC timestamps (used by time-valid G-AIRMET)
    df["time_utc"] = df["time"].dt.tz_localize(geo["timezone"]).dt.tz_convert("UTC")

    # 3) Stations & METAR/TAF
    nearest = None; metar_raw_map = {}; taf_raw_map = {}; metar_info = None; taf_segs = []
    if use_metar_taf or show_station_winds or fetch_notams:
        with st.status("Finding nearby stations…") as s:
            nearest = nearest_stations(geo["lat"], geo["lon"], n=12)
            if nearest.empty:
                s.update(label="No nearby stations found.", state="error")
            else:
                s.update(label=f"Top station: {nearest.iloc[0]['icao']} ({nearest.iloc[0]['dist_km']:.1f} km)", state="complete")
        station_ids = nearest["icao"].tolist() if nearest is not None else []
        if station_ids and (use_metar_taf or show_station_winds):
            with st.status("Fetching METAR/TAF (raw)…") as s:
                metar_raw_map = awc_fetch_raw("metar", station_ids)
                taf_raw_map = awc_fetch_raw("taf", station_ids[:6])
                s.update(label=f"METARs {len(metar_raw_map)} | TAFs {len(taf_raw_map)}", state="complete")
        if use_metar_taf and nearest is not None and not nearest.empty:
            icao0 = nearest.iloc[0]["icao"]
            raw0 = metar_raw_map.get(icao0)
            if raw0: metar_info = parse_metar_raw(raw0)
            raw_taf0 = taf_raw_map.get(icao0)
            if raw_taf0: taf_segs = parse_taf_segments(raw_taf0)

    # 4) Merge METAR/TAF vis/ceiling & TAF flags
    if use_metar_taf:
        df = apply_metar_taf_overrides(df, geo["timezone"], metar_info, taf_segs)

    # 5) Time-valid G-AIRMET flags (Shapely PIP). If Shapely missing -> fallback happens inside function.
    if show_gairmet:
        gj_map = fetch_gairmet_geojson(("IFR","ICE","TURB","MT_OBSC"))
        features_by_hz = build_gairmet_index(gj_map)
        flags = gairmet_time_spatial_flags(df, features_by_hz, geo["lat"], geo["lon"])
        for col in flags.columns: df[col] = flags[col]
    else:
        for hz in ("IFR","ICE","TURB"): df[f"gairmet_{hz}"] = False

    # 6) Score
    limits = {
        "max_wind_kn": max_wind_kn, "max_gust_kn": max_gust_kn, "max_crosswind_kn": max_crosswind_kn,
        "max_precip_mm": max_precip_mm, "max_cloud_pct": max_cloud_pct,
        "icing_temp_c": icing_temp_c, "warn_density_alt_ft": warn_density_alt_ft,
        "min_visibility_sm": min_visibility_sm, "min_ceiling_ft": min_ceiling_ft,
        "penalty_ifr": penalty_ifr, "penalty_icing": penalty_icing, "penalty_turb": penalty_turb,
    }
    scores = df.apply(lambda r: score_hour(r, limits, runway_heading if use_runway else None), axis=1, result_type="expand")
    df["score"], df["flags"] = scores[0], scores[1]
    df["class"] = df["score"].apply(classify_score)
    df["time_local"] = df["time"].dt.tz_localize(geo["timezone"]).dt.tz_convert(user_tz)
    df = df.sort_values("time_local")

    # 7) Filter chips (hide hours with TAF TEMPO/PROB TS/RA/IFR)
    st.subheader("🔎 Filter hours")
    chips = st.multiselect("Hide hours that match any of:", ["TAF TEMPO/PROB TS", "TAF TEMPO/PROB RA", "TAF TEMPO/PROB IFR"], default=[])
    hide_mask = pd.Series(False, index=df.index)
    if "TAF TEMPO/PROB TS" in chips: hide_mask |= df["taf_flag_TS"]
    if "TAF TEMPO/PROB RA" in chips: hide_mask |= df["taf_flag_RA"]
    if "TAF TEMPO/PROB IFR" in chips: hide_mask |= df["taf_flag_IFR"]
    df_visible = df.loc[~hide_mask].copy()

    # 8) Summaries
    st.subheader(f"Location: {geo['name']}, {geo['country']} — Elev {elev_m:.0f} m")
    st.write(f"Coordinates: {geo['lat']:.4f}, {geo['lon']:.4f} • Source TZ: {geo['timezone']} → Display: **{user_tz}**")
    if use_metar_taf and nearest is not None and not nearest.empty:
        icao0 = nearest.iloc[0]["icao"]
        st.markdown(f"**Nearest station:** {icao0} ({nearest.iloc[0]['dist_km']:.1f} km) — using METAR/TAF for vis/ceiling.")

    st.subheader("✅ Favorable windows (after filters)")
    best = df_visible[df_visible["class"] == "Good"][["time_local","score","temp_c","wind_kn","gust_kn","crosswind_kn","precip_mm","visibility_sm","ceiling_ft","density_alt_ft","flags"]]
    if best.empty:
        st.warning("No ‘Good’ hours under current limits / filters.")
    else:
        st.dataframe(best.rename(columns={
            "time_local":"Local Time","temp_c":"Temp (°C)","wind_kn":"Wind (kt)","gust_kn":"Gust (kt)",
            "crosswind_kn":"Xwind (kt)","precip_mm":"Precip (mm/hr)","visibility_sm":"Vis (SM)",
            "ceiling_ft":"Ceiling (ft)","density_alt_ft":"DA (ft)","score":"Score","flags":"Notes"
        }), hide_index=True, use_container_width=True)

    st.subheader("🗓️ Day-by-day outlook (after filters)")
    day_rows = []
    for d, g in df_visible.groupby(df_visible["time_local"].dt.date):
        counts = g["class"].value_counts().to_dict()
        best_row = g.loc[g["score"].idxmax()] if not g.empty else None
        day_rows.append({
            "Date": d.strftime("%a %b %d"),
            "Good": counts.get("Good", 0),
            "Marginal": counts.get("Marginal", 0),
            "Poor": counts.get("Poor", 0),
            "Best (local)": best_row["time_local"].strftime("%a %H:%M") if best_row is not None else "-",
            "Score": int(best_row["score"]) if best_row is not None else "-",
        })
    st.dataframe(pd.DataFrame(day_rows), hide_index=True, use_container_width=True)

    st.subheader("📈 Trends (after filters)")
    if not df_visible.empty:
        ch_df = df_visible.set_index("time_local")[["wind_kn","gust_kn","crosswind_kn","density_alt_ft","score"]]
        st.line_chart(ch_df[["wind_kn","gust_kn"]], height=220)
        if use_runway: st.line_chart(ch_df[["crosswind_kn"]], height=220)
        st.line_chart(ch_df[["density_alt_ft"]], height=220)
        st.line_chart(ch_df[["score"]], height=220)
    else:
        st.info("No hours to chart after filters.")

    # 9) Map: stations & winds + overlays
    layers = []
    if show_station_winds and nearest is not None and not nearest.empty:
        mdf = nearest.copy()
        winds, dirs, labels = [], [], []
        for icao in mdf["icao"]:
            info = parse_metar_raw(metar_raw_map.get(icao, "")) if metar_raw_map.get(icao) else {}
            spd = info.get("wind_kt"); wdir = info.get("wind_dir")
            winds.append(spd if spd is not None else np.nan)
            dirs.append(wdir if wdir is not None else np.nan)
            labels.append(f"{icao}  {wdir or 'VRB'}/{spd or '-'}kt")
        mdf["wind_kt"] = winds; mdf["wind_dir"] = dirs; mdf["label"] = labels
        mdf["color"] = mdf["wind_kt"].fillna(0).apply(lambda k: [0, int(min(255, k*6)), 160, 180])
        layers += [
            pdk.Layer("ScatterplotLayer", data=mdf, get_position='[lon, lat]', get_radius=1200, get_fill_color="color", pickable=True),
            pdk.Layer("TextLayer", data=mdf, get_position='[lon, lat]', get_text="label", get_size=12, get_color=[20,20,20], get_alignment_baseline="'top'"),
        ]

    if show_convective_sigmet:
        try:
            gj = requests.get(f"{AWC_DATA_BASE}/airsigmet", params={"format":"geojson","hazard":"conv"}, timeout=30).json()
            layers.append(pdk.Layer("GeoJsonLayer", gj, stroked=True, filled=True, get_fill_color=[255,140,0,60], get_line_color=[200,90,0], get_line_width=2, pickable=True))
        except Exception:
            st.warning("Could not load Convective SIGMETs.")

    if show_gairmet:
        gj_map_overlay = fetch_gairmet_geojson(("IFR","ICE","TURB","MT_OBSC"))
        color_map = {"IFR":[80,0,120,60], "ICE":[0,120,255,60], "TURB":[255,0,0,60], "MT_OBSC":[30,150,30,60]}
        for hz, gj in gj_map_overlay.items():
            if gj:
                layers.append(pdk.Layer("GeoJsonLayer", gj, stroked=True, filled=True,
                                        get_fill_color=color_map.get(hz,[100,100,100,40]),
                                        get_line_color=[80,80,80], get_line_width=1, pickable=True))

    if show_pireps:
        gj = fetch_pireps_geojson(geo["lat"], geo["lon"], radius_km=300)
        if gj and gj.get("features"):
            feats = gj["features"]; rows = []
            for f in feats:
                try:
                    lonp, latp = f["geometry"]["coordinates"]
                    props = f.get("properties", {})
                    txt = props.get("rawOb", "") or props.get("report", "")
                    rows.append({"lat": float(latp), "lon": float(lonp), "label": txt[:80]+"…" if len(txt)>80 else txt})
                except Exception: continue
            if rows:
                pdf_pts = pd.DataFrame(rows)
                layers.append(pdk.Layer("ScatterplotLayer", data=pdf_pts, get_position='[lon, lat]', get_radius=900, get_fill_color=[200,0,200,120], pickable=True))
                layers.append(pdk.Layer("TextLayer", data=pdf_pts, get_position='[lon, lat]', get_text="label", get_size=11, get_color=[40,0,40], get_alignment_baseline="'top'"))

    if layers:
        st.subheader("🗺️ Map: stations, hazards & reports")
        view_state = pdk.ViewState(latitude=geo["lat"], longitude=geo["lon"], zoom=8)
        st.pydeck_chart(pdk.Deck(map_style="mapbox://styles/mapbox/light-v9", initial_view_state=view_state, layers=layers),
                        use_container_width=True)

    # 10) TAF timeline
    if use_metar_taf and taf_segs:
        st.subheader("🕒 TAF timeline (nearest station)")
        tl = pd.DataFrame([{
            "type": s["type"], "start": s["start"], "end": s["end"],
            "vis_sm": s.get("vis_sm"), "ceiling_ft": s.get("ceiling_ft")
        } for s in taf_segs if "end" in s])
        if not tl.empty:
            tl["start_local"] = tl["start"].dt.tz_convert(user_tz)
            tl["end_local"] = tl["end"].dt.tz_convert(user_tz)
            color_scale = alt.Scale(domain=["FM","TEMPO","PROB30","PROB40"], range=["#4caf50","#ff9800","#9c27b0","#6a1b9a"])
            chart = alt.Chart(tl).mark_bar().encode(
                x=alt.X('start_local:T', title='Local time'), x2='end_local:T',
                y=alt.Y('type:N', title='TAF Blocks'),
                color=alt.Color('type:N', scale=color_scale),
                tooltip=['type','start_local','end_local','vis_sm','ceiling_ft']
            ).properties(height=100, width='container')
            st.altair_chart(chart, use_container_width=True)
            st.caption("Filters above hide hours where TAF blocks indicate TS/RA/IFR.")

    # 11) Panels
    if use_metar_taf and nearest is not None and not nearest.empty:
        icao0 = nearest.iloc[0]["icao"]
        with st.expander(f"Nearest METAR/TAF ({icao0})"):
            rawm = metar_raw_map.get(icao0); rawt = taf_raw_map.get(icao0)
            if rawm: st.code(rawm, language="text")
            if rawt: st.code(rawt, language="text")
    if fetch_notams and avwx_token and nearest is not None and not nearest.empty:
        icao0 = nearest.iloc[0]["icao"]
        with st.expander(f"NOTAMs (AVWX) — {icao0}"):
            try:
                items = avwx_notams(icao0, avwx_token, 25)
                if not items: st.info("No NOTAMs retrieved.")
                else:
                    for it in items:
                        st.markdown(f"**{it.get('id','')}**  —  {it.get('start_time','')} → {it.get('end_time','')}")
                        st.write(it.get("text","")); st.divider()
            except Exception:
                st.warning("Could not fetch NOTAMs (check token).")

    # 12) Full hourly (after filters)
    with st.expander("Full hourly table (after filters)"):
        view = df_visible[["time_local","class","score","temp_c","wind_kn","gust_kn","wind_dir_deg","headwind_kn","crosswind_kn",
                           "precip_mm","precip_prob","visibility_sm","ceiling_ft","cloud_pct","density_alt_ft","slp_hpa",
                           "taf_temporal","taf_flag_TS","taf_flag_RA","taf_flag_IFR",
                           "gairmet_IFR","gairmet_ICE","gairmet_TURB","flags"]]
        st.dataframe(view.rename(columns={
            "time_local":"Local Time","temp_c":"Temp (°C)","wind_kn":"Wind (kt)","gust_kn":"Gust (kt)",
            "wind_dir_deg":"Wind Dir (°)","headwind_kn":"Headwind (kt)","crosswind_kn":"Xwind (kt)",
            "precip_mm":"Precip (mm/hr)","precip_prob":"Precip Prob (%)","visibility_sm":"Vis (SM)",
            "ceiling_ft":"Ceiling (ft)","cloud_pct":"Cloud (%)","density_alt_ft":"DA (ft)","slp_hpa":"Surface Pressure (hPa)",
            "taf_temporal":"TAF Blocks","taf_flag_TS":"TAF TS","taf_flag_RA":"TAF RA","taf_flag_IFR":"TAF IFR",
            "gairmet_IFR":"GAIRMET IFR","gairmet_ICE":"GAIRMET ICE","gairmet_TURB":"GAIRMET TURB"
        }), hide_index=True, use_container_width=True)

    # 13) Save compact PDF payload into session_state
    st.session_state["briefing_payload"] = {
        "geo": {"name": geo["name"], "country": geo["country"], "lat": float(geo["lat"]), "lon": float(geo["lon"]), "timezone": geo["timezone"]},
        "elev_m": float(elev_m),
        "user_tz": user_tz,
        "nearest": {
            "icao": nearest.iloc[0]["icao"] if (nearest is not None and not nearest.empty) else None,
            "dist_km": float(nearest.iloc[0]["dist_km"]) if (nearest is not None and not nearest.empty) else None,
        },
        "best_rows": best[["time_local","score","wind_kn","gust_kn","visibility_sm","ceiling_ft"]].copy(),
        "day_rows": day_rows,
    }

# ----------------------------
# Global PDF export UI (does not reset state)
# ----------------------------
st.subheader("🧾 Export PDF briefing")
if "briefing_payload" in st.session_state:
    pdf_bytes = build_pdf(st.session_state["briefing_payload"])
    st.download_button("Download briefing.pdf", data=pdf_bytes, file_name="briefing.pdf", mime="application/pdf")
else:
    st.info("Run “Get Forecast & Build Briefing” first to enable PDF export.")
