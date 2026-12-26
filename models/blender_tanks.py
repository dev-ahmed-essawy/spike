# -*- coding: utf-8 -*-
import json
from psycopg2 import sql
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


TANK_TYPES = [
    ('raw', 'زيت خام'),
    ('main_mixer', 'الخلاطة الرئيسية'),
    ('sn300', 'SN300'),
    ('sn900', 'SN900'),
    ('mixer', 'خلاطة'),
    ('final', 'تانك تعبئة'),
]

MOVE_TYPES = [
    ('opening', 'رصيد افتتاحي'),
    ('raw_receipt', 'استقبال خام'),
    ('main_mix_in', 'شحن الخلاطة الرئيسية'),
    ('main_mix_out', 'سحب إلى الخلاطة الرئيسية'),
    ('convert_out', 'تحويل من الخلاطة الرئيسية'),
    ('convert_in', 'وارد من الخلاطة الرئيسية'),
    ('transfer_out', 'تحويل صادر'),
    ('transfer_in', 'تحويل وارد'),
    ('mixer_out', 'سحب للخلاطة'),
    ('mixer_in', 'شحن خلاطة'),
    ('dispatch_out', 'تفريغ من الخلاطة'),
    ('fill_in', 'استلام للتعبئة'),
    ('manual_out', 'سحب تعبئة يدوي'),
    ('reset', 'تصفير مخزون'),
    ('reversal', 'عكس عملية'),
]

ADDITIVE_UNITS = [
    ('bag', 'شيكارة'),
    ('kg', 'كجم'),
    ('jerrycan', 'جركن'),
    ('drum', 'برميل'),
    ('liter', 'لتر'),
    ('other', 'أخرى'),
]

QTY_UNITS = [
    ('kg', 'كجم'),
    ('ton', 'طن (×1000)'),
]

# ربط أسماء الحقول الفعلية في موديل spike.oil (قراءة فقط للمطابقة البصرية)
# ضع 'available_stock' قبل 'stock' إذا أردت المقارنة بالصافي المتاح بعد خصم أوامر التصنيع المفتوحة.
OIL_IDEAL_FIELD_CANDIDATES = (
    'stock', 'available_stock', 'ideal_stock', 'theoretical_qty',
    'current_qty', 'stock_qty', 'qty_available', 'available_qty',
    'qty_kg', 'balance', 'quantity',
)
OIL_CONSUMED_FIELD_CANDIDATES = (
    'consumed_mfg', 'consumed_qty', 'qty_consumed', 'total_consumed',
)
OIL_REQUIRED_FIELD_CANDIDATES = (
    'reserved_stock', 'required_open', 'required_qty', 'qty_required',
    'pending_qty', 'needed_qty',
)

_RAW_RECEIPT_ONLY_MSG = 'التعديل والحذف متاحان لوصولات استقبال تانك الزيت الخام فقط.'


def _r2(val):
    v = round(float(val or 0.0), 2)
    return 0.0 if v == 0.0 else v


def _to_kg(qty, unit):
    try:
        q = float(qty or 0.0)
    except (TypeError, ValueError):
        return 0.0
    factor = 1000.0 if unit == 'ton' else 1.0
    return _r2(q * factor)


def _fmt_num(val):
    v = _r2(val)
    if abs(v - int(v)) < 0.001:
        return f"{int(round(v)):,}"
    return f"{v:,.2f}"


def _fmt_dt(env, dt):
    if not dt:
        return ''
    try:
        local_dt = fields.Datetime.context_timestamp(env.user, dt)
        return local_dt.strftime('%Y-%m-%d %H:%M')
    except Exception:
        return fields.Datetime.to_string(dt)[:16]


def _parse_int(val, error_msg):
    try:
        return int(val)
    except (TypeError, ValueError):
        raise UserError(error_msg)


def _display_tank_name(tank, snapshot_name):
    if tank:
        return tank.name
    if snapshot_name:
        return f"{snapshot_name} (محذوف)"
    return '-'


def _pick_first_numeric(record, candidates):
    for fname in candidates:
        if fname in record._fields:
            fobj = record._fields[fname]
            if fobj.type in ('float', 'integer', 'monetary'):
                return _r2(record[fname]), True
    return 0.0, False


def _calc_oil_reconcile(oil_record):
    ideal, has_ideal = _pick_first_numeric(oil_record, OIL_IDEAL_FIELD_CANDIDATES)
    consumed, _ = _pick_first_numeric(oil_record, OIL_CONSUMED_FIELD_CANDIDATES)
    required, _ = _pick_first_numeric(oil_record, OIL_REQUIRED_FIELD_CANDIDATES)
    return ideal, consumed, required, has_ideal


def _compute_raw_receipt_limits(current_kg, min_balance_from_here, has_reset_after):
    """حساب صلاحية حذف/تعديل وصل زيت خام بناءً على أقل رصيد تراكمي من لحظة الوصل وبعدها."""
    qty = _r2(current_kg)
    min_bal = _r2(min_balance_from_here)

    if has_reset_after:
        msg = 'لا يمكن تعديل أو حذف الوصل لأن التانك خضع لعملية تصفير رصيد بعده.'
        return {
            'current_kg': qty,
            'min_balance_after': min_bal,
            'used_kg': qty,
            'min_allowed_kg': qty,
            'deficit_kg': 0.0,
            'has_reset_after': True,
            'can_edit': False,
            'can_delete': False,
            'delete_block_reason': msg,
            'edit_block_reason': msg,
        }

    if qty <= 0:
        msg = 'كمية الوصل غير صالحة.'
        return {
            'current_kg': qty,
            'min_balance_after': min_bal,
            'used_kg': 0.0,
            'min_allowed_kg': 0.0,
            'deficit_kg': 0.0,
            'has_reset_after': False,
            'can_edit': False,
            'can_delete': False,
            'delete_block_reason': msg,
            'edit_block_reason': msg,
        }

    if min_bal >= qty:
        return {
            'current_kg': qty,
            'min_balance_after': min_bal,
            'used_kg': 0.0,
            'min_allowed_kg': 0.0,
            'deficit_kg': 0.0,
            'has_reset_after': False,
            'can_edit': True,
            'can_delete': True,
            'delete_block_reason': '',
            'edit_block_reason': '',
        }

    used = _r2(qty - max(0.0, min_bal))
    deficit = _r2(-min_bal) if min_bal < 0 else 0.0
    if deficit > 0:
        reason = (
            f"تم سحب كامل رصيد الوصل ({_fmt_num(qty)} كجم) مع وجود عجز لاحق ({_fmt_num(deficit)} كجم). "
            f"لا يمكن حذفه أو تقليله عن {_fmt_num(qty)} كجم، ويمكن زيادته فقط."
        )
    else:
        reason = (
            f"تم السحب من رصيد هذا الوصل بالفعل ({_fmt_num(used)} كجم من أصل {_fmt_num(qty)} كجم). "
            f"لا يمكن حذفه، ويمكن تعديل قيمته بحيث لا تقل عن {_fmt_num(used)} كجم."
        )

    return {
        'current_kg': qty,
        'min_balance_after': min_bal,
        'used_kg': used,
        'min_allowed_kg': used,
        'deficit_kg': deficit,
        'has_reset_after': False,
        'can_edit': True,
        'can_delete': False,
        'delete_block_reason': reason,
        'edit_block_reason': '',
    }


