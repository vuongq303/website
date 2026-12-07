# Kiểm thử giọng đọc tiếng Việt

Phép thử ngày 6/12/2026 tạo **438/438 mẫu WAV** và **73/73 bản đồng bộ thời lượng** trên mỗi phiên bản. Mỗi lượt gồm 67 hồ sơ Piper và 6 hồ sơ eSpeak NG tương thích với dự án cũ. Có 25 hồ sơ VieNeu chưa chạy được do proxy của môi trường Cloud trả HTTP 403 khi kết nối tới kho trọng số và codec.

## Cách đo

- So sánh commit `4d88930` với mã sau thay đổi. Hai lượt chạy lần lượt trên cùng máy Linux x86-64, giới hạn 4 CPU logic, Python 3.12.14, Piper 1.9.0, ONNX Runtime 1.32.0 và FFmpeg 7.1.5. Lượt mới chạy chế độ `balanced` bằng CPU với 2 luồng cho mỗi mô hình Piper. Máy thử không có CUDA Execution Provider.
- Mỗi giọng đọc sáu mẫu giống nhau, gồm lời chào ngắn, đoạn ba câu, câu hỏi và cảm thán, hội thoại có dấu câu, tên riêng kèm ngày giờ và nhiệt độ, lời thoại diễn đạt cảm xúc. Lượt mới phát âm cả từ “tháng” và “năm” ở ngày hợp lệ có dạng `ngày DD/MM/YYYY`, nên tổng thời lượng âm thanh tăng.
- Sáu WAV của mỗi giọng được kiểm tra thời lượng, biên độ đỉnh, RMS và tỷ lệ cửa sổ âm lượng thấp. Câu hỏi và cảm thán được tăng tốc 1,10 lần bằng Rubber Band, rồi đo sai số thời lượng so với thời lượng WAV gốc chia cho 1,10. Mức đỉnh trong bảng là mức đỉnh mẫu số, đơn vị dBFS.
- Giây CPU chỉ tính tiến trình Python. Đỉnh RSS là giá trị lớn nhất lấy mẫu sau mỗi giọng. Chuyển giọng gồm sáu lần luân phiên hai mô hình VAIS và VIVOS trên một đối tượng. Phép đo tạo mới đối tượng dùng lại VAIS ba lần trong cùng tiến trình. Các cặp thời gian dưới đây là một lượt đo trên môi trường này.

Có thể chạy lại trên máy đã cài giọng bằng `python -m tools.benchmark_tts --piper models/piper --revision current --output tts-voices.json`. Thêm `--legacy` nếu muốn đo các hồ sơ eSpeak đang có sẵn.

## Kết quả trước và sau

| Chỉ số | Trước | Sau |
|---|---:|---:|
| Mẫu WAV hợp lệ | 438/438 | 438/438 |
| Bản đồng bộ thời lượng hoàn tất | 73/73 | 73/73 |
| Tổng thời gian kiểm thử 73 giọng | 85,26 giây | 86,38 giây |
| Tổng thời gian gọi tổng hợp WAV | 72,39 giây | 75,20 giây |
| Tổng âm thanh được tạo | 2.714,05 giây | 2.762,52 giây |
| Tổng giây CPU của Python | 280,90 | 133,14 |
| Đỉnh RSS lấy mẫu | 832,90 MiB | 626,35 MiB |
| Trung vị luân phiên VAIS/VIVOS | 60,42 ms | 34,20 ms |
| Trung vị tạo đối tượng VAIS mới trong cùng tiến trình | 193,10 ms | 34,56 ms |
| Số lượt nạp mô hình trong cả bộ đo và phép thử chuyển giọng | 8 | 4 |
| Sai số thời lượng trung vị của 73 mẫu 1,10 lần | 25,12 ms | 24,95 ms |
| Sai số tuyệt đối lớn nhất của 73 mẫu 1,10 lần | 35,36 ms | 35,82 ms |

Lượt mới dùng lại phiên mô hình đã nạp ở 407 trên 411 lượt truy cập Piper, tương ứng 99,03%. Giây CPU giảm 52,6% và đỉnh RSS lấy mẫu giảm 24,8%. Toàn bộ phép thử mất thêm 1,12 giây và tạo thêm 48,47 giây âm thanh. Mỗi tiến trình xử lý giữ các phiên TTS trong phạm vi của nó. Kết quả tạo lại đối tượng VAIS phản ánh việc dùng lại mô hình trong cùng tiến trình.

