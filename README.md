# 野生动物追踪与研究系统

生态学家、野外考察队员和数据分析师共同追踪野生动物活动轨迹，记录行为观测数据，分析种群迁徙规律后按研究周期汇总报告。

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
| 物种登记 | `species_register` | 物种档案 | 物种名称、保护等级、分布区域 |
| 追踪设备 | `tracking_device` | 设备档案 | 设备编号、设备类型、佩戴对象 |
| 位置记录 | `location_record` | 位置数据 | 设备编号、经纬度、海拔高度 |
| 行为观测 | `behavior_observe` | 观测记录 | 观测对象、行为类型、起止时间 |
| 栖息地调查 | `habitat_survey` | 调查数据 | 调查区域、植被类型、水源距离 |
| 种群普查 | `population_census` | 普查记录 | 普查区域、目标物种、调查方法 |
| 迁徙路线 | `migration_track` | 迁徙路径 | 追踪个体、起点区域、途经区域 |
| 救护记录 | `rescue_record` | 救护档案 | 救护对象、发现地点、伤病情況 |
| 遗传样本 | `genetic_sample` | 样本档案 | 样本编号、来源个体、样本类型 |
| 巡护记录 | `patrol_record` | 巡护日志 | 巡护路线、巡护人员、发现情况 |
| 影像档案 | `photo_archive` | 影像记录 | 拍摄对象、拍摄地点、影像类型 |
| 研究成果 | `research_output` | 研究产出 | 成果标题、研究主题、作者团队 |
| 威胁评估 | `threat_assessment` | 评估报告 | 评估对象、威胁类别、威胁程度 |
| 装备管理 | `equipment_mgmt` | 装备档案 | 装备名称、装备类型、购入日期 |
| 公众宣教 | `public_education` | 宣教资料 | 资料名称、宣教主题、目标受众 |
| 合作项目 | `cooperation_project` | 项目档案 | 项目名称、合作机构、项目周期 |
| 数据分析 | `data_analysis` | 分析记录 | 分析主题、数据来源、分析方法 |
| 年度总结 | `annual_summary` | 总结报告 | 报告年份、覆盖物种、主要发现 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 路线坐标交付

迁徙路线工作台（`/migration_track`）上方有「路线坐标交付表」面板，接口在
`app/routers/route_delivery.py`、领域逻辑在 `app/services/route_delivery.py`：

- 受理原格式交付表（`POST /api/route-deliveries`）并建立待验证路线草稿。
- 上传修复版（`POST /api/route-deliveries/{id}/versions`）：按设备号 + 点号核对，
  缺同一设备同一采样范围的行会被拦截，另一设备的同名点不能补缺行；等值资料只登记一次。
- 中断恢复：文件先原子落盘再登记版本，保存后、确认回执前中断时，归档详情
  (`GET /api/route-deliveries/{id}`) 的 `recovery` 会显示实际完成的步骤，
  `POST .../resume` 只补做未完成的步骤，`POST .../confirm` 幂等且可重复确认。
- 有效坐标确实改变的文件走 `POST /api/route-deliveries/{id}/corrections`，
  登记为带更正编号的新凭据；重复提交不增加测点数。
- 归档详情保留全部原始文件（`GET .../versions/{vid}/file`）和首次受理号；
  草稿引用已采用版本的文件可立即读取。

### 导出修复

`app/services/base.py` 中的 `csv_cell` 按字段语义导出：坐标字段（`经纬度`/`经度`/`纬度`
等）是合法数值时原样输出，西经负号不会被加上 `'` 前缀，小数位不变；备注等普通文本
以 `= + - @` 开头时仍加 `'` 前缀按文本导出。存量的旧导出文件（负坐标带 `'` 前缀）
仍可查看，读取交付表时会被识别为旧格式并还原为正确的负值。

### 测试

```bash
cd backend
.venv/bin/pip install pytest httpx
.venv/bin/python -m pytest tests -q
```

`tests/test_route_delivery.py` 覆盖导出、校验拦截、真实进程中断恢复、替换幂等、
归档和更正；中断场景由 `tests/conftest.py` 启动真实 uvicorn 子进程并让它在保存文件后
`os._exit`。

