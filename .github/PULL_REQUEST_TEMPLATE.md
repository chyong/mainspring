## What problem does this solve?

<!-- Describe the user-visible problem or the internal issue. -->

## What changed?

<!-- A short summary of the approach. Call out anything surprising. -->

## How was it verified?

<!-- Commands you ran, tests added, fixtures recorded, manual checks. -->

```bash
# e.g.
uv run pytest tests/test_runner.py
uv run lint-imports
```

## Checklist

- [ ] One logical change in this pull request
- [ ] User-visible changes described in the PR body (release notes are assembled at release time)
- [ ] Public API changes accompanied by regenerated docs (`scripts/gen_api_docs.py`)
- [ ] No secrets, local databases, or build artifacts included
- [ ] Architecture rules respected: core depends only on `pydantic` + `httpx`; extensions do not
      import each other; application code stays in `apps/`

## Related issues

<!-- Closes #... -->
