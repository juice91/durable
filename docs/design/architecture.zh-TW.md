# 本方案 架構設計文件

> 版本：2026-12-13
> English: [architecture.md](./architecture.md)

## 設計目標與原則

架構的首要目標是：**一次執行的壽命由資料庫決定，不由行程決定。** Agent 執行可能跨越數分鐘，工作流等待審批可能跨越數天；行程則會因部署、重排、記憶體不足而隨時消失。兩者解耦之後，其餘目標才成立。

目標依優先順序：

1. **不遺失、不盲目重做。** 崩潰之後，執行從最後一個完成的步驟繼續，中途中斷的步驟會重新執行。會變更外部系統的動作，若崩潰使其結果不明，不會再次送出：執行結束在 `needs_attention`，交由人判斷。適用範圍見《持久執行契約》。
2. **租戶隔離是硬邊界。** 每一筆資料、每一次查詢、每一個外部連線都綁定租戶；租戶永遠不能把程式碼送進執行層。
3. **一個 Postgres 伺服器承載一切。** 佇列、事件、等待狀態、向量、記憶都在 Postgres，分屬兩個資料庫：`eap_app` 存放產品資料，`eap_dbos` 存放 DBOS 狀態。少一個元件就少一種故障。兩個資料庫不共用交易，因此兩者之間的交接以冪等方式確保安全（見《一次執行的生命週期》）。
4. **買引擎，寫黏合。** Agent 迴圈、持久執行、向量檢索、遙測都採用成熟開源元件；自建的是政策、介面與把它們接在一起的規則。
5. **可觀測是預設。** 每次執行是一條追蹤；日誌帶租戶與執行 id；用量與成本和事件同一交易寫入。
6. **邊界由工具強制。** 套件分層以 import-linter 契約鎖定，違反則建置失敗；Schema 只有 Alembic 能改，API 與 Worker 在版本不符時拒絕啟動。

明確不追求的事：極低延遲（每步落地有成本，接受數十毫秒）；單租戶的極簡部署（多租戶結構是預設，不另維護簡化版）；通用的程式化工作流語言（流程詞彙刻意很小，複雜邏輯放進 Agent）。

技術選型一覽：Pydantic AI（Agent 迴圈與模型抽象）、DBOS（持久執行、佇列、恢復）、FastAPI（控制層）、Next.js（Studio）、Postgres + pgvector（唯一的資料庫伺服器）、Alembic（Schema）、OpenTelemetry + Grafana LGTM（遙測）、模型供應商直連，或經 LiteLLM 等 OpenAI 相容閘道。

## 系統全貌與元件

兩個行程做事：API 與 Worker。它們永不直接呼叫對方，只共用 Postgres：API 記錄執行並排入 DBOS 佇列，Worker 取出執行並把每一步寫回。

```mermaid
flowchart LR
  Studio["Studio（Next.js）"] -->|"HTTP / SSE"| API["控制層 API（FastAPI）"]
  API -->|"寫入執行、排入 DBOS 佇列"| PG[("Postgres<br/>eap_app + eap_dbos")]
  PG -->|"dequeue、step 寫回"| Worker["執行層 Worker（DBOS + Pydantic AI）"]
  PG <-->|"NOTIFY"| API
  Worker -->|"模型 / 嵌入"| Models["模型供應商或閘道"]
  Worker -->|"允許清單 + 外連政策"| MCP["MCP 伺服器"]
  API -.->|"遙測"| OTel["OTel LGTM"]
  Worker -.->|"遙測"| OTel
```

實線是請求路徑與結果回流，虛線是遙測。模型與 MCP 的外連都經過允許清單與外連政策。

| 元件 | 位置 | 負責 | 不負責 |
| --- | --- | --- | --- |
| Studio | `apps/studio`，Next.js，:3000 | 編輯與發布 Agent、聊天、工作流即時圖、追蹤、日誌、指標、知識庫、記憶檢視 | 任何業務邏輯；只透過 HTTP 與 SSE 跟 API 溝通 |
| 控制層 API | `apps/api`，FastAPI，:8000 | 每一個人為寫入：驗證、租戶授權、發布檢查、記錄執行、排佇列、SSE 串流、代查 Loki | 執行 Agent；永不 import Worker、runtime 或 Pydantic AI |
| 執行層 Worker | `apps/worker`，DBOS + Pydantic AI | 以持久工作流執行 Agent、工具、工作流節點、知識導入、記憶觀察、保留期掃除；每個模型請求與工具呼叫是一個步驟 | 接受 HTTP；只從佇列取工作 |
| Postgres | `eap_app` + `eap_dbos`，pgvector | 單一事實來源：產品資料、執行、事件、副作用、DBOS 系統表與佇列、向量、記憶 |  |
| 模型存取 | 直連供應商，或經營運者自行運行的 OpenAI 相容閘道（例如 LiteLLM） | 聊天與嵌入模型；一個允許清單、一套計價 |  |
| MCP 伺服器 | 租戶註冊，Streamable HTTP | 外部工具 | 進入平台內網（外連政策擋住） |
| 觀測 | `grafana/otel-lgtm` | 追蹤、日誌、指標；API 以 :3100 查 Loki |  |

