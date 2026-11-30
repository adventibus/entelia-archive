# Formal verification of the execution model (see README.md).
#
#   make check       TLC: safety, liveness, composition, workspace; output in results/
#   make mutations   every planted bug must be caught; output in results/
#   make report      report/report.pdf (numbers taken from results/)
#   make all         all three
#
# The checks use the agent-formal-verify plugin's runners. SKILL_DIR is its formal-verify skill
# directory (found under ~/.claude/plugins by default). Run B writes about 1 GB of TLC state under
# TMPDIR: point it at a disk with room (/tmp is often a small tmpfs).

SHELL := bash
.SHELLFLAGS := -eo pipefail -c
SKILL_DIR ?= $(lastword $(sort $(wildcard $(HOME)/.claude/plugins/cache/*/agent-formal-verify/*/skills/formal-verify)))
SPECS := $(CURDIR)/specs
MATRIX := bash $(SKILL_DIR)/scripts/tlc-matrix.sh
MUTATE := python3 $(SKILL_DIR)/scripts/mutate.py

.PHONY: all setup check safety liveness composition workspace mutations numbers report clean

all: check mutations report

setup:
	@test -n "$(SKILL_DIR)" || { echo "set SKILL_DIR to the agent-formal-verify formal-verify skill"; exit 2; }
	bash $(SKILL_DIR)/scripts/setup.sh tla

check: safety liveness composition workspace

safety: setup
	$(MATRIX) $(SPECS)/Execution.matrix | tee results/Execution.matrix.txt

liveness: setup
	$(MATRIX) $(SPECS)/Recovery.matrix | tee results/Recovery.matrix.txt

composition: setup
	$(MATRIX) $(SPECS)/Composition.matrix | tee results/Composition.matrix.txt

workspace: setup
	$(MATRIX) $(SPECS)/Workspace.matrix | tee results/Workspace.matrix.txt

mutations: setup
	for m in Execution Recovery Composition Workspace; do \
	  $(MUTATE) $(SPECS)/$$m.mutations | tee results/$$m.mutations.txt; done

numbers:
	python3 numbers.py

report: numbers
	cd report && latexmk -pdf -interaction=nonstopmode -halt-on-error -quiet report.tex && latexmk -c

clean:
	cd report && latexmk -C
