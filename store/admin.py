from decimal import Decimal
import logging
import urllib.parse
import uuid
from django import forms
from django.core.exceptions import ValidationError
from django.contrib import admin
from django.utils.html import format_html, mark_safe
from django.db.models import Count, Q, Sum
from django.urls import path, reverse
from django.contrib.auth.models import Group, User
from django.contrib.auth.admin import UserAdmin as DefaultUserAdmin

from .cache_service import (
    cache_get_or_set_safe,
    invalidate_admin_metrics_cache,
    invalidate_home_and_catalog_cache,
)

audit_logger = logging.getLogger('store.admin_audit')
CONFIRMED_ORDER_STATUSES = ('payment_verified', 'processing', 'out_for_delivery', 'delivered')


def _log_admin_audit(request, action, target_desc):
    actor = getattr(getattr(request, 'user', None), 'username', 'system')
    actor_id = getattr(getattr(request, 'user', None), 'pk', None)
    audit_logger.info(
        "[ADMIN_AUDIT] actor=%s (id=%s) action=%s target=%s",
        actor,
        actor_id,
        action,
        target_desc,
    )

# إلغاء تسجيل نموذج المجموعات البرمجية لتخفيف التعقيد عن المستخدم العادي
try:
    admin.site.unregister(Group)
except Exception:
    pass

# تخصيص واجهة وعناوين لوحة تحكم Brand Veloura
admin.site.site_header = "Brand Veloura | لوحة إدارة المتجر"
admin.site.site_title = "Brand Veloura الإدارة"
admin.site.index_title = "لوحة التحكم — إدارة العطور، الساعات، ومستحضرات التجميل"

from .models import (
    _is_safe_navigation_url,
    StoreSettings, PaymentAccount, ShippingZone, 
    Category, Brand, Product, ProductImage, 
    GiftBundle, GiftBundleItem,
    Order, OrderItem, HeroBanner, UserProfile, Notification,
    WebPushSubscription
)
from .signals import invalidate_home_and_catalog_cache

# تزويد قوالب لوحة الإدارة بإحصائيات لوحة التحكم وسعر الصرف المباشر
original_admin_each_context = admin.site.each_context

def custom_admin_each_context(request):
    ctx = original_admin_each_context(request)
    try:
        settings_obj = StoreSettings.get_settings()
        ctx['store_settings'] = settings_obj
        ctx['yer_per_sar'] = settings_obj.yer_per_sar

        pending_count = cache_get_or_set_safe(
            'bv_admin_pending_orders',
            lambda: Order.objects.filter(status='pending_verification').count(),
            timeout=15,
            jitter_ratio=0.0,
        ) or 0
        ctx['admin_pending_orders'] = pending_count

        resolver_match = getattr(request, 'resolver_match', None)
        if getattr(resolver_match, 'namespace', '') == 'admin' and getattr(resolver_match, 'url_name', '') == 'index':
            def _build_dashboard_metrics():
                order_stats = Order.objects.aggregate(
                    total_orders=Count('id'),
                    pending_orders=Count('id', filter=Q(status='pending_verification')),
                    confirmed_sales_yer=Sum('total_yer', filter=Q(status__in=CONFIRMED_ORDER_STATUSES)),
                    confirmed_sales_sar=Sum('total_sar', filter=Q(status__in=CONFIRMED_ORDER_STATUSES)),
                )
                return {
                    'admin_total_orders': order_stats['total_orders'] or 0,
                    'admin_pending_orders': order_stats['pending_orders'] or 0,
                    'admin_total_sales_yer': order_stats['confirmed_sales_yer'] or 0,
                    'admin_total_sales_sar': order_stats['confirmed_sales_sar'] or 0,
                    'admin_low_stock_count': Product.objects.filter(stock_quantity__lte=3, is_active=True).count(),
                    'admin_recent_orders': list(Order.objects.order_by('-created_at')[:6]),
                }

            dash_metrics = cache_get_or_set_safe(
                'bv_admin_dashboard_metrics',
                _build_dashboard_metrics,
                timeout=30,
                jitter_ratio=0.0,
            ) or {}
            ctx.update(dash_metrics)
    except Exception:
        pass
    return ctx

admin.site.each_context = custom_admin_each_context


# ==============================================================================
# 1. إدارة المستخدمين والمشرفين بشكل مبسط (Simplified User Admin)
# ==============================================================================

class SimplifiedUserAdmin(DefaultUserAdmin):
    """إدارة مبسطة للمستخدمين تخفي التعقيدات ومئات الصلاحيات البرمجية"""
    list_display = ['username', 'email', 'first_name', 'last_name', 'is_staff_badge', 'date_joined']
    list_filter = ['is_staff', 'is_active', 'date_joined']
    search_fields = ['username', 'first_name', 'last_name', 'email']
    ordering = ['-date_joined']
    list_per_page = 25
    
    fieldsets = (
        ('معلومات الحساب الأساسية', {
            'fields': ('username', 'password')
        }),
        ('البيانات الشخصية والبريد', {
            'fields': (('first_name', 'last_name'), 'email')
        }),
        ('صلاحيات لوحة الإدارة', {
            'description': 'حدد ما إذا كان هذا المستخدم مديراً أو مشرفاً لدخول لوحة التحكم',
            'fields': (('is_active', 'is_staff', 'is_superuser'),)
        }),
        ('بيانات النشاط (اختياري)', {
            'classes': ('collapse',),
            'fields': (('last_login', 'date_joined'),)
        }),
    )

    @admin.display(description='نوع الحساب')
    def is_staff_badge(self, obj):
        if obj.is_superuser:
            return mark_safe('<span style="background: #be123f; color: #fff; padding: 2px 8px; border-radius: 12px; font-size: 11px; font-weight: bold;">مدير رئيسي</span>')
        elif obj.is_staff:
            return mark_safe('<span style="background: #0284c7; color: #fff; padding: 2px 8px; border-radius: 12px; font-size: 11px; font-weight: bold;">مشرف متجر</span>')
        return mark_safe('<span style="color: #64748b; font-size: 11px;">عميل مسجل</span>')

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_superuser and not request.user.is_superuser:
            return False
        return super().has_change_permission(request, obj=obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.is_superuser and not request.user.is_superuser:
            return False
        return super().has_delete_permission(request, obj=obj)

    def get_readonly_fields(self, request, obj=None):
        ro = list(super().get_readonly_fields(request, obj=obj))
        if not request.user.is_superuser:
            for field_name in ('is_staff', 'is_superuser'):
                if field_name not in ro:
                    ro.append(field_name)
        return tuple(ro)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj=obj, **kwargs)
        if not request.user.is_superuser:
            for field_name in ('is_staff', 'is_superuser', 'user_permissions', 'groups'):
                if field_name in form.base_fields:
                    form.base_fields[field_name].disabled = True
        return form

    def save_model(self, request, obj, form, change):
        # حماية صارمة ضد تصعيد الصلاحيات: يمنع أي مشرف غير Superuser من تعديل is_staff أو is_superuser
        if not request.user.is_superuser:
            if change and obj.pk:
                orig = User.objects.filter(pk=obj.pk).values('is_staff', 'is_superuser').first()
                if orig:
                    obj.is_staff = orig['is_staff']
                    obj.is_superuser = orig['is_superuser']
            else:
                obj.is_staff = False
                obj.is_superuser = False
        super().save_model(request, obj, form, change)
        if not change or any(f in form.changed_data for f in ('is_staff', 'is_superuser', 'is_active')):
            _log_admin_audit(
                request,
                'user_privilege_update' if change else 'user_created',
                f"target_user_id={obj.pk} is_staff={obj.is_staff} is_superuser={obj.is_superuser} is_active={obj.is_active}",
            )

try:
    admin.site.unregister(User)
    admin.site.register(User, SimplifiedUserAdmin)
except Exception:
    pass


# ==============================================================================
# 2. أقسام وفئات المتجر (Categories)
# ==============================================================================

