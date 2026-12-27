from datetime import date
from unittest import mock

import requests

from odoo import sql_db
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.l10n_cl_fe.tests.common_folio import FolioCommon

COMPANY_RUT = "77777777-7"
SUPPLIER_RUT = "76543210-3"
SUPPLIER_NAME = "Proveedor Reemplazo SpA"

DETAIL_TEMPLATE = (
    "<Detalle><NroLinDet>{nro}</NroLinDet><NmbItem>{name}</NmbItem><QtyItem>{qty}</QtyItem>"
    "<PrcItem>{price}</PrcItem><MontoItem>{amount}</MontoItem></Detalle>"
)

DTE_TEMPLATE = (
    '<DTE version="1.0"><Documento ID="T33F{folio}">'
    "<Encabezado>"
    "<IdDoc><TipoDTE>33</TipoDTE><Folio>{folio}</Folio><FchEmis>2026-12-05</FchEmis></IdDoc>"
    "<Emisor><RUTEmisor>{supplier_rut}</RUTEmisor><RznSoc>{supplier_name}</RznSoc>"
    "<GiroEmis>Comercio</GiroEmis><DirOrigen>Calle 1</DirOrigen><CmnaOrigen>Santiago</CmnaOrigen></Emisor>"
    "<Receptor><RUTRecep>{company_rut}</RUTRecep><RznSocRecep>Empresa Prueba</RznSocRecep></Receptor>"
    "<Totales><MntNeto>{net}</MntNeto><TasaIVA>19</TasaIVA><IVA>{iva}</IVA><MntTotal>{total}</MntTotal></Totales>"
    "</Encabezado>"
    "{details}"
    "</Documento></DTE>"
)


def _no_commit(self):
    """Replacement for Cursor.commit: tests never write to the database for real."""
    return None


def _no_network(*args, **kwargs):
    raise AssertionError("Network access is not allowed in TestAcceptReplace")


