# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import ValidationError


class Outbound(models.Model):
    _name = 'spike.outbound'
    _description = 'Spike Outbound'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'date desc, id desc'

    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(default=True, tracking=True, index=True)
    contact_id = fields.Many2one('spike.contact', string='Contact', index=True)
    consumable_id = fields.Many2one('spike.consumable', string='Consumable', index=True)
    oil_id = fields.Many2one('spike.oil', string='Oil', index=True)

    consumable_type = fields.Selection(related='consumable_id.ctype', string='Consumable Type', readonly=True)

    name = fields.Char(string='Name', compute='_compute_outbound_info', store=True, readonly=True, tracking=True)
    image = fields.Binary(string='Image', compute='_compute_outbound_info', store=True, readonly=True)
    outbound_image = fields.Binary(string='Outbound Image')

    amount = fields.Float(string='Quantity', default=0.0, tracking=True)
    weight = fields.Float(string='Weight (kg)', digits=(12, 4), default=0.0, tracking=True)
    date = fields.Date(string='Date', default=fields.Date.today, tracking=True, index=True)
    notes = fields.Text(string='Notes', tracking=True)

    @api.depends('consumable_id.name', 'consumable_id.image', 'oil_id.name', 'oil_id.image')
    def _compute_outbound_info(self):
        for rec in self:
            if rec.oil_id:
                rec.name = rec.oil_id.name
                rec.image = rec.oil_id.image
            else:
                rec.name = rec.consumable_id.name or ''
                rec.image = rec.consumable_id.image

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

    @api.constrains('consumable_id', 'oil_id', 'amount', 'weight')
    def _check_outbound_values(self):
        for rec in self:
            if not rec.consumable_id and not rec.oil_id:
                raise ValidationError(_('يرجى اختيار مستهلك أو زيت في إذن الصادر.'))
            if rec.consumable_id and rec.oil_id:
                raise ValidationError(_('لا يمكن اختيار مستهلك وزيت معاً في نفس إذن الصادر.'))
            if rec.consumable_id and (rec.amount or 0.0) <= 0:
                raise ValidationError(_('يجب أن تكون الكمية الصادرة أكبر من الصفر.'))
            if rec.oil_id and (rec.weight or 0.0) <= 0:
                raise ValidationError(_('يجب أن يكون وزن الزيت الصادر أكبر من الصفر.'))
