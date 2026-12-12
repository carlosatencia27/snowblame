.PHONY: install lint test demo build docker check

install:
	python -m pip install -e ".[dev]"

lint:
	ruff check src tests
	ruff format --check src tests
	mypy src

test:
	python -m pytest

# Todo lo que corre el CI.
check: lint test build
	twine check dist/*

# El exit code 2 significa "hay hallazgos": en el demo es lo esperado.
demo:
	@snowblame demo --pretty; code=$$?; [ $$code -eq 2 ] || exit $$code

build:
	python -m build

docker:
	docker build -t snowblame .
