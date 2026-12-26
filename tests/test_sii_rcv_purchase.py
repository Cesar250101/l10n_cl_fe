import json
import os
from contextlib import ExitStack
from datetime import date
from unittest import mock

import requests

from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.l10n_cl_fe.models.sii_rcv_client import SiiRcvClient
from odoo.addons.l10n_cl_fe.wizard.sii_rcv_purchase import format_clp

# The SII lists credit notes before the invoices they reference: the import must reorder them.
SUMMARY = [
    {"rsmnTipoDocInteger": 61, "rsmnTotDoc": 1, "rsmnMntExe": 0, "rsmnMntNeto": 10000, "rsmnMntIVA": 1900,
     "rsmnMntIVANoRec": 0, "rsmnIVAUsoComun": 0, "rsmnMntTotal": 11900},
    {"rsmnTipoDocInteger": 33, "rsmnTotDoc": 2, "rsmnMntExe": 5000, "rsmnMntNeto": 300000, "rsmnMntIVA": 57000,
     "rsmnMntIVANoRec": 0, "rsmnIVAUsoComun": 0, "rsmnMntTotal": 363500},
    {"rsmnTipoDocInteger": 34, "rsmnTotDoc": 1, "rsmnMntExe": 20000, "rsmnMntNeto": 0, "rsmnMntIVA": 0,
     "rsmnMntIVANoRec": 0, "rsmnIVAUsoComun": 0, "rsmnMntTotal": 20000},
    {"rsmnTipoDocInteger": 56, "rsmnTotDoc": 0, "rsmnMntExe": 0, "rsmnMntNeto": 0, "rsmnMntIVA": 0,
     "rsmnMntIVANoRec": 0, "rsmnIVAUsoComun": 0, "rsmnMntTotal": 0},
]


def _row(rut, dv, name, folio, fecha, exe, neto, iva, total, no_rec=0, ref_code=0, ref_folio=None):
    return {
        "detRutDoc": rut, "detDvDoc": dv, "detRznSoc": name, "detNroDoc": folio, "detFchDoc": fecha,
        "detMntExe": exe, "detMntNeto": neto, "detMntIVA": iva, "detMntIVANoRec": no_rec, "detMntTotal": total,
        "detTipoDocRef": ref_code, "detFolioDocRef": ref_folio,
    }


DETAIL = {
    33: [
        _row(76111222, "8", "Proveedor Uno SpA", 66190, "05/12/2026", 0, 100000, 19000, 119000),
        # 1.500 of another tax not broken down: the bill gets an extra untaxed line.
        _row(76333444, "9", "Proveedor Dos Ltda", 777, "10/12/2026", 5000, 200000, 38000, 244500),
    ],
    61: [_row(76111222, "8", "Proveedor Uno SpA", 12, "15/12/2026", 0, 10000, 1900, 11900,
              ref_code=33, ref_folio="66190")],
    34: [_row(96555666, "4", "Proveedor Exento", 55, "20/12/2026", 20000, 0, 0, 20000)],
}


