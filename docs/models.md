# Mô hình và giọng nói cục bộ

Tải các mô hình cần dùng trong lúc thiết lập. Sau đó ứng dụng xử lý video, phụ đề và âm thanh ngay trên máy chạy ứng dụng. Bên dưới dùng PowerShell và giả định bạn đã tạo `.venv` ở thư mục gốc của dự án theo README.

## Nhận dạng giọng nói bằng Faster-Whisper

Mặc định ứng dụng dùng mô hình đa ngôn ngữ `small` và tự phát hiện ngôn ngữ. Bạn có thể chọn mã ngôn ngữ cho video hoặc thử `base` khi RAM ít. Tải mô hình vào bộ nhớ đệm trước khi xử lý video:

```powershell
.\.venv\Scripts\python.exe -c "from faster_whisper.utils import download_model; print(download_model('small'))"
```

Nếu bạn đã lưu mô hình CTranslate2 ở nơi khác, đặt `WHISPER_MODEL` thành đường dẫn tới thư mục chứa `model.bin`. Chọn `cpu` để dùng chế độ INT8. Chế độ `auto` thử dùng NVIDIA CUDA khi CTranslate2 nhận diện được GPU. Chế độ `cuda` yêu cầu trình điều khiển NVIDIA và các thư viện CUDA 12, cuBLAS và cuDNN 9 tương thích trong `PATH`.

```powershell
$env:WHISPER_DEVICE = 'cpu'
$env:WHISPER_MODEL = 'small'
$env:HF_HUB_OFFLINE = '1'  # Đặt sau khi tải xong các mô hình Hugging Face cần dùng
```

Nguồn và giấy phép MIT của bộ máy nhận dạng. [Faster-Whisper](https://github.com/SYSTRAN/faster-whisper) · [Mô hình small](https://huggingface.co/Systran/faster-whisper-small)

## Dịch và rút gọn lời thoại bằng Ollama

Mở Ollama, tải Qwen 2.5 rồi kiểm tra tên mô hình trong danh sách cục bộ.

```powershell
ollama pull qwen2.5:7b
ollama list
ollama run qwen2.5:7b "Dịch sang tiếng Việt: See you tomorrow."
```

Mô hình mặc định là `qwen2.5:7b`. Đặt `OLLAMA_MODEL` nếu đã tải một mô hình cục bộ khác. Ứng dụng gửi yêu cầu đến `http://127.0.0.1:11434` mặc định. Nếu chạy Ollama bằng dòng lệnh, có thể tăng cửa sổ ngữ cảnh và tắt tính năng đám mây trước khi khởi động Ollama. Tăng cửa sổ cũng tăng mức dùng RAM hoặc VRAM.

```powershell
$env:OLLAMA_NO_CLOUD = '1'
$env:OLLAMA_CONTEXT_LENGTH = '8192'
ollama serve
```

Nếu Ollama đang chạy nền trên Windows, mở cài đặt hoặc thoát ứng dụng và khởi động lại Ollama để cấu hình mới được nạp. Qwen 2.5 7B dùng giấy phép Apache 2.0. [Ollama](https://docs.ollama.com/faq) · [Qwen 2.5 7B Instruct](https://huggingface.co/Qwen/Qwen2.5-7B-Instruct)

## Phân biệt người nói bằng pyannote

Chọn tùy chọn này khi cần gắn nhãn người nói. Cài thêm `pyannote.audio` 4.x, chấp nhận điều khoản của mô hình Community-1 trên Hugging Face và đăng nhập bằng CLI trong máy để tải mô hình. Thực hiện các bước tải trước khi bật `HF_HUB_OFFLINE`.

```powershell
.\install.bat -Diarization
.\.venv\Scripts\hf.exe auth login
.\.venv\Scripts\hf.exe download pyannote/speaker-diarization-community-1 --local-dir models/pyannote/community-1
$env:PYANNOTE_MODEL = (Resolve-Path models/pyannote/community-1).Path
```

Ứng dụng gắn nhãn theo khoảng nói trùng với từng đoạn nhận dạng. Với video dài, ứng dụng xử lý theo các cửa sổ tám phút và dùng lời thoại ở vùng chồng lấn để nối nhãn giữa các cửa sổ. Một người nói có thể được gắn hai nhãn nếu vùng chồng lấn thiếu lời thoại để đối chiếu. Thư viện pyannote.audio dùng giấy phép MIT và trọng số Community-1 có điều khoản riêng. [pyannote.audio](https://github.com/pyannote/pyannote-audio) · [Community-1](https://huggingface.co/pyannote/speaker-diarization-community-1)

## Giọng Việt

**eSpeak NG** cung cấp sáu lựa chọn tổng hợp với phát âm miền Bắc, Trung và Nam, mỗi miền có một biến thể nữ và một biến thể nam. Cài eSpeak NG từ trang phát hành rồi đưa `espeak-ng.exe` vào `PATH` hoặc đặt `ESPEAK_NG` thành đường dẫn đầy đủ của chương trình. Lệnh `espeak-ng --voices` liệt kê các giọng đã cài. eSpeak NG dùng GPL. [Bản phát hành](https://github.com/espeak-ng/espeak-ng/releases) · [Danh sách ngôn ngữ](https://github.com/espeak-ng/espeak-ng/blob/master/docs/languages.md)

**Piper** dùng mô hình neural ONNX. Ứng dụng nhận diện các giọng `vi_VN-vais1000-medium`, `vi_VN-25hours_single-low` và `vi_VN-vivos-x_low` từ cặp tệp `.onnx` và `.onnx.json`. Đọc model card của từng giọng trước khi sử dụng hoặc phân phối trọng số. Ví dụ tải giọng VAIS 1000 vào thư mục mặc định:

```powershell
.\.venv\Scripts\python.exe -m piper_tts.download_voices --data-dir models/piper vi_VN-vais1000-medium
```

Đặt `PIPER_VOICE_DIR` nếu lưu các cặp tệp ở thư mục khác. Giao diện xếp các giọng hiện có lên trước và cho nghe thử cùng cài đặt tốc độ, cao độ sẽ dùng khi lồng tiếng. Piper dùng GPL-3.0. [Piper](https://github.com/OHF-Voice/piper1-gpl) · [VAIS 1000](https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/vais1000/medium) · [25hours Single](https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/25hours_single/low) · [VIVOS](https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/vivos/x_low)
