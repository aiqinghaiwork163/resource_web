#!/usr/bin/env python3
"""
TMDB Crawler v4 - Importer
职责：读取 collector 产出的 JSON，逐条搜索并导入数据库。
特性：
- robust search timeout：单条超时不影响整批
- progress 文件：支持中断后续传
- 批处理 commit
"""
import os
import sys
import json
import time
import socket
import subprocess
import threading
from datetime import datetime

import requests
import pymysql

SEARCH_APIS = [
    u.strip()
    for u in (os.environ.get("SEARCH_API", "") or "").replace(",", "\n").splitlines()
    if u.strip()
] or []
# Fallback endpoints from DB settings / app config (primary in .env may be stale/dead).
# Public pansou mirrors are DNS-blackholed / TLS-filtered from this host; the
# local Docker pansou instance is the working backend. Its IP is resolved
# dynamically at startup (see _pansou_container_ip) because it changes on restart.
for _u in ("http://10.200.1.5:8888/api/search",):
    if _u not in SEARCH_APIS:
        SEARCH_APIS.append(_u)


def _resolves(url):
    host = url.split("//", 1)[-1].split("/", 1)[0].split(":")[0]
    try:
        socket.getaddrinfo(host, 443, socket.AF_INET)
        return True
    except Exception:
        return False



DB_HOST = os.environ.get("DB_HOST", "127.0.0.1")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_USER = os.environ.get("DB_USER", "root")
DB_PASSWORD = os.environ.get("DB_PASSWORD")
if not DB_PASSWORD:
    raise RuntimeError("环境变量 DB_PASSWORD 未设置")
DB_NAME = os.environ.get("DB_NAME", "pan_resource")

BATCH_SIZE = 200
SEARCH_TIMEOUT = int(os.environ.get("SEARCH_TIMEOUT", "8"))
PROGRESS_FILE = "/tmp/tmdb_import_progress.json"

# resources table column limits (VARCHAR length in characters).
TITLE_MAX_LEN = 500
KEYWORD_MAX_LEN = 100
PASSWORD_MAX_LEN = 100


def _clip(s, max_len):
    """Truncate to max_len characters, keeping MySQL VARCHAR happy."""
    s = s or ""
    return s if len(s) <= max_len else s[:max_len]


def log(m):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {m}", flush=True)


# Drop endpoints whose host no longer resolves (NXDOMAIN wastes 2 retries per title).
_SEARCH_ALL = SEARCH_APIS
SEARCH_APIS = [u for u in _SEARCH_ALL if _resolves(u)]
for _skipped in [u for u in _SEARCH_ALL if u not in SEARCH_APIS]:
    log(f"⚠ 搜索接口域名无法解析，已跳过: {_skipped}")


def _today_str():
    return datetime.now().strftime("%Y-%m-%d")


def load_progress(path):
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except Exception:
        data = {}

    if data.get("date") != _today_str():
        return {"imported": 0, "last_index": -1, "date": _today_str()}
    return data


def save_progress(path, imported, last_index):
    with open(path, "w") as f:
        json.dump({"imported": imported, "last_index": last_index, "date": _today_str()}, f)


def _pansou_container_ip():
    """Resolve the local pansou container's current IP.

    The container IP changes on every restart (10.200.1.8 -> 10.200.1.5, ...),
    so a hardcoded address goes stale and every search silently fails.
    """
    for cmd in (
        ["docker", "inspect", "-f",
         "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
         "resource_web_n200_pansou"],
        ["docker", "inspect", "-f",
         "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
         "pansou"],
    ):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            ip = out.stdout.strip().split()[0] if out.stdout.strip() else ""
            if ip:
                return ip
        except Exception:
            continue
    return None


# Resolve live container IP and prepend it as the preferred endpoint.
_pansou_ip = _pansou_container_ip()
if _pansou_ip:
    _live = f"http://{_pansou_ip}:8888/api/search"
    if _live not in SEARCH_APIS:
        SEARCH_APIS.insert(0, _live)
    log(f"✅ 本地 pansou 已连接: {_live}")
else:
    log("⚠ 无法解析本地 pansou 容器 IP，仅使用静态端点")


# Cloudflare-backed search hosts fail TLS through the system HTTP proxy
# (SSLZeroReturnError). Bypass proxy env for these hosts.
_SESSION = requests.Session()
_SESSION.trust_env = False


def _post_search(url, kw, timeout):
    """Single POST attempt. Returns parsed payload dict or None."""
    for attempt in range(2):
        try:
            resp = _SESSION.post(url, json={"kw": kw, "limit": 30}, timeout=timeout)
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            pass
        if attempt == 0:
            time.sleep(2)
    return None


