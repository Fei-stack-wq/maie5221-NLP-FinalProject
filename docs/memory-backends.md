# 可切换的角色记忆后端

这是一层**隔离的、当前尚未接入运行时的**实验接口：它把“角色已批准知识的存储与召回”抽成一个可替换对象，用来验证 HL-Mem 是否可以作为另一种实现。当前 Studio、群聊、任务执行和提示词仍然只使用原来的 `Roles`，没有读取本页描述的接口。

## 边界

- `Roles` 继续负责：

  - 知识提议（`propose`）
  - 人工审核后的批准、拒绝、归档和恢复（`revise`）
  - 修订历史与 `knowledge.jsonl`

- 新接口只负责“已批准记录”的存储、召回和删除。它不自动批准模型写出的内容，不改变现有的注入预算，也不改变群组、角色或 `knowledge.jsonl` 的格式。
- `miniagent/studio.py`、`miniagent/team.py`、`miniagent/agent.py` 等运行时文件没有导入新模块。测试中会检查 `import miniagent.studio` 不会加载它们。

## 接口

定义在 `miniagent/memory_backend.py`：

```python
store = create_role_memory("jsonl", root=runs_dir)
store.remember("editor", {
    "id": "review-rule",
    "text": "数字结论必须能追溯到来源。",
    "scope": "general",
    "kind": "memory",
})
store.recall("editor", "来源", group="g-1", limit=25)
store.entries("editor", group="g-1")
store.forget("editor", "review-rule")
```

- `root` 是运行数据目录，其下是 `roles/<role>/knowledge.jsonl`，与现有 `Roles(runs_dir)` 的根目录含义一致。
- `scope="general"` 是该角色的可携带知识，可跨群和会话复用；`scope="group:<id>"` 只在对应群内可见，并始终与 `general` 一起参与筛选。
- `entries` 总是排除 `proposed`、`rejected` 和 `archived`。
- `remember` 只接受已经批准的记录；同一个 ID 重复写入是幂等的，修改文本会产生新修订，改变 `scope` 或 `kind` 会被拒绝。
- `forget` 将记录归档并返回是否实际改变。

切换时只改工厂参数：

```python
# 原来的 JSONL 视图
store = create_role_memory("jsonl", root=runs_dir)

# HL-Mem 实现，传入同一个 root 和服务地址
store = create_role_memory(
    "hl_mem",
    root=runs_dir,
    base_url="http://127.0.0.1:8200",
)
```

这是当前这层的“最小切换点”；真正把 `store` 注入 `Roles` 或 Studio 是下一阶段，不包含在这次改动中。

## 实现

### JSONL

`JsonlRoleMemoryStore` 是参考实现：直接用现有 `Roles` 的批准视图、历史和 `knowledge.jsonl`。它验证接口和切换方式，不新增第二份审批状态。

### HL-Mem

`HlMemRoleMemoryStore` 把本地 `knowledge.jsonl` 作为审批与可见性的权威记录：

1. 已批准记录写入 HL-Mem 的 `POST /v1/memories`，以 `Idempotency-Key` 避免重试重复。
2. 召回调用 `POST /v1/recall`，使用 `context_mode="packed"` 和有界 `token_budget`。
3. 召回结果按“命名空间 + 规范化文本”映射回本地批准记录；只返回本地仍然查得到的记录。
4. 返回结果携带的 HL-Mem Claim ID 保存在角色的 `hl_mem_links.json` 中；`forget` 据此尝试删除对应 Claim，失败不恢复本地可见性。
5. HL-Mem 不可用、超时或返回错误时，默认退回本地精确匹配；设置 `fallback=False` 可改为显式失败。
6. 命名空间由角色和 scope 派生，例如 `miniagent:editor:general`；原值超过 100 个字符时改为稳定摘要。HL-Mem 的 `namespace` 在单租户部署中只是相关性标签，不是权限边界。

有一个必须保留的边界：本地批准后写入 HL-Mem 失败，错误会向调用方返回，但本地批准记录已经存在；重试同一记录会复用相同的幂等键。HL-Mem 的写入抽取和召回索引可能不同步，因此刚写入后就召回时可能暂时走本地回退。

