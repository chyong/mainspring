# Contributing to mainspring

Thanks for your interest in mainspring. This document covers the development setup, the checks CI
enforces, and what a pull request needs to include.

mainspring is at an early stage and under active development. For anything larger than a bug fix,
open a Discussion or an issue first, so the design can be agreed before code is written.

## Ways to contribute

Writing code is only one way to help:

- Report bugs and request features through [Issues](https://github.com/chyong/mainspring/issues).
- Ask and answer questions in [Discussions](https://github.com/chyong/mainspring/discussions).
- Improve the documentation, examples, or error messages.
- Write about the project, or build an extension on top of it.

## Development setup

Requirements: Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/chyong/mainspring
cd mainspring
uv sync
```

`uv sync` installs the workspace, every extension, and the development toolchain. No API keys are
needed.

## Tests run offline

CI has no network access and no credentials. Model calls are replayed from recorded fixtures:

- Unit tests use `TestModel` with scripted responses instead of a real provider.
- Integration examples use recorded JSONL fixtures and default to `--mode replay`.
- Do not add tests that call a hosted API. If a behavior genuinely needs a live model, put it in the
  manual smoke scripts under `scripts/`, not in `tests/`.

## Quality gates

Every pull request must pass:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy                 # strict; covers core, server, and coding-tools
uv run lint-imports         # dependency-direction contracts
uv run pytest               # coverage gate: 85%
```

Documentation changes must also pass:

```bash
uv sync --group docs
uv run python scripts/gen_api_docs.py --check   # public API snapshot vs docs
uv run mkdocs build --strict
```

## Architecture rules

These are enforced in CI, not conventions:

1. **The core stays small.** `mainspring` (the `core/` directory) may depend only on `pydantic` and
   `httpx` at runtime. Provider SDKs are never imported; talk HTTP instead.
2. **Extensions depend on the core, never on each other.** `import-linter` rejects any
   `mainspring_x` to `mainspring_y` import. Shared behavior belongs in the core or in the host
   application.
3. **The core never knows about extensions.** Session backends, tracing sinks, and tools are injected
   by the host application through the documented assembly points.
4. **Application code lives in `apps/`.** The core and extensions must not import `mainspring_server`.
5. **The public API is budgeted.** The top-level `mainspring.__all__` is a fixed, reviewed list.
   Adding a symbol requires a justification; otherwise expose it from a submodule.

If your change touches a public signature, update the API docs snapshot in the same commit
(`scripts/gen_api_docs.py`).

## Adding an extension package

New `extras/mainspring-*` packages need:

- `dependencies = ["mainspring-agent"]`, plus any third-party runtime dependencies kept to a minimum;
- a `[tool.uv.sources]` workspace entry;
- registration in the root `pyproject.toml` dev group and in the release workflow package list;
- tests that skip cleanly when the package is not installed.

## Pull requests

- Keep one logical change per pull request.
- Describe the problem, the change, and how you verified it.
- Reference the issue it closes when applicable (`Closes #123`).
- Describe user-visible changes in the pull request body; release notes are assembled at release time.
- Never commit secrets, local databases, build artifacts, or editor state.

Commit messages use a `scope: summary` style and are written in English, for example
`core: reject empty tool names`, `server: keep pending approvals across restarts`, or
`docs: clarify sandbox tiers`.

## Reporting security issues

Do not open a public issue for security problems. Follow [SECURITY.md](SECURITY.md) instead.

## License

By contributing, you agree that your contributions are licensed under the MIT License.
