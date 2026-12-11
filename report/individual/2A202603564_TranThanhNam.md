# Báo cáo Day 24 · Track 3 · Trần Thanh Nam · 2A202603564

Fork: https://github.com/Namtran1203/K5-L3A-Track3-Day24-TranThanhNam-2A202603564-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `78aeda8` (`78aeda8bd34a01daa3f125d2e54b0f7a5f101403`, commit lúc `2026-12-11T23:15:47+07:00` / `16:15:47Z`, trước lần chạy `fault=0` đầu tiên lúc `16:16:07Z`).

Cơ sở tính toán trước khi chạy thí nghiệm: ở lần chạy kiểm thử phát triển (`--note "dev"`, chưa tiêm lỗi), hệ thống thực hiện `N = 361` lời gọi logic (`requests = 361`, `cache_hits = 0`) cho 100 hồ sơ (trung bình `3.61` lời gọi MCP/case). `ResilientGateway` cấu hình `RetryPolicy(max_attempts=3)`, nghĩa là mỗi lời gọi MCP được thử tối đa 3 lần (tối đa **2 lần retry** sau lần gọi đầu). Với xác suất lỗi độc lập `F` trên từng lần chạm server:
- Kỳ vọng số lần retry trên mỗi request là `F + F^2`, suy ra tổng `retries` kỳ vọng xấp xỉ `361 * (F + F^2)` (giảm nhẹ ở các case bị ngắt sớm do fallback).
- Một request chỉ thất bại hoàn toàn (`GatewayError(transient)`) khi cả 3 lần thử liên tiếp đều gặp lỗi 503, xác suất `F^3`. Khi một lời gọi bắt buộc ném `GatewayError`, `cli.py` chuyển hồ sơ đó sang `fallback_cases` (`insufficient_evidence`). Kỳ vọng số lỗi không cứu được xấp xỉ `361 * F^3`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Xác suất tiêm lỗi `F = 0`: cả 361 lời gọi MCP đều thành công ngay ở `attempt = 1`, không kích hoạt backoff retry và không có `GatewayError`, nên `server_calls = requests = 361`, `retries = 0`, `fallback_cases = 0`. |
| `fault=0.05` | `15 – 23` (kỳ vọng ~`19`) | `0` (xác suất ~95.6% là `0`, tối đa `1`) | Với `F = 0.05`, kỳ vọng số retry là `361 * (0.05 + 0.05^2) = 18.95`. Xác suất một request thất bại cả 3 lần liên tiếp chỉ là `0.05^3 = 0.000125` (0.0125%), nên kỳ vọng số lỗi vượt ngưỡng trên 361 request là `361 * 0.000125 ≈ 0.045` — retry 3 lần gần như che kín hoàn toàn mức lỗi 5%. |
| `fault=0.2` | `75 – 98` (kỳ vọng ~`86`) | `2 – 4` (kỳ vọng ~`3`) | Với `F = 0.2`, kỳ vọng số retry là `361 * (0.2 + 0.2^2) = 86.64` (trừ vài lời gọi phía sau của case đã gãy sớm). Xác suất 3 lần 503 liên tiếp tăng lên `0.2^3 = 0.008` (0.8%/request), nên trên ~361 request kỳ vọng `361 * 0.008 ≈ 2.89` request chạm trần `max_attempts=3` và rơi về fallback `insufficient_evidence`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- **Ở hai điều kiện `fault=0` và `fault=0.05`:** Số đo thực tế khớp hoàn toàn với dự đoán (`fault=0` ghi nhận `retries = 0`, `fallback_cases = 0`; `fault=0.05` ghi nhận `retries = 16` nằm trong khoảng dự đoán `15 – 23` và `fallback_cases = 0`).
- **Ở điều kiện `fault=0.2`:** Số đo thực tế ghi nhận `retries = 70` (thấp hơn khoảng dự đoán `75 – 98` là `5` lần retry so với cận dưới) và `fallback_cases = 0` (thấp hơn dự đoán `2 – 4` case). Sai lệch này xuất phát từ **hai cơ chế xác suất trên cỡ mẫu hữu hạn**:
  1. **Phương sai mẫu nhị thức (Binomial sampling variance) của bộ sinh lỗi ngẫu nhiên không cố định seed:** Trong `EvidenceService.__init__`, khi chạy `day24 mock-server --fault-rate 0.2`, `random.Random(None)` lấy seed ngẫu nhiên từ hệ thống. Trên `server_calls = 431` ở điều kiện `fault=0.2`, số lần lỗi 503 thực tế được tiêm là `70` lần, tương ứng tần suất thực nghiệm `70 / 431 = 16.24%` (so với kỳ vọng lý thuyết `431 * 0.20 = 86.2` lỗi và độ lệch chuẩn `sqrt(431 * 0.2 * 0.8) = 8.30`, mức `70` nằm trong khoảng dao động tự nhiên `-1.95 * sigma`).
  2. **Điều kiện chuỗi 3 lỗi liên tiếp để kích hoạt fallback:** Cơ chế `_call_with_retry` trong `resilience.py` chỉ ném `GatewayError(transient)` khi **cùng một request** gặp 503 ở cả 3 lần thử liên tiếp (`attempt = 1, 2, 3`). Với tần suất lỗi thực nghiệm `0.1624` của phiên chạy `fault=0.2`, xác suất một request trượt cả 3 lần chỉ còn `0.1624^3 = 0.00428`, dẫn tới xác suất toàn bộ `361` request không có chuỗi 3 lỗi liên tiếp nào là `(1 - 0.00428)^361 = 21.3%` (ngay cả với `F = 0.20` lý thuyết, xác suất `fallback_cases = 0` vẫn là `(1 - 0.008)^361 = 5.5%`). Toàn bộ `70` lỗi 503 thực tế chỉ xuất hiện thành chuỗi dài tối đa 1–2 lần liên tiếp trên cùng một request nên đều được `ResilientGateway` phục hồi trọn vẹn.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `workflow_sha`, `requests`, `server_calls`, `retries`, `failures`, `fallback_cases`):

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `c6763bd51be0` | `361` | `361` | `0` | `0` | `0` |
| `fault=0.05` | `c6763bd51be0` | `361` | `377` | `16` | `0` | `0` |
| `fault=0.2` | `c6763bd51be0` | `361` | `431` | `70` | `0` | `0` |
| `final` (`fault=0`) | `c6763bd51be0` | `361` | `361` | `0` | `0` | `0` |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?**
  - Ở điều kiện `fault=0.05`, metric `retries` tăng từ `0` (ở `fault=0`) lên `16`, trong khi `failures = 0` và `fallback_cases = 0`: cơ chế retry tối đa 3 lần (`max_attempts = 3`) che được `100%` (`16/16`) lỗi 503 tạm thời với dư địa an toàn rất lớn vì kỳ vọng số lỗi lọt qua 3 lần thử chỉ là `361 * 0.05^3 = 0.045` request.
  - Ở điều kiện `fault=0.2`, metric `retries` tăng lên `70` (gấp `4.375` lần metric `retries = 16` ở `fault=0.05`). Trong lần chạy thực nghiệm này, retry vẫn che được `70/70` lỗi 503 (`failures = 0`, `fallback_cases = 0`), nhưng về mặt xác suất lý thuyết thì `fault=0.2` chính là vùng ngưỡng mà retry 3 lần bắt đầu không còn che kín hoàn toàn: kỳ vọng số request thất bại cả 3 lần trên 361 request đạt `361 * F^3 >= 1.0` kể từ mức `F >= (1 / 361)^(1/3) ≈ 0.140` (`14%`), và đạt kỳ vọng `2.89` lỗi ở `F = 0.20`.
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?**
  - Trong `ResilientGateway.call()`, metric `requests` chỉ đếm số lời gọi logic từ phía agent (cố định `requests = 361` ở cả 3 điều kiện `fault=0`, `fault=0.05` và `fault=0.2`), còn metric `server_calls` trong `_call_with_retry()` tăng lên mỗi khi một lần thử thực sự được gửi qua HTTP tới MCP server. Với `cache_hits = 0` và `failures = 0`, ta luôn có đẳng thức `server_calls - requests = retries`:
    - Ở điều kiện `fault=0`: `server_calls = 361` bằng đúng `requests = 361` (chênh lệch `0`, `retries = 0`).
    - Ở điều kiện `fault=0.05`: `server_calls = 377` lớn hơn `requests = 361` đúng **`16` lời gọi** (bằng chính `retries = 16`, tương đương mức tăng `+4.43%` số lượt gọi server so với `server_calls = 361` ở `fault=0`).
    - Ở điều kiện `fault=0.2`: `server_calls = 431` lớn hơn `requests = 361` đúng **`70` lời gọi** (bằng chính `retries = 70`, tương đương mức tăng `+19.39%` số lượt gọi server so với `server_calls = 361` ở `fault=0` và nhiều hơn `+54` lời gọi so với `server_calls = 377` ở `fault=0.05`).
- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?**
  - Trong phiên chạy `fault=0.2` ghi tại `results/runs.csv`, không có case nào bị rơi vào fallback (`fallback_cases = 0`, danh sách `[]`), nên cả 100 case đều giữ nguyên kết luận nghiệp vụ như ở điều kiện `fault=0`.
  - Tuy nhiên, nếu một case gặp đúng chuỗi 3 lần lỗi 503 liên tiếp trên cùng một tool (như được kiểm chứng tất định ở kịch bản `full_outage` của `day24 simulate`, nơi `resilient` chuyển sang `outcome = FALLBACK` sau `server_calls = 4, retries = 2`), `_call_with_retry()` sẽ ném `GatewayError(ErrorKind.TRANSIENT)` ra ngoài `solve_case`. Khi đó `cli.py` ghi đè output của case bằng `insufficient_evidence_output()`: hạ `primary_issue` về `"insufficient_evidence"`, `case_status` về `"needs_investigation"`, `confidence = 0.2`, xoá `recommended_refund_brl = 0` và `evidence_refs = []`, đồng thời trace chỉ có `FALLBACK_TOOL_TRANSIENT` mà thiếu các bước handoff phía sau. Hệ quả là toàn bộ lần chạy 100 case không bị crash dây chuyền, nhưng riêng case bị fallback đó sẽ mất bằng chứng bắt buộc (`missing_required_evidence`) và sai kết luận hoàn tiền so với điều kiện `fault=0` — đây là lý do bài nộp đã được chạy chốt lại ở điều kiện `final` (`fault=0`, `fallback_cases = 0`).