class SubCategoryInline(admin.TabularInline):
    """إمكانية إضافة وإدارة التصنيفات الفرعية (مثل: رجالي، نسائي، شرقي) مباشرة من صفحة القسم الرئيسي"""
    model = Category
    extra = 1
    fk_name = 'parent'
    fields = ['name_ar', 'image', 'is_featured', 'is_active', 'display_order']
    verbose_name = 'تصنيف فرعي'
    verbose_name_plural = 'التصنيفات الفرعية التابعة لهذا القسم'
    show_change_link = True


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = [
        'image_preview', 'name_ar', 'hierarchy_badge', 'products_count', 
        'show_in_home_slider', 'home_slider_order', 'is_featured', 'is_active', 'display_order'
    ]
    list_editable = ['show_in_home_slider', 'home_slider_order', 'is_featured', 'is_active', 'display_order']
    search_fields = ['name_ar', 'name_en']
    list_filter = ['show_in_home_slider', 'parent', 'is_featured', 'is_active']
    autocomplete_fields = ['parent']
    prepopulated_fields = {'slug': ('name_ar',)}
    list_per_page = 25
    inlines = [SubCategoryInline]

    def get_inlines(self, request, obj=None):
        # تفعيل الإضافة الفرعية فقط عند تعديل قسم رئيسي موجود مسبقاً
        if obj is None or obj.parent:
            return []
        # إذا كان الطلب POST بدون حقول الـ formset للإضافات الفرعية (كالاختبارات الآلية أو الحفظ المباشر)، نتجاوز الـ inline
        if request.method == 'POST' and 'subcategories-TOTAL_FORMS' not in request.POST:
            return []
        return self.inlines

    fieldsets = (
        ('معلومات القسم وتصنيفه الهرمي', {
            'description': 'حدد اسم القسم. إن كان قسماً رئيسياً كـ (العطور أو الساعات) اترك حقل القسم الرئيسي فارغاً. وإن كان صنفاً فرعياً اختر القسم الرئيسي التابع له. (ملاحظة: يتم تحديد القسم الافتراضي الذي يفتح تلقائياً في المتجر من إعدادات المتجر فقط لمنع التضارب).',
            'fields': (('name_ar', 'parent'), 'image', ('is_featured', 'is_active', 'display_order'))
        }),
        ('إعدادات شريط القسم في الصفحة الرئيسية', {
            'description': 'تحكم في ظهور هذا القسم كشريط أفقي مستقل للمنتجات في الصفحة الرئيسية وترتيبه بكل سلاسة وبدون تعديل كود',
            'fields': (('show_in_home_slider', 'home_slider_order'), 'home_slider_title')
        }),
        ('بيانات إضافية ورابط SEO (اختياري)', {
            'classes': ('collapse',),
            'description': 'يتم إنشاء الرابط تلقائياً من الاسم، يمكنك ترك هذه الحقول فارغة إن أردت',
            'fields': (('name_en', 'slug'), 'description', 'image_url_fallback')
        }),
    )

    def save_model(self, request, obj, form, change):
        if not getattr(obj, 'category_type', None):
            obj.category_type = 'general'
        super().save_model(request, obj, form, change)

    @admin.display(description='المستوى')
    def hierarchy_badge(self, obj):
        if obj.parent:
            return format_html(
                '<span style="background-color: #f1f5f9; color: #334155; border: 1px solid #cbd5e1; padding: 2px 8px; border-radius: 6px; font-size: 11px;">فرعي من: <strong style="color: #0f172a;">{}</strong></span>',
                obj.parent.name_ar
            )
        return mark_safe(
            '<span style="background-color: #fdf2f8; color: #be123f; border: 1px solid #fecdd3; padding: 2px 8px; border-radius: 6px; font-weight: 700; font-size: 11px;">⭐ قسم رئيسي</span>'
        )

    @admin.display(description='الصورة')
    def image_preview(self, obj):
        return format_html(
            '<img src="{}" style="width: 44px; height: 44px; object-fit: cover; border-radius: 8px; border: 1.5px solid #fecdd3;" />',
            obj.get_image_url
        )

    def get_queryset(self, request):
        from django.db.models import Count
        return super().get_queryset(request).annotate(total_products=Count('products'))

    @admin.display(description='المنتجات التابعة')
    def products_count(self, obj):
        count = getattr(obj, 'total_products', None)
        if count is None:
            count = obj.products.count()
        url = reverse('admin:store_product_changelist') + f"?category__id__exact={obj.id}"
        return format_html(
            '<a href="{}" style="font-weight: 700; color: #be123f; text-decoration: underline;" title="عرض منتجات هذا القسم">{} منتج ↗</a>',
            url, count
        )


@admin.register(Brand)
class BrandAdmin(admin.ModelAdmin):
    list_display = ['logo_preview', 'name_ar', 'name_en', 'products_count', 'is_featured', 'is_active', 'display_order']
    list_filter = ['is_featured', 'is_active', 'categories']
    search_fields = ['name_ar', 'name_en', 'description']
    search_help_text = 'البحث باسم الماركة بالعربي أو الإنجليزي'
    prepopulated_fields = {'slug': ('name_en',)}
    list_editable = ['is_featured', 'is_active', 'display_order']
    filter_horizontal = ['categories']

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _products_count=Count('products', distinct=True)
        )
    fieldsets = (
        ('1. بيانات الماركة والبراند الفاخر', {
            'description': 'أدخل اسم الماركة بالعربي والإنجليزي، وارفع الشعار الرسمي بدقة عالية.',
            'fields': (
                ('name_ar', 'name_en'),
                'slug',
                ('logo', 'logo_url_fallback'),
                'cover_image',
                'description',
                'website',
            )
        }),
        ('2. الأقسام المرتبطة وخيارات العرض', {
            'description': 'حدد الأقسام التي تتبع لها منتجات هذه الماركة (عطور، ساعات، تجميل...) وتفعيل ظهورها في شريط الرئيسية.',
            'fields': (
                'categories',
                ('is_featured', 'is_active', 'display_order'),
            )
        }),
    )

    @admin.display(description='الشعار')
    def logo_preview(self, obj):
        url = obj.get_logo_url
        if url:
            return format_html(
                '<img src="{}" style="width: 36px; height: 36px; object-fit: contain; border-radius: 8px; border: 1px solid #fecdd3; background: #ffffff; padding: 2px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);" />',
                url
            )
        return mark_safe('<span style="color: #94a3b8; font-size: 11px;">—</span>')

    @admin.display(description='المنتجات', ordering='_products_count')
    def products_count(self, obj):
        count = getattr(obj, '_products_count', None)
        if count is None:
            count = obj.products.count()
        if count > 0:
            url = reverse('admin:store_product_changelist') + f"?brand__id__exact={obj.id}"
            return format_html(
                '<a href="{}" style="font-weight: 700; color: #be123f; font-family: var(--bv-font-num); text-decoration: underline;" title="عرض منتجات هذا البراند">{} منتج ↗</a>',
                url, count
            )
        return mark_safe('<span style="color: #94a3b8; font-size: 11px;">لا يوجد</span>')


# ==============================================================================
# 3. إدارة صور ومنتجات المتجر الفاخرة (Products)
# ==============================================================================

class ProductImageInline(admin.TabularInline):
    """معرض صور المنتج المتعددة بطريقة نظيفة ومبسطة"""
    model = ProductImage
    extra = 1
    fields = ['image', 'image_url_fallback', 'is_primary', 'preview', 'display_order']
    readonly_fields = ['preview']

    @admin.display(description='معاينة')
    def preview(self, instance):
        if instance and instance.pk and instance.get_image_url:
            badge = mark_safe('<span style="display:block; font-size:10px; color:#be123f; font-weight:700; margin-top:2px;">⭐ رئيسية</span>') if instance.is_primary else ''
            return format_html(
                '<div style="text-align: center;"><img src="{}" style="width: 52px; height: 52px; object-fit: cover; border-radius: 8px; border: 1.5px solid #fecdd3; box-shadow: 0 2px 6px rgba(0,0,0,0.06);" />{}</div>',
                instance.get_image_url,
                badge
            )
        return '—'


class ProductAdminForm(forms.ModelForm):
    """نموذج إدارة المنتجات مع تقييد الأخطاء ومنع تضارب البيانات تلقائياً"""
    class Meta:
        model = Product
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'price_yer' in self.fields:
            self.fields['price_yer'].required = False

    def clean(self):
        cleaned_data = super().clean()
        has_grades = cleaned_data.get('has_grades')
        price_yer = cleaned_data.get('price_yer')
        compare_at_price_yer = cleaned_data.get('compare_at_price_yer')
        price_original_yer = cleaned_data.get('price_original_yer')
        compare_at_price_original_yer = cleaned_data.get('compare_at_price_original_yer')
        price_master_yer = cleaned_data.get('price_master_yer')
        compare_at_price_master_yer = cleaned_data.get('compare_at_price_master_yer')
        stock_quantity = cleaned_data.get('stock_quantity')

        if stock_quantity is not None and stock_quantity < 0:
            self.add_error('stock_quantity', 'لا يمكن أن تكون كمية المخزون سالبة.')

        if has_grades:
            if not price_original_yer and not price_master_yer and (not price_yer or price_yer == 0):
                raise ValidationError('عند تفعيل خيار الدرجات (أصلي / ماستر)، يجب تحديد سعر واحد على الأقل (سعر الأصلي أو سعر الماستر).')
            
            # إذا لم يُدخل المستخدم سعراً افتراضياً، يتم ملؤه تلقائياً من سعر الماستر أو الأصلي
            if not price_yer or price_yer == 0:
                if price_master_yer:
                    cleaned_data['price_yer'] = price_master_yer
                elif price_original_yer:
                    cleaned_data['price_yer'] = price_original_yer
        else:
            if not price_yer or price_yer <= 0:
                self.add_error('price_yer', 'يجب إدخال سعر افتراضي أكبر من صفر بالريال اليمني.')

        # التحقق من أن السعر قبل الخصم أعلى من السعر الفعلي
        if compare_at_price_yer and price_yer and compare_at_price_yer <= price_yer:
            self.add_error('compare_at_price_yer', 'السعر قبل الخصم يجب أن يكون أكبر من السعر الحالي لظهور نسبة الخصم بشكل صحيح.')

        if compare_at_price_original_yer and price_original_yer and compare_at_price_original_yer <= price_original_yer:
            self.add_error('compare_at_price_original_yer', 'سعر الأصلي قبل الخصم يجب أن يكون أكبر من السعر الحالي للأصلي.')

        if compare_at_price_master_yer and price_master_yer and compare_at_price_master_yer <= price_master_yer:
            self.add_error('compare_at_price_master_yer', 'سعر الماستر قبل الخصم يجب أن يكون أكبر من السعر الحالي للماستر.')

        return cleaned_data


