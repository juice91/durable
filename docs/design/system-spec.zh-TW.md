# 本方案 系統規格文件

> 版本：2026-12-13 · 依版本 0.8.0、commit `9c59f74e` 核對 · English: [system-spec.md](./system-spec.md)

## 目的、範圍與讀者

本文件規定本方案（Durable）的功能與非功能需求，作為開發、測試與驗收的依據。本方案是一套可自架的平台，用來建立、執行與觀測 AI Agent 及其工作流。每一次執行都是資料庫中的一筆持久紀錄。行程中斷時，執行紀錄仍然保留，執行會繼續完成，或以說明原因的狀態結束。因中斷而結果不明的外部動作不會再次送出（適用範圍見 NFR-2）。

範圍是上列版本的程式碼所具備的功能：Agent 與版本、執行與對話、工具與 MCP、工作流與審批、知識庫與記憶、防護、評測、排程與 webhook、其他程式的存取、秘密與連結帳號、Architect 與協作 Agent 的 Agent、觀測、Studio 介面、身分與多租戶。未加標籤的需求即已實作。程式碼尚未具備的項目只在文末「規劃中」列一次。

讀者：平台工程師（實作與驗收）、產品與專案負責人（範圍確認）、導入團隊（理解系統能做什麼、不能做什麼）。架構決策與理由見[《架構設計文件》](./architecture.zh-TW.md)；開發方法見[《AI 輔助開發流程方法》](./ai-assisted-development.zh-TW.md)。

## 名詞定義與角色

| 名詞 | 定義 |
| --- | --- |
| 租戶（Tenant） | 資料與權限的最外層隔離單位。所有查詢都以呼叫者的租戶過濾。其他租戶的 id 回 404。 |
| Agent | 一份宣告式規格：指示、模型、工具、處理器、知識庫、記憶、輸出、審批與上限設定。有草稿與不可修改的已發布版本。 |
| 版本（Version） | Agent 或工作流發布後的不可變快照。版本可比較、可還原。一次執行綁定一個版本或一份草稿快照。 |
| 執行（Run） | 一次 Agent、工具、對話回合、工作流、評測或背景工作的執行紀錄。一個執行對應一個持久工作流，id 相同。 |
| 事件（Event） | 在執行中依序號（`seq`）寫入的紀錄：模型請求、工具呼叫、步驟、終態等。每個事件有唯一的 `event_key`。重放時回傳既有列。 |
| 步驟（Step） | 持久執行引擎記錄的最小可重放單位。輸出一旦寫入，重放時不再執行。在寫入之前中斷的步驟會重新執行。 |
| 副作用（Side effect） | 改變外部系統狀態的呼叫。以「預留、呼叫、完成」三段記錄。若行程在結果記錄前停止，不會重做該呼叫，除非工具宣告為冪等（見 NFR-2）。 |
| 工具（Tool） | Agent 或工作流可呼叫的函式：平台內建工具、MCP 伺服器的工具，或另一個已發布的 Agent 或工作流。 |
| MCP 伺服器 | 租戶的外部工具伺服器（Streamable HTTP）：以 URL 註冊，或從目錄安裝並由平台執行。 |
| 工作流（Workflow） | 由具型別步驟組成的宣告式流程圖。分支與迴圈條件是資料比對，不是程式碼。 |
| 審批（Approval） | 等待人員決定的節點：工作流步驟，或 Agent 受管制的工具呼叫。同意、拒絕、超時三者只有一個生效。 |
| 知識庫（Knowledge base） | 租戶的文件集合。文件經抽取、切塊、嵌入後供檢索。檢索結果帶引用。 |
| 記憶（Memory） | 跨回合保留的資訊：工作記憶、觀察記憶、語意回想，以及多個 Agent 共用的共享記憶庫。 |
| 對話（Conversation） | 一串有歷史的 Agent 執行。同一對話同時只允許一個進行中的回合。 |
| 處理器（Processor） | 掛在 Agent 上的宣告式防護：PII 遮罩、正規表達式封鎖、長度限制、內容審核。 |
| 秘密（Secret） | 租戶的具名憑證，加密保存，以 `secret:<name>` 參照。 |
| Architect | 內建的 Agent，把一般語言的需求轉成 Agent 或工作流。 |
| Studio | 操作介面（Next.js）。 |
| 控制層（API） | FastAPI 服務：驗證、授權、記錄執行、排入佇列、事件串流。不執行任何 Agent 邏輯。 |
| 執行層（Worker） | 承載持久執行引擎與 Agent 執行環境的行程。從佇列取出執行並逐步落地。 |

租戶角色：**admin**、**editor**、**viewer**。角色在使用 OpenFGA 政策時強制執行（FR-11.5）。對審批做決定的人是**審批者**：這是可授予於單一 Agent 或工作流的關係。**終端使用者**透過對話或其他前端與 Agent 互動。**外部程式**以金鑰使用 API。

## 功能需求

每條需求標注對應的 API、模組或設定。API 路徑相對於 `/api/v1`；`/healthz` 與 `/.well-known` 下的路徑除外。

### FR-1 Agent 與版本

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-1.1 | 建立、列出、讀取、更新 Agent 草稿 | `POST/GET /agents`、`GET/PATCH /agents/{id}` |
| FR-1.2 | 發布為不可修改的版本。發布時檢查模型允許清單、所參照的工具、MCP 伺服器、知識庫與記憶庫、RE2 模式與提示佔位符 | `POST /agents/{id}/versions` |
| FR-1.3 | 比較任兩個版本。把舊版本還原為新版本並記錄來源 | `GET /agents/{id}/versions/compare`、`POST /agents/{id}/versions/{n}/restore` |
| FR-1.4 | 列出允許的模型。執行時可指定模型覆寫、模型設定、版本或草稿 | `GET /models`、`runs.draft_spec` |
| FR-1.5 | Agent 宣告請求上下文欄位。執行時驗證客戶端傳入的上下文。`tenant_id`、`user_id`、`run_id` 為保留字，不接受客戶端輸入 | `GET /agents/{id}/request-context`、`POST /agents/{id}/request-context/validate` |
| FR-1.6 | Agent 可宣告回答的 JSON Schema、需要審批的工具呼叫、單次執行上限（請求數、工具呼叫數、token、成本），以及最多三個備援模型 | `AgentSpec.output`、`approvals`、`limits`、`fallback_models` |
| FR-1.7 | 封存與取消封存 Agent | `POST /agents/{id}/archive`、`POST /agents/{id}/unarchive` |
| FR-1.8 | 定義類資源（Agent、工作流、排程、評測集與案例、評分器、來源連線、來源、MCP 伺服器、記憶庫）帶修訂版本。`If-Match` 過期的寫入回 412 且不寫入。不帶 `If-Match` 的寫入會被接受，除非開啟 `EAP_REQUIRE_IF_MATCH`（預設關閉） | `ETag` / `If-Match`、`eap_api.concurrency` |

