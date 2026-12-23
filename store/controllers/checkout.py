import base64
import binascii
import hashlib
import json
import secrets
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from urllib.parse import quote
from PIL import Image

from django.conf import settings as django_settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from ..models import (
    GiftBundle,
    Notification,
    Order,
    OrderItem,
    PaymentAccount,
    Product,
    ShippingZone,
    StoreSettings,
    UserProfile,
)
from ..cache_service import (
    _cache_add_with_status,
    cache_delete,
    cache_get,
    cache_set,
    invalidate_admin_metrics_cache,
    invalidate_notification_cache,
    schedule_invalidation,
)
from ..push_notifications import bind_order_push_endpoint, send_order_created_push
from .cart import check_and_expire_cart, get_cart_timing_context
from .helpers import (
    _admin_change_url,
    _bump_rate_limit,
    _get_client_ip,
    _get_wrapping_fee,
    _is_authorized_for_order,
    _live_cart_item_price,
    _normalize_phone,
    _parse_int_id,
    _resolve_cart_pricing,
    _yer_to_sar,
    audit_logger,
    logger,
    validate_receipt_file,
)


_CHECKOUT_FIELD_LIMITS = {
    'customer_name': (150, 'الاسم الكامل طويل جداً (الحد الأقصى 150 حرفاً).'),
    'customer_phone': (50, 'رقم الهاتف طويل جداً (الحد الأقصى 50 حرفاً).'),
    'customer_email': (254, 'البريد الإلكتروني طويل جداً.'),
    'shipping_address': (1000, 'عنوان التوصيل طويل جداً (الحد الأقصى 1000 حرف).'),
    'payment_reference_no': (150, 'رقم الحوالة طويل جداً (الحد الأقصى 150 حرفاً).'),
    'customer_notes': (2000, 'ملاحظات العميل طويلة جداً (الحد الأقصى 2000 حرف).'),
    'recipient_name': (150, 'اسم المستلم طويل جداً (الحد الأقصى 150 حرفاً).'),
    'recipient_phone': (50, 'رقم هاتف المستلم طويل جداً (الحد الأقصى 50 حرفاً).'),
    'gift_card_sender': (100, 'اسم المرسل في بطاقة الإهداء طويل جداً (الحد الأقصى 100 حرف).'),
    'gift_card_recipient': (100, 'اسم المستلم في بطاقة الإهداء طويل جداً (الحد الأقصى 100 حرف).'),
    'gift_card_message': (2000, 'نص بطاقة الإهداء طويل جداً (الحد الأقصى 2000 حرف).'),
}


def _hash_checkout_nonce(nonce_val):
    return hashlib.sha256(str(nonce_val).encode('utf-8')).hexdigest()[:24]


