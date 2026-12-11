# 招商 AI 字段级脱敏与占位回填（S5-SAI-002 / #2522）

模型调用**之前**把招商场景中的个人信息替换成占位符，模型返回**之后**再回填为原文：
字段层（姓名 / 手机号 / 固定电话 / 邮箱 / 微信号 / 身份证号 / 银行账号 / 详细地址 / 企业名）
与正文层（正则 + 按 org 从 CRM 加载的人名词典）两层规则，一律先于 S5-GW 模型网关自带的通用脱敏执行。
同一原值在同一 `task_id` 内始终复用同一占位符；映射表只留在服务端（Redis 形态，键含 `task_id`，TTL 24 小时），
既不写日志也不进模型请求；脱敏后的载荷带 `redacted=true` 标记。

只用虚构数据，交付物中不含任何真实个人信息、企业信息或客户名称。

---

## 1. 交付物

| 交付物 | 位置 | 说明 |
| --- | --- | --- |
| 脱敏模块 | `app/modules/sai/redaction.py` | `redact(payload, task_type)` / `restore(output, task_id)` |
| 脱敏规则配置文件 | `app/modules/sai/redaction_rules.toml` | 字段层、正文层、企业名白名单、TTL、占位符格式 |
| 规则加载与校验 | `app/modules/sai/rules.py` | TOML → `RuleSet`；正则/种类/占位符格式错误在启动时即失败 |
| 映射表（服务端） | `app/modules/sai/store.py`、`app/modules/sai/store_redis.py` | 内存版（测试/单进程）与 Redis 版（生产）同一接口 |
| CRM 人名词典接口桩 | `app/modules/sai/crm.py` | `names_for_org(org_id)`，S2-CRM 未上线前的 mock |
| 单元测试 | `tests/`（62 项） | 含 30 条虚构样例 `tests/data/fictional_samples.json` |
| 验收演示 | `scripts/demo.py` | 不改任何代码、不装 pytest 也能跑出 AC1~AC3 的证据 |
| 质量门 | `scripts/test.sh`、`.github/workflows/ci.yml` | ruff + mypy + pytest；CI 在干净 Ubuntu 上跑 Python 3.11 / 3.12 |
| 实测输出 | `docs/test-results.txt` | 本地真实执行的命令与结果（已去掉绝对路径） |

## 2. 调用位置：必须在网关通用脱敏之前

```python
from app.modules.sai.redaction import redact, restore

task_type = "visit_minutes"           # lead_enrich / lead_dedup / quote_draft / proposal_draft ...
payload = {"task_id": task_id, **business_payload}

safe = redact(payload, task_type)      # ① 本单：字段层 + 正文层
assert safe["redacted"] is True
answer = gateway.chat(task_type=task_type, payload=safe)   # ② S5-GW 自带通用脱敏（第二层）
restored = restore(answer.text, task_id)                   # ③ 回填
if restored.error_code == "UNKNOWN_PLACEHOLDER":           # ④ 未知占位符 → 记 error_code
    enqueue_ai_review(task_id, restored.unknown_placeholders)
```

* 映射表不在 `safe` 里：请求体只有占位符和 `redacted` 标记，测试 `test_mapping_stays_server_side_and_payload_carries_only_the_flag` 断言这一点。
* `restore()` 返回 `str` 子类 `RestoredText`：可直接与原文比较，也带 `.error_code`、`.unknown_placeholders`、`.output`。
* 回填时输出里出现本任务从未发放的占位符，**原文保留不动**并返回 `error_code="UNKNOWN_PLACEHOLDER"`（不吞掉模型输出，交 AI 复核队列处理）。

## 3. 运行与测试

```sh
python3 -m pip install -r requirements.txt

sh scripts/test.sh          # ruff 0 + mypy 0 + pytest（无外部服务，62 passed）
python3 -m pytest -v        # 逐条用例
python3 scripts/demo.py     # AC1~AC4 的端到端演示（仅标准库，不需要 pytest）
```

运行期只用 Python 3.11+ 标准库（`re`、`logging`、`tomllib`）；`redis` 仅在设置 `REDIS_URL` 时才需要（见 §8）。
`scripts/test.sh` 与 `scripts/demo.py` 会先检查解释器版本：低于 3.11 直接给出 "Python 3.11+ is required" 而不是 `ModuleNotFoundError`。