### FR-2 執行與事件串流

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-2.1 | 啟動 Agent 執行。由呼叫端提供 `run_id` 以便冪等重試。建立時回 201；同一 `run_id` 與輸入再次送出回 200 與已記錄的執行；同一 `run_id` 但輸入不同回 409 | `POST /agents/{id}/runs` |
| FR-2.2 | 列出與讀取執行。儲存的狀態為 `queued`、`running`、`completed`、`skipped`、`failed`、`needs_attention`。執行中的執行在適用時顯示為 `recovering`、`waiting_approval` 或 `sleeping` | `GET /runs`、`GET /runs/{id}` |
| FR-2.3 | 重放持久事件日誌。事件 `seq` 連續無空洞，`event_key` 唯一 | `GET /runs/{id}/events?after_seq=` |
| FR-2.4 | SSE 即時串流：先重放 `Last-Event-ID` 或 `after_seq` 之後的事件，再送即時事件與 token 增量。每 10 秒一次心跳。非整數 `Last-Event-ID` 回 400 | `GET /runs/{id}/stream` |
| FR-2.5 | 每次模型請求記錄 token 與計價成本，與事件同一交易寫入。執行列帶總量。沒有價格的模型只記錄用量，不記成本 | `run_model_requests`、`config/model-prices.json` |
| FR-2.6 | 每次執行提供含 token 與成本的 span 樹，由持久事件建立 | `GET /runs/{id}/trace` |
| FR-2.7 | 工具可單獨測試執行，沿用同一套允許清單與副作用規則 | `POST /tools/{id}/runs`、`eap.tool_run` |
| FR-2.8 | 取消執行及其子執行。哪些執行會被拒絕、結果不明的副作用如何結束，見介面規格 | `POST /runs/{id}/cancel` |
| FR-2.9 | 在聊天訊息附加檔案：圖片、PDF、純文字、Markdown、CSV 與 JSON，每則訊息最多 5 個、每個最大 10 MiB（預設）。內容存放於檔案系統或 S3 相容儲存，不存資料庫 | `POST /attachments`、`EAP_CHAT_ATTACHMENT_MAX_BYTES`、`EAP_BLOB_BACKEND` |
| FR-2.10 | 對訊息或追蹤給予回饋 | `PUT /conversations/{id}/messages/{message_id}/feedback`、`POST /traces/{id}/feedback` |

### FR-3 對話

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-3.1 | 建立、列出、讀取、更新、刪除對話。對話綁定一個 Agent 與一個 resource（使用者） | `/conversations`、`POST /agents/{id}/conversations` |
| FR-3.2 | 在對話中啟動一個回合。同一對話同時只有一個進行中的回合，在對話列鎖下強制 | `POST /conversations/{id}/runs` |
| FR-3.3 | 歷史裁剪：預設最近 20 回合（1–200），可設 token 上限。歷史總量預設上限 1,000,000 bytes | `HistoryConfig`、`EAP_MAX_HISTORY_BYTES` |
| FR-3.4 | 複製對話 | `POST /conversations/{id}/clone` |

### FR-4 工具與 MCP

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-4.1 | 列出工具目錄：內建工具與 Agent 使用中的 MCP 工具。設定 `EAP_ALLOWED_TOOLS` 時，限制 Agent 與工作流可使用的工具 | `GET /tools` |
| FR-4.2 | Worker 加入 Agent 未列出的平台工具：掛知識庫時的 `retrieve`、有可寫工作記憶時的 `update_working_memory`、掛共享記憶庫時的記憶工具。這些名稱為保留名稱 | `eap_worker.platform_tools`、`memory.py`、`shared_memory.py` |
| FR-4.3 | 註冊 MCP 伺服器（Streamable HTTP）：建立、列出、讀取、更新、刪除、連線測試。標頭秘密以 AES-GCM 加密，支援金鑰輪替，永不回傳 | `/mcp-servers`、`EAP_SECRETS_KEY`、`EAP_SECRETS_OLD_KEYS` |
| FR-4.4 | Agent 執行可呼叫已註冊伺服器的工具。呼叫預設 60 秒逾時 | `eap_worker.mcp`、`EAP_MCP_TIMEOUT_SECONDS` |
| FR-4.5 | 瀏覽 MCP 伺服器目錄並新增。套件型項目以受管理伺服器執行，需要 Kubernetes；遠端型項目以 URL 註冊 | `GET /mcp-catalog`、`POST /mcp-servers/from-catalog` |
| FR-4.6 | 受管理伺服器可啟動、停止、重啟，並顯示狀態與日誌。閒置 30 分鐘後停止（預設），除非設定為保持常駐 | `/mcp-servers/{id}/runtime`、`EAP_MCP_IDLE_MINUTES` |
| FR-4.7 | 每次工具呼叫都經過同一條受防護的路徑：檢查授權、在呼叫當下解析 `secret:<name>` 參照、預留副作用，並從結果與錯誤中遮罩已解析的值。由模型選定的參照只在人員同意該呼叫後解析 | `eap_worker.guarded_call` |
| FR-4.8 | `http.request` 以網址或透過連線（FR-14.6）呼叫外部 HTTPS 服務。另一個工具 `http.request_unsafe` 只對營運者列出的主機存在（預設沒有） | `eap_worker.http_tool`、`EAP_HTTP_UNSAFE_ALLOW_HOSTS` |

### FR-5 工作流與審批

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-5.1 | 建立、列出、讀取、更新工作流草稿，並發布為版本 | `/workflows`、`POST /workflows/{id}/versions` |
| FR-5.2 | 步驟種類：`agent`、`tool`、`mcp_tool`、`workflow`、`branch`、`parallel`、`approval`、`input`、`foreach`、`loop`、`evaluate`、`sleep`。條件是資料比對，不是程式碼 | `eap_schemas.workflows` |
| FR-5.3 | 啟動工作流執行。Agent 步驟以子執行跑。平行分支與迴圈迭代以子工作流跑 | `POST /workflows/{id}/runs`、`eap.workflow_run`、`eap.workflow_branch`、`eap.workflow_iteration` |
| FR-5.4 | 審批步驟：同意、拒絕、超時三者競爭同一鍵，恰好一個生效。決定事件在執行列鎖下寫入。超時的處理方式由作者選定 | `POST /workflows/runs/{run_id}/steps/{step_id}/approve`、`.../reject` |
| FR-5.5 | 預設上限：每個定義 50 個步驟與 64 KiB、單步輸出 32 KiB、流程上下文 1 MiB、單次執行 14 天、每個迴圈 100 次迭代、每次執行 2,000 次步驟執行 | `EAP_WORKFLOW_MAX_*` |
| FR-5.6 | `workflow` 步驟以子執行方式執行另一個已發布的工作流，使用最新版或指定版本 | `eap_schemas.workflows.SubWorkflowStep` |
| FR-5.7 | `foreach` 對清單中每個項目執行一次本體，同時最多 8 個。`loop` 依條件重複本體。兩者都必須設定明確上限。`evaluate` 在流程中為一個值評分 | `ForeachStep`、`LoopStep`、`EvaluateStep` |
| FR-5.8 | `sleep` 步驟持久等待一段時間或等到指定時間 | `SleepStep` |
| FR-5.9 | `input` 步驟等待人員送出符合 JSON Schema 的資料 | `InputStep`、`POST /workflows/runs/{run_id}/steps/{step_id}/resume` |
| FR-5.10 | `mcp_tool` 步驟以固定引數呼叫一個 MCP 工具，不經模型。發布時固定該工具的 schema，執行時拒絕已變更的工具 | `McpToolStep`、`eap_worker.workflow_mcp` |
| FR-5.11 | 執行可在每個步驟後暫停再繼續，也可以作為先前某次執行的重跑而啟動 | `pause_after_each_step`、`rerun_of` |
| FR-5.12 | 發布工作流時可在同一交易內一併發布其中尚未發布的 Agent。未選此選項時拒絕發布並列出名稱 | `GET /workflows/{id}/publish-check`、`publish_agents` |
| FR-5.13 | 列出、讀取、比較、還原工作流版本；封存與取消封存工作流 | `/workflows/{id}/versions`、`POST /workflows/{id}/versions/{n}/restore`、`POST /workflows/{id}/archive` |
| FR-5.14 | 內建範本建立 Agent、工作流與評測集的草稿。不發布、不排程 | `GET /workflow-templates`、`POST /workflow-templates/{id}/use` |
| FR-5.15 | 把 n8n 工作流或 Dify 應用匯入為草稿，提供預覽與未轉換項目報告。出錯後繼續、但會寫入外部系統的步驟會列入報告（`lost_write_stops_run`），因為回應遺失時執行會在那裡停下 | `POST /workflow-imports/preview`、`POST /workflow-imports` |
| FR-5.16 | 請模型以一般語言說明某個已發布的工作流版本 | `/workflows/{id}/explanation` |
| FR-5.17 | 在單一收件匣列出待審批項目。Agent 受管制的工具呼叫也在此等待，預設 24 小時；超時視為拒絕 | `GET /approvals`、`POST /runs/{id}/tool-approvals/{tool_call_id}/approve`、`.../deny` |