def checkout_view(request):
    """صفحة إتمام الطلب، تدفق الهدايا والمغتربين، اختيار المدينة، ورفع السند مع الحماية الكاملة والتكرار الآمن"""
    # معالجة إعادة الإرسال المتكرر لنفس الرمز (Idempotency) حتى بعد تفريغ السلة في الطلب الأول
    if request.method == 'POST':
        submitted_nonce_early = request.POST.get('checkout_nonce', '').strip()
        if submitted_nonce_early:
            early_hash = _hash_checkout_nonce(submitted_nonce_early)
            completed_order_no = cache_get(f'bv_checkout_done:{early_hash}')
            if completed_order_no:
                existing_order = Order.objects.filter(order_number=completed_order_no).first()
                if existing_order and _is_authorized_for_order(request, existing_order):
                    return redirect('store:order_success', order_number=existing_order.order_number)

    if check_and_expire_cart(request):
        return redirect('store:cart_view')

    cart = request.session.get('cart', {})
    if not cart:
        messages.warning(request, 'سلة المشتريات فارغة، يرجى إضافة منتجات أولاً.')
        return redirect('store:product_list')

    settings = StoreSettings.get_settings()
    yer_per_sar = settings.yer_per_sar or Decimal('530.00')

    preview_products, preview_bundles, has_free_bundle_packaging = _resolve_cart_pricing(cart)
    cart_bundle_ids = {
        (v.get('bundle_id') or v.get('product_id')) for v in cart.values()
        if v.get('is_bundle') and (v.get('bundle_id') or v.get('product_id'))
    }

    subtotal_yer = Decimal('0.00')
    items = []
    for key, data in cart.items():
        qty = max(1, int(data.get('quantity', 1)))
        price_yer, _ = _live_cart_item_price(data, preview_products, preview_bundles)
        line_total = price_yer * qty
        subtotal_yer += line_total
        items.append({
            'name': data.get('name'),
            'brand': data.get('brand'),
            'quantity': qty,
            'price_yer': price_yer,
            'line_total': line_total,
            'variant_info': data.get('variant_info', ''),
        })

    payment_methods = list(PaymentAccount.objects.filter(is_active=True).order_by('display_order'))
    shipping_zones = list(ShippingZone.objects.filter(is_active=True).order_by('city_name'))
    user_profile = getattr(request.user, 'store_profile', None) if request.user.is_authenticated else None

    gift_data = request.session.get('gift_data', {})
    checkout_draft = request.session.pop('checkout_draft', None) if request.method == 'GET' else None
    if checkout_draft is not None:
        request.session.modified = True
    draft = checkout_draft or {}

    if draft:
        is_gift_active = bool(draft.get('is_gift', False))
        is_luxury_wrapping_active = is_gift_active and bool(draft.get('is_luxury_gift_wrapping', False))
    else:
        is_gift_active = bool(gift_data.get('is_gift', False))
        is_luxury_wrapping_active = is_gift_active and bool(gift_data.get('is_luxury_gift_wrapping', False))

    if is_luxury_wrapping_active and not has_free_bundle_packaging:
        gift_wrapping_fee_yer = _get_wrapping_fee(settings)
    else:
        gift_wrapping_fee_yer = Decimal('0.00')

    draft_city_id = _parse_int_id(draft.get('shipping_city'))
    default_zone = next((z for z in shipping_zones if z.id == draft_city_id), None) if draft_city_id else None
    if not default_zone and user_profile and user_profile.preferred_city:
        default_zone = next((z for z in shipping_zones if z.city_name == user_profile.preferred_city), None)
    if not default_zone and shipping_zones:
        default_zone = shipping_zones[0]
    selected_city_id = default_zone.id if default_zone else None

    draft_payment_id = _parse_int_id(draft.get('payment_method'))
    selected_payment_preview = next((m for m in payment_methods if m.id == draft_payment_id), None) if draft_payment_id else None
    if not selected_payment_preview and payment_methods:
        selected_payment_preview = payment_methods[0]
    selected_payment_id = selected_payment_preview.id if selected_payment_preview else None

    shipping_fee_yer = default_zone.delivery_fee_yer if default_zone else Decimal('0.00')
    total_yer = subtotal_yer + shipping_fee_yer + gift_wrapping_fee_yer
    total_sar = _yer_to_sar(total_yer, yer_per_sar)

    resolved_form = {
        'customer_name': draft['customer_name'] if 'customer_name' in draft else (
            (request.user.get_full_name() or request.user.username) if request.user.is_authenticated else ''
        ),
        'customer_phone': draft['customer_phone'] if 'customer_phone' in draft else (
            user_profile.phone if user_profile and user_profile.phone else ''
        ),
        'customer_email': draft['customer_email'] if 'customer_email' in draft else (
            request.user.email if request.user.is_authenticated else ''
        ),
        'personal_shipping_address': draft['shipping_address'] if 'shipping_address' in draft else (
            user_profile.shipping_address if user_profile and user_profile.shipping_address else ''
        ),
        'gift_shipping_address': draft['shipping_address'] if 'shipping_address' in draft else '',
        'customer_notes': draft.get('customer_notes', ''),
        'recipient_name': draft['recipient_name'] if 'recipient_name' in draft else gift_data.get('recipient_name', ''),
        'recipient_phone': draft['recipient_phone'] if 'recipient_phone' in draft else gift_data.get('recipient_phone', ''),
        'gift_card_sender': draft['gift_card_sender'] if 'gift_card_sender' in draft else gift_data.get('gift_card_sender', ''),
        'gift_card_recipient': draft['gift_card_recipient'] if 'gift_card_recipient' in draft else (
            gift_data.get('gift_card_recipient') or gift_data.get('recipient_name', '')
        ),
        'gift_card_message': draft['gift_card_message'] if 'gift_card_message' in draft else gift_data.get('gift_card_message', ''),
        'preferred_delivery_date': draft['preferred_delivery_date'] if 'preferred_delivery_date' in draft else (
            gift_data.get('preferred_delivery_date') or ''
        ),
        'hide_invoice_prices': draft['hide_invoice_prices'] if 'hide_invoice_prices' in draft else (
            bool(gift_data.get('hide_invoice_prices', True))
        ),
        'payment_reference_no': draft.get('payment_reference_no', ''),
    }

    def _build_checkout_context():
        nonce = request.session.get('checkout_nonce')
        if not nonce:
            nonce = secrets.token_urlsafe(24)
            request.session['checkout_nonce'] = nonce
            request.session.modified = True
        return {
            'items': items,
            'subtotal_yer': subtotal_yer,
            'shipping_fee_yer': shipping_fee_yer,
            'gift_wrapping_fee_yer': gift_wrapping_fee_yer,
            'has_free_bundle_packaging': has_free_bundle_packaging,
            'is_gift_active': is_gift_active,
            'is_luxury_gift_wrapping': is_luxury_wrapping_active,
            'total_yer': total_yer,
            'total_sar': total_sar,
            'payment_methods': payment_methods,
            'shipping_zones': shipping_zones,
            'default_zone': default_zone,
            'selected_city_id': selected_city_id,
            'selected_payment_id': selected_payment_id,
            'form_values': resolved_form,
            'store_settings': settings,
            'user_profile': user_profile,
            'gift_data': gift_data,
            'checkout_nonce': nonce,
            'today_iso': timezone.localdate().isoformat(),
            **get_cart_timing_context(request),
        }

    if request.method == 'POST':
        # 1. حماية Rate Limiting ضد استنزاف المخزون (IP + جلسة + رقم هاتف)
        client_ip = _get_client_ip(request)
        ip_limit = int(getattr(django_settings, 'CHECKOUT_IP_RATE_LIMIT', 15))
        session_limit = int(getattr(django_settings, 'CHECKOUT_SESSION_RATE_LIMIT', 5))
        phone_limit = int(getattr(django_settings, 'CHECKOUT_PHONE_RATE_LIMIT', 5))
        rate_window = int(getattr(django_settings, 'CHECKOUT_RATE_WINDOW', 600))

        ip_rate_key = f"bv_checkout_rate_ip_{client_ip}"
        if (cache_get(ip_rate_key, 0) or 0) >= ip_limit:
            messages.error(request, 'تم تجاوز الحد المسموح لمحاولات إتمام الطلب مؤقتاً. يرجى المحاولة بعد دقائق.')
            return render(request, 'store/checkout.html', _build_checkout_context(), status=429)

        if not request.session.session_key:
            request.session.save()
        sess_rate_key = f"bv_checkout_rate_sess_{request.session.session_key}"
        if (cache_get(sess_rate_key, 0) or 0) >= session_limit:
            messages.error(request, 'تم إرسال عدة طلبات متتالية من هذه الجلسة. يرجى الانتظار قليلاً قبل إنشاء طلب جديد.')
            return render(request, 'store/checkout.html', _build_checkout_context(), status=429)

        raw_phone_check = request.POST.get('customer_phone', '').strip()
        norm_phone_check = _normalize_phone(raw_phone_check)
        phone_rate_key = (
            f"bv_checkout_rate_phone_{hashlib.sha256(norm_phone_check.encode('utf-8')).hexdigest()[:16]}"
            if len(norm_phone_check) >= 8
            else None
        )
        if phone_rate_key and (cache_get(phone_rate_key, 0) or 0) >= phone_limit:
            messages.error(request, 'تم تجاوز الحد المسموح من الطلبات لهذا الرقم خلال فترة قصيرة. يرجى الانتظار والمحاولة لاحقاً.')
            return render(request, 'store/checkout.html', _build_checkout_context(), status=429)

        _bump_rate_limit(ip_rate_key, timeout=rate_window)

        # 2. التحقق من رمز منع التكرار (checkout_nonce / Idempotency)
        submitted_nonce = request.POST.get('checkout_nonce', '').strip()
        expected_nonce = request.session.get('checkout_nonce')
        if (
            not submitted_nonce
            or not expected_nonce
            or not secrets.compare_digest(str(expected_nonce), submitted_nonce)
        ):
            messages.error(request, 'انتهت صلاحية نموذج إتمام الطلب أو تم إرساله مسبقاً. يرجى مراجعة البيانات والمحاولة مجدداً.')
            return redirect('store:checkout')

        nonce_hash = _hash_checkout_nonce(submitted_nonce)
        inflight_key = f'bv_checkout_inflight:{nonce_hash}'
        # التمييز بين تزاحم فعلي (added=False, err=False) وبين عطل Redis (err=True) حتى لا يتوقف الدفع عند سقوط Redis
        added_inflight_lock, inflight_cache_err = _cache_add_with_status(inflight_key, '1', timeout=30)
        if not added_inflight_lock and not inflight_cache_err:
            messages.info(request, 'جاري معالجة طلبك حالياً، يرجى عدم الضغط أكثر من مرة.')
            return redirect('store:checkout')

        try:
            order_type = request.POST.get('order_type', 'personal')
            is_gift = (order_type == 'gift') or (request.POST.get('is_gift') in ['true', '1', 'on'])

            customer_name = request.POST.get('customer_name', '').strip()
            customer_phone = request.POST.get('customer_phone', '').strip()
            customer_email = request.POST.get('customer_email', '').strip()
            if not customer_email and request.user.is_authenticated and request.user.email:
                customer_email = request.user.email
            city_id = request.POST.get('shipping_city')
            shipping_address = request.POST.get('shipping_address', '').strip()
            payment_method_id = request.POST.get('payment_method')
            payment_reference_no = request.POST.get('payment_reference_no', '').strip()
            customer_notes = request.POST.get('customer_notes', '').strip()

            if is_gift:
                recipient_name = request.POST.get('recipient_name', '').strip()
                recipient_phone = request.POST.get('recipient_phone', '').strip()
                raw_gift_card_sender = request.POST.get('gift_card_sender', '').strip()
                raw_gift_card_recipient = request.POST.get('gift_card_recipient', '').strip()
                gift_card_sender = raw_gift_card_sender or customer_name
                gift_card_recipient = raw_gift_card_recipient or recipient_name
                gift_card_message = request.POST.get('gift_card_message', '').strip()
                is_luxury_gift_wrapping = request.POST.get('is_luxury_gift_wrapping') in ['true', '1', 'on']
                preferred_date_raw = request.POST.get('preferred_delivery_date', '').strip()
                hide_invoice_prices = request.POST.get('hide_invoice_prices') in ['true', '1', 'on']
            else:
                recipient_name = ''
                recipient_phone = ''
                raw_gift_card_sender = ''
                raw_gift_card_recipient = ''
                gift_card_sender = ''
                gift_card_recipient = ''
                gift_card_message = ''
                is_luxury_gift_wrapping = False
                preferred_date_raw = ''
                hide_invoice_prices = False

            def _save_checkout_draft():
                request.session['checkout_draft'] = {
                    'order_type': 'gift' if is_gift else 'personal',
                    'is_gift': bool(is_gift),
                    'customer_name': customer_name[:150],
                    'customer_phone': customer_phone[:50],
                    'customer_email': customer_email[:254],
                    'shipping_city': str(city_id or ''),
                    'shipping_address': shipping_address[:1000],
                    'payment_method': str(payment_method_id or ''),
                    'payment_reference_no': payment_reference_no[:150],
                    'payment_currency_selected': request.POST.get('payment_currency_selected', '').strip().upper(),
                    'customer_notes': customer_notes[:2000],
                    'recipient_name': recipient_name[:150],
                    'recipient_phone': recipient_phone[:50],
                    'gift_card_sender': raw_gift_card_sender[:100],
                    'gift_card_recipient': raw_gift_card_recipient[:100],
                    'gift_card_message': gift_card_message[:2000],
                    'is_luxury_gift_wrapping': bool(is_luxury_gift_wrapping),
                    'preferred_delivery_date': preferred_date_raw[:20],
                    'hide_invoice_prices': bool(hide_invoice_prices),
                }
                request.session.modified = True

            # 3. التحقق من أطوال كافة الحقول النصية لمنع أخطاء PostgreSQL DataError (HTTP 500)
            field_values = {
                'customer_name': customer_name,
                'customer_phone': customer_phone,
                'customer_email': customer_email,
                'shipping_address': shipping_address,
                'payment_reference_no': payment_reference_no,
                'customer_notes': customer_notes,
                'recipient_name': recipient_name,
                'recipient_phone': recipient_phone,
                'gift_card_sender': gift_card_sender,
                'gift_card_recipient': gift_card_recipient,
                'gift_card_message': gift_card_message,
            }
            for fname, (max_len, err_text) in _CHECKOUT_FIELD_LIMITS.items():
                if len(field_values[fname]) > max_len:
                    _save_checkout_draft()
                    messages.error(request, err_text)
                    return redirect('store:checkout')

            if customer_email:
                try:
                    validate_email(customer_email)
                except ValidationError:
                    _save_checkout_draft()
                    messages.error(request, 'يرجى إدخال بريد إلكتروني صحيح أو ترك الحقل فارغاً.')
                    return redirect('store:checkout')

            if not customer_name or not customer_phone or not shipping_address:
                _save_checkout_draft()
                messages.error(request, 'يرجى تعبئة الاسم الكامل ورقم الهاتف وعنوان التوصيل قبل تأكيد الطلب.')
                return redirect('store:checkout')

            if is_gift and (not recipient_name or not recipient_phone):
                _save_checkout_draft()
                messages.error(request, 'يرجى تعبئة اسم ورقم هاتف المستلم (المُهدى إليه) قبل تأكيد طلب الهدية.')
                return redirect('store:checkout')

            selected_zone = None
            if city_id:
                try:
                    selected_zone = ShippingZone.objects.filter(id=city_id, is_active=True).first()
                except (ValueError, TypeError):
                    selected_zone = None
                if not selected_zone:
                    _save_checkout_draft()
                    messages.error(request, 'منطقة التوصيل المختارة غير متاحة حالياً. يرجى اختيار مدينة صالحة.')
                    return redirect('store:checkout')
            elif shipping_zones:
                _save_checkout_draft()
                messages.error(request, 'يرجى اختيار مدينة التوصيل.')
                return redirect('store:checkout')

            selected_payment = None
            if payment_method_id:
                try:
                    selected_payment = PaymentAccount.objects.filter(id=payment_method_id, is_active=True).first()
                except (ValueError, TypeError):
                    selected_payment = None
                if not selected_payment:
                    _save_checkout_draft()
                    messages.error(request, 'وسيلة الدفع المختارة غير متاحة حالياً.')
                    return redirect('store:checkout')
            elif payment_methods:
                _save_checkout_draft()
                messages.error(request, 'يرجى اختيار وسيلة الدفع.')
                return redirect('store:checkout')

            payment_receipt = request.FILES.get('payment_receipt')
            if payment_receipt:
                is_valid, err_msg = validate_receipt_file(payment_receipt)
                if not is_valid:
                    _save_checkout_draft()
                    messages.error(request, err_msg)
                    return redirect('store:checkout')

            # 4. اشتراط إرفاق سند التحويل أو إدخال رقم الحوالة لوسائل الدفع غير COD
            if selected_payment and not selected_payment.is_cod:
                if not payment_receipt and not payment_reference_no:
                    _save_checkout_draft()
                    messages.error(
                        request,
                        'يرجى إرفاق صورة إشعار/سند التحويل أو إدخال رقم الحوالة المصرفية لتأكيد الطلب.',
                    )
                    return redirect('store:checkout')

            preferred_delivery_date = None
            if is_gift and preferred_date_raw:
                try:
                    parsed_d = datetime.strptime(preferred_date_raw, '%Y-%m-%d').date()
                    today = timezone.localdate()
                    if parsed_d < today:
                        preferred_delivery_date = today + timedelta(days=1)
                        messages.info(request, 'تم تعديل موعد التسليم لأقرب تاريخ شحن متاح لتفادي التواريخ السابقة.')
                    else:
                        preferred_delivery_date = parsed_d
                except (ValueError, TypeError):
                    preferred_delivery_date = None

            city_name = selected_zone.city_name if selected_zone else 'غير محدد'
            actual_shipping_fee = selected_zone.delivery_fee_yer if selected_zone else Decimal('0.00')
            payment_name = selected_payment.provider_name if selected_payment else 'دفع يدوي'

            raw_currency_post = request.POST.get('payment_currency_selected', '').strip().upper()
            payment_currency_selected = raw_currency_post if raw_currency_post in ('YER', 'SAR') else 'YER'
            if selected_payment:
                if selected_payment.is_cod:
                    payment_currency_selected = 'YER'
                elif selected_payment.currency in ('YER', 'SAR'):
                    payment_currency_selected = selected_payment.currency
                elif selected_payment.bank_country == 'SA':
                    payment_currency_selected = 'SAR'

            while True:
                order_number = f"BV-{secrets.token_hex(4).upper()}"
                if not Order.objects.filter(order_number=order_number).exists():
                    break

            with transaction.atomic():
                bundles_map = {
                    b.id: b
                    for b in GiftBundle.objects.prefetch_related('items__product').filter(id__in=cart_bundle_ids, is_active=True)
                } if cart_bundle_ids else {}

                needed_by_pid = {}
                label_by_pid = {}
                insufficient_items = []

                for item_data in cart.values():
                    p_qty = max(1, int(item_data.get('quantity', 1)))
                    if item_data.get('is_bundle'):
                        b_id = item_data.get('bundle_id') or item_data.get('product_id')
                        bundle_obj = bundles_map.get(b_id)
                        if not bundle_obj:
                            insufficient_items.append("الباقة المختارة غير متوفرة")
                            continue
                        for b_item in bundle_obj.items.all():
                            if not b_item.product_id or not b_item.product.is_active:
                                insufficient_items.append(f"{getattr(b_item.product, 'name_ar', 'منتج')} (ضمن {bundle_obj.title_ar} غير متوفر)")
                            else:
                                needed_by_pid[b_item.product_id] = needed_by_pid.get(b_item.product_id, 0) + (b_item.quantity * p_qty)
                                label_by_pid.setdefault(b_item.product_id, f"{b_item.product.name_ar} (ضمن {bundle_obj.title_ar})")
                    else:
                        p_id = item_data.get('product_id')
                        if p_id:
                            needed_by_pid[p_id] = needed_by_pid.get(p_id, 0) + p_qty
                            label_by_pid.setdefault(p_id, item_data.get('name', 'منتج'))
                        else:
                            insufficient_items.append("منتج غير صالح")

                # قفل صفوف المنتجات بترتيب تصاعدي ثابت للمعرف (.order_by('id')) لمنع PostgreSQL Deadlocks
                locked_products_map = {
                    p.id: p
                    for p in Product.objects.select_for_update()
                    .filter(id__in=sorted(needed_by_pid.keys()), is_active=True)
                    .order_by('id')
                } if needed_by_pid else {}

                for pid, needed_total in needed_by_pid.items():
                    locked_prod = locked_products_map.get(pid)
                    if not locked_prod or locked_prod.stock_quantity < needed_total:
                        avail = locked_prod.stock_quantity if locked_prod else 0
                        insufficient_items.append(f"{label_by_pid.get(pid, 'منتج')} (المطلوب: {needed_total}، المتوفر: {avail})")

                if insufficient_items:
                    _save_checkout_draft()
                    items_str = '، '.join(insufficient_items)
                    messages.error(request, f"نعتذر، نفدت الكمية المتوفرة من بعض المنتجات: {items_str}. يرجى تعديل السلة.")
                    return redirect('store:checkout')

                order_lines = []
                verified_subtotal_yer = Decimal('0.00')
                for item_data in cart.values():
                    p_qty = max(1, int(item_data.get('quantity', 1)))
                    live_price, is_live = _live_cart_item_price(item_data, locked_products_map, bundles_map)
                    if not is_live:
                        messages.error(request, 'بعض المنتجات في السلة لم تعد متوفرة حالياً.')
                        return redirect('store:checkout')
                    line_total_yer = live_price * p_qty
                    verified_subtotal_yer += line_total_yer
                    if item_data.get('is_bundle'):
                        b_id = item_data.get('bundle_id') or item_data.get('product_id')
                        order_lines.append((None, p_qty, item_data, bundles_map.get(b_id), live_price, line_total_yer))
                    else:
                        prod_obj = locked_products_map.get(item_data.get('product_id'))
                        order_lines.append((prod_obj, p_qty, item_data, None, live_price, line_total_yer))

                bundle_free_wrapping_tx = any(bool(b.includes_luxury_packaging) for b in bundles_map.values())
                if is_gift and is_luxury_gift_wrapping and not bundle_free_wrapping_tx:
                    gift_wrapping_fee_yer = _get_wrapping_fee(settings)
                else:
                    gift_wrapping_fee_yer = Decimal('0.00')

                order_total_yer = verified_subtotal_yer + actual_shipping_fee + gift_wrapping_fee_yer
                order_total_sar = _yer_to_sar(order_total_yer, yer_per_sar)
                amount_due = order_total_sar if payment_currency_selected == 'SAR' else order_total_yer

                # إنشاء الطلب بدون رفع السند داخل القفل لمنع حجز صفوف PostgreSQL أثناء الرفع إلى Cloudinary
                order = Order.objects.create(
                    order_number=order_number,
                    user=request.user if request.user.is_authenticated else None,
                    customer_name=customer_name,
                    customer_phone=customer_phone,
                    customer_email=customer_email,
                    shipping_city=city_name,
                    shipping_address=shipping_address,
                    shipping_fee_yer=actual_shipping_fee,
                    subtotal_yer=verified_subtotal_yer,
                    total_yer=order_total_yer,
                    total_sar=order_total_sar,
                    exchange_rate_applied=yer_per_sar,
                    payment_method=selected_payment,
                    payment_method_name=payment_name,
                    payment_receipt=None,
                    payment_reference_no=payment_reference_no,
                    customer_notes=customer_notes,
                    status='pending_verification',
                    is_gift=is_gift,
                    recipient_name=recipient_name,
                    recipient_phone=recipient_phone,
                    gift_card_sender=gift_card_sender,
                    gift_card_recipient=gift_card_recipient,
                    gift_card_message=gift_card_message,
                    is_luxury_gift_wrapping=is_luxury_gift_wrapping,
                    gift_wrapping_fee_yer=gift_wrapping_fee_yer,
                    preferred_delivery_date=preferred_delivery_date,
                    hide_invoice_prices=hide_invoice_prices,
                    payment_currency_selected=payment_currency_selected,
                    amount_due_in_payment_currency=amount_due,
                    stock_deducted=True,
                )

                for prod, p_qty, item_data, bundle_ref, live_price, line_total_yer in order_lines:
                    OrderItem.objects.create(
                        order=order,
                        product=prod,
                        bundle=bundle_ref,
                        product_name=item_data.get('name', 'منتج'),
                        product_image_url=item_data.get('image_url', ''),
                        variant_info=item_data.get('variant_info', ''),
                        unit_price_yer=live_price,
                        quantity=p_qty,
                        total_price_yer=line_total_yer,
                    )

                cache_needs_invalidation = False
                for pid, needed_total in needed_by_pid.items():
                    prod = locked_products_map[pid]
                    new_stock = max(0, prod.stock_quantity - needed_total)
                    Product.objects.filter(pk=pid).update(stock_quantity=F('stock_quantity') - needed_total)
                    if new_stock <= 0:
                        cache_needs_invalidation = True
                    if new_stock <= 3:
                        Notification.notify_admin(
                            title=f"تنبيه انخفاض المخزون: {prod.name_ar}",
                            message=f"الكمية المتبقية من المنتج ({prod.name_ar}) أصبحت {new_stock} فقط. يرجى مراجعة المخزون.",
                            notification_type='low_stock',
                            link=_admin_change_url('product', prod.id),
                        )
                if cache_needs_invalidation:
                    from ..signals import invalidate_home_and_catalog_cache
                    transaction.on_commit(invalidate_home_and_catalog_cache)

            # رفع السند إلى التخزين السحابي (Cloudinary) خارج transaction.atomic() بعد تحرير أقفال الصفوف
            if payment_receipt:
                try:
                    if hasattr(payment_receipt, 'seek'):
                        payment_receipt.seek(0)
                    order.payment_receipt.save(payment_receipt.name, payment_receipt, save=False)
                    Order.objects.filter(pk=order.pk).update(payment_receipt=order.payment_receipt.name)
                except Exception as upload_exc:
                    logger.error("Receipt upload failed for order %s: %s", order.order_number, upload_exc)
                    messages.warning(
                        request,
                        'تم تسجيل طلبك بنجاح، لكن تعذر رفع صورة السند حالياً. يرجى مشاركتها عبر زر واتساب أدناه.',
                    )

            # تسجيل عدادات الحماية بعد اكتمال الطلب واستهلاك رمز منع التكرار (Idempotency)
            _bump_rate_limit(sess_rate_key, timeout=rate_window)
            if phone_rate_key:
                _bump_rate_limit(phone_rate_key, timeout=rate_window)
            cache_set(f'bv_checkout_done:{nonce_hash}', order.order_number, timeout=900)

            if request.user.is_authenticated:
                Notification.notify_user(
                    user=request.user,
                    title=f"تم استلام طلبكم بنجاح #{order.order_number}",
                    message=f"شكراً لتسوقكم من براند فيلورا. طلبكم بقيمة {order.total_yer:,.0f} ر.ي قيد التحقق من إشعار التحويل.",
                    notification_type='order_created',
                    order=order,
                    link=f"/order-success/{order.order_number}/",
                )

            Notification.notify_admin(
                title=f"طلب جديد #{order.order_number}",
                message=f"طلب جديد من {customer_name} في {city_name} بقيمة {order.total_yer:,.0f} ر.ي بانتظار فحص السند والاعتماد.",
                notification_type='order_created',
                order=order,
                link=_admin_change_url('order', order.id),
            )

            # ربط جهاز العميل بالطلب وإرسال إشعار فوري للشريط العلوي في هاتفه (سواء مسجل أو زائر)
            session_push_ep = request.session.get('push_endpoint', '')
            if session_push_ep:
                bind_order_push_endpoint(order.order_number, session_push_ep)
            send_order_created_push(order, guest_endpoint=session_push_ep)

            if request.user.is_authenticated:
                user_profile, _ = UserProfile.objects.get_or_create(user=request.user)
                if not user_profile.phone and customer_phone:
                    user_profile.phone = customer_phone
                if not user_profile.shipping_address and shipping_address:
                    user_profile.shipping_address = shipping_address
                    user_profile.preferred_city = city_name
                user_profile.save()

            request.session['last_order_number'] = order.order_number
            recent_orders = list(request.session.get('recent_order_numbers', []))
            if order.order_number not in recent_orders:
                recent_orders.append(order.order_number)
            request.session['recent_order_numbers'] = recent_orders[-10:]
            request.session['cart'] = {}
            request.session.pop('gift_data', None)
            request.session.pop('checkout_draft', None)
            request.session.pop('cart_expires_at', None)
            request.session.pop('checkout_nonce', None)
            request.session.modified = True
            if request.user.is_authenticated:
                UserProfile.objects.filter(user=request.user).update(cart_data={})
                cache_delete(f'bv_user_profile_meta_{request.user.pk}')

            schedule_invalidation(lambda: (
                invalidate_admin_metrics_cache(),
                invalidate_notification_cache(for_admin=True),
            ))

            return redirect('store:order_success', order_number=order.order_number)
        finally:
            if added_inflight_lock:
                cache_delete(inflight_key)

    return render(request, 'store/checkout.html', _build_checkout_context())


