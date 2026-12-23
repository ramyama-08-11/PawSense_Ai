import os
import re
import secrets
import base64
import tempfile
from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_file, send_from_directory, abort
import textwrap
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
import google.generativeai as genai
import requests
import json
from dotenv import load_dotenv
import urllib.parse
import threading
import time

from extensions import db
from models import User, ChatSession, Message, TranslationCache
try:
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    CAN_PDF = True
except Exception:
    CAN_PDF = False
from io import BytesIO
from datetime import datetime
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from image_generator import detect_image_intent, generate_pet_image, enhance_prompt, IMAGE_STYLES
from pdf_generator import generate_session_pdf, generate_single_message_pdf, detect_pdf_intent
from multilingual_nlp import (
    SUPPORTED_LANGUAGES,
    get_supported_languages,
    normalize_language_name,
    get_language_meta,
    get_nlp_capabilities,
    preprocess_text,
    tokenize_text,
    detect_language,
    analyze_intent_and_context,
    detect_vet_search_intent,
    build_context_window,
    translate_text,
    build_multilingual_system_instruction,
    _needs_script_enforcement,
)

load_dotenv()

app = Flask(__name__)
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
try:
    from flask_cors import CORS
    CORS(app)
except Exception:
    # flask-cors not installed in this environment; proceed without CORS
    pass
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'pawsense-session-secret-key-production-2026')

# Detect Vercel / serverless environment
IS_VERCEL = bool(os.getenv('VERCEL') or os.getenv('AWS_LAMBDA_FUNCTION_NAME'))

# Configure database: support Turso Cloud DB, DATABASE_URL, or /tmp for Vercel, or local sqlite
turso_url = os.getenv('TURSO_DATABASE_URL') or os.getenv('TURSO_URL')
turso_token = os.getenv('TURSO_AUTH_TOKEN')
database_url = os.getenv('DATABASE_URL')

has_turso = False
if turso_url and turso_token:
    try:
        import sqlalchemy_libsql  # Explicitly import to register 'sqlite.libsql' dialect
        has_turso = True
    except Exception as e:
        print(f"Warning: sqlalchemy_libsql could not be loaded: {e}")
        has_turso = False

if has_turso:
    turso_url = turso_url.strip()
    turso_token = turso_token.strip()
    clean_host = turso_url.replace('libsql://', '').replace('https://', '').split('/')[0].strip()
    app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite+libsql://{clean_host}?secure=true"
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'connect_args': {
            'check_same_thread': False,
            'auth_token': turso_token,
        }
    }
elif database_url:
    if database_url.startswith('postgres://'):
        database_url = database_url.replace('postgres://', 'postgresql://', 1)
    elif database_url.startswith('libsql://'):
        database_url = database_url.replace('libsql://', 'sqlite+libsql://', 1)
    app.config['SQLALCHEMY_DATABASE_URI'] = database_url
elif IS_VERCEL:
    app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{os.path.join(tempfile.gettempdir(), 'pawsense.db')}"
else:
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///pawsense.db'

app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Configure folders: on Vercel / serverless, write to /tmp to avoid read-only filesystem errors
storage_base = os.path.join(tempfile.gettempdir(), 'pawsense') if IS_VERCEL else os.path.join(app.root_path, 'static')
app.config['UPLOAD_FOLDER'] = os.path.join(storage_base, 'uploads')
app.config['REPORT_FOLDER'] = os.path.join(storage_base, 'reports')
app.config['ARCHIVE_FOLDER'] = os.path.join(storage_base, 'archives')
app.config['GENERATED_RETENTION_DAYS'] = int(os.getenv('GENERATED_RETENTION_DAYS', '7'))
app.config['CLEANUP_INTERVAL_HOURS'] = int(os.getenv('CLEANUP_INTERVAL_HOURS', '24'))
app.config['ARCHIVE_RETENTION_DAYS'] = int(os.getenv('ARCHIVE_RETENTION_DAYS', '30'))

try:
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    os.makedirs(app.config['REPORT_FOLDER'], exist_ok=True)
    os.makedirs(app.config['ARCHIVE_FOLDER'], exist_ok=True)
except Exception as e:
    print(f"Warning: could not create storage directories: {e}")

db.init_app(app)

# Max allowed image size in bytes
app.config['MAX_IMAGE_MB'] = int(os.getenv('MAX_IMAGE_MB', '5'))
app.config['MAX_IMAGE_BYTES'] = app.config['MAX_IMAGE_MB'] * 1024 * 1024

# Configure Gemini and Google OAuth keys
genai_api_key = os.getenv("GOOGLE_API_KEY")
GOOGLE_SERVER_KEY = os.getenv("GOOGLE_SERVER_KEY")
GOOGLE_BROWSER_KEY = os.getenv("GOOGLE_BROWSER_KEY")
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "http://127.0.0.1:5000/auth/google/callback")
GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID")
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET")
GITHUB_REDIRECT_URI = os.getenv("GITHUB_REDIRECT_URI", "http://127.0.0.1:5000/auth/github/callback")
# alias used in code
api_key = genai_api_key
if genai_api_key:
    try:
        genai.configure(api_key=genai_api_key)
    except Exception:
        pass


def get_gemini_api_key():
    """Dynamically read the latest GOOGLE_API_KEY from .env and configure genai if changed."""
    global api_key, genai_api_key
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
    try:
        load_dotenv(dotenv_path=env_file, override=True)
    except Exception:
        pass
    k = os.getenv("GOOGLE_API_KEY")
    if not k and os.path.exists(env_file):
        try:
            with open(env_file, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line.startswith('GOOGLE_API_KEY=') and not line.startswith('#'):
                        val = line.split('=', 1)[1].strip().strip("'\"")
                        if val:
                            k = val
                            os.environ['GOOGLE_API_KEY'] = val
                        break
        except Exception:
            pass
    if k:
        k = k.strip().strip("'\"")
    if k and k != genai_api_key:
        genai_api_key = k
        api_key = k
        try:
            genai.configure(api_key=k)
        except Exception as e:
            print(f"Warning: genai.configure failed with key: {e}")
    return k or genai_api_key or api_key


with app.app_context():
    try:
        db.create_all()
    except Exception as e:
        print(f"Warning: db.create_all() failed: {e}")
    # Ensure DB columns added by recent model changes exist (simple runtime migration)
    try:
        from sqlalchemy import text
        conn = db.engine.connect()
        try:
            res = conn.execute(text("PRAGMA table_info('message')"))
            cols = [r._mapping['name'] if hasattr(r, '_mapping') and 'name' in r._mapping else (r['name'] if 'name' in r else None) for r in res]
        except Exception:
            cols = []
        if 'archived' not in cols:
            try:
                conn.execute(text("ALTER TABLE message ADD COLUMN archived INTEGER DEFAULT 0"))
            except Exception:
                pass
        if 'archive_path' not in cols:
            try:
                conn.execute(text("ALTER TABLE message ADD COLUMN archive_path VARCHAR(255)"))
            except Exception:
                pass
        if 'structured' not in cols:
            try:
                conn.execute(text("ALTER TABLE message ADD COLUMN structured TEXT"))
            except Exception:
                pass
        if 'image_caption' not in cols:
            try:
                conn.execute(text("ALTER TABLE message ADD COLUMN image_caption VARCHAR(255)"))
            except Exception:
                pass
        if 'image_paths' not in cols:
            try:
                conn.execute(text("ALTER TABLE message ADD COLUMN image_paths TEXT"))
            except Exception:
                pass
        if 'image_captions' not in cols:
            try:
                conn.execute(text("ALTER TABLE message ADD COLUMN image_captions TEXT"))
            except Exception:
                pass
        if 'language' not in cols:
            try:
                conn.execute(text("ALTER TABLE message ADD COLUMN language VARCHAR(30)"))
            except Exception:
                pass
        if 'detected_language' not in cols:
            try:
                conn.execute(text("ALTER TABLE message ADD COLUMN detected_language VARCHAR(30)"))
            except Exception:
                pass
        # Ensure user.preferred_language exists
        try:
            u_res = conn.execute(text("PRAGMA table_info('user')"))
            u_cols = [r._mapping['name'] if hasattr(r, '_mapping') and 'name' in r._mapping else (r['name'] if 'name' in r else None) for r in u_res]
        except Exception:
            u_cols = []
        if 'preferred_language' not in u_cols:
            try:
                conn.execute(text("ALTER TABLE user ADD COLUMN preferred_language VARCHAR(30) DEFAULT 'Auto'"))
            except Exception:
                pass
        try:
            conn.commit()
        except Exception:
            pass
        conn.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Multilingual NLP Cache & Gemini Helpers
# ---------------------------------------------------------------------------
def _db_get_translation_cache(cache_key):
    try:
        row = TranslationCache.query.filter_by(cache_key=cache_key).first()
        if row:
            return {
                'translated_text': row.translated_text,
                'source_language': row.source_language,
                'target_language': row.target_language,
                'provider': row.provider,
            }
    except Exception as exc:
        print(f"TranslationCache read warning: {exc}")
    return None


def _db_set_translation_cache(cache_key, source_lang, target_lang, source_text, translated_text, provider):
    try:
        existing = TranslationCache.query.filter_by(cache_key=cache_key).first()
        if existing:
            existing.translated_text = translated_text
            existing.provider = provider
        else:
            row = TranslationCache(
                cache_key=cache_key,
                source_language=source_lang,
                target_language=target_lang,
                source_text=source_text,
                translated_text=translated_text,
                provider=provider,
            )
            db.session.add(row)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        print(f"TranslationCache write warning: {exc}")


def _call_gemini_text(prompt, image_path=None, enable_search=False):
    """Low-level Gemini generator supporting multimodal input and optional web search grounding."""
    active_key = get_gemini_api_key()
    if not active_key:
        return None

    prompt_parts = [prompt]
    if image_path:
        try:
            import PIL.Image
            full_img_path = os.path.join(app.root_path, image_path)
            if os.path.isfile(full_img_path):
                img = PIL.Image.open(full_img_path)
                prompt_parts.append(img)
        except Exception:
            pass

    use_search = enable_search or (os.getenv('ENABLE_WEB_SEARCH', '').lower() in ('1', 'true', 'yes'))
    model_candidates = ["gemini-2.5-flash", "gemini-flash-latest", "gemini-2.5-flash-lite", "gemini-2.5-pro"]
    last_err = None
    for m_name in model_candidates:
        try:
            if use_search:
                try:
                    model = genai.GenerativeModel(m_name, tools='google_search_retrieval')
                    response = model.generate_content(prompt_parts)
                except Exception:
                    model = genai.GenerativeModel(m_name)
                    response = model.generate_content(prompt_parts)
            else:
                model = genai.GenerativeModel(m_name)
                response = model.generate_content(prompt_parts)
            txt = extract_model_response_text(response)
            if txt:
                return txt
        except Exception as m_err:
            last_err = m_err
            err_str = str(m_err)
            if "leaked" in err_str.lower() or "PERMISSION_DENIED" in err_str or "API_KEY_INVALID" in err_str:
                raise m_err
            continue
    if last_err:
        raise last_err
    return None


def _get_current_user():
    uid = session.get('user_id')
    if not uid:
        return None
    try:
        return User.query.get(uid)
    except Exception:
        return None


def resolve_user_language(requested_language, user=None):
    """Resolve effective language selection ('Auto' or supported language name)."""
    if requested_language is not None and str(requested_language).strip() != '':
        return normalize_language_name(requested_language, allow_auto=True)
    if user and getattr(user, 'preferred_language', None):
        return normalize_language_name(user.preferred_language, allow_auto=True)
    return normalize_language_name(os.getenv('DEFAULT_LANGUAGE', 'Auto'), allow_auto=True)


def run_translation(text, target_lang, source_lang='Auto', protect_entities=True):
    """Convenience wrapper calling multilingual_nlp.translate_text with app's Gemini & DB cache."""
    gemini_fn = None
    if get_gemini_api_key():
        gemini_fn = lambda p: _call_gemini_text(p, enable_search=False)
    return translate_text(
        text=text,
        target_lang=target_lang,
        source_lang=source_lang,
        gemini_callable=gemini_fn,
        cache_getter=_db_get_translation_cache,
        cache_setter=_db_set_translation_cache,
        protect_entities=protect_entities,
    )


def haversine_distance(lat1, lon1, lat2, lon2):
    """Calculate distance in kilometers between two lat/lon coordinates."""
    import math
    try:
        r = 6371.0
        dlat = math.radians(float(lat2) - float(lat1))
        dlon = math.radians(float(lon2) - float(lon1))
        a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(float(lat1))) * math.cos(math.radians(float(lat2))) * math.sin(dlon / 2) ** 2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return round(r * c, 2)
    except Exception:
        return None


