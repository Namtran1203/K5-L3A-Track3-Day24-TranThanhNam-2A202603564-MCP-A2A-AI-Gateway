# Báo cáo Day 24 · Track 3 · Trần Thanh Nam · 2A202603564

Fork: https://github.com/Namtran1203/K5-L3A-Track3-Day24-TranThanhNam-2A202603564-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: (commit hiện tại của mục 0 trước khi chạy `fault=...`)

Cơ sở tính toán trước khi chạy thí nghiệm: ở lần chạy kiểm thử phát triển (`--note "dev"`, chưa tiêm lỗi), hệ thống thực hiện `N = 361` lời gọi logic (`requests = 361`, `cache_hits = 0`) cho 100 hồ sơ (trung bình `3.61` lời gọi MCP/case). `ResilientGateway` cấu hình `RetryPolicy(max_attempts=3)`, nghĩa là mỗi lời gọi MCP được thử tối đa 3 lần (tối đa **2 lần retry** sau lần gọi đầu). Với xác suất lỗi độc lập `F` trên từng lần chạm server:
- Kỳ vọng số lần retry trên mỗi request là `F + F^2`, suy ra tổng `retries` kỳ vọng xấp xỉ `361 * (F + F^2)` (giảm nhẹ ở các case bị ngắt sớm do fallback).
- Một request chỉ thất bại hoàn toàn (`GatewayError(transient)`) khi cả 3 lần thử liên tiếp đều gặp lỗi 503, xác suất `F^3`. Khi một lời gọi bắt buộc ném `GatewayError`, `cli.py` chuyển hồ sơ đó sang `fallback_cases` (`insufficient_evidence`). Kỳ vọng số lỗi không cứu được xấp xỉ `361 * F^3`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Xác suất tiêm lỗi `F = 0`: cả 361 lời gọi MCP đều thành công ngay ở `attempt = 1`, không kích hoạt backoff retry và không có `GatewayError`, nên `server_calls = requests = 361`, `retries = 0`, `fallback_cases = 0`. |
| `fault=0.05` | `15 – 23` (kỳ vọng ~`19`) | `0` (xác suất ~95.6% là `0`, tối đa `1`) | Với `F = 0.05`, kỳ vọng số retry là `361 * (0.05 + 0.05^2) = 18.95`. Xác suất một request thất bại cả 3 lần liên tiếp chỉ là `0.05^3 = 0.000125` (0.0125%), nên kỳ vọng số lỗi vượt ngưỡng trên 361 request là `361 * 0.000125 ≈ 0.045` — retry 3 lần gần như che kín hoàn toàn mức lỗi 5%. |
| `fault=0.2` | `75 – 98` (kỳ vọng ~`86`) | `2 – 4` (kỳ vọng ~`3`) | Với `F = 0.2`, kỳ vọng số retry là `361 * (0.2 + 0.2^2) = 86.64` (trừ vài lời gọi phía sau của case đã gãy sớm). Xác suất 3 lần 503 liên tiếp tăng lên `0.2^3 = 0.008` (0.8%/request), nên trên ~361 request kỳ vọng `361 * 0.008 ≈ 2.89` request chạm trần `max_attempts=3` và rơi về fallback `insufficient_evidence`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu sau khi chạy thí nghiệm>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>
