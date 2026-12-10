# Membership application API — S4-SITE-029

入会申请提交接口的独立可运行实现：短信验证码、PDF 附件预上传、图形验证码凭证校验、30 天重复申请拦截与事务性事件 outbox。

## 交付接口

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/api/site/membership/sms-code` | 发送 6 位短信验证码（5 分钟有效；同手机号 60 秒 1 次、每日 5 次，超限 429 + `retry_after`） |
| POST | `/api/site/membership/attachments` | 预上传 PDF（≤10 MiB，校验 `%PDF-` 魔数与 `%%EOF`；私有桶；返回一次性 `attachment_token`，24 h 未关联可清理） |
| POST | `/api/site/membership/applications` | 提交申请；30 天内同 `dedupe_key` 或同手机号重复时返回 200 `status=duplicate` 与统一提示，不泄漏原申请内容；成功返回 `application_no` 并写入 `membership_application.submitted` 事件 |

所有站内接口用 `X-Site-Id: <uuid>` 指定官网站点；应用按 `site_id` 隔离数据，行级安全策略见迁移。

## 环境要求

- Python 3.11+
- PostgreSQL 16（本机或容器均可）
- 无其他外部服务：短信网关、对象存储、图形验证码均为可替换端口，默认内置 mock/stub 实现（见 `app/services/ports.py`）

## 安装

```bash
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

`requirements.txt` 与 `pyproject.toml` 的依赖一致；`python-multipart` 是 FastAPI 解析 `multipart/form-data` 的必需运行时依赖（附件上传接口）。

## 配置（全部来自环境变量）

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `DATABASE_URL` | 是 | — | `postgresql+psycopg://localhost:5432/membership` |
| `DB_SCHEMA` | 是 | — | 业务表所在 schema，应用与迁移共用；不会写 `public` |
| `SMS_CODE_TTL` | 否 | `5m` | 验证码有效期 |
| `SMS_RESEND_INTERVAL` | 否 | `60s` | 同手机号重发冷却 |
| `SMS_DAILY_LIMIT` | 否 | `5` | 每手机号每日上限 |
| `ATTACHMENT_MAX_BYTES` | 否 | `10485760` | PDF 大小上限 |
| `ATTACHMENT_TOKEN_TTL` | 否 | `24h` | 附件 token 有效期 |
| `APPLICATION_DEDUPE_WINDOW` | 否 | `30d` | 重复申请窗口 |
| `CAPTCHA_TTL` | 否 | `10m` | 图形验证码 ticket 有效期 |

时长写法：`90s`、`5m`、`24h`、`30d`；纯数字按秒。

## 建表与启动

```bash
# 1) 建 schema（也可用任意方式创建，名字与 DB_SCHEMA 一致即可）
psql "postgresql://postgres@127.0.0.1:5432/postgres" -c "CREATE SCHEMA IF NOT EXISTS membership_apply"

# 2) 迁移与应用
export DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/postgres
export DB_SCHEMA=membership_apply
alembic upgrade head
uvicorn app.main:factory_from_env --factory --port 8000
```

健康检查：`GET /healthz` 返回 `{"db_schema": "...", "app_version": "1.0.0"}`。

## 测试

```bash
export TEST_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/postgres
python -m pytest -q
```

- 无需其它参数；套件每次运行自建 `<TEST_DB_SCHEMA>_<随机后缀>` schema（默认 `mn_app3081_t`），跑完 DROP，不污染既有数据。
- 每个用例前 TRUNCATE 业务表，用例之间无状态残留；同一 schema 内重复运行结果一致。
- 预期：`52 passed`，退出码 0。真实日志见 `evidence/pytest-venv.log`（全新 venv，`pip install -r requirements.txt` 后直接运行）。

## 关键行为与边界

- **短信**：6 位数字、5 分钟 TTL、单次消费；60 秒内重发 → 429 `error.code=resend_interval`，`Retry-After` 与 `retry_after` 一致且不超过 60；每日第 6 次 → 429 `daily_limit`。发送失败回滚，不消耗冷却额度。
- **附件**：仅接受 `.pdf` + `application/pdf`；扩展名伪装或魔数不符 → 415 `not_a_pdf`，截断 → 415 `pdf_truncated`，超过 10 MiB → 413 `attachment_too_large`。对象键按 `sites/{site_id}/...` 隔离，token 只存 SHA-256。
- **重复申请**：`dedupe_key`（缺省由手机号+企业名派生）或同手机号在 30 天内命中 → 200，body 仅 `{"status":"duplicate","message":"已收到您的申请，招商顾问会尽快联系"}`；不返回申请号、ID、时间或原表单字段，也不重复发事件。
- **并发**：提交路径对 `(site_id, phone)` 与 `(site_id, dedupe_key)` 各取事务级 advisory lock，再做二次查重与插入，避免并发双写。
- **编号**：`MBM-YYYYMMDD-NNNNNN`，按站点每日从 1 递增；唯一键为 `(site_id, application_no)`。
- **事件**：`domain_events` 事务性 outbox，`dedupe_key=membership_application.submitted:<app_id>` 全局唯一；payload 不含手机号。

## 目录

```text
app/                 FastAPI 应用、SQLAlchemy 模型、服务层（sms/attachments/applications/events/ports）
migrations/          Alembic 初始迁移（含索引、唯一约束与 RLS 策略）
tests/               52 个用例：接口契约、边界值、隐私与租户隔离、事件幂等
docs/openapi.json   导出的 OpenAPI 3.1 契约（scripts/export_openapi.py 生成）
evidence/            全新 venv 安装与测试日志、匿名可访问复核记录
```

## 已声明的 mock 与替换点

| 端口 | 默认实现 | 生产替换 |
| --- | --- | --- |
| `SmsSender` | `MockSmsSender`（进程内，测试可读 last code） | 实际短信网关 |
| `CaptchaVerifier` | `StubCaptchaVerifier`（ticket 后 4 位） | 图形验证码服务 |
| `ObjectStorage` | `InMemoryPrivateObjectStorage`（内存私有桶） | 对象存储私有 bucket |

替换只发生在 `app/services/ports.py` 的协议实现与 `build_services()` 装配处，业务层不感知。

## 安全说明

仓库不含任何真实密钥、令牌或个人数据；测试手机号由随机 UUID 生成，企业/联系人均为样例。