## 2. Naive so với resilient (`day24 simulate`)

Bảng kết quả chạy lệnh `day24 simulate` (so sánh đường chạy `naive` gọi trực tiếp gateway với đường chạy `resilient` bọc qua `ResilientGateway` + `fallback.py` + `LLMGateway`):

| `scenario` | `naive` outcome | `naive` `server_calls` | `resilient` outcome | `resilient` `server_calls` | `resilient` `retries` | `resilient` `dedup` | `resilient` `llm` | `detail` |
|---|---|---:|---|---:|---:|---:|---|---|
| `happy_path` | `OK` | `4` | `OK` | `4` | `0` | `0` | `-` | Không có lỗi |
| `transient_timeout` | `CRASH` | `2` | `OK` | `3` | `1` | `0` | `-` | `naive: TimeoutError: MCP tool get_payments timed out` |
| `server_503_twice` | `CRASH` | `1` | `OK` | `4` | `2` | `0` | `-` | `naive: RuntimeError: MCP tool get_order failed: 503 service unavailable` |
| `hung_call` | `OK` | `2` | `OK` | `3` | `1` | `0` | `-` | `resilient` cắt treo ở `call_timeout=0.2s` rồi retry |
| `full_outage` | `CRASH` | `2` | `FALLBACK` | `4` | `2` | `0` | `-` | `transient -> insufficient_evidence` |
| `not_found` | `CRASH` | `1` | `FALLBACK` | `1` | `0` | `0` | `-` | `not_found -> insufficient_evidence` (không retry) |
| `bad_response` | `CRASH` | `2` | `FALLBACK` | `2` | `0` | `0` | `-` | `invalid_response -> insufficient_evidence` |
| `duplicate_calls` | `OK` | `5` | `OK` | `2` | `0` | `3` | `-` | Gộp 2 lời gọi song song + 1 lời gọi tuần tự trùng |
| `llm_primary_down` | `CRASH` | `1` | `OK` | `1` | `0` | `0` | `secondary` | `naive: LLMError: overloaded` |
| `llm_bad_json` | `CRASH` | `1` | `OK` | `1` | `0` | `0` | `secondary` | `naive: ValueError: no JSON object in response` |
| `llm_all_down` | `CRASH` | `1` | `FALLBACK` | `1` | `0` | `0` | `rule_fallback` | `LLM down -> rule` |

