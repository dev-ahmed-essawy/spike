# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import ValidationError
from .constants import PRODUCT_PACKAGE_SELECTION


class SpikeCartonDimension(models.Model):
    _name = 'spike.carton.dimension'
    _description = 'Carton Dimensions by Category & Volume'
    _order = 'category_id, volume, id'

    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(default=True)
    category_id = fields.Many2one('spike.category', string='الفئة (Category)', required=True, ondelete='cascade', index=True)
    volume = fields.Integer(string='حجم العبوة (لتر)', required=True, index=True)
    product_package = fields.Selection(
        selection=PRODUCT_PACKAGE_SELECTION,
        string='التعبئة (اختياري)',
        help='اتركه فارغاً ليُطبق هذا المقاس على جميع أنواع التعبئة لنفس الفئة والحجم',
    )

    carton_length = fields.Float(string='الطول (سم)', required=True, default=0.0)
    carton_width = fields.Float(string='العرض (سم)', required=True, default=0.0)
    carton_height = fields.Float(string='الارتفاع (سم)', required=True, default=0.0)
    allow_rotation = fields.Boolean(
        string='السماح بإمالة الكرتونة',
        default=False,
        help='يُفضل إيقافه لعبوات الزيوت لمنع التسريب أثناء الشحن',
    )
    notes = fields.Char(string='ملاحظات')

    _sql_constraints = [
        (
            'unique_category_volume_package',
            'unique(category_id, volume, product_package)',
            'يوجد مقاس كرتونة مسجل مسبقاً لنفس الفئة والحجم ونوع التعبئة!',
        )
    ]

    @api.constrains('category_id', 'volume', 'product_package', 'carton_length', 'carton_width', 'carton_height')
    def _check_dimension_rules(self):
        for rec in self:
            if (rec.volume or 0) <= 0:
                raise ValidationError(_('يجب أن يكون حجم العبوة أكبر من الصفر.'))
            if (rec.carton_length or 0) <= 0 or (rec.carton_width or 0) <= 0 or (rec.carton_height or 0) <= 0:
                raise ValidationError(_('يجب أن تكون أبعاد الكرتونة (الطول والعرض والارتفاع) أكبر من الصفر.'))

            duplicate = self.search([
                ('id', '!=', rec.id),
                ('category_id', '=', rec.category_id.id),
                ('volume', '=', rec.volume),
                ('product_package', '=', rec.product_package or False),
            ], limit=1)
            if duplicate:
                raise ValidationError(_('يوجد مقاس كرتونة مسجل مسبقاً لنفس الفئة والحجم ونوع التعبئة!'))

    @api.depends('category_id', 'volume', 'product_package')
    def _compute_display_name(self):
        for rec in self:
            cat = rec.category_id.display_name or ''
            pkg = f" ({rec.product_package})" if rec.product_package else ''
            rec.display_name = f"{cat} - {rec.volume}L{pkg}"

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._sync_matching_products()
        return records

    def write(self, vals):
        old_categories = self.mapped('category_id')
        res = super().write(vals)
        if any(f in vals for f in ('category_id', 'volume', 'product_package', 'active')):
            all_categories = old_categories | self.mapped('category_id')
            self.env['spike.product'].search([('category_id', 'in', all_categories.ids)])._compute_dimension_rule()
        return res

    def unlink(self):
        categories = self.mapped('category_id')
        res = super().unlink()
        self.env['spike.product'].search([('category_id', 'in', categories.ids)])._compute_dimension_rule()
        return res

    def _sync_matching_products(self):
        categories = self.mapped('category_id')
        if categories:
            self.env['spike.product'].search([('category_id', 'in', categories.ids)])._compute_dimension_rule()