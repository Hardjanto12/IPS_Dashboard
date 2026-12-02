import os
import posixpath
import sqlite3
import json
import re
import requests
import datetime
import urllib3
from urllib.parse import unquote, urlparse
import html
import hashlib
import xml.etree.ElementTree as ET
import threading
import asyncio
import pymssql
import time
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse
import sys
from typing import Optional
from pathlib import Path

import logging

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("IPS_Dashboard")

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

DEFAULT_CONFIG = {
    "server": {
        "host": "0.0.0.0",
        "port": 8000
    },
    "database": {
        "bpm_db_path": r"C:\Nuctech_Services\ServiceBPM\bpm.db",
        "bpm_db_path_fallback": r"d:\Source Codes\Nuctech\Server PC\Nuctech_services\ServiceBPM\bpm.db",
        "bpm_db_timeout": 30
    },
    "sql_server": {
        "server": "192.111.111.80",
        "database": "idr_rdb",
        "username": "sa",
        "password": "Nuctech_50",
        "timeout": 5,
        "login_timeout": 5
    },
    "soap": {
        "bpm_url": "http://192.111.111.80:997",
        "idr_url": "http://192.111.111.80:47361",
        "timeout": 10,
        "max_retries": 3,
        "retry_delay": 1.0,
        "max_concurrent": 3
    },
    "cache": {
        "ttl_minutes": 30,
        "max_retries": 3,
        "retry_delay": 0.1
    },
    "mdst": {
        "base_url": "http://192.111.111.80:6688"
    },
    "xraydash": {
        "url": "http://192.111.111.42:3000/api/filtered",
        "timeout": 120
    },
    "ocr_service": {
        "enabled": True,
        "url": "http://192.111.111.42:8081",
        "timeout": 55,
        "max_images": 6,
        "early_exit": True
    }
}

def _deep_merge_config(defaults: dict, overrides: dict) -> dict:
    merged = {}
    for key, val in defaults.items():
        if isinstance(val, dict) and isinstance(overrides.get(key), dict):
            merged[key] = _deep_merge_config(val, overrides[key])
        elif key in overrides:
            merged[key] = overrides[key]
        else:
            merged[key] = val
    for key, val in overrides.items():
        if key not in merged:
            merged[key] = val
    return merged

def load_config():
    """Load configuration from config.json and merge with defaults."""
    config_paths = [
        Path(__file__).parent / "config.json",
        Path(os.path.dirname(sys.executable)) / "config.json" if getattr(sys, 'frozen', False) else None,
    ]
    
    for config_path in config_paths:
        if config_path and config_path.exists():
            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    loaded = json.load(f)
                if not isinstance(loaded, dict):
                    raise ValueError("config.json root must be a JSON object")
                logger.info(f"Loaded config from: {config_path}")
                return _deep_merge_config(DEFAULT_CONFIG, loaded)
            except Exception as e:
                logger.error(f"Error loading config from {config_path}: {e}")
    
    logger.warning("Config file not found, using default configuration")
    return _deep_merge_config(DEFAULT_CONFIG, {})

CONFIG = load_config()

SERVER_CONFIG = CONFIG.get("server", {})
SERVER_HOST = SERVER_CONFIG.get("host", "0.0.0.0")
SERVER_PORT = SERVER_CONFIG.get("port", 8000)

if not isinstance(SERVER_PORT, int) or isinstance(SERVER_PORT, bool) or not 1 <= SERVER_PORT <= 65535:
    raise ValueError("config.json: server.port must be an integer between 1 and 65535")

CACHE_TTL_MINUTES = CONFIG["cache"]["ttl_minutes"]
if not isinstance(CACHE_TTL_MINUTES, int) or isinstance(CACHE_TTL_MINUTES, bool) or CACHE_TTL_MINUTES < 1:
    raise ValueError("config.json: cache.ttl_minutes must be a positive integer")

