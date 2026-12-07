# Benchmark hiệu suất VietDub

Đối chiếu bản trước tối ưu ở commit `4d88930` với mã nguồn sau thay đổi trong cùng workspace. Máy chạy là Linux x86-64 với AMD EPYC 9V74, giới hạn CPU tương đương 4 lõi và giới hạn RAM 32 GiB. Cả hai lượt dùng Python 3.12.14, FFmpeg 7.1.5 và MySQL cục bộ.

## Phương pháp

- Đo khởi động từ lúc gọi `python -m tools.desktop start` đến khi `/health` phản hồi, `/ready` xác nhận kết nối MySQL và worker gửi heartbeat. Chạy ba cặp trước và sau xen kẽ, báo trung vị. RAM là tổng RSS của cây tiến trình. CPU nhàn rỗi là phần trăm của một lõi trong 2,2 giây sau khi worker online.
- Tạo video H.264 320×180, 24 fps với ba track âm thanh AAC gắn nhãn thoại, nhạc và hiệu ứng. Dùng cùng tệp video, cùng mẫu giọng Việt do Piper VAIS tạo thật và cùng mốc phụ đề cho hai phiên bản. Ghi thời gian từng bước, CPU của Python cùng tiến trình con và đỉnh tổng RSS lấy mẫu mỗi 40 ms. Kiểm tra lại cache trong một đối tượng tác vụ mới.
- Đối chiếu SHA-256 luồng hình trước và sau xuất, mẫu PCM của các track và phụ đề SRT. Kiểm tra thông số hình, âm thanh và track phụ đề của MP4 xuất bằng FFprobe.

Xem báo cáo riêng về các giọng TTS và điều kiện đo tại [Kiểm thử giọng đọc](benchmarks/tts-voices.md).

## Xử lý âm thanh và xuất video

Hai mẫu 15 giây và 150 giây chạy qua các bước media của pipeline với 3 và 37 đoạn thoại. Mẫu 360 giây có 90 đoạn, chạy riêng các hàm media. Mỗi cặp là một lượt đo. Tổng thời gian tính từ đọc thông tin, tách track, đặt thoại, trộn âm thanh, tạo phụ đề và xuất MP4. CPU là tổng số giây CPU của Python và tiến trình con.

| Mẫu | Tổng thời gian trước → sau | Giây CPU trước → sau | Đỉnh RSS trước → sau |
|---|---:|---:|---:|
| 15 giây | 1,427 → 1,383 giây | 1,668 → 1,518 | 79,71 → 73,29 MiB |
| 150 giây | 5,883 → 5,332 giây | 7,376 → 6,301 | 79,64 → 79,91 MiB |
| 360 giây, hàm media | 12,109 → 12,138 giây | 15,323 → 15,654 | 79,31 → 80,35 MiB |

| Chuẩn bị và tách ba track có nhãn | Trước | Sau |
|---|---:|---:|
| Mẫu 15 giây | 0,414 giây | 0,344 giây |
| Mẫu 150 giây | 1,129 giây | 0,919 giây |
| Lần chạy lại mẫu 15 giây | 0,074 giây | 0,0002 giây |
| Lần chạy lại mẫu 150 giây | 0,182 giây | 0,0002 giây |

Hai mẫu qua pipeline giảm số lần gọi FFmpeg cho nhóm chuẩn bị và tách từ 4 xuống 3. Khi chạy lại tác vụ có đủ track đã xác minh, số lần gọi giảm từ 1 xuống 0 và tệp track giữ nguyên inode cùng thời gian sửa. Mẫu 360 giây chạy các hàm media riêng nên số liệu của nó phản ánh phép đối chiếu chất lượng và thời gian các hàm đã đo.

Ở cả ba mẫu, SHA-256 của luồng H.264 xuất trùng đầu vào. SHA-256 của PCM ba track, lời thoại đã đặt trên timeline, bản trộn và phụ đề SRT trùng giữa hai phiên bản. MP4 có track AAC stereo 48 kHz đủ thời lượng và track phụ đề `mov_text`.

Gửi hủy khi FFmpeg đang tách thoại từ mẫu 360 giây. Lượt đó dừng sau 0,405 giây, thu hồi tiến trình con và xóa tệp ghi dở. Chạy lại mất 0,375 giây và tạo PCM có cùng SHA-256 với track thoại của phép đo.