## 4. 规则表

规则全部在 `app/modules/sai/redaction_rules.toml`。字段名先归一化（小写、去掉 `_ - 空格` 与数字），再做“精确匹配 → 后缀匹配（长后缀优先）”。

### 4.1 字段层

| 种类 | 占位符 | 精确匹配字段名（归一化后） | 后缀匹配（用于 `mobile_2`、`contactPhone` 这类动态键） |
| --- | --- | --- | --- |
| 联系人姓名 | `[PERSON_n]` | name, contact, contact_name, customer_name, signer, signer_name, receiver, legal_person, employee_name, 姓名, 联系人, 联系人姓名, 客户姓名, 负责人, 签约人, 法定代表人 | contactname, customername, signername, legalperson, 姓名 |
| 手机号 | `[PHONE_n]` | mobile, mobile_phone, phone, phone_number, cell_phone, contact_phone, contact_mobile, 手机, 手机号, 手机号码 | mobilephone, contactphone, contactmobile, phonenumber, mobile, phone, 手机 |
| 固定电话 | `[TEL_n]` | tel, telephone, landline, office_tel, office_phone, 固定电话, 座机, 座机号 | telephone, landline, 办公电话, 电话 |
| 邮箱 | `[EMAIL_n]` | email, email_address, mail, 邮箱, 电子邮箱, 邮件地址 | emailaddress, email, 邮箱 |
| 微信号 | `[WECHAT_n]` | wechat, wechat_id, weixin, weixin_id, wx, 微信, 微信号 | wechatid, wechat, weixin, 微信 |
| 身份证号 | `[ID_n]` | id_card, id_number, id_no, identity_card, identity_number, 身份证, 身份证号, 身份证号码, 证件号 | identitycard, idcard, identitynumber, 身份证 |
| 银行账号 | `[BANK_n]` | bank_account, bank_card, bank_card_no, account_no, account_number, card_no, 银行账号, 银行卡号, 收款账号 | bankaccount, bankcardno, bankcard, accountnumber, accountno, cardno, 银行卡号, 银行账号 |
| 详细地址 | `[ADDR_n]` | address, addr, detail_address, detailed_address, home_address, office_address, mailing_address, 地址, 详细地址, 联系地址, 办公地址, 通讯地址 | detailedaddress, detailaddress, mailingaddress, officeaddress, homeaddress, address, 地址 |
| 企业名 | `[ORG_n]` | company_name, company, org_name, organization, organization_name, enterprise_name, corporate_name, 公司, 公司名称, 企业, 企业名称, 单位名称 | companyname, organizationname, enterprisename, corporatename, orgname, 公司名称, 企业名称, 单位名称 |

字段命中即整值替换（不看内容），所以 `id_card` 里放什么都不会漏。数字类型的手机号/身份证（JSON number）同样会替换。
未被任何字段规则命中的字符串（`scan_unknown_fields = true`）也会过一遍正文层，未知键名不会成为漏点。

### 4.2 正文层（转写稿、备注等自由文本）

按 `pattern_order` 顺序替换：

| 顺序 | 种类 | 规则要点 | 例（脱敏前 → 后） |
| --- | --- | --- | --- |
| 1 | `ID` | 18 位身份证（含出生日期段校验、校验位可为 X） | `110101199001010001` → `[ID_1]` |
| 2 | `BANK` | 16~19 位连续数字（放在 ID 之后，避免 18 位身份证被当卡号） | `6222021234567890123` → `[BANK_1]` |
| 3 | `PHONE` | 大陆手机号，允许 `+86` 前缀与空格/连字符分组；整段替换，回填才逐字一致 | `+86 138 1234 5678` → `[PHONE_1]` |
| 4 | `TEL` | 固定电话，可带分机 | `010-88886666-123` → `[TEL_1]` |
| 5 | `EMAIL` | 邮箱 | `a@example-fictional.test` → `[EMAIL_1]` |
| 6 | `WECHAT` | 只替换微信号本身，保留「微信:」标签（模型仍看得懂语义） | `微信: zhangwei88` → `微信: [WECHAT_1]` |
| 7 | `ADDR` | `…市…区…路 9 号 3 栋 502 室` 这类详细地址 | `虚构市示例区演示路 9 号 3 栋 502 室` → `[ADDR_1]` |

