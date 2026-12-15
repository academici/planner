SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

UV      ?= uv
PY      := $(UV) run --frozen python
PYTEST  := $(UV) run --frozen pytest
RUFF    := $(UV) run --frozen ruff
PYRIGHT := $(UV) run --frozen pyright

.PHONY: help sync fmt fmt-check lint typecheck test check

help:  ## list currently defined targets
	@awk -F':.*## ' '/^[a-z-]+:.*## / {printf "  %-14s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

sync:  ## install the locked environment
	$(UV) sync --frozen

fmt:  ## format and autofix
	$(RUFF) format src tests
	$(RUFF) check --fix src tests

fmt-check:  ## formatting is clean
	$(RUFF) format --check src tests

lint:  ## ruff without fixes
	$(RUFF) check src tests

typecheck:  ## strict source, basic tests
	$(PYRIGHT)

test:  ## run unit and smoke tests
	$(PYTEST) -q

check: fmt-check lint typecheck test  ## run formatting, lint, typecheck, and tests
