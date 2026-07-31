.PHONY: install format lint typecheck test precommit quality clean help

PROJECT_NAME := {{ cookiecutter.project_slug }}
PYTHON_INTERPRETER := python

#################################################################################
# Commands                                                                      #
#################################################################################

## Install project dependencies
install:
	$(PYTHON_INTERPRETER) -m pip install --upgrade pip
	$(PYTHON_INTERPRETER) -m pip install -r requirements.txt

## Format code using Ruff
format:
	ruff format .

## Lint and auto-fix code issues
lint:
	ruff check . --fix

## Run static type checks
typecheck:
	mypy .

## Run unit tests
test:
	pytest

## Run all pre-commit hooks
precommit:
	pre-commit run --all-files

## Run all quality checks
quality:
	ruff check .
	ruff format --check .
	mypy .
	pytest

## Install git pre-commit hooks
install-hooks:
	pre-commit install

## Clean Python cache files
clean:
	find . -type d -name "__pycache__" -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
	find . -type f -name "*.pyo" -delete

#################################################################################
# Self-documenting help                                                         #
#################################################################################

.DEFAULT_GOAL := help

## Show available commands
help:
	@echo ""
	@echo "Available commands:"
	@echo ""
	@grep -E '^## .*|^[a-zA-Z_-]+:' $(MAKEFILE_LIST) | \
	awk '\
		BEGIN {FS=":"}; \
		/^## / {desc=substr($$0,4)} \
		/^[a-zA-Z_-]+:/ {printf "  %-20s %s\n", $$1, desc}'
