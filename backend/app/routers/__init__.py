"""业务路由汇总。

门岗签领放行是独立工作流（含身份、签领、放行、道闸裁决），必须排在通用
资源路由之前注册：否则 ``/api/gate/claims`` 会被 ``POST /api/{module}``
按未知模块 gate 截走。main.py 按 ``module.router`` 逐个挂载。
"""
from app.routers import gate, resource

ROUTERS = [gate, resource]
