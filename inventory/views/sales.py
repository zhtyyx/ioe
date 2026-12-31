from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Avg, Count, Max, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from inventory.forms import SaleForm, SaleItemForm
from inventory.forms.sales_forms import ReturnForm
from inventory.models import (
    Inventory, InventoryTransaction, Member, MemberLevel, MemberTransaction,
    OperationLog, Product, Sale, SaleItem,
)
from inventory.models.inventory import update_inventory
from inventory.permissions import permission_required
from inventory.services import member_service
from inventory.services.returns import return_sale
from inventory.utils.query_utils import paginate_queryset


def _normalize_payment_method(payment_method):
    """Normalize legacy form values and reject unsupported payment methods."""
    normalized = payment_method or 'cash'
    if normalized == 'account':
        normalized = 'balance'

    valid_methods = {value for value, _label in Sale.PAYMENT_METHODS}
    if normalized not in valid_methods:
        raise ValueError('不支持的支付方式')

    return normalized


@login_required
@permission_required('view_sale')
def sale_list(request):
    """销售单列表视图"""
    today = timezone.localdate()
    completed = Sale.objects.filter(status='COMPLETED')
    today_sales = completed.filter(created_at__date=today).aggregate(
        total=Sum('final_amount')
    )['total'] or 0
    month_sales = completed.filter(created_at__year=today.year, created_at__month=today.month).aggregate(
        total=Sum('final_amount')
    )['total'] or 0

    search_query = request.GET.get('q', '')
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    
    sales = Sale.objects.all().order_by('-created_at')
    total_sales = sales.count()
    if search_query:
        sales = sales.filter(
            Q(id__icontains=search_query) | 
            Q(member__name__icontains=search_query) | 
            Q(member__phone__icontains=search_query)
        )
    
    if date_from and date_to:
        try:
            sales = sales.filter(
                created_at__date__range=(date.fromisoformat(date_from), date.fromisoformat(date_to)),
            )
        except ValueError:
            # 日期格式不正确，忽略筛选
            pass
    
    page_number = request.GET.get('page', 1)
    paginated_sales = paginate_queryset(sales, page_number)
    
    context = {
        'sales': paginated_sales,
        'search_query': search_query,
        'date_from': date_from,
        'date_to': date_to,
        'today_sales': today_sales,
        'month_sales': month_sales,
        'total_sales': total_sales
    }

    return render(request, 'inventory/sale_list.html', context)

@login_required
@permission_required('view_sale')
def sale_detail(request, sale_id):
    """销售单详情视图"""
    sale = get_object_or_404(Sale, pk=sale_id)
    items = SaleItem.objects.filter(sale=sale).select_related('product')

    context = {
        'sale': sale,
        'items': items,
    }
    
    return render(request, 'inventory/sale_detail.html', context)


def _settle_sale(sale, data, operator):
    """Settle a new or locked draft inside the caller's transaction."""
    if sale.total_amount <= 0:
        raise ValueError('销售单金额必须大于零')

    member_id = data.get('member') or sale.member_id
    member = None
    if member_id:
        try:
            member = Member.objects.select_for_update().get(pk=member_id)
        except (Member.DoesNotExist, ValueError, OverflowError):
            raise ValueError('找不到指定会员') from None

    sale.member = member
    sale.operator = operator
    rate = member.level.discount if member else Decimal('1')
    # 先把实付金额取整到分，再反推折扣。扣款、流水、积分使用同一金额。
    payable = (sale.total_amount * rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    sale.discount_amount = sale.total_amount - payable
    sale.points_earned = int(payable)
    method = _normalize_payment_method(data.get('payment_method') or sale.payment_method)
    sale.payment_method = method
    sale.balance_paid = Decimal('0.00')
    if method in ('balance', 'mixed'):
        if not member:
            raise ValueError('余额或混合支付需要选择会员')
        if method == 'mixed':
            sale.balance_paid = forms.DecimalField(
                max_digits=10, decimal_places=2, min_value=0, max_value=payable,
            ).clean(data.get('balance_amount'))
        else:
            sale.balance_paid = payable
        if member.balance < sale.balance_paid:
            raise ValueError('会员余额不足')

    sale.status = 'COMPLETED'
    sale.save()
    if sale.balance_paid:
        member_service.apply_member_balance_change(member, -sale.balance_paid)
        MemberTransaction.objects.create(
            member=member, transaction_type='PURCHASE', balance_change=-sale.balance_paid,
            description=f'销售单 #{sale.id} 余额支付', created_by=operator,
            related_object_id=sale.id, related_object_type='Sale',
        )
    if member:
        member.points += sale.points_earned
        member.purchase_count += 1
        member.total_spend += payable
        member.save(update_fields=['points', 'purchase_count', 'total_spend', 'updated_at'])
    OperationLog.objects.create(
        operator=operator, operation_type='SALE',
        details=f'完成销售单 #{sale.id}，总金额: {payable}，支付方式: {sale.get_payment_method_display()}',
        related_object_id=sale.id, related_content_type=ContentType.objects.get_for_model(Sale),
    )


def _checkout_items(data):
    items = []
    price_field = forms.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal('0.01'))
    quantity_field = forms.IntegerField(min_value=1)
    for key, product_id in data.items():
        if not key.startswith('products[') or not key.endswith('][id]'):
            continue
        prefix = key.removesuffix('[id]')
        try:
            product = Product.objects.get(pk=product_id)
        except (Product.DoesNotExist, ValueError, OverflowError):
            raise ValueError('找不到指定商品') from None
        quantity = quantity_field.clean(data.get(f'{prefix}[quantity]'))
        raw_price = data.get(f'{prefix}[price]', str(product.price))
        price = price_field.clean(raw_price.replace(',', '.'))
        items.append(SaleItem(
            product=product, quantity=quantity, price=price,
            actual_price=price, subtotal=price * quantity,
        ))
    if not items:
        raise ValueError('销售单创建失败，未能找到任何商品数据。')
    return items


