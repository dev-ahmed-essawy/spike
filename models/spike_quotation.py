# -*- coding: utf-8 -*-
from datetime import timedelta
from odoo import models, fields, api, _
from odoo.exceptions import UserError, ValidationError


class SpikeQuotation(models.Model):
    _name = 'spike.quotation'
    _description = 'Spikelube Customer Quotation'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'

    name = fields.Char(
        string='رقم عرض السعر',
        required=True,
        copy=False,
        readonly=True,
        default=lambda self: _('جديد'),
    )
    order_id = fields.Many2one(
        'spike.order',
        string='الأوردر المرتبط',
        required=True,
        ondelete='cascade',
        index=True,
        tracking=True,
    )
    contact_id = fields.Many2one(
        related='order_id.contact_id',
        string='العميل',
        store=True,
        readonly=True,
    )
    quotation_date = fields.Date(
        string='تاريخ العرض',
        default=fields.Date.context_today,
        required=True,
        tracking=True,
    )
    validity_date = fields.Date(
        string='صالح حتى تاريخ',
        default=lambda self: fields.Date.context_today(self) + timedelta(days=15),
        tracking=True,
    )
    cutoff_date = fields.Date(
        related='order_id.cutoff_date',
        string='موعد الشحن (Cutoff)',
        readonly=True,
    )
    currency_id = fields.Many2one(
        'res.currency',
        string='العملة',
        required=True,
        default=lambda self: self.env.company.currency_id,
        tracking=True,
    )
    state = fields.Selection(
        [
            ('draft', 'مسودة تسعير'),
            ('sent', 'تم الإرسال للعميل'),
            ('approved', 'معتمد من العميل'),
            ('cancelled', 'ملغي'),
        ],
        string='الحالة',
        default='draft',
        required=True,
        tracking=True,
    )
    line_ids = fields.One2many(
        'spike.quotation.line',
        'quotation_id',
        string='بنود التسعير',
    )
    total_packages = fields.Integer(
        string='إجمالي الطرود / العبوات',
        compute='_compute_totals',
        store=True,
    )
    amount_untaxed = fields.Monetary(
        string='الإجمالي قبل الضريبة',
        currency_field='currency_id',
        compute='_compute_totals',
        store=True,
    )
    tax_amount = fields.Monetary(
        string='الضريبة / مصاريف إضافية',
        currency_field='currency_id',
        default=0.0,
        tracking=True,
    )
    amount_total = fields.Monetary(
        string='الإجمالي النهائي',
        currency_field='currency_id',
        compute='_compute_totals',
        store=True,
        tracking=True,
    )
    payment_terms = fields.Char(string='شروط الدفع والتسليم')
    notes = fields.Text(string='ملاحظات وشروط عرض السعر')
    active = fields.Boolean(default=True)

    _sql_constraints = [
        ('order_quotation_uniq', 'unique(order_id)', 'يوجد عرض سعر مرتبط بهذا الأوردر بالفعل!'),
    ]

    def _get_package_selection_map(self):
        field_pkg = self.env['spike.order.line']._fields['product_package']
        selection = (
            field_pkg.selection(self.env['spike.order.line'])
            if callable(field_pkg.selection)
            else (field_pkg.selection or [])
        )
        return dict(selection)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('جديد')) == _('جديد'):
                seq = self.env['ir.sequence'].next_by_code('spike.quotation')
                if not seq and vals.get('order_id'):
                    order = self.env['spike.order'].browse(vals['order_id'])
                    seq = f"QT-{order.name}" if order.exists() else 'QT-001'
                vals['name'] = seq or 'QT-001'
        records = super().create(vals_list)
        for rec in records:
            if not rec.line_ids and rec.order_id:
                rec.action_sync_from_order()
        return records

    def copy(self, default=None):
        raise UserError(_('لا يمكن نسخ عرض السعر لأن كل أوردر يرتبط بعرض سعر واحد فقط.'))

    @api.depends('line_ids.quantity', 'line_ids.subtotal', 'tax_amount')
    def _compute_totals(self):
        for rec in self:
            rec.total_packages = sum(rec.line_ids.mapped('quantity'))
            rec.amount_untaxed = sum(rec.line_ids.mapped('subtotal'))
            rec.amount_total = rec.amount_untaxed + (rec.tax_amount or 0.0)

    @api.onchange('order_id')
    def _onchange_order_id(self):
        """تحميل العميل والمنتجات والكميات فوراً عند اختيار الأوردر يدوياً."""
        if not self.order_id:
            self.line_ids = [(5, 0, 0)]
            return
        if self.name == _('جديد') and self.order_id.name:
            self.name = f"QT-{self.order_id.name}"

        package_selection = self._get_package_selection_map()
        new_lines = [(5, 0, 0)]
        for oline in self.order_id.order_line_ids:
            pkg_label = package_selection.get(oline.product_package, oline.product_package or '')
            new_lines.append((0, 0, {
                'sequence': oline.sequence,
                'order_line_id': oline.id,
                'product_id': oline.product_id.id,
                'package_info': pkg_label,
                'quantity': oline.quantity,
                'unit_price': 0.0,
            }))
        self.line_ids = new_lines

    def action_sync_from_order(self):
        """مزامنة بنود عرض السعر مع سطور الأوردر دون مسح الأسعار المدخلة."""
        package_selection = self._get_package_selection_map()
        for rec in self:
            if not rec.order_id or rec.state in ('approved', 'cancelled'):
                continue

            existing_by_oline = {l.order_line_id.id: l for l in rec.line_ids if l.order_line_id}
            seen_oline_ids = set()

            for oline in rec.order_id.order_line_ids:
                seen_oline_ids.add(oline.id)
                pkg_label = package_selection.get(oline.product_package, oline.product_package or '')
                vals = {
                    'sequence': oline.sequence,
                    'product_id': oline.product_id.id,
                    'package_info': pkg_label,
                    'quantity': oline.quantity,
                }
                if oline.id in existing_by_oline:
                    existing_by_oline[oline.id].write(vals)
                else:
                    self.env['spike.quotation.line'].create({
                        **vals,
                        'quotation_id': rec.id,
                        'order_line_id': oline.id,
                        'unit_price': 0.0,
                    })

            to_remove = rec.line_ids.filtered(
                lambda l: not l.order_line_id or l.order_line_id.id not in seen_oline_ids
            )
            if to_remove:
                to_remove.unlink()

    def action_sync_all_missing_orders(self):
        """إنشاء عروض أسعار لجميع الأوردرات السابقة التي ليس لها عرض سعر بعد."""
        existing_order_ids = self.sudo().search([]).mapped('order_id').ids
        missing_orders = self.env['spike.order'].search([
            ('id', 'not in', existing_order_ids),
            ('active', '=', True),
        ])
        missing_orders._ensure_quotation_synced()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('مزامنة الأوردرات'),
                'message': _('تم إنشاء (%s) عرض سعر للأوردرات غير المسعّرة.') % len(missing_orders),
                'type': 'success' if missing_orders else 'info',
                'sticky': False,
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            },
        }

    def action_mark_sent(self):
        for rec in self:
            if not rec.line_ids:
                raise UserError(_('لا يمكن إرسال عرض سعر فارغ بدون منتجات.'))
        self.write({'state': 'sent'})

    def action_approve(self):
        for rec in self:
            if not rec.line_ids:
                raise UserError(_('لا يمكن اعتماد عرض سعر فارغ بدون منتجات.'))
            if any(l.unit_price <= 0 for l in rec.line_ids):
                raise UserError(_('يرجى إدخال سعر أكبر من الصفر لجميع المنتجات قبل اعتماد عرض السعر.'))
        self.write({'state': 'approved'})

    def action_cancel(self):
        self.write({'state': 'cancelled'})

    def action_reset_draft(self):
        self.write({'state': 'draft'})


