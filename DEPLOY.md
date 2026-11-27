# 部署到 GitHub 與 Render

目標：把平台放到一個網址，輸入密碼後才能使用。做法與 ai-hedge-fund-tw 相同（Render Blueprint 讀 `render.yaml`），多了一道存取密碼。

## 一、推上 GitHub（私有）

1. 開 https://github.com/new ，名稱例如 `finpulse-agent-platform`，選 **Private**，不要勾任何初始化檔案。
2. 在專案資料夾執行：

```
git remote add origin https://github.com/<你的帳號>/finpulse-agent-platform.git
git push -u origin feat/agent-platform:main
```

## 二、Render 上線

1. https://render.com → New + → **Blueprint** → 選這個 repo → Apply。
2. 畫面會要求填 `FP_PASSWORD`：設一組夠長的密碼。**沒填的話整站不會開放**。
3. 等建置完成（約 2–3 分鐘），開啟服務網址，輸入密碼。

之後每次 push 到 main 會自動重新部署。

## 要知道的事

- **資料不會保留**：免費方案沒有永久磁碟，服務重啟（閒置約 15 分鐘會休眠）後回到初始資料，並重新產生 60 則模擬對話。在畫面上做的修改只適合當場示範。
- **密碼是整站共用的一組**，進去之後的角色切換仍是模擬登入。同一來源 5 分鐘內錯 5 次要等 1 分鐘。
- **模型**：雲端環境連不到你電腦上的地端模型。要接模型，在 Render 後台填 `FP_LLM_BASE_URL`、`FP_LLM_API_KEY`、`FP_LLM_MODEL`，或登入後在「模型」頁輸入（重啟後要重輸）。
- **只能放模擬資料**。這是公開網路上的服務，即使有密碼，也不要放任何真實客戶資料或行內未公開的資訊。
- 映像檔只複製 `server.py`、`fp/`、`web/`、`knowledge/`，不需要安裝任何套件。
