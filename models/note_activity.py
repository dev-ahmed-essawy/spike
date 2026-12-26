# -*- coding: utf-8 -*-
from odoo import models, fields, api


class SpikeNoteActivity(models.Model):
    _name = 'spike.note.activity'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Spike Notes, Activities & Alerts'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    name = fields.Char(string='Title / Subject', required=True, tracking=True)
    active = fields.Boolean(default=True, tracking=True)

    type = fields.Selection([
        ('note', 'ملاحظة (Note)'),
        ('activity', 'نشاط (Activity)'),
        ('alert', 'تنبيه (Alert)'),
    ], string='Type', default='note', required=True, tracking=True, index=True)

    priority = fields.Selection([
        ('0', 'منخفضة'),
        ('1', 'عادية'),
        ('2', 'عالية'),
        ('3', 'عاجلة'),
    ], string='Priority', default='1', tracking=True, index=True)

    date = fields.Date(string='Date', default=fields.Date.today, tracking=True)
    deadline = fields.Date(string='Due Date / Deadline', tracking=True)

    user_id = fields.Many2one(
        'res.users',
        string='Assigned User',
        default=lambda self: self.env.user,
        tracking=True,
        index=True,
    )

    state = fields.Selection([
        ('draft', 'مسودة'),
        ('in_progress', 'قيد التنفيذ'),
        ('done', 'منجز'),
        ('cancelled', 'ملغي'),
    ], string='State', default='draft', tracking=True, index=True)

    description = fields.Text(string='Description & Details')

    def action_draft(self):
        self.write({'state': 'draft'})

    def action_in_progress(self):
        self.write({'state': 'in_progress'})

    def action_done(self):
        self.write({'state': 'done'})

    def action_cancel(self):
        self.write({'state': 'cancelled'})