app = FastAPI(title="Nuctech IPS Dashboard API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Configuration from config.json ---
DB_PATH = CONFIG["database"]["bpm_db_path"]
# Fallback for local testing
if not os.path.exists(DB_PATH):
    DB_PATH = CONFIG["database"]["bpm_db_path_fallback"]

BPM_API_URL = CONFIG["soap"]["bpm_url"]
IDR_API_URL = CONFIG["soap"]["idr_url"]

# --- IDR SQL Server Config ---
IDR_SQL_SERVER = CONFIG["sql_server"]["server"]
IDR_SQL_DB = CONFIG["sql_server"]["database"]
IDR_SQL_USER = CONFIG["sql_server"]["username"]
IDR_SQL_PASS = CONFIG["sql_server"]["password"]

def get_container_from_idr_db(container_picno: str):
    if not container_picno:
        return {"container_no": None, "thumbnail_path": None}
    
    max_retries = 3
    for attempt in range(max_retries):
        try:
            conn = pymssql.connect(
                server=IDR_SQL_SERVER,
                user=IDR_SQL_USER,
                password=IDR_SQL_PASS,
                database=IDR_SQL_DB,
                timeout=CONFIG["sql_server"]["timeout"],
                login_timeout=CONFIG["sql_server"]["login_timeout"]
            )
            cursor = conn.cursor(as_dict=True)
            cursor.execute("""
                SELECT TOP 1 s.TYPEVALUE, i.PATH
                FROM IDR_CHECK_UNIT cu
                JOIN IDR_CHECK_SIIG cs ON cs.CHECKUNITID = cu.ID
                JOIN IDR_SIIG s ON s.ID = cs.SIIGID
                LEFT JOIN IDR_IMAGE i ON i.ID = cu.IMAGEID
                WHERE cu.UNITID = %s AND s.TYPE = 'inputinfo'
                ORDER BY cu.CHECKINTIME DESC
            """, (container_picno,))
            row = cursor.fetchone()
            conn.close()
            
            res = {"container_no": None, "thumbnail_path": None}
            if row:
                if row.get("TYPEVALUE"):
                    xml_str = row["TYPEVALUE"]
                    match = re.search(r'<container_no>([^<]*)</container_no>', xml_str)
                    if match and match.group(1).strip():
                        res["container_no"] = match.group(1).strip()
                if row.get("PATH"):
                    res["thumbnail_path"] = CONFIG["mdst"]["base_url"] + row["PATH"].strip() + container_picno + "_icon.jpg"
            return res
        except Exception as e:
            logger.warning(f"IDR SQL Server query error (attempt {attempt + 1}/{max_retries}): {e}")
            if attempt < max_retries - 1:
                time.sleep(0.5 * (attempt + 1))
                continue
            return {"container_no": None, "thumbnail_path": None}

def get_db_connection():
    if not os.path.exists(DB_PATH):
        raise HTTPException(status_code=500, detail="Database file not found")
    # Open in read-only mode to prevent blocking ServiceBPM writes
    # timeout=30: wait up to 30 seconds if ServiceBPM holds write lock
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn

def execute_db_query(query: str, params: tuple = (), fetch_one: bool = False, fetch_all: bool = False):
    """Execute a database query with retry logic for database locked errors."""
    max_retries = 3
    for attempt in range(max_retries):
        conn = None
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute(query, params)
            
            if fetch_one:
                result = cursor.fetchone()
                return result
            elif fetch_all:
                result = cursor.fetchall()
                return result
            else:
                return None
        except Exception as e:
            if "database is locked" in str(e).lower():
                logger.warning(f"Database locked (attempt {attempt + 1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    time.sleep(0.2 * (attempt + 1))  # Exponential backoff
                    continue
            logger.error(f"Database query failed: {e}")
            raise
        finally:
            if conn:
                conn.close()

# === Helpers: precondition state guard & validasi SOAP (anti double-submit / anti race) ===
def get_object_latest_state(obj_id: int) -> Optional[str]:
    """State BPM terakhir sebuah object (dari bpm.db, read-only)."""
    try:
        row = execute_db_query(
            "SELECT state FROM State WHERE objId = ? ORDER BY seq DESC LIMIT 1",
            (obj_id,), fetch_one=True)
        return row["state"] if row else None
    except Exception as e:
        logger.error(f"get_object_latest_state failed for obj {obj_id}: {e}")
        return None

def get_container_state(container_picno: str) -> Optional[str]:
    """State BPM terakhir object container yang diidentifikasi oleh _id (PICNO)."""
    try:
        row = execute_db_query(
            "SELECT id FROM Object WHERE _id = ? AND lower(model) = 'container' "
            "ORDER BY createTime DESC LIMIT 1",
            (container_picno,), fetch_one=True)
        if not row:
            return None
        return get_object_latest_state(row["id"])
    except Exception as e:
        logger.error(f"get_container_state failed for {container_picno}: {e}")
        return None

def assert_submit_allowed(container_picno: str) -> None:
    """[#3] Precondition: tolak double-submit dan submit saat check sedang berjalan.

    State check workflow ada di object container. Aturan:
      - state 'check.end'    -> sudah pernah disubmit, TOLAK (anti double-submit)
      - state 'check.begin'  -> sedang diproses (operator lain / ServiceAssociate), TOLAK
      - selain itu / state tidak ditemukan -> izinkan (guard longgar demi kompatibilitas).
    """
    state = get_container_state(container_picno)
    if state is None:
        logger.warning(f"assert_submit_allowed: state BPM container {container_picno} tidak ditemukan; guard dilewati")
        return
    st = (state or "").lower()
    if st == "check.end":
        raise HTTPException(
            status_code=409,
            detail=f"Task {container_picno} sudah di-submit (state=check.end). Tidak boleh submit ulang.")
    if st == "check.begin":
        raise HTTPException(
            status_code=409,
            detail=f"Task {container_picno} sedang dalam proses check (state=check.begin) - "
                   f"mungkin sedang diproses operator lain atau ServiceAssociate. Muat ulang dan coba lagi.")
    logger.info(f"assert_submit_allowed: state={state} -> diizinkan")

def soap_has_fault(resp: str) -> bool:
    """Deteksi SOAP Fault di body respons. String kosong dianggap gagal."""
    if not resp:
        return True
    return bool(re.search(r"Faultcode|Faultstring|soap[:]?Fault|:Fault>", resp, re.IGNORECASE))

def fingerprint_text(txt: str) -> str:
    """Fingerprint isi Siinfo untuk compare-and-swap."""
    return hashlib.sha1(txt.encode("utf-8", errors="replace")).hexdigest()

# In-memory submit lock to prevent concurrent double-submits on the same container
_submit_lock = threading.Lock()
_active_submits = set()

def acquire_submit_slot(container_picno: str) -> None:
    with _submit_lock:
        if container_picno in _active_submits:
            raise HTTPException(
                status_code=409,
                detail=f"Task {container_picno} sedang diproses oleh permintaan submit lain."
            )
        _active_submits.add(container_picno)

def release_submit_slot(container_picno: str) -> None:
    with _submit_lock:
        _active_submits.discard(container_picno)

def get_cache_db_path():
    if getattr(sys, 'frozen', False):
        app_path = os.path.dirname(sys.executable)
    else:
        app_path = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(app_path, "dashboard_cache.db")

# Persistent cache DB connection with thread-safe locking
_cache_conn = None
_cache_lock = threading.Lock()

def _get_cache_conn():
    global _cache_conn
    if _cache_conn is None:
        _cache_conn = sqlite3.connect(get_cache_db_path(), check_same_thread=False)
        _cache_conn.execute("PRAGMA journal_mode=WAL")
        _cache_conn.execute("PRAGMA wal_autocheckpoint=100")
        _cache_conn.execute("""
            CREATE TABLE IF NOT EXISTS container_cache (
                obj_id INTEGER PRIMARY KEY,
                container_no TEXT NOT NULL,
                fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        try:
            _cache_conn.execute("ALTER TABLE container_cache ADD COLUMN thumbnail_path TEXT")
        except sqlite3.OperationalError:
            pass
        _cache_conn.commit()
    return _cache_conn

# Initialize cache on startup
try:
    _get_cache_conn()
except Exception as e:
    print(f"Error initializing cache database: {e}")

def get_cached_container_no(obj_id: int):
    max_retries = CONFIG["cache"]["max_retries"]
    for attempt in range(max_retries):
        try:
            with _cache_lock:
                cursor = _get_cache_conn().cursor()
                cursor.execute(
                    f"SELECT container_no, thumbnail_path FROM container_cache WHERE obj_id = ? AND fetched_at >= datetime('now', '-{CACHE_TTL_MINUTES} minutes')",
                    (obj_id,)
                )
                row = cursor.fetchone()
                if row:
                    return {"container_no": row[0], "thumbnail_path": row[1]}
        except Exception as e:
            if "database is locked" in str(e).lower():
                logger.warning(f"Cache database locked (attempt {attempt + 1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    time.sleep(CONFIG["cache"]["retry_delay"] * (attempt + 1))
                    continue
        return None

def set_cached_container_no(obj_id: int, container_no: str, thumbnail_path: str = None):
    if not container_no or (len(container_no.strip()) < 3 and container_no != "-"):
        return
    if container_no == "-":
        container_no = "NOT_FOUND"
    max_retries = CONFIG["cache"]["max_retries"]
    for attempt in range(max_retries):
        try:
            with _cache_lock:
                conn = _get_cache_conn()
                conn.execute(
                    "INSERT INTO container_cache (obj_id, container_no, thumbnail_path, fetched_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(obj_id) DO UPDATE SET container_no=excluded.container_no, thumbnail_path=excluded.thumbnail_path, fetched_at=CURRENT_TIMESTAMP",
                    (obj_id, container_no, thumbnail_path)
                )
                conn.commit()
            break
        except Exception as e:
            if "database is locked" in str(e).lower():
                logger.warning(f"Cache database locked (attempt {attempt + 1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    time.sleep(CONFIG["cache"]["retry_delay"] * (attempt + 1))
                    continue
            logger.error(f"Error writing cache: {e}")

soap_session = requests.Session()
soap_semaphore = threading.Semaphore(CONFIG["soap"]["max_concurrent"])

class CircuitBreaker:
    def __init__(self, failure_threshold=5, recovery_timeout=60):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.failure_count = 0
        self.last_failure_time = None
        self.state = "closed"
        self._lock = threading.Lock()
        self._probe_in_flight = False
        
    def record_failure(self):
        with self._lock:
            self.failure_count += 1
            self.last_failure_time = time.time()
            self._probe_in_flight = False
            if self.failure_count >= self.failure_threshold:
                self.state = "open"
                logger.warning(f"Circuit breaker opened after {self.failure_count} failures")
            
    def record_success(self):
        with self._lock:
            self.failure_count = 0
            self.state = "closed"
            self._probe_in_flight = False
        
    def can_execute(self):
        with self._lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if time.time() - self.last_failure_time > self.recovery_timeout:
                    self.state = "half_open"
                    self._probe_in_flight = True
                    logger.info("Circuit breaker half-open, testing connection")
                    return True
                return False
            if not self._probe_in_flight:
                self._probe_in_flight = True
                return True
            return False

bpm_circuit_breaker = CircuitBreaker(failure_threshold=5, recovery_timeout=60)
idr_circuit_breaker = CircuitBreaker(failure_threshold=5, recovery_timeout=60)

def send_soap(url, payload, timeout=None):
    """Send SOAP request with retry logic and circuit breaker."""
    if timeout is None:
        timeout = CONFIG["soap"]["timeout"]
    
    max_retries = CONFIG["soap"]["max_retries"]
    retry_delay = CONFIG["soap"]["retry_delay"]
    
    circuit_breaker = bpm_circuit_breaker if url == BPM_API_URL else idr_circuit_breaker
    
    # Check circuit breaker
    if not circuit_breaker.can_execute():
        logger.warning(f"Circuit breaker is open for {url}, skipping request")
        return ""
    
    headers = {'Content-Type': 'text/xml; charset=utf-8', 'SOAPAction': '""'}
    
    for attempt in range(max_retries):
        # Acquire semaphore to limit concurrent SOAP calls
        soap_semaphore.acquire()
        try:
            res = soap_session.post(url, data=payload, headers=headers, timeout=timeout)
            res.raise_for_status()  # Raise exception for HTTP errors
            circuit_breaker.record_success()
            return res.text
        except requests.exceptions.Timeout:
            logger.warning(f"SOAP timeout to {url} (attempt {attempt + 1}/{max_retries})")
            circuit_breaker.record_failure()
            if attempt < max_retries - 1:
                time.sleep(retry_delay * (attempt + 1))  # Exponential backoff
                continue
        except requests.exceptions.ConnectionError as e:
            logger.warning(f"SOAP connection error to {url}: {e} (attempt {attempt + 1}/{max_retries})")
            circuit_breaker.record_failure()
            if attempt < max_retries - 1:
                time.sleep(retry_delay * (attempt + 1))  # Exponential backoff
                continue
        except Exception as e:
            logger.error(f"SOAP request error to {url}: {e}")
            circuit_breaker.record_failure()
            return ""
        finally:
            soap_semaphore.release()
    
    logger.error(f"SOAP request failed after {max_retries} attempts to {url}")
    return ""

def extract_xml_value(xml_str, tag_name):
    match = re.search(f'<{tag_name}>(.*?)</{tag_name}>', xml_str, re.IGNORECASE | re.DOTALL)
    if match:
        val = match.group(1).strip()
        cdata_match = re.search(r'<!\[CDATA\[(.*?)\]\]>', val, re.DOTALL)
        if cdata_match:
            return cdata_match.group(1).strip()
        return val
    return None

def _format_unix_timestamp(val: Optional[str]) -> Optional[str]:
    if not val:
        return None
    try:
        return datetime.datetime.fromtimestamp(int(val.strip())).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OSError):
        return None

def _clean_field(val: Optional[str]) -> str:
    if not val:
        return ""
    cleaned = val.strip()
    return "" if cleaned == "-" else cleaned

def _set_xml_path(root: ET.Element, path: str, value: str) -> None:
    node = root
    for part in path.split("/"):
        child = node.find(part)
        if child is None:
            child = ET.SubElement(node, part)
        node = child
    node.text = value

def _update_inputinfo_xml(siinfo_un: str, data: "InspectionData") -> str:
    """Update <inputinfo> tags in Siinfo to match official Nuctech IPS64 (display.xslt / ips.js)."""
    match = re.search(r'<inputinfo\b[^>]*>.*?</inputinfo>', siinfo_un, re.IGNORECASE | re.DOTALL)
    if not match:
        return siinfo_un

    raw_block = match.group(0)
    try:
        root = ET.fromstring(raw_block)
    except ET.ParseError:
        sanitized = re.sub(r'&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)', '&amp;', raw_block)
        root = ET.fromstring(sanitized)

    _set_xml_path(root, "general/container/container_no", _clean_field(data.container_no))
    _set_xml_path(root, "general/reason", _clean_field(data.country))
    _set_xml_path(root, "document/control/tax_number", _clean_field(data.front_vehicle))
    _set_xml_path(root, "document/control/fyco_present", _clean_field(data.rear_vehicle))
    _set_xml_path(root, "document/control/customer_name", _clean_field(data.driver))
    _set_xml_path(root, "document/control/number_of_colli", _clean_field(data.weight))
    _set_xml_path(root, "document/control/descripion_of_goods", _clean_field(data.remark))

    scan_time = _clean_field(data.scan_time)
    enter_time = _clean_field(data.enter_time)
    exit_time = _clean_field(data.exit_time)
    if scan_time:
        _set_xml_path(root, "planning/name_company", scan_time)
    if enter_time:
        _set_xml_path(root, "planning/appointment_date", enter_time)
    if exit_time:
        _set_xml_path(root, "planning/appointment_time", exit_time)

    updated_block = ET.tostring(root, encoding="unicode")
    return siinfo_un[:match.start()] + updated_block + siinfo_un[match.end():]

def fetch_ips_realtime_data(container_picno):
    ips_data = {
        "scan_time": "-", "operator_id": "-", "conclusion": "-", "submit_time": "-",
        "scan_direction": "-", "energy_mode": "-", "images": [], "contents": ""
    }
    manifest_data = {
        "container_no": "-", "container_type": "-", "container_weight": "-",
        "vehicle_type": "-", "vehicle_serial": "-",
        "driver_name": "-", "country_of_origin": "-", "exit_time": "-", 
        "remark": "-", "rear_vehicle_no": "-"
    }
    
    if not container_picno:
        return ips_data, manifest_data
        
    # 1. Get CheckUnitId
    req_unit = f"""<?xml version="1.0" encoding="UTF-8"?>
    <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:Idr="urn:NuctechIdrService">
    <SOAP-ENV:Body><Idr:GetCheckUnitId><wstrCheckUnit>{container_picno}</wstrCheckUnit></Idr:GetCheckUnitId></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
    
    res_unit = send_soap(IDR_API_URL, req_unit)
    check_unit_id = extract_xml_value(res_unit, "wstrCheckUnitId")
    
    if not check_unit_id:
        return ips_data, manifest_data
        
    # 2. Get ImageId
    req_img_id = f"""<?xml version="1.0" encoding="UTF-8"?>
    <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:Idr="urn:NuctechIdrService">
    <SOAP-ENV:Body><Idr:GetImageId><wstrCheckUnitId>{check_unit_id}</wstrCheckUnitId></Idr:GetImageId></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
    
    res_img_id = send_soap(IDR_API_URL, req_img_id)
    image_id = extract_xml_value(res_img_id, "wstrImageId")
    
    if not image_id:
        return ips_data, manifest_data
        
    # 3. Get IdrRdbXml (Full Details)
    req_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:Idr="urn:NuctechIdrService">
    <SOAP-ENV:Body><Idr:GetIdrRdbXml><wstrImageId>{image_id}</wstrImageId></Idr:GetIdrRdbXml></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
    
    res_xml = send_soap(IDR_API_URL, req_xml)
    full_xml_encoded = extract_xml_value(res_xml, "wstrIdrRdbXml")
    
    full_xml = html.unescape(full_xml_encoded) if full_xml_encoded else ""
    
    if full_xml:
        # Field mapping matches official Nuctech IPS64 (display.xslt & css/ips.js)
        c_no = extract_xml_value(full_xml, "container_no")
        if c_no: manifest_data["container_no"] = c_no
        
        front_v = extract_xml_value(full_xml, "tax_number") or extract_xml_value(full_xml, "g_v_no")
        if front_v: manifest_data["vehicle_serial"] = front_v
        
        rear_v = extract_xml_value(full_xml, "fyco_present")
        if rear_v: manifest_data["rear_vehicle_no"] = rear_v
        
        weight = extract_xml_value(full_xml, "number_of_colli")
        if weight: manifest_data["container_weight"] = weight
        
        driver = extract_xml_value(full_xml, "customer_name")
        if driver: manifest_data["driver_name"] = driver
        
        country = extract_xml_value(full_xml, "reason")
        if country: manifest_data["country_of_origin"] = country
        
        remark = extract_xml_value(full_xml, "descripion_of_goods")
        if remark: manifest_data["remark"] = remark

        c_type = extract_xml_value(full_xml, "article_no")
        if c_type: manifest_data["container_type"] = c_type

        v_type = extract_xml_value(full_xml, "kind_of_transport")
        if v_type: manifest_data["vehicle_type"] = v_type
        
        imgtype_raw = extract_xml_value(full_xml, "IMGTYPE")
        imgtype_xml = html.unescape(imgtype_raw) if imgtype_raw else full_xml

        scan_time = extract_xml_value(full_xml, "SCANTIME")
        if scan_time: ips_data["scan_time"] = scan_time
        
        dir_match = extract_xml_value(imgtype_xml, "ScanDirection")
        if dir_match: ips_data["scan_direction"] = "Forward" if dir_match == "1" else "Backward"
        
        energy_match = extract_xml_value(imgtype_xml, "EnergyMode")
        if energy_match: ips_data["energy_mode"] = energy_match
        
        # Enter/Exit times match official ips.js (Time_ScanStart -> Enter, Time_Scan_Stop -> Exit)
        enter_ts = (
            _format_unix_timestamp(extract_xml_value(imgtype_xml, "Time_ScanStart"))
            or _format_unix_timestamp(extract_xml_value(imgtype_xml, "Time_Veh_Enter"))
            or extract_xml_value(full_xml, "appointment_date")
        )
        if enter_ts:
            ips_data["vehicle_enter_time"] = enter_ts

        exit_ts = (
            extract_xml_value(full_xml, "appointment_time")
            or _format_unix_timestamp(extract_xml_value(imgtype_xml, "Time_Scan_Stop"))
        )
        if exit_ts:
            manifest_data["exit_time"] = exit_ts

        concl_match = re.search(r'<IDR_CONCLUSION>(.*?)</IDR_CONCLUSION>', full_xml, re.IGNORECASE | re.DOTALL)
        if concl_match:
            concl_xml = concl_match.group(1)
            op_id = extract_xml_value(concl_xml, "OPERATORID")
            concl_type = extract_xml_value(concl_xml, "TYPE")
            op_time = extract_xml_value(concl_xml, "OPERATIONTIME")
            nested_content = re.search(r'<CONTENT>\s*<CONTENT>(.*?)</CONTENT>\s*</CONTENT>', concl_xml, re.IGNORECASE | re.DOTALL)
            if nested_content:
                concl_content = nested_content.group(1).strip()
            else:
                concl_content = extract_xml_value(concl_xml, "CONTENT")
            if op_id: ips_data["operator_id"] = op_id
            if concl_type: ips_data["conclusion"] = concl_type
            if op_time: ips_data["submit_time"] = op_time
            if concl_content: ips_data["contents"] = concl_content
        
        # Find all images
        img_matches = re.findall(r'<img>(.*?)</img>', imgtype_xml)
        ips_data["images"] = [img.strip() for img in img_matches if img.strip().endswith('.jpg')]
        
        ccr_matches = re.findall(r'<SCANIMG>.*?<TYPE>CCR</TYPE>.*?<PATH>(.*?)</PATH>.*?</SCANIMG>', full_xml, re.IGNORECASE | re.DOTALL)
        ips_data["ccr_images"] = [f"{CONFIG['mdst']['base_url']}{path.strip()}" for path in ccr_matches]
        
        cam_matches = re.findall(r'<SCANIMG>.*?<TYPE>Camera</TYPE>.*?<PATH>(.*?)</PATH>.*?</SCANIMG>', full_xml, re.IGNORECASE | re.DOTALL)
        ips_data["camera_images"] = [f"{CONFIG['mdst']['base_url']}{path.strip()}" for path in cam_matches]
        
    return ips_data, manifest_data

# --- API Endpoints ---
@app.get("/api/health")
def health_check():
    """Check if backend and database are accessible."""
    status = {
        "backend": "ok", 
        "bpm_db": "unknown", 
        "sql_server": "unknown", 
        "cache_db": "unknown",
        "circuit_breakers": {
            "bpm": bpm_circuit_breaker.state,
            "idr": idr_circuit_breaker.state
        }
    }
    
    # Check bpm.db
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM Object LIMIT 1")
        result = cursor.fetchone()
        conn.close()
        status["bpm_db"] = f"ok (objects: {result[0]})"
    except Exception as e:
        logger.warning(f"Health check bpm_db failed: {e}")
        status["bpm_db"] = "error: unavailable"
    
    # Check SQL Server
    try:
        conn = pymssql.connect(
            server=IDR_SQL_SERVER,
            user=IDR_SQL_USER,
            password=IDR_SQL_PASS,
            database=IDR_SQL_DB,
            timeout=CONFIG["sql_server"]["timeout"],
            login_timeout=CONFIG["sql_server"]["login_timeout"]
        )
        conn.close()
        status["sql_server"] = "ok"
    except Exception as e:
        logger.warning(f"Health check sql_server failed: {e}")
        status["sql_server"] = "error: unavailable"
    
    # Check cache database
    try:
        with _cache_lock:
            cursor = _get_cache_conn().cursor()
            cursor.execute("SELECT COUNT(*) FROM container_cache")
            result = cursor.fetchone()
            status["cache_db"] = f"ok (entries: {result[0]})"
    except Exception as e:
        logger.warning(f"Health check cache_db failed: {e}")
        status["cache_db"] = "error: unavailable"

    # Check optional OCR service without degrading core dashboard health
    ocr_cfg = CONFIG.get("ocr_service", {})
    if not ocr_cfg.get("enabled", True):
        status["ocr_service"] = "disabled"
    else:
        ocr_base = str(ocr_cfg.get("url", "http://192.111.111.42:8081")).rstrip("/")
        try:
            ocr_res = requests.get(f"{ocr_base}/health", timeout=1.5)
            status["ocr_service"] = "ok" if ocr_res.status_code == 200 else "unavailable"
        except Exception:
            status["ocr_service"] = "unavailable"

    # Exclude circuit_breakers and optional ocr_service so offline OCR does not degrade overall status
    status["overall"] = "healthy" if all(
        v.startswith("ok")
        for k, v in status.items()
        if k not in ["overall", "circuit_breakers", "ocr_service"]
    ) else "degraded"

    return status

@app.post("/api/cache/clear")
def clear_dashboard_cache():
    try:
        with _cache_lock:
            conn = _get_cache_conn()
            conn.execute("DELETE FROM container_cache")
            conn.commit()
        return {"status": "success", "message": "Cache cleared"}
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/tasks")
def get_tasks(limit: int = 100, status: str = "all"):
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        query = """
        SELECT 
            o.id,
            o._id as task_id, 
            o.model, 
            o.createTime, 
            s.state 
        FROM Object o 
        LEFT JOIN State s ON o.id = s.objId 
        WHERE s.seq = (SELECT MAX(seq) FROM State WHERE objId = o.id)
        """
        
        params = []
        if status == "safe":
            # Hanya ambil 'container', abaikan 'truck' (TASKIDAUTOBIND)
            query += " AND lower(o.model) = 'container'"
            # Hanya tampilkan data dengan state check.ready
            query += " AND lower(s.state) = 'check.ready'"
        elif status != "all":
            query += " AND s.state = ?"
            params.append(status)
            
        query += " ORDER BY o.createTime DESC"
        
        if limit > 0:
            query += f" LIMIT {limit}"
            
        cursor.execute(query, params)
        rows = cursor.fetchall()
        
        tasks = []
        for row in rows:
            obj_id = row["id"]
            cached_data = get_cached_container_no(obj_id)
            cached_container = cached_data["container_no"] if cached_data else None
            cached_thumb = cached_data["thumbnail_path"] if cached_data else None
            
            display_container = cached_container if cached_container and cached_container != "NOT_FOUND" else "-"
            tasks.append({
                "thumbnail_path": cached_thumb,
                "id": obj_id,
                "task_id": row["task_id"],
                "model": row["model"],
                "create_time": row["createTime"],
                "state": row["state"],
                "container_no": display_container
            })
            
        return {"tasks": tasks}
    except Exception as e:
        return {"error": str(e)}
    finally:
        if conn:
            conn.close()

@app.get("/api/tasks/{obj_id}/details")
def get_task_details(obj_id: int):
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # 1. Object Info
        cursor.execute("SELECT * FROM Object WHERE id = ?", (obj_id,))
        obj = cursor.fetchone()
        if not obj:
            raise HTTPException(status_code=404, detail="Task not found")
            
        task_info = {
            "id": obj["id"],
            "task_id": obj["_id"],
            "model": obj["model"],
            "create_time": obj["createTime"],
            "modify_time": obj["modifyTime"],
        }
        
        # 2. Properties
        cursor.execute("SELECT name, value FROM ObjProp WHERE objId = ?", (obj_id,))
        props = {p['name']: p['value'] for p in cursor.fetchall()}
        
        # 3. State History
        cursor.execute("""
            SELECT s.seq, s.state, s.setTime, sp.name as prop_name, sp.value as prop_value
            FROM State s
            LEFT JOIN StateProp sp ON s.id = sp.stateId
            WHERE s.objId = ?
            ORDER BY s.seq
        """, (obj_id,))
        
        states = []
        for row in cursor.fetchall():
            states.append({
                "seq": row["seq"],
                "state": row["state"],
                "set_time": row["setTime"],
                "operator": row["prop_value"] if row["prop_name"] == "operator" else None,
            })
            
        # 4. Container Link (if Truck)
        container = None
        container_picno = None
        
        if obj["model"].lower() == 'container':
            container_picno = obj["_id"]
        else:
            cursor.execute("""
                SELECT o._id as container_id, o.model, o.createTime
                FROM Link l
                JOIN Object o ON l.objId2 = o.id
                WHERE l.objId1 = ? AND l.model2 = 'container'
            """, (obj_id,))
            linked = cursor.fetchone()
            if linked:
                container = {
                    "container_id": linked["container_id"],
                    "model": linked["model"],
                    "create_time": linked["createTime"],
                }
                container_picno = linked["container_id"]
        
        # 5. Fetch IPS Data via SOAP (after releasing DB connection)
        ips_data, manifest_data = fetch_ips_realtime_data(container_picno)
        
        return {
            "task": task_info,
            "properties": props,
            "state_history": states,
            "container": container,
            "ips_data": ips_data,
            "manifest_data": manifest_data,
            "container_picno": container_picno
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if conn:
            conn.close()

@app.get("/api/tasks/{obj_id}/manifest")
def get_task_manifest(obj_id: int):
    """Get Container No for the table view â€” reads directly from SQL Server (no SOAP)."""
    cached_data = get_cached_container_no(obj_id)
    if cached_data and (cached_data["thumbnail_path"] or cached_data["container_no"] == "NOT_FOUND"):
        c_no = cached_data["container_no"]
        return {
            "container_no": "-" if c_no == "NOT_FOUND" else c_no,
            "thumbnail_path": cached_data["thumbnail_path"]
        }
    
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute("SELECT * FROM Object WHERE id = ?", (obj_id,))
        obj = cursor.fetchone()
        if not obj:
            return {"container_no": "-"}
            
        container_picno = None
        if obj["model"].lower() == 'container':
            container_picno = obj["_id"]
        else:
            cursor.execute("""
                SELECT o._id as container_id FROM Link l 
                JOIN Object o ON l.objId2 = o.id 
                WHERE l.objId1 = ? AND l.model2 = 'container'
            """, (obj_id,))
            linked = cursor.fetchone()
            if linked:
                container_picno = linked["container_id"]
        
        # Read directly from SQL Server idr_rdb (same as official Nuctech IPS)
        # This does NOT use SOAP, so ServiceAssociate is never interrupted
        db_res = get_container_from_idr_db(container_picno)
        container_no = db_res["container_no"]
        thumbnail_path = db_res["thumbnail_path"]
        
        if container_no and len(container_no.strip()) >= 3:
            set_cached_container_no(obj_id, container_no, thumbnail_path)
            return {"container_no": container_no, "thumbnail_path": thumbnail_path}
        else:
            set_cached_container_no(obj_id, "-", thumbnail_path)
            return {"container_no": "-", "thumbnail_path": thumbnail_path}
        
    except Exception as e:
        logger.error(f"Manifest endpoint error: {e}")
        return {"container_no": "-", "thumbnail_path": None}
    finally:
        if conn:
            conn.close()

from pydantic import BaseModel, Field
import json

class InspectionData(BaseModel):
    container_no: str
    front_vehicle: str = ""
    rear_vehicle: str = ""
    driver: str = ""
    weight: str = ""
    country: str = ""
    remark: str = ""
    conclusion: str = "No Suspect"
    contents: str = ""
    scan_time: Optional[str] = ""
    enter_time: Optional[str] = ""
    exit_time: Optional[str] = ""

@app.post("/api/tasks/{obj_id}/update_and_submit")
def update_and_submit_task(obj_id: int, data: InspectionData):
    """Updates the container data via SetSiinfo then submits it.

    [#1] Setiap langkah SOAP divalidasi; rantai BERHENTI saat satu langkah gagal
         (tidak lagi fire-and-forget), dan respons memuat status per-langkah.
    [#3] Ada precondition state (tolak double-submit / check yang sedang berjalan).
    [#4] Edit Siinfo memakai compare-and-swap: jika data berubah sejak dibaca
         (kemungkinan ditulis ServiceAssociate/modul device, mis. foto CCR),
         penyimpanan DITOLAK dan pengguna diminta memuat ulang.
    """
    conn = None
    locked_picno = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM Object WHERE id = ?", (obj_id,))
        obj = cursor.fetchone()
        if not obj:
            raise HTTPException(status_code=404, detail="Task not found")

        container_picno = None
        if obj["model"].lower() == 'container':
            container_picno = obj["_id"]
        else:
            cursor.execute("""
                SELECT o._id as container_id FROM Link l 
                JOIN Object o ON l.objId2 = o.id 
                WHERE l.objId1 = ? AND l.model2 = 'container'
            """, (obj_id,))
            linked = cursor.fetchone()
            if linked:
                container_picno = linked["container_id"]

        if not container_picno:
            raise HTTPException(status_code=400, detail="No container PICNO linked to this task.")

        acquire_submit_slot(container_picno)
        locked_picno = container_picno
        assert_submit_allowed(container_picno)

        steps = {}

        # 1. GetCheckUnitId
        req_unit = f"""<?xml version="1.0" encoding="UTF-8"?>
        <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:Idr="urn:NuctechIdrService">
        <SOAP-ENV:Body><Idr:GetCheckUnitId><wstrCheckUnit>{container_picno}</wstrCheckUnit></Idr:GetCheckUnitId></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_unit = send_soap(IDR_API_URL, req_unit)
        check_unit_id = extract_xml_value(res_unit, "wstrCheckUnitId")
        if not check_unit_id:
            raise HTTPException(status_code=400, detail="Container is not active in IDR (maybe already submitted?)")
        steps["get_checkunit"] = "ok"

        # 2. GetSiinfo -> baseline untuk compare-and-swap
        req_siinfo = f"""<?xml version="1.0" encoding="UTF-8"?>
        <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:Idr="urn:NuctechIdrService">
        <SOAP-ENV:Body><Idr:GetSiinfo><wstrCheckUnitId>{check_unit_id}</wstrCheckUnitId></Idr:GetSiinfo></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_siinfo = send_soap(IDR_API_URL, req_siinfo)
        siinfo_match = re.search(r'<Siinfo>(.*?)</Siinfo>', res_siinfo, re.IGNORECASE | re.DOTALL)
        if not siinfo_match or soap_has_fault(res_siinfo):
            raise HTTPException(status_code=502, detail="Failed to fetch Siinfo from IDR")
        siinfo_content = siinfo_match.group(1)
        baseline_fp = fingerprint_text(siinfo_content)
        steps["get_siinfo"] = "ok"

        # Update all editable manifest fields and planning times to match official IPS64
        siinfo_un = html.unescape(siinfo_content)
        siinfo_un = _update_inputinfo_xml(siinfo_un, data)

        def encode_typevalue(match):
            inner = match.group(1)
            if '<' in inner:
                return f"<m-vTYPEVALUE>{html.escape(inner)}</m-vTYPEVALUE>"
            return match.group(0)

        siinfo_encoded = re.sub(r'<m-vTYPEVALUE>(.*?)</m-vTYPEVALUE>', encode_typevalue, siinfo_un, flags=re.DOTALL)

        # [#4] Compare-and-swap: verifikasi ulang sebelum menulis
        res_check = send_soap(IDR_API_URL, req_siinfo)
        check_match = re.search(r'<Siinfo>(.*?)</Siinfo>', res_check, re.IGNORECASE | re.DOTALL)
        if not check_match or soap_has_fault(res_check):
            raise HTTPException(status_code=502, detail="Gagal verifikasi ulang Siinfo sebelum menyimpan (CAS). Coba lagi.")
        if fingerprint_text(check_match.group(1)) != baseline_fp:
            raise HTTPException(
                status_code=409,
                detail="Data task BERUBAH sejak halaman dibuka (kemungkinan ditulis ServiceAssociate/modul device, "
                       "misalnya foto CCR). Penyimpanan DIBATALKAN agar tidak menimpa data. Muat ulang dan ulangi edit."
            )

        # 4. SetSiinfo (divalidasi; berhenti jika gagal)
        req_set = f"""<?xml version="1.0" encoding="UTF-8"?>
        <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:Idr="urn:NuctechIdrService">
        <SOAP-ENV:Body><Idr:SetSiinfo><Siinfo>{siinfo_encoded}</Siinfo></Idr:SetSiinfo></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_set = send_soap(IDR_API_URL, req_set)
        if soap_has_fault(res_set):
            raise HTTPException(status_code=502, detail="SetSiinfo gagal di IDR. Data TIDAK disimpan.")
        steps["set_siinfo"] = "ok"

        # Sync container_no cache after SetSiinfo succeeds
        cached_existing = get_cached_container_no(obj_id)
        cached_thumb = cached_existing["thumbnail_path"] if cached_existing else None
        cleaned_cno = _clean_field(data.container_no)
        if cleaned_cno:
            set_cached_container_no(obj_id, cleaned_cno, cached_thumb)

        raw_conclusion = (data.conclusion or "No Suspect").strip()
        conclusion = "With Suspect" if raw_conclusion.lower() == "manual control" else raw_conclusion
        conclusion_escaped = html.escape(conclusion)

        req_prop1 = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:H986BPM="http://www.nuctech.com/BPMServer/">
<SOAP-ENV:Body SOAP-ENV:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
<H986BPM:setProperty><model>container</model><id>{container_picno}</id><name>check_result</name><value>{conclusion_escaped}</value></H986BPM:setProperty>
</SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_prop1 = send_soap(BPM_API_URL, req_prop1)
        if soap_has_fault(res_prop1):
            raise HTTPException(status_code=502, detail="BPM setProperty check_result gagal. SetSiinfo sudah tersimpan.")
        steps["set_property"] = "ok"

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        contents_escaped = html.escape(data.contents) if data.contents else ""
        req_commit = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:Idr="urn:NuctechIdrService">
<SOAP-ENV:Body><Idr:CommitConclusion><wstrCheckUnitId>{check_unit_id}</wstrCheckUnitId><conclusioninfo><m-strID></m-strID><m-strCHECKUNITID>{container_picno}</m-strCHECKUNITID><m-strOPERATORID>Ips1</m-strOPERATORID><m-strAPPID>check</m-strAPPID><m-strTYPE>{conclusion_escaped}</m-strTYPE><m-strCONTENT>&lt;CONTENT&gt;&lt;CONTENT&gt;{contents_escaped}&lt;/CONTENT&gt;&lt;/CONTENT&gt;</m-strCONTENT><m-strOPERATIONTIME>{now_str}</m-strOPERATIONTIME></conclusioninfo></Idr:CommitConclusion></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_commit = send_soap(IDR_API_URL, req_commit)
        if soap_has_fault(res_commit):
            raise HTTPException(status_code=502, detail="IDR CommitConclusion gagal. SetSiinfo sudah tersimpan.")
        steps["commit_conclusion"] = "ok"

        # 5c. setState check.end (BPM) - finalisasi
        req_state2 = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:H986BPM="http://www.nuctech.com/BPMServer/">
<SOAP-ENV:Body SOAP-ENV:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
<H986BPM:setState><model>container</model><id>{container_picno}</id><stage>check</stage><substate>end</substate><stateProps><item><name>operator</name><value>Ips1</value></item></stateProps></H986BPM:setState>
</SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_state2 = send_soap(BPM_API_URL, req_state2)
        if soap_has_fault(res_state2):
            raise HTTPException(status_code=502, detail="BPM setState check.end gagal - conclusion sudah tercatat di IDR.")
        steps["set_state_end"] = "ok"

        return {"status": "success", "message": f"Task updated and submitted as {conclusion}", "steps": steps}

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"update_and_submit_task error for obj {obj_id}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if locked_picno:
            release_submit_slot(locked_picno)
        if conn:
            conn.close()


@app.post("/api/tasks/{obj_id}/submit")
def submit_task(obj_id: int):
    """Auto Submit a task as 'No Suspect' via Nuctech SOAP APIs."""
    conn = None
    locked_picno = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute("SELECT * FROM Object WHERE id = ?", (obj_id,))
        obj = cursor.fetchone()
        if not obj:
            raise HTTPException(status_code=404, detail="Task not found")
            
        container_picno = None
        if obj["model"].lower() == 'container':
            container_picno = obj["_id"]
        else:
            cursor.execute("""
                SELECT o._id as container_id FROM Link l JOIN Object o ON l.objId2 = o.id 
                WHERE l.objId1 = ? AND l.model2 = 'container'
            """, (obj_id,))
            linked = cursor.fetchone()
            if linked:
                container_picno = linked["container_id"]
                
        if not container_picno:
            raise HTTPException(status_code=400, detail="No container linked to this task.")

        acquire_submit_slot(container_picno)
        locked_picno = container_picno
        assert_submit_allowed(container_picno)
            
        # Get CheckUnitId
        req_unit = f"""<?xml version="1.0" encoding="UTF-8"?>
        <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:Idr="urn:NuctechIdrService">
        <SOAP-ENV:Body><Idr:GetCheckUnitId><wstrCheckUnit>{container_picno}</wstrCheckUnit></Idr:GetCheckUnitId></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        
        res_unit = send_soap(IDR_API_URL, req_unit)
        check_unit_id = extract_xml_value(res_unit, "wstrCheckUnitId")
        
        if not check_unit_id:
            raise HTTPException(status_code=400, detail="Cannot find CheckUnitId in IDR Service. Scan might not be complete.")
            
        # 1. setState check.begin (BPM)
        req_begin = f"""<?xml version="1.0" encoding="UTF-8"?>
        <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:H986BPM="http://www.nuctech.com/BPMServer/">
        <SOAP-ENV:Body><H986BPM:setState><model>container</model><id>{container_picno}</id><stage>check</stage><substate>begin</substate><stateProps><item><name>operator</name><value>Ips1</value></item></stateProps></H986BPM:setState></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_begin = send_soap(BPM_API_URL, req_begin)
        
        # Check if check.begin was successful
        if not res_begin:
            logger.error(f"BPM check.begin failed for container {container_picno}")
            raise HTTPException(status_code=503, detail="BPM Service unavailable. Cannot start check workflow.")
        
        # Check for error in response
        if "Fault" in res_begin or "Error" in res_begin:
            logger.error(f"BPM check.begin returned error for container {container_picno}: {res_begin[:200]}")
            raise HTTPException(status_code=500, detail="BPM Service returned error during check.begin.")
        
        # 2. setProperty check_result = No Suspect (BPM)
        req_prop = f"""<?xml version="1.0" encoding="UTF-8"?>
        <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:H986BPM="http://www.nuctech.com/BPMServer/">
        <SOAP-ENV:Body><H986BPM:setProperty><model>container</model><id>{container_picno}</id><name>check_result</name><value>No Suspect</value></H986BPM:setProperty></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_prop = send_soap(BPM_API_URL, req_prop)
        
        # Check if setProperty was successful (fail loudly - jangan lanjut diam-diam)
        if soap_has_fault(res_prop):
            logger.error(f"BPM setProperty failed for container {container_picno}")
            raise HTTPException(status_code=502, detail="BPM setProperty check_result gagal. Submit dibatalkan.")
        
        # 3. CommitConclusion (IDR)
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        req_commit = f"""<?xml version="1.0" encoding="UTF-8"?>
        <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:Idr="urn:NuctechIdrService">
        <SOAP-ENV:Body><Idr:CommitConclusion><wstrCheckUnitId>{check_unit_id}</wstrCheckUnitId><conclusioninfo><m-strID></m-strID><m-strCHECKUNITID>{container_picno}</m-strCHECKUNITID><m-strOPERATORID>Ips1</m-strOPERATORID><m-strAPPID>check</m-strAPPID><m-strTYPE>No Suspect</m-strTYPE><m-strCONTENT>&lt;CONTENT&gt;&lt;CONTENT&gt;&lt;/CONTENT&gt;&lt;/CONTENT&gt;</m-strCONTENT><m-strOPERATIONTIME>{now_str}</m-strOPERATIONTIME></conclusioninfo></Idr:CommitConclusion></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_commit = send_soap(IDR_API_URL, req_commit)
        
        # Check if CommitConclusion was successful (fail loudly)
        if soap_has_fault(res_commit):
            logger.error(f"IDR CommitConclusion failed for container {container_picno}")
            raise HTTPException(status_code=502, detail="IDR CommitConclusion gagal - conclusion belum tercatat.")
        
        # 4. setState check.end (BPM)
        req_end = f"""<?xml version="1.0" encoding="UTF-8"?>
        <SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" xmlns:H986BPM="http://www.nuctech.com/BPMServer/">
        <SOAP-ENV:Body><H986BPM:setState><model>container</model><id>{container_picno}</id><stage>check</stage><substate>end</substate><stateProps><item><name>operator</name><value>Ips1</value></item></stateProps></H986BPM:setState></SOAP-ENV:Body></SOAP-ENV:Envelope>"""
        res_end = send_soap(BPM_API_URL, req_end)
        
        # Check if check.end was successful
        if not res_end:
            logger.error(f"BPM check.end failed for container {container_picno}")
            raise HTTPException(status_code=503, detail="BPM Service unavailable. Cannot complete check workflow.")
        
        # Check for error in response
        if "Fault" in res_end or "Error" in res_end:
            logger.error(f"BPM check.end returned error for container {container_picno}: {res_end[:200]}")
            raise HTTPException(status_code=500, detail="BPM Service returned error during check.end.")
        
        return {"status": "success", "message": f"Successfully submitted {container_picno} as No Suspect."}
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if locked_picno:
            release_submit_slot(locked_picno)
        if conn:
            conn.close()
@app.get("/api/xraydash/no-docs")
def get_xraydash_no_docs(date_range: str = None, module: str = "import"):
    try:
        url = CONFIG["xraydash"]["url"]
        action = "get_export" if module == "export" else "get_import"
        payload = {
            "module": module,
            "action": action,
            "filterMode": "xcont_only",
            "pageSize": -1
        }
        if date_range:
            payload["date_range"] = date_range
        headers = {'Content-Type': 'application/json'}
        
        # Use configurable timeout (default 120s) because xraydashretriever filtered scan can take ~40 seconds
        res = requests.post(url, json=payload, headers=headers, timeout=CONFIG["xraydash"]["timeout"])
        res.raise_for_status()
        data = res.json()
        
        # Extract container numbers missing documents
        missing_docs = set()
        for row in data.get("data", []):
            if row.get("cont_no"):
                missing_docs.add(row["cont_no"].strip())
            if row.get("xcont_no"):
                missing_docs.add(row["xcont_no"].strip())
                
        return {"missing_docs": list(missing_docs), "module": module}
        
    except Exception as e:
        # If xraydashretriever is offline or error occurs, return empty list gracefully
        return {"missing_docs": [], "error": str(e)}


_OCR_CHANNEL_BY_SUFFIX = {
    "1": "front",
    "2": "back",
    "3": "left",
    "4": "right",
    "5": "extra1",
    "6": "extra2",
}
_OCR_MAX_IMAGE_BYTES = 10 * 1024 * 1024


class OCRContainerRequest(BaseModel):
    image_urls: list[str] = Field(default_factory=list)
    active_image_url: Optional[str] = None


def _effective_port(parsed) -> Optional[int]:
    """Return explicit port or standard default port for http/https."""
    if parsed.port is not None:
        return parsed.port
    scheme = (parsed.scheme or "").lower()
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _get_allowed_mdst_origin() -> tuple[str, str, int]:
    base_url = CONFIG.get("mdst", {}).get("base_url", "http://192.111.111.80:6688")
    try:
        parsed = urlparse(base_url)
        port = _effective_port(parsed)
    except ValueError:
        raise HTTPException(status_code=500, detail="Konfigurasi MDST base_url tidak valid.")
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host or port is None:
        raise HTTPException(status_code=500, detail="Konfigurasi MDST base_url tidak valid.")
    return scheme, host, port


def _validate_mdst_image_url(raw_url: str, allowed_scheme: str, allowed_host: str, allowed_port: int) -> str:
    """Enforce strict MDST origin and block path traversal to prevent SSRF."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise HTTPException(status_code=400, detail="URL foto CCR tidak valid.")
    url = raw_url.strip()
    try:
        parsed = urlparse(url)
        port = _effective_port(parsed)
    except ValueError:
        raise HTTPException(status_code=400, detail="URL foto CCR tidak valid.")

    if parsed.username is not None or parsed.password is not None:
        raise HTTPException(status_code=400, detail="URL foto CCR tidak boleh mengandung kredensial.")

    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme != allowed_scheme or host != allowed_host or port != allowed_port:
        raise HTTPException(status_code=400, detail="URL foto CCR harus berasal dari server MDST yang dikonfigurasi.")

    raw_segments = parsed.path.replace("\\", "/").split("/")
    decoded_segments = unquote(parsed.path).replace("\\", "/").split("/")
    if ".." in raw_segments or ".." in decoded_segments:
        raise HTTPException(status_code=400, detail="URL foto CCR mengandung path traversal yang tidak diizinkan.")

    return url


def _infer_ocr_channel(url: str) -> str:
    """Infer OCR camera channel from MDST filename suffix -001..-006."""
    filename = posixpath.basename(unquote(urlparse(url).path))
    match = re.search(r"-00([1-6])\.", filename)
    if not match:
        return ""
    return _OCR_CHANNEL_BY_SUFFIX.get(match.group(1), "")


def _lookup_task_ccr_urls(obj_id: int) -> list[str]:
    """Resolve CCR image URLs from bpm.db and IDR SOAP when caller omits image_urls."""
    conn = None
    container_picno = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id, _id, model FROM Object WHERE id = ?", (obj_id,))
        obj = cursor.fetchone()
        if not obj:
            raise HTTPException(status_code=404, detail="Task not found")
        if (obj["model"] or "").lower() == "container":
            container_picno = obj["_id"]
        else:
            cursor.execute(
                """
                SELECT o._id as container_id
                FROM Link l
                JOIN Object o ON l.objId2 = o.id
                WHERE l.objId1 = ? AND l.model2 = 'container'
                """,
                (obj_id,),
            )
            linked = cursor.fetchone()
            if linked:
                container_picno = linked["container_id"]
    finally:
        if conn:
            conn.close()

    if not container_picno:
        return []
    ips_data, _ = fetch_ips_realtime_data(container_picno)
    return list(ips_data.get("ccr_images") or [])


def _download_mdst_image(url: str, fallback_idx: int) -> Optional[tuple[str, bytes, str]]:
    """Download one CCR image from MDST within the 10 MB per-file safety cap."""
    try:
        with requests.get(url, timeout=5, stream=True) as resp:
            resp.raise_for_status()
            cl_header = resp.headers.get("Content-Length")
            if cl_header:
                try:
                    if int(cl_header) > _OCR_MAX_IMAGE_BYTES:
                        logger.warning(f"Skipping oversized MDST image ({cl_header} bytes): {url}")
                        return None
                except ValueError:
                    pass

            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > _OCR_MAX_IMAGE_BYTES:
                    logger.warning(f"Skipping MDST image exceeding 10MB cap: {url}")
                    return None
                chunks.append(chunk)

            raw_bytes = b"".join(chunks)
            if not raw_bytes:
                return None

            filename = posixpath.basename(unquote(urlparse(url).path)) or f"ccr_{fallback_idx}.jpg"
            content_type = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip() or "image/jpeg"
            return filename, raw_bytes, content_type
    except (requests.RequestException, OSError) as e:
        logger.warning(f"Failed to download MDST CCR image {url}: {e}")
        return None


def _url_at_index(urls: list[str], idx) -> Optional[str]:
    if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(urls):
        return urls[idx]
    return None


def _map_ocr_source_urls(payload: dict, downloaded_urls: list[str]) -> dict:
    """Map upstream source indices back to MDST URLs for viewer navigation."""
    payload["source_url"] = _url_at_index(downloaded_urls, payload.get("source_index"))
    payload["source_url2"] = _url_at_index(downloaded_urls, payload.get("source_index2"))
    alternatives = payload.get("alternatives")
    if isinstance(alternatives, list):
        for alt in alternatives:
            if isinstance(alt, dict):
                alt["source_url"] = _url_at_index(downloaded_urls, alt.get("source_index"))
    return payload


@app.post("/api/tasks/{obj_id}/ocr-container")
def ocr_container_task(obj_id: int, data: Optional[OCRContainerRequest] = None):
    """Proxy task CCR photos from MDST to the stateless OCR service."""
    ocr_cfg = CONFIG.get("ocr_service", {})
    if not ocr_cfg.get("enabled", True):
        raise HTTPException(
            status_code=503,
            detail="Fitur Auto OCR sedang dinonaktifkan di konfigurasi.",
        )

    req = data or OCRContainerRequest()
    urls = list(req.image_urls)
    if not urls:
        urls = _lookup_task_ccr_urls(obj_id)
        if not urls:
            raise HTTPException(status_code=404, detail="Task ini tidak memiliki foto CCR.")

    allowed_scheme, allowed_host, allowed_port = _get_allowed_mdst_origin()
    validated_urls = [
        _validate_mdst_image_url(u, allowed_scheme, allowed_host, allowed_port)
        for u in urls
    ]

    deduped_urls = list(dict.fromkeys(validated_urls))
    try:
        raw_max_images = int(ocr_cfg.get("max_images", 6))
    except (TypeError, ValueError):
        raw_max_images = 6
    max_images = max(1, min(6, raw_max_images))
    target_urls = deduped_urls[:max_images]

    # Prioritize the viewer's active photo on single-container tasks so early-exit checks it first.
    if len(target_urls) < 5 and req.active_image_url:
        active_url = req.active_image_url.strip()
        if active_url in target_urls:
            target_urls.remove(active_url)
            target_urls.insert(0, active_url)

    downloaded_urls: list[str] = []
    files_payload: list[tuple[str, tuple[str, bytes, str]]] = []
    channels_payload: list[tuple[str, str]] = []
    for idx, url in enumerate(target_urls):
        downloaded = _download_mdst_image(url, idx)
        if downloaded is None:
            continue
        filename, raw_bytes, content_type = downloaded
        downloaded_urls.append(url)
        files_payload.append(("files", (filename, raw_bytes, content_type)))
        channels_payload.append(("channels", _infer_ocr_channel(url)))

    if not downloaded_urls:
        raise HTTPException(status_code=502, detail="Gagal mengunduh foto CCR dari MDST.")

    ocr_base = str(ocr_cfg.get("url", "http://192.111.111.42:8081")).rstrip("/")
    try:
        ocr_timeout = float(ocr_cfg.get("timeout", 55))
    except (TypeError, ValueError):
        ocr_timeout = 55.0
    early_exit = bool(ocr_cfg.get("early_exit", True))
    time_budget_sec = max(10, ocr_timeout - 10)
    form_data = channels_payload + [
        ("early_exit", "true" if early_exit else "false"),
        ("time_budget_sec", str(time_budget_sec)),
    ]

    try:
        ocr_resp = requests.post(
            f"{ocr_base}/ocr/container-images",
            files=files_payload,
            data=form_data,
            timeout=ocr_timeout,
        )
    except requests.exceptions.ConnectionError:
        raise HTTPException(
            status_code=503,
            detail="Layanan Auto OCR tidak dapat dijangkau. Periksa service di IPS PC atau isi nomor kontainer secara manual.",
        )
    except requests.exceptions.Timeout:
        raise HTTPException(
            status_code=504,
            detail="Proses Auto OCR melebihi batas waktu. Silakan coba lagi atau isi manual.",
        )
    except requests.exceptions.RequestException as e:
        raise HTTPException(
            status_code=502,
            detail=f"Gagal menghubungi layanan Auto OCR: {e}",
        )

    if ocr_resp.status_code >= 400:
        detail = f"Layanan Auto OCR mengembalikan status {ocr_resp.status_code}."
        try:
            err_json = ocr_resp.json()
            if isinstance(err_json, dict) and err_json.get("detail"):
                detail = str(err_json["detail"])
        except ValueError:
            if ocr_resp.text:
                detail = ocr_resp.text[:200]
        status_out = ocr_resp.status_code if ocr_resp.status_code < 500 or ocr_resp.status_code in (503, 504) else 502
        raise HTTPException(status_code=status_out, detail=detail)

    try:
        result = ocr_resp.json()
    except ValueError:
        raise HTTPException(status_code=502, detail="Respons layanan Auto OCR bukan JSON yang valid.")

    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail="Format respons layanan Auto OCR tidak sesuai.")

    return _map_ocr_source_urls(result, downloaded_urls)

# --- Serve Frontend (Dashboard) ---
if getattr(sys, 'frozen', False):
    application_path = os.path.dirname(sys.executable)
else:
    application_path = os.path.dirname(os.path.abspath(__file__))

# Search for frontend folder in multiple locations (works for both .py and .exe)
frontend_path = None
_search_dir = application_path
for _ in range(5):  # search up to 5 levels up
    candidate = os.path.join(_search_dir, "frontend")
    if os.path.isdir(candidate) and os.path.isfile(os.path.join(candidate, "index.html")):
        frontend_path = os.path.abspath(candidate)
        break
    _search_dir = os.path.dirname(_search_dir)

if frontend_path:
    print(f"Frontend found at: {frontend_path}")
else:
    print(f"Warning: Frontend directory not found (searched from {application_path})")

class CachedStaticFiles(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        # Tambahkan instruksi ke browser untuk menyimpan aset (JS/CSS) selama 1 jam
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response

@app.get("/api/config")
def get_public_config():
    return {
        "mdst_base_url": CONFIG.get("mdst", {}).get("base_url", "http://192.111.111.80:6688")
    }

if frontend_path and os.path.exists(frontend_path):
    app.mount("/dashboard", CachedStaticFiles(directory=frontend_path, html=True), name="frontend")
    
    @app.get("/")
    def root():
        return RedirectResponse(url="/dashboard/index.html")


if __name__ == "__main__":
    import uvicorn
    import sys
    
    # Fix for PyInstaller --noconsole 'NoneType' object has no attribute 'isatty'
    if sys.stdout is None:
        class DummyStream:
            def write(self, *args, **kwargs): pass
            def flush(self, *args, **kwargs): pass
            def isatty(self): return False
        sys.stdout = DummyStream()
    if sys.stderr is None:
        sys.stderr = DummyStream()

    uvicorn.run(app, host=SERVER_HOST, port=SERVER_PORT, log_config=None)