class SpikeBlenderTank(models.Model):
    _name = 'spike.blender.tank'
    _description = 'تانك / خلاطة الزيت (5 مراحل)'
    _order = 'tank_type, id'

    name = fields.Char(string='الاسم', required=True)
    tank_type = fields.Selection(
        TANK_TYPES,
        string='المرحلة / النوع',
        required=True,
        default='raw',
    )
    capacity_kg = fields.Float(string='السعة الاستيعابية (كجم)', default=15000.0)
    tolerance_pct = fields.Float(string='هامش التفاوت المرن (%)', default=5.0)

    opening_qty = fields.Float(string='رصيد افتتاحي', default=0.0)
    opening_unit = fields.Selection(QTY_UNITS, string='وحدة الرصيد الافتتاحي', default='kg')

    move_ids = fields.One2many('spike.blender.move', 'tank_id', string='حركات الزيت')
    additive_ids = fields.One2many('spike.blender.additive', 'tank_id', string='سجل الإضافات الوصفية')
    additive_count = fields.Integer(string='عدد الإضافات', compute='_compute_additive_count')

    current_qty_kg = fields.Float(
        string='الرصيد الفعلي (كجم)',
        compute='_compute_quantities',
        store=True,
    )
    current_qty_ton = fields.Float(
        string='الرصيد بالطن',
        compute='_compute_quantities',
        store=True,
    )
    fill_pct = fields.Float(
        string='نسبة الامتلاء (%)',
        compute='_compute_fill_pct',
        store=True,
    )
    # تتبّع تركيبة الزيت الحالية داخل الخلاطة (المرحلة 4)
    mix_sn300_kg = fields.Float(string='محتوى SN300 بالخلاطة (كجم)', default=0.0)
    mix_sn900_kg = fields.Float(string='محتوى SN900 بالخلاطة (كجم)', default=0.0)

    est_min_kg = fields.Float(string='الحد التقديري الأدنى (كجم)', compute='_compute_est_range')
    est_max_kg = fields.Float(string='الحد التقديري الأعلى (كجم)', compute='_compute_est_range')
    last_reset_info = fields.Char(string='آخر تصفير', readonly=True)

    # ربط اختياري لتانكات التعبئة (المرحلة 5) للمقارنة فقط — لا يعدّل رصيد spike.oil
    oil_id = fields.Many2one(
        'spike.oil',
        string='ربط اختياري مع spike.oil',
        ondelete='set null',
    )

    @api.constrains('capacity_kg', 'tolerance_pct', 'opening_qty')
    def _check_positive_config(self):
        for rec in self:
            if rec.capacity_kg < 0:
                raise ValidationError('السعة الاستيعابية يجب أن تكون صفراً أو موجبة.')
            if rec.tolerance_pct < 0 or rec.tolerance_pct > 100:
                raise ValidationError('هامش التفاوت المرن يجب أن يكون بين 0 و 100%.')
            if rec.opening_qty < 0:
                raise ValidationError('الرصيد الافتتاحي لا يكون سالباً.')

    def write(self, vals):
        if 'tank_type' in vals:
            for rec in self:
                if rec.tank_type != vals['tank_type']:
                    raise UserError('لا يمكن تغيير نوع/مرحلة الوحدة بعد إنشائها.')
        return super().write(vals)

    @api.depends('move_ids.delta_kg')
    def _compute_quantities(self):
        for rec in self:
            qty = _r2(sum(rec.move_ids.mapped('delta_kg')))
            rec.current_qty_kg = qty
            rec.current_qty_ton = _r2(qty / 1000.0)

    @api.depends('current_qty_kg', 'capacity_kg')
    def _compute_fill_pct(self):
        for rec in self:
            if rec.capacity_kg > 0:
                pct = (rec.current_qty_kg / rec.capacity_kg) * 100.0
                rec.fill_pct = max(0.0, min(100.0, round(pct, 1)))
            else:
                rec.fill_pct = 0.0

    @api.depends('current_qty_kg', 'tolerance_pct')
    def _compute_est_range(self):
        for rec in self:
            if rec.current_qty_kg > 0:
                tol = rec.tolerance_pct / 100.0
                rec.est_min_kg = round(rec.current_qty_kg * (1.0 - tol), 0)
                rec.est_max_kg = round(rec.current_qty_kg * (1.0 + tol), 0)
            else:
                rec.est_min_kg = 0.0
                rec.est_max_kg = 0.0

    @api.depends('additive_ids')
    def _compute_additive_count(self):
        for rec in self:
            rec.additive_count = len(rec.additive_ids)

    @api.model
    def _migrate_v2_to_v3_stages(self):
        """ترحيل لمرة واحدة فقط من التسميات القديمة (final=خلاطة، ready=جاهز) إلى (mixer=خلاطة، final=تعبئة)."""
        icp = self.env['ir.config_parameter'].sudo()
        if icp.get_param('spike.blender_v3_migrated') == '1':
            return

        cr = self.env.cr
        cr.execute("SELECT 1 FROM spike_blender_tank WHERE tank_type = 'ready' LIMIT 1")
        has_ready = bool(cr.fetchone())
        cr.execute("SELECT 1 FROM spike_blender_move WHERE move_type IN ('blend_in', 'blend_out') LIMIT 1")
        has_old_moves = bool(cr.fetchone())

        if has_ready or has_old_moves:
            # الترتيب حرج جداً: final -> mixer أولاً، ثم ready -> final
            cr.execute("UPDATE spike_blender_tank SET tank_type = 'mixer' WHERE tank_type = 'final'")
            cr.execute("UPDATE spike_blender_tank SET tank_type = 'final' WHERE tank_type = 'ready'")

            for tbl, col in (
                ('spike_blender_move', 'tank_type_snapshot'),
                ('spike_blender_additive', 'tank_type_snapshot'),
                ('spike_blender_batch_line', 'source_type_snapshot'),
            ):
                cr.execute("SELECT to_regclass(%s)", (tbl,))
                if cr.fetchone()[0]:
                    cr.execute(
                        sql.SQL("UPDATE {tbl} SET {col} = 'mixer' WHERE {col} = 'final'").format(
                            tbl=sql.Identifier(tbl), col=sql.Identifier(col)
                        )
                    )
                    cr.execute(
                        sql.SQL("UPDATE {tbl} SET {col} = 'final' WHERE {col} = 'ready'").format(
                            tbl=sql.Identifier(tbl), col=sql.Identifier(col)
                        )
                    )

            cr.execute("UPDATE spike_blender_move SET move_type = 'mixer_out' WHERE move_type = 'blend_out'")
            cr.execute("UPDATE spike_blender_move SET move_type = 'mixer_in' WHERE move_type = 'blend_in'")
            self.env.invalidate_all()

        icp.set_param('spike.blender_v3_migrated', '1')

    def _normalize_mixer_comp(self):
        for tk in self:
            if tk.tank_type != 'mixer':
                continue
            qty = _r2(tk.current_qty_kg)
            if qty <= 0:
                if tk.mix_sn300_kg or tk.mix_sn900_kg:
                    tk.write({'mix_sn300_kg': 0.0, 'mix_sn900_kg': 0.0})
                continue
            s3 = max(0.0, _r2(tk.mix_sn300_kg))
            s9 = max(0.0, _r2(tk.mix_sn900_kg))
            tot = _r2(s3 + s9)
            if tot <= 0:
                if tk.mix_sn300_kg != 0.0 or tk.mix_sn900_kg != 0.0:
                    tk.write({'mix_sn300_kg': 0.0, 'mix_sn900_kg': 0.0})
            elif abs(tot - qty) > 0.05:
                r3 = s3 / tot
                new_s3 = _r2(qty * r3)
                new_s9 = _r2(qty - new_s3)
                tk.write({'mix_sn300_kg': new_s3, 'mix_sn900_kg': new_s9})

    def _active_additives(self):
        self.ensure_one()
        return self.env['spike.blender.additive'].search([
            ('tank_id', '=', self.id),
            ('batch_ref', 'in', (False, '')),
            ('cleared_at', 'in', (False, '')),
        ], order='date desc, id desc')

    @api.model_create_multi
    def create(self, vals_list):
        tanks = super().create(vals_list)
        Move = self.env['spike.blender.move']
        for tank, vals in zip(tanks, vals_list):
            op_kg = _to_kg(vals.get('opening_qty', 0.0), vals.get('opening_unit', 'kg'))
            if op_kg > 0:
                Move.create({
                    'tank_id': tank.id,
                    'move_type': 'opening',
                    'delta_kg': op_kg,
                    'reference': '-',
                    'notes': 'رصيد افتتاحي',
                })
        return tanks

    def unlink(self):
        if not self.env.context.get('force_blender_delete'):
            for tank in self:
                can_del, reason = tank._delete_check()
                if not can_del:
                    raise UserError(f'لا يمكن حذف "{tank.name}": {reason}')

        snapshot_targets = (
            ('spike.blender.move', 'tank_id', lambda t: {
                'tank_name_snapshot': t.name,
                'tank_type_snapshot': t.tank_type,
            }),
            ('spike.blender.mixer.load', 'mixer_tank_id', lambda t: {
                'mixer_tank_name_snapshot': t.name,
            }),
            ('spike.blender.mixer.load.line', 'source_tank_id', lambda t: {
                'source_tank_name_snapshot': t.name,
                'source_type_snapshot': t.tank_type,
            }),
            ('spike.blender.batch', 'mixer_tank_id', lambda t: {
                'mixer_tank_name_snapshot': t.name,
            }),
            ('spike.blender.batch', 'dest_tank_id', lambda t: {
                'dest_tank_name_snapshot': t.name,
            }),
            ('spike.blender.batch.line', 'source_tank_id', lambda t: {
                'source_tank_name_snapshot': t.name,
                'source_type_snapshot': t.tank_type,
            }),
            ('spike.blender.additive', 'tank_id', lambda t: {
                'tank_name_snapshot': t.name,
                'tank_type_snapshot': t.tank_type,
            }),
        )
        for tank in self:
            for model_name, field_name, vals_fn in snapshot_targets:
                self.env[model_name].search([(field_name, '=', tank.id)]).write(vals_fn(tank))
        return super().unlink()

    def _delete_check(self):
        self.ensure_one()
        if _r2(self.current_qty_kg) != 0:
            return False, 'يجب تصفير الرصيد أولاً قبل الحذف.'
        if self._bulk_has_history_ids([self.id]):
            return False, 'مرتبطة بسجل تاريخي — نحتفظ بها لدقة السجلات.'
        return True, ''

    def _bulk_has_history_ids(self, tank_ids):
        """إرجاع set من معرّفات التانكات المرتبطة بأي سجل تاريخي باستعلامات مجمّعة (تفادي N+1)."""
        if not tank_ids:
            return set()
        used = set()
        for model_name, field_name in (
            ('spike.blender.move', 'tank_id'),
            ('spike.blender.mixer.load', 'mixer_tank_id'),
            ('spike.blender.mixer.load.line', 'source_tank_id'),
            ('spike.blender.batch', 'mixer_tank_id'),
            ('spike.blender.batch', 'dest_tank_id'),
            ('spike.blender.batch.line', 'source_tank_id'),
            ('spike.blender.additive', 'tank_id'),
        ):
            rows = self.env[model_name]._read_group(
                domain=[(field_name, 'in', tank_ids)],
                groupby=[field_name],
                aggregates=['__count'],
            )
            for rec, _cnt in rows:
                if rec:
                    used.add(rec.id)
        return used

    def _reset_balance(self, reason='تصفير عند النفاد', mark_additives=True, reference='-'):
        Move = self.env['spike.blender.move']
        now = fields.Datetime.now()
        now_str = _fmt_dt(self.env, now)
        last_diff = 0.0
        for tank in self:
            diff = _r2(tank.current_qty_kg)
            if tank.tank_type == 'mixer':
                tank.write({'mix_sn300_kg': 0.0, 'mix_sn900_kg': 0.0})
                if mark_additives:
                    tank._active_additives().write({'cleared_at': now_str})
            elif tank.tank_type == 'main_mixer' and mark_additives:
                tank._active_additives().write({'cleared_at': now_str})
            if diff == 0:
                continue
            Move.create({
                'date': now,
                'tank_id': tank.id,
                'move_type': 'reset',
                'delta_kg': _r2(-diff),
                'reference': reference or '-',
                'notes': f"{reason or 'تصفير عند النفاد'} (فرق: {_fmt_num(diff)} كجم)",
            })
            tank.last_reset_info = f"{now_str} (فرق {_fmt_num(diff)} كجم)"
            last_diff = diff
        return last_diff

    # =========================================================
    # Classic Odoo Actions (Fallback / Standard Views)
    # =========================================================
    def action_open_dashboard(self):
        return {
            'type': 'ir.actions.client',
            'tag': 'spike.blender_dashboard',
            'name': 'خلاطة الزيت والتانكات (5 مراحل)',
        }

    def action_open_edit_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'تعديل بيانات الوحدة',
            'res_model': 'spike.blender.tank.edit.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_tank_id': self.id,
                'default_name': self.name,
                'default_capacity_kg': self.capacity_kg,
                'default_tolerance_pct': self.tolerance_pct,
                'default_oil_id': self.oil_id.id,
            },
        }

    def action_open_reset_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': f'تصفير رصيد {self.name}',
            'res_model': 'spike.blender.reset.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_tank_id': self.id},
        }

    def action_open_receive_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'استقبال زيت خام',
            'res_model': 'spike.blender.transfer.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_mode': 'raw_receipt', 'default_dest_tank_id': self.id},
        }

    def action_open_raw_transfer_wizard(self):
        self.ensure_one()
        if self.tank_type == 'raw':
            ctx = {'default_mode': 'raw_to_main_mixer', 'default_source_tank_id': self.id}
            name = 'نقل خام ← الخلاطة الرئيسية'
        elif self.tank_type == 'main_mixer':
            ctx = {'default_mode': 'main_mixer_to_mid', 'default_source_tank_id': self.id}
            name = 'تحويل الخلاطة الرئيسية ← SN300 أو SN900'
        elif self.tank_type in ('sn300', 'sn900'):
            ctx = {'default_mode': 'main_mixer_to_mid', 'default_dest_tank_id': self.id}
            name = 'تحويل من الخلاطة الرئيسية'
        else:
            raise UserError('هذا الإجراء متاح لتانكات الخام والخلاطة الرئيسية و SN300/SN900 فقط.')
        return {
            'type': 'ir.actions.act_window',
            'name': name,
            'res_model': 'spike.blender.transfer.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': ctx,
        }

    def action_open_manual_out_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': f'سحب تعبئة يدوي من {self.name}',
            'res_model': 'spike.blender.transfer.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_mode': 'manual_out', 'default_source_tank_id': self.id},
        }

    def action_open_additive(self):
        self.ensure_one()
        if self.tank_type not in ('main_mixer', 'mixer'):
            raise UserError('الإضافات الوصفية مسموحة على الخلاطة الرئيسية (لإنتاج SN900 فقط) أو الخلاطة.')
        return {
            'type': 'ir.actions.act_window',
            'name': 'تسجيل إضافة وصفية',
            'res_model': 'spike.blender.additive',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_tank_id': self.id},
        }

    def action_view_moves(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': f'حركات {self.name}',
            'res_model': 'spike.blender.move',
            'view_mode': 'list,form',
            'domain': [('tank_id', '=', self.id)],
        }

    # =========================================================
    # Interactive OWL Dashboard RPC API
    # =========================================================
    @api.model
    def get_dashboard_data(self):
        tanks = self.search([], order='tank_type, id')
        used_tank_ids = self._bulk_has_history_ids(tanks.ids)

        # Oils (safe read if user doesn't have spike.oil ACL)
        oils_data = []
        oil_fields_configured = False
        oil_access_ok = True
        try:
            oil_recs = self.env['spike.oil'].search([], order='id')
            consumed_map = {}
            if oil_recs:
                try:
                    for oil, total in self.env['spike.manufacture'].with_context(active_test=False)._read_group(
                        domain=[('oil_id', 'in', oil_recs.ids)],
                        groupby=['oil_id'],
                        aggregates=['consumable_oil:sum'],
                    ):
                        if oil:
                            consumed_map[oil.id] = _r2(total)
                except (AccessError, KeyError, ValueError):
                    pass

            for o in oil_recs:
                ideal, consumed, required, has_ideal = _calc_oil_reconcile(o)
                if has_ideal:
                    oil_fields_configured = True
                oils_data.append({
                    'id': o.id,
                    'name': o.display_name or o.name or f'#{o.id}',
                    'idealStock': ideal,
                    'consumedMfg': consumed_map.get(o.id, consumed),
                    'requiredOpen': required,
                    'hasIdealField': has_ideal,
                })
        except (AccessError, KeyError):
            oil_access_ok = False

        tanks_data = []
        for tk in tanks:
            if _r2(tk.current_qty_kg) != 0:
                can_del, block_reason = False, 'يجب تصفير الرصيد أولاً قبل الحذف.'
            elif tk.id in used_tank_ids:
                can_del, block_reason = False, 'مرتبطة بسجل تاريخي — نحتفظ بها لدقة السجلات.'
            else:
                can_del, block_reason = True, ''

            oil_id_val = tk.oil_id.id if tk.oil_id else False
            oil_name_val = ''
            if oil_id_val and oil_access_ok:
                try:
                    oil_name_val = tk.oil_id.display_name or ''
                except AccessError:
                    oil_name_val = ''
            tanks_data.append({
                'id': tk.id,
                'name': tk.name,
                'type': tk.tank_type,
                'cap': _r2(tk.capacity_kg),
                'tol': _r2(tk.tolerance_pct),
                'qty': _r2(tk.current_qty_kg),
                'mixSn300': _r2(tk.mix_sn300_kg) if tk.tank_type == 'mixer' else 0.0,
                'mixSn900': _r2(tk.mix_sn900_kg) if tk.tank_type == 'mixer' else 0.0,
                'oilId': oil_id_val,
                'oilName': oil_name_val,
                'lastReset': tk.last_reset_info or '',
                'canDelete': can_del,
                'deleteBlockReason': block_reason,
            })

        # إرجاع جميع الإضافات النشطة دائماً + أحدث 300 إضافة مؤرشفة/مرتبطة
        Additive = self.env['spike.blender.additive']
        active_adds = Additive.search([
            ('batch_ref', 'in', (False, '')),
            ('cleared_at', 'in', (False, '')),
        ], order='date desc, id desc')
        recent_adds = Additive.search([
            ('id', 'not in', active_adds.ids),
        ], order='date desc, id desc', limit=300)
        now_fallback = fields.Datetime.now()
        additives = (active_adds | recent_adds).sorted(
            key=lambda r: (r.date or now_fallback, r.id),
            reverse=True,
        )
        additives_total = Additive.search_count([])
        additives_data = [{
            'id': a.id,
            'date': _fmt_dt(self.env, a.date),
            'tankId': a.tank_id.id if a.tank_id else False,
            'tankName': a.tank_display_name,
            'tankType': a.tank_id.tank_type if a.tank_id else (a.tank_type_snapshot or ''),
            'label': a.label or '',
            'notes': a.notes or '',
            'batchRef': a.batch_ref or '',
            'clearedAt': a.cleared_at or '',
        } for a in additives]

        loads = self.env['spike.blender.mixer.load'].search([], order='date desc, id desc', limit=200)
        loads_total = self.env['spike.blender.mixer.load'].search_count([])
        loads_data = [{
            'id': ml.id,
            'name': ml.name,
            'date': _fmt_dt(self.env, ml.date),
            'mixerId': ml.mixer_tank_id.id if ml.mixer_tank_id else False,
            'mixerName': ml.mixer_tank_display_name,
            'sn300': _r2(ml.total_sn300_kg),
            'sn900': _r2(ml.total_sn900_kg),
            'total': _r2(ml.total_kg),
            'state': ml.state,
            'notes': ml.notes or '',
            'lines': [{
                'tankId': l.source_tank_id.id if l.source_tank_id else False,
                'tankName': l.source_tank_display_name,
                'kg': _r2(l.qty_kg),
            } for l in ml.line_ids if l.qty_kg > 0],
        } for ml in loads]

        batches = self.env['spike.blender.batch'].search([], order='date desc, id desc', limit=200)
        batches_total = self.env['spike.blender.batch'].search_count([])
        batches_data = []
        for b in batches:
            adds_list = []
            if b.additives_json:
                try:
                    parsed = json.loads(b.additives_json)
                    if isinstance(parsed, list):
                        adds_list = [str(x) for x in parsed if x]
                except Exception:
                    adds_list = []
            elif b.additives_summary:
                adds_list = [x.strip() for x in b.additives_summary.split('،') if x.strip()]
            batches_data.append({
                'id': b.id,
                'name': b.name,
                'date': _fmt_dt(self.env, b.date),
                'mixerId': b.mixer_tank_id.id if b.mixer_tank_id else False,
                'mixerName': b.mixer_tank_display_name,
                'destId': b.dest_tank_id.id if b.dest_tank_id else False,
                'destName': b.dest_tank_display_name,
                'sn300': _r2(b.sn300_kg),
                'sn900': _r2(b.sn900_kg),
                'total': _r2(b.total_kg),
                'state': b.state,
                'notes': b.notes or '',
                'additivesList': adds_list,
            })

        Move = self.env['spike.blender.move']
        moves = Move.search([], order='date desc, id desc', limit=500)
        moves_total = Move.search_count([])

        # حساب قيود الحذف والتعديل لوصولات الخام الظاهرة فقط (بدون N+1)
        raw_tank_ids_in_moves = list({
            m.tank_id.id
            for m in moves
            if m.move_type == 'raw_receipt' and m.tank_id and m.tank_id.tank_type == 'raw'
        })
        receipt_limits_map = Move._compute_receipt_limits_for_tanks(raw_tank_ids_in_moves)

        moves_data = []
        for m in moves:
            lim = receipt_limits_map.get(m.id)
            moves_data.append({
                'id': m.id,
                'date': _fmt_dt(self.env, m.date),
                'tankId': m.tank_id.id if m.tank_id else False,
                'tankName': m.tank_display_name,
                'type': m.move_type,
                'delta': _r2(m.delta_kg),
                'ref': m.reference or '-',
                'notes': m.notes or '-',
                'lastEditInfo': m.last_edit_info or '',
                'isRawReceipt': bool(lim),
                'canEdit': bool(lim and lim['can_edit']),
                'canDelete': bool(lim and lim['can_delete']),
                'minAllowedKg': lim['min_allowed_kg'] if lim else 0.0,
                'usedKg': lim['used_kg'] if lim else 0.0,
                'deleteBlockReason': lim['delete_block_reason'] if lim else '',
                'editBlockReason': lim['edit_block_reason'] if lim else '',
            })

        return {
            'tanks': tanks_data,
            'oils': oils_data,
            'oilFieldsConfigured': oil_fields_configured,
            'oilAccessOk': oil_access_ok,
            'mixerLoads': loads_data,
            'batches': batches_data,
            'moves': moves_data,
            'additives': additives_data,
            'counts': {
                'mixerLoads': loads_total,
                'batches': batches_total,
                'moves': moves_total,
                'additives': additives_total,
            },
        }

    @api.model
    def ui_save_tank(self, vals):
        name = (vals.get('name') or '').strip()
        if not name:
            raise UserError('اكتب الاسم أولاً.')
        try:
            cap = _r2(vals.get('cap', 0.0))
        except (TypeError, ValueError):
            raise UserError('السعة الاستيعابية غير صالحة.')
        if cap < 0:
            raise UserError('السعة يجب أن تكون صفراً أو موجبة.')
        raw_tol = vals.get('tol', 5.0)
        try:
            tol = 5.0 if raw_tol in (None, '') else _r2(raw_tol)
        except (TypeError, ValueError):
            raise UserError('نسبة الهامش غير صالحة.')
        if tol < 0 or tol > 100:
            raise UserError('الهامش بين 0 و 100%.')

        raw_oil_id = vals.get('oilId')
        oil_id = False
        if raw_oil_id not in (None, '', False, 0, '0'):
            oil_id = _parse_int(raw_oil_id, 'معرّف الزيت المرتبط غير صالح.')

        edit_id = vals.get('id')
        if edit_id:
            tk_id = _parse_int(edit_id, 'معرّف الوحدة غير صالح.')
            tk = self.browse(tk_id).exists()
            if not tk:
                raise UserError('الوحدة غير موجودة.')
            write_vals = {'name': name, 'capacity_kg': cap, 'tolerance_pct': tol}
            if tk.tank_type == 'final' and 'oilId' in vals:
                write_vals['oil_id'] = oil_id
            tk.write(write_vals)
        else:
            ttype = vals.get('type') or 'raw'
            if ttype not in dict(TANK_TYPES):
                raise UserError('نوع المرحلة غير صحيح.')
            unit = vals.get('openingUnit') or 'kg'
            raw_open = vals.get('openingQty')
            try:
                open_val = 0.0 if raw_open in (None, '', False) else float(raw_open)
            except (TypeError, ValueError):
                raise UserError('الرصيد الافتتاحي غير صالح.')
            if open_val < 0:
                raise UserError('الرصيد الافتتاحي لا يكون سالباً.')
            self.create({
                'name': name,
                'tank_type': ttype,
                'capacity_kg': cap,
                'tolerance_pct': tol,
                'opening_qty': open_val,
                'opening_unit': unit if unit in ('kg', 'ton') else 'kg',
                'oil_id': oil_id if ttype == 'final' else False,
            })
        return self.get_dashboard_data()

    @api.model
    def ui_delete_tank(self, tank_id):
        tk = self.browse(int(tank_id)).exists()
        if not tk:
            raise UserError('الوحدة غير موجودة.')
        tk.unlink()
        return self.get_dashboard_data()

    @api.model
    def ui_receive_raw(self, tank_id, qty, unit='kg', notes=''):
        tk = self.browse(int(tank_id)).exists()
        if not tk or tk.tank_type != 'raw':
            raise UserError('اختر تانك زيت خام صحيح.')
        kg = _to_kg(qty, unit)
        if kg <= 0:
            raise UserError('أدخل كمية أكبر من الصفر.')
        note_clean = (notes or '').strip()
        self.env['spike.blender.move'].create({
            'date': fields.Datetime.now(),
            'tank_id': tk.id,
            'move_type': 'raw_receipt',
            'delta_kg': kg,
            'reference': note_clean or '-',
            'notes': note_clean or 'استقبال خام',
        })
        return self.get_dashboard_data()

    @api.model
    def ui_update_raw_receipt(self, move_id, qty, unit='kg', notes=None):
        mid = _parse_int(move_id, 'معرّف الوصل غير صالح.')
        move = self.env['spike.blender.move'].browse(mid).exists()
        if not move:
            raise UserError('الوصل غير موجود.')
        if move.move_type != 'raw_receipt' or not move.tank_id or move.tank_id.tank_type != 'raw':
            raise UserError(_RAW_RECEIPT_ONLY_MSG)
        new_kg = _to_kg(qty, unit)
        if new_kg <= 0:
            raise UserError('أدخل كمية أكبر من الصفر. لحذف الوصل بالكامل استخدم زر الحذف.')
        vals = {'delta_kg': new_kg}
        if notes is not None:
            note_clean = (notes or '').strip()
            vals['reference'] = note_clean or '-'
            vals['notes'] = note_clean or 'استقبال خام'
        move.write(vals)
        return self.get_dashboard_data()

    @api.model
    def ui_delete_raw_receipt(self, move_id):
        mid = _parse_int(move_id, 'معرّف الوصل غير صالح.')
        move = self.env['spike.blender.move'].browse(mid).exists()
        if not move:
            raise UserError('الوصل غير موجود.')
        move.unlink()
        return self.get_dashboard_data()

    @api.model
    def ui_transfer_raw_to_mid(self, src_id, dst_id, qty, unit='kg', reset_source=False, notes=''):
        raise UserError(
            'تم إيقاف التحويل المباشر من الزيت الخام إلى SN300/SN900. '
            'انقل الخام أولاً إلى الخلاطة الرئيسية ثم حوّل الدفعة منها إلى تانك SN300 أو SN900 واحد.'
        )

    @api.model
    def ui_transfer_raw_to_main_mixer(self, src_id, dst_id, qty, unit='kg', reset_source=False, notes=''):
        src = self.browse(int(src_id)).exists()
        dst = self.browse(int(dst_id)).exists()
        if not src or src.tank_type != 'raw':
            raise UserError('اختر تانك زيت خام مصدراً.')
        if not dst or dst.tank_type != 'main_mixer':
            raise UserError('اختر الخلاطة الرئيسية كوجهة.')
        kg = _to_kg(qty, unit)
        if kg <= 0:
            raise UserError('أدخل وزناً أكبر من الصفر.')
        now = fields.Datetime.now()
        note_clean = (notes or '').strip()
        Move = self.env['spike.blender.move']
        Move.create({
            'date': now,
            'tank_id': dst.id,
            'move_type': 'main_mix_in',
            'delta_kg': kg,
            'reference': src.name,
            'notes': note_clean or f'شحن خام من {src.name}',
        })
        Move.create({
            'date': now,
            'tank_id': src.id,
            'move_type': 'main_mix_out',
            'delta_kg': _r2(-kg),
            'reference': dst.name,
            'notes': note_clean or f'نقل إلى {dst.name}',
        })
        if reset_source:
            src._reset_balance(f'تصفير بعد نقل لـ {dst.name}', reference=dst.name)
        return self.get_dashboard_data()

    @api.model
    def ui_convert_main_mixer(
        self, src_id, dst_id, qty, unit='kg', reset_source=False, notes='', additive=None
    ):
        """تحويل دفعة واحدة من الخلاطة الرئيسية إلى تانك واحد فقط (SN300 أو SN900).
        الإضافات الوصفية مسموحة ومربوطة عند التحويل إلى SN900 فقط.
        """
        src = self.browse(int(src_id)).exists()
        dst = self.browse(int(dst_id)).exists()
        if not src or src.tank_type != 'main_mixer':
            raise UserError('اختر الخلاطة الرئيسية كمصدر.')
        if not dst or dst.tank_type not in ('sn300', 'sn900'):
            raise UserError('اختر تانك SN300 أو SN900 واحد كوجهة.')
        kg = _to_kg(qty, unit)
        if kg <= 0:
            raise UserError('أدخل وزناً أكبر من الصفر.')

        add_payload = additive if isinstance(additive, dict) else None
        has_inline_add = bool(add_payload and (add_payload.get('name') or '').strip())
        if has_inline_add and dst.tank_type != 'sn900':
            raise UserError(
                'الإضافات الوصفية على الخلاطة الرئيسية مسموحة عند تحويل الخام إلى SN900 فقط.'
            )

        if has_inline_add:
            try:
                add_qty = _r2(add_payload.get('qty', 0.0))
            except (TypeError, ValueError):
                raise UserError('كمية الإضافة الوصفية غير صالحة.')
            if add_qty <= 0:
                raise UserError('كمية الإضافة الوصفية يجب أن تكون أكبر من الصفر.')
            add_unit = add_payload.get('unit') or 'bag'
            self.env['spike.blender.additive'].create({
                'tank_id': src.id,
                'name': add_payload['name'].strip(),
                'qty': add_qty,
                'unit': add_unit if add_unit in dict(ADDITIVE_UNITS) else 'other',
                'notes': (add_payload.get('notes') or '').strip(),
            })

        # الإضافات الوصفية تُقرأ وتُربط فقط عند التحويل إلى SN900
        active_adds = (
            src._active_additives()
            if dst.tank_type == 'sn900'
            else self.env['spike.blender.additive']
        )
        add_labels = [a.label for a in active_adds if a.label]

        now = fields.Datetime.now()
        note_clean = (notes or '').strip()
        base_out = note_clean or f'تحويل إلى {dst.name}'
        base_in = note_clean or f'وارد تحويل من {src.name}'
        if add_labels:
            add_txt = ' | إضافات: ' + '، '.join(add_labels)
            base_out += add_txt
            base_in += add_txt

        Move = self.env['spike.blender.move']
        out_move = Move.create({
            'date': now,
            'tank_id': src.id,
            'move_type': 'convert_out',
            'delta_kg': _r2(-kg),
            'reference': '-',
            'notes': base_out,
        })
        conv_ref = f"CNV-{out_move.id:05d}"
        out_move.reference = conv_ref
        Move.create({
            'date': now,
            'tank_id': dst.id,
            'move_type': 'convert_in',
            'delta_kg': kg,
            'reference': conv_ref,
            'notes': base_in,
        })

        if reset_source:
            clear_leftovers = dst.tank_type != 'sn900'
            src._reset_balance(
                f'تصفير بعد {conv_ref}',
                mark_additives=clear_leftovers,
                reference=conv_ref,
            )
            if active_adds:
                active_adds.write({'batch_ref': conv_ref})
        elif dst.tank_type == 'sn900' and _r2(src.current_qty_kg) <= 0 and active_adds:
            active_adds.write({'batch_ref': conv_ref})

        data = self.get_dashboard_data()
        data['createdRef'] = conv_ref
        return data

    @api.model
    def ui_load_mixer(self, mixer_id, lines, notes=''):
        mx = self.browse(int(mixer_id)).exists()
        if not mx or mx.tank_type != 'mixer':
            raise UserError('اختر الخلاطة الصحيحة.')
        prepared = []
        for l in (lines or []):
            tid = l.get('tankId')
            if not tid:
                continue
            qty = l.get('qty')
            unit = l.get('unit') or 'kg'
            reset_flag = bool(l.get('reset'))
            if qty in (None, '', False):
                qty_val = 0.0
            else:
                try:
                    qty_val = float(qty)
                except (TypeError, ValueError):
                    raise UserError('قيمة الوزن غير صالحة في أحد أسطر الشحن.')
                if qty_val < 0:
                    raise UserError('الوزن لا يمكن أن يكون سالباً.')
            kg = _to_kg(qty_val, unit)
            if kg <= 0 and not reset_flag:
                continue
            prepared.append((0, 0, {
                'source_tank_id': int(tid),
                'qty_input': qty_val,
                'unit': unit if unit in ('kg', 'ton') else 'kg',
                'reset_after': reset_flag,
            }))
        if not prepared:
            raise UserError('أدخل وزناً أكبر من الصفر أو فعّل التصفير لسطر واحد على الأقل.')
        load = self.env['spike.blender.mixer.load'].create({
            'mixer_tank_id': mx.id,
            'notes': (notes or '').strip(),
            'line_ids': prepared,
        })
        load.action_confirm()
        data = self.get_dashboard_data()
        data['createdRef'] = load.name
        data['createdTotal'] = _r2(load.total_kg)
        return data

    @api.model
    def ui_add_additive(self, tank_id, name, qty, unit='bag', notes=''):
        tk = self.browse(int(tank_id)).exists()
        if not tk or tk.tank_type not in ('main_mixer', 'mixer'):
            raise UserError('الإضافات الوصفية مسموحة على الخلاطة الرئيسية (لإنتاج SN900 فقط) أو الخلاطة.')
        clean_name = (name or '').strip()
        if not clean_name:
            raise UserError('اكتب اسم الإضافة.')
        try:
            q = _r2(qty)
        except (TypeError, ValueError):
            raise UserError('الكمية غير صالحة.')
        if q <= 0:
            raise UserError('الكمية يجب أن تكون أكبر من الصفر (الحد الأدنى 0.01).')
        add = self.env['spike.blender.additive'].create({
            'tank_id': tk.id,
            'name': clean_name,
            'qty': q,
            'unit': unit if unit in dict(ADDITIVE_UNITS) else 'other',
            'notes': (notes or '').strip(),
        })
        data = self.get_dashboard_data()
        data['createdLabel'] = add.label
        return data

    @api.model
    def ui_dispatch_mixer(self, mixer_id, dest_id, qty, unit='kg', reset_mixer=False, notes=''):
        mx = self.browse(int(mixer_id)).exists()
        dst = self.browse(int(dest_id)).exists()
        if not mx or mx.tank_type != 'mixer':
            raise UserError('اختر الخلاطة الصحيحة.')
        if not dst or dst.tank_type != 'final':
            raise UserError('اختر تانك التعبئة الصحيح.')
        kg = _to_kg(qty, unit)
        if kg <= 0:
            raise UserError('أدخل وزناً أكبر من الصفر.')

        batch = self.env['spike.blender.batch'].create({
            'mixer_tank_id': mx.id,
            'dest_tank_id': dst.id,
            'total_kg': kg,
            'reset_mixer_after': bool(reset_mixer),
            'notes': (notes or '').strip(),
        })
        batch.action_confirm()

        data = self.get_dashboard_data()
        data['createdRef'] = batch.name
        return data

    @api.model
    def ui_manual_out(self, tank_id, qty, unit='kg', reset_after=False, notes=''):
        tk = self.browse(int(tank_id)).exists()
        if not tk or tk.tank_type != 'final':
            raise UserError('اختر تانك تعبئة صحيح.')
        kg = _to_kg(qty, unit)
        if kg <= 0:
            raise UserError('أدخل وزناً أكبر من الصفر.')
        note_clean = (notes or '').strip()
        self.env['spike.blender.move'].create({
            'date': fields.Datetime.now(),
            'tank_id': tk.id,
            'move_type': 'manual_out',
            'delta_kg': _r2(-kg),
            'reference': note_clean or '-',
            'notes': note_clean or 'سحب تعبئة يدوي',
        })
        if reset_after:
            tk._reset_balance('تصفير بعد سحب يدوي', reference=note_clean or '-')
        return self.get_dashboard_data()

    @api.model
    def ui_reset_tank(self, tank_id, reason=''):
        tk = self.browse(int(tank_id)).exists()
        if not tk:
            raise UserError('الوحدة غير موجودة.')
        diff = tk._reset_balance((reason or '').strip() or 'تصفير عند النفاد')
        data = self.get_dashboard_data()
        data['resetDiff'] = _r2(diff)
        return data

    @api.model
    def ui_reverse_batch(self, batch_id):
        batch = self.env['spike.blender.batch'].browse(int(batch_id)).exists()
        if not batch:
            raise UserError('عملية الإرسال غير موجودة.')
        batch.action_reverse()
        data = self.get_dashboard_data()
        data['reversedRef'] = batch.name
        return data

    @api.model
    def ui_reverse_mixer_load(self, load_id):
        load = self.env['spike.blender.mixer.load'].browse(int(load_id)).exists()
        if not load:
            raise UserError('عملية شحن الخلاطة غير موجودة.')
        load.action_reverse()
        data = self.get_dashboard_data()
        data['reversedRef'] = load.name
        return data


