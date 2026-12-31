import csv
from decimal import Decimal
from io import StringIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from inventory.models import Category, Inventory, Product
from .retail import RetailCase


class CatalogExchangeTests(RetailCase):
    permissions = ('add_product', 'view_product', 'change_product', 'view_inventory')

    def upload(self, data):
        return self.client.post(reverse('product_import'), {
            'csv_file': SimpleUploadedFile('catalog.csv', data, content_type='text/csv'),
        })

    def test_import_duplicate_and_invalid_rows_do_not_affect_valid_products(self):
        response = self.upload((
            'barcode,name,category,retail_price,cost_price,color,size\n'
            f'{self.product.barcode},重复,茶叶,80,60,,\n'
            '00123,礼盒,花茶,12.30,4.50,竹青,特大\n'
            '12345,无效,不应保留,NaN,4,,\n'
            '45678,精度错误,不应保留,19.121,2,,\n'
            '45679,价格错误,不应保留,12,-2,,\n'
            '23456,茶杯,配件,18,8,红色,M\n'
        ).encode('utf-8-sig'))
        self.assertContains(response, '导入 2 个商品，跳过重复条码 1 个，失败 3 个')
        self.assertContains(response, '第 4 行')
        self.assertContains(response, '成本价不能为负数')
        self.assertFalse(Category.objects.filter(name='不应保留').exists())
        product = Product.objects.get(barcode='00123')
        self.assertEqual((product.price, product.cost), (Decimal('12.30'), Decimal('4.50')))
        self.assertEqual((product.color, product.size, product.inventory.quantity), ('竹青', '特大', 0))
        self.assertEqual(Product.objects.get(barcode='23456').color, 'red')
        self.product.refresh_from_db()
        self.assertEqual(self.product.price, 10)
        self.assertStock(10)

    def test_export_uses_current_filters_and_round_trips_without_moving_stock(self):
        self.product.description = '首行,"茶"\n礼盒装'
        self.product.save()
        Product.objects.create(name='红茶旧款', barcode='old', category=self.category, price=1, cost=1, is_active=False)
        Product.objects.create(name='绿茶', barcode='green', category=self.category, price=1, cost=1)
        response = self.client.get(reverse('product_export'), {'search': '红茶', 'category': self.category.pk})
        rows = list(csv.DictReader(StringIO(response.content.decode('utf-8-sig'))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['description'], self.product.description)
        self.assertEqual(rows[0]['barcode'], self.product.barcode)
        self.assertRedirects(self.upload(response.content), reverse('product_list'))
        self.assertEqual(Product.objects.count(), 3)
        self.assertStock(10)

    def test_custom_variants_are_reusable_on_forms_and_filter_inventory(self):
        data = {'name': '茶具', 'price': '5.00', 'cost': '2.00', 'barcode': 'A-001',
                'category': self.category.pk, 'color': '雾青', 'size': '套装', 'is_active': 'on'}
        self.assertRedirects(self.client.post(reverse('product_create'), data), reverse('product_list'))
        product = Product.objects.get(barcode='A-001')
        self.assertContains(self.client.get(reverse('product_create')), 'value="雾青"')
        self.assertContains(self.client.get(reverse('product_edit', args=[product.pk])), 'value="套装"')
        filtered = self.client.get(reverse('inventory_list'), {'color': '雾青', 'size': '套装'})
        self.assertEqual(list(filtered.context['inventory_items']), [product.inventory])
        self.assertContains(filtered, 'value="雾青" selected')
        self.assertEqual(self.product.get_color_display(), '红色')

    def test_export_and_import_preserve_inactive_product_and_leading_zeros(self):
        product = Product.objects.create(
            name='停用礼盒', barcode='00120', category=self.category, price=10, cost=4,
            color='青色', size='大盒', is_active=False,
        )
        data = self.client.get(reverse('product_export'), {'status': 'inactive'}).content
        product.delete()
        self.assertRedirects(self.upload(data), reverse('product_list'))
        restored = Product.objects.get(barcode='00120')
        self.assertFalse(restored.is_active)
        self.assertEqual((restored.color, restored.size, restored.inventory.quantity), ('青色', '大盒', 0))

    def test_missing_header_or_invalid_encoding_does_not_write(self):
        for data in (b'name,category\nTea,Leaves', b'\xff\xfe'):
            with self.subTest(data=data):
                self.assertIn('csv_file', self.upload(data).context['form'].errors)
        self.assertEqual(Inventory.objects.count(), 1)
        self.assertEqual(Product.objects.count(), 1)