class LowStockListFilter(admin.SimpleListFilter):
    """فلتر سريع لحالة المخزون يطابق تنبيه لوحة التحكم"""
    title = 'حالة المخزون'
    parameter_name = 'low_stock'

    def lookups(self, request, model_admin):
        return [
            ('low', 'منخفض أو نافد (≤ 3)'),
            ('out', 'نفد من المخزون (0)'),
            ('healthy', 'متوفر (> 3)'),
        ]

    def queryset(self, request, queryset):
        val = self.value()
        if val == 'low':
            return queryset.filter(stock_quantity__lte=3, is_active=True)
        if val == 'out':
            return queryset.filter(stock_quantity__lte=0)
        if val == 'healthy':
            return queryset.filter(stock_quantity__gt=3)
        return queryset


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    form = ProductAdminForm
    list_display = [
        'image_preview', 'name_ar', 'brand_name_badge', 'category', 
        'formatted_price_yer', 'formatted_price_sar', 'grades_badge', 
        'stock_badge', 'is_featured', 'is_new', 'is_active'
    ]
    list_filter = [
        LowStockListFilter, 'is_active', 'is_featured', 'is_new', 'is_best_seller', 
        'has_grades', 'category', 'brand'
    ]
    search_fields = ['name_ar', 'name_en', 'brand__name_ar', 'brand__name_en', 'brand_name', 'sku']
    search_help_text = 'البحث باسم المنتج بالعربي أو الإنجليزي، الماركة (Brand)، أو رمز SKU'
    list_per_page = 25

    def lookup_allowed(self, lookup, value):
        if lookup == 'stock_quantity__lte':
            return True
        return super().lookup_allowed(lookup, value)
    list_editable = ['is_featured', 'is_new', 'is_active']
    list_select_related = ['category', 'brand']
    autocomplete_fields = ['category', 'brand']
    prepopulated_fields = {'slug': ('name_ar',)}
    readonly_fields = ['currency_preview_info', 'created_at', 'updated_at']
    inlines = [ProductImageInline]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('category', 'brand').prefetch_related('images')

    actions = [
        'duplicate_products',
        'send_push_campaign',
        'make_active',
        'make_inactive',
        'make_featured',
        'unmake_featured',
        'mark_as_new',
        'unmark_as_new',
        'mark_out_of_stock'
    ]

    fieldsets = (
        ('1. القسم والماركة وهوية المنتج الفاخر', {
            'description': 'حدد القسم الرئيسي للمنتج، واختر الماركة (البراند) من القائمة أو أضف ماركة جديدة بالضغط على علامة +، واكتب اسم المنتج.',
            'fields': (
                ('category', 'brand'),
                ('name_ar', 'name_en'),
                'description',
            )
        }),
        ('2. التسعير الأساسي، التخفيض، والمخزون', {
            'description': 'حدد السعر بالريال اليمني (العملة الأساسية). يتم تحويل السعر للريال السعودي للعملاء والمغتربين تلقائياً وفق سعر الصرف اليومي المحدد في إعدادات المتجر.',
            'fields': (
                ('price_yer', 'compare_at_price_yer'),
                'stock_quantity',
                'currency_preview_info',
            )
        }),
        ('3. خيارات درجات العطور والمنتجات (أصلي 100% وماستر طبق الأصل مع التخفيضات)', {
            'classes': ('collapse',),
            'description': 'إذا كان المنتج يتوفر بخياري (أصلي 100% وماستر كواليتي طبق الأصل)، فعّل هذا الخيار وحدد السعر الحالي وسعر ما قبل التخفيض (اختياري) لكل درجة لتمكين العميل من الاختيار ومشاهدة الخصم.',
            'fields': (
                'has_grades',
                ('price_original_yer', 'compare_at_price_original_yer'),
                ('price_master_yer', 'compare_at_price_master_yer'),
            )
        }),
        ('4. إعدادات العرض والترويج والشارات في المتجر', {
            'description': 'تحكم في ظهور المنتج في واجهة المتجر، وإبرازه في قسم المميز، الأكثر مبيعاً، أو قسم وصل حديثاً.',
            'fields': (
                ('is_active', 'is_featured'),
                ('is_new', 'is_best_seller'),
            )
        }),
        ('5. رمز التخزين ورابط المتجر (SKU & SEO)', {
            'classes': ('collapse',),
            'description': 'رمز التخزين التعريفي ورابط المنتج (Slug) يتم توليده تلقائياً من اسم المنتج أو يمكنك تخصيصه.',
            'fields': (
                ('sku', 'slug'),
            )
        }),
        ('6. إرسال إشعار ترويجي فوري لهواتف العملاء (Web Push Broadcast)', {
            'classes': ('collapse',),
            'description': 'عند تفعيل خيار الإرسال والضغط على حفظ، سيتم إرسال إشعار فوري لهواتف جميع مشتركي التطبيق بالتخفيض أو بالمنتج الجديد مع تحويلهم مباشرة لصفحة المنتج عند النقر.',
            'fields': (
                'send_push_notification_on_save',
                ('push_notification_title', 'push_notification_body'),
            )
        }),
    )

    def save_model(self, request, obj, form, change):
        send_push = form.cleaned_data.get('send_push_notification_on_save', False)
        custom_title = form.cleaned_data.get('push_notification_title', '')
        custom_body = form.cleaned_data.get('push_notification_body', '')
        obj.send_push_notification_on_save = False
        super().save_model(request, obj, form, change)

        if send_push:
            from .push_notifications import send_product_promotion_push
            sent = send_product_promotion_push(obj, custom_title=custom_title, custom_body=custom_body)
            self.message_user(request, f"📢 تم إرسال الإشعار الترويجي لمنتج ({obj.name_ar}) بنجاح إلى {sent} من مشتركي التطبيق!")

    @admin.display(description='الماركة', ordering='brand_name')
    def brand_name_badge(self, obj):
        name = obj.effective_brand_name
        if name:
            return format_html(
                '<span style="background: #fdf2f8; color: #be123f; border: 1px solid #fecdd3; padding: 2px 8px; border-radius: 6px; font-weight: 700; font-size: 11px;">{}</span>',
                name
            )
        return mark_safe('<span style="color: #94a3b8; font-size: 11px;">—</span>')

    @admin.display(description='المخزون', ordering='stock_quantity')
    def stock_badge(self, obj):
        if obj.stock_quantity <= 0:
            return mark_safe('<span style="background-color: #fee2e2; color: #dc2626; border: 1px solid #fca5a5; padding: 2px 8px; border-radius: 6px; font-weight: bold; font-size: 11px;">نفد من المخزون ⚠️</span>')
        elif obj.stock_quantity <= 3:
            return format_html('<span style="background-color: #fef3c7; color: #d97706; border: 1px solid #fcd34d; padding: 2px 8px; border-radius: 6px; font-weight: bold; font-size: 11px;">متبقي {} فقط!</span>', obj.stock_quantity)
        return format_html('<span style="color: #059669; font-weight: bold; font-size: 11px;">{} قطعة</span>', obj.stock_quantity)

    @admin.display(description='أصلي / ماستر')
    def grades_badge(self, obj):
        if obj.has_grades:
            orig = f"{obj.price_original_yer:,.0f}" if obj.price_original_yer else "—"
            mast = f"{obj.price_master_yer:,.0f}" if obj.price_master_yer else "—"
            orig_disc = f" (-{obj.discount_percentage_original}%)" if obj.discount_percentage_original > 0 else ""
            mast_disc = f" (-{obj.discount_percentage_master}%)" if obj.discount_percentage_master > 0 else ""
            return format_html(
                '<span style="background-color: #fdf2f8; color: #be185d; border: 1px solid #fbcfe8; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: bold;">أصلي: {}{} | ماستر: {}{}</span>',
                orig, orig_disc, mast, mast_disc
            )
        return mark_safe('<span style="color: #94a3b8; font-size: 11px;">—</span>')

    @admin.display(description='الصورة')
    def image_preview(self, obj):
        url = obj.primary_image_url
        return format_html(
            '<img src="{}" style="width: 46px; height: 46px; object-fit: cover; border-radius: 8px; border: 1.5px solid #fecdd3; box-shadow: 0 2px 5px rgba(0,0,0,0.05);" />',
            url
        )

    @admin.display(description='السعر (يمني)', ordering='price_yer')
    def formatted_price_yer(self, obj):
        return format_html('<span style="font-weight: 700; color: #0f172a;">{}</span>', f"{obj.price_yer:,.0f} ر.ي")

    @admin.display(description='المعادل (سعودي)')
    def formatted_price_sar(self, obj):
        return format_html('<span style="color: #be123f; font-weight: 700;">{} ر.س</span>', obj.price_sar)

    @admin.display(description='ملخص التسعير وسعر الصرف المباشر')
    def currency_preview_info(self, obj):
        if not obj or not obj.pk or not obj.price_yer:
            return "احفظ المنتج لحساب المعادل بالريال السعودي ونسب الخصم آلياً."
        settings_obj = StoreSettings.get_settings()
        rate = settings_obj.yer_per_sar or Decimal('530')
        sar_price = obj.price_sar

        discount_block = ''
        if obj.compare_at_price_yer and obj.compare_at_price_yer > obj.price_yer:
            discount_block = format_html(
                '<div>'
                '<span style="color: #64748b; font-size: 11px; display: block;">نسبة الخصم المعروضة:</span>'
                '<span style="background: #be123f; color: #fff; padding: 2px 8px; border-radius: 6px; font-weight: bold; font-size: 12px;">خصم {}%</span>'
                '<span style="color: #64748b; font-size: 11px; text-decoration: line-through;">({} ر.ي / {} ر.س)</span>'
                '</div>',
                obj.discount_percentage,
                f"{obj.compare_at_price_yer:,.0f}",
                obj.compare_at_price_sar,
            )

        grades_block = ''
        if obj.has_grades:
            orig_yer = f"{obj.price_original_yer:,.0f}" if obj.price_original_yer else "—"
            orig_sar = f"{obj.price_original_sar}" if obj.price_original_sar else "—"
            orig_comp = (
                format_html('<span style="color:#64748b;font-size:11px;text-decoration:line-through;margin-right:4px;">({} ر.ي)</span>', f"{obj.compare_at_price_original_yer:,.0f}")
                if obj.compare_at_price_original_yer else ''
            )
            orig_disc = (
                format_html('<span style="background:#be123f;color:#fff;padding:1px 6px;border-radius:4px;font-size:10px;margin-right:4px;">خصم {}%</span>', obj.discount_percentage_original)
                if obj.discount_percentage_original > 0 else ''
            )

            mast_yer = f"{obj.price_master_yer:,.0f}" if obj.price_master_yer else "—"
            mast_sar = f"{obj.price_master_sar}" if obj.price_master_sar else "—"
            mast_comp = (
                format_html('<span style="color:#64748b;font-size:11px;text-decoration:line-through;margin-right:4px;">({} ر.ي)</span>', f"{obj.compare_at_price_master_yer:,.0f}")
                if obj.compare_at_price_master_yer else ''
            )
            mast_disc = (
                format_html('<span style="background:#be123f;color:#fff;padding:1px 6px;border-radius:4px;font-size:10px;margin-right:4px;">خصم {}%</span>', obj.discount_percentage_master)
                if obj.discount_percentage_master > 0 else ''
            )

            grades_block = format_html(
                '<div style="width: 100%; border-top: 1px dashed #fecdd3; padding-top: 8px; margin-top: 4px; display: flex; gap: 24px; flex-wrap: wrap;">'
                '<div><strong style="color: #be123f;">الأصلي 100%:</strong> {} ر.ي ({} ر.س) {}{}</div>'
                '<div><strong style="color: #831843;">ماستر كواليتي:</strong> {} ر.ي ({} ر.س) {}{}</div>'
                '</div>',
                orig_yer, orig_sar, orig_disc, orig_comp,
                mast_yer, mast_sar, mast_disc, mast_comp,
            )

        return format_html(
            '<div style="background: #fff1f2; border: 1.5px solid #fecdd3; border-radius: 10px; padding: 12px 16px; margin-top: 6px; font-size: 13px; line-height: 1.6;">'
            '<div style="display: flex; gap: 20px; flex-wrap: wrap; align-items: center;">'
            '<div>'
            '<span style="color: #64748b; font-size: 11px; display: block;">السعر الحالي بالريال اليمني:</span>'
            '<strong style="color: #0f172a; font-size: 15px;">{} ر.ي</strong>'
            '</div>'
            '<div>'
            '<span style="color: #64748b; font-size: 11px; display: block;">المعادل للعميل بالريال السعودي:</span>'
            '<strong style="color: #be123f; font-size: 15px;">{} ر.س</strong>'
            '<span style="color: #64748b; font-size: 11px;">(سعر الصرف: 1 ر.س = {} ر.ي)</span>'
            '</div>'
            '{}{}</div></div>',
            f"{obj.price_yer:,.0f}",
            sar_price,
            rate,
            discount_block,
            grades_block,
        )

    @admin.action(description='📋 تكرار المنتج المحدد (عمل نسخة للمنتجات المشابهة)')
    def duplicate_products(self, request, queryset):
        count = 0
        for prod in queryset:
            images = list(prod.images.all())
            prod.pk = None
            prod.id = None
            prod.name_ar = f"{prod.name_ar} (نسخة)"
            if prod.name_en:
                prod.name_en = f"{prod.name_en} (Copy)"
            if prod.sku:
                prod.sku = f"{prod.sku}-COPY-{uuid.uuid4().hex[:4].upper()}"
            prod.slug = ""  # auto-generated on save
            prod.save()
            for img in images:
                ProductImage.objects.create(
                    product=prod,
                    image=img.image,
                    image_url_fallback=img.image_url_fallback,
                    is_primary=img.is_primary,
                    display_order=img.display_order
                )
            count += 1
        _log_admin_audit(request, 'duplicate_products', f"count={count}")
        self.message_user(request, f"تم بنجاح تكرار {count} منتج مع كامل صورهم وتفاصيلهم.")

    @admin.action(description='✅ تفعيل وعرض المنتجات المحددة في المتجر')
    def make_active(self, request, queryset):
        updated = queryset.update(is_active=True)
        invalidate_home_and_catalog_cache()
        _log_admin_audit(request, 'products_make_active', f"count={updated}")
        self.message_user(request, f"تم تفعيل {updated} منتج بنجاح.")

    @admin.action(description='🚫 إلغاء تفعيل وإخفاء المنتجات المحددة')
    def make_inactive(self, request, queryset):
        updated = queryset.update(is_active=False)
        invalidate_home_and_catalog_cache()
        _log_admin_audit(request, 'products_make_inactive', f"count={updated}")
        self.message_user(request, f"تم إخفاء {updated} منتج من واجهة المتجر.")

    @admin.action(description='⭐ تمييز في الصفحة الرئيسية (Featured)')
    def make_featured(self, request, queryset):
        updated = queryset.update(is_featured=True)
        invalidate_home_and_catalog_cache()
        self.message_user(request, f"تم تمييز {updated} منتج في الصفحة الرئيسية.")

    @admin.action(description='✖ إلغاء التمييز من الصفحة الرئيسية')
    def unmake_featured(self, request, queryset):
        updated = queryset.update(is_featured=False)
        invalidate_home_and_catalog_cache()
        self.message_user(request, f"تم إلغاء تمييز {updated} منتج.")

    @admin.action(description='✨ إضافة لشارة "وصل حديثاً"')
    def mark_as_new(self, request, queryset):
        updated = queryset.update(is_new=True)
        invalidate_home_and_catalog_cache()
        self.message_user(request, f"تمت إضافة شارة وصل حديثاً لـ {updated} منتج.")

    @admin.action(description='✖ إزالة شارة "وصل حديثاً"')
    def unmark_as_new(self, request, queryset):
        updated = queryset.update(is_new=False)
        invalidate_home_and_catalog_cache()
        self.message_user(request, f"تمت إزالة شارة وصل حديثاً عن {updated} منتج.")

    @admin.action(description='📢 إرسال إشعار ترويجي فوري لهواتف المشتركين (Push Notification)')
    def send_push_campaign(self, request, queryset):
        from .push_notifications import send_product_promotion_push
        total_sent = 0
        for prod in queryset:
            total_sent += send_product_promotion_push(prod)
        _log_admin_audit(request, 'product_push_campaign', f"products={queryset.count()} sent={total_sent}")
        self.message_user(request, f"تم بنجاح إرسال إشعار ترويجي لـ {queryset.count()} منتج إلى {total_sent} جهاز مشترك!")

    @admin.action(description='⚠️ تحديد كـ نفد من المخزون (المخزون = 0)')
    def mark_out_of_stock(self, request, queryset):
        updated = queryset.update(stock_quantity=0)
        invalidate_home_and_catalog_cache()
        _log_admin_audit(request, 'products_mark_out_of_stock', f"count={updated}")
        self.message_user(request, f"تم تحديد المخزون إلى 0 لـ {updated} منتج.")