def order_success_view(request, order_number):
    """صفحة نجاح الطلب ورابط الواتساب وتفاصيل الإشعار مع حماية صارمة لخصوصية بيانات العميل (PII)"""
    order = get_object_or_404(Order.objects.prefetch_related('items'), order_number=order_number)
    settings = StoreSettings.get_settings()
    is_order_owner = _is_authorized_for_order(request, order)

    whatsapp_url = f"https://wa.me/{settings.contact_whatsapp}?text={quote(f'مرحباً {settings.store_name}، أود الاستفسار عن الطلب #{order.order_number}')}"
    gift_slip_url = ''
    recipient_whatsapp_url = None

    if is_order_owner:
        items_lines = []
        for item in order.items.all():
            variant_desc = f" [{item.variant_info}]" if item.variant_info else ""
            items_lines.append(f"• {item.product_name}{variant_desc} × {item.quantity} = {item.total_price_yer:,.0f} ر.ي")
        items_text = "\n".join(items_lines)

        gift_slip_url = (
            request.build_absolute_uri(reverse('store:gift_slip', kwargs={'order_number': order.order_number}))
            if order.is_gift
            else ''
        )

        gift_msg_part = ""
        if order.is_gift:
            wrap_text = "تغليف هدايا" if order.is_luxury_gift_wrapping else "بدون تغليف"
            date_text = f"\n- تاريخ التسليم المطلوب: {order.preferred_delivery_date.strftime('%Y-%m-%d')}" if order.preferred_delivery_date else ""
            hide_price_text = "\n- حجب الأسعار في الفاتورة: نعم" if order.hide_invoice_prices else ""
            gift_msg_part = (
                f"\n*بيانات الإهداء:*\n"
                f"- المستلم: {order.recipient_name or 'المستلم'} (هاتف: {order.recipient_phone})\n"
                f"- التغليف: {wrap_text}"
                f"{date_text}"
                f"{hide_price_text}\n"
                f"- من: {order.gift_card_sender or order.customer_name} | إلى: {order.gift_card_recipient or order.recipient_name}\n"
                f"- نص البطاقة: \"{order.gift_card_message or ''}\"\n"
            )

        whatsapp_msg = (
            f"مرحباً {settings.store_name}، تم إرسال طلب جديد برقم #{order.order_number}:\n\n"
            f"الاسم: {order.customer_name}\n"
            f"المدينة: {order.shipping_city}\n"
            f"المنتجات:\n{items_text}\n"
            f"{gift_msg_part}\n"
            f"المبلغ الإجمالي: {order.total_yer:,.0f} ر.ي ({order.total_sar} ر.س)\n"
            f"طريقة الدفع: {order.payment_method_name} ({order.payment_currency_selected})\n"
            f"رقم الحوالة: {order.payment_reference_no or 'مرفق إشعار التحويل'}\n"
        )
        whatsapp_url = f"https://wa.me/{settings.contact_whatsapp}?text={quote(whatsapp_msg)}"

        if order.is_gift and order.recipient_phone:
            r_clean_phone = order.recipient_phone.replace('+', '').replace(' ', '')
            sender_disp = order.gift_card_sender or order.customer_name
            r_msg = (
                f"مرحباً {order.recipient_name or 'عزيزنا'}،\n"
                f"وصلتك هدية فاخرة من ({sender_disp}) عبر {settings.store_name} 🎁✨\n\n"
                f"يمكنك الاطلاع على بطاقة التهنئة وتتبع الشحنة عبر الرابط التالي:\n"
                f"{gift_slip_url}\n\n"
                f"نتمنى لك يوماً سعيداً ونسعد بخدمتك دائماً! 🌹"
            )
            recipient_whatsapp_url = f"https://wa.me/{r_clean_phone}?text={quote(r_msg)}"

    context = {
        'order': order,
        'is_order_owner': is_order_owner,
        'whatsapp_url': whatsapp_url,
        'gift_slip_url': gift_slip_url,
        'recipient_whatsapp_url': recipient_whatsapp_url,
    }
    response = render(request, 'store/order_success.html', context)
    response['X-Robots-Tag'] = 'noindex, nofollow'
    return response


