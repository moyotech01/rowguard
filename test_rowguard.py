import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import rowguard


BASE = {
    "columns": [
        {"name": "id", "type": "integer", "min": 1, "unique": True},
        {"name": "name", "type": "string", "min_length": 1, "max_length": 30},
        {"name": "amount", "type": "decimal", "min": "0.00", "max": "999999.99"},
        {"name": "active", "type": "boolean"},
        {"name": "date", "type": "date"},
    ]
}


def contract(data=BASE):
    return rowguard.load_contract(json.dumps(data))


def codes(report):
    return [item.code for item in report.errors]


class ContractTests(unittest.TestCase):
    def test_rejects_malformed_or_ambiguous_contracts(self):
        for text in ("{", "[]", "{}", '{"columns": [], "allow_extra_columns": 1}',
                     '{"columns": [], "surprise": true}', '{"columns":[],"x":NaN}',
                     '{"columns":[],"columns":[]}'):
            with self.subTest(text=text), self.assertRaises(rowguard.ContractError):
                rowguard.load_contract(text)

    def test_rejects_huge_json_numbers_and_unsafe_column_names(self):
        huge = '{"columns":[{"name":"x","type":"integer","min":' + "9" * 5000 + '}]}'
        unsafe_names = ["line\\nbreak", "surrogate\\ud800"]
        with self.assertRaises(rowguard.ContractError):
            rowguard.load_contract(huge)
        for escaped in unsafe_names:
            text = '{"columns":[{"name":"' + escaped + '","type":"string"}]}'
            with self.subTest(name=escaped), self.assertRaises(rowguard.ContractError):
                rowguard.load_contract(text)
        with self.assertRaises(rowguard.ContractError) as caught:
            rowguard.load_contract('{"columns":[],"bad\\nkey":true}')
        self.assertIn("\\n", str(caught.exception))
        self.assertNotIn("\n", str(caught.exception))

    def test_contract_column_limit(self):
        data = {"columns": [{"name": f"c{i}", "type": "string"}
                            for i in range(rowguard.MAX_COLUMNS + 1)]}
        with self.assertRaisesRegex(rowguard.ContractError, "column limit"):
            contract(data)

    def test_rejects_duplicate_names_unknown_keys_and_bad_types(self):
        variants = [
            {"columns": [{"name": "x", "type": "string", "mystery": 2}]},
            {"columns": [{"name": "x", "type": "string"}, {"name": "x", "type": "date"}]},
            {"columns": [{"name": "x", "type": "money"}]},
            {"columns": [{"name": "x", "type": []}]},
            {"columns": [{"name": "x", "type": "integer", "min": 1.5}]},
            {"columns": [{"name": "x", "type": "decimal", "min": "NaN"}]},
            {"columns": [{"name": "x", "type": "decimal", "min": "1_000"}]},
            {"columns": [{"name": "x", "type": "decimal", "min": " 1"}]},
            {"columns": [{"name": "x", "type": "string", "min_length": -1}]},
            {"columns": [{"name": "x", "type": "string", "min_length": 4, "max_length": 2}]},
            {"columns": [{"name": "x", "type": "integer", "min_length": 1}]},
            {"columns": [{"name": "x", "type": "string", "choices": ["a", "a"]}]},
            {"columns": [{"name": " x ", "type": "string"}]},
        ]
        for value in variants:
            with self.subTest(value=value), self.assertRaises(rowguard.ContractError):
                contract(value)


