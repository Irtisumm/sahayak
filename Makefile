PYTHON ?= python

.PHONY: check lint format typecheck test test-int coverage

check: lint typecheck test

lint:
	$(PYTHON) -m ruff check .

format:
	$(PYTHON) -m ruff format .

typecheck:
	$(PYTHON) -m mypy .

test:
	$(PYTHON) -m pytest -q

test-int:
	$(PYTHON) -m pytest -q -m integration

coverage:
	$(PYTHON) -m pytest -q --cov=core --cov=apps --cov-report=term-missing