@login_required
@permission_required('add_sale')
def sale_create(request):
    """收银台整单提交。任一明细、扣款或流水失败时回滚整笔交易。"""
    form = SaleForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        try:
            if request.POST.get('payment_method') == 'mixed':
                raise ValueError('收银台暂不支持混合支付，请在草稿销售单结算中使用混合支付')
            items = _checkout_items(request.POST)
            sale = form.save(commit=False)
            sale.total_amount = Sale._meta.get_field('total_amount').clean(
                sum(item.subtotal for item in items), sale,
            )
            with transaction.atomic():
                _settle_sale(sale, request.POST, request.user)
                for item in items:
                    item.sale = sale
                    success, _, _ = update_inventory(
                        item.product, -item.quantity, 'OUT', request.user, f'销售单号：{sale.id}',
                    )
                    if not success:
                        raise ValueError(f'商品 {item.product.name} 出库失败，请检查库存')
                    OperationLog.objects.create(
                        operator=request.user, operation_type='SALE',
                        details=f'销售商品 {item.product.name} 数量 {item.quantity}',
                        related_object_id=sale.id, related_content_type=ContentType.objects.get_for_model(Sale),
                    )
                # 出库已统一记账，批量写入避免 SaleItem.save() 再扣一次。
                SaleItem.objects.bulk_create(items)
        except (ValidationError, ValueError) as exc:
            messages.error(request, '；'.join(exc.messages) if isinstance(exc, ValidationError) else str(exc))
            return redirect('sale_create')
        messages.success(request, '销售单创建成功')
        return redirect('sale_detail', sale_id=sale.id)

    return render(request, 'inventory/sale_form.html', {
        'form': form, 'member_levels': MemberLevel.objects.all(),
    })


@login_required
@permission_required('add_sale')
def sale_item_create(request, sale_id):
    """添加销售单商品视图"""
    sale = get_object_or_404(Sale, id=sale_id)
    if sale.status != 'DRAFT':
        messages.error(request, '只有未完成的销售单可以修改商品')
        return redirect('sale_detail', sale_id=sale.id)

    if request.method == 'POST':
        form = SaleItemForm(request.POST)
        if form.is_valid():
            sale_item = form.save(commit=False)
            sale_item.sale = sale

            try:
                with transaction.atomic():
                    sale = Sale.objects.select_for_update().get(id=sale.id)
                    if sale.status != 'DRAFT':
                        raise ValueError('只有未完成的销售单可以修改商品')

                    inventory = Inventory.objects.select_for_update().get(product=sale_item.product)
                    if inventory.quantity < sale_item.quantity:
                        raise ValueError('库存不足')

                    # 绕过 SaleItem.save() 的库存副作用，避免与本视图的库存流水重复扣减。
                    if sale_item.actual_price is None:
                        sale_item.actual_price = sale_item.price
                    sale_item.subtotal = sale_item.quantity * sale_item.actual_price
                    models.Model.save(sale_item)
                    sale.update_total_amount()
                    sale.save()

                    inventory.quantity -= sale_item.quantity
                    inventory.save()

                    InventoryTransaction.objects.create(
                        product=sale_item.product,
                        transaction_type='OUT',
                        quantity=sale_item.quantity,
                        operator=request.user,
                        notes=f'销售单号：{sale.id}'
                    )

                    OperationLog.objects.create(
                        operator=request.user,
                        operation_type='SALE',
                        details=f'销售商品 {sale_item.product.name} 数量 {sale_item.quantity}',
                        related_object_id=sale.id,
                        related_content_type=ContentType.objects.get_for_model(Sale)
                    )

                messages.success(request, '商品添加成功')
                return redirect('sale_item_create', sale_id=sale.id)
            except (Inventory.DoesNotExist, ValueError) as e:
                messages.error(request, str(e))
    else:
        form = SaleItemForm()
    
    sale_items = sale.items.all()
    return render(request, 'inventory/sale_item_form.html', {
        'form': form,
        'sale': sale,
        'items': sale_items,
        'member_levels': MemberLevel.objects.all(),
    })

