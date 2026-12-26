# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import UserError
from odoo.tools import float_compare


class Oil(models.Model):
    _name = 'spike.oil'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Spike Oil'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(default=True, tracking=True, index=True)
    name = fields.Char(string='Oil Name', required=True, tracking=True)
    image = fields.Binary(string='Oil Image')
    base_oil = fields.Char(string='Base Oil', tracking=True)
    notes = fields.Text(string='Notes', tracking=True)

    receipt_ids = fields.One2many('spike.receipt', 'oil_id', string='Oil Receipts')
    outbound_ids = fields.One2many('spike.outbound', 'oil_id', string='Oil Outbounds')
    manufacture_ids = fields.One2many('spike.manufacture', 'oil_id', string='Manufacture Orders')
    product_ids = fields.One2many('spike.product', 'oil_id', string='Products')

    weight = fields.Float(string='Default Weight per Unit (kg)', digits=(12, 4), tracking=True)

    stock = fields.Float(string='Physical Stock (kg)', compute='_compute_stock', digits=(12, 4), store=True, default=0.0)
    reserved_stock = fields.Float(string='Reserved Stock (kg)', compute='_compute_stock', digits=(12, 4), store=True, default=0.0)
    available_stock = fields.Float(
        string='Available / Net Stock (kg)',
        compute='_compute_stock',
        digits=(12, 4),
        store=True,
        default=0.0,
    )
    shortage_qty = fields.Float(
        string='Shortage (kg)',
        compute='_compute_stock',
        digits=(12, 4),
        store=True,
        default=0.0,
    )
    has_shortage = fields.Boolean(
        string='Has Shortage',
        compute='_compute_stock',
        store=True,
        default=False,
        index=True,
    )

    @api.depends(
        'receipt_ids.weight',
        'receipt_ids.active',
        'outbound_ids.weight',
        'outbound_ids.active',
        'manufacture_ids.consumable_oil',
        'manufacture_ids.still_req_oil',
        'manufacture_ids.state',
        'manufacture_ids.active',
    )
    def _compute_stock(self):
        existing = self.filtered('id')
        receipts_map = {}
        outbounds_map = {}
        consumed_map = {}
        reserved_map = {}

        if existing:
            o_ids = existing.ids

            for oil, total in self.env['spike.receipt']._read_group(
                domain=[('oil_id', 'in', o_ids), ('active', '=', True)],
                groupby=['oil_id'],
                aggregates=['weight:sum'],
            ):
                if oil:
                    receipts_map[oil.id] = float(total or 0.0)

            for oil, total in self.env['spike.outbound']._read_group(
                domain=[('oil_id', 'in', o_ids), ('active', '=', True)],
                groupby=['oil_id'],
                aggregates=['weight:sum'],
            ):
                if oil:
                    outbounds_map[oil.id] = float(total or 0.0)

            # المسحوب فعلياً يُخصم دائماً حتى للأوامر المؤرشفة
            for oil, total in self.env['spike.manufacture'].with_context(active_test=False)._read_group(
                domain=[('oil_id', 'in', o_ids)],
                groupby=['oil_id'],
                aggregates=['consumable_oil:sum'],
            ):
                if oil:
                    consumed_map[oil.id] = float(total or 0.0)

            # المحجوز يُحسب للأوامر النشطة غير المنتهية فقط
            for oil, total in self.env['spike.manufacture']._read_group(
                domain=[('oil_id', 'in', o_ids), ('active', '=', True), ('state', '!=', 'done')],
                groupby=['oil_id'],
                aggregates=['still_req_oil:sum'],
            ):
                if oil:
                    reserved_map[oil.id] = float(total or 0.0)

        for oil in self:
            total_receipts = receipts_map.get(oil.id, 0.0)
            total_outbounds = outbounds_map.get(oil.id, 0.0)
            total_consumed = consumed_map.get(oil.id, 0.0)
            total_reserved = reserved_map.get(oil.id, 0.0)

            physical = round(total_receipts - total_consumed - total_outbounds, 4)
            reserved = round(total_reserved, 4)
            if float_compare(physical, 0.0, precision_digits=4) == 0:
                physical = 0.0
            if float_compare(reserved, 0.0, precision_digits=4) == 0:
                reserved = 0.0

            net_available = round(physical - reserved, 4)
            if float_compare(net_available, 0.0, precision_digits=4) == 0:
                net_available = 0.0

            is_short = float_compare(net_available, 0.0, precision_digits=4) < 0
            oil.stock = physical
            oil.reserved_stock = reserved
            oil.available_stock = net_available
            oil.shortage_qty = round(abs(net_available), 4) if is_short else 0.0
            oil.has_shortage = is_short

    def unlink(self):
        Receipt = self.env['spike.receipt'].with_context(active_test=False)
        Outbound = self.env['spike.outbound'].with_context(active_test=False)
        Manufacture = self.env['spike.manufacture'].with_context(active_test=False)
        Product = self.env['spike.product'].with_context(active_test=False)
        for oil in self:
            if (
                Receipt.search_count([('oil_id', '=', oil.id)], limit=1)
                or Outbound.search_count([('oil_id', '=', oil.id)], limit=1)
                or Manufacture.search_count([('oil_id', '=', oil.id)], limit=1)
                or Product.search_count([('oil_id', '=', oil.id)], limit=1)
            ):
                raise UserError(_(
                    'لا يمكن حذف الزيت "%s" لارتباطه بحركات وارد أو صادر أو منتجات أو أوامر تصنيع (بما فيها المؤرشفة). يمكنك أرشفته بدلاً من الحذف.'
                ) % oil.display_name)
        return super().unlink()