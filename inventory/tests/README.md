# 单店版业务与权限回归

在项目根目录安装 requirements.txt 中的依赖后运行。[Django tests](../../.github/workflows/ci.yml) 在每次推送和向 main 提交 PR 时，使用 Python 3.12 运行完整测试集。镜像发布工作流还会用相同配置在容器内复跑。

```sh
python manage.py test --settings=inventory.test_settings --noinput
```

测试配置为每次运行创建独立的文件型 SQLite 数据库，并隔离上传、备份、临时文件和日志。并发用例使用不同的数据库连接，需要文件型数据库。测试通过 Django 测试客户端提交请求，不需要启动开发服务器或配置外部条码服务。

## 重点用例

| 模块 | 主要断言 |
| --- | --- |
| test_access_contracts | 每条具名业务路由的登录回跳、登录后 CSRF 令牌轮换、退出与账号停用、四个预设角色的权限、盘点与审核分工、系统管理权限和三类写入的 CSRF 检查 |
| test_checkout | 条码和名称查询、充值后余额结清、整单失败回滚、多商品改价、会员折扣、混合支付、重复结算、取消退库和消费记录筛选 |
| test_stock_workflows | 出入库、设定和增减库存、预警、按本地日期查流水、分类盘点、未盘完、取消、仅审核与审核调账 |
| test_members | 会员建档、编辑与停用、快捷注册、等级、积分变动、充值实收与入账、余额调整、CSV 逐行导入和导出 |
| test_retail_concurrency | 两台收银同时购买最后一件商品、两个连接并发变更同一会员余额 |

只运行这五个模块可用以下命令。全量命令还会运行原有的状态机、回滚、报表、备份恢复等回归。

```sh
python manage.py test --settings=inventory.test_settings \
  inventory.tests.test_access_contracts inventory.tests.test_checkout \
  inventory.tests.test_stock_workflows inventory.tests.test_members \
  inventory.tests.test_retail_concurrency
```

收银台和草稿结算以明细金额为准，整单应用会员折扣，实付四舍五入到分，积分取实付的整数部分。任一商品行无效或缺货时，收银台整单回滚。草稿加购时先扣库存，结算时不再扣减。会员 CSV 导入按行提交，重复手机号跳过，错误行不影响后续有效行。

## 权限和部署配置

登录检查覆盖项目根 URL 配置直接声明的具名业务路由。登录与退出单独测试。Django 自带的 admin 和 i18n 子路由不计入业务路由。登录检查只验证匿名请求的处理方式，各角色的访问范围以单独的权限用例为准。测试仅在测试库调用 setup_permissions()，不会给已有部署分配角色。

使用实际部署的环境配置运行 Django 自带的安全检查。命令只检查 Django 能读取的配置，外部反向代理的 TLS 和响应头需要单独核对。

```sh
python manage.py check --deploy --tag security
```

| 告警 | 部署时核对 |
| --- | --- |
| security.W018、security.W009 | 使用 DEBUG=False 和独立的随机 SECRET_KEY。生产 Compose 要求传入密钥，密钥质量取决于实际配置。 |
| security.W008、security.W004 | 确认公网入口统一重定向到 HTTPS。全站支持 HTTPS 后再配置 HSTS，核对代理或 Django 实际返回的响应头。 |
| security.W012、security.W016 | HTTPS 部署核对会话和 CSRF Cookie 的 Secure 属性。仓库也支持本地 HTTP，启用前确认浏览器能通过 HTTPS 访问。 |

## Playwright

GitHub Actions 在独立的 Linux 任务中运行浏览器回归。每个用例都启动真实的 Django 测试服务，使用临时 SQLite 数据库和独立的无头浏览器会话。测试在建库后初始化店长角色和测试账户，登录及业务操作全部通过页面完成。Playwright 只作为测试依赖安装。

在隔离的 Linux 测试环境中复跑两条流程可使用以下命令。

```sh
python -m pip install -r requirements.txt -r e2e/requirements.txt
python -m playwright install --with-deps --only-shell chromium
python manage.py test e2e.retail --settings=inventory.test_settings --noinput --verbosity=2
```

- 收银退货用例从登录开始，创建分类和商品，在库存列表点击入库、出库和调整。库存从 0 变成 12、11、10。扫码两次结账后核对剩余 8 件，再从原单整单退货，核对库存恢复到 10 件，流水分别显示出库和退回 2 件。
- 商品 CSV 用例下载模板，上传带自定义颜色、尺码和前导零条码的商品，检查列表，然后下载导出文件并核对内容。

升级已有数据库时先执行 `python manage.py migrate`。退货沿用 `inventory.void_sale` 权限，导入和导出分别使用 `inventory.add_product` 和 `inventory.view_product`。迁移不会批量重设已有账号或用户组。退货按原单冲回销售统计，原单明细、退货操作员、时间和原因保留在销售记录中。
