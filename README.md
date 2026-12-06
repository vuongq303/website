# AI Video Translator

VietDub Studio dịch video sang tiếng Việt và tạo bản lồng tiếng trên máy chủ. Trình duyệt dùng để tải video, nghe, chỉnh timeline và theo dõi tác vụ. Bạn có thể đóng trình duyệt trong lúc worker xử lý.

## Kiến trúc

| Thành phần | Vai trò |
| --- | --- |
| Nginx | Cổng HTTP hoặc HTTPS. Chuyển trang đến Next.js và `/api/` đến FastAPI, chuyển tiếp SSE và yêu cầu Range. |
| Next.js App Router | Kết xuất trang động trên máy chủ. Các thao tác tương tác chạy trong Client Components. |
| FastAPI | Tài khoản, quyền sở hữu dự án, upload tiếp tục được, trạng thái và truy cập tệp. |
| MySQL 8.4 | Lưu người dùng, phiên đăng nhập, dự án và checkpoint tác vụ. |
| Redis và Celery | Hàng đợi và worker xử lý video. Một worker bảo trì và Celery Beat chạy dọn tệp tạm và khôi phục công việc. |
| Ollama và worker AI | Phân tích, tách nguồn, nhận dạng, dịch, tổng hợp giọng và xuất video trên máy chủ. |

## Cài đặt trên Windows 10/11

