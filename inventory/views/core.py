"""
核心视图模块
包含首页和仪表盘等核心功能
"""
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.shortcuts import render
from django.utils import timezone

from inventory.models import Inventory, Member, OperationLog, Product, Sale, SaleItem
from inventory.permissions import permission_required


@login_required
def index(request):
    """系统首页/仪表盘视图"""
    # 获取系统概览统计
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    week_ago = today - timedelta(days=7)
    month_ago = today - timedelta(days=30)
    
    context = {}
    if request.user.has_perm('inventory.view_product'):
        context['total_products'] = Product.objects.count()
        context['active_products'] = context['total_products']

    if request.user.has_perm('inventory.view_inventory'):
        context['low_stock_products'] = Inventory.objects.filter(quantity__lte=10).count()
        context['out_of_stock_products'] = Inventory.objects.filter(quantity=0).count()

    if request.user.has_perm('inventory.view_sale'):
        completed_sales = Sale.objects.filter(status='COMPLETED')
        context['total_sales'] = completed_sales.count()
        for key, date in [('today', today), ('yesterday', yesterday)]:
            orders = completed_sales.filter(created_at__date=date)
            context[f'{key}_sales'] = orders.count()
            context[f'{key}_sales_amount'] = orders.aggregate(total=Sum('final_amount'))['total'] or 0

        trend = []
        for i in reversed(range(7)):
            date = today - timedelta(days=i)
            amount = completed_sales.filter(created_at__date=date).aggregate(total=Sum('final_amount'))['total']
            trend.append({'date': date.strftime('%m-%d'), 'amount': float(amount or 0)})
        context['sales_trend'] = trend
        context['top_products'] = SaleItem.objects.filter(
            sale__status='COMPLETED', sale__created_at__gte=week_ago
        ).values('product__name').annotate(
            total_qty=Sum('quantity'), total_amount=Sum('subtotal')
        ).order_by('-total_qty')[:5]

    if request.user.has_perm('inventory.view_member'):
        context['total_members'] = Member.objects.count()
        context['active_members'] = context['total_members']
        context['new_members_month'] = Member.objects.filter(created_at__gte=month_ago).count()
        context['current_month'] = today.month
        context['birthday_members'] = Member.objects.filter(
            birthday__month=today.month, is_active=True
        ).order_by('birthday__day')[:10]

    if request.user.has_perm('inventory.view_reports'):
        context['recent_logs'] = OperationLog.objects.order_by('-timestamp')[:10]

    return render(request, 'inventory/index.html', context)


@login_required
@permission_required('view_reports')
def reports_index(request):
    """报表首页视图"""
    return render(request, 'inventory/reports/index.html') 