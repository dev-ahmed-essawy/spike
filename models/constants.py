# -*- coding: utf-8 -*-

# معاملات التحويل من وحدة البيع (كرتونة / جركن / برميل) إلى عدد العبوات الفردية
PACKAGE_MULTIPLIER = {
    '1u': 1,
    '1ul': 1,
    '1uf': 1,
    '4u': 4,
    '6u': 6,
    '12u': 12,
    '24u': 24,
}

# أنواع التعبئة الفردية التي لا تحتاج إلى كرتونة خارجية
SINGLE_UNIT_PACKAGES = ('1u', '1ul', '1uf')

# خيارات أنواع التعبئة للمنتجات وأبعاد الكراتين
PRODUCT_PACKAGE_SELECTION = [
    ('1u', '1 Jerrycan'),
    ('1ul', '1 Barrel'),
    ('4u', '4 Units'),
    ('6u', '6 Units'),
    ('12u', '12 Units'),
    ('24u', '24 Units'),
    ('1uf', 'Flexy'),
]

# حالات أمر التصنيع
MANUFACTURE_STATE_SELECTION = [
    ('draft', 'Draft'),
    ('nready', 'Not Ready To Production'),
    ('pready', 'Partially-Ready To Production'),
    ('ready', 'Ready To Production'),
    ('in_progress', 'In Progress'),
    ('done', 'Done'),
]

# حالات بنود الطلب
ORDER_LINE_STATE_SELECTION = [
    ('draft', 'Draft'),
    ('nready', 'Not Ready'),
    ('pready', 'Partially Ready'),
    ('ready', 'Ready'),
    ('in_progress', 'In Progress'),
    ('done', 'Done'),
]