# ==============================================================================
# 2.5. إدارة باقات الهدايا الجاهزة (Ready Gift Bundles)
# ==============================================================================

class GiftBundleAdminForm(forms.ModelForm):
    """نموذج إدارة وتجهيز باقات الهدايا مع اختيار مرئي مباشر للمنتجات عبر مربعات تحديد ☑"""
    bundle_products = forms.ModelMultipleChoiceField(
        queryset=Product.objects.filter(is_active=True).exclude(category__category_type='bundles').select_related('category', 'brand').order_by('category__category_type', 'name_ar'),
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'bundle-products-checkbox-grid'}),
        required=False,
        label='اختيار منتجات الباقة السريع (ضع علامة ☑ على المنتجات)',
        help_text='ضع علامة ☑ على أي عطر أو ساعة أو مستحضر لإضافته فوراً إلى محتويات هذه الباقة. سيتم حفظها وتنسيقها تلقائياً بالأسفل.'
    )

    class Meta:
        model = GiftBundle
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields['bundle_products'].initial = list(self.instance.items.values_list('product_id', flat=True))


class GiftBundleItemInline(admin.TabularInline):
    model = GiftBundleItem
    extra = 0
    fields = ['product', 'grade', 'quantity', 'custom_note', 'display_order']

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "product":
            kwargs["queryset"] = Product.objects.filter(is_active=True).exclude(category__category_type='bundles').select_related('category', 'brand').order_by('category__category_type', 'name_ar')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(GiftBundle)
