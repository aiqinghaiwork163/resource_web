"""缓存预热任务:定期访问热门接口,保持缓存热度。"""
import time
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# 需要预热的热门接口列表
WARM_ENDPOINTS = [
    "/",                    # 首页
    "/api/stats",           # 统计数字
    "/api/hot_searches",    # 热门搜索
    "/api/keywords",        # 关键词列表
]

def warm_cache(app):
    """预热缓存:依次访问热门接口,触发缓存写入。"""
    with app.app_context():
        with app.test_client() as client:
            for endpoint in WARM_ENDPOINTS:
                try:
                    t0 = time.time()
                    resp = client.get(endpoint)
                    elapsed = (time.time() - t0) * 1000
                    logger.info(f"[cache_warm] {endpoint} -> {resp.status_code} ({elapsed:.0f}ms)")
                except Exception as e:
                    logger.warning(f"[cache_warm] {endpoint} failed: {e}")

def start_cache_warmer(app, interval=300):
    """启动后台缓存预热线程。
    
    Args:
        app: Flask app 实例
        interval: 预热间隔(秒),默认 300s (5分钟)
    """
    import threading
    
    def _warmer():
        while True:
            time.sleep(interval)
            try:
                warm_cache(app)
            except Exception as e:
                logger.error(f"[cache_warm] error: {e}")
    
    t = threading.Thread(target=_warmer, daemon=True, name="cache_warmer")
    t.start()
    logger.info(f"[cache_warm] 后台预热线程已启动,间隔 {interval}s")
    return t