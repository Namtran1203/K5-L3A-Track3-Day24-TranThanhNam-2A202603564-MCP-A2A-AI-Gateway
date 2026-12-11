# Architecture Record · Day 24 · Track 3

Tài liệu này ghi nhận kiến trúc thực tế của hệ thống Multi-Agent điều tra khiếu nại thương mại điện tử L3A trong `src/student_agent/`.

## 1. System overview

Hệ thống điều tra từng hồ sơ `inputs/<case_id>.json` theo kiến trúc **Coordinator – Domain Specialists – Verifier** một chiều (DAG hữu hạn, không vòng lặp), chỉ truy xuất sự thật qua **MCP Evidence Gateway** (`ResilientGateway`) và ghi dấu vết quan sát được vào `traces/trace.jsonl`.

```mermaid
flowchart TB
    IN[/"inputs/<case_id>.json"/] --> CLI["cli.py: emit case_received"]
    CLI --> COORD["Coordinator (workflow.py)<br/>classify_complaint (LLMGateway + rule fallback)"]

    COORD -- "task_assigned: LOOKUP_ORDER" --> ORD["order-agent<br/>(agents_order_payment.py)"]
    ORD -- "OrderContext (handoff)" --> COORD

    COORD -- "order.found == false" --> MISS["insufficient_evidence draft"]
    COORD -- "canceled / unavailable / payment intent" --> PAY["payment-agent<br/>(agents_order_payment.py)"]
    COORD -- "refund / delivery / non-receipt" --> FULF["refund-agent & shipment-agent<br/>(agents_fulfillment.py)"]

    PAY & FULF --> POL["policy-agent<br/>get_policy(topic)"]
    ORD & PAY & FULF & POL <-->|"MCP call() + idempotency + retry"| RG["ResilientGateway (resilience.py)"]
    RG <-->|"Bearer MCP_API_KEY"| MCP["MCP Evidence Gateway (day24 mock-server)"]

    MISS & PAY & FULF & POL --> VER["verifier (verifier.py)<br/>cross-field invariants, no MCP access"]
    VER -- "verification_completed" --> OUT[/"outputs/<case_id>.json + case_finalized"/]
```

Tổ chức module trong `src/student_agent/`:
- `workflow.py`: hàm điều phối chính `solve_case(case, gateway, trace)`.
- `models.py`: bộ phân loại lời khiếu nại (`classify_complaint`), bộ ghi trace gắn kết bằng chứng (`AgentTracer`), cấu trúc bàn giao (`OrderContext`, `SpecialistResolution`) và hàm dựng output chuẩn schema (`build_case_output`).
- `agents_order_payment.py`: `order-agent`, `payment-agent` và `policy-agent` cho miền đơn hàng/thanh toán (`insufficient_evidence`, `canceled_order_paid`, `unavailable_order_paid`, `duplicate_charge`, `payment_mismatch`, `valid_split_payment`).
- `agents_fulfillment.py`: `refund-agent`, `shipment-agent` và bộ xử lý xung đột nguồn (`refund_pending`, `refund_failed`, `late_delivery_seller`, `late_delivery_logistics`, `unsupported_claim`, `data_conflicts`).
- `verifier.py`: `verifier` kiểm định bất biến chéo trước khi trả kết quả cho CLI.

## 2. Agent ownership

Mỗi actor chỉ được phép gọi đúng tập MCP tool thuộc miền nghiệp vụ của mình:

| Actor | Input | Trách nhiệm & Quyền gọi MCP tool | Output/handoff |
| --- | --- | --- | --- |
| `coordinator` | `case` (`case_id`, `referenced_order_ids`, `customer_message`) | Phân loại sơ bộ nhóm khiếu nại (`ComplaintCategory`), định tuyến tuần tự tới các specialist, hợp nhất bản nháp và chuyển qua `verifier`. **Không gọi MCP tool** (tuỳ chọn gọi `LLMGateway` kèm rule fallback). | Phát `task_assigned` tới từng specialist; chuyển bản nháp `day24-l3a-output-v2` cho `verifier`. |
| `order-agent` | `case_id`, `order_id` từ `referenced_order_ids[0]` | Kiểm tra sự tồn tại và trạng thái đơn hàng, tải danh sách item và thông tin seller khi đơn có item. **Tools được phép:** `get_order`, `get_order_items`, `get_seller` (không gọi `get_seller` khi `items == []`). | `OrderContext` + `handoff` (`ORDER_FOUND`, `ORDER_NOT_FOUND`, `MISSING_ORDER_REFERENCE`, `ORDER_ITEMS_LOADED`). |
| `payment-agent` | `OrderContext`, `case_id` | Đối chiếu các bản ghi `captured` với `expected_order_total_brl` (`price + freight_value`), phát hiện capture trùng `(authorization_id, payment_value)`, thu thừa hoặc chia nhiều lần thanh toán hợp lệ. **Tools được phép:** `get_payments`. | `SpecialistResolution` + `handoff` (`CANCELED_ORDER_PAID_CONFIRMED`, `UNAVAILABLE_ORDER_PAID_CONFIRMED`, `DUPLICATE_CAPTURE_DETECTED`, `PAYMENT_OVERCHARGE_DETECTED`, `VALID_SPLIT_PAYMENT_CONFIRMED`, `PAYMENTS_NORMAL_DELEGATE`). |
| `refund-agent` | `OrderContext`, `case_id`, `received_at` | Kiểm tra giao dịch hoàn tiền đã khởi tạo, đối chiếu trạng thái `pending` trong SLA hay `failed` do cổng thanh toán. **Tools được phép:** `get_refunds`. | `SpecialistResolution` + `handoff` (`REFUND_PENDING_WITHIN_SLA`, `REFUND_FAILED_DETECTED`, `NO_REFUND_RECORD`). |
| `shipment-agent` | `OrderContext`, `case_id` | Đối chiếu mốc giao hàng thực tế theo ngày lịch với `estimated_delivery_date`, so thời điểm `handed_to_carrier_at` (ngày + giờ) với `max(shipping_limit_date)` để quy trách nhiệm seller hay carrier, phát hiện lệch dữ liệu với `order`. **Tools được phép:** `get_shipment`. | `SpecialistResolution` kèm `data_conflicts` + `handoff` (`LATE_DELIVERY_SELLER`, `LATE_DELIVERY_LOGISTICS`, `DELIVERED_ON_TIME_UNSUPPORTED`). |
| `policy-agent` | `case_id`, `topic` | Truy vấn quy tắc hoàn tiền, SLA và độ ưu tiên nguồn dữ liệu. **Tools được phép:** `get_policy` (`topic` ∈ `{"refund", "payments", "late_delivery", "refund_sla", "data_sources"}`). | `policy_ref` + `policy_decided` + `handoff` (`POLICY_APPLIED_<TOPIC>`). |
| `verifier` | Bản nháp output + `AgentTracer.consumed_refs` | Kiểm tra chéo toán học, trạng thái, trách nhiệm seller, phạm vi bằng chứng và khoảng tin cậy; hạ cấp kết luận nếu vi phạm bất biến. **Không gọi MCP tool, không gọi LLM.** | Output cuối cùng + `verification_completed` (`PASS` hoặc `DOWNGRADED_<REASON>`). |

Các tool `get_customer` và `get_product` không được gọi mặc định để tránh trích dẫn dư miền không phục vụ kết luận (tránh giảm precision của điểm `evidence`).

## 3. Giao tiếp giữa các agent

- **Message envelope nội bộ:**
  - `Coordinator -> Order Agent`: `(case_id, referenced_order_ids)` → nhận lại `OrderContext(case_id, order_id, found, order_data, order_ref, items, items_ref, seller_records, seller_refs)`.
  - `Coordinator -> Domain Specialists`: `(case, order_ctx, intent: ComplaintCategory)` → nhận lại `SpecialistResolution(handled: bool, output: dict | None, decision_code: str)`.
  - `Coordinator -> Verifier`: `(case, draft_output, tracer)` → nhận lại `final_output: dict`.
- **Correlation theo `case_id`:** Mọi lời gọi `gateway.call(..., case_id=case_id)` và mọi sự kiện `AgentTracer` đều gắn cứng `case_id` của hồ sơ hiện tại. Khi kết thúc hồ sơ, `cli.py` gọi `gateway.forget_case(case_id)` để xoá sạch cache của case đó.
- **Điều kiện handoff & tránh vòng lặp:** Luồng điều phối là cây quyết định hữu hạn 5 bước (`classify_complaint` → `order-agent` → `agents_order_payment` → `agents_fulfillment` nếu `handled == False` → `verifier`). Không có agent nào tự gọi ngược lại agent trước đó; mỗi specialist chạy tối đa một lần cho mỗi case nên không thể xảy ra vòng lặp vô hạn.
- **Timeout & Bảo mật trace:** Mỗi lời gọi MCP bị chặn bởi `RetryPolicy.call_timeout = 60.0s`; LLM (nếu bật) bị chặn bởi `LLM_TIMEOUT_SECONDS = 120.0s`. `AgentTracer` chỉ ghi `event_type`, `actor`, `target`, `decision_code`, `tool_name`, `evidence_refs` và các thuộc tính trạng thái quan sát được — tuyệt đối không ghi prompt, dữ liệu cá nhân của khách hay chuỗi suy luận nội bộ.

