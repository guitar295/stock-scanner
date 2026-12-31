"""
DASHBOARD SERVER
"""
from __future__ import annotations
from flask import Flask, jsonify, Response, request, session, send_from_directory
from functools import wraps
from io import BytesIO
from pathlib import Path
import gzip
import hmac
import json
import math
import os, re
import requests
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import pytz
import pandas as pd

TZ_VN = pytz.timezone('Asia/Ho_Chi_Minh')
app = Flask(__name__)
app.secret_key = os.environ.get("DASHBOARD_SECRET_KEY", "change-this-dashboard-secret-key")
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024

_GZIP_MIN_BYTES = 500

@app.after_request
def _static_cache_headers(response):
    """File tĩnh /static cache cứng 7 ngày (đổi version lib thì đổi tên file).
    Riêng icon/manifest đổi thường xuyên hơn nên dùng no-cache, revalidate qua ETag."""
    if request.path.startswith("/static/"):
        _ICON_STATIC_FILES = (
            "favicon-32.png", "favicon-16.png", "favicon.ico",
            "apple-touch-icon.png", "icon-192.png", "icon-512.png",
            "manifest.json",
        )
        if request.path.rsplit("/", 1)[-1] in _ICON_STATIC_FILES:
            response.headers["Cache-Control"] = "no-cache"
        else:
            response.headers["Cache-Control"] = "public, max-age=604800, immutable"
    return response

@app.route("/favicon.ico")
def _serve_root_favicon():
    """Safari tự dò GET /favicon.ico ở gốc domain, độc lập thẻ <link rel="icon">.
    Path này không đi qua hook _static_cache_headers nên set no-cache thủ công."""
    resp = send_from_directory(app.static_folder, "favicon.ico")
    resp.headers["Cache-Control"] = "no-cache"
    return resp

_LWC_JS_CACHE = None

@app.route("/static/lightweight-charts.min.js")
def _serve_lwc_js():
    """Đè route /static mặc định: send_from_directory dùng direct_passthrough
    khiến hook _gzip_response bỏ qua. Đọc file vào RAM 1 lần để nén được."""
    global _LWC_JS_CACHE
    if _LWC_JS_CACHE is None:
        with open(os.path.join(app.static_folder, "lightweight-charts.min.js"), "rb") as f:
            _LWC_JS_CACHE = f.read()
    return Response(_LWC_JS_CACHE, content_type="application/javascript; charset=utf-8")

@app.after_request
def _gzip_response(response):
    """Nén gzip response JSON/HTML khi trình duyệt hỗ trợ (giảm ~70-80% payload)."""
    if "gzip" not in (request.headers.get("Accept-Encoding", "") or "").lower():
        return response
    if response.direct_passthrough or response.headers.get("Content-Encoding"):
        return response
    data = response.get_data()
    if len(data) < _GZIP_MIN_BYTES:
        return response
    buf = BytesIO()
    with gzip.GzipFile(mode="wb", fileobj=buf, compresslevel=6) as gz:
        gz.write(data)
    compressed = buf.getvalue()
    if len(compressed) >= len(data):
        return response
    response.set_data(compressed)
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(compressed))
    vary = response.headers.get("Vary", "")
    if "Accept-Encoding" not in vary:
        response.headers["Vary"] = (vary + ", Accept-Encoding").lstrip(", ")
    return response

@app.after_request
def _cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, PUT, DELETE"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With"
    return response

@app.route("/", defaults={"path": ""}, methods=["OPTIONS"])
@app.route("/<path:path>", methods=["OPTIONS"])
def handle_options(path=""):
    resp = Response()
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, PUT, DELETE"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With"
    return resp

_get_alerted_today = None
_get_momentum_today = None
_get_attent_today = None
_get_breakvol_today = None
_get_signal_session_date = None
_get_history_cache = None
_get_rs_universe_symbols = None
_cache_lock = None
_fetch_heatmap_fn = None
_extra_quote_fn = None
_fetch_market_health_fn = None
_vol_forecast_fn = None
_calc_vpa_flag_fn = None
_sync_heatmap_fn = None
_signal_emoji = {}
_signal_rank = {}

_heatmap_cache = {"data": {}, "ts": "", "updated_at": 0}
_heatmap_lock = threading.Lock()
HEATMAP_LIVE_TTL_SEC = 5
HEATMAP_TTL_SEC = 120

_extra_quote_cache = {}
_extra_quote_lock = threading.Lock()
EXTRA_QUOTE_TTL_SEC = 20
EXTRA_QUOTE_MAX_SYMS = 15
MARKET_HEALTH_TTL_SEC = 120
SIGNAL_TTL_SEC = 10

_market_health_cache = {"data": {}, "updated_at": 0, "pending_refresh": False}
_market_health_lock = threading.Lock()

_rs_score_cache = {"scores": {}, "asof": None}
_rs_score_lock = threading.Lock()
_RS_EXCLUDE_SYMBOLS = {"VNINDEX", "VN30", "HNX", "UPCOM"}
_RS_LOOKBACK_WEIGHTS = ((10, 0.5), (20, 0.3), (50, 0.2))
_RS_REQUIRED_BARS = max(days for days, _ in _RS_LOOKBACK_WEIGHTS) + 1
_RS_SMOOTH_DAYS = 5
_RS_RAW_TAIL_DAYS = 10
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_DATA_DIR = os.path.join(_BASE_DIR, "data", "trade-journal")
_env_data_dir = os.environ.get("DASHBOARD_DATA_DIR")
if _env_data_dir and (_env_data_dir != "/data/trade-journal" or os.path.exists("/data/trade-journal")):
    _DASHBOARD_DATA_DIR = _env_data_dir
else:
    _DASHBOARD_DATA_DIR = _DEFAULT_DATA_DIR
os.makedirs(_DASHBOARD_DATA_DIR, exist_ok=True)

_RS_SCORE_CACHE_FILE = os.environ.get("RS_SCORE_CACHE_FILE", os.path.join(_DASHBOARD_DATA_DIR, "rs_score_cache.json"))
_MARKET_HEALTH_CACHE_FILE = os.environ.get("MARKET_HEALTH_CACHE_FILE", os.path.join(_DASHBOARD_DATA_DIR, "market_health.json"))
_HEATMAP_CACHE_FILE = os.path.join(_DASHBOARD_DATA_DIR, "heatmap.json")
_STOCK_INFO_CACHE_FILE = os.path.join(_DASHBOARD_DATA_DIR, "stock_info_cache.json")
_stock_info_cache: dict = {"date": None, "symbols": {}}
_stock_info_lock, _stock_info_fetching = threading.Lock(), set()

def _save_market_health_to_disk():
    try:
        os.makedirs(os.path.dirname(_MARKET_HEALTH_CACHE_FILE), exist_ok=True)
        tmp_path = _MARKET_HEALTH_CACHE_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(_market_health_cache, f, ensure_ascii=False)
        os.replace(tmp_path, _MARKET_HEALTH_CACHE_FILE)
    except Exception as e:
        print(f"  [Dashboard] ⚠️  Lưu HEALTH cache xuống đĩa lỗi: {e}")

def _load_market_health_from_disk():
    try:
        with open(_MARKET_HEALTH_CACHE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict) and saved.get("data", {}).get("ok"):
            _market_health_cache["data"] = saved["data"]
            _market_health_cache["updated_at"] = saved.get("updated_at", 0)
            age_min = (time.time() - _market_health_cache["updated_at"]) / 60
            print(f"  [Dashboard] ✅ Nạp lại HEALTH cache từ đĩa (cũ {age_min:.1f} phút).")
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"  [Dashboard] ⚠️  Nạp HEALTH cache từ đĩa lỗi: {e}")

def _save_heatmap_to_disk():
    try:
        tmp_path = _HEATMAP_CACHE_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(_heatmap_cache, f, ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp_path, _HEATMAP_CACHE_FILE)
    except Exception:
        pass

def _load_heatmap_from_disk():
    try:
        if os.path.isfile(_HEATMAP_CACHE_FILE):
            with open(_HEATMAP_CACHE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict) and saved.get("data"):
                _heatmap_cache["data"] = saved["data"]
                _heatmap_cache["updated_at"] = saved.get("updated_at", 0)
                _heatmap_cache["ts"] = saved.get("ts", "")
                print(f"  [Dashboard] ✅ Nạp lại HEATMAP cache từ đĩa: {len(saved['data'])} mã.")
    except Exception:
        pass


def _refresh_market_health(force: bool = False) -> dict:
    """Chỉ đọc dữ liệu JSON/RAM trả về tức thì. Nếu force=True thì tính ép buộc."""
    if force and _fetch_market_health_fn:
        try:
            data = _fetch_market_health_fn()
            with _market_health_lock:
                if data and data.get("ok"):
                    _market_health_cache["data"] = data
                    _market_health_cache["updated_at"] = time.time()
                    _market_health_cache["pending_refresh"] = False
                    _save_market_health_to_disk()
        except Exception:
            pass
    with _market_health_lock:
        return _market_health_cache["data"]


def warm_market_health_cache(verbose: bool = False):
    """Chủ động tính HEALTH ngay sau khi history_cache load xong."""
    data = _refresh_market_health(force=True)
    ok = bool(data.get("ok"))
    if verbose or not ok:
        print(f"  [Dashboard] {'✅' if ok else '⚠️ '} Warm HEALTH cache: "
              f"{'OK' if ok else data.get('message', 'lỗi không xác định')}")
    return data

def _rs_universe_set():
    if not _get_rs_universe_symbols:
        return None
    try:
        return {str(sym).upper() for sym in (_get_rs_universe_symbols() or [])}
    except Exception as e:
        print(f"  [Dashboard] ⚠️  Lấy danh sách RS universe lỗi (bỏ qua): {e}")
        return None


def _filter_rs_scores(scores: dict, rs_universe=None) -> dict:
    if not isinstance(scores, dict):
        return {}
    if rs_universe is None:
        rs_universe = _rs_universe_set()
    filtered = {}
    for sym, val in scores.items():
        sym_key = str(sym).upper()
        if sym_key in _RS_EXCLUDE_SYMBOLS or (rs_universe is not None and sym_key not in rs_universe):
            continue
        try:
            filtered[sym_key] = int(round(float(val)))
        except (TypeError, ValueError):
            continue
    return filtered


def _save_rs_scores_to_disk():
    try:
        cache_dir = os.path.dirname(_RS_SCORE_CACHE_FILE)
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
        tmp_path = _RS_SCORE_CACHE_FILE + ".tmp"
        with _rs_score_lock:
            payload = {
                "scores": _rs_score_cache["scores"],
                "asof": _rs_score_cache["asof"],
                "saved_at": datetime.now(TZ_VN).isoformat(),
            }
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp_path, _RS_SCORE_CACHE_FILE)
    except Exception as e:
        print(f"  [Dashboard] ⚠️  Lưu RS cache xuống đĩa lỗi (bỏ qua): {e}")


def _load_rs_scores_from_disk():
    try:
        with open(_RS_SCORE_CACHE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        scores = saved.get("scores", {}) if isinstance(saved, dict) else {}
        if isinstance(scores, dict) and scores:
            clean_scores = _filter_rs_scores(scores)
            if clean_scores:
                with _rs_score_lock:
                    _rs_score_cache["scores"] = clean_scores
                    _rs_score_cache["asof"] = saved.get("asof")
                print(f"  [Dashboard] ✅ Nạp lại RS cache từ đĩa: {len(clean_scores)} mã"
                      f"{' @ ' + str(saved.get('asof')) if saved.get('asof') else ''}.")
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"  [Dashboard] ⚠️  Nạp RS cache từ đĩa lỗi (bỏ qua): {e}")


_disk_caches_loaded = False
def load_persisted_caches():
    global _disk_caches_loaded
    if _disk_caches_loaded:
        return
    _load_market_health_from_disk()
    _load_heatmap_from_disk()
    _load_rs_scores_from_disk()
    _load_stock_info_from_disk()
    _disk_caches_loaded = True

VND_BASE = "https://api-finfo.vndirect.com.vn/v4"
VND_RATIO_CODES = {
    "pe": "PRICE_TO_EARNINGS",
    "pb": "PRICE_TO_BOOK",
    "ma50": "OVER_MA50D_PCT_CR",
    "ma200": "OVER_MA200D_PCT_CR",
}
VND_TTL_SEC = 120
_vnd_cache: dict = {}
_vnd_lock = threading.Lock()


def _vnd_fetch_json(url, referer="https://dstock.vndirect.com.vn/du-lieu-thi-truong/dinh-gia-thi-truong"):
    resp = requests.get(url, timeout=20, headers={
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json,text/plain,*/*",
        "Origin": "https://dstock.vndirect.com.vn",
        "Referer": referer,
    })
    resp.raise_for_status()
    return resp.json()


def _vnd_ratio_data(ratio_code, from_date):
    url = (
        f"{VND_BASE}/ratios"
        f"?q=ratioCode:{ratio_code}~code:VNINDEX~reportDate:gte:{from_date}"
        "&sort=reportDate:desc&size=10000&fields=value,reportDate"
    )
    return _vnd_fetch_json(url).get("data", [])


def _vnd_price_data(from_date):
    url = (
        f"{VND_BASE}/vnmarket_prices"
        f"?q=code:vnindex~date:gte:{from_date}"
        "&sort=date:desc&size=10000&fields=close,date"
    )
    return _vnd_fetch_json(url).get("data", [])


def _vnd_price_by_date(from_date):
    return {
        item["date"]: float(item["close"])
        for item in _vnd_price_data(from_date)
        if item.get("date") and item.get("close") is not None
    }


def _vnd_valuation_rows(metric, from_date):
    ratio_code = VND_RATIO_CODES.get(metric, VND_RATIO_CODES["pe"])
    prices = _vnd_price_by_date(from_date)
    rows = []
    for item in _vnd_ratio_data(ratio_code, from_date):
        date = item.get("reportDate")
        if date in prices and item.get("value") is not None:
            rows.append({"date": date, "value": float(item["value"]), "index": prices[date]})
    rows.sort(key=lambda row: row["date"])
    return rows


def _vnd_allocation_rows(from_date):
    prices = _vnd_price_by_date(from_date)
    ma50 = {
        item["reportDate"]: float(item["value"]) * 100
        for item in _vnd_ratio_data(VND_RATIO_CODES["ma50"], from_date)
        if item.get("reportDate") and item.get("value") is not None
    }
    ma200 = {
        item["reportDate"]: float(item["value"]) * 100
        for item in _vnd_ratio_data(VND_RATIO_CODES["ma200"], from_date)
        if item.get("reportDate") and item.get("value") is not None
    }
    dates = sorted(set(prices) & set(ma50) & set(ma200))
    return [
        {"date": date, "index": prices[date], "ma50": ma50[date], "ma200": ma200[date]}
        for date in dates
    ]


def _vnd_cached_rows(cache_key, getter):
    """Cache theo key trong RAM (TTL VND_TTL_SEC); fallback dữ liệu cũ khi nguồn lỗi/rỗng."""
    now = time.time()
    with _vnd_lock:
        cached = _vnd_cache.get(cache_key)
        if cached and now - cached.get("updated_at", 0) < VND_TTL_SEC:
            return cached["rows"]
        stale = cached["rows"] if cached else None
        _vnd_cache[cache_key] = {"rows": stale or [], "updated_at": now - VND_TTL_SEC + 25}
    err = None
    try:
        rows = getter()
    except Exception as e:
        rows, err = None, e
    with _vnd_lock:
        if rows:
            _vnd_cache[cache_key] = {"rows": rows, "updated_at": time.time()}
            return rows
        if stale:
            _vnd_cache[cache_key] = {"rows": stale, "updated_at": time.time() - VND_TTL_SEC + 30}
            return stale
        _vnd_cache.pop(cache_key, None)
    if err is not None:
        raise err
    return rows


@app.route("/api/market_liquidity")
def api_market_liquidity():
    try:
        data = _vnd_cached_rows("cafef_liquidity", lambda: requests.get("https://msh-appdata.cafef.vn/rest-api/api/v1/Liquidity/HOSE", timeout=5, headers={"User-Agent": "Mozilla/5.0"}).json())
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 502

@app.route("/api/market_impact")
def api_market_impact():
    try:
        data = _vnd_cached_rows("cafef_impact", lambda: requests.get("https://msh-appdata.cafef.vn/rest-api/api/v1/MarketLeaderGroup?centerId=1&take=8", timeout=5, headers={"User-Agent": "Mozilla/5.0"}).json())
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 502

def _fetch_vps_indices():
    try:
        r1 = requests.get("https://bgapidatafeed.vps.com.vn/getlistindexdetail/10,11,02,03", timeout=5, headers={"User-Agent": "Mozilla/5.0"}).json()
        r2 = requests.get("https://histdatafeed.vps.com.vn/tradingview/historiesnearest?symbols=VNINDEX,VN30,HNX,UPCOM&props=c,v,t&resolution=1", timeout=5, headers={"User-Agent": "Mozilla/5.0"}).json()
        mapping = {"10": "VNINDEX", "11": "VN30", "02": "HNX", "03": "UPCOM"}
        results = {}
        for d in r1:
            mc = d.get("mc")
            if mc not in mapping: continue
            sym = mapping[mc]
            ref = d.get("oIndex", 0)
            score = d.get("cIndex", 0)
            total_val = d.get("value", 0) / 1000.0
            hist = r2.get(sym, {})
            closes = hist.get("c", [])
            vols = hist.get("v", [])
            results[sym] = {
                "score": score,
                "ref": ref,
                "totalValue": total_val,
                "closes": closes,
                "vols": vols
            }
        return {"value": results}
    except Exception as e:
        return {}

@app.route("/api/market_indices")
def api_market_indices():
    try:
        data = _vnd_cached_rows("vps_indices", _fetch_vps_indices)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 502

@app.route("/api/market_valuation")

def api_vndirect_valuation():
    metric = (request.args.get("metric") or "pe").lower()
    if metric not in ("pe", "pb"):
        metric = "pe"
    from_date = request.args.get("from") or "2015-01-01"
    cache_key = f"valuation:{metric}:{from_date}"
    try:
        rows = _vnd_cached_rows(cache_key, lambda: _vnd_valuation_rows(metric, from_date))
        return jsonify({
            "ok": True, "kind": metric,
            "from": rows[0]["date"] if rows else from_date,
            "to": rows[-1]["date"] if rows else from_date,
            "rows": rows,
        })
    except Exception as e:
        print(f"  [Dashboard] ❌ Fetch VNDIRECT định giá lỗi: {e}")
        return jsonify({"ok": False, "message": str(e), "rows": []}), 502


@app.route("/api/market_allocation")
def api_vndirect_allocation():
    from_date = request.args.get("from") or "2015-01-01"
    cache_key = f"allocation:{from_date}"
    try:
        rows = _vnd_cached_rows(cache_key, lambda: _vnd_allocation_rows(from_date))
        return jsonify({
            "ok": True, "kind": "allocation",
            "from": rows[0]["date"] if rows else from_date,
            "to": rows[-1]["date"] if rows else from_date,
            "rows": rows,
        })
    except Exception as e:
        print(f"  [Dashboard] ❌ Fetch VNDIRECT phân bổ thị trường lỗi: {e}")
        return jsonify({"ok": False, "message": str(e), "rows": []}), 502


_VND_FOREIGN_CODES = "STOCK_HNX,STOCK_UPCOM,STOCK_HOSE,ETF_HOSE,IFC_HOSE"
_VND_PROPRIETARY_CODES = "HNX,VNINDEX,UPCOM"
_VND_FLOW_SESSIONS = 130


def _vnd_sum_flow_by_date(items, date_key, buy_value_key, sell_value_key, buy_vol_key, sell_vol_key):
    grouped = {}
    for item in items:
        row_date = item.get(date_key)
        if not row_date:
            continue
        row = grouped.setdefault(row_date, {"date": row_date, "netValue": 0.0})
        buy_value = float(item.get(buy_value_key) or 0)
        sell_value = float(item.get(sell_value_key) or 0)
        row["netValue"] += float(item.get("netVal") or (buy_value - sell_value))

    rows = []
    for row in grouped.values():
        rows.append({"date": row["date"], "netValueBn": row["netValue"] / 1e9})
    rows.sort(key=lambda row: row["date"])
    return rows


def _vnd_foreign_flow_rows():
    url = f"{VND_BASE}/foreigns?q=code:{_VND_FOREIGN_CODES}&sort=tradingDate&size=900"
    items = _vnd_fetch_json(
        url, referer="https://dstock.vndirect.com.vn/market-watch/daily-trade-foreign"
    ).get("data", [])
    rows = _vnd_sum_flow_by_date(items, "tradingDate", "buyVal", "sellVal", "buyVol", "sellVol")
    return rows[-_VND_FLOW_SESSIONS:]


def _vnd_proprietary_flow_rows(from_date):
    url = (
        f"{VND_BASE}/proprietary_trading"
        f"?q=code:{_VND_PROPRIETARY_CODES}~date:gte:{from_date}"
        "&sort=date:desc&size=1500"
    )
    items = _vnd_fetch_json(
        url, referer="https://dstock.vndirect.com.vn/market-watch/daily-trade-proprietary"
    ).get("data", [])
    rows = _vnd_sum_flow_by_date(items, "date", "buyingVal", "sellingVal", "buyingVol", "sellingVol")
    return rows[-_VND_FLOW_SESSIONS:]


@app.route("/api/foreign_flow")
def api_foreign_flow():
    try:
        rows = _vnd_cached_rows("foreign_flow", _vnd_foreign_flow_rows)
        return jsonify({
            "ok": True,
            "from": rows[0]["date"] if rows else "",
            "to": rows[-1]["date"] if rows else "",
            "rows": rows,
        })
    except Exception as e:
        print(f"  [Dashboard] ❌ Fetch dữ liệu khối ngoại lỗi: {e}")
        return jsonify({"ok": False, "message": str(e), "rows": []}), 502


@app.route("/api/proprietary_flow")
def api_proprietary_flow():
    from_date = request.args.get("from") or (datetime.now(TZ_VN).date() - timedelta(days=182)).isoformat()
    cache_key = f"proprietary_flow:{from_date}"
    try:
        rows = _vnd_cached_rows(cache_key, lambda: _vnd_proprietary_flow_rows(from_date))
        return jsonify({
            "ok": True,
            "from": rows[0]["date"] if rows else from_date,
            "to": rows[-1]["date"] if rows else from_date,
            "rows": rows,
        })
    except Exception as e:
        print(f"  [Dashboard] ❌ Fetch dữ liệu tự doanh lỗi: {e}")
        return jsonify({"ok": False, "message": str(e), "rows": []}), 502


def _save_stock_info_to_disk():
    try:
        tmp = _STOCK_INFO_CACHE_FILE + ".tmp"; os.makedirs(os.path.dirname(_STOCK_INFO_CACHE_FILE), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 4, "date": _stock_info_cache.get("date"), "bl_month": _stock_info_cache.get("bl_month"), "updated_at": datetime.now(TZ_VN).strftime('%Y-%m-%d %H:%M:%S'), "symbols": _stock_info_cache.get("symbols", {})}, f, ensure_ascii=False)
        os.replace(tmp, _STOCK_INFO_CACHE_FILE)
    except Exception as e: print(f"  [Dashboard] ⚠️  Lưu STOCK_INFO cache xuống đĩa lỗi: {e}")

def _load_stock_info_from_disk():
    try:
        if not os.path.isfile(_STOCK_INFO_CACHE_FILE): return
        with open(_STOCK_INFO_CACHE_FILE, "r", encoding="utf-8") as f: saved = json.load(f)
        if isinstance(saved, dict) and saved.get("version") == 4 and saved.get("symbols"):
            with _stock_info_lock: _stock_info_cache["date"], _stock_info_cache["bl_month"], _stock_info_cache["symbols"] = saved.get("date"), saved.get("bl_month"), saved.get("symbols", {})
            d_str = saved.get("date") or ""; print(f"  [Dashboard] ✅ Nạp lại STOCK_INFO cache từ đĩa: {len(saved['symbols'])} mã" + (f" (phiên {d_str})" if d_str else "") + ".")
    except Exception as e: print(f"  [Dashboard] ⚠️  Nạp STOCK_INFO cache từ đĩa lỗi: {e}")

_VND_DAILY_RATIOS = "MARKETCAP,PRICE_TO_EARNINGS,PRICE_TO_BOOK,BETA,FREEFLOAT,FOREIGN_OWNERSHIP"
_VND_QUARTER_RATIOS = "EPS_TR,ROAE_TR_AVG5Q,ROAA_TR_AVG5Q,NET_MARGIN_TR"
def _fetch_single_stock_info(sym, need_bl=False):
    bl_text = ""
    if need_bl:
        for _ in range(3):
            try:
                time.sleep(0.08); d = _vnd_fetch_json(f"{VND_BASE}/company_notes?q=code:{sym}~locale:VN").get("data", [])
                if d and isinstance(d, list): raw = d[0].get("businessMarket") or ""; bl_text = re.sub(r'<[^>]+>', '', re.sub(r'<br\s*/?>', '\n', raw, flags=re.I)).replace('\r', '').strip()
                if bl_text: break
            except Exception: time.sleep(0.2)
    for att in range(2):
        try:
            time.sleep(0.08 if att == 0 else 0.35); rf = _vnd_fetch_json(f"{VND_BASE}/foreigns?q=code:{sym}&sort=tradingDate:desc&size=15").get("data", [])
            rr = _vnd_fetch_json(f"{VND_BASE}/ratios?q=code:{sym}~ratioCode:{_VND_DAILY_RATIOS}&sort=reportDate:desc&size=30").get("data", []) + _vnd_fetch_json(f"{VND_BASE}/ratios?q=code:{sym}~ratioCode:{_VND_QUARTER_RATIOS}&sort=reportDate:desc&size=16").get("data", []); f10d = [{"date": str(r.get("tradingDate") or ""), "netVal": float(r.get("netVal") or 0.0), "buyVal": float(r.get("buyVal") or r.get("buyingVal") or 0.0), "sellVal": float(r.get("sellVal") or r.get("sellingVal") or 0.0)} for r in reversed(rf)]; rm = {}
            for it in rr:
                c = it.get("ratioCode")
                if c and c not in rm and it.get("value") is not None:
                    try: rm[c] = float(it["value"])
                    except (ValueError, TypeError): pass
            cap = rm.get("MARKETCAP"); cap_t = round(cap / 1e9) if (cap and cap > 1e6) else (round(cap) if cap else None)
            return {"ratios": {"pe": round(rm["PRICE_TO_EARNINGS"], 2) if "PRICE_TO_EARNINGS" in rm else None, "pb": round(rm["PRICE_TO_BOOK"], 2) if "PRICE_TO_BOOK" in rm else None, "eps": round(rm["EPS_TR"], 0) if "EPS_TR" in rm else None, "roe": round(rm["ROAE_TR_AVG5Q"] * 100, 1) if "ROAE_TR_AVG5Q" in rm else None, "roa": round(rm["ROAA_TR_AVG5Q"] * 100, 1) if "ROAA_TR_AVG5Q" in rm else None, "beta": round(rm["BETA"], 2) if "BETA" in rm else None, "ff": round(rm["FREEFLOAT"] * 100, 1) if "FREEFLOAT" in rm else None, "fo": round(rm["FOREIGN_OWNERSHIP"] * 100, 1) if "FOREIGN_OWNERSHIP" in rm else None, "cap": cap_t, "nm": round(rm["NET_MARGIN_TR"] * 100, 1) if "NET_MARGIN_TR" in rm else None}, "foreign_10d": f10d, "bl": bl_text}
        except Exception:
            if att == 1: return None

def warm_stock_info_cache(symbols=None, force=False):
    today_dt = datetime.now(TZ_VN); today_str, now_time, cur_m = today_dt.strftime('%Y-%m-%d'), int(today_dt.strftime("%H%M%S")), today_dt.strftime('%Y-%m')
    with _stock_info_lock: c_date, c_bl_m, cur_syms = _stock_info_cache.get("date"), _stock_info_cache.get("bl_month"), _stock_info_cache.get("symbols", {})
    if not (force or not c_date or (today_str > c_date and now_time >= 83000)): return
    raw = symbols if symbols is not None else (_get_rs_universe_symbols() if _get_rs_universe_symbols else []); syms = [s for s in (raw or []) if s not in _RS_EXCLUDE_SYMBOLS and "INDEX" not in s]
    if not syms: return
    need_bl = force or (c_bl_m != cur_m); t0 = time.time(); print(f"  [Dashboard] 🌐 Nạp STOCK_INFO cache đa luồng [8 luồng, 0.08s]: {len(syms)} mã...")
    from concurrent.futures import ThreadPoolExecutor; res = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_fetch_single_stock_info, s, need_bl): s for s in syms}
        for fut in futs:
            try: (res.__setitem__(futs[fut], v) if (v := fut.result()) else None)
            except Exception: pass
    if len(res) < len(syms):
        for s in [x for x in syms if x not in res]: v = _fetch_single_stock_info(s, need_bl); (res.__setitem__(s, v) if v else None)
    if res:
        with _stock_info_lock:
            for s, item in res.items():
                if not item.get("bl") and _stock_info_cache.get("symbols", {}).get(s, {}).get("bl"): item["bl"] = _stock_info_cache["symbols"][s]["bl"]
            _stock_info_cache["date"] = today_str; (None if not need_bl else _stock_info_cache.__setitem__("bl_month", cur_m)); _stock_info_cache["symbols"] = res
        _save_stock_info_to_disk(); print(f"  [Dashboard] ✅ Đã lưu STOCK_INFO cache xuống đĩa: {len(res)}/{len(syms)} mã (xong trong {time.time() - t0:.1f}s).")
    else: print("  [Dashboard] ⚠️ Kéo mới STOCK_INFO từ VNDirect thất bại → Giữ nguyên cache cũ từ đĩa.")

@app.route("/api/stock_info/<symbol>")
def api_stock_info(symbol):
    sym = (symbol or "").upper().strip()
    if not sym or not sym.isalnum(): return jsonify({"ok": False})
    if sym in _RS_EXCLUDE_SYMBOLS or "INDEX" in sym: return jsonify({"ok": True, "symbol": sym, "is_index": True, "ratios": {}, "foreign_10d": [], "bl": ""})
    with _stock_info_lock:
        cached = _stock_info_cache.get("symbols", {}).get(sym)
        if cached and "beta" in cached.get("ratios", {}): return jsonify({"ok": True, "symbol": sym, "ratios": cached.get("ratios", {}), "foreign_10d": cached.get("foreign_10d", []), "bl": cached.get("bl", "")})
        already = sym in _stock_info_fetching; (None if already else _stock_info_fetching.add(sym))
    if already:
        for _ in range(25):
            time.sleep(0.1)
            with _stock_info_lock: cached = _stock_info_cache.get("symbols", {}).get(sym)
            if cached and "beta" in cached.get("ratios", {}): return jsonify({"ok": True, "symbol": sym, "ratios": cached.get("ratios", {}), "foreign_10d": cached.get("foreign_10d", []), "bl": cached.get("bl", "")})
        return jsonify({"ok": False, "symbol": sym, "ratios": {}, "foreign_10d": [], "bl": ""})
    try: info = _fetch_single_stock_info(sym, need_bl=True)
    finally: _stock_info_fetching.discard(sym)
    if info:
        with _stock_info_lock: _stock_info_cache.setdefault("symbols", {})[sym] = info; return jsonify({"ok": True, "symbol": sym, "ratios": info.get("ratios", {}), "foreign_10d": info.get("foreign_10d", []), "bl": info.get("bl", "")})
    return jsonify({"ok": False, "symbol": sym, "ratios": {}, "foreign_10d": [], "bl": ""})

@app.route("/api/stock_info_all")
def api_stock_info_all():
    if not hasattr(api_stock_info_all, "_mb"): setattr(api_stock_info_all, "_mb", print("  [Dashboard] ✅ Trình duyệt đã nạp STOCK_INFO từ RAM máy chủ."))
    with _stock_info_lock: return jsonify({"ok": True, "symbols": _stock_info_cache.get("symbols", {})})

@app.route("/api/stock_foreign_10d/<symbol>")
def api_stock_foreign_10d(symbol):
    sym = (symbol or "").upper().strip()
    if not sym or not sym.isalnum(): return jsonify({"data": []})
    with _stock_info_lock:
        if cf := _stock_info_cache.get("symbols", {}).get(sym, {}).get("foreign_10d"): return jsonify({"data": cf})
    is_idx, now, ck = (sym in _RS_EXCLUDE_SYMBOLS or "INDEX" in sym), time.time(), f"f10d_{sym}"
    if is_idx and ck in _vnd_cache and (now - _vnd_cache[ck]["ts"] < 300):
        with _vnd_lock: return jsonify({"data": _vnd_cache[ck]["data"]})
    try:
        rows = _vnd_fetch_json(f"{VND_BASE}/foreigns?q=code:{sym}&sort=tradingDate:desc&size=15").get("data", [])
        out = [{"date": str(r.get("tradingDate") or ""), "netVal": float(r.get("netVal") or 0.0), "buyVal": float(r.get("buyVal") or r.get("buyingVal") or 0.0), "sellVal": float(r.get("sellVal") or r.get("sellingVal") or 0.0)} for r in reversed(rows)]
        with (_vnd_lock if is_idx else _stock_info_lock): (_vnd_cache.__setitem__(ck, {"data": out, "ts": now}) if is_idx else _stock_info_cache.setdefault("symbols", {}).setdefault(sym, {}).__setitem__("foreign_10d", out))
        return jsonify({"data": out})
    except Exception: return jsonify({"data": []})

# --- MARKET NEWS (VNDirect + CafeF + RSS — cụm độc lập) ---
from concurrent.futures import ThreadPoolExecutor as _NewsPool
from email.utils import parsedate_to_datetime as _news_rfc2822
from urllib.parse import urljoin as _news_urljoin, urlparse as _news_urlparse
import html as _html_mod, ipaddress, socket

_NEWS_TTL = 180
_NEWS_RSS_SOURCES = (
    ("cafef_stock", "CafeF", "https://cafef.vn/thi-truong-chung-khoan.rss", "corporate"), ("cafef_corp", "CafeF", "https://cafef.vn/doanh-nghiep.rss", "corporate"),
    ("cafef_macro", "CafeF", "https://cafef.vn/vi-mo-dau-tu.rss", "macro"), ("vneco_stock", "VnEconomy", "https://vneconomy.vn/chung-khoan.rss", "corporate"),
    ("vs_stock", "Vietstock", "https://vietstock.vn/830/chung-khoan/co-phieu.rss", "corporate"), ("vs_earn", "Vietstock", "https://vietstock.vn/737/doanh-nghiep/hoat-dong-kinh-doanh.rss", "earnings"),
    ("vs_div", "Vietstock", "https://vietstock.vn/738/doanh-nghiep/co-tuc.rss", "dividends"), ("vs_macro", "Vietstock", "https://vietstock.vn/761/kinh-te/vi-mo.rss", "macro"),
    ("vs_global", "Vietstock", "https://vietstock.vn/773/the-gioi/chung-khoan-the-gioi.rss", "macro"), ("vne_biz", "VnExpress", "https://vnexpress.net/rss/kinh-doanh.rss", "macro"),
)
_NEWS_STOP = frozenset({"USD","VND","EUR","JPY","CNY","GDP","CPI","PMI","FDI","ODA","FED","FOMC","ECB","BOJ","IMF","WTO","OPEC","NHNN","UBCK","VSDC","HOSE","HNX","UPCOM","VN30","HNX30","CTCP","TNHH","HDQT","DHCD","BCTC","KQKD","GDKHQ","IPO","ETF","M&A","ESG","ROE","ROA","EPS","PER","NAV","CEO","CFO","CTO","COO","HCM","VNA","TVN","VIP","PRO","HOT","TOP","MAX","MIN","BUY","SELL","HOLD","TANG","GIAM","VIET","NAM","QUOC","NHAT","HAN","ANH","PHAP","DUC","NGA","CHU","TICH","TONG","DOC","NGAN","HANG","BAO","CAO","CONG","THONG","TIN","MOI","NGAY","THANG","DOT","MUC","PHAT","HANH","LAI","VON"})
_NEWS_VNE_RE = re.compile(r"chứng khoán|cổ phiếu|vn-?index|khối ngoại|cổ tức|lợi nhuận|ngân hàng|lãi suất|tỷ giá|usd|fed|vàng|dầu|trái phiếu|gdp|cpi|lạm phát|fdi|doanh thu|tập đoàn", re.I)
_NEWS_CATS = (
    ("dividends", re.compile(r"cổ tức|chốt quyền|gdkhq|đăng ký cuối cùng|tạm ứng tiền|thưởng cổ phiếu|chia thưởng|quyền mua", re.I)),
    ("earnings", re.compile(r"bctc|báo cáo tài chính|lợi nhuận|doanh thu|lãi ròng|lãi sau thuế|lãi trước thuế|kqkd|kết quả kinh doanh|vượt kế hoạch|ước lãi|báo lãi|báo lỗ", re.I)),
    ("macro", re.compile(r"lãi suất|ngân hàng nhà nước|nhnn|tỷ giá|lạm phát|cpi|gdp|fdi|trái phiếu|omo|tín phiếu|fed|fomc|phố wall|dow jones|s&p 500|nasdaq|giá vàng|giá dầu|vĩ mô|thuế quan", re.I)),
)
_NEWS_POS_RE = re.compile(r"tăng mạnh|tăng vọt|bứt phá|kỷ lục|mua ròng|gom mạnh|lãi lớn|lãi kỷ lục|khởi sắc|tích cực|hồi phục|vượt đỉnh|tăng trần|kịch trần|vượt kế hoạch|đột biến|hạ nhiệt", re.I)
_NEWS_NEG_RE = re.compile(r"giảm mạnh|lao dốc|bán ròng|xả mạnh|thua lỗ|báo lỗ|bị phạt|xử phạt|cảnh báo|hủy niêm yết|giảm sàn|nằm sàn|suy giảm|đình chỉ", re.I)
_NEWS_VN_CH_RE = re.compile(r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]", re.I)
_NEWS_TAG_RE, _NEWS_SP_RE, _NEWS_SYM_RE, _NEWS_NORM_RE = re.compile(r"<[^>]+>"), re.compile(r"\s+"), re.compile(r"\b[A-Z][A-Z0-9]{2,3}\b"), re.compile(r"[^\w]+", re.U)
_NEWS_VNDT_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})(?:\s+(\d{1,2}):(\d{1,2}))?")
_news_rss_cache, _news_sym_cache, _news_art_cache, _news_inflight, _news_lock = {}, {}, {}, {}, threading.Lock()

def _news_lru_get(cache: dict, key: str, ttl: int):
    with _news_lock:
        c = cache.get(key)
        return c["data"] if c and time.time() - c["ts"] < ttl else None

def _news_lru_set(cache: dict, key: str, data, keep: int = 20):
    with _news_lock:
        cache[key] = {"ts": time.time(), "data": data}
        if len(cache) > keep + 5:
            for k in sorted(cache, key=lambda x: cache[x]["ts"])[:-keep]: cache.pop(k, None)

def _news_clean(raw: str) -> str:
    if not raw: return ""
    s = re.sub(r"<!\[CDATA\[([\s\S]*?)\]\]>", r"\1", str(raw), flags=re.I)
    return _NEWS_SP_RE.sub(" ", _html_mod.unescape(_NEWS_TAG_RE.sub(" ", s))).strip()

def _news_http(url: str, timeout: float = 4.2, params=None, headers=None) -> str:
    try:
        r = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0", **(headers or {})}, timeout=timeout)
        return r.content.decode("utf-8", "replace") if r.status_code == 200 and r.content else ""
    except Exception: return ""

def _news_parse_dt(raw: str):
    s, dt = _news_clean(raw), None
    if not s: return None
    m = _NEWS_VNDT_RE.match(s)
    if m:
        try: dt = TZ_VN.localize(datetime((int(m.group(3)) + 2000 if int(m.group(3)) < 100 else int(m.group(3))), int(m.group(2)), int(m.group(1)), int(m.group(4) or 8), int(m.group(5) or 0)))
        except Exception: return None
    else:
        for fn in (lambda x: datetime.fromisoformat(x.replace("Z", "+00:00")), _news_rfc2822):
            try:
                dt = fn(s); dt = TZ_VN.localize(dt) if dt.tzinfo is None else dt.astimezone(TZ_VN); break
            except Exception: dt = None
    if not dt or not (2020 <= dt.year <= 2100): return None
    ts = int(dt.timestamp() * 1000)
    return (ts, dt.strftime("%H:%M %d/%m")) if ts <= int(time.time() * 1000) + 900_000 else None

def _news_meta(title: str, summ: str, def_cat: str):
    txt = f"{title} {summ}"
    cat = next((k for k, rx in _NEWS_CATS if rx.search(txt)), def_cat or "corporate")
    pos, neg = len(_NEWS_POS_RE.findall(txt)), len(_NEWS_NEG_RE.findall(txt))
    return cat, ("pos" if pos > neg else ("neg" if neg > pos else "neu"))

def _news_extract_syms(text: str, valid_set: set, primary: str = "") -> list:
    out = [tk for tk in dict.fromkeys(_NEWS_SYM_RE.findall(text or "")) if tk not in _NEWS_STOP and ((tk in valid_set) if valid_set else (len(tk) == 3 and tk.isalpha()))][:4]
    if primary and primary not in out and primary.upper() in (text or "").upper(): out = ([primary] + out)[:4]
    return out

def _news_tag(blk: str, pat: str) -> str:
    m = re.search(pat, blk, re.I)
    return m.group(1) if m else ""

def _news_fetch_rss_one(src, valid_set: set, now_ms: int) -> list:
    sid, sname, url, def_cat = src
    txt = _news_http(url, 4.2, headers={"Accept": "application/xml,text/xml,*/*"})
    out = []
    for m in re.finditer(r"<item\b[^>]*>([\s\S]*?)</item>", txt, re.I):
        blk = m.group(1)
        title, link = _news_clean(_news_tag(blk, r"<title[^>]*>([\s\S]*?)</title>")), _news_clean(_news_tag(blk, r"<(?:link|guid)[^>]*>([\s\S]*?)</(?:link|guid)>"))
        if len(title) < 12 or not link.startswith("http"): continue
        summ = _news_clean(_news_tag(blk, r"<description[^>]*>([\s\S]*?)</description>"))
        if sid == "vne_biz" and not _NEWS_VNE_RE.search(f"{title} {summ}"): continue
        pt = _news_parse_dt(_news_tag(blk, r"<(?:pubDate|dc:date)[^>]*>([\s\S]*?)</(?:pubDate|dc:date)>"))
        if not pt or now_ms - pt[0] > 7 * 86400_000: continue
        cat, sent = _news_meta(title, summ[:180], def_cat)
        out.append({"title": title, "summary": "" if summ == title else summ[:180], "url": link, "src": sname, "ts": pt[0], "time": pt[1], "cat": cat, "sent": sent, "syms": _news_extract_syms(f"{title} {summ[:180]}", valid_set)})
        if len(out) >= 18: break
    return out

def _news_fetch_cafef_sym(sym: str, now_ms: int) -> list:
    out = []
    for tp, sz, dcat, days in ((2, 12, "corporate", 21), (1, 8, "dividends", 45)):
        html = _news_http(f"https://cafef.vn/du-lieu/Ajax/Events_RelatedNews_New.aspx?symbol={sym}&floorID=0&configID={0 if tp == 2 else 1}&PageIndex=1&PageSize={sz}&Type={tp}", 3.8)
        for m in re.finditer(r"<li\b[^>]*>([\s\S]*?)</li>", html, re.I):
            tm, am = re.search(r'<span[^>]*class=["\']timeTitle["\'][^>]*>([\s\S]*?)</span>', m.group(1), re.I), re.search(r'<a[^>]*href=["\']([^"\']+)["\'][^>]*>([\s\S]*?)</a>', m.group(1), re.I)
            if not tm or not am: continue
            title, href, pt = _news_clean(am.group(2)), _html_mod.unescape(am.group(1)).strip(), _news_parse_dt(tm.group(1))
            if len(title) < 8 or not pt or now_ms - pt[0] > days * 86400_000: continue
            cat, sent = _news_meta(title, "", dcat)
            out.append({"title": title, "summary": "", "url": href if href.startswith("http") else f"https://cafef.vn{'' if href.startswith('/') else '/'}{href}", "src": "CafeF", "ts": pt[0], "time": pt[1], "cat": cat, "sent": sent, "syms": [sym]})
    return out

def _news_fetch_vnd_sym(sym: str) -> list:
    raw = _news_http(f"{VND_BASE}/news", 4.0, params={"q": f"tagCodes:{sym}", "size": 15, "sort": "newsDate:desc~newsTime:desc"}, headers={"Origin": "https://dstock.vndirect.com.vn", "Referer": "https://dstock.vndirect.com.vn/"})
    try: rows = json.loads(raw).get("data", []) if raw else []
    except Exception: return []
    out = []
    for it in rows:
        title, url, pt = _news_clean(it.get("newsTitle") or ""), (it.get("newsUrl") or "").strip(), _news_parse_dt(f"{(it.get('newsDate') or '').strip()}T{(it.get('newsTime') or '08:00:00').strip()}")
        if len(title) < 8 or not url.startswith("http") or not pt: continue
        if not _NEWS_VN_CH_RE.search(title) and len(title.split()) >= 5: continue
        summ = _news_clean(it.get("newsAbstract") or "")[:180]
        ntyp = (it.get("newsType") or "").lower()
        cat, sent = _news_meta(title, summ, "dividends" if "dividend" in ntyp or "right" in ntyp else ("earnings" if "financial" in ntyp or "earning" in ntyp else "corporate"))
        rs = (it.get("newsSource") or "VNDirect").strip()
        src = {"VNECONOMY": "VnEconomy", "VNDIRECT": "VNDirect", "CAFEF": "CafeF", "VIETSTOCK": "Vietstock", "VNEXPRESS": "VnExpress", "TAPCHICONGTHUONG": "Công Thương"}.get(rs.upper(), rs if rs and len(rs) <= 10 else "VNDirect")
        out.append({"title": title, "summary": "" if summ == title else summ, "url": url, "src": src, "ts": pt[0], "time": pt[1], "cat": cat, "sent": sent, "syms": [sym]})
    return out

_NEWS_FILLER = frozenset({"về","việc","của","và","cho","với","từ","các","những","một","trong","tại","đến","trên","theo","vào","ra","đã","đang","sẽ","được","bị","có","là","thông","báo","cbtt","công","ty","cổ","phần","kèm","bản","ngày","mới"})

def _news_toks(title: str) -> frozenset:
    s = re.sub(r"^[A-Z0-9]{2,4}\s*[:\-]\s*", "", title or "")
    s = re.sub(r"\bbt\b", "bất thường", re.sub(r"\b(đkcc|gdkhq)\b", "chotquyen", _NEWS_NORM_RE.sub(" ", s.lower())))
    return frozenset(w for w in s.split() if w not in _NEWS_FILLER and len(w) > 1)

def _news_dedup(items: list) -> list:
    kept, seen = [], {}
    for it in sorted(items, key=lambda x: x["ts"], reverse=True):
        k, toks = _NEWS_NORM_RE.sub(" ", it["title"].lower()).strip()[:85], _news_toks(it["title"])
        if not k: continue
        prev = seen.get(k) or next((p for p, pt in kept if abs(it["ts"] - p["ts"]) <= 172_800_000 and len(toks) >= 4 and len(pt) >= 4 and len(toks & pt) >= 4 and len(toks & pt) / min(len(toks), len(pt)) >= 0.60), None)
        if not prev:
            c = dict(it); seen[k] = c; kept.append((c, toks))
        else:
            if len(it["summary"]) > len(prev["summary"]): prev["summary"] = it["summary"]
            for s in it["syms"]:
                if s not in prev["syms"] and len(prev["syms"]) < 4: prev["syms"].append(s)
    return [p for p, _ in kept]

def _news_collect(futs):
    out = []
    for f in futs:
        try: out.extend(f.result(timeout=5))
        except Exception: pass
    return out

def _get_market_news_payload(symbol: str = "", force: bool = False) -> dict:
    """Lấy và lọc tin tức cho mã đang xem (VNDirect + CafeF + RSS) và toàn thị trường."""
    sym = re.sub(r"[^A-Z0-9]", "", (symbol or "").upper().strip())
    is_stock = bool(re.match(r"^[A-Z0-9]{3,4}$", sym) and sym not in _RS_EXCLUDE_SYMBOLS and "INDEX" not in sym)
    ck = sym or "MARKET"
    if cached := _news_lru_get(_news_sym_cache, ck, 20 if force else _NEWS_TTL): return {**cached, "cached": True}
    with _news_lock:
        ev = _news_inflight.get(ck)
        if owner := (ev is None): ev = _news_inflight[ck] = threading.Event()
    if not owner:
        ev.wait(timeout=8)
        if cached := _news_lru_get(_news_sym_cache, ck, _NEWS_TTL): return {**cached, "cached": True}
    try:
        with _heatmap_lock: h_syms = set(_heatmap_cache.get("data", {}).keys())
        with _stock_info_lock: si_syms = set(_stock_info_cache.get("symbols", {}).keys())
        valid_set, now_ms = (h_syms | si_syms) - _RS_EXCLUDE_SYMBOLS, int(time.time() * 1000)
        rss_items = _news_lru_get(_news_rss_cache, "all", 20 if force else _NEWS_TTL)
        with _NewsPool(max_workers=12 if rss_items is None else 3) as ex:
            rss_futs = [ex.submit(_news_fetch_rss_one, s, valid_set, now_ms) for s in _NEWS_RSS_SOURCES] if rss_items is None else []
            sym_futs = [ex.submit(_news_fetch_cafef_sym, sym, now_ms), ex.submit(_news_fetch_vnd_sym, sym)] if is_stock else []
            if rss_items is None:
                rss_items = _news_dedup(_news_collect(rss_futs))
                if rss_items: _news_lru_set(_news_rss_cache, "all", rss_items, 2)
            sym_raw = _news_collect(sym_futs)
        if is_stock: sym_items = _news_dedup(sym_raw + [it for it in rss_items if sym in it["syms"]])[:25]
        elif sym in ("VNINDEX", "VN30"):
            idx_rx = re.compile(r"vn-?index" if sym == "VNINDEX" else r"\bvn30\b", re.I)
            sym_items = [it for it in rss_items if idx_rx.search(f"{it['title']} {it['summary']}")][:25]
        else: sym_items = []
        slim = lambda xs: [{k: it[k] for k in ("title", "url", "src", "ts", "time", "cat", "sent")} for it in xs]
        payload = {"ok": True, "sym_items": slim(sym_items), "mkt_items": slim(rss_items[:80])}
        _news_lru_set(_news_sym_cache, ck, payload, 20)
        return payload
    finally:
        with _news_lock:
            if done := _news_inflight.pop(ck, None): done.set()

def _news_safe_url(u: str):
    try:
        p = _news_urlparse(u)
        if p.scheme not in ("http", "https") or not p.hostname: return None
        for sa in socket.getaddrinfo(p.hostname, None):
            ip = ipaddress.ip_address(sa[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved: return None
        return p
    except Exception: return None

def _news_read_article(url: str, force_reader: bool = False) -> dict:
    """Kiểm tra quyền nhúng iframe; nếu bị chặn (XFO/CSP) thì trích nội dung đọc gọn ngay."""
    u = (url or "").strip()
    p, ck = _news_safe_url(u), f"{int(force_reader)}:{u}"
    if not p: return {"ok": False, "url": u}
    if cached := _news_lru_get(_news_art_cache, ck, 600): return cached
    def _ok(res): _news_lru_set(_news_art_cache, ck, res, 25); return res
    try:
        with requests.get(u, timeout=5.5, headers={"User-Agent": "Mozilla/5.0"}, stream=True) as r:
            final_u = r.url or u
            if r.status_code != 200 or not _news_safe_url(final_u): return {"ok": False, "url": u}
            if "pdf" in (r.headers.get("Content-Type") or "").lower() or final_u.lower().split("?")[0].endswith(".pdf"):
                return _ok({"ok": True, "kind": "pdf", "url": final_u})
            xfo, csp = (r.headers.get("X-Frame-Options") or "").lower(), (r.headers.get("Content-Security-Policy") or "").lower()
            fa_vals = next((d.split()[1:] for d in csp.split(";") if "frame-ancestors" in d), [])
            blocked = any(k in xfo for k in ("deny", "sameorigin", "allow-from")) or (bool(fa_vals) and not any(t in ("*", "https:") for t in fa_vals))
            if not force_reader and not blocked and not re.search(r"//([^/]+\.)?cafef\.vn/du-lieu/", final_u, re.I):
                return _ok({"ok": True, "kind": "iframe", "url": final_u})
            cleaned = re.sub(r"<(script|style|noscript|iframe|header|footer|nav|aside|svg)\b[^>]*>[\s\S]*?</\1>", " ", r.content.decode("utf-8", "replace"), flags=re.I)
    except Exception: return {"ok": False, "url": u}
    hm, tm = re.search(r"<h1[^>]*>([\s\S]*?)</h1>", cleaned, re.I), re.search(r"<title[^>]*>([\s\S]*?)</title>", cleaned, re.I)
    title = _news_clean(hm.group(1) if hm else (tm.group(1) if tm else "Tin tức"))
    if bm := re.search(r'id=["\']newscontent["\'][^>]*>([\s\S]*?)<div\s+id=["\']originSource["\']', cleaned, re.I):
        if pdfs := re.findall(r'href=["\'](https?://[^"\']+\.pdf[^"\']*)["\']', bm.group(1), re.I):
            return _ok({"ok": True, "kind": "pdf", "url": _html_mod.unescape(pdfs[0])})
        body_html = bm.group(1)
    else:
        arts = [a for a in re.findall(r"<article\b[^>]*>([\s\S]*?)</article>", cleaned, re.I) if len(a.strip()) >= 80]
        cm = None if arts else re.search(r'<[^>]+(?:class=["\'][^"\']*(?:fck_detail|contentdetail|detail-content|content-detail|post-content|article-body|cms-body)[^"\']*["\']|itemprop=["\']articleBody["\'])[^>]*>([\s\S]*)', cleaned, re.I)
        body_html = max(arts, key=len) if arts else (cm.group(1) if cm else cleaned)
    chunk = re.split(r'<div[^>]+class=["\'][^"\']*(?:box_tinlienquan|related|tags|comment|FileWrapper|footer-link|rel-category-posts)', body_html, maxsplit=1, flags=re.I)[0]
    paras = [f"<{'h3' if m.group(1).lower() in ('h2','h3') else 'p'}>{_html_mod.escape(tx)}</{'h3' if m.group(1).lower() in ('h2','h3') else 'p'}>" for m in re.finditer(r"<(p|h2|h3)\b[^>]*>([\s\S]*?)</\1>", re.sub(r"<p[^>]*>\s*<p[^>]*>", "<p>", chunk, flags=re.I), re.I) if (tx := _news_clean(m.group(2))) and len(tx) >= 22 and tx != title and not re.match(r"^(xem thêm|theo dõi|bình luận|chia sẻ|nguồn:|>>)", tx, re.I)][:45]
    if not paras:
        paras = [f'<p><img src="{_html_mod.escape(_news_urljoin(u, _html_mod.unescape(src)))}" style="max-width:100%;height:auto;border-radius:6px"></p>' for src in re.findall(r'<img\b[^>]+src=["\']([^"\']+)["\']', chunk, re.I) if not re.search(r'logo|icon|avatar|ads|\.gif', src, re.I)][:8]
    if not paras: return {"ok": False, "url": u}
    doc = f'<!doctype html><html><head><meta charset="utf-8"><style>body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;max-width:680px;margin:0 auto;padding:18px 20px 32px;color:#0f172a;line-height:1.65;font-size:14px}}h1{{font-size:19px;line-height:1.35;margin:0 0 10px}}h3{{font-size:15px;margin:16px 0 6px}}p{{margin:0 0 11px;text-align:justify}}.src{{font-size:11.5px;color:#64748b;margin-bottom:14px;padding-bottom:10px;border-bottom:1px solid #e2e8f0}}</style></head><body><h1>{_html_mod.escape(title)}</h1><div class="src">{_html_mod.escape(p.hostname)} · Chế độ đọc gọn</div>{"".join(paras)}</body></html>'
    return _ok({"ok": True, "title": title, "html": doc, "url": u})

@app.route("/api/market_news")
def api_market_news(): return jsonify(_get_market_news_payload(request.args.get("symbol", ""), request.args.get("force") == "1"))

@app.route("/api/news_article")
def api_news_article(): return jsonify(_news_read_article(request.args.get("url", ""), request.args.get("force") == "1"))
# --- END MARKET NEWS ---


_VPA_FLAG_COLOR = {1: "#254fcc", 2: "#00ffe5"}

_LITE_CHART_CACHE_TTL = 120
_LITE_CHART_CACHE_MAX = 30
_lite_chart_cache, _lite_chart_inflight = {}, {}
_lite_chart_cache_lock = threading.Lock()

JOURNAL_DATA_DIR = Path(_DASHBOARD_DATA_DIR)
JOURNAL_UPLOAD_DIR = JOURNAL_DATA_DIR / "uploads"
JOURNAL_DB_PATH = JOURNAL_DATA_DIR / "trade_journal.sqlite"
JOURNAL_WARNING_PATH = JOURNAL_DATA_DIR / "market_warning.txt"
JOURNAL_ALLOWED_EXT = {"png", "jpg", "jpeg", "webp", "gif"}
_journal_lock = threading.Lock()
_price_alert_lock = threading.Lock()

HMAP_COLS_CONFIG = [
    {"groups": [{"name": "VN30", "syms": ["FPT", "GAS", "NVL", "VNM", "VCB", "PLX", "TCB", "MWG", "STB", "HPG", "PNJ", "BID", "CTG", "HDB", "VJC", "VPB", "KDH", "MBB", "VHM", "POW", "VRE", "MSN", "SSI", "ACB", "BVH", "GVR", "TPB"]}]},
    {"groups": [{"name": "NGÂN HÀNG", "syms": ["VCB", "BID", "CTG", "MBB", "ACB", "TCB", "TPB", "HDB", "SHB", "STB", "VIB", "VPB", "MSB", "ABB", "BVB", "LPB"]}, {"name": "DẦU KHÍ", "syms": ["GAS", "PVD", "PVS", "BSR", "OIL", "PVB", "PVC", "PLX", "PET", "PVT"]}]},
    {"groups": [{"name": "CHỨNG KHOÁN", "syms": ["SSI", "VND", "CTS", "FTS", "HCM", "MBS", "DSE", "BSI", "SHS", "VCI", "VCK", "ORS"]}, {"name": "XÂY DỰNG", "syms": ["C47", "C32", "L14", "CII", "CTD", "CTI", "FCN", "HBC", "HUT", "LCG", "PC1", "DPG", "PHC", "VCG"]}]},
    {"groups": [{"name": "BẤT ĐỘNG SẢN", "syms": ["VHM", "AGG", "IJC", "LDG", "CEO", "D2D", "DIG", "DXG", "HDC", "HDG", "KDH", "NLG", "NTL", "NVL", "PDR", "SCR", "TIG", "KBC", "SZC"]}, {"name": "PHÂN BÓN", "syms": ["BFC", "DCM", "DPM"]}, {"name": "THÉP", "syms": ["HPG", "HSG", "NKG"]}]},
    {"groups": [{"name": "BÁN LẺ", "syms": ["MSN", "FPT", "FRT", "MWG", "PNJ", "DGW", "VNM"]}, {"name": "THỦY SẢN", "syms": ["ANV", "CMX", "VHC", "IDI"]}, {"name": "CẢNG BIỂN", "syms": ["HAH", "GMD", "SGP", "VSC"]}, {"name": "CAO SU", "syms": ["GVR", "DPR", "DRI", "PHR", "DRC"]}, {"name": "NHỰA", "syms": ["AAA", "BMP", "NTP"]}]},
    {"groups": [{"name": "ĐIỆN NƯỚC", "syms": ["NT2", "PC1", "GEG", "GEX", "POW", "TDM", "BWE"]}, {"name": "DỆT MAY", "syms": ["TCM", "TNG", "VGT", "MSH"]}, {"name": "HÀNG KHÔNG", "syms": ["NCT", "ACV", "AST", "HVN", "SCS", "VJC"]}, {"name": "BẢO HIỂM", "syms": ["BMI", "MIG", "BVH"]}, {"name": "MÍA ĐƯỜNG", "syms": ["LSS", "SBT", "QNS"]}]},
    {"groups": [{"name": "ĐẦU TƯ CÔNG", "syms": ["FCN", "HHV", "LCG", "VCG", "C4G", "CTD", "HBC", "HSG", "NKG", "HPG", "KSB", "PLC"]}]},
]

TS_POOL_CONFIG = ["AAA", "ACB", "AGG", "ANV", "BAF", "BFC", "BID", "BMI", "BSI", "BSR", "BVB", "BVH", "BWE", "CEO", "CII", "CKG", "CRE", "CTD", "CTG", "CTI", "CTR", "CTS", "D2D", "DBC", "DCM", "DGW", "DIG", "DPG", "DPM", "DRC", "DRH", "DSE", "DXG", "FCN", "FPT", "FRT", "FTS", "GAS", "GEG", "GEX", "GMD", "GVR", "HAG", "HAH", "HAX", "HBC", "HCM", "HDB", "HDC", "HDG", "HHV", "HNG", "HPG", "HSG", "HTN", "HVN", "IDC", "IJC", "KBC", "KDH", "KSB", "LCG", "LDG", "LPB", "MBB", "MBS", "MIG", "MSB", "MSN", "MWG", "NKG", "NLG", "NTL", "NVL", "OIL", "ORS", "PC1", "PDR", "PET", "PHR", "PLC", "PLX", "PNJ", "POW", "PTB", "PVC", "PVD", "PVS", "PVT", "QNS", "REE", "SBT", "SCR", "SHB", "SHS", "SSI", "STB", "SZC", "TCB", "TDM", "TIG", "TNG", "TPB", "TV2", "VCB", "VCI", "VCK", "VCS", "VGT", "VHC", "VHM", "VIB", "VIC", "VJC", "VND", "VNM", "VPB", "VRE"]


def _now_vn_iso():
    return datetime.now(TZ_VN).strftime("%Y-%m-%d %H:%M:%S")


def _json_safe(obj):
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return 0.0
    return obj


_journal_storage_ready = False
_journal_storage_init_lock = threading.Lock()

def _init_journal_storage():
    global _journal_storage_ready
    if _journal_storage_ready:
        return
    with _journal_storage_init_lock:
        if _journal_storage_ready:
            return
        _do_init_journal_storage()
        _journal_storage_ready = True

def _do_init_journal_storage():
    JOURNAL_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(JOURNAL_DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS journal_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                buy_date TEXT,
                signal TEXT,
                price TEXT,
                title TEXT,
                notes TEXT,
                stoploss TEXT,
                target TEXT,
                status TEXT DEFAULT 'check',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(journal_entries)").fetchall()}
        if "stoploss" not in cols:
            conn.execute("ALTER TABLE journal_entries ADD COLUMN stoploss TEXT")
        if "target" not in cols:
            conn.execute("ALTER TABLE journal_entries ADD COLUMN target TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS journal_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                original_name TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(entry_id) REFERENCES journal_entries(id) ON DELETE CASCADE
            )
        """)
        conn.commit()


def _journal_conn():
    _init_journal_storage()
    conn = sqlite3.connect(JOURNAL_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


_price_alert_storage_ready = False
_price_alert_storage_init_lock = threading.Lock()

def _init_price_alert_storage():
    global _price_alert_storage_ready
    if _price_alert_storage_ready:
        return
    with _price_alert_storage_init_lock:
        if _price_alert_storage_ready:
            return
        _do_init_price_alert_storage()
        _price_alert_storage_ready = True

def _do_init_price_alert_storage():
    JOURNAL_DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(JOURNAL_DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS price_alert_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                left_type TEXT NOT NULL,
                left_ma_kind TEXT,
                left_period INTEGER,
                operator TEXT NOT NULL,
                right_type TEXT NOT NULL,
                right_value REAL,
                right_ma_kind TEXT,
                right_period INTEGER,
                notify_dashboard INTEGER DEFAULT 1,
                notify_telegram INTEGER DEFAULT 0,
                telegram_chat_id TEXT,
                after_trigger TEXT DEFAULT 'disable',
                active INTEGER DEFAULT 1,
                last_trigger_bar TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS price_alert_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_id INTEGER,
                client_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                message TEXT NOT NULL,
                detail TEXT,
                bar_date TEXT,
                price REAL,
                seen INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY(rule_id) REFERENCES price_alert_rules(id) ON DELETE SET NULL
            )
        """)
        conn.commit()


def _price_alert_conn():
    _init_price_alert_storage()
    conn = sqlite3.connect(JOURNAL_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _clean_alert_client_id(value):
    value = str(value or "").strip()
    return value[:80] if value else ""


def _get_alert_client_id(data=None):
    data = data or {}
    return _clean_alert_client_id(
        request.headers.get("X-Alert-Client-Id")
        or request.args.get("client_id")
        or data.get("client_id")
    )


def _rule_to_dict(row):
    return {
        "id": row["id"],
        "client_id": row["client_id"],
        "symbol": row["symbol"],
        "left_type": row["left_type"],
        "left_ma_kind": row["left_ma_kind"] or "",
        "left_period": row["left_period"],
        "operator": row["operator"],
        "right_type": row["right_type"],
        "right_value": row["right_value"],
        "right_ma_kind": row["right_ma_kind"] or "",
        "right_period": row["right_period"],
        "notify_dashboard": bool(row["notify_dashboard"]),
        "notify_telegram": bool(row["notify_telegram"]),
        "telegram_chat_id": row["telegram_chat_id"] or "",
        "after_trigger": row["after_trigger"] or "disable",
        "active": bool(row["active"]),
        "last_trigger_bar": row["last_trigger_bar"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _event_to_dict(row):
    return {
        "id": row["id"],
        "rule_id": row["rule_id"],
        "client_id": row["client_id"],
        "symbol": row["symbol"],
        "message": row["message"],
        "detail": row["detail"] or "",
        "bar_date": row["bar_date"] or "",
        "price": row["price"],
        "seen": bool(row["seen"]),
        "created_at": row["created_at"],
    }


def _validate_alert_rule_payload(data):
    periods = {10, 20, 30, 50, 100, 200}
    ma_kinds = {"MA", "EMA"}
    operators = {"gte", "lte"}
    client_id = _clean_alert_client_id(data.get("client_id"))
    symbol = str(data.get("symbol") or "").upper().strip()
    left_type = str(data.get("left_type") or "price").lower()
    operator = str(data.get("operator") or "").lower()
    right_type = str(data.get("right_type") or "ma").lower()
    after_trigger = str(data.get("after_trigger") or "disable").lower()

    if not client_id:
        raise ValueError("missing_client_id")
    if not symbol or len(symbol) > 10 or not all(ch.isalnum() for ch in symbol):
        raise ValueError("invalid_symbol")
    if left_type not in {"price", "ma"}:
        raise ValueError("invalid_left_type")
    if operator not in operators:
        raise ValueError("invalid_operator")
    if right_type not in {"price", "ma"}:
        raise ValueError("invalid_right_type")
    if after_trigger not in {"disable", "keep"}:
        after_trigger = "disable"

    left_ma_kind = None
    left_period = None
    if left_type == "ma":
        left_ma_kind = str(data.get("left_ma_kind") or "MA").upper()
        left_period = int(data.get("left_period") or 20)
        if left_ma_kind not in ma_kinds or left_period not in periods:
            raise ValueError("invalid_left_ma")

    right_value = None
    right_ma_kind = None
    right_period = None
    if right_type == "price":
        right_value = float(data.get("right_value") or 0)
        if not math.isfinite(right_value) or right_value <= 0:
            raise ValueError("invalid_price")
    else:
        right_ma_kind = str(data.get("right_ma_kind") or "MA").upper()
        right_period = int(data.get("right_period") or 20)
        if right_ma_kind not in ma_kinds or right_period not in periods:
            raise ValueError("invalid_right_ma")

    notify_dashboard = 1 if data.get("notify_dashboard", True) else 0
    notify_telegram = 1 if data.get("notify_telegram") else 0
    telegram_chat_id = str(data.get("telegram_chat_id") or "").strip()[:80]
    if not notify_dashboard and not notify_telegram:
        raise ValueError("missing_notify_channel")
    if notify_telegram and not telegram_chat_id:
        raise ValueError("missing_telegram_chat_id")

    return {
        "client_id": client_id,
        "symbol": symbol,
        "left_type": left_type,
        "left_ma_kind": left_ma_kind,
        "left_period": left_period,
        "operator": operator,
        "right_type": right_type,
        "right_value": right_value,
        "right_ma_kind": right_ma_kind,
        "right_period": right_period,
        "notify_dashboard": notify_dashboard,
        "notify_telegram": notify_telegram,
        "telegram_chat_id": telegram_chat_id,
        "after_trigger": after_trigger,
    }


def get_active_price_alert_rules():
    with _price_alert_lock, _price_alert_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM price_alert_rules
            WHERE active=1
            ORDER BY symbol, id
        """).fetchall()
    return [_rule_to_dict(row) for row in rows]


def record_price_alert_event(rule_id, message, detail, bar_date, price, notify_dashboard=True):
    now = _now_vn_iso()
    with _price_alert_lock, _price_alert_conn() as conn:
        rule = conn.execute("SELECT * FROM price_alert_rules WHERE id=?", (rule_id,)).fetchone()
        if not rule:
            return None
        bar_date = str(bar_date or "")
        if rule["last_trigger_bar"] == bar_date:
            return None
        conn.execute("""
            INSERT INTO price_alert_events
            (rule_id, client_id, symbol, message, detail, bar_date, price, seen, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            rule["id"], rule["client_id"], rule["symbol"], message,
            detail or "", bar_date, float(price or 0), 0 if notify_dashboard else 1, now,
        ))
        active = 0 if (rule["after_trigger"] or "disable") == "disable" else 1
        conn.execute("""
            UPDATE price_alert_rules
            SET last_trigger_bar=?, active=?, updated_at=?
            WHERE id=?
        """, (bar_date, active, now, rule["id"]))
        conn.commit()
        event = conn.execute("SELECT * FROM price_alert_events WHERE id=last_insert_rowid()").fetchone()
    return _event_to_dict(event) if event else None


def _safe_text(value, max_len=2000):
    if value is None:
        return ""
    return str(value).strip()[:max_len]


def _entry_to_dict(row, images):
    return {
        "id": row["id"],
        "symbol": row["symbol"],
        "buy_date": row["buy_date"] or "",
        "signal": row["signal"] or "",
        "price": row["price"] or "",
        "stoploss": row["stoploss"] or "",
        "target": row["target"] or "",
        "title": row["title"] or "",
        "notes": row["notes"] or "",
        "status": row["status"] or "check",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "images": images,
    }

def _is_admin():
    return bool(session.get("journal_admin"))


def require_journal_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not _is_admin():
            return jsonify({"error": "unauthorized"}), 401
        return fn(*args, **kwargs)
    return wrapper


def _uploaded_ext(filename):
    name = filename or ""
    if "." not in name:
        return ""
    return name.rsplit(".", 1)[1].lower()


def invalidate_rs_cache():
    """Xoá snapshot RS, dùng sau khi rebuild history_cache sang phiên mới."""
    with _rs_score_lock:
        _rs_score_cache["scores"] = {}
        _rs_score_cache["asof"] = None


def _compute_rs_scores(force: bool = False) -> dict:
    """Công thức RSTOMRK: raw = 0.5*C/Ref(C,-10) + 0.3*C/Ref(C,-20) + 0.2*C/Ref(C,-50),
    xếp hạng percentile trong rổ mã đang có trong history_cache. Dùng close của
    phiên đã hoàn chỉnh gần nhất, không trộn giá intraday."""
    rs_universe = _rs_universe_set()

    with _rs_score_lock:
        if not force and _rs_score_cache["scores"]:
            return _filter_rs_scores(_rs_score_cache["scores"], rs_universe)

    cache = _get_history_cache() if _get_history_cache else {}
    if not cache:
        return {}

    raw_by_sym = {}
    snapshot_dates = []
    today_vn = datetime.now(TZ_VN).date()
    lock = _cache_lock
    if lock:
        lock.acquire()
    try:
        items = list(cache.items())
    finally:
        if lock:
            lock.release()

    for sym, df in items:
        sym_key = str(sym).upper()
        if sym_key in _RS_EXCLUDE_SYMBOLS or (rs_universe is not None and sym_key not in rs_universe):
            continue
        if df is None or len(df) < _RS_REQUIRED_BARS or "close" not in df.columns:
            continue
        close = pd.to_numeric(df["close"], errors="coerce")
        if not isinstance(close.index, pd.DatetimeIndex):
            close.index = pd.to_datetime(close.index, errors="coerce")
        close = close[close.index.notna()]
        close = close[close.index.date < today_vn]
        if len(close) < _RS_REQUIRED_BARS:
            continue
        raw = sum(weight * (close / close.shift(days)) for days, weight in _RS_LOOKBACK_WEIGHTS)
        raw_valid = raw.dropna()
        if raw_valid.empty:
            continue
        daily_raw = {}
        for idx, val in raw_valid.tail(_RS_RAW_TAIL_DAYS).items():
            v = float(val)
            if math.isfinite(v) and v > 0:
                daily_raw[idx.date()] = v
        if not daily_raw:
            continue
        snapshot_dates.extend(daily_raw.keys())
        raw_by_sym[sym_key] = daily_raw

    if not raw_by_sym:
        return {}

    last_dates = sorted(set(snapshot_dates))[-_RS_SMOOTH_DAYS:]
    pct_history = {sym: [] for sym in raw_by_sym}
    for dt in last_dates:
        date_scores = {}
        for sym, daily_raw in raw_by_sym.items():
            v = daily_raw.get(dt)
            if v is not None:
                date_scores[sym] = v
        day_count = len(date_scores)
        if not day_count:
            continue
        for rank, (sym, _) in enumerate(sorted(date_scores.items(), key=lambda item: item[1], reverse=True), start=1):
            pct_history[sym].append(100 - 100 * rank / day_count)

    scores = {
        sym: round(sum(vals) / len(vals))
        for sym, vals in pct_history.items()
        if vals
    }
    if not scores:
        return {}

    with _rs_score_lock:
        _rs_score_cache["scores"] = scores
        _rs_score_cache["asof"] = max(snapshot_dates).isoformat() if snapshot_dates else None
    _save_rs_scores_to_disk()
    return dict(scores)


def _rs_cache_meta() -> dict:
    rs_universe = _rs_universe_set()
    with _rs_score_lock:
        scores = _filter_rs_scores(_rs_score_cache["scores"], rs_universe)
        return {"count": len(scores), "asof": _rs_score_cache["asof"]}


def warm_rs_cache(verbose: bool = False):
    scores = _compute_rs_scores(force=True)
    ok = bool(scores)
    if verbose or not ok:
        print(f"  [Dashboard] {'✅' if ok else '⚠️ '} Warm RS cache: "
              f"{f'{len(scores)} mã' if ok else 'Lỗi hoặc không có dữ liệu RS'}.")
    return scores


def _attach_rs(row: dict, rs_scores: dict) -> dict:
    rs = rs_scores.get(str(row.get("symbol", "")).upper())
    if rs is not None:
        row["rs"] = rs
    return row


def _attach_rs_payload(payload: dict, symbol: str) -> dict:
    with _rs_score_lock:
        rs = _rs_score_cache["scores"].get(str(symbol).upper())
    if rs is not None:
        payload["rs"] = rs
    else:
        payload.pop("rs", None)
    return payload

_sig_cache, _sig_lock = {"ts": 0, "data": {}}, threading.Lock()

def invalidate_signal_cache():
    with _sig_lock:
        _sig_cache["ts"], _sig_cache["data"] = 0, {}

@app.route("/api/signals")
def api_signals():
    now = time.time()
    with _sig_lock:
        if now - _sig_cache["ts"] < 10 and _sig_cache["data"]: return jsonify(_sig_cache["data"])
        _sig_cache["ts"] = now + 10

    alerted = _get_alerted_today() if _get_alerted_today else {}
    momentum = _get_momentum_today() if _get_momentum_today else {}
    attent = _get_attent_today() if _get_attent_today else {}
    breakvol = _get_breakvol_today() if _get_breakvol_today else {}
    session_date = _get_signal_session_date() if _get_signal_session_date else None
    today_vn = datetime.now(TZ_VN).date()
    session_stale = bool(session_date) and session_date != today_vn
    rs_scores = _compute_rs_scores()
    rs_meta = _rs_cache_meta()
    result = []
    for idx, (sym, entry) in enumerate(alerted.items()):
        sig = entry["signal"] if isinstance(entry, dict) else entry
        pct = entry.get("pct") if isinstance(entry, dict) else None
        state = entry.get("state", "ALIVE") if isinstance(entry, dict) else "ALIVE"
        first_seen = entry.get("first_seen") if isinstance(entry, dict) else None
        emoji = _signal_emoji.get(sig, "📌")
        rank  = _signal_rank.get(sig, 0)
        result.append(_attach_rs({"symbol": sym, "signal": sig, "emoji": emoji,
                                  "rank": rank, "order": idx, "pct": pct,
                                  "state": state, "first_seen": first_seen,
                                  "price": entry.get("price") if isinstance(entry, dict) else None}, rs_scores))
    result.sort(key=lambda x: (x["rank"], x["order"]), reverse=True)
    momentum_result = []
    for sig in ("MACD_W", "MACD_M", "RTM"):
        rows = []
        for sym in sorted(momentum.keys()):
            entry = momentum[sym]
            sigs = entry.get("signals", []) if isinstance(entry, dict) else []
            if sig not in sigs:
                continue
            pct = entry.get("pct") if isinstance(entry, dict) else None
            rows.append(_attach_rs({"symbol": sym, "signal": sig, "pct": pct}, rs_scores))
        momentum_result.extend(rows)
    attent_result = [
        {"symbol": sym, "pct": (entry.get("pct") if isinstance(entry, dict) else None)}
        for sym, entry in sorted(attent.items())
    ]
    breakvol_result = [
        {"symbol": sym, "pct": (entry.get("pct") if isinstance(entry, dict) else None)}
        for sym, entry in sorted(breakvol.items())
    ]
    strength_result = [
        {"symbol": sym, "rs": rs}
        for sym, rs in sorted(rs_scores.items(), key=lambda item: item[1], reverse=True)
        if rs > 80
    ]
    payload = {
        "signals": result,
        "count":   len(result),
        "momentum": momentum_result,
        "momentum_count": len(momentum_result),
        "strength": strength_result,
        "strength_count": len(strength_result),
        "rs_count": rs_meta["count"],
        "rs_asof": rs_meta["asof"],
        "attent": attent_result,
        "attent_count": len(attent_result),
        "breakvol": breakvol_result,
        "breakvol_count": len(breakvol_result),
        "updated_at": datetime.now(TZ_VN).strftime("%H:%M:%S"),
        "session_date": session_date.strftime("%d/%m/%Y") if session_date else None,
        "session_date_iso": session_date.strftime("%Y-%m-%d") if session_date else None,
        "session_stale": session_stale,
    }
    _sig_cache["data"], _sig_cache["ts"] = payload, time.time()
    return jsonify(payload)

def _fetch_priceboard_batch(symbols: list[str]) -> list[dict]:
    if not symbols:
        return []
    url = "https://iboard-query.ssi.com.vn/stock/multiple"
    results = []
    for i in range(0, len(symbols), 100):
        if i > 0:
            time.sleep(0.15)
        chunk = [s.upper().strip() for s in symbols[i:i + 100] if s.strip()]
        if not chunk:
            continue
        try:
            res = _ssi_http_session.post(url, json={"stocks": chunk}, timeout=5)
            if res.status_code == 200:
                raw_data = res.json().get("data", [])
                if isinstance(raw_data, list):
                    for it in raw_data:
                        if not isinstance(it, dict):
                            continue
                        sym = str(it.get("stockSymbol") or "").upper().strip()
                        if not sym:
                            continue
                        
                        ref_p = float(it.get('refPrice') or 0.0) / 1000.0
                        ceil_p = float(it.get('ceiling') or 0.0) / 1000.0
                        floor_p = float(it.get('floor') or 0.0) / 1000.0
                        high_p = float(it.get('highest') or 0.0) / 1000.0
                        low_p = float(it.get('lowest') or 0.0) / 1000.0
                        match_p = float(it.get('matchedPrice') or 0.0) / 1000.0
                        open_p = float(it.get('openPrice') or 0.0) / 1000.0
                        project_open = float(it.get('expectedMatchedPrice') or 0.0) / 1000.0
                        
                        if high_p <= 0: high_p = ref_p
                        if low_p <= 0: low_p = ref_p
                        
                        display_price = project_open if (str(it.get('session') or it.get('exchangeSession') or '').upper() == 'ATC' and project_open > 0) else (match_p if match_p > 0 else (project_open if project_open > 0 else ref_p))
                        open_price = open_p if open_p > 0 else display_price
                        
                        total_vol, total_val = float(it.get('nmTotalTradedQty') or it.get('stockVol') or 0.0), float(it.get('nmTotalTradedValue') or 0.0)
                        b = [(float(it.get(f'best{k}Bid') or 0)/1000.0, float(it.get(f'best{k}BidVol') or 0)) for k in (1,2,3)]
                        a = [(float(it.get(f'best{k}Offer') or 0)/1000.0, float(it.get(f'best{k}OfferVol') or 0)) for k in (1,2,3)]
                        cname = (it.get('companyNameVi') or it.get('clientName') or '').replace('Công ty Cổ phần', 'CTCP').replace('Công ty cổ phần', 'CTCP').strip()
                        results.append({
                            'stockSymbol': sym, 'exchange': it.get('exchange') or '', 'companyName': cname,
                            'refPrice': ref_p, 'floor': floor_p, 'ceiling': ceil_p,
                            'highest': high_p, 'lowest': low_p, 'matchedPrice': display_price, 'projectOpen': project_open,
                            'stockVol': total_vol, 'nmTotalTradedQty': total_vol, 'nmTotalTradedValue': total_val,
                            'openPrice': open_price, 'tradingDate': it.get('tradingDate') or it.get('date') or '',
                            'b1': b[0][0], 'b1v': b[0][1], 'b2': b[1][0], 'b2v': b[1][1], 'b3': b[2][0], 'b3v': b[2][1],
                            'a1': a[0][0], 'a1v': a[0][1], 'a2': a[1][0], 'a2v': a[1][1], 'a3': a[2][0], 'a3v': a[2][1],
                            'bu': float(it.get('stockBUVol') or 0.0), 'sd': float(it.get('stockSDVol') or 0.0),
                            'fbval': float(it.get('buyForeignValue') or 0.0), 'fsval': float(it.get('sellForeignValue') or 0.0)
                        })
        except Exception:
            pass
    return results

def _parse_trade_date(it: dict) -> str:
    raw = str(it.get('tradingDate') or it.get('date') or '').strip()
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    elif len(raw) >= 10 and '-' in raw[:10]:
        return raw[:10]
    return datetime.now(TZ_VN).strftime('%Y-%m-%d')

def _default_fetch_heatmap_data():
    need_symbols = []
    for col in HMAP_COLS_CONFIG:
        for g in col.get("groups", []):
            need_symbols.extend(g.get("syms", []))
    need_symbols.extend(TS_POOL_CONFIG)
    need_symbols = list(set(need_symbols))
    items = _fetch_priceboard_batch(need_symbols)
    result = {}
    for it in items:
        sym = str(it.get('stockSymbol') or '').upper().strip()
        if not sym:
            continue
        matched, ref_p = float(it.get('matchedPrice') or 0), float(it.get('refPrice') or 0)
        close = matched if matched > 0 else ref_p
        pct = round((close - ref_p) / ref_p * 100, 2) if ref_p > 0 else 0.0
        if not math.isfinite(pct):
            pct = 0.0
            
        o = float(it.get('openPrice') or close)
        hi = max(float(it.get('highest') or close), o, close)
        lo = min(float(it.get('lowest') or close), o, close)
        vol = float(it.get('nmTotalTradedQty') or 0)
        tot_val = float(it.get('nmTotalTradedValue') or 0)
        
        result[sym] = {
            "name": it.get('companyName', ''), "ex": str(it.get('exchange') or 'HOSE').upper(),
            "price": close, "pct": pct, "total_value": tot_val,
            "ref": ref_p, "ceil": it.get('ceiling', 0), "floor": it.get('floor', 0),
            "open": o, "high": hi, "low": lo, "volume": vol, "date": _parse_trade_date(it),
            "b1": it.get('b1', 0), "b1v": it.get('b1v', 0), "b2": it.get('b2', 0), "b2v": it.get('b2v', 0), "b3": it.get('b3', 0), "b3v": it.get('b3v', 0),
            "a1": it.get('a1', 0), "a1v": it.get('a1v', 0), "a2": it.get('a2', 0), "a2v": it.get('a2v', 0), "a3": it.get('a3', 0), "a3v": it.get('a3v', 0),
            "bu": it.get('bu', 0), "sd": it.get('sd', 0), "fbval": it.get('fbval', 0), "fsval": it.get('fsval', 0)
        }
    ts_str = datetime.now(TZ_VN).strftime("%H:%M  %d/%m/%Y")
    return result, ts_str

def _is_market_session() -> bool:
    now = datetime.now(TZ_VN)
    if now.weekday() >= 5:
        return False
    t = now.time()
    from datetime import time as _time
    return (_time(9, 0) <= t <= _time(11, 35)) or (_time(13, 0) <= t <= _time(15, 5))

_heatmap_fetch_lock = threading.Lock()

def _heatmap_poll_interval() -> int:
    return HEATMAP_LIVE_TTL_SEC if _is_market_session() else HEATMAP_TTL_SEC

def _bg_fetch_heatmap():
    if not _heatmap_fetch_lock.acquire(blocking=False): return
    try:
        data, ts = (_fetch_heatmap_fn or _default_fetch_heatmap_data)()
        with _heatmap_lock:
            _heatmap_cache["updated_at"] = time.time()
            if data and isinstance(data, dict):
                _heatmap_cache["data"].update(data)
                _heatmap_cache["safe_data"] = _json_safe(_heatmap_cache["data"])
                if ts: _heatmap_cache["ts"] = ts
        if data and isinstance(data, dict):
            if _sync_heatmap_fn: _sync_heatmap_fn(data)
            _save_heatmap_to_disk()
    except Exception as e:
        print(f"  [Dashboard] ❌ Fetch heatmap lỗi: {e}")
    finally:
        _heatmap_fetch_lock.release()
@app.route("/api/heatmap")
def api_heatmap():
    now = time.time()
    ttl = _heatmap_poll_interval() / 2.0
    if now - _heatmap_cache["updated_at"] > ttl:
        threading.Thread(target=_bg_fetch_heatmap, daemon=True).start()
    with _heatmap_lock:
        snap_time = _heatmap_cache["updated_at"]
        safe_data = _heatmap_cache.get("safe_data") or _json_safe(_heatmap_cache["data"])
        ts = _heatmap_cache["ts"]
    return jsonify({
        "data":      safe_data,
        "timestamp": ts,
        "cached_age": int(now - snap_time),
    })

@app.route("/api/quote_extra")
def api_quote_extra():
    """Bù giá on-demand cho MÃ LẺ không nằm trong danh sách quét chung (_HEATMAP_NEED_SYMBOLS
    bên scanner_full.py) — ví dụ mã người dùng tự thêm vào FAVORITE trên sidebar CHART. Khác
    /api/heatmap ở chỗ: nhận list mã tuỳ ý qua query ?syms=A,B,C thay vì trả cố định 1 bộ mã,
    và dùng cache/TTL riêng (EXTRA_QUOTE_TTL_SEC) để không đụng tới cache heatmap chính."""
    raw = request.args.get("syms", "")
    syms = []
    for s in raw.split(","):
        s = s.strip().upper()
        if s and s.isalnum() and 1 <= len(s) <= 10 and s not in syms:
            syms.append(s)
    syms = syms[:EXTRA_QUOTE_MAX_SYMS]
    if not syms:
        return jsonify({"data": {}})

    now = time.time()
    with _extra_quote_lock:
        need_fetch = []
        for s in syms:
            if s not in _extra_quote_cache or now - _extra_quote_cache[s].get("ts", 0) > EXTRA_QUOTE_TTL_SEC:
                need_fetch.append(s); _extra_quote_cache[s] = {**_extra_quote_cache.get(s, {}), "ts": now + 10}
    if need_fetch:
        try:
            vn = [s for s in need_fetch if s not in _GLOBAL_MAP]
            gl = [s for s in need_fetch if s in _GLOBAL_MAP]
            fresh = (_extra_quote_fn(vn) if vn and _extra_quote_fn else {}) or {}
            if gl:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(len(gl), 7)) as ex:
                    for s, g in zip(gl, ex.map(lambda k: _fetch_global_chart(k, '1D', 2), gl)):
                        if g and g.get('candles'): fresh[s] = {'price': g['candles'][-1]['close'], 'pct': g['candles'][-1]['pct']}
            with _extra_quote_lock:
                for s, v in fresh.items():
                    if isinstance(v, dict) and "price" in v and "pct" in v:
                        _extra_quote_cache[s] = {**v, "ts": now}
        except Exception as e:
            print(f"  [Dashboard] ❌ Fetch quote_extra lỗi: {e}")

    with _extra_quote_lock:
        data = {
            s: {k: val for k, val in _extra_quote_cache[s].items() if k != "ts"}
            for s in syms if s in _extra_quote_cache and "price" in _extra_quote_cache[s]
        }
    return jsonify({"data": _json_safe(data)})

@app.route("/api/market_health")
def api_market_health():
    data = _refresh_market_health()
    with _market_health_lock:
        snap_time = _market_health_cache["updated_at"]
        pending_refresh = _market_health_cache.get("pending_refresh", False)
    payload = dict(data or {})
    payload["cached_age"] = int(time.time() - snap_time) if snap_time else 0
    payload["ttl_sec"] = MARKET_HEALTH_TTL_SEC
    payload["pending_refresh"] = pending_refresh
    return jsonify(_json_safe(payload))

_vol_fc_cache = {}
_vol_fc_lock = threading.Lock()

@app.route("/api/vol_forecast/<symbol>")
def api_vol_forecast(symbol):
    """NGUỒN DUY NHẤT cho khối 'Giá phóng to' trên panel CHART — trả progress
    (% thời gian phiên, giờ VN) và ratio_prev/ratio_ma50. JS chỉ hiển thị, không tự tính lại."""
    symbol = symbol.upper().strip()
    if not _vol_forecast_fn:
        return jsonify({"symbol": symbol, "error": "unavailable"}), 503

    now = time.time()
    with _vol_fc_lock:
        entry = _vol_fc_cache.get(symbol)
        if entry and now - entry.get("ts", 0) < 2.5:
            return jsonify(entry["data"])
        _vol_fc_cache[symbol] = {"data": (entry["data"] if entry else {}), "ts": now + 10}

    try:
        data = _vol_forecast_fn(symbol)
        with _vol_fc_lock:
            _vol_fc_cache[symbol] = {"data": data, "ts": now}
        return jsonify(data)
    except Exception as exc:
        return jsonify({"symbol": symbol, "error": "exception", "detail": str(exc)}), 500

_vndirect_http_session = requests.Session()
_vndirect_http_session.headers.update({
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Accept": "application/json,*/*",
    "Referer": "https://dstock.vndirect.com.vn/",
})

try:
    from curl_cffi import requests as cffi_requests
    _ssi_http_session = cffi_requests.Session(impersonate="chrome120")
except ImportError:
    _ssi_http_session = requests.Session()

_ssi_http_session.headers.update({
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Origin": "https://iboard.ssi.com.vn",
    "Referer": "https://iboard.ssi.com.vn/",
})

def _fetch_candle_raw_daily(symbol, from_ts, to_ts):
    """Gọi thẳng VNDirect DChart API (resolution=D) dùng HTTP Keep-Alive Session,
    trả về list bar thô đã lọc hợp lệ, sort tăng dần theo thời gian."""
    symbol = symbol.upper().strip()
    url = f"https://dchart-api.vndirect.com.vn/dchart/history?resolution=D&symbol={symbol}&from={from_ts}&to={to_ts}"
    try:
        res = _vndirect_http_session.get(url, timeout=10)
        if res.status_code != 200:
            return None
        data = res.json()
    except Exception:
        pass
        return None


    if not data or data.get("s") != "ok" or not data.get("t"):
        return None

    times  = data.get("t", [])
    opens  = data.get("o", [])
    highs  = data.get("h", [])
    lows   = data.get("l", [])
    closes = data.get("c", [])
    vols   = data.get("v", [])

    raw_bars = []
    for i in range(len(times)):
        try:
            o = float(opens[i]); h = float(highs[i]); l = float(lows[i])
            c = float(closes[i]); v = float(vols[i])
            if all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
                raw_bars.append({
                    "t": int(times[i]),
                    "open": o, "high": h, "low": l, "close": c, "volume": max(0.0, v)
                })
        except (IndexError, ValueError, TypeError):
            continue
    return raw_bars or None

def _fetch_candle_raw_intraday(symbol, resolution="15", from_ts=0, to_ts=0):
    """Gọi thẳng VNDirect DChart API (resolution=15, 60) cho nến intraday."""
    symbol = symbol.upper().strip()
    url = f"https://dchart-api.vndirect.com.vn/dchart/history?resolution={resolution}&symbol={symbol}&from={from_ts}&to={to_ts}"
    try:
        res = _vndirect_http_session.get(url, timeout=10)
        if res.status_code != 200:
            return None
        data = res.json()
    except Exception:
        return None

    if not data or data.get("s") != "ok" or not data.get("t"):
        return None

    times, opens, highs, lows, closes, vols = data.get("t", []), data.get("o", []), data.get("h", []), data.get("l", []), data.get("c", []), data.get("v", [])
    raw_bars = []
    for i in range(len(times)):
        try:
            o, h, l, c, v = float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i]), float(vols[i])
            if all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
                raw_bars.append({"t": int(times[i]), "open": o, "high": h, "low": l, "close": c, "volume": max(0.0, v)})
        except (IndexError, ValueError, TypeError):
            continue
    return raw_bars or None

def _default_calc_signals(df):
    return None, []

# --- GLOBAL ASSETS CHARTS (GOLD / BTC / DJI / DXY / OIL) ---
_GLOBAL_MAP = {'GOLD': 'GC=F', 'GOL': 'GC=F', 'GOD': 'GC=F', 'XAU': 'GC=F', 'VANG': 'GC=F', 'BTC': 'BTC-USD', 'BITCOIN': 'BTC-USD', 'DJI': '^DJI', 'US30': '^DJI', 'DOWJONES': '^DJI', 'DXY': 'DX-Y.NYB', 'WTI': 'CL=F', 'USOIL': 'CL=F', 'BRENT': 'BZ=F', 'UKOIL': 'BZ=F', 'USDVND': 'VND=X'}
_global_cache_file = os.path.join(_DASHBOARD_DATA_DIR, "global_chart_cache.json")
_global_cache, _global_lock, _global_disk_lock, _global_last_disk_save = {}, threading.Lock(), threading.Lock(), 0.0
if os.path.exists(_global_cache_file):
    try:
        with open(_global_cache_file, encoding='utf-8') as f: _global_cache = json.load(f)
        if _global_cache: _global_last_disk_save = time.time()
    except Exception: pass

def _save_global_cache_to_disk(snapshot=None):
    try:
        if snapshot is None:
            with _global_lock: snapshot = dict(_global_cache)
        with _global_disk_lock:
            os.makedirs(os.path.dirname(_global_cache_file), exist_ok=True)
            tmp = _global_cache_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f: json.dump(snapshot, f, ensure_ascii=False)
            os.replace(tmp, _global_cache_file)
    except Exception: pass

def _fetch_global_chart(sym, tf='1D', limit=800, before_date=None):
    raw_sym = _GLOBAL_MAP.get(str(sym).upper().strip())
    if not raw_sym: return None
    now, lim = time.time(), max(1, int(limit or 800))
    with _global_lock:
        entry = _global_cache.get(raw_sym)
        has_data = bool(entry and entry.get('daily'))
        need_fetch = not entry or (now - entry.get('ts', 0) >= 60.0)
        if need_fetch: _global_cache.setdefault(raw_sym, {'daily': []})['ts'] = now + 10
    if need_fetch:
        def _fetch():
            global _global_last_disk_save
            import urllib.request
            url = f'https://query1.finance.yahoo.com/v8/finance/chart/{raw_sym}?interval=1d&range=20y'
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            try:
                with urllib.request.urlopen(req, timeout=6) as r: res = json.loads(r.read().decode())['chart']['result'][0]
                ts, q = res.get('timestamp') or [], res['indicators']['quote'][0]
                daily = [{'time': datetime.fromtimestamp(ts[i]).strftime('%Y-%m-%d'), 'open': round(q['open'][i] or q['close'][i], 2), 'high': round(q['high'][i] or q['close'][i], 2), 'low': round(q['low'][i] or q['close'][i], 2), 'close': round(q['close'][i], 2), 'volume': q['volume'][i] or 0} for i in range(len(ts)) if q['close'][i] is not None]
                with _global_lock:
                    now_save = time.time()
                    _global_cache[raw_sym] = {'daily': daily, 'ts': now_save}
                    need_save = not os.path.exists(_global_cache_file) or now_save - _global_last_disk_save >= 300.0
                    if need_save: _global_last_disk_save = now_save
                    snap = dict(_global_cache) if need_save else None
                if snap is not None: _save_global_cache_to_disk(snap)
            except Exception: pass
        threading.Thread(target=_fetch, daemon=True).start() if has_data else _fetch()
    with _global_lock: raw_daily = list((_global_cache.get(raw_sym) or {}).get('daily') or [])
    if not raw_daily: return None
    tf_up = str(tf).upper().strip()
    if tf_up in ('1W', 'W', '1M', 'M'):
        groups = {}
        for b in raw_daily:
            k = datetime.fromisoformat(b['time']).isocalendar()[:2] if tf_up in ('1W', 'W') else b['time'][:7]
            if k not in groups: groups[k] = dict(b)
            else:
                g = groups[k]
                g['high'] = max(g['high'], b['high']); g['low'] = min(g['low'], b['low']); g['close'] = b['close']; g['volume'] += b['volume']; g['time'] = b['time']
        bars = list(groups.values())
    else: bars = raw_daily
    if before_date: bars = [b for b in bars if b['time'] < str(before_date)]
    has_more = len(bars) > lim
    bars = bars[-(lim + 1):]
    candles, volume = [], []
    for i, b in enumerate(bars):
        pct = round(((b['close'] - bars[i-1]['close']) / bars[i-1]['close'] * 100), 2) if i > 0 else 0.0
        candles.append({'time': b['time'], 'open': b['open'], 'high': b['high'], 'low': b['low'], 'close': b['close'], 'pct': pct})
        volume.append({'time': b['time'], 'value': b['volume'], 'color': '#26a69a' if b['close'] >= b['open'] else '#ef5350'})
    return {'symbol': str(sym).upper(), 'timeframe': tf, 'candles': candles[-lim:], 'volume': volume[-lim:], 'vol_forecast': None, 'rs': None, 'has_more': has_more, 'signal': None, 'history_signals': [], 'is_global': True}

def fetch_chart_candles(symbol, tf="1D", limit=800, before_date=None):
    """Fetch + build candles/volume cho panel CHART.
    - limit: số nến tối đa muốn trả (default 400 ≈ 1.8 năm D — đủ 200 nến lùi cho MA200).
    - before_date: chuỗi 'YYYY-MM-DD' — nếu set, chỉ lấy bar CŨ HƠN date này
      (dùng cho lazy load lịch sử khi user kéo trái đến đầu dữ liệu).
    """
    symbol = symbol.upper().strip()
    tf_upper = tf.upper().strip()
    min_limit = 50 if before_date else 5
    limit = max(min_limit, min(1000, int(limit or 400)))

    if before_date:
        try:
            if str(before_date).isdigit():
                to_ts = int(before_date) - 1
            else:
                from datetime import date as _date
                bd = _date.fromisoformat(str(before_date))
                to_ts = int(datetime(bd.year, bd.month, bd.day, tzinfo=TZ_VN).timestamp()) - 1
        except Exception:
            now_dt = datetime.now(TZ_VN)
            to_ts = int(datetime(now_dt.year, now_dt.month, now_dt.day, tzinfo=TZ_VN).timestamp()) + 86400
    else:
        now_dt = datetime.now(TZ_VN)
        to_ts = int(datetime(now_dt.year, now_dt.month, now_dt.day, tzinfo=TZ_VN).timestamp()) + 86400

    if tf_upper in ("15M", "15P", "15"):
        target_tf = "15m"
        fetch_limit = limit
        days_back = max(10, int(limit / 15 * 1.6) + 2)
        from_ts = max(0, to_ts - days_back * 86400)
    elif tf_upper in ("1H", "60M", "60"):
        target_tf = "1h"
        fetch_limit = limit
        days_back = max(30, int(limit / 5 * 1.6) + 3)
        from_ts = max(0, to_ts - days_back * 86400)
    elif tf_upper in ("1W", "W", "WEEK", "WEEKLY"):
        fetch_limit = limit * 7 + 60; from_ts = max(0, to_ts - fetch_limit * 86400)
        target_tf = "1W"
    elif tf_upper in ("1M", "M", "MONTH", "MONTHLY"):
        fetch_limit = limit * 31 + 90; from_ts = max(0, to_ts - fetch_limit * 86400)
        target_tf = "1M"
    else:
        fetch_limit = max(150, limit)
        from_ts = max(0, to_ts - int((5000 if not before_date else fetch_limit) * 1.6 + 30) * 86400)
        target_tf = "1D"

    try:
        raw_bars = None
        df_cached = None
        if target_tf in ("15m", "1h"):
            res_code = "15" if target_tf == "15m" else "60"
            raw_bars = _fetch_candle_raw_intraday(symbol, res_code, from_ts, to_ts)
        else:
            if _get_history_cache:
                try:
                    with _cache_lock:
                        cache_dict = _get_history_cache() if callable(_get_history_cache) else _get_history_cache
                        df_c = cache_dict.get(symbol) if isinstance(cache_dict, dict) else None
                    if df_c is not None and len(df_c) >= 60:
                        df_cached = df_c; fl = limit if target_tf == "1D" else fetch_limit
                        df_sub = df_cached[df_cached.index < pd.to_datetime(before_date)].tail(fl) if before_date else df_cached.tail(fl)
                        raw_bars = []
                        for row in df_sub.itertuples():
                            idx_dt = row.Index
                            t_str = idx_dt.strftime("%Y-%m-%d") if hasattr(idx_dt, 'strftime') else str(idx_dt)[:10]
                            raw_bars.append({
                                "t": int(idx_dt.timestamp()),
                                "time_str": t_str,
                                "open": float(row.open), "high": float(row.high),
                                "low": float(row.low), "close": float(row.close),
                                "volume": float(row.volume)
                            })
                except Exception:
                    raw_bars = None

            if not raw_bars or (before_date and len(raw_bars) < 50):
                raw_bars = _fetch_candle_raw_daily(symbol, from_ts, to_ts)
                
                # --- TỐI ƯU (LAZY CACHING): Lưu mã lẻ vào history_cache để tránh spam DStock mỗi 5s ---
                if raw_bars and not before_date and _get_history_cache:
                    try:
                        bars_for_df = []
                        for b in raw_bars:
                            dt = datetime.fromtimestamp(b["t"] + 25200, timezone.utc).replace(tzinfo=None)
                            bars_for_df.append({
                                "time": dt, "open": b["open"], "high": b["high"], 
                                "low": b["low"], "close": b["close"], "volume": b["volume"]
                            })
                        if bars_for_df:
                            df_new = pd.DataFrame(bars_for_df)
                            df_new.set_index("time", inplace=True)
                            if _calc_vpa_flag_fn:
                                try:
                                    df_new['vpa_flag'] = _calc_vpa_flag_fn(df_new)
                                except Exception:
                                    pass
                            df_cached = df_new  # Re-use for VPA calculation
                            with _cache_lock:
                                cache_dict = _get_history_cache() if callable(_get_history_cache) else _get_history_cache
                                if isinstance(cache_dict, dict):
                                    cache_dict[symbol] = df_new
                    except Exception as e:
                        print(f"  [Dashboard] Lỗi Lazy Cache cho mã {symbol}: {e}")
    except Exception as exc:
        return None, str(exc)
    if not raw_bars:
        return None, "no_data_from_source"

    # --- BẮC CẦU LIVE PRICE (Patch nến thô cuối cùng) ---
    live_data = None
    if raw_bars and not before_date:
        # 1. Ưu tiên 1: Lấy từ _heatmap_cache (siêu tốc, update 5s/lần)
        with _heatmap_lock:
            h_data = _heatmap_cache.get("data", {})
            h_updated = _heatmap_cache.get("updated_at", 0)
            
            # Chỉ dùng Heatmap nếu dữ liệu vẫn còn tươi (được update trong vòng 60s)
            if time.time() - h_updated <= 60:
                if symbol in h_data and "price" in h_data[symbol]:
                    live_data = h_data[symbol]
        
        # 2. Ưu tiên 2 (Fallback): Lấy qua hàm ngoại vi (cache 5s)
        if live_data is None and _extra_quote_fn:
            now_ts_sec = time.time()
            need_fetch = False
            with _extra_quote_lock:
                cached_eq = _extra_quote_cache.get(symbol)
                if not cached_eq or now_ts_sec - cached_eq.get("ts", 0) > 4.5:
                    need_fetch = True
                    _extra_quote_cache[symbol] = {"ts": now_ts_sec + 10}
                else:
                    live_data = cached_eq
            
            if need_fetch:
                try:
                    fresh = _extra_quote_fn([symbol]) or {}
                    if symbol in fresh and "price" in fresh[symbol]:
                        live_data = fresh[symbol]
                        with _extra_quote_lock:
                            _extra_quote_cache[symbol] = {
                                "price": live_data["price"], 
                                "pct": live_data.get("pct", 0), 
                                "open": live_data.get("open"),
                                "high": live_data.get("high"),
                                "low": live_data.get("low"),
                                "volume": live_data.get("volume"),
                                "date": live_data.get("date"),
                                "ts": now_ts_sec
                            }
                except Exception as e:
                    print(f"  [Dashboard] ❌ Fallback live price cho {symbol} lỗi: {e}")

    # Áp dụng dữ liệu live vào cây nến cuối cùng nếu có (phải trùng ngày)
    if live_data and raw_bars and not before_date:
        last_b = raw_bars[-1]
        live_d, dt_str = live_data.get("date"), last_b.get("time_str") or time.strftime("%Y-%m-%d", time.gmtime(last_b["t"] + 25200))
        if live_d and live_d == dt_str and live_data.get("price") is not None and live_data["price"] > 0:
            p = float(live_data["price"])
            if target_tf in ("15m", "1h"):
                last_b["close"] = p; last_b["high"] = max(last_b.get("high", 0), p); last_b["low"] = min(last_b.get("low", float('inf')), p)
            else:
                for k in ("open", "high", "low", "volume"):
                    if live_data.get(k) is not None: last_b[k] = live_data[k]
                last_b["close"] = p; last_b["high"] = max(last_b.get("high", 0), p); last_b["low"] = min(last_b.get("low", float('inf')), p)
    # ------------------------------------------------

    if target_tf in ("15m", "1h"):
        final_bars = [{"time": b["t"], "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"], "volume": b["volume"]} for b in raw_bars[-limit:]]
    elif target_tf == "1W":
        weeks = {}
        for bar in raw_bars:
            dt = datetime.fromtimestamp(bar["t"], tz=TZ_VN)
            key = (dt.isocalendar()[0], dt.isocalendar()[1])
            if key not in weeks:
                weeks[key] = {
                    "time": dt.strftime("%Y-%m-%d"),
                    "open": bar["open"], "high": bar["high"], "low": bar["low"],
                    "close": bar["close"], "volume": bar["volume"]
                }
            else:
                w = weeks[key]
                w["high"] = max(w["high"], bar["high"])
                w["low"] = min(w["low"], bar["low"])
                w["close"] = bar["close"]
                w["volume"] += bar["volume"]
                w["time"] = dt.strftime("%Y-%m-%d")
        final_bars = list(weeks.values())

    elif target_tf == "1M":
        months = {}
        for bar in raw_bars:
            dt = datetime.fromtimestamp(bar["t"], tz=TZ_VN)
            key = (dt.year, dt.month)
            if key not in months:
                months[key] = {
                    "time": dt.strftime("%Y-%m-%d"),
                    "open": bar["open"], "high": bar["high"], "low": bar["low"],
                    "close": bar["close"], "volume": bar["volume"]
                }
            else:
                m = months[key]
                m["high"] = max(m["high"], bar["high"])
                m["low"] = min(m["low"], bar["low"])
                m["close"] = bar["close"]
                m["volume"] += bar["volume"]
                m["time"] = dt.strftime("%Y-%m-%d")
        final_bars = list(months.values())

    else:
        final_bars = []
        for bar in raw_bars:
            dt_str = bar.get("time_str") or time.strftime("%Y-%m-%d", time.gmtime(bar["t"] + 25200))
            final_bars.append({
                "time": dt_str,
                "open": bar["open"], "high": bar["high"], "low": bar["low"],
                "close": bar["close"], "volume": bar["volume"]
            })

    final_bars = final_bars[-limit:]
    if not final_bars:
        return None, "no_data_after_resample"

    if target_tf == "1D" and len(final_bars) >= 2:
        b1, b2 = final_bars[-2], final_bars[-1]
        if b1["time"] == b2["time"] or (b1["close"] == b2["close"] and b1["open"] == b2["open"] and b1["volume"] == b2["volume"]):
            final_bars.pop()

    vpa_flags_by_date = {}
    signal_info, history_signals = None, []
    has_enough_bars = (df_cached is not None and len(df_cached) >= 30) or (raw_bars and len(raw_bars) >= 30)
    if target_tf == "1D" and has_enough_bars:
        try:
            if df_cached is not None:
                shared_df = df_cached
                if 'vpa_flag' in shared_df.columns:
                    for idx, val in shared_df['vpa_flag'].items():
                        if pd.notna(val):
                            vpa_flags_by_date[idx.strftime("%Y-%m-%d")] = int(val)
                else:
                    if _calc_vpa_flag_fn:
                        flags = _calc_vpa_flag_fn(shared_df)
                        for idx, f in flags.items():
                            vpa_flags_by_date[idx.strftime("%Y-%m-%d")] = int(f)
            else:
                shared_df = pd.DataFrame(
                    {k: [b[k] for b in raw_bars] for k in ("open","high","low","close","volume")},
                    index=pd.DatetimeIndex([datetime.fromtimestamp(b["t"]+25200, tz=timezone.utc) for b in raw_bars])
                )
                if _calc_vpa_flag_fn:
                    flags = _calc_vpa_flag_fn(shared_df).tolist()
                    for bar, f in zip(raw_bars, flags):
                        dt_str = time.strftime("%Y-%m-%d", time.gmtime(bar["t"] + 25200))
                        vpa_flags_by_date[dt_str] = int(f)
            
            fn = _calc_signals_fn or _default_calc_signals
            signal_info, history_signals = fn(shared_df)
            if isinstance(signal_info, dict) and final_bars:
                signal_info = {**signal_info, "date": str(final_bars[-1]["time"])}
        except Exception:
            pass

    candles = []
    volume = []
    
    for b in final_bars:
        t_val = b["time"]
        o, c = b.get("open") or b.get("close") or 0.0, b.get("close") or 0.0
        h, l = b.get("high") or max(o, c), b.get("low") or min(o, c)
        v = b.get("volume") or 0.0
        candles.append({"time": t_val, "open": o, "high": h, "low": l, "close": c})
        color = "#26a69a" if c >= o else "#ef5350"
        flag = vpa_flags_by_date.get(t_val)
        if flag:
            color = _VPA_FLAG_COLOR.get(flag) or color
        volume.append({"time": t_val, "value": v, "color": color})

    has_more = before_date is not None and len(final_bars) >= 20
    today_vol = (live_data.get("volume") if live_data else None) or (raw_bars[-1].get("volume") if raw_bars else None)
    vf_data = _vol_forecast_fn(symbol, current_vol=today_vol) if (_vol_forecast_fn and not before_date) else None

    payload = {
        "symbol": symbol,
        "timeframe": target_tf,
        "candles": candles,
        "volume": volume,
        "vol_forecast": vf_data,
        "last_date": str(candles[-1]["time"]),
        "has_more": has_more,
        "signal": signal_info,
        "history_signals": history_signals,
    }
    return _attach_rs_payload(payload, symbol), None

@app.route("/api/lightweight_chart/<symbol>")
def api_lightweight_chart(symbol):
    symbol = symbol.upper().strip()
    if symbol in _GLOBAL_MAP:
        res = _fetch_global_chart(symbol, request.args.get("tf") or "1D", request.args.get("limit") or 800, before_date=(request.args.get("before") or "").strip() or None)
        if res: return jsonify(res)
    tf = (request.args.get("tf") or "1D").strip()
    before_date = (request.args.get("before") or "").strip() or None

    try:
        limit = int(request.args.get("limit", 800) or 800)
    except (TypeError, ValueError):
        limit = 800
    limit = max(5, min(1000, limit))

    if before_date:
        dchart_data, err = fetch_chart_candles(symbol, tf, limit, before_date=before_date)
        if not err and dchart_data and dchart_data.get("candles"):
            return jsonify(dchart_data)
        return jsonify({"error": "data_unavailable", "symbol": symbol,
                        "detail": err or "no_data"}), 502

    nocache = (request.args.get("nocache") == "1") or (request.args.get("refresh") == "1")
    is_short = (limit <= 50) or nocache
    cache_key = (symbol, tf, "short") if is_short else (symbol, tf)
    now_ts = time.time()
    ttl = 2.5 if is_short else _LITE_CHART_CACHE_TTL

    with _lite_chart_cache_lock:
        entry = _lite_chart_cache.get(cache_key)
        if entry and (now_ts - entry.get("ts", 0)) < ttl and entry.get("payload", {}).get("candles"):
            return jsonify(_attach_rs_payload(entry["payload"], symbol))
        ev = _lite_chart_inflight.get(cache_key)
        if owner := (ev is None): ev = _lite_chart_inflight[cache_key] = threading.Event()

    err = None
    if not owner:
        ev.wait(timeout=12)
        with _lite_chart_cache_lock:
            if (e2 := _lite_chart_cache.get(cache_key)) and e2.get("payload", {}).get("candles"):
                return jsonify(_attach_rs_payload(e2["payload"], symbol))
    else:
        try:
            dchart_data, err = fetch_chart_candles(symbol, tf, limit)
            if not err and dchart_data and dchart_data.get("candles"):
                dchart_data["has_more"] = True
                with _lite_chart_cache_lock:
                    if len(_lite_chart_cache) >= _LITE_CHART_CACHE_MAX and cache_key not in _lite_chart_cache:
                        _lite_chart_cache.pop(min(_lite_chart_cache, key=lambda k: _lite_chart_cache[k].get("ts", 0)), None)
                    _lite_chart_cache[cache_key] = {"payload": dchart_data, "ts": time.time()}
                return jsonify(_attach_rs_payload(dchart_data, symbol))
        finally:
            with _lite_chart_cache_lock:
                if done := _lite_chart_inflight.pop(cache_key, None): done.set()

    if entry and entry.get("payload", {}).get("candles"):
        return jsonify(_attach_rs_payload(entry["payload"], symbol))
    return jsonify({"error": "data_unavailable", "symbol": symbol, "detail": err or "no_data"}), 502

@app.route("/api/cache_info")
def api_cache_info():
    cache = _get_history_cache() if _get_history_cache else {}
    info = []
    with _cache_lock:
        for sym, df in list(cache.items())[:10]:
            if df is not None and len(df) > 0:
                info.append({"symbol": sym, "rows": len(df),
                             "last_date": str(df.index[-1].date())})
    return jsonify({"total_symbols": len(cache), "sample": info,
                    "updated_at": datetime.now(TZ_VN).strftime("%H:%M:%S")})

@app.route("/api/status")
def api_status():
    cache = _get_history_cache() if _get_history_cache else {}
    return jsonify({"status": "running", "cache_symbols": len(cache),
                    "server_time": datetime.now(TZ_VN).strftime("%H:%M:%S %d/%m/%Y")})

@app.route("/api/config")
def api_config():
    try:
        import sys
        sf = sys.modules.get('scanner_full') or sys.modules.get('__main__')
        if not hasattr(sf, 'SESSION_MORNING_START'):
            import scanner_full as sf
        m_start = getattr(sf, 'SESSION_MORNING_START', 85500)
        m_end   = getattr(sf, 'SESSION_MORNING_END', 113000)
        a_start = getattr(sf, 'SESSION_AFTERNOON_START', 130000)
        a_end   = getattr(sf, 'SESSION_AFTERNOON_END', 233000)
    except Exception:
        m_start, m_end, a_start, a_end = 85500, 113000, 130000, 233000

    return jsonify({
        "signal_ttl_sec": SIGNAL_TTL_SEC,
        "heatmap_ttl_sec": _heatmap_poll_interval(),
        "market_health_ttl_sec": MARKET_HEALTH_TTL_SEC,
        "session_morning_start": m_start,
        "session_morning_end": m_end,
        "session_afternoon_start": a_start,
        "session_afternoon_end": a_end,
    })

@app.route("/api/alerts", methods=["GET", "POST"])
def api_alerts():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        try:
            payload = _validate_alert_rule_payload(data)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400
        now = _now_vn_iso()
        with _price_alert_lock, _price_alert_conn() as conn:
            cur = conn.execute("""
                INSERT INTO price_alert_rules
                (client_id, symbol, left_type, left_ma_kind, left_period, operator,
                 right_type, right_value, right_ma_kind, right_period,
                 notify_dashboard, notify_telegram, telegram_chat_id,
                 after_trigger, active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """, (
                payload["client_id"], payload["symbol"], payload["left_type"],
                payload["left_ma_kind"], payload["left_period"], payload["operator"],
                payload["right_type"], payload["right_value"], payload["right_ma_kind"],
                payload["right_period"], payload["notify_dashboard"],
                payload["notify_telegram"], payload["telegram_chat_id"],
                payload["after_trigger"], now, now,
            ))
            conn.commit()
            row = conn.execute("SELECT * FROM price_alert_rules WHERE id=?", (cur.lastrowid,)).fetchone()
        return jsonify({"rule": _rule_to_dict(row)})

    client_id = _get_alert_client_id()
    if not client_id:
        return jsonify({"error": "missing_client_id"}), 400
    with _price_alert_lock, _price_alert_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM price_alert_rules
            WHERE client_id=?
            ORDER BY active DESC, updated_at DESC, id DESC
        """, (client_id,)).fetchall()
    return jsonify({"rules": [_rule_to_dict(row) for row in rows]})


@app.route("/api/alerts/<int:rule_id>/toggle", methods=["POST"])
def api_alert_toggle(rule_id):
    data = request.get_json(silent=True) or {}
    client_id = _get_alert_client_id(data)
    active = 1 if data.get("active") else 0
    if not client_id:
        return jsonify({"error": "missing_client_id"}), 400
    with _price_alert_lock, _price_alert_conn() as conn:
        conn.execute("""
            UPDATE price_alert_rules SET active=?, updated_at=?
            WHERE id=? AND client_id=?
        """, (active, _now_vn_iso(), rule_id, client_id))
        conn.commit()
        row = conn.execute("""
            SELECT * FROM price_alert_rules WHERE id=? AND client_id=?
        """, (rule_id, client_id)).fetchone()
    if not row:
        return jsonify({"error": "not_found"}), 404
    return jsonify({"rule": _rule_to_dict(row)})


@app.route("/api/alerts/<int:rule_id>", methods=["PUT", "DELETE"])
def api_alert_update_or_delete(rule_id):
    if request.method == "PUT":
        data = request.get_json(silent=True) or {}
        client_id = _get_alert_client_id(data)
        if not client_id:
            return jsonify({"error": "missing_client_id"}), 400
        try:
            payload = _validate_alert_rule_payload(data)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400
        with _price_alert_lock, _price_alert_conn() as conn:
            conn.execute("""
                UPDATE price_alert_rules SET
                    symbol=?, left_type=?, left_ma_kind=?, left_period=?, operator=?,
                    right_type=?, right_value=?, right_ma_kind=?, right_period=?,
                    notify_dashboard=?, notify_telegram=?, telegram_chat_id=?,
                    after_trigger=?, updated_at=?
                WHERE id=? AND client_id=?
            """, (
                payload["symbol"], payload["left_type"], payload["left_ma_kind"],
                payload["left_period"], payload["operator"], payload["right_type"],
                payload["right_value"], payload["right_ma_kind"], payload["right_period"],
                payload["notify_dashboard"], payload["notify_telegram"],
                payload["telegram_chat_id"], payload["after_trigger"], _now_vn_iso(),
                rule_id, client_id,
            ))
            conn.commit()
            row = conn.execute("""
                SELECT * FROM price_alert_rules WHERE id=? AND client_id=?
            """, (rule_id, client_id)).fetchone()
        if not row:
            return jsonify({"error": "not_found"}), 404
        return jsonify({"rule": _rule_to_dict(row)})

    client_id = _get_alert_client_id()
    if not client_id:
        return jsonify({"error": "missing_client_id"}), 400
    with _price_alert_lock, _price_alert_conn() as conn:
        cur = conn.execute("""
            DELETE FROM price_alert_rules WHERE id=? AND client_id=?
        """, (rule_id, client_id))
        conn.commit()
    return jsonify({"deleted": cur.rowcount > 0})


@app.route("/api/alerts/feed")
def api_alert_feed():
    client_id = _get_alert_client_id()
    if not client_id:
        return jsonify({"error": "missing_client_id"}), 400
    try:
        limit = max(1, min(50, int(request.args.get("limit", 20))))
    except (TypeError, ValueError):
        limit = 20
    with _price_alert_lock, _price_alert_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM price_alert_events
            WHERE client_id=?
            ORDER BY id DESC
            LIMIT ?
        """, (client_id, limit)).fetchall()
        unseen = conn.execute("""
            SELECT COUNT(*) AS n FROM price_alert_events
            WHERE client_id=? AND seen=0
        """, (client_id,)).fetchone()["n"]
    return jsonify({"events": [_event_to_dict(row) for row in rows], "unseen_count": unseen})


@app.route("/api/alerts/seen", methods=["POST"])
def api_alert_seen():
    data = request.get_json(silent=True) or {}
    client_id = _get_alert_client_id(data)
    if not client_id:
        return jsonify({"error": "missing_client_id"}), 400
    with _price_alert_lock, _price_alert_conn() as conn:
        conn.execute("UPDATE price_alert_events SET seen=1 WHERE client_id=?", (client_id,))
        conn.commit()
    return jsonify({"ok": True})


@app.route("/api/alerts/test_telegram", methods=["POST"])
def api_alert_test_telegram():
    data = request.get_json(silent=True) or {}
    chat_id = str(data.get("telegram_chat_id") or "").strip()
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not chat_id:
        return jsonify({"error": "missing_telegram_chat_id"}), 400
    if not token:
        return jsonify({"error": "telegram_bot_token_not_configured"}), 503
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": "Test cảnh báo từ Dashboard", "parse_mode": "HTML"},
            timeout=10,
        )
        if not resp.ok:
            return jsonify({"error": "telegram_error", "detail": resp.text[:500]}), 400
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

@app.route("/journal")
def journal_view():
    return Response(JOURNAL_HTML, mimetype="text/html")

@app.route("/journal/uploads/<path:filename>")
def journal_upload(filename):
    _init_journal_storage()
    return send_from_directory(JOURNAL_UPLOAD_DIR, filename)

@app.route("/api/journal/me")
def api_journal_me():
    return jsonify({"admin": _is_admin()})

@app.route("/api/journal/login", methods=["POST"])
def api_journal_login():
    admin_password = os.environ.get("DASHBOARD_ADMIN_PASSWORD", "")
    if not admin_password:
        return jsonify({"error": "admin_password_not_configured"}), 503
    data = request.get_json(silent=True) or {}
    password = str(data.get("password", ""))
    if not hmac.compare_digest(password, admin_password):
        return jsonify({"error": "invalid_password"}), 401
    session["journal_admin"] = True
    return jsonify({"admin": True})

@app.route("/api/journal/logout", methods=["POST"])
def api_journal_logout():
    session.pop("journal_admin", None)
    return jsonify({"admin": False})

@app.route("/api/journal/entries")
def api_journal_entries():
    symbol = request.args.get("symbol", "").upper().strip()
    status = request.args.get("status", "").strip()
    with _journal_lock, _journal_conn() as conn:
        where, params = [], []
        if symbol:
            where.append("symbol LIKE ?")
            params.append(f"%{symbol}%")
        if status:
            where.append("status=?")
            params.append(status)
        sql = "SELECT * FROM journal_entries"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY COALESCE(buy_date, created_at) DESC, id DESC"
        rows = conn.execute(sql, params).fetchall()
        ids = [row["id"] for row in rows]
        image_map = {entry_id: [] for entry_id in ids}
        if ids:
            marks = ",".join("?" for _ in ids)
            img_rows = conn.execute(
                f"SELECT * FROM journal_images WHERE entry_id IN ({marks}) ORDER BY id",
                ids,
            ).fetchall()
            for img in img_rows:
                image_map.setdefault(img["entry_id"], []).append({
                    "id": img["id"],
                    "url": f"/journal/uploads/{img['filename']}",
                    "filename": img["filename"],
                    "original_name": img["original_name"] or "",
                    "created_at": img["created_at"],
                })
        entries = [_entry_to_dict(row, image_map.get(row["id"], [])) for row in rows]
    return jsonify({"entries": entries, "count": len(entries), "admin": _is_admin()})

@app.route("/api/journal/warning")
def api_journal_warning():
    _init_journal_storage()
    raw = JOURNAL_WARNING_PATH.read_text(encoding="utf-8") if JOURNAL_WARNING_PATH.exists() else ""
    try:
        data = json.loads(raw) if raw.strip().startswith("{") else {"text": raw, "tone": "normal"}
    except Exception:
        data = {"text": raw, "tone": "normal"}
    return jsonify({"text": data.get("text", ""), "tone": data.get("tone", "normal"), "admin": _is_admin()})

@app.route("/api/journal/warning", methods=["PUT"])
@require_journal_admin
def api_journal_warning_update():
    _init_journal_storage()
    data = request.get_json(silent=True) or {}
    text = _safe_text(data.get("text"), 5000)
    tone = _safe_text(data.get("tone"), 20) or "normal"
    if tone not in ("green", "red", "normal"):
        tone = "normal"
    JOURNAL_WARNING_PATH.write_text(json.dumps({"text": text, "tone": tone}, ensure_ascii=False), encoding="utf-8")
    return jsonify({"ok": True})

@app.route("/api/journal/entries", methods=["POST"])
@require_journal_admin
def api_journal_create():
    data = request.get_json(silent=True) or {}
    symbol = _safe_text(data.get("symbol"), 20).upper()
    if not symbol:
        return jsonify({"error": "symbol_required"}), 400
    now = _now_vn_iso()
    with _journal_lock, _journal_conn() as conn:
        cur = conn.execute("""
            INSERT INTO journal_entries
                (symbol, buy_date, signal, price, stoploss, target, title, notes, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            symbol,
            _safe_text(data.get("buy_date"), 20),
            _safe_text(data.get("signal"), 120),
            _safe_text(data.get("price"), 40),
            _safe_text(data.get("stoploss"), 40),
            _safe_text(data.get("target"), 40),
            _safe_text(data.get("title"), 240),
            _safe_text(data.get("notes"), 5000),
            _safe_text(data.get("status"), 40) or "check",
            now,
            now,
        ))
        conn.commit()
        entry_id = cur.lastrowid
    return jsonify({"id": entry_id, "ok": True})

@app.route("/api/journal/entries/<int:entry_id>", methods=["PUT"])
@require_journal_admin
def api_journal_update(entry_id):
    data = request.get_json(silent=True) or {}
    symbol = _safe_text(data.get("symbol"), 20).upper()
    if not symbol:
        return jsonify({"error": "symbol_required"}), 400
    with _journal_lock, _journal_conn() as conn:
        cur = conn.execute("""
            UPDATE journal_entries
            SET symbol=?, buy_date=?, signal=?, price=?, stoploss=?, target=?, title=?, notes=?, status=?, updated_at=?
            WHERE id=?
        """, (
            symbol,
            _safe_text(data.get("buy_date"), 20),
            _safe_text(data.get("signal"), 120),
            _safe_text(data.get("price"), 40),
            _safe_text(data.get("stoploss"), 40),
            _safe_text(data.get("target"), 40),
            _safe_text(data.get("title"), 240),
            _safe_text(data.get("notes"), 5000),
            _safe_text(data.get("status"), 40) or "check",
            _now_vn_iso(),
            entry_id,
        ))
        conn.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "not_found"}), 404
    return jsonify({"ok": True})

@app.route("/api/journal/entries/<int:entry_id>", methods=["DELETE"])
@require_journal_admin
def api_journal_delete(entry_id):
    with _journal_lock, _journal_conn() as conn:
        imgs = conn.execute("SELECT filename FROM journal_images WHERE entry_id=?", (entry_id,)).fetchall()
        cur = conn.execute("DELETE FROM journal_entries WHERE id=?", (entry_id,))
        conn.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "not_found"}), 404
    for img in imgs:
        try:
            (JOURNAL_UPLOAD_DIR / img["filename"]).unlink(missing_ok=True)
        except Exception:
            pass
    return jsonify({"ok": True})

@app.route("/api/journal/entries/<int:entry_id>/images", methods=["POST"])
@require_journal_admin
def api_journal_upload_image(entry_id):
    files = request.files.getlist("images")
    if not files:
        return jsonify({"error": "images_required"}), 400
    saved = []
    now = _now_vn_iso()
    with _journal_lock, _journal_conn() as conn:
        entry = conn.execute("SELECT id FROM journal_entries WHERE id=?", (entry_id,)).fetchone()
        if not entry:
            return jsonify({"error": "not_found"}), 404
        for file in files:
            ext = _uploaded_ext(file.filename)
            if ext not in JOURNAL_ALLOWED_EXT:
                return jsonify({"error": f"unsupported_file_type:{ext or 'none'}"}), 400
            filename = f"{datetime.now(TZ_VN).strftime('%Y%m%d')}_{uuid4().hex}.{ext}"
            file.save(JOURNAL_UPLOAD_DIR / filename)
            cur = conn.execute("""
                INSERT INTO journal_images (entry_id, filename, original_name, created_at)
                VALUES (?, ?, ?, ?)
            """, (entry_id, filename, _safe_text(file.filename, 240), now))
            saved.append({"id": cur.lastrowid, "url": f"/journal/uploads/{filename}", "filename": filename})
        conn.execute("UPDATE journal_entries SET updated_at=? WHERE id=?", (now, entry_id))
        conn.commit()
    return jsonify({"ok": True, "images": saved})

@app.route("/api/journal/images/<int:image_id>", methods=["DELETE"])
@require_journal_admin
def api_journal_delete_image(image_id):
    with _journal_lock, _journal_conn() as conn:
        img = conn.execute("SELECT filename FROM journal_images WHERE id=?", (image_id,)).fetchone()
        if not img:
            return jsonify({"error": "not_found"}), 404
        conn.execute("DELETE FROM journal_images WHERE id=?", (image_id,))
        conn.commit()
    try:
        (JOURNAL_UPLOAD_DIR / img["filename"]).unlink(missing_ok=True)
    except Exception:
        pass
    return jsonify({"ok": True})

_GZ_RESP_CACHE, _GZ_RESP_LOCK = {}, threading.Lock()

def _cached_gz_resp(key, sig, get_raw, ctype, cache_ctrl="no-cache", cors=False):
    accept_gz = "gzip" in (request.headers.get("Accept-Encoding", "") or "").lower()
    with _GZ_RESP_LOCK: ent = _GZ_RESP_CACHE.get(key)
    if not ent or ent[0] != sig:
        raw = get_raw()
        gz = gzip.compress(raw, compresslevel=6) if len(raw) >= _GZIP_MIN_BYTES else None
        ent = (sig, raw if key in ("/", "js") else None, gz if gz and len(gz) < len(raw) else None)
        with _GZ_RESP_LOCK: _GZ_RESP_CACHE[key] = ent
    use_gz, raw, gz = accept_gz and ent[2] is not None, ent[1], ent[2]
    if not use_gz and raw is None: return None
    resp = Response(gz if use_gz else raw, content_type=ctype)
    if use_gz: resp.headers["Content-Encoding"], resp.headers["Content-Length"], resp.headers["Vary"] = "gzip", str(len(gz)), "Accept-Encoding"
    if cache_ctrl: resp.headers["Cache-Control"] = cache_ctrl
    if cors: resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp

@app.route("/data/<path:filename>")
def serve_data_static(filename):
    """Phục vụ trực tiếp các file JSON tĩnh từ scanner/data/trade-journal/ cho Cloudflare Pages & Dashboard."""
    if filename == "market_bundle.json" and not hasattr(serve_data_static, "_mb"): setattr(serve_data_static, "_mb", print("  [Dashboard] ✅ Trình duyệt đã nạp MARKET_BUNDLE từ đĩa."))
    base_dir = os.path.realpath(_DASHBOARD_DATA_DIR)
    file_path = os.path.realpath(os.path.join(base_dir, filename))
    if (not file_path.startswith(base_dir + os.sep)) or not os.path.isfile(file_path): return jsonify({"error": "not_found"}), 404
    if filename.lower().endswith(".json") and "gzip" in (request.headers.get("Accept-Encoding", "") or "").lower():
        try:
            st = os.stat(file_path)
            if resp := _cached_gz_resp(f"d:{filename}", (st.st_mtime_ns, st.st_size), lambda: Path(file_path).read_bytes(), "application/json", cors=True):
                return resp
        except Exception: pass
    resp = send_from_directory(_DASHBOARD_DATA_DIR, filename, mimetype="application/json")
    resp.headers["Access-Control-Allow-Origin"], resp.headers["Cache-Control"] = "*", "no-cache"
    return resp

@app.route("/")
def index():
    return _cached_gz_resp("/", None, lambda: DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8", cache_ctrl=None)

@app.route("/dashboard-main.js")
def dashboard_main_js():
    """JS chính của dashboard — tách khỏi DASHBOARD_HTML; cache sẵn bản gốc + gzip trong RAM."""
    def _build():
        js = DASHBOARD_MAIN_JS
        for k, v in (("__HMAP_COLS_CONFIG__", json.dumps(HMAP_COLS_CONFIG, ensure_ascii=False)), ("__TS_POOL_CONFIG__", json.dumps(TS_POOL_CONFIG, ensure_ascii=False)), ("__MARKET_HEALTH_TTL_SEC__", str(MARKET_HEALTH_TTL_SEC)), ("__SIGNAL_TTL_SEC__", str(SIGNAL_TTL_SEC)), ("__HEATMAP_LIVE_TTL_SEC__", str(HEATMAP_LIVE_TTL_SEC))):
            js = js.replace(k, v)
        return js.encode("utf-8")
    return _cached_gz_resp("js", None, _build, "application/javascript; charset=utf-8")

def start_dashboard(alerted_today_ref, history_cache_ref, cache_lock_ref,
                    fetch_heatmap_fn, signal_emoji_ref, signal_rank_ref,
                    vol_forecast_fn=None,
                    calc_vpa_flag_fn=None,
                    momentum_today_ref=None, fetch_market_health_fn=None,
                    signal_session_date_ref=None, port=8888,
                    attent_today_ref=None, breakvol_today_ref=None,
                    extra_quote_fn=None, rs_universe_ref=None,
                    calc_signals_fn=None, sync_heatmap_fn=None):
    global _get_alerted_today, _get_momentum_today, _get_attent_today, _get_breakvol_today, _get_signal_session_date, _get_history_cache, _get_rs_universe_symbols, _cache_lock
    global _fetch_heatmap_fn, _fetch_market_health_fn, _vol_forecast_fn, _calc_vpa_flag_fn, _signal_emoji, _signal_rank, _extra_quote_fn, _calc_signals_fn, _sync_heatmap_fn
    _get_alerted_today = alerted_today_ref
    _get_momentum_today = momentum_today_ref
    _get_attent_today = attent_today_ref
    _get_breakvol_today = breakvol_today_ref
    _get_signal_session_date = signal_session_date_ref
    _get_history_cache = history_cache_ref
    _get_rs_universe_symbols = rs_universe_ref
    _cache_lock        = cache_lock_ref
    _fetch_heatmap_fn  = fetch_heatmap_fn
    _fetch_market_health_fn = fetch_market_health_fn
    _vol_forecast_fn   = vol_forecast_fn
    _calc_vpa_flag_fn  = calc_vpa_flag_fn
    _signal_emoji      = signal_emoji_ref
    _signal_rank       = signal_rank_ref
    _extra_quote_fn    = extra_quote_fn
    _calc_signals_fn   = calc_signals_fn
    _sync_heatmap_fn   = sync_heatmap_fn
    load_persisted_caches()

    def _run():
        import logging
        logging.getLogger('werkzeug').setLevel(logging.ERROR)
        app.run(host="127.0.0.1", port=port, threaded=True, use_reloader=False)

    threading.Thread(target=_run, daemon=True).start()


JOURNAL_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Note</title>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600;700&family=IBM+Plex+Sans:wght@400;500;600;700&family=Barlow+Condensed:wght@600;700;800&display=swap" rel="stylesheet" media="print" onload="this.media='all'">
<style>
:root{--bg:#f6f7fb;--surface:#fff;--surf2:#eef2f7;--border:#dbe2ec;--text:#111827;--muted:#6b7280;--accent:#1a56db;--green:#27a892;--red:#e02424;--font-mono:'IBM Plex Mono',monospace;--font-ui:'Barlow Condensed',sans-serif}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:var(--font-mono);font-size:13px;min-height:100vh}
header{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:10px;padding:10px 14px;background:var(--surface);border-bottom:1px solid var(--border);box-shadow:0 1px 5px rgba(0,0,0,.06)}
h1{font-family:var(--font-ui);font-size:18px;letter-spacing:1.8px;text-transform:uppercase;color:var(--accent);white-space:nowrap}
.spacer{flex:1}
.meta{font-size:10px;color:var(--muted);white-space:nowrap}
button,.btn{height:30px;padding:0 12px;border-radius:5px;border:1px solid var(--border);background:var(--surface);color:var(--muted);font-family:var(--font-mono);font-size:12px;font-weight:700;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;text-decoration:none}
button:hover,.btn:hover{background:#eef3ff;color:var(--accent);border-color:var(--accent)}
#login-cancel:hover,#login-close:hover{background:var(--red);color:#fff;border-color:var(--red)}
button.primary{background:var(--accent);color:#fff;border-color:var(--accent)}
button.danger:hover{background:var(--red);color:#fff;border-color:var(--red)}
button.green{background:var(--surface);color:var(--muted);border-color:var(--border);}
button.green:hover{background:#eef3ff;color:var(--accent);border-color:var(--accent);}
#btn-cancel:hover{background:var(--red);color:#fff;border-color:var(--red);}
#warning-clear:hover{background:var(--red);color:#fff;border-color:var(--red);}
.header-close{width:30px;height:30px;border-radius:5px;padding:0;font-size:15px;transition:all .15s;}
.header-close:hover{background:var(--red); color:#fff; border-color:var(--red);}
 main{padding:14px;display:flex;flex-direction:column;gap:12px}
.panel{background:var(--surface);border:1px solid var(--border);border-radius:8px;overflow:hidden;box-shadow:0 1px 4px rgba(0,0,0,.05)}
.panel-h{display:flex;align-items:center;justify-content:space-between;padding:9px 12px;background:var(--surf2);border-bottom:1px solid var(--border)}
.panel-h-main{display:flex;align-items:center;gap:10px;min-width:0}
.panel-title{font-family:var(--font-ui);font-size:13px;font-weight:800;text-transform:uppercase;letter-spacing:1.6px;color:var(--accent)}
.panel-b{padding:12px}
.filters{display:flex;gap:7px;align-items:center}
.filters input{width:130px}.filters select{width:130px}
input,textarea,select{width:100%;border:1px solid var(--border);border-radius:5px;background:#fff;color:var(--text);font-family:var(--font-mono);font-size:12px;outline:none}
input,select{height:32px;padding:0 9px}
textarea{min-height:96px;padding:8px 9px;resize:vertical}
input:focus,textarea:focus,select:focus{border-color:var(--accent);box-shadow:0 0 0 2px rgba(26,86,219,.12)}
.form{display:none;grid-template-columns:1fr 1fr;gap:9px}
.form.on{display:grid}
.field.full{grid-column:1/-1}
.field label{display:block;margin-bottom:4px;font-size:10px;color:var(--muted);font-weight:700;text-transform:uppercase;letter-spacing:.7px}
.form-actions{grid-column:1/-1;display:flex;gap:8px;justify-content:flex-end;align-items:center}
.edit-panel{display:none}
.edit-panel.on{display:block}
.list{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:10px}
.card{background:#fff;border:1px solid var(--border);border-radius:8px;overflow:hidden}
.card.editing{border-color:var(--accent);box-shadow:0 0 0 2px rgba(26,86,219,.18),0 6px 18px rgba(26,86,219,.12)}
.card.editing .card-h{background:#eef3ff}
.card-h{display:flex;align-items:flex-start;gap:8px;padding:10px 11px;background:#fbfcff;border-bottom:1px solid var(--border)}
.sym{font-family:var(--font-ui);font-size:21px;font-weight:800;color:var(--accent);letter-spacing:1px;cursor:pointer}
.sym:hover{text-decoration:underline}
.ch-meta{font-size:10px;color:var(--muted);line-height:1.45}
.status{margin-left:auto;font-size:10px;font-weight:800;border-radius:999px;padding:3px 8px;border:1px solid var(--border);color:var(--muted);white-space:nowrap}
.status.bought{color:#0e7b54;background:#dcfce7;border-color:#86efac}
.status.check,.status.watching{color:#9a5b00;background:#fef3c7;border-color:#fcd34d}
.status.closed{color:#6b7280;background:#f1f5f9;border-color:#cbd5e1}
.card-b{padding:10px 11px;display:flex;flex-direction:column;gap:8px}
.title{font-weight:800;font-size:13px}
.notes{font-size:12px;line-height:1.5;white-space:pre-wrap;color:#374151}
.kv{display:flex;flex-wrap:wrap;gap:5px}
.tag{font-size:10px;padding:3px 7px;border-radius:4px;background:#f1f5f9;border:1px solid #dbe2ec;color:#475569;font-weight:700}
.imgs{display:grid;grid-template-columns:repeat(3,1fr);gap:5px}
.img-wrap{position:relative;border:1px solid var(--border);border-radius:5px;overflow:hidden;background:#f8fafc;aspect-ratio:4/3}
.img-wrap img{width:100%;height:100%;object-fit:cover;display:block;cursor:zoom-in}
.img-del{position:absolute;top:4px;right:4px;width:24px;height:24px;padding:0;border:none;border-radius:50%;background:transparent;color:rgba(255,255,255,.75);display:none;align-items:center;justify-content:center;backdrop-filter:blur(2px);transition:all .15s ease}
.img-del:hover{background:rgba(224,36,36,.95);color:#fff}
.admin .img-del{display:flex}
.card-actions{display:none;gap:7px;justify-content:flex-end;border-top:1px solid var(--border);padding:9px 11px;background:#fbfcff}
.admin .card-actions{display:flex}
.upload-inline{display:none;margin-top:4px}
.admin .upload-inline{display:block}
.uploaded-list{display:none;grid-column:1/-1;border:1px solid var(--border);border-radius:6px;background:#fbfcff;padding:8px;gap:6px}
.uploaded-list.on{display:grid}
.uploaded-row{display:grid;grid-template-columns:42px 1fr auto;align-items:center;gap:8px;padding:5px;border:1px solid #e5eaf2;border-radius:5px;background:#fff}
.uploaded-row img{width:42px;height:32px;object-fit:cover;border-radius:4px;border:1px solid var(--border);cursor:zoom-in}
.uploaded-name{font-size:11px;color:#374151;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.warning-panel{display:none;border-color:#fcd34d;background:#fffbeb}
.warning-panel.on{display:block}
.warning-panel.normal{border-color:#fcd34d;background:#fffbeb}
.warning-panel.green{border-color:#86efac;background:#ecfdf5}
.warning-panel.red{border-color:#fecaca;background:#fff1f2}
.warning-text{font-size:12px;line-height:1.55;white-space:pre-wrap;color:#374151}
.warning-edit{display:none;gap:8px}
.warning-edit.on{display:grid}
.tone-dots{display:flex;gap:8px;align-items:center}
.tone-dot{width:18px;height:18px;border-radius:50%;border:2px solid rgba(17,24,39,.18);cursor:pointer;display:inline-flex;align-items:center;justify-content:center}
.tone-dot input{display:none}
.tone-dot.normal{background:#fcd34d}
.tone-dot.green{background:#86efac}
.tone-dot.red{background:#fecaca}
.tone-dot:has(input:checked){box-shadow:0 0 0 3px rgba(26,86,219,.22);border-color:var(--accent)}
.empty{padding:40px 20px;text-align:center;color:var(--muted)}
#viewer{display:none;position:fixed;inset:0;z-index:100;background:rgba(17,24,39,.82);align-items:center;justify-content:center;padding:18px}
#viewer.on{display:flex}
#viewer img{max-width:96vw;max-height:92vh;object-fit:contain;background:#fff;border-radius:4px}
#viewer button{position:absolute;top:14px;right:14px;border-radius:5px;width:36px;height:36px;padding:0;background:#fff;color:#111;border:1px solid var(--border);transition:all .15s}
#viewer button:hover{background:var(--red);color:#fff;border-color:var(--red)}
#viewer .viewer-nav{top:50%;transform:translateY(-50%);width:42px;height:42px;font-size:20px;background:rgba(255,255,255,.92)}
#viewer-prev{left:16px;right:auto}
#viewer-next{right:16px}
.login-modal{display:none;position:fixed;inset:0;z-index:120;background:rgba(17,24,39,.55);align-items:center;justify-content:center;padding:16px}
.login-modal.on{display:flex}
.login-box{width:min(360px,94vw);background:#fff;border:1px solid var(--border);border-radius:8px;box-shadow:0 18px 50px rgba(0,0,0,.2);overflow:hidden}
.login-h{display:flex;align-items:center;justify-content:space-between;padding:10px 12px;background:var(--surf2);border-bottom:1px solid var(--border)}
.pass-wrap{position:relative}
.pass-wrap input{padding-right:42px}
.eye-btn{position:absolute;right:4px;top:4px;width:28px;height:24px;padding:0;border:none;background:transparent;color:var(--muted)}
@media(max-width:840px){.form{grid-template-columns:1fr}.meta{display:none}.list{grid-template-columns:1fr}.panel-h{align-items:flex-start;gap:8px}.panel-h-main{flex-direction:column;align-items:flex-start}.filters{width:100%;overflow-x:auto}.filters input,.filters select{width:120px;flex-shrink:0}}
</style>
</head>
<body>
<header>
  <h1>★ Note</h1>
  <span class="meta" id="mode-meta"></span>
  <div class="spacer"></div>
  <button id="btn-new" style="display:none">+</button>
  <button id="btn-login">✎</button>
  <button id="btn-logout" class="danger" style="display:none">Logout</button>
  <button id="journal-close-inline" class="header-close">✕</button>
</header>
<main id="app">
  <section class="panel edit-panel" id="entry-panel">
    <div class="panel-h"><span class="panel-title">Chi tiết</span></div>
    <div class="panel-b">
      <form id="entry-form" class="form">
        <input type="hidden" id="entry-id">
        <div class="field"><label>Mã</label><input id="symbol" maxlength="20" required></div>
        <div class="field"><label>Ngày mua</label><input id="buy-date" type="date"></div>
        <div class="field"><label>Tín hiệu</label><input id="signal" maxlength="120"></div>
        <div class="field"><label>Giá</label><input id="price" maxlength="40"></div>
        <div class="field"><label>Stoploss</label><input id="stoploss" maxlength="40"></div>
        <div class="field"><label>Target</label><input id="target" maxlength="40"></div>
        <div class="field"><label>Trạng thái</label><select id="status"><option value="check">Check</option><option value="watching">Theo dõi</option><option value="bought">Đã mua</option><option value="closed">Đã đóng</option></select></div>
        <div class="field"><label>Tiêu đề</label><input id="title" maxlength="240"></div>
        <div class="field full"><label>Ghi chú</label><textarea id="notes"></textarea></div>
        <div class="uploaded-list" id="uploaded-list"></div>
        <div class="field full"><label>Ảnh điểm mua</label><input id="images" type="file" accept="image/png,image/jpeg,image/webp,image/gif" multiple></div>
        <div class="form-actions"><button class="green" type="submit">✓</button><button type="button" id="btn-cancel">✕</button></div>
      </form>
    </div>
  </section>
  <section class="panel warning-panel" id="warning-panel">
    <div class="panel-h"><span class="panel-title">Cảnh báo thị trường</span></div>
    <div class="panel-b">
      <div class="warning-text" id="warning-text"></div>
      <form class="warning-edit" id="warning-form">
        <textarea id="warning-input" placeholder="Nhập cảnh báo thị trường..."></textarea>
        <div class="form-actions">
          <div class="tone-dots">
            <label class="tone-dot normal"><input type="radio" name="warning-tone" value="normal" checked></label>
            <label class="tone-dot green"><input type="radio" name="warning-tone" value="green"></label>
            <label class="tone-dot red"><input type="radio" name="warning-tone" value="red"></label>
          </div>
          <button class="green" type="submit">✓</button><button type="button" id="warning-clear">✕</button>
        </div>
      </form>
    </div>
  </section>
  <section class="panel">
    <div class="panel-h">
      <div class="panel-h-main">
        <span class="panel-title">Danh sách</span>
        <div class="filters">
          <input id="f-symbol" placeholder="Mã CK" maxlength="12" autocomplete="off">
          <select id="f-status">
            <option value="">Tất cả</option>
            <option value="check">Check</option>
            <option value="watching">Theo dõi</option>
            <option value="bought">Đã mua</option>
            <option value="closed">Đã đóng</option>
          </select>
        </div>
      </div>
      <span class="meta" id="count-meta">0 mục</span>
    </div>
    <div class="panel-b"><div class="list" id="list"></div></div>
  </section>
</main>
<div id="viewer"><button id="viewer-close">✕</button><button class="viewer-nav" id="viewer-prev">&lt;</button><img id="viewer-img" alt=""><button class="viewer-nav" id="viewer-next">&gt;</button></div>
<div class="login-modal" id="login-modal">
  <form class="login-box" id="login-form">
    <div class="login-h"><span class="panel-title">Edit mode</span><button type="button" id="login-close">✕</button></div>
    <div class="panel-b">
      <div class="field full"><label>Mật khẩu</label><div class="pass-wrap"><input id="login-password" type="password" autocomplete="current-password"><button type="button" class="eye-btn" id="toggle-pass">👁</button></div></div>
      <div class="form-actions" style="margin-top:10px"><button type="button" id="login-cancel">Hủy</button><button class="primary" type="submit">Đăng nhập</button></div>
    </div>
  </form>
</div>
<script>
'use strict';
const $=id=>document.getElementById(id);
const S={admin:false,entries:[],editingId:null,viewerImages:[],viewerIdx:0,symTimer:null,warning:'',warningTone:'normal'};
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function api(url,opt){const r=await fetch(url,opt);const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||('HTTP '+r.status));return j;}
function payload(){return{symbol:$('symbol').value.trim().toUpperCase(),buy_date:$('buy-date').value,signal:$('signal').value.trim(),price:$('price').value.trim(),stoploss:$('stoploss').value.trim(),target:$('target').value.trim(),title:$('title').value.trim(),notes:$('notes').value.trim(),status:$('status').value};}
function setAdmin(on){S.admin=!!on;document.body.classList.toggle('admin',S.admin);$('mode-meta').textContent=S.admin?'Edit mode':'';$('btn-login').style.display=S.admin?'none':'';$('btn-logout').style.display=S.admin?'':'none';$('btn-new').style.display=S.admin?'':'none';renderWarning();if(!S.admin)hideForm();}
function renderUploaded(entry){const box=$('uploaded-list');const imgs=(entry&&entry.images)||[];if(!imgs.length){box.classList.remove('on');box.innerHTML='';return;}box.classList.add('on');box.innerHTML=imgs.map((img,i)=>`<div class="uploaded-row"><img src="${img.url}" alt="" data-form-img-idx="${i}"><span class="uploaded-name">${esc(img.original_name||img.filename||img.url)}</span><button type="button" class="danger" data-form-img-del="${img.id}">✕</button></div>`).join('');}
function showForm(entry){if(!S.admin)return;const e=entry||{};S.editingId=e.id||null;$('entry-id').value=e.id||'';$('symbol').value=e.symbol||'';$('buy-date').value=e.buy_date||'';$('signal').value=e.signal||'';$('price').value=e.price||'';$('stoploss').value=e.stoploss||'';$('target').value=e.target||'';$('title').value=e.title||'';$('notes').value=e.notes||'';$('status').value=e.status||'check';$('images').value='';renderUploaded(e);$('entry-panel').classList.add('on');$('entry-form').classList.add('on');render();$('symbol').focus();}
function hideForm(){S.editingId=null;$('entry-form').classList.remove('on');$('entry-panel').classList.remove('on');$('uploaded-list').classList.remove('on');$('uploaded-list').innerHTML='';$('entry-form').reset();$('entry-id').value='';render();}
async function loadMe(){try{const j=await api('/api/journal/me');setAdmin(j.admin);}catch(e){setAdmin(false);}}
async function loadEntries(){const qs=new URLSearchParams();if($('f-symbol').value.trim())qs.set('symbol',$('f-symbol').value.trim().toUpperCase());if($('f-status').value)qs.set('status',$('f-status').value);const j=await api('/api/journal/entries?'+qs.toString());S.entries=j.entries||[];$('count-meta').textContent='';render();}
async function loadWarning(){try{const j=await api('/api/journal/warning');S.warning=j.text||'';S.warningTone=j.tone||'normal';renderWarning();}catch(e){}}
function renderWarning(){const has=S.warning.trim().length>0;const p=$('warning-panel');p.classList.toggle('on',S.admin||has);p.classList.toggle('normal',S.warningTone==='normal');p.classList.toggle('green',S.warningTone==='green');p.classList.toggle('red',S.warningTone==='red');$('warning-text').style.display=has?'':'none';$('warning-text').textContent=S.warning;$('warning-input').value=S.warning;document.querySelectorAll('input[name="warning-tone"]').forEach(r=>{r.checked=r.value===S.warningTone;});$('warning-form').classList.toggle('on',S.admin);}
function statusLabel(s){return s==='check'?'Check':s==='bought'?'Đã mua':s==='closed'?'Đã đóng':'Theo dõi';}
function render(){const box=$('list');if(!S.entries.length){box.innerHTML='<div class="empty">Chưa có Note nào</div>';return;}box.innerHTML=S.entries.map(e=>`
  <article class="card${String(S.editingId||'')===String(e.id)?' editing':''}" data-id="${e.id}">
    <div class="card-h"><div><div class="sym" data-journal-sym="${esc(e.symbol)}" title="Nhảy chart">${esc(e.symbol)}</div><div class="ch-meta">${esc(e.buy_date||'')}</div></div><span class="status ${esc(e.status)}">${statusLabel(e.status)}</span></div>
    <div class="card-b">
      ${e.title?`<div class="title">${esc(e.title)}</div>`:''}
      <div class="kv">${e.signal?`<span class="tag">${esc(e.signal)}</span>`:''}${e.price?`<span class="tag">Giá: ${esc(e.price)}</span>`:''}${e.stoploss?`<span class="tag">SL: ${esc(e.stoploss)}</span>`:''}${e.target?`<span class="tag">TG: ${esc(e.target)}</span>`:''}</div>
      ${e.notes?`<div class="notes">${esc(e.notes)}</div>`:''}
      ${e.images&&e.images.length?`<div class="imgs">${e.images.map((img,i)=>`<div class="img-wrap"><img src="${img.url}" alt="${esc(img.original_name)}" data-entry="${e.id}" data-img-idx="${i}"><button class="img-del" data-img="${img.id}">✕</button></div>`).join('')}</div>`:''}
      <input class="upload-inline" type="file" accept="image/png,image/jpeg,image/webp,image/gif" multiple data-upload="${e.id}">
    </div>
    <div class="card-actions"><button data-edit="${e.id}">✎</button><button class="danger" data-del="${e.id}">✕</button></div>
  </article>`).join('');}
async function uploadImages(entryId,files){if(!files||!files.length)return;const fd=new FormData();[...files].forEach(f=>fd.append('images',f));await api('/api/journal/entries/'+entryId+'/images',{method:'POST',body:fd});}
const _jSyncCh=typeof BroadcastChannel!=='undefined'?new BroadcastChannel('chart_popout_sync'):null;
function postSym(sym,type){const s=String(sym||'').toUpperCase().trim();if(s&&_jSyncCh)_jSyncCh.postMessage({type:'CHART_POPOUT_SYNC',symbol:s});if(window.parent)window.parent.postMessage({type:type,symbol:sym},'*');}
function openViewer(entryId,idx){const entry=S.entries.find(x=>String(x.id)===String(entryId));const imgs=(entry&&entry.images)||[];if(!imgs.length)return;S.viewerImages=imgs;S.viewerIdx=Math.max(0,Math.min(idx,imgs.length-1));viewerShow();$('viewer').classList.add('on');}
function viewerShow(){if(!S.viewerImages.length)return;$('viewer-img').src=S.viewerImages[S.viewerIdx].url;$('viewer-prev').style.display=S.viewerImages.length>1?'':'none';$('viewer-next').style.display=S.viewerImages.length>1?'':'none';}
function viewerNav(dir){if(!S.viewerImages.length)return;S.viewerIdx=(S.viewerIdx+dir+S.viewerImages.length)%S.viewerImages.length;viewerShow();}
function closeViewer(){$('viewer').classList.remove('on');S.viewerImages=[];S.viewerIdx=0;}
async function deleteJournalImage(imageId){await api('/api/journal/images/'+imageId,{method:'DELETE'});const keepId=S.editingId;await loadEntries();if(keepId){const fresh=S.entries.find(x=>String(x.id)===String(keepId));if(fresh)showForm(fresh);}}
function openLogin(){$('login-password').value='';$('login-password').type='password';$('login-modal').classList.add('on');setTimeout(()=>$('login-password').focus(),50);}
function closeLogin(){$('login-modal').classList.remove('on');$('login-password').value='';}
$('btn-login').addEventListener('click',openLogin);
$('login-close').addEventListener('click',closeLogin);
$('login-cancel').addEventListener('click',closeLogin);
$('toggle-pass').addEventListener('click',()=>{$('login-password').type=$('login-password').type==='password'?'text':'password';});
$('login-modal').addEventListener('click',e=>{if(e.target.id==='login-modal')closeLogin();});
$('login-form').addEventListener('submit',async e=>{e.preventDefault();const password=$('login-password').value;if(!password)return;try{await api('/api/journal/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password})});closeLogin();setAdmin(true);await loadEntries();}catch(err){alert('Không đăng nhập được: '+err.message);}});
$('journal-close-inline').addEventListener('click',()=>{if(window.parent)window.parent.postMessage({type:'JOURNAL_CLOSE'},'*');});
$('btn-logout').addEventListener('click',async()=>{try{await api('/api/journal/logout',{method:'POST'});}catch(e){}setAdmin(false);});
$('btn-new').addEventListener('click',()=>showForm());
$('btn-cancel').addEventListener('click',hideForm);
$('entry-form').addEventListener('submit',async e=>{e.preventDefault();try{const id=$('entry-id').value;const body=JSON.stringify(payload());let entryId=id;if(id)await api('/api/journal/entries/'+id,{method:'PUT',headers:{'Content-Type':'application/json'},body});else{const j=await api('/api/journal/entries',{method:'POST',headers:{'Content-Type':'application/json'},body});entryId=j.id;}await uploadImages(entryId,$('images').files);hideForm();await loadEntries();}catch(err){alert('Không lưu được: '+err.message);}});
$('warning-form').addEventListener('submit',async e=>{e.preventDefault();try{S.warning=$('warning-input').value.trim();S.warningTone=(document.querySelector('input[name="warning-tone"]:checked')||{}).value||'normal';await api('/api/journal/warning',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:S.warning,tone:S.warningTone})});renderWarning();}catch(err){alert('Không lưu được cảnh báo: '+err.message);}});
$('warning-clear').addEventListener('click',()=>{$('warning-input').value='';S.warning='';renderWarning();});
document.querySelectorAll('input[name="warning-tone"]').forEach(r=>r.addEventListener('change',e=>{S.warning=$('warning-input').value;S.warningTone=e.target.value;renderWarning();}));
$('uploaded-list').addEventListener('click',async e=>{const img=e.target.closest('[data-form-img-idx]');if(img&&S.editingId){openViewer(S.editingId,Number(img.dataset.formImgIdx)||0);return;}const del=e.target.closest('[data-form-img-del]');if(!del)return;if(confirm('Xóa ảnh này?')){try{await deleteJournalImage(del.dataset.formImgDel);}catch(err){alert('Không xóa ảnh được: '+err.message);}}});
$('list').addEventListener('click',async e=>{const imgDel=e.target.closest('[data-img]');if(imgDel){if(confirm('Xóa ảnh này?')){try{await deleteJournalImage(imgDel.dataset.img);}catch(err){alert('Không xóa ảnh được: '+err.message);}}return;}const symBtn=e.target.closest('[data-journal-sym]');if(symBtn){const sym=symBtn.dataset.journalSym;if(S.symTimer)clearTimeout(S.symTimer);S.symTimer=setTimeout(()=>postSym(sym,'JOURNAL_SYM_CLICK'),220);return;}const img=e.target.closest('img[data-entry]');if(img){openViewer(img.dataset.entry,Number(img.dataset.imgIdx)||0);return;}const edit=e.target.closest('[data-edit]');if(edit){const found=S.entries.find(x=>String(x.id)===String(edit.dataset.edit));if(found)showForm(found);return;}const del=e.target.closest('[data-del]');if(del&&confirm('Xóa Note này?')){try{await api('/api/journal/entries/'+del.dataset.del,{method:'DELETE'});if(String(S.editingId||'')===String(del.dataset.del))hideForm();await loadEntries();}catch(err){alert('Không xóa được: '+err.message);}}});
$('list').addEventListener('dblclick',e=>{const symBtn=e.target.closest('[data-journal-sym]');if(!symBtn)return;if(S.symTimer)clearTimeout(S.symTimer);postSym(symBtn.dataset.journalSym,'JOURNAL_SYM_DBLCLICK');});
$('list').addEventListener('change',async e=>{const up=e.target.closest('[data-upload]');if(!up||!S.admin)return;try{await uploadImages(up.dataset.upload,up.files);up.value='';await loadEntries();}catch(err){alert('Không upload được: '+err.message);}});
$('f-symbol').addEventListener('input',()=>{clearTimeout(window._flt);window._flt=setTimeout(loadEntries,250);});
$('f-status').addEventListener('change',loadEntries);
$('viewer').addEventListener('click',e=>{if(e.target.id==='viewer'||e.target.id==='viewer-close')closeViewer();});
$('viewer-prev').addEventListener('click',e=>{e.stopPropagation();viewerNav(-1);});
$('viewer-next').addEventListener('click',e=>{e.stopPropagation();viewerNav(1);});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){if($('viewer').classList.contains('on'))return closeViewer();if($('login-modal').classList.contains('on'))return closeLogin();document.activeElement?.blur();return window.parent?.postMessage({type:'JOURNAL_CLOSE'},'*');}if(!$('viewer').classList.contains('on'))return;if(e.key==='ArrowLeft')viewerNav(-1);else if(e.key==='ArrowRight')viewerNav(1);});
(async function init(){await loadMe();await Promise.all([loadEntries(),loadWarning()]);})();
</script>
</body>
</html>
"""

# ── DASHBOARD HTML ───────────────────────────────────────────────────────────
DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
<title>Scanner Dashboard</title>
<!-- Icon/favicon: iOS đọc apple-touch-icon riêng, Android đọc manifest.json. Cả 3 file + manifest
     nằm trong /static, dùng route /static mặc định. _static_cache_headers đặt Cache-Control:
     no-cache cho các file này (khác static khác cache 7 ngày) để đổi icon trên VPS thấy ngay. -->
<link rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png">
<link rel="icon" type="image/png" sizes="16x16" href="/static/favicon-16.png">
<link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png">
<link rel="manifest" href="/static/manifest.json">
<meta name="theme-color" content="#9c27b0">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Scanner">
<!-- default: thanh trạng thái (giờ/wifi/pin) nằm TÁCH RIÊNG phía trên trang, không đè lên
     nội dung — tránh che mất tiêu đề header khi mở app từ icon màn hình chính. -->
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<!-- Gắn class chart-popout-mode sớm ngay <head> (trước dashboard-main.js) để CSS ẩn hết
     trừ panel CHART ngay từ đầu, khỏi nháy full dashboard rồi mới thu về chart.
     Đồng thời bắn luôn request /api/lightweight_chart (mã lấy từ ?sym= khi popout, hoặc
     localStorage LITE_LAST_SYMBOL_KEY khi dashboard chính) — chạy song song sớm nhất có thể,
     kết quả lưu vào window.__liteChartPrefetch để loadLiteChart() tái dùng thay vì gọi lại,
     cắt thời gian chờ mạng khỏi đường găng tải trang. Không đổi hành vi, chỉ đổi thời điểm gọi. -->
<script>
try{
  const _qp=new URLSearchParams(window.location.search);
  const _isPopout=_qp.get('chartPopout')==='1';
  if(_isPopout){document.documentElement.classList.add('chart-popout-mode');if(_qp.get('embedded')==='1')document.documentElement.classList.add('chart-embedded');}
  const _pfSym=(_isPopout?(_qp.get('sym')||''):(localStorage.getItem('dashboard_lite_last_symbol')||'VNINDEX')).trim().toUpperCase();
  if(_pfSym){
    window.__liteChartPrefetch={
      sym:_pfSym,tf:'1D',
      promise:fetch('/api/lightweight_chart/'+encodeURIComponent(_pfSym)+'?tf=1D&limit=800')
    };
  }
}catch(e){}
</script>
<!-- Preload thư viện chart ngay từ <head> để tải song song lúc parse HTML, thay vì đợi
     script cuối trang mới bắt đầu tải — giúp panel CHART vẽ sớm hơn. Self-host tại /app/static. -->
<link rel="preload" as="script" href="/static/lightweight-charts.min.js">
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600;700&family=IBM+Plex+Sans:wght@400;500;600;700&family=Barlow+Condensed:wght@600;700;800&display=swap" rel="stylesheet" media="print" onload="this.media='all'">
<style>
/* ═══════════════════════════════════════════
   VARIABLES & RESET
   ═══════════════════════════════════════════ */
:root{
  --bg:#f4f6fb;--surface:#fff;--surf2:#f0f3f9;--border:#dde3ee;
  --accent:#1a56db;--green:#27a892;--red:#e02424;
  --text:#111827;--muted:#6b7280;--shadow:rgba(0,0,0,.07);
  --font-mono:'IBM Plex Mono',monospace;--font-ui:'Barlow Condensed',sans-serif;
  --sab:env(safe-area-inset-bottom,0px);
}
*{margin:0;padding:0;box-sizing:border-box}
html,body{overflow-y:auto;scrollbar-width:none;background:var(--bg);color:var(--text);font-family:var(--font-mono);font-size:13px;min-height:100vh;-webkit-text-size-adjust:100%;text-size-adjust:100%}html::-webkit-scrollbar,body::-webkit-scrollbar{display:none;width:0;height:0}

/* ═══════════════════════════════════════════
   HEADER — desktop
   ═══════════════════════════════════════════ */
header{
  display:flex;align-items:center;justify-content:space-between;
  padding:11px 22px;background:var(--surface);border-bottom:1px solid var(--border);
  position:static;z-index:100;box-shadow:0 1px 6px var(--shadow);
  flex-wrap:wrap;gap:6px;
}
header h1{
  font-family:var(--font-ui);font-size:19px;font-weight:800;
  letter-spacing:2.5px;color:var(--accent);text-transform:uppercase;
  white-space:nowrap;
}
.hdr-right{display:flex;gap:12px;align-items:center;flex-shrink:0}
.hdr-sound-btn{height:24px;min-width:26px;padding:0 6px;border-radius:6px;border:1px solid var(--border);background:var(--surface);color:var(--muted);font-size:12px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;transition:all .15s;flex-shrink:0;user-select:none;outline:none}
.hdr-sound-btn:hover{background:var(--surf2);color:var(--text)}
.hdr-sound-btn.on{background:#eef3ff;border-color:var(--accent);color:var(--accent)}
#clock{color:var(--muted);font-size:11px;white-space:nowrap}
.dot-live{width:8px;height:8px;border-radius:50%;background:var(--green);box-shadow:0 0 8px rgba(14,159,110,.5);animation:pulse 2s ease-in-out infinite;flex-shrink:0}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.3}}

/* ═══════════════════════════════════════════
   LAYOUT
   ═══════════════════════════════════════════ */
.wrap{padding:16px 20px;display:flex;flex-direction:column;gap:16px}
.panel{background:var(--surface);border:1px solid var(--border);border-radius:8px;overflow:hidden;box-shadow:0 1px 4px var(--shadow)}
.panel-hdr{display:flex;align-items:center;justify-content:space-between;padding:8px 16px;background:var(--surf2);border-bottom:1px solid var(--border)}
.panel-hdr-left{display:flex;align-items:center;gap:8px}
.panel-title{font-family:var(--font-ui);font-size:12px;font-weight:800;text-transform:uppercase;letter-spacing:2px;color:var(--accent)}
.panel-meta{font-size:10px;color:var(--muted)}
.journal-star-btn{width:28px;height:28px;border-radius:50%;border:1px solid var(--border);background:var(--surface);color:#b45309;font-size:15px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;transition:all .15s;flex-shrink:0}
.journal-star-btn:hover{background:#fef3c7;border-color:#f59e0b;color:#92400e;box-shadow:0 2px 8px rgba(180,83,9,.16)}
.journal-overlay{display:none;position:fixed;inset:0;z-index:9998;background:rgba(17,24,39,.52);backdrop-filter:blur(4px);align-items:center;justify-content:center;padding:18px}
.journal-overlay.on{display:flex}
.journal-box{width:min(1500px,98vw);height:92vh;background:var(--surface);border:1px solid var(--border);border-radius:10px;box-shadow:0 20px 60px rgba(0,0,0,.18);display:flex;flex-direction:column;overflow:hidden}
.journal-frame{width:100%;height:100%;border:none;display:block;flex:1}
.panel-body{padding:12px 14px}
footer{text-align:center;padding:9px;color:var(--muted);font-size:10px;border-top:1px solid var(--border);background:var(--surface)}

/* ═══════════════════════════════════════════
   HEATMAP HEADER
   ═══════════════════════════════════════════ */
.hmap-panel-hdr{display:flex;align-items:center;gap:6px;padding:8px 16px;background:var(--surf2);border-bottom:1px solid var(--border)}
.hmap-hdr-row1{display:flex;align-items:center;gap:8px;flex:1}#hmap-flash-btn{margin-left:auto}
.hmap-ts-wrap{margin-left:auto;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:10px;color:var(--muted)}
.hmap-link-btn{display:inline-flex;align-items:center;padding:4px 11px;border-radius:5px;border:1px solid var(--border);background:var(--surface);color:var(--muted);font-family:var(--font-mono);font-size:10px;font-weight:600;cursor:pointer;text-decoration:none;white-space:nowrap;transition:all .15s}
.hmap-link-btn:hover:not(.on){background:#eef3ff;color:var(--accent);border-color:var(--accent)}
.hmap-link-btn.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.hmap-search-wrap{position:relative;display:flex;align-items:center}
.hmap-search-wrap .s-icon{position:absolute;left:11px;top:50%;transform:translateY(-50%);color:var(--muted);font-size:13px;pointer-events:none}
.hmap-search-input{width:64px;padding:5px 8px 5px 28px;border-radius:20px;border:1px solid var(--border);background:var(--surface);color:var(--text);font-family:var(--font-mono);font-size:11px;outline:none;transition:border-color .15s}
.hmap-search-input:focus,.lite-chart-input:focus,.popup-search-input:focus{border-color:var(--accent);box-shadow:0 0 0 2px rgba(26,86,219,.12)}
#hmap-follow-btn{color:var(--muted)}
#hmap-follow-btn.on{background:#fef3c7;color:#92400e;border-color:#f59e0b}

/* ═══════════════════════════════════════════
   SIGNALS
   ═══════════════════════════════════════════ */
.sig-list::-webkit-scrollbar, .hmap-outer::-webkit-scrollbar { display: none; }
.sig-list, .hmap-outer { scrollbar-width: none; -ms-overflow-style: none; }
.sig-list{display:grid;grid-template-columns:repeat(4,minmax(235px,1fr));gap:3px;overflow-x:auto;overflow-y:hidden}
.sig-row{display:grid;grid-template-columns:24px max-content max-content max-content max-content;align-items:center;justify-content:space-between;column-gap:8px;padding:7px 8px;border-radius:5px;border:1px solid var(--border);cursor:pointer;transition:background .15s,border-color .15s,box-shadow .15s,opacity .15s,filter .15s;background:var(--surface)}
.sig-row:hover{background:#eef3ff;border-color:rgba(26,86,219,.3);box-shadow:0 2px 8px rgba(26,86,219,.07)}
.sig-row:hover .s-sym{color:var(--accent)}
.sig-row.is-dead{opacity:.62;filter:grayscale(45%);background:#f8fafc}
.sig-row.is-dead:hover{opacity:.85;filter:grayscale(15%);background:#eef3ff}
.s-emoji{font-size:13px;height:20px;display:inline-flex;align-items:center;justify-content:center;line-height:1}
.s-sym{font-weight:700;font-size:13px;transition:color .15s;white-space:nowrap;display:inline-flex;align-items:center;line-height:1}
.s-type{font-size:11px;font-weight:600;text-align:center;white-space:nowrap;display:inline-flex;align-items:center;line-height:1}
.s-badge{display:inline-flex;align-items:center;justify-content:center;height:20px;width:62px;box-sizing:border-box;font-size:10px;font-weight:700;line-height:1;padding:0;border-radius:4px;text-align:center;letter-spacing:.4px;font-family:var(--font-ui);white-space:nowrap}
.s-badge-slot{display:flex;align-items:center;justify-content:flex-end}
.rs-badge{width:22px;height:22px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;font-family:var(--font-ui);font-size:10px;font-weight:800;letter-spacing:0;border:1px solid #cbd5e1;background:#f1f5f9;color:#475569;justify-self:center}
.rs-slot{width:22px;height:22px;display:block;justify-self:center}
.rs-90{background:#f3e8ff;color:#7e22ce;border-color:#d8b4fe}
.rs-80{background:#dcfce7;color:#15803d;border-color:#86efac}
.rs-50{background:#fef9c3;color:#854d0e;border-color:#fde047}
.rs-low{background:#fee2e2;color:#b91c1c;border-color:#fecaca}
.b-BREAKOUT{background:#dcfce7;color:#15803d;border:1px solid #86efac}
.b-POCKET{background:#fef9c3;color:#854d0e;border:1px solid #fde047}
.b-PREBREAK{background:#f3e8ff;color:#7e22ce;border:1px solid #d8b4fe}
.b-BBREAKP{background:#dbeafe;color:#1d4ed8;border:1px solid #93c5fd}
.b-BFISH{background:#ffedd5;color:#c2410c;border:1px solid #fdba74}
.b-MACROSS{background:#f1f5f9;color:#475569;border:1px solid #cbd5e1}
.signal-header-toggle{cursor:pointer;user-select:none}
.momentum-box{display:none;border-top:1px solid var(--border);background:#fbfcff;padding:8px 16px}
.momentum-box.on{display:block}
.momentum-section + .momentum-section{margin-top:8px}
.momentum-title{font-family:var(--font-ui);font-size:11px;font-weight:800;letter-spacing:1.8px;text-transform:uppercase;color:var(--accent);margin:0 0 6px}
.momentum-list{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:3px}
.strength-list{grid-template-columns:repeat(6,minmax(0,1fr))}
.momentum-row{display:grid;grid-template-columns:max-content max-content max-content max-content;align-items:center;justify-content:space-between;column-gap:8px;padding:6px 8px;border-radius:5px;border:1px solid var(--border);background:var(--surface);cursor:pointer;transition:background .15s,border-color .15s,box-shadow .15s}
.strength-row{grid-template-columns:max-content max-content max-content}
.momentum-row:hover{background:#eef3ff;border-color:rgba(26,86,219,.3);box-shadow:0 2px 8px rgba(26,86,219,.07)}
.momentum-row:hover .s-sym{color:var(--accent)}
.b-MACD_W{background:#e0f2fe;color:#0369a1;border:1px solid #7dd3fc}
.b-MACD_M{background:#eef2ff;color:#4338ca;border:1px solid #c7d2fe}
.b-RTM{background:#ecfdf5;color:#047857;border:1px solid #86efac}
.empty{text-align:center;padding:36px 20px;color:var(--muted);font-size:12px;grid-column:1/-1}
.empty .big{font-size:30px;margin-bottom:8px}

/* ═══════════════════════════════════════════
   HEATMAP GRID
   ═══════════════════════════════════════════ */
.hmap-outer{overflow-x:auto;padding-bottom:4px;text-align:center}
.hmap-row{display:inline-flex;gap:4px;align-items:flex-start;min-width:max-content;padding:2px}
.hmap-col{position:relative;display:flex;flex-direction:column;gap:2px;width:162px;flex-shrink:0}
.hmap-group{display:flex;flex-direction:column;gap:2px}
/* Khối FOLLOW đè lên (overlay) phần cuối cột VN30 thay vì nối thêm xuống dưới —
   neo đáy, tự cao dần lên khi FOLLOW có thêm mã, không cộng thêm chiều cao vào
   layout tổng thể của hàng Heatmap (cột VN30 vẫn giữ nguyên chiều cao gốc). */
.hmap-follow-overlay{position:absolute;left:0;right:0;bottom:0;background:var(--surface);z-index:3}
.hmap-ghdr{display:flex;align-items:center;justify-content:center;padding:0 8px;height:24px;border-radius:4px;background:rgb(220,228,250);border:1px solid rgb(160,180,230);gap:16px}
.hmap-gname{font-family:var(--font-ui);font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.6px;color:rgb(25,55,150);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hmap-gavg{font-family:var(--font-mono);font-size:9px;flex-shrink:0}
.hmap-gavg.pos{color:rgb(22,120,40)}.hmap-gavg.neg{color:rgb(185,25,25)}.hmap-gavg.zer{color:rgb(110,105,20)}
.hmap-cell{display:grid;grid-template-columns:56px 48px 1fr;align-items:center;height:24px;border-radius:4px;cursor:pointer;border:1px solid rgba(0,0,0,.1);transition:filter .12s,transform .1s,box-shadow .12s;overflow:hidden}
.hmap-cell:hover{filter:brightness(.96);transform:scale(1.035);z-index:2;box-shadow:0 2px 8px rgba(0,0,0,.18)}
.hmap-cell>span{display:flex;align-items:center;justify-content:center;height:100%;overflow:hidden;white-space:nowrap;font-family:var(--font-mono)}
@keyframes hmapFlashUp { 0%, 35%{box-shadow:inset 0 0 0 2.5px #16a34a, 0 0 10px rgba(22,163,74,.8);transform:scale(1.04)} 100%{box-shadow:inset 0 0 0 0 transparent;transform:scale(1)} }
@keyframes hmapFlashDown { 0%, 35%{box-shadow:inset 0 0 0 2.5px #dc2626, 0 0 10px rgba(220,38,38,.8);transform:scale(1.04)} 100%{box-shadow:inset 0 0 0 0 transparent;transform:scale(1)} }
.hmap-cell.flash-up{animation:hmapFlashUp 1.8s ease-out;z-index:3}
.hmap-cell.flash-down{animation:hmapFlashDown 1.8s ease-out;z-index:3}
.hc-sym{font-size:10px}.hc-price{font-size:8.5px;opacity:.82}.hc-pct{font-size:9.5px}
.hmap-sector-group{width:130px;margin:26px auto 0}
.hmap-sector-cell{display:grid;grid-template-columns:1fr auto;align-items:center;height:24px;border-radius:4px;border:1px solid rgba(0,0,0,.1);padding:0 8px;gap:2px;overflow:hidden;transition:filter .12s}
.hmap-sector-cell:hover{filter:brightness(.9)}
.hsc-name{font-family:var(--font-ui);font-size:9px;text-transform:uppercase;letter-spacing:.3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hsc-pct{font-family:var(--font-mono);font-size:9px;text-align:right;flex-shrink:0}
.treemap-wrap{width:calc(100% - 48px);aspect-ratio:16/9;height:auto;margin:0 24px;background:#fff}
.treemap-svg{width:100%;height:100%;display:block;background:#fff;border:none}
.treemap-empty{display:flex;align-items:center;justify-content:center;height:100%;color:var(--muted);font-size:13px}
#tri-content-treemap{position:relative}
.tri-hdr{cursor:pointer;user-select:none;display:flex;align-items:center;justify-content:flex-start;gap:16px}
.tri-tabs{display:flex;align-items:center;gap:4px}
.tri-tab{font-family:var(--font-ui);font-size:13px;font-weight:600;height:26px;display:inline-flex;align-items:center;padding:0 9px;border-radius:5px;color:var(--muted);cursor:pointer;transition:all .15s;user-select:none}
.tri-tab:hover:not(.on){background:#eef3ff;color:var(--accent)}
.tri-tab.on{color:var(--accent);font-weight:800}
.tri-toggle{font-size:12px;color:var(--muted);transition:transform .15s;margin-left:auto;display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px}
.tri-panel:not(.collapsed) .tri-toggle{transform:rotate(90deg);color:var(--accent)}
/* Cơ chế thu/mở thẻ dùng chung cho tri-panel/hmap-panel/lite-chart-panel: .collapsed ẩn nội
   dung phụ header+thân, LUÔN dùng !important để @media mobile không ghi đè ngược lại (bug cũ:
   hmap-ts-wrap vẫn hiện trên mobile dù đã thu gọn, vì rule ẩn thiếu !important). */
.tri-panel.collapsed .tri-tabs,.tri-panel.collapsed>.tri-body{display:none!important}
.tri-panel.collapsed .tri-hdr,.hmap-panel.collapsed .hmap-panel-hdr,.lite-chart-panel.collapsed .panel-hdr{height:42px;min-height:42px;box-sizing:border-box;padding:0 16px}
.tri-content{display:none}
.tri-content.on{display:flex;flex-direction:column;gap:14px;padding-bottom:14px}
.health-svg{cursor:crosshair;display:block;width:100%;height:100%;position:absolute;top:0;left:0}
.health-vni-toggle{position:absolute;top:6px;right:12px;z-index:2;display:flex;align-items:center;gap:5px;font-size:11px;color:#334155;background:transparent;padding:0;border-radius:0;border:none;cursor:pointer;user-select:none}
.health-vni-toggle input{margin:0;cursor:pointer}
.health-vni-swatch{display:inline-block;width:12px;height:2px;background:#f97316;border-radius:1px}
.health-period-tabs{position:absolute;top:6px;left:5.8%;z-index:2;display:flex;gap:4px}
.health-period-tab{font-size:11px;color:#334155;background:#fff;border:1px solid var(--border);border-radius:4px;padding:1px 7px;cursor:pointer;user-select:none}
.health-period-tab.on{background:var(--accent);border-color:var(--accent);color:#fff}
.health-body{padding:12px 14px 0;background:#fff;display:block}
#tri-content-health{position:relative}
.treemap-copy-btn,.health-copy-btn,.chart-copy-btn,.macd-expand-btn{position:absolute;top:8px;right:2px;z-index:5;background:#fff;border:1px solid var(--border)}
.treemap-copy-btn:hover,.health-copy-btn:hover,.chart-copy-btn:hover,.macd-expand-btn:hover{background:#f1f5f9}
.health-layout{width:100%;display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:stretch}
.health-chartbox{min-height:328px;border:1px solid var(--border);border-radius:8px;background:#fff;overflow:hidden;position:relative}
.health-side{display:flex;flex-direction:column;gap:12px;min-width:0}
.health-score-card{border:1px solid var(--border);border-radius:8px;padding:16px;background:#fbfcff}
.health-score-top{display:flex;align-items:flex-start;justify-content:space-between;gap:12px}
.health-score{font-family:var(--font-ui);font-size:56px;line-height:.9;font-weight:800;color:var(--accent);letter-spacing:0}
.health-label{font-family:var(--font-ui);font-size:20px;font-weight:800;text-transform:uppercase;letter-spacing:1.2px;color:var(--accent)}
.health-meta{margin-top:6px;font-size:13px;color:var(--muted)}
.health-tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.health-tag{font-family:var(--font-ui);font-size:12px;font-weight:800;letter-spacing:.7px;text-transform:uppercase;border-radius:4px;border:1px solid #cbd5e1;padding:4px 8px;color:#334155;background:#f8fafc}
.health-analysis{border:1px solid var(--border);border-radius:8px;padding:18px 20px;background:#fff;min-height:120px;display:flex;flex-direction:column;justify-content:flex-start;flex-grow:1}
.health-analysis-title{font-family:var(--font-ui);font-size:15px;font-weight:800;letter-spacing:1.6px;text-transform:uppercase;color:var(--accent);margin-bottom:12px}
.health-analysis p{font-family:'IBM Plex Sans',sans-serif;font-size:15px;line-height:1.65;margin:0 0 12px;color:#1f2937}
.health-analysis ul{margin:0 0 12px 20px;color:#374151;font-size:14.5px;line-height:1.65;font-family:'IBM Plex Sans',sans-serif}
.health-analysis li{margin-bottom:5px}
.health-empty{display:flex;align-items:center;justify-content:center;height:100%;color:var(--muted);font-size:12px;text-align:center;padding:24px}
.mkt-panel{margin:0 14px;border:1px solid var(--border);border-radius:8px;padding:14px 16px 12px;background:#fff}

.mkt-split-panel { display: flex; gap: 14px; margin: 0 14px; align-items: stretch; }
.mkt-split-panel > .mkt-panel { margin: 0; }
.mkt-split-panel { display: flex; gap: 14px; margin: 0 14px; align-items: stretch; }
.mkt-split-panel > .mkt-panel { margin: 0; flex: 1; min-width: 0; }
.mkt-liquidity { flex: 1; min-width: 0; }
.mkt-liquidity .mkt-chart-area { margin: 0 12px; }
.mkt-impact { flex: 1; display: flex; flex-direction: column; min-width: 0; }
.mkt-chart-container { position: relative; margin: 20px 12px 0; }
.mkt-impact .mkt-chart-container { flex: 1; display: flex; flex-direction: column; min-height: 0; }
.mkt-col-wrap { flex: 1; position: relative; display: flex; align-items: stretch; min-height: 0; }
.mkt-labels-wrap { display: flex; height: 28px; align-items: center; flex-shrink: 0; padding: 0 4px; min-width: 0; }
.mkt-zero-line { position: absolute; left: 0; right: 0; border-top: 1px solid var(--border); z-index: 1; }
.mkt-col-item { flex: 1; position: relative; display: flex; flex-direction: column; align-items: center; -webkit-tap-highlight-color: transparent; }
.mkt-col-bar { position: absolute; width: 60%; max-width: 25px; border-radius: 2px; z-index: 2; }
.mkt-lbl-item { flex: 1; text-align: center; font-size: 10px; color: var(--muted); font-weight: 700; white-space: nowrap; overflow: hidden; min-width: 0; -webkit-tap-highlight-color: transparent; }
@media (max-width: 768px) { .tri-content.on { gap: 12px; padding-bottom: 12px; } .mkt-split-panel, .mkt-split-panel { flex-direction: column; margin: 0 10px; gap: 12px; } .mkt-impact { min-height: 280px; } .mkt-lbl-item { font-size: 8px; } }
.mkt-liq-legend { position:absolute; top:6px; left:0; right:0; display:flex; justify-content:center; gap:14px; font-size:10px; color:var(--muted); pointer-events:none; font-weight:700; }
.mkt-liq-xaxis { position:absolute; bottom:0; left:0; right:0; display:flex; justify-content:space-between; font-size:10px; color:var(--muted); font-weight:600; pointer-events:none; }
.mkt-dot { display:inline-block; width:8px; height:8px; border-radius:50%; border:2px solid; margin-right:4px; vertical-align:-1px; }
.mkt-panel-hdr{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:6px}
.mkt-panel-title{font-family:var(--font-ui);font-size:14px;font-weight:800;text-transform:uppercase;letter-spacing:1.4px;color:var(--accent)}
.mkt-status{font-size:11px;color:var(--muted);text-align:right;white-space:nowrap}
.mkt-controls{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin:14px 0 6px}
.mkt-tabs{display:inline-flex;gap:6px}
.mkt-tab{height:26px;padding:0 12px;display:inline-flex;align-items:center;border:1px solid var(--border);border-radius:6px;background:#fff;color:var(--muted);font-size:12px;font-weight:700;cursor:pointer;transition:all .15s;user-select:none}
.mkt-tab:hover:not(.on){background:#eef3ff;color:var(--accent)}
.mkt-tab.on{background:var(--accent);border-color:var(--accent);color:#fff}
.mkt-period{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--muted);font-weight:700;white-space:nowrap}
.mkt-period select{height:26px;width:auto;border:1px solid var(--border);border-radius:6px;background:#fff;color:var(--text);padding:0 6px;font-size:12px}
.mkt-chart-area{position:relative;height:270px}
.mkt-svg{width:100%;height:100%;display:block;overflow:visible}
.mkt-grid-line{stroke:var(--border);stroke-width:1;stroke-dasharray:4 5;stroke-opacity:.35}
.mkt-x-label{fill:var(--muted);font-size:10px;font-weight:600}
.mkt-legend{display:flex;justify-content:center;align-items:center;gap:18px;margin-top:2px;color:var(--muted);font-size:11px;flex-wrap:wrap}
.mkt-legend-item{display:inline-flex;align-items:center;gap:5px}
.mkt-swatch{display:inline-block;width:12px;height:3px;border-radius:2px}
.mkt-error{display:none;margin-top:8px;border:1px solid #efc5c5;background:#fff5f5;color:#9b2424;border-radius:6px;padding:8px 10px;font-size:12px}
.mkt-tooltip{position:fixed;z-index:50;display:none;min-width:150px;padding:8px 10px;background:rgba(17,24,39,.94);color:#fff;border-radius:6px;font-size:11px;pointer-events:none;box-shadow:0 8px 24px rgba(0,0,0,.18)}
.mkt-tooltip strong{display:block;margin-bottom:4px}
.mkt-bar-positive{fill:#27a892}
.mkt-bar-negative{fill:#e64b4b}
.lite-chart-panel .panel-hdr{cursor:pointer;user-select:none}
.lite-chart-toggle-icon{font-size:12px;color:var(--muted);transition:transform .15s;flex-shrink:0;display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px}
.lite-chart-panel:not(.collapsed) .lite-chart-toggle-icon{transform:rotate(90deg);color:var(--accent)}
.lite-chart-panel.collapsed .lite-chart-top-row>*:not(.panel-title),
.lite-chart-panel.collapsed .lite-draw-toolbar{display:none!important}
.lite-chart-panel.collapsed .lite-chart-frame{display:none!important}
/* Cửa sổ CHART popout: ẩn hết dashboard, chỉ hiện panel CHART. Dùng html.chart-popout-mode
   (gắn ở <head>, không phải body) để có hiệu lực ngay lần vẽ đầu, không đợi JS cuối trang. */
html.chart-popout-mode:not(.popout-dash-view):not(.popout-split-view),html.chart-popout-mode:not(.popout-dash-view):not(.popout-split-view) body{overflow:hidden!important}html.chart-popout-mode>body>header,
html.chart-popout-mode:not(.popout-dash-view):not(.popout-split-view) #main-wrap>*:not(#lite-chart-panel):not(#overlay):not(#ts-nmod):not(#ts-kmod){display:none!important}
html.chart-popout-mode.popout-detached-chart:not(.popout-dash-view):not(.popout-split-view) #main-wrap{display:none!important}html.chart-popout-mode.popout-detached-chart:not(.popout-dash-view):not(.popout-split-view) #lite-chart-panel{margin:8px}html.chart-popout-mode.popout-detached-chart.popout-dash-view #lite-chart-panel{margin:0 8px 8px}
html.chart-popout-mode #main-wrap{padding:8px}#lite-popout-dash-btn,#lite-popout-split-btn,.popout-dash-bar,.popout-split-resizer{display:none}
html.chart-popout-mode:not(.chart-embedded) #lite-popout-dash-btn,html.chart-popout-mode:not(.chart-embedded) #lite-popout-split-btn{display:inline-flex}html.chart-popout-mode.popout-dash-view .popout-dash-bar{display:flex}
html.chart-popout-mode #lite-chart-popout-btn,html.chart-popout-mode.popout-dash-view #hmap-popout-btn,html.chart-popout-mode.popout-split-view #hmap-popout-btn{display:none!important}
html.chart-popout-mode.popout-dash-view #main-wrap{padding:46px 8px 8px!important}html.chart-popout-mode.popout-dash-view #lite-chart-panel{min-height:0!important}
@media(min-width:769px){html.chart-popout-mode.popout-split-view,html.chart-popout-mode.popout-split-view body{overflow:hidden!important;height:100%!important;overscroll-behavior:none}html.chart-popout-mode.popout-split-view #main-wrap{position:fixed;top:0;right:0;bottom:0;left:calc(var(--popout-split-w,65%) + 4px);padding:8px 8px 8px 0!important;overflow-y:auto;overflow-x:hidden;overscroll-behavior:none;scrollbar-width:none;-ms-overflow-style:none;transform:translateZ(0)}html.chart-popout-mode.popout-split-view #main-wrap::-webkit-scrollbar{display:none}html.chart-popout-mode.popout-split-view #main-wrap>*{flex-shrink:0}html.chart-popout-mode.popout-split-view #lite-chart-panel{position:fixed;top:8px;left:8px;bottom:8px;margin:0!important;height:auto!important;width:calc(var(--popout-split-w,65%) - 12px);z-index:20;contain:layout style paint;transform:translateZ(0);backface-visibility:hidden}html.chart-popout-mode.popout-split-view .popout-split-resizer{display:block;position:fixed;top:8px;bottom:8px;left:calc(var(--popout-split-w,65%) - 3px);width:6px;cursor:col-resize;z-index:25;border-radius:3px}html.chart-popout-mode.popout-split-view.popout-split-right #main-wrap{left:0;right:calc(var(--popout-split-w,65%) + 4px);padding:8px 0 8px 8px!important}html.chart-popout-mode.popout-split-view.popout-split-right #lite-chart-panel{left:auto;right:8px}html.chart-popout-mode.popout-split-view.popout-split-right .popout-split-resizer{left:auto;right:calc(var(--popout-split-w,65%) - 3px)}html.chart-popout-mode.popout-split-view .popout-split-resizer:hover,body.popout-resizing .popout-split-resizer{background:rgba(26,86,219,.28)}html.chart-popout-mode.popout-split-closing #main-wrap,html.chart-popout-mode.popout-split-closing .popout-split-resizer,html.chart-popout-mode.popout-split-opening #main-wrap,html.chart-popout-mode.popout-split-opening .popout-split-resizer{display:none!important}body.popout-resizing{user-select:none;cursor:col-resize}body.popout-resizing iframe{pointer-events:none}}
.popout-dash-bar{position:fixed;top:0;left:0;right:0;height:38px;z-index:1100;background:var(--surface);border-bottom:1px solid var(--border);padding:0 12px;gap:8px;align-items:center;justify-content:space-between;box-shadow:0 2px 8px rgba(15,23,42,.08)}
.popout-size-menu{position:fixed;z-index:1200;display:none;flex-direction:column;gap:2px;min-width:118px;padding:5px;background:#fff;border:1px solid var(--border);border-radius:8px;box-shadow:0 10px 28px rgba(17,24,39,.18)}.popout-size-menu.on{display:flex}.popout-size-menu .psm-hd{padding:2px 6px 4px;font-size:10px;font-weight:700;color:var(--muted);border-bottom:1px solid var(--border);margin-bottom:2px}.popout-size-menu button{border:0;background:transparent;border-radius:5px;padding:4px 8px;font-size:11.5px;font-weight:600;color:#374151;text-align:left;cursor:pointer}.popout-size-menu button:hover{background:#f1f5f9}.popout-size-menu button.on{background:#eef3ff;color:var(--accent)}
.popout-dash-close{flex-shrink:0;background:none;border:1px solid var(--border);border-radius:6px;width:28px;height:28px;cursor:pointer;font-size:14px;color:var(--muted);display:inline-flex;align-items:center;justify-content:center;transition:all .15s}
html.chart-popout-mode:not(.popout-dash-view) .lite-chart-toggle-icon{transform:rotate(90deg)!important;color:var(--accent)!important}html.chart-popout-mode:not(.popout-dash-view) .lite-chart-panel .panel-hdr{cursor:default!important}
/* HTML gốc panel CHART luôn có sẵn class .collapsed (JS mới gỡ ra để mở) — vô hiệu hoá 2 rule
   ẩn của .collapsed ngay khi html.chart-popout-mode có mặt để panel luôn hiện mở sẵn, khỏi nháy
   thu/mở khi JS/mạng chậm. Dùng display:flex (không dùng revert) vì các con trực tiếp của
   .lite-chart-toolbar đều tự cần display:flex cho layout riêng. */
html.chart-popout-mode:not(.popout-dash-view) .lite-chart-panel.collapsed .lite-chart-top-row>*:not(.panel-title),
html.chart-popout-mode:not(.popout-dash-view) .lite-chart-panel.collapsed .lite-draw-toolbar{display:flex!important}
html.chart-popout-mode:not(.popout-dash-view) .lite-chart-panel.collapsed .lite-chart-frame{display:block!important}
/* Popout mọi kích thước: cho #lite-chart-panel cao bằng viewport còn lại, .lite-chart-frame
   tự giãn lấp phần sau toolbar bằng flexbox (thay vì height:720px cố định) — applyLitePaneLayout()
   đọc clientHeight thực tế để chia main/RSI/MACD. Rule mobile portrait bên dưới sẽ ghi đè. */
html.chart-popout-mode:not(.popout-dash-view) #lite-chart-panel{
  display:flex;
  flex-direction:column;
  height:calc(100vh - 16px);
}
html.chart-popout-mode:not(.popout-dash-view) .lite-chart-frame{
  flex:1 1 auto;
  height:auto!important;
  max-height:none!important;
  min-height:0!important;
}
/* Mobile portrait + popout: cùng cơ chế trên nhưng trừ thêm safe-area đáy iPhone thay vì đoán
   cứng chiều cao toolbar — tránh cắt panel MACD hoặc che góc bo dưới. */
@media screen and (max-width:768px) and (orientation:portrait){
  html.chart-popout-mode #main-wrap{padding:8px 8px var(--sab) 8px}
  html.chart-popout-mode #lite-chart-panel{
    height:auto!important;min-height:calc(100dvh - 8px - var(--sab))!important;
  }
  html.chart-popout-mode body{overflow-y:auto!important;-webkit-overflow-scrolling:touch!important}
  /* Title chart portrait: ẩn O, H, L để vừa 1 dòng (chỉ còn C và %). */
  .lite-chart-title .lct-open,.lite-chart-title .lct-hl{display:none}
  /* Portrait mobile: lite-chart-frame tự giãn theo nội dung khi thêm RSI/MACD panel. */
  .lite-chart-frame{
    height:auto!important;
    max-height:none!important;
    min-height:300px!important;
  }
}
.hmap-panel-hdr{cursor:pointer;user-select:none}
.hmap-toggle-icon{font-size:12px;color:var(--muted);transition:transform .15s;flex-shrink:0;display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px}
.hmap-panel:not(.collapsed) .hmap-toggle-icon{transform:rotate(90deg);color:var(--accent)}
/* Đồng bộ với .tri-panel.collapsed / .lite-chart-panel.collapsed ở trên & dưới: mọi rule ẩn khi
   thu gọn đều dùng !important để không bị @media max-width:768px ghi đè (xem giải thích ở khối
   .tri-panel.collapsed). Thu gọn hmap-panel chỉ còn lại đúng "Heatmap" + icon mũi tên. */
.hmap-panel.collapsed .hmap-hdr-row1>*:not(.panel-title){display:none!important}
.hmap-panel.collapsed .hmap-ts-wrap{display:none!important}
.hmap-panel.collapsed .hmap-toggle-icon{margin-left:auto}
.hmap-panel.collapsed>.panel-body{display:none!important}
.lite-chart-frame{width:100%;height:720px;background:#fff;position:relative}
.lite-chart-frame:focus,.lite-chart-frame:focus-visible{outline:none}
#lite-chart{width:100%;height:540px}
#lite-rsi-chart{width:100%;height:176px;border-top:1px solid var(--border);display:none}
#lite-macd-chart{width:100%;height:176px;border-top:1px solid var(--border);display:none;position:relative}#lite-chart tr:nth-child(2)>td:last-child,#lite-rsi-chart tr:nth-child(2)>td:last-child,#lite-macd-chart tr:nth-child(2)>td:last-child{border-top:1px solid #dde3ee}
#lite-chart.hide-tv-logo a[href*="tradingview"],#lite-chart.hide-tv-logo [class*="logo"],#lite-chart.hide-tv-logo [class*="attribution"],
#lite-rsi-chart.hide-tv-logo a[href*="tradingview"],#lite-rsi-chart.hide-tv-logo [class*="logo"],#lite-rsi-chart.hide-tv-logo [class*="attribution"],
#lite-macd-chart.hide-tv-logo a[href*="tradingview"],#lite-macd-chart.hide-tv-logo [class*="logo"],#lite-macd-chart.hide-tv-logo [class*="attribution"]{display:none!important}
.lite-macd-resizer{height:2px;background:transparent;cursor:ns-resize;display:none;position:relative;z-index:4}
.lite-macd-resizer.on{display:block}
.lite-chart-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;flex:1;min-width:0}
.lite-chart-top-row{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.lite-chart-input{width:64px;padding:5px 8px 5px 28px;border-radius:20px;border:1px solid var(--border);background:var(--surface);color:var(--text);font-family:var(--font-mono);font-size:11px;text-transform:uppercase;outline:none;transition:border-color .15s}
.lite-chart-input::placeholder{color:var(--muted);text-transform:none}
.lite-chart-search-wrap{position:relative;display:flex;align-items:center}
.lite-chart-search-wrap .s-icon{position:absolute;left:11px;top:50%;transform:translateY(-50%);color:var(--muted);font-size:13px;pointer-events:none}
.lite-tf-tabs{display:flex;align-items:center;gap:3px}
.lite-tf-btn{height:24px;min-width:28px;border:1px solid var(--border);border-radius:6px;background:#f8fafc;color:var(--muted);font-family:var(--font-mono);font-size:10px;font-weight:700;cursor:pointer}
.lite-tf-btn.on{background:#eef3ff;border-color:var(--accent);color:var(--accent)}
.lite-indicators{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.lite-indicators label{display:flex;align-items:center;gap:3px;font-family:var(--font-mono);font-size:10px;color:var(--muted);cursor:pointer;position:relative}
.lite-ind-label{cursor:pointer}
.lite-ind-label:hover{color:var(--accent)}
.lite-ind-color{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none;left:0;top:0}
.lite-indicators input[type="checkbox"],.lite-ind-dropdown input[type="checkbox"]{-webkit-appearance:none;appearance:none;width:12px;height:12px;margin:0;border:1px solid var(--border);border-radius:3px;background:#fff;cursor:pointer;display:inline-grid;place-content:center;vertical-align:middle;box-sizing:border-box}
.lite-indicators input[type="checkbox"]:checked,.lite-ind-dropdown input[type="checkbox"]:checked{background:var(--accent);border-color:var(--accent)}
.lite-indicators input[type="checkbox"]:checked::after,.lite-ind-dropdown input[type="checkbox"]:checked::after{content:"";width:3px;height:6px;border:solid #fff;border-width:0 1.5px 1.5px 0;transform:rotate(45deg);margin-top:-1px}
.lite-ind-group{position:relative;display:flex;align-items:center;gap:4px}
.lite-ind-color-visible{position:static!important;width:14px!important;height:14px!important;opacity:1!important;pointer-events:auto!important;border:1px solid var(--border);border-radius:3px;padding:0;cursor:pointer}
.lite-ind-dropdown-sub-title{font-size:9px;font-weight:700;color:var(--muted);margin:4px 0 1px;letter-spacing:.03em}
.lite-ind-group-btn{display:flex;align-items:center;gap:3px;height:24px;padding:0 8px;border:1px solid var(--border);border-radius:6px;background:#f8fafc;color:var(--muted);font-family:var(--font-mono);font-size:10px;font-weight:700;cursor:pointer}
.lite-ind-group-btn:hover{color:var(--accent);border-color:var(--accent)}
.lite-ind-group.open .lite-ind-group-btn{background:#eef3ff;border-color:var(--accent);color:var(--accent)}
.lite-ind-caret{font-size:8px;transition:transform .15s}
.lite-ind-group.open .lite-ind-caret{transform:rotate(180deg)}
.lite-ind-count{display:none;min-width:13px;height:13px;padding:0 3px;border-radius:7px;background:var(--accent);color:#fff;font-size:8px;font-weight:700;align-items:center;justify-content:center;line-height:13px}
.lite-ind-count.on{display:inline-flex}
.lite-ind-dropdown{display:none;position:absolute;top:calc(100% + 4px);left:0;z-index:20;flex-direction:column;gap:5px;background:#fff;border:1px solid var(--border);border-radius:8px;padding:8px 10px;box-shadow:0 8px 24px rgba(17,24,39,.12);min-width:100px}
.lite-ind-group.open .lite-ind-dropdown{display:flex}
.lite-ind-dropdown label{font-size:10px}
.lite-ind-simple{display:flex}
#lite-vietstock-toggle-btn.on,#lite-fireant-toggle-btn.on{background:#eef3ff;color:var(--accent);border-color:var(--accent)}
#lite-vietstock-toggle-btn,#lite-fireant-toggle-btn{font-size:10px;font-weight:700;color:var(--muted);background:#f8fafc;border:1px solid var(--border);min-width:28px}
#lite-vietstock-toggle-btn:hover:not(.on),#lite-fireant-toggle-btn:hover:not(.on){background:#f8fafc}
.lite-vietstock-iframe{display:none;position:absolute;inset:0;width:100%;height:100%;border:none;background:#fff;z-index:6}
.lite-chart-frame.vietstock-mode .lite-vietstock-iframe{display:block}
.lite-fireant-iframe{position:absolute;inset:0;width:100%;height:100%;border:none;background:#fff;z-index:-1;visibility:hidden;opacity:0;pointer-events:none}
.lite-chart-frame.fireant-mode .lite-fireant-iframe{z-index:6;visibility:visible;opacity:1;pointer-events:auto}
.lite-groups-sidebar.on~.lite-vietstock-iframe,.lite-groups-sidebar.on~.lite-fireant-iframe{left:180px;width:calc(100% - 180px)}
.lite-chart-title{position:absolute;top:8px;left:10px;z-index:3;font-family:var(--font-mono);font-size:11px;color:#111827;white-space:nowrap;background:rgba(255,255,255,.78);padding:2px 5px;border-radius:4px;pointer-events:none;transition:left .15s}
.lite-chart-title::after{content:'\200B';width:0;height:22px;box-sizing:border-box;display:inline-flex;align-items:center;font-family:var(--font-ui);font-size:10px;font-weight:800;border-top:1px solid transparent;border-bottom:1px solid transparent}
.lite-chart-signal{position:absolute;top:29px;left:10px;z-index:3;display:none;align-items:center;gap:6px;line-height:1;background:rgba(255,255,255,.78);padding:4px 8px;border-radius:6px;pointer-events:none;transition:left .15s}
.lite-chart-signal.on{display:flex}
/* Khi sidebar nhóm ngành mở, dịch title/tín hiệu sang phải để không bị cột che mất */
.lite-groups-sidebar.on~.lite-chart-title,
.lite-groups-sidebar.on~.lite-chart-signal{left:192px}
/* Giá phóng to — đặt sát cạnh trên, canh giữa theo chiều ngang khung chart (kiểu "Magnified
   Market Price" của AmiBroker): dòng 1 là giá lớn, dòng 2 là biến động/khối lượng nhỏ hơn. */
.lite-chart-bigprice{position:absolute;top:6px;left:0;right:0;margin:0 auto;width:max-content;z-index:3;display:none;flex-direction:column;align-items:center;gap:1px;pointer-events:none;transition:left .15s;white-space:nowrap}
.lite-chart-bigprice.on{display:flex}
.lite-chart-bigprice .bp-price{font-family:var(--font-mono);font-size:20px;font-weight:700;line-height:1.1}
.lite-chart-bigprice .bp-sub{font-family:var(--font-mono);font-size:11px;line-height:1.2}
/* Sidebar nhóm ngành mở: đẩy mốc left sang 180px (bề rộng sidebar), margin:auto tự canh giữa
   trong phần khung chart còn hiển thị — khác title/tín hiệu (neo left tuyệt đối, không canh giữa). */
.lite-groups-sidebar.on~.lite-chart-bigprice{left:180px}
.lite-chart-search{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);z-index:5;width:42px;min-width:42px;max-width:120px;height:34px;border:1px solid var(--accent);border-radius:8px;background:#fff;color:var(--text);font-family:var(--font-mono);font-size:16px;font-weight:800;text-align:center;text-transform:uppercase;box-shadow:0 8px 28px rgba(17,24,39,.15);outline:none;display:none;transition:width .12s}
.lite-chart-search.on{display:block}
.lite-chart-empty{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;background:#fff;color:var(--muted);font-size:12px;pointer-events:none}
/* Sidebar nhóm ngành / mã (overlay bên trái CHART) — không đụng layout/resize chart */
.lite-groups-sidebar{position:absolute;top:0;left:0;bottom:0;width:180px;background:rgba(255,255,255,.98);border-right:1px solid var(--border);z-index:9;display:none;flex-direction:column;box-shadow:2px 0 14px rgba(17,24,39,.12)}
.lite-groups-sidebar.on{display:flex}
.lg-toolbar{display:flex;align-items:center;padding:6px 8px;border-bottom:1px solid var(--border);background:#f8fafc;flex-shrink:0}
.lg-toolbar-title{font-family:var(--font-mono);font-size:10px;font-weight:800;letter-spacing:.06em;color:var(--muted)}
.lg-sort-btn{height:22px;padding:0 8px;border:1px solid var(--border);border-radius:6px;background:#fff;color:var(--muted);font-family:var(--font-mono);font-size:10px;font-weight:700;cursor:pointer}
.lg-sort-btn:hover{color:var(--accent);border-color:var(--accent)}
.lg-ghdr .lg-sort-btn{height:18px;padding:0 6px;font-size:9.5px}
.lite-groups-list{flex:1;overflow-y:auto;scrollbar-width:none}.lite-groups-list::-webkit-scrollbar{display:none}
.lg-group{border-bottom:1px solid var(--border)}
.lg-ghdr{position:sticky;top:0;z-index:2;display:flex;align-items:center;justify-content:space-between;padding:7px 10px;cursor:pointer;font-family:var(--font-mono);font-size:11px;font-weight:700;color:var(--text);user-select:none;background:#f8fafc}
.lg-ghdr:hover{color:var(--accent)}
.lg-ghdr.dragging{opacity:.35}
.lg-ghdr.drag-over{box-shadow:inset 0 2px 0 var(--accent)}
.lg-ghdr-right{display:flex;align-items:center;gap:6px;flex-shrink:0}
.lg-add-btn{width:16px;height:16px;line-height:14px;text-align:center;padding:0;border:1px solid var(--border);border-radius:4px;background:#fff;color:var(--accent);font-size:12px;font-weight:800;cursor:pointer}
.lg-add-btn:hover{background:#eef3ff;border-color:var(--accent)}
.lg-caret{font-size:9px;color:var(--muted);transition:transform .15s;flex-shrink:0;display:inline-flex;align-items:center;justify-content:center;width:12px;height:12px}
.lg-group.open .lg-caret{transform:rotate(90deg)}
.lg-symlist{display:flex;flex-direction:column}
.lg-sym-item{display:flex;align-items:center;gap:4px;padding:5px 6px 5px 10px;font-family:var(--font-mono);font-size:10.5px;cursor:pointer;border-top:1px solid #f1f5f9}
body:not(.key-nav) .lg-sym-item:hover,
.lg-sym-item.on{background:#eef3ff}
.lg-sym-item.dragging{opacity:.35}
.lg-sym-item.drag-over{box-shadow:inset 0 2px 0 var(--accent)}
.lg-star{flex-shrink:0;width:14px;text-align:center;cursor:pointer;color:#d1d5db;font-size:13px;line-height:1}
.lg-star.on{color:#f59e0b}
/* Nút ⭐ FAVORITE trên toolbar chart (cạnh ô Tìm mã) — dùng chung style .lite-draw-btn, chỉ đổi màu khi mã đang xem đã có trong Favorite */
.lite-fav-btn{color:#d1d5db}
.lite-fav-btn.on{color:#f59e0b}
.lg-sym-name{width:36px;flex-shrink:0;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lg-sym-pct{width:40px;flex-shrink:0;text-align:right;border-radius:4px;padding:1px 2px;transition:background .2s}
@keyframes pctFlashUp { 0%, 35%{background:rgba(34,197,94,.45);box-shadow:0 0 6px rgba(34,197,94,.6)} 100%{background:transparent;box-shadow:none} }
@keyframes pctFlashDown { 0%, 35%{background:rgba(239,68,68,.45);box-shadow:0 0 6px rgba(239,68,68,.6)} 100%{background:transparent;box-shadow:none} }
.lg-sym-pct.flash-up{animation:pctFlashUp 1.8s ease-out}
.lg-sym-pct.flash-down{animation:pctFlashDown 1.8s ease-out}
.lg-sym-price{width:48px;flex-shrink:0;text-align:right;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lg-empty-hint{padding:14px 10px;font-family:var(--font-mono);font-size:10.5px;color:var(--muted);text-align:center}
/* Khu vực FOLLOW bên trong FAVORITE: nền xanh mờ nhạt hơn màu nền header, để phân khai rõ với khu vực Favorite thường */
.lg-sym-item.lg-follow{background:#f5f8fd}
body:not(.key-nav) .lg-sym-item.lg-follow:hover,
.lg-sym-item.lg-follow.on{background:#eaf1fd}
.lg-sym-item.lg-follow+.lg-sym-item:not(.lg-follow){border-top:1px solid var(--border)}
.lite-rect-tooltip{position:absolute;z-index:8;display:none;padding:3px 8px;border-radius:5px;font-family:var(--font-mono);font-size:11px;font-weight:700;background:rgba(255,255,255,.94);border:1px solid var(--border);box-shadow:0 2px 8px rgba(17,24,39,.16);pointer-events:none;white-space:nowrap;transform:translate(8px,-100%)}
.lite-xhair-v{position:absolute;top:0;left:0;width:0;border-left:1px dashed rgba(55,65,81,.55);pointer-events:none;z-index:4;display:none}
.lite-xhair-h{position:absolute;left:0;top:0;height:0;border-top:1px dashed rgba(55,65,81,.55);pointer-events:none;z-index:4;display:none}
.lite-xhair-price{position:absolute;left:calc(100% - 80px);top:0;transform:translateY(-50%);width:50px;padding:2px 0 2px 11px;box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,'Trebuchet MS',Roboto,Ubuntu,sans-serif;font-size:12px;font-weight:400;color:#fff;background:#1f2937;border-radius:0 3px 3px 0;pointer-events:none;z-index:5;display:none;text-align:left;white-space:nowrap}
.lite-xhair-time{position:absolute;top:0;transform:translateX(-50%);min-width:68px;height:24px;line-height:24px;padding:0 6px;box-sizing:border-box;font-family:var(--font-mono);font-size:11px;font-weight:600;color:#fff;background:#1f2937;border-radius:3px;pointer-events:none;z-index:5;display:none;text-align:center;white-space:nowrap}
.lite-draw-toolbar{display:flex;align-items:center;gap:3px;flex-wrap:wrap;padding-left:6px;border-left:1px solid var(--border)}
.lite-draw-btn{width:24px;height:24px;border:1px solid transparent;border-radius:6px;background:transparent;color:#374151;font-size:12px;line-height:1;cursor:pointer;display:flex;align-items:center;justify-content:center}
.lite-draw-btn:hover{background:#f1f5f9}
.lite-draw-btn.on{background:#eef3ff;border-color:var(--accent);color:var(--accent)}
.lite-alert-wrap{position:relative;display:flex}
.lite-alert-badge{position:absolute;top:-5px;right:-5px;min-width:14px;height:14px;padding:0 3px;border-radius:8px;background:#dc2626;color:#fff;font-size:8px;font-weight:800;line-height:14px;text-align:center;display:none}
.lite-alert-badge.on{display:block}
.lite-alert-panel{display:none;position:absolute;top:calc(100% + 7px);right:0;z-index:40;width:360px;max-width:calc(100vw - 28px);background:#fff;border:1px solid var(--border);border-radius:8px;box-shadow:0 14px 34px rgba(17,24,39,.18);padding:10px;color:var(--text)}
.lite-alert-panel.on{display:block}
.lite-alert-title{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;font-size:11px;font-weight:800;color:var(--accent);letter-spacing:.08em;text-transform:uppercase}
.lite-alert-grid{display:grid;grid-template-columns:1fr 1fr;gap:7px}
.lite-alert-field{display:flex;flex-direction:column;gap:3px}
.lite-alert-field.full{grid-column:1/-1}
.lite-alert-field label,.lite-alert-check{font-size:10px;color:var(--muted);font-family:var(--font-mono)}
.lite-alert-field select,.lite-alert-field input{height:28px;border:1px solid var(--border);border-radius:6px;background:#fff;color:var(--text);font-size:11px;padding:0 7px;outline:none}
.lite-alert-field input{text-transform:uppercase}
.lite-alert-field select:focus,.lite-alert-field input:focus{border-color:var(--accent);box-shadow:0 0 0 2px rgba(26,86,219,.1)}
.lite-alert-checks{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.lite-alert-check{display:flex;align-items:center;gap:4px;cursor:pointer}
.lite-alert-actions{display:flex;gap:6px;margin-top:9px;align-items:center;justify-content:flex-end}
.lite-alert-action{height:28px;padding:0 10px;border:1px solid var(--border);border-radius:6px;background:#f8fafc;color:#374151;font-size:11px;font-weight:700;cursor:pointer}
.lite-alert-action.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.lite-alert-action:hover{filter:brightness(.97)}
.lite-alert-list{border-top:1px solid var(--border);margin-top:10px;padding-top:8px;max-height:210px;overflow:auto;display:flex;flex-direction:column;gap:6px}
.lite-alert-row{display:grid;grid-template-columns:1fr auto;gap:6px;align-items:center;border:1px solid var(--border);border-radius:6px;padding:7px;background:#fbfcff}
.lite-alert-row.off{opacity:.62}
.lite-alert-row-main{min-width:0}
.lite-alert-row-title{font-size:11px;font-weight:800;color:#111827;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lite-alert-row-sub{font-size:10px;color:var(--muted);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lite-alert-row-actions{display:flex;gap:4px}
.lite-alert-mini{height:23px;min-width:28px;border:1px solid var(--border);border-radius:5px;background:#fff;color:#374151;font-size:10px;font-weight:700;cursor:pointer}
.lite-alert-mini.danger{color:#dc2626}
.lite-alert-mini.on{background:#eef3ff;border-color:var(--accent);color:var(--accent)}
.alert-toast-wrap{position:fixed;top:8px;right:18px;z-index:9999;display:flex;flex-direction:column;gap:8px;max-width:min(360px,calc(100vw - 28px))}
.alert-toast{background:#fff;color:#111827;border:1px solid rgba(17,24,39,.12);border-radius:8px;box-shadow:0 12px 32px rgba(17,24,39,.18);padding:10px 12px;cursor:pointer}
.alert-toast-title{font-size:12px;font-weight:800;margin-bottom:3px;color:#111827}
.alert-toast-sub{font-size:11px;color:#4b5563}
.lite-trade-sidebar{position:absolute;top:0;right:0;bottom:0;width:250px;background:#fff;border-left:1px solid var(--border);z-index:7;display:none;flex-direction:column;font-family:var(--font-mono);box-shadow:-2px 0 10px rgba(17,24,39,.06);overflow-y:auto;overflow-anchor:none;box-sizing:border-box;padding:8px 10px;scrollbar-width:none;-ms-overflow-style:none}.lite-trade-sidebar::-webkit-scrollbar{display:none}
.lite-trade-sidebar.on{display:flex}.lite-chart-frame.trade-sidebar-on #lite-chart,.lite-chart-frame.trade-sidebar-on #lite-rsi-chart,.lite-chart-frame.trade-sidebar-on #lite-macd-chart,.lite-chart-frame.trade-sidebar-on #lite-vietstock-iframe,.lite-chart-frame.trade-sidebar-on #lite-fireant-iframe{width:calc(100% - 250px)!important}.lite-chart-frame.trade-sidebar-on .chart-copy-btn{right:252px}.lite-tf-info-btn{height:24px;min-width:28px;border-radius:6px;border:1px solid var(--border);background:#f8fafc;color:var(--muted);font-family:var(--font-mono);font-size:10.5px;font-weight:700;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;padding:0;line-height:1}.lite-tf-info-btn.on{background:#eef3ff;border-color:var(--accent);color:var(--accent)}
.ts-hdr{display:flex;flex-direction:column;gap:3px;padding-bottom:0}.ts-hdr-row{display:flex;align-items:baseline;justify-content:space-between;gap:8px}.ts-name-wrap{flex:1;min-width:0;max-width:175px;overflow:hidden;white-space:nowrap}.ts-name{display:inline-block;font-size:12px;font-weight:700;color:var(--text);white-space:nowrap;line-height:1.2}.ts-price{font-size:16px;font-weight:800;white-space:nowrap}.ts-sub{font-size:11px;font-weight:600;color:#2563eb}.ts-chg{font-size:11.5px;font-weight:700;white-space:nowrap}.ts-sec{display:flex;flex-direction:column;gap:5px;padding:10px 0 8px;border-bottom:1px solid var(--border)}.ts-sec-title{font-size:10px;font-weight:800;color:var(--muted);letter-spacing:.05em;line-height:1;margin-bottom:2px}@keyframes tsScroll{0%,15%{transform:translateX(0)}65%,80%{transform:translateX(var(--ts-scroll,0px))}95%,100%{transform:translateX(0)}}.ts-name.scrolling{animation:tsScroll 7s ease-in-out infinite}
.ts-tbl{width:100%;border-collapse:collapse;font-size:11px}.ts-tbl th{font-size:9.5px;color:var(--muted);font-weight:600;padding:2px 4px;text-align:center}.ts-tbl td{padding:3px 4px;text-align:right;white-space:nowrap;border:none}.ts-tbl td:nth-child(2),.ts-tbl td:nth-child(3){text-align:center;font-weight:700}
.ts-green{color:var(--green)}.ts-red{color:var(--red)}.ts-yellow{color:#ca8a04}.ts-purple{color:#9333ea}.ts-cyan{color:#06b6d4}.ts-row{display:flex;align-items:center;justify-content:space-between;font-size:11px}.ts-split{font-size:10.5px}.ts-bar{height:6px;border-radius:3px;background:#e5e7eb;display:flex;overflow:hidden;margin:2px 0}.ts-bar-bu{background:var(--green);height:100%;transition:width .2s}.ts-bar-sd{background:var(--red);height:100%;transition:width .2s}.ts-chart-wrap{margin-top:2px;display:flex;flex-direction:column;align-items:center;position:relative}.ts-f-svg{width:100%;height:70px;overflow:visible}.ts-f-tip{position:absolute;z-index:20;display:none;padding:5px 8px;background:#fff;border:1px solid #cbd5e1;border-radius:6px;box-shadow:0 4px 12px rgba(0,0,0,.1);font-size:10px;line-height:1.4;pointer-events:none;white-space:nowrap;color:#1e293b}.ts-fund-grid{display:grid;grid-template-columns:1fr 1fr;gap:4px 18px;font-size:10px}.ts-fund-cell{display:flex;justify-content:space-between;color:var(--text-dim)}.ts-fund-cell b{color:var(--text)}
.ts-tabs{display:flex;gap:4px;padding:14px 0}.ts-tab{flex:1;height:24px;border:1px solid var(--border);border-radius:5px;background:#f8fafc;color:var(--muted);font-family:var(--font-mono);font-size:10px;font-weight:700;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;letter-spacing:.03em}.ts-tab.on{background:#eef3ff;border-color:var(--accent);color:var(--accent)}#ts-pane-trade>.ts-sec:first-child{padding-top:0}.ts-news-bar{display:flex;align-items:center;gap:4px;margin-top:-4px;padding:0 0 8px}.ts-news-mode{flex:1;height:22px;border:1px solid var(--border);border-radius:5px;background:#fff;color:var(--muted);font-size:10px;font-weight:700;cursor:pointer}.ts-news-ref{width:22px;height:22px;border:1px solid var(--border);border-radius:5px;background:#fff;color:var(--muted);cursor:pointer;font-size:11px;padding:0}.ts-news-cats{display:flex;gap:3px;padding-bottom:9px;border-bottom:1px solid var(--border)}.ts-news-cat{flex:1;height:20px;border:1px solid var(--border);border-radius:5px;background:#fff;color:var(--muted);font-size:9.5px;font-weight:700;cursor:pointer;padding:0 2px}.ts-news-mode.on,.ts-news-cat.on{background:#eef3ff;color:var(--accent);border-color:var(--accent)}.ts-news-item{display:block;font-family:'IBM Plex Sans',system-ui,-apple-system,sans-serif;text-decoration:none;color:inherit;padding:10px 0 8px;border-bottom:1px solid #eef2f7;cursor:pointer}.ts-news-item:hover .ts-news-t{color:var(--accent)}.ts-news-t{font-size:11.5px;line-height:1.45;font-weight:600;color:var(--text);display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}.ts-news-dot{display:inline-block;width:6px;height:6px;border-radius:50%;margin-right:5px;vertical-align:1.5px}.ts-news-m{display:flex;align-items:center;justify-content:space-between;gap:4px;font-size:9.5px;color:var(--muted);margin-bottom:8px}.ts-news-ml{display:flex;align-items:center;gap:4px;min-width:0;overflow:hidden;white-space:nowrap}.ts-news-src{background:#eef3ff;border:1px solid #bfdbfe;color:var(--accent);font-size:9px;font-weight:700;padding:0 4px;border-radius:4px;line-height:15px;flex-shrink:0}.ts-news-ago{display:inline-flex;align-items:center;gap:2.5px;color:#059669;font-weight:600;flex-shrink:0}.ts-news-dt{font-size:9px;color:var(--muted);overflow:hidden;text-overflow:ellipsis}.ts-news-m>span:last-child{flex-shrink:0;font-weight:600}.ts-news-empty{padding:18px 6px;text-align:center;font-size:11px;color:var(--muted);line-height:1.5}.ts-nmod{position:fixed;inset:0;z-index:10100;background:rgba(15,23,42,.55);display:none;align-items:center;justify-content:center;padding:12px}.ts-nmod.on{display:flex}.ts-nbox{width:min(920px,96vw);height:min(86vh,820px);background:#fff;border-radius:10px;border:1px solid var(--border);box-shadow:0 18px 50px rgba(0,0,0,.28);display:flex;flex-direction:column;overflow:hidden}.ts-nhdr{display:flex;align-items:center;gap:6px;padding:7px 10px;background:#f8fafc;border-bottom:1px solid var(--border);font-family:var(--font-mono)}.ts-nttl{flex:1;min-width:0;font-size:11.5px;font-weight:700;color:var(--text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.ts-nbtn{height:24px;padding:0 8px;border:1px solid var(--border);border-radius:5px;background:#fff;color:var(--text);font-size:10.5px;font-weight:600;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center}.ts-nbtn.on{background:#eef3ff;border-color:var(--accent);color:var(--accent)}.ts-nfrm{flex:1;width:100%;border:0;background:#fff}.lite-trade-sidebar.ts-news-on{overflow:hidden}.lite-trade-sidebar.ts-news-on .ts-hdr,.lite-trade-sidebar.ts-news-on .ts-tabs,.ts-news-bar,.ts-news-cats{flex-shrink:0}.lite-trade-sidebar.ts-news-on #ts-pane-news{display:flex!important;flex-direction:column;flex:1;min-height:0}.lite-trade-sidebar.ts-news-on #ts-news-list{flex:1;min-height:0;overflow-y:auto;-webkit-overflow-scrolling:touch}
.ts-kbar{display:flex;gap:3px;align-items:center;margin:2px 0 6px;flex-wrap:wrap}.ts-kbtn{height:19px;padding:0 5px;border:1px solid var(--border);border-radius:4px;background:#f8fafc;color:var(--muted);font:700 9.5px var(--font-mono);cursor:pointer;line-height:1}.ts-kbtn.on{background:#eef3ff;border-color:var(--accent);color:var(--accent)}#ts-kqkd-pop:hover{color:var(--accent)}.ts-kcrd{background:#f8fafc;border:1px solid var(--border);border-radius:6px;padding:6px 6px 4px;margin-bottom:6px;position:relative}.ts-khdr{font-size:10px;font-weight:700;color:var(--text);margin-bottom:3px;display:flex;justify-content:space-between}.ts-kleg{display:flex;flex-wrap:wrap;gap:2px 7px;font-size:9px;color:var(--muted);margin-top:3px}.ts-kleg i{display:inline-block;width:7px;height:7px;border-radius:2px;margin-right:3px;vertical-align:-1px}.ts-ktip{position:absolute;z-index:25;display:none;padding:4px 7px;background:#fff;border:1px solid #cbd5e1;border-radius:5px;box-shadow:0 4px 12px rgba(0,0,0,.12);font-size:9.5px;line-height:1.4;pointer-events:none;max-width:calc(100% - 12px);white-space:normal;color:#0f172a}.ts-kpop .ts-ktip{white-space:nowrap;max-width:none}.ts-kpop{flex:1;min-height:0;overflow-y:auto;padding:10px;display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:10px;background:#f1f5f9}.ts-kpop .ts-kcrd{background:#fff;padding:10px 12px 8px;margin:0;display:flex;flex-direction:column}.ts-kpop .ts-kfull{grid-column:1/-1}.ts-kpop .ts-kcrd>svg{margin:auto}.ts-kpop .ts-kcrd:not(.ts-kfull)>svg{max-width:410px}.ts-kpop .ts-kfull>svg{max-width:840px}.ts-kpop .ts-khdr{font-size:12px}.ts-kpop .ts-kleg{font-size:10.5px;gap:4px 12px}.ts-skt{paint-order:stroke;stroke:#f8fafc;stroke-width:3px;font-family:var(--font-mono)}.ts-kpop .ts-skt{stroke:#fff}.ts-kfund{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));grid-template-rows:repeat(2,auto);grid-auto-flow:column;gap:6px 14px;margin-top:7px;font-family:var(--font-mono);font-size:11px}@media(max-width:640px){.ts-kfund{grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:none;grid-auto-flow:row}}.ts-kfc{display:flex;justify-content:space-between;align-items:baseline;gap:6px;padding:3px 6px;background:#f8fafc;border:1px solid #eef2f7;border-radius:4px;color:var(--text-dim)}.ts-kfc b{color:var(--text);font-weight:700}
.lite-draw-sep{width:1px;height:16px;background:var(--border);margin:0 2px}
.lite-draw-color{width:24px;height:20px;padding:0;border:1px solid var(--border);border-radius:6px;background:none;cursor:pointer}
.lite-draw-color::-webkit-color-swatch-wrapper{padding:2px}
.lite-draw-color::-webkit-color-swatch{border:none;border-radius:4px}
.lite-draw-canvas{position:absolute;top:0;left:0;z-index:2;pointer-events:none}
.lite-draw-canvas.drawing{pointer-events:auto;cursor:crosshair;touch-action:none}
.lite-shape-bar{position:absolute;z-index:7;display:none;align-items:center;gap:4px;background:#fff;border:1px solid var(--border);border-radius:8px;padding:4px 5px;box-shadow:0 2px 8px rgba(17,24,39,.14);transform:translate(-50%,-100%);margin-top:-10px}
.lite-shape-bar.on{display:flex}
.lite-text-input{position:absolute;z-index:8;display:none;min-width:16px;max-width:360px;min-height:18px;padding:2px 4px;font:12px "IBM Plex Mono",monospace;line-height:1.35;color:#111827;background:rgba(255,255,255,.96);border:1px dashed #1a56db;border-radius:3px;outline:none;white-space:pre-wrap;overflow:hidden;resize:none;cursor:text}
.lite-text-input.on{display:inline-block}
.lite-shape-color{width:22px;height:20px;padding:0;border:1px solid var(--border);border-radius:5px;background:none;cursor:pointer}
.lite-shape-color::-webkit-color-swatch-wrapper{padding:2px}
.lite-shape-color::-webkit-color-swatch{border:none;border-radius:4px}
.lite-shape-select{height:22px;padding:0 2px;border:1px solid var(--border);border-radius:5px;background:#fff;color:#374151;font-size:11px;cursor:pointer}
.lite-shape-del{width:20px;height:20px;border:1px solid var(--border);border-radius:5px;background:#fff;color:#ef4444;font-size:11px;cursor:pointer;display:flex;align-items:center;justify-content:center}
#lite-shape-delete:hover{background:#fef2f2}
.lite-shape-del.on{background:#eef3ff;border-color:var(--accent);color:var(--accent)}
#lite-shape-target2{font-size:9px;font-weight:700;color:#374151}
#lite-shape-target2:hover{background:#f1f5f9}
#lite-shape-dash:hover{background:#f1f5f9}
#lite-shape-edit{color:#374151}
#lite-shape-edit:hover{background:#f1f5f9}
#lite-shape-bg-clear{color:#374151}
#lite-shape-bg-clear:hover{background:#f1f5f9}

/* ═══════════════════════════════════════════
   POPUP — desktop
   ═══════════════════════════════════════════ */
.overlay{display:none;position:fixed;inset:0;z-index:9999;background:rgba(17,24,39,.5);backdrop-filter:blur(4px);align-items:center;justify-content:center}
.overlay.on{display:flex}
.pbox{background:var(--surface);border:1px solid var(--border);border-radius:10px;box-shadow:0 20px 60px rgba(0,0,0,.15);width:99vw;max-width:1800px;height:94vh;display:flex;flex-direction:column;overflow:hidden;animation:popIn .2s ease;outline:none}
@keyframes popIn{from{opacity:0;transform:scale(.96) translateY(14px)}to{opacity:1;transform:none}}
.phdr{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;padding:7px 14px;background:var(--surf2);border-bottom:1px solid var(--border);flex-shrink:0}
.phdr-left{display:flex;align-items:center;gap:8px}
.phdr-center{display:flex;align-items:flex-end;justify-content:center}
.phdr-right{display:flex;align-items:center;justify-content:flex-end}
.ptitle{font-family:var(--font-ui);font-size:17px;font-weight:800;color:var(--accent);letter-spacing:1.5px;flex-shrink:0;white-space:nowrap}
.popup-search-wrap{position:relative;display:flex;align-items:center}
.popup-search-wrap .s-icon{position:absolute;left:10px;top:50%;transform:translateY(-50%);color:var(--muted);font-size:12px;pointer-events:none}
.popup-search-input{width:60px;padding:5px 8px 5px 26px;border-radius:20px;border:1px solid var(--border);background:var(--surface);color:var(--text);font-family:var(--font-mono);font-size:11px;outline:none;transition:border-color .15s}
.ctabs{display:flex;gap:2px;align-items:center;flex-wrap:wrap}
.ctab{height:30px;line-height:1;display:inline-flex;align-items:center;justify-content:center;font-size:11px;font-family:var(--font-mono);font-weight:600;padding:0 11px;border-radius:5px;border:1px solid var(--border);background:var(--bg);color:var(--muted);cursor:pointer;transition:all .15s;white-space:nowrap}
.ctab.on{background:var(--surface);color:var(--accent);border-color:var(--border);box-shadow:inset 0 -2px 0 var(--accent);font-weight:700}
.ctab:hover:not(.on){color:var(--accent);background:#eef3ff}
.closebtn{width:28px;height:28px;border-radius:4px;border:1px solid var(--border);background:var(--bg);color:var(--muted);font-size:16px;cursor:pointer;display:flex;align-items:center;justify-content:center;transition:all .15s}
.closebtn:hover,#ts-kclose:hover,#ts-nclose:hover,.popout-dash-close:hover{background:var(--red);color:#fff;border-color:var(--red)}
.pbody{flex:1;overflow:hidden;position:relative}
.tpanel{position:absolute;inset:0;display:none}
.tpanel.on{display:block}#panel-kqkd.on,#panel-news.on{display:flex;flex-direction:column;background:#f1f5f9}#panel-news.on{background:#f8fafc;padding:12px 16px;overflow:hidden}#panel-news .ts-news-bar,#panel-news .ts-news-cats,#panel-news #pop-news-list{max-width:920px;width:100%;margin-left:auto;margin-right:auto}#panel-news #pop-news-list{flex:1;min-height:0;overflow-y:auto}#panel-news .ts-news-mode{height:27px;font-size:11.5px}#panel-news .ts-news-ref{width:27px;height:27px;font-size:13px}#panel-news .ts-news-cat{height:25px;font-size:11px}#panel-news .ts-news-item{padding:12px 0 10px}#panel-news .ts-news-m{font-size:11px;margin-bottom:7px}#panel-news .ts-news-src,#panel-news .ts-news-dt{font-size:10.5px}#panel-news .ts-news-t{font-size:13.5px;line-height:1.45}#panel-news .ts-news-dot{width:7px;height:7px;margin-right:6px}#panel-news .ts-news-empty{font-size:12.5px}.lite-trade-sidebar.ts-news-on #ts-news-list,#panel-news #pop-news-list,.ts-kpop{scrollbar-width:none;-ms-overflow-style:none}.lite-trade-sidebar.ts-news-on #ts-news-list::-webkit-scrollbar,#panel-news #pop-news-list::-webkit-scrollbar,.ts-kpop::-webkit-scrollbar{display:none}
.tpanel iframe{width:100%;height:100%;border:none;display:block}

/* ═══════════════════════════════════════════
   MOBILE CHUNG (PORTRAIT + LANDSCAPE)
   ═══════════════════════════════════════════ */
@media (max-width:768px) and (hover:none), screen and (orientation:landscape) and (max-height:550px) and (hover:none), screen and (max-width:1024px) and (orientation:landscape) and (hover:none){
  .lite-chart-toolbar{flex-direction:column;gap:4px}
  .lite-chart-top-row{width:100%;flex-wrap:nowrap;overflow-x:auto;overflow-y:hidden;-webkit-overflow-scrolling:touch;scrollbar-width:none}
  .lite-chart-top-row::-webkit-scrollbar{display:none}
  .lite-chart-top-row>*{flex-shrink:0}
  .lite-draw-toolbar{width:100%;flex-wrap:nowrap;overflow-x:auto;overflow-y:hidden;-webkit-overflow-scrolling:touch;scrollbar-width:none;border-left:none;padding-left:0}
  .lite-draw-toolbar::-webkit-scrollbar{display:none}
  .lite-draw-toolbar>*{flex-shrink:0}
  .mob-land-search,.hmap-search-input,.lite-chart-input,.mob-search-input,.popup-search-input{
    font-size:11px !important;
    height:25px !important;
    line-height:23px !important;
    width:60px !important;
    padding:0 6px 0 20px !important;
    border-radius:13px !important;
    -webkit-appearance:none !important;
    box-sizing:border-box !important;
  }
  .mob-land-search-wrap .s-icon,.hmap-search-wrap .s-icon,.lite-chart-search-wrap .s-icon,.mob-search-wrap .s-icon,.popup-search-wrap .s-icon{
    font-size:10px !important;
    left:6px !important;
  }
}

/* ═══════════════════════════════════════════
   MOBILE PORTRAIT
   ═══════════════════════════════════════════ */
@media(max-width:768px){
  header{padding:8px 14px;gap:4px}
  header h1{font-size:15px;letter-spacing:1.5px}
  #clock{font-size:10px}

  .overlay{backdrop-filter:none;background:rgba(17,24,39,0)}
  .pbox{width:100vw;height:100dvh;border-radius:0;border:none;animation:none}
  .phdr{display:flex;flex-direction:column;flex-shrink:0}
  .phdr-left,.phdr-center,.phdr-right{display:none}

  .sig-list{display:flex;flex-direction:column;gap:3px}
  .momentum-list{display:flex;flex-direction:column;gap:3px}
  .momentum-box{padding:8px 10px}
  #signal-header{flex-direction:column;align-items:flex-start;gap:4px;padding:7px 10px}
  #signal-header .panel-hdr-left{display:flex;align-items:center;gap:8px;flex-wrap:nowrap;width:100%}
  #signal-header .panel-title{white-space:nowrap;flex-shrink:0}
  #signal-header #sig-meta{display:block;width:100%;white-space:nowrap;overflow:visible;line-height:1.35}
  /* Header HEATMAP mobile dùng CSS Grid (không flex-column) để mũi tên thu/mở luôn nằm cùng
     hàng với tiêu đề "Heatmap" ở mọi trạng thái mở/thu gọn, padding phải luôn cố định 16px
     giống .panel-hdr — không cần rule riêng cho .collapsed vì hàng 2 tự co về 0 khi ẩn. */
  .hmap-panel-hdr{
    display:grid;
    grid-template-columns:1fr auto;
    align-items:center;
    gap:4px 6px;
    padding:9px 16px;
  }
  .hmap-hdr-row1{grid-column:1;grid-row:1;min-width:0;width:100%;overflow-x:auto;scrollbar-width:none;gap:6px}
  .hmap-hdr-row1::-webkit-scrollbar{display:none}
  .hmap-hdr-row1>*{flex-shrink:0}#hmap-flash-btn{margin-left:0}
  .hmap-toggle-icon{grid-column:2;grid-row:1;justify-self:end;margin-left:0}
  .hmap-ts-wrap{
    grid-column:1/-1;
    grid-row:2;
    white-space:nowrap !important;
    overflow-x:auto !important;
    overflow-y:hidden !important;
    text-overflow:clip !important;
    width:100% !important;
    max-width:100% !important;
    margin-left:0 !important;
    display:block !important;
    font-size:10px !important;
    line-height:1.4 !important;
    scrollbar-width:none;
    -webkit-overflow-scrolling:touch;
  }
  .hmap-ts-wrap::-webkit-scrollbar{display:none}
  .health-body{padding:12px 10px 0} .health-layout{grid-template-columns:1fr;gap:12px}
  
  .health-chartbox{height:280px}
  .health-score{font-size:36px}
  .mkt-panel{margin:0 10px;padding:12px 12px 10px}
    .mkt-chart-area{height:220px}
  .treemap-wrap{
    width:100% !important;
    margin-left:0 !important;
    aspect-ratio:16/9;
    height:auto;
  }

  /* Panel CHART trên mobile/iPhone: toolbar cuộn ngang mượt (-webkit-overflow-scrolling:touch),
     input font-size 16px để iOS không tự zoom, hỗ trợ safe-area cho notch/Home bar. Dropdown
     chỉ báo được portal ra <body> + neo động bằng JS (_litePositionIndDropdown/
     syncLiteIndDropdownPortal) — CSS ở đây chỉ giữ khung (bo góc/đổ bóng/cuộn), không định vị cứng. */
  #lite-chart-panel{display:block}
  .lite-indicators{flex-wrap:nowrap}
  button, input, select, .ctab, .mob-tab-btn, .mob-land-tab, .lite-draw-btn, .lite-tf-btn, .lite-ind-group-btn {
    touch-action: manipulation;
    -webkit-tap-highlight-color: transparent;
  }
  #lite-chart {
    touch-action: pan-x pan-y;
  }
  /* QUAN TRỌNG: top/left ở đây KHÔNG đánh dấu !important — nếu có, nó sẽ luôn thắng inline
     style JS gán (_litePositionIndDropdown), khiến dropdown dính cứng góc (0,0) bất kể JS tính
     ra vị trí nào (lỗi đã từng gặp). 0,0 chỉ là giá trị khởi tạo trước khi JS chạy lần đầu. */
  .lite-ind-dropdown {
    position: fixed !important;
    top: 0;
    left: 0;
    width: max-content !important;
    max-width: min(260px, 92vw) !important;
    max-height: 55vh !important;
    overflow-y: auto !important;
    box-shadow: 0 8px 24px rgba(17,24,39,.22) !important;
    border-radius: 10px !important;
    z-index: 99999 !important;
    padding: 8px 10px !important;
    -webkit-overflow-scrolling: touch;
  }
  .lite-chart-frame{height:auto!important;max-height:none!important;min-height:300px!important}
  .lite-groups-sidebar{width:150px}
  .lite-groups-sidebar.on~.lite-vietstock-iframe,.lite-groups-sidebar.on~.lite-fireant-iframe{left:150px;width:calc(100% - 150px)}
  .lite-groups-sidebar.on~.lite-chart-title,
  .lite-groups-sidebar.on~.lite-chart-signal{left:162px}
  .lite-groups-sidebar.on~.lite-chart-bigprice{left:150px}
  .lite-chart-bigprice .bp-price{font-size:16px}
  .lite-alert-panel{width:calc(100vw - 28px)}
}
@media screen and (orientation:landscape) and (max-height:550px), screen and (max-width:1024px) and (orientation:landscape){
  .pbox{width:100vw!important;height:100dvh!important;border-radius:0!important;border:none!important;animation:none!important}
  .lite-chart-frame{height:auto!important;max-height:none!important;min-height:280px!important}
  @media (hover:none){html.chart-popout-mode #lite-chart-panel{height:auto!important;min-height:calc(100dvh - 16px)!important}}html.chart-popout-mode #main-wrap{padding:8px 15px 8px 8px!important}
  .health-layout{grid-template-columns:1fr 1fr}
  @media (hover:none){html.chart-popout-mode,html.chart-popout-mode body{overflow-y:auto!important;-webkit-overflow-scrolling:touch!important;scrollbar-width:none!important;-ms-overflow-style:none!important}html.chart-popout-mode::-webkit-scrollbar,html.chart-popout-mode body::-webkit-scrollbar{display:none!important;width:0!important;height:0!important}}
  .lite-ind-dropdown{
    position:absolute !important;
    top:calc(100% + 4px) !important;
    left:0 !important;
    width:max-content !important;
    max-width:min(260px, 92vw) !important;
    max-height:55vh !important;
    z-index:20 !important;
  }
  /* 1. Tín hiệu hôm nay 4 cột cuộn ngang như Heatmap */
  .sig-list{
    -webkit-overflow-scrolling:touch !important;
    padding-bottom:4px !important;
  }
  .sig-row{min-width:235px !important}
  /* 2. Cỡ chữ Cập nhật ... tín hiệu nhỏ gọn như portrait */
  #signal-header{
    flex-direction:row !important;
    align-items:center !important;
    gap:8px !important;
    padding:6px 12px !important;
    overflow-x:auto !important;
  }
  #signal-header::-webkit-scrollbar{display:none !important}
  #signal-header .panel-hdr-left{flex-shrink:0 !important}
  #signal-header #sig-meta{
    font-size:10px !important;
    white-space:nowrap !important;
    color:var(--muted) !important;
    line-height:1.2 !important;
    flex-shrink:0 !important;
  }
}

/* ═══════════════════════════════════════════
   MOBILE POPUP HEADER — portrait
   ═══════════════════════════════════════════ */
.mob-hdr-row1{
  display:flex;align-items:center;gap:6px;
  padding:8px 10px 6px;
  background:var(--surf2);
  border-bottom:1px solid var(--border);
  flex-shrink:0;
}
.mob-sym-title{
  font-family:var(--font-ui);font-size:20px;font-weight:800;
  color:var(--accent);letter-spacing:1px;flex-shrink:0;white-space:nowrap;
}
.mob-search-wrap{position:relative;flex-shrink:0}
.mob-search-wrap .s-icon{position:absolute;left:8px;top:50%;transform:translateY(-50%);color:var(--muted);font-size:11px;pointer-events:none}
.mob-search-input{
  width:60px;padding:4px 6px 4px 22px;
  border-radius:20px;border:1px solid var(--border);
  background:var(--surface);color:var(--text);
  font-family:var(--font-mono);font-size:11px;outline:none;
}

/* Row dưới: tabs cuộn */
.mob-tab-row{
  display:flex;flex-direction:row;flex-wrap:nowrap;align-items:center;
  overflow-x:auto;overflow-y:hidden;
  -webkit-overflow-scrolling:touch;
  overscroll-behavior-x:contain;
  padding:4px 8px;gap:4px;
  background:var(--surf2);
  border-bottom:1px solid var(--border);
  scrollbar-width:none;-ms-overflow-style:none;
  flex-shrink:0;
}
.mob-tab-row::-webkit-scrollbar{display:none}
.mob-tab-btn{
  flex-shrink:0;white-space:nowrap;
  padding:6px 12px;border-radius:6px;
  border:1px solid var(--border);
  font-size:12px;font-family:var(--font-mono);font-weight:600;
  cursor:pointer;background:var(--bg);color:var(--muted);
  display:inline-flex;align-items:center;
  min-height:36px;touch-action:manipulation;
  transition:all .15s;
}
.mob-tab-btn.on{
  background:var(--surface);color:var(--accent);
  border-color:var(--accent);font-weight:700;
  box-shadow:0 2px 0 var(--accent);
}

/* ═══════════════════════════════════════════
   MOBILE POPUP HEADER — landscape
   ═══════════════════════════════════════════ */
.mob-hdr-landscape{
  display:none;
  flex-direction:row;align-items:center;
  padding:0 6px 0 8px;
  background:var(--surf2);border-bottom:1px solid var(--border);
  flex-shrink:0;height:40px;gap:4px;overflow:hidden;
}
.mob-land-sym{
  font-family:var(--font-ui);font-size:18px;font-weight:800;
  color:var(--accent);white-space:nowrap;flex-shrink:0;letter-spacing:.8px;
}
.mob-land-search-wrap{position:relative;flex-shrink:0}
.mob-land-search-wrap .s-icon{position:absolute;left:6px;top:50%;transform:translateY(-50%);color:var(--muted);font-size:10px;pointer-events:none}
.mob-land-search{
  width:60px;height:25px;line-height:23px;padding:0 6px 0 20px;
  border-radius:13px;border:1px solid var(--border);
  background:var(--surface);color:var(--text);
  font-family:var(--font-mono);font-size:11px;outline:none;
  -webkit-appearance:none;box-sizing:border-box;
  transition:border-color .15s; 
}
.mob-land-search:focus{
  border-color:var(--accent);
  box-shadow:0 0 0 2px rgba(26,86,219,.12);
  /* Tuyệt đối không khai báo width ở đây -> ô tìm kiếm sẽ đứng im, không bị giãn ra */
}
/* Tabs cuộn giữa */
.mob-land-tabs{
  display:flex;flex-direction:row;flex-wrap:nowrap;justify-content:center;
  overflow-x:auto;overflow-y:hidden;
  -webkit-overflow-scrolling:touch;
  scrollbar-width:none;-ms-overflow-style:none;
  gap:3px;flex:1;min-width:0;align-items:center;padding:2px 0;
}
.mob-land-tabs::-webkit-scrollbar{display:none}
.mob-land-tab{
  flex-shrink:0;white-space:nowrap;
  padding:4px 10px;border-radius:4px;
  border:1px solid var(--border);
  font-size:11px;font-family:var(--font-mono);font-weight:600;
  cursor:pointer;background:var(--bg);color:var(--muted);
  display:inline-flex;align-items:center;height:30px;
  touch-action:manipulation;transition:all .15s;
}
.mob-land-tab.on{
  background:var(--surface);color:var(--accent);
  border-color:var(--accent);font-weight:700;
}
/* Nút X vuông cố định phải */
.mob-land-close{
  flex-shrink:0;width:30px;height:30px;
  border-radius:4px;border:1px solid var(--border);
  background:var(--bg);color:var(--muted);
  font-size:14px;cursor:pointer;
  display:flex;align-items:center;justify-content:center;
  transition:all .15s;touch-action:manipulation;
}
.mob-land-close:hover,.mob-land-close:active{background:var(--red);color:#fff;border-color:var(--red)}

/* ═══════════════════════════════════════════
   Nút X bên cạnh phải — portrait only
   ═══════════════════════════════════════════ */
#mob-close-float{display:none}

@media screen and (max-width:768px) and (orientation:portrait){
  .mob-hdr-row1{display:none !important}
  .mob-tab-row{display:none !important}
  .mob-hdr-landscape{display:flex !important}.mob-land-tabs{justify-content:flex-start}

  /* FIX #4: nút X gần như hoàn toàn trong suốt */
  #mob-close-float{
    display:flex;
    position:fixed;right:0;top:50%;transform:translateY(-50%);
    z-index:10001;
    width:11px;
    height:320px;
    border-radius:6px 0 0 6px;
    background:rgba(17,24,39,.03);
    border:1px solid rgba(17,24,39,.04);
    border-right:none;
    color:rgba(0,0,0,.06);
    font-size:9px;
    align-items:center;justify-content:center;
    cursor:pointer;
    touch-action:manipulation;
    -webkit-tap-highlight-color:transparent;
    writing-mode:vertical-rl;
  }
  #mob-close-float:active{
    background:rgba(17,24,39,.15);
    color:rgba(0,0,0,.3);
  }
}

@media screen and (orientation:landscape) and (max-height:550px), screen and (max-width:1024px) and (orientation:landscape), screen and (max-width:768px) and (orientation:landscape){
  .phdr-left,.phdr-center,.phdr-right{display:none !important}
  .mob-hdr-row1{display:none !important}
  .mob-tab-row{display:none !important}
  .mob-hdr-landscape{display:flex !important}
  #mob-close-float{display:none !important}
}

#edge-swipe-zone{position:fixed;left:0;top:0;width:30px;height:100%;z-index:10000;display:none;touch-action:pan-y}
#edge-swipe-zone.on{display:block}

/* Scrollbar global */
::-webkit-scrollbar{width:5px;height:5px}
::-webkit-scrollbar-track{background:var(--bg)}
::-webkit-scrollbar-thumb{background:var(--border);border-radius:3px}
::-webkit-scrollbar-thumb:hover{background:var(--muted)}

/* INDICES CHARTS */
#indices-grid{height:125px;display:flex;gap:3px;overflow-x:auto;overflow-y:hidden;scrollbar-width:none!important;-ms-overflow-style:none!important}
#indices-grid::-webkit-scrollbar{display:none!important;width:0!important;height:0!important}
#indices-grid .index-card{flex:0 0 calc((100% - 9px)/4);min-width:235px}
.idx-grow{display:grid;grid-template-columns:24px 44px 1fr auto;column-gap:8px;align-items:center;padding:3px 4px;border-radius:4px;cursor:pointer}.idx-grow:hover{background:#eef3ff}
.index-card { user-select: none; -webkit-user-select: none; background: var(--surface); border: 1px solid var(--border); border-radius: 5px; padding: 7px 8px; display: flex; flex-direction: column; height: 125px; }
.index-card .idx-row { display: flex; justify-content: space-between; align-items: baseline; white-space: nowrap; }
.index-card .idx-name { font-weight: 700; font-size: 11px; color: var(--accent); }
.index-card .idx-val { font-size: 10px; color: var(--fg); }
.index-card .idx-score { font-weight: 700; font-size: 12px; }
.index-card .idx-change { font-weight: 700; font-size: 10px; }
.idx-chart-box { height: 75px; margin-top: 5px; }
.idx-chart-box svg { width: 100%; height: 100%; overflow: visible; }
@media(max-width: 768px) { .indices-panel { display: none !important; } }
</style>
</head>
<body>

<header>
  <h1>⚡ Scanner Dashboard</h1>
  <div class="hdr-right">
    <div style="display:flex;gap:4px;align-items:center">
      <button class="hdr-sound-btn" id="hdr-sound-btn" title="Bật âm thanh thông báo (đang tắt)">🔕</button>
      <button class="hdr-sound-btn" id="hdr-desktop-notify-btn" title="Bật thông báo desktop">🖥</button>
    </div>
    <div class="dot-live"></div>
    <span id="clock">--:--:--</span>
  </div>
</header>

<div class="popout-dash-bar" id="popout-dash-bar"><span style="font-weight:700;font-size:12px;color:var(--fg);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">⊞ Dashboard <span style="font-weight:400;color:var(--muted);margin-left:6px">Esc hoặc Shift+5 để quay lại</span></span><button type="button" class="popout-dash-close" id="popout-dash-close" title="Đóng Dashboard, quay về Chart (Esc / Shift+5)" aria-label="Đóng Dashboard">✕</button></div><div class="popout-split-resizer" id="popout-split-resizer" title="Kéo để chỉnh tỉ lệ Chart / Dashboard"></div>
<div class="wrap" id="main-wrap">
  <!-- INDICES (Mini Charts) -->
  <div class="panel indices-panel" style="display:none">
    <div class="panel-body">
      <div class="sig-list" id="indices-grid"></div>
    </div>
  </div>
  <!-- SIGNALS -->
  <div class="panel">
    <div class="panel-hdr signal-header-toggle" id="signal-header">
      <div class="panel-hdr-left">
        <span class="panel-title">Tín hiệu hôm nay</span>
        <button class="journal-star-btn" id="journal-open-btn" title="Mở Note mua">★</button>
      </div>
      <span class="panel-meta" id="sig-meta">Đang tải...</span>
    </div>
    <div class="panel-body">
      <div class="sig-list" id="sig-list">
        <div class="empty"><div class="big">📡</div><div>Đang tải...</div></div>
      </div>
	    </div>
	    <div class="momentum-box" id="momentum-box">
	      <div class="momentum-section">
	        <div class="momentum-title">Động lượng</div>
	        <div class="momentum-list" id="momentum-list">
	        </div>
	      </div>
	      <div class="momentum-section">
	        <div class="momentum-title">Sức mạnh</div>
	        <div class="momentum-list strength-list" id="strength-list">
	        </div>
	      </div>
	    </div>
	  </div>

  <!-- HEATMAP -->
  <div class="panel hmap-panel" id="hmap-panel">
    <div class="hmap-panel-hdr" id="hmap-toggle">
      <div class="hmap-hdr-row1">
        <span class="panel-title">Heatmap</span>
        <div class="hmap-search-wrap">
          <span class="s-icon">🔍</span>
          <input class="hmap-search-input" id="hmap-search" type="text" placeholder="Tìm" maxlength="10" autocomplete="off" spellcheck="false">
        </div>
        <button class="hmap-link-btn" id="hmap-follow-btn">FOLLOW</button><button class="lite-draw-btn" id="hmap-popout-btn" style="width:25px;height:25px;font-size:15px;margin-left:2px" title="Mở CHART trong cửa sổ riêng" aria-label="Mở CHART trong cửa sổ riêng">⧉</button><button id="hmap-flash-btn" style="background:none;border:none;cursor:pointer;font-size:12px;padding:0 2px;display:inline-flex;align-items:center;transform:translateY(1.5px)" title="Nháy giá: Đang Bật (Click để Tắt)">⚡</button><span id="hmap-status" style="font-size:10px;display:inline-flex;align-items:center;transform:translateY(1.5px)"></span>
      </div>
      <div class="panel-meta hmap-ts-wrap"><span id="hmap-ts">Đang tải...</span></div>
      <span class="hmap-toggle-icon">▶</span>
    </div>
    <div class="panel-body" style="padding:8px">
      <div class="hmap-outer">
        <div class="hmap-row" id="hmap-grid">
          <div class="empty"><div class="big">🗺</div><div>Đang tải...</div></div>
        </div>
      </div>
    </div>
  </div>

  <!-- LIGHTWEIGHT CHART -->
  <div class="panel lite-chart-panel collapsed" id="lite-chart-panel">
    <div class="panel-hdr" id="lite-chart-toggle">
      <div class="lite-chart-toolbar">
        <div class="lite-chart-top-row">
          <span class="panel-title" id="lite-chart-title-label" title="Bấm để quay lại chart tự vẽ mặc định">CHART</span>
          <div class="lite-chart-search-wrap">
            <span class="s-icon">🔍</span>
            <input class="lite-chart-input" id="lite-chart-input" placeholder="Tìm" maxlength="10" spellcheck="false" lang="en" autocapitalize="characters" autocorrect="off" autocomplete="off" inputmode="text" translate="no">
          </div>
        <button class="lite-draw-btn lite-fav-btn" id="lite-fav-btn" title="Thêm/bỏ mã đang xem khỏi Favorite" aria-label="Thêm/bỏ mã đang xem khỏi Favorite">☆</button>
        <button class="lite-draw-btn" id="lite-groups-toggle-btn" title="Danh sách nhóm ngành / mã (Shift+F)" aria-label="Danh sách nhóm ngành / mã (Shift+F)">☰</button>
        <button class="lite-draw-btn" id="lite-vietstock-toggle-btn" title="Mở chart Vietstock (thay cho chart tự vẽ) — bấm chữ CHART để quay lại chart tự vẽ" aria-label="Mở chart Vietstock">V</button>
        <button class="lite-draw-btn" id="lite-fireant-toggle-btn" title="Mở chart Fireant (thay cho chart tự vẽ) — bấm chữ CHART để quay lại chart tự vẽ" aria-label="Mở chart Fireant">F</button>
        <div class="lite-tf-tabs" id="lite-chart-tf">
          <button class="lite-tf-btn" data-tf="15m">15m</button>
          <button class="lite-tf-btn" data-tf="1h">1h</button>
          <button class="lite-tf-btn on" data-tf="1D">D</button>
          <button class="lite-tf-btn" data-tf="1W">W</button>
          <button class="lite-tf-btn" data-tf="1M">M</button>
          <button class="lite-tf-info-btn" id="lite-trade-sidebar-btn" title="Thông tin giao dịch & Khối ngoại (Shift+3)" aria-label="Thông tin giao dịch & Khối ngoại (Shift+3)">i</button>
        </div>
        <div class="lite-indicators" id="lite-indicators">
          <div class="lite-ind-group" data-group="signalgrp">
            <input type="checkbox" class="lite-ind-master" value="signalgrp_on">
            <button type="button" class="lite-ind-group-btn" data-group-btn="signalgrp">Signal<span class="lite-ind-count" data-count="signalgrp"></span><span class="lite-ind-caret">▾</span></button>
            <div class="lite-ind-dropdown" data-dropdown="signalgrp">
              <label><input type="checkbox" value="signal">Buy-Signal</label>
              <label><input type="checkbox" value="volcolor">Volume-Signal</label>
              <label><input type="checkbox" value="bigprice">Giá phóng to</label>
            </div>
          </div>
          <div class="lite-ind-group" data-group="maema">
            <input type="checkbox" class="lite-ind-master" value="maema_on">
            <button type="button" class="lite-ind-group-btn" data-group-btn="maema">MA/EMA<span class="lite-ind-count" data-count="maema"></span><span class="lite-ind-caret">▾</span></button>
            <div class="lite-ind-dropdown" data-dropdown="maema" style="min-width:120px">
              <div class="lite-ind-dropdown-sub-title">MA</div>
              <label><input type="checkbox" value="ma10"><span class="lite-ind-label" data-ind="ma10" title="Bấm để đổi màu">MA10</span><input type="color" class="lite-ind-color" data-ind="ma10" value="#ff0000"></label>
              <label><input type="checkbox" value="ma20"><span class="lite-ind-label" data-ind="ma20" title="Bấm để đổi màu">MA20</span><input type="color" class="lite-ind-color" data-ind="ma20" value="#008000"></label>
              <label><input type="checkbox" value="ma30"><span class="lite-ind-label" data-ind="ma30" title="Bấm để đổi màu">MA30</span><input type="color" class="lite-ind-color" data-ind="ma30" value="#1a56db"></label>
              <label><input type="checkbox" value="ma50"><span class="lite-ind-label" data-ind="ma50" title="Bấm để đổi màu">MA50</span><input type="color" class="lite-ind-color" data-ind="ma50" value="#800080"></label>
              <label><input type="checkbox" value="ma100"><span class="lite-ind-label" data-ind="ma100" title="Bấm để đổi màu">MA100</span><input type="color" class="lite-ind-color" data-ind="ma100" value="#d97706"></label>
              <label><input type="checkbox" value="ma200"><span class="lite-ind-label" data-ind="ma200" title="Bấm để đổi màu">MA200</span><input type="color" class="lite-ind-color" data-ind="ma200" value="#9b6af1"></label>
              <div class="lite-ind-dropdown-sub-title">EMA</div>
              <label><input type="checkbox" value="ema10"><span class="lite-ind-label" data-ind="ema10" title="Bấm để đổi màu">EMA10</span><input type="color" class="lite-ind-color" data-ind="ema10" value="#ff0000"></label>
              <label><input type="checkbox" value="ema20"><span class="lite-ind-label" data-ind="ema20" title="Bấm để đổi màu">EMA20</span><input type="color" class="lite-ind-color" data-ind="ema20" value="#16a34a"></label>
              <label><input type="checkbox" value="ema30"><span class="lite-ind-label" data-ind="ema30" title="Bấm để đổi màu">EMA30</span><input type="color" class="lite-ind-color" data-ind="ema30" value="#0ea5e9"></label>
              <label><input type="checkbox" value="ema50"><span class="lite-ind-label" data-ind="ema50" title="Bấm để đổi màu">EMA50</span><input type="color" class="lite-ind-color" data-ind="ema50" value="#c026d3"></label>
              <label><input type="checkbox" value="ema100"><span class="lite-ind-label" data-ind="ema100" title="Bấm để đổi màu">EMA100</span><input type="color" class="lite-ind-color" data-ind="ema100" value="#eab308"></label>
              <label><input type="checkbox" value="ema200"><span class="lite-ind-label" data-ind="ema200" title="Bấm để đổi màu">EMA200</span><input type="color" class="lite-ind-color" data-ind="ema200" value="#78350f"></label>
            </div>
          </div>
          <div class="lite-ind-group" data-group="trend">
            <input type="checkbox" value="trend">
            <button type="button" class="lite-ind-group-btn" data-group-btn="trend">Trend<span class="lite-ind-caret">▾</span></button>
            <div class="lite-ind-dropdown" data-dropdown="trend">
              <div style="display:flex;gap:10px">
                <label style="display:flex;align-items:center;gap:4px;font-size:10px;cursor:pointer"><input type="radio" name="trend-mode" value="regular" checked>Regular</label>
                <label style="display:flex;align-items:center;gap:4px;font-size:10px;cursor:pointer"><input type="radio" name="trend-mode" value="smoothed">Smoothed</label>
              </div>
              <div style="display:flex;gap:10px;margin-top:6px;padding-top:6px;border-top:1px solid var(--border)">
                <label style="display:flex;align-items:center;gap:4px;font-size:10px">Tăng<input type="color" class="lite-ind-color lite-ind-color-visible" data-ind="trend-up" value="#64fa96"></label>
                <label style="display:flex;align-items:center;gap:4px;font-size:10px">Giảm<input type="color" class="lite-ind-color lite-ind-color-visible" data-ind="trend-down" value="#fa9696"></label>
              </div>
            </div>
          </div>
          <div class="lite-ind-group" data-group="compare"><input type="checkbox" value="compare">
            <button type="button" class="lite-ind-group-btn" data-group-btn="compare">SS<span class="lite-ind-caret">▾</span></button>
            <div class="lite-ind-dropdown" data-dropdown="compare" style="min-width:130px;gap:8px;padding:10px"><div style="display:flex;align-items:center;gap:6px"><span style="font-size:10px;color:var(--muted)">Mã:</span><input type="text" id="lite-compare-inp" value="VNINDEX" maxlength="10" style="width:75px;height:24px;box-sizing:border-box;text-transform:uppercase;padding:2px 6px;font-size:11px;font-weight:700;border:1px solid var(--border);border-radius:4px"></div><div style="display:flex;align-items:center;gap:6px"><span style="font-size:10px;color:var(--muted)">Màu:</span><input type="color" class="lite-ind-color lite-ind-color-visible" data-ind="compare" value="#f59b00" style="width:28px;height:22px;cursor:pointer"></div></div>
          </div>
          <label class="lite-ind-simple"><input type="checkbox" value="bb"><span class="lite-ind-label" data-ind="bb" title="Bấm để đổi màu">BB</span><input type="color" class="lite-ind-color" data-ind="bb" value="#9333ea"></label>
          <label class="lite-ind-simple"><input type="checkbox" value="rsi"><span class="lite-ind-label" data-ind="rsi" title="Bấm để đổi màu">RSI</span><input type="color" class="lite-ind-color" data-ind="rsi" value="#7c6ee6"></label>
          <label class="lite-ind-simple"><input type="checkbox" value="macd">MACD</label>
        </div>
        </div>
        <div class="lite-draw-toolbar" id="lite-draw-toolbar">
          <button class="lite-draw-btn on" data-tool="cursor" title="Con trỏ / chọn / di chuyển">▲</button>
          <button class="lite-draw-btn" data-tool="trendline" title="Đường kẻ chéo"><svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><line x1="2.5" y1="13.5" x2="13.5" y2="2.5"/></svg></button>
          <button class="lite-draw-btn" data-tool="hline" title="Đường kẻ ngang"><svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><line x1="2" y1="8" x2="14" y2="8"/></svg></button>
          <button class="lite-draw-btn" data-tool="vline" title="Đường kẻ dọc"><svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><line x1="8" y1="2" x2="8" y2="14"/></svg></button>
          <button class="lite-draw-btn" data-tool="rect" title="Hình chữ nhật"><svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"><rect x="2" y="3.5" width="12" height="9" rx="1"/></svg></button>
          <button class="lite-draw-btn" data-tool="channel" title="Kênh giá: click-click chọn 2 điểm, rồi rê chuột lên/xuống để tạo kênh, click để chốt"><svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><line x1="3" y1="14" x2="9" y2="2"/><line x1="7" y1="14" x2="13" y2="2"/></svg></button>
          <button class="lite-draw-btn" data-tool="arrow" title="Mũi tên: click-click chọn điểm đầu và điểm cuối"><svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><line x1="3" y1="13" x2="13" y2="3"/><polyline points="7.5,3 13,3 13,8.5"/></svg></button>
          <button class="lite-draw-btn" data-tool="zigzag" title="Zigzag: click nối tiếp từng điểm, double-click để kết thúc"><svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="1,13 5,4 8,11 11,3 15,8"/></svg></button>
          <button class="lite-draw-btn" data-tool="arc" title="Đường cong bán nguyệt: click-click chọn 2 điểm như đường thẳng, rồi rê chuột lên/xuống để uốn cong, click để chốt"><svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M1.5 12 A6.5 7.5 0 0 1 14.5 12"/></svg></button>
          <button class="lite-draw-btn" data-tool="position" title="Entry/Target/Stoploss">🎯</button>
          <button class="lite-draw-btn" data-tool="text" title="Text">Aa</button>
          <div class="lite-draw-sep"></div>
          <input type="color" id="lite-draw-color" class="lite-draw-color" value="#1a56db" title="Màu công cụ vẽ">
          <div class="lite-draw-sep"></div>
          <button class="lite-draw-btn" id="lite-draw-undo" title="Xóa nét vừa vẽ">↩</button>
          <button class="lite-draw-btn" id="lite-draw-clear" title="Xóa tất cả">🗑</button>
          <div class="lite-draw-sep"></div>
          <button class="lite-draw-btn" id="lite-fireant-widget" title="Mở Tin tức cho mã hiện tại" aria-label="Mở Tin tức cho mã hiện tại"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 9-9"/><path d="M12 3v9l6 3"/><path d="M21 3v5h-5"/></svg></button>
          <button type="button" class="lite-draw-btn" id="lite-kqkd-btn" title="Kết quả KD (Shift+4)" aria-label="Kết quả KD (Shift+4)"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M8 17v-3"/><path d="M12 17v-5"/><path d="M16 17v-2"/></svg></button>
          <div class="lite-alert-wrap" id="lite-alert-wrap">
            <button class="lite-draw-btn" id="lite-alert-btn" title="Cảnh báo giá">🔔<span class="lite-alert-badge" id="lite-alert-badge"></span></button>
            <div class="lite-alert-panel" id="lite-alert-panel">
              <div class="lite-alert-title"><span>CẢNH BÁO</span><span style="display:flex;gap:4px"><button class="lite-alert-mini" id="lite-alert-sound-notify" title="Bật âm thanh cảnh báo">🔕</button><button class="lite-alert-mini" id="lite-alert-desktop-notify" title="Bật thông báo desktop">🖥</button><button class="lite-alert-mini" id="lite-alert-seen" title="Đã xem">✓</button></span></div>
              <div class="lite-alert-grid">
                <div class="lite-alert-field">
                  <label>Mã</label>
                  <input id="lite-alert-symbol" maxlength="10" spellcheck="false">
                </div>
                <div class="lite-alert-field">
                  <label>Nguồn</label>
                  <select id="lite-alert-left-type">
                    <option value="price">Giá cổ phiếu</option>
                    <option value="ma">Đường trung bình</option>
                  </select>
                </div>
                <div class="lite-alert-field" id="lite-alert-left-kind-wrap">
                  <label>Loại nguồn</label>
                  <select id="lite-alert-left-kind"><option>MA</option><option>EMA</option></select>
                </div>
                <div class="lite-alert-field" id="lite-alert-left-period-wrap">
                  <label>Chu kỳ nguồn</label>
                  <select id="lite-alert-left-period"><option>10</option><option>20</option><option>30</option><option>50</option><option>100</option><option>200</option></select>
                </div>
                <div class="lite-alert-field">
                  <label>Điều kiện</label>
                  <select id="lite-alert-operator">
                    <option value="gte">&ge; (Tăng lên / Cắt lên)</option>
                    <option value="lte">&le; (Giảm về / Cắt xuống)</option>
                  </select>
                </div>
                <div class="lite-alert-field">
                  <label>Đối tượng</label>
                  <select id="lite-alert-right-type">
                    <option value="ma">Đường trung bình</option>
                    <option value="price" selected>Mức giá</option>
                  </select>
                </div>
                <div class="lite-alert-field" id="lite-alert-price-wrap">
                  <label>Mức giá</label>
                  <input id="lite-alert-price" type="number" step="0.01" min="0" placeholder="0.00">
                </div>
                <div class="lite-alert-field" id="lite-alert-right-kind-wrap">
                  <label>Loại đích</label>
                  <select id="lite-alert-right-kind"><option>MA</option><option>EMA</option></select>
                </div>
                <div class="lite-alert-field" id="lite-alert-right-period-wrap">
                  <label>Chu kỳ đích</label>
                  <select id="lite-alert-right-period"><option>10</option><option selected>20</option><option>30</option><option>50</option><option>100</option><option>200</option></select>
                </div>
                <div class="lite-alert-field full">
                  <label>Kênh báo</label>
                  <div class="lite-alert-checks">
                    <label class="lite-alert-check"><input type="checkbox" id="lite-alert-dashboard" checked>Dashboard</label>
                    <label class="lite-alert-check"><input type="checkbox" id="lite-alert-telegram">Telegram</label>
                  </div>
                </div>
                <div class="lite-alert-field full" id="lite-alert-chat-wrap">
                  <label>Telegram chat ID</label>
                  <input id="lite-alert-chat" placeholder="VD: 1207484510">
                </div>
                <div class="lite-alert-field full">
                  <label>Sau khi khớp</label>
                  <select id="lite-alert-after">
                    <option value="disable" selected>Tự tắt sau khi báo</option>
                    <option value="keep">Giữ cảnh báo</option>
                  </select>
                </div>
              </div>
              <div class="lite-alert-actions">
                <button class="lite-alert-action" id="lite-alert-test">Test Telegram</button>
                <button class="lite-alert-action primary" id="lite-alert-save">Lưu</button>
              </div>
              <div class="lite-alert-list" id="lite-alert-list"></div>
            </div>
          </div>
          <button class="lite-draw-btn" id="lite-chart-popout-align-btn" title="Vị trí Popout: Căn PHẢI (Bấm hoặc Shift+X để đổi)" aria-label="Đổi vị trí Popout (Shift+X)"><svg viewBox="0 0 14 14" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.15" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="2.5" width="9" height="9" rx="1.2"/><path d="M7 2.5h3.3a1.2 1.2 0 0 1 1.2 1.2v6.6a1.2 1.2 0 0 1-1.2 1.2H7z" fill="currentColor" stroke="none"/></svg></button>
          <button class="lite-draw-btn" id="lite-chart-popout-btn" title="Mở CHART trong cửa sổ riêng" aria-label="Mở CHART trong cửa sổ riêng">⧉</button>
          <button class="lite-draw-btn" id="lite-popout-split-btn" title="Chia đôi Chart + Dashboard (Shift+S · Chuột phải: chọn %)" aria-label="Chia đôi Chart + Dashboard (Shift+S)"><svg viewBox="0 0 14 14" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.15" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="2.5" width="9" height="9" rx="1.2"/><line x1="8" y1="2.5" x2="8" y2="11.5"/></svg></button>
          <button class="lite-draw-btn" id="lite-popout-dash-btn" title="Mở Dashboard in-frame (Shift+5)" aria-label="Mở Dashboard in-frame (Shift+5)"><svg viewBox="0 0 14 14" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.15" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="2.5" width="9" height="9" rx="1.2"/><line x1="7" y1="2.5" x2="7" y2="11.5"/><line x1="2.5" y1="7" x2="11.5" y2="7"/></svg></button>
        </div>
      </div>
      <span class="lite-chart-toggle-icon">▶</span>
    </div>
    <div class="lite-chart-frame" id="lite-chart-frame" tabindex="0">
      <button class="lite-draw-btn chart-copy-btn" id="lite-draw-copy" title="Sao chép ảnh chart vào clipboard" aria-label="Sao chép ảnh chart vào clipboard"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h3l1.6-2h8.8L18 7h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2Z"/><circle cx="12" cy="13" r="3.5"/></svg></button>
      <div class="lite-groups-sidebar" id="lite-groups-sidebar">
        <div class="lg-toolbar">
          <span class="lg-toolbar-title">NHÓM NGÀNH</span>
        </div>
        <div class="lite-groups-list" id="lite-groups-list"></div>
      </div>
      <span class="lite-chart-title" id="lite-chart-title">Đang tải...</span>
      <span class="lite-chart-signal" id="lite-chart-signal"></span>
      <span class="lite-chart-bigprice" id="lite-chart-bigprice" title="Giá phóng to + biến động/khối lượng (ước tính hết phiên)"></span><span class="lite-chart-compare-badge" id="lite-chart-compare-badge" style="display:none;position:absolute;right:80px;transform:translateX(50%);z-index:8;font-family:var(--font-mono);font-size:10px;font-weight:700;color:#fff;background:#f59b00;padding:1px 1px;pointer-events:none;white-space:nowrap;line-height:16px"></span>
      <div class="lite-rect-tooltip" id="lite-rect-tooltip"></div>
      <div class="lite-shape-bar" id="lite-shape-bar">
        <input type="color" id="lite-shape-color" class="lite-shape-color" title="Đổi màu hình vẽ">
        <input type="color" id="lite-shape-target-color" class="lite-shape-color" title="Đổi màu Target">
        <button id="lite-shape-target2" class="lite-shape-del" title="Bật/tắt Target 2">T2</button>
        <select id="lite-shape-font-size" class="lite-shape-select" title="Cỡ chữ">
          <option value="10">10</option>
          <option value="11">11</option>
          <option value="12">12</option>
          <option value="13">13</option>
          <option value="14">14</option>
          <option value="16">16</option>
          <option value="18">18</option>
          <option value="20">20</option>
          <option value="24">24</option>
          <option value="28">28</option>
        </select>
        <select id="lite-shape-font-family" class="lite-shape-select" title="Font chữ">
          <option value="mono">Mono</option>
          <option value="sans">Sans</option>
          <option value="serif">Serif</option>
        </select>
        <input type="color" id="lite-shape-bg-color" class="lite-shape-color" title="Màu nền chữ">
        <button id="lite-shape-bg-clear" class="lite-shape-del" title="Bỏ màu nền">⊘</button>
        <button id="lite-shape-edit" class="lite-shape-del" title="Sửa nội dung">✎</button>
        <button id="lite-shape-dash" class="lite-shape-del" title="Chuyển nét liền / nét đứt">┈</button>
        <button id="lite-shape-pct" class="lite-shape-del" title="Bật/tắt hiển thị % ngay trên hộp (mặc định tắt)">%</button>
        <select id="lite-shape-arrow-width" class="lite-shape-select" title="Độ dày mũi tên">
          <option value="1">Mỏng</option>
          <option value="2">Vừa</option>
          <option value="3">Đậm</option>
          <option value="4">Rất đậm</option>
          <option value="6">Siêu đậm</option>
        </select>
        <button id="lite-shape-arrow-style" class="lite-shape-del" title="Chuyển mũi tên thường / mũi tên vệt (đuôi nhọn, thân phình to, đầu nhọn)">◭</button>
        <button id="lite-shape-zigzag-fill" class="lite-shape-del" title="Bật/tắt dải màu tô nền ZigZag (tắt = chỉ còn đường lên xuống)">▥</button>
        <button id="lite-shape-delete" class="lite-shape-del" title="Xóa hình này">✕</button>
      </div>
      <textarea class="lite-text-input" id="lite-text-input" spellcheck="false" rows="1"></textarea>
      <input class="lite-chart-search" id="lite-chart-search" maxlength="10" spellcheck="false" autocomplete="off" lang="en" autocapitalize="characters" autocorrect="off" inputmode="text" translate="no">
      <div id="lite-chart"></div>
      <canvas class="lite-draw-canvas" id="lite-draw-canvas"></canvas>
      <div id="lite-rsi-chart"></div>
      <div class="lite-macd-resizer" id="lite-macd-resizer"></div>
      <div id="lite-macd-chart"><button class="lite-draw-btn macd-expand-btn" id="lite-macd-expand-btn" title="Phóng to / Thu nhỏ MACD" aria-label="Phóng to / Thu nhỏ MACD">⛶</button></div>
      <iframe id="lite-vietstock-iframe" class="lite-vietstock-iframe" src="about:blank" title="Vietstock chart"></iframe>
      <iframe id="lite-fireant-iframe" class="lite-fireant-iframe" src="about:blank" title="Fireant chart" allowfullscreen></iframe>
      <div class="lite-xhair-v" id="lite-xhair-v"></div>
      <div class="lite-xhair-h" id="lite-xhair-h"></div>
      <div class="lite-xhair-price" id="lite-xhair-price"></div>
      <div class="lite-xhair-time" id="lite-xhair-time"></div>
      <div class="lite-chart-empty" id="lite-chart-empty">Đang tải chart...</div>
      <div class="lite-trade-sidebar" id="lite-trade-sidebar">
        <div class="ts-hdr"><div class="ts-hdr-row"><div class="ts-name-wrap"><span class="ts-name" id="ts-name">---</span></div><span class="ts-price" id="ts-price">---</span></div><div class="ts-hdr-row"><span class="ts-sub" id="ts-sub">---</span><span class="ts-chg" id="ts-chg">---</span></div></div>
        <div class="ts-tabs" id="ts-tabs"><button type="button" class="ts-tab on" data-ts-tab="trade">GIAO DỊCH</button><button type="button" class="ts-tab" data-ts-tab="news">TIN TỨC</button></div>
        <div id="ts-pane-trade">
        <div class="ts-sec"><div class="ts-sec-title">THÔNG TIN CHUNG</div><div class="ts-row"><span>Mở cửa:</span><b id="ts-open">—</b></div><div class="ts-row"><span>Tham chiếu:</span><b id="ts-ref" class="ts-yellow">—</b></div><div class="ts-row"><span>Cao / Thấp:</span><span><b id="ts-high">—</b> / <b id="ts-low">—</b></span></div><div class="ts-row"><span>Trần / Sàn:</span><span><b id="ts-ceil" class="ts-purple">—</b> / <b id="ts-floor" class="ts-cyan">—</b></span></div><div class="ts-row"><span>Khối lượng:</span><span id="ts-vol-pct">—</span></div><div class="ts-row"><span>Giá trị:</span><span id="ts-val-str" style="font-size:10px">—</span></div></div>
        <div class="ts-sec"><div class="ts-sec-title">BƯỚC GIÁ</div><table class="ts-tbl"><thead><tr><th>KL Mua</th><th>Giá Mua</th><th>Giá Bán</th><th>KL Bán</th></tr></thead><tbody id="ts-depth-body"></tbody></table></div>
        <div class="ts-sec"><div class="ts-sec-title">KHỚP CHỦ ĐỘNG</div><div class="ts-row"><span>Tổng KL:</span><b id="ts-vol-total">—</b></div><div class="ts-bar"><div class="ts-bar-bu" id="ts-bar-bu" style="width:50%"></div><div class="ts-bar-sd" id="ts-bar-sd" style="width:50%"></div></div><div class="ts-row ts-split"><span class="ts-green">Mua: <b id="ts-vol-bu">—</b></span><span class="ts-red">Bán: <b id="ts-vol-sd">—</b></span></div></div>
        <div class="ts-sec"><div class="ts-sec-title">KHỐI NGOẠI</div><div class="ts-row ts-split"><span>Mua: <b id="ts-f-buy" class="ts-green">—</b></span><span>Bán: <b id="ts-f-sell" class="ts-red">—</b></span><span>Ròng: <b id="ts-f-net">—</b></span></div><div class="ts-chart-wrap"><svg id="ts-f-chart" viewBox="0 0 250 70" class="ts-f-svg"></svg><div class="ts-f-tip" id="ts-f-tip"></div></div></div>
        <div class="ts-sec" id="ts-sec-fund"><div class="ts-sec-title">CƠ BẢN</div><div class="ts-fund-grid"><div class="ts-fund-cell"><span>P/E:</span><b id="ts-f-pe">—</b></div><div class="ts-fund-cell"><span>P/B:</span><b id="ts-f-pb">—</b></div><div class="ts-fund-cell"><span>ROA:</span><b id="ts-f-roa">—</b></div><div class="ts-fund-cell"><span>ROE:</span><b id="ts-f-roe">—</b></div><div class="ts-fund-cell"><span>EPS:</span><b id="ts-f-eps">—</b></div><div class="ts-fund-cell"><span>Beta:</span><b id="ts-f-beta">—</b></div><div class="ts-fund-cell"><span>Float:</span><b id="ts-f-ff">—</b></div><div class="ts-fund-cell"><span>SH NN:</span><b id="ts-f-fo">—</b></div><div class="ts-fund-cell"><span>Vốn hóa:</span><b id="ts-f-cap">—</b></div><div class="ts-fund-cell"><span>Biên LNR:</span><b id="ts-f-nm">—</b></div></div></div><div class="ts-sec" id="ts-sec-kqkd"><div class="ts-sec-title" id="ts-kqkd-toggle" style="cursor:pointer;display:flex;justify-content:space-between;align-items:center;user-select:none"><span>KẾT QUẢ KD</span><span id="ts-kqkd-arrow" style="font-size:10px;color:var(--muted)">▶</span></div><div id="ts-kqkd-body" style="display:none"></div></div><div class="ts-sec" id="ts-sec-bl"><div class="ts-sec-title" id="ts-bl-toggle" style="cursor:pointer;display:flex;justify-content:space-between;align-items:center;user-select:none"><span>LĨNH VỰC KD</span><span id="ts-bl-arrow" style="font-size:10px;color:var(--muted)">▶</span></div><div id="ts-bl-body" style="display:none;margin-top:4px;padding:4px 6px;background:rgba(255,255,255,0.03);border-radius:4px;font-size:11px;line-height:1.45;color:var(--text);max-height:320px;overflow-y:auto;white-space:pre-line;text-align:justify;scrollbar-width:thin"></div></div>
        </div>
        <div id="ts-pane-news" style="display:none"><div class="ts-news-bar"><button type="button" class="ts-news-mode on" id="ts-news-btn-sym">Theo mã</button><button type="button" class="ts-news-mode" id="ts-news-btn-mkt">Thị trường</button><button type="button" class="ts-news-ref" id="ts-news-refresh" title="Tải lại tin tức">↻</button></div><div class="ts-news-cats" id="ts-news-cats"><button type="button" class="ts-news-cat on" data-cat="all">Tất cả</button><button type="button" class="ts-news-cat" data-cat="earnings">KQKD</button><button type="button" class="ts-news-cat" data-cat="dividends">Cổ tức</button><button type="button" class="ts-news-cat" data-cat="macro">Vĩ mô</button></div><div id="ts-news-list"><div class="ts-news-empty">Chọn tab để tải tin...</div></div></div>
      </div>
    </div>
  </div>

  <!-- MARKET (Fireant / Mrk Health / Treemap — gộp 1 thẻ, chuyển nội dung bằng tab) -->
  <div class="panel tri-panel" id="tri-panel">
    <div class="panel-hdr tri-hdr" id="tri-hdr">
      <span class="panel-title">MARKET</span>
      <div class="tri-tabs" id="tri-tabs">
        <span class="tri-tab on" data-tab="health">Mrk Health</span>
        <span class="tri-tab" data-tab="treemap">Treemap</span>
      </div>
      <span class="tri-toggle" id="tri-toggle">▶</span>
    </div>
    <div class="tri-body" id="tri-body">
      <div class="tri-content on" id="tri-content-health">
        <button class="lite-draw-btn health-copy-btn" id="health-copy-btn" title="Sao chép ảnh Mrk Health vào clipboard" aria-label="Sao chép ảnh Mrk Health vào clipboard"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h3l1.6-2h8.8L18 7h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2Z"/><circle cx="12" cy="13" r="3.5"/></svg></button>

        <div class="health-body" id="health-body">
          <div class="health-layout">
            <div class="health-chartbox">
              <div class="health-period-tabs" id="health-period-tabs">
                <button type="button" class="health-period-tab on" data-days="60">60p</button>
                <button type="button" class="health-period-tab" data-days="120">120p</button>
              </div>
              <label class="health-vni-toggle" id="health-vni-toggle" title="Hiện/ẩn đường VNINDEX để đối chiếu">
                <input type="checkbox" id="health-vni-checkbox">
                <span class="health-vni-swatch"></span>VNINDEX
              </label>
              <svg class="health-svg" id="health-svg" viewBox="0 0 900 360" preserveAspectRatio="none"></svg>
            </div>
            <div class="health-side">
              <div class="health-score-card">
                <div class="health-score-top">
                  <div>
                    <div class="health-label" id="health-label">--</div>
                    <div class="health-meta" id="health-date">--</div>
                  </div>
                  <div class="health-score" id="health-score">--</div>
                </div>
                <div class="health-tags" id="health-tags"></div>
              </div>
              <div class="health-analysis" id="health-analysis">
                <div class="health-analysis-title">Nhận định</div>
                <div class="health-empty">Đang tải dữ liệu Mrk Health...</div>
              </div>
            </div>
          </div>
        </div>
        <div class="mkt-split-panel">
          <div class="mkt-panel mkt-liquidity">
            <div class="mkt-panel-hdr">
              <span class="mkt-panel-title">THANH KHOẢN</span>
              <span class="mkt-status" id="mkt-liq-status">Đang tải...</span>
            </div>
            <div class="mkt-chart-area" style="position:relative">
              <svg class="mkt-svg" id="mkt-liq-svg" preserveAspectRatio="none"></svg>
              <div class="mkt-liq-legend">
                <span><span class="mkt-dot" style="border-color:#4a75f0"></span>Hôm qua</span>
                <span><span class="mkt-dot" style="border-color:#f59b00"></span>Hôm nay</span>
              </div>
              <div class="mkt-liq-xaxis"><span>09:00</span><span>11:30</span><span>14:45</span></div>
            </div>
          </div>
          <div class="mkt-panel mkt-impact">
            <div class="mkt-panel-hdr">
              <span class="mkt-panel-title">TÁC ĐỘNG</span>
              <span class="mkt-status" id="mkt-imp-status">Đang tải...</span>
            </div>
            <div class="mkt-chart-container" id="mkt-imp-container"></div>
          </div>
        </div>
        <div class="mkt-split-panel">
        <div class="mkt-panel" id="mkt-valuation-panel">
          <div class="mkt-panel-hdr">
            <span class="mkt-panel-title">ĐỊNH GIÁ</span>
            <span class="mkt-status" id="mkt-valuation-status">Đang tải...</span>
          </div>
          <div class="mkt-controls">
            <div class="mkt-tabs" id="mkt-valuation-tabs">
              <span class="mkt-tab on" data-metric="pe">P/E</span>
              <span class="mkt-tab" data-metric="pb">P/B</span>
            </div>
            <label class="mkt-period">Chu kỳ
              <select id="mkt-valuation-period">
                <option value="90">3 tháng</option>
                <option value="180">6 tháng</option>
                <option value="365" selected>1 năm</option>
                <option value="1095">3 năm</option>
                <option value="1825">5 năm</option>
              </select>
            </label>
          </div>
          <div class="mkt-chart-area">
            <svg class="mkt-svg" id="mkt-valuation-svg" preserveAspectRatio="none"></svg>
          </div>
          <div class="mkt-legend">
            <span class="mkt-legend-item"><span class="mkt-swatch" style="background:#9b55ff"></span>VNINDEX</span>
            <span class="mkt-legend-item"><span class="mkt-swatch" id="mkt-valuation-metric-swatch" style="background:#f59b00"></span><span id="mkt-valuation-metric-legend">P/E</span></span>
          </div>
          <div class="mkt-error" id="mkt-valuation-error"></div>
        </div>
        <div class="mkt-panel" id="mkt-allocation-panel">
          <div class="mkt-panel-hdr">
            <span class="mkt-panel-title">PHÂN BỔ</span>
            <span class="mkt-status" id="mkt-allocation-status">Đang tải...</span>
          </div>
          <div class="mkt-controls">
            <label class="mkt-period" style="margin-left:auto">Chu kỳ
              <select id="mkt-allocation-period">
                <option value="90">3 tháng</option>
                <option value="180">6 tháng</option>
                <option value="365" selected>1 năm</option>
                <option value="1095">3 năm</option>
                <option value="1825">5 năm</option>
              </select>
            </label>
          </div>
          <div class="mkt-chart-area">
            <svg class="mkt-svg" id="mkt-allocation-svg" preserveAspectRatio="none"></svg>
          </div>
          <div class="mkt-legend">
            <span class="mkt-legend-item"><span class="mkt-swatch" style="background:#9b55ff"></span>VNINDEX</span>
            <span class="mkt-legend-item"><span class="mkt-swatch" style="background:#0e9f6e"></span>Trên MA50</span>
            <span class="mkt-legend-item"><span class="mkt-swatch" style="background:#f59b00"></span>Trên MA200</span>
          </div>
          <div class="mkt-error" id="mkt-allocation-error"></div>
        </div>
        </div>
        <div class="mkt-split-panel">
        <div class="mkt-panel" id="mkt-foreign-panel">
          <div class="mkt-panel-hdr">
            <span class="mkt-panel-title">Khối ngoại</span>
            <span class="mkt-status" id="mkt-foreign-status">Đang tải...</span>
          </div>
          <div class="mkt-chart-area">
            <svg class="mkt-svg" id="mkt-foreign-svg" preserveAspectRatio="none"></svg>
          </div>
          <div class="mkt-error" id="mkt-foreign-error"></div>
        </div>
        <div class="mkt-panel" id="mkt-proprietary-panel">
          <div class="mkt-panel-hdr">
            <span class="mkt-panel-title">Tự doanh</span>
            <span class="mkt-status" id="mkt-proprietary-status">Đang tải...</span>
          </div>
          <div class="mkt-chart-area">
            <svg class="mkt-svg" id="mkt-proprietary-svg" preserveAspectRatio="none"></svg>
          </div>
          <div class="mkt-error" id="mkt-proprietary-error"></div>
        </div>
        </div>
        </div>
      <div class="tri-content" id="tri-content-treemap">
        <button class="lite-draw-btn treemap-copy-btn" id="treemap-copy-btn" title="Sao chép ảnh Treemap vào clipboard" aria-label="Sao chép ảnh Treemap vào clipboard"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h3l1.6-2h8.8L18 7h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2Z"/><circle cx="12" cy="13" r="3.5"/></svg></button>
        <div class="treemap-wrap" id="treemap-wrap"><svg class="treemap-svg" id="treemap-svg" viewBox="0 0 1600 900" preserveAspectRatio="xMidYMid meet"></svg></div>
      </div>
    </div>
  </div>
</div>

<!-- TRADE JOURNAL -->
<div class="journal-overlay" id="journal-overlay">
  <div class="journal-box">
    <iframe class="journal-frame" id="journal-frame" src="about:blank"></iframe>
  </div>
</div>

<div class="alert-toast-wrap" id="alert-toast-wrap"></div>

<footer id="footer-txt" style="display:none;"></footer>

<!-- POPUP -->
<div class="overlay" id="overlay">
  <button id="mob-close-float" aria-label="Đóng">✕</button>
  <div class="pbox" id="pbox" tabindex="-1">
    <!-- Desktop header (ẩn trên mobile qua CSS) -->
    <div class="phdr" id="popup-phdr">
      <div class="phdr-left">
        <span class="ptitle" id="ptitle">Chart</span>
        <div class="popup-search-wrap">
          <span class="s-icon">🔍</span>
          <input class="popup-search-input" id="popup-search" type="text" placeholder="Tìm" maxlength="10" autocomplete="off" spellcheck="false">
        </div>
      </div>
      <div class="phdr-center">
        <div class="ctabs" id="popup-ctabs">
          <button class="ctab on" data-tab="chart"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" style="vertical-align:-2px;margin-right:4px"><line x1="7" y1="2" x2="7" y2="6" stroke="#64748b" stroke-width="2"/><rect x="4.5" y="6" width="5" height="11" rx="1" fill="#94a3b8" stroke="#475569" stroke-width="0.8"/><line x1="7" y1="17" x2="7" y2="22" stroke="#64748b" stroke-width="2"/><line x1="16" y1="5" x2="16" y2="9" stroke="#64748b" stroke-width="2"/><rect x="13.5" y="9" width="5" height="7" rx="1" fill="#cbd5e1" stroke="#64748b" stroke-width="1"/><line x1="16" y1="16" x2="16" y2="20" stroke="#64748b" stroke-width="2"/></svg>Chart</button>
          <button class="ctab" data-tab="vnd-cs">⚖️ Cơ bản</button>
          <button class="ctab" data-tab="vnd-sum"><span style="filter:grayscale(1) brightness(1.25);display:inline-block;font-size:0.9em;vertical-align:-0.5px;margin-right:4px">🏆</span>Tổng quan</button>
          <button class="ctab" data-tab="news"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px" aria-hidden="true"><path d="M4 22h16a2 2 0 0 0 2-2V4a2 2 0 0 0-2-2H8a2 2 0 0 0-2 2v16a2 2 0 0 1-2 2Zm0 0a2 2 0 0 1-2-2v-9c0-1.1.9-2 2-2h2"/><path d="M18 14h-8"/><path d="M15 18h-5"/><path d="M10 6h8v4h-8V6Z"/></svg>Tin tức</button>
          <button class="ctab" data-tab="kqkd"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M8 17v-3"/><path d="M12 17v-5"/><path d="M16 17v-2"/></svg>Kết quả KD</button>
        </div>
      </div>
      <div class="phdr-right">
        <button class="closebtn" id="popup-close-btn">✕</button>
      </div>
    </div>

    <!-- Mobile portrait header — Row 1: tên + search -->
    <div class="mob-hdr-row1" id="mob-hdr-row1" style="display:none">
      <span class="mob-sym-title" id="mob-ptitle">Chart</span>
      <div class="mob-search-wrap">
        <span class="s-icon">🔍</span>
        <input class="mob-search-input" id="mob-search" type="text" placeholder="Tìm" maxlength="10" autocomplete="off" spellcheck="false">
      </div>
    </div>

    <!-- Mobile portrait header — Row 2: tabs cuộn -->
    <div class="mob-tab-row" id="mob-tab-row" style="display:none">
      <button class="mob-tab-btn on" data-tab="chart"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" style="vertical-align:-2px;margin-right:4px"><line x1="7" y1="2" x2="7" y2="6" stroke="#64748b" stroke-width="2"/><rect x="4.5" y="6" width="5" height="11" rx="1" fill="#94a3b8" stroke="#475569" stroke-width="0.8"/><line x1="7" y1="17" x2="7" y2="22" stroke="#64748b" stroke-width="2"/><line x1="16" y1="5" x2="16" y2="9" stroke="#64748b" stroke-width="2"/><rect x="13.5" y="9" width="5" height="7" rx="1" fill="#cbd5e1" stroke="#64748b" stroke-width="1"/><line x1="16" y1="16" x2="16" y2="20" stroke="#64748b" stroke-width="2"/></svg>Chart</button>
      <button class="mob-tab-btn" data-tab="vnd-cs">⚖️ Cơ bản</button>
      <button class="mob-tab-btn" data-tab="vnd-sum"><span style="filter:grayscale(1) brightness(1.25);display:inline-block;font-size:0.9em;vertical-align:-0.5px;margin-right:4px">🏆</span>Tổng quan</button>
      <button class="mob-tab-btn" data-tab="news"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px" aria-hidden="true"><path d="M4 22h16a2 2 0 0 0 2-2V4a2 2 0 0 0-2-2H8a2 2 0 0 0-2 2v16a2 2 0 0 1-2 2Zm0 0a2 2 0 0 1-2-2v-9c0-1.1.9-2 2-2h2"/><path d="M18 14h-8"/><path d="M15 18h-5"/><path d="M10 6h8v4h-8V6Z"/></svg>Tin tức</button>
      <button class="mob-tab-btn" data-tab="kqkd"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M8 17v-3"/><path d="M12 17v-5"/><path d="M16 17v-2"/></svg>Kết quả KD</button>
    </div>

    <!-- Mobile landscape header — 1 hàng -->
    <div class="mob-hdr-landscape" id="mob-hdr-landscape">
      <span class="mob-land-sym" id="mob-land-sym">Chart</span>
      <div class="mob-land-search-wrap">
        <span class="s-icon">🔍</span>
        <input class="mob-land-search" id="mob-land-search" type="text" placeholder="Tìm" maxlength="10" autocomplete="off" spellcheck="false">
      </div>
      <div class="mob-land-tabs" id="mob-land-tabs">
        <button class="mob-land-tab on" data-tab="chart"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" style="vertical-align:-2px;margin-right:4px"><line x1="7" y1="2" x2="7" y2="6" stroke="#64748b" stroke-width="2"/><rect x="4.5" y="6" width="5" height="11" rx="1" fill="#94a3b8" stroke="#475569" stroke-width="0.8"/><line x1="7" y1="17" x2="7" y2="22" stroke="#64748b" stroke-width="2"/><line x1="16" y1="5" x2="16" y2="9" stroke="#64748b" stroke-width="2"/><rect x="13.5" y="9" width="5" height="7" rx="1" fill="#cbd5e1" stroke="#64748b" stroke-width="1"/><line x1="16" y1="16" x2="16" y2="20" stroke="#64748b" stroke-width="2"/></svg>Chart</button>
        <button class="mob-land-tab" data-tab="vnd-cs">⚖️ Cơ bản</button>
        <button class="mob-land-tab" data-tab="vnd-sum"><span style="filter:grayscale(1) brightness(1.25);display:inline-block;font-size:0.9em;vertical-align:-0.5px;margin-right:4px">🏆</span>Tổng quan</button>
        <button class="mob-land-tab" data-tab="news"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px" aria-hidden="true"><path d="M4 22h16a2 2 0 0 0 2-2V4a2 2 0 0 0-2-2H8a2 2 0 0 0-2 2v16a2 2 0 0 1-2 2Zm0 0a2 2 0 0 1-2-2v-9c0-1.1.9-2 2-2h2"/><path d="M18 14h-8"/><path d="M15 18h-5"/><path d="M10 6h8v4h-8V6Z"/></svg>Tin tức</button>
        <button class="mob-land-tab" data-tab="kqkd"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:4px" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M8 17v-3"/><path d="M12 17v-5"/><path d="M16 17v-2"/></svg>Kết quả KD</button>
      </div>
      <!-- X vuông cố định phải -->
      <button class="mob-land-close" id="mob-land-close">✕</button>
    </div>

    <div class="pbody">
      <div class="tpanel on" id="panel-chart"><iframe id="iframe-chart" src="about:blank" allowfullscreen></iframe></div>
      <div class="tpanel" id="panel-vnd-cs"><iframe id="iframe-vnd-cs" src="about:blank" allowfullscreen></iframe></div>
      <div class="tpanel" id="panel-vnd-sum"><iframe id="iframe-vnd-sum" src="about:blank" allowfullscreen></iframe></div>
      <div class="tpanel" id="panel-news"></div>
      <div class="tpanel" id="panel-kqkd"><div class="ts-nhdr" style="justify-content:space-between;flex-shrink:0"><span class="ts-nttl" id="pop-kttl">Kết quả KD</span><div id="pop-kctl" class="ts-kbar" style="margin:0"></div></div><div id="pop-kpop" class="ts-kpop"></div></div>
    </div>
  </div>
</div>

<div class="ts-nmod" id="ts-nmod"><div class="ts-nbox"><div class="ts-nhdr"><span class="ts-nttl" id="ts-nttl">Tin tức</span><button type="button" class="ts-nbtn" id="ts-nreader" title="Chuyển chế độ đọc gọn không quảng cáo">Đọc gọn</button><a class="ts-nbtn" id="ts-nopen" href="#" target="_blank" rel="noopener noreferrer">Mở web ↗</a><button type="button" class="ts-nbtn" id="ts-nclose">✕</button></div><iframe class="ts-nfrm" id="ts-nfrm" src="about:blank"></iframe></div></div><div class="ts-nmod" id="ts-kmod"><div class="ts-nbox"><div class="ts-nhdr"><span class="ts-nttl" id="ts-kttl">Kết quả KD</span><div id="ts-kctl" class="ts-kbar" style="margin:0"></div><button type="button" class="ts-nbtn" id="ts-kclose">✕</button></div><div id="ts-kpop" class="ts-kpop"></div></div></div>
<div id="edge-swipe-zone"></div>

<!-- defer: file đã preload song song ở <head>, defer chỉ để khỏi chặn parse HTML tại dòng này.
     Script defer luôn chạy đúng thứ tự khai báo nên window.LightweightCharts vẫn sẵn sàng trước
     khi dashboard-main.js cần dùng — hành vi không đổi, chỉ bớt chặn parse. -->
<script defer src="/static/lightweight-charts.min.js"></script>
<script defer src="/dashboard-main.js"></script>
</body>
</html>
"""

# JS chính, tách khỏi DASHBOARD_HTML và serve qua route /dashboard-main.js: HTML
# nhẹ hơn, tải JS song song thay vì đợi hết HTML, tận dụng được hook gzip. Hành
# vi thực thi và nội dung JS giữ nguyên 100% — chỉ đổi cách gửi tới trình duyệt.
DASHBOARD_MAIN_JS = r"""
'use strict';
// DOM CACHE
const $=id=>document.getElementById(id);
const DOM={
  clock:$('clock'),hdrSoundBtn:$('hdr-sound-btn'),hdrDesktopNotifyBtn:$('hdr-desktop-notify-btn'),sigMeta:$('sig-meta'),sigList:$('sig-list'),
  signalHeader:$('signal-header'),momentumBox:$('momentum-box'),momentumList:$('momentum-list'),strengthList:$('strength-list'),
  hmapStatus:$('hmap-status'),hmapTs:$('hmap-ts'),hmapGrid:$('hmap-grid'),hmapSearch:$('hmap-search'),
  hmapPanel:$('hmap-panel'),hmapToggle:$('hmap-toggle'),
  triPanel:$('tri-panel'),triHdr:$('tri-hdr'),triTabs:$('tri-tabs'),
  healthVniCheckbox:$('health-vni-checkbox'),healthVniToggle:$('health-vni-toggle'),healthPeriodTabs:$('health-period-tabs'),
  healthSvg:$('health-svg'),healthScore:$('health-score'),healthLabel:$('health-label'),
  healthDate:$('health-date'),healthTags:$('health-tags'),
  healthAnalysis:$('health-analysis'),
  treemapWrap:$('treemap-wrap'),treemapSvg:$('treemap-svg'),treemapCopyBtn:$('treemap-copy-btn'),
  liteChartPanel:$('lite-chart-panel'),liteChartToggle:$('lite-chart-toggle'),
  liteChartTitleLabel:$('lite-chart-title-label'),
  liteFavBtn:$('lite-fav-btn'),
  liteVietstockToggleBtn:$('lite-vietstock-toggle-btn'),liteVietstockIframe:$('lite-vietstock-iframe'),
  liteFireantToggleBtn:$('lite-fireant-toggle-btn'),liteFireantIframe:$('lite-fireant-iframe'),
  liteChart:$('lite-chart'),
  liteChartFrame:$('lite-chart-frame'),liteChartSearch:$('lite-chart-search'),
  liteRsiChart:$('lite-rsi-chart'),liteMacdChart:$('lite-macd-chart'),liteMacdExpandBtn:$('lite-macd-expand-btn'),
  liteMacdResizer:$('lite-macd-resizer'),liteChartInput:$('lite-chart-input'),
  liteChartTf:$('lite-chart-tf'),liteIndicators:$('lite-indicators'),
  liteChartTitle:$('lite-chart-title'),liteChartEmpty:$('lite-chart-empty'),
  liteChartSignal:$('lite-chart-signal'),
  liteChartBigPrice:$('lite-chart-bigprice'),liteCompareBadge:$('lite-chart-compare-badge'),
  liteRectTooltip:$('lite-rect-tooltip'),
  liteXhairV:$('lite-xhair-v'),liteXhairH:$('lite-xhair-h'),liteXhairPrice:$('lite-xhair-price'),liteXhairTime:$('lite-xhair-time'),
  liteDrawToolbar:$('lite-draw-toolbar'),liteDrawCanvas:$('lite-draw-canvas'),
  liteDrawUndo:$('lite-draw-undo'),liteDrawClear:$('lite-draw-clear'),
  liteDrawColor:$('lite-draw-color'),
  liteShapeBar:$('lite-shape-bar'),liteShapeColor:$('lite-shape-color'),liteShapeDelete:$('lite-shape-delete'),
  liteShapeTargetColor:$('lite-shape-target-color'),liteShapeFontSize:$('lite-shape-font-size'),
  liteShapeTarget2:$('lite-shape-target2'),
  liteShapeFontFamily:$('lite-shape-font-family'),liteShapeBgColor:$('lite-shape-bg-color'),
  liteShapeBgClear:$('lite-shape-bg-clear'),liteShapeEdit:$('lite-shape-edit'),
  liteTextInput:$('lite-text-input'),
  liteShapeDash:$('lite-shape-dash'),liteDrawCopy:$('lite-draw-copy'),
  liteShapePct:$('lite-shape-pct'),
  liteFireantBtn:$('lite-fireant-widget'),
  liteShapeArrowStyle:$('lite-shape-arrow-style'),liteShapeZigzagFill:$('lite-shape-zigzag-fill'),
  liteShapeArrowWidth:$('lite-shape-arrow-width'),
  liteAlertWrap:$('lite-alert-wrap'),liteAlertBtn:$('lite-alert-btn'),liteAlertBadge:$('lite-alert-badge'),
  liteAlertSoundNotify:$('lite-alert-sound-notify'),liteAlertDesktopNotify:$('lite-alert-desktop-notify'),
  liteAlertPanel:$('lite-alert-panel'),liteAlertSymbol:$('lite-alert-symbol'),
  liteAlertLeftType:$('lite-alert-left-type'),liteAlertLeftKind:$('lite-alert-left-kind'),
  liteAlertLeftPeriod:$('lite-alert-left-period'),liteAlertLeftKindWrap:$('lite-alert-left-kind-wrap'),
  liteAlertLeftPeriodWrap:$('lite-alert-left-period-wrap'),liteAlertOperator:$('lite-alert-operator'),
  liteAlertRightType:$('lite-alert-right-type'),liteAlertPrice:$('lite-alert-price'),
  liteAlertPriceWrap:$('lite-alert-price-wrap'),liteAlertRightKind:$('lite-alert-right-kind'),
  liteAlertRightPeriod:$('lite-alert-right-period'),liteAlertRightKindWrap:$('lite-alert-right-kind-wrap'),
  liteAlertRightPeriodWrap:$('lite-alert-right-period-wrap'),liteAlertDashboard:$('lite-alert-dashboard'),
  liteAlertTelegram:$('lite-alert-telegram'),liteAlertChat:$('lite-alert-chat'),
  liteAlertChatWrap:$('lite-alert-chat-wrap'),liteAlertAfter:$('lite-alert-after'),
  liteAlertSave:$('lite-alert-save'),liteAlertTest:$('lite-alert-test'),
  liteAlertSeen:$('lite-alert-seen'),liteAlertList:$('lite-alert-list'),alertToastWrap:$('alert-toast-wrap'),
  healthCopyBtn:$('health-copy-btn'),
  journalOverlay:$('journal-overlay'),journalFrame:$('journal-frame'),
  overlay:$('overlay'),pbox:$('pbox'),
  ptitle:$('ptitle'),popupSearch:$('popup-search'),popupCtabs:$('popup-ctabs'),
  mobHdrRow1:$('mob-hdr-row1'),mobPtitle:$('mob-ptitle'),mobSearch:$('mob-search'),
  mobTabRow:$('mob-tab-row'),
  mobHdrLand:$('mob-hdr-landscape'),mobLandSym:$('mob-land-sym'),
  mobLandSearch:$('mob-land-search'),mobLandTabs:$('mob-land-tabs'),
  edgeZone:$('edge-swipe-zone'),mobClose:$('mob-close-float'),
  footer:$('footer-txt'),
  lgToggleBtn:$('lite-groups-toggle-btn'),lgSidebar:$('lite-groups-sidebar'),
  lgList:$('lite-groups-list'),
  tsToggleBtn:$('lite-trade-sidebar-btn'),tsSidebar:$('lite-trade-sidebar'),
};
const IS_MOBILE=()=>window.innerWidth<=768||(window.innerHeight<=550&&window.innerWidth>window.innerHeight);
const IS_LANDSCAPE=()=>window.innerWidth>window.innerHeight;
const IS_STANDALONE_PWA=()=>window.navigator.standalone===true||(window.matchMedia&&window.matchMedia('(display-mode: standalone)').matches);
const TABS_ALL=['chart','vnd-cs','vnd-sum','news','kqkd'];
const IFRAME_LAZY={
  'chart':    s=>`/?chartPopout=1&embedded=1&sym=${encodeURIComponent(s)}`,
  'vnd-cs':   s=>`https://dstock.vndirect.com.vn/tong-quan/${s}/diem-nhan-co-ban-popup?theme=light`,
  'vnd-sum':  s=>`https://dstock.vndirect.com.vn/tong-quan/${s}?theme=light`,
};
const BADGE_MAP={
  'BREAKOUT':'b-BREAKOUT',
  'PK-PIVOT':'b-POCKET',
  'PRE-BREAK':'b-PREBREAK',
  'BT-BREAK':'b-BBREAKP',
  'BOT-FISH':'b-BFISH',
  'MA-CROSS':'b-MACROSS',
  'PK-BREAK':'b-BREAKOUT'
};
const SIGNAL_LABEL_MAP={
  'BREAKOUT':'BREAKOUT',
  'PK-PIVOT':'PK-PIVOT',
  'PK-BREAK':'PK-BREAK',
  'BT-BREAK':'BT-BREAK',
  'BOT-FISH':'BOT-FISH',
  'MA-CROSS':'MA-CROSS',
  'PRE-BREAK':'PRE-BREAK'
};
const signalLabel=s=>SIGNAL_LABEL_MAP[s]||s;
function rsClass(rs){
  const v=Number(rs);
  if(!Number.isFinite(v))return'';
  if(v>90)return'rs-90';
  if(v>80)return'rs-80';
  if(v>50)return'rs-50';
  return'rs-low';
}
function rsBadge(rs){
  const v=Number(rs);
  if(!Number.isFinite(v))return'<span class="rs-slot"></span>';
  return `<span class="rs-badge ${rsClass(v)}">${Math.round(v)}</span>`;
}
function pctCellForSym(sym,fallbackPct=null){
  const entry=(window._lastHmapData||{})[String(sym||'').toUpperCase()];
  const raw=entry&&typeof entry.pct==='number'?entry.pct:fallbackPct;
  const v=Number(raw);
  if(!Number.isFinite(v))return{txt:'—',color:'#6b7280'};
  return{txt:(v>=0?'+':'')+v.toFixed(1)+'%',color:v>=0?'#0e9f6e':'#e02424'};
}
let _sigTodayMap=new Map();
window._sigTodayMap=_sigTodayMap;
let _momentumTodayMap=new Map();
let _strengthTodayMap=new Map();
let _attentTodayMap=new Map();
let _breakvolTodayMap=new Map();
let _lastStrengthRows=[];
let _liteRsScore=null;
let SIG_TTL=__SIGNAL_TTL_SEC__,HMAP_TTL=__HEATMAP_LIVE_TTL_SEC__,HEALTH_TTL=__MARKET_HEALTH_TTL_SEC__;
let _sym='',_tab='chart';
const FOLLOW_KEY='dashboard_follow_symbols';
const FOLLOW_ON_KEY='dashboard_follow_on';
let FOLLOW=loadFollowSymbols();
let FOLLOW_ON=localStorage.getItem(FOLLOW_ON_KEY)!=='0';
const ALERT_CLIENT_KEY='dashboard_alert_client_id';
const ALERT_CHAT_KEY='dashboard_alert_telegram_chat_id';
const ALERT_POLL_SEC=10;
let _alertRules=[],_alertEvents=[],_alertShownIds=new Set(),_editingAlertRuleId=null;
function getAlertClientId(){
  let id=_liteLSGet(ALERT_CLIENT_KEY,'');
  if(!id){
    id=(window.crypto&&window.crypto.randomUUID)?window.crypto.randomUUID():('client-'+Date.now().toString(36)+'-'+Math.random().toString(36).slice(2));
    _liteLSSet(ALERT_CLIENT_KEY,id);
  }
  return id;
}
function loadFollowSymbols(){
  try{return JSON.parse(localStorage.getItem(FOLLOW_KEY)||'[]').filter(Boolean).map(s=>String(s).toUpperCase());}
  catch(e){return [];}
}
function parseFollowSymbols(raw){
  return [...new Set(String(raw||'').toUpperCase().split(/[^A-Z0-9]+/).map(s=>s.trim()).filter(s=>s.length>=2))];
}
function saveFollowSymbols(syms){
  FOLLOW=syms;
  localStorage.setItem(FOLLOW_KEY,JSON.stringify(FOLLOW));
  localStorage.setItem(FOLLOW_ON_KEY,FOLLOW_ON?'1':'0');
  const btn=$('hmap-follow-btn');if(btn){btn.classList.toggle('on',FOLLOW.length>0&&FOLLOW_ON);btn.title=FOLLOW.length?`${FOLLOW_ON?'ON':'OFF'}: ${FOLLOW.join(', ')}`:'Nhập danh sách mã follow';}
}
function editFollowSymbols(){
  const raw=prompt('Nhập mã FOLLOW, cách nhau bằng dấu phẩy:',FOLLOW.join(', '));
  if(raw===null)return false;
  FOLLOW_ON=true;
  saveFollowSymbols(parseFollowSymbols(raw));
  if(typeof _lgSyncFollowIntoFavorites==='function')_lgSyncFollowIntoFavorites();
  DOM.hmapGrid.innerHTML='';
  renderHeatmap(window._lastHmapData||{});
  return true;
}
let _isChartPanelOpen=false;
const LITE_IND_KEY='dashboard_lite_indicators';
const LITE_IND_COLOR_KEY='dashboard_lite_ind_colors';
const LITE_TREND_MODE_KEY='dashboard_lite_trend_mode';
const LITE_LAST_SYMBOL_KEY='dashboard_lite_last_symbol';
function loadLiteTrendMode(){
  let mode='regular';
  try{mode=localStorage.getItem(LITE_TREND_MODE_KEY)||'regular';}catch(e){}
  document.querySelectorAll('input[name="trend-mode"]').forEach(r=>{r.checked=(r.value===mode);});
}
function saveLiteTrendMode(){
  const mode=_liteTrendMode();
  try{localStorage.setItem(LITE_TREND_MODE_KEY,mode);}catch(e){}
}
function _liteTrendMode(){
  const el=document.querySelector('input[name="trend-mode"]:checked');
  return el?el.value:'regular';
}
function _liteLSGet(key,fallback){
  try{return localStorage.getItem(key)||fallback;}catch(e){return fallback;}
}
function _liteLSSet(key,val){
  try{localStorage.setItem(key,val);}catch(e){}
}
const LITE_MA_PERIODS=[10,20,30,50,100,200];
const LITE_EMA_PERIODS=[10,20,30,50,100,200];
const LITE_MA_DEFAULT_COLORS=['#ff0000','#008000','#1a56db','#800080','#d97706','#9b6af1'];
const LITE_EMA_DEFAULT_COLORS=['#ff0000','#16a34a','#0ea5e9','#c026d3','#eab308','#78350f'];
const LITE_RSI_PERIOD=14;
const LITE_RSI_DEFAULT_COLOR='#7c6ee6';
const LITE_CANDLE_UP_COLOR='#26a69a', LITE_CANDLE_DOWN_COLOR='#ef5350';
const LITE_IND_DEFAULT_COLORS={bb:'#9333ea',rsi:LITE_RSI_DEFAULT_COLOR,'trend-up':'#64fa96','trend-down':'#fa9696',compare:'#f59b00'};
LITE_MA_PERIODS.forEach((p,idx)=>{LITE_IND_DEFAULT_COLORS['ma'+p]=LITE_MA_DEFAULT_COLORS[idx];});
LITE_EMA_PERIODS.forEach((p,idx)=>{LITE_IND_DEFAULT_COLORS['ema'+p]=LITE_EMA_DEFAULT_COLORS[idx];});
let _liteIndColors={...LITE_IND_DEFAULT_COLORS};
function loadLiteIndColors(){
  let stored={};
  try{stored=JSON.parse(localStorage.getItem(LITE_IND_COLOR_KEY)||'{}')||{};}catch(e){stored={};}
  _liteIndColors={...LITE_IND_DEFAULT_COLORS,...stored};
  DOM.liteIndicators?.querySelectorAll('.lite-ind-color').forEach(inp=>{
    if(_liteIndColors[inp.dataset.ind])inp.value=_liteIndColors[inp.dataset.ind];
  });
}
function saveLiteIndColors(){
  _liteLSSet(LITE_IND_COLOR_KEY,JSON.stringify(_liteIndColors));
}
function bindLiteIndColorPickers(){
  DOM.liteIndicators?.querySelectorAll('.lite-ind-label').forEach(span=>{
    span.addEventListener('click',e=>{
      e.preventDefault();e.stopPropagation();
      // Tra theo <label> cha trực tiếp — dropdown có thể bị portal ra <body> (mobile portrait).
      const inp=span.closest('label')?.querySelector(`.lite-ind-color[data-ind="${span.dataset.ind}"]`);
      if(inp)inp.click();
    });
  });
  DOM.liteIndicators?.querySelectorAll('.lite-ind-color').forEach(inp=>{
    inp.addEventListener('input',()=>{
      _liteIndColors[inp.dataset.ind]=inp.value;
      saveLiteIndColors();
      renderLiteIndicators();
      if(inp.dataset.ind==='compare'){if(_liteCompareSeries)_liteCompareSeries.applyOptions({color:inp.value});_liteUpdateCompareBadge();}
    });
  });
  const cInp=$('lite-compare-inp');if(cInp)cInp.value=_liteCompareSym;
  cInp?.addEventListener('change',e=>{const c=(e.target.value.trim()||'VNINDEX').toUpperCase();e.target.value=c;_liteCompareSym=c;_liteLSSet('dashboard_lite_compare_sym',c);if(_liteChecked('compare'))_liteLoadCompareSeries();});
  cInp?.addEventListener('keydown',e=>{if(e.key==='Enter')e.target.blur();});
}
function updateLiteIndGroupCounts(){
  DOM.liteIndicators?.querySelectorAll('.lite-ind-group').forEach(grp=>{
    const key=grp.dataset.group;
    // Tra qua document, không grp.querySelectorAll — dropdown group có thể bị portal ra <body>.
    const dd=document.querySelector(`.lite-ind-dropdown[data-dropdown="${key}"]`);
    const n=dd?dd.querySelectorAll('input[type="checkbox"]:checked').length:0;
    const badge=grp.querySelector(`.lite-ind-count[data-count="${key}"]`);
    if(badge){badge.textContent=n||'';badge.classList.toggle('on',n>0);}
  });
}
function closeAllLiteIndDropdowns(except){
  DOM.liteIndicators?.querySelectorAll('.lite-ind-group.open').forEach(g=>{
    if(g!==except){
      g.classList.remove('open');
      syncLiteIndDropdownPortal(g,false);
    }
  });
}
function _liteUseIndDropdownPortal(){
  return window.matchMedia('(max-width:768px) and (orientation:portrait)').matches;
}
function _litePositionIndDropdown(btn,dd){
  /* Neo dropdown ngay dưới nút vừa bấm, tự tính top/left theo viewport (thay vì
     để CSS lo) vì dd đã bị portal ra <body>. Dùng visualViewport khi có để lấy
     đúng vùng nhìn thấy lúc bàn phím ảo che một phần màn hình. */
  const margin=8; // khoảng cách tối thiểu giữ tới mép vùng nhìn thấy
  const vv=window.visualViewport;
  const voX=vv?vv.offsetLeft:0, voY=vv?vv.offsetTop:0;
  const vw=vv?vv.width:window.innerWidth, vh=vv?vv.height:window.innerHeight;
  const r=btn.getBoundingClientRect();
  const dw=dd.offsetWidth, dh=dd.offsetHeight;
  // Canh trái theo mép trái của nút, kẹp lại để dropdown không tràn ra ngoài 2 mép màn hình.
  let left=Math.min(Math.max(r.left,voX+margin),voX+vw-dw-margin);
  // Mặc định bung xuống dưới nút, không đủ chỗ thì bung lên trên, thiếu cả 2 thì kẹp trong vùng nhìn thấy.
  let top;
  if(r.bottom+dh+margin<=voY+vh)top=r.bottom+4;
  else if(r.top-dh-4>=voY+margin)top=r.top-dh-4;
  else top=Math.max(voY+margin,voY+vh-dh-margin);
  dd.style.left=left+'px';
  dd.style.top=top+'px';
}
function _liteRepositionOpenDropdown(){
  // Gọi lại khi toolbar cuộn/resize/bàn phím ảo đóng-mở lúc dropdown đang mở trên mobile (đã portal ra <body>).
  const grp=DOM.liteIndicators?.querySelector('.lite-ind-group.open');
  if(!grp)return;
  const dd=document.querySelector(`.lite-ind-dropdown[data-dropdown="${grp.dataset.group}"]`);
  const btn=grp.querySelector('.lite-ind-group-btn');
  if(dd&&btn&&dd.parentElement===document.body)_litePositionIndDropdown(btn,dd);
}
function syncLiteIndDropdownPortal(grp,open){
  /* Portrait mobile: dropdown chỉ báo dùng position:fixed nhưng là con của .lite-chart-toolbar
     (có -webkit-overflow-scrolling:touch) — quirk WebKit khiến container cuộn này tự thành
     "khung chứa" mới cho fixed bên trong, dropdown bị kẹt không hiện ra. Xử lý: khi MỞ, chuyển
     dropdown ra làm con trực tiếp <body> rồi neo theo vị trí nút; khi ĐÓNG, trả về chỗ cũ +
     xoá top/left inline. Desktop/landscape (>768px) không cần portal (vẫn absolute thường).
     3 lưu ý từng gây lỗi: (1) dùng document.querySelector theo data-dropdown, không dùng
     grp.querySelector — vì sau khi portal ra <body>, dropdown không còn là con của grp nữa;
     (2) rule CSS ẩn/hiện dựa vào .lite-ind-group.open không còn hiệu lực khi đã portal, phải tự
     set display:flex qua inline style; (3) phải set display:flex TRƯỚC khi đo offsetWidth/Height
     trong _litePositionIndDropdown, nếu không kích thước đo được sẽ luôn là 0. */
  const key=grp.dataset.group;
  const dd=document.querySelector(`.lite-ind-dropdown[data-dropdown="${key}"]`);
  if(!dd)return;
  if(!_liteUseIndDropdownPortal()){
    if(dd.parentElement===document.body){
      dd.style.display='';
      dd.style.visibility='';
      dd.style.left='';
      dd.style.top='';
      grp.appendChild(dd);
    }
    return;
  }
  if(open){
    if(dd.parentElement!==document.body)document.body.appendChild(dd);
    dd.style.visibility='hidden';
    dd.style.display='flex';
    const btn=grp.querySelector('.lite-ind-group-btn');
    if(btn){
      _litePositionIndDropdown(btn,dd);
      requestAnimationFrame(()=>{
        if(grp.classList.contains('open')&&dd.parentElement===document.body){
          _litePositionIndDropdown(btn,dd);
        }
      });
    }
    dd.style.visibility='';
  }else if(dd.parentElement===document.body){
    dd.style.display='';
    dd.style.visibility='';
    dd.style.left='';
    dd.style.top='';
    grp.appendChild(dd);
  }
}
function bindLiteIndGroupDropdowns(){
  DOM.liteIndicators?.querySelectorAll('.lite-ind-group-btn').forEach(btn=>{
    btn.addEventListener('click',e=>{
      e.preventDefault();e.stopPropagation();
      const grp=btn.closest('.lite-ind-group');
      if(!grp)return;
      const willOpen=!grp.classList.contains('open');
      closeAllLiteIndDropdowns();
      grp.classList.toggle('open',willOpen);
      syncLiteIndDropdownPortal(grp,willOpen);
    });
  });
  DOM.liteIndicators?.querySelectorAll('.lite-ind-dropdown').forEach(dd=>{
    dd.addEventListener('click',e=>e.stopPropagation());
  });
  document.addEventListener('click',()=>closeAllLiteIndDropdowns());
  window.addEventListener('orientationchange',()=>closeAllLiteIndDropdowns());
  // Đăng ký lắng nghe cuộn/resize duy nhất 1 lần — hàm tự kiểm tra dropdown nào đang mở.
  document.querySelector('.lite-chart-top-row')?.addEventListener('scroll',_liteRepositionOpenDropdown,{passive:true});
  window.addEventListener('resize',_liteRepositionOpenDropdown);
  window.visualViewport?.addEventListener('resize',_liteRepositionOpenDropdown);
  updateLiteIndGroupCounts();
}
function _liteHexToRgba(hex,alpha,fallbackRgb='147,51,234'){
  const m=/^#?([a-f\d]{2})([a-f\d]{2})([a-f\d]{2})$/i.exec(hex||'');
  if(!m)return `rgba(${fallbackRgb},${alpha})`;
  const r=parseInt(m[1],16),g=parseInt(m[2],16),b=parseInt(m[3],16);
  return `rgba(${r},${g},${b},${alpha})`;
}
function _litePaneIsActive(chart){
  if(chart===_liteChart)return true;
  if(chart===_liteRsiChart)return _liteChecked('rsi')&&DOM.liteRsiChart?.style.display!=='none';
  if(chart===_liteMacdChart)return _liteChecked('macd')&&DOM.liteMacdChart?.style.display!=='none';
  return false;
}
function _liteSubpaneCharts(){
  return [_liteChart,_liteRsiChart,_liteMacdChart].filter(chart=>chart&&_litePaneIsActive(chart));
}
function _liteGetVisibleLogicalRange(){
  const range=_liteChart&&_liteChart.timeScale&&_liteChart.timeScale().getVisibleLogicalRange();
  return range&&Number.isFinite(range.from)&&Number.isFinite(range.to)?range:null;
}
function _liteApplyVisibleLogicalRange(range){
  if(!range||!Number.isFinite(range.from)||!Number.isFinite(range.to))return false;
  _liteSyncing=true;
  _liteSubpaneCharts().forEach(chart=>{
    try{chart.timeScale().setVisibleLogicalRange(range);}catch(e){}
  });
  _liteSyncing=false;
  return true;
}
function _liteSyncVisibleRangeFrom(source,range){
  if(_liteSyncing||!range||!_litePaneIsActive(source))return;
  _liteSyncing=true;
  _liteSubpaneCharts().forEach(chart=>{
    if(chart!==source){
      try{chart.timeScale().setVisibleLogicalRange(range);}catch(e){}
    }
  });
  _liteSyncing=false;
}
let _liteChart=null,_liteRsiChart=null,_liteMacdChart=null,_liteCandle=null,_liteVolume=null,_liteRsiCrosshairSeries=null,_liteMacdCrosshairSeries=null,_liteSymbol=_liteLSGet(LITE_LAST_SYMBOL_KEY,'VNINDEX');
const _chartSyncChannel=typeof BroadcastChannel!=='undefined'?new BroadcastChannel('chart_popout_sync'):null;
let _liteMainWhite=null,_liteRsiWhite=null,_liteMacdWhite=null,_liteBBFillData=null,_liteTrendFillData=null,_liteMoveXhair=null,_liteHideXhair=null;
// Mũi tên báo mua tự vẽ canvas (không dùng setMarkers()) vì setMarkers() làm trục giá autoScale lại mỗi lần bật/tắt, gây co giãn chart.
let _liteBuyArrowData=null; // {color} | null — CHỈ giữ màu; time/price của nến LUÔN đọc live từ _liteData
// Vị trí mũi tên tính lại tại thời điểm vẽ (không lưu cứng) để luôn khớp nến mới nhất khi auto-refresh chèn nến mới vào giữa.
let _liteTf='1D',_liteResizeBound=false,_liteSyncing=false,_litePointerInside=false,_liteHoverBar=null,_liteCompareSeries=null,_liteCompareSym=_liteLSGet('dashboard_lite_compare_sym','VNINDEX'),_liteCompareData=[];
let _liteMacdSoloHeight=176,_liteMacdExpanded=false;
let _liteData=[],_liteVolumeData=[],_liteIndicatorSeries=[],_liteDataByTime=new Map(),_liteSessionRange=null,_liteUserInteractedZoom=false;
const LITE_RIGHT_OFFSET=22,LITE_HIST_SCALE=2.1;
// Lazy load lịch sử: khi user kéo trái đến đầu dữ liệu, tự động fetch thêm bar cũ hơn.
let _liteHasMore=true;         // còn lịch sử cũ phía trước chưa load (server báo)
let _liteLoadingMore=false;    // đang fetch lazy-load, tránh gọi chồng
let _liteOldestDate=null;      // date của bar đầu tiên đang có ('YYYY-MM-DD')
let _liteChartLoading=false,_liteLazyDebounce=null;   // đang load chart lần đầu — block _liteFetchMoreHistory
// Cấu hình chung rightPriceScale (borderColor, minimumWidth) dùng cho cả 3 chart; chỉ scaleMargins/autoScale khác nhau nên để riêng.
const LITE_PRICE_SCALE_BASE={borderColor:'#dde3ee',minimumWidth:70};
// Resize khung 3 chart theo clientWidth/Height — dùng chung cho resize listener và _liteRelayoutViewport().
function _liteApplyChartSizes(){
  const vr=_liteData.length&&_liteChart?.timeScale().getVisibleLogicalRange();let chg=false;
  [[_liteChart,DOM.liteChart],[_liteRsiChart,DOM.liteRsiChart],[_liteMacdChart,DOM.liteMacdChart]].forEach(([c,el])=>{
    if(!c||!el)return;const w=el.clientWidth,h=el.clientHeight;
    if(el._cw===w&&el._ch===h)return;if(!chg){chg=true;_liteSyncing=true;}
    el._cw=w;el._ch=h;c.applyOptions({width:w,height:h});
  });
  if(chg){_liteSyncing=false;if(vr)_liteApplyVisibleLogicalRange(vr);}
}
function initLiteChart(){
  if(_liteChart||!DOM.liteChart||!window.LightweightCharts)return;if(!window.__liteM){window.__liteM=1;const _m=CanvasRenderingContext2D.prototype.measureText;CanvasRenderingContext2D.prototype.measureText=function(t){return(typeof t==='string'&&/^[-+]?[\d,]+\.\d{2}$/.test(t))?_m.call(this,t.replace(/\d/g,'0')):_m.call(this,t);};}
  const chartOpts={
    layout:{background:{type:'solid',color:'#fff'},textColor:'#111827'},
    grid:{vertLines:{color:'#eef2f7'},horzLines:{color:'#eef2f7'}},
    timeScale:{borderColor:'#dde3ee',rightOffset:LITE_RIGHT_OFFSET,shiftVisibleRangeOnNewBar:false,timeVisible:true},
    crosshair:{
      mode:LightweightCharts.CrosshairMode.Normal,
      vertLine:{visible:false,labelVisible:false},
      horzLine:{visible:false,labelVisible:false}
    }
  };
  _liteChart=LightweightCharts.createChart(DOM.liteChart,{
    ...chartOpts,width:DOM.liteChart.clientWidth,height:DOM.liteChart.clientHeight,
    rightPriceScale:{...LITE_PRICE_SCALE_BASE,scaleMargins:{top:.12,bottom:.22}},
    handleScale:{axisPressedMouseMove:{time:true,price:true}}
  });
  _liteRsiChart=LightweightCharts.createChart(DOM.liteRsiChart,{
    ...chartOpts,width:DOM.liteRsiChart.clientWidth,height:DOM.liteRsiChart.clientHeight,
    layout:{background:{type:'solid',color:'rgba(255,255,255,0)'},textColor:'#111827'},
    rightPriceScale:{...LITE_PRICE_SCALE_BASE,scaleMargins:{top:.04,bottom:.06}},
    handleScale:{axisPressedMouseMove:{time:false,price:true}}
  });
  _liteMacdChart=LightweightCharts.createChart(DOM.liteMacdChart,{
    ...chartOpts,width:DOM.liteMacdChart.clientWidth,height:DOM.liteMacdChart.clientHeight,
    rightPriceScale:{...LITE_PRICE_SCALE_BASE,scaleMargins:{top:.07,bottom:.10}},
    handleScale:{axisPressedMouseMove:{time:false,price:true}}
  });  _liteCandle=_liteChart.addCandlestickSeries({
    upColor:LITE_CANDLE_UP_COLOR,downColor:LITE_CANDLE_DOWN_COLOR,borderUpColor:LITE_CANDLE_UP_COLOR,
    borderDownColor:LITE_CANDLE_DOWN_COLOR,wickUpColor:LITE_CANDLE_UP_COLOR,wickDownColor:LITE_CANDLE_DOWN_COLOR
  });
  _liteVolume=_liteChart.addHistogramSeries({
    priceFormat:{type:'volume'},priceScaleId:'',lastValueVisible:false,priceLineVisible:false
  });
  _liteVolume.priceScale().applyOptions({scaleMargins:{top:.78,bottom:.007}});
  _liteMainWhite=_liteChart.addLineSeries({lineVisible:false,lastValueVisible:false,priceLineVisible:false,crosshairMarkerVisible:false});
  _liteRsiWhite=_liteRsiChart.addLineSeries({lineVisible:false,lastValueVisible:false,priceLineVisible:false,crosshairMarkerVisible:false});
  _liteMacdWhite=_liteMacdChart.addLineSeries({lineVisible:false,lastValueVisible:false,priceLineVisible:false,crosshairMarkerVisible:false});
  _liteChart.timeScale().subscribeVisibleLogicalRangeChange(range=>{
    redrawLiteDrawings();
    _liteSyncVisibleRangeFrom(_liteChart,range);
    if(_liteUserInteractedZoom&&!_liteChartLoading&&!_liteSyncing&&!_liteLoadingMore&&_liteData.length>0&&range&&Number.isFinite(range.from)&&Number.isFinite(range.to)){
      const last=_liteData.length-1,span=range.to-range.from;
      if(span>5&&span<2000)_liteSessionRange={span,offsetRight:range.to-last};
    }
    if(range&&Number.isFinite(range.from)&&range.from<=50&&_liteHasMore&&!_liteLoadingMore&&!_liteChartLoading){
      clearTimeout(_liteLazyDebounce);
      _liteLazyDebounce=setTimeout(_liteFetchMoreHistory,80);
    }
  });
  _liteRsiChart.timeScale().subscribeVisibleLogicalRangeChange(range=>{
    _liteSyncVisibleRangeFrom(_liteRsiChart,range);
  });
  _liteMacdChart.timeScale().subscribeVisibleLogicalRangeChange(range=>{
    _liteSyncVisibleRangeFrom(_liteMacdChart,range);
  });
  // Crosshair hợp nhất (1 dọc+1 ngang) cho 2 panel: mỗi panel báo toạ độ cục bộ + offsetTop.
  _liteHideXhair=function(){
    _liteHoverBar=null;if(DOM.liteXhairV)DOM.liteXhairV.style.display='none';
    if(DOM.liteXhairH)DOM.liteXhairH.style.display='none';
    if(DOM.liteXhairPrice)DOM.liteXhairPrice.style.display='none';
    if(DOM.liteXhairTime)DOM.liteXhairTime.style.display='none';
  };
  _liteMoveXhair=function(x,y,priceTxt,timeTxt){
    const pW=(_liteChart&&_liteChart.paneSize?_liteChart.paneSize().width:0)||(DOM.liteChart?DOM.liteChart.clientWidth-((_liteChart&&_liteChart.priceScale&&_liteChart.priceScale('right').width())||70):0);if(pW&&(x<0||x>pW)){_liteHideXhair();return;}
    const bEl=(DOM.liteMacdChart&&DOM.liteMacdChart.style.display!=='none')?DOM.liteMacdChart:((DOM.liteRsiChart&&DOM.liteRsiChart.style.display!=='none')?DOM.liteRsiChart:DOM.liteChart), bChart=(bEl===DOM.liteMacdChart)?_liteMacdChart:((bEl===DOM.liteRsiChart)?_liteRsiChart:_liteChart);
    const bY=(bEl?bEl.offsetTop:0)+((bChart&&bChart.paneSize)?bChart.paneSize().height:(bEl?bEl.clientHeight-26:0));
    if(DOM.liteXhairV){DOM.liteXhairV.style.left=x+'px';if(bY)DOM.liteXhairV.style.height=bY+'px';DOM.liteXhairV.style.display='block';}
    if(DOM.liteXhairH){DOM.liteXhairH.style.top=y+'px';if(pW)DOM.liteXhairH.style.width=pW+'px';DOM.liteXhairH.style.display='block';}
    if(DOM.liteXhairPrice){
      if(!window._liteMCtx){window._liteMCtx=document.createElement('canvas').getContext('2d');window._liteMCtx.font="12px -apple-system, BlinkMacSystemFont, 'Trebuchet MS', Roboto, Ubuntu, sans-serif";}
      if(priceTxt){const l=priceTxt.length; if(window._xhL!==l){window._xhL=l; window._xhW=(Math.ceil(window._liteMCtx.measureText(priceTxt.replace(/\d/g,'0')).width)+16)+'px';} DOM.liteXhairPrice.style.width=window._xhW;}
      if(pW)DOM.liteXhairPrice.style.left=pW+'px';DOM.liteXhairPrice.style.top=y+'px';DOM.liteXhairPrice.textContent=priceTxt;DOM.liteXhairPrice.style.display=priceTxt?'block':'none';}
    if(DOM.liteXhairTime){
      DOM.liteXhairTime.style.left=x+'px';if(bY)DOM.liteXhairTime.style.top=(bY+1)+'px';DOM.liteXhairTime.textContent=timeTxt;DOM.liteXhairTime.style.display=timeTxt?'block':'none';
    }
  }
  function _liteCrosshairPriceTxt(series,localY){
    const price=series&&series.coordinateToPrice&&series.coordinateToPrice(localY);
    return Number.isFinite(price)?fmtLiteNum(price):'';
  }
  function _liteHandleCrosshairMove(param,domEl,priceSeries,isMain){
    if(isMain){
      const key=param&&param.time?liteTimeKey(param.time):'';
      const bar=key?_liteDataByTime.get(key):null;
      if(bar){_liteHoverBar=bar;updateLiteTitle(bar);updateLiteBigPrice(bar);}else{_liteHoverBar=null;updateLiteTitle(_liteData[_liteData.length-1]);updateLiteBigPrice(_liteData[_liteData.length-1]);}
      if(!param||!param.point){_liteHideXhair();return;}
      const x=param.point.x,y=(domEl.offsetTop||0)+param.point.y;
      const priceTxt=_liteCrosshairPriceTxt(priceSeries,param.point.y);
      const timeTxt=key?fmtLiteDate(key):'';
      _liteMoveXhair(x,y,priceTxt,timeTxt);
      return;
    }
    if(!param||!param.point){_liteHideXhair();return;}
    const key=param.time?liteTimeKey(param.time):'';
    const bar=key?_liteDataByTime.get(key):null;
    if(bar){_liteHoverBar=bar;updateLiteTitle(bar);updateLiteBigPrice(bar);}
    const x=param.point.x,y=(domEl.offsetTop||0)+param.point.y;
    const priceTxt=_liteCrosshairPriceTxt(priceSeries,param.point.y);
    const timeTxt=key?fmtLiteDate(key):'';
    _liteMoveXhair(x,y,priceTxt,timeTxt);
  }
  _liteChart.subscribeCrosshairMove(param=>_liteHandleCrosshairMove(param,DOM.liteChart,_liteCandle,true));
  _liteMacdChart.subscribeCrosshairMove(param=>_liteHandleCrosshairMove(param,DOM.liteMacdChart,_liteMacdCrosshairSeries,false));
  _liteRsiChart.subscribeCrosshairMove(param=>_liteHandleCrosshairMove(param,DOM.liteRsiChart,_liteRsiCrosshairSeries,false));
  if(!_liteResizeBound){
    _liteResizeBound=true;
    // Dùng requestAnimationFrame thay cho setTimeout 150ms để Chart dãn nở siêu mượt 60 FPS theo tay kéo.
    let _liteResizeRaf=null;
    window.addEventListener('resize',()=>{
      if(_liteResizeRaf) cancelAnimationFrame(_liteResizeRaf);
      _liteResizeRaf=requestAnimationFrame(()=>{
        // Popout cần _liteRelayoutViewport() (không chỉ resize canvas) để tính lại pane layout
        // khi kéo cạnh cửa sổ; trên mobile còn là lưới an toàn cho 'orientationchange'.
        if(_isChartPopoutWindow)_liteRelayoutViewport();
        else _liteApplyChartSizes();
        resizeLiteDrawCanvas();redrawLiteDrawings();
      });
    });
    // Vẽ lại canvas khi có nội dung cần vẽ và panel đang hiển thị.
    // Dùng document.hidden + offsetParent check để không tốn CPU khi tab ẩn hoặc panel thu gọn.
    let _liteDrawLoopActive=true;
    const _liteDrawLoop=()=>{
      if(!_liteDrawLoopActive)return;
      if(!document.hidden&&!_liteChartLoading&&_liteDrawCtx&&DOM.liteChartFrame&&DOM.liteChartFrame.offsetParent!==null
         &&(_liteDrawings.length||_liteDrawActive||_liteLinePending||_liteChannelPending||_liteArcPending||_liteZigzagPending||_liteBBFillData||_liteTrendFillData||_liteBuyArrowData||(_liteHistorySignals&&_liteHistorySignals.length))){
        redrawLiteDrawings();
      }
      requestAnimationFrame(_liteDrawLoop);
    };
    requestAnimationFrame(_liteDrawLoop);
    document.addEventListener('visibilitychange',()=>{
      if(!document.hidden&&_liteDrawLoopActive)requestAnimationFrame(_liteDrawLoop);
    });
  }
}
// Cache checkbox theo value: querySelector CSS selector bị gọi hàng chục-hàng trăm lần/giây
// trong lúc kéo/zoom chart (mỗi lần đổi visible range đều gọi lại _litePaneIsActive→_liteChecked)
// và trong renderLiteIndicators/quiet-refresh — tra Map là O(1), rẻ hơn nhiều so với CSS attribute
// selector match lại toàn DOM mỗi lần. Checkbox là phần tử tĩnh (không tạo/huỷ động), kể cả khi bị
// "portal" ra <body> ở mobile portrait (xem syncLiteIndDropdownPortal) vẫn là CÙNG 1 node — chỉ đổi
// cha, không đổi định danh — nên cache theo tham chiếu phần tử vẫn đúng sau khi bị portal.
let _liteCheckedMap=null;
function _liteChecked(name){
  if(!_liteCheckedMap){
    _liteCheckedMap=new Map();
    _liteAllIndCheckboxes().forEach(cb=>{if(!_liteCheckedMap.has(cb.value))_liteCheckedMap.set(cb.value,cb);});
  }
  let cb=_liteCheckedMap.get(name);
  if(!cb){
    cb=document.querySelector(`input[value="${name}"]`);
    if(cb)_liteCheckedMap.set(name,cb);
  }
  return !!(cb&&cb.checked);
}
function _liteAllIndCheckboxes(){
  return document.querySelectorAll('#lite-indicators input[type="checkbox"], .lite-ind-dropdown input[type="checkbox"]');
}
function loadLiteIndicatorPrefs(){
  let prefs={};
  try{prefs=JSON.parse(localStorage.getItem(LITE_IND_KEY)||'{}')||{};}catch(e){prefs={};}
  const DEFAULT_ON_INDICATORS=new Set(['macd','signal','signalgrp_on','volcolor','ma10','ma200','ema20','ema50']);
  _liteAllIndCheckboxes().forEach(cb=>{
    cb.checked=DEFAULT_ON_INDICATORS.has(cb.value)?(prefs[cb.value]!==false):(prefs[cb.value]===true);
  });
  loadLiteIndColors();
}
function saveLiteIndicatorPrefs(){
  const prefs={};
  _liteAllIndCheckboxes().forEach(cb=>{prefs[cb.value]=cb.checked;});
  localStorage.setItem(LITE_IND_KEY,JSON.stringify(prefs));
}
function fmtLiteNum(v){
  return Number.isFinite(v)?Number(v).toFixed(2):'--';
}
function fmtLiteDate(t){
  if(typeof t==='number'||/^\d{10,}$/.test(String(t))){
    const d=new Date(Number(t)*1000);
    return `${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')} ${String(d.getDate()).padStart(2,'0')}/${String(d.getMonth()+1).padStart(2,'0')}`;
  }
  const p=liteTimeKey(t).split('-');
  return p.length===3?`${p[2]}/${p[1]}/${p[0]}`:(liteTimeKey(t)||'--');
}
function _liteTitleSegments(bar){
  if(!bar)return [];
  const tf=(_liteTf||'D').replace(/^1(?=[DWM])/i,'');
  const pct=Number.isFinite(bar.pct)?bar.pct:0;
  const sign=pct>0?'+':'';
  const up=Number.isFinite(bar.close)&&Number.isFinite(bar.open)?bar.close>=bar.open:pct>=0;
  const col=up?LITE_CANDLE_UP_COLOR:LITE_CANDLE_DOWN_COLOR;
  const hlHtml=`<span class="lct-hl"><span style="color:#111827"> H:</span><span style="color:${col}">${fmtLiteNum(bar.high)}</span><span style="color:#111827"> L:</span><span style="color:${col}">${fmtLiteNum(bar.low)}</span></span>`;
  const openHtml=`<span class="lct-open"><span style="color:#111827"> O:</span><span style="color:${col}">${fmtLiteNum(bar.open)}</span></span>`;
  const segments=[
    {text:`${_liteSymbol} [${tf}] ${fmtLiteDate(bar.time)} |`,color:'#111827'},
    {text:openHtml,color:'__html',_open:fmtLiteNum(bar.open)},
    {text:hlHtml,color:'__html',_high:fmtLiteNum(bar.high),_low:fmtLiteNum(bar.low)},
    {text:' C:',color:'#111827'},
    {text:fmtLiteNum(bar.close),color:col},
    {text:' (',color:'#111827'},
    {text:Math.abs(pct)<0.005?'00.00%':`${sign}${pct.toFixed(2)}%`,color:col},
    {text:')',color:'#111827'}
  ];
  if(Number.isFinite(_liteRsScore))segments.push({text:' '+rsBadge(_liteRsScore),color:'__html',_rs:Math.round(_liteRsScore)});
  return segments;
}
let _liteVolForecast=null,_liteVolForecastReqId=0;
async function _liteFetchVolForecast(sym){
  const reqId=++_liteVolForecastReqId;
  try{
    const r=await fetch('/api/vol_forecast/'+encodeURIComponent(sym));
    const j=await r.json();
    if(reqId!==_liteVolForecastReqId||sym!==_liteSymbol)return;
    _liteVolForecast=(j&&!j.error)?j:null;
  }catch(e){
    if(reqId===_liteVolForecastReqId&&sym===_liteSymbol)_liteVolForecast=null;
  }
  if(reqId===_liteVolForecastReqId&&sym===_liteSymbol){if(!_liteHoverBar||!_liteData.length||liteTimeKey(_liteHoverBar.time)===liteTimeKey(_liteData[_liteData.length-1].time))updateLiteBigPrice(_liteData[_liteData.length-1]);if(DOM.tsSidebar?.classList.contains('on'))_updateTradeSidebar(window._lastHmapData?.[sym]);}
}
function updateLiteBigPrice(bar){
  const el=DOM.liteChartBigPrice;
  if(!el)return;
  if(!bar||!_liteChecked('signalgrp_on')||!_liteChecked('bigprice')){el.classList.remove('on');el.innerHTML='';return;}
  
  const fc=_liteVolForecast,sameSym=fc&&fc.symbol===_liteSymbol;
  const pct=Number.isFinite(bar.pct)?bar.pct:0;
  const change=Number.isFinite(bar.close)&&Number.isFinite(bar.pct)
    ?bar.close-bar.close/(1+pct/100):(Number.isFinite(bar.close)&&Number.isFinite(bar.open)?bar.close-bar.open:0);
  const up=Number.isFinite(bar.close)&&Number.isFinite(bar.open)?bar.close>=bar.open:pct>=0;
  const col=up?LITE_CANDLE_UP_COLOR:LITE_CANDLE_DOWN_COLOR;
  const sign=pct>0?'+':(pct<0?'':'');
  const isLatest=!_liteHoverBar||!_liteData.length||liteTimeKey(_liteHoverBar.time)===liteTimeKey(_liteData[_liteData.length-1].time);
  const isD1Today=isLatest&&(_liteTf||'1D')==='1D'&&sameSym;
  const hIdx=_liteVolumeData.findIndex(v=>liteTimeKey(v.time)===liteTimeKey(bar.time));
  const hVol=hIdx>=0?_liteVolumeData[hIdx]?.value:null;
  const rPrev=isD1Today?fc.ratio_prev:(hIdx>0&&_liteVolumeData[hIdx-1]?.value?hVol/_liteVolumeData[hIdx-1].value:null);
  const rMA50=isD1Today?fc.ratio_ma50:(()=>{const sl=_liteVolumeData.slice(Math.max(0,hIdx-50),hIdx).map(v=>v.value);return sl.length&&hVol?hVol/(sl.reduce((a,b)=>a+b,0)/sl.length):null;})();
  const prog=isD1Today&&Number.isFinite(fc.progress)?fc.progress:null;
  const fV=v=>Number.isFinite(v)?v.toFixed(2):'--';
  const fE=v=>(Number.isFinite(v)&&prog>0.001)?(v/prog).toFixed(2):'--';
  const volStr=isD1Today?`--(${fE(rPrev)}-${fE(rMA50)}/${Number.isFinite(prog)?String(Math.round(prog*100)/100):'--'})`:`--(${fV(rPrev)}-${fV(rMA50)})`;
  el.classList.add('on');
  el.innerHTML=
    `<span class="bp-price" style="color:${col}">${fmtLiteNum(bar.close)}</span>`+
    `<span class="bp-sub" style="color:${col}">${sign}${fmtLiteNum(change)}(${sign}${pct.toFixed(2)}%)${volStr}</span>`;
}
function _liteCleanSym(v){
  return String(v||'')
    .normalize('NFD').replace(/[\u0300-\u036f]/g,'')
    .replace(/[đĐ]/g,'d')
    .toUpperCase().replace(/[^A-Z0-9]/g,'');
}
function _liteBindSymInput(el){
  if(!el)return ()=>'';
  function _apply(){
    const raw=_liteCleanSym(el.value);
    if(el.value!==raw)el.value=raw;
    return raw;
  }
  el.addEventListener('blur',_apply);
  return _apply;
}
function _liteFutureTimes(lastTimeStr,n,tf){
  const out=[];
  if(typeof lastTimeStr==='number'||(typeof lastTimeStr==='string'&&!lastTimeStr.includes('-'))){
    const stepSec=(tf==='15m'||tf==='15')?900:3600;
    let t=Number(lastTimeStr);
    for(let i=0;i<n;i++){t+=stepSec;out.push(t);}
    return out;
  }
  let stepDays = 1;
  if(tf==='1W'||tf==='W') stepDays=7;
  else if(tf==='1M'||tf==='M') stepDays=30;
  let d=new Date(lastTimeStr+'T00:00:00Z'),added=0,guard=0;
  while(added<n&&guard<n*4){
    guard++;
    d=new Date(d.getTime()+stepDays*86400000);
    if(stepDays===1){const wd=d.getUTCDay();if(wd===0||wd===6)continue;}
    out.push(d.toISOString().slice(0,10));added++;
  }
  return out;
}
let _liteWhiteLastKey='';
function _liteUpdateWhitespace(force){
  if(!_liteData.length)return;
  const lastT=liteTimeKey(_liteData[_liteData.length-1].time);
  const key=lastT+'|'+_liteTf;
  if(!force&&key===_liteWhiteLastKey)return; // nến cuối + TF không đổi → skip
  _liteWhiteLastKey=key;
  const future=_liteFutureTimes(lastT,LITE_RIGHT_OFFSET+10,_liteTf).map(t=>({time:t}));
  if(_liteMainWhite)_liteMainWhite.setData(future);
  if(_liteRsiWhite)_liteRsiWhite.setData(future);
  if(_liteMacdWhite)_liteMacdWhite.setData(future);
}
function liteTimeKey(t){
  if(typeof t==='string')return t;
  if(typeof t==='number')return String(t);
  if(t&&typeof t==='object'&&'year'in t&&'month'in t&&'day'in t){
    return `${t.year}-${String(t.month).padStart(2,'0')}-${String(t.day).padStart(2,'0')}`;
  }
  return String(t||'');
}
function _repositionLctPop(){const p=$('lct-pop'),s=DOM.liteChartSignal,t=DOM.liteChartTitle; if(p&&p.style.display!=='none'&&t) p.style.top=(s&&s.classList.contains('on'))?(s.getBoundingClientRect().bottom-t.getBoundingClientRect().top+2)+'px':'24px';}
function _liteToggleSymStats(bar){
  let p=$('lct-pop');
  if(!bar||!bar.close){
    if(p&&p.style.display!=='none'){p.style.display='none';return;}
    if(!_liteData||_liteData.length<4)return;
    if(!p){
      p=document.createElement('div'); p.id='lct-pop'; p.style.cssText='position:absolute;top:24px;left:0;text-align:center;background:#fff;color:#111827;border:1px solid #e5e7eb;padding:5px 8px;border-radius:4px;font-family:var(--font-mono);font-size:10px;line-height:1.4;z-index:20;white-space:nowrap;box-shadow:0 2px 8px rgba(0,0,0,0.12);pointer-events:auto';
      DOM.liteChartTitle?.appendChild(p);
    }
    p.style.display='block';
  }
  if(!p||p.style.display==='none'||!_liteData)return;
  const b=(bar&&bar.close)?bar:(_liteHoverBar||_liteData[_liteData.length-1]), idx=_liteData.indexOf(b); if(idx<3)return;
  const isLast=idx===_liteData.length-1, c0=(isLast?_getLiveEntry(_liteSymbol)?.price:null)||b.close;
  const p1=((c0-_liteData[idx-1].close)/_liteData[idx-1].close*100).toFixed(2), p2=((c0-_liteData[idx-2].close)/_liteData[idx-2].close*100).toFixed(2), p3=((c0-_liteData[idx-3].close)/_liteData[idx-3].close*100).toFixed(2);
  const fP=v=>`<span style="color:${v>0?'#26a69a':v<0?'#ef5350':'#b45309'}">${v>0?'+':''}${v}%</span>`, fT=v=>!Number.isFinite(v)?'--':(v>=10?Math.round(v):v.toFixed(1))+'T';
  const tv=(isLast&&_liteTf==='1D'&&_getLiveEntry(_liteSymbol)?.total_value)?_getLiveEntry(_liteSymbol).total_value/1e9:((_liteVolumeData[idx]?.value||0)*c0/1e6); let sV=0, cnt=Math.min(20,idx+1); for(let i=idx-cnt+1;i<=idx;i++) sV+=((_liteVolumeData[i]?.value||0)*_liteData[i].close/1e6);
  p.innerHTML=`<div>${fP(p1)} / ${fP(p2)} / ${fP(p3)}</div><div>TV ${fT(tv)} &nbsp;/&nbsp; AV ${fT(sV/cnt)}</div>`;
  _repositionLctPop();
}
function updateLiteTitle(bar){
  if(!DOM.liteChartTitle||!bar)return;
  const t=DOM.liteChartTitle;
  if(!t.querySelector('.lct-sym')){
    t.innerHTML=`<span class="lct-sym" style="color:#111827;pointer-events:auto" onclick="_liteToggleSymStats()"></span><span class="lct-tf" style="color:#111827"></span><span class="lct-time" style="color:#111827"></span><span style="color:#111827"> |</span><span class="lct-open"><span style="color:#111827"> O:</span><span class="lct-val-o"></span></span><span class="lct-hl"><span style="color:#111827"> H:</span><span class="lct-val-h"></span><span style="color:#111827"> L:</span><span class="lct-val-l"></span></span><span style="color:#111827"> C:</span><span class="lct-val-c"></span><span style="color:#111827"> (</span><span class="lct-val-pct"></span><span style="color:#111827">)</span><span class="lct-val-rs"></span>`;
  }
  const tf=(_liteTf||'D').replace(/^1(?=[DWM])/i,''), pct=Number.isFinite(bar.pct)?bar.pct:0;
  const col=(Number.isFinite(bar.close)&&Number.isFinite(bar.open)?bar.close>=bar.open:pct>=0)?LITE_CANDLE_UP_COLOR:LITE_CANDLE_DOWN_COLOR;
  t.querySelector('.lct-sym').textContent=_liteSymbol; t.querySelector('.lct-tf').textContent=` [${tf}] `; t.querySelector('.lct-time').textContent=fmtLiteDate(bar.time);
  const upd=(cls,val)=>{const e=t.querySelector(cls); if(e){e.textContent=val; e.style.color=col;}};
  upd('.lct-val-o',fmtLiteNum(bar.open)); upd('.lct-val-h',fmtLiteNum(bar.high)); upd('.lct-val-l',fmtLiteNum(bar.low)); upd('.lct-val-c',fmtLiteNum(bar.close)); upd('.lct-val-pct',Math.abs(pct)<0.005?'00.00%':`${pct>0?'+':''}${pct.toFixed(2)}%`);
  const rsEl=t.querySelector('.lct-val-rs'); if(rsEl) rsEl.innerHTML=Number.isFinite(_liteRsScore)?' '+rsBadge(_liteRsScore):'';
  _liteToggleSymStats(bar);
}
async function _liteLoadCompareSeries(){
  if(!_liteChart||!_liteChecked('compare')||!_liteData.length)return;
  try{
    const sym=_liteCompareSym||'VNINDEX',tf=_liteTf||'1D',mb=_marketBundle||(window.parent!==window?window.parent?._marketBundle:null);
    let raw=mb&&mb[sym]&&tf==='1D'&&mb[sym].candles?.length?[...mb[sym].candles]:null;
    if(raw){const le=_getLiveEntry(sym);if(le?.price&&raw.length){const d=new Date(),ts=le.date||(d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0')),lIdx=raw.length-1,rL=raw[lIdx],lTime=Array.isArray(rL)?rL[0]:rL.time;if(lTime&&String(lTime).startsWith(ts)){const last=Array.isArray(rL)?[...rL]:{...rL};if(Array.isArray(last))last[4]=le.price;else last.close=le.price;raw[lIdx]=last;}}}
    else{const r=await fetch('/api/lightweight_chart/'+encodeURIComponent(sym)+'?tf='+encodeURIComponent(tf)+'&limit='+Math.max(300,_liteData.length));if(!r.ok)return;const j=await r.json();raw=j.candles;}
    if(!_liteChecked('compare')||!raw?.length)return; const m=new Map();raw.forEach(c=>m.set(liteTimeKey(Array.isArray(c)?c[0]:c.time),Array.isArray(c)?c[4]:c.close));let lv=null;
    _liteCompareData=_liteData.map(b=>{const k=liteTimeKey(b.time);if(m.has(k))lv=m.get(k);return lv!=null?{time:b.time,value:lv}:null}).filter(Boolean);
    if(!_liteCompareSeries){_liteCompareSeries=_liteChart.addLineSeries({priceScaleId:'compare',color:_liteIndColors.compare||'#f59b00',lineWidth:2,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:true});_liteChart.priceScale('compare').applyOptions({visible:false,scaleMargins:{top:0.08,bottom:0.18}});}
    const rng=_liteGetVisibleLogicalRange();_liteCompareSeries.setData(_liteCompareData);requestAnimationFrame(_liteUpdateCompareBadge);if(rng)_liteApplyVisibleLogicalRange(rng);
  }catch(e){}
}
function _liteRemoveCompareSeries(){if(_liteCompareSeries&&_liteChart){try{_liteChart.removeSeries(_liteCompareSeries);}catch(e){}_liteCompareSeries=null;}if(DOM.liteCompareBadge)DOM.liteCompareBadge.style.display='none';}
function _liteUpdateCompareBadge(){
  if(!_liteCompareSeries||!_liteCompareData.length||!DOM.liteCompareBadge){if(DOM.liteCompareBadge)DOM.liteCompareBadge.style.display='none';return;}
  const last=_liteCompareData[_liteCompareData.length-1],y=_liteCompareSeries.priceToCoordinate(last.value);
  if(y===null||!Number.isFinite(y)||y<0||y>(DOM.liteChart?.clientHeight||500)){DOM.liteCompareBadge.style.display='none';return;}
  const psW=_liteChart?.priceScale('right')?.width()||70,sbW=(DOM.liteChartFrame?.classList.contains('trade-sidebar-on')&&DOM.tsSidebar?.classList.contains('on'))?(DOM.tsSidebar.offsetWidth||250):0,col=_liteIndColors.compare||'#f59b00';DOM.liteCompareBadge.style.background=col;DOM.liteCompareBadge.innerHTML=`<span style="position:absolute;right:100%;top:0;background:${col};padding:1px 0 1px 5px;border-radius:3px 0 0 3px">${_liteCompareSym}</span>:<span style="position:absolute;left:100%;top:0;background:${col};padding:1px 5px 1px 0;border-radius:0 3px 3px 0">${fmtLiteNum(last.value)}</span>`;DOM.liteCompareBadge.style.right=`${psW+sbW}px`;DOM.liteCompareBadge.style.top=`${Math.round(y-9)}px`;DOM.liteCompareBadge.style.display='block';
}
function _liteUpdateCompareLive(){if(!_liteChecked('compare')||!_liteCompareSeries||!_liteCompareData.length)return;const le=_getLiveEntry(_liteCompareSym||'VNINDEX');if(le?.price){const l=_liteCompareData[_liteCompareData.length-1];l.value=le.price;_liteCompareSeries.update(l);_liteUpdateCompareBadge();}}
let _liteHistorySignals=[], _liteCurrentSignal=null, _liteChartApiSignal=null;
const _getSig=s=>_sigTodayMap.get(s)||(window.parent!==window?window.parent?._sigTodayMap?.get(s):null);
const _getLiveEntry=s=>((window._lastHmapData||{})[s])||(window.parent!==window?(window.parent?._lastHmapData||{})[s]:null);
function _litePickValidSig(sym){
  const s=_getSig(sym)||_liteChartApiSignal||null;
  if(!s||s.state==='DEAD')return null;
  const barDate=_liteData.length?liteTimeKey(_liteData[_liteData.length-1].time):'';
  return(!s.date||!barDate||s.date===barDate)?s:null;
}
function _liteApplyBuySignal(sigOverride){
  if(!_liteCandle||!_liteData.length)return;
  if(sigOverride!==undefined)_liteCurrentSignal=sigOverride;
  const isDead=_liteCurrentSignal&&_liteCurrentSignal.state==='DEAD';
  const sig=(_liteChecked('signalgrp_on')&&_liteChecked('signal')&&!isDead&&_liteTf!=='15m'&&_liteTf!=='1h')?_liteCurrentSignal:null;
  if(sig){
    let arrowColor='#9333ea';
    if(DOM.liteChartSignal){
      DOM.liteChartSignal.innerHTML=`<span class="s-emoji">${sig.emoji||'📌'}</span><span class="s-badge ${BADGE_MAP[sig.signal]||'b-MACROSS'}">${signalLabel(sig.signal)}</span>`;
      DOM.liteChartSignal.classList.add('on');
      const badgeEl=DOM.liteChartSignal.querySelector('.s-badge');
      if(badgeEl)arrowColor=getComputedStyle(badgeEl).color||arrowColor;
    }
    _liteBuyArrowData={color:arrowColor,date:sig.date||null};
  }else{
    _liteBuyArrowData=null;
    if(DOM.liteChartSignal){DOM.liteChartSignal.classList.remove('on');DOM.liteChartSignal.innerHTML='';}
  }
  _repositionLctPop();
}
function setLiteRightOffset(){
  if(!_liteData.length||!_liteChart)return;
  const last=_liteData.length-1;
  if(_liteSessionRange&&Number.isFinite(_liteSessionRange.span)&&_liteSessionRange.span>0){
    const to=last+_liteSessionRange.offsetRight;
    const from=to-_liteSessionRange.span;
    _liteApplyVisibleLogicalRange({from,to});
    return;
  }
  const rightOffset=LITE_RIGHT_OFFSET;
  const to=last+rightOffset;
  // Mobile portrait (~390px): 80 nến đủ rõ từng cây nến; landscape/desktop: 250 như cũ
  const visibleCount=IS_MOBILE()&&window.innerHeight>window.innerWidth?80:250;
  const from=last-visibleCount+1;
  _liteApplyVisibleLogicalRange({from,to});
}
function setLiteTf(tf){
  _liteTf=tf || '1D';

  DOM.liteChartTf?.querySelectorAll('.lite-tf-btn').forEach(btn=>btn.classList.toggle('on',btn.dataset.tf===_liteTf));
}
function applyLiteTf(tf,force=false){
  if(!tf)return false;
  if(!force&&_liteTf===tf)return true;
  _liteBuyArrowData=null;
  setLiteTf(tf);
  loadLiteChart(_liteSymbol,0);
  return true;
}
function _clearLiteIndicators(){
  for(const s of _liteIndicatorSeries){
    try{s.chart.removeSeries(s.series);}catch(e){}
  }
  _liteIndicatorSeries=[];
  _liteRsiCrosshairSeries=null;
  _liteMacdCrosshairSeries=null;
  _liteBBFillData=null;
  _liteTrendFillData=null;
  _liteBuyArrowData=null; // tránh mũi tên của mã cũ chớp lên sai vị trí trước khi _liteApplyBuySignal() chạy lại cho mã mới
}
function _sma(data,n){
  const out=[];let sum=0;
  for(let i=0;i<data.length;i++){
    sum+=data[i].close;if(i>=n)sum-=data[i-n].close;
    if(i>=n-1)out.push({time:data[i].time,value:sum/n});
  }
  return out;
}
function _ema(data,n){
  const out=[];let e=null,k=2/(n+1);
  for(let i=0;i<data.length;i++){
    const c=data[i].close;e=e===null?c:c*k+e*(1-k);
    if(i>=n-1)out.push({time:data[i].time,value:e});
  }
  return out;
}
function _bbands(data,n=20,mult=2){
  // Sliding window O(n): dùng online variance thay vì slice() O(n*period)
  const mid=_sma(data,n);
  const upper=[],lower=[];
  let sumSq=0,winSum=0;
  for(let i=0;i<data.length;i++){
    const c=data[i].close;
    winSum+=c;sumSq+=c*c;
    if(i>=n){const old=data[i-n].close;winSum-=old;sumSq-=old*old;}
    if(i<n-1)continue;
    const m=winSum/n;
    const sd=Math.sqrt(Math.max(0,sumSq/n-m*m));
    upper.push({time:data[i].time,value:m+mult*sd});
    lower.push({time:data[i].time,value:m-mult*sd});
  }
  return{upper,mid,lower};
}
function _rsi(data,n=LITE_RSI_PERIOD){
  if(!data||data.length<=n)return [];
  const out=[];
  let gainSum=0,lossSum=0;
  for(let i=1;i<=n;i++){
    const delta=(data[i]?.close||0)-(data[i-1]?.close||0);
    gainSum+=Math.max(delta,0);
    lossSum+=Math.max(-delta,0);
  }
  let avgGain=gainSum/n,avgLoss=lossSum/n;
  const firstRs=avgLoss===0?Infinity:(avgGain/avgLoss);
  out.push({time:data[n].time,value:avgLoss===0?100:(100-(100/(1+firstRs)))});
  for(let i=n+1;i<data.length;i++){
    const delta=data[i].close-data[i-1].close;
    const gain=Math.max(delta,0),loss=Math.max(-delta,0);
    avgGain=((avgGain*(n-1))+gain)/n;
    avgLoss=((avgLoss*(n-1))+loss)/n;
    const rs=avgLoss===0?Infinity:(avgGain/avgLoss);
    out.push({time:data[i].time,value:avgLoss===0?100:(100-(100/(1+rs)))});
  }
  return out;
}
function _macd(data){
  const e12=_ema(data,12),e26=_ema(data,26),byTime=new Map(e12.map(x=>[x.time,x.value]));
  const macd=e26.map(x=>({time:x.time,value:(byTime.get(x.time)||0)-x.value}));
  const signal=_ema(macd.map(x=>({time:x.time,close:x.value})),9);
  const sigMap=new Map(signal.map(x=>[x.time,x.value]));
  const histRaw=macd.filter(x=>sigMap.has(x.time)).map(x=>({time:x.time,value:x.value-sigMap.get(x.time)}));
  const hist=histRaw.map((x,i)=>{
    const prev=i>0?histRaw[i-1].value:x.value;
    const color=x.value>=0?(x.value>=prev?'#26a69a':'#b2dfdb'):(x.value<=prev?'#ef5350':'#ffcdd2');
    return{...x,color};
  });
  return{macd,signal,hist};
}
// ═══ TREND (Trailing Stop/Reverse kiểu NRTR) ═══ mult=hệ số biên độ đảo chiều,
// period=chu kỳ WMA H-L; mode 'smoothed' dùng Heikin Ashi theo AFL gốc.
const LITE_TREND_MULT=1.75, LITE_TREND_PERIOD=10;
function _wma(values,n){
  // Sliding window O(n): i<n dùng trọng số tăng dần 1..i+1 (cửa sổ chưa đầy);
  // i>=n phần tử mới trọng số n, trừ lSum (tổng cửa sổ CŨ) và loại values[i-n].
  const out=new Array(values.length).fill(null);
  const denom=n*(n+1)/2;
  let wSum=0,lSum=0;
  for(let i=0;i<values.length;i++){
    if(i<n){
      wSum+=values[i]*(i+1);
      lSum+=values[i];
    }else{
      wSum+=values[i]*n-lSum;
      lSum+=values[i]-values[i-n];
    }
    if(i>=n-1)out[i]=wSum/denom;
  }
  return out;
}
function _heikinAshi(data){
  // HaOpen[i] = AMA(Ref(HaClose,-1), 0.5) = (HaOpen[i-1]+HaClose[i-1])/2 — đúng công thức trong AFL gốc.
  const out=[];
  let prevHaOpen=null,prevHaClose=null;
  for(let i=0;i<data.length;i++){
    const o=data[i].open,h=data[i].high,l=data[i].low,c=data[i].close;
    const haClose=(o+h+l+c)/4;
    const haOpen=(prevHaOpen==null)?(o+c)/2:(prevHaOpen+prevHaClose)/2;
    const haHigh=Math.max(h,haOpen,haClose);
    const haLow=Math.min(l,haOpen,haClose);
    out.push({haOpen,haHigh,haLow,haClose});
    prevHaOpen=haOpen;prevHaClose=haClose;
  }
  return out;
}
function _trendNRTR(data,period=LITE_TREND_PERIOD,mult=LITE_TREND_MULT,mode='regular'){
  const n=data.length;
  let nm,j;
  if(mode==='smoothed'){
    const ha=_heikinAshi(data);
    nm=ha.map(b=>b.haHigh-b.haLow);
    j=ha.map(b=>(b.haOpen+b.haHigh+b.haLow+b.haClose)/4);
  }else{
    nm=data.map(b=>b.high-b.low);
    j=data.map(b=>b.close);
  }
  const wma=_wma(nm,period);
  const trend=new Array(n).fill(1);
  const nw=new Array(n).fill(null);
  let started=false;
  for(let i=0;i<n;i++){
    if(wma[i]==null)continue;
    const rev=mult*wma[i];
    const jj=j[i];
    if(!started){
      trend[i]=1;nw[i]=jj-rev;started=true;continue;
    }
    const prevTrend=trend[i-1],prevNw=nw[i-1]!=null?nw[i-1]:(jj-rev);
    if(prevTrend===1){
      if(jj<prevNw){trend[i]=-1;nw[i]=jj+rev;}
      else{trend[i]=1;nw[i]=Math.max(jj-rev,prevNw);}
    }else{
      if(jj>prevNw){trend[i]=1;nw[i]=jj-rev;}
      else{trend[i]=-1;nw[i]=Math.min(jj+rev,prevNw);}
    }
  }
  return data.map((b,i)=>({time:b.time,value:nw[i],trend:trend[i]}));
}
function _trendCloudData(data,period=LITE_TREND_PERIOD,mult=LITE_TREND_MULT,mode='regular'){
  // Vùng tô nằm giữa đường trailing-stop (NW) và giá đóng cửa thực: xanh khi đang tăng, hồng khi đang giảm.
  const t=_trendNRTR(data,period,mult,mode);
  const out=[];
  for(let i=0;i<t.length;i++){
    if(t[i].value==null)continue;
    const close=data[i].close;
    out.push({time:t[i].time,top:Math.max(t[i].value,close),bottom:Math.min(t[i].value,close),trend:t[i].trend});
  }
  return out;
}
function alignLiteSeries(points){
  // Tạo Map 1 lần từ points (thường nhỏ hơn _liteData do warmup); lookup theo time key của _liteData.
  const n=points.length;
  if(!n)return _liteData.map(bar=>({time:bar.time}));
  const byTime=new Map();
  for(let i=0;i<n;i++){const p=points[i];byTime.set(liteTimeKey(p.time),p);}
  return _liteData.map(bar=>byTime.get(liteTimeKey(bar.time))||{time:bar.time});
}
function applyLitePaneLayout(skipWidthSync){
  const showRsi=_liteChecked('rsi');
  const showMacd=_liteChecked('macd');
  const isPortraitMobile=IS_MOBILE()&&window.innerHeight>window.innerWidth;
  const isMobile=IS_MOBILE();
  const totalH=Math.max(300,(DOM.liteChartFrame&&DOM.liteChartFrame.clientHeight)||720);
  const bothPanes=showRsi&&showMacd;
  const compactPaneH=132;
  const rsiH=showRsi?(bothPanes?compactPaneH:176):0;
  const macdH=showMacd?(_liteMacdExpanded?Math.round(totalH*0.5):(bothPanes?compactPaneH:_liteMacdSoloHeight)):0;
  const splitterH=showMacd?4:0;
  const lowerH=rsiH+macdH+splitterH;
  const mainH=isMobile
    ?(isPortraitMobile?Math.max(300,Math.round(window.innerHeight*0.56)):Math.max(280,Math.round(window.innerHeight*0.72)))
    :(showRsi||showMacd?Math.max(160,totalH-lowerH):totalH);
  const showMainTimeScale=!showRsi&&!showMacd;
  const showRsiTimeScale=showRsi&&!showMacd;
  const showMacdTimeScale=showMacd;
  const prevSyncing=_liteSyncing,vr=!_liteChartLoading&&_liteData.length&&_liteChart?.timeScale().getVisibleLogicalRange();
  _liteSyncing=true;
  try{
    DOM.liteRsiChart.style.display=showRsi?'block':'none';
    DOM.liteMacdChart.style.display=showMacd?'block':'none';
    DOM.liteMacdResizer.classList.toggle('on',showMacd&&!showRsi);
    DOM.liteChart.classList.toggle('hide-tv-logo',showRsi||showMacd);
    DOM.liteRsiChart.classList.toggle('hide-tv-logo',showRsi&&showMacd);
    DOM.liteMacdChart.classList.remove('hide-tv-logo');
    if(isMobile&&DOM.liteChartFrame)DOM.liteChartFrame.style.height=`${mainH+lowerH}px`;
    else if(DOM.liteChartFrame)DOM.liteChartFrame.style.height='';
    DOM.liteChart.style.height=`${mainH}px`;
    if(showRsi)DOM.liteRsiChart.style.height=`${rsiH}px`;
    if(showMacd)DOM.liteMacdChart.style.height=`${macdH}px`;
    DOM.liteChart._cw=DOM.liteChart.clientWidth;DOM.liteChart._ch=DOM.liteChart.clientHeight;
    _liteChart.applyOptions({
      width:DOM.liteChart._cw,height:DOM.liteChart._ch,
      timeScale:{visible:showMainTimeScale,rightOffset:LITE_RIGHT_OFFSET},
      rightPriceScale:{...LITE_PRICE_SCALE_BASE,scaleMargins:{top:.12,bottom:.18}}
    });
    if(_liteRsiChart){DOM.liteRsiChart._cw=DOM.liteRsiChart.clientWidth;DOM.liteRsiChart._ch=DOM.liteRsiChart.clientHeight;_liteRsiChart.applyOptions({
      width:DOM.liteRsiChart._cw,height:DOM.liteRsiChart._ch,
      timeScale:{visible:showRsiTimeScale,rightOffset:LITE_RIGHT_OFFSET},
      rightPriceScale:{...LITE_PRICE_SCALE_BASE,scaleMargins:{top:.04,bottom:.06}}
    });}
    if(_liteMacdChart){DOM.liteMacdChart._cw=DOM.liteMacdChart.clientWidth;DOM.liteMacdChart._ch=DOM.liteMacdChart.clientHeight;_liteMacdChart.applyOptions({
      width:DOM.liteMacdChart._cw,height:DOM.liteMacdChart._ch,
      timeScale:{visible:showMacdTimeScale,rightOffset:LITE_RIGHT_OFFSET},
      rightPriceScale:{...LITE_PRICE_SCALE_BASE,scaleMargins:{top:.07,bottom:.10}}
    });}
  }finally{
    _liteSyncing=prevSyncing;
    if(vr)_liteApplyVisibleLogicalRange(vr);
  }
  resizeLiteDrawCanvas();redrawLiteDrawings();
  if(!skipWidthSync)_liteSyncPriceScaleWidths();
}
function _liteSyncPriceScaleWidths(){
  if(!_liteChart||!_liteRsiChart||!_liteMacdChart)return;
  requestAnimationFrame(()=>{
    try{
      const w1=_liteChart.priceScale('right').width();
      const w2=_liteRsiChart.priceScale('right').width();
      const w3=_liteMacdChart.priceScale('right').width();
      const maxW=Math.max(LITE_PRICE_SCALE_BASE.minimumWidth,w1||0,w2||0,w3||0);
      _liteChart.priceScale('right').applyOptions({minimumWidth:maxW});
      _liteRsiChart.priceScale('right').applyOptions({minimumWidth:maxW});
      _liteMacdChart.priceScale('right').applyOptions({minimumWidth:maxW});
    }catch(e){}
  });
}
const LITE_DRAW_KEY='dashboard_lite_drawings';
const LITE_DRAW_COLOR_KEY='dashboard_lite_draw_color';
const LITE_TEXT_SIZE_KEY='dashboard_lite_text_size';
const LITE_TEXT_FONT_KEY='dashboard_lite_text_font';
const LITE_TEXT_BG_KEY='dashboard_lite_text_bg';
const LITE_HIT_TOL=7;
const LITE_TEXT_FONT_CSS={mono:'"IBM Plex Mono",monospace',sans:'"Inter",Arial,sans-serif',serif:'Georgia,"Times New Roman",serif'};
let _liteDrawTool='cursor',_liteDrawings=[],_liteDrawActive=null,_liteDrawCtx=null,_liteDrawSeq=1;
let _liteDrawColor='#1a56db',_liteSelectedId=null,_liteDragInfo=null,_liteChannelPending=null,_liteLinePending=null;
let _liteArcPending=null,_liteZigzagPending=null,_liteTextEditPos=null,_liteTextEditId=null;
let _liteTextSize=13,_liteTextFont='mono',_liteTextBg='';
function _liteTextFontCSS(sizePx,familyKey){return sizePx+'px '+(LITE_TEXT_FONT_CSS[familyKey]||LITE_TEXT_FONT_CSS.mono);}
function _liteTextLineHeight(sizePx){return Math.round(sizePx*1.35);}
function _liteTextBoxMetrics(d){
  if(!_liteDrawCtx)return null;
  const size=d.fontSize||13,family=d.fontFamily||'mono',pad=4;
  const lines=(d.text||'').split('\n');
  const lh=_liteTextLineHeight(size);
  _liteDrawCtx.save();
  _liteDrawCtx.font=_liteTextFontCSS(size,family);
  let maxW=0;
  for(const line of lines)maxW=Math.max(maxW,_liteDrawCtx.measureText(line||' ').width);
  _liteDrawCtx.restore();
  return{pad,lh,size,family,lines,width:maxW+pad*2,height:lines.length*lh+pad*2};
}
function _liteDrawStoreKey(){const tf=(_liteTf||'1D').toLowerCase();return LITE_DRAW_KEY+':'+_liteSymbol+((tf==='15m'||tf==='1h')?(':'+tf):'');}
function loadLiteDrawings(){
  try{
    const tf=(_liteTf||'1D').toLowerCase(),isSub=(tf==='15m'||tf==='1h');let raw=localStorage.getItem(_liteDrawStoreKey());
    if(!raw&&!isSub){
      raw=localStorage.getItem(LITE_DRAW_KEY+':'+_liteSymbol+':'+_liteTf)
        ||localStorage.getItem(LITE_DRAW_KEY+':'+_liteSymbol+':1D')
        ||localStorage.getItem(LITE_DRAW_KEY+':'+_liteSymbol+':D');
    }
    _liteDrawings=JSON.parse(raw||'[]')||[];
    if(_liteDrawings&&_liteData&&_liteData.length){
      for(const d of _liteDrawings){
        if(d&&d.points){
          d.points=d.points.map(pt=>{
            if(!pt||'offsetPrice' in pt)return pt;
            if(!pt.ts&&Number.isFinite(pt.l))return _litePtWithTime(pt.l,pt.p);
            return pt;
          });
        }
      }
    }
  }catch(e){_liteDrawings=[];}
  _liteSelectedId=null;_liteChannelPending=null;_liteArcPending=null;_liteZigzagPending=null;_liteLinePending=null;_liteDrawActive=null;
}
function saveLiteDrawings(){
  if(_liteDrawings&&_liteData&&_liteData.length){
    for(const d of _liteDrawings){
      if(d&&d.points){
        d.points=d.points.map(pt=>{
          if(!pt)return pt;
          if('offsetPrice' in pt)return pt;
          if(!pt.ts&&Number.isFinite(pt.l))return _litePtWithTime(pt.l,pt.p);
          return pt;
        });
      }
    }
  }
  _liteLSSet(_liteDrawStoreKey(),JSON.stringify(_liteDrawings));
  _chartSyncChannel?.postMessage({type:'CHART_DRAW_SYNC',sym:_liteSymbol});
}
function resizeLiteDrawCanvas(){
  if(!DOM.liteDrawCanvas||!DOM.liteChart)return;
  const w=DOM.liteChart.clientWidth,h=DOM.liteChart.clientHeight,dpr=window.devicePixelRatio||1;
  const nw=Math.max(1,Math.round(w*dpr)),nh=Math.max(1,Math.round(h*dpr));
  if(DOM.liteDrawCanvas.width===nw&&DOM.liteDrawCanvas.height===nh&&DOM.liteDrawCanvas._dpr===dpr)return;
  DOM.liteDrawCanvas._dpr=dpr;
  DOM.liteDrawCanvas.style.width=w+'px';DOM.liteDrawCanvas.style.height=h+'px';
  DOM.liteDrawCanvas.width=nw;DOM.liteDrawCanvas.height=nh;
  _liteDrawCtx=DOM.liteDrawCanvas.getContext('2d');
  _liteDrawCtx.setTransform(dpr,0,0,dpr,0,0);
}
const _barMs=b=>b?(typeof b.time==='number'?b.time*1000:new Date(liteTimeKey(b.time)+'T00:00:00Z').getTime()):0;
let _liteTimeMetaCache={len:0,firstTs:0,lastTs:0,meta:null};
function _liteGetTimeMeta(){
  const arr=_liteData,len=Array.isArray(arr)?arr.length:0;
  if(!len)return{tsList:[],stepMs:86400000,avgCalendarMs:86400000};
  const firstTs=_barMs(arr[0]),lastTs=_barMs(arr[len-1]);
  if(_liteTimeMetaCache.meta&&_liteTimeMetaCache.len===len&&_liteTimeMetaCache.firstTs===firstTs&&_liteTimeMetaCache.lastTs===lastTs)return _liteTimeMetaCache.meta;
  const tsList=arr.map(_barMs),diffs=[];
  for(let i=Math.max(1,len-40);i<len;i++){const d=tsList[i]-tsList[i-1];if(d>0)diffs.push(d);}
  diffs.sort((a,b)=>a-b);
  const stepMs=diffs.length?Math.max(1000,diffs[Math.floor(diffs.length/2)]):86400000;
  const avgCalendarMs=(len>=5&&lastTs>firstTs)?Math.max(stepMs,(lastTs-firstTs)/(len-1)):stepMs;
  return(_liteTimeMetaCache={len,firstTs,lastTs,meta:{tsList,stepMs,avgCalendarMs}}).meta;
}
const LITE_MON_EPOCH_MS=Date.UTC(1970,0,5,0,0,0),LITE_DAY_MS=86400000;
const _liteIsDailyStep=m=>['1D','D'].includes((_liteTf||'1D').toUpperCase())&&m.stepMs>=72000000&&m.stepMs<=108000000;
const _liteUtcToTradeDay=ms=>{const d=(ms-LITE_MON_EPOCH_MS)/LITE_DAY_MS,w=Math.floor(d/7),dow=d-w*7;return w*5+(dow<5?dow:5);};
const _liteTradeDayToUtc=td=>{const w=Math.floor(td/5);return Math.round(LITE_MON_EPOCH_MS+(w*7+(td-w*5))*LITE_DAY_MS);};
function _liteShiftEdgeTs(baseTs,deltaBars,m){
  if(_liteIsDailyStep(m))return _liteTradeDayToUtc(_liteUtcToTradeDay(baseTs)+deltaBars);
  const s=deltaBars<0?-1:1,d=Math.abs(deltaBars);
  return Math.round(baseTs+s*(d<=2?d*m.stepMs:2*m.stepMs+(d-2)*m.avgCalendarMs));
}
function _liteEdgeDeltaBars(targetTs,baseTs,m){
  if(_liteIsDailyStep(m))return _liteUtcToTradeDay(targetTs)-_liteUtcToTradeDay(baseTs);
  const dt=targetTs-baseTs,s=dt<0?-1:1,adt=Math.abs(dt),span=2*m.stepMs;
  return s*(adt<=span?adt/m.stepMs:2+(adt-span)/m.avgCalendarMs);
}
function _litePtWithTime(l,p){
  if(!Number.isFinite(l))return{l:0,p:p||0,ts:null};
  const m=_liteGetTimeMeta(),tsList=m.tsList,len=tsList.length;
  let ts=null;
  if(len){
    if(len===1||l<=0)ts=_liteShiftEdgeTs(tsList[0],l,m);
    else if(l>=len-1)ts=_liteShiftEdgeTs(tsList[len-1],l-(len-1),m);
    else{const b=Math.floor(l),t1=tsList[b];ts=Math.round(t1+(l-b)*(tsList[b+1]-t1));}
  }
  return{l,p,ts};
}
function _litePtLogical(pt){
  if(!pt||typeof pt==='number')return pt??null;
  const m=_liteGetTimeMeta(),tsList=m.tsList,len=tsList.length,targetTs=pt.ts;
  if(!len)return pt.l;
  if(!Number.isFinite(targetTs))return(Number.isFinite(pt.futureOffset)&&pt.futureOffset>0.4)?(pt.futureTf===_liteTf?len-1+pt.futureOffset:len-1):pt.l;
  if(len===1||targetTs<=tsList[0])return _liteEdgeDeltaBars(targetTs,tsList[0],m);
  if(targetTs>=tsList[len-1])return(len-1)+_liteEdgeDeltaBars(targetTs,tsList[len-1],m);
  let lo=0,hi=len-1;
  while(lo+1<hi){const mid=(lo+hi)>>1;if(tsList[mid]<=targetTs)lo=mid;else hi=mid;}
  const t1=tsList[lo],t2=tsList[hi];
  return(t2<=t1||targetTs===t1)?lo:(targetTs===t2?hi:lo+Math.max(0,Math.min(1,(targetTs-t1)/(t2-t1))));
}
function _liteLogicalToX(pt){
  if(!_liteChart)return null;
  const l=(typeof pt==='object'&&pt!==null)?_litePtLogical(pt):pt;
  if(!Number.isFinite(l))return null;
  const ts=_liteChart.timeScale(),r=Math.floor(l),frac=l-r,c0=ts.logicalToCoordinate(r);
  if(!Number.isFinite(c0))return null;
  if(Math.abs(frac)<1e-9)return c0;
  const c1=ts.logicalToCoordinate(r+1);
  return Number.isFinite(c1)?(c0+frac*(c1-c0)):c0;
}
function _liteXToLogical(x){
  if(!_liteChart||!Number.isFinite(x))return null;
  const ts=_liteChart.timeScale(),l=ts.coordinateToLogical(x);
  if(!Number.isFinite(l))return null;
  const r=Math.round(l),c0=ts.logicalToCoordinate(r),c1=ts.logicalToCoordinate(r+1);
  return(Number.isFinite(c0)&&Number.isFinite(c1)&&Math.abs(c1-c0)>1e-6)?(r+(x-c0)/(c1-c0)):l;
}
function _litePriceToY(p){const c=_liteCandle&&_liteCandle.priceToCoordinate(p);return Number.isFinite(c)?c:null;}
function _liteYToPrice(y){const p=_liteCandle&&_liteCandle.coordinateToPrice(y);return Number.isFinite(p)?p:null;}
function _liteXYFromEvent(ev){const rect=DOM.liteDrawCanvas.getBoundingClientRect();return{x:ev.clientX-rect.left,y:ev.clientY-rect.top};}
function _litePtFromEvent(ev,anchorPt){
  const{x,y}=_liteXYFromEvent(ev);
  let pt=null;
  if(ev&&(ev.ctrlKey||ev.metaKey)&&_liteData?.length&&_liteChart&&_liteCandle){
    const lRaw=_liteXToLogical(x),idx=lRaw!==null?Math.round(lRaw):-1,bar=_liteData[idx],barX=bar?_liteLogicalToX(idx):null;
    if(bar&&barX!==null&&Math.abs(x-barX)<=30){
      let bestP=null,bestD=40.0001;
      for(const pr of[bar.high,bar.low,bar.open,bar.close]){
        const cy=Number.isFinite(pr)?_litePriceToY(pr):null,d=cy!==null?Math.abs(y-cy):Infinity;
        if(d<bestD){bestD=d;bestP=pr;}
      }
      if(bestP!==null)pt=_litePtWithTime(idx,bestP);
    }
  }
  if(!pt){
    const l=_liteXToLogical(x),p=_liteYToPrice(y);
    if(l===null||p===null)return null;
    pt=_litePtWithTime(l,p);
  }
  if(ev?.shiftKey&&anchorPt){
    const ax=_liteLogicalToX(anchorPt),ay=_litePriceToY(anchorPt.p);
    if(ax!==null&&ay!==null){
      const sx=_liteLogicalToX(pt)??x,sy=_litePriceToY(pt.p)??y,dx=sx-ax,dy=sy-ay,len=Math.hypot(dx,dy);
      if(len>1e-6){
        const ang=Math.round(Math.atan2(dy,dx)/(Math.PI/4))*(Math.PI/4);
        const sl=_liteXToLogical(ax+Math.cos(ang)*len),sp=_liteYToPrice(ay+Math.sin(ang)*len);
        if(sl!==null&&sp!==null)pt=_litePtWithTime(sl,sp);
      }
    }
  }
  return pt;
}
function _liteDrawLine(ctx,x1,y1,x2,y2,color,dash,width){
  ctx.save();ctx.strokeStyle=color;ctx.lineWidth=width||1.4;if(dash)ctx.setLineDash(dash);
  ctx.beginPath();ctx.moveTo(x1,y1);ctx.lineTo(x2,y2);ctx.stroke();ctx.restore();
}
function _liteDrawHandle(ctx,x,y){
  if(x===null||y===null)return;
  ctx.save();ctx.fillStyle='#fff';ctx.strokeStyle='#1a56db';ctx.lineWidth=1.3;
  ctx.beginPath();ctx.arc(x,y,4,0,Math.PI*2);ctx.fill();ctx.stroke();ctx.restore();
}
function _liteDrawCornerHandles(ctx,x1,y1,x2,y2){
  _liteDrawHandle(ctx,x1,y1);_liteDrawHandle(ctx,x2,y2);
  _liteDrawHandle(ctx,x1,y2);_liteDrawHandle(ctx,x2,y1);
}
function _liteDrawHandlePair(ctx,rx,rw,y){
  _liteDrawHandle(ctx,rx,y);_liteDrawHandle(ctx,rx+rw,y);
}
function _liteChannelOffset(d){
  const pts=d.points;
  return(pts[2]&&Number.isFinite(pts[2].offsetPrice))?pts[2].offsetPrice:(Math.abs(pts[1].p-pts[0].p)||pts[0].p*0.02||1);
}
function _liteArcControlXY(x1,y1,x2,y2,tx,ty){
  if(!Number.isFinite(tx)||!Number.isFinite(ty))return null;
  const midX=(x1+x2)/2,midY=(y1+y2)/2;
  return{cx:2*tx-midX,cy:2*ty-midY};
}
function _liteQuadDist(px,py,x1,y1,cx,cy,x2,y2){
  let min=Infinity;
  for(let i=0;i<=20;i++){
    const t=i/20,mt=1-t;
    const bx=mt*mt*x1+2*mt*t*cx+t*t*x2,by=mt*mt*y1+2*mt*t*cy+t*t*y2;
    const dist=Math.hypot(px-bx,py-by);
    if(dist<min)min=dist;
  }
  return min;
}
function _liteDrawWideArrow(ctx,x1,y1,x2,y2,color,widthScale){
  const dx=x2-x1,dy=y2-y1,len=Math.hypot(dx,dy);
  if(len<1e-3)return;
  const ws=Number.isFinite(widthScale)?widthScale/2:1;
  const ux=dx/len,uy=dy/len,px=-uy,py=ux;
  const headLen=Math.max(10,Math.min(len*.42,32));
  const shaftW=Math.max(2,Math.min(len*.09,7))*ws;
  const headW=Math.max(10,Math.min(len*.34,26))*ws;
  const baseT=Math.max(0,len-headLen);
  const bx=x1+ux*baseT,by=y1+uy*baseT;
  ctx.save();
  ctx.beginPath();
  ctx.moveTo(x1,y1);
  ctx.lineTo(bx+px*shaftW/2,by+py*shaftW/2);
  ctx.lineTo(bx+px*headW/2,by+py*headW/2);
  ctx.lineTo(x2,y2);
  ctx.lineTo(bx-px*headW/2,by-py*headW/2);
  ctx.lineTo(bx-px*shaftW/2,by-py*shaftW/2);
  ctx.closePath();
  ctx.fillStyle=color;
  ctx.fill();
  ctx.restore();
}
function _liteDrawShapeToCanvas(ctx,d){
  const pts=d.points,selected=(d.id===_liteSelectedId);
  if(d.type==='text'){
    const x=_liteLogicalToX(pts[0]),y=_litePriceToY(pts[0].p);
    if(x===null||y===null)return;
    const m=_liteTextBoxMetrics(d);if(!m)return;
    ctx.save();
    if(d.bg){ctx.fillStyle=d.bg;ctx.fillRect(x,y,m.width,m.height);}
    ctx.font=_liteTextFontCSS(m.size,m.family);
    ctx.textBaseline='top';
    ctx.fillStyle=d.color||'#111827';
    for(let i=0;i<m.lines.length;i++)ctx.fillText(m.lines[i],x+m.pad,y+m.pad+i*m.lh);
    if(selected){
      ctx.strokeStyle='#1a56db';ctx.setLineDash([3,3]);ctx.lineWidth=1;
      ctx.strokeRect(x+.5,y+.5,m.width,m.height);
    }
    ctx.restore();
    if(selected)_liteDrawHandle(ctx,x,y);
    return;
  }
  if(d.type==='zigzag'){
    const color=d.color||_liteDrawColor;
    if(pts.length){
      const scr=[];
      for(const pt of pts){
        const xx=_liteLogicalToX(pt),yy=_litePriceToY(pt.p);
        if(xx!==null&&yy!==null)scr.push({x:xx,y:yy});
      }
      if(scr.length>=3&&!d.noFill){
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(scr[0].x,scr[0].y);
        for(let i=1;i<scr.length;i++)ctx.lineTo(scr[i].x,scr[i].y);
        ctx.closePath();
        ctx.fillStyle=_liteHexAlpha(color,.12);
        ctx.fill();
        ctx.restore();
      }
      ctx.save();ctx.strokeStyle=color;ctx.lineWidth=selected?2:1.4;ctx.lineJoin='round';
      ctx.beginPath();
      let started=false;
      for(const p of scr){
        if(!started){ctx.moveTo(p.x,p.y);started=true;}else ctx.lineTo(p.x,p.y);
      }
      if(started)ctx.stroke();
      ctx.restore();
      if(d._hover&&pts.length){
        const last=pts[pts.length-1];
        const lx=_liteLogicalToX(last),ly=_litePriceToY(last.p);
        const hx=_liteLogicalToX(d._hover),hy=_litePriceToY(d._hover.p);
        if(lx!==null&&ly!==null&&hx!==null&&hy!==null)_liteDrawLine(ctx,lx,ly,hx,hy,_liteHexAlpha(color,.5),[4,3]);
      }
      if(selected)for(const pt of pts){const xx=_liteLogicalToX(pt),yy=_litePriceToY(pt.p);if(xx!==null&&yy!==null)_liteDrawHandle(ctx,xx,yy);}
    }
    return;
  }
  if(pts.length<2)return;
  const x1=_liteLogicalToX(pts[0]),y1=_litePriceToY(pts[0].p);
  const x2=_liteLogicalToX(pts[1]),y2=_litePriceToY(pts[1].p);
  if(x1===null||y1===null||x2===null||y2===null)return;
  const color=d.color||_liteDrawColor;
  if(d.type==='trendline'){
    _liteDrawLine(ctx,x1,y1,x2,y2,color,d.dash?[5,4]:null);
    if(selected){_liteDrawHandle(ctx,x1,y1);_liteDrawHandle(ctx,x2,y2);}
  }else if(d.type==='hline'){
    const plotW=_liteMainPlotWidth();
    ctx.save();ctx.strokeStyle=color;ctx.lineWidth=selected?1.8:1.2;if(d.dash)ctx.setLineDash([5,4]);
    ctx.beginPath();ctx.moveTo(0,y1);ctx.lineTo(plotW,y1);ctx.stroke();ctx.restore();
    if(selected)_liteDrawHandle(ctx,plotW/2,y1);
  }else if(d.type==='vline'){
    ctx.save();ctx.strokeStyle=color;ctx.lineWidth=selected?1.8:1.2;if(d.dash)ctx.setLineDash([5,4]);
    ctx.beginPath();ctx.moveTo(x1,0);ctx.lineTo(x1,DOM.liteChart.clientHeight);ctx.stroke();ctx.restore();
    if(selected)_liteDrawHandle(ctx,x1,DOM.liteChart.clientHeight/2);
  }else if(d.type==='rect'){
    ctx.save();ctx.strokeStyle=color;ctx.fillStyle=_liteHexAlpha(color,.10);
    ctx.lineWidth=selected?1.8:1.2;const rx=Math.min(x1,x2),ry=Math.min(y1,y2),rw=Math.abs(x2-x1),rh=Math.abs(y2-y1);
    ctx.fillRect(rx,ry,rw,rh);ctx.strokeRect(rx,ry,rw,rh);ctx.restore();
    if(selected)_liteDrawCornerHandles(ctx,x1,y1,x2,y2);
    // Nhãn % chỉ hiện realtime lúc đang vẽ dở, hoặc khi bật tuỳ chọn hiển thị (d.showPct).
    const pct=(d===_liteLinePending||d.showPct)?_liteRectPct(d):null;
    if(pct!==null){
      const pctColor=pct>=0?'#16a34a':'#ef4444';
      const pctText=(pct>=0?'+':'')+pct.toFixed(2)+'%';
      ctx.save();
      ctx.font='bold 11px "IBM Plex Mono",monospace';
      ctx.textAlign='center';ctx.textBaseline='middle';
      const tw=ctx.measureText(pctText).width,boxH=15;
      const lx=rx+rw/2;
      let boxY=pct>=0?(ry-3-boxH):(ry+rh+3);
      if(pct>=0&&boxY<0)boxY=ry+3;
      if(pct<0&&boxY+boxH>DOM.liteChart.clientHeight)boxY=ry+rh-3-boxH;
      ctx.fillStyle='rgba(255,255,255,.88)';
      ctx.fillRect(lx-tw/2-4,boxY,tw+8,boxH);
      ctx.strokeStyle=_liteHexAlpha(pctColor,.4);ctx.lineWidth=1;
      ctx.strokeRect(lx-tw/2-4,boxY,tw+8,boxH);
      ctx.fillStyle=pctColor;
      ctx.fillText(pctText,lx,boxY+boxH/2+0.5);
      ctx.restore();
    }
  }else if(d.type==='channel'){
    // Kênh (2 cạnh+nền) chỉ hiện khi đã xác lập điểm thứ 3 (độ rộng); bước 1 chỉ hiện đường chéo xem trước.
    if(pts[2]&&Number.isFinite(pts[2].offsetPrice)){
      const offPrice=pts[2].offsetPrice;
      const y1b=_litePriceToY(pts[0].p+offPrice),y2b=_litePriceToY(pts[1].p+offPrice);
      if(y1b!==null&&y2b!==null){
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(x1,y1);ctx.lineTo(x2,y2);ctx.lineTo(x2,y2b);ctx.lineTo(x1,y1b);ctx.closePath();
        ctx.fillStyle=_liteHexAlpha(color,.12);ctx.fill();
        ctx.restore();
        // đường giữa: nét đứt, mờ, chia đôi kênh
        _liteDrawLine(ctx,x1,(y1+y1b)/2,x2,(y2+y2b)/2,_liteHexAlpha(color,.5),[4,3]);
      }
      // 2 cạnh biên kênh: nét liền, đậm
      ctx.save();ctx.strokeStyle=color;ctx.lineWidth=selected?2.6:2.1;ctx.lineCap='round';
      ctx.beginPath();ctx.moveTo(x1,y1);ctx.lineTo(x2,y2);ctx.stroke();
      if(y1b!==null&&y2b!==null){ctx.beginPath();ctx.moveTo(x1,y1b);ctx.lineTo(x2,y2b);ctx.stroke();}
      ctx.restore();
      if(selected){
        _liteDrawHandle(ctx,x1,y1);_liteDrawHandle(ctx,x2,y2);
        if(y1b!==null&&y2b!==null){_liteDrawHandle(ctx,x1,y1b);_liteDrawHandle(ctx,x2,y2b);}
      }
    }else{
      _liteDrawLine(ctx,x1,y1,x2,y2,color,[5,4]);
      if(selected){_liteDrawHandle(ctx,x1,y1);_liteDrawHandle(ctx,x2,y2);}
    }
  }else if(d.type==='arrow'){
    const aw=Number.isFinite(d.arrowW)?d.arrowW:2;
    if(d.wide){
      _liteDrawWideArrow(ctx,x1,y1,x2,y2,color,aw);
    }else{
      _liteDrawLine(ctx,x1,y1,x2,y2,color,d.dash?[5,4]:null,aw);
      const ang=Math.atan2(y2-y1,x2-x1),headLen=8+aw*3;
      ctx.save();ctx.fillStyle=color;ctx.strokeStyle=color;ctx.lineWidth=aw;
      ctx.beginPath();
      ctx.moveTo(x2,y2);
      ctx.lineTo(x2-headLen*Math.cos(ang-Math.PI/7),y2-headLen*Math.sin(ang-Math.PI/7));
      ctx.lineTo(x2-headLen*Math.cos(ang+Math.PI/7),y2-headLen*Math.sin(ang+Math.PI/7));
      ctx.closePath();ctx.fill();
      ctx.restore();
    }
    if(selected){_liteDrawHandle(ctx,x1,y1);_liteDrawHandle(ctx,x2,y2);}
  }else if(d.type==='arc'){
    // Đường cong bán nguyệt: bước 2 rê chuột tự do chọn điểm đáy; quy đổi sang pixel trước rồi tính control-point (_liteArcControlXY) để cong luôn đi đúng qua vị trí chuột.
    const tx=pts[2]?_liteLogicalToX(pts[2]):null,ty=pts[2]?_litePriceToY(pts[2].p):null;
    const ctrl=(tx!==null&&ty!==null)?_liteArcControlXY(x1,y1,x2,y2,tx,ty):null;
    if(ctrl){
      const cx=ctrl.cx,cy=ctrl.cy;
      // Tô màu phần diện tích giữa dây cung và đường cong, giống dải màu Kênh giá.
      if(cx!==null&&cy!==null){
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(x1,y1);
        ctx.quadraticCurveTo(cx,cy,x2,y2);
        ctx.lineTo(x1,y1);
        ctx.closePath();
        ctx.fillStyle=_liteHexAlpha(color,.12);
        ctx.fill();
        ctx.restore();
      }
      ctx.save();ctx.strokeStyle=color;ctx.lineWidth=selected?2.4:1.8;ctx.lineCap='round';
      if(d.dash)ctx.setLineDash([5,4]);
      ctx.beginPath();ctx.moveTo(x1,y1);
      if(cx!==null&&cy!==null)ctx.quadraticCurveTo(cx,cy,x2,y2);else ctx.lineTo(x2,y2);
      ctx.stroke();ctx.restore();
      if(selected){
        _liteDrawHandle(ctx,x1,y1);_liteDrawHandle(ctx,x2,y2);
        // Handle hiển thị đúng tại điểm đáy (nơi chuột đã rê tới), trực quan hơn control-point toán học.
        const tx=_liteLogicalToX(pts[2]),ty=_litePriceToY(pts[2].p);
        if(tx!==null&&ty!==null)_liteDrawHandle(ctx,tx,ty);
      }
    }else{
      _liteDrawLine(ctx,x1,y1,x2,y2,color,[5,4]);
      if(selected){_liteDrawHandle(ctx,x1,y1);_liteDrawHandle(ctx,x2,y2);}
    }
  }else if(d.type==='position'){
    const entryP=pts[0].p,targetP=pts[1].p;
    const stopP=Number.isFinite(d.stopP)?d.stopP:(2*entryP-targetP);
    const hasT2=Number.isFinite(d.target2P);
    const entryY=y1,targetY=y2,stopY=_litePriceToY(stopP);
    const target2Y=hasT2?_litePriceToY(d.target2P):null;
    const rx=Math.min(x1,x2),rw=Math.abs(x2-x1);
    const targetColor=d.targetColor||'#26a69a';
    ctx.save();
    ctx.fillStyle=_liteHexAlpha(targetColor,hasT2?.09:.16);ctx.fillRect(rx,Math.min(entryY,targetY),rw,Math.abs(entryY-targetY));
    if(stopY!==null)ctx.fillStyle='rgba(239,83,80,.16)',ctx.fillRect(rx,Math.min(entryY,stopY),rw,Math.abs(entryY-stopY));
    if(target2Y!==null)ctx.fillStyle=_liteHexAlpha(targetColor,.16),ctx.fillRect(rx,Math.min(targetY,target2Y),rw,Math.abs(targetY-target2Y));
    ctx.lineWidth=selected?2:1.4;
    _liteDrawLine(ctx,rx,entryY,rx+rw,entryY,'#c1c7d0');
    _liteDrawLine(ctx,rx,targetY,rx+rw,targetY,targetColor,null,hasT2?0.6:1.4);
    if(stopY!==null)_liteDrawLine(ctx,rx,stopY,rx+rw,stopY,'#ef5350');
    if(target2Y!==null)_liteDrawLine(ctx,rx,target2Y,rx+rw,target2Y,targetColor);
    ctx.font='10px "IBM Plex Mono",monospace';
    ctx.fillStyle='#111827';ctx.fillText('Entry '+fmtLiteNum(entryP),rx+4,entryY-3);
    const pctT=entryP?((targetP-entryP)/entryP*100):0;
    const pctS=entryP?((stopP-entryP)/entryP*100):0;
    ctx.fillStyle=targetColor;ctx.fillText(`${hasT2?'Target 1':'Target'} ${fmtLiteNum(targetP)} (${pctT>=0?'+':''}${pctT.toFixed(2)}%)`,rx+4,targetY-3);
    if(stopY!==null){ctx.fillStyle='#ef5350';ctx.fillText(`Stop ${fmtLiteNum(stopP)} (${pctS>=0?'+':''}${pctS.toFixed(2)}%)`,rx+4,stopY+11);}
    if(target2Y!==null){
      const pctT2=entryP?((d.target2P-entryP)/entryP*100):0;
      ctx.fillStyle=targetColor;ctx.fillText(`Target 2 ${fmtLiteNum(d.target2P)} (${pctT2>=0?'+':''}${pctT2.toFixed(2)}%)`,rx+4,target2Y-3);
    }
    ctx.restore();
    if(selected){
      _liteDrawCornerHandles(ctx,x1,y1,x2,y2);
      _liteDrawHandlePair(ctx,rx,rw,stopY!==null?stopY:entryY);
      if(target2Y!==null)_liteDrawHandlePair(ctx,rx,rw,target2Y);
    }
  }
}
// _liteHexAlpha chỉ là lớp mỏng gọi lại _liteHexToRgba với màu fallback riêng (#1a56db), không tự parse hex nữa.
function _liteHexAlpha(hex,a){
  return _liteHexToRgba(hex,a,'26,86,219');
}
function _liteTimeToX(t){
  const c=_liteChart&&_liteChart.timeScale().timeToCoordinate(t);
  return Number.isFinite(c)?c:null;
}
function _liteMainPlotWidth(){
  const w=DOM.liteChart?.clientWidth||0;
  let axisW=70;
  try{
    const psW=_liteChart&&_liteChart.priceScale('right')&&_liteChart.priceScale('right').width();
    if(Number.isFinite(psW)&&psW>0)axisW=psW;
  }catch(e){}
  return Math.max(0,w-axisW);
}
function _liteClipMainPlot(ctx){
  ctx.beginPath();
  const hasVisibleTimeScale=_liteChart?.timeScale()?.options?.()?.visible!==false;
  const plotH=(DOM.liteChart?.clientHeight||0)-(hasVisibleTimeScale?26:0);
  ctx.rect(0,0,_liteMainPlotWidth(),plotH);
  ctx.clip();
}
function _liteDrawBBBand(ctx){
  if(!_liteBBFillData||!_liteChart)return;
  const{upper,mid,lower,color}=_liteBBFillData;
  if(!upper||!lower||!upper.length||!lower.length)return;
  ctx.save();
  _liteClipMainPlot(ctx);
  ctx.beginPath();
  let started=false;
  for(let i=0;i<upper.length;i++){
    const x=_liteTimeToX(upper[i].time),y=_litePriceToY(upper[i].value);
    if(x===null||y===null)continue;
    if(!started){ctx.moveTo(x,y);started=true;}else ctx.lineTo(x,y);
  }
  for(let i=lower.length-1;i>=0;i--){
    const x=_liteTimeToX(lower[i].time),y=_litePriceToY(lower[i].value);
    if(x===null||y===null)continue;
    ctx.lineTo(x,y);
  }
  if(started){ctx.closePath();ctx.fillStyle=_liteHexAlpha(color,.075);ctx.fill();}
  const _drawBBLine=(pts,dash,alpha)=>{
    ctx.beginPath();if(dash)ctx.setLineDash(dash);else ctx.setLineDash([]);
    ctx.strokeStyle=_liteHexToRgba(color,alpha);ctx.lineWidth=1;
    let st=false;
    for(let i=0;i<pts.length;i++){
      const x=_liteTimeToX(pts[i].time),y=_litePriceToY(pts[i].value);
      if(x===null||y===null)continue;
      if(!st){ctx.moveTo(x,y);st=true;}else ctx.lineTo(x,y);
    }
    if(st)ctx.stroke();
  };
  _drawBBLine(upper,null,.85);
  _drawBBLine(lower,null,.85);
  if(mid&&mid.length)_drawBBLine(mid,[4,4],.4);
  ctx.restore();
}
function _liteDrawTrendCloud(ctx){
  if(!_liteTrendFillData||!_liteChart||!_liteTrendFillData.length)return;
  const pts=_liteTrendFillData;
  ctx.save();
  _liteClipMainPlot(ctx);
  let i=0;
  while(i<pts.length){
    const trend=pts[i].trend;
    let j=i+1;
    while(j<pts.length&&pts[j].trend===trend)j++;
    const seg=pts.slice(i,j);
    ctx.beginPath();
    let started=false;
    for(let k=0;k<seg.length;k++){
      const x=_liteTimeToX(seg[k].time),y=_litePriceToY(seg[k].top);
      if(x===null||y===null)continue;
      if(!started){ctx.moveTo(x,y);started=true;}else ctx.lineTo(x,y);
    }
    for(let k=seg.length-1;k>=0;k--){
      const x=_liteTimeToX(seg[k].time),y=_litePriceToY(seg[k].bottom);
      if(x===null||y===null)continue;
      ctx.lineTo(x,y);
    }
    if(started){
      const col=trend===1?(_liteIndColors['trend-up']||'#64fa96'):(_liteIndColors['trend-down']||'#fa9696');
      ctx.fillStyle=_liteHexAlpha(col,trend===1?.28:.24);
      ctx.fill();
    }
    i=j;
  }
  ctx.restore();
}
// Vẽ mũi tên báo mua thật (đầu tam giác+thân que), đặt cách xa dưới low hơn marker mặc định của thư viện để tránh đụng bấc nến/volume.
function _liteDrawBuyArrow(ctx){
  if(!_liteBuyArrowData||!_liteChart||!_liteCandle||!_liteData.length)return;
  // Đọc live nến cuối cùng tại thời điểm vẽ (không lưu sẵn) — mũi tên luôn bám đúng tâm nến hiện tại.
  const lastBar=_liteData[_liteData.length-1];
  if(_liteBuyArrowData.date&&liteTimeKey(lastBar.time)!==_liteBuyArrowData.date)return;
  const{color}=_liteBuyArrowData;
  const x=_liteTimeToX(lastBar.time),yLow=_litePriceToY(lastBar.low);
  if(x===null||yLow===null)return;
  const yOpen=_litePriceToY(lastBar.open),yClose=_litePriceToY(lastBar.close);
  if(yOpen===null||yClose===null)return;
  if(yLow<Math.max(yOpen,yClose))return;
  // GAP: khoảng cách xuống dưới low tới đuôi mũi tên. HEAD_H/HEAD_HALF_W: tam giác đầu. SHAFT_*: thân que.
  const GAP=14,HEAD_H=6,HEAD_HALF_W=2.5,SHAFT_H=5,SHAFT_HALF_W=1;
  const yTip=yLow+GAP;              // đỉnh mũi tên, hướng lên phía nến
  const yHeadBase=yTip+HEAD_H;      // đáy tam giác đầu mũi tên = đỉnh thân que
  ctx.save();
  _liteClipMainPlot(ctx);
  ctx.fillStyle=color;
  // Đầu mũi tên (tam giác)
  ctx.beginPath();
  ctx.moveTo(x,yTip);
  ctx.lineTo(x-HEAD_HALF_W,yHeadBase);
  ctx.lineTo(x+HEAD_HALF_W,yHeadBase);
  ctx.closePath();
  ctx.fill();
  // Thân mũi tên (que mảnh)
  ctx.fillRect(x-SHAFT_HALF_W,yHeadBase,SHAFT_HALF_W*2,SHAFT_H);
  ctx.restore();
}
function _liteDrawHistorySignalDots(ctx){
  if(!_liteHistorySignals||!_liteHistorySignals.length||!_liteChart||!_liteData.length)return;
  if(!_liteChecked('signalgrp_on')||!_liteChecked('signal'))return;
  const hasVisibleTimeScale=_liteChart?.timeScale()?.options?.()?.visible!==false;
  const plotH=(DOM.liteChart?.clientHeight||0)-(hasVisibleTimeScale?26:0);
  const H_DASH=2;
  const yDash=Math.max(0,Math.round(plotH-H_DASH));
  if(yDash<=0)return;
  ctx.save();
  _liteClipMainPlot(ctx);
  ctx.fillStyle='#d946ef';
  for(let i=0;i<_liteHistorySignals.length;i++){
    const x=_liteTimeToX(_liteHistorySignals[i]);
    if(x===null)continue;
    ctx.fillRect(Math.round(x-2.5),yDash,5,H_DASH);
  }
  ctx.restore();
}
function redrawLiteDrawings(){
  _liteUpdateCompareBadge();
  if(!_liteDrawCtx||!DOM.liteDrawCanvas)return;
  const w=DOM.liteChart.clientWidth,h=DOM.liteChart.clientHeight;
  if(_liteChartLoading){
    _liteDrawCtx.clearRect(0,0,w,h);
    return;
  }
  _liteDrawCtx.clearRect(0,0,w,h);_liteDrawCtx.save();_liteClipMainPlot(_liteDrawCtx);
  _liteDrawTrendCloud(_liteDrawCtx);
  _liteDrawBBBand(_liteDrawCtx);
  _liteDrawBuyArrow(_liteDrawCtx);
  _liteDrawHistorySignalDots(_liteDrawCtx);
  for(const d of _liteDrawings)_liteDrawShapeToCanvas(_liteDrawCtx,d);
  if(_liteDrawActive)_liteDrawShapeToCanvas(_liteDrawCtx,_liteDrawActive);
  if(_liteChannelPending)_liteDrawShapeToCanvas(_liteDrawCtx,_liteChannelPending);
  if(_liteArcPending)_liteDrawShapeToCanvas(_liteDrawCtx,_liteArcPending);
  if(_liteZigzagPending)_liteDrawShapeToCanvas(_liteDrawCtx,_liteZigzagPending);
  if(_liteLinePending)_liteDrawShapeToCanvas(_liteDrawCtx,_liteLinePending);
  _liteDrawCtx.restore();_liteUpdateFloatingBar();
}
function _liteFinishZigzag(){
  if(!_liteZigzagPending)return false;
  const pend=_liteZigzagPending;
  pend._hover=null;
  _liteZigzagPending=null;
  if(pend.points.length>=2){
    _liteDrawings.push(pend);
    saveLiteDrawings();
    _liteSelectShape(pend.id);
  }else{
    redrawLiteDrawings();
  }
  return true;
}
function _liteApplyTextInputStyle(){
  if(!DOM.liteTextInput)return;
  DOM.liteTextInput.style.color=_liteDrawColor;
  DOM.liteTextInput.style.fontSize=_liteTextSize+'px';
  DOM.liteTextInput.style.fontFamily=LITE_TEXT_FONT_CSS[_liteTextFont]||LITE_TEXT_FONT_CSS.mono;
  DOM.liteTextInput.style.background=_liteTextBg||'rgba(255,255,255,.96)';
}
function _liteOpenTextInput(p0,ev,editingShape){
  if(!DOM.liteTextInput)return;
  if(ev&&ev.preventDefault)ev.preventDefault();
  let x,y;
  if(ev){({x,y}=_liteXYFromEvent(ev));}
  else{x=_liteLogicalToX(p0);y=_litePriceToY(p0.p);}
  if(x===null||x===undefined||y===null||y===undefined)return;
  _liteTextEditPos=p0;
  _liteTextEditId=editingShape?editingShape.id:null;
  if(editingShape){
    _liteDrawColor=editingShape.color||_liteDrawColor;
    _liteTextSize=editingShape.fontSize||13;
    _liteTextFont=editingShape.fontFamily||'mono';
    _liteTextBg=editingShape.bg||'';
    DOM.liteTextInput.value=editingShape.text||'';
  }else{
    DOM.liteTextInput.value='';
  }
  DOM.liteTextInput.style.left=x+'px';
  DOM.liteTextInput.style.top=Math.max(0,y)+'px';
  _liteApplyTextInputStyle();
  DOM.liteTextInput.classList.add('on');
  // Focus ngay, rồi focus lại ở animation frame kế tiếp — phòng khi trình duyệt chưa layout xong.
  DOM.liteTextInput.focus();
  if(editingShape){const v=DOM.liteTextInput.value;DOM.liteTextInput.setSelectionRange(v.length,v.length);}
  requestAnimationFrame(()=>DOM.liteTextInput.focus());
}
function _liteCommitTextInput(){
  if(!DOM.liteTextInput||!_liteTextEditPos)return null;
  const text=(DOM.liteTextInput.value||'').replace(/\s+$/,'');
  const p0=_liteTextEditPos;
  const editId=_liteTextEditId;
  DOM.liteTextInput.classList.remove('on');
  DOM.liteTextInput.value='';
  _liteTextEditPos=null;
  _liteTextEditId=null;
  if(!text){
    if(editId!=null){_liteDrawings=_liteDrawings.filter(d=>d.id!==editId);saveLiteDrawings();redrawLiteDrawings();}
    return null;
  }
  if(editId!=null){
    const d=_liteDrawings.find(x=>x.id===editId);
    if(d){
      d.text=text;d.color=_liteDrawColor;d.fontSize=_liteTextSize;d.fontFamily=_liteTextFont;d.bg=_liteTextBg||null;
      saveLiteDrawings();
      _liteSelectShape(editId);
      return editId;
    }
  }
  const id=_liteDrawSeq++;
  _liteDrawings.push({id,type:'text',points:[p0],text,color:_liteDrawColor,fontSize:_liteTextSize,fontFamily:_liteTextFont,bg:_liteTextBg||null});
  saveLiteDrawings();
  _liteSelectShape(id);
  return id;
}
function _liteCloseTextInput(){
  if(!DOM.liteTextInput)return;
  DOM.liteTextInput.classList.remove('on');
  DOM.liteTextInput.value='';
  _liteTextEditPos=null;
  _liteTextEditId=null;
}
function setLiteDrawTool(tool){
  const prevTool=_liteDrawTool,hadZigzag=_liteZigzagPending;
  _liteDrawTool=tool||'cursor';
  if(_liteDrawTool!=='channel')_liteChannelPending=null;
  if(_liteDrawTool!=='arc')_liteArcPending=null;
  if(_liteDrawTool!=='zigzag'&&prevTool==='zigzag'&&hadZigzag)_liteFinishZigzag();
  else if(_liteDrawTool!=='zigzag')_liteZigzagPending=null;
  if(_liteDrawTool!=='text'&&_liteTextEditPos)_liteCommitTextInput();
  if(_liteLinePending&&_liteLinePending.type!==_liteDrawTool)_liteLinePending=null;
  if(_liteDrawTool!=='cursor')_liteSelectedId=null;
  DOM.liteDrawToolbar?.querySelectorAll('.lite-draw-btn[data-tool]').forEach(b=>b.classList.toggle('on',b.dataset.tool===_liteDrawTool));
  if(DOM.liteDrawCanvas)DOM.liteDrawCanvas.classList.toggle('drawing',_liteDrawTool!=='cursor');
  if(DOM.liteChart)DOM.liteChart.style.cursor='';
  _liteHideRectTooltip();
  redrawLiteDrawings();
}
function _liteShapeAnchor(d){
  const pts=d.points;
  if(!pts||!pts.length)return null;
  if(d.type==='text'){
    const x=_liteLogicalToX(pts[0]),y=_litePriceToY(pts[0].p);
    if(x===null||y===null)return null;
    const m=_liteTextBoxMetrics(d);
    const w=m?m.width:0;
    return{x:x+w/2,y:y-6};
  }
  if(pts.length<2)return null;
  const x1=_liteLogicalToX(pts[0]),y1=_litePriceToY(pts[0].p);
  const x2=_liteLogicalToX(pts[1]),y2=_litePriceToY(pts[1].p);
  if(x1===null||y1===null||x2===null||y2===null)return null;
  if(d.type==='hline')return{x:_liteMainPlotWidth()/2,y:y1};
  if(d.type==='vline')return{x:x1,y:12};
  if(d.type==='position'){
    const entryP=pts[0].p,targetP=pts[1].p;
    const stopP=Number.isFinite(d.stopP)?d.stopP:(2*entryP-targetP);
    const stopY=_litePriceToY(stopP);
    const ys=[y1,y2,stopY!==null?stopY:y1];
    if(Number.isFinite(d.target2P)){
      const t2y=_litePriceToY(d.target2P);
      if(t2y!==null)ys.push(t2y);
    }
    return{x:(x1+x2)/2,y:Math.min(...ys)};
  }
  if(d.type==='channel'){
    // Lấy điểm cao nhất trong cả 4 góc kênh (kể cả 2 góc đã dịch offset) để thanh điều chỉnh luôn nằm hẳn trên đỉnh kênh, kể cả khi kênh nghiêng.
    const offPrice=_liteChannelOffset(d);
    const y1b=_litePriceToY(pts[0].p+offPrice),y2b=_litePriceToY(pts[1].p+offPrice);
    const ys=[y1,y2];
    if(y1b!==null)ys.push(y1b);
    if(y2b!==null)ys.push(y2b);
    return{x:(x1+x2)/2,y:Math.min(...ys)};
  }
  if(d.type==='arc'){
    const ty=(pts[2]&&Number.isFinite(pts[2].p))?_litePriceToY(pts[2].p):null;
    return{x:(x1+x2)/2,y:Math.min(y1,y2,ty!==null?ty:Math.min(y1,y2))};
  }
  if(d.type==='zigzag'){
    let minY=Infinity,sumX=0,n=0;
    for(const pt of pts){
      const xx=_liteLogicalToX(pt),yy=_litePriceToY(pt.p);
      if(xx===null||yy===null)continue;
      minY=Math.min(minY,yy);sumX+=xx;n++;
    }
    return n?{x:sumX/n,y:minY}:null;
  }
  if(d.type==='rect'){
    const top=Math.min(y1,y2);
    // Nhãn % vẽ trên cạnh hộp khi giá tăng (đẩy anchor lên để không đè thanh công cụ), dưới hộp khi giá giảm.
    const pct=d.showPct?_liteRectPct(d):null;
    return{x:(x1+x2)/2,y:(pct!==null&&pct>=0)?top-18:top};
  }
  return{x:(x1+x2)/2,y:Math.min(y1,y2)};
}
// Lấy hình đang được chọn (theo _liteSelectedId) — gộp lại 1 chỗ duy nhất thay vì lặp lại cùng 1 biểu thức tra cứu ở rất nhiều handler bên dưới.
function _liteGetSelectedShape(){
  return _liteSelectedId!=null?_liteDrawings.find(d=>d.id===_liteSelectedId):null;
}
function _liteUpdateFloatingBar(){
  if(!DOM.liteShapeBar)return;
  const d=_liteGetSelectedShape();
  if(!d){DOM.liteShapeBar.classList.remove('on');return;}
  const anchor=_liteShapeAnchor(d);
  if(!anchor){DOM.liteShapeBar.classList.remove('on');return;}
  DOM.liteShapeBar.classList.add('on');
  DOM.liteShapeBar.style.left=Math.max(30,Math.min((DOM.liteChart?.clientWidth||600)-30,anchor.x))+'px';
  DOM.liteShapeBar.style.top=Math.max(24,anchor.y)+'px';
  const isText=d.type==='text',isPosition=d.type==='position';
  if(DOM.liteShapeColor){
    DOM.liteShapeColor.style.display=isPosition?'none':'';
    if(d.color)DOM.liteShapeColor.value=d.color;
  }
  if(DOM.liteShapeTargetColor){
    DOM.liteShapeTargetColor.style.display=isPosition?'':'none';
    DOM.liteShapeTargetColor.value=d.targetColor||'#26a69a';
  }
  if(DOM.liteShapeTarget2){
    DOM.liteShapeTarget2.style.display=isPosition?'':'none';
    DOM.liteShapeTarget2.classList.toggle('on',isPosition&&Number.isFinite(d.target2P));
  }
  if(DOM.liteShapeDash){
    const supportsDash=d.type==='trendline'||d.type==='hline'||d.type==='vline';
    DOM.liteShapeDash.style.display=supportsDash?'':'none';
    DOM.liteShapeDash.classList.toggle('on',!!d.dash);
  }
  if(DOM.liteShapePct){
    const isRect=d.type==='rect';
    DOM.liteShapePct.style.display=isRect?'':'none';
    DOM.liteShapePct.classList.toggle('on',isRect&&!!d.showPct);
  }
  if(DOM.liteShapeArrowStyle){
    const isArrow=d.type==='arrow';
    DOM.liteShapeArrowStyle.style.display=isArrow?'':'none';
    DOM.liteShapeArrowStyle.classList.toggle('on',isArrow&&!!d.wide);
  }
  if(DOM.liteShapeArrowWidth){
    const isArrow=d.type==='arrow';
    DOM.liteShapeArrowWidth.style.display=isArrow?'':'none';
    if(isArrow)DOM.liteShapeArrowWidth.value=String(d.arrowW||2);
  }
  if(DOM.liteShapeZigzagFill){
    const isZZ=d.type==='zigzag';
    DOM.liteShapeZigzagFill.style.display=isZZ?'':'none';
    // "on" = đang ở trạng thái tắt dải màu (chỉ còn đường zigzag)
    DOM.liteShapeZigzagFill.classList.toggle('on',isZZ&&!!d.noFill);
  }
  if(DOM.liteShapeFontSize){
    DOM.liteShapeFontSize.style.display=isText?'':'none';
    if(isText)DOM.liteShapeFontSize.value=String(d.fontSize||13);
  }
  if(DOM.liteShapeFontFamily){
    DOM.liteShapeFontFamily.style.display=isText?'':'none';
    if(isText)DOM.liteShapeFontFamily.value=d.fontFamily||'mono';
  }
  if(DOM.liteShapeBgColor){
    DOM.liteShapeBgColor.style.display=isText?'':'none';
    if(isText)DOM.liteShapeBgColor.value=d.bg||'#ffffff';
  }
  if(DOM.liteShapeBgClear)DOM.liteShapeBgClear.style.display=isText?'':'none';
  if(DOM.liteShapeEdit)DOM.liteShapeEdit.style.display=isText?'':'none';
}
function _liteSelectShape(id){
  _liteSelectedId=id;
  const d=_liteDrawings.find(x=>x.id===id);
  if(d&&d.type!=='position'&&d.color&&DOM.liteDrawColor)DOM.liteDrawColor.value=d.color;
  redrawLiteDrawings();
  _liteUpdateFloatingBar();
}
// ─── Hit-testing (để chọn / kéo hình đã vẽ khi ở chế độ con trỏ) ───
function _liteSegDist(px,py,x1,y1,x2,y2){
  const dx=x2-x1,dy=y2-y1,len2=dx*dx+dy*dy;
  if(len2<1e-6)return Math.hypot(px-x1,py-y1);
  let t=((px-x1)*dx+(py-y1)*dy)/len2;t=Math.max(0,Math.min(1,t));
  return Math.hypot(px-(x1+t*dx),py-(y1+t*dy));
}
// Hit-test 4 góc khung 2-điểm (p0,p1 thật + c1,c2 là góc ảo ghép chéo) — dùng chung cho Hộp và Target.
function _liteCornerHitPart(x,y,x1,y1,x2,y2){
  if(Math.hypot(x-x1,y-y1)<=9)return'p0';
  if(Math.hypot(x-x2,y-y2)<=9)return'p1';
  if(Math.hypot(x-x1,y-y2)<=9)return'c1'; // góc ảo: x theo p0, y theo p1
  if(Math.hypot(x-x2,y-y1)<=9)return'c2'; // góc ảo: x theo p1, y theo p0
  return null;
}
function _liteHitTestShape(d,x,y){
  const pts=d.points;
  if(d.type==='text'){
    const px=_liteLogicalToX(pts[0]),py=_litePriceToY(pts[0].p);
    if(px===null||py===null)return null;
    const m=_liteTextBoxMetrics(d);
    const w=m?m.width:20,h=m?m.height:16;
    if(x>=px-LITE_HIT_TOL&&x<=px+w+LITE_HIT_TOL&&y>=py-LITE_HIT_TOL&&y<=py+h+LITE_HIT_TOL)return{part:'p0'};
    return null;
  }
  if(pts.length<2)return null;
  const x1=_liteLogicalToX(pts[0]),y1=_litePriceToY(pts[0].p);
  const x2=_liteLogicalToX(pts[1]),y2=_litePriceToY(pts[1].p);
  if(x1===null||y1===null||x2===null||y2===null)return null;
  if(d.type==='hline'){
    const plotW=_liteMainPlotWidth();
    return(x>=0&&x<=plotW&&Math.abs(y-y1)<=LITE_HIT_TOL)?{part:'line'}:null;
  }
  if(d.type==='vline')return Math.abs(x-x1)<=LITE_HIT_TOL?{part:'line'}:null;
  if(d.type==='trendline'||d.type==='arrow'){
    if(Math.hypot(x-x1,y-y1)<=9)return{part:'p0'};
    if(Math.hypot(x-x2,y-y2)<=9)return{part:'p1'};
    return _liteSegDist(x,y,x1,y1,x2,y2)<=LITE_HIT_TOL?{part:'line'}:null;
  }
  if(d.type==='zigzag'){
    for(let i=0;i<pts.length;i++){
      const px=_liteLogicalToX(pts[i]),py=_litePriceToY(pts[i].p);
      if(px!==null&&py!==null&&Math.hypot(x-px,y-py)<=9)return{part:'v'+i};
    }
    for(let i=0;i<pts.length-1;i++){
      const ax=_liteLogicalToX(pts[i]),ay=_litePriceToY(pts[i].p);
      const bx=_liteLogicalToX(pts[i+1]),by=_litePriceToY(pts[i+1].p);
      if(ax!==null&&ay!==null&&bx!==null&&by!==null&&_liteSegDist(x,y,ax,ay,bx,by)<=LITE_HIT_TOL)return{part:'line'};
    }
    return null;
  }
  if(d.type==='rect'){
    const c=_liteCornerHitPart(x,y,x1,y1,x2,y2);
    if(c)return{part:c};
    const rx=Math.min(x1,x2),ry=Math.min(y1,y2),rw=Math.abs(x2-x1),rh=Math.abs(y2-y1);
    if(x>=rx-LITE_HIT_TOL&&x<=rx+rw+LITE_HIT_TOL&&y>=ry-LITE_HIT_TOL&&y<=ry+rh+LITE_HIT_TOL)return{part:'line'};
    return null;
  }
  if(d.type==='channel'){
    const offPrice=_liteChannelOffset(d);
    const y1b=_litePriceToY(pts[0].p+offPrice),y2b=_litePriceToY(pts[1].p+offPrice);
    if(Math.hypot(x-x1,y-y1)<=9)return{part:'p0'};
    if(Math.hypot(x-x2,y-y2)<=9)return{part:'p1'};
    if(_liteSegDist(x,y,x1,y1,x2,y2)<=LITE_HIT_TOL)return{part:'line'};
    if(y1b!==null&&y2b!==null&&_liteSegDist(x,y,x1,y1b,x2,y2b)<=LITE_HIT_TOL)return{part:'offset'};
    return null;
  }
  if(d.type==='arc'){
    if(Math.hypot(x-x1,y-y1)<=9)return{part:'p0'};
    if(Math.hypot(x-x2,y-y2)<=9)return{part:'p1'};
    const tx=pts[2]?_liteLogicalToX(pts[2]):null,ty=pts[2]?_litePriceToY(pts[2].p):null;
    const ctrl=(tx!==null&&ty!==null)?_liteArcControlXY(x1,y1,x2,y2,tx,ty):null;
    if(ctrl){
      if(tx!==null&&ty!==null&&Math.hypot(x-tx,y-ty)<=9)return{part:'offset'};
      if(_liteQuadDist(x,y,x1,y1,ctrl.cx,ctrl.cy,x2,y2)<=LITE_HIT_TOL)return{part:'offset'};
    }
    if(_liteSegDist(x,y,x1,y1,x2,y2)<=LITE_HIT_TOL)return{part:'line'};
    return null;
  }
  if(d.type==='position'){
    const entryP=pts[0].p,targetP=pts[1].p;
    const stopP=Number.isFinite(d.stopP)?d.stopP:(2*entryP-targetP);
    const entryY=y1,targetY=y2,stopY=_litePriceToY(stopP);
    const target2Y=Number.isFinite(d.target2P)?_litePriceToY(d.target2P):null;
    const rx=Math.min(x1,x2),rw=Math.abs(x2-x1);
    const c=_liteCornerHitPart(x,y,x1,y1,x2,y2);
    if(c)return{part:c};
    if(x<rx-LITE_HIT_TOL||x>rx+rw+LITE_HIT_TOL)return null;
    if(Math.abs(x-rx)<=LITE_HIT_TOL)return{part:'edgeL'};
    if(Math.abs(x-(rx+rw))<=LITE_HIT_TOL)return{part:'edgeR'};
    if(Math.abs(y-targetY)<=LITE_HIT_TOL)return{part:'target'};
    if(target2Y!==null&&Math.abs(y-target2Y)<=LITE_HIT_TOL)return{part:'target2'};
    if(stopY!==null&&Math.abs(y-stopY)<=LITE_HIT_TOL)return{part:'stop'};
    const ys=[entryY,targetY,stopY!==null?stopY:entryY];
    if(target2Y!==null)ys.push(target2Y);
    const top=Math.min(...ys),bottom=Math.max(...ys);
    if(y>=top-LITE_HIT_TOL&&y<=bottom+LITE_HIT_TOL)return{part:'body'};
    return null;
  }
  return null;
}
function _liteHitTest(x,y){
  for(let i=_liteDrawings.length-1;i>=0;i--){
    const hit=_liteHitTestShape(_liteDrawings[i],x,y);
    if(hit)return{id:_liteDrawings[i].id,shape:_liteDrawings[i],part:hit.part};
  }
  return null;
}
const LITE_RECT_TOOLTIP_DELAY_MS=600;
let _liteRectTooltipTimer=null;
function _liteClearRectTooltipTimer(){
  if(_liteRectTooltipTimer){clearTimeout(_liteRectTooltipTimer);_liteRectTooltipTimer=null;}
}
function _liteHideRectTooltip(){
  _liteClearRectTooltipTimer();
  if(DOM.liteRectTooltip)DOM.liteRectTooltip.style.display='none';
}
function _liteRectPct(d){
  if(!d||d.type!=='rect'||!d.points||d.points.length<2)return null;
  const p0=d.points[0].p,p1=d.points[1].p;
  if(typeof p0!=='number'||typeof p1!=='number'||!p0)return null;
  return(p1-p0)/p0*100;
}
function _liteShowRectTooltip(hit,x,y){
  const tip=DOM.liteRectTooltip;
  if(!tip)return;
  const pct=_liteRectPct(hit.shape);
  if(pct===null){tip.style.display='none';return;}
  tip.textContent=(pct>=0?'+':'')+pct.toFixed(2)+'%';
  tip.style.color=pct>=0?'#16a34a':'#ef4444';
  tip.style.left=x+'px';
  tip.style.top=y+'px';
  tip.style.display='block';
}
function _liteApplyDrag(d,info,cur){
  const dl=cur.l-info.startL,dp=cur.p-info.startP,op=info.origPoints;
  const key=d.type+':'+info.part;
  const mvPt=(orig,dL,dP)=>_litePtWithTime(orig.l+dL,orig.p+dP);
  if(key==='trendline:p0'||key==='rect:p0'||key==='channel:p0'||key==='arrow:p0'||key==='arc:p0'||key==='position:p0')d.points[0]=mvPt(op[0],dl,dp);
  else if(key==='trendline:p1'||key==='rect:p1'||key==='channel:p1'||key==='arrow:p1'||key==='arc:p1'||key==='position:p1')d.points[1]=mvPt(op[1],dl,dp);
  else if(key==='rect:c1'||key==='position:c1'){
    d.points[0]=mvPt(op[0],dl,0);
    d.points[1]=mvPt(op[1],0,dp);
  }else if(key==='rect:c2'||key==='position:c2'){
    d.points[0]=mvPt(op[0],0,dp);
    d.points[1]=mvPt(op[1],dl,0);
  }else if(key==='trendline:line'||key==='rect:line'||key==='channel:line'||key==='arrow:line'){
    d.points[0]=mvPt(op[0],dl,dp);d.points[1]=mvPt(op[1],dl,dp);
  }else if(key==='arc:line'){
    d.points[0]=mvPt(op[0],dl,dp);d.points[1]=mvPt(op[1],dl,dp);
    if(op[2]&&Number.isFinite(op[2].l))d.points[2]=mvPt(op[2],dl,dp);
  }else if(key==='hline:line'){
    d.points[0]=mvPt(op[0],0,dp);d.points[1]=mvPt(op[1],0,dp);
  }else if(key==='vline:line'){
    d.points[0]=mvPt(op[0],dl,0);d.points[1]=mvPt(op[1],dl,0);
  }else if(key==='channel:offset'){
    d.points[2]={offsetPrice:(info.origOffsetPrice||0)+dp};
  }else if(key==='arc:offset'){
    const baseL=(op[2]&&Number.isFinite(op[2].l))?op[2].l:(op[0].l+op[1].l)/2;
    const baseP=(op[2]&&Number.isFinite(op[2].p))?op[2].p:(op[0].p+op[1].p)/2;
    d.points[2]=mvPt({l:baseL,p:baseP},dl,dp);
  }else if(d.type==='zigzag'&&info.part==='line'){
    d.points=op.map(pt=>mvPt(pt,dl,dp));
  }else if(d.type==='zigzag'&&info.part[0]==='v'){
    const idx=parseInt(info.part.slice(1),10);
    if(op[idx])d.points[idx]=mvPt(op[idx],dl,dp);
  }else if(key==='position:body'){
    d.points[0]=mvPt(op[0],dl,dp);d.points[1]=mvPt(op[1],dl,dp);
    d.stopP=(info.origStopP??(2*op[0].p-op[1].p))+dp;
    if(Number.isFinite(info.origTarget2P))d.target2P=info.origTarget2P+dp;
  }else if(key==='position:target'){
    d.points[1]=mvPt(op[1],0,dp);
  }else if(key==='position:target2'){
    d.target2P=(info.origTarget2P??d.target2P)+dp;
  }else if(key==='position:stop'){
    d.stopP=(info.origStopP??(2*op[0].p-op[1].p))+dp;
  }else if(key==='position:edgeL'){
    d.points[0]=mvPt(op[0],dl,0);
  }else if(key==='position:edgeR'){
    d.points[1]=mvPt(op[1],dl,0);
  }else if(key==='text:p0'){
    d.points[0]=mvPt(op[0],dl,dp);
  }
}
function _liteStartShapeDrag(hit,ev){
  const d=hit.shape;
  _liteSelectShape(d.id);
  const startPt=_litePtFromEvent(ev);if(!startPt)return;
  const normalizedPoints=(d.points||[]).map(pt=>{
    if(!pt)return pt;
    return{...pt,l:_litePtLogical(pt)};
  });
  _liteDragInfo={
    part:hit.part,
    origPoints:JSON.parse(JSON.stringify(normalizedPoints)),
    origStopP:d.stopP,
    origTarget2P:d.target2P,
    origOffsetPrice:d.points&&d.points[2]&&d.points[2].offsetPrice,
    startL:startPt.l,startP:startPt.p
  };
  const move=ev2=>{
    const anchor=(d.type==='trendline'||d.type==='arrow')&&(hit.part==='p0'||hit.part==='p1')?_liteDragInfo.origPoints[hit.part==='p0'?1:0]:null;
    const cur=_litePtFromEvent(ev2,anchor);if(!cur||!_liteDragInfo)return;
    _liteApplyDrag(d,_liteDragInfo,cur);
    redrawLiteDrawings();if((d.type==='hline'||d.type==='vline')&&_liteMoveXhair){const{x,y}=_liteXYFromEvent(ev2),p=d.points[0],pX=d.type==='vline'?(_liteLogicalToX(p.l)||x):x,pY=d.type==='hline'?(_litePriceToY(p.p)||y):y,tL=d.type==='vline'?p.l:cur.l,idx=Math.round(tL),b=(_liteData&&_liteData[idx])||null,tTs=d.type==='vline'?p.ts:cur.ts,tTxt=b?fmtLiteDate(b.time):(tTs?fmtLiteDate(new Date(tTs).toISOString().slice(0,10)):'');if(b&&b!==_liteHoverBar){_liteHoverBar=b;updateLiteTitle(b);updateLiteBigPrice(b);}_liteMoveXhair(pX,pY,fmtLiteNum(d.type==='hline'?p.p:cur.p),tTxt);}
  };
  const up=()=>{
    window.removeEventListener('pointermove',move);
    window.removeEventListener('pointerup',up);
    _liteDragInfo=null;
    saveLiteDrawings();if((d.type==='hline'||d.type==='vline')&&_liteHideXhair)_liteHideXhair();
  };
  window.addEventListener('pointermove',move);
  window.addEventListener('pointerup',up);
}
// Bảng màu khớp đúng CSS .rs-90/.rs-80/.rs-50/.rs-low (dùng chung cho badge tròn RS vẽ trên canvas screenshot).
function _liteRsBadgeColors(v){
  if(v>90)return{bg:'#f3e8ff',fg:'#7e22ce',bd:'#d8b4fe'};
  if(v>80)return{bg:'#dcfce7',fg:'#15803d',bd:'#86efac'};
  if(v>50)return{bg:'#fef9c3',fg:'#854d0e',bd:'#fde047'};
  return{bg:'#fee2e2',fg:'#b91c1c',bd:'#fecaca'};
}
// Đo vị trí/kích thước thật của 1 overlay TƯƠNG ĐỐI so với #lite-chart (panes[0] chụp từ đây nên
// toạ độ khớp thẳng với ảnh chụp). frameRect nhận từ ngoài truyền vào (không tự gọi
// getBoundingClientRect() ở đây) vì 1 lượt chụp gọi hàm này nhiều lần với cùng frameRect.
function _liteOverlayRect(el,frameRect,dpr){
  const r=el.getBoundingClientRect();
  return{x:(r.left-frameRect.left)*dpr,y:(r.top-frameRect.top)*dpr,w:r.width*dpr,h:r.height*dpr};
}
function _liteDrawTitleSegments(ctx,segments,x,y,dpr){
  for(const seg of segments){
    if(seg.color==='__html'){
      if(seg._rs!=null){
        // Vẽ badge tròn màu giống hệt .rs-badge trên DOM (không còn vẽ chữ "RS:xx" thuần).
        const c=_liteRsBadgeColors(seg._rs);
        const d=Math.round(22*dpr),r=d/2;
        const savedFont=ctx.font,savedAlign=ctx.textAlign;
        x+=Math.round(5*dpr);
        ctx.beginPath();
        ctx.arc(x+r,y,r,0,Math.PI*2);
        ctx.fillStyle=c.bg;ctx.fill();
        ctx.lineWidth=Math.max(1,dpr);
        ctx.strokeStyle=c.bd;ctx.stroke();
        ctx.fillStyle=c.fg;
        ctx.font=`800 ${Math.round(10*dpr)}px "IBM Plex Mono",monospace`;
        ctx.textAlign='center';
        ctx.fillText(String(seg._rs),x+r,y+dpr);
        ctx.textAlign=savedAlign||'left';
        ctx.font=savedFont;
        x+=d;
        continue;
      }
      // Segment HTML vẽ text thuần trên canvas (đã lọc bỏ trên mobile portrait — xem copyLiteChartImage).
      const col=seg.text.match(/color:([^"]+)"/)?.[1]||'#111827';
      const parts=seg._open!=null
        ?[{t:' O:',c:'#111827'},{t:seg._open||'',c:col}]
        :[{t:' H:',c:'#111827'},{t:seg._high||'',c:col},{t:' L:',c:'#111827'},{t:seg._low||'',c:col}];
      for(const p of parts){
        ctx.fillStyle=p.c;
        ctx.fillText(p.t,x,y);
        x+=ctx.measureText(p.t).width;
      }
    }else{
      ctx.fillStyle=seg.color;
      ctx.fillText(seg.text,x,y);
      x+=ctx.measureText(seg.text).width;
    }
  }
}
// Vẽ nền mờ + title lên canvas copy đúng vị trí thật (overlay đè lên #lite-chart), thay vì
// dải header riêng cộng thêm phía trên như trước (khiến title+badge trông tách khỏi chart).
function _liteDrawTitleOverlay(ctx,segments,frameRect,dpr){
  const el=DOM.liteChartTitle;
  if(!el)return;
  const rect=_liteOverlayRect(el,frameRect,dpr),cs=getComputedStyle(el);
  const br=(parseFloat(cs.borderRadius)||0)*dpr;
  const savedFont=ctx.font,savedBaseline=ctx.textBaseline,savedAlign=ctx.textAlign,savedFill=ctx.fillStyle;
  ctx.beginPath();
  if(ctx.roundRect)ctx.roundRect(rect.x,rect.y,rect.w,rect.h,br);else ctx.rect(rect.x,rect.y,rect.w,rect.h);
  ctx.fillStyle=cs.backgroundColor;ctx.fill();
  ctx.font=`400 ${Math.round(11*dpr)}px "IBM Plex Mono",monospace`;
  ctx.textBaseline='middle';
  ctx.textAlign='left';
  const padX=(parseFloat(cs.paddingLeft)||0)*dpr;
  _liteDrawTitleSegments(ctx,segments,rect.x+padX,rect.y+rect.h/2,dpr);
  ctx.font=savedFont;ctx.textBaseline=savedBaseline;ctx.textAlign=savedAlign;ctx.fillStyle=savedFill;
}
// Vẽ lại khối "Giá phóng to" (overlay DOM, takeScreenshot() không chụp được) lên canvas copy,
// dùng _liteOverlayRect để lấy đúng vị trí thật. mainCenterX: tâm ngang pane main trên canvas tổng hợp.
function _liteDrawBigPrice(ctx,mainCenterX,frameRect,dpr){
  const el=DOM.liteChartBigPrice;
  if(!el||!el.classList.contains('on'))return;
  const priceEl=el.querySelector('.bp-price'),subEl=el.querySelector('.bp-sub');
  if(!priceEl||!priceEl.textContent)return;
  const priceCs=getComputedStyle(priceEl);
  const rect=_liteOverlayRect(el,frameRect,dpr);
  const savedAlign=ctx.textAlign,savedBaseline=ctx.textBaseline,savedFont=ctx.font,savedFill=ctx.fillStyle;
  ctx.textAlign='center';
  ctx.textBaseline='top';
  let y=rect.y;
  ctx.font=`700 ${Math.round(20*dpr)}px "IBM Plex Mono",monospace`;
  ctx.fillStyle=priceCs.color||'#111827';
  ctx.fillText(priceEl.textContent,mainCenterX,y);
  y+=Math.round(20*dpr*1.15);
  if(subEl&&subEl.textContent){
    const subCs=getComputedStyle(subEl);
    ctx.font=`400 ${Math.round(11*dpr)}px "IBM Plex Mono",monospace`;
    ctx.fillStyle=subCs.color||'#111827';
    ctx.fillText(subEl.textContent,mainCenterX,y);
  }
  ctx.textAlign=savedAlign;ctx.textBaseline=savedBaseline;ctx.font=savedFont;ctx.fillStyle=savedFill;
}
// Vẽ badge tín hiệu lên canvas copy (đọc màu/kích thước thật từ DOM badge vì là overlay, không bị
// takeScreenshot() chụp). Dùng _liteOverlayRect để vẽ đúng vị trí cả hàng lẫn từng phần tử con,
// thay vì suy ra toạ độ từ bề rộng emoji như trước (nguồn gốc gây lệch tâm chữ).
function _liteDrawSignalBadge(ctx,frameRect,dpr){
  const el=DOM.liteChartSignal;
  if(!el)return;
  const emojiEl=el.querySelector('.s-emoji'),badgeEl=el.querySelector('.s-badge');
  if(!emojiEl||!badgeEl)return;
  const savedBaseline=ctx.textBaseline,savedAlign=ctx.textAlign,savedFont=ctx.font,savedFill=ctx.fillStyle;
  const rowRect=_liteOverlayRect(el,frameRect,dpr),rowCs=getComputedStyle(el);
  const rowBr=(parseFloat(rowCs.borderRadius)||0)*dpr;
  ctx.beginPath();
  if(ctx.roundRect)ctx.roundRect(rowRect.x,rowRect.y,rowRect.w,rowRect.h,rowBr);else ctx.rect(rowRect.x,rowRect.y,rowRect.w,rowRect.h);
  ctx.fillStyle=rowCs.backgroundColor;ctx.fill();
  const emojiCs=getComputedStyle(emojiEl),badgeCs=getComputedStyle(badgeEl);
  const emojiR=_liteOverlayRect(emojiEl,frameRect,dpr),badgeR=_liteOverlayRect(badgeEl,frameRect,dpr);
  ctx.textBaseline='middle';
  ctx.textAlign='left';
  // fontSize từ getComputedStyle là CSS px, canvas chụp ở device-pixel nên phải nhân dpr thủ công,
  // nếu không icon/chữ trong badge sẽ nhỏ hơn khung badge (đã scale đúng qua getBoundingClientRect()*dpr).
  const emojiSize=Math.round((parseFloat(emojiCs.fontSize)||16)*dpr);
  ctx.font=`${emojiSize}px ${emojiCs.fontFamily||'sans-serif'}`;
  ctx.fillText(emojiEl.textContent,emojiR.x,emojiR.y+emojiR.h/2);
  const bx=badgeR.x,by=badgeR.y,bw=badgeR.w,bh=badgeR.h;
  const br=(parseFloat(badgeCs.borderRadius)||0)*dpr;
  ctx.beginPath();
  if(ctx.roundRect)ctx.roundRect(bx,by,bw,bh,br);else ctx.rect(bx,by,bw,bh);
  ctx.fillStyle=badgeCs.backgroundColor;ctx.fill();
  ctx.lineWidth=Math.max(1,(parseFloat(badgeCs.borderWidth)||1)*dpr);
  ctx.strokeStyle=badgeCs.borderColor;ctx.stroke();
  ctx.fillStyle=badgeCs.color;
  const badgeSize=Math.round((parseFloat(badgeCs.fontSize)||11)*dpr);
  ctx.font=`${badgeCs.fontWeight} ${badgeSize}px ${badgeCs.fontFamily||'sans-serif'}`;
  ctx.textAlign='center';
  // Tâm hộp thuần tuý (bx+bw/2, by+bh/2) qua textBaseline='middle' — bỏ số nhích +dpr cũ (vốn canh
  // cho cỡ chữ nhỏ trước khi sửa, nay làm chữ lệch tâm) để chữ tín hiệu luôn nằm đúng giữa badge.
  ctx.fillText(badgeEl.textContent,bx+bw/2,by+bh/2);
  ctx.textBaseline=savedBaseline;ctx.textAlign=savedAlign;ctx.font=savedFont;ctx.fillStyle=savedFill;
}
function _liteCopyFeedback(btn,status){
  if(!btn)return;
  const states={
    copied:{icon:'✓',title:'Đã sao chép ảnh chart',delay:1200},
    downloaded:{icon:'↓',title:'Clipboard bị chặn — đã tải ảnh PNG',delay:1200},
    failed:{icon:'!',title:'Không thể tạo ảnh chart',delay:2200}
  };
  const state=states[status]||states.failed;
  const icon=btn.dataset.copyIcon||(btn.dataset.copyIcon=btn.innerHTML);
  const title=btn.dataset.copyTitle||(btn.dataset.copyTitle=btn.title);
  if(btn._copyFeedbackTimer)clearTimeout(btn._copyFeedbackTimer);
  btn.innerHTML=state.icon;btn.title=state.title;
  btn._copyFeedbackTimer=setTimeout(()=>{
    btn.innerHTML=icon;btn.title=title;
  },state.delay);
}
function _litePngBlobFromDataUrl(dataUrl){
  const binary=atob(dataUrl.slice(dataUrl.indexOf(',')+1));
  const bytes=new Uint8Array(binary.length);
  for(let i=0;i<binary.length;i++)bytes[i]=binary.charCodeAt(i);
  return new Blob([bytes],{type:'image/png'});
}
function _liteDownloadChartImage(blob){
  const url=URL.createObjectURL(blob);
  const link=document.createElement('a');
  link.href=url;link.download=`chart_${_liteSymbol}_${_liteTf}.png`;
  document.body.appendChild(link);link.click();link.remove();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}
// Copy PNG vào clipboard, dùng chung cho Mrk Health/Treemap (dựng ảnh bất đồng bộ qua <img>,
// khác thẻ CHART là canvas đồng bộ). Phải gọi clipboard.write() NGAY trong lượt chạm, truyền thẳng
// Promise<Blob> chưa resolve — nếu await xong Blob mới gọi thì user-activation đã hết hạn trên mobile.
async function _liteCopyOrDownloadPng(btn,buildBlob,filename,label){
  if(typeof navigator.clipboard?.write==='function'&&window.ClipboardItem){
    try{
      await navigator.clipboard.write([new ClipboardItem({'image/png':buildBlob()})]);
      _liteCopyFeedback(btn,'copied');
      return;
    }catch(e){console.warn(`Copy ảnh ${label} vào clipboard lỗi, chuyển sang tải PNG:`,e);}
  }
  const pngBlob=await buildBlob();
  const dlUrl=URL.createObjectURL(pngBlob);
  const link=document.createElement('a');
  link.href=dlUrl;link.download=filename;
  document.body.appendChild(link);link.click();link.remove();
  setTimeout(()=>URL.revokeObjectURL(dlUrl),1000);
  _liteCopyFeedback(btn,'downloaded');
}
async function copyLiteChartImage(btn){
  if(!_liteChart||!_liteRsiChart||!_liteMacdChart)return;
  try{
    const panes=[{kind:'main',canvas:_liteChart.takeScreenshot()}];
    if(_liteChecked('rsi')&&DOM.liteRsiChart.style.display!=='none'){
      panes.push({kind:'rsi',canvas:_liteRsiChart.takeScreenshot()});
    }
    if(_liteChecked('macd')&&DOM.liteMacdChart.style.display!=='none'){
      panes.push({kind:'macd',canvas:_liteMacdChart.takeScreenshot()});
    }
    const titleSegments=_liteTitleSegments(_liteData[_liteData.length-1]);
    // Portrait mobile: title thật đã ẩn O/H/L (CSS) để vừa 1 dòng; canvas chụp cũng phải bỏ 2 đoạn
    // này khi vẽ, nếu không sẽ tràn/che khuất phần cuối (RS, %...).
    const isMobilePortraitShot=window.innerWidth<=768&&window.innerHeight>window.innerWidth;
    const finalTitleSegments=isMobilePortraitShot?titleSegments.filter(s=>s._open==null&&s._high==null&&s._low==null):titleSegments;
    const hasSigBadge=!!(DOM.liteChartSignal&&DOM.liteChartSignal.classList.contains('on'));
    const dpr=window.devicePixelRatio||1;
    const out=document.createElement('canvas');
    out.width=Math.max(...panes.map(p=>p.canvas.width));
    // Title/badge/giá phóng to trên chart thật là overlay đè lên #lite-chart, KHÔNG phải dải header
    // cộng thêm. Trước đây ảnh chụp cộng titleH+badgeH vào chiều cao khiến chúng trông tách khỏi chart.
    // Nay canvas tổng chỉ cao bằng tổng pane, overlay được vẽ đè lên sau khi vẽ chart xong.
    out.height=panes.reduce((sum,p)=>sum+p.canvas.height,0);
    const ctx=out.getContext('2d');
    ctx.fillStyle='#ffffff';ctx.fillRect(0,0,out.width,out.height);
    let y=0;
    panes.forEach(p=>{
      ctx.drawImage(p.canvas,0,y);
      y+=p.canvas.height;
    });
    if(DOM.liteDrawCanvas){
      const mainCanvas=panes[0].canvas;
      ctx.drawImage(DOM.liteDrawCanvas,0,0,DOM.liteDrawCanvas.width,DOM.liteDrawCanvas.height,0,0,mainCanvas.width,mainCanvas.height);
    }
    // Title/badge/giá phóng to nằm đè trên pane main nên phải vẽ SAU khi drawImage pane main, theo
    // đúng thứ tự DOM thật. Đo khung #lite-chart 1 lần, dùng chung cho cả 3 lần vẽ overlay bên dưới.
    const _sbOn=DOM.lgSidebar?.classList.contains('on'),_els=[DOM.liteChartTitle,DOM.liteChartSignal,DOM.liteChartBigPrice].filter(Boolean);
    if(_sbOn){_els.forEach(e=>e.style.transition='none');DOM.lgSidebar.classList.remove('on');}
    const frameRect=DOM.liteChart.getBoundingClientRect();
    if(finalTitleSegments.length){
      _liteDrawTitleOverlay(ctx,finalTitleSegments,frameRect,dpr);
    }
    if(hasSigBadge){
      _liteDrawSignalBadge(ctx,frameRect,dpr);
    }
    _liteDrawBigPrice(ctx,panes[0].canvas.width/2,frameRect,dpr);
    if(_sbOn){DOM.lgSidebar.classList.add('on');void DOM.lgSidebar.offsetHeight;_els.forEach(e=>e.style.transition='');}
    // Mã hoá đồng bộ trong cùng lượt click để ClipboardItem nhận Blob PNG thật (không phải Promise), giữ user-gesture.
    const pngBlob=_litePngBlobFromDataUrl(out.toDataURL('image/png'));
    if(typeof navigator.clipboard?.write==='function'&&window.ClipboardItem){
      try{
        await navigator.clipboard.write([new ClipboardItem({'image/png':pngBlob})]);
        _liteCopyFeedback(btn,'copied');
        return;
      }catch(e){
        console.warn('Copy bitmap vào clipboard lỗi, chuyển sang tải ảnh PNG:',e);
      }
    }
    _liteDownloadChartImage(pngBlob);
    _liteCopyFeedback(btn,'downloaded');
  }catch(e){console.error('copyLiteChartImage lỗi:',e);_liteCopyFeedback(btn,'failed');}
}
function bindLiteDrawToolbar(){
  resizeLiteDrawCanvas();
  _liteDrawColor=_liteLSGet(LITE_DRAW_COLOR_KEY,'#1a56db');
  if(DOM.liteDrawColor)DOM.liteDrawColor.value=_liteDrawColor;
  _liteTextSize=parseInt(_liteLSGet(LITE_TEXT_SIZE_KEY,'13'),10)||13;
  _liteTextFont=_liteLSGet(LITE_TEXT_FONT_KEY,'mono');
  _liteTextBg=_liteLSGet(LITE_TEXT_BG_KEY,'');
  DOM.liteDrawToolbar?.addEventListener('click',e=>{
    const btn=e.target.closest('.lite-draw-btn');if(!btn)return;
    if(btn===DOM.liteDrawUndo){_liteDrawings.pop();_liteSelectedId=null;saveLiteDrawings();redrawLiteDrawings();return;}
    if(btn===DOM.liteDrawClear){if(_liteDrawings.length&&confirm('Xóa tất cả hình vẽ trên chart này?')){_liteDrawings=[];_liteSelectedId=null;saveLiteDrawings();redrawLiteDrawings();}return;}
    const tool=btn.dataset.tool;if(tool)setLiteDrawTool(tool);
  });
  DOM.liteDrawColor?.addEventListener('input',()=>{
    _liteDrawColor=DOM.liteDrawColor.value;
    _liteLSSet(LITE_DRAW_COLOR_KEY,_liteDrawColor);
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type!=='position'){sel.color=_liteDrawColor;saveLiteDrawings();redrawLiteDrawings();}
  });
  DOM.liteShapeColor?.addEventListener('input',()=>{
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type!=='position'){
      sel.color=DOM.liteShapeColor.value;
      _liteDrawColor=DOM.liteShapeColor.value;
      if(DOM.liteDrawColor)DOM.liteDrawColor.value=_liteDrawColor;
      _liteLSSet(LITE_DRAW_COLOR_KEY,_liteDrawColor);
      saveLiteDrawings();redrawLiteDrawings();
    }
  });
  DOM.liteShapeTargetColor?.addEventListener('input',()=>{
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='position'){
      sel.targetColor=DOM.liteShapeTargetColor.value;
      saveLiteDrawings();redrawLiteDrawings();
    }
  });
  DOM.liteShapeTarget2?.addEventListener('click',()=>{
    const sel=_liteGetSelectedShape();
    if(!sel||sel.type!=='position')return;
    if(Number.isFinite(sel.target2P)){
      // Đang bật → tắt: Target 1 biến mất, Target 2 (giá gốc) trở lại thành Target duy nhất.
      sel.points[1]={...sel.points[1],p:sel.target2P};
      delete sel.target2P;
    }else{
      // Đang tắt → bật: Target hiện có đổi thành Target 2; Target 1 chèn giữa Entry và Target 2.
      const entryP=sel.points[0].p,oldTargetP=sel.points[1].p;
      sel.target2P=oldTargetP;
      sel.points[1]={...sel.points[1],p:entryP+(oldTargetP-entryP)*0.5};
    }
    saveLiteDrawings();redrawLiteDrawings();_liteUpdateFloatingBar();
  });
  DOM.liteShapeFontSize?.addEventListener('change',()=>{
    const size=parseInt(DOM.liteShapeFontSize.value,10)||13;
    _liteTextSize=size;
    _liteLSSet(LITE_TEXT_SIZE_KEY,String(size));
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='text'){sel.fontSize=size;saveLiteDrawings();redrawLiteDrawings();_liteUpdateFloatingBar();}
  });
  DOM.liteShapeFontFamily?.addEventListener('change',()=>{
    const fam=DOM.liteShapeFontFamily.value||'mono';
    _liteTextFont=fam;
    _liteLSSet(LITE_TEXT_FONT_KEY,fam);
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='text'){sel.fontFamily=fam;saveLiteDrawings();redrawLiteDrawings();_liteUpdateFloatingBar();}
  });
  DOM.liteShapeBgColor?.addEventListener('input',()=>{
    const bg=DOM.liteShapeBgColor.value;
    _liteTextBg=bg;
    _liteLSSet(LITE_TEXT_BG_KEY,bg);
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='text'){sel.bg=bg;saveLiteDrawings();redrawLiteDrawings();}
  });
  DOM.liteShapeBgClear?.addEventListener('click',()=>{
    _liteTextBg='';
    _liteLSSet(LITE_TEXT_BG_KEY,'');
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='text'){sel.bg=null;saveLiteDrawings();redrawLiteDrawings();}
  });
  DOM.liteShapeEdit?.addEventListener('click',()=>{
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='text'){setLiteDrawTool('text');_liteOpenTextInput(sel.points[0],null,sel);}
  });
  DOM.liteDrawCopy?.addEventListener('click',e=>{
    e.preventDefault();
    e.stopPropagation();
    copyLiteChartImage(e.currentTarget);
  });
  DOM.liteFireantBtn?.addEventListener('click',e=>{
    e.preventDefault();
    e.stopPropagation();
    const sym=_liteSymbol||_sym||'VNINDEX';
    openChart(sym,'news'); // mở thẳng tab Tin tức; các nơi khác gọi openChart(sym) vẫn mặc định Chart
  });
  if(DOM.liteTextInput){
    DOM.liteTextInput.addEventListener('keydown',e=>{
      // Chặn nổi bọt phím tắt khác khi đang gõ chữ; Enter xuống dòng, Ctrl/Cmd+Enter chốt, Escape huỷ.
      e.stopPropagation();
      if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){
        e.preventDefault();
        _liteCommitTextInput();
        setLiteDrawTool('cursor');
      }else if(e.key==='Escape'){
        e.preventDefault();
        _liteCloseTextInput();
        setLiteDrawTool('cursor');
      }
    });
    DOM.liteTextInput.addEventListener('input',()=>{
      DOM.liteTextInput.style.height='auto';
      DOM.liteTextInput.style.height=DOM.liteTextInput.scrollHeight+'px';
    });
    DOM.liteTextInput.addEventListener('pointerdown',e=>e.stopPropagation());
    DOM.liteTextInput.addEventListener('blur',()=>{
      if(_liteTextEditPos){_liteCommitTextInput();setLiteDrawTool('cursor');}
    });
  }
  DOM.liteShapeDash?.addEventListener('click',()=>{
    const sel=_liteGetSelectedShape();
    if(sel&&(sel.type==='trendline'||sel.type==='hline'||sel.type==='vline')){
      sel.dash=!sel.dash;
      saveLiteDrawings();redrawLiteDrawings();
    }
  });
  DOM.liteShapePct?.addEventListener('click',()=>{
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='rect'){
      sel.showPct=!sel.showPct;
      saveLiteDrawings();redrawLiteDrawings();_liteUpdateFloatingBar();
    }
  });
  DOM.liteShapeArrowStyle?.addEventListener('click',()=>{
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='arrow'){
      sel.wide=!sel.wide;
      saveLiteDrawings();redrawLiteDrawings();_liteUpdateFloatingBar();
    }
  });
  DOM.liteShapeArrowWidth?.addEventListener('change',()=>{
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='arrow'){
      sel.arrowW=parseFloat(DOM.liteShapeArrowWidth.value)||2;
      saveLiteDrawings();redrawLiteDrawings();
    }
  });
  DOM.liteShapeZigzagFill?.addEventListener('click',()=>{
    const sel=_liteGetSelectedShape();
    if(sel&&sel.type==='zigzag'){
      sel.noFill=!sel.noFill;
      saveLiteDrawings();redrawLiteDrawings();_liteUpdateFloatingBar();
    }
  });
  DOM.liteShapeDelete?.addEventListener('click',()=>{
    if(_liteSelectedId!=null){
      _liteDrawings=_liteDrawings.filter(d=>d.id!==_liteSelectedId);
      _liteSelectedId=null;saveLiteDrawings();redrawLiteDrawings();
    }
  });
  // Bắt sự kiện ở pha capture để chặn pan/zoom mặc định của thư viện khi người dùng nhắm trúng hình đã vẽ.
  if(DOM.liteChart){
    DOM.liteChart.addEventListener('pointerdown',e=>{
      if(_liteDrawTool!=='cursor'||!DOM.liteDrawCanvas)return;
      const{x,y}=_liteXYFromEvent(e);
      const hit=_liteHitTest(x,y);
      if(!hit){if(_liteSelectedId!=null){_liteSelectedId=null;redrawLiteDrawings();}return;}
      e.preventDefault();e.stopPropagation();
      _liteStartShapeDrag(hit,e);
    },{capture:true});
    DOM.liteChart.addEventListener('pointermove',e=>{
      if(_liteDrawTool!=='cursor'||_liteDragInfo){_liteHideRectTooltip();return;}
      const{x,y}=_liteXYFromEvent(e);
      const hit=_liteHitTest(x,y);
      DOM.liteChart.style.cursor=hit?'move':'';
      // Mỗi lần chuột di chuyển: ẩn tooltip đang hiện (nếu có) và huỷ hẹn giờ cũ — chỉ hiện lại sau khi con trỏ đứng yên đủ LITE_RECT_TOOLTIP_DELAY_MS tại 1 hộp.
      _liteHideRectTooltip();
      if(hit){
        _liteRectTooltipTimer=setTimeout(()=>{_liteRectTooltipTimer=null;_liteShowRectTooltip(hit,x,y);},LITE_RECT_TOOLTIP_DELAY_MS);
      }
    });
    DOM.liteChart.addEventListener('pointerleave',()=>{_liteHideRectTooltip();});
    DOM.liteChart.addEventListener('dblclick',e=>{
      if(_liteDrawTool!=='cursor')return;
      const{x,y}=_liteXYFromEvent(e);
      const hit=_liteHitTest(x,y);
      if(hit&&hit.shape.type==='text'){
        e.preventDefault();e.stopPropagation();
        setLiteDrawTool('text');
        _liteOpenTextInput(hit.shape.points[0],null,hit.shape);
      }
    });
  }
  if(!DOM.liteDrawCanvas)return;
  function _liteOffsetFromChord(pend,p){
    const p0L=_litePtLogical(pend.points[0]),p1L=_litePtLogical(pend.points[1]),pL=_litePtLogical(p);
    const denom=(p1L-p0L)||1e-6;
    const lineP=pend.points[0].p+(pend.points[1].p-pend.points[0].p)*(pL-p0L)/denom;
    return p.p-lineP;
  }
  const _liteResolveSecondPt=(pend,ev)=>_litePtFromEvent(ev,(pend.type==='trendline'||pend.type==='arrow')?pend.points[0]:null);
  function _liteCommitPendingLine(pend){
    delete pend._dragging;_liteLinePending=null;
    const p0=pend.points[0],p1=pend.points[1];
    if(!p0||!p1||(Math.abs(p1.l-p0.l)<=0.05&&Math.abs(p1.p-p0.p)<=1e-9)){redrawLiteDrawings();return;}
    if(pend.type==='channel'){_liteChannelPending=pend;redrawLiteDrawings();}
    else if(pend.type==='arc'){_liteArcPending=pend;redrawLiteDrawings();}
    else{_liteDrawings.push(pend);saveLiteDrawings();setLiteDrawTool('cursor');_liteSelectShape(pend.id);}
  }
  DOM.liteDrawCanvas.addEventListener('pointermove',e=>{
    if(_liteChannelPending){
      const p=_litePtFromEvent(e);if(!p)return;
      _liteChannelPending.points[2]={offsetPrice:_liteOffsetFromChord(_liteChannelPending,p)};
      redrawLiteDrawings();
      return;
    }
    if(_liteArcPending){
      const p=_litePtFromEvent(e);if(!p)return;
      // Lưu thẳng vị trí chuột làm điểm "đáy" — đáy đi tự do theo chuột cả 2 chiều, không ép về giữa.
      _liteArcPending.points[2]=p;
      redrawLiteDrawings();
      return;
    }
    if(_liteZigzagPending){
      const p=_litePtFromEvent(e);if(!p)return;
      _liteZigzagPending._hover=p;
      redrawLiteDrawings();
      return;
    }
    if(_liteLinePending){
      if(!_liteLinePending._dragging){
        const p=_liteResolveSecondPt(_liteLinePending,e);if(!p)return;
        _liteLinePending.points[1]=p;
        redrawLiteDrawings();
      }
      return;
    }if((_liteDrawTool==='hline'||_liteDrawTool==='vline')&&_liteMoveXhair){const p=_litePtFromEvent(e);if(p){const{x,y}=_liteXYFromEvent(e),idx=Math.round(p.l),b=(_liteData&&_liteData[idx])||null,tTxt=b?fmtLiteDate(b.time):(p.ts?fmtLiteDate(new Date(p.ts).toISOString().slice(0,10)):'');if(b&&b!==_liteHoverBar){_liteHoverBar=b;updateLiteTitle(b);updateLiteBigPrice(b);}_liteMoveXhair(_liteDrawTool==='vline'?(_liteLogicalToX(p.l)||x):x,_liteDrawTool==='hline'?(_litePriceToY(p.p)||y):y,fmtLiteNum(p.p),tTxt);}}
  });DOM.liteDrawCanvas.addEventListener('pointerleave',()=>{if((_liteDrawTool==='hline'||_liteDrawTool==='vline')&&_liteHideXhair)_liteHideXhair();});
  DOM.liteDrawCanvas.addEventListener('dblclick',e=>{
    if(_liteDrawTool==='zigzag'&&_liteZigzagPending){
      e.preventDefault();
      if(_liteZigzagPending.points.length>1)_liteZigzagPending.points.pop();
      _liteFinishZigzag();
      setLiteDrawTool('cursor');
    }
  });
  DOM.liteDrawCanvas.addEventListener('pointerdown',e=>{
    if(_liteDrawTool==='cursor')return;
    const p0=_litePtFromEvent(e);if(!p0)return;
    if(_liteDrawTool==='channel'&&_liteChannelPending){
      const pend=_liteChannelPending;
      pend.points[2]={offsetPrice:_liteOffsetFromChord(pend,p0)};
      _liteDrawings.push(pend);_liteChannelPending=null;
      saveLiteDrawings();
      setLiteDrawTool('cursor');_liteSelectShape(pend.id);
      return;
    }
    if(_liteDrawTool==='arc'&&_liteArcPending){
      const pend=_liteArcPending;
      pend.points[2]=p0;
      _liteDrawings.push(pend);_liteArcPending=null;
      saveLiteDrawings();
      setLiteDrawTool('cursor');_liteSelectShape(pend.id);
      return;
    }
    if(_liteDrawTool==='zigzag'){
      if(_liteZigzagPending){
        _liteZigzagPending.points.push(p0);
        redrawLiteDrawings();
      }else{
        _liteZigzagPending={id:_liteDrawSeq++,type:'zigzag',points:[p0],color:_liteDrawColor};
        redrawLiteDrawings();
      }
      return;
    }
    if(_liteDrawTool==='text'){
      if(_liteTextEditPos){
        _liteCommitTextInput();
        setLiteDrawTool('cursor');
        return;
      }
      _liteOpenTextInput(p0,e);
      return;
    }
    if(_liteDrawTool==='hline'){
      const id=_liteDrawSeq++;
      _liteDrawings.push({id,type:'hline',points:[p0,p0],color:_liteDrawColor});
      saveLiteDrawings();
      setLiteDrawTool('cursor');if(_liteHideXhair)_liteHideXhair();_liteSelectShape(id);
      return;
    }
    if(_liteDrawTool==='vline'){
      const id=_liteDrawSeq++;
      _liteDrawings.push({id,type:'vline',points:[p0,p0],color:_liteDrawColor});
      saveLiteDrawings();
      setLiteDrawTool('cursor');if(_liteHideXhair)_liteHideXhair();_liteSelectShape(id);
      return;
    }
    if(_liteDrawTool==='trendline'||_liteDrawTool==='rect'||_liteDrawTool==='arrow'||_liteDrawTool==='channel'||_liteDrawTool==='arc'){
      if(_liteLinePending&&_liteLinePending.type===_liteDrawTool){
        _liteLinePending.points[1]=_liteResolveSecondPt(_liteLinePending,e)||p0;
        _liteCommitPendingLine(_liteLinePending);
        return;
      }
      const startXY=_liteXYFromEvent(e),pend={id:_liteDrawSeq++,type:_liteDrawTool,points:[p0,p0],color:_liteDrawColor,_dragging:true};
      _liteLinePending=pend;redrawLiteDrawings();
      const dragMove=ev2=>{if(_liteLinePending!==pend)return;const pCur=_liteResolveSecondPt(pend,ev2);if(pCur){pend.points[1]=pCur;redrawLiteDrawings();}};
      const dragUp=ev2=>{
        window.removeEventListener('pointermove',dragMove);window.removeEventListener('pointerup',dragUp);window.removeEventListener('pointercancel',dragUp);
        delete pend._dragging;
        if(_liteLinePending!==pend)return;
        const endXY=_liteXYFromEvent(ev2);
        if(Math.hypot(endXY.x-startXY.x,endXY.y-startXY.y)>12){
          const pEnd=_liteResolveSecondPt(pend,ev2);if(pEnd)pend.points[1]=pEnd;
          _liteCommitPendingLine(pend);
        }
      };
      window.addEventListener('pointermove',dragMove);window.addEventListener('pointerup',dragUp);window.addEventListener('pointercancel',dragUp);
      return;
    }
    _liteDrawActive={id:_liteDrawSeq++,type:_liteDrawTool,points:[p0,p0],color:_liteDrawTool==='position'?'#111827':_liteDrawColor};
    const move=ev=>{
      const p1=_litePtFromEvent(ev);if(!p1||!_liteDrawActive)return;
      _liteDrawActive.points[1]=p1;
      if(_liteDrawActive.type==='position'){
        const entryP=_liteDrawActive.points[0].p,targetP=p1.p;
        const dir=targetP>=entryP?1:-1;
        _liteDrawActive.stopP=entryP-dir*entryP*0.07;
      }
      redrawLiteDrawings();
    };
    const up=ev=>{
      window.removeEventListener('pointermove',move);
      window.removeEventListener('pointerup',up);
      const p1=_litePtFromEvent(ev)||_liteDrawActive.points[1];
      _liteDrawActive.points[1]=p1;
      const moved=Math.abs(p1.l-_liteDrawActive.points[0].l)>0.4||Math.abs(p1.p-_liteDrawActive.points[0].p)>1e-9;
      if(_liteDrawActive.type==='position'){
        const entryP=_liteDrawActive.points[0].p,targetP=_liteDrawActive.points[1].p;
        const dir=targetP>=entryP?1:-1;
        _liteDrawActive.stopP=entryP-dir*entryP*0.07;
      }
      if(moved){
        _liteDrawings.push(_liteDrawActive);
        const newId=_liteDrawActive.id;
        _liteDrawActive=null;
        saveLiteDrawings();
        setLiteDrawTool('cursor');_liteSelectShape(newId);
      }else{
        _liteDrawActive=null;
        redrawLiteDrawings();
      }
    };
    window.addEventListener('pointermove',move);
    window.addEventListener('pointerup',up);
  });
}
function resizeLiteSearchInput(){
  if(!DOM.liteChartSearch)return;
  const n=Math.max(1,DOM.liteChartSearch.value.length);
  DOM.liteChartSearch.style.width=`${Math.min(120,Math.max(42,26+n*16))}px`;
}
// Mở ô tìm mã không pre-fill ký tự — để IME tự gõ sau khi focus, tránh nhân đôi ký tự tiếng Việt.
function openLiteSearch(){
  if(!DOM.liteChartSearch.classList.contains('on'))DOM.liteChartSearch.value='';
  DOM.liteChartSearch.classList.add('on');
  DOM.liteChartSearch.focus();
}
// Phím đơn (không Ctrl/Alt/Meta) ngoài input mở ô tìm mã; không preventDefault() để IME nhận ký tự.
function _liteTryOpenSearchOnKey(e){
  if(e.metaKey||e.ctrlKey||e.altKey||!(e.key?.length===1&&/^[a-zA-Z0-9]$/.test(e.key)||!e.shiftKey&&/^(Key[A-Z]|Digit[0-9]|Numpad[0-9])$/.test(e.code||'')))return false;
  if(_liteTextEditPos||document.activeElement?.isContentEditable)return false;
  const tag=(document.activeElement?.tagName||'').toLowerCase();
  if(tag==='input'||tag==='textarea'||tag==='select')return false;
  openLiteSearch();
  return true;
}
function _liteTryDesktopTfShortcut(e){
  if(!e.shiftKey||e.metaKey||e.ctrlKey||e.altKey)return false;
  if(_liteTextEditPos||document.activeElement?.isContentEditable)return false;
  const tag=(document.activeElement?.tagName||'').toLowerCase();
  if(tag==='input'||tag==='textarea'||tag==='select')return false;
  
  const key=String(e.key||'').toLowerCase();
  if(_isChartPopoutWindow&&(key==='%'||key==='5'||e.code==='Digit5'||e.code==='Numpad5'||key==='r'||e.code==='KeyR')){e.preventDefault();e.stopPropagation();_togglePopoutDashView();return true;}
  if(_isChartPopoutWindow&&(key==='s'||e.code==='KeyS')){e.preventDefault();e.stopPropagation();_togglePopoutSplitView();return true;}
  if(!_isEmbed&&(_isChartPopoutWindow||_isChartPanelOpen)&&(key==='x'||e.code==='KeyX')){e.preventDefault();e.stopPropagation();togglePopoutAlign();return true;}
  if(!window.matchMedia('(min-width:769px)').matches)return false;
  if(key==='q'){
    e.preventDefault();
    e.stopPropagation();
    _liteDrawings=[]; _liteSelectedId=null;
    _liteChannelPending=null; _liteArcPending=null; _liteZigzagPending=null; _liteLinePending=null;
    saveLiteDrawings(); redrawLiteDrawings();
    DOM.liteChartFrame?.focus();
    return true;
  }
  if(key==='#'||key==='3'||e.code==='Digit3'||e.code==='Numpad3'){e.preventDefault();e.stopPropagation();_toggleTradeSidebar();DOM.liteChartFrame?.focus();return true;}
  if(key==='$'||key==='4'||e.code==='Digit4'||e.code==='Numpad4'){e.preventDefault();e.stopPropagation();_openKqkdModal(1);return true;}
  if((key==='f'||e.code==='KeyF')&&_isChartPanelOpen){e.preventDefault();e.stopPropagation();DOM.lgToggleBtn?.click();DOM.liteChartFrame?.focus();return true;}
  const tfMap={d:'1D',w:'1W',e:'1M','!':'15m','@':'1h','1':'15m','2':'1h',Digit1:'15m',Digit2:'1h'};
  const tf=tfMap[key]||tfMap[e.code];
  if(!tf)return false;
  e.preventDefault();
  e.stopPropagation();
  applyLiteTf(tf);
  DOM.liteChartFrame?.focus();
  return true;
}
// _liteUpdateIndicatorData: bản nhẹ của renderLiteIndicators() cho lazy-load — chỉ update dữ liệu series có sẵn, không destroy/recreate, tránh giật.
function _liteUpdateIndicatorData(){
  if(!_liteChart)return;
  _liteIndicatorSeries.forEach(s=>{
    if(s.kind==='ma')s.series.setData(_sma(_liteData,s.period));
    else if(s.kind==='ema')s.series.setData(_ema(_liteData,s.period));
  });
  // BB
  if(_liteBBFillData){
    const bb=_bbands(_liteData,20,2);
    _liteBBFillData={upper:bb.upper,mid:bb.mid,lower:bb.lower,color:_liteIndColors.bb};
  }
  // Trend cloud
  if(_liteTrendFillData){
    _liteTrendFillData=_trendCloudData(_liteData,LITE_TREND_PERIOD,LITE_TREND_MULT,_liteTrendMode());
  }
  // RSI
  if(_liteRsiCrosshairSeries){
    const rsiAligned=alignLiteSeries(_rsi(_liteData,LITE_RSI_PERIOD));
    _liteRsiCrosshairSeries.setData(rsiAligned);
    // RSI các đường nằm ngang (70/50/30/band) không đổi theo số nến — bỏ qua, tiết kiệm CPU.
  }
  // MACD
  if(_liteMacdCrosshairSeries){
    const m=_macd(_liteData);
    // Tìm series histogram và signal line trong MACD panel
    const macdPanelSeries=_liteIndicatorSeries.filter(s=>s.chart===_liteMacdChart);
    if(macdPanelSeries.length>=3){
      const histScaled=alignLiteSeries(m.hist).map(x=>x&&Number.isFinite(x.value)?{...x,value:x.value*LITE_HIST_SCALE}:x);
      macdPanelSeries[0].series.setData(histScaled);
      macdPanelSeries[1].series.setData(alignLiteSeries(m.macd));
      macdPanelSeries[2].series.setData(alignLiteSeries(m.signal));
    }
  }
  // Volume: cập nhật data màu (giữ đúng VPA)
  const showVpaVol=_liteChecked('signalgrp_on')&&_liteChecked('volcolor');
  _liteRefreshVolumeTop(showVpaVol);
  redrawLiteDrawings();
}
function renderLiteIndicators(skipRangeRestore,explicitRange,skipPaneLayout){
  if(!_liteChart||!_liteRsiChart||!_liteMacdChart)return;
  // explicitRange cho phép truyền range đã chốt trước đó, tránh đọc range hiện tại có thể đã bị thư viện tự dịch.
  const prevRange=skipRangeRestore?null:(explicitRange!==undefined?explicitRange:_liteGetVisibleLogicalRange());
  _clearLiteIndicators();
  // Đọc trạng thái checkbox đúng 1 lần/chỉ báo (thay vì querySelector lại lần 2 lúc setData bên dưới).
  const showRsi=_liteChecked('rsi');
  const showMacd=_liteChecked('macd');
  const maEmaOn=_liteChecked('maema_on');
  const maOn=maEmaOn?LITE_MA_PERIODS.filter(p=>_liteChecked('ma'+p)):[];
  const emaOn=maEmaOn?LITE_EMA_PERIODS.filter(p=>_liteChecked('ema'+p)):[];
  const bbOn=_liteChecked('bb');
  const trendOn=_liteChecked('trend');
  const showVpaVol=_liteChecked('signalgrp_on')&&_liteChecked('volcolor');
  // skipPaneLayout: bỏ applyLitePaneLayout() khi layout không đổi (tránh thư viện tự canh lại view, gây "nhảy chart" mỗi 10s).
  // skipWidthSync=true: hàm tự đồng bộ trục giá ở cuối, khỏi cần applyLitePaneLayout() làm trước 1 lượt vô nghĩa.
  if(!skipPaneLayout)applyLitePaneLayout(true);
  // Không cần applyOptions margin cho _liteVolume ở đây — _liteRefreshVolumeTop() tạo lại series và tự set margin, sẽ ghi đè ngay.
  maOn.forEach(p=>{
    _liteIndicatorSeries.push({chart:_liteChart,kind:'ma',period:p,series:_liteChart.addLineSeries({color:_liteIndColors['ma'+p],lineWidth:1,title:'',priceLineVisible:false,lastValueVisible:true,crosshairMarkerVisible:false})});
  });
  emaOn.forEach(p=>{
    _liteIndicatorSeries.push({chart:_liteChart,kind:'ema',period:p,series:_liteChart.addLineSeries({color:_liteIndColors['ema'+p],lineWidth:1,title:'',priceLineVisible:false,lastValueVisible:true,crosshairMarkerVisible:false})});
  });
  _liteIndicatorSeries.forEach(s=>{
    if(s.kind==='ma')s.series.setData(_sma(_liteData,s.period));
    else if(s.kind==='ema')s.series.setData(_ema(_liteData,s.period));
  });
  if(bbOn){
    const bb=_bbands(_liteData,20,2);
    _liteBBFillData={upper:bb.upper,mid:bb.mid,lower:bb.lower,color:_liteIndColors.bb};
  }else{
    _liteBBFillData=null;
  }
  if(trendOn){
    // Không dùng series đường kẻ — tô vùng (cloud) bám theo giá bằng canvas, xem _liteDrawTrendCloud.
    _liteTrendFillData=_trendCloudData(_liteData,LITE_TREND_PERIOD,LITE_TREND_MULT,_liteTrendMode());
  }else{
    _liteTrendFillData=null;
  }
  if(showRsi){
    const rsiCol=_liteIndColors.rsi||LITE_RSI_DEFAULT_COLOR;
    const rsiFill=_liteHexToRgba(rsiCol,.12);
    const rsiBand=_liteRsiChart.addBaselineSeries({
      priceScaleId:'right',baseValue:{type:'price',price:30},
      topFillColor1:rsiFill,topFillColor2:rsiFill,
      bottomFillColor1:'rgba(0,0,0,0)',bottomFillColor2:'rgba(0,0,0,0)',
      topLineColor:'rgba(0,0,0,0)',bottomLineColor:'rgba(0,0,0,0)',lineWidth:1,
      lastValueVisible:false,priceLineVisible:false,crosshairMarkerVisible:false
    });
    const rsiSeries=_liteRsiChart.addLineSeries({
      priceScaleId:'right',color:_liteHexToRgba(rsiCol,.88),lineWidth:1,
      title:'',priceLineVisible:false,lastValueVisible:true,crosshairMarkerVisible:false
    });
    const bounds20=_liteRsiChart.addLineSeries({priceScaleId:'right',color:'rgba(0,0,0,0)',lineVisible:false,lastValueVisible:false,priceLineVisible:false,crosshairMarkerVisible:false});
    const bounds80=_liteRsiChart.addLineSeries({priceScaleId:'right',color:'rgba(0,0,0,0)',lineVisible:false,lastValueVisible:false,priceLineVisible:false,crosshairMarkerVisible:false});
    const level70=_liteRsiChart.addLineSeries({priceScaleId:'right',color:'rgba(107,114,128,.55)',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,title:'',priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
    const level50=_liteRsiChart.addLineSeries({priceScaleId:'right',color:'rgba(107,114,128,.45)',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,title:'',priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
    const level30=_liteRsiChart.addLineSeries({priceScaleId:'right',color:'rgba(107,114,128,.55)',lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,title:'',priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});
    const rsiAligned=alignLiteSeries(_rsi(_liteData,LITE_RSI_PERIOD));
    const constLine=value=>_liteData.map(bar=>({time:bar.time,value}));
    rsiBand.setData(constLine(70));
    rsiSeries.setData(rsiAligned);
    bounds20.setData(constLine(20));
    bounds80.setData(constLine(80));
    level70.setData(constLine(70));
    level50.setData(constLine(50));
    level30.setData(constLine(30));
    _liteRsiCrosshairSeries=rsiSeries;
    _liteIndicatorSeries.push(
      {chart:_liteRsiChart,series:rsiBand},
      {chart:_liteRsiChart,series:bounds20},
      {chart:_liteRsiChart,series:bounds80},
      {chart:_liteRsiChart,series:level70},
      {chart:_liteRsiChart,series:level50},
      {chart:_liteRsiChart,series:level30},
      {chart:_liteRsiChart,series:rsiSeries}
    );
  }
  if(showMacd){
    const m=_macd(_liteData);
    const hist=_liteMacdChart.addHistogramSeries({priceFormat:{type:'price',precision:2,minMove:.01},priceScaleId:'right',base:0,lastValueVisible:false,priceLineVisible:false});
    const macdLine=_liteMacdChart.addLineSeries({priceScaleId:'right',color:'rgba(59,130,246,.6)',lineWidth:1,title:'',priceLineVisible:false,lastValueVisible:true,crosshairMarkerVisible:false});
    const sigLine=_liteMacdChart.addLineSeries({priceScaleId:'right',color:'orange',lineWidth:1,title:'',priceLineVisible:false,lastValueVisible:true,crosshairMarkerVisible:false});
    const histScaled=alignLiteSeries(m.hist).map(x=>x&&Number.isFinite(x.value)?{...x,value:x.value*LITE_HIST_SCALE}:x);
    const macdAligned=alignLiteSeries(m.macd);
    hist.setData(histScaled);macdLine.setData(macdAligned);sigLine.setData(alignLiteSeries(m.signal));
    _liteMacdCrosshairSeries=macdLine;
    _liteIndicatorSeries.push({chart:_liteMacdChart,series:hist},{chart:_liteMacdChart,series:macdLine},{chart:_liteMacdChart,series:sigLine});
  }
  _liteRefreshVolumeTop(showVpaVol);
  if(!_liteApplyVisibleLogicalRange(prevRange))setLiteRightOffset();
  _liteApplyBuySignal();
  redrawLiteDrawings();
  // Dữ liệu 3 trục vừa đổi — applyLitePaneLayout() đã reset minimumWidth, phải đo+đồng bộ lại sau khi setData xong.
  _liteSyncPriceScaleWidths();
}
function _liteVolColorFor(volBar,showVpa){
  // Checkbox volcolor BẬT dùng màu VPA server tính; TẮT dùng màu xanh/đỏ mặc định theo close/open. showVpa đọc DOM 1 lần/lượt vẽ để tránh querySelector lặp lại theo từng bar.
  if(showVpa)return volBar.color;
  const cd=_liteDataByTime.get(liteTimeKey(volBar.time));
  return cd?(cd.close>=cd.open?LITE_CANDLE_UP_COLOR:LITE_CANDLE_DOWN_COLOR):volBar.color;
}
function _liteRefreshVolumeTop(showVpaVol){
  if(!_liteChart||!_liteVolume)return;
  _liteVolume.setData(_liteVolumeData.map(v=>({...v,color:_liteVolColorFor(v,showVpaVol)})));
}
// LITE_CHART_RETRY_MAX/DELAY: số lần và khoảng cách thử lại khi API lightweight_chart lỗi trước khi báo hết dữ liệu.
const LITE_CHART_RETRY_MAX=6,LITE_CHART_RETRY_DELAY=4000;
let _liteReqId=0;
let _marketBundle=null;
async function _loadMarketBundle(retryCount=0){
  if(!_marketBundle&&window.parent!==window&&window.parent._marketBundle){_marketBundle=window.parent._marketBundle;window._marketBundle=_marketBundle;return;}
  try{
    const j=await fetch('/data/market_bundle.json?t='+Date.now()).then(r=>{if(!r.ok)throw 0;return r.json();});
    if(j&&j.symbols&&Object.keys(j.symbols).length>0){
      _marketBundle=j.symbols;window._marketBundle=_marketBundle;
      if(_liteSymbol&&(!_liteData||!_liteData.length)) loadLiteChart(_liteSymbol);
      if(!window._mbRefreshTimer) window._mbRefreshTimer = setInterval(()=>{const d=new Date(),t=d.getHours()*100+d.getMinutes();if(t>=845&&t<=1515&&!document.hidden)_loadMarketBundle();}, 120000);
      return;
    }
  }catch(e){}
  if(retryCount < 8) setTimeout(()=>_loadMarketBundle(retryCount+1), 600);
}
async function _loadStockInfoBundle(){
  if(window.parent!==window&&window.parent._stockFundCache){window._stockFundCache=window.parent._stockFundCache;if(window.parent._stockBlCache)window._stockBlCache=window.parent._stockBlCache;return;}
  try{
    const j=await fetch('/api/stock_info_all?t='+Date.now()).then(r=>r.json()).catch(()=>fetch('/data/stock_info_cache.json?t='+Date.now()).then(r=>r.json()));
    const syms=j?.symbols;if(syms&&typeof syms==='object'){const curD=new Date().toISOString().slice(0,10);Object.entries(syms).forEach(([s,v])=>{if(v.ratios)(window._stockFundCache??={})[s]=v.ratios;if(v.bl)(window._stockBlCache??={})[s]=v.bl;if(v.foreign_10d?.length)_foreignHistCache.set(s,{list:v.foreign_10d,ts:Date.now(),dt:curD});});if(DOM.tsSidebar?.classList.contains('on')&&_liteSymbol){_updateStockFund(_liteSymbol);if(window._lastHmapData?.[_liteSymbol])_updateTradeSidebar(window._lastHmapData[_liteSymbol]);}}
  }catch(e){}
}
function _liteApplyChartPayload(j,s,skipPopoutSync){
  setLiteTf(j.timeframe||_liteTf);
  _liteLSSet(LITE_LAST_SYMBOL_KEY,s);
  _lgUpdateChartFavBtn();
  if(!skipPopoutSync){
    _chartSyncChannel?.postMessage({type:'CHART_POPOUT_SYNC',symbol:s});
    if(window.parent&&window.parent!==window)window.parent.postMessage({type:'CHART_EMBED_SYM_CHANGE',symbol:s},'*');
  }
  if(DOM.liteAlertSymbol)DOM.liteAlertSymbol.value=_liteSymbol;
  _liteRsScore=(!j.is_global&&j.rs!=null&&Number.isFinite(Number(j.rs)))?Number(j.rs):null;
  const rawCandles=j.candles||[];if(!rawCandles.length){DOM.liteChartEmpty.textContent='Không có dữ liệu cho '+s;DOM.liteChartEmpty.style.display='flex';return;}
  if(!j.is_global){const le=_getLiveEntry(s),lp=le?.price; if(lp){const L=rawCandles[rawCandles.length-1],rawT=Array.isArray(L)?L[0]:L.time,isToday=typeof rawT==='number'?(new Date(rawT*1000).toLocaleDateString('sv')===le?.date):(le?.date&&liteTimeKey(rawT).startsWith(le.date)); if(isToday){Array.isArray(L)?(L[4]=lp):(L.close=lp);}}}
  _liteData=new Array(rawCandles.length);
  for(let i=0;i<rawCandles.length;i++){
    const raw=rawCandles[i];
    const bar=Array.isArray(raw)?{time:raw[0],open:raw[1],high:raw[2],low:raw[3],close:raw[4]}:raw;
    bar.pct=i>0?((bar.close-_liteData[i-1].close)/_liteData[i-1].close*100):0;
    _liteData[i]=bar;
  }
  _liteDataByTime=new Map();for(let i=0;i<_liteData.length;i++){const b=_liteData[i];_liteDataByTime.set(liteTimeKey(b.time),b);}
  _liteHasMore=j.has_more!==false;
  _liteOldestDate=_liteData.length?liteTimeKey(_liteData[0].time):null;
  _liteLoadingMore=false;
  _liteVolumeData=(j.volume||[]).map(v=>Array.isArray(v)?{time:v[0],value:v[1],color:v[2]}:v);
  _liteCandle.setData(_liteData);if(_liteCompareSeries)_liteCompareSeries.setData([]);
  _liteChart.priceScale('right').applyOptions({autoScale:true});
  if(_liteRsiChart)_liteRsiChart.priceScale('right').applyOptions({autoScale:true});
  if(_liteMacdChart)_liteMacdChart.priceScale('right').applyOptions({autoScale:true});
  _liteUpdateWhitespace(true);
  setLiteRightOffset();
  renderLiteIndicators(true);
  if(DOM.liteChartInput)DOM.liteChartInput.value='';
  DOM.liteChartEmpty.style.display='none';
  updateLiteTitle(_liteData[_liteData.length-1]);
  _liteVolForecast=j.vol_forecast||null;
  updateLiteBigPrice(_liteData[_liteData.length-1]);
  if(!j.is_global&&!_liteVolForecast)_liteFetchVolForecast(_liteSymbol);
  _liteHistorySignals=j.history_signals||[];
  _liteChartApiSignal=j.signal||null;
  _liteApplyBuySignal(_litePickValidSig(s));
  window._liteChartCurrentSymbol=s;loadLiteDrawings();resizeLiteDrawCanvas();if(DOM.tsSidebar?.classList.contains('on'))_updateTradeSidebar(window._lastHmapData?.[s]);
}

async function loadLiteChart(sym='FPT',retry=LITE_CHART_RETRY_MAX,skipPopoutSync=false){
  const s=(sym||'FPT').toUpperCase().trim(),reqId=++_liteReqId;
  if(window._lastLiteSymbol!==s){window._lastLiteSymbol=s; window._liteChartCurrentSymbol=null;}
  _liteSymbol=s;
  if(_isChartPopoutWindow&&!location.search.includes('embedded=1')){const u=new URL(location.href);if(u.searchParams.get('sym')!==s){u.searchParams.set('sym',s);history.replaceState(null,'',u.pathname+u.search);}}
  _updateVietstockIframeIfActive(s);
  if(typeof _updateTradeSidebar==='function')_updateTradeSidebar(window._lastHmapData?.[s]);
  if(!DOM.liteChart)return;
  initLiteChart();
  if(DOM.liteChartTitle&&!window.LightweightCharts)DOM.liteChartTitle.textContent='Thiếu thư viện chart';
  DOM.liteChartEmpty.textContent=window.LightweightCharts?'Đang tải chart...':'Không tải được Lightweight Charts';
  if(!window.LightweightCharts||!_liteData||!_liteData.length)DOM.liteChartEmpty.style.display='flex';
  if(!window.LightweightCharts){
    if(retry>0)setTimeout(()=>loadLiteChart(s,retry-1,skipPopoutSync),1200);
    return;
  }
  _liteChartLoading=true;
  _liteBuyArrowData=null;_liteHoverBar=null;_liteChartApiSignal=null;
  if(_liteDrawCtx&&DOM.liteChart)_liteDrawCtx.clearRect(0,0,DOM.liteChart.clientWidth,DOM.liteChart.clientHeight);

  const tf=_liteTf||'1D',mb=_marketBundle||(window.parent!==window?window.parent?._marketBundle:null);
  if(mb&&mb[s]&&tf==='1D'){
    const item=mb[s];
    if(item.candles&&item.candles.length){
      const rawCandles=[...(item.candles||[])];
      const rawVolume=[...(item.volume||[])];
      const liveEntry=_getLiveEntry(s);
      if(liveEntry&&liveEntry.price&&rawCandles.length){
        const d=new Date();const ts=liveEntry.date || (d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0'));
        const lIdx=rawCandles.length-1, rL=rawCandles[lIdx], lTime=Array.isArray(rL)?rL[0]:rL.time;
        if(lTime&&lTime.startsWith(ts)){
          const last=Array.isArray(rL)?[...rL]:{...rL};
          if(Array.isArray(last)){last[4]=liveEntry.price;if(liveEntry.open)last[1]=liveEntry.open;if(liveEntry.high)last[2]=Math.max(last[2],liveEntry.price);if(liveEntry.low)last[3]=Math.min(last[3],liveEntry.price);}
          else{last.close=liveEntry.price;if(liveEntry.open)last.open=liveEntry.open;if(liveEntry.high)last.high=Math.max(last.high,liveEntry.price);if(liveEntry.low)last.low=Math.min(last.low,liveEntry.price);}
          rawCandles[lIdx]=last;
        }
        if(liveEntry.volume&&rawVolume.length){
          const lVIdx=rawVolume.length-1, rLV=rawVolume[lVIdx], lVTime=Array.isArray(rLV)?rLV[0]:rLV.time;
          if(lVTime&&lVTime.startsWith(ts)){
            const lastVol=Array.isArray(rLV)?[...rLV]:{...rLV};
            if(Array.isArray(lastVol))lastVol[1]=liveEntry.volume;else lastVol.value=liveEntry.volume;
            rawVolume[lVIdx]=lastVol;
          }
        }
      }
      _liteApplyChartPayload({symbol:s,timeframe:tf,candles:rawCandles,volume:rawVolume,history_signals:item.history_signals||[],rs:item.rs,vol_forecast:item.vol_forecast||null},s,skipPopoutSync);
      requestAnimationFrame(()=>requestAnimationFrame(()=>{_liteChartLoading=false;redrawLiteDrawings();if(_liteChecked('compare'))_liteLoadCompareSeries();}));
      return;
    }
  }

  try{
    const _pf=window.__liteChartPrefetch;
    const r=(_pf&&_pf.sym===s&&_pf.tf===_liteTf)
      ?(window.__liteChartPrefetch=null,await _pf.promise)
      :await fetch('/api/lightweight_chart/'+encodeURIComponent(s)+'?tf='+encodeURIComponent(_liteTf)+'&limit=800');
    if(!r.ok)throw new Error('data_unavailable');
    if(reqId!==_liteReqId)return;
    const j=await r.json();
    if(reqId!==_liteReqId)return;
    if(_marketBundle&&_marketBundle[s]){
      j.vol_forecast=_marketBundle[s].vol_forecast;
      j.rs=_marketBundle[s].rs;
    }
    _liteApplyChartPayload(j,s,skipPopoutSync);
  }catch(e){
    if(DOM.liteChartTitle)DOM.liteChartTitle.innerHTML='Không có dữ liệu';
    updateLiteBigPrice(null);
    DOM.liteChartEmpty.textContent='Không lấy được dữ liệu cho '+s;
    DOM.liteChartEmpty.style.display='flex';
    if(retry>0)setTimeout(()=>loadLiteChart(s,retry-1,skipPopoutSync),LITE_CHART_RETRY_DELAY);
  }finally{
    if(reqId===_liteReqId){
      requestAnimationFrame(()=>requestAnimationFrame(()=>{_liteChartLoading=false;redrawLiteDrawings();if(_liteChecked('compare'))_liteLoadCompareSeries();}));
    }
  }
}
// AUTO-REFRESH CHART — chỉ vá cây nến cuối (series.update(), không setData() lại toàn bộ) nên không nháy màn hình/mất zoom/pan.
function _liteSyncLive(entry){
  if(!_liteChart||!_liteCandle||!_liteData.length||_liteChartLoading||_liteLoadingMore)return;
  if(_liteDrawTool!=='cursor')return;
  const sym=_liteSymbol,tf=_liteTf;
  const le=entry||_getLiveEntry(sym);
  if(!le||!le.price||!window._mainHmapKeys?.has(sym))return;
  const last=_liteData[_liteData.length-1];
  const d=new Date(),ts=le.date||(d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0'));
  const isToday=typeof last.time==='number'?(new Date(last.time*1000).toLocaleDateString('sv')===ts):liteTimeKey(last.time).startsWith(ts);
  if(isToday){
    last.close=le.price;if(tf==='1D'&&le.open)last.open=le.open;last.high=Math.max(last.high,le.price);last.low=Math.min(last.low,le.price);
    const pBar=_liteData.length>1?_liteData[_liteData.length-2]:null;last.pct=pBar&&pBar.close?((last.close-pBar.close)/pBar.close*100):(le.pct!=null?le.pct:last.pct);
    _liteCandle.update(last);
    if(tf==='1D'&&_liteVolumeData&&_liteVolumeData.length&&liteTimeKey(_liteVolumeData[_liteVolumeData.length-1].time).startsWith(ts)){
      const lastVol=_liteVolumeData[_liteVolumeData.length-1];
      if(le.volume)lastVol.value=le.volume;
      lastVol.color=_liteVolColorFor(lastVol,_liteChecked('signalgrp_on')&&_liteChecked('volcolor'));
      _liteVolume.update(lastVol);
    }
  }
  if(!_liteHoverBar||liteTimeKey(_liteHoverBar.time)===liteTimeKey(_liteData[_liteData.length-1].time)){
    updateLiteTitle(_liteData[_liteData.length-1]);updateLiteBigPrice(_liteData[_liteData.length-1]);
  }
  _liteUpdateCompareLive();
}
const LITE_CHART_AUTOREFRESH_SEC=5;
let _liteQuietRefreshing=false;
async function _liteQuietRefreshChart(){
  if(_liteChartLoading||_liteQuietRefreshing||_liteLoadingMore)return;
  if(!_isChartPanelOpen&&!_isChartPopoutWindow)return;
  if(!_liteChart||!_liteCandle||!_liteVolume||!_liteData.length)return;
  if(document.hidden)return;
  if(_liteDrawTool!=='cursor')return;
  const sym=_liteSymbol,tf=_liteTf;
  _liteQuietRefreshing=true;
  try{
    _liteApplyBuySignal(_litePickValidSig(sym));

    const r=await fetch('/api/lightweight_chart/'+encodeURIComponent(sym)+'?tf='+encodeURIComponent(tf)+'&limit=10&nocache=1');
    if(!r.ok)return;
    const j=await r.json();
    if(sym!==_liteSymbol||tf!==_liteTf||!j.candles||!j.candles.length)return;
    _liteRsScore=(!j.is_global&&j.rs!=null&&Number.isFinite(Number(j.rs)))?Number(j.rs):null;
    const rawBar=j.candles[j.candles.length-1];
    if(j.is_global&&(tf==='1D'||!tf)){const oldP=window._lastHmapData?.[sym]?.price||0;(window._lastHmapData??={})[sym]={price:rawBar.close,pct:rawBar.pct};_patchHeatmapCell(sym,rawBar.close,rawBar.pct,0,oldP);}
    const key=liteTimeKey(rawBar.time);
    const rawVol=(j.volume||[]).find(v=>liteTimeKey(v.time)===key);
    const liveEntry=_getLiveEntry(sym);
    if(liveEntry&&liveEntry.price&&window._mainHmapKeys?.has(sym)){
      const isBarToday=typeof rawBar.time==='number'?(new Date(rawBar.time*1000).toLocaleDateString('sv')===liveEntry.date):(liveEntry.date&&key.startsWith(liveEntry.date));
      if(isBarToday){
        rawBar.close=liveEntry.price;
        if(tf==='1D'&&liveEntry.open)rawBar.open=liveEntry.open;
        rawBar.high=Math.max(rawBar.high,liveEntry.price);
        rawBar.low=Math.min(rawBar.low,liveEntry.price);
        if(tf==='1D'&&rawVol&&liveEntry.volume)rawVol.value=liveEntry.volume;
      }
    }
    const isNewBar=!_liteDataByTime.has(key);
    const prevBar=isNewBar?_liteData[_liteData.length-1]:(_liteData.length>1?_liteData[_liteData.length-2]:null);
    rawBar.pct=prevBar?((rawBar.close-prevBar.close)/prevBar.close*100):0;
    const prevRangeBeforeUpdate=_liteGetVisibleLogicalRange();
    if(isNewBar)_liteData.push(rawBar);else _liteData[_liteData.length-1]=rawBar;
    _liteDataByTime.set(key,rawBar);
    _liteCandle.update(rawBar);
    if(rawVol){
      const curLastVol=_liteVolumeData.length?_liteVolumeData[_liteVolumeData.length-1]:null;
      if(!isNewBar&&curLastVol&&(curLastVol.color==='#254fcc'||curLastVol.color==='#00ffe5')&&rawVol.color!=='#254fcc'&&rawVol.color!=='#00ffe5'){
        rawVol.color=curLastVol.color;
      }
      if(isNewBar)_liteVolumeData.push(rawVol);else _liteVolumeData[_liteVolumeData.length-1]=rawVol;
    }
    if(isNewBar)_liteUpdateWhitespace();
    if(isNewBar){
      renderLiteIndicators(false,prevRangeBeforeUpdate,true);
    }else{
      _liteUpdateIndicatorData();
      if(!_liteApplyVisibleLogicalRange(prevRangeBeforeUpdate))setLiteRightOffset();
    }
    if(!_liteHoverBar||liteTimeKey(_liteHoverBar.time)===liteTimeKey(_liteData[_liteData.length-1].time)){
      updateLiteTitle(_liteData[_liteData.length-1]);
      updateLiteBigPrice(_liteData[_liteData.length-1]);
    }
    if(j.vol_forecast){_liteVolForecast=j.vol_forecast;}else if(!j.is_global){_liteFetchVolForecast(sym);}
    _liteUpdateCompareLive();
    if(j.history_signals&&j.history_signals.length)_liteHistorySignals=j.history_signals;
    _liteChartApiSignal=j.signal||null;
    _liteApplyBuySignal(_litePickValidSig(sym));redrawLiteDrawings();
  }catch(e){
  }finally{
    _liteQuietRefreshing=false;
  }
}
// LAZY LOAD LỊCH SỬ — kéo trái tới đầu dữ liệu tự fetch thêm 300 bar cũ hơn và prepend, không nháy màn hình/mất zoom.
async function _liteFetchMoreHistory(){
  if(_liteLoadingMore||!_liteHasMore||!_liteOldestDate||!_liteChart||!_liteCandle)return;
  const sym=_liteSymbol,tf=_liteTf,oldestDate=_liteOldestDate;
  _liteLoadingMore=true;
  try{
    const url='/api/lightweight_chart/'+encodeURIComponent(sym)+'?tf='+encodeURIComponent(tf)+'&limit=800&before='+encodeURIComponent(oldestDate);
    const r=await fetch(url);
    if(!r.ok){return;}
    const j=await r.json();
    if(sym!==_liteSymbol||tf!==_liteTf)return;
    if(!j.candles||!j.candles.length){_liteHasMore=false;return;}
    _liteHasMore=j.has_more!==false;
    const rawNew=j.candles;
    rawNew.forEach((b,i)=>{b.pct=i>0?((b.close-rawNew[i-1].close)/rawNew[i-1].close*100):0;});
    const prevLen=_liteData.length,cMap=new Map();
    [...rawNew,..._liteData].forEach(b=>{if(b&&b.time)cMap.set(tf==='1M'?liteTimeKey(b.time).substring(0,7):liteTimeKey(b.time),b);});
    _liteData=Array.from(cMap.values()).sort((a,b)=>_barMs(a)-_barMs(b));
    _liteDataByTime=new Map(_liteData.map(b=>[liteTimeKey(b.time),b]));
    const vMap=new Map();
    [...(j.volume||[]),..._liteVolumeData].forEach(v=>{if(v&&v.time)vMap.set(tf==='1M'?liteTimeKey(v.time).substring(0,7):liteTimeKey(v.time),v);});
    _liteVolumeData=Array.from(vMap.values()).sort((a,b)=>_barMs(a)-_barMs(b));
    if(j.history_signals&&j.history_signals.length)_liteHistorySignals=Array.from(new Set([...j.history_signals,..._liteHistorySignals]));
    _liteOldestDate=_liteData.length?liteTimeKey(_liteData[0].time):null;
    const prevRange=_liteChart.timeScale().getVisibleLogicalRange();
    const prependCount=_liteData.length-prevLen;
    _liteCandle.setData(_liteData);
    _liteUpdateIndicatorData();
    if(prevRange&&Number.isFinite(prevRange.from)&&Number.isFinite(prevRange.to)){
      const target={from:prevRange.from+prependCount,to:prevRange.to+prependCount};
      requestAnimationFrame(()=>{_liteApplyVisibleLogicalRange(target);redrawLiteDrawings();});
    }else{
      setLiteRightOffset();
      redrawLiteDrawings();
    }
  }catch(e){
  }finally{
    _liteLoadingMore=false;
  }
}
function bindLiteChartControls(){
  loadLiteIndicatorPrefs();
  loadLiteTrendMode();
  bindLiteIndColorPickers();
  bindLiteIndGroupDropdowns();
  bindLiteDrawToolbar();
  const _liteApplyChartInput=_liteBindSymInput(DOM.liteChartInput);
  DOM.liteChartInput?.addEventListener('keydown',e=>{
    if(e.key==='Enter'||e.key===' '){
      e.preventDefault();
      const raw=_liteApplyChartInput();
      loadLiteChart(raw||_liteSymbol,0);
    }
  });
  DOM.liteChartTf?.addEventListener('click',e=>{
    const btn=e.target.closest('.lite-tf-btn');if(!btn)return;
    applyLiteTf(btn.dataset.tf,true);
  });
  // Gắn lên document (không DOM.liteIndicators) + lọc bằng closest — dropdown có thể bị portal ra
  // <body> trên mobile portrait, khi đó sự kiện 'change' không bubble lên tới DOM.liteIndicators nữa.
  document.addEventListener('change',(e)=>{
    if(!(e.target.closest('#lite-indicators')||e.target.closest('.lite-ind-dropdown')))return;
    saveLiteIndicatorPrefs();saveLiteTrendMode();updateLiteIndGroupCounts();
    // 4 checkbox nhóm Signal chỉ ảnh hưởng mũi tên/badge/màu volume/giá phóng to — không cần renderLiteIndicators() đầy đủ.
    const val=e.target?.value;
    const name=e.target?.name;
    if(val==='signal'||val==='volcolor'||val==='signalgrp_on'||val==='bigprice'){
      if(val!=='signal'&&val!=='bigprice')_liteRefreshVolumeTop(_liteChecked('signalgrp_on')&&_liteChecked('volcolor'));
      if(val==='bigprice'||val==='signalgrp_on')updateLiteBigPrice(_liteHoverBar||(_liteData&&_liteData.length?_liteData[_liteData.length-1]:null));
      if(val!=='bigprice'){ // bigprice riêng lẻ không đụng tới marker tín hiệu hay hình vẽ tay — khỏi vẽ lại thừa
        _liteApplyBuySignal();
        redrawLiteDrawings(); // renderLiteIndicators() không chạy ở nhánh này nên không ai tự redraw — phải tự gọi
      }
    }else if(val==='compare'){if(_liteChecked('compare'))_liteLoadCompareSeries();else _liteRemoveCompareSeries();}else if(val==='trend'||name==='trend-mode'){
      _liteTrendFillData=_liteChecked('trend')?_trendCloudData(_liteData,LITE_TREND_PERIOD,LITE_TREND_MULT,_liteTrendMode()):null;
      redrawLiteDrawings();
    }else if(val==='bb'){
      if(_liteChecked('bb')){
        const bb=_bbands(_liteData,20,2);
        _liteBBFillData={upper:bb.upper,mid:bb.mid,lower:bb.lower,color:_liteIndColors.bb};
      }else{
        _liteBBFillData=null;
      }
      redrawLiteDrawings();
    }else{
      renderLiteIndicators();
      _liteApplyBuySignal();
    }
  });
  DOM.liteChartFrame?.addEventListener('wheel',()=>{_liteUserInteractedZoom=true;},{passive:true});
  DOM.liteChartFrame?.addEventListener('pointerdown',()=>{_liteUserInteractedZoom=true;},{passive:true});
  DOM.liteChartFrame?.addEventListener('click',()=>{
    // Không cướp focus về khung chart khi đang gõ chữ (công cụ Text) — tránh phím gõ sau bị hiểu nhầm thành gõ mã.
    if(_liteTextEditPos)return;
    DOM.liteChartFrame.focus();
  });
  DOM.liteChartFrame?.addEventListener('mouseenter',()=>{
    _litePointerInside=true;
    if(_liteTextEditPos)return;
    const tag=(document.activeElement?.tagName||'').toLowerCase();
    if(tag!=='input'&&tag!=='textarea')DOM.liteChartFrame.focus();
  });
  DOM.liteChartFrame?.addEventListener('mouseleave',()=>{_litePointerInside=false;_liteHoverBar=null;if(_liteData&&_liteData.length){updateLiteTitle(_liteData[_liteData.length-1]);updateLiteBigPrice(_liteData[_liteData.length-1]);}});
  DOM.liteChartFrame?.addEventListener('keydown',e=>{
    // Đang gõ chữ (công cụ Text) thì bỏ qua phím tắt khung chart; đây là lớp bảo vệ thêm phòng focus chưa kịp chuyển.
    if(_liteTextEditPos)return;
    if((e.key==='Delete'||e.key==='Backspace')&&_liteSelectedId!=null){
      e.preventDefault();
      _liteDrawings=_liteDrawings.filter(d=>d.id!==_liteSelectedId);
      _liteSelectedId=null;saveLiteDrawings();redrawLiteDrawings();
      return;
    }
    // Enter / Space / Escape khi đang vẽ dở Zigzag → KẾT THÚC (chốt) nét vẽ, không phải huỷ.
    if((e.key==='Enter'||e.key===' '||e.key==='Escape')&&_liteZigzagPending){
      e.preventDefault();
      _liteFinishZigzag();
      setLiteDrawTool('cursor');
      return;
    }
    if(e.key==='Escape'){
      if(_liteChannelPending||_liteArcPending||_liteZigzagPending||_liteLinePending||_liteSelectedId!=null){
        _liteChannelPending=null;_liteArcPending=null;_liteZigzagPending=null;_liteLinePending=null;_liteSelectedId=null;redrawLiteDrawings();
      }
      return;
    }
    if(_liteTryDesktopTfShortcut(e))return;
    // stopPropagation() chặn bubble để tránh gọi openLiteSearch() 2 lần cho 1 phím bấm.
    if(_liteTryOpenSearchOnKey(e))e.stopPropagation();
  });
  document.addEventListener('keydown',e=>{
    if(_liteTryDesktopTfShortcut(e))return;
    if((!(_isChartPopoutWindow&&!document.documentElement.classList.contains('popout-dash-view'))&&!_litePointerInside)||_liteTextEditPos)return;
    const tag=(document.activeElement?.tagName||'').toLowerCase();
    if(tag==='input'||tag==='textarea')return;
    if(e.key==='ArrowLeft'||e.key==='ArrowRight'){
      const ts=_liteChart?.timeScale(),r=ts?.getVisibleLogicalRange();
      if(r&&Number.isFinite(r.from)){
        e.preventDefault();
        ts.setVisibleLogicalRange({from:r.from+(e.key==='ArrowLeft'?-1:1),to:r.to+(e.key==='ArrowLeft'?-1:1)});
        redrawLiteDrawings();
      }
      return;
    }
    _liteTryOpenSearchOnKey(e);
  });
  const _liteApplyChartSearch=_liteBindSymInput(DOM.liteChartSearch);
  DOM.liteChartSearch?.addEventListener('input',resizeLiteSearchInput);
  DOM.liteChartSearch?.addEventListener('keydown',e=>{
    if(e.key==='Escape'){DOM.liteChartSearch.classList.remove('on');DOM.liteChartFrame.focus();}
    if((e.key==='Enter'||e.key===' ')&&DOM.liteChartSearch.value){
      e.preventDefault();
      const raw=_liteApplyChartSearch();
      DOM.liteChartSearch.classList.remove('on');
      DOM.liteChartFrame?.focus();
      loadLiteChart(raw,0);
    }
  });
  DOM.liteMacdExpandBtn?.addEventListener('click',()=>{
    const prevRange=_liteGetVisibleLogicalRange();
    _liteMacdExpanded=!_liteMacdExpanded;
    applyLitePaneLayout();
    _liteApplyVisibleLogicalRange(prevRange);
  });
  DOM.liteMacdResizer?.addEventListener('pointerdown',e=>{
    e.preventDefault();
    const startY=e.clientY,startH=_liteMacdSoloHeight||DOM.liteMacdChart.clientHeight||176;
    // Gộp pointermove bằng rAF thành 1 lần cập nhật layout/frame — applyLitePaneLayout() nặng nên gọi trực tiếp mỗi pointermove sẽ giật.
    let pendingH=null,rafId=null;
    const flush=()=>{
      rafId=null;
      if(pendingH===null)return;
      const prevRange=_liteGetVisibleLogicalRange();
      DOM.liteMacdChart.style.height=pendingH+'px';
      applyLitePaneLayout();
      _liteApplyVisibleLogicalRange(prevRange);
      pendingH=null;
    };
    const move=ev=>{
      pendingH=Math.max(120,Math.min(340,startH-(ev.clientY-startY)));
      _liteMacdSoloHeight=pendingH;_liteMacdExpanded=false;
      if(rafId===null)rafId=requestAnimationFrame(flush);
    };
    const up=()=>{
      window.removeEventListener('pointermove',move);
      window.removeEventListener('pointerup',up);
      if(rafId!==null){cancelAnimationFrame(rafId);flush();}
    };
    window.addEventListener('pointermove',move);
    window.addEventListener('pointerup',up);
  });
}
function _getPopupViewport(){
  const left=Number.isFinite(window.screen.availLeft)?window.screen.availLeft:0;
  const top=Number.isFinite(window.screen.availTop)?window.screen.availTop:0;
  const height=Math.max(720,window.screen.availHeight||window.innerHeight||800);
  const width=Math.max(960,window.screen.availWidth||window.innerWidth||1280);
  return{left,top,width,height};
}
function _openMaximizedWindow(url,name,width,height,offsetLeft,offsetTop,extra='',align='right'){
  const box=_getPopupViewport();
  const popupLeft=align==='left'?(box.left+offsetLeft):(box.left+Math.max(0,box.width-width-offsetLeft));
  const features=[
    `left=${popupLeft}`,`top=${box.top+offsetTop}`,`width=${width}`,`height=${height}`,
    'resizable=yes','scrollbars=yes','menubar=no','toolbar=no','location=no','status=no'
  ];
  if(extra)features.push(extra);
  const win=window.open(url,name,features.join(','));
  if(win){
    try{win.moveTo(popupLeft,box.top+offsetTop);}catch(e){}
    try{win.resizeTo(width,height);}catch(e){}
  }
  return win;
}
function _resetPopupChrome(){
  $('popup-phdr').style.display='';
  DOM.mobHdrRow1.style.display='none';
  DOM.mobTabRow.style.display='none';
  DOM.mobHdrLand.style.display='';
  DOM.mobClose.style.display='none';
}
// HEATMAP DATA
const HMAP_COLS=__HMAP_COLS_CONFIG__;
const TS_POOL=__TS_POOL_CONFIG__;
// HEATMAP RENDER
function cellStyle(pct){
  let r,g,b;
  const pos=[[235,248,238],[231,247,234],[225,245,228],[220,243,224],[215,242,220],[205,238,211],[195,235,200],[186,232,193],[178,228,186],[169,224,178],[160,220,170],[154,218,165],[148,216,160]];
  const neg=[[255,232,225],[255,228,221],[255,223,216],[254,216,209],[253,208,201],[252,199,191],[250,190,181],[248,181,172],[246,173,164],[244,166,158],[243,160,153],[242,155,149],[240,150,145]];
  if(pct>=6.5){r=250;g=170;b=225}else if(pct>=0.05){[r,g,b]=pos[Math.min(pos.length-1,Math.floor(pct*2))]}
  else if(pct>-0.05){r=245;g=245;b=200}else if(pct>=-6.5){[r,g,b]=neg[Math.min(neg.length-1,Math.floor(Math.abs(pct)*2))]}
  else{r=175;g=250;b=255}
  return{bg:`rgb(${r},${g},${b})`,fg:(.299*r+.587*g+.114*b)>160?'rgb(30,30,30)':'rgb(15,15,15)'};
}
// Treemap dùng bảng màu riêng: trần/tham chiếu/sàn màu phẳng cố định; còn lại hue cố định xanh lá 142°/đỏ 0°, 13 mức sáng.
function _tmLightness(r,g,b){return(Math.max(r,g,b)+Math.min(r,g,b))/510;}
function _tmHue2Rgb(p,q,t){
  if(t<0)t+=1;if(t>1)t-=1;
  if(t<1/6)return p+(q-p)*6*t;
  if(t<1/2)return q;
  if(t<2/3)return p+(q-p)*(2/3-t)*6;
  return p;
}
function _tmHslToRgb(h,s,l){
  let r,g,b;
  if(s===0){r=g=b=l;}
  else{
    const q=l<0.5?l*(1+s):l+s-l*s,p=2*l-q;
    r=_tmHue2Rgb(p,q,h+1/3);g=_tmHue2Rgb(p,q,h);b=_tmHue2Rgb(p,q,h-1/3);
  }
  return[Math.round(r*255),Math.round(g*255),Math.round(b*255)];
}
const TM_POS_L_MIN=0.714, TM_POS_L_MAX=0.947; // dải sáng gốc của thang xanh (đậm→nhạt theo %)
const TM_NEG_L_MIN=0.755, TM_NEG_L_MAX=0.941; // dải sáng gốc của thang đỏ (đậm→nhạt theo %)
// Pha màu gốc với trắng theo hệ số alpha cố định — tạo "màng mờ" đồng bộ, áp cho cả 3 màu cố định (tím/vàng/xanh dương) để cùng chất liệu với xanh/đỏ.
const TM_VEIL_ALPHA=0.82;
function _tmVeil(r,g,b){
  const a=TM_VEIL_ALPHA;
  return[Math.round(r*a+255*(1-a)),Math.round(g*a+255*(1-a)),Math.round(b*a+255*(1-a))];
}
function treemapCellStyle(pct){
  if(pct>=6.5){const[r,g,b]=_tmVeil(168,85,247);return{bg:`rgb(${r},${g},${b})`,fg:'rgb(255,255,255)'};} // trần: tím
  if(pct>-0.05&&pct<0.05){const[r,g,b]=_tmVeil(242,201,76);return{bg:`rgb(${r},${g},${b})`,fg:'rgb(15,15,15)'};} // tham chiếu: vàng
  if(pct<=-6.5){const[r,g,b]=_tmVeil(59,130,246);return{bg:`rgb(${r},${g},${b})`,fg:'rgb(255,255,255)'};} // sàn: xanh da trời
  const{bg}=cellStyle(pct);
  const m=/rgb\((\d+),\s*(\d+),\s*(\d+)\)/.exec(bg);
  if(!m)return{bg,fg:'rgb(255,255,255)'};
  const l=_tmLightness(+m[1],+m[2],+m[3]);
  let r,g,b;
  if(pct>=0.05){
    // Xanh lá cây thật (hue ~150°): dải lightness hẹp, không quá mờ ở mức % nhỏ
    const t=Math.max(0,Math.min(1,(l-TM_POS_L_MIN)/(TM_POS_L_MAX-TM_POS_L_MIN)));
    const ll=0.42+t*(0.54-0.42);
    [r,g,b]=_tmHslToRgb(150/360,0.58,ll);
  }else{
    // Đỏ thật (hue cố định 0°, không ngả hồng): dải lightness hẹp
    const t=Math.max(0,Math.min(1,(l-TM_NEG_L_MIN)/(TM_NEG_L_MAX-TM_NEG_L_MIN)));
    const ll=0.50+t*(0.62-0.50);
    [r,g,b]=_tmHslToRgb(0,0.68,ll);
  }
  return{bg:`rgb(${r},${g},${b})`,fg:'rgb(255,255,255)'};
}
function avgPct(syms,d){let s=0,c=0;for(const k of syms)if(d[k]){s+=d[k].pct||0;c++;}return c?s/c:0;}
function sortByPct(syms,d){return[...syms].sort((a,b)=>((d[b]||{}).pct||0)-((d[a]||{}).pct||0));}
function fmtP(p){return(!p||p<=0)?'—':(p<100?p.toFixed(2):p.toFixed(1));}
function mkCell(sym,d){
  const e=d[sym]||{},pct=typeof e.pct==='number'?e.pct:0,price=typeof e.price==='number'?e.price:0;
  const{bg,fg}=cellStyle(pct),sign=pct>=0?'+':'';
  return `<div class="hmap-cell" data-sym="${sym}" style="background:${bg};color:${fg}" title="${sym}|${fmtP(price)}|${sign}${pct.toFixed(2)}%"><span class="hc-sym">${sym}</span><span class="hc-price">${fmtP(price)}</span><span class="hc-pct">${sign}${pct.toFixed(1)}%</span></div>`;
}
function mkGroup(name,syms,d){
  const avg=avgPct(syms,d),sign=avg>=0?'+':'',cls=avg>0.05?'pos':avg<-0.05?'neg':'zer';
  return `<div class="hmap-group"><div class="hmap-ghdr"><span class="hmap-gname">${name}</span><span class="hmap-gavg ${cls}">${sign}${avg.toFixed(1)}%</span></div>${sortByPct(syms,d).map(s=>mkCell(s,d)).join('')}</div>`;
}
function mkSectorCol(d){
  const groups=[];
  HMAP_COLS.forEach(cd=>cd.groups.forEach(g=>{if(g.name!=='VN30')groups.push({name:g.name,avg:avgPct(g.syms,d)});}));
  groups.sort((a,b)=>b.avg-a.avg);
  return`<div class="hmap-group hmap-sector-group"><div class="hmap-ghdr"><span class="hmap-gname">NGÀNH NGHỀ</span></div>${groups.slice(0,10).map(g=>{const{bg,fg}=cellStyle(g.avg),sign=g.avg>=0?'+':'';return`<div class="hmap-sector-cell" style="background:${bg};color:${fg}"><span class="hsc-name">${g.name}</span><span class="hsc-pct">${sign}${g.avg.toFixed(1)}%</span></div>`;}).join('')}</div>`;
}
function mkFollowGroup(d){
  if(!FOLLOW.length||!FOLLOW_ON)return'';
  const avg=avgPct(FOLLOW,d),sign=avg>=0?'+':'',cls=avg>0.05?'pos':avg<-0.05?'neg':'zer';
  return `<div class="hmap-group hmap-follow-overlay"><div class="hmap-ghdr"><span class="hmap-gname">FOLLOW</span><span class="hmap-gavg ${cls}">${sign}${avg.toFixed(1)}%</span></div>${sortByPct(FOLLOW,d).map(s=>mkCell(s,d)).join('')}</div>`;
}
let _suppressFlashUntil=0,_hmapFlashEnabled=localStorage.getItem('hmap_flash_enabled')!=='0';
function _patchHeatmapCell(sym,price,pct,totalVal,prevPrice){
  const old=window._lastHmapData?.[sym];
  const oldPrice=typeof prevPrice==='number'?prevPrice:(typeof old?.price==='number'?old.price:0);
  const sign=pct>=0?'+':'',style=cellStyle(pct),hasChanged=oldPrice>0&&price>0&&price!==oldPrice,isChanged=hasChanged&&_hmapFlashEnabled&&Date.now()>_suppressFlashUntil,isUp=price>oldPrice;

  document.querySelectorAll(`.hmap-cell[data-sym="${sym}"]`).forEach(cell=>{
    const pEl=cell.querySelector('.hc-price'),pctEl=cell.querySelector('.hc-pct');
    if(pEl&&pEl.textContent!==fmtP(price))pEl.textContent=fmtP(price);
    if(pctEl)pctEl.textContent=`${sign}${pct.toFixed(1)}%`;
    cell.style.background=style.bg;cell.style.color=style.fg;
    cell.title=`${sym}|${fmtP(price)}|${sign}${pct.toFixed(2)}%`;
    if(isChanged){
      cell.classList.remove('flash-up','flash-down');
      void cell.offsetWidth;
      cell.classList.add(isUp?'flash-up':'flash-down');
      setTimeout(()=>cell.classList.remove('flash-up','flash-down'),1800);
    }
  });

  document.querySelectorAll(`.lg-sym-item[data-sym="${sym}"]`).forEach(item=>{
    const pEl=item.querySelector('.lg-sym-price'),pctEl=item.querySelector('.lg-sym-pct');
    const color=pct>0?'var(--green)':pct<0?'var(--red)':'#ca8a04';
    const gName=item.closest('.lg-group')?.dataset.group||'';
    if(pEl&&!gName.includes('STRENGTH')&&!gName.includes('SỨC MẠNH'))pEl.textContent=fmtP(price);
    if(pctEl){
      pctEl.textContent=`${sign}${pct.toFixed(1)}%`;
      pctEl.style.color=color;
      if(hasChanged){
        pctEl.classList.remove('flash-up','flash-down');
        void pctEl.offsetWidth;
        pctEl.classList.add(isUp?'flash-up':'flash-down');
        setTimeout(()=>pctEl.classList.remove('flash-up','flash-down'),1800);
      }
    }
  });
}
function renderHeatmap(d){
  if(!d||!Object.keys(d).length){
    if(!DOM.hmapGrid.querySelector('.hmap-cell')){
      DOM.hmapGrid.innerHTML='<div class="empty"><div class="big">🗺</div><div>Chưa có dữ liệu</div></div>';
    }
    return;
  }
  if(!DOM.hmapGrid.querySelector('.hmap-cell')){
    const maxRows=Math.max(...HMAP_COLS.map(cd=>cd.groups.reduce((s,g)=>s+g.syms.length,0)));
    const tsSyms=TS_POOL.filter(s=>d[s]!==undefined).sort((a,b)=>((d[b]||{}).pct||0)-((d[a]||{}).pct||0)).slice(0,maxRows);
    const parts=[`<div class="hmap-col">${mkGroup('TRADING STOCKS',tsSyms,d)}</div>`];
    HMAP_COLS.forEach((cd,i)=>{
      const extra=i===HMAP_COLS.length-1?mkSectorCol(d):'';
      const followExtra=i===0?mkFollowGroup(d):'';
      parts.push(`<div class="hmap-col">${cd.groups.map(g=>mkGroup(g.name,g.syms,d)).join('')}${followExtra}${extra}</div>`);
    });
    DOM.hmapGrid.innerHTML=parts.join('');
    window._lastHmapData={...d};
    return;
  }

  const maxRows=Math.max(...HMAP_COLS.map(cd=>cd.groups.reduce((s,g)=>s+g.syms.length,0)));
  const tsSyms=TS_POOL.filter(s=>d[s]!==undefined).sort((a,b)=>((d[b]||{}).pct||0)-((d[a]||{}).pct||0)).slice(0,maxRows);
  const tsCol=DOM.hmapGrid.querySelector('.hmap-col');
  const gEl=tsCol?.querySelector('.hmap-group'),cSyms=Array.from(tsCol?.querySelectorAll('.hmap-cell')||[],c=>c.dataset.sym);
  tsSyms.filter(s=>!cSyms.includes(s)).forEach(s=>{const t=document.createElement('div');t.innerHTML=mkCell(s,d);if(t.firstElementChild)gEl?.appendChild(t.firstElementChild);});
  cSyms.filter(s=>!tsSyms.includes(s)).forEach(s=>tsCol?.querySelector(`.hmap-cell[data-sym="${s}"]`)?.remove());

  const old=Object.assign({},window._lastHmapData||{}),changed=[],unchanged=[];
  Object.keys(d).forEach(s=>{
    const it=d[s]||{},oldP=old[s]?.price;
    if(oldP>0&&it.price>0&&it.price!==oldP)changed.push({s,it,oldP});
    else unchanged.push({s,it,oldP:oldP||0});
  });
  window._lastHmapData=Object.assign({},window._lastHmapData,d);
  unchanged.forEach(({s,it,oldP})=>{_patchHeatmapCell(s,it.price||0,it.pct||0,it.total_value||0,oldP);});
  if(changed.length){
    const maxDelay=Math.max(600,(HMAP_TTL-1.2)*1000);
    changed.sort(()=>Math.random()-0.5).forEach(({s,it,oldP},i)=>{
      setTimeout(()=>{_patchHeatmapCell(s,it.price||0,it.pct||0,it.total_value||0,oldP);},(i/changed.length)*maxDelay+Math.random()*150);
    });
  }

  DOM.hmapGrid.querySelectorAll('.hmap-group').forEach(group=>{
    const avgEl=group.querySelector('.hmap-gavg');
    if(avgEl){
      const cells=Array.from(group.querySelectorAll('.hmap-cell'));
      let sum=0,count=0;
      cells.forEach(c=>{
        const s=c.dataset.sym;
        if(d[s]&&typeof d[s].pct==='number'){sum+=d[s].pct;count++;}
      });
      if(count>0){
        const avg=sum/count,sign=avg>=0?'+':'';
        avgEl.className=`hmap-gavg ${avg>0.05?'pos':avg<-0.05?'neg':'zer'}`;
        avgEl.textContent=`${sign}${avg.toFixed(1)}%`;
      }
      cells.sort((a,b)=>((d[b.dataset.sym]||{}).pct||0)-((d[a.dataset.sym]||{}).pct||0));
      cells.forEach(c=>group.appendChild(c));
    }
  });

  const secGroup=DOM.hmapGrid.querySelector('.hmap-sector-group');
  if(secGroup){
    const groups=[];
    HMAP_COLS.forEach(cd=>cd.groups.forEach(g=>{if(g.name!=='VN30')groups.push({name:g.name,avg:avgPct(g.syms,d)});}));
    groups.sort((a,b)=>b.avg-a.avg);
    secGroup.querySelectorAll('.hmap-sector-cell').forEach((cell,i)=>{
      const g=groups[i];
      if(g){
        const nameEl=cell.querySelector('.hsc-name'),pctEl=cell.querySelector('.hsc-pct');
        if(nameEl)nameEl.textContent=g.name;
        if(pctEl)pctEl.textContent=`${g.avg>=0?'+':''}${g.avg.toFixed(1)}%`;
        const st=cellStyle(g.avg);
        cell.style.background=st.bg;cell.style.color=st.fg;
      }
    });
  }
}
// Event delegation heatmap
DOM.hmapGrid.addEventListener('click',e=>{
  const cell=e.target.closest('.hmap-cell');if(!cell)return;
  const sym=cell.dataset.sym;
  // Mobile dùng chung cơ chế với desktop: thẻ CHART đang mở thì nhảy chart tại chỗ, đóng mới mở popup — xem _hmapDesktopClick().
  _hmapDesktopClick(sym);
});
DOM.hmapGrid.addEventListener('dblclick',e=>{
  // Mobile dùng chung cơ chế dblclick với desktop (double-tap luôn mở openChart) — trước đây bị chặn bằng IS_MOBILE().
  const cell=e.target.closest('.hmap-cell');if(!cell)return;
  if(_hmapClickTimer)clearTimeout(_hmapClickTimer);
  _jumpLiteChart(cell.dataset.sym);
  openChart(cell.dataset.sym);
});
// Gửi mã sang cửa sổ CHART popout ngay khi biết mã, không chờ chart chính tải xong, để 2 chart fetch song song.
function _syncChartPopoutSymbol(sym){
  const s=String(sym||'').toUpperCase().trim();
  if(s&&s!==_liteSymbol){
    _chartSyncChannel?.postMessage({type:'CHART_POPOUT_SYNC',symbol:s});
  }
}
function _jumpLiteChart(sym){
  _syncChartPopoutSymbol(sym);
  loadLiteChart(sym,0,true);
}
let _hmapClickTimer=null;
function _hmapDesktopClick(sym){
  if(_hmapClickTimer)clearTimeout(_hmapClickTimer);
  _hmapClickTimer=setTimeout(()=>{
    _jumpLiteChart(sym);
    if(_isChartPanelOpen||_isChartPopoutWindow||(_chartPopoutWin&&!_chartPopoutWin.closed)||(Date.now()-_popoutPulse<2500))return;
    openChart(sym);
  },220);
}
// Event delegation sig-list
DOM.sigList.addEventListener('click',e=>{
  const row=e.target.closest('.sig-row');if(!row)return;
  _hmapDesktopClick(row.dataset.sym); // đồng bộ mobile/desktop — xem ghi chú tại hmapGrid ở trên
});
DOM.sigList.addEventListener('dblclick',e=>{
  // Đồng bộ mobile/desktop — xem ghi chú tại hmapGrid ở trên.
  const row=e.target.closest('.sig-row');if(!row)return;
  if(_hmapClickTimer)clearTimeout(_hmapClickTimer);
  _jumpLiteChart(row.dataset.sym);
  openChart(row.dataset.sym);
});
DOM.momentumList.addEventListener('click',e=>{
  const row=e.target.closest('.momentum-row');if(!row)return;
  _hmapDesktopClick(row.dataset.sym); // đồng bộ mobile/desktop — xem ghi chú tại hmapGrid ở trên
});
DOM.momentumList.addEventListener('dblclick',e=>{
  const row=e.target.closest('.momentum-row');if(!row)return;
  if(_hmapClickTimer)clearTimeout(_hmapClickTimer);
  _jumpLiteChart(row.dataset.sym);
  openChart(row.dataset.sym);
});
DOM.strengthList.addEventListener('click',e=>{
  const row=e.target.closest('.momentum-row');if(!row)return;
  _hmapDesktopClick(row.dataset.sym);
});
DOM.strengthList.addEventListener('dblclick',e=>{
  const row=e.target.closest('.momentum-row');if(!row)return;
  if(_hmapClickTimer)clearTimeout(_hmapClickTimer);
  _jumpLiteChart(row.dataset.sym);
  openChart(row.dataset.sym);
});
DOM.signalHeader.addEventListener('click',e=>{
  if(e.target.closest('#journal-open-btn'))return;
  DOM.momentumBox.classList.toggle('on');
});
// MARKET HEALTH RENDER
function healthEsc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
// Nhãn trục thời gian dưới chart HEALTH chỉ cần Tháng/Năm (ngày cụ thể đã có sẵn qua crosshair khi hover/chạm) — đổi "YYYY-MM-DD" thành "MM/YYYY".
function healthAxisDate(dateStr){
  const m=/^(\d{4})-(\d{2})-(\d{2})$/.exec(String(dateStr||''));
  return m?`${m[2]}/${m[1]}`:String(dateStr||'');
}
function healthBand(score){
  const s=Number(score);
  if(s>=80)return{label:'Hưng phấn',fill:'#7e22ce'};
  if(s>=60)return{label:'Lạc quan',fill:'#16a34a'};
  if(s>=40)return{label:'Trung tính',fill:'#ca8a04'};
  if(s>=20)return{label:'Bi quan',fill:'#dc2626'};
  return{label:'Sợ hãi',fill:'#0284c7'};
}
// Chu kỳ hiển thị HEALTH cố định 60/120 phiên (không zoom/kéo lịch sử); backend trả tối đa 120 phiên.
const HEALTH_PERIODS=[60,120];
let _healthFullHistory=[];      // toàn bộ lịch sử tải về gần nhất từ /api/market_health
let _healthWindowLen=HEALTH_PERIODS[0]; // số phiên đang hiển thị (đổi khi bấm tab chu kỳ)
let _healthLayout=null;         // toạ độ của lần vẽ khung gần nhất, dùng để tính crosshair mà không phải vẽ lại toàn bộ SVG
let _healthShowVni=false;       // có đang bật overlay VNINDEX để đối chiếu không
function renderHealthChart(history){
  _healthFullHistory=(history||[]).filter(p=>Number.isFinite(Number(p.score)));
  _healthRenderWindow();
}
function setHealthPeriod(days){
  if(_healthWindowLen===days)return;
  _healthWindowLen=days;
  DOM.healthPeriodTabs?.querySelectorAll('.health-period-tab').forEach(b=>b.classList.toggle('on',Number(b.dataset.days)===days));
  _healthRenderWindow();
}
function _healthRenderWindow(){
  const total=_healthFullHistory.length;
  if(!total){
    DOM.healthSvg.innerHTML='<foreignObject x="0" y="0" width="900" height="360"><div class="health-empty">Chưa có dữ liệu Mrk Health</div></foreignObject>';
    _healthLayout=null;
    return;
  }
  const windowLen=Math.min(_healthWindowLen,total);
  const start=Math.max(0,total-windowLen);
  const h=_healthFullHistory.slice(start,total);
  // viewBox tính theo tỉ lệ thật của khung (CSS Grid co giãn) thay vì cố định 900x360, để chữ/nét vẽ không bị méo khi khung đổi kích thước.
  const rectBox=DOM.healthSvg.getBoundingClientRect();
  const aspect=(rectBox.width>0&&rectBox.height>0)?rectBox.height/rectBox.width:(360/900);
  const W=900,H=Math.round(Math.min(720,Math.max(320,W*aspect)));
  const scale=H/360;
  // Lề trái/phải (L/R) giữ cố định, không co theo scale (tỉ lệ cao/rộng) để tránh ăn vào dải màu và giữ đúng vị trí checkbox VNINDEX.
  const L=52,R=128,T=Math.round((rectBox.width<768?30:28)*scale),B=Math.round(34*scale),plotW=W-L-R,plotH=H-T-B;
  const fs=Math.max(9,Math.round(10*scale));
  // Chừa khoảng đệm 2 bên để đường line không chạm sát mép trái/phải của khung.
  const padX=16;
  DOM.healthSvg.setAttribute('viewBox',`0 0 ${W} ${H}`);
  const bands=[
    {from:80,to:100,c1:'#f5e8ff',c2:'#7e22ce',label:'Hưng phấn'},
    {from:60,to:80,c1:'#dcfce7',c2:'#16a34a',label:'Lạc quan'},
    {from:40,to:60,c1:'#fef9c3',c2:'#ca8a04',label:'Trung tính'},
    {from:20,to:40,c1:'#fee2e2',c2:'#dc2626',label:'Bi quan'},
    {from:0,to:20,c1:'#e0f2fe',c2:'#0284c7',label:'Sợ hãi'},
  ];
  const y=v=>T+(100-v)/100*plotH;
  const x=i=>L+padX+(h.length===1?(plotW-2*padX):(plotW-2*padX)*i/(h.length-1));
  const defs=bands.map((b,i)=>`<linearGradient id="healthBand${i}" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${b.c2}" stop-opacity=".30"/><stop offset="1" stop-color="${b.c1}" stop-opacity=".74"/></linearGradient>`).join('');
  const rects=bands.map((b,i)=>{
    const y0=y(b.to),y1=y(b.from),mid=(y0+y1)/2+4;
    // Nhãn dải màu đặt NGOÀI vùng tô (x=W-R+8, cùng lề với trục giá trị bên phải), giống cách nhãn thời gian (ngày) nằm ngoài, dưới trục dưới.
    return `<rect x="${L}" y="${y0}" width="${plotW}" height="${y1-y0}" fill="url(#healthBand${i})"/><text x="${W-R+8}" y="${mid}" text-anchor="start" fill="#334155" font-family="IBM Plex Sans, sans-serif" font-size="${fs}" font-weight="700">${b.label}</text>`;
  }).join('');
  // Trục dọc: mốc cố định mỗi 20 điểm (0-20-40-60-80-100), tách riêng khỏi ngưỡng phân vùng màu ở trên — hai việc khác nhau.
  const grid=[0,20,40,60,80,100].map(v=>`<line x1="${L}" x2="${W-R}" y1="${y(v)}" y2="${y(v)}" stroke="#94a3b8" stroke-opacity=".35"/><text x="${L-10}" y="${y(v)+4}" text-anchor="end" fill="#64748b" font-family="IBM Plex Sans, sans-serif" font-size="${fs}">${v}</text>`).join('');
  const lineW=(1.75*scale).toFixed(2); // HEALTH và VNINDEX dùng chung độ dày nét
  const pts=h.map((p,i)=>`${x(i)},${y(Number(p.score))}`).join(' ');
  // Overlay VNINDEX chuẩn hoá về thang 0-100 theo min/max cửa sổ đang xem để dùng chung trục dọc với HEALTH; giá trị thật vẫn hiện đúng qua crosshair.
  let vniPolyline='',vniMin=null,vniMax=null;
  if(_healthShowVni){
    const vals=h.map(p=>Number(p.vnindex)).filter(v=>Number.isFinite(v));
    if(vals.length>=2){
      vniMin=Math.min(...vals);vniMax=Math.max(...vals);
      const norm=v=>vniMax>vniMin?10+((v-vniMin)/(vniMax-vniMin))*80:50;
      let segs=[],cur=[];
      h.forEach((p,i)=>{
        const v=Number(p.vnindex);
        if(Number.isFinite(v))cur.push(`${x(i)},${y(norm(v))}`);
        else{if(cur.length>1)segs.push(cur);cur=[];}
      });
      if(cur.length>1)segs.push(cur);
      vniPolyline=segs.map(seg=>`<polyline points="${seg.join(' ')}" fill="none" stroke="#f97316" stroke-width="${lineW}" stroke-linejoin="round" stroke-linecap="round"/>`).join('');
    }
  }
  // Trục X: nhiều mốc thời gian dọc theo trục thay vì chỉ đầu/cuối
  const tickCount=Math.min(6,h.length);
  const tickIdxs=[...new Set(tickCount<=1?[0]:Array.from({length:tickCount},(_,k)=>Math.round(k*(h.length-1)/(tickCount-1))))];
  const xLabels=tickIdxs.map(i=>{
    const anchor=i===0?'start':(i===h.length-1?'end':'middle');
    return `<text x="${x(i)}" y="${H-10}" text-anchor="${anchor}" fill="#64748b" font-family="IBM Plex Sans, sans-serif" font-size="${fs}">${healthAxisDate(h[i].date)}</text>`;
  }).join('');
  DOM.healthSvg.innerHTML=`<defs>${defs}</defs><rect x="0" y="0" width="${W}" height="${H}" fill="#fff"/>${rects}${grid}<polyline points="${pts}" fill="none" stroke="#0f172a" stroke-width="${lineW}" stroke-linejoin="round" stroke-linecap="round"/>${vniPolyline}${xLabels}<g id="health-crosshair" style="display:none"></g>`;
  _healthLayout={h,L,R,T,B,H,W,plotW,plotH,padX,x,y,vniMin,vniMax,scale};
}
// Crosshair gắn nhãn vào trục dưới/phải (giống thẻ CHART); SVG preserveAspectRatio="none" nên phải quy đổi pixel về hệ viewBox trước khi tính điểm gần nhất.
function _healthClientX(evt){
  return evt.touches&&evt.touches.length?evt.touches[0].clientX:evt.clientX;
}
// Quy đổi toạ độ con trỏ (pixel thật) sang hệ viewBox — dùng chung cho tìm điểm gần nhất (hover) và kiểm tra vùng zoom.
function _healthEventToSvgPoint(evt){
  if(!_healthLayout)return null;
  const cx=_healthClientX(evt);
  const cy=evt.touches&&evt.touches.length?evt.touches[0].clientY:evt.clientY;
  if(cx==null||cy==null)return null;
  const rect=DOM.healthSvg.getBoundingClientRect();
  if(!rect.width||!rect.height)return null;
  const{W,H}=_healthLayout;
  return{x:(cx-rect.left)*(W/rect.width),y:(cy-rect.top)*(H/rect.height)};
}
function _healthIdxFromEvent(evt){
  if(!_healthLayout)return null;
  const pt=_healthEventToSvgPoint(evt);
  if(!pt)return null;
  const {h,L,plotW,padX}=_healthLayout;
  if(!h.length)return null;
  const usableW=plotW-2*padX;
  const ratio=usableW>0?Math.min(1,Math.max(0,(pt.x-L-padX)/usableW)):0;
  return Math.min(h.length-1,Math.max(0,Math.round(ratio*(h.length-1))));
}
function _healthShowCrosshair(idx){
  if(!_healthLayout)return;
  const g=DOM.healthSvg.querySelector('#health-crosshair');
  if(!g)return;
  const{h,x,y,T,H,B,L,W,R,vniMin,vniMax,scale=1}=_healthLayout,p=h[idx];
  if(!p)return;
  const px=x(idx),py=y(Number(p.score)),band=healthBand(p.score),bottomY=H-B;
  // Nhãn hover (thời gian/giá trị) dùng cỡ chữ + khung riêng, nhỏ hơn nhãn trục, để không bị to quá khổ khi khung chart giãn cao.
  const crossFs=Math.max(8,Math.round(8*scale));
  let svg=`<line x1="${px}" x2="${px}" y1="${T}" y2="${bottomY}" stroke="#0f172a" stroke-width="1" stroke-dasharray="3,3" opacity=".55"/>`;
  svg+=`<line x1="${L}" x2="${W-R}" y1="${py}" y2="${py}" stroke="#0f172a" stroke-width="1" stroke-dasharray="3,3" opacity=".35"/>`;
  svg+=`<circle cx="${px}" cy="${py}" r="${(4.5*scale).toFixed(2)}" fill="${band.fill}" stroke="#fff" stroke-width="1.5"/>`;
  // Nhãn thời gian gắn vào trục dưới, ngay dưới đường crosshair dọc
  const dateW=Math.round(70*scale),dateH=Math.round(16*scale);
  const dateX=Math.max(L,Math.min(W-R-dateW,px-dateW/2));
  svg+=`<rect x="${dateX}" y="${bottomY+4}" width="${dateW}" height="${dateH}" rx="4" fill="#0f172a"/><text x="${dateX+dateW/2}" y="${bottomY+4+dateH/2+4}" text-anchor="middle" fill="#fff" font-family="IBM Plex Mono, monospace" font-size="${crossFs}" font-weight="600">${p.date}</text>`;
  // Nhãn giá trị (score) gắn vào trục phải, ngang với đường crosshair ngang
  const valW=Math.round(28*scale),valH=Math.round(16*scale);
  svg+=`<rect x="${W-R+8}" y="${py-valH/2}" width="${valW}" height="${valH}" rx="4" fill="${band.fill}"/><text x="${W-R+8+valW/2}" y="${py+4}" text-anchor="middle" fill="#fff" font-family="IBM Plex Mono, monospace" font-size="${crossFs}" font-weight="700">${Number(p.score).toFixed(1)}</text>`;
  // Nếu đang bật overlay VNINDEX và điểm này có dữ liệu → thêm đường ngang + nhãn trục phải riêng cho VNINDEX
  const vRaw=Number(p.vnindex);
  if(_healthShowVni&&Number.isFinite(vRaw)&&Number.isFinite(vniMax)&&vniMax>vniMin){
    const py2=y(((vRaw-vniMin)/(vniMax-vniMin))*100);
    svg+=`<line x1="${L}" x2="${W-R}" y1="${py2}" y2="${py2}" stroke="#f97316" stroke-width="1" stroke-dasharray="2,2" opacity=".6"/>`;
    svg+=`<circle cx="${px}" cy="${py2}" r="${(4*scale).toFixed(2)}" fill="#f97316" stroke="#fff" stroke-width="1.5"/>`;
  }
  g.style.display='';
  g.innerHTML=svg;
}
function _healthHideCrosshair(){
  const g=DOM.healthSvg&&DOM.healthSvg.querySelector('#health-crosshair');
  if(g)g.style.display='none';
}
function _healthOnMove(evt){
  if(!_healthLayout)return;
  const idx=_healthIdxFromEvent(evt);
  if(idx!=null)_healthShowCrosshair(idx);
}
// Copy ảnh Mrk Health tránh SVG<foreignObject> (Chrome coi canvas là "tainted", chặn xuất ảnh) — rasterize SVG thuần rồi vẽ tay phần điểm số/nhãn bằng fillText.
function _healthWrapText(ctx,text,maxWidth){
  const words=String(text||'').split(/\s+/).filter(Boolean);
  const lines=[];let line='';
  for(const w of words){
    const test=line?line+' '+w:w;
    if(ctx.measureText(test).width>maxWidth&&line){lines.push(line);line=w;}
    else line=test;
  }
  if(line)lines.push(line);
  return lines.length?lines:[''];
}
async function copyHealthImage(btn){
  const svgEl=DOM.healthSvg;
  if(!svgEl)return;
  // Đo trực tiếp vị trí/kích thước thật của 2 khung trên DOM rồi vẽ lại y hệt trên canvas, để ảnh xuất khớp 1:1 với layout thật kể cả khi responsive.
  const layoutEl=svgEl.closest('.health-layout');
  const chartBoxEl=svgEl.closest('.health-chartbox');
  const scoreCardEl=DOM.healthAnalysis?.previousElementSibling; // .health-score-card — đứng ngay trước .health-analysis trong .health-side
  if(!layoutEl||!chartBoxEl||!scoreCardEl)return;
  try{
    const buildBlob=async()=>{
    const layoutRect=layoutEl.getBoundingClientRect();
    const chartRect=chartBoxEl.getBoundingClientRect();
    const cardRect=scoreCardEl.getBoundingClientRect();
    const analysisRect=DOM.healthAnalysis.getBoundingClientRect();
    const relX=r=>Math.round(r.left-layoutRect.left);
    const relY=r=>Math.round(r.top-layoutRect.top);
    const chartX=relX(chartRect),chartY=relY(chartRect);
    const chartW=Math.max(1,Math.round(chartRect.width)),chartH=Math.max(1,Math.round(chartRect.height));
    const cardX=relX(cardRect),cardY=relY(cardRect);
    const cardW=Math.max(1,Math.round(cardRect.width)),cardH=Math.max(1,Math.round(cardRect.height));
    const anaX=relX(analysisRect),anaY=relY(analysisRect);
    const anaW=Math.max(1,Math.round(analysisRect.width)),anaH=Math.max(1,Math.round(analysisRect.height));

    const dpr=window.devicePixelRatio||1;
    const svgClone=svgEl.cloneNode(true);
    svgClone.setAttribute('width',chartW*dpr);
    svgClone.setAttribute('height',chartH*dpr);
    svgClone.setAttribute('xmlns','http://www.w3.org/2000/svg');
    const svgXml=new XMLSerializer().serializeToString(svgClone);
    const chartImg=new Image();
    await new Promise((res,rej)=>{
      chartImg.onload=res;chartImg.onerror=rej;
      chartImg.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(svgXml);
    });

    // Màu lấy từ đúng CSS variable đang dùng thật (--accent/--border/--muted), tránh hardcode lệch nếu theme đổi.
    const cs=getComputedStyle(document.documentElement);
    const cAccent=cs.getPropertyValue('--accent').trim()||'#1a56db';
    const cBorder=cs.getPropertyValue('--border').trim()||'#dde3ee';
    const cMuted=cs.getPropertyValue('--muted').trim()||'#6b7280';
    // health-score tô màu động theo band (đọc từ DOM.healthScore.style.color) khác với health-label dùng màu accent cố định — lấy đúng màu DOM để ảnh copy khớp 100%.
    const cScore=DOM.healthScore?getComputedStyle(DOM.healthScore).color:cAccent;

    // Lấy nội dung khung phân tích trực tiếp từ DOM đang hiển thị (giá trị mới nhất đã render sẵn)
    const scoreText=DOM.healthScore?.textContent||'--';
    const labelText=DOM.healthLabel?.textContent||'--';
    const dateText=DOM.healthDate?.textContent||'';
    const tags=Array.from(DOM.healthTags?.children||[]).map(el=>el.textContent||'');
    const paras=Array.from(DOM.healthAnalysis?.querySelectorAll('p')||[]).map(p=>p.textContent||'');
    const factors=Array.from(DOM.healthAnalysis?.querySelectorAll('li')||[]).map(li=>li.textContent||'');
    const summary=paras[0]||'',conclusion=paras.length>1?paras[paras.length-1]:'';

    const measCanvas=document.createElement('canvas'),mctx=measCanvas.getContext('2d');

    // Đo trước nội dung "Nhận định" theo đúng bề rộng thật của khung phải (anaW) — .health-analysis{padding:18px 20px} nên trừ đúng 20px mỗi bên.
    const anaPadX=20,anaContentW=anaW-2*anaPadX;
    mctx.font='400 15px "IBM Plex Sans",sans-serif';
    const bodyBlocks=[];
    if(summary)bodyBlocks.push(_healthWrapText(mctx,summary,anaContentW));
    mctx.font='400 14.5px "IBM Plex Sans",sans-serif';
    factors.forEach(f=>bodyBlocks.push(_healthWrapText(mctx,'•  '+f,anaContentW)));
    mctx.font='400 15px "IBM Plex Sans",sans-serif';
    if(conclusion)bodyBlocks.push(_healthWrapText(mctx,conclusion,anaContentW));
    const lineH=24,blockGap=8;
    const titleH=15+12; // .health-analysis-title: font-size 15px + margin-bottom 12px
    const analysisLines=bodyBlocks.reduce((n,b)=>n+b.length,0);
    const contentH=bodyBlocks.length?(titleH+analysisLines*lineH+(bodyBlocks.length-1)*blockGap):0;

    // Đo trước layout tag theo đúng bề rộng thật của score-card (cardW) — .health-score-card{padding:16px} nên trừ đúng 16px mỗi bên.
    const cardPadX=16,cardContentW=cardW-2*cardPadX;
    const pillH=24,pillGap=6,pillRowGap=8;
    mctx.font='800 11px "IBM Plex Sans",sans-serif';
    const tagLayout=[];
    if(tags.length){
      let tx=0,trow=0;
      tags.forEach(t=>{
        const tw=mctx.measureText(t).width+16;
        if(tx+tw>cardContentW&&tx>0){tx=0;trow++;}
        tagLayout.push({text:t,x:tx,row:trow,w:tw});
        tx+=tw+pillGap;
      });
    }

    // Kích thước canvas = đúng kích thước thật của .health-layout, cộng lề ngoài khớp .health-body{padding:12px 14px}.
    const outerPadX=14,outerPadY=12;
    const W=Math.round(layoutRect.width),H=Math.round(layoutRect.height);
    const canvasW=W+2*outerPadX,canvasH=H+2*outerPadY;
    const canvas=document.createElement('canvas');
    canvas.width=canvasW*dpr;canvas.height=canvasH*dpr;
    const ctx=canvas.getContext('2d');
    ctx.scale(dpr,dpr);
    ctx.fillStyle='#ffffff';ctx.fillRect(0,0,canvasW,canvasH);
    ctx.textBaseline='alphabetic';
    const ox=outerPadX,oy=outerPadY;
    const roundBox=(x,y,w,h,r,fill,stroke)=>{
      if(fill){ctx.fillStyle=fill;if(ctx.roundRect){ctx.beginPath();ctx.roundRect(x,y,w,h,r);ctx.fill();}else ctx.fillRect(x,y,w,h);}
      if(stroke){ctx.strokeStyle=stroke;ctx.lineWidth=1;if(ctx.roundRect){ctx.beginPath();ctx.roundRect(x+.5,y+.5,w-1,h-1,r);ctx.stroke();}else ctx.strokeRect(x,y,w,h);}
    };

    // ── Cột trái: khung chart (rasterize thẳng từ SVG gốc, viền khớp .health-chartbox) ──
    roundBox(ox+chartX,oy+chartY,chartW,chartH,8,'#ffffff',cBorder);
    ctx.drawImage(chartImg,ox+chartX,oy+chartY,chartW,chartH);
    roundBox(ox+chartX,oy+chartY,chartW,chartH,8,null,cBorder);

    // Checkbox VNINDEX là overlay HTML ngoài SVG, rasterize không chụp được nên phải vẽ tay, vị trí
    // lấy từ getBoundingClientRect() thật (không hard-code %) để tự khớp khi CSS breakpoint đổi.
    const vniToggleRect=DOM.healthVniToggle?DOM.healthVniToggle.getBoundingClientRect():null;
    const vniChecked=!!DOM.healthVniCheckbox?.checked;
    const vniDisabled=!!DOM.healthVniCheckbox?.disabled;
    const vx=vniToggleRect?ox+relX(vniToggleRect):ox+chartX+chartW*0.884;
    const vy=vniToggleRect?oy+relY(vniToggleRect):oy+chartY+6;
    const boxSize=13;
    ctx.fillStyle=vniDisabled?'#f1f5f9':'#ffffff';
    ctx.strokeStyle='#94a3b8';ctx.lineWidth=1;
    if(ctx.roundRect){ctx.beginPath();ctx.roundRect(vx,vy,boxSize,boxSize,3);ctx.fill();ctx.stroke();}
    else{ctx.fillRect(vx,vy,boxSize,boxSize);ctx.strokeRect(vx,vy,boxSize,boxSize);}
    if(vniChecked){
      ctx.strokeStyle=cAccent;ctx.lineWidth=1.6;ctx.lineCap='round';ctx.lineJoin='round';
      ctx.beginPath();
      ctx.moveTo(vx+2.5,vy+7);ctx.lineTo(vx+5.3,vy+9.8);ctx.lineTo(vx+10.5,vy+3.5);
      ctx.stroke();
    }
    const swX=vx+boxSize+5,swY=vy+boxSize/2;
    ctx.strokeStyle='#f97316';ctx.lineWidth=2;ctx.lineCap='round';
    ctx.beginPath();ctx.moveTo(swX,swY);ctx.lineTo(swX+12,swY);ctx.stroke();
    ctx.fillStyle='#334155';
    ctx.font='400 11px "IBM Plex Sans",sans-serif';
    ctx.fillText('VNINDEX',swX+17,vy+boxSize-2);

    // ── Cột phải, khối trên: score-card (label/ngày/điểm + tags) ──
    roundBox(ox+cardX,oy+cardY,cardW,cardH,8,'#fbfcff',cBorder);
    ctx.fillStyle=cAccent;
    ctx.font='800 20px "Barlow Condensed",sans-serif';
    ctx.fillText(labelText.toUpperCase(),ox+cardX+cardPadX,oy+cardY+cardPadX+16);
    ctx.fillStyle=cMuted;
    ctx.font='400 13px "IBM Plex Mono",monospace';
    ctx.fillText(dateText,ox+cardX+cardPadX,oy+cardY+cardPadX+34);
    ctx.fillStyle=cScore;
    ctx.font='800 44px "Barlow Condensed",sans-serif';
    const scoreW=ctx.measureText(scoreText).width;
    ctx.fillText(scoreText,ox+cardX+cardW-cardPadX-scoreW,oy+cardY+cardPadX+34);
    if(tagLayout.length){
      const tagsTop=oy+cardY+cardPadX+50;
      ctx.font='800 11px "IBM Plex Sans",sans-serif';
      tagLayout.forEach(p=>{
        const px=ox+cardX+cardPadX+p.x,py=tagsTop+p.row*(pillH+pillRowGap);
        ctx.fillStyle='#f8fafc';ctx.strokeStyle='#cbd5e1';ctx.lineWidth=1;
        if(ctx.roundRect){ctx.beginPath();ctx.roundRect(px,py,p.w,pillH,4);ctx.fill();ctx.stroke();}
        else{ctx.fillRect(px,py,p.w,pillH);ctx.strokeRect(px,py,p.w,pillH);}
        ctx.fillStyle='#334155';
        ctx.fillText(p.text,px+8,py+16);
      });
    }

    // Khối Nhận định căn giữa theo chiều dọc (flex column, justify-content:center) nên canh giữa nội dung trong anaH thay vì ghim đầu.
    roundBox(ox+anaX,oy+anaY,anaW,anaH,8,'#ffffff',cBorder);
    if(bodyBlocks.length){
      let ly=oy+anaY+Math.max(anaPadX,(anaH-contentH)/2)+titleH-12;
      ctx.fillStyle=cAccent;
      ctx.font='800 15px "Barlow Condensed",sans-serif';
      ctx.fillText('NHẬN ĐỊNH',ox+anaX+anaPadX,ly);
      ly+=12;
      bodyBlocks.forEach((block,bi)=>{
        const isFactor=summary&&bi>=1&&bi<=factors.length&&factors.length>0;
        ctx.font=isFactor?'400 14.5px "IBM Plex Sans",sans-serif':'400 15px "IBM Plex Sans",sans-serif';
        // .health-analysis p{color:#1f2937} vs .health-analysis ul{color:#374151} — dùng đúng màu tương ứng cho từng loại dòng thay vì gộp chung 1 màu như trước.
        ctx.fillStyle=isFactor?'#374151':'#1f2937';
        block.forEach(line=>{ly+=lineH;ctx.fillText(line,ox+anaX+anaPadX,ly);});
        ly+=blockGap;
      });
    }

    const pngBlob=_litePngBlobFromDataUrl(canvas.toDataURL('image/png'));
    return pngBlob;
    };
    await _liteCopyOrDownloadPng(btn,buildBlob,`mrk_health_${_sym||''}.png`,'Mrk Health');
  }catch(e){console.error('copyHealthImage lỗi:',e);_liteCopyFeedback(btn,'failed');}
}
DOM.healthCopyBtn?.addEventListener('click',e=>{
  e.preventDefault();
  e.stopPropagation();
  copyHealthImage(e.currentTarget);
});
DOM.healthSvg.addEventListener('mousemove',_healthOnMove);
DOM.healthSvg.addEventListener('mouseleave',_healthHideCrosshair);
DOM.healthSvg.addEventListener('touchmove',_healthOnMove,{passive:true});
DOM.healthSvg.addEventListener('touchend',_healthHideCrosshair);
if(DOM.healthVniCheckbox){
  DOM.healthVniCheckbox.addEventListener('change',()=>{
    _healthShowVni=!!DOM.healthVniCheckbox.checked;
    _healthHideCrosshair();
    _healthRenderWindow();
  });
}
DOM.healthPeriodTabs?.addEventListener('click',e=>{
  const btn=e.target.closest('.health-period-tab');
  if(btn)setHealthPeriod(Number(btn.dataset.days));
});
// viewBox tính theo kích thước khung thật nên cần vẽ lại khi resize; debounce nhẹ để không vẽ liên tục lúc đang kéo.
let _healthRO = new ResizeObserver(()=>{
  if(_healthFullHistory.length) requestAnimationFrame(_healthRenderWindow);
});
if(DOM.healthSvg) _healthRO.observe(DOM.healthSvg);
function renderHealth(data){
  const d=data||{};
  if(!d.ok){
    DOM.healthScore.textContent='--';
    DOM.healthLabel.textContent='--';
    DOM.healthDate.textContent='--';
    DOM.healthTags.innerHTML='';
    DOM.healthAnalysis.innerHTML='<div class="health-analysis-title">Nhận định</div><div class="health-empty">'+healthEsc(d.message||'Chưa có dữ liệu Mrk Health')+'</div>';
    renderHealthChart([]);
    return;
  }
  const score=Number(d.score),localBand=healthBand(score),band=d.band||localBand,delta=Number(d.delta||0);
  if(DOM.healthVniCheckbox){
    DOM.healthVniCheckbox.disabled=!d.vnindex_available;
    if(!d.vnindex_available&&DOM.healthVniCheckbox.checked){
      DOM.healthVniCheckbox.checked=false;
      _healthShowVni=false;
    }
  }
  DOM.healthScore.textContent=Number.isFinite(score)?score.toFixed(1):'--';
  DOM.healthScore.style.color=localBand.fill;
  DOM.healthLabel.textContent=band.label||localBand.label;
  DOM.healthDate.textContent=`Phiên ${d.as_of||'--'} • ${delta>=0?'+':''}${delta.toFixed(1)} điểm`;
  DOM.healthTags.innerHTML=(d.tags||[]).map(t=>`<span class="health-tag">${healthEsc(t)}</span>`).join('');
  const a=d.analysis||{};
  DOM.healthAnalysis.innerHTML=`<div class="health-analysis-title">Nhận định</div><p>${healthEsc(a.summary||'')}</p><ul>${(a.factors||[]).map(x=>`<li>${healthEsc(x)}</li>`).join('')}</ul><p>${healthEsc(a.conclusion||'')}</p>`;
  renderHealthChart(d.history||[]);
}
// Khi /api/market_health trả ok:false hoặc pending_refresh:true (đang build cache), tự thử lại nhanh hơn HEALTH_TTL cho tới khi có dữ liệu mới, tránh phải F5 trang.
const HEALTH_RETRY_MS=20000;
let _healthRetryTimer=null;
async function fetchHealth(){
  try{
    const j=await fetch('/api/market_health').then(r=>r.json());
    renderHealth(j);
    if(_healthRetryTimer){clearTimeout(_healthRetryTimer);_healthRetryTimer=null;}
    if(j.ok&&!j.pending_refresh){
      // Không gọi pbarHealth nữa
    }else{
      _healthRetryTimer=setTimeout(fetchHealth,HEALTH_RETRY_MS);
    }
  }catch(e){
    console.error('fetchHealth:',e);
    renderHealth({ok:false,message:'Không tải được dữ liệu Mrk Health'});
    if(_healthRetryTimer)clearTimeout(_healthRetryTimer);
    _healthRetryTimer=setTimeout(fetchHealth,HEALTH_RETRY_MS);
  }
}
// =============================================================================
// TREEMAP RENDER
// =============================================================================
const TREEMAP_SECTORS=[];
HMAP_COLS.forEach(col=>col.groups.forEach(g=>{if(g.name!=='VN30')TREEMAP_SECTORS.push(g);}));
const TREEMAP_SVG_NS='http://www.w3.org/2000/svg';
const TREEMAP_MIN_WEIGHT=10000000;

function _svgEl(tag,attrs={},text=''){
  const el=document.createElementNS(TREEMAP_SVG_NS,tag);
  Object.entries(attrs).forEach(([k,v])=>el.setAttribute(k,String(v)));
  if(text)el.textContent=text;
  return el;
}

function treemapWeight(entry){
  if(!entry||typeof entry!=='object')return 0;
  const totalValue=Number(entry.total_value);
  return Number.isFinite(totalValue)&&totalValue>0?totalValue:0;
}

function treemapDataset(data){
  return TREEMAP_SECTORS.map(g=>{
    const stocks=g.syms.map(sym=>{
      const entry=data[sym],weight=treemapWeight(entry);
      return{sym,pct:Number(entry?.pct),weight};
    }).filter(x=>x.weight>TREEMAP_MIN_WEIGHT).sort((a,b)=>b.weight-a.weight);
    return{name:g.name,stocks,weight:stocks.reduce((s,x)=>s+x.weight,0)};
  }).filter(sec=>sec.weight>0).sort((a,b)=>b.weight-a.weight);
}
// Squarified treemap (Bruls et al.) — items cần field .weight>0, out nhận {item,x,y,w,h}.
function tmSquarify(items,x,y,w,h,out){
  if(!items.length)return;
  if(items.length===1){out.push({item:items[0],x,y,w,h});return;}
  const total=items.reduce((s,it)=>s+it.weight,0);
  const vertical=w>=h;
  const worstOf=(row,rowLen)=>row.reduce((wo,it)=>{
    const area=it.weight/total*w*h;
    const s=Math.max(rowLen,area/rowLen),r=Math.min(rowLen,area/rowLen);
    return Math.max(wo,s/r);
  },0);
  let sum=0,row=[],i=0;
  while(i<items.length){
    row.push(items[i]);sum+=items[i].weight;
    const rowLen=sum/total*(vertical?w:h);
    const worst=worstOf(row,rowLen);
    if(i+1<items.length){
      const next=[...row,items[i+1]],sum2=sum+items[i+1].weight;
      const rowLen2=sum2/total*(vertical?w:h);
      if(worstOf(next,rowLen2)<=worst){i++;continue;}
    }
    break;
  }
  const rowSum=row.reduce((s,it)=>s+it.weight,0);
  const rowThick=rowSum/total*(vertical?w:h);
  let pos=vertical?y:x;
  row.forEach(it=>{
    const len=it.weight/rowSum*(vertical?h:w);
    if(vertical)out.push({item:it,x,y:pos,w:rowThick,h:len});
    else out.push({item:it,x:pos,y,w:len,h:rowThick});
    pos+=len;
  });
  const rest=items.slice(row.length);
  if(vertical)tmSquarify(rest,x+rowThick,y,w-rowThick,h,out);
  else tmSquarify(rest,x,y+rowThick,w,h-rowThick,out);
}
// Định dạng tên ngành dùng cho Treemap (chỉ viết hoa chữ cái đầu, VD "NGÂN HÀNG" -> "Ngân hàng").
function sectorLabel(name){
  return name?name.charAt(0)+name.slice(1).toLowerCase():name;
}
let _lastTreemapRenderTime=0;
function renderTreemap(data){
  _lastTreemapRenderTime=Date.now();
  const svg=DOM.treemapSvg;if(!svg)return;
  svg.innerHTML='';
  const sectors=treemapDataset(data||{});
  if(!sectors.length){
    const fo=_svgEl('foreignObject',{x:0,y:0,width:1600,height:900});
    const div=document.createElement('div');
    div.className='treemap-empty';div.textContent='Chưa có dữ liệu heatmap để dựng Treemap';
    fo.appendChild(div);svg.appendChild(fo);return;
  }
  const W=1600,H=900,GAP=4;
  const secLayout=[];tmSquarify(sectors,0,0,W,H,secLayout);
  secLayout.forEach(sec=>{
    const sx=sec.x+GAP/2,sy=sec.y+GAP/2,sw=Math.max(0,sec.w-GAP),sh=Math.max(0,sec.h-GAP);
    // Nền chung (header+vùng ô mã) 1 màu xám-xanh nhạt, gộp 1 rect vừa tô nền vừa vẽ viền để giảm số node SVG.
    svg.appendChild(_svgEl('rect',{x:sx,y:sy,width:sw,height:sh,rx:10,ry:10,fill:'#f4f6f9',stroke:'#d8d6cc','stroke-width':1}));
    const headerH=(sw>40&&sh>18)?22:0;
    if(headerH){
      // Đường kẻ phân cách header/vùng ô mã thay cho rect nền riêng (2 vùng đã đồng màu).
      svg.appendChild(_svgEl('line',{x1:sx,y1:sy+headerH,x2:sx+sw,y2:sy+headerH,stroke:'#e4e8ec','stroke-width':1}));
      // Cắt tên ngành + thêm "…" nếu không đủ chỗ, tránh tràn (~7.3px/ký tự, font-size 12 monospace).
      const label=sectorLabel(sec.item.name);
      const maxChars=Math.max(3,Math.floor((sw-12)/7.3));
      const shown=label.length>maxChars?label.slice(0,Math.max(1,maxChars-1))+'…':label;
      svg.appendChild(_svgEl('text',{x:sx+6,y:sy+15,'font-family':'IBM Plex Mono, monospace','font-size':12,'font-weight':700,fill:'#1f2937'},shown));
    }
    const stockLayout=[];
    tmSquarify(sec.item.stocks,sx+2,sy+headerH,Math.max(0,sw-4),Math.max(0,sh-headerH-2),stockLayout);
    stockLayout.forEach(cell=>{
      const pct=Number.isFinite(cell.item.pct)?cell.item.pct:0;
      const{bg,fg}=treemapCellStyle(pct);
      const cx=cell.x,cy=cell.y,cw=Math.max(0,cell.w-2),ch=Math.max(0,cell.h-2);
      if(cw<=0||ch<=0)return;
      const grp=_svgEl('g',{'data-sym':cell.item.sym,style:'cursor:pointer'});
      grp.appendChild(_svgEl('rect',{x:cx,y:cy,width:cw,height:ch,rx:4,ry:4,fill:bg}));
      if(cw>36&&ch>16){
        const fs=Math.min(26,Math.max(10,Math.min(cw/4.5,ch/3)));
        const fs2=Math.max(11,fs*0.62);
        grp.appendChild(_svgEl('text',{x:cx+cw/2,y:cy+ch/2-fs*0.25,'text-anchor':'middle','font-family':'IBM Plex Mono, monospace','font-size':fs.toFixed(0),'font-weight':700,fill:fg},cell.item.sym));
        if(ch>28){
          const sign=pct>=0?'+':'';
          grp.appendChild(_svgEl('text',{x:cx+cw/2,y:cy+ch/2+fs*0.62+4,'text-anchor':'middle','font-family':'IBM Plex Mono, monospace','font-size':fs2.toFixed(0),fill:fg},`${sign}${pct.toFixed(2)}%`));
        }
      }
      svg.appendChild(grp);
    });
  });
}
DOM.treemapSvg.addEventListener('click',e=>{
  const node=e.target.closest('[data-sym]');if(!node)return;
  _hmapDesktopClick(node.dataset.sym); // đồng bộ mobile/desktop — xem ghi chú tại hmapGrid ở trên
});
DOM.treemapSvg.addEventListener('dblclick',e=>{
  // Đồng bộ mobile/desktop — xem ghi chú tại hmapGrid ở trên.
  const node=e.target.closest('[data-sym]');if(!node)return;
  if(_hmapClickTimer)clearTimeout(_hmapClickTimer);
  const sym=node.dataset.sym;
  openChart(sym);
});
// Copy ảnh Treemap chỉ cần rasterize thẳng #treemap-svg (SVG thuần), không cần vẽ tay thêm phần nào.
async function copyTreemapImage(btn){
  const svgEl=DOM.treemapSvg;
  if(!svgEl)return;
  try{
    const buildBlob=async()=>{
    const wrapRect=DOM.treemapWrap.getBoundingClientRect();
    const W=Math.max(1,Math.round(wrapRect.width)),H=Math.max(1,Math.round(wrapRect.height));
    const dpr=window.devicePixelRatio||1;
    const svgClone=svgEl.cloneNode(true);
    svgClone.setAttribute('width',W*dpr);
    svgClone.setAttribute('height',H*dpr);
    svgClone.setAttribute('xmlns','http://www.w3.org/2000/svg');
    const svgXml=new XMLSerializer().serializeToString(svgClone);
    const img=new Image();
    await new Promise((res,rej)=>{
      img.onload=res;img.onerror=rej;
      img.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(svgXml);
    });
    const canvas=document.createElement('canvas');
    canvas.width=W*dpr;canvas.height=H*dpr;
    const ctx=canvas.getContext('2d');
    ctx.fillStyle='#ffffff';ctx.fillRect(0,0,canvas.width,canvas.height);
    ctx.drawImage(img,0,0,canvas.width,canvas.height);
    return _litePngBlobFromDataUrl(canvas.toDataURL('image/png'));
    };
    await _liteCopyOrDownloadPng(btn,buildBlob,'treemap.png','Treemap');
  }catch(e){console.error('copyTreemapImage lỗi:',e);_liteCopyFeedback(btn,'failed');}
}
DOM.treemapCopyBtn?.addEventListener('click',e=>{
  e.preventDefault();
  e.stopPropagation();
  copyTreemapImage(e.currentTarget);
});
// MARKET: Định giá thị trường (P/E, P/B) & Phân bổ (MA50/MA200) tải lười khi mở tab Mrk Health lần đầu, tự làm mới định kỳ theo mkt_valuation_chart.
const MKT_AUTO_REFRESH_MS=2*60*1000;
const mktValuationState={metric:'pe',period:365,rows:[]};
const mktAllocationState={period:365,rows:[]};
let _mktLoaded=false,_mktRefreshTimer=null,_mktResizeTimer=null;
const mktTooltip=document.createElement('div');
mktTooltip.className='mkt-tooltip';
mktTooltip.id='mkt-tooltip';
document.body.appendChild(mktTooltip);

function mktFmt(value,digits=2){
  if(!Number.isFinite(Number(value)))return'--';
  return Number(value).toLocaleString('en-US',{minimumFractionDigits:digits,maximumFractionDigits:digits});
}
function mktFmtSigned(value,digits=2){
  if(!Number.isFinite(Number(value)))return'--';
  const n=Number(value);
  return `${n>0?'+':''}${mktFmt(n,digits)}`;
}
function mktDayMonth(value){const d=new Date(value+'T00:00:00');return `${String(d.getDate()).padStart(2,'0')}/${String(d.getMonth()+1).padStart(2,'0')}`;}
function mktYmd(date){return date.toISOString().slice(0,10);}
function mktLabelDate(value){const d=new Date(value+'T00:00:00');return `${String(d.getMonth()+1).padStart(2,'0')}/${d.getFullYear()}`;}
function mktFullDate(value){const d=new Date(value+'T00:00:00');return `${String(d.getDate()).padStart(2,'0')}/${String(d.getMonth()+1).padStart(2,'0')}/${d.getFullYear()}`;}
function mktNiceTicks(min,max,count=4){if(min===max)return[min];const step=(max-min)/(count-1);return Array.from({length:count},(_,idx)=>min+idx*step);}
function mktPickXTicks(rows,count=5){if(rows.length<=count)return rows;return Array.from({length:count},(_,idx)=>rows[Math.round(idx*(rows.length-1)/(count-1))]);}
function mktPeriodStart(days){const start=new Date();start.setDate(start.getDate()-days);return mktYmd(start);}
function mktToPath(points){return points.map(([x,y],idx)=>`${idx?'L':'M'}${x.toFixed(2)},${y.toFixed(2)}`).join(' ');}

async function mktLoadJson(url){
  const res=await fetch(url);
  if(!res.ok)throw new Error(`HTTP ${res.status}`);
  const data=await res.json();
  if(!data.ok)throw new Error(data.message||'Không lấy được dữ liệu');
  return data;
}
function mktShowError(statusId,errorId,err){
  $(statusId).textContent='Không tải được dữ liệu';
  const box=$(errorId);
  box.style.display='block';
  box.textContent=`Lỗi: ${err.message}`;
}

async function loadMktValuation(){
  $('mkt-valuation-status').textContent='Đang tải...';
  $('mkt-valuation-error').style.display='none';
  try{
    const url=`/api/market_valuation?metric=${mktValuationState.metric}&from=${mktPeriodStart(mktValuationState.period)}`;
    const data=await mktLoadJson(url);
    mktValuationState.rows=data.rows;
    $('mkt-valuation-status').textContent=`${mktFullDate(data.from)} - ${mktFullDate(data.to)}`;
    renderMktValuation();
  }catch(e){mktShowError('mkt-valuation-status','mkt-valuation-error',e);}
}
async function loadMktAllocation(){
  $('mkt-allocation-status').textContent='Đang tải...';
  $('mkt-allocation-error').style.display='none';
  try{
    const url=`/api/market_allocation?from=${mktPeriodStart(mktAllocationState.period)}`;
    const data=await mktLoadJson(url);
    mktAllocationState.rows=data.rows;
    $('mkt-allocation-status').textContent=`${mktFullDate(data.from)} - ${mktFullDate(data.to)}`;
    renderMktAllocation();
  }catch(e){mktShowError('mkt-allocation-status','mkt-allocation-error',e);}
}

// Khối ngoại & Tự doanh: 2 bar chart theo phiên, luôn hiện đủ dữ liệu gần nhất trả về (không có bộ lọc kỳ thời gian).
const mktForeignState={rows:[]};
const mktProprietaryState={rows:[]};

async function loadMktForeignFlow(){
  $('mkt-foreign-status').textContent='Đang tải...';
  $('mkt-foreign-error').style.display='none';
  try{
    const data=await mktLoadJson('/api/foreign_flow');
    mktForeignState.rows=data.rows||[];
    $('mkt-foreign-status').textContent=mktForeignState.rows.length?`${mktFullDate(data.from)} - ${mktFullDate(data.to)}`:'--';
    renderMktForeignFlow();
  }catch(e){mktShowError('mkt-foreign-status','mkt-foreign-error',e);}
}
// MARKET LIQUIDITY & IMPACT
function drawMktLiq(liqRes) {
  const svg = $('mkt-liq-svg');
  const W = 400, H = 270;
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.setAttribute('preserveAspectRatio', 'none');
  let maxVal = 0;
  liqRes.forEach(d => {
    if (d.gtgD1 > maxVal) maxVal = d.gtgD1;
    if (d.gtgD2 > maxVal) maxVal = d.gtgD2;
  });
  maxVal = maxVal * 1.05 || 1;
  const padL = 0, padB = 25, padT = 22, padR = 0;
  const chartW = W - padL - padR, chartH = H - padB - padT;
  const getX = (i) => padL + (i / (liqRes.length - 1)) * chartW;
  const getY = (val) => padT + chartH - (val / maxVal) * chartH;
  let cutoff = 0;
  for (let i = liqRes.length - 1; i >= 0; i--) { if (liqRes[i].gtgD1 > 0) { cutoff = i; break; } }
  let p1 = '', p2 = '', a1 = '', a2 = '', lastX1 = padL, lastX2 = padL;
  liqRes.forEach((d, i) => {
    const x = getX(i), y1 = getY(d.gtgD1), y2 = getY(d.gtgD2);
    if (i === 0) {
      p1 += `M${x},${y1}`; p2 += `M${x},${y2}`;
      a1 += `M${x},${padT+chartH} L${x},${y1}`;
      a2 += `M${x},${padT+chartH} L${x},${y2}`;
    } else {
      if (i <= cutoff) { p1 += ` L${x},${y1}`; a1 += ` L${x},${y1}`; lastX1 = x; }
      p2 += ` L${x},${y2}`; a2 += ` L${x},${y2}`; lastX2 = x;
    }
  });
  a1 += ` L${lastX1},${padT+chartH} Z`; a2 += ` L${lastX2},${padT+chartH} Z`;
  svg.innerHTML = `
    <defs>
      <linearGradient id="fillD1" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#f59b00" stop-opacity="0.7"/>
        <stop offset="100%" stop-color="#f59b00" stop-opacity="0.2"/>
      </linearGradient>
      <linearGradient id="fillD2" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#4a75f0" stop-opacity="0.2"/>
        <stop offset="100%" stop-color="#4a75f0" stop-opacity="0.05"/>
      </linearGradient>
    </defs>
    <path d="${a2}" fill="url(#fillD2)" />
    <path d="${p2}" fill="none" stroke="#4a75f0" stroke-width="1.5" />
    <path d="${a1}" fill="url(#fillD1)" />
    <path d="${p1}" fill="none" stroke="#f59b00" stroke-width="2" />
  `;
}
function drawIndexChart(data, idKey){
  if(!data||!data.closes||!data.closes.length)return'';
  const W=200,H=75, prices=data.closes, vols=data.vols;
  const maxV=Math.max(...vols)||1, minP=Math.min(...prices), maxP=Math.max(...prices);
  const pScale=(maxP-minP)||1, minPView=minP-pScale*0.2, pViewScale=pScale*1.4;
  const refPrice=data.ref;
  const getX=(i)=>(i/(prices.length-1))*W, getY=(p)=>H-((p-minPView)/pViewScale)*H, getVolY=(v)=>H-(v/maxV)*(H*0.45);
  const refY=Math.floor(getY(refPrice))+0.5, refLine=`<line x1="0" y1="${refY}" x2="${W}" y2="${refY}" stroke="#fbbf24" stroke-width="1" stroke-dasharray="3,3" shape-rendering="crispEdges" />`;
  let vPath=`M0,${H}`; vols.forEach((v,i)=>vPath+=` L${getX(i)},${getVolY(v)}`); vPath+=` L${W},${H} Z`;
  let pPath=''; prices.forEach((p,i)=>pPath+=(i===0?'M':' L')+`${getX(i)},${getY(p)}`);
  let pct = Math.max(0, Math.min(100, (refY / H) * 100));
  const defs = `<defs><linearGradient id="grad-${idKey}" x1="0" y1="0" x2="0" y2="1"><stop offset="${pct}%" stop-color="#0e9f6e"/><stop offset="${pct}%" stop-color="#e02424"/></linearGradient></defs>`;
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${defs}<path d="${vPath}" fill="#7cb5ec" opacity="0.4"/>${refLine}<path d="${pPath}" fill="none" stroke="url(#grad-${idKey})" stroke-width="1.2"/></svg>`;
}
const _IC_GOLD='<svg width="20" height="15" viewBox="0 0 24 16"><path d="M4 14L1 4H19L22 14Z" fill="#d97706"/><path d="M1 4L5 1H23L19 4Z" fill="#fde68a"/><path d="M19 4L23 1L22 14Z" fill="#b45309" opacity=".6"/></svg>';
const _IC_BTC='<svg width="16" height="16" viewBox="0 0 24 24"><circle cx="12" cy="12" r="11" fill="#f7931a"/><path d="M15.4 10.4c.2-1.3-.8-2-2.2-2.4l.4-1.8-1.1-.3-.4 1.7c-.3-.1-.6-.1-.9-.2l.4-1.7-1.1-.3-.4 1.8c-.3-.1-.5-.1-.7-.2l-1.5-.4-.3 1.2s.8.2.8.2c.4.1.5.4.5.6l-.5 2.1c0 0 .1 0 .2.1l-.2-.1-.7 3c-.1.2-.2.5-.6.4 0 0-.8-.2-.8-.2l-.6 1.3 1.4.3c.3.1.5.2.8.2l-.4 1.8 1.1.3.4-1.7c.3.1.6.1.9.2l-.4 1.7 1.1.3.4-1.8c1.8.3 3.1.2 3.7-1.4.5-1.3 0-2-1-2.5.7-.2 1.2-.8 1.3-1.8zm-2.4 3.7c-.3 1.3-2.5.6-3.2.4l.6-2.3c.7.2 2.9.5 2.6 1.9zm.3-3.7c-.3 1.1-2.1.6-2.7.4l.5-2.1c.6.1 2.5.4 2.2 1.7z" fill="#fff"/></svg>';
function renderIndices(res){
  const grid=$('indices-grid'), panel=grid?.closest('.indices-panel'); if(!grid||!res||!res.value){if(panel)panel.style.display='none';return;}
  window._lastIdxRes=res;
  const maps=[{n:'VNINDEX',k:'VNINDEX'},{n:'VN30',k:'VN30'},{n:'HNX',k:'HNX'},{n:'UPCOM',k:'UPCOM'}];
  const html=maps.map(m=>{
    const data=res.value[m.k]; if(!data||!data.closes||!data.closes.length)return'';
    const score=data.score, ref=data.ref, change=score-ref, pct=(change/ref)*100, sign=change>0?'+':'', color=change>0?'#0e9f6e':(change<0?'#e02424':'#e1b12c');
    const isClk = true;
    const cStr = isClk ? 'cursor:pointer' : '';
    const oClk = isClk ? `onclick="_hmapDesktopClick('${m.k}')"` : '';
    const oDbl = isClk ? `ondblclick="if(_hmapClickTimer)clearTimeout(_hmapClickTimer);_jumpLiteChart('${m.k}');openChart('${m.k}')"` : '';
    return `<div class="index-card" style="${cStr}" ${oClk} ${oDbl}><div class="idx-row"><span class="idx-name">${m.n}</span><span class="idx-val">${(data.totalValue||0).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2})}&nbsp;T</span></div><div class="idx-row" style="margin-top:2px"><span class="idx-score" style="color:${color}">${score.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2})}</span><span class="idx-change" style="color:${color}">${sign}${change.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2})} (${sign}${pct.toFixed(2)}%)</span></div><div class="idx-chart-box">${drawIndexChart(data, m.k)}</div></div>`;
  }).join('');
  const _gRow=([k,s,ic])=>{const it=(window._lastHmapData||{})[k]||{},p=it.pct,c=p>0?'#0e9f6e':p<0?'#e02424':'#d97706',pr=it.price!=null?Number(it.price).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}):'--',pct=p!=null?(p>0?'+':'')+Number(p).toFixed(2)+'%':'--';return `<div class="idx-grow" onclick="_hmapDesktopClick('${k}')" ondblclick="if(_hmapClickTimer)clearTimeout(_hmapClickTimer);_jumpLiteChart('${k}');openChart('${k}')"><span style="display:flex;align-items:center;justify-content:center;height:18px;line-height:1">${ic}</span><span style="font-weight:700">${s}</span><span style="text-align:center;font-weight:600">${pr}</span><span style="text-align:right;font-weight:700;color:${c}">${pct}</span></div>`;};
  const gCard=res.value?.VNINDEX?.closes?.length?[[['GOLD','GOLD',_IC_GOLD],['BTC','BTC',_IC_BTC],['DJI','DJI','🇺🇸']],[['DXY','DXY','💵'],['WTI','WTI','🛢️'],['BRENT','BRENT','<svg width="14" height="16" viewBox="0 0 24 26"><path d="M12 2C12 2 4 11.5 4 16.5a8 8 0 0 0 16 0C20 11.5 12 2 12 2z" fill="#1e293b"/></svg>']]].map(grp=>`<div class="index-card"><div class="idx-row"><span class="idx-name">QUỐC TẾ</span></div><div style="display:grid;grid-template-rows:repeat(3,1fr);align-items:center;flex:1;font-size:11px;margin-top:5px">${grp.map(_gRow).join('')}</div></div>`).join(''):'';
  grid.innerHTML=html+gCard;
  if(panel)panel.style.display=(res.value?.VNINDEX?.closes?.length)?'':'none';
}
async function loadMktLiquidityImpact() {
  try {
    const [liqRes, impRes, idxRes] = await Promise.all([
      fetch('/api/market_liquidity').then(r => r.json()),
      fetch('/api/market_impact').then(r => r.json()),
      fetch('/api/market_indices').then(r => r.json())
    ]);
    if(idxRes && idxRes.value) renderIndices(idxRes);
    // 1. Vẽ Thanh Khoản
    if (liqRes && liqRes.length > 0) {
      drawMktLiq(liqRes);
      $('mkt-liq-status').textContent = '';
    }
    
    // 2. Vẽ Tác Động (Column Chart) - Không số, margin thoáng
    if (impRes && impRes.data) {
      const container = $('mkt-imp-container');
      const uniqueData = [];
      const seen = new Set();
      impRes.data.forEach(d => {
        if (!seen.has(d.symbol)) {
          seen.add(d.symbol);
          uniqueData.push(d);
        }
      });
      uniqueData.sort((a, b) => b.score - a.score);
      
      let maxPos = 0, minNeg = 0;
      uniqueData.forEach(d => {
        if (d.score > maxPos) maxPos = d.score;
        if (d.score < minNeg) minNeg = d.score;
      });
      maxPos = maxPos * 1.1 || 1;
      minNeg = minNeg * 1.1 || -1;
      const SCALE = 0.65;
      const scaledMax = maxPos * SCALE;
      const scaledMin = minNeg * SCALE;
      const topPad = (1 - SCALE) / 2 * 100;  // equal padding top & bottom
      const zeroTopPct = topPad + (scaledMax / (scaledMax - scaledMin)) * SCALE * 100;
      
      let barHtml = `<div class="mkt-col-wrap">`;
      barHtml += `<div class="mkt-zero-line" style="top: ${zeroTopPct}%"></div>`;
      let lblHtml = `<div class="mkt-labels-wrap">`;
      
      uniqueData.forEach(d => {
        const isUp = d.score >= 0;
        const hPct = (Math.abs(d.score) / (maxPos - minNeg)) * SCALE * 100;
        
        let barStyle = isUp 
          ? `bottom: ${100 - zeroTopPct}%; height: ${hPct}%; background: #27a892;` 
          : `top: ${zeroTopPct}%; height: ${hPct}%; background: #e64b4b;`;
          
        barHtml += `<div class="mkt-col-item" style="cursor:pointer" onclick="_hmapDesktopClick('${d.symbol}')" ondblclick="if(_hmapClickTimer)clearTimeout(_hmapClickTimer);_jumpLiteChart('${d.symbol}');openChart('${d.symbol}')"><div class="mkt-col-bar" style="${barStyle}"></div></div>`;
        lblHtml += `<div class="mkt-lbl-item" style="cursor:pointer" onclick="_hmapDesktopClick('${d.symbol}')" ondblclick="if(_hmapClickTimer)clearTimeout(_hmapClickTimer);_jumpLiteChart('${d.symbol}');openChart('${d.symbol}')">${d.symbol}</div>`;
      });
      barHtml += `</div>`;
      lblHtml += `</div>`;
      
      container.innerHTML = barHtml + lblHtml;
      $('mkt-imp-status').textContent = '';
    }
  } catch(e) {
    if($('mkt-liq-status')) $('mkt-liq-status').textContent = 'Lỗi';
    if($('mkt-imp-status')) $('mkt-imp-status').textContent = 'Lỗi';
  }
}

async function loadMktProprietaryFlow(){
  $('mkt-proprietary-status').textContent='Đang tải...';
  $('mkt-proprietary-error').style.display='none';
  try{
    const data=await mktLoadJson('/api/proprietary_flow');
    mktProprietaryState.rows=data.rows||[];
    $('mkt-proprietary-status').textContent=mktProprietaryState.rows.length?`${mktFullDate(data.from)} - ${mktFullDate(data.to)}`:'--';
    renderMktProprietaryFlow();
  }catch(e){mktShowError('mkt-proprietary-status','mkt-proprietary-error',e);}
}

function renderMktFlowPanel(prefix,rows,label){
  renderMktFlowChart(`mkt-${prefix}-svg`,rows,row=>`<strong>${mktFullDate(row.date)}</strong><div>${label} mua ròng: ${mktFmt(row.netValueBn,2)} tỷ</div>`);
}
function renderMktForeignFlow(){renderMktFlowPanel('foreign',mktForeignState.rows||[],'NN');}
function renderMktProprietaryFlow(){renderMktFlowPanel('proprietary',mktProprietaryState.rows||[],'Tự doanh');}

function renderMktFlowChart(svgId,rows,tooltipBuilder){
  const svg=$(svgId);
  svg.innerHTML='';
  if(!rows.length)return;
  const rect=svg.getBoundingClientRect();
  const width=Math.max(320,rect.width||640);
  const height=Math.max(200,rect.height||270);
  svg.setAttribute('viewBox',`0 0 ${width} ${height}`);
  const margin={top:16,right:56,bottom:30,left:52};
  const innerW=width-margin.left-margin.right;
  const innerH=height-margin.top-margin.bottom;
  const vals=rows.map(r=>r.netValueBn);
  const rawMin=Math.min(0,...vals),rawMax=Math.max(0,...vals);
  const pad=(rawMax-rawMin)*0.14||1;
  const yMin=rawMin-pad,yMax=rawMax+pad;
  // Khoảng trắng phải 5% đồng bộ renderMktChart để bar cuối thẳng hàng với điểm giá trị cuối khung Định giá/Phân bổ.
  const rightPadRatio=0.05;
  const barAreaW=innerW/(1+rightPadRatio);
  const step=barAreaW/rows.length;
  const barW=Math.max(3,Math.min(40,step*0.56));
  const sy=v=>margin.top+(1-((v-yMin)/(yMax-yMin||1)))*innerH;
  const zeroY=sy(0);
  function add(tag,attrs,text){
    const el=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const[key,value]of Object.entries(attrs))el.setAttribute(key,value);
    if(text!==undefined)el.textContent=text;
    svg.appendChild(el);
    return el;
  }
  // Tick grid luôn qua đúng 0 và cách đều 2 phía, tránh mktNiceTicks() sinh tick sát 0 gây nhìn nhầm 2 đường trùng.
  const flowStepUnit=Math.max(Math.abs(yMax),Math.abs(yMin),1e-9)/3;
  const flowGridTicks=[0];
  for(let t=flowStepUnit;t<=yMax+1e-9;t+=flowStepUnit)flowGridTicks.push(t);
  for(let t=-flowStepUnit;t>=yMin-1e-9;t-=flowStepUnit)flowGridTicks.push(t);
  for(const tick of flowGridTicks){
    const y=sy(tick);
    add('line',{x1:margin.left,x2:width-margin.right,y1:y,y2:y,class:'mkt-grid-line'});
  }
  const tickDates=new Set(mktPickXTicks(rows,Math.min(6,rows.length)).map(r=>r.date));
  rows.forEach((row,idx)=>{
    const x=margin.left+idx*step+step/2,y=sy(Math.max(0,row.netValueBn)),h=Math.max(2,Math.abs(sy(row.netValueBn)-zeroY));
    add('rect',{
      x:x-barW/2,
      y:row.netValueBn>=0?y:zeroY,
      width:barW,height:h,rx:2.5,
      class:row.netValueBn>=0?'mkt-bar-positive':'mkt-bar-negative',
    });
    if(tickDates.has(row.date)){
      add('text',{x,y:height-10,'text-anchor':'middle',class:'mkt-x-label'},mktDayMonth(row.date));
    }
  });
  const last=rows[rows.length-1];
  const lastX=margin.left+(rows.length-1)*step+step/2;
  const lastY=sy(last.netValueBn);
  add('text',{
    x:Math.min(width-margin.right,lastX+barW/2+7),
    y:lastY+(last.netValueBn>=0?-5:14),
    'text-anchor':'start',
    fill:last.netValueBn>=0?'var(--green)':'var(--red)',
    'font-size':11,'font-weight':800,
  },`${mktFmtSigned(last.netValueBn,1)} tỷ`);
  const guide=add('line',{y1:margin.top,y2:height-margin.bottom,stroke:'#9aa3b2','stroke-width':1,'stroke-dasharray':'3 4',opacity:0});
  const hit=add('rect',{x:margin.left,y:margin.top,width:innerW,height:innerH,fill:'transparent'});
  hit.addEventListener('mousemove',event=>{
    const box=svg.getBoundingClientRect(),curX=Math.max(margin.left,Math.min(width-margin.right,(event.clientX-box.left)*(width/box.width)));
    const idx=Math.max(0,Math.min(rows.length-1,Math.floor((curX-margin.left)/step))),row=rows[idx];
    guide.setAttribute('x1',curX);guide.setAttribute('x2',curX);guide.setAttribute('opacity','1');
    mktTooltip.innerHTML=tooltipBuilder(row);mktTooltip.style.display='block';
    mktTooltip.style.left=`${event.clientX+14}px`;mktTooltip.style.top=`${event.clientY+14}px`;
  });hit.addEventListener('mouseleave',()=>{guide.setAttribute('opacity','0');mktTooltip.style.display='none';});
}

function renderMktValuation(){
  const rows=mktValuationState.rows||[];
  if(!rows.length)return;
  const metricLabel=mktValuationState.metric==='pe'?'P/E':'P/B';
  renderMktChart({
    svgId:'mkt-valuation-svg',rows,
    rightSeries:[{key:'value',color:mktValuationState.metric==='pe'?'#f59b00':'#0e9f6e',digits:mktValuationState.metric==='pe'?2:3,axisDigits:mktValuationState.metric==='pe'?1:2}],
    leftColor:'#9b55ff',rightMin:null,rightMax:null,
    tooltipBuilder:row=>`<strong>${mktFullDate(row.date)}</strong><div>VNINDEX: ${mktFmt(row.index,2)}</div><div>${metricLabel}: ${mktFmt(row.value,3)}</div>`,
  });
}
function renderMktAllocation(){
  const rows=mktAllocationState.rows||[];
  if(!rows.length)return;
  renderMktChart({
    svgId:'mkt-allocation-svg',rows,
    rightSeries:[{key:'ma50',color:'#0e9f6e',digits:1,axisDigits:0},{key:'ma200',color:'#f59b00',digits:1,axisDigits:0}],
    leftColor:'#9b55ff',rightMin:0,rightMax:100,
    tooltipBuilder:row=>`<strong>${mktFullDate(row.date)}</strong><div>VNINDEX: ${mktFmt(row.index,2)}</div><div>Trên MA50: ${mktFmt(row.ma50,1)}%</div><div>Trên MA200: ${mktFmt(row.ma200,1)}%</div>`,
  });
}

function renderMktChart(config){
  const rows=config.rows||[];
  const svg=$(config.svgId);
  svg.innerHTML='';
  if(!rows.length)return;
  const rect=svg.getBoundingClientRect();
  const width=Math.max(320,rect.width||640);
  const height=Math.max(200,rect.height||270);
  svg.setAttribute('viewBox',`0 0 ${width} ${height}`);
  const margin={top:16,right:56,bottom:30,left:52};
  const innerW=width-margin.left-margin.right;
  const innerH=height-margin.top-margin.bottom;
  const xVals=rows.map(r=>new Date(r.date+'T00:00:00').getTime());
  const indexVals=rows.map(r=>r.index);
  const rightVals=config.rightSeries.flatMap(series=>rows.map(r=>r[series.key]));
  const xMin=xVals[0],xMax=xVals[xVals.length-1];
  const xRange=xMax-xMin||1;
  const xMaxPadded=xMax+xRange*0.05; // 5% khoảng trống bên phải giữa điểm cuối và trục giá trị
  const idxMin=Math.min(...indexVals),idxMax=Math.max(...indexVals);
  const rightRawMin=Math.min(...rightVals),rightRawMax=Math.max(...rightVals);
  const idxPad=(idxMax-idxMin)*0.08||1;
  const rightPad=(rightRawMax-rightRawMin)*0.12||0.1;
  const rightMin=config.rightMin===null?rightRawMin-rightPad:config.rightMin;
  const rightMax=config.rightMax===null?rightRawMax+rightPad:config.rightMax;
  const sx=x=>margin.left+((x-xMin)/(xMaxPadded-xMin||1))*innerW;
  const syIndex=y=>margin.top+(1-((y-(idxMin-idxPad))/((idxMax+idxPad)-(idxMin-idxPad))))*innerH;
  const syRight=y=>margin.top+(1-((y-rightMin)/(rightMax-rightMin||1)))*innerH;
  function add(tag,attrs,text){
    const el=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const[key,value]of Object.entries(attrs))el.setAttribute(key,value);
    if(text!==undefined)el.textContent=text;
    svg.appendChild(el);
    return el;
  }
  for(const tick of mktNiceTicks(idxMin-idxPad,idxMax+idxPad,4)){
    const y=syIndex(tick);
    add('line',{x1:margin.left,x2:width-margin.right,y1:y,y2:y,class:'mkt-grid-line'});
  }
  const axisDigits=config.rightSeries[0].axisDigits;
  const rightSuffix=config.rightMax===100?'%':''; // '%' cho khung Phân bổ (MA50/MA200), rỗng cho P/E,P/B — dùng chung cho axis label lẫn badge bên dưới
  // Bỏ vẽ các nấc giá trị trên trục phải — chỉ giữ badge giá trị hiện tại (_vBadge bên dưới) để đỡ rối mắt.
  for(const row of mktPickXTicks(rows,5)){
    const x=sx(new Date(row.date+'T00:00:00').getTime());
    add('text',{x,y:height-10,'text-anchor':'middle',class:'mkt-x-label'},mktLabelDate(row.date));
  }
  const indexPoints=rows.map(r=>[sx(new Date(r.date+'T00:00:00').getTime()),syIndex(r.index)]);
  add('path',{d:mktToPath(indexPoints),fill:'none',stroke:config.leftColor,'stroke-width':2.2,'stroke-linejoin':'round','stroke-linecap':'round'});
  for(const series of config.rightSeries){
    const points=rows.map(r=>[sx(new Date(r.date+'T00:00:00').getTime()),syRight(r[series.key])]);
    add('path',{d:mktToPath(points),fill:'none',stroke:series.color,'stroke-width':2.2,'stroke-linejoin':'round','stroke-linecap':'round'});
  }
  const last=rows[rows.length-1];
  config.onLast?.(last);
  // Badge giá trị cuối bên phải chart để đọc nhanh không cần hover (đã chuyển badge VNINDEX từ trái sang phải ngày 2026-08-06).
  const _vBadge=(y,text,color)=>{
    const H=15,FONT=10,PAD=5,approxW=Math.max(text.length*6.3+PAD*2,28);
    add('rect',{x:width-margin.right,y:y-H/2,width:approxW,height:H,rx:2.5,fill:color});
    add('text',{x:width-margin.right+PAD,y:y+FONT/2-0.5,
      'text-anchor':'start','font-size':FONT,'font-weight':'700',
      fill:'#fff','font-family':'inherit'},text);
  };
  _vBadge(syIndex(last.index),Math.round(last.index).toLocaleString('en-US'),config.leftColor);
  for(const series of config.rightSeries){
    _vBadge(syRight(last[series.key]),`${mktFmt(last[series.key],series.axisDigits)}${rightSuffix}`,series.color);
  }
  // ── Crosshair & tooltip ────────────────────────────────────────────────────
  const guide=add('line',{y1:margin.top,y2:height-margin.bottom,stroke:'#9aa3b2','stroke-width':1,'stroke-dasharray':'3 4',opacity:0});
  const dots=[add('circle',{r:3.5,fill:config.leftColor,stroke:'#fff','stroke-width':2,opacity:0}),
    ...config.rightSeries.map(series=>add('circle',{r:3.5,fill:series.color,stroke:'#fff','stroke-width':2,opacity:0}))];
  const hit=add('rect',{x:margin.left,y:margin.top,width:innerW,height:innerH,fill:'transparent'});
  hit.addEventListener('mousemove',event=>{
    const box=svg.getBoundingClientRect();
    // Đổi sang tọa độ SVG (viewBox) — xử lý đúng khi SVG bị scale bởi CSS
    const scaleX=width/box.width;
    const curX=Math.max(margin.left,Math.min(width-margin.right,(event.clientX-box.left)*scaleX));
    const ratio=(curX-margin.left)/innerW;
    // Tìm điểm dữ liệu gần nhất theo tọa độ X con trỏ (dùng xMaxPadded cho nhất quán với sx())
    const target=xMin+ratio*(xMaxPadded-xMin);
    let nearest=rows[0],best=Infinity;
    for(const row of rows){
      const time=new Date(row.date+'T00:00:00').getTime();
      const delta=Math.abs(time-target);
      if(delta<best){best=delta;nearest=row;}
    }
    // Guide bám đúng vị trí con trỏ (không snap sang điểm dữ liệu) → crosshair = cursor
    guide.setAttribute('x1',curX);guide.setAttribute('x2',curX);guide.setAttribute('opacity','1');
    // Dots tại X con trỏ, Y tại điểm dữ liệu gần nhất
    dots[0].setAttribute('cx',curX);dots[0].setAttribute('cy',syIndex(nearest.index));dots[0].setAttribute('opacity','1');
    config.rightSeries.forEach((series,idx)=>{
      dots[idx+1].setAttribute('cx',curX);dots[idx+1].setAttribute('cy',syRight(nearest[series.key]));dots[idx+1].setAttribute('opacity','1');
    });
    mktTooltip.innerHTML=config.tooltipBuilder(nearest);
    mktTooltip.style.display='block';
    mktTooltip.style.left=`${event.clientX+14}px`;
    mktTooltip.style.top=`${event.clientY+14}px`;
  });
  hit.addEventListener('mouseleave',()=>{
    guide.setAttribute('opacity','0');
    dots.forEach(dot=>dot.setAttribute('opacity','0'));
    mktTooltip.style.display='none';
  });
}

let _lastMktAt=0;
function _canPollMkt(){const r=document.documentElement.classList;return !document.hidden&&(!_isChartPopoutWindow||((r.contains('popout-split-view')||r.contains('popout-dash-view'))&&!r.contains('popout-split-closing')));}
function mktRefreshAll(){_lastMktAt=Date.now();loadMktValuation();loadMktAllocation();loadMktForeignFlow();loadMktProprietaryFlow();
  loadMktLiquidityImpact();}
function mktRerenderVisible(){
  if(mktValuationState.rows.length)renderMktValuation();
  if(mktAllocationState.rows.length)renderMktAllocation();
  if(mktForeignState.rows.length)renderMktForeignFlow();
  if(mktProprietaryState.rows.length)renderMktProprietaryFlow();
}
function mktInitOnce(){
  if(_mktLoaded)return;
  _mktLoaded=true;
  $('mkt-valuation-tabs').addEventListener('click',e=>{
    const btn=e.target.closest('.mkt-tab');
    if(!btn)return;
    const metric=btn.dataset.metric;
    if(metric===mktValuationState.metric)return;
    mktValuationState.metric=metric;
    $('mkt-valuation-tabs').querySelectorAll('.mkt-tab').forEach(b=>b.classList.toggle('on',b.dataset.metric===metric));
    $('mkt-valuation-metric-legend').textContent=metric==='pe'?'P/E':'P/B';
    const _ml=$('mkt-valuation-metric-swatch');if(_ml)_ml.style.background=metric==='pe'?'#f59b00':'#0e9f6e';
    loadMktValuation();
  });
  $('mkt-valuation-period').addEventListener('change',e=>{
    mktValuationState.period=Number(e.target.value);
    loadMktValuation();
  });
  $('mkt-allocation-period').addEventListener('change',e=>{
    mktAllocationState.period=Number(e.target.value);
    loadMktAllocation();
  });
  mktRefreshAll();
  _mktRefreshTimer=setInterval(()=>{if(_canPollMkt())mktRefreshAll();},MKT_AUTO_REFRESH_MS);
}
window.addEventListener('resize',()=>{
  if(!_mktLoaded)return;
  clearTimeout(_mktResizeTimer);
  _mktResizeTimer=setTimeout(mktRerenderVisible,150);
});

// ── MARKET (Mrk Health / Treemap) — 1 thẻ, chuyển nội dung bằng tab ──
const TRI_TABS=['health','treemap'];
function triActivateTab(tab){
  if(!TRI_TABS.includes(tab))return;
  DOM.triTabs.querySelectorAll('.tri-tab').forEach(b=>b.classList.toggle('on',b.dataset.tab===tab));
  TRI_TABS.forEach(t=>{
    const el=document.getElementById('tri-content-'+t);
    if(el)el.classList.toggle('on',t===tab);
  });
  // Tab HEALTH vẽ theo kích thước khung thật — cần vẽ lại ngay khi tab vừa hiện (lúc ẩn kích thước=0), giống panel CHART.
  if(tab==='health'){
    if(_healthFullHistory.length)requestAnimationFrame(_healthRenderWindow);
    // Khung PE/PB + Phân bổ thị trường: nạp lần đầu (lazy), các lần mở lại sau chỉ cần vẽ lại theo đúng kích thước khung hiện tại (dữ liệu đã có sẵn trong state).
    mktInitOnce();
    requestAnimationFrame(mktRerenderVisible);
  }else if(tab==='treemap'){
    requestAnimationFrame(()=>renderTreemap(window._lastHmapData||{}));
  }
}
DOM.triTabs.addEventListener('click',e=>{
  const btn=e.target.closest('.tri-tab');
  if(!btn)return;
  triActivateTab(btn.dataset.tab);
});
DOM.triHdr.addEventListener('click',e=>{
  if(e.target.closest('.tri-tab'))return; // bấm vào tên tab không tính là bấm thu/mở cả thẻ
  const collapsed=DOM.triPanel.classList.toggle('collapsed');
  if(!collapsed){
    const activeTab=DOM.triTabs.querySelector('.tri-tab.on');
    if(activeTab&&activeTab.dataset.tab==='health'){
      if(_healthFullHistory.length)requestAnimationFrame(_healthRenderWindow);
      requestAnimationFrame(mktRerenderVisible);
    }
  }
});
// Mặc định mở tab Mrk Health — gọi trong init() (và khi mở view Dashboard trên popout) để tránh tranh kết nối lúc mới tải trang.
DOM.hmapToggle.addEventListener('click',e=>{
  // Control trong header (nút MARKET/VNINDEX/FOLLOW, ô tìm mã, popout...) vẫn bấm bình thường — chỉ coi là bấm để thu/mở khi không trúng control.
  if(e.target.closest('button,input,.hmap-search-wrap,#hmap-status'))return;
  DOM.hmapPanel.classList.toggle('collapsed');
});
DOM.liteChartToggle.addEventListener('click',e=>{
  if(_isChartPopoutWindow&&!document.documentElement.classList.contains('popout-dash-view'))return;
  // Control trong thanh công cụ vẫn bấm bình thường khi thẻ mở (#lite-fav-btn phải nằm trong loại trừ).
  if(e.target.closest('.lite-chart-search-wrap,.lite-tf-tabs,.lite-indicators,.lite-draw-toolbar,#lite-fav-btn,#lite-groups-toggle-btn,#lite-trade-sidebar-btn,#lite-vietstock-toggle-btn,#lite-fireant-toggle-btn,#lite-popout-split-btn,#lite-popout-dash-btn,.panel-title'))return;
  const collapsed=DOM.liteChartPanel.classList.toggle('collapsed');
  _isChartPanelOpen=!collapsed;
  if(_isChartPanelOpen){
    if(!DOM.liteFireantIframe.src||DOM.liteFireantIframe.src==='about:blank')DOM.liteFireantIframe.src='https://fireant.vn/charts';
    // Panel vừa mở lại sau khi ẩn cần ép resize canvas (có thể đang mang kích thước 0) và reset visible range, tránh nến bị dồn cụm.
    requestAnimationFrame(()=>{
      applyLitePaneLayout();
      if(_liteData.length){renderLiteIndicators(false);setLiteRightOffset();}
    });
  }
});
// CLOCK & CONFIG
let _hmapCountdown=5,_lastHmapUpdateTs='';
let _sessionConfig = { m_start: 535, m_end: 695, a_start: 780, a_end: 1205 };

function _hhmmssToMinutes(t) {
  if (!t) return 0;
  const hh = Math.floor(t / 10000);
  const mm = Math.floor((t % 10000) / 100);
  return hh * 60 + mm;
}

const _isLiveMarket=()=>{
  const d=new Date(),w=d.getDay(),m=d.getHours()*60+d.getMinutes();
  return w>0&&w<6&&((m>=_sessionConfig.m_start&&m<=_sessionConfig.m_end)||(m>=_sessionConfig.a_start&&m<=_sessionConfig.a_end));
};
function _updateHmapTsDisplay(){
  if(!DOM.hmapTs)return;
  const live=_isLiveMarket(),tag=live?'<span style="color:#16a34a;font-weight:700">● LIVE</span>':'<span style="color:#ca8a04;font-weight:700">⏸ NGHỈ PHIÊN</span>';
  if(DOM.hmapStatus)DOM.hmapStatus.innerHTML=`${tag}`+(live && _hmapCountdown>=1 ? ` <span style="font-family:var(--font-mono);font-size:10px;color:var(--muted)">(${_hmapCountdown}s)</span>` : '');DOM.hmapTs.textContent=`Cập nhật: ${_lastHmapUpdateTs||'—'}`;
}
const _syncFlashBtn=()=>{const b=$('hmap-flash-btn');if(b){b.style.opacity=_hmapFlashEnabled?'1':'0.35';b.title=_hmapFlashEnabled?'Nháy giá: Đang Bật (Click để Tắt)':'Nháy giá: Đã Tắt (Click để Bật)';}};
$('hmap-flash-btn')?.addEventListener('click',e=>{e.stopPropagation();_hmapFlashEnabled=!_hmapFlashEnabled;localStorage.setItem('hmap_flash_enabled',_hmapFlashEnabled?'1':'0');_syncFlashBtn();});
_syncFlashBtn();
function tick(){
  const n=new Date();
  DOM.clock.textContent=n.toLocaleTimeString('vi-VN',{hour12:false})+' '+n.toLocaleDateString('vi-VN');
  HMAP_TTL=_isLiveMarket()?(IS_MOBILE()?10:5):120;
  if(_hmapCountdown>HMAP_TTL)_hmapCountdown=HMAP_TTL;
  if(--_hmapCountdown<=0){_hmapCountdown=HMAP_TTL;fetchHmap();}
  _updateHmapTsDisplay();
}
setInterval(tick,1000);tick();
async function loadConfig(){
  try{
    const j=await fetch('/api/config').then(r=>r.json());
    if(j.signal_ttl_sec!=null) SIG_TTL=j.signal_ttl_sec;
    if(j.market_health_ttl_sec!=null) HEALTH_TTL=j.market_health_ttl_sec;
    if(j.session_morning_start!=null)   _sessionConfig.m_start=_hhmmssToMinutes(j.session_morning_start);
    if(j.session_morning_end!=null)     _sessionConfig.m_end=_hhmmssToMinutes(j.session_morning_end)+5;
    if(j.session_afternoon_start!=null) _sessionConfig.a_start=_hhmmssToMinutes(j.session_afternoon_start);
    if(j.session_afternoon_end!=null)   _sessionConfig.a_end=_hhmmssToMinutes(j.session_afternoon_end)+5;
  }catch(e){}
  if(DOM.footer) DOM.footer.textContent='';
}
// FETCH
function renderStrengthList(strength){
  if(!DOM.strengthList)return;
  if(!strength.length){
    DOM.strengthList.innerHTML='';
    return;
  }
  DOM.strengthList.innerHTML=strength.map(s=>{
    const p=pctCellForSym(s.symbol);
    return `<div class="momentum-row strength-row" data-sym="${s.symbol}"><span class="s-sym">${s.symbol}</span><span class="s-type" style="color:${p.color}">${p.txt}</span>${rsBadge(s.rs)}</div>`;
  }).join('');
}
async function fetchSigs(retryCount=0){
  try{
    const res=await fetch('/api/signals?t='+Date.now());
    if(!res.ok) throw new Error('not ok');
    const j=await res.json();
    DOM.sigMeta.textContent=j.session_stale&&j.session_date
      ?`Phiên gần nhất ${j.session_date} (chưa có phiên mới) • ${j.count} tín hiệu • ${j.momentum_count||0} động lượng`
      :`Cập nhật ${j.updated_at} • ${j.count} tín hiệu • ${j.momentum_count||0} động lượng`;
    const sigIso=j.session_date_iso||null;
    _sigTodayMap=new Map((j.signals||[]).map(s=>[s.symbol,{...s,date:sigIso}]));
    window._sigTodayMap=_sigTodayMap;
    _liteApplyBuySignal(_litePickValidSig(_liteSymbol));redrawLiteDrawings();
    const momentum=j.momentum||[];
    const strength=j.strength||[];
    _lastStrengthRows=strength;
    _momentumTodayMap=new Map(momentum.map(s=>[s.symbol,s]));
    _strengthTodayMap=new Map(strength.map(s=>[s.symbol,s]));
    _attentTodayMap=new Map((j.attent||[]).map(s=>[s.symbol,s]));
    _breakvolTodayMap=new Map((j.breakvol||[]).map(s=>[s.symbol,s]));
    if(!momentum.length){
      DOM.momentumList.innerHTML='';
    }else{
      DOM.momentumList.innerHTML=momentum.map(s=>{
        const pct=s.pct!=null?(s.pct>=0?'+':'')+Number(s.pct).toFixed(1)+'%':'—';
        const pctColor=s.pct==null?'#6b7280':s.pct>=0?'#0e9f6e':'#e02424';
        return `<div class="momentum-row" data-sym="${s.symbol}"><span class="s-sym">${s.symbol}</span><span class="s-type" style="color:${pctColor}">${pct}</span>${rsBadge(s.rs)}<span class="s-badge-slot"><span class="s-badge b-${s.signal}">${s.signal}</span></span></div>`;
      }).join('');
    }
    renderStrengthList(strength);
    if(!_isEmbed&&j.signals?.length){
      j.signals.forEach(s=>{
        const k=`${s.symbol}_${s.signal}_${j.session_date||''}`;
        if(!_knownSignalsSet.has(k)){
          if(_isSignalsInitialized){
            const p=s.pct!=null?(s.pct>=0?'+':'')+Number(s.pct).toFixed(1)+'%':'', pr=s.price!=null?Number(s.price).toFixed(2):'';
            const priceWithPct=pr?(p?`${pr} (${p})`:pr):(p?`(${p})`:'');
            showToastNotify(s.symbol,`${s.emoji||'🎯'} ${s.symbol} - ${signalLabel(s.signal)}`,`${s.symbol} | ${signalLabel(s.signal)} | ${priceWithPct}`,'sig-'+s.symbol+'-'+s.signal);
          }
          _knownSignalsSet.add(k);
        }
      });
    }
    _isSignalsInitialized=true;

    if(!j.signals.length) DOM.sigList.innerHTML='<div class="empty"><div class="big">💤</div><div>Chưa có tín hiệu nào hôm nay</div></div>';
    else DOM.sigList.innerHTML=[...j.signals].sort((a,b)=>(a.state==='DEAD')-(b.state==='DEAD')).map(s=>`<div class="sig-row${s.state==='DEAD'?' is-dead':''}" data-sym="${s.symbol}"><span class="s-emoji">${s.emoji}</span><span class="s-sym">${s.symbol}</span><span class="s-type" style="color:${s.pct>=0?'#0e9f6e':'#e02424'}">${s.pct!=null?(s.pct>=0?'+':'')+Number(s.pct).toFixed(1)+'%':'—'}</span>${rsBadge(s.rs)}<span class="s-badge-slot"><span class="s-badge ${BADGE_MAP[s.signal]||'b-MACROSS'}">${signalLabel(s.signal)}</span></span></div>`).join('');
    if(DOM.lgSidebar&&DOM.lgSidebar.classList.contains('on'))_lgRenderList();
  }catch(e){
    if(retryCount < 8){
      setTimeout(()=>fetchSigs(retryCount+1), 600);
    }
  }
}
let _isSignalsInitialized=false;
const _knownSignalsSet=new Set();
let _pendingHmapData=null;
async function fetchHmap(retryCount=0){
  try{
    const res=await fetch('/api/heatmap?t='+Date.now());
    if(!res.ok) throw new Error('not ok');
    const j=await res.json();
    _lastHmapUpdateTs=new Date().toLocaleTimeString('vi-VN',{hour12:false});
    _hmapCountdown=HMAP_TTL;
    _updateHmapTsDisplay();
    const newData = j.data || {};
    window._mainHmapKeys = new Set(Object.keys(newData));
    if(document.hidden){
      _pendingHmapData=newData;
    }else{
      _pendingHmapData=null;
      renderHeatmap(newData);
      if(DOM.tsSidebar?.classList.contains('on'))_updateTradeSidebar(newData[_liteSymbol]);if(typeof _liteSyncLive==='function')_liteSyncLive(newData[_liteSymbol]);

      // Chỉ render Treemap khi tab đó đang active và sau ít nhất 120s để tiết kiệm CPU tối đa
      const activeTab = DOM.triTabs?.querySelector('.tri-tab.on')?.dataset.tab;
      if(activeTab==='treemap'&&Date.now()-_lastTreemapRenderTime>=120000) renderTreemap(newData);
      if(_lastStrengthRows.length)renderStrengthList(_lastStrengthRows);
    }
  }catch(e){
    _hmapCountdown=HMAP_TTL;_updateHmapTsDisplay();
    if(retryCount < 8){
      setTimeout(()=>fetchHmap(retryCount+1), 600);
    }
  }
}
// PRICE ALERTS
function _esc(s){return String(s??'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));}
function alertReq(path,opts={}){
  const headers={...(opts.headers||{}),'X-Alert-Client-Id':getAlertClientId()};
  if(opts.body&&!headers['Content-Type'])headers['Content-Type']='application/json';
  return fetch(path,{...opts,headers});
}
function _alertMaText(kind,period){return `${(kind||'MA').toUpperCase()}${period||20}`;}
function _alertSideText(type,kind,period,value){
  return type==='ma'?_alertMaText(kind,period):(value?Number(value).toFixed(2):'Giá cổ phiếu');
}
function _alertOperatorText(op){return({gte:'≥ (Tăng lên/Cắt lên)',lte:'≤ (Giảm về/Cắt xuống)'}[op]||op);}
function _alertRuleText(r){
  const left=_alertSideText(r.left_type,r.left_ma_kind,r.left_period);
  const right=r.right_type==='ma'?_alertMaText(r.right_ma_kind,r.right_period):Number(r.right_value||0).toFixed(2);
  return `${r.symbol}: ${left} ${_alertOperatorText(r.operator)} ${right}`;
}
function _alertJumpSymbol(sym){
  sym=String(sym||'').toUpperCase().trim();if(!sym)return;
  _hmapDesktopClick(sym); // đồng bộ mobile/desktop — xem ghi chú tại hmapGrid ở trên
}
function updateAlertFormVisibility(){
  const leftType=DOM.liteAlertLeftType.value;
  DOM.liteAlertLeftKindWrap.style.display=leftType==='ma'?'':'none';
  DOM.liteAlertLeftPeriodWrap.style.display=leftType==='ma'?'':'none';
  const rightType=DOM.liteAlertRightType.value;
  DOM.liteAlertPriceWrap.style.display=rightType==='price'?'':'none';
  DOM.liteAlertRightKindWrap.style.display=rightType==='ma'?'':'none';
  DOM.liteAlertRightPeriodWrap.style.display=rightType==='ma'?'':'none';
  DOM.liteAlertChatWrap.style.display=DOM.liteAlertTelegram.checked?'':'none';
}
function renderAlertRules(){
  if(!DOM.liteAlertList)return;
  const rows=[];
  if(_alertEvents.length){
    rows.push(`<div class="lite-alert-row"><div class="lite-alert-row-main"><div class="lite-alert-row-title">Gần nhất</div><div class="lite-alert-row-sub">${_esc(_alertEvents[0].message)} • ${_esc(_alertEvents[0].created_at)}</div></div><div class="lite-alert-row-actions"><button class="lite-alert-mini" data-alert-jump="${_esc(_alertEvents[0].symbol)}">Mở</button></div></div>`);
  }
  if(!_alertRules.length){
    rows.push('<div class="lite-alert-row"><div class="lite-alert-row-main"><div class="lite-alert-row-title">Chưa có cảnh báo</div><div class="lite-alert-row-sub">Tạo rule mới cho mã đang mở trên CHART.</div></div></div>');
  }else{
    _alertRules.forEach(r=>{
      rows.push(`<div class="lite-alert-row ${r.active?'':'off'}"><div class="lite-alert-row-main"><div class="lite-alert-row-title">${_esc(_alertRuleText(r))}</div><div class="lite-alert-row-sub">${r.active?'Đang bật':'Đang tắt'} • ${r.after_trigger==='disable'?'Tự tắt sau khi báo':'Giữ cảnh báo'}</div></div><div class="lite-alert-row-actions"><button class="lite-alert-mini" data-alert-edit="${r.id}">Sửa</button><button class="lite-alert-mini" data-alert-toggle="${r.id}" data-active="${r.active?0:1}">${r.active?'Tắt':'Bật'}</button><button class="lite-alert-mini danger" data-alert-delete="${r.id}">Xóa</button></div></div>`);
    });
  }
  DOM.liteAlertList.innerHTML=rows.join('');
}
const _isChartPopoutWindow=new URLSearchParams(window.location.search).get('chartPopout')==='1',_isEmbed=_isChartPopoutWindow&&location.search.includes('embedded=1');
const DESKTOP_NOTIFY_KEY='dashboard_desktop_notify_on';
function desktopNotifyEnabled(){
  return 'Notification' in window&&Notification.permission==='granted'&&_liteLSGet(DESKTOP_NOTIFY_KEY,'0')==='1';
}
function syncDesktopNotifyBtn(){
  const on=desktopNotifyEnabled();
  [DOM.hdrDesktopNotifyBtn,DOM.liteAlertDesktopNotify].forEach(btn=>{
    if(!btn)return;
    btn.classList.toggle('on',on);
    btn.title=on?'Tắt thông báo desktop (đang bật)':'Bật thông báo desktop (đang tắt)';
  });
}
async function toggleDesktopNotify(){
  if(!('Notification' in window)){alert('Trình duyệt không hỗ trợ thông báo desktop');return;}
  if(desktopNotifyEnabled()){
    _liteLSSet(DESKTOP_NOTIFY_KEY,'0');
    syncDesktopNotifyBtn();
    return;
  }
  if(Notification.permission==='denied'){
    alert('Thông báo desktop đang bị chặn cho trang này. Vào cài đặt trình duyệt (biểu tượng khóa cạnh URL) để bật lại quyền, sau đó bấm lại nút này.');
    return;
  }
  if(Notification.permission==='default'){
    try{await Notification.requestPermission();}catch(e){}
  }
  if(Notification.permission==='granted')_liteLSSet(DESKTOP_NOTIFY_KEY,'1');
  syncDesktopNotifyBtn();
}
function initDesktopNotifyBtn(){
  syncDesktopNotifyBtn();
  [DOM.hdrDesktopNotifyBtn,DOM.liteAlertDesktopNotify].forEach(btn=>{
    if(!btn)return;
    if(_isEmbed){btn.style.display='none';return;}
    btn.addEventListener('click',e=>{e.stopPropagation();toggleDesktopNotify();});
  });
}
const SOUND_NOTIFY_KEY='dashboard_sound_notify_on';
let _audioCtx=null,_lastSoundTime=0;
function soundNotifyEnabled(){return _liteLSGet(SOUND_NOTIFY_KEY,'0')==='1';}
function _unlockAudio(){
  try{
    let needsUnlock=false;
    if(!_audioCtx){_audioCtx=new(window.AudioContext||window.webkitAudioContext)();needsUnlock=true;}
    if(_audioCtx&&_audioCtx.state==='suspended'){_audioCtx.resume().catch(()=>{});needsUnlock=true;}
    if(needsUnlock){
      const osc=_audioCtx.createOscillator(),g=_audioCtx.createGain();
      g.gain.value=0;
      osc.connect(g);g.connect(_audioCtx.destination);
      osc.start();osc.stop(_audioCtx.currentTime+0.01);
    }
  }catch(e){}
}
function playPingSound(force=false){
  if(!force&&!soundNotifyEnabled())return;
  const now=Date.now();
  if(!force&&now-_lastSoundTime<600)return;
  _lastSoundTime=now;
  try{
    if(!_audioCtx)_audioCtx=new(window.AudioContext||window.webkitAudioContext)();
    if(_audioCtx.state==='suspended')_audioCtx.resume().catch(()=>{});
    const t=_audioCtx.currentTime;
    [[880,t,0.2,0.35],[1318.5,t+0.11,0.25,0.45]].forEach(([freq,st,vol,dur])=>{
      const osc=_audioCtx.createOscillator(),g=_audioCtx.createGain();
      osc.type='sine';osc.frequency.setValueAtTime(freq,st);
      g.gain.setValueAtTime(vol,st);g.gain.exponentialRampToValueAtTime(0.0001,st+dur);
      osc.connect(g);g.connect(_audioCtx.destination);
      osc.start(st);osc.stop(st+dur);
    });
  }catch(e){}
}
function syncSoundNotifyBtn(){
  const on=soundNotifyEnabled();
  [DOM.hdrSoundBtn,DOM.liteAlertSoundNotify].forEach(btn=>{
    if(!btn)return;
    btn.classList.toggle('on',on);btn.innerHTML=on?'🔔':'🔕';
    btn.title=(on?'Tắt':'Bật')+' âm thanh thông báo';
  });
}
function toggleSoundNotify(){
  const next=soundNotifyEnabled()?'0':'1';
  _liteLSSet(SOUND_NOTIFY_KEY,next);
  syncSoundNotifyBtn();
  if(next==='1')playPingSound(true);
}
function initSoundNotifyBtn(){
  syncSoundNotifyBtn();
  [DOM.hdrSoundBtn,DOM.liteAlertSoundNotify].forEach(btn=>{
    if(!btn)return;
    if(_isEmbed){btn.style.display='none';return;}
    btn.addEventListener('click',e=>{e.stopPropagation();toggleSoundNotify();});
  });
  // Tự động mở luồng âm thanh ngay lần đầu user tương tác với trang.
  // Sau khi unlock thành công, tự xóa listener để không tốn tài nguyên.
  function _autoUnlockOnce(){
    _unlockAudio();
    if(_audioCtx && _audioCtx.state !== 'suspended'){
      ['pointerdown','click','keydown','touchstart'].forEach(evt=>{
        window.removeEventListener(evt,_autoUnlockOnce);
      });
    }
  }
  ['pointerdown','click','keydown','touchstart'].forEach(evt=>{
    window.addEventListener(evt,_autoUnlockOnce,{passive:true});
  });
}
async function loadAlerts(){
  try{
    const r=await alertReq('/api/alerts');
    if(r.ok){const j=await r.json();_alertRules=j.rules||[];renderAlertRules();}
  }catch(e){console.error('loadAlerts:',e);}
}
async function pollAlertFeed(showToast=true){
  try{
    const r=await alertReq('/api/alerts/feed?limit=20');
    if(!r.ok)return;
    const j=await r.json();
    _alertEvents=j.events||[];
    const n=j.unseen_count||0;
    DOM.liteAlertBadge.textContent=n>9?'9+':String(n);
    DOM.liteAlertBadge.classList.toggle('on',n>0);
    renderAlertRules();
    if(showToast){
      [..._alertEvents].reverse().forEach(ev=>{
        if(ev.seen||_alertShownIds.has(ev.id))return;
        _alertShownIds.add(ev.id);
        if(!_isEmbed)showAlertToast(ev);
      });
    }
  }catch(e){console.error('pollAlertFeed:',e);}
}
function _claimNotifyTag(tag){
  if(!tag)return true;
  let now=Date.now(),m={};try{m=JSON.parse(_liteLSGet('notify_dedup_v1','{}'))||{};}catch(e){}
  for(const k in m)if(now-m[k]>=300000)delete m[k];
  if(m[tag])return false;
  m[tag]=now;_liteLSSet('notify_dedup_v1',JSON.stringify(m));return true;
}
function showToastNotify(sym,title,body,tag){
  const claimed=_claimNotifyTag(tag);
  if(claimed)playPingSound();
  if(desktopNotifyEnabled()){
    if(!claimed)return;
    try{
      const n=new Notification(title,{body,tag});
      n.onclick=()=>{window.focus();_alertJumpSymbol(sym);n.close();};
      return;
    }catch(e){console.error('Notification error:',e);}
  }
  if(!DOM.alertToastWrap)return;
  const el=document.createElement('div');
  el.className='alert-toast';
  el.innerHTML=`<div class="alert-toast-title">${_esc(title)}</div><div class="alert-toast-sub">${_esc(body)}</div>`;
  el.addEventListener('click',()=>_alertJumpSymbol(sym));
  DOM.alertToastWrap.prepend(el);
  setTimeout(()=>{el.style.opacity='0';el.style.transform='translateY(-4px)';setTimeout(()=>el.remove(),260);},10000);
}
function showAlertToast(ev){
  showToastNotify(ev.symbol,`${ev.symbol} - Cảnh báo`,ev.message||'',`price-alert-${ev.id}`);
}
function alertPayload(){
  const leftType=DOM.liteAlertLeftType.value,rightType=DOM.liteAlertRightType.value;
  return {
    client_id:getAlertClientId(),
    symbol:(DOM.liteAlertSymbol.value||_liteSymbol||'').toUpperCase().trim(),
    left_type:leftType,
    left_ma_kind:leftType==='ma'?DOM.liteAlertLeftKind.value:null,
    left_period:leftType==='ma'?Number(DOM.liteAlertLeftPeriod.value):null,
    operator:DOM.liteAlertOperator.value,
    right_type:rightType,
    right_value:rightType==='price'?Number(DOM.liteAlertPrice.value):null,
    right_ma_kind:rightType==='ma'?DOM.liteAlertRightKind.value:null,
    right_period:rightType==='ma'?Number(DOM.liteAlertRightPeriod.value):null,
    notify_dashboard:DOM.liteAlertDashboard.checked,
    notify_telegram:DOM.liteAlertTelegram.checked,
    telegram_chat_id:DOM.liteAlertChat.value.trim(),
    after_trigger:DOM.liteAlertAfter.value
  };
}
function fillAlertFormForEdit(r){
  _editingAlertRuleId=r.id;
  DOM.liteAlertSymbol.value=r.symbol||'';
  DOM.liteAlertLeftType.value=r.left_type||'price';
  if(r.left_ma_kind)DOM.liteAlertLeftKind.value=r.left_ma_kind;
  if(r.left_period)DOM.liteAlertLeftPeriod.value=String(r.left_period);
  DOM.liteAlertOperator.value=r.operator||'gte';
  DOM.liteAlertRightType.value=r.right_type||'price';
  DOM.liteAlertPrice.value=r.right_type==='price'?(r.right_value||''):'';
  if(r.right_ma_kind)DOM.liteAlertRightKind.value=r.right_ma_kind;
  if(r.right_period)DOM.liteAlertRightPeriod.value=String(r.right_period);
  DOM.liteAlertDashboard.checked=!!r.notify_dashboard;
  DOM.liteAlertTelegram.checked=!!r.notify_telegram;
  DOM.liteAlertChat.value=r.telegram_chat_id||'';
  DOM.liteAlertAfter.value=r.after_trigger||'disable';
  updateAlertFormVisibility();
  if(DOM.liteAlertSave)DOM.liteAlertSave.textContent='Cập nhật';
}
function cancelEditAlertRule(){
  _editingAlertRuleId=null;
  if(DOM.liteAlertSave)DOM.liteAlertSave.textContent='Lưu';
}
async function saveAlertRule(){
  const payload=alertPayload();
  if(!payload.symbol){alert('Chưa có mã cổ phiếu');return;}
  if(payload.right_type==='price'&&(!payload.right_value||payload.right_value<=0)){alert('Nhập mức giá hợp lệ');return;}
  if(!payload.notify_dashboard&&!payload.notify_telegram){alert('Chọn ít nhất một kênh báo');return;}
  try{
    const editingId=_editingAlertRuleId;
    const r=editingId?await alertReq(`/api/alerts/${editingId}`,{method:'PUT',body:JSON.stringify(payload)})
                      :await alertReq('/api/alerts',{method:'POST',body:JSON.stringify(payload)});
    const j=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(j.error||'Không lưu được cảnh báo');
    DOM.liteAlertPrice.value='';
    cancelEditAlertRule();
    await loadAlerts();
  }catch(e){alert('Lỗi lưu cảnh báo: '+e.message);}
}
async function markAlertsSeen(){
  try{
    await alertReq('/api/alerts/seen',{method:'POST',body:JSON.stringify({client_id:getAlertClientId()})});
    await pollAlertFeed(false);
  }catch(e){console.error('markAlertsSeen:',e);}
}
async function testAlertTelegram(){
  const chat=DOM.liteAlertChat.value.trim();
  if(!chat){alert('Nhập Telegram chat ID trước');return;}
  try{
    const r=await alertReq('/api/alerts/test_telegram',{method:'POST',body:JSON.stringify({telegram_chat_id:chat})});
    const j=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(j.detail||j.error||'Test Telegram lỗi');
    alert('Telegram OK');
  }catch(e){alert('Telegram lỗi: '+e.message);}
}
function bindAlertControls(){
  if(!DOM.liteAlertBtn)return;
  DOM.liteAlertBtn.addEventListener('click',e=>{
    e.stopPropagation();
    cancelEditAlertRule();
    DOM.liteAlertSymbol.value=(_liteSymbol||'').toUpperCase();
    if(DOM.liteAlertChat&&!DOM.liteAlertChat.value.trim()){
      const savedChat=_liteLSGet(ALERT_CHAT_KEY,'');
      if(savedChat){DOM.liteAlertChat.value=savedChat;DOM.liteAlertTelegram.checked=true;}
    }
    DOM.liteAlertPanel.classList.toggle('on');
    updateAlertFormVisibility();loadAlerts();pollAlertFeed(false);
  });
  DOM.liteAlertChat?.addEventListener('change',()=>{
    const v=DOM.liteAlertChat.value.trim();
    if(v)_liteLSSet(ALERT_CHAT_KEY,v);
  });
  document.addEventListener('click',e=>{
    if(DOM.liteAlertWrap&&!DOM.liteAlertWrap.contains(e.target))DOM.liteAlertPanel?.classList.remove('on');
  });
  [DOM.liteAlertLeftType,DOM.liteAlertRightType,DOM.liteAlertTelegram].forEach(el=>el?.addEventListener('change',updateAlertFormVisibility));
  DOM.liteAlertSave?.addEventListener('click',saveAlertRule);
  DOM.liteAlertSeen?.addEventListener('click',markAlertsSeen);
  DOM.liteAlertTest?.addEventListener('click',testAlertTelegram);
  DOM.liteAlertList?.addEventListener('click',async e=>{
    const jump=e.target.closest('[data-alert-jump]');
    if(jump){_alertJumpSymbol(jump.dataset.alertJump);return;}
    const edit=e.target.closest('[data-alert-edit]');
    if(edit){
      const rule=_alertRules.find(x=>String(x.id)===String(edit.dataset.alertEdit));
      if(rule)fillAlertFormForEdit(rule);
      return;
    }
    const tog=e.target.closest('[data-alert-toggle]');
    if(tog){
      await alertReq(`/api/alerts/${tog.dataset.alertToggle}/toggle`,{method:'POST',body:JSON.stringify({client_id:getAlertClientId(),active:Number(tog.dataset.active)===1})});
      await loadAlerts();return;
    }
    const del=e.target.closest('[data-alert-delete]');
    if(del&&confirm('Xóa cảnh báo này?')){
      await alertReq(`/api/alerts/${del.dataset.alertDelete}?client_id=${encodeURIComponent(getAlertClientId())}`,{method:'DELETE'});
      await loadAlerts();
    }
  });
  updateAlertFormVisibility();
}
// SEARCH helper
function _bindSearch(el,onEnter){
  if(!el)return;
  el.addEventListener('keydown',function(e){
    if(e.key==='Enter'){const s=this.value.trim().toUpperCase();if(s.length>=2){this.value='';this.blur();onEnter(s);}}
    if(e.key==='Escape'){this.value='';this.blur();}
  });
  el.addEventListener('focus',function(){this.select();});
}
_bindSearch(DOM.hmapSearch,sym=>openChart(sym));
saveFollowSymbols(FOLLOW);
if(IS_STANDALONE_PWA()){
  // Nhánh riêng cho app cài vào MH chính — 'dblclick' có thể không bắn, tự phân biệt tap đơn/đúp
  // bằng mốc thời gian của 'click'. Nhánh else giữ nguyên logic gốc.
  let _followLastTapTs=0,_followTapTimer=null;
  $('hmap-follow-btn').addEventListener('click',function(){
    const el=this,now=Date.now();
    if(now-_followLastTapTs<400){
      clearTimeout(_followTapTimer);
      _followLastTapTs=0;
      editFollowSymbols();
      el.blur();
      return;
    }
    _followLastTapTs=now;
    clearTimeout(_followTapTimer);
    _followTapTimer=setTimeout(()=>{
      if(!FOLLOW.length){editFollowSymbols();el.blur();return;}
      FOLLOW_ON=!FOLLOW_ON;
      saveFollowSymbols(FOLLOW);
      DOM.hmapGrid.innerHTML='';
      renderHeatmap(window._lastHmapData||{});
      el.blur();
    },400);
  });
}else{
  let _followClickTimer=null;
  $('hmap-follow-btn').addEventListener('click',function(){
    clearTimeout(_followClickTimer);
    _followClickTimer=setTimeout(()=>{
      if(!FOLLOW.length){editFollowSymbols();this.blur();return;}
      FOLLOW_ON=!FOLLOW_ON;
      saveFollowSymbols(FOLLOW);
      DOM.hmapGrid.innerHTML='';
      renderHeatmap(window._lastHmapData||{});
      this.blur();
    },180);
  });
  $('hmap-follow-btn').addEventListener('dblclick',function(e){
    e.preventDefault();
    clearTimeout(_followClickTimer);
    editFollowSymbols();
    this.blur();
  });
}
$('journal-open-btn').addEventListener('click',()=>{
  if(DOM.journalFrame.src==='about:blank')DOM.journalFrame.src='/journal';
  DOM.journalOverlay.classList.add('on');
  document.body.style.overflow='hidden';
});
function _focusParentBody(){try{window.focus();document.body.tabIndex=-1;document.body.style.outline='none';document.body.focus({preventScroll:true});}catch(e){}}
function closeJournal(){DOM.journalOverlay.classList.remove('on');if(!DOM.overlay.classList.contains('on'))document.body.style.overflow='';_focusParentBody();}
DOM.journalOverlay.addEventListener('click',e=>{if(e.target===DOM.journalOverlay)closeJournal();});
// POPUP — tab activation (dùng chung cho cả 3 header)
function _activateTab(tab){
  _tab=tab;
  // Desktop tabs
  DOM.popupCtabs.querySelectorAll('.ctab').forEach(b=>b.classList.toggle('on',b.dataset.tab===tab));
  // Mobile portrait tabs
  DOM.mobTabRow.querySelectorAll('.mob-tab-btn').forEach(b=>b.classList.toggle('on',b.dataset.tab===tab));
  // Mobile landscape tabs
  DOM.mobLandTabs.querySelectorAll('.mob-land-tab').forEach(b=>b.classList.toggle('on',b.dataset.tab===tab));
  // Panels
  TABS_ALL.forEach(t=>document.getElementById('panel-'+t).classList.toggle('on',t===tab));
  // Lazy iframes / KQKD
  if(IFRAME_LAZY[tab]){const f=$('iframe-'+tab);if(f&&f.src==='about:blank')f.src=IFRAME_LAZY[tab](_sym);}
  else if(tab==='kqkd')_kqkdLoad(_sym,1);else if(tab==='news')_tsLoadNews(false,'pop');
  // Scroll active tab into view (portrait)
  if(IS_MOBILE()&&!IS_LANDSCAPE()){
    const activeBtn=DOM.mobTabRow.querySelector('.mob-tab-btn.on');
    if(activeBtn)activeBtn.scrollIntoView({behavior:'smooth',block:'nearest',inline:'center'});
  }
  // Scroll active tab into view (landscape)
  if(IS_MOBILE()&&IS_LANDSCAPE()){
    const activeBtn=DOM.mobLandTabs.querySelector('.mob-land-tab.on');
    if(activeBtn)activeBtn.scrollIntoView({behavior:'smooth',block:'nearest',inline:'center'});
  }
}
// Event delegation — desktop tabs
DOM.popupCtabs.addEventListener('click',e=>{const btn=e.target.closest('.ctab');if(btn)_activateTab(btn.dataset.tab);});
// Event delegation — mobile portrait tabs
DOM.mobTabRow.addEventListener('click',e=>{const btn=e.target.closest('.mob-tab-btn');if(btn)_activateTab(btn.dataset.tab);});
// Event delegation — mobile landscape tabs
DOM.mobLandTabs.addEventListener('click',e=>{const btn=e.target.closest('.mob-land-tab');if(btn)_activateTab(btn.dataset.tab);});
// POPUP OPEN / CLOSE
function _updateSymDisplay(sym){
  DOM.ptitle.textContent=sym;
  DOM.mobPtitle.textContent=sym;
  DOM.mobLandSym.textContent=sym;
}
function _openPopup(){
  DOM.overlay.classList.add('on');
  document.body.style.overflow='hidden';document.documentElement.style.overflow='hidden';
  DOM.edgeZone.classList.add('on');
  // Portrait: show float close
  if(IS_MOBILE()&&!IS_LANDSCAPE())
    DOM.mobClose.style.display='flex';
  else
    DOM.mobClose.style.display='none';
}
function openChart(sym,tab='chart'){
  _resetPopupChrome();
  _sym=sym.toUpperCase().trim();_tab=tab;
  _updateSymDisplay(_sym);
  TABS_ALL.forEach(t=>{const f=$('iframe-'+t);if(f)f.src='about:blank';});
  _activateTab(tab);
  _openPopup();
  setTimeout(()=>DOM.pbox.focus(),0);
  DOM.popupSearch.value='';DOM.mobSearch.value='';DOM.mobLandSearch.value='';
}
function closePopup(){
  const pbox=DOM.pbox;
  _resetPopupChrome();
  pbox.style.visibility='hidden';
  TABS_ALL.forEach(t=>{const f=$('iframe-'+t);if(f)f.src='about:blank';});
  pbox.style.animation='none';
  DOM.overlay.classList.remove('on');
  document.body.style.overflow='';document.documentElement.style.overflow='';
  DOM.edgeZone.classList.remove('on');
  DOM.mobClose.style.display='none';
  _focusParentBody();
  requestAnimationFrame(()=>{pbox.style.visibility='';pbox.style.animation='';_focusParentBody();});
}
// Close buttons
$('popup-close-btn').addEventListener('click',closePopup);
DOM.mobClose.addEventListener('click',closePopup);
$('mob-land-close').addEventListener('click',closePopup);
DOM.overlay.addEventListener('click',e=>{if(e.target===DOM.overlay)closePopup();});
// Search bindings
_bindSearch(DOM.popupSearch,sym=>openChart(sym));
_bindSearch(DOM.mobSearch,sym=>openChart(sym));
_bindSearch(DOM.mobLandSearch,sym=>openChart(sym));
// Mobile swipe right to close
if(IS_MOBILE()){
  let _swX=0,_swDir='',_swFired=false;
  DOM.pbox.addEventListener('touchstart',e=>{
    if(!DOM.overlay.classList.contains('on'))return;
    if(e.touches[0].clientX>40)return;
    _swX=e.touches[0].clientX;_swDir='';_swFired=false;
  },{passive:true});
  DOM.pbox.addEventListener('touchmove',e=>{
    if(_swFired)return;
    const dx=e.touches[0].clientX-_swX;
    if(!_swDir&&Math.abs(dx)>10)_swDir='h';
    if(_swDir==='h'&&dx>50){_swFired=true;closePopup();}
  },{passive:true});
}
// Orientation change
window.addEventListener('orientationchange',()=>{
  setTimeout(()=>{
    if(DOM.overlay.classList.contains('on')){
      if(IS_MOBILE()&&!IS_LANDSCAPE())
        DOM.mobClose.style.display='flex';
      else
        DOM.mobClose.style.display='none';
    }
  },300);
});
// Keyboard
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'){if($('ts-nmod')?.classList.contains('on'))return;if(DOM.overlay.classList.contains('on')){closePopup();return;}}
  if(e.key==='Escape'&&DOM.journalOverlay.classList.contains('on')){closeJournal();return;}
});
// Nhóm mã dùng chung cho sidebar CHART (TRADING, VN30, nhóm ngành...) — tên biến giữ nguyên lịch sử.
const _hvGroups=[];
(function(){
  _hvGroups.push({name:'TRADING',syms:TS_POOL});
  _hvGroups.push({name:'VN30',syms:HMAP_COLS[0].groups[0].syms});
  HMAP_COLS.forEach(cd=>cd.groups.forEach(g=>{if(g.name!=='VN30')_hvGroups.push({name:g.name,syms:g.syms});}));
})();
// Helper đọc window._lastHmapData, dùng cho NHÓM NGÀNH (sidebar CHART).
function _symDisplayFields(sym,data){
  const entry=(data||window._lastHmapData||{})[sym];
  const pct=entry&&typeof entry.pct==='number'?entry.pct:null;
  const price=entry&&typeof entry.price==='number'?fmtP(entry.price):'—';
  const pctStr=pct!==null?(pct>=0?'+':'')+pct.toFixed(1)+'%':'—';
  const color=pct===null?'var(--muted)':pct>0?'var(--green)':pct<0?'var(--red)':'#ca8a04';
  return{pct,price,pctStr,color};
}
// Bù giá on-demand cho mã lẻ hiển thị trên sidebar nhưng không có trong window._lastHmapData (mã
// người dùng tự thêm ngoài TS_POOL_CONFIG/HMAP_COLS_CONFIG) — trước đây các mã này luôn hiện "--".
// _extraQuoteAsked: nhớ lần gọi gần nhất theo mã, khớp TTL cache server EXTRA_QUOTE_TTL_SEC=20s.
const _extraQuoteAsked=new Map();
const _EXTRA_QUOTE_MIN_INTERVAL=20000;
async function _lgFillMissingQuotes(force=false){
  if(!force&&(!DOM.lgSidebar||!DOM.lgSidebar.classList.contains('on')))return;
  const now=Date.now(),missing=[],seen=new Set();
  _lgGetGroups().flatMap(g=>g.syms).forEach(sym=>{
    if(!sym||seen.has(sym))return;
    seen.add(sym);
    if(window._mainHmapKeys && window._mainHmapKeys.has(sym)) return; // Có trong Heatmap chính rồi, không cần bù
    if(now-(_extraQuoteAsked.get(sym)||0)<_EXTRA_QUOTE_MIN_INTERVAL)return; // vừa hỏi gần đây, chờ thêm
    missing.push(sym);
  });
  if(!missing.length)return;
  missing.forEach(sym=>_extraQuoteAsked.set(sym,now));
  try{
    const j=await fetch('/api/quote_extra?syms='+encodeURIComponent(missing.join(','))).then(r=>r.json());
    const data=j.data||{};
    if(Object.keys(data).length){
      const old=Object.assign({},window._lastHmapData||{}),entries=Object.entries(data);
      window._lastHmapData=Object.assign({},window._lastHmapData,data);
      if(entries.some(([s])=>!old[s]?.price))_lgRenderList();
      if(window._lastIdxRes)renderIndices(window._lastIdxRes);
      entries.forEach(([s,it],i)=>setTimeout(()=>_patchHeatmapCell(s,it.price||0,it.pct||0,0,old[s]?.price),(i/entries.length)*Math.max(600,(HMAP_TTL-1.2)*1000)+Math.random()*150));
    }
  }catch(e){console.error('_lgFillMissingQuotes:',e);}
}
function _sortSymsByMode(syms,mode='pct'){
  if(mode==='custom')return[...syms];
  if(mode==='alpha')return[...syms].sort((a,b)=>a.localeCompare(b));
  if(mode==='rs')return[...syms].sort((a,b)=>(_strengthTodayMap.get(b)?.rs??-1)-(_strengthTodayMap.get(a)?.rs??-1)||a.localeCompare(b));
  const d=window._lastHmapData||{};
  return[...syms].sort((a,b)=>{
    const ea=d[String(a||'').toUpperCase()],eb=d[String(b||'').toUpperCase()];
    const pa=Number(ea?.pct),pb=Number(eb?.pct);
    return (Number.isFinite(pb)?pb:-999)-(Number.isFinite(pa)?pa:-999)||a.localeCompare(b);
  });
}
// CHART — SIDEBAR NHÓM NGÀNH / FAVORITE (overlay, không đụng logic vẽ chart)
const LG_FAVORITE_KEY='dashboard_favorite_symbols';
let LG_FAVORITES=_lgLoadFavorites();
function _lgLoadFavorites(){
  try{return JSON.parse(localStorage.getItem(LG_FAVORITE_KEY)||'[]').filter(Boolean).map(s=>String(s).toUpperCase());}catch(e){return[];}
}
function _lgSaveFavorites(){
  try{localStorage.setItem(LG_FAVORITE_KEY,JSON.stringify(LG_FAVORITES));}catch(e){}
  _chartSyncChannel?.postMessage({type:'FAVORITE_SYNC'});
}
// Đẩy các mã đang có trong FOLLOW lên đầu, giữ nguyên thứ tự tương đối còn lại
function _lgFollowFirstOrder(syms){
  const inFollow=syms.filter(s=>FOLLOW.includes(s));
  const rest=syms.filter(s=>!FOLLOW.includes(s));
  return [...inFollow,...rest];
}
// Chèn mã mới vào LG_FAVORITES: mã FOLLOW chèn cuối khối Follow (đầu danh sách), mã khác thêm cuối danh sách. Dùng chung cho sync Follow, bấm sao, nhập nhanh.
function _lgInsertFavorite(sym){
  if(FOLLOW.includes(sym)){
    let pos=0;while(pos<LG_FAVORITES.length&&FOLLOW.includes(LG_FAVORITES[pos]))pos++;
    LG_FAVORITES.splice(pos,0,sym);
  }else{
    LG_FAVORITES.push(sym);
  }
}
// Danh sách FOLLOW tự động được gắn ⭐ (thêm vào FAVORITE), xếp thành khối ở đầu danh sách. Không tự bỏ sao nếu người dùng gỡ mã khỏi FOLLOW hoặc tự tay bỏ sao trong FAVORITE.
function _lgSyncFollowIntoFavorites(){
  let changed=false;
  FOLLOW.forEach(sym=>{
    if(!LG_FAVORITES.includes(sym)){_lgInsertFavorite(sym);changed=true;}
  });
  const reordered=_lgFollowFirstOrder(LG_FAVORITES);
  if(reordered.join(',')!==LG_FAVORITES.join(',')){LG_FAVORITES=reordered;changed=true;}
  if(changed){_lgSaveFavorites();if(DOM.lgList)_lgRenderList();}
}
_lgSyncFollowIntoFavorites();
function _lgToggleFavorite(sym){
  sym=String(sym||'').toUpperCase();if(!sym)return;
  const i=LG_FAVORITES.indexOf(sym);
  if(i===-1)_lgInsertFavorite(sym);
  else LG_FAVORITES.splice(i,1);
  _lgSaveFavorites();_lgRenderList();
  _lgUpdateChartFavBtn();
}
// Nút ⭐ trên toolbar chart: thêm/bỏ FAVORITE cho mã đang xem mà không cần mở sidebar, dùng chung LG_FAVORITES/_lgToggleFavorite.
function _lgUpdateChartFavBtn(){
  if(!DOM.liteFavBtn)return;
  const on=LG_FAVORITES.includes((_liteSymbol||'').toUpperCase());
  DOM.liteFavBtn.classList.toggle('on',on);
  DOM.liteFavBtn.textContent=on?'★':'☆';
}
DOM.liteFavBtn?.addEventListener('click',()=>{
  if(!_liteSymbol)return;
  _lgToggleFavorite(_liteSymbol);
});
function _lgReorderFavorite(dragSym,targetSym){
  // Không cho kéo-thả qua ranh giới giữa khu vực FOLLOW và khu vực FAVORITE thường — hai khu vực này phải luôn phân khai rõ, chỉ sắp xếp lại được trong cùng khu vực.
  if(FOLLOW.includes(dragSym)!==FOLLOW.includes(targetSym))return;
  const from=LG_FAVORITES.indexOf(dragSym);if(from===-1)return;
  LG_FAVORITES.splice(from,1);
  let to=LG_FAVORITES.indexOf(targetSym);if(to===-1)to=LG_FAVORITES.length;
  LG_FAVORITES.splice(to,0,dragSym);
  _lgSaveFavorites();_lgRenderList();
}
const LG_GROUP_ORDER_KEY='scanner_lg_group_order_v1';
function _lgLoadGroupOrder(){try{return JSON.parse(localStorage.getItem(LG_GROUP_ORDER_KEY)||'[]');}catch{return[];}}
function _lgSaveGroupOrder(o){
  try{localStorage.setItem(LG_GROUP_ORDER_KEY,JSON.stringify(o));}catch(e){}
  _chartSyncChannel?.postMessage({type:'FAVORITE_SYNC'});
}
function _lgReorderGroup(fromName,toName){
  const names=_lgGetGroups().map(g=>g.name);
  const f=names.indexOf(fromName),t=names.indexOf(toName);
  if(f===-1||t===-1||f===t)return;
  names.splice(f,1);names.splice(t,0,fromName);
  _lgSaveGroupOrder(names);
  _lgRenderList();
}
let _lgSortModes=new Map(),_lgActiveGroupName=null,_lgActiveSym='',_lgDragSym=null,_lgDragGroup=null,_lgDragOverEl=null;
function _lgGetGroups(){
  const all=[
    {name:'FAVORITE',syms:LG_FAVORITES,isFavorite:true},
    {name:'SIGNAL',syms:[..._sigTodayMap.keys()]},
    {name:'MOMENTUM',syms:[..._momentumTodayMap.keys()]},
    {name:'SỨC MẠNH',syms:[..._strengthTodayMap.keys()],isStrength:true},
    {name:'ATTENT',syms:[..._attentTodayMap.keys()]},
    {name:'BREAKVOL',syms:[..._breakvolTodayMap.keys()]},
    {name:'QUỐC TẾ',syms:['GOLD','BTC','DJI','DXY','WTI','BRENT','USDVND']},
    ..._hvGroups
  ];
  const ord=_lgLoadGroupOrder();
  if(!ord.length)return all;
  const map=new Map(all.map(g=>[g.name,g]));
  const res=[];
  ord.forEach(n=>{if(map.has(n)){res.push(map.get(n));map.delete(n);}});
  return[...res,...map.values()];
}
function _lgDefaultSortMode(g){return g&&g.isFavorite?'custom':(g&&g.isStrength?'rs':'pct');}
function _lgSortModeFor(g){return _lgSortModes.get(g.name)||_lgDefaultSortMode(g);}
function _lgSortLabel(g){const m=_lgSortModeFor(g);return m==='custom'?'≡':(m==='alpha'?'A↕Z':m==='rs'?'RS↕':'%↕');}
function _lgNextSortMode(g){
  const m=_lgSortModeFor(g);
  if(g.isFavorite) {
     _lgSortModes.set(g.name, m==='custom'?'pct':(m==='pct'?'alpha':(m==='alpha'?'rs':'custom')));
  } else {
     _lgSortModes.set(g.name, m==='pct'?'alpha':(m==='alpha'?'rs':'pct'));
  }
}
function _lgSortSyms(syms,g){
  return _sortSymsByMode(syms,_lgSortModeFor(g));
}
function _lgSymRow(sym,draggable,g=null){
  const{price,pctStr,color}=_symDisplayFields(sym);
  const isStrength=!!(g&&g.isStrength);
  const rs=_strengthTodayMap.get(sym)?.rs;
  const rightValue=isStrength&&Number.isFinite(Number(rs))?Math.round(Number(rs)):price;
  const starred=LG_FAVORITES.includes(sym);
  const isFollow=FOLLOW.includes(sym);
  return `<div class="lg-sym-item${isFollow?' lg-follow':''}${sym===_lgActiveSym?' on':''}" data-sym="${sym}"${draggable?' draggable="true"':''}>`
    +`<span class="lg-star${starred?' on':''}" data-star="${sym}" title="Thêm/bỏ khỏi Favorite">${starred?'★':'☆'}</span>`
    +`<span class="lg-sym-name">${sym}</span>`
    +`<span class="lg-sym-pct" style="color:${color}">${pctStr}</span>`
    +`<span class="lg-sym-price">${rightValue}</span></div>`;
}
let _lgLastRenderKey='';
function _lgRenderList(){
  if(!DOM.lgList)return;
  const groups=_lgGetGroups(), curG=groups.find(g=>g.name===_lgActiveGroupName);
  const curKey=_lgActiveGroupName+'|'+_lgActiveSym+'|'+(curG?_lgSortSyms(curG.syms,curG).join(','):'')+'|'+(curG?_lgSortModeFor(curG):'')+'|'+LG_FAVORITES.join(',')+'|'+groups.map(g=>g.name).join(';');
  if(DOM.lgList.children.length && curKey===_lgLastRenderKey) return _lgFillMissingQuotes();
  _lgLastRenderKey=curKey;
  DOM.lgList.innerHTML=groups.map(g=>{
    const open=g.name===_lgActiveGroupName;
    let body='';
    if(open){
      if(!g.syms.length)body='<div class="lg-empty-hint">Chưa có mã nào</div>';
      else body=_lgSortSyms(g.syms,g).map(s=>_lgSymRow(s, !!g.isFavorite && _lgSortModeFor(g)==='custom', g)).join('');
    }
    const addBtn=(g.isFavorite&&open)?'<button type="button" class="lg-add-btn" data-add-fav title="Nhập nhanh nhiều mã vào FAVORITE">+</button>':'';
    const sortBtn=(open)?`<button type="button" class="lg-sort-btn" data-sort-toggle="${g.name}" title="Đổi kiểu sắp xếp">${_lgSortLabel(g)}</button>`:'';
    return `<div class="lg-group${open?' open':''}" data-group="${g.name}">`
      +`<div class="lg-ghdr" data-ghdr="${g.name}" draggable="true"><span>${g.name}${g.isFavorite?' ('+g.syms.length+')':''}</span><span class="lg-ghdr-right">${addBtn}${sortBtn}<span class="lg-caret">▸</span></span></div>`
      +`<div class="lg-symlist">${body}</div></div>`;
  }).join('');
  _lgFillMissingQuotes();
}
function _lgQuickAddFavorites(){
  const raw=prompt('Nhập các mã muốn thêm vào FAVORITE, cách nhau bằng dấu phẩy hoặc khoảng trắng:','');
  if(raw===null)return;
  const syms=parseFollowSymbols(raw);
  if(!syms.length)return;
  let changed=false;
  syms.forEach(sym=>{
    if(LG_FAVORITES.includes(sym))return;
    _lgInsertFavorite(sym);
    changed=true;
  });
  if(changed){_lgSaveFavorites();_lgRenderList();}
}
DOM.lgToggleBtn?.addEventListener('click',e=>{
  e.stopPropagation();
  DOM.lgSidebar.classList.toggle('on');
  if(DOM.lgSidebar.classList.contains('on')){
    _lgActiveSym=_liteSymbol||_lgActiveSym;
    if(!_lgActiveGroupName)_lgActiveGroupName='FAVORITE';
    _lgRenderList();
  }
});
const _foreignHistCache=new Map();
const _fmtT=v=>{if(!v||!isFinite(v))return '0T';const t=v/1e9;return (Math.abs(t)>=10?t.toFixed(1):t.toFixed(2))+'T';};
const _isIdx=s=>/^(VNINDEX|VN30|HNX|HNX30|UPCOM|VN100|VNMID|VNSML|VNALL|VNX50|VNFIN|VNFINLEAD|VNREAL|GOLD|GOL|GOD|XAU|VANG|BTC|BITCOIN|DJI|US30|DOWJONES|DXY|WTI|USOIL|BRENT|UKOIL|USDVND)$/i.test(s)||s.includes('INDEX');
function _renderForeign10dChart(sym,rows,liveNet,dDate){
  const svg=$('ts-f-chart');if(!svg)return;
  const isIdx=_isIdx(sym),list=(rows||[]).filter(r=>r.date),lastD=list.length?list[list.length-1].date.slice(0,10):'',curD=dDate?String(dDate).slice(0,10):'',m=new Map(list.map(r=>[r.date.slice(0,10),+r.netVal||0]));
  if(!isIdx&&list.length&&curD&&curD>=lastD&&liveNet!=null)m.set(curD,liveNet);const data=[...m].slice(-10).map(([d,v])=>({d,v}));
  if(!data.length){svg.innerHTML='';return;}
  const maxA=Math.max(...data.map(d=>Math.abs(d.v)),1),mid=35,maxH=30,tip=$('ts-f-tip');
  svg.innerHTML=`<rect id="ts-f-band" y="2" width="20" height="66" fill="rgba(148,163,184,0.18)" rx="3" opacity="0"/>`+data.map((it,i)=>{const x=4+i*24,h=Math.min(maxH,Math.max(2,Math.round(Math.abs(it.v)/maxA*maxH))),y=it.v>=0?(mid-h):mid,c=it.v>0?'var(--green)':it.v<0?'var(--red)':'#94a3b8';return `<rect x="${x}" y="${y}" width="16" height="${h}" rx="2" fill="${c}"/>`;}).join('');
  svg.onmousemove=e=>{const r=svg.getBoundingClientRect(),i=Math.max(0,Math.min(data.length-1,Math.floor((e.clientX-r.left)*(250/r.width)/24))),it=data[i];if(!it||!tip)return;const dp=(it.d||'').split('-').reverse().join('/'),vT=(it.v/1e9).toFixed(2)+' tỷ',b=$('ts-f-band');tip.innerHTML=`<div>Ngày: <b>${dp}</b></div><div>Giá trị ròng: <b style="color:${it.v>=0?'var(--green)':'var(--red)'}">${(it.v>0?'+':'')+vT}</b></div>`;tip.style.display='block';tip.style.top='2px';if(i<=4){tip.style.left=(4+i*24+26)+'px';tip.style.right='auto';}else{tip.style.right=(250-(4+i*24)+10)+'px';tip.style.left='auto';}if(b){b.setAttribute('x',4+i*24-2);b.setAttribute('opacity','1');}};
  svg.onmouseleave=()=>{if(tip)tip.style.display='none';const b=$('ts-f-band');if(b)b.setAttribute('opacity','0');};
}
const _FUND_F=[['pe','P/E'],['pb','P/B'],['roa','ROA','%'],['roe','ROE','%'],['eps','EPS','loc'],['beta','Beta'],['ff','Float','%'],['fo','SH NN','%'],['cap','Vốn hóa','T'],['nm','Biên LNR','%']];
const _fundFmt=(r,k,u)=>{const v=r?.[k];return v==null?'—':(u==='loc'?v.toLocaleString('en-US'):u==='T'?v.toLocaleString('en-US')+'T':v+(u||''));};
const _kqkdFundCells=r=>_FUND_F.map(([k,l,u])=>`<div class="ts-kfc"><span>${l}:</span><b>${_fundFmt(r,k,u)}</b></div>`).join('');
function _updateStockFund(sym){
  const c=(window._stockFundCache??={})[sym],bl=(window._stockBlCache??={})[sym],setBL=t=>{const b=$('ts-bl-body');if(b)b.textContent=t||'Chưa có dữ liệu lĩnh vực kinh doanh.';},setR=r=>{
    _FUND_F.forEach(([k,,u])=>{const e=$('ts-f-'+k);if(e)e.textContent=_fundFmt(r,k,u);});
    document.querySelectorAll('.ts-kfund').forEach(kf=>{if(kf.dataset.sym===sym)kf.innerHTML=_kqkdFundCells(r);});
  };
  if(c&&c!=='loading'){setR(c);setBL(bl);return;}
  if(c==='loading')return;
  setR({});setBL('');window._stockFundCache[sym]='loading';
  fetch('/api/stock_info/'+encodeURIComponent(sym)).then(r=>r.json()).then(j=>{const res=(j&&j.ok&&j.ratios)?j.ratios:{};window._stockFundCache[sym]=res;if(j?.bl)(window._stockBlCache??={})[sym]=j.bl;if(_liteSymbol===sym||_sym===sym){setR(res);if(_liteSymbol===sym)setBL(j?.bl);}}).catch(()=>{window._stockFundCache[sym]={};});
}
function _updateTradeSidebar(d){
  if(!DOM.tsSidebar||!DOM.tsSidebar.classList.contains('on'))return;
  const sym=_liteSymbol, name=d?.name||sym, ex=d?.ex?(d.ex==='HOSE'?'HSX':d.ex):'HSX', isIdx=_isIdx(sym);
  if(_tsTab==='news'&&_NEWS_ST.ts.sym!==(sym||'MARKET').toUpperCase())_tsLoadNews(false);
  const rowLim=$('ts-ceil')?.closest('.ts-row'),rowVal=$('ts-val-str')?.closest('.ts-row'),secDepth=$('ts-depth-body')?.closest('.ts-sec'),secActive=$('ts-bar-bu')?.closest('.ts-sec'),rowFRow=$('ts-f-buy')?.closest('.ts-row'),secFund=$('ts-sec-fund'),secBl=$('ts-sec-bl'),secKqkd=$('ts-sec-kqkd');
  if(rowLim)rowLim.style.display=isIdx?'none':'';if(rowVal)rowVal.style.display=isIdx?'none':'';if(secDepth)secDepth.style.display=isIdx?'none':'';if(secActive)secActive.style.display=isIdx?'none':'';if(rowFRow)rowFRow.style.display='';if(secFund)secFund.style.display=isIdx?'none':'';if(secBl)secBl.style.display=isIdx?'none':'';if(secKqkd)secKqkd.style.display=isIdx?'none':'';if(isIdx)$('ts-kmod')?.classList.remove('on');if(!isIdx&&sym){_updateStockFund(sym);if($('ts-kqkd-body')?.style.display!=='none'||$('ts-kmod')?.classList.contains('on'))_kqkdLoad(sym);}
  const nameEl=$('ts-name'), subEl=$('ts-sub'), pEl=$('ts-price'), chgEl=$('ts-chg');
  if(nameEl&&(nameEl.dataset.s!==sym||nameEl.textContent!==name)){
    nameEl.dataset.s=sym;nameEl.textContent=name;nameEl.title=name;nameEl.classList.remove('scrolling');nameEl.style.removeProperty('--ts-scroll');
    const wrapW=nameEl.parentElement?.clientWidth||175, diff=nameEl.scrollWidth-wrapW;
    if(diff>4){nameEl.style.setProperty('--ts-scroll',`-${diff+4}px`);nameEl.classList.add('scrolling');}
  }
  const p=d?.price||0,pct=d?.pct||0,refP=d?.ref||(p&&isFinite(pct)&&pct!==-100?Math.round((p/(1+pct/100))*100)/100:0),ceilP=d?.ceil||0,floorP=d?.floor||0;
  const c=(ceilP&&p>=ceilP-0.01)?'#9333ea':(floorP&&p<=floorP+0.01)?'#06b6d4':pct>0?'var(--green)':pct<0?'var(--red)':'#ca8a04', chg=p&&refP?Math.round((p-refP)*100)/100:0;
  if(pEl){pEl.textContent=p?p.toFixed(2):'---';pEl.style.color=c;}
  if(subEl)subEl.innerHTML=isIdx?'<b>INDEX</b>':`<b>${sym}:${ex}</b>`;
  if(chgEl){chgEl.innerHTML=`${(chg>0?'+':'')+chg.toFixed(2)} <span style="font-weight:400">/</span> ${(pct>=0?'+':'')+pct.toFixed(2)}%`;chgEl.style.color=c;}
  if(!d){
    $('ts-depth-body').innerHTML='<tr><td colspan="4" style="text-align:center;padding:12px;color:var(--text-dim)">Đang tải...</td></tr>';
    $('ts-vol-total').textContent='—';$('ts-bar-bu').style.width='50%';$('ts-bar-sd').style.width='50%';$('ts-vol-bu').textContent='—';$('ts-vol-sd').textContent='—';
    $('ts-f-buy').textContent='—';$('ts-f-sell').textContent='—';const ne=$('ts-f-net');if(ne){ne.textContent='—';ne.className='';}$('ts-f-chart').innerHTML='';
    const oe=$('ts-open'),he=$('ts-high'),le=$('ts-low'),vp=$('ts-vol-pct'),vs=$('ts-val-str');$('ts-ref').textContent='—';$('ts-ceil').textContent='—';$('ts-floor').textContent='—';if(oe){oe.textContent='—';oe.className='';}if(he){he.textContent='—';he.className='';}if(le){le.textContent='—';le.className='';}if(vp){vp.textContent='—';vp.className='';}if(vs)vs.textContent='—';
    fetch('/api/quote_extra?syms='+encodeURIComponent(sym)).then(r=>r.json()).then(j=>{if(j.data?.[sym]){window._lastHmapData=Object.assign(window._lastHmapData||{},j.data);if(DOM.tsSidebar?.classList.contains('on')&&_liteSymbol===sym)_updateTradeSidebar(j.data[sym]);}}).catch(()=>{});return;
  }
  const cP=v=>!v?'':(ceilP&&v>=ceilP-0.01)?'ts-purple':(floorP&&v<=floorP+0.01)?'ts-cyan':(refP&&Math.abs(v-refP)<0.005)?'ts-yellow':v>refP?'ts-green':'ts-red';
  const oEl=$('ts-open'),hEl=$('ts-high'),lEl=$('ts-low');$('ts-ref').textContent=refP?refP.toFixed(2):'—';$('ts-ceil').textContent=ceilP?ceilP.toFixed(2):'—';$('ts-floor').textContent=floorP?floorP.toFixed(2):'—';if(oEl){oEl.textContent=d.open?d.open.toFixed(2):'—';oEl.className=cP(d.open);}if(hEl){hEl.textContent=d.high?d.high.toFixed(2):'—';hEl.className=cP(d.high);}if(lEl){lEl.textContent=d.low?d.low.toFixed(2):'—';lEl.className=cP(d.low);}
  const maxV=Math.max(d.b1v||0,d.b2v||0,d.b3v||0,d.a1v||0,d.a2v||0,d.a3v||0,1);
  const bgB=v=>`background:linear-gradient(to left,rgba(220,38,38,0.12) ${Math.round((v||0)/maxV*100)}%,transparent 0%)`;
  const bgA=v=>`background:linear-gradient(to right,rgba(220,38,38,0.12) ${Math.round((v||0)/maxV*100)}%,transparent 0%)`;
  $('ts-depth-body').innerHTML=[[d.b1v,d.b1,d.a1,d.a1v],[d.b2v,d.b2,d.a2,d.a2v],[d.b3v,d.b3,d.a3,d.a3v]].map(r=>`<tr><td style="${bgB(r[0])}">${r[0]?(r[0]).toLocaleString('en-US'):'—'}</td><td class="${cP(r[1])}">${r[1]?Number(r[1]).toFixed(2):'—'}</td><td class="${cP(r[2])}">${r[2]?Number(r[2]).toFixed(2):'—'}</td><td style="${bgA(r[3])}">${r[3]?(r[3]).toLocaleString('en-US'):'—'}</td></tr>`).join('');
  const bu=d.bu||0,sd=d.sd||0,hasB=(bu+sd)>0,tot=d.volume||(bu+sd)||0,buPct=hasB?Math.round(bu/(bu+sd)*100):50;
  $('ts-vol-total').textContent=(tot).toLocaleString('en-US');$('ts-bar-bu').style.width=buPct+'%';$('ts-bar-sd').style.width=(100-buPct)+'%';$('ts-vol-bu').textContent=hasB?`${buPct}%`:'—';$('ts-vol-sd').textContent=hasB?`${100-buPct}%`:'—';
  const mb=(_marketBundle||window._marketBundle)?.[sym],vf=(_liteVolForecast?.symbol===sym?_liteVolForecast:null)||mb?.vol_forecast,cds=((_liteTf||'1D')==='1D'&&window._liteChartCurrentSymbol===sym)?_liteData:mb?.candles,v=((_liteTf||'1D')==='1D'&&window._liteChartCurrentSymbol===sym)?_liteVolumeData:mb?.volume;
  const pV=v?.length>1?(v[v.length-2]?.value||v[v.length-2]?.[1]||0):0,p1=vf?.ratio_prev?Math.round((vf.ratio_prev-1)*100):(pV&&tot?Math.round((tot/pV-1)*100):null);
  const a50=v?.length>1?(()=>{const sl=v.slice(Math.max(0,v.length-51),v.length-1).map(x=>x?.value||x?.[1]||0);return sl.length?sl.reduce((a,b)=>a+b,0)/sl.length:0;})():0,p2=vf?.ratio_ma50?Math.round((vf.ratio_ma50-1)*100):(a50&&tot?Math.round((tot/a50-1)*100):null),vp=$('ts-vol-pct');
  if(vp)vp.innerHTML=`${p1!=null?`<b class="${p1>0?'ts-green':p1<0?'ts-red':'ts-yellow'}">${p1>=0?'+':''}${p1}%</b>`:'—'} / ${p2!=null?`<b class="${p2>0?'ts-green':p2<0?'ts-red':'ts-yellow'}">${p2>=0?'+':''}${p2}% TB</b>`:'—'}`;
  let av=((_liteTf||'1D')==='1D'&&window._liteChartCurrentSymbol===sym)?null:window._avCache?.[sym];if(!isIdx&&av==null&&cds?.length&&v?.length){let s=0,n=Math.min(20,cds.length);for(let i=cds.length-n;i<cds.length;i++)s+=(((v[i]?.value||v[i]?.[1]||0)*(cds[i]?.close||cds[i]?.[4]||0))/1e6);if(n)av=(window._avCache??={})[sym]=s/n;}
  const fT=x=>!Number.isFinite(x)?'--':(x>=10?Math.round(x):x.toFixed(1))+'T',curTv=(d.total_value?d.total_value/1e9:(tot*(p||d.ref||0)/1e6)),vs=$('ts-val-str');
  if(vs)vs.innerHTML=`<b>${fT(curTv)}</b> / <b>${fT(av)} TB</b>`;
  const fh=_foreignHistCache.get(sym),lastF=fh?.list?.[fh.list.length-1],fb=isIdx?(lastF?.buyVal||0):(d?.fbval||0),fs=isIdx?(lastF?.sellVal||0):(d?.fsval||0),net=isIdx?(lastF?.netVal??(fb-fs)):(fb-fs),netEl=$('ts-f-net');
  $('ts-f-buy').textContent=_fmtT(fb);$('ts-f-sell').textContent=_fmtT(fs);netEl.textContent=(net>0?'+':'')+_fmtT(net);netEl.className=net>0?'ts-green':net<0?'ts-red':'';
  const curD=d?.date?String(d.date).slice(0,10):'',exp=isIdx?(Date.now()-(fh?.ts||0)>300000):(curD&&fh?.dt?fh.dt!==curD:Date.now()-(fh?.ts||0)>43200000);if(!fh||exp){if(!fh){const sc=$('ts-f-chart');if(sc)sc.innerHTML='';}_foreignHistCache.set(sym,{list:fh?.list||[],ts:Date.now(),dt:curD});fetch('/api/stock_foreign_10d/'+encodeURIComponent(sym)).then(r=>r.json()).then(j=>{const list=j.data||[];_foreignHistCache.set(sym,{list,ts:Date.now(),dt:curD});if(DOM.tsSidebar?.classList.contains('on')&&_liteSymbol===sym){if(isIdx&&list.length){const lF=list[list.length-1],iB=lF.buyVal||0,iS=lF.sellVal||0,iN=lF.netVal??(iB-iS);$('ts-f-buy').textContent=_fmtT(iB);$('ts-f-sell').textContent=_fmtT(iS);netEl.textContent=(iN>0?'+':'')+_fmtT(iN);netEl.className=iN>0?'ts-green':iN<0?'ts-red':'';}_renderForeign10dChart(sym,list,isIdx?(list[list.length-1]?.netVal??net):net,d?.date);}}).catch(()=>{_foreignHistCache.delete(sym);});}
  if(fh?.list?.length)_renderForeign10dChart(sym,fh.list,net,d?.date);
}
// --- SIDEBAR & POPUP NEWS TAB ---
let _tsTab='trade',_tsModUrl='',_tsModTitle='';const _tsNewsCache=new Map(),_NEWS_ST={ts:{mode:'sym',cat:'all',sym:'',data:null},pop:{mode:'sym',cat:'all',sym:'',data:null}};
if($('panel-news')&&$('ts-pane-news'))$('panel-news').innerHTML=$('ts-pane-news').innerHTML.replace(/id="ts-/g,'id="pop-');
const _tsEsc=s=>String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const _tsSrc=(f,h)=>{const ext='<style>html,body{scrollbar-width:none;-ms-overflow-style:none}::-webkit-scrollbar{display:none}</style><script>addEventListener("keydown",e=>e.key==="Escape"&&parent.postMessage({type:"TS_NEWS_CLOSE"},"*"))<\/script>';f.setAttribute('sandbox','allow-scripts');f.srcdoc=h.includes('</body>')?h.replace('</body>',ext+'</body>'):h+ext;};
const _tsDoc=(f,h)=>_tsSrc(f,`<body style="font-family:system-ui;padding:24px;color:#475569;font-size:13px">${h}</body>`);
function _tsRenderNews(p='ts'){
  const st=_NEWS_ST[p],el=$(p+'-news-list'),bS=$(p+'-news-btn-sym'),bM=$(p+'-news-btn-mkt'),sym=((p==='pop'?_sym:_liteSymbol)||'').toUpperCase();
  if(bS){bS.textContent=sym?`Mã ${sym}`:'Theo mã';bS.classList.toggle('on',st.mode==='sym');}
  if(bM)bM.classList.toggle('on',st.mode==='mkt');
  $(p+'-news-cats')?.querySelectorAll('.ts-news-cat').forEach(b=>b.classList.toggle('on',b.dataset.cat===st.cat));
  if(!el)return;
  if(!st.data){el.innerHTML='<div class="ts-news-empty">Đang tải tin tức...</div>';return;}
  const raw=st.mode==='mkt'?(st.data.mkt_items||[]):(st.data.sym_items||[]);
  const list=st.cat==='all'?raw:raw.filter(it=>it.cat===st.cat);
  if(!list.length){el.innerHTML=st.mode==='sym'?`<div class="ts-news-empty">Chưa có tin gần đây cho <b>${_tsEsc(sym)}</b>.<br><button type="button" class="ts-news-mode" data-go-mkt="1" style="margin-top:6px;padding:0 8px">Xem Toàn thị trường</button></div>`:'<div class="ts-news-empty">Không có tin phù hợp bộ lọc.</div>';return;}
  const catL={dividends:'Cổ tức',earnings:'KQKD',macro:'Vĩ mô',corporate:'DN'},sCol={pos:'#16a34a',neg:'#dc2626'};
  const _ago=ts=>{if(!ts)return'';const d=Math.floor((Date.now()+252e5)/864e5)-Math.floor((ts+252e5)/864e5);if(d>0)return`${d} ngày trước`;const m=Math.floor((Date.now()-ts)/6e4);return m<1?'vừa xong':m<60?`${m} phút trước`:`${Math.floor(m/60)} giờ trước`;};
  const _clk='<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';
  el.innerHTML=list.map(it=>`<a class="ts-news-item" href="${_tsEsc(it.url)}" target="_blank" rel="noopener noreferrer"><div class="ts-news-m"><span class="ts-news-ml"><span class="ts-news-src">${_tsEsc(it.src)}</span>${it.ts?`<span class="ts-news-ago">${_clk}${_ago(it.ts)}</span>`:''}${it.time?`<span class="ts-news-dt">(${_tsEsc(it.time.replace(' ',' · '))})</span>`:''}</span><span>${_tsEsc(catL[it.cat]||'Tin')}</span></div><div class="ts-news-t">${sCol[it.sent]?`<span class="ts-news-dot" style="background:${sCol[it.sent]}"></span>`:''}${_tsEsc(it.title)}</div></a>`).join('');
}
function _tsLoadNews(force,p='ts'){
  if(p==='ts'&&(_tsTab!=='news'||!DOM.tsSidebar?.classList.contains('on')))return;
  if(p==='pop'&&!$('panel-news')?.classList.contains('on'))return;
  const st=_NEWS_ST[p],cur=()=>(p==='pop'?_sym:_liteSymbol||'MARKET').toUpperCase(),sym=cur()||'MARKET',c=_tsNewsCache.get(sym);
  if(!force&&c&&Date.now()-c.ts<180000){st.sym=sym;st.data=c.data;_tsRenderNews(p);return;}
  st.sym=sym;st.data=null;_tsRenderNews(p);
  fetch('/api/market_news?symbol='+encodeURIComponent(sym)+(force?'&force=1':'')).then(r=>r.json()).then(j=>{if(j?.ok){_tsNewsCache.set(sym,{ts:Date.now(),data:j});if(cur()===sym){st.data=j;_tsRenderNews(p);}}}).catch(()=>{if($(p+'-news-list'))$(p+'-news-list').innerHTML='<div class="ts-news-empty">Lỗi tải tin tức.</div>';});
}
function _tsSetTab(tab){
  _tsTab=tab==='news'?'news':'trade';
  $('ts-pane-trade').style.display=_tsTab==='trade'?'':'none';$('ts-pane-news').style.display=_tsTab==='news'?'':'none';
  $('ts-tabs')?.querySelectorAll('.ts-tab').forEach(b=>b.classList.toggle('on',b.dataset.tsTab===_tsTab));
  DOM.tsSidebar?.classList.toggle('ts-news-on',_tsTab==='news');
  if(_tsTab==='news')_tsLoadNews(false);
}
function _tsOpenNews(url,title,forceReader=false){
  const mod=$('ts-nmod'),frm=$('ts-nfrm'),rBtn=$('ts-nreader');if(!mod||!frm||!url)return;
  const _raw=u=>{rBtn?.classList.remove('on');frm.removeAttribute('sandbox');frm.removeAttribute('srcdoc');frm.src=u;};
  const _msg=h=>{rBtn?.classList.remove('on');_tsDoc(frm,h);};
  _tsModUrl=url;_tsModTitle=title||'Tin tức';if($('ts-nttl'))$('ts-nttl').textContent=_tsModTitle;if($('ts-nopen'))$('ts-nopen').href=url;
  mod.classList.add('on');
  if(!forceReader&&/\.pdf(\?|$)/i.test(url))return _raw(url);
  rBtn?.classList.toggle('on',forceReader);_tsDoc(frm,forceReader?'Đang tải chế độ đọc gọn...':'Đang mở bài viết...');
  fetch('/api/news_article?url='+encodeURIComponent(url)+(forceReader?'&force=1':'')).then(r=>r.json()).then(j=>{
    if(_tsModUrl!==url)return;
    if(j?.ok&&(j.kind==='pdf'||j.kind==='iframe'))return _raw(j.url||url);
    if(j?.ok&&j.html){rBtn?.classList.add('on');_tsSrc(frm,j.html);return;}
    _msg('Trang báo này chặn nhúng trực tiếp. Nhấn <b>Mở web ↗</b> ở góc trên để đọc.');
  }).catch(()=>{if(_tsModUrl===url)_msg('Không tải được nội dung. Nhấn <b>Mở web ↗</b> ở góc trên.');});
}
function _tsCloseNews(){const f=$('ts-nfrm');_tsModUrl='';$('ts-nmod')?.classList.remove('on');if(f){f.removeAttribute('sandbox');f.removeAttribute('srcdoc');f.src='about:blank';}if(DOM.overlay?.classList.contains('on'))DOM.pbox?.focus({preventScroll:true});else _focusParentBody();}
$('ts-tabs')?.addEventListener('click',e=>{const b=e.target.closest('.ts-tab');if(b)_tsSetTab(b.dataset.tsTab);});
['ts','pop'].forEach(p=>$(p==='ts'?'ts-pane-news':'panel-news')?.addEventListener('click',e=>{
  const t=e.target,a=t.closest('a.ts-news-item'),c=t.closest('.ts-news-cat'),st=_NEWS_ST[p];
  if(a&&!e.metaKey&&!e.ctrlKey&&!e.shiftKey){e.preventDefault();_tsOpenNews(a.getAttribute('href'),a.querySelector('.ts-news-t')?.textContent?.trim());}
  else if(t.id===p+'-news-btn-sym'){st.mode='sym';_tsRenderNews(p);}
  else if(t.id===p+'-news-btn-mkt'||t.dataset.goMkt){st.mode='mkt';_tsRenderNews(p);}
  else if(t.id===p+'-news-refresh')_tsLoadNews(true,p);
  else if(c){st.cat=c.dataset.cat;_tsRenderNews(p);}
}));
$('ts-nmod')?.addEventListener('click',e=>{if(e.target===e.currentTarget||e.target.id==='ts-nclose')_tsCloseNews();else if(e.target.id==='ts-nreader'&&_tsModUrl)_tsOpenNews(_tsModUrl,_tsModTitle,!$('ts-nreader')?.classList.contains('on'));});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){$('ts-nmod')?.classList.contains('on')&&_tsCloseNews();$('ts-kmod')?.classList.remove('on');}});
function _toggleTradeSidebar(){
  const on=DOM.tsSidebar.classList.toggle('on');DOM.liteChartFrame.classList.toggle('trade-sidebar-on',on);DOM.tsToggleBtn.classList.toggle('on',on);
  localStorage.setItem('dashboard_trade_sidebar',on?'1':'0');_liteApplyChartSizes();resizeLiteDrawCanvas();redrawLiteDrawings();
  if(on){_updateTradeSidebar(window._lastHmapData?.[_liteSymbol]);if(_tsTab==='news')_tsLoadNews(false);}
}
DOM.tsToggleBtn?.addEventListener('click',e=>{e.stopPropagation();_toggleTradeSidebar();});
$('ts-bl-toggle')?.addEventListener('click',()=>{const b=$('ts-bl-body'),a=$('ts-bl-arrow');if(!b)return;const open=b.style.display==='none';b.style.display=open?'block':'none';if(a)a.textContent=open?'▼':'▶';});
// --- KQKD SIDEBAR & MODAL (VNDirect financial_statements + SVG thuần) ---
const _KQKD_API='https://api-finfo.vndirect.com.vn/v4/financial_statements',_KQKD_CACHE=new Map(),_KQKD_ST={ky:'Q',n:8,sym:''};
const _KQKD_CODES='21001,21000,22100,23100,22110,22200,23800,23003,23000,32000,32100,33000,34000,12700,11100,11200,12500,11300,12100,11400,12200,12400,12440,13000,13110,13340,14000,14240,421100,421900,421701,88888,422900,423200,423300,423400,423500,412100,413300,411200,411400,411500,412300,700039,700043,412522,700044,621110,700046,700001,21440,21500,22195,22160';
const _kFmt=v=>v==null||!isFinite(v)?'—':(Math.abs(v)>=100?Math.round(v).toLocaleString('en-US'):Math.abs(v)>=10?v.toFixed(1):v.toFixed(2));
const _kLbl=(d,ky)=>ky==='Y'?d.slice(0,4):`Q${Math.ceil(+d.slice(5,7)/3)}/${d.slice(2,4)}`;
function _kqkdParse(rows){
  const o={};let mt=null;
  (rows||[]).forEach(x=>{if(x.numericValue==null)return;if(mt==null)mt=x.modelType;(o[x.fiscalDate]??={})[x.itemCode]=x.numericValue/1e9;});
  return {list:Object.keys(o).sort().map(d=>({d,v:o[d]})).filter(r=>r.v[12700]!=null||r.v[23003]!=null||r.v[21001]!=null||r.v[421701]!=null),mt:+mt};
}
function _kqkdLoai(mt,last){
  if(mt>=101&&mt<=103)return 'nh';if(mt>=89&&mt<=91)return 'ck';if(mt>=411&&mt<=413)return 'bh';
  const v=last?.v||{};if(v[421900]!=null&&v[421100]!=null)return 'nh';if(v[700044]!=null||v[621110]!=null)return 'ck';if(v[21440]!=null&&v[22195]!=null)return 'bh';return 'th';
}
async function _kqkdFetch(sym){
  if(_KQKD_CACHE.has(sym))return _KQKD_CACHE.get(sym);
  try{const ls=JSON.parse(localStorage.getItem('kqkd_v2_'+sym)||'null');if(ls&&Date.now()-ls.ts<86400000){_KQKD_CACHE.set(sym,ls.data);return ls.data;}}catch(e){}
  const y=new Date().getFullYear(),p=(async()=>{
    const qUrl=d=>`${_KQKD_API}?q=code:${encodeURIComponent(sym)}~reportType:${d}~itemCode:${_KQKD_CODES}&sort=fiscalDate:asc&size=5000`;
    const fJ=u=>fetch(u).then(r=>{if(!r.ok)throw new Error(r.status);return r.json();});
    const [rq,ry]=await Promise.all([fJ(qUrl(`QUARTER~fiscalDate:gte:${y-5}-01-01`)),fJ(qUrl(`ANNUAL~fiscalDate:gte:${y-10}-01-01`))]);
    const Q=_kqkdParse(rq?.data),Y=_kqkdParse(ry?.data),last=Q.list[Q.list.length-1]||Y.list[Y.list.length-1];
    const data={sym,loai:_kqkdLoai(Q.mt||Y.mt,last),Q:Q.list,Y:Y.list};
    if(Q.list.length||Y.list.length){
      const k='kqkd_v2_'+sym,val=JSON.stringify({ts:Date.now(),data});
      try{localStorage.setItem(k,val);}catch(e){
        try{const old=[];for(let i=0;i<localStorage.length;i++){const x=localStorage.key(i);if(x&&x.startsWith('kqkd_v2_')){const ts=JSON.parse(localStorage.getItem(x)||'{}').ts||0;old.push([ts,x]);}}
        old.sort((a,b)=>a[0]-b[0]).forEach(([ts,x],i)=>{if(Date.now()-ts>=86400000||i<Math.ceil(old.length/2))localStorage.removeItem(x);});
        localStorage.setItem(k,val);}catch(_){}
      }
    }
    return data;
  })().catch(e=>{_KQKD_CACHE.delete(sym);throw e;});
  _KQKD_CACHE.set(sym,p);return p;
}
function _kqkdSum4(R,i){
  if(_KQKD_ST.ky==='Y')return R[i]?.v||null;
  if(i<3)return null;const cur={},keys=Object.keys(R[i].v);
  keys.forEach(k=>{let s=0,ok=1;for(let j=i-3;j<=i;j++){if(R[j].v[k]==null){ok=0;break;}s+=R[j].v[k];}if(ok)cur[k]=s;});
  return cur;
}
function _kqkdSankeyGraph(S,full){
  const ky=_KQKD_ST.ky,R=ky==='Y'?S.Y:S.Q,n=R.length-1;if(n<0)return null;
  const v=_kqkdSum4(R,n),cu=_kqkdSum4(R,n-(ky==='Y'?1:4));if(!v)return null;
  const yoy=(a,b)=>(a!=null&&b!=null&&b>0)?(a-b)/b*100:null,dtLbl=ky==='Y'?R[n].d.slice(0,4):`4 quý (${_kLbl(R[n].d,'Q')})`;
  const N=[],L=[],add=(id,col,val,kind,ten,cur,prev,topRef)=>{const k=(kind==='lai'&&val<0)?'phi':kind;N.push({id,col,val:Math.max(0,val||0),hien:val||0,kind:k,ten,yy:yoy(cur??val,prev),bi:topRef>0&&kind==='lai'?((val||0)/topRef*100):null});};
  const link=(a,b,val,kind)=>{if(val>0)L.push({a,b,val,kind});};
  const bPrev=(ln,me,sp)=>cu?(sp?(cu[23000]??cu[23003]):(ln!=null?(cu[23003]??cu[23000]):cu[23000])):null;
  const end5=(pId,pVal,col,topR,ln,me,cT2)=>{
    const cdv=(ln!=null&&me!=null)?ln-me:0,sp=cdv>Math.abs(ln||0)*0.005,bot=sp?me:(ln??me??0),th=Math.max(0,pVal-(ln??bot)),cB=bPrev(ln,me,sp);
    add('ln',col,bot,'lai',sp?'LNST cty mẹ':'LNST',bot,cB,topR);
    if(th>0)add('th',col,th,'phi','Thuế',th,cT2!=null&&cu?.[23003]!=null?cT2-cu[23003]:null);
    if(sp)add('cd',col,cdv,'phi','CĐ thiểu số',cdv,cu?.[23003]!=null&&cu?.[23000]!=null?cu[23003]-cu[23000]:null);
    link(pId,'ln',Math.max(0,bot),'lai');if(th>0)link(pId,'th',th,'phi');if(sp)link(pId,'cd',cdv,'phi');
  };
  const san3=(top,mid,r,bot,cTop,cM,cB,l0,l1,l1r,l2,l2r)=>{
    add('top',0,top,'goc',l0,top,cTop);add('m',1,mid,'lai',l1,mid,cM,top);add('c',1,r,'phi',l1r,r,cTop!=null&&cM!=null?cTop-cM:null);
    add('ln',2,bot,'lai',l2,bot,cB,top);add('o',2,mid-bot,'phi',l2r,mid-bot,cM!=null&&cB!=null?cM-cB:null);
    link('top','m',Math.max(0,mid),'lai');link('top','c',r,'phi');link('m','ln',Math.max(0,bot),'lai');link('m','o',Math.max(0,mid-bot),'phi');
    return {dtLbl,top,N,L};
  };
  if(S.loai==='nh'){
    const top=v[421701]||0;if(!(top>0))return null;
    const cp=Math.abs(v[22200]||0),P=top-cp,ln=v[23003],me=v[23000],cdv=(ln!=null&&me!=null)?ln-me:0,sp=cdv>Math.abs(ln||0)*0.005;
    const bot=sp?me:(ln??me??0),cTop=cu?.[421701],cP=cu?(cu[421701]||0)-Math.abs(cu[22200]||0):null,cB=bPrev(ln,me,sp);
    if(!full)return san3(top,P,cp,bot,cTop,cP,cB,'DT','LNTDP','CP HĐ','LNST','DP,thuế');
    const iVal=v[421100],nii=v[421900],T2=v[23800];
    if(iVal>0&&nii>0&&T2!=null){
      const chiL=Math.max(0,iVal-nii),ngoai=Math.max(0,top-nii),dp=Math.max(0,P-T2),cNii=cu?.[421900],cT2=cu?.[23800];
      add('i',0,iVal,'goc','Thu nhập lãi',iVal,cu?.[421100]);if(ngoai>0)add('ol',0,ngoai,'nguon','Ngoài lãi',ngoai,cTop!=null&&cNii!=null?cTop-cNii:null);
      add('toi',1,top,'lai','Tổng thu nhập',top,cTop);add('cl',1,chiL,'phi','Chi phí lãi',chiL,cu?.[421100]!=null&&cNii!=null?cu[421100]-cNii:null);
      add('p',2,P,'lai','LNTDP',P,cP,top);add('cp',2,cp,'phi','CP hoạt động',cp,cTop!=null&&cP!=null?cTop-cP:null);
      add('t2',3,T2,'lai','LNTT',T2,cT2,top);if(dp>0)add('dp',3,dp,'phi','Dự phòng RR',dp,cP!=null&&cT2!=null?cP-cT2:null);
      end5('t2',T2,4,top,ln,me,cT2);
      link('i','toi',nii,'lai');link('i','cl',chiL,'phi');if(ngoai>0)link('ol','toi',ngoai,'nguon');
      link('toi','p',P,'lai');link('toi','cp',cp,'phi');link('p','t2',Math.max(0,T2),'lai');if(dp>0)link('p','dp',dp,'phi');
      return {dtLbl,top:Math.max(top,iVal+ngoai),N,L};
    }
    return san3(top,P,cp,bot,cTop,cP,cB,'Tổng thu nhập','LNTDP','CP hoạt động',sp?'LNST cty mẹ':'LNST','Dự phòng & thuế');
  }
  if(S.loai==='bh'){
    const top=(v[21001]||0)+(v[21500]||0);if(!(top>0))return null;
    const midR=Math.abs(v[22160]??v[22195]??0),midL=top-midR,ln=v[23003],me=v[23000],cdv=(ln!=null&&me!=null)?ln-me:0,sp=cdv>Math.abs(ln||0)*0.005;
    const bot=sp?me:(ln??me??0),cTop=cu?(cu[21001]||0)+(cu[21500]||0):null,cM=cTop!=null?cTop-Math.abs(cu[22160]??cu[22195]??0):null,cB=bPrev(ln,me,sp);
    const pBH=Math.max(0,v[21440]||0),iTC=Math.max(0,v[21500]||0),hK=Math.max(0,(v[21001]||0)-pBH),bb=Math.abs(v[22195]||0),cb=Math.max(0,midR-bb),qb=Math.abs(v[22200]||0),T2=v[23800];
    if(full&&midL>0&&T2!=null&&pBH>0){
      const fc=midL-qb-T2,cT2=cu?.[23800];
      add('pb',0,pBH,'goc','Phí bảo hiểm',pBH,cu?.[21440]);if(iTC>0)add('it',0,iTC,'nguon','Đầu tư TC',iTC,cu?.[21500]);if(hK>0)add('hk',0,hK,'nguon','Hoa hồng & khác',hK);
      add('tn',1,top,'lai','Tổng thu nhập',top,cTop);
      add('g',2,midL,'lai','LN gộp & ĐT',midL,cM,top);if(bb>0)add('bb',2,bb,'phi','Bồi thường & DP',bb,cu?Math.abs(cu[22195]||0):null);if(cb>0)add('cb',2,cb,'phi','CP khai thác',cb);
      if(fc<-0.01)add('fc',2,-fc,'nguon','Thu khác',-fc);
      add('t2',3,T2,'lai','LNTT',T2,cT2,top);if(qb>0)add('qb',3,qb,'phi','CP quản lý',qb,cu?Math.abs(cu[22200]||0):null);if(fc>0.01)add('fc',3,fc,'phi','CP TC & khác',fc);
      end5('t2',T2,4,top,ln,me,cT2);
      link('pb','tn',Math.min(pBH,top),'lai');if(iTC>0)link('it','tn',iTC,'nguon');if(hK>0)link('hk','tn',hK,'nguon');
      link('tn','g',midL,'lai');if(bb>0)link('tn','bb',bb,'phi');if(cb>0)link('tn','cb',cb,'phi');
      link('g','t2',fc<-0.01?Math.max(0,midL-qb):Math.max(0,T2),'lai');if(fc<-0.01)link('fc','t2',-fc,'nguon');if(qb>0)link('g','qb',qb,'phi');if(fc>0.01)link('g','fc',fc,'phi');
      return {dtLbl,top:Math.max(top,T2),N,L};
    }
    return san3(top,midL,midR,bot,cTop,cM,cB,full?'Tổng thu nhập':'DT',full?'LN gộp BH':'LN BH',full?'Bồi thường & KT':'Bồi thường',(full&&sp)?'LNST cty mẹ':'LNST',full?'QL & thuế':'QL,thuế');
  }
  const top=(S.loai==='ck'?v[21000]:null)??v[21001]??0;if(!(top>0))return null;
  const G=v[23100]!=null?v[23100]:(top-Math.abs(v[22100]||0)),GV=top-G,tot=v[23003],me=v[23000],cdv=(tot!=null&&me!=null)?tot-me:0,sp=cdv>Math.abs(tot||0)*0.005;
  const bot=sp?me:(tot??me??0),cTop=cu?(S.loai==='ck'?(cu[21000]??cu[21001]):cu[21001]):null;
  const cG=cu?(cu[23100]!=null?cu[23100]:((cu[21001]||0)-Math.abs(cu[22100]||0))):null,cB=bPrev(tot,me,sp);
  if(!full)return san3(top,G,GV,bot,cTop,cG,cB,'DT','LN gộp',S.loai==='ck'?'CP HĐ':'GV','LNST','CP,thuế');
  const QL=Math.abs(v[22200]||0),T2=v[23800];
  if(S.loai==='ck'&&G>0&&T2!=null){
    const s1=Math.max(0,(v[700039]||0)+(v[700043]||0)+(v[412522]||0)),s2=Math.max(0,v[700044]||0),s3=Math.max(0,v[621110]||0),s4=Math.max(0,top-s1-s2-s3),fc=G-QL-T2,cT2=cu?.[23800],cS1=cu&&(cu[700039]!=null||cu[700043]!=null||cu[412522]!=null)?((cu[700039]||0)+(cu[700043]||0)+(cu[412522]||0)):null;
    if(s1>0)add('s1',0,s1,'goc','Tự doanh',s1,cS1);if(s2>0)add('s2',0,s2,'nguon','Margin',s2,cu?.[700044]);if(s3>0)add('s3',0,s3,'nguon','Môi giới',s3,cu?.[621110]);if(s4>0)add('s4',0,s4,'nguon','Thu khác',s4);
    add('dt',1,top,'lai','Doanh thu',top,cTop);
    add('g',2,G,'lai','LN gộp',G,cG,top);if(GV>0)add('gv',2,GV,'phi','CP hoạt động',GV,cTop!=null&&cG!=null?cTop-cG:null);if(fc<-0.01)add('fc',2,-fc,'nguon','Thu TC',-fc);
    add('t2',3,T2,'lai','LNTT',T2,cT2,top);if(QL>0)add('ql',3,QL,'phi','CP quản lý',QL,cu?Math.abs(cu[22200]||0):null);if(fc>0.01)add('fc',3,fc,'phi','Lãi vay & TC',fc);
    end5('t2',T2,4,top,tot,me,cT2);
    let rem=top;const lDt=(id,x,k)=>{const u=Math.min(x,rem);if(u>0){rem-=u;link(id,'dt',u,k);}};
    lDt('s1',s1,'lai');lDt('s2',s2,'nguon');lDt('s3',s3,'nguon');lDt('s4',s4,'nguon');
    link('dt','g',G,'lai');if(GV>0)link('dt','gv',GV,'phi');
    link('g','t2',fc<-0.01?Math.max(0,G-QL):Math.max(0,T2),'lai');if(fc<-0.01)link('fc','t2',-fc,'nguon');if(QL>0)link('g','ql',QL,'phi');if(fc>0.01)link('g','fc',fc,'phi');
    return {dtLbl,top:Math.max(top,s1+s2+s3+s4,T2),N,L};
  }
  const BH=Math.abs(v[22110]||0),K=G-BH-QL;
  if(S.loai==='th'&&G>0&&T2!=null&&(BH>0||QL>0)){
    const X=T2-K,cK=cG!=null&&cu?cG-Math.abs(cu[22110]||0)-Math.abs(cu[22200]||0):null,cT2=cu?.[23800];
    add('top',0,top,'goc','Doanh thu',top,cTop);
    add('g',1,G,'lai','LN gộp',G,cG,top);add('gv',1,GV,'phi','Giá vốn',GV,cTop!=null&&cG!=null?cTop-cG:null);
    add('k',2,K,'lai','LN kinh doanh',K,cK,top);if(BH>0)add('bh',2,BH,'phi','CP bán hàng',BH,cu?Math.abs(cu[22110]||0):null);if(QL>0)add('ql',2,QL,'phi','CP quản lý',QL,cu?Math.abs(cu[22200]||0):null);
    if(X>0.01)add('x',2,X,'nguon','Thu TC & khác',X);
    add('t2',3,T2,'lai','LNTT',T2,cT2,top);if(X<-0.01)add('x',3,-X,'phi','CP TC & khác',-X);
    end5('t2',T2,4,top,tot,me,cT2);
    link('top','g',G,'lai');link('top','gv',GV,'phi');
    link('g','k',Math.max(0,K),'lai');if(BH>0)link('g','bh',BH,'phi');if(QL>0)link('g','ql',QL,'phi');
    if(X>0.01){link('k','t2',Math.max(0,K),'lai');link('x','t2',X,'nguon');}else{link('k','t2',Math.max(0,T2),'lai');if(X<-0.01)link('k','x',-X,'phi');}
    return {dtLbl,top:Math.max(top,T2),N,L};
  }
  return san3(top,G,GV,bot,cTop,cG,cB,'Doanh thu','LN gộp',S.loai==='ck'?'CP hoạt động':'Giá vốn',sp?'LNST cty mẹ':'LNST',sp?'CP, thuế, khác':'CP & thuế');
}
function _kqkdSvgSankey(sk,W,H,full){
  if(!sk||!sk.N.length)return '<div style="font-size:10px;color:var(--muted);padding:12px 0;text-align:center">Chưa đủ dữ liệu Sankey</div>';
  const maxC=Math.max(...sk.N.map(n=>n.col)),cols=Array.from({length:maxC+1},(_,c)=>sk.N.filter(n=>n.col===c));
  const padT=full?56:44,padB=full?(maxC>=3?22:52):40,padX=4,nw=full?10:7,gap=full?14:11;
  const maxCnt=Math.max(...cols.map(cs=>cs.length)),aH=Math.max(60,H-padT-padB-(maxCnt-1)*gap),maxSum=Math.max(...cols.map(cs=>cs.reduce((a,b)=>a+b.val,0)),1);
  const sc=aH/maxSum,m={};
  cols.forEach((cs,c)=>{
    const x=(maxC===2&&c===1)?Math.round(W*0.44):Math.round(padX+c*(W-padX*2-nw)/maxC);
    let y=padT;cs.forEach(n=>{const h=Math.max(4,n.val*sc);m[n.id]={...n,x,y,h,oA:0,oB:0};y+=h+gap;});
  });
  const colMap={goc:'#64748b',lai:'#16a34a',phi:'#ef4444',nguon:'#2563eb'},ribCol={lai:'#16a34a',phi:'#dc2626',nguon:'#2563eb'};
  const paths=sk.L.map(l=>{
    const a=m[l.a],b=m[l.b];if(!a||!b)return '';
    const ha=Math.min(a.h-a.oA,l.val*sc),hb=Math.min(b.h-b.oB,l.val*sc),ya=a.y+a.oA,yb=b.y+b.oB;
    a.oA+=ha;b.oB+=hb;const xa=a.x+nw,xb=b.x,xm=(xa+xb)/2,op=l.kind==='lai'?0.48:0.42;
    return `<path d="M${xa},${ya.toFixed(1)} C${xm.toFixed(1)},${ya.toFixed(1)} ${xm.toFixed(1)},${yb.toFixed(1)} ${xb},${yb.toFixed(1)} L${xb},${(yb+hb).toFixed(1)} C${xm.toFixed(1)},${(yb+hb).toFixed(1)} ${xm.toFixed(1)},${(ya+ha).toFixed(1)} ${xa},${(ya+ha).toFixed(1)} Z" fill="${ribCol[l.kind]||'#94a3b8'}" fill-opacity="${op}"/>`;
  }).join('');
  const rects=Object.values(m).map(n=>`<rect x="${n.x}" y="${n.y.toFixed(1)}" width="${nw}" height="${n.h.toFixed(1)}" rx="1.5" fill="${colMap[n.kind]||'#64748b'}"/>`).join('');
  const fs=full?10:8.5,fsB=full?11.5:9.5,dy=full?25:22,dyB=full?9:8,yTxt=y=>y==null?'':`<tspan fill="${y>=0?'#16a34a':'#dc2626'}">${y>=0?'▲':'▼'} ${Math.abs(y).toFixed(1)}%</tspan>`;
  const val=(v,y,c)=>full?`${_kFmt(v)}t ${yTxt(y)}`:(yTxt(y)||`<tspan fill="${c||'#475569'}">—</tspan>`);
  const txts=[];
  cols.forEach((cs,c)=>{
    let prevY=-999;
    cs.forEach((n0,idx)=>{
      const n=m[n0.id],anc=c===0?'start':c===maxC?'end':'middle',tx=anc==='start'?n.x:(anc==='end'?n.x+nw:n.x+nw/2);
      if(idx===0){
        const bTxt=n.bi!=null?(full?` (Biên ${n.bi.toFixed(1)}%)`:` ${n.bi.toFixed(1)}%`):'';
        txts.push(`<text x="${tx}" y="${n.y-dy}" text-anchor="${anc}" class="ts-skt" font-size="${fs}" fill="#475569">${n.ten}${bTxt}</text><text x="${tx}" y="${n.y-dyB}" text-anchor="${anc}" class="ts-skt" font-size="${fsB}" font-weight="800" fill="${n.hien<0?'#dc2626':'#0f172a'}">${val(n.hien,n.yy)}</text>`);
      }else if(!full||(maxC===2&&idx===1)){
        const bx=c===1?n.x+nw/2:n.x+nw,ba=c===1?'middle':'end',by=n.y+n.h+14;
        txts.push(`<text x="${bx}" y="${by}" text-anchor="${ba}" class="ts-skt" font-size="${fs}" fill="#64748b">${n.ten}</text><text x="${bx}" y="${by+13}" text-anchor="${ba}" class="ts-skt" font-size="${fs}" font-weight="700" fill="#dc2626">${val(n.hien,n.yy,'#dc2626')}</text>`);
      }else{
        const isLast=c===maxC,lx=isLast?n.x-6:n.x+nw+6,la=isLast?'end':'start',ly=Math.max(n.y+Math.min(n.h/2,12)-2,prevY+26);prevY=ly;
        txts.push(`<text x="${lx}" y="${ly.toFixed(1)}" text-anchor="${la}" class="ts-skt" font-size="${fs}" fill="#475569">${n.ten}</text><text x="${lx}" y="${(ly+12).toFixed(1)}" text-anchor="${la}" class="ts-skt" font-size="${fs}" font-weight="700" fill="${n.kind==='nguon'?'#2563eb':'#dc2626'}">${val(n.hien,n.yy)}</text>`);
      }
    });
  });
  return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" style="display:block;overflow:visible">${paths}${rects}${txts.join('')}</svg>`;
}
function _kqkdSpline(pts){
  if(pts.length<2)return '';let d=`M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
  for(let i=0;i<pts.length-1;i++){
    const p0=pts[i-1]||pts[i],p1=pts[i],p2=pts[i+1],p3=pts[i+2]||p2,t=0.25;
    d+=` C${(p1[0]+(p2[0]-p0[0])*t).toFixed(1)},${(p1[1]+(p2[1]-p0[1])*t).toFixed(1)} ${(p2[0]-(p3[0]-p1[0])*t).toFixed(1)},${(p2[1]-(p3[1]-p1[1])*t).toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
  }return d;
}
function _kqkdSvgChart(spec,W,H,uid){
  const N=spec.labels.length;if(!N)return '<div style="font-size:10px;color:var(--muted);padding:10px 0;text-align:center">Không có dữ liệu</div>';
  const pL=4,pR=4,pT=8,pB=16,cW=W-pL-pR,cH=H-pT-pB,hasR=spec.series.some(s=>s.axis==='R');
  const rng=(arr,stk)=>{
    let mn=0,mx=0;
    if(stk){for(let i=0;i<N;i++){let pos=0,neg=0;arr.forEach(s=>{const v=s.data[i]||0;v>=0?(pos+=v):(neg+=v);});mn=Math.min(mn,neg);mx=Math.max(mx,pos);}}
    else{arr.forEach(s=>s.data.forEach(v=>{if(v!=null){mn=Math.min(mn,v);mx=Math.max(mx,v);}}));}
    if(mn===mx)mx=mn+1;return [mn,mx+(mx-mn)*0.08];
  };
  const sL=spec.series.filter(s=>s.axis!=='R'),sR=spec.series.filter(s=>s.axis==='R'),isStk=spec.kind==='stack';
  const [minL,maxL]=rng(sL,isStk),[minR,maxR]=hasR?rng(sR,false):[minL,maxL];
  const yOf=(v,ax)=>{const [mn,mx]=ax==='R'?[minR,maxR]:[minL,maxL];return pT+cH-(v-mn)/(mx-mn)*cH;};
  const step=cW/N,y0L=yOf(0,'L'),defs=[],bars=[],lines=[];
  spec.series.forEach((s,j)=>{if(s.type!=='line')defs.push(`<linearGradient id="${uid}g${j}" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="${s.color}"/><stop offset="100%" stop-color="${s.color}" stop-opacity=".35"/></linearGradient>`);});
  if(isStk){
    const bw=Math.max(6,Math.min(24,step*0.58));
    for(let i=0;i<N;i++){let top=0;const cx=pL+step*(i+0.5)-bw/2;
      spec.series.forEach((s,j)=>{const v=Math.max(0,s.data[i]||0);if(!v)return;const yTop=yOf(top+v,'L'),h=Math.max(1,yOf(top,'L')-yTop);top+=v;bars.push(`<rect x="${cx.toFixed(1)}" y="${yTop.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="1" fill="url(#${uid}g${j})"/>`);});}
  }else{
    const bs=spec.series.filter(s=>s.type==='bar'),nb=bs.length,bw=nb?Math.max(3,Math.min(18,(step*0.72)/nb)):0;
    bs.forEach((s,bi)=>{const j=spec.series.indexOf(s);
      s.data.forEach((v,i)=>{if(v==null)return;const cx=pL+step*(i+0.5)+(bi-(nb-1)/2)*bw-bw/2,yv=yOf(v,s.axis),y=Math.min(yv,y0L),h=Math.max(1.5,Math.abs(yv-y0L));bars.push(`<rect x="${cx.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="1.5" fill="url(#${uid}g${j})"/>`);});});
  }
  spec.series.filter(s=>s.type==='line').forEach(s=>{
    const pts=[];s.data.forEach((v,i)=>{if(v!=null)pts.push([pL+step*(i+0.5),yOf(v,s.axis)]);});
    if(pts.length>1)lines.push(`<path d="${_kqkdSpline(pts)}" fill="none" stroke="${s.color}" stroke-width="1.8" stroke-linecap="round"/>`);
    pts.forEach(p=>lines.push(`<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="2" fill="${s.color}"/>`));
  });
  const grid=`<line x1="${pL}" y1="${y0L.toFixed(1)}" x2="${W-pR}" y2="${y0L.toFixed(1)}" stroke="#cbd5e1" stroke-width="0.8"/>`;
  const xLbls=spec.labels.map((l,i)=>(N<=6||i===0||i===N-1||i===Math.floor(N/2))?`<text x="${(pL+step*(i+0.5)).toFixed(1)}" y="${H-3}" text-anchor="middle" font-size="8.5" fill="#64748b">${l}</text>`:'').join('');
  return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" data-kchart="${uid}" style="display:block;overflow:visible"><defs>${defs.join('')}</defs>${grid}${bars.join('')}${lines.join('')}${xLbls}<line class="ts-kxh" x1="0" y1="${pT}" x2="0" y2="${pT+cH}" stroke="#64748b" stroke-dasharray="2 2" opacity="0"/></svg>`;
}
function _kqkdSpecs(S,full){
  const ky=_KQKD_ST.ky,R=ky==='Y'?S.Y:S.Q,n=full?_KQKD_ST.n:Math.min(_KQKD_ST.n,8),from=Math.max(0,R.length-n),sl=R.slice(from),lbls=sl.map(r=>_kLbl(r.d,ky));
  const g=(i,k)=>sl[i]?.v?.[k]??null,z=(i,k)=>g(i,k)||0,t=(i,fn)=>{const idx=from+i;if(idx<0)return null;if(ky==='Y')return fn(R[idx]);if(idx<3)return null;let s=0;for(let k=idx-3;k<=idx;k++){const v=fn(R[k]);if(v==null)return null;s+=v;}return s;};
  const pR=fn=>({data:sl.map(fn),prev0:from>0?fn(R[from-1]):null}),pT=fn=>({data:sl.map((_,i)=>t(i,fn)),prev0:t(-1,fn)});
  const lr=r=>r.v[23000]??r.v[23003]??null,nv={title:'Nguồn vốn (tỷ)',kind:'stack',labels:lbls,series:[{name:'Vay',type:'bar',color:'#ef4444',data:sl.map((_,i)=>z(i,13110)+z(i,13340))},{name:'Nợ khác',type:'bar',color:'#94a3b8',data:sl.map((_,i)=>Math.max(0,z(i,13000)-z(i,13110)-z(i,13340)))},{name:'Vốn chủ',type:'bar',color:'#16a34a',data:sl.map((_,i)=>Math.max(0,z(i,14000)-z(i,14240)))}]};
  if(S.loai==='nh')return [
    {title:'Kết quả kinh doanh (tỷ)',kind:'ket',chg:1,labels:lbls,series:[{name:'Tổng TN',type:'bar',axis:'L',color:'#2563eb',...pR(r=>r.v[421701]??null)},{name:'LNTDP',type:'line',axis:'R',color:'#d97706',...pR(r=>r.v[88888]??null)},{name:'LNST',type:'line',axis:'R',color:'#16a34a',...pR(lr)}]},
    {title:'Cho vay & Huy động (tỷ)',kind:'ket',labels:lbls,series:[{name:'Cho vay',type:'bar',axis:'L',color:'#2563eb',data:sl.map(r=>r.v[412100]??null)},{name:'Huy động',type:'bar',axis:'L',color:'#16a34a',data:sl.map(r=>r.v[413300]??null)},{name:'LDR%',type:'line',axis:'R',color:'#d97706',unit:'%',data:sl.map(r=>r.v[413300]?r.v[412100]/r.v[413300]*100:null)}]},
    {title:'Cơ cấu Tài sản (tỷ)',kind:'stack',labels:lbls,series:[{name:'Cho vay KH',type:'bar',color:'#2563eb',data:sl.map((_,i)=>z(i,412100))},{name:'Tiền & TCTD',type:'bar',color:'#16a34a',data:sl.map((_,i)=>z(i,411200)+z(i,411400))},{name:'Đầu tư CK',type:'bar',color:'#d97706',data:sl.map((_,i)=>z(i,411500)+z(i,412300))},{name:'Khác',type:'bar',color:'#94a3b8',data:sl.map((_,i)=>Math.max(0,z(i,12700)-z(i,412100)-z(i,411200)-z(i,411400)-z(i,411500)-z(i,412300)))}]},
    ...(full?[{title:'Cơ cấu Thu nhập & Dự phòng (tỷ)',kind:'stack',labels:lbls,series:[{name:'Lãi thuần',type:'bar',color:'#16a34a',data:sl.map((_,i)=>z(i,421900))},{name:'Dịch vụ',type:'bar',color:'#2563eb',data:sl.map((_,i)=>z(i,423200))},{name:'Ngoại hối',type:'bar',color:'#7c3aed',data:sl.map((_,i)=>z(i,423300))},{name:'CK',type:'bar',color:'#d97706',data:sl.map((_,i)=>z(i,423400)+z(i,423500))},{name:'Dự phòng',type:'bar',color:'#ef4444',data:sl.map((_,i)=>Math.abs(z(i,422900)))}]}]:[])
  ];
  if(S.loai==='ck')return [
    {title:'Kết quả kinh doanh (tỷ)',kind:'ket',chg:1,labels:lbls,series:[{name:'Doanh thu',type:'bar',axis:'L',color:'#2563eb',...pR(r=>r.v[21000]??r.v[21001]??null)},{name:'LNST',type:'line',axis:'R',color:'#16a34a',...pR(lr)}]},
    {title:'Cơ cấu Doanh thu (tỷ)',kind:'stack',labels:lbls,series:[{name:'Tự doanh',type:'bar',color:'#d97706',data:sl.map((_,i)=>z(i,700039)+z(i,700043)+z(i,412522))},{name:'Margin',type:'bar',color:'#2563eb',data:sl.map((_,i)=>z(i,700044))},{name:'Môi giới',type:'bar',color:'#16a34a',data:sl.map((_,i)=>z(i,621110))},{name:'Khác',type:'bar',color:'#94a3b8',data:sl.map((_,i)=>Math.max(0,(g(i,21000)??g(i,21001)??0)-z(i,700039)-z(i,700043)-z(i,412522)-z(i,700044)-z(i,621110)))}]},
    {title:'Cơ cấu Tài sản (tỷ)',kind:'stack',labels:lbls,series:[{name:'Margin',type:'bar',color:'#2563eb',data:sl.map((_,i)=>z(i,700001))},{name:'ĐTTC',type:'bar',color:'#d97706',data:sl.map((_,i)=>Math.max(0,z(i,11200)-z(i,700001)+z(i,12500)))},{name:'Tiền',type:'bar',color:'#16a34a',data:sl.map((_,i)=>z(i,11100))},{name:'Khác',type:'bar',color:'#94a3b8',data:sl.map((_,i)=>Math.max(0,z(i,12700)-z(i,11200)-z(i,12500)-z(i,11100)))}]},
    ...(full?[{title:'Tự doanh lãi / lỗ (tỷ)',kind:'ket',labels:lbls,series:[{name:'Lãi TD',type:'bar',axis:'L',color:'#16a34a',data:sl.map((_,i)=>z(i,700039))},{name:'Lỗ TD',type:'bar',axis:'L',color:'#ef4444',data:sl.map((_,i)=>-Math.abs(z(i,700046)))},{name:'Ròng TD',type:'line',axis:'L',color:'#d97706',data:sl.map((_,i)=>z(i,700039)-Math.abs(z(i,700046)))}]}]:[])
  ];
  if(S.loai==='bh')return [
    {title:'Kết quả kinh doanh (tỷ)',kind:'ket',chg:1,labels:lbls,series:[{name:'Phí BH',type:'bar',axis:'L',color:'#2563eb',...pR(r=>r.v[21440]??null)},{name:'ĐT tài chính',type:'line',axis:'R',color:'#d97706',...pR(r=>r.v[21500]??null)},{name:'LNST',type:'line',axis:'R',color:'#16a34a',...pR(lr)}]},
    {title:`Tỷ lệ bồi thường (${ky==='Y'?'Năm':'4Q'} %)`,kind:'ket',labels:lbls,series:[{name:'Bồi thường%',type:'line',axis:'L',color:'#dc2626',unit:'%',data:sl.map((_,i)=>{const a=t(i,r=>Math.abs(r.v[22195]||0)),b=t(i,r=>r.v[21440]);return a!=null&&b?a/b*100:null;})},{name:'Khai thác%',type:'line',axis:'L',color:'#d97706',unit:'%',data:sl.map((_,i)=>{const a=t(i,r=>Math.abs(r.v[22160]||0)),b=t(i,r=>r.v[21440]);return a!=null&&b?a/b*100:null;})}]},
    {title:'Cơ cấu Tài sản (tỷ)',kind:'stack',labels:lbls,series:[{name:'ĐTTC dài hạn',type:'bar',color:'#2563eb',data:sl.map((_,i)=>z(i,12500))},{name:'ĐTTC ngắn hạn',type:'bar',color:'#d97706',data:sl.map((_,i)=>z(i,11200))},{name:'Tiền',type:'bar',color:'#16a34a',data:sl.map((_,i)=>z(i,11100))},{name:'Khác',type:'bar',color:'#94a3b8',data:sl.map((_,i)=>Math.max(0,z(i,12700)-z(i,12500)-z(i,11200)-z(i,11100)))}]},
    ...(full?[nv]:[])
  ];
  return [
    {title:'Kết quả kinh doanh (tỷ)',kind:'ket',chg:1,labels:lbls,series:[{name:'Doanh thu',type:'bar',axis:'L',color:'#2563eb',...pR(r=>r.v[21001]??null)},{name:'LN lõi',type:'line',axis:'R',color:'#16a34a',...pR(r=>r.v[23100]==null?null:(r.v[23100]-(r.v[22110]||0)-(r.v[22200]||0)))},{name:'LNST',type:'line',axis:'R',color:'#d97706',...pR(lr)}]},
    {title:`Dòng tiền (${ky==='Y'?'Năm':'4Q'} tỷ)`,kind:'ket',chg:1,labels:lbls,series:[{name:full?'Kinh doanh':'KD',type:'bar',axis:'L',color:'#16a34a',...pT(r=>r.v[32000]??null)},{name:full?'Đầu tư':'ĐT',type:'bar',axis:'L',color:'#2563eb',...pT(r=>r.v[33000]??null)},{name:full?'Tài chính':'TC',type:'bar',axis:'L',color:'#7c3aed',...pT(r=>r.v[34000]??null)},{name:full?'Dòng tiền tự do':'FCF',type:'line',axis:'L',color:'#d97706',...pT(r=>r.v[32000]==null?null:(r.v[32000]+(r.v[32100]||0)))}]},
    {title:'Tài sản (tỷ)',kind:'stack',labels:lbls,series:[{name:'Tiền',type:'bar',color:'#16a34a',data:sl.map((_,i)=>z(i,11100))},{name:'ĐTTC',type:'bar',color:'#2563eb',data:sl.map((_,i)=>z(i,11200)+z(i,12500))},{name:'Phải thu',type:'bar',color:'#7c3aed',data:sl.map((_,i)=>z(i,11300)+z(i,12100))},{name:'Tồn kho',type:'bar',color:'#d97706',data:sl.map((_,i)=>z(i,11400))},{name:'TSCĐ',type:'bar',color:'#64748b',data:sl.map((_,i)=>z(i,12200))},{name:'BĐS/DD',type:'bar',color:'#475569',data:sl.map((_,i)=>z(i,12400)+z(i,12440))},{name:'Khác',type:'bar',color:'#cbd5e1',data:sl.map((_,i)=>Math.max(0,z(i,12700)-z(i,11100)-z(i,11200)-z(i,12500)-z(i,11300)-z(i,12100)-z(i,11400)-z(i,12200)-z(i,12400)-z(i,12440)))}]},
    ...(full?[nv]:[])
  ];
}
function _kqkdRenderInto(el,S,W,H,full,ctl){
  if(!el||!S)return;const sk=_kqkdSankeyGraph(S,full),specs=_kqkdSpecs(S,full),pfx=full?'km':'ks',nE=full?_KQKD_ST.n:Math.min(_KQKD_ST.n,8);
  const ctrl=`<div class="ts-kbar"><button type="button" class="ts-kbtn ${_KQKD_ST.ky==='Q'?'on':''}" data-kky="Q">Quý</button><button type="button" class="ts-kbtn ${_KQKD_ST.ky==='Y'?'on':''}" data-kky="Y">Năm</button><span style="width:4px"></span><button type="button" class="ts-kbtn ${nE===4?'on':''}" data-kn="4">4 kỳ</button><button type="button" class="ts-kbtn ${nE===8?'on':''}" data-kn="8">8 kỳ</button>${full?`<button type="button" class="ts-kbtn ${nE===12?'on':''}" data-kn="12">12 kỳ</button>`:`<span style="width:4px"></span><button type="button" id="ts-kqkd-pop" class="ts-kbtn" title="Phóng to Kết quả KD" aria-label="Phóng to Kết quả KD" style="display:inline-flex;align-items:center;justify-content:center;border:0;background:none;padding:0;width:19px;height:19px"><svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M1.5 5.5V1.5h4M10.5 1.5h4v4M1.5 10.5v4h4M10.5 14.5h4v-4"/></svg></button>`}</div>`;
  if(full&&ctl)ctl.innerHTML=ctrl.replace('<div class="ts-kbar">','').replace('</div>','');
  const card=(t,body,leg='',cls='')=>`<div class="ts-kcrd${cls}"><div class="ts-khdr"><span>${t}</span></div>${body}${leg}<div class="ts-ktip"></div></div>`;
  const fc=window._stockFundCache?.[S.sym],fundCard=full?card('Cơ bản',`<div class="ts-kfund" data-sym="${S.sym}">${_kqkdFundCells(fc&&typeof fc==='object'?fc:null)}</div>`,'',' ts-kfull'):'';
  const skCard=card(`Doanh thu chảy về đâu${sk?' · '+sk.dtLbl:''}`,_kqkdSvgSankey(sk,full?840:W,full?295:190,full),'',full?' ts-kfull':'');
  const chCards=specs.map((sp,idx)=>card(sp.title,_kqkdSvgChart(sp,W,H,pfx+idx),`<div class="ts-kleg">${sp.series.map(s=>`<span><i style="background:${s.color}"></i>${s.name}</span>`).join('')}</div>`)).join('');
  el.innerHTML=(full?fundCard:ctrl)+skCard+chCards;
  el.querySelectorAll('svg[data-kchart]').forEach((svg,idx)=>{
    const sp=specs[idx],tip=svg.parentElement.querySelector('.ts-ktip'),xh=svg.querySelector('.ts-kxh'),N=sp.labels.length;if(!N)return;
    svg.onmousemove=e=>{
      const r=svg.getBoundingClientRect(),i=Math.max(0,Math.min(N-1,Math.floor((e.clientX-r.left)/r.width*N))),x=((i+0.5)*(W-8)/N+4);
      if(xh){xh.setAttribute('x1',x.toFixed(1));xh.setAttribute('x2',x.toFixed(1));xh.setAttribute('opacity','1');}
      const rows=(sp.kind==='stack'?sp.series.filter(s=>s.data[i]>0):sp.series),pct=s=>{if(!sp.chg)return '';const c=s.data[i],p=i>0?s.data[i-1]:s.prev0;if(c==null||p==null||Math.abs(p)<0.01)return '';const d=(c-p)/Math.abs(p)*100;return ` <span style="color:${d>=0?'#16a34a':'#dc2626'}">(${d>=0?'▲':'▼'} ${Math.abs(d).toFixed(1)}%)</span>`;};
      tip.innerHTML=`<b>${sp.labels[i]}</b>`+(rows.length?rows:sp.series).map(s=>`<div><span style="color:${s.color}">●</span> ${s.name}: <b>${_kFmt(s.data[i])}${s.unit||''}</b>${pct(s)}</div>`).join('');
      tip.style.display='block';tip.style.top='18px';tip.style[i<N/2?'right':'left']='6px';tip.style[i<N/2?'left':'right']='auto';
    };
    svg.onmouseleave=()=>{if(tip)tip.style.display='none';if(xh)xh.setAttribute('opacity','0');};
  });
}
const _KQKD_FULL_BOXES=[['ts-kmod','ts-kpop','ts-kctl','ts-kttl'],['panel-kqkd','pop-kpop','pop-kctl','pop-kttl']];
function _kqkdRenderAll(S){
  const sb=$('ts-kqkd-body'),sbK=`${S.sym}:${_KQKD_ST.ky}:${Math.min(_KQKD_ST.n,8)}`,mbK=`${S.sym}:${_KQKD_ST.ky}:${_KQKD_ST.n}`;
  if(sb&&sb.style.display!=='none'&&sb.dataset.kq!==sbK&&_liteSymbol===S.sym){_kqkdRenderInto(sb,S,218,118,false);sb.dataset.kq=sbK;}
  _KQKD_FULL_BOXES.forEach(([mId,bId,cId,tId])=>{
    const box=$(bId);if($(mId)?.classList.contains('on')&&box&&box.dataset.kq!==mbK&&((mId==='ts-kmod'?_liteSymbol:_sym)===S.sym)){$(tId).textContent=`Kết quả KD · ${S.sym} (${({th:'Doanh nghiệp',nh:'Ngân hàng',ck:'Chứng khoán',bh:'Bảo hiểm'})[S.loai]})`;_kqkdRenderInto(box,S,410,205,true,$(cId));box.dataset.kq=mbK;}
  });
}
async function _kqkdLoad(sym,force){
  if(!sym)return;
  if(_isIdx(sym)){if($('panel-kqkd')?.classList.contains('on')&&_sym===sym){$('pop-kttl').textContent=`Kết quả KD · ${sym}`;$('pop-kctl').innerHTML='';$('pop-kpop').dataset.kq='';$('pop-kpop').innerHTML='<div style="font-size:12px;color:var(--muted);padding:20px">Không có dữ liệu KQKD cho chỉ số / hàng hóa.</div>';}return;}
  _KQKD_ST.sym=sym;
  const sb=$('ts-kqkd-body'),sbOn=sb&&sb.style.display!=='none'&&_liteSymbol===sym,sbK=`${sym}:${_KQKD_ST.ky}:${Math.min(_KQKD_ST.n,8)}`,mbK=`${sym}:${_KQKD_ST.ky}:${_KQKD_ST.n}`,done=(el,k)=>el&&(el.dataset.kq===k||(!force&&el.dataset.kq===k+'!'));
  const activeFull=_KQKD_FULL_BOXES.filter(([mId])=>$(mId)?.classList.contains('on')&&((mId==='ts-kmod'?_liteSymbol:_sym)===sym));
  if((!sbOn||done(sb,sbK))&&activeFull.every(([,bId])=>done($(bId),mbK)))return;
  if(activeFull.length)_updateStockFund(sym);
  if(sbOn&&!_KQKD_CACHE.has(sym)){sb.dataset.kq='';sb.innerHTML='<div style="font-size:10px;color:var(--muted);padding:8px 0">Đang tải KQKD...</div>';}
  activeFull.forEach(([,bId,cId,tId])=>{if(!_KQKD_CACHE.has(sym)){$(bId).dataset.kq='';$(tId).textContent=`Kết quả KD · ${sym}`;$(bId).innerHTML='<div style="font-size:12px;color:var(--muted);padding:20px">Đang tải KQKD...</div>';}});
  try{const S=await _kqkdFetch(sym);_kqkdRenderAll(S);}
  catch(e){const err='<div style="font-size:10px;color:var(--red);padding:8px 0">Lỗi tải dữ liệu VNDirect.</div>';if(sbOn){sb.dataset.kq=sbK+'!';sb.innerHTML=err;}activeFull.forEach(([,bId])=>{$(bId).dataset.kq=mbK+'!';$(bId).innerHTML=err;});}
}
function _openKqkdModal(tog){
  if(!_liteSymbol||_isIdx(_liteSymbol))return;
  const m=$('ts-kmod'),on=tog?!(m&&m.classList.contains('on')):true;
  m?.classList.toggle('on',on);if(on)_kqkdLoad(_liteSymbol,1);else DOM.liteChartFrame?.focus();
}
$('ts-kqkd-toggle')?.addEventListener('click',()=>{
  const b=$('ts-kqkd-body'),a=$('ts-kqkd-arrow');if(!b)return;
  const open=b.style.display==='none';b.style.display=open?'block':'none';if(a)a.textContent=open?'▼':'▶';
  if(open&&_liteSymbol)_kqkdLoad(_liteSymbol,1);
});
$('ts-kmod')?.addEventListener('click',e=>{if(e.target===e.currentTarget||e.target.id==='ts-kclose')$('ts-kmod').classList.remove('on');});
document.addEventListener('click',e=>{
  if(e.target.closest('#ts-kqkd-pop,#lite-kqkd-btn')){_openKqkdModal(!!e.target.closest('#lite-kqkd-btn'));return;}
  const b=e.target.closest('#ts-kqkd-body .ts-kbtn[data-kky],#ts-kqkd-body .ts-kbtn[data-kn],#ts-kctl .ts-kbtn[data-kky],#ts-kctl .ts-kbtn[data-kn],#pop-kctl .ts-kbtn[data-kky],#pop-kctl .ts-kbtn[data-kn]');
  if(!b)return;if(b.dataset.kky)_KQKD_ST.ky=b.dataset.kky;if(b.dataset.kn)_KQKD_ST.n=+b.dataset.kn;
  _kqkdLoad(b.closest('#pop-kctl')?_sym:_liteSymbol,1);
});
if(localStorage.getItem('dashboard_trade_sidebar')==='1'){DOM.tsSidebar.classList.add('on');DOM.liteChartFrame.classList.add('trade-sidebar-on');DOM.tsToggleBtn.classList.add('on');if(window._lastHmapData?.[_liteSymbol])_updateTradeSidebar(window._lastHmapData[_liteSymbol]);}
function _updateVietstockIframeIfActive(sym){
  if(!DOM.liteChartFrame.classList.contains('vietstock-mode'))return;
  DOM.liteVietstockIframe.src='https://ta.vietstock.vn/?stockcode='+(sym||_liteSymbol||'VNINDEX').toLowerCase();
}
function _setVietstockMode(on){
  if(on)_setFireantMode(false);
  DOM.liteChartFrame.classList.toggle('vietstock-mode',on);
  DOM.liteVietstockToggleBtn.classList.toggle('on',on);
  if(on)_updateVietstockIframeIfActive();
  else DOM.liteVietstockIframe.src='about:blank';
}
function _setFireantMode(on){
  if(on)_setVietstockMode(false);
  DOM.liteChartFrame.classList.toggle('fireant-mode',on);
  DOM.liteFireantToggleBtn.classList.toggle('on',on);
  if(on){
    if(!DOM.liteFireantIframe.src||DOM.liteFireantIframe.src==='about:blank')DOM.liteFireantIframe.src='https://fireant.vn/charts';
  }
}
DOM.liteVietstockToggleBtn.addEventListener('click',e=>{
  e.stopPropagation();
  _setVietstockMode(!DOM.liteChartFrame.classList.contains('vietstock-mode'));
});
DOM.liteFireantToggleBtn.addEventListener('click',e=>{
  e.stopPropagation();
  _setFireantMode(!DOM.liteChartFrame.classList.contains('fireant-mode'));
});
DOM.liteChartTitleLabel.addEventListener('click',e=>{
  e.stopPropagation();
  _setVietstockMode(false);
  _setFireantMode(false);
});
DOM.lgList?.addEventListener('click',e=>{
  const star=e.target.closest('.lg-star');
  if(star){_lgToggleFavorite(star.dataset.star);return;}
  const addBtn=e.target.closest('[data-add-fav]');
  if(addBtn){e.stopPropagation();_lgQuickAddFavorites();return;}
  const sortBtn=e.target.closest('[data-sort-toggle]');
  if(sortBtn){
    e.stopPropagation();
    const g=_lgGetGroups().find(x=>x.name===sortBtn.dataset.sortToggle);
    if(g)_lgNextSortMode(g);
    _lgRenderList();
    return;
  }
  const hdr=e.target.closest('.lg-ghdr');
  if(hdr){_lgActiveGroupName=(_lgActiveGroupName===hdr.dataset.ghdr)?null:hdr.dataset.ghdr;_lgRenderList();return;}
  const item=e.target.closest('.lg-sym-item');
  if(item){
    _lgActiveSym=item.dataset.sym;
    loadLiteChart(_lgActiveSym);
    DOM.lgList.querySelectorAll('.lg-sym-item').forEach(el=>el.classList.toggle('on',el.dataset.sym===_lgActiveSym));
  }
});
DOM.lgList?.addEventListener('mousemove',e=>{
  if(e.movementX===0&&e.movementY===0)return;
  document.body.classList.remove('key-nav');
  DOM.lgList.querySelectorAll('.lg-sym-item.on').forEach(el=>el.classList.remove('on'));
  const item=e.target.closest('.lg-sym-item');
  if(item)_lgActiveSym=item.dataset.sym;
});
DOM.lgList?.addEventListener('mouseleave',()=>{_lgActiveSym='';DOM.lgList.querySelectorAll('.lg-sym-item.on').forEach(el=>el.classList.remove('on'));});
DOM.lgList?.addEventListener('dragstart',e=>{
  const ghdr=e.target.closest('.lg-ghdr[draggable="true"]');
  if(ghdr){
    _lgDragGroup=ghdr.dataset.ghdr;
    ghdr.classList.add('dragging');
    try{e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('text/plain',_lgDragGroup);}catch(err){}
    return;
  }
  const item=e.target.closest('.lg-sym-item[draggable="true"]');
  if(!item){e.preventDefault();return;}
  _lgDragSym=item.dataset.sym;
  item.classList.add('dragging');
  try{e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('text/plain',_lgDragSym);}catch(err){}
});
DOM.lgList?.addEventListener('dragend',e=>{
  const ghdr=e.target.closest('.lg-ghdr');
  if(ghdr)ghdr.classList.remove('dragging');
  const item=e.target.closest('.lg-sym-item');
  if(item)item.classList.remove('dragging');
  if(_lgDragOverEl){_lgDragOverEl.classList.remove('drag-over');_lgDragOverEl=null;}
  _lgDragSym=null;_lgDragGroup=null;
});
DOM.lgList?.addEventListener('dragover',e=>{
  if(_lgDragGroup){
    const ghdr=e.target.closest('.lg-ghdr[draggable="true"]');
    if(!ghdr||ghdr.dataset.ghdr===_lgDragGroup)return;
    e.preventDefault();
    try{e.dataTransfer.dropEffect='move';}catch(err){}
    if(_lgDragOverEl&&_lgDragOverEl!==ghdr)_lgDragOverEl.classList.remove('drag-over');
    ghdr.classList.add('drag-over');
    _lgDragOverEl=ghdr;
    return;
  }
  if(!_lgDragSym)return;
  const item=e.target.closest('.lg-sym-item[draggable="true"]');
  if(!item||item.dataset.sym===_lgDragSym)return;
  if(FOLLOW.includes(_lgDragSym)!==FOLLOW.includes(item.dataset.sym))return;
  e.preventDefault();
  try{e.dataTransfer.dropEffect='move';}catch(err){}
  if(_lgDragOverEl&&_lgDragOverEl!==item)_lgDragOverEl.classList.remove('drag-over');
  item.classList.add('drag-over');
  _lgDragOverEl=item;
});
DOM.lgList?.addEventListener('drop',e=>{
  if(_lgDragGroup){
    const ghdr=e.target.closest('.lg-ghdr[draggable="true"]');
    if(!ghdr)return;
    e.preventDefault();
    ghdr.classList.remove('drag-over');
    if(_lgDragOverEl===ghdr)_lgDragOverEl=null;
    const target=ghdr.dataset.ghdr;
    if(target&&target!==_lgDragGroup)_lgReorderGroup(_lgDragGroup,target);
    return;
  }
  if(!_lgDragSym)return;
  const item=e.target.closest('.lg-sym-item[draggable="true"]');
  if(!item)return;
  e.preventDefault();
  item.classList.remove('drag-over');
  if(_lgDragOverEl===item)_lgDragOverEl=null;
  const targetSym=item.dataset.sym;
  if(targetSym!==_lgDragSym)_lgReorderFavorite(_lgDragSym,targetSym);
});
// Điều hướng phím lên/xuống trong nhóm đang mở
let _lgKeyThrottle=false,_lgKeyLoadTimer=null;
document.addEventListener('keydown',e=>{
  if(!DOM.lgSidebar||!DOM.lgSidebar.classList.contains('on')||!_lgActiveGroupName)return;
  if(document.activeElement&&['INPUT','TEXTAREA'].includes(document.activeElement.tagName))return;
  if(e.key!=='ArrowUp'&&e.key!=='ArrowDown')return;
  if(DOM.overlay&&DOM.overlay.classList.contains('on'))return;
  e.preventDefault();
  document.body.classList.add('key-nav');
  if(_lgKeyThrottle)return;_lgKeyThrottle=true;setTimeout(()=>{_lgKeyThrottle=false;},60);
  const items=[...DOM.lgList.querySelectorAll('.lg-group.open .lg-sym-item')];
  if(!items.length)return;
  let cur=items.findIndex(el=>el.dataset.sym===_lgActiveSym);
  let next=cur===-1?0:(e.key==='ArrowDown'?cur+1:cur-1);
  next=Math.max(0,Math.min(next,items.length-1));
  if(next===cur&&cur!==-1)return;
  _lgActiveSym=items[next].dataset.sym;
  items.forEach((el,i)=>el.classList.toggle('on',i===next));
  const el=items[next],relTop=el.offsetTop-DOM.lgList.offsetTop,h=el.offsetHeight;
  if(relTop-h*2.5<DOM.lgList.scrollTop)DOM.lgList.scrollTop=Math.max(0,relTop-h*2.5);
  else if(relTop+h*2>DOM.lgList.scrollTop+DOM.lgList.clientHeight)DOM.lgList.scrollTop=relTop+h*2-DOM.lgList.clientHeight;
  // Debounce load (300ms): lướt nhanh qua nhiều mã chỉ tải đúng mã dừng lại, không tải từng mã đã đi qua — huỷ lịch cũ mỗi lần có phím mới.
  clearTimeout(_lgKeyLoadTimer);
  _lgKeyLoadTimer=setTimeout(()=>loadLiteChart(_lgActiveSym),300);
});
// CHART POPOUT (mở panel CHART trong cửa sổ riêng, đồng bộ mã 2 chiều)
let _chartPopoutWin=null,_popoutPulse=0;
// CHART_POPOUT_CONTENT_H tính sẵn từ CSS cố định (720 chart+80 header+18 padding+34 footer); scrollbars=yes dự phòng.
const CHART_POPOUT_CONTENT_H=720+80+18+34;
// Hệ số thu hẹp bề rộng cửa sổ popout so với bề rộng tối đa ban đầu — 2 lần giảm dồn lại (giảm 10% rồi giảm thêm 5% nữa): 0.9 * 0.95 = 0.855.
const CHART_POPOUT_WIDTH_RATIO=0.855;
const CHART_POPOUT_ALIGN_KEY='chart_popout_align';
const getChartPopoutAlign=()=>_liteLSGet(CHART_POPOUT_ALIGN_KEY,'right');
const _popAlignSvg=l=>'<svg viewBox="0 0 14 14" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.15" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="2.5" width="9" height="9" rx="1.2"/><path d="'+(l?'M7 2.5H3.7a1.2 1.2 0 0 0-1.2 1.2v6.6a1.2 1.2 0 0 0 1.2 1.2H7z':'M7 2.5h3.3a1.2 1.2 0 0 1 1.2 1.2v6.6a1.2 1.2 0 0 1-1.2 1.2H7z')+'" fill="currentColor" stroke="none"/></svg>';
const _alignLeft=(b,w,a=getChartPopoutAlign())=>a==='left'?b.left:(b.left+Math.max(0,b.width-w));
function updatePopoutAlignBtn(){
  const a=getChartPopoutAlign(),btn=document.getElementById('lite-chart-popout-align-btn');
  document.documentElement.classList.toggle('popout-split-right',_isChartPopoutWindow&&a==='right');
  if(btn){btn.innerHTML=_popAlignSvg(a==='left');btn.title=a==='left'?'Căn TRÁI (Shift+X: đổi sang Phải)':'Căn PHẢI (Shift+X: đổi sang Trái)';}
}
function togglePopoutAlign(){
  const next=getChartPopoutAlign()==='left'?'right':'left';
  _liteLSSet(CHART_POPOUT_ALIGN_KEY,next);
  updatePopoutAlignBtn();
  if(!(_isChartPopoutWindow&&document.documentElement.classList.contains('popout-split-view'))){
    const box=_getPopupViewport(),w=_isChartPopoutWindow?(window.outerWidth||window.innerWidth):(_chartPopoutWin?.outerWidth||Math.min(1600,box.width-40)*CHART_POPOUT_WIDTH_RATIO);
    const targetWin=_isChartPopoutWindow?window:_chartPopoutWin;
    if(targetWin&&!targetWin.closed){try{targetWin.moveTo(_alignLeft(box,w,next),box.top);}catch(e){}}
  }
  _chartSyncChannel?.postMessage({type:'CHART_POPOUT_ALIGN_SYNC'});
}
const CHART_POPOUT_SIZE_KEY='chart_popout_size';
function openChartPopout(){
  if(_chartPopoutWin&&!_chartPopoutWin.closed){_chartPopoutWin.focus();return;}
  const sym=_liteSymbol||'VNINDEX',box=_getPopupViewport();
  let w=Math.min(1600,box.width-40)*CHART_POPOUT_WIDTH_RATIO,h=Math.min(box.height,CHART_POPOUT_CONTENT_H);
  try{const s=JSON.parse(_liteLSGet(CHART_POPOUT_SIZE_KEY,'{}')||'{}');if(s.w>300)w=Math.min(box.width,s.w);if(s.h>200)h=Math.min(box.height,s.h);}catch(e){}
  const align=getChartPopoutAlign(),url=window.location.origin+window.location.pathname+'?chartPopout=1&sym='+encodeURIComponent(sym);
  _chartPopoutWin=_openMaximizedWindow(url,'ChartPopout',w,h,0,0,'scrollbars=yes',align);
  if(!_chartPopoutWin){alert('Trình duyệt chặn popup!');return;}
}
let _popoutHealthAt=0,_preSplitRect=null,_splitForced65=false,_splitDragged=false,_splitCurPx=0,_splitCloseTmr=null,_splitCloseOnRz=null;
const _winW=()=>window.outerWidth||window.innerWidth||0,_winY=()=>Number.isFinite(window.screenY)?window.screenY:(window.screenTop||0);
const _inSplit=()=>{const c=document.documentElement.classList;return c.contains('popout-split-view')&&!c.contains('popout-split-closing');};
const _applySplit=(px,bW,mx=0.85)=>{_splitCurPx=Math.round(Math.min(bW*mx,Math.max(bW*0.35,Number.isFinite(+px)?+px:bW*0.65)));document.documentElement.style.setProperty('--popout-split-w',_splitCurPx+'px');};
const _clearSplitClose=()=>{clearTimeout(_splitCloseTmr);_splitCloseTmr=null;if(_splitCloseOnRz){window.removeEventListener('resize',_splitCloseOnRz);_splitCloseOnRz=null;}};
const _syncChartDraw=()=>{_liteApplyChartSizes();resizeLiteDrawCanvas();redrawLiteDrawings();};
const _syncSplitRight=()=>{mktRerenderVisible();if(DOM.triTabs?.querySelector('.tri-tab.on')?.dataset.tab==='treemap')renderTreemap(window._lastHmapData||{});};
const _popSplitExitRect=(b)=>{const r=_preSplitRect;_preSplitRect=null;let nw=r?.w??b.width,nh=r?.h??b.height,nt=r?.t??b.top;if(r&&_splitDragged){nw=Math.min(b.width,Math.max(320,_splitCurPx+4+r.c));_liteLSSet(CHART_POPOUT_SIZE_KEY,JSON.stringify({w:nw,h:nh}));}const nl=_alignLeft(b,nw),forced=_splitForced65;_splitForced65=false;_splitDragged=false;return{nl,nt,nw,nh,forced};};
const _placeWin=(l,t,w,h,expand)=>{try{if(expand){window.moveTo(l,t);window.resizeTo(w,h);}else{window.resizeTo(w,h);window.moveTo(l,t);}}catch(e){}};
const _snapWin=(l,t)=>{const sx=Number.isFinite(window.screenX)?window.screenX:(window.screenLeft||0);if(Math.abs(sx-l)>2)try{window.moveTo(l,t);}catch(e){}};
const _onWinRz=(cond,fn)=>{_clearSplitClose();const run=()=>{_clearSplitClose();fn();};if(cond())return run();_splitCloseOnRz=()=>{if(cond())run();};window.addEventListener('resize',_splitCloseOnRz);_splitCloseTmr=setTimeout(run,120);};
function _reflowPopout(dash,chart){
  if(dash){if(Date.now()-_popoutHealthAt>60000){_popoutHealthAt=Date.now();fetchHealth();}if(!_mktLoaded)triActivateTab('health');else if(Date.now()-_lastMktAt>=MKT_AUTO_REFRESH_MS)mktRefreshAll();}
  requestAnimationFrame(()=>{
    if(dash){if(_healthFullHistory.length)_healthRenderWindow();_syncSplitRight();}
    if(chart){if(_liteData.length){applyLitePaneLayout();renderLiteIndicators(true);setLiteRightOffset();}else _syncChartDraw();DOM.liteChartFrame?.focus();}
  });
}
function _togglePopoutDashView(force){
  if(!_isChartPopoutWindow||location.search.includes('embedded=1'))return;
  const root=document.documentElement,on=typeof force==='boolean'?force:!root.classList.contains('popout-dash-view');
  if(on&&root.classList.contains('popout-split-view')){_clearSplitClose();root.classList.remove('popout-split-view','popout-split-closing','popout-split-opening');root.style.removeProperty('--popout-split-w');$('lite-popout-split-btn')?.classList.remove('on');if(_preSplitRect){const x=_popSplitExitRect(_getPopupViewport());_onWinRz(()=>_winW()<=x.nw+24,()=>_snapWin(x.nl,x.nt));_placeWin(x.nl,x.nt,x.nw,x.nh,false);}}
  root.classList.toggle('popout-dash-view',on);window.scrollTo(0,0);
  DOM.liteChartPanel.classList.toggle('collapsed',on);_isChartPanelOpen=!on;
  _reflowPopout(on,!on);
}
function _togglePopoutSplitView(force){
  if(!_isChartPopoutWindow||location.search.includes('embedded=1'))return;
  const root=document.documentElement,isOpen=_inSplit(),on=typeof force==='boolean'?force:!isOpen;
  if(on===isOpen)return;
  const b=_getPopupViewport();
  if(on){
    const wasDash=root.classList.contains('popout-dash-view'),curW=Math.round(DOM.liteChartPanel.getBoundingClientRect().width||(window.innerWidth-16));
    root.classList.remove('popout-dash-view','popout-split-closing','popout-split-opening');DOM.liteChartPanel.classList.remove('collapsed');_isChartPanelOpen=true;
    _preSplitRect??={t:_winY(),w:_winW(),h:window.outerHeight||window.innerHeight,c:Math.max(0,_winW()-(window.innerWidth||0))};
    _splitForced65=(_preSplitRect.w/(b.width||1))*100>65;_splitDragged=false;
    _applySplit(_splitForced65?(b.width*0.65):(curW+12),b.width,0.65);
    root.classList.add('popout-split-view','popout-split-opening');$('lite-popout-split-btn')?.classList.add('on');window.scrollTo(0,0);if($('main-wrap'))$('main-wrap').scrollTop=0;
    _onWinRz(()=>_winW()>=b.width-24,()=>{root.classList.remove('popout-split-opening');_reflowPopout(true,false);if(wasDash&&_liteData.length)requestAnimationFrame(()=>applyLitePaneLayout());else if(_splitForced65||wasDash)requestAnimationFrame(_syncChartDraw);});
    _placeWin(b.left,_preSplitRect.t,b.width,_preSplitRect.h,true);
    return;
  }
  $('lite-popout-split-btn')?.classList.remove('on');root.classList.remove('popout-split-opening');root.classList.add('popout-split-closing');
  const x=_popSplitExitRect(b);
  _onWinRz(()=>_winW()<=x.nw+24,()=>{_snapWin(x.nl,x.nt);root.classList.remove('popout-split-view','popout-split-closing');root.style.removeProperty('--popout-split-w');window.scrollTo(0,0);if(x.forced)requestAnimationFrame(_syncChartDraw);DOM.liteChartFrame?.focus();});
  _placeWin(x.nl,x.nt,x.nw,x.nh,false);
}
(()=>{const rz=$('popout-split-resizer');let drag=false,raf=null;const end=()=>{if(!drag)return;drag=false;document.body.classList.remove('popout-resizing');_syncSplitRight();};rz?.addEventListener('pointerdown',e=>{e.preventDefault();drag=true;document.body.classList.add('popout-resizing');rz.setPointerCapture?.(e.pointerId);});rz?.addEventListener('pointermove',e=>{if(!drag)return;_splitDragged=true;const bW=window.innerWidth||_getPopupViewport().width;_applySplit(document.documentElement.classList.contains('popout-split-right')?(bW-e.clientX):e.clientX,bW);if(!raf)raf=requestAnimationFrame(()=>{raf=null;_syncChartDraw();});});rz?.addEventListener('pointerup',end);rz?.addEventListener('pointercancel',end);})();
$('lite-chart-popout-align-btn')?.addEventListener('click',togglePopoutAlign);
['lite-chart-popout-btn','hmap-popout-btn'].forEach(id=>$(id)?.addEventListener('click',openChartPopout));
$('lite-popout-split-btn')?.addEventListener('click',()=>_togglePopoutSplitView());$('lite-popout-dash-btn')?.addEventListener('click',()=>_togglePopoutDashView());$('popout-dash-close')?.addEventListener('click',()=>_togglePopoutDashView(false));
(()=>{const btn=$('lite-popout-split-btn');if(!btn)return;let menu=null;const close=()=>menu?.classList.remove('on');btn.addEventListener('contextmenu',e=>{
  e.preventDefault();if(!_isChartPopoutWindow||location.search.includes('embedded=1'))return;
  if(!menu){menu=document.createElement('div');menu.id='popout-size-menu';menu.className='popout-size-menu';document.body.appendChild(menu);document.addEventListener('pointerdown',ev=>{if(menu.classList.contains('on')&&!menu.contains(ev.target)&&ev.target!==btn)close();});['resize','blur'].forEach(ev=>window.addEventListener(ev,close));menu.addEventListener('click',ev=>{const bEl=ev.target.closest('button[data-pct]');if(!bEl)return;const pct=+bEl.dataset.pct,b=_getPopupViewport();close();if(_inSplit()){const bW=window.innerWidth||b.width;_splitDragged=true;_applySplit(bW*pct/100,bW);_syncChartDraw();_syncSplitRight();return;}const curW=_winW(),nh=window.outerHeight||window.innerHeight,nw=Math.min(b.width,Math.max(320,Math.round(b.width*pct/100))),nt=_winY(),nl=_alignLeft(b,nw);_liteLSSet(CHART_POPOUT_SIZE_KEY,JSON.stringify({w:nw,h:nh}));_onWinRz(()=>Math.abs(_winW()-nw)<=24,()=>_snapWin(nl,nt));_placeWin(nl,nt,nw,nh,nw>curW);});}
  const b=_getPopupViewport(),inSp=_inSplit(),cur=Math.round(((inSp?_splitCurPx:_winW())/((inSp?(window.innerWidth||b.width):b.width)||1))*100);
  menu.innerHTML='<div class="psm-hd">Khung Chart: '+cur+'%</div>'+[50,60,65,75,85].map(p=>'<button type="button" data-pct="'+p+'" class="'+(Math.abs(cur-p)<=2?'on':'')+'">'+p+'%'+(p===65?' (Mặc định Split)':'')+'</button>').join('');
  menu.classList.add('on');const r=btn.getBoundingClientRect(),mw=menu.offsetWidth||145;menu.style.top=(r.bottom+4)+'px';menu.style.left=Math.max(8,Math.min(window.innerWidth-mw-8,r.right-mw))+'px';
});})();
document.addEventListener('keydown',e=>{
  if(!_isChartPopoutWindow||e.key!=='Escape')return;
  const sm=$('popout-size-menu');if(sm?.classList.contains('on')){sm.classList.remove('on');e.preventDefault();return;}
  const root=document.documentElement,inDash=root.classList.contains('popout-dash-view'),inSplit=_inSplit(),inEmbed=window.parent!==window&&location.search.includes('embedded=1');
  if((!inDash&&!inSplit&&!inEmbed)||_liteTextEditPos||['input','textarea','select'].includes((e.target?.tagName||'').toLowerCase())||['overlay','journal-overlay','ts-nmod','ts-kmod'].some(id=>$(id)?.classList.contains('on'))||_liteSelectedId!=null||_liteLinePending||_liteChannelPending||_liteArcPending||_liteZigzagPending)return;
  e.preventDefault();if(inDash)_togglePopoutDashView(false);else if(inSplit)_togglePopoutSplitView(false);else{try{document.activeElement?.blur();window.parent?.closePopup?window.parent.closePopup():window.parent.postMessage({type:'POPUP_CLOSE'},'*');}catch(err){window.parent.postMessage({type:'POPUP_CLOSE'},'*');}}
},true);
function _onPopoutSyncMessage(e){
  if(!e||!e.data)return;
  const d=e.data;
  if(d.type==='POPOUT_PULSE'){_popoutPulse=Date.now();return;}
  if(d.type==='CHART_POPOUT_ALIGN_SYNC'){
    updatePopoutAlignBtn();
    if(_isChartPopoutWindow&&!document.documentElement.classList.contains('popout-split-view')){
      const b=_getPopupViewport();try{window.moveTo(_alignLeft(b,_winW()),b.top);}catch(err){}
    }
  }else if(d.type==='CHART_POPOUT_SYNC'&&d.symbol){
    const s=String(d.symbol).toUpperCase().trim();
    if(s&&s!==_liteSymbol){
      loadLiteChart(s,0,true);
    }
  }else if(d.type==='CHART_DRAW_SYNC'&&d.sym===_liteSymbol){
    loadLiteDrawings();redrawLiteDrawings();
  }else if(d.type==='FAVORITE_SYNC'){
    LG_FAVORITES=_lgLoadFavorites();
    _lgRenderList();
    _lgUpdateChartFavBtn();
  }else if(d.type==='JOURNAL_SYM_CLICK'&&d.symbol){
    const sym=String(d.symbol).toUpperCase().trim();
    if(sym)_hmapDesktopClick(sym);
  }else if(d.type==='JOURNAL_SYM_DBLCLICK'&&d.symbol){
    const sym=String(d.symbol).toUpperCase().trim();
    if(sym)openChart(sym);
  }else if(d.type==='JOURNAL_CLOSE'){closeJournal();}else if(d.type==='POPUP_CLOSE'){closePopup();}else if(d.type==='TS_NEWS_CLOSE'){_tsCloseNews();
  }else if(d.type==='CHART_EMBED_SYM_CHANGE'&&d.symbol){
    const s=String(d.symbol).toUpperCase().trim();
    if(!s)return;
    _sym=s;
    _updateSymDisplay(s);
    ['vnd-cs','vnd-sum','news','kqkd'].forEach(t=>{
      if(_tab===t){if(IFRAME_LAZY[t]){const f=$('iframe-'+t);if(f)f.src=IFRAME_LAZY[t](s);}else if(t==='kqkd')_kqkdLoad(s,1);else if(t==='news')_tsLoadNews(false,'pop');}
    });
  }
}
window.addEventListener('message',_onPopoutSyncMessage);
_chartSyncChannel?.addEventListener('message',_onPopoutSyncMessage);
(function(){
  if(!_isChartPopoutWindow)return;
  if(!_isEmbed){_chartSyncChannel?.postMessage({type:'POPOUT_PULSE'});setInterval(()=>_chartSyncChannel?.postMessage({type:'POPOUT_PULSE'}),1000);}
  _liteLSSet('chart_popout_open','1');
  window.addEventListener('beforeunload',()=>{_liteLSSet('chart_popout_open','0');});
  document.documentElement.classList.add('chart-popout-mode');
  DOM.liteChartPanel.classList.remove('collapsed');_isChartPanelOpen=true;
  if(!DOM.liteFireantIframe.src||DOM.liteFireantIframe.src==='about:blank')DOM.liteFireantIframe.src='https://fireant.vn/charts';
  const qsym=(new URLSearchParams(window.location.search).get('sym')||'').trim();
  if(qsym){_liteSymbol=qsym.toUpperCase();}
  if(!IS_MOBILE()){
    if(!location.search.includes('embedded=1')){const mw=$('main-wrap');if(mw&&DOM.liteChartPanel){mw.parentNode.insertBefore(DOM.liteChartPanel,mw.nextSibling);document.documentElement.classList.add('popout-detached-chart');}}
    let _tmr=null;
    window.addEventListener('resize',()=>{
      clearTimeout(_tmr);
      _tmr=setTimeout(()=>{if(!document.documentElement.classList.contains('popout-split-view')&&window.outerWidth>300)_liteLSSet(CHART_POPOUT_SIZE_KEY,JSON.stringify({w:window.outerWidth,h:window.outerHeight}));},300);
    });
  }
})();

// INIT
async function init(){
  if(location.search.includes('r='))history.replaceState(null,'',location.pathname);
  initSoundNotifyBtn();
  initDesktopNotifyBtn();
  updatePopoutAlignBtn();
  bindLiteChartControls();
  bindAlertControls();
  if(IS_MOBILE()){
    DOM.liteChartPanel.classList.remove('collapsed');
    _isChartPanelOpen=true;
  }
  let _off=false;
  const _checkConn=async()=>{
    if(document.hidden&&!_off)return;
    try{
      const ok=(await fetch('/data/market_health.json?t='+Date.now(),{cache:'no-cache'})).ok;
      if(ok&&_off){_off=false;window.location.reload();}else if(!ok)_off=true;
    }catch(e){_off=true;}
  };
  if(!_isEmbed)setInterval(_checkConn,2500);
  await _loadMarketBundle();
  loadLiteChart(_liteSymbol);
  if(_isChartPopoutWindow&&!_isEmbed)DOM.liteChartFrame?.focus();
  const jobs=[fetchSigs(),fetchHmap(),_loadStockInfoBundle()];
  if(!_isEmbed)jobs.push(loadConfig(),loadAlerts(),pollAlertFeed(false));
  if(!_isChartPopoutWindow)jobs.push(fetchHealth());
  await Promise.all(jobs);
  if(!_isChartPopoutWindow)triActivateTab('health');
  _lgFillMissingQuotes(true);
  setInterval(fetchSigs,SIG_TTL*1000);
  setInterval(_liteQuietRefreshChart,LITE_CHART_AUTOREFRESH_SEC*1000);
  if(_isEmbed)return;
  setInterval(()=>{if(!_isChartPopoutWindow||_canPollMkt()){if(_isChartPopoutWindow)_popoutHealthAt=Date.now();fetchHealth();}},HEALTH_TTL*1000);
  setInterval(()=>pollAlertFeed(true),ALERT_POLL_SEC*1000);
  let _lastGlobalAt=Date.now();
  const _refreshGlobalCards=async()=>{const p=document.querySelector('.indices-panel');if(document.hidden||!p||p.offsetParent===null)return;_lastGlobalAt=Date.now();try{const j=await fetch('/api/quote_extra?syms=GOLD,BTC,DJI,DXY,WTI,BRENT').then(r=>r.json());if(j?.data){window._lastHmapData=Object.assign({},window._lastHmapData,j.data);if(window._lastIdxRes)renderIndices(window._lastIdxRes);}}catch(e){}};
  setInterval(_refreshGlobalCards,60000);
  window.addEventListener('storage',e=>{if(e.key===DESKTOP_NOTIFY_KEY)syncDesktopNotifyBtn();else if(e.key===SOUND_NOTIFY_KEY)syncSoundNotifyBtn();});
  document.addEventListener('visibilitychange',()=>{
    if(!document.hidden){
      _checkConn();_suppressFlashUntil=Date.now()+10000;
      if(Date.now()-_lastGlobalAt>=60000)_refreshGlobalCards();
      if(_mktLoaded&&_canPollMkt()&&Date.now()-_lastMktAt>=MKT_AUTO_REFRESH_MS)mktRefreshAll();
      if(_pendingHmapData){
        renderHeatmap(_pendingHmapData);if(DOM.tsSidebar?.classList.contains('on'))_updateTradeSidebar(_pendingHmapData[_liteSymbol]);if(typeof _liteSyncLive==='function')_liteSyncLive(_pendingHmapData[_liteSymbol]);
        const activeTab=DOM.triTabs?.querySelector('.tri-tab.on')?.dataset.tab;
        if(activeTab==='treemap')renderTreemap(_pendingHmapData);
        if(_lastStrengthRows.length)renderStrengthList(_lastStrengthRows);
        _pendingHmapData=null;
      }
    }
  });
  window.addEventListener('focus',()=>{_suppressFlashUntil=Date.now()+10000;});
}
// Tính lại layout thẻ CHART (main+RSI+MACD+pane+right offset). Tách hàm riêng vì orientationchange
// gọi lại nhiều lần — trên iOS Safari, đo 1 lần dễ kẹt kích thước cũ khiến chart lệch vị trí.
let _liteLastPaneSz=null;
function _liteRelayoutViewport(){
  // Popout CHART trên mobile: reset scroll về 0 sau mỗi lần đo — iOS Safari giữ scrollTop cũ khi
  // 100dvh co giãn. Chỉ áp dụng IS_MOBILE() vì popout cũng mở trên desktop, không tự cuộn ở đó.
  if(_isChartPopoutWindow&&IS_MOBILE()){window.scrollTo(0,0);document.documentElement.scrollTop=0;document.body.scrollTop=0;}
  const cw=DOM.liteChart?.clientWidth||0,ch=DOM.liteChartFrame?.clientHeight||0;
  _liteApplyChartSizes();
  // Tính lại pane layout khi kích thước khung thực sự đổi; bỏ setLiteRightOffset() lúc đang bật/tắt Split để Chart không co giật zoom.
  if(_liteData.length&&(!_liteLastPaneSz||_liteLastPaneSz.h!==ch||Math.abs(_liteLastPaneSz.w-cw)>2)){
    _liteLastPaneSz={w:cw,h:ch};applyLitePaneLayout();
    const cl=document.documentElement.classList;
    if(!cl.contains('popout-split-view')&&!cl.contains('popout-split-closing'))setLiteRightOffset();
  }
}
window.addEventListener('orientationchange',()=>{
  // Đo lại nhiều mốc thời gian (150/350/600/900ms) — lần đo cuối ghi đè lần sai trước, đảm bảo khớp
  // khi dvh/viewport ổn định. orientationchange chỉ bắn trên di động nên khỏi cần IS_MOBILE().
  [0,150,350,600,900].forEach(delay=>setTimeout(_liteRelayoutViewport,delay));
});
init();
"""