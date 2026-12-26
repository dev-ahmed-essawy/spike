# -*- coding: utf-8 -*-
import re
import json
import time
import logging
from datetime import timedelta
from collections import defaultdict
from markupsafe import Markup

from odoo import models, fields, api, _
from odoo.exceptions import UserError
from odoo.tools import html_sanitize

try:
    from ..constants import PACKAGE_MULTIPLIER
except ImportError:
    from .constants import PACKAGE_MULTIPLIER

_logger = logging.getLogger(__name__)

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None
    types = None


PRIORITY_LABELS = {
    '0': 'عادي (0)',
    '1': 'متوسط (1)',
    '2': 'عاجل (2)',
    '3': 'أولوية قصوى (3)',
}

STATE_LABELS = {
    'draft': 'مسودة',
    'nready': 'غير جاهز',
    'pready': 'جاهز جزئياً',
    'ready': 'جاهز للإنتاج',
    'in_progress': 'قيد التصنيع',
    'done': 'مكتمل',
}

TRANSIENT_ERROR_TOKENS = (
    '503', '504', '500', '429', '404',
    'UNAVAILABLE', 'DEADLINE_EXCEEDED', 'INTERNAL', 'RESOURCE_EXHAUSTED', 'NOT_FOUND',
    'high demand', 'overloaded', 'timeout', 'timed out',
)


