from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.test import Client
from django.urls import reverse

from inventory.models import InventoryTransaction, MemberTransaction, OperationLog, Sale, SaleItem
from inventory.services.report_service import ReportService

from .retail import RetailCase


class ReturnTests(RetailCase):
    permissions = ('add_sale', 'view_sale', 'view_member', 'void_sale')

    def checkout(self, method='balance'):
        response = self.client.post(reverse('sale_create'), {
            'products[0][id]': self.product.pk, 'products[0][price]': '10', 'products[0][quantity]': 2,
            'member': self.member.pk, 'payment_method': method, 'remark': '原单备注',
        })
        sale = Sale.objects.get()
        self.assertRedirects(response, reverse('sale_detail', args=[sale.pk]))
        self.assertStock(8)
        return sale

    def test_balance_return_restores_accounts_and_preserves_sale_history(self):
        sale = self.checkout()
        self.assertAccount(balance=32, purchases=1, spent=18, points=18)
        url = reverse('sale_return', args=[sale.pk])
        self.assertContains(self.client.get(url), '退回会员余额 ¥18.00')
        response = self.client.post(url, {'reason': '包装破损', 'confirm': 'on'})
        self.assertRedirects(response, reverse('sale_detail', args=[sale.pk]))
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'RETURNED')
        self.assertEqual(sale.return_reason, '包装破损')
        self.assertIsNotNone(sale.returned_at)
        self.assertEqual(sale.returned_by, self.clerk)
        self.assertEqual((sale.remark, sale.total_amount, sale.final_amount, sale.balance_paid),
                         ('原单备注', 20, 18, 18))
        self.assertEqual(sale.items.get().quantity, 2)
        self.assertStock(10)
        self.assertAccount()
        refund = self.member.transactions.get(transaction_type='REFUND')
        self.assertEqual((refund.points_change, refund.balance_change), (-18, 18))
        self.assertEqual((refund.created_by, refund.related_object_id), (self.clerk, sale.pk))
        self.assertEqual(InventoryTransaction.objects.get(transaction_type='IN').quantity, 2)
        self.assertEqual(OperationLog.objects.get(details__contains='整单退货').operator, self.clerk)
        self.assertNotContains(self.client.get(response.url), url)
        for route in ('sale_return', 'sale_complete', 'sale_cancel'):
            self.assertRedirects(self.client.post(reverse(route, args=[sale.pk]), {'confirm': 'on'}), response.url)
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'RETURNED')
        self.assertEqual(InventoryTransaction.objects.count(), 2)
        self.assertEqual(MemberTransaction.objects.count(), 2)
        self.assertAccount()
        self.assertStock(10)

    def test_mixed_payment_only_credits_balance_portion(self):
        sale = Sale.objects.create(operator=self.clerk, member=self.member, total_amount=0)
        SaleItem.objects.create(sale=sale, product=self.product, quantity=2, price=10, actual_price=10)
        self.client.post(reverse('sale_complete', args=[sale.pk]), {
            'payment_method': 'mixed', 'balance_amount': '5.65',
        })
        self.assertAccount(balance=Decimal('44.35'), purchases=1, spent=18, points=18)
        url = reverse('sale_return', args=[sale.pk])
        page = self.client.get(url)
        self.assertContains(page, '原收款渠道退还 ¥12.35')
        self.assertContains(page, '退回会员余额 ¥5.65')
        self.client.post(url, {'confirm': 'on'})
        self.assertAccount()
        self.assertStock(10)
        self.assertEqual(self.member.transactions.get(transaction_type='REFUND').balance_change, Decimal('5.65'))

    def test_cash_return_excluded_from_sales_profit_and_member_totals(self):
        sale = self.checkout('cash')
        self.assertEqual(self.client.get(reverse('sale_list')).context['today_sales'], 18)
        self.client.post(reverse('sale_return', args=[sale.pk]), {'confirm': 'on'})
        self.assertAccount()
        self.assertEqual(self.member.transactions.get().balance_change, 0)
        self.assertEqual(self.client.get(reverse('index')).context['today_sales_amount'], 0)
        listing = self.client.get(reverse('sale_list'))
        self.assertContains(listing, '已退货')
        self.assertEqual(listing.context['month_sales'], 0)
        self.assertEqual(listing.context['today_sales'], 0)
        self.assertEqual(list(self.client.get(reverse('member_purchases')).context['member_stats']), [])
        detail = self.client.get(reverse('member_detail', args=[self.member.pk]))
        self.assertEqual((detail.context['total_spent'], detail.context['visit_count']), (0, 0))
        self.assertEqual(ReportService.get_profit_report()['order_count'], 0)
        self.assertEqual(list(ReportService.get_top_selling_products()), [])

    def test_get_unconfirmed_post_and_missing_csrf_leave_order_intact(self):
        sale = self.checkout()
        url = reverse('sale_return', args=[sale.pk])
        client = Client(enforce_csrf_checks=True)
        self.assertTrue(client.login(username=self.clerk.username, password='retail-tests'))
        self.assertEqual(client.get(url).status_code, 200)
        self.assertEqual(client.post(url, {'confirm': 'on'}).status_code, 403)
        response = client.post(url, {'csrfmiddlewaretoken': client.cookies['csrftoken'].value})
        self.assertIn('confirm', response.context['form'].errors)
        self.assertStock(8)
        self.assertAccount(balance=32, purchases=1, spent=18, points=18)
        self.assertFalse(MemberTransaction.objects.filter(transaction_type='REFUND').exists())

    def test_only_return_authority_can_reverse_a_completed_order(self):
        sale = self.checkout()
        user = User.objects.create_user('ordinary', password='retail-tests')
        user.user_permissions.add(Permission.objects.get(content_type__app_label='inventory', codename='view_sale'))
        self.assertTrue(self.client.login(username=user.username, password='retail-tests'))
        url = reverse('sale_return', args=[sale.pk])
        self.assertNotContains(self.client.get(reverse('sale_detail', args=[sale.pk])), url)
        self.assertRedirects(self.client.post(url, {'confirm': 'on'}), reverse('index'))
        self.assertStock(8)
        self.assertAccount(balance=32, purchases=1, spent=18, points=18)

    def test_draft_cancelled_and_empty_historical_orders_cannot_be_returned(self):
        for status in ('DRAFT', 'CANCELLED', 'COMPLETED'):
            with self.subTest(status=status):
                sale = Sale.objects.create(operator=self.clerk, total_amount=10, status=status)
                self.client.post(reverse('sale_return', args=[sale.pk]), {'confirm': 'on'})
                sale.refresh_from_db()
                self.assertEqual(sale.status, status)
                self.assertIsNone(sale.returned_at)
                self.assertIsNone(sale.returned_by)
        self.assertFalse(InventoryTransaction.objects.exists())
        self.assertFalse(OperationLog.objects.exists())
