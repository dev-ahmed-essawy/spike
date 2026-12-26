# -*- coding: utf-8 -*-
from odoo import models, fields, api
from .constants import PACKAGE_MULTIPLIER, PRODUCT_PACKAGE_SELECTION


class Product(models.Model):
    _name = 'spike.product'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Spike Product'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    sn = fields.Char(default='SNP-0000000', readonly=True, copy=False, index=True)
    active = fields.Boolean(default=True, tracking=True, index=True)
    name = fields.Char(string='Product Name', required=True, tracking=True)
    category_id = fields.Many2one('spike.category', string='Category', tracking=True, index=True)
    image = fields.Binary(string='Product Image')
    volume = fields.Integer(string='Volume', required=True, default=1, tracking=True)

    product_package = fields.Selection(
        selection=PRODUCT_PACKAGE_SELECTION,
        string='Product Package',
        required=True,
        tracking=True,
    )

    package_weight = fields.Float(string='Package Weight (kg)', digits=(10, 3), store=True, tracking=True)

    dimension_rule_id = fields.Many2one(
        'spike.carton.dimension',
        string='قاعدة أبعاد الكرتونة',
        compute='_compute_dimension_rule',
        store=True,
        readonly=True,
    )
    carton_length = fields.Float(string='Carton Length (cm)', related='dimension_rule_id.carton_length', readonly=True)
    carton_width = fields.Float(string='Carton Width (cm)', related='dimension_rule_id.carton_width', readonly=True)
    carton_height = fields.Float(string='Carton Height (cm)', related='dimension_rule_id.carton_height', readonly=True)
    allow_rotation = fields.Boolean(string='Allow Carton Rotation', related='dimension_rule_id.allow_rotation', readonly=True)

    oil_id = fields.Many2one('spike.oil', string='Product Oil', tracking=True, index=True)
    oil_weight = fields.Float(string='Oil Weight', related='oil_id.weight', store=True, readonly=True)

    stock = fields.Integer(
        string='Stock Quantity',
        compute='_compute_stock_quantity',
        store=True,
        readonly=True,
        tracking=True,
    )
    stock_units = fields.Integer(
        string='Stock Units',
        compute='_compute_stock_units_quantity',
        store=True,
        readonly=True,
        tracking=True,
    )

    notes = fields.Text(string='Notes', tracking=True)

    manufacture_ids = fields.One2many('spike.manufacture', 'product_id', string='Manufacture Lines', tracking=True)
    order_line_ids = fields.One2many('spike.order.line', 'product_id', string='Order Lines', tracking=True)

    @api.depends('category_id', 'volume', 'product_package')
    def _compute_dimension_rule(self):
        Dimension = self.env['spike.carton.dimension']
        for product in self:
            if not product.category_id or not product.volume:
                product.dimension_rule_id = False
                continue

            rule = Dimension.search([
                ('category_id', '=', product.category_id.id),
                ('volume', '=', product.volume),
                ('product_package', '=', product.product_package),
            ], limit=1)

            if not rule:
                rule = Dimension.search([
                    ('category_id', '=', product.category_id.id),
                    ('volume', '=', product.volume),
                    ('product_package', '=', False),
                ], limit=1)

            product.dimension_rule_id = rule

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        for res in records:
            if not res.sn or res.sn == 'SNP-0000000':
                res.sn = self.env['ir.sequence'].next_by_code('product_seq') or 'SNP-0000000'
        return records

    @api.depends(
        'manufacture_ids.q_finished',
        'manufacture_ids.active',
        'order_line_ids.quantity',
        'order_line_ids.order_id.active',
    )
    def _compute_stock_quantity(self):
        existing_products = self.filtered('id')
        produced_map = {}
        ordered_map = {}

        if existing_products:
            for product, total in self.env['spike.manufacture']._read_group(
                domain=[('product_id', 'in', existing_products.ids), ('active', '=', True)],
                groupby=['product_id'],
                aggregates=['q_finished:sum'],
            ):
                if product:
                    produced_map[product.id] = int(total or 0)

            for product, total in self.env['spike.order.line']._read_group(
                domain=[('product_id', 'in', existing_products.ids), ('order_id.active', '=', True)],
                groupby=['product_id'],
                aggregates=['quantity:sum'],
            ):
                if product:
                    ordered_map[product.id] = int(total or 0)

        for product in self:
            total_produced = produced_map.get(product.id, 0)
            total_ordered = ordered_map.get(product.id, 0)
            product.stock = total_produced - total_ordered

    @api.depends('stock', 'product_package')
    def _compute_stock_units_quantity(self):
        for product in self:
            multiplier = PACKAGE_MULTIPLIER.get(product.product_package, 1)
            product.stock_units = (product.stock or 0) * multiplier