# planner (`academici/planner`)

Provider-neutral planning, agent types, plans, drafts, revisions, approvals, centralized queue, and history.

## Planned runs

With an HTTP profile and a published revision, use `planner --instance team run start "$PLAN_ID" --dry-run`.
Omit `--dry-run` to validate and enqueue the selected work. See the [planning guide](docs/planning-guide.ru.md)
for plan-scoped presets, explicit overrides and offline checks. The external skills package is optional.

## Research prompts

Use the [research guide](src/planner/resources/skills/research/references/DEEP-RESEARCH-PROMPT-GUIDELINE.md)
and [template](src/planner/resources/skills/research/assets/prompt.md) to prepare standalone prompts.
The built-in `research` skill requires an explicit request. The CLI works offline without a profile or database.

```bash
planner research guide
planner research template
planner research check path/to/deep-research
planner research check --report path/to/outputs/01-scope.md --against path/to/deep-research/01-scope.md
```

Check one prompt or a directory of numbered prompts with an `INDEX.md` mapping decisions to files.
Report checks cover Markdown structure and common embedded visuals. Verify claims and sources separately.
These commands only read local files. They never submit materials or start a run.

## Development

```bash
make sync
make check
```

Individual checks:

```bash
make fmt-check
make lint
make typecheck
make test
```

## License

MIT — see [LICENSE](LICENSE).