HL-Mem 的冲突归并、Episode、Policy 和反馈接口还没有进入这层契约；它目前只验证“批准知识写入 + 语义召回 + 删除”的切换路径。

### 本地 HL-Mem 核心

`miniagent/hl_mem_core.py` 提供一个独立的本地 SQLite 核心，用来实现 HL-Mem 博客中的核心模型，而不是只做“批准知识投影”。它不依赖网络或模型服务，也没有被运行时导入：

- 不可变 Event、带证据的 Claim、双时间（valid time / recorded time）和 supersede 历史。
- 写入前准入、精确/近似去重、受保护原子（数字、引号、路径、极性词）不被近似合并。
- 矛盾 Claim 生成冲突记录，可显式保留、撤回或并存；派生 Observation/Mental Model 会在源头失效时标脏。
- FTS5 词法通道 + 确定性离线向量通道的 RRF 混合召回；`recall_packet` 严格按 `token_budget` 组装上下文，装不下时返回 abstained。
- TTL、衰减、归档、物理删除与 tombstone；Episode → Trace → Reward → Policy 经验通道；反馈、审计和健康检查。

`miniagent/hl_mem_core_memory.py` 把上述核心包装成同样的 `RoleMemoryStore` 契约，供切换实验使用：

```python
store = create_role_memory("hl_mem_core", root=runs_dir)
# 等价写法："hl_mem_local"；未传 base_url/client 的 "hl_mem" 也走本地核心
```

它仍然只导出已批准的角色的知识；Episode/Policy 等能力在核心 API 上独立存在，当前没有接入 Studio 的工作流。切换仍只发生在调用工厂的地方，运行时文件没有修改。

核心模型参考 [大淘宝技术的 HL-Mem 博客](https://juejin.cn/post/7544276614728626230)，结构对照上游 [`lohr13/hl_mem` architecture.md](https://github.com/lohr13/hl_mem/blob/aa5d0688b886c03c17d88c80fb748ef31a339deb/docs/architecture.md)。这里没有复制上游源码；差异是本地 SQLite + FTS5、哈希离线向量（不是语义模型）、没有 HTTP/MCP 服务或模型抽取，经验通道提供本地接口但不接入工作室运行时。

本地核心的测试：

```sh
py -3.13 -m unittest tests.test_hl_mem_core -v
```

覆盖事件幂等、证据与敏感内容准入、去重、双时间历史、冲突解决、派生失效、混合召回与预算弃权、TTL/衰减、经验通道、tombstone 和角色后端切换。

## 上游参考

参考实现和 API 契约取自 [`lohr13/hl_mem`](https://github.com/lohr13/hl_mem)，提交 `aa5d0688b886c03c17d88c80fb748ef31a339deb`：

- [API 文档](https://github.com/lohr13/hl_mem/blob/aa5d0688b886c03c17d88c80fb748ef31a339deb/docs/api.md)
- [显式记忆写入](https://github.com/lohr13/hl_mem/blob/aa5d0688b886c03c17d88c80fb748ef31a339deb/src/hl_mem/api/schemas.py)
- [服务路由](https://github.com/lohr13/hl_mem/blob/aa5d0688b886c03c17d88c80fb748ef31a339deb/src/hl_mem/api/server.py)

该上游项目使用 Apache License 2.0；这里没有复制其服务代码，只按其 REST 契约编写适配器和隔离的测试。

## 测试

新增测试位于 `tests/test_role_memory_backends.py`：

```sh
py -3.13 -m unittest tests.test_role_memory_backends -v
```

测试使用本地线程内模拟 HL-Mem 服务，不依赖外部网络；覆盖两种后端的构造与切换、批准过滤、群组 scope、幂等写入、文本修订、HL-Mem 语义召回映射、删除、服务失败回退，以及“导入 Studio 不会加载新后端”。

本地核心测试见上节；它验证的是独立的 Event/Claim/Evidence、双时间、冲突、派生、混合召回、生命周期和经验通道，不改变运行时记忆。
