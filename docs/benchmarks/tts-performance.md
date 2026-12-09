# Hiệu suất tạo giọng và nghe thử

## Kiểm tra riêng VieNeu trên Windows

Từ thư mục dự án, chạy bằng Python của `.venv`. Lệnh đầu kiểm tra VieNeu Turbo ONNX FP32 với giọng Hải Đăng, ghi `test_output.wav` và đo riêng lần đầu cùng các lượt dùng lại mô hình. Tệp đầu ra chỉ được công bố sau khi đọc lại WAV hợp lệ có tín hiệu.

```powershell
.\.venv\Scripts\python.exe test_tts.py --threads 4 --repeats 5
```

Để so sánh số luồng, chạy lại trong các tiến trình riêng với `--threads 1`, `--threads 2` hoặc `--threads physical`. Đọc thời lượng WAV thực tế cùng RTF trước khi so sánh. Chế độ `--check-only` chỉ kiểm tra SDK, các tệp mô hình và khả năng CPU. `--profile test_tts.prof` lưu số liệu cProfile khi tiến trình trả quyền điều khiển cho Python. Nếu một lời gọi bị treo, `--timeout` ghi stack trace rồi kết thúc bài kiểm tra độc lập.

Nano dùng trọng số trên đĩa và chạy trong tiến trình riêng. Lệnh sau thử 8 và 16 bước với giọng Ái Hân, tạo `test_nano.wav` và `test_nano_16.wav`.

```powershell
.\.venv\Scripts\python.exe test_tts.py --engine nano --model-dir models\vieneu-v3-nano --threads 4
```

Trong website, đối chiếu cùng mã tác vụ giữa log API, worker và `Hồ sơ TTS`. `model_loads: 0` và `model_cache_hits: 1` xác nhận lượt suy luận dùng mô hình đã nạp. `codec_decode` là thời gian MOSS giải mã, được tính cả trong `inference`. Một tác vụ lâu hơn `VIDEO_TTS_TRACE_AFTER_SECONDS` sẽ ghi một stack trace vào log worker. Mặc định là 30 giây. Timeout xử lý dùng cấu hình riêng và giữ nguyên.

Nếu test độc lập tạo được WAV nhưng stack trace của worker dừng ở `_multiarray_umath`, đo hai thứ tự nạp thư viện trong các tiến trình mới dùng cùng cách khởi chạy ẩn và pipe điều khiển của worker.

```powershell
.\.venv\Scripts\python.exe test_tts.py --check-worker-runtime
```

Phép đo chạy riêng NumPy trước và ONNX Runtime trước, tối đa 30 giây mỗi lượt theo mặc định. Kết quả ghi đường dẫn thư viện, phiên bản, thời gian nạp và stack trace nếu bị treo. Phép đo chỉ nạp thư viện Python và native, không mở mô hình hoặc kết nối MySQL.

## Đối chứng Piper

Đo ngày 8/12/2026 trên Linux x86-64, Python 3.12.14, MySQL native 8.0.46, Piper 1.9.0 và ONNX Runtime 1.32.0. Bản trước là commit `e4c8f0b`. Cả hai lượt chạy nối tiếp với giới hạn bốn CPU logic, chế độ `balanced`, một slot worker, cùng trọng số, văn bản và thiết lập. Mỗi yêu cầu tải WAV qua API và kiểm tra mẫu PCM có tín hiệu.

## Trước và sau

| Phép đo | Trước | Sau |
|---|---:|---:|
| Câu khoảng 3 giây, khởi động lạnh | 1,586 giây | 2,025 giây |
| RTF của câu đầu khoảng 3 giây | 0,254 | 0,246 |
| Câu khoảng 10 giây | 1,522 giây | 0,971 giây |
| Câu khoảng 30 giây | 2,671 giây | 1,922 giây |
| Tổng thời gian 20 câu VAIS khác nhau | 28,939 giây | 9,756 giây |
| Trung bình 20 câu | 1,425 giây | 0,473 giây |
| Chậm nhất trong 20 câu | 2,505 giây | 0,545 giây |
| Số lần nạp mô hình trong 20 câu | 20 | 0 |
| RTF trung bình của 20 câu | 0,266 | 0,066 |
| Trung vị 5 lượt nghe lại cùng WAV | 227 ms | 13 ms |
| Trung bình 6 lượt luân phiên VAIS và hai ID VIVOS | 1,265 giây | 0,522 giây |
| Số lần nạp mô hình trong 6 lượt luân phiên | 6 | 1 |
| Đỉnh RSS cây tiến trình ứng dụng | 483,52 MiB | 633,72 MiB |

