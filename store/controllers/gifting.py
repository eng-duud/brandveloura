from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from ..models import Brand, GiftBundle, Product, StoreSettings
from ..cache_service import cache_get_or_set_safe, make_gift_builder_catalog_key
from .cart import refresh_cart_reservation, sync_cart_to_profile
from .helpers import (
    _get_wrapping_fee,
    _normalize_product_grade,
    _parse_int_id,
    _resolve_product_unit_price,
    _yer_to_sar,
)


def gift_bundle_detail_view(request, slug):
    """عرض تفاصيل باقة الإهداء الجاهزة ومحتوياتها ونسبة التوفير وزر الشراء المباشر أو التخصيص"""
    bundle = get_object_or_404(
        GiftBundle.objects.prefetch_related('items__product__images', 'items__product__category'),
        slug=slug,
        is_active=True,
    )
    settings = StoreSettings.get_settings()
    yer_per_sar = settings.yer_per_sar or Decimal('530.00')
    wrapping_fee = _get_wrapping_fee(settings)

    bundle_items = list(bundle.items.all())
    unavailable_item_ids = set()
    items_total_yer = Decimal('0.00')
    for item in bundle_items:
        p = item.product
        if not p or not p.is_active or p.stock_quantity < item.quantity:
            unavailable_item_ids.add(item.id)
        if p:
            p_price = _resolve_product_unit_price(p, item.grade)
            items_total_yer += (p_price * item.quantity)
    if bundle.includes_luxury_packaging:
        items_total_yer += wrapping_fee

    is_bundle_available = bool(bundle_items) and not unavailable_item_ids
    savings_yer = max(Decimal('0.00'), items_total_yer - bundle.price_yer)
    items_total_sar = _yer_to_sar(items_total_yer, yer_per_sar)
    savings_sar = _yer_to_sar(savings_yer, yer_per_sar) if savings_yer > 0 else 0

    context = {
        'bundle': bundle,
        'bundle_items': bundle_items,
        'is_bundle_available': is_bundle_available,
        'unavailable_item_ids': unavailable_item_ids,
        'items_total_yer': items_total_yer,
        'items_total_sar': items_total_sar,
        'savings_yer': savings_yer,
        'savings_sar': savings_sar,
        'wrapping_fee': wrapping_fee,
        'yer_per_sar': yer_per_sar,
    }
    return render(request, 'store/gift_bundle_detail.html', context)


@require_POST
def gift_bundle_order_direct(request, slug):
    """شراء باقة الإهداء الجاهزة مباشرة عبر POST مع فحص المخزون وتوجيه العميل لصفحة إتمام الطلب"""
    bundle = get_object_or_404(
        GiftBundle.objects.prefetch_related('items__product'),
        slug=slug,
        is_active=True,
    )
    b_items = list(bundle.items.all())
    if any((not bi.product or not bi.product.is_active or bi.product.stock_quantity < bi.quantity) for bi in b_items):
        messages.error(request, f'عذراً، أحد منتجات الباقة ({bundle.title_ar}) غير متوفر بالكمية المطلوبة حالياً.')
        return redirect('store:gift_bundle_detail', slug=bundle.slug)

    cart = request.session.get('cart', {})

    b_key = f"bundle_{bundle.id}"
    cart[b_key] = {
        'product_id': bundle.id,
        'is_bundle': True,
        'bundle_id': bundle.id,
        'name': bundle.title_ar,
        'brand': 'Brand Veloura',
        'price_yer': float(bundle.price_yer),
        'image_url': bundle.primary_image_url,
        'quantity': 1,
        'variant_info': f"باقة جاهزة ({len(b_items)} عناصر)",
        'grade': '',
    }
    request.session['cart'] = cart
    request.session.modified = True
    sync_cart_to_profile(request)
    refresh_cart_reservation(request)

    recipient_name = request.POST.get('recipient_name', '').strip()
    recipient_phone = request.POST.get('recipient_phone', '').strip()
    gift_card_sender = request.POST.get('gift_card_sender', '').strip()
    gift_card_recipient = request.POST.get('gift_card_recipient', '').strip() or recipient_name
    gift_card_message = request.POST.get('gift_card_message', '').strip()
    preferred_date = request.POST.get('preferred_delivery_date', '').strip() or None
    if preferred_date:
        try:
            parsed_d = datetime.strptime(preferred_date, '%Y-%m-%d').date()
            today = timezone.localdate()
            if parsed_d < today:
                preferred_date = (today + timedelta(days=1)).isoformat()
        except (ValueError, TypeError):
            preferred_date = None

    request.session['gift_data'] = {
        'is_gift': True,
        'recipient_name': recipient_name,
        'recipient_phone': recipient_phone,
        'gift_card_sender': gift_card_sender,
        'gift_card_recipient': gift_card_recipient,
        'gift_card_message': gift_card_message,
        'is_luxury_gift_wrapping': bundle.includes_luxury_packaging,
        'preferred_delivery_date': preferred_date,
        'hide_invoice_prices': True,
    }
    request.session.modified = True
    messages.success(request, f"تم اختيار ({bundle.title_ar}) كهدية، يرجى استكمال بيانات المستلم وتأكيد الطلب.")
    return redirect('store:checkout')