## Phát âm và nhận diện giọng

- Piper VAIS 1000 tạo đủ sáu mẫu và không phát cảnh báo thiếu ký hiệu phiên âm. Nhận dạng độc lập bằng Zipformer tiếng Việt trên câu ngày giờ cho kết quả giống nhau giữa WAV gốc và WAV tăng tốc 1,10 lần. Kết quả có đủ “tháng mười một năm”, “Nguyễn Thu Hà”, “Huế tới Đà Nẵng”, “tám giờ ba mươi phút” và “hai mươi bảy độ C”. Bản trước thiếu từ chỉ tháng và năm. Lượt mới chỉ chuẩn hóa bản đọc, giữ nguyên chữ số và dấu gạch chéo trong văn bản dự án. [Zipformer tiếng Việt](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models)
- 65 hồ sơ VIVOS dùng 65 ID người nói của mô hình gốc. Khi đặt hai tham số nhiễu của Piper bằng 0, một câu thử cho 65 hash WAV khác nhau. Lặp lại ID 0 cho cùng hash. Nhà phát hành không công bố giới tính từng người nói. [Mô hình VIVOS](https://github.com/k2-fsa/sherpa-onnx/releases/tag/tts-models)
- VIVOS và 25hours tạo đủ WAV nhưng vẫn phát cảnh báo thiếu ký hiệu phiên âm ở cả sáu mẫu. Nhận dạng kiểm tra vài ID VIVOS và mẫu 25hours còn nhầm dấu và tên riêng, trên cả WAV gốc và WAV đồng bộ. Các hồ sơ này có thể dùng cho dự án tương thích. VAIS là lựa chọn tự động trong số các mô hình Piper.
- Chênh lệch từ nhận dạng ở các câu cảm thán ngắn xuất hiện cả trước và sau đồng bộ. Chất giọng, cách thể hiện cảm xúc, ngắt câu tự nhiên và mức độ dễ nghe vẫn chưa được người nghe đánh giá. Sáu hồ sơ eSpeak NG phục vụ dự án cũ và không có trong trình chọn giọng neural.

## Từng giọng đã tạo âm thanh

Thời gian tổng hợp là tổng sáu lần gọi trực tiếp, tính cả lần nạp đầu nếu có. Thời lượng WAV, số cảnh báo, sai số và đỉnh mẫu sau khi đồng bộ là kết quả của lượt sau, trừ khi cột ghi hai lượt. Tất cả hàng có `6/6` đều tạo được WAV có tín hiệu và có một bản đồng bộ hoàn tất.

| ID giọng | WAV mới | Tổng hợp trước → sau (giây) | Âm thanh mới (giây) | Cảnh báo phiên âm trước → sau | Sai số 1,10× (ms) | Đỉnh mẫu 1,10× (dBFS) |
|---|---:|---:|---:|---:|---:|---:|
| `vi_VN-vais1000-medium` | 6/6 | 2,803 → 1,886 | 30,33 | 0 → 0 | 31,55 | -4,44 |
| `vi_VN-25hours_single-low` | 6/6 | 2,209 → 1,972 | 37,82 | 93 → 90 | 35,82 | -6,66 |
| `vi_VN-vivos-x_low` | 6/6 | 1,558 → 1,657 | 43,37 | 93 → 90 | 22,35 | -4,77 |
| `vi_VN-vivos-x_low--1` | 6/6 | 1,320 → 1,189 | 42,09 | 93 → 90 | 22,82 | -4,39 |
| `vi_VN-vivos-x_low--2` | 6/6 | 1,611 → 1,237 | 44,12 | 93 → 90 | 25,32 | -5,73 |
| `vi_VN-vivos-x_low--3` | 6/6 | 1,167 → 1,137 | 35,56 | 93 → 90 | 23,69 | -4,22 |
| `vi_VN-vivos-x_low--4` | 6/6 | 1,111 → 1,093 | 38,70 | 93 → 90 | 23,66 | -4,69 |
| `vi_VN-vivos-x_low--5` | 6/6 | 0,957 → 0,798 | 29,50 | 93 → 90 | 25,36 | -3,20 |
| `vi_VN-vivos-x_low--6` | 6/6 | 1,021 → 1,174 | 40,72 | 93 → 90 | 19,44 | -5,80 |
| `vi_VN-vivos-x_low--7` | 6/6 | 0,766 → 0,908 | 32,01 | 93 → 90 | 23,68 | -3,37 |
| `vi_VN-vivos-x_low--8` | 6/6 | 1,874 → 1,333 | 47,90 | 93 → 90 | 19,81 | -4,80 |
| `vi_VN-vivos-x_low--9` | 6/6 | 1,019 → 1,096 | 37,80 | 93 → 90 | 22,10 | -6,96 |
| `vi_VN-vivos-x_low--10` | 6/6 | 0,985 → 1,048 | 37,63 | 93 → 90 | 22,31 | -5,74 |
| `vi_VN-vivos-x_low--11` | 6/6 | 1,014 → 0,944 | 34,08 | 93 → 90 | 24,95 | -6,17 |
| `vi_VN-vivos-x_low--12` | 6/6 | 1,105 → 1,140 | 41,10 | 93 → 90 | 28,08 | -4,67 |
| `vi_VN-vivos-x_low--13` | 6/6 | 1,072 → 1,119 | 33,60 | 93 → 90 | 24,93 | -4,60 |
| `vi_VN-vivos-x_low--14` | 6/6 | 1,042 → 1,229 | 40,25 | 93 → 90 | 32,01 | -3,53 |
| `vi_VN-vivos-x_low--15` | 6/6 | 1,048 → 0,982 | 35,56 | 93 → 90 | 31,87 | -5,89 |
| `vi_VN-vivos-x_low--16` | 6/6 | 0,809 → 1,056 | 36,20 | 93 → 90 | 28,01 | -5,25 |
| `vi_VN-vivos-x_low--17` | 6/6 | 0,932 → 1,081 | 40,14 | 93 → 90 | 26,41 | -4,47 |
| `vi_VN-vivos-x_low--18` | 6/6 | 0,805 → 1,101 | 38,30 | 93 → 90 | 30,78 | -5,58 |
| `vi_VN-vivos-x_low--19` | 6/6 | 0,660 → 1,087 | 37,92 | 93 → 90 | 22,84 | -6,35 |
| `vi_VN-vivos-x_low--20` | 6/6 | 0,818 → 1,160 | 36,24 | 93 → 90 | 27,01 | -5,27 |
| `vi_VN-vivos-x_low--21` | 6/6 | 0,871 → 1,082 | 39,53 | 93 → 90 | 24,89 | -5,15 |
| `vi_VN-vivos-x_low--22` | 6/6 | 0,800 → 0,924 | 34,78 | 93 → 90 | 23,74 | -3,67 |
| `vi_VN-vivos-x_low--23` | 6/6 | 0,921 → 1,181 | 38,32 | 93 → 90 | 33,74 | -4,33 |
| `vi_VN-vivos-x_low--24` | 6/6 | 0,834 → 1,027 | 36,64 | 93 → 90 | 22,60 | -5,00 |
| `vi_VN-vivos-x_low--25` | 6/6 | 0,923 → 0,942 | 35,66 | 93 → 90 | 26,88 | -5,36 |
| `vi_VN-vivos-x_low--26` | 6/6 | 0,873 → 0,998 | 38,32 | 93 → 90 | 28,33 | -5,92 |
| `vi_VN-vivos-x_low--27` | 6/6 | 1,064 → 1,174 | 40,28 | 93 → 90 | 29,99 | -4,07 |
| `vi_VN-vivos-x_low--28` | 6/6 | 1,263 → 0,979 | 38,11 | 93 → 90 | 27,39 | -6,75 |
| `vi_VN-vivos-x_low--29` | 6/6 | 0,991 → 1,079 | 37,15 | 93 → 90 | 29,01 | -5,51 |
| `vi_VN-vivos-x_low--30` | 6/6 | 0,650 → 0,999 | 35,04 | 93 → 90 | 27,59 | -4,51 |
| `vi_VN-vivos-x_low--31` | 6/6 | 0,832 → 1,116 | 39,08 | 93 → 90 | 25,97 | -5,36 |
| `vi_VN-vivos-x_low--32` | 6/6 | 0,848 → 1,077 | 41,76 | 93 → 90 | 29,21 | -4,59 |
| `vi_VN-vivos-x_low--33` | 6/6 | 0,874 → 1,105 | 40,14 | 93 → 90 | 25,87 | -4,75 |
| `vi_VN-vivos-x_low--34` | 6/6 | 0,842 → 1,109 | 40,65 | 93 → 90 | 23,70 | -5,13 |
| `vi_VN-vivos-x_low--35` | 6/6 | 0,955 → 0,982 | 33,36 | 93 → 90 | 22,07 | -4,79 |
| `vi_VN-vivos-x_low--36` | 6/6 | 0,811 → 1,057 | 35,40 | 93 → 90 | 23,32 | -4,71 |
| `vi_VN-vivos-x_low--37` | 6/6 | 0,856 → 1,217 | 41,63 | 93 → 90 | 27,13 | -4,40 |
| `vi_VN-vivos-x_low--38` | 6/6 | 0,850 → 1,059 | 38,28 | 93 → 90 | 24,63 | -5,54 |
| `vi_VN-vivos-x_low--39` | 6/6 | 0,974 → 0,909 | 34,56 | 93 → 90 | 22,64 | -5,82 |
| `vi_VN-vivos-x_low--40` | 6/6 | 0,959 → 1,219 | 43,28 | 93 → 90 | 22,23 | -5,73 |
| `vi_VN-vivos-x_low--41` | 6/6 | 0,652 → 1,000 | 35,52 | 93 → 90 | 17,54 | -5,63 |
| `vi_VN-vivos-x_low--42` | 6/6 | 0,847 → 1,237 | 43,64 | 93 → 90 | 20,84 | -6,95 |
| `vi_VN-vivos-x_low--43` | 6/6 | 1,175 → 0,942 | 35,92 | 93 → 90 | 25,85 | -5,31 |
| `vi_VN-vivos-x_low--44` | 6/6 | 1,207 → 1,053 | 37,15 | 93 → 90 | 19,75 | -5,61 |
| `vi_VN-vivos-x_low--45` | 6/6 | 1,098 → 1,122 | 38,28 | 93 → 90 | 25,34 | -6,00 |
| `vi_VN-vivos-x_low--46` | 6/6 | 1,241 → 1,308 | 40,09 | 93 → 90 | 23,07 | -5,51 |
| `vi_VN-vivos-x_low--47` | 6/6 | 0,608 → 0,938 | 31,85 | 93 → 90 | 29,28 | -4,73 |
| `vi_VN-vivos-x_low--48` | 6/6 | 0,869 → 1,146 | 37,05 | 93 → 90 | 25,81 | -5,29 |
| `vi_VN-vivos-x_low--49` | 6/6 | 1,290 → 1,142 | 37,36 | 93 → 90 | 26,21 | -6,34 |
| `vi_VN-vivos-x_low--50` | 6/6 | 1,307 → 1,022 | 35,39 | 93 → 90 | 17,98 | -5,46 |
| `vi_VN-vivos-x_low--51` | 6/6 | 1,033 → 0,985 | 36,75 | 93 → 90 | 24,69 | -5,80 |
| `vi_VN-vivos-x_low--52` | 6/6 | 1,261 → 0,943 | 35,02 | 93 → 90 | 23,06 | -5,18 |
| `vi_VN-vivos-x_low--53` | 6/6 | 0,941 → 1,027 | 36,60 | 93 → 90 | 22,11 | -4,79 |
| `vi_VN-vivos-x_low--54` | 6/6 | 0,799 → 0,881 | 31,92 | 93 → 90 | 24,30 | -7,94 |
| `vi_VN-vivos-x_low--55` | 6/6 | 0,807 → 1,139 | 42,01 | 93 → 90 | 20,53 | -6,64 |
| `vi_VN-vivos-x_low--56` | 6/6 | 1,055 → 0,978 | 37,10 | 93 → 90 | 27,85 | -6,85 |
| `vi_VN-vivos-x_low--57` | 6/6 | 1,343 → 1,070 | 39,31 | 93 → 90 | 27,22 | -5,78 |
| `vi_VN-vivos-x_low--58` | 6/6 | 1,435 → 1,252 | 41,36 | 93 → 90 | 30,78 | -4,47 |
| `vi_VN-vivos-x_low--59` | 6/6 | 1,006 → 1,092 | 35,82 | 93 → 90 | 29,99 | -6,43 |
| `vi_VN-vivos-x_low--60` | 6/6 | 1,360 → 1,026 | 37,84 | 93 → 90 | 32,19 | -5,24 |
| `vi_VN-vivos-x_low--61` | 6/6 | 0,889 → 1,204 | 41,13 | 93 → 90 | 30,42 | -5,76 |
| `vi_VN-vivos-x_low--62` | 6/6 | 1,094 → 1,243 | 44,57 | 93 → 90 | 27,54 | -5,45 |
| `vi_VN-vivos-x_low--63` | 6/6 | 1,222 → 0,997 | 36,08 | 93 → 90 | 31,55 | -2,83 |
| `vi_VN-vivos-x_low--64` | 6/6 | 1,592 → 1,276 | 46,81 | 93 → 90 | 34,46 | -5,21 |
| `espeak-vi-north-female` | 6/6 | 0,121 → 0,092 | 35,50 | 0 → 0 | 0,00 | -4,53 |
| `espeak-vi-north-male` | 6/6 | 0,086 → 0,081 | 35,47 | 0 → 0 | -0,01 | -4,86 |
| `espeak-vi-central-female` | 6/6 | 0,090 → 0,088 | 35,76 | 0 → 0 | -0,00 | -5,79 |
| `espeak-vi-central-male` | 6/6 | 0,084 → 0,085 | 35,67 | 0 → 0 | 0,00 | -3,92 |
| `espeak-vi-south-female` | 6/6 | 0,082 → 0,084 | 36,33 | 0 → 0 | -0,01 | -5,72 |
| `espeak-vi-south-male` | 6/6 | 0,099 → 0,080 | 36,33 | 0 → 0 | -0,01 | -4,13 |

## Hồ sơ VieNeu chưa tạo âm thanh

Giới tính, vùng và phong cách trong bảng lấy từ danh mục phát hành của SDK 3.8.7. Chưa có WAV, số đo chuyển giọng hay kết quả cho ba hiệu ứng cười, thở dài, hắng giọng. Cả hai kho tải bị proxy Cloud chặn kết nối bằng HTTP 403 trong lượt thử. Các hồ sơ này cần ONNX và codec ở máy cài đặt để tổng hợp. [SDK VieNeu](https://github.com/pnnbao97/VieNeu-TTS) · [Trọng số](https://huggingface.co/pnnbao-ump/VieNeu-TTS-v3-Turbo) · [Codec](https://huggingface.co/OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX)

| Giọng VieNeu | Giới tính | Vùng | Phong cách |
|---|---|---|---|
| Hải Đăng | Nam | Miền Bắc | Tự nhiên |
| Adam bựa | Nam | Miền Bắc | Tự nhiên |
| Trúc Ly | Nữ | Miền Bắc | Tự nhiên |
| Thiện Minh | Nam | Miền Bắc | Kể chuyện |
| Mai Anh | Nữ | Miền Bắc | Tin tức |
| Thùy Dung | Nữ | Miền Nam | Tin tức |
| Thiền Tâm Đức | Nam | Miền Bắc | Kể chuyện |
| Ngọc Huyền | Nữ | Miền Bắc | Tự nhiên |
| Quang Sơn | Nam | Miền Trung | Tự nhiên |
| Ngọc Trân | Nữ | Miền Trung | Tự nhiên |
| Minh Đức | Nam | Miền Bắc | Tin tức |
| Phạm Tuyên | Nam | Miền Bắc | Tự nhiên |
| Thái Sơn | Nam | Miền Nam | Kể chuyện |
| Xuân Vĩnh | Nam | Miền Bắc | Tự nhiên |
| Thanh Bình | Nam | Miền Bắc | Kể chuyện |
| Ngọc Linh | Nữ | Miền Bắc | Kể chuyện |
| Đoan Trang | Nữ | Miền Bắc | Tự nhiên |
| Thục Đoan | Nữ | Miền Nam | Kể chuyện |
| Minh Triết | Nam | Miền Nam | Tin tức |
| Mỹ Duyên | Nữ | Miền Nam | Kể chuyện |
| Quỳnh Anh | Nữ | Miền Bắc | Kể chuyện |
| Đức Trí | Nam | Miền Nam | Kể chuyện |
| Kim Thanh | Nữ | Miền Nam | Kể chuyện |
| Adam | Nam | Miền Nam | Tự nhiên |
| Quốc Tuấn | Nam | Miền Bắc | Tự nhiên |
