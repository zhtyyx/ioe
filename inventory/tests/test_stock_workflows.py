from datetime import datetime, timedelta

from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone

from inventory.exceptions import InventoryValidationError
from inventory.models import (
    Category, Inventory, InventoryCheck, InventoryTransaction, OperationLog, Product,
)
from inventory.permissions import setup_permissions
from inventory.services.inventory_check_service import InventoryCheckService
from inventory.services.inventory_service import InventoryService

from .retail import RetailCase


class StockTests(RetailCase):
    permissions = ('change_inventory', 'view_inventory')

    def test_stock_and_audit_follow_each_movement(self):
        for route, action, amount, expected, movement, delta in (
            ('inventory_out', '', 10, 0, 'OUT', 10),
            ('inventory_in', '', 3, 3, 'IN', 3),
            ('inventory_adjust', 'add', 4, 7, 'ADJUST', 4),
            ('inventory_adjust', 'subtract', 1, 6, 'ADJUST', 1),
            ('inventory_adjust', 'set', 2, 2, 'ADJUST', 4),
        ):
            with self.subTest(route=route, action=action):
                response = self.client.post(reverse(route), {
                    'product': self.product.pk, 'quantity': amount, 'adjustment_action': action,
                })
                self.assertRedirects(response, reverse('inventory_list'))
                self.assertStock(expected)
                entry = InventoryTransaction.objects.latest('pk')
                self.assertEqual((entry.product, entry.operator, entry.transaction_type, entry.quantity),
                                 (self.product, self.clerk, movement, delta))
        self.assertEqual(InventoryTransaction.objects.count(), 5)
        self.assertEqual(OperationLog.objects.filter(
            operator=self.clerk, operation_type='INVENTORY', related_object_id=self.stock.pk,
        ).count(), 5)
        self.assertEqual(list(InventoryService.get_low_stock_items()), [self.stock])
        self.assertEqual(InventoryService.get_inventory_value(), 8)

    def test_invalid_movements_leave_no_stock_or_audit_change(self):
        for route, action, quantity in (
            ('inventory_adjust', 'subtract', 11), ('inventory_adjust', 'set', -1),
            ('inventory_adjust', 'unknown', 1), ('inventory_in', '', 0),
            ('inventory_out', '', 11), ('inventory_out', '', -1), ('inventory_create', '', '1.5'),
        ):
            with self.subTest(route=route, action=action, quantity=quantity):
                response = self.client.post(reverse(route), {
                    'product': self.product.pk, 'quantity': quantity, 'adjustment_action': action,
                })
                self.assertEqual(response.status_code, 200)
                self.assertStock(10)
                self.assertFalse(InventoryTransaction.objects.exists())
                self.assertFalse(OperationLog.objects.exists())

    def test_adjustment_initializes_missing_stock(self):
        self.stock.delete()
        self.assertFalse(InventoryService.check_stock(self.product, 1))
        response = self.client.post(reverse('inventory_adjust'), {
            'product': self.product.pk, 'quantity': 4, 'adjustment_action': 'set',
        })
        self.assertRedirects(response, reverse('inventory_list'))
        self.assertEqual(Inventory.objects.get().quantity, 4)
        self.assertEqual(InventoryTransaction.objects.get().quantity, 4)

    def test_catalog_and_ledger_filters_include_local_day_boundaries(self):
        other = Product.objects.create(name='茶杯', category=self.category, barcode='cup', price=5, cost=3)
        Inventory.objects.create(product=other, quantity=8)
        response = self.client.get(reverse('inventory_list'), {
            'search': '0001', 'category': self.category.pk, 'color': 'red', 'size': 'M',
        })
        self.assertEqual(list(response.context['inventory_items']), [self.stock])
        today = timezone.localdate()
        midnight = timezone.make_aware(datetime.combine(today, datetime.min.time()))
        for offset in (-1, 0, 86399, 86400):
            entry = InventoryTransaction.objects.create(
                product=self.product, transaction_type='IN', operator=self.clerk, quantity=1, notes='到货',
            )
            InventoryTransaction.objects.filter(pk=entry.pk).update(created_at=midnight + timedelta(seconds=offset))
        for product, kind, notes in ((other, 'IN', '到货'), (self.product, 'OUT', '到货'),
                                     (self.product, 'IN', '退回')):
            InventoryTransaction.objects.create(
                product=product, transaction_type=kind, operator=self.clerk, quantity=1, notes=notes,
            )
        response = self.client.get(reverse('inventory_transaction_list'), {
            'type': 'IN', 'product_id': self.product.pk, 'search': '到货',
            'date_from': today.isoformat(), 'date_to': today.isoformat(),
        })
        self.assertEqual([entry.created_at for entry in response.context['page_obj']],
                         [midnight + timedelta(seconds=86399), midnight])

    def test_service_rejects_invalid_operator_and_type(self):
        for kind, operator in (('UNKNOWN', self.clerk), ('IN', None)):
            with self.subTest(kind=kind), self.assertRaises(InventoryValidationError):
                InventoryService.update_stock(self.product, 1, kind, operator)
        self.assertStock(10)
        self.assertFalse(InventoryTransaction.objects.exists())

    def test_low_stock_alert_records_the_operator_without_an_admin_account(self):
        InventoryService.update_stock(self.product, 8, 'OUT', self.clerk)
        self.assertStock(2)
        warning = OperationLog.objects.get(details__contains='库存预警')
        self.assertEqual(warning.operator, self.clerk)


