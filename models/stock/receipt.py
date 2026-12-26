# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import ValidationError


class Receipt(models.Model):
    _name = 'spike.receipt'
    _description = 'Spike Receipt'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'date desc, id desc'

    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(default=True, tracking=True, index=True)
    contact_id = fields.Many2one('spike.contact', string='Contact', index=True)
    consumable_id = fields.Many2one('spike.consumable', string='Consumable', index=True)
    spikeorder_ids = fields.Many2one('spike.spikeorder', string='Spikeorder', index=True)
    oil_id = fields.Many2one('spike.oil', string='Oil', index=True)

    consumable_type = fields.Selection(related='consumable_id.ctype', string='Consumable Type', readonly=True)

    name = fields.Char(string='Name', compute='_compute_receipt_name', store=True, readonly=True, tracking=True)
    image = fields.Binary(string='Image', compute='_compute_receipt_image', store=True, readonly=True)
    receipt_image = fields.Binary(string='Receipt Image')

    amount = fields.Float(string='Quantity', default=0.0, tracking=True)
    weight = fields.Float(string='Weight (kg)', digits=(12, 4), default=0.0, tracking=True)
    date = fields.Date(string='Date', default=fields.Date.today, tracking=True, index=True)
    notes = fields.Text(string='Notes', tracking=True)

    @api.depends('consumable_id.name', 'oil_id.name')
    def _compute_receipt_name(self):
        for receipt in self:
            receipt.name = receipt.oil_id.name if receipt.oil_id else (receipt.consumable_id.name or '')

    @api.depends('consumable_id.image', 'oil_id.image')
    def _compute_receipt_image(self):
        for receipt in self:
            receipt.image = receipt.oil_id.image if receipt.oil_id else receipt.consumable_id.image

    @api.onchange('spikeorder_ids')
    def _onchange_spikeorder_ids(self):
        if self.spikeorder_ids and self.spikeorder_ids.consumable_id and not self.consumable_id:
            self.consumable_id = self.spikeorder_ids.consumable_id
            self.oil_id = False

    @api.onchange('consumable_id')
    def _onchange_consumable_id(self):
        if self.consumable_id:
            self.oil_id = False
            self.weight = 0.0

    @api.onchange('oil_id')
    def _onchange_oil_id(self):
        if self.oil_id:
            self.consumable_id = False
            self.amount = 0.0

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('spikeorder_ids') and not vals.get('consumable_id') and not vals.get('oil_id'):
                purchase = self.env['spike.spikeorder'].browse(vals['spikeorder_ids'])
                if purchase.consumable_id:
                    vals['consumable_id'] = purchase.consumable_id.id
        return super().create(vals_list)

    @api.constrains('consumable_id', 'oil_id', 'amount', 'weight')
    def _check_receipt_values(self):
        for rec in self:
            if not rec.consumable_id and not rec.oil_id:
                raise ValidationError(_('يرجى اختيار مستهلك أو زيت في إذن الوارد.'))
            if rec.consumable_id and rec.oil_id:
                raise ValidationError(_('لا يمكن اختيار مستهلك وزيت معاً في نفس إذن الوارد.'))
            if rec.consumable_id and (rec.amount or 0.0) <= 0:
                raise ValidationError(_('يجب أن تكون الكمية الواردة أكبر من الصفر.'))
            if rec.oil_id and (rec.weight or 0.0) <= 0:
                raise ValidationError(_('يجب أن يكون وزن الزيت الوارد أكبر من الصفر.'))