### FR-6 知識庫

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-6.1 | 建立、列出、讀取（含嵌入花費）、更新、刪除知識庫。列出允許的嵌入模型 | `/knowledge-bases`、`GET /embedding-models` |
| FR-6.2 | 上傳、讀取、刪除、重新導入文件：Markdown、HTML、純文字、reStructuredText、PDF、YAML、JSON 與原始碼。預設上限：文字文件 5 MiB、YAML 與 JSON 2 MiB、PDF 25 MiB，單次導入 2,000,000 tokens | `PUT /knowledge-bases/{id}/documents/{key}`、`GET /knowledge-upload-limits`、`EAP_KB_MAX_*` |
| FR-6.3 | 導入是持久工作流：嵌入批次逐批落地，中斷後從未完成的批次繼續。每個 Worker 預設同時 2 個導入 | `eap.kb_ingest`、`EAP_KB_INGEST_CONCURRENCY` |
| FR-6.4 | 以新世代重建索引、放棄待定世代、重新抽取文件 | `POST/DELETE /knowledge-bases/{id}/reindex`、`POST /knowledge-bases/{id}/reextract` |
| FR-6.5 | 以 pgvector 餘弦距離與 HNSW 索引搜尋；索引回傳列數不足時，對小範圍改用精確搜尋。Agent 透過 `retrieve` 檢索。結果上限 24 KiB，引用編號在整次執行內連續 | `POST /knowledge-bases/{id}/search`、`kb_chunks` |
| FR-6.6 | 透過連線與來源讓知識庫與外部來源保持一致。來源轉接器是插件；內含 GitHub 儲存庫轉接器。同步是可恢復的持久工作流 | `/settings/connections`、`/knowledge-bases/{id}/sources`、`eap.kb_source_sync` |
| FR-6.7 | 索引 PDF 文件中的圖片並在搜尋結果中回傳。預設關閉，依知識庫設定，需要可接受圖片的嵌入模型 | `chunking.extract.pdf_images`、`EAP_IMAGE_EMBEDDING_MODELS` |
| FR-6.8 | 文件的原始檔保存在資料庫。搬移指令或工作流程步驟 `kb.originals.move` 會把原始檔搬到 blob 儲存，每份先以大小與 SHA-256 核對後才清除資料庫中的副本，搜尋不受影響。沒有任何文件指向的 blob 在保留期限後刪除 | [文件原始檔](../knowledge/originals.md)、`kb.originals.move`、`EAP_KB_ORIGINAL_RETENTION_DAYS` |

### FR-7 記憶

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-7.1 | 工作記憶：依 resource（預設）或依對話。模板模式（Markdown 筆記 ≤ 16 KiB）或 schema 模式（JSON，深度 3，50 個屬性）。可設唯讀。寫入只發生一次，重放時亦然 | `working_memories`、`/conversations/{id}/memory/working` |
| FR-7.2 | 觀察記憶：回合結束後由子工作流寫入觀察與反思，每個對話一次只跑一個 | `eap.memory_observe_run`、`memory_observations` |
| FR-7.3 | 語意回想：回合前在時間上限內檢索歷史訊息（`top_k` 4，上限 10）；結果 ≤ 8 KiB。回合後嵌入新訊息 | `message_embeddings`、`eap.memory_recall`、`eap.memory_index` |
| FR-7.4 | 遺忘：刪除某對話的觀察，或某使用者在一個 Agent 或整個租戶的記憶 | `DELETE /agents/{id}/memory/resources/{rid}`、`DELETE /memory/resources/{rid}` |
| FR-7.5 | 記憶保留期掃除，每日 03:00 UTC，依類別設定天數。截止時間以排程時間計算，恢復後決定一致。預設關閉 | `eap.memory_retention`、`EAP_MEMORY_RETENTION_*` |
| FR-7.6 | 共享記憶庫：只能追加的紀錄，每筆最多 4 KiB，各帶模型無法設定的來源資訊。紀錄可被取代或遺忘。一個 Agent 最多使用 5 個記憶庫，唯讀或可讀寫 | `/memory-stores`、`memory_records`、`AgentSpec.memory.shared` |
| FR-7.7 | 外部程式可透過 MCP 回想與讀取共享記憶，不能寫入 | `POST /mcp` 上的 `memory.recall`、`memory.record.get` |

### FR-8 處理器（防護）

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-8.1 | Agent 可在四個階段各掛最多 8 個處理器：輸入、步驟、串流與輸出。動作為 allow、redact、block、truncate | `eap_schemas.processors` |
| FR-8.2 | 種類：`pii_redact`（email、電話、信用卡、IBAN、IPv4、US SSN）、`regex_blocklist`（≤ 20 個模式，每個 ≤ 200 字元，RE2）、`max_length`（≤ 1,000,000 字元）、`moderation`（允許清單內的模型，只能 block） | `eap_processors` |
| FR-8.3 | 列出處理器目錄與設定 schema、測試處理器、查詢處理結果。匹配到的文字不儲存 | `GET /processors`、`POST /processors/test`、`GET /processor-results` |

### FR-9 觀測

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-9.1 | 指標：執行數、token、成本與延遲的摘要、時間序列與分類，含檢索與記憶 | `GET /metrics/summary`、`/metrics/timeseries`、`/metrics/breakdown` |
| FR-9.2 | 在 Loki 上搜尋日誌，限定於呼叫者的租戶。需要 Loki 伺服器 | `GET /logs`、`EAP_LOKI_URL` |
| FR-9.3 | 每次執行一條 OpenTelemetry 追蹤，從 API 請求到每個工具呼叫，匯出前遮罩。設定端點之前不匯出 | `eap_observability`、`OTEL_EXPORTER_OTLP_ENDPOINT` |
| FR-9.4 | 以 OTLP/HTTP 接收平台外程式的 OpenTelemetry 追蹤，使用 `otlp` scope 的金鑰，每個請求最多 4 MiB 與 1,000 個 span | `POST /otlp/v1/traces` |
| FR-9.5 | Studio 列出追蹤與 span，包含外部來源 | `GET /traces`、`GET /traces/{id}`、`GET /spans` |
| FR-9.6 | 已驗證呼叫者的每個變更類 API 或 MCP 控制呼叫都留下稽核列，不含請求內容與憑證。導入、聊天與 webhook 流量有各自的紀錄。由 admin 讀取。預設保留 400 天 | `GET /audit`、`audit_log`、`EAP_AUDIT_RETENTION_DAYS` |

### FR-10 Studio

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-10.1 | Studio 為本文件各領域提供頁面：`/agents`（首頁）、`/agents/new`、`/agents/{id}/chat`、`/agents/{id}/editor`、`/agents/{id}/memory`、`/agents/{id}/traces`、`/agents/{id}/tests`、`/agents/{id}/access`、`/architect`、`/workflows`、`/workflows/templates`、`/workflows/import`、`/workflows/schedules`、`/workflows/{id}`、`/workflows/{id}/runs/{runId}`、`/tools`、`/mcp`、`/processors`、`/knowledge`、`/memory`、`/webhooks`、`/external-access`、`/approvals`、`/test-suites`、`/scorers`、`/experiments`、`/metrics`、`/threads`、`/traces`、`/logs`、`/settings` | `apps/studio/src/app` |
| FR-10.2 | 舊連結（`/playground`、`/runs/{id}`、`/traces/{runId}`、`/datasets`）導向目前的頁面 | `apps/studio/src/app` |
| FR-10.3 | 在能說明權限的政策下，Studio 隱藏呼叫者無法使用的控制項，並在請求被拒時說明缺少什麼 | `GET /iam/explain` |