Các thời gian trong bảng tính từ lúc gửi HTTP đến lúc tải xong WAV. Thời lượng thực của ba WAV lần lượt là 2,834 / 9,302 / 28,935 giây ở bản trước và 2,857 / 9,360 / 28,900 giây ở bản sau. Cả hai lượt đặt tốc độ 0,70 cho mẫu dài. RTF là thời gian tổng hợp do worker ghi chia cho thời lượng WAV thực tế. Phép đo trước tính thời gian nạp vào thời gian tổng hợp của từng câu mới. Phép đo sau giữ mô hình đã nạp giữa các câu mới.

Trong bản sau, cả năm yêu cầu nghe lại dùng cùng một ID và trả WAV trùng từng byte với lần đầu. Client thực hiện 0 lần kiểm tra trạng thái, giảm từ 17 lần theo cách đo thăm dò mỗi 60 ms ở bản trước. Bốn POST đồng thời cho một câu mới giống hệt nhau cũng nhận một ID. Lượt đối chứng riêng trên bản trước tạo bốn ID cho cùng yêu cầu và trả cùng nội dung WAV. Hai ID VIVOS là hai hồ sơ người nói trong cùng mô hình. Metadata phát hành không công bố giới tính các ID này.

## Các công đoạn đã đo

Ở bản trước, log cho thấy từng yêu cầu mới khởi động tiến trình riêng và nạp lại phiên ONNX Piper. Ba mẫu đầu có thời gian nạp lần lượt khoảng 0,36, 0,25 và 0,29 giây. Ở bản sau, hồ sơ của yêu cầu khoảng 3 giây ghi **796 ms chờ hàng đợi**, **298 ms để tiến trình con sẵn sàng** gồm **242 ms import worker**, **15 ms lấy tác vụ từ MySQL**, **1,2 ms kiểm tra mô hình cục bộ**, **355 ms nạp mô hình**, **702 ms tổng hợp gồm thời gian nạp**, **1,4 ms công bố WAV** và **1,6 ms cập nhật trạng thái MySQL**. Các thời gian lồng nhau phản ánh phạm vi đo của từng công đoạn.

Hai mẫu 9,360 giây và 28,900 giây tiếp theo ghi 0 lượt nạp. Tổng hợp lần lượt mất 0,639 giây và 1,703 giây, tương ứng RTF 0,068 và 0,059. Chuẩn bị văn bản dưới 0,5 ms ở ba mẫu này. Các yêu cầu mặc định sử dụng WAV mono do Piper tạo trực tiếp, không có phép biến đổi FFmpeg. Piper dùng hồ sơ có sẵn nên không xử lý bản ghi giọng mẫu trong các phép đo.

Một lượt đo riêng ở lớp adapter Piper hai luồng ghi khoảng 67 ms import thư viện ONNX/Piper, 222 ms dựng phiên ONNX, 131 ms suy luận ONNX và dưới 1 ms ghi dữ liệu WAV ở mẫu ngắn đã nạp mô hình. Mẫu có chỉnh cao độ +4 bán cung mất khoảng 401 ms ở hai bước FFmpeg cộng lại trong bản trước. Đây là phép đo tách riêng để quan sát chi phí từng bước.

| Luồng ONNX cho Piper | Câu ngắn đã nạp | Câu dài đã nạp |
|---|---:|---:|
| 1 | 0,238 giây | 2,827 giây |
| 2 | 0,133 giây | 2,057 giây |
| 4 | 0,164 giây | 1,261 giây |

Mỗi hàng trong bảng luồng là một lượt đo adapter trên máy thử. Thời gian này không gồm hàng đợi, HTTP hay thời gian nạp mô hình.

## Kiểm tra hoạt động của bản sửa

