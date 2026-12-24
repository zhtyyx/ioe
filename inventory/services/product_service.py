"""Product catalog search and CSV exchange."""
import csv
import io

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q

from inventory.forms.product_forms import ProductForm
from inventory.models import Category, Inventory, Product


CATALOG_COLUMNS = (
    'barcode', 'name', 'category', 'retail_price', 'cost_price',
    'color', 'size', 'specification', 'manufacturer', 'description', 'is_active',
)


def import_products_from_csv(csv_file):
    """Create products row by row without modifying existing stock or prices."""
    try:
        rows = csv.DictReader(io.StringIO(csv_file.read().decode('utf-8-sig'), newline=''), strict=True)
        missing = [field for field in CATALOG_COLUMNS[:5] if field not in (rows.fieldnames or [])]
        if missing:
            raise ValidationError('CSV 缺少必填列：' + ', '.join(missing))
        rows = list(rows)
    except (UnicodeDecodeError, csv.Error):
        raise ValidationError('请上传格式正确的 UTF-8 CSV 文件。') from None
    if not rows:
        raise ValidationError('文件中没有商品数据。')

    result = {'success': 0, 'skipped': 0, 'failed_rows': []}
    for number, row in enumerate(rows, start=2):
        data = {key: (row.get(key) or '').strip() for key in CATALOG_COLUMNS}
        try:
            if None in row or not all(data[key] for key in CATALOG_COLUMNS[:5]):
                raise ValidationError('请检查列数并填写全部必填项。')
            if Product.objects.filter(barcode=data['barcode']).exists():
                result['skipped'] += 1
                continue
            if data['is_active'] not in ('', '0', '1'):
                raise ValidationError('is_active 只支持 0 或 1。')
            with transaction.atomic():
                name = Category._meta.get_field('name').clean(data['category'], None)
                category, _ = Category.objects.get_or_create(name=name)
                form = ProductForm({
                    **data, 'category': category.pk, 'price': data['retail_price'],
                    'cost': data['cost_price'], 'is_active': data['is_active'] != '0',
                })
                if not form.is_valid():
                    raise ValidationError(' '.join(
                        f'{form.fields[field].label}：{error}' if field in form.fields else str(error)
                        for field, errors in form.errors.items() for error in errors
                    ))
                product = form.save()
                Inventory.objects.create(product=product)
            result['success'] += 1
        except ValidationError as exc:
            result['failed_rows'].append((number, ' '.join(exc.messages)))
        except IntegrityError:
            result['failed_rows'].append((number, '商品数据冲突，请检查条码。'))
    return result


def export_products_csv(products, response):
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow(CATALOG_COLUMNS)
    for product in products.iterator():
        values = [
            product.barcode, product.name, product.category.name, product.price, product.cost,
            product.color, product.size, product.specification, product.manufacturer,
            product.description, int(product.is_active),
        ]
        # Spreadsheet applications must treat user-entered strings as text.
        writer.writerow(
            '\t' + value if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@'))
            else value for value in values
        )


def search_products(query, category_id=None, active_only=True):
    """搜索商品"""
    products = Product.objects.select_related('category').all()
    
    if query:
        products = products.filter(
            Q(name__icontains=query) | 
            Q(barcode__icontains=query) |
            Q(specification__icontains=query)
        )
    
    if category_id:
        products = products.filter(category_id=category_id)
    
    if active_only:
        products = products.filter(is_active=True)
    
    return products.order_by('name')


def get_product_with_inventory(product_id):
    """获取商品及其库存信息"""
    try:
        product = Product.objects.get(id=product_id)
        inventory = Inventory.objects.get(product=product)
        return {
            'product': product,
            'inventory': inventory
        }
    except (Product.DoesNotExist, Inventory.DoesNotExist):
        return None 