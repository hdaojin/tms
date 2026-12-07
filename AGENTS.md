# AGENTS.md

## 作用与权威边界

本文件是 TMS 仓库的**长期工程约束与架构边界**，是 Codex、Copilot 和其他编码 Agent 的项目级权威来源。

- `AGENTS.md`：规定稳定的工程规则、分层边界、验证要求和安全约束。
- `CONTEXT.md`：规定稳定的业务术语、领域语义和核心业务不变量。
- `docs/adr/`：记录已经做出的重要架构决策；涉及对应领域时必须遵循。
- `.codex/skills/*`：只描述某类任务的**专用、可复用执行工作流**，不得承载通用 TMS 开发规范，也不得复制本文件形成第二套项目规则。
- `.github/copilot-instructions.md`：只做入口提示，不维护第二套规则。

如果文档与当前代码明显漂移，先以实际代码、迁移和测试确认现状，再在同一变更中修正文档；不要继续传播过时约定。

所有面向用户的模型名、表单标签、校验错误、消息、页面文案和用户文档使用中文（`zh-hans`）。默认时区为 `Asia/Shanghai`。

## 当前项目形态

TMS 是基于 Django 6 / Python 3.13 的单体应用。主要前端与交互技术为 django-htmx、django-tables2、Tailwind CSS 4、DaisyUI 5、Alpine.js CSP build 和 Iconify Tailwind 4 插件。

当前 APP 按职责大致分为：

- 平台基础：`core`、`accounts`、`samba`。
- 领域主链路：`standards`、`assessments`、`scoring`、`evidence`、`training`。
- 业务扩展：`glossary`、`worldskills_forum`、`feedback`、`notes`、`meetings`、`notices`、`behaviors`、`event_countdown`、`ai`。
- `demo` 仅在 `DEBUG=True` 时加载。

领域主链路应保持为：

`技术领域/WSOS -> 稳定 Skill -> Assessment/Evidence/TrainingTask -> ScoringResult/TaskExecution -> Skill 分析 -> 教练人工调整`

具体业务术语和不变量以 `CONTEXT.md` 为准。不要重新引入已经被替换的旧 APP/旧术语（例如旧 `assessments`、`competitions`、`skills`、`traininglogs` 链路）。

- `Skill` 是跨技能树版本稳定的业务本体；`SkillTreeNode` 只负责版本内组织，不把历史 Evidence、TrainingTask 或评分结果绑定到易变节点。
- `TechnicalDomain` 是训练组织和权限范围轴；跨领域 AssessmentModule/TrainingTask 必须通过显式教练分配授权整体编辑。
- 技能历史考查只统计已批准 Evidence 与已批准映射，技能表现从真实评分结果按当前映射动态反推；训练完成不命名为 mastery。
- 系统不自动生成或调整训练计划，分析结果只支持教练人工决策。

## 任务规模与最小修改原则

优先完成用户要求的**最小必要修改**。不要因为发现相邻问题、潜在重构机会、完整业务链路或 CI 中存在更多检查，就自行扩大实现、检查或验证范围。

- 简单任务保持简单：文案、注释、局部模板、单个样式或明确的小型 bug 修复，不执行完整 feature workflow，不机械追踪无关 APP，也不顺手重构邻近代码。
- 只有当修改实际跨越模型、权限、事务、多个 APP、公共组件、统计口径或外部数据流程时，才扩大到完整纵向切片分析。
- 不为“可能以后有用”预先增加抽象、service、selector、配置层或文档结构；先解决当前明确需求。
- 不因为看到旧写法或风格不一致，就在当前任务中统一重构；无关问题可在交付说明中指出，但默认不修改。
- 除非用户明确要求 review、审计或全面优化，不主动把局部修改升级为全仓 review。
- 输出说明与任务规模匹配。小修改用简洁结果说明，不重复复述整套架构、测试体系或项目规范。

`.codex/skills/` 仅用于真正独立、重复且多步骤的专用工作流。普通 TMS 编码、修 bug、模板调整、字段修改和常规 CRUD 默认遵循本文件；涉及前端页面样式时按下文自动使用 `daisyui` 技能。

## 开始修改前

1. 先阅读本文件。
2. 涉及领域模型、跨 APP 流程、统计口径或业务术语时，再读 `CONTEXT.md`；有相关 ADR 时一并阅读。
3. 只检查与任务直接相关的实际代码链路。需要理解完整业务流程时，再按 `models.py`、`forms.py`、`services.py`、`selectors.py`、`views.py`、`tables.py`、`urls.py`、templates、tests 和 migrations 扩大范围；不存在的文件跳过。
4. 页面入口或导航变化时检查 `core/config/navigation.yml`。
5. 用户可见行为变化且现有用户文档确实需要同步时，更新 `docs/user-manual/` 对应文档；纯内部修改、小型修复或现有文档不受影响时无需机械更新。
6. 环境、安装、部署和命令细节以 `README.md` 为准。

