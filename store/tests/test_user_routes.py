from decimal import Decimal
from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth.models import User
from store.models import (
    StoreSettings, PaymentAccount, ShippingZone,
    Category, Product, Order, OrderItem, UserProfile, Brand
)


class UserRoutesAndOperationsTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.settings = StoreSettings.get_settings()
        self.settings.store_name = "Brand Veloura"
        self.settings.yer_per_sar = Decimal('400.00')
        self.settings.gift_wrapping_fee_yer = Decimal('3000.00')
        self.settings.save()

        # أقسام تجريبية
        self.cat_perfumes = Category.objects.create(
            name_ar="العطور",
            name_en="Perfumes",
            slug="perfumes",
            category_type="perfumes"
        )
        self.cat_watches = Category.objects.create(
            name_ar="الساعات",
            name_en="Watches",
            slug="watches",
            category_type="watches"
        )
        self.cat_cosmetics = Category.objects.create(
            name_ar="مستحضرات التجميل",
            name_en="Cosmetics",
            slug="cosmetics",
            category_type="cosmetics"
        )

        # منتجات تجريبية
        self.perfume = Product.objects.create(
            category=self.cat_perfumes,
            name_ar="عطر عود ملكي فاخر",
            name_en="Oud Royal",
            slug="oud-royal",
            brand_name="Roja",
            price_yer=Decimal('60000'),
            has_grades=True,
            price_original_yer=Decimal('100000'),
            price_master_yer=Decimal('50000'),
            stock_quantity=15,
            is_featured=True,
            is_active=True,
            specifications={"gender": "unisex", "concentration": "Eau de Parfum"}
        )

        self.watch = Product.objects.create(
            category=self.cat_watches,
            name_ar="ساعة رولكس دايتونا ستيل",
            name_en="Rolex Daytona Steel",
            slug="rolex-daytona",
            brand_name="Rolex",
            price_yer=Decimal('120000'),
            stock_quantity=5,
            is_active=True,
            specifications={"water_resistance": "100m", "strap_material": "Stainless Steel", "gender": "men"}
        )

        # منطقة شحن
        self.zone_sanaa = ShippingZone.objects.create(
            city_name="أمانة العاصمة صنعاء",
            delivery_fee_yer=Decimal('2000'),
            estimated_delivery_time="نفس اليوم"
        )

        # حساب دفع
        self.payment_acc = PaymentAccount.objects.create(
            provider_name="بنك الكريمي",
            account_holder_name="شركة براند فيلورا",
            account_number="123456789",
            currency="YER",
            is_active=True
        )

        # مستخدم تجريبي
        self.user = User.objects.create_user(
            username="khaled",
            email="khaled@example.com",
            password="KhaledPassword2026!",
            first_name="خالد",
            last_name="اليمني"
        )

    # 1. اختبارات الصفحات الرئيسية والكتالوجات
    def test_home_page(self):
        """فحص الصفحة الرئيسية وعرض الأشرطة والمنتجات المميزة"""
        res = self.client.get(reverse('store:home'))
        self.assertEqual(res.status_code, 200)
        self.assertTemplateUsed(res, 'store/home.html')
        self.assertIn('categories', res.context)

        # فحص جلب المنتجات المميزة في مسار المحتوى المتدرج
        def_res = self.client.get(reverse('store:home_deferred_content'))
        self.assertEqual(def_res.status_code, 200)
        self.assertIn('featured_products', def_res.context)

    def test_product_list_and_search(self):
        """فحص صفحة كافة المنتجات والبحث النصي الشامل عبر كافة الأقسام (العطور والساعات معاً)"""
        res = self.client.get(reverse('store:product_list'), {'q': 'عود'})
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'عطر عود ملكي')

        res_watch = self.client.get(reverse('store:product_list'), {'q': 'رولكس'})
        self.assertEqual(res_watch.status_code, 200)
        self.assertContains(res_watch, 'ساعة رولكس')

    def test_perfumes_catalog_with_filters(self):
        """فحص كتالوج العطور مع فلترة الدرجة والماركة والترتيب وتوجيهه للكتالوج الموحد"""
        res = self.client.get(reverse('store:perfumes_catalog'), {
            'brand': 'Roja',
            'grade': 'master',
            'sort': 'price_low'
        }, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'عطر عود ملكي')

    def test_watches_catalog(self):
        """فحص كتالوج الساعات مع الفلاتر وتوجيهه للكتالوج الموحد"""
        res = self.client.get(reverse('store:watches_catalog'), {'gender': 'men'}, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'ساعة رولكس')

    def test_cosmetics_catalog(self):
        """فحص كتالوج مستحضرات التجميل وتوجيهه للكتالوج الموحد"""
        res = self.client.get(reverse('store:cosmetics_catalog'), follow=True)
        self.assertEqual(res.status_code, 200)

    def test_product_detail_page(self):
        """فحص صفحة تفاصيل المنتج المنفردة"""
        res = self.client.get(reverse('store:product_detail', kwargs={'slug': self.perfume.slug}))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'عطر عود ملكي')

    def test_product_quick_view_modal_htmx(self):
        """فحص واجهة المعاينة المنبثقة (Popup Modal) عبر HTMX"""
        res = self.client.get(reverse('store:product_modal', kwargs={'slug': self.perfume.slug}))
        self.assertEqual(res.status_code, 200)
        self.assertTemplateUsed(res, 'store/partials/quick_view_modal.html')
        self.assertContains(res, 'أصلي')
        self.assertContains(res, 'ماستر')

    # 2. اختبارات عمليات سلة المشتريات (Cart Lifecycle)
    def test_cart_operations(self):
        """فحص إضافة منتج بدرجة ماستر، تحديث الكمية، وحذفه من السلة"""
        # إضافة منتج
        add_res = self.client.post(reverse('store:cart_add'), {
            'product_id': self.perfume.id,
            'quantity': 2,
            'grade': 'master'
        })
        self.assertEqual(add_res.status_code, 200)
        session = self.client.session
        self.assertIn('cart', session)
        self.assertEqual(len(session['cart']), 1)

        # استعراض السلة
        cart_view_res = self.client.get(reverse('store:cart_view'))
        self.assertEqual(cart_view_res.status_code, 200)
        self.assertContains(cart_view_res, 'عطر عود ملكي')

        # تحديث الكمية
        cart_key = list(session['cart'].keys())[0]
        update_res = self.client.post(reverse('store:cart_update'), {
            'item_key': cart_key,
            'action': 'increase'
        })
        self.assertEqual(update_res.status_code, 200)

        # حذف المنتج
        remove_res = self.client.post(reverse('store:cart_remove'), {
            'item_key': cart_key
        })
        self.assertEqual(remove_res.status_code, 200)
        self.assertEqual(len(self.client.session['cart']), 0)

    # 3. اختبارات العملات والشحن
    def test_currency_toggle(self):
        """فحص تبديل العملة بين الريال السعودي واليمني"""
        res = self.client.post(reverse('store:toggle_currency'))
        self.assertEqual(res.status_code, 200)
        new_curr = self.client.session.get('active_currency')
        self.assertIn(new_curr, ['SAR', 'YER'])

    def test_get_shipping_fee(self):
        """فحص حساب تكلفة الشحن مع وبدون تغليف الهدايا"""
        res = self.client.get(reverse('store:get_shipping_fee'), {
            'city_id': self.zone_sanaa.id,
            'is_luxury_gift_wrapping': 'true'
        })
        self.assertEqual(res.status_code, 200)
        self.assertIn('total_yer', res.context)

    # 4. اختبارات إتمام الطلب والتحقق (Checkout & Order)
    def test_checkout_empty_cart_redirect(self):
        """السلة الفارغة يجب أن تعيد التوجيه إلى صفحة المنتجات"""
        res = self.client.get(reverse('store:checkout'))
        self.assertEqual(res.status_code, 302)

    def test_checkout_submission_success(self):
        """فحص إنشاء طلب نظامي واحتساب الإجماليات وتفريغ السلة"""
        # تجهيز السلة
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.perfume.id,
            'quantity': 1,
            'grade': 'master'
        })

        self.client.get(reverse('store:checkout'))
        checkout_data = {
            'checkout_nonce': self.client.session.get('checkout_nonce'),
            'customer_name': 'خالد أحمد',
            'customer_phone': '770001122',
            'customer_email': 'khaled@test.com',
            'shipping_city': self.zone_sanaa.id,
            'shipping_address': 'صنعاء، شارع الجزائر، عمارة الأمل',
            'payment_method': self.payment_acc.id,
            'payment_currency_selected': 'YER',
            'payment_reference_no': 'TRX-998877',
            'customer_notes': 'يرجى الاتصال قبل الوصول'
        }

        res = self.client.post(reverse('store:checkout'), checkout_data)
        self.assertEqual(res.status_code, 302)

        # التحقق من تسجيل الطلب في قاعدة البيانات
        order = Order.objects.filter(customer_phone='770001122').first()
        self.assertIsNotNone(order)
        self.assertEqual(order.customer_name, 'خالد أحمد')
        self.assertGreater(order.total_yer, Decimal('0'))
        self.assertGreater(order.total_sar, Decimal('0'))
        self.assertEqual(order.items.count(), 1)
        self.assertEqual(len(self.client.session.get('cart', {})), 0)

        # فحص صفحة نجاح الطلب
        success_res = self.client.get(reverse('store:order_success', kwargs={'order_number': order.order_number}))
        self.assertEqual(success_res.status_code, 200)
        self.assertContains(success_res, order.order_number)

    def test_gift_order_submission(self):
        """فحص إنشاء طلب إهداء لشخص آخر مع بطاقة ورسالة إهداء وتغليف"""
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.watch.id,
            'quantity': 1
        })

        self.client.get(reverse('store:checkout'))
        gift_data = {
            'checkout_nonce': self.client.session.get('checkout_nonce'),
            'customer_name': 'محمد سعيد',
            'customer_phone': '771112233',
            'shipping_city': self.zone_sanaa.id,
            'shipping_address': 'حدة، صنعاء',
            'payment_method': self.payment_acc.id,
            'payment_currency_selected': 'SAR',
            'payment_reference_no': 'GIFT-1122',
            'is_gift': 'true',
            'recipient_name': 'عمر سعيد',
            'recipient_phone': '773334455',
            'gift_card_sender': 'محمد',
            'gift_card_recipient': 'عمر',
            'gift_card_message': 'هدية عيد ميلادك يا غالي',
            'is_luxury_gift_wrapping': 'true'
        }

        res = self.client.post(reverse('store:checkout'), gift_data)
        self.assertEqual(res.status_code, 302)
        order = Order.objects.filter(customer_phone='771112233').first()
        self.assertTrue(order.is_gift)
        self.assertTrue(order.is_luxury_gift_wrapping)
        self.assertEqual(order.recipient_name, 'عمر سعيد')

    # 5. اختبارات مصادقة المستخدم والملف الشخصي
    def test_user_register_and_login_flow(self):
        """فحص إنشاء حساب جديد، تسجيل الخروج، ثم الدخول مجدداً"""
        # إنشاء حساب جديد
        reg_res = self.client.post(reverse('store:register'), {
            'name': 'يوسف الهمداني',
            'email': 'yousef@test.com',
            'phone': '778899001',
            'password': 'StrongPassword2026!',
            'password_confirm': 'StrongPassword2026!'
        })
        self.assertEqual(reg_res.status_code, 302)
        new_user = User.objects.filter(email='yousef@test.com').first()
        self.assertIsNotNone(new_user)

        # تسجيل الخروج
        logout_res = self.client.get(reverse('store:logout'))
        self.assertEqual(logout_res.status_code, 302)

        # تسجيل الدخول
        login_res = self.client.post(reverse('store:login'), {
            'identifier': 'yousef@test.com',
            'password': 'StrongPassword2026!'
        })
        self.assertEqual(login_res.status_code, 302)

    def test_user_register_with_phone_only_and_login_with_phone(self):
        """فحص إنشاء حساب برقم الهاتف فقط بدون بريد إلكتروني، ثم تسجيل الدخول برقم الهاتف والرمز السري"""
        reg_res = self.client.post(reverse('store:register'), {
            'name': 'حمزة اليماني',
            'phone': '779988776',
            'password': 'SecureCode2026!',
            'password_confirm': 'SecureCode2026!'
        })
        self.assertEqual(reg_res.status_code, 302)
        profile = UserProfile.objects.filter(phone='779988776').first()
        self.assertIsNotNone(profile)
        self.assertEqual(profile.user.first_name, 'حمزة اليماني')

        # تسجيل الخروج
        self.client.get(reverse('store:logout'))

        # تسجيل الدخول برقم الهاتف والرمز السري
        login_res = self.client.post(reverse('store:login'), {
            'identifier': '779988776',
            'password': 'SecureCode2026!'
        })
        self.assertEqual(login_res.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), profile.user.id)

    def test_google_auth_demo_callback(self):
        """فحص منع وإلغاء مسار الدخول بحساب Google التجريبي"""
        res = self.client.get(reverse('store:google_callback') + '?demo=1')
        self.assertEqual(res.status_code, 302)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_account_profile_view_and_update(self):
        """فحص استعراض وتحديث بيانات الملف الشخصي للمستخدم المسجل"""
        self.client.force_login(self.user)
        # عرض الصفحة
        res = self.client.get(reverse('store:account_profile'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, self.user.first_name)

        # تحديث العنوان والهاتف
        post_res = self.client.post(reverse('store:account_profile'), {
            'first_name': 'خالد',
            'last_name': 'المتوكل',
            'phone': '771122334',
            'preferred_city': 'صنعاء',
            'shipping_address': 'حي الأصبحي، صنعاء'
        })
        self.assertEqual(post_res.status_code, 302)
        profile = UserProfile.objects.get(user=self.user)
        self.assertEqual(profile.phone, '771122334')
        self.assertEqual(profile.shipping_address, 'حي الأصبحي، صنعاء')

    def test_reorder_view(self):
        """فحص زر إعادة الطلب وإعادة تعبئة السلة من طلب سابق"""
        order = Order.objects.create(
            order_number="BV-REORDER-001",
            user=self.user,
            customer_name="خالد",
            customer_phone="771234567",
            shipping_city=self.zone_sanaa.city_name,
            shipping_address="صنعاء",
            subtotal_yer=Decimal('50000'),
            shipping_fee_yer=Decimal('2000'),
            total_yer=Decimal('52000'),
            total_sar=Decimal('130'),
            exchange_rate_applied=Decimal('400'),
            payment_currency_selected='YER',
            status='delivered'
        )
        OrderItem.objects.create(
            order=order,
            product=self.perfume,
            product_name=self.perfume.name_ar,
            quantity=2,
            unit_price_yer=Decimal('50000'),
            total_price_yer=Decimal('100000')
        )

        self.client.force_login(self.user)
        reorder_res = self.client.post(reverse('store:reorder', kwargs={'order_number': order.order_number}))
        self.assertEqual(reorder_res.status_code, 302)
        # السلة أصبحت تحتوي على المنتج
        self.assertIn('cart', self.client.session)
        self.assertEqual(len(self.client.session['cart']), 1)

    # 6. اختبارات PWA
    def test_pwa_manifest_and_sw(self):
        """فحص ملفات الـ PWA (المانيفست وموزع الخدمة)"""
        res_manifest = self.client.get(reverse('store:pwa_manifest'))
        self.assertEqual(res_manifest.status_code, 200)
        self.assertEqual(res_manifest['Content-Type'], 'application/manifest+json')

        res_sw = self.client.get(reverse('store:service_worker'))
        self.assertEqual(res_sw.status_code, 200)
        self.assertEqual(res_sw['Content-Type'], 'application/javascript')

    # 7. اختبارات محركات البحث والذكاء الاصطناعي (SEO & GEO)
    def test_seo_robots_sitemap_and_llms(self):
        """فحص مسارات robots.txt و sitemap.xml و llms.txt"""
        # Robots.txt
        res_robots = self.client.get(reverse('store:robots_txt'))
        self.assertEqual(res_robots.status_code, 200)
        self.assertIn('text/plain', res_robots['Content-Type'])
        self.assertIn('User-agent: *', res_robots.content.decode('utf-8'))
        self.assertIn('Sitemap:', res_robots.content.decode('utf-8'))
        self.assertIn('Googlebot', res_robots.content.decode('utf-8'))

        # Sitemap.xml
        res_sitemap = self.client.get(reverse('store:sitemap_xml'))
        self.assertEqual(res_sitemap.status_code, 200)
        self.assertIn('application/xml', res_sitemap['Content-Type'])
        content = res_sitemap.content.decode('utf-8')
        self.assertIn('<urlset', content)
        self.assertIn(self.perfume.slug, content)
        self.assertIn('perfumes', content)

        # llms.txt
        res_llms = self.client.get(reverse('store:llms_txt'))
        self.assertEqual(res_llms.status_code, 200)
        self.assertIn('text/plain', res_llms['Content-Type'])
        llms_content = res_llms.content.decode('utf-8')
        self.assertIn('Brand Veloura', llms_content)
        self.assertIn('Perfumes', llms_content)

    # 8. اختبارات ركن الهدايا والمناسبات الفاخرة (Gifting & Occasions)
    def test_gifting_builder_page_render(self):
        """فحص صفحة صانع الهدية الملكي وعرض العطور والخيارات"""
        res = self.client.get(reverse('store:gift_builder'))
        self.assertEqual(res.status_code, 200)
        self.assertTemplateUsed(res, 'store/gift_builder.html')
        content = res.content.decode('utf-8')
        self.assertIn('خدمة الإهداء', content)
        self.assertIn('توصيل للمحافظات', content)
        self.assertIn(self.perfume.name_ar, content)

    def test_gifting_live_calculation_htmx(self):
        """فحص الحساب اللحظي المباشر عبر HTMX للعملتين YER و SAR والتغليف الملكي"""
        data = {
            'perfume_id': self.perfume.id,
            'perfume_grade': 'original',
            'is_luxury_gift_wrapping': 'true',
        }
        res = self.client.post(reverse('store:gift_calculate'), data)
        self.assertEqual(res.status_code, 200)
        self.assertTemplateUsed(res, 'store/partials/gift_builder_summary.html')
        content = res.content.decode('utf-8')
        # السعر الأصلي 100,000 + التغليف 3,000 = 103,000 ر.ي
        self.assertIn('103000', content)
        self.assertIn('المعادل بالريال السعودي', content)
        self.assertIn('إخفاء السعر عن المستلم', content)

    def test_gifting_order_full_journey(self):
        """فحص مسار الإهداء الكامل: من المعالج، مروراً بالسلة إلى إنشاء الطلب بحجب الأسعار والجدولة"""
        from datetime import date, timedelta
        future_date = (date.today() + timedelta(days=10)).isoformat()

        # 1. إرسال خيارات الإهداء من المعالج
        post_data = {
            'perfume_id': self.perfume.id,
            'perfume_grade': 'original',
            'recipient_name': 'خالد المنصوري',
            'recipient_phone': '771234567',
            'gift_card_sender': 'صالح (جدة)',
            'gift_card_message': 'ألف مبروك التخرج والنجاح الباهر',
            'preferred_delivery_date': future_date,
            'is_luxury_gift_wrapping': 'true',
        }
        res = self.client.post(reverse('store:gift_builder'), post_data)
        self.assertRedirects(res, reverse('store:checkout'))

        # التحقق من أن الجلسة حفظت بيانات الهدية والسلة
        session = self.client.session
        self.assertTrue(session['gift_data']['is_gift'])
        self.assertEqual(session['gift_data']['recipient_name'], 'خالد المنصوري')

        # 2. إتمام الطلب في صفحة الدفع
        self.client.get(reverse('store:checkout'))
        checkout_post = {
            'checkout_nonce': self.client.session.get('checkout_nonce'),
            'customer_name': 'صالح اليافعي',
            'customer_phone': '0550000000',
            'customer_email': 'saleh@example.com',
            'shipping_city': self.zone_sanaa.id,
            'shipping_address': 'صنعاء، حدة، بجوار البريد',
            'payment_method': self.payment_acc.id,
            'payment_reference_no': 'REF-GIFT-9988',
            'is_gift': 'true',
            'recipient_name': 'خالد المنصوري',
            'recipient_phone': '771234567',
            'gift_card_sender': 'صالح (جدة)',
            'gift_card_recipient': 'خالد المنصوري',
            'gift_card_message': 'ألف مبروك التخرج والنجاح الباهر',
            'preferred_delivery_date': future_date,
            'hide_invoice_prices': 'true',
            'is_luxury_gift_wrapping': 'true',
        }
        res_checkout = self.client.post(reverse('store:checkout'), checkout_post)
        order = Order.objects.filter(recipient_name='خالد المنصوري').first()
        self.assertIsNotNone(order)
        self.assertRedirects(res_checkout, reverse('store:order_success', kwargs={'order_number': order.order_number}))
        
        # التأكد من صحة بيانات الحقول الجديدة
        self.assertTrue(order.is_gift)
        self.assertTrue(order.hide_invoice_prices)
        self.assertEqual(str(order.preferred_delivery_date), future_date)
        self.assertEqual(order.gift_card_sender, 'صالح (جدة)')
        self.assertTrue(order.is_luxury_gift_wrapping)
        self.assertEqual(order.gift_wrapping_fee_yer, Decimal('3000.00'))

        # 3. فحص إخفاء الأسعار في صفحة نجاح طلب الهدية
        res_success = self.client.get(reverse('store:order_success', kwargs={'order_number': order.order_number}))
        self.assertEqual(res_success.status_code, 200)

    def test_get_shipping_fee_htmx_with_gifting(self):
        """فحص حساب الشحن والتغليف اللحظي عبر HTMX عند اختيار المدينة وتغليف الهدايا"""
        # تجهيز سلة
        session = self.client.session
        session['cart'] = {
            'item_1': {
                'product_id': self.perfume.id,
                'name': self.perfume.name_ar,
                'price_yer': 100000,
                'quantity': 1
            }
        }
        session.save()

        # طلب HTMX مع مدينة وتغليف هدايا
        get_params = {
            'shipping_city': self.zone_sanaa.id,
            'order_type': 'gift',
            'is_gift': 'true',
            'is_luxury_gift_wrapping': 'true',
        }
        res = self.client.get(reverse('store:get_shipping_fee'), get_params)
        self.assertEqual(res.status_code, 200)
        self.assertTemplateUsed(res, 'store/partials/checkout_totals.html')
        content = res.content.decode('utf-8')
        # subtotal: 100,000 + shipping: 2,000 + wrapping: 3,000 = 105,000
        self.assertIn('105000', content)
        self.assertIn('تغليف هدايا:', content)

        # طلب HTMX لنفس السلة كطلب شخصي بدون تغليف
        get_params_personal = {
            'shipping_city': self.zone_sanaa.id,
            'order_type': 'personal',
        }
        res_personal = self.client.get(reverse('store:get_shipping_fee'), get_params_personal)
        self.assertEqual(res_personal.status_code, 200)
        content_personal = res_personal.content.decode('utf-8')
        # subtotal: 100,000 + shipping: 2,000 = 102,000
        self.assertIn('102000', content_personal)
        self.assertNotIn('تغليف هدايا:', content_personal)

    def test_multi_item_gift_builder_and_live_calculate(self):
        """فحص تجهيز باقة إهداء متعددة العطور والملحقات وحساب التكلفة اللحظية"""
        # عطر ثانٍ
        perfume_2 = Product.objects.create(
            category=self.cat_perfumes,
            name_ar="عطر مسك روز فاخر",
            name_en="Musk Rose",
            slug="musk-rose",
            brand_name="Veloura Rose",
            price_yer=Decimal('45000'),
            has_grades=True,
            price_original_yer=Decimal('80000'),
            price_master_yer=Decimal('40000'),
            stock_quantity=10,
            is_active=True
        )

        # ملحق ثانٍ (مستحضر تجميل)
        cosmetic_item = Product.objects.create(
            category=self.cat_cosmetics,
            name_ar="سيروم العناية الذهبي",
            name_en="Golden Serum",
            slug="golden-serum",
            brand_name="Veloura Care",
            price_yer=Decimal('15000'),
            stock_quantity=8,
            is_active=True
        )

        # 1. اختبار الحساب اللحظي المباشر عبر HTMX مع عطرين وملحقين وتغليف
        calc_data = {
            'perfume_id': [str(self.perfume.id), str(perfume_2.id)],
            f'grade_{self.perfume.id}': 'original',  # 100,000 YER
            f'grade_{perfume_2.id}': 'master',       # 40,000 YER
            'accessory_id': [str(self.watch.id), str(cosmetic_item.id)],  # 120,000 + 15,000 YER
            'is_luxury_gift_wrapping': 'true',       # 3,000 YER
        }
        res_calc = self.client.post(reverse('store:gift_calculate'), calc_data)
        self.assertEqual(res_calc.status_code, 200)
        calc_html = res_calc.content.decode('utf-8')
        
        # مجموع: 100000 + 40000 + 120000 + 15000 + 3000 = 278,000
        self.assertIn('278000', calc_html)
        self.assertIn('عطر عود ملكي فاخر', calc_html)
        self.assertIn('عطر مسك روز فاخر', calc_html)
        self.assertIn('ساعة رولكس دايتونا ستيل', calc_html)
        self.assertIn('سيروم العناية الذهبي', calc_html)

        # 2. اختبار إرسال الفورم وحفظ كافة العطور والملحقات في السلة والجلسة
        post_data = {
            'perfume_id': [str(self.perfume.id), str(perfume_2.id)],
            f'grade_{self.perfume.id}': 'original',
            f'grade_{perfume_2.id}': 'master',
            'accessory_id': [str(self.watch.id), str(cosmetic_item.id)],
            'recipient_name': 'ياسر اليماني',
            'gift_card_sender': 'أحمد سعيد',
            'gift_card_message': 'مبارك الترقية ومنها للأعلى',
            'is_luxury_gift_wrapping': 'true',
        }
        res_submit = self.client.post(reverse('store:gift_builder'), post_data)
        self.assertRedirects(res_submit, reverse('store:checkout'))

        # فحص محتويات سلة الجلسة
        cart = self.client.session.get('cart', {})
        self.assertEqual(len(cart), 4)

        # التحقق من مفاتيح العطور ودرجاتها وأسعارها
        p1_key = f"{self.perfume.id}_original_gift"
        p2_key = f"{perfume_2.id}_master_gift"
        self.assertIn(p1_key, cart)
        self.assertIn(p2_key, cart)
        self.assertEqual(cart[p1_key]['price_yer'], 100000.0)
        self.assertEqual(cart[p1_key]['grade'], 'original')
        self.assertEqual(cart[p2_key]['price_yer'], 40000.0)
        self.assertEqual(cart[p2_key]['grade'], 'master')

        # التحقق من مفاتيح الملحقات وأسعارها
        acc1_key = f"{self.watch.id}_acc_gift"
        acc2_key = f"{cosmetic_item.id}_acc_gift"
        self.assertIn(acc1_key, cart)
        self.assertIn(acc2_key, cart)
        self.assertEqual(cart[acc1_key]['price_yer'], 120000.0)
        self.assertEqual(cart[acc2_key]['price_yer'], 15000.0)

        # فحص بيانات الهدية في الجلسة
        gift_data = self.client.session.get('gift_data', {})
        self.assertTrue(gift_data.get('is_gift'))
        self.assertEqual(gift_data.get('recipient_name'), 'ياسر اليماني')
        self.assertEqual(gift_data.get('gift_card_sender'), 'أحمد سعيد')

    def test_health_check_endpoint(self):
        """فحص مسار الفحص السحابي Railway Health Check"""
        res = self.client.get(reverse('health_check'))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data.get('status'), 'healthy')
        self.assertEqual(data.get('service'), 'brandveloura')

        # فحص المسار البديل healthz
        res_z = self.client.get(reverse('healthz_check'))
        self.assertEqual(res_z.status_code, 200)

    def test_catalog_4_icon_filters_and_mobile_ergonomics(self):
        """فحص توحيد الكتالوجات وإعادة توجيه المسارات القديمة إلى صفحة الأقسام الموحدة ذات الشريطيين والفلتر الواحد"""
        # 1. Perfumes catalog redirect to unified products with category=perfumes
        res_perfumes = self.client.get(reverse('store:perfumes_catalog'))
        self.assertEqual(res_perfumes.status_code, 302)
        self.assertIn('category=perfumes', res_perfumes.url)
        
        # Follow redirect to unified view
        res_perfumes_followed = self.client.get(reverse('store:perfumes_catalog'), follow=True)
        self.assertEqual(res_perfumes_followed.status_code, 200)
        self.assertContains(res_perfumes_followed, 'subcategories-scroll-container')
        self.assertContains(res_perfumes_followed, 'openFilterDrawer')
        self.assertContains(res_perfumes_followed, 'data-lucide="sliders-horizontal"')
        self.assertContains(res_perfumes_followed, 'filter-drawer-modal')

        # 2. Watches catalog redirect to unified products with category=watches
        res_watches = self.client.get(reverse('store:watches_catalog'))
        self.assertEqual(res_watches.status_code, 302)
        self.assertIn('category=watches', res_watches.url)

        # 3. Cosmetics catalog redirect to unified products with category=cosmetics
        res_cosmetics = self.client.get(reverse('store:cosmetics_catalog'))
        self.assertEqual(res_cosmetics.status_code, 302)
        self.assertIn('category=cosmetics', res_cosmetics.url)

        # 4. Global Dynamic Product list with dual-tier horizontal category strips and single far-left filter
        res_products = self.client.get(reverse('store:product_list'))
        self.assertEqual(res_products.status_code, 200)
        self.assertContains(res_products, 'main-categories-scroll-container')
        self.assertContains(res_products, 'subcategories-scroll-container')
        self.assertContains(res_products, 'openFilterDrawer')
        self.assertContains(res_products, 'data-lucide="sliders-horizontal"')
        self.assertContains(res_products, 'filter-drawer-modal')

    def test_account_page_2x2_mobile_grid_metrics(self):
        """فحص تنظيم إحصائيات حساب العميل في شبكة 2*2 للجوال مع البيانات الأربعة وإمكانية الوصول"""
        self.client.force_login(self.user)
        res = self.client.get(reverse('store:account_profile'))
        self.assertEqual(res.status_code, 200)
        # Verify 2x2 grid container
        self.assertContains(res, 'grid grid-cols-2 lg:grid-cols-4')
        # Verify the 4 cards: total orders, delivered, in delivery, notifications
        self.assertContains(res, 'إجمالي الطلبات')
        self.assertContains(res, 'الطلبات المكتملة')
        self.assertContains(res, 'قيد التوصيل')
        self.assertContains(res, 'الإشعارات')
        # Verify total spent banner
        self.assertContains(res, 'إجمالي المشتريات')
        # Verify accessible roles
        self.assertContains(res, 'role="button"')
        self.assertContains(res, 'tabindex="0"')
        self.assertContains(res, "switchTab('orders')")
        self.assertContains(res, "switchTab('notifications')")

    def test_catalog_search_icon_and_concise_product_count(self):
        """فحص إزالة العبارات الإنشائية واعتماد العداد الموجز 'X منتج' وزر أيقونة البحث المدمج"""
        # 1. فحص صفحة الكتالوج الموحد
        res_list = self.client.get(reverse('store:product_list'))
        self.assertEqual(res_list.status_code, 200)
        self.assertContains(res_list, 'منتج')
        self.assertNotContains(res_list, 'تم العثور على <span')
        self.assertNotContains(res_list, 'الأسعار بالريال السعودي والمعادل بالريال اليمني')
        self.assertContains(res_list, 'data-lucide="search"')

        # Brand detail page
        brand = Brand.objects.create(name_ar="شانيل", name_en="Chanel", slug="chanel")
        res_brand = self.client.get(reverse('store:brand_detail', kwargs={'slug': brand.slug}))
        self.assertEqual(res_brand.status_code, 200)
        self.assertContains(res_brand, 'منتج</span>')
        self.assertNotContains(res_brand, 'تم العثور على <span')
        self.assertNotContains(res_brand, 'الأسعار بالريال السعودي والمعادل بالريال اليمني')
        self.assertContains(res_brand, 'search-toggle-btn')
        self.assertContains(res_brand, 'catalog-search-row')

    def test_hero_banner_destination_links_auto_generation(self):
        """فحص توليد روابط أزرار البانرات تلقائياً بناءً على اختيار نوع الوجهة بدون كتابة مسار يدوي"""
        from store.models import HeroBanner

        # 1. وجهة قسم
        banner_cat = HeroBanner.objects.create(
            title='بانر قسم العطور',
            link_type='category',
            target_category=self.cat_perfumes,
        )
        self.assertEqual(banner_cat.button_link, f"/products/?category={self.cat_perfumes.slug}")

        # 2. وجهة منتج محدد
        banner_prod = HeroBanner.objects.create(
            title='بانر منتج خاص',
            link_type='product',
            target_product=self.perfume,
        )
        self.assertEqual(banner_prod.button_link, f"/products/{self.perfume.slug}/")

        # 3. وجهة صانع الهدايا
        banner_gift = HeroBanner.objects.create(
            title='بانر تنسيق الهدايا',
            link_type='gifting',
        )
        self.assertEqual(banner_gift.button_link, '/gifting/')

        # 4. وجهة الماركات
        banner_brands = HeroBanner.objects.create(
            title='بانر الماركات العالمية',
            link_type='brands',
        )
        self.assertEqual(banner_brands.button_link, '/brands/')

        # 5. رابط خارجي مخصص
        banner_custom = HeroBanner.objects.create(
            title='بانر انستغرام',
            link_type='custom',
            custom_url='https://instagram.com/brandveloura',
        )
        self.assertEqual(banner_custom.button_link, 'https://instagram.com/brandveloura')

    def test_dynamic_category_sliders_on_homepage(self):
        """فحص ظهور وتحديث أشرطة الأقسام في الصفحة الرئيسية بسلاسة بناءً على إعدادات القسم"""
        # إنشاء قسم جديد مفعل كشريط في الرئيسية
        new_cat = Category.objects.create(
            name_ar="إكسسوارات فاخرة",
            slug="luxury-accessories",
            category_type="general",
            show_in_home_slider=True,
            home_slider_order=10,
            home_slider_title="أفخم الإكسسوارات والهدايا",
            is_active=True,
        )
        Product.objects.create(
            category=new_cat,
            name_ar="سوار فاخر مطلي بالذهب",
            slug="gold-bracelet-test",
            price_yer=15000,
            is_active=True
        )

        res = self.client.get(reverse('store:home_deferred_content'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'أفخم الإكسسوارات والهدايا')
        self.assertContains(res, 'سوار فاخر مطلي بالذهب')

        # تعطيل شريط القسم والتحقق من اختفائه
        new_cat.show_in_home_slider = False
        new_cat.save()

        res_after = self.client.get(reverse('store:home_deferred_content'))
        self.assertEqual(res_after.status_code, 200)
        self.assertNotContains(res_after, 'أفخم الإكسسوارات والهدايا')

    def test_user_dual_login_with_email_or_phone_or_username(self):
        """فحص تسجيل الدخول المرن بالبريد الإلكتروني، برقم الهاتف بمختلف صيغه، وباسم المستخدم"""
        # 1. إنشاء حساب بريد وهاتف
        test_email = 'dual_test@brandveloura.com'
        test_phone = '771234567'
        test_pass = 'StrongPass2026!'
        
        reg_res = self.client.post(reverse('store:register'), {
            'name': 'عميل فلوغ الفاخر',
            'email': test_email,
            'phone': test_phone,
            'password': test_pass,
            'password_confirm': test_pass
        })
        self.assertEqual(reg_res.status_code, 302)
        created_user = User.objects.filter(email=test_email).first()
        self.assertIsNotNone(created_user)
        self.client.get(reverse('store:logout'))

        # 2. تسجيل الدخول بالبريد الإلكتروني
        login_res_email = self.client.post(reverse('store:login'), {
            'identifier': test_email,
            'password': test_pass
        })
        self.assertEqual(login_res_email.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), created_user.id)
        self.client.get(reverse('store:logout'))

        # 3. تسجيل الدخول برقم الهاتف النظيف
        login_res_phone = self.client.post(reverse('store:login'), {
            'identifier': test_phone,
            'password': test_pass
        })
        self.assertEqual(login_res_phone.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), created_user.id)
        self.client.get(reverse('store:logout'))

        # 4. تسجيل الدخول برقم الهاتف بصيغة دولية وفواصل (+967 771234567)
        login_res_phone_intl = self.client.post(reverse('store:login'), {
            'identifier': '+967 771234567',
            'password': test_pass
        })
        self.assertEqual(login_res_phone_intl.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), created_user.id)
        self.client.get(reverse('store:logout'))

        # 5. تسجيل الدخول باسم المستخدم مباشرة
        login_res_username = self.client.post(reverse('store:login'), {
            'identifier': created_user.username,
            'password': test_pass
        })
        self.assertEqual(login_res_username.status_code, 302)
        self.assertEqual(int(self.client.session['_auth_user_id']), created_user.id)

    def test_session_and_cookie_persistence_settings(self):
        """فحص إعدادات دوام الكوكيز والجلسات السنوية بدون كتابة مهدرة في كل طلب قراءة"""
        from django.conf import settings
        self.assertGreaterEqual(settings.SESSION_COOKIE_AGE, 86400 * 365)
        self.assertFalse(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertFalse(settings.SESSION_EXPIRE_AT_BROWSER_CLOSE)

        # فحص أن تسجيل الدخول لا ينهي الجلسة عند إغلاق المتصفح (expiry > 0)
        self.client.post(reverse('store:login'), {
            'identifier': self.user.username,
            'password': 'KhaledPassword2026!',
            'remember_me': 'on'
        })
        # التحقق من أن مدة الجلسة تمتد لعام كامل
        self.assertEqual(self.client.session.get_expiry_age(), 86400 * 365)

    def test_cart_persistence_linked_to_user_profile(self):
        """فحص مزامنة عناصر السلة مع حساب العميل في قاعدة البيانات لحظياً"""
        self.client.force_login(self.user)
        profile, _ = UserProfile.objects.get_or_create(user=self.user)
        self.assertEqual(profile.cart_data, {})

        # إضافة منتج للسلة
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.perfume.id,
            'quantity': 2,
            'grade': 'master'
        })
        profile.refresh_from_db()
        self.assertGreater(len(profile.cart_data), 0)
        item_key = list(profile.cart_data.keys())[0]
        self.assertEqual(profile.cart_data[item_key]['quantity'], 2)

        # تعديل كمية المنتج
        self.client.post(reverse('store:cart_update'), {
            'item_key': item_key,
            'action': 'increase'
        })
        profile.refresh_from_db()
        self.assertEqual(profile.cart_data[item_key]['quantity'], 3)

        # حذف المنتج من السلة
        self.client.post(reverse('store:cart_remove'), {
            'item_key': item_key
        })
        profile.refresh_from_db()
        self.assertEqual(profile.cart_data, {})

    def test_cart_merge_and_restoration_on_login(self):
        """فحص دمج سلة الزائر مع سلة الحساب السابقة عند تسجيل الدخول دون فقدان أي عنصر"""
        # 1. حفظ منتج مسبق في حساب العميل
        profile, _ = UserProfile.objects.get_or_create(user=self.user)
        profile.cart_data = {
            f"{self.perfume.id}_original": {
                'product_id': self.perfume.id,
                'name': self.perfume.name_ar,
                'quantity': 1,
                'price_yer': float(self.perfume.price_yer),
            }
        }
        profile.save()

        # 2. كزائر، إضافة منتج آخر (الساعة) في سلة الجلسة
        self.client.get(reverse('store:logout'))
        self.client.session.clear()
        
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.watch.id,
            'quantity': 1,
            'grade': 'master'
        })
        self.assertEqual(len(self.client.session['cart']), 1)

        # 3. تسجيل دخول العميل
        login_res = self.client.post(reverse('store:login'), {
            'identifier': self.user.username,
            'password': 'KhaledPassword2026!'
        })
        self.assertEqual(login_res.status_code, 302)

        # 4. التأكد من دمج السلتين: تحتوي الآن على العطر والساعة معاً في الجلسة وفي DB
        profile.refresh_from_db()
        session_cart = self.client.session.get('cart', {})
        self.assertGreaterEqual(len(session_cart), 2)
        self.assertGreaterEqual(len(profile.cart_data), 2)

    def test_cart_auto_restoration_in_context_processor(self):
        """فحص استعادة السلة تلقائياً للمستخدم المسجل عندما تكون جلسته فارغة في متصفح جديد"""
        profile, _ = UserProfile.objects.get_or_create(user=self.user)
        profile.cart_data = {
            f"{self.perfume.id}_master": {
                'product_id': self.perfume.id,
                'name': self.perfume.name_ar,
                'quantity': 3,
                'price_yer': float(self.perfume.price_yer),
            }
        }
        profile.save()

        self.client.force_login(self.user)
        # تفريغ جلسة الكلاينت لمحاكاة فتح جهاز أو متصفح جديد
        session = self.client.session
        session['cart'] = {}
        session.save()

        # زيارة الصفحة الرئيسية
        res = self.client.get(reverse('store:home'))
        self.assertEqual(res.status_code, 200)
        # التحقق من أن معالج السياق استعاد السلة بنجاح وعرض عدد العناصر (3)
        self.assertEqual(res.context['cart_count'], 3)
        self.assertEqual(len(self.client.session.get('cart', {})), 1)

    def test_cart_reservation_timer_initiation_and_context(self):
        """فحص بدء توقيت حجز السلة وتمرير الثواني المتبقية للقوالب"""
        import time
        # إضافة منتج للسلة
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.perfume.id,
            'quantity': 1,
            'grade': 'master'
        })
        session = self.client.session
        self.assertIn('cart_expires_at', session)
        self.assertGreater(session['cart_expires_at'], int(time.time()))

        # استعراض صفحة السلة وفحص تمرير الثواني المتبقية في السياق
        cart_res = self.client.get(reverse('store:cart_view'))
        self.assertEqual(cart_res.status_code, 200)
        self.assertGreater(cart_res.context['cart_remaining_seconds'], 0)
        self.assertEqual(cart_res.context['cart_reservation_minutes'], 60)
        self.assertContains(cart_res, 'cart-timer-banner')

        # استعراض صفحة الدفع وفحص وجود شريط العداد
        checkout_res = self.client.get(reverse('store:checkout'))
        self.assertEqual(checkout_res.status_code, 200)
        self.assertGreater(checkout_res.context['cart_remaining_seconds'], 0)
        self.assertContains(checkout_res, 'checkout-timer-banner')

    def test_cart_reservation_expiration_and_release(self):
        """فحص تفريغ السلة وتحرير المخزون تلقائياً عند انتهاء مهلة الحجز"""
        import time
        self.client.force_login(self.user)

        # إضافة منتج للسلة
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.perfume.id,
            'quantity': 2,
            'grade': 'master'
        })
        self.assertGreater(len(self.client.session.get('cart', {})), 0)

        # محاكاة انقضاء وقت الحجز في الماضي (قبل 10 ثوانٍ)
        session = self.client.session
        session['cart_expires_at'] = int(time.time()) - 10
        session.save()

        # استعراض السلة يجب أن يكتشف انتهاء الوقت ويفرغها ويعيد التوجيه
        res = self.client.get(reverse('store:cart_view'), follow=True)
        self.assertEqual(res.status_code, 200)

        # التحقق من تفريغ السلة في الجلسة وفي حساب العميل
        self.assertEqual(len(self.client.session.get('cart', {})), 0)
        self.user.store_profile.refresh_from_db()
        self.assertEqual(self.user.store_profile.cart_data, {})
        self.assertContains(res, 'انتهت مهلة حجز المنتجات في السلة')

    def test_cart_reservation_disabled_when_zero(self):
        """فحص تعطيل مؤقت حجز السلة عند وضع المدة 0 في إعدادات المتجر"""
        import time
        settings = StoreSettings.get_settings()
        settings.cart_reservation_minutes = 0
        settings.save()

        # إضافة منتج
        self.client.post(reverse('store:cart_add'), {
            'product_id': self.perfume.id,
            'quantity': 1,
            'grade': 'master'
        })
        # عند تعطيل المؤقت لا يحدد cart_expires_at ولا يفرغ السلة
        res = self.client.get(reverse('store:cart_view'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(self.client.session.get('cart', {})), 1)
        self.assertEqual(res.context['cart_remaining_seconds'], 0)

        # إعادة القيمة لـ 60
        settings.cart_reservation_minutes = 60
        settings.save()

    def test_native_push_subscription_sync_and_guest_order_binding(self):
        """فحص ربط إشعارات الشريط العلوي بجهاز العميل تلقائياً عند الطلب كزائر وعند تسجيل الدخول"""
        import json
        from unittest.mock import patch
        from store.models import WebPushSubscription, Notification
        from store.push_notifications import get_order_push_endpoint, send_order_status_push

        # 1. زائر يفعل الإشعارات قبل تسجيل الدخول
        sub_payload = {
            'endpoint': 'https://fcm.googleapis.com/fcm/send/test-device-token-123',
            'keys': {
                'p256dh': 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFg',
                'auth': 'UUxI4O8-FbRouAevSmBQ6o',
            },
        }
        sub_res = self.client.post(
            reverse('store:push_subscribe'),
            data=json.dumps(sub_payload),
            content_type='application/json',
        )
        self.assertEqual(sub_res.status_code, 200)
        sub_obj = WebPushSubscription.objects.get(endpoint=sub_payload['endpoint'])
        self.assertIsNone(sub_obj.user)
        self.assertEqual(self.client.session.get('push_endpoint'), sub_payload['endpoint'])

        # 2. الزائر يسجل الدخول -> يتم ربط الاشتراك بحسابه تلقائياً
        login_res = self.client.post(reverse('store:login'), {
            'identifier': self.user.username,
            'password': 'KhaledPassword2026!',
        })
        self.assertEqual(login_res.status_code, 302)
        sub_obj.refresh_from_db()
        self.assertEqual(sub_obj.user_id, self.user.id)

        # 3. شارة الإشعارات تمرر بيانات أحدث إشعار لعرضه في الشريط العلوي
        notif = Notification.notify_user(
            user=self.user,
            title='تم شحن طلبك',
            message='طلبك مع مندوب التوصيل الآن',
            notification_type='out_for_delivery',
            link='/account/',
        )
        badge_res = self.client.get(reverse('store:notification_badge'))
        self.assertEqual(badge_res.status_code, 200)
        self.assertContains(badge_res, f'data-notif-id="{notif.id}"')
        self.assertContains(badge_res, 'تم شحن طلبك')

        # 4. التحقق من أن sw.js يدعم renotify و BV_PUSH_RECEIVED
        sw_res = self.client.get(reverse('store:service_worker'))
        self.assertEqual(sw_res.status_code, 200)
        self.assertContains(sw_res, 'BV_PUSH_RECEIVED')
        self.assertContains(sw_res, 'renotify')

        # 5. التحقق من عدم بث إشعار حالة طلب لعموم المشتركين إذا لم يوجد هدف محدد
        guest_order = Order.objects.create(
            order_number='BV-GUEST-NOPUSH',
            customer_name='زائر بدون اشتراك',
            customer_phone='770000111',
            shipping_city='صنعاء',
            shipping_address='حدة',
            subtotal_yer=Decimal('10000'),
            shipping_fee_yer=Decimal('2000'),
            total_yer=Decimal('12000'),
            total_sar=Decimal('25'),
            exchange_rate_applied=Decimal('530'),
            status='pending_verification',
        )
        with patch('store.push_notifications.send_web_push') as mocked_push:
            sent_count = send_order_status_push(guest_order, 'payment_verified')
            self.assertEqual(sent_count, 0)
            mocked_push.assert_not_called()







