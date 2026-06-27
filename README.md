# Gmail Invoice Checker

這是一個 Python 工具，用 Gmail API 讀取信件內容，從信件本文與 PDF 附件中擷取台灣統一發票號碼，並和你的目標清單比對。

## 功能

- 使用 Gmail API OAuth 登入，不需要把 Gmail 密碼寫在程式裡
- 讀取 Gmail 搜尋條件符合的信件
- 從 `text/plain`、`text/html` 信件本文擷取發票號碼
- 可選擇從 PDF 附件擷取發票號碼
- 支援目標清單 CSV / Excel
- 輸出 Excel 比對報告：
  - `target_compare`: 你的目標清單是否有在 Gmail 找到
  - `found_not_in_target`: Gmail 有找到，但不在你的目標清單
  - `all_found_records`: 所有找到的原始紀錄

## 1. 安裝套件

```bash
pip install -r requirements.txt
```

## 2. 建立 Google OAuth credentials

1. 到 Google Cloud Console 建立 Project
2. Enable Gmail API
3. 建立 OAuth Client ID
4. Application type 選 Desktop app
5. 下載 JSON，放到本資料夾並命名為：

```text
credentials.json
```

## 3. 建立設定檔

```bash
copy config.example.json config.json
```

Linux/macOS:

```bash
cp config.example.json config.json
```

可修改 `config.json`：

```json
{
  "gmail_query": "(發票 OR 電子發票 OR invoice) newer_than:180d",
  "max_messages": 500,
  "target_file": "invoice_targets.csv",
  "output_excel": "invoice_compare_result.xlsx",
  "output_found_csv": "found_invoices.csv",
  "download_pdf_attachments": true
}
```

## 4. 準備目標發票清單

`invoice_targets.csv` 至少要有 `invoice_number` 欄位：

```csv
invoice_number,remark
AB12345678,order 1
CD87654321,order 2
```

## 5. 執行

```bash
python gmail_invoice_checker.py --config config.json
```

第一次執行會開瀏覽器做 Google OAuth 授權，授權完成後會產生 `token.json`，下次不用重新登入。

## 6. 輸出

- `invoice_compare_result.xlsx`
- `found_invoices.csv`

## 注意

- 程式使用 read-only scope，只讀信件，不會修改、刪除或寄信。
- 發票號碼格式目前抓：兩碼大寫英文字母 + 八碼數字，例如 `AB12345678`。
- 如果 PDF 是掃描圖片，不是文字型 PDF，`pypdf` 可能抓不到文字，需要再加 OCR。
