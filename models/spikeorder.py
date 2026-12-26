# -*- coding: utf-8 -*-
from odoo import models, fields, api


class SpikeOrder(models.Model):
    _name = 'spike.spikeorder'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Spike Order'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(default=True, tracking=True, index=True)
    contact_id = fields.Many2one('spike.contact', string='Contact', tracking=True, index=True)
    consumable_id = fields.Many2one('spike.consumable', string='Consumable', tracking=True, index=True)

    receipt_ids = fields.One2many('spike.receipt', 'spikeorder_ids', string='Receipts', tracking=True)
    name = fields.Char(string='Consumable Name', required=True, tracking=True)
    image = fields.Binary(string='Image')

    shortage = fields.Integer(
        string='Inventory Net Balance',
        compute='_compute_inventory_metrics',
        store=True,
        readonly=True,
        tracking=True,
    )
    consumable_type = fields.Selection(
        [
            ('cartoon', 'Cartoon'),
            ('plastic', 'Plastic'),
            ('sticker', 'Sticker'),
            ('cap', 'Cap'),
            ('foil', 'Foil'),
            ('oils', 'Oil & Mixes'),
            ('other', 'Other'),
        ],
        string='Consumable Type',
        compute='_compute_inventory_metrics',
        store=True,
        readonly=True,
    )

    total_order_unit = fields.Integer(string='Total Required Units', required=True, tracking=True)
    total_order_received = fields.Integer(string='Total Received Units', compute='_compute_total_orders', store=True, tracking=True)
    total_order_remaining = fields.Integer(string='Total Remaining Units', compute='_compute_total_orders', store=True, tracking=True)

    @api.onchange('consumable_id')
    def _onchange_consumable_id(self):
        if self.consumable_id:
            if not self.name:
                self.name = self.consumable_id.name
            if not self.image:
                self.image = self.consumable_id.image

    @api.depends(
        'consumable_id',
        'consumable_id.stock',
        'consumable_id.reserved_stock',
        'consumable_id.ctype',
        'receipt_ids.consumable_id',
        'receipt_ids.consumable_id.stock',
        'receipt_ids.consumable_id.reserved_stock',
        'receipt_ids.consumable_id.ctype',
        'receipt_ids.active',
    )
    def _compute_inventory_metrics(self):
        for order in self:
            active_receipts = order.receipt_ids.filtered('active')
            target_consumable = (
                order.consumable_id
                or active_receipts[:1].consumable_id
                or order.receipt_ids[:1].consumable_id
            )
            if target_consumable:
                order.consumable_type = target_consumable.ctype
                order.shortage = int(target_consumable.stock - target_consumable.reserved_stock)
            else:
                order.consumable_type = False
                order.shortage = 0

    @api.depends('total_order_unit', 'receipt_ids.amount', 'receipt_ids.active')
    def _compute_total_orders(self):
        for order in self:
            received = int(round(sum(r.amount for r in order.receipt_ids if r.active)))
            order.total_order_received = received
            order.total_order_remaining = max(0, (order.total_order_unit or 0) - received)