@tagged("post_install", "-at_install")
class TestSiiRcvPurchase(AccountTestInvoicingCommon):

    @classmethod
    def setUpClass(cls, chart_template_ref="l10n_cl_chart_of_account.cl_chart_template_sii"):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.company = cls.company_data["company"]
        cls.company.document_number = "77.509.714-0"
        cls.journal = cls.company_data["default_journal_purchase"]
        doc_classes = cls.env["sii.document_class"].search([("sii_code", "in", (33, 61))])
        cls.journal.document_class_ids = [(6, 0, doc_classes.ids)]
        cls.existing_partner = cls.env["res.partner"].create({
            "name": "Proveedor Uno SpA",
            "vat": "CL761112228",
            "company_type": "company",
            "company_id": cls.company.id,
        })
        with mock.patch.object(type(cls.env["mail.mail"]), "send", lambda self, *a, **k: True):
            cls.firma = cls.env["sii.firma"].create({
                "name": "firma_test.p12",
                "state": "valid",
                "company_ids": [(6, 0, cls.company.ids)],
                "cert": "CERTDATA",
                "priv_key": "KEYDATA",
                "expire_date": date(2099, 1, 1),
            })

    def _wizard(self):
        return self.env["sii.rcv.purchase.wizard"].with_context(
            default_journal_id=self.journal.id, default_company_id=self.company.id,
        ).create({"month": "12", "year": "2026"})

    def _patched_client(self):
        stack = ExitStack()
        stack.enter_context(mock.patch.object(SiiRcvClient, "login", return_value=None))
        stack.enter_context(mock.patch.object(SiiRcvClient, "get_summary", return_value=SUMMARY))
        stack.enter_context(mock.patch.object(
            SiiRcvClient, "get_purchase_detail", side_effect=lambda period, code: DETAIL.get(int(code), [])))
        return stack

    def _move(self, code, folio):
        return self.env["account.move"].search([
            ("company_id", "=", self.company.id),
            ("document_class_id.sii_code", "=", code),
            ("sii_document_number", "=", folio),
        ])

    def test_import_creates_missing_draft_bills(self):
        wizard = self._wizard()
        partners_before = self.env["res.partner"].search_count([])
        with self._patched_client():
            wizard.action_import()
        self.assertEqual(len(wizard.line_ids), 4)
        self.assertEqual(sorted(wizard.line_ids.mapped("state")), ["created", "created", "created", "error"])

        bill = self._move(33, 66190)
        self.assertEqual(len(bill), 1)
        self.assertEqual(bill.move_type, "in_invoice")
        self.assertEqual(bill.state, "draft")
        self.assertEqual(bill.journal_id, self.journal)
        self.assertEqual(bill.partner_id, self.existing_partner)
        self.assertEqual(bill.invoice_date, date(2026, 12, 5))
        self.assertAlmostEqual(bill.amount_untaxed, 100000)
        self.assertAlmostEqual(bill.amount_tax, 19000)
        self.assertAlmostEqual(bill.amount_total, 119000)

        other = self._move(33, 777)
        self.assertAlmostEqual(other.amount_total, 244500)
        self.assertEqual(other.partner_id.vat, "CL763334449")
        self.assertEqual(other.partner_id.document_number, "76.333.444-9")
        self.assertEqual(other.partner_id.company_id, self.company)
        self.assertEqual(self.env["res.partner"].search_count([]), partners_before + 1)

        refund = self._move(61, 12)
        self.assertEqual(refund.move_type, "in_refund")
        self.assertAlmostEqual(refund.amount_total, 11900)

        error = wizard.line_ids.filtered(lambda l: l.state == "error")
        self.assertEqual(error.doc_type_code, 34)
        self.assertFalse(error.move_id)
        self.assertIn("no admite", error.message)
        self.assertFalse(self._move(34, 55))

    def test_second_import_creates_nothing(self):
        with self._patched_client():
            self._wizard().action_import()
            moves_before = self.env["account.move"].search_count([("company_id", "=", self.company.id)])
            wizard = self._wizard()
            wizard.action_import()
        self.assertEqual(
            self.env["account.move"].search_count([("company_id", "=", self.company.id)]), moves_before)
        self.assertEqual(sorted(wizard.line_ids.mapped("state")), ["error", "existing", "existing", "existing"])
        self.assertEqual(wizard.line_ids.filtered(lambda l: l.folio == 66190).move_id, self._move(33, 66190))

    def test_summary_compares_rcv_with_book(self):
        with self._patched_client():
            self._wizard().action_import()
            # Book counts only posted documents: post the imported bills directly in the database.
            moves = self._move(33, 66190) | self._move(33, 777) | self._move(61, 12)
            self.env.flush_all()
            self.env.cr.execute("UPDATE account_move SET state = 'posted' WHERE id IN %s", [tuple(moves.ids)])
            self.env.invalidate_all()
            wizard = self._wizard()
            wizard.action_summary()
        lines = {l.doc_type_code: l for l in wizard.summary_line_ids}
        self.assertEqual(set(lines), {33, 61, 34})
        self.assertEqual((lines[33].rcv_count, lines[33].book_count, lines[33].diff_count), (2, 2, 0))
        self.assertAlmostEqual(lines[33].rcv_total, 363500)
        self.assertAlmostEqual(lines[33].book_total, 363500)
        self.assertAlmostEqual(lines[33].diff_total, 0)
        self.assertAlmostEqual(lines[61].book_total, -11900)
        self.assertAlmostEqual(lines[61].diff_total, 0)
        self.assertEqual((lines[34].rcv_count, lines[34].book_count, lines[34].diff_count), (1, 0, 1))
        self.assertAlmostEqual(lines[34].diff_total, 20000)
        self.assertTrue(wizard.book_source)

    def test_credit_note_gets_reference_to_original_invoice(self):
        with self._patched_client():
            wizard = self._wizard()
            wizard.action_import()
        invoice, refund = self._move(33, 66190), self._move(61, 12)
        self.assertEqual(len(refund.referencias), 1)
        reference = refund.referencias
        self.assertEqual(reference.origen, "66190")
        self.assertEqual(reference.sii_referencia_TpoDocRef.sii_code, 33)
        self.assertFalse(reference.sii_referencia_CodRef)
        self.assertEqual(reference.fecha_documento, invoice.invoice_date)
        # The invoice comes later in the SII summary but is imported first.
        self.assertEqual(refund.reversed_entry_id, invoice)
        self.assertEqual(refund.state, "draft")
        self.assertFalse(invoice.referencias)
        self.assertEqual(wizard.line_ids[0].state, "error")

    def test_reimport_backfills_missing_reference(self):
        with self._patched_client():
            self._wizard().action_import()
            refund = self._move(61, 12)
            refund.write({"referencias": [(5, 0, 0)], "reversed_entry_id": False})
            wizard = self._wizard()
            wizard.action_import()
        line = wizard.line_ids.filtered(lambda l: l.doc_type_code == 61)
        self.assertEqual(line.state, "updated")
        self.assertEqual(wizard.updated_count, 1)
        self.assertEqual(refund.referencias.origen, "66190")
        self.assertEqual(refund.reversed_entry_id, self._move(33, 66190))
        self.assertIn("Referencias agregadas", wizard.import_html)

    def test_credit_note_without_original_uses_own_date(self):
        detail = {**DETAIL, 33: [], 61: [_row(76111222, "8", "Proveedor Uno SpA", 13, "16/12/2026", 0, 100, 19, 119,
                                              ref_code=33, ref_folio="999")]}
        with self._patched_client(), mock.patch.object(
                SiiRcvClient, "get_purchase_detail", side_effect=lambda period, code: detail.get(int(code), [])):
            self._wizard().action_import()
        refund = self._move(61, 13)
        self.assertEqual(refund.referencias.origen, "999")
        self.assertEqual(refund.referencias.fecha_documento, date(2026, 12, 16))
        self.assertFalse(refund.reversed_entry_id)

    def test_summary_html(self):
        with self._patched_client():
            wizard = self._wizard()
            wizard.action_summary()
        html = str(wizard.summary_html)
        self.assertIn("Con diferencias", html)
        self.assertIn("33 · ", html)
        self.assertIn("$ 363.500", html)
        self.assertIn("-$ 11.900", html)
        # Imported bills are drafts: the note tells how many the book does not count yet.
        self.assertEqual(wizard.draft_count, 0)
        with self._patched_client():
            self._wizard().action_import()
            wizard.action_summary()
        self.assertEqual(wizard.draft_count, 3)
        self.assertIn("en borrador", str(wizard.summary_html))
        self.assertEqual(len(self.env["account.move"].search(wizard.action_open_drafts()["domain"])), 3)

    def test_format_clp(self):
        self.assertEqual(format_clp(53885168), "$ 53.885.168")
        self.assertEqual(format_clp(-495749.4), "-$ 495.749")
        self.assertEqual(format_clp(0), "$ 0")

    def test_import_without_valid_signature_fails(self):
        self.firma.active = False
        with self._patched_client(), self.assertRaises(UserError):
            self._wizard().action_import()

    def test_journal_buttons_open_wizard(self):
        action = self.journal.action_open_sii_rcv_import()
        self.assertEqual(action["res_model"], "sii.rcv.purchase.wizard")
        self.assertEqual(action["context"]["default_journal_id"], self.journal.id)
        self.assertEqual(action["context"]["default_company_id"], self.company.id)
        self.assertEqual(action["context"]["dialog_size"], "extra-large")
        self.assertEqual(action["views"], [(self.env.ref("l10n_cl_fe.view_sii_rcv_purchase_wizard_form").id, "form")])
        summary = self.journal.action_open_sii_rcv_summary()
        self.assertEqual(summary["context"]["default_mode"], "summary")
        self.assertEqual(summary["context"]["dialog_size"], "extra-large")
        self.assertEqual(
            summary["views"], [(self.env.ref("l10n_cl_fe.view_sii_rcv_purchase_summary_form").id, "form")])
        wizard = self.env["sii.rcv.purchase.wizard"].with_context(summary["context"]).create({})
        self.assertEqual(wizard.mode, "summary")
        self.assertEqual(wizard.journal_id, self.journal)
        # Year is a selection so the form shows "2026", not the grouped integer "2.026".
        self.assertEqual(wizard._fields["year"].type, "selection")
        self.assertIn(("2026", "2026"), wizard._fields["year"]._description_selection(self.env))

    def test_client_login_detail_and_cleanup(self):
        detail = {"data": [_row(76111222, "8", "Comercial Peñalolén", 1, "01/12/2026", 0, 100, 19, 119)],
                  "respEstado": {"codRespuesta": 0}}
        calls = []

        def fake_post(session, url, **kwargs):
            calls.append((url, kwargs))
            if "CAutInicio" in url:
                session.cookies.set("TOKEN", "TKN123")
                return mock.Mock(status_code=200, content=b"ok")
            # SII answers latin-1 bytes: the client must fall back from utf-8.
            return mock.Mock(status_code=200, content=json.dumps(detail, ensure_ascii=False).encode("latin-1"))

        with mock.patch.object(requests.Session, "post", autospec=True, side_effect=fake_post), \
                mock.patch.object(requests.Session, "get", autospec=True) as logout:
            with SiiRcvClient(self.firma, self.company) as client:
                tmp_dir = client.tmp_dir
                self.assertTrue(os.path.isdir(tmp_dir))
                rows = client.get_purchase_detail("202612", 33)
        self.assertFalse(os.path.exists(tmp_dir))
        # SII caps open sessions per user: every login must be closed.
        self.assertEqual(logout.call_count, 1)
        self.assertIn("autTermino", logout.call_args.args[1])
        self.assertEqual(rows[0]["detRznSoc"], "Comercial Peñalolén")
        self.assertIn("cert", calls[0][1])
        payload = json.loads(calls[1][1]["data"])
        self.assertEqual(payload["metaData"]["conversationId"], "TKN123")
        self.assertEqual(payload["data"]["rutEmisor"], "77509714")
        self.assertEqual(payload["data"]["dvEmisor"], "0")
        self.assertEqual(payload["data"]["ptributario"], "202612")
        self.assertEqual(payload["data"]["codTipoDoc"], 33)

    def test_client_without_token_raises_and_cleans(self):
        holder = {}

        def fake_post(session, url, **kwargs):
            holder["cert"] = kwargs.get("cert")
            return mock.Mock(status_code=200, content=b"login page")

        with mock.patch.object(requests.Session, "post", autospec=True, side_effect=fake_post):
            with self.assertRaises(UserError):
                with SiiRcvClient(self.firma, self.company):
                    pass
        self.assertFalse(os.path.exists(holder["cert"][0]))
        self.assertFalse(os.path.exists(holder["cert"][1]))

    def test_client_login_reports_the_sii_message(self):
        page = ("<script type='text/javascript'> alert('Usted ha superado el m\u00e1ximo de sesiones "
                "autenticadas.\\n\\nC\u00f3digo 01.01.215.500.720.27.'); location.replace('x'); </script>")
        answer = mock.Mock(status_code=200, content=page.encode("latin-1"))
        with mock.patch.object(requests.Session, "post", return_value=answer):
            with self.assertRaisesRegex(UserError, "m.ximo de sesiones"):
                with SiiRcvClient(self.firma, self.company):
                    pass

    def test_cron_imports_and_stores_difference_on_journal(self):
        with self._patched_client():
            self.env["account.journal"]._cron_sii_rcv_sync()
        self.assertTrue(self._move(33, 66190), "the cron must import the SII documents")
        # Imported bills are drafts, so the book is empty: every document type with RCV documents differs.
        self.assertEqual(self.journal.sii_rcv_diff_types, 3)
        self.assertAlmostEqual(self.journal.sii_rcv_diff_amount, 11900 + 363500 + 20000)
        self.assertFalse(self.journal.sii_rcv_error)
        self.assertTrue(self.journal.sii_rcv_checked_at)
        data = self.journal._get_journal_dashboard_data_batched()[self.journal.id]
        self.assertEqual(data["sii_rcv_diff_types"], 3)
        self.assertIn("395.400", data["sii_rcv_diff_amount"].replace(",", "."))

    def test_cron_matching_book_shows_no_difference(self):
        with self._patched_client(), mock.patch.object(
                type(self.env["sii.rcv.purchase.wizard"]), "_book_summary",
                lambda wizard, period: ({
                    33: {"book_count": 2, "book_untaxed": 0, "book_tax": 0, "book_total": 363500},
                    61: {"book_count": 1, "book_untaxed": 0, "book_tax": 0, "book_total": -11900},
                    34: {"book_count": 1, "book_untaxed": 0, "book_tax": 0, "book_total": 20000},
                }, "test")):
            self.env["account.journal"]._cron_sii_rcv_sync()
        self.assertEqual(self.journal.sii_rcv_diff_types, 0)
        self.assertAlmostEqual(self.journal.sii_rcv_diff_amount, 0)

    def test_cron_records_sii_error_on_journal(self):
        with self._patched_client(), mock.patch.object(
                SiiRcvClient, "get_summary", side_effect=UserError("SII fuera de servicio")):
            self.env["account.journal"]._cron_sii_rcv_sync()
        self.assertIn("SII fuera de servicio", self.journal.sii_rcv_error)
        data = self.journal._get_journal_dashboard_data_batched()[self.journal.id]
        self.assertTrue(data["sii_rcv_error"])

    def test_cron_skips_company_without_signature(self):
        self.firma.state = "expired"
        with self._patched_client():
            self.env["account.journal"]._cron_sii_rcv_sync()
        self.assertFalse(self.journal.sii_rcv_checked_at)
        self.assertFalse(self._move(33, 66190))

    # -- book period (simple_api_base_service / l10n_cl_libros_contables) ------
    def _require_book_period(self):
        if "simple_api_base_service.periodolibro" not in self.env \
                or "periodo_libro" not in self.env["account.move"]._fields:
            self.skipTest("simple_api_base_service / simple_api_rcv not installed")
        if "l10n_cl.purchase.book.wizard" not in self.env:
            self.skipTest("l10n_cl_libros_contables not installed")
        Period = self.env["simple_api_base_service.periodolibro"].sudo().with_context(active_test=False)
        # Start from a known state: no period 202612 at all.
        Period.search([("name", "=", "202612")]).write({"name": "X202612"})
        return Period

    def test_import_assigns_book_period_of_another_company(self):
        Period = self._require_book_period()
        # Book periods are usually created once, in the main company, and shared by every company.
        period = Period.create({"name": "202612", "company_id": self.env.ref("base.main_company").id})
        with self._patched_client():
            self._wizard().action_import()
        for code, folio in ((33, 66190), (33, 777), (61, 12)):
            self.assertEqual(self._move(code, folio).periodo_libro, period)

    def test_import_prefers_book_period_of_own_company(self):
        Period = self._require_book_period()
        Period.create({"name": "202612", "company_id": self.env.ref("base.main_company").id})
        own = Period.create({"name": "202612", "company_id": self.company.id})
        with self._patched_client():
            self._wizard().action_import()
        self.assertEqual(self._move(33, 66190).periodo_libro, own)

    def test_import_creates_missing_book_period(self):
        Period = self._require_book_period()
        with self._patched_client():
            self._wizard().action_import()
        period = Period.search([("name", "=", "202612")])
        self.assertEqual(len(period), 1)
        self.assertFalse(period.company_id, "a period created by the import is shared by every company")
        self.assertEqual(self._move(33, 66190).periodo_libro, period)

    def test_import_assigns_period_to_existing_bill_without_one(self):
        Period = self._require_book_period()
        with self._patched_client():
            self._wizard().action_import()
            bill, refund = self._move(33, 66190), self._move(61, 12)
            november = Period.create({"name": "202611"})
            bill.periodo_libro = False
            refund.periodo_libro = november
            self._wizard().action_import()
        december = Period.search([("name", "=", "202612")])
        self.assertEqual(bill.periodo_libro, december)
        self.assertEqual(refund.periodo_libro, november, "an assigned book period is never overwritten")

    def test_summary_compares_by_book_period_not_invoice_date(self):
        Period = self._require_book_period()
        Period.create({"name": "202612", "company_id": self.env.ref("base.main_company").id})
        with self._patched_client():
            self._wizard().action_import()
            moves = self._move(33, 66190) | self._move(33, 777) | self._move(61, 12)
            # A November invoice received in December: RCV period 202612, invoice date in November.
            self._move(33, 777).invoice_date = date(2026, 11, 30)
            self.env.flush_all()
            self.env.cr.execute("UPDATE account_move SET state = 'posted' WHERE id IN %s", [tuple(moves.ids)])
            self.env.invalidate_all()
            wizard = self._wizard()
            wizard.action_summary()
        lines = {l.doc_type_code: l for l in wizard.summary_line_ids}
        self.assertIn("Libro de Compras", wizard.book_source)
        self.assertEqual((lines[33].rcv_count, lines[33].book_count, lines[33].diff_count), (2, 2, 0))
        self.assertAlmostEqual(lines[33].diff_total, 0)
        self.assertAlmostEqual(lines[61].diff_total, 0)
