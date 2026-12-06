# Trạm web thu dữ liệu Bio-Band (`collect_app`)

Trang web chạy trên máy tính (chỉ `127.0.0.1:8090`) để theo dõi và quản lý bản ghi IMU nằm trong flash của vòng tay
Bio-Band ESP32-S3: xem dung lượng/mode/số mẫu theo thời gian thực, đổi mode, gửi `MARK`, tải `.bbin` về máy có kiểm
CRC32 và SHA-256, tự ACK, xuất CSV, xóa phiên. Chạy qua WiFi, cáp USB, hoặc cả hai.

## Chạy

```bat
ThuDuLieu_BioBand.bat
```

hoặc `python tools/collect_app.py [--port 8090] [--no-browser]`. Cần Python 3 (và `pyserial` nếu dùng cáp USB). Dữ
liệu tải về nằm ở `dataset/owner/<ngày>/raw` (`.bbin`) và `.../imported` (CSV).

Trạm web làm việc với vòng tay nạp firmware **ghi log 1 giờ vào flash** (`BIO_REC=1`, các endpoint `/log/*`, `/mark`).
Firmware đó chưa nằm trong repo này; không có nó thì trạm không có gì để đọc.

## Bảng "SOP 20 người"

Theo dõi từng trial của quy trình thu 20 người: chọn mã người S01–S20, bấm ▶ Mark từng trial theo thứ tự rồi ■ END
(19 trial × 2 tay, `HAND_R` ở giữa, `VOID_<mã>` cho trial hỏng). Bộ đếm mark: 77 + 2 cho mỗi VOID. Sau khi tải xong, app
chạy `tools/segment_trials.py` để kiểm thứ tự mark. Danh sách trial lấy từ `tools/make_run_sheets.py`.

## Lưu ý khi dùng

- **Không đổi mode (WALK/RUN/FALL/ADL) giữa phiên** nếu nhãn lấy từ mark: mỗi lần đổi ghi thêm một slot `MODE`.
- **"Dừng & Đóng phiên"** đóng ngay phiên đang ghi; nếu vòng tay đang tạm dừng bằng nút giữ 3 s thì lệnh này không đóng
  phiên. Đóng phiên cuối buổi bằng 3 lần bấm nhanh trên vòng tay.
- Nút xóa chỉ chạy khi máy đã có bản tải **đã verify** của đúng phiên đó, trừ khi bật "Xóa nhanh" (bỏ qua kiểm tra).
  Chép bản raw sang ổ thứ hai trước khi xóa flash.
- Mật khẩu WiFi nhập ở trạm được che khỏi nhật ký serial; vẫn không nên chụp màn hình có mật khẩu.
