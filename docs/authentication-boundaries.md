# 账号准入与认证边界

公开注册使用专门的输入模型，只允许学生和教师角色，与现有注册页面一致。管理员由受控的运维流程配置；已有管理员、教师、学生记录不因此修改。账号权限始终来自当前数据库记录，JWT 中的额外角色声明不能提升权限。

新注册验证用户名、邮箱和姓名的数据库长度，并拒绝空白名称、无效 UTF-8 和 NUL。新密码至少六个字符、至多 72 个 UTF-8 字节，防止 bcrypt 静默截断。登录继续兼容历史短密码和超长密码；既有 bcrypt 的截断语义需在未来密码迁移中单独处理，本轮不重新哈希或修改历史密码。

认证路由的校验响应保留 `detail[].type/loc/msg`，移除可能包含密码或整个请求体的 `input` 和上下文。错误密码、不存在及停用账号返回相同的 401 文案。认证依赖要求有效签名、过期时间和 ASCII 正整数用户 ID；异常声明类型统一返回 401，随后重新读取用户及启用状态。停用后的旧令牌无法再通过下一次请求认证；已经执行中的请求不承诺被中途撤销。

bcrypt 使用 Starlette 的工作线程。注册在首次数据库查询之前哈希密码；登录读取凭据后提交只读事务释放连接，再执行密码核验，之后刷新账号，重新检查停用和密码变更。数据库唯一索引负责最终注册准入；预查询只改善普通冲突的反馈。并发唯一冲突回滚后返回原有 400，其他数据库错误继续传播，不伪装成重复账号。

2026-12-06 验证：普通后端测试 297 项通过，其中新增 43 项认证测试；真实 PostgreSQL 新增四项回归通过，分别验证用户名/邮箱并发冲突、密码核验期间连接释放，以及同期停用/修改密码拒绝陈旧登录。关系测试使用真实 ASGI、bcrypt 与独立测试签名密钥；PostgreSQL 用随机 schema，不读写业务账号。测试不调用外部模型。

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'backend')
python -m pytest backend/tests/test_auth_identity_boundaries.py -q
$env:EDUAI_TEST_POSTGRES = '1'
python -m pytest backend/integration/test_auth_registration_concurrency.py -q
```

本轮未加入登录限流、密码重置、跨设备会话撤销或外部身份提供者。工作线程能释放事件循环，但不构成抗暴力破解措施。平台嵌入令牌的用途和课程范围限制仍属后续独立切片。SSE 断流和连接资源的改进见：[聊天流生命周期](chat-stream-lifecycle.md)。

设计依据：[OWASP 字段白名单与专用输入模型](https://cheatsheetseries.owasp.org/cheatsheets/Mass_Assignment_Cheat_Sheet.html)、[OWASP 统一认证错误](https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html)。
