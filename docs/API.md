# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 退修来源建议

复核入口 `observation-review-queue` 的响应额外携带 `revision_advice`（以及同义的
`recommendation`、`revision_sources`、`source_revision` 键），与独立动作
`revision-source-advice` 一次调用返回同一份裁决；动作响应的同名信封键指向同一结果体。
`revision-source-recommendation`、`source-revision-advice`、`revision-advice`、
`recommend-revision-sources`、`review-revision-sources` 都是同一实现的入口别名；
领域层入口为 `service.domain.revision.build_advice(db, data)`（
`service.domain.revision_sources` 与 `service.domain.source_revision` 为等价再导出）。

请求体全部可选：

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `region` | string | 全部地区 | 按记录载荷中的地区归一化值过滤，如 `River East` 对应 `river-east` |
| `min_samples` | integer | `5` | 占据唯一主来源所需的最少当前样本（页）数，范围 1–200 |
| `confidence_level` | number | `0.95` | 误差区间置信水平，范围 [0.5, 0.9999) |

证据边界固定为当前有效发布（当前版本 `published_record` 经其拥有 packet 关联
`intake.source`）与未结撤下（无对应 `clear-evidence` 的 `flag-evidence` 事件）。
每条记录在当前发布中只计一次，并跟随当前拥有它的来源；同一记录改由另一来源提交后，
旧来源不再计入。晚到的核对记录在下次调用时即时进入；证据不变时重试结果（含主备）
逐字段一致，查询本身不写入任何业务记录。

响应要点：

```json
{
  "status": "ruled",
  "version": 3,
  "incident_sequence": 8,
  "region": "hedong",
  "confidence_level": 0.95,
  "min_sample_size": 5,
  "source_count": 12,
  "primary_source": "heavy-transcriber",
  "alternative_source": "tiny-transcriber",
  "primary": {
    "source": "heavy-transcriber",
    "sample_count": 10,
    "error_count": 6,
    "error_rate": 0.6,
    "error_fraction": "6/10",
    "sample_sufficient": true,
    "latest_check_sequence": 7,
    "error_range": {
      "method": "wilson_score",
      "confidence_level": 0.95,
      "z": 1.959963984540054,
      "lower": 0.3126737697,
      "upper": 0.8318196703,
      "counts": {"errors": 6, "samples": 10}
    }
  },
  "alternative": { "...": "同样结构；样本不足时 sample_sufficient=false" },
  "sources": ["按裁决顺序排列的全部来源统计"],
  "adjudication": { "status": "ruled", "sample_gate": { "...": "..." } }
}
```

裁决是对整理组（尽早退修刚出错的来源）与档案组（样本不足不得占据唯一主位）的一次
确定性取舍：主来源仅限 `sample_count >= min_sample_size` 且存在未结错误的来源，
按 Wilson 得分区间下界（保守误差证据，避免“两页错一页”的原始比率冲到首位）降序；
平手依次按最近未结核对序号（新鲜度）、错误页数、来源名排序。备选为其余最强的可退修
来源，不受样本门槛限制。误差范围使用 Wilson 区间，`counts`、`z` 与公式字段使区间
可由复核人独立重算；`status` 还可能是 `primary_blocked_by_sample_gate`、
`no_open_errors` 或 `no_publication`，此时 `primary` 为 `null`。

性能目标：同一地区 12 个转写源在本机 SQLite 上通常为数毫秒级（测试阈值 900 ms）。

