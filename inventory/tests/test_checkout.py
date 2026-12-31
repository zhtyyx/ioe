from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from inventory.models import (
    Inventory, InventoryTransaction, MemberTransaction, OperationLog, Product,
    Sale, SaleItem,
)
from .retail import RetailCase


class RegisterTests(RetailCase):
    permissions = ('add_sale', 'view_sale', 'view_product', 'view_member', 'change_member',
                   'view_inventory', 'change_inventory')

    def checkout(self, *lines, method='cash', **fields):
        data = {'payment_method': method, **fields}
        for index, (product, quantity, price) in enumerate(lines):
            data[f'products[{index}][id]'] = product
            data[f'products[{index}][quantity]'] = quantity
            data[f'products[{index}][price]'] = price
        return self.client.post(reverse('sale_create'), data)

    def assertNoSale(self, response):
        self.assertRedirects(response, reverse('sale_create'), fetch_redirect_response=False)
        for model in (Sale, SaleItem, InventoryTransaction, MemberTransaction, OperationLog):
            self.assertFalse(model.objects.exists(), model.__name__)
        self.assertStock(10)
        self.assertAccount()

    def test_register_search_by_name_and_barcode_reports_available_stock(self):
        other = Product.objects.create(
            name='红茶礼盒', category=self.category, barcode='690000000002', price=20, cost=11,
        )
        Product.objects.create(
            name='红茶旧款', category=self.category, barcode='old', price=3, cost=2, is_active=False,
        )
        result = self.client.get(reverse('product_search_api'), {'query': '红茶'}).json()
        self.assertTrue(result['success'])
        self.assertEqual(result['count'], 2)
        self.assertEqual([(item['id'], item['stock']) for item in result['products']],
                         [(self.product.pk, 10), (other.pk, 0)])
        lookup = 'product_search_by_barcode'
        exact = self.client.get(reverse(lookup, args=[other.barcode])).json()
        self.assertEqual((exact['product_id'], exact['stock']), (other.pk, 0))
        partial = self.client.get(reverse(lookup, args=['69000'])).json()
        self.assertTrue(partial['multiple_matches'])
        self.assertEqual({p['product_id'] for p in partial['products']}, {self.product.pk, other.pk})
        self.assertFalse(self.client.get(reverse(lookup, args=['unknown'])).json()['success'])
        self.assertFalse(Inventory.objects.filter(product=other).exists())

    def test_sale_history_filters_by_member_and_local_day(self):
        self.checkout((self.product.pk, 1, 10), member=self.member.pk)
        current = Sale.objects.get()
        old = Sale.objects.create(member=self.member, total_amount=12, status='COMPLETED')
        Sale.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=10))
        self.checkout((self.product.pk, 1, 10))
        day = timezone.localdate(current.created_at).isoformat()
        history = self.client.get(reverse('sale_list'), {
            'q': self.member.name, 'date_from': day, 'date_to': day,
        })
        self.assertEqual(list(history.context['sales']), [current])
        result = self.client.get(reverse('member_purchases'), {
            'member_id': self.member.pk, 'start_date': day, 'end_date': day,
        })
        self.assertEqual(list(result.context['sales']), [current])

    def test_half_cent_rounding_matches_draft_and_register(self):
        self.checkout((self.product.pk, 1, '10.05'), member=self.member.pk, method='balance')
        draft = Sale.objects.create(member=self.member, operator=self.clerk, total_amount=0)
        SaleItem.objects.create(sale=draft, product=self.product, quantity=1, price=Decimal('10.05'))
        self.assertRedirects(self.client.post(reverse('sale_complete', args=[draft.pk]), {
            'payment_method': 'balance',
        }), reverse('sale_detail', args=[draft.pk]))
        self.assertEqual(Sale.objects.filter(status='COMPLETED', final_amount=Decimal('9.05'),
                                             discount_amount=1, balance_paid=Decimal('9.05')).count(), 2)
        self.assertStock(8)
        self.assertAccount(balance=Decimal('31.90'), spent=Decimal('18.10'), points=18, purchases=2)

    def test_receipt_recharge_scan_and_pay_exact_balance(self):
        self.assertRedirects(self.client.post(reverse('inventory_in'), {
            'product': self.product.pk, 'quantity': 3,
        }), reverse('inventory_list'))
        self.assertRedirects(self.client.post(reverse('member_recharge', args=[self.member.pk]), {
            'amount': '58.00', 'actual_amount': '55.00', 'payment_method': 'wechat',
        }), reverse('member_detail', args=[self.member.pk]))
        lookup = self.client.get(reverse('product_by_barcode', args=[self.product.barcode])).json()
        self.assertEqual(lookup['stock'], 13)
        customer = self.client.get(reverse('member_search_by_phone', args=[self.member.phone])).json()
        self.assertEqual(customer['member_balance'], 108)
        response = self.checkout((lookup['product_id'], 12, lookup['price']),
                                 method='balance', member=customer['member_id'])
        sale = Sale.objects.get()
        self.assertRedirects(response, reverse('sale_detail', args=[sale.pk]))
        self.assertEqual((sale.status, sale.total_amount, sale.discount_amount, sale.final_amount),
                         ('COMPLETED', 120, 12, 108))
        self.assertEqual(sale.balance_paid, 108)
        self.assertAccount(balance=0, points=108, spent=108, purchases=1)
        self.assertStock(1)
        self.assertTrue(self.stock.is_low_stock)
        self.assertEqual(list(self.member.transactions.order_by('pk').values_list(
            'transaction_type', 'balance_change', 'created_by',
        )), [('RECHARGE', 58, self.clerk.pk), ('PURCHASE', -108, self.clerk.pk)])
        self.assertEqual(list(InventoryTransaction.objects.order_by('pk').values_list(
            'transaction_type', 'quantity', 'operator',
        )), [('IN', 3, self.clerk.pk), ('OUT', 12, self.clerk.pk)])

    def test_multi_product_totals_use_line_prices_and_member_rate(self):
        other = Product.objects.create(name='茶罐', barcode='tin', price=5, cost=1, category=self.category)
        Inventory.objects.create(product=other, quantity=1)
        response = self.checkout((self.product.pk, 2, '8,75'), (other.pk, 1, '5.00'),
                                 method='card', member=self.member.pk, total_amount='1', final_amount='1')
        sale = Sale.objects.get()
        self.assertRedirects(response, reverse('sale_detail', args=[sale.pk]))
        self.assertEqual(sale.total_quantity, 3)
        self.assertEqual((sale.total_amount, sale.discount_amount, sale.final_amount),
                         (Decimal('22.50'), Decimal('2.25'), Decimal('20.25')))
        self.assertAccount(points=20, spent=Decimal('20.25'), purchases=1)
        self.assertFalse(MemberTransaction.objects.exists())
        self.assertEqual(list(sale.items.order_by('pk').values_list('product', 'subtotal')),
                         [(self.product.pk, Decimal('17.50')), (other.pk, 5)])
        self.assertEqual(Inventory.objects.get(product=other).quantity, 0)
        self.assertStock(8)
        self.assertEqual(InventoryTransaction.objects.count(), 2)
        self.assertEqual(OperationLog.objects.filter(
            operation_type='SALE', related_object_id=sale.pk, operator=self.clerk,
        ).count(), 3)

    def test_walk_in_tenders_do_not_touch_member_accounts(self):
        for method in ('cash', 'wechat', 'alipay', 'card', 'other'):
            with self.subTest(method=method):
                response = self.checkout((self.product.pk, 1, '10.00'), method=method)
                sale = Sale.objects.get(payment_method=method)
                self.assertRedirects(response, reverse('sale_detail', args=[sale.pk]))
                self.assertIsNone(sale.member)
                self.assertEqual((sale.final_amount, sale.balance_paid, sale.status), (10, 0, 'COMPLETED'))
        self.assertStock(5)
        self.assertAccount()
        self.assertFalse(MemberTransaction.objects.exists())

    def test_balance_payment_requires_member(self):
        self.assertNoSale(self.checkout((self.product.pk, 1, 10), method='balance'))

    def test_rejected_line_does_not_settle_a_partial_basket(self):
        missing_stock = Product.objects.create(name='新茶', barcode='new', category=self.category, price=8, cost=3)
        for line in ((self.product.pk, 11, 1), (self.product.pk, 0, 1), (self.product.pk, '1.5', 1),
                     (self.product.pk, 1, 'bad'), (missing_stock.pk, 1, 8), (missing_stock.pk + 1, 1, 8)):
            with self.subTest(line=line):
                self.assertNoSale(self.checkout((self.product.pk, 1, 10), line,
                                                method='balance', member=self.member.pk))

    def test_combined_shortage_rolls_back_earlier_line_and_payment(self):
        self.assertNoSale(self.checkout((self.product.pk, 7, 2), (self.product.pk, 4, 2),
                                        method='balance', member=self.member.pk))

    def test_invalid_or_overprecision_amount_never_posts(self):
        for price in ('0', '-1', 'Infinity', 'NaN', '2.001', '100000000.00'):
            with self.subTest(price=price):
                self.assertNoSale(self.checkout((self.product.pk, 1, price)))

    def test_unavailable_member_does_not_become_walk_in(self):
        for value in ('missing', self.member.pk + 1):
            with self.subTest(value=value):
                self.assertNoSale(self.checkout((self.product.pk, 1, 10), member=value))

    def test_fractional_discount_reconciles_receipt_and_account_to_cents(self):
        response = self.checkout((self.product.pk, 1, '11.11'), method='balance', member=self.member.pk)
        sale = Sale.objects.get()
        self.assertRedirects(response, reverse('sale_detail', args=[sale.pk]))
        self.assertEqual(sale.final_amount, Decimal('10.00'))
        self.assertEqual(sale.discount_amount, Decimal('1.11'))
        self.assertEqual(sale.balance_paid, sale.final_amount)
        self.assertEqual(self.member.transactions.get().balance_change, -sale.final_amount)
        self.assertAccount(balance=40, spent=10, points=10, purchases=1)