def geocode_location(query):
    """Geocode a city, area, or PIN/postal code into (lat, lon, display_name) via OpenStreetMap Nominatim."""
    if not query or not str(query).strip():
        return None, None, None
    q = str(query).strip()
    get_fn = getattr(requests, 'get', None)
    if not callable(get_fn):
        return None, None, None

    try:
        headers = {"User-Agent": "PawSense-AI/1.0 (veterinary-locator)"}
        params = {"q": q, "format": "json", "limit": 1, "addressdetails": 1}
        resp = get_fn("https://nominatim.openstreetmap.org/search", params=params, headers=headers, timeout=8)
        if getattr(resp, 'status_code', 200) == 200:
            items = resp.json()
            if isinstance(items, list) and items:
                first = items[0]
                g_lat = float(first.get('lat'))
                g_lon = float(first.get('lon'))
                label = first.get('display_name') or q
                return g_lat, g_lon, label
    except Exception as exc:
        print(f"[vet-locator] Nominatim geocoding failed for '{q}': {exc}")

    # Optional fallback: Google Geocoding API if GOOGLE_SERVER_KEY is configured
    gkey = GOOGLE_SERVER_KEY or os.getenv("GOOGLE_SERVER_KEY")
    if gkey:
        try:
            resp = get_fn(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": q, "key": gkey},
                timeout=6,
            )
            data = resp.json()
            if data.get('status') == 'OK' and data.get('results'):
                first = data['results'][0]
                loc = first.get('geometry', {}).get('location', {})
                return float(loc['lat']), float(loc['lng']), first.get('formatted_address') or q
        except Exception as exc:
            print(f"[vet-locator] Google geocoding failed for '{q}': {exc}")

    return None, None, None


def _dedupe_and_sort_hospitals(hospitals, max_radius_km=None, limit=15):
    """Remove duplicate clinics, optionally filter by max_radius_km, and sort nearest-to-farthest."""
    seen = set()
    cleaned = []
    for h in hospitals:
        lat = h.get('lat')
        lng = h.get('lng')
        name = (h.get('name') or '').strip()
        if lat is None or lng is None or not name:
            continue
        dist = h.get('distance_km')
        if max_radius_km is not None and dist is not None and dist > max_radius_km:
            continue
        key = (name.lower(), round(float(lat), 4), round(float(lng), 4))
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(h)
    cleaned.sort(key=lambda x: x['distance_km'] if x.get('distance_km') is not None else 999999)
    return cleaned[:limit]


def _query_google_places_vets(lat, lon, key, radius_km):
    """Query Google Places Nearby Search for real veterinary clinics within radius_km."""
    url = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"
    get_fn = getattr(requests, 'get', None)
    if not callable(get_fn):
        return []

    found = []
    param_sets = [
        {'location': f"{lat},{lon}", 'radius': int(radius_km * 1000), 'type': 'veterinary_care', 'key': key},
        {'location': f"{lat},{lon}", 'rankby': 'distance', 'type': 'veterinary_care', 'key': key},
    ]

    for idx, params in enumerate(param_sets):
        try:
            resp = get_fn(url, params=params, timeout=6)
            data = resp.json()
            status = data.get('status')
            if status in ('REQUEST_DENIED', 'INVALID_REQUEST', 'OVER_QUERY_LIMIT'):
                break
            raw_results = data.get('results', []) or []
            for r in raw_results[:20]:
                r_lat = r.get('geometry', {}).get('location', {}).get('lat')
                r_lng = r.get('geometry', {}).get('location', {}).get('lng')
                if r_lat is None or r_lng is None:
                    continue
                name = r.get('name') or 'Veterinary Clinic'
                addr = r.get('vicinity') or r.get('formatted_address') or ''
                dist = haversine_distance(lat, lon, r_lat, r_lng)
                if dist is not None and dist > radius_km:
                    continue
                oh_obj = r.get('opening_hours') or {}
                opening_hours = None
                if isinstance(oh_obj, dict) and 'open_now' in oh_obj:
                    opening_hours = 'Open now' if oh_obj.get('open_now') else 'Closed now'
                q_name = urllib.parse.quote(str(name))
                q_addr = urllib.parse.quote(str(addr))
                found.append({
                    'name': name,
                    'address': addr,
                    'phone': r.get('formatted_phone_number') or r.get('international_phone_number') or None,
                    'opening_hours': opening_hours,
                    'lat': r_lat,
                    'lng': r_lng,
                    'rating': r.get('rating'),
                    'distance_km': dist,
                    'directions_url': f"https://www.google.com/maps/dir/?api=1&origin={lat},{lon}&destination={r_lat},{r_lng}",
                    'maps_url': f"https://www.google.com/maps/search/?api=1&query={q_name}+{q_addr}",
                    'source': 'google_places',
                })
            if found:
                break
            # Secondary Places query: hospital + veterinary keyword
            if idx == 0 and status in ('OK', 'ZERO_RESULTS'):
                params2 = {
                    'location': f"{lat},{lon}",
                    'radius': int(radius_km * 1000),
                    'type': 'hospital',
                    'keyword': 'veterinary',
                    'key': key,
                }
                resp2 = get_fn(url, params=params2, timeout=6)
                data2 = resp2.json()
                for r in data2.get('results', [])[:15]:
                    r_lat = r.get('geometry', {}).get('location', {}).get('lat')
                    r_lng = r.get('geometry', {}).get('location', {}).get('lng')
                    if r_lat is None or r_lng is None:
                        continue
                    dist = haversine_distance(lat, lon, r_lat, r_lng)
                    if dist is not None and dist > radius_km:
                        continue
                    name = r.get('name') or 'Veterinary Hospital'
                    addr = r.get('vicinity') or r.get('formatted_address') or ''
                    oh_obj = r.get('opening_hours') or {}
                    opening_hours = ('Open now' if oh_obj.get('open_now') else 'Closed now') if (isinstance(oh_obj, dict) and 'open_now' in oh_obj) else None
                    q_name = urllib.parse.quote(str(name))
                    q_addr = urllib.parse.quote(str(addr))
                    found.append({
                        'name': name,
                        'address': addr,
                        'phone': r.get('formatted_phone_number') or r.get('international_phone_number') or None,
                        'opening_hours': opening_hours,
                        'lat': r_lat,
                        'lng': r_lng,
                        'rating': r.get('rating'),
                        'distance_km': dist,
                        'directions_url': f"https://www.google.com/maps/dir/?api=1&origin={lat},{lon}&destination={r_lat},{r_lng}",
                        'maps_url': f"https://www.google.com/maps/search/?api=1&query={q_name}+{q_addr}",
                        'source': 'google_places',
                    })
                if found:
                    break
        except Exception as exc:
            print(f"[vet-locator] Google Places error ({radius_km}km): {exc}")
            break
    return found


def _query_overpass_vets(lat, lon, radius_km):
    """Query OpenStreetMap Overpass API mirrors for real veterinary clinics within radius_km."""
    post_fn = getattr(requests, 'post', None)
    if not callable(post_fn):
        return [], False

    radius_m = int(radius_km * 1000)
    osm_query = f"""
    [out:json][timeout:12];
    (
      node["amenity"="veterinary"](around:{radius_m}, {lat}, {lon});
      way["amenity"="veterinary"](around:{radius_m}, {lat}, {lon});
      relation["amenity"="veterinary"](around:{radius_m}, {lat}, {lon});
      node["healthcare"="veterinary"](around:{radius_m}, {lat}, {lon});
      way["healthcare"="veterinary"](around:{radius_m}, {lat}, {lon});
    );
    out center tags 30;
    """
    headers = {"User-Agent": "PawSense-AI/1.0 (veterinary-locator)"}
    mirrors = [
        "https://overpass-api.de/api/interpreter",
        "https://lz4.overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
    ]
    any_http_ok = False
    for endpoint in mirrors:
        try:
            resp = post_fn(endpoint, data={"data": osm_query}, headers=headers, timeout=10)
            if getattr(resp, 'status_code', 0) != 200:
                continue
            any_http_ok = True
            osm_data = resp.json()
            results = []
            for el in osm_data.get('elements', []):
                tags = el.get('tags', {}) or {}
                r_lat = el.get('lat') or (el.get('center') or {}).get('lat')
                r_lng = el.get('lon') or (el.get('center') or {}).get('lon')
                if r_lat is None or r_lng is None:
                    continue
                name = tags.get('name') or tags.get('name:en') or tags.get('operator') or 'Veterinary Clinic'
                addr_parts = [
                    tags.get(k) for k in [
                        'addr:housenumber', 'addr:street', 'addr:suburb',
                        'addr:district', 'addr:city', 'addr:state', 'addr:postcode'
                    ] if tags.get(k)
                ]
                address = ', '.join(addr_parts) if addr_parts else (tags.get('addr:full') or tags.get('address') or '')
                phone = (
                    tags.get('phone')
                    or tags.get('contact:phone')
                    or tags.get('contact:mobile')
                    or tags.get('emergency:phone')
                    or None
                )
                opening_hours = tags.get('opening_hours') or None
                if not opening_hours and tags.get('emergency') == 'yes':
                    opening_hours = 'Emergency services available'
                dist = haversine_distance(lat, lon, r_lat, r_lng)
                q_name = urllib.parse.quote(str(name))
                q_addr = urllib.parse.quote(str(address)) if address else ''
                maps_q = f"{q_name}+{q_addr}" if q_addr else f"{r_lat},{r_lng}"
                results.append({
                    'name': name,
                    'address': address,
                    'phone': phone,
                    'opening_hours': opening_hours,
                    'lat': float(r_lat),
                    'lng': float(r_lng),
                    'rating': None,
                    'distance_km': dist,
                    'directions_url': f"https://www.google.com/maps/dir/?api=1&origin={lat},{lon}&destination={r_lat},{r_lng}",
                    'maps_url': f"https://www.google.com/maps/search/?api=1&query={maps_q}",
                    'source': 'openstreetmap',
                })
            return results, True
        except Exception as exc:
            print(f"[vet-locator] Overpass mirror {endpoint} failed ({radius_km}km): {exc}")
            continue
    return [], any_http_ok


def get_nearby_hospitals(lat, lon, radii=(5, 10, 20), return_meta=False):
    """
    Query Google Places (when GOOGLE_SERVER_KEY is available) and OpenStreetMap
    Overpass API mirrors for REAL veterinary hospitals near (lat, lon).
    Searches progressively at 5 km -> 10 km -> 20 km, calculates exact Haversine
    distance, deduplicates, and sorts nearest-to-farthest.

    Backward compatible: returns list[dict] by default; if return_meta=True,
    returns (results, used_radius_km, provider, error_flag).
    """
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return ([], None, 'none', True) if return_meta else []

    # Use GOOGLE_SERVER_KEY if explicitly configured (Gemini AI Studio keys aren't Places keys),
    # or fall back to genai_api_key only when requests.get looks patched or explicitly allowed.
    places_key = GOOGLE_SERVER_KEY or os.getenv("GOOGLE_SERVER_KEY") or genai_api_key or os.getenv("GOOGLE_API_KEY")
    used_radius = radii[-1] if radii else 20
    provider = 'none'
    any_provider_ok = False

    for r_km in radii:
        used_radius = r_km
        found = []

        # 1. Try Google Places Nearby Search if a key is available
        if places_key:
            gp_results = _query_google_places_vets(lat, lon, places_key, r_km)
            if gp_results:
                found = _dedupe_and_sort_hospitals(gp_results, max_radius_km=r_km)
                if found:
                    provider = 'google_places'
                    any_provider_ok = True
                    return (found, used_radius, provider, False) if return_meta else found

        # 2. Try OpenStreetMap Overpass API mirrors
        osm_results, osm_ok = _query_overpass_vets(lat, lon, r_km)
        if osm_ok:
            any_provider_ok = True
            found = _dedupe_and_sort_hospitals(osm_results, max_radius_km=r_km)
            if found:
                provider = 'openstreetmap'
                return (found, used_radius, provider, False) if return_meta else found

        # If neither API responded at all on this attempt, avoid burning time retrying larger radii
        if not osm_ok and not places_key:
            break

    return ([], used_radius, provider, not any_provider_ok) if return_meta else []