@login_required
@permission_required('add_sale')
def sale_complete(request, sale_id):
    """完成销售视图"""
    sale = get_object_or_404(Sale, id=sale_id)

    if sale.status != 'DRAFT':
        messages.error(request, '只有未完成的销售单可以结算')
        return redirect('sale_detail', sale_id=sale.pk)

    if request.method == 'POST':
        form = SaleForm(request.POST, instance=sale)
        if form.is_valid():
            try:
                with transaction.atomic():
                    sale = Sale.objects.select_for_update().get(id=sale.id)
                    if sale.status != 'DRAFT':
                        raise ValueError('只有未完成的销售单可以结算')

                    sale.remark = form.cleaned_data.get('remark', '')
                    sale.update_total_amount()
                    _settle_sale(sale, request.POST, request.user)

                messages.success(request, '销售单已完成')
                return redirect('sale_detail', sale_id=sale.id)
            except (ValidationError, ValueError) as exc:
                messages.error(request, '；'.join(exc.messages) if isinstance(exc, ValidationError) else str(exc))
                return redirect('sale_complete', sale_id=sale.id)
    else:
        form = SaleForm(instance=sale)
    
    return render(request, 'inventory/sale_complete.html', {
        'form': form,
        'sale': sale,
        'items': sale.items.all(),
        'payment_methods': Sale.PAYMENT_METHODS,
    })


@login_required
@permission_required('void_sale')
def sale_return(request, sale_id):
    sale = get_object_or_404(Sale, pk=sale_id)
    if sale.status != 'COMPLETED':
        messages.error(request, '只有已完成的销售单可以退货')
        return redirect('sale_detail', sale_id=sale.pk)

    form = ReturnForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        try:
            return_sale(sale.pk, request.user, form.cleaned_data['reason'])
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, f'销售单 #{sale.pk} 已整单退货')
            return redirect('sale_detail', sale_id=sale.pk)
    return render(request, 'inventory/sale_return.html', {
        'sale': sale, 'items': sale.items.select_related('product'), 'form': form,
    })


@login_required
@permission_required('add_sale')
def sale_cancel(request, sale_id):
    """取消销售单视图"""
    sale = get_object_or_404(Sale, id=sale_id)
    
    if sale.status != 'DRAFT':
        messages.error(request, '只有未完成的销售单可以取消')
        return redirect('sale_detail', sale_id=sale.pk)

    if request.method == 'POST':
        reason = request.POST.get('reason', '')

        with transaction.atomic():
            sale = Sale.objects.select_for_update().get(id=sale.id)
            if sale.status != 'DRAFT':
                messages.error(request, '只有未完成的销售单可以取消')
                return redirect('sale_detail', sale_id=sale.pk)

            for item in sale.items.select_related('product'):
                inventory = Inventory.objects.select_for_update().get(product=item.product)
                inventory.quantity += item.quantity
                inventory.save()

                InventoryTransaction.objects.create(
                    product=item.product,
                    transaction_type='IN',
                    quantity=item.quantity,
                    operator=request.user,
                    notes=f'取消销售单 #{sale.id} 恢复库存'
                )

            sale.status = 'CANCELLED'
            sale.remark = f"{sale.remark or ''}\n取消原因: {reason}".strip()
            sale.save()

            OperationLog.objects.create(
                operator=request.user,
                operation_type='SALE',
                details=f'取消销售单 #{sale.id}，原因: {reason}',
                related_object_id=sale.id,
                related_content_type=ContentType.objects.get_for_model(Sale)
            )
        
        messages.success(request, '销售单已取消')
        return redirect('sale_list')
    
    return render(request, 'inventory/sale_cancel.html', {'sale': sale})