def gift_slip_view(request, order_number):
    """عرض بوليصة الإهداء وبطاقة التهنئة للمستلم خالية تماماً من الأسعار — لطلبات الهدايا فقط"""
    order = get_object_or_404(
        Order.objects.prefetch_related('items__product'),
        order_number=order_number,
        is_gift=True,
    )
    settings = StoreSettings.get_settings()
    response = render(request, 'store/gift_slip.html', {
        'order': order,
        'store_settings': settings,
    })
    response['X-Robots-Tag'] = 'noindex, nofollow'
    return response


def _require_active_staff_or_404(request):
    """التحقق من صلاحية المشرف دون تسريب مسار لوحة الإدارة السري عبر إعادة التوجيه"""
    if not (request.user.is_authenticated and request.user.is_active and request.user.is_staff):
        raise Http404("الصفحة غير موجودة")


def admin_print_gift_card(request, order_id):
    """صفحة طباعة كرت الإهداء الملكي الفاخر بقياس بطاقة الإهداء (10x15 سم) جاهزة للطباعة على ورق مقوى"""
    _require_active_staff_or_404(request)
    order = get_object_or_404(Order, id=order_id)
    audit_logger.info("[ADMIN_AUDIT] actor=%s action=print_gift_card order=%s", request.user.username, order.order_number)
    settings = StoreSettings.get_settings()
    return render(request, 'admin/print_gift_card.html', {
        'order': order,
        'store_settings': settings,
    })