## 一次執行的生命週期

每種執行都走同一套交接：控制層寫列、排佇列；執行層取出、逐步落地。以從 Studio 聊天啟動的 Agent 執行為例：

1. **Studio 發出請求**：`POST /agents/{id}/runs`，帶輸入、可選的 `run_id`（冪等重試）、請求上下文、模型覆寫或 `version: "draft"`。
2. **API 檢查並記錄**：請求守衛限制體積與字元；解析版本；驗證上下文欄位；檢查模型允許清單；插入執行列，狀態 `queued`。
3. **API 排入佇列**：`DBOSClient.enqueue` 把 `eap.agent_run` 放上 `eap-agent-runs-fair`，工作流 id = run id。排隊失敗則標為 failed，由呼叫端以同一個 run id 重送請求。記錄（步驟 2）與排入佇列分別寫入兩個資料庫，並非同一個交易：若 API 在兩者之間停止，執行會停留在 `queued`，直到呼叫端重試，或由 Worker 的滯留執行掃描（stranded-runs sweep）排入佇列。同 run id 重試會接到同一個工作流。
4. **Worker 啟動**：`eap.start_run` 步驟從執行列讀模型、上下文、草稿快照並標為 running；重放時看到同樣的值。`eap.load_history`、`eap.load_memory`、`eap.memory_recall`、`eap.input_processors` 依序執行。
5. **Agent 逐步執行**：每次模型請求與工具呼叫是一個 DBOS 步驟；事件以 `eap.append_event` 帶冪等 `event_key` 與連續 `seq` 寫入；用量與成本和事件同一交易。副作用工具走 `run_side_effect`。
6. **Studio 即時觀看**：持久事件與暫時 token 增量經 Postgres `NOTIFY` 到 API，API 以 SSE 送出；客戶端斷線後用 `after_seq` / `Last-Event-ID` 接回。
7. **結束**：`eap.output_processors`、`eap.memory_index`；`eap.finish_run` 寫入終態（`completed` / `skipped` / `failed` / `needs_attention`）、總量與 `finished_at`；`end` 事件關閉串流。若啟用觀察記憶，排入 `eap.memory_observe_run` 子工作流。

心跳每 5 秒寫 `heartbeat_at`；超過 20 秒無心跳的 running 執行在 Studio 顯示為 recovering，直到新 Worker 接手。

| 執行種類 | 啟動 | DBOS 工作流 | 特別之處 |
| --- | --- | --- | --- |
| Agent | `POST /agents/{id}/runs` | `eap.agent_run` | 版本或草稿快照 |
| 對話回合 | `POST /conversations/{id}/runs` | `eap.agent_run` | 帶歷史；對話列鎖下保証一次一回合 |
| 工具測試 | `POST /tools/{id}/runs` | `eap.tool_run` | 同一套允許清單與副作用規則 |
| 工作流 | `POST /workflows/{id}/runs` | `eap.workflow_run` | Agent 步驟 = 子 `eap.agent_run`；平行分支 = 子 `eap.workflow_branch` |
| 審批等待 | 工作流內 | DBOS `recv` | 決定事件是事実来源；每小時重檢期限 |
| 知識導入 | 上傳 / 重建 | `eap.kb_ingest` | 批次落地；独立佇列 |
| 觀察記憶 | 回合結束 | `eap.memory_observe_run` | 每對話串行 |
| 保留期掃除 | 排程 | `eap.memory_retention` | 截止時間依排程時間 |

## 持久執行契約

這五條規則讓 Worker 崩潰變得安全。`tests/recovery` 的崩潰注入套件在具名崩潰點殺掉真実的 API 與 Worker 行程（`os._exit(137)`），逐條驗證。

| 契約 | 內容 | 实作 |
| --- | --- | --- |
| 一次執行一個工作流 | 工作流 id = run id。重啟時 DBOS 恢復同 app version 的未完成工作流，重放已記錄步驟而不重執行。沒有記錄到輸出的步驟會重新執行，因此模型請求可能送出並計費兩次 | DBOS；`EAP_EXECUTOR_ID` 固定 |
| 事件冪等且無空洞 | 每事件唯一 `event_key`，重放的 append 回傳既有列；`seq` 在執行列鎖下配號 | `eap_run_store` |
| 副作用：預留、呼叫、完成 | 先寫 `side_effects` 鍵 `run_id:tool_call_id`，再呼叫，再寫結果。死在呼叫後、記錄前：恢復時找到預留，結束在 `needs_attention`，不再呼叫。宣告為冪等的工具可能以同一鍵再次呼叫；唯讀呼叫會重做 | `eap_runtime.run_side_effect` |
| 非決定性全部記錄 | 時鐘（`eap.workflow_clock`）、「最新版本」解析（`eap.workflow_resolve_agent`）、環境上限、審批期限都在步驟裡讀一次 | 各 `eap.*` 步驟 |
| 步驟錯誤可重放 | 步驟內的例外 pickle-safe，DBOS 儲存後以同型別、欄位、訊息重新招出 | 例外類別設計 |

