# /vol2/1000/docker/resource_web/ 项目审查报告

## 1. Docker 配置安全性

### 高危问题
| 问题 | 位置 | 风险等级 | 说明 |
|------|------|----------|------|
| Redis 裸端口暴露 | docker-compose.yml:6 | 🔴 高 | `6379:6379` 直接暴露到主机，无密码、无网络隔离 |
| 数据库密码硬编码 | docker-compose.yml:31 | 🔴 高 | `DB_PASSWORD=resource_db_2026` 明文写在 compose 文件中 |
| TMDB API Key 硬编码 | docker-compose.yml:27 | 🔴 高 | `TMDB_API_KEY=91f7...08` 明文暴露 |
| Trakt Client ID 硬编码 | docker-compose.yml:28 | 🟡 中 | `TRAKT_CLIENT_ID=d9e6343426cc0f5` 明文暴露 |
| 重复环境变量定义 | docker-compose.yml:22-38 | 🟡 中 | DB_HOST/PORT/USER/PASSWORD/NAME 各定义了两次 |
| 残留模板变量 | docker-compose.yml:25 | 🟡 中 | `DB_PASSWORD=***` 看起来是未清理的模板 |
| 缺少 healthcheck | docker-compose.yml | 🟡 中 | Redis 和 Flask 容器都没有健康检查 |

### 中危问题
| 问题 | 位置 | 风险等级 | 说明 |
|------|------|----------|------|
| Redis 无密码认证 | docker-compose.yml:8 | 🟡 中 | `redis-server --appendonly yes` 未设置 `requirepass` |
| 无 .dockerignore | 项目根目录 | 🟡 中 | 可能将 .git、.env、__pycache__ 等敏感文件打入镜像 |
| 外部网络依赖 | docker-compose.yml:47-48 | 🟡 中 | 依赖外部 `resource_db_default` 网络，环境迁移困难 |

### 优化建议
1. **Redis 安全加固**
   ```yaml
   redis:
     command: >
       redis-server
       --appendonly yes
       --requirepass ${REDIS_PASSWORD:?请设置 REDIS_PASSWORD}
       --maxmemory 256mb
       --maxmemory-policy allkeys-lru
     environment:
       - REDIS_PASSWORD=${REDIS_PASSWORD}
   ```

2. **敏感信息移出 compose 文件**
   ```yaml
   # docker-compose.yml 中只保留变量引用
   environment:
     - DB_PASSWORD=${DB_PASSWORD:?请设置 DB_PASSWORD}
     - TMDB_API_KEY=${TMDB_API_KEY:?请设置 TMDB_API_KEY}
     - TRAKT_CLIENT_ID=${TRAKT_CLIENT_ID}
   ```

3. **清理重复变量**
   - 删除第 22-24 行和第 29-32 行的重复定义

4. **添加健康检查**
   ```yaml
   resource-web:
     healthcheck:
       test: ["CMD", "curl", "-f", "http://localhost:5000/api/health"]
       interval: 30s
       timeout: 5s
       retries: 3
       start_period: 10s
   redis:
     healthcheck:
       test: ["CMD", "redis-cli", "-a", "${REDIS_PASSWORD}", "ping"]
       interval: 30s
       timeout: 5s
       retries: 3
   ```

5. **创建 .dockerignore**
   ```
   .git
   .env
   .env.*
   __pycache__
   *.pyc
   .gitignore
   README.md
   *.md
   docker-compose*.yml
   Dockerfile*
   .venv
   venv
   node_modules
   ```

6. **移除外部网络依赖**
   - 如果不需要与外部容器通信，改为使用默认 bridge 或自定义内部网络

---

## 2. Flask 生产配置

### Gunicorn 配置
| 项目 | 当前值 | 建议值 | 说明 |
|------|--------|--------|------|
| workers | 4 | `2-4` (基于 CPU) | 公式：`(2 x CPU核心数) + 1`，当前 4 个合理 |
| threads | 2 | 可移除 | 线程与 worker 混用可能增加复杂性，纯 async 场景可考虑 |
| timeout | 30s | 60s | 导入任务和外部 API 调用可能需要更长时间 |
| 日志配置 | 仅 access-log 到 stdout | 添加 --log-config | 建议配置结构化日志 |
| 最大请求数 | 未设置 | --max-requests 1000 | 防止内存泄漏 |

### 优化后的启动命令
```bash
CMD [
  "gunicorn",
  "--bind", "0.0.0.0:5000",
  "--workers", "4",
  "--timeout", "60",
  "--graceful-timeout", "30",
  "--max-requests", "1000",
  "--max-requests-jitter", "50",
  "--access-logfile", "-",
  "--error-logfile", "-",
  "--log-level", "info",
  "--capture-output",
  "app:app"
]
```