class GiftBundleAdmin(admin.ModelAdmin):
    form = GiftBundleAdminForm
    list_display = [
        'cover_preview', 'title_ar', 'formatted_price_yer', 'formatted_price_sar',
        'discount_badge', 'items_count_display', 'packaging_badges',
        'is_featured', 'is_active', 'display_order'
    ]
    list_filter = ['is_active', 'is_featured', 'includes_luxury_packaging', 'includes_gift_card', 'created_at']
    search_fields = ['title_ar', 'title_en', 'subtitle', 'description']
    list_editable = ['is_active', 'is_featured', 'display_order']
    prepopulated_fields = {'slug': ('title_ar',)}
    inlines = [GiftBundleItemInline]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .prefetch_related('items__product__images')
            .annotate(_items_count=Count('items', distinct=True))
        )

    class Media:
        css = {
            'all': ('admin/css/admin_bundle_picker.css',)
        }
        js = ('admin/js/admin_bundle_picker.js',)
    
    fieldsets = (
        ('معلومات الباقة الأساسية', {
            'fields': (
                'title_ar', 'title_en', 'slug', 'subtitle', 'description'
            )
        }),
        ('اختيار المنتجات المشمولة في الهدية (حدد بالعلامة ☑)', {
            'fields': ('bundle_products',),
            'description': 'اختر المنتجات المراد تضمينها في هذه الهدية بوضع علامة ☑ مباشرة. يمكنك أيضاً تعديل الكميات والدرجات في جدول المحتويات بالأسفل.'
        }),
        ('صورة الغلاف', {
            'fields': ('cover_image', 'cover_image_url_fallback')
        }),
        ('التسعير والتوفير', {
            'fields': (
                'price_yer', 'compare_at_price_yer'
            )
        }),
        ('مزايا الهدية والظهور', {
            'fields': (
                'includes_luxury_packaging', 'includes_gift_card',
                'is_active', 'is_featured', 'display_order'
            )
        }),
    )

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        # مزامنة المنتجات المحددة عبر حقل الاختيار السريع bundle_products دون حذف العناصر المضافة من الجدول السفلي
        if 'bundle_products' in form.cleaned_data:
            selected_products = form.cleaned_data['bundle_products']
            selected_pids = set(selected_products.values_list('id', flat=True))
            initial_pids = {int(pid) for pid in (form.fields['bundle_products'].initial or []) if pid}
            removed_from_picker = initial_pids - selected_pids

            inline_active_pids = set()
            for fs in formsets:
                if getattr(fs, 'model', None) is GiftBundleItem:
                    for inline_form in fs.forms:
                        cd = getattr(inline_form, 'cleaned_data', None) or {}
                        if cd and not cd.get('DELETE') and cd.get('product'):
                            inline_active_pids.add(cd['product'].id)

            existing_items = {item.product_id: item for item in form.instance.items.all()}

            # 1. إضافة المنتجات الجديدة المحددة بالعلامة
            current_order = form.instance.items.count()
            for prod in selected_products:
                if prod.id not in existing_items:
                    current_order += 1
                    c_type = getattr(prod.category, 'category_type', '')
                    def_grade = 'master' if c_type == 'perfumes' and prod.has_grades else 'original' if c_type == 'perfumes' else 'standard'
                    GiftBundleItem.objects.create(
                        bundle=form.instance,
                        product=prod,
                        grade=def_grade,
                        quantity=1,
                        display_order=current_order
                    )

            # 2. حذف العناصر التي أُلغي تحديدها صراحةً من منتقي المربعات (باستثناء ما أُضيف أو حُفظ في الجدول السفلي)
            if change:
                for pid in (removed_from_picker - inline_active_pids):
                    item = existing_items.get(pid)
                    if item:
                        item.delete()

    def cover_preview(self, obj):
        img = obj.get_image_url()
        if img:
            return format_html(
                '<img src="{}" style="width: 44px; height: 44px; object-fit: cover; border-radius: 8px; border: 1px solid #fbcfe8;" />',
                img
            )
        return '—'
    cover_preview.short_description = 'الغلاف'

    def formatted_price_yer(self, obj):
        return f"{obj.price_yer:,.0f} ر.ي"
    formatted_price_yer.short_description = 'السعر (يمني)'

    def formatted_price_sar(self, obj):
        return f"{obj.price_sar} ر.س"
    formatted_price_sar.short_description = 'السعر (سعودي)'

    def discount_badge(self, obj):
        disc = obj.discount_percentage
        if disc > 0:
            return format_html(
                '<span style="background: #fdf2f8; color: #db2777; border: 1px solid #fbcfe8; padding: 2px 7px; border-radius: 6px; font-weight: bold; font-size: 11px;">توفير {}%</span>',
                disc
            )
        return '—'
    discount_badge.short_description = 'نسبة التوفير'

    def items_count_display(self, obj):
        c = getattr(obj, '_items_count', None)
        if c is None:
            c = obj.items.count()
        return format_html(
            '<span style="font-weight: bold; color: #1e293b;">{} منتجات</span>',
            c
        )
    items_count_display.short_description = 'عدد المحتويات'

    def packaging_badges(self, obj):
        badges = []
        if obj.includes_luxury_packaging:
            badges.append('<span style="background:#f3e8ff; color:#7e22ce; padding: 2px 6px; border-radius: 4px; font-size: 10px;">🎁 تغليف فاخر</span>')
        if obj.includes_gift_card:
            badges.append('<span style="background:#fef3c7; color:#b45309; padding: 2px 6px; border-radius: 4px; font-size: 10px;">✉️ كرت إهداء</span>')
        return mark_safe('&nbsp;'.join(badges)) if badges else '—'
    packaging_badges.short_description = 'المزايا المشمولة'


# ==============================================================================
# 3. إدارة الطلبات وسندات التحويل والعملاء (Orders)
# ==============================================================================