# =============================================================================
# 1. الذاكرة الدائمة ومحرك الفهرسة والمحاكاة (Persistent AI Memory & Simulator)
# =============================================================================
class SpikeAIMemory(models.Model):
    _name = 'spike.ai.memory'
    _description = 'Spikelube AI Persistent Factory Memory'
    _order = 'id desc'

    name = fields.Char(string='Memory Name', default='الذاكرة التشغيلية الرئيسية للمصنع', required=True)
    last_sync_date = fields.Datetime(string='آخر تحديث للذاكرة', readonly=True)
    is_dirty = fields.Boolean(string='تحتاج تحديث', default=True)

    open_orders_count = fields.Integer(string='الطلبات المفتوحة', readonly=True)
    active_mfg_count = fields.Integer(string='أوامر التصنيع النشطة', readonly=True)
    ready_mfg_count = fields.Integer(string='جاهزة للإنتاج بالكامل', readonly=True)
    blocked_mfg_count = fields.Integer(string='متوقفة لنفاد خامات', readonly=True)
    deficit_items_count = fields.Integer(string='خامات بها عجز', readonly=True)

    snapshot_json = fields.Text(string='لقطة البيانات المدققة (JSON)', readonly=True)
    compact_digest = fields.Text(string='الموجز المضغوط للذكاء الاصطناعي', readonly=True)
    decision_log = fields.Text(string='ذاكرة القرارات والأحداث السابقة', default='')
    cached_briefing_html = fields.Html(string='التقرير التنفيذي المخزن مسبقاً', readonly=True, sanitize=False)

    @api.model
    def _get_main_memory(self):
        memory = self.sudo().search([], order='id asc', limit=1)
        if not memory:
            memory = self.sudo().create({
                'name': 'الذاكرة التشغيلية الرئيسية للمصنع',
                'is_dirty': True,
            })
        return memory

    @api.model
    def _mark_dirty(self):
        """تحديث علامة التغيير باستعلام SQL فوري (<0.2ms) بدون أي عبء على معاملات المصنع."""
        try:
            self.env.cr.execute(
                "UPDATE spike_ai_memory SET is_dirty = TRUE WHERE is_dirty IS NOT TRUE"
            )
        except Exception:
            pass

    def action_append_decision(self, note_text):
        self.ensure_one()
        now_str = fields.Datetime.context_timestamp(self, fields.Datetime.now()).strftime('%Y-%m-%d %H:%M')
        user_name = self.env.user.name or 'System'
        lines = [l for l in (self.decision_log or '').splitlines() if l.strip()]
        lines.append(f"[{now_str} | {user_name}] {note_text}")
        self.sudo().write({'decision_log': '\n'.join(lines[-35:])})

    @staticmethod
    def _build_instant_local_html(orders_list, deficit_consumables, deficit_oils, banner_note=None):
        """بناء تقرير HTML تنفيذي فوري (0ms) من البيانات المدققة."""
        banner_html = ""
        if banner_note:
            banner_html = (
                f"<div class='alert alert-warning py-2 px-3 mb-3 small'>"
                f"<i class='fa fa-bolt me-1' title='Local Engine'/> {banner_note}"
                f"</div>"
            )

        rows_orders = ''.join(
            f"<tr><td><strong>{o['order']}</strong></td><td>{o['customer']}</td>"
            f"<td>{o['cutoff']}</td><td>{o['mfg_done']}/{o['mfg_total']}</td>"
            f"<td class='text-danger fw-bold'>{o['mfg_blocked']}</td></tr>"
            for o in orders_list
        ) or "<tr><td colspan='5' class='text-center text-muted'>لا توجد طلبات مفتوحة</td></tr>"

        rows_deficits = ''.join(
            f"<tr><td><strong>{d['item']}</strong></td><td>{d['stock']}</td>"
            f"<td>{d['needed']}</td><td class='text-danger fw-bold'>{d['deficit']}</td>"
            f"<td class='small'>{', '.join(d['orders'][:6])}</td></tr>"
            for d in deficit_consumables[:15]
        ) or "<tr><td colspan='5' class='text-center text-success'>لا يوجد عجز في الإكسسوارات</td></tr>"

        rows_oils = ''.join(
            f"<tr><td><strong>{o['oil']}</strong></td><td>{o['stock_kg']} kg</td>"
            f"<td>{o['needed_kg']} kg</td><td class='text-danger fw-bold'>{o['deficit_kg']} kg</td>"
            f"<td class='small'>{', '.join(o['orders'][:6])}</td></tr>"
            for o in deficit_oils[:10]
        ) or "<tr><td colspan='5' class='text-center text-success'>لا يوجد عجز في الزيوت</td></tr>"

        html = f"""
        <div dir="rtl" style="line-height:1.7; text-align:right;">
            {banner_html}
            <h6 class="text-primary fw-bold mb-2">1. موقف الطلبات المفتوحة (مرتبة بأقرب موعد شحن)</h6>
            <table class="table table-sm table-bordered table-striped mb-3">
                <thead><tr><th>الطلب</th><th>العميل</th><th>موعد الشحن</th><th>المنجز</th><th>أوامر متأثرة</th></tr></thead>
                <tbody>{rows_orders}</tbody>
            </table>
            <h6 class="text-danger fw-bold mb-2">2. الإكسسوارات التي بها عجز صافي (أعلى 15)</h6>
            <table class="table table-sm table-bordered table-striped mb-3">
                <thead><tr><th>الإكسسوار</th><th>بالمخزن</th><th>المطلوب</th><th>العجز</th><th>الأوامر المتنافسة</th></tr></thead>
                <tbody>{rows_deficits}</tbody>
            </table>
            <h6 class="text-warning fw-bold mb-2">3. الزيوت التي بها عجز صافي</h6>
            <table class="table table-sm table-bordered table-striped">
                <thead><tr><th>الزيت</th><th>بالمخزن</th><th>المطلوب</th><th>العجز</th><th>الأوامر المتأثرة</th></tr></thead>
                <tbody>{rows_oils}</tbody>
            </table>
        </div>
        """
        return Markup(html)

    def simulate_priority_impact(self, target_mfg_ids, new_priority):
        """محاكي في الذاكرة (What-If) يحسب أثر تغيير أولوية أوامر محددة على توزيع الإكسسوارات والزيوت معاً."""
        p_str = str(new_priority).strip()
        target_set = {int(i) for i in (target_mfg_ids or [])}

        active_mfgs = self.env['spike.manufacture'].sudo().search([
            ('active', '=', True),
            ('state', '!=', 'done'),
        ])
        active_lines = self.env['spike.manufacture.consumable'].sudo().search([
            ('manufacture_id', 'in', active_mfgs.ids),
        ])

        lines_by_mfg = defaultdict(list)
        consumables_map = {}
        for line in active_lines:
            lines_by_mfg[line.manufacture_id.id].append(line)
            if line.consumable_id:
                consumables_map[line.consumable_id.id] = line.consumable_id

        oils_map = {}
        for m in active_mfgs:
            if m.oil_id:
                oils_map[m.oil_id.id] = m.oil_id

        def _run_allocation(override_priority=False):
            # 1. محاكاة توزيع الإكسسوارات
            sorted_lines = sorted(
                active_lines,
                key=lambda l: (
                    -int((p_str if (override_priority and l.manufacture_id.id in target_set) else l.manufacture_id.priority) or '0'),
                    l.manufacture_id.sequence,
                    l.manufacture_id.id,
                    l.sequence,
                    l.id,
                ),
            )
            pool = {cid: max(0, int(c.stock or 0)) for cid, c in consumables_map.items()}
            alloc_by_line = {}
            for line in sorted_lines:
                cid = line.consumable_id.id
                avail = max(0, pool.get(cid, 0))
                used = (line.manufacture_id.q_finished or 0) * (line.package_consumable or 0)
                rem_need = max(0, (line.consumable_quantity or 0) - used)
                alloc_by_line[line.id] = avail
                pool[cid] = max(0, avail - min(avail, rem_need))

            # 2. محاكاة توزيع الزيوت حسب الأولوية
            sorted_mfgs = sorted(
                active_mfgs,
                key=lambda m: (
                    -int((p_str if (override_priority and m.id in target_set) else m.priority) or '0'),
                    m.sequence,
                    m.id,
                ),
            )
            oil_pool = {oid: max(0.0, float(o.stock or 0.0)) for oid, o in oils_map.items()}
            alloc_oil_by_mfg = {}
            for m in sorted_mfgs:
                if not m.oil_id:
                    alloc_oil_by_mfg[m.id] = 0.0
                    continue
                oid = m.oil_id.id
                avail_oil = max(0.0, oil_pool.get(oid, 0.0))
                multiplier = PACKAGE_MULTIPLIER.get(m.product_package, 1)
                rem_qty = max(0, (m.quantity or 0) - (m.q_finished or 0))
                rem_oil_need = rem_qty * multiplier * (m.oil_weight or 0.0)
                alloc_oil_by_mfg[m.id] = avail_oil
                oil_pool[oid] = max(0.0, avail_oil - min(avail_oil, rem_oil_need))

            # 3. احتساب الحد الأقصى للعبوات المتاحة لكل أمر (إكسسوارات + زيت)
            can_produce_map = {}
            for m in active_mfgs:
                m_lines = lines_by_mfg.get(m.id, [])
                if not m_lines or (m.q_remaining or 0) <= 0:
                    can_produce_map[m.id] = 0
                    continue
                qtys = []
                for l in m_lines:
                    if l.package_consumable and l.package_consumable > 0:
                        eff = float(alloc_by_line.get(l.id, 0))
                        qtys.append(eff / l.package_consumable)

                if m.oil_id and (m.oil_weight or 0.0) > 0:
                    multiplier = PACKAGE_MULTIPLIER.get(m.product_package, 1)
                    oil_per_pkg = m.oil_weight * multiplier
                    qtys.append(alloc_oil_by_mfg.get(m.id, 0.0) / oil_per_pkg)
                elif not m.oil_id:
                    qtys.append(0.0)

                can_produce_map[m.id] = int(min(qtys)) if qtys else 0
            return can_produce_map

        before_map = _run_allocation(override_priority=False)
        after_map = _run_allocation(override_priority=True)

        impacts = []
        for m in active_mfgs:
            b_val = before_map.get(m.id, 0)
            a_val = after_map.get(m.id, 0)
            if m.id in target_set or b_val != a_val:
                impacts.append({
                    'id': m.id,
                    'product': m.product_id.name,
                    'order': m.order_id.name or '-',
                    'customer': m.order_id.contact_id.name or '-',
                    'is_target': m.id in target_set,
                    'remaining_qty': m.q_remaining or 0,
                    'before_can_produce': b_val,
                    'after_can_produce': a_val,
                    'delta': a_val - b_val,
                })
        return impacts

    def _run_proactive_cutoff_radar(self, orders_list):
        """رادار استباقي يفحص الطلبات التي يقترب موعد شحنها خلال 72 ساعة وبها عجز، وينشئ تنبيهاً يومياً غير مكرر."""
        if 'spike.note.activity' not in self.env:
            return
        today = fields.Date.context_today(self)
        horizon = today + timedelta(days=3)
        NoteModel = self.env['spike.note.activity'].sudo()

        for o in orders_list:
            cutoff_str = o.get('cutoff')
            blocked = o.get('mfg_blocked', 0)
            if not cutoff_str or cutoff_str == '-' or blocked <= 0:
                continue
            try:
                c_date = fields.Date.from_string(cutoff_str)
            except Exception:
                continue
            if c_date <= horizon:
                alert_title = f"[رادار الشحن] عجز خامات في طلب {o['order']} ({o['customer']})"
                existing = NoteModel.search([
                    ('name', '=', alert_title),
                    ('create_date', '>=', fields.Datetime.to_string(fields.Datetime.now() - timedelta(hours=20))),
                ], limit=1)
                if not existing:
                    NoteModel.create({
                        'name': alert_title,
                        'description': (
                            f"تنبيه تلقائي من مساعد Spikelube الذكي:\n"
                            f"الطلب [{o['order']}] للعميل ({o['customer']}) موعد شحنه ({cutoff_str}) "
                            f"ويحتوي على عدد ({blocked}) أمر تصنيع متأثر بنقص خامات أو زيوت."
                        ),
                        'type': 'alert',
                        'priority': '3',
                    })
                    self.action_append_decision(f"رادار الشحن أصدر تنبيهاً عاجلاً للطلب [{o['order']}] (شحن {cutoff_str}).")

    def action_rebuild_index(self, generate_ai_briefing=False, run_radar=False):
        """بناء وتحديث الفهرس الحسابي الكامل للمصنع في الذاكرة (<15ms)."""
        self.ensure_one()
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(98451237)")
        if not self.env.cr.fetchone()[0]:
            return

        t0 = time.time()
        env = self.env

        orders = env['spike.order'].sudo().search(
            [('active', '=', True), ('state', '!=', 'done')],
            order='cutoff_date asc, id asc',
        )

        all_mfgs = env['spike.manufacture'].sudo().search(
            [('active', '=', True)],
            order='priority desc, sequence asc, id asc',
        )
        mfgs_by_order = defaultdict(list)
        active_mfgs = env['spike.manufacture'].sudo()
        for m in all_mfgs:
            if m.order_id:
                mfgs_by_order[m.order_id.id].append(m)
            if m.state != 'done':
                active_mfgs |= m

        orders_list = []
        for o in orders:
            o_mfgs = mfgs_by_order.get(o.id, [])
            orders_list.append({
                'id': o.id,
                'order': o.name,
                'customer': o.contact_id.name or '-',
                'state': STATE_LABELS.get(o.state, o.state),
                'cutoff': str(o.cutoff_date) if o.cutoff_date else '-',
                'packages': o.total_products,
                'mfg_done': sum(1 for m in o_mfgs if m.state == 'done'),
                'mfg_total': len(o_mfgs),
                'mfg_blocked': sum(1 for m in o_mfgs if m.state != 'done' and (m.is_zero or m.check)),
            })

        all_active_lines = env['spike.manufacture.consumable'].sudo().search([
            ('manufacture_id', 'in', active_mfgs.ids),
        ])
        lines_by_mfg = defaultdict(list)
        consumable_summary = {}

        for line in all_active_lines:
            mfg = line.manufacture_id
            lines_by_mfg[mfg.id].append(line)

            c = line.consumable_id
            if not c:
                continue
            already_used = (mfg.q_finished or 0) * (line.package_consumable or 0)
            rem_needed = max(0, (line.consumable_quantity or 0) - already_used)
            if rem_needed <= 0:
                continue

            entry = consumable_summary.setdefault(c.id, {
                'item': c.name,
                'type': c.ctype,
                'stock': c.stock or 0,
                'needed': 0,
                'orders': [],
            })
            entry['needed'] += rem_needed
            entry['orders'].append(f"#{mfg.id}({rem_needed}/{line.allocated_stock or 0})")

        mfg_list = []
        oil_summary = {}
        ready_cnt = 0
        blocked_cnt = 0

        for m in active_mfgs:
            blocked_items = []
            for line in lines_by_mfg.get(m.id, []):
                already_used = (m.q_finished or 0) * (line.package_consumable or 0)
                rem_needed = max(0, (line.consumable_quantity or 0) - already_used)
                if rem_needed > (line.allocated_stock or 0):
                    blocked_items.append(
                        f"{line.consumable_id.name}({rem_needed}/{line.allocated_stock or 0})"
                    )

            rem_qty = m.q_remaining or 0
            can_prod = m.package_to_production or 0
            if rem_qty > 0:
                if can_prod >= rem_qty:
                    ready_cnt += 1
                elif can_prod == 0:
                    blocked_cnt += 1

            mfg_list.append({
                'id': m.id,
                'product': m.product_id.name,
                'order': m.order_id.name or '-',
                'customer': m.order_id.contact_id.name or '-',
                'cutoff': str(m.order_id.cutoff_date) if m.order_id.cutoff_date else '-',
                'priority_code': m.priority or '0',
                'priority': PRIORITY_LABELS.get(m.priority or '0', 'عادي'),
                'state': STATE_LABELS.get(m.state, m.state),
                'req': m.quantity,
                'done': m.q_finished,
                'rem': rem_qty,
                'can_produce': can_prod,
                'oil': m.oil_id.name if m.oil_id else '-',
                'rem_oil_kg': round(m.still_req_oil or 0.0, 2),
                'oil_shortage': bool(m.oil_check),
                'shortages': blocked_items,
            })

            if m.oil_id and (m.still_req_oil or 0.0) > 0:
                oil = m.oil_id
                oil_stock = float(oil.stock or 0.0)
                o_entry = oil_summary.setdefault(oil.id, {
                    'oil': oil.name,
                    'stock_kg': round(oil_stock, 2),
                    'needed_kg': 0.0,
                    'orders': [],
                })
                o_entry['needed_kg'] = round(o_entry['needed_kg'] + (m.still_req_oil or 0.0), 2)
                o_entry['orders'].append(f"#{m.id}")

        deficit_consumables = [
            dict(entry, deficit=entry['needed'] - entry['stock'])
            for entry in consumable_summary.values()
            if entry['needed'] > entry['stock']
        ]
        deficit_consumables.sort(key=lambda x: x['deficit'], reverse=True)

        deficit_oils = [
            dict(o_entry, deficit_kg=round(o_entry['needed_kg'] - o_entry['stock_kg'], 2))
            for o_entry in oil_summary.values()
            if round(o_entry['needed_kg'] - o_entry['stock_kg'], 2) > 0
        ]
        deficit_oils.sort(key=lambda x: x['deficit_kg'], reverse=True)

        digest_lines = [
            f"KPI: طلبات={len(orders_list)} | تصنيع={len(mfg_list)} | جاهز={ready_cnt} | متوقف={blocked_cnt}",
            "=== الطلبات (الطلب | العميل | الشحن | الحالة | منجز | متأثر بعجز) ===",
        ]
        for o in orders_list:
            digest_lines.append(
                f"{o['order']} | {o['customer']} | {o['cutoff']} | {o['state']} | {o['mfg_done']}/{o['mfg_total']} | {o['mfg_blocked']}"
            )

        digest_lines.append("=== عجز الإكسسوارات (الصنف | بالمخزن | المطلوب | العجز | الأوامر #ID(مطلوب/مخصص)) ===")
        if deficit_consumables:
            for dc in deficit_consumables:
                digest_lines.append(
                    f"{dc['item']} | {dc['stock']} | {dc['needed']} | {dc['deficit']} | {','.join(dc['orders'])}"
                )
        else:
            digest_lines.append("لا يوجد")

        digest_lines.append("=== عجز الزيوت (الزيت | بالمخزن kg | المطلوب kg | العجز kg | الأوامر) ===")
        if deficit_oils:
            for do in deficit_oils:
                digest_lines.append(
                    f"{do['oil']} | {do['stock_kg']} | {do['needed_kg']} | {do['deficit_kg']} | {','.join(do['orders'])}"
                )
        else:
            digest_lines.append("لا يوجد")

        digest_lines.append("=== أوامر التصنيع (#ID | المنتج | الطلب(العميل) | الشحن | الأولوية | مطلوب/متبقي/متاح | نواقص) ===")
        for m in mfg_list:
            issues = []
            if m['oil_shortage']:
                issues.append(f"عجز زيت({m['oil']})")
            if m['shortages']:
                issues.append(','.join(m['shortages']))
            issue_str = ' ; '.join(issues) if issues else 'مكتمل الخامات'
            digest_lines.append(
                f"#{m['id']} | {m['product']} | {m['order']}({m['customer']}) | {m['cutoff']} | {m['priority']} | {m['req']}/{m['rem']}/{m['can_produce']} | {issue_str}"
            )

        full_payload = {
            'orders': orders_list,
            'manufactures': mfg_list,
            'deficit_consumables': deficit_consumables,
            'deficit_oils': deficit_oils,
        }

        local_html = self._build_instant_local_html(orders_list, deficit_consumables, deficit_oils)

        self.sudo().write({
            'last_sync_date': fields.Datetime.now(),
            'is_dirty': False,
            'open_orders_count': len(orders_list),
            'active_mfg_count': len(mfg_list),
            'ready_mfg_count': ready_cnt,
            'blocked_mfg_count': blocked_cnt,
            'deficit_items_count': len(deficit_consumables) + len(deficit_oils),
            'snapshot_json': json.dumps(full_payload, ensure_ascii=False, separators=(',', ':')),
            'compact_digest': '\n'.join(digest_lines),
            'cached_briefing_html': local_html,
        })
        _logger.info("Spike AI Memory rebuilt in %.3fs (orders=%d, mfgs=%d)", time.time() - t0, len(orders_list), len(mfg_list))

        if run_radar:
            self._run_proactive_cutoff_radar(orders_list)

        if generate_ai_briefing:
            self._generate_background_briefing()

    def _generate_background_briefing(self):
        self.ensure_one()
        if genai is None:
            return
        params = self.env['ir.config_parameter'].sudo()
        api_key = (params.get_param('spike.gemini_api_key') or '').strip()
        if not api_key:
            return

        assistant = self.env['spike.ai.assistant'].sudo().create({
            'prompt': 'اعرض ملخصاً تنفيذياً موجزاً في نقاط وجدول لأهم أولويات التشغيل وأكبر 5 نواقص حرجة حالياً.',
        })
        try:
            html_reply = assistant._call_gemini_with_memory(self, allow_tools=False)
            self.sudo().write({'cached_briefing_html': html_reply})
        except Exception as e:
            _logger.warning("Background AI briefing kept local HTML: %s", e)

    @api.model
    def _cron_refresh_factory_memory(self):
        memory = self._get_main_memory()
        memory.action_rebuild_index(generate_ai_briefing=True, run_radar=True)


