"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import business, resource

# business 含 /api/business/... 固定路径，必须先于 resource 的
# /api/{module}/{entry_id} 动态路径注册，否则固定路径会被动态匹配抢走。
ROUTERS = [business, resource]
