---
name: tms-internal-db-sync
description: 将 TMS 内网服务器的 Django 数据导出到本机开发 SQLite 数据库，用于用户明确要求的开发测试数据刷新；不下载媒体文件。
---

# TMS 内网数据同步到本地

仅在用户要求将内网服务器数据导入本地开发数据库时使用。先读取并遵守同目录 [tms-internal-server](../tms-internal-server/SKILL.md) 的连接、服务器身份、权限和秘密保护规则。连接使用 Windows demo 用户现有 SSH 环境和严格主机密钥校验。只读访问远程数据库，不更改远程服务、数据库或文件，也不下载媒体文件。

## 预检

- 确认本次用户授权覆盖的本地开发数据库。用仓库根目录的 `uv run manage.py shell` 只输出 Django 默认数据库的引擎及路径，不输出数据库 URL 或凭据。目标必须是本机 SQLite 文件；若实际目标不同或不明确，停止并确认，不能凭旧记录推断。
- 确认目标是预期文件、目录可写、空间充足；检查本地使用数据库的进程及 SQLite WAL、SHM、journal。活动写入或遗留日志无法安全处理时先停止，不覆盖。保留已有工作区修改。
- 按内网连接技能选择入口，严格校验主机密钥，确认远端用户、主机及 `sudo -n`。使用 `sudo -n tms-deploy manage showmigrations --plan` 与本机 `uv run manage.py showmigrations --plan` 比较全部已应用迁移和状态。存在差异时先分析处理；不能仅比对输出末尾，也不能为了导入擅自更改远端迁移。
- 导出目录放在项目内被 Git 忽略且仅授权用户可访问的位置，使用唯一目录，不覆盖既有导出和备份。快照、SQLite 及备份可能包含人员资料、密码哈希、会话和加密字段，禁止输出记录、密钥或凭据，禁止提交或分享这些文件。

## 导出与导入

1. 在服务器通过 `sudo -n tms-deploy manage shell --verbosity 0` 启动只读 PostgreSQL 的 repeatable-read 事务，在同一连接内执行 Django `call_command("dumpdata", use_base_manager=True, verbosity=0)`，事务结束时回滚。通过 SSH 将 stdout 以二进制流直接写入本机新文件，避免 PowerShell 文本重编码；检查 SSH 退出码，解析 JSON 并确认是非空对象列表，仅报告记录数和模型数。不要打印导出内容。禁止下载媒体或附件；数据库中的文件路径仍会保留。
2. 使用 SQLite 在线 backup API 将本地开发库复制为独立备份，再从备份创建临时 SQLite。该方式保留与本地代码匹配的结构和 `django_migrations`，无需重放数据迁移。仅在确认该临时文件路径后，关闭其外键约束并清空其中的应用表，保留 `django_migrations` 和 SQLite 内部表；不要对原数据库执行 flush 或清表。Django 的普通 flush 会重新生成权限，直接导入完整快照可能产生唯一约束冲突。
3. 使用仅作用于当前进程的 `DATABASE_URL` 指向临时 SQLite，运行 `uv run manage.py loaddata <导出文件>`。导入失败立即停止，保留原库和错误诊断；不要输出包含敏感字段的异常数据。
4. 对照导出文件中每个模型的记录数与临时库的 `_base_manager.count()`，并运行 SQLite `PRAGMA integrity_check`、`PRAGMA foreign_key_check` 和 Django `check`。验证迁移与模型兼容；仅记录数不代表所有字段逐项等价，也不覆盖 Django 管理范围外的表。
5. 切换前再次检查原库自备份后未改变，且无活动 SQLite WAL、SHM 或 journal；若发生变化或存在并发写入，停止而不覆盖。用同一文件系统上的原子替换将已验证的临时库切换为目标，保留原库备份。切换失败不得删除原库。切换后检查目标文件的实际访问控制，避免文件移动导致继承宽泛权限；按需收紧到用户、系统、管理员及使用开发数据库所需的 Codex 沙箱，并确认本地开发和检查仍可访问。使用实际默认数据库重复模型计数、完整性、外键和 `uv run manage.py check`。
6. 告知用户导入结果、源与目标类型、记录数、检查结果、原库备份位置，以及媒体文件未下载。数据库文件和导出快照含敏感数据；保留位置和访问权限须明确说明。Django fixture 覆盖的是 Django 可序列化模型数据，不宣称包含未受管理的数据库表或数据库原生对象。

该流程不改变本机配置密钥，也不向服务器写入。数据库复制可能带入服务端账户与签名、加密相关数据；不要在本地自动启动可能对外产生副作用的后台任务。
