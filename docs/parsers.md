# Add your bank's file layout

Verita reconciles a payment from files: your ledger, the gateway's report, the switch log, the settlement file and,
if you have it, a bank statement. Each layout has a parser. This page adds one, using a made-up bank.

## What a parser does

| Member | Meaning |
| --- | --- |
| `kind` | Which system wrote the file: `ledger`, `gateway`, `switch`, `settlement` or `bank_statement` |
| `format_id`, `version` | The layout's name and version. A new column order or new codes means a new version |
| `detect(file)` | How sure it is that it can read the file, 0 to 1. Look at the header, not the file name |
| `parse(file)` | The lines, plus the rows it couldn't read |

Each kind has its own words for a line's status, and nothing else is accepted:

| Kind | Status |
| --- | --- |
| `ledger` | `debited`, `reversed` |
| `gateway`, `switch` | `success`, `failed`, `pending` |
| `settlement` | `credited`, `not_credited`, `returned` (not credited, and the money went back to the payer's bank on the line's date) |
| `bank_statement` | `debited`, `credited` |

## What happens to a file

- **Nobody recognises it, or two parsers do about equally well:** the whole file is rejected, with the reason. Verita
  never guesses. The sender can say which format it is; that can rule parsers out, but can't make one read a file it
  doesn't recognise.
- **Known format, other version:** rejected. A file can name its version in an optional first line,
  `# verita-format: example-bank-settlement/1`.
- **One bad row:** that row is quarantined with the reason and the rest of the file loads. If the row mentions a
  payment that has a case, the case shows it and becomes a conflict for a person (rule RC-10), because the row nobody
  could read may be the reversal.
- **The same file twice:** nothing changes, whatever its name. Files are recognised by their SHA-256.
- **The same line in two files:** counted once; the case shows both places.

## Worked example

Example Bank sends this settlement report:

```text
Txn Ref|Bank RRN|Txn Amt|Result|Settled On
EXB0001|636000000001|1500.00|PAID|2026-12-24
EXB0002|636000000002|250.50|RTN|2026-12-24
```

It is separated by `|`, and `PAID` and `RTN` are the bank's words for credited and returned. A layout like this needs no
code, only a description. Create `services/disputes/verita_disputes/formats/example_bank.py`:

```python
from verita_disputes.parsers import CsvFormat, Kind

SETTLEMENT = CsvFormat(
    kind=Kind.SETTLEMENT,
    format_id="example-bank-settlement",
    version="1",
    delimiter="|",
    columns=("txn ref", "bank rrn", "txn amt", "result", "settled on"),  # all of them, in lower case
    utr="txn ref",
    rrn="bank rrn",
    amount="txn amt",
    at="settled on",
    status="result",
    statuses={"paid": "credited", "rtn": "returned"},  # the bank's word in lower case -> ours
)
```

Then add it to `BUILTIN` in `services/disputes/verita_disputes/formats/__init__.py`.

- **Leave out codes you aren't sure about.** An unknown code quarantines the row; a wrong guess moves money.
- Use `returned` only for a code that means the money is back with the payer's bank. That bank then credits the customer
  the same day (para 4.6 of the RBI Directions). If the code only says that the credit failed, use `not_credited`.
- Amounts must be plain rupees such as `1500.00`. For `1,500.00` or paise, pass your own `read_amount`; for dates that
  aren't ISO, `read_time`. Raise `BadRow("why")` for a value you can't read.
- For a layout that isn't a simple table, write a class with the same four members. `SwitchLog` and `BankStatement` in
  `formats/samples.py` are short examples, and `rows_to_lines` does the quarantining for you.

## Check it

From the repository, with the packages installed (`pip install -e packages/gateway -e services/disputes`):

```bash
verita parsers list
verita parsers check path/to/file.csv
```

`check` shows which parsers recognise the file, what was read and why any row was quarantined. It loads nothing. It
exits with 1 if the file was rejected or a row was quarantined. Without installing:
`PYTHONPATH=packages/gateway:services/disputes python -m verita_disputes.cli parsers list`.

## Test it

Put a small **made-up** sample in `services/disputes/tests/fixtures/`. Keep the real column layout and codes, but
replace every reference, account number, name and amount. Then copy this template to
`services/disputes/tests/test_example_bank.py`:

```python
from pathlib import Path

from verita_disputes.formats.example_bank import SETTLEMENT
from verita_disputes.parsers import ParserRegistry, SourceFile

SAMPLE = Path(__file__).parent / "fixtures" / "example_bank_settlement.txt"


def test_example_bank_settlement() -> None:
    file = SourceFile(SAMPLE.name, SAMPLE.read_bytes())
    parser, parsed = ParserRegistry([SETTLEMENT]).parse(file)
    assert parser is SETTLEMENT
    assert [(r.utr, r.amount_paise, r.status, r.line) for r in parsed.records] == [
        ("EXB0001", 150000, "credited", 2),
        ("EXB0002", 25050, "returned", 3),
    ]
    assert [(q.line, q.reason) for q in parsed.quarantined] == [(4, "unknown settlement status 'HOLD'")]
```

Include at least one row your parser should refuse, as this one does, and run `make check`.
