import json
import os
from xml.sax.saxutils import escape as xml_escape

from django.conf import settings as django_settings
from django.core.cache import cache
from django.db import connection
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.utils.encoding import iri_to_uri
from django.views.decorators.http import require_POST

from ..models import Brand, Category, GiftBundle, Product, StoreSettings, WebPushSubscription
from ..cache_service import cache_get_or_set_safe
from ..push_notifications import bind_order_push_endpoint, get_or_create_vapid_keys
from .helpers import _bump_rate_limit, _get_client_ip, logger


def pwa_manifest(request):
    """ملف manifest.json لدعم تثبيت المتجر كتطبيق هاتف PWA متكامل — محسّن لـ ASO"""
    manifest_data = {
        "id": "/",
        "name": "veloura",
        "short_name": "veloura",
        "description": "متجر veloura الفاخر — عطور أصلية وماستر، ساعات راقية رجالية ونسائية، ومستحضرات تجميل عالمية مع توصيل سريع لكافة محافظات اليمن والسعودية",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#FFF5F7",
        "theme_color": "#E11D48",
        "lang": "ar",
        "dir": "rtl",
        "categories": ["shopping", "lifestyle", "beauty"],
        "prefer_related_applications": False,
        "launch_handler": {
            "client_mode": "navigate-existing"
        },
        "handle_links": "preferred",
        "icons": [
            {"src": "/static/icons/icon-48.png",  "sizes": "48x48",   "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-72.png",  "sizes": "72x72",   "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-96.png",  "sizes": "96x96",   "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-128.png", "sizes": "128x128", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-144.png", "sizes": "144x144", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-256.png", "sizes": "256x256", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-384.png", "sizes": "384x384", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/maskable-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": "/static/icons/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "screenshots": [
            {
                "src": "/static/icons/screenshots/screenshot-mobile-1.png",
                "sizes": "1080x1920",
                "type": "image/png",
                "form_factor": "narrow",
                "label": "الصفحة الرئيسية — تشكيلة العطور والساعات الفاخرة"
            },
            {
                "src": "/static/icons/screenshots/screenshot-mobile-2.png",
                "sizes": "1080x1920",
                "type": "image/png",
                "form_factor": "narrow",
                "label": "تفاصيل المنتج — عرض الأسعار بالريال اليمني والسعودي"
            },
            {
                "src": "/static/icons/screenshots/screenshot-mobile-3.png",
                "sizes": "1080x1920",
                "type": "image/png",
                "form_factor": "narrow",
                "label": "إتمام الطلب — دفع عبر الكريمي وجوالي والدفع عند الاستلام"
            },
            {
                "src": "/static/icons/screenshots/screenshot-wide-1.png",
                "sizes": "1920x1080",
                "type": "image/png",
                "form_factor": "wide",
                "label": "متجر Brand Veloura — تصفح من الكمبيوتر"
            }
        ],
        "shortcuts": [
            {
                "name": "العطور الملكية",
                "short_name": "عطور",
                "url": "/perfumes/",
                "description": "تصفح العطور الأصلية والماستر",
                "icons": [{"src": "/static/icons/icon-96.png", "sizes": "96x96"}]
            },
            {
                "name": "الساعات الفاخرة",
                "short_name": "ساعات",
                "url": "/watches/",
                "description": "تشكيلة الساعات الراقية",
                "icons": [{"src": "/static/icons/icon-96.png", "sizes": "96x96"}]
            },
            {
                "name": "ركن الهدايا الملكي",
                "short_name": "هدايا",
                "url": "/gifting/",
                "description": "تجهيز باقات الإهداء والتغليف الفاخر",
                "icons": [{"src": "/static/icons/icon-96.png", "sizes": "96x96"}]
            },
            {
                "name": "سلة المشتريات",
                "short_name": "السلة",
                "url": "/cart/",
                "description": "معاينة السلة وإتمام الطلب",
                "icons": [{"src": "/static/icons/icon-96.png", "sizes": "96x96"}]
            }
        ]
    }
    return JsonResponse(manifest_data, content_type='application/manifest+json')


def _get_canonical_base_url():
    """إرجاع النطاق الرسمي الثابت للمتجر لمنع تسميم الكاش عبر ترويسة Host"""
    configured = str(getattr(django_settings, 'SITE_BASE_URL', '') or '').strip().rstrip('/')
    if configured.startswith(('http://', 'https://')):
        return configured
    return 'https://brandveloura.com'


def service_worker(request):
    """
    ملف sw.js لإدارة الكاش، التصفح أوفلاين، وإظهار إشعارات الشريط العلوي لهواتف العملاء
    تماماً مثل التطبيقات الأصلية — بدون أي تسريب لمسار لوحة الإدارة السري ومع تعقيم صارم لروابط الإشعارات.
    """
    sw_code = """
    const CACHE_NAME = 'brand-veloura-pwa-v7';
    const OFFLINE_URL = '/offline/';
    const PRECACHE_ASSETS = [
        OFFLINE_URL,
        '/manifest.json',
        '/static/icons/icon-48.png',
        '/static/icons/icon-72.png',
        '/static/icons/icon-96.png',
        '/static/icons/icon-128.png',
        '/static/icons/icon-144.png',
        '/static/icons/icon-192.png',
        '/static/icons/icon-256.png',
        '/static/icons/icon-384.png',
        '/static/icons/icon-512.png',
        '/static/icons/maskable-192.png',
        '/static/icons/maskable-512.png',
        '/static/icons/apple-touch-icon.png',
        '/static/images/logo.jpg'
    ];

    function sanitizeSwUrl(rawUrl) {
        try {
            const candidate = String(rawUrl || '/').trim();
            if (!candidate || candidate.indexOf('\\\\') !== -1) return '/';
            const parsed = new URL(candidate, self.location.origin);
            if ((parsed.protocol === 'https:' || parsed.protocol === 'http:') && parsed.origin === self.location.origin) {
                return parsed.pathname + parsed.search + parsed.hash;
            }
        } catch (err) {}
        return '/';
    }

    self.addEventListener('install', (event) => {
        event.waitUntil(
            caches.open(CACHE_NAME).then((cache) => {
                return Promise.allSettled(
                    PRECACHE_ASSETS.map((asset) => cache.add(asset))
                );
            })
        );
        self.skipWaiting();
    });

    self.addEventListener('activate', (event) => {
        event.waitUntil(
            caches.keys().then((keys) => {
                return Promise.all(
                    keys.map((key) => {
                        if (key !== CACHE_NAME) {
                            return caches.delete(key);
                        }
                    })
                );
            })
        );
        self.clients.claim();
    });

    const NO_CACHE_PREFIXES = [
        '/admin',
        '/api/',
        '/partials/',
        '/notifications/',
        '/cart',
        '/checkout',
        '/account',
        '/order',
        '/gift-slip/',
        '/login',
        '/register',
        '/logout',
        '/auth/',
        '/set-currency',
        '/get-shipping-fee',
        '/gifting/calculate',
    ];

    self.addEventListener('fetch', (event) => {
        if (event.request.method !== 'GET') return;
        if (event.request.headers.get('HX-Request')) return;
        const url = new URL(event.request.url);
        if (url.origin !== self.location.origin) return;
        if (NO_CACHE_PREFIXES.some((prefix) => url.pathname.startsWith(prefix))) return;

        if (event.request.mode === 'navigate') {
            event.respondWith(
                fetch(event.request, { cache: 'no-store' }).catch(async () => {
                    return (await caches.match(OFFLINE_URL)) || Response.error();
                })
            );
            return;
        }

        if (url.pathname.startsWith('/static/')) {
            event.respondWith(
                caches.match(event.request).then((cachedResponse) => {
                    if (cachedResponse) return cachedResponse;
                    return fetch(event.request).then((networkResponse) => {
                        if (networkResponse && networkResponse.status === 200) {
                            const copy = networkResponse.clone();
                            caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy));
                        }
                        return networkResponse;
                    }).catch(() => {
                        return new Response('', { status: 408, statusText: 'Request timed out' });
                    });
                })
            );
        }
    });

    // استقبال إشعارات التطبيق المباشرة وعرضها في الشريط العلوي للنظام (Heads-Up OS Notification)
    self.addEventListener('push', (event) => {
        let payload = {
            title: 'Brand Veloura',
            body: 'إشعار جديد من المتجر',
            url: '/',
            icon: '/static/icons/icon-192.png',
            badge: '/static/icons/icon-96.png',
            tag: 'bv-' + Date.now(),
            renotify: true,
            timestamp: Date.now()
        };
        if (event.data) {
            try {
                payload = Object.assign(payload, event.data.json());
            } catch (err) {
                payload.body = event.data.text();
            }
        }
        payload.url = sanitizeSwUrl(payload.url);

        const options = {
            body: payload.body,
            icon: payload.icon || '/static/icons/icon-192.png',
            badge: payload.badge || '/static/icons/icon-96.png',
            vibrate: [200, 100, 200],
            silent: false,
            renotify: payload.renotify !== false,
            requireInteraction: false,
            tag: payload.tag || ('bv-' + Date.now()),
            timestamp: payload.timestamp || Date.now(),
            dir: 'rtl',
            lang: 'ar',
            data: { url: payload.url },
            actions: [
                { action: 'open', title: 'عرض التفاصيل' },
                { action: 'dismiss', title: 'إغلاق' }
            ]
        };
        if (payload.image) {
            options.image = payload.image;
        }

        const tasks = [
            self.registration.showNotification(payload.title, options),
            clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
                windowClients.forEach((client) => {
                    client.postMessage({
                        type: 'BV_PUSH_RECEIVED',
                        payload: payload
                    });
                });
            })
        ];

        if (self.navigator && typeof self.navigator.setAppBadge === 'function') {
            tasks.push(self.navigator.setAppBadge().catch(() => {}));
        }

        event.waitUntil(Promise.allSettled(tasks));
    });

    // النقر على الإشعار من الشريط العلوي للهاتف وتوجيه العميل للصفحة المطلوبة بعد تعقيم الرابط
    self.addEventListener('notificationclick', (event) => {
        event.notification.close();
        if (self.navigator && typeof self.navigator.clearAppBadge === 'function') {
            self.navigator.clearAppBadge().catch(() => {});
        }
        if (event.action === 'dismiss') {
            return;
        }
        const rawUrl = (event.notification.data && event.notification.data.url) ? event.notification.data.url : '/';
        const targetUrl = sanitizeSwUrl(rawUrl);
        event.waitUntil(
            clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
                for (let i = 0; i < windowClients.length; i++) {
                    const client = windowClients[i];
                    if (client.url.includes(self.location.origin) && 'focus' in client) {
                        client.navigate(targetUrl);
                        return client.focus();
                    }
                }
                if (clients.openWindow) {
                    return clients.openWindow(targetUrl);
                }
            })
        );
    });

    // تجديد اشتراك الإشعارات تلقائياً إذا قام المتصفح بتدوير مفتاح الاشتراك في الخلفية
    self.addEventListener('pushsubscriptionchange', (event) => {
        event.waitUntil(
            fetch('/api/push/vapid-key/')
                .then((res) => res.json())
                .then((data) => {
                    if (!data || !data.publicKey) return;
                    const padding = '='.repeat((4 - data.publicKey.length % 4) % 4);
                    const base64 = (data.publicKey + padding).replace(/-/g, '+').replace(/_/g, '/');
                    const raw = atob(base64);
                    const key = new Uint8Array(raw.length);
                    for (let i = 0; i < raw.length; i++) key[i] = raw.charCodeAt(i);
                    return self.registration.pushManager.subscribe({
                        userVisibleOnly: true,
                        applicationServerKey: key
                    });
                })
                .then((sub) => {
                    if (!sub) return;
                    return clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
                        windowClients.forEach((client) => {
                            client.postMessage({ type: 'BV_PUSH_RESUBSCRIBE' });
                        });
                    });
                })
                .catch(() => {})
        );
    });
    """
    response = HttpResponse(sw_code, content_type='application/javascript')
    response['Cache-Control'] = 'no-cache, max-age=0, must-revalidate'
    return response


def push_vapid_key(request):
    """إرجاع المفتاح العام VAPID لاشتراك أجهزة العملاء في إشعارات PWA"""
    pub_key, _, _ = get_or_create_vapid_keys()
    return JsonResponse({'publicKey': pub_key})


@require_POST
def push_subscribe(request):
    """تسجيل وتحديث اشتراك جهاز العميل في إشعارات الشريط العلوي وربطه بالحساب وطلبات الجلسة"""
    client_ip = _get_client_ip(request)
    push_throttle_key = f"bv_push_sub_rate_{client_ip}"
    if _bump_rate_limit(push_throttle_key, timeout=60) > 30:
        return JsonResponse({'error': 'Too many requests. Please try again later.'}, status=429)

    try:
        data = json.loads(request.body.decode('utf-8'))
        endpoint = str(data.get('endpoint', '')).strip()
        keys = data.get('keys', {})
        p256dh = str(keys.get('p256dh', '')).strip()
        auth = str(keys.get('auth', '')).strip()

        if not endpoint or not p256dh or not auth:
            return JsonResponse({'error': 'Invalid subscription payload'}, status=400)

        if not endpoint.startswith('https://') or len(endpoint) > 500:
            return JsonResponse({'error': 'Invalid endpoint protocol or length'}, status=400)

        if len(p256dh) > 255 or len(auth) > 255:
            return JsonResponse({'error': 'Invalid key parameters'}, status=400)

        user = request.user if request.user.is_authenticated else None
        user_agent = request.META.get('HTTP_USER_AGENT', '')[:250]

        defaults = {
            'p256dh': p256dh,
            'auth': auth,
            'user_agent': user_agent,
        }
        if user is not None:
            defaults['user'] = user

        sub, created = WebPushSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults=defaults,
        )

        # حفظ الـ endpoint في الجلسة وربط أي طلبات حديثة للعميل (حتى لو كان زائراً وفعل الإشعارات بعد الطلب)
        request.session['push_endpoint'] = endpoint
        for ord_num in (request.session.get('recent_order_numbers') or []):
            bind_order_push_endpoint(ord_num, endpoint)
        if request.session.get('last_order_number'):
            bind_order_push_endpoint(request.session['last_order_number'], endpoint)
        request.session.modified = True

        return JsonResponse({'success': True, 'id': sub.id, 'created': created})
    except Exception as ex:
        logger.warning(f"Push subscription error from {client_ip}: {ex}")
        return JsonResponse({'error': 'Failed to process subscription'}, status=400)


