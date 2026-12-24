"""Full returns keep original sale items and amounts intact."""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from inventory.models import Member, MemberTransaction, Sale, update_inventory
from inventory.utils.logging import log_action


@transaction.atomic
def return_sale(sale_id, operator, reason):
    # Claim the order with the first write so concurrent submissions also serialize on SQLite.
    changed = Sale.objects.filter(pk=sale_id, status='COMPLETED').update(
        status='RETURNED', returned_at=timezone.now(), returned_by=operator, return_reason=reason,
    )
    if not changed:
        raise ValidationError('销售单状态已变更，请重新查看订单。')

    sale = Sale.objects.get(pk=sale_id)
    items = sale.items.select_related('product').order_by('product_id')
    if not items:
        raise ValidationError('这张销售单没有商品明细，无法退货。')
    if sale.member_id:
        Member.objects.filter(pk=sale.member_id).update(
            balance=F('balance') + sale.balance_paid,
            points=F('points') - sale.points_earned,
            total_spend=F('total_spend') - sale.final_amount,
            purchase_count=F('purchase_count') - 1,
            updated_at=timezone.now(),
        )
        MemberTransaction.objects.create(
            member_id=sale.member_id, transaction_type='REFUND', balance_change=sale.balance_paid,
            points_change=-sale.points_earned, description=f'销售单 #{sale.pk} 整单退货',
            created_by=operator, related_object_id=sale.pk, related_object_type='Sale',
        )
    elif sale.balance_paid:
        raise ValidationError('原会员账户不存在，无法退回余额。')

    for item in items:
        success, _, _ = update_inventory(
            item.product, item.quantity, 'IN', operator, f'销售单 #{sale.pk} 整单退货',
        )
        if not success:
            raise ValidationError(f'{item.product.name} 退回库存失败，本次退货未入账。')

    log_action(operator, 'SALE', (
        f'销售单 #{sale.pk} 整单退货，退回余额 {sale.balance_paid}，'
        f'其他渠道 {sale.external_refund}。{reason}'
    ), related_object=sale)