class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    can_delete = False
    readonly_fields = ['product_image_preview', 'product_name', 'variant_info', 'unit_price_yer', 'quantity', 'total_price_yer']
    fields = ['product_image_preview', 'product_name', 'variant_info', 'unit_price_yer', 'quantity', 'total_price_yer']

    @admin.display(description='المنتج')
    def product_image_preview(self, instance):
        if instance and instance.product_image_url:
            return format_html(
                '<img src="{}" style="width: 45px; height: 45px; object-fit: cover; border-radius: 6px;" />',
                instance.product_image_url
            )
        return '—'


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = [
        'order_number', 'gift_badge', 'customer_name', 'customer_whatsapp_btn', 
        'shipping_city', 'formatted_total_yer', 'currency_due_badge', 
        'payment_method_name', 'receipt_preview', 'status_badge', 'created_at'
    ]
    list_filter = ['status', 'is_gift', 'shipping_city', 'payment_currency_selected', 'created_at']
    search_fields = ['order_number', 'customer_name', 'customer_phone', 'recipient_name', 'payment_reference_no']
    search_help_text = 'البحث برقم الطلب (BV-...)، اسم العميل، رقم الهاتف، أو رقم الحوالة'
    date_hierarchy = 'created_at'
    list_per_page = 25
    list_select_related = ['user', 'payment_method']
    readonly_fields = [
        'order_number', 'created_at', 'updated_at', 
        'receipt_large_view', 'customer_whatsapp_link', 'gift_print_actions', 'invoice_print_actions',
        'formatted_total_yer', 'formatted_total_sar', 'currency_due_badge',
        'formatted_subtotal', 'formatted_shipping_fee', 'stock_deducted', 'exchange_rate_applied', 'user'
    ]
    inlines = [OrderItemInline]
    actions = [
        'mark_as_verified',
        'mark_as_processing',
        'mark_as_out_for_delivery',
        'mark_as_delivered',
        'cancel_and_restore_stock_action',
    ]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user', 'payment_method').prefetch_related('items')

    def has_delete_permission(self, request, obj=None):
        """منع الحذف المادي للطلبات حفاظاً على سلامة المخزون والسجلات المحاسبية — استخدم الإلغاء بدلاً من الحذف"""
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def get_urls(self):
        from .controllers.checkout import (
            admin_print_gift_card,
            admin_print_invoice,
            admin_print_recipient_slip,
        )
        urls = super().get_urls()
        custom_urls = [
            path(
                '<int:order_id>/print-gift-card/',
                self.admin_site.admin_view(admin_print_gift_card),
                name='store_order_print_gift_card',
            ),
            path(
                '<int:order_id>/print-recipient-slip/',
                self.admin_site.admin_view(admin_print_recipient_slip),
                name='store_order_print_recipient_slip',
            ),
            path(
                '<int:order_id>/print-invoice/',
                self.admin_site.admin_view(admin_print_invoice),
                name='store_order_print_invoice',
            ),
        ]
        return custom_urls + urls


    fieldsets = (
        ('حالة الطلب وسند التحويل المرفوع', {
            'description': 'قم بمراجعة سند التحويل المرفوع من العميل وتحديث حالة الطلب (سيتم إرسال إشعار فوري للعميل عند تغيير الحالة)',
            'fields': ('status', 'receipt_large_view', 'customer_whatsapp_link')
        }),
        ('بيانات العميل والتوصيل', {
            'fields': (('customer_name', 'customer_phone'), ('shipping_city', 'shipping_address'), 'customer_notes')
        }),
        ('تفاصيل الدفع والمبالغ المستحقة', {
            'description': 'المبالغ المحتسبة تلقائياً حسب عملة الدفع المختارة',
            'fields': (('payment_method', 'payment_reference_no'), ('currency_due_badge', 'formatted_total_yer', 'formatted_total_sar'), 'invoice_print_actions', 'payment_receipt')
        }),
        ('ملاحظات الإدارة الداخلية', {
            'description': 'ملاحظات خاصة بفريق العمل والمندوب (لا تظهر للعميل)',
            'fields': ('admin_notes',)
        }),
        ('🎁 بيانات الهدية وكارت الإهداء (خاص بطلبات الهدايا فقط)', {
            'classes': ('collapse',),
            'description': 'تُملأ فقط إذا طلب العميل إرسال الطلب كهدية لشخص آخر مع كارت إهداء وتغليف فاخر',
            'fields': (
                'gift_print_actions',
                'is_gift', 
                ('recipient_name', 'recipient_phone'), 
                ('gift_card_sender', 'gift_card_recipient'), 
                'gift_card_message', 
                ('is_luxury_gift_wrapping', 'gift_wrapping_fee_yer'),
                ('preferred_delivery_date', 'hide_invoice_prices')
            )
        }),
        ('بيانات النظام والمخزون المتقدمة', {
            'classes': ('collapse',),
            'description': 'بيانات محاسبية وإحصائية مسجلة تلقائياً من النظام',
            'fields': (('formatted_subtotal', 'formatted_shipping_fee'), ('exchange_rate_applied', 'stock_deducted'), ('order_number', 'user'), ('created_at', 'updated_at'))
        }),
    )

    @admin.display(description='أدوات طباعة الإهداء والتسليم')
    def gift_print_actions(self, obj):
        if not obj or not obj.id:
            return '—'
        card_url = reverse('admin:store_order_print_gift_card', kwargs={'order_id': obj.id})
        slip_url = reverse('admin:store_order_print_recipient_slip', kwargs={'order_id': obj.id})
        return format_html(
            '<div style="display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin: 6px 0;">'
            '<a href="{}" target="_blank" style="background: linear-gradient(135deg, #e83ab8 0%, #be185d 100%); color: white; padding: 7px 16px; border-radius: 8px; font-size: 12px; font-weight: bold; text-decoration: none; display: inline-flex; align-items: center; gap: 6px; box-shadow: 0 2px 6px rgba(232,58,184,0.3);">'
            '<span>🖨️ طباعة كرت الإهداء الملكي الفاخر</span>'
            '</a>'
            '<a href="{}" target="_blank" style="background: #0f172a; color: white; padding: 7px 16px; border-radius: 8px; font-size: 12px; font-weight: bold; text-decoration: none; display: inline-flex; align-items: center; gap: 6px; box-shadow: 0 2px 6px rgba(15,23,42,0.2);">'
            '<span>📄 طباعة سند تسليم الهدية (خالٍ من الأسعار)</span>'
            '</a>'
            '</div>',
            card_url, slip_url
        )

    @admin.display(description='فاتورة المبيعات الرسمية')
    def invoice_print_actions(self, obj):
        if not obj or not obj.id:
            return '—'
        invoice_url = reverse('admin:store_order_print_invoice', kwargs={'order_id': obj.id})
        cloud_link = ''
        if obj.invoice_image:
            cloud_link = format_html(
                '<a href="{}" target="_blank" style="background: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; padding: 6px 14px; border-radius: 8px; font-size: 11px; font-weight: bold; text-decoration: none; display: inline-flex; align-items: center; gap: 4px;">'
                '<span>☁️ استعراض الفاتورة على Cloudinary</span>'
                '</a>',
                obj.invoice_image.url,
            )
        return format_html(
            '<div style="display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin: 6px 0;">'
            '<a href="{}" target="_blank" style="background: #0f172a; color: white; padding: 7px 16px; border-radius: 8px; font-size: 12px; font-weight: bold; text-decoration: none; display: inline-flex; align-items: center; gap: 6px; box-shadow: 0 2px 6px rgba(15,23,42,0.25);">'
            '<span>🖨️ طباعة الفاتورة الرسمية (A4 / PNG)</span>'
            '</a>'
            '{}'
            '</div>',
            invoice_url,
            cloud_link,
        )

    @admin.display(description='مراسلة العميل')
    def customer_whatsapp_link(self, obj):
        if not obj or not obj.customer_phone:
            return '—'
        phone = obj.customer_phone.replace('+', '').replace(' ', '')
        msg = f"مرحباً {obj.customer_name}، نتواصل معك من متجر Brand Veloura بخصوص طلبك رقم #{obj.order_number}."
        url = f"https://wa.me/{phone}?text={urllib.parse.quote(msg)}"
        return format_html(
            '<a href="{}" target="_blank" style="background-color: #25D366; color: white; padding: 6px 14px; border-radius: 8px; font-size: 12px; font-weight: bold; text-decoration: none; display: inline-flex; align-items: center; gap: 6px; box-shadow: 0 2px 6px rgba(37,211,102,0.3);">'
            '<span>💬 مراسلة العميل عبر واتساب ({})</span>'
            '</a>',
            url, obj.customer_phone
        )

    @admin.display(description='مجموع المنتجات الفرعي')
    def formatted_subtotal(self, obj):
        return f"{obj.subtotal_yer:,.0f} ر.ي" if obj.subtotal_yer else "0 ر.ي"

    @admin.display(description='رسوم التوصيل')
    def formatted_shipping_fee(self, obj):
        return f"{obj.shipping_fee_yer:,.0f} ر.ي" if obj.shipping_fee_yer else "0 ر.ي"

    @admin.display(description='النوع')
    def gift_badge(self, obj):
        if obj.is_gift:
            wrap = " + تغليف" if obj.is_luxury_gift_wrapping else ""
            return format_html(
                '<span style="background-color: #fdf2f8; color: #be185d; border: 1px solid #fbcfe8; padding: 2px 7px; border-radius: 6px; font-weight: bold; font-size: 11px;">🎁 هدية{}</span>',
                wrap
            )
        return '—'

    @admin.display(description='المستحق')
    def currency_due_badge(self, obj):
        if obj.payment_currency_selected == 'SAR':
            return format_html(
                '<span style="background-color: #ecfdf5; color: #047857; border: 1px solid #a7f3d0; padding: 2px 7px; border-radius: 6px; font-weight: bold; font-size: 11px;">🇸🇦 {} ر.س</span>',
                obj.total_sar
            )
        formatted_yer = f"{obj.total_yer:,.0f}" if obj.total_yer else "0"
        return format_html(
            '<span style="color: #475569; font-weight: bold; font-size: 11px;">🇾🇪 {} ر.ي</span>',
            formatted_yer
        )

    @admin.display(description='تواصل')
    def customer_whatsapp_btn(self, obj):
        if not obj or not obj.customer_phone:
            return '—'
        phone = obj.customer_phone.replace('+', '').replace(' ', '')
        msg = f"مرحباً {obj.customer_name}، نتواصل معك من متجر Brand Veloura بخصوص طلبك #{obj.order_number}: حالة طلبك الحالية هي ({obj.get_status_display()})."
        url = f"https://wa.me/{phone}?text={urllib.parse.quote(msg)}"
        return format_html(
            '<a href="{}" target="_blank" style="background-color: #25D366; color: white; padding: 3px 8px; border-radius: 6px; font-size: 10px; font-weight: bold; text-decoration: none; display: inline-flex; align-items: center; gap: 3px;">واتساب</a>',
            url
        )

    @admin.display(description='الإجمالي (يمني)')
    def formatted_total_yer(self, obj):
        return f"{obj.total_yer:,.0f} ر.ي" if obj.total_yer else "0 ر.ي"

    @admin.display(description='الإجمالي (سعودي)')
    def formatted_total_sar(self, obj):
        import math
        val = int(math.ceil(obj.total_sar)) if obj.total_sar else 0
        return f"{val:,} ر.س"

    @admin.display(description='حالة الطلب')
    def status_badge(self, obj):
        colors = {
            'pending_verification': '#f59e0b',
            'payment_verified': '#10b981',
            'processing': '#3b82f6',
            'out_for_delivery': '#8b5cf6',
            'delivered': '#059669',
            'cancelled': '#ef4444',
        }
        color = colors.get(obj.status, '#6b7280')
        return format_html(
            '<span style="background-color: {}; color: white; padding: 4px 10px; border-radius: 9999px; font-size: 12px; font-weight: 500;">{}</span>',
            color,
            obj.get_status_display()
        )

    @admin.display(description='إشعار التحويل')
    def receipt_preview(self, obj):
        url = obj.get_receipt_url
        if url:
            return format_html(
                '<a href="{}" target="_blank" title="انقر لتكبير السند">'
                '<img src="{}" style="width: 45px; height: 45px; object-fit: cover; border-radius: 6px; border: 2px solid #be185d; cursor: pointer;" />'
                '</a>',
                url, url
            )
        return mark_safe('<span style="color: #9ca3af; font-size: 12px;">بدون إشعار</span>')

    @admin.display(description='فحص السند مكبراً')
    def receipt_large_view(self, obj):
        url = obj.get_receipt_url
        if url:
            return format_html(
                '<div style="margin-top: 10px;">'
                '<p style="font-weight: 600; margin-bottom: 8px;">معاينة سند / إشعار التحويل المرفوع من العميل:</p>'
                '<a href="{}" target="_blank">'
                '<img src="{}" style="max-width: 400px; max-height: 400px; border-radius: 12px; border: 2px solid #f43f5e; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1);" />'
                '</a>'
                '<p style="color: #6b7280; font-size: 12px; margin-top: 4px;">اضغط على الصورة لفتحها بالحجم الكامل</p>'
                '</div>',
                url, url
            )
        return 'لا يوجد سند تحويل مرفوع لهذا الطلب بعد.'

    @admin.action(description='اعتماد الدفع للطلبات المحددة (تم التحقق)')
    def mark_as_verified(self, request, queryset):
        count = 0
        for order in queryset:
            if order.status != 'payment_verified':
                order.status = 'payment_verified'
                order.save()
                count += 1
        _log_admin_audit(request, 'orders_bulk_verified', f"count={count}")
        self.message_user(request, f'تم اعتماد وتأكيد الدفع لـ {count} طلب بنجاح وإرسال الإشعارات الفورية للعملاء.')

    @admin.action(description='تغيير الحالة إلى (قيد التجهيز والتغليف)')
    def mark_as_processing(self, request, queryset):
        count = 0
        for order in queryset:
            if order.status != 'processing':
                order.status = 'processing'
                order.save()
                count += 1
        _log_admin_audit(request, 'orders_bulk_processing', f"count={count}")
        self.message_user(request, f'تم نقل {count} طلب إلى قيد التجهيز وإشعار العملاء.')

    @admin.action(description='تغيير الحالة إلى (جاري التوصيل مع المندوب)')
    def mark_as_out_for_delivery(self, request, queryset):
        count = 0
        for order in queryset:
            if order.status != 'out_for_delivery':
                order.status = 'out_for_delivery'
                order.save()
                count += 1
        _log_admin_audit(request, 'orders_bulk_out_for_delivery', f"count={count}")
        self.message_user(request, f'تم نقل {count} طلب إلى جاري التوصيل وإشعار العملاء.')

    @admin.action(description='تأكيد استلام العميل للطلب (تم التسليم بنجاح)')
    def mark_as_delivered(self, request, queryset):
        count = 0
        for order in queryset:
            if order.status != 'delivered':
                order.status = 'delivered'
                order.save()
                count += 1
        _log_admin_audit(request, 'orders_bulk_delivered', f"count={count}")
        self.message_user(request, f'تم تحديث {count} طلب إلى مكتمل ومسلم وإشعار العملاء.')

    @admin.action(description='إلغاء الطلبات واسترجاع كمياتها للمخزون آلياً ♻️')
    def cancel_and_restore_stock_action(self, request, queryset):
        restored_count = 0
        for order in queryset:
            if order.status != 'cancelled':
                order.status = 'cancelled'
                order.save()
                restored_count += 1
        _log_admin_audit(request, 'orders_bulk_cancelled', f"count={restored_count}")
        self.message_user(request, f'تم إلغاء {restored_count} طلب واسترجاع كميات منتجاتها إلى المخزون فوراً.')

    def save_model(self, request, obj, form, change):
        old_status = None
        if change and obj.pk:
            try:
                old_status = Order.objects.only('status').get(pk=obj.pk).status
            except Exception:
                pass
        super().save_model(request, obj, form, change)
        if old_status != obj.status:
            _log_admin_audit(
                request,
                'order_status_change',
                f"order={obj.order_number} from={old_status} to={obj.status}",
            )
        if old_status and old_status != obj.status:
            self.message_user(request, "🔔 تم إرسال إشعار تحديث الحالة الفوري لهاتف العميل تلقائياً!")


