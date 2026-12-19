# 合并前本机核验

`ops.review.gate` 只接受结构化元数据。没有 GitHub 客户端、凭据或写入操作。仓库范围固定为施工令指定的仓库，工作流与步骤名对应 `.github/workflows/ci.yml`。复测用例仅在本机构造输入。

```sh
python3 -B -m unittest discover -s tests -p 'test_review*.py' -v
```

## 受信调用层与证据

1. 用独立登记的明山账号 ID 和两个 App 的应用、安装、机器人账号 ID 构造 `Registry`。先用 `accepts` 筛选作者。无需获取议题、评论、PR 正文或显示名。
2. 按当前 PR 读取仓库、分支、最新 main、比较结果与生效规则集。比较结果中 `base` 和 `head` 分别为 main 和 PR 提交，`merge_base` 为两者共同祖先。只向核验器传入属于当前提交的完整最新检查集合，保留同名项。缺页时标记 `checks_complete=False`。
3. 对应当前检查读取工作流、作业和步骤状态。由受信调用层把作业引用的检查网址投影为 `check_run_id`。只把 `Run all tests` 的一行结果传给 `ci_receipt`，并附上该行所在运行、尝试和检查的实际 ID。
4. 用 `Basis.digest(commit, evidence, standard, revision=revision)` 绑定检出提交、证据、审查标准和派工登记版本。证据和标准用原始字节，版本取自 `Dispatcher.commit` 登记的同一次事件。`event_key` 必须与当时的事件号一致。保存 junshi 当时使用的依据及机器报告。报告仅有 `commit` 和布尔型 `passed` 两个字段。调用失败、无有效报告或无核准记录均不产生通过结论。依据变化时 `review_state` 返回 `stale`，原检查只由 junshi 置回未完成。以后即使恢复旧内容，也必须按新版本重审。
5. 每次读取用 `readback` 保存 `Readback(started_ns, finished_ns, requests)`。时刻来自同一台机器的单调时钟。请求记录是由“类别、响应编号”组成的元组序列，按类别记录所有分页。八类分别为 `pr`、`main`、`rules`、`comparison`、`checks`、`run`、`job` 和 `result`。由受信调用层从实际响应取得编号、核对完整性并保留原始对应关系。两次采集不能重叠或共用响应编号。
6. `evaluate` 只检查一份投影。`prepare(registry, snapshot, read_again, registrations=db)` 在独立读回前后，使用派工库的只读连接查询现行版本及内容摘要，连接不得停留在旧事务。只有两次结论和依据一致才返回 `MergeDraft`。本机保留其 `review_event`、`reads` 和 `writer_rerun`。最后一项只有重跑成功且触发账号为 dajiangjun 机器人时才为真。通用合并资格不单独证明大将军重跑验收通过。向合并接口仅提交 PR 编号和 `body` 中的 SHA。

本机无法由一组手工提供的字段自行证明其来自远端。实际请求、独立审查、旧检查撤回、重跑、规则集与合并结果均需对应远端回执。

输入投影样例见 `tests/test_review_gate.py` 的 `evidence`。其中除施工令指定的仓库和已约定的工作流标识外，身份、提交、运行和检查均为合成样本。
