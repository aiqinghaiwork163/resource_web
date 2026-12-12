#!/usr/bin/env python3
"""
TMDB Crawler v5 - Collector with Retry
优化：添加重试机制、增加超时时间
"""
import os
import sys
import json
import time
import socket
import ssl
import gzip
import io
from datetime import datetime
from collections import deque

API_KEY=os.getenv("TMDB_API_KEY")
if not API_KEY:
    raise RuntimeError("环境变量 TMDB_API_KEY 未设置")

MAX_PAGES = 3
MAX_SIMILAR_DEPTH = 1
MAX_SIMILAR_PER_ITEM = 5
MAX_DISCOVER_PAGES = 2

# 重试配置
MAX_RETRIES = 3
RETRY_DELAY = 5  # 重试间隔秒数
SOCKET_TIMEOUT = 20  # 增加超时时间到20秒

ENDPOINTS = {
    "趋势(日)": "trending/all/day",
    "趋势(周)": "trending/all/week",
    "电影-热门": "movie/popular",
    "电影-影院": "movie/now_playing",
    "电影-即将": "movie/upcoming",
    "电影-Top评分": "movie/top_rated",
    "剧集-热门": "tv/popular",
    "剧集-今日播出": "tv/airing_today",
    "剧集-正在播出": "tv/on_the_air",
    "剧集-Top评分": "tv/top_rated",
}

DISCOVER_MOVIE = [
    {"label": "电影-发现-高分", "params": {"sort_by": "vote_average.desc", "vote_count.gte": 1000}},
    {"label": "电影-发现-2024热门", "params": {"sort_by": "popularity.desc", "primary_release_year": 2024}},
    {"label": "电影-发现-2025热门", "params": {"sort_by": "popularity.desc", "primary_release_year": 2025}},
    {"label": "电影-发现-动作", "params": {"sort_by": "popularity.desc", "with_genres": 28}},
    {"label": "电影-发现-科幻", "params": {"sort_by": "popularity.desc", "with_genres": 878}},
    {"label": "电影-发现-恐怖", "params": {"sort_by": "popularity.desc", "with_genres": 27}},
    {"label": "电影-发现-喜剧", "params": {"sort_by": "popularity.desc", "with_genres": 35}},
    {"label": "电影-发现-动画", "params": {"sort_by": "popularity.desc", "with_genres": 16}},
]

DISCOVER_TV = [
    {"label": "剧集-发现-高分", "params": {"sort_by": "vote_average.desc", "vote_count.gte": 500}},
    {"label": "剧集-发现-2024热门", "params": {"sort_by": "popularity.desc", "first_air_date_year": 2024}},
    {"label": "剧集-发现-2025热门", "params": {"sort_by": "popularity.desc", "first_air_date_year": 2025}},
    {"label": "剧集-发现-美剧", "params": {"sort_by": "popularity.desc", "with_origin_country": "US"}},
    {"label": "剧集-发现-韩剧", "params": {"sort_by": "popularity.desc", "with_origin_country": "KR"}},
    {"label": "剧集-发现-日剧", "params": {"sort_by": "popularity.desc", "with_origin_country": "JP"}},
    {"label": "剧集-发现-动漫", "params": {"sort_by": "popularity.desc", "with_genres": 16}},
]

_TMDB_IP = None

def _resolve_ip():
    global _TMDB_IP
    if _TMDB_IP:
        return _TMDB_IP
    try:
        _TMDB_IP = socket.getaddrinfo("www.themoviedb.org", 443, socket.AF_INET)[0][4][0]
    except Exception:
        pass
    return _TMDB_IP

_resolve_ip()

def log(m):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {m}", flush=True)

def _decode_chunked(data: bytes) -> bytes:
    """解码 HTTP chunked transfer encoding 的 body"""
    result = b""
    while data:
        # chunk 行格式: <hex_size>\r\n<data>\r\n
        if b"\r\n" not in data:
            result += data  # 剩余数据直接追加
            break
        size_line, rest = data.split(b"\r\n", 1)
        size_line = size_line.strip()
        if not size_line:
            break
        try:
            chunk_size = int(size_line, 16)
        except ValueError:
            # 非法 chunk size，尝试原样返回
            result += data
            break
        if chunk_size == 0:
            break  # 最后的 chunk
        if len(rest) < chunk_size:
            result += rest
            break
        result += rest[:chunk_size]
        data = rest[chunk_size + 2:]  # +2 跳过 \r\n
    return result

