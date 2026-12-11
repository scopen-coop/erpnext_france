# Copyright (c) 2023, Scopen and contributors
# For license information, please see license.txt
import frappe
from erpnext import is_perpetual_inventory_enabled
from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
from erpnext.accounts.general_ledger import merge_similar_entries
from erpnext.accounts.utils import get_account_currency
from erpnext.assets.doctype.asset.depreciation import (
	depreciate_asset,
	get_gl_entries_on_asset_disposal,
	get_gl_entries_on_asset_regain,
	reset_depreciation_schedule,
	reverse_depreciation_entry_made_after_disposal,
)
from erpnext.controllers.accounts_controller import validate_account_head
from frappe import _
from frappe.utils import cint, flt

from erpnext_france.controllers.accounts_controller import (
	make_exchange_gain_loss_gl_entries,
)
from erpnext_france.controllers.accounts_controller import (
	update_against_document_in_jv as france_update_against_document_in_jv,
)


class SalesInvoiceFrance(SalesInvoice):
	def update_against_document_in_jv(self):
		"""Allocate erpnext_france down payments; called by ERPNext's on_submit."""
		france_update_against_document_in_jv(self)

	def _validate(self):
		super()._validate()

	def set_payment_schedule(self):
		import erpnext.controllers.accounts_controller as ac

		from erpnext_france.controllers.party import get_payment_term_details as our_get_payment_term_details

		original = ac.get_payment_term_details
		ac.get_payment_term_details = our_get_payment_term_details
		try:
			super().set_payment_schedule()
		finally:
			ac.get_payment_term_details = original

	def validate(self):
		super().validate()

		if (
			cint(self.is_down_payment_invoice)
			and len(list(set([x.sales_order for x in self.get("items")]))) > 1
		):
			frappe.throw(_("Down payment invoices can only be made against a single sales order."))

		self.validate_down_payment_advances()

		for item in self.get("items"):
			validate_account_head(
				item.idx,
				item.income_account,
				self.company,
				_("Income", context="Account Validation"),
			)

	def validate_down_payment_advances(self):
		for advance in self.get("advances"):
			if (
				flt(advance.allocated_amount) <= flt(advance.advance_amount)
				and advance.reference_type == "Payment Entry"
				and cint(advance.is_down_payment)
			):
				advance.allocated_amount = advance.advance_amount

	def make_down_payment_final_invoice_entries(self, gl_entries):
		# In the case of a down payment with multiple payments, associated entries of
		# the gl_entries list would be credited/debited multiple times if we didn't make
		# sure that the pair of GL Entry was not already processed.
		handled_down_payment_entries: set[str] = set()

		for d in self.get("advances"):
			if (
				flt(d.allocated_amount) <= 0
				or d.reference_type != "Payment Entry"
				or not cint(d.is_down_payment)
			):
				continue

			payment_entry = frappe.get_doc(d.reference_type, d.reference_name)
			down_payment_entries = []
			gl_entry = frappe.qb.DocType("GL Entry")

			for ref in payment_entry.references:
				down_payment_entries.extend(
					(
						frappe.qb.from_(gl_entry)
						.select(
							"name",
							"account",
							"against",
							"debit",
							"debit_in_account_currency",
							"credit",
							"credit_in_account_currency",
						)
						.where(gl_entry.voucher_type == ref.reference_doctype)
						.where(gl_entry.voucher_no == ref.reference_name)
						.where(gl_entry.is_cancelled == 0)
						.for_update()
					).run(as_dict=1)
				)

			down_payment_accounts = [
				entry["against"] for entry in down_payment_entries if entry["account"] == self.debit_to
			]

			for down_payment_entry in down_payment_entries:
				if down_payment_entry["account"] in down_payment_accounts and not [
					x for x in gl_entries if x["account"] == down_payment_entry["account"]
				]:
					gl_entries.append(
						self.get_gl_dict(
							{
								"account": down_payment_entry["account"],
								"against": down_payment_entry["account"],
								"party_type": "Customer",
								"party": self.customer,
								"accounting_journal": self.accounting_journal,
							},
							self.currency,
						)
					)

			for down_payment_entry in down_payment_entries:
				if down_payment_entry["name"] in handled_down_payment_entries:
					# Skip this down payment entry if it has already been handled,
					# possibly for a previous payment entry.
					continue

				handled_down_payment_entries.add(down_payment_entry["name"])

				for gl_entry in gl_entries:
					if gl_entry["account"] != down_payment_entry["account"]:
						continue
					if gl_entry["account"] not in down_payment_accounts:
						gl_entry["debit"] -= down_payment_entry["debit"]
						gl_entry["debit_in_account_currency"] -= down_payment_entry[
							"debit_in_account_currency"
						]
						gl_entry["credit"] -= down_payment_entry["credit"]
						gl_entry["credit_in_account_currency"] -= down_payment_entry[
							"credit_in_account_currency"
						]
					else:
						gl_entry["debit"] += down_payment_entry["credit"]
						gl_entry["debit_in_account_currency"] += down_payment_entry[
							"credit_in_account_currency"
						]

	def get_gl_entries(self, warehouse_account=None):
		gl_entries = []

		self.make_customer_gl_entry(gl_entries)

		self.make_tax_gl_entries(gl_entries)
		make_exchange_gain_loss_gl_entries(self, gl_entries)
		self.make_internal_transfer_gl_entries(gl_entries)

		self.make_item_gl_entries(gl_entries)
		self.make_discount_gl_entries(gl_entries)

		self.make_down_payment_final_invoice_entries(gl_entries)

		# merge gl entries before adding pos entries
		gl_entries = merge_similar_entries(gl_entries)

		self.make_loyalty_point_redemption_gle(gl_entries)
		self.make_pos_gl_entries(gl_entries)

		self.make_write_off_gl_entry(gl_entries)
		self.make_gle_for_rounding_adjustment(gl_entries)

		return gl_entries

	def make_item_gl_entries(self, gl_entries):
		# income account gl entries
		enable_discount_accounting = cint(
			frappe.db.get_single_value("Selling Settings", "enable_discount_accounting")
		)

		for item in self.get("items"):
			if not flt(item.base_net_amount, item.precision("base_net_amount")):
				continue

			if item.is_fixed_asset:
				asset = self.get_asset(item)

				if self.is_return:
					fixed_asset_gl_entries = get_gl_entries_on_asset_regain(
						asset,
						item.base_net_amount,
						item.finance_book,
						self.get("doctype"),
						self.get("name"),
					)
					asset.db_set("disposal_date", None)

					if asset.calculate_depreciation:
						posting_date = frappe.db.get_value(
							"Sales Invoice", self.return_against, "posting_date"
						)
						reverse_depreciation_entry_made_after_disposal(asset, posting_date)
						reset_depreciation_schedule(asset, self.posting_date)

				else:
					if asset.calculate_depreciation:
						depreciate_asset(asset, self.posting_date)
						asset.reload()

					fixed_asset_gl_entries = get_gl_entries_on_asset_disposal(
						asset,
						item.base_net_amount,
						item.finance_book,
						self.get("doctype"),
						self.get("name"),
					)
					asset.db_set("disposal_date", self.posting_date)

				for gle in fixed_asset_gl_entries:
					gle["against"] = self.customer
					gle["accounting_journal"] = self.accounting_journal
					gl_entries.append(self.get_gl_dict(gle, item=item))

				self.set_asset_status(asset)

			elif not self.is_internal_transfer():
				income_account = (
					item.income_account
					if (not item.enable_deferred_revenue or self.is_return or self.is_down_payment_invoice)
					else item.deferred_revenue_account
				)
				amount, base_amount = self.get_amount_and_base_amount(item, enable_discount_accounting)

				account_currency = get_account_currency(income_account)
				gl_dict = self.get_gl_dict(
					{
						"account": income_account,
						"against": self.customer,
						"credit": flt(base_amount, item.precision("base_net_amount")),
						"credit_in_account_currency": (
							flt(base_amount, item.precision("base_net_amount"))
							if account_currency == self.company_currency
							else flt(amount, item.precision("net_amount"))
						),
						"cost_center": item.cost_center,
						"project": item.project or self.project,
						"remarks": item.get("remarks")
						or f'{_("Item")}: {item.qty} {item.item_code} - {_(item.uom)} / {_("Customer")}: {self.customer}',
						"accounting_journal": self.accounting_journal,
					},
					account_currency,
					item=item,
				)

				# if self.is_down_payment_invoice:
				# 	gl_dict.update({"party_type": "Customer", "party": self.customer})

				gl_entries.append(gl_dict)

		# expense account gl entries
		if cint(self.update_stock) and is_perpetual_inventory_enabled(self.company):
			gl_entries += super(SalesInvoice, self).get_gl_entries()

	def validate_due_date(self):
		if self.get("is_pos"):
			return
		from frappe.utils import getdate

		from erpnext_france.controllers.party import validate_due_date as validate_due_date_france

		posting_date = self.posting_date
		if frappe.flags.in_import and getdate(self.due_date) < getdate(posting_date):
			self.due_date = posting_date
		elif self.doctype == "Sales Invoice":
			if not self.due_date:
				frappe.throw(_("Due Date is mandatory"))
			validate_due_date_france(
				posting_date, self.due_date, None, self.payment_terms_template, self.doctype
			)

	def validate_invoice_documents_schedule(self):
		if (
			self.is_return
			or (self.doctype == "Purchase Invoice" and self.is_paid)
			or (self.doctype == "Sales Invoice" and self.is_pos)
			or self.get("is_opening") == "Yes"
		):
			self.payment_terms_template = ""
			self.payment_schedule = []
		if self.is_return:
			return
		self.validate_payment_schedule_dates()
		self.set_payment_schedule()

		# PATCH: BUG ERPNEXT
		from frappe.utils import getdate

		for ps in self.get("payment_schedule"):
			if ps.due_date and isinstance(ps.due_date, str):
				ps.due_date = getdate(ps.due_date)

		self.set_due_date()
		if not self.get("ignore_default_payment_terms_template"):
			self.validate_payment_schedule_amount()
			self.validate_due_date()
		self.validate_advance_entries()
