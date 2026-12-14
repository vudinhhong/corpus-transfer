# Contributing

## Development

```bash
make install     # uv venv + editable install with dev extras
make lint test   # ruff + pytest (unit, golden, property-based)
make integration-up integration-test   # needs Docker
```

## Adding a format (adapter)

1. Subclass `corpus_transfer.adapters.base.Adapter` and implement `capabilities()`, `read()`,
   `write()` and, if the format has one, `read_schema()`.
2. Convert offsets to the internal convention (Unicode code points, half-open) with
   `corpus_transfer.core.offsets.OffsetConverter`. Never normalise text.
3. Report everything you cannot represent as an `Issue` (`UNSUPPORTED_STRUCTURE`, with a `SourceRef`
   to the original record) instead of skipping it.
4. Declare in `capabilities()` only the structures your tests exercise; add a write→read property test
   (see `tests/property`) and, if the tool can run in Docker, an integration test.
5. Register it, in your own package or here:

```toml
[project.entry-points."corpus_transfer.adapters"]
myformat = "my_package.adapter:MyAdapter"
```

## Pull requests

Keep the golden tests in `tests/golden` green; they run the README example end to end, faults included.
