.PHONY: install backend frontend verify-gate

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

# 门岗签领放行题眼场景复验（进程内直跑领域，无需先启动服务）
verify-gate:
	cd backend && python3 scripts/verify_gate_scenario.py