替换完正则后，人名与（非白名单任务的）企业名按词典再扫一遍：词典项按长度从长到短一次性替换，`欧阳娜娜` 不会被 `欧阳娜` 截断。

### 4.3 企业名策略

```toml
[org]
allowed_task_types = ["lead_enrich", "lead_dedup"]   # 工商登记名称=公开信息，保留
```

* `lead_enrich` / `lead_dedup`：`company_name` 字段与正文中的企业名保留。
* `visit_minutes` / `quote_draft` / `proposal_draft` 及其他任务：字段与正文中的企业名都换成 `[ORG_n]`。
* 企业名候选来自载荷里的企业名字段（含嵌套），另可用 `redact(..., org_names=[...])` 显式补充。

### 4.4 占位符与映射

* 占位符格式 `[{kind}_{n}]`，`n` 是**按 task 与 kind 独立**的单调序号，任务存活期间不复用号码；
  即使个别条目先到期，也不会把 `[PHONE_1]` 再发给另一个原值（`test_placeholder_numbers_are_not_reused_after_an_entry_expires`）。
* 同一原值出现在不同字段/不同种类（如 `mobile` 与 `tel` 都是同一串）时复用**同一个**占位符。
* 映射键含 `task_id`，TTL 24 小时；`restore` 只认本任务的占位符，任务之间互不可见。
* 同一载荷重复脱敏保持幂等（网关重试不会把 `[PERSON_1]` 再包一层）。
* 回填是**单遍** `re.sub`：先去占位符正则整体扫描、再按映射替换，替换出来的文本不会被二次扫描。因此相邻 token（`[PHONE_1][PHONE_2]`）、多位数序号（`[PHONE_1]` 与 `[PHONE_10]`）、以及原值本身含占位符字面量都不会串号或套娃（`test_restore_handles_adjacent_tokens`、`test_restore_does_not_rescan_the_text_it_just_inserted`）。

## 5. 新增规则的方法（不改代码）

**① 新增一个字段**（例如 `passport_no`）：

```toml
[field_kinds]
"passport_no" = "PASSPORT"
```

**② 动态键名用后缀**（例如 `receiverPhone2`）：

```toml
[field_suffixes]
"receiverphone" = "PHONE"
```

**③ 新增一条正文正则**（例如工号）：

```toml
[patterns.EMPLOYEE_NO]
regex = '''EMP-\d{5}'''
```

需要控制替换范围时加命名分组，只替换该分组：

```toml
[patterns.WECHAT]
regex = '''(?i)(?:微信号?|wechat)\s*[:：=]?\s*(?P<v>[A-Za-z][-_A-Za-z0-9]{5,19})'''
group = "v"
```

新增正则要写进 `pattern_order`（不写则追加在最后）。

**④ 把明确不含个人信息的业务键加入豁免**（整值保留，字段层与正文层都跳过）：

```toml
[exempt_fields]
fields = ["order_no"]     # 只放确证过的键名；命中后该字段原样保留
```
`tests/test_rules_config.py::test_a_new_rule_works_from_the_config_file_alone`
用一份最小 TOML 证明：只改配置就能让 `EMP-00001` 变成 `[EMPLOYEE_NO_1]` 并正常回填。

`load_rules(path)` 会校验：正则能否编译、命名分组是否存在、种类名是否形如 `[A-Z][A-Z0-9_]*`、TTL 是否为正、占位符格式是否含 `{kind}`/`{n}`；
配置写错在启动时抛 `RuleConfigError`，不会静默漏字段。

## 6. 验收标准 → 测试对照