### 应用配置问题
| 问题 | 位置 | 风险等级 | 说明 |
|------|------|----------|------|
| 无结构化日志 | app.py | 🟡 中 | 使用 print 或 bare except，难以排查问题 |
| 默认 DB_HOST | app.py:178 | 🟡 中 | 硬编码 `172.23.0.2` 作为默认值，环境迁移易出错 |
| 后台线程风险 | app.py:1996-1998 | 🟡 中 | gunicorn 多 worker 下，后台线程可能丢失 |
| bare except | 多处 | 🟡 中 | `except: pass` 会隐藏真实错误 |
| 内存缓存无持久化 | app.py:304-318 | 🟢 低 | 重启后缓存清空，但可用 Redis 替代 |

### 优化建议
1. **添加结构化日志**
   ```python
   import logging
   from pythonjsonlogger import jsonlogger
   
   logger = logging.getLogger()
   logHandler = logging.StreamHandler()
   formatter = jsonlogger.JsonFormatter('%(asctime)s %(levelname)s %(message)s')
   logHandler.setFormatter(formatter)
   logger.addHandler(logHandler)
   logger.setLevel(logging.INFO)
   ```

2. **移除硬编码默认值**
   ```python
   DB_HOST = os.environ.get("DB_HOST")
   if not DB_HOST:
       raise RuntimeError("环境变量 DB_HOST 必须设置")
   ```

3. **后台任务改用消息队列**
   - 当前使用 `threading.Thread` 在 gunicorn worker 中运行后台任务
   - 建议：使用 Redis Queue + Worker，或 Celery，避免 worker 重启丢失任务

4. **替换 bare except**
   ```python
   # 当前
   except: pass
   
   # 建议
   except Exception as e:
       app.logger.error(f"操作失败: {e}", exc_info=True)
   ```

5. **统一使用 Redis 缓存**
   - 内存缓存 `_cache` 在 gunicorn 多 worker 间不共享
   - 建议：将热点数据迁移到 Redis，设置合理 TTL

---

## 3. 前端代码质量

### HTML 结构
| 优点 | 问题 |
|------|------|
| ✅ 语义化标签，viewport 配置正确 | ⚠️ 单文件过大（index.html 1419行，admin.html 1856行） |
| ✅ 有 favicon 和图标 | ⚠️ 缺少 ARIA 标签和可访问性支持 |
| ✅ 正确设置 charset | ⚠️ 部分页面缺少 main/nav 等语义标签 |

### CSS 质量
| 优点 | 问题 |
|------|------|
| ✅ CSS 变量设计系统完善 | ⚠️ 大量内联 style（如 debugBar） |
| ✅ 响应式断点合理 | ⚠️ 部分样式重复定义在多个 HTML 中 |
| ✅ 动画效果丰富 | ⚠️ 无 CSS 压缩/混淆 |
| ✅ 支持 prefers-reduced-motion? | ❌ 缺少 prefers-reduced-motion 媒体查询 |

### JS 逻辑
| 优点 | 问题 |
|------|------|
| ✅ 原生 JS，无框架依赖 | ⚠️ 全局函数过多（admin.html 中上百个函数） |
| ✅ 有错误处理和 loading 状态 | ⚠️ 部分 API 调用缺少 abort/超时处理 |
| ✅ XSS 防护（esc 函数） | ⚠️ 调试代码残留（admin.html debugBar） |
| | ⚠️ fetch 响应未统一处理非 200 状态 |

### 浏览器兼容
| 特性 | 兼容性 |
|------|--------|
| CSS Grid | ✅ 现代浏览器 |
| Flexbox | ✅ 现代浏览器 |
| backdrop-filter | ⚠️ Safari 需前缀，Firefox 103+ |
| CSS aspect-ratio | ⚠️ 部分旧浏览器不支持 |
| CSS scroll-snap | ⚠️ 部分旧浏览器不支持 |
| ES6+ | ✅ 现代浏览器 |
| fetch API | ✅ 现代浏览器 |

### 优化建议
1. **代码拆分**
   - 将公共 CSS/JS 提取为独立文件
   - admin.html 按功能模块拆分

2. **移除调试代码**
   - 删除 admin.html 中的 debugBar 和 `/api/debug/session` 调用（app.py 中无此路由）

3. **添加可访问性**
   ```html
   <!-- 图片添加 alt -->
   <img src="..." alt="海报">
   
   <!-- 按钮添加 aria-label -->
   <button aria-label="搜索">...</button>
   
   <!-- 表单添加 label -->
   <label for="search-input">搜索</label>
   ```