不要仅凭相邻 APP 的旧写法复制实现；先确认目标 APP 当前是否已经采用 service / selector / 新 layouts / 新导航体系。

## 分层与业务逻辑边界

TMS 继续保持 Django 单体，不为“分层”而引入额外框架；但复杂业务必须保持清晰职责。

### Models

模型负责持久化结构和**单个实体自身**的业务不变量。

- 新增的自有业务模型默认继承 `core.models.TimestampedModel`，统一记录 `created_at`（创建时间）与 `updated_at`（最后保存时间）；同时需要创建人、更新人时继承 `core.models.AuditedModel`，它复用前者。显式业务关联模型同样遵循；Django/第三方模型、框架自动生成的关联表不要求改造，确有例外时须说明原因。既有模型按任务范围逐步接入，不为此批量重构。
- 创建时间创建后保持不变；修改时间表示最近一次成功保存，即使内容未变也刷新。应用页面、后台和导入入口均须遵循；`save(update_fields=...)` 涉及业务修改时应包含 `updated_at`，`QuerySet.update()` / `bulk_update()` 等批量更新须显式设置修改时间，批量创建须保证两组时间完整。关系修改若属于父记录的一次业务保存，由 service 同步更新父记录时间。直接执行 SQL 不提供数据库触发器自动追踪保证；这些时间不是完整审计历史。
- 展示两组时间时，列表复用 `core.tables.BaseDateTimeColumn`，详情的 `<dl>` 内复用 `templates/components/record_timestamps.html`，传入 `created_at`、`updated_at`，按默认 `Asia/Shanghai` 时区显示到秒。业务发生日期、附件上传时间与记录创建时间不得混用。
- 能由数据库可靠表达的唯一性、条件唯一性和完整性优先使用 `UniqueConstraint`、`CheckConstraint`、字段约束等数据库机制。
- `Model.clean()` 适合实体内的跨字段校验以及需要被 ModelForm 展示的业务错误。
- 不要把跨多个模型的工作流、导入编排、外部副作用或复杂统计塞进 `save()`。
- 不要为新模型机械复制 `save() -> clean()`。Django 的 `save()` 不会自动执行 `full_clean()`；在非 ModelForm 写入边界需要完整模型校验时，应由调用方显式校验，或由 service 提供明确入口。保留既有模式时不要无关重构，触碰时必须用测试保护。
- 对并发下必须成立的业务唯一性，不能只依赖 `clean()` 中的 `.exists()` 检查；应尽可能有数据库约束兜底。

### 业务目录、Enum、Registry 与 Bootstrap

**业务目录数据用 Model；程序状态和语义用 Enum。默认业务目录通过 Bootstrap 初始化。**

**如果管理员合理地可以增加一个值，而程序无需因此增加代码，那么它就不应该是 `TextChoices`。**

**如果增加一个值以后程序必须知道“这个值意味着什么、应该怎么处理”，它就应该继续是 Enum 或代码 Registry。**

具体约束：