Phân tích kịch bản `naive` bị crash và gọi trùng cùng cơ chế sửa trong `src/student_agent/resilience.py`:

1. **Kịch bản crash `server_503_twice`:** Ở chế độ `naive`, ngay lần đầu `get_order` trả `RuntimeError("MCP tool get_order failed: 503 service unavailable")`, tiến trình dừng đột ngột (`outcome = CRASH` tại `server_calls = 1`). Ở chế độ `resilient`, hàm `classify(exc)` trong `resilience.py` đối chiếu thông báo lỗi với `TRANSIENT_MARKERS` (`"503"`, `"unavailable"`) để gán nhãn `ErrorKind.TRANSIENT`; sau đó `_call_with_retry()` thực hiện exponential backoff có jitter (`RetryPolicy.delay`) tối đa `max_attempts = 3` lần. Sau `retries = 2` lần thử lại thành công ở lần gọi thứ 3 (cộng thêm 1 lần gọi `get_payments`), chế độ `resilient` đạt `outcome = OK` với `server_calls = 4` thay vì `CRASH` ở `server_calls = 1` như `naive`.
2. **Kịch bản gọi trùng `duplicate_calls`:** Khi 3 agent gọi `get_order` song song rồi gọi lại lần thứ 4 tuần tự (cộng 1 lần gọi `get_payments`), chế độ `naive` gửi đủ `server_calls = 5` lên server (làm sinh thêm 3 bản ghi audit và 3 `evidence_ref` dư thừa). Ở chế độ `resilient`, `ResilientGateway.call()` chuẩn hoá `(case_id, tool_name, arguments)` bằng SHA-256 qua `idempotency_key()`: 2 lời gọi song song đến sau dùng chung `asyncio.Future` trong `self._inflight[key]` (qua `asyncio.shield(pending)`, tăng `inflight_joins = 2`), và lời gọi tuần tự thứ 4 đọc bản sao `copy.deepcopy` từ `self._results[key]` (tăng `cache_hits = 1`). Kết quả là ở kịch bản `duplicate_calls`, chế độ `resilient` giảm metric `server_calls` từ `5` (của `naive`) xuống còn `2` (`dedup = 3`, tiết kiệm `60%` lượt gọi server).

## 3. Phân tích 3 case

Dữ liệu và `evidence_ref` dưới đây trích trực tiếp từ lần chạy `final` (`fault=0`) đã đóng gói trong `submission/submission.zip`.

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- **Lời khách khiếu nại (`inputs/L3A_MOCK_007.json`):** *"I paid for order `17730abfa8d9d28e57620c6e99043790` and never heard back. What happened?"* (`customer_id: null`, kênh `chat`).
- **Luồng phối hợp agent và MCP evidence:**
  1. `coordinator` phân loại lời khiếu nại rồi giao `LOOKUP_ORDER` cho `order-agent`.
  2. `order-agent` gọi `get_order(case_id="L3A_MOCK_007", order_id="17730abfa8d9d28e57620c6e99043790")`. Server trả về `{"order_id": "17730abfa8d9d28e57620c6e99043790", "found": false}` kèm `warnings: ["entity not found in source system"]` và cấp `evidence_ref = "ev_MOCK_d-hrtd7xG_fjseQUUPquPLSMeHlblozb"`.
  3. `order-agent` ghi `tool_result_consumed` cho `ev_MOCK_d-hrtd7xG_fjseQUUPquPLSMeHlblozb` và phát `handoff` (`ORDER_NOT_FOUND`) về `coordinator`. Hệ thống dừng mở rộng sang `payment-agent` hay `shipment-agent` để không trích dẫn dư các miền rỗng.
  4. `verifier` kiểm tra bất biến `insufficient_evidence` (hoàn `0 BRL`, `confidence <= 0.5`, ref đã consume) và phát `verification_completed` (`PASS`).
