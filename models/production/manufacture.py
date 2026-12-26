# -*- coding: utf-8 -*-
import math

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare

from ..constants import (
    MANUFACTURE_STATE_SELECTION,
    PACKAGE_MULTIPLIER,
    SINGLE_UNIT_PACKAGES,
)

_LOCKED_STATES = ('in_progress', 'done')
_STOCK_RECOMPUTE_FIELDS = ('stock', 'reserved_stock', 'available_stock')
_OIL_ALLOC_FIELDS = ('allocated_oil', 'oil_check', 'oil_zero')
_LINE_ALLOC_FIELDS = ('allocated_stock', 'check', 'is_zero')
_MFG_ALLOC_KEYS = ('priority', 'sequence', 'state', 'active', 'order_line_id', 'oil_id')
_LINE_EDIT_GUARD_KEYS = ('consumable_id', 'manufacture_id', 'consumable_quantity', 'package_consumable')
_LINE_ALLOC_KEYS = ('consumable_id', 'consumable_quantity', 'package_consumable', 'sequence', 'manufacture_id')
_OIL_PRECISION_DIGITS = 4
_PACKAGE_FLOOR_EPSILON = 1e-9


def _unique_ids(values):
    return {vid for vid in (values or ()) if vid}


def _round_oil_kg(value):
    return round(max(0.0, float(value or 0.0)), _OIL_PRECISION_DIGITS)


def _mfg_priority_key(order):
    return (-int(order.priority or '0'), order.sequence or 0, order.id)


def _extract_manufacture_ids(vals_list, default_mfg_id):
    mfg_ids = set()
    for vals in vals_list:
        raw_id = vals['manufacture_id'] if 'manufacture_id' in vals else default_mfg_id
        if raw_id:
            mfg_ids.add(int(raw_id))
    return list(mfg_ids)