- 赛事系列、级别、业务类型、可配置角色、反馈分类、来源身份等可运营维护的目录数据使用具体业务 APP 自己的数据库 Model，不使用全局泛型“字典表”。常见字段可包括稳定 `code`、显示 `name`、`order`、`is_active` 以及该目录自身需要的业务属性；不要为了字段相似强行建立跨 APP 的通用目录模型。
- 目录项的 `code` 是机器身份和迁移映射键。已有记录引用后应保持稳定；管理员需要改展示文案时修改 `name`，需要停止新业务使用时优先设置 `is_active=False`，历史对象继续保留外键引用。涉及历史数据的外键通常优先 `PROTECT`，除非该领域已有更明确的删除语义。
- 生命周期状态、审核状态、协议类型、数据来源、结构关系角色（如 primary/related）、实现模式等有限且由程序理解的值域继续使用 `TextChoices` / Enum。新增这类值必须连同状态流转、校验、查询、统计、模板或外部协议处理一起评审，不通过后台“配置一个新值”绕过代码语义。
- Parser、主题、权限包等背后存在 Python 实现、模板/CSS/静态资源或 Django Permission 定义的能力使用代码 Registry/受版本控制的配置。数据库可以保存“启用、默认、显示名、排序”等运行时配置并以稳定 key 引用 Registry，但数据库不得创造代码中不存在的实现。
- `bootstrap_tms` 是生产/新环境默认业务数据的统一显式初始化入口。Bootstrap 必须幂等、可测试，并采用“只读预检与预览 -> 确认 -> 单一事务执行”的流程。默认模式只创建缺失项并保留管理员修改；显式 `--force` 可在完整预览和确认后恢复声明的受管字段，但不得改变稳定 key/code、删除额外数据或破坏既有引用。`--force` 不等于自动确认。不要在 request、selector、普通读取 service、`AppConfig.ready()` 或 signal 中隐式补种子。
- 各业务 APP 的默认目录声明优先使用字段名完整可见的普通 `list[dict]`，以人类阅读和人工自定义为第一目标；通用 ORM Plan/Diff/Apply 逻辑集中在 `core`，不得散落回各 APP 的声明文件。
- Bootstrap 只创建已经有明确业务依据的出厂数据；“模型可配置”不等于“必须预置默认行”。仓库没有权威默认值时保持空目录，由管理员按业务建立，不得由 Agent 自行发明。
- 开发环境完全重建使用独立命令 `rebuild_dev_database`，仅允许 `DEBUG=True`；预览确认后清空应用数据并按当前 Bootstrap 重建，保留表结构、迁移记录和上传文件，不创建账号、不重放历史数据迁移，不改变 `bootstrap_tms --force` 的非删除语义。不得在正常部署中调用。
- 正常部署不得自动反复执行 Bootstrap。README 的新环境初始化流程可以显式执行一次；后续如确需新增强制基础数据，应通过明确的数据迁移或发布说明处理，不能依靠每次启动时偷偷同步。
- 历史 `RunPython` 数据迁移继续作为迁移历史快照保留。数据迁移使用 `apps.get_model()` 的历史模型，不直接导入当前 bootstrap 定义；旧迁移里曾经写过的 seed 不代表今后继续以 migration 维护业务目录默认值。
- Fixture 可以用于测试、演示或显式数据交换，但不再作为生产默认业务数据的权威初始化机制。生产 README 不应要求通过多个 `loaddata .../default` 拼装系统初始状态。
- Django `auth.Group` / `GroupProfile` 本身就是数据库角色模型，不新增平行 Role Enum/Model。`core/config/permission_bundles.yml` 描述随代码版本发布的业务能力到 Django Permission 的映射，继续留在代码配置；Group 只是选择和组合这些能力。

### Services

跨模型写操作、导入确认、状态迁移、文件归档联动和跨 APP 业务流程优先放到 `<app>/services.py` 或清晰命名的 service 模块。

- 多模型写操作需要原子性时使用 `transaction.atomic()`。
- service 应表达业务动作，例如“确认评分表导入”“从评分点生成考点证据”，而不是成为通用工具杂物箱。
- 复杂导入建议采用“解析/预览 -> 校验 -> 确认落库”的两阶段模式；保留原始快照和校验报告，避免解析器直接隐式修改正式数据。
- 需要幂等的导入/同步入口必须显式设计幂等键、覆盖策略和重复执行行为。

`scoring/services.py` 当前的评分表导入/确认流程可作为跨模型事务工作流的主要参考。

### Selectors / Query Logic

可复用的复杂读取、统计、报表和跨关系查询优先放在 `<app>/selectors.py`；简单 queryset 可以留在 view/model manager。

- 使用 `select_related()` / `prefetch_related()` 控制查询数。
- 对树、递归关系和统计汇总特别关注 N+1 与重复遍历；不要为了代码简短在循环中递归发查询。
- 统计口径必须复用统一 selector，而不是在多个页面分别重写。

`standards/selectors.py` 中的技能闭环统计可作为读取层拆分的参考，但新增统计仍需检查查询复杂度。

### Forms / Views / Templates

