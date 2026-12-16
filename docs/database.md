# SQLite 业务库和迁移

主库默认位于项目的 `data/app.db`。应用和 Alembic 都读取进程环境变量 `FLOATTRIP_DB_PATH`。相对路径从工作目录解析，切换数据库时建议指定绝对路径。LangGraph 检查点、高德缓存和演示请求预算各自维护独立文件。

## 启动和升级

在项目根目录安装依赖。应用启动时 `init_db()` 自动执行 `upgrade head`，也可以在启动前手动升级。

```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m alembic upgrade head
.venv\Scripts\python.exe -m alembic current
.venv\Scripts\python.exe -m alembic check
```

首次升级前可用 SQLite 的在线备份接口制作一致的副本。以下示例针对默认路径，备份文件保存在系统临时目录，命令会输出具体位置。

```powershell
.venv\Scripts\python.exe -c "import sqlite3,tempfile,pathlib; p=pathlib.Path(tempfile.mkdtemp())/'app.db'; src=sqlite3.connect('file:data/app.db?mode=ro',uri=True); dst=sqlite3.connect(p); src.backup(dst); dst.close(); src.close(); print(p)"
```

版本 `0001` 支持空库及项目此前的无版本库。它会补齐历史字段，按需重建旧的任务类型约束，导入旧偏好，沿用原有逻辑清理已废弃的 `pending_modifications` 表。请勿直接执行 `stamp head` 跳过转换。迁移在专用连接上执行，提交前检查外键，遇到错误会回滚。不同旧库的原始结构各异，基线不支持降级到无版本状态。需要恢复时先停止服务，再使用备份副本。

## 新增字段

1. 在 `app/core/db_models.py` 修改模型。已发布的迁移保持不变。
2. 在已升级的开发库上运行以下命令，检查 `app/migrations/versions` 生成的脚本，补上数据回填、约束、索引和回滚步骤。SQLite 表重建时尤其要核对 CHECK 和外键删除规则。
3. 在空库和旧库副本上验证升级，并运行测试。

```powershell
.venv\Scripts\python.exe -m alembic revision --autogenerate -m "add itinerary field"
.venv\Scripts\python.exe -m alembic upgrade head
.venv\Scripts\python.exe -m alembic check
```

## 事务

使用 `with get_session() as session` 创建短生命周期的同步 Session。正常退出时提交，异常退出时回滚。组合多个操作时传递同一 Session。分配消息序号、领取任务等先读后写操作使用 `get_session(immediate=True)` 提前取得 SQLite 写锁。旧脚本及测试夹具仍可用 `get_conn()` 执行带位置参数的 SQL。

JSON 和带时区的时间沿用原有 TEXT 格式。模型的单列 TEXT 主键保留 SQLite 历史表声明的可空属性，业务代码始终提供主键值。