## 4. Evidence lifecycle

1. **Xác thực hợp đồng MCP:** `EvidenceGateway.call()` kiểm tra mọi phản hồi từ server theo schema `contracts/schemas/mcp-evidence-response-v1.schema.json` (`schema_version = "day24-mcp-evidence-v1"`, `evidence_ref`, `result_hash`, `domain`, `data`). Phản hồi sai cấu trúc ném `ContractError` (`ValueError`) và bị phân loại là `ErrorKind.INVALID_RESPONSE` (không retry, không sử dụng).
2. **Idempotency & cô lập phạm vi case:** `ResilientGateway` tính khoá `idempotency_key(case_id, tool_name, arguments)` bằng SHA-256. Cùng một yêu cầu logic trong cùng `case_id` chỉ gọi server tối đa 1 lần thành công; các truy vấn trùng dùng lại bản sao sâu (`copy.deepcopy`) từ bộ nhớ đệm, và `forget_case(case_id)` xoá bộ nhớ đệm ngay sau khi ghi output của case.
3. **Ghi nhận tiêu thụ (`tool_result_consumed`) và ánh xạ vào output:** Chỉ khi một specialist thực sự dùng dữ liệu của phản hồi MCP để ra quyết định nghiệp vụ, specialist mới gọi `tracer.consume(actor, tool_name, evidence)`. Hàm này đồng thời phát sự kiện `tool_result_consumed` vào trace và lưu `evidence_ref` vào `tracer.consumed_refs`. Mảng `output["evidence_refs"]` chỉ chọn lọc các `evidence_ref` trực tiếp chứng minh kết luận của case đó.
4. **Bằng chứng của sự vắng mặt (`found=false`):** Khi `get_order` trả về `data.found == false`, phản hồi vẫn mang `evidence_ref` hợp lệ do server cấp và ghi audit. `order-agent` tiêu thụ chính `evidence_ref` này để kết luận `insufficient_evidence` thay vì để mảng `evidence_refs` rỗng hay suy đoán dữ liệu.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 (`"503 service unavailable, try again"`) | Có: tối đa 3 lần (`max_attempts=3`), exponential backoff `base_delay=0.5s`, `max_delay=8.0s`, `jitter=0.25`, `call_timeout=60.0s` (`resilience.py`) | Hết 3 lần vẫn lỗi thì ném `GatewayError(transient)`; `cli.py` bắt lỗi và ghi output an toàn `insufficient_evidence` (`confidence=0.2`, hoàn `0 BRL`) qua `fallback.py` | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Entity không tồn tại trong case (`data.found=false`) | Không (phản hồi MCP hợp lệ với `outcome="not_found"` trong audit) | `order-agent` bàn giao `ORDER_NOT_FOUND`; hệ thống trả `insufficient_evidence` / `needs_investigation` (`confidence=0.25`, hoàn `0 BRL`), trích dẫn chính `evidence_ref` đó | `handoff` (`ORDER_NOT_FOUND`), `verification_completed` (`PASS`) |
| Lỗi truy cập ngoài phạm vi case (`"... outside the scope of case ..."`) hoặc `not_found` exception | Không: phân loại `INVALID_REQUEST` / `NOT_FOUND` (`PERMANENT_KINDS`), lưu negative cache theo idempotency key | Không gọi lại server; rơi về fallback an toàn `insufficient_evidence`, hoàn `0 BRL` | `FALLBACK_TOOL_INVALID_REQUEST` / `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract (`ContractError` / JSON hỏng) | Không (`ErrorKind.INVALID_RESPONSE`) | Từ chối dữ liệu hỏng, hạ cấp về fallback `insufficient_evidence` | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng / sai category | Failover sang provider kế tiếp kèm `CircuitBreaker(threshold=3, cooldown=30s)` (`llm_gateway.py`) | Tự động gọi hàm luật tất định `classify_complaint_by_rules` (không cache kết quả fallback) | Không ghi prompt vào trace; luồng điều tra tiếp tục bình thường bằng rule fallback |
| Source conflict (`order.order_delivered_customer_date` ≠ `shipment.delivered_at`) | Không (đây là xung đột dữ liệu nghiệp vụ giữa 2 nguồn hợp lệ) | Gọi `get_policy(topic="data_sources")`, chọn nguồn được uỷ quyền (`shipment` ưu tiên hơn `order`), tính trễ hạn theo nguồn chuẩn và ghi bản ghi vào `output["data_conflicts"]` | `tool_result_consumed` (`get_policy`), `policy_decided` (`AUTHORITATIVE_SOURCE_SHIPMENT`) |
| Invalid specialist result (lệch tổng tiền hoàn, thiếu action, thừa ref chưa consume, lệch seller_id) | Không (lỗi logic nội bộ, retry không thay đổi kết quả) | `verifier.py` chặn kết quả sai, hạ cấp `case_status` xuống `"needs_investigation"`, đặt `confidence=0.2`, xoá `recommended_refund_brl=0.0` / `refund_lines=[]` và gắn `ESCALATE_TO_MANUAL_REVIEW` | `verification_completed`, `DOWNGRADED_<VIOLATION_CODE>` |

Kiểm thử offline không cần mạng: `day24 simulate` và `pytest -q`.

## 6. Verification invariants

Trước khi trả kết quả về `cli.py` để validate JSON Schema và phát `case_finalized`, `verify_case_output()` trong `src/student_agent/verifier.py` kiểm tra 6 bất biến tất định:

1. **Evidence ownership & trace linkage:** Mọi phần tử trong `output["evidence_refs"]` phải không trùng lặp và bắt buộc nằm trong tập `tracer.consumed_refs` (đã phát `tool_result_consumed` trong chính `case_id` hiện tại).
2. **Money totals consistency:** `round(sum(line["amount_brl"] for line in refund_lines), 2)` phải khớp với `round(recommended_refund_brl, 2)` trong sai số `<= 0.01 BRL`, và mọi số tiền `>= 0`.
3. **Status / refund / action consistency:**
   - Nếu `case_status == "no_action"` thì `recommended_refund_brl == 0.0` và `refund_lines == []`.
   - Nếu `case_status == "action_required"` thì `resolution_actions` phải có ít nhất 1 mã hành động không trùng lặp.
4. **Insufficient-evidence safety:** Nếu `primary_issue == "insufficient_evidence"` thì bắt buộc `recommended_refund_brl == 0.0`, `refund_lines == []` và `confidence <= 0.5`.
5. **Seller responsibility consistency:** Nếu `root_cause_analysis.responsible_parties` có phần tử `party_type == "seller"`, giá trị `party_id` của phần tử đó phải thuộc `affected_entities.seller_ids`.
6. **Confidence bounds & schema conformance:** `0.0 <= assessment.confidence <= 1.0`; sau khi `verifier` trả kết quả, `cli.py` kiểm tra toàn bộ cấu trúc với `contracts/schemas/l3a-output-v2.schema.json`.

Nếu bất kỳ bất biến nào bị vi phạm, `verifier` không sửa số liệu phỏng đoán mà hạ cấp hồ sơ về `needs_investigation` với `recommended_refund_brl = 0.0` và ghi mã `DOWNGRADED_<VIOLATION>` vào trace.

## 7. Reproducibility

- **Môi trường & Dependencies:** Python `3.12` (tương thích `>=3.11`), ghim phiên bản trong `pyproject.toml` (`mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `python-dotenv>=1.1,<2`).
- **Cấu hình LLM & Tính tất định:** Mặc định `LLM_PROVIDER=""` (chế độ 100% deterministic rule-based trong `classify_complaint_by_rules` và suy luận nghiệp vụ hoàn toàn dựa trên MCP evidence, không phụ thuộc nhiễu sinh văn bản). Khi bật `LLM_PROVIDER=anthropic`, LLM chỉ dùng để phân nhóm sơ bộ lời khiếu nại và luôn có `classify_complaint_by_rules` làm fallback.
- **Concurrency & Retry config:** `cli.py` xử lý tuần tự 100 case theo thứ tự trong `case-set.json` (concurrency = 1 case tại một thời điểm) với `RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=8.0, jitter=0.25, call_timeout=60.0)`.
- **Quy trình tái lập kết quả (không lưu API key trong repo):**
  ```sh
  source .venv/bin/activate
  sh scripts/download_data.sh
  pytest -q
  day24 simulate
  day24 mock-server                       # terminal 1 (fault-rate = 0.0)
  day24 run --note "final"                # terminal 2
  day24 validate
  day24 package
  day24 verify --mssv <MSSV>
  ```