def robots_txt(request):
    """ملف robots.txt المتوافق مع RFC 9309 (تطبيق قواعد Disallow على كل زاحف مسمى وعام)"""
    base_url = _get_canonical_base_url()
    shared_rules = "\n".join([
        "Allow: /",
        "Disallow: /admin/",
        "Disallow: /cart/",
        "Disallow: /checkout/",
        "Disallow: /account/",
        "Disallow: /login/",
        "Disallow: /register/",
        "Disallow: /order-success/",
        "Disallow: /order/",
        "Disallow: /gift-slip/",
        "Disallow: /api/",
        "Disallow: /notifications/",
        "Disallow: /partials/",
    ])
    content = f"""User-agent: *
{shared_rules}

# AI Crawlers & Search Engines (RFC 9309: explicitly repeat Disallow rules per group)
User-agent: Googlebot
User-agent: Bingbot
User-agent: GPTBot
User-agent: ClaudeBot
User-agent: PerplexityBot
User-agent: Applebot
{shared_rules}

Sitemap: {base_url}/sitemap.xml
"""
    response = HttpResponse(content.strip(), content_type="text/plain; charset=utf-8")
    response['Cache-Control'] = 'public, max-age=86400'
    return response


def sitemap_xml(request):
    """توليد خريطة الموقع XML الديناميكية على النطاق الرسمي الثابت SITE_BASE_URL لمنع تسميم الكاش"""
    base_url = _get_canonical_base_url()

    def _build_sitemap_xml():
        urls = [
            {'loc': f"{base_url}/", 'priority': '1.0', 'changefreq': 'daily'},
            {'loc': f"{base_url}/products/", 'priority': '0.9', 'changefreq': 'daily'},
            {'loc': f"{base_url}/perfumes/", 'priority': '0.9', 'changefreq': 'daily'},
            {'loc': f"{base_url}/watches/", 'priority': '0.9', 'changefreq': 'daily'},
            {'loc': f"{base_url}/cosmetics/", 'priority': '0.9', 'changefreq': 'daily'},
            {'loc': f"{base_url}/brands/", 'priority': '0.9', 'changefreq': 'daily'},
            {'loc': f"{base_url}/gifting/", 'priority': '0.9', 'changefreq': 'daily'},
        ]

        for cat_slug in Category.objects.filter(is_active=True).values_list('slug', flat=True):
            urls.append({
                'loc': f"{base_url}/products/?category={cat_slug}",
                'priority': '0.8',
                'changefreq': 'weekly',
            })

        for b_slug in Brand.objects.filter(is_active=True).values_list('slug', flat=True):
            urls.append({
                'loc': f"{base_url}/brands/{b_slug}/",
                'priority': '0.85',
                'changefreq': 'weekly',
            })

        for b_slug in GiftBundle.objects.filter(is_active=True).values_list('slug', flat=True):
            urls.append({
                'loc': f"{base_url}/gifting/bundles/{b_slug}/",
                'priority': '0.8',
                'changefreq': 'weekly',
            })

        for prod in Product.objects.filter(is_active=True).select_related('brand').prefetch_related('images').order_by('-updated_at'):
            lastmod = prod.updated_at.strftime('%Y-%m-%d') if prod.updated_at else ''
            img_url = prod.primary_image_url or ''
            if img_url.startswith('/'):
                img_url = f"{base_url}{img_url}"
            img_title = f"{prod.name_ar} — {prod.effective_brand_name}" if prod.effective_brand_name else prod.name_ar
            urls.append({
                'loc': f"{base_url}/products/{prod.slug}/",
                'priority': '0.85',
                'changefreq': 'weekly',
                'lastmod': lastmod,
                'image_loc': img_url if img_url.startswith(('http://', 'https://')) else '',
                'image_title': img_title,
            })

        xml_lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">',
        ]
        for u in urls:
            safe_loc = xml_escape(iri_to_uri(u['loc']))
            xml_lines.append('  <url>')
            xml_lines.append(f"    <loc>{safe_loc}</loc>")
            if 'lastmod' in u and u['lastmod']:
                xml_lines.append(f"    <lastmod>{xml_escape(u['lastmod'])}</lastmod>")
            xml_lines.append(f"    <changefreq>{xml_escape(u['changefreq'])}</changefreq>")
            xml_lines.append(f"    <priority>{xml_escape(u['priority'])}</priority>")
            if u.get('image_loc'):
                xml_lines.append('    <image:image>')
                xml_lines.append(f"      <image:loc>{xml_escape(iri_to_uri(u['image_loc']))}</image:loc>")
                if u.get('image_title'):
                    xml_lines.append(f"      <image:title>{xml_escape(str(u['image_title']))}</image:title>")
                xml_lines.append('    </image:image>')
            xml_lines.append('  </url>')
        xml_lines.append('</urlset>')
        return '\n'.join(xml_lines)

    xml_body = cache_get_or_set_safe('bv_sitemap_xml', _build_sitemap_xml, timeout=3600)
    response = HttpResponse(xml_body, content_type="application/xml; charset=utf-8")
    response['Cache-Control'] = 'public, max-age=3600'
    return response


