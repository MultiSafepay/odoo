# Copyright (c) MultiSafepay, Inc. All rights reserved.
# This file is licensed under the GNU Affero General Public License (AGPL) version 3.0.
# See the LICENSE.md file for more information.
# See the DISCLAIMER.md file for disclaimer details

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from multisafepay.transport import RequestsTransport

from odoo.tests.common import TransactionCase

from .. import utils
from ..controllers.main import MultiSafepayController


class TestMultiSafepayProvider(TransactionCase):
    """Verify default MultiSafepay payment provider registration after installation."""

    def test_multisafepay_provider_exists(self):
        """Ensure the MultiSafepay payment provider record is created in a safe non-live state."""
        provider = self.env["payment.provider"].search(
            [("code", "=", "multisafepay")], limit=1
        )
        self.assertTrue(
            provider, "MultiSafepay provider should exist after module installation."
        )
        self.assertEqual(provider.name, "MultiSafepay")
        # migracion_19_20: payment.provider.state was removed in Odoo 20; the mode derives from active + is_live.
        self.assertIn(provider._get_multisafepay_state(), ("disabled", "test"))


class TestMultiSafepaySdkWiring(TransactionCase):
    """Verify that MultiSafepay SDK instances reuse the shared timeout-configured HTTP session."""

    def setUp(self):
        super().setUp()
        utils._get_requests_session.cache_clear()
        self.provider = self.env["payment.provider"].create(
            {
                "name": "MultiSafepay SDK Test",
                "code": "multisafepay",
                # migracion_19_20: payment.provider.state was removed in Odoo 20, test mode is is_live=False.
                "is_live": False,
                "multisafepay_api_key": "test-api-key-12345",
            }
        )

    def tearDown(self):
        utils._get_requests_session.cache_clear()
        super().tearDown()

    def test_get_multisafepay_sdk_uses_requests_transport_with_shared_session(self):
        """Ensure repeated SDK instantiations share the cached RequestsTransport session."""
        first_sdk = self.provider.get_multisafepay_sdk()
        second_sdk = self.provider.get_multisafepay_sdk()

        self.assertIsInstance(first_sdk.client.transport, RequestsTransport)
        self.assertIs(
            first_sdk.client.transport.session,
            utils._get_requests_session(),
        )
        self.assertIs(
            first_sdk.client.transport.session,
            second_sdk.client.transport.session,
        )