class SpikeBlenderMove(models.Model):
    _name = 'spike.blender.move'
    _description = 'حركة مخزون تانكات وخلاطات الزيت'
    _order = 'date desc, id desc'

    date = fields.Datetime(string='التاريخ', default=fields.Datetime.now, required=True)
    tank_id = fields.Many2one('spike.blender.tank', string='التانك / الخلاطة', ondelete='set null')
    tank_name_snapshot = fields.Char(string='الاسم المحفوظ عند الحذف', readonly=True)
    tank_type_snapshot = fields.Selection(TANK_TYPES, string='النوع المحفوظ عند الحذف', readonly=True)
    tank_display_name = fields.Char(string='الوحدة (للعرض)', compute='_compute_tank_display_name')

    move_type = fields.Selection(MOVE_TYPES, string='نوع الحركة', required=True)
    delta_kg = fields.Float(string='التغير (كجم)', required=True)
    reference = fields.Char(string='المرجع', default='-')
    notes = fields.Text(string='ملاحظات')
    last_edit_info = fields.Char(string='آخر تعديل', readonly=True, copy=False)

    def _lock_tanks(self, tank_ids):
        """قفل صفوف التانكات بترتيب ثابت لمنع التعارضات وتحديث الكاش قبل فحص الأرصدة."""
        ids = sorted({int(tid) for tid in (tank_ids or []) if tid})
        if not ids:
            return
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT id FROM spike_blender_tank WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
            (ids,),
        )
        self.env['spike.blender.move'].invalidate_model(['tank_id', 'move_type', 'delta_kg', 'date'])
        self.env['spike.blender.tank'].browse(ids).invalidate_recordset(
            ['move_ids', 'current_qty_kg', 'current_qty_ton', 'fill_pct']
        )

    @api.model
    def _compute_receipt_limits_for_tanks(self, tank_ids):
        """حساب قيود الحذف والتعديل لكل وصولات التانكات المطلوبة باستعلام واحد (بدون N+1)."""
        ids = sorted({int(tid) for tid in (tank_ids or []) if tid})
        if not ids:
            return {}
        all_moves = self.search(
            [('tank_id', 'in', ids)],
            order='date asc, id asc',
        )
        by_tank = {}
        for m in all_moves:
            by_tank.setdefault(m.tank_id.id, []).append(m)

        result = {}
        for t_moves in by_tank.values():
            running = []
            bal = 0.0
            for m in t_moves:
                bal = _r2(bal + m.delta_kg)
                running.append(bal)

            min_from_here = None
            reset_after = False
            for idx in range(len(t_moves) - 1, -1, -1):
                m = t_moves[idx]
                cur_bal = running[idx]
                min_from_here = cur_bal if min_from_here is None else min(min_from_here, cur_bal)
                if m.move_type == 'raw_receipt':
                    result[m.id] = _compute_raw_receipt_limits(
                        m.delta_kg, min_from_here, reset_after
                    )
                if m.move_type == 'reset':
                    reset_after = True
        return result

    def _get_raw_receipt_limits(self):
        self.ensure_one()
        if self.move_type != 'raw_receipt' or not self.tank_id or self.tank_id.tank_type != 'raw':
            return {
                'current_kg': _r2(self.delta_kg),
                'min_balance_after': 0.0,
                'used_kg': 0.0,
                'min_allowed_kg': 0.0,
                'deficit_kg': 0.0,
                'has_reset_after': False,
                'can_edit': False,
                'can_delete': False,
                'delete_block_reason': _RAW_RECEIPT_ONLY_MSG,
                'edit_block_reason': _RAW_RECEIPT_ONLY_MSG,
            }
        limits_map = self._compute_receipt_limits_for_tanks([self.tank_id.id])
        return limits_map.get(self.id) or _compute_raw_receipt_limits(self.delta_kg, self.delta_kg, False)

    def _validate_batch_qty_change(self, new_qty_map):
        """منع تعديل أو حذف عدة وصولات معاً إذا أدى مجموعها لرصيد سالب أو سبقت عملية تصفير."""
        by_tank = {}
        for rec in self:
            by_tank.setdefault(rec.tank_id.id, []).append(rec)
        if not by_tank:
            return

        all_moves = self.search(
            [('tank_id', 'in', list(by_tank.keys()))],
            order='date asc, id asc',
        )
        moves_by_tank = {}
        for m in all_moves:
            moves_by_tank.setdefault(m.tank_id.id, []).append(m)

        for tank_id, recs in by_tank.items():
            target_ids = {r.id for r in recs}
            orig_bal = 0.0
            new_bal = 0.0
            started = False
            for m in moves_by_tank.get(tank_id, []):
                if m.id in target_ids:
                    started = True
                elif started and m.move_type == 'reset':
                    raise UserError(
                        'لا يمكن تعديل أو حذف أحد الوصولات المحددة لأن التانك خضع لعملية تصفير رصيد بعده.'
                    )
                orig_bal = _r2(orig_bal + m.delta_kg)
                delta_new = new_qty_map[m.id] if m.id in new_qty_map else m.delta_kg
                new_bal = _r2(new_bal + delta_new)
                if started and new_bal < 0 and new_bal < orig_bal:
                    raise UserError(
                        f'لا يمكن تنفيذ التعديل/الحذف الجماعي على "{m.tank_id.name}" '
                        f'لأن الرصيد التراكمي سيصبح {_fmt_num(new_bal)} كجم عند الحركة #{m.id}.'
                    )

    def _check_immutable_fields(self, vals):
        if 'tank_id' in vals:
            new_tid = vals['tank_id'] or False
            if any((rec.tank_id.id or False) != new_tid for rec in self):
                raise UserError('لا يمكن تغيير التانك أو نوع الحركة أو تاريخها بعد التسجيل.')
        if 'move_type' in vals:
            if any(rec.move_type != vals['move_type'] for rec in self):
                raise UserError('لا يمكن تغيير التانك أو نوع الحركة أو تاريخها بعد التسجيل.')
        if 'date' in vals:
            new_dt = fields.Datetime.to_datetime(vals['date']) if vals['date'] else False
            if any(rec.date != new_dt for rec in self):
                raise UserError('لا يمكن تغيير التانك أو نوع الحركة أو تاريخها بعد التسجيل.')

    def write(self, vals):
        if not self or self.env.context.get('force_blender_move_write'):
            return super().write(vals)

        self._check_immutable_fields(vals)

        if 'delta_kg' not in vals:
            return super().write(vals)

        try:
            new_kg = _r2(vals.get('delta_kg'))
        except (TypeError, ValueError):
            raise UserError('قيمة الكمية غير صالحة.')

        changed = self.filtered(lambda r: _r2(r.delta_kg) != new_kg)
        base_vals = {k: v for k, v in vals.items() if k != 'delta_kg'}

        if not changed:
            return super().write(base_vals) if base_vals else True

        tank_ids = sorted({rec.tank_id.id for rec in changed if rec.tank_id})
        if tank_ids:
            self._lock_tanks(tank_ids)

        for rec in changed:
            if rec.move_type != 'raw_receipt' or not rec.tank_id or rec.tank_id.tank_type != 'raw':
                raise UserError('تعديل الكمية متاح لوصولات استقبال تانك الزيت الخام فقط.')

        if new_kg <= 0:
            raise UserError('كمية الوصل يجب أن تكون أكبر من الصفر. لحذف الوصل بالكامل استخدم زر الحذف.')

        limits_map = self._compute_receipt_limits_for_tanks(tank_ids)
        for rec in changed:
            lim = limits_map.get(rec.id)
            if not lim or not lim['can_edit']:
                raise UserError((lim or {}).get('edit_block_reason') or 'لا يمكن تعديل هذا الوصل.')
            if len(changed) == 1 and new_kg < lim['min_allowed_kg']:
                raise UserError(lim['delete_block_reason'])

        if len(changed) > 1:
            changed._validate_batch_qty_change({rec.id: new_kg for rec in changed})

        now_str = _fmt_dt(self.env, fields.Datetime.now())
        res = True
        for rec in self:
            if rec in changed:
                rec_vals = dict(base_vals, delta_kg=new_kg)
                if 'last_edit_info' not in rec_vals:
                    old_kg = _r2(rec.delta_kg)
                    rec_vals['last_edit_info'] = (
                        f"تعديل من {_fmt_num(old_kg)} إلى {_fmt_num(new_kg)} كجم "
                        f"({now_str} - {self.env.user.name})"
                    )
                res = super(SpikeBlenderMove, rec).write(rec_vals) and res
            elif base_vals:
                res = super(SpikeBlenderMove, rec).write(base_vals) and res
        return res

    def unlink(self):
        if not self:
            return True
        if self.env.context.get('force_blender_move_delete'):
            return super().unlink()

        tank_ids = sorted({rec.tank_id.id for rec in self if rec.tank_id})
        if tank_ids:
            self._lock_tanks(tank_ids)

        for rec in self:
            if rec.move_type != 'raw_receipt' or not rec.tank_id or rec.tank_id.tank_type != 'raw':
                raise UserError(
                    'لا يمكن حذف حركات الزيت للحفاظ على دقة سجل التدقيق. '
                    'الحذف متاح لوصولات استقبال تانك الزيت الخام فقط، وللخلطات استخدم عملية عكس العملية.'
                )

        limits_map = self._compute_receipt_limits_for_tanks(tank_ids)
        for rec in self:
            lim = limits_map.get(rec.id)
            if not lim or not lim['can_delete']:
                raise UserError((lim or {}).get('delete_block_reason') or 'لا يمكن حذف هذا الوصل.')

        if len(self) > 1:
            self._validate_batch_qty_change({rec.id: 0.0 for rec in self})

        return super().unlink()

    @api.depends('tank_id', 'tank_id.name', 'tank_name_snapshot')
    def _compute_tank_display_name(self):
        for rec in self:
            rec.tank_display_name = _display_tank_name(rec.tank_id, rec.tank_name_snapshot)