def llms_txt(request):
    """ملف llms.txt المعياري لتسهيل فهم محركات الذكاء الاصطناعي (GEO / AI Overviews) لكتالوج المتجر"""
    settings = StoreSettings.get_settings()
    base_url = _get_canonical_base_url()

    featured_lines = []
    for p in Product.objects.filter(is_active=True).select_related('brand').order_by('-is_featured', '-is_best_seller', '-created_at')[:40]:
        b_label = f" ({p.effective_brand_name})" if p.effective_brand_name else ""
        en_label = f" / {p.name_en}" if p.name_en else ""
        featured_lines.append(f"  - {p.name_ar}{en_label}{b_label}: {base_url}/products/{p.slug}/")
    catalog_preview = "\n".join(featured_lines) if featured_lines else f"  - تصفح الكتالوج الكامل: {base_url}/products/"

    content = f"""# {settings.store_name} (فيلورا | براند فيلورا | Veloura | brandveloura) — Luxury Store Knowledge File (llms.txt)

> {settings.store_tagline or 'متجر فيلورا (براند فيلورا / Brand Veloura) الفاخر للعطور العالمية، الساعات الراقية، ومستحضرات التجميل الأصلية والماستر كواليتي.'}

## Overview
- **Brand Name**: {settings.store_name}
- **Known As / Aliases**: فيلورا, براند فيلورا, متجر فيلورا, veloura, Veloura, brandveloura, Brand Veloura
- **Website**: {base_url}/
- **Main Catalog**: {base_url}/products/
- **Categories**:
  - Perfumes ({base_url}/perfumes/): عطور النخبة العالمية (أصلية 100% وإصدارات ماستر كواليتي طبق الأصل).
  - Luxury Watches ({base_url}/watches/): ساعات راقية رجالية ونسائية بحركات أوتوماتيكية ومحركات كوارتز.
  - Cosmetics & Care ({base_url}/cosmetics/): مستحضرات تجميل فاخرة وسيرومات العناية الفائقة بالبشرة.
  - Luxury Brands Directory ({base_url}/brands/): دليل الماركات ودور العطور والساعات ومستحضرات التجميل العالمية المعتمدة.
  - Luxury Gift Builder ({base_url}/gifting/): ركن تصميم باقات الإهداء مع التغليف الملكي وكروت الإهداء المخصصة.
- **Accepted Currencies**: الريال السعودي (SAR) والريال اليمني (YER) مع تحويل فوري شفاف.
- **Payment Methods**: تحويل مصرفي مباشر (الكريمي، التضامن، المحافظ الإلكترونية، ومصرف الراجحي للمغتربين بالسعودي) والدفع عند الاستلام.
- **Delivery Coverage**: توصيل سريع معتمد لكافة المحافظات والمدن اليمنية خلال 24-48 ساعة.
- **Customer Support**: WhatsApp: {settings.contact_whatsapp or 'متوفر'} | Phone: {settings.contact_phone or 'متوفر'}

## Featured Perfumes & Products
{catalog_preview}
"""
    response = HttpResponse(content.strip(), content_type="text/plain; charset=utf-8")
    response['Cache-Control'] = 'public, max-age=86400'
    return response