class CsvValidationTests(unittest.TestCase):
    def test_valid_mixed_types_and_exact_decimal(self):
        cols, extra = contract()
        report = rowguard.validate_text(
            'id,name,amount,active,date\n1,Ada,0.10,true,2024-02-29\n', cols, extra)
        self.assertTrue(report.valid)
        self.assertEqual(report.rows, 1)

    def test_decimal_grammar_rejects_underscores_and_accepts_scientific_notation(self):
        cols, _ = contract({"columns": [{"name": "amount", "type": "decimal"}]})
        self.assertTrue(rowguard.validate_text("amount\n1e3\n.25\n", cols).valid)
        report = rowguard.validate_text("amount\n1_000\n", cols)
        self.assertEqual(codes(report), ["invalid_type"])

    def test_bom_and_quoted_commas_and_multiline_fields(self):
        data = {"columns": [{"name": "name", "type": "string"}]}
        cols, extra = contract(data)
        report = rowguard.validate_text('\ufeffname\n"Ada, Lovelace"\n"line one\nline two"\n', cols, extra)
        self.assertTrue(report.valid)
        self.assertEqual(report.rows, 2)

    def test_duplicate_empty_missing_and_extra_headers(self):
        cols, extra = contract()
        self.assertIn("duplicate_header", codes(rowguard.validate_text(
            "id,id,name,amount,active,date\n", cols, extra)))
        self.assertIn("empty_header_name", codes(rowguard.validate_text(
            "id,,name,amount,active,date\n", cols, extra)))
        self.assertIn("missing_column", codes(rowguard.validate_text("id,name\n", cols, extra)))
        self.assertIn("unexpected_column", codes(rowguard.validate_text(
            "id,name,amount,active,date,other\n", cols, extra)))

    def test_optional_columns_and_allow_extra_header(self):
        data = {"allow_extra_columns": True, "columns": [
            {"name": "tag", "type": "string", "required": False},
            {"name": "n", "type": "integer"}]}
        cols, extra = contract(data)
        self.assertTrue(rowguard.validate_text("n\n3\n", cols, extra).valid)
        self.assertTrue(rowguard.validate_text("n,tag\n3,ok\n", cols, extra).valid)
        self.assertIn("required_value", codes(rowguard.validate_text("n,tag\n3,\n", cols, extra)))
        nullable_cols, _ = contract({"columns": [
            {"name": "tag", "type": "string", "required": False, "nullable": True},
            {"name": "n", "type": "integer"}]})
        self.assertTrue(rowguard.validate_text("n,tag\n3,\n", nullable_cols).valid)
        self.assertTrue(rowguard.validate_text("n,source\n3,web\n", cols, extra).valid)

    def test_row_width_and_multiline_line_locations(self):
        data = {"columns": [{"name": "x", "type": "string"}, {"name": "y", "type": "string"}]}
        cols, _ = contract(data)
        report = rowguard.validate_text('x,y\n"one\ntwo",ok,extra\na\n', cols)
        widths = [item for item in report.errors if item.code == "row_width"]
        self.assertEqual([(item.row, item.line) for item in widths], [(2, 3), (3, 4)])

    def test_strict_types_date_and_boolean(self):
        data = {"columns": [
            {"name": "i", "type": "integer"}, {"name": "d", "type": "decimal"},
            {"name": "b", "type": "boolean"}, {"name": "t", "type": "date"}]}
        cols, _ = contract(data)
        report = rowguard.validate_text(
            "i,d,b,t\n1.0,NaN,TRUE,2023-02-29\n", cols)
        self.assertEqual(codes(report).count("invalid_type"), 4)

    def test_required_nullable_bounds_choices_and_uniqueness(self):
        data = {"columns": [
            {"name": "id", "type": "integer", "unique": True, "min": 1},
            {"name": "label", "type": "string", "nullable": True,
             "choices": ["red", "blue"]}]}
        cols, _ = contract(data)
        report = rowguard.validate_text("id,label\n0,green\n1,\n1,red\n", cols)
        found = codes(report)
        for expected in ("below_minimum", "not_allowed", "not_unique"):
            self.assertIn(expected, found)
        self.assertNotIn("required_value", found)

    def test_empty_required_and_blank_nullable_are_distinct(self):
        data = {"columns": [
            {"name": "a", "type": "string"},
            {"name": "b", "type": "string", "nullable": True}]}
        cols, _ = contract(data)
        self.assertIn("required_value", codes(rowguard.validate_text("a,b\n,\n", cols)))
        self.assertNotIn("required_value", codes(rowguard.validate_text("a,b\nx,\n", cols)))

    def test_diagnostics_never_echo_cell_contents(self):
        data = {"columns": [{"name": "secret", "type": "integer"}]}
        cols, _ = contract(data)
        report = rowguard.validate_text("secret\nmy-password-123\n", cols)
        rendered = json.dumps(report.as_dict())
        self.assertNotIn("my-password-123", rendered)

    def test_empty_malformed_and_resource_limits(self):
        cols, _ = contract({"columns": [{"name": "x", "type": "string"}]})
        self.assertEqual(codes(rowguard.validate_text("", cols)), ["empty_file"])
        self.assertEqual(codes(rowguard.validate_text('x\n"unfinished', cols)), ["malformed_csv"])
        partial = rowguard.validate_text('x\nnot-an-int\n"unfinished',
                                         contract({"columns": [{"name": "x", "type": "integer"}]})[0])
        self.assertEqual(codes(partial), ["invalid_type", "malformed_csv"])
        self.assertEqual(partial.rows, 1)
        self.assertIn("too_many_rows", codes(rowguard.validate_text("x\na\nb\n", cols, max_rows=1)))
        self.assertIn("too_many_columns", codes(rowguard.validate_text(
            "a,b\n1,2\n", cols, max_columns=1)))
        self.assertIn("malformed_csv", codes(rowguard.validate_text(
            "x\n12345\n", cols, max_field_chars=4)))

    def test_error_report_is_capped(self):
        cols, _ = contract({"columns": [{"name": "x", "type": "integer"}]})
        report = rowguard.validate_text("x\n" + "bad\n" * 1005, cols)
        self.assertEqual(len(report.errors), rowguard.MAX_ERRORS)
        self.assertTrue(report.truncated)
        exact = rowguard.validate_text("x\n" + "bad\n" * 1000, cols)
        self.assertEqual(len(exact.errors), rowguard.MAX_ERRORS)
        self.assertFalse(exact.truncated)

    def test_file_read_rejects_invalid_utf8_and_oversize(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path, schema_path = Path(tmp) / "data.csv", Path(tmp) / "schema.json"
            schema_path.write_text('{"columns":[{"name":"x","type":"string"}]}', encoding="utf-8")
            csv_path.write_bytes(b"x\n\xff")
            with self.assertRaises(rowguard.InputError):
                rowguard.validate_file(csv_path, schema_path)
            csv_path.write_bytes(b"12345")
            original = rowguard.MAX_FILE_BYTES
            try:
                rowguard.MAX_FILE_BYTES = 4
                with self.assertRaises(rowguard.InputError):
                    rowguard.validate_file(csv_path, schema_path)
            finally:
                rowguard.MAX_FILE_BYTES = original


class HostileInputTests(unittest.TestCase):
    def test_crlf_lone_cr_and_escaped_quotes(self):
        cols, extra = contract()
        report = rowguard.validate_text(
            'id,name,amount,active,date\r\n1,"Ada, ""Lovelace""",0.10,true,2024-01-01\r\n',
            cols, extra)
        self.assertTrue(report.valid)
        self.assertEqual(report.rows, 1)
        self.assertTrue(rowguard.validate_text(
            "id,name,amount,active,date\r1,Ada,0.10,true,2024-01-01\r", cols, extra).valid)

    def test_crlf_multiline_field_keeps_physical_line_numbers(self):
        cols, _ = contract()
        report = rowguard.validate_text(
            'id,name,amount,active,date\r\n1,"line1\r\nline2",bad,true,2024-01-01\r\n',
            cols)
        self.assertEqual([(item.code, item.row, item.line) for item in report.errors],
                         [("invalid_type", 2, 3)])

    def test_control_characters_rejected_in_string_cells(self):
        cols, extra = contract()
        allowed = 'id,name,amount,active,date\n1,"tab\there",0.10,true,2024-01-01\n'
        self.assertTrue(rowguard.validate_text(allowed, cols, extra).valid)
        for hostile in ("\x00", "\x1b", "\x0c", "\x7f"):
            with self.subTest(hostile=repr(hostile)):
                report = rowguard.validate_text(
                    f"id,name,amount,active,date\n1,a{hostile}b,0.10,true,2024-01-01\n",
                    cols, extra)
                self.assertEqual(codes(report), ["control_char"])
                self.assertNotIn(hostile, json.dumps(report.as_dict()))

    def test_control_characters_rejected_in_header_names(self):
        cols, extra = contract()
        for hostile_header in ("na\x00me", "na\x1b[31mme", "na\nme"):
            with self.subTest(header=repr(hostile_header)):
                report = rowguard.validate_text(
                    f'id,"{hostile_header}",amount,active,date\n', cols, extra)
                self.assertEqual(codes(report), ["invalid_header_name"])


class CliTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parent

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(self.ROOT / "rowguard.py"), *args],
            capture_output=True, text=True, cwd=self.ROOT, timeout=60)

    def test_exit_zero_prints_ok(self):
        result = self.run_cli("examples/transactions.csv", "--schema", "examples/contract.json")
        self.assertEqual(result.returncode, 0)
        self.assertIn("OK:", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_exit_one_prints_diagnostics(self):
        result = self.run_cli(
            "examples/transactions-with-errors.csv", "--schema", "examples/contract.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAILED:", result.stdout)
        self.assertIn("not_unique", result.stdout)

    def test_json_report_for_valid_input(self):
        result = self.run_cli(
            "examples/transactions.csv", "--schema", "examples/contract.json", "--json")
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["valid"])
        self.assertEqual(payload["rows_checked"], 2)
        self.assertEqual(payload["error_count"], 0)

    def test_json_report_lists_every_error(self):
        result = self.run_cli(
            "examples/transactions-with-errors.csv",
            "--schema", "examples/contract.json", "--json")
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["valid"])
        self.assertEqual(payload["error_count"], len(payload["errors"]))
        self.assertGreater(payload["error_count"], 0)

    def test_missing_csv_and_broken_contract_exit_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_cli(str(Path(tmp) / "missing.csv"),
                                  "--schema", "examples/contract.json")
            self.assertEqual(result.returncode, 2)
            self.assertIn("rowguard:", result.stderr)
            broken = Path(tmp) / "broken.json"
            broken.write_text("{", encoding="utf-8")
            result = self.run_cli("examples/transactions.csv", "--schema", str(broken))
            self.assertEqual(result.returncode, 2)
            self.assertIn("rowguard:", result.stderr)

    def test_fatal_errors_are_json_in_json_mode(self):
        result = self.run_cli("missing.csv", "--schema", "examples/contract.json", "--json")
        self.assertEqual(result.returncode, 2)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["valid"])
        self.assertIn("fatal", payload)

    def test_usage_error_without_schema_exits_two(self):
        result = self.run_cli("examples/transactions.csv")
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