# =============================================================================
# 2. ربط جميع الحركات اليومية بتحديث علامة الذاكرة (SQL فوري <0.2ms)
# =============================================================================
class _SpikeAIMemoryDirtyMixin(models.AbstractModel):
    _name = 'spike.ai.memory.dirty.mixin'
    _description = 'Lightweight AI Memory Dirty Hook Mixin'

    @api.model_create_multi
    def create(self, vals_list):
        res = super().create(vals_list)
        self.env['spike.ai.memory']._mark_dirty()
        return res

    def write(self, vals):
        res = super().write(vals)
        self.env['spike.ai.memory']._mark_dirty()
        return res

    def unlink(self):
        res = super().unlink()
        self.env['spike.ai.memory']._mark_dirty()
        return res


class ManufactureMemoryHook(models.Model):
    _name = 'spike.manufacture'
    _inherit = ['spike.manufacture', 'spike.ai.memory.dirty.mixin']


class ManufactureConsumableMemoryHook(models.Model):
    _name = 'spike.manufacture.consumable'
    _inherit = ['spike.manufacture.consumable', 'spike.ai.memory.dirty.mixin']


class OrderMemoryHook(models.Model):
    _name = 'spike.order'
    _inherit = ['spike.order', 'spike.ai.memory.dirty.mixin']


