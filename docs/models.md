# Mô hình AI cục bộ trên Windows

`download_models.bat` chuẩn bị mô hình trong thư mục `models/` của dự án và kho Ollama trên Windows. Mạng cần cho lần tải đầu. Dùng cùng tài khoản Windows khi tải và khi khởi động Ollama để dịch vụ đọc được cùng kho.

## Nhận dạng và dịch

Mặc định dùng Faster-Whisper `small` và Qwen `qwen2.5:7b`. Trình tải lấy manifest của revision Hugging Face, đối chiếu kích thước và SHA-256 của tệp LFS hoặc mã Git blob của tệp thường. Trình tải dùng manifest của Ollama để kiểm tra SHA-256 của các blob. Mô hình đã xác minh được giữ lại. [Faster-Whisper, MIT](https://github.com/SYSTRAN/faster-whisper) · [Faster-Whisper small](https://huggingface.co/Systran/faster-whisper-small) · [Qwen 2.5 7B Instruct, Apache 2.0](https://huggingface.co/Qwen/Qwen2.5-7B-Instruct)

Qwen 7B mặc định cần khoảng 4,7 GB cho trọng số. Với máy ít RAM, thử `OLLAMA_MODEL=qwen2.5:1.5b` và kiểm tra chất lượng dịch với clip ngắn. Để dùng Whisper `base`, đặt đồng thời `WHISPER_SIZE=base` và `WHISPER_MODEL=models/whisper/base` trước khi tải. Khi dùng đường dẫn kho Ollama riêng, đặt `OLLAMA_MODELS` trong môi trường của cả Ollama và trình tải. [Ollama cho Windows](https://docs.ollama.com/windows)

## BandIt-v2

Với video chỉ có một đường âm thanh đã trộn, cần checkpoint ba đầu ra thoại, nhạc và hiệu ứng tương thích cấu hình `bandit-mus64.yaml` của BandIt-v2, revision `d5563d9031e95fdaa3e5a73d5020b9a0df61adb6`. Đọc điều khoản trọng số trong hồ sơ DnR v3 và chọn đúng checkpoint musical-64 trước khi tải. [BandIt-v2, Apache 2.0](https://github.com/kwatcharasupat/bandit-v2/tree/d5563d9031e95fdaa3e5a73d5020b9a0df61adb6) · [Hồ sơ Zenodo 12701995](https://zenodo.org/records/12701995)

- Với tệp `.ckpt` xuất hiện độc lập trong hồ sơ, dùng `download_models.bat -BanditFile tên-chính-xác.ckpt`. Trình tải đối chiếu kích thước và checksum chính thức.
- Nếu checkpoint nằm trong gói nén, tải gói từ hồ sơ, kiểm tra checksum công bố rồi giải nén vào `models/bandit-v2/model.ckpt`. Tính SHA-256 cho checkpoint đã kiểm tra và chạy `download_models.bat -BanditSHA256 mã-sha256`. Script lưu mã bên cạnh checkpoint để lần sau xác minh lại.
- Với video đã có ba đường âm thanh riêng, dùng `download_models.bat -SkipBandit` và chọn các đường đó khi tạo tác vụ.

## Phân biệt người nói

Pyannote Community-1 cần chấp nhận điều khoản trên Hugging Face. Dùng token chỉ đọc qua `HF_TOKEN` trong phiên terminal hoặc đăng nhập bằng `hf.exe auth login` trong môi trường ảo. Sau đó chạy `download_models.bat -Diarization`. Token chỉ dùng lúc tải. Sau khi có trọng số, backend dùng `PYANNOTE_MODEL` trỏ vào thư mục mô hình và chế độ ngoại tuyến. Các nhãn được đối chiếu ở phần nối giữa các cửa sổ âm thanh và có thể sửa trong timeline. [pyannote.audio, MIT](https://github.com/pyannote/pyannote-audio) · [Điều khoản Community-1](https://huggingface.co/pyannote/speaker-diarization-community-1)

## Giọng Việt

eSpeak NG cung cấp giọng tổng hợp nam và nữ cho ba miền. Cài đặt ứng dụng kiểm tra chương trình này. [eSpeak NG, GPL](https://github.com/espeak-ng/espeak-ng)

Để dùng giọng neural Piper, đọc model card của giọng VIVOS rồi chạy `download_models.bat -Piper`. Cặp `.onnx` và `.onnx.json` được đưa vào `PIPER_VOICE_DIR` sau khi kiểm tra checksum. Có thể thêm các giọng Piper được hỗ trợ bằng cách chuẩn bị cặp tệp tương ứng từ nhà phát hành. Mỗi giọng có điều khoản riêng. [Piper, GPL-3.0](https://github.com/OHF-Voice/piper1-gpl) · [VIVOS](https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/vivos/x_low) · [VAIS 1000](https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/vais1000/medium) · [25hours](https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/25hours_single/low)