- Form 负责输入规范化和面向用户的校验反馈，复用 `StyledFormMixin`。
- View 负责 HTTP、权限、service/selector 调用和响应选择；尽量保持薄，不复制核心业务逻辑。
- 类视图复用 `TitleMixin`，设置 `title` 和 `title_icon`。
- 列表页优先复用 `BaseTable`、`BaseDateColumn`、`BaseDateTimeColumn`、`DetailLinkColumn`、`ActionsColumn` 和 django-tables2 `SingleTableView`/现有封装。
- 列表页详情入口、搜索、状态分类、高级筛选和批量操作遵循 `docs/developer/ui.md`。新增列表优先复用公共工具栏，专用布局在对应代码中说明业务原因。
- 列表采用“搜索筛选区 → 批量操作区 → 结果列表区”的统一顺序，优先扩展 `common/table_page.html`；筛选区与批量 POST 表单分离，复用现有筛选组件。无筛选、无批量业务或当前用户无相应授权时省略对应区块，不放空占位；无可用批量动作时不显示勾选列。卡片、树、统计矩阵和详情内小列表按适用部分遵循，不强制转表格或新增批量能力。
- `common/table_page.html` 默认使用流式宽容器，表格内部允许横向滚动；表单和阅读页保留适合内容的限宽。桌面左侧导航可收起并在浏览器中记忆，移动端继续使用导航抽屉。
- 批量操作栏复用 `components/list_bulk_actions.html` 与 `static/js/list-bulk-actions.js`，采用操作下拉框、执行按钮、已选计数和表头当前页全选；额外参数进入固定名单中间页，跨页全匹配仅在业务后端明确支持时开放。筛选、翻页、排序后清空旧选择，完成或取消恢复原列表条件和有效页码。
- 所有批量写操作须预览明确目标、变更内容和人数后确认；导出等只读批量操作可直接执行。权限与对象范围、严格目标/筛选校验、预览后状态变化检查及事务原子性由业务 service 负责，公共模板和脚本不得成为授权或写入入口。详细接入协议见 `docs/developer/ui.md`。既有列表在触及时逐步迁移，不因本规范批量改造。
- 通用 CRUD 页面优先复用 `templates/common/` 与 `templates/components/` 现有组件，而不是复制整页模板。
- 全站页面遵循 `docs/developer/ui.md` 的视觉规范；同一对象的详情与编辑页面应保持字段顺序、响应式排列、标签和内容的字体／字号／颜色，以及卡片边框、圆角、阴影和内距一致。详情使用语义化只读展示，优先复用公共组件；特殊业务页面按其内容和交互需要调整。
- 前台按钮及操作链接须与目标端点复用同一基础权限和对象范围判断；无授权则隐藏，业务状态前提不足则保留提示或禁用。列表对象授权优先批量注解，避免逐行查询；隐藏入口不能替代后端校验。

## 用户、角色与权限

- 用户列表和详情向具有 `accounts.view_all_profiles` 权限的查看者显示登录账号；其他业务前台不显示他人的登录账号。用户可在本人资料和认证流程查看或输入自己的账号；搜索用户使用姓名、全拼或首字母，并保留原有学号等业务字段。历史无姓名账号展示“未填写姓名”，不得用账号兜底。
- 姓名区分备注用于识别人员。登录后，在现有姓名可见范围内显示为「姓名（备注）」；匿名页面及正式署名沿用姓名。仅有效超级管理员可维护，锁定资料须先解锁。人员选择遇到同名且区分备注缺失或重复时应拒绝新增选择，并在服务端复核。
- 计划新增值班人员来自所属周期中账号有效的教练；历史不符合条件的名单和排班保留。值班人员数字顺序仅控制名单和排班候选顺序，不自动生成排班。
- 会议记录权限与受众叠加：“所有人”仍需有效账号及 `meetings.view_meeting`；限定范围取所选 Group 的实时成员与指定 User 的并集。有效 superuser 始终可见，上传者有基础查看权限时可见本人记录；其他修改、删除权限不能绕过范围。列表、详情、文件端点、后台复用 meetings 的统一 selector/policy；受众设置需修改权限，人员搜索仅供有权上传或设置目标记录受众的人使用，不授予账号权限。
- 保持 Django 默认 `auth.User`；不要引入自定义 User 模型。
- 全局登录由 `LoginRequiredMiddleware` 强制；公开 view 必须显式使用 `login_not_required`。
- Django Permission 是运行时唯一授权事实来源；业务权限包只用于部署期授权配置与原生权限投影。
- Group 名称和 `GroupProfile.codename` 不用于业务授权；codename 只用于默认角色初始化稳定定位或 Samba 等技术集成。
- 登录不自动授予业务权限。功能面板、本人资料查看与维护等账户基础能力和明确公开页面是例外，资料锁定后只读。角色前端写入和他人有效权限诊断仅限 superuser，复用授权投影 service；默认角色通过 Bootstrap 显式初始化，不自动分配成员或领域，见 ADR 0009。
- 前端账号启停、批量角色增减和管理员离开日期维护仅限有效 superuser，采用固定名单预览与事务确认；不允许停用超级管理员或批量增减其角色。激活状态与离开日期独立；管理员可维护锁定资料的离开日期，其他锁定字段不因此开放。
- 有效 superuser 可在用户详情维护未锁定的完整个人资料和邮箱、保存并锁定或单独解锁；完整资料编辑必须先解锁，普通查看权限不提供写权限。解锁只切换锁定状态，不保存其他字段；锁定确认须提交完整主表单。本人资料与管理员资料写入复用同一事务服务。
- TechnicalDomain 是 Group 级对象范围；领域权限必须由同一个 Group 同时提供对应 Django Permission 与 `TechnicalDomainGroupScope`，不得把不同 Group 的权限和范围串联。
- superuser 是唯一可绕过 TechnicalDomain Group Scope 的全局管理员；普通用户的直接权限不能绕过 Group Scope。
- 对象范围统一由 selector/policy 收窄；基础 Permission 表示默认或本人范围，`*_all` 只扩大范围。
- 对象级访问复用 `OwnerRequiredMixin`、`PermissionRequiredMixin`、`SuperuserRequiredMixin`，或在 service/view 中实现更明确的权限入口。
- 模板与兼容层可显示 `user.display_name` / `user.full_info`；新增 Python 逻辑优先使用 `accounts.services.users.get_user_display_name()` / `get_user_full_info()`。

