# BATH CONTROL运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/hanger_tickets_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/platebath/overview` | 默认额度和样例处置 |
| `POST /api/platebath/run` | 用 `capacity` 和 `strategy` 调整派单，也可同时提供 `records` 与 `as_of` |
| `GET /api/platebath/stages/<环节>` | 样例的分环节核对，可传相同额度、策略 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

## 当班复测单签发

缺测单不再直接信任拟合期中位数。签发台会取拟合窗内各缺项的实测值，做笛卡尔组合，并用同一组完整读数重算特征、厚差树估计、校准区间和硬规则：

- 任一组合满足 `amps/area_dm > 4.4`：单据置为 `暂停/DENSITY_LIMIT`。
- 所有组合均需复测且工位用量相同：可按原额度、分区和测厚仪限制签发。
- 其余组合会改变处置或用量：置为 `待补测`，不预占工位。
- 补录只能写当班原单的六个量测字段；`outcome`、`result_day`、单号、工日和版次均拒绝写入。
- 每次补录后重算。处置和用量未变的已签发单保留原签发号并转为 `已上机`；变化的签发占位释放，余额可继续补派。
- 同一单号或同一 `Idempotency-Key` 重试不会重复占位。

Python 入口为 `platebath.retest_bench.signing.SigningDesk`：

```python
desk = SigningDesk(records, capacity=12, strategy='balanced')
desk.sign()
desk.supply('PL-1270', {'ph_tenth': 49})
desk.retry('PL-1257')
desk.basis('PL-1257')
```

HTTP 可使用 `POST /api/platebath/sign`、`POST /api/platebath/tickets/<单号>/supply`、`POST /api/platebath/tickets/<单号>/retry` 和 `GET /api/platebath/tickets/<单号>/basis`。响应中的 `desk_id` 可用于跨请求接续同一签发台；总览每行也附有 `签发依据`。

```sh
docker compose exec -T app python -m platebath.entry evaluate --input sample_data/hanger_tickets_sample.json --capacity 9
```

在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据。下载 JSON 可检视结果、对照原始资料摘要和模型特征版本。
