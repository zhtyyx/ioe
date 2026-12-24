"""Authentication, role provisioning and CSRF contracts for the single-store app."""
from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import URLPattern, get_resolver, reverse

from inventory.models import (
    Category, Inventory, InventoryCheck, InventoryTransaction, MemberTransaction, Product, RechargeRecord, Sale,
)
from inventory.permissions import ROLES, setup_permissions

from .retail import RetailCase


class RoleTests(TestCase):
    def test_provisioning_is_repeatable_and_uses_inventory_permissions(self):
        setup_permissions()
        setup_permissions()
        for key, role in ROLES.items():
            with self.subTest(key=key):
                account = User.objects.create_user(key)
                account.groups.add(Group.objects.get(name=role['name']))
                self.assertSetEqual(account.get_all_permissions(), {
                    f'inventory.{code}' for code in role['permissions']
                })

    def test_account_editor_initializes_cashier_role_without_returns(self):
        User.objects.create_superuser('store-admin', password='store-tests')
        self.assertTrue(self.client.login(username='store-admin', password='store-tests'))
        self.assertEqual(self.client.get(reverse('user_create')).status_code, 200)
        group = Group.objects.get(name=ROLES['sales']['name'])
        self.assertTrue(group.permissions.filter(codename='add_sale').exists())
        self.assertFalse(group.permissions.filter(codename='void_sale').exists())

    def test_checker_records_but_only_manager_approves(self):
        setup_permissions()
        for username, role in [('checker', 'inventory'), ('manager', 'manager')]:
            user = User.objects.create_user(username, password='store-tests')
            user.groups.add(Group.objects.get(name=ROLES[role]['name']))
        self.assertTrue(self.client.login(username='checker', password='store-tests'))
        product = Product.objects.create(
            name='茶叶', category=Category.objects.create(name='食品'), barcode='count', price=5, cost=2,
        )
        stock = Inventory.objects.create(product=product, quantity=20)
        self.client.post(reverse('inventory_check_create'), {'name': '复核'})
        check = InventoryCheck.objects.get()
        detail = reverse('inventory_check_detail', args=[check.pk])
        self.assertRedirects(self.client.post(reverse('inventory_check_start', args=[check.pk])), detail)
        item = check.items.get()
        self.assertRedirects(self.client.post(reverse('inventory_check_item_update', args=[check.pk, item.pk]),
                                              {'actual_quantity': 16}), detail)
        item.refresh_from_db()
        self.assertEqual(item.checked_by.username, 'checker')
        self.assertRedirects(self.client.post(reverse('inventory_check_complete', args=[check.pk])), detail)
        approve = reverse('inventory_check_approve', args=[check.pk])
        self.assertRedirects(self.client.post(approve, {'confirm': 'on', 'adjust_inventory': 'on'}), reverse('index'))
        check.refresh_from_db()
        self.assertEqual(check.status, 'completed')
        self.assertIsNone(check.approved_by)
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 20)
        self.assertFalse(InventoryTransaction.objects.exists())
        self.client.logout()
        self.assertTrue(self.client.login(username='manager', password='store-tests'))
        self.assertRedirects(self.client.post(approve, {'confirm': 'on', 'adjust_inventory': 'on'}), detail)
        check.refresh_from_db()
        self.assertEqual(check.status, 'approved')
        self.assertEqual(check.approved_by.username, 'manager')
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 16)
        self.assertEqual(InventoryTransaction.objects.get().operator, check.approved_by)