## 文件、归档与敏感数据

- 共享上传限制、扩展名、路径和存储规则集中在 `core/constants.py` 与 `core/uploads.py`；不要在各 APP 重写一套临时 validator/storage。
- 前端文件上传统一复用 `templates/components/file_upload.html`；FilePond v5 作为通用上传组件的底层实现细节，业务 APP 不直接初始化或依赖其 API。服务端 `MultipleFileField` / `UploadSpec` 仍是上传校验的最终事实来源。详细约定见 `docs/developer/file-upload.md` 与 ADR 0004。
- 私有或敏感文件使用 `PrivateMediaStorage` / `settings.PRIVATE_MEDIA_ROOT`，必须经过有权限检查的 Django view 提供，不得由 Web 服务器直接暴露。
- 业务文件必须由其业务 APP 拥有；跨 APP 统一的是 storage、upload、validation、cleanup 等技术能力，不建立全局泛型文件资产模型。
- 多文件表单复用 `core.forms.fields.MultipleFileField` / `MultipleFileInput`。
- 文件模型按项目既有机制注册清理 signal；删除/替换行为必须有测试。
- `GenericForeignKey` 不能提供数据库外键完整性；新增泛型绑定时必须明确允许的目标类型，并在 service/model 校验业务归属一致性。
- 不读取、打印、记录或提交 `.env` 中的密钥和原始凭据；测试、日志、模板、异常信息和文档中也不得泄漏。

## URL、导航与模板布局

- 每个排班时段最多一条有效任务，保留已取消任务历史及多条子任务。训练任务从所属训练计划的排班时段或日期行的全天任务编辑入口进入；独立任务菜单已移除，保留“我的训练”执行入口。计划内排班、审批及任务写入统一使用 `training/scheduling.py` 的权限和事务入口，不用同领域权限扩大时段任务的编辑范围。后台工作流对象只读，未归档计划中的技能关联可在执行后通过独立入口留痕修正。旧任务无时段时保留历史身份，不推断时段。

- 有效超级管理员可显式归档已发布、已结束且无待审调整的计划，也可解除归档。归档及解除在计划行锁内确认并留痕。归档期间计划、人员、排班和官方任务定义、附件、技能与分配均只读，所有计划写操作在取得计划锁后复查。训练过程、自主任务和训练日志沿用各自规则。归档计划时取消优先标记，不联动训练日志锁定。

- 发布仅允许超级管理员按任务、排班、计划的顺序逐级撤回；排班可按单日或整份撤回，单日仅检查当天任务与执行事实；有执行事实的任务不得撤回或清空。整份计划清空按全部任务、全部排班两步预览确认，分别填写原因并事务复核；排班清空保留日期和时间快照，清除值班和备注，未设置时段保持未设置，取消任务保留历史。
- 排班支持单日发布及批量发布所有当前符合条件的日期。任务支持单条发布及批量发布所有当前符合条件的草稿；超级管理员或具有任务修改权限的计划排班人员可批量发布计划内草稿；具备任务修改权限的时段负责教练可批量发布本人创建且当前负责的草稿。预览列出固定发布目标、任务分配选手及未纳入原因，确认时事务复核，任一目标失败整批回滚。

