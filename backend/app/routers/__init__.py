"""业务路由汇总：所有模块共用一套资源路由，流水线与杀青称重路由独立注册。"""
from __future__ import annotations

from app.routers import fixing_routes, pipeline_routes, resource

ROUTERS = [resource, pipeline_routes, fixing_routes]