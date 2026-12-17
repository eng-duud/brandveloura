import io
import json
import os
import subprocess
import sys
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.robotparser import RobotFileParser

from django.conf import settings as django_settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from store.admin import OrderAdmin, SimplifiedUserAdmin
from store.cache_backend import (
    ResilientRedisCache,
    get_circuit_breaker_state,
    inspect_redis_health,
    reset_backend_metrics,
    reset_circuit_breakers,
)
from store.cache_service import cache_get_or_set_safe, reset_service_metrics
from store.controllers.cart import check_and_expire_cart
from store.controllers.pwa_seo import custom_500_view
from store.models import (
    Category,
    GiftBundle,
    GiftBundleItem,
    HeroBanner,
    Notification,
    Order,
    OrderItem,
    PaymentAccount,
    Product,
    ShippingZone,
    StoreSettings,
    UserProfile,
    WebPushSubscription,
)


def _make_valid_jpeg(name='receipt.jpg'):
    buf = io.BytesIO()
    Image.new('RGB', (12, 12), color='pink').save(buf, format='JPEG')
    buf.seek(0)
    return SimpleUploadedFile(name, buf.read(), content_type='image/jpeg')


class Phase0SecurityXSSAndAdminLeakTests(TestCase):
    """C1, C2, H7: التحقق من إغلاق ثغرات XSS وتسريبات مسار الإدارة السري واستضافة html2canvas محلياً"""

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.settings = StoreSettings.get_settings()
        self.settings.yer_per_sar = Decimal('530.00')
        self.settings.save()

        self.customer = User.objects.create_user(
            username='xss_buyer',
            email='xss_buyer@example.com',
            password='Password123!',
            first_name='المشتري',
        )
        self.staff = User.objects.create_user(
            username='xss_staff',
            email='xss_staff@example.com',
            password='Password123!',
            is_staff=True,
        )

    def test_order_success_and_account_gift_share_neutralize_stored_xss(self):
        xss_payload = "');alert('xss_p0');//\"<img src=x onerror=alert(1)>"
        order = Order.objects.create(
            order_number='BV-XSS-GIFT-01',
            user=self.customer,
            customer_name='المشتري',
            customer_phone='771112223',
            shipping_city='صنعاء',
            shipping_address='حدة',
            subtotal_yer=Decimal('30000.00'),
            total_yer=Decimal('32000.00'),
            total_sar=Decimal('61.00'),
            exchange_rate_applied=Decimal('530.00'),
            is_gift=True,
            recipient_name=xss_payload,
            recipient_phone='779998887',
            gift_card_sender='المرسل',
            gift_card_recipient=xss_payload,
            gift_card_message='مبروك',
        )

        self.client.force_login(self.customer)
        res_success = self.client.get(reverse('store:order_success', kwargs={'order_number': order.order_number}))
        self.assertEqual(res_success.status_code, 200)
        html_success = res_success.content.decode('utf-8')
        self.assertIn('shareGiftCardFromEl(this)', html_success)
        self.assertNotIn("onclick=\"shareGiftCard('", html_success)
        self.assertNotIn("alert('xss_p0')", html_success)
        self.assertNotIn('<img src=x onerror=alert(1)>', html_success)
        # إصلاح زر مشاركة الفاتورة لعدم استدعاء copyGiftLink خطأً
        self.assertIn('copyOrderReference', html_success)
        self.assertNotIn("copyGiftLink('{{ order.order_number }}')", html_success)
        self.assertNotIn(f"copyGiftLink('{order.order_number}')", html_success)

        res_account = self.client.get(reverse('store:account_profile'))
        self.assertEqual(res_account.status_code, 200)
        html_account = res_account.content.decode('utf-8')
        self.assertIn('shareGiftCardFromEl(this)', html_account)
        self.assertNotIn("onclick=\"shareGiftCard('", html_account)
        self.assertNotIn("alert('xss_p0')", html_account)
        self.assertNotIn('<img src=x onerror=alert(1)>', html_account)

    def test_hero_banner_and_notification_reject_unsafe_urls(self):
        unsafe_urls = [
            'javascript:alert(1)',
            'JAVASCRIPT:void(0)',
            '  javascript:alert(1)  ',
            'data:text/html,<script>alert(1)</script>',
            'vbscript:msgbox(1)',
            '//evil.example.com/phish',
            '\\\\evil.example.com\\phish',
            'https://brandveloura.com/ok\nX-Inject: 1',
        ]
        for bad_url in unsafe_urls:
            banner = HeroBanner(title='عرض', link_type='custom', button_link=bad_url, custom_url=bad_url)
            with self.assertRaises(ValidationError, msg=f"HeroBanner accepted unsafe URL: {bad_url}"):
                banner.clean()
            banner.save()
            banner.refresh_from_db()
            self.assertEqual(banner.button_link, '/products/', msg=f"HeroBanner.save failed to sanitize button_link: {bad_url}")
            self.assertEqual(banner.custom_url, '', msg=f"HeroBanner.save failed to sanitize custom_url: {bad_url}")

            notif = Notification(recipient=self.customer, title='تنبيه', message='نص', link=bad_url)
            with self.assertRaises(ValidationError, msg=f"Notification.link accepted unsafe URL: {bad_url}"):
                notif.clean()
            notif.save()
            notif.refresh_from_db()
            self.assertEqual(notif.link, '', msg=f"Notification.save failed to sanitize: {bad_url}")

        # الروابط الآمنة يجب قبولها وحفظها دون تغيير
        for safe_url in ['/perfumes/', 'https://brandveloura.com/gifts/', 'http://brandveloura.com/watches/']:
            banner_ok = HeroBanner(title='عرض آمن', link_type='custom', button_link=safe_url, custom_url=safe_url)
            banner_ok.clean()
            banner_ok.save()
            self.assertEqual(banner_ok.button_link, safe_url)

            notif_ok = Notification(recipient=self.customer, title='آمن', message='نص', link=safe_url)
            notif_ok.clean()
            notif_ok.save()
            self.assertEqual(notif_ok.link, safe_url)

    def test_storefront_js_sw_js_gift_builder_and_local_html2canvas(self):
        base_dir = Path(django_settings.BASE_DIR)

        # 1. Service Worker خالٍ من مسار الإدارة ويحتوي sanitizeSwUrl
        sw_res = self.client.get('/sw.js')
        self.assertEqual(sw_res.status_code, 200)
        sw_text = sw_res.content.decode('utf-8')
        self.assertIn('sanitizeSwUrl', sw_text)
        self.assertNotIn('__ADMIN_PREFIX__', sw_text)
        configured_admin = os.getenv('DJANGO_ADMIN_URL', 'admin').strip().strip('/')
        if configured_admin and configured_admin != 'admin':
            self.assertNotIn(configured_admin, sw_text)

        # 2. storefront.js يحتوي sanitizeNavigationUrl
        storefront_js = (base_dir / 'static' / 'js' / 'storefront.js').read_text(encoding='utf-8')
        self.assertIn('sanitizeNavigationUrl', storefront_js)

        # 3. gift_builder.html خالٍ من innerHTML الديناميكي في المعاينة وشريط الصور
        gift_builder_tpl = (base_dir / 'templates' / 'store' / 'gift_builder.html').read_text(encoding='utf-8')
        self.assertNotIn('trayAvatars.innerHTML', gift_builder_tpl)
        self.assertNotIn('listEl.innerHTML', gift_builder_tpl)

        # 4. استضافة html2canvas محلياً في القوالب الثلاثة بدون CDN خارجي
        local_vendor = base_dir / 'static' / 'vendor' / 'html2canvas.min.js'
        self.assertTrue(local_vendor.exists() and local_vendor.stat().st_size > 100_000)
        for rel_tpl in [
            'templates/store/order_success.html',
            'templates/store/auth/account.html',
            'templates/store/print_invoice.html',
        ]:
            tpl_text = (base_dir / rel_tpl).read_text(encoding='utf-8')
            self.assertIn("vendor/html2canvas.min.js", tpl_text, msg=f"Missing local html2canvas in {rel_tpl}")
            self.assertNotIn('cdnjs.cloudflare.com', tpl_text, msg=f"External CDN remains in {rel_tpl}")
            self.assertNotIn('cdn.jsdelivr.net', tpl_text, msg=f"External CDN remains in {rel_tpl}")

    def test_secret_admin_url_not_leaked_via_print_routes_or_tracked_docs(self):
        order = Order.objects.create(
            order_number='BV-ADMINLEAK-01',
            customer_name='عميل',
            customer_phone='771000111',
            shipping_city='صنعاء',
            shipping_address='حدة',
            subtotal_yer=Decimal('20000.00'),
            total_yer=Decimal('22000.00'),
            total_sar=Decimal('42.00'),
            exchange_rate_applied=Decimal('530.00'),
            is_gift=True,
            recipient_name='المستلم',
            recipient_phone='772000222',
        )

        # مسارات /admin/order/... القديمة يجب أن تعيد 404 ولا تكشف المسار السري في Location
        configured_admin = os.getenv('DJANGO_ADMIN_URL', 'admin').strip().strip('/')
        for legacy_path in [
            f'/admin/order/{order.id}/print-invoice/',
            f'/admin/order/{order.id}/print-gift-card/',
            f'/admin/order/{order.id}/print-recipient-slip/',
        ]:
            res_anon = self.client.get(legacy_path)
            self.assertEqual(res_anon.status_code, 404, msg=f"Legacy route did not 404: {legacy_path}")
            self.assertEqual(res_anon.get('Location', ''), '')
            if configured_admin and configured_admin != 'admin':
                self.assertNotIn(configured_admin, res_anon.content.decode('utf-8', errors='ignore'))

            self.client.force_login(self.customer)
            res_cust = self.client.get(legacy_path)
            self.assertEqual(res_cust.status_code, 404)
            self.client.logout()

        # المسارات الجديدة تحت OrderAdmin تعمل للمشرفين وتمنع غير المصرح لهم
        for url_name in [
            'admin:store_order_print_invoice',
            'admin:store_order_print_gift_card',
            'admin:store_order_print_recipient_slip',
        ]:
            admin_print_url = reverse(url_name, kwargs={'order_id': order.id})
            res_anon_new = self.client.get(admin_print_url)
            self.assertEqual(res_anon_new.status_code, 302)

            self.client.force_login(self.customer)
            res_cust_new = self.client.get(admin_print_url)
            self.assertEqual(res_cust_new.status_code, 302)

            self.client.force_login(self.staff)
            res_staff_new = self.client.get(admin_print_url)
            self.assertEqual(res_staff_new.status_code, 200)
            self.client.logout()

        # التحقق من خلو ملفات التوثيق المتتبَّعة و .env.example من المسار المسرب سابقاً
        base_dir = Path(django_settings.BASE_DIR)
        for doc_rel in [
            'README.md',
            'SECURITY_AUDIT_REPORT.md',
            'PRODUCTION_READINESS_REPORT.md',
            'PERFORMANCE_AUDIT_REPORT.md',
            'ADMIN_PANEL_ACTION_AUDIT.md',
            'docs/reviews/2026-11-17-code-review-report-ar.md',
            '.env.example',
        ]:
            doc_path = base_dir / doc_rel
            if doc_path.exists():
                content = doc_path.read_text(encoding='utf-8')
                self.assertNotIn('cpanel-0x110', content, msg=f"Leaked admin path found in {doc_rel}")


