import logging
from urllib.parse import quote

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

PROVIDERS = [
    ("deepseek", "DeepSeek"),
    ("openai", "OpenAI"),
    ("gemini", "Google Gemini"),
    ("anthropic", "Anthropic"),
]
BASE_URLS = {
    "deepseek": "https://api.deepseek.com",
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "anthropic": "https://api.anthropic.com/v1",
}
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_MAX_TOKENS = 8192
TIMEOUT = (10, 60)
KEY_GROUPS = "account.group_account_manager,base.group_system"


class DteAiModel(models.Model):
    _name = "dte.ai.model"
    _description = "AI model offered for supplier product matching"
    _order = "provider, name"

    provider = fields.Selection(PROVIDERS, string="Proveedor", required=True)
    name = fields.Char(string="Modelo", required=True)

    _sql_constraints = [
        ("provider_name_uniq", "unique(provider, name)", "Ese modelo ya existe para el proveedor."),
    ]


class DteAiConfig(models.Model):
    _name = "dte.ai.config"
    _description = "AI used to match supplier products, one per company"
    _rec_name = "company_id"

    company_id = fields.Many2one(
        "res.company", string="Compañía", required=True, ondelete="cascade", default=lambda self: self.env.company
    )
    provider = fields.Selection(PROVIDERS, string="Proveedor", required=True, default="deepseek")
    model_id = fields.Many2one(
        "dte.ai.model", string="Modelo", required=True, ondelete="restrict", domain="[('provider', '=', provider)]"
    )
    api_key = fields.Char(string="Clave API", required=True, copy=False, groups=KEY_GROUPS)
    active = fields.Boolean(string="Activo", default=True)

    _sql_constraints = [
        ("company_uniq", "unique(company_id)", "La compañía ya tiene una configuración de IA."),
    ]

    @api.onchange("provider")
    def _onchange_provider(self):
        if self.model_id.provider != self.provider:
            self.model_id = False

    @api.constrains("provider", "model_id")
    def _check_model_provider(self):
        for config in self:
            if config.model_id.provider != config.provider:
                raise UserError(_("El modelo elegido es de otro proveedor."))

    @api.model
    def chat(self, task, system, user_text, company=None, json_mode=False):
        """One question to the provider of the company. Never raises.

        Return ``{"ok", "text", "error"}``; ``error`` is empty when the company has no AI configured.
        """
        company = company or self.env.company
        config = self.sudo().search([("company_id", "=", company.id)], limit=1)
        if not config:
            return {"ok": False, "text": "", "error": ""}
        return config._ask(system, user_text, json_mode)

    def _request(self, system, user_text, json_mode):
        """Return ``(url, headers, body)`` of the provider."""
        base_url, model, key = BASE_URLS[self.provider], self.model_id.name, self.api_key.strip()
        if self.provider == "gemini":
            body = {
                "contents": [{"role": "user", "parts": [{"text": user_text}]}],
                "systemInstruction": {"parts": [{"text": system}]},
            }
            if json_mode:
                body["generationConfig"] = {"responseMimeType": "application/json"}
            url = "%s/models/%s:generateContent" % (base_url, quote(model, safe=""))
            # The key only travels in a header: a query parameter would end up in logs.
            return url, {"x-goog-api-key": key}, body
        messages = [{"role": "user", "content": user_text}]
        if self.provider == "anthropic":
            body = {"model": model, "max_tokens": ANTHROPIC_MAX_TOKENS, "system": system, "messages": messages}
            return base_url + "/messages", {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}, body
        body = {"model": model, "messages": [{"role": "system", "content": system}] + messages}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        return base_url + "/chat/completions", {"Authorization": "Bearer %s" % key}, body

    def _answer_text(self, data):
        if self.provider == "gemini":
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(part.get("text") or "" for part in parts if not part.get("thought"))
        if self.provider == "anthropic":
            return "".join(block.get("text") or "" for block in data["content"] if block.get("type") == "text")
        return data["choices"][0]["message"]["content"] or ""

    def _ask(self, system, user_text, json_mode=False):
        self.ensure_one()
        label = dict(PROVIDERS)[self.provider]

        def failed(error):
            _logger.warning("AI %s: %s", self.provider, error)
            return {"ok": False, "text": "", "error": error}

        url, headers, body = self._request(system, user_text, json_mode)
        try:
            response = requests.post(url, headers=headers, json=body, timeout=TIMEOUT, allow_redirects=False)
        except requests.RequestException as error:
            # The text of the exception can hold the request: only its type is reported.
            return failed(_("No se pudo conectar con %s (%s).") % (label, type(error).__name__))
        if response.status_code != 200:
            detail = (response.text or "")[:300].replace(self.api_key.strip(), "***")
            return failed(_("%s respondió con error %s: %s") % (label, response.status_code, detail))
        try:
            text = self._answer_text(response.json())
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return failed(_("%s devolvió una respuesta sin contenido.") % label)
        return {"ok": True, "text": text, "error": ""}

    def action_test(self):
        self.ensure_one()
        answer = self.sudo()._ask("Answer only JSON.", 'Reply {"ok": true}', json_mode=True)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Probar conexión"),
                "message": _("La conexión funciona.") if answer["ok"] else answer["error"],
                "type": "success" if answer["ok"] else "danger",
                "sticky": not answer["ok"],
            },
        }