### FR-11 多租戶與驗證

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-11.1 | 所有資料與查詢以租戶隔離。子列以複合外鍵綁定租戶。其他租戶的 id 回 404 | 全部 store |
| FR-11.2 | 驗證由身分插件完成。`EAP_AUTH_MODE` 為 `dev` 或 `production`（`api_key` 是已棄用的別名）。未設定或未知的值使啟動失敗。開發用 bearer 只在 `dev` 且只接受回送位址 | `eap_iam`、`plugins/iam-*`、`EAP_IAM_IDENTITY` |
| FR-11.3 | 人員可透過身分供應者登入。`zitadel` 插件驗證其 access token。Studio 以 OIDC code 加 PKCE 登入 ZITADEL，或登入其他 OpenID Connect 供應者（其 token 須有已安裝的插件接受）。多因素登入與密碼重設由供應者提供 | `plugins/iam-zitadel`、`EAP_STUDIO_AUTH` |
| FR-11.4 | 已登入的呼叫者屬於一個租戶。使用 ZITADEL 時，由設定的對應表把組織轉成租戶；不在表內的組織回 403 | `EAP_ZITADEL_ORG_TENANT_MAP` |
| FR-11.5 | 租戶角色：admin、editor、viewer。OpenFGA 政策對讀取、寫入與審批強制執行。**預設關閉：**預設政策 `openaccess` 把每個已登入使用者視為 admin，`production` 模式除非設定 `EAP_IAM_ALLOW_TRANSITIONAL=1`，否則拒絕使用 | `plugins/iam-openfga`、`EAP_IAM_POLICY` |
| FR-11.6 | 程式使用 API 金鑰。金鑰屬於一個租戶，帶 scope、可選的 Agent／工作流／記憶庫允許清單，以及可選的允許來源。租戶金鑰可列出與撤銷 | `/api-keys` |
| FR-11.7 | **部分實作。**已實作：透過成員 API 移除成員時，結束該成員的連結帳號；記憶可透過遺忘 API 清除。未實作：使用者被停用或刪除時自動遺忘其記憶與資源 | `/iam/members/{id}`、`DELETE /memory/resources/{rid}` |
| FR-11.8 | 使用 OpenFGA 時，單一 Agent、工作流、知識庫、記憶庫、秘密或 MCP 伺服器可授予成員或角色。資源與其租戶連結透過 transactional outbox 保持一致。無法回答的檢查一律拒絕 | `/iam/access/{kind}/{id}`、`authz_link_outbox` |
| FR-11.9 | 沒有身分供應者時，由唯一的內建 admin 帳號以密碼登入。初次設定需要一次性代碼。密碼至少 12 個字元，以 argon2id 雜湊保存，重複失敗會被限制 | `plugins/iam-localadmin`、`/auth/local` |
| FR-11.10 | 人員可建立、列出、撤銷自己的 API 金鑰；金鑰預設 90 天到期，最長 365 天 | `/iam/me/api-keys` |
| FR-11.11 | 使用 OpenFGA 時，Agent 或工作流只有在被授予時才能使用某個秘密、MCP 伺服器或連線 | `EAP_AGENT_GRANTS_ENFORCE`、`/agents/{id}/grants`、`/workflows/{id}/grants` |
| FR-11.12 | 使用 ZITADEL 時，admin 可列出、邀請、變更、移除成員。最後一位 admin 不能被移除或降級 | `/iam/members` |

### FR-12 排程與入站 webhook

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-12.1 | 排程依五欄位 cron 運算式與時區，以固定輸入啟動工作流的最新發布版本。錯過的時段補發一次。一次觸發最多啟動一個執行 | `/workflows/{id}/schedules`、`/workflows/schedules/{id}`、`EAP_SCHEDULE_TICK` |
| FR-12.2 | 入站 webhook 在驗證 HMAC 簽章（GitHub、Standard Webhooks 或自訂格式）後啟動工作流執行。payload 經驗證並對應到輸入；它不能選擇工作流、租戶或秘密。**預設關閉** | `POST /hooks/{trigger_id}`、`EAP_WEBHOOKS_ENABLED` |
| FR-12.3 | 新建的觸發器為停用狀態。只有對其秘密具備權限的已登入人員可以啟用。授予內容一經變更即再次停用 | `/webhook-triggers`、`POST /webhook-triggers/{id}/enable` |
| FR-12.4 | 重複投遞不會啟動第二個執行。觸發器有速率、併發、每日與內容大小上限，投遞紀錄可列出 | `GET /webhook-deliveries` |

### FR-13 其他程式的存取

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-13.1 | MCP 客戶端可用租戶金鑰讀取、起草、發布、執行與診斷該租戶的平台。讀取需 `mcp` scope，變更需 `manage`；發布與審批決定各需自己的 scope（`publish`、`approvals:own`） | `POST /mcp`、`eap_api.mcp_control` |
| FR-13.2 | MCP 客戶端可在人員同意後以 OAuth（PKCE）登入。它可以讀取，並可請 Architect 做變更。**預設關閉** | `/mcp-oauth`、`EAP_MCP_OAUTH_ENABLED` |
| FR-13.3 | 每個已發布的 Agent 與工作流都可透過 AG-UI 使用：執行、重新接上、讀取對話串、回答審批、附加檔案，以及不啟動執行而加入訊息 | `/ag-ui/agents/{id}`、`/ag-ui/workflows/{id}` |
| FR-13.4 | 外部 Agent 只能透過 MCP 或 A2A 1.0 執行 admin 匯出並啟用的工作流，使用會到期的 `run` 金鑰。它不能審批或回答任何事項。**預設關閉** | `/external/mcp`、`/external/a2a/{endpoint_id}/rpc`、`/agent-access`、`EAP_EXTERNAL_ACCESS_ENABLED` |
| FR-13.5 | 外部啟動帶冪等鍵、配額、速率限制與期限，客戶端只看得到自己的執行 | `eap_api.services.external_runs`、`EAP_EXTERNAL_*` |

### FR-14 秘密與連結帳號

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-14.1 | 儲存、替換、標記、列出、刪除租戶秘密，並查看使用處。值加密保存且永不回傳。受管理 MCP 伺服器或 webhook 觸發器使用中的秘密不能刪除 | `/secrets`、`GET /secrets/{name}/usages` |
| FR-14.2 | 憑證可在遮蔽輸入欄輸入，也可在 Agent 請求的審批卡片上輸入 | `secrets.request` |
| FR-14.3 | 人員可連接、檢查、中斷自己在 admin 所加應用程式（Gmail、Google Calendar、Google Drive）的帳號。存取憑證加密封存。需要先完成 OAuth 相關設定。Agent 尚不能使用（見「規劃中」），在此之前 Studio 不顯示這些設定，API 仍保留 | `/apps`、`/me/connections`、`/oauth/callback` |
| FR-14.4 | Agent 列出它會傳給工具的已儲存秘密。發佈時授權這些秘密；只寫在指示文字裡的秘密沒有存取權。草稿與發佈卡片會對不存在或未宣告的秘密提出警告 | `AgentSpec.secrets`、[秘密](../secrets.md) |
| FR-14.5 | 執行用過的秘密，其值會在該次執行、所屬工作流程及其啟動的執行中，於之後每個工具結果與錯誤裡遮蔽。圖片不會遮蔽 | [受保護的工具呼叫](../tools/guarded-tool-calls.md) |
| FR-14.6 | 連線是連到外部服務的具名方式：GitHub，或任何 HTTP API，以標頭或查詢參數帶金鑰、以使用者名稱與密碼，或不登入。連線只記已儲存秘密的名稱，從不記其值，且只把憑證送到允許的主機。儲存前可以先測試。連線使用中的秘密不能刪除。發佈指名某連線的工作流程或 Agent 即授權該連線；管理連線需要管理員 | `/settings/connections`、[連線](../connections.md) |