class Phase0RedisCircuitBreakerTests(TestCase):
    """H1: التحقق من Circuit Breaker لـ Redis وإلغاء تضخيم المهلة (7×)"""

    def setUp(self):
        reset_backend_metrics()
        reset_service_metrics()

    def tearDown(self):
        reset_backend_metrics()
        reset_service_metrics()

    def test_circuit_breaker_opens_after_two_failures_and_recovers_after_cooldown(self):
        backend = ResilientRedisCache('redis://127.0.0.1:6379/0', {'KEY_PREFIX': 'p0_cb_test'})
        fake_now = [1000.0]

        with patch('store.cache_backend.time.monotonic', side_effect=lambda: fake_now[0]):
            # فشلان متتاليان يفتحان الدائرة
            with patch('django.core.cache.backends.redis.RedisCache.get', side_effect=TimeoutError('slow redis')) as mock_get:
                self.assertEqual(backend.get('k1', 'fb'), 'fb')
                self.assertTrue(backend.last_op_failed)
                self.assertFalse(backend.is_circuit_open())
                self.assertEqual(mock_get.call_count, 1)

                self.assertEqual(backend.get('k2', 'fb'), 'fb')
                self.assertTrue(backend.last_op_failed)
                self.assertTrue(backend.is_circuit_open())
                self.assertEqual(mock_get.call_count, 2)

                # أثناء فتح الدائرة: 0 اتصالات فعلية بـ Redis لجميع العمليات
                for _ in range(5):
                    self.assertEqual(backend.get('k3', 'fb'), 'fb')
                    self.assertFalse(backend.add('k3', 'v3'))
                    self.assertIsNone(backend.incr('k3'))
                    self.assertFalse(backend.delete('k3'))
                self.assertEqual(mock_get.call_count, 2)

            state = get_circuit_breaker_state('p0_cb_test')
            self.assertEqual(state['state'], 'open')

            # بعد انتهاء فترة التهدئة (20 ثانية): يسمح بمحاولة فحص واحدة (half-open) ثم تغلق الدائرة عند النجاح
            fake_now[0] += 25.0
            with patch('django.core.cache.backends.redis.RedisCache.get', return_value='healthy_val') as mock_recover:
                self.assertEqual(backend.get('k4', 'fb'), 'healthy_val')
                self.assertFalse(backend.last_op_failed)
                self.assertFalse(backend.is_circuit_open())
                self.assertEqual(mock_recover.call_count, 1)

            state_after = get_circuit_breaker_state('p0_cb_test')
            self.assertEqual(state_after['state'], 'closed')
            self.assertEqual(state_after['consecutive_failures'], 0)

            # ValueError في incr (مفتاح غير موجود في Redis سليم) لا يجب أن يفتح الدائرة
            with patch('django.core.cache.backends.redis.RedisCache.incr', side_effect=ValueError('Key not found')):
                with self.assertRaises(ValueError):
                    backend.incr('missing_counter')
                with self.assertRaises(ValueError):
                    backend.incr('missing_counter')
            self.assertFalse(backend.is_circuit_open())

    def test_cache_get_or_set_safe_no_7x_amplification_on_redis_failure(self):
        backend = ResilientRedisCache('redis://127.0.0.1:6379/0', {'KEY_PREFIX': 'p0_amp_test'})

        # الحالة 1: فشل القراءة الأولى -> لا يدخل حلقة القفل ولا يكتب في الكاش (اتصال 1 فقط بدلاً من 7)
        with patch('store.cache_service._get_backend', return_value=backend):
            with (
                patch('django.core.cache.backends.redis.RedisCache.get', side_effect=TimeoutError('timeout')) as m_get,
                patch('django.core.cache.backends.redis.RedisCache.add', side_effect=TimeoutError('timeout')) as m_add,
                patch('django.core.cache.backends.redis.RedisCache.set', side_effect=TimeoutError('timeout')) as m_set,
            ):
                val = cache_get_or_set_safe('amp_key_1', lambda: 'db_result', timeout=60)
                self.assertEqual(val, 'db_result')
                self.assertEqual(m_get.call_count, 1)
                self.assertEqual(m_add.call_count, 0)
                self.assertEqual(m_set.call_count, 0)

        reset_circuit_breakers()

        # الحالة 2: القراءة الأولى ترجع miss ثم يفشل cache_add -> يسقط فوراً للقاعدة دون حلقة 4×
        with patch('store.cache_service._get_backend', return_value=backend):
            with (
                patch('django.core.cache.backends.redis.RedisCache.get', side_effect=lambda k, default=None, version=None: default) as m_get,
                patch('django.core.cache.backends.redis.RedisCache.add', side_effect=TimeoutError('timeout')) as m_add,
                patch('django.core.cache.backends.redis.RedisCache.set', side_effect=TimeoutError('timeout')) as m_set,
            ):
                val = cache_get_or_set_safe('amp_key_2', lambda: 'db_result_2', timeout=60)
                self.assertEqual(val, 'db_result_2')
                self.assertEqual(m_get.call_count, 1)
                self.assertEqual(m_add.call_count, 1)
                self.assertEqual(m_set.call_count, 0)

        # inspect_redis_health يجب أن يعيد حالة circuit_breaker
        health = inspect_redis_health()
        self.assertIn('circuit_breaker', health)


