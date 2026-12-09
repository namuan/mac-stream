.DEFAULT_GOAL := help

.PHONY: help run macos-app open-app stop-app restart-app test test-python test-browser clean

help:
	@printf '%s\n' \
	  'make run          Start MacStream from the terminal' \
	  'make macos-app    Build the local macOS menu bar app' \
	  'make open-app     Build and open the macOS menu bar app' \
	  'make stop-app     Quit the running menu bar app' \
	  'make restart-app  Stop, rebuild, and reopen the menu bar app' \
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

stop-app:
	@if pgrep -x MacStream >/dev/null 2>&1; then osascript -e 'tell application id "local.macstream.menubar" to quit'; fi

restart-app: stop-app
	$(MAKE) macos-app
	open MacStream.app

test: test-python test-browser

test-python:
	uv run --with requests --with flask python -m unittest discover -s tests -v

test-browser:
	node --test tests/*.test.cjs

clean:
	rm -rf MacStream.app