### FR-15 Architect 與協作 Agent 的 Agent

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-15.1 | Architect 依描述起草 Agent 與工作流。儲存草稿不需審批；發布、還原、封存、排程變更與 MCP 伺服器變更需等人員決定 | `/architect`、`eap_worker.architect_tools` |
| FR-15.2 | Architect 以呼叫者的權限運作：對 viewer 只能讀取 | `eap_api.services.converse`、`eap_worker.read_only` |
| FR-15.3 | Agent 可把其他已發布的 Agent 與工作流當作工具呼叫。每次呼叫是一個子執行，可等待結果或在背景執行 | `agent_tools`、`workflow_tools` |
| FR-15.4 | 父執行可向背景子執行傳送訊息，子執行可向父執行提問；父執行無法回答時由人員回答 | `agent_links`、`agent_messages` |
| FR-15.5 | 執行訂閱在工作流或排程的某次執行結束時啟動一個 Agent 回合，受速率與深度限制 | `/run-subscriptions`、`EAP_RUN_SUBSCRIPTION_MAX_PER_HOUR` |
| FR-15.6 | 具 `workflows.manage` 的 Agent 可在其監督設定下撰寫、變更、啟用工作流 | `AgentSpec.supervision`、`eap_worker.workflow_management` |
| FR-15.7 | 具 `operations.propose` 的 Agent 可提出變更請求。平台寫出一張說明將發生什麼的卡片，只有在人員同意後才以該人員的權限執行變更 | `eap_api.services.operations`、`operation_proposals` |

### FR-16 評測

| 編號 | 需求 | 依據 |
| --- | --- | --- |
| FR-16.1 | 管理 Agent 或工作流的測試集與案例，並匯入、匯出測試集 | `/agents/{id}/eval-suites`、`/workflows/{id}/evals/suites`、`/eval-suites` |
| FR-16.2 | 啟動評測執行、讀取逐案結果、比較執行。一次評測可將每個案例重複最多 10 次（trials），並回報結果不穩定的案例與通過率的 95% 範圍。評估器：相等、包含、正規表達式、JSON schema、欄位相等、最長時間、最高成本與 LLM 評審 | `/agents/{id}/evals/runs`、`/workflows/{id}/evals/runs`、`GET /agents/{id}/evals/compare` |
| FR-16.3 | 把可重用的評分器掛到 Agent，依取樣率為已結束的執行評分，或對單一執行隨需評分。LLM 評審呼叫有每租戶每日預算 | `/scorers`、`POST /runs/{id}/score`、`EAP_SCORING_JUDGE_DAILY_CALLS` |
| FR-16.4 | 請模型為 Agent 或工作流建議評分規則 | `/agents/{id}/scorer-suggestions`、`/workflows/{id}/scorer-suggestions` |

## 非功能需求

| 編號 | 需求 | 驗證方式 |
| --- | --- | --- |
| NFR-1 持久性 | 每次執行是一個 DBOS 工作流，id 等於 run id。Worker 在任一步驟被 `kill -9` 停止後，同 executor id 的 Worker 會完成該執行；某個 executor 持續無回應（預設 180 秒）時，同版本的另一個 Worker 會接手。已記錄的步驟不重執行；沒有記錄到輸出的步驟會重新執行。已記錄但未交給佇列的執行，稍後由掃除工作啟動 | `tests/recovery` 崩潰矩陣；`eap_worker.executor_takeover`、`stranded_runs` |
| NFR-2 崩潰後的副作用 | 外部副作用以 `run_id:tool_call_id` 預留；中斷在呼叫與完成之間時，執行結束在 `needs_attention`，不會自動再呼叫。宣告為冪等的工具可能以同一鍵再次呼叫，唯讀呼叫會重做。會改變外部狀態的呼叫（`GET` 以外的 `http.request`，或會改變狀態的 MCP 工具）可能已送出、回應卻遺失時，執行同樣結束在 `needs_attention`，該呼叫不會再送。確定沒有送出的請求和失敗的 `GET` 是一般的錯誤結果。等待中的子執行若以這種方式結束，等待它的執行也會結束在 `needs_attention` | 假外部服務以冪等鍵去重並計算呼叫次數；各情境斷言預期的效果數與呼叫數 |
| NFR-3 事件完整性 | `seq` 在列鎖下配號，連續、無重複。重放的 append 回傳既有列。SSE 重放與資料庫一致 | 崩潰矩陣斷言；API 套件 |
| NFR-4 決定性重放 | 時鐘、版本解析、環境上限與審批期限在被記錄的步驟裡讀一次。步驟內的例外可 pickle，重放時型別與訊息不變 | Worker 套件 |
| NFR-5 租戶隔離 | 跨租戶讀取回 404。日誌搜尋不跨租戶。保留上下文欄位不接受客戶端輸入 | API 套件的跨租戶情境 |
| NFR-6 輸入防護 | 請求體超過其路由上限回 413。JSON 寫入預設上限 256 KiB；上傳與導入路由有自己的上限（FR-2.9、FR-6.2、FR-9.4）。非嚴格 UTF-8 或含 NUL 回 415。JSON 深度超過 32 或不可儲存的字串回 422，最多報 20 條，不回顯輸入。401 先於 422 | `eap_api.request_guard` 測試 |
| NFR-7 外連政策 | 對 MCP 伺服器的流量只用 https。拒絕私有、回送、link-local 與 metadata 位址。連線時重新檢查 DNS。不跟隨重導。回應上限 1 MiB。例外只限營運者列出的主機（預設沒有） | `eap_secrets` 套件、`tests/recovery/test_mcp_safety.py` |
| NFR-8 秘密 | 秘密值與 MCP 標頭值以 AES-GCM 加密，可從舊金鑰輪替，永不回傳。工具結果、錯誤、日誌與 span 遮罩回顯的秘密。格式錯誤的金鑰使啟動失敗 | `eap_secrets` 套件 |
| NFR-9 模型治理 | 模型與嵌入模型允許清單在發布、執行開始與每次呼叫前檢查。測試使用腳本化的 `test:*` 模型，不呼叫真實模型 | `EAP_ALLOWED_MODELS`、`EAP_ALLOWED_EMBEDDING_MODELS` |
| NFR-10 延遲與容量 | 佇列輪詢 1 秒。Worker 心跳 5 秒；20 秒沒有心跳的執行顯示為 recovering。SSE 串流：每個 API 行程 200、每個呼叫者 10，存活 3600 秒。每個 Worker 同時 32 個 Agent 執行，每租戶 16 個。嵌入批次 32 筆輸入或 16,384 tokens，逾時 120 秒。以上為預設值 | 設定值；API 與 Worker 套件 |
| NFR-11 可觀測性 | 日誌帶租戶與執行 id。用量與成本與事件同一交易寫入。只有 `eap_observability` import OpenTelemetry | import-linter；觀測套件 |
| NFR-12 Schema 管理 | Alembic 是唯一的 schema 所有者，每個遷移都有 downgrade。資料庫不在 head 時 API 與 Worker 拒絕啟動；較舊版本的 Worker 可設定為在較新的 schema 上執行。`alembic check` 保持乾淨。移除或縮限結構的遷移須宣告理由 | `packages/db/db_tests`、`EAP_WORKER_NEWER_SCHEMA` |
| NFR-13 層級邊界 | `pyproject.toml` 中的 import-linter 契約成立。違反即建置失敗。API 進入點只能經由 service 取得資料 | `uv run lint-imports`、`test_architecture_app_state.py` |
| NFR-14 可存取性（Studio） | 每個主要頁面有一個 `main` 與一個一級標題，在淺色與深色主題下通過 axe。400 px 無水平捲動。可純鍵盤操作。遵循 `prefers-reduced-motion`。Lighthouse 可存取性分數 ≥ 95 | Vitest a11y 與版面測試；Lighthouse 由人工執行 |
| NFR-15 授權與品牌 | 不包含第三方產品的程式碼、名稱或標誌。第三方套件列於 `THIRD_PARTY_NOTICES.md` | 審查者檢查；`tests/deploy` 的授權測試 |
| NFR-16 工作流程式碼變更 | 改動持久工作流重放內容的變更必須宣告，建置時會檢查 | `eap_worker.layout --check` |
| NFR-17 執行歷史保留 | 引擎的工作流歷史可在設定天數後刪除（預設關閉）。遺忘使用者記憶時也會從該歷史中清除（預設開啟） | `EAP_DBOS_HISTORY_RETENTION_DAYS`、`EAP_FORGET_SCRUBS_WORKFLOW_HISTORY` |
| NFR-18 本機安裝 | `docker compose up` 從乾淨的 checkout 啟動 Postgres、API、Worker 與 Studio；第一位 admin 以一次性連結建立。該環境不提供受管理 MCP 伺服器 | `compose.yaml`、`.github/workflows/compose.yml` |

