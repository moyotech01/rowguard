# Rowguard

**Discipline: Precision**

Rowguard checks a CSV file against a small JSON data contract. It is a local, dependency-free command-line tool for catching bad imports before they reach a database or spreadsheet workflow. It never uploads data and deliberately does not print cell contents in error messages, which helps avoid leaking private values into terminals or CI logs.

## Run it

Requires Python 3.10 or later. No install or third-party packages are needed.

```sh
python3 rowguard.py examples/transactions.csv --schema examples/contract.json
```

Try the deliberately invalid sample to see row-level diagnostics:

```sh
python3 rowguard.py examples/transactions-with-errors.csv --schema examples/contract.json
```

Machine-readable report (exit code `0` = valid, `1` = CSV failed the contract, `2` = unreadable input or invalid contract):

```sh
python3 rowguard.py examples/transactions.csv --schema examples/contract.json --json
```

Run the complete test suite with one command:

```sh
python3 -m unittest discover -v
```

## Contract format

```json
{
  "allow_extra_columns": false,
  "columns": [
    {"name": "transaction_id", "type": "integer", "min": 1, "unique": true},
    {"name": "description", "type": "string", "min_length": 1, "max_length": 120},
    {"name": "amount", "type": "decimal", "min": "0.01", "max": "99999999.99"},
    {"name": "status", "type": "string", "choices": ["pending", "paid", "void"]},
    {"name": "posted_on", "type": "date"}
  ]
}
```

Column names must be trimmed, printable, and at most 128 characters. Supported types: `string`, `integer`, `decimal`, `boolean`, and `date`. A column is required in the header by default, and empty cells are rejected by default. Set `required: false` to allow it to be absent from the header; if it is present, it still cannot be empty unless `nullable: true`. `unique: true` checks non-empty values across rows. Numeric columns accept `min` and `max`; strings accept `min_length`, `max_length`, and exact `choices`. Extra header fields are rejected unless `allow_extra_columns` is true. Decimal bounds are best written as JSON strings to preserve exact decimal intent.

Parsing is strict UTF-8 CSV (UTF-8 BOM is accepted), with comma delimiters and standard double-quote escaping. Line endings may be LF, CRLF, or a lone CR. CSV header names must be non-empty, unique, and free of control characters. Dates are exactly `YYYY-MM-DD`; booleans are lowercase `true` or `false`; integers do not accept decimal points. Decimals accept plain or scientific notation, but not whitespace, underscores, or thousands separators. Values are not silently trimmed or coerced. String cells may contain tab, newline, and carriage return (so quoted multiline fields work); any other control character is rejected with a `control_char` finding, which keeps terminal escapes and NUL bytes out of reports and CI logs.

## Edge cases covered by tests

The suite exercises malformed contracts (including unknown keys and non-standard JSON numbers), duplicate/empty/missing/extra headers, quoted commas, escaped quotes and multiline cells, LF/CRLF/lone-CR line endings with physical line reporting, control characters in headers and cells, short/long rows, BOM handling, strict numeric/boolean/date parsing, leap dates, bounds, nullable and required cells, uniqueness, choices, privacy-safe diagnostics, invalid UTF-8, malformed quoting, row/column/field/error limits, and the CLI itself: exit codes `0`/`1`/`2`, the human and `--json` report formats, missing files, broken contracts, and usage errors.

## Limits and deliberate non-goals

To bound resource use, the contract is capped at 1 MiB and CSV input at 16 MiB, 100,000 data rows, 256 contract and CSV columns, 1,000,000 characters per field, and 1,000 reported errors. CSV is decoded into memory within the file-size cap. The tool does not infer delimiters, normalize locale-specific numbers, trim values, accept alternate date formats, validate formulas, or implement arbitrary regular expressions. If more than 1,000 issues occur, later ones are omitted and `truncated` is set. Row numbers identify CSV records (header is record 1); line numbers identify physical input lines, so they can differ for multiline fields.

## Known gaps

Declared so no claim outruns its tests:

- String length limits count Unicode code points, not bytes or grapheme clusters: one flag emoji counts as two, and a single visual character built from several code points counts as several.
- Integer columns use arbitrary-precision arithmetic, so there is no 64-bit overflow check: a value that would overflow a database `INTEGER` type is accepted whenever it sits inside any declared `min`/`max`.
- Legacy encodings such as Latin-1 or Windows-1252 are rejected as invalid UTF-8 rather than detected and converted.

## Decisions and AI use

This project favors a narrow contract and explicit parsing rules over “helpful” guessing. The Python standard library provides CSV parsing, JSON, exact decimal arithmetic, and tests without runtime dependencies. Cell values are excluded from findings by design. AI assistance was used to draft and review implementation ideas and tests; the entrant should review, run, understand, and be prepared to explain every part before submitting.
