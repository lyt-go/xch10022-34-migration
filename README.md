# 考古发掘资料管理系统

考古学家、发掘技师和文物修复师共同管理考古发掘探方，记录出土遗物遗存，鉴定修复后按发掘规程编制报告归档。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 遗址登记 | `site_register` | 遗址档案 | 遗址编号、遗址名称、所属年代 |
| 探方布设 | `trench_layout` | 探方档案 | 探方编号、所属遗址、边长尺寸 |
| 地层记录 | `stratum_record` | 地层档案 | 所属探方、层位编号、土层描述 |
| 遗物登记 | `artifact_register` | 遗物档案 | 遗物编号、出土地点、出土层位 |
| 遗迹记录 | `feature_record` | 遗迹档案 | 遗迹编号、所属探方、遗迹类型 |
| 摄影记录 | `photography_log` | 照片档案 | 拍摄对象、拍摄类型、拍摄角度 |
| 绘图档案 | `drawing_archive` | 绘图记录 | 绘图编号、绘图对象、绘图类型 |
| 土样采集 | `soil_sample_tag` | 土样档案 | 样品编号、取样探方、取样层位 |
| 测年鉴定 | `dating_test` | 测年记录 | 送检样品、测年方法、测年结果 |
| 文物修复 | `restoration_record` | 修复档案 | 修复对象、病害类型、修复方法 |
| 保存环境 | `conservation_env` | 环境记录 | 保存空间、温度读数、湿度读数 |
| 陶器类型学 | `ceramic_typology` | 类型记录 | 器物编号、器型类型、纹饰描述 |
| 发掘日志 | `daily_journal` | 日志档案 | 发掘日期、所属探方、工作内容 |
| 测绘记录 | `survey_mapping` | 测绘数据 | 测绘对象、测绘方法、控制点数量 |
| 田野报告 | `field_report` | 报告档案 | 报告编号、所属遗址、报告章节 |
| 学术论文 | `academic_paper` | 论文档案 | 论文标题、研究遗址、作者团队 |
| 合作团队 | `cooperation_team` | 团队档案 | 团队名称、所属机构、参与人员 |
| 公众传播 | `public_outreach` | 传播资料 | 资料名称、传播主题、目标受众 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 发掘日志存量迁移（daily_journal）

历史上发掘日志与其他模块一样，以整模块 JSON 存在 SQLite 的
`modules.records` 中，只能整读整写。现已为 `daily_journal` 增加可单条
写入/回查的规范化行表 `journal_entries`，并通过一个显式、可中断、可回滚的
迁移状态机完成存量交接；其余 17 个模块的存储方式完全不变。

### 数据表示与保真

- `journal_entries`：一条日志一行，原 `id` 原样保留；`(发掘日期, 所属探方)`
  上有唯一索引，不同探方的同一天记录各占一行、绝不合并。
- 每行带 `version`（修改递增）、`content_hash`（逐条内容指纹）、`legacy_id`
  （迁移出处）与 `pending/abnormal` 原值，迁移逐字保真、不按状态重算。
- 旧工作台请求形状、旧数据 ID 与日期值在切换前后完全兼容；ID 序列跨两个
  表示连续分配。

### 迁移状态机

`legacy → migrating → cutover`，失败时进入 `rolled_back`（可重新迁移）：

| 状态 | 读真源 | 写去向 | 报告可否签校定 |
| --- | --- | --- | --- |
| `legacy` | `modules.records` | 旧 JSON | 可 |
| `migrating` | `modules.records` | 旧 JSON（补记不丢） | 仅预览，禁止签 |
| `cutover` | `journal_entries` | 行表单条写入 | 可 |
| `rolled_back` | `modules.records` | 旧 JSON | 可 |

迁移按 `id` 分批扫描，每批独立事务并写 checkpoint（`last_id`），进程中断后
重启可从 checkpoint 幂等续跑。切换前会排空旧库补记并做一致性校验（ID 集合、
逐条哈希、整模块指纹、同日同探方唯一性）；任一不符即拒绝切换，绝不把
不完整结果交给报告签为已校定。迁移启动与切换时各归档一份旧表示快照到
`journal_legacy_archive`，回滚后已校核的旧日记录仍可凭原 ID 追到原版本。

### 接口（前缀 `/api/journal-migration`）

| 方法/路径 | 作用 |
| --- | --- |
| `GET /status` | 迁移模式、checkpoint、两侧行数与归档列表 |
| `POST /begin` `{batch_size, fail_after?}` | 启动迁移；`fail_after` 用于演练中断 |
| `POST /resume` `{batch_size, fail_after?}` | 从 checkpoint 续跑（幂等） |
| `POST /cutover` | 排空补记 + 一致性校验 + 切换真源 |
| `POST /rollback` `{reason}` | 回滚到旧表示，清空新表并保留归档 |
| `GET /fingerprint` | 当前真源的整模块指纹 |
| `GET /trace/{entry_id}` | 新表行、旧表示行与各归档快照中的原版本 |
| `POST /verifications` `{report_id, journal_id}` | 报告引用日志版本（返回 usable） |
| `POST /verifications/sign` | 签校定；迁移中返回 422 拒绝 |
| `GET /verifications/{id}/recheck` | 复核已固化版本与当前真源是否一致 |

### 测试

```bash
cd backend
.venv/bin/python -I tests/migration_test.py    # 成功切换/中断重启/回滚/守卫
.venv/bin/python -I tests/regression_test.py   # 列表、overview、导出、回执兼容
```

测试逐次比对原 ID、逐条内容哈希、整模块指纹、报告查到的版本与旧工作台回执。