**重放的形式**：恢復的 Worker 從工作流函式開頭重跑；每個步驟先查 DBOS 系統表，有輸出就直接回傳，沒有才真的執行。因此步驟之間的程式碼必須是決定性的：不讀時鐘、不查資料庫、不用隨機數。

**帳本未涵蓋的情況**：Worker 持續運作時遺失的回應。`http.request`（或 `http.request_unsafe`）逾時或連線中斷時，會以錯誤結果返回並記錄為該次呼叫的結果，但對方可能已經完成工作。工作流步驟隨之失敗，或依 `on_error: continue` 繼續；Agent 的模型可能再次送出請求。會變更資料的 MCP 工具若遺失回應，執行結束在 `needs_attention`。

**審批的競爭**：同意、拒絕、超時三方在執行列鎖下競爭同一個決定事件鍵，先寫入者勝；工作流透過 DBOS `recv` 等待，每小時（`EAP_APPROVAL_POLL_SECONDS`）重檢一次期限。決定事件是事実来源，不是 DBOS 訊息。

**版本與恢復的約束**：DBOS 只恢復與自己 `application_version` 相同的待定工作流。部署新版時，舊版本的未完成執行不會被新 Worker 自動接手。見《部署、運維與版本相容》。

## 工作流直譯器與 Agent 的關係

**Agent 負責思考，工作流負責編排。** Agent 是一次推理：由模型驅動，自己決定呼叫哪些工具、呼叫幾次，不知道自己在流程的哪一步。工作流不推理，只做傳遞、判斷與等待：節點順序、分支條件、審批點由設計者在 Studio 決定。

工作流呼叫 Agent 時，Agent 執行成為子執行（`runs.parent_run_id`、`parent_step_id`），走完整的 `eap.agent_run`；結果交回後流程才前進。兩者都是持久執行，由同一引擎承載，所以 Agent 子執行的恢復與單獨執行完全一样。

### 為什麼是直譯器，不是直接寫 Python

DBOS 本身就是「程式碼即工作流」，在它之上再做一層資料驅動的流程圖，是有代價的決定。理由依強度：

1. **多租戶：流程是租戶的資料，不是平台的程式碼。** Worker 是服務所有租戶的单一行程；讓租戶上傳 Python 等於任意程式碼執行。所以「分支條件是資料，永遠不是程式碼」。
2. **版本化與發布。** 工作流與 Agent 共用草稿 → 發布 → 不可變版本 → 比較 → 還原的治理；存進 Postgres 的結構才做得到。
3. **可視覺化。** Studio 把執行畫成即時圖，包含尚未跑到的分支；宣告式圖天生可渲染。
4. **審批參數化。** 等誰、期限、超時路徑是設計者的設定，不寫死在程式裡。
5. **詞彙小。** 步驟種類少且有型別（[規格文件](./system-spec.zh-TW.md)的 FR-5.2）：Agent、工具與 MCP 工具呼叫、子工作流、條件與平行分支、有上限的迴圈、等待（審批、輸入、sleep）與評測。複雜邏輯在 Agent 內部由模型處理；直譯器只抽「哪個 Agent 接哪個 Agent」這一層。

代價：多一個要維護的執行模型，表達力永遠低於 Python（複雜轉換需要 Agent 或工具，每個迴圈都有固定上限）；直譯器的 bug 影響所有租戶。平台工程師仍可在 Worker 裡用 DBOS 直接寫 Python 工作流（如 `eap.kb_ingest`、`eap.memory_retention`）；兩層並存，面向不同的人。

### 直譯器的实作要點

| 節點 | 步驟 | 說明 |
| --- | --- | --- |
| Agent 步驟 | `eap.workflow_resolve_agent` → 子 `eap.agent_run` | 在步驟裡解析「最新版本」，重放時不變；輸出上限 32 KiB |
| 工具呼叫 | `eap.workflow_tool_call` | 走 `run_side_effect`，與 Agent 內的工具呼叫同一套規則 |
| 條件分支 | 純資料比對 | 讀前一步輸出的欄位，決定性，不需要步驟 |
| 平行分支 | 子 `eap.workflow_branch` × n | 每条分支是獨立 DBOS 工作流；一條失敗不影響其他 |
| 人工審批 | `eap.workflow_approval_begin` → `recv` → `eap.workflow_approval_decision` | 期限在 `eap.workflow_clock` 讀一次；決定事件是事実来源 |