def generate_svg_data_url(text, title='Diet Plan'):
    """Create a simple SVG image containing the text (wrapped) and return (data_url, svg_string)."""
    lines = textwrap.wrap(text, 60)
    width = 600
    line_height = 18
    padding = 20
    height = padding * 2 + max(80, line_height * len(lines) + 30)
    svg_lines = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">']
    svg_lines.append(f'<rect width="100%" height="100%" fill="#fff7ed" rx="18"/>')
    svg_lines.append(f'<style>text{{font-family:Inter,Arial,Helvetica,sans-serif;fill:#0f172a}}</style>')
    svg_lines.append(f'<text x="{padding}" y="{padding + 16}" font-size="18" font-weight="700">{title}</text>')
    y = padding + 16 + 8
    svg_lines.append(f'<g transform="translate(0,8)">')
    for i, line in enumerate(lines):
        yy = y + (i+1) * line_height
        svg_lines.append(f'<text x="{padding}" y="{yy}" font-size="14">{line}</text>')
    svg_lines.append('</g>')
    svg_lines.append('</svg>')
    svg = '\n'.join(svg_lines)
    data_url = 'data:image/svg+xml;utf8,' + urllib.parse.quote(svg)
    return data_url, svg


# Backward-compatible alias for diet visualization
generate_plate_svg = generate_svg_data_url


def normalize_username(value):
    if value is None:
        return ''
    return str(value).strip().lower()


def extract_model_response_text(response):
    """Normalize Gemini responses into readable text and provide a user-safe fallback."""
    if response is None:
        return "I couldn’t generate a reply for that request. Please try rephrasing your question."

    text = getattr(response, 'text', None)
    if isinstance(text, str) and text.strip():
        return text.strip()

    try:
        if hasattr(response, 'candidates'):
            for candidate in response.candidates:
                parts = getattr(candidate, 'content', None)
                if not parts:
                    continue
                for part in getattr(parts, 'parts', []) or []:
                    if getattr(part, 'text', None):
                        return part.text.strip()
    except Exception:
        pass

    feedback = getattr(response, 'prompt_feedback', None)
    if feedback is not None:
        block_reason = getattr(feedback, 'block_reason', None)
        if block_reason is not None:
            return "I can’t answer that request because the AI blocked it for safety reasons. Please try rephrasing it more simply."

    return "I’m ready to help, but I didn’t receive a meaningful reply from the AI. Please try again or rephrase your question."


@app.errorhandler(404)
def not_found(e):
    if request.path in ('/api/index', '/api/index.py', '/api'):
        return redirect(url_for('index'))
    if 'user_id' not in session:
        return render_template('login.html'), 200
    return redirect(url_for('index'))


@app.errorhandler(500)
def server_error(e):
    import traceback
    err_tb = traceback.format_exc()
    print("PawSense 500 Error Traceback:\n", err_tb)
    session.pop('user_id', None)
    err_msg = str(e)
    if err_tb:
        lines = [l.strip() for l in err_tb.strip().split('\n') if l.strip()]
        if lines:
            err_msg = lines[-1]
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Internal server error', 'details': err_msg}), 500
    return render_template('login.html', error=f"Server error: {err_msg}"), 200


