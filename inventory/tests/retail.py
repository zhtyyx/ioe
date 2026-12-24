"""Shared store data for HTTP workflows, created in Django's test database."""
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.test import TestCase

from inventory.models import Category, Inventory, Member, MemberLevel, Product


class RetailCase(TestCase):
    permissions = ()

    @classmethod
    def setUpTestData(cls):
        cls.clerk = User.objects.create_user('clerk', password='retail-tests')
        for code in cls.permissions:
            cls.clerk.user_permissions.add(Permission.objects.get(
                content_type__app_label='inventory', codename=code,
            ))
        cls.category = Category.objects.create(name='茶叶')
        cls.product = Product.objects.create(
            name='红茶', category=cls.category, barcode='690000000001',
            price=Decimal('10.00'), cost=Decimal('4.00'), color='red', size='M',
        )
        cls.stock = Inventory.objects.create(product=cls.product, quantity=10, warning_level=2)
        cls.level = MemberLevel.objects.create(
            name='银卡', discount=Decimal('0.90'), points_threshold=0, is_default=True,
        )
        cls.member = Member.objects.create(
            name='林一', phone='13000000001', level=cls.level, balance=Decimal('50.00'),
        )

    def setUp(self):
        self.assertTrue(self.client.login(username=self.clerk.username, password='retail-tests'))

    def assertStock(self, quantity):
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, quantity)

    def assertAccount(self, *, balance=50, points=0, spent=0, purchases=0):
        self.member.refresh_from_db()
        self.assertEqual(self.member.balance, balance)
        self.assertEqual(self.member.points, points)
        self.assertEqual(self.member.total_spend, spent)
        self.assertEqual(self.member.purchase_count, purchases)
