import json
from unittest import mock

import requests

from odoo import sql_db
from odoo.tests import tagged

from odoo.addons.l10n_cl_fe.tests.common_folio import FolioCommon


def _no_commit(self):
    """Replacement for Cursor.commit: tests never write to the database for real."""
    return None


def _no_network(*args, **kwargs):
    raise AssertionError("Network access is not allowed in TestDteSupplierMatch")


class FakeAiClient:
    """Stands in for blc.ai.client: records the prompts and answers what the test decides."""

    def __init__(self, answer=None, ok=True, error=None):
        self.answer = answer
        self.ok = ok
        self.error = error
        self.calls = []

    def chat(self, task, system, user_text, company=None, json_mode=False, images=None):
        self.calls.append(user_text)
        if self.error:
            raise self.error
        payload = json.loads(user_text)
        answer = self.answer(payload) if callable(self.answer) else self.answer
        return {"ok": self.ok, "text": answer if isinstance(answer, str) else json.dumps(answer), "error": False}


@tagged("-at_install", "post_install")
class TestDteSupplierMatch(FolioCommon):
    """Supplier pricelists filled from incoming DTE XML."""

    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        # Safeguard: no code reached by these tests may commit (in_test_mode() is False here).
        cls._start_class_patch(mock.patch.object(sql_db.Cursor, "commit", _no_commit))
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls._start_class_patch(mock.patch.object(requests.sessions.Session, "request", _no_network))
        # No test reaches a real AI provider, installed or not: the client is absent unless a test fakes it.
        matcher_model = type(cls.env["dte.product.matcher"])
        cls._start_class_patch(mock.patch.object(matcher_model, "_ai_client", lambda self: None))

        cls.company = cls.company_data["company"]
        cls.company.partner_id.write({"vat": "CL777777777", "document_number": "77.777.777-7"})
        cls.supplier = cls.env["res.partner"].create(
            {
                "name": "Proveedor Calce SpA",
                "vat": "CL765432103",
                "document_number": "76.543.210-3",
                "company_type": "company",
                "company_id": cls.company.id,
            }
        )

    @classmethod
    def _start_class_patch(cls, patcher):
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    # ------------------------------------------------------------------ helpers

    def _product(self, name, **vals):
        values = {"name": name, "type": "consu", "company_id": self.company.id}
        values.update(vals)
        return self.env["product.product"].create(values)

    def _rate(self, product=None, **vals):
        values = {"partner_id": self.supplier.id, "company_id": self.company.id}
        if product:
            values.update({"product_id": product.id, "product_tmpl_id": product.product_tmpl_id.id})
        values.update(vals)
        return self.env["product.supplierinfo"].create(values)

    def _match(self, name, code=False, barcode=False, use_ai=False, partner=None):
        item = {"name": name, "code": code, "barcode": barcode}
        return self.env["dte.product.matcher"].match_items(
            [item], self.supplier if partner is None else partner, self.company, use_ai=use_ai
        )[0]

    def _with_ai(self, client):
        matcher_model = type(self.env["dte.product.matcher"])
        return mock.patch.object(matcher_model, "_ai_client", lambda self_: client)

    def assertMatch(self, result, product, method):
        self.assertTrue(result, "expected a match")
        self.assertEqual(result["product"], product)
        self.assertEqual(result["method"], method)

    # ------------------------------------------------------------------ T1 matcher

    def test_learned_rate_by_supplier_code_comes_first(self):
        product = self._product("Zyxqa interno uno")
        self._product("Vrelko broca cobalto")
        self._rate(product, product_code="PRV-778", product_name="Otro texto")
        self.assertMatch(self._match("Vrelko broca cobalto", code="PRV-778"), product, "learned")

    def test_learned_rate_by_normalized_name(self):
        product = self._product("Zyxqa interno dos")
        self._rate(product, product_name="CAÑERÍA  Plomza,  galvanizada")
        self.assertMatch(self._match("caneria plomza galvanizada"), product, "learned")

    def test_manual_rate_without_product_blocks_the_match(self):
        self._product("Vrelko tarugo nylon")
        self._rate(product_name="Vrelko tarugo nylon", dte_match_method="manual")
        self.assertFalse(self._match("Vrelko tarugo nylon"))

    def test_barcode(self):
        product = self._product("Zyxqa interno tres", barcode="ZZ7800000000017")
        self.assertMatch(self._match("Texto distinto", barcode="ZZ7800000000017"), product, "barcode")

    def test_internal_reference_needs_a_similar_name(self):
        product = self._product("Vrelko disco corte inoxidable", default_code="ZZREF-55")
        self.assertMatch(self._match("VRELKO DISCO DE CORTE METAL", code="ZZREF-55"), product, "code")
        self.assertFalse(self._match("Vrelko manguera zumbra", code="ZZREF-55"))

    def test_name_similarity_ignores_accents_codes_and_unit_spelling(self):
        product = self._product("Vrelkofén cápsulas 500 mg")
        result = self._match("VRELKOFEN CAPS 500MG (AB-9912)")
        self.assertMatch(result, product, "name")
        self.assertGreaterEqual(result["score"], 0.85)

    def test_different_dose_never_matches(self):
        self._product("Vrelkozol comprimidos 100 mg")
        self.assertFalse(self._match("Vrelkozol comprimidos 200 mg"))

    def test_equivalent_units_match(self):
        product = self._product("Vrelko pegamento contacto 1 kg")
        self.assertMatch(self._match("Vrelko pegamento contacto 1000 grs"), product, "name")

    def test_ambiguous_names_are_not_accepted(self):
        self._product("Vrelko codo sanitario gris")
        self._product("Vrelko codo sanitario gris")
        self.assertFalse(self._match("Vrelko codo sanitario gris"))

    def test_product_with_supplier_rate_wins_a_tie(self):
        self._product("Vrelko tee sanitaria gris")
        preferred = self._product("Vrelko tee sanitaria gris")
        self._rate(preferred, product_name="Nombre antiguo del proveedor")
        self.assertMatch(self._match("Vrelko tee sanitaria gris"), preferred, "name")

    def test_only_purchasable_products_of_the_company(self):
        self._product("Vrelko lija grano fino", purchase_ok=False)
        other = self.env["res.company"].create({"name": "Otra Calce"})
        # Written after creation: other modules may force the company of a new product.
        foreign = self._product("Vrelko lija grano grueso")
        foreign.product_tmpl_id.company_id = other
        self.assertEqual(foreign.company_id, other)
        self.assertFalse(self._match("Vrelko lija grano fino"))
        self.assertFalse(self._match("Vrelko lija grano grueso"))

    def test_ai_decides_a_doubtful_line(self):
        product = self._product("Vrelko sellante silqxado transparente")
        client = FakeAiClient(lambda payload: {"matches": [{"line": 0, "product_id": product.id}]})
        with self._with_ai(client):
            result = self._match("Silqx vrelko incolora", use_ai=True)
        self.assertMatch(result, product, "ai")
        sent = json.loads(client.calls[0])
        self.assertEqual(set(sent), {"lines"})
        self.assertEqual(set(sent["lines"][0]), {"line", "name", "candidates"})
        self.assertEqual(set(sent["lines"][0]["candidates"][0]), {"id", "name"})
        self.assertNotIn(self.supplier.name, client.calls[0])

    def test_ai_answer_outside_the_candidates_is_ignored(self):
        self._product("Vrelko sellante silqxado transparente")
        outsider = self._product("Plomza martillo carpintero")
        client = FakeAiClient({"matches": [{"line": 0, "product_id": outsider.id}]})
        with self._with_ai(client):
            self.assertFalse(self._match("Silqx vrelko incolora", use_ai=True))
        self.assertEqual(len(client.calls), 1)

    def test_ai_failure_leaves_the_line_without_product(self):
        self._product("Vrelko sellante silqxado transparente")
        for client in (
            FakeAiClient(error=ValueError("boom")),
            FakeAiClient("not json"),
            FakeAiClient({"matches": []}, ok=False),
        ):
            with self._with_ai(client):
                self.assertFalse(self._match("Silqx vrelko incolora", use_ai=True))
        self.assertFalse(self._match("Silqx vrelko incolora", use_ai=True), "without the AI module")

    def test_one_ai_call_for_the_whole_document(self):
        self._product("Vrelko sellante silqxado transparente")
        self._product("Vrelqz adhesivo montajix blanco")
        client = FakeAiClient({"matches": []})
        items = [{"name": "Silqx vrelko incolora"}, {"name": "Vrelqz montajix albo"}]
        with self._with_ai(client):
            results = self.env["dte.product.matcher"].match_items(items, self.supplier, self.company)
        self.assertEqual(results, [False, False])
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(len(json.loads(client.calls[0])["lines"]), 2)