class Manufacture(models.Model):
    _name = 'spike.manufacture'
    _description = 'Spike Manufacture'
    _order = 'priority desc, sequence, id'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    sequence = fields.Integer(string='Sequence', default=10, tracking=True)
    priority = fields.Selection(
        [
            ('0', 'عادي'),
            ('1', 'متوسط'),
            ('2', 'عاجل'),
            ('3', 'أولوية قصوى'),
        ],
        string='Priority',
        default='0',
        tracking=True,
        index=True,
    )
    active = fields.Boolean(default=True, tracking=True, index=True)
    order_line_id = fields.Many2one(
        'spike.order.line',
        string='Order Line',
        required=True,
        ondelete='cascade',
        index=True,
    )

    order_id = fields.Many2one('spike.order', related='order_line_id.order_id', string='Order', store=True, readonly=True)
    order_ready_to_close = fields.Boolean(
        string='الأوردر جاهز للإغلاق',
        related='order_id.ready_to_close',
        store=True,
        index=True,
        readonly=True,
    )
    order_has_partial_mfg_close = fields.Boolean(
        string='إغلاق جزئي في الأوردر',
        related='order_id.has_partial_mfg_close',
        store=True,
        readonly=True,
    )
    product_id = fields.Many2one('spike.product', related='order_line_id.product_id', string='Product', store=True, readonly=True, tracking=True)
    image = fields.Binary(string='Image', related='order_line_id.product_id.image', readonly=True)
    name = fields.Char(string='Product Name', related='order_line_id.product_id.name', store=True, readonly=True)
    volume = fields.Integer(string='Volume', related='order_line_id.volume', store=True, readonly=True)

    product_package = fields.Selection(related='product_id.product_package', string='Product Package', store=True, readonly=True, tracking=True)
    package_weight = fields.Float(string='Package Weight (kg)', related='product_id.package_weight', store=True, readonly=True, tracking=True)

    quantity = fields.Integer(string='Quantity', related='order_line_id.quantity', store=True, readonly=True, tracking=True)
    q_finished = fields.Integer(string='Manufactured Quantities', compute='_compute_daily_production_quantities', default=0, readonly=True, store=True, tracking=True)
    q_remaining = fields.Integer(string='Remaining Quantities', compute='_compute_remaining_quantities', store=True, tracking=True)

    package_to_production = fields.Integer(string='Available Packages To Production', compute='_available_packages', readonly=True)
    total_weight = fields.Float(string='Total Weight (kg)', related='order_line_id.total_weight', store=True, readonly=True, tracking=True)

    manufacture_line_ids = fields.One2many('spike.manufacture.consumable', 'manufacture_id', string='Manufacture Consumables')
    daily_production_ids = fields.One2many('spike.manufacture.production', 'manufacture_id', string='Daily Production')

    oil_id = fields.Many2one('spike.oil', related='order_line_id.oil_id', string='Oil', store=True, readonly=True, tracking=True)
    oil_weight = fields.Float(string='Oil Weight (kg)', related='order_line_id.oil_id.weight', readonly=True, store=True)
    consumable_oil = fields.Float(string='Consumable Oil Weight (kg)', compute='_compute_consumable_oil', digits=(12, 4), readonly=True, store=True)
    still_req_oil = fields.Float(string='Required Oil Weight (kg)', compute='_compute_consumable_oil', digits=(12, 4), readonly=True, store=True)
    total_oil_weight = fields.Float(string='Total Oil Weight (kg)', related='order_line_id.line_oil_weight', readonly=True, store=True, tracking=True)

    state = fields.Selection(
        selection=MANUFACTURE_STATE_SELECTION,
        string='State',
        default='draft',
        tracking=True,
        index=True,
    )

    notes = fields.Text(string='Notes', tracking=True)

    allocated_oil = fields.Float(string='Allocated Oil (kg)', compute='_compute_oil_check', digits=(12, 4), store=True)
    oil_check = fields.Boolean(string='Oil Stock Shortage', compute='_compute_oil_check', store=True)
    oil_zero = fields.Boolean(string='Oil Out of Stock', compute='_compute_oil_check', store=True)
    check = fields.Boolean(string='Stock Check', compute='_compute_manufacture_check', store=True)
    is_zero = fields.Boolean(string='Is Out of Stock', compute='_compute_main_is_zero', store=True)

    @api.constrains('order_line_id', 'active')
    def _check_unique_active_order_line(self):
        for record in self:
            if record.active and record.order_line_id:
                duplicate = self.with_context(active_test=False).search([
                    ('id', '!=', record.id),
                    ('order_line_id', '=', record.order_line_id.id),
                    ('active', '=', True),
                ], limit=1)
                if duplicate:
                    raise ValidationError(_(
                        'يوجد أمر تصنيع نشط بالفعل (#%s) مرتبط بنفس بند الطلب "%s".'
                    ) % (duplicate.id, record.order_line_id.display_name))

    def _get_oil_per_package(self):
        """وزن الزيت الفعلي للعبوة: يأخذه من بند الطلب إن توفر، وإلا من oil_weight × معامل العبوة."""
        self.ensure_one()
        qty = self.quantity or 0
        total_oil = float(self.total_oil_weight or 0.0)
        if qty > 0 and total_oil > 0.0:
            return total_oil / qty
        multiplier = PACKAGE_MULTIPLIER.get(self.product_package, 1)
        return float(self.oil_weight or 0.0) * multiplier

    def _build_oil_allocation_map(self, oils):
        active_orders = self.env['spike.manufacture']
        if oils:
            active_orders = self.with_context(active_test=True).search([
                ('oil_id', 'in', oils.ids),
                ('state', '!=', 'done'),
                ('active', '=', True),
            ])

        remaining_oil_pool = {oil.id: _round_oil_kg(oil.stock) for oil in oils}
        allocated_oil_map = {}

        for order in active_orders.sorted(key=_mfg_priority_key):
            oil_id = order.oil_id.id
            avail_pool = _round_oil_kg(remaining_oil_pool.get(oil_id, 0.0))
            rem_qty = max(0, (order.quantity or 0) - (order.q_finished or 0))
            rem_oil_needed = round(rem_qty * order._get_oil_per_package(), _OIL_PRECISION_DIGITS)

            allocated_oil_map[order.id] = avail_pool
            remaining_oil_pool[oil_id] = _round_oil_kg(avail_pool - min(avail_pool, rem_oil_needed))

        return active_orders, remaining_oil_pool, allocated_oil_map

    @api.depends('manufacture_line_ids.is_zero', 'oil_zero')
    def _compute_main_is_zero(self):
        for record in self:
            record.is_zero = any(line.is_zero for line in record.manufacture_line_ids) or record.oil_zero

    @api.depends('total_oil_weight', 'oil_weight', 'quantity', 'q_finished', 'product_package')
    def _compute_consumable_oil(self):
        for record in self:
            oil_per_pkg = record._get_oil_per_package()
            consumed = round(oil_per_pkg * (record.q_finished or 0), _OIL_PRECISION_DIGITS)
            expected_total = float(record.total_oil_weight or 0.0)
            if (
                float_compare(expected_total, 0.0, precision_digits=_OIL_PRECISION_DIGITS) <= 0
                and (record.quantity or 0) > 0
            ):
                expected_total = oil_per_pkg * (record.quantity or 0)
            still_req = _round_oil_kg(expected_total - consumed)
            if float_compare(consumed, 0.0, precision_digits=_OIL_PRECISION_DIGITS) == 0:
                consumed = 0.0
            if float_compare(still_req, 0.0, precision_digits=_OIL_PRECISION_DIGITS) == 0:
                still_req = 0.0
            record.consumable_oil = consumed
            record.still_req_oil = still_req

    @api.depends(
        'oil_id',
        'oil_id.stock',
        'quantity',
        'q_finished',
        'total_oil_weight',
        'oil_weight',
        'product_package',
        'state',
        'priority',
        'sequence',
        'active',
    )
    def _compute_oil_check(self):
        oil_fields = [self._fields[fname] for fname in _OIL_ALLOC_FIELDS]
        oils = self.mapped('oil_id')
        active_orders, remaining_oil_pool, allocated_oil_map = self._build_oil_allocation_map(oils)

        all_targets = self | active_orders
        with self.env.protecting(oil_fields, all_targets):
            for record in all_targets:
                if record.state == 'done' or not record.active:
                    record.allocated_oil = 0.0
                    record.oil_zero = False
                    record.oil_check = False
                    continue

                if not record.oil_id:
                    record.allocated_oil = 0.0
                    record.oil_check = True
                    record.oil_zero = True
                    continue

                rem_qty = max(0, (record.quantity or 0) - (record.q_finished or 0))
                oil_per_pkg = record._get_oil_per_package()
                rem_oil_needed = round(rem_qty * oil_per_pkg, _OIL_PRECISION_DIGITS)

                if record.id in allocated_oil_map:
                    avail_for_this = allocated_oil_map[record.id]
                else:
                    avail_for_this = _round_oil_kg(remaining_oil_pool.get(record.oil_id.id, 0.0))

                record.allocated_oil = avail_for_this
                if float_compare(oil_per_pkg, 0.0, precision_digits=_OIL_PRECISION_DIGITS) <= 0:
                    # وزن الزيت للعبوة غير معرّف: نفعّل تنبيه الفحص لتجنب تمرير الطلب بدون احتساب الزيت
                    record.oil_check = rem_qty > 0
                    record.oil_zero = (
                        rem_qty > 0
                        and float_compare(avail_for_this, 0.0, precision_digits=_OIL_PRECISION_DIGITS) <= 0
                    )
                else:
                    record.oil_zero = (
                        float_compare(rem_oil_needed, 0.0, precision_digits=_OIL_PRECISION_DIGITS) > 0
                        and float_compare(avail_for_this, 0.0, precision_digits=_OIL_PRECISION_DIGITS) <= 0
                    )
                    record.oil_check = (
                        float_compare(rem_oil_needed, avail_for_this, precision_digits=_OIL_PRECISION_DIGITS) > 0
                    )

    @api.depends('manufacture_line_ids.check', 'oil_check')
    def _compute_manufacture_check(self):
        for record in self:
            record.check = any(line.check for line in record.manufacture_line_ids) or record.oil_check

    @api.depends(
        'manufacture_line_ids.allocated_stock',
        'manufacture_line_ids.package_consumable',
        'allocated_oil',
        'oil_id',
        'total_oil_weight',
        'oil_weight',
        'quantity',
        'product_package',
        'q_remaining',
        'state',
        'active',
    )
    def _available_packages(self):
        for record in self:
            rem_qty = record.q_remaining or 0
            if record.state == 'done' or not record.active or not record.manufacture_line_ids or rem_qty <= 0:
                record.package_to_production = 0
                continue

            available_qtys = []
            for line in record.manufacture_line_ids:
                if line.package_consumable and line.package_consumable > 0:
                    effective_available = max(0.0, float(line.allocated_stock or 0))
                    available_qtys.append(effective_available / line.package_consumable)

            oil_per_pkg = record._get_oil_per_package()
            if record.oil_id and float_compare(oil_per_pkg, 0.0, precision_digits=_OIL_PRECISION_DIGITS) > 0:
                available_qtys.append(max(0.0, float(record.allocated_oil or 0.0)) / oil_per_pkg)
            else:
                available_qtys.append(0.0)

            max_from_materials = math.floor(min(available_qtys) + _PACKAGE_FLOOR_EPSILON) if available_qtys else 0
            record.package_to_production = min(rem_qty, max(0, max_from_materials))

    @api.depends('quantity', 'q_finished')
    def _compute_remaining_quantities(self):
        for record in self:
            record.q_remaining = max(0, (record.quantity or 0) - (record.q_finished or 0))

    @api.depends('daily_production_ids.quantity')
    def _compute_daily_production_quantities(self):
        existing = self.filtered('id')
        qty_map = {}
        if existing:
            for mfg, total in self.env['spike.manufacture.production']._read_group(
                domain=[('manufacture_id', 'in', existing.ids)],
                groupby=['manufacture_id'],
                aggregates=['quantity:sum'],
            ):
                if mfg:
                    qty_map[mfg.id] = int(total or 0)

        for record in self:
            if record.id:
                record.q_finished = qty_map.get(record.id, 0)
            else:
                record.q_finished = sum(line.quantity for line in record.daily_production_ids)

    def _schedule_sibling_allocations(self, consumable_ids=None, oil_ids=None):
        """جدولة إعادة توزيع الحصص للأوامر الشقيقة عبر محرك ORM بدون حلقات متداخلة."""
        c_ids = _unique_ids(consumable_ids)
        o_ids = _unique_ids(oil_ids)
        if self:
            c_ids |= set(self.mapped('manufacture_line_ids.consumable_id').ids)
            o_ids |= set(self.mapped('oil_id').ids)

        if c_ids:
            sibling_lines = self.env['spike.manufacture.consumable'].with_context(active_test=True).search([
                ('consumable_id', 'in', list(c_ids)),
                ('manufacture_id.state', '!=', 'done'),
                ('manufacture_id.active', '=', True),
            ])
            if sibling_lines:
                for fname in _LINE_ALLOC_FIELDS:
                    self.env.add_to_compute(sibling_lines._fields[fname], sibling_lines)

        if o_ids:
            sibling_orders = self.env['spike.manufacture'].with_context(active_test=True).search([
                ('oil_id', 'in', list(o_ids)),
                ('state', '!=', 'done'),
                ('active', '=', True),
            ])
            if sibling_orders:
                for fname in _OIL_ALLOC_FIELDS:
                    self.env.add_to_compute(sibling_orders._fields[fname], sibling_orders)

    def _schedule_model_stock_fields(self, model_name, record_ids):
        clean_ids = list(_unique_ids(record_ids))
        if not clean_ids:
            return
        records = self.env[model_name].with_context(active_test=False).browse(clean_ids).exists()
        if not records:
            return
        for fname in _STOCK_RECOMPUTE_FIELDS:
            field = records._fields.get(fname)
            if field and field.store and field.compute:
                self.env.add_to_compute(field, records)

    def _schedule_stock_recompute(self, consumable_ids=None, oil_ids=None):
        """جدولة إعادة حساب حقول المخزون المحسوبة والمخزّنة فقط إن كانت موجودة."""
        self._schedule_model_stock_fields('spike.consumable', consumable_ids)
        self._schedule_model_stock_fields('spike.oil', oil_ids)

    def _check_archive_allowed(self):
        for record in self:
            if (record.q_finished or 0) > 0:
                raise UserError(_(
                    'لا يمكن أرشفة أمر التصنيع "%s" لوجود كميات منتجة ومسحوبة من المخزن بالفعل (%s).'
                ) % (record.display_name, record.q_finished))

    def _ensure_can_mark_done(self):
        for record in self:
            if record.state != 'done' and (record.q_finished or 0) <= 0:
                raise UserError(_(
                    'لا يمكن إنهاء أمر التصنيع "%s" لأن الكمية المنتجة تساوي صفراً. '
                    'يرجى تسجيل وحفظ الإنتاج اليومي أولاً.'
                ) % record.display_name)

    def _check_order_line_change_allowed(self, new_order_line_id):
        for record in self:
            if record.order_line_id.id != new_order_line_id and (
                record.state in _LOCKED_STATES or (record.q_finished or 0) > 0
            ):
                raise UserError(_(
                    'لا يمكن تغيير بند الطلب لأمر التصنيع "%s" بعد بدء التنفيذ أو تسجيل إنتاج.'
                ) % record.display_name)

    def action_open_order(self):
        self.ensure_one()
        if not self.order_id:
            return False
        return {
            'name': _('الطلب - %s') % self.order_id.name,
            'type': 'ir.actions.act_window',
            'res_model': 'spike.order',
            'res_id': self.order_id.id,
            'view_mode': 'form',
        }

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('state') == 'done':
                raise UserError(_(
                    'لا يمكن إنشاء أمر تصنيع بحالة مكتمل مباشرة قبل تسجيل الإنتاج اليومي.'
                ))
        records = super().create(vals_list)
        records._schedule_sibling_allocations()
        return records

    def write(self, vals):
        if 'active' in vals and not vals['active']:
            self._check_archive_allowed()

        if vals.get('state') == 'done':
            self._ensure_can_mark_done()

        if 'order_line_id' in vals:
            self._check_order_line_change_allowed(vals['order_line_id'])

        need_alloc = any(k in vals for k in _MFG_ALLOC_KEYS)
        old_c_ids = self.mapped('manufacture_line_ids.consumable_id').ids if need_alloc else []
        old_o_ids = self.mapped('oil_id').ids if need_alloc else []

        res = super().write(vals)
        if need_alloc:
            self._schedule_sibling_allocations(consumable_ids=old_c_ids, oil_ids=old_o_ids)
        return res

    def unlink(self):
        for record in self:
            if record.state in _LOCKED_STATES or (record.q_finished or 0) > 0:
                raise UserError(_(
                    'لا يمكن حذف أمر التصنيع "%s" لوجود كميات منتجة أو كونه قيد التنفيذ/مكتملاً.'
                ) % record.display_name)
        old_c_ids = self.mapped('manufacture_line_ids.consumable_id').ids
        old_o_ids = self.mapped('oil_id').ids
        res = super().unlink()
        ManufactureModel = self.env['spike.manufacture']
        ManufactureModel._schedule_stock_recompute(consumable_ids=old_c_ids, oil_ids=old_o_ids)
        ManufactureModel._schedule_sibling_allocations(consumable_ids=old_c_ids, oil_ids=old_o_ids)
        return res

    def draft(self):
        self.write({'state': 'draft'})

    def nready(self):
        self.write({'state': 'nready'})

    def pready(self):
        self.write({'state': 'pready'})

    def ready(self):
        self.write({'state': 'ready'})

    def in_progress(self):
        self.write({'state': 'in_progress'})

    def done(self):
        to_done = self.filtered(lambda r: r.state != 'done')
        if not to_done:
            return
        to_done._ensure_can_mark_done()
        to_done.write({'state': 'done'})
        for record in to_done:
            if (record.q_remaining or 0) > 0:
                record.message_post(
                    body=_(
                        'تنبيه: تم إغلاق أمر التصنيع مع وجود كمية متبقية غير منفذة (%s).'
                    ) % record.q_remaining
                )