class AccessTests(RetailCase):
    permissions = ('add_sale', 'change_member', 'change_inventory')

    def test_anonymous_business_pages_redirect_to_login_with_return_path(self):
        self.client.logout()
        routes = {
            (): (
                'index', 'sale_list', 'sale_create', 'inventory_list', 'inventory_create',
                'inventory_in', 'inventory_out', 'inventory_adjust', 'inventory_transaction_list',
                'inventory_check_list', 'inventory_check_create', 'member_list', 'member_create',
                'member_level_list', 'member_level_create', 'member_import', 'member_export',
                'member_add_ajax', 'member_purchases', 'birthday_members_report',
                'system_settings', 'system_maintenance', 'user_list', 'user_create', 'backup_list',
                'log_list', 'reports_index', 'report_index', 'product_list', 'product_create',
                'product_import', 'product_export',
                'category_list', 'category_create', 'barcode_lookup', 'barcode_scan',
                'product_search_api', 'barcode_product_create', 'sales_trend_report', 'top_products_report',
                'inventory_turnover_report', 'profit_report', 'member_analysis_report',
                'recharge_report', 'operation_log_report', 'clear_logs', 'manual_backup', 'create_backup',
            ),
            (1,): (
                'sale_detail', 'sale_item_create', 'sale_complete', 'sale_cancel', 'sale_return',
                'inventory_check_start', 'inventory_check_complete', 'inventory_check_cancel',
                'inventory_check_detail', 'inventory_check_approve', 'member_detail',
                'member_edit', 'member_delete', 'member_recharge', 'member_recharge_records',
                'member_points_adjust', 'member_balance_adjust', 'member_level_edit',
                'member_level_delete', 'user_detail', 'user_update', 'user_delete',
                'category_edit', 'category_delete', 'product_detail', 'product_edit', 'product_delete',
            ),
            (1, 1): ('sale_item_delete', 'inventory_check_item_update'),
            ('audit.log',): ('view_log_file', 'download_log_file', 'delete_log_file'),
            ('snapshot',): ('restore_backup', 'download_backup', 'delete_backup'),
            (self.product.barcode,): ('product_by_barcode', 'product_search_by_barcode'),
            (self.member.phone,): ('member_search_by_phone',),
        }
        named_routes = {
            route.name for route in get_resolver().url_patterns if isinstance(route, URLPattern) and route.name
        }
        self.assertSetEqual({name for names in routes.values() for name in names},
                            named_routes - {'login', 'logout'})
        for args, names in routes.items():
            for name in names:
                with self.subTest(name=name):
                    url = reverse(name, args=args)
                    self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}",
                                         fetch_redirect_response=False)

    def test_login_page_rotates_csrf_and_logout_ends_session(self):
        client = Client(enforce_csrf_checks=True)
        login = reverse('login')
        page = client.get(login)
        self.assertEqual(page.status_code, 200)
        original = client.cookies['csrftoken'].value
        self.assertRedirects(client.post(login, {
            'username': self.clerk.username, 'password': 'retail-tests', 'csrfmiddlewaretoken': original,
        }), reverse('index'))
        self.assertNotEqual(client.cookies['csrftoken'].value, original)
        self.assertTrue(client.cookies['sessionid']['httponly'])
        response = client.post(reverse('logout'), {'csrfmiddlewaretoken': client.cookies['csrftoken'].value})
        self.assertRedirects(response, login)
        self.assertRedirects(client.get(reverse('index')), f'{login}?next=/')

    def test_deactivated_account_loses_access_on_next_request(self):
        self.clerk.is_active = False
        self.clerk.save(update_fields=['is_active'])
        url = reverse('sale_list')
        self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")
        self.assertFalse(self.client.login(username=self.clerk.username, password='retail-tests'))

    def test_business_permissions_do_not_grant_system_administration(self):
        for name in ('system_settings', 'system_maintenance', 'log_list', 'backup_list'):
            with self.subTest(name=name):
                self.assertRedirects(self.client.get(reverse(name)), reverse('index'))
        for name in ('user_list', 'user_create', 'user_detail', 'user_update', 'user_delete'):
            with self.subTest(name=name):
                args = [] if name in ('user_list', 'user_create') else [self.clerk.pk]
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 403)

    def test_csrf_protected_checkout_stock_and_member_writes(self):
        client = Client(enforce_csrf_checks=True)
        self.assertTrue(client.login(username=self.clerk.username, password='retail-tests'))
        checkout = reverse('sale_create')
        self.assertEqual(client.get(checkout).status_code, 200)
        token = client.cookies['csrftoken'].value
        actions = (
            (reverse('inventory_in'), {'product': self.product.pk, 'quantity': 3}),
            (reverse('member_recharge', args=[self.member.pk]), {'amount': '5', 'actual_amount': '5'}),
            (checkout, {'products[0][id]': self.product.pk, 'products[0][quantity]': 2,
                        'products[0][price]': 10, 'payment_method': 'balance', 'member': self.member.pk}),
        )
        for url, payload in actions:
            with self.subTest(url=url):
                self.assertEqual(client.post(url, payload).status_code, 403)
        self.assertStock(10)
        self.assertAccount()
        for model in (Sale, InventoryTransaction, RechargeRecord, MemberTransaction):
            self.assertFalse(model.objects.exists())
        for url, payload in actions:
            with self.subTest(url=url):
                self.assertEqual(client.post(url, payload, HTTP_X_CSRFTOKEN=token).status_code, 302)
        self.assertStock(11)
        self.assertAccount(balance=37, points=18, spent=18, purchases=1)
        self.assertEqual(Sale.objects.get().status, 'COMPLETED')
