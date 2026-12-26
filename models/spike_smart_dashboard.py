# -*- coding: utf-8 -*-
import logging
import math
from collections import defaultdict

from odoo import models, fields, api, _
from odoo.exceptions import UserError
from odoo.tools import float_compare, html_sanitize

_logger = logging.getLogger(__name__)

# =============================================================================
# الثوابت والإعدادات العامة للوحة القيادة
# =============================================================================

MAX_AI_PROMPT_LENGTH = 4000
MAX_AUDIT_PREVIEW = 15
MAX_CLOSED_QUOTATIONS = 10
MAX_RECENT_PROD_LOGS = 8
MAX_RECEIPTS_FETCH = 6
MAX_OUTBOUNDS_FETCH = 6
MAX_RECENT_MOVEMENTS = 10
MAX_ACTIVE_ALERTS = 10
MAX_DECISION_LOG = 8
MAX_SUMMARY_ORDERS = 4

CUTOFF_CRITICAL_DAYS = 4
CUTOFF_HIGH_DAYS = 8
CUTOFF_SOON_DAYS = 10
CUTOFF_MEDIUM_DAYS = 14

CTYPE_LABELS = {
    'cartoon': 'كراتين',
    'plastic': 'عبوات بلاستيك',
    'sticker': 'استيكرات',
    'cap': 'أغطية',
    'foil': 'فويل / سيل',
    'oils': 'زيوت وخلطات',
    'other': 'أخرى',
}

STATE_LABELS = {
    'draft': 'مسودة',
    'nready': 'غير جاهز',
    'pready': 'جاهز جزئياً',
    'ready': 'جاهز للإنتاج',
    'in_progress': 'قيد التصنيع',
    'done': 'مكتمل',
}

ORDER_STATE_LABELS = {
    'draft': 'مسودة',
    'in_progress': 'قيد التنفيذ',
    'done': 'مكتمل',
}

QUOTATION_STATE_LABELS = {
    'draft': 'مسودة تسعير',
    'sent': 'تم الإرسال',
    'approved': 'معتمد',
    'cancelled': 'ملغي',
}

NOTE_TYPE_LABELS = {
    'note': 'ملاحظة',
    'activity': 'نشاط',
    'alert': 'تنبيه',
}

NOTE_STATE_LABELS = {
    'draft': 'مسودة',
    'in_progress': 'قيد التنفيذ',
    'done': 'منجز',
    'cancelled': 'ملغي',
}

PRIORITY_LABELS = {
    '0': 'عادي',
    '1': 'متوسط',
    '2': 'عاجل',
    '3': 'أولوية قصوى',
}

ALLOWED_OPEN_MODELS = {
    'spike.order': 'أوردرات العملاء',
    'spike.manufacture': 'أوامر التصنيع',
    'spike.consumable': 'المستهلكات والتعبئة',
    'spike.oil': 'الزيوت الأساسية',
    'spike.quotation': 'عروض الأسعار',
    'spike.spikeorder': 'طلبات التوريد',
    'spike.receipt': 'أذون الوارد',
    'spike.outbound': 'أذون الصادر',
    'spike.product': 'المنتجات',
    'spike.category': 'فئات المنتجات',
    'spike.carton.dimension': 'أبعاد الكراتين',
    'spike.contact': 'جهات الاتصال',
    'spike.note.activity': 'الملاحظات والتنبيهات',
}

VALID_DOMAIN_OPERATORS = {'&', '|', '!'}
VALID_DOMAIN_LEAF_OPERATORS = {
    '=', '!=', '>', '>=', '<', '<=', '=?',
    '=like', 'like', 'not like', 'ilike', 'not ilike', '=ilike',
    'in', 'not in', 'child_of', 'parent_of', 'any', 'not any',
}
VALID_MFG_FILTERS = {'all', 'ready_now', 'partial', 'blocked', 'urgent', 'in_progress'}


