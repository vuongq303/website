# Kiểm thử chức năng nghe thử giọng đọc

Ngày 7/12/2026, API và worker chạy trên Linux với MySQL 8.0.46 và hai slot xử lý. Lượt kiểm thử yêu cầu nghe thử qua HTTP, lấy trạng thái từ máy chủ rồi tải và đọc WAV PCM16. Cả **73/73 hồ sơ đã cài** đều tạo WAV có tín hiệu âm thanh.

| Mô hình | Hồ sơ hoàn tất |
|---|---:|
| Piper VAIS 1000 | 1/1 |
| Piper VIVOS | 65/65 |
| Piper 25hours | 1/1 |
| eSpeak NG cho dự án cũ | 6/6 |

Client gửi tối đa ba yêu cầu đồng thời. Lượt kiểm thử toàn bộ hồ sơ mất 45,49 giây. Thời gian trung vị từ khi gửi yêu cầu đến khi tải được WAV là 1,77 giây, phân vị 95 là 2,66 giây. WAV dài từ 5,58 đến 9,87 giây. Xem các mẫu câu và cảnh báo phát âm ở [báo cáo kiểm thử từng giọng](tts-voices.md).

## Dùng lại âm thanh và thay đổi thiết lập

| Kiểm tra với Piper VAIS 1000 | Kết quả |
|---|---|
| Tạo lần đầu và nghe lại cùng thiết lập | 1,486 giây → 0,177 giây. Hai tệp WAV trùng từng byte |
| Tốc độ 1,35 lần | Thời lượng WAV từ 4,366 giây còn 3,890 giây. Lần nghe lại mất 0,174 giây và trả đúng WAV đã lưu |
| Cao độ tăng 4 bán cung | Tần số cơ bản trung vị ước tính từ 225,0 Hz lên 282,7 Hz. Thời lượng từ 4,366 giây thành 4,378 giây |
| Cùng văn bản và thiết lập từ tài khoản khác | Lần đầu tạo WAV riêng. Lần sau dùng cache của tài khoản đó |

Hai lần nghe lại đi qua nhánh đọc cache của worker. Nhật ký cho thấy cả hai lần phục vụ WAV mà không chạy tiến trình con tạo giọng. Số đo thời gian cho một câu kiểm thử gồm cả phần thăm dò trạng thái qua HTTP.

## Trạng thái tác vụ và quyền truy cập

- Yêu cầu hủy hoàn tất ở trạng thái `cancelled`. URL âm thanh của yêu cầu đã hủy trả HTTP 404. Hai lần yêu cầu thử lại cùng nhận một mã tác vụ mới, sau đó tải được WAV dài 23,156 giây.
- Đầu vào chỉ gồm dấu cách kết thúc ở trạng thái `failed` với thông báo “Cần có văn bản để tạo giọng nói.” ID giọng không hợp lệ và tốc độ ngoài phạm vi đều trả HTTP 422.
- Tải WAV khi chưa đăng nhập trả HTTP 401. Tài khoản khác nhận HTTP 404 với cả trạng thái và âm thanh. Yêu cầu đọc một phần tệp WAV trả HTTP 206.
- Trình duyệt phát WAV Piper và đồng hồ phát tiến tới 0,43 giây. Khi tệp WAV kiểm thử bị cắt mất một byte, API chuyển sang `failed` và URL âm thanh trả HTTP 404. Yêu cầu thử lại lấy được đúng WAV gốc từ cache.
- Tạo lại giọng cho một đoạn trên dòng thời gian trước và sau khi sửa bản dịch đã lưu cho hai WAV PCM hợp lệ có dữ liệu khác nhau.

## Tải đồng thời và phục hồi

- 24 lượt nghe liên tiếp dùng cache và trả về cùng dữ liệu WAV. Tám yêu cầu mới gửi đồng thời đều tạo được WAV. Trong lượt đo tám yêu cầu, `/health` trả HTTP 200 ở cả 31 lần kiểm tra, với thời gian phản hồi trung vị 9,0 ms và tối đa 32,3 ms.
- RAM của cây tiến trình ứng dụng lúc nhàn rỗi là 170,8 MiB và đỉnh quan sát được là 556,4 MiB. Lượt đo dùng khoảng 15,02 giây CPU trong 8,17 giây thực, tương đương trung bình 1,84 lõi. Đây là số liệu lấy mẫu ở bước thời gian 40 ms.
- Một mô hình Piper cố tình bị làm hỏng tạo trạng thái `failed` cùng thông báo lỗi. Khôi phục trọng số rồi thử lại tạo được WAV. Yêu cầu đang chạy được hủy và tiến trình con kết thúc. Với tiến trình con cố tình bị treo, watchdog dừng tác vụ và trả lỗi timeout, sau đó worker vẫn tạo được WAV cho yêu cầu tiếp theo.
- Gửi tín hiệu Ctrl+C khi đang tạo giọng đóng cổng và dừng các tiến trình ứng dụng trong 0,89 giây. Khởi động lại trên cùng cổng tiếp tục hai yêu cầu bị gián đoạn theo ID ban đầu và tạo được WAV.

Các phép thử dùng CPU trên Linux. Chưa chạy trực tiếp trên Windows hoặc NVIDIA CUDA. Proxy Cloud từ chối kết nối tới kho trọng số và codec VieNeu với HTTP 403, nên 25 hồ sơ VieNeu chưa được kiểm thử trong lượt này.
