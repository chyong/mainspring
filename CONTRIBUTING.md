# Contributing to mainspring

Thanks for taking the time to contribute. This document covers the development setup, the rules CI
enforces, and what a good pull request looks like.

## Development setup

Requirements: Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/mainspring-dev/mainspring
cd mainspring
uv sync
```

`uv sync` installs the workspace, every extension, and the dev toolchain in one step. No API keys are
needed.

## Tests run offline — keep it that way

CI has no network access and no credentials. Model calls are replayed from recorded fixtures:

- Unit tests use `TestModel` (scripted responses) instead of a real provider.
- Integration examples use recorded JSONL fixtures and default to `--mode replay`.
- Do not add tests that call a hosted API. If a behavior genuinely needs a live model, add it to the
  manual smoke scripts under `scripts/`, not to `tests/`.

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

These are enforced in CI, not just conventions:

1. **The core stays small.** `mainspring` (the `core/` directory) may only depend on `pydantic` and
   `httpx` at runtime. Provider SDKs must never be imported; talk HTTP instead.
2. **Extensions depend on the core, never on each other.** `import-linter` rejects any
   `mainspring_x` → `mainspring_y` import. Shared behavior belongs in the core or in the host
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

- `dependencies = ["mainspring-agent"]` (plus any third-party runtime deps, kept minimal);
- a `[tool.uv.sources]` workspace entry;
- registration in the root `pyproject.toml` dev group and in the release workflow package list;
- tests that skip cleanly when the package is not installed.

## Pull requests

- Keep one logical change per pull request.
- Write a short description: what problem, what changed, how it was verified.
- Reference the issue it closes when applicable (`Closes #123`).
- Add a `CHANGELOG.md` entry under `[Unreleased]` for user-visible changes.
- Never commit secrets, local databases, build artifacts, or editor state.

Commit messages follow a `scope: summary` style, for example `core: reject empty tool names`,
`server: keep pending approvals across restarts`, `docs: clarify sandbox tiers`.

## Reporting bugs and requesting features

Use the issue templates. For security issues, follow [SECURITY.md](SECURITY.md) instead of opening a
public issue.

## License

By contributing, you agree that your contributions are licensed under the MIT License.