流程上下文（各步輸出的累積）上限 1 MiB；單次執行最長 14 天。工作流的事件寫在父執行的事件日誌，Studio 的即時圖從同一條 SSE 讀。

## 知識庫與記憶

兩者共用 pgvector，但是不同的概念：知識庫是租戶上傳的文件，記憶是對話產生的資訊。

### 知識庫

| 層 | 負責 | 实作 |
| --- | --- | --- |
| 抽取與切塊 | 純函式，無 I/O：Markdown（markdown-it-py，程式碼區裡的 `#` 不是標題）、HTML（stdlib parser，丟掉 script / style / nav）、純文字、reStructuredText、YAML、JSON 與原始碼。PDF 在 Worker 的沙箱子行程中解析。小於 `min_tokens` 的節併入下一節，大於 `max_tokens` 的依段、行、句、詞、字元切，帶 `overlap_tokens` 重畳。嵌入文字形式 `path: <doc> > <h1> > <h2>\n\ntitle: <heading>\n\n<text>`，附 sha256 與鏃點 URL | `eap_knowledge`（只 import stdlib、`eap_schemas`、markdown\_it） |
| 導入 | DBOS 工作流：`eap.start_ingest` → `eap.kb_chunk` → `eap.kb_embed_batch` × n → `eap.kb_finalize`；失敗走 `eap.kb_mark_failed`。每批最多 32 輸入 / 16,384 tokens，超時 120 秒；中斷後從未完成批次繼續 | `eap.kb_ingest`，佇列 `eap-kb-ingest-fair` |
| 嵌入 | 經 LiteLLM 閘道，`openai:` 模型則直接呼叫；允許清單 `EAP_ALLOWED_EMBEDDING_MODELS` 列出每個模型與其維度（768、1024 或 1536）；嵌入閘道可與聊天閘道不同 | Worker embedding service |
| 儲存與索引 | `kb_chunks.embedding` 為 pgvector，HNSW `vector_cosine_ops`（m=16，ef\_construction=64）；以世代（generation）支持重建索引後原子切換 | 遷移 0011 |
| 檢索 | 平台工具 `retrieve(search_query, knowledge_base?)`，有知識庫時自動注入；結果 ≤ 24 KiB；引用編號跨整次執行連續，多次檢索不重編 | `platform_tools.py` |

### 記憶

| 種類 | 何時 | 儲存 | 要點 |
| --- | --- | --- | --- |
| 工作記憶 | 回合前 `eap.load_memory` 讀；Agent 以 `update_working_memory` 工具寫 | `working_memories`，範圍 resource 或 conversation | 模板模式（Markdown ≤ 16 KiB）或 schema 模式（JSON 深度 3、50 屬性，深度合併）；寫入有帳本，重放只寫一次；API 用 ETag |
| 觀察記憶 | 回合結束後的子工作流 `eap.memory_observe_run` | `memory_observations`，反思以 `superseded_by` 取代舊列 | 觀察者模型必填；`observe_after_tokens` 12,000、`keep_recent_turns` 4、`reflect_after_tokens` 8,000；每對話串行 |
| 語意回想 | 回合前 `eap.memory_recall`，回合後 `eap.memory_index` | `message_embeddings`（pgvector） | `top_k` 4（≤ 10），前後文 1（≤ 3）；8 秒超時一次重試；結果 ≤ 8 KiB |
| 保留期 | 排程 `eap.memory_retention`，預設 03:00 UTC | 四類各自天數 | 批次 500，最多 2000 步；截止時間 = 排程時間 − 天數，恢復後決定一致 |
| 遺忘 | API | `memory_forget_watermarks` | 單一使用者在一個 Agent 或全租戶 |

記憶的設計原則：每一次對記憶的讀寫都是步驟，所以重放不會重複觀察、重複嵌入；記憶失敗（回想超時）不讓回合失敗，只記錄警告。

## 安全邊界與多租戶

