PY := .venv/bin/python
CONFIG := configs/requirements-screencast.json
AUDIO := $(HOME)/Desktop/Pranjal + Karan Requirements audio .m4a

.PHONY: all setup transcribe render check clean

all: render check

setup: .venv
.venv: requirements.txt
	python3 -m venv .venv
	$(PY) -m pip install -q -r requirements.txt
	@touch .venv

transcribe: setup
	$(PY) screencast.py transcribe "$(AUDIO)"

render: setup
	$(PY) screencast.py render $(CONFIG)

check: setup
	$(PY) screencast.py check $(CONFIG)

clean:
	rm -rf build
