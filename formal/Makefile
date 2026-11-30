# The formal checks (see README.md §10).  Needs Java 11+ and Python 3; TLC is downloaded once
# into tools/ and checked by SHA-256.  Set TMPDIR to a disk with a few GB free.
#
#   make check       every model in models/            -> results/<model>.txt, results/check.txt
#   make reach       every witness is reachable        -> results/reach.txt
#   make mutations   every planted bug is caught       -> results/mutations.txt
#   make all         all three
#   make models      regenerate models/*.cfg from tools/models.py

SHELL := bash
.SHELLFLAGS := -eo pipefail -c
PY := python3

.PHONY: all check reach mutations models

all: check reach mutations

check:
	@mkdir -p results
	$(PY) tools/verify.py check | tee results/check.txt

reach:
	@mkdir -p results
	$(PY) tools/verify.py reach | tee results/reach.txt

mutations:
	@mkdir -p results
	$(PY) tools/verify.py mutate | tee results/mutations.txt

models:
	$(PY) tools/models.py