class SpikeBlenderAdditive(models.Model):
    _name = 'spike.blender.additive'
    _description = 'إضافة وصفية (الخلاطة الرئيسية لإنتاج SN900، والخلاطة)'
    _order = 'date desc, id desc'

    date = fields.Datetime(string='التاريخ', default=fields.Datetime.now, required=True)
    tank_id = fields.Many2one(
        'spike.blender.tank',
        string='الوحدة المستهدفة',
        domain="[('tank_type', 'in', ('main_mixer', 'mixer'))]",
        ondelete='set null',
    )
    tank_name_snapshot = fields.Char(string='الاسم المحفوظ عند الحذف', readonly=True)
    tank_type_snapshot = fields.Selection(TANK_TYPES, string='النوع المحفوظ عند الحذف', readonly=True)
    tank_display_name = fields.Char(string='الوحدة', compute='_compute_display')
    stage_label = fields.Char(string='المرحلة', compute='_compute_display')

    name = fields.Char(
        string='اسم الإضافة',
        required=True,
        help='مثال: بوليمر (Polymer)، محسن لزوجة (VII)، مضاد أكسدة، مانع رغوة',
    )
    qty = fields.Float(string='الكمية / العدد', default=1.0, required=True)
    unit = fields.Selection(ADDITIVE_UNITS, string='الوحدة', default='bag', required=True)
    label = fields.Char(string='الوصف', compute='_compute_label', store=True)
    notes = fields.Text(string='ملاحظات')

    batch_id = fields.Many2one('spike.blender.batch', string='دفعة الإرسال', readonly=True, ondelete='set null')
    batch_ref = fields.Char(string='مرجع الخلطة', readonly=True, copy=False)
    cleared_at = fields.Char(string='تم التنظيف بعد تصفير', readonly=True, copy=False)

    @api.constrains('tank_id', 'qty')
    def _check_additive(self):
        for rec in self:
            if _r2(rec.qty) <= 0:
                raise ValidationError('الكمية يجب أن تكون أكبر من الصفر.')
            if not rec.tank_id or rec.tank_id.tank_type not in ('main_mixer', 'mixer'):
                raise ValidationError(
                    'الإضافات الوصفية مسموحة على الخلاطة الرئيسية (لإنتاج SN900 فقط) أو الخلاطة.'
                )

    @api.depends('tank_id', 'tank_id.name', 'tank_id.tank_type', 'tank_name_snapshot', 'tank_type_snapshot')
    def _compute_display(self):
        stage_map = {
            'main_mixer': 'الخلاطة الرئيسية (2) — لـ SN900',
            'mixer': 'الخلاطة (4)',
            'sn900': 'SN900 (سجل قديم)',
            'final': 'تانك تعبئة (5)',
        }
        for rec in self:
            rec.tank_display_name = _display_tank_name(rec.tank_id, rec.tank_name_snapshot)
            tp = rec.tank_id.tank_type if rec.tank_id else rec.tank_type_snapshot
            rec.stage_label = stage_map.get(tp, '-')

    @api.depends('qty', 'unit', 'name')
    def _compute_label(self):
        unit_map = dict(ADDITIVE_UNITS)
        for rec in self:
            rec.label = f"{_fmt_num(rec.qty)} {unit_map.get(rec.unit, '')} {rec.name or ''}".strip()


