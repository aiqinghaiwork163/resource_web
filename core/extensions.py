"""共享扩展实例托管（二期模块化）：flask 扩展在此统一创建，app.py 与各模块共用同一实例。

模块里用 @csrf.exempt 时必须从这里 import csrf，保证与主程序是同一个对象。
"""
from flask_wtf.csrf import CSRFProtect

csrf = CSRFProtect()