class ManufactureConsumable(models.Model):
    _name = 'spike.manufacture.consumable'
    _description = 'Spike Manufacture Consumable'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    manufacture_id = fields.Many2one('spike.manufacture', string='Manufacture', ondelete='cascade', required=True, index=True)
    consumable_id = fields.Many2one('spike.consumable', string='Consumable', required=True, index=True)

    image = fields.Binary(string='Image', related='consumable_id.image', readonly=True)
    name = fields.Char(string='Consumable Name', related='consumable_id.name', store=True, readonly=True, tracking=True)
    consumable_type = fields.Selection(related='consumable_id.ctype', string='Consumable Type', store=True, readonly=True)

    package_consumable = fields.Integer(string='Consumables Per Package', compute='_compute_package_consumable', store=True, readonly=True, tracking=True)
    consumable_quantity = fields.Integer(string='Consumable Quantity', compute='_compute_total_consumable_quantity', store=True, tracking=True)

    consumable_stock = fields.Integer(string='Physical Stock', related='consumable_id.stock', readonly=True)
    available_stock = fields.Integer(string='Available / Net Stock', related='consumable_id.available_stock', readonly=True)
    reserved_qty = fields.Integer(string='Reserved Qty', related='consumable_id.reserved_stock', readonly=True)

    allocated_stock = fields.Integer(string='Allocated Stock', compute='_check', store=True)
    check = fields.Boolean(string='Stock Check (Shortage)', compute='_check', store=True)
    is_zero = fields.Boolean(string='Is Out of Stock', compute='_check', store=True)

    @api.constrains('manufacture_id', 'consumable_id')
    def _check_unique_consumable(self):
        for line in self:
            if line.manufacture_id and line.consumable_id:
                duplicate = self.search([
                    ('id', '!=', line.id),
                    ('manufacture_id', '=', line.manufacture_id.id),
                    ('consumable_id', '=', line.consumable_id.id),
                ], limit=1)
                if duplicate:
                    raise ValidationError(_(
                        'المستهلك "%s" مضاف بالفعل داخل أمر التصنيع "%s".'
                    ) % (line.consumable_id.display_name, line.manufacture_id.display_name))

    def _check_mfg_editable(self, mfgs):
        for mfg in mfgs:
            if mfg.state == 'done' or not mfg.active or (mfg.q_finished or 0) > 0:
                raise UserError(_(
                    'لا يمكن تعديل مستهلكات أمر التصنيع "%s" بعد تسجيل إنتاج أو إغلاق/أرشفة الأمر.'
                ) % mfg.display_name)

    def _check_mfg_ids_editable(self, mfg_ids):
        if not mfg_ids:
            return
        mfgs = self.env['spike.manufacture'].with_context(active_test=False).browse(mfg_ids).exists()
        self._check_mfg_editable(mfgs)

    def _remaining_needed(self):
        self.ensure_one()
        already_used = (self.manufacture_id.q_finished or 0) * (self.package_consumable or 0)
        return max(0, (self.consumable_quantity or 0) - already_used)

    def _build_consumable_allocation_map(self, consumables):
        all_active_lines = self.env['spike.manufacture.consumable']
        if consumables:
            all_active_lines = self.with_context(active_test=True).search([
                ('consumable_id', 'in', consumables.ids),
                ('manufacture_id.state', '!=', 'done'),
                ('manufacture_id.active', '=', True),
            ])

        sorted_lines = all_active_lines.sorted(
            key=lambda line: (*_mfg_priority_key(line.manufacture_id), line.sequence or 0, line.id)
        )

        remaining_pool = {c.id: max(0, int(c.stock or 0)) for c in consumables}
        allocated_map = {}

        for line in sorted_lines:
            c_id = line.consumable_id.id
            avail_pool = max(0, remaining_pool.get(c_id, 0))
            rem_needed = line._remaining_needed()

            allocated_map[line.id] = avail_pool
            remaining_pool[c_id] = max(0, avail_pool - min(avail_pool, rem_needed))

        return all_active_lines, remaining_pool, allocated_map

    @api.depends('manufacture_id.product_package', 'consumable_type')
    def _compute_package_consumable(self):
        for line in self:
            package = line.manufacture_id.product_package
            if not package:
                line.package_consumable = 0
                continue
            multiplier = PACKAGE_MULTIPLIER.get(package, 1)
            if line.consumable_type == 'cartoon':
                line.package_consumable = 0 if (package in SINGLE_UNIT_PACKAGES or not multiplier) else 1
            else:
                line.package_consumable = multiplier

    @api.depends('package_consumable', 'manufacture_id.quantity')
    def _compute_total_consumable_quantity(self):
        for line in self:
            line.consumable_quantity = (line.manufacture_id.quantity or 0) * (line.package_consumable or 0)

    @api.depends(
        'consumable_id',
        'consumable_id.stock',
        'consumable_quantity',
        'package_consumable',
        'sequence',
        'manufacture_id.state',
        'manufacture_id.priority',
        'manufacture_id.sequence',
        'manufacture_id.q_finished',
        'manufacture_id.active',
    )
    def _check(self):
        line_fields = [self._fields[fname] for fname in _LINE_ALLOC_FIELDS]
        consumables = self.mapped('consumable_id')
        all_active_lines, remaining_pool, allocated_map = self._build_consumable_allocation_map(consumables)

        all_targets = self | all_active_lines
        with self.env.protecting(line_fields, all_targets):
            for record in all_targets:
                if record.manufacture_id.state == 'done' or not record.manufacture_id.active or not record.consumable_id:
                    record.allocated_stock = 0
                    record.is_zero = False
                    record.check = False
                    continue

                rem_needed = record._remaining_needed()
                if record.id in allocated_map:
                    avail_for_this = allocated_map[record.id]
                else:
                    avail_for_this = max(0, remaining_pool.get(record.consumable_id.id, 0))

                record.allocated_stock = avail_for_this
                record.is_zero = rem_needed > 0 and avail_for_this <= 0
                record.check = rem_needed > avail_for_this

    @api.model_create_multi
    def create(self, vals_list):
        mfg_ids = _extract_manufacture_ids(vals_list, self.env.context.get('default_manufacture_id'))
        self._check_mfg_ids_editable(mfg_ids)
        records = super().create(vals_list)
        self.env['spike.manufacture']._schedule_sibling_allocations(
            consumable_ids=records.mapped('consumable_id').ids
        )
        return records

    def write(self, vals):
        if any(k in vals for k in _LINE_EDIT_GUARD_KEYS):
            self._check_mfg_editable(self.mapped('manufacture_id'))
            if vals.get('manufacture_id'):
                self._check_mfg_ids_editable([vals['manufacture_id']])

        need_alloc = any(k in vals for k in _LINE_ALLOC_KEYS)
        old_c_ids = self.mapped('consumable_id').ids if need_alloc else []
        res = super().write(vals)
        if need_alloc:
            self.env['spike.manufacture']._schedule_sibling_allocations(
                consumable_ids=old_c_ids + self.mapped('consumable_id').ids
            )
        return res

    def unlink(self):
        self._check_mfg_editable(self.mapped('manufacture_id'))
        old_c_ids = self.mapped('consumable_id').ids
        res = super().unlink()
        ManufactureModel = self.env['spike.manufacture']
        ManufactureModel._schedule_stock_recompute(consumable_ids=old_c_ids)
        ManufactureModel._schedule_sibling_allocations(consumable_ids=old_c_ids)
        return res