# ==============================================================================
# 4. إعدادات المتجر وسعر الصرف اليومي (Store Settings)
# ==============================================================================

class StoreSettingsAdminForm(forms.ModelForm):
    """نموذج إعدادات المتجر مع إخفاء المفاتيح السرية بصرياً في الحقول"""
    class Meta:
        model = StoreSettings
        fields = '__all__'
        widgets = {
            'google_client_secret': forms.PasswordInput(
                render_value=True,
                attrs={'autocomplete': 'new-password', 'class': 'vTextField'},
            ),
            'vapid_private_key': forms.PasswordInput(
                render_value=True,
                attrs={'autocomplete': 'new-password', 'class': 'vTextField'},
            ),
        }


@admin.register(StoreSettings)
class StoreSettingsAdmin(admin.ModelAdmin):
    form = StoreSettingsAdminForm
    list_display = ['store_name', 'yer_per_sar', 'cart_reservation_minutes', 'default_category', 'contact_phone', 'contact_whatsapp', 'updated_at']
    autocomplete_fields = ['default_category']

    fieldsets = (
        ('هوية المتجر وسعر الصرف اليومي والقسم الافتراضي الوحيد', {
            'description': 'أي تعديل على سعر الصرف هنا سينعكس فوراً وتلقائياً على كافة أسعار المنتجات المحسوبة بالريال السعودي بدون كسور ومقربة للأعلى. القسم الافتراضي المحدد هنا هو المكان الوحيد المعتمد لتحديد أي قسم يفتح تلقائياً عند زيارة صفحة الأقسام بدون أي تضارب.',
            'fields': (('store_name', 'yer_per_sar'), 'default_category', 'store_tagline', 'store_logo')
        }),
        ('مؤقت حجز السلة وحماية المخزون', {
            'description': 'المدة بالدقائق التي تظل فيها عناصر السلة محجوزة للعميل مع عداد تنازلي فاخر قبل تحرير المخزون تلقائياً للآخرين (ضع 0 لتعطيل المؤقت).',
            'fields': ('cart_reservation_minutes',)
        }),
        ('أرقام التواصل وشريط الإعلانات', {
            'description': 'أرقام التواصل الظاهرة في واجهة المتجر للمحادثات السريعة',
            'fields': (('contact_whatsapp', 'contact_phone'), 'contact_instagram', 'announcement_text', 'is_announcement_active')
        }),
        ('خدمة التغليف الملكي للهدايا', {
            'classes': ('collapse',),
            'fields': ('gift_wrapping_fee_yer',)
        }),
        ('ربط تسجيل الدخول السريع عبر Google OAuth (إعداد تقني)', {
            'classes': ('collapse',),
            'description': 'خاص بالمطورين: أدخل معرف العميل والمفتاح السري لتفعيل تسجيل دخول جوجل بنقرة واحدة',
            'fields': ('google_client_id', 'google_client_secret')
        }),
    )

    def has_add_permission(self, request):
        if self.model.objects.exists():
            return False
        return True

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        safe_changed = [
            f for f in getattr(form, 'changed_data', [])
            if 'secret' not in f and 'private' not in f and 'key' not in f
        ]
        _log_admin_audit(
            request,
            'store_settings_updated',
            f"yer_per_sar={obj.yer_per_sar} cart_reservation_minutes={obj.cart_reservation_minutes} fields={safe_changed}",
        )


# ==============================================================================
# 5. الحسابات البنكية والمحافظ (Payment Accounts)
# ==============================================================================

@admin.register(PaymentAccount)
class PaymentAccountAdmin(admin.ModelAdmin):
    list_display = ['provider_name', 'currency_badge', 'country_badge', 'account_number', 'account_holder_name', 'is_cod', 'is_active', 'display_order']
    list_editable = ['is_active', 'display_order']
    list_filter = ['currency', 'bank_country', 'is_cod', 'is_active']
    search_fields = ['provider_name', 'account_number', 'account_holder_name']
    list_per_page = 25

    fieldsets = (
        ('بيانات الحساب البنكي أو المحفظة', {
            'description': 'تظهر هذه البيانات للعميل في صفحة إتمام الطلب ليقوم بالتحويل إليها ورفع إشعار السند',
            'fields': (('provider_name', 'account_holder_name'), ('account_number', 'currency', 'bank_country'), 'instructions')
        }),
        ('خيارات العرض والدفع عند الاستلام', {
            'fields': (('is_active', 'is_cod', 'display_order'),)
        }),
        ('بيانات مصرفية متقدمة (اختياري)', {
            'classes': ('collapse',),
            'fields': ('iban',)
        }),
    )

    @admin.display(description='العملة')
    def currency_badge(self, obj):
        if obj.currency == 'SAR':
            return mark_safe('<span style="background-color: #ecfdf5; color: #047857; padding: 2px 8px; border-radius: 6px; font-weight: bold; font-size: 11px;">🇸🇦 ريال سعودي فقط</span>')
        elif obj.currency == 'YER':
            return mark_safe('<span style="background-color: #f8fafc; color: #475569; padding: 2px 8px; border-radius: 6px; font-weight: bold; font-size: 11px;">🇾🇪 ريال يمني فقط</span>')
        return mark_safe('<span style="background-color: #fdf2f8; color: #be185d; padding: 2px 8px; border-radius: 6px; font-weight: bold; font-size: 11px;">يقبل الريالين</span>')

    @admin.display(description='الدولة')
    def country_badge(self, obj):
        if obj.bank_country == 'SA':
            return '🇸🇦 السعودية (مغتربين)'
        return '🇾🇪 اليمن (محلي)'


# ==============================================================================
# 6. مناطق ومدن التوصيل (Shipping Zones)
# ==============================================================================