@tagged("-at_install", "post_install")
class TestAcceptReplace(FolioCommon):
    """Accepting a supplier DTE whose folio already exists as a bill (for example an RCV import)."""

    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        # Safeguard: no code reached by these tests may commit (in_test_mode() is False here).
        cls._start_class_patch(mock.patch.object(sql_db.Cursor, "commit", _no_commit))
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls._start_class_patch(mock.patch.object(requests.sessions.Session, "request", _no_network))
        document_model = type(cls.env["mail.message.dte.document"])
        cls._start_class_patch(mock.patch.object(document_model, "get_dte_claim", lambda self: None))
        cls._start_class_patch(mock.patch.object(type(cls.env["sii.dte.validar.wizard"]), "confirm", lambda self: None))
        try:
            from facturacion_electronica import facturacion_electronica as fe

            cls._start_class_patch(mock.patch.object(fe, "ingreso_reclamo_documento", _no_network))
            cls._start_class_patch(mock.patch.object(fe, "consulta_reclamo_documento", _no_network))
        except ImportError:
            pass

        cls.company = cls.company_data["company"]
        cls.company.partner_id.write({"vat": "CL777777777", "document_number": "77.777.777-7"})
        cls.doc_class = cls.env["sii.document_class"].search([("sii_code", "=", 33)], limit=1)
        cls.purchase_journal = cls.company_data["default_journal_purchase"]
        cls.purchase_journal.document_class_ids = [(6, 0, cls.doc_class.ids)]
        cls.iva = cls.env["account.tax"].search(
            [
                ("company_id", "=", cls.company.id),
                ("type_tax_use", "=", "purchase"),
                ("amount_type", "=", "percent"),
                ("amount", "=", 19),
            ],
            limit=1,
        )
        cls.supplier = cls.env["res.partner"].create(
            {
                "name": SUPPLIER_NAME,
                "vat": "CL765432103",
                "document_number": "76.543.210-3",
                "company_type": "company",
                "company_id": cls.company.id,
            }
        )
        cls.product_1 = cls.env["product.product"].create({"name": "Producto XML Uno", "type": "consu"})
        cls.product_2 = cls.env["product.product"].create({"name": "Producto XML Dos", "type": "consu"})
        cls.dte = cls.env["mail.message.dte"].create({"name": "envio_prueba.xml", "company_id": cls.company.id})

    @classmethod
    def _start_class_patch(cls, patcher):
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    # ------------------------------------------------------------------ fixtures

    def _make_rcv_bill(self, folio, total=11900, company=None, partner=None):
        """Bill shaped like the RCV import (wizard/sii_rcv_purchase.py): lines without product."""
        company = company or self.company
        journal = (
            self.purchase_journal
            if company == self.company
            else self.env["account.journal"].search(
                [("company_id", "=", company.id), ("type", "=", "purchase")], limit=1
            )
        )
        net = round(total / 1.19)
        label = "Registro de Compras SII 33 N° %s" % folio
        return (
            self.env["account.move"]
            .with_company(company)
            .create(
                {
                    "move_type": "in_invoice",
                    "journal_id": journal.id,
                    "company_id": company.id,
                    "partner_id": (partner or self.supplier).id,
                    "invoice_date": date(2026, 12, 5),
                    "date": date(2026, 12, 5),
                    "document_class_id": self.doc_class.id,
                    "sii_document_number": folio,
                    "invoice_line_ids": [
                        (
                            0,
                            0,
                            {
                                "name": label,
                                "quantity": 1,
                                "price_unit": net,
                                "account_id": journal.default_account_id.id,
                                "tax_ids": [(6, 0, self.iva.ids if company == self.company else [])],
                            },
                        )
                    ],
                }
            )
        )

    def _make_received_document(self, folio, lines=None, purchase_lines=None, supplier_rut=SUPPLIER_RUT):
        """Received document with an inline DTE XML: two product lines, net 10000, total 11900."""
        lines = lines or [
            (self.product_1, 2, 3000, 6000),
            (self.product_2, 1, 4000, 4000),
        ]
        purchase_lines = purchase_lines or [False] * len(lines)
        net = sum(line[3] for line in lines)
        iva = round(net * 0.19)
        details = "".join(
            DETAIL_TEMPLATE.format(nro=i, name=product.name, qty=qty, price=price, amount=amount)
            for i, (product, qty, price, amount) in enumerate(lines, start=1)
        )
        xml = DTE_TEMPLATE.format(
            folio=folio,
            supplier_rut=supplier_rut,
            supplier_name=SUPPLIER_NAME,
            company_rut=COMPANY_RUT,
            net=net,
            iva=iva,
            total=net + iva,
            details=details,
        )
        return (
            self.env["mail.message.dte.document"]
            .with_context(no_map_po_lines=True)
            .create(
                {
                    "dte_id": self.dte.id,
                    "company_id": self.company.id,
                    "document_class_id": self.doc_class.id,
                    "number": str(folio),
                    "new_partner": "%s %s" % (supplier_rut, SUPPLIER_NAME),
                    "partner_id": self.supplier.id,
                    "date": date(2026, 12, 5),
                    "amount": net + iva,
                    "xml": xml,
                    "invoice_line_ids": [
                        (
                            0,
                            0,
                            {
                                "sequence": i,
                                "name": product.name,
                                "product_id": product.id,
                                "quantity": qty,
                                "price_unit": price,
                                "price_subtotal": amount,
                                "purchase_line_id": purchase_line.id if purchase_line else False,
                            },
                        )
                        for i, ((product, qty, price, amount), purchase_line) in enumerate(
                            zip(lines, purchase_lines, strict=True), start=1
                        )
                    ],
                }
            )
        )

    def _make_purchase_line(self, product):
        order = (
            self.env["purchase.order"]
            .with_company(self.company)
            .create(
                {
                    "partner_id": self.supplier.id,
                    "company_id": self.company.id,
                    "order_line": [(0, 0, {"product_id": product.id, "product_qty": 1, "price_unit": 1000})],
                }
            )
        )
        return order.order_line

    def _product_lines(self, bill):
        return bill.invoice_line_ids.filtered(lambda line: line.display_type == "product")

    # ------------------------------------------------------------------ T004 _find_existing_bill

    def test_find_existing_bill_matches_company_rut_class_and_folio(self):
        bill = self._make_rcv_bill(5001)
        document = self._make_received_document(5001)
        self.assertEqual(document._find_existing_bill(), bill)

    def test_find_existing_bill_matches_zero_padded_rut(self):
        # A 7-digit RUT is stored zero padded on the partner ("CL098765433") but comes unpadded in the XML.
        padded = self.env["res.partner"].create(
            {
                "name": "Proveedor Siete Digitos",
                "vat": "CL098765433",
                "company_type": "company",
                "company_id": self.company.id,
            }
        )
        bill = self._make_rcv_bill(5002, partner=padded)
        document = self._make_received_document(5002, supplier_rut="9876543-3")
        self.assertEqual(document._find_existing_bill(), bill)

    def test_find_existing_bill_ignores_other_company_cancelled_and_sales(self):
        other_company = self.company_data_2["company"]
        other_partner = self.supplier.with_company(other_company).copy({"company_id": other_company.id})
        self._make_rcv_bill(5003, company=other_company, partner=other_partner)
        cancelled = self._make_rcv_bill(5003)
        cancelled.button_cancel()
        sale = self.env["account.move"].create(
            {
                "move_type": "out_invoice",
                "partner_id": self.supplier.id,
                "invoice_line_ids": [(0, 0, {"name": "Venta", "quantity": 1, "price_unit": 100})],
            }
        )
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE account_move SET sii_document_number = %s, document_class_id = %s WHERE id = %s",
            (5003, self.doc_class.id, sale.id),
        )
        self.env.invalidate_all()
        document = self._make_received_document(5003)
        self.assertFalse(document._find_existing_bill())

    # ------------------------------------------------------------------ T005 _classify_acceptance

    def test_classify_create_without_bill(self):
        document = self._make_received_document(5101)
        outcome, bill, _reason = document._classify_acceptance()
        self.assertEqual(outcome, "create")
        self.assertFalse(bill)

    def test_classify_link_only_when_bill_has_products(self):
        bill = self._make_rcv_bill(5102)
        bill.invoice_line_ids[0].product_id = self.product_1
        document = self._make_received_document(5102)
        outcome, found, _reason = document._classify_acceptance()
        self.assertEqual(outcome, "link_only")
        self.assertEqual(found, bill)

    def test_classify_replace_rcv_bill_without_payments(self):
        bill = self._make_rcv_bill(5103)
        document = self._make_received_document(5103)
        outcome, found, reason = document._classify_acceptance()
        self.assertEqual(outcome, "replace")
        self.assertEqual(found, bill)
        self.assertTrue(reason)

    def _pay(self, bill, amount=None):
        bill.action_post()
        self.env["account.payment.register"].with_context(
            active_model="account.move",
            active_ids=bill.ids,
        ).create({"amount": amount or bill.amount_total})._create_payments()

    def test_classify_replace_paid_when_totals_equal(self):
        bill = self._make_rcv_bill(5104)
        self._pay(bill)
        document = self._make_received_document(5104)
        outcome, found, _reason = document._classify_acceptance()
        self.assertEqual(outcome, "replace_paid")
        self.assertEqual(found, bill)

    def test_classify_blocked_totals_when_paid_and_totals_differ(self):
        bill = self._make_rcv_bill(5105, total=23800)
        self._pay(bill)
        document = self._make_received_document(5105)
        outcome, found, reason = document._classify_acceptance()
        self.assertEqual(outcome, "blocked_totals")
        self.assertEqual(found, bill)
        self.assertTrue(reason)

    def test_classify_blocked_multiple(self):
        first = self._make_rcv_bill(5106)
        second = self._make_rcv_bill(5106)
        document = self._make_received_document(5106)
        outcome, found, reason = document._classify_acceptance()
        self.assertEqual(outcome, "blocked_multiple")
        self.assertEqual(found, first | second)
        self.assertIn(first.display_name, reason)
        self.assertIn(second.display_name, reason)

    def test_classify_skip_when_not_draft(self):
        self._make_rcv_bill(5107)
        document = self._make_received_document(5107)
        document.state = "accepted"
        outcome, _bill, _reason = document._classify_acceptance()
        self.assertEqual(outcome, "skip")

    def test_book_warning_for_submitted_purchase_book(self):
        bill = self._make_rcv_bill(5108)
        self.env["account.move.book"].create(
            {
                "name": "Libro prueba",
                "company_id": self.company.id,
                "periodo_tributario": "2026-12",
                "tipo_operacion": "COMPRA",
                "move_ids": [(6, 0, bill.ids)],
            }
        ).write({"state": "Enviado"})
        document = self._make_received_document(5108)
        warnings = document._bill_warnings(bill)
        self.assertIn("2026-12", warnings["book_warning"])
        self.assertFalse(warnings["po_warning"])

    def test_book_warning_ignores_draft_book(self):
        bill = self._make_rcv_bill(5109)
        self.env["account.move.book"].create(
            {
                "name": "Libro borrador",
                "company_id": self.company.id,
                "periodo_tributario": "2026-12",
                "tipo_operacion": "COMPRA",
                "move_ids": [(6, 0, bill.ids)],
            }
        )
        document = self._make_received_document(5109)
        self.assertFalse(document._bill_warnings(bill)["book_warning"])

    def test_po_warning_when_bill_purchase_lines_are_lost(self):
        bill_po_line = self._make_purchase_line(self.product_1)
        bill = self._make_rcv_bill(5110)
        bill.invoice_line_ids[0].purchase_line_id = bill_po_line
        document = self._make_received_document(5110)
        self.assertTrue(document._bill_warnings(bill)["po_warning"])

    # ------------------------------------------------------------------ T009 / T011 _replace_bill_from_xml

    def test_replace_rewrites_same_bill_from_xml(self):
        po_line = self._make_purchase_line(self.product_1)
        bill = self._make_rcv_bill(5201)
        identity = (bill.id, bill.partner_id, bill.journal_id, bill.name)
        document = self._make_received_document(5201, purchase_lines=[po_line, False])

        result = document._replace_bill_from_xml(bill, "draft", "manual")

        self.assertEqual(result, bill)
        self.assertEqual((bill.id, bill.partner_id, bill.journal_id, bill.name), identity)
        self.assertEqual(bill.state, "draft")
        lines = self._product_lines(bill)
        self.assertEqual(lines.mapped("product_id"), self.product_1 | self.product_2)
        self.assertFalse(lines.filtered(lambda line: not line.product_id))
        self.assertAlmostEqual(bill.amount_total, 11900)
        self.assertEqual(lines.filtered(lambda line: line.product_id == self.product_1).purchase_line_id, po_line)
        note = bill.message_ids.filtered(lambda m: "reemplaz" in (m.body or "").lower())[:1]
        self.assertTrue(note, "the replacement must leave a chatter note on the bill")
        self.assertIn("11.900", note.body.replace(",", "."))
        self.assertIn("manual", note.body.lower())
        self.assertIn(self.env.user.name, note.body)

    def test_replace_error_leaves_bill_unchanged(self):
        bill = self._make_rcv_bill(5202)
        before = (bill.amount_total, self._product_lines(bill).mapped("name"))
        document = self._make_received_document(5202)
        wizard_model = type(self.env["sii.dte.upload_xml.wizard"])
        with mock.patch.object(wizard_model, "_ajustar_redondeo_total", side_effect=UserError("forzado")):
            with self.assertRaises(UserError):
                document._replace_bill_from_xml(bill, "draft", "manual")
        self.assertEqual((bill.amount_total, self._product_lines(bill).mapped("name")), before)
        self.assertFalse(self._product_lines(bill).mapped("product_id"))

    # ------------------------------------------------------------------ T012 dialog

    def _open_wizard(self, documents):
        action = documents.action_open_accept_wizard()
        self.assertEqual(action["res_model"], "mail.message.dte.accept.wizard")
        return self.env["mail.message.dte.accept.wizard"].browse(action["res_id"])

    def test_wizard_has_one_line_per_document(self):
        self._make_rcv_bill(5301)
        documents = self._make_received_document(5301) | self._make_received_document(5302)
        wizard = self._open_wizard(documents)
        self.assertEqual(wizard.line_ids.mapped("document_id"), documents)
        self.assertEqual(wizard.post_choice, "draft")
        self.assertTrue(wizard.has_replacements)
        self.assertEqual(sorted(wizard.line_ids.mapped("outcome")), ["create", "replace"])

    def test_wizard_warning_columns_flags(self):
        self._make_rcv_bill(5304)
        wizard = self._open_wizard(self._make_received_document(5304))
        self.assertFalse(wizard.has_book_warnings)
        self.assertFalse(wizard.has_po_warnings)

        bill = self._make_rcv_bill(5305)
        bill.invoice_line_ids[0].purchase_line_id = self._make_purchase_line(self.product_1)
        wizard = self._open_wizard(self._make_received_document(5305))
        self.assertFalse(wizard.has_book_warnings)
        self.assertTrue(wizard.has_po_warnings)

    def test_wizard_confirm_replace_links_and_accepts(self):
        bill = self._make_rcv_bill(5303)
        document = self._make_received_document(5303)
        wizard = self._open_wizard(document)
        action = wizard.action_confirm()
        self.assertEqual(document.move_id, bill)
        self.assertEqual(document.state, "accepted")
        self.assertEqual(self._product_lines(bill).mapped("product_id"), self.product_1 | self.product_2)
        self.assertIn(bill.id, action["domain"][0][2])

    def test_wizard_confirm_link_only_keeps_bill(self):
        bill = self._make_rcv_bill(5304)
        bill.invoice_line_ids[0].product_id = self.product_1
        before = (bill.amount_total, self._product_lines(bill).ids)
        document = self._make_received_document(5304)
        self._open_wizard(document).action_confirm()
        self.assertEqual(document.move_id, bill)
        self.assertEqual(document.state, "accepted")
        self.assertEqual((bill.amount_total, self._product_lines(bill).ids), before)

    def test_wizard_blocked_multiple_is_skipped_with_chatter_reason(self):
        self._make_rcv_bill(5305)
        self._make_rcv_bill(5305)
        blocked = self._make_received_document(5305)
        other_bill = self._make_rcv_bill(5306)
        replace = self._make_received_document(5306)
        self._open_wizard(blocked | replace).action_confirm()
        self.assertEqual(blocked.state, "draft")
        self.assertFalse(blocked.move_id)
        self.assertTrue(blocked.message_ids.filtered(lambda m: "No se aceptó" in (m.body or "")))
        self.assertEqual(replace.move_id, other_bill)

    def test_wizard_refuses_when_nothing_can_be_accepted(self):
        self._make_rcv_bill(5307)
        self._make_rcv_bill(5307)
        document = self._make_received_document(5307)
        with self.assertRaises(UserError):
            self._open_wizard(document).action_confirm()

    def test_wizard_discard_changes_nothing(self):
        bill = self._make_rcv_bill(5308)
        before = (bill.amount_total, self._product_lines(bill).ids, bill.state)
        document = self._make_received_document(5308)
        self._open_wizard(document)
        self.assertEqual((bill.amount_total, self._product_lines(bill).ids, bill.state), before)
        self.assertEqual(document.state, "draft")

    @mute_logger("odoo.addons.l10n_cl_fe.wizard.upload_xml")
    def test_wizard_mixed_batch_replace_and_create(self):
        bill = self._make_rcv_bill(5309)
        replace = self._make_received_document(5309)
        create = self._make_received_document(5310)
        self._open_wizard(replace | create).action_confirm()
        self.assertEqual(replace.move_id, bill)
        self.assertEqual(replace.state, "accepted")
        self.assertTrue(create.move_id, "the create line must be processed after the replacements")
        self.assertNotEqual(create.move_id, bill)
        self.assertEqual(self._product_lines(create.move_id).mapped("product_id"), self.product_1 | self.product_2)

    def test_masive_accept_opens_the_dialog(self):
        documents = self._make_received_document(5311)
        action = self.env["sii.dte.masive.accept.wizard"].with_context(active_ids=documents.ids).create({}).confirm()
        self.assertEqual(action["res_model"], "mail.message.dte.accept.wizard")

    # ------------------------------------------------------------------ T021 post choice (US2)

    def test_wizard_defaults_to_draft(self):
        wizard = self._open_wizard(self._make_received_document(5401))
        self.assertEqual(wizard.post_choice, "draft")

    def test_replace_with_posted_choice_posts_with_xml_total(self):
        bill = self._make_rcv_bill(5402)
        document = self._make_received_document(5402)
        wizard = self._open_wizard(document)
        wizard.post_choice = "posted"
        wizard.action_confirm()
        self.assertEqual(document.move_id, bill)
        self.assertEqual(bill.state, "posted")
        self.assertAlmostEqual(bill.amount_total, 11900)
        self.assertEqual(self._product_lines(bill).mapped("product_id"), self.product_1 | self.product_2)

    def test_replace_posted_bill_with_posted_choice_keeps_name(self):
        bill = self._make_rcv_bill(5403)
        bill.action_post()
        name = bill.name
        document = self._make_received_document(5403)
        document._replace_bill_from_xml(bill, "posted", "manual")
        self.assertEqual(bill.state, "posted")
        self.assertEqual(bill.name, name)
        self.assertEqual(self._product_lines(bill).mapped("product_id"), self.product_1 | self.product_2)

    @mute_logger("odoo.addons.l10n_cl_fe.wizard.upload_xml")
    def test_create_with_draft_choice_leaves_new_bill_in_draft(self):
        document = self._make_received_document(5404)
        self._open_wizard(document).action_confirm()
        self.assertTrue(document.move_id)
        self.assertEqual(document.move_id.state, "draft")
        self.assertAlmostEqual(document.move_id.amount_total, 11900)

    @mute_logger("odoo.addons.l10n_cl_fe.wizard.upload_xml")
    def test_create_with_posted_choice_posts_new_bill(self):
        document = self._make_received_document(5405)
        wizard = self._open_wizard(document)
        wizard.post_choice = "posted"
        wizard.action_confirm()
        self.assertEqual(document.move_id.state, "posted")

    @mute_logger("odoo.addons.l10n_cl_fe.wizard.dte_accept_wizard")
    def test_replace_blocked_by_lock_date_changes_nothing(self):
        # Odoo 16 moves a draft bill's date past the lock date when posting, so the blocking case is a
        # bill already posted inside the locked period: it cannot go back to draft.
        bill = self._make_rcv_bill(5406)
        bill.action_post()
        self.company.fiscalyear_lock_date = date(2026, 12, 10)
        before = (bill.state, bill.amount_total, self._product_lines(bill).ids)
        document = self._make_received_document(5406)
        wizard = self._open_wizard(document)
        wizard.post_choice = "posted"
        action = wizard.action_confirm()
        self.assertEqual(action.get("tag"), "display_notification")
        self.assertEqual((bill.state, bill.amount_total, self._product_lines(bill).ids), before)
        self.assertEqual(document.state, "draft")
        self.assertFalse(document.move_id)

    # ------------------------------------------------------------------ T025 paid bills (US3)

    def _assert_replaced_keeping_payment(self, amount):
        bill = self._make_rcv_bill(5500 + int(amount))
        self._pay(bill, amount)
        payments = bill._get_reconciled_payments()
        self.assertTrue(payments)
        before = (bill.name, bill.payment_state, bill.amount_residual)
        document = self._make_received_document(5500 + int(amount))
        wizard = self._open_wizard(document)
        self.assertEqual(wizard.line_ids.outcome, "replace_paid")
        self.assertTrue(wizard.has_forced_post)
        wizard.action_confirm()
        self.assertEqual(document.move_id, bill)
        self.assertEqual(document.state, "accepted")
        self.assertEqual(bill.state, "posted", "a bill with payments always ends posted")
        self.assertEqual(self._product_lines(bill).mapped("product_id"), self.product_1 | self.product_2)
        self.assertEqual(bill._get_reconciled_payments(), payments)
        self.assertEqual((bill.name, bill.payment_state), before[:2])
        self.assertAlmostEqual(bill.amount_residual, before[2])

    def test_replace_fully_paid_bill_keeps_payment(self):
        self._assert_replaced_keeping_payment(11900)

    def test_replace_partially_paid_bill_keeps_payment(self):
        self._assert_replaced_keeping_payment(5000)

    def test_paid_bill_with_different_total_is_blocked(self):
        bill = self._make_rcv_bill(5601, total=23800)
        self._pay(bill)
        before = (bill.state, bill.payment_state, self._product_lines(bill).ids)
        document = self._make_received_document(5601)
        wizard = self._open_wizard(document)
        self.assertEqual(wizard.line_ids.outcome, "blocked_totals")
        with self.assertRaises(UserError):
            wizard.action_confirm()
        self.assertEqual((bill.state, bill.payment_state, self._product_lines(bill).ids), before)
        self.assertEqual(document.state, "draft")

    # ------------------------------------------------------------------ T029 scheduled acceptance (FR-010)

    def test_cron_uses_the_non_interactive_path(self):
        document_model = type(self.env["mail.message.dte.document"])
        with mock.patch.object(
            document_model, "_accept_without_dialog", autospec=True
        ) as without_dialog, mock.patch.object(document_model, "accept_document", autospec=True) as accept:
            self.env["mail.message.dte.document"].auto_accept_documents(limit=1)
        self.assertTrue(without_dialog.called)
        self.assertFalse(accept.called)

    def test_scheduled_acceptance_replaces_unpaid_rcv_bill_in_draft(self):
        bill = self._make_rcv_bill(5701)
        document = self._make_received_document(5701)
        document._accept_without_dialog()
        self.assertEqual(document.move_id, bill)
        self.assertEqual(document.state, "accepted")
        self.assertEqual(bill.state, "draft")
        self.assertEqual(self._product_lines(bill).mapped("product_id"), self.product_1 | self.product_2)
        self.assertTrue(bill.message_ids.filtered(lambda m: "automática" in (m.body or "")))

    @mute_logger("odoo.addons.l10n_cl_fe.wizard.upload_xml")
    def test_scheduled_acceptance_links_paid_bill_unchanged(self):
        bill = self._make_rcv_bill(5702)
        self._pay(bill)
        before = (bill.state, bill.payment_state, self._product_lines(bill).ids, bill.amount_total)
        document = self._make_received_document(5702)
        document._accept_without_dialog()
        self.assertEqual(document.move_id, bill)
        self.assertEqual(document.state, "accepted")
        self.assertEqual((bill.state, bill.payment_state, self._product_lines(bill).ids, bill.amount_total), before)

    @mute_logger("odoo.addons.l10n_cl_fe.models.mail_message_dte_document")
    def test_scheduled_acceptance_continues_after_a_failure(self):
        failing_bill = self._make_rcv_bill(5703)
        failing = self._make_received_document(5703)
        other_bill = self._make_rcv_bill(5704)
        other = self._make_received_document(5704)
        document_model = type(self.env["mail.message.dte.document"])
        original = document_model._replace_bill_from_xml

        def replace(self_, bill, post_choice="draft", origin="manual"):
            if bill == failing_bill:
                raise UserError("fallo forzado")
            return original(self_, bill, post_choice, origin)

        with mock.patch.object(document_model, "_replace_bill_from_xml", replace):
            (failing | other)._accept_without_dialog()
        self.assertEqual(failing.state, "draft")
        self.assertFalse(failing.move_id)
        self.assertTrue(failing.message_ids.filtered(lambda m: "fallo forzado" in (m.body or "")))
        self.assertFalse(self._product_lines(failing_bill).mapped("product_id"))
        self.assertEqual(other.move_id, other_bill)
        self.assertEqual(other.state, "accepted")