- 计划、排班、任务分别保存和发布，要求计划发布后填排班、当天排班发布后填当天任务；Excel 可向已发布的空计划一次导入排班及任务草稿，仍须依次发布排班和任务，预览有错误则整份不导入，确认时事务复核空计划、负责教练和值班名单，导入只创建草稿。手工和导入任务首次发布时按训练日的全体参与选手预览并分配。计划成员变更以及超级管理员确认的离开精英班日期联动尚未开始的官方任务分配和日志应交，见 ADR 0017。「按日期调整参与选手」在所选计划日期区间确认完整名单，使用追加式计划审计，先预览后确认。数据源、历史补发和执行冲突规则同见 ADR 0017。早读与晚上可不设置，默认时间由超级管理员在后台维护。训练周期首次保存后固定；日期范围和每日时段仅在未发布且无有效任务和排班内容时可修改。结束后自动显示完成但仍可按规则补改。具备对应权限的排班人员和全部明确分配的负责教练可维护任务；旧任务管理员仅保留历史关系。日级信息和每时段独立标记首次填写，首次免原因、免审批（含过期），清空不重置；未发布的排班或任务（含撤回后）修改免原因、免审批，即使已过期；已发布排班的后续修改和需要审批的过期任务修改须填写原因和实际执行情况。当前仍有任务修改权限的最近一次发布人可直接修改任务内容和技能关联，原因选填；缺少发布记录时沿用审批规则。涉及同名任务联动的，逐条判断，任一受影响任务需要审批则整次联动提交审批。勾选线下沟通确认后直接终审，未勾选时由涉及的其他教练并行确认，全部同意后终审，任一拒绝即结束，无其他教练时直接终审。终审由指定审批人员或超级管理员一人处理，允许有权申请人自批，保留前后快照及执行事实。升级前仍有教练待确认的旧申请由系统视同完成线下沟通并转终审，原确认记录保留。单日排班发布前须完成该日期的值班和全部已启用时段，全天休息或不安排可免值班；教练不再区分主次。草稿结构修改同步空白排班框架，保留历史任务引用的日期和时段快照。有效超级管理员直接保存排班和任务内容调整，包括已发布及过期内容，原因选填，免教练确认和审批。保存仍校验业务约束并记录操作者、时间及前后内容。待审申请按原有版本校验处理。撤回发布、取消任务和清空仍按各自规则执行。调整事务入口为 `training/change_workflow.py`，常规保存继续使用 `training/scheduling.py`；执行事实、进度、反馈和自主任务写入使用 `training/process.py`。自主任务的教练范围来自同计划该选手官方分配的历史负责关系，不从领域或角色名推导。升级和补录流程见 `docs/developer/training-plan-refactor.md`。

- 训练日志模板管理入口为 `training:log_template_list`，菜单及页面要求独立的 `view_traininglogtemplate` 权限，写操作另需对应新增、修改、删除权限。提交页模板下载复用新增日志权限与周期成员/状态校验，不要求模板管理权限；模板文件属于 `training` 并经私有下载视图提供。
- AI 模型管理与统一调用由 `ai` APP 提供，外部地址沿用 `/ai-models/`。旧库须完成 [AI APP 原地更名](docs/developer/ai-app-rename-migration.md) 后再运行新版迁移。
- 官方任务从「我的训练」按排班日期填写「训练完成情况」。勾选结果同步执行状态并留痕，首次填报后固定子任务清单。AI 辅助日志使用私有草稿，作者确认发送与提交，正式日志由现有文档渲染及私有日志保存入口归档，详见 ADR 0016。

- APP URL 使用 `app_name` namespace，并由 `tmsproject/urls.py` `include()`。
- 导航的唯一配置入口是 `core/config/navigation.yml`；不要恢复旧 `core/config/menus/*.yml` / `menus.yml` 体系。
- 前台「笔记仓库管理」仅限超级管理员登记和编辑仓库。开启匿名访问、恢复已开启匿名访问仓库的可见性，或更改公开仓库的目录及访问标识，须预览实际目录和链接并在保存时复核。撤销登记沿用 Django 后台。
- 「训练计划」列表默认显示「我的计划」，可切换至「全部可见」，两种范围均受计划可见权限约束。旧「我的计划」地址重定向至统一列表的默认范围。
- 页面按用途扩展：`templates/layouts/app.html`、`minimal.html`、`auth.html`、`print.html`、`htmx.html`；`templates/base.html` 仅作为兼容/薄入口，不应成为新页面首选布局。
- 优先复用 `templates/components/`，尤其是表单、字段和表格包装组件。
- 完整业务页通过 `TitleMixin` 统一提供标题和面包屑，展示入口为 `layouts/app.html` 的 breadcrumbs block。一级栏目复用 `core.navigation`，复杂父级由 View 的 `get_breadcrumb_parents()` 在既有权限边界内显式声明；函数视图复用 `build_breadcrumbs()`。不按 URL path 猜业务层级，不在业务模板重复手写面包屑；可用 `show_breadcrumbs = False` 关闭。