@admin.register(ShippingZone)
class ShippingZoneAdmin(admin.ModelAdmin):
    list_display = ['city_name', 'formatted_fee', 'estimated_delivery_time', 'is_active']
    list_editable = ['is_active']
    search_fields = ['city_name']
    list_per_page = 25

    fieldsets = (
        ('بيانات المدينة ورسوم التوصيل', {
            'fields': (('city_name', 'delivery_fee_yer'), ('estimated_delivery_time', 'is_active'))
        }),
    )

    @admin.display(description='رسوم التوصيل')
    def formatted_fee(self, obj):
        return f"{obj.delivery_fee_yer:,.0f} ر.ي"


# ==============================================================================
# 8. البانرات الترويجية (Hero Banners)
# ==============================================================================

@admin.register(HeroBanner)
class HeroBannerAdmin(admin.ModelAdmin):
    list_display = ['banner_preview', 'title', 'destination_badge', 'button_text', 'display_order', 'is_active']
    list_editable = ['display_order', 'is_active']
    list_filter = ['link_type', 'is_active']
    autocomplete_fields = ['target_category', 'target_product']
    list_per_page = 25

    fieldsets = (
        ('محتوى البانر الإعلاني', {
            'description': 'يظهر هذا البانر في شريط العرض المتحرك في أعلى الصفحة الرئيسية',
            'fields': (('title', 'tag_badge'), 'subtitle', 'image', ('button_text', 'display_order', 'is_active'))
        }),
        ('تحديد وجهة الرابط عند النقر (بدون كتابة مسار يدوي)', {
            'description': 'اختر نوع الوجهة وسيقوم النظام بتوليد رابط التوجيه بدقة وأمان تلقائياً عند الحفظ',
            'fields': (
                'link_type',
                ('target_category', 'target_product'),
                'custom_url',
                'button_link',
            )
        }),
        ('خيارات متقدمة', {
            'classes': ('collapse',),
            'fields': ('image_url_fallback',)
        }),
    )

    @admin.display(description='المعاينة')
    def banner_preview(self, obj):
        return format_html(
            '<img src="{}" style="width: 70px; height: 35px; object-fit: cover; border-radius: 4px;" />',
            obj.get_image_url
        )

    @admin.display(description='الوجهة عند النقر')
    def destination_badge(self, obj):
        text = obj.get_link_type_display()
        if obj.link_type == 'category' and obj.target_category:
            text = f"قسم: {obj.target_category.name_ar}"
        elif obj.link_type == 'product' and obj.target_product:
            text = f"منتج: {obj.target_product.name_ar[:25]}"
        elif obj.link_type == 'custom' and obj.custom_url:
            text = f"مخصص: {obj.custom_url[:25]}"
        return format_html(
            '<span style="background-color: #fdf2f8; color: #be123f; border: 1px solid #fecdd3; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600;">{}</span>',
            text
        )


# ==============================================================================
# 9. مركز الإشعارات والتنبيهات (Notifications)
# ==============================================================================

@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ['title', 'target_badge', 'notification_type_badge', 'is_read_badge', 'created_at', 'link_action']
    list_filter = ['is_read', 'for_admin', 'notification_type', 'created_at']
    search_fields = ['title', 'message', 'recipient__username', 'recipient__email', 'order__order_number']
    list_select_related = ['recipient', 'order']
    list_per_page = 30
    actions = ['mark_as_read', 'mark_as_unread', 'broadcast_push']

    @admin.display(description='الجهة')
    def target_badge(self, obj):
        if obj.for_admin:
            return mark_safe('<span style="background: #be123f; color: #fff; padding: 2px 8px; border-radius: 12px; font-size: 11px; font-weight: bold;">إدارة المتجر</span>')
        if obj.recipient:
            return format_html('<span style="background: #0284c7; color: #fff; padding: 2px 8px; border-radius: 12px; font-size: 11px; font-weight: bold;">{}</span>', obj.recipient.username)
        return mark_safe('<span style="background: #64748b; color: #fff; padding: 2px 8px; border-radius: 12px; font-size: 11px;">عام</span>')

    @admin.display(description='النوع')
    def notification_type_badge(self, obj):
        colors = {
            'order_created': '#d97706',
            'payment_verified': '#10b981',
            'processing': '#6366f1',
            'out_for_delivery': '#8b5cf6',
            'delivered': '#059669',
            'cancelled': '#e11d48',
            'low_stock': '#ea580c',
            'system': '#475569',
        }
        color = colors.get(obj.notification_type, '#64748b')
        return format_html('<span style="background: {}; color: #fff; padding: 2px 8px; border-radius: 12px; font-size: 11px; font-weight: bold;">{}</span>', color, obj.get_notification_type_display())

    @admin.display(description='الحالة')
    def is_read_badge(self, obj):
        if obj.is_read:
            return mark_safe('<span style="color: #10b981; font-weight: bold;">✓ مقروء</span>')
        return mark_safe('<span style="background: #f43f5e; color: #fff; padding: 1px 7px; border-radius: 10px; font-size: 11px; font-weight: bold;">● جديد</span>')

    @admin.display(description='الرابط')
    def link_action(self, obj):
        if obj.link and _is_safe_navigation_url(obj.link):
            return format_html('<a href="{}" style="color: #e11d48; font-weight: bold; text-decoration: underline;">فتح الرابط ↗</a>', obj.link)
        return '-'

    def _collect_unread_cache_keys(self, queryset):
        keys = set()
        for uid, for_admin in queryset.values_list('recipient_id', 'for_admin').distinct():
            if uid:
                keys.add(f'bv_unread_notifications_user_{uid}')
            if for_admin:
                keys.add('bv_admin_unread_notifications')
        return list(keys)

    @admin.action(description='تحديد كمقروء')
    def mark_as_read(self, request, queryset):
        from django.core.cache import cache
        keys = self._collect_unread_cache_keys(queryset)
        count = queryset.update(is_read=True)
        if keys:
            cache.delete_many(keys)
        self.message_user(request, f"تم تحديد {count} إشعار كمقروء بنجاح.")

    @admin.action(description='تحديد كغير مقروء')
    def mark_as_unread(self, request, queryset):
        from django.core.cache import cache
        keys = self._collect_unread_cache_keys(queryset)
        count = queryset.update(is_read=False)
        if keys:
            cache.delete_many(keys)
        self.message_user(request, f"تم تحديد {count} إشعار كغير مقروء.")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if not change and not obj.for_admin:
            from .push_notifications import broadcast_web_push
            broadcast_web_push(
                title=obj.title,
                body=obj.message,
                url=obj.link or "/",
                tag=f"admin-notif-{obj.id}",
                user_filter=obj.recipient,
                record_in_db=False,
            )
            self.message_user(request, "📢 تم إرسال الإشعار الفوري للشريط العلوي في هاتف العميل تلقائياً!")

    @admin.action(description='📢 بث الإشعارات المحددة كهواتف (Web Push Broadcast)')
    def broadcast_push(self, request, queryset):
        from .push_notifications import broadcast_web_push
        total_sent = 0
        for notif in queryset:
            if notif.for_admin:
                continue
            total_sent += broadcast_web_push(
                title=notif.title,
                body=notif.message,
                url=notif.link or "/",
                tag=f"admin-notif-{notif.id}",
                user_filter=notif.recipient,
                record_in_db=False,
            )
        self.message_user(request, f"تم بنجاح بث الإشعارات المحددة إلى الأجهزة المشتركة!")


# ==============================================================================
# 10. ملفات العملاء المسجلين (User Profiles)
# ==============================================================================

@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ['user_name', 'user_email', 'phone', 'preferred_city', 'created_at']
    search_fields = ['user__username', 'user__first_name', 'user__last_name', 'user__email', 'phone', 'preferred_city']
    list_select_related = ['user']
    readonly_fields = ['created_at', 'updated_at']

    @admin.display(description='اسم العميل')
    def user_name(self, obj):
        return obj.user.get_full_name() or obj.user.username

    @admin.display(description='البريد الإلكتروني')
    def user_email(self, obj):
        return obj.user.email or '—'


# ==============================================================================
# 11. مشتركو إشعارات وتطبيق الهاتف (Web Push Subscribers)
# ==============================================================================

@admin.register(WebPushSubscription)
class WebPushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ['subscriber_label', 'user_agent_short', 'created_at', 'updated_at']
    search_fields = ['user__username', 'user__first_name', 'user__email', 'endpoint']
    list_filter = ['created_at']
    list_select_related = ['user']
    readonly_fields = ['created_at', 'updated_at', 'endpoint', 'p256dh', 'auth', 'user_agent']
    actions = ['send_test_push']

    @admin.display(description='المشترك')
    def subscriber_label(self, obj):
        if obj.user:
            return format_html(
                '<span style="font-weight: 700; color: #0284c7;">👤 {}</span>',
                obj.user.get_full_name() or obj.user.username
            )
        return mark_safe('<span style="color: #64748b;">📱 زائر مجهول (هاتف)</span>')

    @admin.display(description='الجهاز / المتصفح')
    def user_agent_short(self, obj):
        return obj.user_agent[:50] + ('...' if len(obj.user_agent) > 50 else '') if obj.user_agent else '—'

    @admin.action(description='🔔 إرسال إشعار تجريبي مباشر للأجهزة المحددة')
    def send_test_push(self, request, queryset):
        from .push_notifications import send_web_push
        count = 0
        for sub in queryset:
            if send_web_push(sub, title="Brand Veloura ✨", body="هذا إشعار تجريبي ناجح من لوحة إدارة المتجر!", url="/"):
                count += 1
        self.message_user(request, f"تم بنجاح إرسال الإشعار التجريبي لـ {count} جهاز.")