def gift_builder_view(request):
    """صانع الهدية الملكي: معالج 4 خطوات تفاعلي أنيق مع شريط تقدم وخيارات التخصيص الكاملة"""
    settings = StoreSettings.get_settings()
    yer_per_sar = settings.yer_per_sar or Decimal('530.00')
    wrapping_fee = _get_wrapping_fee(settings)

    if request.method == 'POST':
        post_bundle_id = _parse_int_id(request.POST.get('bundle_id'))
        perfume_ids = request.POST.getlist('perfume_id')
        if not perfume_ids and request.POST.get('perfume_id'):
            perfume_ids = [request.POST.get('perfume_id')]
        perfume_ids = [p for p in perfume_ids if p]

        perfume_grade_default = request.POST.get('perfume_grade', 'original')

        accessory_ids = request.POST.getlist('accessory_id')
        if not accessory_ids and request.POST.get('accessory_id'):
            accessory_ids = [request.POST.get('accessory_id')]
        accessory_ids = [a for a in accessory_ids if a]

        recipient_name = request.POST.get('recipient_name', '').strip()
        recipient_phone = request.POST.get('recipient_phone', '').strip()
        gift_card_sender = request.POST.get('gift_card_sender', '').strip()
        gift_card_recipient = request.POST.get('gift_card_recipient', '').strip() or recipient_name
        gift_card_message = request.POST.get('gift_card_message', '').strip()
        preferred_delivery_date = request.POST.get('preferred_delivery_date', '').strip() or None
        is_luxury_gift_wrapping = request.POST.get('is_luxury_gift_wrapping') in ['true', '1', 'on']

        if preferred_delivery_date:
            try:
                parsed_d = datetime.strptime(preferred_delivery_date, '%Y-%m-%d').date()
                today = timezone.localdate()
                if parsed_d < today:
                    preferred_delivery_date = (today + timedelta(days=1)).isoformat()
            except (ValueError, TypeError):
                preferred_delivery_date = None

        cart = request.session.get('cart', {})

        if post_bundle_id:
            bundle_obj = GiftBundle.objects.prefetch_related('items__product').filter(id=post_bundle_id, is_active=True).first()
            if bundle_obj:
                b_items = list(bundle_obj.items.all())
                if any((not bi.product or not bi.product.is_active or bi.product.stock_quantity < bi.quantity) for bi in b_items):
                    messages.error(request, f'عذراً، أحد منتجات الباقة ({bundle_obj.title_ar}) غير متوفر بالكمية المطلوبة.')
                    return redirect('store:gift_builder')
                b_key = f"bundle_{bundle_obj.id}"
                cart[b_key] = {
                    'product_id': bundle_obj.id,
                    'is_bundle': True,
                    'bundle_id': bundle_obj.id,
                    'name': bundle_obj.title_ar,
                    'brand': 'Brand Veloura',
                    'price_yer': float(bundle_obj.price_yer),
                    'image_url': bundle_obj.primary_image_url,
                    'quantity': 1,
                    'variant_info': f"باقة جاهزة ({len(b_items)} عناصر)",
                    'grade': '',
                }
                bundle_pids = {bi.product_id for bi in b_items}
                parsed_extra_acc = [
                    aid_int for aid in accessory_ids
                    for aid_int in [_parse_int_id(aid)]
                    if aid_int and aid_int not in bundle_pids
                ]
                extra_acc_map = Product.objects.filter(id__in=parsed_extra_acc, is_active=True).select_related('category').in_bulk() if parsed_extra_acc else {}
                for aid_int in parsed_extra_acc:
                    acc_obj = extra_acc_map.get(aid_int)
                    if acc_obj and acc_obj.stock_quantity > 0:
                        a_key = f"{acc_obj.id}_acc_gift"
                        cart[a_key] = {
                            'product_id': acc_obj.id,
                            'name': acc_obj.name_ar,
                            'brand': acc_obj.brand_name,
                            'price_yer': float(acc_obj.price_yer),
                            'image_url': acc_obj.primary_image_url,
                            'quantity': 1,
                            'variant_info': f"إضافة للباقة ({acc_obj.category.name_ar if acc_obj.category else 'ملحق'})",
                            'grade': '',
                        }
            else:
                bundle_prod = get_object_or_404(Product, id=post_bundle_id, is_active=True)
                if bundle_prod.stock_quantity <= 0:
                    messages.error(request, f'عذراً، ({bundle_prod.name_ar}) نفد من المخزون حالياً.')
                    return redirect('store:gift_builder')
                b_key = f"bundle_{bundle_prod.id}"
                cart[b_key] = {
                    'product_id': bundle_prod.id,
                    'name': bundle_prod.name_ar,
                    'brand': bundle_prod.brand_name or 'Brand Veloura',
                    'price_yer': float(bundle_prod.price_yer),
                    'image_url': bundle_prod.primary_image_url,
                    'quantity': 1,
                    'variant_info': 'باقة جاهزة',
                    'grade': '',
                }
        else:
            parsed_perfume_ids = [pid_int for pid in perfume_ids for pid_int in [_parse_int_id(pid)] if pid_int]
            parsed_acc_ids = [aid_int for aid in accessory_ids for aid_int in [_parse_int_id(aid)] if aid_int]
            if not parsed_perfume_ids and not parsed_acc_ids:
                messages.warning(request, 'يرجى اختيار عطر أو ملحق واحد على الأقل لتجهيز باقة الإهداء.')
                return redirect('store:gift_builder')

            for pid_int in parsed_perfume_ids:
                perfume_obj = get_object_or_404(Product, id=pid_int, is_active=True)
                if perfume_obj.stock_quantity <= 0:
                    messages.error(request, f'عذراً، العطر ({perfume_obj.name_ar}) نفد من المخزون حالياً.')
                    return redirect('store:gift_builder')
                p_grade = request.POST.get(f'grade_{pid_int}') or perfume_grade_default
                effective_grade, _, p_price_dec = _normalize_product_grade(perfume_obj, p_grade)
                p_price = float(p_price_dec)
                grade_name = ('ماستر' if effective_grade == 'master' else 'أصلي') if effective_grade else 'قياسي'
                p_key = f"{perfume_obj.id}_{effective_grade or 'std'}_gift"
                cart[p_key] = {
                    'product_id': perfume_obj.id,
                    'name': perfume_obj.name_ar,
                    'brand': perfume_obj.brand_name,
                    'price_yer': p_price,
                    'image_url': perfume_obj.primary_image_url,
                    'quantity': 1,
                    'variant_info': f"باقة إهداء ({grade_name})",
                    'grade': effective_grade,
                }

            acc_map = Product.objects.filter(id__in=parsed_acc_ids, is_active=True).select_related('category').in_bulk() if parsed_acc_ids else {}
            for aid_int in parsed_acc_ids:
                acc_obj = acc_map.get(aid_int)
                if acc_obj and acc_obj.stock_quantity > 0:
                    a_key = f"{acc_obj.id}_acc_gift"
                    cart[a_key] = {
                        'product_id': acc_obj.id,
                        'name': acc_obj.name_ar,
                        'brand': acc_obj.brand_name,
                        'price_yer': float(acc_obj.price_yer),
                        'image_url': acc_obj.primary_image_url,
                        'quantity': 1,
                        'variant_info': f"ملحق إهداء ({acc_obj.category.name_ar if acc_obj.category else 'إكسسوار'})",
                        'grade': '',
                    }

        request.session['cart'] = cart
        request.session.modified = True
        sync_cart_to_profile(request)
        refresh_cart_reservation(request)
        request.session['gift_data'] = {
            'is_gift': True,
            'recipient_name': recipient_name,
            'recipient_phone': recipient_phone,
            'gift_card_sender': gift_card_sender,
            'gift_card_recipient': gift_card_recipient,
            'gift_card_message': gift_card_message,
            'is_luxury_gift_wrapping': is_luxury_gift_wrapping,
            'preferred_delivery_date': preferred_delivery_date,
            'hide_invoice_prices': True,
        }
        request.session.modified = True
        return redirect('store:checkout')

    bundle_slug = request.GET.get('bundle_slug') or request.GET.get('bundle')
    bundle_id = _parse_int_id(request.GET.get('bundle_id'))
    selected_gift_bundle = None
    selected_bundle = None

    if bundle_slug:
        selected_gift_bundle = GiftBundle.objects.filter(slug=bundle_slug, is_active=True).prefetch_related('items__product__images').first()
    elif bundle_id:
        selected_gift_bundle = GiftBundle.objects.filter(id=bundle_id, is_active=True).prefetch_related('items__product__images').first()
        if not selected_gift_bundle:
            selected_bundle = Product.objects.filter(id=bundle_id, is_active=True).first()

    perfume_id = _parse_int_id(request.GET.get('perfume_id'))
    selected_perfume = Product.objects.filter(id=perfume_id, is_active=True).first() if perfume_id else None
    accessory_id = _parse_int_id(request.GET.get('accessory_id'))
    selected_accessory = Product.objects.filter(id=accessory_id, is_active=True).first() if accessory_id else None

    initial_grade = request.GET.get('grade', 'all').strip().lower()
    if initial_grade not in ['all', 'original', 'master']:
        initial_grade = 'all'

    def _build_gift_catalog():
        perfume_q = (
            Q(category__category_type='perfumes') |
            Q(category__parent__category_type='perfumes') |
            Q(category__slug__icontains='perfume') |
            Q(category__name_ar__icontains='عطر') |
            Q(category__name_ar__icontains='عطور') |
            Q(name_ar__icontains='عطر')
        )
        perfumes_base = Product.objects.filter(
            perfume_q, is_active=True
        ).exclude(category__category_type='bundles').select_related('category', 'brand').prefetch_related('images')

        perfumes_list = list(perfumes_base.filter(stock_quantity__gt=0).order_by('-is_featured', '-is_best_seller', '-created_at'))
        if not perfumes_list:
            perfumes_list = list(perfumes_base.order_by('-is_featured', '-is_best_seller', '-created_at'))
        if not perfumes_list:
            perfumes_list = list(Product.objects.filter(is_active=True).exclude(category__category_type='bundles').select_related('category', 'brand').prefetch_related('images').order_by('-is_featured', '-created_at'))

        acc_q = (
            Q(category__category_type__in=['watches', 'cosmetics', 'care']) |
            Q(category__parent__category_type__in=['watches', 'cosmetics', 'care']) |
            Q(category__slug__in=['watches', 'cosmetics', 'care']) |
            Q(category__name_ar__icontains='ساع') |
            Q(category__name_ar__icontains='مكياج') |
            Q(category__name_ar__icontains='تجميل') |
            Q(category__name_ar__icontains='عناية')
        )
        selected_perfume_pids = {p.id for p in perfumes_list}
        accessories_base = Product.objects.filter(
            acc_q, is_active=True
        ).exclude(category__category_type='bundles').exclude(id__in=selected_perfume_pids).select_related('category', 'brand').prefetch_related('images')

        accessories_list = list(accessories_base.filter(stock_quantity__gt=0).order_by('-is_featured', '-created_at'))
        if not accessories_list:
            accessories_list = list(accessories_base.order_by('-is_featured', '-created_at'))
        if not accessories_list:
            accessories_list = list(Product.objects.filter(is_active=True).exclude(category__category_type='bundles').exclude(id__in=selected_perfume_pids).select_related('category', 'brand').prefetch_related('images').order_by('-is_featured', '-created_at'))

        bundles_list = list(
            GiftBundle.objects.filter(is_active=True)
            .prefetch_related('items__product__images')
            .order_by('display_order', '-created_at')
        )
        if not bundles_list:
            bundles_list = list(Product.objects.filter(category__category_type='bundles', is_active=True).prefetch_related('images').order_by('-created_at'))

        seen_b, brands_list = set(), []

        def _add_brand_label(label):
            cleaned = (label or '').strip()
            if not cleaned:
                return
            key = cleaned.lower()
            if key not in seen_b:
                seen_b.add(key)
                brands_list.append(cleaned)

        # Include all brands from perfume products first, then ALL active store brands so none are missing
        for p in perfumes_list:
            _add_brand_label(p.effective_brand_name)

        for b_obj in Brand.objects.filter(is_active=True).order_by('display_order', 'name_ar'):
            primary_label = (b_obj.name_ar or b_obj.name_en or '').strip()
            alt_label = (b_obj.name_en or '').strip()
            if primary_label.lower() not in seen_b and (not alt_label or alt_label.lower() not in seen_b):
                _add_brand_label(primary_label or alt_label)

        for a in accessories_list:
            _add_brand_label(a.effective_brand_name)

        return {
            'perfumes': perfumes_list,
            'accessories': accessories_list,
            'ready_gift_bundles': bundles_list,
            'perfume_brands': brands_list,
        }

    gift_catalog = cache_get_or_set_safe(make_gift_builder_catalog_key(), _build_gift_catalog, timeout=300) or {}
    perfumes = gift_catalog.get('perfumes', [])
    accessories = gift_catalog.get('accessories', [])
    ready_gift_bundles = gift_catalog.get('ready_gift_bundles', [])
    perfume_brands = gift_catalog.get('perfume_brands', [])

    preselected_perfume_ids = []
    preselected_accessory_ids = []
    preselected_grades = {}
    if selected_gift_bundle:
        for b_item in selected_gift_bundle.items.all():
            p_obj = b_item.product
            c_type = getattr(p_obj.category, 'category_type', '')
            if c_type == 'perfumes':
                preselected_perfume_ids.append(p_obj.id)
                preselected_grades[str(p_obj.id)] = b_item.grade
            else:
                preselected_accessory_ids.append(p_obj.id)
    if selected_accessory and selected_accessory.id not in preselected_accessory_ids:
        preselected_accessory_ids.append(selected_accessory.id)

    context = {
        'perfumes': perfumes,
        'perfume_brands': perfume_brands,
        'accessories': accessories,
        'gift_bundles': ready_gift_bundles,
        'selected_gift_bundle': selected_gift_bundle,
        'selected_bundle': selected_bundle,
        'selected_perfume': selected_perfume,
        'selected_accessory': selected_accessory,
        'preselected_perfume_ids': preselected_perfume_ids,
        'preselected_accessory_ids': preselected_accessory_ids,
        'preselected_grades': preselected_grades,
        'wrapping_fee': wrapping_fee,
        'yer_per_sar': yer_per_sar,
        'initial_grade': initial_grade,
        'today_iso': timezone.localdate().isoformat(),
    }
    return render(request, 'store/gift_builder.html', context)