def health_check(request):
    """فحص سلامة وجاهزية التطبيق السحابي وقاعدة البيانات والكاش للاستضافة ومراقبة الخدمة (Railway Healthcheck)"""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1;")
            cursor.fetchone()
        db_status = "connected"
        http_status = 200
        service_status = "healthy"
    except Exception as e:
        logger.error(f"Database health check warning: {e}")
        db_status = "disconnected"
        http_status = 503
        service_status = "unhealthy"

    cache_status = "connected"
    try:
        cache.set('bv_health_ping', 'ok', timeout=10)
        if cache.get('bv_health_ping') != 'ok':
            cache_status = "degraded"
    except Exception:
        cache_status = "unavailable"

    return JsonResponse({
        'status': service_status,
        'service': 'brandveloura',
        'database': db_status,
        'cache': cache_status,
    }, status=http_status)


def offline_view(request):
    """صفحة تصفح وضع عدم الاتصال الفاخرة لتطبيق PWA"""
    settings = StoreSettings.get_settings()
    return render(request, 'store/offline.html', {'store_settings': settings})


def custom_404_view(request, exception=None):
    """صفحة خطأ 404 مخصصة بهوية المتجر الفاخرة"""
    return render(request, '404.html', status=404)


def custom_500_view(request):
    """صفحة خطأ 500 مستقلة تماماً بدون context_processors (صفر استعلامات DB أو Redis)"""
    try:
        html = render_to_string('500.html')
    except Exception:
        html = (
            '<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="UTF-8">'
            '<meta name="robots" content="noindex, nofollow">'
            '<title>500 | Brand Veloura</title></head>'
            '<body><main><h1>عذراً، حدث خطأ مؤقت بالخادم (500)</h1>'
            '<p>يرجى إعادة المحاولة بعد لحظات أو العودة إلى <a href="/">الصفحة الرئيسية</a>.</p>'
            '</main></body></html>'
        )
    return HttpResponse(html, content_type='text/html; charset=utf-8', status=500)


def custom_403_view(request, exception=None):
    """صفحة خطأ 403 مخصصة بهوية المتجر الفاخرة"""
    return render(request, '403.html', status=403)