4. **CDN 资源本地化或添加 fallback**
   ```html
   <link rel="stylesheet" href="/static/css/font-awesome.min.css">
   <script>
     if (!window.FontAwesome) {
       // fallback 或提示
     }
   </script>
   ```

5. **添加错误边界**
   ```javascript
   window.addEventListener('error', function(e) {
     console.error('全局错误:', e.error);
   });
   ```

---

## 4. API 设计合理性

### RESTful 规范评估
| 端点 | 方法 | 评价 |
|------|------|------|
| GET /api/resources | ✅ | 资源列表，标准 |
| POST /api/users/<uid> | ⚠️ | 应使用 PATCH/PUT，而非 POST |
| DELETE /api/users/<uid> | ✅ | 标准删除 |
| POST /api/favorites | ✅ | 创建收藏 |
| DELETE /api/favorites/<rid> | ✅ | 删除收藏 |
| POST /api/import | ✅ | 批量导入，合理 |
| POST /api/admin/confirm_import | ✅ | 管理操作 |

### 分页实现
| 优点 | 问题 |
|------|------|
| ✅ 支持 page 和 per_page | ⚠️ 部分列表 API 缺少 total_pages 字段 |
| ✅ 有 LIMIT/OFFSET | ⚠️ 无游标分页支持大数据量 |
| ✅ per_page 有上限限制 | ⚠️ 未统一返回 Link header |

### 错误码使用
| 场景 | 当前码 | 评价 |
|------|--------|------|
| 未登录 | 401 | ✅ 正确 |
| 权限不足 | 403 | ✅ 正确 |
| 资源不存在 | 404 | ✅ 正确 |
| 数据冲突 | 409 | ✅ 正确 |
| 限流 | 429 | ✅ 正确 |
| 参数错误 | 400 | ✅ 正确 |
| 服务器错误 | 500 | ⚠️ 未显式使用，依赖 Flask 默认 |

### 优化建议
1. **统一 API 响应格式**
   ```python
   def api_success(data=None, message="success", code=200):
       return jsonify({
           "code": 0,
           "message": message,
           "data": data
       }), code
   
   def api_error(message, code=400, details=None):
       return jsonify({
           "code": code,
           "message": message,
           "details": details
       }), code
   ```

2. **添加游标分页**
   ```python
   @app.route("/api/resources")
   def api_resources():
       cursor = request.args.get("cursor")
       per_page = min(request.args.get("per_page", 20, type=int), 100)
       
       if cursor:
           # 基于 ID 的游标分页
           cur.execute("... WHERE id < %s ORDER BY id DESC LIMIT %s", (cursor, per_page))
       else:
           cur.execute("... ORDER BY id DESC LIMIT %s", (per_page,))
   ```

3. **添加 API 版本控制**
   ```python
   # 方案1: URL 前缀
   /api/v1/resources
   
   # 方案2: Header
   Accept: application/vnd.resource-web.v1+json
   ```

4. **统一添加 CORS 头**（如需要跨域）
   ```python
   from flask_cors import CORS
   CORS(app, resources={r"/api/*": {"origins": "*"}})
   ```

5. **添加请求 ID 追踪**
   ```python
   import uuid
   @app.before_request
   def before_request():
       request.request_id = str(uuid.uuid4())
   ```

---

## 5. 运维友好度

### 健康检查
| 项目 | 状态 | 评价 |
|------|------|------|
| /api/health | ✅ 已实现 | 检查数据库连接 |
| Docker HEALTHCHECK | ❌ 未配置 | 应在 compose 中添加 |
| 依赖服务检查 | ⚠️ 部分 | 只检查 DB，未检查 Redis |

### 日志
| 项目 | 状态 | 评价 |
|------|------|------|
| 访问日志 | ✅ stdout | gunicorn access-logfile 到 stdout |
| 错误日志 | ⚠️ 部分 | 无结构化错误日志 |
| 操作日志 | ✅ DB | /api/admin/logs 记录到数据库 |
| 日志轮转 | ❌ 未配置 | 容器日志可能无限增长 |

### 备份
| 项目 | 状态 | 评价 |
|------|------|------|
| 数据库备份 | ❌ 未实现 | 无自动备份机制 |
| 配置备份 | ❌ 未实现 | .env 和 compose 未纳入备份 |
| 备份验证 | ❌ 未实现 | 无备份恢复演练 |

### 监控
| 项目 | 状态 | 评价 |
|------|------|------|
| 性能监控 | ❌ 未实现 | 无 APM 或 metrics |
| 告警 | ❌ 未实现 | 无错误率/延迟告警 |
| 日志聚合 | ❌ 未实现 | 无 ELK/Loki 等 |