def gift_calculate_live(request):
    """حساب أسعار صندوق الهدية وتحديث المعاينة المباشرة عبر HTMX مع دعم العناصر المتعددة"""
    settings = StoreSettings.get_settings()
    yer_per_sar = settings.yer_per_sar or Decimal('530.00')
    wrapping_fee = _get_wrapping_fee(settings)

    perfume_ids = request.POST.getlist('perfume_id')
    if not perfume_ids and request.POST.get('perfume_id'):
        perfume_ids = [request.POST.get('perfume_id')]
    perfume_ids = [p for p in perfume_ids if p]

    perfume_grade_default = request.POST.get('perfume_grade', 'original')

    accessory_ids = request.POST.getlist('accessory_id')
    if not accessory_ids and request.POST.get('accessory_id'):
        accessory_ids = [request.POST.get('accessory_id')]
    accessory_ids = [a for a in accessory_ids if a]

    bundle_id = request.POST.get('bundle_id')
    is_wrapping = request.POST.get('is_luxury_gift_wrapping') in ['true', '1', 'on']

    total_yer = Decimal('0.00')
    items_breakdown = []
    bundle_includes_free_wrapping = False

    if bundle_id:
        parsed_bundle_id = _parse_int_id(bundle_id)
        bundle_obj = GiftBundle.objects.prefetch_related('items').filter(id=parsed_bundle_id, is_active=True).first() if parsed_bundle_id else None
        if not bundle_obj and parsed_bundle_id:
            bundle_obj = Product.objects.filter(id=parsed_bundle_id, is_active=True).first()
        if bundle_obj:
            if isinstance(bundle_obj, GiftBundle) and bundle_obj.includes_luxury_packaging:
                bundle_includes_free_wrapping = True
            b_title = getattr(bundle_obj, 'title_ar', getattr(bundle_obj, 'name_ar', 'باقة جاهزة'))
            total_yer += bundle_obj.price_yer
            items_breakdown.append({
                'title': b_title,
                'type': 'باقة جاهزة',
                'price_yer': bundle_obj.price_yer,
            })
            bundle_pids = set(bundle_obj.items.values_list('product_id', flat=True)) if hasattr(bundle_obj, 'items') else set()
            extra_acc_ids = [
                aid_int for aid in accessory_ids
                for aid_int in [_parse_int_id(aid)]
                if aid_int and aid_int not in bundle_pids
            ]
            acc_map = Product.objects.filter(id__in=extra_acc_ids, is_active=True).in_bulk() if extra_acc_ids else {}
            for aid_int in extra_acc_ids:
                a_obj = acc_map.get(aid_int)
                if a_obj:
                    total_yer += a_obj.price_yer
                    items_breakdown.append({
                        'title': a_obj.name_ar,
                        'type': 'ملحق مضاف للباقة',
                        'price_yer': a_obj.price_yer,
                    })
    else:
        parsed_perfume_ids = [pid_int for pid in perfume_ids for pid_int in [_parse_int_id(pid)] if pid_int]
        parsed_acc_ids = [aid_int for aid in accessory_ids for aid_int in [_parse_int_id(aid)] if aid_int]
        all_ids = set(parsed_perfume_ids) | set(parsed_acc_ids)
        prod_map = Product.objects.filter(id__in=all_ids, is_active=True).select_related('category').in_bulk() if all_ids else {}

        for pid_int in parsed_perfume_ids:
            p_obj = prod_map.get(pid_int)
            if p_obj:
                p_grade = request.POST.get(f'grade_{pid_int}') or perfume_grade_default
                effective_grade, _, p_price = _normalize_product_grade(p_obj, p_grade)
                total_yer += p_price
                grade_name = ('ماستر' if effective_grade == 'master' else 'أصلي') if effective_grade else 'قياسي'
                items_breakdown.append({
                    'title': p_obj.name_ar,
                    'type': f"عطر ({grade_name})",
                    'price_yer': p_price,
                })

        for aid_int in parsed_acc_ids:
            a_obj = prod_map.get(aid_int)
            if a_obj:
                total_yer += a_obj.price_yer
                items_breakdown.append({
                    'title': a_obj.name_ar,
                    'type': a_obj.category.name_ar if a_obj.category else 'ملحق إضافي',
                    'price_yer': a_obj.price_yer,
                })

    if is_wrapping and items_breakdown:
        effective_wrapping_fee = Decimal('0.00') if bundle_includes_free_wrapping else wrapping_fee
        total_yer += effective_wrapping_fee
        items_breakdown.append({
            'title': 'تغليف هدايا وبطاقة (مشمول مجاناً)' if bundle_includes_free_wrapping else 'تغليف هدايا وبطاقة',
            'type': 'خدمة التغليف',
            'price_yer': effective_wrapping_fee,
        })

    total_sar = _yer_to_sar(total_yer, yer_per_sar)

    return render(request, 'store/partials/gift_builder_summary.html', {
        'total_yer': total_yer,
        'total_sar': total_sar,
        'items_breakdown': items_breakdown,
        'yer_per_sar': yer_per_sar,
    })
