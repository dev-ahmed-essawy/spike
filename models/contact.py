# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import ValidationError, UserError


class Contact(models.Model):
    _name = 'spike.contact'
    _description = 'Spike Contact'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'sequence, id'
    _parent_name = 'parent_contact_id'

    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(default=True, tracking=True)
    name = fields.Char(string='Name', required=True, tracking=True)
    role = fields.Char(string='Role', tracking=True)
    phone = fields.Char(string='Phone', tracking=True)
    image = fields.Binary(string='Image')

    parent_contact_id = fields.Many2one(
        'spike.contact',
        string='Parent Contact',
        index=True,
        ondelete='set null',
        tracking=True,
    )
    contact_childs = fields.One2many(
        'spike.contact',
        'parent_contact_id',
        string='Child Contacts',
    )

    spikeorder_ids = fields.One2many('spike.spikeorder', 'contact_id', string='Purchases')
    receipt_ids = fields.One2many('spike.receipt', 'contact_id', string='Receipts')
    order_ids = fields.One2many('spike.order', 'contact_id', string='Orders')
    quotation_ids = fields.One2many('spike.quotation', 'contact_id', string='Quotations')

    @api.constrains('parent_contact_id')
    def _check_parent_contact_recursion(self):
        if self._has_cycle('parent_contact_id'):
            raise ValidationError(_(
                'لا يمكن تعيين جهة اتصال كجهة أب لنفسها أو لأحد فروعها (حلقة مفرغة).'
            ))

    def unlink(self):
        for contact in self:
            if (
                contact.order_ids
                or contact.receipt_ids
                or contact.spikeorder_ids
                or contact.contact_childs
            ):
                raise UserError(_(
                    'لا يمكن حذف جهة الاتصال "%s" لارتباطها بأوردرات أو إيصالات أو جهات تابعة. يمكنك أرشفتها بدلاً من الحذف.'
                ) % contact.display_name)
        return super().unlink()