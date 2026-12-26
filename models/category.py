# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import ValidationError, UserError


class Category(models.Model):
    _name = 'spike.category'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Spike Category'
    _order = 'sequence, id'
    _parent_name = 'parent_category_id'

    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(default=True, tracking=True)

    name = fields.Char(string='Category Name', required=True, tracking=True)
    description = fields.Text(string='Description', tracking=True)
    image = fields.Binary(string='Category Image')

    category_childs = fields.One2many('spike.category', 'parent_category_id', string='Child Categories')
    parent_category_id = fields.Many2one(
        'spike.category',
        string='Parent Category',
        index=True,
        ondelete='set null',
        tracking=True,
    )

    product_ids = fields.One2many('spike.product', 'category_id', string='Products')

    @api.constrains('parent_category_id')
    def _check_parent_category_recursion(self):
        if self._has_cycle('parent_category_id'):
            raise ValidationError(_(
                'لا يمكن تعيين الفئة كفئة أب لنفسها أو لأحد فروعها (حلقة مفرغة).'
            ))

    def unlink(self):
        Dimension = self.env['spike.carton.dimension'].sudo()
        for category in self:
            if (
                category.product_ids
                or category.category_childs
                or Dimension.search_count([('category_id', '=', category.id)])
            ):
                raise UserError(_(
                    'لا يمكن حذف الفئة "%s" لارتباطها بمنتجات أو فئات فرعية أو قواعد أبعاد كراتين. يمكنك أرشفتها بدلاً من الحذف.'
                ) % category.display_name)
        return super().unlink()