class SpikeBlenderMixerLoad(models.Model):
    _name = 'spike.blender.mixer.load'
    _description = 'عملية شحن الخلاطة (المرحلة 3 SN300/SN900 ← المرحلة 4 الخلاطة)'
    _order = 'date desc, id desc'

    name = fields.Char(string='الرقم', default='جديد', readonly=True, copy=False)
    date = fields.Datetime(string='التاريخ', default=fields.Datetime.now, required=True)
    mixer_tank_id = fields.Many2one(
        'spike.blender.tank',
        string='الخلاطة (المرحلة 4)',
        domain="[('tank_type', '=', 'mixer')]",
        ondelete='set null',
    )
    mixer_tank_name_snapshot = fields.Char(readonly=True)
    mixer_tank_display_name = fields.Char(string='الخلاطة', compute='_compute_mixer_display')

    line_ids = fields.One2many('spike.blender.mixer.load.line', 'load_id', string='السحوبات من SN300 / SN900')
    total_sn300_kg = fields.Float(string='إجمالي SN300 (كجم)', compute='_compute_totals', store=True)
    total_sn900_kg = fields.Float(string='إجمالي SN900 (كجم)', compute='_compute_totals', store=True)
    total_kg = fields.Float(string='الإجمالي (كجم)', compute='_compute_totals', store=True)
    pct_sn300 = fields.Float(string='نسبة SN300 (%)', compute='_compute_totals', store=True)
    pct_sn900 = fields.Float(string='نسبة SN900 (%)', compute='_compute_totals', store=True)
    state = fields.Selection(
        [('draft', 'مسودة'), ('done', 'منفذة'), ('reversed', 'معكوسة')],
        string='الحالة',
        default='draft',
        readonly=True,
    )
    notes = fields.Text(string='ملاحظات')

    def unlink(self):
        if not self.env.context.get('force_blender_move_delete'):
            for rec in self:
                if rec.state in ('done', 'reversed'):
                    raise UserError(
                        'لا يمكن حذف عمليات شحن الخلاطة المنفذة أو المعكوسة للحفاظ على سجل التدقيق. '
                        'استخدم عملية عكس العملية بدلاً من الحذف.'
                    )
        return super().unlink()

    @api.depends('mixer_tank_id', 'mixer_tank_id.name', 'mixer_tank_name_snapshot')
    def _compute_mixer_display(self):
        for rec in self:
            rec.mixer_tank_display_name = _display_tank_name(
                rec.mixer_tank_id, rec.mixer_tank_name_snapshot
            )

    @api.depends('line_ids.qty_kg', 'line_ids.source_type')
    def _compute_totals(self):
        for rec in self:
            s3 = sum(l.qty_kg for l in rec.line_ids if l.source_type == 'sn300' and l.qty_kg > 0)
            s9 = sum(l.qty_kg for l in rec.line_ids if l.source_type == 'sn900' and l.qty_kg > 0)
            tot = _r2(s3 + s9)
            rec.total_sn300_kg = _r2(s3)
            rec.total_sn900_kg = _r2(s9)
            rec.total_kg = tot
            if tot > 0:
                p3 = round((s3 / tot) * 100.0, 1)
                rec.pct_sn300 = p3
                rec.pct_sn900 = round(100.0 - p3, 1)
            else:
                rec.pct_sn300 = 0.0
                rec.pct_sn900 = 0.0

    def action_confirm(self):
        Move = self.env['spike.blender.move']
        for load in self:
            if load.state != 'draft':
                raise UserError('لا يمكن تنفيذ هذه العملية إلا من حالة المسودة.')
            if not load.mixer_tank_id or load.mixer_tank_id.tank_type != 'mixer':
                raise UserError('اختر خلاطة صحيحة من المرحلة 4.')
            valid_lines = load.line_ids.filtered(lambda l: l.source_tank_id and (l.qty_kg > 0 or l.reset_after))
            if not valid_lines:
                raise UserError('أضف سطراً واحداً على الأقل بوزن أكبر من الصفر أو مع تفعيل التصفير.')
            if load.name in (False, 'جديد'):
                seq = self.env['ir.sequence'].next_by_code('spike.blender.mixer.load')
                load.name = seq or f"MIX/{fields.Date.today().year}/{load.id:04d}"

            # دمج السحوبات المتكررة من نفس التانك المصدر لمنع التصفير المزدوج والسالب الخاطئ
            grouped = {}
            s3_total = 0.0
            s9_total = 0.0
            for line in valid_lines:
                tk = line.source_tank_id
                if tk.tank_type not in ('sn300', 'sn900'):
                    raise UserError('المصدر يجب أن يكون تانك SN300 أو SN900 فقط.')
                entry = grouped.setdefault(tk.id, {'tk': tk, 'total_kg': 0.0, 'parts': 0, 'reset': False})
                if line.qty_kg > 0:
                    entry['total_kg'] = _r2(entry['total_kg'] + line.qty_kg)
                    entry['parts'] += 1
                    if tk.tank_type == 'sn300':
                        s3_total = _r2(s3_total + line.qty_kg)
                    else:
                        s9_total = _r2(s9_total + line.qty_kg)
                if line.reset_after:
                    entry['reset'] = True

            now = fields.Datetime.now()
            mx = load.mixer_tank_id
            total_kg = _r2(s3_total + s9_total)
            for entry in grouped.values():
                tk = entry['tk']
                if entry['total_kg'] > 0:
                    extra = f" (مجموع {entry['parts']} أسطر)" if entry['parts'] > 1 else ''
                    Move.create({
                        'date': now,
                        'tank_id': tk.id,
                        'move_type': 'mixer_out',
                        'delta_kg': _r2(-entry['total_kg']),
                        'reference': load.name,
                        'notes': f"سحب إلى {mx.name}{extra}",
                    })
                if entry['reset']:
                    tk._reset_balance(f'تصفير بعد {load.name}', reference=load.name)

            if total_kg > 0:
                Move.create({
                    'date': now,
                    'tank_id': mx.id,
                    'move_type': 'mixer_in',
                    'delta_kg': total_kg,
                    'reference': load.name,
                    'notes': 'شحن من SN300 و SN900',
                })
                mx.write({
                    'mix_sn300_kg': _r2(mx.mix_sn300_kg + s3_total),
                    'mix_sn900_kg': _r2(mx.mix_sn900_kg + s9_total),
                })
                mx._normalize_mixer_comp()
            load.state = 'done'

    def action_reverse(self):
        Move = self.env['spike.blender.move']
        now = fields.Datetime.now()
        for load in self:
            if load.state != 'done':
                raise UserError('يمكن عكس العمليات المنفذة فقط.')
            mx = load.mixer_tank_id
            if mx and load.total_kg > 0:
                Move.create({
                    'date': now,
                    'tank_id': mx.id,
                    'move_type': 'reversal',
                    'delta_kg': _r2(-load.total_kg),
                    'reference': load.name,
                    'notes': f'عكس شحن {load.name}',
                })
                mx.write({
                    'mix_sn300_kg': max(0.0, _r2(mx.mix_sn300_kg - load.total_sn300_kg)),
                    'mix_sn900_kg': max(0.0, _r2(mx.mix_sn900_kg - load.total_sn900_kg)),
                })

            grouped = {}
            for line in load.line_ids.filtered(lambda l: l.source_tank_id and l.qty_kg > 0):
                tk = line.source_tank_id
                entry = grouped.setdefault(tk.id, {'tk': tk, 'total_kg': 0.0})
                entry['total_kg'] = _r2(entry['total_kg'] + line.qty_kg)

            for entry in grouped.values():
                tk = entry['tk']
                Move.create({
                    'date': now,
                    'tank_id': tk.id,
                    'move_type': 'reversal',
                    'delta_kg': entry['total_kg'],
                    'reference': load.name,
                    'notes': f"إعادة من {mx.name if mx else 'الخلاطة'}",
                })

            if load.name and load.name != '-':
                reset_moves = Move.search([
                    ('move_type', '=', 'reset'),
                    ('reference', '=', load.name),
                ])
                for rm in reset_moves:
                    if rm.tank_id:
                        Move.create({
                            'date': now,
                            'tank_id': rm.tank_id.id,
                            'move_type': 'reversal',
                            'delta_kg': _r2(-rm.delta_kg),
                            'reference': load.name,
                            'notes': f'عكس تصفير تلقائي بعد {load.name}',
                        })
            if mx:
                mx._normalize_mixer_comp()
            load.state = 'reversed'


