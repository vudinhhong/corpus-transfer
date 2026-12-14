# Hướng dẫn sử dụng corpus-transfer

## 1. Cài đặt

```bash
# Python ≥ 3.10
pip install -e ".[all]"            # từ mã nguồn; hoặc dùng Docker (mục 6)
corpus-transfer --help
```

## 2. Luồng làm việc BRAT → Label Studio

**Bước 1 · Kiểm tra nguồn và tạo bản nháp mapping**

```bash
corpus-transfer inspect \
  --source ./corpus-brat \                 # thư mục .txt/.ann (có thể có thư mục con)
  --source-schema ./annotation.conf \      # tùy chọn; không có thì suy ra từ corpus
  --target-format labelstudio \
  --target-schema ./labelstudio.xml \      # cấu hình dự án Label Studio
  --out ./run
```

Kết quả trong `./run`: `report.html` (lỗi đọc file, offset sai, ID trùng, relation treo, cấu trúc chưa hỗ
trợ, kèm dòng gốc), `mapping.draft.json` (bản nháp) và `mapping.draft.notes.json` (lý do gợi ý).

**Bước 2 · Duyệt mapping**

Mở `mapping.draft.json`. Nhãn trùng tên chính xác được đặt `rename`. Mọi trường hợp khác để
`manual_review`, kèm ứng viên trong `note`. Sửa rồi lưu thành `mapping.approved.json`:

```json
{
  "format_version": 1,
  "span_rules": [
    {"source_label": "PER", "action": "rename", "target_label": "PERSON"},
    {"source_label": "MISC", "action": "drop", "cascade_relations": true}
  ],
  "relation_rules": [
    {"source_label": "WORKS_FOR", "action": "rename_and_swap", "target_label": "EMPLOYS",
     "expect_arg_types": {"source": ["ORGANIZATION"], "target": ["PERSON"]}}
  ],
  "attribute_rules": [{"source_attribute": "Certainty", "action": "drop"}],
  "instance_decisions": [
    {"path": "doc_042/relations/R7", "action": "drop", "reason": "chú thích sai trong nguồn", "by": "Lan"}
  ],
  "excluded_documents": {"doc_099": "chưa rõ giấy phép"},
  "accepted_source_issues": [
    {"code": "UNSUPPORTED_STRUCTURE", "document_id": "doc_007", "reason": "bỏ event, đã thống nhất"}
  ]
}
```

| Thao tác | Ý nghĩa |
|---|---|
| `rename` | Đổi tên nhãn. Nhiều nhãn nguồn gộp vào một nhãn đích sẽ được báo `MAPPING_MERGE` để duyệt. |
| `rename_and_swap` | Đổi nhãn relation và đảo hai đầu mút; kiểm tra kiểu đầu mút sau khi đảo. |
| `drop` | Bỏ nhãn. Với span, `cascade_relations: false` bắt phải quyết định từng relation phụ thuộc. |
| `manual_review` | Giữ lại, chặn chuyển đổi cho tới khi có quyết định theo mẫu. |

Thứ tự ưu tiên: **quyết định theo mẫu → quy tắc theo nhãn → chờ duyệt**. Lệnh `corpus-transfer schema
mapping` in JSON Schema của file mapping.

**Bước 3 · Chuyển đổi**

```bash
corpus-transfer convert --run ./run --mapping ./mapping.approved.json
```

- Không còn lỗi chặn: gói nhập chính thức ở `run/target/target_import.json`. Gói đã được đọc lại qua
  adapter và so với kết quả kỳ vọng (mức kiểm định `readback`).
- Còn lỗi chặn: chỉ có `run/target_draft/` khi dùng `--draft`; mã thoát 1.

**Bước 4 · Nhập vào Label Studio và xuất lại**

Tạo dự án với đúng cấu hình XML, *Import* file `target_import.json`, rồi **ngay lập tức** *Export* →
JSON (trước lượt sửa nhãn đầu tiên). Nếu dự án đã bị sửa, dùng bản export lưu ngay sau import.

**Bước 5 · Kiểm định sau nhập**