class TestMultiSafepayMoneyConversion(TransactionCase):
    """Verify shared gateway monetary conversion and refund amount validation helpers."""

    def test_minor_units_are_converted_to_the_currency_precision(self):
        """Ensure gateway minor units convert back to major currency units respecting currency precision."""
        eur = self.env.ref("base.EUR")
        jpy = self.env.ref("base.JPY")

        self.assertEqual(utils.minor_units_to_money(3998, eur), 39.98)
        self.assertEqual(utils.minor_units_to_money("250", eur), 2.5)
        self.assertEqual(utils.minor_units_to_money(500, jpy), 500.0)
        self.assertEqual(utils.minor_units_to_money(None, eur), 0.0)
        chf = self.env["res.currency"].create(
            {"name": "XCH", "symbol": "CHF", "rounding": 0.05}
        )
        self.assertEqual(utils.minor_units_to_money(1499, chf), 14.99)

    def test_money_survives_a_round_trip_through_minor_units(self):
        """Verify major currency amounts round-trip losslessly through integer minor units."""
        eur = self.env.ref("base.EUR")

        for amount in (0.01, 0.1, 4.0, 39.98, 1234.56):
            with self.subTest(amount=amount):
                minor_units = utils.money_to_minor_units(amount, eur)
                self.assertEqual(utils.minor_units_to_money(minor_units, eur), amount)

    def test_amount_conversion_preserves_currency_rounding(self):
        """Ensure major-to-minor unit conversion handles floats, Decimals, zero-decimal currencies, and invalid strings safely."""
        eur = self.env.ref("base.EUR")
        self.assertEqual(utils.money_to_minor_units(19.99, eur), 1999)
        self.assertEqual(utils.money_to_minor_units(Decimal("-2.50"), eur), -250)
        self.assertEqual(utils.money_to_minor_units("invalid", eur), 0)
        self.assertEqual(utils.money_to_minor_units(123, self.env.ref("base.JPY")), 123)
        self.assertEqual(utils.parse_decimal("invalid"), Decimal("0"))
        self.assertEqual(utils.parse_decimal(""), Decimal("0"))
        self.assertEqual(utils.parse_decimal(None), Decimal("0"))
        self.assertEqual(utils.parse_decimal(0, default=None), Decimal("0"))
        self.assertIsNone(utils.parse_decimal("invalid", default=None))
        self.assertIsNone(utils.parse_decimal("", default=None))
        self.assertIsNone(utils.parse_decimal(None, default=None))

    def test_amount_conversion_requires_currency_precision(self):
        """Reject monetary conversion when the currency record or its decimal precision is missing."""
        for currency in (None, SimpleNamespace()):
            with self.subTest(currency=currency), self.assertRaises(ValueError):
                utils.money_to_minor_units(1, currency)

    def test_refund_amount_validation(self):
        """Ensure signed refund amounts convert to positive minor units and reject zero or non-finite values."""
        eur = self.env.ref("base.EUR")
        self.assertEqual(utils.get_refund_amount_minor(-14.99, eur), 1499)
        with self.assertRaisesRegex(ValueError, "greater than zero"):
            utils.get_refund_amount_minor(0, eur)
        for amount in ("invalid", "NaN", "Infinity", "", None):
            with (
                self.subTest(amount=amount),
                self.assertRaisesRegex(ValueError, "valid finite number"),
            ):
                utils.get_refund_amount_minor(amount, eur)

    def test_line_tax_rate_falls_back_when_subtotal_or_total_is_invalid(self):
        """Ensure _get_line_tax_rate_percentage falls back to tax records when subtotal or total is invalid."""
        corrupted_total_line = SimpleNamespace(
            price_subtotal=100.0,
            price_total="invalid",
            tax_ids=[SimpleNamespace(amount_type="percent", amount=21.0)],
        )
        self.assertEqual(
            MultiSafepayController._get_line_tax_rate_percentage(corrupted_total_line),
            Decimal("21"),
        )

        fallback_taxes_line = SimpleNamespace(
            price_subtotal=0,
            price_total=0,
            tax_ids=[
                SimpleNamespace(amount_type="percent"),
                SimpleNamespace(amount_type="percent", amount="invalid"),
                SimpleNamespace(amount_type="percent", amount=9),
            ],
        )
        self.assertEqual(
            MultiSafepayController._get_line_tax_rate_percentage(fallback_taxes_line),
            Decimal("9"),
        )

    def test_fetch_payment_methods_tolerates_non_numeric_allowed_amounts(self):
        """Ensure gateway synchronization omits malformed allowed_amount bounds and preserves existing limits."""
        provider_vals = {
            "name": "MultiSafepay Sync Bounds Test",
            "code": "multisafepay",
            "multisafepay_api_key": "test-api-key-bounds",
        }
        if "state" in self.env["payment.provider"]._fields:
            provider_vals["state"] = "test"
        else:
            provider_vals["is_live"] = False
        provider = self.env["payment.provider"].create(provider_vals)

        sdk = MagicMock()
        valid_gateway = SimpleNamespace(
            id="TESTGW361",
            name="Test Gateway 361",
            allowed_countries=[],
            allowed_currencies=[],
            allowed_amount=SimpleNamespace(min="1000", max="50000"),
            icon_urls=None,
            brands=[],
        )
        malformed_gateway = SimpleNamespace(
            id="TESTGW361",
            name="Test Gateway 361",
            allowed_countries=[],
            allowed_currencies=[],
            allowed_amount=SimpleNamespace(min="invalid", max="NaN"),
            icon_urls=None,
            brands=[],
        )
        manager = sdk.get_payment_method_manager.return_value
        with patch.object(type(provider), "get_multisafepay_sdk", return_value=sdk):
            manager.get_payment_methods.return_value.get_data.return_value = [
                valid_gateway
            ]
            provider._fetch_merchant_payment_methods()

            method = (
                self.env["payment.method"]
                .with_context(active_test=False)
                .search([("code", "=", "multisafepay_testgw361")], limit=1)
            )
            self.assertTrue(method)
            self.assertEqual(method.minimum_amount, 10.0)
            self.assertEqual(method.maximum_amount, 500.0)

            manager.get_payment_methods.return_value.get_data.return_value = [
                malformed_gateway
            ]
            provider._fetch_merchant_payment_methods()
            method.invalidate_recordset()
            self.assertEqual(method.minimum_amount, 10.0)
            self.assertEqual(method.maximum_amount, 500.0)