class SpikeBlenderMixerLoadLine(models.Model):
    _name = 'spike.blender.mixer.load.line'
    _description = 'سطر سحب لشحن الخلاطة'

    load_id = fields.Many2one('spike.blender.mixer.load', required=True, ondelete='cascade')
    source_tank_id = fields.Many2one(
        'spike.blender.tank',
        string='التانك المصدر',
        domain="[('tank_type', 'in', ('sn300', 'sn900'))]",
        ondelete='set null',
    )
    source_tank_name_snapshot = fields.Char(readonly=True)
    source_type_snapshot = fields.Selection(TANK_TYPES, readonly=True)
    source_tank_display_name = fields.Char(string='المصدر', compute='_compute_source_meta')
    source_type = fields.Selection(TANK_TYPES, string='النوع', compute='_compute_source_meta', store=True)

    qty_input = fields.Float(string='الوزن', default=0.0)
    unit = fields.Selection(QTY_UNITS, string='الوحدة', default='kg', required=True)
    qty_kg = fields.Float(string='الوزن (كجم)', compute='_compute_qty_kg', store=True)
    reset_after = fields.Boolean(string='صفّر التانك المصدر بعد السحب')

    @api.constrains('source_tank_id')
    def _check_source_type(self):
        for rec in self:
            if rec.source_tank_id and rec.source_tank_id.tank_type not in ('sn300', 'sn900'):
                raise ValidationError('مصدر شحن الخلاطة يجب أن يكون تانك SN300 أو SN900 فقط.')

    @api.depends(
        'source_tank_id', 'source_tank_id.name', 'source_tank_id.tank_type',
        'source_tank_name_snapshot', 'source_type_snapshot',
    )
    def _compute_source_meta(self):
        for rec in self:
            rec.source_tank_display_name = _display_tank_name(
                rec.source_tank_id, rec.source_tank_name_snapshot
            )
            rec.source_type = rec.source_tank_id.tank_type if rec.source_tank_id else rec.source_type_snapshot

    @api.depends('qty_input', 'unit')
    def _compute_qty_kg(self):
        for rec in self:
            rec.qty_kg = _to_kg(rec.qty_input, rec.unit)