## 介面規格

路由位於 `/api/v1`，除另有說明外使用 JSON 請求與回應。`{id}` 代表資源 id。讀取其他租戶的資源回 404。請求守衛在路由之前執行（見 NFR-6）。

| 資源 | 端點 | 說明 |
| --- | --- | --- |
| Agent | `POST/GET /agents`、`GET/PATCH /agents/{id}`、`POST /agents/{id}/archive`、`POST /agents/{id}/unarchive`、`GET /agents/{id}/secrets-used`、`GET /agents/{id}/publish-grants` | 草稿與生命週期 |
| 版本 | `POST/GET /agents/{id}/versions`、`GET /agents/{id}/versions/{n}`、`GET /agents/{id}/versions/compare`、`POST /agents/{id}/versions/{n}/restore`、`GET /definitions/{kind}/{id}/provenance` | 發布、比較、還原 |
| 執行選項 | `GET /models`、`GET /providers`、`POST /providers/{id}/test`、`GET /agents/{id}/request-context`、`POST /agents/{id}/request-context/validate` | 模型與上下文欄位 |
| 執行 | `POST /agents/{id}/runs`、`GET /runs`、`GET /runs/histogram`、`GET /runs/{id}`、`GET /runs/{id}/events`、`GET /runs/{id}/stream`、`GET /runs/{id}/trace`、`GET /runs/{id}/children`、`GET /runs/{id}/messages`、`POST /runs/{id}/score`、`POST /runs/{id}/cancel` | 啟動回 201，相同請求再送回 200，同一 `run_id` 但輸入不同回 409。取消回 202，該執行及其子執行以 `failed`（`run_cancelled`）結束；仍有預留中副作用的執行因結果不明，結束在 `needs_attention`。已送出的呼叫不會收回。取消記錄下來之後，該執行及其子執行不會再開始任何會改變外部狀態的呼叫。知識導入執行、父執行正在等待的子 Agent、工具或評測執行，以及已經結束的執行回 409 |
| 對話 | `POST /agents/{id}/conversations`、`GET /conversations`、`GET/PATCH/DELETE /conversations/{id}`、`POST /conversations/{id}/runs`、`POST /conversations/{id}/clone`、`GET /conversations/{id}/feedback`、`PUT/DELETE /conversations/{id}/messages/{message_id}/feedback` | 回合走 `eap.agent_run` |
| 附件 | `POST /attachments`、`GET/DELETE /attachments/{id}` | 聊天檔案 |
| 工具 | `GET /tools`、`GET /tools/{id}`、`POST /tools/{id}/runs` | 單工具測試執行 |
| MCP 伺服器 | `POST/GET /mcp-servers`、`GET/PATCH/DELETE /mcp-servers/{id}`、`POST /mcp-servers/{id}/test`、`POST /mcp-servers/from-catalog`、`GET /mcp-catalog`、`GET /mcp-catalog/{name}`、`GET /mcp-servers/{id}/runtime`、`GET /mcp-servers/{id}/runtime/logs`、`POST /mcp-servers/{id}/runtime/{action}`、`POST /mcp-servers/{id}/tools/{tool}/runs` | 秘密不回傳 |
| 工作流 | `POST/GET /workflows`、`GET/PATCH /workflows/{id}`、`POST/GET /workflows/{id}/versions`、`GET /workflows/{id}/versions/{n}`、`POST /workflows/{id}/versions/{n}/restore`、`POST /workflows/{id}/archive`、`POST /workflows/{id}/unarchive`、`GET /workflows/{id}/publish-check`、`GET/POST /workflows/{id}/explanation`、`GET /workflows/agent-output-schema` | |
| 工作流執行 | `POST /workflows/{id}/runs`、`POST /workflows/runs/{run_id}/steps/{step_id}/approve`、`POST /workflows/runs/{run_id}/steps/{step_id}/reject`、`POST /workflows/runs/{run_id}/steps/{step_id}/resume` | 決定與輸入 |
| 審批 | `GET /approvals`、`GET /approvals/{run_id}/{kind}/{key}`、`POST /runs/{id}/tool-approvals/{tool_call_id}/approve`、`POST /runs/{id}/tool-approvals/{tool_call_id}/deny` | 收件匣與 Agent 工具決定 |
| 範本與匯入 | `GET /workflow-templates`、`GET /workflow-templates/{id}`、`POST /workflow-templates/{id}/use`、`POST /workflow-imports/preview`、`POST/GET /workflow-imports`、`GET /workflow-imports/{id}`、`GET/POST /workflows/{id}/import-resolution` | 只產生草稿 |
| 排程 | `POST/GET /workflows/{id}/schedules`、`GET /workflows/schedules`、`GET/PATCH/DELETE /workflows/schedules/{id}` | |
| Webhook | `POST /hooks/{trigger_id}`、`POST/GET /webhook-triggers`、`GET/PATCH /webhook-triggers/{id}`、`POST /webhook-triggers/{id}/enable`、`POST /webhook-triggers/{id}/enable-request`、`POST /webhook-triggers/{id}/decision`、`POST /webhook-triggers/{id}/disable`、`POST /webhook-triggers/{id}/rotate`、`POST /webhook-triggers/{id}/archive`、`GET /webhook-triggers/{id}/events`、`GET /webhook-deliveries`、`GET /webhook-deliveries/{id}` | hook 路由只以簽章驗證 |
| 知識庫 | `GET /embedding-models`、`GET /knowledge-upload-limits`、`GET/POST /knowledge-bases`、`GET/PATCH/DELETE /knowledge-bases/{id}`、`GET /knowledge-bases/{id}/documents`、`GET/PUT/DELETE /knowledge-bases/{id}/documents/{key}`、`POST /knowledge-bases/{id}/documents/{key}/reingest`、`POST /knowledge-bases/{id}/documents/{key}/reextract`、`POST /knowledge-bases/{id}/reextract`、`POST/DELETE /knowledge-bases/{id}/reindex`、`POST /knowledge-bases/{id}/search`、`GET /knowledge-bases/{id}/images/{sha256}` | |
| 知識來源 | `GET /kb-sources/adapters`、`GET /kb-sources/workflow-template`、`GET/POST /settings/connections`、`GET /settings/connections/services`、`POST /settings/connections/test`、`GET/PATCH/DELETE /settings/connections/{id}`、`POST /settings/connections/{id}/check`、`GET/POST /knowledge-bases/{id}/sources`、`GET/PATCH /knowledge-bases/{id}/sources/{source_id}`、`POST /knowledge-bases/{id}/sources/{source_id}/sync`、`GET /knowledge-bases/{id}/sources/{source_id}/syncs`、`GET /knowledge-bases/{id}/sources/{source_id}/syncs/{run_id}` | |
| 記憶 | `GET/PUT/DELETE /conversations/{id}/memory/working`、`GET /agents/{id}/memory/working`、`GET/PUT/DELETE /agents/{id}/memory/resources/{rid}/working`、`GET/DELETE /conversations/{id}/memory/observations`、`DELETE /conversations/{id}/memory/observations/{observation_id}`、`DELETE /agents/{id}/memory/resources/{rid}`、`DELETE /memory/resources/{rid}` | 最後兩條為遺忘 |
| 共享記憶 | `GET/POST /memory-stores`、`GET/PATCH /memory-stores/{id}`、`POST /memory-stores/{id}/archive`、`GET /memory-stores/{id}/records`、`GET/DELETE /memory-stores/{id}/records/{record_id}`、`POST /memory-stores/{id}/recall` | |
| 處理器 | `GET /processors`、`POST /processors/test`、`GET /processor-results` | |
| 評測 | `GET /eval-suites`、`GET/PATCH/DELETE /eval-suites/{id}`、`GET/POST /eval-suites/{id}/cases`、`GET/PATCH/DELETE /eval-suites/{id}/cases/{case_id}`、`GET /eval-suites/{id}/export`、`POST /eval-suites/{id}/import`、`GET/POST /agents/{id}/eval-suites`、`GET/POST /agents/{id}/evals/runs`、`GET /agents/{id}/evals/runs/{run_id}`、`GET /agents/{id}/evals/runs/{run_id}/results`、`GET /agents/{id}/evals/compare`、`GET /agents/{id}/evals/warnings`、`GET/POST /workflows/{id}/evals/suites`、`GET/POST /workflows/{id}/evals/runs`、`GET /evals/runs`、`GET /evals/scorers` | 工作流的執行明細端點與 Agent 的相對應 |
| 評分器 | `GET/POST /scorers`、`GET/PATCH/DELETE /scorers/{id}`、`GET /scorers/judge-budget`、`GET /agents/{id}/scorers`、`PUT/DELETE /agents/{id}/scorers/{scorer_id}`、`POST /agents/{id}/scorer-suggestions`、`POST /workflows/{id}/scorer-suggestions` | |
| Architect | `GET/POST /architect`、`GET /architect/options`、`POST /architect/draft`、`POST /architect/draft-workflow`、`POST /architect/agents`、`POST /architect/workflows`、`GET /architect/workflows/{ref}`、`PUT /architect/model`、`GET /capabilities`、`GET /capabilities/{id}`、`GET /system-context` | |
| 執行訂閱 | `GET/POST /run-subscriptions`、`GET/PATCH/DELETE /run-subscriptions/{id}`、`GET /run-subscriptions/{id}/deliveries` | |
| 秘密 | `GET /secrets`、`PUT/DELETE /secrets/{name}`、`PUT /secrets/{name}/tags`、`GET /secrets/{name}/usages` | 只限已登入人員 |
| 連結帳號 | `GET /app-directory`、`GET/POST /apps`、`GET/PATCH/DELETE /apps/{app}`、`GET /oauth-clients`、`PUT /oauth-clients/{provider}`、`GET /me/connections`、`POST /me/apps/{app}/connect`、`POST /me/apps/{app}/disconnect`、`GET /me/apps/{app}/disconnect-preview`、`POST /me/apps/{app}/accounts/{account_id}/default`、`POST /me/accounts/{account_id}/check`、`POST /me/accounts/{account_id}/disconnect`、`POST /me/connect-flows/{flow_id}`、`GET /oauth/callback` | |
| 身分與存取 | `GET /iam/capabilities`、`GET /iam/explain`、`GET /iam/implied-permissions`、`GET /iam/access/{kind}/{id}`、`POST/DELETE /iam/access/{kind}/{id}/grants`、`GET/POST /iam/members`、`PATCH/DELETE /iam/members/{id}`、`GET/DELETE /iam/members/{id}/connections`、`GET/POST /iam/me/api-keys`、`DELETE /iam/me/api-keys/{key_id}`、`GET/POST /api-keys`、`DELETE /api-keys/{key_id}`、`POST/DELETE /agents/{id}/grants`、`POST/DELETE /workflows/{id}/grants`、`GET /agents/{id}/access`、`GET /workflows/{id}/access`、`GET /workflows/{id}/publish-grants`、`GET /workflows/{id}/secrets-used`、`GET /audit` | |
| 內建 admin | `GET /auth/local`、`POST /auth/local/setup`、`POST /auth/local/sign-in`、`POST /auth/local/refresh`、`POST /auth/local/sign-out`、`POST /auth/local/password` | 沒有該插件時回 404 |
| 外部存取 | `GET /agent-access`、`GET/POST /agent-access/clients`、`GET/PATCH /agent-access/clients/{id}`、`POST /agent-access/clients/{id}/keys`、`DELETE /agent-access/clients/{id}/keys/{key_id}`、`POST /agent-access/clients/{id}/cancel-runs`、`GET/POST /agent-access/exports`、`GET/PATCH /agent-access/exports/{id}`、`POST /agent-access/exports/{id}/enable`、`POST /agent-access/exports/{id}/disable`、`GET/PUT /agent-access/a2a-endpoint`、`POST /agent-access/a2a-endpoint/rotate` | 供人員管理 |
| 外部介面 | `POST /external/mcp`、`GET /external/a2a/{endpoint_id}/.well-known/agent-card.json`、`POST /external/a2a/{endpoint_id}/rpc`、`GET /external/a2a/{endpoint_id}/skills/{skill}/.well-known/agent-card.json`、`POST /external/a2a/{endpoint_id}/skills/{skill}/rpc` | 關閉時回 404 |
| MCP 控制與 OAuth | `POST /mcp`、`GET /mcp-oauth/authorize`、`POST /mcp-oauth/token`、`POST /mcp-oauth/revoke`、`GET /mcp-oauth/protected-resource`、`GET /mcp-oauth/.well-known/oauth-authorization-server`、`GET /agent-access/oauth/grants`、`DELETE /agent-access/oauth/grants/{id}`、`POST /agent-access/oauth/requests/lookup`、`POST /agent-access/oauth/requests/{id}/approve`、`POST /agent-access/oauth/requests/{id}/deny`、`GET/POST /platform/oauth-clients`、`PATCH/DELETE /platform/oauth-clients/{id}` | `/mcp-oauth` 只在開啟時存在 |
| AG-UI | `GET/POST /ag-ui/agents/{id}`、`GET /ag-ui/agents/{id}/threads/{thread_id}`、`POST /ag-ui/agents/{id}/threads/{thread_id}/messages`、`GET /ag-ui/agents/{id}/threads/{thread_id}/runs/{run_id}/stream`、`POST /ag-ui/workflows/{id}`、`GET /ag-ui/workflows/{id}/threads/{thread_id}`、`GET /ag-ui/workflows/{id}/threads/{thread_id}/runs/{run_id}/stream`、`POST /ag-ui/attachments`、`GET/DELETE /ag-ui/attachments/{id}` | AG-UI 事件的 SSE |
| 指標、日誌、追蹤 | `GET /metrics/summary`、`GET /metrics/timeseries`、`GET /metrics/breakdown`、`GET /logs`、`GET /traces`、`GET /traces/{id}`、`GET/POST /traces/{id}/feedback`、`GET /spans`、`POST /otlp/v1/traces` | 日誌查 Loki |
| 健康 | `GET /healthz` | 無驗證 |