## HTMX

- 使用 `django_htmx.middleware.HtmxMiddleware` 提供的 `request.htmx` 判断 HTMX 请求。
- 同一 URL 同时支持完整页和 fragment 时，明确区分模板响应，不在 view 中复制两套业务查询。
- 若响应内容因 `HX-Request` 不同而不同且经过缓存，必须把 `HX-Request` 纳入 `Vary`/缓存键。
- 复用项目现有 CSRF/HTMX 基础模板配置，不要为局部页面重复注入运行时脚本。
- HTMX 只是传输与局部刷新机制；权限、校验和业务不变量必须在服务器端同样执行。

## Tailwind CSS / DaisyUI / Alpine.js / Iconify

AI 编码涉及新增或修改前端页面样式时，必须在修改前自动使用全局安装的 `daisyui` 技能，无需用户显式点名。适用范围包括模板中的组件样式、布局、响应式样式、颜色、主题及 CSS 源码。先阅读全局技能入口 `~/.agents/skills/daisyui/SKILL.md`，按本次改动查阅其用法、组件、颜色或配置指南，并遵循 `docs/developer/ui.md` 和项目现有主题约定。

当前项目使用 Tailwind CSS 4 的 CSS-first 配置，入口为 `static/css/main.css`：

- 保持 `@import "tailwindcss"`、`@source`、`@plugin "daisyui"`、`@plugin "@iconify/tailwind4"` 的现有体系；不要回退到 Tailwind 3 风格配置来解决普通页面问题。
- Tailwind 4 按源码文本检测完整 class；模板/JS 中不要通过字符串拼接动态生成 Tailwind class。需要变体时映射到**完整静态 class 字符串**，必要时使用 `@source inline()` 等 Tailwind 4 机制。
- DaisyUI 组件优先使用语义化组件 class，再用 Tailwind utility 做局部布局和微调；保持现有主题体系。
- Iconify 使用完整静态形式，例如 `icon-[tabler--calendar]`；不要拼接 icon 名称。
- 项目继续使用 `@alpinejs/csp`，但脚本组织遵循“**默认外置、按需内联**”，不要把“零 inline JavaScript”当作目标。跨页面复用、较复杂、需要独立测试或持续维护的逻辑优先放入 `static/js/`；页面局部、一次性、很短且与当前模板强耦合的初始化、配置或事件逻辑，如果内联明显更清晰，可以使用 inline `<script>` / `<script type="module">`，简短 `onclick` / `x-on` 也可在确有理由时使用。不得为了形式上消除少量内联代码而制造不必要的全局状态、通用组件或 `data-*` 转发层。`javascript:` URL 仍禁止；若实际启用 HTTP CSP，则同时遵守真实 CSP 的 nonce、hash 和 source 限制。
- 新模板引入新的 Tailwind/Iconify class 后必须重新构建 CSS，并提交 `static/css/output.css` 的实际变化。

框架行为不确定时优先查当前上游官方文档：Django 6、django-htmx、django-tables2、Tailwind CSS 4、DaisyUI 5、Alpine.js CSP 与 Iconify Tailwind 4，而不是依据旧版本经验猜测。

## 常用命令

所有 Django/uv 命令从仓库根目录运行，因为 `.env` 可能使用相对 SQLite URL。

- 安装/同步 Python 依赖：`uv sync`
- 新增 Python 依赖：`uv add <package>`
- Django system check：`uv run manage.py check`
- Ruff：`uv run ruff check .`
- 创建迁移：`uv run manage.py makemigrations`
- 检查是否遗漏迁移：`uv run manage.py makemigrations --check --dry-run`
- 应用迁移：`uv run manage.py migrate`
- 全量测试：`uv run pytest`
- 聚焦测试：`uv run pytest <app-or-test-path>`
- 构建 CSS：`npm run build:css`
- 监听 CSS：`npm run watch:css`
- 完整同步第三方前端资源并构建 CSS：`npm run build:frontend`
- 检查第三方前端资源并运行前端聚焦测试：`npm run test:frontend`

项目 uv cache 固定在 `.uv-cache/`；正常从仓库根目录运行 uv 即可。