- **Kết luận và lý giải:** `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.25`, `recommended_refund_brl = 0 BRL`, `responsible_parties = [{"party_type": "unknown", "party_id": null}]`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`, trích dẫn đúng `["ev_MOCK_d-hrtd7xG_fjseQUUPquPLSMeHlblozb"]`. Đây là `insufficient_evidence` chứ không phải `unsupported_claim` vì hệ thống **không có bản ghi đơn hàng gốc** (`found = false` là bằng chứng của sự vắng mặt — có thể khách gõ sai mã đơn hoặc đơn ở cổng thanh toán ngoài chưa đồng bộ), khác với `unsupported_claim` là khi đơn hàng tồn tại thật và bằng chứng giao hàng bác bỏ lời khai của khách.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_021`

- **Lời khách khiếu nại (`inputs/L3A_MOCK_021.json`):** *"Order `be8e82214fcaada34c6b645f54e20737` arrived 22 days late. I want compensation."*
- **Luồng phối hợp agent và MCP evidence:**
  1. `order-agent` gọi `get_order` (`ev_MOCK_Vkzfy8rytdTBhzgvBjk1sii8uBHVIRtK`): đơn có trạng thái `"delivered"`, `order_estimated_delivery_date = "2017-12-18 00:00:00"`, nhưng `order_delivered_customer_date = "2018-01-08 17:35:24"` (trễ 21 ngày theo bản ghi `order`).
  2. `shipment-agent` gọi `get_shipment` (`ev_MOCK_y2fEnozoOUgfIuGljVqvNMYGNRCau1bY`): hãng vận chuyển `carrier_loggi` (`shp_e7b02ba14ca27a5b`) ghi nhận `handed_to_carrier_at = "2017-11-29 18:59:01"`, `estimated_delivery_date = "2017-12-18 00:00:00"`, và **`delivered_at = "2018-01-09 19:35:24"`** (trễ 22 ngày — lệch hơn 26 giờ và lệch 1 ngày lịch so với trường `order_delivered_customer_date` của `order`).
  3. Phát hiện xung đột giữa hai nguồn trên trường `delivered_at`, `policy-agent` gọi `get_policy(topic="data_sources")` (`ev_MOCK_sPK3Vewmchu88Z9K4eMrGH6iNpLhEpEf`), nhận quy tắc *"Carrier tracking (shipment) is authoritative over the order record"*, chọn `"shipment"` làm nguồn chuẩn và ghi vào `data_conflicts`: `{"field": "delivered_at", "sources": ["order", "shipment"], "selected_source": "shipment", "resolution_code": "SHIPMENT_AUTHORITATIVE_PER_POLICY"}`.
  4. Vì ngày lịch giao thực tế `2018-01-09 > 2017-12-18` (đơn giao trễ), `order-agent` gọi `get_order_items` (`ev_MOCK_p-xsB6vaKIDWsjEF6uObg1eVZ8DqIge3`), lấy item `be8e82214fcaada34c6b645f54e20737#1` của seller `f214d28e8d8e3ef068748498ccc2f813` với `shipping_limit_date = "2017-12-04 03:31:44"` và `freight_value = 14.1 BRL`.
  5. Đối chiếu cả ngày và giờ mốc bàn giao: `handed_to_carrier_at` (`2017-11-29 18:59:01`) sớm hơn `shipping_limit_date` (`2017-12-04 03:31:44`) gần 4 ngày 8 giờ, chứng tỏ seller bàn giao đúng hạn và lỗi trễ thuộc về hãng vận chuyển. `policy-agent` gọi `get_policy(topic="late_delivery")` (`ev_MOCK_DRzA61T7ZkZSQvL5wgTElG8melRDO9hj`) để xác định mức bồi thường bằng tổng phí vận chuyển.
- **Kết luận:** `primary_issue = "late_delivery_logistics"`, `case_status = "action_required"`, `confidence = 0.95`, `responsible_parties = [{"party_type": "logistics_provider", "party_id": "carrier_loggi"}]`, hoàn phí ship `recommended_refund_brl = 14.1 BRL` (`entity_id = "be8e82214fcaada34c6b645f54e20737"`), `resolution_actions = ["REFUND_SHIPPING_FREIGHT"]`, trích dẫn đủ 5 `evidence_refs` đã tiêu thụ.

### 3.3 Một case khó / không chắc chắn hoàn toàn về quy trách nhiệm cá thể: `L3A_MOCK_022`

