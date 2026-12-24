"""Exercise separate database connections with real commits and authenticated sessions."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import Client, TransactionTestCase
from django.urls import reverse

from inventory.models import (
    Category, Inventory, InventoryTransaction, Member, MemberLevel, OperationLog, Product, Sale, SaleItem,
)
from inventory.services.member_service import apply_member_balance_change
from inventory.services.returns import return_sale


class RetailConcurrencyTests(TransactionTestCase):
    def setUp(self):
        name = str(connection.settings_dict['NAME'])
        if connection.vendor == 'sqlite' and (name == ':memory:' or 'mode=memory' in name):
            self.skipTest('需要 inventory.test_settings 的文件型 SQLite 测试库或 PostgreSQL')

    def simultaneous(self, task, inputs):
        barrier = Barrier(len(inputs))

        def run(value):
            try:
                barrier.wait(timeout=10)
                return task(value)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(inputs)) as pool:
            return list(pool.map(run, inputs))

    def test_last_unit_can_only_be_sold_at_one_register(self):
        product = Product.objects.create(
            name='茶', category=Category.objects.create(name='茶叶'), price=10, cost=5, barcode='last',
        )
        stock = Inventory.objects.create(product=product, quantity=1)
        clients = []
        for username in ('first', 'second'):
            user = User.objects.create_user(username=username, password='register-tests')
            user.user_permissions.add(Permission.objects.get(content_type__app_label='inventory', codename='add_sale'))
            client = Client()
            self.assertTrue(client.login(username=username, password='register-tests'))
            clients.append(client)
        url = reverse('sale_create')

        def checkout(client):
            return client.post(url, {
                'products[0][id]': product.pk, 'products[0][quantity]': 1,
                'products[0][price]': 10, 'payment_method': 'cash',
            })

        responses = self.simultaneous(checkout, clients)
        sale = Sale.objects.get()
        self.assertCountEqual([r.url for r in responses], [url, reverse('sale_detail', args=[sale.pk])])
        self.assertEqual((sale.status, sale.final_amount), ('COMPLETED', 10))
        self.assertEqual(SaleItem.objects.get().sale, sale)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 0)
        movement = InventoryTransaction.objects.get()
        self.assertEqual((movement.operator, movement.quantity, movement.transaction_type), (sale.operator, 1, 'OUT'))
        self.assertEqual(OperationLog.objects.filter(operation_type='SALE').count(), 2)

    def test_concurrent_returns_only_reverse_one_sale_once(self):
        operator = User.objects.create_user('manager')
        product = Product.objects.create(
            name='茶', category=Category.objects.create(name='茶叶'), price=10, cost=5, barcode='return',
        )
        stock = Inventory.objects.create(product=product, quantity=5)
        level = MemberLevel.objects.create(name='普通', discount=1, points_threshold=0)
        member = Member.objects.create(name='张一', phone='13100000001', level=level, balance=30,
                                       points=20, total_spend=20, purchase_count=1)
        sale = Sale.objects.create(operator=operator, member=member, total_amount=0, points_earned=20,
                                   status='COMPLETED', payment_method='balance', balance_paid=20)
        SaleItem.objects.create(sale=sale, product=product, price=10, actual_price=10, quantity=2)

        def submit(reason):
            try:
                return_sale(sale.pk, operator, reason)
            except ValidationError:
                return False
            return True

        self.assertCountEqual(self.simultaneous(submit, ['first', 'second']), [True, False])
        stock.refresh_from_db()
        member.refresh_from_db()
        self.assertEqual(stock.quantity, 5)
        self.assertEqual(InventoryTransaction.objects.filter(transaction_type='IN').count(), 1)
        self.assertEqual(member.transactions.get().balance_change, 20)
        self.assertEqual((member.balance, member.points, member.purchase_count, member.total_spend), (50, 0, 0, 0))

    def test_balance_deltas_from_independent_snapshots_both_commit(self):
        level = MemberLevel.objects.create(name='普通', discount=1, points_threshold=0)
        member = Member.objects.create(name='张一', phone='13100000001', balance=100, level=level)
        other_snapshot = Member.objects.get(pk=member.pk)

        def adjust(args):
            account, amount = args
            apply_member_balance_change(account, amount)

        self.simultaneous(adjust, [(member, Decimal('8.20')), (other_snapshot, Decimal('-10.75'))])
        member.refresh_from_db()
        self.assertEqual(member.balance, Decimal('97.45'))
