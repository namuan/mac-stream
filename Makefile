.DEFAULT_GOAL := help

.PHONY: help run macos-app open-app test test-python test-browser clean

help:
	@printf '%s\n' \
	  'make run          Start MacStream from the terminal' \
	  'make macos-app    Build the local macOS menu bar app' \
	  'make open-app     Build and open the macOS menu bar app' \
	  'make test         Run all Python and browser tests' \
	  'make test-python  Run Python tests' \
	  'make test-browser Run browser-side tests' \
	  'make clean        Remove the generated MacStream.app'

run:
	uv run --script macstream.py

macos-app:
	sh build-macos-app.sh

open-app: macos-app
	open MacStream.app

test: test-python test-browser

test-python:
	uv run --with requests --with flask python -m unittest discover -s tests -v

test-browser:
	node --test tests/*.test.cjs

clean:
	rm -rf MacStream.app
