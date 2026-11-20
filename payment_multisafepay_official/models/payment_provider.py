# Copyright (c) MultiSafepay, Inc. All rights reserved.
# This file is licensed under the GNU Affero General Public License (AGPL) version 3.0.
# See the LICENSE.md file for more information.
# See the DISCLAIMER.md file for disclaimer details

import logging
from decimal import Decimal

from multisafepay.sdk import Sdk
from multisafepay.transport import RequestsTransport

from odoo import api, fields, models

from .. import const
from ..utils import (
    _get_default_payment_method_image,
    _get_image_binary,
    _get_requests_session,
    parse_decimal,
)

_logger = logging.getLogger(__name__)


class PaymentProvider(models.Model):
    """MultiSafepay Payment Provider.

    Extends Odoo's payment.provider model to add MultiSafepay-specific functionality
    including API integration, payment method synchronization, and provider configuration.
    """

    _inherit = "payment.provider"

    # ===================================
    # FIELDS
    # ===================================

    code = fields.Selection(
        selection_add=[("multisafepay", "Multisafepay")],
        ondelete={"multisafepay": "set default"},
    )

    multisafepay_api_key = fields.Char(
        string="API Key",
        help="The API key for the Multisafepay account. This is used to authenticate requests to the Multisafepay API.",
        copy=False,
    )
    multisafepay_validate_shopping_cart = fields.Boolean(
        string="Validate Shopping Cart",
        help="Ensures the shopping cart items and taxes match the total order amount according to MultiSafepay's rounding rules.",
        default=True,
    )

    multisafepay_active_shopping_cart = fields.Boolean(
        string="BNPL Support",
        help="Activate this option to show the cart items on the MultiSafepay payment page, which is required to support BNPL. Note: If disabled, the payment methods that require a shopping cart and are commonly known as BNPL won't work: Riverty - Afterpay, in3, Klarna and Billink.",
        default=False,
    )

    multisafepay_tax_rounding_method = fields.Char(
        compute="_compute_multisafepay_tax_rounding_method",
        readonly=True,
    )

    # ===================================
    # CRUD METHODS (ODOO)
    # ===================================

    def write(self, vals):
        """Override to handle MultiSafepay provider configuration changes.

        Detects changes to provider state and API key, then triggers appropriate
        sync or cleanup operations to maintain payment method consistency.

        :param vals: Dictionary of field values to write
        :return: Result from parent write() method
        :rtype: bool
        """

        # migracion_19_20: payment.provider.state was removed in Odoo 20; the mode is derived from active + is_live.
        old_states = {record.id: record._get_multisafepay_state() for record in self}
        old_api_keys = {record.id: record.multisafepay_api_key for record in self}

        result = super().write(vals)

        multisafepay_records = self.filtered(lambda r: r.code == "multisafepay")

        for record in multisafepay_records:
            old_state = old_states.get(record.id)
            old_api_key = old_api_keys.get(record.id)
            new_state = record._get_multisafepay_state()
            new_api_key = record.multisafepay_api_key

            state_changed = old_state != new_state
            api_key_changed = (
                "multisafepay_api_key" in vals and old_api_key != new_api_key
            )

            try:
                if state_changed or api_key_changed:
                    record._on_multisafepay_config_changed(
                        old_state,
                        new_state,
                        state_changed,
                        new_api_key,
                        api_key_changed,
                    )
            except Exception as e:
                _logger.error(
                    f"Error in MultiSafepay configuration change handling: {e}"
                )

        return result

    # ===================================
    # COMPUTE METHODS (ODOO)
    # ===================================

    @api.depends("company_id")
    def _compute_multisafepay_tax_rounding_method(self):
        """Expose the provider company's tax rounding method when `account` is installed."""
        for provider in self:
            provider.multisafepay_tax_rounding_method = getattr(
                provider.company_id, "tax_calculation_rounding_method", False
            )

    def _compute_feature_support_fields(self):
        """Override to define MultiSafepay-specific feature support.

        Configures which payment features are supported by MultiSafepay:

        - Express checkout: Enabled
        - Manual capture: Full amount only
        - Refunds: Partial refunds supported
        - Tokenization: Enabled for recurring payments

        :return: None
        """

        super()._compute_feature_support_fields()
        self.filtered(lambda p: p.code == "multisafepay").update(
            {
                "support_express_checkout": True,
                "support_manual_capture": "full_only",
                "support_refund": "partial",
                "support_tokenization": True,
            }
        )

    # ===================================
    # BUSINESS METHODS (ODOO)
    # ===================================

    def _get_supported_currencies(self):
        """Override of `payment` to return supported currencies for MultiSafepay.

        Filters the parent method's currency list to only include currencies
        supported by the MultiSafepay payment provider (defined in const.SUPPORTED_CURRENCIES).

        :return: res.currency records containing only MultiSafepay-supported currencies
        :rtype: recordset
        """

        supported_currencies = super()._get_supported_currencies()
        if self.code == "multisafepay":
            supported_currencies = supported_currencies.filtered(
                lambda c: c.name in const.SUPPORTED_CURRENCIES
            )
        return supported_currencies

    # migracion_19_20: payment.method._get_compatible_payment_methods was removed in Odoo 20; this hook replaces it.
    def _find_available_payment_methods(
        self,
        partner_id,
        *,
        currency_id=None,
        force_tokenization=False,
        is_express_checkout=False,
        report=None,
        **kwargs,
    ):
        """Override of `payment` to apply the MultiSafepay amount and BNPL filters.

        :param int partner_id: The partner making the payment, as a `res.partner` id
        :param int currency_id: The payment currency, as a `res.currency` id
        :param bool force_tokenization: Whether payment methods must support tokenization
        :param bool is_express_checkout: Whether payment methods must support express checkout
        :param dict report: The report into which availability statuses are to be logged
        :param dict kwargs: The payment context (sale_order_id, etc.)
        :return: The available payment methods
        :rtype: recordset of `payment.method`
        """

        payment_methods = super()._find_available_payment_methods(
            partner_id,
            currency_id=currency_id,
            force_tokenization=force_tokenization,
            is_express_checkout=is_express_checkout,
            report=report,
            **kwargs,
        )
        return payment_methods._apply_multisafepay_filters(report=report, **kwargs)

    # ===================================
    # ACTION METHODS (ODOO)
    # ===================================

    def pull_merchant_payment_methods(self):
        """Manual sync trigger for merchant payment methods.

        This is a button action that triggers the full sync process from the API.
        It calls _fetch_merchant_payment_methods() to perform the actual sync.

        :return: None
        """

        self._fetch_merchant_payment_methods()
        _logger.debug("MultiSafepay payment methods sync completed")

    # ===================================
    # MULTISAFEPAY - Configuration
    # ===================================

    def _get_multisafepay_state(self):
        """Return the provider mode: 'disabled', 'test' or 'enabled' (live).

        :return: The mode of the provider
        :rtype: str
        """
        # migracion_19_20: payment.provider.state was removed in Odoo 20; the mode is derived from active + is_live.
        self.ensure_one()
        if not self.active:
            return "disabled"
        return "enabled" if self.is_live else "test"

    def _on_multisafepay_config_changed(
        self, old_state, new_state, state_changed, new_api_key, api_key_changed
    ):
        """Handle MultiSafepay configuration changes (state and/or API key).

        This method processes state and API key changes to:

        - Clean up payment methods when provider is disabled
        - Sync payment methods when provider is enabled/test with valid API key
        - Avoid duplicate operations when both state and API key change simultaneously

        :param old_state: Previous provider state
        :param new_state: New provider state ('enabled', 'test', 'disabled')
        :param state_changed: Whether the state field changed
        :param new_api_key: New API key value
        :param api_key_changed: Whether the API key field changed
        :return: None
        """

        self.ensure_one()

        if new_state == "disabled":
            self._on_disable_deactivate_all_methods()
            return

        mode_label = "PRODUCTION" if new_state == "enabled" else "TEST"

        if state_changed and api_key_changed:
            _logger.debug(
                f"MultiSafepay provider {self.name}: state changed {old_state} → {new_state} "
                f"and API key changed in {mode_label} environment"
            )
        elif state_changed:
            _logger.debug(
                f"MultiSafepay provider {self.name}: state changed {old_state} → {new_state}"
            )
        elif api_key_changed:
            _logger.debug(f"MultiSafepay API key changed for {mode_label} environment")

        if new_state in ["enabled", "test"]:
            try:
                if new_api_key:
                    self._fetch_merchant_payment_methods()
                else:
                    _logger.debug(
                        f"No API key found. Please configure your API key to fetch payment methods in {mode_label} environment."
                    )
            except Exception as e:
                _logger.error(f"Error syncing: {e}")

    def get_multisafepay_sdk(self):
        """Get MultiSafepay SDK instance for API operations.

        Creates an SDK client configured with the provider's API key and environment
        (production or test mode based on provider mode).

        :return: Configured MultiSafepay SDK instance for making API requests
        :rtype: Sdk
        """

        custom_session = _get_requests_session()
        transport = RequestsTransport(session=custom_session)

        # migracion_19_20: state == "enabled" is now active and is_live (see _get_multisafepay_state).
        return Sdk(
            api_key=self.multisafepay_api_key,
            is_production=(self._get_multisafepay_state() == "enabled"),
            transport=transport,
        )

    # ===================================
    # MULTISAFEPAY - Synchronization
    # ===================================

    def _on_sync_deactivate_unavailable_payment_method_codes(
        self, synced_payment_method_codes
    ):
        """Deactivate payment methods no longer available in API.

        When a payment method is no longer returned by the MultiSafepay API,
        it is deactivated to preserve transaction history.

        :param synced_payment_method_codes: Set of payment method codes currently returned by API
        :type synced_payment_method_codes: set
        :return: None
        """

        self.ensure_one()

        all_provider_methods = (
            self.env["payment.method"]
            .with_context(active_test=False)
            .search(
                [
                    # migracion_19_20: payment.method.provider_ids (m2m) became provider_id (m2o).
                    ("provider_id", "=", self.id),
                    ("code", "=like", f"{const.PAYMENT_METHOD_PREFIX}%"),
                ]
            )
        )

        unavailable_payment_method_codes = all_provider_methods.filtered(
            lambda m: m.code not in synced_payment_method_codes
        )

        if not unavailable_payment_method_codes:
            return

        unavailable_payment_method_codes.write({"active": False})

        _logger.debug(
            f"Deactivated {len(unavailable_payment_method_codes)} unavailable payment methods:"
        )
        for method in unavailable_payment_method_codes:
            _logger.debug(f"  - {method.name} (code: {method.code})")

    def _on_disable_deactivate_all_methods(self):
        """Deactivate all payment methods when provider is disabled.

        When the MultiSafepay provider is disabled, all associated payment methods
        are deactivated to prevent their use while preserving transaction history.

        :return: None
        """

        self.ensure_one()

        _logger.debug(
            "MultiSafepay provider disabled - deactivating all associated payment methods"
        )

        # migracion_19_20: payment.method.provider_ids (m2m) became provider_id (m2o).
        multisafepay_methods = (
            self.env["payment.method"]
            .with_context(active_test=False)
            .search([("provider_id", "=", self.id)])
        )

        if not multisafepay_methods:
            _logger.debug("No payment methods found for this MultiSafepay provider")
            return

        try:
            multisafepay_methods.write({"active": False})
            deactivated_count = len(multisafepay_methods)

            _logger.debug(f"Deactivated {deactivated_count} payment methods:")
            for method in multisafepay_methods:
                _logger.debug(f"  - {method.name} (code: {method.code})")

            return

        except Exception as e:
            _logger.error(f"Error deactivating methods: {e}")

    def _fetch_merchant_payment_methods(self):
        """Sync merchant payment methods from MultiSafepay API.

        This method:

        - Fetches available payment methods (gateways and brands) from the API
        - Creates new methods or updates existing ones preserving user configurations
        - Associates methods with this provider
        - Removes unavailable methods that are no longer in the API

        .. note::
            User configurations like 'active' status are preserved on updates.

        :return: None (Logs sync results: count of new and updated methods)
        """

        self.ensure_one()

        _logger.debug("Syncing merchant payment methods")

        if not self.multisafepay_api_key:
            _logger.warning("No API key found. Please configure your API key first.")
            return

        try:
            multisafepay_sdk = self.get_multisafepay_sdk()
            gateway_manager = multisafepay_sdk.get_payment_method_manager()
            custom_response = gateway_manager.get_payment_methods()
            gateways = custom_response.get_data()
            if not gateways or len(gateways) == 0:
                _logger.warning("No payment methods found")
                return

            # Track codes from API to identify unavailable methods later
            synced_payment_method_codes = set()

            count_new = 0
            count_updated = 0
            payment_method = self.env["payment.method"]

            for gateway in gateways:
                multisafepay_code = gateway.id.lower()
                unique_code = self._map_multisafepay_to_odoo_code(multisafepay_code)
                _logger.debug(
                    "Mapping MultiSafepay '%s' to Odoo code '%s'",
                    multisafepay_code,
                    unique_code,
                )
                synced_payment_method_codes.add(unique_code)

                # Prepare values that can be safely updated
                country_ids = self._get_country_ids(gateway.allowed_countries)
                currency_ids = self._get_currency_ids(gateway.allowed_currencies)

                # migracion_19_20: methods belong to one provider in Odoo 20, so only this provider's methods are matched.
                existing = payment_method.with_context(active_test=False).search(
                    [("provider_id", "=", self.id), ("code", "=", unique_code)],
                    limit=1,
                )

                # Values that are ALWAYS updated from API
                api_vals = {
                    "name": gateway.name or gateway.id,
                    "code": unique_code,
                    "support_refund": "partial",
                }

                # New methods are disabled by default
                creation_only_vals = {
                    "active": False,
                    "provider_id": self.id,
                }

                # Optional values from API (update if present)
                if gateway.allowed_amount:
                    if gateway.allowed_amount.min:
                        min_decimal = parse_decimal(
                            gateway.allowed_amount.min, default=None
                        )
                        if min_decimal is not None and min_decimal >= 0:
                            api_vals["minimum_amount"] = float(
                                min_decimal / Decimal("100")
                            )
                    if gateway.allowed_amount.max:
                        max_decimal = parse_decimal(
                            gateway.allowed_amount.max, default=None
                        )
                        if max_decimal is not None and max_decimal >= 0:
                            api_vals["maximum_amount"] = float(
                                max_decimal / Decimal("100")
                            )

                if country_ids:
                    api_vals["supported_country_ids"] = [(6, 0, country_ids)]

                if currency_ids:
                    api_vals["supported_currency_ids"] = [(6, 0, currency_ids)]

                if gateway.icon_urls and gateway.icon_urls.large:
                    gateway_image = _get_image_binary(url=gateway.icon_urls.large)
                    if gateway_image:
                        api_vals["image"] = gateway_image

                if not existing:
                    # migracion_19_20: payment.method.image is required in Odoo 20, so fall back to the module icon.
                    if "image" not in api_vals:
                        api_vals["image"] = _get_default_payment_method_image()
                    # Use all values: api_vals and creation_only_vals
                    main_method = payment_method.create(
                        {**api_vals, **creation_only_vals}
                    )
                    count_new += 1
                else:
                    existing.write(api_vals)
                    main_method = existing
                    count_updated += 1

                for brand in gateway.brands:
                    if not brand.id:
                        continue

                    multisafepay_brand_code = brand.id.lower()
                    brand_code = self._map_multisafepay_to_odoo_code(
                        multisafepay_brand_code
                    )
                    synced_payment_method_codes.add(brand_code)

                    # migracion_19_20: same provider-scoped lookup as for the gateway above.
                    existing_brand = payment_method.with_context(
                        active_test=False
                    ).search(
                        [("provider_id", "=", self.id), ("code", "=", brand_code)],
                        limit=1,
                    )

                    # Values that are ALWAYS updated from API
                    brand_api_vals = {
                        "name": brand.name or brand.id,
                        "code": brand_code,
                        "primary_payment_method_id": main_method.id,
                        "support_refund": "partial",
                    }

                    # Brands are inactive by default when created
                    brand_creation_vals = {
                        "active": False,
                        "provider_id": self.id,
                    }

                    if brand.icon_urls and brand.icon_urls.large:
                        brand_image = _get_image_binary(brand.icon_urls.large)
                        if brand_image:
                            brand_api_vals["image"] = brand_image

                    brand_currency_ids = self._get_currency_ids(
                        gateway.allowed_currencies
                    )
                    if brand_currency_ids:
                        brand_api_vals["supported_currency_ids"] = [
                            (6, 0, brand_currency_ids)
                        ]

                    brand_country_ids = self._get_country_ids(brand.allowed_countries)
                    if brand_country_ids:
                        brand_api_vals["supported_country_ids"] = [
                            (6, 0, brand_country_ids)
                        ]

                    if not existing_brand:
                        # migracion_19_20: payment.method.image is required in Odoo 20, so fall back to the module icon.
                        if "image" not in brand_api_vals:
                            brand_api_vals["image"] = (
                                _get_default_payment_method_image()
                            )
                        brand_method = payment_method.create(
                            {**brand_api_vals, **brand_creation_vals}
                        )
                        count_new += 1
                        _logger.debug(
                            f"Created new brand: {brand_method.name} (code: {brand_method.code})"
                        )

                    else:
                        existing_brand.write(brand_api_vals)
                        _logger.debug(f"Updated brand: {existing_brand.name}")

                        count_updated += 1

            self._on_sync_deactivate_unavailable_payment_method_codes(
                synced_payment_method_codes
            )

            _logger.debug(
                f"Successfully synchronized {count_new} new methods, {count_updated} methods updated"
            )

        except Exception as e:
            _logger.error("Error loading payment methods: %s", e)

    # ===================================
    # MULTISAFEPAY - Helpers
    # ===================================

    def _get_country_ids(self, country_codes):
        """Convert ISO country codes to Odoo country record IDs.

        :param country_codes: List of ISO 3166-1 alpha-2 country codes (e.g., ['US', 'GB'])
        :return: List of res.country record IDs matching the provided codes
        :rtype: list
        """

        if not country_codes:
            return []

        all_countries = self.env["res.country"].search([])
        country_map = {c.code: c.id for c in all_countries}
        return [country_map[code] for code in country_codes if code in country_map]

    def _get_currency_ids(self, currency_codes):
        """Convert ISO currency codes to Odoo currency record IDs.

        Searches for currencies regardless of their active status to support
        temporarily inactive currencies that may be reactivated.

        :param currency_codes: List of ISO 4217 currency codes (e.g., ['EUR', 'USD'])
        :return: List of res.currency record IDs matching the provided codes
        :rtype: list
        """

        if not currency_codes:
            return []

        all_currencies = (
            self.env["res.currency"].with_context(active_test=False).search([])
        )
        currency_map = {c.name: c.id for c in all_currencies}
        return [currency_map[code] for code in currency_codes if code in currency_map]

    def _map_multisafepay_to_odoo_code(self, multisafepay_code):
        """Map MultiSafepay payment method code to Odoo code with multisafepay_ prefix.

        :param multisafepay_code: Payment method code from MultiSafepay (e.g., 'MISTERCASH', 'mistercash')
        :return: Odoo code with multisafepay_ prefix (e.g., 'multisafepay_mistercash')
        :rtype: str
        """

        if not multisafepay_code:
            return ""

        msp_code_lower = multisafepay_code.lower()
        return f"{const.PAYMENT_METHOD_PREFIX}{msp_code_lower}"

    def _map_odoo_to_multisafepay_code(self, odoo_code):
        """Map Odoo payment method code to MultiSafepay code, handling multisafepay_ prefix.

        :param odoo_code: Odoo internal payment method code (e.g., 'multisafepay_mistercash')
        :return: MultiSafepay code in uppercase (e.g., 'MISTERCASH')
        :rtype: str
        """

        if not odoo_code:
            return ""

        clean_code = odoo_code
        if odoo_code.startswith(const.PAYMENT_METHOD_PREFIX):
            clean_code = odoo_code[len(const.PAYMENT_METHOD_PREFIX) :]

        return clean_code.upper()