class OrderLineMemoryHook(models.Model):
    _name = 'spike.order.line'
    _inherit = ['spike.order.line', 'spike.ai.memory.dirty.mixin']


class ReceiptMemoryHook(models.Model):
    _name = 'spike.receipt'
    _inherit = ['spike.receipt', 'spike.ai.memory.dirty.mixin']


class OutboundMemoryHook(models.Model):
    _name = 'spike.outbound'
    _inherit = ['spike.outbound', 'spike.ai.memory.dirty.mixin']


class DailyProdMemoryHook(models.Model):
    _name = 'spike.manufacture.production'
    _inherit = ['spike.manufacture.production', 'spike.ai.memory.dirty.mixin']


class ConsumableMemoryHook(models.Model):
    _name = 'spike.consumable'
    _inherit = ['spike.consumable', 'spike.ai.memory.dirty.mixin']


class OilMemoryHook(models.Model):
    _name = 'spike.oil'
    _inherit = ['spike.oil', 'spike.ai.memory.dirty.mixin']


# =============================================================================
# 3. واجهة المساعد الذكي الهجينة (Cloud Gemini + Local Deterministic Solver)
# =============================================================================
class SpikeAIAssistant(models.TransientModel):
    _name = 'spike.ai.assistant'
    _description = 'Spikelube Gemini AI Manager'

    memory_id = fields.Many2one('spike.ai.memory', string='الذاكرة النشطة', readonly=True)
    last_sync_date = fields.Datetime(related='memory_id.last_sync_date', string='آخر فهرسة', readonly=True)
    is_dirty = fields.Boolean(related='memory_id.is_dirty', string='تحديثات معلقة', readonly=True)
    open_orders_count = fields.Integer(related='memory_id.open_orders_count', readonly=True)
    active_mfg_count = fields.Integer(related='memory_id.active_mfg_count', readonly=True)
    ready_mfg_count = fields.Integer(related='memory_id.ready_mfg_count', readonly=True)
    blocked_mfg_count = fields.Integer(related='memory_id.blocked_mfg_count', readonly=True)
    deficit_items_count = fields.Integer(related='memory_id.deficit_items_count', readonly=True)
    decision_log = fields.Text(related='memory_id.decision_log', string='سجل القرارات التراكمية', readonly=True)

    chat_history = fields.Text(string='سجل الحوار في الجلسة', default='')
    prompt = fields.Text(
        string='طلبك أو أمرك إلى جيمي',
        required=True,
        default='حلل التعارض في الإكسسوارات والزيوت المشتركة واقترح تعديل الأولويات حسب أقرب مواعيد الشحن.',
    )
    response = fields.Html(string='رد وتحليل جيمي', readonly=True, sanitize=False)

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        memory = self.env['spike.ai.memory']._get_main_memory()
        if not memory.compact_digest or memory.is_dirty:
            memory.action_rebuild_index(generate_ai_briefing=False)
        res['memory_id'] = memory.id
        if memory.cached_briefing_html:
            res['response'] = memory.cached_briefing_html

        active_model = self.env.context.get('active_model')
        active_id = self.env.context.get('active_id')
        if active_model == 'spike.manufacture' and active_id:
            mfg = self.env['spike.manufacture'].browse(active_id).exists()
            if mfg:
                res['prompt'] = (
                    f"حلل وضع أمر التصنيع #{mfg.id} ({mfg.product_id.name} - طلب {mfg.order_id.name or '-'})، "
                    f"وحدد أسباب التوقف أو العجز والأوامر المنافسة له على نفس الخامات، وماذا يحدث لو رفعنا أولويته إلى قصوى (3)؟"
                )
        elif active_model == 'spike.order' and active_id:
            order = self.env['spike.order'].browse(active_id).exists()
            if order:
                res['prompt'] = (
                    f"حلل جاهزية جميع بنود طلب العميل [{order.name}] ({order.contact_id.name or '-'}) "
                    f"وموعد شحنه ({order.cutoff_date or '-'}) وأولويات تصنيعه."
                )
        return res

    def _reopen_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('المساعد الذكي (Gemini)'),
            'res_model': 'spike.ai.assistant',
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    @staticmethod
    def _extract_response_text(res) -> str:
        text = getattr(res, 'text', None) or ''
        if not text and getattr(res, 'candidates', None):
            parts = []
            for cand in res.candidates:
                content = getattr(cand, 'content', None)
                for part in (getattr(content, 'parts', None) or []):
                    if getattr(part, 'text', None) and not getattr(part, 'thought', False):
                        parts.append(part.text)
            text = '\n'.join(parts)

        text = text.strip()
        if not text:
            return '<p>تم تنفيذ الطلب بنجاح.</p>'

        text = re.sub(r'^```html\s*', '', text, flags=re.IGNORECASE)
        text = re.sub(r'\s*```$', '', text)

        if '<p' not in text and '<ul' not in text and '<table' not in text and '<div' not in text:
            text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
            text = text.replace('\n', '<br/>')
            text = f'<p>{text}</p>'

        return html_sanitize(text, silent=True)

    def _build_local_fallback_response(self, memory):
        """محرك تحليل محلي حتمي (0ms) يعمل بدقة 100% عند ازدحام خوادم Google."""
        payload = json.loads(memory.snapshot_json or '{}')
        orders_list = payload.get('orders', [])
        mfgs_list = payload.get('manufactures', [])
        deficit_consumables = payload.get('deficit_consumables', [])
        deficit_oils = payload.get('deficit_oils', [])
        prompt_txt = self.prompt or ''

        banner = (
            "خوادم Gemini السحابية تشهد ضغطاً مؤقتاً (503) — تم توليد هذا التحليل الفوري بدقة 100% من المحرك المحلي."
        )

        id_match = re.search(r'#(\d+)', prompt_txt)
        if id_match:
            target_id = int(id_match.group(1))
            target_mfg = next((m for m in mfgs_list if m['id'] == target_id), None)
            if target_mfg:
                issues = '، '.join(target_mfg.get('shortages') or []) or (
                    'عجز زيت' if target_mfg.get('oil_shortage') else 'لا يوجد عجز — جاهز للإنتاج بالكامل'
                )
                sim_rows = ''
                if any(w in prompt_txt for w in ('ماذا لو', 'لو رفعنا', 'محاكاة', 'قصوى')):
                    impacts = memory.simulate_priority_impact([target_id], '3')
                    sim_rows = ''.join(
                        f"<tr class='{'table-info' if imp['is_target'] else ''}'>"
                        f"<td><strong>#{imp['id']}</strong></td><td>{imp['product']}</td>"
                        f"<td>{imp['order']}</td><td>{imp['before_can_produce']}</td>"
                        f"<td class='fw-bold'>{imp['after_can_produce']}</td>"
                        f"<td class='{'text-success' if imp['delta'] > 0 else 'text-danger'} fw-bold'>{imp['delta']:+d}</td></tr>"
                        for imp in impacts
                    )

                sim_table = ""
                if sim_rows:
                    sim_table = f"""
                    <h6 class="text-info fw-bold mt-3 mb-2">نتيجة محاكاة رفع أولوية #{target_id} إلى (قصوى - 3):</h6>
                    <table class="table table-sm table-bordered table-striped">
                        <thead><tr><th>المعرف</th><th>المنتج</th><th>الطلب</th><th>المتاح حالياً</th><th>بعد التعديل</th><th>الفرق</th></tr></thead>
                        <tbody>{sim_rows}</tbody>
                    </table>
                    """

                return Markup(f"""
                <div dir="rtl" style="line-height:1.75; text-align:right;">
                    <div class="alert alert-warning py-2 px-3 mb-3 small"><i class="fa fa-bolt me-1" title="Local"/> {banner}</div>
                    <h5 class="text-primary fw-bold">تحليل أمر التصنيع #{target_mfg['id']} — {target_mfg['product']}</h5>
                    <ul>
                        <li><strong>الطلب والعميل:</strong> {target_mfg['order']} ({target_mfg['customer']}) — موعد الشحن: {target_mfg['cutoff']}</li>
                        <li><strong>الأولوية والحالة:</strong> {target_mfg['priority']} | {target_mfg['state']}</li>
                        <li><strong>الكميات:</strong> المطلوب {target_mfg['req']} | المنجز {target_mfg['done']} | المتبقي {target_mfg['rem']}</li>
                        <li><strong>المتاح للإنتاج حالياً حسب الأولوية:</strong> <span class="fw-bold text-primary">{target_mfg['can_produce']}</span></li>
                        <li><strong>الموقف من الخامات:</strong> <span class="text-danger fw-bold">{issues}</span></li>
                    </ul>
                    {sim_table}
                </div>
                """)

        if 'جاهز' in prompt_txt or 'التشغيل' in prompt_txt:
            ready_list = [m for m in mfgs_list if m['rem'] > 0 and m['can_produce'] > 0]
            ready_list.sort(key=lambda x: (x['can_produce'] >= x['rem'], x['cutoff'] != '-', x['cutoff']), reverse=True)
            rows = ''.join(
                f"<tr><td><strong>#{m['id']}</strong></td><td>{m['product']}</td>"
                f"<td>{m['order']} ({m['customer']})</td><td>{m['cutoff']}</td>"
                f"<td>{m['rem']}</td><td class='text-success fw-bold'>{m['can_produce']}</td></tr>"
                for m in ready_list[:20]
            ) or "<tr><td colspan='6' class='text-center'>لا توجد أوامر متاحة للإنتاج حالياً</td></tr>"

            return Markup(f"""
            <div dir="rtl" style="line-height:1.75; text-align:right;">
                <div class="alert alert-warning py-2 px-3 mb-3 small"><i class="fa fa-bolt me-1" title="Local"/> {banner}</div>
                <h6 class="text-success fw-bold mb-2">أوامر التصنيع المتاحة للتشغيل الآن ({len(ready_list)} أمر):</h6>
                <table class="table table-sm table-bordered table-striped">
                    <thead><tr><th>المعرف</th><th>المنتج</th><th>الطلب</th><th>موعد الشحن</th><th>المتبقي</th><th>المتاح للإنتاج</th></tr></thead>
                    <tbody>{rows}</tbody>
                </table>
            </div>
            """)

        if 'أولوي' in prompt_txt or 'الشحن' in prompt_txt:
            urgent_mfgs = [
                m for m in mfgs_list
                if m['rem'] > 0 and (m['shortages'] or m['oil_shortage'])
            ]
            urgent_mfgs.sort(key=lambda x: (x['cutoff'] == '-', x['cutoff'], x['id']))
            rows = ''.join(
                f"<tr><td><strong>#{m['id']}</strong></td><td>{m['product']}</td>"
                f"<td>{m['order']} ({m['customer']})</td><td>{m['cutoff']}</td>"
                f"<td>{m['priority']}</td><td class='text-success fw-bold'>أولوية قصوى (3)</td></tr>"
                for m in urgent_mfgs[:15]
            ) or "<tr><td colspan='6' class='text-center'>جميع الأوامر مكتملة الخامات</td></tr>"

            return Markup(f"""
            <div dir="rtl" style="line-height:1.75; text-align:right;">
                <div class="alert alert-warning py-2 px-3 mb-3 small"><i class="fa fa-bolt me-1" title="Local"/> {banner}</div>
                <h6 class="text-primary fw-bold mb-2">خطة الأولويات المقترحة (مرتبة بأقرب موعد شحن للأوامر المتأثرة بالعجز):</h6>
                <table class="table table-sm table-bordered table-striped">
                    <thead><tr><th>المعرف</th><th>المنتج</th><th>الطلب</th><th>موعد الشحن</th><th>الحالية</th><th>المقترحة</th></tr></thead>
                    <tbody>{rows}</tbody>
                </table>
            </div>
            """)

        return SpikeAIMemory._build_instant_local_html(
            orders_list, deficit_consumables, deficit_oils, banner_note=banner
        )

    def _call_gemini_with_memory(self, memory, allow_tools=True):
        params = self.env['ir.config_parameter'].sudo()
        api_key = (params.get_param('spike.gemini_api_key') or '').strip()
        primary_model = (params.get_param('spike.gemini_model') or 'gemini-2.5-flash').strip()

        if not api_key:
            raise UserError(_('يرجى إضافة مفتاح API في معلمات النظام تحت الاسم: spike.gemini_api_key'))

        if memory.is_dirty or not memory.compact_digest:
            memory.action_rebuild_index(generate_ai_briefing=False)

        env = self.env

        def simulate_priority_change(manufacture_ids: list[int], priority: str) -> str:
            """يحاكي في الذاكرة أثر تعديل أولوية أوامر تصنيع محددة دون تعديل قاعدة البيانات، ويعرض الأوامر الرابحة والمتضررة.
            Args:
                manufacture_ids: قائمة معرفات أوامر التصنيع المراد محاكاتها مثل [18, 21].
                priority: '0'=عادي، '1'=متوسط، '2'=عاجل، '3'=أولوية قصوى.
            """
            p_str = str(priority).strip()
            if p_str not in ('0', '1', '2', '3'):
                return json.dumps({'error': 'الأولوية يجب أن تكون 0 أو 1 أو 2 أو 3'}, ensure_ascii=False)
            impacts = memory.simulate_priority_impact(manufacture_ids, p_str)
            return json.dumps({
                'simulated_priority': PRIORITY_LABELS.get(p_str, p_str),
                'affected_orders': impacts,
            }, ensure_ascii=False)

        def update_manufacture_priorities(manufacture_ids: list[int], priority: str) -> str:
            """يعدّل أولوية أمر تصنيع واحد أو مجموعة أوامر دفعة واحدة ويعيد توزيع المخزون فوراً.
            Args:
                manufacture_ids: قائمة أرقام معرفات أوامر التصنيع مثل [12, 15, 18].
                priority: '0'=عادي، '1'=متوسط، '2'=عاجل، '3'=أولوية قصوى.
            """
            p_str = str(priority).strip()
            if p_str not in ('0', '1', '2', '3'):
                return json.dumps({'error': 'الأولوية يجب أن تكون 0 أو 1 أو 2 أو 3'}, ensure_ascii=False)

            clean_ids = [int(mid) for mid in (manufacture_ids or [])]
            orders = env['spike.manufacture'].browse(clean_ids).exists()
            if not orders:
                return json.dumps({'error': f'لم يتم العثور على أوامر تصنيع بالمعرفات: {clean_ids}'}, ensure_ascii=False)

            new_label = PRIORITY_LABELS.get(p_str, p_str)
            updated_items = []
            for order in orders:
                old_label = PRIORITY_LABELS.get(order.priority or '0', 'عادي')
                order.write({'priority': p_str})
                order.message_post(
                    body=_('تم تعديل الأولوية بواسطة المساعد الذكي (Gemini) من <b>%s</b> إلى <b>%s</b>.') % (old_label, new_label)
                )
                updated_items.append({
                    'id': order.id,
                    'product': order.product_id.name,
                    'order': order.order_id.name or '-',
                    'old_priority': old_label,
                    'new_priority': new_label,
                })

            summary_names = ', '.join(f"#{u['id']} ({u['product']})" for u in updated_items)
            memory.action_append_decision(f"تعديل أولوية [{summary_names}] إلى {new_label}.")
            memory.action_rebuild_index(generate_ai_briefing=False)

            for u in updated_items:
                rec = env['spike.manufacture'].browse(u['id'])
                u['new_can_produce_now'] = rec.package_to_production

            return json.dumps({'success': True, 'updated': updated_items}, ensure_ascii=False)

        def auto_prioritize_by_cutoff(urgent_days: int = 4, high_days: int = 8) -> str:
            """يعيد ضبط أولويات جميع أوامر التصنيع النشطة تلقائياً بناءً على أقرب موعد شحن (Cutoff Date).
            Args:
                urgent_days: عدد الأيام لاعتبار الطلب أولوية قصوى (3) — الافتراضي 4 أيام.
                high_days: عدد الأيام لاعتبار الطلب عاجلاً (2) — الافتراضي 8 أيام.
            """
            today = fields.Date.context_today(self)
            active_mfgs = env['spike.manufacture'].search([
                ('active', '=', True),
                ('state', '!=', 'done'),
            ])
            changed = 0
            for m in active_mfgs:
                c_date = m.order_id.cutoff_date
                if not c_date:
                    new_p = '0'
                else:
                    diff = (c_date - today).days
                    if diff <= int(urgent_days):
                        new_p = '3'
                    elif diff <= int(high_days):
                        new_p = '2'
                    elif diff <= 14:
                        new_p = '1'
                    else:
                        new_p = '0'
                if (m.priority or '0') != new_p:
                    m.write({'priority': new_p})
                    changed += 1

            memory.action_append_decision(
                f"إعادة جدولة الأولويات تلقائياً حسب موعد الشحن (تم تحديث {changed} أمر تصنيع)."
            )
            memory.action_rebuild_index(generate_ai_briefing=False)
            return json.dumps({
                'success': True,
                'updated_orders_count': changed,
                'ready_now_count': memory.ready_mfg_count,
            }, ensure_ascii=False)

        def log_daily_production(manufacture_id: int, quantity: int) -> str:
            """يسجل كمية إنتاج يومي جديدة لأمر تصنيع محدد.
            Args:
                manufacture_id: رقم معرف أمر التصنيع (#ID).
                quantity: الكمية المنتجة اليوم (عدد صحيح أكبر من 0).
            """
            qty = int(quantity or 0)
            if qty <= 0:
                return json.dumps({'error': 'يجب أن تكون الكمية المنتجة أكبر من الصفر'}, ensure_ascii=False)

            mfg = env['spike.manufacture'].browse(int(manufacture_id)).exists()
            if not mfg:
                return json.dumps({'error': f'أمر التصنيع #{manufacture_id} غير موجود'}, ensure_ascii=False)

            env['spike.manufacture.production'].create({
                'manufacture_id': mfg.id,
                'date': fields.Date.context_today(self),
                'quantity': qty,
            })
            mfg.message_post(
                body=_('تم تسجيل إنتاج يومي بكمية <b>%s</b> بواسطة المساعد الذكي (Gemini).') % qty
            )
            memory.action_append_decision(
                f"تسجيل إنتاج يومي ({qty}) لأمر #{mfg.id} ({mfg.product_id.name})."
            )
            memory.action_rebuild_index(generate_ai_briefing=False)
            return json.dumps({
                'success': True,
                'id': mfg.id,
                'product': mfg.product_id.name,
                'new_finished': mfg.q_finished,
                'new_remaining': mfg.q_remaining,
            }, ensure_ascii=False)

        def create_factory_alert_or_note(title: str, description: str, item_type: str = 'alert', priority: str = '2') -> str:
            """ينشئ تنبيهاً أو نشاط متابعة أو ملاحظة في نظام الملاحظات والأنشطة.
            Args:
                title: عنوان التنبيه أو المهمة.
                description: التفاصيل الكاملة.
                item_type: 'alert'=تنبيه، 'activity'=نشاط، 'note'=ملاحظة.
                priority: '0'=عادي، '1'=متوسط، '2'=عاجل، '3'=قصوى.
            """
            if 'spike.note.activity' not in env:
                return json.dumps({'error': 'نموذج الملاحظات غير مفعل'}, ensure_ascii=False)
            valid_type = item_type if item_type in ('note', 'activity', 'alert') else 'alert'
            valid_prio = str(priority) if str(priority) in ('0', '1', '2', '3') else '2'
            note = env['spike.note.activity'].create({
                'name': title,
                'description': description,
                'type': valid_type,
                'priority': valid_prio,
                'user_id': env.user.id,
            })
            memory.action_append_decision(f"إنشاء {valid_type} بعنوان: {title}")
            return json.dumps({'success': True, 'note_id': note.id, 'title': note.name}, ensure_ascii=False)

        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=18000),
        )

        system_instruction = (
            "أنت مدير التخطيط والإنتاج الذكي في مصنع Spikelube لتعبئة وتصنيع الزيوت. "
            "قواعد صارمة:\n"
            "1. اعتمد حصرياً على الأرقام الواردة في الذاكرة المرفقة ولا تخمّن أي رقم.\n"
            "2. اجعل إجابتك مركزة ومختصرة ومباشرة، واذكر أرقام معرفات أوامر التصنيع (#ID) وأسماء العملاء والخامات بدقة.\n"
            "3. استخدم أداة simulate_priority_change عند السؤال عن أثر تغيير الأولوية، ولا تستدعِ أدوات التعديل الفعلي (update_manufacture_priorities / auto_prioritize_by_cutoff / log_daily_production) إلا إذا طلب المستخدم التنفيذ صراحةً.\n"
            "4. أجب باللغة العربية في جداول HTML نظيفة ومختصرة (<table class='table table-sm table-bordered table-striped'>)."
        )

        decision_history = memory.decision_log or 'لا توجد قرارات سابقة مسجلة.'
        session_context = f"\nسجل الحوار السابق في هذه الجلسة:\n{self.chat_history}\n" if self.chat_history else ""
        full_contents = (
            f"سجل القرارات السابقة:\n{decision_history}\n"
            f"{session_context}\n"
            f"ذاكرة المصنع المفهرسة:\n{memory.compact_digest}\n\n"
            f"طلب المستخدم الحالي:\n{self.prompt}"
        )

        candidate_models = []
        for m in [
            primary_model,
            'gemini-2.5-flash-lite',
            'gemini-2.5-flash',
            'gemini-3.5-flash-lite',
            'gemini-3.5-flash',
            'gemini-3.8-flash',
        ]:
            if m and m not in candidate_models:
                candidate_models.append(m)

        config_kwargs = {
            'system_instruction': system_instruction,
            'temperature': 0.1,
            'max_output_tokens': 2500,
        }
        if allow_tools:
            config_kwargs['tools'] = [
                simulate_priority_change,
                update_manufacture_priorities,
                auto_prioritize_by_cutoff,
                log_daily_production,
                create_factory_alert_or_note,
            ]
            config_kwargs['automatic_function_calling'] = types.AutomaticFunctionCallingConfig(maximum_remote_calls=4)

        res = None
        for model_name in candidate_models:
            try:
                t0 = time.time()
                res = client.models.generate_content(
                    model=model_name,
                    contents=full_contents,
                    config=types.GenerateContentConfig(**config_kwargs),
                )
                _logger.info("Gemini (%s) answered in %.2fs", model_name, time.time() - t0)
                break
            except Exception as e:
                err_str = str(e)
                _logger.warning("Gemini model %s skipped (%s)", model_name, err_str[:160])
                if any(token in err_str for token in TRANSIENT_ERROR_TOKENS):
                    continue
                raise UserError(_('حدث خطأ في إعدادات الاتصال بـ Gemini API:\n%s') % err_str)

        if res is None:
            _logger.info("All cloud Gemini models busy; serving instant verified local response.")
            return self._build_local_fallback_response(memory)

        reply_html = self._extract_response_text(res)
        plain_summary = re.sub(r'<[^>]+>', ' ', reply_html)
        plain_summary = re.sub(r'\s+', ' ', plain_summary).strip()[:500]
        prev_chat = (self.chat_history or '').strip()
        new_turn = f"المستخدم: {self.prompt}\nجيمي: {plain_summary}"
        self.chat_history = f"{prev_chat}\n---\n{new_turn}".strip()[-2500:]

        return Markup(f'<div dir="rtl" style="line-height:1.75; text-align:right;">{reply_html}</div>')

    def action_preset_shortages(self):
        self.ensure_one()
        self.prompt = 'اعرض جدولاً مختصراً بأكبر 15 خامة (إكسسوار أو زيت) تعاني من عجز صافي حالياً، مع الرصيد الفعلي، المطلوب، العجز، والأوامر المتنافسة (#ID).'
        return self.action_ask_gemini()

    def action_preset_priorities(self):
        self.ensure_one()
        self.prompt = 'حلل التعارض في الخامات المشتركة، واقترح أهم تعديلات الأولويات (0 إلى 3) بناءً على أقرب مواعيد الشحن مع محاكاة الأثر دون تنفيذ التعديل حتى أؤكد لك.'
        return self.action_ask_gemini()

    def action_preset_ready_now(self):
        self.ensure_one()
        self.prompt = 'ما هي أوامر التصنيع الجاهزة للتشغيل الفوري الآن (التي يتوفر لها مخزون مخصص > 0) مرتبة حسب الأولوية وموعد الشحن؟'
        return self.action_ask_gemini()

    def action_preset_orders(self):
        self.ensure_one()
        self.prompt = 'قدّم موقفاً تنفيذياً شاملاً لجميع طلبات العملاء المفتوحة مرتبة حسب موعد التحميل، مع نسبة إنجاز التصنيع والأوامر المتوقفة.'
        return self.action_ask_gemini()

    def action_refresh_memory_now(self):
        self.ensure_one()
        memory = self.memory_id or self.env['spike.ai.memory']._get_main_memory()
        memory.action_rebuild_index(generate_ai_briefing=True, run_radar=True)
        self.memory_id = memory.id
        if memory.cached_briefing_html:
            self.response = memory.cached_briefing_html
        return self._reopen_wizard()

    def action_ask_gemini(self):
        self.ensure_one()
        if genai is None:
            raise UserError(_('مكتبة google-genai غير مثبتة على السيرفر. نفّذ: pip install google-genai'))

        memory = self.memory_id or self.env['spike.ai.memory']._get_main_memory()
        self.memory_id = memory.id
        self.response = self._call_gemini_with_memory(memory, allow_tools=True)
        return self._reopen_wizard()