class SpikeQuotationLine(models.Model):
    _name = 'spike.quotation.line'
    _description = 'Spikelube Quotation Product Line'
    _order = 'sequence, id'

    sequence = fields.Integer(default=10)
    quotation_id = fields.Many2one(
        'spike.quotation',
        string='عرض السعر',
        required=True,
        ondelete='cascade',
    )
    order_line_id = fields.Many2one(
        'spike.order.line',
        string='بند الأوردر',
        ondelete='set null',
        index=True,
    )
    currency_id = fields.Many2one(
        related='quotation_id.currency_id',
        store=True,
        readonly=True,
    )
    product_id = fields.Many2one(
        'spike.product',
        string='المنتج',
        required=True,
    )
    package_info = fields.Char(string='التعبئة')
    quantity = fields.Integer(string='الكمية', required=True, default=1)
    unit_price = fields.Monetary(
        string='سعر الوحدة',
        currency_field='currency_id',
        default=0.0,
        required=True,
    )
    discount = fields.Float(string='خصم %', digits=(5, 2), default=0.0)
    subtotal = fields.Monetary(
        string='الإجمالي',
        currency_field='currency_id',
        compute='_compute_subtotal',
        store=True,
    )
    note = fields.Char(string='ملاحظة البند')

    @api.constrains('unit_price', 'discount')
    def _check_price_and_discount(self):
        for line in self:
            if (line.unit_price or 0.0) < 0:
                raise ValidationError(_('لا يمكن أن يكون سعر الوحدة قيمة سالبة.'))
            if not (0.0 <= (line.discount or 0.0) <= 100.0):
                raise ValidationError(_('نسبة الخصم يجب أن تكون بين 0% و 100%.'))

    @api.depends('quantity', 'unit_price', 'discount')
    def _compute_subtotal(self):
        for line in self:
            gross = (line.quantity or 0) * (line.unit_price or 0.0)
            disc_factor = 1.0 - ((line.discount or 0.0) / 100.0)
            line.subtotal = max(0.0, gross * disc_factor)