class SpikeSmartDashboard(models.AbstractModel):
    _name = 'spike.smart.dashboard'
    _description = 'Spikelube Comprehensive Smart Control & Monitoring Engine'

    # =========================================================================
    # أدوات مساعدة للتحقق والتنسيق والحسابات الموحّدة
    # =========================================================================

    @staticmethod
    def _clean_float(value, precision=2):
        if isinstance(value, bool):
            return 0.0
        try:
            num = float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(num):
            return 0.0
        val = round(num, precision)
        return 0.0 if val == 0.0 else val

    @classmethod
    def _format_oil_qty(cls, value):
        val = cls._clean_float(value, 4)
        if float_compare(val, 0.0, precision_digits=4) == 0:
            return 0.0
        return val

    @classmethod
    def _format_oil_str(cls, value):
        """تنسيق وزن الزيت نصياً بدقة تصل إلى 4 خانات بدون الصيغة العلمية."""
        num = cls._format_oil_qty(value)
        if num == 0.0:
            return '0'
        text = f"{num:.4f}".rstrip('0').rstrip('.')
        return text or '0'

    @staticmethod
    def _extract_m2o_id(val):
        if isinstance(val, (list, tuple)) and val:
            return val[0]
        return val or False

    @staticmethod
    def _safe_int(value, label, positive=False):
        if isinstance(value, bool):
            raise UserError(_('قيمة "%s" غير صالحة.') % label)
        if isinstance(value, int):
            result = value
        else:
            try:
                num = float(value)
            except (TypeError, ValueError):
                raise UserError(_('قيمة "%s" يجب أن تكون رقماً صحيحاً.') % label)
            if not math.isfinite(num) or not num.is_integer():
                raise UserError(_('قيمة "%s" يجب أن تكون رقماً صحيحاً.') % label)
            result = int(num)
        if positive and result <= 0:
            raise UserError(_('يجب أن تكون قيمة "%s" أكبر من الصفر.') % label)
        return result

    @staticmethod
    def _safe_float(value, label, positive=False):
        if isinstance(value, bool):
            raise UserError(_('قيمة "%s" غير صالحة.') % label)
        try:
            num = float(value)
        except (TypeError, ValueError):
            raise UserError(_('قيمة "%s" يجب أن تكون رقماً صالحاً.') % label)
        if not math.isfinite(num):
            raise UserError(_('قيمة "%s" غير صالحة.') % label)
        if positive and num <= 0:
            raise UserError(_('يجب أن تكون قيمة "%s" أكبر من الصفر.') % label)
        return num

    @staticmethod
    def _normalize_priority(value, default='0'):
        if isinstance(value, bool) or value in (None, ''):
            return default
        p_str = str(value).strip()
        return p_str if p_str in PRIORITY_LABELS else None

    @staticmethod
    def _validate_domain(domain):
        if not isinstance(domain, list):
            raise UserError(_('معيار التصفية غير صالح.'))
        for token in domain:
            if isinstance(token, str):
                if token not in VALID_DOMAIN_OPERATORS:
                    raise UserError(_('معامل التصفية "%s" غير صالح.') % token)
            elif isinstance(token, (list, tuple)) and len(token) == 3:
                field_name, op = token[0], token[1]
                if not isinstance(field_name, str) or not field_name.strip():
                    raise UserError(_('اسم الحقل في شرط التصفية غير صالح.'))
                if not isinstance(op, str) or op not in VALID_DOMAIN_LEAF_OPERATORS:
                    raise UserError(_('معامل المقارنة "%s" غير صالح.') % op)
            else:
                raise UserError(_('صيغة معيار التصفية غير صالحة.'))
        return domain

    @staticmethod
    def _line_remaining_need(line, fin_qty):
        """حساب الاحتياج المتبقي للسطر مع تفادي أخطاء التقريب العشري."""
        used = (fin_qty or 0) * (line.package_consumable or 0)
        raw_rem = (line.consumable_quantity or 0) - used
        return max(0, int(round(raw_rem)))

    @staticmethod
    def _format_orders_summary(competing_labels):
        unique_labels = list(dict.fromkeys(competing_labels))
        extra = len(unique_labels) - MAX_SUMMARY_ORDERS
        summary = '، '.join(unique_labels[:MAX_SUMMARY_ORDERS])
        return summary + (f" (+{extra})" if extra > 0 else '')

    @staticmethod
    def _format_cutoff_urgency(days_left):
        if days_left < 0:
            abs_d = abs(days_left)
            if abs_d == 1:
                return 'overdue', 'متأخر يوم واحد'
            if abs_d == 2:
                return 'overdue', 'متأخر يومين'
            if abs_d <= 10:
                return 'overdue', f'متأخر {abs_d} أيام'
            return 'overdue', f'متأخر {abs_d} يوماً'
        if days_left == 0:
            return 'critical', 'اليوم'
        if days_left == 1:
            return 'critical', 'غداً'
        if days_left == 2:
            return 'critical', 'خلال يومين'
        if days_left <= CUTOFF_CRITICAL_DAYS:
            return 'critical', f'خلال {days_left} أيام'
        if days_left <= CUTOFF_SOON_DAYS:
            return 'soon', f'خلال {days_left} أيام'
        return 'normal', f'بعد {days_left} يوماً'

    @api.model
    def action_refresh_app_memory(self, generate_ai_briefing=False):
        """إعادة بناء وتحديث الذاكرة التشغيلية للتطبيق (spike.ai.memory) فوراً."""
        if 'spike.ai.memory' not in self.env:
            raise UserError(_('وحدة الذاكرة التشغيلية غير متاحة حالياً.'))

        with_briefing = generate_ai_briefing is True
        # حفظ أي تعديلات معلّقة وتفريغ كاش المعاملة الحالية لقراءة أحدث بيانات من قاعدة البيانات
        self.env.invalidate_all()

        try:
            memory = self.env['spike.ai.memory']._get_main_memory()
            if not memory:
                raise UserError(_('تعذر العثور على سجل الذاكرة التشغيلية الرئيسي.'))

            memory.action_rebuild_index(generate_ai_briefing=with_briefing)
            memory.invalidate_recordset(['last_sync_date', 'is_dirty', 'compact_digest'])
        except UserError:
            raise
        except Exception:
            _logger.exception("خطأ أثناء إعادة بناء الذاكرة التشغيلية للتطبيق.")
            raise UserError(_('تعذر تحديث ذاكرة التطبيق حالياً، يرجى مراجعة سجل الأخطاء.'))

        last_sync_str = ''
        if memory.last_sync_date:
            local_dt = fields.Datetime.context_timestamp(self, memory.last_sync_date)
            last_sync_str = local_dt.strftime('%Y-%m-%d %H:%M')

        return {
            'success': True,
            'last_sync': last_sync_str,
            'is_dirty': bool(memory.is_dirty),
            'with_briefing': with_briefing,
        }

    @api.model
    def _cron_refresh_app_memory(self):
        """تحديث مجدول للذاكرة التشغيلية فقط عند الحاجة (مفقودة أو تغيّرت البيانات)."""
        memory = self.env['spike.ai.memory']._get_main_memory() if 'spike.ai.memory' in self.env else False
        if not memory:
            return False
        if not memory.compact_digest or memory.is_dirty:
            return self.action_refresh_app_memory(generate_ai_briefing=False)
        return False
    
    @api.model
    def _compute_expected_mfg_state(self, mfg):
        """تحديد حالة الجاهزية الصحيحة لأمر التصنيع بناءً على توفر الخامات والزيت."""
        if mfg.state == 'done':
            return 'done'
        if mfg.state == 'in_progress':
            return 'in_progress'
        rem = int(mfg.q_remaining or 0)
        can_prod = int(mfg.package_to_production or 0)
        if rem <= 0:
            return 'ready'
        if mfg.is_zero or can_prod <= 0:
            return 'nready'
        if mfg.check or mfg.oil_check or can_prod < rem:
            return 'pready'
        return 'ready'

    @api.model
    def _get_memory_safe(self):
        if 'spike.ai.memory' not in self.env:
            return False
        try:
            with self.env.cr.savepoint():
                return self.env['spike.ai.memory']._get_main_memory()
        except Exception as exc:
            _logger.warning("تعذر الوصول إلى الذاكرة التشغيلية: %s", exc)
            return False

    @api.model
    def _log_decision(self, text, rebuild_index=False, safe=True):
        """تسجيل قرار تشغيلي داخل savepoint لمنع إسقاط العمليات الأساسية عند أي خطأ بالذاكرة."""
        def _execute():
            if 'spike.ai.memory' not in self.env:
                return False
            memory = self.env['spike.ai.memory']._get_main_memory()
            memory.action_append_decision(text)
            if rebuild_index:
                memory.action_rebuild_index(generate_ai_briefing=False)
            return memory

        if not safe:
            return _execute()
        try:
            with self.env.cr.savepoint():
                return _execute()
        except Exception as exc:
            _logger.warning("تعذر تسجيل القرار في الذاكرة التشغيلية: %s", exc)
            return False

    @api.model
    def _rebuild_memory_safe(self, memory=False):
        try:
            with self.env.cr.savepoint():
                mem = memory or self.env['spike.ai.memory']._get_main_memory()
                mem.action_rebuild_index(generate_ai_briefing=False)
        except Exception as exc:
            _logger.warning("تعذر تحديث فهرس الذاكرة التشغيلية: %s", exc)

    @api.model
    def _fetch_recent_dated_first(self, model_name, limit, extra_domain=None):
        """جلب السجلات المؤرخة أولاً لتجنب ظهور NULLS FIRST عند الفرز التنازلي."""
        Model = self.env[model_name]
        base_domain = list(extra_domain or [])
        dated = Model.search(
            base_domain + [('date', '!=', False)],
            order='date desc, id desc',
            limit=limit,
        )
        docs = list(dated)
        remaining = limit - len(docs)
        if remaining > 0:
            undated = Model.search(
                base_domain + [('date', '=', False)],
                order='create_date desc, id desc',
                limit=remaining,
            )
            docs.extend(undated)
        return docs

    # =========================================================================
    # مجمّعات البيانات الداخلية (Internal Data Builders)
    # =========================================================================

    @api.model
    def _collect_material_needs(self, active_mfgs):
        """تجميع احتياجات المستهلكات والزيوت للأوامر النشطة دفعة واحدة (منع N+1)."""
        lines_by_mfg = defaultdict(list)
        needed_by_consumable = defaultdict(int)
        orders_by_consumable = defaultdict(list)
        needed_by_oil = defaultdict(float)
        orders_by_oil = defaultdict(list)

        if not active_mfgs:
            return lines_by_mfg, needed_by_consumable, orders_by_consumable, needed_by_oil, orders_by_oil

        active_lines = self.env['spike.manufacture.consumable'].search([
            ('manufacture_id', 'in', active_mfgs.ids),
        ])
        for line in active_lines:
            mfg = line.manufacture_id
            lines_by_mfg[mfg.id].append(line)
            c = line.consumable_id
            if not c:
                continue
            rem_need = self._line_remaining_need(line, mfg.q_finished)
            if rem_need > 0:
                needed_by_consumable[c.id] += rem_need
                orders_by_consumable[c.id].append(f"#{mfg.id} ({mfg.order_id.name or '-'})")

        for m in active_mfgs:
            still_oil = float(m.still_req_oil or 0.0)
            if m.oil_id and float_compare(still_oil, 0.0, precision_digits=4) > 0:
                needed_by_oil[m.oil_id.id] += still_oil
                orders_by_oil[m.oil_id.id].append(f"#{m.id} ({m.order_id.name or '-'})")

        return lines_by_mfg, needed_by_consumable, orders_by_consumable, needed_by_oil, orders_by_oil

    @api.model
    def _build_orders_summary(self, open_orders, mfgs_by_order, today):
        """بناء قائمة الطلبات المفتوحة ومؤشرات الشحن والبنود غير المولّد لها تصنيع."""
        # تمهيد جلب أسطر الطلبات دفعة واحدة لمنع N+1
        if open_orders:
            open_orders.mapped('order_line_ids')

        orders_data = []
        urgent_cutoffs_count = 0
        total_open_packages = 0
        total_open_weight_kg = 0.0
        total_open_cbm = 0.0
        orders_missing_mfg_count = 0

        for o in open_orders:
            o_mfgs = mfgs_by_order.get(o.id, [])
            total_req = sum(m.quantity or 0 for m in o_mfgs)
            total_fin = sum(m.q_finished or 0 for m in o_mfgs)
            pct = min(100, round((total_fin / total_req) * 100)) if total_req > 0 else 0
            blocked_cnt_ord = sum(
                1 for m in o_mfgs
                if m.state != 'done' and (m.is_zero or m.check or m.oil_check)
            )

            active_mfg_line_ids = {m.order_line_id.id for m in o_mfgs if m.order_line_id}
            missing_mfg_lines = sum(1 for ol in o.order_line_ids if ol.id not in active_mfg_line_ids)
            if missing_mfg_lines > 0:
                orders_missing_mfg_count += 1

            days_left = None
            urgency = 'none'
            urgency_label = 'غير محدد'
            if o.cutoff_date:
                days_left = (o.cutoff_date - today).days
                urgency, urgency_label = self._format_cutoff_urgency(days_left)
                if urgency in ('overdue', 'critical'):
                    urgent_cutoffs_count += 1

            total_open_packages += int(o.total_products or 0)
            total_open_weight_kg += float(o.total_weight or 0.0)
            total_open_cbm += float(o.total_cbm or 0.0)

            qt = o.quotation_id
            orders_data.append({
                'id': o.id,
                'name': o.name or f'#{o.id}',
                'customer': o.contact_id.name or 'غير محدد',
                'state': o.state,
                'state_label': ORDER_STATE_LABELS.get(o.state, o.state),
                'booking_date': str(o.booking_date) if o.booking_date else '-',
                'ready_date': str(o.ready_date) if o.ready_date else '-',
                'cutoff_date': str(o.cutoff_date) if o.cutoff_date else '-',
                'days_left': days_left,
                'urgency': urgency,
                'urgency_label': urgency_label,
                'packages': int(o.total_products or 0),
                'weight_ton': self._clean_float((o.total_weight or 0.0) / 1000.0, 2),
                'total_cbm': self._clean_float(o.total_cbm or 0.0, 2),
                'mfg_total': len(o_mfgs),
                'mfg_done': sum(1 for m in o_mfgs if m.state == 'done'),
                'blocked_count': blocked_cnt_ord,
                'missing_mfg_lines': missing_mfg_lines,
                'progress_pct': pct,
                'quotation_id': qt.id if qt else False,
                'quotation_state': qt.state if qt else 'none',
                'quotation_state_label': QUOTATION_STATE_LABELS.get(qt.state, 'غير مسعّر') if qt else 'بدون عرض سعر',
                'quotation_total': self._clean_float(qt.amount_total or 0.0, 2) if qt else 0.0,
                'quotation_currency': ((qt.currency_id.symbol or qt.currency_id.name) if (qt and qt.currency_id) else ''),
            })

        return (
            orders_data,
            urgent_cutoffs_count,
            total_open_packages,
            total_open_weight_kg,
            total_open_cbm,
            orders_missing_mfg_count,
        )

    @api.model
    def _build_manufactures_summary(self, active_mfgs, lines_by_mfg, s_filter, q_lower):
        """بناء طابور التصنيع وتشخيص أسباب التعثر بدقة شاملة للزيت والإكسسوارات."""
        mfg_data = []
        ready_full_cnt = 0
        partial_cnt = 0
        blocked_cnt = 0
        in_progress_mfg_cnt = 0
        mismatch_cnt = 0

        for m in active_mfgs:
            rem_qty = int(m.q_remaining or 0)
            can_prod = int(m.package_to_production or 0)
            req_qty = int(m.quantity or 0)
            fin_qty = int(m.q_finished or 0)
            pct = min(100, round((fin_qty / req_qty) * 100)) if req_qty > 0 else 0

            if m.state == 'in_progress':
                in_progress_mfg_cnt += 1

            if rem_qty > 0:
                if can_prod >= rem_qty:
                    ready_full_cnt += 1
                elif can_prod > 0:
                    partial_cnt += 1
                else:
                    blocked_cnt += 1

            expected_state = self._compute_expected_mfg_state(m)
            is_mismatch = m.state not in ('in_progress', 'done') and m.state != expected_state
            if is_mismatch:
                mismatch_cnt += 1

            mfg_lines = lines_by_mfg.get(m.id, [])
            shortage_parts = []
            acc_shortage_count = 0
            for line in mfg_lines:
                if not line.consumable_id:
                    continue
                rem_need = self._line_remaining_need(line, fin_qty)
                alloc = int(line.allocated_stock or 0)
                if rem_need > alloc:
                    acc_shortage_count += 1
                    shortage_parts.append(
                        f"{line.consumable_id.name or '-'} (مطلوب {rem_need} / مخصص {alloc})"
                    )

            has_oil_issue = bool(m.oil_check)
            has_acc_issue = acc_shortage_count > 0
            if has_oil_issue:
                oil_label = m.oil_id.name if m.oil_id else 'غير محدد'
                oil_avail = self._format_oil_str(m.oil_id.available_stock) if m.oil_id else '0'
                shortage_parts.insert(
                    0,
                    f"زيت {oil_label} (متبقي {self._format_oil_str(m.still_req_oil)} kg / متاح {oil_avail} kg)",
                )

            if rem_qty <= 0:
                root_cause = 'مكتمل الإنتاج (بانتظار الإغلاق)'
                cause_type = 'ok'
            elif not mfg_lines and not has_oil_issue:
                root_cause = 'بدون سطور خامات'
                cause_type = 'accessory'
            elif not has_oil_issue and not has_acc_issue:
                if can_prod <= 0:
                    root_cause = 'رصيد متاح 0 (يحتاج مراجعة التخصيص)'
                    cause_type = 'accessory'
                elif can_prod < rem_qty:
                    root_cause = f'جاهز جزئياً ({can_prod}/{rem_qty})'
                    cause_type = 'accessory'
                else:
                    root_cause = 'جاهز 100%'
                    cause_type = 'ok'
            elif has_oil_issue and has_acc_issue:
                root_cause = 'عجز زيت + إكسسوار'
                cause_type = 'both'
            elif has_oil_issue:
                root_cause = f"نقص زيت ({m.oil_id.name if m.oil_id else '-'})"
                cause_type = 'oil'
            else:
                root_cause = f"نقص إكسسوار ({acc_shortage_count})"
                cause_type = 'accessory'

            p_norm = self._normalize_priority(m.priority, default='0') or '0'
            if s_filter == 'ready_now' and not (rem_qty > 0 and can_prod >= rem_qty):
                continue
            if s_filter == 'partial' and not (0 < can_prod < rem_qty):
                continue
            if s_filter == 'blocked' and not (rem_qty > 0 and can_prod <= 0):
                continue
            if s_filter == 'urgent' and p_norm not in ('2', '3'):
                continue
            if s_filter == 'in_progress' and m.state != 'in_progress':
                continue

            state_label = STATE_LABELS.get(m.state, m.state)
            if q_lower:
                haystack = (
                    f"{m.id} #{m.id} {m.product_id.name or ''} {m.product_package or ''} "
                    f"{m.order_id.name or ''} {m.order_id.contact_id.name or ''} "
                    f"{m.oil_id.name or ''} {state_label} {root_cause}"
                ).lower()
                if q_lower not in haystack:
                    continue

            mfg_data.append({
                'id': m.id,
                'name': m.product_id.name or '-',
                'package': m.product_package or '-',
                'order_id': m.order_id.id if m.order_id else False,
                'order_name': m.order_id.name or '-',
                'customer': m.order_id.contact_id.name or '-',
                'cutoff_date': str(m.order_id.cutoff_date) if m.order_id.cutoff_date else '-',
                'priority': p_norm,
                'priority_label': PRIORITY_LABELS.get(p_norm, 'عادي'),
                'state': m.state,
                'state_label': state_label,
                'expected_state_label': STATE_LABELS.get(expected_state, expected_state),
                'is_mismatch': is_mismatch,
                'quantity': req_qty,
                'q_finished': fin_qty,
                'q_remaining': rem_qty,
                'progress_pct': pct,
                'can_produce': can_prod,
                'oil_name': m.oil_id.name if m.oil_id else '-',
                'still_req_oil': self._format_oil_qty(m.still_req_oil),
                'root_cause': root_cause,
                'cause_type': cause_type,
                'shortages_detail': ' | '.join(shortage_parts),
            })

        return (
            mfg_data,
            ready_full_cnt,
            partial_cnt,
            blocked_cnt,
            in_progress_mfg_cnt,
            mismatch_cnt,
        )

    @api.model
    def _build_daily_production_summary(self, today):
        ProdLog = self.env['spike.manufacture.production']
        today_logs = ProdLog.search([('date', '=', today)], order='id desc')
        today_produced_qty = sum(int(l.quantity or 0) for l in today_logs)
        recent_docs = self._fetch_recent_dated_first(
            'spike.manufacture.production',
            MAX_RECENT_PROD_LOGS,
        )
        recent_prod_logs = [
            {
                'id': l.id,
                'date': str(l.date) if l.date else '-',
                'mfg_id': l.manufacture_id.id if l.manufacture_id else False,
                'product': (
                    l.manufacture_id.product_id.name
                    if (l.manufacture_id and l.manufacture_id.product_id)
                    else '-'
                ),
                'order': (
                    l.manufacture_id.order_id.name
                    if (l.manufacture_id and l.manufacture_id.order_id)
                    else '-'
                ),
                'quantity': int(l.quantity or 0),
            }
            for l in recent_docs
        ]
        return {
            'today_date': str(today),
            'today_total_qty': today_produced_qty,
            'today_entries_count': len(today_logs),
            'recent_logs': recent_prod_logs,
        }

    @api.model
    def _build_consumables_summary(self, needed_by_consumable, orders_by_consumable):
        """بناء ملخص مراقبة المستهلكات ومصفوفة العجز."""
        all_consumables = self.env['spike.consumable'].search([('active', '=', True)], order='ctype asc, name asc')
        consumables_by_type = defaultdict(
            lambda: {'count': 0, 'zero_count': 0, 'deficit_count': 0, 'total_stock': 0}
        )
        consumables_items = []
        consumable_deficits = []
        zero_consumables_count = 0

        for c in all_consumables:
            ctype = c.ctype or 'other'
            ctype_label = CTYPE_LABELS.get(ctype, 'أخرى')
            stock = int(c.stock or 0)
            reserved = int(c.reserved_stock or 0)
            available = int(c.available_stock or 0)
            needed = int(needed_by_consumable.get(c.id, 0))
            deficit = max(0, needed - stock)
            neg_avail = max(0, -available)
            has_shortage = deficit > 0 or neg_avail > 0
            shortage_qty = max(deficit, neg_avail)

            if stock <= 0:
                zero_consumables_count += 1
                consumables_by_type[ctype]['zero_count'] += 1
            if has_shortage:
                consumables_by_type[ctype]['deficit_count'] += 1

            consumables_by_type[ctype]['count'] += 1
            consumables_by_type[ctype]['total_stock'] += stock

            status = (
                'deficit' if has_shortage
                else ('empty' if stock <= 0 else ('low' if available <= 0 and needed > 0 else 'ok'))
            )
            item_row = {
                'id': c.id,
                'name': c.name,
                'ctype': ctype,
                'ctype_label': ctype_label,
                'stock': stock,
                'reserved': reserved,
                'available': available,
                'needed': needed,
                'deficit': deficit,
                'has_shortage': has_shortage,
                'shortage_qty': shortage_qty,
                'status': status,
                'orders_summary': self._format_orders_summary(orders_by_consumable.get(c.id, [])),
            }
            consumables_items.append(item_row)
            if has_shortage:
                consumable_deficits.append(item_row)

        consumable_deficits.sort(key=lambda x: (-x['shortage_qty'], x['name'] or ''))
        consumables_categories = [
            {
                'ctype': k,
                'label': CTYPE_LABELS.get(k, 'أخرى'),
                **v,
            }
            for k, v in consumables_by_type.items()
        ]
        return (
            len(all_consumables),
            consumables_categories,
            consumables_items,
            consumable_deficits,
            zero_consumables_count,
        )

    @api.model
    def _build_oils_summary(self, needed_by_oil, orders_by_oil):
        """بناء ملخص مراقبة الزيوت الأساسية ومصفوفة العجز بدقة 4 خانات عشرية."""
        all_oils = self.env['spike.oil'].search([('active', '=', True)], order='sequence asc, name asc')
        oils_items = []
        oil_deficits = []
        total_oil_stock_raw = 0.0
        total_oil_available_raw = 0.0
        zero_oils_count = 0

        for oil in all_oils:
            stock_raw = float(oil.stock or 0.0)
            reserved_raw = float(oil.reserved_stock or 0.0)
            available_raw = float(oil.available_stock or 0.0)
            needed_raw = float(needed_by_oil.get(oil.id, 0.0))
            deficit_raw = max(0.0, needed_raw - stock_raw)
            has_deficit = float_compare(deficit_raw, 0.0, precision_digits=4) > 0
            has_neg_avail = float_compare(available_raw, 0.0, precision_digits=4) < 0
            has_shortage = has_deficit or has_neg_avail
            shortage_raw = max(deficit_raw, abs(available_raw) if has_neg_avail else 0.0)

            is_stock_empty = float_compare(stock_raw, 0.0, precision_digits=4) <= 0
            if is_stock_empty:
                zero_oils_count += 1

            total_oil_stock_raw += stock_raw
            total_oil_available_raw += available_raw

            status = (
                'deficit' if has_shortage
                else ('empty' if is_stock_empty
                      else ('low' if float_compare(available_raw, 0.0, precision_digits=4) <= 0
                            and float_compare(needed_raw, 0.0, precision_digits=4) > 0 else 'ok'))
            )
            oil_row = {
                'id': oil.id,
                'name': oil.name,
                'base_oil': oil.base_oil or '-',
                'stock_kg': self._format_oil_qty(stock_raw),
                'reserved_kg': self._format_oil_qty(reserved_raw),
                'available_kg': self._format_oil_qty(available_raw),
                'needed_kg': self._format_oil_qty(needed_raw),
                'deficit_kg': self._format_oil_qty(deficit_raw),
                'has_shortage': has_shortage,
                'shortage_qty': self._format_oil_qty(shortage_raw),
                'status': status,
                'orders_summary': self._format_orders_summary(orders_by_oil.get(oil.id, [])),
            }
            oils_items.append(oil_row)
            if has_shortage:
                oil_deficits.append(oil_row)

        oil_deficits.sort(key=lambda x: (-x['shortage_qty'], x['name'] or ''))
        return (
            len(all_oils),
            oils_items,
            oil_deficits,
            self._clean_float(total_oil_stock_raw, 2),
            self._clean_float(total_oil_available_raw, 2),
            zero_oils_count,
        )

    @api.model
    def _build_quotations_summary(self, today):
        all_quotations = self.env['spike.quotation'].search([('active', '=', True)], order='id desc')
        qt_counts = {'draft': 0, 'sent': 0, 'approved': 0, 'cancelled': 0}
        qt_unpriced_count = 0
        qt_expired_count = 0
        approved_totals_raw = defaultdict(float)
        currency_symbols = defaultdict(set)
        open_quotations = []
        closed_quotations = []

        for qt in all_quotations:
            st = qt.state or 'draft'
            if st in qt_counts:
                qt_counts[st] += 1
            if st == 'draft' and (qt.amount_total or 0.0) <= 0:
                qt_unpriced_count += 1
            is_expired = bool(qt.validity_date and qt.validity_date < today and st in ('draft', 'sent'))
            if is_expired:
                qt_expired_count += 1

            cur = qt.currency_id
            sym = (cur.symbol or cur.name) if cur else ''
            code = cur.name if cur else ''
            if st == 'approved':
                currency_symbols[sym].add(code)
                approved_totals_raw[(sym, code)] += float(qt.amount_total or 0.0)

            row = {
                'id': qt.id,
                'name': qt.name or f'#{qt.id}',
                'order_id': qt.order_id.id if qt.order_id else False,
                'order_name': qt.order_id.name or '-',
                'customer': qt.contact_id.name or '-',
                'state': st,
                'state_label': QUOTATION_STATE_LABELS.get(st, st),
                'quotation_date': str(qt.quotation_date) if qt.quotation_date else '-',
                'validity_date': str(qt.validity_date) if qt.validity_date else '-',
                'is_expired': is_expired,
                'total_packages': int(qt.total_packages or 0),
                'amount_total': self._clean_float(qt.amount_total or 0.0, 2),
                'currency': sym,
            }
            if st in ('draft', 'sent'):
                open_quotations.append(row)
            elif len(closed_quotations) < MAX_CLOSED_QUOTATIONS:
                closed_quotations.append(row)

        quotations_list = open_quotations + closed_quotations
        approved_totals_by_currency = {}
        for (sym, code), total in approved_totals_raw.items():
            label = f"{sym} ({code})" if (len(currency_symbols[sym]) > 1 and code and code != sym) else sym
            approved_totals_by_currency[label] = self._clean_float(total, 2)

        return len(all_quotations), {
            'counts': qt_counts,
            'unpriced_count': qt_unpriced_count,
            'expired_count': qt_expired_count,
            'approved_totals': approved_totals_by_currency,
            'total_count': len(all_quotations),
            'displayed_count': len(quotations_list),
            'closed_limit': MAX_CLOSED_QUOTATIONS,
            'items': quotations_list,
        }

    @api.model
    def _build_supply_orders_summary(self):
        all_supply_orders = self.env['spike.spikeorder'].search([('active', '=', True)], order='id desc')
        open_supply_orders = []
        total_supply_remaining = 0
        for so in all_supply_orders:
            rem = max(0, int(so.total_order_remaining or 0))
            req = int(so.total_order_unit or 0)
            rec = int(so.total_order_received or 0)
            if rem > 0:
                total_supply_remaining += rem
                pct = min(100, round((rec / req) * 100)) if req > 0 else 0
                open_supply_orders.append({
                    'id': so.id,
                    'name': so.name or f'PO #{so.id}',
                    'supplier': so.contact_id.name or 'غير محدد',
                    'required': req,
                    'received': rec,
                    'remaining': rem,
                    'progress_pct': pct,
                })
        return {
            'open_count': len(open_supply_orders),
            'total_remaining': total_supply_remaining,
            'items': open_supply_orders,
        }

    @api.model
    def _build_products_audit(self):
        all_products = self.env['spike.product'].search([('active', '=', True)], order='name asc, id asc')
        categories_count = self.env['spike.category'].search_count([('active', '=', True)])

        missing_dims = []
        missing_weights = []
        missing_oils = []
        negative_stock = []
        issue_product_ids = set()

        for p in all_products:
            has_issue = False
            if (p.carton_length or 0) <= 0 or (p.carton_width or 0) <= 0 or (p.carton_height or 0) <= 0:
                missing_dims.append({'id': p.id, 'sn': p.sn, 'name': p.name})
                has_issue = True
            if (p.package_weight or 0) <= 0:
                missing_weights.append({'id': p.id, 'sn': p.sn, 'name': p.name})
                has_issue = True
            if not p.oil_id:
                missing_oils.append({'id': p.id, 'sn': p.sn, 'name': p.name})
                has_issue = True
            if (p.stock or 0) < 0:
                negative_stock.append({'id': p.id, 'sn': p.sn, 'name': p.name, 'stock': p.stock})
                has_issue = True
            if has_issue:
                issue_product_ids.add(p.id)

        negative_stock.sort(key=lambda x: (x['stock'], x['name'] or ''))

        audit_dict = {
            'total_products': len(all_products),
            'total_categories': categories_count,
            'missing_dimensions': missing_dims[:MAX_AUDIT_PREVIEW],
            'missing_weights': missing_weights[:MAX_AUDIT_PREVIEW],
            'missing_oils': missing_oils[:MAX_AUDIT_PREVIEW],
            'negative_stock': negative_stock[:MAX_AUDIT_PREVIEW],
            'missing_dimensions_ids': [p['id'] for p in missing_dims],
            'missing_weights_ids': [p['id'] for p in missing_weights],
            'missing_oils_ids': [p['id'] for p in missing_oils],
            'negative_stock_ids': [p['id'] for p in negative_stock],
            'missing_dimensions_count': len(missing_dims),
            'missing_weights_count': len(missing_weights),
            'missing_oils_count': len(missing_oils),
            'negative_stock_count': len(negative_stock),
        }
        return len(all_products), categories_count, len(issue_product_ids), audit_dict

    @api.model
    def _build_recent_movements(self, today):
        today_receipts_cnt = self.env['spike.receipt'].search_count([('active', '=', True), ('date', '=', today)])
        today_outbounds_cnt = self.env['spike.outbound'].search_count([('active', '=', True), ('date', '=', today)])

        movements_raw = []
        for r in self._fetch_recent_dated_first('spike.receipt', MAX_RECEIPTS_FETCH, [('active', '=', True)]):
            qty_display = f"{self._format_oil_str(r.weight)} kg" if r.oil_id else str(int(round(r.amount or 0)))
            local_create = fields.Datetime.context_timestamp(self, r.create_date) if r.create_date else None
            movements_raw.append({
                'id': r.id,
                'type': 'in',
                'item_type': 'oil' if r.oil_id else 'consumable',
                'item_id': r.oil_id.id or r.consumable_id.id or False,
                'label': 'استلام وارد',
                'item': r.name or '-',
                'contact_name': r.contact_id.name or '-',
                'amount': qty_display,
                'date': str(r.date) if r.date else (local_create.strftime('%Y-%m-%d') if local_create else '-'),
                '_sort_dt': r.create_date.isoformat() if r.create_date else '',
            })

        for out in self._fetch_recent_dated_first('spike.outbound', MAX_OUTBOUNDS_FETCH, [('active', '=', True)]):
            qty_display = f"{self._format_oil_str(out.weight)} kg" if out.oil_id else str(int(round(out.amount or 0)))
            local_create = fields.Datetime.context_timestamp(self, out.create_date) if out.create_date else None
            movements_raw.append({
                'id': out.id,
                'type': 'out',
                'item_type': 'oil' if out.oil_id else 'consumable',
                'item_id': out.oil_id.id or out.consumable_id.id or False,
                'label': 'صرف مخزني',
                'item': out.name or '-',
                'contact_name': out.contact_id.name or '-',
                'amount': qty_display,
                'date': str(out.date) if out.date else (local_create.strftime('%Y-%m-%d') if local_create else '-'),
                '_sort_dt': out.create_date.isoformat() if out.create_date else '',
            })

        movements_raw.sort(
            key=lambda x: (x['date'] != '-', x['date'], x['_sort_dt'], x['id']),
            reverse=True,
        )
        movements = [{k: v for k, v in item.items() if k != '_sort_dt'} for item in movements_raw[:MAX_RECENT_MOVEMENTS]]
        return today_receipts_cnt, today_outbounds_cnt, movements

    @api.model
    def _build_alerts_summary(self, today):
        """جلب التنبيهات النشطة باستعلام فهرسة واحد مع فرز يمنع NULLS FIRST."""
        if 'spike.note.activity' not in self.env:
            return 0, 0, []

        NoteModel = self.env['spike.note.activity']
        active_note_domain = [('active', '=', True), ('state', 'not in', ('done', 'cancelled'))]
        rows = NoteModel.search_read(active_note_domain, ['id', 'priority', 'deadline'])
        if not rows:
            return 0, 0, []

        overdue_notes_count = 0
        normalized_rows = []
        for row in rows:
            raw_dl = row.get('deadline')
            dl_date = fields.Date.to_date(raw_dl) if raw_dl else False
            if dl_date and dl_date < today:
                overdue_notes_count += 1
            p_norm = self._normalize_priority(row.get('priority'), default='0') or '0'
            normalized_rows.append((row['id'], int(p_norm), bool(dl_date), str(dl_date) if dl_date else '9999-12-31'))

        normalized_rows.sort(key=lambda t: (-t[1], not t[2], t[3], -t[0]))
        top_ids = [t[0] for t in normalized_rows[:MAX_ACTIVE_ALERTS]]

        alerts_data = []
        for n in NoteModel.browse(top_ids):
            p_val = self._normalize_priority(n.priority, default='0') or '0'
            alerts_data.append({
                'id': n.id,
                'title': n.name or '-',
                'description': n.description or '',
                'type': n.type or 'alert',
                'type_label': NOTE_TYPE_LABELS.get(n.type or 'alert', 'تنبيه'),
                'priority': p_val,
                'priority_label': PRIORITY_LABELS.get(p_val, 'عادي'),
                'state': n.state or 'draft',
                'state_label': NOTE_STATE_LABELS.get(n.state or 'draft', 'مسودة'),
                'deadline': str(n.deadline) if n.deadline else '-',
                'is_overdue': bool(n.deadline and n.deadline < today),
                'user_name': n.user_id.name or '-',
            })

        return len(rows), overdue_notes_count, alerts_data

    @api.model
    def _build_screen_summary(self, stats):
        qt_alerts = []
        if stats['qt_unpriced_count']:
            qt_alerts.append(f"{stats['qt_unpriced_count']} مسودة بدون تسعير")
        if stats['qt_expired_count']:
            qt_alerts.append(f"{stats['qt_expired_count']} عرض منتهي الصلاحية")

        if stats['deficit_oils']:
            oil_alert_text = f"عجز في {stats['deficit_oils']} زيت"
            oil_status = 'danger'
        elif stats['zero_oils']:
            oil_alert_text = f"{stats['zero_oils']} زيت برصيد صفر"
            oil_status = 'warning'
        else:
            oil_alert_text = 'رصيد الزيوت آمن'
            oil_status = 'ok'

        if stats['audit_issues_count']:
            audit_alert_text = f"{stats['audit_issues_count']} منتج يحتاج مراجعة"
            audit_status = 'danger' if stats['negative_stock_count'] else 'warning'
        else:
            audit_alert_text = 'بيانات المنتجات مكتملة 100%'
            audit_status = 'ok'

        audit_secondary = (
            f"أبعاد {stats['missing_dims_count']} | وزن {stats['missing_weights_count']} | زيت {stats['missing_oils_count']}"
        )
        if stats['negative_stock_count']:
            audit_secondary += f" | سالب {stats['negative_stock_count']}"

        mfg_alert_text = f"إنتاج اليوم: {stats['today_produced_qty']} طرد"
        if stats['mismatch_cnt'] > 0:
            mfg_alert_text += f" • {stats['mismatch_cnt']} يحتاج مزامنة"

        return [
            {
                'key': 'orders',
                'model': 'spike.order',
                'title': 'أوردرات العملاء',
                'icon': 'fa-shopping-cart',
                'primary_metric': stats['open_orders'],
                'primary_label': 'طلب مفتوح',
                'secondary_metric': (
                    f"{self._clean_float(stats['total_open_cbm'], 1)} CBM | "
                    f"{self._clean_float(stats['total_open_weight_kg'] / 1000.0, 1)} طن"
                ),
                'alert_text': (
                    f"{stats['urgent_cutoffs']} شحن عاجل" if stats['urgent_cutoffs']
                    else (f"{stats['orders_missing_mfg']} بدون تصنيع" if stats['orders_missing_mfg'] else 'مواعيد الشحن مستقرة')
                ),
                'status': 'danger' if stats['urgent_cutoffs'] > 0 else ('warning' if stats['orders_missing_mfg'] > 0 else 'ok'),
            },
            {
                'key': 'manufacture',
                'model': 'spike.manufacture',
                'title': 'أوامر التصنيع',
                'icon': 'fa-industry',
                'primary_metric': stats['active_mfgs'],
                'primary_label': 'أمر نشط',
                'secondary_metric': (
                    f"جاهز {stats['ready_full']} | جزئي {stats['partial_ready']} | متوقف {stats['blocked_full']}"
                ),
                'alert_text': mfg_alert_text,
                'status': (
                    'danger' if stats['blocked_full'] > 0
                    else ('warning' if (stats['partial_ready'] > 0 or stats['mismatch_cnt'] > 0) else 'ok')
                ),
            },
            {
                'key': 'consumables',
                'model': 'spike.consumable',
                'title': 'المستهلكات والتعبئة',
                'icon': 'fa-cubes',
                'primary_metric': stats['total_consumables'],
                'primary_label': 'صنف نشط',
                'secondary_metric': f"عجز {stats['deficit_consumables']} | رصيد صفر {stats['zero_consumables']}",
                'alert_text': (
                    f"{stats['deficit_consumables']} صنف يحتاج توريد"
                    if stats['deficit_consumables'] else 'الأرصدة تغطي الطلبات'
                ),
                'status': (
                    'danger' if stats['deficit_consumables']
                    else ('warning' if stats['zero_consumables'] > 0 else 'ok')
                ),
            },
            {
                'key': 'oils',
                'model': 'spike.oil',
                'title': 'الزيوت الأساسية',
                'icon': 'fa-tint',
                'primary_metric': self._clean_float(stats['total_oil_stock_kg'], 1),
                'primary_label': 'كجم بالمخزن',
                'secondary_metric': (
                    f"متاح {self._clean_float(stats['total_oil_available_kg'], 1)} كجم ({stats['total_oils']} نوع)"
                ),
                'alert_text': oil_alert_text,
                'status': oil_status,
            },
            {
                'key': 'quotations',
                'model': 'spike.quotation',
                'title': 'عروض الأسعار',
                'icon': 'fa-file-text-o',
                'primary_metric': stats['total_quotations'],
                'primary_label': 'عرض سعر',
                'secondary_metric': (
                    f"معتمد {stats['qt_counts']['approved']} | مسودة {stats['qt_counts']['draft']} | مرسل {stats['qt_counts']['sent']}"
                ),
                'alert_text': ' • '.join(qt_alerts) if qt_alerts else 'جميع العروض مسعّرة وسارية',
                'status': (
                    'danger' if stats['qt_expired_count'] > 0
                    else ('warning' if stats['qt_unpriced_count'] > 0 else 'ok')
                ),
            },
            {
                'key': 'supply_orders',
                'model': 'spike.spikeorder',
                'title': 'طلبات التوريد',
                'icon': 'fa-truck',
                'primary_metric': stats['open_supply_orders'],
                'primary_label': 'طلب توريد مفتوح',
                'secondary_metric': f"متبقي للاستلام: {stats['supply_remaining']} وحدة",
                'alert_text': 'بانتظار الاستلام المخزني' if stats['open_supply_orders'] else 'لا توجد توريدات معلقة',
                'status': 'warning' if stats['open_supply_orders'] else 'ok',
            },
            {
                'key': 'warehouse',
                'model': 'spike.receipt',
                'title': 'الوارد والصادر',
                'icon': 'fa-exchange',
                'primary_metric': stats['today_receipts'] + stats['today_outbounds'],
                'primary_label': 'حركة اليوم',
                'secondary_metric': f"وارد اليوم {stats['today_receipts']} | صادر اليوم {stats['today_outbounds']}",
                'alert_text': f"آخر {stats['movements_count']} حركات مسجلة",
                'status': 'ok',
            },
            {
                'key': 'products_audit',
                'model': 'spike.product',
                'title': 'المنتجات والمقاسات',
                'icon': 'fa-barcode',
                'primary_metric': stats['total_products'],
                'primary_label': f"منتج ({stats['total_categories']} فئة)",
                'secondary_metric': audit_secondary,
                'alert_text': audit_alert_text,
                'status': audit_status,
            },
            {
                'key': 'alerts_contacts',
                'model': 'spike.note.activity',
                'title': 'التنبيهات والعملاء',
                'icon': 'fa-bell',
                'primary_metric': stats['total_active_alerts'],
                'primary_label': 'تنبيه/مهمة نشطة',
                'secondary_metric': f"جهات الاتصال: {stats['contacts_count']} | متأخر: {stats['overdue_notes']}",
                'alert_text': f"{stats['overdue_notes']} مهمة تجاوزت الموعد" if stats['overdue_notes'] else 'المتابعة منتظمة',
                'status': 'danger' if stats['overdue_notes'] > 0 else ('warning' if stats['total_active_alerts'] > 0 else 'ok'),
            },
        ]

    # =========================================================================
    # التجميع الرئيسي لبيانات لوحة القيادة
    # =========================================================================

    @api.model
    def get_dashboard_data(self, state_filter='all', search_query=''):
        """تجميع كافة مؤشرات وبيانات المراقبة والتحكم لجميع شاشات المصنع في استعلامات مجمّعة."""
        env = self.env
        today = fields.Date.context_today(self)
        s_filter = state_filter if isinstance(state_filter, str) and state_filter in VALID_MFG_FILTERS else 'all'
        q_lower = (search_query if isinstance(search_query, str) else '').strip().lower()

        # 1. الذاكرة التشغيلية (الوصول الآمن بدون تعطيل لوحة القيادة)
        memory = self._get_memory_safe()
        if memory and (not memory.compact_digest or memory.is_dirty) and not q_lower and s_filter == 'all':
            self._rebuild_memory_safe(memory)

        # 2. الطلبات والتصنيع (فرز الأولوية برمجياً لمنع NULLS FIRST)
        all_orders = env['spike.order'].search([('active', '=', True)], order='cutoff_date asc, id asc')
        open_orders = all_orders.filtered(lambda o: o.state != 'done')
        done_orders_count = len(all_orders) - len(open_orders)

        all_mfgs = env['spike.manufacture'].search([('active', '=', True)], order='sequence asc, id asc')
        mfgs_by_order = defaultdict(list)
        active_mfg_records = []
        done_mfgs_count = 0
        for m in all_mfgs:
            if m.order_id:
                mfgs_by_order[m.order_id.id].append(m)
            if m.state == 'done':
                done_mfgs_count += 1
            else:
                active_mfg_records.append(m)

        active_mfg_records.sort(
            key=lambda m: (
                -int(self._normalize_priority(m.priority, default='0') or '0'),
                m.sequence or 0,
                m.id,
            )
        )
        active_mfgs = env['spike.manufacture'].browse([m.id for m in active_mfg_records])

        # 3. احتياجات الخامات والزيوت دفعة واحدة
        (
            lines_by_mfg,
            needed_by_consumable,
            orders_by_consumable,
            needed_by_oil,
            orders_by_oil,
        ) = self._collect_material_needs(active_mfgs)

        # 4. بناء أقسام اللوحة
        (
            orders_data,
            urgent_cutoffs_count,
            total_open_packages,
            total_open_weight_kg,
            total_open_cbm,
            orders_missing_mfg_count,
        ) = self._build_orders_summary(open_orders, mfgs_by_order, today)

        (
            mfg_data,
            ready_full_cnt,
            partial_cnt,
            blocked_cnt,
            in_progress_mfg_cnt,
            mismatch_cnt,
        ) = self._build_manufactures_summary(active_mfgs, lines_by_mfg, s_filter, q_lower)

        daily_production = self._build_daily_production_summary(today)

        (
            total_consumables_count,
            consumables_categories,
            consumables_items,
            consumable_deficits,
            zero_consumables_count,
        ) = self._build_consumables_summary(needed_by_consumable, orders_by_consumable)

        (
            total_oils_count,
            oils_items,
            oil_deficits,
            total_oil_stock_kg,
            total_oil_available_kg,
            zero_oils_count,
        ) = self._build_oils_summary(needed_by_oil, orders_by_oil)

        total_quotations_count, quotations_monitor = self._build_quotations_summary(today)
        supply_orders_monitor = self._build_supply_orders_summary()
        total_products_count, categories_count, unique_audit_issues_count, products_audit = self._build_products_audit()
        today_receipts_cnt, today_outbounds_cnt, movements = self._build_recent_movements(today)
        contacts_count = env['spike.contact'].search_count([('active', '=', True)])
        total_active_alerts, overdue_notes_count, alerts_data = self._build_alerts_summary(today)

        last_sync_str = ''
        decision_log = []
        if memory:
            if memory.last_sync_date:
                local_dt = fields.Datetime.context_timestamp(self, memory.last_sync_date)
                last_sync_str = local_dt.strftime('%Y-%m-%d %H:%M')
            decision_log = [
                line.strip()
                for line in (memory.decision_log or '').splitlines()
                if line.strip()
            ][-MAX_DECISION_LOG:][::-1]

        screen_summary = self._build_screen_summary({
            'open_orders': len(open_orders),
            'total_open_cbm': total_open_cbm,
            'total_open_weight_kg': total_open_weight_kg,
            'urgent_cutoffs': urgent_cutoffs_count,
            'orders_missing_mfg': orders_missing_mfg_count,
            'active_mfgs': len(active_mfgs),
            'ready_full': ready_full_cnt,
            'partial_ready': partial_cnt,
            'blocked_full': blocked_cnt,
            'today_produced_qty': daily_production['today_total_qty'],
            'mismatch_cnt': mismatch_cnt,
            'total_consumables': total_consumables_count,
            'deficit_consumables': len(consumable_deficits),
            'zero_consumables': zero_consumables_count,
            'total_oils': total_oils_count,
            'deficit_oils': len(oil_deficits),
            'zero_oils': zero_oils_count,
            'total_oil_stock_kg': total_oil_stock_kg,
            'total_oil_available_kg': total_oil_available_kg,
            'total_quotations': total_quotations_count,
            'qt_counts': quotations_monitor['counts'],
            'qt_unpriced_count': quotations_monitor['unpriced_count'],
            'qt_expired_count': quotations_monitor['expired_count'],
            'open_supply_orders': supply_orders_monitor['open_count'],
            'supply_remaining': supply_orders_monitor['total_remaining'],
            'today_receipts': today_receipts_cnt,
            'today_outbounds': today_outbounds_cnt,
            'movements_count': len(movements),
            'total_products': total_products_count,
            'total_categories': categories_count,
            'audit_issues_count': unique_audit_issues_count,
            'missing_dims_count': products_audit['missing_dimensions_count'],
            'missing_weights_count': products_audit['missing_weights_count'],
            'missing_oils_count': products_audit['missing_oils_count'],
            'negative_stock_count': products_audit['negative_stock_count'],
            'total_active_alerts': total_active_alerts,
            'contacts_count': contacts_count,
            'overdue_notes': overdue_notes_count,
        })

        return {
            'last_sync': last_sync_str,
            'kpis': {
                'open_orders': len(open_orders),
                'done_orders': done_orders_count,
                'orders_missing_mfg': orders_missing_mfg_count,
                'total_packages': total_open_packages,
                'total_weight_ton': self._clean_float(total_open_weight_kg / 1000.0, 2),
                'total_cbm': self._clean_float(total_open_cbm, 2),
                'urgent_cutoffs': urgent_cutoffs_count,
                'active_mfgs': len(active_mfgs),
                'done_mfgs': done_mfgs_count,
                'in_progress_mfgs': in_progress_mfg_cnt,
                'ready_full': ready_full_cnt,
                'partial_ready': partial_cnt,
                'blocked_full': blocked_cnt,
                'state_mismatches': mismatch_cnt,
                'today_produced_qty': daily_production['today_total_qty'],
                'deficit_consumables': len(consumable_deficits),
                'zero_consumables': zero_consumables_count,
                'deficit_oils': len(oil_deficits),
                'total_oil_stock_kg': total_oil_stock_kg,
                'total_oil_available_kg': total_oil_available_kg,
                'quotations_draft': quotations_monitor['counts']['draft'],
                'quotations_sent': quotations_monitor['counts']['sent'],
                'quotations_approved': quotations_monitor['counts']['approved'],
                'quotations_unpriced': quotations_monitor['unpriced_count'],
                'open_supply_orders': supply_orders_monitor['open_count'],
                'supply_remaining_units': supply_orders_monitor['total_remaining'],
                'total_products': total_products_count,
                'total_categories': categories_count,
                'products_audit_issues': unique_audit_issues_count,
                'contacts_count': contacts_count,
                'active_alerts': total_active_alerts,
                'overdue_alerts': overdue_notes_count,
            },
            'screen_summary': screen_summary,
            'orders': orders_data,
            'manufactures': mfg_data,
            'daily_production': daily_production,
            'consumables_monitor': {
                'categories': consumables_categories,
                'items': consumables_items,
            },
            'consumable_deficits': consumable_deficits,
            'oils_monitor': {
                'total_stock_kg': total_oil_stock_kg,
                'total_available_kg': total_oil_available_kg,
                'zero_count': zero_oils_count,
                'deficit_count': len(oil_deficits),
                'items': oils_items,
            },
            'oil_deficits': oil_deficits,
            'quotations_monitor': quotations_monitor,
            'supply_orders_monitor': supply_orders_monitor,
            'products_audit': products_audit,
            'movements': movements,
            'alerts': alerts_data,
            'decision_log': decision_log,
        }

    # =========================================================================
    # 1. أوامر التحكم في شاشة التصنيع والإنتاج اليومي (Manufacture Controls)
    # =========================================================================

    @api.model
    def action_sync_all_states(self):
        """مزامنة تلقائية لحالات الجاهزية لجميع أوامر التصنيع عبر تحديث مجمّع."""
        Manufacture = self.env['spike.manufacture']
        active_mfgs = Manufacture.search([
            ('active', '=', True),
            ('state', 'not in', ('done', 'in_progress')),
        ])
        ids_by_state = defaultdict(list)
        for m in active_mfgs:
            expected = self._compute_expected_mfg_state(m)
            if m.state != expected:
                ids_by_state[expected].append(m.id)

        updated = 0
        for target_state, m_ids in ids_by_state.items():
            Manufacture.browse(m_ids).write({'state': target_state})
            updated += len(m_ids)

        if updated > 0:
            self._log_decision(
                f"مزامنة تلقائية لحالات الجاهزية من لوحة التحكم ({updated} أمر تصنيع).",
                rebuild_index=True,
            )
        else:
            self._rebuild_memory_safe()
        return {'updated': updated}

    @api.model
    def action_set_mfg_priority(self, mfg_id, priority):
        """تحديث نجوم الأولوية لأمر تصنيع وإعادة توزيع المخزون المشترك فوراً."""
        p_str = self._normalize_priority(priority, default=None)
        if p_str is None:
            raise UserError(_('قيمة الأولوية غير صالحة.'))
        clean_id = self._safe_int(mfg_id, 'رقم أمر التصنيع', positive=True)
        mfg = self.env['spike.manufacture'].browse(clean_id).exists()
        if not mfg or not mfg.active:
            raise UserError(_('أمر التصنيع غير موجود أو مؤرشف.'))
        if mfg.state == 'done':
            raise UserError(_('لا يمكن تغيير أولوية أمر تصنيع مكتمل.'))
        if (self._normalize_priority(mfg.priority, default='0') or '0') == p_str:
            return {'success': True, 'noop': True}

        mfg.write({'priority': p_str})
        prod_name = mfg.product_id.name or '-'
        self._log_decision(
            f"تغيير أولوية #{mfg.id} ({prod_name}) إلى مستوى ({PRIORITY_LABELS[p_str]}) من لوحة التحكم.",
            rebuild_index=True,
        )
        return {'success': True}

    @api.model
    def action_set_mfg_state(self, mfg_id, new_state):
        """تغيير حالة أمر تصنيع مباشرة من لوحة التحكم."""
        state_actions = {
            'draft': lambda rec: rec.draft(),
            'nready': lambda rec: rec.nready(),
            'pready': lambda rec: rec.pready(),
            'ready': lambda rec: rec.ready(),
            'in_progress': lambda rec: rec.in_progress(),
            'done': lambda rec: rec.done(),
        }
        if not isinstance(new_state, str) or new_state not in state_actions:
            raise UserError(_('حالة أمر التصنيع غير صالحة.'))
        clean_id = self._safe_int(mfg_id, 'رقم أمر التصنيع', positive=True)
        mfg = self.env['spike.manufacture'].browse(clean_id).exists()
        if not mfg or not mfg.active:
            raise UserError(_('أمر التصنيع غير موجود أو مؤرشف.'))
        if mfg.state == new_state:
            return {'success': True, 'noop': True}

        state_actions[new_state](mfg)
        prod_name = mfg.product_id.name or '-'
        self._log_decision(
            f"تحويل حالة أمر التصنيع #{mfg.id} ({prod_name}) إلى [{STATE_LABELS[new_state]}].",
            rebuild_index=True,
        )
        return {'success': True}

    @api.model
    def action_quick_log_production(self, mfg_id, quantity):
        """تسجيل إنتاج يومي فوري من لوحة التحكم."""
        clean_id = self._safe_int(mfg_id, 'رقم أمر التصنيع', positive=True)
        qty = self._safe_int(quantity, 'الكمية المنتجة', positive=True)
        mfg = self.env['spike.manufacture'].browse(clean_id).exists()
        if not mfg or not mfg.active:
            raise UserError(_('أمر التصنيع غير موجود أو مؤرشف.'))
        if mfg.state == 'done':
            raise UserError(_('لا يمكن تسجيل إنتاج يومي لأمر تصنيع مكتمل بالفعل.'))

        self.env['spike.manufacture.production'].create({
            'manufacture_id': mfg.id,
            'date': fields.Date.context_today(self),
            'quantity': qty,
        })
        if mfg.state in ('draft', 'nready', 'ready', 'pready'):
            mfg.write({'state': 'in_progress'})

        prod_name = mfg.product_id.name or '-'
        self._log_decision(
            f"تسجيل إنتاج يومي ({qty}) لأمر #{mfg.id} ({prod_name}) من لوحة التحكم.",
            rebuild_index=True,
        )
        return {'success': True}

    @api.model
    def action_auto_prioritize_cutoffs(self):
        """إعادة ترتيب أولويات جميع أوامر التصنيع تلقائياً حسب قرب موعد الشحن عبر تحديث مجمّع."""
        Manufacture = self.env['spike.manufacture']
        today = fields.Date.context_today(self)
        active_mfgs = Manufacture.search([
            ('active', '=', True),
            ('state', '!=', 'done'),
        ])
        ids_by_priority = defaultdict(list)
        for m in active_mfgs:
            c_date = m.order_id.cutoff_date
            if not c_date:
                new_p = '0'
            else:
                diff = (c_date - today).days
                if diff <= CUTOFF_CRITICAL_DAYS:
                    new_p = '3'
                elif diff <= CUTOFF_HIGH_DAYS:
                    new_p = '2'
                elif diff <= CUTOFF_MEDIUM_DAYS:
                    new_p = '1'
                else:
                    new_p = '0'
            cur_p = self._normalize_priority(m.priority, default='0') or '0'
            if cur_p != new_p:
                ids_by_priority[new_p].append(m.id)

        changed = 0
        for p_level, m_ids in ids_by_priority.items():
            Manufacture.browse(m_ids).write({'priority': p_level})
            changed += len(m_ids)

        if changed > 0:
            self._log_decision(
                f"إعادة جدولة الأولويات تلقائياً حسب موعد الشحن ({changed} أمر).",
                rebuild_index=True,
            )
        else:
            self._rebuild_memory_safe()
        return {'updated': changed}

    # =========================================================================
    # 2. أوامر التحكم في شاشة الأوردرات وعروض الأسعار (Order & Quotation Controls)
    # =========================================================================

    @api.model
    def action_set_order_state(self, order_id, new_state):
        """تغيير حالة طلب العميل (draft / in_progress / done) مباشرة."""
        state_actions = {
            'draft': lambda rec: rec.draft(),
            'in_progress': lambda rec: rec.in_progress(),
            'done': lambda rec: rec.done(),
        }
        if not isinstance(new_state, str) or new_state not in state_actions:
            raise UserError(_('حالة الطلب غير صالحة.'))
        clean_id = self._safe_int(order_id, 'رقم الطلب', positive=True)
        order = self.env['spike.order'].browse(clean_id).exists()
        if not order or not order.active:
            raise UserError(_('الطلب غير موجود أو مؤرشف.'))
        if order.state == new_state:
            return {'success': True, 'noop': True}

        state_actions[new_state](order)
        order_name = order.name or f'#{order.id}'
        self._log_decision(
            f"تحديث حالة الطلب [{order_name}] إلى [{ORDER_STATE_LABELS[new_state]}].",
            rebuild_index=True,
        )
        return {'success': True}

    @api.model
    def action_generate_missing_manufactures(self, order_id=False):
        """توليد أوامر التصنيع الناقصة لطلب محدد أو لجميع الطلبات المفتوحة دفعة واحدة (بدون N+1)."""
        domain = [('active', '=', True), ('state', '!=', 'done')]
        if order_id:
            clean_order_id = self._safe_int(order_id, 'رقم الطلب', positive=True)
            domain.append(('id', '=', clean_order_id))
        orders = self.env['spike.order'].search(domain)
        if not orders:
            return {'created': 0}

        all_lines = orders.mapped('order_line_ids')
        if not all_lines:
            return {'created': 0}

        existing_rows = self.env['spike.manufacture'].search_read(
            [('active', '=', True), ('order_line_id', 'in', all_lines.ids)],
            ['order_line_id'],
            load=False,
        )
        existing_line_ids = {
            self._extract_m2o_id(row.get('order_line_id'))
            for row in existing_rows
            if row.get('order_line_id')
        }

        vals_list = [
            {
                'order_line_id': line.id,
                'sequence': line.sequence,
            }
            for line in all_lines
            if line.id not in existing_line_ids
        ]

        if vals_list:
            self.env['spike.manufacture'].create(vals_list)
            self._log_decision(
                f"توليد ({len(vals_list)}) أمر تصنيع تلقائياً من لوحة التحكم.",
                rebuild_index=True,
            )
        return {'created': len(vals_list)}

    @api.model
    def action_set_quotation_state(self, quotation_id, action_name):
        """تغيير حالة عرض السعر (sent / approved / cancelled / draft) مباشرة."""
        action_map = {
            'sent': lambda rec: rec.action_mark_sent(),
            'approved': lambda rec: rec.action_approve(),
            'cancelled': lambda rec: rec.action_cancel(),
            'draft': lambda rec: rec.action_reset_draft(),
        }
        if not isinstance(action_name, str) or action_name not in action_map:
            raise UserError(_('إجراء عرض السعر غير صالح.'))
        clean_id = self._safe_int(quotation_id, 'رقم عرض السعر', positive=True)
        qt = self.env['spike.quotation'].browse(clean_id).exists()
        if not qt or not qt.active:
            raise UserError(_('عرض السعر غير موجود أو مؤرشف.'))
        if qt.state == action_name:
            return {'success': True, 'noop': True}

        action_map[action_name](qt)
        qt_name = qt.name or f'#{qt.id}'
        self._log_decision(
            f"تحديث حالة عرض السعر [{qt_name}] إلى [{QUOTATION_STATE_LABELS[action_name]}].",
            rebuild_index=False,
        )
        return {'success': True}

    @api.model
    def action_sync_missing_quotations(self):
        """إنشاء عروض أسعار تلقائياً لأي أوردرات غير مرتبطة بعرض سعر (مع احتساب المؤرشفة)."""
        Quotation = self.env['spike.quotation'].sudo().with_context(active_test=False)
        existing_rows = Quotation.search_read(
            [('order_id', '!=', False)],
            ['order_id'],
            load=False,
        )
        existing_order_ids = list({
            self._extract_m2o_id(row.get('order_id'))
            for row in existing_rows
            if row.get('order_id')
        })

        domain = [('active', '=', True)]
        if existing_order_ids:
            domain.append(('id', 'not in', existing_order_ids))
        missing_orders = self.env['spike.order'].search(domain)
        if not missing_orders:
            return {'created': 0}

        missing_orders._ensure_quotation_synced()
        created = Quotation.search_count([('order_id', 'in', missing_orders.ids)])
        if created > 0:
            self._log_decision(
                f"مزامنة وإنشاء ({created}) عرض سعر للأوردرات غير المسعّرة من لوحة التحكم.",
                rebuild_index=False,
            )
        return {'created': created}

    # =========================================================================
    # 3. أوامر التحكم في المخازن والوارد والصادر والتنبيهات (Warehouse & Alerts)
    # =========================================================================

    @api.model
    def action_quick_stock_movement(self, movement_type, item_type, item_id, qty_or_weight, contact_id=False, notes=''):
        """تسجيل حركة وارد (in) أو صادر (out) فورية لمستهلك أو زيت من لوحة التحكم."""
        if not isinstance(movement_type, str) or movement_type not in ('in', 'out'):
            raise UserError(_('نوع الحركة يجب أن يكون وارد (in) أو صادر (out).'))
        if not isinstance(item_type, str) or item_type not in ('consumable', 'oil'):
            raise UserError(_('نوع الصنف يجب أن يكون مستهلك (consumable) أو زيت (oil).'))

        clean_item_id = self._safe_int(item_id, 'رقم الصنف', positive=True)
        clean_notes = (notes if isinstance(notes, str) else '').strip() or _('مسجل من غرفة القيادة الذكية')

        vals = {
            'date': fields.Date.context_today(self),
            'notes': clean_notes,
        }
        if contact_id:
            clean_contact_id = self._safe_int(contact_id, 'جهة الاتصال', positive=True)
            contact = self.env['spike.contact'].browse(clean_contact_id).exists()
            if not contact:
                raise UserError(_('جهة الاتصال غير موجودة.'))
            vals['contact_id'] = contact.id

        if item_type == 'consumable':
            qty = self._safe_int(qty_or_weight, 'الكمية', positive=True)
            item = self.env['spike.consumable'].browse(clean_item_id).exists()
            if not item or not item.active:
                raise UserError(_('المستهلك غير موجود أو مؤرشف.'))
            vals['consumable_id'] = item.id
            vals['amount'] = qty
            vals['weight'] = 0.0
            display_qty = f"{qty} وحدة"
        else:
            weight = self._safe_float(qty_or_weight, 'الوزن', positive=True)
            item = self.env['spike.oil'].browse(clean_item_id).exists()
            if not item or not item.active:
                raise UserError(_('الزيت غير موجود أو مؤرشف.'))
            vals['oil_id'] = item.id
            vals['weight'] = weight
            vals['amount'] = 0
            display_qty = f"{self._format_oil_str(weight)} كجم"

        target_model = 'spike.receipt' if movement_type == 'in' else 'spike.outbound'
        rec = self.env[target_model].create(vals)

        dir_label = 'استلام وارد' if movement_type == 'in' else 'صرف مخزني'
        item_name = item.name or f'#{item.id}'
        self._log_decision(
            f"تسجيل {dir_label} ({display_qty}) للصنف [{item_name}] من لوحة التحكم.",
            rebuild_index=True,
        )
        return {'success': True, 'id': rec.id}

    @api.model
    def action_create_procurement_alert(self):
        """إنشاء تنبيه مشتريات عاجل بجميع الإكسسوارات والزيوت التي بها عجز مع منع التكرار."""
        if 'spike.note.activity' not in self.env:
            raise UserError(_('نموذج الملاحظات غير متاح.'))

        active_mfgs = self.env['spike.manufacture'].search([
            ('active', '=', True),
            ('state', '!=', 'done'),
        ])
        (
            _lines_by_mfg,
            needed_by_consumable,
            orders_by_consumable,
            needed_by_oil,
            orders_by_oil,
        ) = self._collect_material_needs(active_mfgs)

        _, _, _, c_defs, _ = self._build_consumables_summary(needed_by_consumable, orders_by_consumable)
        _, _, o_defs, _, _, _ = self._build_oils_summary(needed_by_oil, orders_by_oil)

        if not c_defs and not o_defs:
            return {'created': False, 'message': 'لا يوجد أي عجز حالياً في المخزون.'}

        lines = ["قائمة النواقص الحرجة المطلوب توريدها فوراً:"]
        if c_defs:
            lines.append("\n--- الإكسسوارات ومواد التعبئة ---")
            for d in c_defs:
                ord_part = f" — الأوامر: {d['orders_summary']}" if d.get('orders_summary') else ''
                lines.append(
                    f"• {d['name']} ({d['ctype_label']}): العجز {d['shortage_qty']} "
                    f"(بالمخزن {d['stock']} / مطلوب {d['needed']}){ord_part}"
                )
        if o_defs:
            lines.append("\n--- الزيوت الأساسية ---")
            for o in o_defs:
                ord_part = f" — الأوامر: {o['orders_summary']}" if o.get('orders_summary') else ''
                lines.append(
                    f"• {o['name']}: العجز {self._format_oil_str(o['shortage_qty'])} kg "
                    f"(بالمخزن {self._format_oil_str(o['stock_kg'])} / مطلوب {self._format_oil_str(o['needed_kg'])}){ord_part}"
                )

        title = f"[طلب توريد عاجل] نواقص المخزون ({len(c_defs)} إكسسوار، {len(o_defs)} زيت)"
        description = '\n'.join(lines)

        NoteModel = self.env['spike.note.activity']
        existing = NoteModel.search([
            ('active', '=', True),
            ('state', 'not in', ('done', 'cancelled')),
            ('type', '=', 'alert'),
            ('name', '=', title),
            ('description', '=', description),
        ], limit=1)
        if existing:
            return {
                'created': False,
                'duplicate': True,
                'id': existing.id,
                'message': 'يوجد تنبيه توريد عاجل مطابق ومفتوح بالفعل.',
            }

        note = NoteModel.create({
            'name': title,
            'description': description,
            'type': 'alert',
            'priority': '3',
            'user_id': self.env.user.id,
        })
        self._log_decision(
            f"إصدار تنبيه توريد عاجل من لوحة التحكم ({len(c_defs) + len(o_defs)} صنف).",
            rebuild_index=False,
        )
        return {'created': True, 'id': note.id}

    @api.model
    def action_update_note_state(self, note_id, new_state):
        """تحديث حالة تنبيه أو نشاط أو ملاحظة (draft / in_progress / done / cancelled)."""
        if 'spike.note.activity' not in self.env:
            raise UserError(_('نموذج الملاحظات غير متاح.'))
        if not isinstance(new_state, str) or new_state not in NOTE_STATE_LABELS:
            raise UserError(_('الحالة غير صالحة.'))
        clean_id = self._safe_int(note_id, 'رقم التنبيه', positive=True)
        note = self.env['spike.note.activity'].browse(clean_id).exists()
        if not note or not note.active:
            raise UserError(_('السجل غير موجود أو مؤرشف.'))
        if note.state == new_state:
            return {'success': True, 'noop': True}

        note.write({'state': new_state})
        return {'success': True}

    @api.model
    def action_create_note_activity(self, title, description='', item_type='alert', priority='2', deadline=False):
        """إنشاء تنبيه أو نشاط أو ملاحظة جديدة مباشرة من لوحة التحكم."""
        if 'spike.note.activity' not in self.env:
            raise UserError(_('نموذج الملاحظات غير متاح.'))
        clean_title = (title if isinstance(title, str) else '').strip()
        if not clean_title:
            raise UserError(_('يرجى إدخال عنوان للتنبيه أو النشاط.'))

        safe_type = item_type if (isinstance(item_type, str) and item_type in NOTE_TYPE_LABELS) else 'alert'
        p_str = self._normalize_priority(priority, default=None) or '2'

        vals = {
            'name': clean_title,
            'description': (description if isinstance(description, str) else '').strip(),
            'type': safe_type,
            'priority': p_str,
            'user_id': self.env.user.id,
        }
        if deadline:
            if not isinstance(deadline, str):
                raise UserError(_('صيغة تاريخ الاستحقاق غير صالحة.'))
            clean_deadline = deadline.strip()
            if clean_deadline:
                try:
                    parsed_deadline = fields.Date.to_date(clean_deadline)
                except (TypeError, ValueError, AttributeError):
                    raise UserError(_('صيغة تاريخ الاستحقاق غير صالحة.'))
                if not parsed_deadline:
                    raise UserError(_('صيغة تاريخ الاستحقاق غير صالحة.'))
                vals['deadline'] = parsed_deadline

        note = self.env['spike.note.activity'].create(vals)
        return {'success': True, 'id': note.id}

    # =========================================================================
    # 4. التنقل السريع بين الشاشات والمساعد الذكي (Navigation & AI)
    # =========================================================================

    @api.model
    def action_open_screen(self, model_name, res_id=False, domain=False, name=False):
        """فتح أي شاشة أو سجل محدد في النظام مباشرة (يستخدم list لإصدار Odoo 18+؛ غيّرها إلى tree لـ Odoo 17 أو أقدم)."""
        if not isinstance(model_name, str) or model_name not in ALLOWED_OPEN_MODELS:
            raise UserError(_('الشاشة المطلوبة غير مسموح بفتحها.'))

        action = {
            'type': 'ir.actions.act_window',
            'name': (name.strip() if isinstance(name, str) and name.strip() else ALLOWED_OPEN_MODELS[model_name]),
            'res_model': model_name,
            'target': 'current',
        }
        if res_id:
            action['view_mode'] = 'form'
            action['res_id'] = self._safe_int(res_id, 'رقم السجل', positive=True)
        else:
            action['view_mode'] = 'list,form'
            if domain:
                action['domain'] = self._validate_domain(domain)
        return action

    @api.model
    def action_ask_dashboard_ai(self, prompt_text):
        """تشغيل المساعد الذكي من شريط الأوامر مع تحديد طول النص وتطهير HTML لمنع XSS."""
        if 'spike.ai.assistant' not in self.env or 'spike.ai.memory' not in self.env:
            raise UserError(_('وحدة المساعد الذكي غير متاحة حالياً.'))

        clean_prompt = (prompt_text if isinstance(prompt_text, str) else '').strip()
        if not clean_prompt:
            clean_prompt = 'حلل الوضع التشغيلي الحالي وأهم الأولويات.'
        if len(clean_prompt) > MAX_AI_PROMPT_LENGTH:
            raise UserError(_('نص الأمر طويل جداً (الحد الأقصى %s حرف).') % MAX_AI_PROMPT_LENGTH)

        try:
            wizard = self.env['spike.ai.assistant'].create({
                'prompt': clean_prompt,
            })
            memory = self.env['spike.ai.memory']._get_main_memory()
            html_res = wizard._call_gemini_with_memory(memory, allow_tools=True)
        except UserError:
            raise
        except Exception:
            _logger.exception("خطأ أثناء تنفيذ أمر المساعد الذكي من لوحة القيادة.")
            raise UserError(_('تعذر الحصول على رد من المساعد الذكي حالياً، يرجى المحاولة مرة أخرى.'))

        sanitized_html = html_sanitize(
            str(html_res or ''),
            sanitize_tags=True,
            sanitize_attributes=True,
            sanitize_style=True,
            strip_classes=False,
            strip_comments=True,
        )
        return str(sanitized_html or '').strip()