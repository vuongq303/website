# VietDub Studio

VietDub Studio dịch và lồng tiếng video sang tiếng Việt trên máy Windows. FastAPI và Jinja2 kết xuất các trang HTML. Giao diện dùng CSS, HTMX được lưu cùng ứng dụng và JavaScript cho tải tệp, trình phát, timeline và SSE. Worker Python chạy độc lập, lấy tác vụ từ MySQL và ghi checkpoint trong quá trình xử lý.

## Cài đặt trên Windows

Cần Windows 10/11 x64, MySQL Community Server từ **8.0.16** và kết nối mạng cho lần cài đầu. Khuyến nghị MySQL 8.4 LTS, RAM 16 GB và ít nhất 30 GB trống cho công cụ và mô hình, cộng dung lượng lưu video. Web và worker dùng chung môi trường Python 3.11 x64. [MySQL Community Server](https://dev.mysql.com/downloads/mysql/) · [Python cho Windows](https://www.python.org/downloads/windows/)

### Tạo cơ sở dữ liệu

Khởi động dịch vụ MySQL trên Windows. Với một bản cài mới, mở [database/schema.sql](database/schema.sql) trong MySQL Workbench, Navicat hoặc phpMyAdmin bằng tài khoản quản trị và chạy toàn bộ tệp. Tệp tạo database `ai_video_translator`, các bảng, khóa, chỉ mục và bảng theo dõi migration. Có thể chạy cùng tệp bằng lệnh sau trong CMD.

```cmd
mysql -u root -p < database\schema.sql
```

Nếu cần tạo tài khoản ứng dụng, chạy SQL sau bằng tài khoản quản trị. Chọn tên người dùng và thay mật khẩu mẫu trước khi chạy.

```sql
CREATE USER IF NOT EXISTS 'video_app'@'127.0.0.1' IDENTIFIED BY 'doi-mat-khau-nay';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES
    ON ai_video_translator.* TO 'video_app'@'127.0.0.1';
```

Với bản cài đang sử dụng database `vietdub` hoặc tên khác, giữ cấu hình kết nối hiện có để tiếp tục dùng các dự án cũ. Nếu đang tạo một database với tên tùy chỉnh, dùng cùng tên trong `CREATE DATABASE`, `USE`, `GRANT` và `MYSQL_DATABASE`.

### Cấu hình và khởi động

Sao chép `.env.example` thành `.env` nếu chưa có. Điền thông tin của tài khoản MySQL. Với trường mật khẩu riêng, nhập mật khẩu thật và đặt trong dấu nháy nếu chứa dấu cách hoặc `#`. Nếu sử dụng cấu hình cũ `DATABASE_URL`, ứng dụng ưu tiên URL đó. Khi chuyển sang các trường `MYSQL_*`, bỏ dòng `DATABASE_URL` đang hoạt động. Điền `ADMIN_EMAIL` và `ADMIN_PASSWORD` nếu muốn tạo tài khoản quản trị.

```dotenv
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_DATABASE=ai_video_translator
MYSQL_USER=video_app
MYSQL_PASSWORD="doi-mat-khau-nay"
```

Chạy `install.bat` để tạo `.venv`, cài bộ thư viện đã cố định phiên bản và kiểm tra các công cụ. Có thể cài FFmpeg, FFprobe và Ollama bằng bộ cài chính thức rồi thêm vào `PATH`. Giọng neural tiếng Việt chạy cục bộ qua ONNX. [WinGet](https://learn.microsoft.com/windows/package-manager/winget/) · [FFmpeg](https://ffmpeg.org/download.html#build-windows) · [Ollama](https://ollama.com/download/windows)

```powershell
.\install.bat
.\check_system.bat
.\start.bat
```

`start.bat` chạy server trong một cửa sổ console và hiển thị kết quả kiểm tra khởi động. Khi console báo server sẵn sàng, hãy nhập `http://127.0.0.1:8000` vào trình duyệt. Giữ cửa sổ console mở trong khi sử dụng VietDub.

Để dùng cổng khác, đặt `VIDEO_TRANSLATOR_PORT` trong `.env`. `VIDEO_TRANSLATOR_HOST` mặc định là `127.0.0.1`, chỉ cho phép truy cập từ máy đang chạy VietDub. Tham số dòng lệnh có hiệu lực cho phiên đang khởi động và được ưu tiên hơn `.env`.

```powershell
.\start.bat --host 127.0.0.1 --port 8080
```

Worker bắt đầu khi kết nối MySQL, schema, thư mục lưu trữ, FFmpeg và FFprobe đã qua kiểm tra. Khi các điều kiện này chưa đủ, trang `/system` hiển thị nguyên nhân và cách xử lý.

`download_models.bat` chuẩn bị mô hình AI, tải checkpoint BandIt v2 chính thức `checkpoint-multi.ckpt` và đối chiếu MD5 đã ghim. Dùng `download_models.bat -BanditOnly` để chỉ cài BandIt. Người đã đăng nhập có thể bấm **Cài đặt BandIt** tại `/system`, theo dõi tiến trình và bấm thử lại để dùng phần đã tải. VietDub đánh dấu BandIt sẵn sàng sau khi tách được ba đường của mẫu âm thanh kiểm tra. Với video đã có đường thoại, nhạc và hiệu ứng riêng, dùng `download_models.bat -SkipBandit`. [Mô hình, giấy phép và kiểm tra toàn vẹn](docs/models.md)

Để cập nhật nhóm mô hình giọng đọc và nhận diện người nói, chạy `download_models.bat -TtsOnly`. VietDub ưu tiên VieNeu-TTS v3 Turbo 48 kHz khi đã cài đủ trọng số, sau đó chọn Piper VAIS 1000 medium nếu VieNeu chưa sẵn sàng. Hệ thống tự chọn giọng và nhịp đọc dựa trên lời thoại. [Cài giọng neural và giấy phép](docs/models.md#giọng-việt-neural)

Ứng dụng kiểm tra lại nếu dịch vụ MySQL khởi động muộn. Sau khi sửa `.env`, dừng server rồi chạy `start.bat` để nạp cấu hình mới.

Nhấn `Ctrl+C` trong cửa sổ server hoặc chạy `stop.bat` để worker lưu checkpoint và dừng cùng các tiến trình thuộc phiên VietDub. Server tiếp tục chạy khi bạn đóng trang trong trình duyệt. `update.bat` cập nhật môi trường cho mã nguồn đang có. `backup.bat` tạo `database.sql` và `media.tar.gz` trong `backups/`. Nếu có phiên đang chạy, hai lệnh này dừng phiên đó trước khi thực hiện và khởi động lại tại cửa sổ console đã gọi lệnh. Để sao lưu, cần `mysqldump` trong `PATH` hoặc `MYSQLDUMP_PATH` trong `.env`.

### CPU và GPU NVIDIA

`install.bat` kiểm tra `nvidia-smi` để chọn bản PyTorch. `install.bat -Cpu` chọn CPU, `install.bat -Cuda` yêu cầu driver NVIDIA cho CUDA 12.6. Torch và TorchAudio dùng cùng phiên bản 2.8.0. CTranslate2 4.9.2 dùng CUDA 12, cuBLAS và cuDNN 9 cho nhận dạng GPU. Có thể khai báo các thư mục DLL bổ sung bằng `CUDA_DLL_DIRS`, cách nhau bằng dấu chấm phẩy. Ứng dụng phát hiện thiết bị khi chạy và hỗ trợ CPU cho các bước tương thích. Ollama quản lý thiết bị của riêng nó. [PyTorch](https://pytorch.org/get-started/previous-versions/) · [CUDA 12.6](https://docs.nvidia.com/cuda/archive/12.6.0/cuda-toolkit-release-notes/) · [Faster-Whisper và GPU](https://github.com/SYSTRAN/faster-whisper#gpu)

### Chế độ hiệu suất

Đặt `VIDEO_PERFORMANCE_MODE` trong `.env`, rồi khởi động lại VietDub.

| Giá trị | Số công đoạn song song tối đa | Cách phân bổ |
| --- | ---: | --- |
| `economy` | 1 | Giới hạn tài nguyên và ưu tiên CPU khi tự chọn thiết bị. |
| `balanced` | 2 | Mặc định. Điều chỉnh theo RAM, VRAM và số tác vụ chờ. |
| `high` | 4 | Ưu tiên GPU khả dụng và tăng số công đoạn song song trong giới hạn phần cứng. |

`VIDEO_WORKER_SLOTS` là giới hạn bổ sung. Nếu `.env` của bản cài cũ có `VIDEO_WORKER_SLOTS=1`, hãy bỏ dòng đó để chế độ tự quyết định theo tài nguyên. `VIDEO_WORKER_STAGE_TIMEOUT` tính theo giây cho từng công đoạn, mặc định 12 giờ.

Bạn có thể chọn chế độ cho một phiên qua dòng lệnh.

```powershell
.\start.bat --performance economy
```

Xem số liệu đo khởi động, sử dụng tài nguyên và xử lý video tại [báo cáo benchmark](docs/benchmark-performance.md).

## Quy trình xử lý

1. Tải video MP4, MKV, AVI, MOV hoặc WEBM. Khi mất kết nối, mở lại tác vụ và chọn đúng tệp để tiếp tục upload. API kiểm tra định dạng thực tế, hạn mức tài khoản và quyền sở hữu.
2. Kiểm tra các đường âm thanh do FFprobe phát hiện. Có thể chỉ định các đường riêng khi tệp nguồn có sẵn, hoặc chọn BandIt cho âm thanh đã trộn. Đặt ngôn ngữ nguồn hoặc để tự động nhận diện.
3. Bắt đầu xử lý. Worker nhận dạng lời thoại, tự phân biệt người nói khi mô hình đã sẵn sàng và dịch theo lô với ngữ cảnh nhân vật. Bật bước duyệt để sửa câu và mốc thời gian trước khi lồng tiếng.
4. Nghe riêng các đường âm thanh và chỉnh âm lượng từ 0% đến 150%. Kiểm tra các câu được đánh dấu vì vượt thời lượng. Có thể đóng trang rồi mở lại để tiếp tục theo dõi tiến độ, nhật ký và hàng đợi.
5. Xuất MP4 hoặc MKV cùng phụ đề SRT, VTT hoặc ASS. Có thể giữ thêm âm thanh gốc và lựa chọn phụ đề rời, đường phụ đề hoặc chữ ghi trực tiếp lên khung hình. Xuất tương thích ưu tiên stream copy. Ghi chữ lên hình cần mã hóa lại video.

Có thể tạm dừng, tiếp tục, hủy và thử lại từ trang dự án. Worker chờ điểm kiểm tra an toàn khi đang thực hiện một công đoạn. Tệp nguồn, tệp làm việc và tệp xuất nằm trong các thư mục riêng dưới `data/`. Trình phát và tải xuống dùng API kiểm tra quyền truy cập, có hỗ trợ HTTP Range. MySQL lưu tài khoản, metadata, trạng thái, tiến độ và timeline.

Trong **Bản dịch và dòng thời gian**, bạn có thể dùng giọng tự động, đặt mặc định cho video hoặc chọn giọng cho từng câu và nhóm câu. **Nghe thử** dùng nội dung và thiết lập đang chỉnh. **Tạo lại giọng đoạn này** lưu thiết lập và tạo âm thanh riêng để kiểm tra. Khi xuất, VietDub dùng lại các đoạn giọng đã lưu còn phù hợp.

Bạn có thể **Hủy** yêu cầu nghe thử khi đang chờ hoặc đang xử lý và **Thử lại** sau lỗi hoặc khi đã hủy. Mỗi lần thử lại có mã tác vụ mới. API trạng thái dùng `queued`, `processing`, `completed`, `failed` và `cancelled`. Bản nghe thử chỉ chuyển sang `completed` khi MySQL đã ghi nhận kết quả và WAV qua kiểm tra. Cài mô hình trả riêng `action: install` khi hoàn tất.

Các lần bấm nghe thử với cùng nội dung, giọng và thiết lập dùng chung tác vụ đang chờ hoặc đang chạy. API có thể trả ngay WAV từ cache riêng của tài khoản nếu phiên bản mô hình cũng khớp. Với nội dung mới, worker giữ mô hình trong tiến trình TTS giữa các lượt nghe thử và giải phóng sau `VIDEO_TTS_IDLE_SECONDS` giây nhàn rỗi, khi thiếu RAM hoặc khi cần chuyển sang công đoạn AI khác. Mặc định thời gian nhàn rỗi là 180 giây.

`VIDEO_WORKER_PREVIEW_TIMEOUT` mặc định giới hạn lượt tạo giọng trong 180 giây. Lượt cần tải mô hình dùng thêm giới hạn `VIDEO_VOICE_DOWNLOAD_TIMEOUT`. Dòng `Hồ sơ TTS` trong console ghi riêng thời gian chờ, khởi động tiến trình, chuẩn bị mô hình, tạo WAV và cập nhật MySQL. [Kiểm thử hiệu suất trước và sau](docs/benchmarks/tts-performance.md)

Worker tự dọn bản âm thanh trung gian hết hạn khi dự án không có tác vụ đang chạy, chờ hoặc tạm dừng. `VIDEO_SPEECH_CACHE_HOURS` đặt tuổi tối thiểu trước khi dọn, mặc định 24 giờ. Các bản âm thanh còn được timeline hoặc kết quả công đoạn sử dụng được giữ lại. Để yêu cầu dọn cache giọng đọc của một dự án, thay mã mẫu bằng mã dự án trong URL.

```powershell
.\.venv\Scripts\python.exe -m tools.desktop clean-cache --job 0123456789abcdef0123456789abcdef
```

## Duy trì dữ liệu và chẩn đoán

- **Cập nhật schema**. Sao lưu MySQL và `VIDEO_TRANSLATOR_DATA` trước khi cập nhật. Ứng dụng áp dụng các migration đã biết trong [database/migrations](database/migrations) và giữ dữ liệu hiện có. Migration `0005` bổ sung trạng thái hủy và mã yêu cầu thử lại cho bảng `preview_tasks`. Nếu `/system` báo schema sai, xem cột hoặc ràng buộc được chỉ ra và đối chiếu với schema trước khi sửa.
- **MySQL báo lỗi**. `check_system.bat` dùng `SELECT 1` và kiểm tra schema để phân biệt lỗi cổng dịch vụ, kết nối, tài khoản, database, bảng, quyền và cấu trúc. Cập nhật `.env` rồi khởi động lại ứng dụng để nạp cấu hình mới.
- **FFmpeg báo thiếu bộ mã hóa hoặc phụ đề**. Kiểm tra đang dùng bản có `libx264`, `subtitles` với libass và `alimiter`. Bản cài kiểm tra các tính năng này.
- **Ollama hoặc mô hình chưa sẵn sàng**. Xem `/system`, giữ `OLLAMA_URL` ở máy cục bộ và chạy lại trình tải mô hình nếu cần. Các mô hình được nạp khi công đoạn tương ứng bắt đầu xử lý.
- **Thiếu dung lượng**. Đổi `VIDEO_TRANSLATOR_DATA` sang ổ còn trống trước khi tạo tác vụ mới. Tác vụ nhiều giờ có thể cần nhiều GB cho các đường WAV và tệp tạm. Sao lưu thư mục hiện có trước khi đổi đường dẫn.
- **Web hoặc worker không chạy**. Xem **Nhật ký hệ thống** trong phần cài đặt, hoặc đọc các tệp `startup-*.log`, `server-*.log`, `web-*.log` và `worker-*.log` trong `logs/`. Có thể đổi thư mục lưu bằng `VIDEO_TRANSLATOR_LOGS`. `check_system.bat` cũng kiểm tra địa chỉ và cổng đã cấu hình, GPU, CUDA, RAM, ổ đĩa và quyền thư mục.

`GET /health` trả HTTP 200 khi web server phản hồi. `GET /ready` trả HTTP 200 khi các điều kiện cơ bản để chạy worker đã sẵn sàng, hoặc 503 cùng chi tiết cần khắc phục. Xem heartbeat của worker và trạng thái mô hình tại `/system`.

Quản trị viên có thể lọc, sao chép và xuất nhật ký trong **Cài đặt → Nhật ký hệ thống**. Nhật ký tự xoay vòng. Tác vụ dọn nhật ký áp dụng cho tệp cũ đủ điều kiện sau 30 ngày. Đặt `VIDEO_LOG_LEVEL=DEBUG` trong `.env` rồi khởi động lại khi cần thêm chi tiết chẩn đoán.

Để kiểm tra một bản triển khai mới, bắt đầu với clip 10–30 giây có lời nói rõ. Thử tải lại sau gián đoạn, theo dõi các mốc nhận dạng và dịch, chỉnh một câu, nghe bản dịch rồi xuất MP4. Mở kết quả để đối chiếu độ dài, âm thanh và phụ đề. Lặp lại với BandIt hoặc diarization sau khi mô hình tương ứng đã sẵn sàng, rồi mới thử video dài.

Các phiên bản thư viện trực tiếp nằm trong `requirements.txt` và `requirements-core.txt`. FastAPI, Jinja2, SQLAlchemy và PyMySQL dùng giấy phép mã nguồn mở. MySQL Community Server và các mô hình có điều khoản riêng. [Giấy phép MySQL Community](https://www.mysql.com/products/community/) · [Nguồn và giấy phép mô hình](docs/models.md)
