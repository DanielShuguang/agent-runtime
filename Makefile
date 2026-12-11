# Unix 便捷入口；Windows 请用 scripts/*.ps1。
.PHONY: bootstrap test lint bench run

bootstrap:
	bash scripts/bootstrap.sh

lint:
	.venv/bin/python -m ruff check src tests scripts

test:
	.venv/bin/python -m pytest -o addopts="" -q

bench:
	.venv/bin/python -m agent_runtime.cli bench --out docs/benchmark-report.md

run:
	.venv/bin/python -m agent_runtime.cli run "演示任务" --token "$${ARV_TOKEN:?请先 useradd 并 export ARV_TOKEN=<令牌>}" --db .data/audit.db
