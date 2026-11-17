# Copyright (c) MultiSafepay, Inc. All rights reserved.
# This file is licensed under the GNU Affero General Public License (AGPL) version 3.0.
# See the LICENSE.md file for more information.
# See the DISCLAIMER.md file for disclaimer details


from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from lxml import etree

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase
from odoo.tools.safe_eval import safe_eval


class TestPaymentTransaction(TransactionCase):
    def setUp(self):
        super().setUp()
        self.provider = self.env["payment.provider"].create(
            {
                "name": "MultiSafepay Test",
                "code": "multisafepay",
                # migracion_19_20: payment.provider.state was removed in Odoo 20, test mode is is_live=False.
                "is_live": False,
            }
        )

        self.partner = self.env["res.partner"].create(
            {
                "name": "Test Customer",
                "email": "test@example.com",
            }
        )

        self.currency = (
            self.env["res.currency"]
            .with_context(active_test=False)
            .search(
                [("name", "=", "EUR")],
                limit=1,
            )
        )

        if not self.currency:
            self.currency = self.env["res.currency"].create(
                {
                    "name": "EUR",
                    "symbol": "€",
                    "rate": 1.0,
                }
            )

    def test_compute_reference(self):
        """Test _compute_reference method for MultiSafepay transactions"""

        reference = self.env["payment.transaction"]._compute_reference("multisafepay")

        self.assertIsInstance(reference, str)
        self.assertTrue(reference)
        self.assertNotIn(" ", reference)

    def test_provider_tax_rounding_follows_company(self):
        """Use the provider company's current rounding method when `account` is installed."""
        if "tax_calculation_rounding_method" not in self.provider.company_id._fields:
            self.assertFalse(self.provider.multisafepay_tax_rounding_method)
            return
        for rounding_method in ("round_globally", "round_per_line"):
            with self.subTest(rounding_method=rounding_method):
                self.provider.company_id.tax_calculation_rounding_method = (
                    rounding_method
                )
                self.provider.invalidate_recordset(["multisafepay_tax_rounding_method"])
                self.assertEqual(
                    self.provider.multisafepay_tax_rounding_method, rounding_method
                )

    def test_provider_global_rounding_warning(self):
        """Warn only when global rounding is combined with BNPL support."""
        view = self.provider.get_view(
            view_id=self.env.ref("payment.payment_provider_form").id,
            view_type="form",
        )
        architecture = etree.fromstring(view["arch"])
        warnings = architecture.xpath(
            "//div[@name='multisafepay_global_rounding_warning']"
        )
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0].get("role"), "alert")
        self.assertIn("Disable BNPL Support", " ".join(warnings[0].itertext()))
        for rounding_method, active, visible in (
            ("round_globally", True, True),
            ("round_globally", False, False),
            ("round_per_line", True, False),
            ("round_per_line", False, False),
        ):
            with self.subTest(rounding_method=rounding_method, bnpl=active):
                values = {
                    "multisafepay_tax_rounding_method": rounding_method,
                    "multisafepay_active_shopping_cart": active,
                }
                self.assertEqual(
                    not safe_eval(warnings[0].get("invisible"), values), visible
                )

    def test_partial_refund_exact_remainder_decimal_precision(self):
        """Allow refunding the exact 14.99 EUR remainder after a 5.00 EUR partial refund."""
        payment_method = self.env["payment.method"].create(
            {
                "name": "Bancontact",
                "code": "multisafepay_mistercash",
                "provider_id": self.provider.id,
            }
        )
        source_tx = self.env["payment.transaction"].create(
            {
                "reference": "MSP-DEC-20-001",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": 19.99,
                "currency_id": self.currency.id,
                "partner_id": self.partner.id,
                "state": "done",
            }
        )
        excess_refund_tx = self.env["payment.transaction"].create(
            {
                "reference": "R-MSP-DEC-20-EXCESS",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": -15.00,
                "currency_id": self.currency.id,
                "partner_id": self.partner.id,
                "source_transaction_id": source_tx.id,
            }
        )
        exact_refund_tx = self.env["payment.transaction"].create(
            {
                "reference": "R-MSP-DEC-20-EXACT",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": -14.99,
                "currency_id": self.currency.id,
                "partner_id": self.partner.id,
                "source_transaction_id": source_tx.id,
            }
        )
        sdk = MagicMock()
        order_manager = sdk.get_order_manager.return_value
        order_manager.get.return_value.get_data.return_value = SimpleNamespace(
            status="partial_refunded",
            amount_refunded=500,
        )
        order_manager.refund.return_value.get_data.return_value = SimpleNamespace(
            transaction_id="MSP-DEC-20-001",
            refund_id="REF-1499",
        )

        with patch.object(
            type(self.provider), "get_multisafepay_sdk", return_value=sdk
        ):
            with self.assertRaises(UserError):
                excess_refund_tx._send_refund_request()
            order_manager.refund.assert_not_called()

            exact_refund_tx._send_refund_request()
            self.assertEqual(order_manager.refund.call_count, 1)
            self.assertEqual(exact_refund_tx.provider_reference, "REF-1499")