### 优化建议
1. **完善健康检查**
   ```yaml
   # docker-compose.yml
   resource-web:
     healthcheck:
       test: ["CMD", "curl", "-f", "http://localhost:5000/api/health"]
       interval: 30s
       timeout: 5s
       retries: 3
       start_period: 15s
   redis:
     healthcheck:
       test: ["CMD", "redis-cli", "-a", "${REDIS_PASSWORD}", "ping"]
       interval: 30s
       timeout: 5s
       retries: 3
   ```

2. **配置日志轮转**
   ```bash
   # 在部署服务器上配置 logrotate
   cat > /etc/logrotate.d/resource-web << 'EOF'
   /var/lib/docker/containers/*resource_web*.log {
       rotate 7
       daily
       compress
       delaycompress
       missingok
       notifempty
   }
   EOF
   ```

3. **添加备份脚本**
   ```bash
   #!/bin/bash
   # backup.sh
   DATE=$(date +%Y%m%d_%H%M%S)
   BACKUP_DIR="/backup/resource_web"
   
   # MySQL 备份
   docker exec resource_web mysqldump -h$DB_HOST -u$DB_USER -p$DB_PASSWORD $DB_NAME | gzip > $BACKUP_DIR/db_$DATE.sql.gz
   
   # Redis 备份
   docker exec resource_web_redis redis-cli -a$REDIS_PASSWORD BGSAVE
   docker cp resource_web_redis:/data/dump.rdb $BACKUP_DIR/redis_$DATE.rdb
   
   # 保留最近 7 天
   find $BACKUP_DIR -type f -mtime +7 -delete
   ```

4. **添加 Prometheus metrics**
   ```python
   from prometheus_flask_exporter import PrometheusMetrics
   metrics = PrometheusMetrics(app)
   ```

5. **配置告警**
   ```yaml
   # 示例：容器健康状态告警
   - alert: ContainerDown
     expr: container_status != "running"
     for: 1m
     labels:
       severity: critical
   ```

---

## 6. 其他安全问题

### SQL 注入风险
| 位置 | 评价 |
|------|------|
| 动态 ORDER BY | app.py:1877-1878 | ✅ 有 whitelist 验证 |
| 动态 WHERE | 多处 | ✅ 使用参数化查询 |
| 批量删除 | app.py:2580 | ✅ 使用参数化 IN 查询 |

### 认证与会话
| 项目 | 状态 | 评价 |
|------|------|------|
| 密码哈希 | ✅ bcrypt | 支持自动迁移旧 SHA256 |
| 会话安全 | ✅ HttpOnly + SameSite | Session cookie 配置正确 |
| CSRF 保护 | ✅ Flask-WTF | 已启用 |
| 登录限流 | ✅ 内存实现 | 5次失败锁定15分钟 |
| 会话固定防护 | ✅ session.modified | 登录后重新生成 |

### 建议
1. **添加 IP 白名单**（如为内部系统）
2. **启用 HTTPS**（即使在内网）
3. **添加审计日志**（谁在什么时候做了什么）

---

## 7. 优先级行动清单

### P0（立即修复）
1. [ ] 从 docker-compose.yml 中移除所有硬编码的密码和 API Key
2. [ ] 为 Redis 设置密码认证
3. [ ] 清理重复的环境变量定义
4. [ ] 移除 admin.html 中的 debugBar 和 debug API 调用

### P1（近期修复）
1. [ ] 添加 Docker HEALTHCHECK
2. [ ] 配置日志轮转
2. [ ] 实现数据库备份脚本
3. [ ] 将 bare except 替换为具体异常处理
4. [ ] 统一 API 响应格式

### P2（中期优化）
1. [ ] 引入消息队列替代后台线程
2. [ ] 添加 API 版本控制
3. [ ] 前端代码模块化
4. [ ] 添加监控和告警
5. [ ] 实现 Redis 统一缓存层

---

## 8. 评分总结

| 维度 | 评分 | 说明 |
|------|------|------|
| Docker 安全性 | ⭐⭐ | 敏感信息泄露、Redis 裸暴露 |
| Flask 生产配置 | ⭐⭐⭐ | 基础配置完整，但日志和后台任务需改进 |
| 前端代码质量 | ⭐⭐⭐⭐ | 功能完善、响应式好，但文件过大 |
| API 设计 | ⭐⭐⭐⭐ | RESTful 基本符合，分页和错误码完善 |
| 运维友好度 | ⭐⭐⭐ | 有健康检查和日志，但缺备份和监控 |

**总体评分：⭐⭐⭐（3/5）**
项目功能完整，有一定安全基础，但在生产环境加固和运维自动化方面还有较大提升空间。