def admin_print_recipient_slip(request, order_id):
    """صفحة طباعة بوليصة التوصيل للمستلم مع إظهار حالة التحصيل بدقة لمنع طباعة 'مسددة مسبقاً' لطلبات COD أو غير المؤكدة"""
    _require_active_staff_or_404(request)
    order = get_object_or_404(
        Order.objects.select_related('payment_method').prefetch_related('items__product'),
        id=order_id,
    )
    audit_logger.info("[ADMIN_AUDIT] actor=%s action=print_recipient_slip order=%s", request.user.username, order.order_number)
    settings = StoreSettings.get_settings()
    is_cod_order = bool(order.payment_method and order.payment_method.is_cod)
    is_payment_confirmed = order.status in ('payment_verified', 'processing', 'out_for_delivery', 'delivered')
    is_prepaid_confirmed = is_payment_confirmed and not is_cod_order
    return render(request, 'admin/print_recipient_slip.html', {
        'order': order,
        'store_settings': settings,
        'is_cod_order': is_cod_order,
        'is_payment_confirmed': is_payment_confirmed,
        'is_prepaid_confirmed': is_prepaid_confirmed,
    })


def admin_print_invoice(request, order_id):
    """صفحة طباعة الفاتورة الرسمية A4 الخاصة بلوحة الإدارة"""
    _require_active_staff_or_404(request)
    order = get_object_or_404(Order.objects.prefetch_related('items__product'), id=order_id)
    audit_logger.info("[ADMIN_AUDIT] actor=%s action=print_invoice order=%s", request.user.username, order.order_number)
    settings = StoreSettings.get_settings()
    return render(request, 'store/print_invoice.html', {
        'order': order,
        'store_settings': settings,
    })


