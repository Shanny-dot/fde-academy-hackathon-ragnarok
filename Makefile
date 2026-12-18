.PHONY: ingest test score eval run

PYTHON ?= .venv/bin/python

ingest:
	$(PYTHON) -m app.ingest

test:
	$(PYTHON) -m pytest -q

eval:
	$(PYTHON) evals/run_evals.py

score:
	$(PYTHON) tools/runner.py --url http://127.0.0.1:8000/ask --questions scenarios/questions.jsonl --out answers.jsonl
	$(PYTHON) tools/score.py --key scenarios/key.jsonl --answers answers.jsonl --scorecard SCORECARD.md

run:
	$(PYTHON) app/app.py
