# -*- coding: utf-8 -*-
import base64
import io
import re
from collections import defaultdict

import xlsxwriter

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

from ..constants import ORDER_LINE_STATE_SELECTION, PACKAGE_MULTIPLIER

_LOCKED_MFG_STATES = ('in_progress', 'done')
_PIER2PIER_HEADERS = (
    'Name',
    'Length (cm)',
    'Width (cm)',
    'Height (cm)',
    'Weight (kg)',
    'Quantity',
    'Rotation',
)
_PIER2PIER_SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\s]+')


class Order(models.Model):
    _name = 'spike.order'
    _description = 'Spike Order'
    _order = 'sequence, id'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(default=True, tracking=True)
    contact_id = fields.Many2one('spike.contact', string='Contact', index=True)
    name = fields.Char(string='Operation Name', required=True, tracking=True)
    date = fields.Date(string='Date', default=fields.Date.today, tracking=True)
    booking_date = fields.Date(string='Booking Date', tracking=True)
    ready_date = fields.Date(string='Ready Date', tracking=True)
    cutoff_date = fields.Date(string='Cutoff Date', tracking=True)
    image = fields.Binary(string='Operation Image')

    state = fields.Selection([
        ('draft', 'Draft'),
        ('in_progress', 'In Progress'),
        ('done', 'Done'),
    ], string='State', default='draft', tracking=True, index=True)

    total_products = fields.Integer(string='Total Products', compute='_compute_total_products', store=True, tracking=True)
    total_weight = fields.Float(string='Total Weight (kg)', compute='_compute_total_weight', store=True, tracking=True)
    total_oil_weight = fields.Float(string='Total Oil Weight (kg)', compute='_compute_total_oil_weight', store=True)
    total_cbm = fields.Float(string='Total Volume (CBM)', compute='_compute_total_cbm', store=True, digits=(10, 3))

    manufacture_count = fields.Integer(string='Manufacture Orders', compute='_compute_manufacture_count')
    ready_to_close = fields.Boolean(
        string='جاهز للإغلاق',
        compute='_compute_ready_to_close',
        store=True,
        index=True,
    )
    has_partial_mfg_close = fields.Boolean(
        string='يحتوي إغلاقاً جزئياً',
        compute='_compute_ready_to_close',
        store=True,
    )

    order_line_ids = fields.One2many('spike.order.line', 'order_id', string='Order Lines', tracking=True, copy=True)
    notes = fields.Text(string='Notes', tracking=True)

    @api.depends('order_line_ids.total_weight')
    def _compute_total_weight(self):
        for order in self:
            order.total_weight = sum(line.total_weight for line in order.order_line_ids)

    @api.depends('order_line_ids.quantity')
    def _compute_total_products(self):
        for order in self:
            order.total_products = sum(line.quantity for line in order.order_line_ids)

    @api.depends('order_line_ids.line_oil_weight')
    def _compute_total_oil_weight(self):
        for order in self:
            order.total_oil_weight = sum(line.line_oil_weight for line in order.order_line_ids)

    @api.depends('order_line_ids.line_cbm')
    def _compute_total_cbm(self):
        for order in self:
            order.total_cbm = sum(line.line_cbm for line in order.order_line_ids)

    def _compute_manufacture_count(self):
        counts = {}
        existing = self.filtered('id')
        if existing:
            for order, count in self.env['spike.manufacture']._read_group(
                domain=[('order_id', 'in', existing.ids), ('active', '=', True)],
                groupby=['order_id'],
                aggregates=['__count'],
            ):
                if order:
                    counts[order.id] = count
        for order in self:
            order.manufacture_count = counts.get(order.id, 0)

    @api.depends(
        'state',
        'active',
        'order_line_ids',
        'order_line_ids.manufacture_ids',
        'order_line_ids.manufacture_ids.state',
        'order_line_ids.manufacture_ids.active',
        'order_line_ids.manufacture_ids.q_remaining',
    )
    def _compute_ready_to_close(self):
        open_orders = self.filtered(lambda o: o.state != 'done' and o.active and o.order_line_ids)
        mfg_by_line = defaultdict(list)
        if open_orders:
            active_mfgs = open_orders.mapped('order_line_ids')._get_manufactures(active_only=True)
            for mfg in active_mfgs:
                mfg_by_line[mfg.order_line_id.id].append(mfg)

        for order in self:
            if order.state == 'done' or not order.active or not order.order_line_ids:
                order.ready_to_close = False
                order.has_partial_mfg_close = False
                continue

            all_done = True
            has_partial = False
            for line in order.order_line_ids:
                line_mfgs = mfg_by_line.get(line.id) if line.id else None
                if not line_mfgs or not all(m.state == 'done' for m in line_mfgs):
                    all_done = False
                    has_partial = False
                    break
                if any((m.q_remaining or 0) > 0 for m in line_mfgs):
                    has_partial = True

            order.ready_to_close = all_done
            order.has_partial_mfg_close = all_done and has_partial

    def _ensure_has_lines(self, target_state):
        for order in self:
            if order.order_line_ids:
                continue
            if target_state == 'in_progress':
                raise UserError(_(
                    'يرجى إضافة بند واحد على الأقل قبل بدء تنفيذ الطلب "%s".'
                ) % order.display_name)
            raise UserError(_(
                'لا يمكن إنهاء الطلب "%s" بدون بنود.'
            ) % order.display_name)

    def action_generate_manufactures(self):
        self.ensure_one()
        if not self.order_line_ids:
            raise UserError(_('لا توجد بنود في هذا الطلب لإنشاء أوامر تصنيع لها.'))

        existing_line_ids = set(
            self.order_line_ids._get_manufactures(active_only=True).mapped('order_line_id').ids
        )
        vals_list = [
            {
                'order_line_id': line.id,
                'sequence': line.sequence,
            }
            for line in self.order_line_ids
            if line.id not in existing_line_ids
        ]
        if not vals_list:
            raise UserError(_('جميع بنود هذا الطلب مرتبطة بأوامر تصنيع نشطة بالفعل.'))

        self.env['spike.manufacture'].create(vals_list)
        self.message_post(
            body=_('تم توليد عدد (%s) أمر تصنيع تلقائياً لبنود الطلب.') % len(vals_list)
        )
        return self.action_view_manufactures()

    def action_view_manufactures(self):
        self.ensure_one()
        return {
            'name': _('أوامر التصنيع - %s') % self.name,
            'type': 'ir.actions.act_window',
            'res_model': 'spike.manufacture',
            'view_mode': 'kanban,list,form',
            'domain': [('order_id', '=', self.id)],
            'context': {'default_order_id': self.id},
        }

    def _validate_pier2pier_export(self):
        if not self.order_line_ids:
            raise UserError(_('لا توجد بنود في هذا الطلب لتصديرها.'))

        missing_rules = sorted({
            f"الفئة: {line.product_id.category_id.display_name or 'غير محددة'} | الحجم: {line.volume or 0} لتر (المنتج: {line.product_id.display_name})"
            for line in self.order_line_ids
            if (line.carton_length or 0) <= 0 or (line.carton_width or 0) <= 0 or (line.carton_height or 0) <= 0
        })
        if missing_rules:
            raise UserError(_(
                'يرجى تعريف أبعاد الكرتونة في قائمة (أبعاد الكراتين) للحالات التالية قبل التصدير:\n- %s'
            ) % '\n- '.join(missing_rules))

        missing_weights = sorted({
            line.product_id.display_name
            for line in self.order_line_ids
            if (line.package_weight or 0) <= 0
        })
        if missing_weights:
            raise UserError(_(
                'يرجى إدخال وزن الكرتونة (Package Weight) في بطاقة المنتجات التالية قبل التصدير لحساب حمولة الحاوية بدقة:\n- %s'
            ) % '\n- '.join(missing_weights))

    def _build_pier2pier_excel_bytes(self):
        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, {'in_memory': True})
        try:
            sheet = workbook.add_worksheet('Pier2Pier Cargo')
            header_fmt = workbook.add_format({
                'bold': True,
                'font_color': '#FFFFFF',
                'bg_color': '#1B2A4A',
                'border': 1,
                'align': 'center',
                'valign': 'vcenter',
            })
            text_fmt = workbook.add_format({
                'border': 1,
                'align': 'left',
                'valign': 'vcenter',
            })
            num_fmt = workbook.add_format({
                'border': 1,
                'align': 'right',
                'valign': 'vcenter',
                'num_format': '#,##0.00',
            })
            int_fmt = workbook.add_format({
                'border': 1,
                'align': 'right',
                'valign': 'vcenter',
                'num_format': '#,##0',
            })

            sheet.set_row(0, 26)
            for col, title in enumerate(_PIER2PIER_HEADERS):
                sheet.write(0, col, title, header_fmt)

            for row_idx, line in enumerate(self.order_line_ids, start=1):
                sheet.set_row(row_idx, 20)
                rotation_mode = 'All' if line.product_id.allow_rotation else 'Upright'
                sheet.write(row_idx, 0, line.name or line.product_id.display_name, text_fmt)
                sheet.write_number(row_idx, 1, line.carton_length or 0.0, num_fmt)
                sheet.write_number(row_idx, 2, line.carton_width or 0.0, num_fmt)
                sheet.write_number(row_idx, 3, line.carton_height or 0.0, num_fmt)
                sheet.write_number(row_idx, 4, line.package_weight or 0.0, num_fmt)
                sheet.write_number(row_idx, 5, line.quantity or 0, int_fmt)
                sheet.write(row_idx, 6, rotation_mode, text_fmt)

            sheet.set_column(0, 0, 36)
            sheet.set_column(1, 5, 15)
            sheet.set_column(6, 6, 14)
        finally:
            workbook.close()
        return output.getvalue()

    def _replace_export_attachment(self, filename, content_bytes):
        Attachment = self.env['ir.attachment']
        Attachment.search([
            ('res_model', '=', self._name),
            ('res_id', '=', self.id),
            ('name', '=', filename),
        ]).unlink()
        return Attachment.create({
            'name': filename,
            'type': 'binary',
            'datas': base64.b64encode(content_bytes),
            'res_model': self._name,
            'res_id': self.id,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        })

    def action_export_pier2pier_excel(self):
        self.ensure_one()
        self._validate_pier2pier_export()
        excel_bytes = self._build_pier2pier_excel_bytes()

        safe_name = _PIER2PIER_SAFE_NAME_RE.sub('_', (self.name or 'Order')).strip('_') or 'Order'
        filename = f'Pier2Pier_{safe_name}.xlsx'
        attachment = self._replace_export_attachment(filename, excel_bytes)

        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'self',
        }

    def copy(self, default=None):
        default = dict(default or {})
        default.setdefault('state', 'draft')
        default.setdefault('date', fields.Date.today())
        default.setdefault('booking_date', False)
        default.setdefault('ready_date', False)
        default.setdefault('cutoff_date', False)
        new_orders = self.env[self._name]
        for order in self:
            vals = dict(default)
            vals.setdefault('name', _('%s (نسخة)') % order.name)
            new_orders |= super(Order, order).copy(vals)
        return new_orders

    def write(self, vals):
        archive_mfgs = self.env['spike.manufacture']
        if 'active' in vals and not vals['active']:
            archive_mfgs = self.mapped('order_line_ids')._get_manufactures(active_only=True)
            produced_mfg = archive_mfgs.filtered(lambda m: (m.q_finished or 0) > 0)[:1]
            if produced_mfg:
                order_name = produced_mfg.order_line_id.order_id.display_name
                raise UserError(_(
                    'لا يمكن أرشفة الطلب "%s" لوجود أمر تصنيع يحتوي على كميات منتجة ومسحوبة من المخزن بالفعل (#%s).'
                ) % (order_name, produced_mfg.id))

        new_state = vals.get('state')
        check_lines = new_state in ('in_progress', 'done')
        old_states = {order.id: order.state for order in self} if check_lines else {}

        res = super().write(vals)

        if check_lines:
            self.filtered(lambda o: old_states.get(o.id) != new_state)._ensure_has_lines(new_state)

        if archive_mfgs:
            archive_mfgs.exists().write({'active': False})

        return res

    def unlink(self):
        for order in self:
            if order.state in _LOCKED_MFG_STATES:
                raise UserError(_(
                    'لا يمكن حذف الطلب "%s" لأنه قيد التنفيذ أو مكتمل. يمكنك أرشفته بدلاً من حذفه.'
                ) % order.display_name)

        all_mfgs = self.mapped('order_line_ids')._get_manufactures()
        locked_mfg = self.env['spike.order.line']._find_locked_manufacture(all_mfgs)
        if locked_mfg:
            order_name = locked_mfg.order_line_id.order_id.display_name
            raise UserError(_(
                'لا يمكن حذف الطلب "%s" لوجود أمر تصنيع قيد التنفيذ أو مكتمل أو يحتوي كميات منتجة (#%s).'
            ) % (order_name, locked_mfg.id))

        if all_mfgs:
            all_mfgs.unlink()
        return super().unlink()

    def draft(self):
        self.write({'state': 'draft'})

    def in_progress(self):
        self._ensure_has_lines('in_progress')
        self.write({'state': 'in_progress'})

    def done(self):
        to_done = self.filtered(lambda o: o.state != 'done')
        if not to_done:
            return
        to_done._ensure_has_lines('done')
        to_done.write({'state': 'done'})
        for order in to_done:
            unfinished = order.order_line_ids.filtered(lambda l: l.state != 'done')
            if unfinished:
                order.message_post(
                    body=_('تنبيه: تم إغلاق الطلب مع وجود عدد (%s) بند لم تكتمل أوامر تصنيعه بعد.') % len(unfinished)
                )


