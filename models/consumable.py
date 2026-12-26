# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import UserError


class Consumable(models.Model):
    _name = 'spike.consumable'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Spike Consumable'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(default=True, tracking=True, index=True)
    name = fields.Char(string='Name', required=True, tracking=True)
    image = fields.Binary(string='Image')
    ctype = fields.Selection([
        ('cartoon', 'Cartoon'),
        ('plastic', 'Plastic'),
        ('sticker', 'Sticker'),
        ('cap', 'Cap'),
        ('foil', 'Foil'),
        ('oils', 'Oil & Mixes'),
        ('other', 'Other'),
    ], string='Type', required=True, tracking=True, index=True)

    receipt_ids = fields.One2many('spike.receipt', 'consumable_id', string='Receipts')
    outbound_ids = fields.One2many('spike.outbound', 'consumable_id', string='Outbounds')
    manufacture_consumable_ids = fields.One2many(
        'spike.manufacture.consumable',
        'consumable_id',
        string='Manufacture Consumables',
    )

    stock = fields.Integer(string='Physical Stock', compute='_compute_stock_quantity', store=True, default=0)
    reserved_stock = fields.Integer(string='Reserved Stock', compute='_compute_stock_quantity', store=True, default=0)
    available_stock = fields.Integer(string='Available / Net Stock', compute='_compute_stock_quantity', store=True, default=0)

    shortage_qty = fields.Integer(
        string='Shortage Qty',
        compute='_compute_stock_quantity',
        store=True,
        default=0,
    )
    has_shortage = fields.Boolean(
        string='Has Shortage',
        compute='_compute_stock_quantity',
        store=True,
        default=False,
        index=True,
    )

    notes = fields.Text(string='Notes', tracking=True)

    @api.depends(
        'receipt_ids.amount',
        'receipt_ids.active',
        'outbound_ids.amount',
        'outbound_ids.active',
        'manufacture_consumable_ids.consumable_quantity',
        'manufacture_consumable_ids.package_consumable',
        'manufacture_consumable_ids.manufacture_id.state',
        'manufacture_consumable_ids.manufacture_id.active',
        'manufacture_consumable_ids.manufacture_id.q_finished',
    )
    def _compute_stock_quantity(self):
        existing = self.filtered('id')
        receipts_map = {}
        outbounds_map = {}
        used_map = {}
        reserved_map = {}

        if existing:
            c_ids = existing.ids

            # 1. تجميع الوارد النشط من SQL دفعة واحدة
            for consumable, total in self.env['spike.receipt']._read_group(
                domain=[('consumable_id', 'in', c_ids), ('active', '=', True)],
                groupby=['consumable_id'],
                aggregates=['amount:sum'],
            ):
                if consumable:
                    receipts_map[consumable.id] = float(total or 0.0)

            # 2. تجميع الصادر النشط من SQL دفعة واحدة
            for consumable, total in self.env['spike.outbound']._read_group(
                domain=[('consumable_id', 'in', c_ids), ('active', '=', True)],
                groupby=['consumable_id'],
                aggregates=['amount:sum'],
            ):
                if consumable:
                    outbounds_map[consumable.id] = float(total or 0.0)

            # 3. الاستهلاك الفعلي يُخصم دائماً (حتى للأوامر المؤرشفة)، والمحجوز للنشط غير المنتهي فقط
            all_mfg_lines = self.env['spike.manufacture.consumable'].with_context(active_test=False).search([
                ('consumable_id', 'in', c_ids),
            ])
            for line in all_mfg_lines:
                c_id = line.consumable_id.id
                mfg = line.manufacture_id
                produced_used = (mfg.q_finished or 0) * (line.package_consumable or 0)
                used_map[c_id] = used_map.get(c_id, 0) + produced_used

                if mfg.active and mfg.state != 'done':
                    rem_reserved = max(0, (line.consumable_quantity or 0) - produced_used)
                    reserved_map[c_id] = reserved_map.get(c_id, 0) + rem_reserved

        for consumable in self:
            total_receipts = receipts_map.get(consumable.id, 0.0)
            total_outbounds = outbounds_map.get(consumable.id, 0.0)
            total_produced_used = used_map.get(consumable.id, 0)
            total_reserved = reserved_map.get(consumable.id, 0)

            physical = int(round(total_receipts - total_produced_used - total_outbounds))
            reserved = int(round(total_reserved))
            net_available = physical - reserved

            consumable.stock = physical
            consumable.reserved_stock = reserved
            consumable.available_stock = net_available
            consumable.shortage_qty = max(0, -net_available)
            consumable.has_shortage = (net_available < 0)

    def unlink(self):
        Receipt = self.env['spike.receipt'].with_context(active_test=False)
        Outbound = self.env['spike.outbound'].with_context(active_test=False)
        MfgLine = self.env['spike.manufacture.consumable'].with_context(active_test=False)
        for consumable in self:
            if (
                Receipt.search_count([('consumable_id', '=', consumable.id)], limit=1)
                or Outbound.search_count([('consumable_id', '=', consumable.id)], limit=1)
                or MfgLine.search_count([('consumable_id', '=', consumable.id)], limit=1)
            ):
                raise UserError(_(
                    'لا يمكن حذف المستهلك "%s" لارتباطه بحركات وارد أو صادر أو أوامر تصنيع (بما فيها المؤرشفة). يمكنك أرشفته بدلاً من الحذف.'
                ) % consumable.display_name)
        return super().unlink()