| 邊界 | 規則 | 实作 |
| --- | --- | --- |
| 租戶 | 每個查詢以呼叫者租戶過濾；子列以複合外鍵綁租戶；他租戶 id 回 404；`tenant_id`、`user_id`、`run_id` 為保留上下文欄位 | 全部 store；每任務必測跨租戶情境 |
| 輸入 | 請求守衛：413 / 415 / 422，不回顯輸入；401 先於 422 | `request_guard.py` |
| 外連 | MCP 僅 https；拒絕私有、回錄、link-local、metadata 位址；連線時重檢 DNS；不跟隨重導；要求 identity encoding；回應 ≤ 1 MiB；開發環境以 `EAP_MCP_DEV_ALLOW_HOSTS` 放行 | `eap_secrets` 外連政策與 HTTP client |
| 秘密 | MCP 標頭值 AES-GCM 加密，`EAP_SECRETS_KEY` + `EAP_SECRETS_OLD_KEYS` 輪替，永不回傳；工具結果、錯誤、日誌、span 遮罩已知秘密；金鑰格式錯誤則啟動失敗 | `eap_secrets` |
| 模型 | 模型與嵌入模型允許清單在發布、執行開始、每次呼叫前檢查；測試用 `test:*` 腳本模型 | `EAP_ALLOWED_MODELS`、`EAP_ALLOWED_EMBEDDING_MODELS`、`EAP_ALLOWED_TOOLS` |
| 防護 | 處理器宣告式掛在 Agent：PII 遮罩、RE2 封鎖（帶匹配與時間預算）、長度、審核；匹配文字不儲存 | `eap_processors` |
| 程式碼 | 租戶永遠不能把程式碼送進 Worker；流程與分支條件是資料 | 工作流直譯器 |
| 部署 | 秘密不屬於版本庫。Compose 快速啟動在第一次啟動時自行產生；Kubernetes 則由部署腳本把營運者的秘密檔案放進 Kubernetes Secret。本版本庫沒有任何工作流程做部署 | `compose.yaml`、`deploy/scripts/up.sh` |

信任模型：平台管理者可信（設定環境與允許清單）；租戶管理者在自己租戶內可信；Agent 的輸出、MCP 伺服器的回應、知識庫文件內容都是不可信資料，經處理器與遮罩後才落地。

### 身分整合

身分來自身分插件，授權來自政策插件（[規格文件](./system-spec.zh-TW.md)的 FR-11；細節見[身分與存取](../iam.md)，該文件為英文）。使用 ZITADEL 時，由設定的對應表把 token 的組織轉成 `tenant_id`，`sub` claim 成為 `user_id`。使用 OpenFGA 政策時，租戶角色（admin、editor、viewer）與單一資源的授予是關係 tuple。預設政策 `openaccess` 兩者都不強制。沒有身分供應者時，由唯一的內建 admin 以密碼登入。

兩條規則不變。人員的請求在提出時由 API 授權，重放時不再重做。租戶隔離留在 SQL，所以身分供應者是外加層，不是唯一防線。Agent 或工作流對秘密與 MCP 伺服器的授予，Worker 在呼叫工具時會再檢查一次。

## 套件分層與依賴規則

根 `pyproject.toml` 的 import-linter 契約鎖定下列邊界，跨線則建置失敗。自上而下是依賴方向：上層可以用下層，下層不知道上層。

| 套件 | 負責 | 允許的依賴 |
| --- | --- | --- |
| `eap_api`、`eap_worker` | 兩個應用 | 下層全部；`eap_api` 永不 import `eap_worker`、`eap_runtime`、`pydantic_ai`；`eap_worker` 永不 import `eap_api` |
| `eap_observability` | 追蹤、租戶標籤日誌、輸出遮罩 | 唯一可 import OpenTelemetry 的套件 |
| `eap_runtime` | Agent 執行環境：工具註冊、執行依賴、`run_side_effect` | 無持久層、無 web、無 DBOS |
| `eap_run_store` | 執行、事件、副作用、對話、用量、指標、追蹤讀取、記憶 | 無執行環境、無 web、無 Agent、無 DBOS |
| `eap_secrets` | 加密、外連政策、遮罩、MCP 失敗分類 | 無 web、無資料庫、無 Agent、無平台套件 |
| `eap_processors` | RE2 防護引擎 | stdlib、`eap_schemas`、`re2` |
| `eap_knowledge` | 抽取與切塊 | stdlib、`eap_schemas`、`markdown_it` |
| `eap_db` | Alembic 遷移與表定義，唯一 schema 所有者 | sqlalchemy、alembic |
| `eap_schemas` | 純契約：Agent / 工作流規格、工具與處理器宣告、請求上下文、記憶設定 | 不 import 任何內部套件，無 sqlalchemy、fastapi、pydantic\_ai、dbos |

這些契約的理由從四個問題來：哪些程式碼必須在不裝重依賴時也能跑（純套件）；哪些程式碼是不同行程（API / Worker 互不 import）；哪個資源只能有一個主人（schema → `eap_db`，OTel → `eap_observability`）；哪些常被代理寫錯（在 API 裡直接跑 Agent）。新套件在里程碑計畫裡同時新增它的契約。

### API 內部分層

只管套件之間的規則並不夠：API 是最大的套件，內部結構若沒有同樣被鎖住就會漂移。它的四層以同樣方式強制（細節與審查清單見 [API 分層](../api-layering.md)，該文件為英文）。

