from unittest import mock

import requests

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

MODULE = "odoo.addons.l10n_cl_fe.models.dte_ai_config"
KEY = "sk-test-not-a-real-key"


class FakeResponse:
    def __init__(self, data=None, status=200, text=""):
        self.status_code = status
        self.ok = status < 400
        self.text = text
        self._data = data

    def json(self):
        return self._data


@tagged("post_install", "-at_install")
class TestDteAiConfig(TransactionCase):
    """AI provider, model and key of the supplier product matching."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.env["dte.ai.config"].search([]).unlink()

    def _config(self, provider, model):
        record = self.env["dte.ai.model"].search([("provider", "=", provider), ("name", "=", model)])
        self.assertTrue(record, "model %s is not in the catalog" % model)
        return self.env["dte.ai.config"].create(
            {"company_id": self.company.id, "provider": provider, "model_id": record.id, "api_key": KEY}
        )

    def _chat(self, response):
        with mock.patch(MODULE + ".requests.post", return_value=response) as post:
            answer = self.env["dte.ai.config"].chat(
                "analysis", "Answer JSON", "lines", company=self.company, json_mode=True
            )
        return answer, post

    def test_without_configuration_nothing_is_sent(self):
        answer, post = self._chat(FakeResponse())
        self.assertFalse(answer["ok"])
        self.assertFalse(answer["error"])
        post.assert_not_called()

    def test_deepseek_request(self):
        self._config("deepseek", "deepseek-flash")
        answer, post = self._chat(FakeResponse({"choices": [{"message": {"content": "{}"}}]}))
        self.assertEqual((answer["ok"], answer["text"]), (True, "{}"))
        self.assertEqual(post.call_args.args[0], "https://api.deepseek.com/chat/completions")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer %s" % KEY)
        self.assertEqual(post.call_args.kwargs["json"]["model"], "deepseek-flash")
        self.assertEqual(post.call_args.kwargs["json"]["response_format"], {"type": "json_object"})
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_gemini_request_keeps_the_key_out_of_the_url(self):
        self._config("gemini", "gemini-2.5-flash")
        answer, post = self._chat(FakeResponse({"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}))
        self.assertEqual(answer["text"], "{}")
        self.assertNotIn(KEY, post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], KEY)

    def test_anthropic_request(self):
        self._config("anthropic", "claude-haiku-5-5")
        answer, post = self._chat(FakeResponse({"content": [{"type": "text", "text": "{}"}]}))
        self.assertEqual(answer["text"], "{}")
        self.assertEqual(post.call_args.kwargs["headers"]["x-api-key"], KEY)

    @mute_logger(MODULE)
    def test_errors_never_show_the_key(self):
        self._config("openai", "gpt-4.1-mini")
        answer, _post = self._chat(FakeResponse(status=401, text="bad key %s" % KEY))
        self.assertFalse(answer["ok"])
        self.assertNotIn(KEY, answer["error"])
        with mock.patch(MODULE + ".requests.post", side_effect=requests.ConnectionError(KEY)):
            answer = self.env["dte.ai.config"].chat("analysis", "s", "u", company=self.company)
        self.assertFalse(answer["ok"])
        self.assertNotIn(KEY, answer["error"])

    def test_the_matcher_uses_this_configuration(self):
        client = self.env["dte.product.matcher"]._ai_client()
        self.assertEqual(client._name, "dte.ai.config")

    def test_only_accounting_managers_see_the_key(self):
        self._config("deepseek", "deepseek-flash")
        user = new_test_user(self.env, login="dte_ai_billing", groups="account.group_account_invoice")
        with self.assertRaises(AccessError), mute_logger("odoo.addons.base.models.ir_model"):
            self.env["dte.ai.config"].with_user(user).search([]).read(["api_key"])

    def test_menu_is_under_accounting_configuration(self):
        menu = self.env.ref("l10n_cl_fe.menu_dte_ai_config")
        self.assertEqual(menu.parent_id, self.env.ref("account.menu_finance_configuration"))
