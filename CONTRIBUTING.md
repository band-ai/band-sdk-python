# Contributing to Band Python SDK

Thank you for your interest in contributing to the Band Python SDK! This document provides guidelines and instructions for contributing.

## Development Setup

### Prerequisites

- Python 3.11 or higher
- [uv](https://docs.astral.sh/uv/) package manager

### Getting Started

1. **Fork and clone the repository**

   ```bash
   git clone https://github.com/<your-username>/band-sdk-python.git
   cd band-sdk-python
   ```

2. **Add the upstream remote**

   ```bash
   git remote add upstream https://github.com/band-ai/band-sdk-python.git
   ```

3. **Install dependencies**

   ```bash
   uv sync --all-packages --locked --extra dev
   ```

   `--all-packages` also installs the `band-mcp` workspace member. CrewAI,
   Parlant, Strands and NOOA need their own environments; see
   [Dependency Conflicts](AGENTS.md#dependency-conflicts).

4. **Activate the virtual environment**

   ```bash
   # macOS/Linux
   source .venv/bin/activate

   # Windows
   .venv\Scripts\activate
   ```

5. **Install pre-commit hooks**

   ```bash
   uv run pre-commit install
   ```

6. **Set up environment variables**

   ```bash
   cp .env.example .env
   # Edit .env with your configuration
   ```

   Live tests and probes read the repo-root `.env.test` instead; start from
   `.env.test.example`.

## Development Workflow

1. **Create a feature branch**

   Branch off `main` (the single long-lived trunk):

   ```bash
   git checkout main && git pull
   git checkout -b feat/your-feature-name-INT-123
   ```

   [Branch Naming](AGENTS.md#branch-naming) has the format and prefixes.

2. **Make your changes**

   Follow the code style guidelines below.

3. **Run tests**

   ```bash
   # Run unit tests
   uv run --all-packages pytest tests/ --ignore=tests/e2e/ -v

   # Run with coverage
   uv run --all-packages pytest tests/ --ignore=tests/e2e/ --cov=src/band

   # Run a specific test
   uv run --all-packages pytest tests/ -k "test_name"
   ```

4. **Run code quality checks**

   ```bash
   # Linting
   uv run --all-packages ruff check .

   # Formatting (drop --check to apply)
   uv run --all-packages ruff format --check .

   # Type checking
   uv run --all-packages pyrefly check
   ```

5. **Run pre-commit checks**

   ```bash
   uv run pre-commit run --all-files
   ```

6. **Commit your changes**

   Write clear commit messages following [Conventional Commits](https://www.conventionalcommits.org/):

   ```bash
   git commit -m "feat: add new platform tool for X"
   git commit -m "fix: resolve WebSocket reconnection issue"
   ```

7. **Submit a pull request**

   Push your branch and open a **draft** PR against the `main` branch. Mark it
   ready once the [readiness review](AGENTS.md#pr-lifecycle-and-readiness-review)
   passes.

## Code Style Guidelines

### General Rules

The [Python conventions](.claude/skills/band-python-conventions/SKILL.md) and
[test conventions](.claude/skills/band-python-test-conventions/SKILL.md) are the
full standard. The essentials:

- Always use type hints for function parameters and return types
- Use `from __future__ import annotations` as the first import in every file
- Use absolute imports from `band`
- Use Pydantic for data models and validation
- Follow existing patterns in the codebase

### Logging

Never use `print()` statements. Always use logging:

```python
import logging

logger = logging.getLogger(__name__)

logger.info("Processing request")
logger.error("Failed to connect", exc_info=True)
```

### Docstrings

Docstrings follow PEP 257: a one-line summary first, in the imperative mood.
Document arguments, returns and raises where they need explaining:

```python
from band import Agent


def connect_agent(agent_id: str, api_key: str) -> Agent:
    """Connect an agent to the Band platform.

    Args:
        agent_id: The unique identifier for the agent.
        api_key: The API key for authentication.

    Returns:
        An Agent instance connected to the platform.

    Raises:
        AuthenticationError: If the API key is invalid.
    """
```

### Type Annotations

Use modern Python type annotation syntax:

```python
# Use pipe unions (Python 3.10+)
def process(value: str | None) -> list[str]: ...


# Use subscripted generics
def get_items() -> dict[str, list[int]]: ...
```

## Running Live E2E Tests

Tests that need the real platform live in the E2E baseline, which provisions
its own agents from `BAND_API_KEY_USER` in `.env.test`:

```bash
E2E_TESTS_ENABLED=true uv run --all-packages pytest tests/e2e/baseline/ -v -s --no-cov
```

See `tests/e2e/baseline/README.md`.

## Naming Conventions

### Issue Titles

Use component prefixes to categorize issues:

```
[Component] Brief description
```

**Components:**
- `[SDK]` - Core SDK functionality
- `[Agent]` - Agent connection and lifecycle
- `[API]` - REST API client
- `[WebSocket]` - Real-time WebSocket connections
- `[Integrations]` - Framework integrations (LangGraph, PydanticAI, etc.)
- `[Config]` - Configuration and settings
- `[Docs]` - Documentation
- `[CI]` - CI/CD and workflows
- `[Performance]` - Performance improvements

**Examples:**
- `[Agent] Add automatic reconnection support`
- `[API] Fix authentication token refresh`
- `[Integrations] Add CrewAI support`

### PR Titles

Follow Conventional Commits format:

```
type(scope): description
```

**Types:** `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`

**Examples:**
- `feat(agent): add event streaming support`
- `fix(api): resolve timeout handling`
- `docs: update integration examples`

PR titles are validated by CI - PRs with invalid titles will fail the check.

## Pull Request Guidelines

1. Open the PR as a draft; the main CI jobs start when it is marked ready, and
   all required checks must pass before merge
2. Describe it in three sections: **Why**, **What** and **Scope** (the PR
   template has them)
3. Add tests for new functionality
4. Keep PRs focused and atomic
5. Use proper PR title format (validated by CI)

## Release Process

This project uses [Release Please](https://github.com/googleapis/release-please) for automated releases on a single trunk (`main`) — there is no separate release branch to promote to. Releases follow [Semantic Versioning](https://semver.org/):

- **MAJOR**: Breaking changes
- **MINOR**: New backward-compatible features
- **PATCH**: Bug fixes

Every merge to `main` updates a standing **release PR** (the version bump +
CHANGELOG) that Release Please maintains; nothing publishes until a maintainer
merges that release PR. [`release-gate.yml`](.github/workflows/release-gate.yml)
reports on it whether the nightly E2E baseline has marked `main` green; merge it
only when that check is green.
Merging it makes [`release.yml`](.github/workflows/release.yml) tag the release
and dual-publish the sandbox kit to Docker Hub and GHCR; the published release
then triggers [`band-publish.yml`](.github/workflows/band-publish.yml) and
[`band-mcp-publish.yml`](.github/workflows/band-mcp-publish.yml), which publish
`band-sdk` and `band-mcp` to PyPI. Release rulesets and
environment policies are configured in GitHub; check their current state before
changing release workflows.

### Hotfixes

An urgent fix follows the same single-trunk path as any other change — there is
no separate hotfix or release branch to cherry-pick between:

1. Branch off the latest `main` (e.g. `fix/...-INT-123`) and write the fix as a
   `fix:` commit so Release Please scores a **PATCH** bump.
2. Open a PR to `main`, get it reviewed and merged (squash) like normal — CI and
   branch protection still apply; don't bypass them.
3. Release Please updates the standing release PR with the patch bump. To ship
   immediately, merge that release PR once the baseline gate is green; the
   release workflows then tag and publish the patch. (Leaving it unmerged just means the fix ships with the
   next release.)

Because `main` is the only long-lived branch, the hotfix and its release land on
the same line of history — there is nothing to back-port afterward.

## Getting Help

- Open an issue for bugs or feature requests
- Check existing issues before creating new ones
- Join discussions in pull requests

Thank you for contributing!
