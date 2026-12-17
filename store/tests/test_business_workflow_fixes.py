from decimal import Decimal
from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import Client, TestCase
from django.urls import reverse

from store.controllers.helpers import _normalize_product_grade
from store.models import (
    Category,
    GiftBundle,
    GiftBundleItem,
    Order,
    OrderItem,
    PaymentAccount,
    Product,
    ShippingZone,
    StoreSettings,
)


class BusinessWorkflowFixesTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.settings = StoreSettings.get_settings()
        self.settings.yer_per_sar = Decimal('530.00')
        self.settings.gift_wrapping_fee_yer = Decimal('2500.00')
        self.settings.save()

        self.user = User.objects.create_user(
            username='biz_customer',
            email='biz@example.com',
            password='Password123!',
            first_name='أحمد',
            last_name='اليماني',
        )
        self.staff_user = User.objects.create_superuser(
            username='biz_admin',
            email='admin_biz@example.com',
            password='Password123!',
        )

        self.cat_perfumes = Category.objects.create(
            name_ar='عطور', slug='perfumes', category_type='perfumes', is_active=True
        )
        self.cat_watches = Category.objects.create(
            name_ar='ساعات', slug='watches', category_type='watches', is_active=True
        )

        self.graded_perfume = Product.objects.create(
            category=self.cat_perfumes,
            name_ar='عطر عود فيلورا رجالي',
            slug='veloura-oud-men',
            brand_name='Veloura',
            price_yer=Decimal('10000.00'),
            has_grades=True,
            price_original_yer=Decimal('90000.00'),
            compare_at_price_original_yer=Decimal('100000.00'),
            price_master_yer=Decimal('45000.00'),
            compare_at_price_master_yer=Decimal('60000.00'),
            stock_quantity=5,
            specifications={'gender': 'men', 'concentration': 'EDP'},
            is_active=True,
        )
        self.watch = Product.objects.create(
            category=self.cat_watches,
            name_ar='ساعة كلاسيك فاخرة',
            slug='classic-watch',
            brand_name='Veloura Watch',
            price_yer=Decimal('53000.00'),
            stock_quantity=4,
            is_active=True,
        )
        self.bundle = GiftBundle.objects.create(
            title_ar='باقة العطر والساعة',
            slug='perfume-watch-bundle',
            price_yer=Decimal('85000.00'),
            includes_luxury_packaging=True,
            is_active=True,
        )
        self.bundle_item_perfume = GiftBundleItem.objects.create(
            bundle=self.bundle, product=self.graded_perfume, grade='master', quantity=1
        )
        self.bundle_item_watch = GiftBundleItem.objects.create(
            bundle=self.bundle, product=self.watch, grade='standard', quantity=2
        )

        self.zone = ShippingZone.objects.create(
            city_name='صنعاء', delivery_fee_yer=Decimal('2000.00'), is_active=True
        )
        self.sa_bank = PaymentAccount.objects.create(
            provider_name='الراجحي السعودي',
            currency='BOTH',
            bank_country='SA',
            account_number='SA00123456',
            is_cod=False,
            is_active=True,
        )

    def test_1_gift_builder_customizing_bundle_and_accessory_param(self):
        # 1. عند الدخول عبر تخصيص الباقة الجاهزة، يوجد الحقل القابل للإلغاء ودالة detachBundleIfCustomized
        res_bundle = self.client.get(reverse('store:gift_builder'), {'bundle_slug': self.bundle.slug})
        self.assertEqual(res_bundle.status_code, 200)
        html_bundle = res_bundle.content.decode('utf-8')
        self.assertIn('id="selected-bundle-id-input"', html_bundle)
        self.assertIn('detachBundleIfCustomized()', html_bundle)
        self.assertIn('مشمول مجاناً مع الباقة', html_bundle)

        # 2. دعم accessory_id من صفحة غير العطور وإمكانية الإرسال بملحق فقط دون عطر
        res_acc = self.client.get(reverse('store:gift_builder'), {'accessory_id': self.watch.id})
        self.assertEqual(res_acc.status_code, 200)
        self.assertIn(self.watch.id, res_acc.context['preselected_accessory_ids'])

        post_acc = self.client.post(reverse('store:gift_builder'), {
            'accessory_id': [str(self.watch.id)],
            'recipient_name': 'خالد',
            'recipient_phone': '777000111',
            'is_luxury_gift_wrapping': 'true',
        })
        self.assertRedirects(post_acc, reverse('store:checkout'), fetch_redirect_response=False)
        cart = self.client.session.get('cart', {})
        self.assertIn(f'{self.watch.id}_acc_gift', cart)

    def test_2_currency_and_default_grade_consistency_across_views(self):
        # الافتراضي للمنتج ذو الدرجات في صفحة التفاصيل: ماستر كواليتي
        res_yer = self.client.get(reverse('store:product_detail', kwargs={'slug': self.graded_perfume.slug}))
        self.assertEqual(res_yer.status_code, 200)
        html_yer = res_yer.content.decode('utf-8')
        self.assertIn('id="selected-grade-input" name="grade" value="master"', html_yer)
        self.assertIn('45000', html_yer)

        # زر الإهداء للساعات يرسل accessory_id وليس perfume_id
        res_watch = self.client.get(reverse('store:product_detail', kwargs={'slug': self.watch.slug}))
        self.assertContains(res_watch, f'accessory_id={self.watch.id}')

        # تفعيل العملة السعودية SAR في الجلسة
        sess = self.client.session
        sess['active_currency'] = 'SAR'
        sess.save()

        # صفحة التفاصيل بالريال السعودي
        res_sar = self.client.get(reverse('store:product_detail', kwargs={'slug': self.graded_perfume.slug}))
        html_sar = res_sar.content.decode('utf-8')
        self.assertIn('ريال سعودي', html_sar)
        self.assertIn(str(self.graded_perfume.price_master_sar), html_sar)

        # نافذة المعاينة السريعة بالريال السعودي مع خصم الماستر (25%)
        res_modal = self.client.get(reverse('store:product_modal', kwargs={'slug': self.graded_perfume.slug}))
        html_modal = res_modal.content.decode('utf-8')
        self.assertIn('خصم <span id="modal-discount-val">25</span>%', html_modal)
        self.assertIn('ريال سعودي', html_modal)

        # السلة بالريال السعودي
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.graded_perfume.id,
            'quantity': 1,
            'grade': 'master',
        })
        res_cart = self.client.get(reverse('store:cart_view'))
        html_cart = res_cart.content.decode('utf-8')
        self.assertIn(f'{self.graded_perfume.price_master_sar} ر.س', html_cart)

        # تفاصيل الباقة بالريال السعودي
        res_b = self.client.get(reverse('store:gift_bundle_detail', kwargs={'slug': self.bundle.slug}))
        html_b = res_b.content.decode('utf-8')
        self.assertIn(f'{self.bundle.price_sar}', html_b)
        self.assertIn('ريال سعودي', html_b)

    def test_3_checkout_preserves_draft_on_error_and_enforces_saudi_sar(self):
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.watch.id,
            'quantity': 1,
        })
        self.client.get(reverse('store:checkout'))
        nonce = self.client.session.get('checkout_nonce')

        # خطأ تحقق (بريد غير صالح) يجب أن يُعيد التوجيه 302 ويحفظ البيانات المدخلة في الجلسة
        res_err = self.client.post(reverse('store:checkout'), {
            'checkout_nonce': nonce,
            'order_type': 'gift',
            'is_gift': 'true',
            'customer_name': 'سالم المغترب',
            'customer_phone': '966501112223',
            'customer_email': 'bad-email-address',
            'shipping_city': self.zone.id,
            'shipping_address': 'صنعاء - شارع حدة',
            'payment_method': self.sa_bank.id,
            'payment_currency_selected': 'YER',
            'payment_reference_no': 'REF-DRAFT-99',
            'recipient_name': 'والدي العزيز',
            'recipient_phone': '777555666',
            'gift_card_sender': 'ابنه سالم',
            'gift_card_recipient': 'والدي',
            'gift_card_message': 'حفظك الله ورعاك',
            'is_luxury_gift_wrapping': 'true',
        })
        self.assertEqual(res_err.status_code, 302)

        res_retry = self.client.get(reverse('store:checkout'))
        html_retry = res_retry.content.decode('utf-8')
        self.assertIn('سالم المغترب', html_retry)
        self.assertIn('صنعاء - شارع حدة', html_retry)
        self.assertIn('REF-DRAFT-99', html_retry)
        self.assertIn('حفظك الله ورعاك', html_retry)

        # إتمام الطلب مع الحساب السعودي حتى لو أُرسلت عملة YER يجب أن يفرض SAR
        nonce2 = self.client.session.get('checkout_nonce')
        res_ok = self.client.post(reverse('store:checkout'), {
            'checkout_nonce': nonce2,
            'order_type': 'personal',
            'customer_name': 'سالم المغترب',
            'customer_phone': '966501112223',
            'shipping_city': self.zone.id,
            'shipping_address': 'صنعاء - شارع حدة',
            'payment_method': self.sa_bank.id,
            'payment_currency_selected': 'YER',
            'payment_reference_no': 'REF-SA-OK',
        })
        self.assertEqual(res_ok.status_code, 302)
        order = Order.objects.get(payment_reference_no='REF-SA-OK')
        self.assertEqual(order.payment_currency_selected, 'SAR')
        self.assertEqual(order.amount_due_in_payment_currency, order.total_sar)

    def test_4_effective_price_filtering_and_sorting_with_catalog_filters(self):
        # حتى لو احتفظ الحقل المرجعي price_yer بقيمة قديمة (10000)، يجب أن تعتمد الفلترة والترتيب على السعر المعروض للدرجات
        self.graded_perfume.price_master_yer = Decimal('40000.00')
        self.graded_perfume.save()

        # فلتر السعر بالريال السعودي (70..80 ر.س = 37,100..42,400 ر.ي) وفلتر الجنس وعداد الفلاتر
        sess = self.client.session
        sess['active_currency'] = 'SAR'
        sess.save()
        res = self.client.get(reverse('store:product_list'), {
            'category': 'perfumes',
            'min_price': '70',
            'max_price': '80',
            'gender': 'men',
        })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context['gender_filter'], 'men')
        self.assertEqual(res.context['active_filters_count'], 2)
        self.assertIn(self.graded_perfume, list(res.context['products']))

        # التحقق من الترتيب حسب السعر الفعلي (من الأقل للأعلى: 40000 قبل 50000 رغم أن price_yer للأول أكبر لو حُدثت)
        higher_perfume = Product.objects.create(
            category=self.cat_perfumes,
            name_ar='عطر أغلى رجالي',
            slug='higher-perfume',
            price_yer=Decimal('20000.00'),
            has_grades=True,
            price_master_yer=Decimal('50000.00'),
            price_original_yer=Decimal('95000.00'),
            stock_quantity=5,
            is_active=True,
        )
        res_sorted = self.client.get(reverse('store:product_list'), {
            'category': 'perfumes',
            'sort': 'price_low',
        })
        sorted_ids = [p.id for p in res_sorted.context['products']]
        self.assertLess(sorted_ids.index(self.graded_perfume.id), sorted_ids.index(higher_perfume.id))

    def test_5_gift_bundle_detail_stock_and_savings(self):
        res_ok = self.client.get(reverse('store:gift_bundle_detail', kwargs={'slug': self.bundle.slug}))
        self.assertEqual(res_ok.status_code, 200)
        self.assertTrue(res_ok.context['is_bundle_available'])
        self.assertGreater(res_ok.context['savings_yer'], Decimal('0'))

        # تقليل مخزون الساعة لـ 1 بينما الباقة تتطلب 2 -> تصبح غير متاحة
        self.watch.stock_quantity = 1
        self.watch.save()
        res_oos = self.client.get(reverse('store:gift_bundle_detail', kwargs={'slug': self.bundle.slug}))
        self.assertFalse(res_oos.context['is_bundle_available'])
        self.assertIn(self.bundle_item_watch.id, res_oos.context['unavailable_item_ids'])
        self.assertContains(res_oos, 'غير متوفرة مؤقتاً')

    def test_6_reorder_bundle_quantity_stock_cap_and_canonical_key(self):
        # مخزون الساعة = 4 وكل باقة تحتاج 2 => الحد الأقصى للباقات 2
        order = Order.objects.create(
            order_number='BV-REORDER-BIZ1',
            user=self.user,
            customer_name='عميل',
            customer_phone='777123123',
            shipping_city='صنعاء',
            shipping_address='حدة',
            subtotal_yer=Decimal('215000.00'),
            total_yer=Decimal('215000.00'),
            total_sar=Decimal('406.00'),
            exchange_rate_applied=Decimal('530.00'),
            stock_deducted=True,
        )
        OrderItem.objects.create(
            order=order,
            bundle=self.bundle,
            product_name=self.bundle.title_ar,
            unit_price_yer=self.bundle.price_yer,
            quantity=2,
            total_price_yer=self.bundle.price_yer * 2,
        )
        OrderItem.objects.create(
            order=order,
            product=self.graded_perfume,
            product_name=self.graded_perfume.name_ar,
            variant_info='ماستر (طبق الأصل)',
            unit_price_yer=Decimal('45000.00'),
            quantity=1,
            total_price_yer=Decimal('45000.00'),
        )

        self.client.login(username='biz_customer', password='Password123!')
        # إضافة المنتج مسبقاً عبر cart_add للتحقق من توحيد المفتاح
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.graded_perfume.id,
            'quantity': 1,
            'grade': 'master',
        })
        res_reorder = self.client.post(reverse('store:reorder', kwargs={'order_number': order.order_number}))
        self.assertEqual(res_reorder.status_code, 302)

        cart = self.client.session.get('cart', {})
        self.assertEqual(cart[f'bundle_{self.bundle.id}']['quantity'], 2)
        # المنتج اندمج في نفس السطر بدلاً من التكرار
        master_key = f'{self.graded_perfume.id}_master'
        self.assertEqual(cart[master_key]['quantity'], 2)
        non_bundle_lines = [
            k for k, v in cart.items()
            if not v.get('is_bundle') and v.get('product_id') == self.graded_perfume.id
        ]
        self.assertEqual(len(non_bundle_lines), 1)

        # إعادة الطلب مرة ثانية يجب ألا تتجاوز الحد الأقصى لمخزون الساعة للباقة (2)
        self.client.post(reverse('store:reorder', kwargs={'order_number': order.order_number}))
        cart_after = self.client.session.get('cart', {})
        self.assertEqual(cart_after[f'bundle_{self.bundle.id}']['quantity'], 2)

    def test_7_normalize_product_grade_fallback(self):
        partial_graded = Product.objects.create(
            category=self.cat_perfumes,
            name_ar='عطر أصلي فقط',
            slug='original-only-perfume',
            price_yer=Decimal('80000.00'),
            has_grades=True,
            price_original_yer=Decimal('80000.00'),
            price_master_yer=None,
            stock_quantity=3,
            is_active=True,
        )
        eff_grade, label, price = _normalize_product_grade(partial_graded, 'master')
        self.assertEqual(eff_grade, 'original')
        self.assertEqual(label, 'أصلي 100%')
        self.assertEqual(price, Decimal('80000.00'))

    def test_8_gift_bundle_inline_preservation(self):
        # محاكاة تعديل باقة عبر لوحة الإدارة وإضافة منتج عبر Inline دون تحديده في bundle_products
        extra_prod = Product.objects.create(
            category=self.cat_watches,
            name_ar='ساعة إضافية',
            slug='extra-watch',
            price_yer=Decimal('20000.00'),
            stock_quantity=3,
            is_active=True,
        )
        self.client.force_login(self.staff_user)
        change_url = reverse('admin:store_giftbundle_change', args=[self.bundle.id])
        post_data = {
            'title_ar': self.bundle.title_ar,
            'title_en': '',
            'slug': self.bundle.slug,
            'subtitle': '',
            'description': '',
            'cover_image_url_fallback': '',
            'price_yer': '85000.00',
            'compare_at_price_yer': '',
            'bundle_products': [str(self.graded_perfume.id), str(self.watch.id)],
            'includes_luxury_packaging': 'on',
            'includes_gift_card': 'on',
            'is_active': 'on',
            'is_featured': 'on',
            'display_order': '0',
            'items-TOTAL_FORMS': '3',
            'items-INITIAL_FORMS': '2',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-id': str(self.bundle_item_perfume.id),
            'items-0-bundle': str(self.bundle.id),
            'items-0-product': str(self.graded_perfume.id),
            'items-0-grade': 'master',
            'items-0-quantity': '1',
            'items-0-custom_note': '',
            'items-0-display_order': '1',
            'items-1-id': str(self.bundle_item_watch.id),
            'items-1-bundle': str(self.bundle.id),
            'items-1-product': str(self.watch.id),
            'items-1-grade': 'standard',
            'items-1-quantity': '2',
            'items-1-custom_note': '',
            'items-1-display_order': '2',
            'items-2-id': '',
            'items-2-bundle': str(self.bundle.id),
            'items-2-product': str(extra_prod.id),
            'items-2-grade': 'standard',
            'items-2-quantity': '1',
            'items-2-custom_note': '',
            'items-2-display_order': '3',
        }
        res_admin = self.client.post(change_url, post_data, follow=True)
        self.assertEqual(res_admin.status_code, 200)
        self.assertTrue(GiftBundleItem.objects.filter(bundle=self.bundle, product=extra_prod).exists())

    def test_9_order_invoice_sheet_formats_sar_without_decimal(self):
        order = Order.objects.create(
            order_number='BV-INV-SAR01',
            customer_name='فهد',
            customer_phone='777000999',
            shipping_city='صنعاء',
            shipping_address='الستين',
            subtotal_yer=Decimal('23850.00'),
            total_yer=Decimal('23850.00'),
            total_sar=Decimal('45.00'),
            exchange_rate_applied=Decimal('530.00'),
        )
        html = render_to_string(
            'store/includes/order_invoice_sheet.html',
            {'order': order, 'store_settings': self.settings},
        )
        self.assertIn('(المعادل بالسعودي: 45 ر.س)', html)
        self.assertNotIn('45.0', html)
