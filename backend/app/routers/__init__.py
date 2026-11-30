"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import handover, resource

# handover 含 /api/exhibition/{id}/loan-handover/export 固定前缀，
# 须先于 resource 的 /api/{module} 动态路由注册，避免被动态路径抢先匹配。
ROUTERS = [handover, resource]