互動式 API schema（`/openapi.json`、`/docs`）只在 `dev` 模式提供。

### 事件串流（SSE）

`GET /runs/{id}/stream` 回 `text/event-stream`。客戶端以 `Last-Event-ID` 標頭或 `?after_seq=` 指定已收到的最後序號（標頭優先，預設 -1）。伺服器先重放該序號之後的持久事件，再送即時事件與 token 增量。每 10 秒送一次 `: heartbeat` 註解。`end` 事件關閉串流。持久事件與暫時增量經 Postgres `NOTIFY` 從 Worker 傳到 API。

事件種類（`event_key` 形式）：`start`、`model:{n}:final`、`tool:{call_id}:call`、`tool:{call_id}:result`、工作流步驟與迴圈迭代的 `step:{step_id}:...`、處理器、記憶與嵌入紀錄、審批請求與決定、`end`。

### 工作流與佇列（內部）

| DBOS 工作流 | 觸發 | 佇列 |
| --- | --- | --- |
| `eap.agent_run` | Agent 執行、對話回合、Agent 步驟、Agent 工具呼叫 | `eap-agent-runs-fair`（依租戶分區） |
| `eap.tool_run`、`eap.eval_run`、`eap.kb_source_sync`、`eap.score_run_on_demand` | 工具測試、評測、來源同步、隨需評分 | `eap-agent-runs-fair` |
| `eap.workflow_run`、`eap.workflow_branch`、`eap.workflow_iteration` | 工作流執行、平行分支、迴圈迭代 | `eap-agent-runs-fair`；子工作流由父工作流啟動 |
| `eap.kb_ingest` | 文件上傳、重新導入、重建索引 | `eap-kb-ingest-fair`（每個 Worker 2） |
| `eap.memory_observe_run` | 回合結束後 | `eap-memory-observe`（每個對話 1） |
| `eap.schedule_tick`、`eap.run_subscriptions`、`eap.agent_messages`、`eap.external_run_sweep`、`eap.stranded_runs`、`eap.cancel_reconcile` | 短週期排程：啟動與修復執行 | 排程工作流 |
| `eap.memory_retention`、`eap.audit_retention`、`eap.attachment_retention`、`eap.history_retention`、`eap.history_scrub` | 清理排程 | 排程工作流 |
| `eap.iam_link_outbox`、`eap.iam_link_reconcile`、`eap.mcp_catalog_mirror`、`eap.mcp_runtime_sweep` | 授權連結、MCP 目錄與受管理伺服器 | 排程工作流 |