@require_POST
def save_order_invoice_image(request, order_number):
    """حفظ صورة الفاتورة المولدة كـ PNG بآلية Write-Once للعملاء ومع السماح للإدارة فقط بالتحديث"""
    client_ip = _get_client_ip(request)
    if _bump_rate_limit(f"bv_inv_img_rate_{client_ip}", timeout=60) > 20:
        return JsonResponse({'status': 'error', 'message': 'طلبات كثيرة جداً، يرجى المحاولة لاحقاً.'}, status=429)

    try:
        order = get_object_or_404(Order, order_number=order_number)

        if not _is_authorized_for_order(request, order):
            return JsonResponse({'status': 'error', 'message': 'غير مصرح بالوصول لهذا الطلب'}, status=403)

        is_staff = bool(request.user.is_authenticated and request.user.is_staff)
        if order.invoice_image and not is_staff:
            return JsonResponse({
                'status': 'locked',
                'url': order.invoice_image.url,
                'message': 'تم حفظ الفاتورة الرسمية مسبقاً ولا يمكن استبدالها.',
            }, status=409)

        try:
            data = json.loads(request.body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({'status': 'error', 'message': 'تنسيق الطلب غير صالح'}, status=400)

        image_data = data.get('image_data', '')
        if not image_data or not isinstance(image_data, str) or not image_data.startswith('data:image') or ';base64,' not in image_data:
            return JsonResponse({'status': 'error', 'message': 'بيانات الصورة غير صالحة'}, status=400)

        if len(image_data) > 4 * 1024 * 1024:
            return JsonResponse({'status': 'error', 'message': 'حجم الصورة كبير جداً ويتجاوز الحد المسموح'}, status=400)

        try:
            _, b64_str = image_data.split(';base64,', 1)
            decoded_bytes = base64.b64decode(b64_str, validate=True)
        except (ValueError, binascii.Error):
            return JsonResponse({'status': 'error', 'message': 'بيانات Base64 غير صالحة'}, status=400)

        try:
            img = Image.open(BytesIO(decoded_bytes))
            img.verify()
            if img.format not in ('PNG', 'JPEG', 'WEBP'):
                return JsonResponse({'status': 'error', 'message': 'صيغة الصورة غير مدعومة (PNG/JPEG/WEBP فقط)'}, status=400)
        except Exception:
            return JsonResponse({'status': 'error', 'message': 'ملف الصورة تالف أو غير صالح'}, status=400)

        file_name = f"invoice_{order.order_number}.png"
        order.invoice_image.save(file_name, ContentFile(decoded_bytes), save=False)
        Order.objects.filter(pk=order.pk).update(invoice_image=order.invoice_image.name)

        return JsonResponse({
            'status': 'ok',
            'url': order.invoice_image.url,
            'message': 'تم حفظ ورفع الفاتورة بنجاح',
        })
    except Http404:
        raise
    except Exception as e:
        logger.error(f"Error saving invoice image for order {order_number}: {e}")
        return JsonResponse({'status': 'error', 'message': 'حدث خطأ داخلي أثناء معالجة وحفظ صورة الفاتورة.'}, status=500)
