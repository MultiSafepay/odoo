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

    def test_zero_decimal_currency_refund_and_zero_amount_rejection(self):
        """Ensure zero-decimal currencies enforce remaining balance and send unscaled minor units on refund while rejecting zero amounts."""
        jpy = self.env.ref("base.JPY")
        payment_method = self.env["payment.method"].create(
            {
                "name": "Bancontact",
                "code": "multisafepay_mistercash",
                "provider_id": self.provider.id,
            }
        )
        source_tx = self.env["payment.transaction"].create(
            {
                "reference": "MSP-JPY-20-001",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": 500,
                "currency_id": jpy.id,
                "partner_id": self.partner.id,
                "state": "done",
            }
        )
        zero_refund_tx = self.env["payment.transaction"].create(
            {
                "reference": "R-MSP-JPY-20-ZERO",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": 0.0,
                "currency_id": jpy.id,
                "partner_id": self.partner.id,
                "source_transaction_id": source_tx.id,
            }
        )
        excess_jpy_refund_tx = self.env["payment.transaction"].create(
            {
                "reference": "R-MSP-JPY-20-400",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": -400.0,
                "currency_id": jpy.id,
                "partner_id": self.partner.id,
                "source_transaction_id": source_tx.id,
            }
        )
        jpy_refund_tx = self.env["payment.transaction"].create(
            {
                "reference": "R-MSP-JPY-20-300",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": -300.0,
                "currency_id": jpy.id,
                "partner_id": self.partner.id,
                "source_transaction_id": source_tx.id,
            }
        )
        sdk = MagicMock()
        order_manager = sdk.get_order_manager.return_value
        order_manager.get.return_value.get_data.return_value = SimpleNamespace(
            status="partial_refunded",
            amount_refunded=200,
        )
        order_manager.refund.return_value.get_data.return_value = SimpleNamespace(
            transaction_id="MSP-JPY-20-001",
            refund_id="REF-JPY-300",
        )

        with patch.object(
            type(self.provider), "get_multisafepay_sdk", return_value=sdk
        ):
            for bad_refunded in ("invalid", "NaN", "Infinity", -100):
                order_manager.get.return_value.get_data.return_value = SimpleNamespace(
                    status="partial_refunded",
                    amount_refunded=bad_refunded,
                )
                with (
                    self.subTest(bad_refunded=bad_refunded),
                    self.assertRaises(UserError),
                ):
                    jpy_refund_tx._send_refund_request()
                order_manager.refund.assert_not_called()

            order_manager.get.return_value.get_data.return_value = SimpleNamespace(
                status="partial_refunded",
                amount_refunded=200,
            )
            with self.assertRaises(UserError):
                zero_refund_tx._send_refund_request()
            order_manager.refund.assert_not_called()

            with self.assertRaises(UserError):
                excess_jpy_refund_tx._send_refund_request()
            order_manager.refund.assert_not_called()

            jpy_refund_tx._send_refund_request()
            self.assertEqual(order_manager.refund.call_count, 1)
            _, refund_payload = order_manager.refund.call_args.args
            self.assertEqual(refund_payload.amount, 300)

            chf = self.env["res.currency"].create(
                {"name": "XCH", "symbol": "CHF", "rounding": 0.01}
            )
            chf_source_tx = self.env["payment.transaction"].create(
                {
                    "reference": "MSP-CHF-20-001",
                    "provider_id": self.provider.id,
                    "payment_method_id": payment_method.id,
                    "amount": 20.00,
                    "currency_id": chf.id,
                    "partner_id": self.partner.id,
                    "state": "done",
                }
            )
            chf_refund_tx = self.env["payment.transaction"].create(
                {
                    "reference": "R-MSP-CHF-20-001",
                    "provider_id": self.provider.id,
                    "payment_method_id": payment_method.id,
                    "amount": -14.98,
                    "currency_id": chf.id,
                    "partner_id": self.partner.id,
                    "source_transaction_id": chf_source_tx.id,
                }
            )
            chf.write({"rounding": 0.05})
            order_manager.refund.reset_mock()
            order_manager.get.return_value.get_data.return_value = SimpleNamespace(
                status="partial_refunded",
                amount_refunded=501,
            )
            with self.assertRaises(UserError):
                chf_refund_tx._send_refund_request()
            order_manager.refund.assert_not_called()

            order_manager.get.return_value.get_data.return_value = SimpleNamespace(
                status="completed",
                amount_refunded=0,
            )
            chf_valid_refund_tx = self.env["payment.transaction"].create(
                {
                    "reference": "R-MSP-CHF-20-002",
                    "provider_id": self.provider.id,
                    "payment_method_id": payment_method.id,
                    "amount": -14.98,
                    "currency_id": chf.id,
                    "partner_id": self.partner.id,
                    "source_transaction_id": chf_source_tx.id,
                }
            )
            chf_valid_refund_tx._send_refund_request()
            self.assertEqual(order_manager.refund.call_count, 1)
            _, chf_payload = order_manager.refund.call_args.args
            self.assertEqual(chf_payload.amount, 1500)
            self.assertEqual(chf_valid_refund_tx.amount, -15.0)

            chf.write({"rounding": 0.01})
            chf_unrounded_source_tx = self.env["payment.transaction"].create(
                {
                    "reference": "MSP-CHF-20-002",
                    "provider_id": self.provider.id,
                    "payment_method_id": payment_method.id,
                    "amount": 19.99,
                    "currency_id": chf.id,
                    "partner_id": self.partner.id,
                    "state": "done",
                }
            )
            chf_final_refund_tx = self.env["payment.transaction"].create(
                {
                    "reference": "R-MSP-CHF-20-003",
                    "provider_id": self.provider.id,
                    "payment_method_id": payment_method.id,
                    "amount": -14.99,
                    "currency_id": chf.id,
                    "partner_id": self.partner.id,
                    "source_transaction_id": chf_unrounded_source_tx.id,
                }
            )
            chf.write({"rounding": 0.05})
            order_manager.refund.reset_mock()
            order_manager.get.return_value.get_data.return_value = SimpleNamespace(
                status="partial_refunded",
                amount_refunded=500,
            )
            chf_final_refund_tx._send_refund_request()
            self.assertEqual(order_manager.refund.call_count, 1)
            _, chf_final_payload = order_manager.refund.call_args.args
            self.assertEqual(chf_final_payload.amount, 1500)

    def test_refund_post_normalization_balance_and_zero_remaining_checks(self):
        """Enforce post-normalization refund balance checks for cash rounding, zero remaining balance, and first-refund limits."""
        xcr = self.env["res.currency"].create(
            {"name": "XCR", "symbol": "CHF", "rounding": 0.01}
        )
        payment_method = self.env["payment.method"].create(
            {
                "name": "Bancontact",
                "code": "multisafepay_mistercash",
                "provider_id": self.provider.id,
            }
        )
        source_1997 = self.env["payment.transaction"].create(
            {
                "reference": "MSP-XCR-20-001",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": 19.97,
                "currency_id": xcr.id,
                "partner_id": self.partner.id,
                "state": "done",
            }
        )
        refund_tx_1497 = self.env["payment.transaction"].create(
            {
                "reference": "R-MSP-XCR-20-1497",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": -14.97,
                "currency_id": xcr.id,
                "partner_id": self.partner.id,
                "source_transaction_id": source_1997.id,
            }
        )
        source_2000 = self.env["payment.transaction"].create(
            {
                "reference": "MSP-XCR-20-002",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": 20.00,
                "currency_id": xcr.id,
                "partner_id": self.partner.id,
                "state": "done",
            }
        )
        over_refund_tx_1499 = self.env["payment.transaction"].create(
            {
                "reference": "R-MSP-XCR-20-1499",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": -14.99,
                "currency_id": xcr.id,
                "partner_id": self.partner.id,
                "source_transaction_id": source_2000.id,
            }
        )
        zero_rem_refund_tx = self.env["payment.transaction"].create(
            {
                "reference": "R-MSP-XCR-20-005",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": -0.05,
                "currency_id": xcr.id,
                "partner_id": self.partner.id,
                "source_transaction_id": source_2000.id,
            }
        )
        first_over_refund_tx = self.env["payment.transaction"].create(
            {
                "reference": "R-MSP-XCR-20-2005",
                "provider_id": self.provider.id,
                "payment_method_id": payment_method.id,
                "amount": -20.05,
                "currency_id": xcr.id,
                "partner_id": self.partner.id,
                "source_transaction_id": source_2000.id,
            }
        )
        xcr.write({"rounding": 0.05})

        sdk = MagicMock()
        order_manager = sdk.get_order_manager.return_value
        order_manager.refund.return_value.get_data.return_value = SimpleNamespace(
            transaction_id="MSP-XCR-20-001",
            refund_id="REF-XCR-1495",
        )

        with patch.object(
            type(self.provider), "get_multisafepay_sdk", return_value=sdk
        ):
            # Nominal 14.97 remainder rounds down to 1495 minor units (14.95) and passes
            order_manager.get.return_value.get_data.return_value = SimpleNamespace(
                status="partial_refunded",
                amount_refunded=500,
            )
            refund_tx_1497._send_refund_request()
            self.assertEqual(order_manager.refund.call_count, 1)
            _, payload = order_manager.refund.call_args.args
            self.assertEqual(payload.amount, 1495)

            # Off-increment remaining balance (14.99) rejects 14.99 rounding up to 1500
            order_manager.refund.reset_mock()
            order_manager.get.return_value.get_data.return_value = SimpleNamespace(
                status="partial_refunded",
                amount_refunded=501,
            )
            with self.assertRaises(UserError) as ctx:
                over_refund_tx_1499._send_refund_request()
            self.assertIn("14.99", str(ctx.exception))
            order_manager.refund.assert_not_called()

            # Zero remaining balance rejects any refund even when gateway status is lagging
            order_manager.get.return_value.get_data.return_value = SimpleNamespace(
                status="partial_refunded",
                amount_refunded=2000,
            )
            with self.assertRaises(UserError) as ctx:
                zero_rem_refund_tx._send_refund_request()
            self.assertIn("0.00", str(ctx.exception))
            order_manager.refund.assert_not_called()

            # First refund exceeding original amount rejects when amount_refunded is 0
            order_manager.get.return_value.get_data.return_value = SimpleNamespace(
                status="completed",
                amount_refunded=0,
            )
            with self.assertRaises(UserError):
                first_over_refund_tx._send_refund_request()
            order_manager.refund.assert_not_called()