保留佇列 `eap-agent-runs` 與 `eap-kb-ingest`，讓升級前已排入的執行能夠完成。

## 資料模型摘要

兩個資料庫，都在同一個 Postgres：`eap_app`（產品資料，Alembic 管理）與 `eap_dbos`（DBOS 系統表：工作流狀態、步驟輸出、佇列）。租戶資料帶 `tenant_id`，子表以複合外鍵綁定租戶。少數全平台資料表（例如 MCP 目錄與 Worker 狀態）沒有租戶。

| 領域 | 資料表 |
| --- | --- |
| 定義 | `agents`、`agent_versions`、`workflows`、`workflow_versions`、`definition_provenance`、`workflow_explanations`、`capability_snapshots`、`workflow_imports`、`workflow_import_sessions`、`workflow_import_drafts`、`workflow_import_resolutions` |
| 執行 | `runs`、`execution_events`、`run_model_requests`、`side_effects`、`pending_approvals`、`operation_proposals`、`ag_ui_runs`、`spans`、`trace_feedback` |
| 自動化 | `workflow_schedules`、`run_subscriptions`、`run_subscription_deliveries`、`agent_workflows`、`agent_action_assessments`、`agent_links`、`agent_messages`、`worker_executors`、`worker_state`、`restore_quiesce` |
| 對話與記憶 | `conversations`、`chat_attachments`、`message_feedback`、`working_memories`、`memory_observations`、`message_embeddings`、`memory_forget_watermarks`、`memory_stores`、`memory_records`、`workflow_history_scrubs` |
| 知識 | `knowledge_bases`、`kb_documents`、`kb_chunks`、`kb_sources`、`kb_source_syncs`、`kb_source_records`、`kb_entities`、`kb_entity_identifiers`、`kb_entity_parameters`、`kb_entity_documents`、`kb_original_blobs`、`settings_connections` |
| 評測 | `eval_suites`、`eval_cases`、`eval_case_results`、`scorers`、`agent_scorers` |
| 工具、秘密、帳號 | `mcp_servers`、`mcp_server_secrets`、`mcp_runtimes`、`mcp_catalog_entries`、`tenant_secrets`、`integration_oauth_clients`、`integration_apps`、`connected_accounts`、`app_connections`、`oauth_flows`、`model_capability_probes` |
| 存取 | `api_keys`、`audit_log`、`authz_link_outbox`、`member_admin_removals`、`webhook_triggers`、`webhook_trigger_events`、`webhook_deliveries`、`external_clients`、`workflow_exports`、`external_endpoints`、`external_runs`、`mcp_oauth_clients`、`mcp_oauth_requests`、`mcp_oauth_grants`、`mcp_oauth_codes`、`mcp_oauth_tokens`、`rate_limit_buckets`、`concurrency_leases` |
| 示範工具 | `fake_external_tickets`、`fake_external_ticket_calls` |

內建 admin 插件在自己的遷移分支中保有 `iam_localadmin_*` 資料表。

核心關係：`agents` 1—n `agent_versions`；`agents` 1—n `runs`（執行綁定版本號或 `draft_spec`）；`runs` 1—n `execution_events`（`seq` 連續，`event_key` 唯一）；`runs` 1—n `run_model_requests`；`runs` 1—n `side_effects`（key = `run_id:tool_call_id`）；`runs` 自己關聯自己（`parent_run_id`）；`conversations` 1—n `runs`（`turn`）；`knowledge_bases` 1—n `kb_documents` 1—n `kb_chunks`。

`runs.status` 的狀態機：`queued` → `running` → `completed` | `skipped` | `failed` | `needs_attention`。終態帶 `finished_at` 與用量總量。`recovering`、`waiting_approval` 與 `sleeping` 是執行中的顯示狀態，不儲存。

## 驗收標準

以下全部通過才算本版驗收。第 1 至 3 項由自動化判定。第 4 至 7 項由人在開發環境上走一次。第 8 項是審查。

1. `bash scripts/test.sh` 通過且無 skip：import-linter、全部 pytest 套件（含 `tests/recovery`）、API 套件對真實 Postgres、Studio vitest、開發環境生命週期腳本，以及在 Docker 運行時的 pgvector 升級腳本與 AG-UI 冒煙測試。
2. 崩潰矩陣的每個情境：外部效果發生次數符合 NFR-2 所允許；`seq` 連續無重複；執行以預期狀態結束；SSE 重放與資料庫一致。
3. main 上的 CI 與 Compose 快速啟動工作流程為綠燈。
4. 瀏覽器檢查：建立 Agent → 發布 → 以 `test:ticket` 與它對話，看到兩次模型請求帶 token 與成本 → 追蹤顯示 span 樹 → 日誌搜尋找到該執行（需 Loki） → 指標頁統計增加。
5. 工作流檢查：建立含 Agent 步驟、分支與審批的流程 → 執行 → 在審批步驟停下 → 重啟 Worker → 在 Studio 按同意 → 流程繼續到結束。決定事件只有一筆。
6. 知識與記憶檢查：上傳 Markdown 文件 → 導入完成 → Agent 以 `retrieve` 回答並帶引用 → 在對話中更新工作記憶 → 記憶檢視顯示內容 → 遺忘該使用者的記憶後內容消失。
7. Studio：在 1440 / 1024 / 768 / 400 px、淺色與深色主題、純鍵盤下都可使用。Lighthouse 可存取性 ≥ 95。無品牌字。
8. 最終整支分支審查沒有未解的 Critical 或 Important 發現。

## 規劃中

程式碼尚未具備下列項目。它們不屬於驗收依據。

| 項目 | 說明 |
| --- | --- |
| Agent 使用連結帳號 | 把個人的連結借給 Agent 或工作流（[設計](./connected-accounts.md)） |
| 依身分事件遺忘 | FR-11.7 的其餘部分 |
| `wait_event` 步驟 | 由 webhook 或事件喚醒等待中的工作流 |
| A2A Agent 步驟 | 工作流呼叫平台外的 Agent |
| 更多外部存取 | A2A 串流與推播通知；由外部呼叫者回答輸入 |
| 更多 webhook 格式 | Stripe 與 Slack 簽章預設 |
| 共享記憶整理 | 彙整、經審批將私有記憶提升為共享、寫入前掃描 |
| Office 文件 | 以 Word、Excel、PowerPoint 作為知識庫文件 |
| 租戶預算與配額 | 跨一個租戶所有執行的上限（單次執行與外部存取的上限已存在） |
| 撰寫輔助 | 試跑、從某步驟重跑、工具 mock、以評測結果作為發布門檻 |
| 連接器與客戶端 | 通知連接器、客戶端 SDK、本機 runner |
| 營運 | 重複失敗告警、定義打包匯出、提示注入偵測 |

明確不在範圍：租戶自帶程式碼在 Worker 執行；把佇列或向量改放在 Postgres 以外的服務；在請求執行緒內同步執行 Agent。
