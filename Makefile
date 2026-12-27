RUN = uv run --locked --all-packages
export PYTHONDONTWRITEBYTECODE = 1
export RUFF_NO_CACHE = true

.PHONY: check check-format format lint types imports test public sync

check: check-format lint types imports test public

public:
	$(RUN) python scripts/check_public.py .

check-format:
	$(RUN) ruff format --check .

format:
	$(RUN) ruff format .

lint:
	$(RUN) ruff check .

types:
	$(RUN) ty check

imports:
	$(RUN) lint-imports --no-cache

test:
	$(RUN) pytest -n logical --dist=worksteal

sync:
	$(RUN) --exact python --version