| AC | 内容 | 测试 | 断言摘要 |
| --- | --- | --- | --- |
| 1 | 30 条虚构样例脱敏后，扫描模型请求体，手机/邮箱/身份证命中 0 | `test_redaction.py::test_ac1_thirty_fictional_samples_have_zero_sensitive_hits_in_the_request` | 30 条样例逐条构造 S5-GW 请求体（`messages[].content` 里是脱敏 JSON），用测试内独立写的正则扫描 phone / email / id_card / bank，命中数 0；姓名、地址、企业名、开户行等原值均不出现；同时断言占位符存在（是遮蔽而非丢弃）、`redacted=True`、载荷里没有映射字典 |
| 2 | 同一手机号一个任务出现 3 次，同一占位符，回填逐字一致 | `test_ac2_same_phone_three_times_uses_one_placeholder_and_restores_verbatim` | 备注里 3 次 + `mobile` 字段共 4 处都是 `[PHONE_1]`；`restore(note) == note`；整载荷逐字段回填后与原始 payload 完全相等 |
| 3 | `visit_minutes` 企业名 → `[ORG_n]`；`lead_enrich` 保留（各一个用例） | `test_ac3_visit_minutes_replaces_the_company_name`、`test_ac3_lead_enrich_keeps_the_company_name_but_still_masks_people` | visit：字段与正文都是 `[ORG_1]`；enrich：企业名原文保留，而同一条备注里的姓名、手机号仍被替换 |
| 4 | 日志捕获：跑完全部用例后日志中没有原始敏感值 | `test_ac4_no_original_sensitive_value_appears_in_the_application_log`（conftest 把该用例排到最后） | 会话级 handler 以 DEBUG 记录全部日志；每个用例用 `register_sensitive()` 登记自己用到的原值（含 30 条样例的姓名/手机/邮箱/身份证/地址/卡号/微信/固话，共 100+ 个）；用例最后扫描整个日志缓冲，命中即失败；同时断言「未知占位符」告警确实被捕获（证明捕获有效） |

附加回归：字段别名与未知键名、数字手机号、嵌套 list/dict、`+86` 分组号码、带分机固话、微信标签保留、地址含楼栋室号、
`[PHONE_1]` 与 `[PHONE_10]` 回填不串号、未知占位符保留原文并给 error_code、24h 过期、序号不复用、任务隔离、幂等、输入不被修改。

## 7. 实测结果

见 `docs/test-results.txt`（本地 Python 3.12.16 真实输出）。摘要：

```
ruff check --force-exclude app tests scripts   → All checks passed!
mypy app tests                                  → Success: no issues found in 14 source files
pytest -v                                       → 62 passed
scripts/demo.py                                 → samples=30 phone_hits=0 email_hits=0 id_card_hits=0 bank_hits=0
                                                  tokens=['[PHONE_1]'] restored_verbatim=True
                                                  visit_minutes=[ORG_1] / lead_enrich=星海创意科技
                                                  records=1 leaks=0（AC4 日志捕获）
                                                  ALL DEMO CHECKS PASSED
```

CI（`.github/workflows/ci.yml`）在 `ubuntu-latest` 上用 Python 3.11 与 3.12 各跑一遍：ruff → mypy → pytest -v → demo → compileall，
全部 `success`。本单不含数据库改动，故 CI 不需要 PostgreSQL 服务。

## 8. 对接点与接口桩

| 对接方 | 现状 | 说明 |
| --- | --- | --- |
| S2-CRM（联系人） | 接口桩 `app/modules/sai/crm.py` | `ContactDirectory.names_for_org(org_id)`；`StubContactDirectory.from_records([{"org_id","name"}])` 供测试与联调。接真 CRM 时实现同一方法即可，脱敏逻辑不变。`redact(payload, task_type, directory=..., )` 自动用 `payload["org_id"]` 取该 org 的词典 |
| S5-GW（模型网关） | 调用约定 | 本模块先执行，网关的通用脱敏在后；网关收到 `redacted=true`，不得把映射表写进 prompt/日志 |
| Redis（映射表） | `app/modules/sai/store_redis.py` | 设置 `REDACTION_REDIS_URL` 或 `REDIS_URL` 即自动启用；键 `sai:redact:{task_id}:ph:{占位符}`、`:rev`、`:seq:{KIND}`，全部带 TTL。`redis` 为可选依赖，不设 URL 时用内存实现（单进程/测试） |
| AI 复核队列 | 返回值约定 | 输出含未知占位符时 `restore()` 返回 `error_code="UNKNOWN_PLACEHOLDER"` 与 `unknown_placeholders`，由调用方入队复核 |
| 任务标识 | `payload["task_id"]` | 也可 `redact(payload, task_type, task_id=...)` 显式传入；异步任务必须在 24h 内完成回填 |