class DraftSettlementTests(RetailCase):
    permissions = ('add_sale', 'view_sale')

    def setUp(self):
        super().setUp()
        self.sale = Sale.objects.create(operator=self.clerk, total_amount=0)
        self.items = reverse('sale_item_create', args=[self.sale.pk])
        self.complete = reverse('sale_complete', args=[self.sale.pk])
        self.detail = reverse('sale_detail', args=[self.sale.pk])

    def add_line(self, quantity=2, price=''):
        return self.client.post(self.items, {
            'product': self.product.pk, 'quantity': quantity, 'price': 10, 'actual_price': price,
        })

    def test_add_then_mixed_payment_and_retry_only_charges_once(self):
        self.assertRedirects(self.add_line(price='9.50'), self.items)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.total_amount, 19)
        self.assertStock(8)
        data = {'member': self.member.pk, 'payment_method': 'mixed', 'balance_amount': '7.10'}
        for _ in range(2):
            self.assertRedirects(self.client.post(self.complete, data), self.detail)
        self.sale.refresh_from_db()
        self.assertEqual((self.sale.status, self.sale.payment_method), ('COMPLETED', 'mixed'))
        self.assertEqual(self.sale.final_amount, Decimal('17.10'))
        self.assertEqual(self.sale.balance_paid, Decimal('7.10'))
        self.assertAccount(balance=Decimal('42.90'), points=17, spent=Decimal('17.10'), purchases=1)
        self.assertStock(8)
        self.assertEqual(InventoryTransaction.objects.get().quantity, 2)
        debit = self.member.transactions.get()
        self.assertEqual(debit.balance_change, Decimal('-7.10'))
        self.assertEqual((debit.related_object_type, debit.related_object_id), ('Sale', self.sale.pk))

    def test_default_price_and_balance_settlement_with_existing_member(self):
        self.sale.member = self.member
        self.sale.save()
        self.assertRedirects(self.add_line(), self.items)
        self.assertEqual(self.sale.items.get().actual_price, self.product.price)
        self.assertRedirects(self.client.post(self.complete, {'payment_method': 'account'}), self.detail)
        self.sale.refresh_from_db()
        self.assertEqual((self.sale.payment_method, self.sale.balance_paid), ('balance', 18))
        self.assertAccount(balance=32, points=18, spent=18, purchases=1)
        self.assertStock(8)

    def test_invalid_quantities_and_shortages_keep_empty_draft(self):
        for quantity in (0, -1, '1.5', 11):
            with self.subTest(quantity=quantity):
                self.assertEqual(self.add_line(quantity).status_code, 200)
                self.assertFalse(self.sale.items.exists())
                self.assertFalse(InventoryTransaction.objects.exists())
                self.assertStock(10)

    def test_draft_rejects_nonpositive_price_without_reserving_stock(self):
        for price in ('-1', '0', '1.001', 'NaN'):
            with self.subTest(price=price):
                response = self.add_line(price=price)
                self.assertEqual(response.status_code, 200)
                self.assertIn('actual_price', response.context['form'].errors)
                self.assertFalse(self.sale.items.exists())
                self.assertStock(10)
                self.assertFalse(InventoryTransaction.objects.exists())

    def test_empty_draft_cannot_record_purchase(self):
        response = self.client.post(self.complete, {'payment_method': 'cash', 'member': self.member.pk})
        self.assertRedirects(response, self.complete)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, 'DRAFT')
        self.assertAccount()
        self.assertFalse(OperationLog.objects.exists())

    def test_mixed_payment_requires_valid_portion_and_member(self):
        self.assertRedirects(self.add_line(), self.items)
        for amount in ('-1', '18.01', 'bad', 'NaN', '1.001', ''):
            with self.subTest(amount=amount):
                response = self.client.post(self.complete, {
                    'member': self.member.pk, 'payment_method': 'mixed', 'balance_amount': amount,
                })
                self.assertRedirects(response, self.complete)
                self.sale.refresh_from_db()
                self.assertEqual(self.sale.status, 'DRAFT')
                self.assertIsNone(self.sale.member)
                self.assertAccount()
        for method in ('balance', 'mixed'):
            self.assertRedirects(self.client.post(self.complete, {'payment_method': method}), self.complete)
        self.assertStock(8)
        self.assertFalse(MemberTransaction.objects.exists())

    def test_cancel_then_complete_keeps_return_and_no_payment(self):
        self.assertRedirects(self.add_line(), self.items)
        cancel = reverse('sale_cancel', args=[self.sale.pk])
        self.assertEqual(self.client.get(cancel).status_code, 200)
        self.assertStock(8)
        self.assertRedirects(self.client.post(cancel, {'reason': '取消购买'}), reverse('sale_list'))
        self.assertRedirects(self.client.post(self.complete, {
            'payment_method': 'balance', 'member': self.member.pk,
        }), self.detail)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.status, 'CANCELLED')
        self.assertIn('取消购买', self.sale.remark)
        self.assertStock(10)
        self.assertAccount()
        self.assertEqual(list(InventoryTransaction.objects.order_by('pk').values_list(
            'transaction_type', 'quantity',
        )), [('OUT', 2), ('IN', 2)])