class StocktakeTests(RetailCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        setup_permissions()
        cls.clerk.groups.add(Group.objects.get(name='店长'))

    def create_check(self):
        response = self.client.post(reverse('inventory_check_create'), {
            'name': '茶叶盘点', 'category': self.category.pk,
        })
        self.check = InventoryCheck.objects.get()
        self.detail = reverse('inventory_check_detail', args=[self.check.pk])
        self.assertRedirects(response, self.detail)
        self.item = self.check.items.get(product=self.product)
        self.record = reverse('inventory_check_item_update', args=[self.check.pk, self.item.pk])

    def action(self, name, **data):
        url = reverse('inventory_check_' + name, args=[self.check.pk])
        response = self.client.post(url, data)
        self.check.refresh_from_db()
        return response

    def test_category_snapshot_pending_count_and_valuation(self):
        other = Product.objects.create(name='绿茶', category=self.category, barcode='green', price=2, cost=1)
        Product.objects.create(name='茶匙', category=Category.objects.create(name='配件'),
                               barcode='spoon', price=1, cost=1)
        self.create_check()
        self.assertEqual(self.check.items.count(), 2)
        self.assertEqual(self.check.items.get(product=other).system_quantity, 0)
        self.assertEqual(self.item.system_quantity, 10)
        self.action('start')
        self.assertRedirects(self.client.post(self.record, {'actual_quantity': 9}), self.detail)
        self.action('complete')
        self.assertEqual(self.check.status, 'in_progress')
        self.assertIsNone(self.check.completed_at)
        self.assertEqual(self.client.get(self.detail).context['summary'], {
            'total_items': 2, 'checked_items': 1, 'pending_items': 1, 'items_with_discrepancy': 1,
            'system_value': 40, 'actual_value': 36, 'value_difference': -4,
        })
        self.assertStock(10)

    def test_invalid_counts_and_recording_outside_counting_stage(self):
        self.create_check()
        self.client.post(self.record, {'actual_quantity': 4})
        self.item.refresh_from_db()
        self.assertIsNone(self.item.actual_quantity)
        self.action('start')
        for value in ('-1', '1.5', ''):
            with self.subTest(value=value):
                response = self.client.post(self.record, {'actual_quantity': value})
                self.assertEqual(response.status_code, 200)
                self.assertIn('actual_quantity', response.context['form'].errors)
                self.item.refresh_from_db()
                self.assertIsNone(self.item.checked_at)
        self.assertRedirects(self.client.post(self.record, {'actual_quantity': 0}), self.detail)
        self.item.refresh_from_db()
        self.assertEqual((self.item.difference, self.item.checked_by), (-10, self.clerk))
        self.assertStock(10)

    def test_approval_without_adjustment_does_not_generate_ledger(self):
        self.create_check()
        self.action('start')
        self.client.post(self.record, {'actual_quantity': 6})
        self.action('complete')
        self.assertRedirects(self.action('approve', confirm='on'), self.detail)
        self.assertEqual(self.check.status, 'approved')
        self.assertEqual(self.check.approved_by, self.clerk)
        self.assertIsNotNone(self.check.completed_at)
        self.assertStock(10)
        self.assertFalse(InventoryTransaction.objects.exists())

    def test_approval_only_adjusts_discrepancies_once(self):
        Product.objects.create(name='绿茶', category=self.category, barcode='green', price=2, cost=1)
        self.create_check()
        self.action('start')
        for item in self.check.items.all():
            InventoryCheckService.record_check_item(item, 0, self.clerk)
        self.action('complete')
        self.assertRedirects(self.action('approve', confirm='on', adjust_inventory='on'), self.detail)
        self.assertStock(0)
        self.action('approve', confirm='on', adjust_inventory='on')
        self.action('cancel')
        self.assertEqual(self.check.status, 'approved')
        self.assertEqual(InventoryTransaction.objects.get().product, self.product)

    def test_cancellation_stops_recording_and_review(self):
        self.create_check()
        self.action('start')
        self.assertRedirects(self.action('cancel'), self.detail)
        for action in ('start', 'complete', 'approve', 'cancel'):
            with self.subTest(action=action):
                self.action(action, confirm='on', adjust_inventory='on')
                self.assertEqual(self.check.status, 'cancelled')
        response = self.client.get(reverse('inventory_check_list'), {'q': '茶叶', 'status': 'cancelled'})
        self.assertEqual(list(response.context['inventory_checks']), [self.check])
        self.assertStock(10)
        self.assertFalse(InventoryTransaction.objects.exists())