class OrderLine(models.Model):
    _name = 'spike.order.line'
    _description = 'Spike Order Line'
    _order = 'sequence, id'
    _inherit = ['mail.thread', 'mail.activity.mixin']

    sequence = fields.Integer(string='Sequence', default=10)

    order_id = fields.Many2one('spike.order', string='Order', required=True, ondelete='cascade', index=True)
    product_id = fields.Many2one('spike.product', string='Product', required=True, tracking=True, index=True)
    image = fields.Binary(string='Image', related='product_id.image', readonly=True)
    name = fields.Char(string='Product Name', related='product_id.name', store=True, readonly=True, tracking=True)
    volume = fields.Integer(string='Volume', related='product_id.volume', store=True, readonly=True)

    product_package = fields.Selection(related='product_id.product_package', string='Product Package', store=True, readonly=True, tracking=True)
    package_weight = fields.Float(string='Package Weight (kg)', related='product_id.package_weight', readonly=True, store=True, tracking=True)
    quantity = fields.Integer(string='Quantity', required=True, default=1, tracking=True)
    total_weight = fields.Float(string='Total Weight (kg)', compute='_compute_total_weight', store=True)

    carton_length = fields.Float(string='Length (cm)', related='product_id.carton_length', readonly=True)
    carton_width = fields.Float(string='Width (cm)', related='product_id.carton_width', readonly=True)
    carton_height = fields.Float(string='Height (cm)', related='product_id.carton_height', readonly=True)
    line_cbm = fields.Float(string='Volume (CBM)', compute='_compute_line_cbm', store=True, digits=(10, 3))

    manufacture_ids = fields.One2many('spike.manufacture', 'order_line_id', string='Manufactures')
    state = fields.Selection(
        selection=ORDER_LINE_STATE_SELECTION,
        string='State',
        compute='_compute_state',
        store=True,
        readonly=True,
        tracking=True,
        index=True,
    )

    oil_id = fields.Many2one('spike.oil', string='Oil', related='product_id.oil_id', readonly=True, store=True)
    oil_weight = fields.Float(string='Oil Weight (kg)', related='oil_id.weight', readonly=True, store=True)
    line_oil_weight = fields.Float(string='Total Oil Weight (kg)', compute='_compute_line_oil_weight', readonly=True, store=True)

    @api.constrains('quantity')
    def _check_positive_quantity(self):
        for line in self:
            if (line.quantity or 0) <= 0:
                raise ValidationError(_('يجب أن تكون كمية المنتج في بند الطلب أكبر من الصفر.'))

    @api.depends('package_weight', 'quantity')
    def _compute_total_weight(self):
        for line in self:
            line.total_weight = (line.package_weight or 0.0) * (line.quantity or 0)

    @api.depends(
        'product_id.dimension_rule_id.carton_length',
        'product_id.dimension_rule_id.carton_width',
        'product_id.dimension_rule_id.carton_height',
        'quantity',
    )
    def _compute_line_cbm(self):
        for line in self:
            unit_cbm = (
                (line.carton_length or 0.0)
                * (line.carton_width or 0.0)
                * (line.carton_height or 0.0)
            ) / 1_000_000.0
            line.line_cbm = unit_cbm * (line.quantity or 0)

    @api.depends('oil_weight', 'quantity', 'product_package')
    def _compute_line_oil_weight(self):
        for line in self:
            multiplier = PACKAGE_MULTIPLIER.get(line.product_package, 1)
            line.line_oil_weight = (line.oil_weight or 0.0) * (line.quantity or 0) * multiplier

    @api.depends('manufacture_ids.state', 'manufacture_ids.active')
    def _compute_state(self):
        for line in self:
            active_mfg = line.manufacture_ids.filtered('active')[:1]
            line.state = active_mfg.state or 'draft'

    def _get_manufactures(self, active_only=False):
        line_ids = self.filtered('id').ids
        if not line_ids:
            return self.env['spike.manufacture']
        domain = [('order_line_id', 'in', line_ids)]
        if active_only:
            domain.append(('active', '=', True))
        return self.env['spike.manufacture'].with_context(active_test=False).search(domain)

    @api.model
    def _find_locked_manufacture(self, all_mfgs):
        return all_mfgs.filtered(
            lambda m: m.state in _LOCKED_MFG_STATES or (m.q_finished or 0) > 0
        )[:1]

    def _check_quantity_not_below_produced(self, new_qty, active_mfgs):
        max_finished_by_line = {}
        for mfg in active_mfgs:
            lid = mfg.order_line_id.id
            max_finished_by_line[lid] = max(max_finished_by_line.get(lid, 0), mfg.q_finished or 0)
        for line in self:
            max_finished = max_finished_by_line.get(line.id, 0)
            if new_qty < max_finished:
                raise ValidationError(_(
                    'لا يمكن تقليل كمية البند "%s" إلى (%s) لأن الكمية المصنّعة بالفعل هي (%s).'
                ) % (line.display_name, new_qty, max_finished))

    def _check_product_change_allowed(self, new_product_id, active_mfgs):
        changed_lines = self.filtered(lambda l: l.product_id.id != new_product_id)
        if not changed_lines:
            return
        existing_mfg = active_mfgs.filtered(lambda m: m.order_line_id in changed_lines)[:1]
        if existing_mfg:
            raise UserError(_(
                'لا يمكن تغيير المنتج في البند "%s" لوجود أمر تصنيع نشط مرتبط به (#%s) '
                'حتى لا تبقى مستهلكات المنتج القديم غير متطابقة. '
                'يرجى حذف أمر التصنيع (إذا كان مسودة بدون إنتاج) أو إنشاء بند جديد.'
            ) % (existing_mfg.order_line_id.display_name, existing_mfg.id))

    def write(self, vals):
        check_qty = 'quantity' in vals
        check_product = 'product_id' in vals

        new_qty = None
        if check_qty:
            new_qty = vals['quantity'] or 0
            if new_qty <= 0:
                raise ValidationError(_('يجب أن تكون كمية المنتج في بند الطلب أكبر من الصفر.'))

        track_alloc = check_qty or check_product
        active_mfgs = self._get_manufactures(active_only=True) if track_alloc else self.env['spike.manufacture']

        if check_qty and active_mfgs:
            self._check_quantity_not_below_produced(new_qty, active_mfgs)

        if check_product and active_mfgs:
            self._check_product_change_allowed(vals['product_id'], active_mfgs)

        old_c_ids = active_mfgs.mapped('manufacture_line_ids.consumable_id').ids if track_alloc else []
        old_o_ids = active_mfgs.mapped('oil_id').ids if track_alloc else []

        res = super().write(vals)
        if track_alloc and active_mfgs:
            new_mfgs = active_mfgs.exists()
            self.env['spike.manufacture']._schedule_sibling_allocations(
                consumable_ids=old_c_ids + new_mfgs.mapped('manufacture_line_ids.consumable_id').ids,
                oil_ids=old_o_ids + new_mfgs.mapped('oil_id').ids,
            )
        return res

    def unlink(self):
        all_mfgs = self._get_manufactures()
        locked_mfg = self._find_locked_manufacture(all_mfgs)
        if locked_mfg:
            raise UserError(_(
                'لا يمكن حذف البند "%s" لوجود أمر تصنيع قيد التنفيذ أو مكتمل أو يحتوي كميات منتجة (#%s).'
            ) % (locked_mfg.order_line_id.display_name, locked_mfg.id))

        if all_mfgs:
            all_mfgs.unlink()
        return super().unlink()