## Giao diện timeline

Chromium chạy thử với phiên đăng nhập của chủ dự án, MySQL thật và 4.800 đoạn thoại được tạo cho phép đo. Thời gian dưới đây tính đến khi 40 hàng đầu có thể thao tác, lấy trung vị của ba lượt.

| Chỉ số | Trước | Sau |
|---|---:|---:|
| Dung lượng HTML ban đầu | 1.899.686 byte | 192.060 byte |
| 40 hàng đầu sẵn sàng | 515,80 ms | 348,11 ms |
| GET trạng thái trong lần kết nối SSE và bốn lần cập nhật thật | 5 | 0 |
| GET toàn timeline khi tìm kiếm lần đầu | 0 | 1 |

HTML giảm 89,9%. Ba lượt đo thời gian trước lần lượt là 444,20, 580,09 và 515,80 ms. Ba lượt sau là 529,45, 348,11 và 321,85 ms. Phiên bản sau tải toàn bộ dữ liệu một lần khi người dùng tìm kiếm, rồi dùng lại cho các lần phân trang và lọc. Đã kiểm tra việc lưu một chỉnh sửa trước khi tải phần còn lại.

## Khởi động và dừng

| Trung vị ba lượt | Trước | Sau |
|---|---:|---:|
| `/health` trả HTTP 200 | 1,611 giây | 1,204 giây |
| `/ready` xác nhận MySQL | 1,946 giây | 1,715 giây |
| Worker online | 3,972 giây | 4,965 giây |
| Đỉnh RSS khi khởi động | 133,55 MiB | 150,20 MiB |
| RSS khi rảnh | 141,67 MiB | 150,20 MiB |
| CPU khi rảnh | 5,88% của một lõi | 2,26% của một lõi |
| Đợi cây tiến trình dừng | 0,868 giây | 2,048 giây |

Trong ba cặp này, HTTP và MySQL sẵn sàng sớm hơn. Worker lên chậm hơn và đỉnh RSS cao hơn. Lần dừng trước dùng lệnh `stop` của trình quản lý nền. Lần dừng sau gửi SIGINT cho tiến trình chạy ở tiền cảnh. Mỗi phép đo CPU nhàn rỗi chỉ lấy mẫu 2,2 giây nên có dao động giữa các lượt.

Kiểm tra riêng trên `127.0.0.2` với cổng tùy chọn. `/health` và `/ready` trả HTTP 200, API quản trị báo đúng worker đang online. Chạy khởi động lần hai giữ nguyên máy chủ và worker hiện có. Một máy chủ thử nghiệm khác vẫn phục vụ trên cổng xung đột sau khi VietDub từ chối khởi động. Hai lượt gửi SIGINT dừng cây tiến trình sau 0,47 và 1,35 giây, cùng trả mã thoát 0. Cả hai lượt giữ nhật ký chẩn đoán đã che thông tin xác thực và không gọi trình duyệt.

Khi đổi địa chỉ MySQL sang một cổng không lắng nghe, `/health` vẫn trả HTTP 200 còn `/ready` trả HTTP 503 với `mysql_stopped`. Worker chờ kết nối MySQL. SIGINT dừng phiên sau 0,47 giây. Một giá trị kiểm thử trong chuỗi truy vấn HTTP không xuất hiện trên Console hoặc trong tệp nhật ký.

## Phạm vi kiểm thử

- Các phép đo chạy trên CPU. Máy thử chưa phát hiện GPU NVIDIA. Chưa có số đo VRAM, CUDA, FP16, BF16 hoặc mã hóa phần cứng.
- Lượt thử media sử dụng ba track có sẵn và mẫu giọng đã tạo để đối chiếu chất lượng đầu ra. Proxy mạng Cloud trả HTTP 403 khi kết nối Zenodo nên chưa đo tách bằng checkpoint-multi BandIt. Chưa đo nhận diện Whisper hay dịch Ollama/Qwen trong lượt này.
- Điều kiện ổ đĩa ở thời điểm thử còn khoảng 0,7 GiB. Bộ kiểm tra dung lượng từ chối chạy qua pipeline cho mẫu 360 giây vì cần khoảng 1,0 GiB. Phép thử mẫu này chạy từng hàm xử lý trên tệp thử cô lập. Các thao tác Windows với `start.bat` và Console chưa được thử trên Windows thật.