| 層 | 位置 | 規則 |
| --- | --- | --- |
| Controller | `eap_api.routes`、`eap_api.mcp_control`、`eap_api.external_mcp`、`eap_api.external_a2a`、`eap_api.ag_ui` | 只處理 HTTP 或協定：解析請求、呈現回應。不呼叫 store，不 import `sqlalchemy` |
| Service | `eap_api.services` | 與傳輸無關的業務邏輯。協作者由建構子注入。拋 `ServiceError` 子類，不拋 `HTTPException`。不 import web 框架 |
| 資料存取 | `eap_run_store` | 所有 SQL。每個查詢都以租戶過濾 |

輔助模組：`eap_api.deps` 建立並提供長生命週期物件，除 `app.py`（組合根）外是唯一讀取 `app.state` 的模組。`eap_api.service_deps` 以這些提供者建立 service。`eap_api.ports` 放 service 與提供者共用的介面，不 import web 或進入點程式碼。

強制這些規則的 import-linter 契約為：「API services have no web framework imports」、「API dependency providers do not import entry points」、「API ports have no web or platform-entry imports」、「Service providers do not import entry points」、「API entry points do not query the database」、「API entry points reach data only through services」。另有架構測試，凡在 `app.py` 與 `deps.py` 之外存取 `app.state` 即失敗。

這些契約沒有例外：不存在任何容許違規的清單。唯一的 `ignore_imports` 是一條限定範圍的許可，讓 `eap_api.ag_ui` 可以 import AG-UI 協定套件。

Studio（`apps/studio`）是獨立的 pnpm 工作區，只透過 HTTP 與 SSE 與 API 溝通；共用的是 `eap_schemas` 的 JSON 形狀，不共用程式碼。

## 部署、運維與版本相容

**開發棧**：`scripts/dev-up.sh` 依序啟動 Postgres（compose，含 pgvector）、`grafana/otel-lgtm`（OTLP :4318，Grafana :3002，Loki :3100）、Worker（`dev-worker.sh` 監督迴圈，executor id 固定）、API（:8000）、Studio（:3000），每個等健康檢查。兩個資料庫 `eap_app`、`eap_dbos` 由 `dev-db.sh` 建立。

**部署**：版本庫支援兩種方式。

- **Docker Compose**（`compose.yaml`，[快速啟動](../quickstart-compose.md)，該文件為英文）：在一台機器上跑 Postgres、遷移、API、Worker 與 Studio，只對外發布 Studio，且限回路位址。
- **Kubernetes**（`deploy/k8s` kustomize manifest，[README](../../deploy/k8s/README.md)，該文件為英文）：Postgres、PgBouncer、API、Worker、Studio、觀測堆疊、備份工作與網路政策。`deploy/scripts/up.sh` 建置映像並套用 manifest；它以 Colima 虛擬機裡的 k3s 為目標。`configmap.yaml` 裡的模型閘道位址必須符合實際安裝。

**啟動檢查**：API 與 Worker 在 Alembic 不在 head 時拒絕啟動，較舊版本的 Worker 可設定為在較新的 schema 上執行（`EAP_WORKER_NEWER_SCHEMA=allow`）；`EAP_SECRETS_KEY` 格式錯誤拒絕啟動。先跑遷移，再起行程。

