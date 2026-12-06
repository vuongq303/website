# AI Video Translator

Ứng dụng React và FastAPI để dịch video sang tiếng Việt, chỉnh lời thoại và lồng tiếng trên máy cá nhân. Hàng đợi và trạng thái công việc nằm trong SQLite. FFmpeg giữ nguyên tệp nguồn và ưu tiên sao chép luồng hình ảnh khi xuất.

## Cài đặt trên Windows 10/11 x64

Cần Windows 10 phiên bản 22H2 hoặc Windows 11, PowerShell 5.1, Python 3.11 x64, Node.js LTS từ 22.12, FFmpeg có FFprobe, Ollama và eSpeak NG. Khuyến nghị RAM 16 GB, khoảng 15 GB trống cho phần mềm và các mô hình, cộng thêm dung lượng cho video và các tệp âm thanh trung gian. Trên máy RAM thấp có thể chọn mô hình nhỏ hơn.

Mở CMD hoặc PowerShell trong thư mục dự án rồi chạy các lệnh bên dưới. `install.bat` dùng WinGet để cài công cụ còn thiếu, tạo `.venv`, cài gói Python và build frontend. Cần mạng khi cài đặt và tải mô hình. [App Installer và WinGet](https://learn.microsoft.com/windows/package-manager/winget/)

```powershell
.\install.bat
.\download_models.bat
.\start.bat
```

`start.bat` mở trình duyệt khi API đã phản hồi. Địa chỉ mặc định là `http://127.0.0.1:8765`. Giữ cửa sổ terminal mở để hàng đợi tiếp tục chạy. Nhấn `Ctrl+C` để dừng máy chủ. Có thể bỏ bước mở trình duyệt với `start.bat -NoBrowser`.

Nếu WinGet chưa có, cài App Installer hoặc dùng bộ cài chính thức, thêm các công cụ vào `PATH` rồi mở terminal mới. [Python](https://www.python.org/downloads/windows/) · [Node.js](https://nodejs.org/en/download) · [FFmpeg](https://ffmpeg.org/download.html#build-windows) · [Ollama](https://ollama.com/download/windows) · [eSpeak NG](https://github.com/espeak-ng/espeak-ng/releases) · [Git](https://git-scm.com/install/windows)

### Chuẩn bị mô hình

`download_models.bat` tải Faster-Whisper `small` và Qwen `qwen2.5:7b`. Qwen 7B cần khoảng 4,7 GB cho trọng số mặc định của Ollama. eSpeak NG tổng hợp trực tiếp với các biến thể vùng miền được cài sẵn. Có thể thêm giọng neural Piper sau khi kiểm tra điều khoản giọng VIVOS bằng `download_models.bat -Piper`. [Cấu hình mô hình và giọng](docs/models.md)

Với video có sẵn các đường thoại, nhạc và hiệu ứng, bạn có thể chọn các đường đó trong giao diện. Nếu chỉ dùng quy trình này, chạy `install.bat -SkipBandit` và `download_models.bat -SkipBandit` để bỏ qua phụ thuộc và trọng số tách nguồn.

Với video chỉ có một bản âm thanh đã trộn, chuẩn bị checkpoint BandIt-v2. Script lấy mã nguồn ở revision `d5563d9031e95fdaa3e5a73d5020b9a0df61adb6`. Mã nguồn được công bố theo Apache 2.0. Cần xem điều khoản của trọng số trong hồ sơ phát hành riêng. [Mã nguồn BandIt-v2](https://github.com/kwatcharasupat/bandit-v2/tree/d5563d9031e95fdaa3e5a73d5020b9a0df61adb6) · [Hồ sơ trọng số](https://zenodo.org/records/12701995)

1. Trong hồ sơ chính thức, chọn checkpoint DnR v3, kiến trúc musical-64, ba đầu ra dialogue, music và effects tương thích với `configs/models/bandit-mus64.yaml`.
2. Nếu checkpoint là tệp `.ckpt` độc lập, chạy `download_models.bat -BanditFile <tên-tệp-chính-xác.ckpt>`. Script kiểm tra kích thước và checksum theo hồ sơ trước khi lưu.
3. Nếu checkpoint nằm trong tệp nén, tải gói tương ứng, kiểm tra checksum công bố của gói, rồi đặt checkpoint đã giải nén tại `models/bandit-v2/model.ckpt`. Có thể dùng `VIDEO_TRANSLATOR_BANDIT_CHECKPOINT` để trỏ đến tệp tin cậy ở vị trí khác. Chạy lại `download_models.bat`.

Nếu chưa có checkpoint tương thích, chế độ tách nguồn từ âm thanh trộn sẽ báo thiếu mô hình. Với clip không cần tách tiếng nền, chọn **Chỉ dùng đường âm thanh thoại**. Chế độ này đưa toàn bộ đường âm thanh nguồn vào kênh lời thoại gốc và để trống hai kênh nhạc, hiệu ứng.

### CPU, NVIDIA và phân biệt người nói

- `install.bat` cài PyTorch CPU cho BandIt. Dùng `install.bat -Cuda` để cài bộ PyTorch CUDA 12.6 tương ứng. Cần trình điều khiển NVIDIA tương thích. Faster-Whisper còn cần CUDA 12, cuBLAS và cuDNN 9 trong `PATH` để chạy GPU. Ứng dụng phát hiện thiết bị tương thích khi chọn **Tự động** và có tùy chọn CPU. Ollama tự chọn thiết bị theo cấu hình riêng. [PyTorch](https://pytorch.org/get-started/previous-versions/) · [Faster-Whisper](https://github.com/SYSTRAN/faster-whisper#gpu)
- Để bật phân biệt người nói, chạy `install.bat -Diarization`. Chấp nhận điều khoản của Community-1 trên Hugging Face, rồi đăng nhập bằng Hugging Face CLI, đặt `HF_TOKEN` chỉ đọc hoặc trỏ `PYANNOTE_MODEL` đến thư mục mô hình đã tải. Dùng `download_models.bat -Diarization` để chuẩn bị mô hình. Quá trình nhận diện người nói diễn ra cục bộ sau khi có trọng số. [Cách tải và lưu Community-1](docs/models.md#phân-biệt-người-nói-bằng-pyannote)
- Trình cài hỗ trợ kết hợp cờ, ví dụ `install.bat -Cuda -Diarization`. eSpeak NG và Piper dùng các giọng tổng hợp có sẵn. Dự án không cung cấp tính năng sao chép giọng cá nhân.

## Xử lý video

1. Tải video MP4, MKV, AVI, MOV hoặc WEBM. Kiểm tra thông tin FFprobe và chọn ngôn ngữ hoặc để tự phát hiện.
2. Kiểm tra các đường âm thanh trong video. Có thể chỉ định đường thoại, nhạc và hiệu ứng có sẵn hoặc chọn BandIt để tách âm thanh đã trộn.
3. Bắt đầu xử lý. Faster-Whisper tạo lời thoại có mốc thời gian. Qwen dịch từng nhóm câu với bộ nhớ ngữ cảnh cuộn gồm thông tin nhân vật, quan hệ và cách xưng hô. Bật bước duyệt để kiểm tra bản dịch trước khi tạo giọng.
4. Sửa câu, mốc bắt đầu và kết thúc, người nói và giọng trong timeline. Nghe thử giọng, điều chỉnh tốc độ và cao độ. Các cấu hình giọng hỗ trợ các giọng tổng hợp có sẵn theo nhân vật. Kiểm tra các câu được đánh dấu vì vượt quá thời lượng dự kiến.
5. Nghe các đường âm thanh đã tạo và chỉnh từ 0% đến 150%. Mặc định lời thoại gốc ở 0%, nhạc, hiệu ứng và lời thoại Việt ở 100%.
6. Xuất MP4 hoặc MKV. Chọn phụ đề rời SRT, VTT, ASS, một đường phụ đề trong container, hoặc ghi chữ trực tiếp lên hình. Ghi chữ lên hình cần mã hóa lại video. Có thể giữ thêm đường âm thanh gốc.

Video, tệp làm việc và `jobs.sqlite3` nằm trong `data/` mặc định. Đặt `VIDEO_TRANSLATOR_DATA` trước khi khởi động nếu cần lưu trên một ổ khác. Sao lưu thư mục dữ liệu khi máy chủ đã dừng nếu muốn giữ lịch sử tác vụ. Thông báo trạng thái công việc và nhật ký lỗi hiển thị trong giao diện. Một số thao tác phải chờ phiên suy luận hiện tại kết thúc trước khi tạm dừng hoặc hủy.

## Kiểm tra với video ngắn

1. Bắt đầu với clip có tiếng nói rõ dài khoảng 10 đến 30 giây. Nếu kiểm tra BandIt, chọn clip có cả giọng nói và nhạc hoặc hiệu ứng. Bật duyệt bản dịch và chọn **Tự động** cho ngôn ngữ.
2. Xác nhận các đường âm thanh đã tạo có thể nghe, lời gốc nhận đúng ngôn ngữ, bản dịch hợp ngữ cảnh, và các mốc khớp video. Thay một câu dịch, nghe thử và xuất MP4 với phụ đề rời.
3. Mở tệp đã xuất và đối chiếu hình ảnh, âm thanh, thời lượng và phụ đề với clip gốc. Thử MKV và đường âm thanh gốc nếu cần các tùy chọn đó. Sau khi clip ngắn hoạt động, thử video dài hơn và theo dõi dung lượng tệp trung gian.

Trên máy Linux, bản thử nghiệm 7 giây với ba đường âm thanh có sẵn và bản dịch nhập tay đã qua bước tạo giọng eSpeak NG, trộn và xuất MP4, MKV, SRT, VTT, ASS. MP4 ở chế độ sao chép luồng giữ nguyên cả 168 khung hình khi đối chiếu với nguồn. Môi trường kiểm thử trả HTTP 403 khi truy cập máy chủ tải trọng số, nên vẫn cần kiểm thử chuỗi AI tự động sau khi tải mô hình trên Windows. CUDA và video nhiều giờ cũng cần được xác minh trên máy đích.

### Chẩn đoán

- **FFmpeg hoặc FFprobe báo thiếu**. Chạy `ffmpeg -version` và `ffprobe -version` trong terminal mới. Cài bản FFmpeg có `libass` để ghi phụ đề lên khung hình và có bộ mã hóa H.264 để xuất khi codec nguồn không tương thích.
- **Ollama không sẵn sàng**. Chạy `ollama list` và kiểm tra `qwen2.5:7b`. Nếu muốn dùng ít RAM hơn, chạy `$env:OLLAMA_MODEL = 'qwen2.5:1.5b'` trong PowerShell, tải lại mô hình rồi khởi động từ terminal đó. Mô hình nhỏ hơn có thể dịch kém chính xác.
- **CUDA thiếu DLL hoặc nhận sai thiết bị**. Cập nhật driver và kiểm tra `nvidia-smi`. Chọn CPU trong giao diện nếu CUDA hoặc phiên bản thư viện của Faster-Whisper chưa tương thích.
- **Chỗ trống không đủ**. Chuyển `VIDEO_TRANSLATOR_DATA` sang ổ nhiều chỗ trống trước khi tải video. Nhiều đường WAV trung gian của video dài có thể chiếm vài GB mỗi giờ.
- **Nhãn người nói chưa đúng**. Khi có tiếng chồng lấn, diarization và ASR có thể bỏ sót câu hoặc gán nhầm người nói. Diarization xử lý từng cửa sổ âm thanh dài khoảng tám phút. Nếu thiếu câu trùng ở phần nối, cùng một nhân vật có thể nhận nhiều nhãn và cần được gộp thủ công trong timeline.

Mô hình dịch dùng bộ nhớ cuộn để giới hạn bộ nhớ sử dụng. Với phim dài, kiểm tra tên riêng, đại từ và quan hệ nhân vật trong bước duyệt. Tham khảo điều khoản của mô hình, giọng tổng hợp và nội dung video trước khi phân phối kết quả. [Giấy phép FFmpeg](https://ffmpeg.org/legal.html) · [Nguồn và giấy phép mô hình](docs/models.md)

Phiên bản backend và các thành phần AI nằm trong `requirements*.txt`. Frontend dùng lockfile của npm. React, Vite và FastAPI dùng giấy phép MIT, Uvicorn dùng BSD-3-Clause và SQLite thuộc phạm vi công cộng. [React](https://github.com/facebook/react/blob/main/LICENSE) · [Vite](https://github.com/vitejs/vite/blob/main/LICENSE) · [FastAPI](https://github.com/fastapi/fastapi/blob/master/LICENSE) · [Uvicorn](https://github.com/Kludex/uvicorn/blob/main/LICENSE.md) · [SQLite](https://www.sqlite.org/copyright.html)
