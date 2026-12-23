from decimal import Decimal
from django.test import TestCase, Client
from django.urls import reverse

from store.models import (
    Brand,
    Category,
    GiftBundle,
    PaymentAccount,
    Product,
    ShippingZone,
    StoreSettings,
)


class UxSeoGiftingUpgradesTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.settings_obj = StoreSettings.get_settings()
        self.settings_obj.gift_wrapping_fee_yer = Decimal('2000.00')
        self.settings_obj.yer_per_sar = Decimal('530.00')
        self.settings_obj.save()

        self.cat_perfumes = Category.objects.create(
            name_ar='عطور فاخرة',
            name_en='Perfumes',
            slug='perfumes',
            category_type='perfumes',
            is_active=True,
        )
        self.cat_watches = Category.objects.create(
            name_ar='ساعات فاخرة',
            name_en='Watches',
            slug='watches',
            category_type='watches',
            is_active=True,
        )

        self.brand_dior = Brand.objects.create(
            name_ar='ديور',
            name_en='Dior',
            slug='dior',
            is_active=True,
        )
        self.brand_chanel = Brand.objects.create(
            name_ar='شانيل',
            name_en='Chanel',
            slug='chanel',
            is_active=True,
        )
        self.brand_extra = Brand.objects.create(
            name_ar='أمواج',
            name_en='Amouage',
            slug='amouage',
            is_active=True,
        )

        self.perfume1 = Product.objects.create(
            category=self.cat_perfumes,
            brand=self.brand_dior,
            brand_name='Dior',
            name_ar='عطر سوفاج إليكسير',
            name_en='Sauvage Elixir',
            slug='sauvage-elixir',
            description='عطر رجالي فاخر بتركيز عالي',
            price_yer=Decimal('25000.00'),
            has_grades=True,
            price_master_yer=Decimal('15000.00'),
            price_original_yer=Decimal('45000.00'),
            stock_quantity=10,
            specifications={'الحجم': '100 مل', 'التركيز': 'إليكسير'},
            is_active=True,
            is_featured=True,
        )
        self.perfume2 = Product.objects.create(
            category=self.cat_perfumes,
            brand=self.brand_chanel,
            brand_name='Chanel',
            name_ar='عطر بلو دي شانيل',
            name_en='Bleu de Chanel',
            slug='bleu-de-chanel',
            price_yer=Decimal('20000.00'),
            stock_quantity=8,
            is_active=True,
        )
        self.watch1 = Product.objects.create(
            category=self.cat_watches,
            brand_name='Rolex',
            name_ar='ساعة رولكس ديت جست',
            name_en='Rolex Datejust',
            slug='rolex-datejust',
            price_yer=Decimal('30000.00'),
            stock_quantity=5,
            is_active=True,
        )

        self.zone = ShippingZone.objects.create(
            city_name='صنعاء',
            delivery_fee_yer=Decimal('1000.00'),
            is_active=True,
        )
        self.pm_wallet = PaymentAccount.objects.create(
            provider_name='محفظة جوالي',
            account_number='777123456',
            account_holder_name='محمد علي الفيلوري',
            currency='YER',
            bank_country='YE',
            is_cod=False,
            is_active=True,
        )
        self.pm_cod = PaymentAccount.objects.create(
            provider_name='الدفع عند الاستلام',
            currency='YER',
            bank_country='YE',
            is_cod=True,
            is_active=True,
        )

    # 1. Live Search Suggestions API
    def test_search_suggestions_partial_and_fuzzy_capped_at_5(self):
        # Create 6 more perfumes matching "سوفاج" to verify 5-item cap
        for i in range(6):
            Product.objects.create(
                category=self.cat_perfumes,
                brand=self.brand_dior,
                brand_name='Dior',
                name_ar=f'عطر سوفاج إصدار {i + 1}',
                name_en=f'Sauvage Edition {i + 1}',
                slug=f'sauvage-ed-{i + 1}',
                price_yer=Decimal('18000.00'),
                stock_quantity=5,
                is_active=True,
            )

        url = reverse('store:search_suggestions')

        # Empty query
        res_empty = self.client.get(url, {'q': ''})
        self.assertEqual(res_empty.status_code, 200)
        self.assertEqual(res_empty.json()['suggestions'], [])

        # Half-word Arabic prefix ("سوف") -> returns max 5 with thumbnails
        res_partial = self.client.get(url, {'q': 'سوف'})
        self.assertEqual(res_partial.status_code, 200)
        data = res_partial.json()
        self.assertEqual(len(data['suggestions']), 5)
        first = data['suggestions'][0]
        self.assertIn('سوفاج', first['name_ar'])
        self.assertTrue(first['thumbnail_url'])
        self.assertTrue(first['url'].startswith('/products/'))
        self.assertEqual(first['brand'], 'ديور')

        # Slight typo / fuzzy match ("سوفج") still suggests Sauvage
        res_fuzzy = self.client.get(url, {'q': 'سوفج'})
        self.assertEqual(res_fuzzy.status_code, 200)
        fuzzy_names = [s['name_ar'] for s in res_fuzzy.json()['suggestions']]
        self.assertTrue(any('سوفاج' in n for n in fuzzy_names))

        # English partial ("bleu")
        res_en = self.client.get(url, {'q': 'bleu'})
        self.assertEqual(res_en.status_code, 200)
        self.assertTrue(any(s['name_ar'] == 'عطر بلو دي شانيل' for s in res_en.json()['suggestions']))

    # 2. Anti-zoom viewport & CSS
    def test_base_template_prevents_zoom(self):
        res = self.client.get(reverse('store:home'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')
        self.assertIn('maximum-scale=1.0, user-scalable=no', html)
        self.assertIn('touch-action: manipulation', html)
        self.assertIn('font-size: 16px !important', html)
        self.assertIn('data-bv-search-input="desktop"', html)
        self.assertIn('data-bv-search-dropdown="desktop"', html)
        self.assertIn('data-bv-search-input="mobile"', html)
        self.assertIn('data-bv-search-dropdown="mobile"', html)

    # 3 & 7. Product card brand under name + Add-to-cart form hooks & HX-Trigger
    def test_product_card_brand_and_add_to_cart_hooks(self):
        res = self.client.get(reverse('store:home_deferred_content'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')
        self.assertIn('bv-add-to-cart-form', html)
        self.assertIn('bv-add-to-cart-btn', html)
        self.assertIn('Dior', html)

        add_res = self.client.post(
            reverse('store:cart_add'),
            {'product_id': self.perfume1.id, 'quantity': 1, 'grade': 'master'},
        )
        self.assertEqual(add_res.status_code, 200)
        self.assertEqual(add_res.headers.get('HX-Trigger'), 'cartUpdated')

    # 4, 5, 6, 13. Gifting: all brands, uncapped products + show all, no bottom void, wrapping unchecked & total 0
    def test_gifting_all_brands_show_all_and_zero_default_wrapping(self):
        res = self.client.get(reverse('store:gift_builder'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')

        # Item #4: All active brands including brand_extra ("أمواج") even with 0 products
        self.assertIn('أمواج', res.context['perfume_brands'])
        self.assertIn('ديور', res.context['perfume_brands'])
        self.assertIn('شانيل', res.context['perfume_brands'])

        # Item #5: Show All buttons present
        self.assertIn('id="perfumes-show-all-btn"', html)
        self.assertIn('id="accessories-show-all-btn"', html)

        # Item #6: Compact bottom padding (no pb-28 sm:pb-32)
        self.assertNotIn('pb-28 sm:pb-32', html)

        # Item #13: Wrapping checkbox is NOT checked by default
        idx = html.index('id="is_luxury_wrapping_checkbox"')
        snippet = html[idx:idx + 260]
        self.assertNotIn('checked', snippet)

        # Item #13: Live calculate with 0 items + wrapping=true returns total 0
        calc_empty = self.client.post(
            reverse('store:gift_calculate'),
            {'is_luxury_gift_wrapping': 'true'},
        )
        self.assertEqual(calc_empty.status_code, 200)
        self.assertEqual(calc_empty.context['total_yer'], Decimal('0.00'))

        # Without wrapping, total = perfume price only (no 2000)
        calc_no_wrap = self.client.post(
            reverse('store:gift_calculate'),
            {'perfume_id': [str(self.perfume2.id)]},
        )
        self.assertEqual(calc_no_wrap.status_code, 200)
        self.assertEqual(calc_no_wrap.context['total_yer'], Decimal('20000.00'))

        # With wrapping explicitly selected, total = perfume + 2000
        calc_with_wrap = self.client.post(
            reverse('store:gift_calculate'),
            {'perfume_id': [str(self.perfume2.id)], 'is_luxury_gift_wrapping': 'true'},
        )
        self.assertEqual(calc_with_wrap.status_code, 200)
        self.assertEqual(calc_with_wrap.context['total_yer'], Decimal('22000.00'))

    # 8. SEO for brand aliases & specific perfume names
    def test_seo_brand_aliases_sitemap_images_and_llms(self):
        home_html = self.client.get(reverse('store:home')).content.decode('utf-8')
        for alias in ['فيلورا', 'براند فيلورا', 'veloura', 'brandveloura', 'alternateName']:
            self.assertIn(alias, home_html)

        prod_html = self.client.get(reverse('store:product_detail', kwargs={'slug': self.perfume1.slug})).content.decode('utf-8')
        self.assertIn('عطر سوفاج إليكسير', prod_html)
        self.assertIn('Sauvage Elixir', prod_html)
        self.assertIn('فيلورا', prod_html)

        sitemap_xml = self.client.get(reverse('store:sitemap_xml')).content.decode('utf-8')
        self.assertIn('xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"', sitemap_xml)
        self.assertIn('/products/sauvage-elixir/', sitemap_xml)

        llms_txt = self.client.get(reverse('store:llms_txt')).content.decode('utf-8')
        self.assertIn('فيلورا', llms_txt)
        self.assertIn('براند فيلورا', llms_txt)
        self.assertIn('brandveloura', llms_txt)
        self.assertIn('عطر سوفاج إليكسير', llms_txt)

    # 9 & 10. Checkout large colorful payment cards + prominent account holder name
    def test_checkout_large_payment_cards_and_prominent_holder_name(self):
        self.client.post(
            reverse('store:cart_add'),
            {'product_id': self.perfume2.id, 'quantity': 1},
        )
        res = self.client.get(reverse('store:checkout'))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode('utf-8')
        self.assertIn('id="payment-method-cards-grid"', html)
        self.assertIn('payment-method-option-card', html)
        self.assertIn(f'id="holder-name-{self.pm_wallet.id}"', html)
        self.assertIn('محمد علي الفيلوري', html)
        self.assertIn('border-amber-400', html)

    # 11. PWA Service Worker & sidebar push activation
    def test_pwa_service_worker_and_push_ui(self):
        sw_res = self.client.get(reverse('store:service_worker'))
        self.assertEqual(sw_res.status_code, 200)
        sw_js = sw_res.content.decode('utf-8')
        self.assertIn('brand-veloura-pwa-v7', sw_js)
        self.assertIn('silent: false', sw_js)
        self.assertIn('pushsubscriptionchange', sw_js)

        home_html = self.client.get(reverse('store:home')).content.decode('utf-8')
        self.assertIn('id="sidebar-push-enable-btn"', home_html)

    # 12. Product Detail Page & Quick View Modal enhancements
    def test_product_detail_and_quick_view_order_guide_and_buy_now(self):
        detail_res = self.client.get(reverse('store:product_detail', kwargs={'slug': self.perfume1.slug}))
        self.assertEqual(detail_res.status_code, 200)
        detail_html = detail_res.content.decode('utf-8')
        self.assertIn('id="product-buy-now-btn"', detail_html)
        self.assertIn('طريقة إتمام الطلب بكل سهولة', detail_html)
        self.assertIn('بيانات ومواصفات المنتج', detail_html)
        self.assertIn('100 مل', detail_html)
        self.assertIn('bv-add-to-cart-form', detail_html)

        qv_res = self.client.get(reverse('store:product_modal', kwargs={'slug': self.perfume1.slug}))
        self.assertEqual(qv_res.status_code, 200)
        qv_html = qv_res.content.decode('utf-8')
        self.assertIn('modalBuyNow(this)', qv_html)
        self.assertIn('bv-add-to-cart-form', qv_html)

    # Regression checks: SVG sprite icons, HTMX-safe inline scripts, toast centering, SW badge
    def test_sprite_icons_htmx_reentry_and_toast_alignment(self):
        from pathlib import Path
        from django.conf import settings as django_settings

        sprite_path = Path(django_settings.BASE_DIR) / 'static' / 'icons' / 'lucide-sprite.svg'
        sprite_text = sprite_path.read_text(encoding='utf-8')
        for icon_id in ['banknote', 'landmark', 'user-check', 'zap', 'award', 'check-circle', 'bell-ring', 'layout-grid']:
            self.assertIn(f'id="{icon_id}"', sprite_text)

        # HTMX re-entry safety: no top-level const/let redeclarations in modal/detail/gifting scripts
        qv_html = self.client.get(reverse('store:product_modal', kwargs={'slug': self.perfume1.slug})).content.decode('utf-8')
        self.assertNotIn('const modalActiveCurrency', qv_html)
        self.assertIn('var modalActiveCurrency', qv_html)
        self.assertIn('if (!res.ok)', qv_html)

        detail_html = self.client.get(reverse('store:product_detail', kwargs={'slug': self.perfume1.slug})).content.decode('utf-8')
        self.assertNotIn('const detailActiveCurrency', detail_html)
        self.assertIn('var detailActiveCurrency', detail_html)
        self.assertIn('if (!res.ok)', detail_html)

        gift_html = self.client.get(reverse('store:gift_builder')).content.decode('utf-8')
        self.assertNotIn('let currentStep = 1;', gift_html)
        self.assertIn('var currentStep = 1;', gift_html)

        # Toast animation must not double-shift X inside already-centered #toast-container
        home_html = self.client.get(reverse('store:home')).content.decode('utf-8')
        self.assertNotIn('translate(-50%, -100%)', home_html)
        self.assertIn('translateY(-100%)', home_html)

        # Service Worker default badge uses 96px icon
        sw_js = self.client.get(reverse('store:service_worker')).content.decode('utf-8')
        self.assertIn("badge: '/static/icons/icon-96.png'", sw_js)

    # Regression checks: Gift builder navigation/tray spacing, date inputs, translated product specs
    def test_gift_builder_navigation_date_inputs_and_product_specs(self):
        from django.utils import timezone

        today_iso = timezone.localdate().isoformat()

        # 1. Gift builder tray Back button, custom HTMX trigger, and date input bounds/wrapping
        gift_html = self.client.get(reverse('store:gift_builder')).content.decode('utf-8')
        self.assertIn('id="tray-prev-btn"', gift_html)
        self.assertIn('hx-trigger="bvGiftCalc"', gift_html)
        self.assertIn('syncStepNavigationUI', gift_html)
        self.assertIn(f'min="{today_iso}"', gift_html)
        self.assertIn('min-w-0', gift_html)
        self.assertNotIn('pb-28 sm:pb-32', gift_html)

        # 2. Base template date input CSS normalization
        home_html = self.client.get(reverse('store:home')).content.decode('utf-8')
        self.assertIn('input[type="date"]', home_html)
        self.assertIn('appearance: none;', home_html)
        self.assertIn('min-width: 0;', home_html)

        # 3. Checkout gift date input bounds & styling
        self.client.post(reverse('store:cart_add'), {'product_id': self.perfume2.id, 'quantity': 1})
        checkout_html = self.client.get(reverse('store:checkout')).content.decode('utf-8')
        self.assertIn('id="gift_preferred_delivery_date"', checkout_html)
        self.assertIn(f'min="{today_iso}"', checkout_html)
        self.assertIn('appearance-none', checkout_html)

        # 4. Product detail translates English spec keys/values and joins lists cleanly
        spec_prod = Product.objects.create(
            category=self.cat_perfumes,
            brand=self.brand_dior,
            brand_name='Dior',
            name_ar='عطر مواصفات مترجمة',
            slug='translated-specs-perfume',
            price_yer=Decimal('22000.00'),
            stock_quantity=5,
            specifications={
                'gender': 'men',
                'volume_ml': '100',
                'top_notes': ['برغموت', 'فلفل'],
                'الحجم': '100 مل فاخر',
            },
            is_active=True,
        )
        detail_res = self.client.get(reverse('store:product_detail', kwargs={'slug': spec_prod.slug}))
        self.assertEqual(detail_res.status_code, 200)
        detail_html = detail_res.content.decode('utf-8')
        self.assertIn('الجنس', detail_html)
        self.assertIn('رجالي', detail_html)
        self.assertIn('برغموت، فلفل', detail_html)
        self.assertNotIn("['برغموت'", detail_html)
        self.assertIn('100 مل فاخر', detail_html)
        self.assertIn('بيانات ومواصفات المنتج', detail_html)
        self.assertIn('وصف المنتج', detail_html)
        self.assertNotIn('الوصف والمواصفات', detail_html)
        self.assertNotIn('المكونات العطرية', detail_html)

    # Regression checks: hx-boost-safe wizard CSS, decoupled calc bridge, and product/gift links outside cart forms
    def test_htmx_boost_safe_gift_wizard_and_product_links(self):
        # 1. Gift builder CSS lives inside <body> (after <body tag) so hx-boost preserves it
        gift_html = self.client.get(reverse('store:gift_builder')).content.decode('utf-8')
        body_pos = gift_html.index('<body')
        pane_style_pos = gift_html.index('.wizard-step-pane')
        self.assertGreater(pane_style_pos, body_pos)

        # 2. Steps 2, 3, and 4 start hidden (class + native hidden attr) while Step 1 is active
        self.assertIn('id="step-pane-1" class="wizard-step-pane active space-y-5"', gift_html)
        for step_num in (2, 3, 4):
            self.assertIn(
                f'id="step-pane-{step_num}" class="wizard-step-pane hidden space-y-5" hidden',
                gift_html,
            )

        # 3. Form has hx-boost="false" and no hx-target; decoupled #gift-calc-bridge carries HTMX calc attributes
        form_start = gift_html.index('id="gift-builder-form"')
        form_open_tag = gift_html[form_start:gift_html.index('>', form_start) + 1]
        self.assertIn('hx-boost="false"', form_open_tag)
        self.assertNotIn('hx-target="#gift-summary-card"', form_open_tag)
        bridge_start = gift_html.index('id="gift-calc-bridge"')
        bridge_open_tag = gift_html[bridge_start:gift_html.index('>', bridge_start) + 1]
        self.assertIn('hx-trigger="bvGiftCalc"', bridge_open_tag)
        self.assertIn('hx-include="#gift-builder-form"', bridge_open_tag)
        self.assertIn('hx-target="#gift-summary-card"', bridge_open_tag)

        # 4. Quick view modal closes </form> before #modal-full-product-link and disables hx-boost on it
        qv_html = self.client.get(reverse('store:product_modal', kwargs={'slug': self.perfume1.slug})).content.decode('utf-8')
        qv_form_close = qv_html.index('</form>', qv_html.index('id="modal-cart-form"'))
        qv_link_pos = qv_html.index('id="modal-full-product-link"')
        self.assertGreater(qv_link_pos, qv_form_close)
        qv_link_tag = qv_html[qv_html.rfind('<a', 0, qv_link_pos):qv_html.index('>', qv_link_pos) + 1]
        self.assertIn(f'href="/products/{self.perfume1.slug}/"', qv_link_tag)
        self.assertIn('hx-boost="false"', qv_link_tag)
        self.assertIn('closeQuickViewModal()', qv_link_tag)

        # 5. Product detail closes </form> before the gift builder link ("تجهيز كباقة إهداء ملكية")
        detail_html = self.client.get(reverse('store:product_detail', kwargs={'slug': self.perfume1.slug})).content.decode('utf-8')
        detail_form_close = detail_html.index('</form>', detail_html.index('id="product-detail-cart-form"'))
        gift_link_pos = detail_html.index('تجهيز كباقة إهداء ملكية')
        self.assertGreater(gift_link_pos, detail_form_close)