Máy chủ cần Docker Desktop dùng backend WSL2 và Linux containers. Trình duyệt truy cập từ Windows hoặc thiết bị khác không cần Python, Node.js, FFmpeg hay CUDA. Khuyến nghị RAM 16 GB trở lên và 30 GB trống cho container và mô hình, cộng dung lượng cho video gốc, các WAV trung gian và video kết quả. Bản dựng CPU là mặc định. [Docker Desktop trên Windows](https://docs.docker.com/desktop/setup/install/windows-install/)

1. Mở Docker Desktop. Trong terminal, mở thư mục chứa `docker-compose.yml`.
2. Với video có sẵn đường thoại, nhạc và hiệu ứng, chạy `install.bat -SkipBandit`. Với âm thanh đã trộn, đọc điều khoản trọng số BandIt, sao chép checkpoint chính thức tương thích vào `models/bandit-v2/model.ckpt`, rồi chạy `install.bat`. Xem hướng dẫn nếu cần thêm giọng Piper hoặc phân biệt người nói. [Hướng dẫn mô hình](docs/models.md)
3. Nhập email và mật khẩu quản trị khi trình cài yêu cầu. Trình cài tạo mật khẩu MySQL riêng và lưu cấu hình trong `.env`. Bảo vệ tệp này như thông tin đăng nhập.
4. Chạy `start.bat`. Trình duyệt mặc định mở tại `http://127.0.0.1:8765`. Đăng nhập bằng tài khoản quản trị vừa tạo hoặc đăng ký tài khoản User.

| Lệnh | Công dụng |
| --- | --- |
| `install.bat` | Tạo `.env` nếu thiếu, build image và chuẩn bị mô hình. `-SkipModels` chỉ build image. |
| `download_models.bat` | Tải Qwen, Faster-Whisper và mô hình đã bật trong `.env`. `-SkipBandit` bỏ qua việc chuẩn bị checkpoint BandIt. |
| `start.bat` | Khởi động các container, đợi dịch vụ sẵn sàng rồi mở trình duyệt. Có thể thêm `-NoBrowser`. |
| `stop.bat` | Dừng container và giữ dữ liệu lưu trữ. |
| `update.bat` | Tải bản mới của các image nền, build lại mã hiện có và khởi động lại. |
| `backup.bat` | Dừng tạm các dịch vụ ghi dữ liệu, sao lưu MySQL và tệp media, rồi khởi động lại các dịch vụ trước đó. |

Dùng cùng các tùy chọn `-Gpu` hoặc `-Https` khi cài, chạy, cập nhật và sao lưu. Nếu đổi tuỳ chọn phần cứng, hãy build lại worker cho cấu hình mới. `-SkipBandit` chỉ ảnh hưởng đến cài hoặc tải mô hình.

## Cài đặt trên Linux Server

Cài Docker Engine và Compose v2.24.4 trở lên, sao chép `.env.example` và tạo hai mật khẩu MySQL riêng dạng hex. Đặt `ADMIN_EMAIL` và `ADMIN_PASSWORD` khi triển khai lần đầu. Dùng cú pháp giá trị có dấu nháy của Compose nếu mật khẩu quản trị có ký tự đặc biệt. Hạn chế quyền đọc `.env`. [Docker Engine](https://docs.docker.com/engine/install/) · [Cú pháp `.env`](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/)

```sh
cp .env.example .env
chmod 600 .env
openssl rand -hex 32
openssl rand -hex 32
```

Điền kết quả tương ứng vào `MYSQL_ROOT_PASSWORD` và `MYSQL_PASSWORD`, rồi chạy lệnh dưới đây. API và worker dùng tài khoản `vietdub` của cơ sở dữ liệu `vietdub`. Với âm thanh đã trộn, đặt checkpoint đã kiểm tra vào `models/bandit-v2/model.ckpt`. Nếu clip có ba đường âm thanh riêng, thêm `--skip-bandit` sau tên dịch vụ `models`.

```sh
mkdir -p models
docker compose config --quiet
docker compose build
docker compose up -d --wait ollama
docker compose exec ollama ollama pull qwen2.5:7b
docker compose --profile tools run --build --rm --no-deps models
docker compose up -d --wait
```

Khi đổi `OLLAMA_MODEL`, dùng đúng tên mô hình đã chọn trong lệnh `ollama pull`. Lần tải đầu cần mạng đến registry mô hình và nguồn BandIt. Sau đó worker dùng các tệp trọng số và Ollama nội bộ. Các volume MySQL, Redis, media, mô hình và Ollama tồn tại qua lần khởi động lại.

## GPU NVIDIA

Trên máy chủ Linux, cài trình điều khiển NVIDIA và NVIDIA Container Toolkit. Trên Windows, bật WSL2 và dùng driver hỗ trợ GPU trong WSL. Dùng `install.bat -Gpu` hoặc thêm `-f docker-compose.gpu.yml` sau `-f docker-compose.yml` vào các lệnh Compose. Bản này cài PyTorch và TorchAudio 2.8.0 với CUDA 12.6. Worker dùng CTranslate2 4.9.2, cuBLAS CUDA 12 và cuDNN 9. Image kiểm tra phiên bản và khả năng import khi build. [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) · [GPU trên Docker Desktop](https://docs.docker.com/desktop/features/gpu/) · [PyTorch 2.8](https://pytorch.org/get-started/previous-versions/)

```sh
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build --wait
docker compose -f docker-compose.yml -f docker-compose.gpu.yml exec worker python -c "import torch, ctranslate2; print(torch.__version__, torch.cuda.is_available(), ctranslate2.get_cuda_device_count())"
```

Chế độ tự động có thể chuyển sang CPU ở những bước tương thích khi CUDA không khả dụng. Giữ `CELERY_WORKER_CONCURRENCY=1` và `CELERY_STAGE_SLOTS=1` ban đầu. Chỉ tăng sau khi đo RAM và VRAM với các video đại diện cho công việc.

## Localhost, LAN và HTTPS

- **Localhost** dùng cấu hình mặc định. Chỉ Nginx có cổng được công bố. API, Redis, MySQL, Ollama và worker giao tiếp trong các mạng Compose.
- **LAN** đặt `HTTP_BIND` thành IP LAN cụ thể của máy chủ hoặc `0.0.0.0`. Thêm origin đầy đủ gồm giao thức, IP hoặc tên miền và cổng vào `PUBLIC_ORIGINS`, cách nhau bằng dấu phẩy. Mở cổng Nginx trong firewall cho mạng nội bộ nếu cần.
- **Internet** trỏ DNS về máy chủ. Đặt `PUBLIC_ORIGINS` thành URL HTTPS đúng và chuẩn bị `certs/fullchain.pem` cùng `certs/privkey.pem`. Dùng `start.bat -Https` hoặc thêm `-f docker-compose.https.yml` vào lệnh Compose. Override xuất cổng HTTPS, bật cookie `Secure` và đọc thư mục chứng thư dưới dạng chỉ đọc. Nếu dùng proxy TLS bên ngoài, cấu hình proxy đó truy cập Nginx qua địa chỉ nội bộ, khai báo origin HTTPS và đặt `SESSION_SECURE=true`. [Nginx HTTPS](https://nginx.org/en/docs/http/configuring_https_servers.html)

`UPLOAD_CHUNK_BYTES` mặc định là 8 MiB và khớp `client_max_body_size` của Nginx. Nếu tăng kích thước chunk phía API, tăng cùng giới hạn proxy. `MAX_UPLOAD_BYTES` giới hạn một video, còn `UPLOAD_QUOTA_BYTES` là hạn mức mặc định cho tài khoản mới. MySQL lưu metadata và quyền truy cập. Tệp video được lưu trong volume media và chỉ phát hoặc tải qua API kiểm tra quyền sở hữu.

## Quy trình trên giao diện

1. Tải MP4, MKV, AVI, MOV hoặc WEBM. Nếu mất kết nối, mở lại cùng tác vụ và chọn lại tệp nguồn để tiếp tục upload từ phần đã ghi.
2. Chọn ngôn ngữ nguồn hoặc để tự động. Kiểm tra các đường âm thanh mà FFprobe nhận diện. Dùng các đường có sẵn hoặc BandIt để xử lý âm thanh đã trộn.
3. Bắt đầu xử lý. Worker nhận dạng lời thoại và dịch theo lô với ngữ cảnh nhân vật. Bật bước duyệt để chỉnh câu, mốc thời gian, người nói và giọng trước khi tạo bản lồng tiếng.
4. Nghe thử, chỉnh tốc độ giọng và cân bằng các đường thoại gốc, nhạc nền, hiệu ứng và thoại Việt từ 0% đến 150%. Xem cảnh báo đồng bộ trong timeline.
5. Xuất MP4 hoặc MKV, tùy chọn giữ đường âm thanh gốc. Phụ đề có thể xuất rời SRT, VTT, ASS, gắn như một track hoặc ghi lên hình. Ghi lên hình cần mã hóa lại video. Những cấu hình tương thích ưu tiên stream copy.

Bạn có thể mở lại dự án để nhận trạng thái từ máy chủ. Đóng trang hoặc đăng xuất không dừng worker. Yêu cầu tạm dừng và hủy được nhận tại điểm kiểm tra an toàn, có thể cần chờ một phiên suy luận đang chạy.

## Vận hành và sao lưu

Theo dõi log và trạng thái container khi cài đặt hoặc khi có tác vụ lỗi.

```sh
docker compose ps
docker compose logs --tail=100 api worker maintenance beat nginx
```

`backup.bat` tạo một thư mục trong `backups/` gồm `database.sql` và `media.tar.gz`. Script sao lưu theo một thời điểm nhất quán bằng cách tạm dừng upload và worker. Giữ bản sao ngoài máy chủ. Sao lưu `.env`, chứng thư và các checkpoint cần giữ ở nơi bảo mật riêng. Thư mục có hậu tố `.partial` là bản sao lưu chưa hoàn thành.

Trên Linux, dừng Nginx, API, worker xử lý và worker bảo trì trước khi chạy `mysqldump` và lưu volume media. Chạy những lệnh sau từ thư mục dự án. Sau khi sao lưu, khởi động lại các dịch vụ đã dừng.

```sh
mkdir -p backups/manual
docker compose stop nginx beat maintenance worker api
docker compose exec -T mysql sh /opt/vietdub/mysql-dump.sh > backups/manual/database.sql
docker compose run --rm --no-deps -T --entrypoint tar api -C /srv/vietdub/data -czf - . > backups/manual/media.tar.gz
docker compose start api worker maintenance beat nginx
```

Kiểm tra khôi phục bằng một project Compose riêng và một port khác. Nạp `database.sql` bằng MySQL CLI vào cơ sở dữ liệu mới `vietdub`, rồi bung `media.tar.gz` vào volume media tương ứng khi dịch vụ ghi đang dừng. Cấu hình bảo trì có thể tái tạo hàng đợi từ trạng thái MySQL sau khi startup. [mysqldump](https://dev.mysql.com/doc/refman/8.4/en/mysqldump.html)

### Nhập dự án từ bản chạy cục bộ cũ

Dừng bản cũ và sao lưu thư mục chứa `jobs.sqlite3` cùng thư mục `jobs/`. Khởi động bản mới để MySQL tạo schema và tạo tài khoản sẽ nhận các dự án. Gắn bản sao lưu cũ dưới dạng chỉ đọc, chạy kiểm tra với `--dry-run`, rồi bỏ cờ đó để nhập. Thay đường dẫn và email trong ví dụ bằng giá trị của bạn.

```sh
docker compose run --rm --no-deps \
  --volume /duong-dan/ban-sao-cu:/legacy:ro \
  api python -m tools.import_legacy \
  --legacy-data /legacy --owner-email user@example.com --dry-run
```

Tiện ích không ghi đè ID đã tồn tại. Tệp hợp lệ của dự án đã xuất hoặc đang duyệt được chuyển sang cấu trúc lưu trữ mới. Tác vụ chưa hoàn thành ở trạng thái xử lý được nhập về bản nháp. Mật khẩu và phiên đăng nhập cũ không được nhập.

### Kiểm tra sẵn sàng

1. Kiểm tra `docker compose ps` và `GET /api/ready`. Mở trang bằng trình duyệt và đăng nhập qua địa chỉ triển khai thực tế.
2. Tải một clip có tiếng nói rõ dài 10 đến 30 giây. Ngắt rồi nối lại upload. Kiểm tra tiến trình, mở lại dự án khi đang xử lý và chờ bản dịch. Xác nhận tài khoản khác không đọc được dự án hoặc tệp.
3. Sửa một câu, nghe thử giọng và xuất một bản MP4. Đối chiếu tiếng Việt, nhạc nền, phụ đề và thời lượng với bản gốc. Thử thêm MKV và đường âm thanh gốc khi cần.
4. Kiểm tra trang quản trị và chạy một clip dài hơn sau khi clip ngắn hoạt động. Dung lượng trung gian tăng theo thời lượng. Dùng các tùy chọn tách nguồn, nhận dạng nhiều người và GPU sau khi mô hình tương ứng được chuẩn bị.

Phiên bản thư viện Python nằm trong `requirements*.txt`, phiên bản frontend trong lockfile npm. Next.js, FastAPI và PyMySQL dùng MIT. Uvicorn và Celery dùng BSD-3-Clause. MySQL Community Server dùng GPLv2. Các mô hình và bộ giọng có giấy phép riêng. [Giấy phép Next.js](https://github.com/vercel/next.js/blob/canary/license.md) · [MySQL Community Server](https://www.mysql.com/products/community/) · [Nguồn và giấy phép mô hình](docs/models.md)