def search_api_with_timeout(kw, timeout=SEARCH_TIMEOUT):
    """Try each endpoint in order, with retries.

    Cloudflare-backed hosts intermittently drop TLS (SSLZeroReturnError),
    so a single failed attempt must not abort the batch.

    If every endpoint fails (e.g. the local pansou container restarted and
    changed IP), re-resolve the container IP once and retry before giving up.
    """
    for round_no in (1, 2):
        result = [None]

        def target():
            for url in SEARCH_APIS:
                payload = _post_search(url, kw, timeout)
                if payload is not None:
                    result[0] = payload
                    return

        t = threading.Thread(target=target)
        t.start()
        t.join(timeout * len(SEARCH_APIS) + 15)
        if t.is_alive():
            log(f"  ⚠ 搜[{kw}]: timeout after {timeout}s")
            return []
        if result[0] is not None:
            merged = result[0].get("data", {}).get("merged_by_type", {})
            items = []
            for src, its in merged.items():
                items.extend(its)
            return items

        # All endpoints failed -> maybe the container IP moved. Re-resolve.
        if round_no == 1:
            new_ip = _pansou_container_ip()
            if new_ip:
                live = f"http://{new_ip}:8888/api/search"
                if live not in SEARCH_APIS:
                    SEARCH_APIS.insert(0, live)
                log(f"  ↻ 搜[{kw}]: 重解析 pansou IP -> {new_ip}，重试一次")
                continue
            log(f"  ↻ 搜[{kw}]: 重解析 pansou IP 失败，重试一次")

    log(f"  ✗ 搜[{kw}]: 所有搜索接口均失败")
    return []


_INSERT_SQL = (
    "INSERT INTO resources(url,title,keyword,password,source,datetime,created_at) "
    "VALUES(%s,%s,%s,%s,%s,%s,%s)"
)


def _flush(cur, rows):
    """Insert a batch; on failure fall back to row-by-row so one bad row
    does not discard the whole batch. Returns rows inserted."""
    try:
        cur.executemany(_INSERT_SQL, rows)
        return cur.rowcount
    except Exception as e:
        log(f"  ⚠ 批量插入失败({e})，转为逐条插入")
        n = 0
        for row in rows:
            try:
                cur.execute(_INSERT_SQL, row)
                n += 1
            except Exception as e2:
                log(f"  ✗ 单条插入失败 url={str(row[0])[:60]}: {e2}")
        return n


def import_db(items, kw):
    if not items:
        return 0
    try:
        c = pymysql.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            charset="utf8mb4",
            connect_timeout=5,
        )
        cur = c.cursor()
        nw = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        existing = set()
        rows_to_insert = []
        imp = 0
        for it in items:
            url = it.get("url") or ""
            if not url or url in existing:
                continue
            cur.execute("SELECT 1 FROM resources WHERE url=%s", (url,))
            if cur.fetchone():
                existing.add(url)
                continue
            title = it.get("note") or it.get("title") or kw
            # resources.title is VARCHAR(500); pansou titles with full synopses
            # reach ~557 chars -> MySQL error 1406, dropping the whole batch.
            title = _clip(title, TITLE_MAX_LEN)
            pw = it.get("password") or ""
            src = (it.get("source") or it.get("type") or "other").lower()
            rows_to_insert.append((url, title, _clip(kw, KEYWORD_MAX_LEN), _clip(pw, PASSWORD_MAX_LEN), src, nw, nw))
            existing.add(url)
            if len(rows_to_insert) >= 500:
                imp += _flush(cur, rows_to_insert)
                rows_to_insert.clear()
        if rows_to_insert:
            imp += _flush(cur, rows_to_insert)
        c.commit()
        cur.close()
        c.close()
        return imp
    except Exception as e:
        log(f"  ✗ DB导入: {e}")
        return 0


def main():
    if len(sys.argv) < 2:
        print("用法: python3.11 tmdb_import_v4.py /tmp/tmdb_titles_*.json")
        sys.exit(1)

    path = sys.argv[1]
    if not os.path.exists(path):
        log(f"文件不存在: {path}")
        sys.exit(1)

    with open(path, "r") as f:
        all_titles = json.load(f)

    total = len(all_titles)
    log("=" * 60)
    log(f"TMDB Importer v4 启动")
    log(f"  输入: {path}")
    log(f"  标题数: {total}")
    log("=" * 60)

    progress = load_progress(PROGRESS_FILE)
    imported_total = progress.get("imported", 0)
    start_index = progress.get("last_index", -1) + 1
    log(f"  断点续传: 从第 {start_index + 1} 条继续，已导入 {imported_total}")

    imp = imported_total
    for batch_start in range(start_index, total, BATCH_SIZE):
        batch = all_titles[batch_start:batch_start + BATCH_SIZE]
        batch_num = batch_start // BATCH_SIZE + 1
        total_batches = (total + BATCH_SIZE - 1) // BATCH_SIZE
        log(f"\n  批次 {batch_num}/{total_batches} (标题 {batch_start + 1}-{min(batch_start + BATCH_SIZE, total)})")

        for i, t in enumerate(batch, 1):
            kw = t["title"]
            global_i = batch_start + i
            if global_i % 100 == 0 or global_i == total:
                log(f"  进度: {global_i}/{total}, 已导入: {imp}")
            try:
                its = search_api_with_timeout(kw)
                if its:
                    n = import_db(its, kw)
                    imp += n
            except Exception as e:
                log(f"  ✗ 搜[{kw}]: {e}")
            save_progress(PROGRESS_FILE, imp, global_i)
            time.sleep(0.05)

        log(f"  批次 {batch_num} 完成，累计导入: {imp}")

    log(f"\n{'=' * 60}")
    log(f"🎉 完成!")
    log(f"  作品总数: {total}")
    log(f"  新增资源: {imp}")
    log(f"{'=' * 60}")


if __name__ == "__main__":
    main()