def tmdb_fetch(ep, p=1, extra_params=None):
    """带重试的API请求"""
    for attempt in range(MAX_RETRIES):
        ip = _TMDB_IP or _resolve_ip()
        if not ip:
            return None
        
        path = f"/3/{ep}?api_key={API_KEY}&language=zh-CN&page={p}"
        if extra_params:
            for k, v in extra_params.items():
                path += f"&{k}={v}"
        
        s = None
        try:
            s = socket.create_connection((ip, 443), 10)
            ctx = ssl.create_default_context()
            ss = ctx.wrap_socket(s, server_hostname="api.themoviedb.org")
            ss.settimeout(SOCKET_TIMEOUT)
            ss.sendall(
                f"GET {path} HTTP/1.1\r\nHost: api.themoviedb.org\r\n"
                f"Accept: application/json\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n".encode()
            )
            r = b""
            while True:
                try:
                    c = ss.recv(65536)
                    if not c:
                        break
                    r += c
                except socket.timeout:
                    break
            
            # 解析响应 — 分离头部和body
            if b"\r\n\r\n" in r:
                raw_headers, body = r.split(b"\r\n\r\n", 1)
                if not body:
                    if attempt == MAX_RETRIES - 1:
                        return None
                    continue

                # 解析头部（不区分大小写）
                header_text = raw_headers.decode("utf-8", errors="replace").lower()
                is_chunked = "transfer-encoding: chunked" in header_text
                is_gzip = "content-encoding: gzip" in header_text

                # 处理 chunked transfer encoding
                if is_chunked:
                    body = _decode_chunked(body)

                # 处理 gzip 压缩
                if is_gzip:
                    try:
                        body = gzip.decompress(body)
                    except Exception:
                        pass  # 可能不是真正的 gzip

                # 解析 JSON，容错非 UTF-8 字节
                try:
                    text = body.decode("utf-8", errors="replace")
                    return json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    pass
            
            # 如果是最后一次重试，返回None
            if attempt == MAX_RETRIES - 1:
                return None
                
        except (socket.timeout, ConnectionError, OSError) as e:
            if attempt < MAX_RETRIES - 1:
                log(f"⚠ 请求超时，{RETRY_DELAY}秒后重试 ({attempt+1}/{MAX_RETRIES})")
                time.sleep(RETRY_DELAY)
            else:
                log(f"❌ 请求失败: {ep} (已重试{MAX_RETRIES}次)")
                return None
        finally:
            if s:
                try:
                    s.close()
                except:
                    pass
    
    return None

def collect_titles():
    """收集所有标题"""
    titles = {}  # 用dict去重，key是 (type, id)
    total_items = 0
    
    log("🎬 开始收集TMDB标题...")
    
    # 1. 标准端点
    for name, ep in ENDPOINTS.items():
        log(f"📡 {name}: {ep}")
        for page in range(1, MAX_PAGES + 1):
            data = tmdb_fetch(ep, page)
            if not data or "results" not in data:
                log(f"  ⚠ 第{page}页无数据")
                break
            
            for item in data["results"]:
                item_type = "movie" if "title" in item else "tv"
                item_id = item.get("id")
                if item_id and (item_type, item_id) not in titles:
                    titles[(item_type, item_id)] = {
                        "id": item_id,
                        "type": item_type,
                        "title": item.get("title") or item.get("name"),
                        "original_title": item.get("original_title") or item.get("original_name"),
                        "vote_average": item.get("vote_average"),
                        "popularity": item.get("popularity"),
                        "poster_path": item.get("poster_path"),
                        "backdrop_path": item.get("backdrop_path"),
                        "overview": item.get("overview"),
                        "release_date": item.get("release_date") or item.get("first_air_date"),
                    }
                    total_items += 1
            
            log(f"  ✅ 第{page}页: {len(data['results'])}条, 总计: {total_items}")
            
            if page >= data.get("total_pages", 1):
                break
            
            time.sleep(0.5)  # 请求间隔
    
    # 2. Discover电影
    for cfg in DISCOVER_MOVIE:
        log(f"🎬 {cfg['label']}")
        for page in range(1, MAX_DISCOVER_PAGES + 1):
            data = tmdb_fetch("discover/movie", page, cfg["params"])
            if not data or "results" not in data:
                break
            
            for item in data["results"]:
                item_id = item.get("id")
                if item_id and ("movie", item_id) not in titles:
                    titles[("movie", item_id)] = {
                        "id": item_id,
                        "type": "movie",
                        "title": item.get("title"),
                        "original_title": item.get("original_title"),
                        "vote_average": item.get("vote_average"),
                        "popularity": item.get("popularity"),
                        "poster_path": item.get("poster_path"),
                        "backdrop_path": item.get("backdrop_path"),
                        "overview": item.get("overview"),
                        "release_date": item.get("release_date"),
                    }
                    total_items += 1
            
            log(f"  ✅ 第{page}页: {len(data['results'])}条")
            time.sleep(0.5)
    
    # 3. Discover剧集
    for cfg in DISCOVER_TV:
        log(f"📺 {cfg['label']}")
        for page in range(1, MAX_DISCOVER_PAGES + 1):
            data = tmdb_fetch("discover/tv", page, cfg["params"])
            if not data or "results" not in data:
                break
            
            for item in data["results"]:
                item_id = item.get("id")
                if item_id and ("tv", item_id) not in titles:
                    titles[("tv", item_id)] = {
                        "id": item_id,
                        "type": "tv",
                        "title": item.get("name"),
                        "original_title": item.get("original_name"),
                        "vote_average": item.get("vote_average"),
                        "popularity": item.get("popularity"),
                        "poster_path": item.get("poster_path"),
                        "backdrop_path": item.get("backdrop_path"),
                        "overview": item.get("overview"),
                        "release_date": item.get("first_air_date"),
                    }
                    total_items += 1
            
            log(f"  ✅ 第{page}页: {len(data['results'])}条")
            time.sleep(0.5)
    
    # 保存结果
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = f"/tmp/tmdb_titles_{timestamp}.json"
    
    titles_list = list(titles.values())
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(titles_list, f, ensure_ascii=False, indent=2)
    
    log(f"\n✅ 收集完成!")
    log(f"📊 总计: {len(titles_list)} 个标题")
    log(f"📁 保存到: {output_file}")
    
    return output_file

if __name__ == "__main__":
    collect_titles()
