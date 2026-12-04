set windows-shell := ["pwsh.exe", "-NoLogo", "-Command"]
set shell := ["sh", "-cu"]

# `just check` is the gate. People, agents and CI run this one recipe, in this order,
# and each step fails the whole. The workflow names no tool this file does not.
check: lint format-check typecheck vulture test

fix: lint-fix format

sync:
    uv sync --group dev

lint:
    uv run ruff check

lint-fix:
    uv run ruff check --fix

format:
    uv run ruff format

format-check:
    uv run ruff format --check

typecheck:
    uv run mypy

vulture:
    uv run vulture

# The whole suite, with the coverage floor. A single file is `uv run pytest tests/x.py`,
# which measures nothing and so can never fail on the floor. Four workers, not `auto`:
# each builds its own session fixtures, and one per core swamps a big machine.
test:
    uv run pytest -q -n 4 --cov --cov-report=term

# Outside the gate: the suite five times over, shuffled, to find flakes before a run does.
stress count="5":
    uv run pytest -q -n 4 --count={{count}} --junitxml=stress-report.xml

# Outside the gate: the GitHub legs of the Forge contract and Gate soundness suites, live against the
# proving-ground repo. Needs the App credentials in the environment (DEPOT_APP_ID and
# DEPOT_APP_PRIVATE_KEY or DEPOT_APP_PRIVATE_KEY_FILE) and DEPOT_CONTRACT_UNINSTALLED_REPO;
# DEPOT_CONTRACT_REPO defaults to jeffrichley/depot-proving-ground. The uninstalled,
# no-depot.toml and unsound-gate repos default as in the recipe; override each from the environment.
contract:
    DEPOT_CONTRACT=1 \
    DEPOT_CONTRACT_UNINSTALLED_REPO="${DEPOT_CONTRACT_UNINSTALLED_REPO:-jeffrichley/handbook}" \
    DEPOT_CONTRACT_NO_TOML_REPO="${DEPOT_CONTRACT_NO_TOML_REPO:-jeffrichley/depot-proving-ground-bare}" \
    DEPOT_CONTRACT_BAD_GATE_REPO="${DEPOT_CONTRACT_BAD_GATE_REPO:-jeffrichley/depot-proving-ground-bare}" \
    uv run pytest tests/test_forge_contract.py tests/test_gate_soundness.py -k github -p no:randomly --no-cov

# The commit hooks: the fast checks and a secret scan before a commit, the message
# convention on it, and a secret scan of what a push sends.
install-hooks:
    uv run pre-commit install
    uv run pre-commit install --hook-type commit-msg
    uv run pre-commit install --hook-type pre-push