@login_required
@permission_required('add_sale')
@require_POST
def sale_delete_item(request, sale_id, item_id):
    """删除销售单商品视图"""
    with transaction.atomic():
        sale = get_object_or_404(Sale.objects.select_for_update(), id=sale_id)

        if sale.status != 'DRAFT':
            messages.error(request, '只有未完成的销售单可以修改商品')
            return redirect('sale_detail', sale_id=sale.id)

        item = get_object_or_404(
            SaleItem.objects.select_for_update().select_related('product'),
            id=item_id,
            sale=sale,
        )
        product = item.product
        quantity = item.quantity

        success, _, result = update_inventory(
            product=product,
            transaction_type='IN',
            quantity=quantity,
            operator=request.user,
            notes=f'从销售单 #{sale.id} 中删除商品，恢复库存'
        )
        if not success:
            raise ValueError(result)

        OperationLog.objects.create(
            operator=request.user,
            operation_type='SALE',
            details=f'从销售单 #{sale.id} 中删除商品 {product.name}',
            related_object_id=sale.id,
            related_content_type=ContentType.objects.get_for_model(Sale)
        )

        item.delete()
        sale.update_total_amount()
        sale.save()

    messages.success(request, '商品已从销售单中删除')
    return redirect('sale_item_create', sale_id=sale.id)

@login_required
@permission_required('view_sale')
@permission_required('view_member')
def member_purchases(request):
    """会员购买历史报表"""
    member_id = request.GET.get('member_id')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    search_query = request.GET.get('search', '').strip()
    
    sales = Sale.objects.filter(member__isnull=False, status='COMPLETED')
    member = None
    if search_query:
        sales = sales.filter(Q(member__name__icontains=search_query) | Q(member__phone__icontains=search_query))
    
    if member_id:
        try:
            member = Member.objects.get(pk=member_id)
            sales = sales.filter(member=member)
        except (Member.DoesNotExist, ValueError):
            messages.error(request, '无效的会员ID')
    
    if start_date:
        try:
            start_date_obj = datetime.strptime(start_date, '%Y-%m-%d').date()
            sales = sales.filter(created_at__date__gte=start_date_obj)
        except ValueError:
            messages.error(request, '开始日期格式无效')
    
    if end_date:
        try:
            end_date_obj = datetime.strptime(end_date, '%Y-%m-%d').date()
            sales = sales.filter(created_at__date__lte=end_date_obj)
        except ValueError:
            messages.error(request, '结束日期格式无效')
    
    if not member_id:
        member_stats = sales.values(
            'member__id', 'member__name', 'member__phone'
        ).annotate(
            purchase_total=Sum('final_amount'),
            total_sales=Count('id'),
            avg_amount=Avg('final_amount'),
            last_purchase=Max('created_at')
        ).order_by('-purchase_total')
        
        context = {
            'member_stats': member_stats,
            'start_date': start_date,
            'end_date': end_date,
            'search_query': search_query
        }
        return render(request, 'inventory/member_purchases.html', context)
    
    sales = sales.order_by('-created_at')
    
    context = {
        'member': member,
        'sales': sales,
        'start_date': start_date,
        'end_date': end_date,
        'total_amount': sales.aggregate(total=Sum('final_amount'))['total'] or 0
    }
    
    return render(request, 'inventory/member_purchase_details.html', context)

@login_required
@permission_required('view_reports')
def birthday_members_report(request):
    """生日会员报表"""
    month = request.GET.get('month')
    
    if not month:
        month = timezone.now().month
    else:
        try:
            month = int(month)
            if month < 1 or month > 12:
                month = timezone.now().month
        except ValueError:
            month = timezone.now().month
    
    members = Member.objects.filter(
        birthday__isnull=False,  # 确保生日字段不为空
        birthday__month=month,
        is_active=True
    ).order_by('birthday__day')
    
    total_members = members.count()
    
    today = timezone.now().date()
    upcoming_birthdays = []
    upcoming_dates = {}
    for days_ahead in range(8):
        birthday_date = today + timedelta(days=days_ahead)
        upcoming_dates[(birthday_date.month, birthday_date.day)] = birthday_date
    
    for member in members:
        if member.birthday:
            # 仅匹配真实存在的日期，避免在平年构造 2 月 29 日。
            birthday_this_year = upcoming_dates.get(
                (member.birthday.month, member.birthday.day)
            )
            if birthday_this_year is None:
                continue
            
            days_until_birthday = (birthday_this_year - today).days
            
            if 0 <= days_until_birthday <= 7:
                upcoming_birthdays.append({
                    'member': member,
                    'days_until_birthday': days_until_birthday,
                    'birthday_date': birthday_this_year
                })
    
    upcoming_birthdays.sort(key=lambda x: x['days_until_birthday'])
    
    context = {
        'members': members,
        'total_members': total_members,
        'month': month,
        'month_name': {
            1: '一月', 2: '二月', 3: '三月', 4: '四月',
            5: '五月', 6: '六月', 7: '七月', 8: '八月',
            9: '九月', 10: '十月', 11: '十一月', 12: '十二月'
        }[month],
        'upcoming_birthdays': upcoming_birthdays
    }

    return render(request, 'inventory/birthday_members_report.html', context)