class Phase0PricingCurrencyStockAndDeliverySlipTests(TestCase):
    """H4, H5 وسند التسليم: سلامة المخزون، الكاش، التسعير، عملة BOTH، وسند المندوب"""

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.settings = StoreSettings.get_settings()
        self.settings.yer_per_sar = Decimal('500.00')
        self.settings.gift_wrapping_fee_yer = Decimal('2000.00')
        self.settings.save()

        self.cat = Category.objects.create(name_ar='عطور', slug='p0-perfumes', category_type='perfumes')
        self.product = Product.objects.create(
            category=self.cat,
            name_ar='عطر عود فيلورا',
            slug='p0-oud-veloura',
            brand_name='Veloura',
            price_yer=Decimal('30000.00'),
            has_grades=False,
            price_original_yer=Decimal('99000.00'),  # قيمة قديمة متروكة رغم إيقاف الدرجات
            price_master_yer=Decimal('45000.00'),
            stock_quantity=10,
            is_active=True,
        )
        self.bundle = GiftBundle.objects.create(
            title_ar='باقة ملكية بتغليف مجاني',
            slug='p0-free-wrap-bundle',
            price_yer=Decimal('50000.00'),
            includes_luxury_packaging=True,
            is_active=True,
        )
        GiftBundleItem.objects.create(bundle=self.bundle, product=self.product, grade='standard', quantity=1)

        self.zone = ShippingZone.objects.create(city_name='صنعاء', delivery_fee_yer=Decimal('2000.00'), is_active=True)
        self.pay_sar = PaymentAccount.objects.create(
            provider_name='مصرف الراجحي',
            account_holder_name='فيلورا',
            account_number='SA111',
            currency='SAR',
            bank_country='SA',
            display_order=1,
            is_active=True,
        )
        self.pay_both = PaymentAccount.objects.create(
            provider_name='بنك الكريمي',
            account_holder_name='فيلورا',
            account_number='YE222',
            currency='BOTH',
            bank_country='YE',
            display_order=2,
            is_active=True,
        )
        self.pay_cod = PaymentAccount.objects.create(
            provider_name='الدفع عند الاستلام',
            account_holder_name='المندوب',
            account_number='COD',
            currency='YER',
            bank_country='YE',
            is_cod=True,
            display_order=3,
            is_active=True,
        )
        self.staff = User.objects.create_user(
            username='p0_staff',
            email='p0_staff@example.com',
            password='Password123!',
            is_staff=True,
        )
        self.superuser = User.objects.create_superuser(
            username='p0_super',
            email='p0_super@example.com',
            password='Password123!',
        )

    def test_order_cancellation_restore_stock_never_double_restores(self):
        self.product.stock_quantity = 8
        self.product.save(update_fields=['stock_quantity'])

        order = Order.objects.create(
            order_number='BV-STOCK-DOUBLE-01',
            customer_name='عميل',
            customer_phone='771234567',
            shipping_city='صنعاء',
            shipping_address='حدة',
            subtotal_yer=Decimal('60000.00'),
            total_yer=Decimal('62000.00'),
            total_sar=Decimal('124.00'),
            exchange_rate_applied=Decimal('500.00'),
            status='pending_verification',
            stock_deducted=True,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name_ar,
            unit_price_yer=Decimal('30000.00'),
            quantity=2,
            total_price_yer=Decimal('60000.00'),
        )

        # السيناريو الخطر: تعيين cancelled ثم استدعاء restore_stock() ثم save() -> يجب أن يعود المخزون مرة واحدة فقط (10 وليس 12)
        order.status = 'cancelled'
        self.assertTrue(order.restore_stock())
        order.save()
        self.product.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertFalse(order.stock_deducted)

        # استدعاء إضافي لـ restore_stock لا يضيف شيئاً
        self.assertFalse(order.restore_stock())
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)

        # إعادة تفعيل الطلب تخصم 2 مرة واحدة فقط
        order.status = 'processing'
        order.save()
        self.product.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 8)
        self.assertTrue(order.stock_deducted)

        # الإلغاء عبر update_fields=['status'] وحده يسترجع المخزون ويحدث stock_deducted
        order.status = 'cancelled'
        order.save(update_fields=['status'])
        order.restore_stock()  # استدعاء لاحق لا يضاعف الاسترجاع
        self.product.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 10)
        self.assertFalse(order.stock_deducted)

    def test_order_admin_disables_physical_deletion(self):
        admin_instance = OrderAdmin(Order, AdminSite())
        rf = RequestFactory()
        req = rf.get('/admin/store/order/')
        req.user = self.superuser
        self.assertFalse(admin_instance.has_delete_permission(req))
        actions = admin_instance.get_actions(req)
        self.assertNotIn('delete_selected', actions)

    def test_product_stock_signal_invalidates_cache_on_sellout_and_restock(self):
        with patch('store.signals.invalidate_product_cache') as mock_inv:
            # 10 -> 9: لا حاجة لإبطال الكاش
            with self.captureOnCommitCallbacks(execute=True):
                self.product.stock_quantity = 9
                self.product.save(update_fields=['stock_quantity'])
            self.assertEqual(mock_inv.call_count, 0)

            # 9 -> 0 (نفاد): يجب إبطال الكاش
            with self.captureOnCommitCallbacks(execute=True):
                self.product.stock_quantity = 0
                self.product.save(update_fields=['stock_quantity'])
            self.assertEqual(mock_inv.call_count, 1)

            # 0 -> 5 (إعادة توريد): يجب إبطال الكاش فوراً حتى يظهر المنتج متوفراً
            with self.captureOnCommitCallbacks(execute=True):
                self.product.stock_quantity = 5
                self.product.save(update_fields=['stock_quantity'])
            self.assertEqual(mock_inv.call_count, 2)

    def test_free_bundle_wrapping_zero_fee_has_grades_guard_and_live_cart_prices(self):
        # 1. منتج has_grades=False مع قيمة قديمة في price_original_yer يجب أن يُسعّر بـ price_yer (30,000 وليس 99,000)
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.product.id,
            'quantity': 1,
            'grade': 'original',
        })
        cart = self.client.session.get('cart', {})
        item = next(iter(cart.values()))
        self.assertEqual(Decimal(str(item['price_yer'])), Decimal('30000.00'))

        # تحديث السعر في قاعدة البيانات -> السلة والشحن يعرضان السعر الحي فوراً
        self.product.price_yer = Decimal('34000.00')
        self.product.save()
        res_cart = self.client.get(reverse('store:cart_view'))
        cart_html = res_cart.content.decode('utf-8')
        self.assertTrue('34000' in cart_html or '34,000' in cart_html)
        self.assertNotIn('30000', cart_html)
        res_ship = self.client.get(reverse('store:get_shipping_fee'), {'shipping_city': self.zone.id})
        self.assertContains(res_ship, '36000')  # 34000 + 2000 shipping

        # gift_calculate يحترم has_grades=False (34,000 وليس 99,000)
        res_live = self.client.post(reverse('store:gift_calculate'), {
            'perfume_id': str(self.product.id),
            'perfume_grade': 'original',
            'is_luxury_gift_wrapping': 'false',
        })
        self.assertEqual(res_live.status_code, 200)
        self.assertEqual(res_live.context['total_yer'], Decimal('34000.00'))

        # 2. رسوم تغليف 0.00 الصريحة لا تُستبدل بـ 2500.00
        self.settings.gift_wrapping_fee_yer = Decimal('0.00')
        self.settings.save()
        res_zero = self.client.post(reverse('store:gift_calculate'), {
            'perfume_id': str(self.product.id),
            'perfume_grade': 'original',
            'is_luxury_gift_wrapping': 'true',
        })
        self.assertEqual(res_zero.status_code, 200)
        self.assertEqual(res_zero.context['total_yer'], Decimal('34000.00'))

        # 3. باقة شاملة للتغليف المجاني (includes_luxury_packaging=True) لا تُحتسب عليها رسوم تغليف إضافية
        self.settings.gift_wrapping_fee_yer = Decimal('2500.00')
        self.settings.save()
        res_bundle_live = self.client.post(reverse('store:gift_calculate'), {
            'bundle_id': str(self.bundle.id),
            'is_luxury_gift_wrapping': 'true',
        })
        self.assertEqual(res_bundle_live.status_code, 200)
        self.assertEqual(res_bundle_live.context['total_yer'], Decimal('50000.00'))

        # إضافة الباقة للسلة -> get_shipping_fee و checkout لا يضيفان رسوم التغليف
        self.client.post(reverse('store:gift_bundle_order_direct', kwargs={'slug': self.bundle.slug}))
        res_ship_bundle = self.client.get(reverse('store:get_shipping_fee'), {
            'shipping_city': self.zone.id,
            'order_type': 'gift',
            'is_gift': 'true',
            'is_luxury_gift_wrapping': 'true',
        })
        self.assertNotIn('2500', res_ship_bundle.content.decode('utf-8'))

        res_co_get = self.client.get(reverse('store:checkout'))
        self.assertEqual(res_co_get.status_code, 200)
        nonce = self.client.session.get('checkout_nonce')
        res_co_post = self.client.post(reverse('store:checkout'), {
            'checkout_nonce': nonce,
            'order_type': 'gift',
            'is_gift': 'true',
            'is_luxury_gift_wrapping': 'true',
            'customer_name': 'عميل الباقة',
            'customer_phone': '771112233',
            'recipient_name': 'المستلم',
            'recipient_phone': '772223344',
            'shipping_city': self.zone.id,
            'shipping_address': 'صنعاء',
            'payment_method': self.pay_both.id,
            'payment_currency_selected': 'YER',
            'payment_reference_no': 'REF-FREE-WRAP',
        })
        self.assertEqual(res_co_post.status_code, 302)
        order = Order.objects.latest('created_at')
        self.assertEqual(order.gift_wrapping_fee_yer, Decimal('0.00'))

    def test_checkout_template_supports_both_currency_account_cleanly(self):
        self.client.post(reverse('store:cart_add'), {'product_id': self.product.id, 'quantity': 1})
        res = self.client.get(reverse('store:checkout'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')
        self.assertIn('data-currency="BOTH"', html)
        self.assertIn('setBothMethodCurrency', html)
        self.assertIn('data-both-curr="YER"', html)
        self.assertIn('data-both-curr="SAR"', html)
        self.assertNotIn('innerHTML.includes', html)

    def test_print_recipient_slip_payment_banner_truthfulness(self):
        self.client.force_login(self.staff)
        base_kwargs = dict(
            customer_name='المرسل',
            customer_phone='771111111',
            shipping_city='صنعاء',
            shipping_address='حدة',
            subtotal_yer=Decimal('30000.00'),
            total_yer=Decimal('32000.00'),
            total_sar=Decimal('64.00'),
            exchange_rate_applied=Decimal('500.00'),
            is_gift=True,
            recipient_name='المستلم',
            recipient_phone='772222222',
        )

        # 1. غير COD ومؤكد الدفع -> يطبع تم التحقق من السداد مسبقاً
        ord_paid = Order.objects.create(
            order_number='BV-SLIP-PAID',
            payment_method=self.pay_both,
            payment_method_name=self.pay_both.provider_name,
            status='payment_verified',
            **base_kwargs,
        )
        res_paid = self.client.get(reverse('admin:store_order_print_recipient_slip', kwargs={'order_id': ord_paid.id}))
        self.assertContains(res_paid, 'تم التحقق من سداد قيمة هذه الشحنة مسبقاً بالكامل')

        # 2. الدفع عند الاستلام (COD) -> يمنع طباعة تم السداد مسبقاً ويحذر المندوب لتحصيل المبلغ
        ord_cod = Order.objects.create(
            order_number='BV-SLIP-COD',
            payment_method=self.pay_cod,
            payment_method_name=self.pay_cod.provider_name,
            status='processing',
            **base_kwargs,
        )
        res_cod = self.client.get(reverse('admin:store_order_print_recipient_slip', kwargs={'order_id': ord_cod.id}))
        self.assertNotContains(res_cod, 'تم التحقق من سداد قيمة هذه الشحنة مسبقاً بالكامل')
        self.assertContains(res_cod, 'الدفع عند الاستلام - COD')
        self.assertContains(res_cod, 'تحصيل المبلغ المستحق')

        # 3. بانتظار التحقق -> يمنع طباعة تم السداد مسبقاً
        ord_pending = Order.objects.create(
            order_number='BV-SLIP-PEND',
            payment_method=self.pay_both,
            payment_method_name=self.pay_both.provider_name,
            status='pending_verification',
            **base_kwargs,
        )
        res_pending = self.client.get(reverse('admin:store_order_print_recipient_slip', kwargs={'order_id': ord_pending.id}))
        self.assertNotContains(res_pending, 'تم التحقق من سداد قيمة هذه الشحنة مسبقاً بالكامل')
        self.assertContains(res_pending, 'لم يتم تأكيد سداد التحويل بعد')

        # 4. ملغي -> تحذير صريح بعدم التسليم
        ord_cancel = Order.objects.create(
            order_number='BV-SLIP-CANCEL',
            payment_method=self.pay_both,
            payment_method_name=self.pay_both.provider_name,
            status='cancelled',
            **base_kwargs,
        )
        res_cancel = self.client.get(reverse('admin:store_order_print_recipient_slip', kwargs={'order_id': ord_cancel.id}))
        self.assertNotContains(res_cancel, 'تم التحقق من سداد قيمة هذه الشحنة مسبقاً بالكامل')
        self.assertContains(res_cancel, 'هذا الطلب ملغي')


class Phase0CheckoutCartAndGiftHardeningTests(TestCase):
    """H3, H6 وحالات السلة والهدايا الحدية: Nonce, Rate Limit, Proof, Upload خارج القفل, Cart Edge Cases"""

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.settings = StoreSettings.get_settings()
        self.settings.yer_per_sar = Decimal('530.00')
        self.settings.save()

        self.cat = Category.objects.create(name_ar='عطور', slug='p0-co-cat', category_type='perfumes')
        self.product = Product.objects.create(
            category=self.cat,
            name_ar='عطر فاخر للاختبار',
            slug='p0-co-prod',
            brand_name='Veloura',
            price_yer=Decimal('25000.00'),
            stock_quantity=20,
            is_active=True,
        )
        self.zone = ShippingZone.objects.create(city_name='صنعاء', delivery_fee_yer=Decimal('2000.00'), is_active=True)
        self.pay_bank = PaymentAccount.objects.create(
            provider_name='بنك الكريمي',
            account_holder_name='فيلورا',
            account_number='123456',
            currency='YER',
            is_cod=False,
            is_active=True,
        )
        self.pay_cod = PaymentAccount.objects.create(
            provider_name='الدفع عند الاستلام',
            account_holder_name='المندوب',
            account_number='COD',
            currency='YER',
            is_cod=True,
            is_active=True,
        )
        self.bundle = GiftBundle.objects.create(
            title_ar='باقة الاختبار',
            slug='p0-co-bundle',
            price_yer=Decimal('40000.00'),
            is_active=True,
        )
        GiftBundleItem.objects.create(bundle=self.bundle, product=self.product, grade='standard', quantity=2)

    def _add_to_cart_and_get_nonce(self, qty=1):
        self.client.post(reverse('store:cart_add'), {'product_id': self.product.id, 'quantity': qty})
        self.client.get(reverse('store:checkout'))
        return self.client.session.get('checkout_nonce')

    def _valid_post_payload(self, nonce, **overrides):
        data = {
            'checkout_nonce': nonce,
            'customer_name': 'أحمد السالمي',
            'customer_phone': '771234567',
            'shipping_city': self.zone.id,
            'shipping_address': 'صنعاء - حدة',
            'payment_method': self.pay_bank.id,
            'payment_currency_selected': 'YER',
            'payment_reference_no': 'REF-P0-001',
        }
        data.update(overrides)
        return data

    def test_checkout_requires_valid_nonce_and_idempotently_handles_replay(self):
        self.client.post(reverse('store:cart_add'), {'product_id': self.product.id, 'quantity': 1})

        # بدون nonce
        res_missing = self.client.post(reverse('store:checkout'), self._valid_post_payload(''))
        self.assertEqual(res_missing.status_code, 302)
        self.assertEqual(Order.objects.count(), 0)

        # nonce مزور
        self.client.get(reverse('store:checkout'))
        res_bad = self.client.post(reverse('store:checkout'), self._valid_post_payload('forged-nonce-123'))
        self.assertEqual(res_bad.status_code, 302)
        self.assertEqual(Order.objects.count(), 0)

        # إرسال صحيح ينشئ طلباً واحداً
        nonce = self.client.session.get('checkout_nonce')
        payload = self._valid_post_payload(nonce)
        res_ok = self.client.post(reverse('store:checkout'), payload)
        self.assertEqual(res_ok.status_code, 302)
        self.assertEqual(Order.objects.count(), 1)
        order = Order.objects.first()
        expected_success_url = reverse('store:order_success', kwargs={'order_number': order.order_number})
        self.assertEqual(res_ok.url, expected_success_url)

        # إعادة إرسال نفس النموذج (double-click / network retry) بعد تفريغ السلة تعيد التوجيه لنفس الطلب دون إنشاء طلب ثانٍ
        res_replay = self.client.post(reverse('store:checkout'), payload)
        self.assertEqual(res_replay.status_code, 302)
        self.assertEqual(res_replay.url, expected_success_url)
        self.assertEqual(Order.objects.count(), 1)

    def test_checkout_survives_redis_lock_error_but_blocks_real_inflight_contention(self):
        # 1. عند تزاحم حقيقي (added=False, err=False) يُمنع التكرار
        nonce1 = self._add_to_cart_and_get_nonce()
        with patch('store.controllers.checkout._cache_add_with_status', return_value=(False, False)):
            res_busy = self.client.post(reverse('store:checkout'), self._valid_post_payload(nonce1))
            self.assertEqual(res_busy.status_code, 302)
            self.assertEqual(Order.objects.count(), 0)

        # 2. عند عطل Redis (added=False, err=True) يستمر الدفع بسلاسة ولا يتعطل المتجر
        with patch('store.controllers.checkout._cache_add_with_status', return_value=(False, True)):
            res_redis_down = self.client.post(reverse('store:checkout'), self._valid_post_payload(nonce1))
            self.assertEqual(res_redis_down.status_code, 302)
            self.assertEqual(Order.objects.count(), 1)

    @override_settings(CHECKOUT_SESSION_RATE_LIMIT=2, CHECKOUT_IP_RATE_LIMIT=10, CHECKOUT_PHONE_RATE_LIMIT=10)
    def test_checkout_rate_limiting_returns_429(self):
        for idx in range(2):
            nonce = self._add_to_cart_and_get_nonce()
            res = self.client.post(
                reverse('store:checkout'),
                self._valid_post_payload(nonce, customer_phone=f'77100000{idx}'),
            )
            self.assertEqual(res.status_code, 302)
        self.assertEqual(Order.objects.count(), 2)

        # المحاولة الثالثة في نفس الجلسة تُرفض برمز 429
        nonce3 = self._add_to_cart_and_get_nonce()
        res_429 = self.client.post(
            reverse('store:checkout'),
            self._valid_post_payload(nonce3, customer_phone='771000009'),
        )
        self.assertEqual(res_429.status_code, 429)
        self.assertEqual(Order.objects.count(), 2)

    def test_checkout_requires_payment_proof_for_non_cod_and_allows_cod(self):
        nonce = self._add_to_cart_and_get_nonce()
        # تحويل بنكي بدون رقم حوالة وبدون سند -> مرفوض
        res_no_proof = self.client.post(
            reverse('store:checkout'),
            self._valid_post_payload(nonce, payment_reference_no=''),
        )
        self.assertEqual(res_no_proof.status_code, 302)
        self.assertEqual(Order.objects.count(), 0)

        # الدفع عند الاستلام (COD) بدون رقم حوالة وسند -> مقبول
        res_cod = self.client.post(
            reverse('store:checkout'),
            self._valid_post_payload(nonce, payment_method=self.pay_cod.id, payment_reference_no=''),
        )
        self.assertEqual(res_cod.status_code, 302)
        self.assertEqual(Order.objects.count(), 1)

    def test_checkout_requires_recipient_info_for_gifts_and_validates_lengths_and_email(self):
        nonce = self._add_to_cart_and_get_nonce()

        # هدية بدون اسم/هاتف المستلم -> مرفوضة
        res_gift_missing = self.client.post(
            reverse('store:checkout'),
            self._valid_post_payload(nonce, order_type='gift', is_gift='true', recipient_name='', recipient_phone=''),
        )
        self.assertEqual(res_gift_missing.status_code, 302)
        self.assertEqual(Order.objects.count(), 0)

        # اسم يتجاوز 200 حرف -> رفض نظيف بدون 500
        res_long_name = self.client.post(
            reverse('store:checkout'),
            self._valid_post_payload(nonce, customer_name='أ' * 250),
        )
        self.assertEqual(res_long_name.status_code, 302)
        self.assertEqual(Order.objects.count(), 0)

        # بريد إلكتروني غير صالح -> رفض نظيف
        res_bad_email = self.client.post(
            reverse('store:checkout'),
            self._valid_post_payload(nonce, customer_email='invalid-email-format'),
        )
        self.assertEqual(res_bad_email.status_code, 302)
        self.assertEqual(Order.objects.count(), 0)

    def test_checkout_uploads_receipt_outside_atomic_transaction(self):
        nonce = self._add_to_cart_and_get_nonce()
        receipt = _make_valid_jpeg('outside_atomic.jpg')
        # داخل TestCase يوجد غلاف atomic خارجي للاختبار؛ نتحقق أن عمق atomic_blocks عند حفظ السند يساوي العمق الخارجي (أي خارج transaction.atomic الخاص بـ checkout)
        outer_depth = len(connection.atomic_blocks)
        observed_depths = []

        orig_save = Order.payment_receipt.field.attr_class.save

        def spy_save(field_file, name, content, save=True):
            observed_depths.append(len(connection.atomic_blocks))
            return orig_save(field_file, name, content, save=save)

        with patch.object(Order.payment_receipt.field.attr_class, 'save', new=spy_save):
            res = self.client.post(
                reverse('store:checkout'),
                self._valid_post_payload(nonce, payment_receipt=receipt, payment_reference_no=''),
            )

        self.assertEqual(res.status_code, 302)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(
            observed_depths,
            [outer_depth],
            "Receipt upload MUST run outside checkout's transaction.atomic() block",
        )

    def test_cart_edge_cases_non_int_id_hx_vals_timer_and_gift_clear(self):
        # 1. product_id غير رقمي يعيد 400 وليس 500
        res_bad_id = self.client.post(reverse('store:cart_add'), {'product_id': 'not-a-number', 'quantity': 1})
        self.assertEqual(res_bad_id.status_code, 400)
        res_neg_id = self.client.post(reverse('store:cart_add'), {'product_id': '-7', 'quantity': 1})
        self.assertEqual(res_neg_id.status_code, 400)

        # 2. مفتاح سلة يحتوي علامات اقتباس وشرطة مائلة يُشفَّر كـ JSON سليم داخل hx-vals
        weird_key = f'{self.product.id}_"bad\\key"'
        session = self.client.session
        session['cart'] = {
            weird_key: {
                'product_id': self.product.id,
                'name': self.product.name_ar,
                'brand': self.product.brand_name,
                'price_yer': 25000.0,
                'quantity': 1,
                'variant_info': '',
                'image_url': '',
            }
        }
        session['gift_data'] = {'is_gift': True, 'recipient_name': 'سارة'}
        session.save()

        res_cart = self.client.get(reverse('store:cart_view'))
        self.assertEqual(res_cart.status_code, 200)
        html_cart = res_cart.content.decode('utf-8')
        # إزالة العنصر تمسح gift_data من الجلسة
        res_rm = self.client.post(reverse('store:cart_remove'), {'item_key': weird_key})
        self.assertEqual(res_rm.status_code, 200)
        self.assertNotIn('gift_data', self.client.session)
        self.assertIn('hx-vals=', html_cart)

        # 3. تطابق شرط انتهاء المؤقت (now_ts >= expires_at) ومسح gift_data عبر مسار السلة الفعلي
        now_ts = int(time.time())
        sess = self.client.session
        sess['cart'] = {'k': {'product_id': self.product.id, 'quantity': 1, 'name': self.product.name_ar, 'price_yer': 25000.0}}
        sess['gift_data'] = {'is_gift': True}
        sess['cart_expires_at'] = now_ts
        sess.save()
        with patch('store.controllers.cart.time.time', return_value=float(now_ts)):
            res_exp = self.client.get(reverse('store:cart_view'))
        self.assertIn(res_exp.status_code, (200, 302))
        self.assertEqual(self.client.session.get('cart'), {})
        self.assertNotIn('gift_data', self.client.session)

    def test_gift_bundle_order_direct_post_only_and_stock_checked(self):
        url = reverse('store:gift_bundle_order_direct', kwargs={'slug': self.bundle.slug})
        # GET محظور (405)
        self.assertEqual(self.client.get(url).status_code, 405)

        # نفاد مخزون عنصر في الباقة يرفض الإضافة
        self.product.stock_quantity = 1  # الباقة تحتاج 2
        self.product.save(update_fields=['stock_quantity'])
        res_oos = self.client.post(url)
        self.assertEqual(res_oos.status_code, 302)
        self.assertEqual(self.client.session.get('cart', {}), {})

        # عند توفر المخزون تنجح الإضافة عبر POST
        self.product.stock_quantity = 5
        self.product.save(update_fields=['stock_quantity'])
        res_ok = self.client.post(url)
        self.assertEqual(res_ok.status_code, 302)
        self.assertIn(f'bundle_{self.bundle.id}', self.client.session.get('cart', {}))

        # قالب الشريط يستخدم نموذج POST مع bv-live-csrf-form بدلاً من رابط GET
        strip_path = Path(django_settings.BASE_DIR) / 'templates' / 'store' / 'components' / 'gift_bundles_strip.html'
        strip_tpl = strip_path.read_text(encoding='utf-8')
        self.assertIn('bv-live-csrf-form', strip_tpl)
        self.assertIn('method="post"', strip_tpl.lower())


class Phase0AuthPermissionsPrivacyAndSEOTests(TestCase):
    """H2 والمصادقة والخصوصية وSEO وصفحة 500 وإعدادات الإنتاج"""

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.settings = StoreSettings.get_settings()
        self.settings.yer_per_sar = Decimal('530.00')
        self.settings.google_client_id = 'test-client.apps.googleusercontent.com'
        self.settings.save()

        self.superuser = User.objects.create_superuser(
            username='p0_root',
            email='p0_root@example.com',
            password='RootPassword123!',
        )
        self.staff_user = User.objects.create_user(
            username='p0_limited_staff',
            email='p0_limited_staff@example.com',
            password='StaffPassword123!',
            is_staff=True,
        )
        user_perms = Permission.objects.filter(
            content_type__app_label='auth',
            content_type__model='user',
            codename__in=['view_user', 'change_user', 'delete_user'],
        )
        self.staff_user.user_permissions.set(user_perms)

        self.customer = User.objects.create_user(
            username='p0_customer',
            email='p0_customer@example.com',
            password='CustPassword123!',
        )
        UserProfile.objects.update_or_create(user=self.customer, defaults={'phone': '771234567'})

    def test_simplified_user_admin_blocks_staff_to_superuser_escalation(self):
        user_admin = SimplifiedUserAdmin(User, AdminSite())
        rf = RequestFactory()
        req = rf.get('/admin/auth/user/')
        req.user = self.staff_user

        # لا يمكن للمشرف العادي تعديل أو حذف Superuser
        self.assertFalse(user_admin.has_change_permission(req, self.superuser))
        self.assertFalse(user_admin.has_delete_permission(req, self.superuser))

        # حقول الصلاحيات للقراءة فقط لغير Superuser
        ro = user_admin.get_readonly_fields(req, self.customer)
        self.assertIn('is_superuser', ro)
        self.assertIn('is_staff', ro)

        # محاولة ترقية نفسه إلى superuser عبر POST مباشرة في Django Admin تفشل
        self.client.force_login(self.staff_user)
        change_self_url = reverse('admin:auth_user_change', args=[self.staff_user.pk])
        self.client.post(change_self_url, {
            'username': self.staff_user.username,
            'first_name': 'Escalation',
            'last_name': 'Attempt',
            'email': self.staff_user.email,
            'is_active': 'on',
            'is_staff': 'on',
            'is_superuser': 'on',
        })
        self.staff_user.refresh_from_db()
        self.assertFalse(self.staff_user.is_superuser, "Staff must NEVER escalate to superuser")

        # محاولة تعديل أو تغيير كلمة مرور الـ Superuser مباشرة تعيد 403
        change_super_url = reverse('admin:auth_user_change', args=[self.superuser.pk])
        res_super_post = self.client.post(change_super_url, {
            'username': self.superuser.username,
            'email': 'hacked@example.com',
            'is_active': 'on',
        })
        self.assertEqual(res_super_post.status_code, 403)
        self.superuser.refresh_from_db()
        self.assertEqual(self.superuser.email, 'p0_root@example.com')

        pw_super_url = reverse('admin:auth_user_password_change', args=[self.superuser.pk])
        res_super_pw = self.client.post(pw_super_url, {
            'password1': 'HackedPass123!',
            'password2': 'HackedPass123!',
        })
        self.assertEqual(res_super_pw.status_code, 403)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.check_password('RootPassword123!'))

    def test_staff_session_timeout_middleware_enforces_idle_and_absolute_limits(self):
        # دخول عميل عادي مع تذكرني -> جلسة طويلة (>= 365 يوم)
        self.client.post(reverse('store:login'), {
            'identifier': 'p0_customer@example.com',
            'password': 'CustPassword123!',
            'remember_me': 'on',
        })
        self.assertGreaterEqual(self.client.session.get_expiry_age(), 86400 * 365 - 60)
        self.client.logout()

        # دخول مشرف حتى مع remember_me -> جلسة قصيرة (<= 1800 ثانية)
        self.client.post(reverse('store:login'), {
            'identifier': 'p0_limited_staff@example.com',
            'password': 'StaffPassword123!',
            'remember_me': 'on',
        })
        self.assertLessEqual(self.client.session.get_expiry_age(), 1800)

        # تجاوز مهلة الخمول (30 دقيقة) يسجّل خروج المشرف تلقائياً
        sess = self.client.session
        sess['_staff_session_last_activity'] = int(time.time()) - 2000
        sess.save()
        self.client.get(reverse('store:home'))
        self.assertNotIn('_auth_user_id', self.client.session)

        # تجاوز المهلة المطلقة (8 ساعات) يسجّل خروج المشرف حتى لو كان نشطاً مؤخراً
        self.client.force_login(self.staff_user)
        sess = self.client.session
        sess['_staff_session_started_at'] = int(time.time()) - (9 * 3600)
        sess['_staff_session_last_activity'] = int(time.time()) - 10
        sess.save()
        self.client.get(reverse('store:home'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_google_oauth_rejects_inactive_user_and_preserves_existing_password(self):
        inactive_user = User.objects.create_user(
            username='inactive_google',
            email='inactive_google@example.com',
            password='KeepThisPassword123!',
            is_active=False,
        )
        self.client.cookies['g_csrf_token'] = 'tok-1'
        mock_inactive = Mock(status_code=200)
        mock_inactive.json.return_value = {
            'aud': self.settings.google_client_id,
            'iss': 'https://accounts.google.com',
            'email_verified': True,
            'email': 'inactive_google@example.com',
            'name': 'Disabled Account',
        }
        with patch('store.controllers.auth.requests.post', return_value=mock_inactive):
            res = self.client.post(
                reverse('store:google_callback'),
                {'credential': 'fake.jwt', 'g_csrf_token': 'tok-1'},
            )
        self.assertRedirects(res, reverse('store:login'))
        self.assertNotIn('_auth_user_id', self.client.session)
        inactive_user.refresh_from_db()
        self.assertTrue(inactive_user.check_password('KeepThisPassword123!'))

        # مستخدم نشط لديه كلمة مرور: الدخول بـ Google لا يمسح كلمة مروره
        mock_active = Mock(status_code=200)
        mock_active.json.return_value = {
            'aud': self.settings.google_client_id,
            'iss': 'https://accounts.google.com',
            'email_verified': True,
            'email': self.customer.email,
            'name': 'Active Customer',
        }
        with patch('store.controllers.auth.requests.post', return_value=mock_active):
            res_active = self.client.post(
                reverse('store:google_callback'),
                {'credential': 'fake.jwt', 'g_csrf_token': 'tok-1'},
            )
        self.assertEqual(res_active.status_code, 302)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.check_password('CustPassword123!'))

    def test_login_rate_limit_normalizes_phone_variants_and_logout_unlinks_push(self):
        # 8 محاولات فاشلة بـ 8 صيغ مختلفة لنفس الرقم ومن عناوين IP مختلفة -> يجب أن تتجمع كلها في نفس دلو الهاتف
        variants = [
            '771234567',
            '0771234567',
            '967771234567',
            '+967 771 234 567',
            '00967-771-234-567',
            '(967) 771234567',
            '00967 771 234 567',
            '+967-771-234-567',
        ]
        for idx, phone_fmt in enumerate(variants):
            res = self.client.post(
                reverse('store:login'),
                {'identifier': phone_fmt, 'password': 'WrongPassword!'},
                REMOTE_ADDR=f'10.10.0.{idx + 1}',
            )
            self.assertEqual(res.status_code, 200)

        # المحاولة التاسعة بصيغة مختلفة ومن IP جديد تماماً وبكلمة مرور صحيحة -> يجب حظرها عبر دلو الهاتف الموحّد
        res_locked = self.client.post(
            reverse('store:login'),
            {'identifier': '771-234-567', 'password': 'CustPassword123!'},
            REMOTE_ADDR='10.10.0.99',
        )
        self.assertEqual(res_locked.status_code, 200)
        self.assertContains(res_locked, 'تم تجاوز الحد الأقصى لمحاولات تسجيل الدخول')
        self.assertNotIn('_auth_user_id', self.client.session)

        # فك ارتباط WebPushSubscription عند تسجيل الخروج
        sub = WebPushSubscription.objects.create(
            user=self.customer,
            endpoint='https://fcm.googleapis.com/fcm/send/p0-logout-test',
            p256dh='p256dh-test-key',
            auth='auth-test-key',
        )
        self.client.force_login(self.customer)
        self.client.get(reverse('store:logout'))
        sub.refresh_from_db()
        self.assertIsNone(sub.user)

    def test_privacy_gift_slip_order_success_and_write_once_invoice(self):
        regular_order = Order.objects.create(
            order_number='BV-PRIV-REG-01',
            user=self.customer,
            customer_name='الاسم السري للعميل',
            customer_phone='771234567',
            shipping_city='عدن المعلا السرية',
            shipping_address='العنوان التفصيلي السري',
            payment_method_name='تحويل بنكي خاص',
            subtotal_yer=Decimal('47500.00'),
            total_yer=Decimal('49500.00'),
            total_sar=Decimal('94.00'),
            exchange_rate_applied=Decimal('530.00'),
            is_gift=False,
        )
        OrderItem.objects.create(
            order=regular_order,
            product_name='عطر خاص جداً',
            unit_price_yer=Decimal('47500.00'),
            quantity=1,
            total_price_yer=Decimal('47500.00'),
        )

        # 1. gift_slip لطلب غير هدية يعيد 404 ولا يسرب customer_name
        res_nongift = self.client.get(reverse('store:gift_slip', kwargs={'order_number': regular_order.order_number}))
        self.assertEqual(res_nongift.status_code, 404)

        # 2. order_success لزائر غير مالك يخفي الأصناف والأسعار والمدينة وطريقة الدفع مع X-Robots-Tag
        res_anon = self.client.get(reverse('store:order_success', kwargs={'order_number': regular_order.order_number}))
        self.assertEqual(res_anon.status_code, 200)
        self.assertEqual(res_anon.headers.get('X-Robots-Tag'), 'noindex, nofollow')
        html_anon = res_anon.content.decode('utf-8')
        for secret_snippet in ['الاسم السري للعميل', 'عدن المعلا السرية', 'العنوان التفصيلي السري', 'عطر خاص جداً', '49500', 'تحويل بنكي خاص']:
            self.assertNotIn(secret_snippet, html_anon)

        # 3. gift_slip لطلب هدية يتضمن noindex في HTML و X-Robots-Tag
        gift_order = Order.objects.create(
            order_number='BV-PRIV-GIFT-01',
            user=self.customer,
            customer_name='مرسل',
            customer_phone='771111111',
            shipping_city='صنعاء',
            shipping_address='حدة',
            subtotal_yer=Decimal('30000.00'),
            total_yer=Decimal('30000.00'),
            total_sar=Decimal('57.00'),
            exchange_rate_applied=Decimal('530.00'),
            is_gift=True,
            recipient_name='المستلم',
            recipient_phone='772222222',
        )
        res_gift_slip = self.client.get(reverse('store:gift_slip', kwargs={'order_number': gift_order.order_number}))
        self.assertEqual(res_gift_slip.status_code, 200)
        self.assertEqual(res_gift_slip.headers.get('X-Robots-Tag'), 'noindex, nofollow')
        self.assertContains(res_gift_slip, '<meta name="robots" content="noindex, nofollow">')

        # 4. save_order_invoice_image: JSON غير صالح (400)، ثم Write-once للعميل (200 ثم 409)، ثم الإدارة مسموح لها بالتحديث (200)
        sample_b64 = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
        save_url = reverse('store:save_order_invoice_image', kwargs={'order_number': regular_order.order_number})
        self.client.force_login(self.customer)
        r_bad = self.client.post(save_url, data='{invalid-json', content_type='application/json')
        self.assertEqual(r_bad.status_code, 400)

        r1 = self.client.post(save_url, data=json.dumps({'image_data': sample_b64}), content_type='application/json')
        self.assertEqual(r1.status_code, 200)

        r2 = self.client.post(save_url, data=json.dumps({'image_data': sample_b64}), content_type='application/json')
        self.assertEqual(r2.status_code, 409)

        # الإدارة مسموح لها بالتحديث
        self.client.force_login(self.staff_user)
        r_staff = self.client.post(save_url, data=json.dumps({'image_data': sample_b64}), content_type='application/json')
        self.assertEqual(r_staff.status_code, 200)

    @override_settings(ALLOWED_HOSTS=['*'], SITE_BASE_URL='https://brandveloura.com')
    def test_robots_txt_rfc9309_and_sitemap_host_poisoning_immunity(self):
        # 1. التحقق الصارم من RFC 9309 عبر RobotFileParser
        robots_res = self.client.get('/robots.txt', HTTP_HOST='evil-sub.brandveloura.com')
        self.assertEqual(robots_res.status_code, 200)
        robots_txt = robots_res.content.decode('utf-8')
        self.assertIn('Sitemap: https://brandveloura.com/sitemap.xml', robots_txt)
        self.assertNotIn('evil-sub.brandveloura.com', robots_txt)

        rp = RobotFileParser()
        rp.parse(robots_txt.splitlines())
        for ua in ['*', 'Googlebot', 'Bingbot', 'GPTBot', 'ClaudeBot', 'PerplexityBot', 'Applebot']:
            self.assertTrue(rp.can_fetch(ua, 'https://brandveloura.com/'), msg=f"{ua} should be allowed on /")
            for private_path in ['/checkout/', '/cart/', '/account/', '/gift-slip/BV-1/', '/order-success/BV-1/', '/admin/', '/api/push/subscribe/']:
                self.assertFalse(
                    rp.can_fetch(ua, f'https://brandveloura.com{private_path}'),
                    msg=f"{ua} MUST be disallowed from {private_path}",
                )

        # 2. sitemap.xml و llms.txt لا يتسممان بترويسة Host مزورة
        cache.delete('bv_sitemap_xml')
        sm_res = self.client.get('/sitemap.xml', HTTP_HOST='evil-sub.brandveloura.com')
        self.assertEqual(sm_res.status_code, 200)
        sm_xml = sm_res.content.decode('utf-8')
        self.assertIn('https://brandveloura.com/', sm_xml)
        self.assertNotIn('evil-sub.brandveloura.com', sm_xml)

        llms_res = self.client.get('/llms.txt', HTTP_HOST='evil-sub.brandveloura.com')
        self.assertEqual(llms_res.status_code, 200)
        self.assertNotIn('evil-sub.brandveloura.com', llms_res.content.decode('utf-8'))

    def test_custom_500_view_executes_zero_db_queries(self):
        rf = RequestFactory()
        req = rf.get('/boom/')
        with self.assertNumQueries(0):
            res = custom_500_view(req)
        self.assertEqual(res.status_code, 500)
        self.assertIn('Brand Veloura', res.content.decode('utf-8'))

    def test_nocache_param_restricted_to_staff(self):
        cat = Category.objects.create(name_ar='ساعات', slug='p0-nocache-watches', category_type='watches')
        Product.objects.create(
            category=cat,
            name_ar='ساعة اختبار الكاش',
            slug='p0-nocache-watch-1',
            brand_name='Rolex',
            price_yer=Decimal('50000.00'),
            stock_quantity=5,
            is_active=True,
        )
        # تسخين كاش الرئيسية
        self.client.get(reverse('store:home'))

        # زائر عادي أو عميل لا يستطيع تجاوز الكاش عبر ?nocache=1
        with patch('store.controllers.catalog.cache_get', wraps=cache.get) as spy_get:
            self.client.get(reverse('store:home') + '?nocache=1')
            self.assertGreater(spy_get.call_count, 0, "Anonymous ?nocache=1 must NOT bypass cache_get")

        self.client.force_login(self.customer)
        with patch('store.controllers.catalog.cache_get', wraps=cache.get) as spy_get_cust:
            self.client.get(reverse('store:home') + '?nocache=1')
            self.assertGreater(spy_get_cust.call_count, 0, "Customer ?nocache=1 must NOT bypass cache_get")

        # المشرف فقط يمكنه تجاوز الكاش
        self.client.force_login(self.staff_user)
        with patch('store.controllers.catalog.cache_get', return_value=None) as spy_get_staff:
            self.client.get(reverse('store:home') + '?nocache=1')
            # لا يقرأ bv_home_ctx عند nocache=1 للمشرف
            called_keys = [c.args[0] for c in spy_get_staff.call_args_list if c.args]
            self.assertFalse(any(k.startswith('bv_home_ctx_') for k in called_keys))

    def test_production_settings_hardening_subprocess(self):
        base_dir = str(django_settings.BASE_DIR)

        # 1. إنتاج بدون DJANGO_SECRET_KEY يجب أن يرفض الإقلاع صراحةً (ImproperlyConfigured)
        env_no_secret = {
            k: v for k, v in os.environ.items()
            if k not in ('DJANGO_SECRET_KEY', 'DJANGO_DEBUG', 'DJANGO_ALLOWED_HOSTS', 'SECURE_SSL_REDIRECT')
        }
        env_no_secret['DJANGO_DEBUG'] = 'False'
        env_no_secret['DJANGO_SECRET_KEY'] = ''
        proc_fail = subprocess.run(
            [sys.executable, '-c', 'import os; os.environ["DJANGO_SETTINGS_MODULE"]="config.settings"; import django; django.setup()'],
            cwd=base_dir,
            env=env_no_secret,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(proc_fail.returncode, 0)
        self.assertIn('ImproperlyConfigured', proc_fail.stderr)

        # 2. إنتاج مع SECURE_SSL_REDIRECT=true (أحرف صغيرة) و ALLOWED_HOSTS تحتوي localhost و wildcard
        env_prod = dict(env_no_secret)
        env_prod['DJANGO_SECRET_KEY'] = 'p0-super-strong-production-secret-key-0123456789-abcdef'
        env_prod['SECURE_SSL_REDIRECT'] = 'true'
        env_prod['DJANGO_ALLOWED_HOSTS'] = 'brandveloura.com,localhost,127.0.0.1,.brandveloura.com'
        check_code = (
            'import json, os; os.environ["DJANGO_SETTINGS_MODULE"]="config.settings"; '
            'from django.conf import settings; '
            'print(json.dumps({"ssl": settings.SECURE_SSL_REDIRECT, "hosts": settings.ALLOWED_HOSTS, "base": settings.SITE_BASE_URL}))'
        )
        proc_ok = subprocess.run(
            [sys.executable, '-c', check_code],
            cwd=base_dir,
            env=env_prod,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc_ok.returncode, 0, msg=proc_ok.stderr)
        parsed = json.loads(proc_ok.stdout.strip().splitlines()[-1])
        self.assertTrue(parsed['ssl'])
        self.assertIn('brandveloura.com', parsed['hosts'])
        self.assertNotIn('localhost', parsed['hosts'])
        self.assertNotIn('127.0.0.1', parsed['hosts'])
        self.assertNotIn('.brandveloura.com', parsed['hosts'])
        self.assertEqual(parsed['base'], 'https://brandveloura.com')