class SpikeBlenderBatch(models.Model):
    _name = 'spike.blender.batch'
    _description = 'إرسال الخلطة النهائية (المرحلة 4 الخلاطة ← المرحلة 5 تانكات التعبئة)'
    _order = 'date desc, id desc'

    name = fields.Char(string='الرقم', default='جديد', readonly=True, copy=False)
    date = fields.Datetime(string='التاريخ', default=fields.Datetime.now, required=True)
    mixer_tank_id = fields.Many2one(
        'spike.blender.tank',
        string='من الخلاطة (المرحلة 4)',
        domain="[('tank_type', '=', 'mixer')]",
        ondelete='set null',
    )
    mixer_tank_name_snapshot = fields.Char(readonly=True)
    mixer_tank_display_name = fields.Char(string='من الخلاطة', compute='_compute_displays')

    dest_tank_id = fields.Many2one(
        'spike.blender.tank',
        string='إلى تانك التعبئة (المرحلة 5)',
        domain="[('tank_type', '=', 'final')]",
        ondelete='set null',
    )
    dest_tank_name_snapshot = fields.Char(readonly=True)
    dest_tank_display_name = fields.Char(string='إلى تانك التعبئة', compute='_compute_displays')

    sn300_kg = fields.Float(string='حصة SN300 (كجم)', default=0.0, readonly=True)
    sn900_kg = fields.Float(string='حصة SN900 (كجم)', default=0.0, readonly=True)
    total_kg = fields.Float(string='الإجمالي (كجم)', default=0.0)
    pct_sn300 = fields.Float(string='نسبة SN300 (%)', compute='_compute_pcts', store=True)
    pct_sn900 = fields.Float(string='نسبة SN900 (%)', compute='_compute_pcts', store=True)

    additives_json = fields.Text(string='الإضافات (JSON)', readonly=True)
    additives_summary = fields.Text(string='الإضافات الموثّقة', readonly=True)
    reset_mixer_after = fields.Boolean(string='تم تصفير الخلاطة بعد الإرسال', default=False)

    # للحفاظ على توافق البيانات القديمة عند الترقية من النسخة السابقة فقط
    line_ids = fields.One2many('spike.blender.batch.line', 'batch_id', string='أسطر تاريخية قديمة')

    state = fields.Selection(
        [('draft', 'مسودة'), ('done', 'منفذة'), ('reversed', 'معكوسة')],
        string='الحالة',
        default='draft',
        readonly=True,
    )
    notes = fields.Text(string='ملاحظات')

    def unlink(self):
        if not self.env.context.get('force_blender_move_delete'):
            for rec in self:
                if rec.state in ('done', 'reversed'):
                    raise UserError(
                        'لا يمكن حذف عمليات الإرسال المنفذة أو المعكوسة للحفاظ على سجل التدقيق. '
                        'استخدم عملية عكس العملية بدلاً من الحذف.'
                    )
        return super().unlink()

    @api.depends(
        'mixer_tank_id', 'mixer_tank_id.name', 'mixer_tank_name_snapshot',
        'dest_tank_id', 'dest_tank_id.name', 'dest_tank_name_snapshot',
    )
    def _compute_displays(self):
        for rec in self:
            rec.mixer_tank_display_name = _display_tank_name(
                rec.mixer_tank_id, rec.mixer_tank_name_snapshot
            )
            rec.dest_tank_display_name = _display_tank_name(
                rec.dest_tank_id, rec.dest_tank_name_snapshot
            )

    @api.depends('sn300_kg', 'sn900_kg', 'total_kg')
    def _compute_pcts(self):
        for rec in self:
            tot = _r2(rec.total_kg)
            if tot > 0 and (rec.sn300_kg or rec.sn900_kg):
                p3 = round((rec.sn300_kg / tot) * 100.0, 1)
                rec.pct_sn300 = p3
                rec.pct_sn900 = round(100.0 - p3, 1)
            else:
                rec.pct_sn300 = 0.0
                rec.pct_sn900 = 0.0

    def action_confirm(self):
        """تنفيذ مسودة إرسال من شاشة Odoo القياسية أو من لوحة OWL."""
        Move = self.env['spike.blender.move']
        for batch in self:
            if batch.state != 'draft':
                raise UserError('يمكن تنفيذ المسودات فقط.')
            if not batch.mixer_tank_id or batch.mixer_tank_id.tank_type != 'mixer':
                raise UserError('اختر خلاطة صحيحة من المرحلة 4.')
            if not batch.dest_tank_id or batch.dest_tank_id.tank_type != 'final':
                raise UserError('اختر تانك تعبئة صحيح من المرحلة 5.')
            kg = _r2(batch.total_kg)
            if kg <= 0:
                raise UserError('أدخل إجمالي وزن أكبر من الصفر.')
            mx = batch.mixer_tank_id
            dst = batch.dest_tank_id
            mx._normalize_mixer_comp()
            old_qty = _r2(mx.current_qty_kg)
            old_s3 = max(0.0, _r2(mx.mix_sn300_kg))
            old_s9 = max(0.0, _r2(mx.mix_sn900_kg))
            comp_tot = _r2(old_s3 + old_s9)
            disp_s3, disp_s9 = 0.0, 0.0
            if comp_tot > 0:
                disp_s3 = _r2(kg * (old_s3 / comp_tot))
                disp_s9 = _r2(kg - disp_s3)
            if old_qty > 0 and kg >= old_qty:
                new_s3, new_s9 = 0.0, 0.0
            elif comp_tot > 0:
                new_s3 = max(0.0, _r2(old_s3 - disp_s3))
                new_s9 = max(0.0, _r2(old_s9 - disp_s9))
            else:
                new_s3, new_s9 = 0.0, 0.0

            active_adds = mx._active_additives()
            add_labels = [a.label for a in active_adds if a.label]
            if batch.name in (False, 'جديد'):
                seq = self.env['ir.sequence'].next_by_code('spike.blender.batch')
                batch.name = seq or f"BLD/{fields.Date.today().year}/{batch.id:04d}"

            move_dt = batch.date or fields.Datetime.now()
            Move.create({
                'date': move_dt,
                'tank_id': dst.id,
                'move_type': 'fill_in',
                'delta_kg': kg,
                'reference': batch.name,
                'notes': f'وارد من {mx.name}',
            })
            Move.create({
                'date': move_dt,
                'tank_id': mx.id,
                'move_type': 'dispatch_out',
                'delta_kg': _r2(-kg),
                'reference': batch.name,
                'notes': f'إرسال إلى {dst.name}',
            })
            mx.write({'mix_sn300_kg': new_s3, 'mix_sn900_kg': new_s9})
            if batch.reset_mixer_after:
                mx._reset_balance(f'تصفير بعد {batch.name}', mark_additives=False, reference=batch.name)
                if active_adds:
                    active_adds.write({'batch_ref': batch.name, 'batch_id': batch.id})
            elif _r2(mx.current_qty_kg) <= 0:
                mx.write({'mix_sn300_kg': 0.0, 'mix_sn900_kg': 0.0})
                if active_adds:
                    active_adds.write({'batch_ref': batch.name, 'batch_id': batch.id})

            batch.write({
                'date': move_dt,
                'sn300_kg': disp_s3,
                'sn900_kg': disp_s9,
                'total_kg': kg,
                'additives_json': json.dumps(add_labels, ensure_ascii=False),
                'additives_summary': '، '.join(add_labels),
                'state': 'done',
            })
        return True

    def action_reverse(self):
        Move = self.env['spike.blender.move']
        Additive = self.env['spike.blender.additive']
        now = fields.Datetime.now()
        for batch in self:
            if batch.state != 'done':
                raise UserError('يمكن عكس العمليات المنفذة فقط.')
            if batch.dest_tank_id:
                Move.create({
                    'date': now,
                    'tank_id': batch.dest_tank_id.id,
                    'move_type': 'reversal',
                    'delta_kg': _r2(-batch.total_kg),
                    'reference': batch.name,
                    'notes': f'عكس استلام {batch.name}',
                })
            if batch.mixer_tank_id:
                mx = batch.mixer_tank_id
                Move.create({
                    'date': now,
                    'tank_id': mx.id,
                    'move_type': 'reversal',
                    'delta_kg': _r2(batch.total_kg),
                    'reference': batch.name,
                    'notes': f'إعادة إلى الخلاطة من {batch.name}',
                })
                mx.write({
                    'mix_sn300_kg': _r2(mx.mix_sn300_kg + batch.sn300_kg),
                    'mix_sn900_kg': _r2(mx.mix_sn900_kg + batch.sn900_kg),
                })
            if batch.name and batch.name != '-':
                reset_moves = Move.search([
                    ('move_type', '=', 'reset'),
                    ('reference', '=', batch.name),
                ])
                for rm in reset_moves:
                    if rm.tank_id:
                        Move.create({
                            'date': now,
                            'tank_id': rm.tank_id.id,
                            'move_type': 'reversal',
                            'delta_kg': _r2(-rm.delta_kg),
                            'reference': batch.name,
                            'notes': f'عكس تصفير تلقائي بعد {batch.name}',
                        })
                Additive.search([('batch_ref', '=', batch.name)]).write({
                    'batch_ref': False,
                    'batch_id': False,
                })
            if batch.mixer_tank_id:
                batch.mixer_tank_id._normalize_mixer_comp()
            batch.state = 'reversed'


