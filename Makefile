.PHONY: verify test lint fmt fmt-check typecheck mdlint live live-bwrap live-roundtrip evals

verify: lint fmt-check typecheck test mdlint

test:
	uv run pytest

lint:
	uv run ruff check .

fmt:
	uv run ruff format .

fmt-check:
	uv run ruff format --check .

typecheck:
	uv run pyright

mdlint:
	uv run pymarkdown --config .pymarkdown.json scan -r --respect-gitignore .

# Live suites (deselected by `make test` and never run in CI; docs/live-tests.md).
# LIVE_ENV: a file to source first, e.g. a Homebrew bubblewrap on PATH:
#   make live-bwrap LIVE_ENV=/path/to/live-tools/env.sh
# The real-bubblewrap suite skips, naming the reason, when bwrap is missing or unusable.
LIVE_RUN = $(if $(LIVE_ENV),. '$(LIVE_ENV)' && ,)uv run pytest

live-bwrap:
	$(LIVE_RUN) -m live_bwrap tests/live -rs

live:
	$(LIVE_RUN) -m live -rs

# The billed headless round trip (haiku, a few cents; needs REVIEW_RUN_LIVE_PR, docs/live-tests.md).
live-roundtrip:
	$(LIVE_RUN) -m live tests/live/test_roundtrip.py -rs -s

# The billed evaluation of the default skill and of paging (docs/evals.md; never in `make verify`).
# make evals LIVE_ENV=<env.sh> EVAL_ARGS="--cases seed --repeat 3 --max-cost 1.00 --out <dir>"
evals:
	$(if $(LIVE_ENV),. '$(LIVE_ENV)' && ,)uv run python -m tests.evals.run $(EVAL_ARGS)
