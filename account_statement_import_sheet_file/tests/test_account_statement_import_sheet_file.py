# Copyright 2019 ForgeFlow, S.L.
# Copyright 2020 CorporateHub (https://corporatehub.eu)
# Copyright 2025 Tecnativa - Pedro M. Baeza
# Copyright 2025 Jacques-Etienne Baudoux (BCIM) <je@bcim.be>
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from base64 import b64decode, b64encode
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from struct import pack
from unittest.mock import patch
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZIP_LZMA, ZipFile

from openpyxl import Workbook

from odoo.exceptions import UserError, ValidationError
from odoo.tests import Form
from odoo.tools import float_round, mute_logger

from odoo.addons.account_statement_import_sheet_file.models.account_statement_import_sheet_parser import (  # noqa: E501
    MAX_XLSX_MEMBERS,
    MAX_XLSX_UNCOMPRESSED_BYTES,
    _check_xlsx_zip_bounds,
)

from .common import Common


class TestAccountStatementImportSheetFile(Common):
    def test_xlsx_dates_numbers_empty_cells_and_offsets(self):
        self.sample_statement_map.write(
            {
                "header_lines_skip_count": 2,
                "offset_column": 1,
                "footer_lines_skip_count": 1,
                "skip_empty_lines": True,
                "original_currency_column": False,
                "original_amount_column": False,
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        workbook = Workbook()
        for row in [
            ["Title"],
            ["Unused", "Date", "Amount", "Label"],
            ["x", datetime(2026, 9, 1), 100, None],
            [None, None, None, None],
            ["x", datetime(2026, 9, 2), -12.5, "Fee"],
            ["Footer"],
        ]:
            workbook.active.append(row)
        with (
            BytesIO() as stream,
            patch.dict("sys.modules", {"xlrd": None, "chardet": None}),
        ):
            workbook.save(stream)
            lines = self.parser._parse_lines(
                self.sample_statement_map, stream.getvalue(), "USD"
            )
        workbook.close()
        self.assertEqual([line["amount"] for line in lines], [100, -12.5])
        self.assertEqual(
            [line["timestamp"] for line in lines],
            [datetime(2026, 9, 1), datetime(2026, 9, 2)],
        )
        self.assertEqual([line["description"] for line in lines], ["", "Fee"])

    def test_import_csv_file(self):
        wizard = self._get_import_wizard("fixtures/sample_statement_en.csv")
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 2)

    def test_csv_footer_skip_counts_quoted_multiline_fields_as_one_record(self):
        self.sample_statement_map.write(
            {
                "footer_lines_skip_count": 1,
                "original_currency_column": False,
                "original_amount_column": False,
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        data = (
            b"Date,Amount,Label\n"
            b'09/01/2026,100,"Deposit\ncontinued"\n'
            b"09/02/2026,-12.50,Fee\n"
            b"09/03/2026,999,Footer\n \t\n\n"
        )
        for csv_data in (data, data.rstrip()):
            with self.subTest(csv_data=csv_data):
                lines = self.parser._parse_lines(
                    self.sample_statement_map, csv_data, "USD"
                )
                self.assertEqual([line["amount"] for line in lines], [100, -12.50])
                self.assertEqual(lines[0]["description"], "Deposit\ncontinued")

    def _headerless_csv_mapping(self):
        return self.AccountStatementImportSheetMapping.create(
            {
                "name": "Synthetic headerless CSV",
                "no_header": True,
                "header_lines_skip_count": 0,
                "delimiter": "comma",
                "float_decimal_sep": "dot",
                "float_thousands_sep": "comma",
                "timestamp_format": "%m/%d/%Y",
                "timestamp_column": "0",
                "amount_column": "1",
                "description_column": "-5, -1, 4, unused",
                "balance_column": "8",
                "debit_credit_column": "-6",
            }
        )

    def test_headerless_csv_ignores_indexes_outside_the_row(self):
        mapping = self._headerless_csv_mapping()
        data = b"09/01/2026,25.00,Deposit\n09/02/2026,-2.50,Fee\n"

        lines = self.parser._parse_lines(mapping, data, "USD")

        self.assertEqual([line["description"] for line in lines], ["Deposit", "Fee"])
        self.assertEqual([line["amount"] for line in lines], [25, -2.50])
        self.assertTrue(all("balance" not in line for line in lines))

    def test_headerless_csv_requires_mapped_transaction_fields(self):
        mapping = self._headerless_csv_mapping()
        data = b"09/01/2026,25.00,Deposit\n"

        mapping.currency_column = "9"
        with self.assertRaisesRegex(UserError, "mapped currency column is missing"):
            self.parser._parse_lines(mapping, data, "USD")

        mapping.currency_column = "3"
        padded_data = b"09/01/2026,25.00,Deposit, \n"
        with self.assertRaisesRegex(UserError, "mapped currency column is missing"):
            self.parser._parse_lines(mapping, padded_data, "USD")

        mapping.write({"currency_column": False, "timestamp_column": "9"})
        with self.assertRaisesRegex(UserError, "mapped date column is missing"):
            self.parser._parse_lines(mapping, data, "USD")

        mapping.timestamp_column = "0"
        for missing_column in ("-9", "unused"):
            mapping.amount_column = missing_column
            with self.assertRaisesRegex(UserError, "mapped amount column is missing"):
                self.parser._parse_lines(mapping, data, "USD")

        mapping.write({"amount_type": "absolute_value", "amount_column": "1"})
        with self.assertRaisesRegex(UserError, "mapped debit or credit indicator"):
            self.parser._parse_lines(mapping, data, "USD")

        mapping.write(
            {
                "amount_type": "distinct_credit_debit",
                "amount_column": False,
                "amount_debit_column": "-9",
                "amount_credit_column": "-10",
                "original_amount_column": "1",
                "original_currency_column": "3",
            }
        )
        with self.assertRaisesRegex(UserError, "mapped amount column is missing"):
            self.parser._parse_lines(mapping, b"09/01/2026,25.00,Deposit,EUR\n", "USD")
        lines = self.parser._parse_lines(
            mapping, b"09/01/2026,25.00,Deposit,USD\n", "USD"
        )
        self.assertEqual(lines[0]["amount"], 25.0)

    def _balance_sheet_mapping(self):
        mapping = self.sample_statement_map
        mapping.write(
            {
                "balance_column": "Balance",
                "debit_credit_column": "Direction",
                "original_currency_column": False,
                "original_amount_column": False,
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        return mapping

    def _import_synthetic_balance_sheet(self, data, mapping):
        wizard = self.AccountStatementImport.with_context(
            journal_id=self.journal.id, account_statement_import_sheet_file_test=True
        ).create(
            {
                "statement_filename": "synthetic.csv",
                "statement_file": b64encode(data),
                "sheet_mapping_id": mapping.id,
            }
        )
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        return statement

    def test_sheet_missing_opening_balance_does_not_replace_a_real_zero_balance(self):
        mapping = self._balance_sheet_mapping()
        data = (
            b"Date,Amount,Label,Direction,Balance\n"
            b"09/01/2026,25.00,Deposit, , \n"
            b"09/02/2026,-5.00,Withdrawal,,0.00\n"
        )
        parser = self.parser.with_context(journal_id=self.journal.id)

        _currency, _account, statements = parser.parse(data, mapping, "synthetic.csv")

        statement = statements[0]
        self.assertNotIn("balance_start", statement)
        self.assertEqual(statement["balance_end_real"], 0.0)
        self.assertEqual(
            [float(line["amount"]) for line in statement["transactions"]], [25.0, -5.0]
        )
        imported = self._import_synthetic_balance_sheet(data, mapping)
        self.assertEqual(imported.balance_end, 20.0)
        self.assertEqual(imported.balance_end_real, 0.0)

    def test_sheet_calculates_an_absent_closing_balance_from_imported_movements(self):
        mapping = self._balance_sheet_mapping()
        data = (
            b"Date,Amount,Label,Direction,Balance\n"
            b"09/01/2026,25.00,Deposit,,45.00\n"
            b"09/02/2026,-5.00,Withdrawal,,\n"
        )
        parser = self.parser.with_context(journal_id=self.journal.id)
        _currency, _account, [statement] = parser.parse(data, mapping, "synthetic.csv")
        self.assertEqual(statement["balance_start"], 20.0)
        self.assertNotIn("balance_end_real", statement)

        imported = self._import_synthetic_balance_sheet(data, mapping)
        self.assertEqual(imported.balance_start, 20.0)
        self.assertEqual(imported.balance_end_real, 40.0)

    def test_csv_mapping_trims_spaces_around_column_names(self):
        mapping = self.sample_statement_map
        mapping.write(
            {
                "description_column": "Label, Notes, ",
                "original_currency_column": False,
                "original_amount_column": False,
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        data = b"Date,Amount,Label, Notes\n09/01/2026,25.00,Deposit,Customer ref\n"

        lines = self.parser._parse_lines(mapping, data, "USD")

        self.assertEqual(lines[0]["description"], "Deposit Customer ref")
        self.assertEqual(lines[0]["amount"], 25)

    def test_whitespace_only_csv_fails_as_an_empty_file(self):
        with self.assertRaisesRegex(UserError, "Failed to parse file"):
            self.parser._parse_lines(self.sample_statement_map, b" \n \t\n \n", "USD")

    def test_csv_reports_a_missing_header_row_or_mapped_column(self):
        mapping = self._balance_sheet_mapping()
        mapping.header_lines_skip_count = -1
        self.assertEqual(
            self.parser.parse_header(iter([[" Date "]]), mapping), ["Date"]
        )
        mapping.header_lines_skip_count = 1
        data = (
            b"Date,Amount,Details,Direction,Balance\n09/01/2026,25.00,Deposit,,45.00\n"
        )
        with self.assertRaisesRegex(UserError, "mapped column 'Label' is missing"):
            self.parser._parse_lines(mapping, data, "USD")
        mapping.header_lines_skip_count = 3
        with self.assertRaisesRegex(UserError, "missing header row 3"):
            self.parser._parse_lines(mapping, data, "USD")

    def test_mapped_rows_can_use_named_and_numeric_keys(self):
        columns = {"description": ["missing", "purpose", 4, 5]}
        row = {"purpose": "Deposit", 5: "at branch"}
        self.assertEqual(
            self.parser._get_values_from_column(row, columns, "description"),
            "Deposit at branch",
        )
        self.assertIsNone(
            self.parser._get_values_from_column({}, columns, "description")
        )

    def test_import_without_a_description_uses_the_default_label(self):
        mapping = self._balance_sheet_mapping()
        mapping.description_column = False
        data = b"Date,Amount,Direction,Balance\n09/01/2026,25.00,,45.00\n"
        statement = self._import_synthetic_balance_sheet(data, mapping)
        self.assertEqual(statement.line_ids.payment_ref, "N/A")

    def test_spreadsheet_import_propagates_interrupts(self):
        wizard = self._get_import_wizard("fixtures/sample_statement_en.csv")
        wizard = wizard.with_context(account_statement_import_sheet_file_test=False)
        with (
            patch.object(type(self.parser), "parse", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            wizard.import_file_button()

    def test_spreadsheet_import_rejects_a_stale_selected_journal(self):
        wizard = self._get_import_wizard("fixtures/sample_statement_en.csv")
        with self.assertRaisesRegex(UserError, "Select an existing journal"):
            wizard.with_context(journal_id=-1).import_file_button()

    def test_csv_defaults_to_utf8_when_encoding_is_cleared(self):
        mapping = self.sample_statement_map
        mapping.write(
            {
                "file_encoding": False,
                "original_currency_column": False,
                "original_amount_column": False,
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        data = "Date,Amount,Label\n09/01/2026,100,Café Zihuatanejo\n".encode()
        lines = self.parser._parse_lines(mapping, data, "USD")
        self.assertEqual([line["description"] for line in lines], ["Café Zihuatanejo"])

    def test_undetected_csv_encoding_reports_decode_error(self):
        with (
            patch(
                "chardet.detect",
                return_value={"encoding": None},
            ),
            self.assertRaises(UnicodeDecodeError),
        ):
            self.parser._parse_lines(self.sample_statement_map, b"\xff", "USD")

    def test_csv_works_without_optional_excel_and_encoding_readers(self):
        mapping = self._headerless_csv_mapping()
        data = "09/01/2026,25.00,Café\n".encode()
        with patch.dict("sys.modules", {"xlrd": None, "chardet": None}):
            lines = self.parser._parse_lines(mapping, data, "USD")
            with self.assertRaises(UnicodeDecodeError):
                self.parser._parse_lines(mapping, b"\xff", "USD")
        self.assertEqual([line["description"] for line in lines], ["Café"])
        self.assertEqual([line["amount"] for line in lines], [25])

    def test_unreadable_encoding_detector_preserves_the_decode_error(self):
        with (
            patch(
                "odoo.addons.account_statement_import_sheet_file.models"
                ".account_statement_import_sheet_parser.import_module",
                side_effect=PermissionError(),
            ),
            self.assertRaises(UnicodeDecodeError),
        ):
            self.parser._decode_data_file(b"\xff")

    def test_unset_csv_dialect_uses_the_default_delimiter_and_quote(self):
        mapping = self.AccountStatementImportSheetMapping.new(
            {"delimiter": False, "quotechar": False, "header_lines_skip_count": 0}
        )
        data = self.parser._parse_csv_text(mapping, 'Label,Amount\n"July, rent",25')
        self.assertEqual(self.parser.parse_header(data, mapping), ["Label", "Amount"])
        self.assertEqual(list(data), [["July, rent", "25"]])

    def test_csv_preserves_transaction_audit_details(self):
        self.sample_statement_map.write(
            {
                "balance_column": "Balance",
                "transaction_id_column": "Transaction ID",
                "bank_name_column": "Bank",
                "bank_account_column": "Account",
                "reference_column": "Reference",
                "notes_column": "Notes",
                "original_currency_column": False,
                "original_amount_column": False,
                "partner_name_column": False,
            }
        )
        csv_data = (
            b"Date,Label,Amount,Balance,Transaction ID,Bank,Account,Reference,Notes\n"
            b"09/02/2026,Fee,-25.00,1100.00,,,,,Service charge\n"
            b"09/01/2026,Deposit,125.00,1125.00,TX-001,Fixture Bank,"
            b"FIXTURE-001,DEP-001,Counter deposit\n"
        )
        currency, _account, statements = self.parser.with_context(
            journal_id=self.journal.id
        ).parse(csv_data, self.sample_statement_map, "audit.csv")
        self.assertEqual(currency, "USD")
        self.assertEqual(len(statements), 1)
        statement = statements[0]
        self.assertEqual(statement["date"], datetime(2026, 9, 1).date())
        # Opening 1000 + deposit 125 - fee 25 = closing 1100.
        self.assertEqual(statement["balance_start"], 1000)
        self.assertEqual(statement["balance_end_real"], 1100)
        transactions = statement["transactions"]
        self.assertEqual(len(transactions), 2)
        deposit, fee = transactions
        self.assertEqual(
            [line["payment_ref"] for line in transactions], ["Deposit", "Fee"]
        )
        self.assertEqual(
            [line["date"] for line in transactions],
            [datetime(2026, 9, 1), datetime(2026, 9, 2)],
        )
        self.assertEqual([line["amount"] for line in transactions], ["125.0", "-25.0"])
        self.assertEqual(deposit["ref"], "DEP-001")
        self.assertEqual(deposit["account_number"], "FIXTURE-001")
        self.assertEqual(
            deposit["unique_import_id"],
            f"TX-001-{int(datetime(2026, 9, 1).timestamp())}",
        )
        self.assertEqual(
            deposit["narration"],
            "Counter deposit\nBank: Fixture Bank; Account: FIXTURE-001; "
            "Transaction ID: TX-001;",
        )
        self.assertEqual(fee["narration"], "Service charge")
        for name in ("unique_import_id", "ref", "account_number"):
            self.assertNotIn(name, fee)
        for line in transactions:
            self.assertEqual(line["currency_id"], self.currency_usd.id)
            self.assertNotIn("foreign_currency_id", line)
            self.assertNotIn("amount_currency", line)

    def test_utf16_csv_preserves_dates_labels_and_balances(self):
        self.sample_statement_map.write(
            {
                "balance_column": "Balance",
                "original_currency_column": False,
                "original_amount_column": False,
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        csv_data = (
            "Date,Label,Amount,Balance\n"
            "09/02/2026,Café fee,-25.00,1100.00\n"
            "09/01/2026,Café deposit,125.00,1125.00\n"
        ).encode("utf-16")
        for encoding in ("utf-8", "utf-16"):
            with self.subTest(configured_encoding=encoding):
                self.sample_statement_map.file_encoding = encoding
                currency, _account, statements = self.parser.with_context(
                    journal_id=self.journal.id
                ).parse(csv_data, self.sample_statement_map, "utf16.csv")
                self.assertEqual(currency, "USD")
                self.assertEqual(len(statements), 1)
                statement = statements[0]
                self.assertEqual(statement["date"], datetime(2026, 9, 1).date())
                self.assertEqual(statement["balance_start"], 1000)
                self.assertEqual(statement["balance_end_real"], 1100)
                transactions = statement["transactions"]
                self.assertEqual(len(transactions), 2)
                self.assertEqual(
                    [line["date"] for line in transactions],
                    [datetime(2026, 9, 1), datetime(2026, 9, 2)],
                )
                self.assertEqual(
                    [line["payment_ref"] for line in transactions],
                    ["Café deposit", "Café fee"],
                )
                self.assertEqual(
                    [line["amount"] for line in transactions], ["125.0", "-25.0"]
                )
                for line in transactions:
                    self.assertEqual(line["currency_id"], self.currency_usd.id)
                    self.assertNotIn("foreign_currency_id", line)
                    self.assertNotIn("amount_currency", line)

    def test_utf16_bom_without_csv_data_is_refused(self):
        self.sample_statement_map.file_encoding = "utf-16"
        self.assertFalse(self.AccountBankStatement.search(self.statement_domain))
        wizard = self.AccountStatementImport.with_context(
            journal_id=self.journal.id, account_statement_import_sheet_file_test=True
        ).create(
            {
                "statement_filename": "empty-utf16.csv",
                "statement_file": b64encode(b"\xff\xfe"),
                "sheet_mapping_id": self.sample_statement_map.id,
            }
        )
        with self.assertRaisesRegex(UserError, "Failed to parse file"):
            wizard.import_file_button()
        self.assertFalse(self.AccountBankStatement.search(self.statement_domain))

    def test_yearless_csv_dates_use_the_current_or_previous_year(self):
        self.sample_statement_map.write(
            {
                "timestamp_format": "%m/%d",
                "balance_column": "Balance",
                "original_currency_column": False,
                "original_amount_column": False,
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        cases = [
            (
                b"01/15,Deposit,125.00,1125.00\n",
                "Deposit",
                "125.0",
                1125,
                datetime(2026, 1, 15),
            ),
            (b"12/15,Fee,-25.00,975.00\n", "Fee", "-25.0", 975, datetime(2025, 12, 15)),
        ]
        with patch(
            "odoo.addons.account_statement_import_sheet_file.models."
            "account_statement_import_sheet_parser.datetime",
            wraps=datetime,
        ) as clock:
            clock.now.return_value = datetime(2026, 6, 30, 12)
            for row, label, amount, closing, expected_date in cases:
                with self.subTest(label=label):
                    currency, _account, statements = self.parser.with_context(
                        journal_id=self.journal.id
                    ).parse(
                        b"Date,Label,Amount,Balance\n" + row,
                        self.sample_statement_map,
                        "yearless.csv",
                    )
                    self.assertEqual(currency, "USD")
                    self.assertEqual(len(statements), 1)
                    statement = statements[0]
                    self.assertEqual(statement["date"], expected_date.date())
                    # Closing less the signed transaction independently gives 1000.
                    self.assertEqual(statement["balance_start"], 1000)
                    self.assertEqual(statement["balance_end_real"], closing)
                    self.assertEqual(len(statement["transactions"]), 1)
                    transaction = statement["transactions"][0]
                    self.assertEqual(transaction["date"], expected_date)
                    self.assertEqual(transaction["payment_ref"], label)
                    self.assertEqual(transaction["amount"], amount)
                    self.assertEqual(transaction["currency_id"], self.currency_usd.id)
                    self.assertNotIn("foreign_currency_id", transaction)
                    self.assertNotIn("amount_currency", transaction)

    def test_import_empty_csv_file(self):
        wizard = self._get_import_wizard("fixtures/empty_statement_en.csv")
        with self.assertRaises(UserError):
            wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 0)

    def test_import_xlsx_file(self):
        wizard = self._get_import_wizard("fixtures/sample_statement_en.xlsx")
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 2)

    def test_import_legacy_xls_preserves_dates_amounts_and_currency(self):
        wizard = self._get_import_wizard("fixtures/sample_statement_en.xls")
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        lines = statement.line_ids.sorted("amount")
        self.assertEqual(lines.mapped("amount"), [-33.50, 1525.0])
        self.assertEqual(lines.mapped("date"), [datetime(2018, 12, 15).date()] * 2)
        self.assertEqual(lines[1].foreign_currency_id, self.currency_eur)
        self.assertEqual(lines[1].amount_currency, 1000.0)

    def test_import_empty_xlsx_file(self):
        wizard = self._get_import_wizard("fixtures/empty_statement_en.xlsx")
        with self.assertRaises(UserError):
            wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 0)

    def test_original_currency(self):
        wizard = self._get_import_wizard("fixtures/original_currency.csv")
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 1)
        line = statement.line_ids
        self.assertEqual(line.currency_id, self.currency_usd)
        self.assertEqual(line.amount, 1525.0)
        self.assertEqual(line.foreign_currency_id, self.currency_eur)
        line_amount_currency = float_round(line.amount_currency, precision_digits=1)
        self.assertEqual(line_amount_currency, 1000.0)

    def test_archived_original_currency_requires_activation_before_import(self):
        self.currency_eur.active = False
        wizard = self._get_import_wizard("fixtures/original_currency.csv")
        with self.assertRaisesRegex(UserError, "Activate the original currency 'EUR'"):
            wizard.import_file_button()
        self.assertFalse(self.AccountBankStatement.search(self.statement_domain))

    def test_unknown_original_currency_rejects_the_import(self):
        wizard = self._get_import_wizard("fixtures/original_currency.csv")
        payload = b64decode(wizard.statement_file).replace(b'"EUR"', b'"ZZZ"')
        wizard.statement_file = b64encode(payload)
        with self.assertRaisesRegex(UserError, "original currency 'ZZZ'"):
            wizard.import_file_button()
        self.assertFalse(self.AccountBankStatement.search(self.statement_domain))

    def test_original_currency_no_header(self):
        no_header_statement_map = self.AccountStatementImportSheetMapping.create(
            {
                "name": "Sample Statement",
                "float_thousands_sep": "comma",
                "float_decimal_sep": "dot",
                "header_lines_skip_count": 0,
                "delimiter": "comma",
                "quotechar": '"',
                "timestamp_format": "%m/%d/%Y",
                "no_header": True,
                "timestamp_column": "0",
                "amount_column": "3",
                "original_currency_column": "2",
                "original_amount_column": "4",
                "description_column": "1,7",
                "partner_name_column": "5",
                "bank_account_column": "6",
            }
        )
        wizard = self._get_import_wizard("fixtures/original_currency_no_header.csv")
        wizard.sheet_mapping_id = no_header_statement_map.id
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 1)
        line = statement.line_ids
        self.assertEqual(line.currency_id, self.currency_usd)
        self.assertEqual(line.foreign_currency_id, self.currency_eur)
        self.assertEqual(line.amount_currency, 1000.0)
        self.assertEqual(line.payment_ref, "Your payment INV0001")

    def test_original_currency_empty(self):
        wizard = self._get_import_wizard("fixtures/original_currency_empty.csv")
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 1)
        line = statement.line_ids
        self.assertFalse(line.foreign_currency_id)
        self.assertEqual(line.amount_currency, 0.0)

    def test_same_currency_fallback_preserves_amount_signs_and_opening_balance(self):
        self.sample_statement_map.write(
            {
                "balance_column": "Balance",
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        data = (
            b"Date,Label,Amount,Currency,Amount Currency,Balance\n"
            b"09/01/2026,Deposit,,USD,45.00,745.00\n"
            b"09/02/2026,Fee,,USD,-20.00,725.00\n"
            b"09/03/2026,Adjustment,5.00,USD,99.00,730.00\n"
            b"09/04/2026,Zero,0.00,USD,45.00,730.00\n"
        )
        _, _, statements = self.parser.with_context(journal_id=self.journal.id).parse(
            data, self.sample_statement_map, "matching-currency.csv"
        )
        statement = statements[0]
        self.assertEqual(statement["balance_start"], 700.0)
        self.assertEqual(statement["balance_end_real"], 730.0)
        transactions = statement["transactions"]
        self.assertEqual(
            [float(line["amount"]) for line in transactions], [45, -20, 5, 0]
        )
        self.assertFalse(any("foreign_currency_id" in line for line in transactions))

    def test_same_currency_fallback_respects_the_debit_credit_indicator(self):
        self.sample_statement_map.write(
            {
                "amount_type": "absolute_value",
                "debit_credit_column": "Direction",
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        data = (
            b"Date,Label,Amount,Currency,Amount Currency,Direction\n"
            b"09/01/2026,Fee,,USD,20.00,D\n"
            b"09/02/2026,Deposit,,USD,45.00,C\n"
        )
        lines = self.parser._parse_lines(self.sample_statement_map, data, "USD")
        self.assertEqual([line["amount"] for line in lines], [-20.0, 45.0])

    def test_multi_currency(self):
        self.sample_statement_map.write(
            {
                "currency_column": "Currency",
                "original_currency_column": None,
                "original_amount_column": None,
            }
        )
        wizard = self._get_import_wizard("fixtures/multi_currency.csv")
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 1)
        line = statement.line_ids
        self.assertFalse(line.foreign_currency_id)
        self.assertEqual(line.amount, -33.5)

    def test_balance(self):
        self.sample_statement_map.write(
            {
                "balance_column": "Balance",
                "original_currency_column": None,
                "original_amount_column": None,
            }
        )
        wizard = self._get_import_wizard("fixtures/balance.csv")
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 2)
        self.assertEqual(statement.balance_start, 10.0)
        self.assertEqual(statement.balance_end_real, 1510.0)
        self.assertEqual(statement.balance_end, 1510.0)

    def test_debit_credit(self):
        self.sample_statement_map.write(
            {
                "balance_column": "Balance",
                "original_currency_column": None,
                "original_amount_column": None,
                "debit_credit_column": "D/C",
                "debit_value": "D",
                "credit_value": "C",
            }
        )
        wizard = self._get_import_wizard("fixtures/debit_credit.csv")
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 2)
        self.assertEqual(statement.balance_start, 10.0)
        self.assertEqual(statement.balance_end_real, 1510.0)
        self.assertEqual(statement.balance_end, 1510.0)

    def test_debit_credit_amount(self):
        self.sample_statement_map.write(
            {
                "amount_type": "distinct_credit_debit",
                "amount_debit_column": "Debit",
                "amount_credit_column": "Credit",
                "balance_column": "Balance",
                "amount_column": None,
                "original_currency_column": None,
                "original_amount_column": None,
            }
        )
        wizard = self._get_import_wizard("fixtures/debit_credit_amount.csv")
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 4)
        self.assertEqual(statement.balance_start, 10.0)
        self.assertEqual(statement.balance_end_real, 1510.0)
        self.assertEqual(statement.balance_end, 1510.0)

    def test_metadata_separated_debit_credit_csv(self):
        self.sample_statement_map.write(
            {
                "footer_lines_skip_count": 1,
                "header_lines_skip_count": 5,
                "amount_column": None,
                "partner_name_column": None,
                "bank_account_column": None,
                "float_thousands_sep": "none",
                "float_decimal_sep": "comma",
                "timestamp_format": "%m/%d/%y",
                "original_currency_column": None,
                "original_amount_column": None,
                "amount_type": "distinct_credit_debit",
                "amount_debit_column": "Debit",
                "amount_credit_column": "Credit",
            }
        )
        wizard = self._get_import_wizard(
            "fixtures/meta_data_separated_credit_debit.csv"
        )
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 4)
        line1 = statement.line_ids.filtered(lambda x: x.payment_ref == "LABEL 1")
        line4 = statement.line_ids.filtered(lambda x: x.payment_ref == "LABEL 4")
        self.assertEqual(line1.amount, 50)
        self.assertEqual(line4.amount, -1300)

    def test_metadata_separated_debit_credit_xlsx(self):
        self.sample_statement_map.write(
            {
                "footer_lines_skip_count": 1,
                "header_lines_skip_count": 5,
                "amount_column": None,
                "partner_name_column": None,
                "bank_account_column": None,
                "float_thousands_sep": "none",
                "float_decimal_sep": "comma",
                "timestamp_format": "%m/%d/%y",
                "original_currency_column": None,
                "original_amount_column": None,
                "amount_type": "distinct_credit_debit",
                "amount_debit_column": "Debit",
                "amount_credit_column": "Credit",
            }
        )
        wizard = self._get_import_wizard(
            "fixtures/meta_data_separated_credit_debit.xlsx"
        )
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 4)
        line1 = statement.line_ids.filtered(lambda x: x.payment_ref == "LABEL 1")
        line4 = statement.line_ids.filtered(lambda x: x.payment_ref == "LABEL 4")
        self.assertEqual(line1.amount, 50)
        self.assertEqual(line4.amount, -1300)

    def test_amount_inverse_sign(self):
        self.sample_statement_map.amount_inverse_sign = True
        wizard = self._get_import_wizard(
            "fixtures/sample_statement_credit_card_inverse_sign_en.csv"
        )
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 2)
        line1 = statement.line_ids.filtered(lambda x: x.payment_ref == "LABEL 1")
        self.assertEqual(line1.amount, -33.50)
        line2 = statement.line_ids.filtered(lambda x: x.payment_ref == "LABEL 2")
        self.assertEqual(line2.amount, 1525.00)
        self.assertEqual(line2.amount_currency, 1000.00)

    def test_import_xlsx_empty_values(self):
        sample_statement_map_empty_values = (
            self.AccountStatementImportSheetMapping.create(
                {
                    "name": "Sample Statement with empty values",
                    "amount_type": "distinct_credit_debit",
                    "float_decimal_sep": "comma",
                    "delimiter": "n/a",
                    "no_header": 0,
                    "footer_lines_skip_count": 1,
                    "amount_inverse_sign": 0,
                    "header_lines_skip_count": 1,
                    "quotechar": '"',
                    "float_thousands_sep": "dot",
                    "reference_column": "REF",
                    "description_column": "DESCRIPTION",
                    "amount_credit_column": "DEBIT",
                    "amount_debit_column": "CREDIT",
                    "balance_column": "BALANCE",
                    "timestamp_format": "%d/%m/%Y",
                    "timestamp_column": "DATE",
                }
            )
        )
        wizard = self._get_import_wizard(
            "fixtures/sample_statement_en_empty_values.xlsx"
        )
        wizard.sheet_mapping_id = sample_statement_map_empty_values.id
        wizard.import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 3)

    def test_mapping_separator_onchanges_preserve_import_amounts(self):
        cases = (
            (
                "comma",
                "dot",
                "float_thousands_sep",
                "dot",
                "dot",
                "comma",
                "1.234,56",
                "-25,00",
            ),
            (
                "dot",
                "comma",
                "float_thousands_sep",
                "comma",
                "comma",
                "dot",
                "1,234.56",
                "-25.00",
            ),
            (
                "dot",
                "comma",
                "float_decimal_sep",
                "dot",
                "comma",
                "dot",
                "1,234.56",
                "-25.00",
            ),
            (
                "comma",
                "dot",
                "float_decimal_sep",
                "comma",
                "dot",
                "comma",
                "1.234,56",
                "-25,00",
            ),
            (
                "comma",
                "dot",
                "float_thousands_sep",
                "quote",
                "quote",
                "dot",
                "1'234.56",
                "-25.00",
            ),
            (
                "comma",
                "dot",
                "float_decimal_sep",
                "none",
                "comma",
                "none",
                "123456",
                "-2500",
            ),
        )
        for (
            thousands,
            decimal,
            changed,
            value,
            expected_thousands,
            expected_decimal,
            deposit,
            fee,
        ) in cases:
            with self.subTest(field=changed, value=value, initial=(thousands, decimal)):
                mapping = self.sample_statement_map.copy(
                    {
                        "name": "Separator import fixture",
                        "float_thousands_sep": thousands,
                        "float_decimal_sep": decimal,
                        "delimiter": "semicolon",
                        "timestamp_format": "%m/%d/%Y",
                        "amount_type": "simple_value",
                        "amount_column": "Amount",
                        "balance_column": False,
                        "currency_column": False,
                        "original_currency_column": False,
                        "original_amount_column": False,
                        "partner_name_column": False,
                        "bank_name_column": False,
                        "bank_account_column": False,
                        "transaction_id_column": False,
                        "reference_column": False,
                        "notes_column": False,
                    }
                )
                with Form(
                    mapping,
                    view="account_statement_import_sheet_file.account_statement_import_sheet_mapping_tree",
                ) as mapping_form:
                    setattr(mapping_form, changed, value)
                self.assertEqual(mapping.float_thousands_sep, expected_thousands)
                self.assertEqual(mapping.float_decimal_sep, expected_decimal)
                csv_data = (
                    "Date;Label;Amount\n"
                    f"09/01/2026;Deposit;{deposit}\n"
                    f"09/02/2026;Fee;{fee}\n"
                ).encode()
                currency, _account, statements = self.parser.with_context(
                    journal_id=self.journal.id
                ).parse(csv_data, mapping, "separators.csv")
                self.assertEqual(currency, "USD")
                self.assertEqual(len(statements), 1)
                transactions = statements[0]["transactions"]
                self.assertEqual(len(transactions), 2)
                self.assertEqual(
                    [line["date"] for line in transactions],
                    [datetime(2026, 9, 1), datetime(2026, 9, 2)],
                )
                self.assertEqual(
                    [line["payment_ref"] for line in transactions], ["Deposit", "Fee"]
                )
                self.assertEqual(
                    [line["amount"] for line in transactions], ["1234.56", "-25.0"]
                )
                self.assertEqual(
                    sum(Decimal(line["amount"]) for line in transactions),
                    Decimal("1209.56"),
                )
                for line in transactions:
                    self.assertEqual(line["currency_id"], self.currency_usd.id)
                    self.assertNotIn("foreign_currency_id", line)
                    self.assertNotIn("amount_currency", line)

    def test_mapping_rejects_incomplete_amount_configuration(self):
        cases = (
            (
                {"amount_type": "simple_value", "amount_column": False},
                "Use amount_column",
            ),
            (
                {"amount_type": "absolute_value", "debit_credit_column": False},
                "Use debit_credit_column",
            ),
            (
                {
                    "amount_type": "distinct_credit_debit",
                    "amount_debit_column": False,
                    "amount_credit_column": "Credit",
                },
                "Use amount_debit_column and amount_credit_column",
            ),
            (
                {
                    "amount_type": "distinct_credit_debit",
                    "amount_debit_column": "Debit",
                    "amount_credit_column": False,
                },
                "Use amount_debit_column and amount_credit_column",
            ),
            ({"offset_column": -1}, "Offsets cannot be negative"),
        )
        mapping = self.sample_statement_map.copy({"name": "Invalid mapping fixture"})
        for values, message in cases:
            with self.subTest(values=values):
                original = {field: mapping[field] for field in values}
                with (
                    self.assertRaisesRegex(ValidationError, message),
                    self.env.cr.savepoint(),
                ):
                    mapping.with_context(lang="en_US").write(values)
                self.assertEqual({field: mapping[field] for field in values}, original)

    def test_parse_decimal(self):
        # Define a series of test cases
        test_cases = [
            (
                "1,234.56",
                1234.56,
                self.mock_mapping_comma_dot,
            ),  # standard case with thousands separator
            (
                "1,234,567.89",
                1234567.89,
                self.mock_mapping_comma_dot,
            ),  # multiple thousands separators
            (
                "-1,234.56",
                -1234.56,
                self.mock_mapping_comma_dot,
            ),  # negative value
            (
                "$1,234.56",
                1234.56,
                self.mock_mapping_comma_dot,
            ),  # prefixed with currency symbol
            (
                "1,234.56 USD",
                1234.56,
                self.mock_mapping_comma_dot,
            ),  # suffixed with currency code
            (
                "   1,234.56   ",
                1234.56,
                self.mock_mapping_comma_dot,
            ),  # leading and trailing spaces
            (
                "not a number",
                0,
                self.mock_mapping_comma_dot,
            ),  # non-numeric input
            (" ", 0, self.mock_mapping_comma_dot),  # empty string
            ("", 0, self.mock_mapping_comma_dot),  # empty space
            ("USD", 0, self.mock_mapping_comma_dot),  # empty dolar
            ("-", 0, self.mock_mapping_comma_dot),  # sign only (empty amount)
            ("+", 0, self.mock_mapping_comma_dot),  # sign only (empty amount)
            (
                "12,34.56",
                1234.56,
                self.mock_mapping_comma_dot,
            ),  # unusual thousand separator placement
            (
                "1234,567.89",
                1234567.89,
                self.mock_mapping_comma_dot,
            ),  # missing one separator
            (
                "1234.567,89",
                1234567.89,
                self.mock_mapping_dot_comma,
            ),  # inverted separators
            (
                "123456",
                1234.56,
                self.mock_mapping_none_none,
            ),  # no separator
        ]

        for value, expected, mock_mapping in test_cases:
            with self.subTest(value=value):
                result = self.parser._parse_decimal(value, mock_mapping)
                self.assertEqual(result, expected, f"Failed for value: {value}")

    def test_parse_implied_decimals_with_short_amounts(self):
        parser = self.parser.with_context(journal_id=self.journal.id)
        mapping = self.mock_mapping_none_none
        for value, expected in (
            ("1", 0.01),
            ("-1", -0.01),
            ("+1", 0.01),
            ("-10", -0.1),
        ):
            with self.subTest(value=value):
                self.assertEqual(parser._parse_decimal(value, mapping), expected)
        for value in ("--1", "-+1", "1+2"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parser._parse_decimal(value, mapping)

    def test_parse_implied_decimals_for_whole_currency(self):
        currency = self.env.ref("base.JPY")
        currency.active = True
        self.journal.currency_id = currency
        parser = self.parser.with_context(journal_id=self.journal.id)
        for value, expected in (("123", 123), ("-123", -123), ("+123", 123)):
            with self.subTest(value=value):
                self.assertEqual(
                    parser._parse_decimal(value, self.mock_mapping_none_none), expected
                )

    def test_parse_decimal_rejects_malformed_signs_and_separators(self):
        for mapping in (self.mock_mapping_comma_dot, self.mock_mapping_dot_comma):
            for value in ("--", "++", "-+", "+-", ".", ",", "-.", "+.", "-,", "+,"):
                with self.subTest(value=value, mapping=mapping):
                    with self.assertRaises(ValueError):
                        self.parser._parse_decimal(value, mapping)

    def test_parse_decimal_rejects_separators_the_mapping_does_not_use(self):
        # Dropping the unused separator must not leave a lone sign read as zero.
        for thousands, decimal, value in (
            ("quote", "dot", "-,"),
            ("comma", "none", "+."),
        ):
            mapping = self.sample_statement_map.copy(
                {"float_thousands_sep": thousands, "float_decimal_sep": decimal}
            )
            with self.subTest(value=value, thousands=thousands, decimal=decimal):
                with self.assertRaises(ValueError):
                    self.parser._parse_decimal(value, mapping)

    def test_parse_decimal_reads_a_sign_beside_a_currency_as_empty(self):
        for value in ("$ -", " - "):
            with self.subTest(value=value):
                self.assertEqual(
                    self.parser._parse_decimal(value, self.mock_mapping_comma_dot), 0
                )

    def test_parse_sign_only_amounts_with_and_without_debit_credit_columns(self):
        data = (
            b"Date,Amount,Debit,Credit,Label\n"
            b"09/01/2026,-,,,Empty minus\n"
            b"09/02/2026,+,,,Empty plus\n"
            b"09/03/2026,-,12.50,,Debit fallback\n"
            b"09/04/2026,+,,7.25,Credit fallback\n"
        )
        for with_alternatives in (False, True):
            with self.subTest(with_alternatives=with_alternatives):
                mapping = self.sample_statement_map.copy(
                    {
                        "amount_debit_column": "Debit" if with_alternatives else False,
                        "amount_credit_column": "Credit"
                        if with_alternatives
                        else False,
                        "original_currency_column": False,
                        "original_amount_column": False,
                        "partner_name_column": False,
                        "bank_account_column": False,
                    }
                )
                lines = self.parser._parse_lines(mapping, data, "USD")
                expected = [0, 0, 12.5, -7.25] if with_alternatives else [0, 0, 0, 0]
                self.assertEqual([line["amount"] for line in lines], expected)

    def test_decimal_and_float_inputs(self):
        # Test direct Decimal and float inputs
        self.assertEqual(
            self.parser._parse_decimal(-1234.56, self.mock_mapping_comma_dot),
            -1234.56,
        )
        self.assertEqual(
            self.parser._parse_decimal(1234.56, self.mock_mapping_comma_dot),
            1234.56,
        )
        self.assertEqual(
            self.parser._parse_decimal(
                Decimal("-1234.56"), self.mock_mapping_comma_dot
            ),
            -1234.56,
        )
        self.assertEqual(
            self.parser._parse_decimal(Decimal("1234.56"), self.mock_mapping_comma_dot),
            1234.56,
        )

    @mute_logger(
        "odoo.addons.account_statement_import_sheet_file.models."
        "account_statement_import"
    )
    def test_offsets(self):
        journal = self.journal
        file_name = "fixtures/sample_statement_offsets.xlsx"
        data = self._data_file(file_name)
        wizard = self.AccountStatementImport.with_context(journal_id=journal.id).create(
            {
                "statement_filename": file_name,
                "statement_file": data,
                "sheet_mapping_id": self.sample_statement_map.id,
            }
        )
        # First try with incorrect values
        with self.assertRaises(UserError):
            wizard.with_context(
                account_statement_import_txt_xlsx_test=True
            ).import_file_button()
        self.sample_statement_map.write(
            {"offset_column": 1, "header_lines_skip_count": 3}
        )
        wizard.with_context(
            account_statement_import_txt_xlsx_test=True
        ).import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 2)
        self.assertEqual(statement.balance_start, 0.0)
        self.assertEqual(statement.balance_end_real, 1491.5)
        self.assertEqual(statement.balance_end, 1491.5)

    @mute_logger(
        "odoo.addons.account_statement_import_sheet_file.models."
        "account_statement_import"
    )
    def test_skip_empty_lines(self):
        journal = self.journal
        file_name = "fixtures/empty_lines_statement.csv"
        data = self._data_file(file_name, "utf-8")
        self.sample_statement_map.skip_empty_lines = False
        wizard = self.AccountStatementImport.with_context(journal_id=journal.id).create(
            {
                "statement_filename": file_name,
                "statement_file": data,
                "sheet_mapping_id": self.sample_statement_map.id,
            }
        )
        with self.assertRaises(UserError):
            wizard.with_context(
                account_statement_import_txt_xlsx_test=True
            ).import_file_button()
        self.sample_statement_map.skip_empty_lines = True
        wizard.with_context(
            account_statement_import_txt_xlsx_test=True
        ).import_file_button()
        statement = self.AccountBankStatement.search(self.statement_domain)
        self.assertEqual(len(statement), 1)
        self.assertEqual(len(statement.line_ids), 3)
        self.assertEqual(statement.balance_start, 0.0)
        self.assertEqual(statement.balance_end_real, 2291.5)
        self.assertEqual(statement.balance_end, 2291.5)

    def test_extension_currency_defaults_to_the_statement_when_unresolved(self):
        base = {
            "timestamp": datetime(2026, 9, 1),
            "amount": Decimal("25.00"),
            "original_amount": None,
            "original_currency": None,
        }
        for currency in (None, "ZZZ"):
            with self.subTest(currency=currency):
                row = dict(base, currency=currency)
                (transaction,) = self.parser._convert_line_to_transactions(row)
                self.assertNotIn("currency_id", transaction)
                self.assertEqual(transaction["amount"], "25.00")

    def test_xlsx_zip_bomb_single_member_rejected_before_load_workbook(self):
        stream = BytesIO()
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr(
                "xl/worksheets/sheet1.xml", b"0" * (MAX_XLSX_UNCOMPRESSED_BYTES + 1)
            )
        with (
            patch(
                "odoo.addons.account_statement_import_sheet_file.models."
                "account_statement_import_sheet_parser.load_workbook",
                side_effect=AssertionError("load_workbook must not be called"),
            ),
            self.assertRaisesRegex(UserError, "expands beyond the allowed size limit"),
        ):
            self.parser._parse_data_openpyxl(
                self.sample_statement_map, stream.getvalue()
            )

    def test_xlsx_zip_bomb_multi_member_rejected_by_stream_limit(self):
        half_plus_one = MAX_XLSX_UNCOMPRESSED_BYTES // 2 + 1
        stream = BytesIO()
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("xl/worksheets/sheet1.xml", b"0" * half_plus_one)
            archive.writestr("xl/worksheets/sheet2.xml", b"0" * half_plus_one)
        with (
            patch(
                "odoo.addons.account_statement_import_sheet_file.models."
                "account_statement_import_sheet_parser.load_workbook",
                side_effect=AssertionError("load_workbook must not be called"),
            ),
            self.assertRaisesRegex(UserError, "expands beyond the allowed size limit"),
        ):
            self.parser._parse_data_openpyxl(
                self.sample_statement_map, stream.getvalue()
            )

    def test_xlsx_zip_excessive_member_count_rejected_before_load_workbook(self):
        stream = BytesIO()
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            for index in range(MAX_XLSX_MEMBERS + 1):
                archive.writestr(f"xl/entry_{index}.xml", b"")
        with (
            patch(
                "odoo.addons.account_statement_import_sheet_file.models."
                "account_statement_import_sheet_parser.load_workbook",
                side_effect=AssertionError("load_workbook must not be called"),
            ),
            self.assertRaisesRegex(UserError, "expands beyond the allowed size limit"),
        ):
            self.parser._parse_data_openpyxl(
                self.sample_statement_map, stream.getvalue()
            )

    def test_xlsx_zip_unsupported_compression_rejected_before_load_workbook(self):
        for compression in (ZIP_BZIP2, ZIP_LZMA):
            with self.subTest(compression=compression):
                stream = BytesIO()
                with ZipFile(stream, "w", compression=compression) as archive:
                    archive.writestr("xl/worksheets/sheet1.xml", b"0" * 1024)
                with (
                    patch(
                        "odoo.addons.account_statement_import_sheet_file.models."
                        "account_statement_import_sheet_parser.load_workbook",
                        side_effect=AssertionError("load_workbook must not be called"),
                    ),
                    self.assertRaisesRegex(UserError, "unsupported compression method"),
                ):
                    self.parser._parse_data_openpyxl(
                        self.sample_statement_map, stream.getvalue()
                    )

    def test_xlsx_zip_encrypted_entry_rejected_before_load_workbook(self):
        stream = BytesIO()
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("xl/worksheets/sheet1.xml", b"data")
        raw = bytearray(stream.getvalue())
        raw[6:8] = pack("<H", 0x1)
        cd = raw.index(b"PK\x01\x02")
        raw[cd + 8 : cd + 10] = pack("<H", 0x1)
        with (
            patch(
                "odoo.addons.account_statement_import_sheet_file.models."
                "account_statement_import_sheet_parser.load_workbook",
                side_effect=AssertionError("load_workbook must not be called"),
            ),
            self.assertRaisesRegex(
                UserError, "Password-protected spreadsheets are not supported"
            ),
        ):
            self.parser._parse_data_openpyxl(self.sample_statement_map, bytes(raw))

    def test_xlsx_zip_spoofed_file_size_does_not_call_load_workbook(self):
        stream = BytesIO()
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr(
                "xl/worksheets/sheet1.xml", b"0" * (MAX_XLSX_UNCOMPRESSED_BYTES + 1)
            )
        raw = bytearray(stream.getvalue())
        raw[22:26] = pack("<I", 0)
        cd = raw.index(b"PK\x01\x02")
        raw[cd + 24 : cd + 28] = pack("<I", 0)
        with patch(
            "odoo.addons.account_statement_import_sheet_file.models."
            "account_statement_import_sheet_parser.load_workbook",
            side_effect=AssertionError("load_workbook must not be called"),
        ):
            self.assertIsNone(
                self.parser._parse_data_openpyxl(self.sample_statement_map, bytes(raw))
            )

    def test_xlsx_zip_exact_member_and_byte_boundaries(self):
        for count, expected in ((3, None), (4, "size")):
            stream = BytesIO()
            with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
                for index in range(count):
                    archive.writestr(f"xl/entry_{index}.xml", b"")
            with self.subTest(member_count=count):
                self.assertEqual(
                    _check_xlsx_zip_bounds(BytesIO(stream.getvalue()), max_members=3),
                    expected,
                )
        for size, expected in ((16, None), (17, "size")):
            stream = BytesIO()
            with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
                archive.writestr("xl/a.xml", b"0" * 8)
                archive.writestr("xl/b.xml", b"0" * (size - 8))
            with self.subTest(total_bytes=size):
                self.assertEqual(
                    _check_xlsx_zip_bounds(BytesIO(stream.getvalue()), max_bytes=16),
                    expected,
                )

    def test_non_zip_bytes_fall_through_openpyxl_to_csv_parser(self):
        data = b"Date,Amount,Label\n09/01/2026,25.00,Deposit\n"
        self.assertIsNone(
            self.parser._parse_data_openpyxl(self.sample_statement_map, data)
        )
        mapping = self.sample_statement_map.copy(
            {
                "original_currency_column": False,
                "original_amount_column": False,
                "partner_name_column": False,
                "bank_account_column": False,
            }
        )
        with patch.dict("sys.modules", {"xlrd": None, "chardet": None}):
            lines = self.parser._parse_lines(mapping, data, "USD")
        self.assertEqual([line["amount"] for line in lines], [25.0])