- Mười POST đồng thời cho một bản nghe thử mới dùng chung một ID. Lượt đọc từ cache đĩa qua POST mất 18,0 ms khi tác vụ cũ đã nằm ngoài khoảng dùng lại ID. WAV bị cắt một byte được đánh dấu lỗi. Lượt gửi lại khôi phục đúng dữ liệu từ cache trong 19,1 ms.
- Hai lần tạo lại giọng sau khi thay bản dịch của một đoạn dùng cùng tiến trình Piper đã nạp và ghi 0 lượt nạp mới cho cả hai. Sáu hồ sơ nam và nữ của eSpeak NG cho dự án cũ tạo sáu WAV riêng có tín hiệu.
- Hủy một yêu cầu đang chạy dọn tệp tạm và giữ tiến trình TTS. Khi cố tình làm tiến trình treo với timeout 5 giây, worker trả trạng thái `failed` sau 8,11 giây gồm khoảng chờ dừng. Thử lại nạp tiến trình mới và tạo WAV thật. Ctrl+C dừng cả worker và tiến trình TTS trong 0,81 giây.
- Trên trình duyệt, trong 24 giây cùng chờ worker, số GET trạng thái giảm từ 21 xuống 5. Kiểm tra đồng thời cài giọng và nghe thử quan sát tối đa một GET đang chờ phản hồi. Yêu cầu dùng cache gửi 0 GET trạng thái.
- Hai lượt mỗi phiên bản trên video 72 giây với 20 câu và hai mô hình Piper cho trung vị công đoạn tổng hợp 6,87 → 3,15 giây. Từ tổng hợp đến xuất video là 10,15 → 5,92 giây. Trong công đoạn tổng hợp, số lần gọi FFprobe là 20 → 0 và FFmpeg là 20 → 2. Khi cấp cùng WAV TTS nguồn, PCM đầu ra, luồng hình, luồng AAC và 20 mốc thoại trùng khớp. RSS đỉnh của tiến trình tổng hợp tăng từ 300,3 lên 322,4 MiB, chưa tính các tiến trình FFmpeg ngoài.

## Bộ nhớ và giới hạn xác minh

- RSS của tiến trình TTS ở lượt đầu, giữa và cuối nhóm 20 câu VAIS là 330,34 / 331,25 / 331,29 MiB. Tiến trình đạt khoảng 416 MiB sau khi giữ thêm VIVOS. Tổng RSS tăng vì worker duy trì các phiên đã nạp. Đỉnh RSS là tổng số đo của các tiến trình ứng dụng lấy mẫu mỗi 45 ms và có thể đếm trùng các trang được chia sẻ. Lượt ngắn này chỉ kiểm tra độ ổn định bộ nhớ qua 20 yêu cầu.
- Đỉnh RSS riêng của web cùng tiến trình giám sát là 145,96 → 159,32 MiB, worker điều phối là 69,95 → 69,83 MiB và tiến trình tổng hợp là 333,71 → 415,96 MiB. Các đỉnh riêng có thể xuất hiện ở những thời điểm khác nhau.
- VieNeu phiên bản SDK 3.8.7 có CPU ONNX, thiết lập số luồng, tối ưu đồ thị và đường FP32. Bản cục bộ cần ba đồ thị tạo giọng, một đồ thị giải mã và các tệp dữ liệu liên quan. Proxy của môi trường thử trả HTTP 403 khi kết nối tới kho Turbo FP32, INT8 và bộ giải mã MOSS. Chưa có đo thực tế của VieNeu trên máy này. [SDK](https://pypi.org/project/vieneu/3.8.7/) · [Trọng số Turbo](https://huggingface.co/pnnbao-ump/VieNeu-TTS-v3-Turbo) · [Codec](https://huggingface.co/OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX)
- INT8 phụ thuộc tập lệnh CPU và độ đúng của âm thanh. VieNeu Nano là tùy chọn đánh đổi chất lượng do nhà phát hành công bố, chưa chạy trong phép thử. Các số đo Piper không xác định số luồng tốt nhất cho VieNeu. [Tài liệu nhà phát hành](https://github.com/pnnbao97/VieNeu-TTS)
- Không có runner Windows hay GPU NVIDIA trong môi trường đo. Độ trễ hơn 160 giây của VieNeu trên máy GTX 650, mức sử dụng pagefile, thời gian phân đoạn cụ thể và lỗi `WinError 5` trên máy đó vẫn cần được xác minh ở đúng môi trường Windows.

Vị trí đo thời gian và vòng đời tiến trình trong mã nguồn. [Worker ở commit đối chứng](https://github.com/vuongq303/website/blob/e4c8f0be59b09db7dad53ff00182a19a858cfdf6/backend/worker.py) · [Worker hiện tại](../../backend/worker.py) · [Tiến trình TTS thường trú](../../backend/tts_worker.py) · [Adapter](../../backend/ai.py) · [Phiên ONNX và hồ sơ VieNeu](../../backend/tts_models.py) · [Cache WAV](../../backend/voice_preview.py)