@app.route('/')
def index():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    try:
        user = User.query.get(session['user_id'])
    except Exception as e:
        print(f"Error fetching user from database: {e}")
        session.pop('user_id', None)
        return redirect(url_for('login'))

    if not user:
        session.pop('user_id', None)
        return redirect(url_for('login'))

    # Pass the browser-restricted key and user language preferences to frontend
    pref_lang = normalize_language_name(getattr(user, 'preferred_language', 'Auto'), allow_auto=True)
    return render_template(
        'index.html',
        user=user,
        google_browser_key=GOOGLE_BROWSER_KEY or '',
        preferred_language=pref_lang,
        supported_languages=get_supported_languages(),
    )

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        username = normalize_username(request.form.get('username'))
        password = request.form.get('password')

        if not username:
            return render_template('signup.html', error="Username is required")

        if User.query.filter(func.lower(User.username) == username).first():
            return render_template('signup.html', error="Username already exists")

        new_user = User(username=username, password_hash=generate_password_hash(password))
        db.session.add(new_user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return render_template('signup.html', error="Username already exists")
        return redirect(url_for('login'))

    return render_template('signup.html')

@app.route('/auth/google/login')
def google_oauth_login():
    if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
        state = secrets.token_urlsafe(16)
        session['google_oauth_state'] = state
        params = {
            'client_id': GOOGLE_CLIENT_ID,
            'redirect_uri': GOOGLE_REDIRECT_URI,
            'response_type': 'code',
            'scope': 'openid email profile',
            'access_type': 'offline',
            'prompt': 'select_account',
            'state': state,
        }
        google_auth_url = 'https://accounts.google.com/o/oauth2/v2/auth?' + urllib.parse.urlencode(params)
        return redirect(google_auth_url)

    # If Google OAuth is not configured with client ID/secret, fall back to mock social login
    return redirect(url_for('mock_social_login', provider='google'))


@app.route('/auth/google/callback')
def google_oauth_callback():
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return redirect(url_for('mock_social_login', provider='google'))

    error = request.args.get('error')
    if error:
        return render_template('login.html', error='Google login was cancelled or denied.')

    code = request.args.get('code')
    if not code:
        return render_template('login.html', error='Google login did not return an authorization code.')

    expected_state = session.pop('google_oauth_state', None)
    if request.args.get('state') and expected_state and request.args.get('state') != expected_state:
        return render_template('login.html', error='Google login state validation failed.')

    token_response = requests.post(
        'https://oauth2.googleapis.com/token',
        data={
            'code': code,
            'client_id': GOOGLE_CLIENT_ID,
            'client_secret': GOOGLE_CLIENT_SECRET,
            'redirect_uri': GOOGLE_REDIRECT_URI,
            'grant_type': 'authorization_code',
        },
        timeout=30,
    )
    token_data = token_response.json() if token_response.headers.get('Content-Type', '').startswith('application/json') else {}
    access_token = token_data.get('access_token')
    if not access_token:
        return render_template('login.html', error='Google login failed during token exchange.')

    userinfo_response = requests.get(
        'https://www.googleapis.com/oauth2/v3/userinfo',
        headers={'Authorization': f'Bearer {access_token}'},
        timeout=30,
    )
    userinfo = userinfo_response.json() if userinfo_response.headers.get('Content-Type', '').startswith('application/json') else {}
    email = (userinfo.get('email') or userinfo.get('name') or '').strip()
    if not email:
        return render_template('login.html', error='Google login did not return a valid email address.')

    username = normalize_username(email)
    user = User.query.filter(func.lower(User.username) == username).first()
    if not user:
        user = User(username=username, password_hash=generate_password_hash(f"google-oauth::{secrets.token_urlsafe(32)}"))
        db.session.add(user)
    db.session.commit()
    session['user_id'] = user.id
    return redirect(url_for('index'))


@app.route('/auth/github/login')
def github_oauth_login():
    if GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET:
        state = secrets.token_urlsafe(16)
        session['github_oauth_state'] = state
        params = {
            'client_id': GITHUB_CLIENT_ID,
            'redirect_uri': GITHUB_REDIRECT_URI,
            'scope': 'read:user user:email',
            'state': state,
        }
        github_auth_url = 'https://github.com/login/oauth/authorize?' + urllib.parse.urlencode(params)
        return redirect(github_auth_url)

    # If GitHub OAuth is not configured with client ID/secret, fall back to mock social login
    return redirect(url_for('mock_social_login', provider='github'))


@app.route('/auth/github/callback')
def github_oauth_callback():
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        return redirect(url_for('mock_social_login', provider='github'))

    error = request.args.get('error')
    if error:
        return render_template('login.html', error='GitHub login was cancelled or denied.')

    code = request.args.get('code')
    if not code:
        return render_template('login.html', error='GitHub login did not return an authorization code.')

    expected_state = session.pop('github_oauth_state', None)
    if request.args.get('state') and expected_state and request.args.get('state') != expected_state:
        return render_template('login.html', error='GitHub login state validation failed.')

    token_response = requests.post(
        'https://github.com/login/oauth/access_token',
        headers={'Accept': 'application/json'},
        data={
            'code': code,
            'client_id': GITHUB_CLIENT_ID,
            'client_secret': GITHUB_CLIENT_SECRET,
            'redirect_uri': GITHUB_REDIRECT_URI,
        },
        timeout=30,
    )
    token_data = token_response.json() if token_response.headers.get('Content-Type', '').startswith('application/json') else {}
    access_token = token_data.get('access_token')
    if not access_token:
        return render_template('login.html', error='GitHub login failed during token exchange.')

    user_response = requests.get(
        'https://api.github.com/user',
        headers={'Authorization': f'Bearer {access_token}', 'User-Agent': 'PawSense'},
        timeout=30,
    )
    user_data = user_response.json() if user_response.headers.get('Content-Type', '').startswith('application/json') else {}
    username_raw = (user_data.get('login') or user_data.get('email') or user_data.get('name') or '').strip()

    if not username_raw:
        emails_response = requests.get(
            'https://api.github.com/user/emails',
            headers={'Authorization': f'Bearer {access_token}', 'User-Agent': 'PawSense'},
            timeout=30,
        )
        if emails_response.status_code == 200:
            emails_data = emails_response.json() if emails_response.headers.get('Content-Type', '').startswith('application/json') else []
            for em in emails_data:
                if isinstance(em, dict) and em.get('primary'):
                    username_raw = em.get('email')
                    break
            if not username_raw and emails_data and isinstance(emails_data[0], dict):
                username_raw = emails_data[0].get('email')

    if not username_raw:
        return render_template('login.html', error='GitHub login did not return a valid username or email.')

    username = normalize_username(username_raw)
    user = User.query.filter(func.lower(User.username) == username).first()
    if not user:
        user = User(username=username, password_hash=generate_password_hash(f"github-oauth::{secrets.token_urlsafe(32)}"))
        db.session.add(user)
    db.session.commit()
    session['user_id'] = user.id
    return redirect(url_for('index'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = normalize_username(request.form.get('username'))
        password = request.form.get('password')

        user = User.query.filter(func.lower(User.username) == username).first()
        if user and check_password_hash(user.password_hash, password):
            session['user_id'] = user.id
            return redirect(url_for('index'))

        if not user:
            return render_template('login.html', error="Account not found. Please click 'Sign up here' below to create your account.")
        return render_template('login.html', error="Invalid password. Please try again.")

    return render_template('login.html', error=request.args.get('error'))

@app.route('/logout')
def logout():
    session.pop('user_id', None)
    return redirect(url_for('login'))

@app.route('/mock_social_login/<provider>', methods=['GET', 'POST'])
def mock_social_login(provider):
    if request.method == 'POST':
        username = normalize_username(request.form.get('username'))
        password = request.form.get('password')

        if not username:
            return render_template('social_auth.html', provider=provider, error='Username is required')

        user = User.query.filter(func.lower(User.username) == username).first()

        if user:
            if check_password_hash(user.password_hash, password):
                session['user_id'] = user.id
                return redirect(url_for('index'))
            return render_template('social_auth.html', provider=provider, error="Invalid password")

        new_user = User(username=username, password_hash=generate_password_hash(password))
        db.session.add(new_user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            existing_user = User.query.filter(func.lower(User.username) == username).first()
            if existing_user:
                if check_password_hash(existing_user.password_hash, password):
                    session['user_id'] = existing_user.id
                    return redirect(url_for('index'))
                return render_template('social_auth.html', provider=provider, error="Invalid password")
            return render_template('social_auth.html', provider=provider, error="This account already exists")
        session['user_id'] = new_user.id
        return redirect(url_for('index'))

    return render_template('social_auth.html', provider=provider)

@app.route('/api/debug-db', methods=['GET'])
def debug_db():
    import sys
    info = {
        'turso_url_set': bool(os.getenv('TURSO_DATABASE_URL') or os.getenv('TURSO_URL')),
        'turso_token_set': bool(os.getenv('TURSO_AUTH_TOKEN')),
        'is_vercel': IS_VERCEL,
        'has_turso': has_turso,
        'db_uri_prefix': str(app.config.get('SQLALCHEMY_DATABASE_URI', ''))[:40],
        'python_version': sys.version,
    }
    try:
        import sqlalchemy_libsql
        info['sqlalchemy_libsql_imported'] = True
    except Exception as e:
        info['sqlalchemy_libsql_imported'] = False
        info['sqlalchemy_libsql_error'] = str(e)

    try:
        u_count = User.query.count()
        info['user_count'] = u_count
        info['db_query_ok'] = True
    except Exception as e:
        info['db_query_ok'] = False
        info['db_query_error'] = str(e)

    return jsonify(info)

@app.route('/api/sessions', methods=['GET'])
def get_sessions():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    sessions = ChatSession.query.filter_by(user_id=session['user_id']).order_by(ChatSession.created_at.desc()).all()
    return jsonify([
        {
            'id': s.id,
            'title': s.title,
            'created_at': s.created_at.isoformat()
        } for s in sessions
    ])

@app.route('/api/sessions', methods=['POST'])
def create_session():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    new_session = ChatSession(user_id=session['user_id'], title="New Conversation")
    db.session.add(new_session)
    db.session.commit()
    return jsonify({
        'id': new_session.id,
        'title': new_session.title,
        'created_at': new_session.created_at.isoformat()
    })

@app.route('/api/sessions', methods=['DELETE'])
def clear_sessions():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    try:
        sessions = ChatSession.query.filter_by(user_id=session['user_id']).all()
        for s in sessions:
            Message.query.filter_by(session_id=s.id).delete()
            db.session.delete(s)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/sessions/<int:session_id>', methods=['DELETE'])
def delete_session(session_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    session_obj = ChatSession.query.get(session_id)
    if not session_obj or session_obj.user_id != session['user_id']:
        return jsonify({'error': 'Session not found or unauthorized'}), 404
    try:
        Message.query.filter_by(session_id=session_id).delete()
        db.session.delete(session_obj)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/sessions/<int:session_id>/messages', methods=['GET'])
def get_messages(session_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    session_obj = ChatSession.query.get(session_id)
    if not session_obj or session_obj.user_id != session['user_id']:
        return jsonify({'error': 'Unauthorized'}), 401
    messages = Message.query.filter_by(session_id=session_id).order_by(Message.created_at.asc()).all()
    out = []
    for m in messages:
        structured_obj = None
        if getattr(m, 'structured', None):
            try:
                structured_obj = json.loads(m.structured)
            except Exception:
                structured_obj = None
        out.append({
            'id': m.id,
            'role': m.role,
            'content': m.content,
            'image_path': m.image_path,
            'image_caption': getattr(m, 'image_caption', None),
            'image_paths': (json.loads(m.image_paths) if getattr(m, 'image_paths', None) else None),
            'image_captions': (json.loads(m.image_captions) if getattr(m, 'image_captions', None) else None),
            'structured': structured_obj,
            'language': getattr(m, 'language', None),
            'detected_language': getattr(m, 'detected_language', None),
            'created_at': m.created_at.isoformat()
        })
    return jsonify(out)


# ---------------------------------------------------------------------------
# Multilingual NLP API Routes
# ---------------------------------------------------------------------------
@app.route('/api/languages', methods=['GET'])
def api_languages():
    """Return all supported languages, NLP capabilities, and current user preference."""
    user = _get_current_user()
    pref = normalize_language_name(getattr(user, 'preferred_language', 'Auto'), allow_auto=True) if user else 'Auto'
    return jsonify({
        'languages': get_supported_languages(),
        'preferred_language': pref,
        'capabilities': get_nlp_capabilities(),
    })


@app.route('/api/user/language', methods=['GET', 'POST', 'PUT'])
def api_user_language():
    """Fetch or persist the logged-in user's preferred language in the database."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    user = _get_current_user()
    if not user:
        return jsonify({'error': 'User not found'}), 404

    if request.method == 'GET':
        return jsonify({
            'preferred_language': normalize_language_name(getattr(user, 'preferred_language', 'Auto'), allow_auto=True),
            'languages': get_supported_languages(),
        })

    data = request.get_json(silent=True) or request.form
    raw_lang = data.get('language') or data.get('preferred_language') or 'Auto'
    norm_lang = normalize_language_name(raw_lang, allow_auto=True)
    user.preferred_language = norm_lang
    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        return jsonify({'error': f'Failed to save language preference: {exc}'}), 500
    return jsonify({'success': True, 'preferred_language': norm_lang})


@app.route('/api/nlp/detect', methods=['POST'])
def api_nlp_detect():
    """Expose automatic language detection, preprocessing, tokenization, and intent analysis."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or request.form
    raw_text = (data.get('text') or '').strip()
    if not raw_text:
        return jsonify({'error': 'Text is required'}), 400
    use_ai = str(data.get('use_ai', 'true')).lower() in ('1', 'true', 'yes')
    ai_fn = (lambda p: _call_gemini_text(p, enable_search=False)) if (use_ai and get_gemini_api_key()) else None
    clean = preprocess_text(raw_text)
    tok = tokenize_text(clean)
    det = detect_language(clean, use_ai_refiner=use_ai, ai_callable=ai_fn)
    intent = analyze_intent_and_context(clean)
    return jsonify({
        'preprocessed_text': clean,
        'detection': det,
        'tokenization': tok,
        'intent': intent,
    })


@app.route('/api/translate', methods=['POST'])
def api_translate():
    """
    Translate an existing chatbot message (or arbitrary text) into target_language
    WITHOUT regenerating the AI response. Uses DB + LRU cache and medical entity protection.
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    data = request.get_json(silent=True) or request.form
    message_id = data.get('message_id')
    raw_text = data.get('text')
    target_lang = data.get('target_language') or data.get('language')
    source_lang = data.get('source_language') or 'Auto'

    if not target_lang:
        return jsonify({'error': 'target_language is required'}), 400

    norm_target = normalize_language_name(target_lang, allow_auto=False)
    text_to_translate = None

    if message_id:
        try:
            msg = Message.query.get(int(message_id))
        except Exception:
            msg = None
        if not msg:
            return jsonify({'error': 'Message not found'}), 404
        chat_session = ChatSession.query.get(msg.session_id)
        if not chat_session or chat_session.user_id != session['user_id']:
            return jsonify({'error': 'Forbidden'}), 403
        text_to_translate = msg.content
        if source_lang == 'Auto' and getattr(msg, 'language', None):
            source_lang = msg.language
    elif raw_text:
        text_to_translate = str(raw_text)
    else:
        return jsonify({'error': 'message_id or text is required'}), 400

    result = run_translation(
        text=text_to_translate,
        target_lang=norm_target,
        source_lang=source_lang,
        protect_entities=True,
    )
    meta = get_language_meta(norm_target)
    return jsonify({
        'original_text': text_to_translate,
        'translated_text': result['translated_text'],
        'source_language': result['source_language'],
        'target_language': result['target_language'],
        'target_native_name': meta['native_name'],
        'speech_code': meta['speech_code'],
        'provider': result['provider'],
        'cached': result['cached'],
        'fallback_used': result['fallback_used'],
        'warning': result['warning'],
    })

@app.route('/api/transcribe', methods=['POST'])
def transcribe_audio_route():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    audio_file = request.files.get('audio')
    if not audio_file or not getattr(audio_file, 'filename', None):
        return jsonify({'error': 'Audio file is required'}), 400

    audio_bytes = audio_file.read()
    if not audio_bytes:
        return jsonify({'error': 'Audio file is empty'}), 400

    mime_type = (audio_file.mimetype or request.mimetype or 'audio/webm').lower()
    if ';' in mime_type:
        mime_type = mime_type.split(';')[0].strip()

    user = _get_current_user()
    selected_lang = resolve_user_language(request.form.get('language'), user)
    lang_hint = (
        f"The speaker may be speaking in {selected_lang} or mixing it with English. "
        if selected_lang != 'Auto'
        else "Automatically detect the spoken language (English, Kannada, Hindi, Tamil, Telugu, Malayalam, or Marathi). "
    )

    def _build_transcript_response(transcript_text, provider_name):
        clean_t = preprocess_text(transcript_text)
        det = detect_language(clean_t)
        det_lang = det.get('language', 'English')
        det_meta = get_language_meta(det_lang)
        return jsonify({
            'transcript': clean_t,
            'detected_language': det_lang,
            'language_code': det_meta['code'],
            'speech_code': det_meta['speech_code'],
            'is_mixed': det.get('is_mixed', False),
            'provider': provider_name,
        })

    # 1. Primary: Gemini Multimodal multilingual audio transcription
    active_key = get_gemini_api_key()
    if active_key:
        try:
            for m_name in ["gemini-2.5-flash", "gemini-flash-latest", "gemini-2.5-flash-lite"]:
                try:
                    m = genai.GenerativeModel(m_name)
                    prompt = (
                        f"Transcribe the spoken words in this audio clip accurately in its native script "
                        f"for a pet assistant message. {lang_hint}"
                        f"Return ONLY the exact transcribed text, nothing else."
                    )
                    resp = m.generate_content([
                        prompt,
                        {"mime_type": mime_type if mime_type else "audio/webm", "data": audio_bytes}
                    ])
                    transcript = resp.text.strip() if (resp and resp.text) else ""
                    if transcript:
                        return _build_transcript_response(transcript, 'gemini_multimodal_stt')
                except Exception as m_err:
                    print(f"Gemini audio transcription with {m_name} failed: {m_err}")
                    continue
        except Exception as e:
            print(f"Gemini audio transcription error: {e}")

    # 2. Secondary fallback: Google Cloud Speech API (supports regional Indic languages)
    if GOOGLE_SERVER_KEY:
        try:
            encoding_map = {
                'audio/webm': 'WEBM_OPUS',
                'audio/ogg': 'OGG_OPUS',
                'audio/mpeg': 'MP3',
                'audio/mp3': 'MP3',
                'audio/mp4': 'MP3',
                'audio/wav': 'LINEAR16',
                'audio/x-wav': 'LINEAR16'
            }
            encoding = encoding_map.get(mime_type, 'WEBM_OPUS')
            sample_rate = 48000 if encoding in {'WEBM_OPUS', 'OGG_OPUS'} else 44100 if encoding == 'MP3' else 16000
            primary_speech_code = (
                get_language_meta(selected_lang)['speech_code']
                if selected_lang != 'Auto'
                else 'en-IN'
            )
            alt_codes = [
                meta['speech_code']
                for name, meta in SUPPORTED_LANGUAGES.items()
                if meta['speech_code'] != primary_speech_code
            ][:3]
            payload = {
                'config': {
                    'encoding': encoding,
                    'sampleRateHertz': sample_rate,
                    'languageCode': primary_speech_code,
                    'alternativeLanguageCodes': alt_codes,
                    'enableAutomaticPunctuation': True,
                },
                'audio': {'content': base64.b64encode(audio_bytes).decode('utf-8')}
            }
            response = requests.post(
                'https://speech.googleapis.com/v1/speech:recognize',
                params={'key': GOOGLE_SERVER_KEY},
                json=payload,
                timeout=30,
            )
            if response.status_code == 200:
                data = response.json()
                for result in data.get('results', []):
                    alternatives = result.get('alternatives', [])
                    if alternatives:
                        transcript = alternatives[0].get('transcript', '').strip()
                        if transcript:
                            return _build_transcript_response(transcript, 'google_cloud_stt')
        except Exception as exc:
            print(f'Google Cloud Speech API failed: {exc}')

    return jsonify({'error': 'No speech recognized. Please speak into the microphone or type your message.'}), 422


def generate_ai_reply(
    content,
    language='English',
    custom_instructions='',
    image_path=None,
    detection_info=None,
    intent_info=None,
    context_text='',
    enable_search=False,
):
    """Helper to generate multilingual pet care advice from Gemini multimodal models."""
    target_lang = normalize_language_name(language, allow_auto=False)
    clean_content = preprocess_text(content)
    det_info = detection_info or detect_language(clean_content)
    int_info = intent_info or analyze_intent_and_context(clean_content)

    system_instruction = build_multilingual_system_instruction(
        target_language=target_lang,
        detection_info=det_info,
        intent_info=int_info,
        custom_instructions=custom_instructions,
        context_text=context_text,
    )

    active_key = get_gemini_api_key()
    if not active_key:
        return "To use the AI, please add a GOOGLE_API_KEY to your .env file."

    reply_text = _call_gemini_text(
        system_instruction + clean_content,
        image_path=image_path,
        enable_search=enable_search,
    )
    if not reply_text:
        return "I’m ready to help, but I didn’t receive a meaningful reply from the model."

    # Verify target script consistency; if AI drifted to English when non-English requested, translate via NMT
    if target_lang != 'English' and _needs_script_enforcement(reply_text, target_lang):
        tr = run_translation(reply_text, target_lang=target_lang, source_lang='Auto', protect_entities=True)
        if not tr.get('fallback_used') and tr.get('translated_text'):
            return tr['translated_text']

    return reply_text


@app.route('/api/chat', methods=['POST'])
def chat():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
        
    session_id = request.form.get('session_id')
    content = request.form.get('content', '')
    
    if not session_id:
        return jsonify({'error': 'Session ID is required'}), 400
        
    chat_session = ChatSession.query.get(session_id)
    if not chat_session or chat_session.user_id != session['user_id']:
        return jsonify({'error': 'Session not found or unauthorized'}), 404

    # Support multiple image uploads (fields named 'image')
    uploaded_files = request.files.getlist('image') if hasattr(request.files, 'getlist') else ([request.files.get('image')] if request.files.get('image') else [])
    # Gather captions sent as repeated 'image_caption' fields
    captions_list = request.form.getlist('image_caption') if request.form else []

    # Validate files before saving
    allowed_exts = {'jpg', 'jpeg', 'png', 'webp'}
    max_bytes = app.config.get('MAX_IMAGE_BYTES', 5 * 1024 * 1024)
    for f in uploaded_files:
        if not f or not getattr(f, 'filename', None):
            continue
        filename = secure_filename(f.filename)
        if '.' not in filename:
            return jsonify({'error': 'File missing extension'}), 400
        ext = filename.rsplit('.', 1)[1].lower()
        if ext not in allowed_exts:
            return jsonify({'error': f'Invalid file type: {ext}. Allowed: jpg,jpeg,png,webp'}), 400
        # check size (seek to end)
        try:
            f.stream.seek(0, os.SEEK_END)
            size = f.stream.tell()
            f.stream.seek(0)
        except Exception:
            # fallback: attempt reading content length
            size = 0
        if size and size > max_bytes:
            return jsonify({'error': f'File too large: {round(size/1024/1024,2)}MB. Max {app.config.get("MAX_IMAGE_MB") }MB'}), 400
    image_path = None
    image_caption = request.form.get('image_caption')
    saved_paths = []
    if uploaded_files:
        for image_file in uploaded_files:
            if not image_file or image_file.filename == '':
                continue
            filename = secure_filename(image_file.filename)
            unique_filename = f"{secrets.token_hex(8)}_{filename}"
            file_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
            image_file.save(file_path)
            saved_paths.append(f"static/uploads/{unique_filename}")
        if saved_paths:
            image_path = saved_paths[0]
            # Attach per-image captions if provided; align lengths
            image_captions_to_store = []
            try:
                if captions_list and len(captions_list) == len(saved_paths):
                    image_captions_to_store = captions_list
                elif captions_list and len(captions_list) == 1:
                    image_captions_to_store = [captions_list[0] for _ in saved_paths]
                else:
                    image_captions_to_store = ['' for _ in saved_paths]
            except Exception:
                image_captions_to_store = ['' for _ in saved_paths]
        
    # Fetch prior messages for semantic/context understanding before saving current turn
    prior_messages = Message.query.filter_by(session_id=chat_session.id).order_by(Message.created_at.asc()).all()
    context_text = build_context_window(prior_messages, max_turns=6)

    # Full Multilingual NLP Pipeline: Preprocess -> Tokenize -> Detect -> Intent
    current_user = _get_current_user()
    selected_mode = resolve_user_language(request.form.get('language'), current_user)
    custom_instructions = request.form.get('custom_instructions', '')

    clean_content = preprocess_text(content)
    token_info = tokenize_text(clean_content)
    ai_lid_fn = (lambda p: _call_gemini_text(p, enable_search=False)) if get_gemini_api_key() else None
    detection_info = detect_language(
        clean_content,
        use_ai_refiner=(selected_mode == 'Auto' and bool(ai_lid_fn)),
        ai_callable=ai_lid_fn,
    )
    intent_info = analyze_intent_and_context(clean_content, recent_messages=prior_messages)

    # Manual override wins; Auto Detect responds in the user's detected language
    if selected_mode == 'Auto':
        target_language = detection_info.get('language', 'English')
    else:
        target_language = selected_mode

    # Save user message (persist legacy single-image fields, multi-image JSON, and language metadata)
    user_msg = Message(
        session_id=chat_session.id,
        role='user',
        content=content,
        image_path=image_path,
        image_caption=image_caption,
        language=target_language,
        detected_language=detection_info.get('language', 'English'),
    )
    if saved_paths:
        try:
            user_msg.image_paths = json.dumps(saved_paths, ensure_ascii=False)
            user_msg.image_captions = json.dumps(image_captions_to_store, ensure_ascii=False)
        except Exception:
            pass
    db.session.add(user_msg)
    
    # Update session title if it's the first message
    if chat_session.title == "New Conversation" and content:
        chat_session.title = content[:30] + "..." if len(content) > 30 else content

    db.session.commit()

    language = target_language
    nlp_metadata = {
        'selected_mode': selected_mode,
        'detected_language': detection_info.get('language', 'English'),
        'detected_code': detection_info.get('code', 'en'),
        'detection_confidence': detection_info.get('confidence', 0.0),
        'detection_method': detection_info.get('method', ''),
        'is_mixed': detection_info.get('is_mixed', False),
        'is_romanized': detection_info.get('is_romanized', False),
        'response_language': target_language,
        'primary_intent': intent_info.get('primary_intent', 'general_care'),
        'urgency': intent_info.get('urgency', 'low'),
        'token_count': token_info.get('token_count', 0),
    }
    
    # Check if this is an image generation request (via button, modal, or natural language intent)
    is_image_req = request.form.get('is_image_request', '').lower() in ('1', 'true', 'yes')
    intent_detected, extracted_prompt = detect_image_intent(content)
    is_gen_image = (is_image_req or intent_detected) and not saved_paths

    if is_gen_image:
        image_prompt = extracted_prompt if (intent_detected and extracted_prompt) else (content or "cute pet")
        style = request.form.get('style', 'photorealistic')
        model_image_path = None
        model_thumb_path = None
        model_caption = image_prompt
        try:
            gen_res = generate_pet_image(
                prompt=image_prompt,
                style=style,
                upload_folder=app.config['UPLOAD_FOLDER'],
                api_key=get_gemini_api_key()
            )
            model_image_path = gen_res['image_path']
            model_thumb_path = gen_res['thumb_path']
            model_caption = gen_res['prompt']
        except Exception as gen_err:
            print(f"Error generating pet image: {gen_err}")

        # Generate a warm, expert companion response
        try:
            companion_prompt = (
                f"The user requested to generate an image: '{image_prompt}'. "
                f"An AI image has just been successfully generated and shown to them. "
                f"Provide a warm, friendly, concise expert petcare response in {language} (about 2-3 sentences), "
                f"sharing an interesting breed fact, petcare tip, or observation about this animal. "
                f"Do NOT say you cannot generate images, because the image is already created and attached right here."
            )
            response_content = generate_ai_reply(
                content=companion_prompt,
                language=language,
                custom_instructions=custom_instructions
            )
        except Exception:
            response_content = f"Here is your AI-generated pet image of **{image_prompt}**! 🐾\n\n*Created using PawSense AI Pet Studio. You can download this image or view it anytime in your My Generated Images gallery.*"

        model_msg = Message(
            session_id=chat_session.id,
            role='model',
            content=response_content,
            image_path=model_image_path,
            image_caption=model_caption,
            language=target_language,
            detected_language=detection_info.get('language', 'English'),
        )
        db.session.add(model_msg)
        db.session.commit()

        return jsonify({
            'user_message': {
                'id': user_msg.id,
                'role': user_msg.role,
                'content': user_msg.content,
                'image_path': user_msg.image_path,
                'language': user_msg.language,
                'detected_language': user_msg.detected_language,
                'created_at': user_msg.created_at.isoformat()
            },
            'model_message': {
                'id': model_msg.id,
                'role': model_msg.role,
                'content': model_msg.content,
                'created_at': model_msg.created_at.isoformat(),
                'image_data': None,
                'image_path': model_image_path,
                'thumb_path': model_thumb_path,
                'image_caption': model_caption,
                'is_generated_image': True,
                'language': model_msg.language,
                'detected_language': model_msg.detected_language,
            },
            'nlp_metadata': nlp_metadata,
        })

    # Check if this is a nearby veterinary hospital search intent (multilingual NLP)
    is_vet_req, vet_location_query = detect_vet_search_intent(content)
    if is_vet_req and not saved_paths:
        base_msg = (
            f"Searching for real veterinary hospitals near **{vet_location_query}**…"
            if vet_location_query
            else "Searching for real nearby veterinary hospitals using your current location…"
        )
        if target_language != 'English':
            tr_vet = run_translation(base_msg, target_language, source_lang='English')
            base_msg = tr_vet['translated_text']
        model_msg = Message(
            session_id=chat_session.id,
            role='model',
            content=base_msg,
            language=target_language,
            detected_language=detection_info.get('language', 'English'),
        )
        db.session.add(model_msg)
        db.session.commit()
        return jsonify({
            'action': 'find_nearby_vets',
            'location_query': vet_location_query,
            'user_message': {
                'id': user_msg.id,
                'role': user_msg.role,
                'content': user_msg.content,
                'image_path': user_msg.image_path,
                'language': user_msg.language,
                'detected_language': user_msg.detected_language,
                'created_at': user_msg.created_at.isoformat()
            },
            'model_message': {
                'id': model_msg.id,
                'role': model_msg.role,
                'content': model_msg.content,
                'created_at': model_msg.created_at.isoformat(),
                'language': model_msg.language,
                'detected_language': model_msg.detected_language,
            },
            'nlp_metadata': nlp_metadata,
        })

    # Check if this is a PDF generation/export request (via slash command or natural language intent)
    is_pdf_intent = detect_pdf_intent(content)
    is_pdf_req = request.form.get('is_pdf_request', '').lower() in ('1', 'true', 'yes') or is_pdf_intent

    if is_pdf_req:
        pdf_url = f"/api/sessions/{chat_session.id}/export_pdf"
        session_title_display = chat_session.title if chat_session.title and chat_session.title != "New Conversation" else "PawSense Clinical Consultation"
        safe_title = re.sub(r'[^\w\s-]', '', session_title_display).strip().replace(' ', '_')[:30] or "PawSense_Report"
        filename_display = f"{safe_title}.pdf"

        # Check if there was an earlier model message in this session
        prior_model_msgs = [m for m in chat_session.messages if m.role == 'model' and m.id != user_msg.id]
        latest_model_msg = prior_model_msgs[-1] if prior_model_msgs else None
        single_msg_pdf_url = f"/api/message/report_pdf/{latest_model_msg.id}" if latest_model_msg else None

        response_content = (
            f"I have converted your consultation into a clinical veterinary PDF report! 🐾\n\n"
            f"You can view and download your official document directly below:\n\n"
            f'<div class="pdf-chat-card">\n'
            f'    <div class="pdf-chat-card-icon"><i class="fas fa-file-pdf"></i></div>\n'
            f'    <div class="pdf-chat-card-details">\n'
            f'        <div class="pdf-card-title">{filename_display}</div>\n'
            f'        <div class="pdf-card-subtitle">Official PawSense Clinical Veterinary Summary • Ready for Clinic Handover</div>\n'
            f'    </div>\n'
            f'    <a href="{pdf_url}" target="_blank" class="pdf-card-dl-btn" download="{filename_display}">\n'
            f'        <i class="fas fa-download"></i> Download PDF\n'
            f'    </a>\n'
            f'</div>\n\n'
            f"📄 **[Click here to directly download: {filename_display}]({pdf_url})**\n\n"
        )
        if single_msg_pdf_url:
            response_content += f"🩺 *Want just the latest triage sheet? [Download 1-Page Summary PDF]({single_msg_pdf_url})*\n\n"

        response_content += (
            f"💡 *Tip: You can also click the **PDF** button below any message bubble or the **PDF icon** in the top chat header to export an updated copy anytime.*"
        )

        # Translate narrative around the protected PDF HTML card when user selected another language
        if target_language != 'English':
            tr_pdf = run_translation(response_content, target_lang=target_language, source_lang='English', protect_entities=True)
            if not tr_pdf.get('fallback_used') and tr_pdf.get('translated_text'):
                response_content = tr_pdf['translated_text']

        model_msg = Message(
            session_id=chat_session.id,
            role='model',
            content=response_content,
            language=target_language,
            detected_language=detection_info.get('language', 'English'),
        )
        db.session.add(model_msg)
        db.session.commit()

        return jsonify({
            'user_message': {
                'id': user_msg.id,
                'role': user_msg.role,
                'content': user_msg.content,
                'image_path': user_msg.image_path,
                'language': user_msg.language,
                'detected_language': user_msg.detected_language,
                'created_at': user_msg.created_at.isoformat()
            },
            'model_message': {
                'id': model_msg.id,
                'role': model_msg.role,
                'content': model_msg.content,
                'created_at': model_msg.created_at.isoformat(),
                'image_data': None,
                'image_path': None,
                'thumb_path': None,
                'image_caption': None,
                'pdf_url': pdf_url,
                'language': model_msg.language,
                'detected_language': model_msg.detected_language,
            },
            'nlp_metadata': nlp_metadata,
        })

    # Generate response with Gemini using full multilingual NLP context
    response_content = ""
    try:
        response_content = generate_ai_reply(
            content=content,
            language=language,
            custom_instructions=custom_instructions,
            image_path=image_path,
            detection_info=detection_info,
            intent_info=intent_info,
            context_text=context_text,
        )
    except Exception as e:
        print(f"Error generating response: {e}")
        err_str = str(e)
        if "leaked" in err_str.lower():
            response_content = "⚠️ Google API Error: Your API key was reported as leaked/revoked by Google. Please generate a fresh key from Google AI Studio (https://aistudio.google.com/app/apikey) and update your .env file."
        elif "API_KEY_INVALID" in err_str:
            response_content = "⚠️ Google API Error: The GOOGLE_API_KEY in your .env file is invalid. Please verify it at https://aistudio.google.com/app/apikey."
        else:
            try:
                available_models = [m.name for m in genai.list_models() if 'generateContent' in m.supported_generation_methods]
                response_content = f"API Error: {str(e)}\n\nAvailable models: {', '.join(available_models)}"
            except Exception:
                response_content = f"I'm sorry, I encountered an error: {str(e)}"

    # Save model message with language metadata
    model_msg = Message(
        session_id=chat_session.id,
        role='model',
        content=response_content,
        language=target_language,
        detected_language=detection_info.get('language', 'English'),
    )
    db.session.add(model_msg)
    db.session.commit()

    # Attempt to parse structured JSON from the model's text and persist it
    parsed_structured = None
    try:
        if response_content:
            try:
                parsed_structured = json.loads(response_content)
            except Exception:
                # try to extract first JSON object in text
                try:
                    start = response_content.find('{')
                    end = response_content.rfind('}')
                    if start != -1 and end != -1 and end > start:
                        parsed_structured = json.loads(response_content[start:end+1])
                except Exception:
                    parsed_structured = None
        if parsed_structured:
            try:
                model_msg.structured = json.dumps(parsed_structured, ensure_ascii=False)
                db.session.commit()
            except Exception:
                db.session.rollback()
    except Exception:
        parsed_structured = None

    # If this was a diet-related query, generate a simple image (SVG data URL) to show as illustration
    model_image_data = None
    model_image_path = None
    model_thumb_path = None
    try:
        if 'diet' in (content or '').lower() or 'diet' in (response_content or '').lower() or 'feeding' in (content or '').lower():
            # Generate a plate-style SVG that visualizes a balanced meal and includes a brief summary
            model_image_data, svg_text = generate_plate_svg(response_content or 'Balanced diet', title='Diet Plan')
            # Save SVG to uploads so it can be shared/downloaded
            try:
                gen_name = f"generated_{secrets.token_hex(8)}.svg"
                gen_path = os.path.join(app.config['UPLOAD_FOLDER'], gen_name)
                with open(gen_path, 'w', encoding='utf-8') as gf:
                    gf.write(svg_text)
                # Try to rasterize to PNG for wider compatibility
                try:
                    import cairosvg
                    png_name = gen_name.replace('.svg', '.png')
                    png_path = os.path.join(app.config['UPLOAD_FOLDER'], png_name)
                    cairosvg.svg2png(bytestring=svg_text.encode('utf-8'), write_to=png_path)
                    model_image_path = f"protected_uploads/{png_name}"
                    # create a thumbnail WebP for faster previews
                    try:
                        from PIL import Image
                        thumb_name = png_name.replace('.png', '_thumb.webp')
                        thumb_path = os.path.join(app.config['UPLOAD_FOLDER'], thumb_name)
                        im = Image.open(png_path)
                        im.thumbnail((480, 480))
                        im.save(thumb_path, format='WEBP', quality=75)
                        model_thumb_path = f"protected_uploads/{thumb_name}"
                    except Exception:
                        model_thumb_path = None
                    # persist ownership to the model message if available
                    try:
                        model_msg.image_path = model_image_path
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                except Exception:
                    # Fallback to SVG if rasterization fails
                    model_image_path = f"protected_uploads/{gen_name}"
                    model_thumb_path = None
                    try:
                        model_msg.image_path = model_image_path
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
            except Exception:
                model_image_path = None
    except Exception:
        model_image_data = None
        model_image_path = None

    return jsonify({
        'user_message': {
            'id': user_msg.id,
            'role': user_msg.role,
            'content': user_msg.content,
            'image_path': user_msg.image_path,
            'language': user_msg.language,
            'detected_language': user_msg.detected_language,
            'created_at': user_msg.created_at.isoformat()
        },
        'model_message': {
            'id': model_msg.id,
            'role': model_msg.role,
            'content': model_msg.content,
            'created_at': model_msg.created_at.isoformat(),
            'image_data': model_image_data,
            'image_path': model_image_path,
            'thumb_path': model_thumb_path,
            'language': model_msg.language,
            'detected_language': model_msg.detected_language,
        },
        'nlp_metadata': nlp_metadata,
    })


@app.route('/api/messages/<int:message_id>', methods=['PUT', 'PATCH'])
def edit_message(message_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    msg = Message.query.get(message_id)
    if not msg:
        return jsonify({'error': 'Message not found'}), 404

    chat_session = ChatSession.query.get(msg.session_id)
    if not chat_session or chat_session.user_id != session['user_id']:
        return jsonify({'error': 'Unauthorized'}), 401

    if msg.role != 'user':
        return jsonify({'error': 'Only user messages can be edited'}), 400

    data = request.get_json(silent=True) or request.form
    new_content = (data.get('content') or '').strip()
    if not new_content:
        return jsonify({'error': 'Message content cannot be empty'}), 400

    resubmit = bool(data.get('resubmit', False))
    current_user = _get_current_user()
    selected_mode = resolve_user_language(data.get('language'), current_user)
    custom_instructions = data.get('custom_instructions', '')

    det = detect_language(new_content)
    language = det['language'] if selected_mode == 'Auto' else selected_mode

    msg.content = new_content
    msg.detected_language = det['language']
    msg.language = language
    db.session.commit()

    model_data = None
    if resubmit:
        try:
            new_reply = generate_ai_reply(
                new_content,
                language=language,
                custom_instructions=custom_instructions,
                image_path=msg.image_path,
                detection_info=det,
            )
        except Exception as e:
            new_reply = f"I'm sorry, I encountered an error: {str(e)}"

        # Find the model message immediately following this user message
        model_msg = Message.query.filter(
            Message.session_id == msg.session_id,
            Message.id > msg.id,
            Message.role == 'model'
        ).order_by(Message.id.asc()).first()

        if model_msg:
            model_msg.content = new_reply
            model_msg.language = language
            model_msg.detected_language = det['language']
            db.session.commit()
        else:
            model_msg = Message(
                session_id=msg.session_id,
                role='model',
                content=new_reply,
                language=language,
                detected_language=det['language'],
            )
            db.session.add(model_msg)
            db.session.commit()

        model_data = {
            'id': model_msg.id,
            'role': 'model',
            'content': model_msg.content,
            'language': model_msg.language,
            'detected_language': model_msg.detected_language,
            'created_at': model_msg.created_at.isoformat()
        }

    return jsonify({
        'success': True,
        'message': {
            'id': msg.id,
            'role': 'user',
            'content': msg.content,
            'created_at': msg.created_at.isoformat()
        },
        'model_message': model_data
    })


@app.route('/api/generate-image', methods=['POST'])
def api_generate_image():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    data = request.get_json(silent=True) or request.form
    session_id = data.get('session_id')
    prompt = (data.get('prompt') or '').strip()
    style = data.get('style', 'photorealistic')
    current_user = _get_current_user()
    selected_mode = resolve_user_language(data.get('language'), current_user)
    det = detect_language(prompt)
    language = det['language'] if selected_mode == 'Auto' else selected_mode
    custom_instructions = data.get('custom_instructions', '')

    if not prompt:
        return jsonify({'error': 'Image prompt is required'}), 400

    chat_session = None
    if session_id:
        chat_session = ChatSession.query.get(session_id)
        if not chat_session or chat_session.user_id != session['user_id']:
            chat_session = None
    if not chat_session:
        title = prompt[:27] + '...' if len(prompt) > 27 else prompt
        chat_session = ChatSession(user_id=session['user_id'], title=f"🎨 {title}")
        db.session.add(chat_session)
        db.session.commit()

    # Save user message
    user_msg = Message(session_id=chat_session.id, role='user', content=f"Generate image: {prompt}")
    db.session.add(user_msg)
    db.session.commit()

    # Generate image
    try:
        gen_res = generate_pet_image(
            prompt=prompt,
            style=style,
            upload_folder=app.config['UPLOAD_FOLDER'],
            api_key=get_gemini_api_key()
        )
        model_image_path = gen_res['image_path']
        model_thumb_path = gen_res['thumb_path']
        model_caption = gen_res['prompt']
    except Exception as e:
        print(f"Failed to generate image: {e}")
        return jsonify({'error': f"Failed to generate image: {str(e)}"}), 500

    # Generate companion response
    try:
        companion_prompt = (
            f"The user requested to generate an image: '{prompt}'. "
            f"An AI image has just been successfully generated. "
            f"Provide a warm, friendly, concise expert petcare response in {language} (2-3 sentences), "
            f"sharing an interesting breed fact or petcare tip about this subject. "
            f"Do not say you cannot make images."
        )
        response_content = generate_ai_reply(content=companion_prompt, language=language, custom_instructions=custom_instructions)
    except Exception:
        response_content = f"Here is your AI-generated pet image of **{prompt}**! 🐾\n\n*Created with PawSense AI Pet Studio. You can download it or view it in your My Generated Images gallery.*"

    model_msg = Message(
        session_id=chat_session.id,
        role='model',
        content=response_content,
        image_path=model_image_path,
        image_caption=model_caption
    )
    db.session.add(model_msg)
    db.session.commit()

    return jsonify({
        'session_id': chat_session.id,
        'user_message': {
            'id': user_msg.id,
            'role': user_msg.role,
            'content': user_msg.content,
            'image_path': user_msg.image_path,
            'created_at': user_msg.created_at.isoformat()
        },
        'model_message': {
            'id': model_msg.id,
            'role': model_msg.role,
            'content': model_msg.content,
            'created_at': model_msg.created_at.isoformat(),
            'image_path': model_image_path,
            'thumb_path': model_thumb_path,
            'image_caption': model_caption,
            'is_generated_image': True
        }
    })


@app.route('/protected_uploads/<path:filename>')
def protected_uploads(filename):
    # Serve generated uploads only to authenticated users and owners
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    # Lookup the message that owns this generated file
    expected = f"protected_uploads/{filename}"
    owner_msg = Message.query.filter_by(image_path=expected).first()
    if not owner_msg and '_thumb' in filename:
        base_filename = filename.replace('_thumb.webp', '.png').replace('_thumb.webp', '.svg').replace('_thumb.jpg', '.jpg')
        owner_msg = Message.query.filter_by(image_path=f"protected_uploads/{base_filename}").first()
    if not owner_msg:
        safe_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        if os.path.isfile(safe_path):
            return send_from_directory(app.config['UPLOAD_FOLDER'], filename)
        return abort(404)
    # Verify the requesting user owns the session containing the message
    if owner_msg.session.user_id != session.get('user_id'):
        return jsonify({'error': 'Forbidden'}), 403
    safe_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    if not os.path.isfile(safe_path):
        return abort(404)
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)


@app.route('/api/my-images')
def api_my_images():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    uid = session.get('user_id')
    images = []
    try:
        msgs = Message.query.join(ChatSession).filter(ChatSession.user_id == uid, Message.image_path != None).order_by(Message.created_at.desc()).all()
        for m in msgs:
            # image_path stored as protected_uploads/<name>
            ip = m.image_path
            if not ip:
                continue
            fname = ip.split('/')[-1]
            # derive thumb name for png files
            thumb = None
            if fname.lower().endswith('.png'):
                tname = fname.replace('.png', '_thumb.webp')
                if os.path.isfile(os.path.join(app.config['UPLOAD_FOLDER'], tname)):
                    thumb = f"protected_uploads/{tname}"
            # also include additional image paths if present
            multi = []
            try:
                if getattr(m, 'image_paths', None):
                    multi = json.loads(m.image_paths)
            except Exception:
                multi = []
            images.append({
                'message_id': m.id,
                'filename': fname,
                'image_path': m.image_path,
                'thumb_path': thumb,
                'image_caption': getattr(m, 'image_caption', None),
                'image_paths': multi,
                'created_at': m.created_at.isoformat()
            })
    except Exception:
        return jsonify({'error': 'Failed to list images'}), 500
    return jsonify({'images': images})


@app.route('/api/delete-generated', methods=['POST'])
def api_delete_generated():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json() or {}
    fname = data.get('filename')
    msg_id = data.get('message_id')
    if not fname and not msg_id:
        return jsonify({'error': 'filename or message_id required'}), 400
    try:
        if msg_id:
            msg = Message.query.get(msg_id)
        else:
            # find message by filename
            expected = f"protected_uploads/{fname}"
            msg = Message.query.filter_by(image_path=expected).first()
        if not msg:
            return jsonify({'error': 'Not found'}), 404
        if msg.session.user_id != session.get('user_id'):
            return jsonify({'error': 'Forbidden'}), 403
        # delete files: image and possible thumb
        fn = msg.image_path.split('/')[-1]
        candidates = [fn]
        if fn.lower().endswith('.png'):
            candidates.append(fn.replace('.png', '_thumb.webp'))
        if fn.lower().endswith('.svg'):
            # maybe a png sibling exists
            png = fn.replace('.svg', '.png')
            candidates.append(png)
            candidates.append(png.replace('.png', '_thumb.webp'))
        deleted = []
        for c in candidates:
            p = os.path.join(app.config['UPLOAD_FOLDER'], c)
            if os.path.isfile(p):
                try:
                    # move to archive folder instead of permanent delete
                    target = os.path.join(app.config['ARCHIVE_FOLDER'], c)
                    os.replace(p, target)
                    deleted.append(c)
                except Exception:
                    pass
        # mark message archived and store archive path
        try:
            msg.archived = True
            msg.archive_path = f"archives/{deleted[0]}" if deleted else None
            msg.image_path = None
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({'archived': deleted})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': 'Failed to delete', 'detail': str(e)}), 500


@app.route('/api/restore-generated', methods=['POST'])
def api_restore_generated():
        if 'user_id' not in session:
            return jsonify({'error': 'Unauthorized'}), 401
        data = request.get_json() or {}
        fname = data.get('filename')
        msg_id = data.get('message_id')
        if not fname and not msg_id:
            return jsonify({'error': 'filename or message_id required'}), 400
        try:
            if msg_id:
                msg = Message.query.get(msg_id)
            else:
                expected = f"archives/{fname}"
                msg = Message.query.filter_by(archive_path=expected).first()
            if not msg:
                return jsonify({'error': 'Not found'}), 404
            if msg.session.user_id != session.get('user_id'):
                return jsonify({'error': 'Forbidden'}), 403
            # move back files from archive
            a_fn = msg.archive_path.split('/')[-1] if msg.archive_path else None
            if not a_fn:
                return jsonify({'error':'No archive path'}), 400
            archived_full = os.path.join(app.config['ARCHIVE_FOLDER'], a_fn)
            restored = []
            if os.path.isfile(archived_full):
                target = os.path.join(app.config['UPLOAD_FOLDER'], a_fn)
                os.replace(archived_full, target)
                restored.append(a_fn)
            if restored:
                msg.archived = False
                msg.archive_path = None
                msg.image_path = f"protected_uploads/{restored[0]}"
                db.session.commit()
                return jsonify({'restored': restored})
            return jsonify({'error': 'Nothing restored'}), 400
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': 'Failed to restore', 'detail': str(e)}), 500


@app.route('/api/sessions/<int:session_id>/export_pdf', methods=['GET'])
def export_session_pdf(session_id):
        if 'user_id' not in session:
            return jsonify({'error': 'Unauthorized'}), 401
        
        chat_session = ChatSession.query.get(session_id)
        if not chat_session or chat_session.user_id != session['user_id']:
            return jsonify({'error': 'Session not found or unauthorized'}), 404
            
        user = User.query.get(session['user_id'])
        
        try:
            pdf_buffer = generate_session_pdf(chat_session, user, app.config['UPLOAD_FOLDER'])
            safe_title = re.sub(r'[^a-zA-Z0-9_\-]', '_', chat_session.title or 'consultation')[:25]
            filename = f"pawsense_consultation_{chat_session.id}_{safe_title}.pdf"
            return send_file(
                pdf_buffer,
                mimetype='application/pdf',
                as_attachment=True,
                download_name=filename
            )
        except Exception as e:
            print(f"Error compiling session PDF: {e}")
            return jsonify({'error': 'Failed to compile PDF report', 'detail': str(e)}), 500

@app.route('/api/message/report_pdf/<int:message_id>')
def message_report_pdf(message_id):
        if 'user_id' not in session:
            return jsonify({'error': 'Unauthorized'}), 401
        msg = Message.query.get(message_id)
        if not msg:
            return jsonify({'error':'Not found'}), 404
        if msg.session.user_id != session.get('user_id'):
            return jsonify({'error':'Forbidden'}), 403

        user = User.query.get(session['user_id'])
        try:
            bio = generate_single_message_pdf(msg, user, app.config['UPLOAD_FOLDER'])
            return send_file(bio, mimetype='application/pdf', as_attachment=True, download_name=f'pawsense-diagnostic-report-{message_id}.pdf')
        except Exception as e:
            print(f"Error compiling message PDF: {e}")
            return jsonify({'error':'Failed to generate PDF', 'detail': str(e)}), 500


def cleanup_generated_files():
    """Remove generated_ files older than retention and clear DB references."""
    folder = app.config['UPLOAD_FOLDER']
    retention_seconds = app.config['GENERATED_RETENTION_DAYS'] * 24 * 3600
    now = time.time()
    deleted = []
    if not CAN_PDF:
        return jsonify({'error': 'PDF generation dependency not installed (reportlab)'}), 501
    try:
        for fn in os.listdir(folder):
            if not fn.startswith('generated_'):
                continue
            path = os.path.join(folder, fn)
            try:
                mtime = os.path.getmtime(path)
                if now - mtime > retention_seconds:
                    try:
                        os.remove(path)
                        deleted.append(fn)
                        # clear any Message.image_path referencing this file
                        try:
                            expected = f"protected_uploads/{fn}"
                            msg = Message.query.filter_by(image_path=expected).first()
                            if msg:
                                msg.image_path = None
                                db.session.commit()
                        except Exception:
                            db.session.rollback()
                    except Exception:
                        pass
            except Exception:
                continue
    except Exception:
        pass
    # Also clean archived files older than archive retention
    archive_deleted = []
    try:
        a_folder = app.config['ARCHIVE_FOLDER']
        a_retention = app.config['ARCHIVE_RETENTION_DAYS'] * 24 * 3600
        for af in os.listdir(a_folder):
            if not af.startswith('generated_'):
                continue
            a_path = os.path.join(a_folder, af)
            try:
                mtime = os.path.getmtime(a_path)
                if now - mtime > a_retention:
                    try:
                        os.remove(a_path)
                        archive_deleted.append(af)
                        # clear any Message.archive_path referencing this file
                        try:
                            expected = f"archives/{af}"
                            msg = Message.query.filter_by(archive_path=expected).first()
                            if msg:
                                msg.archive_path = None
                                msg.archived = False
                                db.session.commit()
                        except Exception:
                            db.session.rollback()
                    except Exception:
                        pass
            except Exception:
                continue
    except Exception:
        pass

    return {'deleted': deleted, 'archive_deleted': archive_deleted}


def _cleanup_worker():
    interval = app.config['CLEANUP_INTERVAL_HOURS'] * 3600
    while True:
        try:
            result = cleanup_generated_files()
            if isinstance(result, dict):
                if result.get('deleted'):
                    print(f"[cleanup] removed uploads: {result.get('deleted')}")
                if result.get('archive_deleted'):
                    print(f"[cleanup] removed archives: {result.get('archive_deleted')}")
            else:
                if result:
                    print(f"[cleanup] removed: {result}")
        except Exception as e:
            print("[cleanup] error:", e)
        time.sleep(interval)


@app.route('/admin/cleanup', methods=['POST'])
def admin_cleanup():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    # Restrict manual cleanup to the first user (admin) to avoid abuse
    if session.get('user_id') != 1:
        return jsonify({'error': 'Forbidden'}), 403
    deleted = cleanup_generated_files()
    return jsonify({'deleted': deleted})
 
@app.route('/api/scan', methods=['POST'])
def scan():
    """Accept an image and optional lat/lon and return a simple scan result and nearby hospitals."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    image_file = request.files.get('image')
    if not image_file or image_file.filename == '':
        return jsonify({'error': 'Image file is required'}), 400

    filename = secure_filename(image_file.filename)
    unique_filename = f"{secrets.token_hex(8)}_{filename}"
    file_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
    image_file.save(file_path)
    image_path = f"static/uploads/{unique_filename}"

    current_user = _get_current_user()
    selected_mode = resolve_user_language(request.form.get('language'), current_user)
    user_note = (request.form.get('note') or request.form.get('content') or '').strip()
    if selected_mode == 'Auto':
        target_language = detect_language(user_note)['language'] if user_note else 'English'
    else:
        target_language = selected_mode
    tgt_meta = get_language_meta(target_language)

    scan_text = "Image received."
    scan_analysis = None
    disclaimer_en = "These visual observations are assistive screening suggestions only and NOT a confirmed medical diagnosis. Please consult a licensed veterinarian."
    try:
        from PIL import Image
        img = Image.open(os.path.join(app.root_path, image_path))
        w, h = img.size
        scan_text = f"Image received ({w}x{h})."
        # Try AI analysis if key is available
        active_key = get_gemini_api_key()
        if active_key:
            try:
                lang_instr = (
                    f"Write all human-readable string values (observation label, description, recommended_action, tags, disclaimer) "
                    f"in {target_language} ({tgt_meta['native_name']} script). Keep JSON keys strictly in English. "
                    f"Preserve exact medication names, vaccine codes, and numerical values.\n"
                    if target_language != 'English'
                    else "Write all values in clear English.\n"
                )
                system_instruction = (
                    "You are Pawsense, an expert veterinary assistant. Analyze the attached pet image "
                    "and provide a structured JSON object with these fields:\n"
                    "- observations: an array of objects {label, confidence (0-1), description}\n"
                    "- severity: one of [low, medium, high, urgent]\n"
                    "- recommended_action: short guidance (one sentence)\n"
                    "- confidence_overall: a number 0-1\n"
                    "- tags: array of short keywords\n"
                    "- disclaimer: clear note that these visual observations are NOT a confirmed medical diagnosis\n"
                    f"{lang_instr}"
                    "Do NOT present observations as confirmed medical diagnoses. "
                    "Output ONLY valid JSON. If uncertain, make conservative suggestions and set lower confidence values."
                )

                prompt_parts = [system_instruction, img]
                for m_name in ["gemini-2.5-flash", "gemini-flash-latest", "gemini-2.5-flash-lite", "gemini-2.5-pro"]:
                    try:
                        model = genai.GenerativeModel(m_name)
                        response = model.generate_content(prompt_parts)
                        scan_text = response.text
                        break
                    except Exception as m_err:
                        if "leaked" in str(m_err).lower() or "PERMISSION_DENIED" in str(m_err):
                            raise m_err
                        continue

                # Attempt to parse JSON from the model output
                try:
                    scan_analysis = json.loads(scan_text)
                except Exception:
                    try:
                        start = scan_text.find('{')
                        end = scan_text.rfind('}')
                        if start != -1 and end != -1 and end > start:
                            scan_analysis = json.loads(scan_text[start:end+1])
                    except Exception:
                        scan_analysis = None

                # Ensure safety disclaimer is present in target language
                if isinstance(scan_analysis, dict):
                    if not scan_analysis.get('disclaimer'):
                        if target_language != 'English':
                            tr_disc = run_translation(disclaimer_en, target_language, source_lang='English')
                            scan_analysis['disclaimer'] = tr_disc['translated_text']
                        else:
                            scan_analysis['disclaimer'] = disclaimer_en
                    scan_analysis['language'] = target_language
            except Exception:
                scan_analysis = None
    except Exception as e:
        scan_text = f"Error processing image: {e}"

    lat = request.form.get('lat')
    lon = request.form.get('lon')
    hospitals = []
    if lat and lon:
        hospitals = get_nearby_hospitals(lat, lon)

    guidance_en = (
        "Contact the nearest veterinary clinic immediately for an in-person exam. "
        "Keep your pet calm, hydrated (if able to swallow safely), and avoid giving human medications."
    )
    guidance = guidance_en
    if hospitals and target_language != 'English':
        tr_g = run_translation(guidance_en, target_language, source_lang='English')
        guidance = tr_g['translated_text']

    # Save a JSON report for this scan so clients can request PDF/JSON later
    report = {
        'title': f'PawSense Scan Report - {unique_filename}',
        'image_path': image_path,
        'language': target_language,
        'scan_result': scan_text,
        'scan_analysis': scan_analysis,
        'nearby_hospitals': hospitals,
        'guidance': guidance,
        'disclaimer': (scan_analysis.get('disclaimer') if isinstance(scan_analysis, dict) else disclaimer_en),
    }
    try:
        report_filename = f"{unique_filename}.json"
        report_path = os.path.join(app.config['REPORT_FOLDER'], report_filename)
        with open(report_path, 'w', encoding='utf-8') as rf:
            json.dump(report, rf, ensure_ascii=False, indent=2)
    except Exception:
        pass

    return jsonify({
        'scan_result': scan_text,
        'scan_analysis': scan_analysis,
        'image_path': image_path,
        'nearby_hospitals': hospitals,
        'language': target_language,
        'guidance': guidance,
        'disclaimer': report['disclaimer'],
    })


@app.route('/api/nearby-vets', methods=['GET', 'POST'])
def api_nearby_vets():
    """Return real nearby veterinary clinics using GPS coords, manual city/area/PIN code, or IP fallback.
    Searches progressively within 5 km -> 10 km -> 20 km and sorts by Haversine distance.
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    payload = request.get_json(silent=True) or {}
    lat = request.args.get('lat') or payload.get('lat') or request.form.get('lat')
    lon = request.args.get('lon') or payload.get('lon') or request.form.get('lon')
    manual_query = (
        request.args.get('location')
        or request.args.get('query')
        or request.args.get('pincode')
        or request.args.get('city')
        or payload.get('location')
        or payload.get('query')
        or request.form.get('location')
        or ''
    ).strip()
    use_ip = str(request.args.get('use_ip') or payload.get('use_ip') or '').lower() in ('1', 'true', 'yes')

    location_source = 'gps'
    location_label = None

    # 1. Manual city / area / PIN code geocoding
    if (not lat or not lon) and manual_query:
        g_lat, g_lon, g_label = geocode_location(manual_query)
        if g_lat is None or g_lon is None:
            return jsonify({
                'error': f'Could not find location "{manual_query}". Please enter a valid city, area, or PIN code.',
                'needs_manual_location': True,
                'nearby_hospitals': [],
            }), 404
        lat, lon = g_lat, g_lon
        location_source = 'manual'
        location_label = g_label

    # 2. Optional IP geolocation fallback (only when explicitly requested or neither GPS nor manual query sent)
    if (not lat or not lon) and (use_ip or not manual_query):
        try:
            forwarded = request.headers.get('X-Forwarded-For')
            client_ip = forwarded.split(',')[0].strip() if forwarded else request.remote_addr
            endpoint = f"http://ip-api.com/json/{client_ip}" if (client_ip and client_ip not in ('127.0.0.1', '::1', 'localhost')) else "http://ip-api.com/json/"
            get_fn = getattr(requests, 'get', None)
            if callable(get_fn):
                ip_resp = get_fn(endpoint, timeout=4)
                if getattr(ip_resp, 'status_code', 0) == 200:
                    ip_data = ip_resp.json()
                    if ip_data.get('status') == 'success' or ip_data.get('lat'):
                        lat = ip_data.get('lat')
                        lon = ip_data.get('lon')
                        location_source = 'ip'
                        parts = [ip_data.get('city'), ip_data.get('regionName'), ip_data.get('country')]
                        location_label = ', '.join(p for p in parts if p) or None
        except Exception:
            pass

    if lat is None or lon is None or str(lat).strip() == '' or str(lon).strip() == '':
        return jsonify({
            'error': 'Location permission is required or enter your city, area, or PIN code.',
            'needs_manual_location': True,
            'nearby_hospitals': [],
        }), 400

    try:
        lat = float(lat)
        lon = float(lon)
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid coordinates', 'needs_manual_location': True}), 400

    # Progressive radius search: 5 km -> 10 km -> 20 km
    try:
        hospitals, used_radius_km, provider, api_failed = get_nearby_hospitals(
            lat, lon, radii=(5, 10, 20), return_meta=True
        )
    except TypeError:
        hospitals = get_nearby_hospitals(lat, lon)
        used_radius_km = 20
        provider = 'openstreetmap'
        api_failed = False

    current_user = _get_current_user()
    req_lang = request.args.get('language') or payload.get('language') or request.form.get('language')
    selected_mode = resolve_user_language(req_lang, current_user)
    target_language = 'English' if selected_mode == 'Auto' else selected_mode

    # Hospital names, addresses, phone numbers, opening hours, and Google Maps URLs are preserved EXACTLY.
    # Only guidance and emergency instructions are translated into the selected language.
    base_heading = "Nearest Veterinary Hospitals"
    base_emergency = (
        "Emergency Instructions: Call the clinic ahead before traveling, keep your pet warm and calm, "
        "do NOT administer human painkillers, and seek immediate care for bleeding, seizures, poisoning, or breathing difficulty."
    )
    if hospitals:
        loc_note = f" near {location_label}" if location_label else ""
        base_found = (
            f"Found {len(hospitals)} real veterinary clinic(s){loc_note} within {used_radius_km} km, "
            "sorted from nearest to farthest."
        )
    elif api_failed:
        base_found = (
            "Could not reach the veterinary hospital search service right now. "
            "Please check your internet connection, try again, or use the Google Maps link below."
        )
    else:
        base_found = (
            f"No veterinary hospitals were found within 20 km. "
            "Try entering a nearby city, area, or PIN code, or open Google Maps below."
        )

    heading = base_heading
    emergency_instructions = base_emergency
    guidance = base_found

    if target_language != 'English':
        tr_h = run_translation(base_heading, target_language, source_lang='English')
        tr_e = run_translation(base_emergency, target_language, source_lang='English')
        tr_g = run_translation(base_found, target_language, source_lang='English')
        heading = tr_h['translated_text']
        emergency_instructions = tr_e['translated_text']
        guidance = tr_g['translated_text']

    return jsonify({
        'nearby_hospitals': hospitals,
        'lat': lat,
        'lon': lon,
        'location_source': location_source,
        'location_label': location_label,
        'search_radius_km': used_radius_km,
        'provider': provider,
        'api_failed': api_failed,
        'language': target_language,
        'heading': heading,
        'guidance': guidance,
        'emergency_instructions': emergency_instructions,
        'maps_search_url': f"https://www.google.com/maps/search/veterinary+hospital/@{lat},{lon},14z"
    })


@app.route('/api/scan/report', methods=['GET'])
def get_scan_report():
    """Return a JSON or PDF report for a given image filename.
    Query params: image=<filename> (e.g. 9a8b_image.jpg), format=pdf|json (default json)
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    image = request.args.get('image')
    fmt = (request.args.get('format') or 'json').lower()
    if not image:
        return jsonify({'error': 'image filename required'}), 400

    # Expected report JSON path
    report_name = f"{image}.json" if not image.endswith('.json') else image
    report_path = os.path.join(app.config['REPORT_FOLDER'], report_name)
    if not os.path.exists(report_path):
        return jsonify({'error': 'Report not found'}), 404

    if fmt == 'json':
        return send_file(report_path, mimetype='application/json', as_attachment=True, download_name=report_name)

    # Generate a simple PDF if requested
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.pdfgen import canvas
        from reportlab.lib.utils import ImageReader
    except Exception:
        return jsonify({'error': 'PDF generation libraries not installed'}), 501

    # Load JSON
    with open(report_path, 'r', encoding='utf-8') as f:
        report = json.load(f)

    # Create PDF into memory
    from io import BytesIO
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    width, height = letter
    title = report.get('title', 'PawSense Scan Report')
    c.setFont('Helvetica-Bold', 16)
    c.drawString(40, height - 60, title)
    c.setFont('Helvetica', 10)
    y = height - 90
    # Try to include image if exists
    image_file = report.get('image_path')
    if image_file:
        img_path = os.path.join(app.root_path, 'static', 'uploads', image_file.split('/')[-1])
        try:
            img = ImageReader(img_path)
            iw, ih = img.getSize()
            max_w = width - 80
            scale = min(1, max_w / iw)
            draw_w = iw * scale
            draw_h = ih * scale
            c.drawImage(img, 40, y - draw_h, width=draw_w, height=draw_h)
            y -= draw_h + 12
        except Exception:
            pass

    # Write observations
    obs = report.get('scan_analysis', {}).get('observations', [])
    c.setFont('Helvetica-Bold', 12)
    c.drawString(40, y, 'Observations:')
    y -= 18
    c.setFont('Helvetica', 10)
    for o in obs:
        text = f"- {o.get('label')}: {o.get('description','')} ({int((o.get('confidence') or 0)*100)}%)"
        for line in textwrap.wrap(text, 100):
            if y < 80:
                c.showPage(); y = height - 60; c.setFont('Helvetica', 10)
            c.drawString(44, y, line)
            y -= 14

    # Recommended action
    ra = report.get('scan_analysis', {}).get('recommended_action')
    if ra:
        if y < 120:
            c.showPage(); y = height - 60
        c.setFont('Helvetica-Bold', 12); c.drawString(40, y, 'Recommended Action:'); y -= 18
        c.setFont('Helvetica', 10)
        for line in textwrap.wrap(ra, 100):
            c.drawString(44, y, line); y -= 14

    c.showPage(); c.save(); buf.seek(0)
    return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name=f'pawsense-report-{image}.pdf')


if __name__ == '__main__':
    try:
        t = threading.Thread(target=_cleanup_worker, daemon=True)
        t.start()
    except Exception:
        pass
    # Disable the reloader to avoid watchdog-related thread restart issues
    app.run(debug=True, port=5000, use_reloader=False)