- **Lời khách khiếu nại (`inputs/L3A_MOCK_022.json`):** *"Order `e6b23db78d4473c921fb9315e04b5c0f` arrived 11 days late. I want compensation."*
- **Dữ liệu bằng chứng thu được qua MCP:**
  - `get_order` (`ev_MOCK_aHdeJmIT9fV7GgSnxKVJgYQUo9oGOZxQ`) và `get_shipment` (`ev_MOCK_OSq0uRXgaVAzADykwVQBMIjmWMx5SLGT`) có xung đột trên `delivered_at` (`2017-05-17 09:30:02` ở `order` so với `2017-05-18 18:30:02` ở `shipment` `shp_11877dc23be99ccb`). Áp dụng `get_policy(topic="data_sources")` (`ev_MOCK_hZxbqOvjPPbu0F4Zcir8S82dvfcyPhG0`), ngày giao chuẩn là `2017-05-18`, trễ 6 ngày lịch so với `estimated_delivery_date = "2017-05-12"` (khách phóng đại thành 11 ngày).
  - `get_order_items` (`ev_MOCK_PdE2xoLofoESY6ECHUgU9rCJT4ZlnozU`) trả về **2 item thuộc 2 seller hoàn toàn khác nhau**:
    - Item `#1`: `seller_id = "c1d1ebb4745cc43cb6f05e9c8a705c9a"`, `shipping_limit_date = "2017-04-26 21:01:54"`, `freight_value = 19.21 BRL`.
    - Item `#2`: `seller_id = "cac4c8e7b1ca6252d8f20b2fc1a2e4af"`, `shipping_limit_date = "2017-04-26 21:01:54"`, `freight_value = 13.44 BRL`.
  - Bản ghi vận đơn cấp đơn hàng (`get_shipment`) chỉ ghi **một mốc bàn giao chung duy nhất** `handed_to_carrier_at = "2017-05-04 11:36:47"` (muộn hơn 7 ngày 14 giờ so với hạn chót `2017-04-26 21:01:54`).
- **Vì sao case này không chắc chắn 100% và hướng cải tiến:**
  - Theo luật `get_policy(topic="late_delivery")` (`ev_MOCK_XD4o8UQ-0opgz7DUm99uH75EwYxvmzRL`), kết luận `primary_issue = "late_delivery_seller"` và tổng tiền hoàn phí ship `recommended_refund_brl = 19.21 + 13.44 = 32.65 BRL` là chắc chắn. Tuy nhiên, vì schema vận đơn gộp của Olist chỉ lưu một trường `handed_to_carrier_at` cho cả `order_id` thay vì tách vận đơn con theo từng `item_id`/`seller_id`, bằng chứng MCP hiện có **không cho phép phân biệt** liệu cả hai seller đều giao hàng trễ cho hãng `carrier_jadlog`, hay chỉ một trong hai seller gom hàng muộn làm kẹt cả kiện hàng.
  - Cách xử lý hiện tại trong `agents_fulfillment.py`: ghi nhận cả 2 seller vào `responsible_parties` (khớp với `affected_entities.seller_ids`) và chủ động hiệu chỉnh giảm `confidence` từ `0.95` (ở các case 1 seller như `L3A_MOCK_015`) xuống `0.90` ở `L3A_MOCK_022` để phản ánh đúng độ bất định về phân bổ lỗi giữa hai nhà bán. Để giải quyết triệt để trong hệ thống thật, MCP Gateway cần cung cấp tracking ở mức `sub_shipment` gắn với từng `(order_id, seller_id)` hoặc biên bản bàn giao kho (`manifest_scan_at` theo từng seller) để chỉ phạt đúng seller vi phạm SLA.

## 4. Giới hạn