```bash
corpus-transfer verify --run ./run --observed ./project-export.json --tool-version 1.23.0
```

Mở `run/report.html`. Mỗi annotation có một trạng thái:

| Trạng thái | Ý nghĩa |
|---|---|
| `preserved` | Giữ đúng. |
| `approved_change` | Thay đổi theo mapping đã duyệt (đổi tên, đảo đối số, bỏ thuộc tính…) và đến đích đúng như vậy. |
| `blocked` | Chưa thể chuyển (chờ duyệt, vi phạm ràng buộc kiểu…). |
| `unexpected_difference` | Khác kết quả kỳ vọng; xem mã lỗi. |
| `ambiguous` | Không đủ căn cứ để ghép (văn bản trùng không có mã, span trùng hệt nhau…). |
| `not_compared` | Văn bản tài liệu đã đổi nên không so vị trí. |

Mã lỗi chính: `INVALID_OFFSET`, `UNKNOWN_LABEL`, `UNSUPPORTED_STRUCTURE`, `DOCUMENT_MATCH_AMBIGUOUS`,
`TEXT_CHANGED`, `SPAN_MISSING`, `SPAN_UNEXPECTED`, `SPAN_LABEL_CHANGED`, `SPAN_BOUNDARY_CHANGED`,
`RELATION_ENDPOINT_MISMATCH`, `RELATION_DIRECTION_CHANGED`, `RELATION_ENDPOINT_MISSING`,
`RELATION_MISSING`, `RELATION_UNEXPECTED`, `MULTIPLE_ANNOTATIONS`.

## 3. INCEpTION

Schema đích là một file profile JSON (tag set của INCEpTION nằm trong dự án, không nằm trong type system):

```json
{"span_type": "de.tudarmstadt.ukp.dkpro.core.api.ner.type.NamedEntity", "span_feature": "value",
 "relation_type": "webanno.custom.Relation", "relation_feature": "label",
 "span_labels": ["PERSON", "ORGANIZATION"], "relation_labels": ["EMPLOYS"]}
```

```bash
corpus-transfer inspect --source ./corpus-brat --target-format inception-xmi \
  --target-schema ./inception-profile.json --out ./run-inc
corpus-transfer convert --run ./run-inc --mapping ./mapping.approved.json   # -> run-inc/target/*.xmi
# Trong INCEpTION: tạo layer tương ứng, import từng file XMI (UIMA CAS XMI, XML 1.0), export lại XMI
corpus-transfer verify --run ./run-inc --observed ./inception-export/
```

Dùng Label Studio làm nguồn: `--source export.json --source-format labelstudio --source-schema config.xml`.
Nếu task có nhiều annotation, chọn bằng `-s annotation=first|last|<email annotator>`.

## 4. So sánh hai phiên bản corpus

```bash
corpus-transfer diff --a corpus-v1/ --b corpus-v2/ --out diff-report
corpus-transfer diff --a v1/ --b export.json --b-format labelstudio --b-schema config.xml --mapping m.json
```

## 5. Giao diện web

```bash
corpus-transfer user add admin --admin --data ./ct-data   # tạo tài khoản đầu tiên
corpus-transfer serve --data ./ct-data                      # http://127.0.0.1:8000, đăng nhập rồi dùng
```

Mỗi người dùng có tài khoản riêng. Dataset, run, tác vụ, định dạng riêng và cấu hình LLM của một người
thì người khác không xem được.

Bốn bước của một run: tạo run (nút **New run** mở hộp thoại, chọn dataset hoặc tải corpus, chọn định dạng
nguồn và đích) → duyệt bảng mapping → tải gói nhập → tải bản export để kiểm định. Các thao tác thêm và sửa
(tạo run, sửa tên/ghi chú, **Change target**, gợi ý LLM, tải dataset, tạo tài khoản, đặt lại mật khẩu) đều
mở trong hộp thoại (modal). Thao tác xóa luôn hỏi xác nhận.

