# Mô hình AI cục bộ

Các container xử lý AI giữ mô hình trong volume riêng. Docker tải các trọng số một lần khi chuẩn bị máy chủ. Trình duyệt gửi tệp và thao tác điều khiển, còn mô hình chạy bên trong worker hoặc Ollama.

## Faster-Whisper và Qwen

Faster-Whisper mặc định dùng trọng số đa ngôn ngữ `small`. Có thể đặt `WHISPER_SIZE=base` trong `.env` để giảm RAM sử dụng. Chạy lại trình tải và cập nhật cấu hình container khi đổi kích cỡ mô hình. Để nhận dạng chính xác hơn, thử mô hình lớn hơn rồi kiểm tra thời gian xử lý trên clip ngắn. [Faster-Whisper, MIT](https://github.com/SYSTRAN/faster-whisper) · [Trọng số small](https://huggingface.co/Systran/faster-whisper-small)

Ollama dùng `qwen2.5:7b` mặc định và chạy với chế độ tắt tính năng đám mây. Bản 7B mặc định chiếm khoảng 4,7 GB cho trọng số. Để giảm RAM, đặt `OLLAMA_MODEL=qwen2.5:1.5b`, rồi tải mô hình đó. Các mô hình Qwen có thể có giấy phép khác nhau giữa các phiên bản. [Ollama](https://docs.ollama.com/) · [Qwen 2.5 7B Instruct, Apache 2.0](https://huggingface.co/Qwen/Qwen2.5-7B-Instruct)

```sh
docker compose up -d --wait ollama
docker compose exec ollama ollama pull qwen2.5:7b
docker compose exec ollama ollama list
docker compose --profile tools run --build --rm --no-deps models --skip-bandit
```

Trên Windows, có thể dùng `download_models.bat -SkipBandit` để thực hiện các bước trên. Bỏ `--skip-bandit` hoặc `-SkipBandit` khi cần chuẩn bị BandIt.

## BandIt-v2 cho thoại, nhạc và hiệu ứng

Nếu tệp video đã có các đường thoại, nhạc và hiệu ứng riêng, chọn chúng trong giao diện để tránh tách nguồn bằng AI. Với âm thanh đã trộn, trình tải chuẩn bị mã nguồn BandIt-v2 tại revision `d5563d9031e95fdaa3e5a73d5020b9a0df61adb6`. Bộ nạp dùng cấu hình `configs/models/bandit-mus64.yaml` và các đầu ra thoại, nhạc và hiệu ứng. [BandIt-v2, Apache 2.0](https://github.com/kwatcharasupat/bandit-v2/tree/d5563d9031e95fdaa3e5a73d5020b9a0df61adb6)

1. Chọn checkpoint DnR v3 musical-64 ba đầu ra tương thích trong hồ sơ phát hành. Đọc điều khoản trọng số và đối chiếu checksum công bố của tệp tải về. [Hồ sơ Zenodo 12701995](https://zenodo.org/records/12701995)
2. Đặt tệp checkpoint đã giải nén tại `models/bandit-v2/model.ckpt` trong thư mục dự án. Tệp cần đọc được bởi container chạy dưới UID 10001 trên Linux.
3. Chạy `download_models.bat` hoặc `docker compose --profile tools run --build --rm --no-deps models`. Trình tải nhập checkpoint vào volume của ứng dụng. Worker đọc volume này dưới dạng chỉ đọc.

Chế độ BandIt báo thiếu trọng số nếu chưa có checkpoint. Với video chỉ cần xử lý đường thoại có sẵn, chế độ **Chỉ dùng đường âm thanh thoại** đưa toàn bộ đường đã chọn vào kênh thoại và để trống hai kênh nhạc, hiệu ứng.

## Phân biệt người nói

Image worker có `pyannote.audio` 4.0.3 và TorchCodec 0.7.0 tương thích PyTorch 2.8.0. Để dùng mô hình Community-1, chấp nhận điều khoản trong model card và tạo Hugging Face token chỉ đọc. Đặt `PYANNOTE_DOWNLOAD=1` trong `.env`, cung cấp `HF_TOKEN` qua môi trường của terminal rồi tải mô hình. [pyannote.audio, MIT](https://github.com/pyannote/pyannote-audio) · [Community-1 và điều khoản](https://huggingface.co/pyannote/speaker-diarization-community-1)

```sh
docker compose --profile tools run --build --rm --no-deps -e HF_TOKEN models --skip-bandit
```

Trên Windows, `download_models.bat -SkipBandit` chuyển tiếp `HF_TOKEN` khi biến đã được đặt. Gỡ biến khỏi terminal sau khi tải. Trọng số được lưu vào volume, còn worker có `HF_HUB_OFFLINE=1`. Nhận dạng người nói chạy theo từng cửa sổ khoảng tám phút và đối chiếu nhãn ở phần nối. Kiểm tra lại người nói trong timeline khi có lời thoại chồng lấn hoặc quá ít lời thoại tại điểm nối.

## Giọng Việt

**eSpeak NG** được cài trong image và cung cấp biến thể nam, nữ cho ba miền. Chất giọng tổng hợp phù hợp để nghe thử và sử dụng ngoại tuyến. [eSpeak NG, GPL](https://github.com/espeak-ng/espeak-ng)

**Piper** cung cấp giọng neural ONNX. Đọc điều khoản model card rồi đặt `PIPER_VOICE` thành ID giọng muốn tải, ví dụ `vi_VN-vivos-x_low`, và chạy lại lệnh tải. Phần mềm nhận cặp tệp `.onnx` và `.onnx.json` trong thư mục Piper của volume mô hình. Có thể tải thêm giọng bằng cách đổi `PIPER_VOICE` rồi chạy lại, các giọng đã tải vẫn được giữ. [Piper, GPL-3.0](https://github.com/OHF-Voice/piper1-gpl) · [VIVOS](https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/vivos/x_low) · [VAIS 1000](https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/vais1000/medium) · [25hours](https://huggingface.co/rhasspy/piper-voices/tree/main/vi/vi_VN/25hours_single/low)

Dùng các lựa chọn giọng trong timeline để gán giọng nhất quán theo nhân vật. Dự án dùng giọng tổng hợp đã cài và không có công cụ sao chép giọng cá nhân.