**版本相容與恢復**：DBOS 恢復綁定 `application_version`（`EAP_APP_VERSION`）。Worker 只接手同版本的待定工作流。部署腳本（`deploy/scripts/up.sh`）依已提交的工作流佈局紀錄（[Changing a workflow](../../apps/worker/README.md#changing-a-workflow)，該文件為英文）與遷移內容，為每次發布從三種方式中選一種。CI 對每個變更檢查該紀錄。

1. **暫停後恢復**（佈局允許時）：Worker 停下來執行遷移，新的 Worker 恢復所有進行中的執行，API 持續服務。
2. **多版本並存**（發布不相容時）：以新的 application version 在舊 Worker 旁執行，舊 Worker 完成自己的執行。舊 Worker 無法在新 schema 上執行時，拒絕部署。
3. **排空**（依要求，或首次安裝）：先讓排隊中與進行中的執行完成，期間 API 停止服務。

**觀測與運維**：每次執行一條追蹤（Tempo）；日誌帶租戶與執行 id（Loki，API 的 `GET /logs` 代查）；指標（Prometheus）；Studio 的 Metrics 頁從 `run_model_requests` 與執行列算。`recovering` 狀態、`needs_attention` 結束、DBOS 佇列深度是三個該被監控的訊號。

**CI**：`.github/workflows` 裡的工作流程執行下列檢查。

- `ci.yml`：在 push main 與 pull request 時，依變更的檔案挑選執行：import 契約、未定義名稱、產生檔與工作流佈局檢查、部分套件與插件的 DB-free 單元測試、Studio 的 lint、型別檢查、建置與測試、manifest、腳本與部署測試，以及網站建置。預設使用 GitHub 託管的 runner，版本庫變數 `CI_RUNNER` 可指定其他 runner。來自 fork 的 pull request 一律在 GitHub 託管的 runner 上執行；設定了 `CI_RUNNER` 時，則跳過它的工作。
- `crash-tests.yml`：在 GitHub 託管的 runner 上執行 `tests/recovery` 的崩潰測試；觸發時機是 push main、改到 Python 程式、遷移或這些測試的 pull request（來自 fork 的也會執行）、每晚排程與手動執行。兩個升級測試在這裡會跳過，因為它們要啟動的舊版本不在本版本庫的歷史裡。
- `compose.yml`：端到端跑一次 Compose 快速啟動。
- `security.yml` 與 `codeql.yml`：秘密、相依套件、程式碼與容器掃描。

需要資料庫的 API、run store、遷移與 Worker 套件，以及兩個升級測試（`test_ac_compat.py`、`test_lp17_upgrade_recovery.py`），本版本庫沒有任何工作流程執行；它們只在維護者的私有 CI 裡跑。要在本機執行（需要 Docker），先以 `bash scripts/dev-db.sh up` 啟動 Postgres，再執行 `uv run pytest -q apps/api`，`packages/run-store`、`packages/db`、`apps/worker` 與 `tests/recovery` 同理。`bash scripts/test.sh` 執行全部。需要 Loki 的測試在連不到 Loki 時會跳過。

## 設計取捨與替代方案

| 決定 | 選了 | 沒選 | 理由 | 代價 |
| --- | --- | --- | --- | --- |
| 持久執行 | DBOS（Postgres 內） | Temporal、自建狀態機 | 不多一套服務；Pydantic AI 原生整合；工作流狀態與產品資料位於同一個 Postgres 伺服器，但分屬不同資料庫，不共用交易：先記錄執行，再排入佇列，並以鍵值確保重做安全 | 恢復綁定 app version，因此對工作流重放內容的每一項變更都必須宣告：提交至版本庫的佈局紀錄（layout record）、patch 標記，或在舊 Worker 旁另行啟動的新版本。工作流程式碼必須具決定性 |
| 佇列與即時通知 | DBOS 佇列 + Postgres NOTIFY | Redis、Kafka | 一個 Postgres 伺服器；持久事件先寫入資料列，NOTIFY 僅用於喚醒讀取端 | 吞吐量上限低於 Redis 或 Kafka；暫時性的 token 增量可能遺失 |
| 向量 | pgvector HNSW；當索引回傳的列數少於要求且範圍內至多 20,000 列時，改用精確搜尋作為後備 | 專用向量資料庫 | 同一個資料庫、同一筆租戶過濾、同一個交易 | 近似搜尋可能漏掉被重複或已刪除向量遮蔽的資料列；後備機制需付出一次計數，少數情況下再加一次精確掃描。達千萬級向量時需重新評估 |
| Agent 框架 | Pydantic AI | LangGraph、自行撰寫 | 型別安全、DBOS 整合、模型抽象 | 須跟隨其版本變動；其版本是佈局紀錄的一部分，因此升級屬於必須宣告的變更 |
| 工作流 | 宣告式直譯器 | 讓租戶撰寫 Python | 多租戶隔離、版本化、可視覺化 | 兩套執行模型；表達力較低。每一種新節點類型（已新增迴圈與等待）都需要專屬的崩潰點 |
| 模型存取 | 自架 LiteLLM 閘道，另可直連供應商；每個 Agent 最多三個備援模型 | 僅直連各廠商 | 一個允許清單、一套計價、模型可替換 | 對於僅能經由閘道存取的模型，閘道是單點 |
| 前端串流 | 原生持久事件 SSE | 直接以 AG-UI 作為核心 | 持久事件日誌是事實來源；AG-UI 是提供給外部前端的輸出轉接器 | 多一層轉接 |
| Studio | 自行開發，對齊 Mastra Studio 的配置與 UX | 採用現成控制台 | 現成控制台是為其自身的 runtime 與用途而建，不符合本平台需求；不使用其程式碼、名稱與標誌 | 最大的自製程式碼庫；以測試、test id 契約及逐頁無障礙檢查加以控管 |
| 單一 Agent 的記憶 | 工作記憶、觀察記憶與語意回想 | 先做一種 | Pydantic AI 無內建記憶；對齊競品能力 | 深度超過多數框架的預設，且設定面龐大 |
| Agent 間的共享記憶 | 在 Postgres 上自建 `memory_store` 資源：僅附加的紀錄，以新紀錄取代而非覆寫；向量與全文混合回想；依 Agent 授予唯讀或讀寫權限 | Mem0、Zep / Graphiti、Cognee、Letta、雲端代管記憶儲存、框架記憶函式庫 | 沒有任何方案同時具備：在既有 Postgres 上自架、開放授權的寫入路徑、附稽核軌跡的逐 Agent 權限，以及經得起獨立重跑檢驗的效能評測宣稱。將記憶置於同一個資料庫，使備份、刪除與授權沿用既有機制 | 萃取、整併，以及由私有記憶升級為共享記憶，均須自行建置；不支援圖推理 |
| 身分 | ZITADEL，置於身分插件之後（OIDC 登入、組織 = 租戶、角色） | 自建登入 | 登入、MFA 與企業 IdP 由持續維護的產品提供；組織與租戶一對一對應 | 多一個服務與資料庫 |
| 資源授權 | OpenFGA 關係 tuple，置於政策插件之後 | Postgres 中的授權資料表、OPA / Rego、Cedar | 分享關係已成為圖：群組、單一資源上的角色、由 Agent 或工作流授予至 secret、MCP 伺服器或記憶儲存的權限，以及「列出我可見的項目」 | 兩個儲存須保持一致。租戶連結由交易式 outbox（資料庫觸發器與定時投遞）寫入，並以每小時對帳作為後備。缺少連結會使資源不可見（fail closed）。每次檢查都是一次網路呼叫 |
| 工作流歷史 | 保存於 DBOS 系統資料庫；可選擇設定保留期；當某人的記憶被遺忘時一併清除其內容 | 永久保存；永不碰觸引擎的資料表 | 歷史中包含提示、回答與回想出的記憶，因此刪除必須及於此處 | 清除作業會寫入 DBOS 自有的資料表，並以測試鎖定於已安裝的版本。已刪除或已清除內容的執行，無法再從某一步驟分支（fork）或恢復 |

**最小與簡單的區別**：架構是簡單的（一個存放產品資料的資料庫、兩個行程、一句話的故障模型），解法則不是最小的。其表面大部分屬於同一類複雜度，即正確性與租戶（崩潰矩陣、租戶過濾、授權），另加上 Studio。目前資料庫旁另有兩個服務：身分供應者與授權引擎；兩者都置於插件介面之後，因此核心不依賴任何一項產品。沒有重造引擎；自建的是黏合層。最接近「重造」的是工作流直譯器，理由在上一節。

## 風險與待辦

| 風險 | 影響 | 現狀與建議 |
| --- | --- | --- |
| 授權引擎的可用性與資料偏移 | OpenFGA 停止運作時，所有檢查一律拒絕。缺少 tuple 會使資源對所有人不可見 | 依設計採 fail closed。連結由交易式 outbox 加上每小時對帳保證 |
| LiteLLM 閘道單點 | 僅能經由閘道存取的模型全部停擺 | 為每個 Agent 設定備援模型，最好位於另一家供應商 |
| 工作流歷史成長與文字留存 | DBOS 系統資料庫無上限成長。僅讀取過某筆共享紀錄的執行，在該紀錄刪除後仍保留其文字 | 保留期預設關閉：應設定不長於記憶保留期的期間。遺忘時清除的功能已啟用 |
| 與 DBOS 內部實作的耦合 | DBOS 升級可能改變清除作業所寫入的資料表，或恢復時重放的內容 | 以鎖定版本的 schema 測試、佈局紀錄與變更宣告控管。被佈局檢查判定為破壞性的變更，會在舊 Worker 旁另行發布 |
| 共享記憶污染 | 植入共享儲存的文字會左右每一個讀取它的 Agent | 寫入權限維持最小範圍，且發布時需管理者審批。外部 Agent 僅能讀取。回想輸出標記為資料，但這僅能減輕風險。寫入前掃描與經審批的升級機制已列入規劃 |
| 直譯器 bug 影響所有租戶 | 流程全部失敗 | 崩潰矩陣涵蓋所有節點類型，包含迴圈。每一種新節點類型都需要專屬的崩潰點 |
| 知識庫支援格式 | 許多企業文件為 Office 檔案 | 已支援 Markdown、HTML、純文字與 PDF（文字，以及由視覺模型讀取的頁面）。Office 格式列為待辦 |
| pgvector 在千萬級向量的表現 | 檢索變慢 | 尚未量測。精確搜尋後備僅限於至多 20,000 列的範圍。需在該規模下進行效能評測 |
| Studio 的自製量 | 維護成本最高 | 測試數不得下降；test id 契約；逐路由無障礙檢查 |
| 記憶設定面 | 可調參數眾多，使用者難以選擇；共享儲存使其進一步增加 | 觀察記憶需指定模型，因此成本可見。考慮採用更簡單的預設值 |

自前一版以來已解決：DBOS app version 策略（由佈局紀錄決定讓新 Worker 恢復進行中的執行，或在舊版旁另行發布）、登入（ZITADEL 與角色，資源授權採用 OpenFGA），以及執行取消（已提供端點）。

待辦（2026-12-13）：
- **共享記憶**：整併、經審批步驟由私有記憶升級為共享記憶，以及記憶評測套件。
- **可觀測性與規模**：工作流持續失敗時的告警；pgvector 效能評測。
- **連接**：Agent 使用個人已連結帳號執行操作（已完成設計）。
- **內容**：Office 文件導入。