Bài tập này là **mô phỏng**. Bảng dưới đây phân tích 4 thành phần mô phỏng và hệ quả cụ thể của từng phần đối với kết luận rút ra từ hệ thống:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Dữ liệu gốc Olist (2016–2018) không có bảng hoàn tiền, lỗi capture trùng hay xung đột đồng bộ, nên các tình huống `refund_pending`, `refund_failed`, `duplicate_charge`, `payment_mismatch` và `data_conflicts` được tổng hợp bằng các phép biến đổi sạch trong `supplement.json` (ví dụ mỗi case chỉ gán đúng 1 lỗi chính rõ ràng, một vận đơn cho cả đơn nhiều seller như `L3A_MOCK_022`). Do đó, độ chính xác cao trên 100 case này **không chứng minh** bộ luật hiện tại xử lý được các ca thực tế đa lỗi chồng lấp (vừa giao trễ một phần, vừa hoàn tiền một phần, vừa có chargeback ngân hàng). |
| Lời khiếu nại sinh từ mẫu câu | `customer_message` trong 100 case được sinh từ tập mẫu câu tiếng Anh ngắn gọn, luôn đính kèm sẵn đúng mã `referenced_order_ids` hợp lệ (cả 100/100 case đều có đúng 1 `order_id`). Nhờ vậy bộ phân loại từ khoá `classify_complaint_by_rules` định tuyến chính xác 100% mà không cần LLM; trong vận hành thật với tin nhắn đa ngôn ngữ, viết tắt, thiếu mã đơn hoặc khách khiếu nại gộp nhiều đơn cùng lúc, tỷ lệ rơi vào nhánh `insufficient_evidence` hoặc định tuyến nhầm specialist sẽ cao hơn đáng kể. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | `day24 mock-server` chạy cùng máy (`127.0.0.1`, độ trễ vòng lặp mạng gần `0 ms`) và tiêm lỗi `503` theo phân phối Bernoulli độc lập đồng nhất (`i.i.d.`) giữa các lần gọi. Nhờ tính độc lập này, xác suất trượt 3 lần liên tiếp giảm nhanh theo hàm mũ `F^3` (`0.0125%` ở `fault=0.05` và `0.8%` ở `fault=0.2`), giúp retry che được `16/16` lỗi ở `fault=0.05` và `70/70` lỗi ở `fault=0.2`. Trong hạ tầng microservices thật, sự cố thường tương quan theo chuỗi thời gian (outage kéo dài vài chục giây hoặc rate-limit 429 theo cửa sổ phút), khiến cả 3 lần retry trong vài giây đều thất bại đồng thời và tỷ lệ `fallback_cases` thực tế sẽ cao hơn nhiều so với mô hình `F^3`. |
| Chấm bằng scorer so với đáp án có sẵn | Scorer đánh giá tự động dựa trên độ khớp với oracle tĩnh, F1 tập miền `evidence_refs` và kiểm tra cấu trúc JSON/trace, chứ chưa đánh giá chất lượng giải thích ngôn ngữ tự nhiên hay mức độ hài lòng của khách hàng. Ví dụ với `refund_pending` hay `valid_split_payment` (`case_status = "no_action"`, hoàn `0 BRL`), đạt điểm tối đa trên scorer không đồng nghĩa khách hàng thực tế sẽ chấp nhận kết quả nếu thiếu thông điệp giải thích rõ ngày dự kiến tiền về (`expected_by`) hoặc bảng đối chiếu từng lần trừ thẻ + voucher. |

## 5. Ghi nhận hỗ trợ

- **Công cụ AI đã dùng:** Sử dụng trợ lý lập trình AI (Antigravity / Gemini) để hỗ trợ khảo sát cấu trúc mã nguồn starter kit, kiểm tra chéo các ràng buộc JSON Schema (`l3a-output-v2.schema.json`, `trace-event-v1.schema.json`), tổ chức tách module (`models.py`, `agents_order_payment.py`, `agents_fulfillment.py`, `verifier.py`, `workflow.py`) và rà soát định dạng báo cáo. Toàn bộ logic suy luận nghiệp vụ, công thức tính hoàn tiền, bất biến kiểm tra của verifier và kết quả thí nghiệm đều do học viên kiểm chứng trực tiếp bằng `pytest`, `day24 run`, `day24 validate` và `day24 verify`.
- **Tài liệu đã đọc:** Tài liệu học phần Day 24 Track 3 (`README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `RUBRIC.md`, `RULES.md`), đặc tả MCP Python SDK (`mcp` v2) và tài liệu bộ dữ liệu *Brazilian E-Commerce Public Dataset by Olist* (Kaggle, CC BY-NC-SA 4.0).
- **Người đã trao đổi:** Tự thực hiện cá nhân theo quy định bài cá nhân của học phần.