**Định dạng.** Có 10 định dạng có sẵn: BRAT, Label Studio, INCEpTION XMI, doccano, Prodigy, CoNLL/BIO,
Hugging Face token JSONL, PubAnnotation, BioC XML và Generic JSON spans. Trang **Formats** cho phép tự định
nghĩa định dạng `my:<khóa>`: chọn định dạng nền, đổi tùy chọn (ví dụ cột nhãn `tag_col=3` của CoNLL-2003,
tên trường JSON, offset utf16), rồi bấm **Test with sample** để đọc thử một tệp mẫu trước khi lưu. Admin
định nghĩa định dạng `sys:<khóa>` dùng chung cho mọi người trong *Administration → System formats*, và ẩn
được định dạng có sẵn. Run giữ bản sao tùy chọn của định dạng, nên sửa định dạng sau này không ảnh hưởng run cũ.

**Schema của định dạng đích.** Không định dạng nào bắt buộc phải tải schema lên:

- *Label Studio*: nếu đã có dự án, lấy config ở *Settings → Labeling Interface → Code* (hoặc trường
  `label_config` của API `GET /api/projects/<id>/`) và tải lên ô *Target schema*. Khi đó mapping được kiểm tra
  theo đúng nhãn của dự án. Nếu chưa có dự án, để trống: hệ thống sinh `labeling_config.xml` từ các nhãn sau
  mapping và đưa vào gói xuất. Tạo dự án bằng config này rồi mới import gói.
- *INCEpTION*: để trống thì dùng layer mặc định (DKPro NamedEntity, quan hệ `webanno.custom.Relation`). Gói xuất
  kèm `inception-profile.json` liệt kê các tag cần tạo trong dự án.
- Để khỏi tải lại schema mỗi lần, hãy lưu nó vào định dạng riêng: *Formats → New format* → chọn nền (ví dụ
  Label Studio) → dán hoặc tải lên ở mục **Default schema**. Run nào chọn định dạng đó mà không tải schema lên
  sẽ dùng schema đã lưu. Admin cũng làm được như vậy với định dạng hệ thống.

Ô tải tệp có nút ✕ để bỏ tệp đã chọn nhầm.

**Tác vụ nền.** Thẻ tác vụ hiện bước đang chạy, phần trăm, vị trí trong hàng đợi và nhịp tim của worker
("last signal N s ago"). Có thể **Cancel** khi đang chạy và **Retry** khi lỗi. Nếu tiến trình xử lý chết
(hết bộ nhớ, worker bị khởi động lại), tác vụ tự chuyển sang `failed` kèm lý do. Tệp của bạn không bị đổi,
chỉ cần bấm Retry.

## 6. Docker

```bash
cp docker/.env.example docker/.env                       # đổi mật khẩu/token
docker compose -f docker/compose.yaml up -d web worker    # web (gunicorn) + Redis + worker, dữ liệu ở docker/data/web
docker compose -f docker/compose.yaml up -d --scale worker=3   # thêm worker khi nhiều tác vụ
docker compose -f docker/compose.yaml run --rm cli inspect --source /data/corpus ...
docker/integration/bootstrap.sh                          # Label Studio 1.23.0 + INCEpTION 42.6 (ghim digest)
make integration-test                                    # round trip trên công cụ thật
```

## 7. Gợi ý mapping bằng LLM (tùy chọn)

```bash
docker compose -f docker/compose.yaml --profile llm up -d          # Ollama chạy cục bộ
docker compose -f docker/compose.yaml exec ollama ollama pull qwen2.5:7b
export LLM_BASE_URL=http://127.0.0.1:11434/v1 LLM_MODEL=qwen2.5:7b
corpus-transfer suggest --run ./run --guideline src=huong-dan-nguon.md --guideline tgt=huong-dan-dich.md
```

Chỉ gửi danh sách nhãn, định nghĩa và đoạn guideline có ID; không gửi văn bản corpus. Đề xuất bịa nhãn
hoặc trích dẫn ID không tồn tại bị loại hoặc chuyển về `manual_review`. Kết quả là
`mapping.suggested.json`, vẫn phải được người duyệt. Lỗi mạng/timeout không chặn luồng thủ công.