class SpikeBlenderBatchLine(models.Model):
    """نموذج محفوظ للتوافق التاريخي مع السجلات القديمة قبل الترقية."""
    _name = 'spike.blender.batch.line'
    _description = 'سطر خلطة قديم (توافق تاريخي)'

    batch_id = fields.Many2one('spike.blender.batch', required=True, ondelete='cascade')
    source_tank_id = fields.Many2one('spike.blender.tank', string='التانك المصدر', ondelete='set null')
    source_tank_name_snapshot = fields.Char(readonly=True)
    source_type_snapshot = fields.Selection(TANK_TYPES, readonly=True)
    qty_input = fields.Float(string='الوزن', default=0.0)
    unit = fields.Selection(QTY_UNITS, string='الوحدة', default='kg', required=True)
    qty_kg = fields.Float(string='الوزن (كجم)', compute='_compute_qty_kg', store=True)
    reset_after = fields.Boolean(string='تصفير المصدر')

    @api.depends('qty_input', 'unit')
    def _compute_qty_kg(self):
        for rec in self:
            rec.qty_kg = _to_kg(rec.qty_input, rec.unit)


class SpikeBlenderTransferWizard(models.TransientModel):
    _name = 'spike.blender.transfer.wizard'
    _description = 'معالج استقبال وتحويل وسحب التانكات'

    mode = fields.Selection([
        ('raw_receipt', 'استقبال زيت خام'),
        ('raw_to_main_mixer', 'نقل خام ← الخلاطة الرئيسية'),
        ('main_mixer_to_mid', 'تحويل الخلاطة الرئيسية ← SN300 أو SN900'),
        ('manual_out', 'سحب تعبئة يدوي'),
    ], string='نوع العملية', required=True, default='raw_to_main_mixer')
    additive_name = fields.Char(string='إضافة وصفية (عند التحويل إلى SN900 فقط)')
    additive_qty = fields.Float(string='كمية الإضافة', default=0.0)
    additive_unit = fields.Selection(ADDITIVE_UNITS, string='وحدة الإضافة', default='bag')
    additive_notes = fields.Char(string='ملاحظات الإضافة')

    source_tank_id = fields.Many2one('spike.blender.tank', string='من تانك')
    dest_tank_id = fields.Many2one('spike.blender.tank', string='إلى تانك')
    qty_input = fields.Float(string='الكمية / الوزن', required=True)
    unit = fields.Selection(QTY_UNITS, string='الوحدة', default='kg', required=True)
    qty_kg = fields.Float(string='الإجمالي (كجم)', compute='_compute_qty_kg')
    reset_source = fields.Boolean(string='التانك المصدر فرغ فعلياً — صفّر المتبقي')
    notes = fields.Char(string='ملاحظات / رقم النقلة')
    warning_message = fields.Text(string='تنبيه', compute='_compute_warning')

    @api.depends('qty_input', 'unit')
    def _compute_qty_kg(self):
        for rec in self:
            rec.qty_kg = _to_kg(rec.qty_input, rec.unit)

    @api.depends('mode', 'source_tank_id', 'dest_tank_id', 'qty_kg')
    def _compute_warning(self):
        for rec in self:
            msgs = []
            if rec.mode in ('raw_to_main_mixer', 'main_mixer_to_mid', 'manual_out') and rec.source_tank_id:
                src = rec.source_tank_id
                if rec.qty_kg > src.current_qty_kg:
                    within = (
                        src.current_qty_kg > 0
                        and (rec.qty_kg - src.current_qty_kg) <= src.current_qty_kg * (src.tolerance_pct / 100.0)
                    )
                    if within:
                        msgs.append(f"تنبيه مرن: الوزن أعلى قليلاً لكنه ضمن الهامش ±{src.tolerance_pct:g}%.")
                    else:
                        msgs.append(f"تنبيه (غير مانع): الوزن يتجاوز رصيد المصدر ({_fmt_num(src.current_qty_kg)} كجم).")
            if rec.mode in ('raw_receipt', 'raw_to_main_mixer', 'main_mixer_to_mid') and rec.dest_tank_id and rec.qty_kg > 0:
                dst = rec.dest_tank_id
                after = _r2(dst.current_qty_kg + rec.qty_kg)
                if dst.capacity_kg > 0 and after > dst.capacity_kg:
                    msgs.append(f"تنبيه سعة: سيتجاوز '{dst.name}' سعته ({_fmt_num(dst.capacity_kg)} كجم).")
            rec.warning_message = '\n'.join(msgs) if msgs else False

    def action_execute(self):
        self.ensure_one()
        Tank = self.env['spike.blender.tank']
        if self.mode == 'raw_receipt':
            Tank.ui_receive_raw(self.dest_tank_id.id, self.qty_input, self.unit, self.notes)
        elif self.mode == 'raw_to_main_mixer':
            Tank.ui_transfer_raw_to_main_mixer(
                self.source_tank_id.id, self.dest_tank_id.id,
                self.qty_input, self.unit, self.reset_source, self.notes,
            )
        elif self.mode == 'main_mixer_to_mid':
            add_payload = None
            if (self.additive_name or '').strip():
                add_payload = {
                    'name': self.additive_name,
                    'qty': self.additive_qty,
                    'unit': self.additive_unit,
                    'notes': self.additive_notes or '',
                }
            Tank.ui_convert_main_mixer(
                self.source_tank_id.id, self.dest_tank_id.id,
                self.qty_input, self.unit, self.reset_source, self.notes,
                additive=add_payload,
            )
        elif self.mode == 'manual_out':
            Tank.ui_manual_out(
                self.source_tank_id.id, self.qty_input, self.unit,
                self.reset_source, self.notes,
            )
        return {'type': 'ir.actions.act_window_close'}


class SpikeBlenderResetWizard(models.TransientModel):
    _name = 'spike.blender.reset.wizard'
    _description = 'معالج تصفير رصيد التانك / الخلاطة'

    tank_id = fields.Many2one('spike.blender.tank', string='الوحدة', required=True)
    current_qty_kg = fields.Float(related='tank_id.current_qty_kg', string='الرصيد الحالي (كجم)', readonly=True)
    reason = fields.Char(string='سبب التصفير (اختياري)')

    def action_confirm_reset(self):
        self.ensure_one()
        self.tank_id._reset_balance(self.reason or 'تصفير عند النفاد')
        return {'type': 'ir.actions.act_window_close'}


class SpikeBlenderTankEditWizard(models.TransientModel):
    _name = 'spike.blender.tank.edit.wizard'
    _description = 'تعديل بيانات التانك / الخلاطة'

    tank_id = fields.Many2one('spike.blender.tank', string='الوحدة', required=True, readonly=True)
    tank_type = fields.Selection(related='tank_id.tank_type', string='المرحلة', readonly=True)
    current_qty_kg = fields.Float(related='tank_id.current_qty_kg', string='الرصيد الحالي (كجم)', readonly=True)
    name = fields.Char(string='الاسم', required=True)
    capacity_kg = fields.Float(string='السعة الاستيعابية (كجم)', required=True)
    tolerance_pct = fields.Float(string='هامش التفاوت المرن (%)', default=5.0)
    oil_id = fields.Many2one('spike.oil', string='ربط اختياري مع spike.oil')

    def action_save(self):
        self.ensure_one()
        name = (self.name or '').strip()
        if not name:
            raise UserError('اكتب الاسم.')
        if self.capacity_kg < 0:
            raise UserError('السعة يجب أن تكون صفراً أو موجبة.')
        if self.tolerance_pct < 0 or self.tolerance_pct > 100:
            raise UserError('الهامش بين 0 و 100%.')
        vals = {
            'name': name,
            'capacity_kg': self.capacity_kg,
            'tolerance_pct': self.tolerance_pct,
        }
        if self.tank_id.tank_type == 'final':
            vals['oil_id'] = self.oil_id.id
        self.tank_id.write(vals)
        return {'type': 'ir.actions.act_window_close'}