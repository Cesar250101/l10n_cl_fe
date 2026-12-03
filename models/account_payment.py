from odoo import _, models
from odoo.exceptions import UserError


class AccountPayment(models.Model):
    _inherit = "account.payment"

    def action_cancel_payment(self):
        """Cancel a posted payment and its journal entry in one step.

        Resetting the move to draft unreconciles it from the paid invoices/bills,
        then the move is cancelled.
        """
        for payment in self:
            if payment.state == "cancel":
                continue
            if payment.state not in ("draft", "posted"):
                raise UserError(_("Only draft or posted payments can be cancelled."))
        to_process = self.filtered(lambda p: p.state != "cancel")
        posted = to_process.filtered(lambda p: p.state == "posted")
        if posted:
            posted.action_draft()
        to_process.action_cancel()
        return True