class ManufactureDaily(models.Model):
    _name = 'spike.manufacture.production'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Spike Daily Production'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    date = fields.Date(string='Date', default=fields.Date.today, required=True, tracking=True, index=True)
    quantity = fields.Integer(string='Daily Production Quantities', default=1, required=True, tracking=True)
    manufacture_id = fields.Many2one('spike.manufacture', string='Manufacture', ondelete='cascade', required=True, index=True)

    @api.constrains('quantity')
    def _check_positive_quantity(self):
        for record in self:
            if (record.quantity or 0) <= 0:
                raise ValidationError(_('يجب أن تكون كمية الإنتاج اليومي أكبر من الصفر.'))

    def _ensure_mfgs_open(self, mfgs, error_message):
        for mfg in mfgs:
            if mfg.state == 'done' or not mfg.active:
                raise UserError(error_message)

    @api.model_create_multi
    def create(self, vals_list):
        mfg_ids = _extract_manufacture_ids(vals_list, self.env.context.get('default_manufacture_id'))
        if mfg_ids:
            mfgs = self.env['spike.manufacture'].with_context(active_test=False).browse(mfg_ids).exists()
            self._ensure_mfgs_open(mfgs, _('لا يمكن تسجيل إنتاج يومي على أمر تصنيع مكتمل أو مؤرشف.'))
        return super().create(vals_list)

    def write(self, vals):
        self._ensure_mfgs_open(
            (record.manufacture_id for record in self),
            _('لا يمكن تعديل سجل إنتاج يومي لأمر تصنيع مكتمل أو مؤرشف.'),
        )
        if vals.get('manufacture_id'):
            target = self.env['spike.manufacture'].with_context(active_test=False).browse(vals['manufacture_id']).exists()
            if target:
                self._ensure_mfgs_open(
                    target,
                    _('لا يمكن نقل سجل الإنتاج اليومي إلى أمر تصنيع مكتمل أو مؤرشف.'),
                )
        return super().write(vals)

    def unlink(self):
        self._ensure_mfgs_open(
            (record.manufacture_id for record in self),
            _('لا يمكن حذف سجل إنتاج يومي لأمر تصنيع مكتمل أو مؤرشف.'),
        )
        return super().unlink()