class SpikeOrderQuotationInherit(models.Model):
    _inherit = 'spike.order'

    quotation_ids = fields.One2many('spike.quotation', 'order_id', string='عروض الأسعار')
    quotation_id = fields.Many2one(
        'spike.quotation',
        string='عرض السعر',
        compute='_compute_quotation_info',
        store=True,
    )
    quotation_currency_id = fields.Many2one(
        related='quotation_id.currency_id',
        string='عملة عرض السعر',
        readonly=True,
    )
    quotation_total = fields.Monetary(
        related='quotation_id.amount_total',
        currency_field='quotation_currency_id',
        string='قيمة عرض السعر',
        readonly=True,
    )

    @api.depends('quotation_ids')
    def _compute_quotation_info(self):
        for order in self:
            order.quotation_id = order.quotation_ids[:1]

    def _ensure_quotation_synced(self):
        Quotation = self.env['spike.quotation'].sudo()
        for order in self:
            qt = Quotation.search([('order_id', '=', order.id)], limit=1)
            if not qt:
                Quotation.create({
                    'order_id': order.id,
                    'name': f"QT-{order.name}" if order.name else _('جديد'),
                })
            elif qt.state not in ('approved', 'cancelled'):
                qt.action_sync_from_order()

    @api.model_create_multi
    def create(self, vals_list):
        orders = super().create(vals_list)
        orders._ensure_quotation_synced()
        return orders

    def write(self, vals):
        res = super().write(vals)
        if 'order_line_ids' in vals:
            self._ensure_quotation_synced()
        return res

    def unlink(self):
        for order in self:
            if order.quotation_id and order.quotation_id.state == 'approved':
                raise UserError(_(
                    'لا يمكن حذف الطلب "%s" لأن عرض السعر المرتبط به معتمد.'
                ) % order.display_name)
        return super().unlink()

    def action_open_quotation(self):
        self.ensure_one()
        self._ensure_quotation_synced()
        return {
            'type': 'ir.actions.act_window',
            'name': _('عرض السعر — %s') % (self.name or ''),
            'res_model': 'spike.quotation',
            'res_id': self.quotation_id.id,
            'view_mode': 'form',
            'target': 'current',
        }


class SpikeOrderLineQuotationInherit(models.Model):
    _inherit = 'spike.order.line'

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        lines.mapped('order_id')._ensure_quotation_synced()
        return lines

    def write(self, vals):
        res = super().write(vals)
        if any(k in vals for k in ('product_id', 'quantity', 'sequence')):
            self.mapped('order_id')._ensure_quotation_synced()
        return res

    def unlink(self):
        orders = self.mapped('order_id')
        res = super().unlink()
        orders.exists()._ensure_quotation_synced()
        return res