## 9. 已知边界与设计取舍

1. **人名词典来自 CRM**：自由文本里出现、但不在该 org 联系人表里的姓名无法识别（本单规则就是“正则 + CRM 词典”）。补人名靠补 CRM 数据，不靠猜测。
   CJK 没有 `\b` 词边界，所以词典匹配是“字面量、只收 ≥2 字的词条、按长度从长到短一次替换”：单字词条会被忽略（否则“王”会命中任何含“王”的词），`欧阳娜娜` 不会被子串 `欧阳娜` 截断。若某姓名恰好是另一个更长姓名的子串，则按最长词优先匹配。
2. **正文企业名候选来自载荷**：某企业名只在备注里出现、又不在任何企业名字段里时，`visit_minutes` 无法替换它。可用 `org_names=[...]` 传入本 org 的企业词典。
3. **地址是无锚点的启发式**：`…市…区…路 9 号…` 能识别，写成“演示路九号”“三层东侧”这类没用阿拉伯数字门牌的写法在自由文本里可能漏；字段层（`address` 等）永远整值替换，不受影响。地址规则宁可多遮，回填仍逐字还原。
4. **身份证/银行卡在自由文本里按连续数字识别**：`1101 0119 9001 0100 01` 这种人为插入空格拆开的写法不保证识别；落库字段不受影响。
5. **占位符字面量**：输入里本来就写着 `[PHONE_1]` 时按“已脱敏”放行（这是幂等的前提），不会二次包装；若与真实原值冲突，回填会出现替换错位而非泄漏，属于可接受风险。
6. **映射 24h**：到期后 `restore` 得 `UNKNOWN_PLACEHOLDER`。超过 24h 的异步任务必须重新脱敏。
7. **内存实现仅单进程**：多 worker/多实例部署必须设 `REDIS_URL`（`test_a_second_worker_restores_from_shared_redis` 覆盖了共享映射的行为）。
8. **过度遮蔽**：16~19 位纯数字（长订单号、流水号）在自由文本里会被当成银行卡号遮蔽。确证不含个人信息的键请放进 `[exempt_fields]`，默认清单为空。
9. 字典的**键名**视为业务字段名，不参与脱敏；业务不应把个人信息放进 JSON 键。
10. 本单是纯函数模块，输入须是 JSON 可序列化的 mapping；不含 API、迁移与调度，金额、审计等由其他工单负责（本单不读写业务表）。

## 10. 保密与合规

* 全部测试数据为虚构：`tests/data/fictional_samples.json` 的姓名、手机号、邮箱、身份证、银行卡、微信号、地址均为编造值，不含真实个人信息或企业信息。
* 交付物中不出现客户名称；不含任何向境外发送数据的第三方 SDK，运行期无网络请求。
* 映射表不写日志、不进模型请求；日志里只可能出现占位符与 `task_id`（AC4 全量断言）。
* 代码只按本单需求书独立实现，未引入客户既有代码或数据。

## 11. 目录结构

```
app/
  modules/sai/
    __init__.py         包导出 redact / restore
    redaction.py        redact() / restore()，字段层 + 正文层（需求书指定路径）
    redaction_rules.toml  规则配置（唯一规则来源）
    rules.py            TOML 加载与校验
    store.py            映射表接口 + 内存实现（默认、测试）
    store_redis.py      Redis 实现（生产，懒加载）
    crm.py              S2-CRM 人名词典接口桩
tests/
  data/fictional_samples.json   30 条虚构样例
  samples.py            样例加载
  conftest.py           全量日志捕获 + AC4 排序
  test_redaction.py     AC1~AC4 + 行为回归
  test_adversarial.py   第三方攻击面回归（3 轮共 8 类实漏）
  test_rules_config.py  规则表与“只改配置加规则”
  test_redis_store.py   Redis 键形、TTL、跨实例回填
  test_crm.py           CRM 词典桩
scripts/
  test.sh               ruff + mypy + pytest
  demo.py               端到端验收演示
docs/test-results.txt   实测输出
.github/workflows/ci.yml
```