生产服务器管理命令使用 `sudo tms-deploy manage <command> [args...]`，由部署工具加载生产配置并以服务账号运行当前发布的 Python 3.13 环境；不要在生产发布目录执行普通 `uv run`。数据库迁移仍走部署流程。

## 验证策略

验证必须与改动风险和实际影响范围成比例。**不要因为仓库存在完整 CI 流程，就在每个小修改后机械执行完整 CI。** 优先选择能直接证明本次修改正确的最小验证集合；只有风险升高或局部验证无法建立足够信心时才扩大范围。

- 纯文案、注释、Markdown 文档修改：通常无需运行 pytest、Django check 或全量 Ruff；只检查内容本身和必要的格式/链接。
- 单个模板的纯展示修改：优先做模板相关的最小检查；没有 Python 行为变化时不默认运行 pytest。若新增或修改 Tailwind/Iconify class，则运行 `npm run build:css`。
- 小范围 Python 改动：运行受影响测试 + `uv run ruff check <affected-paths>`；不默认运行全量 pytest。
- Form/View/局部业务行为修改：运行目标 APP 或相关测试；只有需要时再运行 `uv run manage.py check`。
- Model/迁移改动：增加或修改相关测试，并运行 `uv run manage.py makemigrations --check --dry-run`；确需 schema 变化时生成并检查 migration。
- 跨 APP service、权限、公共核心组件、关键统计口径或高风险数据流程改动：运行相关 APP 测试，并根据影响范围决定是否运行全量 `uv run pytest`。只有确有跨仓回归风险时才默认升级为全量测试。
- 仅当修改涉及 Django 项目配置、URL 装配、AppConfig、中间件或 system check 可发现的问题，或准备提交重要改动时，才需要 `uv run manage.py check`；普通局部修改不机械执行。
- 当本次变更只涉及模板中的 Tailwind/Iconify class 或 CSS 源码时，运行 `npm run build:css` 并检查 `static/css/output.css`。当升级 Alpine、Mermaid、FilePond、Tailwind、DaisyUI、Iconify 等 npm 前端依赖时，运行 `npm run build:frontend` 与 `npm run test:frontend`，并检查对应静态产物；纯 Python、后端配置或文档修改不为 push 机械执行前端构建。

验证失败时先判断失败是否由本次修改引起。不要为了让无关历史失败通过而扩大修改范围。

CI 的基准流程仍为 Ruff -> Django check -> migration drift check -> migrate -> pytest，以及独立的前端 `npm ci` -> `npm run build:frontend` -> `npm run test:frontend` -> 生成产物漂移检查 -> 生产 npm 依赖审计。CI 是合并级安全网，不等于每次本地小修改都必须完整重放。

## 性能与可维护性检查

仅在改动涉及对应读取/写入路径，或任务本身要求 review/优化时进行以下检查；不要把它机械应用到纯文案、样式或无关的小修改。

- 列表/详情页是否出现可预见的 N+1。
- 树形/递归统计是否在循环中反复查询或重复遍历。
- 大文件是否在无文件变化的普通 `save()` 中被重复读取/哈希。
- 导入是否能安全重复执行，失败是否完整回滚。
- GenericForeignKey 是否出现“对象存在但业务归属不一致”的悬空关系。
- 权限是否只在模板隐藏而没有后端校验。
- 同一业务规则是否被复制到 model/form/view/service 多处并开始漂移。

先做有证据的优化；不要顺手重构与当前任务无关的模块。

## 文档同步

- 用户可见功能变化且已有用户文档受影响：更新 `docs/user-manual/`。
- 纯内部重构、小型 bug 修复、文案或样式调整，如果用户文档没有因此失真，无需为了“流程完整”机械更新文档。
- 核心领域术语、统计口径或业务不变量变化：更新 `CONTEXT.md`。
- 重要架构决策或长期权衡变化：新增/更新 `docs/adr/`。
- APP、导航、布局或标准开发路径发生变化：同步本文件；只有存在对应专用 skill 时才同步其 reference，不创建通用开发 skill 的重复副本。

## Git 与工作区安全

- 工作区可能存在用户尚未提交的修改；不要回滚或覆盖不是你创建的变更。
- 除非用户明确要求，不使用 `git reset --hard`、`git checkout --` 等破坏性命令。
- migrations、`uv.lock`、`package-lock.json`、`static/css/output.css` 等生成文件在相关源码变化需要它们时视为有意变更。
- 修改范围保持聚焦；不要为了“统一风格”顺便重构无关 APP。
